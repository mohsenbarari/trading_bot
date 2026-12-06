"""Lean quote/calendar bubble benchmarks with train-only top-K selection.

Stage 7 showed that the mechanically generated ``BOOK_*`` families dilute the
signal.  This module keeps the identical purged expanding folds but compares
only the families that survived, and adds a strictly train-only LightGBM
importance selector so a lean model can be frozen for forward validation.
"""

from __future__ import annotations

from time import perf_counter
from pathlib import Path
from typing import Any, Mapping, Sequence

import lightgbm as lgb
import numpy as np

from core.market_intelligence.private_gold_bubble_ablation import (
    MAX_FOLDS,
    MIN_EVAL_ROWS,
    _family_indexes,
    _valid_columns,
    classify_bubble_feature_family,
    prune_collinear_columns,
)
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
from core.market_intelligence.private_gold_bubble_features import (
    BOOK_FORMS_FA,
    BOOK_SIDES_FA,
    BOOK_TERMS_FA,
    quote_feature_label,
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
from core.market_intelligence.private_gold_live_intelligence import FEATURE_LABELS_FA
from core.market_intelligence.private_gold_research_core import (
    expanding_folds,
    nonoverlapping_label_windows,
    resolve_horizons,
)
from core.market_intelligence.private_gold_research_inputs import MarketReplay


LEAN_REPORT_SCHEMA = "private-gold-bubble-lean-v1"
LEAN_REPORT_FILENAME = LEAN_REPORT_SCHEMA + ".json"
DEFAULT_HORIZONS: tuple[str, ...] = ("15m", "2h")
LEAN_VARIANTS: tuple[str, ...] = (
    "controls_only",
    "quote_spreads_only",
    "quote_all",
    "quote_plus_calendar",
    "quote_all_plus_calendar",
    "lean_top_25",
    "lean_top_50",
    "lean_top_80",
    "full_all",
)
LEAN_TOP_K: dict[str, int] = {"lean_top_25": 25, "lean_top_50": 50, "lean_top_80": 80}
LEAN_EXCLUDED_FAMILIES: tuple[str, ...] = (
    "BOOK_FLOW_AND_AGE",
    "BOOK_SPREADS",
    "BOOK_PRICE_DIGITS",
    "BOOK_SEQUENCES",
)
TOP_FEATURE_LIMIT = 20
EXPLICIT_LABELS_FA: dict[str, str] = {
    "bubble_level_bps": "سطح حباب آغاز",
    "bubble_vs_recent_center_bps": "فاصلهٔ حباب از مرکز اخیر",
}
_QUOTE_EVENT_SERIES_FA: dict[str, str] = {
    "xauusd": "اونس",
    "paxg": "پکس‌گلد",
    "usdt_toman": "تتر",
    "herat_today": "هرات روز",
    "herat_tomorrow": "هرات فردا",
    "herat_unspecified": "هرات با تسویهٔ نامشخص",
    "gold_union": "مظنهٔ اتحادیه",
    "gold_aggregate": "مظنهٔ تجمیعی آب‌شده",
    "coin_imam_toman": "سکهٔ امامی",
}
_QUOTE_EVENT_FIELDS_FA: dict[str, str] = {
    "receipts": "تعداد مظنهٔ رسیده",
    "delay": "میانگین تأخیر مظنه (ثانیه)",
    "rms_change": "اندازهٔ تغییر رکوردبه‌رکورد (bp)",
    "change_share": "سهم مظنهٔ دارای تغییر قیمت",
    "up_share": "سهم تغییرهای افزایشی",
    "burst_share": "سهم مظنه‌های با فاصلهٔ حداکثر ۲۰ ثانیه",
}
_BOOK_FIELDS_FA: dict[str, str] = {
    "age_s": "سن آخرین آفر (ثانیه)",
    "arrivals": "تعداد آفر",
    "quantity": "حجم آفر معتبر",
    "mean_size": "میانگین حجم هر آفر معتبر",
    "excluded_share": "سهم آفر بدون قیمت قابل استفاده",
    "arrival_delay": "میانگین تأخیر دریافت (ثانیه)",
    "mean_grams": "میانگین وزن ثبت‌شده",
    "ret_bps": "بازده آخرین قیمت (bp)",
}


def _book_label(book: Sequence[str]) -> str:
    """Persian caption of a concrete book, empty when a part is unknown."""

    if len(book) != 3:
        return ""
    form, term, side = (str(part).upper() for part in book)
    if form not in BOOK_FORMS_FA or term not in BOOK_TERMS_FA:
        return ""
    return " ".join(
        text
        for text in (BOOK_FORMS_FA[form], BOOK_TERMS_FA[term], BOOK_SIDES_FA.get(side, side))
        if text
    )


def _book_prefixed_label(name: str) -> str:
    """Best-effort Persian caption for a generated book column name."""

    if "__" not in name:
        return ""
    parts = name.split("__")
    if len(parts) < 4:
        return ""
    if "__vs__" in name:
        left, right = name.split("__vs__", 1)
        left_label = _book_label(left.split("__"))
        right_label = _book_label(right.split("__")[:3])
        if not left_label or not right_label:
            return ""
        return f"فاصلهٔ {left_label} از {right_label} (bp)"
    if "__then__" in name:
        left, right = name.split("__then__", 1)
        left_label = _book_label(left.split("__"))
        right_label = _book_label(right.split("__")[:3])
        if not left_label or not right_label:
            return ""
        return f"توالی {left_label} و سپس {right_label} در ۳۰ ثانیه"
    book_label = _book_label(parts[:3])
    if not book_label:
        return ""
    field = parts[3]
    if field.startswith("digit_"):
        return f"سهم رقم اعشاری آفر {book_label} در ۱۵ دقیقه"
    for token, caption in _BOOK_FIELDS_FA.items():
        if field.startswith(token):
            return f"{caption} {book_label}"
    return ""


def _quote_event_label(name: str) -> str:
    """Persian caption for ``add_quote_event_candidates`` style names."""

    if "__quote_" not in name:
        return ""
    prefix, rest = name.split("__quote_", 1)
    series = _QUOTE_EVENT_SERIES_FA.get(prefix)
    field, _, minutes = rest.rpartition("_")
    caption = _QUOTE_EVENT_FIELDS_FA.get(field)
    if not series or not caption or not minutes.endswith("m"):
        return ""
    return f"{caption} {series} در {minutes[:-1]} دقیقه"



def resolve_feature_label_fa(name: str) -> str:
    """Resolve one Persian operator label, always returning a non-empty string."""

    text = str(name)
    explicit = EXPLICIT_LABELS_FA.get(text)
    if explicit:
        return explicit
    known = FEATURE_LABELS_FA.get(text)
    if known:
        return str(known)
    quote = quote_feature_label(text)
    if quote and quote != text:
        return str(quote)
    event = _quote_event_label(text)
    if event:
        return event
    generated = _book_prefixed_label(text)
    if generated:
        return generated
    return text or "ویژگی"



def _controls_and_baseline(
    train_matrix: np.ndarray, families: Mapping[str, np.ndarray],
) -> tuple[np.ndarray, np.ndarray]:
    """Protected controls plus the fallback baseline used by the ablation."""

    width = int(train_matrix.shape[1])
    controls = np.asarray(families["BUBBLE_STATE_CONTROLS"], dtype=int)
    controls = controls[controls < width]
    baseline = _valid_columns(train_matrix, controls)
    if not baseline.size:
        baseline = _usable_columns(train_matrix)
    if not baseline.size:
        baseline = np.arange(min(2, width), dtype=int)
    return controls, baseline


def _pruned_pool(
    train_matrix: np.ndarray,
    *,
    controls: np.ndarray,
    families: Sequence[np.ndarray],
    baseline: np.ndarray,
    max_corr: float,
) -> np.ndarray:
    width = int(train_matrix.shape[1])
    members = [np.asarray(controls, dtype=int)]
    for family in families:
        indexes = np.asarray(family, dtype=int)
        members.append(indexes[indexes < width])
    pool = np.union1d(
        members[0], np.concatenate(members[1:]) if len(members) > 1 else members[0]
    )
    pruned = prune_collinear_columns(
        train_matrix, candidate_columns=pool, protected_columns=controls, max_corr=max_corr,
    )
    return pruned if pruned.size else baseline


def _top_k_columns(
    train_matrix: np.ndarray,
    train_classes: np.ndarray,
    controls: np.ndarray,
    pool: np.ndarray,
    budget: int,
    *,
    threads: int,
) -> np.ndarray:
    """Rank the train-pruned pool by train-only LightGBM importance."""

    pool = np.asarray(pool, dtype=int)
    if not pool.size:
        return pool
    class_count = int(np.unique(train_classes).size)
    if class_count < 2 or pool.size <= int(budget):
        return np.unique(pool)
    selector = lgb.LGBMClassifier(
        objective="multiclass", num_class=class_count, n_estimators=48,
        **_tree_parameters(train_matrix.shape[0], threads),
    ).fit(train_matrix[:, pool], train_classes)
    gain = np.asarray(selector.booster_.feature_importance(importance_type="gain"), dtype=float)
    split = np.asarray(selector.booster_.feature_importance(importance_type="split"), dtype=float)
    control_set = set(int(value) for value in np.asarray(controls, dtype=int).tolist())
    retained = [position for position, column in enumerate(pool) if int(column) in control_set]
    candidates = [
        position for position, column in enumerate(pool) if int(column) not in control_set
    ]
    candidates.sort(key=lambda position: (-gain[position], -split[position], int(pool[position])))
    remaining = max(0, int(budget) - len(retained))
    chosen = retained + candidates[:remaining]
    return np.sort(pool[np.asarray(chosen, dtype=int)])


def select_lean_variant_columns(
    train_matrix: np.ndarray,
    train_classes: np.ndarray,
    feature_names: Sequence[str],
    variant: str,
    *,
    max_corr: float = 0.95,
    threads: int = 4,
) -> np.ndarray:
    """Select one variant's columns using **train rows only**.

    The calibration and holdout rows are never inspected, so the selection is
    reproducible even when future bars are appended to the replay.
    """

    if variant not in LEAN_VARIANTS:
        raise ValueError(f"unknown lean variant: {variant!r}")
    matrix = np.asarray(train_matrix, dtype=float)
    if matrix.ndim != 2:
        raise ValueError("train_matrix must be two-dimensional")
    classes = np.asarray(train_classes)
    families = _family_indexes(tuple(str(name) for name in feature_names))
    controls, baseline = _controls_and_baseline(matrix, families)
    if variant == "controls_only":
        return np.asarray(baseline, dtype=int)
    if variant == "full_all":
        usable = _usable_columns(matrix)
        return np.asarray(usable if usable.size else baseline, dtype=int)

    spread_family = families["QUOTE_SPREADS_AND_RETURNS"]
    events_family = families["QUOTE_EVENTS_TIMING"]
    calendar_family = families["CALENDAR_AND_SESSION"]
    specs: dict[str, tuple[np.ndarray, ...]] = {
        "quote_spreads_only": (spread_family,),
        "quote_all": (spread_family, events_family),
        "quote_plus_calendar": (spread_family, calendar_family),
        "quote_all_plus_calendar": (spread_family, events_family, calendar_family),
    }
    if variant in specs:
        return np.asarray(
            _pruned_pool(
                matrix,
                controls=controls,
                families=specs[variant],
                baseline=baseline,
                max_corr=max_corr,
            ),
            dtype=int,
        )

    pool = np.asarray(
        _pruned_pool(
            matrix,
            controls=controls,
            families=(spread_family, events_family, calendar_family),
            baseline=baseline,
            max_corr=max_corr,
        ),
        dtype=int,
    )
    if not pool.size:
        return np.asarray(baseline, dtype=int)
    if pool.size <= LEAN_TOP_K[variant] or np.unique(classes).size < 2:
        return np.sort(pool)
    selected = _top_k_columns(
        matrix, classes, controls, pool, LEAN_TOP_K[variant], threads=threads,
    )
    return np.sort(selected if selected.size else pool)



def _mean(values: np.ndarray) -> float:
    """Mean of the finite entries; strict JSON never receives NaN."""

    array = np.asarray(values, dtype=float)
    finite = array[np.isfinite(array)]
    return float(finite.mean()) if finite.size else 0.0


def _finite(value: float) -> float:
    number = float(value)
    return number if np.isfinite(number) else 0.0


def _record_importance(store: dict[str, Any], columns: np.ndarray, booster: Any) -> None:
    gain = np.asarray(booster.feature_importance(importance_type="gain"), dtype=float)
    split = np.asarray(booster.feature_importance(importance_type="split"), dtype=float)
    gain_total = float(gain.sum()) if gain.size else 0.0
    split_total = float(split.sum()) if split.size else 0.0
    importance = store.setdefault("importance", {})
    for position, column in enumerate(np.asarray(columns, dtype=int)):
        entry = importance.setdefault(int(column), {"gain": [], "split": [], "folds": 0})
        entry["gain"].append(float(gain[position] / gain_total) if gain_total > 0 else 0.0)
        entry["split"].append(float(split[position] / split_total) if split_total > 0 else 0.0)
        entry["folds"] += 1


def _top_features(
    importance: Mapping[int, Mapping[str, Any]],
    feature_names: Sequence[str],
    limit: int = TOP_FEATURE_LIMIT,
) -> list[dict[str, Any]]:
    entries = [
        {
            "feature": str(feature_names[column]),
            "label_fa": resolve_feature_label_fa(feature_names[column]),
            "family": classify_bubble_feature_family(str(feature_names[column])),
            "folds_selected": int(entry["folds"]),
            "mean_gain_share": _mean(np.asarray(entry["gain"], dtype=float)),
            "mean_split_share": _mean(np.asarray(entry["split"], dtype=float)),
        }
        for column, entry in importance.items()
        if 0 <= int(column) < len(feature_names)
    ]
    entries.sort(key=lambda item: (-item["mean_gain_share"], item["feature"]))
    return entries[:limit]



def _evaluate_horizon_lean(
    origins: np.ndarray,
    basis: np.ndarray,
    matrix: np.ndarray,
    feature_names: Sequence[str],
    target: np.ndarray,
    maturity: np.ndarray,
    spec: Any,
    *,
    variants: Sequence[str],
    threads: int,
    max_corr: float,
    forward_start: int | None,
    horizon_count: int,
) -> dict[str, Any]:
    """Score every lean variant on the identical purged holdout rows."""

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
        "variants": {},
        "summary": {},
    }
    if not folds:
        return result

    collected: dict[str, dict[str, Any]] = {}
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
        later = np.concatenate((calibration, holdout))
        train_matrix = matrix[train]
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
        selected: dict[str, np.ndarray] = {}
        for name in variants:
            columns = select_lean_variant_columns(
                train_matrix, train_classes, feature_names, name,
                max_corr=max_corr, threads=threads,
            )
            columns = np.asarray(columns, dtype=int)
            columns = columns[columns < matrix.shape[1]]
            if not columns.size:
                continue
            selected[name] = columns
        if not selected:
            continue

        for name, columns in selected.items():
            train_input = matrix[np.ix_(train, columns)]
            later_input = matrix[np.ix_(later, columns)]
            store = collected.setdefault(
                name,
                {
                    "direct_loss": [], "raw_loss": [], "shape_loss": [], "shape_mae": [],
                    "direct_joint": [], "shape_joint": [], "columns": [], "weight": [],
                    "importance": {},
                },
            )
            if num_classes >= 2:
                classifier = lgb.LGBMClassifier(
                    objective="multiclass", num_class=num_classes, n_estimators=48,
                    **_tree_parameters(train.size, threads),
                ).fit(train_input, train_classes)
                raw = classifier.booster_.predict(later_input, num_threads=threads)
                direct = _constrain_probabilities(
                    raw, classifier.classes_, basis[later], prior
                )
                _record_importance(store, columns, classifier.booster_)
            else:
                direct = prior.copy()
            weight = _calibration_weight(cal_prior, direct[:calibration_size], cal_truth)
            direct_hold = direct[calibration_size:]
            blended = (1 - weight) * previous_joint + weight * direct_hold
            shape, _ = _shape_forecast(
                basis[holdout], points[train.size:], basis[calibration], target[calibration],
                train_input, train_y - points[:train.size], later_input, threads,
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
            "variants": len(selected),
            "training_classes": num_classes,
            "latest_fit_maturity_epoch": int(maturity[train].max()),
            "first_calibration_epoch": int(origins[calibration[0]]),
            "latest_calibration_maturity_epoch": int(maturity[calibration].max()),
            "first_holdout_epoch": int(origins[holdout[0]]),
        })

    if not rows_list or not collected:
        return result
    return _lean_report(
        result, collected, rows_list, fold_list, truth_list, past_losses, past_maes,
        past_joints, basis, target, feature_names, origins, maturity, spec, variants,
        forward_start, horizon_count,
    )



def _lean_report(
    result: dict[str, Any],
    collected: Mapping[str, Mapping[str, Any]],
    rows_list: Sequence[np.ndarray],
    fold_list: Sequence[np.ndarray],
    truth_list: Sequence[np.ndarray],
    past_losses: Sequence[np.ndarray],
    past_maes: Sequence[np.ndarray],
    past_joints: Sequence[np.ndarray],
    basis: np.ndarray,
    target: np.ndarray,
    feature_names: Sequence[str],
    origins: np.ndarray,
    maturity: np.ndarray,
    spec: Any,
    variants: Sequence[str],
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
            "importance": store["importance"],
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
    forward_mask = np.zeros(rows.size, dtype=bool)
    if forward_start is not None:
        forward_mask = holdout_origins >= int(forward_start)
        has_forward = bool(forward_mask.any())

    ordered = [name for name in variants if name in losses]
    variants_out: dict[str, Any] = {}
    for name in ordered:
        store = losses[name]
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
        variants_out[name] = {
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
            "vs_full_all": {},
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
            "top_features": _top_features(store["importance"], feature_names),
        }


    baseline = losses.get("controls_only")
    if baseline is not None:
        baseline_metrics = metrics_of(baseline)
        for name in ordered:
            variants_out[name]["vs_controls_only"] = compare(
                baseline_metrics, metrics_of(losses[name])
            )
    full_all = losses.get("full_all")
    if full_all is not None:
        full_metrics = metrics_of(full_all)
        for name in ordered:
            variants_out[name]["vs_full_all"] = compare(
                full_metrics, metrics_of(losses[name])
            )

    ranking = sorted(
        ordered,
        key=lambda name: variants_out[name]["vs_past_state"]["direct_transition"]["gain"],
        reverse=True,
    )
    lean_ranked = [name for name in ranking if name not in ("full_all", "controls_only")]
    best_lean = lean_ranked[0] if lean_ranked else None
    summary = {
        "ranking": ranking,
        "ranking_gain": {
            name: variants_out[name]["vs_past_state"]["direct_transition"]["gain"]
            for name in ranking
        },
        "best_variant": ranking[0] if ranking else None,
        "best_lean_variant": best_lean,
        "best_lean_gain_vs_past_state": (
            variants_out[best_lean]["vs_past_state"]["direct_transition"]["gain"]
            if best_lean else None
        ),
        "best_lean_gain_vs_full_all": (
            variants_out[best_lean]["vs_full_all"]["direct_transition"]["gain"]
            if best_lean is not None and variants_out[best_lean]["vs_full_all"] else None
        ),
        "supported_vs_past_state": [
            name for name in ranking
            if variants_out[name]["vs_past_state"]["direct_transition"]["supported"]
        ],
        "supported_vs_full_all": [
            name for name in ranking
            if variants_out[name]["vs_full_all"]
            and variants_out[name]["vs_full_all"]["direct_transition"]["supported"]
        ],
    }
    result.update({
        "status": "EVIDENCE_ESTIMATED",
        "holdout_rows": int(rows.size),
        "observed_median_absolute_change_bps": (
            float(np.median(np.abs(holdout_target))) if holdout_target.size else 0.0
        ),
        "nonoverlapping_windows": nonoverlapping_label_windows(
            list(zip(holdout_origins, holdout_maturity))
        ),
        "variants": variants_out,
        "summary": summary,
    })
    return result


def _validate_variants(variants: Sequence[str]) -> tuple[str, ...]:
    ordered: list[str] = []
    for raw in variants:
        name = str(raw)
        if name not in LEAN_VARIANTS:
            raise ValueError(f"unknown lean variant: {name!r}")
        if name not in ordered:
            ordered.append(name)
    return tuple(ordered)



def run_bubble_lean_from_arrays(
    origins: np.ndarray,
    basis: np.ndarray,
    matrix: np.ndarray,
    feature_names: Sequence[str],
    targets_by_horizon: Mapping[str, np.ndarray],
    maturities_by_horizon: Mapping[str, np.ndarray],
    *,
    horizons: Sequence[str] = DEFAULT_HORIZONS,
    variants: Sequence[str] = LEAN_VARIANTS,
    threads: int = 4,
    max_corr: float = 0.95,
    forward_start: int | None = None,
    controlled: bool = False,
) -> dict[str, Any]:
    """Benchmark every lean variant on one shared, purged time axis."""

    started = perf_counter()
    ordered_variants = _validate_variants(variants)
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
            results[spec.name] = {"status": "MISSING_HORIZON", "variants": {}, "summary": {}}
            continue
        results[spec.name] = _evaluate_horizon_lean(
            sections, levels, values, names,
            np.asarray(target, dtype=float), np.asarray(maturity, dtype=np.int64),
            spec, variants=ordered_variants, threads=threads, max_corr=max_corr,
            forward_start=forward_start, horizon_count=len(specs),
        )
    counts = _family_indexes(names)
    return {
        "schema_version": LEAN_REPORT_SCHEMA,
        "controlled_inputs": bool(controlled),
        "reference_policy": BUBBLE_REFERENCE_POLICY,
        "market_inputs": ["offers", "quotes"],
        "closed_bars": int(sections.size),
        "feature_columns": len(names),
        "family_columns": {family: int(indexes.size) for family, indexes in counts.items()},
        "variants_requested": list(ordered_variants),
        "max_corr": float(max_corr),
        "threads": int(threads),
        "horizons": results,
        "elapsed_seconds": _finite(perf_counter() - started),
    }


def run_bubble_lean_from_npz(
    npz_path: Path | str,
    *,
    horizons: Sequence[str] = DEFAULT_HORIZONS,
    variants: Sequence[str] = LEAN_VARIANTS,
    threads: int = 4,
    max_corr: float = 0.95,
    forward_start: int | None = None,
    controlled: bool = False,
) -> dict[str, Any]:
    """Run the lean benchmark from a cached ``.npz`` feature matrix."""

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
    return run_bubble_lean_from_arrays(
        origins, basis, matrix, names, targets, maturities,
        horizons=tuple(spec.name for spec in specs), variants=variants,
        threads=threads, max_corr=max_corr, forward_start=forward_start,
        controlled=controlled,
    )



def run_bubble_lean(
    replay: MarketReplay,
    *,
    horizons: Sequence[str] = DEFAULT_HORIZONS,
    variants: Sequence[str] = LEAN_VARIANTS,
    threads: int = 4,
    max_corr: float = 0.95,
    forward_start: int | None = None,
    controlled: bool = False,
) -> dict[str, Any]:
    """Run the lean benchmark on the observed-reference market replay."""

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
    report = run_bubble_lean_from_arrays(
        origins, basis, matrix, names, targets, maturities,
        horizons=tuple(spec.name for spec in specs), variants=variants,
        threads=threads, max_corr=max_corr, forward_start=forward_start,
        controlled=controlled,
    )
    report.update({
        "data_cutoff_epoch": int(cutoff),
        "closed_bars": int(origins.size),
        "candidate_columns": int(len(names)),
        "offer_records": len(replay.offers),
        "quote_records": len(replay.external_quotes),
        "elapsed_seconds": _finite(perf_counter() - started),
    })
    return report

