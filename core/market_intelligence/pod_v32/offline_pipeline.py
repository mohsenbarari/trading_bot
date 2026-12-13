"""Full offline Stage 0-4 end-to-end pipeline for the V3.2 POD candidate.

This module is 100% pure Python standard library and imports nothing from the
incumbent ``pod_orchestrator`` / ``scripts`` / ``apps`` / ``frontend`` trees and
no third-party package.  It wires the real Stage 0-4 components together from a
single :class:`OfflineCycleInput` without any manual injection of intermediate
predictions, checkpoints at mid-cycle boundaries, and resumes idempotently.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
import json
import math
import os
from pathlib import Path
import tempfile
from types import MappingProxyType
from typing import Any

from .arb_4b import (
    BlindObservationPacket,
    BlindPass1Request,
    Committee4BResult,
    FactorShiftProposal,
    IsolatedCacheStore,
    IsolatedCommitteeWorkspace,
    build_blind_pass1_request,
    run_4b_committee,
)
from .baselines import (
    BubbleBaselineMeanReversion,
    BubbleBaselineZero,
    BubbleMrRecord,
    HeratBaselineH0,
    HeratComponent,
    SettledBubbleRow,
    XauBaselineX0,
    XauReturnBar,
)
from .contracts import (
    QUANTILE_KEYS,
    CapabilityGrant,
    ConsumptionRecord,
    CycleSnapshot,
    DecisionManifest,
    DecisionSpec,
    PodMessage,
    canonical_json,
    compute_official_parity_toman,
    resolve_capability_grant,
)
from .ledger import CandidateOutcomeLedger, LedgerError
from .offer_engines import (
    EngineAOutput,
    EngineBOutput,
    OfferEngineEvent,
    extract_engine_a_features,
    extract_engine_b_features,
)
from .offer_intake import OfferIntake, QuoteDelivery
from .offer_relations import (
    OfferRelationQuote,
    OfferRelationTracker,
    OfferTransitionEvent,
)
from .oof_combiner import (
    DESK_TARGETS,
    CombinerResult,
    DeskOOFCombiner,
    FrozenDeskCombinerFit,
    SpecialistSpec,
    SpecialistTrainingRow,
)
from .pattern_migration import PatternMigrationReport, reconcile_pattern_registries
from .pillars_abshodeh import (
    AbshodehBar,
    AbshodehNewsItem,
    AbshodehNewsPillar,
    AbshodehPatternsPillar,
    AbshodehTechnicalPillar,
    AbshodehTimePillar,
    SrLevel,
    evaluate_abshodeh_pillars,
)
from .pillars_herat import (
    HeratBar,
    HeratCarryQuote,
    HeratFlowEvent,
    HeratNewsItem,
    HeratNewsPillar,
    HeratPatternsPillar,
    HeratTechnicalPillar,
    HeratTimePillar,
    HeratTapeResponse,
    HeratUsdtQuote,
    evaluate_herat_pillars,
)
from .pillars_xau import (
    DELETE_FAMILY_AND_DESCENDANTS,
    PillarBundle,
    XauBar,
    XauNewsItem,
    XauNewsPillar,
    XauTechnicalPillar,
    evaluate_xau_pillars,
)
from .settlement import ClosedBarCandidate, SettlementRecord
from .sim_4a import (
    ConditionalBubbleCurve,
    ConflictAssessment,
    LatentInnovations,
    OriginPrices,
    SharedLatentGrid,
    Trajectory4AResult,
    VenueStepMasks,
    evaluate_post_absorption_conflict,
    gaussian_fallback,
    run_4a_trajectory_cycle,
)
from .wave2_leadlag import (
    CATCHUP_MODE_ACTIVE,
    LEADLAG_MODE_TRIMMED_FUSION,
    AssetBarPoint,
    LeadLagHeadResult,
    ParityCatchup5mHead,
    UsdtHeratLeadLagHead,
    compute_dual_endpoint_return,
)
from .wave2_memory_cal import (
    CALIBRATION_STAGE_1,
    CalibrationRow,
    CanonicalMemoryEngine,
    FrozenCalibrationFit,
    MemoryDecision,
    PairedSettledOutcome,
    RegimeDispersionContext,
    StagedSessionCalibrator,
    WatchdogDecision,
    WatchdogEscalationEngine,
    build_context_message,
    build_watchdog_message,
)

HORIZONS = (30, 60, 240)
CANONICAL_HORIZON = 60
BAR_SECONDS = 300
FIT_EMBARGO_SECONDS = 86400

DESK_SPECIALISTS: Mapping[str, tuple[str, ...]] = MappingProxyType(
    {
        "XAU": ("xau_tech", "xau_news"),
        "HERAT": ("herat_tech", "herat_patterns", "herat_news", "herat_time"),
        "BUBBLE": ("abs_tech", "abs_patterns", "abs_news", "abs_time", "b0_mr"),
    }
)
_SPECIALIST_GROUPS = {
    "xau_tech": "technical",
    "xau_news": "news",
    "herat_tech": "technical",
    "herat_patterns": "patterns",
    "herat_news": "news",
    "herat_time": "time",
    "abs_tech": "technical",
    "abs_patterns": "patterns",
    "abs_news": "news",
    "abs_time": "time",
    "b0_mr": "mean_reversion",
}
_TIME_SPECIALISTS = frozenset({"herat_time", "abs_time"})


class PipelineInterruptedError(RuntimeError):
    """Raised when ``interrupt_after_stage`` fires (a resumable checkpoint)."""

    def __init__(self, stage: str, checkpoint_path: Path | str | None) -> None:
        self.stage = stage
        self.checkpoint_path = checkpoint_path
        super().__init__(f"pipeline interrupted after stage {stage!r}")


@dataclass(frozen=True)
class ConnectionAuditRecord:
    """Per-connection causal audit of one pipeline stage."""

    stage_name: str
    input_evidence_ids: tuple[str, ...]
    consumed_authority: tuple[str, ...]
    raw_effect_bps: float
    final_effect_bps: float
    note: str = ""


@dataclass(frozen=True)
class OfflineCycleInput:
    """All raw, causally-timed inputs for one offline end-to-end cycle."""

    cycle: CycleSnapshot
    decisions: Mapping[int, DecisionSpec]
    origin: OriginPrices
    raw_latest_first_readable_epoch: int
    tehran_session_id: str
    event_cluster_id: str
    masks: VenueStepMasks
    quote_deliveries: tuple[QuoteDelivery, ...]
    pattern_registry_sources: Mapping[str, Any]
    xau_bars: tuple[XauBar, ...]
    xau_return_bars: tuple[XauReturnBar, ...]
    xau_news: tuple[XauNewsItem, ...]
    herat_bars: tuple[HeratBar, ...]
    herat_flow_events: tuple[HeratFlowEvent, ...]
    herat_carry_quotes: tuple[HeratCarryQuote, ...]
    herat_usdt_quotes: tuple[HeratUsdtQuote, ...]
    herat_news: tuple[HeratNewsItem, ...]
    herat_tape_responses: tuple[HeratTapeResponse, ...]
    abshodeh_bars: tuple[AbshodehBar, ...]
    abshodeh_levels: tuple[SrLevel, ...]
    abshodeh_news: tuple[AbshodehNewsItem, ...]
    abshodeh_settled_rows: tuple[SettledBubbleRow, ...]
    abshodeh_mr_records: tuple[BubbleMrRecord, ...]
    abshodeh_pattern_delta_bps: float
    abshodeh_matched_origin_ids: tuple[str, ...]
    usdt_asset_bars: tuple[AssetBarPoint, ...]
    herat_asset_bars: tuple[AssetBarPoint, ...]
    abshodeh_asset_bars: tuple[AssetBarPoint, ...]
    memory_outcomes: tuple[PairedSettledOutcome, ...]
    dispersion_rows: tuple[dict[str, float], ...]
    latent_innovations: LatentInnovations
    verified_evidence_registry: Mapping[str, int]
    blind_packets: tuple[BlindObservationPacket, ...]
    proposals: tuple[FactorShiftProposal, ...]
    settlement_candidates: tuple[ClosedBarCandidate, ...] = ()
    shield_active: bool = False
    bazaar_closure: bool = False


@dataclass(frozen=True)
class OfflinePipelineArtifacts:
    """Cold-start fitted combiners + staged calibrator reused every tick."""

    fits: Mapping[str, FrozenDeskCombinerFit]
    calibrator_fit: FrozenCalibrationFit
    combiners: Mapping[str, DeskOOFCombiner]
    calibrator: StagedSessionCalibrator
    specialist_names: Mapping[str, tuple[str, ...]]

    def fit_for(self, desk: str) -> FrozenDeskCombinerFit:
        return self.fits[desk]

    def combiner_for(self, desk: str) -> DeskOOFCombiner:
        return self.combiners[desk]


@dataclass(frozen=True)
class OfflineCycleResult:
    """The full, audited output of one offline end-to-end cycle."""

    mode: str
    cycle_id: str
    manifest: DecisionManifest
    intake_snapshot: Any
    transitions: tuple[OfferTransitionEvent, ...]
    engine_a: EngineAOutput
    engine_b: EngineBOutput
    pattern_report: PatternMigrationReport | None
    baseline_centers_bps: Mapping[str, float]
    desk_results: Mapping[str, CombinerResult]
    desk_messages: Mapping[tuple[str, int], PodMessage]
    lead_lag: LeadLagHeadResult | None
    parity_catchup: LeadLagHeadResult | None
    memory_decision: MemoryDecision | None
    watchdog_decision: WatchdogDecision | None
    context_message: PodMessage | None
    watchdog_message: PodMessage | None
    conflict_assessment: ConflictAssessment | None
    result_4a: Trajectory4AResult
    calibrated_4a_quantiles_bps: Mapping[int, Mapping[str, float]]
    result_4b: Committee4BResult
    final_quantiles_bps: Mapping[int, Mapping[str, float]]
    settlements: Mapping[int, SettlementRecord]
    connection_audits: tuple[ConnectionAuditRecord, ...]
    ledger_consumption_count: int


def _aligned(epoch: int, step: int) -> int:
    return epoch - (epoch % step)


def _build_quote_deliveries(cutoff: int) -> tuple[QuoteDelivery, ...]:
    deliveries: list[QuoteDelivery] = []
    base = 400000.0
    count = 48
    start = cutoff - 30 * count
    for index in range(count):
        occurred = start + 30 * index
        known = occurred
        side = "BUY" if index % 2 == 0 else "SELL"
        drift = index * 18.0
        price = base + drift + (6.0 if side == "BUY" else -6.0)
        deliveries.append(
            QuoteDelivery(
                source="ABSHODEH",
                event_id=f"q-{index:03d}",
                revision_seq=1,
                delivery_id=f"d-{index:03d}",
                occurred_epoch=occurred,
                effective_known_epoch=known,
                source_sequence=index,
                message_type="QUOTE",
                side=side,
                price_toman=round(price, 4),
                quantity=float(1 + (index % 5)),
                market_class="TOMORROW",
                paper_kind="PAPER_NORMAL",
                conditional=False,
            )
        )
    return tuple(deliveries)


def _build_xau(cutoff: int):
    base_close = _aligned(cutoff, 900)
    bars = tuple(
        XauBar(
            bar_close_epoch=base_close - 900 * (30 - 1 - index),
            open=2000.0 + index * 20.0,
            high=2000.0 + index * 20.0 + 8.0,
            low=2000.0 + index * 20.0 - 4.0,
            close=2000.0 + index * 20.0 + 6.0,
            bar_seconds=900,
        )
        for index in range(30)
    )
    returns = tuple(
        XauReturnBar(
            bar_close_epoch=base_close - 300 * (28 - 1 - index),
            return_bps=1.5 + 0.25 * index,
        )
        for index in range(28)
    )
    news = (
        XauNewsItem(
            item_id="xau-news-1",
            source="NEWS",
            effective_epoch=cutoff - 900,
            observed_epoch=cutoff - 600,
            direction_bps=12.0,
            confidence=0.8,
        ),
        XauNewsItem(
            item_id="xau-news-2",
            source="CALENDAR",
            effective_epoch=cutoff - 600,
            observed_epoch=cutoff - 300,
            direction_bps=6.0,
            confidence=0.6,
        ),
    )
    return bars, returns, news


def _build_herat(cutoff: int):
    base_close = _aligned(cutoff, 300)
    bars = tuple(
        HeratBar(
            bar_close_epoch=base_close - 300 * (60 - 1 - index),
            open=300000.0 + index * 50.0,
            high=300000.0 + index * 50.0 + 30.0,
            low=300000.0 + index * 50.0 - 20.0,
            close=300000.0 + index * 50.0 + 25.0,
            bar_seconds=300,
        )
        for index in range(60)
    )
    flows = tuple(
        HeratFlowEvent(
            epoch=cutoff - 300 * (20 - index),
            side="BUY" if index % 2 == 0 else "SELL",
            quantity=float(1 + index % 4),
            price_toman=300000.0 + index * 40.0,
            event_id=f"herat-flow-{index:03d}",
        )
        for index in range(20)
    )
    carry = tuple(
        HeratCarryQuote(
            epoch=cutoff - 300 * (10 - index),
            cash_toman=300000.0 + index * 35.0,
            today_toman=300500.0 + index * 35.0,
            tomorrow_toman=301000.0 + index * 35.0,
            quote_id=f"herat-carry-{index:03d}",
        )
        for index in range(10)
    )
    usdt = tuple(
        HeratUsdtQuote(
            epoch=cutoff - 300 * (10 - index),
            price_toman=305000.0 + index * 30.0,
            quote_id=f"herat-usdt-{index:03d}",
        )
        for index in range(10)
    )
    news = (
        HeratNewsItem(
            item_id="herat-news-1",
            effective_epoch=cutoff - 900,
            observed_epoch=cutoff - 600,
            direction_bps=10.0,
            confidence=0.75,
        ),
    )
    tape = tuple(
        HeratTapeResponse(
            epoch=cutoff - 300 * (6 - index),
            channel="USDT_IRT",
            move_bps=4.0 + index,
            common_cause_ids=("cc-herat-usdt",),
        )
        for index in range(6)
    )
    return bars, flows, carry, usdt, news, tape


def _build_abshodeh(cutoff: int):
    base_close = _aligned(cutoff, 900)
    bars = tuple(
        AbshodehBar(
            bar_close_epoch=base_close - 900 * (40 - 1 - index),
            published_epoch=base_close - 900 * (40 - 1 - index) + 30,
            open=400000.0 + index * 40.0,
            high=400000.0 + index * 40.0 + 25.0,
            low=400000.0 + index * 40.0 - 15.0,
            close=400000.0 + index * 40.0 + 20.0,
            bar_seconds=900,
        )
        for index in range(40)
    )
    levels = (
        SrLevel(
            level_id="sr-1",
            price_toman=401500.0,
            touch_count=4,
            strength=0.8,
            age_sec=7200,
            normalized_distance=0.002,
            rejection_count=2,
            breakout_confirmed=True,
            retest_confirmed=True,
            sr_states=("SUPPORT_RETEST",),
            formed_epoch=cutoff - 7200,
            known_epoch=cutoff - 3600,
        ),
        SrLevel(
            level_id="sr-2",
            price_toman=398000.0,
            touch_count=3,
            strength=0.6,
            age_sec=5400,
            normalized_distance=-0.004,
            rejection_count=1,
            sr_states=("RESISTANCE_TEST",),
            formed_epoch=cutoff - 5400,
            known_epoch=cutoff - 2700,
        ),
    )
    news = (
        AbshodehNewsItem(
            item_id="abs-news-1",
            category="DOMESTIC_BULLION",
            effective_epoch=cutoff - 1200,
            observed_epoch=cutoff - 900,
            direction_bps=9.0,
            confidence=0.7,
            verified_relevance=True,
            weight=1.0,
        ),
    )
    settled = tuple(
        SettledBubbleRow(
            target_close_epoch=cutoff - 7200 - 300 * (12 - index),
            label_available_epoch=cutoff - 7200 - 300 * (12 - index) + 60,
            realized_delta_bps=float(index - 6),
            origin_bubble_bps=-52000.0 + index * 40.0,
        )
        for index in range(12)
    )
    mr_records = tuple(
        BubbleMrRecord(
            target_close_epoch=cutoff - FIT_EMBARGO_SECONDS - 600 * (24 - index),
            label_available_epoch=cutoff - FIT_EMBARGO_SECONDS - 600 * (24 - index) + 60,
            realized_delta_bps=float(24 - index),
            origin_bubble_bps=-50000.0 + index * 90.0,
            tehran_session_id=f"sess-mr-{index:02d}",
        )
        for index in range(24)
    )
    return bars, levels, news, settled, mr_records


def _build_asset_bars(cutoff: int, base: float, step: float) -> tuple[AssetBarPoint, ...]:
    base_close = _aligned(cutoff, 300)
    return tuple(
        AssetBarPoint(
            bar_close_epoch=base_close - 300 * (6 - index),
            available_epoch=base_close - 300 * (6 - index) + 10,
            close=base + index * step,
        )
        for index in range(7)
    )


def _build_memory_outcomes(cutoff: int) -> tuple[PairedSettledOutcome, ...]:
    return tuple(
        PairedSettledOutcome(
            outcome_id=f"mem-{index:03d}",
            channel="slow",
            origin_close_epoch=cutoff - 3600 - 1800 * index,
            target_close_epoch=cutoff - 1800 - 1800 * index,
            label_available_epoch=cutoff - 1200 - 1800 * index,
            settlement_status="EXACT",
            exact_eligible=True,
            tehran_session_id=f"sess-mem-{index:02d}",
            event_cluster_id=f"cluster-mem-{index:02d}",
            candidate_loss=1.0,
            control_loss=3.0,
            raw_signal_bps=4.0,
        )
        for index in range(24)
    )


def _build_dispersion_rows() -> tuple[dict[str, float], ...]:
    return tuple(
        {
            "dispersion_bps": 2.0 + index * 0.1,
            "iqr_bps": 1.5 + index * 0.05,
            "entropy": 0.5 + index * 0.01,
        }
        for index in range(30)
    )


def build_canonical_offline_cycle_input(
    *,
    origin_close_epoch: int = 1797159600,
    cycle_id: str = "offline-e2e-cycle",
    num_paths: int = 16,
    quote_deliveries: Sequence[QuoteDelivery] | None = None,
    proposals: Sequence[FactorShiftProposal] | None = None,
    settlement_candidates: Sequence[ClosedBarCandidate] | None = None,
    **overrides: Any,
) -> OfflineCycleInput:
    """Build a deterministic, rich, causally-timed end-to-end fixture."""

    origin_epoch = int(origin_close_epoch)
    cutoff = origin_epoch - 600
    cycle = CycleSnapshot.build(
        cycle_id,
        {
            "offer": "rev-offline-1",
            "xau": "rev-offline-1",
            "herat": "rev-offline-1",
            "bubble": "rev-offline-1",
        },
        clock_basis="closed_bar",
        calendar_version="v32-native-1",
        information_cutoff_epoch=cutoff,
    )
    decisions = {
        horizon: DecisionSpec(
            decision_id=f"dec-offline-{horizon}",
            cycle_id=cycle_id,
            horizon_minutes=horizon,
            origin_close_epoch=origin_epoch,
            target_close_epoch=origin_epoch + 60 * horizon,
            decision_deadline_epoch=origin_epoch + 300,
        )
        for horizon in HORIZONS
    }
    all_open = (True,) * 48
    masks = VenueStepMasks(
        xau_open=all_open, herat_open=all_open, tehran_open=all_open
    )
    xau_bars, xau_returns, xau_news = _build_xau(cutoff)
    herat = _build_herat(cutoff)
    abs_bars, abs_levels, abs_news, abs_settled, abs_mr = _build_abshodeh(cutoff)
    grid = SharedLatentGrid(cycle_id, origin_epoch, int(num_paths), "offline-e2e")
    innovations = gaussian_fallback(
        grid, ((4.0, 0.0, 0.0), (0.0, 4.0, 0.0), (0.0, 0.0, 0.5))
    )
    registry = {
        "ev-xau-1": cutoff - 1200,
        "ev-bubble-1": cutoff - 900,
        "ev-herat-1": cutoff - 900,
    }
    blind = (
        BlindObservationPacket(
            cycle_id=cycle_id,
            as_of_epoch=cutoff,
            xau_spot=2400.0,
            herat_toman=300000.0,
            abshodeh_toman=400000.0,
            venue_states={"XAU": "OPEN", "HERAT": "OPEN", "BUBBLE": "OPEN"},
            buy_count_5m=3,
            sell_count_5m=2,
            opposing_age_sec=(120, 240, 360),
            has_opposing_mask=(True, True, False),
            valid_elapsed_mask=(True, True, True),
        ),
    )
    default_proposals = (
        FactorShiftProposal(
            proposal_id="prop-offline-1",
            cycle_id=cycle_id,
            decision_id=decisions[CANONICAL_HORIZON].decision_id,
            emitted_epoch=origin_epoch,
            consumed_epoch=origin_epoch + 60,
            target_factor="XAU",
            factor_shifts_bps={"XAU": 6.0},
            incremental_evidence_ids=("ev-xau-1",),
            branch="catalyst",
        ),
    )
    fields: dict[str, Any] = {
        "cycle": cycle,
        "decisions": decisions,
        "origin": OriginPrices(2400.0, 300000.0, 400000.0),
        "raw_latest_first_readable_epoch": cutoff,
        "tehran_session_id": "sess-offline-1",
        "event_cluster_id": "cluster-offline-1",
        "masks": masks,
        "quote_deliveries": tuple(
            quote_deliveries
            if quote_deliveries is not None
            else _build_quote_deliveries(cutoff)
        ),
        "pattern_registry_sources": {},
        "xau_bars": xau_bars,
        "xau_return_bars": xau_returns,
        "xau_news": xau_news,
        "herat_bars": herat[0],
        "herat_flow_events": herat[1],
        "herat_carry_quotes": herat[2],
        "herat_usdt_quotes": herat[3],
        "herat_news": herat[4],
        "herat_tape_responses": herat[5],
        "abshodeh_bars": abs_bars,
        "abshodeh_levels": abs_levels,
        "abshodeh_news": abs_news,
        "abshodeh_settled_rows": abs_settled,
        "abshodeh_mr_records": abs_mr,
        "abshodeh_pattern_delta_bps": 3.5,
        "abshodeh_matched_origin_ids": ("q-040", "q-042", "q-044"),
        "usdt_asset_bars": _build_asset_bars(cutoff, 305000.0, 40.0),
        "herat_asset_bars": _build_asset_bars(cutoff, 301000.0, 30.0),
        "abshodeh_asset_bars": _build_asset_bars(cutoff, 402000.0, 35.0),
        "memory_outcomes": _build_memory_outcomes(cutoff),
        "dispersion_rows": _build_dispersion_rows(),
        "latent_innovations": innovations,
        "verified_evidence_registry": registry,
        "blind_packets": blind,
        "proposals": tuple(
            proposals if proposals is not None else default_proposals
        ),
        "settlement_candidates": tuple(settlement_candidates or ()),
        "shield_active": False,
        "bazaar_closure": False,
    }
    for key, value in overrides.items():
        if key not in fields:
            raise TypeError(f"unknown OfflineCycleInput override {key!r}")
        fields[key] = value
    return OfflineCycleInput(**fields)


def _specialist_specs(desk: str) -> tuple[SpecialistSpec, ...]:
    specs: list[SpecialistSpec] = []
    for name in DESK_SPECIALISTS[desk]:
        specs.append(
            SpecialistSpec(
                name=name,
                group=_SPECIALIST_GROUPS[name],
                participates_in_directional_vote=name not in _TIME_SPECIALISTS,
                is_time=name in _TIME_SPECIALISTS,
                evidence_ids=(f"ev-{name}",),
            )
        )
    return tuple(specs)


def _training_rows(desk: str, fit_cutoff: int) -> list[SpecialistTrainingRow]:
    names = DESK_SPECIALISTS[desk]
    desk_index = tuple(DESK_SPECIALISTS).index(desk)
    boundary = fit_cutoff - FIT_EMBARGO_SECONDS - 300
    rows: list[SpecialistTrainingRow] = []
    for row_index in range(16):
        signals: dict[str, float] = {}
        target = 2.5
        for spec_index, name in enumerate(names):
            value = 1.0 + (
                (row_index * (spec_index + 2) + spec_index * spec_index + desk_index) % 7
            ) / 2.0
            signals[name] = value
            target += 0.04 * (spec_index + 1) * value
        target_close = boundary - 60 * (16 - row_index)
        rows.append(
            SpecialistTrainingRow(
                target_close_epoch=target_close,
                label_available_epoch=target_close + 30,
                baseline_p50_bps=0.0,
                realized_delta_bps=round(target, 6),
                specialist_signals=signals,
            )
        )
    return rows


def _calibration_rows(fit_cutoff: int) -> list[CalibrationRow]:
    boundary = fit_cutoff - FIT_EMBARGO_SECONDS - 300
    rows: list[CalibrationRow] = []
    for horizon in HORIZONS:
        for session in range(120):
            target_close = boundary - 600 * (120 - session)
            rows.append(
                CalibrationRow(
                    row_id=f"cal-{horizon}-{session:03d}",
                    horizon_minutes=horizon,
                    venue_state="OPEN",
                    regime="NEUTRAL",
                    tehran_session_id=f"cal-sess-{session:03d}",
                    target_close_epoch=target_close,
                    label_available_epoch=target_close + 30,
                    predicted_bps=0.0,
                    realized_bps=1.5,
                )
            )
    return rows


def fit_offline_pipeline_artifacts(
    *, fit_cutoff_epoch: int, seed: int = 7
) -> OfflinePipelineArtifacts:
    """Cold-start fit of the three desk combiners and the staged calibrator."""

    cutoff = int(fit_cutoff_epoch)
    fits: dict[str, FrozenDeskCombinerFit] = {}
    combiners: dict[str, DeskOOFCombiner] = {}
    for offset, desk in enumerate(DESK_SPECIALISTS):
        combiner = DeskOOFCombiner(desk, min_sigma_bps=0.0)
        fit = combiner.fit(
            _training_rows(desk, cutoff + offset * 60),
            fit_cutoff_epoch=cutoff,
            specialists=_specialist_specs(desk),
            lam=0.5,
            total_weight_cap=1.0,
        )
        combiners[desk] = combiner
        fits[desk] = fit
    calibrator_grant = resolve_capability_grant(
        ("scale",), declared_capabilities=("scale",)
    )
    calibrator = StagedSessionCalibrator(capabilities=calibrator_grant)
    calibrator_fit = calibrator.fit(
        _calibration_rows(cutoff), fit_cutoff_epoch=cutoff
    )
    return OfflinePipelineArtifacts(
        fits=MappingProxyType(fits),
        calibrator_fit=calibrator_fit,
        combiners=MappingProxyType(combiners),
        calibrator=calibrator,
        specialist_names=DESK_SPECIALISTS,
    )


def _write_checkpoint(path: Path | str | None, payload: Mapping[str, Any]) -> None:
    if path is None:
        return
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.with_name(target.name + ".tmp")
    temporary.write_text(canonical_json(dict(payload)), encoding="utf-8")
    os.replace(temporary, target)


def _sigma_from_quantiles(quantiles: Mapping[str, float]) -> float:
    spread = float(quantiles["P90"]) - float(quantiles["P10"])
    return max(1.0, spread / 2.5631031310892007)


def _desk_pillars(
    cycle_input: OfflineCycleInput,
    engine_a: EngineAOutput,
    engine_b: EngineBOutput,
) -> tuple[dict[str, dict[str, float]], dict[str, tuple[str, ...]]]:
    cutoff = cycle_input.cycle.information_cutoff_epoch
    origin_epoch = cycle_input.decisions[CANONICAL_HORIZON].origin_close_epoch
    signals: dict[str, dict[str, float]] = {}
    evidence: dict[str, tuple[str, ...]] = {}

    xau_tech = XauTechnicalPillar().evaluate(
        cutoff_epoch=cutoff, bars=cycle_input.xau_bars
    )
    xau_news = XauNewsPillar().evaluate(
        cutoff_epoch=cutoff, news_items=cycle_input.xau_news
    )
    evaluate_xau_pillars(xau_tech, xau_news)
    signals["XAU"] = {"xau_tech": xau_tech.delta_bps, "xau_news": xau_news.delta_bps}
    evidence["XAU"] = tuple(
        sorted(set(xau_tech.evidence_ids) | set(xau_news.evidence_ids))
    )

    herat_tech = HeratTechnicalPillar().evaluate(
        cutoff_epoch=cutoff, bars=cycle_input.herat_bars
    )
    herat_patterns = HeratPatternsPillar().evaluate(
        cutoff_epoch=cutoff,
        flow_events=cycle_input.herat_flow_events,
        carry_quotes=cycle_input.herat_carry_quotes,
        usdt_quotes=cycle_input.herat_usdt_quotes,
    )
    herat_news = HeratNewsPillar().evaluate(
        cutoff_epoch=cutoff,
        news_items=cycle_input.herat_news,
        tape_responses=cycle_input.herat_tape_responses,
    )
    herat_time = HeratTimePillar().evaluate(
        origin_epoch=origin_epoch, horizon_minutes=CANONICAL_HORIZON, time_mode="none"
    )
    evaluate_herat_pillars([herat_tech, herat_patterns, herat_news, herat_time])
    signals["HERAT"] = {
        "herat_tech": herat_tech.delta_bps,
        "herat_patterns": herat_patterns.delta_bps,
        "herat_news": herat_news.delta_bps,
        "herat_time": herat_time.delta_bps,
    }
    herat_ev = set()
    for contribution in (herat_tech, herat_patterns, herat_news, herat_time):
        herat_ev.update(contribution.evidence_ids)
    evidence["HERAT"] = tuple(sorted(herat_ev))

    abs_tech = AbshodehTechnicalPillar().evaluate(
        cutoff_epoch=cutoff,
        bars=cycle_input.abshodeh_bars,
        levels=cycle_input.abshodeh_levels,
    )
    abs_patterns = AbshodehPatternsPillar().evaluate(
        engine_a=engine_a,
        engine_b=engine_b,
        matched_origin_ids=cycle_input.abshodeh_matched_origin_ids,
        pattern_delta_bps=cycle_input.abshodeh_pattern_delta_bps,
        pattern_evidence_ids=cycle_input.abshodeh_matched_origin_ids,
    )
    abs_news = AbshodehNewsPillar().evaluate(
        cutoff_epoch=cutoff, news_items=cycle_input.abshodeh_news
    )
    abs_time = AbshodehTimePillar().evaluate(
        origin_epoch=origin_epoch, horizon_minutes=CANONICAL_HORIZON, time_mode="none"
    )
    evaluate_abshodeh_pillars([abs_tech, abs_patterns, abs_news, abs_time])
    signals["BUBBLE"] = {
        "abs_tech": abs_tech.delta_bps,
        "abs_patterns": abs_patterns.delta_bps,
        "abs_news": abs_news.delta_bps,
        "abs_time": abs_time.delta_bps,
    }
    abs_ev = set()
    for contribution in (abs_tech, abs_patterns, abs_news, abs_time):
        abs_ev.update(contribution.evidence_ids)
    evidence["BUBBLE"] = tuple(sorted(abs_ev))
    return signals, evidence






def _to_engine_event(index: int, transition: OfferTransitionEvent) -> OfferEngineEvent:
    effective = (
        transition.occurred_epoch
        if transition.effective_known_epoch is None
        else int(transition.effective_known_epoch)
    )
    return OfferEngineEvent(
        occurred_epoch=transition.occurred_epoch,
        effective_known_epoch=effective,
        source_sequence=transition.source_sequence,
        event_id=transition.event_id or f"tr-{index:05d}",
        side=transition.trigger_side,
        price_toman=transition.price_toman,
        quantity=transition.quantity,
        submarket=transition.submarket,
        paper_kind=transition.paper_kind,
        gap=transition.gap_depth,
        gap_previous=transition.gap_previous,
        state_current=transition.state_current,
        state_previous=transition.state_previous,
        motion=transition.motion,
        exact_eq=transition.exact_eq,
        availability=transition.reference_availability,
        invalid_price=transition.invalid_price,
        actual_spread_change=transition.actual_spread_change,
        repeat_contact_count_at_level=transition.repeat_contact_count_at_level,
        distinct_opposing_updates=transition.distinct_opposing_updates,
        causal_age_of_opposing_sec=transition.causal_age_of_opposing_sec,
        inverted_event_share=transition.inverted_event_share,
        observed_extrema_gap=transition.observed_extrema_gap,
        conditional=transition.conditional,
    )


_H0_COMPONENTS = MappingProxyType(
    {
        "ta": HeratComponent(2.0, 1.5),
        "pattern_usdt": HeratComponent(-1.0, 1.0),
        "news": HeratComponent(0.5, 2.0),
    }
)


def _blind_provider(
    blind_response_fn: Callable[[BlindPass1Request], str] | None,
    request: BlindPass1Request,
) -> str:
    """Deterministic offline pass-1 provider (no real HTTP call ever)."""

    if blind_response_fn is not None:
        return blind_response_fn(request)
    return canonical_json({"ack": True, "prompt_version": request.prompt_version})



def run_offline_cycle(
    cycle_input: OfflineCycleInput,
    *,
    artifacts: OfflinePipelineArtifacts | None = None,
    ledger_path: Path | str | None = None,
    mode: str = "candidate",
    authorized_by_desk: Mapping[str, Mapping[str, bool]] | None = None,
    committee_capabilities: CapabilityGrant | None = None,
    verified_evidence_registry: Mapping[str, int] | None = None,
    blind_response_fn: Callable[[BlindPass1Request], str] | None = None,
    cache_store: IsolatedCacheStore | None = None,
    workspace: IsolatedCommitteeWorkspace | None = None,
    checkpoint_path: Path | str | None = None,
    interrupt_after_stage: str | None = None,
    pillar_removals: Mapping[str, Sequence[str]] | None = None,
) -> OfflineCycleResult:
    """Run the full offline Stage 0-4 chain from raw inputs to settlement."""

    if mode not in ("candidate", "baseline"):
        raise ValueError(f"unknown mode {mode!r}")
    if not isinstance(cycle_input, OfflineCycleInput):
        raise TypeError("cycle_input must be an OfflineCycleInput")
    cycle = cycle_input.cycle
    decisions = dict(cycle_input.decisions)
    cutoff = cycle.information_cutoff_epoch
    manifest = DecisionManifest(
        cycle, decisions, cycle_input.raw_latest_first_readable_epoch
    )
    artifacts = artifacts or fit_offline_pipeline_artifacts(fit_cutoff_epoch=cutoff)
    registry = dict(
        cycle_input.verified_evidence_registry
        if verified_evidence_registry is None
        else verified_evidence_registry
    )
    removals_map = {
        str(desk): tuple(str(name) for name in names)
        for desk, names in (pillar_removals or {}).items()
    }
    cache_store = cache_store or IsolatedCacheStore()
    workspace = workspace or IsolatedCommitteeWorkspace()

    temporary_dir: tempfile.TemporaryDirectory[str] | None = None
    if ledger_path is None:
        temporary_dir = tempfile.TemporaryDirectory(prefix="v32-offline-ledger-")
        ledger_file = Path(temporary_dir.name) / "offline_ledger.db"
    else:
        ledger_file = Path(ledger_path)
    ledger = CandidateOutcomeLedger(ledger_file)
    audits: list[ConnectionAuditRecord] = []
    try:
        ledger.record_cycle(cycle, cycle_input.raw_latest_first_readable_epoch)
        origin = cycle_input.origin
        parity = compute_official_parity_toman(origin.xau_usd, origin.herat_toman)
        origin_bubble = 10000.0 * math.log(origin.abshodeh_toman / parity)
        for decision in decisions.values():
            ledger.record_decision(
                decision,
                origin_abshodeh_toman=origin.abshodeh_toman,
                origin_herat_toman=origin.herat_toman,
                origin_xauusd=origin.xau_usd,
                origin_parity_toman=parity,
                origin_bubble_bps=origin_bubble,
                tehran_session_id=cycle_input.tehran_session_id,
                event_cluster_id=cycle_input.event_cluster_id,
            )
        # __A2__
        intake = OfferIntake()
        for delivery in cycle_input.quote_deliveries:
            intake.ingest(delivery)
        intake_snapshot = intake.as_of(cutoff)
        intake.reconcile_counts(cutoff)

        by_delivery = {
            delivery.delivery_id: delivery
            for delivery in cycle_input.quote_deliveries
        }
        relation_quotes: list[OfferRelationQuote] = []
        for offer in intake_snapshot.offers:
            if offer.price_toman is None:
                continue
            if offer.effective_known_epoch > cutoff or offer.occurred_epoch > cutoff:
                continue
            side = str(offer.side).upper()
            if side not in ("BUY", "SELL"):
                continue
            source_delivery = by_delivery.get(offer.delivery_id)
            paper_kind = (
                source_delivery.paper_kind
                if source_delivery is not None
                else "PAPER_NORMAL"
            )
            conditional = (
                source_delivery.conditional
                if source_delivery is not None
                else False
            )
            relation_quotes.append(
                OfferRelationQuote(
                    occurred_epoch=offer.occurred_epoch,
                    side=side,
                    price_toman=float(offer.price_toman),
                    effective_known_epoch=offer.effective_known_epoch,
                    source_sequence=offer.source_sequence,
                    event_id=offer.event_id,
                    quantity=float(offer.quantity or 1.0),
                    submarket="SPOT",
                    paper_kind=paper_kind,
                    conditional=conditional,
                )
            )
        tracker = OfferRelationTracker()
        transitions = tracker.process_batch(relation_quotes)
        engine_events = tuple(
            _to_engine_event(index, transition)
            for index, transition in enumerate(transitions)
        )
        engine_a = extract_engine_a_features(engine_events, cutoff_epoch=cutoff)
        engine_b = extract_engine_b_features(engine_events, cutoff_epoch=cutoff)
        pattern_report = (
            reconcile_pattern_registries(cycle_input.pattern_registry_sources)
            if cycle_input.pattern_registry_sources
            else None
        )
        audits.append(
            ConnectionAuditRecord(
                stage_name="intake_relations_engines",
                input_evidence_ids=tuple(
                    sorted(transition.event_id for transition in transitions)
                ),
                consumed_authority=("center",),
                raw_effect_bps=float(engine_a.event_count),
                final_effect_bps=float(engine_b.event_count),
                note=f"offers={intake_snapshot.total_received}",
            )
        )
        if interrupt_after_stage == "intake":
            _write_checkpoint(
                checkpoint_path,
                {
                    "stage_completed": "intake",
                    "cycle_id": cycle.cycle_id,
                    "transitions": len(transitions),
                    "engine_a_events": engine_a.event_count,
                    "engine_b_events": engine_b.event_count,
                },
            )
            raise PipelineInterruptedError("intake", checkpoint_path)

        baselines: dict[int, dict[str, Any]] = {}
        b0mr_fit = BubbleBaselineMeanReversion().fit(
            cycle_input.abshodeh_mr_records, fit_cutoff_epoch=cutoff
        )
        for horizon, decision in decisions.items():
            baselines[horizon] = {
                "X0": XauBaselineX0().predict(
                    cycle, decision, cycle_input.xau_return_bars
                ),
                "H0": HeratBaselineH0().predict(cycle, decision, _H0_COMPONENTS),
                "B0_zero": BubbleBaselineZero().predict(
                    cycle, decision, cycle_input.abshodeh_settled_rows
                ),
                "B0_mr": BubbleBaselineMeanReversion().predict(
                    b0mr_fit, cycle, decision, origin_bubble_bps=origin_bubble
                ),
            }
        canonical = baselines[CANONICAL_HORIZON]
        baseline_centers = {
            "X0": float(canonical["X0"].quantiles_bps["P50"]),
            "H0": float(canonical["H0"].quantiles_bps["P50"]),
            "B0_zero": float(canonical["B0_zero"].quantiles_bps["P50"]),
            "B0_mr": float(canonical["B0_mr"].quantiles_bps["P50"]),
        }
        # __A2b__
        pillar_signals, pillar_evidence = _desk_pillars(
            cycle_input, engine_a, engine_b
        )
        desk_results: dict[str, CombinerResult] = {}
        desk_messages: dict[tuple[str, int], PodMessage] = {}
        for desk in ("XAU", "HERAT", "BUBBLE"):
            combiner = artifacts.combiner_for(desk)
            fit = artifacts.fit_for(desk)
            removal_names = removals_map.get(desk, ())
            for horizon, decision in decisions.items():
                base_signals = dict(pillar_signals[desk])
                if desk == "BUBBLE":
                    base_signals["b0_mr"] = float(
                        baselines[horizon]["B0_mr"].quantiles_bps["P50"]
                    ) - float(baselines[horizon]["B0_zero"].quantiles_bps["P50"])
                for name in removal_names:
                    base_signals[name] = 0.0
                baseline_key = {
                    "XAU": "X0",
                    "HERAT": "H0",
                    "BUBBLE": "B0_zero",
                }[desk]
                baseline_out = baselines[horizon][baseline_key]
                if mode == "baseline":
                    authorized: Mapping[str, bool] | None = {
                        name: False for name in artifacts.specialist_names[desk]
                    }
                    active_removals: tuple[str, ...] = ()
                    deletion_mode = None
                elif authorized_by_desk is not None:
                    authorized = {
                        name: bool(
                            authorized_by_desk.get(desk, {}).get(name, False)
                        )
                        for name in artifacts.specialist_names[desk]
                    }
                    active_removals = removal_names
                    deletion_mode = (
                        DELETE_FAMILY_AND_DESCENDANTS if removal_names else None
                    )
                else:
                    authorized = None
                    active_removals = removal_names
                    deletion_mode = (
                        DELETE_FAMILY_AND_DESCENDANTS if removal_names else None
                    )
                result = combiner.predict(
                    fit,
                    origin_epoch=decision.origin_close_epoch,
                    baseline_p50_bps=float(baseline_out.quantiles_bps["P50"]),
                    baseline_sigma_bps=_sigma_from_quantiles(
                        baseline_out.quantiles_bps
                    ),
                    specialist_signals=base_signals,
                    authorized=authorized,
                    removals=active_removals,
                    deletion_mode=deletion_mode,
                    cycle=cycle,
                    decision=decision,
                )
                desk_messages[(desk, horizon)] = result.message
                if horizon == CANONICAL_HORIZON:
                    desk_results[desk] = result
        if interrupt_after_stage == "desks":
            _write_checkpoint(
                checkpoint_path,
                {
                    "stage_completed": "desks",
                    "cycle_id": cycle.cycle_id,
                    "desk_p50_bps": {
                        desk: desk_results[desk].p50_bps for desk in desk_results
                    },
                },
            )
            raise PipelineInterruptedError("desks", checkpoint_path)
        # __A3__
        curve = ConditionalBubbleCurve(
            flat_p50_bps=float(desk_results["BUBBLE"].p50_bps),
            beta_up=-0.4,
            beta_down=-0.4,
        )
        lead_lag = parity_catchup = None
        memory_decision = watchdog_decision = None
        context_message = watchdog_message = None
        conflict_assessment = None
        if mode == "candidate":
            wave_grant = resolve_capability_grant(
                ("center",), declared_capabilities=("center",)
            )
            usdt_return = compute_dual_endpoint_return(
                cycle_input.usdt_asset_bars,
                query_epoch=cutoff,
                information_cutoff_epoch=cutoff,
            )
            herat_return = compute_dual_endpoint_return(
                cycle_input.herat_asset_bars,
                query_epoch=cutoff,
                information_cutoff_epoch=cutoff,
            )
            abshodeh_return = compute_dual_endpoint_return(
                cycle_input.abshodeh_asset_bars,
                query_epoch=cutoff,
                information_cutoff_epoch=cutoff,
            )
            lead_lag = UsdtHeratLeadLagHead(
                mode=LEADLAG_MODE_TRIMMED_FUSION, capabilities=wave_grant
            ).evaluate(
                usdt_return=usdt_return,
                herat_return=herat_return,
                h0_center_bps=baseline_centers["H0"],
            )
            parity_catchup = ParityCatchup5mHead(
                mode=CATCHUP_MODE_ACTIVE, capabilities=wave_grant
            ).evaluate(
                usdt_return=usdt_return,
                herat_return=herat_return,
                abshodeh_return=abshodeh_return,
                xau_return=None,
                xau_closed=True,
                b0_mr_center_bps=baseline_centers["B0_mr"],
            )
            memory_decision = CanonicalMemoryEngine(
                capabilities=wave_grant
            ).evaluate(
                cycle_input.memory_outcomes,
                cutoff_epoch=cutoff,
                channel="slow",
                strict=False,
            )
            rows = cycle_input.dispersion_rows
            count = len(rows) or 1
            context = RegimeDispersionContext(
                regime="NEUTRAL",
                n_rows=len(rows),
                n_sessions=len(rows),
                dispersion_bps=math.fsum(
                    float(row.get("dispersion_bps", 0.0)) for row in rows
                )
                / count,
                iqr_bps=math.fsum(float(row.get("iqr_bps", 0.0)) for row in rows)
                / count,
                entropy=math.fsum(float(row.get("entropy", 0.0)) for row in rows)
                / count,
            )
            context_message = build_context_message(
                cycle=cycle,
                decision=decisions[CANONICAL_HORIZON],
                artifact_id="pod_v32.context",
                context=context,
            )
            watchdog_decision = WatchdogEscalationEngine().evaluate(latency_ms=0.0)
            watchdog_message = build_watchdog_message(
                cycle=cycle,
                decision=decisions[CANONICAL_HORIZON],
                artifact_id="pod_v32.watchdog",
                decision_result=watchdog_decision,
            )
            conflict_assessment = evaluate_post_absorption_conflict(
                tested_evidence_id="ev-bubble-1",
                reference_curve=curve,
                tested_bubble_observation_bps=float(
                    desk_results["BUBBLE"].p50_bps
                ),
                parity_forecast_bps=0.0,
                remaining_edge_bps=abs(float(desk_results["BUBBLE"].p50_bps)),
                conflict_threshold_bps=10.0,
                min_calibrated_edge_bps=5.0,
            )
        # __A3a2__
        result_4a = run_4a_trajectory_cycle(
            cycle=cycle,
            decisions=decisions,
            origin=origin,
            masks=cycle_input.masks,
            curve=curve,
            innovations=cycle_input.latent_innovations,
            messages=desk_messages,
            shield_active=cycle_input.shield_active,
            bazaar_closure=cycle_input.bazaar_closure,
        )
        audits.append(
            ConnectionAuditRecord(
                stage_name="4a_trajectory",
                input_evidence_ids=tuple(
                    sorted(
                        {
                            evidence
                            for ids in pillar_evidence.values()
                            for evidence in ids
                        }
                    )
                ),
                consumed_authority=("center", "scale"),
                raw_effect_bps=float(
                    result_4a.horizon_quantiles_bps[CANONICAL_HORIZON]["P50"]
                ),
                final_effect_bps=float(
                    result_4a.horizon_quantiles_bps[CANONICAL_HORIZON]["P50"]
                ),
                note=f"consumptions={len(result_4a.consumption_records)}",
            )
        )
        if interrupt_after_stage == "4a":
            _write_checkpoint(
                checkpoint_path,
                {
                    "stage_completed": "4a",
                    "cycle_id": cycle.cycle_id,
                    "p50_bps": result_4a.horizon_quantiles_bps[
                        CANONICAL_HORIZON
                    ]["P50"],
                },
            )
            raise PipelineInterruptedError("4a", checkpoint_path)
        calibrated: dict[int, Mapping[str, float]] = {}
        for horizon, quantiles in result_4a.horizon_quantiles_bps.items():
            calibration = artifacts.calibrator.calibrate(
                quantiles,
                fit=artifacts.calibrator_fit,
                horizon_minutes=horizon,
                venue_state="OPEN",
                regime="NEUTRAL",
                origin_epoch=decisions[horizon].origin_close_epoch,
            )
            calibrated[horizon] = MappingProxyType(dict(calibration.quantiles_bps))
        # __A3b__
        if mode == "baseline":
            committee_grant = resolve_capability_grant(
                (), declared_capabilities=()
            )
            active_proposals: tuple[FactorShiftProposal, ...] = ()
        else:
            committee_grant = committee_capabilities or resolve_capability_grant(
                (), declared_capabilities=()
            )
            active_proposals = tuple(cycle_input.proposals)
        for packet in cycle_input.blind_packets:
            request = build_blind_pass1_request(packet)
            if cache_store.lookup(request) is None:
                cache_store.record(request, _blind_provider(blind_response_fn, request))

        def _cached_blind(request: BlindPass1Request) -> str:
            cached = cache_store.lookup(request)
            if cached is not None:
                return cached
            response = _blind_provider(blind_response_fn, request)
            cache_store.record(request, response)
            return response

        result_4b = run_4b_committee(
            result_4a=result_4a,
            cycle=cycle,
            decisions=decisions,
            proposals=active_proposals,
            capabilities=committee_grant,
            verified_evidence_registry=registry,
            blind_packets=cycle_input.blind_packets,
            blind_response_fn=_cached_blind,
            workspace=workspace,
        )
        recorded: set[str] = set()

        def _record_prediction(message: PodMessage, *, strict: bool) -> None:
            if message.quantiles_bps is None or message.artifact_id in recorded:
                return
            recorded.add(message.artifact_id)
            if ledger.prediction_exists(message.artifact_id):
                return
            try:
                ledger.record_prediction(message)
            except LedgerError:
                if strict:
                    raise

        for message in desk_messages.values():
            _record_prediction(message, strict=True)
        for record in result_4a.consumption_records:
            if not ledger.consumption_exists(record):
                ledger.record_consumption(record)
        for record in result_4b.consumption_records:
            if not ledger.consumption_exists(record):
                ledger.record_consumption(record)
        for message in result_4b.messages.values():
            _record_prediction(message, strict=False)

        settlements: dict[int, SettlementRecord] = {}
        if cycle_input.settlement_candidates:
            for horizon, decision in decisions.items():
                settlements[horizon] = ledger.record_settlement(
                    decision.decision_id,
                    candidates=cycle_input.settlement_candidates,
                )

        final_quantiles = MappingProxyType(
            {
                horizon: MappingProxyType(dict(quantiles))
                for horizon, quantiles in result_4b.final_quantiles_bps.items()
            }
        )
        if checkpoint_path is not None and interrupt_after_stage is None:
            _write_checkpoint(
                checkpoint_path,
                {
                    "stage_completed": "COMPLETED",
                    "cycle_id": cycle.cycle_id,
                    "final_p50_bps": {
                        horizon: quantiles["P50"]
                        for horizon, quantiles in final_quantiles.items()
                    },
                },
            )
        audits.append(
            ConnectionAuditRecord(
                stage_name="4b_committee",
                input_evidence_ids=tuple(sorted(registry)),
                consumed_authority=tuple(
                    sorted(committee_grant.effective_permissions)
                ),
                raw_effect_bps=float(
                    result_4a.horizon_quantiles_bps[CANONICAL_HORIZON]["P50"]
                ),
                final_effect_bps=float(
                    final_quantiles[CANONICAL_HORIZON]["P50"]
                ),
                note=f"proposals={len(active_proposals)}",
            )
        )
        return OfflineCycleResult(
            mode=mode,
            cycle_id=cycle.cycle_id,
            manifest=manifest,
            intake_snapshot=intake_snapshot,
            transitions=tuple(transitions),
            engine_a=engine_a,
            engine_b=engine_b,
            pattern_report=pattern_report,
            baseline_centers_bps=MappingProxyType(dict(baseline_centers)),
            desk_results=MappingProxyType(dict(desk_results)),
            desk_messages=MappingProxyType(dict(desk_messages)),
            lead_lag=lead_lag,
            parity_catchup=parity_catchup,
            memory_decision=memory_decision,
            watchdog_decision=watchdog_decision,
            context_message=context_message,
            watchdog_message=watchdog_message,
            conflict_assessment=conflict_assessment,
            result_4a=result_4a,
            calibrated_4a_quantiles_bps=MappingProxyType(dict(calibrated)),
            result_4b=result_4b,
            final_quantiles_bps=final_quantiles,
            settlements=MappingProxyType(dict(settlements)),
            connection_audits=tuple(audits),
            ledger_consumption_count=ledger.consumption_count(),
        )
    finally:
        ledger.close()
        if temporary_dir is not None:
            temporary_dir.cleanup()


def run_offline_ablation(
    cycle_input: OfflineCycleInput,
    *,
    artifacts: OfflinePipelineArtifacts,
    desk: str,
    specialist_to_zero: str,
) -> dict[str, Any]:
    """Baseline vs single-specialist-disabled candidate comparison."""

    if desk not in artifacts.specialist_names:
        raise ValueError(f"unknown desk {desk!r}")
    if specialist_to_zero not in artifacts.specialist_names[desk]:
        raise ValueError(f"unknown specialist {specialist_to_zero!r} on {desk}")
    base = run_offline_cycle(cycle_input, artifacts=artifacts, mode="candidate")
    authorization: dict[str, dict[str, bool]] = {}
    for other_desk, names in artifacts.specialist_names.items():
        authorization[other_desk] = {
            name: not (other_desk == desk and name == specialist_to_zero)
            for name in names
        }
    ablated = run_offline_cycle(
        cycle_input,
        artifacts=artifacts,
        mode="candidate",
        authorized_by_desk=authorization,
    )
    deltas = {
        horizon: float(ablated.final_quantiles_bps[horizon]["P50"])
        - float(base.final_quantiles_bps[horizon]["P50"])
        for horizon in sorted(base.final_quantiles_bps)
    }
    return {
        "desk": desk,
        "specialist": specialist_to_zero,
        "p50_delta_bps_by_horizon": deltas,
        "baseline_final_quantiles_bps": {
            horizon: dict(quantiles)
            for horizon, quantiles in base.final_quantiles_bps.items()
        },
        "ablated_final_quantiles_bps": {
            horizon: dict(quantiles)
            for horizon, quantiles in ablated.final_quantiles_bps.items()
        },
    }







