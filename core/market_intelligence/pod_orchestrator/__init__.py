"""Modular pod orchestrator (Phase 1: CPU Layer-1 scenario core).

Public surface:

* :mod:`contracts` - constants + dataclasses for signals/health/scenarios
* :mod:`bus` - signal bus, scenario ledger, atomic JSON helpers
* :mod:`pods` - the eight fail-open V2 specialist pods + the reserved Phase-4 pod
* :mod:`specialists_v2` - the four deep V2 specialists (regime, offer micro,
  regime-time, cross-asset lead-lag)
* :mod:`central_meta_v2` - learned regime-gated meta-router
* :mod:`central_layer1` - Layer-1 force synthesis + conflict detector + scenarios
* :mod:`central_layer2` - Layer-2 local GPU analyst + anti-hallucination verifier
* :mod:`replay_10d` - strict frozen 10-day OOS replay of Layer 1
* :mod:`replay_multifold` - zero-leakage multi-fold 20-day suite (walk-forward
  + purged block CV) of the whole V2 bus
"""

from __future__ import annotations

import importlib
from typing import Any

# Submodule re-exports are resolved lazily so that pure-stdlib consumers
# (e.g. ``pod_orchestrator.contracts``) stay importable without numpy/lightgbm.
_LAZY_MODULES: dict[str, tuple[str, ...]] = {
    "bus": (
        "ScenarioLedgerStore",
        "SignalBusStore",
        "open_readonly_sqlite",
        "write_json_atomic",
    ),
    "central_layer1": (
        "build_ai_prompt_payload",
        "build_no_news_baseline_signals",
        "detect_conflict",
        "result_to_json",
        "synthesize_central_layer1",
    ),
    "central_layer2": (
        "AI_MODES",
        "apply_layer2_to_scenarios",
        "build_cpu_narrative_fields",
        "build_disabled_layer2_result",
        "extract_allowed_reference_numbers",
        "extract_horizon_reference_numbers",
        "normalize_digits",
        "request_gpu_ai_analysis",
        "run_central_layer2",
        "verify_ai_scenario_narrative",
    ),
    "central_meta_v2": (
        "META_POD_ORDER",
        "apply_central_meta_v2",
        "load_central_meta_bundle",
        "train_central_meta_v2_bundle",
    ),
    "central_p2_shadow": (
        "DEFAULT_P2_SHADOW_DB",
        "DEFAULT_P2_SHADOW_LATEST_JSON",
        "P2ShadowStore",
        "build_p2_shadow_dashboard_summary",
        "run_p2_shadow_cycle",
        "synthesize_p2_shadow",
    ),
    "desk_herat": (
        "DESK_HERAT_SCHEMA_VERSION",
        "DEFAULT_DESK_HERAT_LATEST_JSON",
        "HERAT_DECISION_REGIMES",
        "HERAT_DESK_BRANCH_IDS",
        "HERAT_DESK_DEFAULT_PRIORS",
        "HERAT_MARKET_STATES",
        "HeratDeskSynthesis",
        "HeratHorizonVerdict",
        "run_herat_desk_cycle",
        "synthesize_herat_desk",
    ),
    "desk_xau": (
        "DESK_XAU_SCHEMA_VERSION",
        "DEFAULT_DESK_XAU_LATEST_JSON",
        "XAU_DESK_BRANCH_IDS",
        "XAU_DESK_DEFAULT_PRIORS",
        "XauDeskSynthesis",
        "XauHorizonVerdict",
        "run_xau_desk_cycle",
        "synthesize_xau_desk",
    ),
    "eval_ledger": (
        "BranchPrediction",
        "CanonicalHorizonClock",
        "DEFAULT_V3_EVAL_LEDGER_DB",
        "DEFAULT_V3_EVAL_LATEST_JSON",
        "EVAL_BRANCH_SPECS",
        "EvalLedgerStore",
        "build_eval_ledger_summary",
        "extract_baseline_branches_from_tick",
        "resolve_canonical_clocks",
        "run_eval_ledger_cycle",
    ),
    "pods": (
        "VALIDATED_BUBBLE_WEIGHTS",
        "build_reserved_xau_cloud_news_pod",
        "run_all_pods",
        "run_bubble_pod",
        "run_global_macro_news_pod",
        "run_herat_pod",
        "run_iran_news_pod",
        "run_orderflow_rent_pod",
        "run_price_anchor_pod",
        "run_structure_global_pod",
        "run_xau_cloud_news_pod",
        "train_all_v2_live_bundles",
        "train_herat_v2_live_bundle",
    ),
    "replay_10d": (
        "REPLAY_CUTOFF_EPOCH",
        "run_pod_replay_10d",
    ),
    "replay_multifold": (
        "run_pod_replay_multifold",
    ),
    "specialists_v2": (
        "CROSS_ASSET_FEATURE_NAMES",
        "OFFER_RELATIONAL_FEATURE_NAMES",
        "PURE_OFFER_BASE_COLUMNS",
        "build_live_offer_stream_for_tick",
        "build_pod_dataset_from_snapshot",
        "classify_regime_series",
        "compute_leadlag_features",
        "compute_regime_features",
        "extract_offer_relational_features_from_tensor",
        "fit_regime_thresholds",
        "run_cross_asset_leadlag_pod",
        "run_market_regime_pod",
        "run_offer_microstructure_pod",
        "run_regime_time_pod",
        "train_cross_asset_leadlag_bundle",
        "train_market_regime_bundle",
        "train_offer_microstructure_bundle",
        "train_regime_time_bundle",
    ),
}

_LAZY_EXPORTS: dict[str, str] = {
    name: module
    for module, export_names in _LAZY_MODULES.items()
    for name in export_names
}

from core.market_intelligence.pod_orchestrator.contracts import (  # noqa: E402
    CONFLICT_STATES,
    CORE_POD_NAMES,
    DEFAULT_BUBBLE_OFFERS_PARQUET,
    DEFAULT_BUBBLE_SHADOW_LEDGER,
    DEFAULT_CENTRAL_META_BUNDLE,
    DEFAULT_HERAT_BUNDLE,
    DEFAULT_LEADLAG_BUNDLE,
    DEFAULT_MARKET_REGIME,
    DEFAULT_NEWS_DB,
    DEFAULT_NEWS_LATEST_JSON,
    DEFAULT_OFFER_MICRO_BUNDLE,
    DEFAULT_OHLCV_DB,
    DEFAULT_POD_OUTPUT_DIR,
    DEFAULT_REGIME_BUNDLE,
    DEFAULT_REGIME_TIME_BUNDLE,
    DEFAULT_SCENARIO_LEDGER_DB,
    DEFAULT_SIGNAL_BUS_DB,
    DEFAULT_TA_SHADOW_LEDGER,
    DEFAULT_TA_SHADOW_SNAPSHOT,
    HORIZON_MINUTES,
    HORIZON_SECONDS,
    MARKET_REGIME_LABELS_FA,
    MARKET_REGIMES,
    POD_HORIZONS,
    PHASE4_NEWS_POD_NAMES,
    POD_METADATA_FA,
    RESERVED_POD_NAMES,
    SCENARIO_IDS,
    SCHEMA_VERSION,
    HorizonScenarioPack,
    PodHealth,
    PodSignal,
    ScenarioItem,
    direction_from_bps,
    is_signal_expired,
    normalize_probabilities,
)


def __getattr__(name: str) -> Any:
    """Resolve a lazily re-exported submodule attribute on first access."""

    module_name = _LAZY_EXPORTS.get(name)
    if module_name is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    module = importlib.import_module(f"{__name__}.{module_name}")
    value = getattr(module, name)
    globals()[name] = value
    return value


def __dir__() -> list[str]:
    return sorted(__all__)


__all__ = [
    "AI_MODES",
    "BranchPrediction",
    "CONFLICT_STATES",
    "CORE_POD_NAMES",
    "CROSS_ASSET_FEATURE_NAMES",
    "CanonicalHorizonClock",
    "DEFAULT_BUBBLE_OFFERS_PARQUET",
    "DEFAULT_BUBBLE_SHADOW_LEDGER",
    "DEFAULT_CENTRAL_META_BUNDLE",
    "DEFAULT_DESK_HERAT_LATEST_JSON",
    "DEFAULT_DESK_XAU_LATEST_JSON",
    "DEFAULT_HERAT_BUNDLE",
    "DEFAULT_LEADLAG_BUNDLE",
    "DEFAULT_MARKET_REGIME",
    "DEFAULT_NEWS_DB",
    "DEFAULT_NEWS_LATEST_JSON",
    "DEFAULT_OFFER_MICRO_BUNDLE",
    "DEFAULT_OHLCV_DB",
    "DEFAULT_P2_SHADOW_DB",
    "DEFAULT_P2_SHADOW_LATEST_JSON",
    "DEFAULT_POD_OUTPUT_DIR",
    "DEFAULT_REGIME_BUNDLE",
    "DEFAULT_REGIME_TIME_BUNDLE",
    "DEFAULT_SCENARIO_LEDGER_DB",
    "DEFAULT_SIGNAL_BUS_DB",
    "DEFAULT_TA_SHADOW_LEDGER",
    "DEFAULT_TA_SHADOW_SNAPSHOT",
    "DESK_XAU_SCHEMA_VERSION",
    "DESK_HERAT_SCHEMA_VERSION",
    "DEFAULT_V3_EVAL_LATEST_JSON",
    "DEFAULT_V3_EVAL_LEDGER_DB",
    "EVAL_BRANCH_SPECS",
    "EvalLedgerStore",
    "HORIZON_MINUTES",
    "HORIZON_SECONDS",
    "HERAT_DECISION_REGIMES",
    "HERAT_DESK_BRANCH_IDS",
    "HERAT_DESK_DEFAULT_PRIORS",
    "HERAT_MARKET_STATES",
    "HeratDeskSynthesis",
    "HeratHorizonVerdict",
    "MARKET_REGIMES",
    "MARKET_REGIME_LABELS_FA",
    "META_POD_ORDER",
    "OFFER_RELATIONAL_FEATURE_NAMES",
    "POD_HORIZONS",
    "P2ShadowStore",
    "PHASE4_NEWS_POD_NAMES",
    "POD_METADATA_FA",
    "PURE_OFFER_BASE_COLUMNS",
    "REPLAY_CUTOFF_EPOCH",
    "RESERVED_POD_NAMES",
    "SCENARIO_IDS",
    "SCHEMA_VERSION",
    "VALIDATED_BUBBLE_WEIGHTS",
    "XAU_DESK_BRANCH_IDS",
    "XAU_DESK_DEFAULT_PRIORS",
    "XauDeskSynthesis",
    "XauHorizonVerdict",
    "HorizonScenarioPack",
    "PodHealth",
    "PodSignal",
    "ScenarioItem",
    "ScenarioLedgerStore",
    "SignalBusStore",
    "apply_central_meta_v2",
    "apply_layer2_to_scenarios",
    "build_ai_prompt_payload",
    "build_cpu_narrative_fields",
    "build_disabled_layer2_result",
    "build_eval_ledger_summary",
    "build_live_offer_stream_for_tick",
    "build_no_news_baseline_signals",
    "build_p2_shadow_dashboard_summary",
    "build_pod_dataset_from_snapshot",
    "build_reserved_xau_cloud_news_pod",
    "classify_regime_series",
    "compute_leadlag_features",
    "compute_regime_features",
    "detect_conflict",
    "direction_from_bps",
    "extract_allowed_reference_numbers",
    "extract_baseline_branches_from_tick",
    "extract_horizon_reference_numbers",
    "extract_offer_relational_features_from_tensor",
    "fit_regime_thresholds",
    "is_signal_expired",
    "load_central_meta_bundle",
    "normalize_digits",
    "normalize_probabilities",
    "open_readonly_sqlite",
    "request_gpu_ai_analysis",
    "resolve_canonical_clocks",
    "result_to_json",
    "run_all_pods",
    "run_bubble_pod",
    "run_central_layer2",
    "run_cross_asset_leadlag_pod",
    "run_eval_ledger_cycle",
    "run_global_macro_news_pod",
    "run_herat_desk_cycle",
    "run_herat_pod",
    "run_iran_news_pod",
    "run_market_regime_pod",
    "run_offer_microstructure_pod",
    "run_orderflow_rent_pod",
    "run_p2_shadow_cycle",
    "run_pod_replay_10d",
    "run_pod_replay_multifold",
    "run_price_anchor_pod",
    "run_regime_time_pod",
    "run_structure_global_pod",
    "run_xau_cloud_news_pod",
    "run_xau_desk_cycle",
    "synthesize_central_layer1",
    "synthesize_herat_desk",
    "synthesize_p2_shadow",
    "synthesize_xau_desk",
    "train_all_v2_live_bundles",
    "train_central_meta_v2_bundle",
    "train_cross_asset_leadlag_bundle",
    "train_herat_v2_live_bundle",
    "train_market_regime_bundle",
    "train_offer_microstructure_bundle",
    "train_regime_time_bundle",
    "verify_ai_scenario_narrative",
    "write_json_atomic",
]
