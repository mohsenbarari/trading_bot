"""Independent news research lane.

The lane models an expected return from *point-in-time* economic releases and
structured article assessments only.  Prices appear here for two purposes and
no others: the common Toman base of the forecast and the realised target that
the held-out evaluation scores.

Causality rules, all enforced in code:

* a scheduled release contributes its known consensus before it happens;
* its actual and surprise contribute only once ``published`` *and*
  ``available`` have both passed;
* revisions are consumed in arrival order, so a later revision can never be
  seen at an earlier origin;
* an unavailable evidence set is a typed state, never a zero alpha and never a
  manufactured number.
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass
import math
import time
from typing import Any, Mapping, Sequence

import numpy as np
from sklearn.impute import SimpleImputer
from sklearn.linear_model import Ridge
from sklearn.pipeline import Pipeline
from sklearn.preprocessing import StandardScaler

from core.market_intelligence.private_gold_factor_features import BPS
from core.market_intelligence.private_gold_factor_model import jsonable
from core.market_intelligence.private_gold_research_core import (
    DEFAULT_FOLD_COUNT,
    DEFAULT_MIN_EVAL_ROWS,
    DEFAULT_MIN_FIT_ROWS,
    HorizonSpec,
    MAX_ABS_FORECAST_BPS,
    causal_trend_bps,
    clip_forecast_bps,
    directional_accuracy,
    expanding_folds,
    nonoverlapping_label_windows,
    price_from_bps,
    resolve_horizons,
)
from core.market_intelligence.private_gold_research_inputs import NewsRelease

NEWS_LANE_VERSION = "private-gold-news-lane-v1"

NEWS_MODEL_ALPHA = 10.0
MIN_NEWS_OOF_ROWS = 30
MIN_NEWS_OOF_BLOCKS = 2
MIN_NEWS_SKILL_MARGIN = 0.005
MAX_SURPRISE_Z = 5.0
NEWS_LOOKBACK_SECONDS: dict[str, int] = {
    "15m": 3_600,
    "2h": 21_600,
    "24h": 86_400,
    "7d": 604_800,
}

STATUS_OK = "OK"
STATUS_NO_NEWS = "NO_NEWS_SUPPLIED"
STATUS_INSUFFICIENT_HISTORY = "NEWS_INSUFFICIENT_HISTORY"
STATUS_MODEL_NOT_VALIDATED = "NEWS_MODEL_NOT_VALIDATED"
STATUS_EVIDENCE_UNAVAILABLE = "NEWS_EVIDENCE_UNAVAILABLE"

MACRO_TOPICS = frozenset({"INFLATION", "RATES", "FX", "GROWTH", "LABOR"})
METALS_TOPICS = frozenset({"METALS", "ENERGY", "GEOPOLITICS"})

NEWS_FEATURE_NAMES: tuple[str, ...] = (
    "news_matured_surprise_z",
    "news_matured_abs_surprise_z",
    "news_matured_topic_sign_confidence",
    "news_matured_macro_sign_confidence",
    "news_matured_metals_sign_confidence",
    "news_matured_count_log1p",
    "news_matured_decayed_surprise_z",
    "news_matured_confidence_mean",
    "news_pending_count_log1p",
    "news_pending_assessed_direction",
    "news_recent_evidence",
)


def _clip(value: float, bound: float) -> float:
    if not math.isfinite(value):
        return 0.0
    return float(max(-bound, min(bound, value)))


@dataclass(frozen=True, slots=True)
class NewsFeatureSet:
    horizon: str
    lookback_seconds: int
    matrix: np.ndarray
    last_evidence_epoch: tuple[float, ...]


def _release_surprise(record: NewsRelease) -> float:
    if record.surprise_z is not None:
        return _clip(float(record.surprise_z), MAX_SURPRISE_Z)
    if record.actual is None or record.consensus is None:
        return 0.0
    # Without a calibrated surprise scale only the direction is comparable.
    return float((record.actual > record.consensus) - (record.actual < record.consensus))


def build_news_features(
    releases: Sequence[NewsRelease],
    origins: Sequence[int],
    spec: HorizonSpec,
) -> NewsFeatureSet:
    """Use only the release revision already available at each origin."""

    lookback = int(NEWS_LOOKBACK_SECONDS[spec.name])
    half_life = lookback / 2.0
    arrivals = iter(sorted(releases, key=lambda record: (record.matured_epoch, record.revision)))
    next_release = next(arrivals, None)
    active: dict[str, NewsRelease] = {}
    expiry: deque[NewsRelease] = deque()
    matrix = np.zeros((len(origins), len(NEWS_FEATURE_NAMES)), dtype=np.float64)
    last_evidence: list[float] = [-1.0] * len(origins)
    if not releases or not len(origins):
        return NewsFeatureSet(spec.name, lookback, matrix, tuple(last_evidence))
    for row, origin in enumerate(origins):
        if row and origin < origins[row - 1]:
            raise ValueError("news origins must be sorted ascending")
        while next_release is not None and next_release.matured_epoch <= origin:
            record = next_release
            next_release = next(arrivals, None)
            if record.matured_epoch < origin - lookback:
                continue
            prior = active.get(record.release_id)
            if prior is None or record.revision > prior.revision:
                active[record.release_id] = record
                expiry.append(record)
        while expiry and expiry[0].matured_epoch < origin - lookback:
            record = expiry.popleft()
            if active.get(record.release_id) is record:
                del active[record.release_id]

        released = []
        pending = []
        for record in active.values():
            if record.actual is not None or record.surprise_z is not None:
                released.append(record)
            elif record.consensus is None and record.confidence > 0.0:
                released.append(record)
            elif record.consensus is not None and record.scheduled_epoch <= origin + lookback:
                pending.append(record)
        if not (released or pending):
            continue
        last_evidence[row] = max(record.matured_epoch for record in (*released, *pending))
        surprises = [_release_surprise(record) for record in released]
        decayed = sum(
            surprise * 0.5 ** ((origin - record.matured_epoch) / half_life)
            for record, surprise in zip(released, surprises)
        )
        sign_confidence = sum(record.sign * record.confidence for record in released)
        macro_confidence = sum(
            record.sign * record.confidence for record in released if record.topic in MACRO_TOPICS
        )
        metals_confidence = sum(
            record.sign * record.confidence for record in released if record.topic in METALS_TOPICS
        )
        pending_signal = sum(record.sign * record.confidence for record in pending)
        matrix[row] = (
            _clip(sum(surprises), MAX_SURPRISE_Z),
            _clip(sum(abs(value) for value in surprises), 2 * MAX_SURPRISE_Z),
            _clip(sign_confidence, MAX_SURPRISE_Z),
            _clip(macro_confidence, MAX_SURPRISE_Z),
            _clip(metals_confidence, MAX_SURPRISE_Z),
            math.log1p(len(released)),
            _clip(decayed, 2 * MAX_SURPRISE_Z),
            sum(record.confidence for record in released) / max(1, len(released)),
            math.log1p(len(pending)),
            pending_signal / max(1, len(pending)),
            1.0,
        )
    return NewsFeatureSet(
        horizon=spec.name,
        lookback_seconds=lookback,
        matrix=matrix,
        last_evidence_epoch=tuple(last_evidence),
    )


def news_model() -> Pipeline:
    """Deterministic regularised linear baseline for news-only features."""

    return Pipeline(
        steps=[
            ("imputer", SimpleImputer(strategy="median")),
            ("scaler", StandardScaler()),
            ("ridge", Ridge(alpha=NEWS_MODEL_ALPHA)),
        ]
    )


def _score_news(
    predicted_bps: np.ndarray,
    realized_bps: np.ndarray,
    base_price_toman: np.ndarray,
) -> dict[str, Any]:
    predicted = np.asarray(predicted_bps, dtype=np.float64)
    realized = np.asarray(realized_bps, dtype=np.float64)
    base = np.asarray(base_price_toman, dtype=np.float64)
    usable = np.isfinite(predicted) & np.isfinite(realized) & (base > 0.0)
    if not usable.any():
        return {
            "rows": 0,
            "coverage": 0.0,
            "mae_bps": None,
            "mae_toman": None,
            "directional_accuracy": None,
        }
    error_bps = predicted[usable] - realized[usable]
    truth_price = base[usable] * np.exp(realized[usable] / BPS)
    predicted_price = base[usable] * np.exp(predicted[usable] / BPS)
    accuracy, _rows = directional_accuracy(predicted[usable], realized[usable])
    return {
        "rows": int(usable.sum()),
        "coverage": float(np.mean(usable)),
        "mae_bps": float(np.mean(np.abs(error_bps))),
        "mae_toman": float(np.mean(np.abs(predicted_price - truth_price))),
        "directional_accuracy": float(accuracy),
    }


@dataclass(frozen=True, slots=True)
class NewsLaneResult:
    report: dict[str, Any]
    oof: Mapping[str, tuple[dict[str, Any], ...]]
    models: Mapping[str, Pipeline]
    latest: Mapping[str, dict[str, Any]]


def _latest_news_prediction(
    prices: Any,
    spec: HorizonSpec,
    feature_set: NewsFeatureSet,
    pipeline: Pipeline | None,
    *,
    validated: bool,
    validation_reason: str | None,
    has_releases: bool,
) -> dict[str, Any]:
    origin = int(prices.origins[-1]) if len(prices.origins) else None
    base = float(prices.base_price_toman[-1]) if len(prices.origins) else 0.0
    lookback = int(feature_set.lookback_seconds)
    last_evidence = float(feature_set.last_evidence_epoch[-1]) if origin else -1.0
    result: dict[str, Any] = {
        "status": STATUS_INSUFFICIENT_HISTORY,
        "origin_epoch": origin,
        "target_epoch": None if origin is None else origin + int(spec.seconds),
        "base_price_toman": base if base > 0.0 else None,
        "predicted_return_bps": None,
        "predicted_price_toman": None,
        "clipped": False,
        "last_evidence_epoch": None if last_evidence < 0.0 else int(last_evidence),
        "lookback_seconds": lookback,
        "reason": "insufficient_training_rows",
    }
    if origin is None or base <= 0.0:
        result["reason"] = "base_price_unavailable"
        return result
    if not has_releases:
        result["status"] = STATUS_NO_NEWS
        result["reason"] = "no_point_in_time_news_context_supplied"
        return result
    if pipeline is None or not validated:
        result["status"] = STATUS_MODEL_NOT_VALIDATED
        result["reason"] = validation_reason or "model_not_validated"
        return result
    if last_evidence < 0.0 or origin - last_evidence > lookback:
        result["status"] = STATUS_EVIDENCE_UNAVAILABLE
        result["reason"] = "no_recent_matured_release_inside_lookback"
        return result
    raw = float(
        np.asarray(pipeline.predict(feature_set.matrix[-1:]), dtype=np.float64)[0]
    )
    if not math.isfinite(raw):
        result["status"] = STATUS_MODEL_NOT_VALIDATED
        result["reason"] = "news_model_result_invalid"
        return result
    predicted_bps, clipped = clip_forecast_bps(raw, spec.name)
    result.update(
        {
            "status": STATUS_OK,
            "predicted_return_bps": float(predicted_bps),
            "predicted_price_toman": float(price_from_bps(base, predicted_bps)),
            "clipped": bool(clipped),
            "reason": None,
        }
    )
    return result


def run_news_lane(
    prices: Any,
    releases: Sequence[NewsRelease],
    *,
    horizons: Sequence[str] | None = None,
    max_folds: int = DEFAULT_FOLD_COUNT,
    min_fit_rows: int = DEFAULT_MIN_FIT_ROWS,
    min_eval_rows: int = DEFAULT_MIN_EVAL_ROWS,
) -> NewsLaneResult:
    """Fit and score the independent news model on the shared origin grid.

    ``prices`` is read only for the origin grid, the Toman base price, the
    Tehran day index and the realised forward return.  No market *feature* is
    ever used as a predictor here, so the news number stays independent.
    """

    started = time.time()
    specs = resolve_horizons(horizons)
    origins = tuple(int(value) for value in prices.origins)
    base_prices = np.asarray(prices.base_price_toman, dtype=np.float64)
    report: dict[str, Any] = {
        "lane": "news",
        "version": NEWS_LANE_VERSION,
        "isolation": {
            "inputs": ["news_releases", "market_base_and_realized_target"],
            "predictors": "point_in_time_news_features_only",
            "uses_market_features": False,
            "note": (
                "prices supply the shared Toman conversion base and the "
                "realised target only"
            ),
        },
        "coverage": {
            "origin_rows": int(len(origins)),
            "release_rows": int(len(releases)),
            "releases": int(len({record.release_id for record in releases})),
            "revision_rows": int(
                sum(1 for record in releases if record.revision > 1)
            ),
            "matured_release_rows": sum(
                record.actual is not None or record.surprise_z is not None
                for record in releases
            ),
        },
        "features": {"names": list(NEWS_FEATURE_NAMES)},
        "horizons": {},
        "status": STATUS_NO_NEWS if not releases else STATUS_INSUFFICIENT_HISTORY,
    }
    oof: dict[str, tuple[dict[str, Any], ...]] = {}
    models: dict[str, Pipeline] = {}
    latest: dict[str, dict[str, Any]] = {}
    for spec in specs:
        target = prices.horizon(spec.name)
        feature_set = build_news_features(releases, origins, spec)
        values = np.asarray(target.values_bps, dtype=np.float64)
        values[np.asarray(feature_set.last_evidence_epoch) < 0] = np.nan
        maturities = np.asarray(target.maturity_epoch, dtype=np.int64)
        block: dict[str, Any] = {
            "horizon": spec.name,
            "horizon_seconds": int(spec.seconds),
            "lookback_seconds": int(feature_set.lookback_seconds),
            "finite_label_rows": int(np.isfinite(values).sum()),
            "origins_with_news_evidence": sum(epoch >= 0 for epoch in feature_set.last_evidence_epoch),
            "folds": [],
        }
        folds = expanding_folds(
            origins,
            target.maturity_epoch,
            values,
            min_fit_rows=int(min_fit_rows),
            min_eval_rows=int(min_eval_rows),
            max_folds=int(max_folds),
        )
        rows: list[dict[str, Any]] = []
        pipeline: Pipeline | None = None
        for fold in folds:
            fit_rows = np.asarray(fold.fit_rows, dtype=np.int64)
            eval_rows = np.asarray(fold.eval_rows, dtype=np.int64)
            candidate = news_model()
            try:
                candidate.fit(feature_set.matrix[fit_rows], values[fit_rows])
                predicted = np.asarray(
                    candidate.predict(feature_set.matrix[eval_rows]),
                    dtype=np.float64,
                )
                if not np.all(np.isfinite(predicted)):
                    raise ValueError("news model returned a nonfinite prediction")
                limit = MAX_ABS_FORECAST_BPS[spec.name]
                np.clip(predicted, -limit, limit, out=predicted)
            except Exception as exc:  # noqa: BLE001 - typed state
                block["status"] = STATUS_INSUFFICIENT_HISTORY
                block["reason"] = f"{type(exc).__name__}: {exc}"
                break
            realized = values[eval_rows]
            fold_block = fold.boundaries(origins)
            fold_block.update(
                {
                    "fit_label_matured_before_eval": bool(
                        np.all(maturities[fit_rows] < fold.eval_start_epoch)
                    ),
                    "model": _score_news(predicted, realized, base_prices[eval_rows]),
                    "persistence": _score_news(
                        np.zeros_like(realized), realized, base_prices[eval_rows]
                    ),
                    "causal_trend_1h": _score_news(
                        np.asarray([causal_trend_bps(origins, base_prices, row) for row in eval_rows]),
                        realized,
                        base_prices[eval_rows],
                    ),
                }
            )
            block["folds"].append(fold_block)
            for position, row in enumerate(eval_rows):
                rows.append(
                    {
                        "origin_index": int(row),
                        "origin_epoch": int(origins[row]),
                        "target_epoch": int(target.target_epoch[row]),
                        "maturity_epoch": int(maturities[row]),
                        "day_index": int(prices.day_index[int(row)]),
                        "fold_index": int(fold.index),
                        "base_price_toman": float(base_prices[row]),
                        "predicted_bps": float(predicted[position]),
                        "realized_bps": float(realized[position]),
                    }
                )
            pipeline = candidate
        block["status"] = block.get(
            "status", STATUS_OK if rows else STATUS_INSUFFICIENT_HISTORY
        )
        if not rows:
            block.setdefault("reason", "no_held_out_news_predictions")
            block["validated"] = False
            latest[spec.name] = _latest_news_prediction(
                prices,
                spec,
                feature_set,
                None,
                validated=False,
                validation_reason=block.get("reason"),
                has_releases=bool(releases),
            )
            block["latest"] = latest[spec.name]
            report["horizons"][spec.name] = block
            continue
        predicted_all = np.asarray(
            [row["predicted_bps"] for row in rows], dtype=np.float64
        )
        realized_all = np.asarray(
            [row["realized_bps"] for row in rows], dtype=np.float64
        )
        base_all = np.asarray(
            [row["base_price_toman"] for row in rows], dtype=np.float64
        )
        model_metrics = _score_news(predicted_all, realized_all, base_all)
        persistence_metrics = _score_news(
            np.zeros_like(realized_all), realized_all, base_all
        )
        trend_metrics = _score_news(
            np.asarray([causal_trend_bps(origins, base_prices, row["origin_index"]) for row in rows]),
            realized_all,
            base_all,
        )
        blocks = len(block["folds"])
        independent_windows = nonoverlapping_label_windows(
            [(row["origin_epoch"], row["maturity_epoch"]) for row in rows]
        )
        positive_blocks = sum(
            fold["model"]["mae_bps"] < min(
                fold["persistence"]["mae_bps"], fold["causal_trend_1h"]["mae_bps"]
            )
            for fold in block["folds"]
        )
        strongest_error = min(persistence_metrics["mae_bps"], trend_metrics["mae_bps"])
        improvement = None
        if strongest_error > 0.0:
            improvement = float(1.0 - model_metrics["mae_bps"] / strongest_error)
        validated = bool(
            block["status"] == STATUS_OK
            and model_metrics["rows"] >= MIN_NEWS_OOF_ROWS
            and min(positive_blocks, independent_windows) >= MIN_NEWS_OOF_BLOCKS
            and improvement is not None
            and improvement >= MIN_NEWS_SKILL_MARGIN
        )
        block["metrics"] = {
            "model": model_metrics,
            "persistence": persistence_metrics,
            "causal_trend_1h": trend_metrics,
            "evaluated_origins": int(len(rows)),
            "evaluation_blocks": int(blocks),
            "evaluated_days": int(len({row["day_index"] for row in rows})),
            "nonoverlapping_label_windows": independent_windows,
        }
        block["validated"] = validated
        block["validation"] = {
            "oof_rows": int(model_metrics["rows"]),
            "oof_blocks": int(blocks),
            "positive_blocks_vs_both_baselines": positive_blocks,
            "mae_improvement_vs_stronger_baseline": improvement,
            "requires_blocks": MIN_NEWS_OOF_BLOCKS,
            "requires_rows": MIN_NEWS_OOF_ROWS,
            "minimum_skill_margin": MIN_NEWS_SKILL_MARGIN,
            "reason": (
                None
                if validated
                else "insufficient_out_of_fold_skill_for_a_news_number"
            ),
        }
        if validated and pipeline is not None:
            models[spec.name] = pipeline
        oof[spec.name] = tuple(rows)
        latest[spec.name] = _latest_news_prediction(
            prices,
            spec,
            feature_set,
            pipeline if validated else None,
            validated=validated,
            validation_reason=block["validation"]["reason"],
            has_releases=bool(releases),
        )
        block["latest"] = latest[spec.name]
        report["horizons"][spec.name] = block
    if not releases:
        report["status"] = STATUS_NO_NEWS
    elif any(
        item.get("latest", {}).get("status") == STATUS_OK
        for item in report["horizons"].values()
    ):
        report["status"] = STATUS_OK
    elif any(
        item.get("latest", {}).get("status") == STATUS_EVIDENCE_UNAVAILABLE
        for item in report["horizons"].values()
    ):
        report["status"] = STATUS_EVIDENCE_UNAVAILABLE
    else:
        report["status"] = STATUS_MODEL_NOT_VALIDATED
    report["timing"] = {"seconds": float(time.time() - started)}
    return NewsLaneResult(
        report=jsonable(report), oof=oof, models=models, latest=latest
    )


def news_model_payload(pipeline: Pipeline) -> dict[str, Any]:
    """Serialise the fitted imputer/scaler/ridge without pickling objects."""

    imputer = pipeline.named_steps["imputer"]
    scaler = pipeline.named_steps["scaler"]
    ridge = pipeline.named_steps["ridge"]
    statistics = np.asarray(imputer.statistics_, dtype=np.float64)
    statistics = np.where(np.isfinite(statistics), statistics, 0.0)
    return {
        "features": list(NEWS_FEATURE_NAMES),
        "impute": [float(value) for value in statistics],
        "mean": [float(value) for value in scaler.mean_],
        "scale": [
            float(value) if value not in (0.0, None) else 1.0
            for value in scaler.scale_
        ],
        "coef": [float(value) for value in np.ravel(ridge.coef_)],
        "intercept": float(ridge.intercept_),
    }


def news_predict_from_payload(
    payload: Mapping[str, Any], vector: Sequence[float]
) -> float:
    """Apply a serialised news model to one bounded feature vector."""

    if tuple(payload["features"]) != NEWS_FEATURE_NAMES:
        raise ValueError("news artifact differs from the active feature contract")
    values = np.asarray(list(vector), dtype=np.float64)
    impute = np.asarray(payload["impute"], dtype=np.float64)
    values = np.where(np.isfinite(values), values, impute)
    mean = np.asarray(payload["mean"], dtype=np.float64)
    scale = np.asarray(payload["scale"], dtype=np.float64)
    coef = np.asarray(payload["coef"], dtype=np.float64)
    return float(np.dot((values - mean) / scale, coef) + float(payload["intercept"]))
