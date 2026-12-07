"""Pure-NumPy causal technical-analysis indicators with zero lookahead.

Every helper is trailing-only by construction: an output at bar ``t`` is a
function of bars ``0..t`` only (no ``pandas_ta`` dependency, no centred
windows, no future slicing).  That property is enforced by the
``test_strict_future_perturbation_zero_leakage`` test which perturbs every bar
after index 400 and demands bit-identical outputs up to that bar.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import numpy as np

from core.market_intelligence.ta_lab_data import AssetBars

EPS = 1e-12
TEHRAN_UTC_OFFSET_SECONDS = 3 * 3600 + 30 * 60
_SECONDS_PER_DAY = 86400.0

EMA_PERIODS: tuple[int, ...] = (9, 21, 50, 200)
RETURN_LAGS: tuple[int, ...] = (1, 2, 4, 8, 16, 32)

TA_FEATURE_NAMES: tuple[str, ...] = (
    "ret_1_bps",
    "ret_2_bps",
    "ret_4_bps",
    "ret_8_bps",
    "ret_16_bps",
    "ret_32_bps",
    "ema_9_dist_bps",
    "ema_21_dist_bps",
    "ema_50_dist_bps",
    "ema_200_dist_bps",
    "ema_9_slope_bps",
    "ema_21_slope_bps",
    "ema_50_slope_bps",
    "ema_200_slope_bps",
    "rsi_14_centered",
    "rsi_14",
    "macd_line_atr",
    "macd_signal_atr",
    "macd_hist_atr",
    "atr_14",
    "atr_pct_bps",
    "realized_vol_12_bps",
    "vol_ratio_12_48",
    "bb_pct_b",
    "bb_width_bps",
    "adx_14",
    "di_diff",
    "supertrend_dir",
    "supertrend_dist_atr",
    "donchian_pos_20",
    "body_pct_range",
    "upper_wick_pct",
    "lower_wick_pct",
    "bar_range_atr",
    "buy_sell_imbalance",
    "cvd_8_z",
    "cvd_24_z",
    "activity_log_z",
    "cdl_doji",
    "cdl_hammer",
    "cdl_shooting_star",
    "cdl_engulfing",
    "cdl_inside_bar",
    "cdl_marubozu",
    "tehran_hour_sin",
    "tehran_hour_cos",
    "tehran_is_market_open",
)

STRUCTURE_FEATURE_NAMES: tuple[str, ...] = (
    "bos_signal",
    "choch_signal",
    "rsi_bull_div",
    "rsi_bear_div",
    "dist_support_atr",
    "dist_resistance_atr",
    "support_strength",
    "resistance_strength",
    "sr_imbalance",
)

SWING_HIGH = "SWING_HIGH"
SWING_LOW = "SWING_LOW"


@dataclass(frozen=True)
class SRZone:
    """One clustered support or resistance level."""

    kind: str
    level: float
    touches: int
    strength: float
    last_touch_epoch: int
    distance_atr: float
def _causal_roll_sum(values: np.ndarray, window: int) -> np.ndarray:
    """Trailing sum over ``[max(0, t-window+1) .. t]`` (partial warmups kept)."""

    n = values.shape[0]
    if n == 0:
        return values.copy()
    index = np.arange(n)
    start = np.maximum(0, index - window + 1)
    counts_prev = np.where(start > 0, start - 1, -1)
    cumulative = np.cumsum(values)
    previous = np.where(counts_prev >= 0, cumulative[np.maximum(counts_prev, 0)], 0.0)
    return cumulative - previous


def _causal_roll_mean(values: np.ndarray, window: int) -> np.ndarray:
    n = values.shape[0]
    if n == 0:
        return values.copy()
    index = np.arange(n)
    start = np.maximum(0, index - window + 1)
    counts = (index - start + 1).astype(np.float64)
    return _causal_roll_sum(values, window) / counts


def _causal_roll_std(values: np.ndarray, window: int) -> np.ndarray:
    """Trailing population standard deviation (ddof=0), warmup-safe."""

    mean = _causal_roll_mean(values, window)
    mean_sq = _causal_roll_mean(values * values, window)
    variance = np.maximum(mean_sq - mean * mean, 0.0)
    return np.sqrt(variance)


def _causal_roll_min(values: np.ndarray, window: int) -> np.ndarray:
    n = values.shape[0]
    if n == 0:
        return values.copy()
    pad = np.full(window - 1, np.inf, dtype=np.float64)
    padded = np.concatenate([pad, values])
    windows = np.lib.stride_tricks.sliding_window_view(padded, window)
    return windows.min(axis=1)


def _causal_roll_max(values: np.ndarray, window: int) -> np.ndarray:
    n = values.shape[0]
    if n == 0:
        return values.copy()
    pad = np.full(window - 1, -np.inf, dtype=np.float64)
    padded = np.concatenate([pad, values])
    windows = np.lib.stride_tricks.sliding_window_view(padded, window)
    return windows.max(axis=1)


def _ema(values: np.ndarray, period: int) -> np.ndarray:
    """Causal EMA seeded with ``values[0]`` (bar 0 initialised exactly)."""

    n = values.shape[0]
    out = np.empty(n, dtype=np.float64)
    if n == 0:
        return out
    alpha = 2.0 / (period + 1.0)
    accumulator = float(values[0])
    out[0] = accumulator
    for i in range(1, n):
        accumulator = alpha * float(values[i]) + (1.0 - alpha) * accumulator
        out[i] = accumulator
    return out


def _wilder_rma(values: np.ndarray, period: int) -> np.ndarray:
    """Wilder RMA: expanding mean over the first ``period`` bars then RMA."""

    n = values.shape[0]
    out = np.empty(n, dtype=np.float64)
    if n == 0:
        return out
    accumulator = float(values[0])
    out[0] = accumulator
    alpha = 1.0 / float(period)
    for i in range(1, n):
        value = float(values[i])
        if i < period:
            accumulator = accumulator + (value - accumulator) / float(i + 1)
        else:
            accumulator = accumulator + alpha * (value - accumulator)
        out[i] = accumulator
    return out
def _true_range(high: np.ndarray, low: np.ndarray, close: np.ndarray) -> np.ndarray:
    n = close.shape[0]
    tr = np.empty(n, dtype=np.float64)
    if n == 0:
        return tr
    tr[0] = high[0] - low[0]
    if n > 1:
        prev_close = close[:-1]
        tr[1:] = np.maximum.reduce(
            [
                high[1:] - low[1:],
                np.abs(high[1:] - prev_close),
                np.abs(low[1:] - prev_close),
            ]
        )
    return np.maximum(tr, 0.0)


def compute_atr14(bars: AssetBars) -> np.ndarray:
    return _wilder_rma(_true_range(bars.high, bars.low, bars.close), 14)


def compute_rsi14(bars: AssetBars) -> np.ndarray:
    close = bars.close
    n = close.shape[0]
    if n == 0:
        return close.copy()
    delta = np.zeros(n, dtype=np.float64)
    delta[1:] = np.diff(close)
    gain = np.maximum(delta, 0.0)
    loss = np.maximum(-delta, 0.0)
    avg_gain = _wilder_rma(gain, 14)
    avg_loss = _wilder_rma(loss, 14)
    denominator = avg_gain + avg_loss
    rsi = np.where(
        denominator > EPS, 100.0 * avg_gain / np.maximum(denominator, EPS), 50.0
    )
    return np.clip(rsi, 0.0, 100.0)


def _adx_components(bars: AssetBars) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    high, low, close = bars.high, bars.low, bars.close
    n = close.shape[0]
    plus_dm = np.zeros(n, dtype=np.float64)
    minus_dm = np.zeros(n, dtype=np.float64)
    if n > 1:
        up_move = high[1:] - high[:-1]
        down_move = low[:-1] - low[1:]
        plus_dm[1:] = np.where((up_move > down_move) & (up_move > 0.0), up_move, 0.0)
        minus_dm[1:] = np.where(
            (down_move > up_move) & (down_move > 0.0), down_move, 0.0
        )
    tr = _true_range(high, low, close)
    smoothed_tr = _wilder_rma(tr, 14)
    smoothed_plus = _wilder_rma(plus_dm, 14)
    smoothed_minus = _wilder_rma(minus_dm, 14)
    denominator = np.maximum(smoothed_tr, EPS)
    plus_di = 100.0 * smoothed_plus / denominator
    minus_di = 100.0 * smoothed_minus / denominator
    di_sum = np.maximum(plus_di + minus_di, EPS)
    dx = 100.0 * np.abs(plus_di - minus_di) / di_sum
    adx = _wilder_rma(dx, 14)
    return adx, plus_di, minus_di


def _supertrend(
    bars: AssetBars,
    atr_norm: np.ndarray,
    *,
    period: int = 10,
    multiplier: float = 3.0,
) -> tuple[np.ndarray, np.ndarray]:
    """Stateful bar-by-bar Supertrend; returns ``(direction, distance_atr)``."""

    high, low, close = bars.high, bars.low, bars.close
    n = close.shape[0]
    direction = np.zeros(n, dtype=np.float64)
    distance = np.zeros(n, dtype=np.float64)
    if n == 0:
        return direction, distance
    atr = _wilder_rma(_true_range(high, low, close), period)
    basic_upper = (high + low) / 2.0 + multiplier * atr
    basic_lower = (high + low) / 2.0 - multiplier * atr
    final_upper = basic_upper.copy()
    final_lower = basic_lower.copy()
    current_dir = 1.0
    for i in range(n):
        if i > 0:
            if basic_upper[i] < final_upper[i - 1] or close[i - 1] > final_upper[i - 1]:
                final_upper[i] = basic_upper[i]
            else:
                final_upper[i] = final_upper[i - 1]
            if basic_lower[i] > final_lower[i - 1] or close[i - 1] < final_lower[i - 1]:
                final_lower[i] = basic_lower[i]
            else:
                final_lower[i] = final_lower[i - 1]
            if close[i] > final_upper[i - 1]:
                current_dir = 1.0
            elif close[i] < final_lower[i - 1]:
                current_dir = -1.0
            elif direction[i - 1] != 0.0:
                current_dir = direction[i - 1]
        direction[i] = current_dir
        line = final_lower[i] if current_dir > 0.0 else final_upper[i]
        distance[i] = (close[i] - line) / max(float(atr_norm[i]), EPS)
    return direction, distance
def _candle_geometry(
    open_: np.ndarray, high: np.ndarray, low: np.ndarray, close: np.ndarray, atr: np.ndarray
) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
    bar_range = np.maximum(high - low, 0.0)
    safe_range = bar_range + EPS
    body = np.abs(close - open_)
    body_pct = body / safe_range
    upper_wick = (high - np.maximum(open_, close)) / safe_range
    lower_wick = (np.minimum(open_, close) - low) / safe_range
    bar_range_atr = bar_range / np.maximum(atr, EPS)
    return body_pct, upper_wick, lower_wick, bar_range_atr


def _candle_patterns(
    open_: np.ndarray, high: np.ndarray, low: np.ndarray, close: np.ndarray
) -> tuple[np.ndarray, ...]:
    n = close.shape[0]
    bar_range = np.maximum(high - low, EPS)
    body = np.abs(close - open_)
    upper_wick = high - np.maximum(open_, close)
    lower_wick = np.minimum(open_, close) - low

    doji = (body <= 0.1 * bar_range).astype(np.float64)
    hammer = np.where((lower_wick >= 2.0 * body) & (upper_wick <= 0.4 * body), 1.0, 0.0)
    shooting_star = np.where(
        (upper_wick >= 2.0 * body) & (lower_wick <= 0.4 * body), -1.0, 0.0
    )
    marubozu = np.where(
        body >= 0.8 * bar_range, np.sign(close - open_), 0.0
    ).astype(np.float64)

    engulfing = np.zeros(n, dtype=np.float64)
    inside_bar = np.zeros(n, dtype=np.float64)
    if n > 1:
        prev_open = open_[:-1]
        prev_close = close[:-1]
        bullish = (
            (close[1:] > open_[1:])
            & (prev_close < prev_open)
            & (open_[1:] <= prev_close)
            & (close[1:] >= prev_open)
        )
        bearish = (
            (close[1:] < open_[1:])
            & (prev_close > prev_open)
            & (open_[1:] >= prev_close)
            & (close[1:] <= prev_open)
        )
        engulfing[1:] = np.where(bullish, 1.0, 0.0) + np.where(bearish, -1.0, 0.0)
        inside = (high[1:] <= high[:-1]) & (low[1:] >= low[:-1])
        inside_bar[1:] = inside.astype(np.float64)
    return doji, hammer, shooting_star, engulfing, inside_bar, marubozu


def _tehran_cyclical(bar_epoch: np.ndarray) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    local = (bar_epoch.astype(np.float64) + TEHRAN_UTC_OFFSET_SECONDS) % _SECONDS_PER_DAY
    hour_frac = local / 3600.0
    day_index = np.floor(
        (bar_epoch.astype(np.float64) + TEHRAN_UTC_OFFSET_SECONDS) / _SECONDS_PER_DAY
    ).astype(np.int64)
    # 1970-01-01 was a Thursday: 0=Sunday .. 4=Thursday, 5=Friday, 6=Saturday.
    # Tehran market is open Saturday through Thursday and closed on Friday (5).
    weekday = (day_index + 4) % 7
    angle = 2.0 * np.pi * hour_frac / 24.0
    is_open = ((hour_frac >= 9.0) & (hour_frac < 22.0) & (weekday != 5)).astype(np.float64)
    return np.sin(angle), np.cos(angle), is_open
def compute_ta_features(bars: AssetBars) -> tuple[list[str], np.ndarray]:
    """Return ``(feature_names, matrix)`` where ``matrix[t]`` uses bars ``0..t``."""

    names = list(TA_FEATURE_NAMES)
    n = bars.n_bars
    if n == 0:
        return names, np.zeros((0, len(names)), dtype=np.float64)

    close = bars.close
    open_ = bars.open
    high = bars.high
    low = bars.low
    log_close = np.log(np.maximum(close, EPS))
    columns: dict[str, np.ndarray] = {}

    for lag in RETURN_LAGS:
        out = np.zeros(n, dtype=np.float64)
        if n > lag:
            out[lag:] = 10000.0 * (log_close[lag:] - log_close[:-lag])
        columns[f"ret_{lag}_bps"] = out

    for period in EMA_PERIODS:
        ema = _ema(close, period)
        columns[f"ema_{period}_dist_bps"] = 10000.0 * (close / np.maximum(ema, EPS) - 1.0)
        slope = np.zeros(n, dtype=np.float64)
        if n > 3:
            slope[3:] = 10000.0 * (ema[3:] / np.maximum(ema[:-3], EPS) - 1.0)
        columns[f"ema_{period}_slope_bps"] = slope

    rsi14 = compute_rsi14(bars)
    columns["rsi_14_centered"] = (rsi14 - 50.0) / 50.0
    columns["rsi_14"] = rsi14

    atr14 = compute_atr14(bars)
    atr_safe = np.maximum(atr14, EPS)
    ema12 = _ema(close, 12)
    ema26 = _ema(close, 26)
    macd_line = ema12 - ema26
    macd_signal = _ema(macd_line, 9)
    macd_hist = macd_line - macd_signal
    columns["macd_line_atr"] = macd_line / atr_safe
    columns["macd_signal_atr"] = macd_signal / atr_safe
    columns["macd_hist_atr"] = macd_hist / atr_safe

    columns["atr_14"] = atr14
    columns["atr_pct_bps"] = 10000.0 * atr14 / np.maximum(close, EPS)
    ret1_filled = columns["ret_1_bps"]
    vol12 = _causal_roll_std(ret1_filled, 12)
    vol48 = _causal_roll_std(ret1_filled, 48)
    columns["realized_vol_12_bps"] = vol12
    columns["vol_ratio_12_48"] = vol12 / (vol48 + EPS)

    sma20 = _causal_roll_mean(close, 20)
    std20 = _causal_roll_std(close, 20)
    upper = sma20 + 2.0 * std20
    lower = sma20 - 2.0 * std20
    columns["bb_pct_b"] = (close - lower) / (upper - lower + EPS)
    columns["bb_width_bps"] = 10000.0 * (upper - lower) / np.maximum(sma20, EPS)

    adx, plus_di, minus_di = _adx_components(bars)
    columns["adx_14"] = adx
    columns["di_diff"] = (plus_di - minus_di) / 100.0

    st_dir, st_dist = _supertrend(bars, atr14)
    columns["supertrend_dir"] = st_dir
    columns["supertrend_dist_atr"] = st_dist

    roll_max_high = _causal_roll_max(high, 20)
    roll_min_low = _causal_roll_min(low, 20)
    columns["donchian_pos_20"] = (close - roll_min_low) / (
        roll_max_high - roll_min_low + EPS
    )

    body_pct, upper_wick, lower_wick, range_atr = _candle_geometry(
        open_, high, low, close, atr14
    )
    columns["body_pct_range"] = body_pct
    columns["upper_wick_pct"] = upper_wick
    columns["lower_wick_pct"] = lower_wick
    columns["bar_range_atr"] = range_atr

    delta = bars.buy_count - bars.sell_count
    flow_total = bars.buy_count + bars.sell_count + 1.0
    columns["buy_sell_imbalance"] = delta / flow_total
    for window in (8, 24):
        cumulative = _causal_roll_sum(delta, window)
        mean = _causal_roll_mean(cumulative, 48)
        std = _causal_roll_std(cumulative, 48)
        columns[f"cvd_{window}_z"] = (cumulative - mean) / (std + EPS)
    activity = np.log1p(bars.tick_count)
    activity_mean = _causal_roll_mean(activity, 48)
    activity_std = _causal_roll_std(activity, 48)
    columns["activity_log_z"] = (activity - activity_mean) / (activity_std + EPS)

    doji, hammer, shooting_star, engulfing, inside_bar, marubozu = _candle_patterns(
        open_, high, low, close
    )
    columns["cdl_doji"] = doji
    columns["cdl_hammer"] = hammer
    columns["cdl_shooting_star"] = shooting_star
    columns["cdl_engulfing"] = engulfing
    columns["cdl_inside_bar"] = inside_bar
    columns["cdl_marubozu"] = marubozu

    hour_sin, hour_cos, is_open = _tehran_cyclical(bars.bar_epoch)
    columns["tehran_hour_sin"] = hour_sin
    columns["tehran_hour_cos"] = hour_cos
    columns["tehran_is_market_open"] = is_open

    matrix = np.column_stack(
        [np.asarray(columns[name], dtype=np.float64) for name in names]
    )
    return names, np.nan_to_num(matrix, nan=0.0, posinf=0.0, neginf=0.0)
def find_swing_pivots(
    bars: AssetBars, pivot_k: int = 3
) -> list[tuple[int, int, str, float]]:
    """Return confirmed pivots as ``(confirm_idx, bar_idx, kind, price)``.

    A swing high at ``p`` is only *known* at ``confirm_idx = p + pivot_k``.
    """

    n = bars.n_bars
    pivots: list[tuple[int, int, str, float]] = []
    if pivot_k <= 0 or n <= 2 * pivot_k:
        return pivots
    high = bars.high
    low = bars.low
    for p in range(pivot_k, n - pivot_k):
        window_high = high[p - pivot_k : p + pivot_k + 1]
        window_low = low[p - pivot_k : p + pivot_k + 1]
        if high[p] >= window_high.max():
            pivots.append((p + pivot_k, p, SWING_HIGH, float(high[p])))
        if low[p] <= window_low.min():
            pivots.append((p + pivot_k, p, SWING_LOW, float(low[p])))
    pivots.sort(key=lambda item: item[0])
    return pivots


def _cluster_levels(
    points: list[tuple[float, float, int]], tolerance: float
) -> list[dict[str, Any]]:
    """Greedily merge price-ranked ``(price, weight, bar_idx)`` points."""

    clusters: list[dict[str, Any]] = []
    for price, weight, bar_idx in points:
        if clusters and (price - clusters[-1]["anchor"]) <= tolerance:
            cluster = clusters[-1]
            cluster["weighted_sum"] += price * weight
            cluster["weight"] += weight
            cluster["touches"] += 1
            cluster["last_bar"] = max(cluster["last_bar"], bar_idx)
        else:
            clusters.append(
                {
                    "anchor": price,
                    "weighted_sum": price * weight,
                    "weight": weight,
                    "touches": 1,
                    "last_bar": bar_idx,
                }
            )
    return clusters


def compute_sr_zones(
    bars: AssetBars,
    t: int,
    *,
    pivot_k: int = 3,
    sr_lookback: int = 120,
    sr_cluster_atr: float = 0.75,
    atr_t: float | None = None,
    swings: list[tuple[int, int, str, float]] | None = None,
) -> tuple[list[SRZone], list[SRZone]]:
    """Clustered support/resistance zones known at bar ``t`` (causal)."""

    n = bars.n_bars
    if n == 0 or t < 0:
        return [], []
    t = min(int(t), n - 1)
    if swings is None:
        swings = find_swing_pivots(bars, pivot_k)
    if atr_t is None:
        atr_t = float(compute_atr14(bars)[t])
    atr_value = max(float(atr_t), EPS)
    close_t = float(bars.close[t])
    tolerance = max(float(sr_cluster_atr) * atr_value, EPS)
    decay = 0.5 * max(int(sr_lookback), 1)

    points: list[tuple[float, float, int]] = []
    for confirm_idx, bar_idx, _kind, price in swings:
        if confirm_idx > t:
            break
        if bar_idx < t - sr_lookback:
            continue
        weight = float(np.exp(-(t - bar_idx) / decay))
        points.append((price, weight, bar_idx))
    if not points:
        return [], []

    points.sort(key=lambda item: item[0])
    supports: list[SRZone] = []
    resistances: list[SRZone] = []
    for cluster in _cluster_levels(points, tolerance):
        weight = max(float(cluster["weight"]), EPS)
        level = float(cluster["weighted_sum"]) / weight
        strength = float(cluster["weight"])
        last_bar = int(cluster["last_bar"])
        last_epoch = int(bars.bar_epoch[min(last_bar, n - 1)])
        if level <= close_t:
            distance_atr = (close_t - level) / atr_value
            supports.append(
                SRZone(
                    kind="SUPPORT",
                    level=level,
                    touches=int(cluster["touches"]),
                    strength=strength,
                    last_touch_epoch=last_epoch,
                    distance_atr=float(max(distance_atr, 0.0)),
                )
            )
        if level >= close_t:
            distance_atr = (level - close_t) / atr_value
            resistances.append(
                SRZone(
                    kind="RESISTANCE",
                    level=level,
                    touches=int(cluster["touches"]),
                    strength=strength,
                    last_touch_epoch=last_epoch,
                    distance_atr=float(max(distance_atr, 0.0)),
                )
            )
    supports.sort(key=lambda zone: (-zone.strength, zone.distance_atr))
    resistances.sort(key=lambda zone: (-zone.strength, zone.distance_atr))
    return supports, resistances
def compute_causal_structure(
    bars: AssetBars,
    *,
    atr14: np.ndarray | None = None,
    rsi14: np.ndarray | None = None,
    pivot_k: int = 3,
    sr_lookback: int = 120,
    sr_cluster_atr: float = 0.75,
) -> tuple[list[str], np.ndarray, dict[str, Any]]:
    """BOS/CHoCH, causal RSI divergence, and clustered S/R structure features."""

    import bisect

    names = list(STRUCTURE_FEATURE_NAMES)
    n = bars.n_bars
    if n == 0:
        return names, np.zeros((0, len(names)), dtype=np.float64), {
            "support_zones": [],
            "resistance_zones": [],
            "last_bos": 0.0,
            "last_choch": 0.0,
            "trend_state": 0,
            "latest_swing_high": None,
            "latest_swing_low": None,
        }
    if atr14 is None:
        atr14 = compute_atr14(bars)
    if rsi14 is None:
        rsi14 = compute_rsi14(bars)

    swings = find_swing_pivots(bars, pivot_k)
    swing_bar_idx = [item[1] for item in swings]
    by_confirm: dict[int, list[tuple[int, str, float]]] = {}
    for confirm_idx, bar_idx, kind, price in swings:
        by_confirm.setdefault(confirm_idx, []).append((bar_idx, kind, price))

    close = bars.close
    high = bars.high
    low = bars.low
    matrix = np.zeros((n, len(names)), dtype=np.float64)

    last_sh: tuple[int, float] | None = None
    prev_sh: tuple[int, float] | None = None
    last_sl: tuple[int, float] | None = None
    prev_sl: tuple[int, float] | None = None
    trend_state = 0
    last_bos = 0.0
    last_choch = 0.0
    bull_ttl = 0
    bear_ttl = 0
    supports_at_last: list[SRZone] = []
    resistances_at_last: list[SRZone] = []

    for t in range(n):
        for bar_idx, kind, _price in by_confirm.get(t, []):
            if kind == SWING_HIGH:
                prev_sh = last_sh
                last_sh = (bar_idx, float(high[bar_idx]))
                if prev_sh is not None:
                    p1 = prev_sh[0]
                    p2 = last_sh[0]
                    if high[p2] > high[p1] and rsi14[p2] < rsi14[p1] - 2.0:
                        bear_ttl = 3
            else:
                prev_sl = last_sl
                last_sl = (bar_idx, float(low[bar_idx]))
                if prev_sl is not None:
                    p1 = prev_sl[0]
                    p2 = last_sl[0]
                    if low[p2] < low[p1] and rsi14[p2] > rsi14[p1] + 2.0:
                        bull_ttl = 3

        bos = 0.0
        choch = 0.0
        current_close = float(close[t])
        if t > 0:
            prev_close = float(close[t - 1])
            if (
                last_sh is not None
                and current_close > last_sh[1]
                and prev_close <= last_sh[1]
            ):
                if trend_state > 0:
                    bos = 1.0
                else:
                    choch = 1.0
                    trend_state = 1
            elif (
                last_sl is not None
                and current_close < last_sl[1]
                and prev_close >= last_sl[1]
            ):
                if trend_state < 0:
                    bos = -1.0
                else:
                    choch = -1.0
                    trend_state = -1
        if bos != 0.0:
            last_bos = bos
        if choch != 0.0:
            last_choch = choch

        rsi_bull_div = 1.0 if bull_ttl > 0 else 0.0
        rsi_bear_div = -1.0 if bear_ttl > 0 else 0.0
        bull_ttl = max(0, bull_ttl - 1)
        bear_ttl = max(0, bear_ttl - 1)

        lo = bisect.bisect_left(swing_bar_idx, t - sr_lookback)
        hi = bisect.bisect_right(swing_bar_idx, t - pivot_k)
        supports, resistances = compute_sr_zones(
            bars,
            t,
            pivot_k=pivot_k,
            sr_lookback=sr_lookback,
            sr_cluster_atr=sr_cluster_atr,
            atr_t=float(atr14[t]),
            swings=swings[lo:hi],
        )
        supports_at_last = supports
        resistances_at_last = resistances
        support = (
            min(supports, key=lambda zone: (zone.distance_atr, -zone.strength))
            if supports
            else None
        )
        resistance = (
            min(resistances, key=lambda zone: (zone.distance_atr, -zone.strength))
            if resistances
            else None
        )

        row = matrix[t]
        row[0] = bos
        row[1] = choch
        row[2] = rsi_bull_div
        row[3] = rsi_bear_div
        row[4] = support.distance_atr if support is not None else 0.0
        row[5] = resistance.distance_atr if resistance is not None else 0.0
        row[6] = support.strength if support is not None else 0.0
        row[7] = resistance.strength if resistance is not None else 0.0
        row[8] = row[6] - row[7]

    meta: dict[str, Any] = {
        "support_zones": supports_at_last[:3],
        "resistance_zones": resistances_at_last[:3],
        "last_bos": float(last_bos),
        "last_choch": float(last_choch),
        "trend_state": int(trend_state),
        "latest_swing_high": float(last_sh[1]) if last_sh is not None else None,
        "latest_swing_low": float(last_sl[1]) if last_sl is not None else None,
    }
    return names, matrix, meta






