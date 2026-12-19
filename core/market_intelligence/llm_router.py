"""Hybrid LLM router: OpenRouter (GPT-6 Luna Tier-1) + Gemini 4.

Pure Python stdlib module (imports identically under system ``/usr/bin/python3``
without ``numpy``/``pandas``/``requests``/``httpx``) providing:

1. Secret loading from the environment or a root-only ``.news_ai.env`` file
   (values are never logged, printed or echoed back in error strings).
2. Tolerant JSON extraction for model output that wraps JSON in
   ``Thinking...`` blocks, markdown fences, or trailing prose.
3. A single cheap Tier-1 caller (:func:`call_openrouter_json`) and a single
   premium escalation caller (:func:`call_gemini_json`), both fail-open.
4. Per-model USD cost estimation so the dashboards can show today's spend.
5. A fail-open Gemini free-credit daily budget governor
   (:func:`get_gemini_daily_spend_usd`) read straight from ``news_api_usage``.

Numeric authority stays in Layer 1 / the deterministic CPU code: nothing here
parses, rewrites, or invents a price.
"""

from __future__ import annotations

from datetime import datetime, timezone
import json
import math
import os
from pathlib import Path
import re
import sqlite3
from typing import Any, Mapping
import urllib.error
import urllib.request

OPENROUTER_API_URL = "https://openrouter.ai/api/v1/chat/completions"
OPENROUTER_GPT_LUNA_MODEL_ID = "openai/gpt-6-luna"
OPENROUTER_CLAUDE_HAIKU_MODEL_ID = "anthropic/claude-haiku-5.5"
OPENROUTER_DEEPSEEK_LEGACY_MODEL_ID = "deepseek/deepseek-v4.1-flash-1017"
OPENROUTER_DEEPSEEK_MODEL_ID = "deepseek/deepseek-v4.1-flash-1214"
DEFAULT_OPENROUTER_MODEL_ID = OPENROUTER_GPT_LUNA_MODEL_ID

GEMINI_API_BASE = "https://generativelanguage.googleapis.com/v1beta"
GEMINI_HYDROGEN_MODEL_ID = "models/gemini-4-hydrogen"
GEMINI_HELIUM_MODEL_ID = "models/gemini-4-helium"
GEMINI_HELIUM_ALIAS_MODEL_ID = "models/gemini-helium"
GEMINI_NEON_MODEL_ID = "models/gemini-4-neon"
DEFAULT_GEMINI_MODEL_ID = GEMINI_HELIUM_MODEL_ID

# ~$49.5/month ceiling (~$4.5/month above the $45 free Gemini credit envelope
# so afternoon V3.1 arbiter & shock escalations are not cut off early).
DEFAULT_GEMINI_DAILY_BUDGET_USD = 1.65

DEFAULT_NEWS_ENV_PATH = Path("/srv/trading-bot/market-data/v33-brain/.news_ai.env")
LEGACY_NEWS_ENV_PATH = Path(
    "/srv/trading-bot/market-data/research-models/pod-orchestrator/.news_ai.env"
)

# OpenRouter ``completion_tokens`` already includes ``reasoning_tokens``; the
# ``reasoning_included`` flag keeps that from being billed twice.
MODEL_PRICING_PER_1M_USD: dict[str, dict[str, Any]] = {
    OPENROUTER_GPT_LUNA_MODEL_ID: {
        "input": 0.10,
        "output": 0.50,
        "reasoning_included": True,
    },
    OPENROUTER_CLAUDE_HAIKU_MODEL_ID: {
        "input": 0.10,
        "output": 0.50,
        "reasoning_included": True,
    },
    OPENROUTER_DEEPSEEK_MODEL_ID: {
        "input": 0.08,
        "output": 0.10,
        "reasoning_included": True,
    },
    OPENROUTER_DEEPSEEK_LEGACY_MODEL_ID: {
        "input": 0.045,
        "output": 0.25,
        "reasoning_included": True,
    },
    "models/gemini-4-hydrogen": {
        "input": 1.50,
        "output": 7.50,
        "reasoning_included": False,
    },
    "models/gemini-4-helium": {
        "input": 1.50,
        "output": 7.50,
        "reasoning_included": False,
    },
    "models/gemini-helium": {
        "input": 1.50,
        "output": 7.50,
        "reasoning_included": False,
    },
    "google/gemini-helium": {
        "input": 1.50,
        "output": 7.50,
        "reasoning_included": True,
    },
    "models/gemini-4-neon": {
        "input": 3.00,
        "output": 15.00,
        "reasoning_included": False,
    },
}

# Reasoning-capable OpenRouter families reject ``temperature`` alongside
# ``reasoning`` on the chat-completions endpoint.
OPENROUTER_NO_TEMPERATURE_PREFIXES: tuple[str, ...] = (
    "openai/gpt-5",
    "openai/gpt-6",
    "openai/o",
    "anthropic/claude",
)

OPENROUTER_TITLE = "TradingBot Market Intelligence"
OPENROUTER_REFERER = "https://trading-bot.local"
OPENROUTER_USER_AGENT = "trading-bot-market-intel/1.0"

_THINK_BLOCK_RE = re.compile(
    r"<\s*think\s*>.*?<\s*/\s*think\s*>", re.DOTALL | re.IGNORECASE
)
_FENCE_RE = re.compile(r"```[a-zA-Z0-9_-]*\s*(.*?)```", re.DOTALL)


def load_env_secret(key_name: str, env_path: Path | str | None = None) -> str:
    """Read ``key_name`` from the environment, else from a ``KEY=VALUE`` file.

    Never raises: a missing/unreadable file simply yields ``""``.
    """

    key = str(key_name or "").strip()
    if not key:
        return ""
    env_val = str(os.environ.get(key) or "").strip()
    if env_val:
        return env_val
    path = Path(env_path) if env_path is not None else DEFAULT_NEWS_ENV_PATH
    try:
        if not path.exists() and env_path is None and LEGACY_NEWS_ENV_PATH.exists():
            path = LEGACY_NEWS_ENV_PATH
        if not path.exists():
            return ""
        raw = path.read_text(encoding="utf-8")
    except (OSError, ValueError):
        return ""
    for line in raw.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        name, value = stripped.split("=", 1)
        if name.strip() != key:
            continue
        cleaned = value.strip()
        if len(cleaned) >= 2 and cleaned[0] == cleaned[-1] and cleaned[0] in ("'", '"'):
            cleaned = cleaned[1:-1]
        return cleaned.strip()
    return ""


def load_openrouter_api_key(env_path: Path | str | None = None) -> str:
    """``OPENROUTER_API_KEY`` from the environment or the news env file."""

    return load_env_secret("OPENROUTER_API_KEY", env_path)


def load_gemini_api_key(env_path: Path | str | None = None) -> str:
    """``GEMINI_API_KEY`` from the environment or the news env file."""

    return load_env_secret("GEMINI_API_KEY", env_path)


def extract_json_object(raw_text: str) -> dict[str, Any] | None:
    """Best-effort first JSON object in a model reply (thoughts/fences tolerant)."""

    if raw_text is None:
        return None
    text = _THINK_BLOCK_RE.sub("", str(raw_text)).strip()
    if not text:
        return None
    candidates: list[str] = [text]
    fenced = [block.strip() for block in _FENCE_RE.findall(text)]
    candidates.extend(block for block in fenced if block)
    for candidate in candidates:
        try:
            parsed = json.loads(candidate)
        except (TypeError, ValueError):
            continue
        if isinstance(parsed, dict):
            return parsed
    decoder = json.JSONDecoder()
    for index, char in enumerate(text):
        if char != "{":
            continue
        try:
            parsed, _end = decoder.raw_decode(text[index:])
        except (TypeError, ValueError):
            continue
        if isinstance(parsed, dict):
            return parsed
    return None


def estimate_call_cost_usd(
    model_id: str,
    *,
    prompt_tokens: int,
    candidates_tokens: int,
    thoughts_tokens: int = 0,
) -> float:
    """Estimated USD cost of one call; ``0.0`` for models without pricing.

    OpenRouter bills ``completion_tokens`` that ALREADY include the reasoning
    tokens, so a ``reasoning_included`` model must not add ``thoughts_tokens``
    on top (that would double-count the same billed reasoning output).
    """

    pricing = MODEL_PRICING_PER_1M_USD.get(str(model_id or "").strip())
    if not pricing:
        return 0.0
    prompt = max(int(prompt_tokens or 0), 0)
    completion = max(int(candidates_tokens or 0), 0)
    if not pricing.get("reasoning_included"):
        completion += max(int(thoughts_tokens or 0), 0)
    cost = (prompt / 1_000_000.0) * float(pricing.get("input", 0.0)) + (
        completion / 1_000_000.0
    ) * float(pricing.get("output", 0.0))
    return round(cost, 6)


def _empty_tokens() -> dict[str, Any]:
    return {"prompt_tokens": 0, "candidates_tokens": 0, "thoughts_tokens": 0}


def _accounting_error_out(
    out: dict[str, Any],
    error: Any,
    *,
    budget: float,
    fail_closed_on_error: bool,
) -> dict[str, Any]:
    """Gemini accounting failure stub (fail-open by default, opt-in fail-closed).

    A valid SQLite DB that simply has no ``news_api_usage`` table is NOT an
    accounting failure: zero calls exist, so the budget stays available.
    Real corruption/lock errors keep ``spend_usd = 0.0`` but are tagged with
    ``accounting_error = True`` and can fail closed when the caller demands it.
    """

    message = " ".join(str(error or "").split())[:220]
    lowered = message.lower()
    if "no such table" in lowered and "not a database" not in lowered:
        out["calls_today"] = 0
        out["budget_available"] = budget > 0.0
        return out
    out["spend_usd"] = 0.0
    out["accounting_error"] = True
    out["error"] = message
    if fail_closed_on_error:
        out["budget_available"] = False
        out["remaining_usd"] = 0.0
    return out


def get_gemini_daily_spend_usd(
    db_path: Path | str | None,
    *,
    utc_date: str | None = None,
    daily_budget_usd: float = DEFAULT_GEMINI_DAILY_BUDGET_USD,
    fail_closed_on_error: bool = False,
) -> dict[str, Any]:
    """Today's estimated Gemini (free-credit) spend and remaining soft budget.

    Reads ``news_api_usage`` read-only (``mode=ro`` -> ``immutable=1`` fallback)
    and sums the per-row :func:`estimate_call_cost_usd` for Gemini model ids
    only. By default every failure (missing path, locked/corrupt DB, absent
    table) fails open with zero spend and an available budget so a tick is
    never blocked by accounting; ``fail_closed_on_error=True`` lets a caller
    (the Phase 4B committee) treat a corrupt/locked ledger as no budget instead
    of silently spending against an unverified balance.
    """

    try:
        budget = max(float(daily_budget_usd), 0.0)
    except (TypeError, ValueError):
        budget = DEFAULT_GEMINI_DAILY_BUDGET_USD
    day = str(utc_date or "").strip() or datetime.now(tz=timezone.utc).strftime(
        "%Y-%m-%d"
    )
    out: dict[str, Any] = {
        "utc_date": day,
        "spend_usd": 0.0,
        "daily_budget_usd": round(budget, 6),
        "remaining_usd": round(budget, 6),
        "budget_available": True,
        "calls_today": 0,
        "by_model": {},
    }
    if db_path is None:
        return out
    path = Path(db_path)
    try:
        if not path.exists():
            return out
    except OSError as exc:
        return _accounting_error_out(
            out, exc, budget=budget, fail_closed_on_error=fail_closed_on_error
        )

    rows: list[Any] = []
    last_error: Any = ""
    for suffix in ("mode=ro", "immutable=1"):
        conn: sqlite3.Connection | None = None
        try:
            conn = sqlite3.connect(f"file:{path}?{suffix}", uri=True, timeout=10.0)
            conn.row_factory = sqlite3.Row
            rows = conn.execute(
                """
                SELECT model_id,
                       COUNT(*) AS calls,
                       COALESCE(SUM(prompt_tokens), 0) AS prompt_tokens,
                       COALESCE(SUM(candidates_tokens), 0) AS candidates_tokens,
                       COALESCE(SUM(thoughts_tokens), 0) AS thoughts_tokens
                FROM news_api_usage
                WHERE utc_date = ?
                  AND (model_id LIKE 'models/gemini-%' OR LOWER(model_id) LIKE 'google/gemini%')
                GROUP BY model_id
                """,
                (day,),
            ).fetchall()
            last_error = ""
            break
        except (OSError, sqlite3.Error, ValueError) as exc:
            rows = []
            last_error = exc
        finally:
            if conn is not None:
                try:
                    conn.close()
                except sqlite3.Error:
                    pass
    if last_error:
        return _accounting_error_out(
            out,
            last_error,
            budget=budget,
            fail_closed_on_error=fail_closed_on_error,
        )

    spend = 0.0
    calls_today = 0
    by_model: dict[str, dict[str, Any]] = {}
    for row in rows:
        model_id = str(row["model_id"] or "")
        calls = int(row["calls"] or 0)
        cost = estimate_call_cost_usd(
            model_id,
            prompt_tokens=int(row["prompt_tokens"] or 0),
            candidates_tokens=int(row["candidates_tokens"] or 0),
            thoughts_tokens=int(row["thoughts_tokens"] or 0),
        )
        by_model[model_id] = {
            "calls": calls,
            "prompt_tokens": int(row["prompt_tokens"] or 0),
            "candidates_tokens": int(row["candidates_tokens"] or 0),
            "thoughts_tokens": int(row["thoughts_tokens"] or 0),
            "est_cost_usd": cost,
        }
        spend += cost
        calls_today += calls

    spend_usd = round(spend, 6)
    out.update(
        {
            "spend_usd": spend_usd,
            "remaining_usd": round(max(budget - spend_usd, 0.0), 6),
            "budget_available": spend_usd < budget,
            "calls_today": calls_today,
            "by_model": by_model,
        }
    )
    return out


def call_openrouter_json(
    *,
    system_prompt: str,
    user_content: str,
    api_key: str,
    model_id: str = DEFAULT_OPENROUTER_MODEL_ID,
    temperature: float = 0.15,
    max_tokens: int = 4096,
    timeout_sec: int = 45,
    reasoning_effort: str | None = None,
) -> tuple[dict[str, Any] | None, dict[str, Any], str | None]:
    """One OpenRouter chat-completions call returning ``(obj, tokens, error)``."""

    tokens = _empty_tokens()
    if not api_key:
        return None, tokens, "missing_api_key"

    resolved_model = str(model_id or DEFAULT_OPENROUTER_MODEL_ID)
    payload: dict[str, Any] = {
        "model": resolved_model,
        "messages": [
            {"role": "system", "content": str(system_prompt or "")},
            {"role": "user", "content": str(user_content or "")},
        ],
        "max_tokens": int(max_tokens),
        "response_format": {"type": "json_object"},
    }
    reasoning_enabled = False
    if reasoning_effort:
        effort_norm = str(reasoning_effort).strip().lower()
        if effort_norm in ("none", "off", "disabled"):
            payload["reasoning"] = {"enabled": False}
        else:
            payload["reasoning"] = {"effort": effort_norm}
            reasoning_enabled = True
    # Reasoning-first model families reject `temperature` alongside `reasoning`.
    if not (
        reasoning_enabled
        and resolved_model.startswith(OPENROUTER_NO_TEMPERATURE_PREFIXES)
    ):
        payload["temperature"] = float(temperature)
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    request = urllib.request.Request(
        OPENROUTER_API_URL,
        data=body,
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
            "HTTP-Referer": OPENROUTER_REFERER,
            "X-Title": OPENROUTER_TITLE,
            "User-Agent": OPENROUTER_USER_AGENT,
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(
            request, timeout=max(int(timeout_sec or 45), 1)
        ) as resp:
            raw = resp.read(4_000_000)
        parsed = json.loads(raw.decode("utf-8", errors="replace"))
    except urllib.error.HTTPError as exc:
        return None, tokens, _http_error_text(exc)
    except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError) as exc:
        return None, tokens, f"{type(exc).__name__}: {str(exc)[:180]}"

    if not isinstance(parsed, Mapping):
        return None, tokens, "invalid_response_payload"

    usage = parsed.get("usage") or {}
    if isinstance(usage, Mapping):
        details = usage.get("completion_tokens_details") or {}
        tokens = {
            "prompt_tokens": int(usage.get("prompt_tokens") or 0),
            "candidates_tokens": int(usage.get("completion_tokens") or 0),
            "thoughts_tokens": int(
                (details.get("reasoning_tokens") if isinstance(details, Mapping) else 0)
                or 0
            ),
        }
        # OpenRouter returns the authoritative billed USD cost; keep it when numeric.
        billed = usage.get("cost")
        if isinstance(billed, (int, float)) and not isinstance(billed, bool):
            if math.isfinite(float(billed)):
                tokens["billed_cost_usd"] = float(billed)

    choices = parsed.get("choices") or []
    message: Mapping[str, Any] = {}
    if choices and isinstance(choices[0], Mapping):
        raw_message = choices[0].get("message")
        if isinstance(raw_message, Mapping):
            message = raw_message
    content = str(message.get("content") or "").strip()
    if not content:
        content = str(message.get("reasoning") or "").strip()
    if not content:
        return None, tokens, "empty_content"
    decoded = extract_json_object(content)
    if decoded is None:
        return None, tokens, "invalid_json_content"
    return decoded, tokens, None


def call_gemini_json(
    *,
    system_prompt: str,
    user_content: str,
    api_key: str,
    model_id: str = DEFAULT_GEMINI_MODEL_ID,
    response_schema: Mapping[str, Any] | None = None,
    temperature: float = 0.15,
    max_output_tokens: int = 2048,
    thinking_level: str | None = None,
    timeout_sec: int = 45,
) -> tuple[dict[str, Any] | None, dict[str, int], str | None]:
    """One Gemini ``generateContent`` call returning ``(obj, tokens, error)``."""

    tokens = _empty_tokens()
    if not api_key:
        return None, tokens, "missing_api_key"

    model_path = str(model_id or DEFAULT_GEMINI_MODEL_ID).strip()
    if not model_path.startswith("models/"):
        model_path = f"models/{model_path}"
    endpoint = f"{GEMINI_API_BASE}/{model_path}:generateContent?key={api_key}"

    generation_config: dict[str, Any] = {
        "temperature": float(temperature),
        "maxOutputTokens": int(max_output_tokens),
        "responseMimeType": "application/json",
    }
    if isinstance(response_schema, Mapping) and response_schema:
        generation_config["responseSchema"] = dict(response_schema)
    if thinking_level:
        generation_config["thinkingConfig"] = {"thinkingLevel": str(thinking_level)}

    body = json.dumps(
        {
            "systemInstruction": {"parts": [{"text": str(system_prompt or "")}]},
            "contents": [{"role": "user", "parts": [{"text": str(user_content or "")}]}],
            "generationConfig": generation_config,
        },
        ensure_ascii=False,
    ).encode("utf-8")
    request = urllib.request.Request(
        endpoint,
        data=body,
        headers={
            "Content-Type": "application/json",
            "x-goog-api-key": api_key,
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(
            request, timeout=max(int(timeout_sec or 45), 1)
        ) as resp:
            raw = resp.read(4_000_000)
        parsed = json.loads(raw.decode("utf-8", errors="replace"))
    except urllib.error.HTTPError as exc:
        return None, tokens, _http_error_text(exc)
    except urllib.error.URLError as exc:
        reason = getattr(exc, "reason", None)
        return None, tokens, f"URLError: {str(reason or exc)[:180]}"
    except (TimeoutError, OSError, json.JSONDecodeError) as exc:
        return None, tokens, f"{type(exc).__name__}: {str(exc)[:180]}"

    if not isinstance(parsed, Mapping):
        return None, tokens, "invalid_response_payload"

    usage_meta = parsed.get("usageMetadata") or {}
    if isinstance(usage_meta, Mapping):
        tokens = {
            "prompt_tokens": int(usage_meta.get("promptTokenCount") or 0),
            "candidates_tokens": int(usage_meta.get("candidatesTokenCount") or 0),
            "thoughts_tokens": int(usage_meta.get("thoughtsTokenCount") or 0),
        }

    candidates = parsed.get("candidates") or []
    if not candidates or not isinstance(candidates[0], Mapping):
        return None, tokens, "empty_candidates"
    content_block = candidates[0].get("content") or {}
    parts = content_block.get("parts") if isinstance(content_block, Mapping) else None
    text_out = ""
    for part in parts or []:
        if isinstance(part, Mapping) and part.get("text"):
            text_out += str(part["text"])
    if not text_out.strip():
        return None, tokens, "empty_text"
    decoded = extract_json_object(text_out)
    if decoded is None:
        return None, tokens, "invalid_json_content"
    return decoded, tokens, None


def _http_error_text(exc: urllib.error.HTTPError) -> str:
    detail = ""
    try:
        detail = exc.read(300).decode("utf-8", errors="replace")
    except (OSError, ValueError):
        detail = ""
    detail = " ".join(detail.split())[:200]
    return f"http_{exc.code}: {detail}" if detail else f"http_{exc.code}"
