"""Chronological comparison of direct bubble probabilities with distribution forecasts."""

from __future__ import annotations

from time import perf_counter
from typing import Any, Mapping, Sequence

import lightgbm as lgb
import numpy as np

from core.market_intelligence.private_gold_bubble_discovery import (
    MIN_CALIBRATION_ROWS,
    MIN_EVIDENCE_BLOCKS,
    MIN_FIT_ROWS,
    _block_evidence,
    _control_predictions,
    _shape_forecast,
    _tree_parameters,
    _usable_columns,
)
from core.market_intelligence.private_gold_bubble_reference import BUBBLE_REFERENCE_POLICY
from core.market_intelligence.private_gold_bubble_research import (
    CONTROL_COLUMNS,
    _causal_center,
    label_bubble_changes,
    prepare_bubble_market_inputs,
)
from core.market_intelligence.private_gold_factor_features import BPS
from core.market_intelligence.private_gold_bubble_transitions import (
    ENTER_NEGATIVE,
    ENTER_POSITIVE,
    MORE_NEGATIVE,
    MORE_POSITIVE,
    STABLE,
    TOWARD_PARITY,
    TRANSITIONS,
    TransitionForecast,
    _zones,
    brier_rows,
    forecast_transitions,
    transition_classes,
)
from core.market_intelligence.private_gold_research_core import (
    HorizonSpec,
    expanding_folds,
    nonoverlapping_label_windows,
    resolve_horizons,
)
from core.market_intelligence.private_gold_research_inputs import MarketReplay


DIRECTION_REPORT_SCHEMA = "private-gold-bubble-direction-report-v1"
DIRECTION_REPORT_FILENAME = DIRECTION_REPORT_SCHEMA + ".json"
NEGATIVE, ZERO, POSITIVE = range(3)
SIGN_COUNT = 3
METRICS = ("transition", "sign")
MODEL_NAMES = ("past_state", "conditional_shape", "direct", "direct_calibrated")
COMPARISONS = (
    ("direct", "past_state"), ("direct", "conditional_shape"),
    ("direct_calibrated", "past_state"), ("direct_calibrated", "conditional_shape"),
)


def joint_outcomes(basis: np.ndarray, change: np.ndarray) -> np.ndarray:
    """Encode the transition and exact final sign as one categorical outcome."""
    final = basis + change
    sign = np.where(final < 0, NEGATIVE, np.where(final > 0, POSITIVE, ZERO))
    return transition_classes(basis, change) * SIGN_COUNT + sign


def _feasible_joint(basis: np.ndarray) -> np.ndarray:
    """A structural mask for the only transition and sign pairs each origin allows."""
    zone = _zones(basis)
    negative, neutral, positive = zone == 0, zone == 1, zone == 2
    allowed = np.zeros((basis.size, len(TRANSITIONS), SIGN_COUNT), dtype=bool)
    allowed[:, ENTER_POSITIVE, POSITIVE] = ~positive
    allowed[:, ENTER_NEGATIVE, NEGATIVE] = ~negative
    allowed[:, MORE_POSITIVE, POSITIVE] = positive
    allowed[:, MORE_NEGATIVE, NEGATIVE] = negative
    allowed[~neutral, TOWARD_PARITY, :] = True
    allowed[neutral, STABLE, :] = True
    allowed[positive, STABLE, POSITIVE] = True
    allowed[negative, STABLE, NEGATIVE] = True
    return allowed


def _joint_from_forecast(basis: np.ndarray, forecast: TransitionForecast) -> np.ndarray:
    """Recover the joint law from one coherent residual CDF."""
    zone = _zones(basis)
    negative, neutral, positive = zone == 0, zone == 1, zone == 2
    p = forecast.probabilities
    joint = np.zeros((basis.size, len(TRANSITIONS), SIGN_COUNT))
    joint[:, ENTER_POSITIVE, POSITIVE] = p[:, ENTER_POSITIVE]
    joint[:, ENTER_NEGATIVE, NEGATIVE] = p[:, ENTER_NEGATIVE]
    joint[:, MORE_POSITIVE, POSITIVE] = p[:, MORE_POSITIVE]
    joint[:, MORE_NEGATIVE, NEGATIVE] = p[:, MORE_NEGATIVE]
    joint[positive, STABLE, POSITIVE] = p[positive, STABLE]
    joint[negative, STABLE, NEGATIVE] = p[negative, STABLE]
    sign = np.column_stack((
        forecast.negative_probability, 1.0 - forecast.negative_probability - forecast.positive_probability,
        forecast.positive_probability,
    ))
    residual = np.maximum(0.0, sign - joint.sum(axis=1))
    joint[neutral, STABLE] = residual[neutral]
    joint[~neutral, TOWARD_PARITY] = residual[~neutral]
    return joint / joint.sum(axis=(1, 2))[:, None, None]


def _constrain_probabilities(
    raw: np.ndarray, classes: np.ndarray, basis: np.ndarray, historical: np.ndarray,
) -> np.ndarray:
    flat = np.zeros((basis.size, len(TRANSITIONS) * SIGN_COUNT))
    flat[:, classes.astype(int)] = raw
    joint = flat.reshape(historical.shape)
    joint *= _feasible_joint(basis)
    mass = joint.sum(axis=(1, 2))[:, None, None]
    return np.divide(joint, mass, out=historical.copy(), where=mass > 0)


def _marginals(joint: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    return joint.sum(axis=2), joint.sum(axis=1)


def _scores(joint: np.ndarray, realized: np.ndarray) -> np.ndarray:
    transition, sign = _marginals(joint)
    true_sign = realized % SIGN_COUNT
    sign_error = (
        np.square(sign[:, POSITIVE] - (true_sign == POSITIVE))
        + np.square(sign[:, NEGATIVE] - (true_sign == NEGATIVE))
    ) / 2
    return np.column_stack((brier_rows(transition, realized // SIGN_COUNT), sign_error))


def _calibration_weight(historical: np.ndarray, direct: np.ndarray, realized: np.ndarray) -> float:
    """Fit one convex weight on the earlier calibration period only."""
    baseline_transitions, baseline_signs = _marginals(historical)
    transition_change, sign_change = _marginals(direct - historical)
    transition_error = baseline_transitions.copy()
    transition_error[np.arange(realized.size), realized // SIGN_COUNT] -= 1.0
    true_sign = realized % SIGN_COUNT
    sign_error = baseline_signs[:, [NEGATIVE, POSITIVE]] - (
        true_sign[:, None] == np.asarray([NEGATIVE, POSITIVE])
    )
    sign_delta = sign_change[:, [NEGATIVE, POSITIVE]]
    denominator = np.square(transition_change).sum() + np.square(sign_delta).sum() / 2
    if denominator <= 0:
        return 0.0
    numerator = -(np.sum(transition_error * transition_change) + np.sum(sign_error * sign_delta) / 2)
    return float(np.clip(numerator / denominator, 0.0, 1.0))


def _event_scores(
    basis: np.ndarray, actual: np.ndarray, predictions: Mapping[str, np.ndarray],
    origins: np.ndarray, maturity: np.ndarray,
) -> dict[str, Any]:
    marginals = {name: _marginals(values) for name, values in predictions.items()}
    realized_sign, realized_transition = actual % SIGN_COUNT, actual // SIGN_COUNT
    zones = _zones(basis)
    result = {}
    for label, eligible, target, column, which in (
        ("negative_to_positive", basis < 0, realized_sign, POSITIVE, 1),
        ("positive_to_negative", basis > 0, realized_sign, NEGATIVE, 1),
        ("more_positive", zones == 2, realized_transition, MORE_POSITIVE, 0),
        ("more_negative", zones == 0, realized_transition, MORE_NEGATIVE, 0),
    ):
        if not eligible.any():
            continue
        observed = target[eligible] == column
        result[label] = {
            "rows": int(eligible.sum()),
            "events": int(observed.sum()),
            "nonoverlapping_windows": nonoverlapping_label_windows(
                list(zip(origins[eligible], maturity[eligible])),
            ),
            "brier": {
                name: float(np.mean(np.square(values[which][eligible, column] - observed)))
                for name, values in marginals.items()
            },
        }
    return result


def _score_summary(losses: Mapping[str, np.ndarray]) -> dict[str, dict[str, float]]:
    return {
        name: {metric: float(values[:, index].mean()) for index, metric in enumerate(METRICS)}
        for name, values in losses.items()
    }


def evaluate_direct_transitions(
    origins: np.ndarray, maturity: np.ndarray, target: np.ndarray, basis: np.ndarray,
    matrix: np.ndarray, spec: HorizonSpec, *, threads: int, horizon_count: int,
    forward_start: int | None = None,
) -> dict[str, Any]:
    """Compare the learning objectives on matched, label-purged forecasts."""
    folds = expanding_folds(origins, maturity, target, min_fit_rows=120, min_eval_rows=24, max_folds=3)
    evidence: dict[str, Any] = {"status": "INSUFFICIENT_HOLDOUT", "folds": [], "holdout_rows": 0}
    assessed = {name: [] for name in MODEL_NAMES}
    indices, fold_indices, observed = [], [], []
    for fold in folds:
        fit = np.asarray(fold.fit_rows)
        holdout = np.asarray(fold.eval_rows)
        calibration_size = max(MIN_CALIBRATION_ROWS, fit.size // 4)
        calibration = fit[-calibration_size:]
        train = fit[maturity[fit] < origins[calibration[0]]]
        if train.size < MIN_FIT_ROWS:
            continue
        columns = _usable_columns(matrix[train])
        if not columns.size:
            continue
        later = np.concatenate((calibration, holdout))
        train_input, later_input = matrix[np.ix_(train, columns)], matrix[np.ix_(later, columns)]
        train_classes = joint_outcomes(basis[train], target[train])
        cal_truth = joint_outcomes(basis[calibration], target[calibration])
        truth = joint_outcomes(basis[holdout], target[holdout])
        previous = forecast_transitions(basis[holdout], np.zeros(holdout.size), basis[fit], target[fit])
        previous_joint = _joint_from_forecast(basis[holdout], previous)
        cal_prior = _joint_from_forecast(basis[calibration], forecast_transitions(
            basis[calibration], np.zeros(calibration_size), basis[train], target[train],
        ))
        prior = np.concatenate((cal_prior, previous_joint))

        num_classes = int(np.unique(train_classes).size)
        if num_classes >= 2:
            classifier = lgb.LGBMClassifier(
                objective="multiclass", num_class=num_classes, n_estimators=48,
                **_tree_parameters(train.size, threads),
            ).fit(train_input, train_classes)
            raw = classifier.booster_.predict(later_input, num_threads=threads)
            direct = _constrain_probabilities(raw, classifier.classes_, basis[later], prior)
        else:
            direct = prior.copy()
        weight = _calibration_weight(cal_prior, direct[:calibration_size], cal_truth)
        direct_hold = direct[calibration_size:]
        blended = (1 - weight) * previous_joint + weight * direct_hold

        # Use the same feature inputs, fitted controls and quantile comparator as the research lane.
        q01, q99 = np.quantile(target[train], [0.01, 0.99])
        train_y = np.clip(target[train], q01, q99)
        controls = matrix[:, :2]
        points = _control_predictions(controls, train, np.concatenate((train, later)), train_y)
        shape, _ = _shape_forecast(
            basis[holdout], points[train.size:], basis[calibration], target[calibration],
            train_input, train_y - points[:train.size], later_input, threads,
        )
        shape_joint = _joint_from_forecast(basis[holdout], shape)
        for name, result in zip(MODEL_NAMES, (previous_joint, shape_joint, direct_hold, blended)):
            assessed[name].append(result)
        indices.append(holdout)
        fold_indices.append(np.full(holdout.size, fold.index))
        observed.append(truth)
        evidence["folds"].append({
            "fit_rows": int(train.size), "calibration_rows": int(calibration.size),
            "holdout_rows": int(holdout.size), "model_columns": int(columns.size),
            "training_classes": num_classes,
            "weight_for_direct_model": weight,
            "latest_fit_maturity_epoch": int(maturity[train].max()),
            "first_calibration_epoch": int(origins[calibration[0]]),
            "latest_calibration_maturity_epoch": int(maturity[calibration].max()),
            "first_holdout_epoch": int(origins[holdout[0]]),
        })
    if not indices:
        return evidence

    rows, ids, actual = np.concatenate(indices), np.concatenate(fold_indices), np.concatenate(observed)
    forecasts = {name: np.concatenate(segments) for name, segments in assessed.items()}
    losses = {name: _scores(prediction, actual) for name, prediction in forecasts.items()}
    level = 1.0 - 0.05 / max(1, horizon_count * len(COMPARISONS) * len(METRICS))
    comparisons = {
        f"{challenger}_vs_{baseline}": {
            metric: _block_evidence(
                origins[rows], maturity[rows], ids, losses[baseline][:, index] - losses[challenger][:, index],
                spec, level,
            )
            for index, metric in enumerate(METRICS)
        }
        for challenger, baseline in COMPARISONS
    }
    evidence.update({
        "status": "EVIDENCE_ESTIMATED"
        if comparisons["direct_vs_past_state"]["transition"]["blocks"] >= MIN_EVIDENCE_BLOCKS
        else "INSUFFICIENT_BLOCKS",
        "holdout_rows": int(rows.size),
        "nonoverlapping_windows": nonoverlapping_label_windows(list(zip(origins[rows], maturity[rows]))),
        "scores": _score_summary(losses), "comparisons": comparisons,
        "events": _event_scores(basis[rows], actual, forecasts, origins[rows], maturity[rows]),
    })
    if forward_start is not None:
        selected = origins[rows] >= forward_start
        newer = rows[selected]
        evidence["forward"] = {
            "start_epoch": forward_start, "rows": int(newer.size),
            "nonoverlapping_windows": nonoverlapping_label_windows(list(zip(origins[newer], maturity[newer]))),
            "scores": _score_summary({name: values[selected] for name, values in losses.items()}) if newer.size else {},
        }
    return evidence


def run_direction_benchmark(
    replay: MarketReplay, *, horizons: Sequence[str] = ("15m", "2h"), controlled: bool = False,
    threads: int = 4, forward_start: int | None = None,
) -> dict[str, Any]:
    """Compare both objectives on the observed-reference market replay."""
    start = perf_counter()
    dataset, reference, _, candidates, cutoff = prepare_bubble_market_inputs(replay)
    origins = np.asarray(dataset.bar_end_epoch, dtype=np.int64)
    prices = np.asarray(dataset.bar_price_toman, dtype=float)
    basis = np.full(origins.size, np.nan)
    valid = np.isfinite(reference.parity) & np.isfinite(prices) & (prices > 0)
    basis[valid] = BPS * np.log(prices[valid] / reference.parity[valid])
    matrix = np.column_stack((
        basis.astype(np.float32), (basis - _causal_center(origins, basis)).astype(np.float32),
        *candidates.columns.values(),
    ))
    specs = resolve_horizons(horizons)
    results = {}
    for spec in specs:
        labels = label_bubble_changes(dataset.bar_end_epoch, basis, spec, closed_cutoff=cutoff)
        results[spec.name] = evaluate_direct_transitions(
            origins, labels.maturity_epoch, labels.change_bps, basis, matrix, spec,
            threads=threads, horizon_count=len(specs), forward_start=forward_start,
        )
    return {
        "schema_version": DIRECTION_REPORT_SCHEMA, "controlled_inputs": bool(controlled),
        "market_inputs": ["offers", "quotes"],
        "reference_policy": BUBBLE_REFERENCE_POLICY, "data_cutoff_epoch": cutoff,
        "candidate_columns": len(candidates.columns) + len(CONTROL_COLUMNS),
        "closed_bars": len(origins), "offer_records": len(replay.offers), "quote_records": len(replay.external_quotes),
        "horizons": results, "elapsed_seconds": perf_counter() - start,
    }
