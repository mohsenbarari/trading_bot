"""End-to-end research pipeline: market, news and combined lanes.

The market lane is called with market facts only, so the reported market result
is a pure function of the replay market input.  The news lane runs afterwards on
its own point-in-time feed, and the combination joins the two parent outputs at
the identical origin, horizon and base.  No feedback edge exists from the
combination back into either parent, and the market lane never imports the news
module.
"""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
import json
import os
from pathlib import Path
import tempfile
import time
from typing import Any, Iterator, Mapping, Sequence, TextIO

import numpy as np

from core.market_intelligence.private_gold_factor_features import CausalBarDataset
from core.market_intelligence.private_gold_factor_model import jsonable
from core.market_intelligence.private_gold_research_combined import (
    STATUS_COMBINED_ACTIVE,
    combine_latest,
    join_parent_oof,
    run_combined_lane,
)
from core.market_intelligence.private_gold_research_core import (
    DEFAULT_FOLD_COUNT,
    DEFAULT_MIN_EVAL_ROWS,
    DEFAULT_MIN_FIT_ROWS,
    HorizonSpec,
    clip_forecast_bps,
    price_from_bps,
    resolve_horizons,
)
from core.market_intelligence.private_gold_research_inputs import (
    INPUT_CONTRACT_VERSION,
    MarketReplay,
    NewsRelease,
)
from core.market_intelligence.private_gold_research_market import (
    BASELINE_PERSISTENCE,
    DEFAULT_MARKET_ESTIMATORS,
    EVIDENCE_PERMUTATIONS,
    INTERVAL_LEVEL,
    MODEL_NAME,
    MarketLaneResult,
    MarketOriginDataset,
    STATUS_OK as MARKET_OK,
    boosters_payload,
    load_booster,
    run_market_lane,
)
from core.market_intelligence.private_gold_research_news import (
    NEWS_FEATURE_NAMES,
    NewsLaneResult,
    STATUS_OK as NEWS_OK,
    build_news_features,
    news_model_payload,
    news_predict_from_payload,
    run_news_lane,
)

REPORT_SCHEMA_VERSION = "private-gold-research-report-v1"
ARTIFACT_VERSION = "private-gold-research-artifact-v1"
INFER_SCHEMA_VERSION = "private-gold-research-infer-v1"
PIPELINE_VERSION = "private-gold-research-pipeline-v1"
REPORT_FILENAME = "private-gold-research-report-v1.json"
ARTIFACT_FILENAME = "private-gold-research-artifact-v1.json"
OOF_FILENAME = "private-gold-research-oof-v1.jsonl"

SAFETY_NOTE = "Offline research output. Production acceptance requires measured forecast skill."


@dataclass(frozen=True, slots=True)
class ResearchConfig:
    horizons: tuple[str, ...] = ("15m", "2h", "24h", "7d")
    n_estimators: int = DEFAULT_MARKET_ESTIMATORS
    folds: int = DEFAULT_FOLD_COUNT
    min_fit_rows: int = DEFAULT_MIN_FIT_ROWS
    min_eval_rows: int = DEFAULT_MIN_EVAL_ROWS
    interval_level: float = INTERVAL_LEVEL
    evidence_permutations: int = EVIDENCE_PERMUTATIONS
    run_evidence: bool = True
    news_min_fit_rows: int = DEFAULT_MIN_FIT_ROWS

    def as_report(self) -> dict[str, Any]:
        return {
            "horizons": list(self.horizons),
            "model": "lightgbm_causal_market",
            "news_model": "ridge_news_features",
            "n_estimators": int(self.n_estimators),
            "folds": int(self.folds),
            "min_fit_rows": int(self.min_fit_rows),
            "min_eval_rows": int(self.min_eval_rows),
            "interval_level": float(self.interval_level),
            "evidence_permutations": int(self.evidence_permutations),
            "evidence": bool(self.run_evidence),
            "hyperparameter_tuning": "none_fixed_deterministic",
            "news_min_fit_rows": int(self.news_min_fit_rows),
        }


@dataclass(frozen=True, slots=True)
class ResearchRun:
    report: dict[str, Any]
    market: MarketLaneResult
    news: NewsLaneResult
    combined: dict[str, Any]
    dataset: MarketOriginDataset
    materialised: dict[str, Any]


def run_research(
    replay: MarketReplay,
    releases: Sequence[NewsRelease],
    *,
    config: ResearchConfig | None = None,
    news_provenance: Mapping[str, Any] | None = None,
    synthetic: bool = False,
) -> ResearchRun:
    """Run every lane from one replay snapshot and assemble the report."""

    started = time.perf_counter()
    settings = config or ResearchConfig()
    specs = resolve_horizons(list(settings.horizons))
    horizon_names = [spec.name for spec in specs]
    dataset, materialised = replay.bars()
    bars_ready = time.perf_counter()
    market = run_market_lane(
        dataset,
        horizons=horizon_names,
        n_estimators=int(settings.n_estimators),
        max_folds=int(settings.folds),
        min_fit_rows=int(settings.min_fit_rows),
        min_eval_rows=int(settings.min_eval_rows),
        interval_level=float(settings.interval_level),
        evidence_permutations=int(settings.evidence_permutations),
        run_evidence=bool(settings.run_evidence),
    )
    market_ready = time.perf_counter()
    news = run_news_lane(
        market.dataset,
        releases,
        horizons=horizon_names,
        max_folds=int(settings.folds),
        min_fit_rows=int(settings.news_min_fit_rows),
        min_eval_rows=int(settings.min_eval_rows),
    )
    if news_provenance is not None and news_provenance.get("status") == "NEWS_INPUT_REJECTED":
        news.report["status"] = "NEWS_INPUT_REJECTED"
    combined = run_combined_lane(
        market.oof,
        news.oof,
        market.latest,
        news.latest,
        horizons=horizon_names,
    )
    provenance = {
        "market": replay.provenance,
        "news": dict(news_provenance or {"file": None, "records": 0}),
        "materialised_bars": materialised,
        "input_contract_version": INPUT_CONTRACT_VERSION,
        "synthetic_controlled_data": bool(synthetic),
    }
    report: dict[str, Any] = {
        "schema_version": REPORT_SCHEMA_VERSION,
        "pipeline_version": PIPELINE_VERSION,
        "target": {
            "instrument": "PRIVATE_MELTED_GOLD",
            "price_unit": "TOMAN_PER_MESGHAL_750",
            "market_inputs": ["offers", "quotes"],
            "anchor": "causal median of eligible PAPER_NORMAL TOMORROW offers",
            "horizons": [
                {
                    "name": spec.name,
                    "seconds": int(spec.seconds),
                    "tolerance_seconds": int(spec.tolerance_seconds),
                    "maturity_seconds": int(spec.maturity_seconds),
                }
                for spec in specs
            ],
        },
        "safety": {
            "note": SAFETY_NOTE,
            "writes_live_state": False,
            "promotes_models": False,
            "touches_production_paths": False,
        },
        "config": settings.as_report(),
        "provenance": provenance,
        "real_world_acceptance": (
            "PENDING_CONTROLLED_OR_SYNTHETIC_INPUTS"
            if synthetic
            else "PENDING_NON_SYNTHETIC_FEED_REVIEW"
        ),
        "lanes": {
            "market": market.report,
            "news": news.report,
            "combined": combined,
        },
        "predictions": _prediction_table(market, news, combined, specs),
        "timing": {
            "seconds": time.perf_counter() - started,
            "market_bar_seconds": bars_ready - started,
            "market_fit_and_evidence_seconds": market_ready - bars_ready,
        },
    }
    return ResearchRun(
        report=jsonable(report),
        market=market,
        news=news,
        combined=combined,
        dataset=market.dataset,
        materialised=materialised,
    )


def _prediction_row(
    lane: str,
    horizon: str,
    latest: Mapping[str, Any],
    *,
    fallback: str | None = None,
) -> dict[str, Any]:
    return {
        "lane": lane,
        "horizon": horizon,
        "status": latest.get("status"),
        "forecast_model": latest.get("forecast_model"),
        "origin_epoch": latest.get("origin_epoch"),
        "target_epoch": latest.get("target_epoch"),
        "base_price_toman": latest.get("base_price_toman"),
        "predicted_return_bps": latest.get("predicted_return_bps"),
        "predicted_price_toman": latest.get("predicted_price_toman"),
        "reason": latest.get("reason"),
        "fallback": fallback,
    }


def _prediction_table(
    market: MarketLaneResult,
    news: NewsLaneResult,
    combined: Mapping[str, Any],
    specs: Sequence[HorizonSpec],
) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    combined_horizons = combined.get("horizons", {})
    for spec in specs:
        name = spec.name
        rows.append(_prediction_row("market", name, market.latest.get(name, {})))
        rows.append(_prediction_row("news", name, news.latest.get(name, {})))
        block = combined_horizons.get(name, {})
        latest = block.get("latest", {})
        rows.append(
            _prediction_row(
                "combined",
                name,
                latest,
                fallback=latest.get("fallback_reason"),
            )
        )
    return rows


def build_artifact(run: ResearchRun, *, config: ResearchConfig | None = None) -> dict[str, Any]:
    """Freeze the fitted parents, their interval widths and blend weights."""

    settings = run.report["config"]
    if config is not None and config.as_report() != settings:
        raise ValueError("artifact configuration must match the fitted run")
    specs = resolve_horizons(settings["horizons"])
    market_report = run.report["lanes"]["market"]
    news_report = run.report["lanes"]["news"]
    combined_report = run.report["lanes"]["combined"]
    boosters = boosters_payload(run.market.models)
    market_horizons: dict[str, Any] = {}
    news_horizons: dict[str, Any] = {}
    combined_horizons: dict[str, Any] = {}
    for spec in specs:
        name = spec.name
        market_block = market_report["horizons"].get(name, {})
        interval = market_block.get("prediction_interval") or {}
        latest_market = market_block.get("latest", {})
        forecast_model = latest_market.get("forecast_model")
        market_horizons[name] = {
            "advertised": latest_market.get("status") == MARKET_OK
            and (forecast_model == BASELINE_PERSISTENCE or name in boosters),
            "status": market_block.get("status"),
            "forecast_model": forecast_model,
            "horizon_seconds": int(spec.seconds),
            "tolerance_seconds": int(spec.tolerance_seconds),
            "interval_status": interval.get("status"),
            "interval_half_width_bps": interval.get("half_width_bps"),
            "booster": boosters.get(name),
            "evaluation_blocks": (market_block.get("metrics") or {}).get(
                "evaluation_blocks"
            ),
        }
        news_block = news_report["horizons"].get(name, {})
        pipeline = run.news.models.get(name)
        news_horizons[name] = {
            "advertised": bool(news_block.get("validated")) and pipeline is not None,
            "validated": bool(news_block.get("validated")),
            "status": news_block.get("latest", {}).get("status"),
            "lookback_seconds": news_block.get("lookback_seconds"),
            "model": news_model_payload(pipeline) if pipeline is not None else None,
        }
        combined_block = combined_report["horizons"].get(name, {})
        combined_horizons[name] = {
            "status": combined_block.get("status"),
            "advertised": combined_block.get("status") == STATUS_COMBINED_ACTIVE
            and market_horizons[name]["advertised"]
            and news_horizons[name]["advertised"],
            "weight_market": combined_block.get("weight_market"),
            "reason": combined_block.get("reason"),
        }
    artifact = {
        "artifact_version": ARTIFACT_VERSION,
        "schema_version": REPORT_SCHEMA_VERSION,
        "pipeline_version": PIPELINE_VERSION,
        "config": settings,
        "fitted_at_origin_epoch": run.dataset.origins[-1] if len(run.dataset) else None,
        "market": {
            "feature_names": list(run.dataset.feature_names),
            "excluded_features": list(run.dataset.excluded_features),
            "status": market_report.get("status"),
            "gram_note_policy": run.report["provenance"]["market"].get(
                "gram_note_policy", "DISABLED"
            ),
            "horizons": market_horizons,
        },
        "news": {
            "feature_names": list(NEWS_FEATURE_NAMES),
            "status": news_report.get("status"),
            "horizons": news_horizons,
        },
        "combined": {"status": combined_report.get("status"), "horizons": combined_horizons},
        "provenance": run.report.get("provenance"),
        "real_world_acceptance": run.report.get("real_world_acceptance"),
        "safety": run.report.get("safety"),
    }
    return jsonable(artifact)


@contextmanager
def _atomic_text_output(path: Path) -> Iterator[TextIO]:
    path.parent.mkdir(parents=True, exist_ok=True)
    handle = tempfile.NamedTemporaryFile(
        dir=path.parent, encoding="utf-8", mode="w", delete=False
    )
    temporary = Path(handle.name)
    try:
        with handle:
            yield handle
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def write_json(payload: Mapping[str, Any], path: Path, *, compact: bool = False) -> Path:
    """Write strict JSON and publish the completed file atomically."""

    with _atomic_text_output(path) as handle:
        json.dump(
            jsonable(dict(payload)), handle, indent=None if compact else 2,
            separators=(",", ":") if compact else None, ensure_ascii=not compact,
            sort_keys=True, allow_nan=False,
        )
        handle.write("\n")
    return path


def write_report(report: Mapping[str, Any], output_dir: Path) -> Path:
    return write_json(report, Path(output_dir) / REPORT_FILENAME)


def write_artifact(artifact: Mapping[str, Any], output_dir: Path) -> Path:
    return write_json(artifact, Path(output_dir) / ARTIFACT_FILENAME)


def write_oof(run: ResearchRun, output_dir: Path) -> Path:
    """Persist the held-out decisions, targets and maturity for audit."""

    path = Path(output_dir) / OOF_FILENAME
    with _atomic_text_output(path) as handle:
        for horizon, market_block in run.market.report["horizons"].items():
            market = run.market.oof.get(horizon, ())
            news = run.news.oof.get(horizon, ())
            sources = {
                fold["fold"]: fold["forecast_policy"]["forecast_model"]
                for fold in market_block["folds"] if "forecast_policy" in fold
            }
            for row in market:
                # Partial model failures have no complete forecast policy.
                source = sources.get(row.fold_index)
                if source is not None:
                    _write_oof_row(handle, "market", horizon, source, row.as_dict())
            for row in news:
                _write_oof_row(handle, "news", horizon, "ridge_news_candidate", row)
            combined = run.combined["horizons"][horizon]
            weight = combined.get("weight_market")
            if weight is None:
                continue
            evaluated_folds = {block["block"] for block in combined["evaluation"]["blocks"]}
            pairs, _ = join_parent_oof(market, news)
            for pair in pairs:
                if pair.fold_index in evaluated_folds:
                    _write_oof_row(handle, "combined", horizon, "market_news_candidate", {
                        "origin_index": pair.origin_index,
                        "origin_epoch": pair.origin_epoch,
                        "fold_index": pair.fold_index,
                        "base_price_toman": pair.base_price_toman,
                        "target_epoch": pair.target_epoch,
                        "maturity_epoch": pair.maturity_epoch,
                        "realized_bps": pair.realized_bps,
                        "predicted_bps": weight * pair.market_bps + (1.0 - weight) * pair.news_bps,
                    })
    return path


def _write_oof_row(
    handle: TextIO, lane: str, horizon: str, source: str, row: Mapping[str, Any]
) -> None:
    record = {
        **row, "lane": lane, "horizon": horizon, "forecast_model": source,
        "predicted_price_toman": price_from_bps(row["base_price_toman"], row["predicted_bps"]),
        "realized_price_toman": price_from_bps(row["base_price_toman"], row["realized_bps"]),
    }
    handle.write(json.dumps(record, separators=(",", ":"), allow_nan=False) + "\n")


def load_artifact(path: Path) -> dict[str, Any]:
    payload = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(payload, dict):
        raise ValueError("artifact must be a JSON object")
    if payload.get("artifact_version") != ARTIFACT_VERSION:
        raise ValueError("unsupported artifact version")
    return payload


def infer_last_closed_origin(
    artifact: Mapping[str, Any],
    replay: MarketReplay,
    releases: Sequence[NewsRelease],
    *,
    news_provenance: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Score the last closed origin from a frozen artifact.

    Market evidence is recomputed from the supplied market replay; the news
    number is only emitted when the frozen news model is validated and recent
    point-in-time evidence exists.
    """

    dataset, materialised = replay.bars()
    origin = dataset.bar_end_epoch[-1] if len(dataset) else None
    fitted_at = artifact["fitted_at_origin_epoch"]
    earlier_than_fit = origin is not None and fitted_at is not None and origin < fitted_at
    market_contract_matches = artifact["market"]["gram_note_policy"] == replay.provenance.get(
        "gram_note_policy", "DISABLED"
    )
    specs = resolve_horizons(list(artifact["config"]["horizons"]))
    market_horizons: dict[str, Any] = {}
    news_horizons: dict[str, Any] = {}
    combined_horizons: dict[str, Any] = {}
    for spec in specs:
        market_horizons[spec.name] = _market_infer_horizon(
            artifact, dataset, spec, earlier_than_fit=earlier_than_fit,
            contract_matches=market_contract_matches,
        )
        news_horizons[spec.name] = _news_infer_horizon(
            artifact, dataset, releases, spec, earlier_than_fit=earlier_than_fit,
        )
        blend = artifact["combined"]["horizons"].get(spec.name, {})
        combined_horizons[spec.name] = combine_latest(
            spec, market_horizons[spec.name], news_horizons[spec.name],
            validated=bool(blend.get("advertised")),
            weight=blend.get("weight_market"), reason=blend.get("reason"),
        )
    predictions = []
    for spec in specs:
        name = spec.name
        predictions.append(
            _prediction_row("market", name, market_horizons[name])
        )
        predictions.append(_prediction_row("news", name, news_horizons[name]))
        predictions.append(
            _prediction_row(
                "combined",
                name,
                combined_horizons[name],
                fallback=combined_horizons[name].get("fallback_reason"),
            )
        )
    report = {
        "schema_version": INFER_SCHEMA_VERSION,
        "artifact_version": ARTIFACT_VERSION,
        "pipeline_version": PIPELINE_VERSION,
        "origin_epoch": origin,
        "fitted_at_origin_epoch": fitted_at,
        "closed_bar_cutoff_epoch": materialised.get("closed_bar_cutoff_epoch"),
        "materialised_bars": materialised,
        "safety": dict(artifact.get("safety") or {}),
        "config": artifact.get("config"),
        "provenance": {
            "market": replay.provenance,
            "news": dict(news_provenance or {"file": None, "records": len(releases)}),
            "artifact_real_world_acceptance": artifact.get("real_world_acceptance"),
        },
        "lanes": {
            "market": {"horizons": market_horizons},
            "news": {"horizons": news_horizons},
            "combined": {"horizons": combined_horizons},
        },
        "predictions": predictions,
    }
    return jsonable(report)


def _market_infer_horizon(
    artifact: Mapping[str, Any],
    dataset: CausalBarDataset,
    spec: HorizonSpec,
    *,
    earlier_than_fit: bool,
    contract_matches: bool,
) -> dict[str, Any]:
    block = dict((artifact.get("market", {}).get("horizons", {}) or {}).get(spec.name, {}))
    result: dict[str, Any] = {
        "status": MARKET_OK,
        "origin_epoch": dataset.bar_end_epoch[-1] if len(dataset) else None,
        "target_epoch": (
            dataset.bar_end_epoch[-1] + spec.seconds if len(dataset) else None
        ),
        "base_price_toman": (
            dataset.bar_price_toman[-1] if len(dataset) else None
        ),
        "predicted_return_bps": None,
        "predicted_price_toman": None,
        "interval_half_width_bps": None,
        "reason": None,
    }
    if not len(dataset):
        result["status"] = "ABSTAIN_NO_CLOSED_ORIGIN"
        result["reason"] = "no_closed_bar_in_replay_input"
        return result
    if earlier_than_fit:
        result["status"] = "ABSTAIN_ORIGIN_PRECEDES_FIT"
        result["reason"] = "forecast_origin_earlier_than_artifact_fit"
        return result
    if not contract_matches:
        result["status"] = "ABSTAIN_FEATURE_CONTRACT_MISMATCH"
        result["reason"] = "gram_note_capture_policy_differs_from_fit"
        return result
    if not block.get("advertised"):
        result["status"] = "ABSTAIN_HORIZON_NOT_VALIDATED"
        result["reason"] = block.get("status") or "horizon_not_advertised_at_fit"
        return result
    source = block.get("forecast_model")
    if source == BASELINE_PERSISTENCE:
        raw = 0.0
        result["reason"] = "persistence_selected_by_prior_out_of_fold_comparison"
    elif source == MODEL_NAME and block.get("booster"):
        try:
            row = np.asarray(
                [[dataset.feature(name)[-1] for name in artifact["market"]["feature_names"]]],
                dtype=np.float64,
            )
        except KeyError:
            result["status"] = "ABSTAIN_FEATURE_CONTRACT_MISMATCH"
            result["reason"] = "artifact_features_not_available_in_replay"
            return result
        row[~np.isfinite(row)] = np.nan
        booster = load_booster(str(block["booster"]))
        raw = float(booster.predict(row, num_threads=1)[0])
    else:
        result["status"] = "ABSTAIN_FEATURE_CONTRACT_MISMATCH"
        result["reason"] = "artifact_market_model_unavailable"
        return result
    if not np.isfinite(raw):
        result["status"] = "ABSTAIN_NONFINITE_MODEL_OUTPUT"
        result["reason"] = "market_model_result_invalid"
        return result
    predicted_bps, clipped = clip_forecast_bps(raw, spec.name)
    base = float(dataset.bar_price_toman[-1])
    result.update(
        {
            "forecast_model": source,
            "predicted_return_bps": float(predicted_bps),
            "predicted_price_toman": float(price_from_bps(base, predicted_bps)),
            "clipped": bool(clipped),
        }
    )
    half_width = block.get("interval_half_width_bps")
    if half_width is not None:
        result.update(
            {
                "interval_half_width_bps": float(half_width),
                "interval_price_low_toman": float(
                    price_from_bps(base, predicted_bps - float(half_width))
                ),
                "interval_price_high_toman": float(
                    price_from_bps(base, predicted_bps + float(half_width))
                ),
            }
        )
    return result


def _news_infer_horizon(
    artifact: Mapping[str, Any],
    dataset: CausalBarDataset,
    releases: Sequence[NewsRelease],
    spec: HorizonSpec,
    *,
    earlier_than_fit: bool,
) -> dict[str, Any]:
    block = dict((artifact.get("news", {}).get("horizons", {}) or {}).get(spec.name, {}))
    result: dict[str, Any] = {
        "status": "NO_NEWS_SUPPLIED" if not releases else "NEWS_EVIDENCE_UNAVAILABLE",
        "origin_epoch": dataset.bar_end_epoch[-1] if len(dataset) else None,
        "target_epoch": (
            dataset.bar_end_epoch[-1] + spec.seconds if len(dataset) else None
        ),
        "base_price_toman": (
            dataset.bar_price_toman[-1] if len(dataset) else None
        ),
        "predicted_return_bps": None,
        "predicted_price_toman": None,
        "reason": (
            "no_point_in_time_news_context_supplied"
            if not releases
            else "news_evidence_unavailable"
        ),
    }
    if not len(dataset):
        result["status"] = "ABSTAIN_NO_CLOSED_ORIGIN"
        result["reason"] = "no_closed_bar_in_replay_input"
        return result
    if earlier_than_fit:
        result["status"] = "ABSTAIN_ORIGIN_PRECEDES_FIT"
        result["reason"] = "forecast_origin_earlier_than_artifact_fit"
        return result
    if not releases:
        return result
    if not block.get("advertised") or not block.get("model"):
        result["status"] = "NEWS_MODEL_NOT_VALIDATED"
        result["reason"] = block.get("status") or "news_model_not_validated_at_fit"
        return result
    origin = dataset.bar_end_epoch[-1]
    feature_set = build_news_features(releases, (origin,), spec)
    lookback = int(feature_set.lookback_seconds)
    last_evidence = float(feature_set.last_evidence_epoch[-1])
    result["last_evidence_epoch"] = None if last_evidence < 0.0 else int(last_evidence)
    result["lookback_seconds"] = lookback
    if last_evidence < 0.0 or origin - last_evidence > lookback:
        result["status"] = "NEWS_EVIDENCE_UNAVAILABLE"
        result["reason"] = "no_recent_matured_release_inside_lookback"
        return result
    try:
        raw = news_predict_from_payload(dict(block["model"]), feature_set.matrix[-1])
    except (KeyError, TypeError, ValueError):
        result["status"] = "NEWS_ARTIFACT_CONTRACT_MISMATCH"
        result["reason"] = "news_model_incompatible_with_feature_contract"
        return result
    if not np.isfinite(raw):
        result["status"] = "ABSTAIN_NONFINITE_MODEL_OUTPUT"
        result["reason"] = "news_model_result_invalid"
        return result
    predicted_bps, clipped = clip_forecast_bps(raw, spec.name)
    base = float(dataset.bar_price_toman[-1])
    result.update(
        {
            "status": NEWS_OK,
            "predicted_return_bps": float(predicted_bps),
            "predicted_price_toman": float(price_from_bps(base, predicted_bps)),
            "clipped": bool(clipped),
            "reason": None,
        }
    )
    return result
