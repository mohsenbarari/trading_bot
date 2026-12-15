#!/usr/bin/env python3
"""Read-only equal-scenario OpenRouter 4-arm benchmark across all 5 LLM sections.

Compares:
1. ``deepseek/deepseek-v4.1-flash-1214`` with ``reasoning_effort="low"``
2. ``deepseek/deepseek-v4.1-flash-1214`` with ``reasoning_effort="none"`` (disabled)
3. ``openai/gpt-6-luna`` with ``reasoning_effort="low"``
4. ``anthropic/claude-haiku-5.5`` with ``reasoning_effort="low"``

Strictly read-only against production SQLite stores and JSON snapshots.
Pure Python stdlib (imports under ``/usr/bin/python3``).
"""

from __future__ import annotations

import argparse
from contextlib import ExitStack
from datetime import datetime, timezone
import json
from pathlib import Path
import sqlite3
import sys
import time
from typing import Any, Mapping
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.market_intelligence import (  # noqa: E402
    llm_router,
    news_intel,
    shadow_bubble_herat_predictor,
    xau_cloud_strategist,
)
from core.market_intelligence.llm_router import (  # noqa: E402
    DEFAULT_NEWS_ENV_PATH,
    OPENROUTER_CLAUDE_HAIKU_MODEL_ID,
    OPENROUTER_DEEPSEEK_MODEL_ID,
    OPENROUTER_GPT_LUNA_MODEL_ID,
    call_openrouter_json,
    estimate_call_cost_usd,
    load_openrouter_api_key,
)
from core.market_intelligence.news_intel import (  # noqa: E402
    DEFAULT_NEWS_DB,
    DEFAULT_POD_OUTPUT_DIR,
    _call_deepseek_news_batch,
    should_escalate_cluster_to_gemini,
)
from core.market_intelligence.pod_orchestrator import (  # noqa: E402
    brain_committee,
    central_layer2,
)
from core.market_intelligence.shadow_bubble_herat_predictor import (  # noqa: E402
    _call_challenger,
    build_market_context,
    verify_shadow_bubble_prediction,
)
from core.market_intelligence.xau_cloud_strategist import (  # noqa: E402
    _call_xau_second_opinion,
)

BENCHMARK_ARMS: tuple[tuple[str, str, str], ...] = (
    ("deepseek-v4.1-flash-1214 [reasoning=low]", OPENROUTER_DEEPSEEK_MODEL_ID, "low"),
    ("deepseek-v4.1-flash-1214 [reasoning=off]", OPENROUTER_DEEPSEEK_MODEL_ID, "none"),
    ("openai/gpt-6-luna [reasoning=low]", OPENROUTER_GPT_LUNA_MODEL_ID, "low"),
    ("anthropic/claude-haiku-5.5 [reasoning=low]", OPENROUTER_CLAUDE_HAIKU_MODEL_ID, "low"),
)
DEFAULT_BENCH_DIR = DEFAULT_POD_OUTPUT_DIR / "benchmarks"


def _read_json(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def _tokens_and_cost(
    model_id: str, tokens: Mapping[str, Any] | None
) -> tuple[dict[str, Any], float]:
    tmap = dict(tokens) if isinstance(tokens, Mapping) else {}
    pt = int(tmap.get("prompt_tokens") or 0)
    ct = int(tmap.get("candidates_tokens") or 0)
    tt = int(tmap.get("thoughts_tokens") or 0)
    billed = tmap.get("billed_cost_usd")
    if isinstance(billed, (int, float)) and not isinstance(billed, bool):
        cost = float(billed)
    else:
        cost = estimate_call_cost_usd(
            model_id, prompt_tokens=pt, candidates_tokens=ct, thoughts_tokens=tt
        )
    return {
        "prompt_tokens": pt,
        "candidates_tokens": ct,
        "thoughts_tokens": tt,
        "billed_cost_usd": billed if isinstance(billed, (int, float)) else None,
        "cost_usd": round(cost, 6),
    }, float(cost)


def _load_news_clusters_readonly(
    news_db_path: Path, limit: int = 6
) -> list[dict[str, Any]]:
    conn = sqlite3.connect(f"file:{news_db_path}?mode=ro", uri=True, timeout=10.0)
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute(
            """
            SELECT c.cluster_id, c.domain, c.canonical_title, c.canonical_body,
                   c.published_epoch, c.max_reliability, c.max_relevance,
                   c.is_bazaar_policy, c.mention_count,
                   a.relevance AS ref_relevance,
                   a.xau_direction AS ref_xau_direction,
                   a.iran_fx_direction AS ref_iran_fx_direction,
                   a.abshodeh_direction AS ref_abshodeh_direction,
                   a.impact_magnitude AS ref_impact_magnitude,
                   a.confidence AS ref_confidence,
                   a.escalation_level AS ref_escalation_level,
                   a.telegram_worthy AS ref_telegram_worthy
            FROM news_clusters c
            JOIN news_analyses a ON a.cluster_id = c.cluster_id
            WHERE a.analysis_id = (
                SELECT MAX(a2.analysis_id)
                FROM news_analyses a2
                WHERE a2.cluster_id = c.cluster_id
                  AND a2.model_id LIKE 'models/gemini-%'
            )
            ORDER BY
                CASE WHEN a.relevance IN ('HIGH', 'MEDIUM') THEN 0 ELSE 1 END,
                c.published_epoch DESC
            LIMIT ?
            """,
            (int(limit),),
        ).fetchall()
        out: list[dict[str, Any]] = []
        for row in rows:
            item = dict(row)
            item["cluster_text"] = item.get("canonical_body") or item.get(
                "canonical_title"
            )
            item["title"] = item.get("canonical_title") or ""
            item["body"] = item.get("canonical_body") or ""
            item["ref_should_escalate"] = bool(
                should_escalate_cluster_to_gemini(
                    item,
                    {
                        "relevance": item["ref_relevance"],
                        "impact_magnitude": item["ref_impact_magnitude"],
                        "confidence": item["ref_confidence"],
                        "escalation_level": item["ref_escalation_level"],
                        "telegram_worthy": item["ref_telegram_worthy"],
                    },
                )
            )
            out.append(item)
        return out
    finally:
        conn.close()


def _load_latest_xau_case(news_db_path: Path) -> tuple[dict[str, Any], dict[str, Any]]:
    conn = sqlite3.connect(f"file:{news_db_path}?mode=ro", uri=True, timeout=10.0)
    conn.row_factory = sqlite3.Row
    try:
        row = conn.execute(
            "SELECT * FROM xau_strategist_analyses ORDER BY ts_epoch DESC LIMIT 1"
        ).fetchone()
        if row is None:
            raise RuntimeError("No xau_strategist_analyses rows found")
        d = dict(row)
        ctx = json.loads(d["context_json"]) if d.get("context_json") else {}
        verdict = {
            "bias_60m": d.get("bias_60m"),
            "bias_240m": d.get("bias_240m"),
            "bias_24h": d.get("bias_24h"),
            "expected_move_bps_60m": d.get("expected_move_bps_60m"),
            "expected_move_bps_240m": d.get("expected_move_bps_240m"),
            "confidence": d.get("confidence"),
            "volatility_risk": d.get("volatility_risk"),
            "priced_in_verdict": d.get("priced_in_verdict"),
            "headline_fa": d.get("headline_fa"),
            "reasoning_fa": d.get("reasoning_fa"),
        }
        return ctx, verdict
    finally:
        conn.close()


def _bench_news_tier1(
    *, arm_label: str, model_id: str, api_key: str, clusters: list[dict[str, Any]]
) -> dict[str, Any]:
    started = time.monotonic()
    items, tokens, err = _call_deepseek_news_batch(
        clusters, api_key=api_key, model_id=model_id, timeout_sec=60
    )
    latency_ms = int((time.monotonic() - started) * 1000)
    tok_info, _cost = _tokens_and_cost(model_id, tokens)

    ref_by_id = {int(c["cluster_id"]): c for c in clusters}
    matched = 0
    rel_agree = 0
    xau_agree = 0
    fx_agree = 0
    esc_agree = 0
    for item in items:
        try:
            cid = int(item.get("cluster_id") or 0)
        except (TypeError, ValueError):
            continue
        ref = ref_by_id.get(cid)
        if not ref:
            continue
        matched += 1
        if str(item.get("relevance") or "").strip().upper() == str(
            ref["ref_relevance"] or ""
        ).strip().upper():
            rel_agree += 1
        if str(item.get("xau_direction") or "").strip().upper() == str(
            ref["ref_xau_direction"] or ""
        ).strip().upper():
            xau_agree += 1
        if str(item.get("iran_fx_direction") or "").strip().upper() == str(
            ref["ref_iran_fx_direction"] or ""
        ).strip().upper():
            fx_agree += 1
        esc = bool(should_escalate_cluster_to_gemini(ref, item))
        if esc == bool(ref["ref_should_escalate"]):
            esc_agree += 1

    n_total = len(clusters)
    passed = err is None and matched == n_total
    return {
        "arm_label": arm_label,
        "section": "news_tier1",
        "model_id": model_id,
        "passed": passed,
        "error": err,
        "latency_ms": latency_ms,
        **tok_info,
        "n_clusters": n_total,
        "matched_items": matched,
        "relevance_agree": rel_agree,
        "xau_dir_agree": xau_agree,
        "iran_fx_dir_agree": fx_agree,
        "escalation_agree": esc_agree,
    }


def _bench_layer2(
    *, arm_label: str, model_id: str, api_key: str, scenarios_latest: Mapping[str, Any]
) -> dict[str, Any]:
    ai_prompt_payload = scenarios_latest.get("ai_prompt_payload") or {}
    started = time.monotonic()
    res = central_layer2.request_cloud_ai_analysis(
        ai_prompt_payload,
        scenarios_latest,
        provider="openrouter",
        api_key=api_key,
        model_id=model_id,
        timeout_sec=60,
    )
    latency_ms = int((time.monotonic() - started) * 1000)
    usage = res.get("usage") or {}
    tok_info, _cost = _tokens_and_cost(model_id, usage)
    narrative = res.get("narrative") if isinstance(res.get("narrative"), Mapping) else {}
    return {
        "arm_label": arm_label,
        "section": "central_layer2",
        "model_id": model_id,
        "passed": bool(res.get("ai_verified")),
        "ai_mode": res.get("ai_mode"),
        "rejection_reasons": list(res.get("rejection_reasons") or []),
        "error": res.get("cloud_error"),
        "latency_ms": latency_ms,
        **tok_info,
        "headline_fa": str(narrative.get("headline_fa") or res.get("headline_fa") or "")[:140],
        "conflict_diagnosis_fa": str(
            narrative.get("conflict_diagnosis_fa") or res.get("conflict_diagnosis_fa") or ""
        )[:140],
    }


def _bench_shadow_challenger(
    *,
    arm_label: str,
    model_id: str,
    api_key: str,
    market: Mapping[str, Any],
    blind: bool,
) -> dict[str, Any]:
    section = "shadow_challenger_blind" if blind else "shadow_challenger_anchored"
    decoded, tokens, err, latency_ms = _call_challenger(
        market, api_key=api_key, model_id=model_id, timeout_sec=60, blind=blind
    )
    tok_info, _cost = _tokens_and_cost(model_id, tokens)
    ok = False
    reasons: list[str] = []
    meta: dict[str, Any] = {}
    if err is None and isinstance(decoded, Mapping):
        ok, reasons, meta = verify_shadow_bubble_prediction(decoded, market)
    elif err is None:
        err = "invalid_json_payload"
    return {
        "arm_label": arm_label,
        "section": section,
        "model_id": model_id,
        "passed": bool(err is None and ok),
        "error": err,
        "rejection_reasons": reasons,
        "latency_ms": latency_ms,
        **tok_info,
        "parity_mismatch_bps_60m": meta.get("parity_mismatch_bps_60m"),
        "parity_mismatch_bps_240m": meta.get("parity_mismatch_bps_240m"),
        "bubble_delta_bps_60m": (decoded or {}).get("bubble_delta_bps_60m") if isinstance(decoded, Mapping) else None,
        "herat_delta_toman_60m": (decoded or {}).get("herat_delta_toman_60m") if isinstance(decoded, Mapping) else None,
        "final_abshodeh_delta_toman_60m": (decoded or {}).get("final_abshodeh_delta_toman_60m") if isinstance(decoded, Mapping) else None,
        "bubble_delta_bps_240m": (decoded or {}).get("bubble_delta_bps_240m") if isinstance(decoded, Mapping) else None,
        "herat_delta_toman_240m": (decoded or {}).get("herat_delta_toman_240m") if isinstance(decoded, Mapping) else None,
        "final_abshodeh_delta_toman_240m": (decoded or {}).get("final_abshodeh_delta_toman_240m") if isinstance(decoded, Mapping) else None,
        "confidence_60m": (decoded or {}).get("confidence_60m") if isinstance(decoded, Mapping) else None,
        "confidence_240m": (decoded or {}).get("confidence_240m") if isinstance(decoded, Mapping) else None,
    }


def _bench_xau_second_opinion(
    *,
    arm_label: str,
    model_id: str,
    api_key: str,
    context_payload: Mapping[str, Any],
    neon_verdict: Mapping[str, Any],
) -> dict[str, Any]:
    started = time.monotonic()
    verdict, tokens, err = _call_xau_second_opinion(
        context_payload,
        neon_verdict,
        api_key=api_key,
        model_id=model_id,
        timeout_sec=60,
    )
    latency_ms = int((time.monotonic() - started) * 1000)
    tok_info, _cost = _tokens_and_cost(model_id, tokens)
    ok = err is None and isinstance(verdict, Mapping)
    v = dict(verdict) if isinstance(verdict, Mapping) else {}
    return {
        "arm_label": arm_label,
        "section": "xau_second_opinion",
        "model_id": model_id,
        "passed": ok,
        "error": err,
        "latency_ms": latency_ms,
        **tok_info,
        "agreement_state": v.get("agreement_state"),
        "second_bias_60m": v.get("second_bias_60m"),
        "second_bias_240m": v.get("second_bias_240m"),
        "second_expected_move_bps_60m": v.get("second_expected_move_bps_60m"),
        "second_expected_move_bps_240m": v.get("second_expected_move_bps_240m"),
        "second_confidence": v.get("second_confidence"),
        "conflict_note_fa": str(v.get("conflict_note_fa") or "")[:140],
    }


def _bench_brain_committee_role(
    *,
    arm_label: str,
    role_label: str,
    system_prompt: str,
    user_content: str,
    required_keys: tuple[str, ...],
    model_id: str,
    api_key: str,
    priors: Mapping[str, Any],
    reasoning_effort: str,
) -> dict[str, Any]:
    started = time.monotonic()
    decoded, tokens, err = call_openrouter_json(
        system_prompt=system_prompt,
        user_content=user_content,
        api_key=api_key,
        model_id=model_id,
        temperature=0.15,
        max_tokens=2400,
        timeout_sec=60,
        reasoning_effort=reasoning_effort,
    )
    latency_ms = int((time.monotonic() - started) * 1000)
    tok_info, _cost = _tokens_and_cost(model_id, tokens)
    ok = err is None and isinstance(decoded, Mapping)
    missing = (
        [k for k in required_keys if k not in decoded]
        if isinstance(decoded, Mapping)
        else list(required_keys)
    )
    shifts = (
        brain_committee._agent_shifts(decoded, priors)
        if isinstance(decoded, Mapping)
        else {}
    )
    d = dict(decoded) if isinstance(decoded, Mapping) else {}
    return {
        "arm_label": arm_label,
        "section": role_label,
        "model_id": model_id,
        "passed": bool(ok and not missing),
        "error": err,
        "missing_keys": missing,
        "latency_ms": latency_ms,
        **tok_info,
        "clamped_shifts_bps": shifts,
        "confidence": d.get("confidence"),
        "trap_flags": d.get("trap_flags"),
        "trap_risk_score": d.get("trap_risk_score"),
        "abstain_vote": d.get("abstain_vote"),
        "catalyst_seen": d.get("catalyst_seen"),
    }


def _format_markdown(report: Mapping[str, Any]) -> str:
    lines = [
        "# OpenRouter Equal-Scenario 4-Arm Benchmark",
        "",
        f"- **Generated UTC:** `{report['generated_utc']}`",
        "",
        "## Arm Rollup",
        "",
        "| Arm | Sections Passed | Total Latency (ms) | Prompt Tokens | Completion Tokens | Reasoning Tokens | Total Cost (USD) |",
        "| :--- | :---: | :---: | :---: | :---: | :---: | :---: |",
    ]
    for arm_label, s in report["summary_by_arm"].items():
        lines.append(
            f"| `{arm_label}` | {s['sections_passed']}/{s['sections_total']} | "
            f"{s['total_latency_ms']} | {s['prompt_tokens']} | {s['candidates_tokens']} | "
            f"{s['thoughts_tokens']} | ${s['total_cost_usd']:.6f} |"
        )
    lines.extend(["", "## Per-Section Results", ""])
    lines.extend(
        [
            "| Section | Arm | Pass | Latency (ms) | Tokens (P/C/R) | Cost (USD) | Details |",
            "| :--- | :--- | :---: | :---: | :---: | :---: | :--- |",
        ]
    )
    for row in report["results"]:
        sec = row["section"]
        arm = row["arm_label"]
        ok = "PASS" if row["passed"] else f"FAIL ({row.get('error') or row.get('rejection_reasons') or row.get('missing_keys')})"
        tok = f"{row['prompt_tokens']}/{row['candidates_tokens']}/{row['thoughts_tokens']}"
        detail_parts = []
        if sec == "news_tier1":
            detail_parts.append(
                f"matched={row['matched_items']}/{row['n_clusters']}, rel={row['relevance_agree']}, xau={row['xau_dir_agree']}, fx={row['iran_fx_dir_agree']}, esc={row['escalation_agree']}"
            )
        elif sec == "central_layer2":
            detail_parts.append(f"mode={row.get('ai_mode')}, rej={len(row.get('rejection_reasons') or [])}")
        elif "shadow_challenger" in sec:
            detail_parts.append(
                f"pm60={row.get('parity_mismatch_bps_60m')}bps, b60={row.get('bubble_delta_bps_60m')}bps, a60={row.get('final_abshodeh_delta_toman_60m')}"
            )
        elif sec == "xau_second_opinion":
            detail_parts.append(
                f"agree={row.get('agreement_state')}, b60={row.get('second_bias_60m')}, b240={row.get('second_bias_240m')}, conf={row.get('second_confidence')}"
            )
        else:
            detail_parts.append(f"shifts={row.get('clamped_shifts_bps')}")
        lines.append(
            f"| `{sec}` | `{arm}` | {ok} | {row['latency_ms']} | {tok} | ${row['cost_usd']:.6f} | {'; '.join(detail_parts)} |"
        )
    return "\n".join(lines) + "\n"


def _make_reasoning_wrapper(effort: str):
    def _wrapped(**kwargs):
        patched = dict(kwargs)
        patched["reasoning_effort"] = effort
        return call_openrouter_json(**patched)
    return _wrapped


def run_benchmark(
    *,
    pod_dir: Path = DEFAULT_POD_OUTPUT_DIR,
    news_db_path: Path = DEFAULT_NEWS_DB,
    env_path: Path = DEFAULT_NEWS_ENV_PATH,
    out_dir: Path = DEFAULT_BENCH_DIR,
) -> dict[str, Any]:
    api_key = str(load_openrouter_api_key(env_path) or "").strip()
    if not api_key:
        raise RuntimeError(f"Missing OPENROUTER_API_KEY in env or {env_path}")

    scenarios_latest = _read_json(pod_dir / "scenarios_latest.json")
    pod_bus_latest = _read_json(pod_dir / "pod_bus_latest.json")
    macro_latest = _read_json(pod_dir / "macro_calendar_latest.json")
    master_4a = _read_json(pod_dir / "master_brain_4a_latest.json")
    desk_xau = _read_json(pod_dir / "desk_xau_latest.json")
    desk_herat = _read_json(pod_dir / "desk_herat_latest.json")
    desk_bubble = _read_json(pod_dir / "desk_bubble_latest.json")

    tick_epoch = int(master_4a.get("tick_epoch") or scenarios_latest.get("tick_epoch") or time.time())
    news_clusters = _load_news_clusters_readonly(news_db_path, limit=6)
    xau_ctx, xau_neon = _load_latest_xau_case(news_db_path)
    shadow_market = build_market_context(
        scenarios_latest,
        as_of_epoch=int(scenarios_latest.get("tick_epoch") or tick_epoch),
    )

    signals = pod_bus_latest.get("signals") or {}
    priors = brain_committee.resolve_brain_committee_priors(None)
    macro_ctx = {
        "equity_regime_tag": desk_xau.get("equity_regime_tag") or "",
        "shield_by_horizon": macro_latest.get("horizon_shields") or {},
        "upcoming_events": macro_latest.get("next_red_tier1") or [],
    }

    blind_sys, blind_user, blind_audit = brain_committee.build_haiku_blind_prompt(
        scenarios_latest,
        signals,
        macro_ctx,
        master_4a,
        desk_bubble,
        priors=priors,
        now_epoch=tick_epoch,
    )
    luna_sys, luna_user = brain_committee.build_luna_prompt(
        scenarios_latest,
        signals,
        macro_ctx,
        master_4a,
        desk_xau,
        desk_herat,
        desk_bubble,
        priors=priors,
        now_epoch=tick_epoch,
    )
    critic_sys, critic_user = brain_committee.build_haiku_critic_prompt(
        scenarios_latest,
        signals,
        macro_ctx,
        master_4a,
        {"shift_bps_30m": 0.0, "shift_bps_60m": 0.0, "shift_bps_240m": 0.0, "catalyst_seen": False, "catalyst_summary_fa": ""},
        {"shift_bps_30m": 0.0, "shift_bps_60m": 0.0, "shift_bps_240m": 0.0, "key_drivers_fa": ""},
        xau_synthesis=desk_xau,
        herat_synthesis=desk_herat,
        bubble_synthesis=desk_bubble,
        priors=priors,
        now_epoch=tick_epoch,
    )

    results: list[dict[str, Any]] = []
    for arm_label, model_id, effort in BENCHMARK_ARMS:
        wrapper = _make_reasoning_wrapper(effort)
        with ExitStack() as stack:
            for mod in (llm_router, news_intel, central_layer2, shadow_bubble_herat_predictor, xau_cloud_strategist):
                stack.enter_context(mock.patch.object(mod, "call_openrouter_json", wrapper))
            results.append(
                _bench_news_tier1(arm_label=arm_label, model_id=model_id, api_key=api_key, clusters=news_clusters)
            )
            results.append(
                _bench_layer2(arm_label=arm_label, model_id=model_id, api_key=api_key, scenarios_latest=scenarios_latest)
            )
            results.append(
                _bench_shadow_challenger(
                    arm_label=arm_label,
                    model_id=model_id,
                    api_key=api_key,
                    market=shadow_market,
                    blind=False,
                )
            )
            results.append(
                _bench_shadow_challenger(
                    arm_label=arm_label,
                    model_id=model_id,
                    api_key=api_key,
                    market=shadow_market,
                    blind=True,
                )
            )
            results.append(
                _bench_xau_second_opinion(
                    arm_label=arm_label,
                    model_id=model_id,
                    api_key=api_key,
                    context_payload=xau_ctx,
                    neon_verdict=xau_neon,
                )
            )
            results.append(
                _bench_brain_committee_role(
                    arm_label=arm_label,
                    role_label="brain_4b_blind",
                    system_prompt=blind_sys,
                    user_content=blind_user,
                    required_keys=("shift_bps_30m", "shift_bps_60m", "shift_bps_240m", "confidence", "key_drivers_fa", "invalidation_fa"),
                    model_id=model_id,
                    api_key=api_key,
                    priors=priors,
                    reasoning_effort=effort,
                )
            )
            results.append(
                _bench_brain_committee_role(
                    arm_label=arm_label,
                    role_label="brain_4b_luna",
                    system_prompt=luna_sys,
                    user_content=luna_user,
                    required_keys=("shift_bps_30m", "shift_bps_60m", "shift_bps_240m", "confidence", "catalyst_seen", "catalyst_summary_fa", "request_escalation"),
                    model_id=model_id,
                    api_key=api_key,
                    priors=priors,
                    reasoning_effort=effort,
                )
            )
            results.append(
                _bench_brain_committee_role(
                    arm_label=arm_label,
                    role_label="brain_4b_critic",
                    system_prompt=critic_sys,
                    user_content=critic_user,
                    required_keys=("trap_flags", "trap_risk_score", "abstain_vote", "shift_bps_30m", "shift_bps_60m", "shift_bps_240m", "critique_fa"),
                    model_id=model_id,
                    api_key=api_key,
                    priors=priors,
                    reasoning_effort=effort,
                )
            )

    summary_by_arm: dict[str, dict[str, Any]] = {}
    for arm_label, model_id, effort in BENCHMARK_ARMS:
        a_rows = [r for r in results if r["arm_label"] == arm_label]
        summary_by_arm[arm_label] = {
            "model_id": model_id,
            "reasoning_effort": effort,
            "sections_passed": sum(1 for r in a_rows if r["passed"]),
            "sections_total": len(a_rows),
            "total_latency_ms": sum(int(r["latency_ms"]) for r in a_rows),
            "prompt_tokens": sum(int(r["prompt_tokens"]) for r in a_rows),
            "candidates_tokens": sum(int(r["candidates_tokens"]) for r in a_rows),
            "thoughts_tokens": sum(int(r["thoughts_tokens"]) for r in a_rows),
            "total_cost_usd": round(sum(float(r["cost_usd"]) for r in a_rows), 6),
        }

    report = {
        "generated_utc": datetime.now(tz=timezone.utc).replace(microsecond=0).isoformat(),
        "arms": [a[0] for a in BENCHMARK_ARMS],
        "blind_wall_verified": bool(blind_audit.get("blind_wall_verified")),
        "tick_epoch": tick_epoch,
        "news_cluster_ids": [int(c["cluster_id"]) for c in news_clusters],
        "summary_by_arm": summary_by_arm,
        "results": results,
    }
    out_dir.mkdir(parents=True, exist_ok=True)
    json_path = out_dir / "deepseek_v41_flash_1214_benchmark.json"
    md_path = out_dir / "deepseek_v41_flash_1214_benchmark.md"
    json_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    md_path.write_text(_format_markdown(report), encoding="utf-8")
    print(f"WROTE {json_path}")
    print(f"WROTE {md_path}")
    print(json.dumps(summary_by_arm, indent=2))
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Read-only equal-scenario OpenRouter 4-arm benchmark")
    parser.add_argument("--pod-dir", type=Path, default=DEFAULT_POD_OUTPUT_DIR)
    parser.add_argument("--news-db", type=Path, default=DEFAULT_NEWS_DB)
    parser.add_argument("--env-path", type=Path, default=DEFAULT_NEWS_ENV_PATH)
    parser.add_argument("--out-dir", type=Path, default=DEFAULT_BENCH_DIR)
    args = parser.parse_args(argv)
    run_benchmark(
        pod_dir=args.pod_dir,
        news_db_path=args.news_db,
        env_path=args.env_path,
        out_dir=args.out_dir,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
