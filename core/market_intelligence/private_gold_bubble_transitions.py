"""Coherent bubble-state probabilities and observed conditional transitions."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import numpy as np

from core.market_intelligence.private_gold_research_core import nonoverlapping_label_windows


BUBBLE_BAND_BPS = 10.0
STATES = ("NEGATIVE", "NEAR_PARITY", "POSITIVE")
TRANSITIONS = (
    "ENTER_POSITIVE", "ENTER_NEGATIVE", "MORE_POSITIVE", "MORE_NEGATIVE",
    "TOWARD_PARITY", "STABLE",
)
ENTER_POSITIVE, ENTER_NEGATIVE, MORE_POSITIVE, MORE_NEGATIVE, TOWARD_PARITY, STABLE = range(6)
MIN_STATE_RESIDUALS = 35
MATCH_LEVEL_WIDTH_BPS = 25.0
MIN_SCENARIO_WINDOWS = 6


def _zones(level: np.ndarray) -> np.ndarray:
    return np.select(
        [level < -BUBBLE_BAND_BPS, level > BUBBLE_BAND_BPS], [0, 2], default=1
    )


def transition_classes(basis: np.ndarray, change: np.ndarray) -> np.ndarray:
    """Classify a signed change relative to the starting bubble and its new zone."""

    band = BUBBLE_BAND_BPS
    zone = _zones(basis)
    enters_positive = (zone != 2) & (change > band - basis)
    enters_negative = (zone != 0) & (change < -band - basis)
    return np.select(
        [
            enters_positive, enters_negative, (zone == 2) & (change > band),
            (zone == 0) & (change < -band),
            ((zone == 2) & (change < -band)) | ((zone == 0) & (change > band)),
        ],
        [ENTER_POSITIVE, ENTER_NEGATIVE, MORE_POSITIVE, MORE_NEGATIVE, TOWARD_PARITY],
        default=STABLE,
    )


@dataclass(frozen=True, slots=True)
class TransitionForecast:
    probabilities: np.ndarray
    positive_probability: np.ndarray
    negative_probability: np.ndarray
    median_change_bps: np.ndarray
    lower_change_bps: np.ndarray
    upper_change_bps: np.ndarray
    state_specific: np.ndarray


def forecast_transitions(
    basis: np.ndarray, location: np.ndarray, calibration_basis: np.ndarray, residuals: np.ndarray,
    *, scales: tuple[np.ndarray, np.ndarray] | None = None,
) -> TransitionForecast:
    """Map one past-calibrated change distribution to every reported outcome."""

    if not residuals.size or not np.isfinite(residuals).all():
        raise ValueError("finite past residuals are required for transition probabilities")
    if location.shape != basis.shape or calibration_basis.shape != residuals.shape:
        raise ValueError("bubble levels and change distributions must be aligned")
    if scales is not None and any(
        values.shape != basis.shape or np.any(~np.isfinite(values) | (values <= 0))
        for values in scales
    ):
        raise ValueError("positive scales are required on both sides of each location")
    band = BUBBLE_BAND_BPS
    probabilities = np.zeros((basis.size, len(TRANSITIONS)))
    positive = np.empty(basis.size)
    negative = np.empty(basis.size)
    median = np.empty(basis.size)
    lower = np.empty(basis.size)
    upper = np.empty(basis.size)
    state_specific = np.zeros(basis.size, dtype=bool)
    target_zones, calibration_zones = _zones(basis), _zones(calibration_basis)
    pooled = np.sort(residuals)
    for zone in range(len(STATES)):
        rows = np.flatnonzero(target_zones == zone)
        if not rows.size:
            continue
        matching = residuals[calibration_zones == zone]
        specific = matching.size >= MIN_STATE_RESIDUALS
        sample = np.sort(matching) if specific else pooled
        state_specific[rows] = specific
        level, point = basis[rows], location[rows]
        left_scale, right_scale = (scales[0][rows], scales[1][rows]) if scales is not None else (1.0, 1.0)

        def cdf(edge: np.ndarray | float, side: str) -> np.ndarray:
            distance = edge - point
            scaled = distance / np.where(distance < 0, left_scale, right_scale)
            rank = np.searchsorted(sample, scaled, side=side)
            return (rank + 0.5) / (sample.size + 1)

        floor = cdf(-band, "left")
        ceiling = cdf(band, "right")
        positive[rows] = 1.0 - cdf(-level, "right")
        negative[rows] = cdf(-level, "left")
        offsets = np.quantile(sample, [0.1, 0.5, 0.9])
        lower[rows], median[rows], upper[rows] = [
            point + offset * (left_scale if offset < 0 else right_scale) for offset in offsets
        ]
        if zone == 0:
            crossover = cdf(band - level, "right")
            probabilities[rows, MORE_NEGATIVE] = floor
            probabilities[rows, STABLE] = ceiling - floor
            probabilities[rows, TOWARD_PARITY] = crossover - ceiling
            probabilities[rows, ENTER_POSITIVE] = 1.0 - crossover
        elif zone == 2:
            crossover = cdf(-band - level, "left")
            probabilities[rows, ENTER_NEGATIVE] = crossover
            probabilities[rows, TOWARD_PARITY] = floor - crossover
            probabilities[rows, STABLE] = ceiling - floor
            probabilities[rows, MORE_POSITIVE] = 1.0 - ceiling
        else:
            first = cdf(-band - level, "left")
            last = cdf(band - level, "right")
            probabilities[rows, ENTER_NEGATIVE] = first
            probabilities[rows, STABLE] = last - first
            probabilities[rows, ENTER_POSITIVE] = 1.0 - last
    return TransitionForecast(probabilities, positive, negative, median, lower, upper, state_specific)


def brier_rows(probabilities: np.ndarray, actual: np.ndarray) -> np.ndarray:
    """Multi-class Brier losses, between zero and two, per prediction origin."""

    error = probabilities.copy()
    error[np.arange(actual.size), actual] -= 1.0
    return np.square(error).sum(axis=1)


def distribution_losses(
    forecast: TransitionForecast, initial: np.ndarray, realized: np.ndarray,
) -> np.ndarray:
    """Score the transition, exact sign and central 80% interval per origin."""

    final = initial + realized
    sign_loss = (
        np.square(forecast.positive_probability - (final > 0))
        + np.square(forecast.negative_probability - (final < 0))
    ) / 2
    low, high = forecast.lower_change_bps, forecast.upper_change_bps
    # A proper interval score rewards width only when the interval covers.
    interval_score = high - low + 10 * (np.maximum(low - realized, 0) + np.maximum(realized - high, 0))
    return np.column_stack((
        brier_rows(forecast.probabilities, transition_classes(initial, realized)), sign_loss, interval_score,
    ))


def historical_origin_scenario(
    origins: np.ndarray, maturities: np.ndarray, basis: np.ndarray, change: np.ndarray,
    *, evidence_blocks: int,
) -> dict[str, Any]:
    """Apply the historical baseline at the last comparable bubble in the replay."""

    comparable = np.flatnonzero(np.isfinite(basis))
    if not comparable.size:
        return {"status": "NO_DIRECT_REFERENCE"}
    index = comparable[-1]
    origin = origins[index]
    level = basis[index:index + 1]
    zone = _zones(level)[0]
    eligible = (maturities < origin) & np.isfinite(change) & np.isfinite(basis)
    same = eligible & (_zones(basis) == zone)
    windows = nonoverlapping_label_windows(list(zip(origins[same], maturities[same])))
    scenario = {
        "status": "LIMITED_HISTORY", "origin_epoch": int(origin), "start_bps": float(level[0]),
        "start_zone": STATES[zone], "past_state_rows": int(same.sum()),
        "past_state_nonoverlapping_windows": windows,
    }
    if min(windows, evidence_blocks) < MIN_SCENARIO_WINDOWS or same.sum() < MIN_STATE_RESIDUALS:
        return scenario
    forecast = forecast_transitions(level, np.zeros(1), basis[same], change[same])
    scenario.update({
        "status": "HISTORICAL_STATE_BASELINE",
        "latest_training_maturity_epoch": int(maturities[same].max()),
        "median_change_bps": float(forecast.median_change_bps[0]),
        "change_p10_bps": float(forecast.lower_change_bps[0]),
        "change_p90_bps": float(forecast.upper_change_bps[0]),
        "target_median_bps": float(level[0] + forecast.median_change_bps[0]),
        "final_positive_probability": float(forecast.positive_probability[0]),
        "final_negative_probability": float(forecast.negative_probability[0]),
        "transition_probabilities": {
            outcome: float(value) for outcome, value in zip(TRANSITIONS, forecast.probabilities[0])
        },
    })
    return scenario


def observed_by_start(
    basis: np.ndarray, change: np.ndarray, origins: np.ndarray, maturities: np.ndarray,
) -> dict[str, Any]:
    """Describe realized movement and outcomes within each initial zone."""

    actual = transition_classes(basis, change)
    final = basis + change
    zones = _zones(basis)
    results = {}
    for index, zone in enumerate(STATES):
        in_zone = zones == index
        moves = change[in_zone]
        if not moves.size:
            continue
        lower, center, upper = np.quantile(moves, [0.1, 0.5, 0.9])
        counts = np.bincount(actual[in_zone], minlength=len(TRANSITIONS))
        results[zone] = {
            "rows": int(moves.size),
            "nonoverlapping_windows": nonoverlapping_label_windows(
                list(zip(origins[in_zone], maturities[in_zone]))
            ),
            "median_start_bps": float(np.median(basis[in_zone])),
            "median_final_bps": float(np.median(final[in_zone])),
            "median_change_bps": float(center),
            "change_p10_bps": float(lower),
            "change_p90_bps": float(upper),
            "final_positive_share": float(np.mean(final[in_zone] > 0)),
            "final_negative_share": float(np.mean(final[in_zone] < 0)),
            "transition_rates": {
                name: float(count / moves.size) for name, count in zip(TRANSITIONS, counts)
            },
        }
    return results


def factor_quartiles(fit_values: np.ndarray, test_values: np.ndarray) -> np.ndarray:
    """Assign the outer quarters using thresholds learned on the fit slice."""

    finite = fit_values[np.isfinite(fit_values)]
    if finite.size < 20:
        return np.zeros(test_values.size, dtype=np.int8)
    low, high = np.quantile(finite, [0.25, 0.75])
    if low >= high:
        return np.zeros(test_values.size, dtype=np.int8)
    return np.select([test_values <= low, test_values >= high], [-1, 1], default=0).astype(np.int8)


def matched_factor_conditions(
    basis: np.ndarray, change: np.ndarray, buckets: np.ndarray, fold_ids: np.ndarray,
    origins: np.ndarray, maturities: np.ndarray,
) -> dict[str, Any]:
    """Compare upper and lower feature quarters on common starting-level bands."""

    actual = transition_classes(basis, change)
    zones = _zones(basis)
    level_bands = np.floor(basis / MATCH_LEVEL_WIDTH_BPS).astype(np.int64)
    strata: dict[tuple[int, int, int], dict[int, list[int]]] = {}
    for i in np.flatnonzero(buckets):
        key = (int(zones[i]), int(fold_ids[i]), int(level_bands[i]))
        strata.setdefault(key, {-1: [], 1: []})[int(buckets[i])].append(int(i))
    weights = np.zeros(basis.size)
    for arms in strata.values():
        common = min(len(arms[-1]), len(arms[1]))
        if common:
            for arm in arms.values():
                weights[arm] = common / len(arm)

    result: dict[str, Any] = {}
    for zone, name in enumerate(STATES):
        both = (zones == zone) & (weights > 0)
        # Sparse comparisons keep their support in the report without a rate.
        windows = nonoverlapping_label_windows(list(zip(origins[both], maturities[both])))
        if not both.any():
            continue
        block: dict[str, Any] = {"nonoverlapping_windows": windows}
        result[name] = block
        arms = {label: both & (buckets == side) for side, label in ((-1, "low"), (1, "high"))}
        arm_windows = {
            label: nonoverlapping_label_windows(list(zip(origins[arm], maturities[arm])))
            for label, arm in arms.items()
        }
        adequate = min(arm_windows.values()) >= 3 and all(arm.sum() >= 20 for arm in arms.values())
        for label, in_arm in arms.items():
            arm_rows = int(in_arm.sum())
            sample: dict[str, Any] = {
                "rows": arm_rows, "matched_weight": float(weights[in_arm].sum()),
                "nonoverlapping_windows": arm_windows[label],
            }
            if adequate:
                w = weights[in_arm]
                rates = np.bincount(actual[in_arm], weights=w, minlength=len(TRANSITIONS))
                sample.update({
                    "mean_start_bps": float(np.average(basis[in_arm], weights=w)),
                    "mean_change_bps": float(np.average(change[in_arm], weights=w)),
                    "transition_rates": {
                        event: float(count / w.sum()) for event, count in zip(TRANSITIONS, rates)
                    },
                })
            block[label] = sample
    return result
