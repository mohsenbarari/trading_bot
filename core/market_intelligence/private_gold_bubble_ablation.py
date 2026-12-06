"""Stepwise feature-family ablation for changes in the melted-gold premium.

The offer-only discovery run injects thousands of mechanically generated
columns into one model.  This module isolates *one family at a time* on the exact
same purged folds as the direct benchmark, and adds a train-only collinearity
prune so a family is judged by information and not by redundancy.
"""

from __future__ import annotations

from pathlib import Path
from time import perf_counter
from typing import Any, Mapping, Sequence

import lightgbm as lgb
import numpy as np

from core.market_intelligence.private_gold_bubble_direct import (
    _calibration_weight,
    _constrain_probabilities,
    _event_scores,
    _joint_from_forecast,
    _scores,
    joint_outcomes,
)
from core.market_intelligence.private_gold_bubble_discovery import (
    MIN_CALIBRATION_ROWS,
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
from core.market_intelligence.private_gold_bubble_transitions import (
    distribution_losses,
    forecast_transitions,
)
from core.market_intelligence.private_gold_factor_features import BPS
from core.market_intelligence.private_gold_research_core import (
    expanding_folds,
    nonoverlapping_label_windows,
    resolve_horizons,
)
from core.market_intelligence.private_gold_research_inputs import MarketReplay


ABLATION_REPORT_SCHEMA = "private-gold-bubble-ablation-v1"
ABLATION_REPORT_FILENAME = ABLATION_REPORT_SCHEMA + ".json"
FEATURE_FAMILIES: tuple[str, ...] = (
    "BUBBLE_STATE_CONTROLS",
    "QUOTE_SPREADS_AND_RETURNS",
    "QUOTE_EVENTS_TIMING",
    "BOOK_FLOW_AND_AGE",
    "BOOK_SPREADS",
    "BOOK_PRICE_DIGITS",
    "BOOK_SEQUENCES",
    "CALENDAR_AND_SESSION",
)
MIN_EVAL_ROWS = 24
MAX_FOLDS = 3
DEFAULT_HORIZONS: tuple[str, ...] = ("15m", "2h", "24h", "7d")
QUOTE_TOKENS = (
    "_spread", "_ret_", "_carry_", "_age_s", "herat_reference_is_today", "union_to_parity",
)


def classify_bubble_feature_family(name: str) -> str:
    """Group every candidate column into exactly one auditable family."""

    if name in ("bubble_level_bps", "bubble_vs_recent_center_bps"):
        return "BUBBLE_STATE_CONTROLS"
    if "__vs__" in name:
        return "BOOK_SPREADS"
    if "__then__" in name:
        return "BOOK_SEQUENCES"
    if "__digit_" in name:
        return "BOOK_PRICE_DIGITS"
    if "__quote_" in name:
        return "QUOTE_EVENTS_TIMING"
    if "__" in name:
        return "BOOK_FLOW_AND_AGE"
    if any(token in name for token in QUOTE_TOKENS):
        return "QUOTE_SPREADS_AND_RETURNS"
    return "CALENDAR_AND_SESSION"


def _family_indexes(feature_names: Sequence[str]) -> dict[str, np.ndarray]:
    grouped: dict[str, list[int]] = {family: [] for family in FEATURE_FAMILIES}
    for index, name in enumerate(feature_names):
        grouped[classify_bubble_feature_family(str(name))].append(index)
    return {
        family: np.asarray(indexes, dtype=int)
        for family, indexes in grouped.items()
    }


def _column_spread(values: np.ndarray, finite: np.ndarray) -> np.ndarray:
    """Population standard deviation per column without NaN-slice warnings."""

    counts = finite.sum(axis=0)
    present = counts > 0
    filled = np.where(finite, values, 0.0)
    means = np.divide(
        filled.sum(axis=0), counts, out=np.zeros(values.shape[1]), where=present
    )
    deviations = np.where(finite, values - means, 0.0)
    variance = np.divide(
        np.square(deviations).sum(axis=0), counts,
        out=np.zeros(values.shape[1]), where=present,
    )
    spread = np.sqrt(variance)
    return np.where(present, spread, np.nan)


def _valid_columns(train_matrix: np.ndarray, columns: np.ndarray) -> np.ndarray:
    """Keep columns with real train-side variance and enough finite values."""

    candidates = np.asarray(columns, dtype=int).ravel()
    if not candidates.size:
        return candidates
    values = np.asarray(train_matrix[:, candidates], dtype=float)
    finite = np.isfinite(values)
    spread = _column_spread(values, finite)
    keep = np.isfinite(spread) & (spread > 1e-12) & (finite.mean(axis=0) >= 0.05)
    return candidates[keep]


def prune_collinear_columns(
    train_matrix: np.ndarray,
    *,
    candidate_columns: np.ndarray,
    protected_columns: Sequence[int] = (),
    max_corr: float = 0.95,
    min_finite_share: float = 0.05,
) -> np.ndarray:
    """Greedily drop redundant columns using **train** statistics only.

    One ``X.T @ X`` product replaces thousands of pairwise Python loops;
    protected controls are ordered first and are never removed.
    """

    candidates = np.unique(np.asarray(candidate_columns, dtype=int).ravel())
    matrix = np.asarray(train_matrix, dtype=float)
    if not candidates.size or not matrix.size:
        return np.empty(0, dtype=int)
    values = np.asarray(matrix[:, candidates], dtype=float)
    finite = np.isfinite(values)
    share = finite.mean(axis=0)
    spread = _column_spread(values, finite)
    keep = np.isfinite(spread) & (spread > 1e-12) & (share >= float(min_finite_share))
    candidates = candidates[keep]
    values = values[:, keep]
    finite = finite[:, keep]
    if not candidates.size:
        return np.empty(0, dtype=int)

    median = np.nanmedian(values, axis=0)
    median = np.where(np.isfinite(median), median, 0.0)
    filled = np.where(finite, values, median)
    filled -= filled.mean(axis=0)
    norms = np.sqrt(np.square(filled).sum(axis=0))
    norms[norms <= 0] = 1.0
    normalized = filled / norms

    protected = np.intersect1d(np.asarray(protected_columns, dtype=int).ravel(), candidates)
    is_protected = np.isin(candidates, protected)
    finite_count = finite.sum(axis=0)
    order = np.lexsort((candidates, -finite_count, ~is_protected))
    correlation = normalized.T @ normalized

    kept: list[int] = []
    for index in order:
        position = int(index)
        if is_protected[position] or not kept:
            kept.append(position)
            continue
        if np.max(np.abs(correlation[position, kept])) <= float(max_corr):
            kept.append(position)
    return candidates[np.sort(np.asarray(kept, dtype=int))]


def _variant_columns(
    matrix: np.ndarray, train: np.ndarray, families: Mapping[str, np.ndarray], max_corr: float,
) -> dict[str, np.ndarray]:
    """Build every benchmarked configuration from train-side statistics only."""

    train_matrix = matrix[train]
    usable = _usable_columns(train_matrix)
    controls = families["BUBBLE_STATE_CONTROLS"]
    controls = controls[controls < matrix.shape[1]]
    baseline = _valid_columns(train_matrix, controls)
    if not baseline.size:
        baseline = usable
    if not baseline.size:
        baseline = np.arange(min(2, matrix.shape[1]), dtype=int)
    specs: dict[str, np.ndarray] = {"controls_only": baseline}
    for family in FEATURE_FAMILIES[1:]:
        members = families[family]
        members = members[members < matrix.shape[1]]
        if not members.size:
            continue
        pool = np.union1d(controls, members)
        pruned = prune_collinear_columns(
            train_matrix, candidate_columns=pool, protected_columns=controls, max_corr=max_corr,
        )
        specs[f"controls_plus_{family}"] = pruned if pruned.size else baseline
    if usable.size:
        pruned_all = prune_collinear_columns(
            train_matrix, candidate_columns=usable, protected_columns=controls, max_corr=max_corr,
        )
        specs["pruned_all"] = pruned_all if pruned_all.size else baseline
        specs["full_all"] = usable
    return specs


def _mean(values: np.ndarray) -> float:
    """Mean of the finite entries; strict JSON never receives NaN."""

    array = np.asarray(values, dtype=float)
    finite = array[np.isfinite(array)]
    return float(finite.mean()) if finite.size else 0.0


def _evaluate_horizon_ablation(
    origins: np.ndarray,
    basis: np.ndarray,
    matrix: np.ndarray,
    feature_names: Sequence[str],
    target: np.ndarray,
    maturity: np.ndarray,
    spec: Any,
    *,
    threads: int,
    max_corr: float,
    forward_start: int | None,
    horizon_count: int,
) -> dict[str, Any]:
    """Score every feature family on the identical label-purged holdout rows."""

    folds = expanding_folds(
        origins, maturity, target,
        min_fit_rows=MIN_FIT_ROWS, min_eval_rows=MIN_EVAL_ROWS, max_folds=MAX_FOLDS,
    )
    families = _family_indexes(feature_names)
    controls = families["BUBBLE_STATE_CONTROLS"]
    controls = controls[controls < matrix.shape[1]]
    result: dict[str, Any] = {
        "status": "INSUFFICIENT_HOLDOUT",
        "nominal_seconds": spec.seconds,
        "tolerance_seconds": spec.tolerance_seconds,
        "folds": [],
        "holdout_rows": 0,
        "nonoverlapping_windows": 0,
        "family_columns": {family: int(indexes.size) for family, indexes in families.items()},
        "configurations": {},
        "summary": {},
    }
    if not folds:
        return result

    collected: dict[str, dict[str, list[np.ndarray]]] = {}
    rows_list: list[np.ndarray] = []
    fold_list: list[np.ndarray] = []
    truth_list: list[np.ndarray] = []
    past_losses: list[np.ndarray] = []
    past_maes: list[np.ndarray] = []
    past_joints: list[np.ndarray] = []

    for fold in folds:
        fit = np.asarray(fold.fit_rows)
        holdout = np.asarray(fold.eval_rows)
        calibration_size = max(MIN_CALIBRATION_ROWS, fit.size // 4)
        calibration = fit[-calibration_size:]
        train = fit[maturity[fit] < origins[calibration[0]]]
        if train.size < MIN_FIT_ROWS:
            continue
        variants = _variant_columns(matrix, train, families, max_corr)
        if not variants:
            continue
        later = np.concatenate((calibration, holdout))
        train_classes = joint_outcomes(basis[train], target[train])
        cal_truth = joint_outcomes(basis[calibration], target[calibration])
        truth = joint_outcomes(basis[holdout], target[holdout])
        previous = forecast_transitions(
            basis[holdout], np.zeros(holdout.size), basis[fit], target[fit]
        )
        previous_joint = _joint_from_forecast(basis[holdout], previous)
        cal_prior = _joint_from_forecast(basis[calibration], forecast_transitions(
            basis[calibration], np.zeros(calibration_size), basis[train], target[train],
        ))
        prior = np.concatenate((cal_prior, previous_joint))
        q01, q99 = np.quantile(target[train], [0.01, 0.99])
        train_y = np.clip(target[train], q01, q99)
        control_values = (
            matrix[:, controls] if controls.size else matrix[:, : min(2, matrix.shape[1])]
        )
        points = _control_predictions(
            control_values, train, np.concatenate((train, later)), train_y
        )
        num_classes = int(np.unique(train_classes).size)
        for name, columns in variants.items():
            columns = columns[columns < matrix.shape[1]]
            if not columns.size:
                continue
            train_input = matrix[np.ix_(train, columns)]
            later_input = matrix[np.ix_(later, columns)]
            if num_classes >= 2:
                classifier = lgb.LGBMClassifier(
                    objective="multiclass", num_class=num_classes, n_estimators=48,
                    **_tree_parameters(train.size, threads),
                ).fit(train_input, train_classes)
                raw = classifier.booster_.predict(later_input, num_threads=threads)
                direct = _constrain_probabilities(
                    raw, classifier.classes_, basis[later], prior
                )
            else:
                direct = prior.copy()
            weight = _calibration_weight(
                cal_prior, direct[:calibration_size], cal_truth
            )
            direct_hold = direct[calibration_size:]
            blended = (1 - weight) * previous_joint + weight * direct_hold
            shape, _ = _shape_forecast(
                basis[holdout], points[train.size:], basis[calibration], target[calibration],
                train_input, train_y - points[:train.size], later_input, threads,
            )
            store = collected.setdefault(
                name,
                {
                    "direct_loss": [], "raw_loss": [], "shape_loss": [], "shape_mae": [],
                    "direct_joint": [], "shape_joint": [], "columns": [], "weight": [],
                },
            )
            store["direct_loss"].append(_scores(blended, truth))
            store["raw_loss"].append(_scores(direct_hold, truth)[:, 0])
            store["shape_loss"].append(
                distribution_losses(shape, basis[holdout], target[holdout])
            )
            store["shape_mae"].append(np.abs(shape.median_change_bps - target[holdout]))
            store["direct_joint"].append(blended)
            store["shape_joint"].append(_joint_from_forecast(basis[holdout], shape))
            store["columns"].append(int(columns.size))
            store["weight"].append(float(weight))
        rows_list.append(holdout)
        fold_list.append(np.full(holdout.size, fold.index))
        truth_list.append(truth)
        past_losses.append(distribution_losses(previous, basis[holdout], target[holdout]))
        past_maes.append(np.abs(previous.median_change_bps - target[holdout]))
        past_joints.append(previous_joint)
        result["folds"].append({
            "fit_rows": int(train.size),
            "calibration_rows": int(calibration.size),
            "holdout_rows": int(holdout.size),
            "variants": len(variants),
            "training_classes": num_classes,
            "latest_fit_maturity_epoch": int(maturity[train].max()),
            "first_calibration_epoch": int(origins[calibration[0]]),
            "latest_calibration_maturity_epoch": int(maturity[calibration].max()),
            "first_holdout_epoch": int(origins[holdout[0]]),
        })

    if not rows_list:
        return result
    return _ablation_report(
        result, collected, rows_list, fold_list, truth_list, past_losses, past_maes,
        past_joints, basis, target, origins, maturity, spec, forward_start, horizon_count,
    )


def _ablation_report(
    result: dict[str, Any],
    collected: Mapping[str, Mapping[str, list[np.ndarray]]],
    rows_list: Sequence[np.ndarray],
    fold_list: Sequence[np.ndarray],
    truth_list: Sequence[np.ndarray],
    past_losses: Sequence[np.ndarray],
    past_maes: Sequence[np.ndarray],
    past_joints: Sequence[np.ndarray],
    basis: np.ndarray,
    target: np.ndarray,
    origins: np.ndarray,
    maturity: np.ndarray,
    spec: Any,
    forward_start: int | None,
    horizon_count: int,
) -> dict[str, Any]:
    """Fold the per-fold forecasts into comparable, matched-row scores."""

    rows = np.concatenate(rows_list)
    fold_ids = np.concatenate(fold_list)
    actual = np.concatenate(truth_list)
    past_loss = np.concatenate(past_losses)
    past_mae = np.concatenate(past_maes)
    past_joint = np.concatenate(past_joints)
    holdout_origins = origins[rows]
    holdout_maturity = maturity[rows]
    holdout_basis = basis[rows]
    holdout_target = target[rows]
    losses = {
        name: {
            "direct": np.concatenate(store["direct_loss"]),
            "raw": np.concatenate(store["raw_loss"]),
            "shape": np.concatenate(store["shape_loss"]),
            "shape_mae": np.concatenate(store["shape_mae"]),
            "direct_joint": np.concatenate(store["direct_joint"]),
            "shape_joint": np.concatenate(store["shape_joint"]),
            "columns": list(store["columns"]),
            "weight": list(store["weight"]),
        }
        for name, store in collected.items()
    }
    level = 1.0 - 0.05 / max(1, horizon_count * 4 * max(1, len(losses)))
    past_metrics = {
        "direct_transition": past_loss[:, 0],
        "direct_sign": past_loss[:, 1],
        "shape_transition": past_loss[:, 0],
        "shape_interval": past_loss[:, 2],
    }

    def metrics_of(store: Mapping[str, np.ndarray]) -> dict[str, np.ndarray]:
        return {
            "direct_transition": store["direct"][:, 0],
            "direct_sign": store["direct"][:, 1],
            "shape_transition": store["shape"][:, 0],
            "shape_interval": store["shape"][:, 2],
        }

    def compare(reference: Mapping[str, np.ndarray], values: Mapping[str, np.ndarray]):
        return {
            key: _block_evidence(
                holdout_origins, holdout_maturity, fold_ids,
                reference[key] - values[key], spec, level,
            )
            for key in past_metrics
        }

    has_forward = False
    if forward_start is not None:
        forward_mask = holdout_origins >= int(forward_start)
        has_forward = bool(forward_mask.any())

    configurations: dict[str, Any] = {}
    for name, store in losses.items():
        current = metrics_of(store)
        shape_mae = store["shape_mae"]
        forward = None
        if has_forward:
            forward = {
                "start_epoch": int(forward_start),
                "rows": int(forward_mask.sum()),
                "nonoverlapping_windows": nonoverlapping_label_windows(
                    list(zip(holdout_origins[forward_mask], holdout_maturity[forward_mask]))
                ),
                "scores": {
                    "direct_transition_brier": _mean(store["direct"][forward_mask, 0]),
                    "direct_sign_brier": _mean(store["direct"][forward_mask, 1]),
                    "shape_transition_brier": _mean(store["shape"][forward_mask, 0]),
                    "shape_sign_brier": _mean(store["shape"][forward_mask, 1]),
                    "shape_interval_score": _mean(store["shape"][forward_mask, 2]),
                    "shape_median_mae_bps": _mean(shape_mae[forward_mask]),
                    "past_state_transition_brier": _mean(past_loss[forward_mask, 0]),
                    "past_state_sign_brier": _mean(past_loss[forward_mask, 1]),
                    "past_state_interval_score": _mean(past_loss[forward_mask, 2]),
                    "past_state_median_mae_bps": _mean(past_mae[forward_mask]),
                },
            }
        configurations[name] = {
            "avg_columns_used": _mean(np.asarray(store["columns"], dtype=float)),
            "avg_direct_weight": _mean(np.asarray(store["weight"], dtype=float)),
            "scores": {
                "direct_transition_brier": _mean(current["direct_transition"]),
                "direct_sign_brier": _mean(current["direct_sign"]),
                "direct_raw_transition_brier": _mean(store["raw"]),
                "shape_transition_brier": _mean(current["shape_transition"]),
                "shape_sign_brier": _mean(store["shape"][:, 1]),
                "shape_interval_score": _mean(current["shape_interval"]),
                "shape_median_mae_bps": _mean(shape_mae),
            },
            "past_state_scores": {
                "transition_brier": _mean(past_loss[:, 0]),
                "sign_brier": _mean(past_loss[:, 1]),
                "interval_score": _mean(past_loss[:, 2]),
                "median_mae_bps": _mean(past_mae),
            },
            "vs_past_state": compare(past_metrics, current),
            "vs_controls_only": {},
            "event_brier": _event_scores(
                holdout_basis, actual,
                {
                    "direct": store["direct_joint"],
                    "shape": store["shape_joint"],
                    "past_state": past_joint,
                },
                holdout_origins, holdout_maturity,
            ),
            "forward": forward,
        }
    baseline_losses = losses.get("controls_only")
    if baseline_losses is not None:
        baseline_metrics = metrics_of(baseline_losses)
        for name, store in losses.items():
            configurations[name]["vs_controls_only"] = compare(
                baseline_metrics, metrics_of(store)
            )

    single = [name for name in configurations if name.startswith("controls_plus_")]
    ranked = sorted(
        single,
        key=lambda name: configurations[name]["vs_past_state"]["direct_transition"]["gain"],
        reverse=True,
    )
    shape_ranked = sorted(
        single,
        key=lambda name: configurations[name]["vs_past_state"]["shape_interval"]["gain"],
        reverse=True,
    )
    summary = {
        "ranking": ranked,
        "ranking_gain": {
            name: configurations[name]["vs_past_state"]["direct_transition"]["gain"]
            for name in ranked
        },
        "shape_interval_ranking": shape_ranked,
        "shape_interval_gain": {
            name: configurations[name]["vs_past_state"]["shape_interval"]["gain"]
            for name in shape_ranked
        },
        "best_direct_transition_family": ranked[0] if ranked else None,
        "best_shape_interval_family": shape_ranked[0] if shape_ranked else None,
        "supported_families": [
            name
            for name in ranked
            if configurations[name]["vs_past_state"]["direct_transition"]["supported"]
        ],
        "any_family_supported": any(
            configurations[name]["vs_past_state"]["direct_transition"]["supported"]
            for name in ranked
        ),
        "pruned_all_columns": configurations.get("pruned_all", {}).get("avg_columns_used"),
        "full_all_columns": configurations.get("full_all", {}).get("avg_columns_used"),
        "pruned_all_gain": configurations.get("pruned_all", {})
        .get("vs_past_state", {})
        .get("direct_transition", {})
        .get("gain"),
        "full_all_gain": configurations.get("full_all", {})
        .get("vs_past_state", {})
        .get("direct_transition", {})
        .get("gain"),
    }
    result.update({
        "status": "EVIDENCE_ESTIMATED",
        "holdout_rows": int(rows.size),
        "observed_median_absolute_change_bps": float(np.median(np.abs(holdout_target)))
        if holdout_target.size else 0.0,
        "nonoverlapping_windows": nonoverlapping_label_windows(
            list(zip(holdout_origins, holdout_maturity))
        ),
        "configurations": configurations,
        "summary": summary,
    })
    return result


def run_bubble_ablation_from_arrays(
    origins: np.ndarray,
    basis: np.ndarray,
    matrix: np.ndarray,
    feature_names: Sequence[str],
    targets_by_horizon: Mapping[str, np.ndarray],
    maturities_by_horizon: Mapping[str, np.ndarray],
    *,
    horizons: Sequence[str] = DEFAULT_HORIZONS,
    threads: int = 4,
    max_corr: float = 0.95,
    forward_start: int | None = None,
    controlled: bool = False,
) -> dict[str, Any]:
    """Benchmark each family and the pruned full set on one shared time axis."""

    started = perf_counter()
    sections = np.asarray(origins, dtype=np.int64)
    levels = np.asarray(basis, dtype=float)
    values = np.asarray(matrix, dtype=float)
    names = tuple(str(name) for name in feature_names)
    specs = resolve_horizons(tuple(horizons))
    results: dict[str, Any] = {}
    for spec in specs:
        target = targets_by_horizon.get(spec.name)
        maturity = maturities_by_horizon.get(spec.name)
        if target is None or maturity is None:
            results[spec.name] = {"status": "MISSING_HORIZON", "configurations": {}, "summary": {}}
            continue
        results[spec.name] = _evaluate_horizon_ablation(
            sections, levels, values, names,
            np.asarray(target, dtype=float), np.asarray(maturity, dtype=np.int64),
            spec, threads=threads, max_corr=max_corr, forward_start=forward_start,
            horizon_count=len(specs),
        )
    counts = _family_indexes(names)
    return {
        "schema_version": ABLATION_REPORT_SCHEMA,
        "controlled_inputs": bool(controlled),
        "reference_policy": BUBBLE_REFERENCE_POLICY,
        "market_inputs": ["offers", "quotes"],
        "closed_bars": int(sections.size),
        "feature_columns": len(names),
        "family_columns": {family: int(indexes.size) for family, indexes in counts.items()},
        "max_corr": float(max_corr),
        "threads": int(threads),
        "horizons": results,
        "elapsed_seconds": perf_counter() - started,
    }


def run_bubble_ablation_from_npz(
    npz_path: Path | str,
    *,
    horizons: Sequence[str] = DEFAULT_HORIZONS,
    threads: int = 4,
    max_corr: float = 0.95,
    forward_start: int | None = None,
    controlled: bool = False,
) -> dict[str, Any]:
    """Run the ablation from a cached feature matrix (``.npz`` with named arrays)."""

    specs = resolve_horizons(tuple(horizons))
    with np.load(Path(npz_path), allow_pickle=False) as data:
        origins = np.asarray(data["origins"], dtype=np.int64)
        basis = np.asarray(data["basis"], dtype=float)
        matrix = np.asarray(data["matrix"], dtype=float)
        names = [str(name) for name in np.asarray(data["feature_names"]).tolist()]
        targets: dict[str, np.ndarray] = {}
        maturities: dict[str, np.ndarray] = {}
        for spec in specs:
            target_key, maturity_key = f"target_{spec.name}", f"maturity_{spec.name}"
            if target_key in data.files and maturity_key in data.files:
                targets[spec.name] = np.asarray(data[target_key], dtype=float)
                maturities[spec.name] = np.asarray(data[maturity_key], dtype=np.int64)
    return run_bubble_ablation_from_arrays(
        origins, basis, matrix, names, targets, maturities,
        horizons=tuple(spec.name for spec in specs), threads=threads,
        max_corr=max_corr, forward_start=forward_start, controlled=controlled,
    )


def run_bubble_ablation(
    replay: MarketReplay,
    *,
    horizons: Sequence[str] = DEFAULT_HORIZONS,
    threads: int = 4,
    max_corr: float = 0.95,
    forward_start: int | None = None,
    controlled: bool = False,
) -> dict[str, Any]:
    """Run the ablation on the observed-reference market replay."""

    started = perf_counter()
    dataset, reference, _, candidates, cutoff = prepare_bubble_market_inputs(replay)
    origins = np.asarray(dataset.bar_end_epoch, dtype=np.int64)
    prices = np.asarray(dataset.bar_price_toman, dtype=float)
    basis = np.full(origins.size, np.nan)
    valid = np.isfinite(reference.parity) & np.isfinite(prices) & (prices > 0)
    basis[valid] = BPS * np.log(prices[valid] / reference.parity[valid])
    names = (*CONTROL_COLUMNS, *candidates.columns)
    matrix = np.column_stack((
        basis,
        basis - _causal_center(origins, basis),
        *candidates.columns.values(),
    ))
    specs = resolve_horizons(tuple(horizons))
    targets: dict[str, np.ndarray] = {}
    maturities: dict[str, np.ndarray] = {}
    for spec in specs:
        labels = label_bubble_changes(
            dataset.bar_end_epoch, basis, spec, closed_cutoff=cutoff
        )
        targets[spec.name] = labels.change_bps
        maturities[spec.name] = labels.maturity_epoch
    report = run_bubble_ablation_from_arrays(
        origins, basis, matrix, names, targets, maturities,
        horizons=tuple(spec.name for spec in specs), threads=threads,
        max_corr=max_corr, forward_start=forward_start, controlled=controlled,
    )
    report.update({
        "data_cutoff_epoch": int(cutoff),
        "closed_bars": int(origins.size),
        "candidate_columns": int(len(names)),
        "offer_records": len(replay.offers),
        "quote_records": len(replay.external_quotes),
        "elapsed_seconds": perf_counter() - started,
    })
    return report
