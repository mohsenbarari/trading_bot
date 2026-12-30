"""Desk 2 — Global XAU/USD (`XAU`) V4.0 pod module.

Grounded in institutional XAU/USD intraday research:
- Strictly inside ``xau_market_state(t).is_open`` (excludes 17:00-17:59 ET daily maintenance,
  weekends, holidays, early closes; NO warmup damping).
- ``XAU_POD1_TECH_MTF``:
    - Multi-timeframe (`5m/15m/60m/240m`) volatility-normalized returns
    - Asian session (00:00-07:00 UTC) High/Low range, position & sweep/wick-rejection features
    - London/NY overlap Opening Range Breakout (ORB) & Bollinger Band Width compression/expansion
    - Parkinson & EWMA volatility, EMA/MACD alignment, RSI
    - Seamlessly incorporates Twelve Data institutional ``1h`` bars when available!
- ``XAU_POD2_INTERMARKET_24H``:
    - Strictly independent intermarket macro sub-path from ``intermarket_v4_1h.sqlite3``
      (``DXY, US10Y, USDJPY, SILVER, OIL_WTI, SPX, VIX, COMEX_GC``) aligned strictly ``<= t``.
- ``XAU_POD3_CHART_ANALOG``: 3-view multi-scale analog pod (`60m/120m/240m`).
- ``XAU_VOL_CLOCK``: Base infrastructure (`is_directional_vote=False`).
"""

from __future__ import annotations

from contextlib import closing
from datetime import datetime, timezone
import math
from pathlib import Path
import sqlite3
import urllib.parse
from typing import Any, Mapping, Sequence

import numpy as np

from .clock_calendar import NY_TZ, tehran_clock_fields, xau_market_state
from .contracts import (
    HORIZON_FLAT_BPS,
    HORIZONS_MINUTES,
    INTERMARKET_SYMBOLS,
    V4_INTERMARKET_DB,
    V4_OHLCV_DB,
    V4_XAU_INSTITUTIONAL_DB,
)
from .db_store import (
    init_desk_db,
    insert_market_state,
    insert_pod_signal,
    log_desk_audit,
    open_db,
)
from .desk_herat import _causal_forward_target, _causal_lookup_series, load_series_1m
from .modeling import (
    coherent_direction,
    compute_rsi,
    direction_from_bps,
    ema_series,
    ewma_vol_bps,
    parkinson_vol_bps,
    rolling_zscore,
)


def _load_intermarket_1h(db_path: Path | str) -> dict[str, tuple[np.ndarray, np.ndarray]]:
    path = Path(db_path)
    out: dict[str, tuple[np.ndarray, np.ndarray]] = {}
    if not path.exists():
        return out
    q_p = urllib.parse.quote(str(path.resolve()), safe="/:")
    with closing(sqlite3.connect(f"file:{q_p}?mode=ro", uri=True, timeout=30.0)) as con:
        for sym in INTERMARKET_SYMBOLS:
            rows = con.execute(
                """
                SELECT bar_epoch, close FROM intermarket_1h_bars
                WHERE symbol_key = ? ORDER BY bar_epoch ASC
                """,
                (sym,),
            ).fetchall()
            if rows:
                out[sym] = (
                    np.fromiter((int(r[0]) for r in rows), dtype=np.int64, count=len(rows)),
                    np.fromiter((float(r[1]) for r in rows), dtype=np.float64, count=len(rows)),
                )
    return out


def _load_twelvedata_1h(db_path: Path | str) -> tuple[np.ndarray, np.ndarray]:
    path = Path(db_path)
    if not path.exists():
        return np.empty(0, dtype=np.int64), np.empty(0, dtype=np.float64)
    q_p = urllib.parse.quote(str(path.resolve()), safe="/:")
    with closing(sqlite3.connect(f"file:{q_p}?mode=ro", uri=True, timeout=30.0)) as con:
        exists = con.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='xau_twelvedata_bars'"
        ).fetchone()
        if not exists:
            return np.empty(0, dtype=np.int64), np.empty(0, dtype=np.float64)
        rows = con.execute(
            "SELECT bar_epoch, close FROM xau_twelvedata_bars WHERE interval='1h' ORDER BY bar_epoch ASC"
        ).fetchall()
    if not rows:
        return np.empty(0, dtype=np.int64), np.empty(0, dtype=np.float64)
    return (
        np.fromiter((int(r[0]) for r in rows), dtype=np.int64, count=len(rows)),
        np.fromiter((float(r[1]) for r in rows), dtype=np.float64, count=len(rows)),
    )


def _compute_session_liquidity_features(
    grid_ep: np.ndarray,
    ep_1m: np.ndarray,
    h_1m: np.ndarray,
    l_1m: np.ndarray,
    c_1m: np.ndarray,
    spot: np.ndarray,
) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
    """Causal Asian session range (00:00-07:00 UTC), position, sweep, and London/NY ORB."""
    n = len(grid_ep)
    asia_range_bps = np.zeros(n, dtype=np.float64)
    asia_pos = np.full(n, 0.5, dtype=np.float64)
    asia_sweep = np.zeros(n, dtype=np.float64)
    orb_break = np.zeros(n, dtype=np.float64)

    # Precompute daily Asian high/low (00:00-07:00 UTC) and DST-aware NY ORB (08:00-08:30 ET)
    asia_cache: dict[int, tuple[float, float]] = {}
    orb_cache: dict[int, tuple[float, float]] = {}
    ep_1m_close = ep_1m + 60

    for i in range(n):
        ep = int(grid_ep[i])
        day_start = (ep // 86_400) * 86_400
        utc_sec = ep - day_start
        dt_ny = datetime.fromtimestamp(ep, tz=timezone.utc).astimezone(NY_TZ)
        ny_day_key = int(dt_ny.strftime("%Y%m%d"))
        ny_sec = dt_ny.hour * 3_600 + dt_ny.minute * 60 + dt_ny.second

        if day_start not in asia_cache:
            a0 = int(np.searchsorted(ep_1m_close, day_start, side="right"))
            a1 = int(np.searchsorted(ep_1m_close, day_start + 7 * 3_600, side="right"))
            if a1 > a0 + 5:
                hs = h_1m[a0:a1]
                ls = l_1m[a0:a1]
                mok = np.isfinite(hs) & np.isfinite(ls) & (hs > 0) & (ls > 0)
                if np.any(mok):
                    asia_cache[day_start] = (float(np.max(hs[mok])), float(np.min(ls[mok])))
                else:
                    asia_cache[day_start] = (np.nan, np.nan)
            else:
                asia_cache[day_start] = (np.nan, np.nan)

        if ny_day_key not in orb_cache:
            orb_start_dt = dt_ny.replace(hour=8, minute=0, second=0, microsecond=0)
            orb_s = int(orb_start_dt.timestamp())
            b0 = int(np.searchsorted(ep_1m_close, orb_s, side="right"))
            b1 = int(np.searchsorted(ep_1m_close, orb_s + 1_800, side="right"))
            if b1 > b0 + 2:
                hs = h_1m[b0:b1]
                ls = l_1m[b0:b1]
                mok = np.isfinite(hs) & np.isfinite(ls) & (hs > 0) & (ls > 0)
                if np.any(mok):
                    orb_cache[ny_day_key] = (float(np.max(hs[mok])), float(np.min(ls[mok])))
                else:
                    orb_cache[ny_day_key] = (np.nan, np.nan)
            else:
                orb_cache[ny_day_key] = (np.nan, np.nan)

        # STRICT CAUSALITY: expose Asian range after 07:00 UTC and reset at 17:00 ET maintenance
        if utc_sec >= 7 * 3_600 and ny_sec < 17 * 3_600:
            ah, al = asia_cache[day_start]
            if np.isfinite(ah) and np.isfinite(al) and ah > al and spot[i] > 0:
                mid = 0.5 * (ah + al)
                asia_range_bps[i] = (ah - al) / mid * 10_000.0
                asia_pos[i] = max(-1.5, min(2.5, (spot[i] - al) / (ah - al)))
                if spot[i] > ah:
                    asia_sweep[i] = 1.0
                elif spot[i] < al:
                    asia_sweep[i] = -1.0

        # STRICT CAUSALITY: expose London/NY Overlap ORB during 08:30-16:59 ET only (resets at 17:00 ET)
        if 8 * 3_600 + 1_800 <= ny_sec < 17 * 3_600:
            oh, ol = orb_cache[ny_day_key]
            if np.isfinite(oh) and np.isfinite(ol) and oh > ol:
                if spot[i] > oh:
                    orb_break[i] = 1.0
                elif spot[i] < ol:
                    orb_break[i] = -1.0

    return asia_range_bps, asia_pos, asia_sweep, orb_break


def build_xau_dataset(
    *,
    ohlcv_db: Path | str = V4_OHLCV_DB,
    intermarket_db: Path | str = V4_INTERMARKET_DB,
    xau_inst_db: Path | str = V4_XAU_INSTITUTIONAL_DB,
    grid_step_sec: int = 900,
    as_of_epoch: int | None = None,
) -> dict[str, Any]:
    """Build strictly causal 15m dataset for Desk 2 (Global XAU/USD)."""
    ep_x, o_x, h_x, l_x, c_x = load_series_1m(ohlcv_db, "XAUUSD")
    if as_of_epoch is not None:
        mx = (ep_x + 60) <= int(as_of_epoch)
        ep_x, o_x, h_x, l_x, c_x = ep_x[mx], o_x[mx], h_x[mx], l_x[mx], c_x[mx]
    if len(ep_x) == 0:
        raise ValueError("XAUUSD has no bars in v4_ohlcv_1m.sqlite3")

    t0 = (int(ep_x[0]) // grid_step_sec + 1) * grid_step_sec
    last_close = int(ep_x[-1]) + 60
    if as_of_epoch is not None:
        t1 = (min(int(as_of_epoch), last_close + 900) // grid_step_sec) * grid_step_sec
    else:
        t1 = (last_close // grid_step_sec) * grid_step_sec
    raw_grid = np.arange(t0, t1 + 1, grid_step_sec, dtype=np.int64)

    open_eps: list[int] = []
    sessions: list[str] = []
    for t in raw_grid:
        st = xau_market_state(int(t))
        if st.is_open:
            open_eps.append(int(t))
            sessions.append(st.session)

    cand_ep = np.asarray(open_eps, dtype=np.int64)
    spot, spot_age = _causal_lookup_series(ep_x, c_x, cand_ep, max_age_sec=900)
    valid = np.isfinite(spot) & (spot > 0.0)
    grid_ep = cand_ep[valid]
    spot = spot[valid]
    spot_age = spot_age[valid]
    sessions_arr = np.asarray(sessions, dtype=object)[valid]
    n = len(grid_ep)

    def ret_back(look_sec: int) -> np.ndarray:
        prev, _ = _causal_lookup_series(ep_x, c_x, grid_ep - look_sec, max_age_sec=max(900, look_sec // 2))
        out = np.zeros(n, dtype=np.float64)
        ok = np.isfinite(prev) & (prev > 0.0) & (spot > 0.0)
        out[ok] = np.clip(np.log(spot[ok] / prev[ok]) * 10_000.0, -500.0, 500.0)
        return out

    r5 = ret_back(300)
    r15 = ret_back(900)
    r60 = ret_back(3_600)
    r240 = ret_back(14_400)
    r1d = ret_back(86_400)

    vol_ewma = ewma_vol_bps(r15, span=20, floor_bps=2.5)
    pvol_1m = parkinson_vol_bps(h_x, l_x, window=30)
    pvol, _ = _causal_lookup_series(ep_x, pvol_1m, grid_ep, max_age_sec=900)
    # Match 1m Parkinson scale when falling back from 15m vol
    pvol = np.where(np.isfinite(pvol) & (pvol > 0), pvol, vol_ewma / math.sqrt(15.0))

    ema12 = ema_series(spot, 12)
    ema26 = ema_series(spot, 26)
    ema96 = ema_series(spot, 96)
    macd_bps = np.clip((ema12 - ema26) / np.maximum(spot, 1e-9) * 10_000.0, -300.0, 300.0)
    ema_trend_bps = np.clip((ema26 / np.maximum(ema96, 1e-9) - 1.0) * 10_000.0, -400.0, 400.0)
    rsi14 = compute_rsi(spot, 14)

    # Bollinger Band Width (compression vs expansion regime)
    bbw = np.zeros(n, dtype=np.float64)
    for i in range(n):
        sl = spot[max(0, i - 19) : i + 1]
        if len(sl) >= 5:
            m = float(np.mean(sl))
            if m > 0:
                bbw[i] = float(np.std(sl)) * 4.0 / m * 10_000.0
    bbw_z = rolling_zscore(bbw, window=64)

    asia_rng, asia_pos, asia_sweep, orb_brk = _compute_session_liquidity_features(
        grid_ep, ep_x, h_x, l_x, c_x, spot
    )

    # Closed Twelve Data 1h trend features with atomic hourly-bucket 1m fallback (zero TD-vs-1m skew!)
    td_ep, td_c = _load_twelvedata_1h(xau_inst_db)
    if as_of_epoch is not None and len(td_ep) > 0:
        m_td_aoe = (td_ep + 3_600) <= int(as_of_epoch)
        td_ep, td_c = td_ep[m_td_aoe], td_c[m_td_aoe]
    td_r1h = np.zeros(n, dtype=np.float64)
    td_r4h = np.zeros(n, dtype=np.float64)
    td_r24h = np.zeros(n, dtype=np.float64)
    hour_buckets = (grid_ep // 3_600) * 3_600
    x_1h_now, _ = _causal_lookup_series(ep_x, c_x, hour_buckets, max_age_sec=7_200, bar_width_sec=60)
    x_1h_1, _ = _causal_lookup_series(ep_x, c_x, hour_buckets - 3_600, max_age_sec=7_200, bar_width_sec=60)
    x_1h_4, _ = _causal_lookup_series(ep_x, c_x, hour_buckets - 14_400, max_age_sec=14_400, bar_width_sec=60)
    x_1h_24, _ = _causal_lookup_series(ep_x, c_x, hour_buckets - 86_400, max_age_sec=28_800, bar_width_sec=60)
    t_now = np.full(n, np.nan, dtype=np.float64)
    t_1h = np.full(n, np.nan, dtype=np.float64)
    t_4h = np.full(n, np.nan, dtype=np.float64)
    t_24h = np.full(n, np.nan, dtype=np.float64)
    if len(td_ep) > 0:
        td_open_m = np.array(
            [xau_market_state(int(t)).is_open and xau_market_state(int(t) + 3540).is_open for t in td_ep],
            dtype=bool,
        )
        td_ep_o = td_ep[td_open_m]
        td_c_o = td_c[td_open_m]
        if len(td_ep_o) > 0:
            t_now, _ = _causal_lookup_series(td_ep_o, td_c_o, hour_buckets, max_age_sec=7_200, bar_width_sec=3_600)
            t_1h, _ = _causal_lookup_series(td_ep_o, td_c_o, hour_buckets - 3_600, max_age_sec=7_200, bar_width_sec=3_600)
            t_4h, _ = _causal_lookup_series(td_ep_o, td_c_o, hour_buckets - 14_400, max_age_sec=14_400, bar_width_sec=3_600)
            t_24h, _ = _causal_lookup_series(td_ep_o, td_c_o, hour_buckets - 86_400, max_age_sec=28_800, bar_width_sec=3_600)

    def _atomic_ret(tn: np.ndarray, tp: np.ndarray, xn: np.ndarray, xp: np.ndarray, clip_abs: float) -> np.ndarray:
        use_td = np.isfinite(tn) & np.isfinite(tp) & (tn > 0) & (tp > 0)
        use_x = (~use_td) & np.isfinite(xn) & np.isfinite(xp) & (xn > 0) & (xp > 0)
        res = np.zeros(n, dtype=np.float64)
        res[use_td] = np.clip(np.log(tn[use_td] / tp[use_td]) * 10_000.0, -clip_abs, clip_abs)
        res[use_x] = np.clip(np.log(xn[use_x] / xp[use_x]) * 10_000.0, -clip_abs, clip_abs)
        return res

    td_r1h = _atomic_ret(t_now, t_1h, x_1h_now, x_1h_1, 300.0)
    td_r4h = _atomic_ret(t_now, t_4h, x_1h_now, x_1h_4, 400.0)
    td_r24h = _atomic_ret(t_now, t_24h, x_1h_now, x_1h_24, 800.0)
    td_now_merged = np.where(np.isfinite(t_now), t_now, np.where(np.isfinite(x_1h_now), x_1h_now, spot))
    td_z24 = rolling_zscore(td_now_merged, window=96)

    is_ldn_ny = np.asarray([1.0 if s == "S3_LDN_NY_OVERLAP" else 0.0 for s in sessions_arr], dtype=np.float64)
    is_london = np.asarray([1.0 if s == "S2_LONDON_AM" else 0.0 for s in sessions_arr], dtype=np.float64)
    is_asia = np.asarray([1.0 if s == "S1_ASIA" else 0.0 for s in sessions_arr], dtype=np.float64)
    ny_hours = np.asarray(
        [datetime.fromtimestamp(int(t), tz=timezone.utc).astimezone(NY_TZ).hour for t in grid_ep],
        dtype=np.float64,
    )

    r15_vn = r15 / vol_ewma
    r60_vn = r60 / vol_ewma

    X_pod1 = np.column_stack([
        r5 / vol_ewma,
        r15_vn,
        r60_vn,
        r240 / vol_ewma,
        r1d / vol_ewma,
        vol_ewma,
        pvol,
        macd_bps,
        ema_trend_bps,
        (rsi14 - 50.0) / 25.0,
        bbw_z,
        asia_rng,
        asia_pos,
        asia_sweep,
        orb_brk,
        td_r1h,
        td_r4h,
        td_r24h,
        td_z24,
        r60_vn * is_ldn_ny,
        r60_vn * is_asia,
        r15_vn * is_ldn_ny,
        np.sin(2.0 * math.pi * ny_hours / 24.0),
        np.cos(2.0 * math.pi * ny_hours / 24.0),
        is_asia,
        is_london,
        is_ldn_ny,
    ])
    pod1_names = [
        "ret5_vn", "ret15_vn", "ret60_vn", "ret240_vn", "ret1d_vn",
        "ewma_vol_bps", "parkinson_vol_bps", "macd_bps", "ema26_96_bps",
        "rsi14_centered", "bbw_z64", "asia_range_bps", "asia_pos",
        "asia_sweep", "orb_break", "td_1h_ret1h_bps", "td_1h_ret4h_bps",
        "td_1h_ret24h_bps", "td_z24", "ret60_x_ldn_ny", "ret60_x_asia",
        "ret15_x_ldn_ny", "ny_hour_sin", "ny_hour_cos",
        "is_asia", "is_london", "is_ldn_ny_overlap",
    ]

    # POD2: Intermarket macro (strictly completed hourly bars: bar_close = bar_epoch + 3600 <= grid_ep)
    im = _load_intermarket_1h(intermarket_db)
    im_cols: list[np.ndarray] = []
    im_names: list[str] = []
    im_r4_map: dict[str, np.ndarray] = {}
    spot_at_sym_close_map: dict[str, np.ndarray] = {}
    im_z96_map: dict[str, np.ndarray] = {}
    for sym in INTERMARKET_SYMBOLS:
        pair = im.get(sym)
        if pair is None:
            r1 = np.zeros(n, dtype=np.float64)
            r4 = np.zeros(n, dtype=np.float64)
            im_cols.extend([r1, r4])
            im_names.extend([f"{sym}_r1h_bps", f"{sym}_r4h_bps"])
            im_r4_map[sym] = r4
            if sym == "US10Y":
                im_cols.extend([np.zeros(n, dtype=np.float64), np.zeros(n, dtype=np.float64)])
                im_names.extend(["US10Y_r24h_bps", "US10Y_z96"])
            continue
        s_ep_raw, s_c_raw = pair
        if as_of_epoch is not None and len(s_ep_raw) > 0:
            m_im_aoe = (s_ep_raw + 3_600) <= int(as_of_epoch)
            s_ep_raw, s_c_raw = s_ep_raw[m_im_aoe], s_c_raw[m_im_aoe]
        # Per-symbol alignment: US10Y (^TNX) opens at 08:20 ET (% 600 == 0), others % 1800 == 0
        al_m = (s_ep_raw % 600) == 0 if sym == "US10Y" else (s_ep_raw % 1800) == 0
        s_ep, s_c = s_ep_raw[al_m], s_c_raw[al_m]
        c_now, c_age = _causal_lookup_series(s_ep, s_c, grid_ep, max_age_sec=86_400, bar_width_sec=3_600)
        c_1h, _ = _causal_lookup_series(s_ep, s_c, grid_ep - 3_600, max_age_sec=86_400, bar_width_sec=3_600)
        c_4h, _ = _causal_lookup_series(s_ep, s_c, grid_ep - 14_400, max_age_sec=86_400, bar_width_sec=3_600)
        r1 = np.zeros(n, dtype=np.float64)
        r4 = np.zeros(n, dtype=np.float64)
        if sym == "US10Y":
            # Yield change in absolute basis points: delta(yield_pct) * 100
            ok1 = np.isfinite(c_now) & np.isfinite(c_1h)
            ok4 = np.isfinite(c_now) & np.isfinite(c_4h)
            r1[ok1] = np.clip((c_now[ok1] - c_1h[ok1]) * 100.0, -50.0, 50.0)
            r4[ok4] = np.clip((c_now[ok4] - c_4h[ok4]) * 100.0, -80.0, 80.0)
        else:
            lim1 = 1_500.0 if sym == "VIX" else 500.0
            lim4 = 2_500.0 if sym == "VIX" else 800.0
            ok1 = np.isfinite(c_now) & np.isfinite(c_1h) & (c_1h > 0) & (c_now > 0)
            ok4 = np.isfinite(c_now) & np.isfinite(c_4h) & (c_4h > 0) & (c_now > 0)
            r1[ok1] = np.clip(np.log(c_now[ok1] / c_1h[ok1]) * 10_000.0, -lim1, lim1)
            r4[ok4] = np.clip(np.log(c_now[ok4] / c_4h[ok4]) * 10_000.0, -lim4, lim4)
        im_cols.extend([r1, r4])
        im_names.extend([f"{sym}_r1h_bps", f"{sym}_r4h_bps"])
        im_r4_map[sym] = r4
        if sym == "DXY":
            dxy_native_z = rolling_zscore(s_c, window=96)
            dz_grid, _ = _causal_lookup_series(s_ep, dxy_native_z, grid_ep, max_age_sec=86_400, bar_width_sec=3_600)
            im_z96_map["DXY"] = np.where(np.isfinite(dz_grid), dz_grid, 0.0)
        if sym in ("COMEX_GC", "SILVER"):
            # Strictly valid contemporaneous pair only (max_age=300s eliminates ±149 bps holiday spikes!)
            safe_age = np.where(np.isfinite(c_age), c_age, 0.0).astype(np.int64)
            sym_close_ep = np.where(np.isfinite(c_now) & np.isfinite(c_age), grid_ep - safe_age, -1)
            c_4h_sync, _ = _causal_lookup_series(s_ep, s_c, np.maximum(0, sym_close_ep - 14_400), max_age_sec=300, bar_width_sec=3_600)
            x_now_al, _ = _causal_lookup_series(ep_x, c_x, np.maximum(0, sym_close_ep), max_age_sec=300)
            x_4h_al, _ = _causal_lookup_series(ep_x, c_x, np.maximum(0, sym_close_ep - 14_400), max_age_sec=300)
            pair_spread = np.zeros(n, dtype=np.float64)
            valid_pair = (
                (sym_close_ep > 0)
                & np.isfinite(c_age) & (c_age <= 7_200.0)
                & np.isfinite(c_now) & np.isfinite(c_4h_sync) & (c_now > 0) & (c_4h_sync > 0)
                & np.isfinite(x_now_al) & np.isfinite(x_4h_al) & (x_now_al > 0) & (x_4h_al > 0)
            )
            if np.any(valid_pair):
                sym_r4_sync = np.clip(np.log(c_now[valid_pair] / c_4h_sync[valid_pair]) * 10_000.0, -800.0, 800.0)
                xau_r4_sync = np.clip(np.log(x_now_al[valid_pair] / x_4h_al[valid_pair]) * 10_000.0, -800.0, 800.0)
                if sym == "SILVER":
                    pair_spread[valid_pair] = np.clip(xau_r4_sync - sym_r4_sync, -500.0, 500.0)
                else:
                    # True COMEX-Spot basis jump is tiny; clip hard against stray holiday bars
                    pair_spread[valid_pair] = np.clip(sym_r4_sync - xau_r4_sync, -50.0, 50.0)
            spot_at_sym_close_map[sym] = pair_spread
        if sym == "US10Y":
            c_24h, _ = _causal_lookup_series(s_ep, s_c, grid_ep - 86_400, max_age_sec=86_400 * 2, bar_width_sec=3_600)
            r24 = np.zeros(n, dtype=np.float64)
            ok24 = np.isfinite(c_now) & np.isfinite(c_24h)
            r24[ok24] = np.clip((c_now[ok24] - c_24h[ok24]) * 100.0, -100.0, 100.0)
            us10y_native_z = rolling_zscore(s_c, window=96)
            uz_grid, _ = _causal_lookup_series(s_ep, us10y_native_z, grid_ep, max_age_sec=86_400, bar_width_sec=3_600)
            us10y_z = np.where(np.isfinite(uz_grid), uz_grid, 0.0)
            im_z96_map["US10Y"] = us10y_z
            im_cols.extend([r24, us10y_z])
            im_names.extend(["US10Y_r24h_bps", "US10Y_z96"])

    # Contemporaneously aligned cross-asset spreads (dimensionless z-score diff for US10Y vs DXY!)
    gs_ratio_r4 = spot_at_sym_close_map.get("SILVER", np.zeros(n))
    comex_minus_spot_r4 = spot_at_sym_close_map.get("COMEX_GC", np.zeros(n))
    us10y_minus_dxy_r4 = im_z96_map.get("US10Y", np.zeros(n)) - im_z96_map.get("DXY", np.zeros(n))
    im_cols.extend([
        gs_ratio_r4, comex_minus_spot_r4, us10y_minus_dxy_r4,
        r60, vol_ewma, is_ldn_ny,
        np.sin(2.0 * math.pi * ny_hours / 24.0),
        np.cos(2.0 * math.pi * ny_hours / 24.0),
    ])
    im_names.extend([
        "gold_silver_r4h_bps", "comex_minus_spot_r4h_bps", "us10y_minus_dxy_r4h_bps",
        "xau_r60_bps", "xau_vol_bps", "is_ldn_ny_overlap",
        "ny_hour_sin", "ny_hour_cos",
    ])
    X_pod2 = np.column_stack(im_cols)

    # Forward targets using signed post-target closed bars & open check (no maintenance crossings)
    targets: dict[int, np.ndarray] = {}
    for h_min in HORIZONS_MINUTES:
        fwd, _ = _causal_forward_target(
            ep_x, c_x, grid_ep, h_min * 60, max_lag_sec=600, bar_width_sec=60,
            is_open_fn=xau_market_state, check_continuity=True,
        )
        y = np.full(n, np.nan, dtype=np.float64)
        ok = np.isfinite(fwd) & (fwd > 0.0) & (spot > 0.0)
        y[ok] = np.clip(np.log(fwd[ok] / spot[ok]) * 10_000.0, -600.0, 600.0)
        targets[h_min] = y

    return {
        "desk_key": "XAU",
        "grid_epochs": grid_ep,
        "spot": spot,
        "spot_age_sec": spot_age,
        "warmup_weight": np.ones(n, dtype=np.float64),  # XAU has NO warmup damping
        "sessions": sessions_arr,
        "warmup_phases": np.full(n, "OPEN", dtype=object),
        "vol_60m_bps": vol_ewma * 2.0,
        "X_pod1": X_pod1,
        "pod1_names": pod1_names,
        "X_pod2": X_pod2,
        "pod2_names": im_names,
        "targets": targets,
    }


def build_xau_twelvedata_1h_dataset(
    *,
    xau_inst_db: Path | str = V4_XAU_INSTITUTIONAL_DB,
    intermarket_db: Path | str = V4_INTERMARKET_DB,
) -> dict[str, Any]:
    """Build 7-month institutional XAU/USD ``1h`` dataset (5,000 bars) for multi-slice validation.

    Evaluates horizons ``60m`` (1 bar) and ``240m`` (4 bars) using strictly closed bars.
    """
    path = Path(xau_inst_db)
    q_p = urllib.parse.quote(str(path.resolve()), safe="/:")
    with closing(sqlite3.connect(f"file:{q_p}?mode=ro", uri=True, timeout=30.0)) as con:
        rows = con.execute(
            """
            SELECT bar_epoch, open, high, low, close
            FROM xau_twelvedata_bars
            WHERE interval = '1h'
            ORDER BY bar_epoch ASC
            """
        ).fetchall()
    if len(rows) < 60:
        raise ValueError("Insufficient xau_twelvedata_bars (1h) rows")

    ep_all = np.fromiter((int(r[0]) for r in rows), dtype=np.int64, count=len(rows))
    h_all = np.fromiter((float(r[2]) for r in rows), dtype=np.float64, count=len(rows))
    l_all = np.fromiter((float(r[3]) for r in rows), dtype=np.float64, count=len(rows))
    c_all = np.fromiter((float(r[4]) for r in rows), dtype=np.float64, count=len(rows))

    # Filter strictly to open XAU hours at bar open & last open minute (t + 3540)
    open_mask = np.array([
        xau_market_state(int(t)).is_open and xau_market_state(int(t) + 3_540).is_open
        for t in ep_all
    ], dtype=bool)
    ep = ep_all[open_mask] + 3_600
    h_arr = h_all[open_mask]
    l_arr = l_all[open_mask]
    c = c_all[open_mask]
    n = len(ep)

    def time_ret(look_sec: int, max_age_sec: int) -> np.ndarray:
        prev, _ = _causal_lookup_series(ep, c, ep - look_sec, max_age_sec=max_age_sec, bar_width_sec=0)
        out = np.zeros(n, dtype=np.float64)
        ok = np.isfinite(prev) & (prev > 0.0) & (c > 0.0)
        out[ok] = np.clip(np.log(c[ok] / prev[ok]) * 10_000.0, -600.0, 600.0)
        return out

    r1 = time_ret(3_600, 600)
    r4 = time_ret(14_400, 600)
    r12 = time_ret(12 * 3_600, 3_600)
    r24 = time_ret(24 * 3_600, 7_200)
    vol = ewma_vol_bps(r1, span=16, floor_bps=5.0)
    pvol = parkinson_vol_bps(h_arr, l_arr, window=12)
    pvol = np.where(np.isfinite(pvol) & (pvol > 0), pvol, vol)
    ema12 = ema_series(c, 12)
    ema48 = ema_series(c, 48)
    ema_gap = np.clip((ema12 / np.maximum(ema48, 1e-9) - 1.0) * 10_000.0, -600.0, 600.0)
    rsi14 = compute_rsi(c, 14)
    z48 = rolling_zscore(c, window=48)

    ny_h = np.array([datetime.fromtimestamp(int(t), tz=timezone.utc).astimezone(NY_TZ).hour for t in ep], dtype=np.float64)
    is_ldn_ny = np.array([1.0 if xau_market_state(int(t)).session == "S3_LDN_NY_OVERLAP" else 0.0 for t in ep], dtype=np.float64)

    X_pod1 = np.column_stack([
        r1 / vol, r4 / vol, r12 / vol, r24 / vol, vol, pvol,
        ema_gap, (rsi14 - 50.0) / 25.0, z48,
        (r1 / vol) * is_ldn_ny, (r4 / vol) * is_ldn_ny,
        np.sin(2.0 * math.pi * ny_h / 24.0), np.cos(2.0 * math.pi * ny_h / 24.0),
        is_ldn_ny,
    ])
    pod1_names = [
        "r1h_vn", "r4h_vn", "r12h_vn", "r24h_vn", "ewma_vol", "pvol",
        "ema12_48_gap", "rsi14_c", "price_z48",
        "r1h_x_ldn_ny", "r4h_x_ldn_ny", "ny_h_sin", "ny_h_cos", "is_ldn_ny",
    ]

    # Intermarket macro aligned strictly <= t - 3600 (closed hourly bar)
    im = _load_intermarket_1h(intermarket_db)
    im_cols: list[np.ndarray] = []
    im_names: list[str] = []
    for sym in INTERMARKET_SYMBOLS:
        pair = im.get(sym)
        if pair is None:
            im_cols.extend([np.zeros(n), np.zeros(n)])
            im_names.extend([f"{sym}_r1h", f"{sym}_r4h"])
            continue
        s_ep_raw, s_c_raw = pair
        al_m = (s_ep_raw % 600) == 0 if sym == "US10Y" else (s_ep_raw % 1800) == 0
        s_ep, s_c = s_ep_raw[al_m], s_c_raw[al_m]
        cn, _ = _causal_lookup_series(s_ep, s_c, ep, max_age_sec=86_400, bar_width_sec=3_600)
        c1, _ = _causal_lookup_series(s_ep, s_c, ep - 3_600, max_age_sec=86_400, bar_width_sec=3_600)
        c4, _ = _causal_lookup_series(s_ep, s_c, ep - 14_400, max_age_sec=86_400, bar_width_sec=3_600)
        ir1 = np.zeros(n, dtype=np.float64)
        ir4 = np.zeros(n, dtype=np.float64)
        if sym == "US10Y":
            ok1 = np.isfinite(cn) & np.isfinite(c1)
            ok4 = np.isfinite(cn) & np.isfinite(c4)
            ir1[ok1] = np.clip((cn[ok1] - c1[ok1]) * 100.0, -50.0, 50.0)
            ir4[ok4] = np.clip((cn[ok4] - c4[ok4]) * 100.0, -80.0, 80.0)
        else:
            lim1 = 1_500.0 if sym == "VIX" else 500.0
            lim4 = 2_500.0 if sym == "VIX" else 800.0
            ok1 = np.isfinite(cn) & np.isfinite(c1) & (c1 > 0) & (cn > 0)
            ok4 = np.isfinite(cn) & np.isfinite(c4) & (c4 > 0) & (cn > 0)
            ir1[ok1] = np.clip(np.log(cn[ok1] / c1[ok1]) * 10_000.0, -lim1, lim1)
            ir4[ok4] = np.clip(np.log(cn[ok4] / c4[ok4]) * 10_000.0, -lim4, lim4)
        im_cols.extend([ir1, ir4])
        im_names.extend([f"{sym}_r1h", f"{sym}_r4h"])
    im_cols.extend([r1 / vol, is_ldn_ny, np.sin(2.0 * math.pi * ny_h / 24.0), np.cos(2.0 * math.pi * ny_h / 24.0)])
    im_names.extend(["r1h_vn", "is_ldn_ny", "ny_h_sin", "ny_h_cos"])
    X_pod2 = np.column_stack(im_cols)

    targets: dict[int, np.ndarray] = {}
    for h_min, step_bars in ((60, 1), (240, 4)):
        y = np.full(n, np.nan, dtype=np.float64)
        if n > step_bars:
            gap = ep[step_bars:] - ep[:-step_bars]
            # Strict horizon tolerance: reject 2h/5h maintenance-spanning returns and non-positive prices!
            ok_gap = (gap > 0) & (gap <= (step_bars * 3_600 + 600)) & (c[step_bars:] > 0.0) & (c[:-step_bars] > 0.0)
            ii = np.flatnonzero(ok_gap)
            y[ii] = np.clip(np.log(c[ii + step_bars] / c[ii]) * 10_000.0, -600.0, 600.0)
        targets[h_min] = y

    return {
        "desk_key": "XAU_TD_1H",
        "grid_epochs": ep,
        "spot": c,
        "X_pod1": X_pod1,
        "pod1_names": pod1_names,
        "X_pod2": X_pod2,
        "pod2_names": im_names,
        "targets": targets,
    }


def write_xau_sample_to_db(
    db_path: Path | str,
    *,
    dataset: Mapping[str, Any],
    horizon_min: int,
    indices: Sequence[int],
    pod1_preds: tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray],
    pod2_preds: tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray],
    pod3_preds: tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray] | None = None,
) -> int:
    init_desk_db(db_path)
    grid_ep = dataset["grid_epochs"]
    spot = dataset["spot"]
    sessions = dataset["sessions"]
    vol = dataset["vol_60m_bps"]
    ages = dataset["spot_age_sec"]

    with open_db(db_path) as con:
        for k, idx in enumerate(indices):
            ep = int(grid_ep[idx])
            sp = float(spot[idx])
            insert_market_state(
                con, origin_epoch=ep, desk_key="XAU",
                session=str(sessions[idx]), is_open=True,
                warmup_phase="OPEN", warmup_weight=1.0,
                spot_value=sp, spot_source="XAUUSD",
                bar_age_sec=float(ages[idx]), vol_bps_60m=float(vol[idx]),
            )
            insert_pod_signal(
                con, origin_epoch=ep, horizon_min=horizon_min, desk_key="XAU",
                pod_id="XAU_VOL_CLOCK", model_id="v4_vol_clock_1",
                pred_return_bps=0.0, pred_direction="NEUTRAL", pred_prob=0.5,
                origin_value=sp, is_directional_vote=False,
                features={"vol_60m_bps": float(vol[idx])},
            )
            for pod_id, model_id, bundle in (
                ("XAU_POD1_TECH_MTF", "v4_xau_tech_mtf_1", pod1_preds),
                ("XAU_POD2_INTERMARKET_24H", "v4_xau_intermarket_1", pod2_preds),
                *((("XAU_POD3_CHART_ANALOG", "v4_xau_analog_3v_1", pod3_preds),) if pod3_preds is not None else ()),
            ):
                pr = float(bundle[0][k])
                ql = min(pr, float(bundle[1][k]))
                qh = max(pr, float(bundle[2][k]))
                pb = float(bundle[3][k])
                insert_pod_signal(
                    con, origin_epoch=ep, horizon_min=horizon_min, desk_key="XAU",
                    pod_id=pod_id, model_id=model_id,
                    origin_value=sp,
                    pred_value=sp * math.exp(pr / 10_000.0),
                    pred_return_bps=pr,
                    pred_direction=coherent_direction(pr, pb, flat_bps=HORIZON_FLAT_BPS.get(horizon_min, 2.0)),
                    pred_prob=pb,
                    q10_bps=ql, q90_bps=qh,
                    is_directional_vote=True,
                )
        log_desk_audit(
            con, desk_key="XAU", level="INFO", event_code="PHASE2_SAMPLE_WRITE",
            message=f"wrote {len(indices)} rows for h={horizon_min}m",
        )
    return len(indices)
