"""V3.3 Abshodeh Specialist Desk engine (production Workstream B).

Target: pure Abshodeh Bubble delta (``bubble_bps = 10000 * ln(abshodeh / parity_fair)``
where ``parity_fair = herat * xau * PARITY_FACTOR``).

Pods:
  Pod 1 ``ABSHODEH_POD1_GRU_OU``            GRU-Attention (30/60m) + Causal OU (120/240m)
  Pod 2 ``ABSHODEH_POD2_OFFER59_LGBM``      causal 59-pattern offer catalog + PrunedLGBM
  Pod 3 ``ABSHODEH_POD3_NEWS_GOLDMACRO``    Iran/gold news hygiene + macro calendar Ridge
  Pod 4 ``ABSHODEH_POD4_TIME_INTERACTION``  Tehran session/Jalali-weekday prior + interactions
  Pod 5 ``ABSHODEH_DESK_BRAIN_B0`` / ``ABSHODEH_DESK_COMBO_B``

Zero dependencies on legacy lab/orchestrator modules, zero ``offer_relations`` (K1)
or ``melted_relationships`` (K5) usage.
"""

from __future__ import annotations

import math
import re
import sqlite3
from pathlib import Path
from typing import Any, Mapping, Sequence

import numpy as np

from . import contracts, live_feeds
from .desk_common import (
    B0HuberCombiner, CausalPodScorecard, CLAMP_VOL_MULT, DeskTickResult,
    HorizonPrediction, MIN_SIGMA_BPS, PrunedVolNormLGBM,
    PyTorchSequenceRegressor, TabularRidgeModel, call_desk_head_llm, clip,
    compact_relay_summary, compute_rolling_pod_scorecard_arrays, ema_series, filter_bars_causal,
    filter_offers_causal, is_xau_market_open, is_xau_weekend_closed,
    latest_bar_at, make_horizon_prediction, normalize_bars_collection,
    normalize_macro_events, normalize_news_items, normalize_offer_stream,
    normalize_offers_collection, resample_bars, resolve_causal_ai_fields,
    rolling_max, rolling_mean,
    rolling_min, rolling_std, safe_div, safe_float, safe_int, sanitize_json,
    select_b0_alpha_oof, split_tag_for_epoch, tehran_parts, vol_stratified_conformal,
)
from .offer_pattern_catalog import PATTERN_NAMES, scan_offer_stream_events

# Optional numba guard: works identically under bubble-lab-venv and tb-test-venv.
def _load_optional_njit() -> Any | None:
    try:
        from numba import njit as _candidate  # type: ignore
    except Exception:
        return None
    try:
        # Probe catches broken numba/numpy ABI combos (e.g. numpy 2.x without np.trapz).
        @_candidate
        def _probe(v: int) -> int:
            return v + 1
        if int(_probe(1)) != 2:
            return None
    except Exception:
        return None
    return _candidate


_numba_njit = _load_optional_njit()


def njit(*args: Any, **kwargs: Any) -> Any:
    """No-op ``numba.njit`` decorator when numba is unavailable/unusable."""

    if _numba_njit is not None:
        return _numba_njit(*args, **kwargs)
    if len(args) == 1 and callable(args[0]) and not kwargs:
        return args[0]

    def _decorator(fn: Any) -> Any:
        return fn

    return _decorator


DESK_KEY = "ABSHODEH"
POD1_MODEL = "ABSHODEH_POD1_GRU_OU"
POD2_MODEL = "ABSHODEH_POD2_OFFER59_LGBM"
POD3_MODEL = "ABSHODEH_POD3_NEWS_GOLDMACRO"
POD4_MODEL = "ABSHODEH_POD4_TIME_INTERACTION"
BRAIN_B0_MODEL = "ABSHODEH_DESK_BRAIN_B0"
BRAIN_COMBO_B_MODEL = "ABSHODEH_DESK_COMBO_B"

PN_TOM = "ABSHODEH_PAPER_TOMORROW"
PN_TOD = "ABSHODEH_PAPER_TODAY"
PH_TOM = "ABSHODEH_PHYSICAL_TOMORROW"
PH_TOD = "ABSHODEH_PHYSICAL_TODAY"
SWIM_TOM = "ABSHODEH_SWIM_TOMORROW"
HERAT = "HERAT_PAPER_TOMORROW"
XAU = "XAUUSD"
USDT = "USDT_IRT"
VALID_SERIES = PN_TOM
SERIES_CODES = (PN_TOM, PH_TOM, SWIM_TOM, PN_TOD, PH_TOD, HERAT, XAU, USDT)
PRIVATE_GOLD = "PRIVATE_GOLD_CHANNEL"

SEQ_LEN = 64
SEQ_CHANNELS = 12
SEQ_BUCKET_SEC = 300

ABSHODEH_VOL_BOUNDS = {
    30: (8.0, 70.0), 60: (11.0, 100.0), 120: (15.0, 140.0), 240: (20.0, 200.0),
}
STALE_SEC = 900.0
PATTERN_COUNT = len(PATTERN_NAMES)

# Tehran sessions (minutes-of-day).
S1 = "S1_OPEN_09_1130"
S2 = "S2_FULL_6TAB_1130_1530"
S3 = "S3_US_OVERLAP_1530_1830"
S4 = "S4_EVE_TOM_USDT_1830_2200"
OFF = "OFF_HOURS"
SESSIONS_4 = (S1, S2, S3, S4)
SESSION_PHASES = (S1, S2, S3, S4, OFF)
SESSION_BOUNDS = {
    S1: (540, 690), S2: (690, 930), S3: (930, 1110), S4: (1110, 1320),
}

W_OPEN = "WEEKDAY_ALL_OPEN"
W_FRI = "FRI_PHYS_CLOSED"
W_SAT = "SAT_SUN_XAU_CLOSED"
WEEKEND_REGIMES = (W_OPEN, W_FRI, W_SAT)

# News tiers (Pod 3).
TIER_L4 = "L4_KINETIC_SANCTIONS_SHOCK"
TIER_L3 = "L3_GOLD_COIN_AUCTION_POLICY"
TIER_L2 = "L2_GLOBAL_MACRO_GOLD_EVENT"
TIER_L1 = "L1_GOLD_RHETORIC"
NEWS_TIERS = (TIER_L1, TIER_L2, TIER_L3, TIER_L4)
NEWS_TTL = {TIER_L4: 14400, TIER_L3: 10800, TIER_L2: 10800, TIER_L1: 3600}
NEWS_WEIGHT = {TIER_L4: 1.0, TIER_L3: 0.85, TIER_L2: 0.6, TIER_L1: 0.2}
NEWS_HALF_LIFE = {TIER_L4: 7200.0, TIER_L3: 5400.0, TIER_L2: 5400.0, TIER_L1: 1800.0}
NEWS_LATENCY_SEC = 180

ABSHODEH_NEWS_FEATURE_NAMES = [
    "tier_dir_l1", "tier_dir_l2", "tier_dir_l3", "tier_dir_l4",
    "corroboration_log", "novelty", "active_count_log",
    "macro_active_count", "macro_impulse_bps", "macro_initial_surprise_z",
    "pre_event_shield", "pre_event_shield_strength", "tape_bps_scaled",
]


# ---------------------------------------------------------------------------
# Pure bubble / price helpers
# ---------------------------------------------------------------------------
def _series_close_at(bars: Mapping[str, np.ndarray] | None, target_epoch: int) -> float:
    if not bars or len(bars.get("bar_epoch", [])) == 0:
        return float("nan")
    ep = np.asarray(bars["bar_epoch"], dtype=np.int64)
    idx = int(np.searchsorted(ep, int(target_epoch) - 60, side="right")) - 1
    if idx < 0:
        return float("nan")
    px = float(bars["close"][idx])
    return px if math.isfinite(px) and px > 0 else float("nan")


def _abshodeh_bubble_at(bars_coll: Mapping[str, Mapping[str, np.ndarray]] | None, T: int) -> tuple[float, float, float]:
    """Return ``(spot_toman, parity_toman, bubble_bps)`` strictly at ``T``."""
    coll = bars_coll or {}
    pn = _series_close_at(coll.get(PN_TOM), int(T))
    herat = _series_close_at(coll.get(HERAT), int(T))
    xau = _series_close_at(coll.get(XAU), int(T))
    parity = herat * xau * contracts.PARITY_FACTOR if (
        math.isfinite(herat) and math.isfinite(xau) and herat > 0 and xau > 0
    ) else float("nan")
    bubble = float("nan")
    if math.isfinite(pn) and pn > 0 and math.isfinite(parity) and parity > 0:
        bubble = float(10000.0 * math.log(pn / parity))
    return (pn if math.isfinite(pn) and pn > 0 else 0.0,
            parity if math.isfinite(parity) and parity > 0 else 0.0,
            bubble if math.isfinite(bubble) else 0.0)


def _log_bps_ratio(a: np.ndarray, b: np.ndarray) -> np.ndarray:
    a = np.asarray(a, dtype=np.float64)
    b = np.asarray(b, dtype=np.float64)
    out = np.zeros(np.broadcast(a, b).shape, dtype=np.float64)
    ok = np.isfinite(a) & np.isfinite(b) & (a > 0) & (b > 0)
    with np.errstate(divide="ignore", invalid="ignore"):
        vals = 10000.0 * np.log(a / b)
    out = np.where(ok, vals, out)
    return np.where(np.isfinite(out), out, 0.0)


def _ffill_finite(arr: np.ndarray, default: float = 0.0) -> np.ndarray:
    x = np.asarray(arr, dtype=np.float64)
    n = len(x)
    if n == 0:
        return x.copy()
    ok = np.isfinite(x)
    if not np.any(ok):
        return np.full(n, float(default), dtype=np.float64)
    idx = np.where(ok, np.arange(n), -1)
    idx = np.maximum.accumulate(idx)
    out = np.where(idx >= 0, x[np.maximum(idx, 0)], float(default))
    return np.where(np.isfinite(out), out, float(default))


def _grid_close(bars: Mapping[str, np.ndarray] | None, grid_end: np.ndarray) -> np.ndarray:
    """Last completed minute-bar close at each grid end (forward filled, NaN if none)."""
    g = np.asarray(grid_end, dtype=np.int64)
    n = len(g)
    if not bars or len(bars.get("bar_epoch", [])) == 0 or n == 0:
        return np.full(n, np.nan, dtype=np.float64)
    ep = np.asarray(bars["bar_epoch"], dtype=np.int64)
    cl = np.asarray(bars["close"], dtype=np.float64)
    idx = np.searchsorted(ep, g - 60, side="right") - 1
    out = np.full(n, np.nan, dtype=np.float64)
    ok = idx >= 0
    if np.any(ok):
        out[ok] = cl[idx[ok]]
    return _ffill_finite(out, default=np.nan) if np.any(np.isfinite(out)) else np.full(n, np.nan)


def _grid_age(bars: Mapping[str, np.ndarray] | None, grid_end: np.ndarray) -> np.ndarray:
    g = np.asarray(grid_end, dtype=np.int64)
    n = len(g)
    if not bars or len(bars.get("bar_epoch", [])) == 0 or n == 0:
        return np.full(n, 99999.0, dtype=np.float64)
    ep = np.asarray(bars["bar_epoch"], dtype=np.int64)
    idx = np.searchsorted(ep, g - 60, side="right") - 1
    age = np.full(n, 99999.0, dtype=np.float64)
    ok = idx >= 0
    if np.any(ok):
        age[ok] = np.maximum(0.0, g[ok].astype(np.float64) - (ep[idx[ok]] + 60).astype(np.float64))
    return np.clip(age, 0.0, 200000.0)


def _bucket_lag(arr: np.ndarray, lag: int) -> np.ndarray:
    x = np.asarray(arr, dtype=np.float64)
    out = np.zeros_like(x)
    if lag > 0 and len(x) > lag:
        out[lag:] = x[lag:] - x[:-lag]
    return np.where(np.isfinite(out), out, 0.0)


def _bucket_ret_bps(px: np.ndarray, lag: int) -> np.ndarray:
    p = np.asarray(px, dtype=np.float64)
    out = np.zeros_like(p)
    if lag > 0 and len(p) > lag:
        ok = np.isfinite(p[lag:]) & np.isfinite(p[:-lag]) & (p[lag:] > 0) & (p[:-lag] > 0)
        vals = np.zeros(len(p) - lag, dtype=np.float64)
        vals[ok] = 10000.0 * np.log(p[lag:][ok] / p[:-lag][ok])
        out[lag:] = np.where(np.isfinite(vals), vals, 0.0)
    return np.clip(out, -1500.0, 1500.0)


def _tech_feature_names() -> list[str]:
    names = ["bubble_level_bps"]
    names += [f"bubble_z_{nm}" for nm in ("2h", "6h", "24h", "72h", "168h")]
    names += [f"bubble_pos_{nm}" for nm in ("6h", "24h", "72h", "168h")]
    names += [f"bubble_dist_{side}_{nm}_bps" for nm in ("24h", "168h") for side in ("min", "max")]
    names += ["bubble_eq24_gap_bps", "bubble_eq72_gap_bps"]
    names += [f"bubble_chg_{nm}" for nm in ("10m", "30m", "60m", "120m", "240m")]
    names += ["bubble_accel_10_30", "bubble_accel_30_60"]
    names += [f"bubble_ema_gap_{nm}" for nm in ("15m", "60m", "240m", "720m")]
    names += ["bubble_rv_60m_bps", "bubble_rv_240m_bps", "rv_60m", "offer_vol_scale_bps"]
    for tag in ("ph_tom", "swim", "pn_tod", "ph_tod"):
        names += [f"spread_{tag}_level_bps", f"spread_{tag}_d30_bps",
                  f"spread_{tag}_d60_bps", f"age_{tag}_sec", f"stale_{tag}_flag"]
    names += ["stale_today_flag", "n_stale_boards"]
    names += [f"{tag}_ret_{nm}_bps" for tag in ("xau", "herat")
              for nm in ("10m", "30m", "60m", "240m")]
    names += ["usdt_herat_spread_bps", "usdt_herat_spread_chg_30m_bps",
              "usdt_herat_spread_chg_60m_bps"]
    names += [f"absorption_resid_{nm}_bps" for nm in ("10m", "30m", "60m")]
    names += ["xau_is_weekend_closed", "hour_sin", "hour_cos",
              "herat_lag_sec", "xau_lag_sec", "usdt_lag_sec"]
    return names


ABSHODEH_TECH_FEATURE_NAMES: list[str] = _tech_feature_names()


def _abshodeh_grid_arrays(bars_coll: Mapping[str, Mapping[str, np.ndarray]] | None,
                          max_origin: int,
                          min_origin: int | None = None) -> dict[str, Any]:
    coll = bars_coll or {}
    present = [c for c in SERIES_CODES if coll.get(c) and len(coll[c].get("bar_epoch", [])) > 0]
    if max_origin <= 0 or not present:
        return {"grid_end": np.zeros(0, dtype=np.int64), "cols": {}, "seq_chan": np.zeros((0, SEQ_CHANNELS)),
                "pn_close": np.zeros(0, dtype=np.float64)}
    first_ep = min(int(coll[c]["bar_epoch"][0]) for c in present)
    anchor_start = int(min_origin) if (min_origin is not None and int(min_origin) > 0) else int(max_origin)
    start = max(first_ep, anchor_start - 8 * 86400)
    first_end = ((start // SEQ_BUCKET_SEC) + 1) * SEQ_BUCKET_SEC
    if first_end <= int(max_origin):
        grid_end = np.arange(first_end, int(max_origin) + 1, SEQ_BUCKET_SEC, dtype=np.int64)
    else:
        grid_end = np.asarray([int(max_origin)], dtype=np.int64)
    G = len(grid_end)
    closes = {c: _grid_close(coll.get(c), grid_end) for c in SERIES_CODES}
    ages = {c: _grid_age(coll.get(c), grid_end) for c in SERIES_CODES}
    pn = closes[PN_TOM]
    herat = closes[HERAT]
    xau = closes[XAU]
    usdt = closes[USDT]
    par = np.where(
        np.isfinite(herat) & np.isfinite(xau) & (herat > 0) & (xau > 0),
        herat * xau * contracts.PARITY_FACTOR, np.nan,
    )
    denom = np.where(np.isfinite(par) & (par > 0), par, np.nan)
    b_raw = np.where(
        np.isfinite(pn) & (pn > 0) & np.isfinite(denom),
        10000.0 * np.log(pn / denom), np.nan,
    )
    b = _ffill_finite(b_raw, 0.0)
    # Mask equilibrium and volatility statistics to fresh active bars separated by W_SAT vs W_OPEN.
    wk_closed = np.asarray([is_xau_weekend_closed(int(e)) for e in grid_end], dtype=bool)
    fresh_active = (
        np.isfinite(b_raw)
        & (ages[PN_TOM] <= STALE_SEC)
        & (ages[HERAT] <= 1800.0)
        & ((ages[XAU] <= 1800.0) | wk_closed)
    )
    b_eq = np.where(fresh_active, b_raw, np.nan)
    cols: dict[str, np.ndarray] = {"bubble_level_bps": b}
    win_k = {"2h": 24, "6h": 72, "24h": 288, "72h": 864, "168h": 2016}
    stats: dict[str, tuple[np.ndarray, np.ndarray, np.ndarray]] = {}
    for nm, k in win_k.items():
        mu_raw = np.zeros(G, dtype=np.float64)
        sd_raw = np.zeros(G, dtype=np.float64)
        if G > 0:
            # Separate rolling stats for XAU-open vs SAT/SUN XAU-closed regimes (cn >= 12 + carry forward).
            for reg_flag in (False, True):
                rm = fresh_active & (wk_closed == reg_flag)
                bf = np.where(rm, b_raw, 0.0)
                cnt_c = np.concatenate([[0], np.cumsum(rm.astype(np.int64))])
                sum_c = np.concatenate([[0.0], np.cumsum(bf)])
                sum2_c = np.concatenate([[0.0], np.cumsum(bf * bf)])
                idx_g = np.arange(G)
                lo_g = np.maximum(0, idx_g - k + 1)
                cn = cnt_c[idx_g + 1] - cnt_c[lo_g]
                sm = sum_c[idx_g + 1] - sum_c[lo_g]
                sm2 = sum2_c[idx_g + 1] - sum2_c[lo_g]
                m_val = np.where(cn > 0, sm / np.maximum(cn, 1), 0.0)
                v_val = np.where(cn > 1, np.maximum(sm2 / np.maximum(cn, 1) - m_val * m_val, 0.0), 0.0)
                sel_r = wk_closed == reg_flag
                has_r = sel_r & (cn >= 12)
                m_reg = _ffill_finite(np.where(has_r, m_val, np.nan), float("nan"))
                sd_reg = _ffill_finite(np.where(has_r, np.sqrt(v_val), np.nan), float("nan"))
                ok_reg = sel_r & np.isfinite(m_reg) & np.isfinite(sd_reg)
                mu_raw = np.where(ok_reg, m_reg, mu_raw)
                sd_raw = np.where(ok_reg, sd_reg, sd_raw)
            fb_mu = rolling_mean(b, k)
            fb_sd = rolling_std(b, k)
            mu = np.where(sd_raw > 1e-6, mu_raw, fb_mu)
            sd = np.where(sd_raw > 1e-6, sd_raw, fb_sd)
        else:
            mu = np.zeros(0, dtype=np.float64)
            sd = np.zeros(0, dtype=np.float64)
        z = np.clip(np.where(sd > 1e-6, (b - mu) / np.maximum(sd, 1e-9), 0.0), -6.0, 6.0)
        stats[nm] = (mu, sd, z)
        cols[f"bubble_z_{nm}"] = z
    for nm in ("6h", "24h", "72h", "168h"):
        k = win_k[nm]
        mn = rolling_min(b, k)
        mx = rolling_max(b, k)
        cols[f"bubble_pos_{nm}"] = np.clip((b - mn) / np.maximum(mx - mn, 1e-9), 0.0, 1.0)
    for nm in ("24h", "168h"):
        k = win_k[nm]
        mn = rolling_min(b, k)
        mx = rolling_max(b, k)
        cols[f"bubble_dist_min_{nm}_bps"] = np.clip(b - mn, -500.0, 500.0)
        cols[f"bubble_dist_max_{nm}_bps"] = np.clip(mx - b, -500.0, 500.0)
    cols["bubble_eq24_gap_bps"] = np.clip(stats["24h"][0] - b, -500.0, 500.0)
    cols["bubble_eq72_gap_bps"] = np.clip(stats["72h"][0] - b, -500.0, 500.0)
    for lag, nm in ((2, "10m"), (6, "30m"), (12, "60m"), (24, "120m"), (48, "240m")):
        cols[f"bubble_chg_{nm}"] = _bucket_lag(b, lag)
    cols["bubble_accel_10_30"] = 3.0 * cols["bubble_chg_10m"] - cols["bubble_chg_30m"]
    cols["bubble_accel_30_60"] = 2.0 * cols["bubble_chg_30m"] - cols["bubble_chg_60m"]
    for span, nm in ((3, "15m"), (12, "60m"), (48, "240m"), (144, "720m")):
        cols[f"bubble_ema_gap_{nm}"] = np.clip(b - ema_series(b, span), -500.0, 500.0)
    # Only measure bubble step volatility across consecutive fresh active bars (no stale flatline zeros).
    db_raw = np.zeros(G, dtype=np.float64)
    if G > 1:
        pair_ok = fresh_active[1:] & fresh_active[:-1]
        db_raw[1:] = np.where(pair_ok, np.diff(b), np.nan)
    def _active_rv(vals: np.ndarray, k: int, floor_v: float) -> np.ndarray:
        if len(vals) == 0:
            return np.zeros(0, dtype=np.float64)
        fin = np.isfinite(vals)
        vf = np.where(fin, vals, 0.0)
        cn_c = np.concatenate([[0], np.cumsum(fin.astype(np.int64))])
        sm_c = np.concatenate([[0.0], np.cumsum(vf)])
        sm2_c = np.concatenate([[0.0], np.cumsum(vf * vf)])
        idx_r = np.arange(len(vals))
        lo_r = np.maximum(0, idx_r - k + 1)
        cn = cn_c[idx_r + 1] - cn_c[lo_r]
        mu_r = np.where(cn > 0, (sm_c[idx_r + 1] - sm_c[lo_r]) / np.maximum(cn, 1), 0.0)
        var_r = np.where(cn > 1, np.maximum((sm2_c[idx_r + 1] - sm2_c[lo_r]) / np.maximum(cn, 1) - mu_r * mu_r, 0.0), 0.0)
        sd_act = np.sqrt(var_r)
        fb = rolling_std(np.where(fin, vals, 0.0), k)
        return np.maximum(np.where(cn >= 3, sd_act, fb), floor_v)
    brv60 = _active_rv(db_raw, 12, 2.0 / math.sqrt(12.0)) * math.sqrt(12.0)
    brv240 = _active_rv(db_raw, 48, 3.0 / math.sqrt(12.0)) * math.sqrt(12.0)
    cols["bubble_rv_60m_bps"] = np.clip(brv60, 0.0, 500.0)
    cols["bubble_rv_240m_bps"] = np.clip(brv240, 0.0, 500.0)
    return {"grid_end": grid_end, "cols": cols, "closes": closes, "ages": ages,
            "pn": pn, "herat": herat, "xau": xau, "usdt": usdt, "par": par,
            "b": b, "brv60": brv60, "G": G}


def _abshodeh_tech_features_for_origins(
    bars_coll: Mapping[str, Mapping[str, np.ndarray]] | None,
    origins: Sequence[int], spot: Sequence[float] | None = None,
) -> dict[str, Any]:
    origins_arr = np.asarray(origins, dtype=np.int64)
    N = len(origins_arr)
    max_o = int(origins_arr.max()) if N else 0
    min_o = int(origins_arr.min()) if N > 1 else None
    g = _abshodeh_grid_arrays(bars_coll, max_o, min_origin=min_o)
    grid_end = np.asarray(g.get("grid_end", []), dtype=np.int64)
    G = len(grid_end)
    names = list(ABSHODEH_TECH_FEATURE_NAMES)
    if G == 0:
        sp = np.asarray(spot, dtype=np.float64).reshape(-1) if spot is not None else np.zeros(N)
        return {
            "X": np.zeros((N, len(names)), dtype=np.float64),
            "X_seq": np.zeros((N, SEQ_LEN, SEQ_CHANNELS), dtype=np.float32),
            "feature_names": names, "vol_scale_bps": np.full(N, 34.8, dtype=np.float64),
            "bubble_level_bps": np.zeros(N, dtype=np.float64),
            "spots": np.where(np.isfinite(sp), sp, 0.0),
        }
    coll = bars_coll or {}
    cols: dict[str, np.ndarray] = dict(g["cols"])
    closes, ages = g["closes"], g["ages"]
    pn, herat, xau, usdt, par, b, brv60 = (
        g["pn"], g["herat"], g["xau"], g["usdt"], g["par"], g["b"], g["brv60"],
    )
    price_rv = np.full(G, 2.0, dtype=np.float64)
    rng5 = np.zeros(G, dtype=np.float64)
    pn_bars = coll.get(PN_TOM)
    if pn_bars and len(pn_bars.get("bar_epoch", [])) > 0:
        b5 = resample_bars(pn_bars, SEQ_BUCKET_SEC)
        end5 = np.asarray(b5.get("end_epoch", []), dtype=np.int64)
        c5 = np.asarray(b5.get("close", []), dtype=np.float64)
        h5 = np.asarray(b5.get("high", []), dtype=np.float64)
        l5 = np.asarray(b5.get("low", []), dtype=np.float64)
        idx5 = np.searchsorted(end5, grid_end, side="right") - 1
        oki = idx5 >= 0
        if len(c5) > 1:
            lr5 = np.zeros(len(c5), dtype=np.float64)
            okg = (
                (np.diff(end5) <= 900)
                & (c5[1:] > 0) & (c5[:-1] > 0)
                & np.isfinite(c5[1:]) & np.isfinite(c5[:-1])
            )
            vals = 10000.0 * np.log(np.maximum(c5[1:], 1e-9) / np.maximum(c5[:-1], 1e-9))
            lr5[1:] = np.where(okg & np.isfinite(vals), vals, 0.0)
            rv5 = rolling_std(lr5, 12) * math.sqrt(12.0)
            price_rv[oki] = rv5[idx5[oki]]
        if len(end5) > 0:
            rng5_raw = np.where(np.isfinite(c5) & (c5 > 0),
                                np.maximum(h5 - l5, 0.0) / np.maximum(c5, 1e-9) * 1e4, 0.0)
            fresh5 = oki & ((grid_end - end5[np.maximum(idx5, 0)]) <= 900)
            rng5 = np.where(fresh5, rng5_raw[np.maximum(idx5, 0)], 0.0)
    price_rv = np.maximum(price_rv, 1.0)
    cols["rv_60m"] = np.clip(price_rv, 0.0, 500.0)
    vol_scale = np.clip(np.sqrt(brv60 * brv60 + (0.5 * price_rv) ** 2), 2.0, 500.0)
    cols["offer_vol_scale_bps"] = vol_scale
    for tag, code in (("ph_tom", PH_TOM), ("swim", SWIM_TOM), ("pn_tod", PN_TOD), ("ph_tod", PH_TOD)):
        sp = np.clip(_log_bps_ratio(closes[code], pn), -2000.0, 2000.0)
        cols[f"spread_{tag}_level_bps"] = sp
        cols[f"spread_{tag}_d30_bps"] = _bucket_lag(sp, 6)
        cols[f"spread_{tag}_d60_bps"] = _bucket_lag(sp, 12)
        age = ages[code]
        cols[f"age_{tag}_sec"] = age
        cols[f"stale_{tag}_flag"] = (age > STALE_SEC).astype(np.float64)
    cols["stale_today_flag"] = np.maximum(cols["stale_pn_tod_flag"], cols["stale_ph_tod_flag"])
    cols["n_stale_boards"] = (cols["stale_ph_tom_flag"] + cols["stale_swim_flag"]
                              + cols["stale_pn_tod_flag"] + cols["stale_ph_tod_flag"])
    # __TECH_CONTINUE__
    for code, tag in ((XAU, "xau"), (HERAT, "herat")):
        for lag, nm in ((2, "10m"), (6, "30m"), (12, "60m"), (48, "240m")):
            cols[f"{tag}_ret_{nm}_bps"] = _bucket_ret_bps(closes[code], lag)
    usdt_spread = np.clip(_log_bps_ratio(usdt, herat), -1000.0, 1000.0)
    cols["usdt_herat_spread_bps"] = usdt_spread
    for lag, nm in ((6, "30m"), (12, "60m")):
        cols[f"usdt_herat_spread_chg_{nm}_bps"] = _bucket_lag(usdt_spread, lag)
    par_ff = _ffill_finite(par, 0.0)
    pn_ff = _ffill_finite(pn, 0.0)
    herat_ff = _ffill_finite(herat, 0.0)
    for lag, nm in ((2, "10m"), (6, "30m"), (12, "60m")):
        # Distinct FX-absorption residual (abshodeh return minus herat return, not duplicate of bubble_chg).
        cols[f"absorption_resid_{nm}_bps"] = np.clip(
            _bucket_ret_bps(pn_ff, lag) - _bucket_ret_bps(herat_ff, lag), -1500.0, 1500.0,
        )
    cols["xau_is_weekend_closed"] = np.asarray(
        [1.0 if is_xau_weekend_closed(int(e)) else 0.0 for e in grid_end], dtype=np.float64,
    )
    hour_f = ((grid_end + 12600) % 86400).astype(np.float64) / 3600.0
    ang = 2.0 * np.pi * hour_f / 24.0
    cols["hour_sin"] = np.sin(ang)
    cols["hour_cos"] = np.cos(ang)
    for nm, code in (("herat", HERAT), ("xau", XAU), ("usdt", USDT)):
        cols[f"{nm}_lag_sec"] = np.clip(ages[code], 0.0, 100000.0)
    chan = np.zeros((G, SEQ_CHANNELS), dtype=np.float64)
    chan[:, 1] = cols["spread_ph_tom_level_bps"]
    chan[:, 2] = cols["spread_swim_level_bps"]
    chan[:, 3] = cols["spread_pn_tod_level_bps"]
    chan[:, 4] = cols["spread_ph_tod_level_bps"]
    chan[:, 5] = b
    chan[:, 6] = rng5
    chan[:, 7] = _bucket_ret_bps(pn_ff, 1)
    chan[:, 8] = _bucket_ret_bps(closes[HERAT], 1)
    chan[:, 9] = _bucket_ret_bps(closes[XAU], 1)
    chan[:, 10] = usdt_spread
    chan[:, 11] = (ages[PN_TOD] > STALE_SEC).astype(np.float64)
    chan = np.clip(np.nan_to_num(chan, nan=0.0, posinf=0.0, neginf=0.0), -1000.0, 1000.0)
    Xg = np.column_stack([
        np.asarray(cols.get(nm, np.zeros(G)), dtype=np.float64) for nm in names
    ])
    Xg = np.clip(np.nan_to_num(Xg, nan=0.0, posinf=0.0, neginf=0.0), -1e7, 1e7)
    idx = np.searchsorted(grid_end, origins_arr, side="right") - 1
    X = np.zeros((N, len(names)), dtype=np.float64)
    ok = idx >= 0
    if np.any(ok):
        X[ok] = Xg[idx[ok]]
    vol_at = np.full(N, 34.8, dtype=np.float64)
    bub_at = np.zeros(N, dtype=np.float64)
    pn_at = np.zeros(N, dtype=np.float64)
    if np.any(ok):
        vol_at[ok] = vol_scale[idx[ok]]
        bub_at[ok] = b[idx[ok]]
        pn_at[ok] = np.where(np.isfinite(pn[idx[ok]]), pn[idx[ok]], 0.0)
    sp_in = np.asarray(spot, dtype=np.float64).reshape(-1) if spot is not None else np.asarray([], dtype=np.float64)
    spots = np.empty(N, dtype=np.float64)
    for i in range(N):
        v = float(sp_in[i]) if i < len(sp_in) else 0.0
        if not math.isfinite(v) or v <= 0:
            v = float(pn_at[i]) if pn_at[i] > 0 else 1.0
        spots[i] = v if math.isfinite(v) and v > 0 else 1.0
    X_seq = np.zeros((N, SEQ_LEN, SEQ_CHANNELS), dtype=np.float32)
    for i in range(N):
        k = int(idx[i])
        if k < 0:
            continue
        lo = max(0, k - SEQ_LEN + 1)
        cnt = k - lo + 1
        block = chan[lo:k + 1].copy()
        sp = float(spots[i]) if spots[i] > 1e-9 else 1.0
        block[:, 0] = np.clip((pn[lo:k + 1] - sp) / sp * 1e4, -1000.0, 1000.0) / 100.0
        block = np.where(np.isfinite(block), block, 0.0)
        X_seq[i, SEQ_LEN - cnt:, :] = block.astype(np.float32)
    return {
        "X": X, "X_seq": X_seq, "feature_names": names,
        "vol_scale_bps": np.clip(vol_at, 4.0, 500.0),
        "bubble_level_bps": bub_at, "spots": spots,
    }


# ---------------------------------------------------------------------------
# Pod 2: causal 59-pattern offer catalog + microstructure features
# ---------------------------------------------------------------------------
def _offer_feature_names() -> list[str]:
    names: list[str] = []
    for w in (30, 60, 120, 240):
        for nm in PATTERN_NAMES:
            names.append(f"pat{w}_{nm}")
    names += [f"pat_count_{w}m" for w in (30, 60, 120, 240)]
    names.append("pat_activity_ratio")
    for W in (60, 300, 900, 3600):
        names += [f"flow_imb_{W}s", f"offer_count_{W}s"]
    names += ["flow_volume_3600s", "offer_price_vol_3600s",
              "last_offer_age_sec", "offer_burst_60s_log"]
    for s in range(6):
        names += [f"sub{s}_flow_imb_15m", f"sub{s}_stale_flag"]
    for s in range(1, 6):
        names.append(f"sub{s}_mid_bps_vs_sub0")
    for tau in (60.0, 300.0, 900.0, 3600.0):
        for k in ("up", "down", "total"):
            names.append(f"hawkes_{k}_tau{int(tau)}")
    names += ["dat_flow_imb_15m", "dat_count_3600s_log", "dat_stale_flag", "dat_mid_bps_vs_sub0"]
    names += ["ctx_bubble_level_bps", "ctx_bubble_eq24_gap_bps", "ctx_bubble_z_24h", "ctx_xau_weekend_closed"]
    return names


ABSHODEH_OFFER_FEATURE_NAMES: list[str] = _offer_feature_names()
HAWKES_TAUS = np.asarray([60.0, 300.0, 900.0, 3600.0], dtype=np.float64)


@njit
def _hawkes_core(ep: np.ndarray, side: np.ndarray, T: float, taus: np.ndarray) -> np.ndarray:
    m = len(taus)
    out = np.zeros((m, 3), dtype=np.float64)
    n = len(ep)
    for i in range(n):
        dt = T - float(ep[i])
        if dt < 0.0 or dt > 14400.0:
            continue
        s = 1 if side[i] > 0 else (-1 if side[i] < 0 else 0)
        for j in range(m):
            w = math.exp(-dt / float(taus[j]))
            out[j, 2] += w
            if s > 0:
                out[j, 0] += w
            elif s < 0:
                out[j, 1] += w
    return out


def _abshodeh_offer_context(stream: Mapping[str, np.ndarray] | None) -> dict[str, Any] | None:
    if not stream or len(stream.get("epoch_s", [])) == 0:
        return None
    ep = np.asarray(stream["epoch_s"], dtype=np.int64)
    avail = np.asarray(stream.get("available_epoch_s", ep), dtype=np.int64)
    if len(avail) != len(ep):
        avail = ep.copy()
    seq = np.asarray(stream.get("seq", np.arange(len(ep))), dtype=np.int64)
    if len(seq) != len(ep):
        seq = np.arange(len(ep), dtype=np.int64)
    sub = np.asarray(stream.get("submarket_id", np.zeros(len(ep))), dtype=np.int64)
    if len(sub) != len(ep):
        sub = np.zeros(len(ep), dtype=np.int64)
    side = np.asarray(stream.get("side", np.ones(len(ep))), dtype=np.int8)
    if len(side) != len(ep):
        side = np.ones(len(ep), dtype=np.int8)
    px = np.asarray(stream.get("price_toman", stream.get("price", np.zeros(len(ep)))), dtype=np.float64)
    if len(px) != len(ep):
        px = np.zeros(len(ep), dtype=np.float64)
    qty = np.asarray(stream.get("qty", np.ones(len(ep))), dtype=np.float64)
    if len(qty) != len(ep):
        qty = np.ones(len(ep), dtype=np.float64)
    try:
        ev = scan_offer_stream_events(ep, seq, sub, side, px, available_epoch_s=avail)
        events = np.asarray(ev, dtype=np.int64) if ev is not None and len(ev) > 0 else np.zeros((0, 3), dtype=np.int64)
    except Exception:
        events = np.zeros((0, 3), dtype=np.int64)
    if len(events):
        ev_ep = events[:, 1].astype(np.int64)
        ev_idx = np.clip(events[:, 0].astype(np.int64), 0, len(ep) - 1)
        ev_pat = np.clip(events[:, 2].astype(np.int64), 0, PATTERN_COUNT - 1)
        order = np.argsort(ev_ep, kind="stable")
        ev_ep_s = ev_ep[order]
        ev_pat_s = ev_pat[order]
        ev_avail_s = np.maximum(ev_ep_s, avail[ev_idx[order]])
    else:
        ev_ep_s = np.zeros(0, dtype=np.int64)
        ev_pat_s = np.zeros(0, dtype=np.int64)
        ev_avail_s = np.zeros(0, dtype=np.int64)
    per_sub: dict[int, tuple[np.ndarray, np.ndarray, np.ndarray]] = {}
    per_sub_buy: dict[int, tuple[np.ndarray, np.ndarray, np.ndarray]] = {}
    per_sub_sell: dict[int, tuple[np.ndarray, np.ndarray, np.ndarray]] = {}
    for s in range(6):
        m = sub == s
        if np.any(m):
            o = np.argsort(ep[m], kind="stable")
            per_sub[s] = (ep[m][o], px[m][o], avail[m][o])
        else:
            per_sub[s] = (np.zeros(0, dtype=np.int64), np.zeros(0, dtype=np.float64),
                          np.zeros(0, dtype=np.int64))
        mb = m & (side == 1)
        if np.any(mb):
            ob = np.argsort(ep[mb], kind="stable")
            per_sub_buy[s] = (ep[mb][ob], px[mb][ob], avail[mb][ob])
        else:
            per_sub_buy[s] = (np.zeros(0, dtype=np.int64), np.zeros(0, dtype=np.float64),
                              np.zeros(0, dtype=np.int64))
        ms = m & (side == -1)
        if np.any(ms):
            os_ = np.argsort(ep[ms], kind="stable")
            per_sub_sell[s] = (ep[ms][os_], px[ms][os_], avail[ms][os_])
        else:
            per_sub_sell[s] = (np.zeros(0, dtype=np.int64), np.zeros(0, dtype=np.float64),
                               np.zeros(0, dtype=np.int64))
    st_raw = stream.get("settlement_term")
    tf_raw = stream.get("trade_form")
    if st_raw is not None and tf_raw is not None and len(st_raw) == len(ep) and len(tf_raw) == len(ep):
        dat_mask = np.asarray(
            [str(t).upper() == "PHYSICAL" and str(s).upper() == "DAY_AFTER_TOMORROW"
             for t, s in zip(tf_raw, st_raw)],
            dtype=bool,
        )
    else:
        dat_mask = np.zeros(len(ep), dtype=bool)
    if np.any(dat_mask):
        o_dat = np.argsort(ep[dat_mask], kind="stable")
        dat_series = (ep[dat_mask][o_dat], px[dat_mask][o_dat], avail[dat_mask][o_dat], side[dat_mask][o_dat])
    else:
        dat_series = (
            np.zeros(0, dtype=np.int64), np.zeros(0, dtype=np.float64),
            np.zeros(0, dtype=np.int64), np.zeros(0, dtype=np.int8),
        )
    return {
        "ep": ep, "avail": avail, "sub": sub, "side": side, "px": px, "qty": qty,
        "ev_ep": ev_ep_s, "ev_pat": ev_pat_s, "ev_avail": ev_avail_s, "per_sub": per_sub,
        "per_sub_buy": per_sub_buy, "per_sub_sell": per_sub_sell,
        "dat": dat_series,
    }


def _abshodeh_offer_features_at(
    ctx: Mapping[str, Any] | None,
    T: int,
    *,
    bubble_ctx: Sequence[float] | None = None,
) -> tuple[np.ndarray, list[str], dict[str, Any]]:
    names = list(ABSHODEH_OFFER_FEATURE_NAMES)
    out: list[float] = []
    diag: dict[str, Any] = {
        "offer_events": 0, "last_offer_age_sec": 100000.0,
        "offer_price_vol_bps": 0.0, "offer_count_60s": 0.0, "stale_offers": True,
    }
    if ctx is None:
        return np.zeros(len(names), dtype=np.float64), names, diag
    T_int = int(T)
    ep = ctx["ep"]; avail = ctx["avail"]; side = ctx["side"]; sub = ctx["sub"]
    px = ctx["px"]; qty = ctx["qty"]
    ev_ep = ctx["ev_ep"]; ev_pat = ctx["ev_pat"]; ev_avail = ctx["ev_avail"]
    # ---- 59-pattern trailing counts (30m / 60m / 120m / 240m) --------------
    for W in (30, 60, 120, 240):
        lo = int(np.searchsorted(ev_ep, T_int - W * 60, side="left"))
        hi = int(np.searchsorted(ev_ep, T_int, side="right"))
        pat = ev_pat[lo:hi]
        if hi > lo and np.any(ev_avail[lo:hi] > T_int):
            pat = pat[ev_avail[lo:hi] <= T_int]
        counts = np.bincount(pat, minlength=PATTERN_COUNT).astype(np.float64) if len(pat) else np.zeros(PATTERN_COUNT)
        out.extend(np.log1p(counts).tolist())
    total_counts: dict[int, int] = {}
    for W in (30, 60, 120, 240):
        lo = int(np.searchsorted(ev_ep, T_int - W * 60, side="left"))
        hi = int(np.searchsorted(ev_ep, T_int, side="right"))
        if hi > lo and np.any(ev_avail[lo:hi] > T_int):
            n_ev = int(np.sum(ev_avail[lo:hi] <= T_int))
        else:
            n_ev = max(0, hi - lo)
        total_counts[W] = n_ev
        out.append(math.log1p(n_ev))
    out.append(math.log1p(total_counts[60]) - math.log1p(total_counts[30]))
    # ---- flow / count windows ---------------------------------------------
    hi_all = int(np.searchsorted(ep, T_int, side="right"))
    ep_hi = ep[:hi_all]; avail_hi = avail[:hi_all]; side_hi = side[:hi_all]
    sub_hi = sub[:hi_all]; px_hi = px[:hi_all]; qty_hi = qty[:hi_all]
    vis = avail_hi <= T_int
    windows: dict[int, tuple[int, int]] = {}
    for W in (60, 300, 900, 3600):
        lo = int(np.searchsorted(ep_hi, T_int - W, side="left"))
        windows[W] = (lo, hi_all)
        wm = vis[lo:hi_all]
        sd = side_hi[lo:hi_all][wm]
        tot = int(len(sd))
        buy = int(np.sum(sd == 1)); sell = int(np.sum(sd == -1))
        out.append(float((buy - sell) / max(1, buy + sell)) if (buy + sell) > 0 else 0.0)
        out.append(float(math.log1p(tot)))
    lo3600, hi3600 = windows[3600]
    wm3600 = vis[lo3600:hi3600]
    q3600 = qty_hi[lo3600:hi3600][wm3600]
    out.append(float(np.nansum(q3600)) if len(q3600) else 0.0)
    # Price volatility strictly on 1m-bucketed PN_TOM (submarket_id == 0) mids to avoid bid-ask bounce.
    ep3600_pn = ep_hi[lo3600:hi3600][wm3600]
    sub3600 = sub_hi[lo3600:hi3600][wm3600]
    px3600 = px_hi[lo3600:hi3600][wm3600]
    side3600 = side_hi[lo3600:hi3600][wm3600]
    m_pn = (sub3600 == 0) & np.isfinite(px3600) & (px3600 > 0)
    if int(np.sum(m_pn)) >= 3:
        ep_pn = ep3600_pn[m_pn]
        px_pn = px3600[m_pn]
        sd_pn = side3600[m_pn]
        bkt_pn = ep_pn // 60
        uniq_b = np.unique(bkt_pn)
        mids_1m: list[float] = []
        for bk in uniq_b:
            mb = bkt_pn == bk
            bp = px_pn[mb & (sd_pn == 1)]
            sp_ = px_pn[mb & (sd_pn == -1)]
            if len(bp) and len(sp_):
                mids_1m.append(0.5 * (float(bp[-1]) + float(sp_[-1])))
            elif len(bp):
                mids_1m.append(float(bp[-1]))
            elif len(sp_):
                mids_1m.append(float(sp_[-1]))
            else:
                mids_1m.append(float(px_pn[mb][-1]))
        if len(mids_1m) >= 3:
            rr = np.diff(np.log(np.asarray(mids_1m, dtype=np.float64))) * 1e4
            vol_px = float(np.std(rr)) if len(rr) else 0.0
        else:
            vol_px = 0.0
    else:
        vol_px = 0.0
    vol_px = float(clip(vol_px if math.isfinite(vol_px) else 0.0, 0.0, 500.0))
    out.append(vol_px)
    vis_pn_idx = np.where(vis & (sub_hi == 0))[0]
    if len(vis_pn_idx):
        last_i = int(vis_pn_idx[-1])
        age = float(clip(float(T_int - int(ep_hi[last_i])), 0.0, 100000.0))
    else:
        vis_s5_idx = np.where(vis & (sub_hi <= 5))[0]
        if len(vis_s5_idx):
            last_i = int(vis_s5_idx[-1])
            age = float(clip(float(T_int - int(ep_hi[last_i])), 0.0, 100000.0))
        else:
            age = 100000.0
    out.append(age)
    c60 = windows[60]
    n60 = int(len(side_hi[c60[0]:c60[1]][vis[c60[0]:c60[1]]]))
    out.append(float(math.log1p(n60)))
    diag.update({
        "offer_events": int(total_counts[240]), "last_offer_age_sec": age,
        "offer_price_vol_bps": vol_px, "offer_count_60s": float(n60),
        "stale_offers": bool(age >= 7200.0),
    })
    # ---- per-submarket flow / staleness / mids (zero future-peek cap) ------
    lo15, hi15 = windows[900]
    wm15 = vis[lo15:hi15]
    sub15 = sub_hi[lo15:hi15][wm15]
    side15 = side_hi[lo15:hi15][wm15]
    mids: dict[int, float] = {}
    stales: dict[int, float] = {}
    per_sub_buy = ctx.get("per_sub_buy") or {}
    per_sub_sell = ctx.get("per_sub_sell") or {}

    def _latest_fresh_px(tup: tuple[np.ndarray, np.ndarray, np.ndarray] | None) -> tuple[float, int]:
        if not tup or len(tup[0]) == 0:
            return 0.0, -1
        ep_t, px_t, av_t = tup
        j = int(np.searchsorted(ep_t, T_int, side="right")) - 1
        while j >= 0 and av_t[j] > T_int:
            j -= 1
        if j >= 0 and math.isfinite(px_t[j]) and px_t[j] > 0:
            return float(px_t[j]), int(ep_t[j])
        return 0.0, -1

    for s in range(6):
        m_s = sub15 == s
        sd_s = side15[m_s]
        buy = int(np.sum(sd_s == 1)); sell = int(np.sum(sd_s == -1))
        out.append(float((buy - sell) / max(1, buy + sell)) if (buy + sell) > 0 else 0.0)
        b_px, b_ep = _latest_fresh_px(per_sub_buy.get(s))
        s_px, s_ep = _latest_fresh_px(per_sub_sell.get(s))
        b_ok = b_ep >= 0 and (T_int - b_ep) <= STALE_SEC
        s_ok = s_ep >= 0 and (T_int - s_ep) <= STALE_SEC
        if b_ok and s_ok:
            px_latest = 0.5 * (b_px + s_px)
            stale = 0.0
        elif b_ok:
            px_latest = b_px
            stale = 0.0
        elif s_ok:
            px_latest = s_px
            stale = 0.0
        else:
            px_latest, any_ep = _latest_fresh_px(ctx["per_sub"][s])
            stale = 0.0 if (any_ep >= 0 and (T_int - any_ep) <= STALE_SEC) else 1.0
        mids[s] = px_latest
        stales[s] = stale
        out.append(stale)
    px0 = mids.get(0, 0.0)
    stale0 = stales.get(0, 1.0) > 0.5
    for s in range(1, 6):
        pxs = mids.get(s, 0.0)
        if stale0 or stales.get(s, 1.0) > 0.5 or not (pxs > 0 and px0 > 0):
            out.append(0.0)
        else:
            out.append(float(clip(10000.0 * math.log(pxs / px0), -500.0, 500.0)))
    # ---- Numba-guarded Hawkes intensities (last 4h) ------------------------
    lo_hk = int(np.searchsorted(ep_hi, T_int - 14400, side="left"))
    hk_mask = vis[lo_hk:hi_all]
    hk_ep = ep_hi[lo_hk:hi_all][hk_mask].astype(np.float64)
    hk_side = side_hi[lo_hk:hi_all][hk_mask]
    try:
        mat = _hawkes_core(hk_ep, hk_side, float(T_int), HAWKES_TAUS)
    except Exception:
        mat = np.zeros((len(HAWKES_TAUS), 3), dtype=np.float64)
    for j in range(len(HAWKES_TAUS)):
        up, dn, tot_h = float(mat[j, 0]), float(mat[j, 1]), float(mat[j, 2])
        up = up if math.isfinite(up) else 0.0
        dn = dn if math.isfinite(dn) else 0.0
        tot_h = tot_h if math.isfinite(tot_h) else 0.0
        out.extend([math.log1p(max(0.0, up)), math.log1p(max(0.0, dn)), math.log1p(max(0.0, tot_h))])
    # ---- DAY_AFTER_TOMORROW (پس‌فردایی) physical flow/stale/spread ---------
    dat_ep, dat_px, dat_av, dat_sd = ctx.get("dat") or (
        np.zeros(0, dtype=np.int64), np.zeros(0, dtype=np.float64),
        np.zeros(0, dtype=np.int64), np.zeros(0, dtype=np.int8),
    )
    dat_imb = 0.0
    dat_cnt_log = 0.0
    dat_stale = 1.0
    dat_bps = 0.0
    if len(dat_ep):
        dhi = int(np.searchsorted(dat_ep, T_int, side="right"))
        dlo15 = int(np.searchsorted(dat_ep, T_int - 900, side="left"))
        dlo60 = int(np.searchsorted(dat_ep, T_int - 3600, side="left"))
        if dhi > dlo15:
            dv15 = dat_av[dlo15:dhi] <= T_int
            ds15 = dat_sd[dlo15:dhi][dv15]
            db15 = int(np.sum(ds15 == 1)); dsl15 = int(np.sum(ds15 == -1))
            if db15 + dsl15 > 0:
                dat_imb = float((db15 - dsl15) / (db15 + dsl15))
        if dhi > dlo60:
            dat_cnt_log = float(math.log1p(int(np.sum(dat_av[dlo60:dhi] <= T_int))))
        dj = dhi - 1
        while dj >= 0 and dat_av[dj] > T_int:
            dj -= 1
        if dj >= 0:
            dpx = float(dat_px[dj]) if math.isfinite(dat_px[dj]) and dat_px[dj] > 0 else 0.0
            dat_stale = 1.0 if (T_int - int(dat_ep[dj])) > STALE_SEC else 0.0
            if not stale0 and dat_stale < 0.5 and dpx > 0 and px0 > 0:
                dat_bps = float(clip(10000.0 * math.log(dpx / px0), -500.0, 500.0))
    out.extend([dat_imb, dat_cnt_log, dat_stale, dat_bps])
    # ---- 4 bubble/parity context features (V3.4 -> 290 dims total) ---------
    if bubble_ctx is not None and len(bubble_ctx) >= 4:
        out.extend([float(safe_float(bubble_ctx[i], 0.0)) for i in range(4)])
    else:
        out.extend([0.0, 0.0, 0.0, 0.0])
    arr = np.asarray(out, dtype=np.float64)
    if len(arr) < len(names):
        arr = np.r_[arr, np.zeros(len(names) - len(arr), dtype=np.float64)]
    elif len(arr) > len(names):
        arr = arr[:len(names)]
    arr = np.clip(np.nan_to_num(arr, nan=0.0, posinf=0.0, neginf=0.0), -1e7, 1e7)
    return arr, names, diag


# ---------------------------------------------------------------------------
# Pod 3: Iran/gold news hygiene gate + macro calendar causal state
# ---------------------------------------------------------------------------
_ABS_RELEVANT = (
    "gold", "xau", "xauusd", "coin", "bullion", "silver", "dollar", "dxy", "fed",
    "fomc", "inflation", "rate", "yield", "sanction", "war", "attack", "tariff",
    "iran", "hormuz", "auction", "presale", "fx", "cbi", "budget", "طلا", "طلای", "سکه",
    "شمش", "آبشده", "آب‌شده", "ارز", "دلار", "دلارهای", "تورم", "تحریم", "جنگ", "حمله", "حملات",
    "عرضه", "تزریق", "حراج", "پیش فروش", "پیش‌فروش", "بانک مرکزی", "بازار",
    "نرخ", "بورس", "مبادله", "واردات", "کاغذی", "نقدی", "فردایی",
)
_ABS_YELLOW = ("celebrity", "movie", "football", "sport", "weather", "film", "video",
               "بازیگر", "فیلم", "فوتبال", "ورزش", "هواشناسی")
_ABS_RECAP = ("قیمت امروز", "قیمت لحظه", "نرخ امروز", "بازار امروز", "قیمت روز")
_ABS_L4_WORDS = ("war", "attack", "attacks", "invasion", "sanction", "sanctions", "terror", "strike", "crisis",
                 "hormuz", "ofac", "market halt", "trading halt", "جنگ", "حمله", "حملات",
                 "تحریم", "تنگه هرمز", "توقف بازار", "تعطیلی بازار", "بسته شدن بازار",
                 "توقف معاملات", "اسنپ بک", "مکانیسم ماشه")
_ABS_L3_WORDS = ("auction", "presale", "pre-sale", "gold import", "bullion import",
                 "import cap", "import ban", "gold tax", "coin industry", "gold industry",
                 "fx injection", "fx supply", "tavafogi", "nima rate", "budget",
                 "central bank", "gold reserves", "gold buying", "شمش", "حراج",
                 "پیش فروش", "پیش‌فروش", "سکه", "مرکز مبادله", "مبادله ارز",
                 "تزریق ارز", "تزریق دلار", "عرضه ارز", "عرضه دلار", "نرخ توافقی",
                 "نرخ نیما", "بازار ارز", "مداخله ارزی", "بازار ساز", "بازارساز",
                 "سقف واردات", "واردات طلا", "واردات سکه", "مالیات", "صنف طلا",
                 "اتحادیه طلا", "بانک مرکزی", "بودجه", "ذخایر طلا", "خرید طلا",
                 "خرید شمش", "عرضه سکه", "فروش سکه", "افزایش عرضه")
_ABS_L2_WORDS = ("gold", "xauusd", "xau", "bullion", "silver", "comex", "gold etf",
                 "ounce", "fed", "fomc", "powell", "rate cut", "rate hike",
                 "inflation", "cpi", "ppi", "pce", "nonfarm", "payrolls",
                 "treasury", "dxy", "dollar index", "طلا", "طلای", "انس طلا", "دلار آمریکا",
                 "شاخص دلار")
_ABS_L1_WORDS = ("تحلیل", "پیش بینی", "پیش‌بینی", "گفت وگو", "مذاکره", "اظهار",
                 "بیانیه", "سخنگو", "موضع", "دیدار", "نشست", "کنفرانس", "مصاحبه",
                 "توصیه", "تهدید", "هشدار", "outlook", "forecast", "analysis",
                 "commentary", "interview", "rhetoric", "diplomatic", "talks",
                 "statement", "spokesman", "warning", "threat")
_ABS_BULL_WORDS = ("کاهش عرضه", "توقف عرضه", "توقف واردات", "ممنوعیت", "سقف واردات", "محدودیت واردات", "افزایش مالیات",
                   "تحریم", "جنگ", "حمله", "حملات", "تنگه هرمز", "توقف بازار", "کاهش ذخایر",
                   "sanction", "sanctions", "war", "attack", "attacks", "restriction", "import cap", "import ban",
                   "tax hike", "lower supply", "squeeze", "safe haven", "gold up",
                   "gold rally", "گران", "افزایش قیمت", "رشد قیمت", "بحران")
_ABS_BEAR_WORDS = ("عرضه", "تزریق", "حراج", "پیش فروش", "پیش‌فروش", "کاهش نرخ",
                   "واردات", "افزایش عرضه", "مداخله", "بازارساز", "بازار ساز",
                   "fx supply", "fx injection", "auction", "presale", "pre-sale",
                   "supply increase", "gold falls", "gold drops", "gold down",
                   "ارزان", "کاهش قیمت", "افت قیمت", "ریزش")
_ABS_DENIAL = ("تکذیب", "تکذیبیه", "رد شد", "ردیه", "انکار", "جعل", "غیرواقعی",
               "denies", "denied", "false", "rumor", "retraction")


def _abs_compile_regex(words: Sequence[str]) -> re.Pattern[str]:
    parts = []
    for w in sorted(set(str(x).strip().lower() for x in words if str(x).strip()), key=len, reverse=True):
        esc = re.escape(w)
        if w.isascii() and w[0].isalnum():
            esc = r"\b" + esc
        elif not w.isascii() and w[0].isalnum():
            esc = r"(?<![\u0600-\u06FF\w])" + esc
        if w.isascii() and w[-1].isalnum():
            esc = esc + r"\b"
        elif not w.isascii() and w[-1].isalnum():
            esc = esc + r"(?![\u0600-\u06FF\w])"
        parts.append(esc)
    return re.compile("|".join(parts), re.IGNORECASE) if parts else re.compile(r"(?!)")


_RE_ABS_RELEVANT = _abs_compile_regex(_ABS_RELEVANT)
_RE_ABS_YELLOW = _abs_compile_regex(_ABS_YELLOW)
_RE_ABS_L4 = _abs_compile_regex(_ABS_L4_WORDS)
_RE_ABS_L3 = _abs_compile_regex(_ABS_L3_WORDS)
_RE_ABS_L2 = _abs_compile_regex(_ABS_L2_WORDS)
_RE_ABS_BULL = _abs_compile_regex(_ABS_BULL_WORDS)
_RE_ABS_BEAR = _abs_compile_regex(_ABS_BEAR_WORDS)
_RE_ABS_DENIAL = _abs_compile_regex(_ABS_DENIAL)
_RE_ABS_BULL_PHRASE_FIRST = _abs_compile_regex((
    "کاهش عرضه", "محدودیت واردات", "سقف واردات", "ممنوعیت واردات", "توقف واردات", "توقف عرضه",
    "lower supply", "import cap", "import ban",
))


def _gate_abshodeh_news_item(rec: Mapping[str, Any]) -> dict[str, Any]:
    title = " ".join(str(rec.get("title") or "").split())
    body = " ".join(str(rec.get("body") or "").split())[:1200]
    text = f"{title} {body}".strip()
    low = text.lower()
    pub = safe_int(rec.get("published_epoch", rec.get("pub_epoch", 0)))
    effective = pub + NEWS_LATENCY_SEC
    if rec.get("available_epoch") is not None:
        effective = max(effective, safe_int(rec.get("available_epoch")))
    explicit_kept = rec.get("is_kept")
    explicit_tier = str(rec.get("severity_tier") or rec.get("tier") or "")
    has_rel = bool(_RE_ABS_RELEVANT.search(low))
    yellow = bool(_RE_ABS_YELLOW.search(low)) and not bool(_RE_ABS_L4.search(low)) and not bool(_RE_ABS_L3.search(low))
    recap = any(k in text for k in _ABS_RECAP) and len(text) < 220
    denial = bool(_RE_ABS_DENIAL.search(low))
    ai_ep_in = safe_int(rec.get("ai_analyzed_epoch"), 0)
    ai_rel_in = str(rec.get("ai_relevance") or "").upper()
    ai_cat_in = str(rec.get("ai_category") or "").upper()
    ai_only_candidate = False
    if explicit_kept is not None:
        kept = bool(safe_int(explicit_kept, 0) == 1)
        drop_reason = None if kept else "EXPLICIT_DROP"
        tier = explicit_tier if explicit_tier in NEWS_TIERS else (TIER_L2 if kept else "L0_DROP")
    else:
        kept = bool(text) and has_rel and not yellow and not recap
        drop_reason = None
        if not text:
            drop_reason = "DROP_EMPTY"
        elif yellow:
            drop_reason = "DROP_YELLOW"
        elif not has_rel:
            drop_reason = "DROP_IRRELEVANT"
        elif recap:
            drop_reason = "DROP_RECAP"
        if not kept:
            if (
                bool(text) and not yellow and not recap
                and ai_ep_in > 0 and ai_rel_in in ("HIGH", "MEDIUM")
                and ai_cat_in in ("IRAN_GOLD_BAZAAR", "IRAN_FX_POLICY", "GEOPOLITICS", "GOLD_FLOW", "FED_MACRO")
            ):
                kept = True
                ai_only_candidate = True
                drop_reason = None
                tier = TIER_L1
            else:
                tier = "L0_DROP"
        elif _RE_ABS_L4.search(low):
            tier = TIER_L4
        elif _RE_ABS_L3.search(low):
            tier = TIER_L3
        elif _RE_ABS_L2.search(low):
            tier = TIER_L2
        else:
            tier = TIER_L1
    if not kept:
        return {
            "kept": False, "drop_reason": drop_reason, "tier": "L0_DROP",
            "weight": 0.0, "ttl_sec": 0, "direction_sign": 0.0, "is_denial": False,
            "effective_pub_epoch": int(effective), "expiry_epoch": int(effective),
        }
    direction = rec.get("direction_sign")
    if direction is not None:
        dsign = float(np.clip(safe_float(direction, 0.0), -1.0, 1.0))
    elif str(rec.get("direction") or "").upper() in ("BULLISH", "UP", "BULL"):
        dsign = 1.0
    elif str(rec.get("direction") or "").upper() in ("BEARISH", "DOWN", "BEAR"):
        dsign = -1.0
    else:
        # Remove multi-word restrictive bull phrases before scanning bear tokens to prevent self-cancellation.
        low_for_bear = _RE_ABS_BULL_PHRASE_FIRST.sub(" ", low)
        bull = bool(_RE_ABS_BULL.search(low))
        bear = bool(_RE_ABS_BEAR.search(low_for_bear))
        if bull and not bear:
            dsign = 1.0
        elif bear and not bull:
            dsign = -1.0
        else:
            dsign = 0.0
    if denial:
        dsign = 0.0
    weight = float(rec.get("weight", NEWS_WEIGHT.get(tier, 0.0)))
    ttl = int(rec.get("ttl_sec", NEWS_TTL.get(tier, 0)))
    if ttl <= 0:
        ttl = NEWS_TTL.get(tier, 3600)
    return {
        "kept": True, "drop_reason": None, "tier": tier, "weight": weight,
        "ttl_sec": ttl, "direction_sign": float(dsign), "is_denial": bool(denial),
        "effective_pub_epoch": int(effective), "expiry_epoch": int(effective + ttl),
        "published_epoch": pub,
        "cluster_id": rec.get("cluster_id", rec.get("raw_id", 0)),
        "raw_id": rec.get("raw_id", 0),
        "title": title[:160],
        "source_id": str(rec.get("source_id") or ""),
        "domain": str(rec.get("domain") or "IRAN").upper(),
        "ai_only_candidate": bool(ai_only_candidate),
        "ai_analyzed_epoch": ai_ep_in,
        "ai_relevance": ai_rel_in,
        "ai_category": ai_cat_in,
        "ai_abshodeh_direction": str(rec.get("ai_abshodeh_direction") or "").upper(),
        "ai_iran_fx_direction": str(rec.get("ai_iran_fx_direction") or "").upper(),
        "ai_herat_effective_score": safe_float(rec.get("ai_herat_effective_score"), 0.0),
        "ai_impact_magnitude": safe_float(rec.get("ai_impact_magnitude"), 0.0),
        "ai_volatility_risk": safe_float(rec.get("ai_volatility_risk"), 0.0),
        "ai_confidence": safe_float(rec.get("ai_confidence"), 0.0),
        "ai_prob_up": safe_float(rec.get("ai_prob_up"), 0.0),
        "ai_prob_down": safe_float(rec.get("ai_prob_down"), 0.0),
        "ai_event_status": str(rec.get("ai_event_status") or "").upper(),
        "ai_headline_fa": str(rec.get("ai_headline_fa") or "")[:180],
        "ai_why_important_fa": str(rec.get("ai_why_important_fa") or "")[:180],
        "ai_analysis_fa": str(rec.get("ai_analysis_fa") or "")[:240],
        "_ai_history": rec.get("_ai_history"),
    }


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


def _prepare_abshodeh_news(news: Any, T_cut: int | None = None) -> list[dict[str, Any]]:
    items = normalize_news_items(news, max_analyzed_epoch=T_cut)
    if T_cut is not None:
        items = [
            _strip_future_ai_fields(r, T_cut)
            for r in items
            if int(r.get("effective_pub_epoch", r.get("available_epoch", 0))) <= int(T_cut)
        ]
    kept: list[dict[str, Any]] = []
    for rec in items:
        g = _gate_abshodeh_news_item(rec)
        if g.get("kept"):
            kept.append(g)
    kept.sort(key=lambda r: (int(r["effective_pub_epoch"]), safe_int(r.get("raw_id"))))
    return kept


MACRO_CAT_WEIGHT = {"RED_TIER1": 1.0, "ORANGE_TIER2": 0.6, "YELLOW_TIER3": 0.3}


def _abs_macro_importance_weight(ev: Mapping[str, Any]) -> float:
    imp = str(ev.get("importance") or "").upper()
    return float(MACRO_CAT_WEIGHT.get(imp, 0.5))


def _abs_macro_half_life(ev: Mapping[str, Any]) -> float:
    cat = str(ev.get("event_category") or "").upper()
    arch = str(ev.get("archetype") or "").upper()
    imp = str(ev.get("importance") or "").upper()
    if any(k in cat or k in arch for k in ("GOLD", "IRAN", "COIN", "AUCTION", "CURRENCY")):
        return 28800.0
    if imp == "RED_TIER1":
        return 21600.0
    return 10800.0


def _abs_macro_surprise_sign(ev: Mapping[str, Any]) -> float:
    cat = str(ev.get("event_category") or "").upper()
    arch = str(ev.get("archetype") or "").upper()
    title = str(ev.get("title_en") or "").upper()
    blob = f"{cat} {arch} {title}"
    is_bond_auction = any(k in blob for k in ("BOND", "TREASURY", "NOTE", "BILL"))
    # Domestic gold/coin auctions increase physical supply -> compress bubble (-1.0).
    if (not is_bond_auction) and any(k in blob for k in ("AUCTION", "COIN", "PRESALE", "PRE-SALE", "حراج", "سکه")):
        return -1.0
    if any(k in blob for k in ("GOLD", "IRAN", "CURRENCY")):
        return 1.0
    if any(k in blob for k in ("USD", "FED", "INFLATION", "EMPLOYMENT", "RETAIL", "CPI", "PCE", "PPI", "NFP", "PAYROLL", "ISM", "GDP", "SENTIMENT", "CONFIDENCE")):
        return 0.7
    return -0.5


def _abshodeh_macro_state_at(events: Sequence[Mapping[str, Any]], T: int) -> dict[str, Any]:
    T_int = int(T)
    pre_shield = 0
    pre_strength = 0.0
    active_after = 0
    z_sum = 0.0
    impulse = 0.0
    auction_active = 0
    for raw in events:
        ep = safe_int(raw.get("event_epoch", 0))
        if ep <= 0:
            continue
        imp_w = _abs_macro_importance_weight(raw)
        title = f"{raw.get('title_en', '')} {raw.get('title', '')} {raw.get('event_category', '')}".lower()
        is_bond = any(k in title for k in ("bond", "treasury", "note", "bill"))
        is_auction = (not is_bond) and any(k in title for k in ("auction", "حراج", "coin", "gold", "طلا", "سکه"))
        if ep - 2700 <= T_int < ep:
            pre_shield = 1
            pre_strength = max(pre_strength, imp_w)
            if is_auction:
                auction_active = 1
        ia_ep = raw.get("initial_actual_epoch")
        z = raw.get("initial_surprise_z")
        if ia_ep is None or z is None:
            continue
        ia_ep_i = safe_int(ia_ep, -1)
        if ep > T_int or ia_ep_i < 0 or ia_ep_i + 180 > T_int:
            continue
        age = float(T_int - (ia_ep_i + 180))
        hl = max(1.0, _abs_macro_half_life(raw))
        decay = 0.5 ** (age / hl)
        if decay >= 0.02:
            active_after += 1
            zf = clip(safe_float(z, 0.0), -4.0, 4.0)
            z_sum += zf * decay * imp_w
            impulse += _abs_macro_surprise_sign(raw) * zf * decay * imp_w * 6.0
            if is_auction:
                auction_active = 1
    return {
        "pre_event_shield": int(pre_shield),
        "pre_event_shield_strength": float(pre_strength),
        "macro_active_count": int(active_after),
        "macro_initial_surprise_z": float(clip(z_sum, -50.0, 50.0)),
        "macro_impulse_bps": float(clip(impulse, -80.0, 80.0)),
        "ir_auction_active": int(auction_active),
    }


def _abshodeh_news_state_at(
    kept: Sequence[Mapping[str, Any]], T: int,
    macro_events: Sequence[Mapping[str, Any]] = (),
    abshodeh_bars: Mapping[str, np.ndarray] | None = None,
    bars_coll: Mapping[str, Mapping[str, np.ndarray]] | None = None,
) -> dict[str, Any]:
    T_int = int(T)
    _tier_rank = {TIER_L4: 4, TIER_L3: 3, TIER_L2: 2, TIER_L1: 1}
    active_raw: list[tuple[dict[str, Any], dict[str, Any], float, str, float, bool, float, int]] = []
    for r in kept:
        eff_pub = int(r["effective_pub_epoch"])
        if eff_pub > T_int:
            continue
        ai_snap = resolve_causal_ai_fields(r, T_int)
        ai_ep = safe_int(ai_snap.get("ai_analyzed_epoch"), 0)
        if r.get("ai_only_candidate"):
            ai_rel_c = str(ai_snap.get("ai_relevance") or "").upper()
            ai_cat_c = str(ai_snap.get("ai_category") or "").upper()
            if not (0 < ai_ep <= T_int and ai_rel_c in ("HIGH", "MEDIUM")
                    and ai_cat_c in ("IRAN_GOLD_BAZAAR", "IRAN_FX_POLICY", "GEOPOLITICS", "GOLD_FLOW", "FED_MACRO")):
                continue
        tier = str(r["tier"])
        eff_weight = safe_float(r.get("weight"), 0.0)
        ttl_eff = int(r.get("ttl_sec", NEWS_TTL.get(tier, 3600)))
        sign = safe_float(r.get("direction_sign"), 0.0)
        mult = 0.0 if r.get("is_denial") else 1.0
        ai_used = False
        if 0 < ai_ep <= T_int:
            ai_rel = str(ai_snap.get("ai_relevance") or "").upper()
            ai_ev = str(ai_snap.get("ai_event_status") or "").upper()
            if ai_rel in ("IRRELEVANT", "NOISE", "DROP") or ai_ev in ("DENIED", "CANCELLED", "RETRACTED", "FALSE"):
                continue
            if ai_ev == "CONFIRMED":
                mult = max(mult, 1.0)
            ai_dir_raw = str(ai_snap.get("ai_abshodeh_direction") or "").upper()
            if not ai_dir_raw:
                ai_dir_raw = str(ai_snap.get("ai_iran_fx_direction") or "").upper()
            ai_conf = clip(safe_float(ai_snap.get("ai_confidence"), 0.6), 0.0, 1.0)
            ai_mag = clip(safe_float(ai_snap.get("ai_impact_magnitude"), 0.5), 0.0, 1.0)
            if ai_dir_raw in ("BULLISH", "UP", "BULL"):
                sign = max(0.4, ai_mag * max(0.5, ai_conf))
                ai_used = True
            elif ai_dir_raw in ("BEARISH", "DOWN", "BEAR"):
                sign = -max(0.4, ai_mag * max(0.5, ai_conf))
                ai_used = True
            elif ai_dir_raw in ("NEUTRAL", "FLAT", "RANGE", "UNCERTAIN"):
                p_up = safe_float(ai_snap.get("ai_prob_up"), 0.0)
                p_dn = safe_float(ai_snap.get("ai_prob_down"), 0.0)
                sign = float(clip((p_up - p_dn) * max(0.5, ai_conf), -1.0, 1.0))
                ai_used = True
            if ai_rel == "HIGH" and tier in (TIER_L1, TIER_L2):
                tier = TIER_L3
                eff_weight = max(eff_weight, NEWS_WEIGHT.get(TIER_L3, eff_weight))
                ttl_eff = max(ttl_eff, NEWS_TTL.get(TIER_L3, ttl_eff))
            elif ai_rel == "MEDIUM" and tier == TIER_L1:
                tier = TIER_L2
                eff_weight = max(eff_weight, NEWS_WEIGHT.get(TIER_L2, eff_weight))
                ttl_eff = max(ttl_eff, NEWS_TTL.get(TIER_L2, ttl_eff))
        expiry_eff = eff_pub + max(ttl_eff, 0)
        if T_int > expiry_eff:
            continue
        active_raw.append((dict(r), ai_snap, mult, tier, eff_weight, ai_used, sign, eff_pub))

    cluster_counts: dict[Any, int] = {}
    best_by_cluster: dict[Any, tuple[dict[str, Any], dict[str, Any], float, str, float, bool, float, int]] = {}
    best_key_by_cluster: dict[Any, tuple[int, int, int]] = {}
    for entry in active_raw:
        r, _ai_snap, mult, tier, _ew, _aiu, sign, eff_pub = entry
        if mult <= 0.0:
            continue
        cid = r.get("cluster_id")
        cluster_counts[cid] = cluster_counts.get(cid, 0) + 1
        ckey = (_tier_rank.get(tier, 0), 1 if abs(sign) > 1e-6 else 0, eff_pub)
        prev_k = best_key_by_cluster.get(cid)
        if prev_k is None or ckey >= prev_k:
            best_key_by_cluster[cid] = ckey
            best_by_cluster[cid] = entry
    active_pairs = list(best_by_cluster.values())
    tier_dir = {t: 0.0 for t in NEWS_TIERS}
    tier_abs = {t: 0.0 for t in NEWS_TIERS}
    corrob = float(sum(max(0, c - 1) for c in cluster_counts.values()))
    novelty = 0
    denial_count = sum(1 for r, *_rest in active_raw if r.get("is_denial"))
    ai_analyzed_news = 0
    max_ai_vol_risk = 0.0
    scored_active: list[tuple[float, dict[str, Any]]] = []
    for r, ai_snap, mult, tier, eff_weight, ai_used, sign, eff_pub in active_pairs:
        age = max(0.0, float(T_int - eff_pub))
        hl = max(1.0, NEWS_HALF_LIFE.get(str(tier), 3600.0))
        decay = math.exp(-math.log(2.0) * age / hl)
        corr = max(1, int(cluster_counts.get(r.get("cluster_id"), 1)))
        boost = min(1.6, 1.0 + 0.15 * math.log1p(max(0, corr - 1)))
        if age <= 1800:
            novelty = 1
        if ai_used:
            ai_analyzed_news += 1
        ai_ep = safe_int(ai_snap.get("ai_analyzed_epoch"), 0)
        if 0 < ai_ep <= T_int:
            max_ai_vol_risk = max(max_ai_vol_risk, clip(safe_float(ai_snap.get("ai_volatility_risk"), 0.0), 0.0, 1.0))
        base = eff_weight * decay * boost * mult
        tier_dir[tier] = tier_dir.get(tier, 0.0) + base * sign
        tier_abs[tier] = tier_abs.get(tier, 0.0) + base * abs(sign)
        score_mag = abs(base * sign) + 0.1 * base
        if mult > 0.0:
            scored_active.append((score_mag, {
                "tier": tier,
                "dir": round(float(sign), 3),
                "weight": round(float(base), 3),
                "ai": ai_used,
                "headline": (ai_snap.get("ai_headline_fa") or r.get("title") or "")[:140],
                "why_fa": (ai_snap.get("ai_why_important_fa") or "")[:140],
            }))
    scored_active.sort(key=lambda x: -x[0])
    top_active_news = [item for _, item in scored_active[:5]]
    n_active_kept = len(scored_active)
    tape = 0.0
    if n_active_kept > 0 and bars_coll is not None:
        b_now, ep_now = _abs_bubble_bps_fresh(bars_coll, T_int)
        b_prev, ep_prev = _abs_bubble_bps_fresh(bars_coll, T_int - 600)
        if math.isfinite(b_now) and math.isfinite(b_prev) and ep_now > ep_prev:
            tape = float(clip(b_now - b_prev, -100.0, 100.0))
    elif n_active_kept > 0 and abshodeh_bars is not None and len(abshodeh_bars.get("bar_epoch", [])) > 0:
        ep = np.asarray(abshodeh_bars["bar_epoch"], dtype=np.int64)
        cl = np.asarray(abshodeh_bars["close"], dtype=np.float64)
        i0 = int(np.searchsorted(ep, T_int - 60, side="right")) - 1
        i1 = int(np.searchsorted(ep, T_int - 660, side="right")) - 1
        if (
            i0 >= 0 and i1 >= 0
            and (T_int - (int(ep[i0]) + 60)) <= 600
            and (int(ep[i0]) - int(ep[i1])) <= 1200
            and cl[i0] > 0 and cl[i1] > 0
        ):
            tape = float(clip(10000.0 * math.log(cl[i0] / cl[i1]), -100.0, 100.0))
    macro = _abshodeh_macro_state_at(macro_events, T_int)
    has_any = (n_active_kept > 0) or (int(macro.get("macro_active_count", 0)) > 0)
    sigma_mult = float(clip(1.0 + 0.35 * safe_float(macro.get("pre_event_shield_strength"), 0.0) + 0.5 * max_ai_vol_risk, 1.0, 2.2))
    feats = [
        tier_dir[TIER_L1], tier_dir[TIER_L2], tier_dir[TIER_L3], tier_dir[TIER_L4],
        math.log1p(max(0.0, corrob)), float(novelty), math.log1p(n_active_kept),
        float(macro["macro_active_count"]), float(macro["macro_impulse_bps"]),
        float(macro["macro_initial_surprise_z"]), float(macro["pre_event_shield"]),
        float(macro["pre_event_shield_strength"]),
        clip(tape / 25.0, -5.0, 5.0) if has_any else 0.0,
    ]
    vec = np.asarray(feats, dtype=np.float64)
    vec = np.clip(np.where(np.isfinite(vec), vec, 0.0), -1e7, 1e7)
    return {
        "feature_vector": vec, "active_count": n_active_kept, "tier_dir": tier_dir,
        "tier_abs": tier_abs, "corroboration": corrob, "novelty": novelty,
        "tape_bps_signed": tape, "denial_count": denial_count, "macro": macro,
        "macro_active_count": macro["macro_active_count"],
        "macro_impulse_bps": macro["macro_impulse_bps"],
        "pre_event_shield": macro["pre_event_shield"],
        "sigma_mult": sigma_mult,
        "ai_analyzed_news": int(ai_analyzed_news),
        "top_active_news": top_active_news,
    }


# ---------------------------------------------------------------------------
# Pod 4: Tehran session / Jalali weekday / weekend-regime prior + interactions
# ---------------------------------------------------------------------------
def _abshodeh_session_for_minute(minute_of_day: int) -> str:
    m = int(minute_of_day) % 1440
    for sess in SESSIONS_4:
        lo, hi = SESSION_BOUNDS[sess]
        if lo <= m < hi:
            return sess
    return OFF


def _abshodeh_weekend_regime(T: int, jalali_weekday: int) -> str:
    if is_xau_weekend_closed(int(T)):
        return W_SAT
    if int(jalali_weekday) == 6:  # Friday in Jalali-weekday numbering (Sat=0..Fri=6)
        return W_FRI
    return W_OPEN


def _abshodeh_clock_features(T: int) -> dict[str, Any]:
    tp = tehran_parts(int(T))
    mod = int(tp["minute_of_day"])
    session = _abshodeh_session_for_minute(mod)
    jw = int(tp["jalali_weekday"])
    weekend = _abshodeh_weekend_regime(int(T), jw)
    hour_frac = (mod % 1440) / 60.0
    ang = 2.0 * math.pi * hour_frac / 24.0
    if session in SESSION_BOUNDS:
        lo, hi = SESSION_BOUNDS[session]
        prog = clip((mod - lo) / max(1.0, float(hi - lo)), 0.0, 1.0)
    else:
        prog = 0.0
    pang = 2.0 * math.pi * prog
    wd_ang = 2.0 * math.pi * jw / 7.0
    return {
        "session_phase": session, "weekend_regime": weekend,
        "jalali_weekday": jw, "tehran_hour": int(tp["hour"]),
        "tehran_minute": int(tp["minute"]), "tehran_date": tp["date"],
        "sin_hour": math.sin(ang), "cos_hour": math.cos(ang),
        "sin_session_progress": math.sin(pang), "cos_session_progress": math.cos(pang),
        "weekday_sin": math.sin(wd_ang), "weekday_cos": math.cos(wd_ang),
        "xau_is_weekend_closed": int(is_xau_weekend_closed(int(T))),
        "is_open_30m": bool(session != OFF),
    }


class _AbshodehPriorEngine:
    def __init__(self, vol_prior_weight: float = 40.0, prior_shrink_weight: float = 120.0) -> None:
        self.vol_w = float(vol_prior_weight)
        self.prior_w = float(prior_shrink_weight)
        self.vol_cells_session: dict[str, float] = {}
        self.vol_cells_sw: dict[str, float] = {}
        self.vol_cells_swd: dict[str, float] = {}
        self.prior_sess: dict[str, float] = {}
        self.prior_sess_wk: dict[str, float] = {}
        self.prior_global = 0.0
        self.baseline_sigma = MIN_SIGMA_BPS
        self.r_q10 = -30.0
        self.r_q90 = 30.0
        self.r_sigma = 15.0

    def fit(self, y: np.ndarray, sessions: Sequence[str], weekdays: Sequence[int],
            weekends: Sequence[str]) -> "_AbshodehPriorEngine":
        y = np.asarray(y, dtype=np.float64)
        ok = np.isfinite(y)
        y = y[ok]
        sess = [s for s, o in zip(sessions, ok) if o]
        wds = [int(w) for w, o in zip(weekdays, ok) if o]
        wks = [w for w, o in zip(weekends, ok) if o]
        if len(y) == 0:
            y = np.zeros(1); sess = [OFF]; wds = [0]; wks = [W_OPEN]
        self.prior_global = float(np.mean(y))
        self.baseline_sigma = max(MIN_SIGMA_BPS, float(np.std(y)))
        abs_y = np.abs(y - self.prior_global)
        prior = float(np.mean(abs_y))
        if not math.isfinite(prior) or prior <= 1e-9:
            prior = max(1.0, self.baseline_sigma)
        from collections import defaultdict
        by_s: dict[str, list[float]] = defaultdict(list)
        by_sw: dict[str, list[float]] = defaultdict(list)
        by_swd: dict[str, list[float]] = defaultdict(list)
        y_s: dict[str, list[float]] = defaultdict(list)
        y_sw: dict[str, list[float]] = defaultdict(list)
        y_swd: dict[str, list[float]] = defaultdict(list)
        for yi, a, s, w, wd in zip(y, abs_y, sess, wks, wds):
            by_s[s].append(float(a))
            by_sw[f"{s}|{w}"].append(float(a))
            by_swd[f"{s}|{w}|{wd}"].append(float(a))
            y_s[s].append(float(yi))
            y_sw[f"{s}|{w}"].append(float(yi))
            y_swd[f"{s}|{w}|{wd}"].append(float(yi))
        for s, vals in by_s.items():
            arr = np.asarray(vals)
            self.vol_cells_session[s] = float((arr.sum() + self.vol_w * prior) / (len(arr) + self.vol_w) / prior)
        for key, vals in by_sw.items():
            arr = np.asarray(vals)
            base = self.vol_cells_session.get(key.split("|")[0], 1.0) * prior
            self.vol_cells_sw[key] = float((arr.sum() + self.vol_w * base) / (len(arr) + self.vol_w) / prior)
        for key, vals in by_swd.items():
            arr = np.asarray(vals)
            parts = key.split("|")
            base = self.vol_cells_sw.get(f"{parts[0]}|{parts[1]}",
                                         self.vol_cells_session.get(parts[0], 1.0)) * prior
            self.vol_cells_swd[key] = float((arr.sum() + self.vol_w * base) / (len(arr) + self.vol_w) / prior)
        for s, vals in y_s.items():
            arr = np.asarray(vals)
            self.prior_sess[s] = float(arr.sum() / (len(arr) + self.prior_w))
        for key, vals in y_sw.items():
            arr = np.asarray(vals)
            base = self.prior_sess.get(key.split("|")[0], 0.0)
            self.prior_sess_wk[key] = float((arr.sum() + self.prior_w * base) / (len(arr) + self.prior_w))
        self.prior_sess_wk_wd: dict[str, float] = {}
        for key, vals in y_swd.items():
            arr = np.asarray(vals)
            parts = key.split("|")
            base = self.prior_sess_wk.get(f"{parts[0]}|{parts[1]}", self.prior_sess.get(parts[0], 0.0))
            self.prior_sess_wk_wd[key] = float((arr.sum() + self.prior_w * base) / (len(arr) + self.prior_w))
        pred_tr = np.asarray([
            self.prior_sess_wk_wd.get(f"{s}|{w}|{wd}", self.prior_sess_wk.get(f"{s}|{w}", self.prior_sess.get(s, 0.0)))
            for s, w, wd in zip(sess, wks, wds)
        ])
        vm_tr = np.asarray([
            clip(self.vol_cells_swd.get(f"{s}|{w}|{wd}", self.vol_cells_sw.get(f"{s}|{w}", self.vol_cells_session.get(s, 1.0))), 0.35, 2.5)
            for s, w, wd in zip(sess, wks, wds)
        ], dtype=np.float64)
        resid_norm = (y - pred_tr) / np.maximum(vm_tr, 0.35)
        if len(resid_norm) >= 5:
            self.r_q10, self.r_q90 = float(np.quantile(resid_norm, 0.10)), float(np.quantile(resid_norm, 0.90))
            self.r_sigma = max(MIN_SIGMA_BPS, float(np.std(resid_norm)))
        return self

    def predict_one(self, session: str, weekday: int, weekend: str) -> dict[str, float]:
        vol = self.vol_cells_session.get(session, 1.0)
        vol = self.vol_cells_sw.get(f"{session}|{weekend}", vol)
        vol = self.vol_cells_swd.get(f"{session}|{weekend}|{int(weekday)}", vol)
        vol = float(clip(vol, 0.35, 2.5))
        prior = self.prior_sess.get(session, 0.0)
        prior = self.prior_sess_wk.get(f"{session}|{weekend}", prior)
        prior_swd = getattr(self, "prior_sess_wk_wd", {})
        prior = prior_swd.get(f"{session}|{weekend}|{int(weekday)}", prior)
        return {"vol_mult": vol, "prior_bps": float(prior),
                "sigma_bps": max(MIN_SIGMA_BPS, self.baseline_sigma * vol)}

    def to_state(self) -> dict[str, Any]:
        return {
            "vol_w": self.vol_w, "prior_w": self.prior_w,
            "vol_cells_session": dict(self.vol_cells_session),
            "vol_cells_sw": dict(self.vol_cells_sw),
            "vol_cells_swd": dict(self.vol_cells_swd),
            "prior_sess": dict(self.prior_sess),
            "prior_sess_wk": dict(self.prior_sess_wk),
            "prior_sess_wk_wd": dict(getattr(self, "prior_sess_wk_wd", {})),
            "prior_global": self.prior_global, "baseline_sigma": self.baseline_sigma,
            "r_q10": self.r_q10, "r_q90": self.r_q90, "r_sigma": self.r_sigma,
        }

    @classmethod
    def from_state(cls, state: Mapping[str, Any]) -> "_AbshodehPriorEngine":
        obj = cls(vol_prior_weight=safe_float(state.get("vol_w"), 40.0),
                  prior_shrink_weight=safe_float(state.get("prior_w"), 120.0))
        obj.vol_cells_session = {str(k): safe_float(v) for k, v in (state.get("vol_cells_session") or {}).items()}
        obj.vol_cells_sw = {str(k): safe_float(v) for k, v in (state.get("vol_cells_sw") or {}).items()}
        obj.vol_cells_swd = {str(k): safe_float(v) for k, v in (state.get("vol_cells_swd") or {}).items()}
        obj.prior_sess = {str(k): safe_float(v) for k, v in (state.get("prior_sess") or {}).items()}
        obj.prior_sess_wk = {str(k): safe_float(v) for k, v in (state.get("prior_sess_wk") or {}).items()}
        obj.prior_sess_wk_wd = {str(k): safe_float(v) for k, v in (state.get("prior_sess_wk_wd") or {}).items()}
        obj.prior_global = safe_float(state.get("prior_global"), 0.0)
        obj.baseline_sigma = max(MIN_SIGMA_BPS, safe_float(state.get("baseline_sigma"), MIN_SIGMA_BPS))
        obj.r_q10 = safe_float(state.get("r_q10"), -30.0)
        obj.r_q90 = safe_float(state.get("r_q90"), 30.0)
        obj.r_sigma = max(MIN_SIGMA_BPS, safe_float(state.get("r_sigma"), 15.0))
        return obj


def _abshodeh_pod4_interaction_features(
    prior_bps: float, vol_mult: float, pod1_pred: float, pod2_pred: float,
    session: str, weekend: str, weekday: int,
) -> np.ndarray:
    ss = [1.0 if session == s else 0.0 for s in SESSIONS_4]
    ww = [1.0 if weekend == w else 0.0 for w in WEEKEND_REGIMES]
    p1n = safe_div(pod1_pred, MIN_SIGMA_BPS)
    p2n = safe_div(pod2_pred, MIN_SIGMA_BPS)
    return np.asarray(
        [prior_bps, vol_mult, pod1_pred, pod2_pred, p1n, p2n]
        + ss + ww
        + [pod1_pred * s for s in ss] + [pod2_pred * s for s in ss]
        + [pod1_pred * w for w in ww] + [pod2_pred * w for w in ww]
        + [p1n * vol_mult, p2n * vol_mult],
        dtype=np.float64,
    )


ABSHODEH_B0_FEATURE_NAMES = [
    "pod1_pred", "pod1_norm", "pod1_conf", "pod2_pred", "pod2_norm",
    "pod3_pred", "pod3_norm", "pod3_active", "pod3_l3", "pod3_l4",
    "pod3_macro_imp", "pod3_shield", "pod4_pred", "pod4_norm",
    "pod4_vol_mult", "pod4_prior_bps",
    "sess_s1", "sess_s2", "sess_s3", "sess_s4",
    "wk_open", "wk_fri", "wk_sat",
    "conflict_abs", "conflict_norm", "agreement_sign",
    "p1_x_s1", "p1_x_s2", "p1_x_s3", "p1_x_s4",
    "p2_x_s1", "p2_x_s2", "p2_x_s3", "p2_x_s4",
    "p1norm_x_vol", "p2norm_x_vol",
    "mae_w_p1", "mae_w_p2", "mae_w_p3", "mae_w_p4",
    "hit_w_p1", "hit_w_p2", "hit_w_p3", "hit_w_p4",
]


def _abshodeh_b0_features(
    pods: Mapping[str, Mapping[str, Any]], clock: Mapping[str, Any],
    weights: Sequence[float], hit_weights: Sequence[float],
    *, multiplicative: bool = False,
) -> np.ndarray:
    def g(pod: str, key: str, default: float = 0.0) -> float:
        return safe_float((pods.get(pod) or {}).get(key), default)
    p1p, p1s, p1c = g("pod1", "pred_bps"), max(MIN_SIGMA_BPS, g("pod1", "sigma_bps", 15.0)), g("pod1", "confidence")
    p2p, p2s = g("pod2", "pred_bps"), max(MIN_SIGMA_BPS, g("pod2", "sigma_bps", 15.0))
    p3p, p3s = g("pod3", "pred_bps"), max(MIN_SIGMA_BPS, g("pod3", "sigma_bps", 15.0))
    p4p, p4s = g("pod4", "pred_bps"), max(MIN_SIGMA_BPS, g("pod4", "sigma_bps", 15.0))
    p3d = pods.get("pod3") or {}
    tier_dir = p3d.get("tier_dir") if isinstance(p3d.get("tier_dir"), Mapping) else {}
    sess = str(clock.get("session_phase") or OFF)
    wk = str(clock.get("weekend_regime") or W_OPEN)
    ss = [1.0 if sess == s else 0.0 for s in SESSIONS_4]
    ww = [1.0 if wk == w else 0.0 for w in (W_OPEN, W_FRI, W_SAT)]
    vol = max(0.05, g("pod4", "vol_mult", 1.0))
    p1n, p2n, p3n, p4n = p1p / p1s, p2p / p2s, p3p / p3s, p4p / p4s
    conflict_abs = abs(p1p - p2p)
    conflict_norm = conflict_abs / max(MIN_SIGMA_BPS, math.hypot(p1s, p2s))
    if p1p == 0 or p2p == 0:
        agreement = 0.0
    else:
        agreement = 1.0 if (p1p > 0) == (p2p > 0) else -1.0
    w = list(weights) + [0.25] * max(0, 4 - len(weights))
    hw = list(hit_weights) + [0.0] * max(0, 4 - len(hit_weights))
    if multiplicative:
        tail = [
            p1p * w[0], p2p * w[1], p3p * w[2], p4p * w[3],
            p1p * hw[0], p2p * hw[1], p3p * hw[2], p4p * hw[3],
        ]
    else:
        tail = [w[0], w[1], w[2], w[3], hw[0], hw[1], hw[2], hw[3]]
    feat = [
        p1p, p1n, p1c, p2p, p2n,
        p3p, p3n, 1.0 if g("pod3", "active_count") > 0 else 0.0,
        safe_float(tier_dir.get(TIER_L3), 0.0), safe_float(tier_dir.get(TIER_L4), 0.0),
        g("pod3", "macro_impulse_bps"), g("pod3", "pre_event_shield"),
        p4p, p4n, vol, g("pod4", "prior_bps"),
        *ss, *ww,
        conflict_abs, conflict_norm, agreement,
        *[p1p * s for s in ss], *[p2p * s for s in ss],
        p1n * vol, p2n * vol,
        *tail,
    ]
    arr = np.asarray(feat, dtype=np.float64)
    return np.clip(np.where(np.isfinite(arr), arr, 0.0), -1e7, 1e7)


# ---------------------------------------------------------------------------
# Fit input resolution
# ---------------------------------------------------------------------------
def _abshodeh_bubble_bps_raw(bars_coll: Mapping[str, Mapping[str, np.ndarray]] | None, T: int) -> float:
    coll = bars_coll or {}
    pn = _series_close_at(coll.get(PN_TOM), int(T))
    herat = _series_close_at(coll.get(HERAT), int(T))
    xau = _series_close_at(coll.get(XAU), int(T))
    if not (math.isfinite(pn) and pn > 0 and math.isfinite(herat) and math.isfinite(xau)
            and herat > 0 and xau > 0):
        return float("nan")
    parity = herat * xau * contracts.PARITY_FACTOR
    if not (math.isfinite(parity) and parity > 0):
        return float("nan")
    return float(10000.0 * math.log(pn / parity))


def _abs_resolve_fit_bars(bars: Any, ohlcv_db: Path | str | None,
                          since: int | None, until: int | None) -> dict[str, dict[str, np.ndarray]]:
    if bars is not None:
        return normalize_bars_collection({"bars": bars}, default_code=VALID_SERIES)
    if ohlcv_db is not None:
        try:
            p = Path(ohlcv_db)
            if p.exists():
                loaded = live_feeds.load_ohlcv_bars(
                    list(SERIES_CODES), int(since or 0), until_epoch=until, ohlcv_db=p,
                )
                return {
                    code: {
                        "bar_epoch": np.asarray(arr["bar_epoch"], dtype=np.int64),
                        "open": np.asarray(arr["open"], dtype=np.float64),
                        "high": np.asarray(arr["high"], dtype=np.float64),
                        "low": np.asarray(arr["low"], dtype=np.float64),
                        "close": np.asarray(arr["close"], dtype=np.float64),
                        "tick_count": np.asarray(arr["tick_count"], dtype=np.int64),
                    }
                    for code, arr in loaded.items() if len(arr["bar_epoch"]) > 0
                }
        except Exception:
            pass
    return {}


def _abs_resolve_fit_offers(offers: Any, market_store_db: Path | str | None,
                            since: int | None, until: int | None) -> dict[str, dict[str, np.ndarray]]:
    if offers is not None:
        return normalize_offers_collection({"offers": offers})
    if market_store_db is not None:
        try:
            p = Path(market_store_db)
            if p.exists():
                out: dict[str, dict[str, np.ndarray]] = {}
                try:
                    raw = live_feeds.load_recent_offers(
                        PRIVATE_GOLD, int(since or 0), until_epoch=until,
                        market_store_db=p, limit=None,
                    )
                    if len(raw.get("epoch_s", [])) > 0:
                        out[PRIVATE_GOLD] = normalize_offer_stream(raw, source_code=PRIVATE_GOLD)
                except Exception:
                    pass
                return out
        except Exception:
            pass
    return {}


def _abs_resolve_fit_news(news: Any, news_db: Path | str | None,
                          since: int | None, until: int | None) -> list[dict[str, Any]]:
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


def _abs_resolve_fit_macro(macro: Any, macro_db: Path | str | None,
                           since: int | None, until: int | None) -> list[dict[str, Any]]:
    if macro is not None:
        return normalize_macro_events(macro)
    if macro_db is not None:
        try:
            p = Path(macro_db)
            if p.exists():
                loaded = live_feeds.load_recent_macro(int(since or 0), until_epoch=until, macro_db=p)
                return normalize_macro_events(loaded)
        except Exception:
            pass
    return []


def _abs_resolve_origins_from_db(desk_db: Path | str | None) -> tuple[list[int], list[float]]:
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
                "SELECT origin_epoch, spot_price_toman FROM decision_grid ORDER BY origin_epoch ASC"
            ).fetchall()
        finally:
            conn.close()
        return [int(r[0]) for r in rows], [safe_float(r[1]) for r in rows]
    except sqlite3.Error:
        return [], []


def _series_close_and_age_at(bars: Mapping[str, np.ndarray] | None, target_epoch: int) -> tuple[float, float, int]:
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


def _abs_bubble_bps_fresh(bars_coll: Mapping[str, Mapping[str, np.ndarray]] | None, T: int) -> tuple[float, int]:
    coll = bars_coll or {}
    pn, pn_age, pn_ep = _series_close_and_age_at(coll.get(PN_TOM), int(T))
    herat, h_age, _ = _series_close_and_age_at(coll.get(HERAT), int(T))
    xau, x_age, _ = _series_close_and_age_at(coll.get(XAU), int(T))
    if not (math.isfinite(pn) and pn > 0 and pn_age <= 300.0):
        return float("nan"), -1
    if not (math.isfinite(herat) and herat > 0 and h_age <= 1800.0):
        return float("nan"), -1
    if not (math.isfinite(xau) and xau > 0 and (x_age <= 1800.0 or is_xau_weekend_closed(int(T)))):
        return float("nan"), -1
    parity = herat * xau * contracts.PARITY_FACTOR
    if not (math.isfinite(parity) and parity > 0):
        return float("nan"), -1
    return float(10000.0 * math.log(pn / parity)), pn_ep


def _abs_resolve_outcomes(outcomes: Any, origins: Sequence[int],
                          bars_coll: Mapping[str, Mapping[str, np.ndarray]] | None,
                          desk_db: Path | str | None = None,
                          until_epoch: int | None = None) -> np.ndarray:
    origins_arr = np.asarray(origins, dtype=np.int64)
    n = len(origins_arr)
    horizons = list(contracts.HORIZONS_MINUTES)
    Y = np.full((n, len(horizons)), np.nan, dtype=np.float64)
    if isinstance(outcomes, Mapping):
        for hi, h in enumerate(horizons):
            arr = outcomes.get(h, outcomes.get(str(h)))
            if arr is not None:
                vals = np.asarray(arr, dtype=np.float64).reshape(-1)
                if len(vals) == n:
                    Y[:, hi] = vals
        if np.isfinite(Y).any():
            return Y
    if outcomes is not None:
        try:
            arr = np.asarray(outcomes, dtype=np.float64)
            if arr.ndim == 2 and arr.shape[1] == len(horizons) and arr.shape[0] == n:
                return arr
            if arr.ndim == 2 and arr.shape[0] == len(horizons) and arr.shape[1] == n:
                return arr.T
        except (TypeError, ValueError):
            pass
    db_settled: dict[tuple[int, int], float | None] = {}
    if desk_db is not None:
        p = Path(desk_db)
        if p.exists():
            try:
                conn = sqlite3.connect(f"file:{p.resolve()}?mode=ro", uri=True)
                try:
                    # Query ALL rows so is_bubble_valid=0 (OUTLIER_GLITCH) is respected and NOT recomputed.
                    rows = conn.execute(
                        "SELECT origin_epoch, horizon_min, actual_bubble_delta_bps, is_bubble_valid "
                        "FROM settled_outcomes"
                    ).fetchall()
                    for o_ep, hm, val, valid in rows:
                        key = (int(o_ep), int(hm))
                        if int(valid or 0) == 1 and val is not None and math.isfinite(float(val)):
                            db_settled[key] = float(val)
                        else:
                            db_settled[key] = None
                finally:
                    conn.close()
            except sqlite3.Error:
                db_settled = {}
    for i, T in enumerate(origins_arr):
        Ti = int(T)
        t_date = tehran_parts(Ti)["date"]
        b0, ep0 = _abs_bubble_bps_fresh(bars_coll, Ti)
        for hi, h in enumerate(horizons):
            T1 = Ti + int(h) * 60
            if until_epoch is not None and T1 > int(until_epoch):
                continue
            key = (Ti, int(h))
            if key in db_settled:
                delta_opt = db_settled[key]
                if delta_opt is not None and math.isfinite(delta_opt) and abs(delta_opt) <= 5000.0:
                    Y[i, hi] = delta_opt
                continue
            if not math.isfinite(b0):
                continue
            if tehran_parts(T1)["date"] != t_date:
                continue
            b1, ep1 = _abs_bubble_bps_fresh(bars_coll, T1)
            if math.isfinite(b1) and ep1 > ep0:
                delta = b1 - b0
                if math.isfinite(delta) and abs(delta) <= 5000.0:
                    Y[i, hi] = delta
    return Y


# ---------------------------------------------------------------------------
# Fit implementation
# ---------------------------------------------------------------------------
def _fit_abshodeh_state(
    origins: np.ndarray, spots: np.ndarray, Y: np.ndarray,
    bar_coll: Mapping[str, Mapping[str, np.ndarray]],
    offer_coll: Mapping[str, Mapping[str, np.ndarray]],
    news_items: Sequence[Mapping[str, Any]],
    macro_events: Sequence[Mapping[str, Any]],
    desk_db: str | None = None,
) -> dict[str, Any]:
    origins = np.asarray(origins, dtype=np.int64)
    spots = np.asarray(spots, dtype=np.float64)
    Y = np.asarray(Y, dtype=np.float64)
    n = len(origins)
    horizons = list(contracts.HORIZONS_MINUTES)
    k_h = len(horizons)
    if Y.ndim != 2 or Y.shape[0] != n:
        Y = np.full((n, k_h), np.nan, dtype=np.float64)
    bars_main = bar_coll.get(PN_TOM)

    # ---------------- Pod 1: GRU-Attention (30/60) + Multifactor MR (120/240)
    tf = _abshodeh_tech_features_for_origins(bar_coll, origins, spot=spots)
    X1, seq1 = tf["X"], tf["X_seq"]
    vol_scale = tf["vol_scale_bps"]
    p1_pred = np.zeros((n, k_h), dtype=np.float64)
    p1_sigma = np.full((n, k_h), MIN_SIGMA_BPS, dtype=np.float64)
    p1_q10 = np.zeros((n, k_h), dtype=np.float64)
    p1_q90 = np.zeros((n, k_h), dtype=np.float64)
    gru_hs = [0, 1]
    gru_bounds = [list(ABSHODEH_VOL_BOUNDS[int(horizons[hi])]) for hi in gru_hs]
    vh_gru = np.column_stack([
        np.clip(vol_scale * math.sqrt(float(horizons[hi]) / 60.0), lb, hb)
        for hi, (lb, hb) in zip(gru_hs, gru_bounds)
    ]) if n else np.zeros((0, len(gru_hs)), dtype=np.float64)
    Y_gru_norm = (Y[:, gru_hs] / np.maximum(vh_gru, MIN_SIGMA_BPS)) if n else np.zeros((0, len(gru_hs)), dtype=np.float64)
    gru_state: dict[str, Any] | None = None
    try:
        if n >= 1:
            m_gru = PyTorchSequenceRegressor(
                backend="gru_attn", seq_channels=SEQ_CHANNELS, tab_dim=int(X1.shape[1]),
                n_targets=len(gru_hs), seq_len=SEQ_LEN, hidden=20, epochs=12,
                batch_size=96, seed=44, purge_bars=16, zero_y_mean=True,
                vol_normalized=True,
            )
            m_gru.fit(seq1, X1, Y_gru_norm)
            pq1 = m_gru.predict_quantiles(seq1, X1)
            gru_state = m_gru.to_state()
            for j, hi in enumerate(gru_hs):
                p1_q10[:, hi] = pq1[:, j, 0] * vh_gru[:, j]
                p1_pred[:, hi] = pq1[:, j, 1] * vh_gru[:, j]
                p1_q90[:, hi] = pq1[:, j, 2] * vh_gru[:, j]
                p1_sigma[:, hi] = np.maximum(MIN_SIGMA_BPS, (p1_q90[:, hi] - p1_q10[:, hi]) / 2.5631)
    except Exception:
        gru_state = None
    ou_state: dict[str, Any] = {}
    eq_idx = ABSHODEH_TECH_FEATURE_NAMES.index("bubble_eq24_gap_bps")
    eq72_idx = ABSHODEH_TECH_FEATURE_NAMES.index("bubble_eq72_gap_bps")
    bz24_idx = ABSHODEH_TECH_FEATURE_NAMES.index("bubble_z_24h")
    xau60_idx = ABSHODEH_TECH_FEATURE_NAMES.index("xau_ret_60m_bps")
    her60_idx = ABSHODEH_TECH_FEATURE_NAMES.index("herat_ret_60m_bps")
    wknd_idx = ABSHODEH_TECH_FEATURE_NAMES.index("xau_is_weekend_closed")

    def _mr_design(X_mat: np.ndarray, vh_vec: np.ndarray) -> np.ndarray:
        if X_mat.ndim != 2 or len(X_mat) == 0:
            return np.zeros((0, 6), dtype=np.float64)
        dv = np.maximum(vh_vec, 1e-6)
        cols_mr = [
            np.clip(X_mat[:, eq_idx] / dv, -6.0, 6.0),
            np.clip(X_mat[:, eq72_idx] / dv, -6.0, 6.0),
            np.clip(X_mat[:, bz24_idx], -6.0, 6.0),
            np.clip(X_mat[:, xau60_idx] / dv, -6.0, 6.0),
            np.clip(X_mat[:, her60_idx] / dv, -6.0, 6.0),
            np.clip(X_mat[:, wknd_idx], 0.0, 1.0),
        ]
        return np.column_stack(cols_mr)

    # Fit multifactor MR backup for ALL 4 horizons so GRU fallback always works.
    for hi, h in enumerate(horizons):
        floor_h, cap_h = ABSHODEH_VOL_BOUNDS[int(h)]
        vh = np.clip(vol_scale * math.sqrt(float(h) / 60.0), floor_h, cap_h)
        D_mr = _mr_design(X1, vh) if (X1.ndim == 2 and X1.shape[0] == n and X1.shape[1] > wknd_idx) else np.zeros((n, 6), dtype=np.float64)
        valid = np.isfinite(Y[:, hi])
        if int(valid.sum()) >= 5 and n:
            vh_v = np.maximum(vh[valid], 1e-6)
            zraw = Y[valid, hi] / vh_v
            zlo, zhi = np.percentile(zraw, [1.0, 99.0])
            zw = np.clip(zraw, zlo, zhi)
            m_mr = TabularRidgeModel(
                alpha=25.0, fit_intercept=False, clip_scale=4.0,
                nonneg_indices=(0, 1), zero_indices=(2, 5),
            ).fit(D_mr[valid], zw)
            zpred = np.clip(m_mr.predict(D_mr), -3.5, 3.5)
            zres = zw - zpred[valid]
            mr_state = m_mr.to_state()
            kappa = float(m_mr.coef[0] / max(float(m_mr.scale[0]), 1e-6)) if (m_mr.coef is not None and m_mr.scale is not None) else 0.0
        else:
            zpred = np.zeros(n, dtype=np.float64)
            zres = np.asarray([], dtype=np.float64)
            mr_state = None
            kappa = 0.0
        if len(zres) >= 5:
            rz10, rz90 = float(np.quantile(zres, 0.10)), float(np.quantile(zres, 0.90))
            rz_sig = max(0.3, float(np.std(zres)))
        else:
            rz10, rz90, rz_sig = -1.2816, 1.2816, 1.0
        sig_vec = np.maximum(MIN_SIGMA_BPS, ((rz90 - rz10) / 2.5631) * vh)
        ou_state[str(int(h))] = {
            "mode": "multifactor_v34",
            "ridge": mr_state,
            "kappa": float(kappa),
            "resid_z10": float(rz10), "resid_z90": float(rz90), "resid_z_sigma": float(rz_sig),
            "resid_q10": float(rz10 * float(np.median(vh[valid])) if int(valid.sum()) else rz10 * 15.0),
            "resid_q90": float(rz90 * float(np.median(vh[valid])) if int(valid.sum()) else rz90 * 15.0),
            "resid_sigma": float(np.median(sig_vec[valid]) if int(valid.sum()) else 15.0),
            "vol_bounds": [float(floor_h), float(cap_h)],
            "eq_feature": "bubble_eq24_gap_bps",
        }
        if hi in gru_hs and gru_state is not None:
            continue
        pred = zpred * vh
        pred_c = np.clip(pred, -3.5 * sig_vec, 3.5 * sig_vec)
        p1_pred[:, hi] = pred_c
        p1_q10[:, hi] = pred_c + rz10 * vh
        p1_q90[:, hi] = pred_c + rz90 * vh
        p1_sigma[:, hi] = np.maximum(MIN_SIGMA_BPS, (p1_q90[:, hi] - p1_q10[:, hi]) / 2.5631)

    # ---------------- Pod 2: causal 59-pattern offer stream + context -------
    offer_ctx = _abshodeh_offer_context(offer_coll.get(PRIVATE_GOLD))
    b_lvl_idx = ABSHODEH_TECH_FEATURE_NAMES.index("bubble_level_bps")
    X2_rows: list[np.ndarray] = []
    pod2_names = list(ABSHODEH_OFFER_FEATURE_NAMES)
    for i, T in enumerate(origins):
        bctx = (
            float(X1[i, b_lvl_idx]),
            float(X1[i, eq_idx]),
            float(X1[i, bz24_idx]),
            float(X1[i, wknd_idx]),
        ) if (X1.ndim == 2 and i < len(X1)) else (0.0, 0.0, 0.0, 0.0)
        vec2, _nm2, _diag2 = _abshodeh_offer_features_at(offer_ctx, int(T), bubble_ctx=bctx)
        X2_rows.append(vec2)
    X2 = np.vstack(X2_rows) if X2_rows else np.zeros((0, len(pod2_names)), dtype=np.float64)
    age_col = pod2_names.index("last_offer_age_sec") if "last_offer_age_sec" in pod2_names else -1
    p2_active_mask = (X2[:, age_col] < 7200.0) if (X2.ndim == 2 and X2.shape[0] == n and age_col >= 0) else np.ones(n, dtype=bool)
    p2_models: list[dict[str, Any]] = []
    p2_zq10: list[float] = []
    p2_zq90: list[float] = []
    p2_pred = np.zeros((n, k_h), dtype=np.float64)
    p2_vol = np.zeros((n, k_h), dtype=np.float64)
    for hi, h in enumerate(horizons):
        floor_h, cap_h = ABSHODEH_VOL_BOUNDS[int(h)]
        vh = np.clip(vol_scale * math.sqrt(float(h) / 60.0), floor_h, cap_h)
        p2_vol[:, hi] = vh
        valid = np.isfinite(Y[:, hi])
        purge_h = max(1, int(round(int(h) / 15.0)))
        if int(valid.sum()) >= 2 and X2.shape[0] == n:
            rm_v = p2_active_mask[valid]
            mod2 = PrunedVolNormLGBM(top_k=24, n_estimators=60, seed=44, horizon_min=int(h))
            mod2.fit(X2[valid], Y[valid, hi], vol=vh[valid], row_mask=rm_v)
            pred2 = np.where(p2_active_mask, mod2.predict_bps(X2, vh), 0.0) if X2.shape[1] else np.zeros(n)
            act_v = np.where(valid & p2_active_mask)[0]
            if len(act_v) >= 60 + purge_h:
                cut_a = int(len(act_v) * 0.65)
                tr_i, va_i = act_v[:cut_a], act_v[cut_a + purge_h:]
                if len(va_i) >= 10:
                    m_oof2 = PrunedVolNormLGBM(top_k=24, n_estimators=60, seed=44, horizon_min=int(h))
                    m_oof2.fit(X2[tr_i], Y[tr_i, hi], vol=vh[tr_i])
                    p_va2 = m_oof2.predict_bps(X2[va_i], vh[va_i])
                    zres = (Y[va_i, hi] - p_va2) / np.maximum(vh[va_i], 1e-6)
                    z10_raw, z90_raw = float(np.quantile(zres, 0.10)), float(np.quantile(zres, 0.90))
                    w_s = min(1.0, float(len(va_i)) / 300.0)
                    z10 = w_s * z10_raw + (1.0 - w_s) * (-1.2816)
                    z90 = w_s * z90_raw + (1.0 - w_s) * 1.2816
                else:
                    z10, z90 = -1.2816, 1.2816
            else:
                zres = (Y[valid, hi] - pred2[valid]) / np.maximum(vh[valid], 1e-6)
                if len(zres) >= 5:
                    z10, z90 = float(np.quantile(zres, 0.10)), float(np.quantile(zres, 0.90))
                else:
                    sd = max(float(np.std(zres)) if len(zres) else 1.0, 0.5)
                    z10, z90 = -1.2816 * sd, 1.2816 * sd
            p2_models.append(mod2.to_state())
        else:
            mod2 = PrunedVolNormLGBM(top_k=24, n_estimators=30, seed=44, horizon_min=int(h))
            mod2.fit(np.zeros((1, max(1, X2.shape[1]))), np.zeros(1))
            pred2 = np.zeros(n)
            z10, z90 = -1.2816, 1.2816
            p2_models.append(mod2.to_state())
        p2_zq10.append(float(z10)); p2_zq90.append(float(z90))
        p2_pred[:, hi] = pred2

    # ---------------- Pod 3: Iran/gold news + macro calendar Ridge ----------
    kept_news = _prepare_abshodeh_news(news_items)
    kept_ep = np.asarray([int(r["effective_pub_epoch"]) for r in kept_news], dtype=np.int64)
    max_news_ttl = int(max(NEWS_TTL.values())) if NEWS_TTL else 14400
    macro_sorted = sorted(macro_events, key=lambda e: safe_int(e.get("event_epoch", 0)))
    macro_ep = np.asarray([safe_int(e.get("event_epoch", 0)) for e in macro_sorted], dtype=np.int64)
    x3_rows: list[np.ndarray] = []
    news_states: list[dict[str, Any]] = []
    for T in origins:
        Ti = int(T)
        if len(kept_ep):
            n_lo = int(np.searchsorted(kept_ep, Ti - max_news_ttl, side="left"))
            n_hi = int(np.searchsorted(kept_ep, Ti, side="right"))
            kept_sub = kept_news[n_lo:n_hi]
        else:
            kept_sub = ()
        if len(macro_ep):
            m_lo = int(np.searchsorted(macro_ep, Ti - 10 * 86400, side="left"))
            m_hi = int(np.searchsorted(macro_ep, Ti + 2700, side="right"))
            macro_sub = macro_sorted[m_lo:m_hi]
        else:
            macro_sub = ()
        st3 = _abshodeh_news_state_at(kept_sub, Ti, macro_sub, abshodeh_bars=bars_main, bars_coll=bar_coll)
        x3_rows.append(st3["feature_vector"])
        news_states.append(st3)
    X3 = np.vstack(x3_rows) if x3_rows else np.zeros((0, len(ABSHODEH_NEWS_FEATURE_NAMES)), dtype=np.float64)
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
    for hi, h in enumerate(horizons):
        valid = np.isfinite(Y[:, hi])
        fit_mask = valid & p3_active_mask
        if int(fit_mask.sum()) < 8:
            fit_mask = valid
        if int(fit_mask.sum()) >= 2 and X3.shape[0] == n:
            mod3 = TabularRidgeModel(
                alpha=100.0, fit_intercept=False, clip_scale=2.5, zero_row_preserve=True,
                nonneg_indices=p3_nonneg, zero_indices=p3_zero,
            )
            mod3.fit(X3[fit_mask], Y[fit_mask, hi])
            pred3 = mod3.predict(X3)
            resid = Y[fit_mask, hi] - pred3[fit_mask]
        else:
            mod3 = TabularRidgeModel(
                alpha=100.0, fit_intercept=False, clip_scale=2.5, zero_row_preserve=True,
                nonneg_indices=p3_nonneg, zero_indices=p3_zero,
            )
            mod3.fit(np.zeros((1, X3.shape[1] if X3.ndim == 2 else len(ABSHODEH_NEWS_FEATURE_NAMES))), np.zeros(1))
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

    # ---------------- Chronological expanding OOF for Pod 4 & Pod 5 (B0) ----
    clocks = [_abshodeh_clock_features(int(T)) for T in origins]
    sessions = [c["session_phase"] for c in clocks]
    weekdays = [int(c["jalali_weekday"]) for c in clocks]
    weekends = [c["weekend_regime"] for c in clocks]
    p2_sigma = np.maximum(
        MIN_SIGMA_BPS,
        (np.asarray(p2_zq90) - np.asarray(p2_zq10))[None, :] / 2.5631 * p2_vol,
    ) if k_h else np.zeros((n, 0))

    oof_p1 = np.zeros((n, k_h), dtype=np.float64)
    oof_p1_sig = p1_sigma.copy()
    oof_p2 = np.zeros((n, k_h), dtype=np.float64)
    oof_p2_filled = np.zeros((n, k_h), dtype=bool)
    oof_p2_sig = p2_sigma.copy()
    oof_p3 = np.zeros((n, k_h), dtype=np.float64)
    oof_p4 = np.zeros((n, k_h), dtype=np.float64)
    oof_p4_sig = np.full((n, k_h), MIN_SIGMA_BPS, dtype=np.float64)
    oof_p4_vm = np.ones((n, k_h), dtype=np.float64)
    oof_mask = np.zeros(n, dtype=bool)
    purge_oof = 16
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
        tr_end = max(12, b_tr - purge_oof)
        t_cut = int(origins[b_tr]) if b_tr < n else 0
        oof_mask[b_tr:b_va] = True
        try:
            max_gru_h = max(int(horizons[hi]) for hi in gru_hs) if gru_hs else 60
            tr_g_mask = (np.arange(b_tr) < tr_end) & ((origins[:b_tr] + max_gru_h * 60) < t_cut)
            g_idx = np.where(tr_g_mask)[0]
            if len(g_idx) >= 24:
                g_b = PyTorchSequenceRegressor(
                    backend="gru_attn", seq_channels=SEQ_CHANNELS, tab_dim=int(X1.shape[1]),
                    n_targets=len(gru_hs), seq_len=SEQ_LEN, hidden=20, epochs=8,
                    batch_size=96, seed=44, purge_bars=16, zero_y_mean=True,
                    vol_normalized=True,
                )
                g_b.fit(seq1[g_idx], X1[g_idx], Y_gru_norm[g_idx])
                pq_b = g_b.predict_quantiles(seq1[b_tr:b_va], X1[b_tr:b_va])
                for j, hi in enumerate(gru_hs):
                    q10b = pq_b[:, j, 0] * vh_gru[b_tr:b_va, j]
                    q50b = pq_b[:, j, 1] * vh_gru[b_tr:b_va, j]
                    q90b = pq_b[:, j, 2] * vh_gru[b_tr:b_va, j]
                    oof_p1[b_tr:b_va, hi] = np.clip(q50b, q10b, q90b)
                    oof_p1_sig[b_tr:b_va, hi] = np.maximum(MIN_SIGMA_BPS, (q90b - q10b) / 2.5631)
        except Exception:
            pass
        for hi, h in enumerate(horizons):
            floor_h, cap_h = ABSHODEH_VOL_BOUNDS[int(h)]
            vh_all = np.clip(vol_scale * math.sqrt(float(h) / 60.0), floor_h, cap_h)
            tr_h_mask = (np.arange(b_tr) < tr_end) & ((origins[:b_tr] + int(h) * 60) < t_cut)
            v_tr = np.isfinite(Y[:b_tr, hi]) & tr_h_mask
            if hi not in gru_hs and int(v_tr.sum()) >= 5 and X1.shape[1] > wknd_idx:
                D_tr_mr = _mr_design(X1[:b_tr], vh_all[:b_tr])
                D_va_mr = _mr_design(X1[b_tr:b_va], vh_all[b_tr:b_va])
                y_tr_z = Y[:b_tr, hi][v_tr] / np.maximum(vh_all[:b_tr][v_tr], 1e-6)
                zlo, zhi = np.percentile(y_tr_z, [1.0, 99.0])
                zw = np.clip(y_tr_z, zlo, zhi)
                mb = TabularRidgeModel(
                    alpha=25.0, fit_intercept=False, clip_scale=4.0,
                    nonneg_indices=(0, 1), zero_indices=(2, 5),
                ).fit(D_tr_mr[v_tr], zw)
                z_va = np.clip(mb.predict(D_va_mr), -3.5, 3.5)
                zres_tr = zw - np.clip(mb.predict(D_tr_mr[v_tr]), -3.5, 3.5)
                if len(zres_tr) >= 5:
                    rz10_b, rz90_b = float(np.quantile(zres_tr, 0.10)), float(np.quantile(zres_tr, 0.90))
                    rz_s = max(0.3, (rz90_b - rz10_b) / 2.5631)
                else:
                    rz_s = 1.0
                oof_p1[b_tr:b_va, hi] = z_va * vh_all[b_tr:b_va]
                oof_p1_sig[b_tr:b_va, hi] = np.maximum(MIN_SIGMA_BPS, rz_s * vh_all[b_tr:b_va])
            if int((v_tr & p2_active_mask[:b_tr]).sum()) >= 40 and X2.shape[0] == n:
                m2_b = PrunedVolNormLGBM(top_k=24, n_estimators=60, seed=44, horizon_min=int(h))
                m2_b.fit(X2[:b_tr][v_tr], Y[:b_tr, hi][v_tr], vol=vh_all[:b_tr][v_tr], row_mask=p2_active_mask[:b_tr][v_tr])
                va_act = p2_active_mask[b_tr:b_va]
                if np.any(va_act):
                    p_va = m2_b.predict_bps(X2[b_tr:b_va][va_act], vh_all[b_tr:b_va][va_act])
                    slice_p2 = oof_p2[b_tr:b_va, hi]
                    slice_p2[va_act] = p_va
                    slice_f = oof_p2_filled[b_tr:b_va, hi]
                    slice_f[va_act] = True
                tr_act_m = v_tr & p2_active_mask[:b_tr]
                p_tr2 = m2_b.predict_bps(X2[:b_tr][tr_act_m], vh_all[:b_tr][tr_act_m])
                zr_tr2 = (Y[:b_tr, hi][tr_act_m] - p_tr2) / np.maximum(vh_all[:b_tr][tr_act_m], 1e-6)
                if len(zr_tr2) >= 10:
                    s2_b = max(0.3, (float(np.quantile(zr_tr2, 0.90)) - float(np.quantile(zr_tr2, 0.10))) / 2.5631)
                    oof_p2_sig[b_tr:b_va, hi] = np.maximum(MIN_SIGMA_BPS, s2_b * vh_all[b_tr:b_va])
            fm3 = v_tr & p3_active_mask[:b_tr]
            if int(fm3.sum()) < 8:
                fm3 = v_tr
            if int(fm3.sum()) >= 2 and X3.shape[0] == n:
                m3_b = TabularRidgeModel(
                    alpha=100.0, fit_intercept=False, clip_scale=2.5, zero_row_preserve=True,
                    nonneg_indices=p3_nonneg, zero_indices=p3_zero,
                )
                m3_b.fit(X3[:b_tr][fm3], Y[:b_tr, hi][fm3])
                oof_p3[b_tr:b_va, hi] = m3_b.predict(X3[b_tr:b_va])
            pr_b_idx = np.where(v_tr)[0]
            if len(pr_b_idx) >= 5:
                pr_b = _AbshodehPriorEngine(
                    prior_shrink_weight=120.0 * max(1.0, float(h) / 15.0)
                ).fit(
                    Y[pr_b_idx, hi],
                    [sessions[j] for j in pr_b_idx],
                    [weekdays[j] for j in pr_b_idx],
                    [weekends[j] for j in pr_b_idx],
                )
                for j in range(b_tr, b_va):
                    po_j = pr_b.predict_one(sessions[j], weekdays[j], weekends[j])
                    oof_p4[j, hi] = po_j["prior_bps"]
                    oof_p4_sig[j, hi] = max(MIN_SIGMA_BPS, pr_b.r_sigma * po_j["vol_mult"])
                    oof_p4_vm[j, hi] = po_j["vol_mult"]
    # Active-tail purged 2-block expanding OOF for Pod 2 when market_store only covers the tail.
    for hi, h in enumerate(horizons):
        purge_h = max(1, int(round(int(h) / 15.0)))
        if int(oof_p2_filled[:, hi].sum()) < 40 and X2.shape[0] == n:
            floor_h, cap_h = ABSHODEH_VOL_BOUNDS[int(h)]
            vh_all = np.clip(vol_scale * math.sqrt(float(h) / 60.0), floor_h, cap_h)
            act_v = np.where(np.isfinite(Y[:, hi]) & p2_active_mask)[0]
            m_a = len(act_v)
            if m_a >= 60 + purge_h:
                for a_tr, a_va in ((int(m_a * 0.45), int(m_a * 0.72)), (int(m_a * 0.72), m_a)):
                    if a_tr >= 20 and a_va > a_tr + purge_h:
                        tr_i, va_i = act_v[:a_tr], act_v[a_tr + purge_h:a_va]
                        if len(va_i) == 0:
                            continue
                        m2_a = PrunedVolNormLGBM(top_k=24, n_estimators=60, seed=44, horizon_min=int(h))
                        m2_a.fit(X2[tr_i], Y[tr_i, hi], vol=vh_all[tr_i])
                        oof_p2[va_i, hi] = m2_a.predict_bps(X2[va_i], vh_all[va_i])
                        oof_p2_filled[va_i, hi] = True
    has_oof = int(oof_mask.sum()) >= 20
    if not has_oof:
        oof_p1 = p1_pred.copy()
        oof_p2 = p2_pred.copy()
        oof_p3 = p3_pred.copy()
    meta_idx = np.where(oof_mask)[0] if has_oof else np.arange(n)

    # ---------------- Pod 4: pure causal Tehran/Jalali prior (V3.5) ---------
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
        prior = _AbshodehPriorEngine(
            prior_shrink_weight=120.0 * max(1.0, float(h) / 15.0)
        ).fit(
            Y[valid, hi] if len(idx_valid) else np.zeros(1),
            [sessions[i] for i in idx_valid] or [OFF],
            [weekdays[i] for i in idx_valid] or [0],
            [weekends[i] for i in idx_valid] or [W_OPEN],
        )
        pouts = [prior.predict_one(sessions[i], weekdays[i], weekends[i]) for i in range(n)]
        for i in range(n):
            p4_vol_mult[i, hi] = oof_p4_vm[i, hi] if (has_oof and oof_mask[i]) else pouts[i]["vol_mult"]
            p4_prior_bps[i, hi] = oof_p4[i, hi] if (has_oof and oof_mask[i]) else pouts[i]["prior_bps"]
        if has_oof:
            pred4 = oof_p4[:, hi].copy()
            oof_v = np.intersect1d(meta_idx, idx_valid)
            resid_norm = (
                (Y[oof_v, hi] - pred4[oof_v]) / np.maximum(p4_vol_mult[oof_v, hi], 0.35)
                if len(oof_v) else np.asarray([], dtype=np.float64)
            )
        else:
            pred4 = np.asarray([pouts[i]["prior_bps"] for i in range(n)], dtype=np.float64)
            resid_norm = (
                (Y[valid, hi] - pred4[valid]) / np.maximum(p4_vol_mult[valid, hi], 0.35)
                if int(valid.sum()) else np.asarray([], dtype=np.float64)
            )
        if len(resid_norm) >= 5:
            q10, q90 = float(np.quantile(resid_norm, 0.10)), float(np.quantile(resid_norm, 0.90))
            sig4 = max(MIN_SIGMA_BPS, float(np.std(resid_norm)))
        else:
            sig4 = max(MIN_SIGMA_BPS, prior.r_sigma)
            q10, q90 = prior.r_q10, prior.r_q90
        p4_prior_states.append(prior.to_state())
        p4_inter_states.append({})
        p4_resid_q10.append(float(q10)); p4_resid_q90.append(float(q90))
        p4_sigma_train.append(float(sig4))
        p4_pred[:, hi] = np.clip(pred4, -3.0 * sig4, 3.0 * sig4)
        p4_sigma[:, hi] = np.where(
            oof_mask & has_oof,
            np.maximum(MIN_SIGMA_BPS, oof_p4_sig[:, hi]),
            np.maximum(MIN_SIGMA_BPS, sig4 * p4_vol_mult[:, hi]),
        )

    # ---------------- Pod 5: B0 Huber combiner + unified causal scorecard ---
    p5_models: list[dict[str, Any]] = []
    p5_conformal: list[dict[str, Any]] = []
    oof_b0_pred = np.zeros((n, k_h), dtype=np.float64)
    oof_b0_q10 = np.zeros((n, k_h), dtype=np.float64)
    oof_b0_q50 = np.zeros((n, k_h), dtype=np.float64)
    oof_b0_q90 = np.zeros((n, k_h), dtype=np.float64)
    oof_b0_sig = np.full((n, k_h), MIN_SIGMA_BPS, dtype=np.float64)
    oof_b0_valid = np.zeros((n, k_h), dtype=np.int8)
    p3_sm_arr = np.asarray([safe_float(s.get("sigma_mult"), 1.0) for s in news_states], dtype=np.float64) if len(news_states) == n else np.ones(n, dtype=np.float64)
    sc_w_all, sc_hw_all = compute_rolling_pod_scorecard_arrays(
        origins,
        horizons,
        (oof_p1, oof_p2, oof_p3, p4_pred),
        Y,
        oof_mask if has_oof else np.ones(n, dtype=bool),
        active_masks=(None, oof_p2_filled if has_oof else p2_active_mask, p3_active_mask, None),
        half_life_sec=7.0 * 86400.0,
        mae_window=120,
        dir_window=200,
        dir_min_pred_bps=10.0,
    )
    abs_b0_zero = (2, 7, 11, 14, 15, 16, 17, 18, 19, 20, 21, 22, 23, 24, 25)
    abs_b0_exempt = (5, 6, 8, 9, 10, 38, 42)
    for hi, h in enumerate(horizons):
        valid = np.isfinite(Y[:, hi])
        oof_valid_idx = np.intersect1d(meta_idx, np.where(valid)[0])
        p1_rv_med = float(np.median(oof_p1_sig[meta_idx, hi])) if len(meta_idx) and n else 15.0
        p1_rv_med = max(p1_rv_med, MIN_SIGMA_BPS)
        p1_rv_fac = np.clip(oof_p1_sig[:, hi] / p1_rv_med, 0.70, 1.80) if n else np.ones(0)
        ev = np.maximum(MIN_SIGMA_BPS, p4_sigma[:, hi] * np.sqrt(p1_rv_fac) * p3_sm_arr) if n else np.asarray([], dtype=np.float64)
        max_abs = CLAMP_VOL_MULT * ev
        w_mat = sc_w_all[:, hi, :]
        hw_mat = sc_hw_all[:, hi, :]
        rows: list[np.ndarray] = []
        for i in range(n):
            nstate = news_states[i] if i < len(news_states) else {}
            p3_sig_i = max(MIN_SIGMA_BPS, float(p3_baseline_sigma[hi]) * float(p3_sm_arr[i]))
            pods_i = {
                "pod1": {"pred_bps": float(oof_p1[i, hi]), "sigma_bps": float(oof_p1_sig[i, hi]),
                         "confidence": float(1.0 - math.exp(-abs(float(oof_p1[i, hi])) / max(MIN_SIGMA_BPS, float(oof_p1_sig[i, hi]))))},
                "pod2": {"pred_bps": float(oof_p2[i, hi]), "sigma_bps": float(oof_p2_sig[i, hi])},
                "pod3": {"pred_bps": float(oof_p3[i, hi]), "sigma_bps": p3_sig_i,
                         "active_count": int(nstate.get("active_count", 0)),
                         "tier_dir": nstate.get("tier_dir", {}),
                         "macro_impulse_bps": safe_float(nstate.get("macro_impulse_bps", 0.0)),
                         "pre_event_shield": safe_float(nstate.get("pre_event_shield", 0.0))},
                "pod4": {"pred_bps": float(p4_pred[i, hi]), "sigma_bps": float(p4_sigma[i, hi]),
                         "vol_mult": float(p4_vol_mult[i, hi]), "prior_bps": float(p4_prior_bps[i, hi])},
            }
            rows.append(_abshodeh_b0_features(pods_i, clocks[i], w_mat[i], hw_mat[i], multiplicative=True))
        X5 = np.vstack(rows) if rows else np.zeros((0, len(ABSHODEH_B0_FEATURE_NAMES)), dtype=np.float64)
        fit5_idx = oof_valid_idx if len(oof_valid_idx) >= 20 else np.where(valid)[0]
        purge_5 = max(1, int(round(int(h) / 15.0)))
        best_alpha = 600.0
        if len(fit5_idx) >= 5 and n:
            m5, cal_idx, p_cal, best_alpha, _oof_alpha_map = select_b0_alpha_oof(
                X5, Y[:, hi], ev, max_abs, fit5_idx, purge_5,
                exempt_rare_indices=abs_b0_exempt,
                zero_indices=abs_b0_zero,
                origins=origins, horizon_min=int(h),
            )
            resid_cal = (Y[cal_idx, hi] - p_cal) / np.maximum(ev[cal_idx], MIN_SIGMA_BPS)
            ev_cal = ev[cal_idx]
            vm_cal = ev[cal_idx]
            oof_b0_pred[cal_idx, hi] = p_cal
            oof_b0_valid[cal_idx, hi] = 1
            if len(cal_idx):
                q10c, q50c, q90c, sigc = vol_stratified_conformal(
                    resid_cal, ev_cal, vm_cal, oof_b0_pred[cal_idx, hi], ev_cal, vm_cal, normalized=True
                )
                q10c = np.clip(q10c, -3.5 * ev_cal, 3.5 * ev_cal)
                q90c = np.clip(q90c, -3.5 * ev_cal, 3.5 * ev_cal)
                q50c = np.clip(q50c, q10c, q90c)
                q10c = np.minimum(q10c, q50c)
                q90c = np.maximum(q90c, q50c)
                oof_b0_q10[cal_idx, hi] = q10c
                oof_b0_q50[cal_idx, hi] = q50c
                oof_b0_q90[cal_idx, hi] = q90c
                oof_b0_sig[cal_idx, hi] = np.maximum(MIN_SIGMA_BPS, (q90c - q10c) / 2.5631)
        else:
            m5 = B0HuberCombiner(
                alpha=600.0, epsilon=1.35, vol_norm_target=True,
                exempt_rare_indices=abs_b0_exempt, zero_indices=abs_b0_zero,
                shrink_intercept=True,
            )
            m5.fit(np.zeros((1, X5.shape[1] if X5.ndim == 2 else 1)), np.zeros(1))
            resid_cal = np.asarray([-1.2816, 1.2816], dtype=np.float64)
            ev_cal = np.asarray([15.0, 15.0], dtype=np.float64)
            vm_cal = np.asarray([15.0, 15.0], dtype=np.float64)
        ok_r = np.isfinite(resid_cal) & np.isfinite(ev_cal)
        p5_models.append(m5.to_state())
        p5_conformal.append({
            "mode": "norm_resid_v34",
            "selected_alpha": float(best_alpha),
            "resid": [float(v) for v in (resid_cal[ok_r] if np.any(ok_r) else np.asarray([-1.2816, 1.2816]))],
            "vol": [float(v) for v in (ev_cal[ok_r] if np.any(ok_r) else np.asarray([15.0, 15.0]))],
            "vm": [float(v) for v in (vm_cal[ok_r] if np.any(ok_r) else np.asarray([15.0, 15.0]))],
            "p1_rv_med": float(p1_rv_med),
        })

    oof_export = {
        "desk_key": DESK_KEY,
        "horizons": list(horizons),
        "origins": origins[meta_idx].tolist() if len(meta_idx) else [],
        "meta_idx": meta_idx.tolist() if len(meta_idx) else [],
        "b0_pred": oof_b0_pred[meta_idx].tolist() if len(meta_idx) else [],
        "b0_q10": oof_b0_q10[meta_idx].tolist() if len(meta_idx) else [],
        "b0_q50": oof_b0_q50[meta_idx].tolist() if len(meta_idx) else [],
        "b0_q90": oof_b0_q90[meta_idx].tolist() if len(meta_idx) else [],
        "b0_sigma": oof_b0_sig[meta_idx].tolist() if len(meta_idx) else [],
        "b0_valid": oof_b0_valid[meta_idx].tolist() if len(meta_idx) else [],
        "news_active": [int(news_states[i].get("active_count", 0)) for i in meta_idx] if len(meta_idx) else [],
        "macro_active": [int(news_states[i].get("macro_active_count", 0)) for i in meta_idx] if len(meta_idx) else [],
        "pod1_pred": oof_p1[meta_idx].tolist() if len(meta_idx) else [],
        "pod2_pred": oof_p2[meta_idx].tolist() if len(meta_idx) else [],
        "pod3_pred": oof_p3[meta_idx].tolist() if len(meta_idx) else [],
        "pod4_pred": p4_pred[meta_idx].tolist() if len(meta_idx) else [],
        "pod1_sigma": oof_p1_sig[meta_idx].tolist() if len(meta_idx) else [],
        "pod2_sigma": oof_p2_sig[meta_idx].tolist() if len(meta_idx) else [],
        "pod3_sigma": [float(s) for s in p3_baseline_sigma],
        "pod4_sigma": p4_sigma[meta_idx].tolist() if len(meta_idx) else [],
    }
    state = {
        "schema_version": contracts.SCHEMA_VERSION,
        "desk_key": DESK_KEY,
        "horizons": horizons,
        "pod1": {
            "gru": gru_state, "ou": ou_state, "gru_horizons": list(gru_hs),
            "gru_vol_norm": True,
            "gru_vol_bounds": gru_bounds,
            "feature_names": list(ABSHODEH_TECH_FEATURE_NAMES),
            "seq_len": SEQ_LEN, "seq_channels": SEQ_CHANNELS,
        },
        "pod2": {
            "models": p2_models, "feature_names": list(pod2_names),
            "resid_z10": p2_zq10, "resid_z90": p2_zq90,
        },
        "pod3": {
            "models": p3_models, "feature_names": list(ABSHODEH_NEWS_FEATURE_NAMES),
            "resid_q10": p3_resid_q10, "resid_q90": p3_resid_q90,
            "baseline_sigma": p3_baseline_sigma,
        },
        "pod4": {
            "mode": "pure_prior_v34",
            "prior": p4_prior_states, "interaction": p4_inter_states,
            "resid_q10": p4_resid_q10, "resid_q90": p4_resid_q90,
            "sigma_train": p4_sigma_train,
        },
        "pod5": {
            "scorecard_mode": "multiplicative_v34",
            "models": p5_models, "conformal": p5_conformal,
            "feature_names": list(ABSHODEH_B0_FEATURE_NAMES),
        },
        "_oof_export": oof_export,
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
def _abshodeh_normalize_live(
    live_data: Mapping[str, Any] | None, *, T_cut: int | None = None
) -> dict[str, Any]:
    ld = live_data or {}
    bars_coll = normalize_bars_collection(ld, default_code=VALID_SERIES)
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
    return {"bars": bars_coll, "offers": offers_coll, "news": news_items,
            "macro": macro_events, "raw": ld}


def confidence_from_q_abs(*, p10: float, p90: float, pred: float) -> float:
    sig = max(MIN_SIGMA_BPS, (safe_float(p90) - safe_float(p10)) / 2.5631)
    return float(clip(1.0 - math.exp(-abs(safe_float(pred)) / sig), 0.0, 1.0))


def _abshodeh_compute_features(T: int, state: Mapping[str, Any],
                               live_data: Mapping[str, Any] | None) -> dict[str, Any]:
    T_int = int(T)
    norm = _abshodeh_normalize_live(live_data, T_cut=T_int)
    bars_coll = norm["bars"]
    bars_causal: dict[str, dict[str, np.ndarray]] = {}
    for code in SERIES_CODES:
        raw = bars_coll.get(code)
        if raw and len(raw.get("bar_epoch", [])) > 0:
            bars_causal[code] = filter_bars_causal(raw, T_int)
    ld = live_data or {}
    spot = safe_float(
        ld.get("spot_price_toman", ld.get("spot_abshodeh_toman", ld.get("spot", 0.0))), 0.0,
    )
    if spot <= 0:
        _, px_last, _ = latest_bar_at(bars_causal.get(PN_TOM), T_int)
        spot = safe_float(px_last, 0.0)
    if spot <= 0:
        spot = safe_float(state.get("last_spot"), 0.0)
    tf = _abshodeh_tech_features_for_origins(bars_causal, [T_int], spot=[spot])
    vol_scale = float(np.asarray(tf["vol_scale_bps"]).reshape(-1)[0]) if np.asarray(tf["vol_scale_bps"]).size else 34.8
    stream = norm["offers"].get(PRIVATE_GOLD)
    stream_c = filter_offers_causal(stream, T_int)
    ctx = _abshodeh_offer_context(stream_c)
    b_lvl_i = ABSHODEH_TECH_FEATURE_NAMES.index("bubble_level_bps")
    eq24_i = ABSHODEH_TECH_FEATURE_NAMES.index("bubble_eq24_gap_bps")
    bz24_i = ABSHODEH_TECH_FEATURE_NAMES.index("bubble_z_24h")
    wknd_i = ABSHODEH_TECH_FEATURE_NAMES.index("xau_is_weekend_closed")
    X1_arr = np.asarray(tf["X"], dtype=np.float64)
    bctx = (
        float(X1_arr[0, b_lvl_i]),
        float(X1_arr[0, eq24_i]),
        float(X1_arr[0, bz24_i]),
        float(X1_arr[0, wknd_i]),
    ) if (X1_arr.ndim == 2 and len(X1_arr) > 0) else (0.0, 0.0, 0.0, 0.0)
    vec2, names2, diag2 = _abshodeh_offer_features_at(ctx, T_int, bubble_ctx=bctx)
    kept_news = _prepare_abshodeh_news(norm["news"], T_cut=T_int)
    news_state = _abshodeh_news_state_at(
        kept_news, T_int, norm["macro"], abshodeh_bars=bars_causal.get(PN_TOM), bars_coll=bars_causal,
    )
    clock = _abshodeh_clock_features(T_int)
    bub_state = _abshodeh_bubble_at(bars_causal, T_int)
    return {
        "T": T_int, "spot": spot, "bars_causal": bars_causal,
        "X1": tf["X"], "seq1": tf["X_seq"],
        "pod1_feature_names": tf["feature_names"],
        "vol_scale": vol_scale, "bubble_bps": float(bub_state[2]),
        "pod2_vec": vec2, "pod2_names": names2, "pod2_diag": diag2,
        "pod3_vec": news_state["feature_vector"], "news_state": news_state,
        "clock": clock, "kept_news": kept_news,
    }


def _abshodeh_run_pods(T_int: int, f: Mapping[str, Any], state: Mapping[str, Any],
                       horizons: Sequence[int]) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    k_h = len(horizons)
    # ---- Pod 1: GRU-Attention (30/60) + Multifactor MR / Causal OU --------
    p1_state = state["pod1"]
    gru_hs = [int(v) for v in (p1_state.get("gru_horizons") or [0, 1])]
    gru_vol_norm = bool(p1_state.get("gru_vol_norm", False))
    gru_bounds = p1_state.get("gru_vol_bounds") or [list(ABSHODEH_VOL_BOUNDS[int(horizons[hi])]) for hi in gru_hs]
    vol_scale = safe_float(f.get("vol_scale"), 34.8)
    if vol_scale <= 0:
        vol_scale = 34.8
    gru_pred: dict[int, tuple[float, float, float]] = {}
    if p1_state.get("gru") is not None:
        try:
            m_gru = PyTorchSequenceRegressor.from_state(p1_state["gru"])
            pq = m_gru.predict_quantiles(f["seq1"], f["X1"])
            for j, hi in enumerate(gru_hs):
                if j < pq.shape[1]:
                    mult_g = 1.0
                    if gru_vol_norm:
                        lb, hb = gru_bounds[j] if j < len(gru_bounds) else (8.0, 200.0)
                        mult_g = float(clip(vol_scale * math.sqrt(float(horizons[hi]) / 60.0), lb, hb))
                    gru_pred[hi] = (
                        float(pq[0, j, 0]) * mult_g,
                        float(pq[0, j, 1]) * mult_g,
                        float(pq[0, j, 2]) * mult_g,
                    )
        except Exception:
            gru_pred = {}
    X1_row = np.asarray(f["X1"], dtype=np.float64)
    if X1_row.ndim == 1:
        X1_row = X1_row.reshape(1, -1)
    fnames = p1_state.get("feature_names") or ABSHODEH_TECH_FEATURE_NAMES
    eq_idx = (fnames.index("bubble_eq24_gap_bps")
              if "bubble_eq24_gap_bps" in fnames else ABSHODEH_TECH_FEATURE_NAMES.index("bubble_eq24_gap_bps"))
    eq72_idx = fnames.index("bubble_eq72_gap_bps") if "bubble_eq72_gap_bps" in fnames else eq_idx
    bz24_idx = fnames.index("bubble_z_24h") if "bubble_z_24h" in fnames else eq_idx
    xau60_idx = fnames.index("xau_ret_60m_bps") if "xau_ret_60m_bps" in fnames else eq_idx
    her60_idx = fnames.index("herat_ret_60m_bps") if "herat_ret_60m_bps" in fnames else eq_idx
    wknd_idx = fnames.index("xau_is_weekend_closed") if "xau_is_weekend_closed" in fnames else eq_idx
    ou_states = p1_state.get("ou") or {}
    pod1_vals: list[dict[str, Any]] = []
    for hi, h in enumerate(horizons):
        if hi in gru_pred:
            q10, q50, q90 = gru_pred[hi]
            sig = max(MIN_SIGMA_BPS, (q90 - q10) / 2.5631)
            pred = clip(q50, q10, q90)
            pod1_vals.append({
                "pred_bps": float(pred), "q10_bps": float(q10), "q50_bps": float(q50),
                "q90_bps": float(q90), "sigma_bps": float(sig),
                "confidence": confidence_from_q_abs(p10=q10, p90=q90, pred=pred),
                "regime_tag": "GRU_ATTN_QUANTILE",
                "payload": {"pod": "pod1", "arch": "ABSHODEH_POD1_GRU_OU",
                            "head": "GRU_ATTENTION", "seq_len": SEQ_LEN,
                            "n_features": int(X1_row.shape[1])},
            })
            continue
        st_i = ou_states.get(str(int(h))) or {}
        floor_h, cap_h = st_i.get("vol_bounds") or list(ABSHODEH_VOL_BOUNDS[int(h)])
        vh = float(clip(vol_scale * math.sqrt(float(h) / 60.0), floor_h, cap_h))
        if str(st_i.get("mode") or "") == "multifactor_v34" and st_i.get("ridge") is not None:
            dv = max(vh, 1e-6)
            d_row = np.asarray([[
                clip(float(X1_row[0, eq_idx]) / dv, -6.0, 6.0) if X1_row.shape[1] > eq_idx else 0.0,
                clip(float(X1_row[0, eq72_idx]) / dv, -6.0, 6.0) if X1_row.shape[1] > eq72_idx else 0.0,
                clip(float(X1_row[0, bz24_idx]), -6.0, 6.0) if X1_row.shape[1] > bz24_idx else 0.0,
                clip(float(X1_row[0, xau60_idx]) / dv, -6.0, 6.0) if X1_row.shape[1] > xau60_idx else 0.0,
                clip(float(X1_row[0, her60_idx]) / dv, -6.0, 6.0) if X1_row.shape[1] > her60_idx else 0.0,
                clip(float(X1_row[0, wknd_idx]), 0.0, 1.0) if X1_row.shape[1] > wknd_idx else 0.0,
            ]], dtype=np.float64)
            try:
                m_mr = TabularRidgeModel.from_state(st_i["ridge"])
                zpred = float(np.clip(m_mr.predict(d_row)[0], -3.5, 3.5))
            except Exception:
                zpred = 0.0
            rz10 = safe_float(st_i.get("resid_z10"), -1.2816)
            rz90 = safe_float(st_i.get("resid_z90"), 1.2816)
            sig = max(MIN_SIGMA_BPS, ((rz90 - rz10) / 2.5631) * vh)
            pred_c = float(np.clip(zpred * vh, -3.5 * sig, 3.5 * sig))
            q10 = min(pred_c, pred_c + rz10 * vh)
            q90 = max(pred_c, pred_c + rz90 * vh)
            sig_out = max(MIN_SIGMA_BPS, (q90 - q10) / 2.5631)
            kappa = safe_float(st_i.get("kappa"), 0.0)
            head_tag = "MULTIFACTOR_MR_V34"
        else:
            kappa = safe_float(st_i.get("kappa"), 0.0)
            x_eq = float(X1_row[0, eq_idx]) if (X1_row.shape[1] > eq_idx) else 0.0
            zpred = float(np.clip(kappa * x_eq / max(vh, 1e-6), -3.0, 3.0)) if kappa > 0 else 0.0
            pred = zpred * vh
            sig = max(MIN_SIGMA_BPS, safe_float(st_i.get("resid_sigma"), 15.0))
            rq10 = safe_float(st_i.get("resid_q10"), -1.2816 * sig)
            rq90 = safe_float(st_i.get("resid_q90"), 1.2816 * sig)
            pred_c = float(np.clip(pred, -3.5 * sig, 3.5 * sig))
            q10 = min(pred_c, pred_c + rq10)
            q90 = max(pred_c, pred_c + rq90)
            sig_out = max(MIN_SIGMA_BPS, (q90 - q10) / 2.5631)
            head_tag = "CAUSAL_OU_MEANREVERSION"
        pod1_vals.append({
            "pred_bps": pred_c, "q10_bps": float(q10), "q50_bps": pred_c,
            "q90_bps": float(q90), "sigma_bps": float(sig_out),
            "confidence": confidence_from_q_abs(p10=q10, p90=q90, pred=pred_c),
            "regime_tag": head_tag,
            "payload": {"pod": "pod1", "arch": "ABSHODEH_POD1_GRU_OU",
                        "head": head_tag, "kappa": round(kappa, 4),
                        "vol_h_bps": round(vh, 3), "n_features": int(X1_row.shape[1])},
        })
    # ---- Pod 2: 59-pattern offer catalog + PrunedLGBM ----------------------
    p2_state = state["pod2"]
    vec2 = np.asarray(f["pod2_vec"], dtype=np.float64).reshape(1, -1)
    stale_offers = bool(f["pod2_diag"].get("stale_offers", False))
    pod2_vals: list[dict[str, Any]] = []
    for hi, h in enumerate(horizons):
        floor_h, cap_h = ABSHODEH_VOL_BOUNDS[int(h)]
        vh = float(clip(vol_scale * math.sqrt(float(h) / 60.0), floor_h, cap_h))
        if stale_offers:
            rz10 = safe_float((p2_state.get("resid_z10") or [0.0] * k_h)[hi], -1.2816)
            rz90 = safe_float((p2_state.get("resid_z90") or [0.0] * k_h)[hi], 1.2816)
            q10, q90 = rz10 * vh, rz90 * vh
            sig2 = max(MIN_SIGMA_BPS, (q90 - q10) / 2.5631)
            pod2_vals.append({
                "pred_bps": 0.0, "q10_bps": float(q10), "q50_bps": 0.0,
                "q90_bps": float(q90), "sigma_bps": float(sig2),
                "confidence": 0.0, "regime_tag": "STALE_OFFERS",
                "payload": {"pod": "pod2", "arch": "ABSHODEH_POD2_OFFER59_LGBM",
                            "stale_offers": True,
                            "vol_h_bps": round(vh, 3), "n_features": int(vec2.shape[1]),
                            "offer_events": int(safe_float(f["pod2_diag"].get("offer_events"), 0)),
                            "last_offer_age_sec": round(safe_float(f["pod2_diag"].get("last_offer_age_sec"), 100000.0), 2)},
            })
            continue
        try:
            mod2 = PrunedVolNormLGBM.from_state(p2_state["models"][hi])
            if vec2.shape[1] > 0 and mod2.median is not None:
                n_mod = len(mod2.median)
                if vec2.shape[1] >= n_mod:
                    z = float(mod2.predict_z(vec2[:, :n_mod])[0])
                else:
                    z = 0.0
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
        pod2_vals.append({
            "pred_bps": float(pred2), "q10_bps": float(q10), "q50_bps": float(pred2),
            "q90_bps": float(q90), "sigma_bps": float(sig2),
            "confidence": confidence_from_q_abs(p10=q10, p90=q90, pred=pred2),
            "regime_tag": f"VOL={vh:.1f}",
            "payload": {"pod": "pod2", "arch": "ABSHODEH_POD2_OFFER59_LGBM",
                        "vol_h_bps": round(vh, 3), "n_features": int(vec2.shape[1]),
                        "offer_events": int(safe_float(f["pod2_diag"].get("offer_events"), 0)),
                        "last_offer_age_sec": round(safe_float(f["pod2_diag"].get("last_offer_age_sec"), 100000.0), 2)},
        })
    return pod1_vals, pod2_vals


def _abshodeh_run_pod3(f: Mapping[str, Any], state: Mapping[str, Any],
                       horizons: Sequence[int]) -> list[dict[str, Any]]:
    k_h = len(horizons)
    p3_state = state["pod3"]
    feat3 = np.asarray(f["pod3_vec"], dtype=np.float64).reshape(1, -1)
    news_state = f["news_state"]
    macro_st = news_state.get("macro") or {}
    p3_sigma_mult = safe_float(news_state.get("sigma_mult"), 1.0)
    pod3_vals: list[dict[str, Any]] = []
    for hi, h in enumerate(horizons):
        try:
            mod3 = TabularRidgeModel.from_state(p3_state["models"][hi])
            pred3 = float(mod3.predict(feat3)[0]) if feat3.shape[1] > 0 else 0.0
        except Exception:
            pred3 = 0.0
        has_news = bool(int(news_state.get("active_count", 0)) > 0 or int(news_state.get("macro_active_count", 0)) > 0)
        base_sig = max(MIN_SIGMA_BPS, safe_float((p3_state.get("baseline_sigma") or [15.0] * k_h)[hi], 15.0))
        if not has_news:
            pred3 = 0.0
            q10 = -1.2816 * base_sig * p3_sigma_mult
            q90 = 1.2816 * base_sig * p3_sigma_mult
        else:
            rq10 = safe_float((p3_state.get("resid_q10") or [-30.0] * k_h)[hi], -30.0)
            rq90 = safe_float((p3_state.get("resid_q90") or [30.0] * k_h)[hi], 30.0)
            q10 = min(pred3, pred3 + rq10 * p3_sigma_mult)
            q90 = max(pred3, pred3 + rq90 * p3_sigma_mult)
        sig3 = max(MIN_SIGMA_BPS, (q90 - q10) / 2.5631) if (has_news or p3_sigma_mult > 1.01) else base_sig
        pod3_vals.append({
            "pred_bps": float(pred3), "q10_bps": float(q10), "q50_bps": float(pred3),
            "q90_bps": float(q90), "sigma_bps": float(sig3),
            "confidence": confidence_from_q_abs(p10=q10, p90=q90, pred=pred3) if has_news else 0.0,
            "regime_tag": f"NEWS_ACTIVE_{news_state['active_count']}" if has_news else "NO_NEWS_ARCHIVE",
            "active_count": int(news_state["active_count"]),
            "tier_dir": dict(news_state["tier_dir"]),
            "macro_impulse_bps": safe_float(news_state.get("macro_impulse_bps"), 0.0),
            "pre_event_shield": safe_float(news_state.get("pre_event_shield", 0.0)),
            "sigma_mult": float(p3_sigma_mult),
            "payload": {"pod": "pod3", "arch": "ABSHODEH_POD3_NEWS_GOLDMACRO",
                        "active_count": int(news_state["active_count"]),
                        "tier_dir": dict(news_state["tier_dir"]),
                        "novelty": int(news_state["novelty"]),
                        "sigma_mult": round(p3_sigma_mult, 3),
                        "corroboration": round(safe_float(news_state.get("corroboration"), 0.0), 4),
                        "macro_active_count": int(news_state.get("macro_active_count", 0)),
                        "macro_impulse_bps": round(safe_float(news_state.get("macro_impulse_bps"), 0.0), 4),
                        "pre_event_shield": int(macro_st.get("pre_event_shield", 0)),
                        "ai_analyzed_news": int(news_state.get("ai_analyzed_news", 0)),
                        "top_active_news": list(news_state.get("top_active_news") or [])},
        })
    return pod3_vals


def _abshodeh_compute_pod4(
    f: Mapping[str, Any], state: Mapping[str, Any], pod1_vals: list[dict[str, Any]],
    pod2_vals: list[dict[str, Any]], horizons: Sequence[int],
) -> tuple[list[dict[str, Any]], list[np.ndarray]]:
    k_h = len(horizons)
    clock = f["clock"]
    session = str(clock["session_phase"])
    weekday = int(clock["jalali_weekday"])
    weekend = str(clock["weekend_regime"])
    p4_state = state["pod4"]
    p4_pure = str(p4_state.get("mode") or "") == "pure_prior_v34"
    pod4_vals: list[dict[str, Any]] = []
    x4_rows: list[np.ndarray] = []
    for hi, h in enumerate(horizons):
        try:
            prior = _AbshodehPriorEngine.from_state(p4_state["prior"][hi])
        except Exception:
            prior = _AbshodehPriorEngine()
        pout = prior.predict_one(session, weekday, weekend)
        p1_pred = float(pod1_vals[hi]["pred_bps"])
        p2_pred = float(pod2_vals[hi]["pred_bps"])
        x4 = _abshodeh_pod4_interaction_features(
            pout["prior_bps"], pout["vol_mult"], p1_pred, p2_pred,
            session, weekend, weekday,
        )
        x4_rows.append(np.asarray(x4, dtype=np.float64))
        if p4_pure:
            pred4 = float(pout["prior_bps"])
        else:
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
            "confidence": confidence_from_q_abs(p10=q10, p90=q90, pred=pred4),
            "regime_tag": f"{session}|{weekend}|WD{weekday}",
            "payload": {"pod": "pod4", "arch": "ABSHODEH_POD4_TIME_INTERACTION",
                        "session_phase": session, "weekend_regime": weekend,
                        "jalali_weekday": weekday, "vol_mult": round(vm, 4),
                        "prior_bps": round(float(pout["prior_bps"]), 4)},
        })
    return pod4_vals, x4_rows


def _abshodeh_pod_features(T: int, state: Mapping[str, Any], live_data: Mapping[str, Any] | None) -> dict[str, Any]:
    f = _abshodeh_compute_features(T, state, live_data)
    horizons = [int(h) for h in state.get("horizons", contracts.HORIZONS_MINUTES)]
    pod1_vals, pod2_vals = _abshodeh_run_pods(int(f["T"]), f, state, horizons)
    pod3_vals = _abshodeh_run_pod3(f, state, horizons)
    pod4_vals, x4_rows = _abshodeh_compute_pod4(f, state, pod1_vals, pod2_vals, horizons)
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


def _abshodeh_make_rows(vals: list[dict[str, Any]], model_name: str, horizons: Sequence[int],
                        T_int: int, spot: float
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
        )
        preds[int(h)] = hp
        rows.append(hp.to_row(DESK_KEY))
    return preds, rows


def _predict_abshodeh(
    T: int, state: Mapping[str, Any], live_data: Mapping[str, Any] | None,
    desk_conn: sqlite3.Connection | None = None, *, use_llm: bool = False,
    runtime_db_path: Path | str | None = None, **kwargs: Any,
) -> dict[str, Any]:
    T_int = int(T)
    horizons = [int(h) for h in state.get("horizons", contracts.HORIZONS_MINUTES)]
    split = split_tag_for_epoch(T_int)
    f = _abshodeh_compute_features(T_int, state, live_data)
    spot = float(f["spot"])
    clock = f["clock"]
    pod1_vals, pod2_vals = _abshodeh_run_pods(T_int, f, state, horizons)
    pod3_vals = _abshodeh_run_pod3(f, state, horizons)
    pod4_vals, _ = _abshodeh_compute_pod4(f, state, pod1_vals, pod2_vals, horizons)
    news_state = f["news_state"]

    p5_state = state["pod5"]
    p5_mult = str(p5_state.get("scorecard_mode") or "") == "multiplicative_v34"
    p3_sigma_mult = safe_float(news_state.get("sigma_mult"), 1.0)
    try:
        sc = CausalPodScorecard(
            DESK_KEY, desk_db_path=runtime_db_path or state.get("desk_db"),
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
        x5 = _abshodeh_b0_features(pods_dict, clock, w, hw, multiplicative=p5_mult).reshape(1, -1)
        conf_st = (p5_state.get("conformal") or [{}] * len(horizons))[hi] or {}
        is_norm_conf = str(conf_st.get("mode") or "") == "norm_resid_v34"
        if is_norm_conf:
            p1_rv_med = max(MIN_SIGMA_BPS, safe_float(conf_st.get("p1_rv_med"), 15.0))
            p1_rv_fac = clip(float(p1v["sigma_bps"]) / p1_rv_med, 0.70, 1.80)
            ev = max(MIN_SIGMA_BPS, float(p4v["sigma_bps"]) * math.sqrt(p1_rv_fac) * p3_sigma_mult)
        else:
            ev = max(MIN_SIGMA_BPS, float(p4v["sigma_bps"]))
        try:
            m5 = B0HuberCombiner.from_state(p5_state["models"][hi])
            pred5_raw = float(m5.predict(x5, vol=ev)[0]) if m5.coef_ is not None else 0.0
        except Exception:
            pred5_raw = 0.0
        max_abs = CLAMP_VOL_MULT * ev
        pred5 = clip(pred5_raw, -max_abs, max_abs)
        resid_tr = np.asarray(conf_st.get("resid", [-1.2816, 1.2816] if is_norm_conf else [-30.0, 30.0]), dtype=np.float64)
        vol_tr = np.asarray(conf_st.get("vol", [15.0, 15.0]), dtype=np.float64)
        vm_tr = np.asarray(conf_st.get("vm", [15.0, 15.0] if is_norm_conf else [1.0, 1.0]), dtype=np.float64)
        q10a, q50a, q90a, _ = vol_stratified_conformal(
            resid_tr, vol_tr, vm_tr, np.asarray([pred5]), np.asarray([ev]),
            np.asarray([ev if is_norm_conf else float(p4v["vol_mult"])]),
            normalized=is_norm_conf,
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
            "bubble_level_bps": round(safe_float(f.get("bubble_bps"), 0.0), 4),
            "weights_mae": [round(float(v), 5) for v in w],
            "weights_hit": [round(float(v), 5) for v in hw],
        }
        hp = make_horizon_prediction(
            desk_key=DESK_KEY, origin_epoch=T_int, spot_price=spot, horizon_min=h,
            model_name=BRAIN_B0_MODEL, pred_bps=pred5, sigma_bps=sig5,
            q10_bps=q10, q50_bps=q50, q90_bps=q90, payload=payload,
            regime_tag="B0_NUMERIC",
            confidence=confidence_from_q_abs(p10=q10, p90=q90, pred=pred5),
        )
        b0_predictions[h] = hp
        b0_rows.append(hp.to_row(DESK_KEY))
        b0_numeric[str(h)] = {
            "pred_bps": hp.pred_return_bps, "q10_bps": hp.q10_bps,
            "q50_bps": hp.q50_bps, "q90_bps": hp.q90_bps,
            "sigma_bps": hp.sigma_bps, "max_abs_bps": max_abs,
        }

    X1_row = np.asarray(f["X1"], dtype=np.float64)
    p1_fn = f.get("pod1_feature_names") or ABSHODEH_TECH_FEATURE_NAMES
    def _x1_val(fname: str) -> float:
        if X1_row.ndim == 2 and X1_row.shape[0] > 0 and fname in p1_fn:
            j = p1_fn.index(fname)
            if j < X1_row.shape[1]:
                return round(safe_float(X1_row[0, j], 0.0), 3)
        return 0.0
    v2_row = np.asarray(f.get("pod2_vec", []), dtype=np.float64).reshape(-1)
    p2_fn = f.get("pod2_names") or ABSHODEH_OFFER_FEATURE_NAMES
    def _x2_val(fname: str) -> float:
        if fname in p2_fn:
            j = p2_fn.index(fname)
            if j < len(v2_row):
                return round(safe_float(v2_row[j], 0.0), 3)
        return 0.0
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
        "news_active": int(news_state.get("active_count", 0)),
        "ai_analyzed_news": int(news_state.get("ai_analyzed_news", 0)),
        "top_active_news": list(news_state.get("top_active_news") or []),
        "macro_active": int(news_state.get("macro_active_count", 0)),
        "macro_impulse_bps": round(safe_float(news_state.get("macro_impulse_bps"), 0.0), 3),
        "pre_event_shield": int((news_state.get("macro") or {}).get("pre_event_shield", 0)),
        "ir_auction_active": int((news_state.get("macro") or {}).get("ir_auction_active", 0)),
        "news_sigma_mult": round(float(p3_sigma_mult), 3),
        "p4_vol_mult": {str(h): round(float(pod4_vals[hi]["vol_mult"]), 4) for hi, h in enumerate(horizons)},
        "p2_active": bool(not bool(f["pod2_diag"].get("stale_offers", False))),
        "pod2_diag": sanitize_json(dict(f.get("pod2_diag") or {})),
        "bubble_level_bps": round(safe_float(f.get("bubble_bps"), 0.0), 3),
        "bubble_eq24_gap_bps": _x1_val("bubble_eq24_gap_bps"),
        "bubble_eq72_gap_bps": _x1_val("bubble_eq72_gap_bps"),
        "bubble_z_24h": _x1_val("bubble_z_24h"),
        "herat_ret_60m": _x1_val("herat_ret_60m_bps"),
        "xau_ret_60m": _x1_val("xau_ret_60m_bps"),
        "offer_flow_imb_300s": _x2_val("flow_imb_300s"),
        "offer_flow_imb_900s": _x2_val("flow_imb_900s"),
        "sub1_mid_vs_sub0_bps": _x2_val("sub1_mid_bps_vs_sub0"),
        "sub2_mid_vs_sub0_bps": _x2_val("sub2_mid_bps_vs_sub0"),
        "sub4_mid_vs_sub0_bps": _x2_val("sub4_mid_bps_vs_sub0"),
    }
    abshodeh_prompt_extra = (
        "CRITICAL: You are forecasting PURE Abshodeh BUBBLE DELTA in bps "
        "(change in 10000*ln(abshodeh / parity_fair), NOT raw Toman price direction). "
        "Synthesize equilibrium mean-reversion (`bubble_level_bps`), domestic offer flow/patterns "
        "(`pod2_diag`), domestic gold/coin auction supply shocks, and XAU weekend parity-lag effects "
        "when `clock.xau_is_weekend_closed` is 1. Apply bounded `adj_bps` only when catalysts clearly "
        "shift the bubble delta vs `b0_anchor`."
    )
    llm_call_kwargs: dict[str, Any] = {
        "use_llm": bool(use_llm),
        "runtime_conn": desk_conn,
        "runtime_db_path": runtime_db_path,
        "system_prompt_extra": abshodeh_prompt_extra,
    }
    for opt_key in ("api_key", "env_path", "model_id", "daily_budget_usd", "http_call", "utc_date", "budget_conn", "budget_db_path"):
        if opt_key in kwargs and kwargs[opt_key] is not None:
            llm_call_kwargs[opt_key] = kwargs[opt_key]
    llm_out = call_desk_head_llm(DESK_KEY, T_int, b0_numeric, dossier, **llm_call_kwargs)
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
                confidence=confidence_from_q_abs(p10=lp_q10, p90=lp_q90, pred=lp_pred),
            )
            combo_preds[h] = hp2
            desk_rows.append(hp2.to_row(DESK_KEY))

    ai_active = bool(llm_out.get("used")) and len(combo_preds) == len(horizons)
    active_preds = combo_preds if ai_active else b0_predictions
    active_tier = "DESK_HEAD_LIVE" if ai_active else "B0_NUMERIC"
    active_model_name = BRAIN_COMBO_B_MODEL if ai_active else BRAIN_B0_MODEL

    def _mk_pod(vals: list[dict[str, Any]], model_name: str):
        return _abshodeh_make_rows(vals, model_name, horizons, T_int, spot)[1]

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
        b0_predictions=b0_predictions,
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
            "bubble_level_bps": round(safe_float(f.get("bubble_bps"), 0.0), 4),
        },
    )
    return result.to_dict()


class AbshodehDeskEngine:
    """V3.3 Abshodeh desk runtime with clean fit/predict API."""

    def __init__(self, bundle_state: Mapping[str, Any] | None = None) -> None:
        self.bundle_state: dict[str, Any] | None = (
            dict(bundle_state) if bundle_state is not None else None
        )

    @classmethod
    def from_state(cls, bundle_state: Mapping[str, Any]) -> "AbshodehDeskEngine":
        return cls(bundle_state)

    def fit(
        self, *, bars: Any = None, offers: Any = None, news: Any = None,
        macro: Any = None, origins: Sequence[int] | None = None,
        outcomes: Any = None, desk_db: Path | str | None = None,
        ohlcv_db: Path | str | None = None,
        market_store_db: Path | str | None = None, news_db: Path | str | None = None,
        macro_db: Path | str | None = None, since_epoch: int | None = None,
        until_epoch: int | None = None, max_train_origins: int | None = None,
        **kwargs: Any,
    ) -> dict[str, Any]:
        bar_coll = _abs_resolve_fit_bars(bars, ohlcv_db, since_epoch, until_epoch)
        offer_coll = _abs_resolve_fit_offers(offers, market_store_db, since_epoch, until_epoch)
        news_items = _abs_resolve_fit_news(news, news_db, since_epoch, until_epoch)
        macro_events = _abs_resolve_fit_macro(macro, macro_db, since_epoch, until_epoch)
        db_origins, db_spots = _abs_resolve_origins_from_db(desk_db)
        db_spot_map = {int(o): float(s) for o, s in zip(db_origins, db_spots)}
        bar_main = bar_coll.get(PN_TOM)
        if origins is not None and len(origins) > 0:
            origins_arr = np.sort(np.asarray(origins, dtype=np.int64))
            spots = [
                db_spot_map[int(t)] if int(t) in db_spot_map
                else _series_close_at(bar_main, int(t))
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
            sp if math.isfinite(sp) and sp > 0 else _series_close_at(bar_main, int(t))
            for t, sp in zip(
                origins_arr,
                spots if len(spots) == len(origins_arr) else [float("nan")] * len(origins_arr),
            )
        ], dtype=np.float64)
        spots_arr = np.where(np.isfinite(spots_arr) & (spots_arr > 0), spots_arr, 0.0)
        Y = _abs_resolve_outcomes(outcomes, origins_arr, bar_coll, desk_db=desk_db, until_epoch=until_epoch)
        state = _fit_abshodeh_state(
            origins_arr, spots_arr, Y, bar_coll, offer_coll, news_items,
            macro_events, desk_db=str(desk_db) if desk_db is not None else None,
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
            raise ValueError("AbshodehDeskEngine has no fitted bundle_state")
        return _predict_abshodeh(int(T), state, live_data or {}, desk_conn, use_llm=bool(use_llm), **kwargs)

    def build_pod_features(self, T: int, live_data: Mapping[str, Any] | None = None,
                           bundle_state: Mapping[str, Any] | None = None) -> dict[str, Any]:
        state = bundle_state if bundle_state is not None else self.bundle_state
        if state is None:
            raise ValueError("AbshodehDeskEngine has no fitted bundle_state")
        return _abshodeh_pod_features(int(T), state, live_data or {})


def fit(**kwargs: Any) -> dict[str, Any]:
    return AbshodehDeskEngine().fit(**kwargs)


def predict_origin(
    T: int, bundle_state: Mapping[str, Any], live_data: Mapping[str, Any] | None,
    desk_conn: sqlite3.Connection | None = None, *, use_llm: bool = False, **kwargs: Any,
) -> dict[str, Any]:
    return AbshodehDeskEngine(bundle_state).predict_origin(
        T, bundle_state, live_data, desk_conn, use_llm=use_llm, **kwargs
    )
