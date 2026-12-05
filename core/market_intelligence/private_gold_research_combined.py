"""Combined research lane: a small constrained blend of the two parents.

The blend is fitted only on *paired* parent out-of-fold predictions that share
the identical origin, horizon and Toman base, and it is evaluated strictly
later, on exactly the common support, against each parent.  A combined number is
advertised only when it shows measured incremental skill over the stronger
parent across more than one evaluation block.  Otherwise the lane returns an
explicitly named market fallback carrying the market lane's original price.

No combination output is ever fed back into a parent model.
"""

from __future__ import annotations

from dataclasses import dataclass
import math
import time
from typing import Any, Iterable, Mapping, Sequence

import numpy as np

from core.market_intelligence.private_gold_factor_model import jsonable
from core.market_intelligence.private_gold_research_core import (
    HorizonSpec,
    clip_forecast_bps,
    nonoverlapping_label_windows,
    price_from_bps,
    resolve_horizons,
)

COMBINED_LANE_VERSION = "private-gold-combined-lane-v1"

WEIGHT_STEP = 0.05
MIN_PAIRED_ROWS = 30
MIN_EVAL_BLOCKS = 2
MIN_RELATIVE_IMPROVEMENT = 0.01

STATUS_COMBINED_ACTIVE = "COMBINED_ACTIVE"
STATUS_MARKET_FALLBACK = "MARKET_FALLBACK"
STATUS_ABSTAIN = "ABSTAIN_INSUFFICIENT_PAIRED_SUPPORT"


@dataclass(frozen=True, slots=True)
class PairedPrediction:
    origin_index: int
    origin_epoch: int
    day_index: int
    fold_index: int
    base_price_toman: float
    market_bps: float
    news_bps: float
    realized_bps: float
    target_epoch: int | None = None
    maturity_epoch: int | None = None


def _row_mapping(row: Any) -> Mapping[str, Any]:
    """Accept a lane's OOF row as either a mapping or a dataclass-like object."""

    if isinstance(row, Mapping):
        return row
    as_dict = getattr(row, "as_dict", None)
    if callable(as_dict):
        return as_dict()
    return {
        key: getattr(row, key)
        for key in (
            "origin_index",
            "origin_epoch",
            "day_index",
            "fold_index",
            "base_price_toman",
            "predicted_bps",
            "realized_bps",
        )
    }


def join_parent_oof(
    market_rows: Sequence[Any],
    news_rows: Sequence[Any],
) -> tuple[list[PairedPrediction], dict[str, int]]:
    """Join parent OOF rows only where origin, horizon and base are identical."""

    market_rows = [_row_mapping(row) for row in market_rows]
    news_rows = [_row_mapping(row) for row in news_rows]
    audit = {
        "market_rows": len(market_rows),
        "news_rows": len(news_rows),
        "paired_rows": 0,
        "origin_missing_in_news": 0,
        "base_mismatch": 0,
        "target_mismatch": 0,
    }
    news_by_origin = {int(row["origin_index"]): row for row in news_rows}
    paired: list[PairedPrediction] = []
    for row in market_rows:
        index = int(row["origin_index"])
        partner = news_by_origin.get(index)
        if partner is None:
            audit["origin_missing_in_news"] += 1
            continue
        if int(partner["origin_epoch"]) != int(row["origin_epoch"]):
            audit["origin_missing_in_news"] += 1
            continue
        if not math.isclose(
            float(partner["base_price_toman"]),
            float(row["base_price_toman"]),
            rel_tol=1e-12,
        ):
            audit["base_mismatch"] += 1
            continue
        if (
            row.get("target_epoch") != partner.get("target_epoch")
            or row.get("maturity_epoch") != partner.get("maturity_epoch")
        ):
            audit["target_mismatch"] += 1
            continue
        if not math.isclose(
            float(partner["realized_bps"]),
            float(row["realized_bps"]),
            rel_tol=1e-9,
            abs_tol=1e-9,
        ):
            audit["target_mismatch"] += 1
            continue
        market_bps = float(row["predicted_bps"])
        news_bps = float(partner["predicted_bps"])
        if not (math.isfinite(market_bps) and math.isfinite(news_bps)):
            continue
        paired.append(
            PairedPrediction(
                origin_index=index,
                origin_epoch=int(row["origin_epoch"]),
                day_index=int(row["day_index"]),
                fold_index=int(row["fold_index"]),
                base_price_toman=float(row["base_price_toman"]),
                market_bps=market_bps,
                news_bps=news_bps,
                realized_bps=float(row["realized_bps"]),
                target_epoch=row.get("target_epoch"),
                maturity_epoch=row.get("maturity_epoch"),
            )
        )
    paired.sort(key=lambda item: (item.origin_epoch, item.origin_index))
    audit["paired_rows"] = len(paired)
    return paired, audit


def _mae(predicted: np.ndarray, realized: np.ndarray) -> float:
    return float(np.mean(np.abs(predicted - realized)))


def _select_weight(
    market: np.ndarray, news: np.ndarray, realized: np.ndarray
) -> tuple[float, float]:
    """Grid search on the simplex; ties prefer the market parent."""

    best_weight = 1.0
    best_mae = _mae(market, realized)
    steps = int(round(1.0 / WEIGHT_STEP))
    for step in range(steps - 1, -1, -1):
        weight = step * WEIGHT_STEP
        blended = weight * market + (1.0 - weight) * news
        candidate = _mae(blended, realized)
        if candidate < best_mae - 1e-12:
            best_mae = candidate
            best_weight = float(weight)
    return best_weight, float(best_mae)


@dataclass(frozen=True, slots=True)
class CombinedBlend:
    horizon: str
    status: str
    weight_market: float | None
    reason: str | None
    fit_rows: int
    fit_blocks: int
    evaluation: dict[str, Any]
    audit: dict[str, int]


def _evaluate_blocks(
    rows: Sequence[PairedPrediction], weight: float
) -> list[dict[str, Any]]:
    """Per-block paired comparison against each parent on common support."""

    blocks: dict[int, list[PairedPrediction]] = {}
    for row in rows:
        blocks.setdefault(row.fold_index, []).append(row)
    output: list[dict[str, Any]] = []
    for fold_index in sorted(blocks):
        block = blocks[fold_index]
        market = np.asarray([row.market_bps for row in block], dtype=np.float64)
        news = np.asarray([row.news_bps for row in block], dtype=np.float64)
        realized = np.asarray([row.realized_bps for row in block], dtype=np.float64)
        blended = weight * market + (1.0 - weight) * news
        market_mae = _mae(market, realized)
        news_mae = _mae(news, realized)
        combined_mae = _mae(blended, realized)
        stronger = min(market_mae, news_mae)
        output.append(
            {
                "block": int(fold_index),
                "rows": int(len(block)),
                "days": int(len({row.day_index for row in block})),
                "market_mae_bps": float(market_mae),
                "news_mae_bps": float(news_mae),
                "combined_mae_bps": float(combined_mae),
                "stronger_parent": "market" if market_mae <= news_mae else "news",
                "delta_vs_stronger_parent_bps": float(stronger - combined_mae),
                "relative_improvement_vs_stronger_parent": (
                    float((stronger - combined_mae) / stronger)
                    if stronger > 0.0
                    else None
                ),
            }
        )
    return output


def fit_combined_horizon(
    horizon: str,
    paired: Sequence[PairedPrediction],
) -> tuple[CombinedBlend, float | None]:
    """Fit the blend on past paired OOF rows, then score later blocks only."""

    audit = {
        "paired_rows": len(paired),
        "fit_rows": 0,
        "evaluated_rows": 0,
        "fit_blocks": 0,
        "evaluation_blocks": 0,
    }
    folds = sorted({row.fold_index for row in paired})
    if len(paired) < MIN_PAIRED_ROWS or len(folds) < MIN_EVAL_BLOCKS + 1:
        return (
            CombinedBlend(
                horizon=horizon,
                status=STATUS_ABSTAIN,
                weight_market=None,
                reason="insufficient_paired_out_of_fold_origins",
                fit_rows=0,
                fit_blocks=0,
                evaluation={},
                audit=audit,
            ),
            None,
        )
    evaluation_folds = folds[-MIN_EVAL_BLOCKS:]
    eval_rows = [row for row in paired if row.fold_index in evaluation_folds]
    validation_start = min(row.origin_epoch for row in eval_rows)
    horizon_maturity = resolve_horizons((horizon,))[0].maturity_seconds
    fit_rows = [
        row for row in paired
        if row.fold_index < evaluation_folds[0]
        and max(row.origin_epoch + horizon_maturity, row.maturity_epoch or 0) < validation_start
    ]
    audit["fit_rows"] = len(fit_rows)
    audit["evaluated_rows"] = len(eval_rows)
    audit["fit_blocks"] = len({row.fold_index for row in fit_rows})
    audit["evaluation_blocks"] = len({row.fold_index for row in eval_rows})
    if len(fit_rows) < MIN_PAIRED_ROWS or len(eval_rows) < MIN_PAIRED_ROWS:
        return (
            CombinedBlend(
                horizon=horizon,
                status=STATUS_ABSTAIN,
                weight_market=None,
                reason="insufficient_rows_on_one_side_of_the_split",
                fit_rows=len(fit_rows),
                fit_blocks=audit["fit_blocks"],
                evaluation={},
                audit=audit,
            ),
            None,
        )
    fit_market = np.asarray([row.market_bps for row in fit_rows], dtype=np.float64)
    fit_news = np.asarray([row.news_bps for row in fit_rows], dtype=np.float64)
    fit_realized = np.asarray([row.realized_bps for row in fit_rows], dtype=np.float64)
    weight, _fit_mae = _select_weight(fit_market, fit_news, fit_realized)
    blocks = _evaluate_blocks(eval_rows, weight)
    eval_market = np.asarray([row.market_bps for row in eval_rows], dtype=np.float64)
    eval_news = np.asarray([row.news_bps for row in eval_rows], dtype=np.float64)
    eval_realized = np.asarray(
        [row.realized_bps for row in eval_rows], dtype=np.float64
    )
    blended = weight * eval_market + (1.0 - weight) * eval_news
    market_mae = _mae(eval_market, eval_realized)
    news_mae = _mae(eval_news, eval_realized)
    combined_mae = _mae(blended, eval_realized)
    stronger_name = "market" if market_mae <= news_mae else "news"
    stronger_mae = min(market_mae, news_mae)
    relative = (
        float((stronger_mae - combined_mae) / stronger_mae)
        if stronger_mae > 0.0
        else None
    )
    positive_blocks = int(
        sum(1 for item in blocks if item["delta_vs_stronger_parent_bps"] > 0.0)
    )
    independent_windows = nonoverlapping_label_windows(
        [
            (row.origin_epoch, max(row.maturity_epoch or 0, row.origin_epoch + horizon_maturity))
            for row in eval_rows
        ]
    )
    incremental = bool(
        len(blocks) >= MIN_EVAL_BLOCKS
        and positive_blocks >= MIN_EVAL_BLOCKS
        and independent_windows >= MIN_EVAL_BLOCKS
        and relative is not None
        and relative >= MIN_RELATIVE_IMPROVEMENT
    )
    evaluation = {
        "rows": int(len(eval_rows)),
        "days": int(len({row.day_index for row in eval_rows})),
        "market_mae_bps": float(market_mae),
        "news_mae_bps": float(news_mae),
        "combined_mae_bps": float(combined_mae),
        "stronger_parent": stronger_name,
        "relative_improvement_vs_stronger_parent": relative,
        "incremental_skill": incremental,
        "positive_blocks": positive_blocks,
        "nonoverlapping_label_windows": independent_windows,
        "blocks": blocks,
        "split": {
            "fit_blocks": audit["fit_blocks"],
            "evaluation_blocks": audit["evaluation_blocks"],
            "evaluated_after_fit": True,
        },
    }
    status = STATUS_COMBINED_ACTIVE if incremental else STATUS_MARKET_FALLBACK
    reason = (
        None if incremental else "no_measured_incremental_skill_over_stronger_parent"
    )
    return (
        CombinedBlend(
            horizon=horizon,
            status=status,
            weight_market=float(weight),
            reason=reason,
            fit_rows=len(fit_rows),
            fit_blocks=audit["fit_blocks"],
            evaluation=evaluation,
            audit=audit,
        ),
        weight,
    )


def run_combined_lane(
    market_oof: Mapping[str, Sequence[Mapping[str, Any]]],
    news_oof: Mapping[str, Sequence[Mapping[str, Any]]],
    market_latest: Mapping[str, Mapping[str, Any]],
    news_latest: Mapping[str, Mapping[str, Any]],
    *,
    horizons: Sequence[str] | None = None,
) -> dict[str, Any]:
    """Blend the parents per horizon, preserving both outputs and coverage."""

    started = time.time()
    specs = resolve_horizons(horizons)
    report: dict[str, Any] = {
        "lane": "combined",
        "version": COMBINED_LANE_VERSION,
        "isolation": {
            "join_keys": ["origin_epoch", "horizon", "base_price_toman", "target_epoch"],
            "feedback_into_parents": False,
            "parents_kept_separate": True,
            "note": (
                "blend weights and intervals are fitted on paired parent "
                "out-of-fold predictions and never return to a parent"
            ),
        },
        "coverage_audit": {},
        "horizons": {},
        "status": STATUS_ABSTAIN,
    }
    any_active = False
    any_fallback = False
    for spec in specs:
        horizon = spec.name
        market_rows = list(market_oof.get(horizon, ()))
        news_rows = list(news_oof.get(horizon, ()))
        paired, join_audit = join_parent_oof(market_rows, news_rows)
        blend, weight = fit_combined_horizon(horizon, paired)
        market_latest_row = dict(market_latest.get(horizon, {}))
        news_latest_row = dict(news_latest.get(horizon, {}))
        latest = combine_latest(
            spec, market_latest_row, news_latest_row,
            validated=blend.status == STATUS_COMBINED_ACTIVE,
            weight=weight, reason=blend.reason,
        )
        report["coverage_audit"][horizon] = {
            **join_audit,
            "market_oof_rows": len(market_rows),
            "news_oof_rows": len(news_rows),
            "market_oof_available": bool(market_rows),
            "news_oof_available": bool(news_rows),
        }
        report["horizons"][horizon] = {
            "horizon": horizon,
            "status": blend.status,
            "reason": blend.reason,
            "weight_market": blend.weight_market,
            "weight_news": (
                None if blend.weight_market is None else 1.0 - blend.weight_market
            ),
            "fit": {
                "rows": int(blend.fit_rows),
                "blocks": int(blend.fit_blocks),
                "source": "paired_parent_out_of_fold_predictions",
            },
            "evaluation": blend.evaluation,
            "audit": blend.audit,
            "latest": latest,
            "parents": {
                "market": {
                    "status": market_latest_row.get("status"),
                    "predicted_price_toman": market_latest_row.get(
                        "predicted_price_toman"
                    ),
                    "predicted_return_bps": market_latest_row.get(
                        "predicted_return_bps"
                    ),
                },
                "news": {
                    "status": news_latest_row.get("status"),
                    "predicted_price_toman": news_latest_row.get(
                        "predicted_price_toman"
                    ),
                    "predicted_return_bps": news_latest_row.get(
                        "predicted_return_bps"
                    ),
                    "abstain_reason": news_latest_row.get("reason"),
                },
            },
        }
        if latest["status"] == STATUS_COMBINED_ACTIVE:
            any_active = True
        if latest.get("status") == STATUS_MARKET_FALLBACK:
            any_fallback = True
    if any_active:
        report["status"] = STATUS_COMBINED_ACTIVE
    elif any_fallback:
        report["status"] = STATUS_MARKET_FALLBACK
    else:
        report["status"] = STATUS_ABSTAIN
    report["timing"] = {"seconds": float(time.time() - started)}
    return jsonable(report)


def combine_latest(
    spec: HorizonSpec,
    market_latest: Mapping[str, Any],
    news_latest: Mapping[str, Any],
    *,
    validated: bool,
    weight: float | None,
    reason: str | None,
) -> dict[str, Any]:
    """Combined point forecast for the last closed origin, or a named fallback."""

    horizon = spec.name
    result: dict[str, Any] = {
        "status": STATUS_ABSTAIN,
        "origin_epoch": market_latest.get("origin_epoch"),
        "target_epoch": market_latest.get("target_epoch"),
        "base_price_toman": market_latest.get("base_price_toman"),
        "predicted_return_bps": None,
        "predicted_price_toman": None,
        "weight_market": weight,
        "reason": reason or "no_combined_signal",
    }
    market_ok = market_latest.get("status") == "OK"
    news_ok = news_latest.get("status") == "OK"
    same_origin = (
        market_latest.get("origin_epoch") is not None
        and market_latest.get("origin_epoch") == news_latest.get("origin_epoch")
        and market_latest.get("target_epoch") == news_latest.get("target_epoch")
        and market_latest.get("base_price_toman")
        == news_latest.get("base_price_toman")
    )
    if (
        validated and weight is not None and 0.0 <= weight <= 1.0
        and market_ok and news_ok and same_origin
    ):
        market_bps = float(market_latest["predicted_return_bps"])
        news_bps = float(news_latest["predicted_return_bps"])
        combined_bps, clipped = clip_forecast_bps(
            float(weight) * market_bps + (1.0 - float(weight)) * news_bps, horizon
        )
        base = float(market_latest["base_price_toman"])
        result.update(
            {
                "status": STATUS_COMBINED_ACTIVE,
                "forecast_model": "market_news_blend",
                "origin_epoch": int(market_latest["origin_epoch"]),
                "target_epoch": market_latest.get("target_epoch"),
                "base_price_toman": base,
                "predicted_return_bps": float(combined_bps),
                "predicted_price_toman": float(price_from_bps(base, combined_bps)),
                "clipped": bool(clipped),
                "reason": None,
            }
        )
        return result
    if market_ok and market_latest.get("predicted_price_toman") is not None:
        reason = (
            "news_unavailable_for_combined_signal"
            if not news_ok
            else (reason or "combined_signal_not_advertised")
        )
        result.update(
            {
                "status": STATUS_MARKET_FALLBACK,
                "forecast_model": market_latest.get("forecast_model"),
                "origin_epoch": int(market_latest["origin_epoch"]),
                "predicted_return_bps": float(market_latest["predicted_return_bps"]),
                "predicted_price_toman": float(
                    market_latest["predicted_price_toman"]
                ),
                "fallback_reason": reason,
                "reason": reason,
            }
        )
        return result
    result["reason"] = (
        reason or market_latest.get("reason") or "no_market_prediction_for_the_last_origin"
    )
    return result
