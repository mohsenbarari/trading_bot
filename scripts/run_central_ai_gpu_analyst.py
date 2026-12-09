#!/usr/bin/env python3
"""Standalone local-GPU Layer-2 analyst (runs on ``local-gpu``).

Zero repository imports on purpose: this file is ``scp``-copied to
``local-gpu:~/gpu-lab/repo/scripts/`` and executed with
``~/gpu-lab/gpu-venv/bin/python``. It only ever reads the compact
``ai_prompt_payload`` JSON from stdin (or ``--input-json``) and prints one
verified-shape JSON object to stdout.

Examples::

    echo '<ai_prompt_payload json>' | python run_central_ai_gpu_analyst.py --stdin
    python run_central_ai_gpu_analyst.py --input-json payload.json
    python run_central_ai_gpu_analyst.py --dry-run-prompt --input-json payload.json
    python run_central_ai_gpu_analyst.py --warmup-download
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from typing import Any, Callable

os.environ.setdefault("TORCH_COMPILE_DISABLE", "1")
os.environ.setdefault("TORCHDYNAMO_DISABLE", "1")
os.environ.setdefault("TORCHINDUCTOR_COMPILE_THREADS", "1")
os.environ.setdefault("TOKENIZERS_PARALLELISM", "false")

DEFAULT_MODEL_ID = "Qwen/Qwen3-4B-Instruct-2507"
DEFAULT_MAX_NEW_TOKENS = 900

SYSTEM_PROMPT = """تو «تحلیل‌گر ارشد بازار طلای آبشده ایران، دلار هرات و اونس جهانی» هستی.
وظیفهٔ تو تبدیل خلاصهٔ عددی هر تیک به یک تحلیل فارسی روان، دقیق، طبیعی و کاربردی برای معامله‌گر طلاست.

قوانین سخت و غیرقابل‌عبور:
1) هیچ قیمت، درصد یا عدد جدیدی نساز. هر عددی که در متن می‌آوری باید عیناً از اعداد دادهٔ کاربر باشد.
2) هیچ فیلدی را خالی نگذار؛ هیچ جمله‌ای را بین افق‌های مختلف کپی یا تکرار نکن.
3) فارسی طبیعی، ساده و حرفه‌ای بنویس (حداقل ۶ کاراکتر و هر فیلد یک جملهٔ خیلی کوتاه و فشرده، حدود ۸ تا ۱۴ کلمه).
4) تحلیل هر افق («30m»، «60m» و «240m») باید دقیقاً متناسب با وضعیت همان افق و رأی پادهایش باشد.
5) خروجی فقط و فقط یک آبجکت JSON معتبر باشد که با {"headline_fa": شروع شود؛ بدون متن اضافی و بدون بلوک کد.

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

_CONFLICT_FA = {
    "ALIGNED_BULL": "هم‌سویی صعودی حباب و دلار/اونس",
    "ALIGNED_BEAR": "هم‌سویی نزولی حباب و دلار/اونس",
    "DIVERGENCE_BUBBLE_UP_DOLLAR_DOWN": "واگرایی: حباب صعودی، دلار/اونس نزولی",
    "DIVERGENCE_BUBBLE_DOWN_DOLLAR_UP": "واگرایی: حباب نزولی، دلار/اونس صعودی",
    "NEUTRAL_RANGE": "رنج خنثی بدون فشار ساختاری",
}

_POD_FA = {
    "market_regime_pod": "پاد رژیم بازار",
    "offer_microstructure_pod": "پاد ریزساختار آفر",
    "regime_time_pod": "پاد رژیم و زمان تهران",
    "cross_asset_leadlag_pod": "پاد هم‌سویی بین‌بازاری",
    "bubble_pod": "پاد حباب",
    "herat_pod": "پاد هرات",
    "structure_global_pod": "پاد ساختار و جهانی",
    "price_anchor_pod": "پاد لنگر قیمت",
    "xau_cloud_news_pod": "پاد اخبار اونس (رزرو)",
    "global_macro_news_pod": "پاد اخبار جهانی (فاز ۴)",
    "iran_news_pod": "پاد اخبار ایران (فاز ۴)",
    "orderflow_rent_pod": "پاد آفر و رانت",
}

_DIR_FA = {
    "UP": "صعودی",
    "DOWN": "نزولی",
    "FLAT": "خنثی",
    "RANGE": "رنج",
}


def _fmt_num(value: Any, decimals: int = 0) -> str:
    try:
        num = float(value)
    except (TypeError, ValueError):
        return "نامشخص"
    if decimals <= 0:
        return f"{num:,.0f}"
    return f"{num:,.{decimals}f}"


def _text(value: Any) -> str:
    if value is None:
        return ""
    return str(value).strip()


def _as_float(value: Any) -> float | None:
    if isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if number != number or number in (float("inf"), float("-inf")):
        return None
    return number


def _clean_weights(raw: Any) -> dict[str, float]:
    """Sanitize a ``pod_name -> weight`` mapping into plain floats."""

    if not isinstance(raw, dict):
        return {}
    out: dict[str, float] = {}
    for key, value in raw.items():
        name = _text(key)
        weight = _as_float(value)
        if name and weight is not None:
            out[name] = weight
    return out


def _clean_titles(raw: Any) -> list[str]:
    if not isinstance(raw, (list, tuple)):
        return []
    titles: list[str] = []
    for item in raw:
        if isinstance(item, dict):
            title = _text(item.get("title_fa") or item.get("code") or item.get("name"))
        else:
            title = _text(item)
        if title and title not in titles:
            titles.append(title)
    return titles


def _weights_by_horizon(
    data: dict[str, Any], layer1: dict[str, Any]
) -> dict[str, dict[str, float]]:
    """Normalize ``learned_pod_weights`` (global or per horizon) for the prompt."""

    out: dict[str, dict[str, float]] = {}
    raw = data.get("learned_pod_weights")
    if isinstance(raw, dict):
        flat = _clean_weights({k: v for k, v in raw.items() if not isinstance(v, dict)})
        if flat:
            out["global"] = flat
        for key, value in raw.items():
            if not isinstance(value, dict):
                continue
            horizon = _text(key)
            cleaned = _clean_weights(value)
            if horizon and cleaned:
                out[horizon] = cleaned
    for horizon, block in layer1.items():
        if not isinstance(block, dict) or horizon in out:
            continue
        cleaned = _clean_weights(block.get("learned_pod_weights"))
        if cleaned:
            out[horizon] = cleaned
    return out


def _format_weight_lines(weights: dict[str, dict[str, float]]) -> list[str]:
    """Top-3 learned meta weights per horizon as a compact Persian line."""

    lines: list[str] = []
    for horizon in ("30m", "60m", "240m", "global"):
        horizon_weights = weights.get(horizon)
        if not horizon_weights:
            continue
        top = sorted(horizon_weights.items(), key=lambda item: -item[1])[:3]
        parts = [
            f"{_POD_FA.get(name, name)} {value * 100.0:.1f}٪"
            for name, value in top
        ]
        lines.append(f"  * وزن‌های روتر متا در {horizon}: " + "، ".join(parts))
    return lines


def _fmt_scenario_item(raw: Any) -> str:
    if not isinstance(raw, list) or len(raw) < 3:
        return "نامشخص"
    direction = _DIR_FA.get(str(raw[0]).upper(), str(raw[0]))
    target = _fmt_num(raw[1], 0)
    try:
        prob = f"{round(float(raw[2]) * 100)}٪"
    except (TypeError, ValueError):
        prob = "نامشخص"
    return f"{direction} تا {target} تومان (احتمال {prob})"


def build_user_prompt(payload: dict[str, Any]) -> str:
    """Persian-translated summary + exact numbers the model may quote."""

    data = dict(payload or {})
    market = data.get("market") if isinstance(data.get("market"), dict) else {}
    pods = data.get("pods") if isinstance(data.get("pods"), list) else []
    layer1 = data.get("layer1") if isinstance(data.get("layer1"), dict) else {}
    health = data.get("health") if isinstance(data.get("health"), dict) else {}

    tick = data.get("tick", "")
    lines = [
        f"خلاصهٔ دادهٔ تیک {tick} (اعداد مجاز برای استناد):",
    ]
    if market:
        parts = []
        if "abshodeh" in market:
            parts.append(f"آبشده: {_fmt_num(market.get('abshodeh'))} تومان")
        if "parity" in market:
            parts.append(f"پریتی: {_fmt_num(market.get('parity'))} تومان")
        if "bubble_bps" in market:
            parts.append(f"حباب: {market.get('bubble_bps')} bps")
        if "herat" in market:
            parts.append(f"هرات: {_fmt_num(market.get('herat'))} تومان")
        if "xauusd" in market:
            parts.append(f"اونس: {_fmt_num(market.get('xauusd'), 1)} دلار")
        if parts:
            lines.append("- بازار: " + " | ".join(parts))

        levels = []
        if "anchor" in market:
            levels.append(f"لنگر: {_fmt_num(market.get('anchor'))}")
        if "sup" in market:
            levels.append(f"حمایت: {_fmt_num(market.get('sup'))}")
        if "res" in market:
            levels.append(f"مقاومت: {_fmt_num(market.get('res'))}")
        if "session" in market:
            levels.append(f"سشن: {market.get('session')}")
        if levels:
            lines.append("- سطوح: " + " | ".join(levels))

        patterns = market.get("patterns") or []
        if patterns:
            lines.append("- الگوهای فعال هرات: " + "؛ ".join(str(p) for p in patterns))

    regime_code = _text(data.get("market_regime")) or _text(market.get("market_regime"))
    regime_fa = _text(data.get("market_regime_fa")) or _text(
        market.get("market_regime_fa")
    )
    if regime_fa or regime_code:
        regime_line = "- رژیم فعال بازار: " + (regime_fa or regime_code)
        if regime_code and regime_fa:
            regime_line += f" ({regime_code})"
        lines.append(regime_line)

    micro_patterns = _clean_titles(data.get("active_micro_patterns"))
    if not micro_patterns:
        micro_patterns = _clean_titles(market.get("micro_patterns"))
    if micro_patterns:
        lines.append("- الگوهای خرد فعال آفر: " + "؛ ".join(micro_patterns[:4]))

    if layer1:
        lines.append("- جمع‌بندی لایه اول به تفکیک افق:")
        for horizon in ("30m", "60m", "240m"):
            block = layer1.get(horizon)
            if not isinstance(block, dict):
                continue
            c_fa = _CONFLICT_FA.get(str(block.get("c", "")), str(block.get("c", "")))
            gap = _fmt_num(block.get("g"))
            pods_h = []
            for p in pods:
                if not isinstance(p, dict) or p.get("h") != horizon:
                    continue
                p_name = _POD_FA.get(str(p.get("p", "")), str(p.get("p", "")))
                p_dir = _DIR_FA.get(str(p.get("d", "")).upper(), str(p.get("d", "")))
                pods_h.append(f"{p_name}: {p_dir} ({p.get('bps')} bps)")
            lines.append(
                f"  * افق {horizon}: وضعیت={c_fa} | فاصله دو مسیر={gap} تومان | "
                f"اصلی={_fmt_scenario_item(block.get('m'))} | "
                f"جایگزین={_fmt_scenario_item(block.get('a'))} | "
                f"ریسک={_fmt_scenario_item(block.get('r'))}"
            )
            if pods_h:
                lines.append(f"    رأی پادها در {horizon}: " + "، ".join(pods_h))

    if health:
        h_parts = [
            f"{_POD_FA.get(str(k), str(k))}={v}" for k, v in health.items()
        ]
        lines.append("- سلامت پادها: " + "، ".join(h_parts))

    weight_lines = _format_weight_lines(_weights_by_horizon(data, layer1))
    if weight_lines:
        lines.append("- وزن‌های یادگرفته‌شده روتر متا:")
        lines.extend(weight_lines)

    news_ctx = data.get("news_context")
    if isinstance(news_ctx, dict) and news_ctx:
        news_parts = []
        for pod_key, info in news_ctx.items():
            if not isinstance(info, dict):
                continue
            label = _POD_FA.get(str(pod_key), str(pod_key))
            alert_txt = " | هشدار تعطیلی بازار طلا" if info.get("bazaar_alert") else ""
            summ = _text(info.get("summary"))[:65]
            news_parts.append(f"{label} (ضریب شوک {info.get('shock', 1.0)}{alert_txt}): {summ}")
        if news_parts:
            lines.append("- ریسک خبری (فاز ۴): " + " ؛ ".join(news_parts))

    raw_for_prompt = {k: v for k, v in data.items() if k != "pod_votes"}
    compact_raw = json.dumps(raw_for_prompt, ensure_ascii=False, separators=(",", ":"))
    lines.append(f"دادهٔ خام مرجع: {compact_raw}")
    lines.append(
        'حالا فقط آبجکت JSON خروجی را با {"headline_fa": شروع کن و برگردان؛ هیچ متنی خارج از JSON ننویس.'
    )
    return "\n".join(lines)


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Standalone local-GPU Layer-2 analyst for the pod orchestrator"
    )
    parser.add_argument(
        "--stdin", action="store_true", help="read ai_prompt_payload JSON from stdin"
    )
    parser.add_argument("--input-json", default=None, help="read payload from a JSON file")
    parser.add_argument("--model-id", default=DEFAULT_MODEL_ID)
    parser.add_argument("--max-new-tokens", type=int, default=DEFAULT_MAX_NEW_TOKENS)
    parser.add_argument(
        "--dry-run-prompt",
        action="store_true",
        help="print system+user prompt and exit without CUDA/model",
    )
    parser.add_argument(
        "--warmup-download",
        action="store_true",
        help="download tokenizer + 4-bit model to the HF cache and verify CUDA",
    )
    return parser.parse_args(argv)


def load_payload(args: argparse.Namespace) -> dict[str, Any]:
    if args.stdin:
        raw = sys.stdin.read()
    elif args.input_json:
        with open(args.input_json, "r", encoding="utf-8") as handle:
            raw = handle.read()
    else:
        raise SystemExit("one of --stdin or --input-json is required")
    try:
        payload = json.loads(raw)
    except ValueError as exc:
        raise SystemExit(f"invalid JSON payload: {exc}") from exc
    if not isinstance(payload, dict):
        raise SystemExit("payload must be a JSON object")
    return payload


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


def extract_json_object(text: Any) -> dict[str, Any] | None:
    """Pull the JSON object out of noisy model output (fences, chat text)."""

    if not isinstance(text, str):
        return None
    cleaned = text.replace("```json", " ").replace("```", " ").strip()
    for candidate in (cleaned, text.strip()):
        try:
            parsed = json.loads(candidate)
        except (TypeError, ValueError):
            parsed = None
        if isinstance(parsed, dict):
            return parsed
    start = cleaned.find("{")
    candidates: list[dict[str, Any]] = []
    while start != -1:
        candidate = _extract_balanced_object(cleaned, start)
        if candidate:
            try:
                parsed = json.loads(candidate)
            except (TypeError, ValueError):
                parsed = None
            if isinstance(parsed, dict):
                if "horizons" in parsed and "headline_fa" in parsed:
                    return parsed
                candidates.append(parsed)
        start = cleaned.find("{", start + 1)
    return candidates[0] if candidates else None


def _load_pretrained(
    loader: Callable[[], Any], *, prefer_offline: bool = True
) -> Any:
    """Try the HF cache first, then fall back to an online download."""

    if prefer_offline:
        previous = os.environ.get("HF_HUB_OFFLINE")
        os.environ["HF_HUB_OFFLINE"] = "1"
        try:
            return loader()
        except OSError:
            pass
        finally:
            if previous is None:
                os.environ.pop("HF_HUB_OFFLINE", None)
            else:
                os.environ["HF_HUB_OFFLINE"] = previous
    return loader()


def load_model(
    model_id: str, *, prefer_offline: bool = True
) -> tuple[Any, Any]:
    """4-bit NF4 model + tokenizer sized for a 4 GB RTX 3050 Ti."""

    import torch
    from transformers import AutoModelForCausalLM, AutoTokenizer, BitsAndBytesConfig

    if not torch.cuda.is_available():
        raise RuntimeError("CUDA is not available on this host")

    tokenizer = _load_pretrained(
        lambda: AutoTokenizer.from_pretrained(model_id),
        prefer_offline=prefer_offline,
    )
    quantization = BitsAndBytesConfig(
        load_in_4bit=True,
        bnb_4bit_quant_type="nf4",
        bnb_4bit_use_double_quant=True,
        bnb_4bit_compute_dtype=torch.bfloat16,
    )

    def _load() -> Any:
        try:
            return AutoModelForCausalLM.from_pretrained(
                model_id,
                quantization_config=quantization,
                device_map={"": 0},
                use_kernels=False,
            )
        except TypeError:
            return AutoModelForCausalLM.from_pretrained(
                model_id,
                quantization_config=quantization,
                device_map={"": 0},
            )

    model = _load_pretrained(_load, prefer_offline=prefer_offline)
    model.eval()
    if tokenizer.pad_token_id is None and tokenizer.eos_token_id is not None:
        tokenizer.pad_token_id = tokenizer.eos_token_id
    return tokenizer, model


def init_cuda(torch_module: Any) -> None:
    """Initialise CUDA safely before any peak-VRAM measurement."""

    if not torch_module.cuda.is_available():
        return
    _ = torch_module.zeros(1, device="cuda")
    torch_module.cuda.synchronize()
    torch_module.cuda.empty_cache()
    torch_module.cuda.reset_peak_memory_stats()


def peak_vram_mib(torch_module: Any) -> float:
    if not torch_module.cuda.is_available():
        return 0.0
    try:
        return round(torch_module.cuda.max_memory_allocated() / (1024.0**2), 2)
    except (RuntimeError, AttributeError):
        return 0.0


def render_prompt(tokenizer: Any, system_prompt: str, user_prompt: str) -> str:
    """Chat template with a safe ``enable_thinking=False`` fallback."""

    messages = [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": user_prompt},
    ]
    try:
        return tokenizer.apply_chat_template(
            messages,
            tokenize=False,
            add_generation_prompt=True,
            enable_thinking=False,
        )
    except TypeError:
        return tokenizer.apply_chat_template(
            messages,
            tokenize=False,
            add_generation_prompt=True,
        )


def generate(
    model: Any,
    tokenizer: Any,
    system_prompt: str,
    user_prompt: str,
    max_new_tokens: int,
) -> str:
    """Deterministic greedy generation (no sampling, cached KV)."""

    import torch

    prompt = render_prompt(tokenizer, system_prompt, user_prompt)
    encoded = tokenizer(prompt, return_tensors="pt")
    device = next(model.parameters()).device
    inputs = {key: value.to(device) for key, value in encoded.items()}
    with torch.inference_mode():
        output = model.generate(
            **inputs,
            max_new_tokens=int(max_new_tokens),
            do_sample=False,
            use_cache=True,
            repetition_penalty=1.08,
        )
    new_tokens = output[0][inputs["input_ids"].shape[-1] :]
    return tokenizer.decode(new_tokens, skip_special_tokens=True)


def warmup_download(model_id: str) -> int:
    """Download tokenizer + 4-bit weights into the HF cache and verify CUDA."""

    try:
        import torch
    except Exception as exc:  # noqa: BLE001 - standalone worker, report and exit
        print(f"torch import failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2
    print(f"[warmup] downloading {model_id} (tokenizer + 4-bit weights)", flush=True)
    try:
        _tokenizer, model = load_model(model_id, prefer_offline=False)
        init_cuda(torch)
        cuda_ok = bool(torch.cuda.is_available())
        if cuda_ok:
            print(f"[warmup] cuda ok: {torch.cuda.get_device_name(0)}", flush=True)
        del model
        if cuda_ok:
            torch.cuda.empty_cache()
    except Exception as exc:  # noqa: BLE001 - standalone worker, report and exit
        print(f"[warmup] failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    print(
        json.dumps(
            {"status": "WARMUP_OK", "model_id": model_id, "cuda": cuda_ok},
            ensure_ascii=False,
        )
    )
    return 0


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    if args.warmup_download:
        return warmup_download(args.model_id)

    payload = load_payload(args)
    user_prompt = build_user_prompt(payload)
    if args.dry_run_prompt:
        print(
            json.dumps(
                {"system_prompt": SYSTEM_PROMPT, "user_prompt": user_prompt},
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0

    started = time.perf_counter()
    try:
        import torch  # noqa: PLC0415 - deferred so --dry-run-prompt never loads CUDA

        init_cuda(torch)
        tokenizer, model = load_model(args.model_id)
        generated = generate(
            model,
            tokenizer,
            SYSTEM_PROMPT,
            user_prompt,
            args.max_new_tokens,
        )
    except Exception as exc:  # noqa: BLE001 - nonzero exit => CPU failover
        print(
            f"gpu analysis failed: {type(exc).__name__}: {exc}",
            file=sys.stderr,
        )
        return 1

    latency_ms = round((time.perf_counter() - started) * 1000.0, 2)
    narrative = extract_json_object(generated)
    if narrative is None:
        print("gpu output did not contain a JSON object", file=sys.stderr)
        return 1
    narrative["_meta"] = {
        "model_id": args.model_id,
        "latency_ms": latency_ms,
        "peak_vram_mib": peak_vram_mib(torch),
    }
    print(json.dumps(narrative, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
