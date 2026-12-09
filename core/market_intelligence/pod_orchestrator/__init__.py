"""Modular pod orchestrator (Phase 1: CPU Layer-1 scenario core).

Public surface:

* :mod:`contracts` - constants + dataclasses for signals/health/scenarios
* :mod:`bus` - signal bus, scenario ledger, atomic JSON helpers
* :mod:`pods` - the five fail-open specialist pods + the reserved Phase-4 pod
* :mod:`central_layer1` - Layer-1 force synthesis + conflict detector + scenarios
* :mod:`central_layer2` - Layer-2 local GPU analyst + anti-hallucination verifier
* :mod:`replay_10d` - strict frozen 10-day OOS replay of Layer 1
"""

from core.market_intelligence.pod_orchestrator.bus import (
    ScenarioLedgerStore,
    SignalBusStore,
    open_readonly_sqlite,
    write_json_atomic,
)
from core.market_intelligence.pod_orchestrator.central_layer1 import (
    build_ai_prompt_payload,
    detect_conflict,
    result_to_json,
    synthesize_central_layer1,
)
from core.market_intelligence.pod_orchestrator.central_layer2 import (
    AI_MODES,
    apply_layer2_to_scenarios,
    build_cpu_narrative_fields,
    build_disabled_layer2_result,
    extract_allowed_reference_numbers,
    normalize_digits,
    request_gpu_ai_analysis,
    run_central_layer2,
    verify_ai_scenario_narrative,
)
from core.market_intelligence.pod_orchestrator.contracts import (
    CONFLICT_STATES,
    CORE_POD_NAMES,
    DEFAULT_BUBBLE_OFFERS_PARQUET,
    DEFAULT_BUBBLE_SHADOW_LEDGER,
    DEFAULT_HERAT_BUNDLE,
    DEFAULT_OHLCV_DB,
    DEFAULT_POD_OUTPUT_DIR,
    DEFAULT_SCENARIO_LEDGER_DB,
    DEFAULT_SIGNAL_BUS_DB,
    DEFAULT_TA_SHADOW_LEDGER,
    DEFAULT_TA_SHADOW_SNAPSHOT,
    HORIZON_MINUTES,
    HORIZON_SECONDS,
    POD_HORIZONS,
    POD_METADATA_FA,
    RESERVED_POD_NAMES,
    SCENARIO_IDS,
    SCHEMA_VERSION,
    HorizonScenarioPack,
    PodHealth,
    PodSignal,
    ScenarioItem,
    direction_from_bps,
    normalize_probabilities,
)
from core.market_intelligence.pod_orchestrator.pods import (
    build_reserved_xau_cloud_news_pod,
    run_all_pods,
    run_bubble_pod,
    run_herat_pod,
    run_orderflow_rent_pod,
    run_price_anchor_pod,
    run_structure_global_pod,
    train_herat_v2_live_bundle,
)
from core.market_intelligence.pod_orchestrator.replay_10d import (
    REPLAY_CUTOFF_EPOCH,
    run_pod_replay_10d,
)

__all__ = [
    "AI_MODES",
    "CONFLICT_STATES",
    "CORE_POD_NAMES",
    "DEFAULT_BUBBLE_OFFERS_PARQUET",
    "DEFAULT_BUBBLE_SHADOW_LEDGER",
    "DEFAULT_HERAT_BUNDLE",
    "DEFAULT_OHLCV_DB",
    "DEFAULT_POD_OUTPUT_DIR",
    "DEFAULT_SCENARIO_LEDGER_DB",
    "DEFAULT_SIGNAL_BUS_DB",
    "DEFAULT_TA_SHADOW_LEDGER",
    "DEFAULT_TA_SHADOW_SNAPSHOT",
    "HORIZON_MINUTES",
    "HORIZON_SECONDS",
    "POD_HORIZONS",
    "POD_METADATA_FA",
    "REPLAY_CUTOFF_EPOCH",
    "RESERVED_POD_NAMES",
    "SCENARIO_IDS",
    "SCHEMA_VERSION",
    "HorizonScenarioPack",
    "PodHealth",
    "PodSignal",
    "ScenarioItem",
    "ScenarioLedgerStore",
    "SignalBusStore",
    "apply_layer2_to_scenarios",
    "build_ai_prompt_payload",
    "build_cpu_narrative_fields",
    "build_disabled_layer2_result",
    "build_reserved_xau_cloud_news_pod",
    "detect_conflict",
    "direction_from_bps",
    "extract_allowed_reference_numbers",
    "normalize_digits",
    "normalize_probabilities",
    "open_readonly_sqlite",
    "request_gpu_ai_analysis",
    "result_to_json",
    "run_all_pods",
    "run_bubble_pod",
    "run_central_layer2",
    "run_herat_pod",
    "run_orderflow_rent_pod",
    "run_pod_replay_10d",
    "run_price_anchor_pod",
    "run_structure_global_pod",
    "synthesize_central_layer1",
    "train_herat_v2_live_bundle",
    "verify_ai_scenario_narrative",
    "write_json_atomic",
]
