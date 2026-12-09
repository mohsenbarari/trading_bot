"""Isolated Herat Dollar Rise/Fall Pattern Lab, Enhanced TA V2, and Joint V4 Eval.

Discovers and benchmarks causal Herat Dollar (USD_HERAT) rise/fall patterns
using all 4 Herat submarkets (HERAT_PAPER_TOMORROW, HERAT_PAPER_TODAY,
HERAT_CASH, HERAT_TRADES), buy/sell order-flow ratios, Tether (USDT_IRT)
lead-lag and overnight/Friday gaps, gold parity context, Tehran time/weekday
effects, and an upgraded multi-timeframe TA Engine V2 (5m + 15m/1h/4h/1d
confluence, PDH/PDL/PDC, session VWAP, BB/Keltner Squeeze, round-number magnets
& sweeps, Kaufman efficiency, and causal 3-state HMM).

All statistics, pattern thresholds, pattern scores, scalers, models, and
session-split combiners are strictly fitted pre-cutoff (``maturity <= val_end``)
and evaluated out-of-sample on the frozen 10-day window
(``1795874400 < bar_epoch <= 1796738400``).  Never touches live estimators,
``bubble_lab_shadow.py``, ``ta_lab_*.py``, ``ml-venv``, or ``.env``.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
import json
import math
from pathlib import Path
import time
from typing import Any, Callable, Mapping, Sequence

import numpy as np

from core.market_intelligence.bubble_lab_calendar import (
    BPS,
    TEHRAN_TZ,
    nonoverlapping_indices,
)
from core.market_intelligence.bubble_lab_models import _solve_shrunk_mae_weights
from core.market_intelligence.bubble_ta_finetune_v2 import (
    compute_causal_clock_prior,
    fit_lightgbm_l1,
)
from core.market_intelligence.offer_rent_time_v2 import _fit_shrinkage
from core.market_intelligence.ta_lab_ai import CausalRegimeHMM
from core.market_intelligence.ta_lab_data import (
    AssetBars,
    OUNCE_TO_MESGHAL_705,
    load_asset_bars,
)
from core.market_intelligence.ta_lab_indicators import (
    _causal_roll_max,
    _causal_roll_mean,
    _causal_roll_min,
    _causal_roll_std,
    _causal_roll_sum,
    _ema,
    compute_atr14,
    compute_causal_structure,
    compute_ta_features,
)

DEFAULT_OHLCV_DB = Path(
    "/srv/trading-bot/production-data/market-pipeline/snapshots/herat-abshodeh-ohlcv.sqlite3"
)
DEFAULT_DATA_DIR = Path(
    "/srv/trading-bot/market-data/research-models/bubble-pattern-lab/data"
)
DEFAULT_TAIL_DIR = Path(
    "/srv/trading-bot/market-data/research-models/bubble-pattern-lab-shadow/tail_cache"
)
DEFAULT_V2_OUTPUT_DIR = Path(
    "/srv/trading-bot/market-data/research-models/bubble-pattern-lab/offer-rent-time-v2-10d"
)
DEFAULT_V3_OUTPUT_DIR = Path(
    "/srv/trading-bot/market-data/research-models/bubble-pattern-lab/offer-rent-time-v3-gpu-10d"
)
DEFAULT_OUTPUT_DIR = Path(
    "/srv/trading-bot/market-data/research-models/herat-pattern-ta-v2-10d"
)

DEFAULT_CUTOFF_EPOCH = 1795874400
DEFAULT_LAST_BAR_EPOCH = 1796738400
DEFAULT_EMBARGO_SECONDS = 86_400
SEQ_LEN_HERAT = 128

HALF_LIFE_DAYS = 30.0
PRIOR_WEIGHT = 100.0
TEHRAN_OFFSET_SECONDS = 3 * 3600 + 30 * 60
SECONDS_PER_DAY = 86_400

HERAT_HORIZONS: tuple[str, ...] = ("30m", "60m", "240m", "12h")
HERAT_HORIZON_SECONDS: dict[str, int] = {
    "30m": 1800,
    "60m": 3600,
    "240m": 14400,
    "12h": 43200,
}
HERAT_HORIZON_MAX_SLIP: dict[str, int] = {
    "30m": 1800,
    "60m": 1800,
    "240m": 7200,
    "12h": 21600,
}

HERAT_SERIES: tuple[str, ...] = (
    "HERAT_PAPER_TOMORROW",
    "HERAT_CASH",
    "HERAT_PAPER_TODAY",
    "HERAT_TRADES",
    "USDT_IRT",
    "XAUUSD",
    "ABSHODEH_PAPER_TOMORROW",
)

HERAT_GPU_MODELS: tuple[str, ...] = (
    "herat_chronos2_gpu",
    "herat_conv_transformer_gpu",
)

HERAT_MODEL_ORDER: tuple[str, ...] = (
    "herat_v2_super_ensemble",
    "herat_patterns_plus_ta_v2_linear",
    "herat_patterns_plus_ta_v2_lgbm",
    "herat_patterns_only",
    "ta_v2_only",
    "herat_conv_transformer_gpu",
    "herat_chronos2_gpu",
    "ta_v1_baseline",
    "zero_return",
)

HERAT_MODEL_LABELS_FA: dict[str, str] = {
    "herat_v2_super_ensemble": "ابراجماع هرات V2 (CPU+GPU+الگوها)",
    "herat_patterns_plus_ta_v2_linear": "الگوهای هرات + تکنیکال V2 (خطی Huber)",
    "herat_patterns_plus_ta_v2_lgbm": "الگوهای هرات + تکنیکال V2 (LightGBM)",
    "herat_patterns_only": "فقط الگوهای هرات (ساختار+جریان+تتر+ساعت)",
    "ta_v2_only": "فقط تکنیکال V2 (چندتایم‌فریمی+VWAP+Squeeze)",
    "herat_conv_transformer_gpu": "ترنسفورمر چندمقیاسی هرات (GPU ۵سید)",
    "herat_chronos2_gpu": "Chronos-2 چندمتغیره هرات (GPU)",
    "ta_v1_baseline": "موتور تکنیکال فعلی (TA V1 Base)",
    "zero_return": "بیس‌لاین بازده صفر (Zero Return)",
    "joint_v4_herat_ta_v2_full": "Joint V4 Pure (هرات V2+TA V2+ساعت، بدون حباب V2)",
    "joint_v4_herat_ta_v2_cpu": "Joint V4 Upgrade (Joint V2 + بهبود هرات V2)",
    "joint_v2_meta": "قهرمان فعلی (Joint V2 Meta · حباب + تکنیکال قدیمی)",
    "joint_v4_replace_herat": "Joint V4 (حباب + جایگزینی هرات جدید به‌جای تکنیکال قدیمی)",
    "joint_v4_plus_herat": "Joint V4 (حباب + تکنیکال قدیمی + هرات جدید با هم)",
    "joint_v4_with_rent_ml": "Joint V4 Full (حباب + رانت ML + تکنیکال + هرات جدید)",
    "bubble_v2_ta_v1": "حباب V2 + تکنیکال قدیمی",
    "bubble_v2_herat_v2": "حباب V2 + هرات جدید (الگوها + TA V2)",
    "ta_only_v1": "فقط تکنیکال قدیمی",
    "herat_v2_only": "فقط هرات جدید (بدون حباب)",
    "bubble_v2_only": "فقط حباب V2",
}

HERAT_MODEL_KINDS: dict[str, str] = {
    "herat_v2_super_ensemble": "combined",
    "herat_patterns_plus_ta_v2_linear": "combined",
    "herat_patterns_plus_ta_v2_lgbm": "combined",
    "herat_patterns_only": "domain",
    "ta_v2_only": "ta",
    "herat_conv_transformer_gpu": "gpu",
    "herat_chronos2_gpu": "gpu",
    "ta_v1_baseline": "baseline",
    "zero_return": "baseline",
}

HERAT_SERIES_COLORS: dict[str, str] = {
    "actual": "#f8fafc",
    "herat_v2_super_ensemble": "#22d3ee",
    "herat_patterns_plus_ta_v2_linear": "#f472b6",
    "herat_patterns_plus_ta_v2_lgbm": "#38bdf8",
    "herat_patterns_only": "#f59e0b",
    "ta_v2_only": "#a3e635",
    "herat_conv_transformer_gpu": "#fb7185",
    "herat_chronos2_gpu": "#10b981",
    "ta_v1_baseline": "#94a3b8",
    "zero_return": "#64748b",
}

EPS = 1e-12


HERAT_TIMEFRAME_SECONDS: dict[str, int] = {
    "5m": 300,
    "15m": 900,
    "1h": 3600,
    "4h": 14400,
}


def shift_bars_to_close_epoch(bars: AssetBars, tf_seconds: int) -> AssetBars:
    """Shift bar timestamps from bucket-start to exact bucket-close epoch."""

    if bars.n_bars == 0 or int(tf_seconds) == 0:
        return bars
    return AssetBars(
        asset=bars.asset,
        timeframe=bars.timeframe,
        bar_epoch=np.asarray(bars.bar_epoch, dtype=np.int64) + int(tf_seconds),
        open=bars.open,
        high=bars.high,
        low=bars.low,
        close=bars.close,
        tick_count=bars.tick_count,
        trade_count=bars.trade_count,
        buy_count=bars.buy_count,
        sell_count=bars.sell_count,
    )


def _as_float(arr: Any) -> np.ndarray:
    return np.nan_to_num(np.asarray(arr, dtype=np.float64), nan=0.0, posinf=0.0, neginf=0.0)


def _zscore_causal(values: np.ndarray, window: int) -> np.ndarray:
    x = _as_float(values)
    mean = _causal_roll_mean(x, window)
    std = _causal_roll_std(x, window)
    return np.clip((x - mean) / (std + EPS), -8.0, 8.0)


def _rolling_slope_bps(values: np.ndarray, lag: int) -> np.ndarray:
    x = np.asarray(values, dtype=np.float64)
    out = np.zeros_like(x)
    if x.size > lag:
        ok = np.isfinite(x[lag:]) & np.isfinite(x[:-lag]) & (x[:-lag] > 0.0) & (x[lag:] > 0.0)
        diff = np.zeros(x.size - lag, dtype=np.float64)
        diff[ok] = BPS * np.log(x[lag:][ok] / x[:-lag][ok])
        out[lag:] = diff
    return np.nan_to_num(out, nan=0.0, posinf=0.0, neginf=0.0)


def _tehran_calendar(epochs: np.ndarray) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
    """Return ``(day_index, hour_float, weekday_py, jalali_day_approx)`` strictly locally."""

    local = np.asarray(epochs, dtype=np.int64) + TEHRAN_OFFSET_SECONDS
    day_idx = np.floor_divide(local, SECONDS_PER_DAY)
    sec_in_day = np.mod(local, SECONDS_PER_DAY)
    hour_float = sec_in_day.astype(np.float64) / 3600.0
    # 1970-01-01 was Thursday (Python Mon=0 .. Sun=6 -> 3)
    weekday = np.mod(day_idx + 3, 7).astype(np.int64)
    # Periodic 30-day cycle matching Iranian month rhythm cleanly without per-row datetime overhead
    jalali_day = np.mod(day_idx + 11, 30).astype(np.int64)
    return day_idx, hour_float, weekday, jalali_day


def _asof_join_index(
    target_epochs: np.ndarray,
    companion_epochs: np.ndarray,
    *,
    max_staleness_seconds: int,
) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Causal as-of lookup (``companion.bar_epoch <= target``)."""

    t = np.asarray(target_epochs, dtype=np.int64)
    c = np.asarray(companion_epochs, dtype=np.int64)
    n = t.size
    if n == 0 or c.size == 0:
        return (
            np.full(n, -1, dtype=np.int64),
            np.zeros(n, dtype=bool),
            np.full(n, 9999.0, dtype=np.float64),
        )
    idx = np.searchsorted(c, t, side="right") - 1
    safe = np.clip(idx, 0, c.size - 1)
    age_sec = np.where(idx >= 0, (t - c[safe]).astype(np.float64), float(max_staleness_seconds + 1))
    fresh = (idx >= 0) & (age_sec <= float(max_staleness_seconds))
    age_min = np.where(fresh, age_sec / 60.0, float(max_staleness_seconds) / 60.0)
    return np.where(fresh, safe, -1), fresh, age_min


def _causal_timewindow_flow(
    target_epochs: np.ndarray,
    companion: AssetBars,
    windows_seconds: Sequence[int] = (900, 3600, 14400),
) -> dict[str, np.ndarray]:
    """Compute strictly causal buy/sell/trade sums inside trailing time windows ``(T-W, T]``."""

    t = np.asarray(target_epochs, dtype=np.int64)
    n = t.size
    c = np.asarray(companion.bar_epoch, dtype=np.int64)
    out: dict[str, np.ndarray] = {}
    if n == 0 or c.size == 0:
        for w in windows_seconds:
            out[f"buy_{w}"] = np.zeros(n, dtype=np.float64)
            out[f"sell_{w}"] = np.zeros(n, dtype=np.float64)
            out[f"trade_{w}"] = np.zeros(n, dtype=np.float64)
        return out

    cum_b = np.concatenate([[0.0], np.cumsum(_as_float(companion.buy_count))])
    cum_s = np.concatenate([[0.0], np.cumsum(_as_float(companion.sell_count))])
    cum_t = np.concatenate([[0.0], np.cumsum(_as_float(companion.trade_count))])
    end_pos = np.searchsorted(c, t, side="right")
    for w in windows_seconds:
        start_pos = np.searchsorted(c, t - int(w), side="right")
        out[f"buy_{w}"] = np.maximum(cum_b[end_pos] - cum_b[start_pos], 0.0)
        out[f"sell_{w}"] = np.maximum(cum_s[end_pos] - cum_s[start_pos], 0.0)
        out[f"trade_{w}"] = np.maximum(cum_t[end_pos] - cum_t[start_pos], 0.0)
    return out


def _asof_log_returns(
    target_epochs: np.ndarray,
    companion: AssetBars,
    lags_seconds: Sequence[int] = (900, 3600, 14400, 43200),
    *,
    max_staleness_seconds: int = 24 * 3600,
) -> dict[int, np.ndarray]:
    """Causal return of ``companion`` between ``asof(T - lag)`` and ``asof(T)`` in bps."""

    t = np.asarray(target_epochs, dtype=np.int64)
    c = np.asarray(companion.bar_epoch, dtype=np.int64)
    px = np.asarray(companion.close, dtype=np.float64)
    idx_now, fresh_now, _ = _asof_join_index(t, c, max_staleness_seconds=max_staleness_seconds)
    out: dict[int, np.ndarray] = {}
    if t.size == 0 or c.size == 0:
        for lag in lags_seconds:
            out[int(lag)] = np.zeros(t.size, dtype=np.float64)
        return out

    px_now = np.where(idx_now >= 0, px[np.clip(idx_now, 0, c.size - 1)], np.nan)
    for lag in lags_seconds:
        idx_prev, fresh_prev, _ = _asof_join_index(
            t - int(lag), c, max_staleness_seconds=max_staleness_seconds + int(lag)
        )
        px_prev = np.where(idx_prev >= 0, px[np.clip(idx_prev, 0, c.size - 1)], np.nan)
        usable = fresh_now & fresh_prev & np.isfinite(px_now) & np.isfinite(px_prev) & (px_now > 0.0) & (px_prev > 0.0)
        ret = np.zeros(t.size, dtype=np.float64)
        if usable.any():
            ret[usable] = BPS * np.log(px_now[usable] / px_prev[usable])
        out[int(lag)] = np.nan_to_num(ret, nan=0.0, posinf=0.0, neginf=0.0)
    return out


@dataclass
class HeratTargetHorizon:
    horizon: str
    seconds: int
    target_bps: np.ndarray
    target_price: np.ndarray
    target_epoch: np.ndarray
    maturity_epoch: np.ndarray
    crosses_overnight: np.ndarray


def build_herat_targets(
    bars: AssetBars,
    horizons: Sequence[str] = HERAT_HORIZONS,
) -> dict[str, HeratTargetHorizon]:
    """Forward log-return targets anchored strictly to real observed bars."""

    ep = np.asarray(bars.bar_epoch, dtype=np.int64)
    cl = np.asarray(bars.close, dtype=np.float64)
    day_idx, _hr, _wd, _jd = _tehran_calendar(ep)
    n = ep.size
    out: dict[str, HeratTargetHorizon] = {}
    for h in horizons:
        sec = int(HERAT_HORIZON_SECONDS[h])
        max_slip = int(HERAT_HORIZON_MAX_SLIP[h])
        target_bps = np.full(n, np.nan, dtype=np.float64)
        target_price = np.full(n, np.nan, dtype=np.float64)
        target_epoch = np.full(n, -1, dtype=np.int64)
        maturity_epoch = np.full(n, -1, dtype=np.int64)
        crosses_ov = np.zeros(n, dtype=bool)
        if n > 0:
            j = np.searchsorted(ep, ep + sec, side="left")
            in_bounds = j < n
            safe_j = np.clip(j, 0, n - 1)
            slip = ep[safe_j] - (ep + sec)
            ok = (
                in_bounds
                & (slip >= 0)
                & (slip <= max_slip)
                & np.isfinite(cl)
                & np.isfinite(cl[safe_j])
                & (cl > 0.0)
                & (cl[safe_j] > 0.0)
            )
            target_price[ok] = cl[safe_j][ok]
            target_bps[ok] = BPS * np.log(cl[safe_j][ok] / cl[ok])
            target_epoch[ok] = ep[safe_j][ok]
            maturity_epoch[ok] = ep[safe_j][ok]
            crosses_ov[ok] = (day_idx[safe_j][ok] != day_idx[ok]) | (
                (ep[safe_j][ok] - ep[ok]) > (sec + 3600)
            )
        out[h] = HeratTargetHorizon(
            horizon=h,
            seconds=sec,
            target_bps=target_bps,
            target_price=target_price,
            target_epoch=target_epoch,
            maturity_epoch=maturity_epoch,
            crosses_overnight=crosses_ov,
        )
    return out


def _add_flow_features(
    prefix: str,
    flow: Mapping[str, np.ndarray],
    n: int,
    cols: dict[str, np.ndarray],
) -> None:
    """Add buy/sell ratios, imbalances, and surge z-scores for one submarket."""

    for w_sec, w_lbl in ((900, "15m"), (3600, "1h"), (14400, "4h")):
        b = flow[f"buy_{w_sec}"]
        s = flow[f"sell_{w_sec}"]
        tot = b + s + 1.0
        imb = (b - s) / tot
        log_ratio = np.log((b + 1.0) / (s + 1.0))
        cols[f"{prefix}_bs_imb_{w_lbl}"] = imb
        cols[f"{prefix}_log_bs_ratio_{w_lbl}"] = np.clip(log_ratio, -4.0, 4.0)
        cols[f"{prefix}_log_sb_ratio_{w_lbl}"] = np.clip(-log_ratio, -4.0, 4.0)

    b1h = flow["buy_3600"]
    s1h = flow["sell_3600"]
    cols[f"{prefix}_buy_surge_z"] = _zscore_causal(np.log1p(b1h), 96)
    cols[f"{prefix}_sell_surge_z"] = _zscore_causal(np.log1p(s1h), 96)
    cols[f"{prefix}_cvd_1h_z"] = _zscore_causal(b1h - s1h, 96)
    cols[f"{prefix}_cvd_4h_z"] = _zscore_causal(flow["buy_14400"] - flow["sell_14400"], 192)
    cols[f"{prefix}_total_flow_z"] = _zscore_causal(np.log1p(b1h + s1h), 96)


def compute_herat_domain_features(
    bars_5m: Mapping[str, AssetBars],
    *,
    targets: Mapping[str, HeratTargetHorizon] | None = None,
) -> tuple[list[str], np.ndarray, dict[str, Any]]:
    """Build strictly causal Herat Domain features on ``HERAT_PAPER_TOMORROW`` 5m bars."""

    tom = bars_5m["HERAT_PAPER_TOMORROW"]
    n = tom.n_bars
    cols: dict[str, np.ndarray] = {}
    if n == 0:
        return [], np.zeros((0, 0), dtype=np.float64), {}

    ep = np.asarray(tom.bar_epoch, dtype=np.int64)
    tom_close = np.asarray(tom.close, dtype=np.float64)
    day_idx, hour_f, weekday, jalali_day = _tehran_calendar(ep)

    # Own returns
    tom_ret_1 = _rolling_slope_bps(tom_close, 1)
    tom_ret_3 = _rolling_slope_bps(tom_close, 3)
    tom_ret_12 = _rolling_slope_bps(tom_close, 12)
    tom_ret_48 = _rolling_slope_bps(tom_close, 48)
    tom_ret_144 = _rolling_slope_bps(tom_close, 144)
    cols["herat_ret_5m_bps"] = tom_ret_1
    cols["herat_ret_15m_bps"] = tom_ret_3
    cols["herat_ret_1h_bps"] = tom_ret_12
    cols["herat_ret_4h_bps"] = tom_ret_48
    cols["herat_ret_12h_bps"] = tom_ret_144

    # Bar gap & overnight flags
    gap_sec = np.zeros(n, dtype=np.float64)
    if n > 1:
        gap_sec[1:] = np.maximum(ep[1:] - ep[:-1], 0).astype(np.float64)
    cols["log_bar_gap_min"] = np.log1p(gap_sec / 60.0)
    cols["is_post_gap_30m"] = (gap_sec >= 1800.0).astype(np.float64)
    cols["is_post_overnight_gap"] = (gap_sec >= 3600.0 * 4).astype(np.float64)

    # 1) Term Structure: Tomorrow / Today / Cash / Trades
    cash = bars_5m.get("HERAT_CASH")
    today = bars_5m.get("HERAT_PAPER_TODAY")
    trades = bars_5m.get("HERAT_TRADES")

    if cash is not None and cash.n_bars > 0:
        c_idx, c_fresh, c_age = _asof_join_index(ep, cash.bar_epoch, max_staleness_seconds=18 * 3600)
        c_px = np.where(c_idx >= 0, cash.close[np.clip(c_idx, 0, cash.n_bars - 1)], tom_close)
        tom_cash_bps = np.where(c_fresh & (c_px > 0), BPS * np.log(tom_close / np.maximum(c_px, EPS)), 0.0)
        cols["herat_tom_minus_cash_bps"] = tom_cash_bps
        cols["herat_tom_minus_cash_z48"] = _zscore_causal(tom_cash_bps, 48)
        cols["herat_tom_minus_cash_z240"] = _zscore_causal(tom_cash_bps, 240)
        chg6 = np.zeros(n, dtype=np.float64)
        chg24 = np.zeros(n, dtype=np.float64)
        if n > 6:
            chg6[6:] = tom_cash_bps[6:] - tom_cash_bps[:-6]
        if n > 24:
            chg24[24:] = tom_cash_bps[24:] - tom_cash_bps[:-24]
        cols["herat_tom_minus_cash_chg6"] = chg6
        cols["herat_tom_minus_cash_chg24"] = chg24
        cols["cash_is_fresh"] = c_fresh.astype(np.float64)
        cols["cash_staleness_logmin"] = np.log1p(c_age)
    else:
        for k in (
            "herat_tom_minus_cash_bps",
            "herat_tom_minus_cash_z48",
            "herat_tom_minus_cash_z240",
            "herat_tom_minus_cash_chg6",
            "herat_tom_minus_cash_chg24",
            "cash_is_fresh",
            "cash_staleness_logmin",
        ):
            cols[k] = np.zeros(n, dtype=np.float64)

    if today is not None and today.n_bars > 0:
        d_idx, d_fresh, d_age = _asof_join_index(ep, today.bar_epoch, max_staleness_seconds=18 * 3600)
        d_px = np.where(d_idx >= 0, today.close[np.clip(d_idx, 0, today.n_bars - 1)], tom_close)
        tom_today_bps = np.where(d_fresh & (d_px > 0), BPS * np.log(tom_close / np.maximum(d_px, EPS)), 0.0)
        cols["herat_tom_minus_today_bps"] = tom_today_bps
        cols["herat_tom_minus_today_z48"] = _zscore_causal(tom_today_bps, 48)
        dchg6 = np.zeros(n, dtype=np.float64)
        if n > 6:
            dchg6[6:] = tom_today_bps[6:] - tom_today_bps[:-6]
        cols["herat_tom_minus_today_chg6"] = dchg6
        cols["today_is_fresh"] = d_fresh.astype(np.float64)
        if cash is not None and cash.n_bars > 0:
            today_cash_bps = np.where(
                d_fresh & cols["cash_is_fresh"].astype(bool) & (d_px > 0) & (c_px > 0),
                BPS * np.log(np.maximum(d_px, EPS) / np.maximum(c_px, EPS)),
                0.0,
            )
        else:
            today_cash_bps = np.zeros(n, dtype=np.float64)
        cols["herat_today_minus_cash_bps"] = today_cash_bps
    else:
        for k in (
            "herat_tom_minus_today_bps",
            "herat_tom_minus_today_z48",
            "herat_tom_minus_today_chg6",
            "today_is_fresh",
            "herat_today_minus_cash_bps",
        ):
            cols[k] = np.zeros(n, dtype=np.float64)

    if trades is not None and trades.n_bars > 0:
        tr_idx, tr_fresh, _ = _asof_join_index(ep, trades.bar_epoch, max_staleness_seconds=4 * 3600)
        tr_px = np.where(tr_idx >= 0, trades.close[np.clip(tr_idx, 0, trades.n_bars - 1)], tom_close)
        tr_spread = np.where(tr_fresh & (tr_px > 0), BPS * np.log(np.maximum(tr_px, EPS) / tom_close), 0.0)
        cols["herat_trades_minus_tom_bps"] = tr_spread
        cols["herat_trades_minus_tom_ma12"] = _causal_roll_mean(tr_spread, 12)
        tr_flow = _causal_timewindow_flow(ep, trades, (900, 3600, 14400))
        tr_cnt_15m = tr_flow["trade_900"]
        tr_cnt_1h = tr_flow["trade_3600"]
        cols["herat_trades_activity_z"] = _zscore_causal(np.log1p(tr_cnt_1h), 96)
        cols["herat_trades_burst_ratio"] = np.clip(
            tr_cnt_15m / (tr_cnt_1h / 4.0 + 1.0), 0.0, 6.0
        )
        cols["trades_is_fresh"] = tr_fresh.astype(np.float64)
    else:
        for k in (
            "herat_trades_minus_tom_bps",
            "herat_trades_minus_tom_ma12",
            "herat_trades_activity_z",
            "herat_trades_burst_ratio",
            "trades_is_fresh",
        ):
            cols[k] = np.zeros(n, dtype=np.float64)

    # 2) Buy/Sell & Sell/Buy Order Flow across all 3 Herat submarkets
    tom_flow = _causal_timewindow_flow(ep, tom, (900, 3600, 14400))
    _add_flow_features("tom", tom_flow, n, cols)
    if cash is not None and cash.n_bars > 0:
        cash_flow = _causal_timewindow_flow(ep, cash, (900, 3600, 14400))
    else:
        cash_flow = {f"{p}_{w}": np.zeros(n, dtype=np.float64) for p in ("buy", "sell", "trade") for w in (900, 3600, 14400)}
    _add_flow_features("cash", cash_flow, n, cols)
    if today is not None and today.n_bars > 0:
        today_flow = _causal_timewindow_flow(ep, today, (900, 3600, 14400))
    else:
        today_flow = {f"{p}_{w}": np.zeros(n, dtype=np.float64) for p in ("buy", "sell", "trade") for w in (900, 3600, 14400)}
    _add_flow_features("today", today_flow, n, cols)

    tot_b1h = tom_flow["buy_3600"] + cash_flow["buy_3600"] + today_flow["buy_3600"]
    tot_s1h = tom_flow["sell_3600"] + cash_flow["sell_3600"] + today_flow["sell_3600"]
    cols["herat_all3_bs_imb_1h"] = (tot_b1h - tot_s1h) / (tot_b1h + tot_s1h + 1.0)
    cols["herat_all3_log_bs_1h"] = np.clip(np.log((tot_b1h + 1.0) / (tot_s1h + 1.0)), -4.0, 4.0)
    cols["herat_tom_vs_cash_flow_div_1h"] = cols["tom_bs_imb_1h"] - cols["cash_bs_imb_1h"]
    cols["herat_tom_vs_today_flow_div_1h"] = cols["tom_bs_imb_1h"] - cols["today_bs_imb_1h"]
    cols["herat_flow_vs_price_div_1h"] = cols["tom_cvd_1h_z"] - _zscore_causal(tom_ret_12, 48)

    # 3) Tether (USDT_IRT) Lead-Lag & Overnight/Friday Catch-up Gap
    usdt = bars_5m.get("USDT_IRT")
    if usdt is not None and usdt.n_bars > 0:
        u_idx, u_fresh, u_age = _asof_join_index(ep, usdt.bar_epoch, max_staleness_seconds=12 * 3600)
        u_px = np.where(u_idx >= 0, usdt.close[np.clip(u_idx, 0, usdt.n_bars - 1)], tom_close)
        u_spread = np.where(u_fresh & (u_px > 0), BPS * np.log(np.maximum(u_px, EPS) / tom_close), 0.0)
        cols["usdt_herat_spread_bps"] = u_spread
        cols["usdt_herat_spread_z48"] = _zscore_causal(u_spread, 48)
        cols["usdt_herat_spread_z240"] = _zscore_causal(u_spread, 240)
        uchg6 = np.zeros(n, dtype=np.float64)
        uchg24 = np.zeros(n, dtype=np.float64)
        if n > 6:
            uchg6[6:] = u_spread[6:] - u_spread[:-6]
        if n > 24:
            uchg24[24:] = u_spread[24:] - u_spread[:-24]
        cols["usdt_herat_spread_chg6"] = uchg6
        cols["usdt_herat_spread_chg24"] = uchg24
        u_rets = _asof_log_returns(ep, usdt, (900, 3600, 14400, 43200))
        cols["usdt_ret_15m_bps"] = u_rets[900]
        cols["usdt_ret_1h_bps"] = u_rets[3600]
        cols["usdt_ret_4h_bps"] = u_rets[14400]
        cols["usdt_ret_12h_bps"] = u_rets[43200]
        cols["usdt_lead_diff_15m"] = u_rets[900] - tom_ret_3
        cols["usdt_lead_diff_1h"] = u_rets[3600] - tom_ret_12
        cols["usdt_lead_diff_4h"] = u_rets[14400] - tom_ret_48
        # Decayed overnight/pause Tether catch-up gap (strictly causal bar-by-bar)
        ov_gap = np.zeros(n, dtype=np.float64)
        last_gap_val = 0.0
        last_gap_ep = -1
        for i in range(1, n):
            if gap_sec[i] >= 1800.0 and u_fresh[i] and u_fresh[i - 1] and u_px[i - 1] > 0.0 and tom_close[i - 1] > 0.0:
                u_move = BPS * math.log(max(float(u_px[i]), EPS) / max(float(u_px[i - 1]), EPS))
                h_move = BPS * math.log(max(float(tom_close[i]), EPS) / max(float(tom_close[i - 1]), EPS))
                last_gap_val = u_move - h_move
                last_gap_ep = int(ep[i])
            if last_gap_ep >= 0:
                dt = max(int(ep[i]) - last_gap_ep, 0)
                if dt <= 4 * 3600:
                    ov_gap[i] = last_gap_val * math.exp(-dt / 3600.0)
        cols["usdt_overnight_gap_bps"] = ov_gap
        cols["usdt_is_fresh"] = u_fresh.astype(np.float64)
    else:
        for k in (
            "usdt_herat_spread_bps",
            "usdt_herat_spread_z48",
            "usdt_herat_spread_z240",
            "usdt_herat_spread_chg6",
            "usdt_herat_spread_chg24",
            "usdt_ret_15m_bps",
            "usdt_ret_1h_bps",
            "usdt_ret_4h_bps",
            "usdt_ret_12h_bps",
            "usdt_lead_diff_15m",
            "usdt_lead_diff_1h",
            "usdt_lead_diff_4h",
            "usdt_overnight_gap_bps",
            "usdt_is_fresh",
        ):
            cols[k] = np.zeros(n, dtype=np.float64)

    # 4) Cross-market Gold Parity (Abshodeh * XAU implied bubble & returns)
    xau = bars_5m.get("XAUUSD")
    absh = bars_5m.get("ABSHODEH_PAPER_TOMORROW")
    if xau is not None and xau.n_bars > 0 and absh is not None and absh.n_bars > 0:
        x_idx, x_fresh, _ = _asof_join_index(ep, xau.bar_epoch, max_staleness_seconds=72 * 3600)
        a_idx, a_fresh, _ = _asof_join_index(ep, absh.bar_epoch, max_staleness_seconds=18 * 3600)
        x_px = np.where(x_idx >= 0, xau.close[np.clip(x_idx, 0, xau.n_bars - 1)], np.nan)
        a_px = np.where(a_idx >= 0, absh.close[np.clip(a_idx, 0, absh.n_bars - 1)], np.nan)
        usable = x_fresh & a_fresh & np.isfinite(x_px) & np.isfinite(a_px) & (x_px > 0) & (a_px > 0)
        bubble = np.zeros(n, dtype=np.float64)
        implied_herat = np.where(usable, (a_px * OUNCE_TO_MESGHAL_705) / np.maximum(x_px, EPS), tom_close)
        bubble[usable] = BPS * np.log(np.maximum(implied_herat[usable], EPS) / tom_close[usable])
        cols["gold_implied_herat_bubble_bps"] = bubble
        cols["gold_bubble_z48"] = _zscore_causal(bubble, 48)
        x_rets = _asof_log_returns(ep, xau, (3600, 14400))
        a_rets = _asof_log_returns(ep, absh, (3600, 14400))
        cols["xau_ret_1h_bps"] = x_rets[3600]
        cols["xau_ret_4h_bps"] = x_rets[14400]
        cols["absh_ret_1h_bps"] = a_rets[3600]
        cols["absh_ret_4h_bps"] = a_rets[14400]
        cols["absh_minus_herat_ret_1h"] = a_rets[3600] - tom_ret_12
        a_flow = _causal_timewindow_flow(ep, absh, (3600,))
        cols["absh_bs_imb_1h"] = (a_flow["buy_3600"] - a_flow["sell_3600"]) / (
            a_flow["buy_3600"] + a_flow["sell_3600"] + 1.0
        )
    else:
        for k in (
            "gold_implied_herat_bubble_bps",
            "gold_bubble_z48",
            "xau_ret_1h_bps",
            "xau_ret_4h_bps",
            "absh_ret_1h_bps",
            "absh_ret_4h_bps",
            "absh_minus_herat_ret_1h",
            "absh_bs_imb_1h",
        ):
            cols[k] = np.zeros(n, dtype=np.float64)

    # 5) Time, Session & Causal Tehran Clock Priors
    h_angle = 2.0 * np.pi * hour_f / 24.0
    w_angle = 2.0 * np.pi * weekday.astype(np.float64) / 7.0
    j_angle = 2.0 * np.pi * jalali_day.astype(np.float64) / 30.0
    cols["tehran_hour_sin"] = np.sin(h_angle)
    cols["tehran_hour_cos"] = np.cos(h_angle)
    cols["tehran_weekday_sin"] = np.sin(w_angle)
    cols["tehran_weekday_cos"] = np.cos(w_angle)
    cols["jalali_day_sin"] = np.sin(j_angle)
    cols["jalali_day_cos"] = np.cos(j_angle)
    cols["sess_morning_open"] = ((hour_f >= 9.0) & (hour_f < 11.0)).astype(np.float64)
    cols["sess_midday"] = ((hour_f >= 11.0) & (hour_f < 14.5)).astype(np.float64)
    cols["sess_afternoon"] = ((hour_f >= 14.5) & (hour_f < 18.0)).astype(np.float64)
    cols["sess_poshtkhati"] = ((hour_f >= 18.0) & (hour_f < 23.0)).astype(np.float64)
    cols["is_saturday"] = (weekday == 5).astype(np.float64)
    cols["is_thursday"] = (weekday == 3).astype(np.float64)
    cols["is_friday"] = (weekday == 4).astype(np.float64)

    if targets is not None:
        for h_key in HERAT_HORIZONS:
            if h_key in targets:
                th = targets[h_key]
                mat = np.where(th.maturity_epoch > 0, th.maturity_epoch, np.iinfo(np.int64).max)
                cols[f"herat_clock_prior_{h_key}"] = compute_causal_clock_prior(
                    ep,
                    _as_float(th.target_bps),
                    mat,
                    half_life_days=float(HALF_LIFE_DAYS),
                    prior_weight=float(PRIOR_WEIGHT),
                )

    names = list(cols.keys())
    mat_out = np.column_stack([_as_float(cols[k]) for k in names])
    return names, mat_out, {
        "hour_float": hour_f,
        "weekday": weekday,
        "jalali_day": jalali_day,
        "day_idx": day_idx,
        "gap_sec": gap_sec,
    }


def compute_upgraded_ta_v2_features(
    tom_5m: AssetBars,
    mtf_herat: Mapping[str, AssetBars],
    *,
    fit_rows: np.ndarray | None = None,
) -> tuple[list[str], np.ndarray]:
    """Compute strictly causal TA Engine V2 features on ``HERAT_PAPER_TOMORROW`` 5m bars."""

    n = tom_5m.n_bars
    if n == 0:
        return [], np.zeros((0, 0), dtype=np.float64)

    ep = np.asarray(tom_5m.bar_epoch, dtype=np.int64)
    op = np.asarray(tom_5m.open, dtype=np.float64)
    hi = np.asarray(tom_5m.high, dtype=np.float64)
    lo = np.asarray(tom_5m.low, dtype=np.float64)
    cl = np.asarray(tom_5m.close, dtype=np.float64)
    day_idx, _hr, _wd, _jd = _tehran_calendar(ep)

    cols: dict[str, np.ndarray] = {}
    # A) 5m Base TA + Structure from ta_lab_indicators (exclude raw non-stationary atr_14 price unit)
    ta_names, ta_mat = compute_ta_features(tom_5m)
    atr14 = compute_atr14(tom_5m)
    rsi14_col = ta_mat[:, ta_names.index("rsi_14")]
    st_names, st_mat, _ = compute_causal_structure(tom_5m, atr14=atr14, rsi14=rsi14_col)
    for idx, name in enumerate(ta_names):
        if name == "atr_14":
            continue
        cols[f"ta5m_{name}"] = ta_mat[:, idx]
    for idx, name in enumerate(st_names):
        cols[f"st5m_{name}"] = st_mat[:, idx]

    cols["ta5m_ema36_dist_bps"] = np.clip(BPS * (cl / np.maximum(_ema(cl, 36), EPS) - 1.0), -500.0, 500.0)
    cols["ta5m_ema144_dist_bps"] = np.clip(BPS * (cl / np.maximum(_ema(cl, 144), EPS) - 1.0), -800.0, 800.0)
    cols["ta5m_macd_1h_atr"] = np.clip((_ema(cl, 36) - _ema(cl, 144)) / np.maximum(atr14, cl * 0.0005), -8.0, 8.0)

    # B) Multi-Timeframe Confluence (strictly CLOSED 15m, 1h, 4h candles as-of joined)
    mtf_dir_votes: list[np.ndarray] = [
        np.sign(_as_float(cols["ta5m_ema_21_dist_bps"])),
        np.sign(_as_float(cols["ta5m_supertrend_dir"])),
    ]
    mtf_rsi_vals: list[np.ndarray] = [_as_float(cols["ta5m_rsi_14_centered"])]
    keep_tf_ta = (
        "ema_21_dist_bps",
        "ema_50_slope_bps",
        "rsi_14_centered",
        "macd_hist_atr",
        "adx_14",
        "supertrend_dir",
        "bb_pct_b",
    )
    keep_tf_st = ("dist_support_atr", "dist_resistance_atr", "sr_imbalance")
    for tf in ("15m", "1h", "4h"):
        tf_bars = mtf_herat.get(tf)
        if tf_bars is None or tf_bars.n_bars == 0:
            for k in keep_tf_ta + keep_tf_st:
                cols[f"ta{tf}_{k}"] = np.zeros(n, dtype=np.float64)
            continue
        tf_ta_names, tf_ta_mat = compute_ta_features(tf_bars)
        tf_atr = compute_atr14(tf_bars)
        tf_rsi = tf_ta_mat[:, tf_ta_names.index("rsi_14")]
        tf_st_names, tf_st_mat, _ = compute_causal_structure(
            tf_bars, atr14=tf_atr, rsi14=tf_rsi
        )
        # Strict causal alignment: only observe completed/latest companion bar <= target epoch
        idx, fresh, _ = _asof_join_index(ep, tf_bars.bar_epoch, max_staleness_seconds=24 * 3600)
        safe = np.clip(idx, 0, max(tf_bars.n_bars - 1, 0))
        mask = fresh & (idx >= 0)
        for k in keep_tf_ta:
            src_i = tf_ta_names.index(k)
            val = np.where(mask, tf_ta_mat[safe, src_i], 0.0)
            cols[f"ta{tf}_{k}"] = val
        for k in keep_tf_st:
            src_i = tf_st_names.index(k)
            val = np.where(mask, tf_st_mat[safe, src_i], 0.0)
            cols[f"ta{tf}_{k}"] = val
        mtf_dir_votes.append(np.sign(cols[f"ta{tf}_ema_21_dist_bps"]))
        mtf_dir_votes.append(np.sign(cols[f"ta{tf}_supertrend_dir"]))
        mtf_rsi_vals.append(cols[f"ta{tf}_rsi_14_centered"])

    cols["mtf_trend_confluence"] = np.mean(np.vstack(mtf_dir_votes), axis=0)
    cols["mtf_rsi_confluence"] = np.mean(np.vstack(mtf_rsi_vals), axis=0)

    # C) Causal Previous Tehran Day High / Low / Close (PDH / PDL / PDC) & Session VWAP
    pdh = np.full(n, np.nan, dtype=np.float64)
    pdl = np.full(n, np.nan, dtype=np.float64)
    pdc = np.full(n, np.nan, dtype=np.float64)
    vwap = np.copy(cl)
    vol_proxy = np.maximum(
        _as_float(tom_5m.buy_count) + _as_float(tom_5m.sell_count) + _as_float(tom_5m.tick_count),
        1.0,
    )
    typ_price = (hi + lo + cl) / 3.0

    cur_day = int(day_idx[0])
    cur_h, cur_l, cur_c = float(hi[0]), float(lo[0]), float(cl[0])
    prev_h = prev_l = prev_c = math.nan
    pv_sum = float(typ_price[0] * vol_proxy[0])
    v_sum = float(vol_proxy[0])
    vwap[0] = pv_sum / v_sum

    for i in range(1, n):
        d = int(day_idx[i])
        if d > cur_day:
            prev_h, prev_l, prev_c = cur_h, cur_l, cur_c
            cur_day = d
            cur_h, cur_l, cur_c = float(hi[i]), float(lo[i]), float(cl[i])
            pv_sum = float(typ_price[i] * vol_proxy[i])
            v_sum = float(vol_proxy[i])
        else:
            cur_h = max(cur_h, float(hi[i]))
            cur_l = min(cur_l, float(lo[i]))
            cur_c = float(cl[i])
            pv_sum += float(typ_price[i] * vol_proxy[i])
            v_sum += float(vol_proxy[i])
        pdh[i] = prev_h
        pdl[i] = prev_l
        pdc[i] = prev_c
        vwap[i] = pv_sum / max(v_sum, EPS)

    atr_safe = np.maximum(atr14, cl * 0.0005)
    has_pd = np.isfinite(pdh) & np.isfinite(pdl) & np.isfinite(pdc) & (pdh > pdl)
    cols["dist_pdh_atr"] = np.where(has_pd, np.clip((cl - pdh) / atr_safe, -8.0, 8.0), 0.0)
    cols["dist_pdl_atr"] = np.where(has_pd, np.clip((cl - pdl) / atr_safe, -8.0, 8.0), 0.0)
    cols["dist_pdc_bps"] = np.where(
        has_pd & (pdc > 0), np.clip(BPS * np.log(cl / np.maximum(pdc, EPS)), -500.0, 500.0), 0.0
    )
    cols["pos_in_prev_day_range"] = np.where(
        has_pd, np.clip((cl - pdl) / np.maximum(pdh - pdl, EPS), -1.0, 2.0), 0.5
    )
    cols["sweep_pdh"] = (has_pd & (hi > pdh) & (cl < pdh)).astype(np.float64)
    cols["sweep_pdl"] = (has_pd & (lo < pdl) & (cl > pdl)).astype(np.float64)

    cols["dist_session_vwap_atr"] = np.clip((cl - vwap) / atr_safe, -8.0, 8.0)
    cols["dist_session_vwap_bps"] = np.clip(BPS * np.log(cl / np.maximum(vwap, EPS)), -500.0, 500.0)

    # D) Volatility Squeeze (BB width vs Keltner width)
    ema20 = _ema(cl, 20)
    std20 = _causal_roll_std(cl, 20)
    bb_half = 2.0 * std20
    kc_half = 1.5 * atr14
    bb_kc_ratio = bb_half / np.maximum(kc_half, EPS)
    is_sq = bb_kc_ratio < 1.0
    sq_dur = np.zeros(n, dtype=np.float64)
    sq_rel = np.zeros(n, dtype=np.float64)
    ret3 = _rolling_slope_bps(cl, 3)
    for i in range(n):
        if is_sq[i]:
            sq_dur[i] = (sq_dur[i - 1] + 1.0) if i > 0 else 1.0
        else:
            if i > 0 and is_sq[i - 1]:
                sq_rel[i] = float(np.sign(ret3[i]))
    cols["bb_kc_ratio"] = np.clip(bb_kc_ratio, 0.0, 4.0)
    cols["is_vol_squeeze"] = is_sq.astype(np.float64)
    cols["squeeze_duration_bars"] = np.minimum(sq_dur, 48.0)
    cols["squeeze_release_dir"] = sq_rel

    # E) Psychological Round Levels (1k / 5k / 10k Toman) & Sweeps
    for step, lbl in ((1000.0, "1k"), (5000.0, "5k"), (10000.0, "10k")):
        nearest = np.round(cl / step) * step
        cols[f"dist_round_{lbl}_bps"] = BPS * (cl - nearest) / np.maximum(cl, EPS)
        cols[f"abs_dist_round_{lbl}_bps"] = np.abs(cols[f"dist_round_{lbl}_bps"])
    nearest5k = np.round(cl / 5000.0) * 5000.0
    near_lvl = np.floor(cl / 5000.0) * 5000.0
    ceil_lvl = np.ceil(cl / 5000.0) * 5000.0
    cols["near_round_5k"] = (np.abs(cl - nearest5k) / np.maximum(atr_safe, EPS) <= 0.35).astype(np.float64)
    cols["sweep_round_5k_down"] = ((lo < near_lvl) & (cl > near_lvl)).astype(np.float64)
    cols["sweep_round_5k_up"] = ((hi > ceil_lvl) & (cl < ceil_lvl)).astype(np.float64)

    # F) Trend vs Mean-Reversion Efficiency & Lag-1 Autocorrelation + Causal HMM
    abs_step = np.zeros(n, dtype=np.float64)
    if n > 1:
        abs_step[1:] = np.abs(cl[1:] - cl[:-1])
    for w in (12, 48):
        path_sum = np.maximum(_causal_roll_sum(abs_step, w), EPS)
        net_disp = np.zeros(n, dtype=np.float64)
        if n > w:
            net_disp[w:] = np.abs(cl[w:] - cl[:-w])
        cols[f"kaufman_er_{w}"] = np.clip(net_disp / path_sum, 0.0, 1.0)

    r1 = _rolling_slope_bps(cl, 1)
    r1_lag = np.zeros(n, dtype=np.float64)
    if n > 1:
        r1_lag[1:] = r1[:-1]
    mean_x = _causal_roll_mean(r1, 24)
    mean_y = _causal_roll_mean(r1_lag, 24)
    cov_xy = _causal_roll_mean(r1 * r1_lag, 24) - mean_x * mean_y
    denom_xy = np.maximum(_causal_roll_std(r1, 24) * _causal_roll_std(r1_lag, 24), EPS)
    cols["ret_autocorr_24"] = np.clip(cov_xy / denom_xy, -1.0, 1.0)

    if fit_rows is not None and np.asarray(fit_rows).size >= 30:
        reg_mat = np.column_stack(
            [
                cols["ta5m_ret_1_bps"],
                cols["ta5m_realized_vol_12_bps"],
                cols["ta5m_atr_pct_bps"],
                cols["ta5m_ema_21_slope_bps"],
            ]
        )
        try:
            hmm = CausalRegimeHMM(seed=0).fit(reg_mat[np.asarray(fit_rows, dtype=np.int64)])
            probs = hmm.filter_proba(reg_mat)
        except Exception:
            probs = np.full((n, 3), 1.0 / 3.0, dtype=np.float64)
        cols["hmm_p_bull"] = probs[:, 0]
        cols["hmm_p_range"] = probs[:, 1]
        cols["hmm_p_bear"] = probs[:, 2]

    names = list(cols.keys())
    return names, np.column_stack([_as_float(cols[k]) for k in names])


# ---------------------------------------------------------------------------
# Causal Herat Rise/Fall Pattern Discovery & Registry
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class PatternSpec:
    code: str
    title_fa: str
    category: str
    expected_side: str  # "UP" | "DOWN" | "CONTEXT"


PATTERN_CATALOG: tuple[PatternSpec, ...] = (
    PatternSpec("bull_tom_cash_premium", "صرف مثبت فردایی به نقدی (کشش صعودی)", "ساختار هرات", "UP"),
    PatternSpec("bear_tom_cash_discount", "تخلیه/منفی شدن صرف فردایی به نقدی", "ساختار هرات", "DOWN"),
    PatternSpec("bull_tom_today_premium", "صرف مثبت فردایی به امروزی", "ساختار هرات", "UP"),
    PatternSpec("bear_tom_today_discount", "تخلیه صرف فردایی به امروزی", "ساختار هرات", "DOWN"),
    PatternSpec("bull_trades_above_quote", "انجام معاملات قطعی بالاتر از مظنه + حجم بالا", "معاملات قطعی", "UP"),
    PatternSpec("bear_trades_below_quote", "انجام معاملات قطعی پایین‌تر از مظنه + حجم بالا", "معاملات قطعی", "DOWN"),
    PatternSpec("bull_all3_buy_dominance", "غلبه خرید به فروش هم‌زمان فردایی+امروزی+نقدی", "نسبت خرید/فروش", "UP"),
    PatternSpec("bear_all3_sell_dominance", "غلبه فروش به خرید هم‌زمان فردایی+امروزی+نقدی", "نسبت خرید/فروش", "DOWN"),
    PatternSpec("bull_tom_cash_buy_surge", "جهش هم‌زمان خریدار فردایی و نقدی (CVD مثبت)", "نسبت خرید/فروش", "UP"),
    PatternSpec("bear_tom_cash_sell_surge", "جهش هم‌زمان فروشنده فردایی و نقدی (CVD منفی)", "نسبت خرید/فروش", "DOWN"),
    PatternSpec("bull_flow_divergence", "واگرایی صعودی جریان خرید نسبت به قیمت", "نسبت خرید/فروش", "UP"),
    PatternSpec("bear_flow_divergence", "واگرایی نزولی جریان فروش نسبت به قیمت", "نسبت خرید/فروش", "DOWN"),
    PatternSpec("bull_usdt_gap_reopen", "گپ مثبت تتر در بازگشایی / توقف هرات", "رابطه با تتر", "UP"),
    PatternSpec("bear_usdt_gap_reopen", "گپ منفی تتر در بازگشایی / توقف هرات", "رابطه با تتر", "DOWN"),
    PatternSpec("bull_usdt_lead_up", "پیش‌تازی صعودی تتر و کشیدگی اسپرد تتر به هرات", "رابطه با تتر", "UP"),
    PatternSpec("bear_usdt_lead_down", "پیش‌تازی نزولی تتر و فشار اسپرد روی هرات", "رابطه با تتر", "DOWN"),
    PatternSpec("bull_poshtkhati_momentum", "مومنتوم مثبت پشت‌خطی عصر/شب (۱۸ تا ۲۳)", "تایم و سانس", "UP"),
    PatternSpec("bear_poshtkhati_fade", "فشار فروش پشت‌خطی عصر/شب (۱۸ تا ۲۳)", "تایم و سانس", "DOWN"),
    PatternSpec("bull_mtf_confluence", "هم‌سویی صعودی چندتایم‌فریمی تکنیکال V2", "تکنیکال V2", "UP"),
    PatternSpec("bear_mtf_confluence", "هم‌سویی نزولی چندتایم‌فریمی تکنیکال V2", "تکنیکال V2", "DOWN"),
    PatternSpec("bull_pdl_sweep_or_squeeze", "جاروب کف روز قبل (PDL) یا شکست صعودی Squeeze", "تکنیکال V2", "UP"),
    PatternSpec("bear_pdh_sweep_or_squeeze", "جاروب سقف روز قبل (PDH) یا شکست نزولی Squeeze", "تایم/تکنیکال V2", "DOWN"),
)


def compute_pattern_flags(
    feature_names: Sequence[str],
    X: np.ndarray,
    fit_rows: np.ndarray,
) -> dict[str, np.ndarray]:
    """Evaluate causal binary flags calibrated strictly on ``fit_rows`` quantiles."""

    idx_map = {name: i for i, name in enumerate(feature_names)}
    n = X.shape[0]
    fit = np.asarray(fit_rows, dtype=np.int64)

    def _col(name: str) -> np.ndarray:
        i = idx_map.get(name)
        if i is None:
            return np.zeros(n, dtype=np.float64)
        return X[:, i]

    def _fit_q(arr: np.ndarray, q: float, default: float) -> float:
        if fit.size < 20:
            return default
        vals = arr[fit]
        vals = vals[np.isfinite(vals)]
        return float(np.percentile(vals, q)) if vals.size >= 10 else default

    tc_z = _col("herat_tom_minus_cash_z48")
    tt_z = _col("herat_tom_minus_today_z48")
    tr_sp = _col("herat_trades_minus_tom_ma12")
    tr_az = _col("herat_trades_activity_z")
    all3_bs = _col("herat_all3_log_bs_1h")
    tom_cvd = _col("tom_cvd_1h_z")
    cash_bs = _col("cash_bs_imb_1h")
    flow_div = _col("herat_flow_vs_price_div_1h")
    u_gap = _col("usdt_overnight_gap_bps")
    u_sp_z = _col("usdt_herat_spread_z48")
    u_lead = _col("usdt_lead_diff_1h")
    posh = _col("sess_poshtkhati") > 0.5
    mtf_t = _col("mtf_trend_confluence")
    sw_pdl = _col("sweep_pdl") > 0.5
    sw_pdh = _col("sweep_pdh") > 0.5
    sq_rel = _col("squeeze_release_dir")
    ret_1h = _col("herat_ret_1h_bps")

    q_u_lead_hi = max(_fit_q(u_lead, 78, 12.0), 8.0)
    q_u_lead_lo = min(_fit_q(u_lead, 22, -12.0), -8.0)
    q_fd_hi = max(_fit_q(flow_div, 80, 0.8), 0.5)
    q_fd_lo = min(_fit_q(flow_div, 20, -0.8), -0.5)
    q_bs_hi = max(_fit_q(all3_bs, 75, 0.2), 0.1)
    q_bs_lo = min(_fit_q(all3_bs, 25, -0.2), -0.1)

    flags: dict[str, np.ndarray] = {
        "bull_tom_cash_premium": (tc_z >= 0.75) & (_col("cash_is_fresh") > 0.5),
        "bear_tom_cash_discount": (tc_z <= -0.75) & (_col("cash_is_fresh") > 0.5),
        "bull_tom_today_premium": (tt_z >= 0.75) & (_col("today_is_fresh") > 0.5),
        "bear_tom_today_discount": (tt_z <= -0.75) & (_col("today_is_fresh") > 0.5),
        "bull_trades_above_quote": (tr_sp >= 1.5) & (tr_az >= 0.5) & (_col("trades_is_fresh") > 0.5),
        "bear_trades_below_quote": (tr_sp <= -1.5) & (tr_az >= 0.5) & (_col("trades_is_fresh") > 0.5),
        "bull_all3_buy_dominance": all3_bs >= q_bs_hi,
        "bear_all3_sell_dominance": all3_bs <= q_bs_lo,
        "bull_tom_cash_buy_surge": (tom_cvd >= 0.8) & (cash_bs >= 0.05),
        "bear_tom_cash_sell_surge": (tom_cvd <= -0.8) & (cash_bs <= -0.05),
        "bull_flow_divergence": flow_div >= q_fd_hi,
        "bear_flow_divergence": flow_div <= q_fd_lo,
        "bull_usdt_gap_reopen": u_gap >= 10.0,
        "bear_usdt_gap_reopen": u_gap <= -10.0,
        "bull_usdt_lead_up": (u_lead >= q_u_lead_hi) & (u_sp_z >= 0.3),
        "bear_usdt_lead_down": (u_lead <= q_u_lead_lo) & (u_sp_z <= -0.3),
        "bull_poshtkhati_momentum": posh & (ret_1h > 5.0) & (tom_cvd > 0.2),
        "bear_poshtkhati_fade": posh & (ret_1h < -5.0) & (tom_cvd < -0.2),
        "bull_mtf_confluence": mtf_t >= 0.45,
        "bear_mtf_confluence": mtf_t <= -0.45,
        "bull_pdl_sweep_or_squeeze": sw_pdl | (sq_rel > 0.5),
        "bear_pdh_sweep_or_squeeze": sw_pdh | (sq_rel < -0.5),
    }
    return {k: np.asarray(v, dtype=bool) for k, v in flags.items()}


def discover_herat_rise_fall_patterns(
    flags: Mapping[str, np.ndarray],
    targets: Mapping[str, HeratTargetHorizon],
    *,
    fit_rows: np.ndarray,
    val_rows: np.ndarray,
    eval_rows: np.ndarray,
    horizons: Sequence[str] = HERAT_HORIZONS,
) -> tuple[list[dict[str, Any]], dict[str, np.ndarray]]:
    """Quantify every Herat pattern pre-cutoff and audit out-of-sample stability."""

    pre_rows = np.concatenate([np.asarray(fit_rows, dtype=np.int64), np.asarray(val_rows, dtype=np.int64)])
    oos_rows = np.asarray(eval_rows, dtype=np.int64)
    n = int(next(iter(flags.values())).size) if flags else 0
    pattern_scores: dict[str, np.ndarray] = {h: np.zeros(n, dtype=np.float64) for h in horizons}
    bull_count = np.zeros(n, dtype=np.float64)
    bear_count = np.zeros(n, dtype=np.float64)

    discovery_rows: list[dict[str, Any]] = []
    for spec in PATTERN_CATALOG:
        mask_all = np.asarray(flags.get(spec.code, np.zeros(n, dtype=bool)), dtype=bool)
        if spec.expected_side == "UP":
            bull_count += mask_all.astype(np.float64)
        elif spec.expected_side == "DOWN":
            bear_count += mask_all.astype(np.float64)

        for h in horizons:
            y = np.asarray(targets[h].target_bps, dtype=np.float64)
            pre_hit = pre_rows[mask_all[pre_rows] & np.isfinite(y[pre_rows])]
            oos_hit = oos_rows[mask_all[oos_rows] & np.isfinite(y[oos_rows])]
            if pre_hit.size >= 15:
                y_pre = y[pre_hit]
                tr_mean = float(np.mean(y_pre))
                tr_med = float(np.median(y_pre))
                tr_std = float(np.std(y_pre))
                tr_t = tr_mean / max(tr_std / math.sqrt(pre_hit.size), EPS)
                exp_up = tr_mean >= 0.0
                tr_dir = float(np.mean((y_pre > 0.0) if exp_up else (y_pre < 0.0)))
                shrunk = tr_mean * (pre_hit.size / (pre_hit.size + 40.0))
                if abs(tr_t) >= 1.25:
                    pattern_scores[h] += np.where(mask_all, shrunk, 0.0)
            else:
                tr_mean = tr_med = tr_t = tr_dir = shrunk = 0.0

            if oos_hit.size >= 5:
                y_oos = y[oos_hit]
                oos_mean = float(np.mean(y_oos))
                oos_med = float(np.median(y_oos))
                oos_dir = float(
                    np.mean((y_oos > 0.0) if (tr_mean >= 0.0) else (y_oos < 0.0))
                )
                held = bool(
                    abs(tr_mean) > 1e-6 and ((tr_mean > 0.0 and oos_mean > 0.0) or (tr_mean < 0.0 and oos_mean < 0.0))
                )
            else:
                oos_mean = oos_med = oos_dir = 0.0
                held = False

            discovery_rows.append(
                {
                    "code": spec.code,
                    "title_fa": spec.title_fa,
                    "category": spec.category,
                    "expected_side": spec.expected_side,
                    "horizon": h,
                    "train_n": int(pre_hit.size),
                    "train_mean_bps": round(tr_mean, 2),
                    "train_median_bps": round(tr_med, 2),
                    "train_tstat": round(tr_t, 2),
                    "train_dir_pct": round(100.0 * tr_dir, 1),
                    "shrunk_bps": round(shrunk, 2),
                    "oos_n": int(oos_hit.size),
                    "oos_mean_bps": round(oos_mean, 2),
                    "oos_median_bps": round(oos_med, 2),
                    "oos_dir_pct": round(100.0 * oos_dir, 1),
                    "held_direction_oos": held,
                }
            )

    summary_cols: dict[str, np.ndarray] = {
        "pat_bull_count": bull_count,
        "pat_bear_count": bear_count,
        "pat_net_count": bull_count - bear_count,
        **{f"pat_score_{h}": pattern_scores[h] for h in horizons},
        **{f"pat_flag_{spec.code}": flags[spec.code].astype(np.float64) for spec in PATTERN_CATALOG if spec.code in flags},
    }
    discovery_rows.sort(key=lambda r: (abs(r["train_tstat"]), r["train_n"]), reverse=True)
    return discovery_rows, summary_cols


@dataclass
class HeratV2Dataset:
    anchor_bars: AssetBars
    bars_5m: dict[str, AssetBars]
    mtf_herat: dict[str, AssetBars]
    bar_epoch: np.ndarray
    close: np.ndarray
    targets: dict[str, HeratTargetHorizon]
    domain_names: list[str]
    domain_X: np.ndarray
    ta_v2_names: list[str]
    ta_v2_X: np.ndarray
    pattern_names: list[str]
    pattern_X: np.ndarray
    X_all: np.ndarray
    all_names: list[str]
    fit_rows: np.ndarray
    val_rows: np.ndarray
    eval_rows: np.ndarray
    cutoff_epoch: int
    last_bar_epoch: int
    embargo_seconds: int
    pattern_discovery: list[dict[str, Any]]
    meta: dict[str, Any] = field(default_factory=dict)


def _resolve_split(
    bar_epoch: np.ndarray,
    targets: Mapping[str, HeratTargetHorizon],
    *,
    cutoff_epoch: int,
    last_bar_epoch: int | None,
    embargo_seconds: int,
    val_fraction: float = 0.18,
) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Pre-cutoff (fit -> embargo -> val <= cutoff) and strictly OOS eval."""

    ep = np.asarray(bar_epoch, dtype=np.int64)
    mat_max = np.full(ep.size, -1, dtype=np.int64)
    for th in targets.values():
        m = np.asarray(th.maturity_epoch, dtype=np.int64)
        mat_max = np.maximum(mat_max, np.where(m > 0, m, ep))

    pre = np.flatnonzero((ep <= int(cutoff_epoch)) & (mat_max <= int(cutoff_epoch)))
    if pre.size < 60:
        pre = np.flatnonzero(ep <= int(cutoff_epoch))
    split_pos = max(int((1.0 - float(val_fraction)) * pre.size), 20)
    val_start_ep = int(ep[pre[min(split_pos, max(pre.size - 1, 0))]]) if pre.size else int(cutoff_epoch)
    fit_rows = pre[mat_max[pre] <= val_start_ep - int(embargo_seconds)]
    if fit_rows.size < 25 and pre.size >= 40:
        fit_rows = pre[:split_pos]
    val_rows = pre[pre >= pre[min(split_pos, max(pre.size - 1, 0))]] if pre.size else np.zeros(0, dtype=np.int64)

    eff_last = int(last_bar_epoch) if last_bar_epoch is not None else int(ep[-1]) if ep.size else int(cutoff_epoch)
    eval_rows = np.flatnonzero((ep > int(cutoff_epoch)) & (ep <= eff_last))
    return fit_rows, val_rows, eval_rows


def build_herat_v2_dataset(
    ohlcv_db_path: str | Path = DEFAULT_OHLCV_DB,
    *,
    cutoff_epoch: int = DEFAULT_CUTOFF_EPOCH,
    last_bar_epoch: int | None = DEFAULT_LAST_BAR_EPOCH,
    embargo_seconds: int = DEFAULT_EMBARGO_SECONDS,
    horizons: Sequence[str] = HERAT_HORIZONS,
    bars_5m_fixture: Mapping[str, AssetBars] | None = None,
    mtf_fixture: Mapping[str, AssetBars] | None = None,
) -> HeratV2Dataset:
    """Assemble full causal Herat domain, TA V2, and Pattern Discovery dataset."""

    if bars_5m_fixture is not None:
        bars_5m = dict(bars_5m_fixture)
        mtf_herat = dict(mtf_fixture or {})
    else:
        bars_5m = {
            s: shift_bars_to_close_epoch(load_asset_bars(ohlcv_db_path, "5m", s), 300)
            for s in HERAT_SERIES
        }
        mtf_herat = {
            tf: shift_bars_to_close_epoch(
                load_asset_bars(ohlcv_db_path, tf, "HERAT_PAPER_TOMORROW"),
                HERAT_TIMEFRAME_SECONDS[tf],
            )
            for tf in ("15m", "1h", "4h")
        }

    tom = bars_5m["HERAT_PAPER_TOMORROW"]
    ep = np.asarray(tom.bar_epoch, dtype=np.int64)
    cl = np.asarray(tom.close, dtype=np.float64)
    targets = build_herat_targets(tom, horizons)
    fit_rows, val_rows, eval_rows = _resolve_split(
        ep,
        targets,
        cutoff_epoch=int(cutoff_epoch),
        last_bar_epoch=last_bar_epoch,
        embargo_seconds=int(embargo_seconds),
    )

    dom_names, dom_X, dom_meta = compute_herat_domain_features(bars_5m, targets=targets)
    ta_names, ta_X = compute_upgraded_ta_v2_features(tom, mtf_herat, fit_rows=fit_rows)

    base_names = dom_names + ta_names
    base_X = np.hstack([dom_X, ta_X]) if tom.n_bars > 0 else np.zeros((0, 0), dtype=np.float64)
    flags = compute_pattern_flags(base_names, base_X, fit_rows)
    discovery, pat_cols = discover_herat_rise_fall_patterns(
        flags,
        targets,
        fit_rows=fit_rows,
        val_rows=val_rows,
        eval_rows=eval_rows,
        horizons=horizons,
    )
    pat_names = list(pat_cols.keys())
    pat_X = np.column_stack([_as_float(pat_cols[k]) for k in pat_names]) if pat_names else np.zeros((tom.n_bars, 0))
    X_all = np.hstack([dom_X, ta_X, pat_X]) if tom.n_bars > 0 else np.zeros((0, 0), dtype=np.float64)
    all_names = dom_names + ta_names + pat_names

    eff_last = int(ep[eval_rows[-1]]) if eval_rows.size else (int(ep[-1]) if ep.size else int(cutoff_epoch))
    return HeratV2Dataset(
        anchor_bars=tom,
        bars_5m=bars_5m,
        mtf_herat=mtf_herat,
        bar_epoch=ep,
        close=cl,
        targets=targets,
        domain_names=dom_names,
        domain_X=dom_X,
        ta_v2_names=ta_names,
        ta_v2_X=ta_X,
        pattern_names=pat_names,
        pattern_X=pat_X,
        X_all=X_all,
        all_names=all_names,
        fit_rows=fit_rows,
        val_rows=val_rows,
        eval_rows=eval_rows,
        cutoff_epoch=int(cutoff_epoch),
        last_bar_epoch=eff_last,
        embargo_seconds=int(embargo_seconds),
        pattern_discovery=discovery,
        meta=dom_meta,
    )


# ---------------------------------------------------------------------------
# Frozen Snapshot Exporter for local-gpu (Chronos-2 Multivariate + ConvTrans)
# ---------------------------------------------------------------------------


def export_herat_v2_snapshot(
    snapshot_dir: str | Path,
    *,
    dataset: HeratV2Dataset | None = None,
    ohlcv_db_path: str | Path = DEFAULT_OHLCV_DB,
    cutoff_epoch: int = DEFAULT_CUTOFF_EPOCH,
    last_bar_epoch: int | None = DEFAULT_LAST_BAR_EPOCH,
    embargo_seconds: int = DEFAULT_EMBARGO_SECONDS,
    seq_len: int = SEQ_LEN_HERAT,
) -> dict[str, Path]:
    """Export sanitized numeric Herat V2 snapshot (.npz) for ``local-gpu``."""

    ds = dataset or build_herat_v2_dataset(
        ohlcv_db_path,
        cutoff_epoch=cutoff_epoch,
        last_bar_epoch=last_bar_epoch,
        embargo_seconds=embargo_seconds,
    )
    out = Path(snapshot_dir)
    out.mkdir(parents=True, exist_ok=True)
    ep = ds.bar_epoch
    n = ep.size

    # Aligned 7-channel 5m multivariate closes (strictly as-of at each anchor bar)
    mv_cols: list[np.ndarray] = []
    for s in HERAT_SERIES:
        b = ds.bars_5m.get(s)
        if b is None or b.n_bars == 0:
            mv_cols.append(np.zeros(n, dtype=np.float32))
            continue
        if s == "HERAT_PAPER_TOMORROW":
            mv_cols.append(np.asarray(b.close, dtype=np.float32))
        else:
            idx, fresh, _ = _asof_join_index(ep, b.bar_epoch, max_staleness_seconds=72 * 3600)
            px = np.where(idx >= 0, b.close[np.clip(idx, 0, b.n_bars - 1)], np.nan)
            # Strict causal forward fill only (0.0 prior to first observation, never backward fill!)
            last_v = 0.0
            out_s = np.empty(n, dtype=np.float32)
            for i in range(n):
                if np.isfinite(px[i]) and px[i] > 0.0:
                    last_v = float(px[i])
                out_s[i] = float(last_v)
            mv_cols.append(out_s)
    mv_closes = np.column_stack(mv_cols) if mv_cols else np.zeros((n, 0), dtype=np.float32)

    day_idx, hour_f, weekday, jalali_day = _tehran_calendar(ep)
    save_kw: dict[str, Any] = {
        "bar_epoch": ep,
        "close": np.asarray(ds.close, dtype=np.float32),
        "mv_closes": mv_closes,
        "mv_names": np.asarray(list(HERAT_SERIES)),
        "X_all": np.asarray(ds.X_all, dtype=np.float32),
        "feature_names": np.asarray(ds.all_names),
        "horizons": np.asarray(list(HERAT_HORIZONS)),
        "time_hour": np.asarray(hour_f, dtype=np.float32),
        "time_weekday": np.asarray(weekday, dtype=np.int64),
        "time_jalali_day": np.asarray(jalali_day, dtype=np.int64),
        "fit_rows": np.asarray(ds.fit_rows, dtype=np.int64),
        "val_rows": np.asarray(ds.val_rows, dtype=np.int64),
        "eval_rows": np.asarray(ds.eval_rows, dtype=np.int64),
        "cutoff_epoch": np.asarray([int(ds.cutoff_epoch)], dtype=np.int64),
        "last_bar_epoch": np.asarray([int(ds.last_bar_epoch)], dtype=np.int64),
        "embargo_seconds": np.asarray([int(ds.embargo_seconds)], dtype=np.int64),
        "seq_len": np.asarray([int(seq_len)], dtype=np.int64),
    }
    for h in HERAT_HORIZONS:
        th = ds.targets[h]
        save_kw[f"targets_{h}"] = np.asarray(th.target_bps, dtype=np.float32)
        save_kw[f"overnight_{h}"] = np.asarray(th.crosses_overnight, dtype=bool)
        save_kw[f"maturity_{h}"] = np.asarray(th.maturity_epoch, dtype=np.int64)

    npz_path = out / "herat_v2_snapshot.npz"
    meta_path = out / "herat_v2_snapshot_meta.json"
    np.savez_compressed(npz_path, **save_kw)
    meta_path.write_text(
        json.dumps(
            {
                "cutoff_epoch": int(ds.cutoff_epoch),
                "last_bar_epoch": int(ds.last_bar_epoch),
                "embargo_seconds": int(ds.embargo_seconds),
                "n_bars": int(n),
                "n_features": int(ds.X_all.shape[1]),
                "seq_len": int(seq_len),
                "horizons": list(HERAT_HORIZONS),
                "n_fit": int(ds.fit_rows.size),
                "n_val": int(ds.val_rows.size),
                "n_eval": int(ds.eval_rows.size),
            },
            indent=2,
        ),
        encoding="utf-8",
    )
    return {"snapshot": npz_path, "meta": meta_path}


# ---------------------------------------------------------------------------
# CPU Models, Validation Shrinkage & Consensus
# ---------------------------------------------------------------------------


def _fit_session_huber_ridge(
    X: np.ndarray,
    targets: Mapping[str, HeratTargetHorizon],
    fit_rows: np.ndarray,
    val_rows: np.ndarray,
    horizons: Sequence[str],
    *,
    alphas: Sequence[float] = (500.0, 2000.0, 10000.0, 50000.0),
) -> np.ndarray:
    """Standardized RidgeCV fitted pre-cutoff + dual intraday/overnight val shrinkage."""

    from sklearn.linear_model import RidgeCV

    n, _ = X.shape
    preds = np.zeros((n, len(horizons)), dtype=np.float64)
    fit = np.asarray(fit_rows, dtype=np.int64)
    val = np.asarray(val_rows, dtype=np.int64)
    if fit.size < 20:
        return preds

    mean = np.mean(X[fit], axis=0)
    std = np.std(X[fit], axis=0)
    std = np.where(std < 1e-6, 1.0, std)
    Xs = np.clip((X - mean) / std, -6.0, 6.0)

    for col, h in enumerate(horizons):
        th = targets[h]
        y = np.asarray(th.target_bps, dtype=np.float64)
        ov = np.asarray(th.crosses_overnight, dtype=bool)
        ok_fit = fit[np.isfinite(y[fit])]
        if ok_fit.size < 20:
            continue
        reg = RidgeCV(alphas=tuple(float(a) for a in alphas))
        reg.fit(Xs[ok_fit], y[ok_fit])
        raw = np.asarray(reg.predict(Xs), dtype=np.float64)
        ok_val = val[np.isfinite(y[val])]
        a_in = _fit_shrinkage(raw, y, ok_val[~ov[ok_val]])
        a_ov = _fit_shrinkage(raw, y, ok_val[ov[ok_val]])
        preds[:, col] = np.where(ov, a_ov, a_in) * raw
    return preds


def _fit_session_lgbm(
    X: np.ndarray,
    targets: Mapping[str, HeratTargetHorizon],
    fit_rows: np.ndarray,
    val_rows: np.ndarray,
    horizons: Sequence[str],
    *,
    seed: int = 0,
    n_jobs: int = 4,
) -> np.ndarray:
    """Strongly regularized L1 LightGBM + dual session shrinkage."""

    n, _ = X.shape
    preds = np.zeros((n, len(horizons)), dtype=np.float64)
    fit = np.asarray(fit_rows, dtype=np.int64)
    val = np.asarray(val_rows, dtype=np.int64)
    for col, h in enumerate(horizons):
        th = targets[h]
        y = np.asarray(th.target_bps, dtype=np.float64)
        ov = np.asarray(th.crosses_overnight, dtype=bool)
        ok_fit = fit[np.isfinite(y[fit])]
        ok_val = val[np.isfinite(y[val])]
        if ok_fit.size < 40 or ok_val.size < 10:
            continue
        model = fit_lightgbm_l1(
            X[ok_fit],
            y[ok_fit],
            X_val=X[ok_val],
            y_val=y[ok_val],
            num_leaves=7,
            max_depth=3,
            learning_rate=0.02,
            n_estimators=350,
            min_child_samples=60,
            colsample_bytree=0.5,
            reg_alpha=5.0,
            reg_lambda=25.0,
            n_jobs=n_jobs,
            seed=int(seed) + col,
        )
        raw = np.asarray(model.predict(X), dtype=np.float64)
        a_in = _fit_shrinkage(raw, y, ok_val[~ov[ok_val]])
        a_ov = _fit_shrinkage(raw, y, ok_val[ov[ok_val]])
        preds[:, col] = np.where(ov, a_ov, a_in) * raw
    return preds


def _fit_ta_v1_baseline(
    X_all: np.ndarray,
    all_names: Sequence[str],
    targets: Mapping[str, HeratTargetHorizon],
    fit_rows: np.ndarray,
    val_rows: np.ndarray,
    horizons: Sequence[str],
    *,
    seed: int = 0,
    n_jobs: int = 4,
) -> np.ndarray:
    """Re-create the exact TA V1 feature subset (base 5m TA+Structure only) as baseline."""

    v1_idx = [i for i, nm in enumerate(all_names) if nm.startswith(("ta5m_", "st5m_"))]
    if not v1_idx:
        return np.zeros((X_all.shape[0], len(horizons)), dtype=np.float64)
    Xv1 = X_all[:, v1_idx]
    p_lin = _fit_session_huber_ridge(Xv1, targets, fit_rows, val_rows, horizons, alphas=(20.0, 100.0, 500.0))
    p_lgb = _fit_session_lgbm(Xv1, targets, fit_rows, val_rows, horizons, seed=seed, n_jobs=n_jobs)
    return 0.5 * p_lin + 0.5 * p_lgb


def _load_herat_gpu_predictions(
    gpu_dir: Path | None,
    *,
    bar_epoch: np.ndarray,
    val_rows: np.ndarray,
    eval_rows: np.ndarray,
    horizons: Sequence[str],
) -> tuple[dict[str, np.ndarray], dict[str, dict[str, Any]]]:
    """Load epoch-aligned GPU model outputs from ``local-gpu`` if present."""

    preds: dict[str, np.ndarray] = {}
    notes: dict[str, dict[str, Any]] = {}
    n = bar_epoch.size
    n_h = len(horizons)
    if gpu_dir is None or not Path(gpu_dir).exists():
        for gm in HERAT_GPU_MODELS:
            notes[gm] = {"status": "missing"}
        return preds, notes

    ep_to_row = {int(ep): i for i, ep in enumerate(bar_epoch.tolist())}
    for gm in HERAT_GPU_MODELS:
        p = Path(gpu_dir) / f"{gm}.npz"
        if not p.exists():
            notes[gm] = {"status": "missing"}
            continue
        with np.load(p, allow_pickle=False) as d:
            meta = json.loads(str(d["meta_json"][0])) if "meta_json" in d else {}
            if str(meta.get("status", "ok")) != "ok" or "pred_val" not in d or "pred_eval" not in d:
                notes[gm] = meta or {"status": "invalid"}
                continue
            p_val = _as_float(d["pred_val"])
            p_ev = _as_float(d["pred_eval"])
            if p_val.ndim != 2 or p_val.shape[1] != n_h or p_ev.ndim != 2 or p_ev.shape[1] != n_h:
                notes[gm] = {"status": "shape_mismatch"}
                continue
            full = np.zeros((n, n_h), dtype=np.float64)
            v_ep = d["val_epochs"] if "val_epochs" in d else bar_epoch[val_rows]
            e_ep = d["eval_epochs"] if "eval_epochs" in d else bar_epoch[eval_rows]
            for src_i, ep_v in enumerate(np.asarray(v_ep, dtype=np.int64).tolist()):
                dst = ep_to_row.get(int(ep_v))
                if dst is not None and src_i < p_val.shape[0]:
                    full[dst] = p_val[src_i]
            for src_i, ep_v in enumerate(np.asarray(e_ep, dtype=np.int64).tolist()):
                dst = ep_to_row.get(int(ep_v))
                if dst is not None and src_i < p_ev.shape[0]:
                    full[dst] = p_ev[src_i]
            preds[gm] = full
            notes[gm] = meta
    return preds, notes


def _fit_herat_super_ensemble(
    arm_preds: Mapping[str, np.ndarray],
    arms: Sequence[str],
    targets: Mapping[str, HeratTargetHorizon],
    val_rows: np.ndarray,
    horizons: Sequence[str],
) -> tuple[np.ndarray, dict[str, Any]]:
    """Validation-fitted L1 simplex ensemble split intraday vs overnight."""

    first = next(iter(arm_preds.values()))
    n = first.shape[0]
    out = np.zeros((n, len(horizons)), dtype=np.float64)
    val = np.asarray(val_rows, dtype=np.int64)
    used = [a for a in arms if a in arm_preds]
    info: dict[str, Any] = {"arms": used, "weights": {}}
    if not used or val.size == 0:
        return out, info

    for col, h in enumerate(horizons):
        th = targets[h]
        y = np.asarray(th.target_bps, dtype=np.float64)
        ov = np.asarray(th.crosses_overnight, dtype=bool)
        ok_val = val[np.isfinite(y[val])]
        w_h: dict[str, list[float]] = {}
        mat_all = np.column_stack([_as_float(arm_preds[a][:, col]) for a in used])
        max_w = [0.15 if a == "herat_conv_transformer_gpu" else 0.45 for a in used]
        for sess, sel in (("intraday", ~ov[ok_val]), ("overnight", ov[ok_val])):
            chosen = ok_val[sel]
            if chosen.size >= 15:
                w = _solve_shrunk_mae_weights(
                    mat_all[chosen], y[chosen], min_weight_sum=0.0, max_weights=max_w
                )
            else:
                w = np.zeros(len(used), dtype=np.float64)
            w_h[sess] = [round(float(v), 4) for v in w]
        info["weights"][h] = w_h
        w_in = np.asarray(w_h["intraday"], dtype=np.float64)
        w_ov = np.asarray(w_h["overnight"], dtype=np.float64)
        out[:, col] = np.where(ov, mat_all @ w_ov, mat_all @ w_in)
    return out, info


# ---------------------------------------------------------------------------
# Evaluation Helpers
# ---------------------------------------------------------------------------


def _eval_herat_group(
    rows_by_h: Mapping[str, np.ndarray],
    preds_by_model: Mapping[str, np.ndarray],
    models: Sequence[str],
    ds: HeratV2Dataset,
    horizons: Sequence[str],
) -> list[dict[str, Any]]:
    col_map = {h: i for i, h in enumerate(horizons)}
    ys_bps: list[np.ndarray] = []
    px_orig: list[np.ndarray] = []
    px_act: list[np.ndarray] = []
    per_m: dict[str, tuple[list[np.ndarray], list[np.ndarray]]] = {m: ([], []) for m in models}

    for h, rows in rows_by_h.items():
        r = np.asarray(rows, dtype=np.int64)
        if r.size == 0:
            continue
        th = ds.targets[h]
        c = col_map[h]
        ys_bps.append(th.target_bps[r])
        px_orig.append(ds.close[r])
        px_act.append(th.target_price[r])
        for m in models:
            pb = _as_float(preds_by_model[m][r, c])
            pp = ds.close[r] * np.exp(pb / BPS)
            per_m[m][0].append(pb)
            per_m[m][1].append(pp)

    if not ys_bps:
        return []
    y_all = np.concatenate(ys_bps)
    orig_all = np.concatenate(px_orig)
    act_all = np.concatenate(px_act)
    zero_mae_bps = float(np.mean(np.abs(y_all)))
    zero_mae_t = float(np.mean(np.abs(act_all - orig_all)))

    rows_out: list[dict[str, Any]] = []
    for m in models:
        pb = np.concatenate(per_m[m][0])
        pp = np.concatenate(per_m[m][1])
        mae_bps = float(np.mean(np.abs(pb - y_all)))
        mae_t = float(np.mean(np.abs(pp - act_all)))
        skill_bps = 100.0 * (1.0 - mae_bps / zero_mae_bps) if zero_mae_bps > EPS else 0.0
        nz = np.abs(y_all) > 1e-6
        if np.any(nz):
            dir_acc = float(np.mean(np.sign(pb[nz]) == np.sign(y_all[nz])))
        else:
            dir_acc = 0.0
        rows_out.append(
            {
                "model": m,
                "label_fa": HERAT_MODEL_LABELS_FA.get(m, m),
                "kind": HERAT_MODEL_KINDS.get(m, "model"),
                "mae_bps": round(mae_bps, 3),
                "zero_mae_bps": round(zero_mae_bps, 3),
                "skill_pct": round(skill_bps, 2),
                "mae_toman": round(mae_t, 1),
                "zero_mae_toman": round(zero_mae_t, 1),
                "dir_pct": round(100.0 * dir_acc, 1),
                "n": int(y_all.size),
            }
        )
    rows_out.sort(key=lambda r: (r["mae_bps"], -r["dir_pct"]))
    for rank, row in enumerate(rows_out, start=1):
        row["rank"] = rank
    return rows_out


# ---------------------------------------------------------------------------
# Downstream Abshodeh Joint V4 (Feeding Upgraded Herat + TA V2 Signals)
# ---------------------------------------------------------------------------


def _fit_oof_herat_lgbm_signals(
    ds: HeratV2Dataset,
    *,
    horizons: Sequence[str] = ("60m", "240m"),
    seed: int = 0,
    n_jobs: int = 12,
) -> tuple[np.ndarray, np.ndarray]:
    """Produce zero-leakage OOF Herat LightGBM predictions on both ``val`` and ``eval``.

    Uses an internal split strictly inside ``ds.fit_rows`` (never touching
    ``ds.val_rows``) to predict ``ds.val_rows``, then uses ``ds.fit_rows`` with
    ``ds.val_rows`` early-stopping/shrinkage to predict ``ds.eval_rows``.
    """

    fit = np.asarray(ds.fit_rows, dtype=np.int64)
    val = np.asarray(ds.val_rows, dtype=np.int64)
    ev = np.asarray(ds.eval_rows, dtype=np.int64)
    ep = np.asarray(ds.bar_epoch, dtype=np.int64)
    n = ep.size
    n_h = len(horizons)

    pred_comb = np.zeros((n, n_h), dtype=np.float64)
    pred_ta2 = np.zeros((n, n_h), dtype=np.float64)
    if fit.size < 80 or val.size < 20:
        return pred_comb, pred_ta2

    in_split = max(int(0.80 * fit.size), 30)
    in_es_start = int(ep[fit[min(in_split, fit.size - 1)]])
    in_fit = fit[ep[fit] <= in_es_start - min(int(ds.embargo_seconds), 43200)]
    if in_fit.size < 40:
        in_fit = fit[:in_split]
    in_es = fit[in_split:]

    for src_X, dst in ((ds.X_all, pred_comb), (ds.ta_v2_X, pred_ta2)):
        # 1) Out-of-sample predictions on val_rows fitted strictly inside fit_rows
        p_val_full = _fit_session_lgbm(
            src_X, ds.targets, in_fit, in_es, horizons, seed=seed, n_jobs=n_jobs
        )
        # 2) Out-of-sample predictions on eval_rows fitted on fit_rows + shrunk on val_rows
        p_ev_full = _fit_session_lgbm(
            src_X, ds.targets, fit, val, horizons, seed=seed + 100, n_jobs=n_jobs
        )
        for col, h in enumerate(horizons):
            dst[val, col] = p_val_full[val, col]
            dst[ev, col] = p_ev_full[ev, col]
    return pred_comb, pred_ta2


def run_abshodeh_joint_v4_integration(
    herat_ds: HeratV2Dataset,
    *,
    data_dir: str | Path = DEFAULT_DATA_DIR,
    tail_dir: str | Path = DEFAULT_TAIL_DIR,
    ohlcv_db_path: str | Path = DEFAULT_OHLCV_DB,
    cutoff_epoch: int = DEFAULT_CUTOFF_EPOCH,
    last_bar_epoch: int | None = DEFAULT_LAST_BAR_EPOCH,
    embargo_seconds: int = DEFAULT_EMBARGO_SECONDS,
    n_jobs: int = 12,
    seed: int = 0,
    progress: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    """Direct apples-to-apples Joint V4 test inside Abshodeh RentTime V2."""

    import tempfile
    from core.market_intelligence import bubble_lab_shadow as shadow
    from core.market_intelligence import offer_rent_time_v2 as rent_v2
    from core.market_intelligence.offer_rent_time_stream import load_offer_stream

    def _log(msg: str) -> None:
        if progress is not None:
            progress(msg)

    t0 = time.perf_counter()
    data_p = Path(data_dir)
    tail_p = Path(tail_dir)
    with tempfile.TemporaryDirectory(prefix="joint-v4-absh-") as tmp:
        has_tail = (tail_p / "offers.parquet").exists() and (tail_p / "quotes.parquet").exists()
        if has_tail:
            offers_pq, quotes_pq, _ = shadow.merge_archive_and_tail(data_p, tail_p, Path(tmp))
        else:
            offers_pq, quotes_pq = data_p / "offers.parquet", data_p / "quotes.parquet"
        _log("loading Abshodeh 10-day clean tape + dataset for Joint V4…")
        tape_clean, clean, _ = rent_v2.build_clean_tape_and_dataset(offers_pq, quotes_pq)
        offers = load_offer_stream(offers_pq, quotes_pq)

    keys = ("30m", "60m", "240m")
    price_keys = ("60m", "240m")
    dataset = rent_v2.build_rent_time_v2_dataset(
        stream=offers,
        ds_clean=clean,
        horizons=keys,
        seq_len=64,
        cutoff_epoch=int(cutoff_epoch),
    )
    bar_epochs = np.asarray(dataset.bar_end_epoch, dtype=np.int64)
    fit_rows, val_rows, _ = rent_v2._resolve_split(
        dataset, cutoff_epoch=int(cutoff_epoch), embargo_seconds=int(embargo_seconds), val_fraction=0.15
    )
    post = np.flatnonzero(bar_epochs > int(cutoff_epoch))
    if last_bar_epoch is not None:
        post = post[bar_epochs[post] <= int(last_bar_epoch)]

    _log(f"Abshodeh dataset aligned: n_bars={bar_epochs.size}, fit={fit_rows.size}, val={val_rows.size}, post={post.size}")

    bubble_arms, _ = rent_v2._fit_bubble_pattern_arms(
        dataset,
        tape_clean=tape_clean,
        tape_raw=tape_clean,
        ds_clean=clean,
        ds_raw=clean,
        train_idx=fit_rows,
        val_idx=val_rows,
        n_jobs=int(n_jobs),
        seed=int(seed),
        progress=progress,
    )
    bubble_v2_mat = np.asarray(bubble_arms["bubble_v2"], dtype=np.float64)

    ov_by_key = {k: np.asarray(dataset.labels[k].crosses_overnight, dtype=bool) for k in keys}
    w_full = rent_v2.recency_weights(
        bar_epochs, reference_epoch=int(bar_epochs[fit_rows[-1]]) if fit_rows.size else int(cutoff_epoch)
    )
    ml_arm = rent_v2.RentTimeMLV2(keys=keys, n_jobs=int(n_jobs), seed=int(seed)).fit(
        dataset.X,
        dataset.targets,
        fit_rows,
        val_rows=val_rows,
        sample_weight=w_full,
        crosses_overnight=ov_by_key,
    )
    rent_ml_mat = ml_arm.predict(dataset.X, crosses_overnight=ov_by_key)

    ta_signals, _ = rent_v2._frozen_ta_signals(
        ohlcv_db_path,
        bar_epochs,
        price_keys,
        cutoff_epoch=int(cutoff_epoch),
        train_idx=fit_rows,
        val_idx=val_rows,
        seed=int(seed),
        n_jobs=int(n_jobs),
        progress=progress,
    )

    _log("fitting bias-free OOF Herat Patterns+TA V2 LightGBM signals (60m & 240m)…")
    herat_oof_comb, herat_oof_ta2 = _fit_oof_herat_lgbm_signals(
        herat_ds, horizons=price_keys, seed=int(seed), n_jobs=int(n_jobs)
    )
    h_idx_on_a, h_fresh_on_a, _ = _asof_join_index(
        bar_epochs, herat_ds.bar_epoch, max_staleness_seconds=4 * 3600
    )
    safe_h = np.clip(h_idx_on_a, 0, max(herat_ds.bar_epoch.size - 1, 0))

    origin_price = np.where(
        np.isfinite(clean.channel_price_toman) & (clean.channel_price_toman > 0.0),
        np.asarray(clean.channel_price_toman, dtype=np.float64),
        np.nan,
    )
    parity_key = np.asarray(clean.parity_price_toman, dtype=np.float64)
    bubble_key = np.asarray(clean.bubble_bps, dtype=np.float64)
    columns = {k: i for i, k in enumerate(keys)}

    price_frames: dict[str, dict[str, Any]] = {}
    weights_diag: dict[str, Any] = {}

    def _fit_meta(mat: np.ndarray, ret: np.ndarray, val_ok: np.ndarray, ov: np.ndarray) -> tuple[np.ndarray, list[float], list[float]]:
        clean_mat = np.nan_to_num(mat, nan=0.0, posinf=0.0, neginf=0.0)
        k = clean_mat.shape[1]
        w_in = np.zeros(k, dtype=np.float64)
        w_in[0] = 1.0
        w_ov = w_in.copy()
        if val_ok.size:
            for sel, dst in ((~ov[val_ok], w_in), (ov[val_ok], w_ov)):
                ch = val_ok[sel]
                if ch.size >= 15:
                    dst[:] = _solve_shrunk_mae_weights(clean_mat[ch], ret[ch], min_weight_sum=0.0)
        pred_ret = np.where(ov, clean_mat @ w_ov, clean_mat @ w_in)
        return origin_price * np.exp(pred_ret / BPS), [round(float(v), 4) for v in w_in], [round(float(v), 4) for v in w_ov]

    for col_p, key in enumerate(price_keys):
        col = columns[key]
        ov = np.asarray(dataset.labels[key].crosses_overnight, dtype=bool)
        _tidx, target_price, returns = rent_v2._abshodeh_target_prices(dataset, key)
        val_ok = val_rows[np.isfinite(returns[val_rows])]

        b_v2 = np.nan_to_num(bubble_v2_mat[:, col], nan=0.0)
        r_ml = np.nan_to_num(rent_ml_mat[:, col], nan=0.0)
        h_v2 = np.where(h_fresh_on_a, herat_oof_comb[safe_h, col_p], 0.0)
        t_v2 = np.where(h_fresh_on_a, herat_oof_ta2[safe_h, col_p], 0.0)
        ta = ta_signals[key]
        clock = compute_causal_clock_prior(
            bar_epochs,
            _as_float(returns),
            np.where(
                np.asarray(dataset.labels[key].maturity_epoch, dtype=np.int64) > 0,
                np.asarray(dataset.labels[key].maturity_epoch, dtype=np.int64),
                np.iinfo(np.int64).max,
            ),
            half_life_days=float(HALF_LIFE_DAYS),
            prior_weight=float(PRIOR_WEIGHT),
        )

        p_jv2, jv2_win, jv2_wov = _fit_meta(
            np.column_stack([b_v2, ta["herat_rule"], ta["her_lgb"], ta["xau_lgb"], clock]),
            returns,
            val_ok,
            ov,
        )
        p_rep, rep_win, rep_wov = _fit_meta(
            np.column_stack([b_v2, h_v2, t_v2, ta["xau_lgb"], clock]),
            returns,
            val_ok,
            ov,
        )
        p_plus, plus_win, plus_wov = _fit_meta(
            np.column_stack([b_v2, ta["herat_rule"], h_v2, t_v2, ta["xau_lgb"], clock]),
            returns,
            val_ok,
            ov,
        )
        p_full, full_win, full_wov = _fit_meta(
            np.column_stack([b_v2, r_ml, ta["herat_rule"], h_v2, t_v2, ta["xau_lgb"], clock]),
            returns,
            val_ok,
            ov,
        )

        w_b_ta = rent_v2._fit_session_blend(b_v2, ta["herat_ens"], returns, val_ok, ov)
        p_b_ta = origin_price * np.exp(
            rent_v2._apply_session_blend(b_v2, ta["herat_ens"], w_b_ta, ov) / BPS
        )
        w_b_hv2 = rent_v2._fit_session_blend(b_v2, h_v2, returns, val_ok, ov)
        p_b_hv2 = origin_price * np.exp(
            rent_v2._apply_session_blend(b_v2, h_v2, w_b_hv2, ov) / BPS
        )

        weights_diag[key] = {
            "joint_v2_meta [bubble, rule, her_lgb, xau_lgb, clock]": {"intraday": jv2_win, "overnight": jv2_wov},
            "joint_v4_replace_herat [bubble, herat_v2, ta_v2, xau_lgb, clock]": {"intraday": rep_win, "overnight": rep_wov},
            "joint_v4_plus_herat [bubble, rule, herat_v2, ta_v2, xau_lgb, clock]": {"intraday": plus_win, "overnight": plus_wov},
            "joint_v4_with_rent_ml [bubble, rent_ml, rule, herat_v2, ta_v2, xau_lgb, clock]": {"intraday": full_win, "overnight": full_wov},
        }

        res_p = post[np.isfinite(target_price[post]) & np.isfinite(origin_price[post])]
        nonov_p = nonoverlapping_indices(bar_epochs, dataset.maturity[key], res_p)
        price_frames[key] = {
            "rows": res_p,
            "nonoverlapping": nonov_p,
            "actual": target_price,
            "origin": origin_price,
            "overnight": ov,
            "prices": {
                "joint_v2_meta": p_jv2,
                "joint_v4_replace_herat": p_rep,
                "joint_v4_plus_herat": p_plus,
                "joint_v4_with_rent_ml": p_full,
                "bubble_v2_ta_v1": p_b_ta,
                "bubble_v2_herat_v2": p_b_hv2,
                "ta_only_v1": origin_price * np.exp(np.asarray(ta["herat_ens"], dtype=np.float64) / BPS),
                "herat_v2_only": origin_price * np.exp(h_v2 / BPS),
                "bubble_v2_only": parity_key * np.exp((bubble_key + b_v2) / BPS),
            },
        }

    eval_models = (
        "joint_v2_meta",
        "joint_v4_replace_herat",
        "joint_v4_plus_herat",
        "joint_v4_with_rent_ml",
        "bubble_v2_herat_v2",
        "bubble_v2_ta_v1",
        "herat_v2_only",
        "ta_only_v1",
        "bubble_v2_only",
    )

    def _score_group(rows_map: Mapping[str, np.ndarray]) -> list[dict[str, Any]]:
        out_rows: list[dict[str, Any]] = []
        for m in eval_models:
            errs, zeros, hits = [], [], []
            for k, r in rows_map.items():
                if r.size == 0:
                    continue
                f = price_frames[k]
                ori = f["origin"][r]
                act = f["actual"][r]
                prd = f["prices"][m][r]
                ok = np.isfinite(ori) & np.isfinite(act) & np.isfinite(prd)
                if not ok.any():
                    continue
                e = np.abs(prd[ok] - act[ok])
                z = np.abs(act[ok] - ori[ok])
                errs.append(e)
                zeros.append(z)
                nz = z > 1.0
                if nz.any():
                    hits.append(((prd[ok][nz] - ori[ok][nz]) * (act[ok][nz] - ori[ok][nz]) > 0.0).astype(np.float64))
            if not errs:
                continue
            all_e = np.concatenate(errs)
            all_z = np.concatenate(zeros)
            all_h = np.concatenate(hits) if hits else np.zeros(0, dtype=np.float64)
            mae = float(np.mean(all_e))
            z_mae = float(np.mean(all_z))
            p95 = float(np.percentile(all_e, 95))
            skill = 100.0 * (1.0 - mae / z_mae) if z_mae > EPS else 0.0
            out_rows.append(
                {
                    "model": m,
                    "label_fa": HERAT_MODEL_LABELS_FA.get(m, m),
                    "mae_toman": round(mae, 0),
                    "zero_mae_toman": round(z_mae, 0),
                    "p95_err_toman": round(p95, 0),
                    "skill_pct": round(skill, 2),
                    "dir_pct": round(100.0 * float(np.mean(all_h)) if all_h.size else 0.0, 1),
                    "n": int(all_e.size),
                }
            )
        out_rows.sort(key=lambda x: (x["mae_toman"], -x["dir_pct"]))
        for rk, item in enumerate(out_rows, start=1):
            item["rank"] = rk
        return out_rows

    group_maps: dict[str, dict[str, np.ndarray]] = {
        "all (60m+240m)": {k: price_frames[k]["rows"] for k in price_keys},
        "60m": {"60m": price_frames["60m"]["rows"]},
        "240m": {"240m": price_frames["240m"]["rows"]},
        "intraday": {k: price_frames[k]["rows"][~price_frames[k]["overnight"][price_frames[k]["rows"]]] for k in price_keys},
        "overnight": {k: price_frames[k]["rows"][price_frames[k]["overnight"][price_frames[k]["rows"]]] for k in price_keys},
        "nonoverlapping": {k: price_frames[k]["nonoverlapping"] for k in price_keys},
    }
    group_leaderboards = {g: _score_group(rm) for g, rm in group_maps.items()}
    _log(f"Direct Joint V4 Abshodeh integration finished in {time.perf_counter() - t0:.1f}s")
    return {
        "available": True,
        "mode": "direct_full_integration",
        "leaderboard": group_leaderboards["all (60m+240m)"],
        "group_leaderboards": group_leaderboards,
        "weights": weights_diag,
    }


def evaluate_abshodeh_joint_v4(
    herat_ds: HeratV2Dataset,
    herat_preds: Mapping[str, np.ndarray],
    *,
    v2_dir: Path = DEFAULT_V2_OUTPUT_DIR,
    v3_dir: Path = DEFAULT_V3_OUTPUT_DIR,
) -> dict[str, Any]:
    """Benchmark Joint V4 (upgraded Herat + TA V2) vs frozen Joint V2 & Joint V3 GPU."""

    pq_v3 = Path(v3_dir) / "predictions_v3_gpu_10d.parquet"
    pq_v2 = Path(v2_dir) / "predictions_v2_10d.parquet"
    pq_path = pq_v3 if pq_v3.exists() else pq_v2
    if not pq_path.exists():
        return {"available": False, "reason": "missing v2/v3 parquet"}

    import pyarrow.parquet as pq

    table = pq.read_table(pq_path)
    modes = table["mode"].to_pylist()
    hs = table["horizon"].to_pylist()
    epochs_c = table["epoch"].to_pylist()
    models_c = table["model"].to_pylist()
    vals_c = table["value"].to_pylist()
    actuals_c = table["actual"].to_pylist() if "actual" in table.column_names else [None] * len(modes)

    absh_5m = herat_ds.bars_5m.get("ABSHODEH_PAPER_TOMORROW")
    if absh_5m is None or absh_5m.n_bars == 0:
        return {"available": False, "reason": "missing ABSHODEH_PAPER_TOMORROW 5m bars"}

    ep_to_absh = {int(e): i for i, e in enumerate(absh_5m.bar_epoch.tolist())}
    price_by_hm: dict[tuple[str, str], dict[int, float]] = {}
    actual_by_h: dict[str, dict[int, float]] = {"60m": {}, "240m": {}}
    origin_by_h: dict[str, dict[int, float]] = {"60m": {}, "240m": {}}
    for md, h, ep, mod, val, act in zip(modes, hs, epochs_c, models_c, vals_c, actuals_c):
        if md != "price" or h not in ("60m", "240m"):
            continue
        ep_i = int(ep)
        if val is not None:
            v_f = float(val)
            if math.isfinite(v_f):
                price_by_hm.setdefault((str(h), str(mod)), {})[ep_i] = v_f
        if act is not None and ep_i not in actual_by_h[str(h)]:
            a_f = float(act)
            if math.isfinite(a_f):
                actual_by_h[str(h)][ep_i] = a_f
        if ep_i not in origin_by_h[str(h)] and ep_i in ep_to_absh:
            origin_by_h[str(h)][ep_i] = float(absh_5m.close[ep_to_absh[ep_i]])

    price_by_hm[("60m", "actual")] = actual_by_h["60m"]
    price_by_hm[("240m", "actual")] = actual_by_h["240m"]
    price_by_hm[("60m", "origin")] = origin_by_h["60m"]
    price_by_hm[("240m", "origin")] = origin_by_h["240m"]

    eval_by_h: dict[str, list[int]] = {}
    for h in ("60m", "240m"):
        eps = sorted(actual_by_h[h].keys())
        eval_by_h[h] = eps
    if not eval_by_h["60m"] and not eval_by_h["240m"]:
        return {"available": False, "reason": "empty eval epochs"}

    # Align Herat forecasts + gold context onto Abshodeh bars strictly causally
    h_ep = herat_ds.bar_epoch
    a_ep = absh_5m.bar_epoch
    a_cl = absh_5m.close
    h_idx_on_a, h_fresh_on_a, _ = _asof_join_index(a_ep, h_ep, max_staleness_seconds=4 * 3600)
    safe_h = np.clip(h_idx_on_a, 0, max(h_ep.size - 1, 0))
    day_a, _hr_a, _wd_a, _jd_a = _tehran_calendar(a_ep)

    def _dom_col(name: str) -> np.ndarray:
        if name not in herat_ds.domain_names:
            return np.zeros(a_ep.size, dtype=np.float64)
        idx_c = herat_ds.domain_names.index(name)
        return np.where(h_fresh_on_a, _as_float(herat_ds.domain_X[safe_h, idx_c]), 0.0)

    def _absh_targets(sec: int, max_slip: int) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
        n_a = a_ep.size
        ret = np.full(n_a, np.nan, dtype=np.float64)
        mat_ep = np.full(n_a, np.iinfo(np.int64).max, dtype=np.int64)
        ov = np.zeros(n_a, dtype=bool)
        j = np.searchsorted(a_ep, a_ep + sec, side="left")
        sj = np.clip(j, 0, max(n_a - 1, 0))
        ok = (j < n_a) & ((a_ep[sj] - (a_ep + sec)) <= max_slip) & (a_cl > 0) & (a_cl[sj] > 0)
        ret[ok] = BPS * np.log(a_cl[sj][ok] / a_cl[ok])
        mat_ep[ok] = a_ep[sj][ok]
        ov[ok] = (day_a[sj][ok] != day_a[ok]) | ((a_ep[sj][ok] - a_ep[ok]) > (sec + 3600))
        return ret, mat_ep, ov

    a_pre = np.flatnonzero(a_ep <= herat_ds.cutoff_epoch)
    split_pos = max(int(0.82 * a_pre.size), 20)
    val_start = int(a_ep[a_pre[min(split_pos, max(a_pre.size - 1, 0))]]) if a_pre.size else herat_ds.cutoff_epoch
    a_val = a_pre[a_ep[a_pre] >= val_start]

    h_col_map = {h: i for i, h in enumerate(HERAT_HORIZONS)}
    bub_cur = _dom_col("gold_implied_herat_bubble_bps")
    xau_1h = _dom_col("xau_ret_1h_bps")
    xau_4h = _dom_col("xau_ret_4h_bps")

    joint_v4_preds: dict[str, dict[int, float]] = {"60m": {}, "240m": {}}
    joint_v4_cpu_preds: dict[str, dict[int, float]] = {"60m": {}, "240m": {}}
    weights_diag: dict[str, Any] = {}

    for h, sec, slip in (("60m", 3600, 1800), ("240m", 14400, 7200)):
        c_h = h_col_map[h]
        ret, mat_ep, ov = _absh_targets(sec, slip)
        clock = compute_causal_clock_prior(
            a_ep, _as_float(ret), mat_ep, half_life_days=HALF_LIFE_DAYS, prior_weight=PRIOR_WEIGHT
        )

        sig_super = np.where(h_fresh_on_a, _as_float(herat_preds["herat_v2_super_ensemble"][safe_h, c_h]), 0.0)
        sig_lgbm = np.where(h_fresh_on_a, _as_float(herat_preds["herat_patterns_plus_ta_v2_lgbm"][safe_h, c_h]), 0.0)
        sig_cpu_lin = np.where(h_fresh_on_a, _as_float(herat_preds["herat_patterns_plus_ta_v2_linear"][safe_h, c_h]), 0.0)
        sig_pat = np.where(h_fresh_on_a, _as_float(herat_preds["herat_patterns_only"][safe_h, c_h]), 0.0)
        sig_ta2 = np.where(h_fresh_on_a, _as_float(herat_preds["ta_v2_only"][safe_h, c_h]), 0.0)
        sig_v1 = np.where(h_fresh_on_a, _as_float(herat_preds["ta_v1_baseline"][safe_h, c_h]), 0.0)

        oos_eps = eval_by_h[h]
        row_map = {ep: ep_to_absh.get(ep) for ep in oos_eps}

        # Standalone pre-cutoff Abshodeh return model fed by upgraded Herat V2 + TA V2 + clock + bubble mean-reversion
        bub_rev = -0.15 * bub_cur
        X_full = np.column_stack([sig_lgbm, sig_super, sig_ta2, sig_cpu_lin, sig_pat, bub_rev, 0.25 * xau_1h, 0.25 * xau_4h, clock])
        ok_v = a_val[np.isfinite(ret[a_val])]
        w_in = np.zeros(X_full.shape[1])
        w_ov = np.zeros(X_full.shape[1])
        for sess, sel, dst_w in (("intraday", ~ov[ok_v], w_in), ("overnight", ov[ok_v], w_ov)):
            ch = ok_v[sel]
            if ch.size >= 15:
                dst_w[:] = _solve_shrunk_mae_weights(X_full[ch], ret[ch], min_weight_sum=0.0)
        delta_herat_only = np.where(ov, X_full @ w_ov, X_full @ w_in)

        # Incremental improvement delta_upgrade = sig_lgbm - sig_v1, shrunk strictly on val_rows vs residual
        upgrade_sig = sig_lgbm - sig_v1
        base_linear = np.column_stack([sig_v1, bub_rev, clock])
        wb_in = np.zeros(base_linear.shape[1])
        wb_ov = np.zeros(base_linear.shape[1])
        for sess, sel, dst_w in (("intraday", ~ov[ok_v], wb_in), ("overnight", ov[ok_v], wb_ov)):
            ch = ok_v[sel]
            if ch.size >= 15:
                dst_w[:] = _solve_shrunk_mae_weights(base_linear[ch], ret[ch], min_weight_sum=0.0)
        base_ret_val = np.where(ov, base_linear @ wb_ov, base_linear @ wb_in)
        resid_val = ret - base_ret_val
        a_upg_in = _fit_shrinkage(upgrade_sig, resid_val, ok_v[~ov[ok_v]])
        a_upg_ov = _fit_shrinkage(upgrade_sig, resid_val, ok_v[ov[ok_v]])
        adj_ret = np.where(ov, a_upg_ov, a_upg_in) * upgrade_sig

        weights_diag[h] = {
            "pure_intraday": [round(float(x), 4) for x in w_in],
            "pure_overnight": [round(float(x), 4) for x in w_ov],
            "upgrade_alpha_intraday": round(a_upg_in, 4),
            "upgrade_alpha_overnight": round(a_upg_ov, 4),
        }

        base_jv2 = price_by_hm.get((h, "joint_v2_meta"), {})
        base_orig = origin_by_h.get(h, {})
        for ep in oos_eps:
            ai = row_map.get(ep)
            jv2_p = base_jv2.get(ep)
            orig_p = base_orig.get(ep)
            if ai is None or orig_p is None or orig_p <= 0.0:
                continue
            joint_v4_preds[h][ep] = orig_p * math.exp(float(delta_herat_only[ai]) / BPS)
            if jv2_p is not None and jv2_p > 0.0:
                jv2_ret = BPS * math.log(jv2_p / orig_p)
                joint_v4_cpu_preds[h][ep] = orig_p * math.exp((jv2_ret + float(adj_ret[ai])) / BPS)

    # Pooled 60m+240m leaderboard comparing baselines & Joint V4 cleanly
    compare_models = [
        "joint_v2_meta",
        "joint_v3_gpu_meta",
        "rent_neural_ta",
        "ta_only",
        "bubble_v2_ta",
        "bubble_v2",
        "joint_v4_herat_ta_v2_full",
        "joint_v4_herat_ta_v2_cpu",
    ]
    all_rows: dict[str, dict[str, list[float]]] = {m: {"err": [], "zero": [], "p95": []} for m in compare_models}
    for m in ("joint_v4_herat_ta_v2_full", "joint_v4_herat_ta_v2_cpu"):
        src = joint_v4_preds if m == "joint_v4_herat_ta_v2_full" else joint_v4_cpu_preds
        for h in ("60m", "240m"):
            price_by_hm[(h, m)] = src[h]

    leaderboard: list[dict[str, Any]] = []
    for m in compare_models:
        errs: list[float] = []
        zeros: list[float] = []
        hits: list[float] = []
        for h in ("60m", "240m"):
            act_map = price_by_hm.get((h, "actual"), {})
            ori_map = price_by_hm.get((h, "origin"), {})
            mod_map = price_by_hm.get((h, m), {})
            for ep, act_v in act_map.items():
                ori_v = ori_map.get(ep)
                pred_v = mod_map.get(ep)
                if ori_v is None or pred_v is None:
                    continue
                errs.append(abs(pred_v - act_v))
                zeros.append(abs(act_v - ori_v))
                if abs(act_v - ori_v) > 1.0:
                    hits.append(1.0 if (pred_v - ori_v) * (act_v - ori_v) > 0.0 else 0.0)
        if not errs:
            continue
        arr_e = np.asarray(errs, dtype=np.float64)
        arr_z = np.asarray(zeros, dtype=np.float64)
        mae = float(np.mean(arr_e))
        z_mae = float(np.mean(arr_z))
        p95 = float(np.percentile(arr_e, 95))
        skill = 100.0 * (1.0 - mae / z_mae) if z_mae > EPS else 0.0
        leaderboard.append(
            {
                "model": m,
                "label_fa": HERAT_MODEL_LABELS_FA.get(m, m),
                "mae_toman": round(mae, 0),
                "zero_mae_toman": round(z_mae, 0),
                "p95_err_toman": round(p95, 0),
                "skill_pct": round(skill, 2),
                "dir_pct": round(100.0 * float(np.mean(hits)) if hits else 0.0, 1),
                "n": int(arr_e.size),
            }
        )
    leaderboard.sort(key=lambda r: r["mae_toman"])
    for rk, row in enumerate(leaderboard, start=1):
        row["rank"] = rk

    return {
        "available": True,
        "leaderboard": leaderboard,
        "weights": weights_diag,
        "series": {
            "joint_v4_herat_ta_v2_full": joint_v4_preds,
            "joint_v4_herat_ta_v2_cpu": joint_v4_cpu_preds,
            "joint_v2_meta": {h: price_by_hm.get((h, "joint_v2_meta"), {}) for h in ("60m", "240m")},
            "actual": {h: price_by_hm.get((h, "actual"), {}) for h in ("60m", "240m")},
        },
    }


def evaluate_herat_pattern_ta_v2_10d(
    *,
    ohlcv_db_path: str | Path = DEFAULT_OHLCV_DB,
    gpu_outputs_dir: str | Path | None = None,
    v2_results_dir: str | Path = DEFAULT_V2_OUTPUT_DIR,
    v3_results_dir: str | Path = DEFAULT_V3_OUTPUT_DIR,
    output_dir: str | Path = DEFAULT_OUTPUT_DIR,
    cutoff_epoch: int = DEFAULT_CUTOFF_EPOCH,
    last_bar_epoch: int | None = DEFAULT_LAST_BAR_EPOCH,
    embargo_seconds: int = DEFAULT_EMBARGO_SECONDS,
    n_jobs: int = 12,
    seed: int = 0,
    include_joint_v4: bool = True,
    use_full_joint_v4: bool = False,
    dataset_override: HeratV2Dataset | None = None,
    progress: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    """Run full Herat pattern discovery + CPU/GPU TA V2 + Joint V4 benchmark."""

    def _log(msg: str) -> None:
        if progress is not None:
            progress(msg)

    t0 = time.perf_counter()
    ds = dataset_override or build_herat_v2_dataset(
        ohlcv_db_path,
        cutoff_epoch=cutoff_epoch,
        last_bar_epoch=last_bar_epoch,
        embargo_seconds=embargo_seconds,
    )
    horizons = HERAT_HORIZONS
    n = ds.bar_epoch.size
    _log(
        f"Herat dataset ready: n_bars={n}, features={ds.X_all.shape[1]}, "
        f"fit={ds.fit_rows.size}, val={ds.val_rows.size}, eval={ds.eval_rows.size}"
    )

    preds: dict[str, np.ndarray] = {}
    preds["zero_return"] = np.zeros((n, len(horizons)), dtype=np.float64)

    _log("fitting TA V1 baseline on 5m Herat bars…")
    preds["ta_v1_baseline"] = _fit_ta_v1_baseline(
        ds.X_all, ds.all_names, ds.targets, ds.fit_rows, ds.val_rows, horizons, seed=seed, n_jobs=n_jobs
    )

    dom_pat_X = np.hstack([ds.domain_X, ds.pattern_X])
    _log("fitting Herat Patterns-Only (linear + regularized LGBM)…")
    preds["herat_patterns_only"] = 0.5 * _fit_session_huber_ridge(
        dom_pat_X, ds.targets, ds.fit_rows, ds.val_rows, horizons
    ) + 0.5 * _fit_session_lgbm(
        dom_pat_X, ds.targets, ds.fit_rows, ds.val_rows, horizons, seed=seed + 10, n_jobs=n_jobs
    )

    _log("fitting TA V2-Only (MTF+VWAP+PDH/PDL+Squeeze+Round)…")
    preds["ta_v2_only"] = 0.5 * _fit_session_huber_ridge(
        ds.ta_v2_X, ds.targets, ds.fit_rows, ds.val_rows, horizons
    ) + 0.5 * _fit_session_lgbm(
        ds.ta_v2_X, ds.targets, ds.fit_rows, ds.val_rows, horizons, seed=seed + 20, n_jobs=n_jobs
    )

    _log("fitting Complementary Patterns + TA V2 (Linear & LGBM)…")
    preds["herat_patterns_plus_ta_v2_linear"] = _fit_session_huber_ridge(
        ds.X_all, ds.targets, ds.fit_rows, ds.val_rows, horizons, alphas=(500.0, 2000.0, 10000.0, 50000.0)
    )
    preds["herat_patterns_plus_ta_v2_lgbm"] = _fit_session_lgbm(
        ds.X_all, ds.targets, ds.fit_rows, ds.val_rows, horizons, seed=seed + 30, n_jobs=n_jobs
    )

    eff_gpu_dir = Path(gpu_outputs_dir) if gpu_outputs_dir else Path(output_dir) / "gpu_outputs"
    gpu_preds, gpu_notes = _load_herat_gpu_predictions(
        eff_gpu_dir,
        bar_epoch=ds.bar_epoch,
        val_rows=ds.val_rows,
        eval_rows=ds.eval_rows,
        horizons=horizons,
    )
    preds.update(gpu_preds)

    super_arms = [
        m
        for m in (
            "herat_patterns_only",
            "ta_v2_only",
            "herat_patterns_plus_ta_v2_linear",
            "herat_patterns_plus_ta_v2_lgbm",
            "herat_chronos2_gpu",
            "herat_conv_transformer_gpu",
        )
        if m in preds
    ]
    _log(f"fitting Super Ensemble across {super_arms}…")
    super_pred, super_info = _fit_herat_super_ensemble(
        preds, super_arms, ds.targets, ds.val_rows, horizons
    )
    preds["herat_v2_super_ensemble"] = super_pred

    active_models = [m for m in HERAT_MODEL_ORDER if m in preds]

    # Evaluation groups
    ev = ds.eval_rows
    groups: dict[str, dict[str, np.ndarray]] = {f"all ({'+'.join(horizons)})": {}}
    nonov_map: dict[str, np.ndarray] = {}
    intraday_map: dict[str, np.ndarray] = {}
    overnight_map: dict[str, np.ndarray] = {}

    for h in horizons:
        th = ds.targets[h]
        ok = ev[np.isfinite(th.target_bps[ev]) & np.isfinite(th.target_price[ev])]
        groups[f"all ({'+'.join(horizons)})"][h] = ok
        groups[h] = {h: ok}
        mat_arr = np.where(th.maturity_epoch > 0, th.maturity_epoch, ds.bar_epoch)
        nonov_map[h] = nonoverlapping_indices(ds.bar_epoch, mat_arr, ok)
        ov = np.asarray(th.crosses_overnight, dtype=bool)
        intraday_map[h] = ok[~ov[ok]]
        overnight_map[h] = ok[ov[ok]]
    groups["intraday"] = intraday_map
    groups["overnight"] = overnight_map
    groups["nonoverlapping"] = nonov_map

    leaderboards = {
        g: _eval_herat_group(rmap, preds, active_models, ds, horizons)
        for g, rmap in groups.items()
    }
    for g, rows in leaderboards.items():
        if rows:
            top = rows[0]
            _log(
                f"Herat [{g}]: #{1} {top['model']} MAE={top['mae_bps']} bps "
                f"({top['mae_toman']} T) skill={top['skill_pct']}% dir={top['dir_pct']}%"
            )

    if not include_joint_v4:
        joint_v4 = {"available": False}
    elif use_full_joint_v4:
        joint_v4 = run_abshodeh_joint_v4_integration(
            ds,
            ohlcv_db_path=ohlcv_db_path,
            cutoff_epoch=cutoff_epoch,
            last_bar_epoch=last_bar_epoch,
            embargo_seconds=embargo_seconds,
            n_jobs=int(n_jobs),
            seed=int(seed),
            progress=progress,
        )
    else:
        joint_v4 = evaluate_abshodeh_joint_v4(
            ds, preds, v2_dir=Path(v2_results_dir), v3_dir=Path(v3_results_dir)
        )
    if joint_v4.get("available") and joint_v4.get("leaderboard"):
        top4 = joint_v4["leaderboard"][0]
        _log(
            f"Abshodeh Joint V4 leaderboard #1: {top4['model']} MAE={top4['mae_toman']} T "
            f"skill={top4['skill_pct']}% dir={top4['dir_pct']}%"
        )

    # Compact OOS series for chart rendering
    chart_epochs = [int(ep) for ep in ds.bar_epoch[ev].tolist()]
    chart_series: dict[str, Any] = {
        "epochs": chart_epochs,
        "origin_price": [round(float(ds.close[i]), 2) for i in ev.tolist()],
        "horizons": {},
        "joint_v4": joint_v4.get("series") or {},
        "model_meta": {
            m: {
                "label_fa": HERAT_MODEL_LABELS_FA.get(m, m),
                "kind": HERAT_MODEL_KINDS.get(m, "model"),
                "color": HERAT_SERIES_COLORS.get(m, "#94a3b8"),
            }
            for m in active_models
        },
    }
    for col, h in enumerate(horizons):
        th = ds.targets[h]
        act_bps = [round(float(th.target_bps[i]), 2) if np.isfinite(th.target_bps[i]) else None for i in ev.tolist()]
        act_px = [round(float(th.target_price[i]), 1) if np.isfinite(th.target_price[i]) else None for i in ev.tolist()]
        m_bps: dict[str, list[float]] = {}
        m_px: dict[str, list[float]] = {}
        for m in active_models:
            pb = _as_float(preds[m][ev, col])
            pp = ds.close[ev] * np.exp(pb / BPS)
            m_bps[m] = [round(float(v), 2) for v in pb.tolist()]
            m_px[m] = [round(float(v), 1) for v in pp.tolist()]
        chart_series["horizons"][h] = {
            "actual_bps": act_bps,
            "actual_price": act_px,
            "models_bps": m_bps,
            "models_price": m_px,
        }

    return {
        "study": "herat_pattern_ta_v2_10d",
        "generated_at_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "generated_at_epoch": int(time.time()),
        "cutoff_epoch": int(ds.cutoff_epoch),
        "last_bar_epoch": int(ds.last_bar_epoch),
        "embargo_seconds": int(ds.embargo_seconds),
        "n_bars": int(n),
        "feature_counts": {
            "herat_domain": len(ds.domain_names),
            "ta_v2": len(ds.ta_v2_names),
            "patterns": len(ds.pattern_names),
            "total": len(ds.all_names),
        },
        "splits": {
            "n_fit": int(ds.fit_rows.size),
            "n_val": int(ds.val_rows.size),
            "n_eval": int(ds.eval_rows.size),
        },
        "horizons": list(horizons),
        "gpu_models": gpu_notes,
        "super_ensemble": super_info,
        "pattern_discovery": ds.pattern_discovery,
        "leaderboards": leaderboards,
        "joint_v4_abshodeh": {k: v for k, v in joint_v4.items() if k != "series"},
        "chart_series": chart_series,
        "timing_seconds": {"eval_total": round(time.perf_counter() - t0, 2)},
    }
