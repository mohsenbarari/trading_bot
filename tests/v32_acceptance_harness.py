"""Fail-closed dual-profile acceptance harness for POD V3.2 Stages 0-5.

``--profile self-test`` must exit ``0`` only when the real Stage 0 contract
tests, the real Stage 1 foundation tests, the real Stage 2 pillar/OOF tests, the
real Stage 3 4A/4B tests, the real Stage 4 wave-2 challenger tests, the real
Stage 5 release-evidence tests and every injected failure probe pass.
``--profile full`` must exit ``1`` unless a real ``LIVE_PRODUCTION_SOAK``
evidence bundle is supplied and every Stage 0-5 suite, all 40 fail-closed meta
checks and the live release gate pass; a stub, synthetic fixture or partial
implementation can never pass a release profile.

The harness performs no network, model, message, store or feature-flag action.
"""

from __future__ import annotations

import argparse
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import dataclasses
import importlib
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from core.market_intelligence.pod_v32.clock_calendar import (  # noqa: E402
    TEHRAN_TZ,
    classify_venue_instant,
)
from core.market_intelligence.pod_v32.contracts import (  # noqa: E402
    AuthorityKey,
    ContractViolation,
    CycleSnapshot,
    DecisionSpec,
    PodMessage,
    resolve_capability_grant,
    validate_message_for_decision,
)
from core.market_intelligence.pod_v32.isolation import (  # noqa: E402
    run_disposable_incumbent_bypass_check,
)
from core.market_intelligence.pod_v32.provenance import (  # noqa: E402
    EventDeliveryLedger,
    ScheduledEventRecord,
)
from core.market_intelligence.pod_v32.settlement import (  # noqa: E402
    STATUS_EARLY,
    STATUS_TOO_LATE,
    STATUS_TOLERATED_DELAYED,
    STATUS_UNSYNCHRONIZED,
    ClosedBarCandidate,
    evaluate_settlement,
)
from core.market_intelligence.pod_v32 import baselines as v32_baselines  # noqa: E402
from core.market_intelligence.pod_v32 import clock_calendar as v32_clock  # noqa: E402
from core.market_intelligence.pod_v32 import ledger as v32_ledger  # noqa: E402
from core.market_intelligence.pod_v32 import offer_intake as v32_intake  # noqa: E402
from core.market_intelligence.pod_v32 import offer_relations as v32_relations  # noqa: E402
from core.market_intelligence.pod_v32 import offer_engines as v32_engines  # noqa: E402
from core.market_intelligence.pod_v32 import oof_combiner as v32_oof  # noqa: E402
from core.market_intelligence.pod_v32 import pillars_abshodeh as v32_abshodeh  # noqa: E402
from core.market_intelligence.pod_v32 import pillars_xau as v32_xau  # noqa: E402
from core.market_intelligence.pod_v32 import (  # noqa: E402
    pattern_migration as v32_migration,
)
from core.market_intelligence.pod_v32 import sim_4a as v32_sim  # noqa: E402
from core.market_intelligence.pod_v32 import arb_4b as v32_arb  # noqa: E402
from core.market_intelligence.pod_v32 import wave2_leadlag as v32_leadlag  # noqa: E402
from core.market_intelligence.pod_v32 import wave2_memory_cal as v32_memory  # noqa: E402
from core.market_intelligence.pod_v32 import wave2_ttm as v32_ttm  # noqa: E402
from core.market_intelligence.pod_v32 import stage5_release as v32_release  # noqa: E402

STAGE0_TEST_CASE_CLASS = "V32Stage0ContractTests"
MIN_STAGE0_CONTRACT_TESTS = 25
STAGE1_TEST_CASE_CLASS = "V32Stage1FoundationTests"
MIN_STAGE1_FOUNDATION_TESTS = 20
STAGE2_TEST_CASE_CLASS = "V32Stage2PillarsAndOOFTests"
MIN_STAGE2_PILLAR_TESTS = 24
STAGE3_TEST_CASE_CLASS = "V32Stage3TrajectoryAndCommitteeTests"
MIN_STAGE3_4A_4B_TESTS = 24
STAGE4_TEST_CASE_CLASS = "V32Stage4Wave2ChallengersTests"
MIN_STAGE4_WAVE2_TESTS = 24
STAGE5_TEST_CASE_CLASS = "V32Stage5ReleaseEvidenceTests"
MIN_STAGE5_RELEASE_TESTS = 24
E2E_TEST_CASE_CLASS = "V32EndToEndIntegrationTests"
MIN_E2E_INTEGRATION_TESTS = 35
CLI_PATH = Path(__file__).resolve()

STATUS_IMPLEMENTED = "IMPLEMENTED_AND_VERIFIED"
STATUS_OUTSTANDING = "OUTSTANDING"


@dataclass(frozen=True)
class StageItem:
    item_id: str
    description: str


@dataclass(frozen=True)
class StageSpec:
    stage: int
    name: str
    status: str
    adapters: tuple[str, ...]
    items: tuple[StageItem, ...]


STAGE_REGISTRY: tuple[StageSpec, ...] = (
    StageSpec(
        stage=0,
        name="Manifest, timing, calendars, settlement, provenance, isolation, harness",
        status=STATUS_IMPLEMENTED,
        adapters=(),
        items=(
            StageItem(
                "immutable_cycle_decision_manifests",
                "CycleSnapshot, DecisionSpec, AuthorityKey, DecisionManifest",
            ),
            StageItem(
                "canonical_parity_and_typed_payloads",
                "official parity formula, typed PodMessage, quantile ordering",
            ),
            StageItem(
                "capability_validation_zero_authority",
                "requested/effective grants collapse on unknown/stale input",
            ),
            StageItem(
                "signed_settlement_and_synchronized_legs",
                "signed lag law plus synchronized open ABSHODEH/HERAT/XAU legs",
            ),
            StageItem(
                "exact_jalali_native_calendars",
                "33-year Jalali conversion and independent venue sessions",
            ),
            StageItem(
                "delivery_dedup_revision_replay_provenance",
                "scheduled/actual knowledge time and delivery deduplication",
            ),
            StageItem(
                "disposable_incumbent_bypass",
                "sandboxed incumbent/v32 parity with zero store writes",
            ),
        ),
    ),
    StageSpec(
        stage=1,
        name="Canonical baselines, outcome ledger, causal event intake and references",
        status=STATUS_IMPLEMENTED,
        adapters=("baselines_B0_H0_X0",),
        items=(
            StageItem(
                "incumbent_term_disposition_audit",
                "all 15 desk_bubble terms classified with zero implicit authority",
            ),
            StageItem(
                "causal_x0_h0_b0_baselines",
                "X0 EWMA, H0 schedule-vs-fusion, B0_zero and B0_mr frozen fits",
            ),
            StageItem(
                "candidate_outcome_ledger",
                "immutable cycles/decisions/predictions/settlements plus purged queries",
            ),
            StageItem(
                "ten_disposition_offer_intake",
                "atomic delivery accounting with corroboration and replay",
            ),
            StageItem(
                "dual_reference_3x3_relations",
                "latest and extrema references with a complete 121-case grid",
            ),
            StageItem(
                "read_only_pattern_migration",
                "two-registry reconciliation with numerical authority forbidden",
            ),
        ),
    ),
    StageSpec(
        stage=2,
        name="Four domestic pillars, offer engines A/B and single OOF combiners",
        status=STATUS_IMPLEMENTED,
        adapters=("four_pillars_desks", "offer_engines_ab", "oof_combiners"),
        items=(
            StageItem(
                "offer_engines_a_b_exact_schema",
                "158 Engine A columns, 128x26 Engine B, 4 masks, 6 skipped fields",
            ),
            StageItem(
                "four_domestic_pillars_per_desk",
                "technical/patterns/news/time pillars for Herat and Abshodeh plus XAU",
            ),
            StageItem(
                "typed_pillar_contributions_and_deletions",
                "residual-only contributions with both explicit deletion semantics",
            ),
            StageItem(
                "duplicate_invariant_single_oof_combiner",
                "pre-fit equivalence clustering, group caps and zero-authority collapse",
            ),
        ),
    ),
    StageSpec(
        stage=3,
        name="4A trajectory and isolated 4B committee",
        status=STATUS_IMPLEMENTED,
        adapters=("sim_4a_48step", "arb_4b_factor_only"),
        items=(
            StageItem(
                "coherent_48_step_three_factor_trajectory",
                "exact r_A = r_X + r_H + delta_B identity with dual price reconstruction",
            ),
            StageItem(
                "telescoping_bubble_absorption_and_jensen_centering",
                "conditional absorption curve with per-step exact Jensen centering",
            ),
            StageItem(
                "venue_masks_closed_tehran_and_once_only_reopen_jump",
                "closed-venue zero innovation, implied bubble cancellation, once-only reopen",
            ),
            StageItem(
                "historical_blocks_gaussian_fallback_and_energy_scoring",
                "causal block resampling, PSD Cholesky fallback, proper Energy Score",
            ),
            StageItem(
                "blind_pass1_information_wall_and_cache_collision",
                "allowlisted raw observations, forbidden-token wall, exact-byte cache",
            ),
            StageItem(
                "factor_only_committee_collective_caps_and_isolated_workspace",
                "nonlinear recomposition, cap bisection, in-memory budget/trust workspace",
            ),
        ),
    ),
    StageSpec(
        stage=4,
        name="Independent additions and challengers",
        status=STATUS_IMPLEMENTED,
        adapters=("wave2_challengers",),
        items=(
            StageItem(
                "dual_endpoint_leadlag_and_outage_guard",
                "causal 5m dual-endpoint returns, 48,900s outage masking, mid-session vs reopen separation",
            ),
            StageItem(
                "soft_shrinkage_memory_and_staged_calibration",
                "exact-settlement paired memory with integrity/policy halts plus 40/120 session-gated calibration",
            ),
            StageItem(
                "regime_dispersion_and_watchdog_escalation",
                "CONTEXT-only dispersion plus WATCHDOG states with zero numeric quantile authority",
            ),
            StageItem(
                "granite_ttm_240m_prefix_freeze",
                "intraday-only 240m TTM with bit-for-bit steps 0..11/30m/60m freeze and four-cell parity",
            ),
        ),
    ),
    StageSpec(
        stage=5,
        name="Holdout, shadow soak, latency and rollback",
        status=STATUS_IMPLEMENTED,
        adapters=("holdout_release_evidence",),
        items=(
            StageItem(
                "untouched_post_embargo_holdout_and_block_bootstrap",
                "24h embargo, train/selection/calibration contamination audit, session/cluster paired CI",
            ),
            StageItem(
                "three_view_disclosure_and_regime_slice_support",
                "raw, deployed-with-fallback and active-only views plus 40/120 session slices",
            ),
            StageItem(
                "operational_incremental_bus_latency_and_rss_bounds",
                "incremental-bus p99 <= 250ms (not the 883ms full-bus scope), RSS/readiness/backlog",
            ),
            StageItem(
                "dual_disposable_rollback_drills_and_release_gate",
                "Route A specialists-to-baselines, Route B incumbent fallback, fail-closed live gate",
            ),
        ),
    ),
)

LIVE_RELEASE_EVIDENCE_ADAPTERS: tuple[str, ...] = (
    "live_shadow_soak_40_sessions_evidence",
)

OUTSTANDING_ADAPTERS: tuple[str, ...] = (
    tuple(
        adapter
        for stage in STAGE_REGISTRY
        if stage.status == STATUS_OUTSTANDING
        for adapter in stage.adapters
    )
    + LIVE_RELEASE_EVIDENCE_ADAPTERS
)


class HarnessFailure(AssertionError):
    """A fail-closed harness rejection with a stable machine code."""

    def __init__(self, code: str, detail: str = "") -> None:
        self.code = code
        self.detail = detail
        super().__init__(f"{code}: {detail}" if detail else code)


@dataclass(frozen=True)
class HarnessCase:
    case_id: str
    run: Callable[[], None]
    skip_reason: str | None = None


def require_adapter(available: dict[str, str], name: str) -> str:
    if name not in available:
        raise HarnessFailure("MISSING_ADAPTER", name)
    return available[name]


def execute_mandatory_cases(cases: Sequence[HarnessCase]) -> int:
    """Execute a mandatory slice; an empty or skipped slice is a failure."""

    if not cases:
        raise HarnessFailure("EMPTY_MANDATORY_SLICE", "mandatory case slice is empty")
    executed = 0
    for case in cases:
        if case.skip_reason:
            raise HarnessFailure(
                "SKIPPED_MANDATORY_CASE", f"{case.case_id}: {case.skip_reason}"
            )
        try:
            case.run()
        except HarnessFailure:
            raise
        except Exception as exc:  # noqa: BLE001 - deliberately fail closed
            raise HarnessFailure(
                "CASE_FAILED", f"{case.case_id}: {type(exc).__name__}: {exc}"
            ) from exc
        executed += 1
    return executed


def _expect_failure(code: str, probe: Callable[[], object]) -> None:
    try:
        probe()
    except HarnessFailure as exc:
        if exc.code != code:
            raise HarnessFailure(
                "FAIL_CLOSED_META_CHECK_FAILED",
                f"expected {code}, got {exc.code}",
            ) from exc
        return
    raise HarnessFailure(
        "FAIL_CLOSED_META_CHECK_FAILED", f"expected {code}, probe succeeded"
    )


# ---------------------------------------------------------------------------
# Poisoned fixture detectors (each raises HarnessFailure when NOT detected)
# ---------------------------------------------------------------------------

_ORIGIN = 1797159600
_TARGET = _ORIGIN + 3600
_VENUES = ("ABSHODEH", "HERAT", "XAU")


def _tehran_epoch(year: int, month: int, day: int, hour: int, minute: int = 0) -> int:
    return int(datetime(year, month, day, hour, minute, tzinfo=TEHRAN_TZ).timestamp())


def _authority_key() -> AuthorityKey:
    return AuthorityKey(
        source="XAU",
        variant="v32",
        model_version="m1",
        feature_version="f1",
        output_kind="FACT",
        target="xau_ret",
        horizon="60",
        three_venue_state="ABSHODEH_OPEN|HERAT_OPEN|XAU_OPEN",
        availability_mask="111",
        policy_version="policy-1",
    )


def _cycle(cycle_id: str, cutoff: int) -> CycleSnapshot:
    return CycleSnapshot.build(
        cycle_id,
        {"xau": "rev-1", "herat": "rev-1"},
        clock_basis="closed_bar",
        calendar_version="v32-native-1",
        information_cutoff_epoch=cutoff,
    )


def _decision(decision_id: str, cycle_id: str) -> DecisionSpec:
    return DecisionSpec(
        decision_id=decision_id,
        cycle_id=cycle_id,
        horizon_minutes=60,
        origin_close_epoch=_ORIGIN,
        target_close_epoch=_TARGET,
        decision_deadline_epoch=_ORIGIN + 300,
    )


def _message(
    *,
    cycle_id: str,
    decision_id: str,
    emitted_epoch: int,
    first_readable_epoch: int,
    expiry_epoch: int,
) -> PodMessage:
    return PodMessage(
        artifact_id="art-1",
        cycle_id=cycle_id,
        decision_id=decision_id,
        authority_key=_authority_key(),
        emitted_epoch=emitted_epoch,
        first_readable_epoch=first_readable_epoch,
        expiry_epoch=expiry_epoch,
        model_available=True,
        units="bps",
        validity="VALID",
        support=10,
        output_kind="FACT",
        target="xau_ret",
        predicts_abshodeh_return=False,
        capabilities=resolve_capability_grant(
            ("center",), declared_capabilities=("center",)
        ),
        common_cause_ids=(),
    )

def _settlement_candidates(
    delta_seconds: int, *, xau_delta_seconds: int | None = None
) -> list[ClosedBarCandidate]:
    candidates = [
        ClosedBarCandidate(
            venue=venue,
            bar_close_epoch=_TARGET + delta_seconds,
            price=100.0 + index,
            available_epoch=_TARGET + delta_seconds + 10,
        )
        for index, venue in enumerate(_VENUES)
    ]
    if xau_delta_seconds is not None:
        candidates = [c for c in candidates if c.venue != "XAU"] + [
            ClosedBarCandidate(
                venue="XAU",
                bar_close_epoch=_TARGET + xau_delta_seconds,
                price=2400.0,
                available_epoch=_TARGET + xau_delta_seconds + 10,
            )
        ]
    return candidates


def _evaluate(delta_seconds: int, *, xau_delta_seconds: int | None = None):
    return evaluate_settlement(
        origin_close_epoch=_ORIGIN,
        horizon_minutes=60,
        target_close_epoch=_TARGET,
        candidates=_settlement_candidates(
            delta_seconds, xau_delta_seconds=xau_delta_seconds
        ),
        open_venues=_VENUES,
    )


def _expect_contract_code(code: str, probe: Callable[[], object]) -> None:
    try:
        probe()
    except ContractViolation as exc:
        if exc.code != code:
            raise HarnessFailure(
                "POISON_NOT_DETECTED", f"expected {code}, got {exc.code}"
            ) from exc
        return
    raise HarnessFailure("POISON_NOT_DETECTED", f"{code} was accepted")


def _check_early_bar_poison() -> None:
    record = _evaluate(-300)
    if record.settlement_status != STATUS_EARLY:
        raise HarnessFailure(
            "POISON_NOT_DETECTED",
            f"early -300 bar produced {record.settlement_status}",
        )
    if record.exact_eligible or any(
        not leg.excluded_from_exact_denominator for leg in record.open_legs()
    ):
        raise HarnessFailure("POISON_NOT_DETECTED", "early bar passed exact denominator")


def _check_tolerated_delayed() -> None:
    record = _evaluate(300)
    if record.settlement_status != STATUS_TOLERATED_DELAYED or record.exact_eligible:
        raise HarnessFailure(
            "POISON_NOT_DETECTED", f"+300 bar produced {record.settlement_status}"
        )


def _check_too_late_poison() -> None:
    record = _evaluate(900)
    if record.settlement_status != STATUS_TOO_LATE:
        raise HarnessFailure(
            "POISON_NOT_DETECTED", f"+900 bar produced {record.settlement_status}"
        )


def _check_unsynchronized_xau_poison() -> None:
    record = _evaluate(0, xau_delta_seconds=300)
    if record.settlement_status != STATUS_UNSYNCHRONIZED or record.synchronized:
        raise HarnessFailure(
            "POISON_NOT_DETECTED",
            f"unsynchronized XAU produced {record.settlement_status}",
        )
    if record.leg("XAU").status != STATUS_UNSYNCHRONIZED:
        raise HarnessFailure("POISON_NOT_DETECTED", "XAU leg was not flagged")


def _check_wrong_cycle_replay_poison() -> None:
    cycle_b = _cycle("cycle-B", _ORIGIN - 200)
    decision_b = _decision("dec-B", "cycle-B")
    message = _message(
        cycle_id="cycle-A",
        decision_id="dec-B",
        emitted_epoch=_ORIGIN + 10,
        first_readable_epoch=_ORIGIN + 20,
        expiry_epoch=_TARGET + 100,
    )
    _expect_contract_code(
        "WRONG_CYCLE_REPLAY",
        lambda: validate_message_for_decision(
            message, decision_b, cycle_b, consumed_epoch=_ORIGIN + 30
        ),
    )

def _check_leaked_future_actual_poison() -> None:
    event = ScheduledEventRecord(
        source="macro",
        event_id="CPI",
        schedule_known_epoch=_ORIGIN - 1000,
        scheduled_event_epoch=_ORIGIN + 500,
        actual_value=3.4,
        actual_published_epoch=_ORIGIN + 600,
    )
    announced = event.as_of(_ORIGIN - 500)
    if not announced.schedule_known or announced.scheduled_event_epoch != _ORIGIN + 500:
        raise HarnessFailure("POISON_NOT_DETECTED", "announced schedule is not visible")
    before_publish = event.as_of(_ORIGIN + 550)
    if before_publish.actual_value is not None or before_publish.actual_known:
        raise HarnessFailure("POISON_NOT_DETECTED", "future actual leaked")
    after_publish = event.as_of(_ORIGIN + 700)
    if after_publish.actual_value != 3.4 or not after_publish.actual_known:
        raise HarnessFailure("POISON_NOT_DETECTED", "published actual is not visible")


def _check_duplicate_economic_poison() -> None:
    ledger = EventDeliveryLedger()
    ledger.ingest(
        {
            "source": "S",
            "event_id": "E",
            "revision_seq": 1,
            "delivery_id": "D1",
            "payload": {"value": 1.0},
        }
    )
    second = ledger.ingest(
        {
            "source": "S",
            "event_id": "E",
            "revision_seq": 1,
            "delivery_id": "D2",
            "payload": {"value": 1.0},
        }
    )
    if second.disposition != "REDELIVERY_DEDUPED" or second.applied:
        raise HarnessFailure(
            "POISON_NOT_DETECTED", f"redelivery -> {second.disposition}"
        )
    if (
        ledger.total_deliveries != 2
        or ledger.applied_economic_count != 1
        or ledger.insertion_cursor != 1
    ):
        raise HarnessFailure("POISON_NOT_DETECTED", "redelivery was applied twice")


def _check_late_4b_poison() -> None:
    cycle = _cycle("cycle-A", _ORIGIN - 100)
    decision = _decision("dec-A", "cycle-A")
    emitted_late = _message(
        cycle_id="cycle-A",
        decision_id="dec-A",
        emitted_epoch=_ORIGIN + 400,
        first_readable_epoch=_ORIGIN + 410,
        expiry_epoch=_TARGET + 100,
    )
    _expect_contract_code(
        "LATE_4B_RESPONSE",
        lambda: validate_message_for_decision(
            emitted_late, decision, cycle, consumed_epoch=_ORIGIN + 420
        ),
    )
    consumed_late = _message(
        cycle_id="cycle-A",
        decision_id="dec-A",
        emitted_epoch=_ORIGIN + 100,
        first_readable_epoch=_ORIGIN + 100,
        expiry_epoch=_TARGET + 100,
    )
    _expect_contract_code(
        "LATE_4B_RESPONSE",
        lambda: validate_message_for_decision(
            consumed_late, decision, cycle, consumed_epoch=_ORIGIN + 400
        ),
    )


def _check_incumbent_write_poison() -> None:
    import tempfile  # local import keeps the module import surface tiny

    with tempfile.TemporaryDirectory() as directory:
        result = run_disposable_incumbent_bypass_check(
            Path(directory),
            [{"request_id": "r1", "horizon_minutes": 60}],
            inject_fault="incumbent_write",
        )
    if result.ok() or "INCUMBENT_STORE_MUTATED" not in result.violations:
        raise HarnessFailure(
            "POISON_NOT_DETECTED",
            f"leaked incumbent write accepted: {result.violations}",
        )


def _assert_venue_expectation(venue: str, epoch: int, *, expected_open: bool) -> None:
    actual = classify_venue_instant(venue, epoch).is_open
    if actual != expected_open:
        raise HarnessFailure(
            "VENUE_STATUS_MISMATCH",
            f"{venue} at {epoch} open={actual}, expected {expected_open}",
        )


def _check_herat_0835_poison() -> None:
    epoch = _tehran_epoch(2026, 12, 15, 8, 35)  # Tuesday
    if classify_venue_instant("HERAT", epoch).status != "OPEN":
        raise HarnessFailure("POISON_NOT_DETECTED", "Herat 08:35 not OPEN")
    if classify_venue_instant("TEHRAN", epoch).status != "CLOSED":
        raise HarnessFailure("POISON_NOT_DETECTED", "Tehran 08:35 not CLOSED")
    _expect_failure(
        "VENUE_STATUS_MISMATCH",
        lambda: _assert_venue_expectation("HERAT", epoch, expected_open=False),
    )



def _check_b0_mr_future_label_leak_blocked() -> None:
    model = v32_baselines.BubbleBaselineMeanReversion()
    records = [
        v32_baselines.BubbleMrRecord(
            _ORIGIN - 120000, _ORIGIN - 110000, -10.0, 10.0, "session-a"
        ),
        v32_baselines.BubbleMrRecord(
            _ORIGIN - 100000, _ORIGIN - 95000, -20.0, 20.0, "session-b"
        ),
    ]
    fit_before = model.fit(records, fit_cutoff_epoch=_ORIGIN - 600)
    cycle = _cycle("cycle-mr", _ORIGIN - 600)
    decision = _decision("dec-mr", "cycle-mr")
    message_before = model.predict(
        fit_before, cycle, decision, origin_bubble_bps=25.0
    )
    poisoned = records + [
        v32_baselines.BubbleMrRecord(
            _ORIGIN - 500, _ORIGIN - 400, 9999.0, -500.0, "future"
        )
    ]
    fit_after = model.fit(poisoned, fit_cutoff_epoch=_ORIGIN - 600)
    message_after = model.predict(
        fit_after, cycle, decision, origin_bubble_bps=25.0
    )
    if fit_before.signature() != fit_after.signature():
        raise HarnessFailure(
            "POISON_NOT_DETECTED", "future label changed B0_mr fit"
        )
    if message_before.signature() != message_after.signature():
        raise HarnessFailure(
            "POISON_NOT_DETECTED", "future label changed B0_mr prediction"
        )


def _check_offer_retreat_not_masked_by_extrema() -> None:
    tracker = v32_relations.OfferRelationTracker()
    quotes = [
        v32_relations.OfferRelationQuote(
            occurred_epoch=epoch,
            side=side,
            price_toman=price,
            effective_known_epoch=epoch,
            source_sequence=index,
            event_id=f"e{index}",
        )
        for index, (epoch, side, price) in enumerate(
            [
                (0, "SELL", 110.0),
                (10, "BUY", 109.0),
                (20, "BUY", 105.0),
            ]
        )
    ]
    events = tracker.process_batch(quotes)
    final = events[-1]
    if final.motion != "RETREAT":
        raise HarnessFailure(
            "POISON_NOT_DETECTED", f"latest motion {final.motion}"
        )
    if final.extrema_motion != "STATIC":
        raise HarnessFailure(
            "POISON_NOT_DETECTED", f"extrema motion {final.extrema_motion}"
        )


def _check_offer_disposition_sum_mismatch_rejected() -> None:
    intake = v32_intake.OfferIntake()
    intake.ingest(
        v32_intake.QuoteDelivery(
            source="S",
            event_id="E1",
            revision_seq=1,
            delivery_id="D1",
            occurred_epoch=_ORIGIN,
            effective_known_epoch=_ORIGIN,
            side="BUY",
            price_toman=100.0,
            quantity=5.0,
        )
    )
    counts = intake.reconcile_counts()
    if intake.total_received != sum(counts.values()):
        raise HarnessFailure("POISON_NOT_DETECTED", "live accounting mismatch")
    tampered = dict(counts)
    tampered["PRIMARY"] = tampered.get("PRIMARY", 0) + 1
    try:
        v32_intake.validate_disposition_accounting(
            intake.total_received, tampered
        )
    except v32_intake.IntakeAccountingError:
        return
    raise HarnessFailure(
        "POISON_NOT_DETECTED", "disposition sum mismatch was accepted"
    )


def _check_migration_numerical_authority_forbidden() -> None:
    key = v32_migration.PatternMigrationKey("pattern", "hash", "60m")
    try:
        v32_migration.MigratedPatternEntry(
            key=key,
            sources=("lab",),
            lifecycle_states=("ACTIVE",),
            disposition="ACTIVE_MAPPED",
            rule_family="atomic",
            numerical_authority=True,
        )
    except v32_migration.NumericalAuthorityForbidden:
        return
    raise HarnessFailure(
        "POISON_NOT_DETECTED", "numerical_authority=True was accepted"
    )


# ---------------------------------------------------------------------------
# Stage 2 fail-closed meta-checks
# ---------------------------------------------------------------------------


def _engine_fixture_events(count: int = 180):
    events = []
    for index in range(count):
        epoch = _ORIGIN - (count - 1 - index) * 2
        events.append(
            v32_engines.OfferEngineEvent(
                occurred_epoch=epoch,
                effective_known_epoch=epoch,
                source_sequence=index,
                event_id=f"h{index}",
                side="SELL" if index % 3 == 0 else "BUY",
                price_toman=1000.0 + (index % 7),
                quantity=1.0 + (index % 5),
                submarket="TOMMORROW" if index % 2 else "SPOT",
                gap=float(index % 3) - 1.0,
                gap_previous=float((index - 1) % 3) - 1.0,
                state_current=("OPEN", "LOCK", "CROSS")[index % 3],
                state_previous=("LOCK", "CROSS", "OPEN")[index % 3],
                motion=("ADVANCE", "STATIC", "RETREAT")[index % 3],
                exact_eq=index % 5 == 0,
                availability="BOTH" if index % 2 else "NO_OPPOSING",
            )
        )
    return events


def _oof_rows(names):
    return [
        v32_oof.SpecialistTrainingRow(
            500000, 500100, 10.0, 16.0, {name: 6.0 for name in names}
        ),
        v32_oof.SpecialistTrainingRow(
            600000, 600100, 10.0, 4.0, {name: -6.0 for name in names}
        ),
    ]


def _oof_fit(names):
    return v32_oof.DeskOOFCombiner("BUBBLE").fit(
        _oof_rows(names),
        fit_cutoff_epoch=_ORIGIN - 600,
        specialists=[
            v32_oof.SpecialistSpec(name, group="abshodeh_offer_patterns")
            for name in names
        ],
    )


def _check_oof_clone_invariance_13_equals_13() -> None:
    signatures = []
    for count in (1, 2, 4):
        names = [f"harness_clone_{count}_{index}" for index in range(count)]
        fit = _oof_fit(names)
        result = v32_oof.DeskOOFCombiner("BUBBLE").predict(
            fit,
            origin_epoch=_ORIGIN,
            baseline_p50_bps=10.0,
            baseline_sigma_bps=12.0,
            specialist_signals={name: 4.5 for name in names},
            cycle=_cycle("cycle-oof", _ORIGIN - 600),
            decision=_decision("dec-oof", "cycle-oof"),
        )
        if abs(result.p50_bps - 13.0) >= 1e-9:
            raise HarnessFailure(
                "POISON_NOT_DETECTED",
                f"{count} clones produced {result.p50_bps}, expected 13.0",
            )
        signatures.append(
            (result.p50_bps, result.sigma_bps, result.confidence, result.routing)
        )
    if len(set(signatures)) != 1:
        raise HarnessFailure(
            "POISON_NOT_DETECTED", f"clone signatures diverged: {signatures}"
        )


def _check_oof_zero_authority_preserves_baseline() -> None:
    fit = _oof_fit(["a", "b"])
    result = v32_oof.DeskOOFCombiner("BUBBLE").predict(
        fit,
        origin_epoch=_ORIGIN,
        baseline_p50_bps=10.0,
        baseline_sigma_bps=12.0,
        specialist_signals={"a": 4.5, "b": 4.5},
        authorized={"a": False, "b": False},
        cycle=_cycle("cycle-oof", _ORIGIN - 600),
        decision=_decision("dec-oof", "cycle-oof"),
    )
    if (
        result.p50_bps != 10.0
        or result.residual_sum_bps != 0.0
        or result.c_d_bps != 0.0
    ):
        raise HarnessFailure(
            "POISON_NOT_DETECTED",
            "zero authority did not collapse to the exact baseline",
        )


def _check_engine_b_reserved_zero_channels_enforced() -> None:
    output = v32_engines.extract_engine_b_features(
        _engine_fixture_events(), cutoff_epoch=_ORIGIN
    )
    if len(output.matrix) != 128 or len(output.matrix[0]) != 26:
        raise HarnessFailure("POISON_NOT_DETECTED", "Engine B shape mismatch")
    for row in output.matrix:
        for index in v32_engines.ENGINE_B_RESERVED_ZERO_INDICES:
            if row[index] != 0.0:
                raise HarnessFailure(
                    "POISON_NOT_DETECTED",
                    f"reserved channel {index} leaked a value",
                )
    if set(output.masks) != set(v32_engines.MASK_NAMES):
        raise HarnessFailure("POISON_NOT_DETECTED", "Engine B mask set mismatch")


def _check_abshodeh_news_pre_fx_truncation_preserved() -> None:
    items = [
        v32_abshodeh.AbshodehNewsItem(
            f"fx{index}",
            "FX",
            _ORIGIN - 100,
            _ORIGIN - 90,
            10.0,
            0.5,
            weight=weight,
        )
        for index, weight in enumerate((0.1, 0.2, 0.3, 0.4, 0.9), start=1)
    ]
    items.append(
        v32_abshodeh.AbshodehNewsItem(
            "auction",
            "IR_GOLD_COIN_AUCTION",
            _ORIGIN - 50,
            _ORIGIN - 40,
            12.0,
            0.9,
            ("AUCTION",),
            weight=0.0,
        )
    )
    contribution = v32_abshodeh.AbshodehNewsPillar().evaluate(
        cutoff_epoch=_ORIGIN, news_items=items
    )
    if not contribution.meta.get("pre_fx_routed"):
        raise HarnessFailure("POISON_NOT_DETECTED", "domestic route flag missing")
    if "abshodeh_news:auction" not in contribution.evidence_ids:
        raise HarnessFailure(
            "POISON_NOT_DETECTED", "domestic auction was FX-truncated away"
        )
    if "abshodeh_news:fx1" in contribution.evidence_ids:
        raise HarnessFailure("POISON_NOT_DETECTED", "FX top-4 truncation failed")
    if contribution.delta_bps == 0.0:
        raise HarnessFailure(
            "POISON_NOT_DETECTED", "verified domestic news carried no shift"
        )


def _check_time_pillar_cannot_vote() -> None:
    try:
        v32_xau.PillarContribution(
            pillar_id="harness_time",
            target="herat_ret",
            delta_bps=1.0,
            sigma_bps=1.0,
            is_time_pillar=True,
            participates_in_directional_vote=True,
        )
    except ContractViolation as exc:
        if exc.code != "TIME_PILLAR_CANNOT_VOTE":
            raise HarnessFailure(
                "POISON_NOT_DETECTED", f"unexpected code {exc.code}"
            ) from exc
    else:
        raise HarnessFailure(
            "POISON_NOT_DETECTED", "time pillar joined the directional vote"
        )
    try:
        v32_oof.SpecialistSpec(
            name="harness_time_spec",
            is_time=True,
            participates_in_directional_vote=True,
        )
    except ContractViolation:
        return
    raise HarnessFailure(
        "POISON_NOT_DETECTED", "time specialist joined the directional vote"
    )




# ---------------------------------------------------------------------------
# Stage 3 fail-closed meta-checks (4A trajectory + factor-only 4B committee)
# ---------------------------------------------------------------------------


def _stage3_decisions(cycle_id: str = "cycle-stage3"):
    return {
        horizon: DecisionSpec(
            decision_id=f"dec-stage3-{horizon}",
            cycle_id=cycle_id,
            horizon_minutes=horizon,
            origin_close_epoch=_ORIGIN,
            target_close_epoch=_ORIGIN + 60 * horizon,
            decision_deadline_epoch=_ORIGIN + 300,
        )
        for horizon in (30, 60, 240)
    }


def _stage3_message(venue: str, horizon: int, decision: DecisionSpec) -> PodMessage:
    target = {
        "XAU": "xau_ret",
        "HERAT": "herat_ret",
        "BUBBLE": "bubble_delta",
    }[venue]
    authority = AuthorityKey(
        source=venue,
        variant="stage3",
        model_version="factor",
        feature_version="stage3",
        output_kind="FACT",
        target=target,
        horizon=str(horizon),
        three_venue_state="TEHRAN_OPEN|HERAT_OPEN|XAU_OPEN",
        availability_mask="111",
        policy_version="policy-stage3",
    )
    return PodMessage(
        artifact_id=f"stage3-{venue}-{horizon}",
        cycle_id=decision.cycle_id,
        decision_id=decision.decision_id,
        authority_key=authority,
        emitted_epoch=_ORIGIN,
        first_readable_epoch=_ORIGIN,
        expiry_epoch=decision.target_close_epoch + 60,
        model_available=True,
        units="bps",
        validity="VALID",
        support=6,
        output_kind="FACT",
        target=target,
        predicts_abshodeh_return=False,
        capabilities=resolve_capability_grant(
            ("center",), declared_capabilities=("center",)
        ),
    )


def _stage3_fixture(n_paths: int = 6):
    cycle = _cycle("cycle-stage3", _ORIGIN - 600)
    decisions = _stage3_decisions()
    all_open = (True,) * v32_sim.STEPS_PER_TRAJECTORY
    masks = v32_sim.VenueStepMasks(
        xau_open=all_open, herat_open=all_open, tehran_open=all_open
    )
    origin = v32_sim.OriginPrices(2400.0, 300000.0, 400000.0)
    curve = v32_sim.ConditionalBubbleCurve(
        flat_p50_bps=0.0, beta_up=-0.4, beta_down=-0.4
    )
    grid = v32_sim.SharedLatentGrid(
        cycle_id=cycle.cycle_id,
        origin_close_epoch=_ORIGIN,
        n_paths=n_paths,
        seed_tag="stage3-meta",
    )
    innovations = v32_sim.gaussian_fallback(
        grid, ((4.0, 0.0, 0.0), (0.0, 4.0, 0.0), (0.0, 0.0, 0.5))
    )
    messages = {
        (venue, horizon): _stage3_message(venue, horizon, decisions[horizon])
        for venue in ("XAU", "HERAT", "BUBBLE")
        for horizon in decisions
    }
    result_4a = v32_sim.run_4a_trajectory_cycle(
        cycle=cycle,
        decisions=decisions,
        origin=origin,
        masks=masks,
        curve=curve,
        innovations=innovations,
        messages=messages,
        barrier_upper_bps=50.0,
        barrier_lower_bps=-50.0,
    )
    capabilities = resolve_capability_grant(
        ("committee_exposure", "center"),
        declared_capabilities=("committee_exposure", "center"),
    )
    return {
        "cycle": cycle,
        "decisions": decisions,
        "masks": masks,
        "origin": origin,
        "curve": curve,
        "innovations": innovations,
        "result_4a": result_4a,
        "capabilities": capabilities,
        "registry": {"ev-meta": _ORIGIN - 1000},
    }


def _check_t4a_slope_minus_04_exact_plus_6() -> None:
    all_open = (True,) * v32_sim.STEPS_PER_TRAJECTORY
    masks = v32_sim.VenueStepMasks(
        xau_open=all_open, herat_open=all_open, tehran_open=all_open
    )
    origin = v32_sim.OriginPrices(2400.0, 300000.0, 400000.0)
    curve = v32_sim.ConditionalBubbleCurve(
        flat_p50_bps=0.0, beta_up=-0.4, beta_down=-0.4
    )
    n_paths = 5
    zeros = [[0.0] * v32_sim.STEPS_PER_TRAJECTORY for _ in range(n_paths)]
    herat = [row[:] for row in zeros]
    for path in range(n_paths):
        herat[path][10] = 10.0
    innovations = v32_sim.LatentInnovations(
        r_x_bps=zeros,
        r_h_bps=herat,
        eps_b_bps=[[0.0] * v32_sim.STEPS_PER_TRAJECTORY for _ in range(n_paths)],
        generator_mode=v32_sim.GENERATOR_GAUSSIAN_FALLBACK,
    )
    ensemble = v32_sim.simulate_trajectory_ensemble(
        origin, masks, curve, innovations, cycle_id="stage3-slope"
    )
    v32_sim.validate_trajectory_ensemble(ensemble)
    if any(abs(value) > 0.0 for value in ensemble.jensen_centering_bps):
        raise HarnessFailure(
            "POISON_NOT_DETECTED", "linear symmetric curve produced nonzero Jensen"
        )
    for path in range(n_paths):
        delta = ensemble.cumulative_r_a_bps[path][47]
        if abs(delta - 6.0) > 1e-9:
            raise HarnessFailure(
                "POISON_NOT_DETECTED",
                f"path {path} Abshodeh shift {delta}, expected 6.0",
            )
        if abs(ensemble.cumulative_bubble_bps[path][47] + 4.0) > 1e-9:
            raise HarnessFailure(
                "POISON_NOT_DETECTED", f"path {path} bubble shift is not -4.0"
            )


def _check_t4a_variance_non_monotonicity_allowed() -> None:
    all_open = (True,) * v32_sim.STEPS_PER_TRAJECTORY
    masks = v32_sim.VenueStepMasks(
        xau_open=all_open, herat_open=all_open, tehran_open=all_open
    )
    origin = v32_sim.OriginPrices(2400.0, 300000.0, 400000.0)
    curve = v32_sim.ConditionalBubbleCurve(
        flat_p50_bps=0.0, beta_up=0.0, beta_down=0.0
    )
    positive = [0.0] * v32_sim.STEPS_PER_TRAJECTORY
    positive[0] = 10.0
    positive[6] = -8.0
    positive[12] = 5.0
    negative = [-value for value in positive]
    innovations = v32_sim.LatentInnovations(
        r_x_bps=(tuple(positive), tuple(negative)),
        r_h_bps=((0.0,) * 48, (0.0,) * 48),
        eps_b_bps=((0.0,) * 48, (0.0,) * 48),
        generator_mode=v32_sim.GENERATOR_GAUSSIAN_FALLBACK,
    )
    ensemble = v32_sim.simulate_trajectory_ensemble(
        origin, masks, curve, innovations, cycle_id="stage3-variance"
    )
    v32_sim.validate_trajectory_ensemble(ensemble)
    variances = [ensemble.step_variance_bps2[index] for index in (5, 11, 47)]
    if any(
        abs(actual - expected) > 1e-9
        for actual, expected in zip(variances, (100.0, 4.0, 49.0))
    ):
        raise HarnessFailure(
            "POISON_NOT_DETECTED", f"non-monotonic variances {variances}"
        )


def _check_t4a_ex_ante_conflict_rejects_self_and_realized() -> None:
    curve = v32_sim.ConditionalBubbleCurve(
        flat_p50_bps=0.0,
        beta_up=-0.4,
        beta_down=-0.4,
        fitted_evidence_ids=("ev-fit",),
    )
    _expect_contract_code(
        "CONFLICT_SELF_CONTAMINATION",
        lambda: v32_sim.evaluate_post_absorption_conflict(
            tested_evidence_id="ev-fit",
            reference_curve=curve,
            tested_bubble_observation_bps=-18.0,
            parity_forecast_bps=20.0,
            remaining_edge_bps=1.0,
            conflict_threshold_bps=5.0,
            min_calibrated_edge_bps=3.0,
        ),
    )
    _expect_contract_code(
        "REALIZED_MOVE_IN_EX_ANTE_CONFLICT",
        lambda: v32_sim.evaluate_post_absorption_conflict(
            tested_evidence_id="ev-live",
            reference_curve=curve,
            tested_bubble_observation_bps=-18.0,
            parity_forecast_bps=20.0,
            remaining_edge_bps=1.0,
            conflict_threshold_bps=5.0,
            min_calibrated_edge_bps=3.0,
            is_realized_outcome=True,
        ),
    )
    assessment = v32_sim.evaluate_post_absorption_conflict(
        tested_evidence_id="ev-live",
        reference_curve=curve,
        tested_bubble_observation_bps=-18.0,
        parity_forecast_bps=20.0,
        remaining_edge_bps=1.0,
        conflict_threshold_bps=5.0,
        min_calibrated_edge_bps=3.0,
    )
    if (
        abs(assessment.expected_bubble_bps + 8.0) > 1e-9
        or abs(assessment.expected_total_bps - 12.0) > 1e-9
        or abs(assessment.signed_residual_bps + 10.0) > 1e-9
        or abs(assessment.severity_bps - 10.0) > 1e-9
        or not assessment.abstain_triggered
    ):
        raise HarnessFailure("POISON_NOT_DETECTED", "conflict arithmetic mismatch")


def _blind_packet(headlines=()) -> "v32_arb.BlindObservationPacket":
    return v32_arb.BlindObservationPacket(
        cycle_id="cycle-stage3",
        as_of_epoch=_ORIGIN,
        xau_spot=2400.0,
        herat_toman=300000.0,
        abshodeh_toman=400000.0,
        venue_states={"XAU": "OPEN", "HERAT": "OPEN", "BUBBLE": "OPEN"},
        buy_count_5m=12,
        sell_count_5m=9,
        opposing_age_sec=(15, 40),
        has_opposing_mask=(True, False),
        valid_elapsed_mask=(True, True),
        headlines=headlines,
    )


def _check_t4b_blind_pass1_invariant_and_wall() -> None:
    early = v32_arb.BlindHeadline("h1", "wire", "Gold steadies", _ORIGIN - 60)
    late = v32_arb.BlindHeadline("h2", "wire", "Herat opens", _ORIGIN - 30)
    first = v32_arb.build_blind_pass1_request(_blind_packet((early, late)))
    second = v32_arb.build_blind_pass1_request(_blind_packet((late, early)))
    if first.prompt_bytes != second.prompt_bytes:
        raise HarnessFailure("POISON_NOT_DETECTED", "blind prompt is not canonical")
    if first.cache_key != second.cache_key:
        raise HarnessFailure("POISON_NOT_DETECTED", "blind cache key is not stable")
    leaked = v32_arb.BlindHeadline(
        "h3", "wire", "p50_bps 42 says BUY", _ORIGIN - 10
    )
    _expect_contract_code(
        "BLIND_WALL_BREACH",
        lambda: v32_arb.build_blind_pass1_request(_blind_packet((leaked,))),
    )
    _expect_contract_code(
        "BLIND_UNKNOWN_FIELD",
        lambda: v32_arb.BlindObservationPacket.from_observation_mapping(
            {
                "cycle_id": "cycle-stage3",
                "as_of_epoch": _ORIGIN,
                "xau_spot": 2400.0,
                "herat_toman": 300000.0,
                "abshodeh_toman": 400000.0,
                "venue_states": {"XAU": "OPEN"},
                "buy_count_5m": 1,
                "sell_count_5m": 1,
                "opposing_age_sec": (1,),
                "has_opposing_mask": (True,),
                "valid_elapsed_mask": (True,),
                "quant_core_4a": {"p50_bps": 10.0},
            }
        ),
    )
    cache = v32_arb.IsolatedCacheStore()
    cache.record(first, "response")
    # ``P2-05``: write-time content collision is blocked (no silent overwrite).
    _expect_contract_code(
        "CACHE_CONTENT_COLLISION",
        lambda: cache.record_raw(first.cache_key, first.prompt_bytes + b"x", "poisoned"),
    )
    # Same-bytes different-response is a response conflict.
    _expect_contract_code(
        "CACHE_RESPONSE_CONFLICT",
        lambda: cache.record_raw(first.cache_key, first.prompt_bytes, "different"),
    )
    # A seeded store with different bytes is still caught at read time.
    seeded = v32_arb.IsolatedCacheStore()
    seeded.record_raw(first.cache_key, first.prompt_bytes + b"x", "poisoned")
    _expect_contract_code("CACHE_CONTENT_COLLISION", lambda: seeded.lookup(first))


def _check_t4b_rejects_dabshodeh_and_missing_factor_flat_fallback() -> None:
    fixture = _stage3_fixture(n_paths=5)
    result_4a = fixture["result_4a"]
    cycle = fixture["cycle"]
    decisions = fixture["decisions"]
    registry = fixture["registry"]
    direct = v32_arb.FactorShiftProposal(
        proposal_id="direct",
        cycle_id=cycle.cycle_id,
        decision_id=decisions[60].decision_id,
        emitted_epoch=_ORIGIN,
        consumed_epoch=_ORIGIN,
        target_factor="XAU",
        factor_shifts_bps={"XAU": 5.0},
        incremental_evidence_ids=("ev-meta",),
        dabshodeh_bps=4.0,
    )
    _expect_contract_code(
        "DIRECT_ABSHODEH_SHIFT_FORBIDDEN",
        lambda: v32_arb.validate_4b_proposal(
            direct,
            cycle=cycle,
            decisions=decisions,
            verified_evidence_registry=registry,
        ),
    )
    committee = v32_arb.run_4b_committee(
        result_4a=result_4a,
        cycle=cycle,
        decisions=decisions,
        proposals=[direct],
        capabilities=fixture["capabilities"],
        verified_evidence_registry=registry,
    )
    if not committee.rejected_proposals or (
        committee.rejected_proposals[0].code != "DIRECT_ABSHODEH_SHIFT_FORBIDDEN"
    ):
        raise HarnessFailure(
            "POISON_NOT_DETECTED", "committee accepted a direct Abshodeh shift"
        )
    if dict(committee.quantiles(60)) != dict(result_4a.quantiles(60)):
        raise HarnessFailure(
            "POISON_NOT_DETECTED", "rejected proposal changed quant_core_4a"
        )

    placeholder = dataclasses.replace(result_4a, ensemble=None, innovations=None)
    shift = v32_arb.FactorShiftProposal(
        proposal_id="no-paths",
        cycle_id=cycle.cycle_id,
        decision_id=decisions[60].decision_id,
        emitted_epoch=_ORIGIN,
        consumed_epoch=_ORIGIN,
        target_factor="XAU",
        factor_shifts_bps={"XAU": 40.0},
        incremental_evidence_ids=("ev-meta",),
    )
    preserved = v32_arb.recompose_4b_factor_only(
        placeholder,
        shift,
        cycle=cycle,
        decisions=decisions,
        verified_evidence_registry=registry,
    )
    if (
        preserved.fallback_reason != v32_arb.FALLBACK_MISSING_FACTOR_PATHS
        or preserved.flat_shift_fallback_used
        or not preserved.preserved_4a
    ):
        raise HarnessFailure(
            "POISON_NOT_DETECTED", "missing factor paths used a flat-shift fallback"
        )
    if dict(preserved.horizon_quantiles_bps[60]) != dict(result_4a.quantiles(60)):
        raise HarnessFailure(
            "POISON_NOT_DETECTED",
            "missing factor paths did not preserve 4A bit-for-bit",
        )
    committee_missing = v32_arb.run_4b_committee(
        result_4a=placeholder,
        cycle=cycle,
        decisions=decisions,
        proposals=[shift],
        capabilities=fixture["capabilities"],
        verified_evidence_registry=registry,
    )
    if dict(committee_missing.quantiles(60)) != dict(result_4a.quantiles(60)):
        raise HarnessFailure(
            "POISON_NOT_DETECTED", "committee flat-shifted without factor paths"
        )


def _check_t4b_collective_cap_and_late_response_rejected() -> None:
    fixture = _stage3_fixture(n_paths=5)
    result_4a = fixture["result_4a"]
    cycle = fixture["cycle"]
    decisions = fixture["decisions"]
    registry = fixture["registry"]
    huge = v32_arb.FactorShiftProposal(
        proposal_id="huge",
        cycle_id=cycle.cycle_id,
        decision_id=decisions[60].decision_id,
        emitted_epoch=_ORIGIN,
        consumed_epoch=_ORIGIN,
        target_factor="XAU",
        factor_shifts_bps={"XAU": 2000.0},
        incremental_evidence_ids=("ev-meta",),
    )
    recomposed = v32_arb.recompose_4b_factor_only(
        result_4a,
        huge,
        cycle=cycle,
        decisions=decisions,
        verified_evidence_registry=registry,
    )
    if recomposed.alpha >= 1.0:
        raise HarnessFailure("POISON_NOT_DETECTED", "collective cap was not scaled")
    if recomposed.factor_identity_error > 1e-9:
        raise HarnessFailure(
            "POISON_NOT_DETECTED", "recomposition broke the three-factor identity"
        )
    for horizon, cap in v32_arb.COLLECTIVE_CAPS_BPS.items():
        drift = abs(
            recomposed.p50_after_bps[horizon] - recomposed.p50_4a_bps[horizon]
        )
        if drift > cap + 1e-9:
            raise HarnessFailure(
                "POISON_NOT_DETECTED",
                f"{horizon}m p50 drift {drift} exceeds cap {cap}",
            )

    late = v32_arb.FactorShiftProposal(
        proposal_id="late",
        cycle_id=cycle.cycle_id,
        decision_id=decisions[60].decision_id,
        emitted_epoch=_ORIGIN + 400,
        consumed_epoch=_ORIGIN + 401,
        target_factor="XAU",
        factor_shifts_bps={"XAU": 5.0},
        incremental_evidence_ids=("ev-meta",),
    )
    committee = v32_arb.run_4b_committee(
        result_4a=result_4a,
        cycle=cycle,
        decisions=decisions,
        proposals=[late],
        capabilities=fixture["capabilities"],
        verified_evidence_registry=registry,
    )
    codes = {item.code for item in committee.rejected_proposals}
    if "LATE_4B_RESPONSE" not in codes:
        raise HarnessFailure("POISON_NOT_DETECTED", f"late response accepted: {codes}")
    if dict(committee.quantiles(60)) != dict(result_4a.quantiles(60)):
        raise HarnessFailure(
            "POISON_NOT_DETECTED", "late proposal changed the locked 4A output"
        )


# ---------------------------------------------------------------------------
# Stage 4 fail-closed meta-checks (wave-2 challengers)
# ---------------------------------------------------------------------------


def _w2_ttm_fixture(n_paths: int = 4):
    cycle = _cycle("cycle-w2-ttm", _ORIGIN - 600)
    decisions = {
        horizon: DecisionSpec(
            decision_id=f"dec-w2-ttm-{horizon}",
            cycle_id="cycle-w2-ttm",
            horizon_minutes=horizon,
            origin_close_epoch=_ORIGIN,
            target_close_epoch=_ORIGIN + 60 * horizon,
            decision_deadline_epoch=_ORIGIN + 300,
        )
        for horizon in (30, 60, 240)
    }
    all_open = (True,) * v32_sim.STEPS_PER_TRAJECTORY
    masks = v32_sim.VenueStepMasks(
        xau_open=all_open, herat_open=all_open, tehran_open=all_open
    )
    origin = v32_sim.OriginPrices(2400.0, 300000.0, 400000.0)
    curve = v32_sim.ConditionalBubbleCurve(
        flat_p50_bps=0.0, beta_up=-0.4, beta_down=-0.4
    )
    grid = v32_sim.SharedLatentGrid(
        "cycle-w2-ttm", _ORIGIN, n_paths, "stage4-meta"
    )
    innovations = v32_sim.gaussian_fallback(
        grid, ((4.0, 0.0, 0.0), (0.0, 4.0, 0.0), (0.0, 0.0, 0.5))
    )
    return cycle, decisions, masks, origin, curve, innovations


def _w2_ttm_config(**overrides) -> "v32_ttm.TtmChallengerConfig":
    values = dict(
        enabled=True,
        session_state=v32_ttm.TTM_SESSION_INTRADAY,
        mode=v32_ttm.TTM_MODE_POST60_CONTINUATION,
        horizon_minutes=240,
        shift_240m_bps=30.0,
    )
    values.update(overrides)
    return v32_ttm.TtmChallengerConfig(**values)


def _check_w2_leadlag_48900s_gap_masked_and_excluded_from_reopen() -> None:
    usdt = [
        v32_leadlag.AssetBarPoint(t, t, 100.0) for t in (0, 48600, 48900)
    ]
    herat = [
        v32_leadlag.AssetBarPoint(0, 0, 100.0),
        v32_leadlag.AssetBarPoint(48900, 48900, 101.0),
    ]
    usdt_return = v32_leadlag.compute_dual_endpoint_return(
        usdt, query_epoch=48900, information_cutoff_epoch=48900
    )
    herat_return = v32_leadlag.compute_dual_endpoint_return(
        herat, query_epoch=48900, information_cutoff_epoch=48900
    )
    if usdt_return.is_missing or usdt_return.return_bps != 0.0:
        raise HarnessFailure(
            "POISON_NOT_DETECTED", "USDT 5m return was not exactly 0.0"
        )
    if not (
        herat_return.is_missing
        and herat_return.return_bps is None
        and herat_return.missing_reason
        == v32_leadlag.MISSING_STALE_START_ENDPOINT
        and herat_return.actual_elapsed_sec == 48900
    ):
        raise HarnessFailure(
            "POISON_NOT_DETECTED",
            f"HERAT outage not masked: {herat_return}",
        )
    catchup = v32_leadlag.compute_catchup_usdt_minus_herat_5m(
        usdt_return, herat_return
    )
    if not catchup.is_missing or catchup.catchup_bps is not None:
        raise HarnessFailure(
            "POISON_NOT_DETECTED",
            f"catchup leaked across 48,900s outage: {catchup}",
        )
    gap = v32_leadlag.classify_gap_event("HERAT_FX", 0, 48900)
    if gap.classification != v32_leadlag.GAP_GENUINE_REOPEN:
        raise HarnessFailure(
            "POISON_NOT_DETECTED", f"spanned closure classified {gap.classification}"
        )
    missing_selector = v32_leadlag.filter_reopen_jump_samples(
        [v32_leadlag.ReopenJumpSample("HERAT_FX", 0, 48900, None, gap)]
    )
    if missing_selector.included:
        raise HarnessFailure(
            "POISON_NOT_DETECTED", "missing-return sample entered reopen estimation"
        )
    outage = v32_leadlag.classify_gap_event("HERAT_FX", 48600, 50100)
    if outage.classification != v32_leadlag.GAP_MID_SESSION_OUTAGE:
        raise HarnessFailure(
            "POISON_NOT_DETECTED", f"mid-session gap classified {outage.classification}"
        )
    outage_selector = v32_leadlag.filter_reopen_jump_samples(
        [v32_leadlag.ReopenJumpSample("HERAT_FX", 48600, 50100, 12.0, outage)]
    )
    if outage_selector.included:
        raise HarnessFailure(
            "POISON_NOT_DETECTED", "mid-session outage sample entered reopen estimation"
        )


def _check_w2_memory_zero_support_disabled_and_integrity_halt_unbypassable() -> None:
    capabilities = resolve_capability_grant(
        ("center",), declared_capabilities=("center",)
    )
    engine = v32_memory.CanonicalMemoryEngine(capabilities=capabilities)
    decision = engine.evaluate([], cutoff_epoch=_ORIGIN)
    if (
        decision.enabled
        or decision.reliability_weight != 0.0
        or decision.status != v32_memory.STATUS_DISABLED_INSUFFICIENT
    ):
        raise HarnessFailure(
            "POISON_NOT_DETECTED", f"zero support memory state {decision}"
        )
    halted = v32_memory.CanonicalMemoryEngine(
        min_pairs=5,
        min_sessions=2,
        soft_floor=0.15,
        data_integrity_halt=True,
        capabilities=capabilities,
    )
    rows = [
        v32_memory.PairedSettledOutcome(
            f"halt-{index}",
            "slow",
            _ORIGIN - 5000,
            _ORIGIN - 4700,
            _ORIGIN - 4600,
            "EXACT",
            True,
            f"session-{index % 10}",
            f"cluster-{index % 3}",
            1.0,
            10.0,
            1.0,
        )
        for index in range(40)
    ]
    decision = halted.evaluate(rows, cutoff_epoch=_ORIGIN)
    if (
        decision.enabled
        or decision.reliability_weight != 0.0
        or decision.status != v32_memory.STATUS_HALTED_INTEGRITY
    ):
        raise HarnessFailure(
            "POISON_NOT_DETECTED",
            f"soft floor bypassed the integrity halt: {decision}",
        )


def _w2_calibration_rows(per_session: int, sessions: int, *, varying: bool):
    rows = []
    for session in range(sessions):
        for index in range(per_session):
            residual = (
                float(((session + index) % 9) - 4) * 3.0 if varying else 5.0
            )
            rows.append(
                v32_memory.CalibrationRow(
                    f"cal-{session}-{index}",
                    30,
                    "OPEN",
                    "CALM",
                    f"session-{session}",
                    _ORIGIN,
                    _ORIGIN,
                    0.0,
                    residual,
                )
            )
    return rows


def _check_w2_calibration_session_thresholds_40_and_120_enforced() -> None:
    capabilities = resolve_capability_grant(
        ("scale",), declared_capabilities=("scale",)
    )
    calibrator = v32_memory.StagedSessionCalibrator(capabilities=capabilities)
    quantiles = {"P10": -10.0, "P25": -4.0, "P50": 1.0, "P75": 6.0, "P90": 12.0}
    cutoff = _ORIGIN + 2 * v32_memory.MIN_CALIBRATION_EMBARGO_SECONDS
    try:
        calibrator.fit(
            _w2_calibration_rows(2, 2, varying=False),
            fit_cutoff_epoch=cutoff,
            embargo_seconds=v32_memory.MIN_CALIBRATION_EMBARGO_SECONDS - 1,
        )
    except ContractViolation as exc:
        if exc.code != "EMBARGO_TOO_SHORT":
            raise HarnessFailure(
                "POISON_NOT_DETECTED", f"embargo probe returned {exc.code}"
            ) from exc
    else:
        raise HarnessFailure("POISON_NOT_DETECTED", "short embargo was accepted")

    fit0 = calibrator.fit(
        _w2_calibration_rows(34, 15, varying=False), fit_cutoff_epoch=cutoff
    )
    stage0 = calibrator.calibrate(
        quantiles, fit=fit0, horizon_minutes=30, venue_state="OPEN", regime="CALM"
    )
    if stage0.stage != v32_memory.CALIBRATION_STAGE_0 or dict(
        stage0.quantiles_bps
    ) != quantiles:
        raise HarnessFailure(
            "POISON_NOT_DETECTED",
            f"510-bar/15-session calibration was not identity: {stage0.stage}",
        )
    fit1 = calibrator.fit(
        _w2_calibration_rows(2, 50, varying=False), fit_cutoff_epoch=cutoff
    )
    stage1 = calibrator.calibrate(
        quantiles, fit=fit1, horizon_minutes=30, venue_state="OPEN", regime="CALM"
    )
    if (
        stage1.stage != v32_memory.CALIBRATION_STAGE_1
        or stage1.scale < 1.0
        or stage1.quantiles_bps["P50"] != quantiles["P50"]
    ):
        raise HarnessFailure(
            "POISON_NOT_DETECTED", f"stage-1 calibration invalid: {stage1}"
        )
    fit2 = calibrator.fit(
        _w2_calibration_rows(1, 130, varying=True), fit_cutoff_epoch=cutoff
    )
    stage2 = calibrator.calibrate(
        quantiles, fit=fit2, horizon_minutes=30, venue_state="OPEN", regime="CALM"
    )
    ordered = [
        stage2.quantiles_bps[key] for key in ("P10", "P25", "P50", "P75", "P90")
    ]
    if (
        stage2.stage != v32_memory.CALIBRATION_STAGE_2
        or ordered != sorted(ordered)
        or stage2.quantiles_bps["P50"] != quantiles["P50"]
    ):
        raise HarnessFailure(
            "POISON_NOT_DETECTED", f"stage-2 calibration invalid: {stage2}"
        )


def _check_w2_ttm_banned_at_30m_60m_and_freezes_steps_1_to_12() -> None:
    for bad in (
        _w2_ttm_config(horizon_minutes=30),
        _w2_ttm_config(horizon_minutes=60),
        _w2_ttm_config(horizon_30m_bps=1.0),
        _w2_ttm_config(horizon_60m_bps=-1.0),
        _w2_ttm_config(nested_legacy_ttm_active=True),
    ):
        _expect_contract_code(
            "TTM_FORBIDDEN_SHORT_HORIZON",
            lambda config=bad: v32_ttm.validate_ttm_request(config),
        )
    for bad in (
        _w2_ttm_config(early_scale_delta=0.1),
        _w2_ttm_config(early_policy_override="aggressive"),
        _w2_ttm_config(early_committee_shift_bps=2.0),
    ):
        _expect_contract_code(
            "TTM_EARLY_PARAMETER_MUTATION",
            lambda config=bad: v32_ttm.validate_ttm_request(config),
        )
    _, _, masks, origin, curve, innovations = _w2_ttm_fixture(3)
    baseline = v32_ttm.simulate_ttm_continuation(
        origin=origin,
        masks=masks,
        curve=curve,
        baseline_innovations=innovations,
        config=_w2_ttm_config(enabled=False),
        cycle_id="w2-ttm-baseline",
    )
    spread = v32_ttm.apply_naive_backward_spread(innovations, 48.0)
    candidate = v32_sim.simulate_trajectory_ensemble(
        origin, masks, curve, spread, cycle_id="w2-ttm-spread"
    )
    _expect_contract_code(
        "TTM_PREFIX_LEAKAGE",
        lambda: v32_ttm.assert_ttm_prefix_frozen(baseline, candidate),
    )
    frozen = v32_ttm.simulate_ttm_continuation(
        origin=origin,
        masks=masks,
        curve=curve,
        baseline_innovations=innovations,
        config=_w2_ttm_config(),
        cycle_id="w2-ttm-intraday",
    )
    v32_ttm.assert_ttm_prefix_frozen(baseline, frozen)
    if (
        frozen.cumulative_r_a_bps[0][47]
        <= baseline.cumulative_r_a_bps[0][47]
    ):
        raise HarnessFailure(
            "POISON_NOT_DETECTED", "intraday TTM did not shift the 240m horizon"
        )


def _check_w2_ttm_overnight_four_cell_a_eq_c_and_b_eq_d() -> None:
    cycle, decisions, masks, origin, curve, innovations = _w2_ttm_fixture(4)
    result = v32_ttm.run_ttm_four_cell_comparison(
        cycle=cycle,
        decisions=decisions,
        origin=origin,
        masks=masks,
        curve=curve,
        baseline_innovations=innovations,
        config=_w2_ttm_config(session_state=v32_ttm.TTM_SESSION_OVERNIGHT),
    )
    if not result.overnight_exact:
        raise HarnessFailure(
            "POISON_NOT_DETECTED", "overnight four-cell was not marked exact"
        )
    for field in (
        "eps_b_bps",
        "delta_b_bps",
        "r_a_bps",
        "cumulative_r_a_bps",
        "a_direct_toman",
    ):
        if getattr(result.cell_a.ensemble, field) != getattr(
            result.cell_c.ensemble, field
        ):
            raise HarnessFailure(
                "POISON_NOT_DETECTED", f"overnight A/C diverged on {field}"
            )
        if getattr(result.cell_b.ensemble, field) != getattr(
            result.cell_d.ensemble, field
        ):
            raise HarnessFailure(
                "POISON_NOT_DETECTED", f"overnight B/D diverged on {field}"
            )
    for horizon in (30, 60, 240):
        if dict(result.cell_a.quantiles_bps[horizon]) != dict(
            result.cell_c.quantiles_bps[horizon]
        ):
            raise HarnessFailure(
                "POISON_NOT_DETECTED", f"overnight A/C {horizon}m quantiles diverged"
            )
        if dict(result.cell_b.quantiles_bps[horizon]) != dict(
            result.cell_d.quantiles_bps[horizon]
        ):
            raise HarnessFailure(
                "POISON_NOT_DETECTED", f"overnight B/D {horizon}m quantiles diverged"
            )


def _check_w2_watchdog_passive_family_isolation_and_escalation_gate() -> None:
    engine = v32_memory.WatchdogEscalationEngine()
    quantiles = {"P10": -1.0, "P25": -0.5, "P50": 0.0, "P75": 0.5, "P90": 1.0}
    passive = engine.evaluate(passive_family_divergence_bps=100.0)
    if (
        passive.state != v32_memory.WATCHDOG_ALERT_PASSIVE
        or not passive.passive_alert
        or passive.halt_trading
        or passive.numeric_shift_bps != 0.0
    ):
        raise HarnessFailure(
            "POISON_NOT_DETECTED", f"passive alert state {passive}"
        )
    if dict(engine.apply_to_quantiles(quantiles)) != quantiles:
        raise HarnessFailure(
            "POISON_NOT_DETECTED", "passive alert mutated 4A/4B quantiles"
        )
    halt = engine.evaluate(nonfinite_inputs=True)
    if halt.state != v32_memory.WATCHDOG_HALT_INTEGRITY or not halt.halt_trading:
        raise HarnessFailure(
            "POISON_NOT_DETECTED", f"integrity fault state {halt}"
        )
    latency = engine.evaluate(latency_ms=engine.latency_budget_ms + 1.0)
    if latency.state != v32_memory.WATCHDOG_ESCALATE_REVIEW:
        raise HarnessFailure(
            "POISON_NOT_DETECTED", f"latency breach state {latency}"
        )
    _expect_contract_code(
        "WATCHDOG_NUMERIC_SHIFT_FORBIDDEN",
        lambda: v32_memory.WatchdogDecision(
            state=v32_memory.WATCHDOG_OK,
            halt_trading=False,
            escalate_review=False,
            passive_alert=False,
            alerts=(),
            numeric_shift_bps=1.0,
        ),
    )


_S5_HOLDOUT_START = 1797000000
_S5_TRAINING_CUTOFF = _S5_HOLDOUT_START - 86400
_S5_BASE_TOMAN = 112000000.0


def _s5_quantiles(center: float, half: float):
    return {
        "P10": center - half,
        "P25": center - half * 0.5,
        "P50": center,
        "P75": center + half * 0.5,
        "P90": center + half,
    }


def _s5_probs():
    return {"UP": 0.8, "RANGE": 0.1, "DOWN": 0.1}


def _s5_anchor(
    anchor_id: str,
    *,
    horizon: int = 60,
    session: str = "sess-1",
    cluster: str = "",
    origin: int | None = None,
    active: bool = True,
    inside: bool = True,
    pred_error: float = 500.0,
    energy: float = 0.01,
) -> "v32_release.HoldoutAnchorRecord":
    policy_quantiles = (
        _s5_quantiles(0.0, 100.0) if inside else _s5_quantiles(200.0, 50.0)
    )
    return v32_release.HoldoutAnchorRecord(
        anchor_id=anchor_id,
        origin_epoch=(
            _S5_HOLDOUT_START + 60 if origin is None else origin
        ),
        horizon_minutes=horizon,
        tehran_session_id=session,
        event_cluster_id=cluster,
        venue_regime="TEHRAN_OPEN|HERAT_OPEN|XAU_OPEN",
        is_scheduled=True,
        realized_abshodeh_toman=_S5_BASE_TOMAN,
        realized_return_bps=0.0,
        realized_class="UP",
        raw_pred_toman=_S5_BASE_TOMAN,
        raw_quantiles_bps=_s5_quantiles(0.0, 500.0),
        raw_probs=_s5_probs(),
        raw_energy_score_bps=energy,
        policy_active_call=active,
        policy_pred_toman=_S5_BASE_TOMAN + pred_error,
        policy_quantiles_bps=policy_quantiles,
        policy_probs=_s5_probs(),
        policy_energy_score_bps=energy,
    )


def _s5_comparator(anchor: "v32_release.HoldoutAnchorRecord"):
    return v32_release.HoldoutAnchorRecord(
        anchor_id=anchor.anchor_id,
        origin_epoch=anchor.origin_epoch,
        horizon_minutes=anchor.horizon_minutes,
        tehran_session_id=anchor.tehran_session_id,
        event_cluster_id=anchor.event_cluster_id,
        venue_regime=anchor.venue_regime,
        is_scheduled=anchor.is_scheduled,
        realized_abshodeh_toman=anchor.realized_abshodeh_toman,
        realized_return_bps=anchor.realized_return_bps,
        realized_class=anchor.realized_class,
        raw_pred_toman=anchor.realized_abshodeh_toman + 20500.0,
        raw_quantiles_bps=_s5_quantiles(0.0, 400.0),
        raw_probs={"UP": 0.2, "RANGE": 0.4, "DOWN": 0.4},
        raw_energy_score_bps=2.0,
        policy_active_call=anchor.policy_active_call,
        policy_pred_toman=anchor.realized_abshodeh_toman + 20500.0,
        policy_quantiles_bps=_s5_quantiles(0.0, 400.0),
        policy_probs={"UP": 0.2, "RANGE": 0.4, "DOWN": 0.4},
        policy_energy_score_bps=2.0,
    )


def _s5_metadata(**overrides):
    values = dict(
        training_cutoff_epoch=_S5_TRAINING_CUTOFF,
        holdout_start_epoch=_S5_HOLDOUT_START,
        used_train_origin_ids=frozenset({"train-origin"}),
        used_train_session_ids=frozenset({"train-session"}),
        used_train_cluster_ids=frozenset({"train-cluster"}),
        used_selection_origin_ids=frozenset({"select-origin"}),
        used_selection_session_ids=frozenset({"select-session"}),
        used_selection_cluster_ids=frozenset({"select-cluster"}),
        used_calibration_origin_ids=frozenset({"calib-origin"}),
        used_calibration_session_ids=frozenset({"calib-session"}),
        used_calibration_cluster_ids=frozenset({"calib-cluster"}),
    )
    values.update(overrides)
    return v32_release.HoldoutAuditMetadata(**values)


def _s5_operational():
    samples = (10.0, 20.0, 30.0, 40.0, 50.0)
    return v32_release.OperationalMetricsSnapshot(
        latency_scope=v32_release.LATENCY_SCOPE_INCREMENTAL_BUS,
        latency_samples_ms=samples,
        p50_ms=v32_release.compute_percentile(samples, 0.50),
        p95_ms=v32_release.compute_percentile(samples, 0.95),
        p99_ms=v32_release.compute_percentile(samples, 0.99),
        full_readiness_sec=5.0,
        peak_rss_mb=200.0,
        backlog_count=0,
        deadline_breach_count=0,
    )


def _s5_bundle(anchors, *, comparators=None, **overrides):
    anchors = tuple(anchors)
    if comparators is None:
        comparators = {
            name: tuple(_s5_comparator(anchor) for anchor in anchors)
            for name in v32_release.REQUIRED_COMPARATOR_NAMES
        }
    values = dict(
        bundle_id="harness-bundle",
        bundle_kind=v32_release.BUNDLE_KIND_LIVE_SOAK,
        is_live_shadow_soak=True,
        owner_promotion_authorized=True,
        live_shadow_soak_sessions=40,
        holdout_metadata=_s5_metadata(),
        candidate_anchors=anchors,
        comparator_anchors_by_name=comparators,
        operational_snapshot=_s5_operational(),
        rollback_route_a_passed=True,
        rollback_route_b_passed=True,
        n_bootstrap=400,
        bundle_origin=v32_release.BUNDLE_ORIGIN_SHADOW_LEDGER,
        git_commit_sha="a" * 40,
        ledger_digest_sha256="b" * 64,
    )
    values.update(overrides)
    return v32_release.LiveEvidenceBundle(**values)

def _check_s5_holdout_contamination_and_embargo_rejected() -> None:
    anchors = [
        _s5_anchor("a", session="sess-1"),
        _s5_anchor("b", horizon=30, session="sess-2"),
    ]
    _expect_contract_code(
        "HOLDOUT_EMBARGO_VIOLATION",
        lambda: v32_release.validate_holdout_integrity(
            anchors,
            _s5_metadata(training_cutoff_epoch=_S5_HOLDOUT_START - 86399),
        ),
    )
    _expect_contract_code(
        "HOLDOUT_PRE_EMBARGO_ANCHOR",
        lambda: v32_release.validate_holdout_integrity(
            [_s5_anchor("early", origin=_S5_HOLDOUT_START - 1)],
            _s5_metadata(),
        ),
    )
    for kwargs in (
        {"used_train_origin_ids": frozenset({"a"})},
        {"used_selection_session_ids": frozenset({"sess-1"})},
        {"used_calibration_cluster_ids": frozenset({"cluster-1"})},
    ):
        probe = (
            [_s5_anchor("a", session="sess-1", cluster="cluster-1")]
            if "used_calibration_cluster_ids" in kwargs
            else anchors
        )
        _expect_contract_code(
            "HOLDOUT_CONTAMINATION",
            lambda probe=probe, kwargs=kwargs: v32_release.validate_holdout_integrity(
                probe, _s5_metadata(**kwargs)
            ),
        )


def _check_s5_synthetic_bundle_rejected_for_live_release() -> None:
    anchors = [_s5_anchor("a"), _s5_anchor("b", session="sess-2")]
    verdict = v32_release.evaluate_release_gate(
        _s5_bundle(
            anchors,
            bundle_kind=v32_release.BUNDLE_KIND_SYNTHETIC,
            is_live_shadow_soak=False,
        )
    )
    if verdict.passed or "SYNTHETIC_EVIDENCE_FORBIDDEN_FOR_RELEASE" not in verdict.violations:
        raise HarnessFailure(
            "POISON_NOT_DETECTED", f"synthetic bundle verdict {verdict.violations}"
        )


def _check_s5_three_view_abstention_disclosure_enforced() -> None:
    anchors = [
        _s5_anchor("active", active=True, inside=True),
        _s5_anchor("idle-1", session="sess-2", active=False, inside=False),
        _s5_anchor("idle-2", session="sess-3", active=False, inside=False),
    ]
    disclosure = v32_release.build_three_view_disclosure(anchors, 60)
    if abs(disclosure.abstention_rate - (2.0 / 3.0)) > 1e-9:
        raise HarnessFailure(
            "POISON_NOT_DETECTED", f"abstention {disclosure.abstention_rate}"
        )
    if disclosure.active_call_coverage.anchor_count != 1:
        raise HarnessFailure(
            "POISON_NOT_DETECTED", "active-only view did not isolate the one call"
        )
    verdict = v32_release.evaluate_release_gate(_s5_bundle(anchors))
    if "ABSTENTION_RATE_EXCEEDED:60" not in verdict.violations:
        raise HarnessFailure(
            "POISON_NOT_DETECTED", f"abstention not enforced {verdict.violations}"
        )


def _check_s5_latency_p99_250ms_and_deadline_breach_rejected() -> None:
    samples = tuple([883.0] * 99 + [10.0])
    snapshot = v32_release.OperationalMetricsSnapshot(
        latency_scope=v32_release.LATENCY_SCOPE_INCREMENTAL_BUS,
        latency_samples_ms=samples,
        p50_ms=v32_release.compute_percentile(samples, 0.50),
        p95_ms=v32_release.compute_percentile(samples, 0.95),
        p99_ms=v32_release.compute_percentile(samples, 0.99),
        full_readiness_sec=5.0,
        peak_rss_mb=200.0,
        backlog_count=0,
        deadline_breach_count=1,
    )
    verdict = v32_release.OperationalBoundsEvaluator().evaluate(snapshot)
    for code in (
        "INCREMENTAL_BUS_P99_EXCEEDED",
        "DEADLINE_BREACH_DETECTED",
    ):
        if code not in verdict.violations:
            raise HarnessFailure(
                "POISON_NOT_DETECTED", f"{code} missing from {verdict.violations}"
            )
    legacy = v32_release.OperationalMetricsSnapshot(
        latency_scope="FULL_BUS_TOTAL",
        latency_samples_ms=(883.0,),
        p50_ms=883.0,
        p95_ms=883.0,
        p99_ms=883.0,
        full_readiness_sec=5.0,
        peak_rss_mb=200.0,
        backlog_count=0,
        deadline_breach_count=0,
    )
    if "AMBIGUOUS_LATENCY_SCOPE" not in (
        v32_release.OperationalBoundsEvaluator().evaluate(legacy).violations
    ):
        raise HarnessFailure(
            "POISON_NOT_DETECTED", "legacy full-bus scope was not rejected"
        )


def _check_s5_rollback_route_a_specialists_to_baselines() -> None:
    result = v32_release.run_rollback_route_a_disable_specialists()
    if not result.ok():
        raise HarnessFailure("POISON_NOT_DETECTED", f"route A failed {result.violations}")
    leak = v32_release.run_rollback_route_a_disable_specialists(
        inject_fault="specialist_leak"
    )
    if leak.ok() or "ROLLBACK_SPECIALIST_LEAK" not in leak.violations:
        raise HarnessFailure(
            "POISON_NOT_DETECTED", "specialist leak did not fail closed"
        )


def _check_s5_rollback_route_b_full_fallback_to_incumbent() -> None:
    result = v32_release.run_rollback_route_b_full_incumbent_fallback()
    if not result.ok() or result.incumbent_store_sha256_before != (
        result.incumbent_store_sha256_after
    ):
        raise HarnessFailure("POISON_NOT_DETECTED", f"route B failed {result.violations}")
    divergent = v32_release.run_rollback_route_b_full_incumbent_fallback(
        inject_fault="prompt_divergence"
    )
    if divergent.ok() or "PROMPT_DIGEST_DIVERGENCE" not in divergent.violations:
        raise HarnessFailure(
            "POISON_NOT_DETECTED", "prompt divergence did not fail closed"
        )


def _check_s5_session_calendar_cram_rejected() -> None:
    anchors = [
        _s5_anchor(
            f"cram-{index}",
            session=f"sess-{index:03d}",
            origin=_S5_HOLDOUT_START + 60 + index * 60,
        )
        for index in range(40)
    ]
    _expect_contract_code(
        "SESSION_CALENDAR_MISMATCH",
        lambda: v32_release.validate_holdout_integrity(anchors, _s5_metadata()),
    )


def _check_s5_holdout_metadata_non_list_rejected() -> None:
    payload = _s5_metadata().to_dict()
    payload["used_train_origin_ids"] = "train-origin"
    _expect_contract_code(
        "INVALID_EVIDENCE_BUNDLE",
        lambda: v32_release.HoldoutAuditMetadata.from_dict(payload),
    )


def _check_s5_non_regular_bundle_rejected() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        alias = Path(tmp) / "stdin-alias.json"
        alias.symlink_to("/dev/stdin")
        verdict = v32_release.evaluate_release_gate_from_path(alias)
    if verdict.violations != ("NON_REGULAR_EVIDENCE_BUNDLE",):
        raise HarnessFailure(
            "POISON_NOT_DETECTED", f"non-regular bundle verdict {verdict.violations}"
        )


def _check_p2_01_historical_tehran_dst_2021() -> None:
    epoch = int(datetime(2021, 7, 5, 9, 0, tzinfo=TEHRAN_TZ).timestamp())
    expected = int(datetime(2021, 7, 5, 4, 30, tzinfo=timezone.utc).timestamp())
    if epoch != expected:
        raise HarnessFailure(
            "POISON_NOT_DETECTED",
            f"2021-07-05 09:00 Asia/Tehran != +04:30 UTC ({epoch} != {expected})",
        )


def _check_p2_02_early_close_1440_rejected() -> None:
    jdate = v32_clock.gregorian_to_jalali(2026, 12, 15)
    for bad in (1440, (24, 0)):
        try:
            v32_clock.CalendarConfig(tehran_early_closes={jdate: bad})
        except ValueError:
            continue
        raise HarnessFailure(
            "POISON_NOT_DETECTED", f"early close {bad!r} was accepted"
        )


def _check_p2_03_reopen_0900_bar_availability() -> None:
    open_0900 = int(datetime(2026, 12, 15, 9, 0, tzinfo=TEHRAN_TZ).timestamp())
    boundary = v32_clock.boundary_bar_and_trade_status("TEHRAN", open_0900, True)
    if not (
        boundary.is_session_open_boundary
        and boundary.venue_open_at_instant
        and boundary.new_trade_available
        and boundary.first_completed_bar_available is False
        and boundary.last_valid_bar_ending_at_close is False
    ):
        raise HarnessFailure(
            "POISON_NOT_DETECTED", "09:00 Tehran reopen incorrectly reports a bar"
        )
    later = v32_clock.boundary_bar_and_trade_status(
        "TEHRAN", open_0900 + 300, True
    )
    if not (
        later.first_completed_bar_available
        and later.last_valid_bar_ending_at_close
        and later.is_session_open_boundary is False
    ):
        raise HarnessFailure(
            "POISON_NOT_DETECTED", "09:05 Tehran must have one completed 5m bar"
        )
    window = v32_clock.classify_venue_window(
        "TEHRAN", open_0900 - 1800, 30
    )
    if window.open_leg_required:
        raise HarnessFailure(
            "POISON_NOT_DETECTED",
            "exact 09:00 reopen demanded an open settlement candle",
        )


def _check_p2_05_cache_record_collision_blocked() -> None:
    request = v32_arb.build_blind_pass1_request(_blind_packet())
    cache = v32_arb.IsolatedCacheStore()
    cache.record(request, "response")
    try:
        cache.record_raw(request.cache_key, request.prompt_bytes + b"x", "bad")
    except ContractViolation as exc:
        if exc.code != "CACHE_CONTENT_COLLISION":
            raise HarnessFailure("POISON_NOT_DETECTED", exc.code) from exc
    else:
        raise HarnessFailure(
            "POISON_NOT_DETECTED", "cache content collision overwrote on write"
        )
    try:
        cache.record_raw(request.cache_key, request.prompt_bytes, "different")
    except ContractViolation as exc:
        if exc.code != "CACHE_RESPONSE_CONFLICT":
            raise HarnessFailure("POISON_NOT_DETECTED", exc.code) from exc
    else:
        raise HarnessFailure(
            "POISON_NOT_DETECTED", "cache response conflict overwrote on write"
        )
    seeded = v32_arb.IsolatedCacheStore()
    seeded.record_raw(request.cache_key, request.prompt_bytes + b"x", "bad")
    try:
        seeded.lookup(request)
    except ContractViolation as exc:
        if exc.code != "CACHE_CONTENT_COLLISION":
            raise HarnessFailure("POISON_NOT_DETECTED", exc.code) from exc
    else:
        raise HarnessFailure(
            "POISON_NOT_DETECTED", "cached read returned colliding bytes"
        )


def _check_p2_08_09_harness_rejects_xfail_and_missing_meta() -> None:
    class _ExpectedFailureCase(unittest.TestCase):
        @unittest.expectedFailure
        def test_expected_failure(self) -> None:  # noqa: D401
            self.fail("expected failure")

    suite = unittest.TestLoader().loadTestsFromTestCase(_ExpectedFailureCase)
    try:
        _run_named_suite(
            lambda: (suite, suite.countTestCases()), "p2_08_xfail"
        )
    except HarnessFailure as exc:
        if exc.code != "EXPECTED_FAILURE_FORBIDDEN":
            raise HarnessFailure("POISON_NOT_DETECTED", exc.code) from exc
    else:
        raise HarnessFailure(
            "POISON_NOT_DETECTED", "expected failure was accepted"
        )
    try:
        run_fail_closed_meta_checks(checks=())
    except HarnessFailure as exc:
        if exc.code != "MISSING_REQUIRED_META_CHECK":
            raise HarnessFailure("POISON_NOT_DETECTED", exc.code) from exc
    else:
        raise HarnessFailure(
            "POISON_NOT_DETECTED", "missing required meta-check was accepted"
        )


def _check_p2_11_ledger_production_path_cannot_bypass() -> None:
    try:
        v32_ledger.CandidateOutcomeLedger(Path("/srv/trading-bot/v32_prod.db"))
    except v32_ledger.LedgerRejection as exc:
        if exc.code != "REFUSED_PRODUCTION_PATH":
            raise HarnessFailure("POISON_NOT_DETECTED", exc.code) from exc
    else:
        raise HarnessFailure(
            "POISON_NOT_DETECTED", "production ledger path was accepted"
        )
    try:
        v32_ledger.CandidateOutcomeLedger(
            Path("/srv/trading-bot/v32_prod.db"), allow_production_path=True
        )
    except v32_ledger.LedgerRejection as exc:
        if exc.code != "ALLOW_PRODUCTION_PATH_FORBIDDEN":
            raise HarnessFailure("POISON_NOT_DETECTED", exc.code) from exc
    else:
        raise HarnessFailure(
            "POISON_NOT_DETECTED", "allow_production_path bypass was accepted"
        )
    try:
        v32_ledger.CandidateOutcomeLedger(
            Path("/srv/trading-bot/v3_eval_ledger.sqlite3")
        )
    except v32_ledger.LedgerRejection as exc:
        if exc.code != "REFUSED_INCUMBENT_STORE_NAME":
            raise HarnessFailure("POISON_NOT_DETECTED", exc.code) from exc
    else:
        raise HarnessFailure(
            "POISON_NOT_DETECTED", "incumbent store filename was accepted"
        )


_META_CHECKS: tuple[tuple[str, Callable[[], None]], ...] = (

    (
        "missing_adapter",
        lambda: _expect_failure(
            "MISSING_ADAPTER", lambda: require_adapter({}, "missing_adapter")
        ),
    ),
    (
        "skipped_mandatory_case",
        lambda: _expect_failure(
            "SKIPPED_MANDATORY_CASE",
            lambda: execute_mandatory_cases(
                [HarnessCase("c1", lambda: None, skip_reason="skipped")]
            ),
        ),
    ),
    (
        "empty_mandatory_slice",
        lambda: _expect_failure(
            "EMPTY_MANDATORY_SLICE", lambda: execute_mandatory_cases([])
        ),
    ),
    ("early_bar_minus_300", _check_early_bar_poison),
    ("later_bar_plus_300_tolerated", _check_tolerated_delayed),
    ("later_bar_plus_900_too_late", _check_too_late_poison),
    ("unsynchronized_open_xau", _check_unsynchronized_xau_poison),
    ("wrong_cycle_authority_replay", _check_wrong_cycle_replay_poison),
    ("leaked_future_actual", _check_leaked_future_actual_poison),
    ("duplicate_economic_application", _check_duplicate_economic_poison),
    ("late_4b_response", _check_late_4b_poison),
    ("leaked_incumbent_store_write", _check_incumbent_write_poison),
    ("herat_0835_misclassified_closed", _check_herat_0835_poison),
    ("b0_mr_future_label_leak_blocked", _check_b0_mr_future_label_leak_blocked),
    ("offer_retreat_not_masked_by_extrema", _check_offer_retreat_not_masked_by_extrema),
    ("offer_disposition_sum_mismatch_rejected", _check_offer_disposition_sum_mismatch_rejected),
    ("migration_numerical_authority_forbidden", _check_migration_numerical_authority_forbidden),
    ("oof_clone_invariance_13_equals_13", _check_oof_clone_invariance_13_equals_13),
    ("oof_zero_authority_preserves_baseline", _check_oof_zero_authority_preserves_baseline),
    ("engine_b_reserved_zero_channels_enforced", _check_engine_b_reserved_zero_channels_enforced),
    ("abshodeh_news_pre_fx_truncation_preserved", _check_abshodeh_news_pre_fx_truncation_preserved),
    ("time_pillar_cannot_vote", _check_time_pillar_cannot_vote),
    ("t4a_slope_minus_04_exact_plus_6", _check_t4a_slope_minus_04_exact_plus_6),
    (
        "t4a_variance_non_monotonicity_allowed",
        _check_t4a_variance_non_monotonicity_allowed,
    ),
    (
        "t4a_ex_ante_conflict_rejects_self_and_realized",
        _check_t4a_ex_ante_conflict_rejects_self_and_realized,
    ),
    (
        "t4b_blind_pass1_invariant_and_wall",
        _check_t4b_blind_pass1_invariant_and_wall,
    ),
    (
        "t4b_rejects_dabshodeh_and_missing_factor_flat_fallback",
        _check_t4b_rejects_dabshodeh_and_missing_factor_flat_fallback,
    ),
    (
        "t4b_collective_cap_and_late_response_rejected",
        _check_t4b_collective_cap_and_late_response_rejected,
    ),
    (
        "w2_leadlag_48900s_gap_masked_and_excluded_from_reopen",
        _check_w2_leadlag_48900s_gap_masked_and_excluded_from_reopen,
    ),
    (
        "w2_memory_zero_support_disabled_and_integrity_halt_unbypassable",
        _check_w2_memory_zero_support_disabled_and_integrity_halt_unbypassable,
    ),
    (
        "w2_calibration_session_thresholds_40_and_120_enforced",
        _check_w2_calibration_session_thresholds_40_and_120_enforced,
    ),
    (
        "w2_ttm_banned_at_30m_60m_and_freezes_steps_1_to_12",
        _check_w2_ttm_banned_at_30m_60m_and_freezes_steps_1_to_12,
    ),
    (
        "w2_ttm_overnight_four_cell_a_eq_c_and_b_eq_d",
        _check_w2_ttm_overnight_four_cell_a_eq_c_and_b_eq_d,
    ),
    (
        "w2_watchdog_passive_family_isolation_and_escalation_gate",
        _check_w2_watchdog_passive_family_isolation_and_escalation_gate,
    ),
    (
        "s5_holdout_contamination_and_embargo_rejected",
        _check_s5_holdout_contamination_and_embargo_rejected,
    ),
    (
        "s5_synthetic_bundle_rejected_for_live_release",
        _check_s5_synthetic_bundle_rejected_for_live_release,
    ),
    (
        "s5_three_view_abstention_disclosure_enforced",
        _check_s5_three_view_abstention_disclosure_enforced,
    ),
    (
        "s5_latency_p99_250ms_and_deadline_breach_rejected",
        _check_s5_latency_p99_250ms_and_deadline_breach_rejected,
    ),
    (
        "s5_rollback_route_a_specialists_to_baselines",
        _check_s5_rollback_route_a_specialists_to_baselines,
    ),
    (
        "s5_rollback_route_b_full_fallback_to_incumbent",
        _check_s5_rollback_route_b_full_fallback_to_incumbent,
    ),
    (
        "s5_session_calendar_cram_rejected",
        _check_s5_session_calendar_cram_rejected,
    ),
    (
        "s5_holdout_metadata_non_list_rejected",
        _check_s5_holdout_metadata_non_list_rejected,
    ),
    (
        "s5_non_regular_bundle_rejected",
        _check_s5_non_regular_bundle_rejected,
    ),
    ("p2_01_historical_tehran_dst_2021", _check_p2_01_historical_tehran_dst_2021),
    ("p2_02_early_close_1440_rejected", _check_p2_02_early_close_1440_rejected),
    (
        "p2_03_reopen_0900_bar_availability",
        _check_p2_03_reopen_0900_bar_availability,
    ),
    (
        "p2_05_cache_record_collision_blocked",
        _check_p2_05_cache_record_collision_blocked,
    ),
    (
        "p2_08_09_harness_rejects_xfail_and_missing_meta",
        _check_p2_08_09_harness_rejects_xfail_and_missing_meta,
    ),
    (
        "p2_11_ledger_production_path_cannot_bypass",
        _check_p2_11_ledger_production_path_cannot_bypass,
    ),
)

# ``P2-09``: the exact required meta-check IDs, kept in sync with ``_META_CHECKS``.
REQUIRED_META_CHECK_IDS: tuple[str, ...] = tuple(name for name, _ in _META_CHECKS)
if len(REQUIRED_META_CHECK_IDS) != 49:
    raise RuntimeError(
        f"REQUIRED_META_CHECK_IDS expected 49 ids, got {len(REQUIRED_META_CHECK_IDS)}"
    )


def run_fail_closed_meta_checks(
    checks: Sequence[tuple[str, Callable[[], None]]] = _META_CHECKS,
) -> tuple[str, ...]:
    sequence = tuple(checks)
    names = [name for name, _ in sequence]
    if len(set(names)) != len(names):
        raise HarnessFailure(
            "DUPLICATE_META_CHECK_ID", "meta-check IDs must be unique"
        )
    present = set(names)
    missing = [name for name in REQUIRED_META_CHECK_IDS if name not in present]
    if missing:
        raise HarnessFailure(
            "MISSING_REQUIRED_META_CHECK", f"missing meta-checks: {missing}"
        )
    executed: list[str] = []
    for name, check in sequence:
        try:
            check()
        except HarnessFailure as exc:
            raise HarnessFailure(
                f"META_CHECK_FAILED:{name}", f"{exc.code}: {exc.detail}"
            ) from exc
        executed.append(name)
    if not executed:
        raise HarnessFailure("EMPTY_MANDATORY_SLICE", "no meta checks executed")
    return tuple(executed)


# ---------------------------------------------------------------------------
# Stage 0 contract suite, profiles and strict CLI
# ---------------------------------------------------------------------------


def _child_env() -> dict[str, str]:
    env = dict(os.environ)
    env.setdefault("APP_ENV_FILE", "config/unit-test.env.example")
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    existing = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = str(REPO_ROOT) + (
        os.pathsep + existing if existing else ""
    )
    return env


def _load_named_suite(
    module_name: str,
    class_name: str,
    minimum: int,
    *,
    small_code: str,
    label: str,
) -> tuple[unittest.TestSuite, int]:
    module = importlib.import_module(module_name)
    if not hasattr(module, class_name):
        raise HarnessFailure("MISSING_ADAPTER", class_name)
    case_class = getattr(module, class_name)
    suite = unittest.TestLoader().loadTestsFromTestCase(case_class)
    count = suite.countTestCases()
    if count == 0:
        raise HarnessFailure("EMPTY_MANDATORY_SLICE", label)
    if count < minimum:
        raise HarnessFailure(small_code, f"{count} < {minimum}")
    return suite, count


def load_stage0_contract_suite() -> tuple[unittest.TestSuite, int]:
    return _load_named_suite(
        "tests.test_v32_stage0_contracts",
        STAGE0_TEST_CASE_CLASS,
        MIN_STAGE0_CONTRACT_TESTS,
        small_code="STAGE0_CONTRACT_SLICE_TOO_SMALL",
        label="stage0 contract suite",
    )


def load_stage1_foundation_suite() -> tuple[unittest.TestSuite, int]:
    return _load_named_suite(
        "tests.test_v32_stage1_foundation",
        STAGE1_TEST_CASE_CLASS,
        MIN_STAGE1_FOUNDATION_TESTS,
        small_code="STAGE1_FOUNDATION_SLICE_TOO_SMALL",
        label="stage1 foundation suite",
    )


def load_stage2_pillars_suite() -> tuple[unittest.TestSuite, int]:
    return _load_named_suite(
        "tests.test_v32_stage2_pillars_and_oof",
        STAGE2_TEST_CASE_CLASS,
        MIN_STAGE2_PILLAR_TESTS,
        small_code="STAGE2_PILLAR_SLICE_TOO_SMALL",
        label="stage2 pillar suite",
    )


def load_stage3_4a_4b_suite() -> tuple[unittest.TestSuite, int]:
    return _load_named_suite(
        "tests.test_v32_stage3_4a_4b",
        STAGE3_TEST_CASE_CLASS,
        MIN_STAGE3_4A_4B_TESTS,
        small_code="STAGE3_4A_4B_SLICE_TOO_SMALL",
        label="stage3 4A/4B suite",
    )


def load_stage4_wave2_suite() -> tuple[unittest.TestSuite, int]:
    return _load_named_suite(
        "tests.test_v32_stage4_wave2",
        STAGE4_TEST_CASE_CLASS,
        MIN_STAGE4_WAVE2_TESTS,
        small_code="STAGE4_WAVE2_SLICE_TOO_SMALL",
        label="stage4 wave2 challenger suite",
    )


def load_stage5_release_suite() -> tuple[unittest.TestSuite, int]:
    return _load_named_suite(
        "tests.test_v32_stage5_release",
        STAGE5_TEST_CASE_CLASS,
        MIN_STAGE5_RELEASE_TESTS,
        small_code="STAGE5_RELEASE_SLICE_TOO_SMALL",
        label="stage5 release evidence suite",
    )


def load_e2e_integration_suite() -> tuple[unittest.TestSuite, int]:
    return _load_named_suite(
        "tests.test_v32_end_to_end_integration",
        E2E_TEST_CASE_CLASS,
        MIN_E2E_INTEGRATION_TESTS,
        small_code="E2E_INTEGRATION_SLICE_TOO_SMALL",
        label="end-to-end integration suite",
    )


def _run_named_suite(
    loader: Callable[[], tuple[unittest.TestSuite, int]], label: str
) -> tuple[int, int]:
    suite, expected_loaded = loader()
    result = unittest.TestResult()
    suite.run(result)
    if result.testsRun != expected_loaded:
        raise HarnessFailure(
            "TEST_COUNT_MISMATCH",
            f"{label}: ran {result.testsRun} != loaded {expected_loaded}",
        )
    if result.expectedFailures:
        raise HarnessFailure(
            "EXPECTED_FAILURE_FORBIDDEN",
            f"{len(result.expectedFailures)} {label} expected failures",
        )
    if result.unexpectedSuccesses:
        raise HarnessFailure(
            "UNEXPECTED_SUCCESS_FORBIDDEN",
            f"{len(result.unexpectedSuccesses)} {label} unexpected successes",
        )
    if result.skipped:
        raise HarnessFailure(
            "SKIPPED_MANDATORY_CASE",
            f"{len(result.skipped)} {label} tests skipped",
        )
    problems = result.failures + result.errors
    if problems:
        test, trace = problems[0]
        last_line = trace.strip().splitlines()[-1] if trace.strip() else ""
        raise HarnessFailure(
            f"{label.upper()}_FAILED", f"{test.id()}: {last_line}"
        )
    if not result.wasSuccessful():
        raise HarnessFailure(f"{label.upper()}_FAILED", "suite not successful")
    return result.testsRun, len(result.skipped)


def run_stage0_contract_suite() -> tuple[int, int]:
    return _run_named_suite(load_stage0_contract_suite, "stage0_contract")


def run_stage1_foundation_suite() -> tuple[int, int]:
    return _run_named_suite(load_stage1_foundation_suite, "stage1_foundation")


def run_stage2_pillars_suite() -> tuple[int, int]:
    return _run_named_suite(load_stage2_pillars_suite, "stage2_pillars")


def run_stage3_4a_4b_suite() -> tuple[int, int]:
    return _run_named_suite(load_stage3_4a_4b_suite, "stage3_4a_4b")


def run_stage4_wave2_suite() -> tuple[int, int]:
    return _run_named_suite(load_stage4_wave2_suite, "stage4_wave2")


def run_stage5_release_suite() -> tuple[int, int]:
    return _run_named_suite(load_stage5_release_suite, "stage5_release")


def run_e2e_integration_suite() -> tuple[int, int]:
    return _run_named_suite(load_e2e_integration_suite, "e2e_integration")



def probe_unknown_flag() -> int:
    process = subprocess.run(
        [sys.executable, str(CLI_PATH), "--not-a-real-v32-flag"],
        cwd=str(REPO_ROOT),
        env=_child_env(),
        capture_output=True,
        text=True,
        timeout=180,
    )
    if process.returncode != 2:
        raise HarnessFailure(
            "UNKNOWN_FLAG_NOT_REJECTED",
            f"unknown flag exited {process.returncode}, expected 2",
        )
    return process.returncode


def format_stage_table() -> str:
    lines = ["STAGE REGISTRY", "-" * 78]
    for stage in STAGE_REGISTRY:
        lines.append(f"Stage {stage.stage}: {stage.status} - {stage.name}")
        if stage.adapters:
            lines.append(f"    adapters: {', '.join(stage.adapters)}")
        for item in stage.items:
            lines.append(f"    - {item.item_id}: {item.description}")
    return "\n".join(lines)


def run_self_test() -> int:
    try:
        contract_count, _ = run_stage0_contract_suite()
        foundation_count, _ = run_stage1_foundation_suite()
        stage2_count, _ = run_stage2_pillars_suite()
        stage3_count, _ = run_stage3_4a_4b_suite()
        stage4_count, _ = run_stage4_wave2_suite()
        stage5_count, _ = run_stage5_release_suite()
        e2e_count, _ = run_e2e_integration_suite()
        meta = run_fail_closed_meta_checks()
        probe_unknown_flag()
    except HarnessFailure as exc:
        print(format_stage_table())
        print(f"\nSELF-TEST FAILED: {exc.code}: {exc.detail}")
        return 1
    except Exception as exc:  # noqa: BLE001 - fail closed
        print(format_stage_table())
        print(f"\nSELF-TEST FAILED: UNEXPECTED_ERROR: {type(exc).__name__}: {exc}")
        return 1
    print(format_stage_table())
    print(
        f"\nSELF-TEST PASSED: {contract_count} Stage 0 contract tests, "
        f"{foundation_count} Stage 1 foundation tests, "
        f"{stage2_count} Stage 2 pillar/OOF tests, "
        f"{stage3_count} Stage 3 4A/4B tests, "
        f"{stage4_count} Stage 4 wave2 challenger tests, "
        f"{stage5_count} Stage 5 release evidence tests, "
        f"{e2e_count} end-to-end integration tests, "
        f"{len(meta)} fail-closed meta-checks, unknown-flag exit 2 verified."
    )
    print(
        "OUTSTANDING live release evidence: "
        "live_shadow_soak_40_sessions_evidence; no production release "
        "authority is granted."
    )
    return 0


def _suite_note(
    loader: Callable[[], tuple[unittest.TestSuite, int]], label: str
) -> tuple[str, bool]:
    try:
        count, _ = _run_named_suite(loader, label.lower().replace(" ", "_"))
        return f"{label}: {count} tests passed", True
    except HarnessFailure as exc:
        return f"{label}: FAILED ({exc.code}: {exc.detail})", False


def run_full_profile(
    evidence_bundle: str | None = None,
    owner_approval: str | None = None,
    ledger_path: str | None = None,
) -> int:
    notes: list[tuple[str, bool]] = []
    all_suites_ok = True
    for loader, label in (
        (load_stage0_contract_suite, "Stage 0 contracts"),
        (load_stage1_foundation_suite, "Stage 1 foundation"),
        (load_stage2_pillars_suite, "Stage 2 pillars/OOF"),
        (load_stage3_4a_4b_suite, "Stage 3 4A/4B"),
        (load_stage4_wave2_suite, "Stage 4 wave2 challengers"),
        (load_stage5_release_suite, "Stage 5 release evidence"),
        (load_e2e_integration_suite, "End-to-end integration"),
    ):
        note, ok = _suite_note(loader, label)
        notes.append((note, ok))
        all_suites_ok = all_suites_ok and ok
    meta_ok = True
    meta_note = "fail-closed meta-checks: 40 passed"
    try:
        executed = run_fail_closed_meta_checks()
        meta_note = f"fail-closed meta-checks: {len(executed)} passed"
    except HarnessFailure as exc:
        meta_ok = False
        meta_note = f"fail-closed meta-checks: FAILED ({exc.code}: {exc.detail})"
    except Exception as exc:  # noqa: BLE001 - fail closed
        meta_ok = False
        meta_note = (
            f"fail-closed meta-checks: FAILED "
            f"(UNEXPECTED_ERROR: {type(exc).__name__}: {exc})"
        )
    notes.append((meta_note, meta_ok))
    print(format_stage_table())
    print()
    for note, _ in notes:
        print(note)
    environment_ok = all_suites_ok and meta_ok
    if evidence_bundle is None or owner_approval is None or ledger_path is None:
        print("OUTSTANDING Stage 5 live release adapters:")
        for adapter in OUTSTANDING_ADAPTERS:
            print(f"  - {adapter}")
        if evidence_bundle is not None and owner_approval is None:
            print("  - detached_owner_promotion_approval")
        if evidence_bundle is not None and ledger_path is None:
            print("  - shadow_ledger_integrity")
        print(
            f"\nRELEASE PROFILE BLOCKED: {len(OUTSTANDING_ADAPTERS)} live "
            "release adapters OUTSTANDING. Exit 1."
        )
        return 1
    verdict = v32_release.evaluate_release_gate_from_path(
        Path(evidence_bundle),
        owner_approval_path=Path(owner_approval),
        ledger_path=Path(ledger_path),
        require_ledger=True,
    )
    print(f"\nEvidence bundle: {evidence_bundle}")
    print(f"Owner approval: {owner_approval}")
    if environment_ok and verdict.passed:
        print("RELEASE PROFILE PASSED")
        return 0
    print("RELEASE PROFILE BLOCKED")
    for violation in verdict.violations:
        print(f"  - {violation}")
    if not environment_ok:
        print("  - ENVIRONMENT_SUITES_OR_META_CHECKS_FAILED")
    return 1


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="v32_acceptance_harness",
        description="POD V3.2 Stages 0-5 fail-closed acceptance harness.",
        allow_abbrev=False,
    )
    parser.add_argument(
        "--profile",
        choices=("self-test", "full"),
        help="self-test: Stage 0/1/2/3/4/5 suites + probes; full: release gate",
    )
    parser.add_argument(
        "--evidence-bundle",
        default=None,
        help="path to a JSON live evidence bundle for the full release gate",
    )
    parser.add_argument(
        "--owner-approval",
        default=None,
        help="path to a detached JSON OwnerPromotionApproval for the release gate",
    )
    parser.add_argument(
        "--ledger-path",
        default=None,
        help=(
            "path to the read-only shadow ledger whose digest/integrity is "
            "recomputed by the release gate (P0-11)"
        ),
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)  # unknown flags/arguments exit with code 2
    if args.profile is None:
        parser.error("--profile is required (choices: self-test, full)")
    if args.profile == "self-test":
        return run_self_test()
    return run_full_profile(
        evidence_bundle=args.evidence_bundle,
        owner_approval=args.owner_approval,
        ledger_path=args.ledger_path,
    )


if __name__ == "__main__":
    raise SystemExit(main())


