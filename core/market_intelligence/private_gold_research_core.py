"""Shared, deterministic primitives for the private-gold research drivers.

Nothing in this module reads credentials, writes live state, or knows about the
production estimator.  It only supplies the temporal bookkeeping that every lane
must obey:

* a horizon contract whose tolerance is part of the maturity bound, so a purge
  uses the *actual* target bar end instead of the nominal ``origin + horizon``;
* expanding chronological folds with a separated fit and held-out block;
* loss, directional and interval helpers that stay finite on small samples;
* day-block permutation, so factor evidence is measured at the level of the
  independent unit (a Tehran day), never at the level of individual offers.
"""

from __future__ import annotations

from bisect import bisect_right
from dataclasses import dataclass
import math
from typing import Sequence

import numpy as np

from core.market_intelligence.private_gold_factor_features import (
    FORWARD_HORIZONS,
    tehran_datetime,
)

RESEARCH_CORE_VERSION = "private-gold-research-core-v1"

RESEARCH_BAR_SECONDS = 300
# Day-of-year calendar features are only meaningful across a full solar year.
SHORT_COVERAGE_MAX_DAYS = 365.0

# A single origin may never be predicted with a move larger than this; the bound
# keeps every emitted number finite and comparable to the Toman base price.
MAX_ABS_FORECAST_BPS: dict[str, float] = {
    "15m": 400.0,
    "2h": 800.0,
    "24h": 1_500.0,
    "7d": 3_000.0,
}

# Smallest evidence we are willing to publish.
MIN_EVIDENCE_ROWS = 30
MIN_EVIDENCE_DAYS = 4
MIN_INTERVAL_RESIDUALS = 20
DEFAULT_FOLD_COUNT = 3
DEFAULT_MIN_FIT_ROWS = 60
DEFAULT_MIN_EVAL_ROWS = 8


@dataclass(frozen=True, slots=True)
class HorizonSpec:
    """One wall-clock horizon and the tolerance of its nearest-bar label."""

    name: str
    seconds: int
    tolerance_seconds: int

    @property
    def maturity_seconds(self) -> int:
        """Latest instant at which this horizon's label could still change."""

        return int(self.seconds) + int(self.tolerance_seconds)


RESEARCH_HORIZONS = tuple(
    HorizonSpec("24h" if name == "1d" else name, seconds, tolerance)
    for name, seconds, tolerance in FORWARD_HORIZONS
)

HORIZON_BY_NAME: dict[str, HorizonSpec] = {
    spec.name: spec for spec in RESEARCH_HORIZONS
}
HORIZON_ALIASES: dict[str, str] = {"1d": "24h", "1D": "24h"}


def resolve_horizons(names: Sequence[str] | None = None) -> tuple[HorizonSpec, ...]:
    """Return the requested horizon specs (``1d`` is accepted as ``24h``)."""

    if not names:
        return RESEARCH_HORIZONS
    resolved: list[HorizonSpec] = []
    for raw in names:
        key = HORIZON_ALIASES.get(str(raw).strip(), str(raw).strip())
        if key not in HORIZON_BY_NAME:
            raise ValueError(f"unknown horizon: {raw!r}")
        spec = HORIZON_BY_NAME[key]
        if spec not in resolved:
            resolved.append(spec)
    return tuple(resolved)


def close_bar_cutoff(now_epoch: float, bar_seconds: int = RESEARCH_BAR_SECONDS) -> int:
    """Largest bar end that is fully closed at ``now_epoch``."""

    step = int(bar_seconds)
    if step <= 0:
        raise ValueError("bar_seconds must be positive")
    return (int(math.floor(float(now_epoch))) // step) * step


def tehran_day_index(epoch: float) -> int:
    """Stable integer for the Tehran calendar day containing ``epoch``."""

    return tehran_datetime(float(epoch)).date().toordinal()


def causal_trend_bps(
    origins: Sequence[int], prices: Sequence[float], row: int
) -> float:
    """Last hour's return, with one bar of tolerance for sparse markets."""

    nominal = int(origins[row]) - 3_600
    previous = bisect_right(origins, nominal, hi=row) - 1
    if previous < 0 or int(origins[previous]) < nominal - RESEARCH_BAR_SECONDS:
        return 0.0
    old, current = float(prices[previous]), float(prices[row])
    return 10_000.0 * math.log(current / old) if min(old, current) > 0 else 0.0


def nonoverlapping_label_windows(windows: Sequence[tuple[int, int]]) -> int:
    """Count outcome windows that can be observed without sharing time."""

    last_maturity = -1
    count = 0
    for origin, maturity in sorted(windows, key=lambda window: window[1]):
        if origin >= last_maturity and maturity > origin:
            count += 1
            last_maturity = maturity
    return count


def clip_forecast_bps(value: float, horizon: str) -> tuple[float, bool]:
    """Clip one forecast into its finite envelope, reporting the clip."""

    if not math.isfinite(value):
        raise ValueError("forecast must be finite")
    bound = float(MAX_ABS_FORECAST_BPS.get(horizon, 1_000.0))
    if value > bound:
        return bound, True
    if value < -bound:
        return -bound, True
    return float(value), False


def price_from_bps(base_price_toman: float, bps: float) -> float:
    """Apply a log-return in basis points to a Toman base price."""

    base = float(base_price_toman)
    if not math.isfinite(base) or base <= 0.0:
        raise ValueError("base_price_toman must be finite and positive")
    return float(base * math.exp(float(bps) / 10_000.0))


@dataclass(frozen=True, slots=True)
class WalkForwardFold:
    """One expanding fold: fit strictly before, score strictly after."""

    index: int
    fit_rows: tuple[int, ...]
    eval_rows: tuple[int, ...]
    eval_start_epoch: int
    eval_end_epoch: int

    def boundaries(self, epochs: Sequence[int]) -> dict[str, int]:
        fit_epochs = [int(epochs[row]) for row in self.fit_rows]
        return {
            "fold": int(self.index),
            "fit_rows": int(len(self.fit_rows)),
            "eval_rows": int(len(self.eval_rows)),
            "fit_end_epoch": int(max(fit_epochs)) if fit_epochs else 0,
            "eval_start_epoch": int(self.eval_start_epoch),
            "eval_end_epoch": int(self.eval_end_epoch),
            "fit_to_eval_gap_seconds": int(self.eval_start_epoch - max(fit_epochs))
            if fit_epochs
            else 0,
        }


def expanding_folds(
    epochs: Sequence[int],
    maturity_epochs: Sequence[int],
    labels: Sequence[float],
    *,
    min_fit_rows: int = DEFAULT_MIN_FIT_ROWS,
    min_eval_rows: int = DEFAULT_MIN_EVAL_ROWS,
    max_folds: int = DEFAULT_FOLD_COUNT,
    eval_share: float = 0.40,
) -> tuple[WalkForwardFold, ...]:
    """Expanding, chronological folds whose fit labels matured before scoring.

    Each fit label must mature strictly before the first evaluation origin.
    For a nearest-bar target, maturity is the right edge of the search window.
    """

    total = len(epochs)
    if not (len(maturity_epochs) == total == len(labels)):
        raise ValueError("epochs, maturity_epochs and labels must align")
    if min_fit_rows < 1 or min_eval_rows < 1 or max_folds < 1:
        raise ValueError("row minimums and max_folds must be positive")
    epochs_array = np.asarray(epochs, dtype=np.int64)
    maturity_array = np.asarray(maturity_epochs, dtype=np.int64)
    label_array = np.asarray(labels, dtype=np.float64)
    if total and np.any(np.diff(epochs_array) < 0):
        raise ValueError("origins must be sorted ascending")
    usable = np.flatnonzero(np.isfinite(label_array) & (maturity_array > epochs_array))
    if usable.size < min_fit_rows + min_eval_rows:
        return ()
    bounded_share = min(0.9, max(0.05, float(eval_share)))
    # Do not lose an entire block if purging moves the first eligible test date.
    earliest_fit_end = np.partition(maturity_array[usable], min_fit_rows - 1)[
        min_fit_rows - 1
    ]
    first_late_enough = np.searchsorted(
        epochs_array[usable], earliest_fit_end, side="right"
    )
    start = max(int(usable.size * (1.0 - bounded_share)), int(first_late_enough))
    eval_pool = usable[start:]
    fold_count = min(max_folds, eval_pool.size // min_eval_rows)
    if not fold_count:
        return ()
    folds: list[WalkForwardFold] = []
    usable_maturities = maturity_array[usable]
    for block in np.array_split(eval_pool, fold_count):
        eval_start = int(epochs_array[block[0]])
        eval_end = int(epochs_array[block[-1]])
        fit_rows = usable[usable_maturities < eval_start]
        folds.append(
            WalkForwardFold(
                index=len(folds),
                fit_rows=tuple(fit_rows.tolist()),
                eval_rows=tuple(block.tolist()),
                eval_start_epoch=eval_start,
                eval_end_epoch=eval_end,
            )
        )
    return tuple(folds)


def mae(values: np.ndarray) -> float:
    array = np.asarray(values, dtype=np.float64)
    if array.size == 0:
        return float("nan")
    return float(np.mean(np.abs(array)))


def directional_accuracy(
    predicted_bps: np.ndarray, realized_bps: np.ndarray
) -> tuple[float, int]:
    """Share of non-flat outcomes whose sign was predicted correctly."""

    predicted = np.asarray(predicted_bps, dtype=np.float64)
    realized = np.asarray(realized_bps, dtype=np.float64)
    usable = np.isfinite(predicted) & np.isfinite(realized) & (realized != 0.0)
    if not usable.any():
        return float("nan"), 0
    hits = np.sign(predicted[usable]) == np.sign(realized[usable])
    return float(np.mean(hits)), int(usable.sum())


def quantile_abs(values: np.ndarray, level: float) -> float | None:
    """Empirical ``level`` quantile of ``|values|`` (``None`` when too few)."""

    array = np.asarray(values, dtype=np.float64)
    usable = array[np.isfinite(array)]
    if usable.size < MIN_INTERVAL_RESIDUALS:
        return None
    return float(np.quantile(np.abs(usable), float(level)))


def mean_standard_error(values: Sequence[float]) -> tuple[float, float]:
    """Mean and standard error of independent (day-level) observations."""

    array = np.asarray(list(values), dtype=np.float64)
    usable = array[np.isfinite(array)]
    if usable.size == 0:
        return float("nan"), float("nan")
    mean = float(np.mean(usable))
    if usable.size < 2:
        return mean, float("nan")
    return mean, float(np.std(usable, ddof=1) / math.sqrt(float(usable.size)))


def bootstrap_mean_ci(
    values: Sequence[float],
    *,
    resamples: int = 400,
    seed: int = 20_260_805,
    level: float = 0.95,
) -> tuple[float, float]:
    """Deterministic percentile bootstrap over independent day-level effects."""

    array = np.asarray(list(values), dtype=np.float64)
    usable = array[np.isfinite(array)]
    if usable.size < 2:
        return float("nan"), float("nan")
    rng = np.random.default_rng(int(seed))
    draws = rng.integers(0, usable.size, size=(int(resamples), usable.size))
    means = usable[draws].mean(axis=1)
    alpha = (1.0 - float(level)) / 2.0
    return (
        float(np.quantile(means, alpha)),
        float(np.quantile(means, 1.0 - alpha)),
    )


def day_blocks(day_index: Sequence[int]) -> tuple[tuple[int, ...], ...]:
    """Row indices grouped by calendar day, ordered by first appearance."""

    groups: dict[int, list[int]] = {}
    for row, day in enumerate(day_index):
        groups.setdefault(int(day), []).append(row)
    return tuple(tuple(rows) for rows in groups.values())


def permute_day_blocks(
    matrix: np.ndarray,
    columns: Sequence[int],
    blocks: Sequence[Sequence[int]],
    rng: np.random.Generator,
) -> np.ndarray:
    """Swap blocks jointly across columns, matching the ranks of unequal blocks."""

    permuted = np.array(matrix, dtype=np.float64, copy=True)
    if not columns or len(blocks) < 2:
        return permuted
    order = rng.permutation(len(blocks))
    destinations = [np.asarray(block, dtype=np.int64) for block in blocks]
    for destination, source_index in zip(destinations, order):
        source = destinations[int(source_index)]
        if source.size != destination.size:
            ranks = np.rint(np.linspace(0, source.size - 1, destination.size))
            source = source[ranks.astype(np.int64)]
        permuted[np.ix_(destination, columns)] = matrix[np.ix_(source, columns)]
    return permuted
