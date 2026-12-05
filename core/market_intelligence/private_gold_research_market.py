"""Market-only research lane for private melted gold.

This lane is *data- and code-isolated* from the news lane: it receives market
offers and external quotes only, computes the causal feature matrix with the
shared builder, and never reads, imports or accepts a news object.  Its output
is therefore identical when the news input is supplied, deleted, changed,
duplicated or delayed.

It produces:

* multi-horizon (``15m``/``2h``/``24h``/``7d``) walk-forward forecasts of the
  Toman-per-mesghal price with persistence and causal-trend baselines scored on
  exactly the same held-out origins;
* honest coverage bookkeeping (origins, folds, finite labels, evaluation
  windows) with per-horizon abstention instead of a manufactured number;
* prediction intervals fitted from *prior* held-out residuals, with the measured
  empirical coverage;
* separated factor evidence: relative permutation importance (a description of
  the model) and a day-block paired-loss ablation (a measured effect), plus a
  discovery-only association table.  Nothing here is evidence that any person
  colluded or manipulated the market.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
import math
from typing import Any, Mapping, Sequence

import lightgbm as lgb
import numpy as np
from scipy.stats import spearmanr

from core.market_intelligence.private_gold_factor_features import (
    BPS,
    CausalBarDataset,
    DAY_OF_YEAR_FEATURES,
    FAMILY_FEATURE_NAMES,
    FEATURE_FAMILIES,
    FULL_FEATURE_NAMES,
    forward_target_positions,
    returns_bps,
)
from core.market_intelligence.private_gold_factor_model import (
    _fit,
    _lgbm,
    jsonable,
    regression_metrics,
)
from core.market_intelligence.private_gold_research_core import (
    DEFAULT_FOLD_COUNT,
    DEFAULT_MIN_EVAL_ROWS,
    DEFAULT_MIN_FIT_ROWS,
    HorizonSpec,
    MAX_ABS_FORECAST_BPS,
    MIN_EVIDENCE_DAYS,
    MIN_EVIDENCE_ROWS,
    RESEARCH_HORIZONS,
    SHORT_COVERAGE_MAX_DAYS,
    bootstrap_mean_ci,
    causal_trend_bps,
    clip_forecast_bps,
    day_blocks,
    directional_accuracy,
    expanding_folds,
    mean_standard_error,
    nonoverlapping_label_windows,
    permute_day_blocks,
    price_from_bps,
    quantile_abs,
    resolve_horizons,
    tehran_day_index,
)

MARKET_LANE_VERSION = "private-gold-market-lane-v1"

DEFAULT_MARKET_ESTIMATORS = 90
EVIDENCE_PERMUTATIONS = 3
EVIDENCE_SEED = 20_260_805
INTERVAL_LEVEL = 0.80

STATUS_OK = "OK"
STATUS_INSUFFICIENT_COVERAGE = "INSUFFICIENT_COVERAGE"
STATUS_MODEL_FIT_FAILED = "MODEL_FIT_FAILED"
STATUS_BASE_UNAVAILABLE = "BASE_PRICE_UNAVAILABLE"

BASELINE_PERSISTENCE = "persistence"
BASELINE_TREND = "causal_trend_1h"
MODEL_NAME = "lightgbm_causal_market"
MIN_POLICY_IMPROVEMENT = 0.005
MIN_POLICY_POSITIVE_FOLDS = 2


@dataclass(frozen=True, slots=True)
class HorizonTarget:
    spec: HorizonSpec
    values_bps: tuple[float, ...]
    target_epoch: tuple[int, ...]
    maturity_epoch: tuple[int, ...]

    @property
    def name(self) -> str:
        return self.spec.name


@dataclass(frozen=True, slots=True)
class MarketOriginDataset:
    """Aligned origins, base prices, features and labels for one replay."""

    bar_seconds: int
    span_days: float
    feature_names: tuple[str, ...]
    excluded_features: tuple[str, ...]
    origins: tuple[int, ...]
    base_price_toman: tuple[float, ...]
    parity_price_toman: tuple[float, ...]
    eligible_offer_count: tuple[int, ...]
    day_index: tuple[int, ...]
    features: np.ndarray
    labels: Mapping[str, HorizonTarget]

    def __len__(self) -> int:
        return len(self.origins)

    def horizon(self, name: str) -> HorizonTarget:
        try:
            return self.labels[name]
        except KeyError as exc:  # pragma: no cover - defensive
            raise KeyError(f"unknown horizon: {name}") from exc


def build_market_origins(dataset: CausalBarDataset) -> MarketOriginDataset:
    """Turn causal bars into origin rows with actual-target-bar labels."""

    origins = tuple(int(epoch) for epoch in dataset.bar_end_epoch)
    span_days = (origins[-1] - origins[0]) / 86_400.0 if len(origins) > 1 else 0.0
    excluded = (
        tuple(DAY_OF_YEAR_FEATURES) if span_days < SHORT_COVERAGE_MAX_DAYS else ()
    )
    feature_names = tuple(
        name for name in FULL_FEATURE_NAMES if name not in excluded
    )
    if len(origins) == 0:
        features = np.zeros((0, len(feature_names)), dtype=np.float64)
    else:
        features = np.asarray(
            dataset.feature_matrix(feature_names), dtype=np.float64
        )
        features[~np.isfinite(features)] = np.nan
        if not excluded:
            ready_epoch = origins[0] + int(SHORT_COVERAGE_MAX_DAYS * 86_400)
            warmup_rows = np.searchsorted(origins, ready_epoch)
            calendar_columns = [feature_names.index(name) for name in DAY_OF_YEAR_FEATURES]
            features[:warmup_rows, calendar_columns] = np.nan
    base_prices = tuple(float(value) for value in dataset.bar_price_toman)
    labels: dict[str, HorizonTarget] = {}
    for spec in RESEARCH_HORIZONS:
        positions = forward_target_positions(
            origins, spec.seconds, spec.tolerance_seconds
        )
        values: list[float] = []
        target_epochs: list[int] = []
        maturities: list[int] = []
        for row, position in enumerate(positions):
            origin = origins[row]
            if (
                position < 0
                or origins[position] <= origin
                or base_prices[row] <= 0.0
            ):
                values.append(float("nan"))
                target_epochs.append(-1)
                maturities.append(-1)
                continue
            target = origins[position]
            maturity = origin + spec.maturity_seconds
            values.append(
                returns_bps(base_prices[position], base_prices[row])
                if maturity <= origins[-1]
                else float("nan")
            )
            target_epochs.append(int(target))
            maturities.append(maturity)
        labels[spec.name] = HorizonTarget(
            spec=spec,
            values_bps=tuple(values),
            target_epoch=tuple(target_epochs),
            maturity_epoch=tuple(maturities),
        )
    return MarketOriginDataset(
        bar_seconds=int(dataset.bar_seconds),
        span_days=float(span_days),
        feature_names=feature_names,
        excluded_features=excluded,
        origins=origins,
        base_price_toman=base_prices,
        parity_price_toman=tuple(
            float(value) for value in dataset.parity_price_toman
        ),
        eligible_offer_count=tuple(
            int(value) for value in dataset.eligible_offer_count
        ),
        day_index=tuple(tehran_day_index(epoch) for epoch in origins),
        features=features,
        labels=labels,
    )


@dataclass(frozen=True, slots=True)
class OofRow:
    """One held-out market prediction, the shared join key for the blend."""

    origin_index: int
    origin_epoch: int
    day_index: int
    fold_index: int
    base_price_toman: float
    predicted_bps: float
    realized_bps: float
    target_epoch: int
    maturity_epoch: int

    def as_dict(self) -> dict[str, Any]:
        return {
            "origin_index": int(self.origin_index),
            "origin_epoch": int(self.origin_epoch),
            "day_index": int(self.day_index),
            "fold_index": int(self.fold_index),
            "base_price_toman": float(self.base_price_toman),
            "predicted_bps": float(self.predicted_bps),
            "realized_bps": float(self.realized_bps),
            "target_epoch": self.target_epoch,
            "maturity_epoch": self.maturity_epoch,
        }


@dataclass(frozen=True, slots=True)
class MarketLaneResult:
    report: dict[str, Any]
    oof: Mapping[str, tuple[OofRow, ...]]
    models: Mapping[str, lgb.LGBMRegressor]
    latest: Mapping[str, dict[str, Any]]
    dataset: MarketOriginDataset


def research_model(*, n_estimators: int) -> lgb.LGBMRegressor:
    """Small, deterministic booster that still uses the shared LightGBM setup."""

    return _lgbm(
        {
            "num_leaves": 15,
            "min_child_samples": 20,
            "learning_rate": 0.05,
            "subsample": 0.9,
            "colsample_bytree": 0.9,
            "reg_alpha": 1.0,
            "reg_lambda": 5.0,
        },
        int(n_estimators),
        1,
    )


def _trend_bps(dataset: MarketOriginDataset, row: int) -> float:
    return causal_trend_bps(dataset.origins, dataset.base_price_toman, row)


def _label_coverage(target: HorizonTarget) -> dict[str, Any]:
    selected = [epoch for epoch in target.target_epoch if epoch > 0]
    ready = np.isfinite(target.values_bps)
    return {
        "matured_labels": int(ready.sum()),
        "pending_target_window": len(selected) - int(ready.sum()),
        "rows_without_target_bar": len(target.target_epoch) - len(selected),
        "first_target_epoch": min(selected, default=None),
        "last_target_epoch": max(selected, default=None),
        "maturity_rule": "origin_epoch + horizon_seconds + tolerance_seconds",
    }


def _score(
    predicted_bps: np.ndarray,
    realized_bps: np.ndarray,
    base_price_toman: np.ndarray,
) -> dict[str, Any]:
    """Accuracy in bps and Toman plus directional accuracy on the same rows."""

    metrics = regression_metrics(realized_bps, predicted_bps, base_price_toman)
    accuracy, accuracy_rows = directional_accuracy(predicted_bps, realized_bps)
    usable = np.isfinite(predicted_bps) & np.isfinite(realized_bps)
    return {
        "rows": int(metrics["rows"]),
        "coverage": float(np.mean(usable)) if usable.size else 0.0,
        "mae_bps": float(metrics["mae_bps"]),
        "rmse_bps": float(metrics["rmse_bps"]),
        "mean_bias_bps": float(metrics["mean_bias_bps"]),
        "mae_toman": float(metrics["mae_toman"]),
        "rmse_toman": float(metrics["rmse_toman"]),
        "directional_accuracy": float(accuracy),
        "directional_rows": int(accuracy_rows),
    }


def _fold_interval_rows(
    rows: Sequence[OofRow],
    level: float,
    policies: Mapping[int, dict[str, Any]],
) -> list[dict[str, Any]]:
    """Calibrate each fold's interval on *earlier* held-out residuals only."""

    blocks: list[dict[str, Any]] = []
    by_fold: dict[int, list[OofRow]] = {}
    for row in rows:
        by_fold.setdefault(row.fold_index, []).append(row)
    for fold_index, evaluation in sorted(by_fold.items()):
        start = min(row.origin_epoch for row in evaluation)
        source = policies[fold_index]["forecast_model"]
        prior = [
            row.predicted_bps - row.realized_bps for row in rows
            if row.maturity_epoch < start and policies[row.fold_index]["forecast_model"] == source
        ]
        width = quantile_abs(np.asarray(prior, dtype=np.float64), level)
        if width is not None:
            residuals = np.asarray([row.predicted_bps - row.realized_bps for row in evaluation])
            covered = np.abs(residuals) <= width
            blocks.append(
                {
                    "fold": int(fold_index),
                    "forecast_model": source,
                    "half_width_bps": float(width),
                    "calibration_rows": int(len(prior)),
                    "eval_rows": int(residuals.size),
                    "empirical_coverage": float(np.mean(covered)),
                }
            )
    return blocks


def _forecast_policy(oof: Sequence[OofRow], cutoff: int) -> dict[str, Any]:
    """Choose the tree only after consistent evidence from earlier labels."""

    mature = [row for row in oof if row.maturity_epoch < cutoff]
    deltas: dict[int, float] = {}
    baseline_error = 0.0
    for row in mature:
        persistence_error = abs(row.realized_bps)
        delta = persistence_error - abs(row.predicted_bps - row.realized_bps)
        deltas[row.fold_index] = deltas.get(row.fold_index, 0.0) + delta
        baseline_error += persistence_error
    positive_folds = sum(delta > 0.0 for delta in deltas.values())
    improvement = sum(deltas.values()) / baseline_error if baseline_error else 0.0
    independent_windows = nonoverlapping_label_windows(
        [(row.origin_epoch, row.maturity_epoch) for row in mature]
    )
    use_model = (
        len(mature) >= MIN_EVIDENCE_ROWS
        and positive_folds >= MIN_POLICY_POSITIVE_FOLDS
        and independent_windows >= MIN_POLICY_POSITIVE_FOLDS
        and improvement >= MIN_POLICY_IMPROVEMENT
    )
    return {
        "forecast_model": MODEL_NAME if use_model else BASELINE_PERSISTENCE,
        "calibration_rows": len(mature),
        "nonoverlapping_label_windows": independent_windows,
        "positive_folds_vs_persistence": positive_folds,
        "relative_mae_improvement_vs_persistence": improvement,
        "minimum_improvement": MIN_POLICY_IMPROVEMENT,
        "minimum_positive_folds": MIN_POLICY_POSITIVE_FOLDS,
    }


def _evaluate_horizon(
    dataset: MarketOriginDataset,
    target: HorizonTarget,
    *,
    n_estimators: int,
    min_fit_rows: int,
    min_eval_rows: int,
    max_folds: int,
    interval_level: float,
) -> tuple[
    dict[str, Any],
    tuple[OofRow, ...],
    lgb.LGBMRegressor | None,
    dict[str, Any],
    tuple[tuple[lgb.LGBMRegressor, np.ndarray], ...],
]:
    """Walk-forward fit/predict for one horizon, with honest abstention."""

    spec = target.spec
    epochs = np.asarray(dataset.origins, dtype=np.int64)
    values = np.asarray(target.values_bps, dtype=np.float64)
    maturities = np.asarray(target.maturity_epoch, dtype=np.int64)
    base_prices = np.asarray(dataset.base_price_toman, dtype=np.float64)
    features = dataset.features
    block: dict[str, Any] = {
        "horizon": spec.name,
        "horizon_seconds": int(spec.seconds),
        "tolerance_seconds": int(spec.tolerance_seconds),
        "maturity_seconds": int(spec.maturity_seconds),
        "origin_rows": int(len(dataset)),
        "finite_label_rows": int(np.isfinite(values).sum()),
        "labels": _label_coverage(target),
        "folds": [],
    }
    latest: dict[str, Any] = {
        "status": STATUS_INSUFFICIENT_COVERAGE,
        "origin_epoch": int(epochs[-1]) if epochs.size else None,
        "target_epoch": int(epochs[-1] + spec.seconds) if epochs.size else None,
        "base_price_toman": float(base_prices[-1]) if base_prices.size else None,
        "predicted_return_bps": None,
        "predicted_price_toman": None,
        "interval_half_width_bps": None,
        "interval_price_low_toman": None,
        "interval_price_high_toman": None,
        "reason": "no_held_out_folds",
    }
    block["latest"] = latest
    folds = expanding_folds(
        dataset.origins,
        target.maturity_epoch,
        target.values_bps,
        min_fit_rows=int(min_fit_rows),
        min_eval_rows=int(min_eval_rows),
        max_folds=int(max_folds),
    )
    if not folds:
        block["status"] = STATUS_INSUFFICIENT_COVERAGE
        block["reason"] = "history_too_short_for_purged_walk_forward"
        return block, (), None, latest, ()

    oof: list[OofRow] = []
    scored_folds: list[tuple[lgb.LGBMRegressor, np.ndarray]] = []
    last_model: lgb.LGBMRegressor | None = None
    last_eval_rows: np.ndarray | None = None
    for fold in folds:
        fit_rows = np.asarray(fold.fit_rows, dtype=np.int64)
        eval_rows = np.asarray(fold.eval_rows, dtype=np.int64)
        model = research_model(n_estimators=n_estimators)
        try:
            _fit(model, features[fit_rows], values[fit_rows], None, None, 0)
            predicted = np.asarray(
                model.predict(features[eval_rows]), dtype=np.float64
            )
            if not np.all(np.isfinite(predicted)):
                raise ValueError("market model returned a nonfinite prediction")
            limit = MAX_ABS_FORECAST_BPS[spec.name]
            np.clip(predicted, -limit, limit, out=predicted)
        except Exception as exc:  # noqa: BLE001 - surfaced as a typed state
            block["status"] = STATUS_MODEL_FIT_FAILED
            block["reason"] = f"{type(exc).__name__}: {exc}"
            return block, tuple(oof), None, latest, tuple(scored_folds)
        realized = values[eval_rows]
        fold_block = fold.boundaries(dataset.origins)
        fold_block.update(
            {
                "fit_label_matured_before_eval": bool(
                    np.all(maturities[fit_rows] < fold.eval_start_epoch)
                ),
                "model": _score(predicted, realized, base_prices[eval_rows]),
                "persistence": _score(
                    np.zeros_like(realized), realized, base_prices[eval_rows]
                ),
                "causal_trend_1h": _score(
                    np.asarray(
                        [_trend_bps(dataset, int(row)) for row in eval_rows],
                        dtype=np.float64,
                    ),
                    realized,
                    base_prices[eval_rows],
                ),
            }
        )
        block["folds"].append(fold_block)
        for position, row in enumerate(eval_rows):
            oof.append(
                OofRow(
                    origin_index=int(row),
                    origin_epoch=int(epochs[row]),
                    day_index=int(dataset.day_index[int(row)]),
                    fold_index=int(fold.index),
                    base_price_toman=float(base_prices[row]),
                    predicted_bps=float(predicted[position]),
                    realized_bps=float(realized[position]),
                    target_epoch=target.target_epoch[row],
                    maturity_epoch=target.maturity_epoch[row],
                )
            )
        scored_folds.append((model, eval_rows))
        last_model = model
        last_eval_rows = eval_rows

    if not oof or last_eval_rows is None or last_model is None:
        block["status"] = STATUS_INSUFFICIENT_COVERAGE
        block["reason"] = "no_held_out_predictions"
        return block, (), None, latest, ()

    oof_pred = np.asarray([row.predicted_bps for row in oof], dtype=np.float64)
    oof_true = np.asarray([row.realized_bps for row in oof], dtype=np.float64)
    oof_base = np.asarray([row.base_price_toman for row in oof], dtype=np.float64)
    block["status"] = STATUS_OK
    block["metrics"] = {
        "model": _score(oof_pred, oof_true, oof_base),
        "persistence": _score(np.zeros_like(oof_true), oof_true, oof_base),
        "causal_trend_1h": _score(
            np.asarray(
                [_trend_bps(dataset, row.origin_index) for row in oof],
                dtype=np.float64,
            ),
            oof_true,
            oof_base,
        ),
        "evaluated_origins": int(oof_pred.size),
        "evaluation_blocks": int(len(block["folds"])),
        "evaluated_days": int(len({row.day_index for row in oof})),
        "nonoverlapping_label_windows": nonoverlapping_label_windows(
            [(row.origin_epoch, row.maturity_epoch) for row in oof]
        ),
    }
    oof_metrics = block["metrics"]
    model_error = oof_metrics["model"]["mae_bps"]
    persistence_error = oof_metrics["persistence"]["mae_bps"]
    trend_error = oof_metrics["causal_trend_1h"]["mae_bps"]
    block["forecast_skill"] = {
        "mae_gain_vs_persistence_bps": persistence_error - model_error,
        "mae_gain_vs_causal_trend_bps": trend_error - model_error,
        "beats_both_baselines": model_error < min(persistence_error, trend_error),
    }
    forecast_policies = {
        fold.index: _forecast_policy(oof, fold.eval_start_epoch) for fold in folds
    }
    for fold in block["folds"]:
        fold["forecast_policy"] = forecast_policies[fold["fold"]]
    policy_oof = tuple(
        row if forecast_policies[row.fold_index]["forecast_model"] == MODEL_NAME
        else replace(row, predicted_bps=0.0)
        for row in oof
    )
    block["metrics"]["forecast_policy"] = _score(
        np.asarray([row.predicted_bps for row in policy_oof]), oof_true, oof_base
    )
    latest_policy = _forecast_policy(oof, int(epochs[-1]))
    block["forecast_policy"] = latest_policy
    latest_source = latest_policy["forecast_model"]
    intervals = [
        row for row in _fold_interval_rows(policy_oof, interval_level, forecast_policies)
        if row["forecast_model"] == latest_source
    ]
    prior_residuals = [
        row.predicted_bps - row.realized_bps
        for row in policy_oof
        if row.maturity_epoch < int(epochs[-1])
        and forecast_policies[row.fold_index]["forecast_model"] == latest_source
    ]
    half_width = quantile_abs(np.asarray(prior_residuals), interval_level)
    if intervals and half_width is not None:
        eval_rows_total = sum(item["eval_rows"] for item in intervals)
        weighted = sum(
            item["empirical_coverage"] * item["eval_rows"] for item in intervals
        ) / max(1, eval_rows_total)
        block["prediction_interval"] = {
            "status": "CALIBRATED",
            "level": float(interval_level),
            "source": "prior_held_out_residuals",
            "half_width_bps": float(half_width),
            "empirical_coverage": float(weighted),
            "calibrated_blocks": int(len(intervals)),
            "calibration_rows": int(len(prior_residuals)),
            "blocks": intervals,
        }
    else:
        block["prediction_interval"] = {
            "status": "UNAVAILABLE",
            "level": float(interval_level),
            "reason": "insufficient_prior_held_out_residuals",
            "calibration_rows": int(len(prior_residuals)),
        }
    block["latest"], latest_model = _latest_market_prediction(
        dataset,
        target,
        n_estimators=int(n_estimators),
        min_fit_rows=int(min_fit_rows),
        half_width_bps=(
            block["prediction_interval"].get("half_width_bps")
            if block["prediction_interval"]["status"] == "CALIBRATED"
            else None
        ),
        use_model=latest_policy["forecast_model"] == MODEL_NAME,
    )
    return block, policy_oof, latest_model, block["latest"], tuple(scored_folds)


def _latest_market_prediction(
    dataset: MarketOriginDataset,
    target: HorizonTarget,
    *,
    n_estimators: int,
    min_fit_rows: int,
    half_width_bps: float | None,
    use_model: bool,
) -> tuple[dict[str, Any], lgb.LGBMRegressor | None]:
    """Point forecast for the last closed origin, with interval when calibrated."""

    spec = target.spec
    origin = int(dataset.origins[-1]) if len(dataset) else None
    base = float(dataset.base_price_toman[-1]) if len(dataset) else 0.0
    result: dict[str, Any] = {
        "status": STATUS_INSUFFICIENT_COVERAGE,
        "origin_epoch": origin,
        "target_epoch": None if origin is None else origin + int(spec.seconds),
        "base_price_toman": base if base > 0.0 else None,
        "predicted_return_bps": None,
        "predicted_price_toman": None,
        "interval_half_width_bps": None,
        "interval_price_low_toman": None,
        "interval_price_high_toman": None,
        "reason": "insufficient_training_rows",
    }
    if origin is None or base <= 0.0:
        result["reason"] = "base_price_unavailable"
        return result, None
    if not use_model:
        result.update(
            status=STATUS_OK,
            forecast_model=BASELINE_PERSISTENCE,
            predicted_return_bps=0.0,
            predicted_price_toman=base,
            interval_half_width_bps=half_width_bps,
            reason="persistence_selected_by_prior_out_of_fold_comparison",
        )
        if half_width_bps is not None:
            result.update(
                interval_price_low_toman=price_from_bps(base, -half_width_bps),
                interval_price_high_toman=price_from_bps(base, half_width_bps),
            )
        return result, None
    values = np.asarray(target.values_bps, dtype=np.float64)
    maturities = np.asarray(target.maturity_epoch, dtype=np.int64)
    fit_rows = np.flatnonzero(np.isfinite(values) & (maturities > 0) & (maturities < origin))
    if fit_rows.size < min_fit_rows:
        result["reason"] = "insufficient_training_rows"
        return result, None
    model = research_model(n_estimators=n_estimators)
    try:
        _fit(
            model,
            dataset.features[fit_rows],
            values[fit_rows],
            None,
            None,
            0,
        )
        raw = float(
            np.asarray(
                model.predict(dataset.features[-1:]), dtype=np.float64
            )[0]
        )
        if not math.isfinite(raw):
            raise ValueError("market model returned a nonfinite prediction")
    except Exception as exc:  # noqa: BLE001 - surfaced as a typed state
        result["status"] = STATUS_MODEL_FIT_FAILED
        result["reason"] = f"{type(exc).__name__}: {exc}"
        return result, None
    predicted_bps, clipped = clip_forecast_bps(raw, spec.name)
    price = price_from_bps(base, predicted_bps)
    result.update(
        {
            "status": STATUS_OK,
            "forecast_model": MODEL_NAME,
            "fit_rows": int(fit_rows.size),
            "predicted_return_bps": float(predicted_bps),
            "predicted_price_toman": float(price),
            "clipped": bool(clipped),
            "reason": None,
        }
    )
    if half_width_bps is not None and math.isfinite(half_width_bps):
        result.update(
            {
                "interval_half_width_bps": float(half_width_bps),
                "interval_price_low_toman": float(
                    price_from_bps(base, predicted_bps - float(half_width_bps))
                ),
                "interval_price_high_toman": float(
                    price_from_bps(base, predicted_bps + float(half_width_bps))
                ),
            }
        )
    return result, model


def _discovery_association(
    dataset: MarketOriginDataset,
    target: HorizonTarget,
    fit_rows: np.ndarray,
) -> dict[str, Any]:
    """Association-only table (never inference) between features and returns."""

    values = np.asarray(target.values_bps, dtype=np.float64)[fit_rows]
    fit_matrix = dataset.features[fit_rows]
    table: dict[str, Any] = {}
    for family in FEATURE_FAMILIES:
        names = FAMILY_FEATURE_NAMES[family]
        best_abs = 0.0
        best_signed = 0.0
        best_feature: str | None = None
        best_rows = 0
        for name in names:
            if name not in dataset.feature_names:
                continue
            column = fit_matrix[:, dataset.feature_names.index(name)]
            usable = np.isfinite(column) & np.isfinite(values)
            if int(usable.sum()) < 20:
                continue
            x, y = column[usable], values[usable]
            if np.ptp(x) == 0.0 or np.ptp(y) == 0.0:
                continue
            statistic = spearmanr(x, y).statistic
            if statistic is None or not math.isfinite(float(statistic)):
                continue
            if abs(float(statistic)) > best_abs:
                best_abs = abs(float(statistic))
                best_signed = float(statistic)
                best_feature = name
                best_rows = int(usable.sum())
        table[family] = {
            "max_abs_spearman": float(best_abs) if best_feature else None,
            "signed_spearman": float(best_signed) if best_feature else None,
            "strongest_feature": best_feature,
            "rows": best_rows,
            "scope": "discovery_association_only",
        }
    return table


def _measure_family_evidence(
    dataset: MarketOriginDataset,
    target: HorizonTarget,
    scored_folds: Sequence[tuple[lgb.LGBMRegressor, np.ndarray]],
    fit_rows: np.ndarray,
    *,
    permutations: int,
    seed: int,
) -> dict[str, Any]:
    """Paired-loss ablation over chronological held-out blocks.

    Each fold block is scored by the model that was fitted strictly before it,
    so the pooled evidence never reuses a row that trained the model scoring it.
    Outcome windows are contained within the blocks used for resampling.
    """

    values = np.asarray(target.values_bps, dtype=np.float64)
    segments: list[dict[str, Any]] = []
    pooled_days: list[int] = []
    block_days = max(1, math.ceil(2 * target.spec.maturity_seconds / 86_400))
    limit = MAX_ABS_FORECAST_BPS[target.spec.name]
    for model, eval_rows in scored_folds:
        eval_rows = np.asarray(
            [
                row for row in eval_rows
                if dataset.day_index[row] // block_days
                == tehran_day_index(target.maturity_epoch[row]) // block_days
            ],
            dtype=np.int64,
        )
        if not eval_rows.size:
            continue
        matrix = dataset.features[eval_rows]
        realized = values[eval_rows]
        predicted = np.clip(model.predict(matrix), -limit, limit)
        segments.append(
            {
                "model": model,
                "matrix": matrix,
                "realized": realized,
                "abs_error": np.abs(predicted - realized),
                "rows": int(len(eval_rows)),
            }
        )
        pooled_days.extend(dataset.day_index[int(row)] for row in eval_rows)
    pooled_rows = len(pooled_days)
    blocks = day_blocks([day // block_days for day in pooled_days])
    discovery = _discovery_association(dataset, target, fit_rows)
    block: dict[str, Any] = {
        "horizon": target.spec.name,
        "independent_unit": "tehran_day" if block_days == 1 else "tehran_day_group",
        "days_per_resampling_block": block_days,
        "eval_rows": int(pooled_rows),
        "eval_days": len(set(pooled_days)),
        "resampling_blocks": len(blocks),
        "held_out_blocks": int(len(segments)),
        "permutations": int(permutations),
        "discovery_association": discovery,
        "note": (
            "Exploratory predictive contribution measured by perturbing each "
            "family on held-out market data."
        ),
    }
    if pooled_rows < MIN_EVIDENCE_ROWS or len(blocks) < MIN_EVIDENCE_DAYS:
        block["status"] = STATUS_INSUFFICIENT_COVERAGE
        block["reason"] = "too_few_held_out_origins_or_resampling_blocks"
        block["families"] = {}
        return block
    block["status"] = STATUS_OK
    block["families"] = {}
    rng = np.random.default_rng(int(seed))
    pooled = np.vstack([segment["matrix"] for segment in segments])
    resampling_indices = [np.asarray(rows, dtype=np.int64) for rows in blocks]
    evidence_method = (
        "paired_day_block_ablation" if block_days == 1
        else "paired_multi_day_block_ablation"
    )
    for family in FEATURE_FAMILIES:
        names = FAMILY_FEATURE_NAMES[family]
        columns = [
            dataset.feature_names.index(name)
            for name in names
            if name in dataset.feature_names
        ]
        if not columns:
            block["families"][family] = {
                "status": STATUS_INSUFFICIENT_COVERAGE,
                "reason": "no_feature_columns",
            }
            continue
        per_block = np.zeros(len(blocks), dtype=np.float64)
        importance = 0.0
        for _ in range(int(permutations)):
            permuted = permute_day_blocks(pooled, columns, blocks, rng)
            delta_parts: list[np.ndarray] = []
            cursor = 0
            for segment in segments:
                rows = segment["rows"]
                chunk = permuted[cursor : cursor + rows]
                cursor += rows
                predicted = np.clip(segment["model"].predict(chunk), -limit, limit)
                delta_parts.append(
                    np.abs(predicted - segment["realized"]) - segment["abs_error"]
                )
            delta = np.concatenate(delta_parts)
            importance += float(np.mean(delta))
            for position, rows in enumerate(resampling_indices):
                per_block[position] += float(np.mean(delta[rows]))
        per_block /= float(permutations)
        importance /= float(permutations)
        mean, standard_error = mean_standard_error(per_block)
        low, high = bootstrap_mean_ci(per_block, seed=int(seed) + 1)
        block["families"][family] = {
            "status": STATUS_OK,
            "columns": int(len(columns)),
            "relative_importance_bps": float(importance),
            "measured_effect": {
                "mean_delta_abs_error_bps": float(mean),
                "standard_error_bps": float(standard_error),
                "ci95_bps": [float(low), float(high)],
                "blocks": len(blocks),
                "evidence": evidence_method,
            },
            "scope": "unproven_candidate_family",
            "evidence_grade": (
                "POSITIVE_ON_HOLDOUT" if low > 0 else
                "NEGATIVE_ON_HOLDOUT" if high < 0 else
                "UNCERTAIN"
            ),
        }
    block["ranked_families"] = sorted(
        (name for name, result in block["families"].items() if "measured_effect" in result),
        key=lambda name: block["families"][name]["measured_effect"]["mean_delta_abs_error_bps"],
        reverse=True,
    )
    return block


def boosters_payload(models: Mapping[str, lgb.LGBMRegressor]) -> dict[str, str]:
    """Serialise fitted boosters to their deterministic text form."""

    return {
        str(name): model.booster_.model_to_string() for name, model in models.items()
    }


def load_booster(text: str) -> lgb.Booster:
    return lgb.Booster(model_str=text)


def run_market_lane(
    dataset: CausalBarDataset,
    *,
    horizons: Sequence[str] | None = None,
    n_estimators: int = DEFAULT_MARKET_ESTIMATORS,
    max_folds: int = DEFAULT_FOLD_COUNT,
    min_fit_rows: int = DEFAULT_MIN_FIT_ROWS,
    min_eval_rows: int = DEFAULT_MIN_EVAL_ROWS,
    interval_level: float = INTERVAL_LEVEL,
    evidence_permutations: int = EVIDENCE_PERMUTATIONS,
    run_evidence: bool = True,
) -> MarketLaneResult:
    """Run the market lane end to end and return a report plus OOF rows."""

    if not 0.0 < interval_level < 1.0 or n_estimators < 1:
        raise ValueError("invalid interval level or number of estimators")
    if run_evidence and evidence_permutations < 1:
        raise ValueError("evidence_permutations must be positive")
    specs = resolve_horizons(horizons)
    origins = build_market_origins(dataset)
    report: dict[str, Any] = {
        "lane": "market",
        "version": MARKET_LANE_VERSION,
        "isolation": {
            "inputs": ["market_offers", "external_quotes"],
            "news_inputs_accepted": 0,
            "reads_news_state": False,
            "contract": (
                "market lane receives market facts only; the news path cannot "
                "reach this code, data or state"
            ),
        },
        "coverage": {
            "origins": int(len(origins)),
            "days": int(len(set(origins.day_index))) if len(origins) else 0,
            "span_days": float(origins.span_days),
            "bar_seconds": int(origins.bar_seconds),
            "min_offers_per_origin": int(min(origins.eligible_offer_count))
            if len(origins)
            else 0,
            "median_offers_per_origin": float(
                np.median(np.asarray(origins.eligible_offer_count, dtype=np.float64))
            )
            if len(origins)
            else 0.0,
        },
        "features": {
            "count": int(len(origins.feature_names)),
            "names": list(origins.feature_names),
            "excluded": list(origins.excluded_features),
            "exclusion_reason": (
                "day_of_year_features_need_full_solar_year_coverage"
                if origins.excluded_features
                else None
            ),
        },
        "horizons": {},
        "evidence": {},
        "target": {
            "instrument": "PRIVATE_MELTED_GOLD",
            "price_unit": "TOMAN_PER_MESGHAL_750",
            "anchor": "causal median of eligible PAPER_NORMAL TOMORROW offers",
        },
    }
    oof: dict[str, tuple[OofRow, ...]] = {}
    models: dict[str, lgb.LGBMRegressor] = {}
    latest: dict[str, dict[str, Any]] = {}
    for spec in specs:
        target = origins.horizon(spec.name)
        (
            block,
            horizon_oof,
            model,
            horizon_latest,
            scored_folds,
        ) = _evaluate_horizon(
            origins,
            target,
            n_estimators=int(n_estimators),
            min_fit_rows=int(min_fit_rows),
            min_eval_rows=int(min_eval_rows),
            max_folds=int(max_folds),
            interval_level=float(interval_level),
        )
        report["horizons"][spec.name] = block
        latest[spec.name] = horizon_latest
        if horizon_oof:
            oof[spec.name] = horizon_oof
        if model is not None:
            models[spec.name] = model
        if run_evidence and block.get("status") == STATUS_OK and scored_folds:
            folds = expanding_folds(
                origins.origins,
                target.maturity_epoch,
                target.values_bps,
                min_fit_rows=int(min_fit_rows),
                min_eval_rows=int(min_eval_rows),
                max_folds=int(max_folds),
            )
            fit_rows = (
                np.asarray(folds[-1].fit_rows, dtype=np.int64)
                if folds
                else np.empty(0, dtype=np.int64)
            )
            report["evidence"][spec.name] = _measure_family_evidence(
                origins,
                target,
                scored_folds,
                fit_rows,
                permutations=int(evidence_permutations),
                seed=EVIDENCE_SEED,
            )
        if spec.name not in report["evidence"]:
            report["evidence"][spec.name] = {
                "horizon": spec.name,
                "status": STATUS_INSUFFICIENT_COVERAGE if run_evidence else "DISABLED",
                "reason": (block.get("reason") or "no_held_out_model") if run_evidence else None,
                "families": {},
                "discovery_association": {},
            }
    report["status"] = (
        STATUS_OK
        if any(
            item.get("status") == STATUS_OK for item in report["horizons"].values()
        )
        else STATUS_INSUFFICIENT_COVERAGE
    )
    return MarketLaneResult(
        report=jsonable(report),
        oof=oof,
        models=models,
        latest=latest,
        dataset=origins,
    )
