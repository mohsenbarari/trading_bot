"""Project a saved gold research report into the operator dashboard."""

from __future__ import annotations

from datetime import datetime, timezone
import json
import math
from pathlib import Path
from typing import Any

from core.market_intelligence.private_gold_bubble_reference import (
    BUBBLE_REFERENCE_POLICY,
    LEGACY_BUBBLE_REFERENCE_POLICIES,
)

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
    "CALENDAR_SESSION": "تقویم و ساعت بازار",
}
BUBBLE_ZONE_LABELS = {
    "NEGATIVE": "حباب منفی", "NEAR_PARITY": "نزدیک برابری", "POSITIVE": "حباب مثبت",
}
BUBBLE_TRANSITION_LABELS = {
    "ENTER_POSITIVE": "ورود به حباب مثبت",
    "ENTER_NEGATIVE": "ورود به حباب منفی",
    "MORE_POSITIVE": "مثبت‌تر",
    "MORE_NEGATIVE": "منفی‌تر",
    "TOWARD_PARITY": "حرکت به سمت برابری",
    "STABLE": "تغییر کم",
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
        or target.get("market_inputs") != ["offers", "quotes"]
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


def _bubble_rates(value: object) -> dict[str, float]:
    raw = _object(value)
    rates = {}
    for event in BUBBLE_TRANSITION_LABELS:
        rate = _number(raw.get(event), lower=0, upper=1)
        if rate is not None:
            rates[event] = rate
    return rates


def _bubble_transitions(value: object) -> dict[str, Any]:
    block = _object(value)
    history = _object(block.get("observed_by_start"))
    observed = {}
    for zone in BUBBLE_ZONE_LABELS:
        data = _object(history.get(zone))
        if not data:
            continue
        observed[zone] = {
            "rows": _number(data.get("rows"), lower=0, upper=10**8),
            "windows": _number(data.get("nonoverlapping_windows"), lower=0, upper=10**8),
            "positive": _number(data.get("final_positive_share"), lower=0, upper=1),
            "negative": _number(data.get("final_negative_share"), lower=0, upper=1),
            "rates": _bubble_rates(data.get("transition_rates")),
            **{
                key: _number(data.get(key), lower=-10_000, upper=10_000)
                for key in ("median_change_bps", "change_p10_bps", "change_p90_bps")
            },
        }
    scenario = _object(block.get("latest_replay_scenario"))
    stamp = _number(scenario.get("origin_epoch"), lower=946_684_800, upper=4_102_444_800)
    zone = scenario.get("start_zone")
    latest = None
    if stamp is not None and isinstance(zone, str) and zone in BUBBLE_ZONE_LABELS:
        latest = {
            "as_of_utc": datetime.fromtimestamp(stamp, tz=timezone.utc).isoformat(),
            "start_zone": zone,
            "state_baseline": scenario.get("status") == "HISTORICAL_STATE_BASELINE",
            "windows": _number(scenario.get("past_state_nonoverlapping_windows"), lower=0, upper=10**8),
            "positive": _number(scenario.get("final_positive_probability"), lower=0, upper=1),
            "negative": _number(scenario.get("final_negative_probability"), lower=0, upper=1),
            "rates": _bubble_rates(scenario.get("transition_probabilities")),
            **{
                key: _number(scenario.get(key), lower=-10_000, upper=10_000)
                for key in ("start_bps", "median_change_bps", "change_p10_bps", "change_p90_bps")
            },
        }
    metrics = _object(block.get("metrics"))
    return {
        "observed": observed, "scenario": latest,
        "factor_brier": _number(metrics.get("full_brier"), lower=0, upper=2),
        "state_baseline_brier": _number(metrics.get("past_state_frequencies_brier"), lower=0, upper=2),
    }


def _bubble_condition(value: object) -> dict[str, Any] | None:
    """Choose a displayed contrast by sample support, without ranking its effect."""

    raw = _object(value)
    comparable = []
    for zone in BUBBLE_ZONE_LABELS:
        state = _object(raw.get(zone))
        low, high = _object(state.get("low")), _object(state.get("high"))
        low_move = _number(low.get("mean_change_bps"), lower=-10_000, upper=10_000)
        high_move = _number(high.get("mean_change_bps"), lower=-10_000, upper=10_000)
        windows = _number(state.get("nonoverlapping_windows"), lower=0, upper=10**8)
        if None not in (windows, low_move, high_move):
            comparable.append({
                "zone": zone, "windows": windows, "low_move": low_move, "high_move": high_move,
                "low_rates": _bubble_rates(low.get("transition_rates")),
                "high_rates": _bubble_rates(high.get("transition_rates")),
            })
    return max(comparable, key=lambda row: row["windows"], default=None)


def _bubble_rules(rules: object) -> list[dict[str, Any]]:
    patterns = []
    for entry in rules[:3] if isinstance(rules, list) else ():
        rule = _object(entry)
        conditions = []
        terms = rule.get("conditions")
        for term in terms[:3] if isinstance(terms, list) else ():
            term = _object(term)
            label, operator = term.get("label_fa"), term.get("operator")
            threshold = _number(term.get("threshold"), lower=-10**9, upper=10**9)
            if isinstance(label, str) and len(label) < 180 and operator in (">", "<=") and threshold is not None:
                conditions.append({"label": label, "operator": operator, "threshold": threshold})
        if conditions:
            patterns.append({
                "conditions": conditions,
                "rows": _number(rule.get("holdout_rows"), lower=0, upper=10**8),
                "windows": _number(rule.get("nonoverlapping_windows"), lower=0, upper=10**8),
                "median_bps": _number(rule.get("observed_median_change_bps"), lower=-10_000, upper=10_000),
                "amount_supported": _object(rule.get("amount")).get("supported") is True,
                "transition_supported": _object(rule.get("transition")).get("supported") is True,
                "sign_supported": _object(rule.get("sign")).get("supported") is True,
                "interval_supported": _object(rule.get("interval")).get("supported") is True,
                "median_absolute_bps": _number(
                    rule.get("observed_median_absolute_change_bps"), lower=0, upper=10_000,
                ),
                "positive_share": _number(rule.get("observed_final_positive_share"), lower=0, upper=1),
            })
    return patterns


def _bubble_distribution(value: object) -> dict[str, Any]:
    block = _object(value)
    if not block:
        return {}
    scores = _object(block.get("scores"))
    model, baseline = _object(scores.get("conditional_shape")), _object(scores.get("past_state"))
    comparisons = _object(_object(block.get("comparisons")).get("past_state"))
    metrics = {}
    for metric, maximum in (("transition", 2), ("sign", 1), ("interval", 100_000)):
        shaped = _number(model.get(metric), lower=0, upper=maximum)
        history = _number(baseline.get(metric), lower=0, upper=maximum)
        if shaped is not None and history is not None:
            metrics[metric] = {
                "shaped": shaped, "past": history,
                "supported": _object(comparisons.get(metric)).get("supported") is True,
            }
    return {
        "metrics": metrics,
        "patterns": _bubble_rules(block.get("rules")),
        "tested": _number(block.get("tested_rules"), lower=0, upper=10**8),
        "windows": _number(block.get("nonoverlapping_windows"), lower=0, upper=10**8),
        "forward_windows": _number(
            _object(block.get("forward")).get("windows"), lower=0, upper=10**8,
        ),
    }


def _bubble_discovery(value: object) -> dict[str, Any]:
    block = _object(value)
    if not block:
        return {}
    return {
        "patterns": _bubble_rules(block.get("rules")),
        "tested": _number(block.get("tested_rules"), lower=0, upper=10**8),
        "full_brier": _number(block.get("brier"), lower=0, upper=2),
        "past_state_brier": _number(block.get("past_state_brier"), lower=0, upper=2),
        "distribution": _bubble_distribution(block.get("distribution")),
    }


def _display_status(
    status: str, *, reason: str | None = None, schema_version: str | None = None,
    market_inputs: Any = None,
) -> dict[str, Any]:
    return {
        "status": status,
        "reason": reason,
        "schema_version": schema_version,
        "market_inputs": market_inputs,
    }


def _reported_market_inputs(target: dict[str, Any]) -> list[str] | None:
    """Return the declared input list only when it is a clean string list."""

    value = target.get("market_inputs")
    if isinstance(value, list) and all(isinstance(item, str) for item in value):
        return list(value)
    return None


def inspect_display_report_status(path: Path, *, kind: str) -> dict[str, Any]:
    """Diagnose why a saved display report loads or is refused.

    Read-only: returns only a status, a short reason code, the schema label and
    the declared input list.  Raw rows, provenance filenames and paths never
    leave this function.
    """

    if kind not in ("research", "bubble"):
        raise ValueError("kind must be 'research' or 'bubble'")
    expected_schema = REPORT_SCHEMA if kind == "research" else BUBBLE_REPORT_SCHEMA
    source = Path(path)
    try:
        with source.open("rb") as handle:
            data = handle.read(MAX_REPORT_BYTES + 1)
    except OSError:
        return _display_status("MISSING")
    if len(data) > MAX_REPORT_BYTES:
        return _display_status("OVERSIZED")
    try:
        report = json.loads(data)
    except (ValueError, RecursionError):
        return _display_status("INVALID_JSON")
    if not isinstance(report, dict):
        return _display_status("INVALID_JSON")

    schema = report.get("schema_version")
    schema_version = schema if isinstance(schema, str) else None
    target = _object(report.get("target"))
    market_inputs = _reported_market_inputs(target)

    def rejected(reason: str) -> dict[str, Any]:
        return _display_status(
            "REJECTED", reason=reason, schema_version=schema_version,
            market_inputs=market_inputs,
        )

    if schema != expected_schema:
        return rejected("schema_mismatch")
    if kind == "research":
        if _object(report.get("provenance")).get("synthetic_controlled_data") is not False:
            return rejected("synthetic_controlled_data")
        if (
            target.get("instrument") != "PRIVATE_MELTED_GOLD"
            or target.get("price_unit") != "TOMAN_PER_MESGHAL_750"
        ):
            return rejected("target_mismatch")
    else:
        if report.get("controlled_inputs") is not False:
            return rejected("synthetic_controlled_data")
        if (
            target.get("outcome") != "future_minus_origin_log_bubble_bps"
            or target.get("reference_market") != "PAPER_NORMAL_TOMORROW"
        ):
            return rejected("target_mismatch")
    if market_inputs != ["offers", "quotes"]:
        return rejected("missing_or_mismatched_market_inputs")
    if kind == "research":
        if not isinstance(report.get("predictions"), list):
            return rejected("missing_prediction_rows")
    else:
        raw_horizons = report.get("horizons")
        if not isinstance(raw_horizons, dict) or not any(
            _object(raw_horizons.get(horizon)) for horizon in HORIZONS
        ):
            return rejected("empty_horizons")

    loader = load_research_display if kind == "research" else load_bubble_display
    if loader(source) is None:
        return rejected("display_rejected")
    return _display_status(
        "OK", schema_version=schema_version, market_inputs=market_inputs
    )


def load_bubble_display(path: Path) -> dict[str, Any] | None:
    """Expose evidence about changes in the market premium from a real replay."""

    report = _read_report(path)
    target = _object(report.get("target"))
    if (
        report.get("schema_version") != BUBBLE_REPORT_SCHEMA
        or report.get("controlled_inputs") is not False
        or target.get("outcome") != "future_minus_origin_log_bubble_bps"
        or target.get("reference_market") != "PAPER_NORMAL_TOMORROW"
        or target.get("market_inputs") != ["offers", "quotes"]
    ):
        return None
    coverage = _object(report.get("coverage"))
    observed_policy = target.get("reference_policy") in (
        BUBBLE_REFERENCE_POLICY, *LEGACY_BUBBLE_REFERENCE_POLICIES
    )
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
            transition = _object(row.get("transition_evidence"))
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
                "transition_evidence": transition.get("grade") == "SUPPORTED",
                "robust_transition_evidence": transition.get("robust_to_stricter_freshness") is True,
                "transition_gain": _number(transition.get("addition_gain"), lower=-2, upper=2),
                "condition": _bubble_condition(row.get("conditions")),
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
            "transitions": _bubble_transitions(block.get("transitions")),
            "discovery": _bubble_discovery(block.get("discovery")),
        }
    if not horizons:
        return None
    return {
        "as_of_utc": datetime.fromtimestamp(latest, tz=timezone.utc).isoformat() if latest else None,
        "direct_bars": _number(
            coverage.get("observed_reference_bars" if observed_policy else "fresh_direct_reference_bars"),
            lower=0, upper=10**8,
        ),
        "price_bars": _number(coverage.get("closed_price_bars"), lower=0, upper=10**8),
        "observed_policy": observed_policy,
        "reference_policy": target.get("reference_policy"),
        "today_bars": _number(coverage.get("herat_today_selected_bars"), lower=0, upper=10**8),
        "carried_bars": _number(coverage.get("carried_reference_bars"), lower=0, upper=10**8),
        "candidate_columns": _number(
            _object(report.get("discovery")).get("candidate_columns"), lower=0, upper=10**8,
        ),
        "neutral_band_bps": _number(
            _object(report.get("method")).get("transition_neutral_band_bps"), lower=1, upper=1_000
        ),
        "horizons": horizons,
    }
