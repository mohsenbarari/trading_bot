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
"""

from __future__ import annotations

import copy
import json
import math
from pathlib import Path
import re
import subprocess
import time
from typing import Any, Mapping, Sequence

from core.market_intelligence.pod_orchestrator.bus import write_json_atomic
from core.market_intelligence.pod_orchestrator.contracts import (
    POD_HORIZONS,
    SCENARIO_IDS,
)

AI_MODES: tuple[str, ...] = (
    "GPU_AI_VERIFIED",
    "CPU_FALLBACK_REJECTED",
    "CPU_ONLY_OFFLINE",
)
DISABLED_AI_MODE = "CPU_ONLY_DISABLED"

DEFAULT_GPU_MODEL_ID = "Qwen/Qwen3-4B-Instruct-2507"
DEFAULT_GPU_SSH_HOST = "local-gpu"
DEFAULT_REMOTE_PYTHON = "~/gpu-lab/gpu-venv/bin/python"
DEFAULT_REMOTE_SCRIPT = "~/gpu-lab/repo/scripts/run_central_ai_gpu_analyst.py"
DEFAULT_GPU_TIMEOUT_SEC = 120
LAYER2_OUTPUT_NAME = "central_layer2_latest.json"

ABSHODEH_RANGE: tuple[float, float] = (50_000_000.0, 300_000_000.0)
HERAT_RANGE: tuple[float, float] = (100_000.0, 1_000_000.0)
XAU_RANGE: tuple[float, float] = (1_500.0, 8_000.0)
MILLION_RANGE: tuple[float, float] = (60.0, 250.0)

PRICE_TOLERANCE = 0.018
HERAT_TOLERANCE = 0.020
XAU_TOLERANCE = 0.018
MAX_TOMAN_DELTA = 2_500_000.0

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
        for scenario in pack.get("scenarios") or []:
            if not isinstance(scenario, Mapping):
                continue
            for key in ("target_price_toman", "p10_price_toman", "p90_price_toman"):
                _add(abshodeh, scenario.get(key), *ABSHODEH_RANGE)
            _add_delta(scenario.get("expected_move_toman"))

    million = [value / 1_000_000.0 for value in abshodeh]
    return {
        "abshodeh_prices": _dedupe(abshodeh),
        "million_prices": _dedupe(million),
        "herat_prices": _dedupe(herat),
        "xau_prices": _dedupe(xau),
        "deltas": _dedupe(deltas),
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


def _check_numbers(
    path: str,
    raw_text: str,
    references: Mapping[str, Sequence[float]],
    errors: list[str],
) -> None:
    """Every quoted price must be grounded in the Layer-1 snapshot."""

    text = normalize_digits(raw_text)
    for match in NUMBER_RE.finditer(text):
        value = _safe_float(match.group(0))
        if value <= 0.0:
            continue
        start, end = match.span()
        before = text[max(0, start - 24) : start]
        after = text[end : end + 24]
        delta_context = _is_delta_context(before, after)

        if ABSHODEH_RANGE[0] <= value <= ABSHODEH_RANGE[1]:
            # Only a plausible move (<= 2.5M Toman) may borrow delta phrasing;
            # a full-size Abshodeh figure must still match a real price.
            if delta_context and value <= MAX_TOMAN_DELTA:
                grounded = True
            else:
                grounded = _matches(
                    value, references["abshodeh_prices"], PRICE_TOLERANCE
                )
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
        out_block: dict[str, Any] = {}
        for field in HORIZON_TEXT_FIELDS:
            path = f"horizons.{horizon}.{field}"
            text = _check_field(path, block.get(field), errors)
            if text:
                out_block[field] = text
                _check_numbers(path, text, references, errors)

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
                        _check_numbers(path, text, references, errors)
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
    mode = str(
        result.get("ai_mode")
        or ("GPU_AI_VERIFIED" if verified else "CPU_ONLY_OFFLINE")
    )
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
        try:
            write_json_atomic(
                Path(output_dir) / LAYER2_OUTPUT_NAME,
                {"layer2": dict(result), "scenarios": enriched},
            )
        except OSError:
            pass
    return record
