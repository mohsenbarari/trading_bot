"""Hybrid LLM router: OpenRouter (DeepSeek V4.1 Flash) + Gemini 4.

Pure Python stdlib module (imports identically under system ``/usr/bin/python3``
without ``numpy``/``pandas``/``requests``/``httpx``) providing:

1. Secret loading from the environment or a root-only ``.news_ai.env`` file
   (values are never logged, printed or echoed back in error strings).
2. Tolerant JSON extraction for model output that wraps JSON in
   ``Thinking...`` blocks, markdown fences, or trailing prose.
3. A single cheap Tier-1 caller (:func:`call_openrouter_json`) and a single
   premium escalation caller (:func:`call_gemini_json`), both fail-open.
4. Per-model USD cost estimation so the dashboards can show today's spend.

Numeric authority stays in Layer 1 / the deterministic CPU code: nothing here
parses, rewrites, or invents a price.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
from typing import Any, Mapping
import urllib.error
import urllib.request

OPENROUTER_API_URL = "https://openrouter.ai/api/v1/chat/completions"
DEFAULT_OPENROUTER_MODEL_ID = "deepseek/deepseek-v4.1-flash-1017"

GEMINI_API_BASE = "https://generativelanguage.googleapis.com/v1beta"
GEMINI_HYDROGEN_MODEL_ID = "models/gemini-4-hydrogen"
GEMINI_NEON_MODEL_ID = "models/gemini-4-neon"

DEFAULT_NEWS_ENV_PATH = Path(
    "/srv/trading-bot/market-data/research-models/pod-orchestrator/.news_ai.env"
)

MODEL_PRICING_PER_1M_USD: dict[str, dict[str, float]] = {
    "deepseek/deepseek-v4.1-flash-1017": {"input": 0.15, "output": 0.40},
    "models/gemini-4-hydrogen": {"input": 0.50, "output": 3.00},
    "models/gemini-4-neon": {"input": 2.00, "output": 12.00},
}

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
    """Estimated USD cost of one call; ``0.0`` for models without pricing."""

    pricing = MODEL_PRICING_PER_1M_USD.get(str(model_id or "").strip())
    if not pricing:
        return 0.0
    prompt = max(int(prompt_tokens or 0), 0)
    completion = max(int(candidates_tokens or 0), 0) + max(int(thoughts_tokens or 0), 0)
    cost = (prompt / 1_000_000.0) * float(pricing.get("input", 0.0)) + (
        completion / 1_000_000.0
    ) * float(pricing.get("output", 0.0))
    return round(cost, 6)


def _empty_tokens() -> dict[str, int]:
    return {"prompt_tokens": 0, "candidates_tokens": 0, "thoughts_tokens": 0}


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
) -> tuple[dict[str, Any] | None, dict[str, int], str | None]:
    """One OpenRouter chat-completions call returning ``(obj, tokens, error)``."""

    tokens = _empty_tokens()
    if not api_key:
        return None, tokens, "missing_api_key"

    payload: dict[str, Any] = {
        "model": str(model_id or DEFAULT_OPENROUTER_MODEL_ID),
        "messages": [
            {"role": "system", "content": str(system_prompt or "")},
            {"role": "user", "content": str(user_content or "")},
        ],
        "temperature": float(temperature),
        "max_tokens": int(max_tokens),
        "response_format": {"type": "json_object"},
    }
    if reasoning_effort:
        payload["reasoning"] = {"effort": str(reasoning_effort)}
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
    model_id: str = GEMINI_HYDROGEN_MODEL_ID,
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

    model_path = str(model_id or GEMINI_HYDROGEN_MODEL_ID).strip()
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
