"""Layer 2: local GPU AI analyst with a strict anti-hallucination verifier.

The GPU worker lives on ``local-gpu`` and only ever receives the compact
``ai_prompt_payload`` over SSH stdin - never a database, a path, or a secret.
This module is the server-side half of the hook:

* :func:`normalize_digits` - Persian/Arabic digits and separators to ASCII
* :func:`extract_allowed_reference_numbers` - ground-truth prices from Layer 1
* :func:`verify_ai_scenario_narrative` - schema + Persian + numeric grounding
* :func:`request_gpu_ai_analysis` - SSH call, parse, verify, classify
* :func:`apply_layer2_to_scenarios` - text-only enrichment of Layer 1
* :func:`run_central_layer2` - one-shot wrapper (+ optional JSON dump)

Everything is fail-open: a dead GPU, an SSH timeout, or a rejected narrative
simply keeps the deterministic CPU Layer-1 Persian text. Numeric fields
(``probability``, ``target_price_toman``, ``p10``, ``p90``, ``conflict_state``,
``conflict_score``) are never modified by this module.

Phase 3A adds a 24/7 cloud-first path: OpenRouter is the primary analyst, Gemini 4
Hydrogen escalates on divergence/volatility-shock ticks, and the local GPU stays
available as the hybrid fallback.

Phase 3B+ makes ``deepseek/deepseek-v4.1-flash-1214`` (``reasoning_effort="none"``)
the primary Tier-1 OpenRouter analyst with automatic fail-open backup to
``openai/gpt-6-luna`` (``reasoning_effort="low"``), keeps
``anthropic/claude-haiku-5.5`` as an alternate verified analyst, and gates
premium Gemini escalation behind the free-credit daily budget governor.
"""

from __future__ import annotations

import copy
import json
import math
from pathlib import Path
import re
import sqlite3
import subprocess
import time
from datetime import datetime, timezone
from typing import Any, Mapping, Sequence

from core.market_intelligence.llm_router import (
    DEFAULT_GEMINI_DAILY_BUDGET_USD,
    DEFAULT_NEWS_ENV_PATH,
    GEMINI_HYDROGEN_MODEL_ID,
    OPENROUTER_CLAUDE_HAIKU_MODEL_ID,
    OPENROUTER_DEEPSEEK_MODEL_ID,
    OPENROUTER_GPT_LUNA_MODEL_ID,
    call_gemini_json,
    call_openrouter_json,
    get_gemini_daily_spend_usd,
)
from core.market_intelligence.pod_orchestrator.contracts import (
    POD_HORIZONS,
    SCENARIO_IDS,
    is_tehran_abshodeh_open,
)

VERIFIED_AI_MODES: tuple[str, ...] = (
    "GPU_AI_VERIFIED",
    "CLOUD_DEEPSEEK_VERIFIED",
    "CLOUD_GPT_LUNA_VERIFIED",
    "CLOUD_CLAUDE_HAIKU_VERIFIED",
    "CLOUD_GEMINI_VERIFIED",
    "CLOUD_AI_VERIFIED",
)
AI_MODES: tuple[str, ...] = VERIFIED_AI_MODES + (
    "CPU_FALLBACK_REJECTED",
    "CPU_ONLY_OFFLINE",
)
DISABLED_AI_MODE = "CPU_ONLY_DISABLED"

# Tier-1 OpenRouter analyst (`deepseek-v4.1-flash-1214` with reasoning disabled)
# + automatic fail-open backup (`openai/gpt-6-luna`) + second-opinion reference.
LAYER2_TIER1_OPENROUTER_MODEL_ID = OPENROUTER_DEEPSEEK_MODEL_ID
LAYER2_TIER1_REASONING_EFFORT = "none"
LAYER2_FALLBACK_OPENROUTER_MODEL_ID = OPENROUTER_GPT_LUNA_MODEL_ID
LAYER2_FALLBACK_REASONING_EFFORT = "low"
LAYER2_SECOND_OPINION_MODEL_ID = OPENROUTER_CLAUDE_HAIKU_MODEL_ID


def _default_openrouter_reasoning_effort(model_id: str) -> str:
    """Return the validated OpenRouter reasoning effort for ``model_id``."""

    if "deepseek" in str(model_id or "").strip().lower():
        return LAYER2_TIER1_REASONING_EFFORT
    return LAYER2_FALLBACK_REASONING_EFFORT

DEFAULT_GPU_MODEL_ID = "Qwen/Qwen3-4B-Instruct-2507"
DEFAULT_GPU_SSH_HOST = "local-gpu"
DEFAULT_REMOTE_PYTHON = "~/gpu-lab/gpu-venv/bin/python"
DEFAULT_REMOTE_SCRIPT = "~/gpu-lab/repo/scripts/run_central_ai_gpu_analyst.py"
DEFAULT_GPU_TIMEOUT_SEC = 120
DEFAULT_CLOUD_TIMEOUT_SEC = 45
LAYER2_OUTPUT_NAME = "central_layer2_latest.json"
CLOUD_NEWS_PODS: tuple[str, ...] = (
    "global_macro_news_pod",
    "iran_news_pod",
    "xau_cloud_news_pod",
)

ABSHODEH_RANGE: tuple[float, float] = (50_000_000.0, 300_000_000.0)
HERAT_RANGE: tuple[float, float] = (100_000.0, 1_000_000.0)
XAU_RANGE: tuple[float, float] = (1_500.0, 8_000.0)
MILLION_RANGE: tuple[float, float] = (60.0, 250.0)

PRICE_TOLERANCE = 0.018
HERAT_TOLERANCE = 0.020
XAU_TOLERANCE = 0.018
MAX_TOMAN_DELTA = 2_500_000.0
#: Percentage points: ``55.39%`` matches ``55%`` but a hallucinated ``99%`` is
#: rejected when the Layer-1 scenarios are ``55%/28%/17%``.
PCT_TOLERANCE = 1.5

MIN_FIELD_CHARS = 6
MAX_FIELD_CHARS = 900

HORIZON_TEXT_FIELDS: tuple[str, ...] = (
    "summary_fa",
    "trader_action_fa",
    "trap_warning_fa",
)
SCENARIO_TEXT_FIELDS: tuple[str, ...] = (
    "title_fa",
    "rationale_fa",
    "trigger_fa",
    "invalidation_fa",
)
PLACEHOLDER_TOKENS: tuple[str, ...] = (
    "...same...",
    "todo",
    "tbd",
    "lorem ipsum",
    "placeholder",
    "your_text_here",
    "<think",
    "think>",
)
DELTA_WORDS: tuple[str, ...] = (
    "رشد",
    "افت",
    "فاصله",
    "تغییر",
    "حرکت",
    "جهش",
    "ریزش",
    "اختلاف",
    "دلتا",
    "افزایش",
    "کاهش",
)
XAU_WORDS: tuple[str, ...] = ("$", "دلار", "اونس", "انس", "xau", "XAU")

PERSIAN_RE = re.compile(r"[\u0600-\u06FF]")
NUMBER_RE = re.compile(r"\d+(?:\.\d+)?")
_MILLION_PREFIX_RE = re.compile(r"^م(?=$|[\s،.,:؛)])")

_DIGIT_TRANSLATION: dict[int, str] = {}
for _offset in range(10):
    _DIGIT_TRANSLATION[0x06F0 + _offset] = str(_offset)  # Persian ۰-۹
    _DIGIT_TRANSLATION[0x0660 + _offset] = str(_offset)  # Arabic-Indic ٠-٩
_THOUSANDS_RE = re.compile(r"(?<=\d)[,\u066c\u060c](?=\d)")

SSH_OPTIONS: tuple[str, ...] = (
    "-o",
    "BatchMode=yes",
    "-o",
    "ConnectTimeout=6",
    "-o",
    "UpdateHostKeys=no",
)


def _safe_float(value: Any, default: float = 0.0) -> float:
    try:
        out = float(value)
    except (TypeError, ValueError):
        return default
    return out if math.isfinite(out) else default


def normalize_digits(text: str) -> str:
    """Convert Persian/Arabic-Indic digits to ASCII and drop thousands marks."""

    out = str("" if text is None else text).translate(_DIGIT_TRANSLATION)
    out = out.replace("\u066b", ".")
    return _THOUSANDS_RE.sub("", out)


def _pack_items(layer1_snapshot: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Horizon packs from a Layer-1 snapshot (``packs`` or ``horizons``)."""

    packs = [
        dict(item)
        for item in (layer1_snapshot.get("packs") or [])
        if isinstance(item, Mapping)
    ]
    if packs:
        return packs
    horizons = layer1_snapshot.get("horizons")
    if isinstance(horizons, Mapping):
        return [dict(item) for item in horizons.values() if isinstance(item, Mapping)]
    return []


def _dedupe(values: Sequence[float]) -> list[float]:
    seen: set[float] = set()
    out: list[float] = []
    for value in values:
        rounded = round(float(value), 4)
        if rounded <= 0.0 or rounded in seen:
            continue
        seen.add(rounded)
        out.append(rounded)
    return out


def extract_allowed_reference_numbers(
    layer1_snapshot: Mapping[str, Any],
) -> dict[str, list[float]]:
    """All ground-truth prices (and Toman deltas) a narrative may quote."""

    market = dict(layer1_snapshot.get("market_snapshot") or {})
    packs = _pack_items(layer1_snapshot)

    abshodeh: list[float] = []
    herat: list[float] = []
    xau: list[float] = []
    deltas: list[float] = []
    percentages: list[float] = []

    def _add(bucket: list[float], value: Any, low: float, high: float) -> None:
        price = _safe_float(value)
        if low <= price <= high:
            bucket.append(price)

    def _add_delta(value: Any, cap: float = MAX_TOMAN_DELTA) -> None:
        delta = abs(_safe_float(value))
        if 0.0 < delta <= cap:
            deltas.append(delta)

    for key in (
        "origin_abshodeh_toman",
        "origin_parity_toman",
        "anchor_price_toman",
        "support_price_toman",
        "resistance_price_toman",
    ):
        _add(abshodeh, market.get(key), *ABSHODEH_RANGE)
    m_abs = _safe_float(market.get("origin_abshodeh_toman"))
    m_par = _safe_float(market.get("origin_parity_toman"))
    if m_abs > 0.0 and m_par > 0.0:
        _add_delta(abs(m_abs - m_par), cap=5_000_000.0)
    _add(herat, market.get("origin_herat_toman"), *HERAT_RANGE)
    for key in ("origin_xauusd", "xauusd_support", "xauusd_resistance"):
        _add(xau, market.get(key), *XAU_RANGE)

    for pack in packs:
        for key in (
            "origin_abshodeh_toman",
            "origin_parity_toman",
            "anchor_price_toman",
            "bubble_only_price_toman",
            "dollar_implied_price_toman",
        ):
            _add(abshodeh, pack.get(key), *ABSHODEH_RANGE)
        p_abs = _safe_float(pack.get("origin_abshodeh_toman"))
        p_par = _safe_float(pack.get("origin_parity_toman"))
        if p_abs > 0.0 and p_par > 0.0:
            _add_delta(abs(p_abs - p_par), cap=5_000_000.0)
        _add(herat, pack.get("origin_herat_toman"), *HERAT_RANGE)
        _add(xau, pack.get("origin_xauusd"), *XAU_RANGE)
        _add_delta(pack.get("divergence_gap_toman"))
        scenario_probs: list[float] = []
        for scenario in pack.get("scenarios") or []:
            if not isinstance(scenario, Mapping):
                continue
            for key in ("target_price_toman", "p10_price_toman", "p90_price_toman"):
                _add(abshodeh, scenario.get(key), *ABSHODEH_RANGE)
            _add_delta(scenario.get("expected_move_toman"))
            probability = _safe_float(scenario.get("probability"), float("nan"))
            if math.isfinite(probability) and 0.0 <= probability <= 1.0:
                scenario_probs.append(probability)
        percentages.extend(round(prob * 100.0, 2) for prob in scenario_probs)
        if len(scenario_probs) >= 2:
            percentages.append(
                round((scenario_probs[0] + scenario_probs[1]) * 100.0, 2)
            )

    million = [value / 1_000_000.0 for value in abshodeh]
    return {
        "abshodeh_prices": _dedupe(abshodeh),
        "million_prices": _dedupe(million),
        "herat_prices": _dedupe(herat),
        "xau_prices": _dedupe(xau),
        "deltas": _dedupe(deltas),
        "percentages": _dedupe(percentages),
    }


def extract_horizon_reference_numbers(
    layer1_snapshot: Mapping[str, Any],
    horizon: str,
) -> dict[str, list[float]]:
    """Ground-truth numbers a *single* horizon narrative may quote.

    Shared observed market numbers are valid for every horizon, but each
    horizon's own pack (anchor, m/a/r targets, conformal bands, probabilities) is
    kept strictly separate so a 240m narrative can never borrow the 60m anchor.
    """

    market = dict(layer1_snapshot.get("market_snapshot") or {})
    target_horizon = str(horizon)

    abshodeh: list[float] = []
    herat: list[float] = []
    xau: list[float] = []
    deltas: list[float] = []
    percentages: list[float] = []

    def _add(bucket: list[float], value: Any, low: float, high: float) -> None:
        price = _safe_float(value)
        if low <= price <= high:
            bucket.append(price)

    def _add_delta(value: Any, cap: float = MAX_TOMAN_DELTA) -> None:
        delta = abs(_safe_float(value))
        if 0.0 < delta <= cap:
            deltas.append(delta)

    # Shared observed market state only (never the market-level anchor, which is
    # just the 60m anchor and must not leak into other horizons).
    for key in (
        "origin_abshodeh_toman",
        "origin_parity_toman",
        "support_price_toman",
        "resistance_price_toman",
    ):
        _add(abshodeh, market.get(key), *ABSHODEH_RANGE)
    m_abs = _safe_float(market.get("origin_abshodeh_toman"))
    m_par = _safe_float(market.get("origin_parity_toman"))
    if m_abs > 0.0 and m_par > 0.0:
        _add_delta(abs(m_abs - m_par), cap=5_000_000.0)
    _add(herat, market.get("origin_herat_toman"), *HERAT_RANGE)
    for key in ("origin_xauusd", "xauusd_support", "xauusd_resistance"):
        _add(xau, market.get(key), *XAU_RANGE)

    foreign_prices: list[float] = []
    for pack in _pack_items(layer1_snapshot):
        pack_horizon = str(pack.get("horizon"))
        if pack_horizon != target_horizon:
            # Another horizon's own anchor/targets are never quotable here.
            if pack_horizon in POD_HORIZONS:
                _add(foreign_prices, pack.get("anchor_price_toman"), *ABSHODEH_RANGE)
                for scenario in pack.get("scenarios") or []:
                    if not isinstance(scenario, Mapping):
                        continue
                    for key in (
                        "target_price_toman",
                        "p10_price_toman",
                        "p90_price_toman",
                    ):
                        _add(foreign_prices, scenario.get(key), *ABSHODEH_RANGE)
            continue
        for key in (
            "origin_abshodeh_toman",
            "origin_parity_toman",
            "anchor_price_toman",
            "bubble_only_price_toman",
            "dollar_implied_price_toman",
        ):
            _add(abshodeh, pack.get(key), *ABSHODEH_RANGE)
        p_abs = _safe_float(pack.get("origin_abshodeh_toman"))
        p_par = _safe_float(pack.get("origin_parity_toman"))
        if p_abs > 0.0 and p_par > 0.0:
            _add_delta(abs(p_abs - p_par), cap=5_000_000.0)
        _add(herat, pack.get("origin_herat_toman"), *HERAT_RANGE)
        _add(xau, pack.get("origin_xauusd"), *XAU_RANGE)
        _add_delta(pack.get("divergence_gap_toman"))
        scenario_probs: list[float] = []
        for scenario in pack.get("scenarios") or []:
            if not isinstance(scenario, Mapping):
                continue
            for key in ("target_price_toman", "p10_price_toman", "p90_price_toman"):
                _add(abshodeh, scenario.get(key), *ABSHODEH_RANGE)
            _add_delta(scenario.get("expected_move_toman"))
            probability = _safe_float(scenario.get("probability"), float("nan"))
            if math.isfinite(probability) and 0.0 <= probability <= 1.0:
                scenario_probs.append(probability)
        percentages.extend(round(prob * 100.0, 2) for prob in scenario_probs)
        if len(scenario_probs) >= 2:
            percentages.append(
                round((scenario_probs[0] + scenario_probs[1]) * 100.0, 2)
            )

    million = [value / 1_000_000.0 for value in abshodeh]
    return {
        "abshodeh_prices": _dedupe(abshodeh),
        "million_prices": _dedupe(million),
        "herat_prices": _dedupe(herat),
        "xau_prices": _dedupe(xau),
        "deltas": _dedupe(deltas),
        "percentages": _dedupe(percentages),
        "foreign_prices": _dedupe(foreign_prices),
    }


def _clean_text(value: Any) -> str:
    text = str("" if value is None else value)
    text = text.replace("```json", " ").replace("```", " ")
    text = re.sub(r"\s+", " ", text)
    return text.strip()


def _check_field(path: str, value: Any, errors: list[str]) -> str:
    """Schema-level guard for one Persian narrative field."""

    text = _clean_text(value)
    if not text:
        errors.append(f"{path}: empty")
        return ""
    lowered = text.casefold()
    for token in PLACEHOLDER_TOKENS:
        if token in lowered:
            errors.append(f"{path}: placeholder token {token!r}")
            break
    if not PERSIAN_RE.search(text):
        errors.append(f"{path}: no Persian script")
    if len(text) < MIN_FIELD_CHARS:
        errors.append(f"{path}: too short ({len(text)} < {MIN_FIELD_CHARS})")
    elif len(text) > MAX_FIELD_CHARS:
        errors.append(f"{path}: too long ({len(text)} > {MAX_FIELD_CHARS})")
    return text


def _matches(value: float, references: Sequence[float], tolerance: float) -> bool:
    for reference in references:
        ref = float(reference)
        if ref <= 0.0:
            continue
        if abs(value - ref) <= abs(ref) * tolerance:
            return True
    return False


def _is_delta_context(before: str, after: str) -> bool:
    stripped = before.rstrip()
    if stripped.endswith("+"):
        return True
    if stripped.endswith(("-", "−")):
        prefix = stripped[:-1]
        if not prefix or prefix[-1].isspace() or prefix[-1] in "([{:=،,؛":
            return True
    window = before + " " + after
    return any(word in window for word in DELTA_WORDS)


def _has_xau_context(before: str, after: str) -> bool:
    window = before + " " + after
    return any(word in window for word in XAU_WORDS)


def _has_million_context(after: str) -> bool:
    stripped = after.lstrip()
    if stripped.startswith("میلیون") or stripped.startswith("تومان"):
        return True
    return bool(_MILLION_PREFIX_RE.match(stripped))


def _is_percentage_context(before: str, after: str) -> bool:
    stripped_after = after.lstrip()
    if stripped_after.startswith(("%", "٪", "درصد")):
        return True
    return before.rstrip().endswith(("%", "٪"))


def _check_numbers(
    path: str,
    raw_text: str,
    references: Mapping[str, Sequence[float]],
    errors: list[str],
) -> None:
    """Every quoted price and probability must be grounded in the snapshot."""

    text = normalize_digits(raw_text)
    for match in NUMBER_RE.finditer(text):
        value = _safe_float(match.group(0))
        if value <= 0.0:
            continue
        start, end = match.span()
        before = text[max(0, start - 24) : start]
        after = text[end : end + 24]
        delta_context = _is_delta_context(before, after)

        if (
            0.0 < value <= 100.0
            and _is_percentage_context(before, after)
            and (value > 5.0 or "احتمال" in before[-20:])
        ):
            # Probabilities are horizon-specific: a ``99%`` claim is rejected
            # when the issued scenarios are only ``55%/28%/17%``.  Tiny move
            # percentages (``0.5%``) stay allowed unless explicitly labelled as
            # a probability after ``احتمال``.
            percentage_refs = references.get("percentages") or []
            if percentage_refs and not any(
                abs(value - float(ref)) <= PCT_TOLERANCE
                for ref in percentage_refs
            ):
                errors.append(
                    f"{path}: probability {value:.1f}% not grounded in Layer 1"
                )
            continue

        if ABSHODEH_RANGE[0] <= value <= ABSHODEH_RANGE[1]:
            # Only a plausible move (<= 2.5M Toman) may borrow delta phrasing;
            # a full-size Abshodeh figure must still match a real price.
            if delta_context and value <= MAX_TOMAN_DELTA:
                grounded = True
            else:
                grounded = _matches(
                    value, references["abshodeh_prices"], PRICE_TOLERANCE
                )
            # A price that was copied verbatim from another horizon's pack
            # (anchor/target/band) is rejected unless this horizon also owns it.
            foreign_prices = references.get("foreign_prices") or []
            if grounded and foreign_prices:
                exact_foreign = any(
                    abs(value - float(ref)) <= 0.5 for ref in foreign_prices
                )
                exact_own = any(
                    abs(value - float(ref)) <= 0.5
                    for ref in references["abshodeh_prices"]
                )
                if exact_foreign and not exact_own:
                    grounded = False
                    errors.append(
                        f"{path}: Abshodeh price {value:,.0f} belongs to another horizon"
                    )
                    continue
            if not grounded:
                errors.append(
                    f"{path}: Abshodeh price {value:,.0f} not grounded in Layer 1"
                )
            continue

        if HERAT_RANGE[0] <= value <= HERAT_RANGE[1]:
            if delta_context:
                grounded = value <= MAX_TOMAN_DELTA or _matches(
                    value, references["deltas"], HERAT_TOLERANCE
                )
            else:
                grounded = _matches(
                    value, references["herat_prices"], HERAT_TOLERANCE
                ) or _matches(value, references["deltas"], HERAT_TOLERANCE)
            if not grounded:
                errors.append(
                    f"{path}: Herat price {value:,.0f} not grounded in Layer 1"
                )
            continue

        if XAU_RANGE[0] <= value <= XAU_RANGE[1]:
            if _has_xau_context(before, after) and not _matches(
                value, references["xau_prices"], XAU_TOLERANCE
            ):
                errors.append(
                    f"{path}: XAUUSD price {value:,.2f} not grounded in Layer 1"
                )
            continue

        if MILLION_RANGE[0] <= value <= MILLION_RANGE[1]:
            if _has_million_context(after) and not _matches(
                value, references["million_prices"], PRICE_TOLERANCE
            ):
                errors.append(
                    f"{path}: million-Toman price {value:,.2f} not grounded"
                )


def verify_ai_scenario_narrative(
    ai_output: Mapping[str, Any] | Any,
    layer1_snapshot: Mapping[str, Any],
) -> tuple[bool, list[str], dict[str, Any]]:
    """Strict schema + Persian + numeric-grounding gate for GPU output."""

    errors: list[str] = []
    sanitized: dict[str, Any] = {}
    if not isinstance(ai_output, Mapping):
        return False, ["output: not a JSON object"], sanitized

    references = extract_allowed_reference_numbers(layer1_snapshot)

    for key in ("headline_fa", "conflict_diagnosis_fa"):
        text = _check_field(key, ai_output.get(key), errors)
        if text:
            sanitized[key] = text
            _check_numbers(key, text, references, errors)

    horizons_in = ai_output.get("horizons")
    if not isinstance(horizons_in, Mapping):
        errors.append("horizons: missing or not an object")
        horizons_in = {}

    horizons_out: dict[str, Any] = {}
    for horizon in POD_HORIZONS:
        block = horizons_in.get(horizon)
        if not isinstance(block, Mapping):
            errors.append(f"horizons.{horizon}: missing")
            continue
        # Each horizon narrative is grounded only in its own pack (plus shared
        # observed market state); a 240m text may never quote the 60m anchor.
        h_refs = extract_horizon_reference_numbers(layer1_snapshot, horizon)
        out_block: dict[str, Any] = {}
        for field in HORIZON_TEXT_FIELDS:
            path = f"horizons.{horizon}.{field}"
            text = _check_field(path, block.get(field), errors)
            if text:
                out_block[field] = text
                _check_numbers(path, text, h_refs, errors)

        scenarios_in = block.get("scenarios")
        scenarios_out: dict[str, Any] = {}
        if scenarios_in is not None:
            if not isinstance(scenarios_in, Mapping):
                errors.append(f"horizons.{horizon}.scenarios: not an object")
                scenarios_in = {}
            for scenario_id in SCENARIO_IDS:
                item = scenarios_in.get(scenario_id)
                if not isinstance(item, Mapping):
                    errors.append(
                        f"horizons.{horizon}.scenarios.{scenario_id}: missing"
                    )
                    continue
                out_item: dict[str, Any] = {}
                for field in SCENARIO_TEXT_FIELDS:
                    path = f"horizons.{horizon}.scenarios.{scenario_id}.{field}"
                    text = _check_field(path, item.get(field), errors)
                    if text:
                        out_item[field] = text
                        _check_numbers(path, text, h_refs, errors)
                scenarios_out[scenario_id] = out_item
        out_block["scenarios"] = scenarios_out
        horizons_out[horizon] = out_block

    if len(horizons_out) == len(POD_HORIZONS):
        summaries = [
            _clean_text(horizons_out[h].get("summary_fa")) for h in POD_HORIZONS
        ]
        actions = [
            _clean_text(horizons_out[h].get("trader_action_fa")) for h in POD_HORIZONS
        ]
        traps = [
            _clean_text(horizons_out[h].get("trap_warning_fa")) for h in POD_HORIZONS
        ]
        if (all(summaries) and len(set(summaries)) == 1) or (
            all(actions)
            and all(traps)
            and len(set(actions)) == 1
            and len(set(traps)) == 1
        ):
            errors.append(
                "horizons: degenerate identical repetition across all horizons"
            )

    sanitized["horizons"] = horizons_out
    meta = ai_output.get("_meta")
    if isinstance(meta, Mapping):
        sanitized["_meta"] = dict(meta)
    return (len(errors) == 0), errors, sanitized


def build_cpu_narrative_fields(
    layer1_snapshot: Mapping[str, Any],
) -> dict[str, str]:
    """Deterministic Persian headline/diagnosis straight from Layer 1."""

    packs = _pack_items(layer1_snapshot)
    market = dict(layer1_snapshot.get("market_snapshot") or {})
    anchor = _safe_float(market.get("anchor_price_toman"))
    herat = _safe_float(market.get("origin_herat_toman"))
    xau = _safe_float(market.get("origin_xauusd"))
    states = [str(pack.get("conflict_state") or "NEUTRAL_RANGE") for pack in packs]
    divergences = sum(1 for state in states if state.startswith("DIVERGENCE"))
    bulls = states.count("ALIGNED_BULL")
    bears = states.count("ALIGNED_BEAR")

    if states and divergences == len(states):
        mood = "واگرایی کامل حباب داخلی و دلار هرات در همه افق‌ها"
        bias = "تا حل نشدن تعارض، نوسان حول لنگر قیمت محتمل‌تر از روند یک‌طرفه است."
    elif divergences:
        mood = "واگرایی محدود حباب و دلار/اونس؛ بخشی از افق‌ها هنوز هم‌سو هستند"
        bias = "معامله‌گر باید تا روشن شدن جهت غالب صبر کند و حد ضرر نزدیک بگذارد."
    elif bulls and bulls >= bears:
        mood = "هم‌سویی صعودی حباب داخلی و دلار/اونس"
        bias = "سناریوی اصلی ادامه صعود در جهت فشار غالب است."
    elif bears:
        mood = "هم‌سویی نزولی حباب داخلی و دلار/اونس"
        bias = "سناریوی اصلی ادامه نزول در جهت فشار غالب است."
    else:
        mood = "رنج خنثی بدون فشار ساختاری غالب"
        bias = "معامله در محدوده حمایت و مقاومت نزدیک منطقی‌تر است."

    gaps = [abs(_safe_float(pack.get("divergence_gap_toman"))) for pack in packs]
    gap_max = max(gaps) if gaps else 0.0
    anchor_txt = f"لنگر {anchor:,.0f} تومان" if anchor > 0.0 else "لنگر نامشخص"
    herat_txt = f"هرات {herat:,.0f} تومان" if herat > 0.0 else "هرات نامشخص"
    xau_txt = f"اونس {xau:,.0f} دلار" if xau > 0.0 else "اونس نامشخص"
    headline = (
        f"تصویر لحظه‌ای طلا: {mood}؛ {anchor_txt}، {herat_txt} و {xau_txt}."
    )
    diagnosis = (
        f"{mood}؛ بیشترین فاصله مسیر حباب و دلار حدود {gap_max:,.0f} تومان است. "
        f"{bias}"
    )
    return {"headline_fa": headline, "conflict_diagnosis_fa": diagnosis}


def _enrich_pack_dict(pack: dict[str, Any], block: Any) -> None:
    """Text-only enrichment of one pack dict (numbers stay untouched)."""

    if not isinstance(block, Mapping):
        return
    summary = _clean_text(block.get("summary_fa"))
    action = _clean_text(block.get("trader_action_fa"))
    trap = _clean_text(block.get("trap_warning_fa"))
    if summary or action:
        pack.setdefault("cpu_fallback_note_fa", str(pack.get("trader_note_fa") or ""))
        pack["summary_fa"] = summary
        pack["trader_action_fa"] = action
        pack["trap_warning_fa"] = trap
        pack["trader_note_fa"] = " ".join(
            part for part in (summary, action) if part
        ).strip()

    scenarios_narr = block.get("scenarios")
    if not isinstance(scenarios_narr, Mapping):
        return
    for scenario in pack.get("scenarios") or []:
        if not isinstance(scenario, dict):
            continue
        item = scenarios_narr.get(str(scenario.get("scenario_id")))
        if not isinstance(item, Mapping):
            continue
        scenario.setdefault(
            "cpu_fallback_fa",
            {field: str(scenario.get(field) or "") for field in SCENARIO_TEXT_FIELDS},
        )
        for field in SCENARIO_TEXT_FIELDS:
            text = _clean_text(item.get(field))
            if text:
                scenario[field] = text


def apply_layer2_to_scenarios(
    layer1_snapshot: Mapping[str, Any],
    layer2_result: Mapping[str, Any] | None,
) -> dict[str, Any]:
    """Merge verified Persian text into the Layer-1 payload, text-only."""

    payload = copy.deepcopy(dict(layer1_snapshot or {}))
    result = dict(layer2_result or {})
    verified = bool(result.get("ai_verified"))
    mode = str(result.get("ai_mode") or "").strip()
    if not mode:
        mode = "GPU_AI_VERIFIED" if verified else "CPU_ONLY_OFFLINE"
    elif verified and mode not in VERIFIED_AI_MODES:
        # A verified cloud mode (CLOUD_*_VERIFIED) is never downgraded to GPU.
        mode = "GPU_AI_VERIFIED"
    payload["ai_mode"] = mode
    payload["ai_verified"] = int(verified)
    payload["ai_model"] = str(result.get("ai_model") or "")
    payload["gpu_latency_ms"] = round(_safe_float(result.get("gpu_latency_ms")), 2)
    payload["peak_vram_mib"] = round(_safe_float(result.get("peak_vram_mib")), 2)
    payload["rejection_reasons"] = [
        str(reason) for reason in (result.get("rejection_reasons") or [])
    ]

    narrative = result.get("narrative") if verified else None
    if verified and not isinstance(narrative, Mapping):
        verified = False
        narrative = None
        payload["ai_verified"] = 0
        payload["ai_mode"] = "CPU_FALLBACK_REJECTED"
        payload["rejection_reasons"].append("narrative: missing after verification")

    cpu_fields = build_cpu_narrative_fields(payload)
    if not isinstance(narrative, Mapping):
        payload["headline_fa"] = cpu_fields["headline_fa"]
        payload["conflict_diagnosis_fa"] = cpu_fields["conflict_diagnosis_fa"]
        return payload

    payload["headline_fa"] = (
        _clean_text(narrative.get("headline_fa")) or cpu_fields["headline_fa"]
    )
    payload["conflict_diagnosis_fa"] = (
        _clean_text(narrative.get("conflict_diagnosis_fa"))
        or cpu_fields["conflict_diagnosis_fa"]
    )

    horizons_narr = narrative.get("horizons")
    if not isinstance(horizons_narr, Mapping):
        horizons_narr = {}

    for pack in payload.get("packs") or []:
        if isinstance(pack, dict):
            _enrich_pack_dict(pack, horizons_narr.get(str(pack.get("horizon"))))
    horizons = payload.get("horizons")
    if isinstance(horizons, Mapping):
        for horizon, block in horizons.items():
            if isinstance(block, dict):
                _enrich_pack_dict(block, horizons_narr.get(str(horizon)))
    return payload


def build_disabled_layer2_result(reason: str = "gpu ai disabled") -> dict[str, Any]:
    """Canonical Layer-2 result when ``--enable-gpu-ai`` is not passed."""

    return {
        "ai_mode": DISABLED_AI_MODE,
        "ai_verified": False,
        "ai_model": "",
        "gpu_latency_ms": 0.0,
        "peak_vram_mib": 0.0,
        "rejection_reasons": [str(reason)],
        "narrative": None,
    }

_UNSAFE_HOST_CHARS = set(" \t\r\n;|&$`'\"()<>\\")


def _ssh_command(
    ssh_host: str,
    remote_python: str,
    remote_script: str,
    model_id: str,
) -> list[str] | None:
    """SSH argv, or ``None`` when the host alias is unsafe/empty."""

    host = str(ssh_host or "").strip()
    if not host or any(char in _UNSAFE_HOST_CHARS for char in host):
        return None
    return [
        "ssh",
        *SSH_OPTIONS,
        host,
        str(remote_python),
        str(remote_script),
        "--stdin",
        "--model-id",
        str(model_id),
    ]


def _extract_balanced_object(text: str, start: int) -> str:
    depth = 0
    in_string = False
    escaped = False
    for index in range(start, len(text)):
        char = text[index]
        if in_string:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
            continue
        if char == '"':
            in_string = True
        elif char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                return text[start : index + 1]
    return ""


def _parse_json_document(text: Any) -> dict[str, Any] | None:
    """Parse the GPU JSON object, tolerating leading/trailing log noise."""

    if not isinstance(text, str):
        return None
    payload = text.strip()
    if not payload:
        return None
    try:
        parsed = json.loads(payload)
    except (TypeError, ValueError):
        parsed = None
    if isinstance(parsed, dict):
        return parsed
    start = payload.find("{")
    while start != -1:
        candidate = _extract_balanced_object(payload, start)
        if candidate:
            try:
                parsed = json.loads(candidate)
            except (TypeError, ValueError):
                parsed = None
            if isinstance(parsed, dict):
                return parsed
        start = payload.find("{", start + 1)
    return None


def request_gpu_ai_analysis(
    ai_prompt_payload: Mapping[str, Any],
    layer1_snapshot: Mapping[str, Any],
    *,
    ssh_host: str = DEFAULT_GPU_SSH_HOST,
    remote_python: str = DEFAULT_REMOTE_PYTHON,
    remote_script: str = DEFAULT_REMOTE_SCRIPT,
    model_id: str = DEFAULT_GPU_MODEL_ID,
    timeout_sec: int = DEFAULT_GPU_TIMEOUT_SEC,
) -> dict[str, Any]:
    """Call the local GPU worker over SSH stdin and verify its narrative."""

    result: dict[str, Any] = {
        "ai_mode": "CPU_ONLY_OFFLINE",
        "ai_verified": False,
        "ai_model": str(model_id or ""),
        "gpu_latency_ms": 0.0,
        "peak_vram_mib": 0.0,
        "rejection_reasons": [],
        "narrative": None,
    }

    command = _ssh_command(ssh_host, remote_python, remote_script, model_id)
    if command is None:
        result["rejection_reasons"] = [f"invalid ssh host: {ssh_host!r}"]
        return result

    stdin_text = json.dumps(dict(ai_prompt_payload or {}), ensure_ascii=False)
    timeout = max(_safe_float(timeout_sec, float(DEFAULT_GPU_TIMEOUT_SEC)), 1.0)
    started = time.perf_counter()
    try:
        completed = subprocess.run(
            command,
            input=stdin_text,
            text=True,
            capture_output=True,
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired:
        result["gpu_latency_ms"] = round((time.perf_counter() - started) * 1000.0, 2)
        result["rejection_reasons"] = [f"gpu ssh timeout after {timeout_sec}s"]
        return result
    except (OSError, ValueError) as exc:
        result["gpu_latency_ms"] = round((time.perf_counter() - started) * 1000.0, 2)
        result["rejection_reasons"] = [f"gpu ssh failed: {type(exc).__name__}: {exc}"]
        return result

    result["gpu_latency_ms"] = round((time.perf_counter() - started) * 1000.0, 2)
    stdout = completed.stdout or ""
    stderr = completed.stderr or ""
    if int(completed.returncode or 0) != 0:
        tail = [line for line in stderr.strip().splitlines() if line.strip()]
        detail = tail[-1][:200] if tail else "no stderr"
        result["rejection_reasons"] = [
            f"gpu worker exit {completed.returncode}: {detail}"
        ]
        return result

    ai_output = _parse_json_document(stdout)
    if ai_output is None:
        result["rejection_reasons"] = ["gpu output is not valid JSON"]
        return result

    meta = ai_output.get("_meta")
    if isinstance(meta, Mapping):
        if meta.get("model_id"):
            result["ai_model"] = str(meta.get("model_id"))
        result["peak_vram_mib"] = round(_safe_float(meta.get("peak_vram_mib")), 2)

    verified, errors, sanitized = verify_ai_scenario_narrative(
        ai_output, layer1_snapshot
    )
    if verified:
        result["ai_mode"] = "GPU_AI_VERIFIED"
        result["ai_verified"] = True
        result["narrative"] = sanitized
        result["rejection_reasons"] = []
    else:
        result["ai_mode"] = "CPU_FALLBACK_REJECTED"
        result["ai_verified"] = False
        result["narrative"] = None
        result["rejection_reasons"] = list(errors[:25])
    return result


LAYER2_SYSTEM_PROMPT = """تو «تحلیل‌گر ارشد بازار طلای آبشده ایران، دلار هرات و اونس جهانی» هستی.
وظیفهٔ تو تبدیل خلاصهٔ عددی یک تیک به تحلیل فارسی روان، دقیق و کاربردی برای معامله‌گر طلاست.

قوانین سخت و غیرقابل‌عبور:
1) هیچ قیمت، درصد یا عدد جدیدی نساز. هر عددی که می‌نویسی باید عیناً در دادهٔ کاربر باشد.
2) هیچ فیلدی را خالی نگذار و هیچ جمله‌ای را بین افق‌های ۳۰ دقیقه، ۱ ساعت و ۴ ساعت کپی نکن.
3) فارسی طبیعی، ساده و حرفه‌ای بنویس (هر فیلد حداقل ۶ کاراکتر و حدود ۸ تا ۱۴ کلمه).
4) تحلیل هر افق باید دقیقاً متناسب با وضعیت تعارض، سناریوها و رأی پادهای همان افق باشد.
5) هر قیمت، لنگر، هدف یا درصد را فقط از دادهٔ همان افق نقل کن؛ عدد یا لنگر افق دیگر (مثلاً لنگر ۶۰ دقیقه در متن ۴ ساعت) ممنوع است و هر درصد احتمال باید عیناً همان احتمال سناریوهای همان افق باشد.
6) خروجی فقط یک آبجکت JSON معتبر است که با {"headline_fa": شروع می‌شود؛ بدون متن اضافی و بدون بلوک کد.

ساختار دقیق خروجی (فقط همین ۱۱ فیلد متنی):
{
  "headline_fa": "تیتر کوتاه و طبیعی وضعیت کلی بازار و هم‌سویی یا تعارض پادها",
  "conflict_diagnosis_fa": "توضیح روشن تعارض یا هم‌سویی حباب داخلی و دلار هرات",
  "horizons": {
    "30m": {
      "summary_fa": "خلاصه وضعیت و مسیر محتمل ۳۰ دقیقه",
      "trader_action_fa": "پیشنهاد عملی کوتاه‌مدت ۳۰ دقیقه",
      "trap_warning_fa": "هشدار تله یا ریسک ۳۰ دقیقه"
    },
    "60m": {
      "summary_fa": "خلاصه وضعیت و مسیر محتمل ۱ ساعت",
      "trader_action_fa": "پیشنهاد عملی افق ۱ ساعت",
      "trap_warning_fa": "هشدار تله یا ریسک ۱ ساعت"
    },
    "240m": {
      "summary_fa": "خلاصه وضعیت و مسیر محتمل ۴ ساعت",
      "trader_action_fa": "پیشنهاد عملی افق ۴ ساعت",
      "trap_warning_fa": "هشدار تله یا ریسک ۴ ساعت"
    }
  }
}"""

LAYER2_CONFLICT_LABELS_FA: dict[str, str] = {
    "ALIGNED_BULL": "هم‌سویی صعودی حباب و دلار/اونس",
    "ALIGNED_BEAR": "هم‌سویی نزولی حباب و دلار/اونس",
    "DIVERGENCE_BUBBLE_UP_DOLLAR_DOWN": "واگرایی: حباب صعودی، دلار/اونس نزولی",
    "DIVERGENCE_BUBBLE_DOWN_DOLLAR_UP": "واگرایی: حباب نزولی، دلار/اونس صعودی",
    "NEUTRAL_RANGE": "رنج خنثی بدون فشار ساختاری",
}

LAYER2_POD_LABELS_FA: dict[str, str] = {
    "market_regime_pod": "پاد رژیم بازار",
    "offer_microstructure_pod": "پاد ریزساختار آفر",
    "regime_time_pod": "پاد رژیم و زمان تهران",
    "cross_asset_leadlag_pod": "پاد هم‌سویی بین‌بازاری",
    "bubble_pod": "پاد حباب",
    "herat_pod": "پاد هرات",
    "structure_global_pod": "پاد ساختار و جهانی",
    "price_anchor_pod": "پاد لنگر قیمت",
    "xau_cloud_news_pod": "پاد اخبار اونس (رزرو)",
    "global_macro_news_pod": "پاد اخبار جهانی",
    "iran_news_pod": "پاد اخبار ایران",
    "orderflow_rent_pod": "پاد آفر و رانت",
}

LAYER2_DIRECTION_LABELS_FA: dict[str, str] = {
    "UP": "صعودی",
    "DOWN": "نزولی",
    "FLAT": "خنثی",
    "RANGE": "رنج",
}


def _layer2_num(value: Any, decimals: int = 0) -> str:
    """Format an allowed Layer-1 number for the prompt (``نامشخص`` if absent)."""

    number = _safe_float(value, float("nan"))
    if not math.isfinite(number):
        return "نامشخص"
    if decimals <= 0:
        return f"{number:,.0f}"
    return f"{number:,.{decimals}f}"


def _layer2_scenario_item(raw: Any) -> str:
    """Render a compact Layer-1 ``[direction, target, probability]`` triple."""

    if not isinstance(raw, (list, tuple)) or len(raw) < 3:
        return "نامشخص"
    direction = LAYER2_DIRECTION_LABELS_FA.get(str(raw[0]).upper(), str(raw[0]))
    probability = _safe_float(raw[2], float("nan"))
    prob_txt = f"{round(probability * 100)}٪" if math.isfinite(probability) else "نامشخص"
    return f"{direction} تا {_layer2_num(raw[1])} تومان (احتمال {prob_txt})"


def _layer2_weight_lines(raw_weights: Any) -> list[str]:
    """Top-3 learned meta weights per horizon as compact Persian lines."""

    if not isinstance(raw_weights, Mapping):
        return []
    lines: list[str] = []
    for horizon in POD_HORIZONS:
        block = raw_weights.get(horizon)
        if not isinstance(block, Mapping):
            continue
        cleaned = {
            str(name): _safe_float(weight, 0.0)
            for name, weight in block.items()
            if isinstance(weight, (int, float)) and not isinstance(weight, bool)
        }
        if not cleaned:
            continue
        top = sorted(cleaned.items(), key=lambda item: -item[1])[:3]
        parts = [
            f"{LAYER2_POD_LABELS_FA.get(name, name)} {weight * 100.0:.1f}٪"
            for name, weight in top
        ]
        lines.append(f"  * وزن‌های روتر متا در {horizon}: " + "، ".join(parts))
    return lines



def build_layer2_prompts(
    ai_prompt_payload: Mapping[str, Any],
) -> tuple[str, str]:
    """Persian system + user prompts for the 11-field Layer-2 narrative.

    Every number the model may quote is printed here straight from
    ``ai_prompt_payload`` (Layer-1 ground truth); nothing is invented.
    """

    data = dict(ai_prompt_payload or {})
    market = data.get("market") if isinstance(data.get("market"), Mapping) else {}
    layer1 = data.get("layer1") if isinstance(data.get("layer1"), Mapping) else {}
    health = data.get("health") if isinstance(data.get("health"), Mapping) else {}
    pods = [
        dict(item) for item in (data.get("pods") or []) if isinstance(item, Mapping)
    ]

    lines = [f"خلاصهٔ دادهٔ تیک {data.get('tick', '')} (تنها اعداد مجاز برای استناد):"]
    market_parts: list[str] = []
    if "abshodeh" in market:
        market_parts.append(f"آبشده: {_layer2_num(market.get('abshodeh'))} تومان")
    if "parity" in market:
        market_parts.append(f"پریتی: {_layer2_num(market.get('parity'))} تومان")
    if "bubble_bps" in market:
        market_parts.append(f"حباب: {_layer2_num(market.get('bubble_bps'), 2)} bps")
    if "herat" in market:
        market_parts.append(f"هرات: {_layer2_num(market.get('herat'))} تومان")
    if "xauusd" in market:
        market_parts.append(f"اونس: {_layer2_num(market.get('xauusd'), 1)} دلار")
    if market_parts:
        lines.append("- بازار: " + " | ".join(market_parts))

    levels: list[str] = []
    if "anchor" in market:
        levels.append(f"لنگر: {_layer2_num(market.get('anchor'))}")
    if "sup" in market:
        levels.append(f"حمایت: {_layer2_num(market.get('sup'))}")
    if "res" in market:
        levels.append(f"مقاومت: {_layer2_num(market.get('res'))}")
    if market.get("session"):
        levels.append(f"سشن: {market.get('session')}")
    if levels:
        lines.append("- سطوح: " + " | ".join(levels))

    regime_code = str(data.get("market_regime") or market.get("market_regime") or "")
    regime_fa = str(data.get("market_regime_fa") or market.get("market_regime_fa") or "")
    if regime_code or regime_fa:
        regime_line = "- رژیم فعال بازار: " + (regime_fa or regime_code)
        if regime_code and regime_fa:
            regime_line += f" ({regime_code})"
        lines.append(regime_line)

    patterns = market.get("patterns") or []
    if isinstance(patterns, (list, tuple)) and patterns:
        lines.append("- الگوهای فعال هرات: " + "؛ ".join(str(p) for p in patterns[:4]))
    micro_raw = data.get("active_micro_patterns") or market.get("micro_patterns") or []
    if isinstance(micro_raw, (list, tuple)) and micro_raw:
        titles: list[str] = []
        for item in micro_raw[:4]:
            title = (
                str(item.get("title_fa") or item.get("code") or "")
                if isinstance(item, Mapping)
                else str(item)
            )
            if title and title not in titles:
                titles.append(title)
        if titles:
            lines.append("- الگوهای خرد فعال آفر: " + "؛ ".join(titles))

    if layer1:
        lines.append("- جمع‌بندی لایه اول به تفکیک افق:")
        for horizon in POD_HORIZONS:
            block = layer1.get(horizon)
            if not isinstance(block, Mapping):
                continue
            conflict = LAYER2_CONFLICT_LABELS_FA.get(
                str(block.get("c", "")), str(block.get("c", ""))
            )
            lines.append(
                f"  * افق {horizon}: لنگر={_layer2_num(block.get('anchor'))} | "
                f"وضعیت={conflict} | "
                f"فاصله دو مسیر={_layer2_num(block.get('g'))} تومان | "
                f"اصلی={_layer2_scenario_item(block.get('m'))} | "
                f"جایگزین={_layer2_scenario_item(block.get('a'))} | "
                f"ریسک={_layer2_scenario_item(block.get('r'))}"
            )
            pod_votes: list[str] = []
            for pod in pods:
                if str(pod.get("h") or "") != horizon:
                    continue
                name = LAYER2_POD_LABELS_FA.get(
                    str(pod.get("p") or ""), str(pod.get("p") or "")
                )
                direction = LAYER2_DIRECTION_LABELS_FA.get(
                    str(pod.get("d") or "").upper(), str(pod.get("d") or "")
                )
                pod_votes.append(
                    f"{name}: {direction} ({_layer2_num(pod.get('bps'), 2)} bps)"
                )
            if pod_votes:
                lines.append(f"    رأی پادها در {horizon}: " + "، ".join(pod_votes))

    if health:
        health_parts = [
            f"{LAYER2_POD_LABELS_FA.get(str(key), str(key))}={value}"
            for key, value in health.items()
        ]
        lines.append("- سلامت پادها: " + "، ".join(health_parts))

    weight_lines = _layer2_weight_lines(data.get("learned_pod_weights"))
    if weight_lines:
        lines.append("- وزن‌های یادگرفته‌شده روتر متا:")
        lines.extend(weight_lines)

    news_context = data.get("news_context")
    if isinstance(news_context, Mapping) and news_context:
        news_parts: list[str] = []
        for pod_key, info in news_context.items():
            if not isinstance(info, Mapping):
                continue
            label = LAYER2_POD_LABELS_FA.get(str(pod_key), str(pod_key))
            alert = " | هشدار تعطیلی بازار طلا" if info.get("bazaar_alert") else ""
            summary_txt = str(info.get("summary") or "")[:65]
            news_parts.append(
                f"{label} (ضریب شوک {_layer2_num(info.get('shock'), 2)}{alert}): {summary_txt}"
            )
        if news_parts:
            lines.append("- ریسک خبری: " + " ؛ ".join(news_parts))

    lines.append(
        "- الزام کیفیت متن: تیتر و تشخیص تعارض باید یک جملهٔ کامل، گویا و "
        "خودبسنده باشند؛ در تشخیص تعارض صریحاً محرک‌های متعارض همان تیک را "
        "نام ببر (مثلاً حباب داخلی در برابر دلار هرات یا اونس) و هرگز عدد یا "
        "سطح تازه‌ای که در دادهٔ بالا نیست نساز."
    )
    lines.append(
        "- مدل‌های سریع و خلاصه‌گو (مانند deepseek/deepseek-v4.1-flash-1214 و "
        "openai/gpt-6-luna) هم باید هر ۱۱ فیلد را با جملهٔ کامل فارسی پر کنند؛ "
        "جملهٔ ناقص، تک‌کلمه‌ای یا انگلیسی مجاز نیست."
    )
    lines.append(
        'حالا فقط آبجکت JSON خروجی را با {"headline_fa": شروع کن و برگردان؛ '
        "هیچ متنی خارج از JSON ننویس."
    )
    return LAYER2_SYSTEM_PROMPT, "\n".join(lines)



HIGH_VOL_REGIMES: tuple[str, ...] = (
    "TREND_UP_HIGH_VOL",
    "TREND_DOWN_HIGH_VOL",
    "SHOCK_DIVERGENCE",
)
NEWS_SHOCK_ESCALATION_THRESHOLD = 1.15
NEWS_POD_ESCALATION_BPS = 12.0


def _layer2_market_regime(layer1_snapshot: Mapping[str, Any]) -> str:
    """Active market regime code from the prompt payload, market or horizons."""

    prompt_payload = layer1_snapshot.get("ai_prompt_payload")
    if isinstance(prompt_payload, Mapping):
        regime = str(prompt_payload.get("market_regime") or "").strip()
        if regime:
            return regime
    market = layer1_snapshot.get("market_snapshot")
    if isinstance(market, Mapping):
        regime = str(market.get("market_regime") or "").strip()
        if regime:
            return regime
    regime = str(layer1_snapshot.get("market_regime") or "").strip()
    if regime:
        return regime
    for pack in _pack_items(layer1_snapshot):
        regime = str(pack.get("market_regime") or "").strip()
        if regime:
            return regime
    return ""


def _layer2_tick_epoch(layer1_snapshot: Mapping[str, Any]) -> int:
    """Tick epoch driving the Tehran session check (``0`` when unknown)."""

    prompt_payload = layer1_snapshot.get("ai_prompt_payload")
    for source in (prompt_payload, layer1_snapshot):
        if not isinstance(source, Mapping):
            continue
        try:
            tick = int(_safe_float(source.get("tick") or source.get("tick_epoch"), 0.0))
        except (TypeError, ValueError):
            tick = 0
        if tick > 0:
            return tick
    return 0


def _layer2_news_shocks(layer1_snapshot: Mapping[str, Any]) -> list[float]:
    """News-pod shock multipliers carried by the compact prompt payload."""

    prompt_payload = layer1_snapshot.get("ai_prompt_payload")
    if not isinstance(prompt_payload, Mapping):
        return []
    news_context = prompt_payload.get("news_context")
    if not isinstance(news_context, Mapping):
        return []
    shocks: list[float] = []
    for info in news_context.values():
        if isinstance(info, Mapping):
            shocks.append(_safe_float(info.get("shock"), 0.0))
    return shocks


def should_escalate_layer2_to_gemini(
    layer1_snapshot: Mapping[str, Any],
    *,
    tehran_open: bool | None = None,
) -> tuple[bool, list[str]]:
    """True plus the trigger names when this tick deserves premium Gemini.

    ``tehran_open`` lets unit tests pin the Tehran session instead of deriving
    it from the tick epoch.
    """

    reasons: list[str] = []

    for pack in _pack_items(layer1_snapshot):
        state = str(pack.get("conflict_state") or "")
        if state.startswith("DIVERGENCE_") and abs(
            _safe_float(pack.get("conflict_score"))
        ) >= 0.45:
            reasons.append(f"DIVERGENCE:{state}")
            break

    market_regime = _layer2_market_regime(layer1_snapshot)
    if market_regime == "VOL_SHOCK":
        reasons.append("VOL_SHOCK")

    for signal in _layer2_signal_candidates(layer1_snapshot):
        if str(signal.get("pod_name") or "") not in CLOUD_NEWS_PODS:
            continue
        if str(signal.get("status") or "").upper() != "OK":
            continue
        if abs(_safe_float(signal.get("pred_bps"))) >= NEWS_POD_ESCALATION_BPS:
            reasons.append(f"news_pod:{signal.get('pod_name')}")
            break

    if any(
        shock >= NEWS_SHOCK_ESCALATION_THRESHOLD
        for shock in _layer2_news_shocks(layer1_snapshot)
    ):
        reasons.append("news_shock")

    if market_regime in HIGH_VOL_REGIMES:
        session_open = (
            bool(tehran_open)
            if tehran_open is not None
            else is_tehran_abshodeh_open(_layer2_tick_epoch(layer1_snapshot))
        )
        if session_open:
            reasons.append("high_vol_tehran_active")

    return bool(reasons), reasons


def _layer2_signal_candidates(
    layer1_snapshot: Mapping[str, Any],
) -> list[Mapping[str, Any]]:
    """Layer-1 signals in either the verbose or compact prompt shape."""

    candidates: list[Mapping[str, Any]] = [
        item
        for item in (layer1_snapshot.get("signals") or [])
        if isinstance(item, Mapping)
    ]
    prompt_payload = layer1_snapshot.get("ai_prompt_payload")
    if isinstance(prompt_payload, Mapping):
        for pod in prompt_payload.get("pods") or []:
            if not isinstance(pod, Mapping):
                continue
            candidates.append(
                {
                    "pod_name": pod.get("p"),
                    "status": pod.get("s"),
                    "pred_bps": pod.get("bps"),
                }
            )
    return candidates


def _cloud_usage_tokens(usage: Any) -> dict[str, int]:
    source = usage if isinstance(usage, Mapping) else {}
    return {
        "prompt_tokens": int(source.get("prompt_tokens") or 0),
        "candidates_tokens": int(source.get("candidates_tokens") or 0),
        "thoughts_tokens": int(source.get("thoughts_tokens") or 0),
    }


def _cloud_verified_ai_mode(provider: str, model_id: str) -> str:
    """Map a verified cloud call to its precise ``ai_mode`` label."""

    if str(provider or "").strip().lower() == "gemini":
        return "CLOUD_GEMINI_VERIFIED"
    model = str(model_id or "").strip().lower()
    if "gpt-6-luna" in model:
        return "CLOUD_GPT_LUNA_VERIFIED"
    if "claude-haiku" in model:
        return "CLOUD_CLAUDE_HAIKU_VERIFIED"
    if "deepseek" in model:
        return "CLOUD_DEEPSEEK_VERIFIED"
    return "CLOUD_AI_VERIFIED"


def request_cloud_ai_analysis(
    ai_prompt_payload: Mapping[str, Any],
    layer1_snapshot: Mapping[str, Any],
    *,
    provider: str = "openrouter",
    api_key: str,
    model_id: str | None = None,
    timeout_sec: int = DEFAULT_CLOUD_TIMEOUT_SEC,
    call_fn: Any = None,
    reasoning_effort: str | None = None,
) -> dict[str, Any]:
    """One 24/7 cloud Layer-2 call, verified by the same strict gate as the GPU."""

    provider_name = str(provider or "openrouter").strip().lower()
    if provider_name not in ("openrouter", "gemini"):
        provider_name = "openrouter"
    resolved_model = str(
        model_id
        or (
            LAYER2_TIER1_OPENROUTER_MODEL_ID
            if provider_name == "openrouter"
            else GEMINI_HYDROGEN_MODEL_ID
        )
    )
    effective_reasoning_effort = (
        str(reasoning_effort).strip().lower()
        if reasoning_effort is not None
        else _default_openrouter_reasoning_effort(resolved_model)
    )
    result: dict[str, Any] = {
        "ai_mode": "CPU_ONLY_OFFLINE",
        "ai_verified": False,
        "ai_model": resolved_model,
        "provider": provider_name,
        "gpu_latency_ms": 0.0,
        "peak_vram_mib": 0.0,
        "rejection_reasons": [],
        "narrative": None,
        "usage": _cloud_usage_tokens({}),
    }
    if not api_key:
        result["rejection_reasons"] = [f"{provider_name}: missing api key"]
        return result

    system_prompt, user_prompt = build_layer2_prompts(ai_prompt_payload)
    started = time.perf_counter()
    try:
        if call_fn is not None:
            ai_output, tokens, err = call_fn(
                system_prompt=system_prompt,
                user_content=user_prompt,
                api_key=api_key,
                model_id=resolved_model,
            )
        elif provider_name == "gemini":
            ai_output, tokens, err = call_gemini_json(
                system_prompt=system_prompt,
                user_content=user_prompt,
                api_key=api_key,
                model_id=resolved_model,
                temperature=0.15,
                max_output_tokens=2400,
                thinking_level="low",
                timeout_sec=int(timeout_sec),
            )
        else:
            ai_output, tokens, err = call_openrouter_json(
                system_prompt=system_prompt,
                user_content=user_prompt,
                api_key=api_key,
                model_id=resolved_model,
                temperature=0.15,
                max_tokens=6000,
                timeout_sec=int(timeout_sec),
                reasoning_effort=effective_reasoning_effort,
            )
    except Exception as exc:  # noqa: BLE001 - Layer 2 must never break a tick
        result["gpu_latency_ms"] = round((time.perf_counter() - started) * 1000.0, 2)
        result["rejection_reasons"] = [
            f"{provider_name}: {type(exc).__name__}: {exc}"[:200]
        ]
        return result

    result["gpu_latency_ms"] = round((time.perf_counter() - started) * 1000.0, 2)
    result["usage"] = _cloud_usage_tokens(tokens)
    if err is not None or ai_output is None:
        result["rejection_reasons"] = [
            f"{provider_name}: {str(err or 'empty_output')[:200]}"
        ]
        return result

    verified, errors, sanitized = verify_ai_scenario_narrative(
        ai_output, layer1_snapshot
    )
    if verified:
        result["ai_mode"] = _cloud_verified_ai_mode(provider_name, resolved_model)
        result["ai_verified"] = True
        result["narrative"] = sanitized
        result["rejection_reasons"] = []
    else:
        result["ai_mode"] = "CPU_FALLBACK_REJECTED"
        result["ai_verified"] = False
        result["narrative"] = None
        result["rejection_reasons"] = list(errors[:25])
    return result



def _sum_cloud_usages(usages: Sequence[Mapping[str, Any]]) -> dict[str, int]:
    total = _cloud_usage_tokens({})
    for usage in usages:
        source = usage.get("usage") if isinstance(usage, Mapping) else {}
        tokens = _cloud_usage_tokens(source)
        for key in total:
            total[key] += tokens[key]
    return total


def request_hybrid_layer2_analysis(
    ai_prompt_payload: Mapping[str, Any],
    layer1_snapshot: Mapping[str, Any],
    *,
    mode: str = "hybrid",
    openrouter_api_key: str = "",
    gemini_api_key: str = "",
    openrouter_model_id: str = LAYER2_TIER1_OPENROUTER_MODEL_ID,
    fallback_openrouter_model_id: str | None = LAYER2_FALLBACK_OPENROUTER_MODEL_ID,
    gemini_model_id: str = GEMINI_HYDROGEN_MODEL_ID,
    timeout_sec: int = DEFAULT_CLOUD_TIMEOUT_SEC,
    gemini_escalation_enabled: bool = True,
    enable_local_gpu_fallback: bool = True,
    gpu_call_fn: Any = None,
    cloud_call_fn: Any = None,
    gpu_kwargs: Mapping[str, Any] | None = None,
    news_db_path: Path | str | None = None,
    daily_gemini_budget_usd: float = DEFAULT_GEMINI_DAILY_BUDGET_USD,
) -> dict[str, Any]:
    """Cloud-first Layer 2 (DeepSeek -> GPT-6 Luna backup -> Gemini -> local GPU).

    ``mode`` is one of ``hybrid``, ``cloud-only`` or ``gpu-only``. Every step is
    fail-open and the returned dict always carries ``ai_mode``/``ai_verified`` so
    :func:`apply_layer2_to_scenarios` can keep Layer-1 numbers untouched.

    When ``news_db_path`` is given, the Gemini free-credit daily budget governs
    the premium escalation: an exhausted budget disables Gemini so the fast
    Tier-1 OpenRouter analyst (``deepseek/deepseek-v4.1-flash-1214`` with
    ``reasoning_effort="none"``, backed up by ``openai/gpt-6-luna``) carries
    the tick.
    """

    mode_norm = str(mode or "hybrid").strip().lower()
    if mode_norm not in ("hybrid", "cloud-only", "gpu-only"):
        mode_norm = "hybrid"
    gemini_budget: dict[str, Any] | None = None
    if news_db_path is not None:
        gemini_budget = get_gemini_daily_spend_usd(
            news_db_path, daily_budget_usd=daily_gemini_budget_usd
        )
        if not bool(gemini_budget.get("budget_available")):
            gemini_escalation_enabled = False
    gpu_fn = gpu_call_fn or request_gpu_ai_analysis
    gpu_params = dict(gpu_kwargs or {})
    cloud_attempts: list[dict[str, Any]] = []
    rejection_reasons: list[str] = []
    started = time.perf_counter()

    def _call_gpu() -> dict[str, Any]:
        params = dict(gpu_params)
        if gpu_fn is request_gpu_ai_analysis:
            allowed = {
                "ssh_host",
                "remote_python",
                "remote_script",
                "model_id",
                "timeout_sec",
            }
            params = {key: value for key, value in params.items() if key in allowed}
            params.setdefault("timeout_sec", DEFAULT_GPU_TIMEOUT_SEC)
        return gpu_fn(ai_prompt_payload, layer1_snapshot, **params)

    def _call_cloud(provider: str, api_key: str, model_id: str) -> dict[str, Any]:
        attempt = request_cloud_ai_analysis(
            ai_prompt_payload,
            layer1_snapshot,
            provider=provider,
            api_key=api_key,
            model_id=model_id,
            timeout_sec=timeout_sec,
            call_fn=cloud_call_fn,
        )
        cloud_attempts.append(
            {
                "provider": provider,
                "model_id": str(attempt.get("ai_model") or model_id),
                "ai_mode": str(attempt.get("ai_mode") or ""),
                "ai_verified": bool(attempt.get("ai_verified")),
                "latency_ms": round(_safe_float(attempt.get("gpu_latency_ms")), 2),
                "usage": _cloud_usage_tokens(attempt.get("usage")),
                "rejection_reasons": list(attempt.get("rejection_reasons") or []),
            }
        )
        return attempt

    def _final(result: Mapping[str, Any]) -> dict[str, Any]:
        out = dict(result)
        out["provider"] = str(out.get("provider") or "")
        out["gpu_latency_ms"] = round(_safe_float(out.get("gpu_latency_ms")), 2)
        out["peak_vram_mib"] = round(_safe_float(out.get("peak_vram_mib")), 2)
        usage = out.get("usage")
        out["usage"] = (
            _cloud_usage_tokens(usage) if usage else _sum_cloud_usages(cloud_attempts)
        )
        out["cloud_usages"] = list(cloud_attempts)
        out["gemini_escalation_enabled"] = bool(gemini_escalation_enabled)
        if gemini_budget is not None:
            out["gemini_budget"] = dict(gemini_budget)
        return out

    if mode_norm == "gpu-only":
        try:
            return _final(_call_gpu())
        except Exception as exc:  # noqa: BLE001 - never break the tick
            return _final(
                {
                    "ai_mode": "CPU_ONLY_OFFLINE",
                    "ai_verified": False,
                    "ai_model": str(gpu_params.get("model_id") or ""),
                    "provider": "gpu",
                    "gpu_latency_ms": round(
                        (time.perf_counter() - started) * 1000.0, 2
                    ),
                    "peak_vram_mib": 0.0,
                    "rejection_reasons": [f"gpu: {type(exc).__name__}: {exc}"[:200]],
                    "narrative": None,
                }
            )


    reached_verifier = False
    gemini_tried = False

    def _consume(attempt: Mapping[str, Any]) -> None:
        nonlocal reached_verifier
        if str(attempt.get("ai_mode") or "") == "CPU_FALLBACK_REJECTED":
            reached_verifier = True
        rejection_reasons.extend(
            str(reason) for reason in (attempt.get("rejection_reasons") or [])
        )

    if gemini_escalation_enabled and gemini_api_key:
        escalate, _escalate_reasons = should_escalate_layer2_to_gemini(layer1_snapshot)
        if escalate:
            gemini_tried = True
            escalation = _call_cloud("gemini", gemini_api_key, gemini_model_id)
            if bool(escalation.get("ai_verified")):
                return _final(escalation)
            _consume(escalation)

    if openrouter_api_key:
        primary = _call_cloud("openrouter", openrouter_api_key, openrouter_model_id)
        if bool(primary.get("ai_verified")):
            return _final(primary)
        _consume(primary)
        backup_model = str(fallback_openrouter_model_id or "").strip()
        if backup_model and backup_model != str(openrouter_model_id or "").strip():
            backup = _call_cloud("openrouter", openrouter_api_key, backup_model)
            if bool(backup.get("ai_verified")):
                return _final(backup)
            _consume(backup)

    if gemini_escalation_enabled and not gemini_tried and gemini_api_key:
        gemini_tried = True
        secondary = _call_cloud("gemini", gemini_api_key, gemini_model_id)
        if bool(secondary.get("ai_verified")):
            return _final(secondary)
        _consume(secondary)

    if mode_norm == "hybrid" and enable_local_gpu_fallback:
        gpu_result: dict[str, Any] | None = None
        try:
            gpu_result = _call_gpu()
        except Exception as exc:  # noqa: BLE001 - never break the tick
            gpu_result = None
            rejection_reasons.append(f"gpu: {type(exc).__name__}: {exc}"[:200])
        if gpu_result is not None:
            if bool(gpu_result.get("ai_verified")):
                return _final(gpu_result)
            _consume(gpu_result)

    return _final(
        {
            "ai_mode": (
                "CPU_FALLBACK_REJECTED" if reached_verifier else "CPU_ONLY_OFFLINE"
            ),
            "ai_verified": False,
            "ai_model": "",
            "provider": "",
            "gpu_latency_ms": round((time.perf_counter() - started) * 1000.0, 2),
            "peak_vram_mib": 0.0,
            "rejection_reasons": rejection_reasons[:25],
            "narrative": None,
        }
    )


def record_layer2_cloud_usage(
    news_db_path: Path | str,
    layer2_result: Mapping[str, Any],
    *,
    now_epoch: int | None = None,
) -> bool:
    """Fail-open token accounting for cloud Layer-2 attempts (``news_api_usage``)."""

    try:
        path = Path(news_db_path)
        if not path.exists():
            return False
        result = dict(layer2_result or {})
        attempts: list[Mapping[str, Any]] = []
        raw_attempts = result.get("cloud_usages")
        if isinstance(raw_attempts, (list, tuple)):
            attempts = [
                item for item in raw_attempts if isinstance(item, Mapping) and item
            ]
        if not attempts:
            usage = result.get("usage")
            if not isinstance(usage, Mapping) or not usage:
                return False
            attempts = [
                {
                    "provider": str(result.get("provider") or ""),
                    "model_id": str(result.get("ai_model") or ""),
                    "ai_mode": str(result.get("ai_mode") or ""),
                    "latency_ms": result.get("gpu_latency_ms", 0.0),
                    "usage": dict(usage),
                    "rejection_reasons": list(result.get("rejection_reasons") or []),
                }
            ]

        ts_epoch = int(now_epoch if now_epoch is not None else time.time())
        utc_date = datetime.fromtimestamp(ts_epoch, tz=timezone.utc).strftime("%Y-%m-%d")
        rows: list[tuple[Any, ...]] = []
        for attempt in attempts:
            provider = str(attempt.get("provider") or "")
            model_id = str(attempt.get("model_id") or "")
            if not model_id:
                model_id = (
                    GEMINI_HYDROGEN_MODEL_ID
                    if provider == "gemini"
                    else LAYER2_TIER1_OPENROUTER_MODEL_ID
                )
            tokens = _cloud_usage_tokens(attempt.get("usage"))
            mode = str(attempt.get("ai_mode") or "")
            status = (
                "ERROR"
                if mode == "CPU_ONLY_OFFLINE"
                else ("REJECTED" if mode == "CPU_FALLBACK_REJECTED" else "OK")
            )
            reasons = [str(reason) for reason in (attempt.get("rejection_reasons") or [])]
            rows.append(
                (
                    ts_epoch,
                    utc_date,
                    model_id,
                    0,
                    int(tokens["prompt_tokens"]),
                    int(tokens["candidates_tokens"]),
                    int(tokens["thoughts_tokens"]),
                    int(_safe_float(attempt.get("latency_ms"))),
                    status,
                    " | ".join(reasons)[:400],
                )
            )
        if not rows:
            return False
        with sqlite3.connect(str(path)) as conn:
            conn.executemany(
                """
                INSERT INTO news_api_usage (
                    ts_epoch, utc_date, model_id, cluster_count,
                    prompt_tokens, candidates_tokens, thoughts_tokens,
                    latency_ms, status, error_text
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                rows,
            )
            conn.commit()
        return True
    except Exception:  # noqa: BLE001 - accounting must never break the tick
        return False



def run_central_layer2(
    ai_prompt_payload: Mapping[str, Any],
    *,
    layer1_snapshot: Mapping[str, Any],
    gpu_ssh_host: str = DEFAULT_GPU_SSH_HOST,
    model_id: str = DEFAULT_GPU_MODEL_ID,
    timeout_sec: int = DEFAULT_GPU_TIMEOUT_SEC,
    output_dir: str | None = None,
) -> dict[str, Any]:
    """Run Layer 2 end to end and return the verified result + payload."""

    result = request_gpu_ai_analysis(
        ai_prompt_payload,
        layer1_snapshot,
        ssh_host=gpu_ssh_host,
        model_id=model_id,
        timeout_sec=timeout_sec,
    )
    enriched = apply_layer2_to_scenarios(layer1_snapshot, result)
    record: dict[str, Any] = dict(result)
    record["scenarios"] = enriched
    if output_dir:
        # Lazy import keeps ``central_layer2`` pure-stdlib importable (``bus``
        # pulls in numpy for the SQLite/ledger helpers).
        from core.market_intelligence.pod_orchestrator.bus import write_json_atomic

        try:
            write_json_atomic(
                Path(output_dir) / LAYER2_OUTPUT_NAME,
                {"layer2": dict(result), "scenarios": enriched},
            )
        except OSError:
            pass
    return record
