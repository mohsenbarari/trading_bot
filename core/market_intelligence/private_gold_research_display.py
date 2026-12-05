"""Project a saved gold research report into the operator dashboard."""

from __future__ import annotations

from datetime import datetime, timezone
import json
import math
from pathlib import Path
from typing import Any


REPORT_FILENAME = "private-gold-research-report-v1.json"
REPORT_SCHEMA = "private-gold-research-report-v1"
BUBBLE_REPORT_FILENAME = "private-gold-bubble-research-v1.json"
BUBBLE_REPORT_SCHEMA = "private-gold-bubble-research-v1"
MAX_REPORT_BYTES = 1_048_576
HORIZONS = {"15m": "۱۵ دقیقه", "2h": "۲ ساعت", "24h": "۲۴ ساعت", "7d": "۷ روز"}
LANES = ("market", "news", "combined")
PRICE_STATUSES = {
    "market": {"OK"},
    "news": {"OK"},
    "combined": {"COMBINED_ACTIVE", "MARKET_FALLBACK"},
}
DISPLAY_STATUSES = {
    "OK", "COMBINED_ACTIVE", "MARKET_FALLBACK", "NO_NEWS_SUPPLIED",
    "NEWS_MODEL_NOT_VALIDATED", "NEWS_EVIDENCE_UNAVAILABLE", "NEWS_INSUFFICIENT_HISTORY",
    "NEWS_INPUT_REJECTED", "INSUFFICIENT_COVERAGE", "ABSTAIN_INSUFFICIENT_PAIRED_SUPPORT",
}
FAMILY_LABELS = {
    "CALENDAR_JALALI": "تقویم شمسی",
    "INTRADAY_TIME": "ساعت معامله",
    "WEEKDAY_CLOSURE": "روز هفته و تعطیلی",
    "FX_TETHER_DYNAMICS": "هرات و تتر",
    "GLOBAL_GOLD_DYNAMICS": "اونس و برابری جهانی",
    "ORDER_FLOW_MICROSTRUCTURE": "جریان سفارش‌ها",
    "REGIME_AND_CARRY_PRESSURE": "تسویه و فشار بازار",
    "CAUSAL_AUTOREGRESSIVE_STATE": "رفتار اخیر قیمت",
    "MICRO_PULSE_AND_IGNITION": "جهش و جریان کانال",
    "ADAPTIVE_ROTATING_MOTIF_SCORES": "الگوهای معاملاتی کانال",
    "MULTI_SCALE_HORIZON_STATE": "رفتار قیمت در چند افق",
}
BUBBLE_FAMILY_LABELS = {
    "BUBBLE_REVERSION": "سطح حباب و بازگشت آن",
    "HERAT_DYNAMICS": "حرکت دلار هرات",
    "XAU_DYNAMICS": "حرکت اونس جهانی",
    "TETHER_PAXG": "تتر و فاصلهٔ پکس‌گلد",
    "ORDER_FLOW": "جریان سفارش‌ها",
    "SETTLEMENT": "نوع و تسویهٔ پیشنهادها",
    "LOCAL_CROSS_MARKET": "مظنهٔ اتحادیه و حباب سکه",
    "CHANNEL_PATTERNS": "الگوهای معاملاتی کانال",
    "CALENDAR_SESSION": "تقویم و ساعت معامله",
}


def _object(value: object) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _number(value: object, *, lower: float, upper: float) -> float | None:
    if type(value) not in (int, float):
        return None
    if not lower <= value <= upper or not math.isfinite(value):
        return None
    return float(value)


def _read_report(path: Path) -> dict[str, Any]:
    try:
        with Path(path).open("rb") as handle:
            data = handle.read(MAX_REPORT_BYTES + 1)
        if len(data) > MAX_REPORT_BYTES:
            return {}
        return _object(json.loads(data))
    except (OSError, ValueError, RecursionError):
        return {}


def load_research_display(path: Path) -> dict[str, Any] | None:
    """Read the real-data report without exposing its provenance or raw rows."""

    report = _read_report(path)
    provenance = _object(report.get("provenance"))
    target = _object(report.get("target"))
    if (
        report.get("schema_version") != REPORT_SCHEMA
        or provenance.get("synthetic_controlled_data") is not False
        or target.get("instrument") != "PRIVATE_MELTED_GOLD"
        or target.get("price_unit") != "TOMAN_PER_MESGHAL_750"
    ):
        return None

    lane_reports = _object(report.get("lanes"))
    market = _object(lane_reports.get("market"))
    market_horizons = _object(market.get("horizons"))
    market_evidence = _object(market.get("evidence"))
    predictions: dict[tuple[str, str], dict[str, Any]] = {}
    origins: set[float] = set()
    rows = report.get("predictions")
    if not isinstance(rows, list):
        return None
    for row in rows:
        data = _object(row)
        lane = data.get("lane")
        horizon = data.get("horizon")
        if (
            not isinstance(lane, str) or lane not in LANES
            or not isinstance(horizon, str) or horizon not in HORIZONS
        ):
            continue
        status = data.get("status")
        if not isinstance(status, str) or status not in DISPLAY_STATUSES:
            status = "UNAVAILABLE"
        origin = _number(data.get("origin_epoch"), lower=946_684_800, upper=4_102_444_800)
        if origin is not None:
            origins.add(origin)
        price = (
            _number(data.get("predicted_price_toman"), lower=1, upper=10**12)
            if status in PRICE_STATUSES[lane] else None
        )
        predictions[lane, horizon] = {
            "status": status,
            "price_toman": price,
            "persistence": data.get("forecast_model") == "persistence",
        }
    if len(origins) != 1 or not predictions:
        return None
    as_of = datetime.fromtimestamp(origins.pop(), tz=timezone.utc).isoformat()

    horizons: dict[str, Any] = {}
    for horizon in HORIZONS:
        metrics = _object(_object(market_horizons.get(horizon)).get("metrics"))
        model_metrics = _object(metrics.get("model"))
        baseline_metrics = _object(metrics.get("persistence"))
        evidence = _object(market_evidence.get(horizon))
        family_metrics = _object(evidence.get("families"))
        factors = []
        ranked = evidence.get("ranked_families")
        if isinstance(ranked, list):
            for family in ranked:
                if not isinstance(family, str) or family not in FAMILY_LABELS:
                    continue
                entry = _object(family_metrics.get(family))
                effect = _object(entry.get("measured_effect"))
                gain = _number(effect.get("mean_delta_abs_error_bps"), lower=-10_000, upper=10_000)
                if gain is not None:
                    factors.append({
                        "label": FAMILY_LABELS[family],
                        "gain_bps": gain,
                        "positive_on_holdout": entry.get("evidence_grade") == "POSITIVE_ON_HOLDOUT",
                    })
        horizons[horizon] = {
            "lanes": {lane: predictions.get((lane, horizon), {}) for lane in LANES},
            "model_mae_toman": _number(model_metrics.get("mae_toman"), lower=0, upper=10**12),
            "baseline_mae_toman": _number(baseline_metrics.get("mae_toman"), lower=0, upper=10**12),
            "nonoverlapping_windows": _number(
                metrics.get("nonoverlapping_label_windows"), lower=0, upper=10**8
            ),
            "factors": factors,
        }
    return {"as_of_utc": as_of, "horizons": horizons}


def load_bubble_display(path: Path) -> dict[str, Any] | None:
    """Expose evidence about changes in the market premium from a real replay."""

    report = _read_report(path)
    target = _object(report.get("target"))
    if (
        report.get("schema_version") != BUBBLE_REPORT_SCHEMA
        or report.get("controlled_inputs") is not False
        or target.get("outcome") != "future_minus_origin_log_bubble_bps"
        or target.get("reference_market") != "PAPER_NORMAL_TOMORROW"
    ):
        return None
    coverage = _object(report.get("coverage"))
    latest = _number(
        coverage.get("last_direct_reference_epoch"), lower=946_684_800, upper=4_102_444_800
    )
    raw_horizons = _object(report.get("horizons"))
    horizons: dict[str, Any] = {}
    for horizon in HORIZONS:
        block = _object(raw_horizons.get(horizon))
        if not block:
            continue
        factors = []
        families = _object(block.get("families"))
        ranking = block.get("ranking")
        for key in ranking if isinstance(ranking, list) else ():
            if not isinstance(key, str) or key not in BUBBLE_FAMILY_LABELS:
                continue
            row = _object(families.get(key))
            drop_gain = _number(row.get("heldout_mae_gain_bps"), lower=-10_000, upper=10_000)
            incremental = _number(row.get("gain_over_bubble_controls_bps"), lower=-10_000, upper=10_000)
            if drop_gain is None or incremental is None:
                continue
            variable = row.get("example_feature")
            factors.append({
                "label": BUBBLE_FAMILY_LABELS[key],
                "gain_without_family_bps": drop_gain,
                "gain_added_to_controls_bps": incremental,
                "supported": row.get("robust_to_stricter_freshness") is True
                and row.get("grade") == "SUPPORTED",
                "primary_evidence": row.get("grade") == "SUPPORTED",
                "feature": variable if isinstance(variable, str) and len(variable) < 80 else None,
                "direction": row.get("example_feature_direction")
                if row.get("example_direction_repeated") is True
                and row.get("example_feature_direction") in ("INCREASE", "DECREASE") else None,
            })
        metrics = _object(block.get("metrics"))
        horizons[horizon] = {
            "factors": factors,
            "holdout_rows": _number(block.get("holdout_rows"), lower=0, upper=10**8),
            "windows": _number(block.get("nonoverlapping_label_windows"), lower=0, upper=10**8),
            "blocks": _number(block.get("resampling_blocks"), lower=0, upper=10**8),
            "persistence_mae_bps": _number(metrics.get("persistence_mae_bps"), lower=0, upper=10_000),
            "bubble_control_mae_bps": _number(metrics.get("bubble_control_mae_bps"), lower=0, upper=10_000),
            "full_mae_bps": _number(metrics.get("full_mae_bps"), lower=0, upper=10_000),
        }
    if not horizons:
        return None
    return {
        "as_of_utc": datetime.fromtimestamp(latest, tz=timezone.utc).isoformat() if latest else None,
        "direct_bars": _number(coverage.get("fresh_direct_reference_bars"), lower=0, upper=10**8),
        "price_bars": _number(coverage.get("closed_price_bars"), lower=0, upper=10**8),
        "horizons": horizons,
    }
