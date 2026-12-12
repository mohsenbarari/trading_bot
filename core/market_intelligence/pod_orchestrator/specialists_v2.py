"""V2 deep specialist pods (``pod_bus_v2``).

Four orthogonal specialists replace the thin V1 orderflow wrapper:

* :func:`run_market_regime_pod` - contextual market-regime detector.
* :func:`run_offer_microstructure_pod` - 100% pure offer-by-offer relational and
  sequence microstructure (no clock, no bubble, no cross-asset columns).
* :func:`run_regime_time_pod` - 100% pure Market-Regime x Tehran calendar
  specialist with hierarchical empirical-Bayes shrinkage.
* :func:`run_cross_asset_leadlag_pod` - cross-asset lead-lag & term structure.

Every feature function is strictly causal: row ``i`` only ever reads data at or
before ``i``, so perturbing any later observation cannot change an earlier row.
Every pod fails open: a missing bundle/parquet/database degrades that pod only.
"""

from __future__ import annotations

import math
import pickle
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Mapping, Sequence

import numpy as np

from core.market_intelligence.bubble_lab_calendar import TEHRAN_TZ
from core.market_intelligence.bubble_lab_tape import (
    OTHER_SUBMARKET,
    SUBMARKET_CODES,
    causal_despike_offers,
    load_offer_frame,
)
from core.market_intelligence.bubble_shadow_dashboard_reader import (
    _gregorian_to_jalali,
)
from core.market_intelligence.bubble_ta_finetune_v2 import fit_lightgbm_l1
from core.market_intelligence.herat_pattern_ta_v2 import (
    HERAT_TIMEFRAME_SECONDS,
    shift_bars_to_close_epoch,
)
from core.market_intelligence.offer_rent_time_stream import (
    RENT_MODS,
    OfferRentStream,
    build_offer_state_features,
)
from core.market_intelligence.offer_rent_time_v2 import (
    _fit_shrinkage,
    build_causal_offer_sequence_tensor,
    build_offer_bar_features,
    fit_rare_ending_threshold,
)
from core.market_intelligence.pod_orchestrator.bus import (
    open_readonly_sqlite,
    write_json_atomic,
)
from core.market_intelligence.pod_orchestrator.contracts import (
    DEFAULT_BUBBLE_OFFERS_PARQUET,
    DEFAULT_BUBBLE_SHADOW_LEDGER,
    DEFAULT_LEADLAG_BUNDLE,
    DEFAULT_MARKET_REGIME,
    DEFAULT_OFFER_MICRO_BUNDLE,
    DEFAULT_OHLCV_DB,
    DEFAULT_REGIME_BUNDLE,
    DEFAULT_REGIME_TIME_BUNDLE,
    HORIZON_MINUTES,
    HORIZON_SECONDS,
    MARKET_REGIME_LABELS_FA,
    MARKET_REGIMES,
    POD_HORIZONS,
    PodHealth,
    PodSignal,
    classify_freshness_status,
    crosses_tehran_overnight,
    direction_from_bps,
    pod_label_fa,
    pod_role_fa,
    utc_now_iso,
)
from core.market_intelligence.ta_lab_data import AssetBars, load_asset_bars

BPS = 10_000.0
STALE_AFTER_SECONDS = 1_800
BAR_5M_SECONDS = 300
REGIME_TAIL_BARS = 2_016  # ~7 days of 5m bars
SEQ_WINDOW = 256
REL_PRICE_SCALE = 50.0

MARKET_REGIME_FEATURE_NAMES: tuple[str, ...] = (
    "ret_1h",
    "ret_4h",
    "ret_24h",
    "vol_2h",
    "vol_24h",
    "vol_ratio",
    "z_trend_4h",
    "bubble_z_288",
    "cross_divergence",
)

#: The 84 pure offer-by-offer columns of ``gpu_v3_snapshot.npz`` (indices
#: ``0..83``).  ``bubble_vs_spot_bps`` (index 84) plus every bubble/calendar
#: column is deliberately excluded so this specialist stays orthogonal.
PURE_OFFER_BASE_COLUMNS: tuple[str, ...] = (
    "dt_prev_s",
    "same_sec_cluster_size",
    "side_flip_rate_60s",
    "side_flip_rate_300s",
    "same_side_streak_last",
    "same_side_streak_max_60s",
    "same_side_streak_max_300s",
    "same_qty_streak_last",
    "same_qty_streak_max_60s",
    "same_qty_streak_max_300s",
    "same_price_streak_last",
    "same_price_streak_max_60s",
    "same_price_streak_max_300s",
    "same_ending_streak_last",
    "same_ending_streak_max_60s",
    "same_ending_streak_max_300s",
    "same_submarket_streak_last",
    "same_submarket_streak_max_60s",
    "same_submarket_streak_max_300s",
    "dup_1s",
    "dup_5s",
    "dup_15s",
    "dup_60s",
    "dup_300s",
    "velocity_10s",
    "velocity_60s",
    "velocity_300s",
    "ofi_count_15s",
    "ofi_qty_15s",
    "ofi_count_60s",
    "ofi_qty_60s",
    "ofi_count_300s",
    "ofi_qty_300s",
    "ofi_count_900s",
    "ofi_qty_900s",
    "share_lot1_60s",
    "share_lot2_60s",
    "share_lot3_60s",
    "ofi_lot3_60s",
    "share_lot1_300s",
    "share_lot2_300s",
    "share_lot3_300s",
    "ofi_lot3_300s",
    "last_lot1",
    "last_lot2",
    "last_lot3",
    "last_lot_gt3",
    "consec_lot3_max_300s",
    "share_nonround_100k_60s",
    "share_nonround_100k_300s",
    "share_nonround_50k_60s",
    "share_nonround_50k_300s",
    "share_nonround_10k_60s",
    "share_nonround_10k_300s",
    "share_nonround_5k_60s",
    "share_nonround_5k_300s",
    "rare_ending_freq_60s",
    "rare_ending_freq_300s",
    "cond_count_60s",
    "cond_share_60s",
    "cond_ofi_60s",
    "cond_count_300s",
    "cond_share_300s",
    "cond_ofi_300s",
    "cond_count_900s",
    "cond_share_900s",
    "cond_spread_vs_spot_bps_60s",
    "cond_spread_vs_spot_bps_300s",
    "cond_spread_vs_spot_bps_900s",
    "share_phys_tmr_300s",
    "share_phys_tmr_900s",
    "spread_phys_tmr_vs_spot_bps",
    "share_pn_tdy_300s",
    "share_pn_tdy_900s",
    "spread_pn_tdy_vs_spot_bps",
    "share_swim_tmr_300s",
    "share_swim_tmr_900s",
    "spread_swim_tmr_vs_spot_bps",
    "share_rev_tmr_300s",
    "share_rev_tmr_900s",
    "spread_rev_tmr_vs_spot_bps",
    "share_phys_tdy_300s",
    "share_phys_tdy_900s",
    "spread_phys_tdy_vs_spot_bps",
)
PURE_OFFER_COLUMN_COUNT = len(PURE_OFFER_BASE_COLUMNS)

OFFER_RELATIONAL_FEATURE_NAMES: tuple[str, ...] = (
    "buy_price_chase_32",
    "sell_undercut_pressure_32",
    "net_quote_step_16",
    "net_quote_step_32",
    "net_quote_step_64",
    "step_accel_16_vs_64",
    "rel_price_mean_64",
    "rel_price_std_64",
    "dt_accel_16_vs_128",
    "arrival_rate_16_vs_64",
    "signed_burst_accel_32",
    "same_sec_signed_pressure_32",
    "buy_absorption_32",
    "sell_absorption_32",
    "price_impact_per_lot_32",
    "qty_ratio_16_vs_128",
    "qty_ratio_32_vs_64",
    "buy_large_lot_share_64",
    "sell_large_lot_share_64",
    "same_qty_signed_32",
    "coded_10k_signed_64",
    "coded_100k_signed_64",
    "dup5s_signed_32",
    "rare_ending_signed_64",
    "cond_signed_32",
    "cond_rel_price_bias_64",
    "non_spot_vs_spot_ofi_64",
    "p_buy_given_buy_64",
    "p_sell_given_sell_64",
    "side_autocorr_64",
    "flip_accel_16_vs_64",
)

#: Channel contract of ``seq_cont`` (from ``_per_offer_sequence_fields``).
SEQ_CH_DT = 0
SEQ_CH_AGE = 1
SEQ_CH_SIDE = 2
SEQ_CH_QTY = 3
SEQ_CH_SUBMARKET = 4
SEQ_CH_COND = 5
SEQ_CH_SPOT = 6
SEQ_CH_BUBBLE = 7
SEQ_CH_REL_PRICE = 8
SEQ_CH_NONROUND_100K = 9
SEQ_CH_NONROUND_10K = 10
SEQ_CH_DUP_5S = 11
SEQ_CH_QTY_STREAK = 12
SEQ_CH_SEC_CLUSTER = 13

#: Categorical id vocabularies (``seq_side`` / ``seq_quantity``).
SEQ_SIDE_BUY = 2
SEQ_SIDE_SELL = 1

MARKET_REGIME_BUNDLE_SCHEMA = "market_regime_v2_bundle_v1"
OFFER_MICRO_BUNDLE_SCHEMA = "offer_microstructure_v2_bundle_v1"
REGIME_TIME_BUNDLE_SCHEMA = "regime_time_v2_bundle_v1"
LEADLAG_BUNDLE_SCHEMA = "cross_asset_leadlag_v2_bundle_v1"

#: Legacy 5m bar steps per pod horizon (30m / 60m / 240m).  Kept for external
#: imports/tests only: target labelling now uses
#: :func:`match_exact_horizon_targets`, so a market closure can never shift a
#: label onto the wrong bar.
HORIZON_STEPS_BARS: dict[str, int] = {"30m": 6, "60m": 12, "240m": 48}

#: Maximum accepted lateness when matching a target horizon to a real bar end.
#: Mirrors ``SETTLE_MATCH_TOLERANCE_SECONDS`` in ``bus.py``.
HORIZON_MATCH_TOLERANCE_SECONDS: int = 600


def match_exact_horizon_targets(
    epochs: np.ndarray,
    horizon_seconds: int,
    *,
    max_slip_seconds: int = HORIZON_MATCH_TOLERANCE_SECONDS,
) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Match every row to the first real bar at/after its exact elapsed horizon.

    ``epochs`` must be sorted (ascending).  For row ``i`` the target is
    ``epochs[i] + horizon_seconds``; the match is the first bar whose own epoch
    is at or after that target, accepted only while the slip (``bar - target``)
    stays inside ``[0, max_slip_seconds]``.  A row that would need a bar after
    the sample end, or that would have to skip a longer closure/gap, yields
    ``index = -1`` / ``epoch = -1`` / ``matched = False`` so it can never be
    labelled with a placeholder forward return.
    """

    values = np.asarray(epochs, dtype=np.int64).reshape(-1)
    n = int(values.size)
    if n == 0:
        return (
            np.zeros(0, dtype=np.int64),
            np.zeros(0, dtype=np.int64),
            np.zeros(0, dtype=bool),
        )
    target = values + int(horizon_seconds)
    j = np.searchsorted(values, target, side="left")
    in_bounds = j < n
    safe_j = np.minimum(j, max(n - 1, 0))
    slip = values[safe_j] - target
    matched = in_bounds & (slip >= 0) & (slip <= int(max_slip_seconds))
    return (
        np.where(matched, safe_j, -1).astype(np.int64),
        np.where(matched, values[safe_j], -1).astype(np.int64),
        matched.astype(bool),
    )


# ---------------------------------------------------------------------------
# Shared causal helpers
# ---------------------------------------------------------------------------


def _elapsed_ms(started: float) -> float:
    return round((time.perf_counter() - started) * 1000.0, 3)


def _safe_float(value: Any, default: float = 0.0) -> float:
    try:
        out = float(value)
    except (TypeError, ValueError):
        return default
    return out if math.isfinite(out) else default


def _clip(value: float, low: float, high: float) -> float:
    return float(min(max(value, low), high))


#: Convention marker for bundles trained with ``residual = actual - pred``.
RESIDUAL_CONVENTION_ACTUAL_MINUS_PRED = "actual_minus_pred"


def _apply_residual_band(
    pred_bps: float,
    band: Mapping[str, Any] | None,
    *,
    residual_convention: str | None,
) -> tuple[float, float]:
    """Turn a stored residual band into ``(p10_bps, p90_bps)`` around a prediction.

    Newer bundles store quantiles of ``actual - pred`` (``residual_convention ==
    "actual_minus_pred"``), so both edges are added to the point forecast. Legacy
    ``.pkl`` bundles on disk were trained with ``residual = pred - actual`` and
    carry no convention marker, so their quantiles are mirrored and subtracted at
    inference time (no retraining needed). The pair is always ordered so callers
    can never emit an inverted band.
    """

    payload = dict(band or {})
    low = _safe_float(payload.get("p10_bps"))
    high = _safe_float(payload.get("p90_bps"))
    pred = _safe_float(pred_bps)
    if str(residual_convention or "") == RESIDUAL_CONVENTION_ACTUAL_MINUS_PRED:
        p10 = pred + low
        p90 = pred + high
    else:
        # Legacy convention: ``pred - actual`` quantiles are flipped around pred.
        p10 = pred - high
        p90 = pred - low
    if p10 > p90:
        p10, p90 = p90, p10
    return float(p10), float(p90)


def _as_float(values: Any) -> np.ndarray:
    return np.nan_to_num(
        np.asarray(values, dtype=np.float64), nan=0.0, posinf=0.0, neginf=0.0
    )


def _causal_roll_mean(values: np.ndarray, window: int) -> np.ndarray:
    """Backward-looking rolling mean that only reads ``0..i`` per row."""

    x = _as_float(values)
    n = int(x.size)
    if n == 0:
        return np.zeros(0, dtype=np.float64)
    width = max(int(window), 1)
    csum = np.concatenate([np.zeros(1, dtype=np.float64), np.cumsum(x)])
    idx = np.arange(n, dtype=np.int64)
    lo = np.maximum(idx - width + 1, 0)
    counts = np.maximum(idx + 1 - lo, 1).astype(np.float64)
    return (csum[idx + 1] - csum[lo]) / counts


def _causal_roll_std(values: np.ndarray, window: int) -> np.ndarray:
    x = _as_float(values)
    mean = _causal_roll_mean(x, window)
    mean_sq = _causal_roll_mean(x * x, window)
    return np.sqrt(np.maximum(mean_sq - mean * mean, 0.0))


def _log_return_bps(close: np.ndarray, steps: int) -> np.ndarray:
    """Causal ``steps``-bar log return in bps (zeros while the lag warms up)."""

    x = _as_float(close)
    n = int(x.size)
    out = np.zeros(n, dtype=np.float64)
    lag = max(int(steps), 1)
    if n <= lag:
        return out
    safe = np.maximum(x, 1e-9)
    out[lag:] = BPS * np.log(safe[lag:] / safe[:-lag])
    return out


def _tehran_parts(epoch: int) -> dict[str, Any]:
    moment = datetime.fromtimestamp(int(epoch), tz=TEHRAN_TZ)
    jalali_year, jalali_month, jalali_day = _gregorian_to_jalali(
        moment.year, moment.month, moment.day
    )
    return {
        "tehran_hour": float(moment.hour + moment.minute / 60.0),
        "tehran_weekday": int(moment.weekday()),
        "jalali_day": int(jalali_day),
        "jalali_month": int(jalali_month),
        "jalali_year": int(jalali_year),
        "minute_of_day": int(moment.hour * 60 + moment.minute),
    }


def _crosses_overnight(tick_epoch: int, target_epoch: int) -> bool:
    return bool(crosses_tehran_overnight(tick_epoch, target_epoch))


def _truncate_bars(
    bars: AssetBars, max_close_epoch: int, min_close_epoch: int | None = None
) -> AssetBars:
    """Strict causal truncation on already close-shifted bar epochs."""

    epochs = np.asarray(bars.bar_epoch, dtype=np.int64)
    if epochs.size == 0:
        return bars
    keep = epochs <= int(max_close_epoch)
    if min_close_epoch is not None:
        keep &= epochs >= int(min_close_epoch)
    if bool(keep.all()):
        return bars
    return AssetBars(
        asset=bars.asset,
        timeframe=bars.timeframe,
        bar_epoch=epochs[keep],
        open=np.asarray(bars.open)[keep],
        high=np.asarray(bars.high)[keep],
        low=np.asarray(bars.low)[keep],
        close=np.asarray(bars.close)[keep],
        tick_count=np.asarray(bars.tick_count)[keep],
        trade_count=np.asarray(bars.trade_count)[keep],
        buy_count=np.asarray(bars.buy_count)[keep],
        sell_count=np.asarray(bars.sell_count)[keep],
    )


def _load_closed_bars(
    ohlcv_db_path: Path | str,
    series: str,
    timeframe: str,
    tick_epoch: int,
    *,
    tail_days: int | None = None,
) -> AssetBars:
    """Load close-shifted bars strictly at or before ``tick_epoch``."""

    seconds = HERAT_TIMEFRAME_SECONDS[timeframe]
    bars = shift_bars_to_close_epoch(
        load_asset_bars(ohlcv_db_path, timeframe, series), seconds
    )
    floor = None if tail_days is None else int(tick_epoch) - int(tail_days) * 86_400
    return _truncate_bars(bars, int(tick_epoch), floor)


def _asof_values(
    epochs: np.ndarray, values: np.ndarray, query: np.ndarray
) -> tuple[np.ndarray, np.ndarray]:
    """Causal as-of join: only ``epochs <= query`` may fill a row.

    Returns ``(values_at_query, staleness_seconds)``; unmatched rows get ``0.0``
    and ``inf`` staleness so callers can mark them explicitly.
    """

    ep = np.asarray(epochs, dtype=np.int64)
    vals = _as_float(values)
    q = np.asarray(query, dtype=np.int64)
    out = np.zeros(q.size, dtype=np.float64)
    age = np.full(q.size, np.inf, dtype=np.float64)
    if ep.size == 0:
        return out, age
    pos = np.searchsorted(ep, q, side="right") - 1
    ok = pos >= 0
    safe = np.clip(pos, 0, ep.size - 1)
    out[ok] = vals[safe[ok]]
    age[ok] = np.maximum(q[ok] - ep[safe[ok]], 0).astype(np.float64)
    return out, age


def _write_bundle(bundle_path: Path | str | None, bundle: Mapping[str, Any]) -> str:
    if bundle_path is None:
        return ""
    path = Path(bundle_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "wb") as handle:
        handle.write(pickle.dumps(dict(bundle), protocol=5))
    return str(path)


def load_pod_bundle(bundle_path: Path | str | None) -> dict[str, Any] | None:
    """Read a pickled pod bundle defensively (``None`` when unusable)."""

    if bundle_path is None:
        return None
    path = Path(bundle_path)
    if not path.exists():
        return None
    try:
        with open(path, "rb") as handle:
            payload = pickle.load(handle)
    except Exception:  # noqa: BLE001 - any corrupt bundle must fail open
        return None
    return payload if isinstance(payload, dict) else None


def _flat_pod(
    tick_epoch: int,
    pod_name: str,
    horizons: Sequence[str],
    *,
    status: str,
    error_msg: str = "",
    latency_ms: float = 0.0,
) -> tuple[list[PodSignal], PodHealth]:
    """Uniform degraded/offline payload so a pod never breaks the bus."""

    tick = int(tick_epoch)
    signals = [
        PodSignal(
            tick_epoch=tick,
            pod_name=str(pod_name),
            horizon=str(horizon),
            status=str(status),
            direction="FLAT",
            strength=0.0,
            confidence=0.0,
            pred_bps=0.0,
            pred_toman=0.0,
            p10_bps=0.0,
            p50_bps=0.0,
            p90_bps=0.0,
            regime="UNKNOWN",
            source_bar_epoch=0,
            freshness_sec=0,
            latency_ms=float(latency_ms),
            evidence={"note_fa": "داده کافی برای این پاد در دسترس نیست"},
        )
        for horizon in horizons
    ]
    return signals, PodHealth(
        pod_name=str(pod_name),
        label_fa=pod_label_fa(pod_name),
        role_fa=pod_role_fa(pod_name),
        status=str(status),
        optional=True,
        last_tick_epoch=tick,
        last_ok_epoch=None,
        freshness_sec=0,
        latency_ms=float(latency_ms),
        error_msg=str(error_msg)[:240],
    )


# ---------------------------------------------------------------------------
# Specialist 1: market_regime_pod (contextual regime + volatility scale)
# ---------------------------------------------------------------------------


def compute_regime_features(
    absh_close: np.ndarray,
    bubble_bps: np.ndarray,
    herat_close: np.ndarray | None = None,
    xau_close: np.ndarray | None = None,
) -> dict[str, np.ndarray]:
    """Strictly backward-looking market-regime features on 5m bars.

    Row ``i`` uses ONLY bars ``0..i``: every rolling statistic is a backward
    window and every return uses a strict lag, so perturbing any later bar
    cannot change an earlier row.
    """

    close = _as_float(absh_close)
    n = int(close.size)
    bubble = _as_float(bubble_bps)
    if bubble.size != n:
        bubble = np.zeros(n, dtype=np.float64)
    ret_1h = _log_return_bps(close, 12)
    ret_4h = _log_return_bps(close, 48)
    ret_24h = _log_return_bps(close, 288)
    ret_5m = _log_return_bps(close, 1)
    vol_2h = _causal_roll_std(ret_5m, 24)
    vol_24h = np.maximum(_causal_roll_std(ret_5m, 288), 1.0)
    vol_ratio = vol_2h / np.maximum(vol_24h, 1.0)
    z_trend_4h = ret_4h / np.maximum(vol_24h * math.sqrt(48.0), 5.0)
    bubble_mean = _causal_roll_mean(bubble, 288)
    bubble_std = np.maximum(_causal_roll_std(bubble, 288), 8.0)
    bubble_z_288 = (bubble - bubble_mean) / bubble_std

    cross_divergence = np.zeros(n, dtype=np.float64)
    for companion in (herat_close, xau_close):
        if companion is None:
            continue
        values = _as_float(companion)
        if values.size != n:
            continue
        diff = np.abs(ret_4h - _log_return_bps(values, 48))
        cross_divergence = np.maximum(
            cross_divergence, diff / np.maximum(vol_24h * math.sqrt(48.0), 10.0)
        )

    return {
        "ret_1h": ret_1h,
        "ret_4h": ret_4h,
        "ret_24h": ret_24h,
        "vol_2h": vol_2h,
        "vol_24h": vol_24h,
        "vol_ratio": np.clip(vol_ratio, 0.0, 20.0),
        "z_trend_4h": np.clip(z_trend_4h, -12.0, 12.0),
        "bubble_z_288": np.clip(bubble_z_288, -12.0, 12.0),
        "cross_divergence": np.clip(cross_divergence, 0.0, 20.0),
    }


def fit_regime_thresholds(
    regime_feats: Mapping[str, np.ndarray], fit_idx: Sequence[int] | np.ndarray
) -> dict[str, float]:
    """Quantile thresholds fitted ONLY on ``fit_idx`` rows."""

    rows = np.asarray(fit_idx, dtype=np.int64).reshape(-1)
    vol_ratio = _as_float(regime_feats.get("vol_ratio"))
    bubble_z = np.abs(_as_float(regime_feats.get("bubble_z_288")))
    z_trend = np.abs(_as_float(regime_feats.get("z_trend_4h")))
    vol_2h = _as_float(regime_feats.get("vol_2h"))
    n = int(vol_ratio.size)
    rows = rows[(rows >= 0) & (rows < n)]
    if rows.size < 20 and n:
        rows = np.arange(n, dtype=np.int64)
    if rows.size == 0:
        return {
            "vol_shock_q": 1.0,
            "bub_shock_q": 1.0,
            "trend_q": 1.0,
            "median_vol": 1.0,
        }
    return {
        "vol_shock_q": float(np.percentile(vol_ratio[rows], 82)),
        "bub_shock_q": float(np.percentile(bubble_z[rows], 88)),
        "trend_q": float(np.percentile(z_trend[rows], 60)),
        "median_vol": float(max(np.median(vol_2h[rows]), 1.0)),
    }


def _softmax_rows(scores: np.ndarray) -> np.ndarray:
    matrix = np.asarray(scores, dtype=np.float64)
    if matrix.size == 0:
        return np.zeros_like(matrix)
    shifted = matrix - np.max(matrix, axis=1, keepdims=True)
    exp = np.exp(np.clip(shifted, -30.0, 30.0))
    total = np.sum(exp, axis=1, keepdims=True)
    return exp / np.maximum(total, 1e-12)


def classify_regime_series(
    regime_feats: Mapping[str, np.ndarray], thresholds: Mapping[str, Any]
) -> dict[str, Any]:
    """Classify every row into one of ``MARKET_REGIMES`` with probabilities."""

    vol_ratio = _as_float(regime_feats.get("vol_ratio"))
    bubble_z = _as_float(regime_feats.get("bubble_z_288"))
    z_trend = _as_float(regime_feats.get("z_trend_4h"))
    vol_2h = _as_float(regime_feats.get("vol_2h"))
    cross_div = _as_float(regime_feats.get("cross_divergence"))
    n = int(vol_ratio.size)

    vol_shock_q = max(_safe_float(thresholds.get("vol_shock_q"), 1.0), 1e-6)
    bub_shock_q = max(_safe_float(thresholds.get("bub_shock_q"), 1.0), 1e-6)
    trend_q = max(_safe_float(thresholds.get("trend_q"), 1.0), 1e-6)
    median_vol = max(_safe_float(thresholds.get("median_vol"), 1.0), 1.0)

    vol_shock = vol_ratio > vol_shock_q
    bub_shock = np.abs(bubble_z) > bub_shock_q
    trend_up = z_trend > trend_q
    trend_down = z_trend < -trend_q

    regimes = np.full(n, DEFAULT_MARKET_REGIME, dtype=object)
    regimes[trend_up] = "TREND_UP_HIGH_VOL"
    regimes[trend_down] = "TREND_DOWN_HIGH_VOL"
    shock_mask = bub_shock | (vol_shock & (cross_div > 1.0))
    regimes[shock_mask] = "SHOCK_DIVERGENCE"

    # Threshold-aligned continuous scores: every rule mask above is positive
    # evidence for exactly one class, so ``argmax(_softmax_rows(scores))`` can
    # never disagree with ``regimes`` while the probabilities stay smooth.
    trend_norm = z_trend / trend_q
    bub_norm = np.abs(bubble_z) / bub_shock_q
    vol_norm = vol_ratio / vol_shock_q
    shock_drive = np.maximum(
        bub_norm,
        np.where(cross_div > 1.0, vol_norm, 0.5 * vol_norm),
    )
    s_up = np.clip(2.0 * (trend_norm - 1.0), -20.0, 20.0)
    s_down = np.clip(2.0 * (-trend_norm - 1.0), -20.0, 20.0)
    s_calm = np.zeros(n, dtype=np.float64)
    raw_shock = np.clip(2.5 * (shock_drive - 1.0), -20.0, 20.0)
    s_shock = np.where(
        shock_mask,
        np.maximum(raw_shock, np.maximum(np.maximum(s_up, s_down), 0.0) + 0.25),
        np.minimum(raw_shock, -0.05),
    )
    scores = np.column_stack([s_up, s_down, s_calm, s_shock])
    probs = _softmax_rows(scores)
    order = {name: position for position, name in enumerate(MARKET_REGIMES)}
    return {
        "regimes": regimes,
        "probs": probs,
        "vol_scale": np.clip(vol_2h / median_vol, 0.05, 12.0),
        "regime_codes": np.asarray(
            [order.get(str(code), 2) for code in regimes], dtype=np.int64
        ),
    }


def train_market_regime_bundle(
    absh_close: np.ndarray,
    bubble_bps: np.ndarray,
    fit_idx: Sequence[int] | np.ndarray,
    *,
    herat_close: np.ndarray | None = None,
    xau_close: np.ndarray | None = None,
    bundle_path: Path | str | None = None,
    extra_meta: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Fit the regime thresholds strictly on ``fit_idx`` and persist the bundle."""

    feats = compute_regime_features(absh_close, bubble_bps, herat_close, xau_close)
    thresholds = fit_regime_thresholds(feats, fit_idx)
    classified = classify_regime_series(feats, thresholds)
    rows = np.asarray(fit_idx, dtype=np.int64).reshape(-1)
    rows = rows[(rows >= 0) & (rows < int(np.asarray(absh_close).size))]
    fit_regimes = classified["regimes"][rows] if rows.size else np.zeros(0, dtype=object)
    share: dict[str, float] = {}
    for code in MARKET_REGIMES:
        share[code] = (
            round(float(np.count_nonzero(fit_regimes == code)) / float(rows.size), 4)
            if rows.size
            else 0.0
        )
    bundle: dict[str, Any] = {
        "schema_version": MARKET_REGIME_BUNDLE_SCHEMA,
        "created_at_utc": utc_now_iso(),
        "thresholds": thresholds,
        "n_fit_rows": int(rows.size),
        "fit_regime_share": share,
        "regimes": list(MARKET_REGIMES),
        **dict(extra_meta or {}),
    }
    bundle["bundle_path"] = _write_bundle(bundle_path, bundle)
    return bundle


def _bubble_series_from_shadow(
    shadow_ledger_path: Path | str, tick_epoch: int, query_epochs: np.ndarray
) -> tuple[np.ndarray, int]:
    """Causal bubble-bps history from the read-only bubble shadow ledger."""

    try:
        connection = open_readonly_sqlite(
            shadow_ledger_path, probe_sql="SELECT 1 FROM shadow_predictions LIMIT 1"
        )
    except Exception:  # noqa: BLE001 - missing ledger must fail open
        return np.zeros(np.asarray(query_epochs).size, dtype=np.float64), 0
    try:
        rows = connection.execute(
            "SELECT bar_end_epoch, AVG(start_bubble_bps) AS bubble FROM "
            "shadow_predictions WHERE bar_end_epoch <= ? "
            "GROUP BY bar_end_epoch ORDER BY bar_end_epoch ASC",
            (int(tick_epoch),),
        ).fetchall()
    except Exception:  # noqa: BLE001
        rows = []
    finally:
        connection.close()
    if not rows:
        return np.zeros(np.asarray(query_epochs).size, dtype=np.float64), 0
    epochs = np.asarray([int(row[0]) for row in rows], dtype=np.int64)
    values = np.asarray([_safe_float(row[1]) for row in rows], dtype=np.float64)
    series, _age = _asof_values(epochs, values, np.asarray(query_epochs))
    return series, int(epochs[-1])


def latest_regime_state(
    tick_epoch: int,
    *,
    ohlcv_db_path: Path | str = DEFAULT_OHLCV_DB,
    shadow_ledger_path: Path | str = DEFAULT_BUBBLE_SHADOW_LEDGER,
    bundle_path: Path | str | None = None,
) -> dict[str, Any]:
    """Latest causal regime picture for ``tick_epoch`` (never raises).

    Thresholds come from ``bundle_path`` when present; otherwise they are fitted
    on the visible window only (still strictly causal, but flagged degraded).
    """

    tick = int(tick_epoch)
    bars = _load_closed_bars(
        ohlcv_db_path, "ABSHODEH_PAPER_TOMORROW", "5m", tick, tail_days=14
    )
    if bars.n_bars < 96:
        raise ValueError(f"insufficient Abshodeh 5m bars: {bars.n_bars}")
    close = np.asarray(bars.close, dtype=np.float64)
    epochs = np.asarray(bars.bar_epoch, dtype=np.int64)
    bubble, bubble_epoch = _bubble_series_from_shadow(shadow_ledger_path, tick, epochs)

    herat_close: np.ndarray | None = None
    xau_close: np.ndarray | None = None
    for asset in ("HERAT_PAPER_TOMORROW", "XAUUSD"):
        try:
            companion = _load_closed_bars(
                ohlcv_db_path, asset, "5m", tick, tail_days=14
            )
        except Exception:  # noqa: BLE001 - a missing companion fails open
            continue
        if companion.n_bars == 0:
            continue
        values, _age = _asof_values(
            np.asarray(companion.bar_epoch, dtype=np.int64),
            np.asarray(companion.close, dtype=np.float64),
            epochs,
        )
        if asset == "HERAT_PAPER_TOMORROW":
            herat_close = values
        else:
            xau_close = values

    feats = compute_regime_features(close, bubble, herat_close, xau_close)
    bundle = load_pod_bundle(bundle_path)
    degraded = not bundle or not isinstance(bundle.get("thresholds"), dict)
    if degraded:
        visible = np.arange(max(int(0.3 * close.size), 30), close.size, dtype=np.int64)
        thresholds = fit_regime_thresholds(feats, visible)
    else:
        thresholds = dict(bundle["thresholds"])
    classified = classify_regime_series(feats, thresholds)
    last = int(close.size - 1)
    code = str(classified["regimes"][last])
    probs = np.asarray(classified["probs"][last], dtype=np.float64)
    return {
        "regime_code": code,
        "regime_fa": MARKET_REGIME_LABELS_FA.get(code, ""),
        "probabilities": {
            name: round(float(probs[position]), 4)
            for position, name in enumerate(MARKET_REGIMES)
        },
        "vol_scale": round(float(classified["vol_scale"][last]), 4),
        "vol_ratio": round(float(feats["vol_ratio"][last]), 4),
        "vol_2h": round(float(feats["vol_2h"][last]), 4),
        "vol_24h": round(float(feats["vol_24h"][last]), 4),
        "z_trend_4h": round(float(feats["z_trend_4h"][last]), 4),
        "bubble_z_288": round(float(feats["bubble_z_288"][last]), 4),
        "ret_1h_bps": round(float(feats["ret_1h"][last]), 3),
        "ret_4h_bps": round(float(feats["ret_4h"][last]), 3),
        "ret_24h_bps": round(float(feats["ret_24h"][last]), 3),
        "cross_divergence": round(float(feats["cross_divergence"][last]), 4),
        "herat_divergence_available": bool(herat_close is not None),
        "xau_divergence_available": bool(xau_close is not None),
        "thresholds": {
            key: round(_safe_float(value), 6) for key, value in thresholds.items()
        },
        "source_bar_epoch": int(epochs[last]),
        "bubble_source_epoch": int(bubble_epoch),
        "freshness_sec": int(max(tick - int(epochs[last]), 0)),
        "bundle_degraded": bool(degraded),
        "n_bars": int(close.size),
    }



def run_market_regime_pod(
    tick_epoch: int,
    *,
    ohlcv_db_path: Path | str = DEFAULT_OHLCV_DB,
    shadow_ledger_path: Path | str = DEFAULT_BUBBLE_SHADOW_LEDGER,
    bundle_path: Path | str | None = None,
) -> tuple[list[PodSignal], PodHealth]:
    """Contextual regime pod: emits the shared regime state on every horizon."""

    started = time.perf_counter()
    tick = int(tick_epoch)
    target_bundle = bundle_path if bundle_path is not None else DEFAULT_REGIME_BUNDLE
    try:
        state = latest_regime_state(
            tick,
            ohlcv_db_path=ohlcv_db_path,
            shadow_ledger_path=shadow_ledger_path,
            bundle_path=target_bundle,
        )
    except Exception as exc:  # noqa: BLE001 - fail open, never raise
        return _flat_pod(
            tick,
            "market_regime_pod",
            POD_HORIZONS,
            status="DEGRADED",
            error_msg=f"{type(exc).__name__}: {exc}",
            latency_ms=_elapsed_ms(started),
        )

    freshness = int(state["freshness_sec"])
    status = classify_freshness_status(
        freshness,
        tick_epoch=tick,
        market="TEHRAN",
        stale_after_sec=STALE_AFTER_SECONDS,
    )
    if state["bundle_degraded"]:
        status = "DEGRADED"
    latency = _elapsed_ms(started)
    evidence = {
        "regime_code": state["regime_code"],
        "regime_fa": state["regime_fa"],
        "probabilities": state["probabilities"],
        "vol_scale": state["vol_scale"],
        "vol_ratio": state["vol_ratio"],
        "vol_2h_bps": state["vol_2h"],
        "vol_24h_bps": state["vol_24h"],
        "z_trend_4h": state["z_trend_4h"],
        "bubble_z_288": state["bubble_z_288"],
        "ret_1h_bps": state["ret_1h_bps"],
        "ret_4h_bps": state["ret_4h_bps"],
        "ret_24h_bps": state["ret_24h_bps"],
        "cross_divergence": state["cross_divergence"],
        "herat_divergence_available": state["herat_divergence_available"],
        "xau_divergence_available": state["xau_divergence_available"],
        "thresholds": state["thresholds"],
        "bundle_degraded": state["bundle_degraded"],
        "n_bars": state["n_bars"],
        "contextual_pod": True,
    }
    confidence = (
        round(_clip(1.0 - _safe_float(evidence["vol_scale"]) / 12.0, 0.0, 1.0), 4)
        if status == "OK"
        else 0.0
    )
    signals = [
        PodSignal(
            tick_epoch=tick,
            pod_name="market_regime_pod",
            horizon=horizon,
            status=status,
            direction="FLAT",
            strength=0.0,
            confidence=confidence,
            pred_bps=0.0,
            pred_toman=0.0,
            p10_bps=0.0,
            p50_bps=0.0,
            p90_bps=0.0,
            regime=str(state["regime_code"]),
            source_bar_epoch=int(state["source_bar_epoch"]),
            freshness_sec=freshness,
            latency_ms=latency,
            evidence={
                **evidence,
                "crosses_overnight": _crosses_overnight(
                    tick, tick + HORIZON_SECONDS[horizon]
                ),
            },
        )
        for horizon in POD_HORIZONS
    ]
    return signals, PodHealth(
        pod_name="market_regime_pod",
        label_fa=pod_label_fa("market_regime_pod"),
        role_fa=pod_role_fa("market_regime_pod"),
        status=status,
        optional=True,
        last_tick_epoch=tick,
        last_ok_epoch=tick if status == "OK" else None,
        freshness_sec=freshness,
        latency_ms=latency,
        error_msg=(
            "bundle missing; thresholds fitted on the visible window only"
            if state["bundle_degraded"]
            else ""
        ),
    )

# ---------------------------------------------------------------------------
# Specialist 2: offer_microstructure_pod (100% pure offer relational dynamics)
# ---------------------------------------------------------------------------

#: Frequency-tail price-ending ids treated as "rare" inside the pure extractor.
RARE_ENDING_IDS: tuple[int, ...] = (1, 2, 8, 9)


def _masked_mean(values: np.ndarray, mask: np.ndarray) -> np.ndarray:
    v = np.where(mask, np.asarray(values, dtype=np.float64), 0.0)
    counts = np.count_nonzero(mask, axis=-1)
    total = np.sum(v, axis=-1)
    return np.where(counts > 0, total / np.maximum(counts, 1), 0.0)


def _masked_std(values: np.ndarray, mask: np.ndarray) -> np.ndarray:
    v = np.where(mask, np.asarray(values, dtype=np.float64), 0.0)
    counts = np.count_nonzero(mask, axis=-1)
    mean = np.where(counts > 0, np.sum(v, axis=-1) / np.maximum(counts, 1), 0.0)
    centred = np.where(
        mask, (np.asarray(values, dtype=np.float64) - mean[..., None]) ** 2, 0.0
    )
    var = np.where(counts > 0, np.sum(centred, axis=-1) / np.maximum(counts, 1), 0.0)
    return np.sqrt(np.maximum(var, 0.0))


def _masked_sum(values: np.ndarray, mask: np.ndarray) -> np.ndarray:
    return np.sum(np.where(mask, np.asarray(values, dtype=np.float64), 0.0), axis=-1)


def _masked_count(mask: np.ndarray) -> np.ndarray:
    return np.count_nonzero(mask, axis=-1).astype(np.float64)



def extract_offer_relational_features_from_tensor(
    seq_cont: np.ndarray,
    seq_valid: np.ndarray,
    seq_side: np.ndarray,
    seq_quantity: np.ndarray,
    seq_conditional: np.ndarray,
    seq_coded_ending: np.ndarray,
) -> tuple[list[str], np.ndarray]:
    """Vectorised offer-to-offer relational features from causal sequence windows.

    ``seq_cont`` carries the stationary per-offer channels, ``seq_valid`` masks
    the left padding and the categorical arrays carry ids.  Only channels
    ``0,1,2,3,4,5,6,8..13`` are read: channel ``7`` (bubble vs spot) is never
    touched, so this specialist stays 100% orthogonal to the bubble pod.
    """

    cont = np.asarray(seq_cont, dtype=np.float64)
    names = list(OFFER_RELATIONAL_FEATURE_NAMES)
    if cont.ndim != 3:
        return names, np.zeros((0, len(names)), dtype=np.float32)
    n, length = int(cont.shape[0]), int(cont.shape[1])
    valid = np.asarray(seq_valid, dtype=bool).reshape(n, length)
    valid_mask = valid.astype(np.float64)
    side_ids = np.asarray(seq_side, dtype=np.int64).reshape(n, length)
    qty_ids = np.asarray(seq_quantity, dtype=np.int64).reshape(n, length)
    cond_ids = np.asarray(seq_conditional, dtype=np.int64).reshape(n, length)
    ending_ids = np.asarray(seq_coded_ending, dtype=np.int64).reshape(n, length)

    side = np.where(
        side_ids == SEQ_SIDE_BUY, 1.0, np.where(side_ids == SEQ_SIDE_SELL, -1.0, 0.0)
    )
    qty = np.clip(cont[:, :, SEQ_CH_QTY], 0.0, 500.0)
    rel = cont[:, :, SEQ_CH_REL_PRICE] * REL_PRICE_SCALE
    dt_prev = np.expm1(np.clip(cont[:, :, SEQ_CH_DT], 0.0, 12.0))
    cond = (cont[:, :, SEQ_CH_COND] > 0.5) | (cond_ids == 2)
    spot = cont[:, :, SEQ_CH_SPOT] > 0.5
    nonround_100k = cont[:, :, SEQ_CH_NONROUND_100K] > 0.5
    nonround_10k = cont[:, :, SEQ_CH_NONROUND_10K] > 0.5
    dup5 = np.maximum(cont[:, :, SEQ_CH_DUP_5S], 0.0)
    qty_streak = np.maximum(cont[:, :, SEQ_CH_QTY_STREAK], 0.0)
    sec_cluster = np.maximum(cont[:, :, SEQ_CH_SEC_CLUSTER], 0.0)
    rare_ending = np.isin(ending_ids, np.asarray(RARE_ENDING_IDS, dtype=np.int64))
    large_lot = (qty_ids >= 3) | (qty >= 3.0)

    def _s(arr: np.ndarray, window: int) -> np.ndarray:
        width = int(max(1, min(int(window), arr.shape[-1])))
        return arr[:, arr.shape[-1] - width :]

    def _pairs(arr: np.ndarray, window: int) -> tuple[np.ndarray, np.ndarray]:
        sliced = _s(arr, window)
        return sliced[:, 1:], sliced[:, :-1]

    feats: dict[str, np.ndarray] = {}

    # --- 1) quote chasing / price stepping --------------------------------
    step_cur, step_prev = _pairs(rel, 32)
    d_rel = step_cur - step_prev
    side_cur, side_prev = _pairs(side, 32)
    valid_cur, valid_prev = _pairs(valid_mask, 32)
    pair_ok = (valid_cur > 0.5) & (valid_prev > 0.5)
    feats["buy_price_chase_32"] = _masked_mean(
        d_rel, pair_ok & (side_cur > 0.5) & (side_prev > 0.5)
    )
    feats["sell_undercut_pressure_32"] = _masked_mean(
        -d_rel, pair_ok & (side_cur < -0.5) & (side_prev < -0.5)
    )
    for window in (16, 32, 64):
        cur, prev = _pairs(rel, window)
        vc, vp = _pairs(valid_mask, window)
        ok = (vc > 0.5) & (vp > 0.5)
        feats[f"net_quote_step_{window}"] = _masked_mean(cur - prev, ok)
    feats["step_accel_16_vs_64"] = (
        feats["net_quote_step_16"] - feats["net_quote_step_64"]
    )
    feats["rel_price_mean_64"] = _masked_mean(_s(rel, 64), _s(valid, 64))
    feats["rel_price_std_64"] = _masked_std(_s(rel, 64), _s(valid, 64))

    # --- 2) arrival-rate and burst acceleration ---------------------------
    mean_dt_16 = _masked_mean(_s(dt_prev, 16), _s(valid, 16))
    mean_dt_128 = _masked_mean(_s(dt_prev, 128), _s(valid, 128))
    feats["dt_accel_16_vs_128"] = np.log1p(mean_dt_16) - np.log1p(mean_dt_128)
    count_16 = _masked_count(_s(valid, 16))
    count_64 = _masked_count(_s(valid, 64))
    feats["arrival_rate_16_vs_64"] = (count_16 / 16.0 - count_64 / 64.0) * 60.0
    ofi_16 = _masked_mean(_s(side, 16), _s(valid, 16))
    ofi_64 = _masked_mean(_s(side, 64), _s(valid, 64))
    feats["signed_burst_accel_32"] = ofi_16 - ofi_64
    feats["same_sec_signed_pressure_32"] = _masked_mean(
        _s(side, 32) * np.log1p(_s(sec_cluster, 32)), _s(valid, 32)
    )


    # --- 3) volume absorption / hidden walls ------------------------------
    cur32, prev32 = _pairs(rel, 32)
    vc32, vp32 = _pairs(valid_mask, 32)
    sc32 = _s(side, 32)[:, 1:]
    qc32 = _s(qty, 32)[:, 1:]
    ok32 = (vc32 > 0.5) & (vp32 > 0.5)
    step32 = cur32 - prev32
    total_qty = np.maximum(_masked_sum(qc32, ok32), 1e-6)
    feats["buy_absorption_32"] = (
        _masked_sum(qc32, ok32 & (sc32 > 0.5) & (step32 <= 0.0)) / total_qty
    )
    feats["sell_absorption_32"] = (
        _masked_sum(qc32, ok32 & (sc32 < -0.5) & (step32 >= 0.0)) / total_qty
    )
    feats["price_impact_per_lot_32"] = _masked_mean(
        np.abs(step32), ok32
    ) / np.maximum(_masked_mean(qc32, ok32), 1e-6)

    # --- 4) lot escalation and split orders -------------------------------
    mean_qty_16 = _masked_mean(_s(qty, 16), _s(valid, 16))
    mean_qty_128 = _masked_mean(_s(qty, 128), _s(valid, 128))
    mean_qty_32 = _masked_mean(_s(qty, 32), _s(valid, 32))
    mean_qty_64 = _masked_mean(_s(qty, 64), _s(valid, 64))
    feats["qty_ratio_16_vs_128"] = (mean_qty_16 + 1e-6) / (mean_qty_128 + 1e-6) - 1.0
    feats["qty_ratio_32_vs_64"] = (mean_qty_32 + 1e-6) / (mean_qty_64 + 1e-6) - 1.0
    buy_64 = _s(valid, 64) & (_s(side, 64) > 0.5)
    sell_64 = _s(valid, 64) & (_s(side, 64) < -0.5)
    large_64 = _s(large_lot, 64)
    feats["buy_large_lot_share_64"] = _masked_sum(large_64, buy_64) / np.maximum(
        _masked_count(buy_64), 1.0
    )
    feats["sell_large_lot_share_64"] = _masked_sum(large_64, sell_64) / np.maximum(
        _masked_count(sell_64), 1.0
    )
    feats["same_qty_signed_32"] = _masked_mean(
        _s(side, 32) * np.log1p(_s(qty_streak, 32)), _s(valid, 32)
    )

    # --- 5) coded-rent directional bias -----------------------------------
    feats["coded_10k_signed_64"] = _masked_mean(
        _s(side, 64) * _s(nonround_10k.astype(np.float64), 64), _s(valid, 64)
    )
    feats["coded_100k_signed_64"] = _masked_mean(
        _s(side, 64) * _s(nonround_100k.astype(np.float64), 64), _s(valid, 64)
    )
    feats["dup5s_signed_32"] = _masked_mean(
        _s(side, 32) * np.log1p(_s(dup5, 32)), _s(valid, 32)
    )
    feats["rare_ending_signed_64"] = _masked_mean(
        _s(side, 64) * _s(rare_ending.astype(np.float64), 64), _s(valid, 64)
    )

    # --- 6) conditional and submarket micro-lead --------------------------
    feats["cond_signed_32"] = _masked_mean(
        _s(side, 32) * _s(cond.astype(np.float64), 32), _s(valid, 32)
    )
    cond_64 = _s(valid, 64) & _s(cond, 64)
    feats["cond_rel_price_bias_64"] = _masked_mean(_s(rel, 64), cond_64)
    spot_64 = _s(valid, 64) & _s(spot, 64)
    nonspot_64 = _s(valid, 64) & (~_s(spot, 64))
    feats["non_spot_vs_spot_ofi_64"] = _masked_mean(
        _s(side, 64), nonspot_64
    ) - _masked_mean(_s(side, 64), spot_64)

    # --- 7) Markov offer-to-offer transitions -----------------------------
    cur64, prev64 = _pairs(side, 64)
    vc64, vp64 = _pairs(valid_mask, 64)
    ok64 = (vc64 > 0.5) & (vp64 > 0.5)
    buy_seq = ok64 & (cur64 > 0.5) & (prev64 > 0.5)
    buy_prev = ok64 & (prev64 > 0.5)
    sell_seq = ok64 & (cur64 < -0.5) & (prev64 < -0.5)
    sell_prev = ok64 & (prev64 < -0.5)
    feats["p_buy_given_buy_64"] = _masked_sum(
        buy_seq.astype(np.float64), ok64
    ) / np.maximum(_masked_count(buy_prev), 1.0)
    feats["p_sell_given_sell_64"] = _masked_sum(
        sell_seq.astype(np.float64), ok64
    ) / np.maximum(_masked_count(sell_prev), 1.0)
    feats["side_autocorr_64"] = _masked_mean(cur64 * prev64, ok64)
    flip64 = ok64 & (np.sign(cur64) != np.sign(prev64))
    cur16, prev16 = _pairs(side, 16)
    vc16, vp16 = _pairs(valid_mask, 16)
    ok16 = (vc16 > 0.5) & (vp16 > 0.5)
    flip16 = ok16 & (np.sign(cur16) != np.sign(prev16))
    feats["flip_accel_16_vs_64"] = _masked_mean(
        flip16.astype(np.float64), ok16
    ) - _masked_mean(flip64.astype(np.float64), ok64)

    matrix = np.column_stack([feats[name] for name in names]) if n else np.zeros(
        (0, len(names)), dtype=np.float64
    )
    return names, np.nan_to_num(matrix, nan=0.0, posinf=0.0, neginf=0.0).astype(
        np.float32
    )


OFFER_STREAM_COLUMNS: tuple[str, ...] = (
    "occurred_epoch",
    "available_epoch",
    "persisted_epoch",
    "source_sequence",
    "trade_form",
    "settlement",
    "side",
    "raw_price_toman",
    "quantity",
    "is_ml_spot_eligible",
    "is_conditional",
    "quality_state",
)


def _table_column(table: Any, name: str) -> np.ndarray:
    return np.asarray(table.column(name).to_numpy(zero_copy_only=False))


def build_live_offer_stream_for_tick(
    offers_parquet_path: Path | str,
    tick_epoch: int,
    *,
    lookback_seconds: int = 6 * 3_600,
) -> OfferRentStream:
    """Build the *live* pure-offer stream strictly from ``occurred_epoch <= tick``.

    Zero dependency on ``quotes.parquet``: the causally known clean **spot** price
    inside this stream is the only reference, so the relational features can be
    reproduced offline and live with exactly the same column contract.
    """

    tick = int(tick_epoch)
    table = load_offer_frame(
        offers_parquet_path, start_epoch=float(tick) - float(lookback_seconds)
    )
    if int(getattr(table, "num_rows", 0)) == 0:
        raise ValueError("no offers inside the live lookback window")

    occurred = _table_column(table, "occurred_epoch").astype(np.float64)
    available = _table_column(table, "available_epoch").astype(np.float64)
    persisted = _table_column(table, "persisted_epoch").astype(np.float64)
    sequence = _table_column(table, "source_sequence").astype(np.int64)
    trade_form = _table_column(table, "trade_form").astype(object)
    settlement = _table_column(table, "settlement").astype(object)
    side = _table_column(table, "side").astype(object)
    raw_price = _table_column(table, "raw_price_toman").astype(np.float64)
    quantity = _table_column(table, "quantity").astype(np.float64)
    eligible = _table_column(table, "is_ml_spot_eligible").astype(bool)
    conditional = _table_column(table, "is_conditional").astype(bool)
    quality = _table_column(table, "quality_state").astype(object)

    keep = np.asarray(
        [str(item or "").strip().upper() != "REJECTED" for item in quality], dtype=bool
    )
    # An offer is only *known* once it occurred AND was made available/persisted,
    # so late-available or backfilled rows can never leak into earlier ticks.
    eff_avail = np.where(
        np.isfinite(available) & (available > 0.0),
        np.maximum(occurred, available),
        occurred,
    )
    eff_pers = np.where(
        np.isfinite(persisted) & (persisted > 0.0),
        np.maximum(occurred, persisted),
        occurred,
    )
    eff_known = np.maximum(eff_avail, eff_pers)
    keep &= (occurred <= float(tick)) & (eff_known <= float(tick))
    if not bool(keep.any()):
        raise ValueError("no eligible offers at or before the tick")
    occurred = occurred[keep]
    available = available[keep]
    persisted = persisted[keep]
    sequence = sequence[keep]
    trade_form = trade_form[keep]
    settlement = settlement[keep]
    side = side[keep]
    raw_price = raw_price[keep]
    quantity = quantity[keep]
    eligible = eligible[keep]
    conditional = conditional[keep]

    order = np.lexsort((sequence, occurred))
    occurred = occurred[order]
    available = available[order]
    persisted = persisted[order]
    sequence = sequence[order]
    trade_form = trade_form[order]
    settlement = settlement[order]
    side = side[order]
    raw_price = raw_price[order]
    quantity = quantity[order]
    eligible = eligible[order]
    conditional = conditional[order]

    known = np.maximum(np.maximum(occurred, available), persisted)
    submarket = np.full(occurred.size, OTHER_SUBMARKET, dtype=np.int8)
    for key, code in SUBMARKET_CODES.items():
        submarket[(trade_form == key[0]) & (settlement == key[1])] = code
    side_sign = np.where(
        side == "BUY", 1, np.where(side == "SELL", -1, 0)
    ).astype(np.int8)

    clean_in = raw_price.copy()
    clean_in[~np.isfinite(clean_in) | (clean_in <= 0.0)] = np.nan
    spot_in = (
        eligible
        & (~conditional)
        & (trade_form == "PAPER_NORMAL")
        & (settlement == "TOMORROW")
        & np.isfinite(clean_in)
    )
    price_after, despike_status = causal_despike_offers(
        occurred, submarket, clean_in, spot_in
    )
    price_after = np.where(
        np.isfinite(price_after) & (price_after > 0.0), price_after, np.nan
    )
    is_spot = spot_in & np.isfinite(price_after)
    bubble = np.where(is_spot, 0.0, np.nan)
    price_int = np.where(np.isfinite(price_after), np.rint(price_after), 0.0).astype(
        np.int64
    )
    rent_mods: dict[str, np.ndarray] = {}
    for name, modulus in RENT_MODS:
        rent_mods[name] = np.where(price_int > 0, price_int % modulus, -1).astype(
            np.int64
        )

    stream = OfferRentStream(
        occurred_epoch=occurred,
        effective_known_epoch=known,
        source_sequence=sequence,
        submarket_code=submarket,
        side_sign=side_sign,
        clean_price_toman=price_after,
        quantity=quantity,
        is_spot=is_spot,
        is_conditional=conditional,
        despike_status=despike_status,
        trade_form=trade_form,
        settlement=settlement,
        parity_toman=np.zeros(occurred.size, dtype=np.float64),
        offer_bubble_bps=bubble,
        rent_mods=rent_mods,
        meta={
            "mode": "live_offers_only",
            "rows_after_quality_filter": int(occurred.size),
            "spot_rows": int(np.count_nonzero(is_spot)),
            "last_occurred_epoch": int(occurred[-1]) if occurred.size else 0,
            "lookback_seconds": int(lookback_seconds),
        },
    )
    stream.features = build_offer_state_features(stream)
    return stream



OFFER_FEATURE_NAMES: tuple[str, ...] = (
    PURE_OFFER_BASE_COLUMNS + OFFER_RELATIONAL_FEATURE_NAMES
)


def build_offer_feature_matrix(
    stream: OfferRentStream,
    bar_epochs: np.ndarray,
    *,
    rare_ending: Mapping[str, Any] | None = None,
) -> tuple[list[str], np.ndarray]:
    """Assemble the live/offline pure-offer matrix (84 base + 31 relational)."""

    query = np.asarray(bar_epochs, dtype=np.int64)
    if query.size == 0:
        return list(OFFER_FEATURE_NAMES), np.zeros(
            (0, len(OFFER_FEATURE_NAMES)), dtype=np.float32
        )
    if rare_ending is None:
        rare_ending = fit_rare_ending_threshold(
            stream, fit_epoch=float(query.max()) + 1.0
        )
    base = build_offer_bar_features(stream, query, rare_ending=rare_ending)
    base_matrix = np.zeros((query.size, PURE_OFFER_COLUMN_COUNT), dtype=np.float32)
    for position, name in enumerate(PURE_OFFER_BASE_COLUMNS):
        values = base.get(name)
        if values is None:
            continue
        base_matrix[:, position] = np.nan_to_num(
            np.asarray(values, dtype=np.float64), nan=0.0, posinf=0.0, neginf=0.0
        ).astype(np.float32)
    tensor = build_causal_offer_sequence_tensor(stream, query, seq_len=SEQ_WINDOW)
    _names, relational = extract_offer_relational_features_from_tensor(
        tensor["cont"],
        tensor["valid"],
        tensor["ids"]["side"],
        tensor["ids"]["quantity"],
        tensor["ids"]["conditional"],
        tensor["ids"]["coded_ending"],
    )
    matrix = np.hstack([base_matrix, relational])
    return list(OFFER_FEATURE_NAMES), matrix.astype(np.float32)


def _align_columns(
    required: Sequence[str], names: Sequence[str], matrix: np.ndarray
) -> np.ndarray:
    index = {name: position for position, name in enumerate(names)}
    out = np.zeros((np.asarray(matrix).shape[0], len(required)), dtype=np.float64)
    for column, name in enumerate(required):
        position = index.get(name)
        if position is None:
            continue
        out[:, column] = np.nan_to_num(
            np.asarray(matrix[:, position], dtype=np.float64),
            nan=0.0,
            posinf=0.0,
            neginf=0.0,
        )
    return out


def _fit_arm_shrinkage(
    raw: np.ndarray,
    target: np.ndarray,
    rows: np.ndarray,
    overnight: np.ndarray,
) -> dict[str, float]:
    ok = np.asarray(rows, dtype=np.int64)
    ok = ok[np.isfinite(target[ok])]
    if ok.size == 0:
        return {"intraday": 1.0, "overnight": 1.0}
    day_rows = ok[~overnight[ok]]
    night_rows = ok[overnight[ok]]
    return {
        "intraday": float(_fit_shrinkage(raw, target, day_rows)),
        "overnight": float(_fit_shrinkage(raw, target, night_rows)),
    }



def _fit_micro_pattern_thresholds(
    X: np.ndarray, y: np.ndarray, names: Sequence[str], *, top_k: int = 8
) -> list[dict[str, Any]]:
    """Pre-fit per-column "crisp pattern" thresholds with a signed tendency."""

    if X.size == 0 or y.size < 40:
        return []
    out: list[dict[str, Any]] = []
    for position, name in enumerate(names):
        column = np.asarray(X[:, position], dtype=np.float64)
        std = float(np.std(column))
        if not math.isfinite(std) or std <= 1e-9:
            continue
        z = (column - float(np.mean(column))) / std
        mask = np.abs(z) >= 1.0
        if int(np.count_nonzero(mask)) < 25:
            continue
        signed = float(np.mean(y[mask] * np.sign(z[mask])))
        if not math.isfinite(signed) or abs(signed) < 0.05:
            continue
        out.append(
            {
                "feature": name,
                "mean": round(float(np.mean(column)), 6),
                "std": round(std, 6),
                "p90_abs_z": round(float(np.percentile(np.abs(z), 90)), 4),
                "signed_bps": round(signed, 4),
            }
        )
    out.sort(key=lambda item: -abs(item["signed_bps"]))
    return out[: int(top_k)]


def train_offer_microstructure_bundle(
    X: np.ndarray,
    targets: Mapping[str, np.ndarray],
    overnight: Mapping[str, np.ndarray],
    matured: Mapping[str, np.ndarray],
    fit_rows: Sequence[int] | np.ndarray,
    val_rows: Sequence[int] | np.ndarray,
    *,
    horizons: Sequence[str] = ("30m", "60m", "240m"),
    n_jobs: int = 4,
    bundle_path: Path | str | None = None,
    feature_names: Sequence[str] | None = None,
) -> dict[str, Any]:
    """Train the pure offer microstructure specialist strictly on ``fit_rows``."""

    started = time.perf_counter()
    matrix = np.asarray(X, dtype=np.float64)
    names = list(feature_names or OFFER_FEATURE_NAMES)
    fit_idx = np.asarray(fit_rows, dtype=np.int64).reshape(-1)
    val_idx = np.asarray(val_rows, dtype=np.int64).reshape(-1)
    models: dict[str, Any] = {}
    shrinkage: dict[str, dict[str, float]] = {}
    bands: dict[str, dict[str, float]] = {}
    validation: dict[str, dict[str, float]] = {}
    patterns: dict[str, list[dict[str, Any]]] = {}

    for order, horizon in enumerate(horizons):
        y = _as_float(targets.get(horizon))
        if y.size != matrix.shape[0]:
            continue
        night = np.asarray(
            overnight.get(horizon, np.zeros(y.size, dtype=bool)), dtype=bool
        )
        mature = np.asarray(
            matured.get(horizon, np.ones(y.size, dtype=bool)), dtype=bool
        )
        ok_fit = fit_idx[mature[fit_idx] & np.isfinite(y[fit_idx])]
        ok_val = val_idx[mature[val_idx] & np.isfinite(y[val_idx])]
        if ok_fit.size < 120 or ok_val.size < 20:
            continue
        model = fit_lightgbm_l1(
            matrix[ok_fit],
            y[ok_fit],
            X_val=matrix[ok_val],
            y_val=y[ok_val],
            num_leaves=15,
            max_depth=4,
            min_child_samples=80,
            colsample_bytree=0.75,
            reg_alpha=5.0,
            reg_lambda=25.0,
            n_estimators=220,
            learning_rate=0.035,
            n_jobs=int(n_jobs),
            seed=int(order),
        )
        raw = np.asarray(model.predict(matrix), dtype=np.float64)
        alphas = _fit_arm_shrinkage(raw, y, ok_val, night)
        scaled = np.where(night, alphas["overnight"], alphas["intraday"]) * raw
        residual = y[ok_val] - scaled[ok_val]
        bands[horizon] = {
            "p10_bps": float(np.percentile(residual, 10)) if residual.size else 0.0,
            "p90_bps": float(np.percentile(residual, 90)) if residual.size else 0.0,
            "sigma_bps": float(np.std(residual)) if residual.size else 0.0,
        }
        mae = float(np.mean(np.abs(scaled[ok_val] - y[ok_val])))
        zero_mae = float(np.mean(np.abs(y[ok_val])))
        validation[horizon] = {
            "val_n": int(ok_val.size),
            "val_mae_bps": round(mae, 4),
            "val_zero_mae_bps": round(zero_mae, 4),
            "val_skill_pct": (
                round(100.0 * (1.0 - mae / zero_mae), 3) if zero_mae > 0.0 else 0.0
            ),
        }
        patterns[horizon] = _fit_micro_pattern_thresholds(
            matrix[ok_fit], y[ok_fit], names
        )
        models[horizon] = model
        shrinkage[horizon] = alphas

    if not models:
        raise RuntimeError("offer microstructure specialist could not be trained")

    bundle: dict[str, Any] = {
        "schema_version": OFFER_MICRO_BUNDLE_SCHEMA,
        "created_at_utc": utc_now_iso(),
        "horizons": [horizon for horizon in horizons if horizon in models],
        "feature_names": names,
        "n_features": len(names),
        "models": models,
        "shrinkage": shrinkage,
        "bands": bands,
        "residual_convention": RESIDUAL_CONVENTION_ACTUAL_MINUS_PRED,
        "validation": validation,
        "pattern_thresholds": patterns,
        "n_fit_rows": int(fit_idx.size),
        "n_val_rows": int(val_idx.size),
        "train_seconds": round(time.perf_counter() - started, 2),
    }
    bundle["bundle_path"] = _write_bundle(bundle_path, bundle)
    return bundle



MICRO_PATTERN_TITLES_FA: dict[str, str] = {
    "buy_price_chase_32": "پرش قیمت خریدار روی آفرهای پیاپی",
    "sell_undercut_pressure_32": "فروش زیرکش قیمت توسط فروشندگان",
    "net_quote_step_16": "گام خالص قیمت در ۱۶ آفر اخیر",
    "net_quote_step_32": "گام خالص قیمت در ۳۲ آفر اخیر",
    "net_quote_step_64": "گام خالص قیمت در ۶۴ آفر اخیر",
    "step_accel_16_vs_64": "شتاب گام قیمت کوتاه‌مدت",
    "dt_accel_16_vs_128": "شتاب نرخ ورود آفر",
    "arrival_rate_16_vs_64": "افزایش نرخ ورود آفر",
    "signed_burst_accel_32": "شتاب جهت‌دار آفرها",
    "buy_absorption_32": "جذب حجم خرید بدون افزایش قیمت",
    "sell_absorption_32": "جذب حجم فروش بدون کاهش قیمت",
    "coded_10k_signed_64": "رانت پایانه ۱۰ هزار تومانی",
    "coded_100k_signed_64": "رانت پایانه ۱۰۰ هزار تومانی",
    "rare_ending_signed_64": "پایانه‌های کم‌تکرار جهت‌دار",
    "cond_signed_32": "آفر شرطی جهت‌دار",
    "p_buy_given_buy_64": "احتمال ادامه خرید پس از خرید",
    "p_sell_given_sell_64": "احتمال ادامه فروش پس از فروش",
    "side_autocorr_64": "خودهمبستگی سمت آفرها",
    "flip_accel_16_vs_64": "شتاب چرخش سمت آفرها",
}


def _active_micro_patterns(
    bundle: Mapping[str, Any],
    names: Sequence[str],
    row: np.ndarray,
    horizon: str,
    *,
    limit: int = 4,
) -> list[dict[str, Any]]:
    """Up to ``limit`` crisp, pre-cutoff-calibrated active micro patterns."""

    table = (bundle.get("pattern_thresholds") or {}).get(horizon) or []
    index = {name: position for position, name in enumerate(names)}
    active: list[dict[str, Any]] = []
    for item in table:
        name = str(item.get("feature") or "")
        position = index.get(name)
        if position is None:
            continue
        std = _safe_float(item.get("std"))
        if std <= 1e-9:
            continue
        z = _safe_float(row[position] - _safe_float(item.get("mean"))) / std
        if abs(z) < 1.0:
            continue
        active.append(
            {
                "code": name,
                "title_fa": MICRO_PATTERN_TITLES_FA.get(name, name),
                "z": round(z, 3),
                "signed_bps": round(_safe_float(item.get("signed_bps")), 3),
                "direction": direction_from_bps(
                    _safe_float(item.get("signed_bps")) * (1.0 if z >= 0 else -1.0)
                ),
            }
        )
    active.sort(key=lambda item: -abs(item["z"]))
    return active[: int(limit)]


def predict_offer_microstructure_bundle(
    bundle: Mapping[str, Any], stream: OfferRentStream, tick_epoch: int
) -> dict[str, Any]:
    """Predict every bundle horizon for one causally built live offer stream."""

    names, matrix = build_offer_feature_matrix(
        stream, np.asarray([int(tick_epoch)], dtype=np.int64)
    )
    required = list(bundle.get("feature_names") or names)
    aligned = _align_columns(required, names, matrix)
    overnight = _crosses_overnight(
        int(tick_epoch), int(tick_epoch) + HORIZON_SECONDS["30m"]
    )
    spot = np.asarray(stream.clean_price_toman, dtype=np.float64)[
        np.asarray(stream.is_spot, dtype=bool)
    ]
    reference_price = float(spot[-1]) if spot.size else 0.0
    if reference_price <= 0.0:
        finite = np.asarray(stream.clean_price_toman, dtype=np.float64)
        finite = finite[np.isfinite(finite)]
        reference_price = float(finite[-1]) if finite.size else 0.0

    out: dict[str, dict[str, Any]] = {}
    for horizon in bundle.get("horizons") or []:
        model = (bundle.get("models") or {}).get(horizon)
        if model is None:
            continue
        raw = float(np.asarray(model.predict(aligned[0:1]))[0])
        shrink = (bundle.get("shrinkage") or {}).get(horizon) or {}
        night = _crosses_overnight(
            int(tick_epoch), int(tick_epoch) + HORIZON_SECONDS[horizon]
        )
        alpha = _safe_float(
            shrink.get("overnight" if night else "intraday"), 1.0
        )
        pred_bps = float(alpha * raw)
        band = (bundle.get("bands") or {}).get(horizon) or {}
        p10_bps, p90_bps = _apply_residual_band(
            pred_bps,
            band,
            residual_convention=bundle.get("residual_convention"),
        )
        out[horizon] = {
            "pred_bps": pred_bps,
            "raw_bps": raw,
            "alpha": alpha,
            "crosses_overnight": night,
            "reference_price_toman": reference_price,
            "p10_bps": p10_bps,
            "p90_bps": p90_bps,
            "active_micro_patterns": _active_micro_patterns(
                bundle, required, aligned[0], horizon
            ),
        }
    return out



def run_offer_microstructure_pod(
    tick_epoch: int,
    *,
    offers_parquet_path: Path | str = DEFAULT_BUBBLE_OFFERS_PARQUET,
    bundle_path: Path | str | None = None,
) -> tuple[list[PodSignal], PodHealth]:
    """Pure offer-by-offer microstructure pod (fail-open, strictly causal)."""

    started = time.perf_counter()
    tick = int(tick_epoch)
    target_bundle = bundle_path if bundle_path is not None else DEFAULT_OFFER_MICRO_BUNDLE
    bundle = load_pod_bundle(target_bundle)
    if not bundle or not bundle.get("models"):
        return _flat_pod(
            tick,
            "offer_microstructure_pod",
            POD_HORIZONS,
            status="DEGRADED",
            error_msg=f"offer microstructure bundle missing: {target_bundle}",
            latency_ms=_elapsed_ms(started),
        )
    try:
        stream = build_live_offer_stream_for_tick(offers_parquet_path, tick)
        predictions = predict_offer_microstructure_bundle(bundle, stream, tick)
    except Exception as exc:  # noqa: BLE001 - fail open, never raise
        return _flat_pod(
            tick,
            "offer_microstructure_pod",
            POD_HORIZONS,
            status="OFFLINE",
            error_msg=f"{type(exc).__name__}: {exc}",
            latency_ms=_elapsed_ms(started),
        )
    if not predictions:
        return _flat_pod(
            tick,
            "offer_microstructure_pod",
            POD_HORIZONS,
            status="DEGRADED",
            error_msg="bundle produced no horizon prediction",
            latency_ms=_elapsed_ms(started),
        )

    last_offer_epoch = int(
        np.asarray(stream.occurred_epoch, dtype=np.int64)[-1]
    ) if len(stream) else 0
    freshness = max(tick - last_offer_epoch, 0) if last_offer_epoch else 0
    latency = _elapsed_ms(started)
    signals: list[PodSignal] = []
    missing: list[str] = []
    for horizon in POD_HORIZONS:
        payload = predictions.get(horizon)
        if payload is None:
            missing.append(horizon)
            continue
        pred_bps = float(payload["pred_bps"])
        reference = _safe_float(payload["reference_price_toman"])
        patterns = list(payload["active_micro_patterns"])
        signals.append(
            PodSignal(
                tick_epoch=tick,
                pod_name="offer_microstructure_pod",
                horizon=horizon,
                status=classify_freshness_status(
                    freshness,
                    tick_epoch=tick,
                    market="TEHRAN",
                    stale_after_sec=STALE_AFTER_SECONDS,
                ),
                direction=direction_from_bps(pred_bps),
                strength=_clip(abs(pred_bps) / 25.0, 0.0, 1.0),
                confidence=_clip(
                    0.35 + abs(pred_bps) / 80.0 + 0.04 * len(patterns), 0.0, 1.0
                ),
                pred_bps=pred_bps,
                pred_toman=reference * math.expm1(pred_bps / BPS)
                if reference > 0.0
                else 0.0,
                p10_bps=float(payload["p10_bps"]),
                p50_bps=pred_bps,
                p90_bps=float(payload["p90_bps"]),
                regime="OFFER_MICRO",
                source_bar_epoch=last_offer_epoch,
                freshness_sec=freshness,
                latency_ms=latency,
                evidence={
                    "raw_bps": round(_safe_float(payload["raw_bps"]), 3),
                    "shrinkage_alpha": round(_safe_float(payload["alpha"]), 4),
                    "crosses_overnight": bool(payload["crosses_overnight"]),
                    "active_micro_patterns": patterns,
                    "reference_price_toman": round(reference, 2),
                    "offers_in_window": int(len(stream)),
                    "pure_offer_columns": PURE_OFFER_COLUMN_COUNT,
                    "relational_columns": len(OFFER_RELATIONAL_FEATURE_NAMES),
                    "bundle_path": str(target_bundle),
                },
            )
        )
    if not signals:
        return _flat_pod(
            tick,
            "offer_microstructure_pod",
            POD_HORIZONS,
            status="DEGRADED",
            error_msg="no usable horizon in bundle",
            latency_ms=latency,
        )
    status = "OK"
    if missing:
        status = "DEGRADED"
    elif freshness > STALE_AFTER_SECONDS:
        status = classify_freshness_status(
            freshness,
            tick_epoch=tick,
            market="TEHRAN",
            stale_after_sec=STALE_AFTER_SECONDS,
        )
    return signals, PodHealth(
        pod_name="offer_microstructure_pod",
        label_fa=pod_label_fa("offer_microstructure_pod"),
        role_fa=pod_role_fa("offer_microstructure_pod"),
        status=status,
        optional=True,
        last_tick_epoch=tick,
        last_ok_epoch=tick if status == "OK" else None,
        freshness_sec=freshness,
        latency_ms=latency,
        error_msg=(
            f"missing horizons: {', '.join(missing)}" if missing else ""
        ),
    )



# ---------------------------------------------------------------------------
# Specialist 3: regime_time_pod (Market-Regime x Tehran calendar only)
# ---------------------------------------------------------------------------

EB_PRIOR_MASS = 100.0
EB_OVERNIGHT_PRIOR_MASS = 80.0

SESSION_BLOCKS: tuple[str, ...] = (
    "open_09_11",
    "midday_11_15",
    "us_overlap_15_18",
    "evening_18_20",
    "pre_close_20_22",
    "after_close_22_09",
)
SESSION_LABELS_FA: dict[str, str] = {
    "open_09_11": "آغاز بازار (۹ تا ۱۱)",
    "midday_11_15": "میان‌روز (۱۱ تا ۱۵)",
    "us_overlap_15_18": "هم‌پوشانی با بازار جهانی (۱۵ تا ۱۸)",
    "evening_18_20": "عصر (۱۸ تا ۲۰)",
    "pre_close_20_22": "پیش از بستن (۲۰ تا ۲۲)",
    "after_close_22_09": "پس از بستن (۲۲ تا ۹)",
}
WEEKDAY_GROUPS: tuple[str, ...] = (
    "sat_start",
    "sun_tue_mid",
    "wed_thu_end",
    "fri_thin",
)
WEEKDAY_GROUP_LABELS_FA: dict[str, str] = {
    "sat_start": "شنبه (آغاز هفته)",
    "sun_tue_mid": "یکشنبه تا سه‌شنبه",
    "wed_thu_end": "چهارشنبه و پنجشنبه",
    "fri_thin": "جمعه (بازار نازک)",
}
MONTH_PHASES: tuple[str, ...] = ("early", "mid", "late")

REGIME_TIME_FEATURE_NAMES: tuple[str, ...] = (
    "regime_code",
    "p_trend_up",
    "p_trend_down",
    "p_calm",
    "p_shock",
    "tehran_hour",
    "tehran_weekday",
    "jalali_day",
    "jalali_month",
    "crosses_overnight",
    "horizon_minutes",
    "eb_regime_bps",
    "eb_session_bps",
    "eb_weekday_bps",
    "eb_overnight_bps",
    "month_phase_early",
    "month_phase_mid",
    "month_phase_late",
)


def session_block_of(hour: float) -> str:
    value = float(hour) % 24.0
    if 9.0 <= value < 11.0:
        return "open_09_11"
    if 11.0 <= value < 15.0:
        return "midday_11_15"
    if 15.0 <= value < 18.0:
        return "us_overlap_15_18"
    if 18.0 <= value < 20.0:
        return "evening_18_20"
    if 20.0 <= value < 22.0:
        return "pre_close_20_22"
    return "after_close_22_09"


def weekday_group_of(weekday: int) -> str:
    value = int(weekday) % 7
    if value == 5:
        return "sat_start"
    if value in (6, 0, 1):
        return "sun_tue_mid"
    if value in (2, 3):
        return "wed_thu_end"
    return "fri_thin"


def month_phase_of(jalali_day: int) -> str:
    day = int(jalali_day)
    if day <= 10:
        return "early"
    if day <= 20:
        return "mid"
    return "late"


def _cell_stats(
    keys: Sequence[str], values: np.ndarray, rows: np.ndarray
) -> dict[str, tuple[float, float]]:
    idx = np.asarray(rows, dtype=np.int64)
    stats: dict[str, tuple[float, float]] = {}
    for position in idx:
        key = str(keys[int(position)])
        total, count = stats.get(key, (0.0, 0.0))
        stats[key] = (total + float(values[int(position)]), count + 1.0)
    return stats


def _shrunk_means(
    stats: Mapping[str, tuple[float, float]],
    prior: Mapping[str, float],
    global_mean: float,
    mass: float,
) -> dict[str, float]:
    out: dict[str, float] = {}
    for key, (total, count) in stats.items():
        base = float(prior.get(key, global_mean))
        out[key] = (total + mass * base) / (count + mass)
    return out


def build_calendar_context(
    epochs: Sequence[int] | np.ndarray, regime_probs: np.ndarray
) -> dict[str, np.ndarray]:
    """Tehran calendar block + regime context for every row (causal by epoch)."""

    ep = np.asarray(epochs, dtype=np.int64)
    n = int(ep.size)
    hours = np.zeros(n, dtype=np.float64)
    weekdays = np.zeros(n, dtype=np.int64)
    jalali_days = np.zeros(n, dtype=np.int64)
    jalali_months = np.zeros(n, dtype=np.int64)
    for position, epoch in enumerate(ep):
        parts = _tehran_parts(int(epoch))
        hours[position] = parts["tehran_hour"]
        weekdays[position] = parts["tehran_weekday"]
        jalali_days[position] = parts["jalali_day"]
        jalali_months[position] = parts["jalali_month"]
    probs = np.asarray(regime_probs, dtype=np.float64).reshape(n, 4)
    regime_codes = np.argmax(probs, axis=1).astype(np.int64)
    return {
        "epochs": ep,
        "regime_probs": probs,
        "regime_codes": regime_codes,
        "tehran_hour": hours,
        "tehran_weekday": weekdays,
        "jalali_day": jalali_days,
        "jalali_month": jalali_months,
        "session_block": np.asarray(
            [session_block_of(value) for value in hours], dtype=object
        ),
        "weekday_group": np.asarray(
            [weekday_group_of(int(value)) for value in weekdays], dtype=object
        ),
        "month_phase": np.asarray(
            [month_phase_of(int(value)) for value in jalali_days], dtype=object
        ),
    }



def fit_regime_time_eb_tables(
    context: Mapping[str, Any],
    target: np.ndarray,
    fit_rows: Sequence[int] | np.ndarray,
    *,
    prior_mass: float = EB_PRIOR_MASS,
    overnight_mass: float = EB_OVERNIGHT_PRIOR_MASS,
    crosses_overnight: np.ndarray | None = None,
) -> dict[str, Any]:
    """Hierarchical empirical-Bayes tables fitted ONLY on ``fit_rows``.

    Level 0 is the global mean per ``regime_code``; level 1 shrinks the session
    block / weekday group / overnight cells; level 2 shrinks each
    ``(regime_code, block)`` cell toward its level-1 parent.
    """

    rows = np.asarray(fit_rows, dtype=np.int64).reshape(-1)
    y = _as_float(target)
    rows = rows[(rows >= 0) & (rows < y.size) & np.isfinite(y[rows])]
    regimes = np.asarray(context["regime_codes"], dtype=np.int64)
    regime_keys = [MARKET_REGIMES[int(code)] for code in regimes]
    session_keys = [str(value) for value in context["session_block"]]
    weekday_keys = [str(value) for value in context["weekday_group"]]
    overnight = (
        np.asarray(crosses_overnight, dtype=bool)
        if crosses_overnight is not None
        else np.zeros(y.size, dtype=bool)
    )
    overnight_keys = ["overnight" if value else "intraday" for value in overnight]
    in_rows = rows[~overnight[rows]]
    if in_rows.size < 10:
        in_rows = rows

    global_mean = float(np.mean(y[in_rows])) if in_rows.size else 0.0
    level0_stats = _cell_stats(regime_keys, y, in_rows)
    level0 = {
        key: (total / count if count > 0.0 else global_mean)
        for key, (total, count) in level0_stats.items()
    }
    session_l1 = _shrunk_means(
        _cell_stats(session_keys, y, in_rows), {}, global_mean, prior_mass
    )
    weekday_l1 = _shrunk_means(
        _cell_stats(weekday_keys, y, in_rows), {}, global_mean, prior_mass
    )
    overnight_l1 = _shrunk_means(
        _cell_stats(overnight_keys, y, rows), {}, global_mean, overnight_mass
    )

    def _level2(
        child_keys: Sequence[str],
        parents: Mapping[str, float],
        use_rows: np.ndarray,
    ) -> dict[str, Any]:
        combo_keys = [
            f"{regime_keys[position]}|{child_keys[position]}"
            for position in range(y.size)
        ]
        stats = _cell_stats(combo_keys, y, use_rows)
        out: dict[str, Any] = {}
        for key, (total, count) in stats.items():
            regime_key, child = key.split("|", 1)
            parent = float(parents.get(child, global_mean))
            regime_prior = float(level0.get(regime_key, parent))
            out[key] = {
                "mean": (total + prior_mass * parent) / (count + prior_mass),
                "count": count,
                "parent_mean": parent,
                "regime_mean": regime_prior,
            }
        return out

    return {
        "prior_mass": float(prior_mass),
        "overnight_mass": float(overnight_mass),
        "global_mean": global_mean,
        "level0_regime": {str(k): float(v) for k, v in level0.items()},
        "level1_session": session_l1,
        "level1_weekday": weekday_l1,
        "level1_overnight": overnight_l1,
        "level2_session": _level2(session_keys, session_l1, in_rows),
        "level2_weekday": _level2(weekday_keys, weekday_l1, in_rows),
        "level2_overnight": _level2(overnight_keys, overnight_l1, rows),
        "regime_counts": {
            str(k): float(count) for k, (_t, count) in level0_stats.items()
        },
        "n_fit_rows": int(rows.size),
    }



def _eb_lookup(
    eb_tables: Mapping[str, Any],
    *,
    regime_code: str,
    session_block: str,
    weekday_group: str,
    overnight_key: str,
) -> tuple[float, float, float, float, float]:
    """Return ``(regime, session, weekday, overnight, sample_n)`` EB priors."""

    global_mean = _safe_float(eb_tables.get("global_mean"))
    level0 = eb_tables.get("level0_regime") or {}
    regime_mean = _safe_float(level0.get(regime_code), global_mean)
    values: list[float] = [regime_mean]
    sample_n = 0.0
    for table_name, parent_name, child in (
        ("level2_session", "level1_session", session_block),
        ("level2_weekday", "level1_weekday", weekday_group),
        ("level2_overnight", "level1_overnight", overnight_key),
    ):
        cell = (eb_tables.get(table_name) or {}).get(f"{regime_code}|{child}") or {}
        parent_table = eb_tables.get(parent_name) or {}
        parent = _safe_float(parent_table.get(child), regime_mean)
        fallback = 0.5 * (regime_mean + parent)
        values.append(_safe_float(cell.get("mean"), fallback))
        sample_n += _safe_float(cell.get("count"))
    return values[0], values[1], values[2], values[3], sample_n


def build_regime_time_matrix(
    context: Mapping[str, Any],
    eb_tables: Mapping[str, Any],
    horizon: str,
    *,
    rows: Sequence[int] | np.ndarray | None = None,
    overnight: np.ndarray | None = None,
) -> np.ndarray:
    """Feature matrix for one horizon (EB priors + pure regime/calendar block)."""

    n = int(np.asarray(context["regime_codes"]).size)
    idx = (
        np.arange(n, dtype=np.int64)
        if rows is None
        else np.asarray(rows, dtype=np.int64)
    )
    night = np.zeros(n, dtype=bool) if overnight is None else np.asarray(
        overnight, dtype=bool
    )
    minutes = float(HORIZON_MINUTES.get(horizon, 60))
    regime_probs = np.asarray(context["regime_probs"], dtype=np.float64)
    matrix = np.zeros((idx.size, len(REGIME_TIME_FEATURE_NAMES)), dtype=np.float64)
    for position, row in enumerate(idx):
        code = MARKET_REGIMES[int(context["regime_codes"][row])]
        block = str(context["session_block"][row])
        group = str(context["weekday_group"][row])
        overnight_key = "overnight" if bool(night[row]) else "intraday"
        eb_regime, eb_session, eb_weekday, eb_overnight, _n = _eb_lookup(
            eb_tables,
            regime_code=code,
            session_block=block,
            weekday_group=group,
            overnight_key=overnight_key,
        )
        phase = str(context["month_phase"][row])
        matrix[position] = (
            float(context["regime_codes"][row]),
            float(regime_probs[row, 0]),
            float(regime_probs[row, 1]),
            float(regime_probs[row, 2]),
            float(regime_probs[row, 3]),
            float(context["tehran_hour"][row]),
            float(context["tehran_weekday"][row]),
            float(context["jalali_day"][row]),
            float(context["jalali_month"][row]),
            1.0 if bool(night[row]) else 0.0,
            minutes,
            eb_regime,
            eb_session,
            eb_weekday,
            eb_overnight,
            1.0 if phase == "early" else 0.0,
            1.0 if phase == "mid" else 0.0,
            1.0 if phase == "late" else 0.0,
        )
    return matrix



EB_BLEND_WEIGHTS: dict[str, float] = {
    "session": 0.45,
    "weekday": 0.35,
    "overnight": 0.20,
}


def _eb_blend(
    eb_session: float, eb_weekday: float, eb_overnight: float
) -> float:
    return (
        EB_BLEND_WEIGHTS["session"] * _safe_float(eb_session)
        + EB_BLEND_WEIGHTS["weekday"] * _safe_float(eb_weekday)
        + EB_BLEND_WEIGHTS["overnight"] * _safe_float(eb_overnight)
    )


def _fit_blend_alpha(
    gbm: np.ndarray,
    eb: np.ndarray,
    target: np.ndarray,
    rows: np.ndarray,
    *,
    min_gain_bps: float = 0.05,
    max_alpha: float = 1.0,
) -> tuple[float, float, float]:
    """Chronological val-fit of ``(blend_w, alpha)`` minimising MAE with zero-gain gate."""

    idx = np.asarray(rows, dtype=np.int64)
    idx = idx[np.isfinite(target[idx]) & np.isfinite(gbm[idx]) & np.isfinite(eb[idx])]
    if idx.size < 10:
        return 0.5, 0.0, float("inf")
    zero_mae = float(np.mean(np.abs(target[idx])))
    best = (0.5, 0.0, zero_mae)
    alpha_cap = float(max(0.0, min(1.0, max_alpha)))
    alphas = np.linspace(0.0, alpha_cap, 21) if alpha_cap > 0.0 else np.asarray([0.0])
    for weight in np.linspace(0.0, 1.0, 11):
        blended = weight * gbm + (1.0 - weight) * eb
        for alpha in alphas:
            mae = float(np.mean(np.abs(alpha * blended[idx] - target[idx])))
            if mae < best[2] - 1e-12:
                best = (float(weight), float(alpha), mae)
    if best[1] > 0.0 and zero_mae - best[2] < float(min_gain_bps):
        return 0.5, 0.0, zero_mae
    return best


def train_regime_time_bundle(
    context: Mapping[str, Any],
    targets: Mapping[str, np.ndarray],
    fit_rows: Sequence[int] | np.ndarray,
    val_rows: Sequence[int] | np.ndarray,
    *,
    overnight: Mapping[str, np.ndarray] | None = None,
    matured: Mapping[str, np.ndarray] | None = None,
    horizons: Sequence[str] = ("30m", "60m", "240m"),
    n_jobs: int = 4,
    bundle_path: Path | str | None = None,
) -> dict[str, Any]:
    """Train the regime x Tehran-calendar specialist strictly on ``fit_rows``.

    ``matured`` masks out rows whose horizon never actually printed (closures /
    gaps), so an unmatured 0.0 placeholder label can never reach the EB tables,
    the LightGBM fit, or the validation MAE / shrinkage.
    """

    started = time.perf_counter()
    fit_idx = np.asarray(fit_rows, dtype=np.int64).reshape(-1)
    val_idx = np.asarray(val_rows, dtype=np.int64).reshape(-1)
    night_map = dict(overnight or {})
    matured_map = dict(matured or {})
    models: dict[str, Any] = {}
    eb_tables: dict[str, Any] = {}
    blend: dict[str, dict[str, float]] = {}
    validation: dict[str, dict[str, float]] = {}

    for order, horizon in enumerate(horizons):
        y = _as_float(targets.get(horizon))
        if y.size == 0:
            continue
        night = np.asarray(
            night_map.get(horizon, np.zeros(y.size, dtype=bool)), dtype=bool
        )
        mature = np.asarray(
            matured_map.get(horizon, np.ones(y.size, dtype=bool)), dtype=bool
        )
        ok_fit = fit_idx[mature[fit_idx] & np.isfinite(y[fit_idx])]
        ok_val = val_idx[mature[val_idx] & np.isfinite(y[val_idx])]
        if ok_fit.size < 120 or ok_val.size < 30:
            continue
        in_fit = ok_fit[~night[ok_fit]]
        in_median = float(np.median(y[in_fit])) if in_fit.size > 0 else 0.0
        y_train = np.where(~night, y - in_median, y)
        tables = fit_regime_time_eb_tables(
            context, y_train, ok_fit, crosses_overnight=night
        )
        matrix = build_regime_time_matrix(context, tables, horizon, overnight=night)
        eb_column = (
            EB_BLEND_WEIGHTS["session"] * matrix[:, 12]
            + EB_BLEND_WEIGHTS["weekday"] * matrix[:, 13]
            + EB_BLEND_WEIGHTS["overnight"] * matrix[:, 14]
        )
        model = fit_lightgbm_l1(
            matrix[ok_fit],
            y_train[ok_fit],
            X_val=matrix[ok_val],
            y_val=y[ok_val],
            num_leaves=7,
            max_depth=3,
            min_child_samples=120,
            colsample_bytree=0.7,
            reg_alpha=2.0,
            reg_lambda=30.0,
            n_estimators=250,
            learning_rate=0.03,
            n_jobs=int(n_jobs),
            seed=int(order),
        )
        gbm = np.asarray(model.predict(matrix), dtype=np.float64)
        in_val = ok_val[~night[ok_val]]
        ov_val = ok_val[night[ok_val]]
        w_glob, alpha_glob, mae = _fit_blend_alpha(
            gbm, eb_column, y, ok_val, min_gain_bps=0.05, max_alpha=0.75
        )
        w_in, alpha_in, _ = (
            _fit_blend_alpha(
                gbm, eb_column, y, in_val, min_gain_bps=0.10, max_alpha=0.50
            )
            if in_val.size >= 10
            else (0.5, 0.0, float("inf"))
        )
        w_ov, alpha_ov, _ = (
            _fit_blend_alpha(
                gbm, eb_column, y, ov_val, min_gain_bps=0.05, max_alpha=1.00
            )
            if ov_val.size >= 10
            else (w_glob, alpha_glob, mae)
        )
        blended = np.where(
            night,
            alpha_ov * (w_ov * gbm + (1.0 - w_ov) * eb_column),
            alpha_in * (w_in * gbm + (1.0 - w_in) * eb_column),
        )
        mae = float(np.mean(np.abs(blended[ok_val] - y[ok_val])))
        zero_mae = float(np.mean(np.abs(y[ok_val])))
        validation[horizon] = {
            "val_n": int(ok_val.size),
            "val_mae_bps": round(mae, 4),
            "val_zero_mae_bps": round(zero_mae, 4),
            "val_skill_pct": (
                round(100.0 * (1.0 - mae / zero_mae), 3) if zero_mae > 0.0 else 0.0
            ),
            "eb_only_mae_bps": round(
                float(np.mean(np.abs(eb_column[ok_val] - y[ok_val]))), 4
            ),
        }
        models[horizon] = model
        eb_tables[horizon] = tables
        blend[horizon] = {
            "w_gbm": round(w_glob, 4),
            "alpha": round(alpha_glob, 4),
            "w_gbm_intraday": round(w_in, 4),
            "alpha_intraday": round(alpha_in, 4),
            "w_gbm_overnight": round(w_ov, 4),
            "alpha_overnight": round(alpha_ov, 4),
        }
        _ = blended

    if not models:
        raise RuntimeError("regime-time specialist could not be trained")

    bundle: dict[str, Any] = {
        "schema_version": REGIME_TIME_BUNDLE_SCHEMA,
        "created_at_utc": utc_now_iso(),
        "horizons": [horizon for horizon in horizons if horizon in models],
        "feature_names": list(REGIME_TIME_FEATURE_NAMES),
        "models": models,
        "eb_tables": eb_tables,
        "blend": blend,
        "eb_blend_weights": dict(EB_BLEND_WEIGHTS),
        "validation": validation,
        "session_blocks": list(SESSION_BLOCKS),
        "weekday_groups": list(WEEKDAY_GROUPS),
        "n_fit_rows": int(fit_idx.size),
        "n_val_rows": int(val_idx.size),
        "train_seconds": round(time.perf_counter() - started, 2),
    }
    bundle["bundle_path"] = _write_bundle(bundle_path, bundle)
    return bundle



def _regime_payload_from_signals(
    regime_signals: Sequence[PodSignal] | None,
) -> tuple[str, np.ndarray, dict[str, Any]]:
    """Extract ``(regime_code, probs, evidence)`` from the regime pod signals."""

    for signal in regime_signals or ():
        evidence = dict(signal.evidence or {})
        code = str(evidence.get("regime_code") or "")
        if code in MARKET_REGIMES:
            probs = np.zeros(len(MARKET_REGIMES), dtype=np.float64)
            for name, value in (evidence.get("probabilities") or {}).items():
                if name in MARKET_REGIMES:
                    probs[MARKET_REGIMES.index(str(name))] = _safe_float(value)
            if float(probs.sum()) <= 0.0:
                probs[MARKET_REGIMES.index(code)] = 1.0
            total = float(probs.sum())
            return code, probs / max(total, 1e-12), evidence
    probs = np.zeros(len(MARKET_REGIMES), dtype=np.float64)
    probs[MARKET_REGIMES.index(DEFAULT_MARKET_REGIME)] = 1.0
    return DEFAULT_MARKET_REGIME, probs, {}


def predict_regime_time_bundle(
    bundle: Mapping[str, Any],
    *,
    tick_epoch: int,
    regime_code: str,
    regime_probs: np.ndarray,
    horizons: Sequence[str] | None = None,
) -> dict[str, dict[str, Any]]:
    """Sub-5ms live inference for the regime x calendar specialist."""

    probs = np.asarray(regime_probs, dtype=np.float64).reshape(1, len(MARKET_REGIMES))
    context = build_calendar_context(
        np.asarray([int(tick_epoch)], dtype=np.int64), probs
    )
    codes = np.asarray([regime_code], dtype=object)
    context["regime_codes"] = np.asarray(
        [MARKET_REGIMES.index(codes[0]) if codes[0] in MARKET_REGIMES else 2],
        dtype=np.int64,
    )
    out: dict[str, dict[str, Any]] = {}
    for horizon in list(horizons or bundle.get("horizons") or []):
        model = (bundle.get("models") or {}).get(horizon)
        tables = (bundle.get("eb_tables") or {}).get(horizon)
        if model is None or not tables:
            continue
        night = np.asarray(
            [_crosses_overnight(int(tick_epoch), int(tick_epoch) + HORIZON_SECONDS[horizon])],
            dtype=bool,
        )
        matrix = build_regime_time_matrix(
            context, tables, horizon, overnight=night
        )
        eb_column = _eb_blend(matrix[0, 12], matrix[0, 13], matrix[0, 14])
        gbm = float(np.asarray(model.predict(matrix))[0])
        settings = (bundle.get("blend") or {}).get(horizon) or {}
        is_ov = bool(night[0])
        weight = _safe_float(
            settings.get("w_gbm_overnight" if is_ov else "w_gbm_intraday"),
            _safe_float(settings.get("w_gbm"), 0.5),
        )
        alpha = _safe_float(
            settings.get("alpha_overnight" if is_ov else "alpha_intraday"),
            _safe_float(settings.get("alpha"), 1.0),
        )
        blended = weight * gbm + (1.0 - weight) * eb_column
        eb_regime, eb_session, eb_weekday, eb_overnight, sample_n = _eb_lookup(
            tables,
            regime_code=str(regime_code),
            session_block=session_block_of(context["tehran_hour"][0]),
            weekday_group=weekday_group_of(int(context["tehran_weekday"][0])),
            overnight_key="overnight" if bool(night[0]) else "intraday",
        )
        out[horizon] = {
            "pred_bps": float(alpha * blended),
            "blend_bps": float(blended),
            "gbm_bps": gbm,
            "eb_bps": float(eb_column),
            "eb_regime_bps": float(eb_regime),
            "eb_session_bps": float(eb_session),
            "eb_weekday_bps": float(eb_weekday),
            "eb_overnight_bps": float(eb_overnight),
            "w_gbm": weight,
            "alpha": alpha,
            "sample_n": int(sample_n),
            "crosses_overnight": bool(night[0]),
            "session_block": session_block_of(context["tehran_hour"][0]),
            "weekday_group": weekday_group_of(int(context["tehran_weekday"][0])),
            "month_phase": str(context["month_phase"][0]),
        }
    return out



def run_regime_time_pod(
    tick_epoch: int,
    *,
    regime_signals: Sequence[PodSignal] | None = None,
    bundle_path: Path | str | None = None,
) -> tuple[list[PodSignal], PodHealth]:
    """Regime x Tehran-calendar pod: pure regime/gate lookup, runs in < 5 ms."""

    started = time.perf_counter()
    tick = int(tick_epoch)
    target_bundle = bundle_path if bundle_path is not None else DEFAULT_REGIME_TIME_BUNDLE
    bundle = load_pod_bundle(target_bundle)
    if not bundle or not bundle.get("models"):
        return _flat_pod(
            tick,
            "regime_time_pod",
            POD_HORIZONS,
            status="DEGRADED",
            error_msg=f"regime-time bundle missing: {target_bundle}",
            latency_ms=_elapsed_ms(started),
        )
    regime_code, regime_probs, regime_evidence = _regime_payload_from_signals(
        regime_signals
    )
    try:
        predictions = predict_regime_time_bundle(
            bundle,
            tick_epoch=tick,
            regime_code=regime_code,
            regime_probs=regime_probs,
        )
    except Exception as exc:  # noqa: BLE001 - fail open, never raise
        return _flat_pod(
            tick,
            "regime_time_pod",
            POD_HORIZONS,
            status="DEGRADED",
            error_msg=f"{type(exc).__name__}: {exc}",
            latency_ms=_elapsed_ms(started),
        )
    if not predictions:
        return _flat_pod(
            tick,
            "regime_time_pod",
            POD_HORIZONS,
            status="DEGRADED",
            error_msg="regime-time bundle has no usable horizon",
            latency_ms=_elapsed_ms(started),
        )

    latency = _elapsed_ms(started)
    regime_fa = MARKET_REGIME_LABELS_FA.get(regime_code, "")
    signals: list[PodSignal] = []
    missing: list[str] = []
    for horizon in POD_HORIZONS:
        payload = predictions.get(horizon)
        if payload is None:
            missing.append(horizon)
            continue
        pred_bps = float(payload["pred_bps"])
        session_fa = SESSION_LABELS_FA.get(str(payload["session_block"]), "")
        weekday_fa = WEEKDAY_GROUP_LABELS_FA.get(str(payload["weekday_group"]), "")
        sigma = max(abs(float(payload["eb_bps"])) * 0.6, 6.0)
        signals.append(
            PodSignal(
                tick_epoch=tick,
                pod_name="regime_time_pod",
                horizon=horizon,
                status="OK",
                direction=direction_from_bps(pred_bps),
                strength=_clip(abs(pred_bps) / 20.0, 0.0, 1.0),
                confidence=_clip(
                    0.30
                    + min(float(payload["sample_n"]) / 400.0, 0.4)
                    + abs(pred_bps) / 90.0,
                    0.0,
                    1.0,
                ),
                pred_bps=pred_bps,
                pred_toman=0.0,
                p10_bps=pred_bps - 1.2816 * sigma,
                p50_bps=pred_bps,
                p90_bps=pred_bps + 1.2816 * sigma,
                regime=regime_code,
                source_bar_epoch=tick,
                freshness_sec=0,
                latency_ms=latency,
                evidence={
                    "regime_code": regime_code,
                    "regime_fa": regime_fa,
                    "session_block": str(payload["session_block"]),
                    "session_fa": session_fa,
                    "weekday_group": str(payload["weekday_group"]),
                    "weekday_group_fa": weekday_fa,
                    "month_phase": str(payload["month_phase"]),
                    "sample_n": int(payload["sample_n"]),
                    "eb_regime_bps": round(float(payload["eb_regime_bps"]), 3),
                    "eb_session_bps": round(float(payload["eb_session_bps"]), 3),
                    "eb_weekday_bps": round(float(payload["eb_weekday_bps"]), 3),
                    "eb_overnight_bps": round(float(payload["eb_overnight_bps"]), 3),
                    "eb_blend_bps": round(float(payload["eb_bps"]), 3),
                    "gbm_bps": round(float(payload["gbm_bps"]), 3),
                    "w_gbm": round(float(payload["w_gbm"]), 4),
                    "alpha": round(float(payload["alpha"]), 4),
                    "crosses_overnight": bool(payload["crosses_overnight"]),
                    "regime_probabilities": regime_evidence.get("probabilities", {}),
                    "bundle_path": str(target_bundle),
                    "note_fa": (
                        f"تمایل تاریخی {regime_fa} در {session_fa} و {weekday_fa} "
                        f"با {int(payload['sample_n'])} نمونه"
                    ),
                },
            )
        )
    if not signals:
        return _flat_pod(
            tick,
            "regime_time_pod",
            POD_HORIZONS,
            status="DEGRADED",
            error_msg="regime-time bundle produced no signal",
            latency_ms=latency,
        )
    status = "OK" if not missing else "DEGRADED"
    return signals, PodHealth(
        pod_name="regime_time_pod",
        label_fa=pod_label_fa("regime_time_pod"),
        role_fa=pod_role_fa("regime_time_pod"),
        status=status,
        optional=True,
        last_tick_epoch=tick,
        last_ok_epoch=tick if status == "OK" else None,
        freshness_sec=0,
        latency_ms=latency,
        error_msg=f"missing horizons: {', '.join(missing)}" if missing else "",
    )



# ---------------------------------------------------------------------------
# Specialist 4: cross_asset_leadlag_pod (cross-asset lead-lag + term structure)
# ---------------------------------------------------------------------------

LEADLAG_ASSETS: tuple[str, ...] = (
    "ABSHODEH_PAPER_TOMORROW",
    "ABSHODEH_PAPER_TODAY",
    "ABSHODEH_PHYSICAL_TOMORROW",
    "ABSHODEH_SWIM_TOMORROW",
    "HERAT_PAPER_TOMORROW",
    "HERAT_CASH",
    "USDT_IRT",
    "XAUUSD",
)
LEADLAG_SHORT: dict[str, str] = {
    "ABSHODEH_PAPER_TOMORROW": "absh",
    "ABSHODEH_PAPER_TODAY": "absh_today",
    "ABSHODEH_PHYSICAL_TOMORROW": "absh_phys",
    "ABSHODEH_SWIM_TOMORROW": "absh_swim",
    "HERAT_PAPER_TOMORROW": "herat",
    "HERAT_CASH": "herat_cash",
    "USDT_IRT": "usdt",
    "XAUUSD": "xau",
}
LEADLAG_HORIZONS: tuple[tuple[str, int], ...] = (
    ("5m", 1),
    ("15m", 3),
    ("30m", 6),
    ("60m", 12),
    ("240m", 48),
)
LEADLAG_SHORT_HORIZONS: tuple[tuple[str, int], ...] = (
    ("5m", 1),
    ("15m", 3),
    ("30m", 6),
    ("60m", 12),
)
LEADLAG_STALE_CAP_HOURS = 24.0

#: ``(column_prefix, left_asset, right_asset)`` spread pairs used by the
#: term-structure columns. Every pair has a ``*_bps`` level column plus
#: ``*_chg_30m_bps`` / ``*_chg_60m_bps`` exact timestamp-lagged changes.
_SPREAD_PAIRS: tuple[tuple[str, str, str], ...] = (
    (
        "absh_paper_tom_vs_today",
        "ABSHODEH_PAPER_TOMORROW",
        "ABSHODEH_PAPER_TODAY",
    ),
    (
        "absh_physical_tom_vs_paper_tom",
        "ABSHODEH_PHYSICAL_TOMORROW",
        "ABSHODEH_PAPER_TOMORROW",
    ),
    (
        "absh_swim_tom_vs_paper_tom",
        "ABSHODEH_SWIM_TOMORROW",
        "ABSHODEH_PAPER_TOMORROW",
    ),
    ("herat_tom_vs_cash", "HERAT_PAPER_TOMORROW", "HERAT_CASH"),
)
_SPREAD_COLUMN_NAMES: dict[tuple[str, str], str] = {
    (left, right): name for name, left, right in _SPREAD_PAIRS
}

CROSS_ASSET_FEATURE_NAMES: tuple[str, ...] = tuple(
    [
        f"ret_{LEADLAG_SHORT[asset]}_{label}"
        for asset in (
            "ABSHODEH_PAPER_TOMORROW",
            "HERAT_PAPER_TOMORROW",
            "USDT_IRT",
            "XAUUSD",
        )
        for label, _bars in LEADLAG_HORIZONS
    ]
    + [f"catchup_xau_minus_absh_{label}" for label, _b in LEADLAG_HORIZONS]
    + [f"catchup_herat_minus_absh_{label}" for label, _b in LEADLAG_HORIZONS]
    + [f"catchup_usdt_minus_herat_{label}" for label, _b in LEADLAG_SHORT_HORIZONS]
    + [f"catchup_usdt_minus_absh_{label}" for label, _b in LEADLAG_SHORT_HORIZONS]
    + [
        f"z_{short}_{label}"
        for short in ("herat", "usdt", "xau")
        for label, _b in (("15m", 3), ("60m", 12), ("240m", 48))
    ]
    + [
        "absh_paper_tom_vs_today_bps",
        "absh_physical_tom_vs_paper_tom_bps",
        "absh_swim_tom_vs_paper_tom_bps",
        "absh_paper_tom_vs_today_chg_30m_bps",
        "absh_paper_tom_vs_today_chg_60m_bps",
        "absh_physical_tom_vs_paper_tom_chg_30m_bps",
        "absh_physical_tom_vs_paper_tom_chg_60m_bps",
        "absh_swim_tom_vs_paper_tom_chg_30m_bps",
        "absh_swim_tom_vs_paper_tom_chg_60m_bps",
        "herat_tom_vs_cash_bps",
        "herat_tom_vs_cash_chg_60m_bps",
    ]
    + [
        f"stale_hours_{LEADLAG_SHORT[asset]}"
        for asset in (
            "ABSHODEH_PAPER_TOMORROW",
            "HERAT_PAPER_TOMORROW",
            "USDT_IRT",
            "XAUUSD",
        )
    ]
)



def compute_leadlag_features(
    bars_by_asset: Mapping[str, AssetBars],
    query_epochs: np.ndarray,
    *,
    extra_closes: Mapping[str, np.ndarray] | None = None,
) -> tuple[list[str], np.ndarray]:
    """Strictly causal cross-asset lead-lag / term-structure feature matrix.

    Return series are computed on each asset's own closed-bar grid and only then
    joined onto ``query_epochs`` with a backward as-of join, so no future bar can
    leak into an earlier query row.
    """

    query = np.asarray(query_epochs, dtype=np.int64)
    n = int(query.size)
    names = list(CROSS_ASSET_FEATURE_NAMES)
    if n == 0:
        return names, np.zeros((0, len(names)), dtype=np.float64)

    ret_cache: dict[tuple[str, int], np.ndarray] = {}
    z_cache: dict[tuple[str, int], np.ndarray] = {}
    stale: dict[str, np.ndarray] = {}
    close_at: dict[str, np.ndarray] = {}

    for asset in LEADLAG_ASSETS:
        bars = bars_by_asset.get(asset)
        if bars is None or bars.n_bars == 0:
            close_at[asset] = np.zeros(n, dtype=np.float64)
            stale[asset] = np.full(n, LEADLAG_STALE_CAP_HOURS, dtype=np.float64)
            continue
        epochs = np.asarray(bars.bar_epoch, dtype=np.int64)
        close = np.asarray(bars.close, dtype=np.float64)
        close_at[asset], age = _asof_values(epochs, close, query)
        stale[asset] = np.minimum(
            np.where(np.isfinite(age), age, LEADLAG_STALE_CAP_HOURS * 3_600.0)
            / 3_600.0,
            LEADLAG_STALE_CAP_HOURS,
        )
        for _label, steps in LEADLAG_HORIZONS:
            series = _log_return_bps(close, steps)
            values, _age = _asof_values(epochs, series, query)
            ret_cache[(asset, steps)] = values
            vol = _causal_roll_std(series, 288)
            z_series = series / np.maximum(vol, 1e-6)
            z_values, _z_age = _asof_values(epochs, z_series, query)
            z_cache[(asset, steps)] = np.clip(z_values, -8.0, 8.0)

    for asset in LEADLAG_ASSETS:
        close_at.setdefault(asset, np.zeros(n, dtype=np.float64))
        stale.setdefault(asset, np.full(n, LEADLAG_STALE_CAP_HOURS, dtype=np.float64))
    overridden: set[str] = set()
    for asset, values in (extra_closes or {}).items():
        arr = _as_float(values)
        if arr.size == n:
            close_at[str(asset)] = arr
            overridden.add(str(asset))

    columns: dict[str, np.ndarray] = {}
    for asset in (
        "ABSHODEH_PAPER_TOMORROW",
        "HERAT_PAPER_TOMORROW",
        "USDT_IRT",
        "XAUUSD",
    ):
        short = LEADLAG_SHORT[asset]
        for label, steps in LEADLAG_HORIZONS:
            columns[f"ret_{short}_{label}"] = ret_cache.get(
                (asset, steps), np.zeros(n, dtype=np.float64)
            )
    for label, steps in LEADLAG_HORIZONS:
        columns[f"catchup_xau_minus_absh_{label}"] = (
            columns[f"ret_xau_{label}"] - columns[f"ret_absh_{label}"]
        )
        columns[f"catchup_herat_minus_absh_{label}"] = (
            columns[f"ret_herat_{label}"] - columns[f"ret_absh_{label}"]
        )
    for label, steps in LEADLAG_SHORT_HORIZONS:
        columns[f"catchup_usdt_minus_herat_{label}"] = (
            columns[f"ret_usdt_{label}"] - columns[f"ret_herat_{label}"]
        )
        columns[f"catchup_usdt_minus_absh_{label}"] = (
            columns[f"ret_usdt_{label}"] - columns[f"ret_absh_{label}"]
        )
    for short, asset in (
        ("herat", "HERAT_PAPER_TOMORROW"),
        ("usdt", "USDT_IRT"),
        ("xau", "XAUUSD"),
    ):
        for label, steps in (("15m", 3), ("60m", 12), ("240m", 48)):
            columns[f"z_{short}_{label}"] = z_cache.get(
                (asset, steps), np.zeros(n, dtype=np.float64)
            )


    def _spread_bps_from(
        cmap: Mapping[str, np.ndarray], left: str, right: str
    ) -> tuple[np.ndarray, np.ndarray]:
        left_values = cmap.get(left, np.zeros(n, dtype=np.float64))
        right_values = cmap.get(right, np.zeros(n, dtype=np.float64))
        ok = (left_values > 0.0) & (right_values > 0.0)
        out = np.zeros(n, dtype=np.float64)
        out[ok] = BPS * np.log(left_values[ok] / right_values[ok])
        return out, ok

    def _spread_bps(left: str, right: str) -> np.ndarray:
        return _spread_bps_from(close_at, left, right)[0]

    spread_assets = (
        "ABSHODEH_PAPER_TOMORROW",
        "ABSHODEH_PAPER_TODAY",
        "ABSHODEH_PHYSICAL_TOMORROW",
        "ABSHODEH_SWIM_TOMORROW",
        "HERAT_PAPER_TOMORROW",
        "HERAT_CASH",
    )
    bar_backed: set[str] = set()
    for asset in spread_assets:
        bars = bars_by_asset.get(asset)
        if bars is None or getattr(bars, "n_bars", 0) <= 0:
            continue
        if asset in overridden:
            continue
        bar_backed.add(asset)
    close_at_lag: dict[int, dict[str, np.ndarray]] = {}
    for lag_sec in (1_800, 3_600):
        lagged: dict[str, np.ndarray] = {}
        lag_query = query - int(lag_sec)
        for asset in bar_backed:
            bars = bars_by_asset[asset]
            epochs = np.asarray(bars.bar_epoch, dtype=np.int64)
            close = np.asarray(bars.close, dtype=np.float64)
            values, _age = _asof_values(epochs, close, lag_query)
            lagged[asset] = values
        close_at_lag[lag_sec] = lagged

    columns["absh_paper_tom_vs_today_bps"] = _spread_bps(
        "ABSHODEH_PAPER_TOMORROW", "ABSHODEH_PAPER_TODAY"
    )
    columns["absh_physical_tom_vs_paper_tom_bps"] = _spread_bps(
        "ABSHODEH_PHYSICAL_TOMORROW", "ABSHODEH_PAPER_TOMORROW"
    )
    columns["absh_swim_tom_vs_paper_tom_bps"] = _spread_bps(
        "ABSHODEH_SWIM_TOMORROW", "ABSHODEH_PAPER_TOMORROW"
    )
    columns["herat_tom_vs_cash_bps"] = _spread_bps(
        "HERAT_PAPER_TOMORROW", "HERAT_CASH"
    )

    def _lagged_change(series: np.ndarray, steps: int) -> np.ndarray:
        """Causal ``steps``-bar change with a safe warm-up of zeros."""

        values = np.asarray(series, dtype=np.float64)
        out = np.zeros_like(values)
        lag = int(min(max(int(steps), 1), values.size))
        if lag <= 0 or values.size <= lag:
            return out
        out[lag:] = values[lag:] - values[:-lag]
        return out

    def _spread_change(
        left: str,
        right: str,
        *,
        lag_sec: int,
        fallback_steps: int,
    ) -> np.ndarray:
        """Exact timestamp-lagged spread change (index fallback when needed)."""

        column = f"{_SPREAD_COLUMN_NAMES[(left, right)]}_bps"
        if left in bar_backed and right in bar_backed:
            now_val, now_ok = _spread_bps_from(close_at, left, right)
            past_val, past_ok = _spread_bps_from(close_at_lag[lag_sec], left, right)
            return np.where(now_ok & past_ok, now_val - past_val, 0.0)
        return _lagged_change(columns[column], fallback_steps)

    for name, left, right in _SPREAD_PAIRS:
        columns[f"{name}_chg_30m_bps"] = _spread_change(
            left, right, lag_sec=1_800, fallback_steps=6
        )
    for name, left, right in _SPREAD_PAIRS:
        columns[f"{name}_chg_60m_bps"] = _spread_change(
            left, right, lag_sec=3_600, fallback_steps=12
        )
    for asset in (
        "ABSHODEH_PAPER_TOMORROW",
        "HERAT_PAPER_TOMORROW",
        "USDT_IRT",
        "XAUUSD",
    ):
        columns[f"stale_hours_{LEADLAG_SHORT[asset]}"] = stale[asset]

    matrix = np.column_stack([columns[name] for name in names]) if n else np.zeros(
        (0, len(names)), dtype=np.float64
    )
    return names, np.nan_to_num(matrix, nan=0.0, posinf=0.0, neginf=0.0)


def load_leadlag_bars(
    ohlcv_db_path: Path | str, tick_epoch: int, *, tail_days: int | None = 12
) -> dict[str, AssetBars]:
    """Closed 5m bars for every cross-asset series (strictly causal)."""

    out: dict[str, AssetBars] = {}
    for asset in LEADLAG_ASSETS:
        try:
            out[asset] = _load_closed_bars(
                ohlcv_db_path, asset, "5m", int(tick_epoch), tail_days=tail_days
            )
        except Exception:  # noqa: BLE001 - a missing series is simply empty
            continue
    return out


def _ridge_fit(
    X: np.ndarray,
    y: np.ndarray,
    *,
    alpha: float = 200.0,
    zero_intercept: bool = False,
) -> dict[str, np.ndarray]:
    """Closed-form ridge on standardised columns (strictly fit-row only)."""

    matrix = np.asarray(X, dtype=np.float64)
    if matrix.size == 0 or matrix.shape[0] < 10:
        return {
            "mean": np.zeros(matrix.shape[1]),
            "std": np.ones(matrix.shape[1]),
            "weights": np.zeros(matrix.shape[1] + 1),
        }
    target = np.asarray(y, dtype=np.float64)
    mean = np.mean(matrix, axis=0)
    std = np.maximum(np.std(matrix, axis=0), 1e-6)
    scaled = (matrix - mean) / std
    if zero_intercept:
        gram_s = scaled.T @ scaled
        penalty_s = np.eye(scaled.shape[1], dtype=np.float64) * float(alpha)
        try:
            slopes = np.linalg.solve(gram_s + penalty_s, scaled.T @ target)
        except np.linalg.LinAlgError:
            slopes = np.zeros(scaled.shape[1], dtype=np.float64)
        weights = np.concatenate([np.zeros(1, dtype=np.float64), slopes])
        return {"mean": mean, "std": std, "weights": weights}
    design = np.column_stack(
        [np.ones(matrix.shape[0], dtype=np.float64), scaled]
    )
    gram = design.T @ design
    penalty = np.eye(gram.shape[0], dtype=np.float64) * float(alpha)
    penalty[0, 0] = 0.0
    try:
        weights = np.linalg.solve(gram + penalty, design.T @ target)
    except np.linalg.LinAlgError:
        weights = np.zeros(gram.shape[0], dtype=np.float64)
    return {"mean": mean, "std": std, "weights": weights}


def _ridge_predict(model: Mapping[str, np.ndarray], X: np.ndarray) -> np.ndarray:
    matrix = np.asarray(X, dtype=np.float64)
    mean = np.asarray(model.get("mean"), dtype=np.float64)
    std = np.asarray(model.get("std"), dtype=np.float64)
    weights = np.asarray(model.get("weights"), dtype=np.float64)
    if weights.size == 0:
        return np.zeros(matrix.shape[0], dtype=np.float64)
    design = np.column_stack([np.ones(matrix.shape[0]), (matrix - mean) / std])
    return np.clip(design @ weights, -250.0, 250.0)



def train_cross_asset_leadlag_bundle(
    X: np.ndarray,
    targets: Mapping[str, np.ndarray],
    overnight: Mapping[str, np.ndarray],
    matured: Mapping[str, np.ndarray],
    fit_rows: Sequence[int] | np.ndarray,
    val_rows: Sequence[int] | np.ndarray,
    *,
    horizons: Sequence[str] = ("30m", "60m", "240m"),
    n_jobs: int = 4,
    bundle_path: Path | str | None = None,
    feature_names: Sequence[str] | None = None,
) -> dict[str, Any]:
    """Train the cross-asset lead-lag specialist strictly on ``fit_rows``."""

    started = time.perf_counter()
    matrix = np.asarray(X, dtype=np.float64)
    names = list(feature_names or CROSS_ASSET_FEATURE_NAMES)
    fit_idx = np.asarray(fit_rows, dtype=np.int64).reshape(-1)
    val_idx = np.asarray(val_rows, dtype=np.int64).reshape(-1)
    models: dict[str, Any] = {}
    linear: dict[str, Any] = {}
    blend: dict[str, dict[str, float]] = {}
    bands: dict[str, dict[str, float]] = {}
    validation: dict[str, dict[str, float]] = {}

    for order, horizon in enumerate(horizons):
        y = _as_float(targets.get(horizon))
        if y.size != matrix.shape[0]:
            continue
        night = np.asarray(
            overnight.get(horizon, np.zeros(y.size, dtype=bool)), dtype=bool
        )
        mature = np.asarray(
            matured.get(horizon, np.ones(y.size, dtype=bool)), dtype=bool
        )
        ok_fit = fit_idx[mature[fit_idx] & np.isfinite(y[fit_idx])]
        ok_val = val_idx[mature[val_idx] & np.isfinite(y[val_idx])]
        if ok_fit.size < 120 or ok_val.size < 30:
            continue
        in_fit = ok_fit[~night[ok_fit]]
        in_median = float(np.median(y[in_fit])) if in_fit.size > 0 else 0.0
        y_train = np.where(~night, y - in_median, y)
        model = fit_lightgbm_l1(
            matrix[ok_fit],
            y_train[ok_fit],
            X_val=matrix[ok_val],
            y_val=y[ok_val],
            num_leaves=7,
            max_depth=3,
            min_child_samples=140,
            colsample_bytree=0.55,
            reg_alpha=8.0,
            reg_lambda=60.0,
            n_estimators=200,
            learning_rate=0.03,
            n_jobs=int(n_jobs),
            seed=int(order),
        )
        gbm = np.asarray(model.predict(matrix), dtype=np.float64)
        ridge = _ridge_fit(
            matrix[ok_fit], y_train[ok_fit], alpha=1000.0, zero_intercept=True
        )
        lin = _ridge_predict(ridge, matrix)
        in_val = ok_val[~night[ok_val]]
        ov_val = ok_val[night[ok_val]]
        w_glob, alpha_glob, mae = _fit_blend_alpha(
            gbm, lin, y, ok_val, min_gain_bps=0.05, max_alpha=0.75
        )
        w_in, alpha_in, _ = (
            _fit_blend_alpha(gbm, lin, y, in_val, min_gain_bps=0.05, max_alpha=0.50)
            if in_val.size >= 10
            else (0.5, 0.0, float("inf"))
        )
        w_ov, alpha_ov, _ = (
            _fit_blend_alpha(gbm, lin, y, ov_val, min_gain_bps=0.05, max_alpha=0.75)
            if ov_val.size >= 10
            else (w_glob, alpha_glob, mae)
        )
        blended = np.where(
            night,
            alpha_ov * (w_ov * gbm + (1.0 - w_ov) * lin),
            alpha_in * (w_in * gbm + (1.0 - w_in) * lin),
        )
        mae = float(np.mean(np.abs(blended[ok_val] - y[ok_val])))
        residual = y[ok_val] - blended[ok_val]
        zero_mae = float(np.mean(np.abs(y[ok_val])))
        bands[horizon] = {
            "p10_bps": float(np.percentile(residual, 10)) if residual.size else 0.0,
            "p90_bps": float(np.percentile(residual, 90)) if residual.size else 0.0,
            "sigma_bps": float(np.std(residual)) if residual.size else 0.0,
        }
        validation[horizon] = {
            "val_n": int(ok_val.size),
            "val_mae_bps": round(mae, 4),
            "val_zero_mae_bps": round(zero_mae, 4),
            "val_skill_pct": (
                round(100.0 * (1.0 - mae / zero_mae), 3) if zero_mae > 0.0 else 0.0
            ),
            "linear_only_mae_bps": round(
                float(np.mean(np.abs(lin[ok_val] - y[ok_val]))), 4
            ),
        }
        models[horizon] = model
        linear[horizon] = ridge
        blend[horizon] = {
            "w_gbm": round(w_glob, 4),
            "alpha": round(alpha_glob, 4),
            "w_gbm_intraday": round(w_in, 4),
            "alpha_intraday": round(alpha_in, 4),
            "w_gbm_overnight": round(w_ov, 4),
            "alpha_overnight": round(alpha_ov, 4),
        }

    if not models:
        raise RuntimeError("cross-asset lead-lag specialist could not be trained")

    bundle: dict[str, Any] = {
        "schema_version": LEADLAG_BUNDLE_SCHEMA,
        "created_at_utc": utc_now_iso(),
        "horizons": [horizon for horizon in horizons if horizon in models],
        "feature_names": names,
        "n_features": len(names),
        "models": models,
        "linear": linear,
        "blend": blend,
        "bands": bands,
        "residual_convention": RESIDUAL_CONVENTION_ACTUAL_MINUS_PRED,
        "validation": validation,
        "assets": list(LEADLAG_ASSETS),
        "n_fit_rows": int(fit_idx.size),
        "n_val_rows": int(val_idx.size),
        "train_seconds": round(time.perf_counter() - started, 2),
    }
    bundle["bundle_path"] = _write_bundle(bundle_path, bundle)
    return bundle


def predict_cross_asset_leadlag_bundle(
    bundle: Mapping[str, Any],
    bars_by_asset: Mapping[str, AssetBars],
    tick_epoch: int,
) -> dict[str, dict[str, Any]]:
    """Predict every bundle horizon for one tick from closed cross-asset bars."""

    names, matrix = compute_leadlag_features(
        bars_by_asset, np.asarray([int(tick_epoch)], dtype=np.int64)
    )
    required = list(bundle.get("feature_names") or names)
    aligned = _align_columns(required, names, matrix)
    out: dict[str, dict[str, Any]] = {}
    for horizon in bundle.get("horizons") or []:
        model = (bundle.get("models") or {}).get(horizon)
        if model is None:
            continue
        gbm = float(np.asarray(model.predict(aligned))[0])
        lin = float(_ridge_predict((bundle.get("linear") or {}).get(horizon) or {}, aligned)[0])
        settings = (bundle.get("blend") or {}).get(horizon) or {}
        is_ov = _crosses_overnight(
            int(tick_epoch), int(tick_epoch) + HORIZON_SECONDS[horizon]
        )
        weight = _safe_float(
            settings.get("w_gbm_overnight" if is_ov else "w_gbm_intraday"),
            _safe_float(settings.get("w_gbm"), 0.5),
        )
        alpha = _safe_float(
            settings.get("alpha_overnight" if is_ov else "alpha_intraday"),
            _safe_float(settings.get("alpha"), 1.0),
        )
        pred_bps = float(alpha * (weight * gbm + (1.0 - weight) * lin))
        band = (bundle.get("bands") or {}).get(horizon) or {}
        p10_bps, p90_bps = _apply_residual_band(
            pred_bps,
            band,
            residual_convention=bundle.get("residual_convention"),
        )
        out[horizon] = {
            "pred_bps": pred_bps,
            "gbm_bps": gbm,
            "linear_bps": lin,
            "w_gbm": weight,
            "alpha": alpha,
            "p10_bps": p10_bps,
            "p90_bps": p90_bps,
            "features": {
                name: round(float(aligned[0, position]), 4)
                for position, name in enumerate(required)
                if name.startswith(("catchup_", "stale_hours_", "herat_tom_vs_"))
            },
        }
    return out



def run_cross_asset_leadlag_pod(
    tick_epoch: int,
    *,
    ohlcv_db_path: Path | str = DEFAULT_OHLCV_DB,
    bundle_path: Path | str | None = None,
) -> tuple[list[PodSignal], PodHealth]:
    """Cross-asset lead-lag pod (fail-open, < 50 ms live)."""

    started = time.perf_counter()
    tick = int(tick_epoch)
    target_bundle = bundle_path if bundle_path is not None else DEFAULT_LEADLAG_BUNDLE
    bundle = load_pod_bundle(target_bundle)
    if not bundle or not bundle.get("models"):
        return _flat_pod(
            tick,
            "cross_asset_leadlag_pod",
            POD_HORIZONS,
            status="DEGRADED",
            error_msg=f"cross-asset lead-lag bundle missing: {target_bundle}",
            latency_ms=_elapsed_ms(started),
        )
    try:
        bars = load_leadlag_bars(ohlcv_db_path, tick)
        predictions = predict_cross_asset_leadlag_bundle(bundle, bars, tick)
    except Exception as exc:  # noqa: BLE001 - fail open, never raise
        return _flat_pod(
            tick,
            "cross_asset_leadlag_pod",
            POD_HORIZONS,
            status="OFFLINE",
            error_msg=f"{type(exc).__name__}: {exc}",
            latency_ms=_elapsed_ms(started),
        )
    if not predictions:
        return _flat_pod(
            tick,
            "cross_asset_leadlag_pod",
            POD_HORIZONS,
            status="DEGRADED",
            error_msg="lead-lag bundle produced no horizon prediction",
            latency_ms=_elapsed_ms(started),
        )

    absh = bars.get("ABSHODEH_PAPER_TOMORROW")
    absh_close = (
        float(np.asarray(absh.close, dtype=np.float64)[-1])
        if absh is not None and absh.n_bars
        else 0.0
    )
    last_epoch = (
        int(np.asarray(absh.bar_epoch, dtype=np.int64)[-1])
        if absh is not None and absh.n_bars
        else 0
    )
    freshness = max(tick - last_epoch, 0) if last_epoch else 0
    latency = _elapsed_ms(started)
    signals: list[PodSignal] = []
    missing: list[str] = []
    for horizon in POD_HORIZONS:
        payload = predictions.get(horizon)
        if payload is None:
            missing.append(horizon)
            continue
        pred_bps = float(payload["pred_bps"])
        signals.append(
            PodSignal(
                tick_epoch=tick,
                pod_name="cross_asset_leadlag_pod",
                horizon=horizon,
                status=classify_freshness_status(
                    freshness,
                    tick_epoch=tick,
                    market="TEHRAN",
                    stale_after_sec=STALE_AFTER_SECONDS,
                ),
                direction=direction_from_bps(pred_bps),
                strength=_clip(abs(pred_bps) / 25.0, 0.0, 1.0),
                confidence=_clip(0.30 + abs(pred_bps) / 80.0, 0.0, 1.0),
                pred_bps=pred_bps,
                pred_toman=absh_close * math.expm1(pred_bps / BPS)
                if absh_close > 0.0
                else 0.0,
                p10_bps=float(payload["p10_bps"]),
                p50_bps=pred_bps,
                p90_bps=float(payload["p90_bps"]),
                regime="CROSS_ASSET",
                source_bar_epoch=last_epoch,
                freshness_sec=freshness,
                latency_ms=latency,
                evidence={
                    "gbm_bps": round(_safe_float(payload["gbm_bps"]), 3),
                    "linear_bps": round(_safe_float(payload["linear_bps"]), 3),
                    "w_gbm": round(_safe_float(payload["w_gbm"]), 4),
                    "alpha": round(_safe_float(payload["alpha"]), 4),
                    "cross_asset_features": payload["features"],
                    "abshodeh_close_toman": round(absh_close, 2),
                    "assets": list(bundle.get("assets") or LEADLAG_ASSETS),
                    "crosses_overnight": _crosses_overnight(
                        tick, tick + HORIZON_SECONDS[horizon]
                    ),
                    "bundle_path": str(target_bundle),
                },
            )
        )
    if not signals:
        return _flat_pod(
            tick,
            "cross_asset_leadlag_pod",
            POD_HORIZONS,
            status="DEGRADED",
            error_msg="no usable horizon in bundle",
            latency_ms=latency,
        )
    status = "OK"
    if missing:
        status = "DEGRADED"
    elif freshness > STALE_AFTER_SECONDS:
        status = classify_freshness_status(
            freshness,
            tick_epoch=tick,
            market="TEHRAN",
            stale_after_sec=STALE_AFTER_SECONDS,
        )
    return signals, PodHealth(
        pod_name="cross_asset_leadlag_pod",
        label_fa=pod_label_fa("cross_asset_leadlag_pod"),
        role_fa=pod_role_fa("cross_asset_leadlag_pod"),
        status=status,
        optional=True,
        last_tick_epoch=tick,
        last_ok_epoch=tick if status == "OK" else None,
        freshness_sec=freshness,
        latency_ms=latency,
        error_msg=f"missing horizons: {', '.join(missing)}" if missing else "",
    )



# ---------------------------------------------------------------------------
# Shared V2 dataset (snapshot-backed, strictly causal)
# ---------------------------------------------------------------------------


@dataclass
class PodDataset:
    """Frozen V2 training context shared by training and the 10-day replay."""

    epochs: np.ndarray
    absh_close: np.ndarray
    parity_toman: np.ndarray
    bubble_bps: np.ndarray
    offer_names: list[str]
    offer_X: np.ndarray
    regime_feats: dict[str, np.ndarray]
    regime_thresholds: dict[str, float]
    regime_probs: np.ndarray
    regime_codes: np.ndarray
    vol_scale: np.ndarray
    calendar: dict[str, np.ndarray]
    leadlag_names: list[str]
    leadlag_X: np.ndarray
    targets: dict[str, np.ndarray] = field(default_factory=dict)
    overnight: dict[str, np.ndarray] = field(default_factory=dict)
    matured: dict[str, np.ndarray] = field(default_factory=dict)
    target_indices: dict[str, np.ndarray] = field(default_factory=dict)
    target_epochs: dict[str, np.ndarray] = field(default_factory=dict)
    bubble_targets: dict[str, np.ndarray] = field(default_factory=dict)
    fit_rows: np.ndarray = field(default_factory=lambda: np.zeros(0, dtype=np.int64))
    val_rows: np.ndarray = field(default_factory=lambda: np.zeros(0, dtype=np.int64))
    eval_rows: np.ndarray = field(default_factory=lambda: np.zeros(0, dtype=np.int64))
    bars_by_asset: dict[str, AssetBars] = field(default_factory=dict)
    meta: dict[str, Any] = field(default_factory=dict)

    @property
    def n_rows(self) -> int:
        return int(self.epochs.size)



def build_pod_dataset_from_snapshot(
    snapshot_path: Path | str,
    *,
    ohlcv_db_path: Path | str | None = None,
    cutoff_epoch: int | None = None,
    embargo_seconds: int = 86_400,
    fit_fraction: float = 0.8,
    horizons: Sequence[str] = ("30m", "60m", "240m"),
) -> PodDataset:
    """Build the frozen V2 dataset from ``gpu_v3_snapshot.npz`` (+ OHLCV bars).

    The snapshot already carries strict ``fit_rows`` / ``val_rows`` /
    ``eval_rows``.  When ``cutoff_epoch`` is ``None`` a fresh chronological
    80/20 split with a one-day embargo is derived from the matured rows so
    ``--train-bundles`` can train on the latest data.
    """

    payload = np.load(Path(snapshot_path), allow_pickle=True)
    epochs = np.asarray(payload["bar_end_epoch"], dtype=np.int64)
    order = np.argsort(epochs, kind="stable")
    epochs = epochs[order]
    X = np.asarray(payload["X"], dtype=np.float32)[order]
    absh = np.asarray(payload["abshodeh_toman"], dtype=np.float64)[order]
    parity = np.asarray(payload["parity_toman"], dtype=np.float64)[order]
    bubble = np.asarray(payload["bubble_bps"], dtype=np.float64)[order]
    n = int(epochs.size)

    base_matrix = np.nan_to_num(
        np.asarray(X[:, :PURE_OFFER_COLUMN_COUNT], dtype=np.float64),
        nan=0.0,
        posinf=0.0,
        neginf=0.0,
    )
    _rel_names, relational = extract_offer_relational_features_from_tensor(
        np.asarray(payload["seq_cont"])[order],
        np.asarray(payload["seq_valid"])[order],
        np.asarray(payload["seq_side"])[order],
        np.asarray(payload["seq_quantity"])[order],
        np.asarray(payload["seq_conditional"])[order],
        np.asarray(payload["seq_coded_ending"])[order],
    )
    offer_X = np.hstack([base_matrix, np.asarray(relational, dtype=np.float64)])
    offer_names = list(PURE_OFFER_BASE_COLUMNS) + list(OFFER_RELATIONAL_FEATURE_NAMES)

    bars_by_asset: dict[str, AssetBars] = {}
    if ohlcv_db_path is not None:
        try:
            bars_by_asset = load_leadlag_bars(
                ohlcv_db_path, int(epochs[-1]) if n else 0, tail_days=None
            )
        except Exception:  # noqa: BLE001 - OHLCV context is optional
            bars_by_asset = {}

    herat_close: np.ndarray | None = None
    xau_close: np.ndarray | None = None
    for asset in ("HERAT_PAPER_TOMORROW", "XAUUSD"):
        bars = bars_by_asset.get(asset)
        if bars is None or bars.n_bars == 0:
            continue
        values, _age = _asof_values(
            np.asarray(bars.bar_epoch, dtype=np.int64),
            np.asarray(bars.close, dtype=np.float64),
            epochs,
        )
        if asset == "HERAT_PAPER_TOMORROW":
            herat_close = values
        else:
            xau_close = values

    if herat_close is not None and xau_close is not None:
        # Rebuild canonical ``HERAT_TOMORROW``-only parity & bubble so stale
        # legacy ``HERAT_TODAY`` snapshot columns cannot pollute retraining.
        from core.market_intelligence.bubble_lab_tape import OUNCE_TO_MESGHAL_705

        valid_par = (herat_close > 0.0) & (xau_close > 0.0) & (absh > 0.0)
        if np.any(valid_par):
            recomputed_parity = np.where(
                valid_par, (xau_close * herat_close) / OUNCE_TO_MESGHAL_705, parity
            )
            recomputed_bubble = np.where(
                valid_par,
                BPS
                * np.log(np.maximum(absh, 1e-9) / np.maximum(recomputed_parity, 1e-9)),
                bubble,
            )
            parity = recomputed_parity
            bubble = recomputed_bubble

    regime_feats = compute_regime_features(absh, bubble, herat_close, xau_close)
    raw_fit = np.asarray(payload["fit_rows"], dtype=np.int64).reshape(-1)
    raw_val = np.asarray(payload["val_rows"], dtype=np.int64).reshape(-1)
    raw_eval = np.asarray(payload["eval_rows"], dtype=np.int64).reshape(-1)

    # The pods predict the *Abshodeh price return in bps* (the same quantity the
    # replay and the live Layer-1 scenarios score), derived causally from the
    # frozen closed-price column.  Only labels are forward-looking; features are
    # strictly backward-looking.
    targets: dict[str, np.ndarray] = {}
    matured: dict[str, np.ndarray] = {}
    target_indices: dict[str, np.ndarray] = {}
    target_epochs: dict[str, np.ndarray] = {}
    bubble_targets: dict[str, np.ndarray] = {}
    overnight: dict[str, np.ndarray] = {}
    for horizon in horizons:
        sec = int(HORIZON_SECONDS[horizon])
        t_idx, t_ep, matched = match_exact_horizon_targets(
            epochs,
            sec,
            max_slip_seconds=HORIZON_MATCH_TOLERANCE_SECONDS,
        )
        snapshot_matured = (
            np.asarray(payload[f"matured_{horizon}"], dtype=bool)[order]
            if f"matured_{horizon}" in payload
            else np.ones(n, dtype=bool)
        )
        if n > 0:
            safe_idx = np.clip(t_idx, 0, n - 1)
            valid = matched & (absh > 0.0) & (absh[safe_idx] > 0.0)
            forward = np.where(
                valid,
                BPS
                * np.log(np.maximum(absh[safe_idx], 1e-9) / np.maximum(absh, 1e-9)),
                0.0,
            )
            b_delta = np.where(valid, bubble[safe_idx] - bubble, 0.0)
            night = np.asarray(
                [
                    crosses_tehran_overnight(
                        int(epochs[i]),
                        int(t_ep[i] if t_ep[i] > 0 else epochs[i] + sec),
                    )
                    for i in range(n)
                ],
                dtype=bool,
            )
        else:
            valid = np.zeros(0, dtype=bool)
            forward = np.zeros(0, dtype=np.float64)
            b_delta = np.zeros(0, dtype=np.float64)
            night = np.zeros(0, dtype=bool)
        targets[horizon] = np.asarray(forward, dtype=np.float64)
        matured[horizon] = np.asarray(valid & snapshot_matured, dtype=bool)
        overnight[horizon] = np.asarray(night, dtype=bool)
        target_indices[horizon] = np.where(valid, t_idx, -1).astype(np.int64)
        target_epochs[horizon] = np.where(valid, t_ep, -1).astype(np.int64)
        bubble_targets[horizon] = np.asarray(b_delta, dtype=np.float64)

    if cutoff_epoch is None:
        matured_all = np.zeros(n, dtype=bool)
        for horizon in matured:
            matured_all |= matured[horizon]
        usable = np.flatnonzero(matured_all)
        if usable.size >= 200:
            split = int(min(max(fit_fraction * usable.size, 100), usable.size - 40))
            val_start = int(epochs[usable[split]])
            split_epoch = val_start - int(embargo_seconds)
            fit_rows = usable[epochs[usable] <= split_epoch]
            val_rows = usable[split:]
            eval_rows = np.zeros(0, dtype=np.int64)
        else:
            fit_rows = raw_fit
            val_rows = raw_val
            eval_rows = raw_eval
    else:
        fit_rows = raw_fit
        val_rows = raw_val
        eval_rows = raw_eval


    thresholds = fit_regime_thresholds(regime_feats, fit_rows)
    classified = classify_regime_series(regime_feats, thresholds)
    calendar = build_calendar_context(epochs, classified["probs"])

    leadlag_names: list[str] = list(CROSS_ASSET_FEATURE_NAMES)
    leadlag_X = np.zeros((n, len(leadlag_names)), dtype=np.float64)
    if bars_by_asset:
        leadlag_names, leadlag_X = compute_leadlag_features(bars_by_asset, epochs)

    return PodDataset(
        epochs=epochs,
        absh_close=absh,
        parity_toman=parity,
        bubble_bps=bubble,
        offer_names=offer_names,
        offer_X=offer_X,
        regime_feats=regime_feats,
        regime_thresholds=thresholds,
        regime_probs=np.asarray(classified["probs"], dtype=np.float64),
        regime_codes=np.asarray(classified["regime_codes"], dtype=np.int64),
        vol_scale=np.asarray(classified["vol_scale"], dtype=np.float64),
        calendar=calendar,
        leadlag_names=list(leadlag_names),
        leadlag_X=np.asarray(leadlag_X, dtype=np.float64),
        targets=targets,
        overnight=overnight,
        matured=matured,
        target_indices=target_indices,
        target_epochs=target_epochs,
        bubble_targets=bubble_targets,
        fit_rows=np.asarray(fit_rows, dtype=np.int64),
        val_rows=np.asarray(val_rows, dtype=np.int64),
        eval_rows=np.asarray(eval_rows, dtype=np.int64),
        bars_by_asset=bars_by_asset,
        meta={
            "snapshot_path": str(snapshot_path),
            "cutoff_epoch": int(cutoff_epoch) if cutoff_epoch is not None else 0,
            "n_rows": n,
            "n_fit_rows": int(np.asarray(fit_rows).size),
            "n_val_rows": int(np.asarray(val_rows).size),
            "n_eval_rows": int(np.asarray(eval_rows).size),
            "first_epoch": int(epochs[0]) if n else 0,
            "last_epoch": int(epochs[-1]) if n else 0,
            "target_matching": "exact_elapsed_time",
            "target_max_slip_seconds": HORIZON_MATCH_TOLERANCE_SECONDS,
        },
    )


def regime_tables_for_dataset(dataset: PodDataset, horizon: str) -> dict[str, Any]:
    """EB tables per horizon for an already-built dataset (fit rows only)."""

    return fit_regime_time_eb_tables(
        dataset.calendar,
        dataset.targets.get(horizon, np.zeros(dataset.n_rows, dtype=np.float64)),
        dataset.fit_rows,
        crosses_overnight=dataset.overnight.get(horizon),
    )

