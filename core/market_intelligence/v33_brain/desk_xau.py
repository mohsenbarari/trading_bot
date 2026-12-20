"""V3.3 XAU (global gold) Specialist Desk engine (production Workstream B)."""

from __future__ import annotations

import math
import sqlite3
from pathlib import Path
from typing import Any, Mapping, Sequence

import numpy as np

from . import contracts, live_feeds
from .desk_common import (
    B0HuberCombiner, CausalPodScorecard, CLAMP_VOL_MULT, DeskTickResult,
    HorizonPrediction, MIN_SIGMA_BPS, PrunedVolNormLGBM,
    PyTorchSequenceRegressor, TabularRidgeModel, call_desk_head_llm, clip,
    compact_relay_summary, ema_series, filter_bars_causal,
    filter_offers_causal, is_xau_daily_maintenance, is_xau_market_open,
    is_xau_weekend_closed,
    latest_bar_at, make_horizon_prediction, normalize_bars_collection,
    normalize_macro_events, normalize_news_items, normalize_offer_stream,
    normalize_offers_collection, resample_bars, rolling_max, rolling_mean,
    rolling_min, rolling_std, rsi_from_returns, safe_div, safe_float, safe_int,
    sanitize_json, split_tag_for_epoch, ttl_for_horizon,
    vol_stratified_conformal,
)

DESK_KEY = "XAU"
POD1_MODEL = "XAU_POD1_MOMREV_GRU"
POD2_MODEL = "XAU_POD2_PAXG_INTERMARKET"
POD3_MODEL = "XAU_POD3_GLOBAL_MACRO_NEWS"
POD4_MODEL = "XAU_POD4_SESSION_TIME"
BRAIN_B0_MODEL = "XAU_DESK_BRAIN_B0"
BRAIN_COMBO_B_MODEL = "XAU_DESK_COMBO_B"
WEEKEND_CLOSED_MODEL = "XAU_WEEKEND_CLOSED"
MAINT_BREAK_MODEL = "XAU_MAINT_BREAK"

XAU_SERIES = "XAUUSD"
PAXG_KEYS = ("BINANCE_PAXG_PUBLIC_API", "PAXG_USD_PROXY")
SEQ_LEN = 64
SEQ_CHANNELS = 10

S1 = "S1_ASIA_22_07UTC"
S2 = "S2_LONDON_AM_07_12UTC"
S3 = "S3_LDN_NY_OVERLAP_12_17UTC"
S4 = "S4_NY_PM_17_21UTC"
SMAINT = "MAINT_OR_CLOSED"
SESSIONS = (S1, S2, S3, S4)

CR_REOPEN = "WEEKLY_REOPEN_SUN_MON"
CR_MACRO = "US_MACRO_WINDOW_12_15UTC"
CR_FOMC = "FOMC_LATE_NY_17_21UTC"
CR_FRI = "FRIDAY_CLOSE_RISK_17_21UTC"
CR_STD = "STANDARD_SESSION"
CLOCK_REGIMES = (CR_REOPEN, CR_MACRO, CR_FOMC, CR_FRI, CR_STD)

NEWS_TIER_L4 = "L4_KINETIC_WAR_SYSTEMIC_SHOCK"
NEWS_TIER_L3 = "L3_FED_US_MACRO_CB_GOLD"
NEWS_TIER_L2 = "L2_DXY_YIELDS_EQUITY_SAFEHAVEN"
NEWS_TIER_L1 = "L1_GOLD_COMMENTARY_RHETORIC"
NEWS_TIERS = (NEWS_TIER_L1, NEWS_TIER_L2, NEWS_TIER_L3, NEWS_TIER_L4)
NEWS_TTL = {NEWS_TIER_L4: 14400, NEWS_TIER_L3: 10800, NEWS_TIER_L2: 10800, NEWS_TIER_L1: 3600}
NEWS_WEIGHT = {NEWS_TIER_L4: 1.0, NEWS_TIER_L3: 0.85, NEWS_TIER_L2: 0.6, NEWS_TIER_L1: 0.2}
NEWS_HALF_LIFE = {NEWS_TIER_L4: 7200.0, NEWS_TIER_L3: 5400.0, NEWS_TIER_L2: 5400.0, NEWS_TIER_L1: 1800.0}
NEWS_LATENCY_SEC = 180

RISK_WORDS = ("war", "attack", "sanction", "crisis", "strike", "conflict", "invasion", "terror", "جنگ", "حمله", "تحریم")
RATE_CUT_WORDS = ("rate cut", "dovish", "stimulus", "qe", "easing", "کاهش نرخ")
RATE_HIKE_WORDS = ("rate hike", "hawkish", "tightening", "yield surge", "افزایش نرخ")
GOLD_BULL_WORDS = ("gold up", "gold rally", "safe haven", "safe-haven", "inflation", "weaker dollar", "dollar falls", "طلا", "رشد طلا")
GOLD_BEAR_WORDS = ("gold down", "gold slump", "stronger dollar", "dollar rises", "risk-on", "نزول طلا")
MACRO_CAT_WEIGHT = {"RED_TIER1": 1.0, "ORANGE_TIER2": 0.6, "YELLOW_TIER3": 0.3}
TICK_TAUS = (30.0, 120.0, 600.0, 3600.0)


def _default_spot_tokens() -> dict[str, float]:
    return {"spot": 0.0}


# ---------------------------------------------------------------------------
# Pod 1: XAU technical features + causal vol-norm MomRev / GRU-Attention
# ---------------------------------------------------------------------------
def _price_at(bars: Mapping[str, np.ndarray] | None, targets: np.ndarray) -> np.ndarray:
    out = np.full(len(targets), np.nan, dtype=np.float64)
    if not bars or len(bars.get("bar_epoch", [])) == 0:
        return out
    ep = np.asarray(bars["bar_epoch"], dtype=np.int64)
    cl = np.asarray(bars["close"], dtype=np.float64)
    idx = np.searchsorted(ep, np.asarray(targets, dtype=np.int64) - 60, side="right") - 1
    ok = idx >= 0
    out[ok] = cl[idx[ok]]
    return np.where(np.isfinite(out) & (out > 0), out, np.nan)


def _xau_gather(vals: np.ndarray, end_epoch: np.ndarray, origins: np.ndarray, default: float) -> np.ndarray:
    out = np.full(len(origins), float(default), dtype=np.float64)
    if len(end_epoch) == 0 or len(vals) == 0:
        return out
    idx = np.searchsorted(end_epoch, origins, side="right") - 1
    ok = idx >= 0
    if np.any(ok):
        arr = np.asarray(vals, dtype=np.float64)[idx[ok]]
        arr = np.where(np.isfinite(arr), arr, float(default))
        out[ok] = arr
    return out


def _xau_returns_bps(cl: np.ndarray, ep: np.ndarray, origins: np.ndarray, lag_min: int) -> np.ndarray:
    target = origins - int(lag_min) * 60
    p0 = _price_at({"bar_epoch": ep, "close": cl}, origins)
    p1 = _price_at({"bar_epoch": ep, "close": cl}, target)
    out = np.zeros(len(origins), dtype=np.float64)
    ok = np.isfinite(p0) & np.isfinite(p1) & (p0 > 0) & (p1 > 0)
    out[ok] = 10000.0 * np.log(p0[ok] / p1[ok])
    return np.clip(out, -1500.0, 1500.0)


XAU_TECH_NAMES = (
    [f"ret_{s}_bps" for s in ("5m", "15m", "30m", "60m", "120m", "240m", "720m")]
    + ["rsi_5m_14", "rsi_5m_28", "rsi_15m_14", "rsi_15m_28", "macd_hist_bps"]
    + ["bb_z_2h", "bb_z_6h", "bb_z_24h", "bb_z_72h"]
    + ["donchian_pos_6h", "donchian_pos_24h", "donchian_pos_72h"]
    + ["dist_daily_pivot_bps", "dist_london_open_bps"]
    + ["wick_upper_ratio_5m", "wick_lower_ratio_5m", "wick_asymmetry_5m",
       "body_ratio_5m", "range_bps_5m", "tick_count_ratio_30m_6h"]
    + [f"{p}_{nm}_bps" for nm in ("30m", "2h", "6h", "24h", "72h") for p in ("rv", "parkinson")]
    + ["rv_ratio_2h_24h", "rv_ratio_6h_72h", "variance_ratio_60m_5m",
       "variance_ratio_240m_60m", "vol_scale_bps", "sin_hour", "cos_hour"]
)


def _xau_tech_features_for_origins(
    bars: Mapping[str, np.ndarray] | None, origins: Sequence[int],
    spot: Sequence[float] | None = None,
) -> dict[str, Any]:
    origins_arr = np.asarray(origins, dtype=np.int64)
    n = len(origins_arr)
    bars_c = bars or {}
    ep = np.asarray(bars_c.get("bar_epoch", []), dtype=np.int64)
    cl = np.asarray(bars_c.get("close", []), dtype=np.float64)
    hg = np.asarray(bars_c.get("high", cl), dtype=np.float64)
    lo = np.asarray(bars_c.get("low", cl), dtype=np.float64)
    op = np.asarray(bars_c.get("open", cl), dtype=np.float64)
    tc = np.asarray(bars_c.get("tick_count", np.zeros(len(ep))), dtype=np.float64)
    cols: dict[str, np.ndarray] = {}
    p_now = np.asarray(spot, dtype=np.float64) if spot is not None else _price_at(bars_c, origins_arr)
    p_now = np.where(np.isfinite(p_now) & (p_now > 0), p_now, _price_at(bars_c, origins_arr))
    for lag, nm in ((5, "5m"), (15, "15m"), (30, "30m"), (60, "60m"),
                    (120, "120m"), (240, "240m"), (720, "720m")):
        p1 = _price_at(bars_c, origins_arr - lag * 60)
        r = np.zeros(n, dtype=np.float64)
        ok = np.isfinite(p_now) & np.isfinite(p1) & (p_now > 0) & (p1 > 0)
        r[ok] = 10000.0 * np.log(p_now[ok] / p1[ok])
        cols[f"ret_{nm}_bps"] = np.clip(np.where(np.isfinite(r), r, 0.0), -1500.0, 1500.0)
    b5 = resample_bars(bars_c, 300) if len(ep) else resample_bars({"bar_epoch": []}, 300)
    b15 = resample_bars(bars_c, 900) if len(ep) else resample_bars({"bar_epoch": []}, 900)
    end5 = np.asarray(b5.get("end_epoch", []), dtype=np.int64)
    c5 = np.asarray(b5.get("close", []), dtype=np.float64)
    o5 = np.asarray(b5.get("open", []), dtype=np.float64)
    h5 = np.asarray(b5.get("high", []), dtype=np.float64)
    l5 = np.asarray(b5.get("low", []), dtype=np.float64)
    B5 = len(c5)
    safe_c5 = np.maximum(c5, 1e-9)
    lr5 = np.zeros(B5, dtype=np.float64)
    if B5 > 1:
        lp5 = np.log(safe_c5)
        okg = np.diff(end5) <= 900
        rr = np.zeros(B5 - 1, dtype=np.float64)
        rr[okg] = 10000.0 * (lp5[1:][okg] - lp5[:-1][okg])
        lr5[1:] = rr
    for period in (14, 28):
        cols[f"rsi_5m_{period}"] = _xau_gather(rsi_from_returns(lr5, period), end5, origins_arr, 50.0)
    end15 = np.asarray(b15.get("end_epoch", []), dtype=np.int64)
    c15 = np.asarray(b15.get("close", []), dtype=np.float64)
    lr15 = np.zeros(len(c15), dtype=np.float64)
    if len(c15) > 1:
        lp15 = np.log(np.maximum(c15, 1e-9))
        okg = np.diff(end15) <= 2700
        rr = np.zeros(len(c15) - 1, dtype=np.float64)
        rr[okg] = 10000.0 * (lp15[1:][okg] - lp15[:-1][okg])
        lr15[1:] = rr
    for period in (14, 28):
        cols[f"rsi_15m_{period}"] = _xau_gather(rsi_from_returns(lr15, period), end15, origins_arr, 50.0)
    e12, e26 = ema_series(c5, 12), ema_series(c5, 26)
    macd = e12 - e26
    sig = ema_series(macd, 9)
    macd_hist = np.asarray(safe_div(10000.0 * (macd - sig), safe_c5), dtype=np.float64) if B5 else np.asarray([])
    cols["macd_hist_bps"] = np.clip(_xau_gather(macd_hist, end5, origins_arr, 0.0), -200.0, 200.0)

    def _empty_names() -> None:
        pass


    lp5_full = np.log(np.maximum(c5, 1e-9)) if B5 else np.asarray([], dtype=np.float64)
    for nm, k in (("2h", 24), ("6h", 72), ("24h", 288), ("72h", 864)):
        mu = rolling_mean(lp5_full, k) if B5 else np.asarray([])
        sd = rolling_std(lp5_full, k) if B5 else np.asarray([])
        z = np.asarray(safe_div(lp5_full - mu, np.maximum(sd, 1e-9)), dtype=np.float64) if B5 else np.asarray([])
        cols[f"bb_z_{nm}"] = np.clip(_xau_gather(z, end5, origins_arr, 0.0), -6.0, 6.0)
    for nm, k in (("6h", 72), ("24h", 288), ("72h", 864)):
        mx = rolling_max(c5, k) if B5 else np.asarray([])
        mn = rolling_min(c5, k) if B5 else np.asarray([])
        pos = np.asarray(safe_div(c5 - mn, np.maximum(mx - mn, 1e-9), 0.5), dtype=np.float64) if B5 else np.asarray([])
        cols[f"donchian_pos_{nm}"] = np.clip(_xau_gather(pos, end5, origins_arr, 0.5), 0.0, 1.0)
    day_start = (origins_arr // 86400) * 86400
    p_day = _price_at(bars_c, day_start)
    d_piv = np.zeros(n, dtype=np.float64)
    ok = np.isfinite(p_now) & np.isfinite(p_day) & (p_now > 0) & (p_day > 0)
    d_piv[ok] = 10000.0 * np.log(p_now[ok] / p_day[ok])
    cols["dist_daily_pivot_bps"] = np.clip(d_piv, -1000.0, 1000.0)
    lon_open = day_start + 7 * 3600
    lon_open = np.where(origins_arr < lon_open, lon_open - 86400, lon_open)
    p_lon = _price_at(bars_c, lon_open)
    d_lon = np.zeros(n, dtype=np.float64)
    ok = np.isfinite(p_now) & np.isfinite(p_lon) & (p_now > 0) & (p_lon > 0)
    d_lon[ok] = 10000.0 * np.log(p_now[ok] / p_lon[ok])
    cols["dist_london_open_bps"] = np.clip(d_lon, -1000.0, 1000.0)
    idx5 = np.searchsorted(end5, origins_arr, side="right") - 1 if B5 else np.full(n, -1)
    def _at5(arr: np.ndarray, default: float) -> np.ndarray:
        return _xau_gather(arr, end5, origins_arr, default)
    rng5 = np.maximum(h5 - l5, 1e-9) if B5 else np.asarray([])
    up5 = np.maximum(h5 - np.maximum(o5, c5), 0.0) if B5 else np.asarray([])
    dn5 = np.maximum(np.minimum(o5, c5) - l5, 0.0) if B5 else np.asarray([])
    cols["wick_upper_ratio_5m"] = _at5(up5 / rng5 if B5 else np.asarray([]), 0.0)
    cols["wick_lower_ratio_5m"] = _at5(dn5 / rng5 if B5 else np.asarray([]), 0.0)
    cols["wick_asymmetry_5m"] = _at5((up5 - dn5) / rng5 if B5 else np.asarray([]), 0.0)
    cols["body_ratio_5m"] = np.clip(_at5((c5 - o5) / rng5 if B5 else np.asarray([]), 0.0), -1.0, 1.0)
    cols["range_bps_5m"] = np.clip(_at5(10000.0 * rng5 / np.maximum(c5, 1e-9) if B5 else np.asarray([]), 0.0), 0.0, 1000.0)
    if len(ep):
        cum_tc = np.r_[0.0, np.cumsum(np.where(np.isfinite(tc), tc, 0.0))]
        i_T = np.searchsorted(ep, origins_arr - 60, side="right")
        i_30 = np.searchsorted(ep, origins_arr - 1860, side="right")
        i_6h = np.searchsorted(ep, origins_arr - 21660, side="right")
        tc30 = cum_tc[i_T] - cum_tc[i_30]
        tc6 = cum_tc[i_T] - cum_tc[i_6h]
        cols["tick_count_ratio_30m_6h"] = np.clip(tc30 / np.maximum(tc6 * (1800.0 / 21600.0), 1.0), 0.0, 10.0)
    else:
        cols["tick_count_ratio_30m_6h"] = np.zeros(n)
    pk_bar = 10000.0 * np.sqrt(np.maximum(np.log(np.maximum(h5, 1e-9) / np.maximum(l5, 1e-9)), 0.0) ** 2 / (4.0 * math.log(2.0))) if B5 else np.asarray([])
    rv_grid: dict[str, np.ndarray] = {}
    for nm, k in (("30m", 6), ("2h", 24), ("6h", 72), ("24h", 288), ("72h", 864)):
        sd = rolling_std(lr5, k) if B5 else np.asarray([])
        rv_grid[nm] = _xau_gather(sd, end5, origins_arr, 0.0)
        cols[f"rv_{nm}_bps"] = np.clip(rv_grid[nm], 0.0, 500.0)
        pv = rolling_mean(pk_bar * pk_bar, k) if B5 else np.asarray([])
        cols[f"parkinson_{nm}_bps"] = np.clip(_xau_gather(np.sqrt(np.maximum(pv, 0.0)), end5, origins_arr, 0.0), 0.0, 500.0)
    cols["rv_ratio_2h_24h"] = np.clip(rv_grid["2h"] / np.maximum(rv_grid["24h"], 1e-6), 0.05, 10.0)
    cols["rv_ratio_6h_72h"] = np.clip(rv_grid["6h"] / np.maximum(rv_grid["72h"], 1e-6), 0.05, 10.0)
    if B5 > 50:
        ret60_b = np.zeros(B5, dtype=np.float64)
        ret240_b = np.zeros(B5, dtype=np.float64)
        if B5 > 12:
            ret60_b[12:] = 10000.0 * (lp5_full[12:] - lp5_full[:-12])
        if B5 > 48:
            ret240_b[48:] = 10000.0 * (lp5_full[48:] - lp5_full[:-48])
        var5 = rolling_std(lr5, 288) ** 2
        var60 = rolling_std(ret60_b, 288) ** 2
        var240 = rolling_std(ret240_b, 288) ** 2
        vr60 = var60 / np.maximum(12.0 * var5, 1e-6)
        vr240 = var240 / np.maximum(4.0 * var60, 1e-6)
        cols["variance_ratio_60m_5m"] = np.clip(_xau_gather(vr60, end5, origins_arr, 1.0), 0.02, 10.0)
        cols["variance_ratio_240m_60m"] = np.clip(_xau_gather(vr240, end5, origins_arr, 1.0), 0.02, 10.0)
    else:
        cols["variance_ratio_60m_5m"] = np.ones(n)
        cols["variance_ratio_240m_60m"] = np.ones(n)
    cols["vol_scale_bps"] = np.clip(np.sqrt(rv_grid["2h"] ** 2 + rv_grid["6h"] ** 2), 8.0, 120.0)
    hour_frac = ((origins_arr % 86400).astype(np.float64)) / 3600.0
    ang = 2.0 * np.pi * hour_frac / 24.0
    cols["sin_hour"] = np.sin(ang)
    cols["cos_hour"] = np.cos(ang)
    X = np.column_stack([np.asarray(cols.get(nm, np.zeros(n)), dtype=np.float64) for nm in XAU_TECH_NAMES])
    X = np.clip(np.where(np.isfinite(X), X, 0.0), -1e7, 1e7)


    # Sequence tensor (N, 64, 10) over completed 5m bars
    X_seq = np.zeros((n, SEQ_LEN, SEQ_CHANNELS), dtype=np.float32)
    if B5 > 0:
        tc5 = np.asarray(b5.get("tick_count", np.zeros(B5)), dtype=np.float64)
        body5 = np.clip(safe_div(c5 - o5, np.maximum(h5 - l5, 1e-9)), -1.0, 1.0)
        rng_bps5 = 10000.0 * np.maximum(h5 - l5, 0.0) / np.maximum(c5, 1e-9)
        pk5 = 10000.0 * np.sqrt(np.maximum(np.log(np.maximum(h5, 1e-9) / np.maximum(l5, 1e-9)), 0.0) ** 2 / (4.0 * math.log(2.0)))
        e12_5 = ema_series(c5, 12)
        ema_gap5 = 10000.0 * (c5 - e12_5) / np.maximum(c5, 1e-9)
        rv30 = rolling_std(lr5, 6)
        rv6h = rolling_std(lr5, 72)
        vol_ratio = np.clip(rv30 / np.maximum(rv6h, 1e-6), 0.0, 5.0)
        mu_tc, sd_tc = rolling_mean(tc5, 288), rolling_std(tc5, 288)
        tc_z = np.clip((tc5 - mu_tc) / np.maximum(sd_tc, 1.0), -5.0, 5.0)
        hf = (end5 % 86400).astype(np.float64) / 3600.0
        ang5 = 2.0 * np.pi * hf / 24.0
        chan = np.zeros((B5, SEQ_CHANNELS), dtype=np.float64)
        chan[:, 1] = np.clip(lr5 / 20.0, -10.0, 10.0)
        chan[:, 2] = np.clip(pk5 / 20.0, 0.0, 10.0)
        chan[:, 3] = np.clip(rng_bps5 / 30.0, 0.0, 10.0)
        chan[:, 4] = body5
        chan[:, 5] = np.clip(ema_gap5 / 50.0, -10.0, 10.0)
        chan[:, 6] = vol_ratio
        chan[:, 7] = np.sin(ang5)
        chan[:, 8] = np.cos(ang5)
        chan[:, 9] = tc_z
        chan = np.where(np.isfinite(chan), chan, 0.0)
        for i in range(n):
            p = int(idx5[i])
            if p < 0 or p >= B5:
                continue
            sp = float(p_now[i]) if np.isfinite(p_now[i]) and p_now[i] > 0 else float(max(c5[p], 1e-9))
            lo_i = max(0, p - SEQ_LEN + 1)
            cnt = p - lo_i + 1
            sl = slice(SEQ_LEN - cnt, SEQ_LEN)
            block = chan[lo_i:p + 1].copy()
            rel = (c5[lo_i:p + 1] - sp) / sp * 1e4
            block[:, 0] = np.clip(rel / 50.0, -10.0, 10.0)
            block = np.where(np.isfinite(block), block, 0.0)
            X_seq[i, sl, :] = block.astype(np.float32)
    return {
        "X": X, "X_seq": X_seq, "feature_names": list(XAU_TECH_NAMES),
        "vol_scale_bps": cols["vol_scale_bps"],
        "ret_60m_bps": cols["ret_60m_bps"],
        "ret_240m_bps": cols["ret_240m_bps"],
        "variance_ratio_60m_5m": cols["variance_ratio_60m_5m"],
        "variance_ratio_240m_60m": cols["variance_ratio_240m_60m"],
        "spot": np.where(np.isfinite(p_now), p_now, 0.0),
    }



# ---------------------------------------------------------------------------
# Pod 2: PAXG/USD tick microstructure + optional Yahoo intermarket context
# ---------------------------------------------------------------------------
def _stream_last(st: Mapping[str, np.ndarray] | None, T: int, px_key: str = "price_usd") -> tuple[float, int | None]:
    if not st or len(st.get("epoch_s", [])) == 0:
        return float("nan"), None
    ep = np.asarray(st["epoch_s"], dtype=np.int64)
    px = np.asarray(st.get(px_key, st.get("price", [])), dtype=np.float64)
    if len(px) != len(ep):
        return float("nan"), None
    idx = int(np.searchsorted(ep, int(T), side="right")) - 1
    if idx < 0 or not math.isfinite(px[idx]) or px[idx] <= 0:
        return float("nan"), None
    return float(px[idx]), int(ep[idx])


def _paxg_ret_bps(st: Mapping[str, np.ndarray] | None, T: int, lag_s: int) -> float:
    p0, _ = _stream_last(st, T)
    p1, _ = _stream_last(st, T - int(lag_s))
    if not (math.isfinite(p0) and math.isfinite(p1) and p0 > 0 and p1 > 0):
        return 0.0
    return float(10000.0 * math.log(p0 / p1))


def _paxg_hawkes(st: Mapping[str, np.ndarray] | None, T: int) -> dict[str, float]:
    out: dict[str, float] = {}
    for tau in TICK_TAUS:
        for k in ("up", "down", "total"):
            out[f"hawkes_paxg_{k}_tau{int(tau)}"] = 0.0
    if not st or len(st.get("epoch_s", [])) < 2:
        return out
    ep = np.asarray(st["epoch_s"], dtype=np.int64)
    px = np.asarray(st.get("price_usd", st.get("price", [])), dtype=np.float64)
    hi = int(np.searchsorted(ep, int(T), side="right"))
    if hi < 2:
        return out
    ep = ep[:hi]; px = px[:hi]
    dp = np.diff(px)
    signs = np.sign(np.where(np.isfinite(dp), dp, 0.0))
    t_ev = ep[1:].astype(np.float64)
    dt = np.maximum(float(T) - t_ev, 0.0)
    recent = dt <= max(14400.0, 4 * max(TICK_TAUS))
    for tau in TICK_TAUS:
        decay = np.exp(-dt / float(tau)) * recent
        out[f"hawkes_paxg_up_tau{int(tau)}"] = float(np.sum(decay[signs > 0]))
        out[f"hawkes_paxg_down_tau{int(tau)}"] = float(np.sum(decay[signs < 0]))
        out[f"hawkes_paxg_total_tau{int(tau)}"] = float(np.sum(decay))
    return out


def _intermarket_features(store: Mapping[str, Mapping[str, np.ndarray]] | None, T: int, xau_spot: float) -> dict[str, float]:
    names = ("dxy_ret_24h", "dxy_z24h", "dxy_ret_6h", "us10y_chg_24h", "us10y_z24h",
             "us10y_chg_6h", "vix_level", "spx_ret_6h", "silver_ret_6h",
             "gs_ratio_z24h", "comex_basis_bps")
    out = {k: 0.0 for k in names}
    out["has_intermarket"] = 0.0
    out["gold_silver_ratio"] = 0.0
    if not store:
        return out
    vals: dict[str, tuple[float, float, float, float, float]] = {}

    def _get(key: str) -> tuple[float, float, float, float, float]:
        arrs = store.get(key)
        if not isinstance(arrs, Mapping):
            return 0.0, 0.0, 0.0, 0.0, 0.0
        avail = np.asarray(arrs.get("avail_epoch", arrs.get("open_epoch", [])), dtype=np.int64)
        close = np.asarray(arrs.get("close", []), dtype=np.float64)
        if len(avail) == 0 or len(avail) != len(close):
            return 0.0, 0.0, 0.0, 0.0, 0.0
        hi = int(np.searchsorted(avail, int(T), side="right"))
        if hi <= 0:
            return 0.0, 0.0, 0.0, 0.0, 0.0
        level = float(close[hi - 1])
        win = close[max(0, hi - 24):hi]
        win = win[np.isfinite(win) & (win > 0)]
        z24 = 0.0
        if len(win) >= 5:
            mu, sd = float(np.mean(win)), float(np.std(win))
            z24 = (level - mu) / sd if sd > 1e-9 else 0.0
        lag_idx = hi - 1 - 6
        prev = float(close[lag_idx]) if lag_idx >= 0 and close[lag_idx] > 0 else level
        ret6 = 10000.0 * math.log(level / prev) if level > 0 and prev > 0 else 0.0
        lag24_idx = hi - 1 - 24
        prev24 = float(close[lag24_idx]) if lag24_idx >= 0 and close[lag24_idx] > 0 else (float(win[0]) if len(win) else level)
        ret24 = 10000.0 * math.log(level / prev24) if level > 0 and prev24 > 0 else 0.0
        return level, z24, ret6, ret24, float(hi)

    has_any = False
    for key in ("DXY", "US10Y", "VIX", "SPX", "SILVER", "COMEX_GC"):
        v = _get(key)
        vals[key] = v
        if v[4] > 0:
            has_any = True
    if not has_any:
        return out
    out["has_intermarket"] = 1.0
    out["dxy_ret_24h"] = clip(vals["DXY"][3], -2000.0, 2000.0) / 50.0
    out["dxy_z24h"] = clip(vals["DXY"][1], -8.0, 8.0)
    out["dxy_ret_6h"] = clip(vals["DXY"][2], -1000.0, 1000.0) / 50.0
    out["us10y_chg_24h"] = clip(vals["US10Y"][3], -2000.0, 2000.0) / 20.0
    out["us10y_z24h"] = clip(vals["US10Y"][1], -8.0, 8.0)
    out["us10y_chg_6h"] = clip(vals["US10Y"][2], -1000.0, 1000.0) / 20.0
    out["vix_level"] = vals["VIX"][0]
    out["spx_ret_6h"] = clip(vals["SPX"][2], -1000.0, 1000.0) / 50.0
    out["silver_ret_6h"] = clip(vals["SILVER"][2], -2000.0, 2000.0) / 100.0
    silver = vals["SILVER"][0]
    if silver > 0 and xau_spot > 0:
        out["gold_silver_ratio"] = xau_spot / silver
        out["gs_ratio_z24h"] = clip(vals["COMEX_GC"][1] - vals["SILVER"][1], -8.0, 8.0) if vals["COMEX_GC"][4] > 0 else clip(-vals["SILVER"][1], -8.0, 8.0)
    comex = vals["COMEX_GC"][0]
    if comex > 0 and xau_spot > 0:
        out["comex_basis_bps"] = clip((comex / xau_spot - 1.0) * 1e4, -500.0, 500.0)
    return out



def _xau_pod2_features(
    paxg: Mapping[str, np.ndarray] | None,
    xau_spot: float,
    T: int,
    intermarket: Mapping[str, Mapping[str, np.ndarray]] | None = None,
) -> tuple[np.ndarray, list[str], dict[str, Any]]:
    vals: list[float] = []
    names: list[str] = []

    def add(name: str, value: Any) -> None:
        v = safe_float(value, 0.0)
        names.append(name)
        vals.append(v if math.isfinite(v) else 0.0)

    p_last, p_ep = _stream_last(paxg, int(T))
    paxg_z_1h = 0.0
    if paxg and math.isfinite(p_last) and p_last > 0 and len(paxg.get("epoch_s", [])) >= 3:
        ep_z = np.asarray(paxg["epoch_s"], dtype=np.int64)
        px_z = np.asarray(paxg.get("price_usd", paxg.get("price", [])), dtype=np.float64)
        hi_z = int(np.searchsorted(ep_z, int(T), side="right"))
        lo_z = int(np.searchsorted(ep_z[:hi_z], int(T) - 3600, side="left"))
        seg_z = px_z[lo_z:hi_z]
        seg_z = seg_z[np.isfinite(seg_z) & (seg_z > 0)]
        if len(seg_z) >= 3:
            mu_z, sd_z = float(np.mean(seg_z)), float(np.std(seg_z))
            if sd_z > 1e-9:
                paxg_z_1h = clip((p_last - mu_z) / sd_z, -6.0, 6.0)
    add("paxg_z_1h", paxg_z_1h)
    add("paxg_age_sec", min(float(T - p_ep), 100000.0) if p_ep is not None else 100000.0)
    for lag, nm in ((60, "1m"), (300, "5m"), (900, "15m"), (3600, "60m"), (14400, "240m")):
        add(f"paxg_ret_{nm}_bps", _paxg_ret_bps(paxg, int(T), lag))
    basis = 0.0
    if math.isfinite(p_last) and xau_spot > 0:
        basis = 10000.0 * math.log(p_last / xau_spot)
    add("paxg_basis_bps", clip(basis, -500.0, 500.0))
    vol60, jump, vol_scale = 34.8, 0.0, 34.8
    if paxg and len(paxg.get("epoch_s", [])) >= 3:
        ep = np.asarray(paxg["epoch_s"], dtype=np.int64)
        px = np.asarray(paxg.get("price_usd", paxg.get("price", [])), dtype=np.float64)
        side = np.asarray(paxg.get("side", np.ones(len(ep))), dtype=np.int8)
        hi = int(np.searchsorted(ep, int(T), side="right"))
        lo = int(np.searchsorted(ep[:hi], int(T) - 3600, side="left"))
        seg = px[lo:hi]
        seg = seg[np.isfinite(seg) & (seg > 0)]
        if len(seg) >= 3:
            r = np.diff(np.log(seg)) * 1e4
            rv_1h = float(np.sqrt(np.sum(r * r))) if len(r) else 34.8
            vol60 = rv_1h if math.isfinite(rv_1h) and rv_1h > 0 else 34.8
            if len(r) >= 4:
                rv = float(np.mean(r * r))
                bv = float(np.sum(np.abs(r[1:]) * np.abs(r[:-1])) * math.pi / 2.0 / max(1, len(r) - 1))
                jump = clip(1.0 - bv / max(rv, 1e-9), 0.0, 2.0)
            vol_scale = clip(max(vol60, 12.0), 8.0, 120.0)
        else:
            vol_scale = 34.8
        for W, nm in ((60, "60s"), (300, "300s"), (900, "900s")):
            lo_w = int(np.searchsorted(ep[:hi], int(T) - W, side="left"))
            add(f"paxg_count_{nm}", float(hi - lo_w))
        for W, nm in ((300, "300s"), (900, "900s")):
            lo_w = int(np.searchsorted(ep[:hi], int(T) - W, side="left"))
            sd = side[lo_w:hi]
            tot = max(1, int(len(sd)))
            add(f"paxg_net_imb_{nm}", float((int(np.sum(sd == 1)) - int(np.sum(sd == -1))) / tot))
    else:
        for W, nm in ((60, "60s"), (300, "300s"), (900, "900s")):
            add(f"paxg_count_{nm}", 0.0)
        for W, nm in ((300, "300s"), (900, "900s")):
            add(f"paxg_net_imb_{nm}", 0.0)
    add("paxg_vol_60m_bps", clip(vol60, 0.0, 300.0))
    add("paxg_jump_ratio_60m", jump)
    add("paxg_vol_scale_bps", vol_scale)
    hk = _paxg_hawkes(paxg, int(T))
    for tau in TICK_TAUS:
        for k in ("up", "down", "total"):
            add(f"hawkes_paxg_{k}_tau{int(tau)}", hk.get(f"hawkes_paxg_{k}_tau{int(tau)}", 0.0))
    add("weekend_paxg_gap_bps", clip(basis, -200.0, 200.0))
    im = _intermarket_features(intermarket, int(T), xau_spot)
    for key in ("dxy_ret_24h", "dxy_z24h", "dxy_ret_6h", "us10y_chg_24h", "us10y_z24h",
                "us10y_chg_6h", "vix_level", "spx_ret_6h", "silver_ret_6h",
                "gs_ratio_z24h", "comex_basis_bps", "has_intermarket"):
        add(key, im.get(key, 0.0))
    arr = np.asarray(vals, dtype=np.float64)
    arr = np.clip(np.where(np.isfinite(arr), arr, 0.0), -1e7, 1e7)
    has_im = bool(int(im.get("has_intermarket", 0.0)) == 1)
    diag = {
        "vol_scale_bps": vol_scale,
        "paxg_basis_bps": basis,
        "has_intermarket": has_im,
        "arch": "XAU2_6_Hybrid_Intermarket_Plus_Ticks" if has_im else "XAU2_1_PAXG_TickMicro_Only",
        "dxy_z": im.get("dxy_z24h", 0.0),
        "us10y_z": im.get("us10y_z24h", 0.0),
        "vix_level": im.get("vix_level", 0.0),
        "gold_silver_ratio": im.get("gold_silver_ratio", 0.0),
        "comex_basis_bps": im.get("comex_basis_bps", 0.0),
        "jump_ratio": jump,
    }
    return arr, names, diag



# ---------------------------------------------------------------------------
# Pod 3: global news + macro calendar (>=180s availability lag, no legacy module)
# ---------------------------------------------------------------------------
_XAU_RELEVANT = (
    "gold", "xau", "dollar", "dxy", "fed", "fomc", "inflation", "rate", "yield",
    "treasury", "silver", "copper", "platinum", "bullion", "comex", "lbma", "lme",
    "shanghai gold", "sge", "shfe", "gold etf", "gld", "oil", "brent", "wti",
    "crude", "opec", "eia", "natural gas", "lng", "sanction", "war", "attack",
    "tariff", "risk", "central bank", "pboc", "metal", "boj", "bank of japan",
    "ueda", "yen", "jpy", "japan", "jgb", "carry trade", "intervention", "ecb",
    "lagarde", "boe", "bank of england", "bailey", "snb", "boc", "rba",
    "cpi", "pce", "nfp", "payroll", "gdp", "pmi", "s&p 500", "nasdaq",
    "dow jones", "nikkei", "dax", "ftse", "hang seng", "csi 300", "wall street",
    "selloff", "sell-off", "vix", "طلا", "دلار", "ارز", "تحریم", "تورم", "ژاپن",
    "اوئدا", "فدرال رزرو", "نرخ بهره", "بانک مرکزی", "نفت", "بورس",
)
_XAU_YELLOW = ("celebrity", "movie", "football", "sport", "weather", "film", "video")
_XAU_L4_WORDS = ("war", "attack", "invasion", "sanction", "terror", "strike", "crisis",
                 "جنگ", "حمله", "تحریم")
_XAU_L3_WORDS = ("fed", "fomc", "rate cut", "rate hike", "policy rate", "rate decision",
                 "inflation", "cpi", "pce", "payroll", "nfp", "gdp", "central bank",
                 "boj", "bank of japan", "ueda", "ecb", "boe", "bank of england",
                 "pboc", "snb", "stimulus", "qe", "hawkish", "dovish", "intervention",
                 "comex", "lbma", "lme", "shanghai gold exchange", "opec+", "brent", "wti")
_XAU_L2_WORDS = ("dollar", "dxy", "yield", "treasury", "equity", "stock", "silver",
                 "copper", "oil", "crude", "eia", "natural gas", "risk-off", "yen",
                 "jpy", "jgb", "carry trade", "pmi", "tankan", "s&p 500", "nasdaq",
                 "nikkei", "dax", "ftse", "hang seng", "vix", "selloff")
_XAU_BULL_WORDS = ("gold up", "gold rally", "safe haven", "safe-haven", "weaker dollar",
                   "dollar falls", "rate cut", "dovish", "stimulus", "inflation", "war",
                   "attack", "sanction", "crisis", "intervention", "carry trade", "selloff",
                   "oil surge", "opec cut")
_XAU_BEAR_WORDS = ("gold down", "gold slump", "stronger dollar", "dollar rises", "rate hike",
                   "hawkish", "yield surge", "risk-on", "peace", "ceasefire", "boj hike")
_XAU_DENIAL = ("denies", "denied", "false", "rumor", "retraction", "تکذیب", "انکار")


def _strip_future_ai_fields(rec: Mapping[str, Any], T_cut: int | None) -> dict[str, Any]:
    out = dict(rec)
    if T_cut is None:
        return out
    ai_ep = safe_int(out.get("ai_analyzed_epoch"), 0)
    if ai_ep > int(T_cut):
        for k in list(out.keys()):
            if str(k).startswith("ai_"):
                out.pop(k, None)
    return out


def _gate_xau_news_item(rec: Mapping[str, Any]) -> dict[str, Any]:
    title = " ".join(str(rec.get("title") or "").split())
    body = " ".join(str(rec.get("body") or "").split())[:1000]
    text = f"{title} {body}".strip()
    low = text.lower()
    pub = safe_int(rec.get("published_epoch", rec.get("pub_epoch", 0)))
    effective = pub + NEWS_LATENCY_SEC
    if rec.get("available_epoch") is not None:
        effective = max(effective, safe_int(rec.get("available_epoch")))
    ai_ep = safe_int(rec.get("ai_analyzed_epoch"), 0)
    ai_rel = str(rec.get("ai_relevance") or "").upper()
    ai_cat = str(rec.get("ai_category") or "").upper()
    domain = str(rec.get("domain") or "GLOBAL").upper()
    explicit_kept = rec.get("is_kept")
    explicit_tier = str(rec.get("severity_tier") or rec.get("tier") or "")
    has_rel = any(k.lower() in low for k in _XAU_RELEVANT)
    ai_global_keep = (
        ai_ep > 0
        and ai_rel in ("HIGH", "MEDIUM")
        and ai_cat not in ("IRAN_FX_POLICY", "IRAN_GOLD_BAZAAR")
        and (domain == "GLOBAL" or ai_cat in ("FED_MACRO", "EQUITY_MARKETS", "METALS_EXCHANGE", "ENERGY_COMMODITIES", "GOLD_FLOW"))
    )
    yellow = any(k in low for k in _XAU_YELLOW) and not has_rel and not ai_global_keep
    ai_only_candidate = False
    ai_tier_boost: str | None = None
    if explicit_kept is not None:
        kept = bool(safe_int(explicit_kept, 0) == 1)
        tier = explicit_tier if explicit_tier in NEWS_TIERS else (NEWS_TIER_L2 if kept else "L0_DROP")
        drop_reason = None if kept else "EXPLICIT_DROP"
    else:
        kept = bool(text) and (has_rel or ai_global_keep) and not yellow
        drop_reason = None if kept else ("DROP_YELLOW" if yellow else "DROP_IRRELEVANT")
        if not kept:
            tier = "L0_DROP"
        else:
            if not has_rel and ai_global_keep:
                ai_only_candidate = True
            if any(w in low for w in _XAU_L4_WORDS):
                tier = NEWS_TIER_L4
            elif any(w in low for w in _XAU_L3_WORDS):
                tier = NEWS_TIER_L3
            elif any(w in low for w in _XAU_L2_WORDS):
                tier = NEWS_TIER_L2
            else:
                tier = NEWS_TIER_L1
            if ai_ep > 0 and ai_rel == "HIGH":
                ai_tier_boost = NEWS_TIER_L3
            elif ai_ep > 0 and ai_rel == "MEDIUM":
                ai_tier_boost = NEWS_TIER_L2
    if not kept:
        return {"kept": False, "drop_reason": drop_reason, "tier": "L0_DROP",
                "effective_pub_epoch": effective, "expiry_epoch": effective,
                "weight": 0.0, "ttl_sec": 0, "direction_sign": 0.0, "is_denial": False}
    direction = rec.get("direction_sign")
    if direction is not None:
        dsign = float(np.clip(safe_float(direction, 0.0), -1.0, 1.0))
    else:
        bull = any(w in low for w in _XAU_BULL_WORDS)
        bear = any(w in low for w in _XAU_BEAR_WORDS)
        dsign = 1.0 if (bull and not bear) else (-1.0 if (bear and not bull) else 0.0)
    denial = any(w in low for w in _XAU_DENIAL)
    if denial:
        dsign = 0.0
    weight = float(rec.get("weight", NEWS_WEIGHT.get(tier, 0.0)))
    ttl = int(rec.get("ttl_sec", NEWS_TTL.get(tier, 3600)))
    if ttl <= 0:
        ttl = NEWS_TTL.get(tier, 3600)
    out_item = {
        "kept": True, "drop_reason": None, "tier": tier, "weight": weight,
        "ttl_sec": ttl, "direction_sign": float(dsign), "is_denial": bool(denial),
        "effective_pub_epoch": int(effective), "expiry_epoch": int(effective + ttl),
        "cluster_id": rec.get("cluster_id", rec.get("raw_id", 0)),
        "raw_id": rec.get("raw_id", 0), "published_epoch": pub,
        "title": title[:160],
        "source_id": str(rec.get("source_id") or ""),
        "domain": domain,
        "ai_only_candidate": bool(ai_only_candidate),
        "ai_tier_boost": ai_tier_boost,
    }
    if ai_ep > 0:
        out_item.update({
            "ai_analyzed_epoch": ai_ep,
            "ai_relevance": ai_rel,
            "ai_category": ai_cat,
            "ai_xau_direction": str(rec.get("ai_xau_direction") or "").upper(),
            "ai_impact_magnitude": safe_float(rec.get("ai_impact_magnitude"), 0.0),
            "ai_confidence": safe_float(rec.get("ai_confidence"), 0.0),
            "ai_prob_up": safe_float(rec.get("ai_prob_up"), 0.0),
            "ai_prob_down": safe_float(rec.get("ai_prob_down"), 0.0),
            "ai_action_ladder": str(rec.get("ai_action_ladder") or "").upper(),
            "ai_event_status": str(rec.get("ai_event_status") or "").upper(),
            "ai_headline_fa": str(rec.get("ai_headline_fa") or "")[:180],
            "ai_why_important_fa": str(rec.get("ai_why_important_fa") or "")[:280],
            "ai_analysis_fa": str(rec.get("ai_analysis_fa") or "")[:360],
        })
    return out_item


def _prepare_xau_news(news: Any, T_cut: int | None = None) -> list[dict[str, Any]]:
    items = normalize_news_items(news, max_analyzed_epoch=T_cut)
    if T_cut is not None:
        items = [_strip_future_ai_fields(r, T_cut) for r in items if int(r["effective_pub_epoch"]) <= int(T_cut)]
    kept = []
    for rec in items:
        g = _gate_xau_news_item(rec)
        if g.get("kept"):
            kept.append(g)
    kept.sort(key=lambda r: (int(r["effective_pub_epoch"]), safe_int(r.get("raw_id"))))
    return kept



def _xau_macro_importance_weight(ev: Mapping[str, Any]) -> float:
    imp = str(ev.get("importance") or "").upper()
    return float(MACRO_CAT_WEIGHT.get(imp, 0.5))


def _xau_macro_half_life(ev: Mapping[str, Any]) -> float:
    cat = str(ev.get("event_category") or "").upper()
    arch = str(ev.get("archetype") or "").upper()
    imp = str(ev.get("importance") or "").upper()
    if "GOLD" in cat or "GOLD" in arch:
        return 28800.0
    if imp == "RED_TIER1":
        return 21600.0
    return 10800.0


def _xau_macro_surprise_sign(ev: Mapping[str, Any]) -> float:
    cat = str(ev.get("event_category") or "").upper()
    arch = str(ev.get("archetype") or "").upper()
    if "GOLD" in cat or "GOLD" in arch or "SENTIMENT" in arch:
        return 1.0
    if any(k in cat or k in arch for k in ("USD", "FED", "INFLATION", "EMPLOYMENT", "RETAIL")):
        return -1.0
    return -0.5


def _xau_macro_state_at(events: Sequence[Mapping[str, Any]], T: int) -> dict[str, Any]:
    """Strict causal macro state: pre-event schedule only + released surprises."""
    T_int = int(T)
    pre_shield = 0
    pre_strength = 0.0
    active_after = 0
    z_sum = 0.0
    impulse = 0.0
    upcoming_by_key: dict[tuple[str, int], tuple[tuple[int, int, int], int, dict[str, Any]]] = {}
    for raw in events:
        ep = safe_int(raw.get("event_epoch", 0))
        if ep <= 0:
            continue
        imp_str = str(raw.get("importance") or "").upper()
        imp_w = _xau_macro_importance_weight(raw)
        title_en = str(raw.get("title_en") or "")
        title_low = title_en.lower()
        is_key_cb_or_red = imp_str == "RED_TIER1" or any(
            k in title_low for k in ("rate", "boj", "fomc", "ecb", "boe", "pboc", "cpi", "inflation", "payroll", "nfp")
        )
        delta_ep = ep - T_int
        if 0 < delta_ep <= 2700:
            pre_shield = 1
            pre_strength = max(pre_strength, imp_w)
        elif is_key_cb_or_red and 2700 < delta_ep <= 21600:
            pre_strength = max(pre_strength, 0.65 * imp_w)
        elif is_key_cb_or_red and 21600 < delta_ep <= 86400:
            pre_strength = max(pre_strength, 0.35 * imp_w)
        elif is_key_cb_or_red and 86400 < delta_ep <= 259200:
            pre_strength = max(pre_strength, 0.15 * imp_w)

        if 0 < delta_ep <= 259200 and is_key_cb_or_red:
            country = str(raw.get("country") or "")
            ukey = (country, int(ep) // 3600)
            stage = (
                "CRITICAL_1H" if delta_ep <= 3600 else
                "IMMINENT_6H" if delta_ep <= 21600 else
                "BUILDUP_24H" if delta_ep <= 86400 else
                "WATCH_72H"
            )
            prio = (
                0 if imp_str == "RED_TIER1" else 1,
                0 if raw.get("forecast") is not None else 1,
                delta_ep,
            )
            prev_entry = upcoming_by_key.get(ukey)
            if prev_entry is None or prio < prev_entry[0]:
                upcoming_by_key[ukey] = (
                    prio,
                    delta_ep,
                    {
                        "country": country,
                        "title_en": title_en,
                        "importance": imp_str,
                        "hours_to_event": round(delta_ep / 3600.0, 1),
                        "stage": stage,
                        "forecast": raw.get("forecast"),
                        "previous": raw.get("previous"),
                    },
                )

        ia_ep = raw.get("initial_actual_epoch")
        z = raw.get("initial_surprise_z")
        if ia_ep is None or z is None:
            continue
        ia_ep_i = safe_int(ia_ep, -1)
        # >=180s availability lag; strictly never use future released data
        if ia_ep_i < 0 or ia_ep_i + 180 > T_int:
            continue
        age = float(T_int - (ia_ep_i + 180))
        hl = max(1.0, _xau_macro_half_life(raw))
        decay = 0.5 ** (age / hl)
        if decay >= 0.02:
            active_after += 1
            zf = safe_float(z, 0.0)
            z_sum += zf * decay * imp_w
            impulse += _xau_macro_surprise_sign(raw) * zf * decay * imp_w * 12.0
    upcoming_events = [
        v for _, _, v in sorted(upcoming_by_key.values(), key=lambda x: x[1])[:5]
    ]
    return {
        "pre_event_shield": int(pre_shield),
        "pre_event_shield_strength": float(pre_strength),
        "macro_active_count": int(active_after),
        "macro_initial_surprise_z": float(clip(z_sum, -50.0, 50.0)),
        "macro_impulse_bps": float(clip(impulse, -80.0, 80.0)),
        "upcoming_events": upcoming_events,
    }


def _xau_news_state_at(
    kept: Sequence[Mapping[str, Any]], T: int,
    macro_events: Sequence[Mapping[str, Any]] = (),
    xau_bars: Mapping[str, np.ndarray] | None = None,
) -> dict[str, Any]:
    T_int = int(T)
    active = [r for r in kept if int(r["effective_pub_epoch"]) <= T_int <= int(r["expiry_epoch"])]
    tier_dir = {t: 0.0 for t in NEWS_TIERS}
    tier_abs = {t: 0.0 for t in NEWS_TIERS}
    cluster_counts: dict[Any, int] = {}
    for r in active:
        cid = r.get("cluster_id")
        cluster_counts[cid] = cluster_counts.get(cid, 0) + 1
    corrob = 0.0
    novelty = 0
    for r in active:
        age = max(0.0, float(T_int - int(r["effective_pub_epoch"])))
        hl = max(1.0, NEWS_HALF_LIFE.get(str(r["tier"]), 3600.0))
        decay = math.exp(-age / hl)
        corr = max(1, int(cluster_counts.get(r.get("cluster_id"), 1)))
        corrob += max(0, corr - 1)
        boost = min(1.6, 1.0 + 0.15 * math.log1p(max(0, corr - 1)))
        mult = 0.0 if r.get("is_denial") else 1.0
        if age <= 1800:
            novelty = 1
        sign = safe_float(r.get("direction_sign"), 0.0)
        tier = str(r["tier"])
        eff_weight = safe_float(r.get("weight"), 0.0)
        ai_ep = safe_int(r.get("ai_analyzed_epoch"), 0)
        if r.get("ai_only_candidate") and not (0 < ai_ep <= T_int):
            continue
        if 0 < ai_ep <= T_int:
            ai_ev = str(r.get("ai_event_status") or "").upper()
            ai_rel = str(r.get("ai_relevance") or "").upper()
            if ai_ev in ("DENIED", "CANCELLED") or ai_rel == "NOISE":
                mult = 0.0
            else:
                boost_tier = r.get("ai_tier_boost")
                if boost_tier == NEWS_TIER_L3 and tier in (NEWS_TIER_L1, NEWS_TIER_L2):
                    tier = NEWS_TIER_L3
                    eff_weight = max(eff_weight, NEWS_WEIGHT.get(NEWS_TIER_L3, eff_weight))
                elif boost_tier == NEWS_TIER_L2 and tier == NEWS_TIER_L1:
                    tier = NEWS_TIER_L2
                    eff_weight = max(eff_weight, NEWS_WEIGHT.get(NEWS_TIER_L2, eff_weight))
                ai_dir = str(r.get("ai_xau_direction") or "").upper()
                ai_mag = float(clip(safe_float(r.get("ai_impact_magnitude"), 0.5), 0.0, 1.0))
                ai_conf = float(clip(safe_float(r.get("ai_confidence"), 0.6), 0.0, 1.0))
                if ai_dir == "BULLISH":
                    sign = max(0.4, ai_mag * max(0.5, ai_conf))
                elif ai_dir == "BEARISH":
                    sign = -max(0.4, ai_mag * max(0.5, ai_conf))
                elif ai_dir in ("NEUTRAL", "UNCERTAIN"):
                    p_up = safe_float(r.get("ai_prob_up"), 0.0)
                    p_dn = safe_float(r.get("ai_prob_down"), 0.0)
                    sign = float(clip((p_up - p_dn) * max(0.5, ai_conf), -1.0, 1.0))
        b = eff_weight * decay * boost * mult
        tier_dir[tier] = tier_dir.get(tier, 0.0) + b * sign
        tier_abs[tier] = tier_abs.get(tier, 0.0) + b * abs(sign)
    tape = 0.0
    if xau_bars is not None and len(xau_bars.get("bar_epoch", [])) > 0:
        ep = np.asarray(xau_bars["bar_epoch"], dtype=np.int64)
        cl = np.asarray(xau_bars["close"], dtype=np.float64)
        i0 = int(np.searchsorted(ep, T_int - 60, side="right")) - 1
        i1 = int(np.searchsorted(ep, T_int - 660, side="right")) - 1
        if i0 >= 0 and i1 >= 0 and cl[i0] > 0 and cl[i1] > 0:
            tape = float(clip(10000.0 * math.log(cl[i0] / cl[i1]), -100.0, 100.0))
    macro = _xau_macro_state_at(macro_events, T_int)
    feats = [
        tier_dir[NEWS_TIER_L1], tier_dir[NEWS_TIER_L2], tier_dir[NEWS_TIER_L3], tier_dir[NEWS_TIER_L4],
        math.log1p(max(0.0, corrob)), float(novelty), math.log1p(len(active)),
        macro["macro_active_count"], macro["macro_impulse_bps"],
        macro["macro_initial_surprise_z"], macro["pre_event_shield"],
        macro["pre_event_shield_strength"],
    ]
    vec = np.asarray(feats, dtype=np.float64)
    vec = np.where(np.isfinite(vec), vec, 0.0)
    top_active: list[dict[str, Any]] = []
    seen_titles: set[str] = set()
    seen_clusters: set[int] = set()
    for r in sorted(active, key=lambda item: int(item.get("effective_pub_epoch", 0)), reverse=True):
        title_str = str(r.get("title") or "").strip()[:140]
        if not title_str:
            continue
        title_norm = " ".join(title_str.lower().split())
        cid = safe_int(r.get("cluster_id"), 0)
        if title_norm in seen_titles:
            continue
        if cid > 0 and cid in seen_clusters:
            continue
        seen_titles.add(title_norm)
        if cid > 0:
            seen_clusters.add(cid)
        top_active.append(
            {
                "title": title_str,
                "tier": str(r.get("tier") or ""),
                "direction_sign": round(safe_float(r.get("direction_sign"), 0.0), 3),
            }
        )
        if len(top_active) >= 6:
            break
    ai_analyzed_news: list[dict[str, Any]] = []
    seen_ai_titles: set[str] = set()
    seen_ai_clusters: set[int] = set()
    ai_candidates = []
    for r in active:
        ai_ep = safe_int(r.get("ai_analyzed_epoch"), 0)
        ai_rel = str(r.get("ai_relevance") or "").upper()
        ai_ev = str(r.get("ai_event_status") or "").upper()
        if not (0 < ai_ep <= T_int) or ai_rel not in ("HIGH", "MEDIUM"):
            continue
        if ai_ev in ("DENIED", "CANCELLED"):
            continue
        rel_rank = 2 if ai_rel == "HIGH" else 1
        ai_candidates.append((
            rel_rank,
            safe_float(r.get("ai_impact_magnitude"), 0.0),
            int(r.get("effective_pub_epoch", 0)),
            r,
        ))
    ai_candidates.sort(key=lambda item: (item[0], item[1], item[2]), reverse=True)
    for _, _, _, r in ai_candidates:
        title_str = str(r.get("title") or "").strip()[:140]
        if not title_str:
            continue
        title_norm = " ".join(title_str.lower().split())
        cid = safe_int(r.get("cluster_id"), 0)
        if title_norm in seen_ai_titles:
            continue
        if cid > 0 and cid in seen_ai_clusters:
            continue
        seen_ai_titles.add(title_norm)
        if cid > 0:
            seen_ai_clusters.add(cid)
        ai_analyzed_news.append({
            "headline_fa": str(r.get("ai_headline_fa") or "")[:160],
            "title": title_str,
            "category": str(r.get("ai_category") or ""),
            "relevance": str(r.get("ai_relevance") or ""),
            "xau_direction": str(r.get("ai_xau_direction") or "NEUTRAL"),
            "impact_magnitude": round(safe_float(r.get("ai_impact_magnitude"), 0.0), 3),
            "confidence": round(safe_float(r.get("ai_confidence"), 0.0), 3),
            "prob_up": round(safe_float(r.get("ai_prob_up"), 0.0), 3),
            "prob_down": round(safe_float(r.get("ai_prob_down"), 0.0), 3),
            "action_ladder": str(r.get("ai_action_ladder") or ""),
            "why_important_fa": str(r.get("ai_why_important_fa") or "")[:240],
            "analysis_fa": str(r.get("ai_analysis_fa") or "")[:320],
        })
        if len(ai_analyzed_news) >= 6:
            break
    return {
        "feature_vector": vec, "active_count": len(active), "tier_dir": tier_dir,
        "tier_abs": tier_abs, "corroboration": corrob, "novelty": novelty,
        "tape_bps_signed": tape, "macro": macro,
        "macro_active_count": macro["macro_active_count"],
        "macro_impulse_bps": macro["macro_impulse_bps"],
        "top_active_news": top_active,
        "ai_analyzed_news": ai_analyzed_news,
    }



# ---------------------------------------------------------------------------
# Pod 4: XAU session / clock-regime Bayesian prior + Pod1/Pod2 interactions
# ---------------------------------------------------------------------------
def _xau_session_for_utc_hour(hour: int) -> str:
    hr = int(hour) % 24
    if hr == 21:
        return SMAINT
    if hr >= 22 or hr < 7:
        return S1
    if 7 <= hr < 12:
        return S2
    if 12 <= hr < 17:
        return S3
    return S4


def _xau_clock_regime(weekday: int, hour: int) -> str:
    wd, hr = int(weekday), int(hour) % 24
    if (wd == 6 and hr >= 22) or (wd == 0 and hr < 4):
        return CR_REOPEN
    if wd < 5 and 12 <= hr < 15:
        return CR_MACRO
    if wd == 4 and 17 <= hr < 21:
        return CR_FRI
    if wd in (0, 1, 2, 3) and 17 <= hr < 21:
        return CR_FOMC
    return CR_STD


def _xau_clock_features(T: int) -> dict[str, Any]:
    from .desk_common import utc_parts
    up = utc_parts(int(T))
    hr, wd = int(up["hour"]), int(up["weekday"])
    session = _xau_session_for_utc_hour(hr)
    regime = _xau_clock_regime(wd, hr)
    hour_frac = up["minute_of_day"] / 60.0
    ang = 2.0 * math.pi * hour_frac / 24.0
    wd_ang = 2.0 * math.pi * wd / 7.0
    return {
        "session_phase": session, "clock_regime": regime,
        "utc_hour": hr, "utc_weekday": wd, "utc_date": up["date"],
        "sin_hour": math.sin(ang), "cos_hour": math.cos(ang),
        "weekday_sin": math.sin(wd_ang), "weekday_cos": math.cos(wd_ang),
        "is_session_transition": bool(
            hr in (7, 12, 17, 22) and up["minute"] < 15
        ),
    }


class _XauPriorEngine:
    def __init__(self, vol_prior_weight: float = 40.0, prior_shrink_weight: float = 120.0) -> None:
        self.vol_w = float(vol_prior_weight)
        self.prior_w = float(prior_shrink_weight)
        self.vol_cells_session: dict[str, float] = {}
        self.vol_cells_clock: dict[str, float] = {}
        self.vol_cells_session_wd: dict[str, float] = {}
        self.prior_sess: dict[str, float] = {}
        self.prior_sess_clock: dict[str, float] = {}
        self.prior_global = 0.0
        self.baseline_sigma = MIN_SIGMA_BPS
        self.r_q10 = -30.0
        self.r_q90 = 30.0
        self.r_sigma = 15.0

    def fit(self, y: np.ndarray, sessions: Sequence[str], regimes: Sequence[str],
            weekdays: Sequence[int]) -> "_XauPriorEngine":
        y = np.asarray(y, dtype=np.float64)
        ok = np.isfinite(y)
        y = y[ok]
        sess = [s for s, o in zip(sessions, ok) if o]
        reg = [r for r, o in zip(regimes, ok) if o]
        wds = [int(w) for w, o in zip(weekdays, ok) if o]
        if len(y) == 0:
            y = np.zeros(1); sess = [S1]; reg = [CR_STD]; wds = [0]
        self.prior_global = float(np.mean(y))
        self.baseline_sigma = max(MIN_SIGMA_BPS, float(np.std(y)))
        abs_y = np.abs(y - self.prior_global)
        prior = float(np.median(abs_y))
        if not math.isfinite(prior) or prior <= 1e-9:
            prior = max(1.0, self.baseline_sigma)
        from collections import defaultdict
        by_s: dict[str, list[float]] = defaultdict(list)
        by_c: dict[str, list[float]] = defaultdict(list)
        by_sw: dict[str, list[float]] = defaultdict(list)
        y_s: dict[str, list[float]] = defaultdict(list)
        y_sc: dict[str, list[float]] = defaultdict(list)
        for yi, a, s, r, w in zip(y, abs_y, sess, reg, wds):
            by_s[s].append(float(a)); by_c[f"{s}|{r}"].append(float(a))
            by_sw[f"{s}|{w}"].append(float(a))
            y_s[s].append(float(yi)); y_sc[f"{s}|{r}"].append(float(yi))
        for s, vals in by_s.items():
            arr = np.asarray(vals)
            self.vol_cells_session[s] = float((arr.sum() + self.vol_w * prior) / (len(arr) + self.vol_w) / prior)
        for key, vals in by_c.items():
            arr = np.asarray(vals)
            base = self.vol_cells_session.get(key.split("|")[0], 1.0) * prior
            self.vol_cells_clock[key] = float((arr.sum() + self.vol_w * base) / (len(arr) + self.vol_w) / prior)
        for key, vals in by_sw.items():
            arr = np.asarray(vals)
            base = self.vol_cells_session.get(key.split("|")[0], 1.0) * prior
            self.vol_cells_session_wd[key] = float((arr.sum() + self.vol_w * base) / (len(arr) + self.vol_w) / prior)
        for s, vals in y_s.items():
            arr = np.asarray(vals)
            self.prior_sess[s] = float((arr.sum() + self.prior_w * self.prior_global) / (len(arr) + self.prior_w))
        for key, vals in y_sc.items():
            arr = np.asarray(vals)
            base = self.prior_sess.get(key.split("|")[0], self.prior_global)
            self.prior_sess_clock[key] = float((arr.sum() + self.prior_w * base) / (len(arr) + self.prior_w))
        pred_tr = np.asarray([
            self.prior_sess_clock.get(f"{s}|{r}", self.prior_sess.get(s, self.prior_global))
            for s, r in zip(sess, reg)
        ])
        resid = y - pred_tr
        if len(resid) >= 5:
            self.r_q10, self.r_q90 = float(np.quantile(resid, 0.10)), float(np.quantile(resid, 0.90))
            self.r_sigma = max(MIN_SIGMA_BPS, float(np.std(resid)))
        return self



    def predict_one(self, session: str, regime: str, weekday: int) -> dict[str, float]:
        vol = self.vol_cells_session.get(session, 1.0)
        vol = self.vol_cells_clock.get(f"{session}|{regime}", vol)
        vol = self.vol_cells_session_wd.get(f"{session}|{int(weekday)}", vol)
        vol = float(clip(vol, 0.35, 2.5))
        prior = self.prior_sess.get(session, self.prior_global)
        prior = self.prior_sess_clock.get(f"{session}|{regime}", prior)
        return {"vol_mult": vol, "prior_bps": float(prior),
                "sigma_bps": max(MIN_SIGMA_BPS, self.baseline_sigma * vol)}

    def to_state(self) -> dict[str, Any]:
        return {
            "vol_w": self.vol_w, "prior_w": self.prior_w,
            "vol_cells_session": dict(self.vol_cells_session),
            "vol_cells_clock": dict(self.vol_cells_clock),
            "vol_cells_session_wd": dict(self.vol_cells_session_wd),
            "prior_sess": dict(self.prior_sess),
            "prior_sess_clock": dict(self.prior_sess_clock),
            "prior_global": self.prior_global, "baseline_sigma": self.baseline_sigma,
            "r_q10": self.r_q10, "r_q90": self.r_q90, "r_sigma": self.r_sigma,
        }

    @classmethod
    def from_state(cls, state: Mapping[str, Any]) -> "_XauPriorEngine":
        obj = cls(vol_prior_weight=safe_float(state.get("vol_w"), 40.0),
                  prior_shrink_weight=safe_float(state.get("prior_w"), 120.0))
        obj.vol_cells_session = {str(k): safe_float(v) for k, v in (state.get("vol_cells_session") or {}).items()}
        obj.vol_cells_clock = {str(k): safe_float(v) for k, v in (state.get("vol_cells_clock") or {}).items()}
        obj.vol_cells_session_wd = {str(k): safe_float(v) for k, v in (state.get("vol_cells_session_wd") or {}).items()}
        obj.prior_sess = {str(k): safe_float(v) for k, v in (state.get("prior_sess") or {}).items()}
        obj.prior_sess_clock = {str(k): safe_float(v) for k, v in (state.get("prior_sess_clock") or {}).items()}
        obj.prior_global = safe_float(state.get("prior_global"), 0.0)
        obj.baseline_sigma = max(MIN_SIGMA_BPS, safe_float(state.get("baseline_sigma"), MIN_SIGMA_BPS))
        obj.r_q10 = safe_float(state.get("r_q10"), -30.0)
        obj.r_q90 = safe_float(state.get("r_q90"), 30.0)
        obj.r_sigma = max(MIN_SIGMA_BPS, safe_float(state.get("r_sigma"), 15.0))
        return obj


def _xau_pod4_interaction_features(
    prior_bps: float, vol_mult: float, pod1_pred: float, pod2_pred: float,
    session: str, regime: str,
) -> np.ndarray:
    ss = [1.0 if session == s else 0.0 for s in (S1, S2, S3, S4)]
    cc = [1.0 if regime == c else 0.0 for c in (CR_REOPEN, CR_MACRO, CR_FOMC, CR_FRI)]
    p1n = safe_div(pod1_pred, MIN_SIGMA_BPS)
    p2n = safe_div(pod2_pred, MIN_SIGMA_BPS)
    return np.asarray(
        [prior_bps, vol_mult, pod1_pred, pod2_pred, p1n, p2n] + ss + cc
        + [pod1_pred * s for s in ss] + [pod2_pred * s for s in ss]
        + [p1n * vol_mult, p2n * vol_mult],
        dtype=np.float64,
    )



XAU_B0_FEATURE_NAMES = [
    "pod1_pred", "pod1_norm", "pod1_conf", "pod2_pred", "pod2_norm",
    "pod3_pred", "pod3_norm", "pod3_active", "pod3_l4", "macro_impulse_bps",
    "pre_event_shield", "pod4_pred", "pod4_norm", "pod4_vol_mult", "pod4_prior_bps",
    "sess_s1", "sess_s2", "sess_s3", "sess_s4",
    "cr_reopen", "cr_macro", "cr_fomc", "cr_fri",
    "conflict_abs", "conflict_norm", "agreement_sign",
    "p1_x_s1", "p1_x_s2", "p1_x_s3", "p1_x_s4",
    "p2_x_s1", "p2_x_s2", "p2_x_s3", "p2_x_s4",
    "p1norm_x_vol", "p2norm_x_vol",
    "paxg_basis_bps", "dxy_z24h", "us10y_z24h", "vix_level", "jump_ratio_60m",
    "mae_w_p1", "mae_w_p2", "mae_w_p3", "mae_w_p4",
    "hit_w_p1", "hit_w_p2", "hit_w_p3", "hit_w_p4",
]


def _xau_b0_features(pods: Mapping[str, Mapping[str, Any]], clock: Mapping[str, Any],
                     weights: Sequence[float], hit_weights: Sequence[float]) -> np.ndarray:
    def g(pod: str, key: str, default: float = 0.0) -> float:
        return safe_float((pods.get(pod) or {}).get(key), default)
    p1p, p1s, p1c = g("pod1", "pred_bps"), max(MIN_SIGMA_BPS, g("pod1", "sigma_bps", 15.0)), g("pod1", "confidence")
    p2p, p2s = g("pod2", "pred_bps"), max(MIN_SIGMA_BPS, g("pod2", "sigma_bps", 15.0))
    p3p, p3s = g("pod3", "pred_bps"), max(MIN_SIGMA_BPS, g("pod3", "sigma_bps", 15.0))
    p4p, p4s = g("pod4", "pred_bps"), max(MIN_SIGMA_BPS, g("pod4", "sigma_bps", 15.0))
    p3d = pods.get("pod3") or {}
    tier_dir = p3d.get("tier_dir") if isinstance(p3d.get("tier_dir"), Mapping) else {}
    p2d = pods.get("pod2") or {}
    pay2 = p2d.get("payload") if isinstance(p2d.get("payload"), Mapping) else {}
    sess = str(clock.get("session_phase") or S1)
    cr = str(clock.get("clock_regime") or CR_STD)
    ss = [1.0 if sess == s else 0.0 for s in (S1, S2, S3, S4)]
    cc = [1.0 if cr == c else 0.0 for c in (CR_REOPEN, CR_MACRO, CR_FOMC, CR_FRI)]
    vol = max(0.05, g("pod4", "vol_mult", 1.0))
    p1n, p2n, p3n, p4n = p1p / p1s, p2p / p2s, p3p / p3s, p4p / p4s
    conflict_abs = abs(p1p - p2p)
    conflict_norm = conflict_abs / max(MIN_SIGMA_BPS, math.hypot(p1s, p2s))
    agreement = 0.0 if (p1p == 0 or p2p == 0) else (1.0 if (p1p > 0) == (p2p > 0) else -1.0)
    w = list(weights) + [0.25] * max(0, 4 - len(weights))
    hw = list(hit_weights) + [0.0] * max(0, 4 - len(hit_weights))
    feat = [
        p1p, p1n, p1c, p2p, p2n,
        p3p, p3n, 1.0 if g("pod3", "active_count") > 0 else 0.0,
        safe_float(tier_dir.get(NEWS_TIER_L4), 0.0), g("pod3", "macro_impulse_bps"),
        g("pod3", "pre_event_shield"), p4p, p4n, vol, g("pod4", "prior_bps"),
        *ss, *cc, conflict_abs, conflict_norm, agreement,
        *[p1p * s for s in ss], *[p2p * s for s in ss],
        p1n * vol, p2n * vol,
        safe_float(pay2.get("paxg_basis_bps", p2d.get("paxg_basis_bps")), 0.0),
        safe_float(pay2.get("dxy_z", p2d.get("dxy_z")), 0.0),
        safe_float(pay2.get("us10y_z", p2d.get("us10y_z")), 0.0),
        safe_float(pay2.get("vix_level", p2d.get("vix_level")), 0.0),
        safe_float(pay2.get("jump_ratio", p2d.get("jump_ratio")), 0.0),
        w[0], w[1], w[2], w[3], hw[0], hw[1], hw[2], hw[3],
    ]
    arr = np.asarray(feat, dtype=np.float64)
    return np.clip(np.where(np.isfinite(arr), arr, 0.0), -1e7, 1e7)



# ---------------------------------------------------------------------------
# Fit helpers
# ---------------------------------------------------------------------------
def _xau_close_at(bars: Mapping[str, np.ndarray] | None, target_epoch: int) -> float:
    if not bars or len(bars.get("bar_epoch", [])) == 0:
        return float("nan")
    ep = np.asarray(bars["bar_epoch"], dtype=np.int64)
    idx = int(np.searchsorted(ep, int(target_epoch) - 60, side="right")) - 1
    if idx < 0:
        return float("nan")
    px = float(bars["close"][idx])
    return px if math.isfinite(px) and px > 0 else float("nan")


def _xau_resolve_fit_bars(bars: Any, ohlcv_db: Path | str | None, since: int | None, until: int | None) -> dict[str, dict[str, np.ndarray]]:
    if bars is not None:
        return normalize_bars_collection({"bars": bars}, default_code=XAU_SERIES)
    if ohlcv_db is not None:
        try:
            p = Path(ohlcv_db)
            if p.exists():
                loaded = live_feeds.load_ohlcv_bars(
                    [XAU_SERIES, "BINANCE_PAXG_PUBLIC_API"], int(since or 0),
                    until_epoch=until, ohlcv_db=p,
                )
                out = {}
                for code, arr in loaded.items():
                    if len(arr["bar_epoch"]) > 0:
                        out[code] = {
                            "bar_epoch": np.asarray(arr["bar_epoch"], dtype=np.int64),
                            "open": np.asarray(arr["open"], dtype=np.float64),
                            "high": np.asarray(arr["high"], dtype=np.float64),
                            "low": np.asarray(arr["low"], dtype=np.float64),
                            "close": np.asarray(arr["close"], dtype=np.float64),
                            "tick_count": np.asarray(arr["tick_count"], dtype=np.int64),
                        }
                return out
        except Exception:
            pass
    return {}


def _xau_resolve_fit_offers(offers: Any, market_store_db: Path | str | None, since: int | None, until: int | None) -> dict[str, dict[str, np.ndarray]]:
    if offers is not None:
        return normalize_offers_collection({"offers": offers})
    if market_store_db is not None:
        try:
            p = Path(market_store_db)
            if p.exists():
                out = {}
                for code in PAXG_KEYS + ("XAUUSD",):
                    try:
                        raw = live_feeds.load_recent_offers(code, int(since or 0), until_epoch=until, market_store_db=p, limit=None)
                        if len(raw.get("epoch_s", [])) > 0:
                            out[code] = normalize_offer_stream(raw, source_code=code)
                    except Exception:
                        continue
                return out
        except Exception:
            pass
    return {}


def _xau_resolve_fit_news(news: Any, news_db: Path | str | None, since: int | None, until: int | None) -> list[dict[str, Any]]:
    if news is not None:
        return normalize_news_items(news)
    if news_db is not None:
        try:
            p = Path(news_db)
            if p.exists():
                return normalize_news_items(live_feeds.load_recent_news(int(since or 0), until_epoch=until, news_db=p))
        except Exception:
            pass
    return []


def _xau_resolve_fit_macro(macro: Any, macro_db: Path | str | None, since: int | None, until: int | None) -> list[dict[str, Any]]:
    if macro is not None:
        return normalize_macro_events(macro)
    if macro_db is not None:
        try:
            p = Path(macro_db)
            if p.exists():
                loaded = live_feeds.load_recent_macro(
                    int(since or 0),
                    until_epoch=until,
                    macro_db=p,
                    include_upcoming_sec=72 * 3600,
                )
                return normalize_macro_events(loaded)
        except Exception:
            pass
    return []


def _xau_close_and_age_at(bars: Mapping[str, np.ndarray] | None, target_epoch: int) -> tuple[float, float, int]:
    if not bars or len(bars.get("bar_epoch", [])) == 0:
        return float("nan"), 1e9, -1
    ep = np.asarray(bars["bar_epoch"], dtype=np.int64)
    idx = int(np.searchsorted(ep, int(target_epoch) - 60, side="right")) - 1
    if idx < 0:
        return float("nan"), 1e9, -1
    px = float(bars["close"][idx])
    bar_ep = int(ep[idx])
    age = float(max(0, int(target_epoch) - (bar_ep + 60)))
    if not (math.isfinite(px) and px > 0):
        return float("nan"), 1e9, -1
    return px, age, bar_ep


def _xau_resolve_outcomes(outcomes: Any, origins: Sequence[int], spots: Sequence[float],
                          bars: Mapping[str, np.ndarray] | None,
                          desk_db: Path | str | None = None) -> np.ndarray:
    origins_arr = np.asarray(origins, dtype=np.int64)
    n = len(origins_arr)
    Y = np.full((n, len(contracts.HORIZONS_MINUTES)), np.nan, dtype=np.float64)
    if isinstance(outcomes, Mapping):
        for hi, h in enumerate(contracts.HORIZONS_MINUTES):
            arr = outcomes.get(h, outcomes.get(str(h)))
            if arr is not None:
                vals = np.asarray(arr, dtype=np.float64).reshape(-1)
                if len(vals) == n:
                    Y[:, hi] = vals
        if np.isfinite(Y).any():
            return Y
    db_settled: dict[tuple[int, int], float] = {}
    if desk_db is not None:
        p = Path(desk_db)
        if p.exists():
            try:
                conn = sqlite3.connect(f"file:{p.resolve()}?mode=ro", uri=True)
                try:
                    rows = conn.execute(
                        "SELECT origin_epoch, horizon_min, actual_return_bps, is_valid "
                        "FROM settled_outcomes WHERE is_valid = 1 AND actual_return_bps IS NOT NULL"
                    ).fetchall()
                    for o_ep, hm, val, valid in rows:
                        if int(valid or 0) == 1 and val is not None and math.isfinite(float(val)):
                            db_settled[(int(o_ep), int(hm))] = float(val)
                finally:
                    conn.close()
            except sqlite3.Error:
                db_settled = {}
    for i, T in enumerate(origins_arr):
        Ti = int(T)
        sp_in = safe_float(spots[i] if i < len(spots) else 0.0, 0.0)
        sp0, age0, ep0 = _xau_close_and_age_at(bars, Ti)
        sp = sp_in if sp_in > 0 else sp0
        t0_open = is_xau_market_open(Ti)
        for hi, h in enumerate(contracts.HORIZONS_MINUTES):
            key = (Ti, int(h))
            if key in db_settled:
                r = db_settled[key]
                if math.isfinite(r) and abs(r) <= 1500.0:
                    Y[i, hi] = r
                continue
            T1 = Ti + int(h) * 60
            if not (t0_open and is_xau_market_open(T1)):
                continue
            if not (math.isfinite(sp) and sp > 0 and age0 <= 300.0):
                continue
            tgt, age1, ep1 = _xau_close_and_age_at(bars, T1)
            if math.isfinite(tgt) and tgt > 0 and age1 <= 300.0 and ep1 > ep0:
                r = 10000.0 * math.log(tgt / sp)
                if math.isfinite(r) and abs(r) <= 1500.0:
                    Y[i, hi] = r
    return Y



def _xau_momrev_design(X: np.ndarray, vol: np.ndarray) -> np.ndarray:
    idx = {n: i for i, n in enumerate(XAU_TECH_NAMES)}
    r60 = X[:, idx["ret_60m_bps"]] / np.maximum(vol, 1e-6)
    r240 = X[:, idx["ret_240m_bps"]] / np.maximum(vol, 1e-6)
    vr1 = np.clip(X[:, idx["variance_ratio_60m_5m"]], 0.05, 10.0)
    vr2 = np.clip(X[:, idx["variance_ratio_240m_60m"]], 0.05, 10.0)
    gate = 0.5 * (1.0 + np.tanh((vr1 - 1.0) / 0.5))
    d = np.column_stack([
        gate * r60, -(1.0 - gate) * r60, gate * r240, -(1.0 - gate) * r240,
        np.clip(vr1 - 1.0, -5.0, 5.0), np.clip(vr2 - 1.0, -5.0, 5.0),
    ])
    d = np.where(np.isfinite(d), d, 0.0)
    return np.clip(d, -8.0, 8.0)


def _huber_no_intercept_fit(D: np.ndarray, y: np.ndarray, alpha: float = 1.0,
                            epsilon: float = 1.35, iters: int = 60) -> np.ndarray:
    D = np.asarray(D, dtype=np.float64)
    y = np.asarray(y, dtype=np.float64)
    if D.ndim != 2 or len(y) < 2 or D.shape[1] == 0:
        return np.zeros(D.shape[1] if D.ndim == 2 else 0, dtype=np.float64)
    ok = np.isfinite(y) & np.all(np.isfinite(D), axis=1)
    D, y = D[ok], y[ok]
    if len(y) < 2:
        return np.zeros(D.shape[1], dtype=np.float64)
    w = np.zeros(D.shape[1], dtype=np.float64)
    A_reg = np.eye(D.shape[1]) * max(alpha, 1e-9)
    for _ in range(int(iters)):
        r = y - D @ w
        abs_r = np.abs(r)
        hw = np.where(abs_r <= epsilon, 1.0, epsilon / np.maximum(abs_r, 1e-9))
        Dw = D * hw[:, None]
        try:
            w_new = np.linalg.solve(D.T @ Dw + A_reg, Dw.T @ y)
        except np.linalg.LinAlgError:
            w_new = np.linalg.lstsq(D.T @ Dw + A_reg, Dw.T @ y, rcond=None)[0]
        if np.max(np.abs(w_new - w)) < 1e-7:
            w = w_new
            break
        w = w_new
    return np.asarray(w, dtype=np.float64)



def _fit_xau_state(
    origins: np.ndarray, spots: np.ndarray, Y: np.ndarray,
    bar_coll: Mapping[str, Mapping[str, np.ndarray]],
    offer_coll: Mapping[str, Mapping[str, np.ndarray]],
    news_items: Sequence[Mapping[str, Any]],
    macro_events: Sequence[Mapping[str, Any]],
    intermarket: Mapping[str, Mapping[str, np.ndarray]] | None = None,
    desk_db: str | None = None,
) -> dict[str, Any]:
    origins = np.asarray(origins, dtype=np.int64)
    spots = np.asarray(spots, dtype=np.float64)
    Y = np.asarray(Y, dtype=np.float64)
    n = len(origins)
    if Y.ndim != 2 or Y.shape[0] != n:
        Y = np.full((n, len(contracts.HORIZONS_MINUTES)), np.nan, dtype=np.float64)
    horizons = list(contracts.HORIZONS_MINUTES)
    k_h = len(horizons)
    bars_main = bar_coll.get(XAU_SERIES)

    # ---------------- Pod 1: TA_0 MomRev (30/120) + GRU-Attention (60/240) ----
    tf = _xau_tech_features_for_origins(bars_main, origins, spot=spots)
    X1, seq1, vol_scale = tf["X"], tf["X_seq"], tf["vol_scale_bps"]
    momrev_state: dict[str, Any] = {}
    p1_pred = np.zeros((n, k_h), dtype=np.float64)
    p1_sigma = np.full((n, k_h), MIN_SIGMA_BPS, dtype=np.float64)
    p1_q10 = np.zeros((n, k_h), dtype=np.float64)
    p1_q90 = np.zeros((n, k_h), dtype=np.float64)
    for hi, h in enumerate(horizons):
        if h not in (30, 120):
            continue
        floor_h, cap_h = {30: (8.0, 90.0), 120: (15.0, 170.0)}.get(h, (8.0, 120.0))
        vh = np.clip(vol_scale * math.sqrt(float(h) / 60.0), floor_h, cap_h)
        valid = np.isfinite(Y[:, hi]) & (n > 0)
        D = _xau_momrev_design(X1, vh) if n else np.zeros((0, 6))
        ztr = np.zeros(n, dtype=np.float64)
        if int(valid.sum()) >= 5:
            z_lo, z_hi = np.percentile(Y[valid, hi] / vh[valid], [1.0, 99.0])
            zw = np.clip(Y[valid, hi] / vh[valid], z_lo, z_hi)
            coef = _huber_no_intercept_fit(D[valid], zw)
            zpred = np.clip(D @ coef, -5.0, 5.0)
        else:
            coef = np.zeros(D.shape[1] if D.ndim == 2 else 6)
            zpred = np.zeros(n)
        pred = zpred * vh
        resid = Y[valid, hi] - pred[valid] if int(valid.sum()) else np.asarray([])
        if len(resid) >= 5:
            rq10, rq90 = float(np.quantile(resid, 0.10)), float(np.quantile(resid, 0.90))
            sig = max(MIN_SIGMA_BPS, float(np.std(resid)))
        else:
            sig = 15.0
            rq10, rq90 = -1.2816 * sig, 1.2816 * sig
        momrev_state[str(h)] = {
            "coef": [float(c) for c in coef], "resid_q10": rq10,
            "resid_q90": rq90, "resid_sigma": float(sig),
            "vol_bounds": [floor_h, cap_h],
        }
        p1_pred[:, hi] = np.clip(pred, -3.5 * sig, 3.5 * sig)
        p1_q10[:, hi] = p1_pred[:, hi] + rq10
        p1_q90[:, hi] = p1_pred[:, hi] + rq90
        p1_sigma[:, hi] = sig
    gru_hs = [1, 3]
    gru_state = None
    try:
        if n >= 1:
            m_gru = PyTorchSequenceRegressor(
                backend="gru_attn", seq_channels=SEQ_CHANNELS, tab_dim=int(X1.shape[1]),
                n_targets=len(gru_hs), seq_len=SEQ_LEN, hidden=20, epochs=8,
                batch_size=128, seed=43,
            )
            m_gru.fit(seq1, X1, Y[:, gru_hs])
            pq = m_gru.predict_quantiles(seq1, X1)
            gru_state = m_gru.to_state()
            for j, hi in enumerate(gru_hs):
                p1_q10[:, hi] = pq[:, j, 0]
                p1_pred[:, hi] = pq[:, j, 1]
                p1_q90[:, hi] = pq[:, j, 2]
                p1_sigma[:, hi] = np.maximum(MIN_SIGMA_BPS, (pq[:, j, 2] - pq[:, j, 0]) / 2.5631)
    except Exception:
        gru_state = None

    # ---------------- Pod 2: PAXG tick microstructure + intermarket ---------
    paxg_all = (
        offer_coll.get("BINANCE_PAXG_PUBLIC_API")
        or offer_coll.get("PAXG_USD_PROXY")
        or offer_coll.get("PAXG")
    )
    x2_rows: list[np.ndarray] = []
    pod2_names: list[str] = []
    pod2_diags: list[dict[str, Any]] = []
    vol2_scale = np.full(n, 34.8, dtype=np.float64)
    for i, T in enumerate(origins):
        px_stream = filter_offers_causal(paxg_all, int(T))
        sp_i = safe_float(spots[i] if i < len(spots) else 0.0, 0.0)
        vec2, nm2, diag2 = _xau_pod2_features(px_stream, sp_i, int(T), intermarket)
        x2_rows.append(vec2)
        vol2_scale[i] = safe_float(diag2.get("vol_scale_bps"), 34.8)
        if not pod2_names:
            pod2_names = list(nm2)
        pod2_diags.append(diag2)
    X2 = np.vstack(x2_rows) if x2_rows else np.zeros((0, len(pod2_names)), dtype=np.float64)
    age_col = pod2_names.index("paxg_age_sec") if "paxg_age_sec" in pod2_names else -1
    inter_cols = [idx for idx, nm in enumerate(pod2_names) if not nm.startswith("paxg_") and nm != "vol_scale_bps"]
    has_paxg = (X2[:, age_col] < 7200.0) if (X2.ndim == 2 and X2.shape[0] == n and age_col >= 0) else np.zeros(n, dtype=bool)
    has_inter = np.any(np.abs(X2[:, inter_cols]) > 1e-9, axis=1) if (X2.ndim == 2 and X2.shape[0] == n and inter_cols) else np.zeros(n, dtype=bool)
    p2_active_mask = (has_paxg | has_inter) if (X2.ndim == 2 and X2.shape[0] == n) else np.ones(n, dtype=bool)
    p2_models: list[dict[str, Any]] = []
    p2_zq10: list[float] = []
    p2_zq90: list[float] = []
    p2_pred = np.zeros((n, k_h), dtype=np.float64)
    p2_vol = np.zeros((n, k_h), dtype=np.float64)
    for hi, h in enumerate(horizons):
        floor_h, cap_h = {30: (8.0, 90.0), 60: (10.0, 110.0), 120: (15.0, 170.0), 240: (20.0, 200.0)}.get(int(h), (8.0, 120.0))
        vh = np.clip(vol2_scale * math.sqrt(float(h) / 60.0), floor_h, cap_h)
        p2_vol[:, hi] = vh
        valid = np.isfinite(Y[:, hi])
        if int(valid.sum()) >= 2 and X2.shape[0] == n:
            mod2 = PrunedVolNormLGBM(top_k=24, n_estimators=60, seed=43)
            mod2.fit(X2[valid], Y[valid, hi], vol=vh[valid], row_mask=p2_active_mask[valid])
            pred2 = mod2.predict_bps(X2, vh) if X2.shape[1] else np.zeros(n)
            v_idx = np.where(valid)[0]
            if len(v_idx) >= 60:
                cut_p2 = int(len(v_idx) * 0.70)
                tr_i, va_i = v_idx[:cut_p2], v_idx[cut_p2:]
                m_oof2 = PrunedVolNormLGBM(top_k=24, n_estimators=60, seed=43)
                m_oof2.fit(X2[tr_i], Y[tr_i, hi], vol=vh[tr_i], row_mask=p2_active_mask[tr_i])
                p_va2 = m_oof2.predict_bps(X2[va_i], vh[va_i])
                zres = (Y[va_i, hi] - p_va2) / np.maximum(vh[va_i], 1e-6)
            else:
                zres = (Y[valid, hi] - pred2[valid]) / np.maximum(vh[valid], 1e-6)
            if len(zres) >= 5:
                z10, z90 = float(np.quantile(zres, 0.10)), float(np.quantile(zres, 0.90))
            else:
                sd = max(float(np.std(zres)) if len(zres) else 1.0, 0.5)
                z10, z90 = -1.2816 * sd, 1.2816 * sd
            p2_models.append(mod2.to_state())
        else:
            mod2 = PrunedVolNormLGBM(top_k=24, n_estimators=30, seed=43)
            mod2.fit(np.zeros((1, max(1, X2.shape[1]))), np.zeros(1))
            pred2 = np.zeros(n)
            z10, z90 = -1.2816, 1.2816
            p2_models.append(mod2.to_state())
        p2_zq10.append(float(z10)); p2_zq90.append(float(z90))
        p2_pred[:, hi] = pred2

    # ---------------- Pod 3: global news + macro calendar -------------------
    kept_news = _prepare_xau_news(news_items)
    x3_rows: list[np.ndarray] = []
    news_states: list[dict[str, Any]] = []
    for T in origins:
        st3 = _xau_news_state_at(kept_news, int(T), macro_events, xau_bars=bars_main)
        x3_rows.append(st3["feature_vector"])
        news_states.append(st3)
    X3 = np.vstack(x3_rows) if x3_rows else np.zeros((0, 12), dtype=np.float64)
    p3_active_mask = np.asarray(
        [(int(s.get("active_count", 0)) > 0 or int(s.get("macro_active_count", 0)) > 0) for s in news_states],
        dtype=bool,
    ) if len(news_states) == n else np.zeros(n, dtype=bool)
    p3_nonneg = (0, 1, 2, 3, 8)
    p3_zero = (4, 5, 6, 7, 9, 10, 11)
    p3_models: list[dict[str, Any]] = []
    p3_resid_q10: list[float] = []
    p3_resid_q90: list[float] = []
    p3_baseline_sigma: list[float] = []
    p3_pred = np.zeros((n, k_h), dtype=np.float64)
    p3_sigma = np.full((n, k_h), MIN_SIGMA_BPS, dtype=np.float64)
    for hi, h in enumerate(horizons):
        valid = np.isfinite(Y[:, hi])
        fit_mask = valid & p3_active_mask
        if int(fit_mask.sum()) < 8:
            fit_mask = valid
        if int(fit_mask.sum()) >= 2 and X3.shape[0] == n:
            mod3 = TabularRidgeModel(
                alpha=500.0, fit_intercept=False, clip_scale=2.5, zero_row_preserve=True,
                nonneg_indices=p3_nonneg, zero_indices=p3_zero,
            )
            mod3.fit(X3[fit_mask], Y[fit_mask, hi])
            pred3 = mod3.predict(X3)
            resid = Y[fit_mask, hi] - pred3[fit_mask]
        else:
            mod3 = TabularRidgeModel(
                alpha=500.0, fit_intercept=False, clip_scale=2.5, zero_row_preserve=True,
                nonneg_indices=p3_nonneg, zero_indices=p3_zero,
            )
            mod3.fit(np.zeros((1, X3.shape[1] if X3.ndim == 2 else 12)), np.zeros(1))
            pred3 = np.zeros(n)
            resid = np.asarray([], dtype=np.float64)
        p3_models.append(mod3.to_state())
        if len(resid) >= 5:
            q10, q90 = float(np.quantile(resid, 0.10)), float(np.quantile(resid, 0.90))
            base_sig = max(MIN_SIGMA_BPS, float(np.std(resid)))
        else:
            base_sig = max(MIN_SIGMA_BPS, float(np.std(Y[valid, hi])) if int(valid.sum()) >= 2 else 15.0)
            q10, q90 = -1.2816 * base_sig, 1.2816 * base_sig
        p3_resid_q10.append(float(q10)); p3_resid_q90.append(float(q90))
        p3_baseline_sigma.append(float(base_sig))
        p3_pred[:, hi] = pred3
        p3_sigma[:, hi] = float(base_sig)

    # ---------------- Chronological expanding OOF for Pod 4 & Pod 5 (B0) ----
    clocks = [_xau_clock_features(int(T)) for T in origins]
    sessions = [c["session_phase"] for c in clocks]
    regimes = [c["clock_regime"] for c in clocks]
    weekdays = [int(c["utc_weekday"]) for c in clocks]
    p2_sigma = np.maximum(
        MIN_SIGMA_BPS,
        (np.asarray(p2_zq90) - np.asarray(p2_zq10))[None, :] / 2.5631 * p2_vol,
    ) if k_h else np.zeros((n, 0))

    oof_p1 = p1_pred.copy()
    oof_p1_sig = p1_sigma.copy()
    oof_p2 = p2_pred.copy()
    oof_p2_sig = p2_sigma.copy()
    oof_p3 = p3_pred.copy()
    oof_mask = np.zeros(n, dtype=bool)
    if n >= 240:
        oof_blocks = [(int(n * 0.35), int(n * 0.55)), (int(n * 0.55), int(n * 0.78)), (int(n * 0.78), n)]
    elif n >= 160:
        oof_blocks = [(int(n * 0.50), int(n * 0.75)), (int(n * 0.75), n)]
    elif n >= 80:
        oof_blocks = [(int(n * 0.60), n)]
    else:
        oof_blocks = []
    for b_tr, b_va in oof_blocks:
        if b_tr < 24 or b_va <= b_tr:
            continue
        oof_mask[b_tr:b_va] = True
        try:
            g_b = PyTorchSequenceRegressor(
                backend="gru_attn", seq_channels=SEQ_CHANNELS, tab_dim=int(X1.shape[1]),
                n_targets=len(gru_hs), seq_len=SEQ_LEN, hidden=20, epochs=4,
                batch_size=128, seed=43,
            )
            g_b.fit(seq1[:b_tr], X1[:b_tr], Y[:b_tr, gru_hs])
            pq_b = g_b.predict_quantiles(seq1[b_tr:b_va], X1[b_tr:b_va])
            for j, hi in enumerate(gru_hs):
                oof_p1[b_tr:b_va, hi] = np.clip(pq_b[:, j, 1], pq_b[:, j, 0], pq_b[:, j, 2])
                oof_p1_sig[b_tr:b_va, hi] = np.maximum(MIN_SIGMA_BPS, (pq_b[:, j, 2] - pq_b[:, j, 0]) / 2.5631)
        except Exception:
            pass
        for hi, h in enumerate(horizons):
            floor_h, cap_h = {30: (8.0, 90.0), 60: (10.0, 110.0), 120: (15.0, 170.0), 240: (20.0, 200.0)}.get(int(h), (8.0, 120.0))
            v_tr = np.isfinite(Y[:b_tr, hi])
            if h in (30, 120) and int(v_tr.sum()) >= 5:
                vh_tr = np.clip(vol_scale[:b_tr] * math.sqrt(float(h) / 60.0), floor_h, cap_h)
                vh_va = np.clip(vol_scale[b_tr:b_va] * math.sqrt(float(h) / 60.0), floor_h, cap_h)
                D_tr = _xau_momrev_design(X1[:b_tr], vh_tr)
                D_va = _xau_momrev_design(X1[b_tr:b_va], vh_va)
                zl, zh = np.percentile(Y[:b_tr, hi][v_tr] / vh_tr[v_tr], [1.0, 99.0])
                zw = np.clip(Y[:b_tr, hi][v_tr] / vh_tr[v_tr], zl, zh)
                cf = _huber_no_intercept_fit(D_tr[v_tr], zw)
                oof_p1[b_tr:b_va, hi] = np.clip(D_va @ cf, -5.0, 5.0) * vh_va
            if int(v_tr.sum()) >= 16 and X2.shape[0] == n:
                vh2_all = np.clip(vol2_scale * math.sqrt(float(h) / 60.0), floor_h, cap_h)
                m2_b = PrunedVolNormLGBM(top_k=24, n_estimators=60, seed=43)
                m2_b.fit(X2[:b_tr][v_tr], Y[:b_tr, hi][v_tr], vol=vh2_all[:b_tr][v_tr], row_mask=p2_active_mask[:b_tr][v_tr])
                oof_p2[b_tr:b_va, hi] = m2_b.predict_bps(X2[b_tr:b_va], vh2_all[b_tr:b_va])
            fm3 = v_tr & p3_active_mask[:b_tr]
            if int(fm3.sum()) < 8:
                fm3 = v_tr
            if int(fm3.sum()) >= 2 and X3.shape[0] == n:
                m3_b = TabularRidgeModel(
                    alpha=500.0, fit_intercept=False, clip_scale=2.5, zero_row_preserve=True,
                    nonneg_indices=p3_nonneg, zero_indices=p3_zero,
                )
                m3_b.fit(X3[:b_tr][fm3], Y[:b_tr, hi][fm3])
                oof_p3[b_tr:b_va, hi] = m3_b.predict(X3[b_tr:b_va])
    meta_idx = np.where(oof_mask)[0] if int(oof_mask.sum()) >= 20 else np.arange(n)

    # ---------------- Pod 4: session / clock-regime prior + interactions ----
    p4_prior_states: list[dict[str, Any]] = []
    p4_inter_states: list[dict[str, Any]] = []
    p4_resid_q10: list[float] = []
    p4_resid_q90: list[float] = []
    p4_sigma_train: list[float] = []
    p4_pred = np.zeros((n, k_h), dtype=np.float64)
    p4_sigma = np.full((n, k_h), MIN_SIGMA_BPS, dtype=np.float64)
    p4_vol_mult = np.ones((n, k_h), dtype=np.float64)
    p4_prior_bps = np.zeros((n, k_h), dtype=np.float64)
    for hi, h in enumerate(horizons):
        valid = np.isfinite(Y[:, hi])
        idx_valid = np.where(valid)[0]
        prior = _XauPriorEngine().fit(
            Y[valid, hi] if len(idx_valid) else np.zeros(1),
            [sessions[i] for i in idx_valid] or [S1],
            [regimes[i] for i in idx_valid] or [CR_STD],
            [weekdays[i] for i in idx_valid] or [0],
        )
        pouts = [prior.predict_one(sessions[i], regimes[i], weekdays[i]) for i in range(n)]
        for i in range(n):
            p4_vol_mult[i, hi] = pouts[i]["vol_mult"]
            p4_prior_bps[i, hi] = pouts[i]["prior_bps"]
        X4 = np.vstack([
            _xau_pod4_interaction_features(
                pouts[i]["prior_bps"], pouts[i]["vol_mult"],
                float(oof_p1[i, hi]), float(oof_p2[i, hi]),
                sessions[i], regimes[i],
            ) for i in range(n)
        ]) if n else np.zeros((0, 24), dtype=np.float64)
        X4_fit_mask = np.zeros(n, dtype=bool)
        X4_fit_mask[meta_idx] = True
        X4_fit_mask &= valid
        if int(X4_fit_mask.sum()) < 8:
            X4_fit_mask = valid
        inter = B0HuberCombiner(alpha=150.0, epsilon=1.35)
        if int(X4_fit_mask.sum()) >= 5 and n:
            inter.fit(X4[X4_fit_mask], Y[X4_fit_mask, hi])
            pred4 = inter.predict(X4)
            resid = Y[X4_fit_mask, hi] - pred4[X4_fit_mask]
        else:
            inter.fit(np.zeros((1, X4.shape[1] if X4.ndim == 2 else 1)), np.zeros(1))
            pred4 = np.asarray([pouts[i]["prior_bps"] for i in range(n)], dtype=np.float64)
            resid = Y[valid, hi] - pred4[valid] if int(valid.sum()) else np.asarray([])
        if len(resid) >= 5:
            q10, q90 = float(np.quantile(resid, 0.10)), float(np.quantile(resid, 0.90))
            sig4 = max(MIN_SIGMA_BPS, float(np.std(resid)))
        else:
            sig4 = max(MIN_SIGMA_BPS, prior.r_sigma)
            q10, q90 = prior.r_q10, prior.r_q90
        p4_prior_states.append(prior.to_state())
        p4_inter_states.append(inter.to_state())
        p4_resid_q10.append(float(q10)); p4_resid_q90.append(float(q90))
        p4_sigma_train.append(float(sig4))
        p4_pred[:, hi] = np.clip(pred4, -3.0 * sig4, 3.0 * sig4)
        p4_sigma[:, hi] = np.maximum(MIN_SIGMA_BPS, sig4 * p4_vol_mult[:, hi])

    # ---------------- Pod 5: B0 Huber combiner + conformal bands ------------
    p5_models: list[dict[str, Any]] = []
    p5_conformal: list[dict[str, Any]] = []
    for hi, h in enumerate(horizons):
        valid = np.isfinite(Y[:, hi])
        oof_valid_idx = np.intersect1d(meta_idx, np.where(valid)[0])
        if len(oof_valid_idx) >= 10:
            inv_m = np.zeros(4, dtype=np.float64)
            hit_m = np.zeros(4, dtype=np.float64)
            y_m = Y[oof_valid_idx, hi]
            for pk, pmat in enumerate((oof_p1, oof_p2, oof_p3, p4_pred)):
                pm = pmat[oof_valid_idx, hi]
                inv_m[pk] = 1.0 / max(float(np.mean(np.abs(pm - y_m))), 1.0)
                dm = np.abs(pm) >= 10.0
                nd = int(dm.sum())
                if nd >= 10:
                    hr = float(np.mean(np.sign(pm[dm]) == np.sign(y_m[dm])))
                    shr = (nd * hr + 20.0 * 0.5) / (nd + 20.0)
                    hit_m[pk] = max(0.0, shr - 0.5)
            w_oof = (inv_m / inv_m.sum()).tolist() if inv_m.sum() > 1e-9 else [0.25] * 4
            hw_oof = (hit_m / hit_m.sum()).tolist() if hit_m.sum() > 1e-9 else [0.0] * 4
        else:
            w_oof, hw_oof = [0.25] * 4, [0.0] * 4
        rows: list[np.ndarray] = []
        for i in range(n):
            p2diag = pod2_diags[i] if i < len(pod2_diags) else {}
            nstate = news_states[i] if i < len(news_states) else {}
            macro = nstate.get("macro") or {}
            pods_i = {
                "pod1": {"pred_bps": float(oof_p1[i, hi]), "sigma_bps": float(oof_p1_sig[i, hi]),
                         "confidence": float(1.0 - math.exp(-abs(float(oof_p1[i, hi])) / max(MIN_SIGMA_BPS, float(oof_p1_sig[i, hi]))))},
                "pod2": {"pred_bps": float(oof_p2[i, hi]), "sigma_bps": float(oof_p2_sig[i, hi]),
                         "payload": p2diag},
                "pod3": {"pred_bps": float(oof_p3[i, hi]), "sigma_bps": float(p3_baseline_sigma[hi]),
                         "active_count": int(nstate.get("active_count", 0)),
                         "tier_dir": nstate.get("tier_dir", {}),
                         "macro_impulse_bps": safe_float(nstate.get("macro_impulse_bps", 0.0)),
                         "pre_event_shield": safe_float(macro.get("pre_event_shield", 0.0))},
                "pod4": {"pred_bps": float(p4_pred[i, hi]), "sigma_bps": float(p4_sigma[i, hi]),
                         "vol_mult": float(p4_vol_mult[i, hi]), "prior_bps": float(p4_prior_bps[i, hi])},
            }
            rows.append(_xau_b0_features(pods_i, clocks[i], w_oof, hw_oof))
        X5 = np.vstack(rows) if rows else np.zeros((0, len(XAU_B0_FEATURE_NAMES)), dtype=np.float64)
        ev = np.maximum(MIN_SIGMA_BPS, p4_sigma[:, hi] if n else np.asarray([]))
        max_abs = CLAMP_VOL_MULT * ev
        fit5_idx = oof_valid_idx if len(oof_valid_idx) >= 20 else np.where(valid)[0]
        m5 = B0HuberCombiner(alpha=250.0, epsilon=1.35)
        if len(fit5_idx) >= 5 and n:
            m5.fit(X5[fit5_idx], Y[fit5_idx, hi])
            if len(fit5_idx) >= 80:
                c1 = int(len(fit5_idx) * 0.40)
                c2 = int(len(fit5_idx) * 0.70)
                m5_a = B0HuberCombiner(alpha=250.0, epsilon=1.35).fit(
                    X5[fit5_idx[:c1]], Y[fit5_idx[:c1], hi]
                )
                m5_b = B0HuberCombiner(alpha=250.0, epsilon=1.35).fit(
                    X5[fit5_idx[:c2]], Y[fit5_idx[:c2], hi]
                )
                idx_a = fit5_idx[c1:c2]
                idx_b = fit5_idx[c2:]
                p_a = np.clip(m5_a.predict(X5[idx_a]), -max_abs[idx_a], max_abs[idx_a])
                p_b = np.clip(m5_b.predict(X5[idx_b]), -max_abs[idx_b], max_abs[idx_b])
                cal_idx = np.concatenate([idx_a, idx_b])
                p_cal = np.concatenate([p_a, p_b])
                resid_cal = Y[cal_idx, hi] - p_cal
                ev_cal = ev[cal_idx]
                vm_cal = p4_vol_mult[cal_idx, hi]
            elif len(fit5_idx) >= 40:
                cut5 = int(len(fit5_idx) * 0.65)
                m5_cal = B0HuberCombiner(alpha=250.0, epsilon=1.35).fit(
                    X5[fit5_idx[:cut5]], Y[fit5_idx[:cut5], hi]
                )
                cal_idx = fit5_idx[cut5:]
                p_cal = np.clip(m5_cal.predict(X5[cal_idx]), -max_abs[cal_idx], max_abs[cal_idx])
                resid_cal = Y[cal_idx, hi] - p_cal
                ev_cal = ev[cal_idx]
                vm_cal = p4_vol_mult[cal_idx, hi]
            else:
                p_cal = np.clip(m5.predict(X5[fit5_idx]), -max_abs[fit5_idx], max_abs[fit5_idx])
                resid_cal = Y[fit5_idx, hi] - p_cal
                ev_cal = ev[fit5_idx]
                vm_cal = p4_vol_mult[fit5_idx, hi]
        else:
            m5.fit(np.zeros((1, X5.shape[1] if X5.ndim == 2 else 1)), np.zeros(1))
            resid_cal = np.asarray([-30.0, 30.0], dtype=np.float64)
            ev_cal = np.asarray([15.0, 15.0], dtype=np.float64)
            vm_cal = np.asarray([1.0, 1.0], dtype=np.float64)
        ok_r = np.isfinite(resid_cal) & np.isfinite(ev_cal)
        p5_models.append(m5.to_state())
        p5_conformal.append({
            "resid": [float(v) for v in (resid_cal[ok_r] if np.any(ok_r) else np.asarray([-30.0, 30.0]))],
            "vol": [float(v) for v in (ev_cal[ok_r] if np.any(ok_r) else np.asarray([15.0, 15.0]))],
            "vm": [float(v) for v in (vm_cal[ok_r] if np.any(ok_r) else np.asarray([1.0, 1.0]))],
        })

    state = {
        "schema_version": contracts.SCHEMA_VERSION,
        "desk_key": DESK_KEY,
        "horizons": horizons,
        "pod1": {
            "momrev": momrev_state, "gru": gru_state,
            "gru_horizons": list(gru_hs),
            "feature_names": list(XAU_TECH_NAMES),
            "seq_len": SEQ_LEN, "seq_channels": SEQ_CHANNELS,
        },
        "pod2": {
            "models": p2_models, "feature_names": list(pod2_names),
            "resid_z10": p2_zq10, "resid_z90": p2_zq90,
        },
        "pod3": {
            "models": p3_models,
            "resid_q10": p3_resid_q10, "resid_q90": p3_resid_q90,
            "baseline_sigma": p3_baseline_sigma,
        },
        "pod4": {
            "prior": p4_prior_states, "interaction": p4_inter_states,
            "resid_q10": p4_resid_q10, "resid_q90": p4_resid_q90,
            "sigma_train": p4_sigma_train,
        },
        "pod5": {
            "models": p5_models, "conformal": p5_conformal,
            "feature_names": list(XAU_B0_FEATURE_NAMES),
        },
        "last_spot": float(spots[-1]) if len(spots) else 0.0,
        "desk_db": desk_db,
        "meta": {
            "engine_version": contracts.ENGINE_VERSION,
            "n_origins_train": int(n),
            "n_oof_meta_rows": int(len(meta_idx)),
            "n_pod2_features": int(X2.shape[1]) if X2.ndim == 2 else 0,
            "n_pod1_features": int(X1.shape[1]) if X1.ndim == 2 else 0,
            "n_news_kept": int(len(kept_news)),
            "model_names": [POD1_MODEL, POD2_MODEL, POD3_MODEL, POD4_MODEL, BRAIN_B0_MODEL],
        },
    }
    return state


# ---------------------------------------------------------------------------
# Live feature computation + prediction
# ---------------------------------------------------------------------------
def _xau_resolve_origins_from_db(desk_db: Path | str | None) -> tuple[list[int], list[float]]:
    if desk_db is None:
        return [], []
    p = Path(desk_db)
    if not p.exists():
        return [], []
    try:
        conn = sqlite3.connect(f"file:{p.resolve()}?mode=ro", uri=True)
        conn.row_factory = sqlite3.Row
        try:
            rows = conn.execute(
                "SELECT origin_epoch, spot_price_usd FROM decision_grid ORDER BY origin_epoch ASC"
            ).fetchall()
        finally:
            conn.close()
        return [int(r[0]) for r in rows], [safe_float(r[1]) for r in rows]
    except sqlite3.Error:
        return [], []


def _xau_normalize_live(
    live_data: Mapping[str, Any] | None, *, T_cut: int | None = None
) -> dict[str, Any]:
    ld = live_data or {}
    bars_coll = normalize_bars_collection(ld, default_code=XAU_SERIES)
    offers_coll = normalize_offers_collection(ld)
    raw_news = None
    for key in ("news", "news_items", "raw_news"):
        if key in ld:
            raw_news = ld.get(key)
            break
    news_items = (
        normalize_news_items(raw_news, max_analyzed_epoch=T_cut)
        if raw_news is not None
        else []
    )
    raw_macro = None
    for key in ("macro", "macro_events", "macro_calendar"):
        if key in ld:
            raw_macro = ld.get(key)
            break
    macro_events = normalize_macro_events(raw_macro) if raw_macro is not None else []
    intermarket = None
    for key in ("intermarket", "yahoo_intermarket", "intermarket_store"):
        if key in ld and isinstance(ld.get(key), Mapping):
            intermarket = ld.get(key)
            break
    return {
        "bars": bars_coll, "offers": offers_coll, "news": news_items,
        "macro": macro_events, "intermarket": intermarket, "raw": ld,
    }


def _xau_compute_features(T: int, state: Mapping[str, Any], live_data: Mapping[str, Any] | None) -> dict[str, Any]:
    T_int = int(T)
    norm = _xau_normalize_live(live_data, T_cut=T_int)
    bars_coll = norm["bars"]
    bars_main = filter_bars_causal(bars_coll.get(XAU_SERIES), T_int)
    ld = live_data or {}
    spot = safe_float(ld.get("spot_price_usd", ld.get("spot_usd", ld.get("spot", 0.0))), 0.0)
    if spot <= 0:
        _, px_last, _ = latest_bar_at(bars_main, T_int)
        spot = safe_float(px_last, 0.0)
    if spot <= 0:
        spot = safe_float(state.get("last_spot"), 0.0)
    tf1 = _xau_tech_features_for_origins(bars_main, [T_int], spot=[spot])
    paxg_all = (
        norm["offers"].get("BINANCE_PAXG_PUBLIC_API")
        or norm["offers"].get("PAXG_USD_PROXY")
        or norm["offers"].get("PAXG")
    )
    paxg_c = filter_offers_causal(paxg_all, T_int)
    vec2, names2, diag2 = _xau_pod2_features(paxg_c, spot, T_int, norm["intermarket"])
    kept_news = _prepare_xau_news(norm["news"], T_cut=T_int)
    news_state = _xau_news_state_at(kept_news, T_int, norm["macro"], xau_bars=bars_main)
    clock = _xau_clock_features(T_int)
    return {
        "T": T_int, "spot": spot, "bars_main": bars_main,
        "X1": tf1["X"], "seq1": tf1["X_seq"], "pod1_feature_names": tf1["feature_names"],
        "vol_scale": tf1["vol_scale_bps"],
        "pod2_vec": vec2, "pod2_names": names2, "pod2_diag": diag2,
        "pod3_vec": news_state["feature_vector"], "news_state": news_state,
        "clock": clock, "kept_news": kept_news,
    }


def confidence_from_q_xau(*, p10: float, p90: float, pred: float) -> float:
    sig = max(MIN_SIGMA_BPS, (safe_float(p90) - safe_float(p10)) / 2.5631)
    return float(clip(1.0 - math.exp(-abs(safe_float(pred)) / sig), 0.0, 1.0))


def _xau_run_pods(T_int: int, f: Mapping[str, Any], state: Mapping[str, Any],
                  horizons: Sequence[int]) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    k_h = len(horizons)
    # Pod 1
    p1_state = state["pod1"]
    momrev = p1_state.get("momrev") or {}
    gru_hs = [int(v) for v in (p1_state.get("gru_horizons") or [1, 3])]
    gru_pred: dict[int, tuple[float, float, float]] = {}
    gru_state = p1_state.get("gru")
    if gru_state is not None:
        try:
            m_gru = PyTorchSequenceRegressor.from_state(gru_state)
            pqg = m_gru.predict_quantiles(f["seq1"], f["X1"])
            for j, hi in enumerate(gru_hs):
                if j < pqg.shape[1]:
                    gru_pred[hi] = (float(pqg[0, j, 0]), float(pqg[0, j, 1]), float(pqg[0, j, 2]))
        except Exception:
            gru_pred = {}
    X1_row = np.asarray(f["X1"], dtype=np.float64)
    if X1_row.ndim == 1:
        X1_row = X1_row.reshape(1, -1)
    vsc = np.asarray(f["vol_scale"], dtype=np.float64).reshape(-1)
    vol_scale = float(vsc[0]) if vsc.size else 34.8
    pod1_vals: list[dict[str, Any]] = []
    for hi, h in enumerate(horizons):
        if hi in gru_pred:
            q10, q50, q90 = gru_pred[hi]
            sig = max(MIN_SIGMA_BPS, (q90 - q10) / 2.5631)
            pred = clip(q50, q10, q90)
            pod1_vals.append({
                "pred_bps": float(pred), "q10_bps": float(q10), "q50_bps": float(q50),
                "q90_bps": float(q90), "sigma_bps": float(sig),
                "confidence": confidence_from_q_xau(p10=q10, p90=q90, pred=pred),
                "regime_tag": "GRU_ATTN_QUANTILE",
                "payload": {"pod": "pod1", "arch": "XAU_POD1_MOMREV_GRU",
                            "head": "GRU_ATTENTION", "seq_len": SEQ_LEN,
                            "n_features": int(X1_row.shape[1])},
            })
            continue
        st_m = momrev.get(str(int(h))) or {}
        coef = np.asarray(st_m.get("coef") or [0.0] * 6, dtype=np.float64)
        floor_h, cap_h = st_m.get("vol_bounds") or [8.0, 120.0]
        vh = float(np.clip(vol_scale * math.sqrt(float(h) / 60.0), floor_h, cap_h))
        try:
            D = _xau_momrev_design(X1_row, np.asarray([vh], dtype=np.float64))
            zpred = float(np.clip((D @ coef)[0], -5.0, 5.0)) if D.shape[1] == coef.shape[0] else 0.0
        except Exception:
            zpred = 0.0
        pred = zpred * vh
        sig = max(MIN_SIGMA_BPS, safe_float(st_m.get("resid_sigma"), 15.0))
        rq10 = safe_float(st_m.get("resid_q10"), -1.2816 * sig)
        rq90 = safe_float(st_m.get("resid_q90"), 1.2816 * sig)
        pred_c = float(np.clip(pred, -3.5 * sig, 3.5 * sig))
        q10 = min(pred_c, pred_c + rq10)
        q90 = max(pred_c, pred_c + rq90)
        sig_out = max(MIN_SIGMA_BPS, (q90 - q10) / 2.5631)
        pod1_vals.append({
            "pred_bps": pred_c, "q10_bps": float(q10), "q50_bps": float(pred_c),
            "q90_bps": float(q90), "sigma_bps": float(sig_out),
            "confidence": confidence_from_q_xau(p10=q10, p90=q90, pred=pred_c),
            "regime_tag": "CAUSAL_MOMREV_OU",
            "payload": {"pod": "pod1", "arch": "XAU_POD1_MOMREV_GRU",
                        "head": "CAUSAL_MOMREV", "vol_h_bps": round(vh, 3),
                        "n_features": int(X1_row.shape[1])},
        })
    # Pod 2
    p2_state = state["pod2"]
    vec2 = np.asarray(f["pod2_vec"], dtype=np.float64).reshape(1, -1)
    vol_scale2 = safe_float(f["pod2_diag"].get("vol_scale_bps"), 34.8)
    pod2_vals: list[dict[str, Any]] = []
    for hi, h in enumerate(horizons):
        floor_h, cap_h = {30: (8.0, 90.0), 60: (10.0, 110.0), 120: (15.0, 170.0), 240: (20.0, 200.0)}.get(int(h), (8.0, 120.0))
        vh = float(np.clip(vol_scale2 * math.sqrt(float(h) / 60.0), floor_h, cap_h))
        try:
            mod2 = PrunedVolNormLGBM.from_state(p2_state["models"][hi])
            if vec2.shape[1] > 0 and mod2.median is not None and len(mod2.median) == vec2.shape[1]:
                z = float(mod2.predict_z(vec2)[0])
            else:
                z = 0.0
        except Exception:
            z = 0.0
        rz10 = safe_float((p2_state.get("resid_z10") or [0.0] * k_h)[hi], -1.2816)
        rz90 = safe_float((p2_state.get("resid_z90") or [0.0] * k_h)[hi], 1.2816)
        pred2 = z * vh
        q10 = min(pred2, (z + rz10) * vh)
        q90 = max(pred2, (z + rz90) * vh)
        sig2 = max(MIN_SIGMA_BPS, (q90 - q10) / 2.5631)
        diag2 = f["pod2_diag"]
        pod2_vals.append({
            "pred_bps": float(pred2), "q10_bps": float(q10), "q50_bps": float(pred2),
            "q90_bps": float(q90), "sigma_bps": float(sig2),
            "confidence": confidence_from_q_xau(p10=q10, p90=q90, pred=pred2),
            "regime_tag": f"VOL={vh:.1f}",
            "payload": {"pod": "pod2", "arch": "XAU_POD2_PAXG_INTERMARKET",
                        "vol_scale_bps": round(vol_scale2, 3), "vol_h_bps": round(vh, 3),
                        "n_features": int(vec2.shape[1]),
                        "paxg_basis_bps": round(safe_float(diag2.get("paxg_basis_bps"), 0.0), 4),
                        "dxy_z": round(safe_float(diag2.get("dxy_z"), 0.0), 4),
                        "us10y_z": round(safe_float(diag2.get("us10y_z"), 0.0), 4),
                        "vix_level": round(safe_float(diag2.get("vix_level"), 0.0), 4),
                        "jump_ratio": round(safe_float(diag2.get("jump_ratio"), 0.0), 4)},
        })
    return pod1_vals, pod2_vals


def _xau_run_pod3(f: Mapping[str, Any], state: Mapping[str, Any],
                  horizons: Sequence[int]) -> list[dict[str, Any]]:
    k_h = len(horizons)
    p3_state = state["pod3"]
    feat3 = np.asarray(f["pod3_vec"], dtype=np.float64).reshape(1, -1)
    news_state = f["news_state"]
    macro_st = news_state.get("macro") or {}
    pod3_vals: list[dict[str, Any]] = []
    for hi, h in enumerate(horizons):
        try:
            mod3 = TabularRidgeModel.from_state(p3_state["models"][hi])
            pred3 = float(mod3.predict(feat3)[0]) if feat3.shape[1] > 0 else 0.0
        except Exception:
            pred3 = 0.0
        has_news = bool(np.any(np.abs(feat3) > 1e-9))
        base_sig = max(MIN_SIGMA_BPS, safe_float((p3_state.get("baseline_sigma") or [15.0] * k_h)[hi], 15.0))
        if not has_news:
            pred3 = 0.0
            q10 = -1.2816 * base_sig
            q90 = 1.2816 * base_sig
        else:
            rq10 = safe_float((p3_state.get("resid_q10") or [-30.0] * k_h)[hi], -30.0)
            rq90 = safe_float((p3_state.get("resid_q90") or [30.0] * k_h)[hi], 30.0)
            q10 = min(pred3, pred3 + rq10)
            q90 = max(pred3, pred3 + rq90)
        sig3 = max(MIN_SIGMA_BPS, (q90 - q10) / 2.5631) if has_news else base_sig
        pod3_vals.append({
            "pred_bps": float(pred3), "q10_bps": float(q10), "q50_bps": float(pred3),
            "q90_bps": float(q90), "sigma_bps": float(sig3),
            "confidence": confidence_from_q_xau(p10=q10, p90=q90, pred=pred3) if has_news else 0.0,
            "regime_tag": f"NEWS_ACTIVE_{news_state['active_count']}" if has_news else "NO_NEWS_ARCHIVE",
            "active_count": int(news_state["active_count"]),
            "tier_dir": dict(news_state["tier_dir"]),
            "macro_impulse_bps": safe_float(news_state.get("macro_impulse_bps"), 0.0),
            "pre_event_shield": safe_float(macro_st.get("pre_event_shield", 0.0)),
            "payload": {"pod": "pod3", "arch": "XAU_POD3_GLOBAL_MACRO_NEWS",
                        "active_count": int(news_state["active_count"]),
                        "tier_dir": dict(news_state["tier_dir"]),
                        "novelty": int(news_state["novelty"]),
                        "macro_active_count": int(news_state.get("macro_active_count", 0)),
                        "macro_impulse_bps": round(safe_float(news_state.get("macro_impulse_bps"), 0.0), 4),
                        "pre_event_shield": int(macro_st.get("pre_event_shield", 0)),
                        "upcoming_events": list(macro_st.get("upcoming_events") or [])},
        })
    return pod3_vals


def _xau_compute_pod4(
    f: Mapping[str, Any], state: Mapping[str, Any], pod1_vals: list[dict[str, Any]],
    pod2_vals: list[dict[str, Any]], horizons: Sequence[int],
) -> tuple[list[dict[str, Any]], list[np.ndarray]]:
    k_h = len(horizons)
    clock = f["clock"]
    sessions = str(clock["session_phase"])
    regime = str(clock["clock_regime"])
    weekday = int(clock["utc_weekday"])
    p4_state = state["pod4"]
    pod4_vals: list[dict[str, Any]] = []
    x4_rows: list[np.ndarray] = []
    for hi, h in enumerate(horizons):
        try:
            prior = _XauPriorEngine.from_state(p4_state["prior"][hi])
        except Exception:
            prior = _XauPriorEngine()
        pout = prior.predict_one(sessions, regime, weekday)
        p1_pred = float(pod1_vals[hi]["pred_bps"])
        p2_pred = float(pod2_vals[hi]["pred_bps"])
        x4 = _xau_pod4_interaction_features(
            pout["prior_bps"], pout["vol_mult"], p1_pred, p2_pred, sessions, regime,
        )
        x4_rows.append(np.asarray(x4, dtype=np.float64))
        try:
            inter = B0HuberCombiner.from_state(p4_state["interaction"][hi])
            pred4 = float(inter.predict(x4.reshape(1, -1))[0]) if inter.coef_ is not None else pout["prior_bps"]
        except Exception:
            pred4 = pout["prior_bps"]
        vm = max(0.05, pout["vol_mult"])
        rq10 = safe_float((p4_state.get("resid_q10") or [-30.0] * k_h)[hi], -30.0)
        rq90 = safe_float((p4_state.get("resid_q90") or [30.0] * k_h)[hi], 30.0)
        sig_train = max(MIN_SIGMA_BPS, safe_float((p4_state.get("sigma_train") or [15.0] * k_h)[hi], 15.0))
        q10 = min(pred4, pred4 + rq10 * vm)
        q90 = max(pred4, pred4 + rq90 * vm)
        sig4 = max(MIN_SIGMA_BPS, sig_train * vm)
        pod4_vals.append({
            "pred_bps": float(pred4), "q10_bps": float(q10), "q50_bps": float(pred4),
            "q90_bps": float(q90), "sigma_bps": float(sig4),
            "vol_mult": float(vm), "prior_bps": float(pout["prior_bps"]),
            "confidence": confidence_from_q_xau(p10=q10, p90=q90, pred=pred4),
            "regime_tag": f"{sessions}|{regime}|WD{weekday}",
            "payload": {"pod": "pod4", "arch": "XAU_POD4_SESSION_TIME",
                        "session_phase": sessions, "clock_regime": regime,
                        "vol_mult": round(vm, 4), "prior_bps": round(float(pout["prior_bps"]), 4)},
        })
    return pod4_vals, x4_rows


def _xau_pod_features(T: int, state: Mapping[str, Any], live_data: Mapping[str, Any] | None) -> dict[str, Any]:
    f = _xau_compute_features(T, state, live_data)
    horizons = [int(h) for h in state.get("horizons", contracts.HORIZONS_MINUTES)]
    pod1_vals, pod2_vals = _xau_run_pods(int(f["T"]), f, state, horizons)
    pod3_vals = _xau_run_pod3(f, state, horizons)
    pod4_vals, x4_rows = _xau_compute_pod4(f, state, pod1_vals, pod2_vals, horizons)
    return {
        "pod1": {"features": np.asarray(f["X1"], dtype=np.float64)[0].tolist(),
                 "seq_shape": list(np.asarray(f["seq1"]).shape),
                 "feature_names": list(f["pod1_feature_names"])},
        "pod2": {"features": np.asarray(f["pod2_vec"], dtype=np.float64).tolist(),
                 "feature_names": list(f["pod2_names"])},
        "pod3": {"features": np.asarray(f["pod3_vec"], dtype=np.float64).tolist(),
                 "active_count": int(f["news_state"]["active_count"])},
        "pod4": {"features": np.concatenate(x4_rows).tolist() if x4_rows else [],
                 "clock": {k: sanitize_json(v) for k, v in f["clock"].items()}},
    }


def _xau_weekend_spot(T_int: int, state: Mapping[str, Any], live_data: Mapping[str, Any] | None) -> float:
    ld = live_data or {}
    spot = safe_float(ld.get("spot_price_usd", ld.get("spot_usd", ld.get("spot", 0.0))), 0.0)
    if spot > 0:
        return spot
    try:
        norm = _xau_normalize_live(live_data)
        bars_main = filter_bars_causal(norm["bars"].get(XAU_SERIES), T_int)
        _, px_last, _ = latest_bar_at(bars_main, T_int)
        if px_last is not None and safe_float(px_last) > 0:
            return float(px_last)
    except Exception:
        pass
    return safe_float(state.get("last_spot"), 0.0)


def _xau_make_rows(vals: list[dict[str, Any]], model_name: str, horizons: Sequence[int],
                   T_int: int, spot: float, *, is_weekend_closed: int = 0
                   ) -> tuple[dict[int, HorizonPrediction], list[dict[str, Any]]]:
    preds: dict[int, HorizonPrediction] = {}
    rows: list[dict[str, Any]] = []
    for hi, h in enumerate(horizons):
        v = vals[hi]
        hp = make_horizon_prediction(
            desk_key=DESK_KEY, origin_epoch=T_int, spot_price=spot, horizon_min=int(h),
            model_name=model_name, pred_bps=v["pred_bps"], sigma_bps=v["sigma_bps"],
            q10_bps=v["q10_bps"], q50_bps=v["q50_bps"], q90_bps=v["q90_bps"],
            payload=v.get("payload") or {}, regime_tag=v.get("regime_tag") or "",
            confidence=safe_float(v.get("confidence"), 0.0),
            is_weekend_closed=int(is_weekend_closed),
        )
        preds[int(h)] = hp
        rows.append(hp.to_row(DESK_KEY))
    return preds, rows


def _predict_xau(
    T: int, state: Mapping[str, Any], live_data: Mapping[str, Any] | None,
    desk_conn: sqlite3.Connection | None = None, *, use_llm: bool = False,
    runtime_db_path: Path | str | None = None, **kwargs: Any,
) -> dict[str, Any]:
    T_int = int(T)
    horizons = [int(h) for h in state.get("horizons", contracts.HORIZONS_MINUTES)]
    split = split_tag_for_epoch(T_int)

    # ---- Strict XAU market-clock invariant: ZERO work / ZERO LLM when closed
    wknd_closed = is_xau_weekend_closed(T_int)
    maint_closed = (not wknd_closed) and is_xau_daily_maintenance(T_int)
    if wknd_closed or maint_closed:
        spot = _xau_weekend_spot(T_int, state, live_data)
        closed_model = WEEKEND_CLOSED_MODEL if wknd_closed else MAINT_BREAK_MODEL
        closed_tag = "WEEKEND_CLOSED" if wknd_closed else "MAINT_BREAK"
        wknd_flag = 1 if wknd_closed else 0
        closed_vals = [{
            "pred_bps": 0.0, "q10_bps": 0.0, "q50_bps": 0.0, "q90_bps": 0.0,
            "sigma_bps": 0.0, "confidence": 0.0, "regime_tag": closed_tag,
            "payload": {"model_family": closed_model, "is_weekend_closed": wknd_flag,
                        "is_daily_maintenance": 1 if maint_closed else 0},
        } for _ in horizons]
        preds, rows = _xau_make_rows(
            closed_vals, closed_model, horizons, T_int, spot, is_weekend_closed=wknd_flag,
        )
        pod_tables = {
            "pod1_tech_signals": list(rows),
            "pod2_pattern_signals": list(rows),
            "pod3_news_signals": list(rows),
            "pod4_time_signals": list(rows),
        }
        relay: dict[str, dict[str, Any]] = {}
        for h, hp in preds.items():
            relay[str(h)] = compact_relay_summary(
                desk_key=DESK_KEY, origin_epoch=T_int, split_tag=split, horizon_min=h,
                tier=closed_tag, desk_model_name=closed_model,
                expires_epoch=hp.expires_epoch, ttl_sec=hp.ttl_sec,
                pred_bps=0.0, sigma_bps=0.0, direction="FLAT", confidence=0.0,
                q10_bps=0.0, q50_bps=0.0, q90_bps=0.0,
                is_weekend_closed=wknd_flag, news_active=0, macro_active=0,
            )
        result = DeskTickResult(
            desk_key=DESK_KEY, origin_epoch=T_int, split_tag=split, spot_price=spot,
            is_weekend_closed=wknd_flag, pod_signals=pod_tables,
            desk_brain_signals=list(rows), predictions=preds,
            relay_summary=relay,
            meta={
                "llm": {"used": False, "tier": closed_tag, "error": None,
                        "llm_calls": 0, "spend_usd_today": 0.0, "budget_exceeded": False},
                "weekend_closed": bool(wknd_closed),
                "maintenance_break": bool(maint_closed),
                "combo_b_rows": 0,
                "clock": {"weekend_closed": bool(wknd_closed), "maintenance_break": bool(maint_closed)},
            },
        )
        return result.to_dict()

    f = _xau_compute_features(T_int, state, live_data)
    spot = float(f["spot"])
    clock = f["clock"]
    pod1_vals, pod2_vals = _xau_run_pods(T_int, f, state, horizons)
    pod3_vals = _xau_run_pod3(f, state, horizons)
    pod4_vals, _ = _xau_compute_pod4(f, state, pod1_vals, pod2_vals, horizons)
    news_state = f["news_state"]

    # Pod 5: B0 numeric desk brain
    p5_state = state["pod5"]
    try:
        sc = CausalPodScorecard(
            DESK_KEY, desk_db_path=state.get("desk_db") or runtime_db_path,
            desk_conn=desk_conn,
        )
        wv = sc.weight_vectors(T_int, conn=desk_conn)
    except Exception:
        wv = {"mae_w": {h: np.full(4, 0.25) for h in horizons},
              "hit_w": {h: np.zeros(4) for h in horizons}}
    b0_predictions: dict[int, HorizonPrediction] = {}
    b0_rows: list[dict[str, Any]] = []
    b0_numeric: dict[str, dict[str, Any]] = {}
    for hi, h in enumerate(horizons):
        p1v, p2v, p3v, p4v = pod1_vals[hi], pod2_vals[hi], pod3_vals[hi], pod4_vals[hi]
        pods_dict = {"pod1": p1v, "pod2": p2v, "pod3": p3v, "pod4": p4v}
        w = wv["mae_w"].get(int(h), np.full(4, 0.25))
        hw = wv["hit_w"].get(int(h), np.zeros(4))
        x5 = _xau_b0_features(pods_dict, clock, w, hw).reshape(1, -1)
        try:
            m5 = B0HuberCombiner.from_state(p5_state["models"][hi])
            pred5_raw = float(m5.predict(x5)[0]) if m5.coef_ is not None else 0.0
        except Exception:
            pred5_raw = 0.0
        ev = max(MIN_SIGMA_BPS, float(p4v["sigma_bps"]))
        max_abs = CLAMP_VOL_MULT * ev
        pred5 = clip(pred5_raw, -max_abs, max_abs)
        conf_st = (p5_state.get("conformal") or [{}] * len(horizons))[hi] or {}
        resid_tr = np.asarray(conf_st.get("resid", [-30.0, 30.0]), dtype=np.float64)
        vol_tr = np.asarray(conf_st.get("vol", [15.0, 15.0]), dtype=np.float64)
        vm_tr = np.asarray(conf_st.get("vm", [1.0, 1.0]), dtype=np.float64)
        q10a, q50a, q90a, _ = vol_stratified_conformal(
            resid_tr, vol_tr, vm_tr, np.asarray([pred5]), np.asarray([ev]),
            np.asarray([float(p4v["vol_mult"])]),
        )
        q10 = clip(float(q10a[0]), -3.5 * ev, 3.5 * ev)
        q90 = clip(float(q90a[0]), -3.5 * ev, 3.5 * ev)
        q50 = clip(float(q50a[0]), q10, q90)
        q10 = min(q10, q50); q90 = max(q90, q50)
        sig5 = max(MIN_SIGMA_BPS, (q90 - q10) / 2.5631)
        payload = {
            "model_family": BRAIN_B0_MODEL,
            "pod1_pred_bps": round(p1v["pred_bps"], 4), "pod1_sigma_bps": round(p1v["sigma_bps"], 4),
            "pod1_model": POD1_MODEL,
            "pod2_pred_bps": round(p2v["pred_bps"], 4), "pod2_sigma_bps": round(p2v["sigma_bps"], 4),
            "pod2_model": POD2_MODEL,
            "pod3_pred_bps": round(p3v["pred_bps"], 4), "pod3_sigma_bps": round(p3v["sigma_bps"], 4),
            "pod3_model": POD3_MODEL,
            "pod4_pred_bps": round(p4v["pred_bps"], 4), "pod4_sigma_bps": round(p4v["sigma_bps"], 4),
            "pod4_model": POD4_MODEL,
            "expected_vol_bps": round(ev, 4), "max_abs_bps": round(max_abs, 4),
            "weights_mae": [round(float(v), 5) for v in w],
            "weights_hit": [round(float(v), 5) for v in hw],
        }
        hp = make_horizon_prediction(
            desk_key=DESK_KEY, origin_epoch=T_int, spot_price=spot, horizon_min=h,
            model_name=BRAIN_B0_MODEL, pred_bps=pred5, sigma_bps=sig5,
            q10_bps=q10, q50_bps=q50, q90_bps=q90, payload=payload,
            regime_tag="B0_NUMERIC",
            confidence=confidence_from_q_xau(p10=q10, p90=q90, pred=pred5),
        )
        b0_predictions[h] = hp
        b0_rows.append(hp.to_row(DESK_KEY))
        b0_numeric[str(h)] = {
            "pred_bps": hp.pred_return_bps, "q10_bps": hp.q10_bps,
            "q50_bps": hp.q50_bps, "q90_bps": hp.q90_bps,
            "sigma_bps": hp.sigma_bps, "max_abs_bps": max_abs,
        }

    # LLM desk head (gated; fail-open to deterministic B0)
    pay2_first = (
        pod2_vals[0].get("payload")
        if pod2_vals and isinstance(pod2_vals[0].get("payload"), Mapping)
        else {}
    )
    dossier = {
        "clock": {k: sanitize_json(v) for k, v in clock.items()},
        "pod_anchor": {
            str(h): {
                "pod1": round(pod1_vals[hi]["pred_bps"], 3),
                "pod1_sig": round(pod1_vals[hi]["sigma_bps"], 3),
                "pod2": round(pod2_vals[hi]["pred_bps"], 3),
                "pod2_sig": round(pod2_vals[hi]["sigma_bps"], 3),
                "pod3": round(pod3_vals[hi]["pred_bps"], 3),
                "pod3_sig": round(pod3_vals[hi]["sigma_bps"], 3),
                "pod4": round(pod4_vals[hi]["pred_bps"], 3),
                "pod4_sig": round(pod4_vals[hi]["sigma_bps"], 3),
            } for hi, h in enumerate(horizons)
        },
        "intermarket_snapshot": {
            "paxg_basis_bps": safe_float(pay2_first.get("paxg_basis_bps"), 0.0),
            "dxy_z": safe_float(pay2_first.get("dxy_z"), 0.0),
            "us10y_z": safe_float(pay2_first.get("us10y_z"), 0.0),
            "vix_level": safe_float(pay2_first.get("vix_level"), 0.0),
        },
        "news_active": int(news_state.get("active_count", 0)),
        "macro_active": int(news_state.get("macro_active_count", 0)),
        "pre_event_shield_strength": round(
            safe_float(((news_state.get("macro") or {}).get("pre_event_shield_strength")), 0.0), 3
        ),
        "upcoming_macro_radar": list(((news_state.get("macro") or {}).get("upcoming_events") or [])),
        "ai_analyzed_news": list(news_state.get("ai_analyzed_news") or []),
        "top_active_news": list(news_state.get("top_active_news") or []),
    }
    xau_prompt_extra = (
        "For XAUUSD, actively synthesize `dossier.ai_analyzed_news` (major central banks US/JP/EU/UK/CN/CH/CA, "
        "global equities, COMEX/LBMA/LME/SGE metals, WTI/Brent/OPEC/EIA energy), "
        "`dossier.upcoming_macro_radar`, and `dossier.intermarket_snapshot` (`dxy_z`, `us10y_z`, `vix_level`) "
        "against `b0_anchor`; apply decisive bounded `adj_bps` when credible AI-analyzed catalysts clearly shift risk, "
        "or explain briefly in `reason_fa` why B0 stands."
    )
    llm_call_kwargs: dict[str, Any] = {
        "use_llm": bool(use_llm),
        "runtime_conn": desk_conn,
        "runtime_db_path": runtime_db_path,
        "system_prompt_extra": xau_prompt_extra,
    }
    for opt_key in ("api_key", "env_path", "model_id", "daily_budget_usd", "http_call", "utc_date"):
        if opt_key in kwargs and kwargs[opt_key] is not None:
            llm_call_kwargs[opt_key] = kwargs[opt_key]
    llm_out = call_desk_head_llm(
        DESK_KEY, T_int, b0_numeric, dossier, **llm_call_kwargs
    )
    desk_rows = list(b0_rows)
    combo_preds: dict[int, HorizonPrediction] = {}
    if llm_out.get("used"):
        llm_preds = llm_out.get("predictions") or {}
        for hi, h in enumerate(horizons):
            lp = llm_preds.get(str(h))
            if not isinstance(lp, Mapping):
                continue
            lp_q10 = safe_float(lp.get("q10_bps"), 0.0)
            lp_q90 = safe_float(lp.get("q90_bps"), 0.0)
            lp_pred = safe_float(lp.get("pred_bps"), 0.0)
            hp2 = make_horizon_prediction(
                desk_key=DESK_KEY, origin_epoch=T_int, spot_price=spot, horizon_min=h,
                model_name=BRAIN_COMBO_B_MODEL, pred_bps=lp_pred,
                sigma_bps=safe_float(lp.get("sigma_bps"), MIN_SIGMA_BPS),
                q10_bps=lp_q10,
                q50_bps=safe_float(lp.get("q50_bps"), lp_pred),
                q90_bps=lp_q90,
                payload={
                    "model_family": BRAIN_COMBO_B_MODEL,
                    "llm_used": True, "llm_model": llm_out.get("model_id"),
                    "adj_bps": round(safe_float(lp.get("adj_bps")), 4),
                    "veto_neutral": bool(lp.get("veto_neutral", False)),
                    "clamp_activated": bool(llm_out.get("clamp_activated")),
                    "confidence_mult": safe_float(llm_out.get("confidence_mult"), 1.0),
                    "reason_fa": llm_out.get("reason_fa") or "",
                },
                regime_tag="DESK_HEAD_LIVE",
                confidence=confidence_from_q_xau(p10=lp_q10, p90=lp_q90, pred=lp_pred),
            )
            combo_preds[h] = hp2
            desk_rows.append(hp2.to_row(DESK_KEY))

    ai_active = bool(llm_out.get("used")) and len(combo_preds) == len(horizons)
    active_preds = combo_preds if ai_active else b0_predictions
    active_tier = "DESK_HEAD_LIVE" if ai_active else "B0_NUMERIC"
    active_model_name = BRAIN_COMBO_B_MODEL if ai_active else BRAIN_B0_MODEL

    def _mk_pod(vals: list[dict[str, Any]], model_name: str):
        return _xau_make_rows(vals, model_name, horizons, T_int, spot)[1]

    pod_tables = {
        "pod1_tech_signals": _mk_pod(pod1_vals, POD1_MODEL),
        "pod2_pattern_signals": _mk_pod(pod2_vals, POD2_MODEL),
        "pod3_news_signals": _mk_pod(pod3_vals, POD3_MODEL),
        "pod4_time_signals": _mk_pod(pod4_vals, POD4_MODEL),
    }
    relay: dict[str, dict[str, Any]] = {}
    for h, hp in active_preds.items():
        relay[str(h)] = compact_relay_summary(
            desk_key=DESK_KEY, origin_epoch=T_int, split_tag=split, horizon_min=h,
            tier=active_tier, desk_model_name=active_model_name,
            expires_epoch=hp.expires_epoch, ttl_sec=hp.ttl_sec,
            pred_bps=hp.pred_return_bps, sigma_bps=hp.sigma_bps,
            direction=hp.direction, confidence=hp.confidence,
            q10_bps=hp.q10_bps, q50_bps=hp.q50_bps, q90_bps=hp.q90_bps,
            is_weekend_closed=0, news_active=int(news_state.get("active_count", 0)),
            macro_active=int(news_state.get("macro_active_count", 0)),
        )
    result = DeskTickResult(
        desk_key=DESK_KEY, origin_epoch=T_int, split_tag=split, spot_price=spot,
        is_weekend_closed=0, pod_signals=pod_tables,
        desk_brain_signals=desk_rows, predictions=active_preds,
        relay_summary=relay,
        meta={
            "llm": {
                "used": bool(llm_out.get("used")),
                "tier": llm_out.get("tier"),
                "model_id": llm_out.get("model_id"),
                "error": llm_out.get("error"),
                "llm_calls": int(llm_out.get("llm_calls", 0)),
                "spend_usd_today": safe_float(llm_out.get("spend_usd_today")),
                "budget_exceeded": bool(llm_out.get("budget_exceeded")),
                "clamp_activated": bool(llm_out.get("clamp_activated")),
                "confidence_mult": safe_float(llm_out.get("confidence_mult"), 1.0),
                "reason_fa": str(llm_out.get("reason_fa") or ""),
            },
            "combo_b_rows": int(len(combo_preds)),
            "clock": {k: sanitize_json(v) for k, v in clock.items()},
            "news_active": int(news_state.get("active_count", 0)),
            "macro_active": int(news_state.get("macro_active_count", 0)),
        },
    )
    return result.to_dict()


class XauDeskEngine:
    """V3.3 XAU desk runtime with clean fit/predict API."""

    def __init__(self, bundle_state: Mapping[str, Any] | None = None) -> None:
        self.bundle_state: dict[str, Any] | None = (
            dict(bundle_state) if bundle_state is not None else None
        )

    @classmethod
    def from_state(cls, bundle_state: Mapping[str, Any]) -> "XauDeskEngine":
        return cls(bundle_state)

    def fit(
        self, *, bars: Any = None, offers: Any = None, news: Any = None,
        macro: Any = None, intermarket: Any = None,
        origins: Sequence[int] | None = None, outcomes: Any = None,
        desk_db: Path | str | None = None, ohlcv_db: Path | str | None = None,
        market_store_db: Path | str | None = None, news_db: Path | str | None = None,
        macro_db: Path | str | None = None, since_epoch: int | None = None,
        until_epoch: int | None = None, max_train_origins: int | None = None,
        load_intermarket: bool = False, yahoo_cache_dir: Path | str | None = None,
        **kwargs: Any,
    ) -> dict[str, Any]:
        bar_coll = _xau_resolve_fit_bars(bars, ohlcv_db, since_epoch, until_epoch)
        offer_coll = _xau_resolve_fit_offers(offers, market_store_db, since_epoch, until_epoch)
        news_items = _xau_resolve_fit_news(news, news_db, since_epoch, until_epoch)
        macro_events = _xau_resolve_fit_macro(macro, macro_db, since_epoch, until_epoch)
        inter = intermarket
        if inter is None and load_intermarket:
            try:
                inter = live_feeds.load_cached_yahoo_intermarket(
                    yahoo_cache_dir or contracts.DEFAULT_V33_CACHE_DIR
                )
            except Exception:
                inter = None
        db_origins, db_spots = _xau_resolve_origins_from_db(desk_db)
        bar_main = bar_coll.get(XAU_SERIES)
        if origins is not None and len(origins) > 0:
            origins_arr = np.sort(np.asarray(origins, dtype=np.int64))
            spots = [
                db_spots[db_origins.index(int(t))] if int(t) in db_origins else _xau_close_at(bar_main, int(t))
                for t in origins_arr
            ]
        elif db_origins:
            origins_arr = np.asarray(db_origins, dtype=np.int64)
            spots = list(db_spots)
        elif bar_main and len(bar_main.get("bar_epoch", [])) > 0:
            ep = np.asarray(bar_main["bar_epoch"], dtype=np.int64)
            t0 = int(ep[0]) + 3600
            t_last = int(ep[-1]) - 240 * 60
            if t_last <= t0:
                origins_arr = np.asarray([int(ep[-1])], dtype=np.int64)
            else:
                origins_arr = np.arange(t0, t_last + 1, 900, dtype=np.int64)
            spots = []
        else:
            origins_arr = np.asarray([], dtype=np.int64)
            spots = []
        if max_train_origins is not None and len(origins_arr) > max(1, int(max_train_origins)):
            sel = np.linspace(0, len(origins_arr) - 1, int(max_train_origins)).astype(np.int64)
            sel = np.unique(sel)
            origins_arr = origins_arr[sel]
        spots_arr = np.asarray([
            sp if math.isfinite(sp) and sp > 0 else _xau_close_at(bar_main, int(t))
            for t, sp in zip(
                origins_arr,
                spots if len(spots) == len(origins_arr) else [float("nan")] * len(origins_arr),
            )
        ], dtype=np.float64)
        spots_arr = np.where(np.isfinite(spots_arr) & (spots_arr > 0), spots_arr, 0.0)
        Y = _xau_resolve_outcomes(outcomes, origins_arr, spots_arr, bar_main, desk_db=desk_db)
        state = _fit_xau_state(
            origins_arr, spots_arr, Y, bar_coll, offer_coll, news_items,
            macro_events, intermarket=inter,
            desk_db=str(desk_db) if desk_db is not None else None,
        )
        self.bundle_state = state
        return state

    def predict_origin(
        self, T: int, bundle_state: Mapping[str, Any] | None = None,
        live_data: Mapping[str, Any] | None = None, desk_conn: sqlite3.Connection | None = None,
        *, use_llm: bool = False, **kwargs: Any,
    ) -> dict[str, Any]:
        state = bundle_state if bundle_state is not None else self.bundle_state
        if state is None:
            raise ValueError("XauDeskEngine has no fitted bundle_state")
        return _predict_xau(int(T), state, live_data or {}, desk_conn, use_llm=bool(use_llm), **kwargs)

    def build_pod_features(self, T: int, live_data: Mapping[str, Any] | None = None,
                           bundle_state: Mapping[str, Any] | None = None) -> dict[str, Any]:
        state = bundle_state if bundle_state is not None else self.bundle_state
        if state is None:
            raise ValueError("XauDeskEngine has no fitted bundle_state")
        return _xau_pod_features(int(T), state, live_data or {})


def fit(**kwargs: Any) -> dict[str, Any]:
    return XauDeskEngine().fit(**kwargs)


def predict_origin(
    T: int, bundle_state: Mapping[str, Any], live_data: Mapping[str, Any] | None,
    desk_conn: sqlite3.Connection | None = None, *, use_llm: bool = False, **kwargs: Any,
) -> dict[str, Any]:
    return XauDeskEngine(bundle_state).predict_origin(
        T, bundle_state, live_data, desk_conn, use_llm=use_llm, **kwargs
    )


