"""Desk 1 — Herat USD (`HERAT`) V4.0 pod module.

Strict domain rules enforced:
- Sat-Thu 08:00-22:00 Tehran (`S1_3TAB`, `S2_2TAB`, `S3_TOM_USDT`)
- Friday 13:00-22:00 Tehran (`S3_FRI_TOM_USDT`; 08:00-12:59 CLOSED!)
- 15m dynamic morning warmup (`w=0.25` during warmup, `1.0` after); NO intraday reopen damping.
- Completely independent of Tehran bank/bazaar closures.

Pods:
- ``HERAT_POD1_TECH``: MTF vol-normalized returns, EWMA/Parkinson vol, RSI, EMA slope, range pos.
- ``HERAT_POD2_FLOW_3TAB``: 3-tab spreads + USDT/IRT basis/velocity + Herat offer/trade flow
  (supports ``use_trade_quantity_weights`` A/B toggle).
- ``HERAT_POD3_CHART_ANALOG``: 3-view multi-scale analog (View A Pure Shape, View B Context
  Chained, View C Companion `HERAT_PAPER_TODAY` / `HERAT_CASH`).
- ``HERAT_VOL_CLOCK``: Base infrastructure (`is_directional_vote=False`).
"""

from __future__ import annotations

from contextlib import closing
import math
from pathlib import Path
import sqlite3
import urllib.parse
from typing import Any, Mapping, Sequence

import numpy as np

from .clock_calendar import herat_market_state, tehran_clock_fields, tehran_day_epoch, to_tehran_dt
from .contracts import HORIZON_FLAT_BPS, HORIZONS_MINUTES, PRICE_BOUNDS, V4_ARCHIVE_CACHE_DIR, V4_OHLCV_DB
from .db_store import (
    init_desk_db,
    insert_market_state,
    insert_pod_signal,
    log_desk_audit,
    open_db,
)
from .modeling import (
    V4TabularPodModel,
    coherent_direction,
    compute_rsi,
    direction_from_bps,
    ema_series,
    ewma_vol_bps,
    parkinson_vol_bps,
    rolling_zscore,
)
from .offer_engine import scan_herat_stream_to_grid


def load_series_1m(
    ohlcv_db: Path | str,
    series_code: str,
) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
    q_db = urllib.parse.quote(str(Path(ohlcv_db).resolve()), safe="/:")
    with closing(sqlite3.connect(f"file:{q_db}?mode=ro", uri=True, timeout=30.0)) as con:
        rows = con.execute(
            """
            SELECT bar_epoch, open, high, low, close
            FROM minute_bars
            WHERE series_code = ?
            ORDER BY bar_epoch ASC
            """,
            (series_code,),
        ).fetchall()
    if not rows:
        empty = np.empty(0, dtype=np.float64)
        return np.empty(0, dtype=np.int64), empty, empty, empty, empty
    ep = np.fromiter((int(r[0]) for r in rows), dtype=np.int64, count=len(rows))
    o = np.fromiter((float(r[1]) for r in rows), dtype=np.float64, count=len(rows))
    h = np.fromiter((float(r[2]) for r in rows), dtype=np.float64, count=len(rows))
    l = np.fromiter((float(r[3]) for r in rows), dtype=np.float64, count=len(rows))
    c = np.fromiter((float(r[4]) for r in rows), dtype=np.float64, count=len(rows))
    return ep, o, h, l, c


def load_series_1m_flow(
    ohlcv_db: Path | str,
    series_code: str,
) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
    """Load closed 1m ``(bar_epoch, close, tick_count, buy_count, sell_count)`` arrays."""
    q_db = urllib.parse.quote(str(Path(ohlcv_db).resolve()), safe="/:")
    with closing(sqlite3.connect(f"file:{q_db}?mode=ro", uri=True, timeout=30.0)) as con:
        cols = {str(r[1]) for r in con.execute("PRAGMA table_info(minute_bars)").fetchall()}
        tk_expr = "tick_count" if "tick_count" in cols else "0.0"
        bc_expr = "buy_count" if "buy_count" in cols else "0.0"
        sc_expr = "sell_count" if "sell_count" in cols else "0.0"
        rows = con.execute(
            f"""
            SELECT bar_epoch, close, {tk_expr}, {bc_expr}, {sc_expr}
            FROM minute_bars
            WHERE series_code = ?
            ORDER BY bar_epoch ASC
            """,
            (series_code,),
        ).fetchall()
    if not rows:
        empty = np.empty(0, dtype=np.float64)
        return np.empty(0, dtype=np.int64), empty, empty, empty, empty
    ep = np.fromiter((int(r[0]) for r in rows), dtype=np.int64, count=len(rows))
    c = np.fromiter((float(r[1]) for r in rows), dtype=np.float64, count=len(rows))
    tk = np.fromiter((float(r[2] or 0.0) for r in rows), dtype=np.float64, count=len(rows))
    bc = np.fromiter((float(r[3] or 0.0) for r in rows), dtype=np.float64, count=len(rows))
    sc = np.fromiter((float(r[4] or 0.0) for r in rows), dtype=np.float64, count=len(rows))
    return ep, c, tk, bc, sc


def _causal_lookup_series(
    src_ep: np.ndarray,
    src_val: np.ndarray,
    grid_ep: np.ndarray,
    *,
    max_age_sec: int = 900,
    bar_width_sec: int = 60,
) -> tuple[np.ndarray, np.ndarray]:
    """Return ``(values, age_sec)`` using last **COMPLETED** bar (``bar_close <= grid_ep``).

    ``src_ep`` stores bar-OPEN epochs (e.g. 1m bars open at ``T`` close at ``T + 60``;
    1h bars close at ``T + 3600``). Passing ``bar_width_sec=0`` is only for already-closed
    timestamps (like ``resample_1m_to_5m_closes`` in V4.0.1).
    """
    n = len(grid_ep)
    vals = np.full(n, np.nan, dtype=np.float64)
    ages = np.full(n, np.inf, dtype=np.float64)
    if len(src_ep) == 0 or n == 0:
        return vals, ages
    close_ep = np.asarray(src_ep, dtype=np.int64) + int(bar_width_sec)
    pos = np.searchsorted(close_ep, grid_ep, side="right") - 1
    ok = pos >= 0
    idx = np.flatnonzero(ok)
    if len(idx) == 0:
        return vals, ages
    p = pos[idx]
    age = (grid_ep[idx] - close_ep[p]).astype(np.float64)
    fresh = age <= float(max_age_sec)
    vals[idx[fresh]] = src_val[p[fresh]]
    ages[idx] = age
    return vals, ages


def _causal_forward_target(
    src_ep: np.ndarray,
    src_val: np.ndarray,
    grid_ep: np.ndarray,
    horizon_sec: int,
    *,
    max_lag_sec: int = 300,
    bar_width_sec: int = 60,
    is_open_fn: Any | None = None,
    check_continuity: bool = False,
) -> tuple[np.ndarray, np.ndarray]:
    """Match earliest COMPLETED bar with signed post-target lag ``0 <= bar_close - tgt_ep <= max_lag_sec``."""
    n = len(grid_ep)
    vals = np.full(n, np.nan, dtype=np.float64)
    tgt_actual = np.full(n, -1, dtype=np.int64)
    if len(src_ep) == 0 or n == 0:
        return vals, tgt_actual
    close_ep = np.asarray(src_ep, dtype=np.int64) + int(bar_width_sec)
    tgt_ep = np.asarray(grid_ep, dtype=np.int64) + int(horizon_sec)
    pos = np.searchsorted(close_ep, tgt_ep, side="left")
    in_b = pos < len(close_ep)
    ii = np.flatnonzero(in_b)
    if len(ii) == 0:
        return vals, tgt_actual
    p = pos[ii]
    lag = close_ep[p] - tgt_ep[ii]
    lag_ok = (lag >= 0) & (lag <= int(max_lag_sec))
    ii = ii[lag_ok]
    p = p[lag_ok]
    if is_open_fn is not None and len(ii) > 0:
        # Check bar-open timestamp (close_ep - bar_width_sec) so exact session-close bars (22:00 / 17:00 ET) stay eligible!
        bw = int(bar_width_sec)
        if check_continuity:
            cont_ok = np.empty(len(ii), dtype=bool)
            for k_i in range(len(ii)):
                t_start = int(grid_ep[ii[k_i]])
                t_end_open = int(close_ep[p[k_i]]) - bw
                ok_row = bool(is_open_fn(t_end_open).is_open)
                if ok_row:
                    t_chk = t_start + 900
                    while t_chk < t_end_open:
                        if not bool(is_open_fn(t_chk).is_open):
                            ok_row = False
                            break
                        t_chk += 900
                cont_ok[k_i] = ok_row
            ii = ii[cont_ok]
            p = p[cont_ok]
        else:
            open_ok = np.array([bool(is_open_fn(int(close_ep[pi]) - bw).is_open) for pi in p], dtype=bool)
            ii = ii[open_ok]
            p = p[open_ok]
    vals[ii] = src_val[p]
    tgt_actual[ii] = close_ep[p]
    return vals, tgt_actual


def build_herat_dataset(
    *,
    ohlcv_db: Path | str = V4_OHLCV_DB,
    herat_cache_db: Path | str | None = None,
    grid_step_sec: int = 900,
    use_trade_quantity_weights: bool = False,
    as_of_epoch: int | None = None,
) -> dict[str, Any]:
    """Build strictly causal 15m dataset for Desk 1 (Herat USD) inside real open hours."""
    ep_h, _o, h_h, l_h, c_h = load_series_1m(ohlcv_db, "HERAT_PAPER_TOMORROW")
    ep_tod, _, _, _, c_tod = load_series_1m(ohlcv_db, "HERAT_PAPER_TODAY")
    ep_cash, _, _, _, c_cash = load_series_1m(ohlcv_db, "HERAT_CASH")
    ep_usdt, _, _, _, c_usdt = load_series_1m(ohlcv_db, "USDT_IRT")

    if as_of_epoch is not None:
        aoe = int(as_of_epoch)
        mh = (ep_h + 60) <= aoe
        ep_h, h_h, l_h, c_h = ep_h[mh], h_h[mh], l_h[mh], c_h[mh]
        mt = (ep_tod + 60) <= aoe
        ep_tod, c_tod = ep_tod[mt], c_tod[mt]
        mc = (ep_cash + 60) <= aoe
        ep_cash, c_cash = ep_cash[mc], c_cash[mc]
        mu = (ep_usdt + 60) <= aoe
        ep_usdt, c_usdt = ep_usdt[mu], c_usdt[mu]

    if len(ep_h) == 0:
        raise ValueError("HERAT_PAPER_TOMORROW has no bars in v4_ohlcv_1m.sqlite3")

    t0 = (int(ep_h[0]) // grid_step_sec + 1) * grid_step_sec
    last_close = int(ep_h[-1]) + 60
    if as_of_epoch is not None:
        t1 = (min(int(as_of_epoch), last_close + 900) // grid_step_sec) * grid_step_sec
    else:
        t1 = (last_close // grid_step_sec) * grid_step_sec
    raw_grid = np.arange(t0, t1 + 1, grid_step_sec, dtype=np.int64)

    # Filter strictly to V4 Herat open hours using causal prefix print anchors (no lookahead!)
    # Prefer raw herat_offers timestamps (3rd-print anchor) when available; fallback to 1m bars.
    open_eps: list[int] = []
    w_weights: list[float] = []
    sessions: list[str] = []
    warmup_phases: list[str] = []
    ep_h_close = ep_h + 60
    anchor_eps = ep_h_close
    hr_anchor_db = Path(herat_cache_db) if herat_cache_db is not None else (V4_ARCHIVE_CACHE_DIR / "herat_offers_4m.sqlite3")
    if hr_anchor_db.exists():
        try:
            q_hr = urllib.parse.quote(str(hr_anchor_db.resolve()), safe="/:")
            with closing(sqlite3.connect(f"file:{q_hr}?mode=ro", uri=True, timeout=15.0)) as _hc:
                if as_of_epoch is not None:
                    raw_rows = _hc.execute(
                        """
                        SELECT DISTINCT occurred_epoch FROM herat_offers
                        WHERE occurred_epoch IS NOT NULL AND occurred_epoch > 0
                          AND price_toman IS NOT NULL AND price_toman BETWEEN ? AND ?
                          AND UPPER(COALESCE(settlement, '')) = 'TOMORROW'
                          AND UPPER(COALESCE(trade_form, '')) = 'PAPER_NORMAL'
                          AND occurred_epoch <= ?
                        ORDER BY occurred_epoch ASC
                        """,
                        (PRICE_BOUNDS["HERAT"][0], PRICE_BOUNDS["HERAT"][1], int(as_of_epoch)),
                    ).fetchall()
                else:
                    raw_rows = _hc.execute(
                        """
                        SELECT DISTINCT occurred_epoch FROM herat_offers
                        WHERE occurred_epoch IS NOT NULL AND occurred_epoch > 0
                          AND price_toman IS NOT NULL AND price_toman BETWEEN ? AND ?
                          AND UPPER(COALESCE(settlement, '')) = 'TOMORROW'
                          AND UPPER(COALESCE(trade_form, '')) = 'PAPER_NORMAL'
                        ORDER BY occurred_epoch ASC
                        """,
                        (PRICE_BOUNDS["HERAT"][0], PRICE_BOUNDS["HERAT"][1]),
                    ).fetchall()
            if raw_rows:
                anchor_eps = np.asarray([int(r[0]) for r in raw_rows], dtype=np.int64)
        except Exception:
            anchor_eps = ep_h_close
    for t in raw_grid:
        ti = int(t)
        # Start anchor slice at nominal session open (-10m) so stray 00:00-07:49 bars never starve warmup
        dt_ti = to_tehran_dt(ti)
        open_h = 13 if dt_ti.weekday() == 4 else 8
        sess_start = tehran_day_epoch(dt_ti.date(), open_h, 0, 0) - 600
        p0 = int(np.searchsorted(anchor_eps, sess_start, side="left"))
        p1 = int(np.searchsorted(anchor_eps, ti, side="right"))
        recent = anchor_eps[p0:min(p1, p0 + 8)] if p1 > p0 else None
        if recent is None and anchor_eps is not ep_h_close:
            b0 = int(np.searchsorted(ep_h_close, sess_start, side="left"))
            b1 = int(np.searchsorted(ep_h_close, ti, side="right"))
            recent = ep_h_close[b0:min(b1, b0 + 8)] if b1 > b0 else None
        st = herat_market_state(ti, recent_print_epochs=recent)
        if st.is_open:
            open_eps.append(ti)
            w_weights.append(float(st.warmup_weight))
            sessions.append(st.session)
            warmup_phases.append(st.phase)

    cand_ep = np.asarray(open_eps, dtype=np.int64)
    spot, spot_age = _causal_lookup_series(ep_h, c_h, cand_ep, max_age_sec=900)
    valid = np.isfinite(spot) & (spot > 0.0)
    grid_ep = cand_ep[valid]
    spot = spot[valid]
    spot_age = spot_age[valid]
    warmup_w = np.asarray(w_weights, dtype=np.float64)[valid]
    sessions_arr = np.asarray(sessions, dtype=object)[valid]
    phases_arr = np.asarray(warmup_phases, dtype=object)[valid]

    n = len(grid_ep)
    # 1m returns & vol proxies sampled causally with tight staleness caps
    def ret_back_with_mask(look_sec: int) -> tuple[np.ndarray, np.ndarray]:
        prev, _ = _causal_lookup_series(
            ep_h, c_h, grid_ep - look_sec, max_age_sec=min(3_600, max(600, look_sec // 3))
        )
        out = np.zeros(n, dtype=np.float64)
        ok = np.isfinite(prev) & (prev > 0.0) & (spot > 0.0)
        out[ok] = np.clip(np.log(spot[ok] / prev[ok]) * 10_000.0, -500.0, 500.0)
        return out, ok

    def ret_back(look_sec: int) -> np.ndarray:
        return ret_back_with_mask(look_sec)[0]

    r5 = ret_back(300)
    r15 = ret_back(900)
    r60, r60_ok = ret_back_with_mask(3_600)
    r240 = ret_back(14_400)
    r1d = ret_back(86_400)

    vol_ewma = ewma_vol_bps(r15, span=16, floor_bps=3.0)
    pvol_1m = parkinson_vol_bps(h_h, l_h, window=30)
    pvol, _ = _causal_lookup_series(ep_h, pvol_1m, grid_ep, max_age_sec=1_200)
    # Scale 15m vol down by sqrt(15) for 1m Parkinson fallback (prevents 4x spikes!)
    pvol = np.where(np.isfinite(pvol) & (pvol > 0), pvol, vol_ewma / math.sqrt(15.0))

    ema12 = ema_series(spot, 12)
    ema48 = ema_series(spot, 48)
    ema_gap_bps = np.clip((ema12 / np.maximum(ema48, 1e-9) - 1.0) * 10_000.0, -400.0, 400.0)
    rsi14 = compute_rsi(spot, period=14)
    z48 = rolling_zscore(spot, window=48)

    hours = np.empty(n, dtype=np.float64)
    wdays = np.empty(n, dtype=np.float64)
    for i in range(n):
        clk = tehran_clock_fields(int(grid_ep[i]))
        hours[i] = float(clk["tehran_hour"])
        wdays[i] = float(clk["jalali_weekday"])

    # POD1 TECH matrix
    X_pod1 = np.column_stack([
        r5 / vol_ewma,
        r15 / vol_ewma,
        r60 / vol_ewma,
        r240 / vol_ewma,
        r1d / vol_ewma,
        vol_ewma,
        pvol,
        ema_gap_bps,
        (rsi14 - 50.0) / 25.0,
        z48,
        np.sin(2.0 * math.pi * hours / 24.0),
        np.cos(2.0 * math.pi * hours / 24.0),
        wdays / 6.0,
        warmup_w,
    ])
    pod1_names = [
        "ret5_vn", "ret15_vn", "ret60_vn", "ret240_vn", "ret1d_vn",
        "ewma_vol_bps", "parkinson_vol_bps", "ema12_48_gap_bps",
        "rsi14_centered", "price_z48", "hour_sin", "hour_cos",
        "jalali_wd_norm", "warmup_weight",
    ]

    # POD2: 3-tab spreads + USDT/IRT basis & velocity + Herat offer/trade flow
    usdt_now, _ = _causal_lookup_series(ep_usdt, c_usdt, grid_ep, max_age_sec=900)
    usdt_15, _ = _causal_lookup_series(ep_usdt, c_usdt, grid_ep - 900, max_age_sec=1_200)
    usdt_60, _ = _causal_lookup_series(ep_usdt, c_usdt, grid_ep - 3_600, max_age_sec=1_800)
    usdt_prem_bps = np.where(
        np.isfinite(usdt_now) & (usdt_now > 0),
        np.clip((usdt_now / spot - 1.0) * 10_000.0, -800.0, 800.0),
        0.0,
    )
    usdt_r15 = np.where(
        np.isfinite(usdt_now) & np.isfinite(usdt_15) & (usdt_now > 0) & (usdt_15 > 0),
        np.clip(np.log(usdt_now / usdt_15) * 10_000.0, -400.0, 400.0),
        0.0,
    )
    usdt_r60_ok = np.isfinite(usdt_now) & np.isfinite(usdt_60) & (usdt_now > 0) & (usdt_60 > 0)
    usdt_r60 = np.where(
        usdt_r60_ok,
        np.clip(np.log(usdt_now / usdt_60) * 10_000.0, -500.0, 500.0),
        0.0,
    )
    usdt_prem_z = rolling_zscore(usdt_prem_bps, window=48)
    basis_lead = np.where(usdt_r60_ok & r60_ok, usdt_r60 - r60, 0.0)

    tod_now, _ = _causal_lookup_series(ep_tod, c_tod, grid_ep, max_age_sec=1_800)
    cash_now, _ = _causal_lookup_series(ep_cash, c_cash, grid_ep, max_age_sec=1_800)
    tab_tom_tod_bps = np.where(
        np.isfinite(tod_now) & (tod_now > 0), np.clip((spot / tod_now - 1.0) * 10_000.0, -500.0, 500.0), 0.0
    )
    tab_tom_cash_bps = np.where(
        np.isfinite(cash_now) & (cash_now > 0), np.clip((spot / cash_now - 1.0) * 10_000.0, -500.0, 500.0), 0.0
    )

    X_flow, flow_names = scan_herat_stream_to_grid(
        grid_ep,
        herat_cache_db=herat_cache_db or (V4_ARCHIVE_CACHE_DIR / "herat_offers_4m.sqlite3"),
        window_sec=900,
        use_trade_quantity_weights=use_trade_quantity_weights,
    )

    X_pod2 = np.column_stack([
        usdt_prem_bps,
        usdt_prem_z,
        usdt_r15,
        usdt_r60,
        basis_lead,
        tab_tom_tod_bps,
        tab_tom_cash_bps,
        X_flow,
        r15 / vol_ewma,
        vol_ewma,
    ])
    pod2_names = [
        "usdt_prem_bps", "usdt_prem_z48", "usdt_r15_bps", "usdt_r60_bps",
        "usdt_minus_herat_60m_bps", "tab_tom_tod_bps", "tab_tom_cash_bps",
        *flow_names, "ret15_vn", "ewma_vol_bps",
    ]

    # Forward targets for all 4 horizons using signed post-target closed bars & open check
    targets: dict[int, np.ndarray] = {}
    for h_min in HORIZONS_MINUTES:
        fwd, _ = _causal_forward_target(
            ep_h, c_h, grid_ep, h_min * 60, max_lag_sec=600, bar_width_sec=60, is_open_fn=herat_market_state
        )
        y = np.full(n, np.nan, dtype=np.float64)
        ok = np.isfinite(fwd) & (fwd > 0.0) & (spot > 0.0)
        y[ok] = np.clip(np.log(fwd[ok] / spot[ok]) * 10_000.0, -600.0, 600.0)
        targets[h_min] = y

    return {
        "desk_key": "HERAT",
        "grid_epochs": grid_ep,
        "spot": spot,
        "spot_age_sec": spot_age,
        "warmup_weight": warmup_w,
        "sessions": sessions_arr,
        "warmup_phases": phases_arr,
        "vol_60m_bps": vol_ewma * 2.0,
        "X_pod1": X_pod1,
        "pod1_names": pod1_names,
        "X_pod2": X_pod2,
        "pod2_names": pod2_names,
        "targets": targets,
    }


def write_herat_sample_to_db(
    db_path: Path | str,
    *,
    dataset: Mapping[str, Any],
    horizon_min: int,
    indices: Sequence[int],
    pod1_preds: tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray],
    pod2_preds: tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray],
    pod3_preds: tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray] | None = None,
) -> int:
    """Persist standardized 4-table Desk 1 rows to ``herat_v4_desk.sqlite3``."""
    init_desk_db(db_path)
    grid_ep = dataset["grid_epochs"]
    spot = dataset["spot"]
    w_w = dataset["warmup_weight"]
    sessions = dataset["sessions"]
    phases = dataset["warmup_phases"]
    vol = dataset["vol_60m_bps"]
    ages = dataset["spot_age_sec"]

    with open_db(db_path) as con:
        for k, idx in enumerate(indices):
            ep = int(grid_ep[idx])
            sp = float(spot[idx])
            insert_market_state(
                con,
                origin_epoch=ep,
                desk_key="HERAT",
                session=str(sessions[idx]),
                is_open=True,
                warmup_phase=str(phases[idx]),
                warmup_weight=float(w_w[idx]),
                spot_value=sp,
                spot_source="HERAT_PAPER_TOMORROW",
                bar_age_sec=float(ages[idx]),
                vol_bps_60m=float(vol[idx]),
            )
            insert_pod_signal(
                con, origin_epoch=ep, horizon_min=horizon_min, desk_key="HERAT",
                pod_id="HERAT_VOL_CLOCK", model_id="v4_vol_clock_1",
                pred_return_bps=0.0, pred_direction="NEUTRAL", pred_prob=0.5,
                origin_value=sp, warmup_weight=float(w_w[idx]), is_directional_vote=False,
                features={"vol_60m_bps": float(vol[idx])},
            )
            for pod_id, model_id, bundle in (
                ("HERAT_POD1_TECH", "v4_herat_tech_lgbm_1", pod1_preds),
                ("HERAT_POD2_FLOW_3TAB", "v4_herat_flow_lgbm_1", pod2_preds),
                *((("HERAT_POD3_CHART_ANALOG", "v4_herat_analog_3v_1", pod3_preds),) if pod3_preds is not None else ()),
            ):
                pr = float(bundle[0][k])
                ql = min(pr, float(bundle[1][k]))
                qh = max(pr, float(bundle[2][k]))
                pb = float(bundle[3][k])
                insert_pod_signal(
                    con, origin_epoch=ep, horizon_min=horizon_min, desk_key="HERAT",
                    pod_id=pod_id, model_id=model_id,
                    origin_value=sp,
                    pred_value=sp * math.exp(pr / 10_000.0),
                    pred_return_bps=pr,
                    pred_direction=coherent_direction(pr, pb, flat_bps=HORIZON_FLAT_BPS.get(horizon_min, 2.0)),
                    pred_prob=pb,
                    q10_bps=ql, q90_bps=qh,
                    warmup_weight=float(w_w[idx]),
                    is_directional_vote=True,
                )
        log_desk_audit(
            con, desk_key="HERAT", level="INFO", event_code="PHASE2_SAMPLE_WRITE",
            message=f"wrote {len(indices)} rows for h={horizon_min}m",
        )
    return len(indices)
