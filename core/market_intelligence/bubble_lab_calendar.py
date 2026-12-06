"""Offline bubble-lab trading clock, causal labels, and purged walk-forward folds.

This module is a *pure research helper* for the isolated bubble pattern lab.  It
never touches the live pipeline: it only defines

* the Tehran ``[09:00, 22:00)`` trading clock and the 9-horizon trading-minute
  ladder (``15m .. 300m``),
* the 6-state bubble transition vocabulary (identical semantics to
  ``private_gold_bubble_transitions.transition_classes`` but with a
  horizon-scaled ``STABLE`` deadband),
* causal horizon labels computed on the trading clock, and
* purged / embargoed expanding walk-forward folds plus a greedy non-overlapping
  evaluation filter.

Everything is array based (``numpy``) and side-effect free.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import math
from zoneinfo import ZoneInfo

import numpy as np

TEHRAN_TZ = ZoneInfo("Asia/Tehran")

SESSION_OPEN_HOUR = 9
SESSION_CLOSE_HOUR = 22
SESSION_OPEN_MINUTE = SESSION_OPEN_HOUR * 60
SESSION_CLOSE_MINUTE = SESSION_CLOSE_HOUR * 60
TRADING_MINUTES_PER_DAY = SESSION_CLOSE_MINUTE - SESSION_OPEN_MINUTE

BAR_SECONDS = 300
BARS_PER_TRADING_DAY = TRADING_MINUTES_PER_DAY // 5
BPS = 10_000.0
PARITY_BAND_BPS = 10.0
DEFAULT_EMBARGO_SECONDS = 86_400

# ``(name, trading_minutes, tier, directional_threshold_bps)``
LAB_HORIZONS: tuple[tuple[str, int, str, float], ...] = (
    ("15m", 15, "SHORT", 5.0),
    ("30m", 30, "SHORT", 7.5),
    ("45m", 45, "SHORT", 10.0),
    ("60m", 60, "MEDIUM", 12.0),
    ("90m", 90, "MEDIUM", 15.0),
    ("120m", 120, "MEDIUM", 18.0),
    ("180m", 180, "LONG", 22.0),
    ("240m", 240, "LONG", 25.0),
    ("300m", 300, "LONG", 30.0),
)
HORIZON_NAMES: tuple[str, ...] = tuple(name for name, _, _, _ in LAB_HORIZONS)

START_ZONES: tuple[str, ...] = ("NEGATIVE", "NEAR_PARITY", "POSITIVE")
ZONE_CODES: dict[str, int] = {name: code for code, name in enumerate(START_ZONES)}

TRANSITION_STATES: tuple[str, ...] = (
    "STABLE",
    "MORE_NEGATIVE",
    "MORE_POSITIVE",
    "TOWARD_PARITY",
    "ENTER_POSITIVE",
    "ENTER_NEGATIVE",
)
TRANSITION_CODES: dict[str, int] = {
    name: code for code, name in enumerate(TRANSITION_STATES)
}
UNKNOWN_STATE = "UNKNOWN"


def local_time(epoch: float) -> datetime:
    """Tehran wall-clock (tz-aware) instant for one UTC epoch second."""

    return datetime.fromtimestamp(int(epoch), tz=timezone.utc).astimezone(TEHRAN_TZ)


def session_minute_of_day(epoch: float) -> float:
    """Minutes after midnight in Tehran, including the fractional minute."""

    dt = local_time(epoch)
    return dt.hour * 60.0 + dt.minute + dt.second / 60.0


def is_in_active_session(epoch: float) -> bool:
    """True for wall-clock instants inside the inclusive ``[09:00, 22:00]`` window.

    The upper bound is inclusive so the closing ``[21:55, 22:00]`` bar (and the
    exact ``22:00:00`` close stamp) stay inside the session, while ``22:00:01``
    already belongs to the overnight gap.
    """

    minutes = session_minute_of_day(epoch)
    return SESSION_OPEN_MINUTE <= minutes <= SESSION_CLOSE_MINUTE


def is_bar_close_in_session(epoch: float) -> bool:
    """True when the 5m bar ``(epoch - 300, epoch]`` is fully inside the session."""

    return is_in_active_session(epoch) and is_in_active_session(epoch - BAR_SECONDS)


def _next_open(dt: datetime) -> datetime:
    return (dt + timedelta(days=1)).replace(
        hour=SESSION_OPEN_HOUR, minute=0, second=0, microsecond=0
    )


def advance_trading_time(
    origin_epoch: float, horizon_minutes: int | float
) -> tuple[int, bool]:
    """Advance ``horizon_minutes`` of pure trading time starting at ``origin``.

    Returns ``(target_epoch, crosses_overnight)``.  Minutes only elapse between
    09:00 and 22:00 Tehran; every skipped night (or pre-open origin) sets
    ``crosses_overnight``.
    """

    remaining = float(horizon_minutes)
    dt = local_time(origin_epoch)
    open_dt = dt.replace(hour=SESSION_OPEN_HOUR, minute=0, second=0, microsecond=0)
    close_dt = dt.replace(hour=SESSION_CLOSE_HOUR, minute=0, second=0, microsecond=0)
    if dt < open_dt:
        cur = open_dt
        crosses_overnight = True
    elif dt >= close_dt:
        cur = _next_open(dt)
        crosses_overnight = True
    else:
        cur = dt
        crosses_overnight = False
    guard = 0
    while remaining > 1e-9:
        guard += 1
        if guard > 10_000:  # pragma: no cover - defensive, impossible in practice
            raise RuntimeError("trading clock failed to converge")
        close_cur = cur.replace(
            hour=SESSION_CLOSE_HOUR, minute=0, second=0, microsecond=0
        )
        if close_cur <= cur:
            close_cur = _next_open(cur).replace(hour=SESSION_CLOSE_HOUR)
        mins_to_close = (close_cur - cur).total_seconds() / 60.0
        if remaining <= mins_to_close + 1e-9:
            cur = cur + timedelta(minutes=remaining)
            remaining = 0.0
        else:
            remaining -= mins_to_close
            crosses_overnight = True
            cur = _next_open(cur)
    return int(round(cur.timestamp())), bool(crosses_overnight)


def zone_codes(level_bps: np.ndarray) -> np.ndarray:
    """0/1/2 bubble zone codes with the ``+-10`` bps parity deadband."""

    level = np.asarray(level_bps, dtype=np.float64)
    return np.select(
        [level < -PARITY_BAND_BPS, level > PARITY_BAND_BPS], [0, 2], default=1
    ).astype(np.int8)


def zone_names(level_bps: np.ndarray) -> np.ndarray:
    """String start-zone labels (``UNKNOWN`` for non-finite levels)."""

    level = np.asarray(level_bps, dtype=np.float64)
    out = np.full(level.shape, UNKNOWN_STATE, dtype=object)
    finite = np.isfinite(level)
    codes = zone_codes(np.where(finite, level, 0.0))
    for code, name in enumerate(START_ZONES):
        out[finite & (codes == code)] = name
    return out


def transition_class_codes(
    start_bps: np.ndarray,
    change_bps: np.ndarray,
    stable_threshold_bps: np.ndarray | float,
) -> np.ndarray:
    """6-state transition codes for ``(start_bps, change_bps)`` pairs.

    Semantics mirror ``private_gold_bubble_transitions.transition_classes`` with a
    horizon-scaled ``STABLE`` deadband (``stable_threshold_bps``):

    * ``NEAR_PARITY`` start: crossing ``+-10`` bps wins, otherwise ``STABLE``;
    * ``POSITIVE`` start: crossing below ``-10`` -> ``ENTER_NEGATIVE``; a move
      smaller than the deadband -> ``STABLE``; a fall -> ``TOWARD_PARITY``; a
      rise -> ``MORE_POSITIVE``;
    * ``NEGATIVE`` start: mirrored.
    """

    start = np.asarray(start_bps, dtype=np.float64)
    change = np.asarray(change_bps, dtype=np.float64)
    stable = np.broadcast_to(
        np.asarray(stable_threshold_bps, dtype=np.float64), start.shape
    )
    final = start + change
    zone = zone_codes(start)
    tiny = np.abs(change) < stable
    codes = np.full(start.shape, TRANSITION_CODES["STABLE"], dtype=np.int8)

    near = zone == 1
    pos = zone == 2
    neg = zone == 0
    with np.errstate(invalid="ignore"):
        enter_neg = pos & (final < -PARITY_BAND_BPS)
        codes[enter_neg] = TRANSITION_CODES["ENTER_NEGATIVE"]
        codes[pos & ~enter_neg & tiny] = TRANSITION_CODES["STABLE"]
        codes[pos & ~enter_neg & ~tiny & (final < start)] = TRANSITION_CODES[
            "TOWARD_PARITY"
        ]
        codes[pos & ~enter_neg & ~tiny & (final >= start)] = TRANSITION_CODES[
            "MORE_POSITIVE"
        ]

        enter_pos = neg & (final > PARITY_BAND_BPS)
        codes[enter_pos] = TRANSITION_CODES["ENTER_POSITIVE"]
        codes[neg & ~enter_pos & tiny] = TRANSITION_CODES["STABLE"]
        codes[neg & ~enter_pos & ~tiny & (final > start)] = TRANSITION_CODES[
            "TOWARD_PARITY"
        ]
        codes[neg & ~enter_pos & ~tiny & (final <= start)] = TRANSITION_CODES[
            "MORE_NEGATIVE"
        ]

        codes[near & (final > PARITY_BAND_BPS)] = TRANSITION_CODES["ENTER_POSITIVE"]
        codes[near & (final < -PARITY_BAND_BPS)] = TRANSITION_CODES["ENTER_NEGATIVE"]
        codes[near & (final >= -PARITY_BAND_BPS) & (final <= PARITY_BAND_BPS)] = (
            TRANSITION_CODES["STABLE"]
        )

    unknown = ~np.isfinite(start) | ~np.isfinite(change)
    codes[unknown] = -1
    return codes


def transition_names(
    start_bps: np.ndarray,
    change_bps: np.ndarray,
    stable_threshold_bps: np.ndarray | float,
) -> np.ndarray:
    """String transition labels matching :func:`transition_class_codes`."""

    codes = transition_class_codes(start_bps, change_bps, stable_threshold_bps)
    out = np.full(codes.shape, UNKNOWN_STATE, dtype=object)
    for name, code in TRANSITION_CODES.items():
        out[codes == code] = name
    return out


def transition_codes(
    start_bps: np.ndarray,
    change_bps: np.ndarray,
    stable_threshold_bps: np.ndarray | float,
) -> np.ndarray:
    """Alias of :func:`transition_class_codes` for the evaluation harness."""

    return transition_class_codes(start_bps, change_bps, stable_threshold_bps)


def _normal_cdf(x: np.ndarray) -> np.ndarray:
    """Standard normal CDF through ``math.erf`` (vectorized, no SciPy needed)."""

    flat = np.asarray(x, dtype=np.float64).ravel()
    erf = np.fromiter(
        (math.erf(float(value) / math.sqrt(2.0)) for value in flat),
        dtype=np.float64,
        count=flat.size,
    )
    return (0.5 * (1.0 + erf)).reshape(np.shape(x))


def transition_probabilities_gaussian(
    start_bps: np.ndarray,
    predicted_change_bps: np.ndarray,
    sigma_bps: np.ndarray | float,
    stable_threshold_bps: np.ndarray | float,
) -> np.ndarray:
    """Residual-Gaussian probabilities over the 6 transition states.

    The calendar rules that build the hard labels are integrated over
    ``N(predicted_change, sigma)`` so every regression family is compared on
    ``transition_brier`` with an identical, calibrated scorer.
    """

    start = np.atleast_1d(np.asarray(start_bps, dtype=np.float64))
    mean = np.broadcast_to(
        np.atleast_1d(np.asarray(predicted_change_bps, dtype=np.float64)), start.shape
    )
    sigma = np.broadcast_to(
        np.maximum(np.atleast_1d(np.asarray(sigma_bps, dtype=np.float64)), 1e-6),
        start.shape,
    )
    stable = np.broadcast_to(
        np.maximum(
            np.atleast_1d(np.asarray(stable_threshold_bps, dtype=np.float64)), 1e-6
        ),
        start.shape,
    )
    band = PARITY_BAND_BPS
    probs = np.zeros((start.size, len(TRANSITION_STATES)), dtype=np.float64)
    st = TRANSITION_CODES

    def cdf(edge: np.ndarray, row_mean: np.ndarray, row_sigma: np.ndarray) -> np.ndarray:
        return _normal_cdf((edge - row_mean) / row_sigma)

    zones = zone_codes(np.where(np.isfinite(start), start, 0.0))

    near = np.flatnonzero(zones == 1)
    if near.size:
        s = start[near]
        lower = cdf(np.full(near.size, -band) - s, mean[near], sigma[near])
        upper = cdf(np.full(near.size, band) - s, mean[near], sigma[near])
        probs[near, st["ENTER_NEGATIVE"]] = lower
        probs[near, st["ENTER_POSITIVE"]] = 1.0 - upper
        probs[near, st["STABLE"]] = np.maximum(upper - lower, 0.0)

    positive = np.flatnonzero(zones == 2)
    if positive.size:
        s, mu, sd = start[positive], mean[positive], sigma[positive]
        dead = stable[positive]
        enter = cdf(np.full(positive.size, -band) - s, mu, sd)
        stable_lo = cdf(-dead, mu, sd)
        stable_hi = cdf(dead, mu, sd)
        probs[positive, st["ENTER_NEGATIVE"]] = np.clip(enter, 0.0, 1.0)
        probs[positive, st["TOWARD_PARITY"]] = np.clip(stable_lo - enter, 0.0, 1.0)
        probs[positive, st["STABLE"]] = np.clip(stable_hi - stable_lo, 0.0, 1.0)
        probs[positive, st["MORE_POSITIVE"]] = np.clip(1.0 - stable_hi, 0.0, 1.0)

    negative = np.flatnonzero(zones == 0)
    if negative.size:
        s, mu, sd = start[negative], mean[negative], sigma[negative]
        dead = stable[negative]
        enter = cdf(np.full(negative.size, band) - s, mu, sd)
        stable_lo = cdf(-dead, mu, sd)
        stable_hi = cdf(dead, mu, sd)
        probs[negative, st["ENTER_POSITIVE"]] = np.clip(1.0 - enter, 0.0, 1.0)
        probs[negative, st["TOWARD_PARITY"]] = np.clip(enter - stable_hi, 0.0, 1.0)
        probs[negative, st["STABLE"]] = np.clip(stable_hi - stable_lo, 0.0, 1.0)
        probs[negative, st["MORE_NEGATIVE"]] = np.clip(stable_lo, 0.0, 1.0)

    probs[~np.isfinite(probs)] = 0.0
    totals = probs.sum(axis=1, keepdims=True)
    empty = totals[:, 0] <= 0.0
    if np.any(empty):
        probs[empty, st["STABLE"]] = 1.0
        totals = probs.sum(axis=1, keepdims=True)
    return probs / totals


def transition_probabilities_empirical(
    start_bps: np.ndarray,
    predicted_change_bps: np.ndarray,
    residuals_bps: np.ndarray,
    stable_threshold_bps: float | np.ndarray,
) -> np.ndarray:
    """Empirical residual-quantile 6-state transition probabilities.

    Preserves fat tails and skewness of validation residuals rather than assuming
    a fixed Gaussian variance. Falls back to Gaussian when fewer than 10 finite
    validation residuals exist.
    """

    start = np.atleast_1d(np.asarray(start_bps, dtype=np.float64))
    mean = np.broadcast_to(
        np.atleast_1d(np.asarray(predicted_change_bps, dtype=np.float64)), start.shape
    )
    res = np.asarray(residuals_bps, dtype=np.float64)
    clean = res[np.isfinite(res)]
    if clean.size < 10:
        fallback_sd = max(float(clean.std(ddof=1)) if clean.size >= 2 else 10.0, 1.0)
        return transition_probabilities_gaussian(
            start, mean, fallback_sd, stable_threshold_bps
        )
    quantiles = np.quantile(clean, np.linspace(0.005, 0.995, 201))
    n_classes = len(TRANSITION_STATES)
    probs = np.full((start.size, n_classes), 1.0 / n_classes, dtype=np.float64)
    valid = np.isfinite(start) & np.isfinite(mean)
    if not np.any(valid):
        return probs
    valid_idx = np.flatnonzero(valid)
    stable_arr = np.broadcast_to(
        np.maximum(
            np.atleast_1d(np.asarray(stable_threshold_bps, dtype=np.float64)), 1e-6
        ),
        start.shape,
    )
    chunk_size = 2_048
    for pos in range(0, valid_idx.size, chunk_size):
        rows = valid_idx[pos : pos + chunk_size]
        sim_change = mean[rows, None] + quantiles[None, :]
        sim_start = np.broadcast_to(start[rows, None], sim_change.shape)
        sim_stable = np.broadcast_to(stable_arr[rows, None], sim_change.shape)
        codes = transition_class_codes(
            sim_start.ravel(), sim_change.ravel(), sim_stable.ravel()
        ).reshape(rows.size, quantiles.size)
        counts = np.empty((rows.size, n_classes), dtype=np.float64)
        for cls_idx in range(n_classes):
            counts[:, cls_idx] = np.sum(codes == cls_idx, axis=1) + 1e-4
        totals = counts.sum(axis=1, keepdims=True)
        probs[rows] = counts / np.where(totals > 0.0, totals, 1.0)
    return probs


@dataclass(frozen=True)
class HorizonLabels:
    """Causal trading-time labels for one horizon (arrays aligned to the bars)."""

    horizon: str
    minutes: int
    tier: str
    threshold_bps: float
    target_change_bps: np.ndarray
    target_final_bps: np.ndarray
    target_epoch: np.ndarray
    maturity_epoch: np.ndarray
    crosses_overnight: np.ndarray
    start_zone: np.ndarray
    transition_class: np.ndarray

    def matched(self) -> np.ndarray:
        """Rows with a resolved future bar inside the trading-clock tolerance."""

        return self.maturity_epoch >= 0

    def transition_codes(self) -> np.ndarray:
        codes = np.full(self.transition_class.shape, -1, dtype=np.int8)
        for name, code in TRANSITION_CODES.items():
            codes[self.transition_class == name] = code
        return codes


def horizon_spec(name: str) -> tuple[str, int, str, float]:
    """The ``(name, minutes, tier, threshold_bps)`` row for one horizon."""

    for spec in LAB_HORIZONS:
        if spec[0] == name:
            return spec
    raise KeyError(f"unknown horizon: {name}")


def horizon_step_index(minutes: int) -> int:
    """Zero-based 5m active-session step for one horizon (``15m -> 2``)."""

    return int(minutes) // 5 - 1


def label_trading_time_horizons(
    bar_epochs: np.ndarray,
    bubble_bps: np.ndarray,
    horizons: tuple[tuple[str, int, str, float], ...] = LAB_HORIZONS,
) -> dict[str, HorizonLabels]:
    """Label every bar with its trading-clock horizon outcome.

    For each horizon the target instant comes from :func:`advance_trading_time`;
    the nearest *observed* bar within ``min(600, max(300, minutes * 20))``
    seconds is matched with ``numpy.searchsorted`` (ties break earlier).
    Unmatched rows carry ``nan``/``-1`` and never enter training.
    """

    bar_epochs = np.ascontiguousarray(np.asarray(bar_epochs, dtype=np.int64))
    bubble = np.asarray(bubble_bps, dtype=np.float64)
    if bar_epochs.ndim != 1 or bubble.shape != bar_epochs.shape:
        raise ValueError("bar_epochs and bubble_bps must be aligned 1-D arrays")
    n = bar_epochs.size
    labels: dict[str, HorizonLabels] = {}
    for name, minutes, tier, threshold in horizons:
        tolerance = int(min(600, max(300, minutes * 20)))
        change = np.full(n, np.nan, dtype=np.float64)
        final = np.full(n, np.nan, dtype=np.float64)
        target_epoch = np.full(n, -1, dtype=np.int64)
        maturity = np.full(n, -1, dtype=np.int64)
        crosses = np.zeros(n, dtype=bool)
        for i in range(n):
            origin = int(bar_epochs[i])
            advance, overnight = advance_trading_time(origin, minutes)
            crosses[i] = overnight
            pos = int(np.searchsorted(bar_epochs, advance))
            best = -1
            best_distance = None
            for candidate in (pos - 1, pos):
                if 0 <= candidate < n:
                    distance = abs(int(bar_epochs[candidate]) - advance)
                    if best_distance is None or distance < best_distance:
                        best, best_distance = candidate, distance
            if best < 0 or best_distance is None or best_distance > tolerance:
                continue
            if not (np.isfinite(bubble[i]) and np.isfinite(bubble[best])):
                continue
            change[i] = bubble[best] - bubble[i]
            final[i] = bubble[best]
            target_epoch[i] = int(bar_epochs[best])
            maturity[i] = max(int(bar_epochs[best]), advance + tolerance)
        transitions = transition_names(bubble, change, threshold)
        labels[name] = HorizonLabels(
            horizon=name,
            minutes=int(minutes),
            tier=str(tier),
            threshold_bps=float(threshold),
            target_change_bps=change,
            target_final_bps=final,
            target_epoch=target_epoch,
            maturity_epoch=maturity,
            crosses_overnight=crosses,
            start_zone=zone_names(bubble),
            transition_class=transitions,
        )
    return labels


@dataclass(frozen=True)
class WalkForwardFold:
    """One purged expanding walk-forward fold (strictly chronological)."""

    fold_index: int
    train_idx: np.ndarray
    val_idx: np.ndarray
    eval_idx: np.ndarray
    train_end_epoch: int
    val_start_epoch: int
    eval_start_epoch: int
    eval_end_epoch: int


def purged_expanding_walk_forward_folds(
    bar_epochs: np.ndarray,
    maturity_epochs: np.ndarray,
    *,
    n_folds: int = 3,
    min_train_frac: float = 0.50,
    val_frac_of_train: float = 0.15,
    embargo_seconds: int = DEFAULT_EMBARGO_SECONDS,
) -> list[WalkForwardFold]:
    """Chronological purged folds honouring ``maturity <= eval_start - embargo``.

    The evaluation span ``[bar_epochs[0] + min_train_span, bar_epochs[-1]]`` is
    cut into ``n_folds`` contiguous blocks.  Each fold's train pool must both
    *open* (``bar_epoch``) and *mature* (``maturity_epoch``) at least
    ``embargo_seconds`` before the evaluation block starts; the tail
    ``val_frac_of_train`` of that pool becomes the validation slice with the same
    embargo gap against the inner training slice.
    """

    bar_epochs = np.ascontiguousarray(np.asarray(bar_epochs, dtype=np.int64))
    maturity = np.ascontiguousarray(np.asarray(maturity_epochs, dtype=np.int64))
    if bar_epochs.shape != maturity.shape:
        raise ValueError("bar_epochs and maturity_epochs must be aligned")
    if bar_epochs.size < 4:
        raise ValueError("at least four bars are required to build folds")
    span = int(bar_epochs[-1] - bar_epochs[0])
    min_train_span = max(int(round(span * float(min_train_frac))), 1)
    start = int(bar_epochs[0]) + min_train_span
    end = int(bar_epochs[-1])
    if end <= start:
        raise ValueError("not enough history for purged walk-forward folds")
    edges = np.linspace(start, end, int(n_folds) + 1)
    folds: list[WalkForwardFold] = []
    for fold_index in range(int(n_folds)):
        eval_start = int(round(edges[fold_index]))
        eval_end = int(round(edges[fold_index + 1]))
        eval_idx = np.flatnonzero((bar_epochs >= eval_start) & (bar_epochs <= eval_end))
        if eval_idx.size == 0:
            continue
        cutoff = eval_start - int(embargo_seconds)
        pool = np.flatnonzero(
            (bar_epochs <= cutoff) & (maturity >= 0) & (maturity <= cutoff)
        )
        if pool.size < 8:
            continue
        n_val = int(round(pool.size * float(val_frac_of_train)))
        n_val = min(max(n_val, 1), max(pool.size - 4, 1)) if pool.size > 5 else 0
        if n_val > 0:
            val_idx = pool[pool.size - n_val :]
            train_pool = pool[: pool.size - n_val]
            val_start = int(bar_epochs[val_idx[0]])
            inner_cutoff = val_start - int(embargo_seconds)
            train_idx = train_pool[
                (bar_epochs[train_pool] <= inner_cutoff)
                & (maturity[train_pool] <= inner_cutoff)
            ]
            if train_idx.size < 4:
                train_idx = train_pool
        else:
            val_idx = np.empty(0, dtype=np.int64)
            train_idx = pool
        if train_idx.size < 2:
            continue
        folds.append(
            WalkForwardFold(
                fold_index=fold_index,
                train_idx=train_idx.astype(np.int64),
                val_idx=val_idx.astype(np.int64),
                eval_idx=eval_idx.astype(np.int64),
                train_end_epoch=int(bar_epochs[train_idx[-1]]),
                val_start_epoch=int(bar_epochs[val_idx[0]])
                if val_idx.size
                else int(bar_epochs[eval_idx[0]]),
                eval_start_epoch=int(bar_epochs[eval_idx[0]]),
                eval_end_epoch=int(bar_epochs[eval_idx[-1]]),
            )
        )
    return folds


def nonoverlapping_indices(
    bar_epochs: np.ndarray,
    target_epochs: np.ndarray,
    eval_idx: np.ndarray,
) -> np.ndarray:
    """Greedy chronological subset whose label windows never overlap."""

    bar_epochs = np.asarray(bar_epochs, dtype=np.int64)
    target_epochs = np.asarray(target_epochs, dtype=np.int64)
    ordered = np.sort(np.asarray(eval_idx, dtype=np.int64))
    keep: list[int] = []
    previous_target = None
    for row in ordered.tolist():
        if previous_target is not None and bar_epochs[row] < previous_target:
            continue
        keep.append(row)
        target = int(target_epochs[row])
        previous_target = target if target >= 0 else int(bar_epochs[row]) + BAR_SECONDS
    return np.asarray(keep, dtype=np.int64)


def tehran_session_features(epochs: np.ndarray) -> dict[str, np.ndarray]:
    """Causal wall-clock covariates (hour-of-day sine/cosine, session progress)."""

    epochs = np.asarray(epochs, dtype=np.int64)
    minutes = np.empty(epochs.size, dtype=np.float64)
    for i, epoch in enumerate(epochs.tolist()):
        minutes[i] = session_minute_of_day(epoch)
    progress = np.clip(
        (minutes - SESSION_OPEN_MINUTE) / max(TRADING_MINUTES_PER_DAY, 1), 0.0, 1.0
    )
    return {
        "tehran_hour_sin": np.sin(2.0 * math.pi * minutes / 1440.0),
        "tehran_hour_cos": np.cos(2.0 * math.pi * minutes / 1440.0),
        "tehran_session_progress": progress,
    }


def is_weekend_closure(start_epoch: float, end_epoch: float) -> bool:
    """True when the span covers a Friday (Tehran weekly market closure)."""

    dt = local_time(start_epoch)
    stop = local_time(end_epoch)
    while dt <= stop:
        if dt.weekday() == 4:  # Friday
            return True
        dt = (dt + timedelta(days=1)).replace(
            hour=0, minute=0, second=0, microsecond=0
        )
    return False

