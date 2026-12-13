#!/usr/bin/env python3
"""CLI entry point for the Phase-1 modular pod orchestrator.

Examples::

    python scripts/run_pod_orchestrator.py --train-bundles
    python scripts/run_pod_orchestrator.py --tick
    python scripts/run_pod_orchestrator.py --settle-only
    python scripts/run_pod_orchestrator.py --replay-10d

Everything is fail-open: a missing pod input degrades that pod, never the run.
"""

from __future__ import annotations

import argparse
import inspect
import json
from pathlib import Path
import sys
import time
from typing import Any, Mapping

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from core.market_intelligence.llm_router import (  # noqa: E402
    DEFAULT_NEWS_ENV_PATH,
    load_gemini_api_key,
    load_openrouter_api_key,
)
from core.market_intelligence.macro_calendar_engine import (  # noqa: E402
    DEFAULT_MACRO_CALENDAR_DB,
    DEFAULT_MACRO_CALENDAR_LATEST_JSON,
    MacroCalendarStore,
    evaluate_horizon_event_shields,
)
from core.market_intelligence.pod_orchestrator.bus import (  # noqa: E402
    ScenarioLedgerStore,
    SignalBusStore,
    write_json_atomic,
)
from core.market_intelligence.pod_orchestrator.central_layer1 import (  # noqa: E402
    build_no_news_baseline_signals,
    result_to_json,
    synthesize_central_layer1,
)
from core.market_intelligence.pod_orchestrator.central_layer2 import (  # noqa: E402
    DEFAULT_GPU_MODEL_ID,
    DEFAULT_GPU_TIMEOUT_SEC,
    apply_layer2_to_scenarios,
    build_disabled_layer2_result,
    record_layer2_cloud_usage,
    request_gpu_ai_analysis,
    request_hybrid_layer2_analysis,
)
from core.market_intelligence.pod_orchestrator.central_meta_v2 import (  # noqa: E402
    load_central_meta_bundle,
)
from core.market_intelligence.pod_orchestrator.central_p2_shadow import (  # noqa: E402
    DEFAULT_P2_SHADOW_DB,
    DEFAULT_P2_SHADOW_LATEST_JSON,
    P2ShadowStore,
    build_p2_shadow_dashboard_summary,
    run_p2_shadow_cycle,
)
from core.market_intelligence.pod_orchestrator.desk_bubble import (  # noqa: E402
    DEFAULT_DESK_BUBBLE_LATEST_JSON,
    run_bubble_desk_cycle,
)
from core.market_intelligence.pod_orchestrator.desk_herat import (  # noqa: E402
    DEFAULT_DESK_HERAT_LATEST_JSON,
    run_herat_desk_cycle,
)
from core.market_intelligence.pod_orchestrator.desk_xau import (  # noqa: E402
    DEFAULT_DESK_XAU_LATEST_JSON,
    run_xau_desk_cycle,
)
from core.market_intelligence.pod_orchestrator.eval_ledger import (  # noqa: E402
    DEFAULT_V3_EVAL_LATEST_JSON,
    DEFAULT_V3_EVAL_LEDGER_DB,
    EvalLedgerStore,
    build_eval_ledger_summary,
    resolve_canonical_clocks,
    run_eval_ledger_cycle,
)
from core.market_intelligence.pod_orchestrator.master_brain import (  # noqa: E402
    DEFAULT_MASTER_BRAIN_4A_LATEST_JSON,
    run_master_brain_4a_cycle,
)
from core.market_intelligence.pod_orchestrator.brain_committee import (  # noqa: E402
    DEFAULT_BRAIN_COMMITTEE_DB,
    DEFAULT_MASTER_BRAIN_4B_LATEST_JSON,
    run_brain_committee_cycle,
)
from core.market_intelligence.pod_orchestrator.contracts import (  # noqa: E402
    DEFAULT_BUBBLE_OFFERS_PARQUET,
    DEFAULT_BUBBLE_SHADOW_LEDGER,
    DEFAULT_CENTRAL_META_BUNDLE,
    DEFAULT_HERAT_BUNDLE,
    DEFAULT_LEADLAG_BUNDLE,
    DEFAULT_NEWS_DB,
    DEFAULT_OFFER_MICRO_BUNDLE,
    DEFAULT_OHLCV_DB,
    DEFAULT_POD_OUTPUT_DIR,
    DEFAULT_REGIME_BUNDLE,
    DEFAULT_REGIME_TIME_BUNDLE,
    DEFAULT_TA_SHADOW_LEDGER,
    DEFAULT_TA_SHADOW_SNAPSHOT,
    HorizonScenarioPack,
    utc_now_iso,
)
from core.market_intelligence.pod_orchestrator.pods import (  # noqa: E402
    run_all_pods,
    train_all_v2_live_bundles,
    train_herat_v2_live_bundle,
)
from core.market_intelligence.pod_orchestrator.replay_10d import (  # noqa: E402
    run_pod_replay_10d,
)
from core.market_intelligence.pod_orchestrator.replay_multifold import (  # noqa: E402
    run_pod_replay_multifold,
)
from core.market_intelligence.shadow_bubble_herat_predictor import (  # noqa: E402
    DEFAULT_SHADOW_BUBBLE_DB,
    DEFAULT_SHADOW_BUBBLE_LATEST_JSON,
    run_shadow_bubble_herat_cycle,
)


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Modular pod orchestrator (Phase 1 CPU Layer-1 core)"
    )
    parser.add_argument("--train-bundles", action="store_true", help="train all V2 bundles")
    parser.add_argument("--tick", action="store_true", help="run all pods + Layer 1 for the current tick")
    parser.add_argument("--settle-only", action="store_true", help="settle matured scenarios and refresh scoreboard")
    parser.add_argument("--replay-10d", action="store_true", help="run the frozen 10-day OOS replay")
    parser.add_argument(
        "--replay-multifold",
        action="store_true",
        help="run the zero-leakage multi-fold 20-day suite (walk-forward + block CV)",
    )
    parser.add_argument(
        "--multifold-suite",
        choices=("both", "walk-forward", "block-cv"),
        default="both",
        help="which multi-fold suite to run with --replay-multifold",
    )
    parser.add_argument("--enable-gpu-ai", action="store_true", help="optional Layer-2 GPU narrative hook")
    parser.add_argument(
        "--layer2-mode",
        choices=("hybrid", "gpu-only", "cloud-only"),
        default="hybrid",
        help="Layer-2 backend strategy when --enable-gpu-ai is set",
    )
    parser.add_argument(
        "--env-path",
        default=str(DEFAULT_NEWS_ENV_PATH),
        help="root-only env file holding the cloud LLM API keys",
    )
    parser.add_argument("--gpu-ssh-host", default="local-gpu", help="GPU host alias for Layer 2")
    parser.add_argument("--gpu-model-id", default=DEFAULT_GPU_MODEL_ID)
    parser.add_argument("--gpu-timeout-sec", type=int, default=DEFAULT_GPU_TIMEOUT_SEC)
    parser.add_argument("--output-dir", default=str(DEFAULT_POD_OUTPUT_DIR))
    parser.add_argument("--n-jobs", type=int, default=4)
    parser.add_argument("--tick-epoch", type=int, default=None, help="override the tick epoch (research)")
    parser.add_argument("--shadow-ledger", default=str(DEFAULT_BUBBLE_SHADOW_LEDGER))
    parser.add_argument("--offers-parquet", default=str(DEFAULT_BUBBLE_OFFERS_PARQUET))
    parser.add_argument("--ta-snapshot", default=str(DEFAULT_TA_SHADOW_SNAPSHOT))
    parser.add_argument("--ta-ledger", default=str(DEFAULT_TA_SHADOW_LEDGER))
    parser.add_argument("--ohlcv-db", default=str(DEFAULT_OHLCV_DB))
    parser.add_argument("--news-db", default=str(DEFAULT_NEWS_DB))
    parser.add_argument("--snapshot", default=None, help="gpu_v3_snapshot.npz for --train-bundles")
    parser.add_argument("--bubble-parquet", default=None, help="V3 10-day predictions parquet")
    parser.add_argument("--herat-parquet", default=None, help="Herat TA V2 10-day predictions parquet")
    parser.add_argument("--cutoff-epoch", type=int, default=None, help="override the replay cutoff")
    parser.add_argument("--enable-meta-v2", action="store_true", help="apply the learned central_meta_v2 router")
    parser.add_argument("--skip-herat-bundle", action="store_true", help="skip the Herat V2 bundle")
    parser.add_argument(
        "--force-shadow-bubble",
        action="store_true",
        help="force the non-binding Shadow Bubble & Herat challenger round now",
    )
    parser.add_argument(
        "--skip-shadow-bubble",
        action="store_true",
        help="skip the non-binding Shadow Bubble & Herat challenger round",
    )
    parser.add_argument(
        "--skip-p2-shadow",
        action="store_true",
        default=False,
        help="skip the non-binding P2 structural shadow challenger",
    )
    parser.add_argument(
        "--skip-eval-ledger",
        action="store_true",
        default=False,
        help="skip the non-binding V3 unified parallel evaluation ledger",
    )
    parser.add_argument(
        "--skip-desk-xau",
        action="store_true",
        default=False,
        help="skip the Phase 1 XAU Global Desk (3 parallel XAU branches)",
    )
    parser.add_argument(
        "--skip-desk-herat",
        action="store_true",
        default=False,
        help="skip the Phase 2 Herat FX Desk (7 parallel Herat branches)",
    )
    parser.add_argument(
        "--skip-desk-bubble",
        action="store_true",
        default=False,
        help="skip the Phase 3 Bubble & Microstructure Desk (5 parallel branches)",
    )
    parser.add_argument(
        "--skip-master-brain-4a",
        action="store_true",
        default=False,
        help="skip the Phase 4A pure quant Master Brain structural core",
    )
    parser.add_argument(
        "--skip-brain-committee",
        action="store_true",
        default=False,
        help="skip the Phase 4B incremental 3-agent LLM committee",
    )
    parser.add_argument(
        "--force-brain-committee",
        action="store_true",
        default=False,
        help="force the Phase 4B committee round now (bypasses cooldown and research-tick skip)",
    )
    parser.add_argument(
        "--skip-blind-challenger",
        action="store_true",
        default=False,
        help="skip the blind independent LLM shadow challenger",
    )
    return parser.parse_args(argv)


def _try_layer2(
    result: dict[str, Any],
    *,
    gpu_ssh_host: str,
    model_id: str,
    timeout_sec: int,
    layer2_mode: str = "hybrid",
    env_path: Path | str = DEFAULT_NEWS_ENV_PATH,
    news_db_path: Path | str = DEFAULT_NEWS_DB,
) -> dict[str, Any]:
    """Optional Layer-2 narrative (cloud-first hybrid); always fail open to CPU."""

    payload = result.get("ai_prompt_payload") or {}
    snapshot = result_to_json(result)
    mode = str(layer2_mode or "hybrid").strip().lower()
    if mode not in ("hybrid", "gpu-only", "cloud-only"):
        mode = "hybrid"
    try:
        openrouter_api_key = (
            load_openrouter_api_key(env_path) if mode != "gpu-only" else ""
        )
        gemini_api_key = load_gemini_api_key(env_path) if mode != "gpu-only" else ""
        layer2 = request_hybrid_layer2_analysis(
            payload,
            snapshot,
            mode=mode,
            openrouter_api_key=openrouter_api_key,
            gemini_api_key=gemini_api_key,
            gemini_escalation_enabled=True,
            enable_local_gpu_fallback=(mode == "hybrid"),
            gpu_kwargs={
                "ssh_host": gpu_ssh_host,
                "model_id": model_id,
                "timeout_sec": timeout_sec,
            },
            news_db_path=news_db_path,
        )
        record_layer2_cloud_usage(
            news_db_path, layer2, now_epoch=int(time.time())
        )
        return layer2
    except Exception as exc:  # noqa: BLE001 - Layer 2 must never break a tick
        return {
            "ai_mode": "CPU_ONLY_OFFLINE",
            "ai_verified": False,
            "ai_model": str(model_id),
            "gpu_latency_ms": 0.0,
            "peak_vram_mib": 0.0,
            "rejection_reasons": [
                f"layer2 request failed: {type(exc).__name__}: {exc}"
            ],
            "narrative": None,
        }


#: Narrative-only fields that Phase 2 is allowed to add to an already-published
#: tick. Numbers (targets, bands, origins) never travel through this path.
_LAYER2_TEXT_FIELDS: tuple[str, ...] = (
    "summary_fa",
    "trader_action_fa",
    "trap_warning_fa",
    "trader_note_fa",
)


def _layer2_summary_by_horizon(
    payload: Mapping[str, Any],
) -> dict[str, dict[str, Any]]:
    """Compact per-horizon narrative block (text only) for the ledger row."""

    summaries: dict[str, dict[str, Any]] = {}
    for horizon, block in (payload.get("horizons") or {}).items():
        if not isinstance(block, Mapping):
            continue
        text = {
            field: str(block.get(field) or "")
            for field in _LAYER2_TEXT_FIELDS
            if block.get(field)
        }
        if text:
            summaries[str(horizon)] = text
    return summaries


MACRO_CALENDAR_FRESHNESS_SEC = 7_200


def _load_macro_calendar_eval_context(
    output_dir: Path, *, now_epoch: int | None = None
) -> dict[str, Any]:
    """Read-only, fail-open read of ``macro_calendar_latest.json`` for eval tags.

    Returns an empty mapping when the snapshot is missing, malformed or older
    than two hours, so the evaluation ledger never depends on the calendar.
    """

    path = Path(output_dir) / DEFAULT_MACRO_CALENDAR_LATEST_JSON.name
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return {}
    if not isinstance(payload, Mapping):
        return {}
    try:
        as_of_epoch = int(payload.get("as_of_epoch") or 0)
    except (TypeError, ValueError):
        as_of_epoch = 0
    now_ts = int(now_epoch if now_epoch is not None else time.time())
    if as_of_epoch <= 0 or now_ts - as_of_epoch > MACRO_CALENDAR_FRESHNESS_SEC:
        return {}
    equity = payload.get("equity_watch")
    equity = equity if isinstance(equity, Mapping) else {}
    shields = payload.get("horizon_shields")
    shields = shields if isinstance(shields, Mapping) else {}
    # Re-evaluate shields at the orchestrator's exact tick when the local
    # macro_calendar.sqlite3 DB is present so shield states are never stale.
    cal_db = Path(output_dir) / DEFAULT_MACRO_CALENDAR_DB.name
    if cal_db.exists():
        try:
            with MacroCalendarStore(cal_db) as cal_store:
                red_events = cal_store.get_events(importance="RED_TIER1")
            shields = evaluate_horizon_event_shields(
                red_events, tick_epoch=now_ts
            )
        except Exception:  # noqa: BLE001 - fall back to cached JSON shields
            pass
    horizons = shields.get("horizons")
    horizons = horizons if isinstance(horizons, Mapping) else {}
    shield_modes = {
        str(horizon): str(block.get("shield_mode") or "")
        for horizon, block in horizons.items()
        if isinstance(block, Mapping)
    }
    cluster_key = shields.get("active_event_cluster_key")
    collected: list[dict[str, Any]] = []
    for key in (
        "upcoming_events",
        "next_red_tier1",
        "spotlights",
        "red_tier1",
        "weekly_roadmap",
    ):
        candidate = payload.get(key)
        if isinstance(candidate, Mapping):
            # ``next_red_tier1`` is a single event dict (or ``None``), while
            # ``weekly_roadmap`` nests its events under ``events``/``spotlights``.
            nested = candidate.get("events")
            if not isinstance(nested, list):
                nested = candidate.get("spotlights")
            if isinstance(nested, list):
                candidates: list[Any] = list(nested)
            else:
                candidates = [candidate]
        elif isinstance(candidate, list):
            candidates = candidate
        else:
            continue
        for item in candidates:
            if isinstance(item, Mapping):
                collected.append(dict(item))
    window_lo = now_ts - 1_800
    window_hi = now_ts + 7 * 86_400
    deduped_events: dict[Any, dict[str, Any]] = {}
    for item in collected:
        ev_epoch = item.get("event_epoch")
        try:
            ev_epoch_int = int(ev_epoch) if ev_epoch is not None else None
        except (TypeError, ValueError):
            ev_epoch_int = None
        if ev_epoch_int is None or not (window_lo <= ev_epoch_int <= window_hi):
            continue
        minutes = item.get("minutes_to_event")
        if minutes is None:
            minutes = round((ev_epoch_int - now_ts) / 60.0, 1)
        entry = {
            "title_fa": str(item.get("title_fa") or item.get("title_en") or ""),
            "title_en": str(item.get("title_en") or ""),
            "country": str(item.get("country") or ""),
            "minutes_to_event": minutes,
            "event_epoch": ev_epoch_int,
        }
        dedupe_key = item.get("event_id") or (
            str(item.get("country") or ""),
            str(item.get("title_en") or ""),
            ev_epoch_int,
        )
        deduped_events.setdefault(dedupe_key, entry)
    upcoming = sorted(
        deduped_events.values(), key=lambda row: int(row["event_epoch"])
    )[:8]
    return {
        "equity_regime_tag": str(equity.get("equity_regime_tag") or ""),
        "shield_by_horizon": shield_modes,
        "any_active_abstain": bool(shields.get("any_active_abstain")),
        "any_spanning_red": bool(shields.get("any_spanning_red")),
        "active_event_cluster_key": (
            str(cluster_key) if cluster_key else None
        ),
        "upcoming_macro_events": upcoming,
        "as_of_epoch": as_of_epoch,
    }


def _resolve_bubble_bundle_id(bubble_synthesis: Any, signals: Any) -> str:
    """Bubble bundle id from the desk synthesis (else the live ``bubble_pod``)."""

    for attribute in ("meta", "experimental_priors"):
        block = getattr(bubble_synthesis, attribute, None)
        if isinstance(block, Mapping):
            value = str(block.get("bundle_id") or "")
            if value:
                return value
    for entry in signals or ():
        data: Any
        if isinstance(entry, Mapping):
            data = entry
        else:
            to_dict = getattr(entry, "to_dict", None)
            if not callable(to_dict):
                continue
            try:
                data = to_dict()
            except Exception:  # noqa: BLE001 - bundle id is never load-bearing
                continue
        if not isinstance(data, Mapping):
            continue
        if str(data.get("pod_name") or "") != "bubble_pod":
            continue
        evidence = data.get("evidence")
        if isinstance(evidence, Mapping):
            value = str(evidence.get("bundle_id") or "")
            if value:
                return value
    return ""


def _run_tick(args: argparse.Namespace, output_dir: Path) -> dict[str, Any]:
    started_iso = utc_now_iso()
    tick = int(args.tick_epoch if args.tick_epoch is not None else time.time())
    bundle_path = output_dir / DEFAULT_HERAT_BUNDLE.name

    pod_started = time.time()
    signals, health = run_all_pods(
        tick,
        shadow_ledger_path=args.shadow_ledger,
        offers_parquet_path=args.offers_parquet,
        ta_snapshot_path=args.ta_snapshot,
        ta_ledger_path=args.ta_ledger,
        ohlcv_db_path=args.ohlcv_db,
        herat_bundle_path=bundle_path,
        regime_bundle_path=output_dir / DEFAULT_REGIME_BUNDLE.name,
        offer_micro_bundle_path=output_dir / DEFAULT_OFFER_MICRO_BUNDLE.name,
        regime_time_bundle_path=output_dir / DEFAULT_REGIME_TIME_BUNDLE.name,
        leadlag_bundle_path=output_dir / DEFAULT_LEADLAG_BUNDLE.name,
        news_db_path=args.news_db,
    )
    meta_path = output_dir / DEFAULT_CENTRAL_META_BUNDLE.name
    use_meta = bool(args.enable_meta_v2) or meta_path.exists()
    meta_bundle = load_central_meta_bundle(meta_path) if use_meta else None
    result = synthesize_central_layer1(
        tick,
        signals,
        health,
        meta_bundle=meta_bundle,
        use_meta_v2=use_meta,
    )
    layer1_snapshot = result_to_json(result)

    # ---- Phase 1: publish the CPU Layer-1 numbers immediately -------------
    # The GPU narrative is optional and can take 69-120s; Layer-1 must not wait.
    payload = apply_layer2_to_scenarios(
        layer1_snapshot,
        build_disabled_layer2_result("layer-2 pending: cpu phase-1 publish"),
    )
    ai_mode = str(payload.get("ai_mode") or "CPU_ONLY_OFFLINE")
    ai_verified = int(payload.get("ai_verified") or 0)
    packs = [
        HorizonScenarioPack.from_dict(item) for item in (payload.get("packs") or [])
    ]

    bus_signals = list(signals)
    if any(
        str(h.pod_name) in ("xau_cloud_news_pod", "global_macro_news_pod", "iran_news_pod")
        and str(h.status) == "OK"
        for h in health
    ):
        bus_signals.extend(
            build_no_news_baseline_signals(
                tick,
                signals,
                health,
                meta_bundle=meta_bundle,
                use_meta_v2=use_meta,
            )
        )

    with SignalBusStore(output_dir / "signal_bus.sqlite3") as bus:
        bus.publish_tick(
            tick,
            bus_signals,
            health,
            bus_json_path=output_dir / "pod_bus_latest.json",
        )
    with ScenarioLedgerStore(output_dir / "scenario_ledger.sqlite3") as ledger:
        inserted = ledger.record_tick(
            tick,
            packs,
            ai_mode=ai_mode,
            ai_verified=ai_verified,
            ai_narrative={},
        )
        settled = ledger.settle_matured_scenarios(args.ohlcv_db)
        scoreboard = ledger.compute_scoreboard()
    write_json_atomic(output_dir / "scoreboard.json", scoreboard)
    payload["pod_latency_ms"] = round((time.time() - pod_started) * 1000.0, 2)
    payload["inserted_rows"] = inserted
    payload["settled_rows"] = settled
    write_json_atomic(output_dir / "scenarios_latest.json", payload)

    # ---- Phase 2: GPU Layer-2 narrative enrichment (Phase 1 stays intact) --
    layer2_error = ""
    narrative_updated = 0
    try:
        if args.enable_gpu_ai:
            layer2_kwargs: dict[str, Any] = {
                "gpu_ssh_host": str(args.gpu_ssh_host),
                "model_id": str(args.gpu_model_id),
                "timeout_sec": int(args.gpu_timeout_sec),
            }
            optional_kwargs: dict[str, Any] = {
                "layer2_mode": str(getattr(args, "layer2_mode", "hybrid")),
                "env_path": str(getattr(args, "env_path", DEFAULT_NEWS_ENV_PATH)),
                "news_db_path": str(args.news_db),
            }
            try:
                supported = set(inspect.signature(_try_layer2).parameters)
            except (TypeError, ValueError):
                supported = set()
            layer2_kwargs.update(
                {
                    key: value
                    for key, value in optional_kwargs.items()
                    if key in supported
                }
            )
            layer2 = _try_layer2(result, **layer2_kwargs)
        else:
            layer2 = build_disabled_layer2_result()
        enriched = apply_layer2_to_scenarios(layer1_snapshot, layer2)
        ai_mode = str(enriched.get("ai_mode") or ai_mode)
        ai_verified = int(enriched.get("ai_verified") or 0)
        enriched_packs = [
            HorizonScenarioPack.from_dict(item)
            for item in (enriched.get("packs") or [])
        ]
        summary_by_horizon = _layer2_summary_by_horizon(enriched)
        if enriched_packs:
            with ScenarioLedgerStore(
                output_dir / "scenario_ledger.sqlite3"
            ) as ledger:
                narrative_updated = ledger.update_tick_narrative(
                    tick_epoch=tick,
                    scenarios=enriched_packs,
                    summary_by_horizon=summary_by_horizon,
                    ai_mode=ai_mode,
                    ai_verified=ai_verified,
                    ai_narrative=layer2.get("narrative") or {},
                )
            payload = enriched
            payload["pod_latency_ms"] = round((time.time() - pod_started) * 1000.0, 2)
            payload["inserted_rows"] = inserted
            payload["settled_rows"] = settled
            write_json_atomic(output_dir / "scenarios_latest.json", payload)
    except Exception as exc:  # noqa: BLE001 - Phase 2 must never break Phase 1
        layer2_error = f"{type(exc).__name__}: {exc}"

    # ---- Phase 3B: non-binding Shadow Bubble & Herat challengers -----------
    # Strictly after the Layer-1 publish and the Layer-2 narrative update, and
    # strictly read-only for every Layer-1 number: the challengers only append
    # their own ledger rows + dashboard JSON, and always fail open.
    shadow_status: dict[str, Any] = {"status": "SKIPPED"}
    shadow_error = ""
    if not bool(getattr(args, "skip_shadow_bubble", False)):
        research_tick = getattr(args, "tick_epoch", None) is not None
        if research_tick and not bool(getattr(args, "force_shadow_bubble", False)):
            # A replay/research tick must never spend a real challenger call.
            shadow_status = {
                "status": "SKIPPED_RESEARCH_TICK",
                "due": False,
                "trigger_reason": "RESEARCH_TICK",
            }
        else:
            try:
                shadow_dash = run_shadow_bubble_herat_cycle(
                    payload,
                    db_path=output_dir / DEFAULT_SHADOW_BUBBLE_DB.name,
                    latest_json_path=output_dir
                    / DEFAULT_SHADOW_BUBBLE_LATEST_JSON.name,
                    news_db_path=args.news_db,
                    ohlcv_db_path=args.ohlcv_db,
                    env_path=str(getattr(args, "env_path", DEFAULT_NEWS_ENV_PATH)),
                    now_epoch=tick,
                    force=bool(getattr(args, "force_shadow_bubble", False)),
                    include_blind=not bool(
                        getattr(args, "skip_blind_challenger", False)
                    ),
                )
                shadow_status = dict(shadow_dash.get("last_cycle") or {})
            except Exception as exc:  # noqa: BLE001 - challengers never break a tick
                shadow_error = f"{type(exc).__name__}: {exc}"
                shadow_status = {"status": "ERROR", "due": False}

    # ---- Phase 3C: non-binding P2 Structural Shadow Engine ---------------
    # A 3-factor joint distribution + unified mixture challenger. Strictly
    # read-only for Layer-1/2 numbers, run after Phase 2 & Phase 3B, fail-open.
    p2_shadow_status: dict[str, Any] = {"status": "SKIPPED"}
    p2_shadow_error = ""
    p2_synthesis: dict[str, Any] | None = None
    if not bool(getattr(args, "skip_p2_shadow", False)):
        try:
            p2_dash = run_p2_shadow_cycle(
                layer1_snapshot,
                signals,
                db_path=output_dir / DEFAULT_P2_SHADOW_DB.name,
                latest_json_path=output_dir / DEFAULT_P2_SHADOW_LATEST_JSON.name,
                ohlcv_db_path=args.ohlcv_db,
                now_epoch=tick,
            )
            p2_shadow_status = dict(p2_dash.get("last_cycle") or {"status": "OK"})
            p2_synthesis = dict(p2_dash)
        except Exception as exc:  # noqa: BLE001
            p2_shadow_error = f"{type(exc).__name__}: {exc}"
            p2_shadow_status = {"status": "ERROR"}

    # ---- Phase 0A.2: V3 unified parallel evaluation ledger (non-binding) --
    # One canonical shared clock for every baseline branch; strictly read-only
    # to the V2/P2 numbers, fail-open, and only writes its own isolated DB.
    eval_ledger_status: dict[str, Any] = {"status": "SKIPPED", "non_binding": True}
    eval_ledger_error = ""
    cal_ctx = _load_macro_calendar_eval_context(output_dir, now_epoch=tick)
    eval_tags: dict[str, Any] = {"ai_mode": ai_mode, "ai_verified": ai_verified}
    if cal_ctx.get("equity_regime_tag"):
        eval_tags["equity_regime_tag"] = cal_ctx["equity_regime_tag"]
    if cal_ctx.get("shield_by_horizon"):
        eval_tags["shield_by_horizon"] = cal_ctx["shield_by_horizon"]
    if cal_ctx:
        eval_tags["pre_event_shield"] = bool(cal_ctx.get("any_active_abstain"))

    # ---- Phase 1: XAU Global Desk (3 parallel branches, non-binding) ------
    # Resolve the shared canonical clock ONCE so the desk and eval ledger are
    # guaranteed bit-for-bit identical (origin_bar_epoch, target_epoch, states).
    shared_clocks: dict[str, Any] | None = None
    if (
        not bool(getattr(args, "skip_desk_xau", False))
        or not bool(getattr(args, "skip_desk_herat", False))
        or not bool(getattr(args, "skip_desk_bubble", False))
        or not bool(getattr(args, "skip_master_brain_4a", False))
        or not bool(getattr(args, "skip_brain_committee", False))
        or not bool(getattr(args, "skip_eval_ledger", False))
    ):
        try:
            shared_clocks = resolve_canonical_clocks(
                tick,
                args.ohlcv_db,
                event_cluster_key=cal_ctx.get("active_event_cluster_key"),
            )
        except Exception:  # noqa: BLE001 - fail-open to per-component resolution
            shared_clocks = None

    desk_xau_status: dict[str, Any] = {"status": "SKIPPED", "non_binding": True}
    desk_xau_error = ""
    desk_xau_branches: list[Any] = []
    desk_synthesis: Any = None
    if not bool(getattr(args, "skip_desk_xau", False)):
        try:
            desk_synthesis, desk_xau_branches = run_xau_desk_cycle(
                bus_signals,
                tick_epoch=tick,
                clocks=shared_clocks,
                ohlcv_db_path=args.ohlcv_db,
                macro_calendar_db_path=output_dir
                / DEFAULT_MACRO_CALENDAR_DB.name,
                macro_calendar_latest_path=output_dir
                / DEFAULT_MACRO_CALENDAR_LATEST_JSON.name,
                latest_json_path=output_dir / DEFAULT_DESK_XAU_LATEST_JSON.name,
            )
            desk_xau_status = {
                "status": "OK",
                "tick_epoch": int(desk_synthesis.tick_epoch),
                "horizons": sorted(desk_synthesis.horizons),
                "fusion_modes": {
                    str(horizon): str(verdict.fusion_mode)
                    for horizon, verdict in desk_synthesis.horizons.items()
                },
                "branches": int(len(desk_xau_branches)),
                "active_event_cluster_key": desk_synthesis.active_event_cluster_key,
                "non_binding": True,
            }
        except Exception as exc:  # noqa: BLE001 - the desk never breaks a tick
            desk_xau_error = f"{type(exc).__name__}: {exc}"
            desk_xau_status = {"status": "ERROR", "non_binding": True}

    # ---- Phase 2: Herat FX Desk (7 parallel branches, non-binding) --------
    # Runs on the exact same shared canonical clock as the XAU desk and the
    # eval ledger, so every Herat branch is logged bit-for-bit consistently.
    desk_herat_status: dict[str, Any] = {"status": "SKIPPED", "non_binding": True}
    desk_herat_error = ""
    desk_herat_branches: list[Any] = []
    herat_synthesis: Any = None
    if not bool(getattr(args, "skip_desk_herat", False)):
        try:
            herat_synthesis, desk_herat_branches = run_herat_desk_cycle(
                bus_signals,
                tick_epoch=tick,
                clocks=shared_clocks,
                ohlcv_db_path=args.ohlcv_db,
                ta_snapshot_path=args.ta_snapshot,
                macro_calendar_db_path=output_dir
                / DEFAULT_MACRO_CALENDAR_DB.name,
                xau_synthesis=desk_synthesis,
                latest_json_path=output_dir / DEFAULT_DESK_HERAT_LATEST_JSON.name,
            )
            desk_herat_status = {
                "status": "OK",
                "tick_epoch": int(herat_synthesis.tick_epoch),
                "horizons": sorted(herat_synthesis.horizons),
                "fusion_modes": {
                    str(horizon): str(verdict.fusion_mode)
                    for horizon, verdict in herat_synthesis.horizons.items()
                },
                "decision_regimes": {
                    str(horizon): str(verdict.herat_decision_regime)
                    for horizon, verdict in herat_synthesis.horizons.items()
                },
                "branches": int(len(desk_herat_branches)),
                "active_event_cluster_key": herat_synthesis.active_event_cluster_key,
                "shared_drivers": {
                    str(horizon): list(verdict.shared_drivers)
                    for horizon, verdict in herat_synthesis.horizons.items()
                },
                "non_binding": True,
            }
        except Exception as exc:  # noqa: BLE001 - the desk never breaks a tick
            desk_herat_error = f"{type(exc).__name__}: {exc}"
            desk_herat_status = {"status": "ERROR", "non_binding": True}

    # ---- Phase 3: Bubble & Microstructure Desk (5 parallel branches) ------
    # Runs on the exact same shared canonical clock as the XAU/Herat desks and
    # the eval ledger; strictly non-binding for every V2/P2 central number.
    desk_bubble_status: dict[str, Any] = {"status": "SKIPPED", "non_binding": True}
    desk_bubble_error = ""
    desk_bubble_branches: list[Any] = []
    bubble_synthesis: Any = None
    if not bool(getattr(args, "skip_desk_bubble", False)):
        try:
            bubble_synthesis, desk_bubble_branches = run_bubble_desk_cycle(
                bus_signals,
                tick_epoch=tick,
                clocks=shared_clocks,
                ohlcv_db_path=args.ohlcv_db,
                macro_calendar_db_path=output_dir
                / DEFAULT_MACRO_CALENDAR_DB.name,
                xau_synthesis=desk_synthesis,
                herat_synthesis=herat_synthesis,
                latest_json_path=output_dir / DEFAULT_DESK_BUBBLE_LATEST_JSON.name,
            )
            desk_bubble_status = {
                "status": "OK",
                "tick_epoch": int(bubble_synthesis.tick_epoch),
                "horizons": sorted(bubble_synthesis.horizons),
                "fusion_modes": {
                    str(horizon): str(verdict.fusion_mode)
                    for horizon, verdict in bubble_synthesis.horizons.items()
                },
                "decision_regimes": {
                    str(horizon): str(verdict.bubble_decision_regime)
                    for horizon, verdict in bubble_synthesis.horizons.items()
                },
                "branches": int(len(desk_bubble_branches)),
                "active_event_cluster_key": bubble_synthesis.active_event_cluster_key,
                "non_binding": True,
            }
        except Exception as exc:  # noqa: BLE001 - the desk never breaks a tick
            desk_bubble_error = f"{type(exc).__name__}: {exc}"
            desk_bubble_status = {"status": "ERROR", "non_binding": True}

    # ---- Phase 4A: Master Brain pure quant structural core ---------------
    # Runs on the exact same shared canonical clock, right after the bubble
    # desk, and is strictly non-binding for every V2/P2 central number.
    master_brain_status: dict[str, Any] = {"status": "SKIPPED", "non_binding": True}
    master_brain_error = ""
    master_brain_branches: list[Any] = []
    brain_synthesis: Any = None
    if (
        not bool(getattr(args, "skip_master_brain_4a", False))
        and (
            bubble_synthesis is not None
            or desk_synthesis is not None
            or herat_synthesis is not None
        )
    ):
        try:
            brain_synthesis, master_brain_branches = run_master_brain_4a_cycle(
                xau_synthesis=desk_synthesis,
                herat_synthesis=herat_synthesis,
                bubble_synthesis=bubble_synthesis,
                tick_epoch=tick,
                clocks=shared_clocks,
                layer1_snapshot=layer1_snapshot,
                ohlcv_db_path=args.ohlcv_db,
                eval_ledger_db_path=output_dir / DEFAULT_V3_EVAL_LEDGER_DB.name,
                latest_json_path=output_dir
                / DEFAULT_MASTER_BRAIN_4A_LATEST_JSON.name,
            )
            master_brain_status = {
                "status": "OK",
                "tick_epoch": int(brain_synthesis.tick_epoch),
                "horizons": sorted(brain_synthesis.horizons),
                "fusion_modes": {
                    str(horizon): str(verdict.fusion_mode)
                    for horizon, verdict in brain_synthesis.horizons.items()
                },
                "decision_regimes": {
                    str(horizon): str(verdict.brain_decision_regime)
                    for horizon, verdict in brain_synthesis.horizons.items()
                },
                "residual_sources": {
                    str(horizon): str(verdict.residual_source)
                    for horizon, verdict in brain_synthesis.horizons.items()
                },
                "branches": int(len(master_brain_branches)),
                "origin_abshodeh_toman": float(
                    brain_synthesis.origin_abshodeh_toman
                ),
                "llm_authority_enabled": bool(
                    brain_synthesis.llm_authority_enabled
                ),
                "non_binding": True,
            }
        except Exception as exc:  # noqa: BLE001 - the brain never breaks a tick
            master_brain_error = f"{type(exc).__name__}: {exc}"
            master_brain_status = {"status": "ERROR", "non_binding": True}

    # ---- Phase 4B: incremental 3-agent LLM committee (bounded, fail-open) --
    # A replay/research tick must never spend a real LLM call, exactly like the
    # Shadow challenger guard: only --force-brain-committee can override it.
    brain_committee_status: dict[str, Any] = {"status": "SKIPPED", "non_binding": True}
    brain_committee_error = ""
    brain_committee_branches: list[Any] = []
    committee_synthesis: Any = None
    if (
        not bool(getattr(args, "skip_brain_committee", False))
        and brain_synthesis is not None
    ):
        research_tick = getattr(args, "tick_epoch", None) is not None
        if research_tick and not bool(getattr(args, "force_brain_committee", False)):
            brain_committee_status = {
                "status": "SKIPPED_RESEARCH_TICK",
                "due": False,
                "trigger_reason": "RESEARCH_TICK",
                "committee_mode": "SKIPPED_RESEARCH_TICK",
                "non_binding": True,
            }
        else:
            try:
                committee_synthesis, brain_committee_branches = (
                    run_brain_committee_cycle(
                        brain_4a_synthesis=brain_synthesis,
                        xau_synthesis=desk_synthesis,
                        herat_synthesis=herat_synthesis,
                        bubble_synthesis=bubble_synthesis,
                        layer1_snapshot=layer1_snapshot,
                        signals=bus_signals,
                        macro_calendar_ctx=cal_ctx,
                        tick_epoch=tick,
                        clocks=shared_clocks,
                        committee_db_path=output_dir
                        / DEFAULT_BRAIN_COMMITTEE_DB.name,
                        latest_json_path=output_dir
                        / DEFAULT_MASTER_BRAIN_4B_LATEST_JSON.name,
                        news_db_path=args.news_db,
                        eval_ledger_db_path=output_dir
                        / DEFAULT_V3_EVAL_LEDGER_DB.name,
                        env_path=str(
                            getattr(args, "env_path", DEFAULT_NEWS_ENV_PATH)
                        ),
                        force=bool(getattr(args, "force_brain_committee", False)),
                    )
                )
                brain_committee_status = {
                    "status": "OK",
                    "tick_epoch": int(committee_synthesis.tick_epoch),
                    "committee_mode": str(committee_synthesis.committee_mode),
                    "escalated": bool(committee_synthesis.escalated),
                    "escalation_reasons": list(
                        committee_synthesis.escalation_reasons
                    ),
                    "gemini_fallback_reason": str(
                        committee_synthesis.gemini_fallback_reason
                    ),
                    "horizons": sorted(committee_synthesis.horizons),
                    "branches": int(len(brain_committee_branches)),
                    "trust_mode": str(
                        committee_synthesis.trust.get("trust_mode") or ""
                    ),
                    "trust_weights": dict(
                        committee_synthesis.meta.get("active_weights")
                        or committee_synthesis.trust.get("weights")
                        or {}
                    ),
                    "agent_status": dict(
                        committee_synthesis.meta.get("agent_status") or {}
                    ),
                    "origin_abshodeh_toman": float(
                        committee_synthesis.origin_abshodeh_toman
                    ),
                    "non_binding": True,
                }
            except Exception as exc:  # noqa: BLE001 - the committee never breaks a tick
                brain_committee_error = f"{type(exc).__name__}: {exc}"
                brain_committee_status = {"status": "ERROR", "non_binding": True}

    if not bool(getattr(args, "skip_eval_ledger", False)):
        try:
            eval_summary = run_eval_ledger_cycle(
                layer1_snapshot,
                bus_signals,
                db_path=output_dir / DEFAULT_V3_EVAL_LEDGER_DB.name,
                latest_json_path=output_dir / DEFAULT_V3_EVAL_LATEST_JSON.name,
                ohlcv_db_path=args.ohlcv_db,
                p2_synthesis=p2_synthesis,
                extra_branches=[
                    *desk_xau_branches,
                    *desk_herat_branches,
                    *desk_bubble_branches,
                    *master_brain_branches,
                    *brain_committee_branches,
                ],
                model_bundle_versions={
                    "layer1": str(payload.get("meta_model_version") or ""),
                    "schema_version": str(payload.get("schema_version") or ""),
                    "bubble_bundle_id": _resolve_bubble_bundle_id(
                        bubble_synthesis, bus_signals
                    ),
                    "v3_4a_schema": str(
                        getattr(brain_synthesis, "schema_version", "") or ""
                    ),
                    "v3_4b_schema": str(
                        getattr(committee_synthesis, "schema_version", "") or ""
                    ),
                    "recorded_wall_epoch": int(time.time()),
                },
                tags=eval_tags,
                event_cluster_key=cal_ctx.get("active_event_cluster_key"),
                clocks=shared_clocks,
                now_epoch=tick,
            )
            last_cycle = dict(eval_summary.get("last_cycle") or {})
            eval_ledger_status = {
                "status": str(last_cycle.get("status") or "OK"),
                "recorded": last_cycle.get("recorded"),
                "branches_total": last_cycle.get("branches_total"),
                "branches_available": last_cycle.get("branches_available"),
                "outcomes_updated": last_cycle.get("outcomes_updated"),
                "branch_scores_written": last_cycle.get("branch_scores_written"),
                "non_binding": True,
            }
        except Exception as exc:  # noqa: BLE001 - the ledger never breaks a tick
            eval_ledger_error = f"{type(exc).__name__}: {exc}"
            eval_ledger_status = {"status": "ERROR", "non_binding": True}

    with ScenarioLedgerStore(output_dir / "scenario_ledger.sqlite3") as ledger:
        ledger.record_run(
            tick_epoch=tick,
            started_at_utc=started_iso,
            finished_at_utc=utc_now_iso(),
            status="OK" if not layer2_error else "DEGRADED",
            ai_mode=ai_mode,
            ai_verified=ai_verified,
            ai_model=str(payload.get("ai_model") or ""),
            gpu_latency_ms=float(payload.get("gpu_latency_ms") or 0.0),
            inserted_rows=inserted,
            settled_rows=settled,
            message=(
                f"pod_orchestrator tick (narrative_rows={narrative_updated})"
                if not layer2_error
                else f"pod_orchestrator tick layer2_failed: {layer2_error}"
            ),
        )

    return {
        "mode": "tick",
        "tick_epoch": tick,
        "pods": payload.get("pods_status"),
        "inserted_rows": inserted,
        "settled_rows": settled,
        "conflict_states": {pack.horizon: pack.conflict_state for pack in packs},
        "ai_mode": ai_mode,
        "ai_verified": ai_verified,
        "layer2": ai_mode,
        "narrative_updated_rows": narrative_updated,
        "layer2_error": layer2_error,
        "shadow_bubble": {
            "status": shadow_status.get("status"),
            "due": shadow_status.get("due"),
            "trigger_reason": shadow_status.get("trigger_reason"),
            "settled": shadow_status.get("settled"),
            "challengers": shadow_status.get("challengers"),
            "error": shadow_error,
        },
        "p2_shadow": {
            "status": p2_shadow_status.get("status"),
            "settled": p2_shadow_status.get("settled"),
            "recorded": p2_shadow_status.get("recorded"),
            "tick_epoch": p2_shadow_status.get("tick_epoch"),
            "non_binding": True,
            "error": p2_shadow_error,
        },
        "eval_ledger": {
            **eval_ledger_status,
            "error": eval_ledger_error,
        },
        "desk_xau": {
            **desk_xau_status,
            "error": desk_xau_error,
        },
        "desk_herat": {
            **desk_herat_status,
            "error": desk_herat_error,
        },
        "desk_bubble": {
            **desk_bubble_status,
            "error": desk_bubble_error,
        },
        "master_brain_4a": {
            **master_brain_status,
            "error": master_brain_error,
        },
        "brain_committee_4b": {
            **brain_committee_status,
            "error": brain_committee_error,
        },
        "macro_calendar": {
            "equity_regime_tag": cal_ctx.get("equity_regime_tag") or None,
            "shield_by_horizon": cal_ctx.get("shield_by_horizon") or {},
            "any_active_abstain": bool(cal_ctx.get("any_active_abstain")),
            "active_event_cluster_key": cal_ctx.get("active_event_cluster_key"),
            "non_binding": True,
        },
        "outputs": [
            str(output_dir / "pod_bus_latest.json"),
            str(output_dir / "scenarios_latest.json"),
            str(output_dir / "scoreboard.json"),
            str(output_dir / DEFAULT_DESK_XAU_LATEST_JSON.name),
            str(output_dir / DEFAULT_DESK_HERAT_LATEST_JSON.name),
            str(output_dir / DEFAULT_DESK_BUBBLE_LATEST_JSON.name),
            str(output_dir / DEFAULT_MASTER_BRAIN_4A_LATEST_JSON.name),
            str(output_dir / DEFAULT_MASTER_BRAIN_4B_LATEST_JSON.name),
            str(output_dir / DEFAULT_V3_EVAL_LATEST_JSON.name),
        ],
    }


def _run_settle(args: argparse.Namespace, output_dir: Path) -> dict[str, Any]:
    with ScenarioLedgerStore(output_dir / "scenario_ledger.sqlite3") as ledger:
        settled = ledger.settle_matured_scenarios(args.ohlcv_db)
        scoreboard = ledger.compute_scoreboard()
        ledger.record_run(
            status="OK",
            ai_mode="cpu",
            settled_rows=settled,
            message="settle-only",
        )
    write_json_atomic(output_dir / "scoreboard.json", scoreboard)
    p2_settled = 0
    p2_db = output_dir / DEFAULT_P2_SHADOW_DB.name
    if p2_db.exists():
        try:
            now_ts = int(
                args.tick_epoch if args.tick_epoch is not None else time.time()
            )
            p2_settled = P2ShadowStore(p2_db).settle_matured_outcomes(
                args.ohlcv_db, now_epoch=now_ts
            )
            p2_summary = build_p2_shadow_dashboard_summary(p2_db, as_of_epoch=now_ts)
            write_json_atomic(
                output_dir / DEFAULT_P2_SHADOW_LATEST_JSON.name, p2_summary
            )
        except Exception:  # noqa: BLE001 - the P2 shadow never breaks settlement
            p2_settled = 0
    eval_ledger_settled: dict[str, int] = {
        "outcomes_updated": 0,
        "branch_scores_written": 0,
    }
    eval_db = output_dir / DEFAULT_V3_EVAL_LEDGER_DB.name
    if eval_db.exists():
        try:
            now_ts = int(
                args.tick_epoch if args.tick_epoch is not None else time.time()
            )
            eval_ledger_settled = EvalLedgerStore(
                eval_db
            ).settle_matured_outcomes(args.ohlcv_db, now_epoch=now_ts)
            eval_summary = build_eval_ledger_summary(eval_db, as_of_epoch=now_ts)
            write_json_atomic(
                output_dir / DEFAULT_V3_EVAL_LATEST_JSON.name, eval_summary
            )
        except Exception:  # noqa: BLE001 - the eval ledger never breaks settlement
            eval_ledger_settled = {
                "outcomes_updated": 0,
                "branch_scores_written": 0,
            }
    return {
        "mode": "settle-only",
        "settled_rows": settled,
        "p2_shadow_settled": p2_settled,
        "eval_ledger_settled": eval_ledger_settled,
        "scoreboard": scoreboard.get("overall"),
        "outputs": [str(output_dir / "scoreboard.json")],
    }


def _run_train(args: argparse.Namespace, output_dir: Path) -> dict[str, Any]:
    herat_path = output_dir / DEFAULT_HERAT_BUNDLE.name
    herat_summary: dict[str, Any] = {}
    if not args.skip_herat_bundle:
        herat_summary = train_herat_v2_live_bundle(
            args.ohlcv_db, herat_path, n_jobs=int(args.n_jobs)
        )
    v2_summary = train_all_v2_live_bundles(
        output_dir,
        ohlcv_db_path=args.ohlcv_db,
        snapshot_path=args.snapshot,
        offers_parquet_path=args.offers_parquet,
        shadow_ledger_path=args.shadow_ledger,
        n_jobs=int(args.n_jobs),
        cutoff_epoch=None,
    )
    return {
        "mode": "train-bundles",
        "herat": {
            "bundle_path": herat_summary.get("bundle_path"),
            "horizons": herat_summary.get("horizons"),
            "train_seconds": herat_summary.get("train_seconds"),
        }
        if herat_summary
        else {"skipped": True},
        "v2": v2_summary,
    }


def _run_replay(args: argparse.Namespace, output_dir: Path) -> dict[str, Any]:
    kwargs: dict[str, Any] = {
        "output_dir": output_dir,
        "ohlcv_db_path": args.ohlcv_db,
        "n_jobs": int(args.n_jobs),
    }
    if args.bubble_parquet:
        kwargs["bubble_parquet_path"] = args.bubble_parquet
    if args.herat_parquet:
        kwargs["herat_parquet_path"] = args.herat_parquet
    if args.cutoff_epoch is not None:
        kwargs["cutoff_epoch"] = int(args.cutoff_epoch)
    report = run_pod_replay_10d(**kwargs)
    return {
        "mode": "replay-10d",
        "status": report.get("status"),
        "n_rows": report.get("n_rows"),
        "overall": report.get("overall"),
        "v2_vs_v1": report.get("v2_vs_v1"),
        "by_horizon": report.get("by_horizon"),
        "herat_lookup": report.get("herat_lookup"),
        "outputs": [
            str(output_dir / "pod_replay_10d_report.json"),
            str(output_dir / "pod_replay_10d_report.md"),
        ],
    }


def _run_replay_multifold(args: argparse.Namespace, output_dir: Path) -> dict[str, Any]:
    kwargs: dict[str, Any] = {
        "output_dir": output_dir,
        "ohlcv_db_path": args.ohlcv_db,
        "suite": str(args.multifold_suite),
        "n_jobs": int(args.n_jobs),
    }
    if args.snapshot:
        kwargs["snapshot_path"] = args.snapshot
    report = run_pod_replay_multifold(**kwargs)
    walk_forward = report.get("walk_forward_20d") or {}
    block_cv = report.get("block_cv_20d") or {}

    def _summary(block: dict[str, Any]) -> dict[str, Any]:
        return {
            "n_scored_rows": block.get("n_scored_rows"),
            "n_folds": block.get("n_folds"),
            "causal": block.get("causal"),
            "stability": block.get("stability"),
            "pooled_overall": (block.get("pooled_overall") or {}).get("models"),
            "bootstrap_95": block.get("bootstrap_95"),
            "skipped_folds": block.get("skipped_folds"),
        }

    return {
        "mode": "replay-multifold",
        "status": report.get("status"),
        "suite": str(args.multifold_suite),
        "environment": report.get("environment"),
        "walk_forward_20d": _summary(walk_forward) if walk_forward else None,
        "block_cv_20d": _summary(block_cv) if block_cv else None,
        "outputs": report.get("outputs")
        or [
            str(output_dir / "pod_replay_multifold_report.json"),
            str(output_dir / "pod_replay_multifold_report.md"),
        ],
    }


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    output_dir = Path(args.output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)

    if not any(
        (
            args.tick,
            args.settle_only,
            args.train_bundles,
            args.replay_10d,
            args.replay_multifold,
        )
    ):
        args.tick = True

    summaries: list[dict[str, Any]] = []
    if args.train_bundles:
        summaries.append(_run_train(args, output_dir))
    if args.tick:
        summaries.append(_run_tick(args, output_dir))
    if args.settle_only:
        summaries.append(_run_settle(args, output_dir))
    if args.replay_10d:
        summaries.append(_run_replay(args, output_dir))
    if args.replay_multifold:
        summaries.append(_run_replay_multifold(args, output_dir))

    print(json.dumps(summaries, ensure_ascii=False, indent=2, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
