"""Chronological nonlinear search and validation of market patterns."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping, Sequence

import lightgbm as lgb
import numpy as np
from sklearn.linear_model import Ridge

from core.market_intelligence.private_gold_bubble_transitions import (
    TRANSITIONS,
    TransitionForecast,
    brier_rows,
    distribution_losses,
    forecast_transitions,
    transition_classes,
)
from core.market_intelligence.private_gold_research_core import (
    HorizonSpec,
    bootstrap_mean_ci,
    day_blocks,
    expanding_folds,
    nonoverlapping_label_windows,
    tehran_day_index,
)


MIN_FIT_ROWS = 120
MIN_CALIBRATION_ROWS = 45
MIN_PATTERN_ROWS = 25
MIN_EVIDENCE_BLOCKS = 6
MAX_RULES = 24
MAX_RULE_DEPTH = 3
MAX_FLOAT32 = float(np.finfo(np.float32).max)
DISTRIBUTION_METRICS = ("transition", "sign", "interval")
DISTRIBUTION_MODELS = ("conditional_shape", "past_state", "bubble_controls", "nonlinear_location")
DISTRIBUTION_RULES_PER_METRIC = 6


@dataclass(frozen=True, slots=True, order=True)
class Condition:
    column: int
    threshold: float
    above: bool

    def matches(self, values: np.ndarray) -> np.ndarray:
        column = values[:, self.column]
        return column > self.threshold if self.above else column <= self.threshold


@dataclass(frozen=True, slots=True)
class Pattern:
    conditions: tuple[Condition, ...]
    adjustment: float
    training_rows: int
    screening_rows: int


@dataclass(frozen=True, slots=True)
class DistributionPattern:
    conditions: tuple[Condition, ...]
    training_rows: int
    screening_rows: int
    screened_for: str


def _active(values: np.ndarray, conditions: tuple[Condition, ...]) -> np.ndarray:
    return np.logical_and.reduce([condition.matches(values) for condition in conditions])


def _tree_paths(node: dict[str, Any], columns: np.ndarray, path: tuple[Condition, ...] = ()):
    if path:
        yield path
    if len(path) >= MAX_RULE_DEPTH or "split_feature" not in node:
        return
    column = int(columns[node["split_feature"]])
    threshold = float(node["threshold"])
    if not -MAX_FLOAT32 <= threshold <= MAX_FLOAT32:
        return
    yield from _tree_paths(node["left_child"], columns, (*path, Condition(column, threshold, False)))
    yield from _tree_paths(node["right_child"], columns, (*path, Condition(column, threshold, True)))


def _candidate_paths(models: Sequence[lgb.LGBMRegressor], columns: np.ndarray) -> set[tuple[Condition, ...]]:
    return {
        tuple(sorted(path))
        for model in models
        for tree in model.booster_.dump_model()["tree_info"]
        for path in _tree_paths(tree["tree_structure"], columns)
    }


def _freeze_patterns(
    model: lgb.LGBMRegressor, columns: np.ndarray,
    matrix: np.ndarray, residuals: np.ndarray,
    screening: np.ndarray, screening_residuals: np.ndarray,
) -> tuple[list[Pattern], int]:
    paths = _candidate_paths((model,), columns)
    masks: set[tuple[bytes, bytes]] = set()
    ranked: list[tuple[float, Pattern, np.ndarray]] = []
    min_rows = max(MIN_PATTERN_ROWS, len(residuals) // 100)
    for path in sorted(paths, key=lambda rule: (len(rule), rule)):
        if all(condition.column < 2 for condition in path):
            continue
        active = _active(matrix, path)
        count = int(active.sum())
        if not min_rows <= count <= len(residuals) * 0.7:
            continue
        detail = residuals[active]
        adjustment = float(np.median(detail) * count / (count + MIN_PATTERN_ROWS))
        gain = np.mean(np.abs(detail) - np.abs(detail - adjustment))
        screening_rows = _active(screening, path)
        screening_count = int(screening_rows.sum())
        if gain <= 0 or screening_count < max(10, screening.shape[0] // 100):
            continue
        signature = (np.packbits(active).tobytes(), np.packbits(screening_rows).tobytes())
        if signature in masks:
            continue
        masks.add(signature)
        screen_error = screening_residuals[screening_rows]
        screen_gain = np.mean(np.abs(screen_error) - np.abs(screen_error - adjustment))
        if screen_gain > 0:
            score = min(gain * np.sqrt(count), screen_gain * np.sqrt(screening_count))
            ranked.append((float(score), Pattern(path, adjustment, count, screening_count), screening_rows))
    ranked.sort(key=lambda entry: entry[0], reverse=True)
    chosen: list[Pattern] = []
    chosen_masks: list[np.ndarray] = []
    for _, pattern, mask in ranked:
        if any((mask & old).sum() >= 0.9 * (mask | old).sum() for old in chosen_masks):
            continue
        chosen.append(pattern)
        chosen_masks.append(mask)
        if len(chosen) == MAX_RULES:
            break
    return chosen, len(paths)


def _freeze_distribution_patterns(
    models: Sequence[lgb.LGBMRegressor], columns: np.ndarray,
    fit: np.ndarray, fit_change: np.ndarray, screening: np.ndarray, screen_change: np.ndarray,
) -> tuple[list[DistributionPattern], int]:
    """Select direction and interval rules on an earlier screening slice."""

    paths = _candidate_paths(models, columns)
    basis = screening[:, 0]
    prior = forecast_transitions(basis, np.zeros(basis.size), fit[:, 0], fit_change)
    comparator = distribution_losses(prior, basis, screen_change)
    choices: list[tuple[float, int, tuple[Condition, ...], np.ndarray, int]] = []
    signatures: set[tuple[bytes, bytes]] = set()
    for path in sorted(paths, key=lambda rule: (len(rule), rule)):
        if all(condition.column < 2 for condition in path):
            continue
        train_mask, screen_mask = _active(fit, path), _active(screening, path)
        train_count, screen_count = int(train_mask.sum()), int(screen_mask.sum())
        if not 35 <= train_count <= 0.8 * fit_change.size or screen_count < 15:
            continue
        signature = np.packbits(train_mask).tobytes(), np.packbits(screen_mask).tobytes()
        if signature in signatures:
            continue
        signatures.add(signature)
        start = basis[screen_mask]
        conditional = forecast_transitions(
            start, np.zeros(start.size), fit[train_mask, 0], fit_change[train_mask],
        )
        gain = comparator[screen_mask] - distribution_losses(conditional, start, screen_change[screen_mask])
        for column, score in enumerate(gain.mean(axis=0) * np.sqrt(screen_count)):
            if score > 0:
                choices.append((float(score), column, path, screen_mask, train_count))
    selected: list[DistributionPattern] = []
    selected_masks: list[np.ndarray] = []
    for column, metric in enumerate(DISTRIBUTION_METRICS):
        ranked = sorted((entry for entry in choices if entry[1] == column), key=lambda entry: entry[0], reverse=True)
        retained = 0
        for _, _, path, mask, train_count in ranked:
            if any((mask & old).sum() >= 0.9 * (mask | old).sum() for old in selected_masks):
                continue
            selected.append(DistributionPattern(path, train_count, int(mask.sum()), metric))
            selected_masks.append(mask)
            retained += 1
            if retained == DISTRIBUTION_RULES_PER_METRIC:
                break
    return selected, len(paths)


def _tree_parameters(rows: int, threads: int) -> dict[str, Any]:
    return {
        "learning_rate": 0.055, "num_leaves": 14, "max_depth": 5,
        "min_child_samples": max(24, rows // 150), "colsample_bytree": 0.7,
        "subsample": 0.85, "subsample_freq": 1, "reg_lambda": 1.5, "max_bin": 95,
        "n_jobs": threads, "random_state": 27, "deterministic": True,
        "force_col_wise": True, "verbosity": -1,
    }


def _shape_forecast(
    start: np.ndarray, points: np.ndarray, calibration_basis: np.ndarray, calibration_target: np.ndarray,
    train: np.ndarray, training_residuals: np.ndarray, later: np.ndarray, threads: int,
) -> tuple[TransitionForecast, tuple[lgb.LGBMRegressor, ...]]:
    models = tuple(
        lgb.LGBMRegressor(
            objective="quantile", alpha=quantile, n_estimators=72, **_tree_parameters(train.shape[0], threads),
        ).fit(train, training_residuals)
        for quantile in (0.1, 0.9)
    )
    q10, q90 = (model.booster_.predict(later, num_threads=threads) for model in models)
    span = max(4.0, float(np.quantile(np.abs(training_residuals), 0.8)))
    lower, upper = [np.clip(value, span / 4, span * 4) for value in (-q10, q90)]
    n = calibration_target.size
    residuals = calibration_target - points[:n]
    standardized = residuals / np.where(residuals < 0, lower[:n], upper[:n])
    return forecast_transitions(
        start, points[n:], calibration_basis, standardized, scales=(lower[n:], upper[n:]),
    ), models


def _usable_columns(values: np.ndarray) -> np.ndarray:
    finite = np.isfinite(values)
    lower = np.min(values, axis=0, where=finite, initial=np.inf)
    upper = np.max(values, axis=0, where=finite, initial=-np.inf)
    supported = finite.sum(axis=0) >= max(MIN_PATTERN_ROWS, values.shape[0] // 20)
    return np.flatnonzero(supported & (lower < upper))


def _control_predictions(
    controls: np.ndarray, train: np.ndarray, rows: np.ndarray, fit_y: np.ndarray,
) -> np.ndarray:
    train_values = controls[train]
    median = np.zeros(train_values.shape[1])
    present = np.isfinite(train_values).any(axis=0)
    median[present] = np.nanmedian(train_values[:, present], axis=0)
    fit = np.where(np.isfinite(train_values), train_values, median)
    location, scale = fit.mean(axis=0), fit.std(axis=0)
    scale[scale == 0] = 1.0
    model = Ridge(alpha=max(1.0, 0.02 * train.size))
    model.fit((fit - location) / scale, fit_y)
    X = np.where(np.isfinite(controls[rows]), controls[rows], median)
    return model.predict((X - location) / scale)


def _block_evidence(
    origins: np.ndarray, maturities: np.ndarray, fold_ids: np.ndarray, gains: np.ndarray,
    spec: HorizonSpec, level: float,
) -> dict[str, Any]:
    span = max(1, (2 * spec.maturity_seconds + 86_399) // 86_400)
    groups = np.asarray([tehran_day_index(t) // span for t in origins], dtype=int)
    ends = np.asarray([tehran_day_index(t) // span for t in maturities], dtype=int)
    complete = np.flatnonzero(groups == ends)
    blocks = day_blocks(groups[complete])
    block_values = [float(gains[complete[list(block)]].mean()) for block in blocks]
    positive_folds = sum(
        float(gains[fold_ids == fold].mean()) > 0 for fold in np.unique(fold_ids)
    )
    interval = None
    if len(block_values) >= MIN_EVIDENCE_BLOCKS:
        interval = bootstrap_mean_ci(block_values, level=level, resamples=8_000)
    supported = interval is not None and interval[0] > 0 and positive_folds >= 2
    return {
        "gain": float(np.mean(block_values)) if block_values else float(gains.mean()),
        "simultaneous_interval": interval, "positive_folds": positive_folds,
        "blocks": len(blocks), "supported": supported,
    }


def _describe_conditions(
    conditions: tuple[Condition, ...], names: Sequence[str], labels: Mapping[str, str],
) -> list[dict[str, Any]]:
    return [
        {"feature": names[term.column], "label_fa": labels[names[term.column]],
         "operator": ">" if term.above else "<=", "threshold": term.threshold}
        for term in conditions
    ]


def _score_summary(losses: np.ndarray) -> dict[str, dict[str, float]]:
    return {
        model: {metric: float(values[:, index].mean()) for index, metric in enumerate(DISTRIBUTION_METRICS)}
        for model, values in zip(DISTRIBUTION_MODELS, losses)
    }


def _distribution_report(
    losses: np.ndarray, all_rows: np.ndarray, ids: np.ndarray,
    origins: np.ndarray, maturity: np.ndarray, target: np.ndarray, basis: np.ndarray,
    rules: Sequence[DistributionPattern], rule_outcomes: Sequence[list[tuple[np.ndarray, np.ndarray, int]]],
    names: Sequence[str], labels: Mapping[str, str], spec: HorizonSpec,
    horizon_count: int, proposed: int, regimes: Mapping[str, np.ndarray],
    forward_start: int | None,
) -> dict[str, Any]:
    windows = list(zip(origins[all_rows], maturity[all_rows]))
    level = 1.0 - 0.05 / (len(DISTRIBUTION_METRICS) * (len(DISTRIBUTION_MODELS) - 1) * horizon_count)
    comparisons = {}
    for model, prior in zip(DISTRIBUTION_MODELS[1:], losses[1:]):
        difference = prior - losses[0]
        comparisons[model] = {
            metric: _block_evidence(origins[all_rows], maturity[all_rows], ids, difference[:, index], spec, level)
            for index, metric in enumerate(DISTRIBUTION_METRICS)
        }
    data: dict[str, Any] = {
        "status": "EVIDENCE_ESTIMATED" if comparisons["past_state"]["transition"]["blocks"] >= MIN_EVIDENCE_BLOCKS
        else "INSUFFICIENT_BLOCKS",
        "holdout_rows": int(all_rows.size), "nonoverlapping_windows": nonoverlapping_label_windows(windows),
        "scores": _score_summary(losses), "comparisons": comparisons,
        "regimes": {}, "proposed_rules": proposed, "tested_rules": len(rules), "rules": [],
    }
    for label, mask in regimes.items():
        selected = mask[all_rows]
        rows = all_rows[selected]
        if rows.size:
            data["regimes"][label] = {
                "rows": int(rows.size),
                "windows": nonoverlapping_label_windows(list(zip(origins[rows], maturity[rows]))),
                "observed_median_absolute_change_bps": float(np.median(np.abs(target[rows]))),
                "scores": _score_summary(losses[:, selected]),
            }
    if forward_start is not None:
        selected = origins[all_rows] >= forward_start
        rows = all_rows[selected]
        data["forward"] = {
            "start_epoch": forward_start, "rows": int(rows.size),
            "windows": nonoverlapping_label_windows(list(zip(origins[rows], maturity[rows]))),
            "scores": _score_summary(losses[:, selected]) if rows.size else {},
        }
    rule_level = 1.0 - 0.05 / (len(DISTRIBUTION_METRICS) * max(1, len(rules) * horizon_count))
    for rule, evaluations in zip(rules, rule_outcomes):
        rows = np.concatenate([entry[0] for entry in evaluations]) if evaluations else np.empty(0, dtype=int)
        evidence = {}
        if rows.size >= MIN_PATTERN_ROWS:
            scopes = np.concatenate([np.full(len(entry[0]), entry[2]) for entry in evaluations])
            gains = np.concatenate([entry[1] for entry in evaluations])
            evidence = {
                metric: _block_evidence(origins[rows], maturity[rows], scopes, gains[:, index], spec, rule_level)
                for index, metric in enumerate(DISTRIBUTION_METRICS)
            }
        data["rules"].append({
            "conditions": _describe_conditions(rule.conditions, names, labels),
            "screened_for": rule.screened_for, "training_rows": rule.training_rows,
            "screening_rows": rule.screening_rows, "holdout_rows": int(rows.size),
            "nonoverlapping_windows": nonoverlapping_label_windows(list(zip(origins[rows], maturity[rows]))),
            "observed_median_change_bps": float(np.median(target[rows])) if rows.size else None,
            "observed_final_positive_share": float(np.mean(basis[rows] + target[rows] > 0)) if rows.size else None,
            "observed_median_absolute_change_bps": float(np.median(np.abs(target[rows]))) if rows.size else None,
            **evidence,
        })
    data["rules"].sort(
        key=lambda rule: (
            any(rule.get(metric, {}).get("supported", False) for metric in DISTRIBUTION_METRICS),
            rule["nonoverlapping_windows"],
        ),
        reverse=True,
    )
    return data


def discover_patterns(
    origins: np.ndarray, maturity: np.ndarray, target: np.ndarray, matrix: np.ndarray,
    names: Sequence[str], labels: dict[str, str], spec: HorizonSpec,
    *, folds: int, min_train: int, min_evaluation: int, horizon_count: int,
    threads: int, regimes: Mapping[str, np.ndarray] | None = None,
    forward_start: int | None = None,
) -> dict[str, Any]:
    """Learn a nonlinear model and freeze rules before their first holdout."""

    splits = expanding_folds(
        origins, maturity, target, min_fit_rows=min_train,
        min_eval_rows=min_evaluation, max_folds=folds,
    )
    result: dict[str, Any] = {
        "status": "INSUFFICIENT_HOLDOUT", "rules": [], "folds": [],
        "generated_columns": len(names), "proposed_rules": 0, "tested_rules": 0,
        "distribution": {"status": "INSUFFICIENT_HOLDOUT", "tested_rules": 0, "rules": []},
    }
    controls = matrix[:, :2]
    rules: list[Pattern] = []
    latest_screen_maturity = None
    scored: list[np.ndarray] = []
    fold_ids: list[np.ndarray] = []
    model_losses: list[np.ndarray] = []
    comparator_losses: list[np.ndarray] = []
    rule_outcomes: list[list[tuple[np.ndarray, np.ndarray, np.ndarray, int]]] = []
    distribution_scores: list[np.ndarray] = []
    distribution_rules: list[DistributionPattern] = []
    distribution_outcomes: list[list[tuple[np.ndarray, np.ndarray, int]]] = []
    proposed_distribution = 0
    for fold_id, split in enumerate(splits):
        fit = np.asarray(split.fit_rows)
        holdout = np.asarray(split.eval_rows)
        calibration_size = max(MIN_CALIBRATION_ROWS, fit.size // 4)
        calibration = fit[-calibration_size:]
        train = fit[maturity[fit] < origins[calibration[0]]]
        if train.size < MIN_FIT_ROWS:
            continue
        columns = _usable_columns(matrix[train])
        if not columns.size:
            continue

        lower, upper = np.quantile(target[train], [0.01, 0.99])
        fit_y = np.clip(target[train], lower, upper)
        baseline = _control_predictions(
            controls, train, np.concatenate((train, calibration, holdout)), fit_y,
        )
        training_residuals = fit_y - baseline[:train.size]
        train_inputs = matrix[np.ix_(train, columns)]
        later_inputs = matrix[np.ix_(np.concatenate((calibration, holdout)), columns)]
        model = lgb.LGBMRegressor(
            objective="regression_l1", n_estimators=96, **_tree_parameters(train.size, threads),
        )
        model.fit(train_inputs, training_residuals)
        points = baseline[train.size:]
        correction = model.booster_.predict(later_inputs, num_threads=threads)
        prediction = points + correction
        start = controls[holdout, 0]
        realized = target[holdout]
        actual = transition_classes(start, realized)
        base_residuals = target[calibration] - points[:calibration_size]
        base = forecast_transitions(start, points[calibration_size:], controls[calibration, 0], base_residuals)
        full = forecast_transitions(
            start, prediction[calibration_size:], controls[calibration, 0],
            target[calibration] - prediction[:calibration_size],
        )
        past = forecast_transitions(start, np.zeros(start.size), controls[fit, 0], target[fit])
        shape, shape_models = _shape_forecast(
            start, points, controls[calibration, 0], target[calibration],
            train_inputs, training_residuals, later_inputs, threads,
        )
        shape_losses = np.stack([distribution_losses(item, start, realized) for item in (shape, past, base, full)])
        distribution_scores.append(shape_losses)
        base_loss = np.abs(base.median_change_bps - realized)
        base_brier = brier_rows(base.probabilities, actual)
        model_losses.append(np.column_stack((
            np.abs(full.median_change_bps - realized), brier_rows(full.probabilities, actual),
        )))
        comparator_losses.append(np.column_stack((
            base_loss, base_brier, np.abs(past.median_change_bps - realized),
            brier_rows(past.probabilities, actual), np.abs(realized),
        )))
        calibration_values = matrix[calibration]
        if latest_screen_maturity is None:
            latest_screen_maturity = int(maturity[calibration].max())
            rules, result["proposed_rules"] = _freeze_patterns(
                model, columns, matrix[train], training_residuals, calibration_values, base_residuals,
            )
            rule_outcomes = [[] for _ in rules]
            distribution_rules, proposed_distribution = _freeze_distribution_patterns(
                shape_models, columns, matrix[train], target[train], calibration_values, target[calibration],
            )
            distribution_outcomes = [[] for _ in distribution_rules]

        holdout_values = matrix[holdout]
        for rule, evaluations in zip(rules, rule_outcomes):
            active = _active(holdout_values, rule.conditions)
            if not active.any():
                continue
            calib_active = _active(calibration_values, rule.conditions)
            use_matched_shape = int(calib_active.sum()) >= 35
            residual_rows = calib_active if use_matched_shape else slice(None)
            shift = 0.0 if use_matched_shape else rule.adjustment
            adjusted = forecast_transitions(
                start[active], points[calibration_size:][active] + shift,
                controls[calibration, 0][residual_rows], base_residuals[residual_rows],
            )
            mae_gain = base_loss[active] - np.abs(adjusted.median_change_bps - realized[active])
            probability_gain = base_brier[active] - brier_rows(adjusted.probabilities, actual[active])
            evaluations.append((holdout[active], mae_gain, probability_gain, fold_id))
        for rule, evaluations in zip(distribution_rules, distribution_outcomes):
            active = _active(holdout_values, rule.conditions)
            if not active.any():
                continue
            matching = fit[_active(matrix, rule.conditions)[fit]]
            if matching.size < 35:
                continue
            filtered_start = start[active]
            conditional = forecast_transitions(
                filtered_start, np.zeros(filtered_start.size), controls[matching, 0], target[matching],
            )
            gains = shape_losses[1, active] - distribution_losses(conditional, filtered_start, realized[active])
            evaluations.append((holdout[active], gains, fold_id))

        scored.append(holdout)
        fold_ids.append(np.full(holdout.size, fold_id))
        result["folds"].append({
            "fit_rows": int(train.size), "calibration_rows": int(calibration.size),
            "holdout_rows": int(holdout.size), "model_columns": int(columns.size),
            "latest_fit_maturity_epoch": int(maturity[train].max()),
            "first_calibration_epoch": int(origins[calibration[0]]),
            "latest_calibration_maturity_epoch": int(maturity[calibration].max()),
            "first_holdout_epoch": int(origins[holdout[0]]),
        })
    if not scored:
        return result

    all_rows = np.concatenate(scored)
    ids = np.concatenate(fold_ids)
    full_mae, full_brier = np.concatenate(model_losses).T
    base_mae, base_brier, past_mae, past_brier, unchanged_mae = np.concatenate(comparator_losses).T
    level = 1.0 - 0.05 / (5 * max(1, horizon_count))
    models = {
        "mae_against_bubble_controls": base_mae - full_mae,
        "mae_against_past_state": past_mae - full_mae,
        "mae_against_unchanged": unchanged_mae - full_mae,
        "brier_against_bubble_controls": base_brier - full_brier,
        "brier_against_past_state": past_brier - full_brier,
    }
    comparisons = {
        key: _block_evidence(origins[all_rows], maturity[all_rows], ids, gain, spec, level)
        for key, gain in models.items()
    }
    result.update({
        "status": "EVIDENCE_ESTIMATED" if comparisons["mae_against_past_state"]["blocks"] >= MIN_EVIDENCE_BLOCKS
        else "INSUFFICIENT_BLOCKS",
        "rule_discovery_latest_label_maturity_epoch": latest_screen_maturity, "holdout_rows": int(all_rows.size),
        "tested_rules": len(rules), "comparisons": comparisons,
        "mae_bps": float(full_mae.mean()), "past_state_mae_bps": float(past_mae.mean()),
        "brier": float(full_brier.mean()), "past_state_brier": float(past_brier.mean()),
    })
    result["distribution"] = _distribution_report(
        np.concatenate(distribution_scores, axis=1), all_rows, ids, origins, maturity, target,
        controls[:, 0], distribution_rules, distribution_outcomes, names, labels, spec, horizon_count,
        proposed_distribution, regimes or {}, forward_start,
    )
    rule_level = 1.0 - 0.05 / (2 * max(1, len(rules) * horizon_count))
    for rule, evaluations in zip(rules, rule_outcomes):
        rows = np.concatenate([entry[0] for entry in evaluations]) if evaluations else np.empty(0, dtype=int)
        evidence: dict[str, Any] = {}
        if rows.size >= MIN_PATTERN_ROWS:
            ids = np.concatenate([np.full(len(entry[0]), entry[3]) for entry in evaluations])
            for metric, index in (("amount", 1), ("transition", 2)):
                losses = np.concatenate([entry[index] for entry in evaluations])
                evidence[metric] = _block_evidence(origins[rows], maturity[rows], ids, losses, spec, rule_level)
        counts = np.bincount(
            transition_classes(controls[rows, 0], target[rows]), minlength=len(TRANSITIONS),
        )
        result["rules"].append({
            "conditions": _describe_conditions(rule.conditions, names, labels),
            "training_rows": rule.training_rows, "screening_rows": rule.screening_rows, "holdout_rows": int(rows.size),
            "nonoverlapping_windows": nonoverlapping_label_windows(list(zip(origins[rows], maturity[rows]))),
            "estimated_adjustment_bps": rule.adjustment,
            "observed_median_change_bps": float(np.median(target[rows])) if rows.size else None,
            "observed_transition_rates": {
                name: float(count / rows.size) for name, count in zip(TRANSITIONS, counts)
            } if rows.size else {},
            **evidence,
        })
    result["rules"].sort(
        key=lambda rule: (
            any(rule.get(key, {}).get("supported", False) for key in ("amount", "transition")),
            rule["holdout_rows"],
        ),
        reverse=True,
    )
    return result
