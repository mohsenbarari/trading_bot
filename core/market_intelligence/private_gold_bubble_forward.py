"""Reproducible bubble-model freezing and persistent forward reconciliation.

A frozen manifest is immutable by construction: the LightGBM booster, the
historical ``past_state`` prior and every feature list are written once, and
the maturity bounds prove that no calibration label can leak into the scoring
session.  Later replays are scored against the same artifacts and compared
with any previously written report.
"""

from __future__ import annotations

from dataclasses import dataclass
import json
from pathlib import Path
from typing import Any, Mapping, Sequence

import lightgbm as lgb
import numpy as np

from core.market_intelligence.private_gold_bubble_ablation import (
    classify_bubble_feature_family,
)
from core.market_intelligence.private_gold_bubble_direct import (
    _calibration_weight,
    _constrain_probabilities,
    _event_scores,
    _joint_from_forecast,
    joint_outcomes,
)
from core.market_intelligence.private_gold_bubble_discovery import (
    MIN_CALIBRATION_ROWS,
    MIN_FIT_ROWS,
    _tree_parameters,
)
from core.market_intelligence.private_gold_bubble_features import BookSeed
from core.market_intelligence.private_gold_bubble_lean import (
    resolve_feature_label_fa,
    select_lean_variant_columns,
)
from core.market_intelligence.private_gold_bubble_reference import BUBBLE_REFERENCE_POLICY
from core.market_intelligence.private_gold_bubble_research import (
    CONTROL_COLUMNS,
    _causal_center,
    label_bubble_changes,
    prepare_bubble_market_inputs,
)
from core.market_intelligence.private_gold_bubble_transitions import (
    TRANSITIONS,
    brier_rows,
    forecast_transitions,
    transition_classes,
)
from core.market_intelligence.private_gold_factor_features import BPS
from core.market_intelligence.private_gold_research_core import (
    HORIZON_BY_NAME,
    nonoverlapping_label_windows,
    resolve_horizons,
)
from core.market_intelligence.private_gold_research_inputs import MarketReplay
from core.market_intelligence.private_gold_research_pipeline import write_json


FORWARD_MANIFEST_SCHEMA = "private-gold-bubble-forward-manifest-v1"
FORWARD_MANIFEST_FILENAME = "bubble-forward-manifest-v1.json"
FORWARD_SCORE_SCHEMA = "private-gold-bubble-forward-score-v1"
FORWARD_SCORE_FILENAME = "bubble-forward-score-v1.json"
LEGACY_MANIFEST_FILENAME = "forward-snapshot.json"
FORWARD_HORIZONS: tuple[str, ...] = ("15m", "2h", "24h", "7d")
DEFAULT_FORWARD_HORIZONS: tuple[str, ...] = ("15m", "2h")
OVERLAP_WINDOW_SECONDS = 7_200
TOP_FEATURE_LIMIT = 20


@dataclass(frozen=True, slots=True)
class LoadedForwardSnapshot:
    """One immutable frozen model directory, ready for forward scoring."""

    label: str
    snapshot_dir: Path
    schema_version: str
    variant: str
    closed_bar_history_cutoff_epoch: int
    reference_policy: str
    market_inputs: tuple[str, ...]
    models: Mapping[str, Mapping[str, Any]]


def _top_feature_entries(
    booster: Any, columns: np.ndarray, feature_names: Sequence[str],
    limit: int = TOP_FEATURE_LIMIT,
) -> list[dict[str, Any]]:
    gain = np.asarray(booster.feature_importance(importance_type="gain"), dtype=float)
    split = np.asarray(booster.feature_importance(importance_type="split"), dtype=float)
    gain_total = float(gain.sum()) if gain.size else 0.0
    split_total = float(split.sum()) if split.size else 0.0
    entries = [
        {
            "feature": str(feature_names[int(column)]),
            "label_fa": resolve_feature_label_fa(feature_names[int(column)]),
            "family": classify_bubble_feature_family(str(feature_names[int(column)])),
            "gain_share": float(gain[position] / gain_total) if gain_total > 0 else 0.0,
            "split_share": float(split[position] / split_total) if split_total > 0 else 0.0,
        }
        for position, column in enumerate(np.asarray(columns, dtype=int))
    ]
    entries.sort(key=lambda item: (-item["gain_share"], item["feature"]))
    return entries[:limit]


def freeze_bubble_forward_snapshot_from_arrays(
    origins: np.ndarray,
    basis: np.ndarray,
    matrix: np.ndarray,
    feature_names: Sequence[str],
    targets_by_horizon: Mapping[str, np.ndarray],
    maturities_by_horizon: Mapping[str, np.ndarray],
    *,
    output_dir: Path | str,
    horizons: Sequence[str] = DEFAULT_FORWARD_HORIZONS,
    variant: str = "quote_spreads_only",
    max_corr: float = 0.95,
    threads: int = 4,
    cutoff_epoch: int | None = None,
) -> dict[str, Any]:
    """Freeze one booster and one historical prior per horizon."""

    out_dir = Path(output_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    sections = np.asarray(origins, dtype=np.int64)
    levels = np.asarray(basis, dtype=float)
    values = np.asarray(matrix, dtype=float)
    names = tuple(str(name) for name in feature_names)
    if not sections.size:
        raise ValueError("freezing requires at least one closed bar")
    specs = resolve_horizons(tuple(horizons))
    models: dict[str, Any] = {}
    cutoffs: list[int] = []
    for spec in specs:
        target = targets_by_horizon.get(spec.name)
        maturity = maturities_by_horizon.get(spec.name)
        if target is None or maturity is None:
            raise ValueError(f"missing target or maturity for horizon {spec.name!r}")
        target = np.asarray(target, dtype=float)
        maturity = np.asarray(maturity, dtype=np.int64)
        if target.shape != sections.shape or maturity.shape != sections.shape:
            raise ValueError(f"horizon {spec.name!r} arrays must align with origins")
        train_cutoff = int(cutoff_epoch) if cutoff_epoch is not None else int(sections[-1])
        mature = np.flatnonzero(
            (sections <= train_cutoff)
            & np.isfinite(levels)
            & np.isfinite(target)
            & (maturity <= train_cutoff)
        )
        if mature.size < MIN_FIT_ROWS + MIN_CALIBRATION_ROWS:
            raise ValueError(
                f"horizon {spec.name!r} needs {MIN_FIT_ROWS + MIN_CALIBRATION_ROWS} "
                f"matured rows but only {mature.size} are available"
            )
        calibration_size = max(MIN_CALIBRATION_ROWS, mature.size // 4)
        calibration = mature[-calibration_size:]
        train = mature[maturity[mature] < sections[calibration[0]]]
        if train.size < MIN_FIT_ROWS:
            raise ValueError(
                f"horizon {spec.name!r} has {train.size} purged training rows "
                f"but {MIN_FIT_ROWS} are required"
            )
        if int(maturity[train].max()) >= int(sections[calibration[0]]):
            raise ValueError(f"horizon {spec.name!r} training labels leak into calibration")
        if int(maturity[calibration].max()) > train_cutoff:
            raise ValueError(f"horizon {spec.name!r} calibration labels exceed the cutoff")
        train_classes = joint_outcomes(levels[train], target[train])
        class_count = int(np.unique(train_classes).size)
        if class_count < 2:
            raise ValueError(f"horizon {spec.name!r} needs at least two joint classes")
        selected = select_lean_variant_columns(
            values[train], train_classes, names, variant,
            max_corr=max_corr, threads=threads,
        )
        columns = np.asarray(selected, dtype=int)
        columns = columns[columns < values.shape[1]]
        if not columns.size:
            raise ValueError(f"horizon {spec.name!r} selected no columns")
        classifier = lgb.LGBMClassifier(
            objective="multiclass", num_class=class_count, n_estimators=48,
            **_tree_parameters(train.size, threads),
        ).fit(values[np.ix_(train, columns)], train_classes)
        artifact_name = f"lightgbm-{spec.name}.txt"
        classifier.booster_.save_model(str(out_dir / artifact_name))
        history_name = f"bubble-history-{spec.name}.npz"
        np.savez(out_dir / history_name, basis=levels[mature], target=target[mature])
        cal_prior = _joint_from_forecast(
            levels[calibration],
            forecast_transitions(
                levels[calibration], np.zeros(calibration.size), levels[train], target[train]
            ),
        )
        raw = classifier.booster_.predict(
            values[np.ix_(calibration, columns)], num_threads=threads
        )
        direct = _constrain_probabilities(raw, classifier.classes_, levels[calibration], cal_prior)
        weight = _calibration_weight(
            cal_prior, direct, joint_outcomes(levels[calibration], target[calibration])
        )
        models[spec.name] = {
            "artifact": artifact_name,
            "historical_baseline": history_name,
            "engine": "lightgbm",
            "engine_version": str(lgb.__version__),
            "feature_names": [names[int(column)] for column in columns],
            "class_codes": [int(code) for code in classifier.classes_],
            "model_probability_weight": float(weight),
            "train_rows": int(train.size),
            "calibration_rows": int(calibration.size),
            "latest_training_label_maturity": int(maturity[train].max()),
            "latest_calibration_label_maturity": int(maturity[calibration].max()),
            "top_features": _top_feature_entries(classifier.booster_, columns, names),
        }
        cutoffs.append(train_cutoff)
    manifest = {
        "schema_version": FORWARD_MANIFEST_SCHEMA,
        "variant": str(variant),
        "market_inputs": ["offers", "quotes"],
        "reference_policy": BUBBLE_REFERENCE_POLICY,
        "closed_bar_history_cutoff_epoch": int(max(cutoffs)) if cutoffs else 0,
        "feature_columns": len(names),
        "horizons": [spec.name for spec in specs],
        "models": models,
    }
    write_json(manifest, out_dir / FORWARD_MANIFEST_FILENAME, compact=False)
    return manifest



def freeze_bubble_forward_snapshot_from_npz(
    npz_path: Path | str,
    *,
    output_dir: Path | str,
    horizons: Sequence[str] = DEFAULT_FORWARD_HORIZONS,
    variant: str = "quote_spreads_only",
    max_corr: float = 0.95,
    threads: int = 4,
    cutoff_epoch: int | None = None,
) -> dict[str, Any]:
    """Freeze a snapshot from a cached feature matrix."""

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
            if target_key not in data.files or maturity_key not in data.files:
                raise ValueError(f"cached matrix lacks {target_key}/{maturity_key}")
            targets[spec.name] = np.asarray(data[target_key], dtype=float)
            maturities[spec.name] = np.asarray(data[maturity_key], dtype=np.int64)
    return freeze_bubble_forward_snapshot_from_arrays(
        origins, basis, matrix, names, targets, maturities,
        output_dir=output_dir, horizons=tuple(spec.name for spec in specs),
        variant=variant, max_corr=max_corr, threads=threads, cutoff_epoch=cutoff_epoch,
    )


def freeze_bubble_forward_snapshot(
    replay: MarketReplay,
    *,
    output_dir: Path | str,
    horizons: Sequence[str] = DEFAULT_FORWARD_HORIZONS,
    variant: str = "quote_spreads_only",
    max_corr: float = 0.95,
    threads: int = 4,
    cutoff_epoch: int | None = None,
    book_seeds: Sequence[BookSeed] = (),
) -> dict[str, Any]:
    """Freeze a snapshot from the observed-reference market replay."""

    dataset, reference, _, candidates, cutoff = prepare_bubble_market_inputs(
        replay, book_seeds=book_seeds
    )
    origins = np.asarray(dataset.bar_end_epoch, dtype=np.int64)
    prices = np.asarray(dataset.bar_price_toman, dtype=float)
    basis = np.full(origins.size, np.nan)
    valid = np.isfinite(reference.parity) & np.isfinite(prices) & (prices > 0)
    basis[valid] = BPS * np.log(prices[valid] / reference.parity[valid])
    names = (*CONTROL_COLUMNS, *candidates.columns)
    matrix = np.column_stack((
        basis.astype(np.float32),
        (basis - _causal_center(origins, basis)).astype(np.float32),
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
    return freeze_bubble_forward_snapshot_from_arrays(
        origins, basis, matrix, names, targets, maturities,
        output_dir=output_dir, horizons=tuple(spec.name for spec in specs),
        variant=variant, max_corr=max_corr, threads=threads,
        cutoff_epoch=cutoff_epoch,
    )



def _read_snapshot_document(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ValueError(f"snapshot manifest is unreadable: {path.name}") from exc
    if not isinstance(data, dict):
        raise ValueError("snapshot manifest must be a JSON object")
    return data


def load_forward_snapshot(
    snapshot_dir: Path | str, *, label: str | None = None
) -> LoadedForwardSnapshot:
    """Load either the Stage 8 manifest or a legacy Codex snapshot."""

    target = Path(snapshot_dir).expanduser()
    if target.is_dir():
        directory = target
        manifest_path = directory / FORWARD_MANIFEST_FILENAME
        if not manifest_path.is_file():
            manifest_path = directory / LEGACY_MANIFEST_FILENAME
        if not manifest_path.is_file():
            raise ValueError(
                f"snapshot directory has no {FORWARD_MANIFEST_FILENAME} "
                f"or {LEGACY_MANIFEST_FILENAME}"
            )
    elif target.is_file():
        manifest_path = target
        directory = target.parent
    else:
        raise ValueError(f"snapshot path does not exist: {target}")
    data = _read_snapshot_document(manifest_path)

    raw_models = data.get("models")
    legacy_model = data.get("model_15m")
    if isinstance(raw_models, Mapping) and raw_models:
        models = {
            str(name): dict(entry)
            for name, entry in raw_models.items()
            if isinstance(entry, Mapping)
        }
        if len(models) != len(raw_models):
            raise ValueError("every snapshot model entry must be an object")
        schema_version = str(data.get("schema_version") or FORWARD_MANIFEST_SCHEMA)
        variant = str(data.get("variant") or "unknown")
    elif isinstance(legacy_model, Mapping):
        models = {"15m": dict(legacy_model)}
        schema_version = str(data.get("schema_version") or "codex-forward-snapshot-v1")
        variant = str(data.get("variant") or "codex_full")
    else:
        raise ValueError("snapshot manifest has no models")
    if not models:
        raise ValueError("snapshot manifest has no models")

    market_inputs = tuple(str(item) for item in data.get("market_inputs", ()))
    if market_inputs != ("offers", "quotes"):
        raise ValueError("snapshot market_inputs must be ('offers', 'quotes')")

    raw_cutoff = data.get("closed_bar_history_cutoff_epoch")
    if raw_cutoff is None:
        raw_cutoff = data.get("cutoff_epoch")
    if raw_cutoff is None:
        raw_cutoff = max(
            int(entry.get("latest_calibration_label_maturity", 0))
            for entry in models.values()
        )
    cutoff = int(raw_cutoff)

    for horizon, model in models.items():
        for key in ("artifact", "historical_baseline"):
            if key not in model:
                raise ValueError(f"snapshot model {horizon!r} lacks {key}")
            if not (directory / str(model[key])).is_file():
                raise ValueError(
                    f"snapshot model {horizon!r} {key} is missing from the directory"
                )
        if "latest_training_label_maturity" not in model:
            raise ValueError(f"snapshot model {horizon!r} lacks a training maturity")
        if "latest_calibration_label_maturity" not in model:
            raise ValueError(f"snapshot model {horizon!r} lacks a calibration maturity")
        train_maturity = int(model["latest_training_label_maturity"])
        calibration_maturity = int(model["latest_calibration_label_maturity"])
        if not train_maturity < calibration_maturity <= cutoff:
            raise ValueError(
                f"snapshot model {horizon!r} violates "
                "latest_training_label_maturity < latest_calibration_label_maturity "
                "<= closed_bar_history_cutoff_epoch"
            )

    snapshot_label = label or data.get("variant") or directory.name
    return LoadedForwardSnapshot(
        label=str(snapshot_label),
        snapshot_dir=directory,
        schema_version=schema_version,
        variant=variant,
        closed_bar_history_cutoff_epoch=cutoff,
        reference_policy=str(data.get("reference_policy") or BUBBLE_REFERENCE_POLICY),
        market_inputs=market_inputs,
        models=models,
    )


def parse_snapshot_arg(raw: str) -> tuple[str | None, Path]:
    """Parse ``label=/path`` or ``/path`` from the command line."""

    text = str(raw)
    if "=" in text and not Path(text).exists():
        label, path = text.split("=", 1)
        cleaned = label.strip()
        return (cleaned or None), Path(path.strip())
    return None, Path(text)



def _snapshot_input_matrix(
    snapshot: LoadedForwardSnapshot,
    horizon: str,
    columns: Mapping[str, np.ndarray],
    session: np.ndarray,
) -> tuple[np.ndarray, list[str], list[str]]:
    """Align one frozen feature list with the causal candidate columns."""

    model = snapshot.models[horizon]
    feature_names = [str(name) for name in model.get("feature_names", ())]
    if not feature_names:
        raise ValueError(f"snapshot {snapshot.label!r} model {horizon!r} has no features")
    values = np.empty((session.size, len(feature_names)), dtype=float)
    missing: list[str] = []
    for position, name in enumerate(feature_names):
        source = columns.get(name)
        if source is None:
            missing.append(name)
            values[:, position] = 0.0 if "__then__" in name else np.nan
        else:
            values[:, position] = np.asarray(source, dtype=float)[session]
    return values, feature_names, missing


def _baseline_joint(
    snapshot: LoadedForwardSnapshot,
    horizon: str,
    basis: np.ndarray,
    session: np.ndarray,
) -> np.ndarray:
    """The frozen ``past_state`` prior that the booster is blended with."""

    model = snapshot.models[horizon]
    path = snapshot.snapshot_dir / str(model["historical_baseline"])
    with np.load(path, allow_pickle=False) as data:
        history_basis = np.asarray(data["basis"], dtype=float)
        history_target = np.asarray(data["target"], dtype=float)
    if not history_basis.size or history_basis.size != history_target.size:
        raise ValueError(f"snapshot {snapshot.label!r} history is empty")
    prior = _joint_from_forecast(
        basis[session],
        forecast_transitions(
            basis[session], np.zeros(session.size), history_basis, history_target
        ),
    )
    if not np.allclose(prior.sum(axis=(1, 2)), 1.0, atol=1e-12):
        raise ValueError(
            f"snapshot {snapshot.label!r} history probabilities must sum to 1.0"
        )
    return prior


def _prediction_entry(joint: np.ndarray, row: int) -> dict[str, Any]:
    marginal = joint[row].sum(axis=1)
    sign = joint[row].sum(axis=0)
    return {
        "most_likely_transition": TRANSITIONS[int(np.argmax(marginal))],
        "transition_probabilities": {
            name: float(value) for name, value in zip(TRANSITIONS, marginal)
        },
        "negative_probability": float(sign[0]),
        "positive_probability": float(sign[2]),
    }


def _safe_max_diff(
    own_values: np.ndarray, cached_values: np.ndarray
) -> tuple[float, bool]:
    """Compare arrays with equal_nan semantics without emitting NaN into JSON."""

    own_arr = np.asarray(own_values, dtype=float)
    cached_arr = np.asarray(cached_values, dtype=float)
    own_nan = np.isnan(own_arr)
    cached_nan = np.isnan(cached_arr)
    if not np.array_equal(own_nan, cached_nan):
        both_finite = np.isfinite(own_arr) & np.isfinite(cached_arr)
        diff = (
            float(np.max(np.abs(own_arr[both_finite] - cached_arr[both_finite])))
            if both_finite.any()
            else 0.0
        )
        return diff, False
    both_finite = np.isfinite(own_arr) & np.isfinite(cached_arr)
    if not both_finite.any():
        return 0.0, bool(np.array_equal(own_nan, cached_nan))
    diff = float(np.max(np.abs(own_arr[both_finite] - cached_arr[both_finite])))
    matches = bool(np.allclose(own_arr, cached_arr, atol=1e-4, rtol=1e-4, equal_nan=True))
    return diff, matches


def _overlap_parity(
    snapshot: LoadedForwardSnapshot,
    origins: np.ndarray,
    basis: np.ndarray,
    columns: Mapping[str, np.ndarray],
    overlap_npz_path: Path | str,
) -> dict[str, Any]:
    """Verify that the cached overlap matrix reproduces this replay exactly."""

    with np.load(Path(overlap_npz_path), allow_pickle=False) as data:
        cached_origins = np.asarray(data["origins"], dtype=np.int64)
        cached_basis = np.asarray(data["basis"], dtype=float)
        cached_names = (
            [str(name) for name in np.asarray(data["feature_names"]).tolist()]
            if "feature_names" in data.files else []
        )
        cached_matrix = (
            np.asarray(data["matrix"], dtype=float) if "matrix" in data.files else None
        )
    cutoff = int(snapshot.closed_bar_history_cutoff_epoch)
    window = np.flatnonzero(
        (origins >= cutoff - OVERLAP_WINDOW_SECONDS) & (origins <= cutoff)
    )
    common, own_positions, cached_positions = np.intersect1d(
        origins[window], cached_origins, assume_unique=False, return_indices=True
    )
    verified = int(common.size)
    report: dict[str, Any] = {
        "verified_bars": verified,
        "basis_max_abs_diff": 0.0,
        "active_feature_max_abs_diff": 0.0,
        "mismatched_features": [],
        "parity_ok": False,
    }
    if not verified:
        return report
    own = window[own_positions]
    basis_diff, basis_match = _safe_max_diff(basis[own], cached_basis[cached_positions])
    active: list[str] = []
    cached_index = {name: index for index, name in enumerate(cached_names)}
    for model in snapshot.models.values():
        names_list = [str(name) for name in model.get("feature_names", ())]
        artifact_path = snapshot.snapshot_dir / str(model["artifact"])
        if artifact_path.is_file() and names_list:
            booster = lgb.Booster(model_file=str(artifact_path))
            split = np.asarray(booster.feature_importance(importance_type="split"))
            selected_names = (
                [names_list[int(idx)] for idx in np.flatnonzero(split)]
                if split.size == len(names_list) and np.any(split > 0)
                else names_list
            )
        else:
            selected_names = names_list
        for text in selected_names:
            if text in columns and text in cached_index and text not in active:
                active.append(text)
    mismatched: list[str] = []
    feature_diff = 0.0
    if cached_matrix is not None:
        for name in active:
            position = cached_index[name]
            own_values = np.asarray(columns[name], dtype=float)[own]
            cached_values = cached_matrix[cached_positions, position]
            difference, matches = _safe_max_diff(own_values, cached_values)
            feature_diff = max(feature_diff, difference)
            if not matches:
                mismatched.append(name)
    report.update({
        "basis_max_abs_diff": float(basis_diff),
        "active_feature_max_abs_diff": float(feature_diff),
        "mismatched_features": mismatched[:20],
        "parity_ok": bool(
            verified > 0 and basis_match and basis_diff <= 1e-4 and feature_diff <= 1e-3 and not mismatched
        ),
    })
    return report



def _method_scores(
    methods: Mapping[str, np.ndarray],
    names: Sequence[str],
    positions: Sequence[int],
    origin_basis: np.ndarray,
    changes: np.ndarray,
) -> dict[str, dict[str, Any]]:
    """Transition, exact-sign and top-outcome losses over the same rows."""

    selected = np.asarray(list(positions), dtype=int)
    if not selected.size:
        return {
            name: {
                "transition_brier": 0.0,
                "exact_sign_brier": 0.0,
                "correct_top_transition_rows": 0,
            }
            for name in names
        }
    row_basis = np.asarray(origin_basis, dtype=float)[selected]
    row_changes = np.asarray(changes, dtype=float)[selected]
    actual = transition_classes(row_basis, row_changes)
    final = row_basis + row_changes
    observed_positive = final > 0
    observed_negative = final < 0
    result: dict[str, dict[str, Any]] = {}
    for name in names:
        joint = methods[name][selected]
        marginal = joint.sum(axis=2)
        sign = joint.sum(axis=1)
        sign_error = (
            np.square(sign[:, 2] - observed_positive)
            + np.square(sign[:, 0] - observed_negative)
        ) / 2
        result[name] = {
            "transition_brier": float(np.mean(brier_rows(marginal, actual))),
            "exact_sign_brier": float(np.mean(sign_error)),
            "correct_top_transition_rows": int(np.sum(np.argmax(marginal, axis=1) == actual)),
        }
    return result


def _verify_existing_report(
    existing: Mapping[str, Any], current: Mapping[str, Any],
) -> None:
    """Refuse to rewrite a report whose earlier predictions or actuals moved."""

    prior_horizons = existing.get("horizons", {})
    fresh_horizons = current.get("horizons", {})
    if not isinstance(prior_horizons, Mapping) or not isinstance(fresh_horizons, Mapping):
        raise ValueError("existing forward report has no horizon blocks")
    for horizon, prior_block in prior_horizons.items():
        if horizon not in fresh_horizons:
            continue
        if not isinstance(prior_block, Mapping):
            raise ValueError(f"existing forward report horizon {horizon!r} is malformed")
        fresh_rows = {
            int(row["origin_epoch"]): row
            for row in fresh_horizons[horizon].get("rows", ())
        }
        for prior_row in prior_block.get("rows", ()):
            origin = int(prior_row["origin_epoch"])
            fresh_row = fresh_rows.get(origin)
            if fresh_row is None:
                raise ValueError(
                    f"existing forward prediction for {horizon} at {origin} disappeared"
                )
            for method, prior_prediction in prior_row.get("predictions", {}).items():
                fresh_prediction = fresh_row.get("predictions", {}).get(method)
                if fresh_prediction is None:
                    raise ValueError(
                        f"existing forward method {method!r} at {origin} disappeared"
                    )
                if (
                    prior_prediction["most_likely_transition"]
                    != fresh_prediction["most_likely_transition"]
                ):
                    raise ValueError(
                        f"existing forward prediction changed at {horizon}/{origin}/{method}"
                    )
                for name, value in prior_prediction["transition_probabilities"].items():
                    fresh_value = fresh_prediction["transition_probabilities"].get(name)
                    if fresh_value is None or abs(float(value) - float(fresh_value)) > 1e-12:
                        raise ValueError(
                            f"existing forward transition probability changed at "
                            f"{horizon}/{origin}/{method}"
                        )
                for key in ("negative_probability", "positive_probability"):
                    if abs(
                        float(prior_prediction[key]) - float(fresh_prediction[key])
                    ) > 1e-12:
                        raise ValueError(
                            f"existing forward sign probability changed at "
                            f"{horizon}/{origin}/{method}"
                        )
            for key in ("actual_change_bps", "target_epoch"):
                if key not in prior_row:
                    continue
                if key not in fresh_row:
                    raise ValueError(
                        f"existing forward actual {key} disappeared at {horizon}/{origin}"
                    )
                if not np.isclose(
                    float(prior_row[key]), float(fresh_row[key]),
                    atol=1e-7, rtol=1e-10,
                ):
                    raise ValueError(
                        f"existing forward actual {key} changed at {horizon}/{origin}"
                    )
            for key in ("actual_final_sign", "actual_transition"):
                if key in prior_row and prior_row[key] != fresh_row.get(key):
                    raise ValueError(
                        f"existing forward actual {key} changed at {horizon}/{origin}"
                    )



def _score_horizon(
    origins: np.ndarray,
    basis: np.ndarray,
    session: np.ndarray,
    columns: Mapping[str, np.ndarray],
    snapshots: Sequence[LoadedForwardSnapshot],
    horizon: str,
    *,
    cutoff: int,
    threads: int,
) -> dict[str, Any]:
    """Score every frozen method on one horizon's session rows."""

    spec = HORIZON_BY_NAME[horizon]
    labels = label_bubble_changes(origins, basis, spec, closed_cutoff=cutoff)
    methods: dict[str, np.ndarray] = {}
    details: dict[str, Any] = {}
    baselines: dict[int, np.ndarray] = {}
    for snapshot in snapshots:
        if horizon not in snapshot.models:
            continue
        model = snapshot.models[horizon]
        prior = _baseline_joint(snapshot, horizon, basis, session)
        cutoff_key = int(snapshot.closed_bar_history_cutoff_epoch)
        known = baselines.get(cutoff_key)
        if known is not None and not np.allclose(known, prior, atol=1e-12, rtol=0):
            raise ValueError(
                f"snapshots sharing cutoff {cutoff_key} disagree on the historical baseline"
            )
        baselines[cutoff_key] = prior
        values, feature_names, missing = _snapshot_input_matrix(
            snapshot, horizon, columns, session
        )
        class_codes = np.asarray(model.get("class_codes", ()), dtype=int)
        if not class_codes.size:
            raise ValueError(f"snapshot {snapshot.label!r} model {horizon!r} has no class codes")
        booster = lgb.Booster(
            model_file=str(snapshot.snapshot_dir / str(model["artifact"]))
        )
        raw = np.asarray(booster.predict(values, num_threads=threads), dtype=float)
        if raw.ndim == 1:
            raw = raw.reshape(-1, 1)
        direct = _constrain_probabilities(raw, class_codes, basis[session], prior)
        weight = float(model.get("model_probability_weight", 0.0))
        weight = min(max(weight, 0.0), 1.0)
        methods[snapshot.label] = weight * direct + (1.0 - weight) * prior
        details[snapshot.label] = {
            "kind": "model",
            "snapshot": snapshot.label,
            "train_cutoff": cutoff_key,
            "direct_weight": weight,
            "feature_count": len(feature_names),
            "missing_columns": missing,
        }
    single_cutoff = len(baselines) == 1
    for cutoff_key, prior in baselines.items():
        method = "historical_state" if single_cutoff else f"historical_state_{cutoff_key}"
        methods[method] = prior
        details[method] = {
            "kind": "historical_state",
            "snapshot": None,
            "train_cutoff": cutoff_key,
            "direct_weight": None,
            "feature_count": 0,
            "missing_columns": [],
        }
    ordered_methods = sorted(methods)


    rows: list[dict[str, Any]] = []
    completed_positions: list[int] = []
    for position, index in enumerate(session):
        predictions = {
            name: _prediction_entry(methods[name], position) for name in ordered_methods
        }
        row: dict[str, Any] = {
            "origin_epoch": int(origins[index]),
            "maturity_epoch": int(labels.maturity_epoch[index]),
            "bubble_at_origin_bps": float(basis[index]),
            "predictions": predictions,
        }
        change = float(labels.change_bps[index])
        if np.isfinite(change):
            completed_positions.append(position)
            target_position = int(labels.target_positions[index])
            final = float(basis[index] + change)
            row.update({
                "actual_change_bps": change,
                "target_epoch": int(origins[target_position]),
                "actual_final_sign": -1 if final < 0 else (1 if final > 0 else 0),
                "actual_transition": TRANSITIONS[
                    int(transition_classes(np.asarray([basis[index]]), np.asarray([change]))[0])
                ],
            })
        rows.append(row)

    completed_positions_array = np.asarray(completed_positions, dtype=int)
    completed_indexes = session[completed_positions_array]
    completed_origins = origins[completed_indexes]
    completed_maturity = labels.maturity_epoch[completed_indexes]
    completed_changes = labels.change_bps[completed_indexes]
    windows = list(zip(completed_origins.tolist(), completed_maturity.tolist()))
    expected_windows = nonoverlapping_label_windows(windows)
    nonoverlap_positions: list[int] = []
    last_maturity = -1
    for offset in np.argsort(completed_maturity, kind="stable"):
        position = int(offset)
        if (
            completed_origins[position] >= last_maturity
            and completed_maturity[position] > completed_origins[position]
        ):
            nonoverlap_positions.append(position)
            last_maturity = int(completed_maturity[position])
    if len(nonoverlap_positions) != expected_windows:
        raise ValueError(
            f"nonoverlapping rows for {horizon} ({len(nonoverlap_positions)}) "
            f"disagree with the label windows ({expected_windows})"
        )
    session_nonoverlap = (
        completed_positions_array[np.asarray(nonoverlap_positions, dtype=int)]
        if nonoverlap_positions
        else np.empty(0, dtype=int)
    )
    session_basis = basis[session]
    session_changes = labels.change_bps[session]
    completed_basis = basis[completed_indexes]
    all_scores = _method_scores(
        methods, ordered_methods, completed_positions_array,
        session_basis, session_changes,
    )
    nonoverlap_scores = _method_scores(
        methods, ordered_methods, session_nonoverlap,
        session_basis, session_changes,
    )
    event_scores = _event_scores(
        completed_basis, joint_outcomes(completed_basis, completed_changes),
        {name: methods[name][completed_positions_array] for name in ordered_methods},
        completed_origins, completed_maturity,
    )
    return {
        "nominal_seconds": spec.seconds,
        "tolerance_seconds": spec.tolerance_seconds,
        "session_rows": int(session.size),
        "matured_rows": int(completed_positions_array.size),
        "windows": len(windows),
        "nonoverlapping_rows": len(nonoverlap_positions),
        "latest_maturity_epoch": (
            int(completed_maturity.max()) if completed_maturity.size else None
        ),
        "methods": ordered_methods,
        "method_details": details,
        "rows": rows,
        "all_matured_scores": all_scores,
        "nonoverlapping_scores": nonoverlap_scores,
        "event_brier": event_scores,
    }


def _horizon_coverage(
    origins: np.ndarray, basis: np.ndarray, cutoff: int,
) -> dict[str, Any]:
    coverage: dict[str, Any] = {}
    for name in FORWARD_HORIZONS:
        spec = HORIZON_BY_NAME[name]
        labels = label_bubble_changes(origins, basis, spec, closed_cutoff=cutoff)
        matured = np.flatnonzero(np.isfinite(labels.change_bps))
        coverage[name] = {
            "matured_origin_rows": int(matured.size),
            "nonoverlapping_windows": nonoverlapping_label_windows(
                list(zip(origins[matured], labels.maturity_epoch[matured]))
            ),
            "earliest_possible_maturity_epoch": (
                int(origins[0] + spec.maturity_seconds) if origins.size else 0
            ),
        }
    return coverage



def score_forward_snapshots(
    replay: MarketReplay,
    snapshots: Sequence[LoadedForwardSnapshot],
    *,
    session_start_epoch: int,
    overlap_npz_path: Path | str | None = None,
    existing_report_path: Path | str | None = None,
    threads: int = 4,
    book_seeds: Sequence[BookSeed] = (),
) -> dict[str, Any]:
    """Score every frozen snapshot on the same causal forward session."""

    if not snapshots:
        raise ValueError("at least one frozen snapshot is required")
    seen: set[str] = set()
    for snapshot in snapshots:
        if snapshot.label in seen:
            raise ValueError(f"duplicate snapshot label: {snapshot.label!r}")
        seen.add(snapshot.label)
        for horizon in snapshot.models:
            if horizon not in HORIZON_BY_NAME:
                raise ValueError(f"unknown snapshot horizon: {horizon!r}")

    dataset, reference, _, candidates, cutoff = prepare_bubble_market_inputs(
        replay, book_seeds=book_seeds
    )
    origins = np.asarray(dataset.bar_end_epoch, dtype=np.int64)
    prices = np.asarray(dataset.bar_price_toman, dtype=float)
    basis = np.full(origins.size, np.nan)
    valid = np.isfinite(reference.parity) & np.isfinite(prices) & (prices > 0)
    basis[valid] = BPS * np.log(prices[valid] / reference.parity[valid])
    columns: dict[str, np.ndarray] = {
        CONTROL_COLUMNS[0]: basis.astype(np.float32),
        CONTROL_COLUMNS[1]: (basis - _causal_center(origins, basis)).astype(np.float32),
        **candidates.columns,
    }
    session = np.flatnonzero((origins > int(session_start_epoch)) & np.isfinite(basis))
    if session.size == 0:
        raise ValueError("no comparable closed bars exist after the session start")
    first_session_origin = int(origins[session[0]])
    for snapshot in snapshots:
        if int(snapshot.closed_bar_history_cutoff_epoch) >= first_session_origin:
            raise ValueError(
                f"snapshot {snapshot.label!r} cutoff must precede the session start"
            )

    overlap: dict[str, Any] = {}
    if overlap_npz_path is not None:
        for snapshot in snapshots:
            overlap[snapshot.label] = _overlap_parity(
                snapshot, origins, basis, columns, overlap_npz_path
            )

    horizons_present = sorted({horizon for snapshot in snapshots for horizon in snapshot.models})
    horizons: dict[str, Any] = {}
    for horizon in horizons_present:
        horizons[horizon] = _score_horizon(
            origins, basis, session, columns, snapshots, horizon,
            cutoff=int(cutoff), threads=threads,
        )

    report = {
        "schema_version": FORWARD_SCORE_SCHEMA,
        "session_start_epoch": int(session_start_epoch),
        "data_cutoff_epoch": int(cutoff),
        "closed_bars": int(origins.size),
        "session_rows": int(session.size),
        "market_inputs": ["offers", "quotes"],
        "reference_policy": BUBBLE_REFERENCE_POLICY,
        "snapshots": [
            {
                "label": snapshot.label,
                "variant": snapshot.variant,
                "schema_version": snapshot.schema_version,
                "closed_bar_history_cutoff_epoch": int(
                    snapshot.closed_bar_history_cutoff_epoch
                ),
                "horizons": sorted(snapshot.models),
                "market_inputs": list(snapshot.market_inputs),
            }
            for snapshot in snapshots
        ],
        "overlap_parity": overlap,
        "horizons": horizons,
        "horizon_coverage": _horizon_coverage(origins, basis, int(cutoff)),
    }
    if existing_report_path is not None:
        existing = _read_snapshot_document(Path(existing_report_path))
        _verify_existing_report(existing, report)
    return report

