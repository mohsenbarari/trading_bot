"""Stage 0 contract tests for POD V3.2 (Clauses A-G).

All tests are pure Python stdlib + the isolated ``pod_v32`` namespace.  They
never touch an incumbent module, store, provider, model or feature flag.
"""

from __future__ import annotations

from dataclasses import FrozenInstanceError
from datetime import datetime, timezone
import math
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest

from core.market_intelligence.pod_v32 import clock_calendar as cc
from core.market_intelligence.pod_v32.contracts import (
    CAPABILITY_NAMES,
    PARITY_FACTOR,
    AuthorityKey,
    CapabilityGrant,
    ConsumptionRecord,
    ContractViolation,
    CycleSnapshot,
    DecisionManifest,
    DecisionSpec,
    PodMessage,
    canonical_input_hash,
    compute_official_parity_toman,
    resolve_capability_grant,
    validate_message_for_decision,
    validate_quantiles,
)
from core.market_intelligence.pod_v32.isolation import (
    run_disposable_incumbent_bypass_check,
)
from core.market_intelligence.pod_v32.provenance import (
    EventDeliveryLedger,
    ScheduledEventRecord,
)
from core.market_intelligence.pod_v32 import settlement as st
from tests import v32_acceptance_harness as harness

REPO_ROOT = Path(__file__).resolve().parents[1]
TEHRAN = cc.TEHRAN_TZ
UTC = timezone.utc

ORIGIN = 1797159600
TARGET = ORIGIN + 3600
DEADLINE = ORIGIN + 300
CUTOFF = ORIGIN - 60


def tehran_epoch(year: int, month: int, day: int, hour: int, minute: int = 0) -> int:
    return int(datetime(year, month, day, hour, minute, tzinfo=TEHRAN).timestamp())


def utc_epoch(year: int, month: int, day: int, hour: int, minute: int = 0) -> int:
    return int(datetime(year, month, day, hour, minute, tzinfo=UTC).timestamp())


def make_cycle(cycle_id: str = "cycle-1", cutoff: int = CUTOFF) -> CycleSnapshot:
    return CycleSnapshot.build(
        cycle_id,
        {"xau": "rev-x1", "herat": "rev-h1", "bubble": "rev-b1"},
        clock_basis="closed_bar",
        calendar_version=cc.DEFAULT_CALENDAR_CONFIG.calendar_version,
        information_cutoff_epoch=cutoff,
        source_inputs={"xauusd": 3700.0, "herat": 290000.0},
    )


def make_decision(
    decision_id: str = "dec-60", cycle_id: str = "cycle-1"
) -> DecisionSpec:
    return DecisionSpec(
        decision_id=decision_id,
        cycle_id=cycle_id,
        horizon_minutes=60,
        origin_close_epoch=ORIGIN,
        target_close_epoch=TARGET,
        decision_deadline_epoch=DEADLINE,
    )


def make_authority_key(**overrides) -> AuthorityKey:
    base = dict(
        source="XAU",
        variant="v32",
        model_version="model-1",
        feature_version="features-1",
        output_kind="FACT",
        target="xau_ret",
        horizon="60",
        three_venue_state="ABSHODEH_OPEN|HERAT_OPEN|XAU_OPEN",
        availability_mask="111",
        policy_version="policy-1",
    )
    base.update(overrides)
    return AuthorityKey(**base)


def make_message(**overrides) -> PodMessage:
    base = dict(
        artifact_id="artifact-1",
        cycle_id="cycle-1",
        decision_id="dec-60",
        authority_key=make_authority_key(),
        emitted_epoch=ORIGIN + 10,
        first_readable_epoch=ORIGIN + 100,
        expiry_epoch=TARGET + 600,
        model_available=True,
        units="bps",
        validity="VALID",
        support=12,
        output_kind="FACT",
        target="xau_ret",
        predicts_abshodeh_return=False,
        capabilities=resolve_capability_grant(
            ("center",), declared_capabilities=("center",)
        ),
        quantiles_bps=None,
        parent_ids=("parent-1",),
        evidence_ids=("evidence-1",),
        common_cause_ids=(),
    )
    base.update(overrides)
    # When ``output_kind``/``target`` are overridden without an explicit
    # ``authority_key`` the authority key must inherit those exact values,
    # otherwise every override would trip AUTHORITY_*_MISMATCH.
    if "authority_key" not in overrides:
        inherited = {
            name: overrides[name]
            for name in ("output_kind", "target")
            if name in overrides
        }
        if inherited:
            base["authority_key"] = make_authority_key(**inherited)
    return PodMessage(**base)


def make_manifest(cycle: CycleSnapshot | None = None) -> DecisionManifest:
    cycle = cycle or make_cycle()
    return DecisionManifest(
        cycle=cycle,
        decisions={60: make_decision(cycle_id=cycle.cycle_id)},
        raw_latest_first_readable_epoch=cycle.information_cutoff_epoch,
        allowed_legacy_adapters={"legacy-adapter": "allowlist-v1"},
    )


def candidates_uniform(lag_seconds: int) -> list[st.ClosedBarCandidate]:
    return [
        st.ClosedBarCandidate(
            venue=venue,
            bar_close_epoch=TARGET + lag_seconds,
            price=100.0 + index,
            available_epoch=TARGET + lag_seconds,
        )
        for index, venue in enumerate(("ABSHODEH", "HERAT", "XAU"))
    ]


def evaluate_uniform(lag_seconds: int, **kwargs) -> st.SettlementRecord:
    return st.evaluate_settlement(
        origin_close_epoch=ORIGIN,
        horizon_minutes=60,
        target_close_epoch=TARGET,
        candidates=kwargs.pop("candidates", candidates_uniform(lag_seconds)),
        open_venues=kwargs.pop("open_venues", ("ABSHODEH", "HERAT", "XAU")),
        **kwargs,
    )
class V32Stage0ContractTests(unittest.TestCase):
    """Positive and negative Stage 0 contract cases (Clause G)."""

    maxDiff = None

    def assert_contract_code(self, code: str, func) -> None:
        with self.assertRaises(ContractViolation) as caught:
            func()
        self.assertEqual(caught.exception.code, code)

    # -- 1. Immutable cycle/decision identity --------------------------------

    def test_cycle_snapshot_is_frozen_and_hashes_frozen_inputs(self):
        cycle = make_cycle()
        self.assertEqual(len(cycle.input_hash), 64)
        self.assertEqual(
            cycle.input_hash,
            canonical_input_hash(
                {"xauusd": 3700.0, "herat": 290000.0},
                {"xau": "rev-x1", "herat": "rev-h1", "bubble": "rev-b1"},
            ),
        )
        self.assertEqual(cycle.input_hash, make_cycle().input_hash)
        with self.assertRaises(TypeError):
            cycle.source_revisions["xau"] = "tampered"  # type: ignore[index]
        with self.assertRaises(FrozenInstanceError):
            cycle.cycle_id = "other"  # type: ignore[misc]
        different = CycleSnapshot.build(
            "cycle-1",
            {"xau": "rev-x2"},
            clock_basis="closed_bar",
            calendar_version="v32-native-1",
            information_cutoff_epoch=CUTOFF,
        )
        self.assertNotEqual(cycle.input_hash, different.input_hash)

    def test_cycle_snapshot_rejects_invalid_hash(self):
        with self.assertRaises(ValueError):
            CycleSnapshot(
                cycle_id="cycle-1",
                input_hash="not-a-sha256",
                source_revisions={},
                clock_basis="closed_bar",
                calendar_version="v32-native-1",
                information_cutoff_epoch=CUTOFF,
            )

    def test_decision_spec_enforces_horizon_and_target_arithmetic(self):
        decision = make_decision()
        self.assertEqual(
            decision.target_close_epoch, decision.origin_close_epoch + 3600
        )
        for horizon in (30, 60, 240):
            valid = DecisionSpec(
                decision_id=f"dec-{horizon}",
                cycle_id="cycle-1",
                horizon_minutes=horizon,
                origin_close_epoch=ORIGIN,
                target_close_epoch=ORIGIN + 60 * horizon,
                decision_deadline_epoch=ORIGIN + 60,
            )
            self.assertEqual(valid.horizon_minutes, horizon)
        with self.assertRaises(ValueError):
            DecisionSpec("dec-x", "cycle-1", 45, ORIGIN, ORIGIN + 2700, ORIGIN + 60)
        with self.assertRaises(ValueError):
            DecisionSpec("dec-x", "cycle-1", 60, ORIGIN, TARGET + 272, DEADLINE)
        with self.assertRaises(ValueError):
            DecisionSpec("dec-x", "cycle-1", 60, ORIGIN, TARGET, TARGET)

    def test_decision_manifest_freezes_and_blocks_mutation(self):
        manifest = make_manifest()
        self.assertEqual(manifest.horizons(), (60,))
        self.assertEqual(manifest.decision(60).decision_id, "dec-60")
        with self.assertRaises(TypeError):
            manifest.decisions[30] = make_decision("dec-30")  # type: ignore[index]
        with self.assertRaises(TypeError):
            manifest.allowed_legacy_adapters["x"] = "y"  # type: ignore[index]
        with self.assertRaises(FrozenInstanceError):
            manifest.cycle = make_cycle()  # type: ignore[misc]
        cycle = make_cycle()
        with self.assertRaises(ContractViolation) as caught:
            DecisionManifest(
                cycle=cycle,
                decisions={60: make_decision()},
                raw_latest_first_readable_epoch=cycle.information_cutoff_epoch + 1,
            )
        self.assertEqual(caught.exception.code, "FUTURE_RAW_LEAK")

    def test_authority_key_is_ten_fields_and_lookup_only(self):
        key = make_authority_key()
        self.assertEqual(len(key.as_tuple()), 10)
        self.assertEqual(key, make_authority_key())
        self.assertNotEqual(key, make_authority_key(model_version="model-2"))
        with self.assertRaises(ValueError):
            make_authority_key(policy_version="")

    # -- 2. Capability validation -------------------------------------------

    def test_capability_grant_collapses_for_unknown_stale_expired_inputs(self):
        grant = resolve_capability_grant(
            ("center", "scale"), declared_capabilities=("center", "scale")
        )
        self.assertEqual(grant.effective_permissions, frozenset({"center", "scale"}))
        for kwargs in (
            {"payload_known": False},
            {"payload_supported": False},
            {"payload_expired": True},
            {"payload_premature": True},
            {"policy_stale": True},
        ):
            collapsed = resolve_capability_grant(
                ("center",), declared_capabilities=("center",), **kwargs
            )
            self.assertEqual(collapsed.effective_permissions, frozenset())
        unknown = resolve_capability_grant(
            ("center", "bogus"), declared_capabilities=("center", "bogus")
        )
        self.assertEqual(unknown.effective_permissions, frozenset({"center"}))
        stale_allowlist = resolve_capability_grant(
            ("center",),
            declared_capabilities=("center",),
            legacy_allowlist_version="allowlist-v1",
            legacy_allowlist={"legacy-adapter": ("center",)},
            legacy_allowlist_current=False,
            adapter_id="legacy-adapter",
        )
        self.assertEqual(stale_allowlist.effective_permissions, frozenset())
        forged = CapabilityGrant(
            requested_permissions=frozenset({"center"}),
            effective_permissions=frozenset({"scale"}),
        )
        self.assertEqual(forged.effective_permissions, frozenset())
        self.assertTrue(
            resolve_capability_grant(
                ("center",), declared_capabilities=("center",)
            ).has("center")
        )
        self.assertEqual(
            set(CAPABILITY_NAMES),
            {
                "center",
                "scale",
                "conditional_slope",
                "decision_policy",
                "committee_exposure",
            },
        )

    # -- 3. Typed payloads and quantiles ------------------------------------

    def test_pod_message_rejects_total_prediction_on_factor_target(self):
        self.assert_contract_code(
            "TARGET_ASSERTION",
            lambda: make_message(predicts_abshodeh_return=True),
        )
        self.assert_contract_code(
            "TARGET_ASSERTION",
            lambda: make_message(
                target="abshodeh_total",
                output_kind="FACT",
                predicts_abshodeh_return=True,
            ),
        )
        derived = make_message(
            target="abshodeh_total",
            output_kind="FULL_DISTRIBUTION",
            predicts_abshodeh_return=True,
            quantiles_bps={
                "P10": -30.0,
                "P25": -10.0,
                "P50": 5.0,
                "P75": 20.0,
                "P90": 40.0,
            },
        )
        self.assertTrue(derived.predicts_abshodeh_return)
        self.assertEqual(derived.quantiles_bps["P50"], 5.0)
        self.assert_contract_code(
            "UNKNOWN_TARGET", lambda: make_message(target="bogus_target")
        )
        self.assert_contract_code(
            "UNKNOWN_OUTPUT_KIND",
            lambda: make_message(output_kind="NOT_A_KIND"),
        )

    def test_pod_message_accepts_empty_common_cause_and_ordered_quantiles(self):
        message = make_message(
            quantiles_bps={
                "P90": 40.0,
                "P10": -30.0,
                "P50": 5.0,
                "P25": -10.0,
                "P75": 20.0,
            }
        )
        self.assertEqual(message.common_cause_ids, ())
        self.assertEqual(
            list(message.quantiles_bps), ["P10", "P25", "P50", "P75", "P90"]
        )
        with self.assertRaises(TypeError):
            message.quantiles_bps["P50"] = 0.0  # type: ignore[index]
        with self.assertRaises(AttributeError):
            message.common_cause_ids.append("x")  # type: ignore[attr-defined]
        self.assert_contract_code(
            "QUANTILE_ORDER",
            lambda: make_message(
                quantiles_bps={
                    "P10": 10.0,
                    "P25": 5.0,
                    "P50": 0.0,
                    "P75": -5.0,
                    "P90": -10.0,
                }
            ),
        )
        self.assert_contract_code(
            "NONFINITE_QUANTILES",
            lambda: make_message(
                quantiles_bps={
                    "P10": -1.0,
                    "P25": 0.0,
                    "P50": 1.0,
                    "P75": 2.0,
                    "P90": math.nan,
                }
            ),
        )
        self.assert_contract_code(
            "QUANTILE_KEYS",
            lambda: make_message(quantiles_bps={"P50": 0.0}),
        )

    def test_quantile_helper_orders_and_finiteness(self):
        ordered = validate_quantiles(
            {"P10": -5.0, "P25": -5.0, "P50": 0.0, "P75": 5.0, "P90": 5.0}
        )
        self.assertEqual(dict(ordered)["P25"], -5.0)
        with self.assertRaises(ContractViolation):
            validate_quantiles(
                {"P10": 1.0, "P25": 0.0, "P50": 0.0, "P75": 0.0, "P90": 0.0}
            )

    # -- 4. Timeline validation and replay rejection -------------------------

    def test_validate_message_happy_path_delayed_chain(self):
        cycle = make_cycle()
        decision = make_decision()
        message = make_message(
            emitted_epoch=ORIGIN + 10,
            first_readable_epoch=ORIGIN + 200,
            expiry_epoch=TARGET + 600,
        )
        record = validate_message_for_decision(
            message, decision, cycle, consumed_epoch=ORIGIN + 250
        )
        self.assertEqual(record.cycle_id, cycle.cycle_id)
        self.assertEqual(record.decision_id, decision.decision_id)
        self.assertEqual(record.consumed_capabilities, frozenset({"center"}))
        self.assertEqual(record.effect_summary["horizon_minutes"], 60)
        with self.assertRaises(TypeError):
            record.effect_summary["horizon_minutes"] = 0  # type: ignore[index]

    def test_validate_message_rejects_wrong_cycle_replay_with_matching_key(self):
        cycle_a = make_cycle("cycle-1")
        cycle_b = make_cycle("cycle-2", cutoff=ORIGIN - 120)
        decision_b = make_decision("dec-60", "cycle-2")
        message = make_message(
            cycle_id="cycle-1",
            decision_id="dec-60",
            authority_key=make_authority_key(),
            emitted_epoch=ORIGIN + 10,
            first_readable_epoch=ORIGIN + 20,
            expiry_epoch=TARGET + 600,
        )
        self.assertEqual(
            message.authority_key.as_tuple(), make_authority_key().as_tuple()
        )
        self.assert_contract_code(
            "WRONG_CYCLE_REPLAY",
            lambda: validate_message_for_decision(
                message, decision_b, cycle_b, consumed_epoch=ORIGIN + 30
            ),
        )
        self.assertEqual(cycle_a.cycle_id, "cycle-1")

    def test_validate_message_rejects_wrong_decision_replay(self):
        cycle = make_cycle()
        decision = make_decision("dec-60", "cycle-1")
        message = make_message(decision_id="dec-30")
        self.assert_contract_code(
            "WRONG_DECISION_REPLAY",
            lambda: validate_message_for_decision(
                message, decision, cycle, consumed_epoch=ORIGIN + 30
            ),
        )

    def test_validate_message_rejects_late_4b_and_preserves_locked_decision(self):
        cycle = make_cycle()
        decision = make_decision()
        manifest = make_manifest(cycle)
        snapshot = {
            "decision_id": decision.decision_id,
            "target": decision.target_close_epoch,
            "deadline": decision.decision_deadline_epoch,
        }
        emitted_late = make_message(
            emitted_epoch=DEADLINE + 1,
            first_readable_epoch=DEADLINE + 2,
            expiry_epoch=TARGET + 600,
        )
        self.assert_contract_code(
            "LATE_4B_RESPONSE",
            lambda: validate_message_for_decision(
                emitted_late, decision, cycle, consumed_epoch=DEADLINE + 3
            ),
        )
        consumed_late = make_message(
            emitted_epoch=ORIGIN + 10,
            first_readable_epoch=ORIGIN + 10,
            expiry_epoch=TARGET + 600,
        )
        self.assert_contract_code(
            "LATE_4B_RESPONSE",
            lambda: validate_message_for_decision(
                consumed_late, decision, cycle, consumed_epoch=DEADLINE + 1
            ),
        )
        self.assertEqual(decision.decision_id, snapshot["decision_id"])
        self.assertEqual(decision.target_close_epoch, snapshot["target"])
        self.assertEqual(decision.decision_deadline_epoch, snapshot["deadline"])
        with self.assertRaises(TypeError):
            manifest.decisions[60] = decision  # type: ignore[index]

    def test_validate_message_rejects_premature_read(self):
        cycle = make_cycle()
        decision = make_decision()
        message = make_message(
            emitted_epoch=ORIGIN + 10,
            first_readable_epoch=ORIGIN + 200,
            expiry_epoch=TARGET + 600,
        )
        self.assert_contract_code(
            "PREMATURE_READ",
            lambda: validate_message_for_decision(
                message, decision, cycle, consumed_epoch=ORIGIN + 100
            ),
        )
        self.assert_contract_code(
            "EXPIRED_AT_CONSUMPTION",
            lambda: validate_message_for_decision(
                make_message(
                    emitted_epoch=ORIGIN + 10,
                    first_readable_epoch=ORIGIN + 20,
                    expiry_epoch=ORIGIN + 40,
                ),
                decision,
                cycle,
                consumed_epoch=ORIGIN + 50,
            ),
        )

    def test_validate_message_rejects_invalid_payload_and_zero_capabilities(self):
        cycle = make_cycle()
        decision = make_decision()
        self.assert_contract_code(
            "INVALID_VALIDITY",
            lambda: validate_message_for_decision(
                make_message(validity="STALE"),
                decision,
                cycle,
                consumed_epoch=ORIGIN + 150,
            ),
        )
        self.assert_contract_code(
            "MODEL_UNAVAILABLE",
            lambda: validate_message_for_decision(
                make_message(model_available=False),
                decision,
                cycle,
                consumed_epoch=ORIGIN + 150,
            ),
        )
        empty_grant = resolve_capability_grant(
            ("center",), declared_capabilities=(), payload_known=False
        )
        self.assert_contract_code(
            "NO_EFFECTIVE_CAPABILITY",
            lambda: validate_message_for_decision(
                make_message(capabilities=empty_grant),
                decision,
                cycle,
                consumed_epoch=ORIGIN + 150,
            ),
        )

    # -- 4b. Package 1 capability and identity hardening ---------------------

    def test_pod_message_rejects_authority_identity_mismatch_and_self_parent(self):
        base = dict(
            artifact_id="artifact-1",
            cycle_id="cycle-1",
            decision_id="dec-60",
            authority_key=make_authority_key(),
            emitted_epoch=ORIGIN + 10,
            first_readable_epoch=ORIGIN + 20,
            expiry_epoch=TARGET + 600,
            model_available=True,
            units="bps",
            validity="VALID",
            support=12,
            predicts_abshodeh_return=False,
            capabilities=resolve_capability_grant(
                ("center",), declared_capabilities=("center",)
            ),
        )
        self.assert_contract_code(
            "AUTHORITY_KIND_MISMATCH",
            lambda: PodMessage(**base, output_kind="RESIDUAL_SHIFT", target="xau_ret"),
        )
        self.assert_contract_code(
            "AUTHORITY_TARGET_MISMATCH",
            lambda: PodMessage(**base, output_kind="FACT", target="herat_ret"),
        )
        self.assert_contract_code(
            "SELF_PARENT_FORBIDDEN",
            lambda: make_message(parent_ids=("artifact-1",)),
        )

    def test_policy_only_messages_cannot_carry_numeric_capability(self):
        for kind in ("WATCHDOG", "CONTEXT"):
            self.assert_contract_code(
                "NON_NUMERIC_MESSAGE_CAPABILITY",
                lambda kind=kind: make_message(
                    output_kind=kind, target="bubble_delta"
                ),
            )
        policy = make_message(
            output_kind="WATCHDOG",
            target="bubble_delta",
            capabilities=resolve_capability_grant(
                ("decision_policy",), declared_capabilities=("decision_policy",)
            ),
        )
        self.assertEqual(
            policy.capabilities.effective_permissions, frozenset({"decision_policy"})
        )
        self.assertIsNone(policy.delta_bps)

    def test_adapter_requires_present_current_allowlist(self):
        collapsed = resolve_capability_grant(
            ("center",), declared_capabilities=("center",), adapter_id="legacy-adapter"
        )
        self.assertEqual(collapsed.effective_permissions, frozenset())
        unknown_adapter = resolve_capability_grant(
            ("center",),
            declared_capabilities=("center",),
            legacy_allowlist_version="allowlist-v1",
            legacy_allowlist={"other-adapter": ("center",)},
            adapter_id="legacy-adapter",
        )
        self.assertEqual(unknown_adapter.effective_permissions, frozenset())
        granted = resolve_capability_grant(
            ("center",),
            declared_capabilities=("center",),
            legacy_allowlist_version="allowlist-v1",
            legacy_allowlist={"legacy-adapter": ("center",)},
            adapter_id="legacy-adapter",
        )
        self.assertEqual(granted.effective_permissions, frozenset({"center"}))

    def test_duplicate_decision_id_across_horizons_rejected(self):
        cycle = make_cycle()
        decisions = {
            30: DecisionSpec(
                decision_id="dup-id",
                cycle_id=cycle.cycle_id,
                horizon_minutes=30,
                origin_close_epoch=ORIGIN,
                target_close_epoch=ORIGIN + 1800,
                decision_deadline_epoch=DEADLINE,
            ),
            60: make_decision(decision_id="dup-id", cycle_id=cycle.cycle_id),
        }
        self.assert_contract_code(
            "DUPLICATE_DECISION_ID",
            lambda: DecisionManifest(
                cycle=cycle,
                decisions=decisions,
                raw_latest_first_readable_epoch=cycle.information_cutoff_epoch,
            ),
        )

    def test_validate_message_expected_target_kinds_and_units(self):
        cycle = make_cycle()
        decision = make_decision()
        message = make_message()
        self.assert_contract_code(
            "TARGET_MISMATCH",
            lambda: validate_message_for_decision(
                message,
                decision,
                cycle,
                consumed_epoch=ORIGIN + 200,
                expected_target="herat_ret",
            ),
        )
        self.assert_contract_code(
            "OUTPUT_KIND_MISMATCH",
            lambda: validate_message_for_decision(
                message,
                decision,
                cycle,
                consumed_epoch=ORIGIN + 200,
                expected_output_kinds=("FULL_DISTRIBUTION", "RESIDUAL_SHIFT"),
            ),
        )
        policy_message = make_message(
            output_kind="WATCHDOG",
            target="bubble_delta",
            capabilities=resolve_capability_grant(
                ("decision_policy",), declared_capabilities=("decision_policy",)
            ),
        )
        self.assert_contract_code(
            "NUMERIC_CAPABILITY_REQUIRED",
            lambda: validate_message_for_decision(
                policy_message,
                decision,
                cycle,
                consumed_epoch=ORIGIN + 200,
                require_numeric_capability=True,
            ),
        )
        invalid_units = make_message(
            units="toman",
            quantiles_bps={
                "P10": -10.0,
                "P25": -5.0,
                "P50": 0.0,
                "P75": 5.0,
                "P90": 10.0,
            },
        )
        self.assert_contract_code(
            "INVALID_UNITS",
            lambda: validate_message_for_decision(
                invalid_units, decision, cycle, consumed_epoch=ORIGIN + 200
            ),
        )
        self.assert_contract_code(
            "ZERO_SUPPORT_NUMERIC_AUTHORITY",
            lambda: validate_message_for_decision(
                make_message(support=0), decision, cycle, consumed_epoch=ORIGIN + 200
            ),
        )
        self.assert_contract_code(
            "AUTHORITY_HORIZON_MISMATCH",
            lambda: validate_message_for_decision(
                make_message(authority_key=make_authority_key(horizon="30")),
                decision,
                cycle,
                consumed_epoch=ORIGIN + 200,
            ),
        )

    def test_consumption_effect_summary_is_deeply_immutable(self):
        record = ConsumptionRecord(
            consumer_node="consumer",
            artifact_id="artifact-1",
            cycle_id="cycle-1",
            decision_id="dec-60",
            consumed_epoch=ORIGIN,
            consumed_capabilities=frozenset({"center"}),
            effect_summary={
                "nested": {"values": [1.0, 2.0], "labels": {"a": "b"}},
                "set_like": {"beta", "alpha"},
            },
        )
        nested = record.effect_summary["nested"]
        self.assertIsInstance(nested["values"], tuple)
        self.assertEqual(nested["values"], (1.0, 2.0))
        self.assertIsInstance(record.effect_summary["set_like"], tuple)
        with self.assertRaises(TypeError):
            record.effect_summary["nested"] = {}  # type: ignore[index]
        with self.assertRaises(TypeError):
            nested["values"] = ()  # type: ignore[index]
        with self.assertRaises(TypeError):
            nested["labels"]["a"] = "c"  # type: ignore[index]

    # -- 5. Knowledge-time provenance ---------------------------------------

    def test_announced_future_event_masks_actual_until_published(self):
        event = ScheduledEventRecord(
            source="macro",
            event_id="CPI-2026-12",
            schedule_known_epoch=ORIGIN - 1000,
            scheduled_event_epoch=ORIGIN + 500,
            actual_value=3.4,
            actual_published_epoch=ORIGIN + 600,
        )
        before_schedule = event.as_of(ORIGIN - 2000)
        self.assertFalse(before_schedule.schedule_known)
        self.assertIsNone(before_schedule.scheduled_event_epoch)
        self.assertIsNone(before_schedule.actual_value)
        announced = event.as_of(ORIGIN - 500)
        self.assertTrue(announced.schedule_known)
        self.assertEqual(announced.scheduled_event_epoch, ORIGIN + 500)
        self.assertIsNone(announced.actual_value)
        self.assertFalse(announced.actual_known)
        before_publish = event.as_of(ORIGIN + 550)
        self.assertIsNone(before_publish.actual_value)
        self.assertIsNone(before_publish.actual_published_epoch)
        after_publish = event.as_of(ORIGIN + 700)
        self.assertEqual(after_publish.actual_value, 3.4)
        self.assertTrue(after_publish.actual_known)
        self.assertEqual(after_publish.actual_published_epoch, ORIGIN + 600)
        with self.assertRaises(ValueError):
            ScheduledEventRecord(
                source="macro",
                event_id="bad",
                schedule_known_epoch=ORIGIN - 100,
                scheduled_event_epoch=ORIGIN + 500,
                actual_value=1.0,
                actual_published_epoch=ORIGIN + 400,
            )


    # -- 6. Signed settlement and synchronized open legs ---------------------

    def test_classify_signed_lag_law(self):
        cases = {
            None: "MISSING",
            -600: "EARLY",
            -300: "EARLY",
            -1: "EARLY",
            0: "EXACT",
            1: "TOLERATED_DELAYED",
            300: "TOLERATED_DELAYED",
            600: "TOLERATED_DELAYED",
            601: "TOO_LATE",
            900: "TOO_LATE",
        }
        for lag, expected in cases.items():
            self.assertEqual(st.classify_settlement_lag(lag), expected)
        with self.assertRaises(TypeError):
            st.classify_settlement_lag("0")  # type: ignore[arg-type]

    def test_signed_settlement_rejects_early_bars(self):
        for lag in (-600, -300):
            record = evaluate_uniform(lag)
            self.assertEqual(record.settlement_status, st.STATUS_EARLY)
            self.assertFalse(record.exact_eligible)
            self.assertFalse(record.delayed)
            self.assertEqual(record.leg("ABSHODEH").lag_seconds, lag)
            for leg in record.open_legs():
                self.assertEqual(leg.status, st.STATUS_EARLY)
                self.assertTrue(leg.excluded_from_exact_denominator)

    def test_signed_settlement_zero_lag_is_exact(self):
        record = evaluate_uniform(0)
        self.assertEqual(record.settlement_status, st.STATUS_EXACT)
        self.assertTrue(record.exact_eligible)
        self.assertTrue(record.synchronized)
        self.assertFalse(record.delayed)
        self.assertEqual(record.common_matched_close_epoch, TARGET)
        for leg in record.open_legs():
            self.assertFalse(leg.excluded_from_exact_denominator)
            self.assertEqual(leg.lag_seconds, 0)

    def test_signed_settlement_tolerated_delays_excluded_from_exact_denominator(self):
        for lag in (300, 600):
            record = evaluate_uniform(lag)
            self.assertEqual(record.settlement_status, st.STATUS_TOLERATED_DELAYED)
            self.assertFalse(record.exact_eligible)
            self.assertTrue(record.delayed)
            self.assertEqual(record.exact_legs(), ())
            for leg in record.open_legs():
                self.assertEqual(leg.status, st.STATUS_TOLERATED_DELAYED)
                self.assertTrue(leg.excluded_from_exact_denominator)
        # Mixed [-300, +600] prefers valid post-target +600 instead of pre-target -300.
        mixed = st.evaluate_settlement(
            origin_close_epoch=ORIGIN,
            horizon_minutes=60,
            target_close_epoch=TARGET,
            candidates=[
                st.ClosedBarCandidate("ABSHODEH", TARGET - 300, 1.0, TARGET - 300),
                st.ClosedBarCandidate("ABSHODEH", TARGET + 600, 1.1, TARGET + 600),
            ],
            open_venues=("ABSHODEH",),
        )
        self.assertEqual(mixed.settlement_status, st.STATUS_TOLERATED_DELAYED)
        self.assertEqual(mixed.leg("ABSHODEH").lag_seconds, 600)

    def test_signed_settlement_too_late_rejected(self):
        record = evaluate_uniform(900)
        self.assertEqual(record.settlement_status, st.STATUS_TOO_LATE)
        self.assertFalse(record.exact_eligible)
        for leg in record.open_legs():
            self.assertTrue(leg.excluded_from_exact_denominator)

    def test_settlement_target_mismatch_272_seconds(self):
        drifted = TARGET + 272
        with self.assertRaises(ValueError):
            DecisionSpec("dec-drift", "cycle-1", 60, ORIGIN, drifted, DEADLINE)
        record = st.evaluate_settlement(
            origin_close_epoch=ORIGIN,
            horizon_minutes=60,
            target_close_epoch=drifted,
            candidates=[
                st.ClosedBarCandidate("ABSHODEH", drifted, 1.0, drifted),
                st.ClosedBarCandidate("HERAT", drifted, 2.0, drifted),
                st.ClosedBarCandidate("XAU", drifted, 3.0, drifted),
            ],
            open_venues=("ABSHODEH", "HERAT", "XAU"),
        )
        self.assertEqual(record.settlement_status, st.STATUS_TARGET_MISMATCH)
        self.assertFalse(record.exact_eligible)
        self.assertFalse(record.synchronized)
        self.assertTrue(record.reasons[0].startswith("TARGET_MISMATCH"))
        self.assertEqual(record.leg("ABSHODEH").status, st.STATUS_TARGET_MISMATCH)
        with self.assertRaises(TypeError):
            record.legs["XAU"] = None  # type: ignore[index]

    def test_exact_bar_arriving_late_keeps_exact_mark_and_late_label(self):
        target = tehran_epoch(2026, 12, 15, 12, 0)
        origin = target - 3600
        record = st.evaluate_settlement(
            origin_close_epoch=origin,
            horizon_minutes=60,
            target_close_epoch=target,
            candidates=[
                st.ClosedBarCandidate(
                    venue="ABSHODEH",
                    bar_close_epoch=target,
                    price=110_000_000.0,
                    available_epoch=target + 180,
                )
            ],
            open_venues=("ABSHODEH",),
        )
        self.assertEqual(record.settlement_status, st.STATUS_EXACT)
        self.assertTrue(record.exact_eligible)
        self.assertEqual(record.leg("ABSHODEH").lag_seconds, 0)
        self.assertEqual(record.label_available_epoch, target + 180)
        self.assertFalse(st.is_label_visible_at_cutoff(record, target))
        self.assertFalse(st.is_label_visible_at_cutoff(record, target + 179))
        self.assertTrue(st.is_label_visible_at_cutoff(record, target + 180))
        with self.assertRaises(ValueError):
            st.ClosedBarCandidate("ABSHODEH", target, 1.0, target - 1)

    def test_unsynchronized_open_xau_and_herat_drift_blocked(self):
        xau_drift = [
            st.ClosedBarCandidate("ABSHODEH", TARGET, 1.0, TARGET),
            st.ClosedBarCandidate("HERAT", TARGET, 2.0, TARGET),
            st.ClosedBarCandidate("XAU", TARGET + 300, 3.0, TARGET + 300),
        ]
        record = evaluate_uniform(0, candidates=xau_drift)
        self.assertEqual(record.settlement_status, st.STATUS_UNSYNCHRONIZED)
        self.assertFalse(record.synchronized)
        self.assertFalse(record.exact_eligible)
        self.assertEqual(record.leg("XAU").status, st.STATUS_UNSYNCHRONIZED)
        herat_drift = [
            st.ClosedBarCandidate("ABSHODEH", TARGET, 1.0, TARGET),
            st.ClosedBarCandidate("HERAT", TARGET + 300, 2.0, TARGET + 300),
            st.ClosedBarCandidate("XAU", TARGET, 3.0, TARGET),
        ]
        record = evaluate_uniform(0, candidates=herat_drift)
        self.assertEqual(record.settlement_status, st.STATUS_UNSYNCHRONIZED)
        self.assertEqual(record.leg("HERAT").status, st.STATUS_UNSYNCHRONIZED)
        self.assertEqual(record.leg("ABSHODEH").status, st.STATUS_EXACT)

    def test_settlement_marks_closed_pending_missing_and_revised(self):
        record = st.evaluate_settlement(
            origin_close_epoch=ORIGIN,
            horizon_minutes=60,
            target_close_epoch=TARGET,
            candidates=[
                st.ClosedBarCandidate("ABSHODEH", TARGET, 1.0, TARGET),
                st.ClosedBarCandidate("HERAT", TARGET, 2.0, TARGET),
            ],
            open_venues=("ABSHODEH", "HERAT"),
        )
        self.assertEqual(record.leg("XAU").status, st.STATUS_CLOSED)
        self.assertEqual(record.settlement_status, st.STATUS_EXACT)
        record = st.evaluate_settlement(
            origin_close_epoch=ORIGIN,
            horizon_minutes=60,
            target_close_epoch=TARGET,
            candidates=[],
            open_venues=("ABSHODEH",),
            now_epoch=TARGET - 1,
        )
        self.assertEqual(record.settlement_status, st.STATUS_PENDING)
        self.assertFalse(record.exact_eligible)
        record = st.evaluate_settlement(
            origin_close_epoch=ORIGIN,
            horizon_minutes=60,
            target_close_epoch=TARGET,
            candidates=[],
            open_venues=("ABSHODEH",),
        )
        self.assertEqual(record.settlement_status, st.STATUS_MISSING)
        record = st.evaluate_settlement(
            origin_close_epoch=ORIGIN,
            horizon_minutes=60,
            target_close_epoch=TARGET,
            candidates=[],
            open_venues=(),
        )
        self.assertEqual(record.settlement_status, st.STATUS_CLOSED)
        self.assertEqual(record.leg("ABSHODEH").status, st.STATUS_CLOSED)
        record = st.evaluate_settlement(
            origin_close_epoch=ORIGIN,
            horizon_minutes=60,
            target_close_epoch=TARGET,
            candidates=[
                st.ClosedBarCandidate("ABSHODEH", TARGET, 1.0, TARGET, revision=1)
            ],
            open_venues=("ABSHODEH",),
        )
        self.assertEqual(record.settlement_status, st.STATUS_REVISED)
        self.assertEqual(record.leg("ABSHODEH").status, st.STATUS_REVISED)

    # -- 7. Exact Jalali and native venue calendars --------------------------

    def test_jalali_conversion_leap_years_and_nowruz_boundaries(self):
        self.assertEqual(cc.gregorian_to_jalali(2024, 3, 20), (1403, 1, 1))
        self.assertEqual(cc.gregorian_to_jalali(2024, 3, 19), (1402, 12, 29))
        self.assertEqual(cc.gregorian_to_jalali(2025, 3, 21), (1404, 1, 1))
        self.assertEqual(cc.gregorian_to_jalali(2026, 3, 21), (1405, 1, 1))
        for jalali in ((1403, 1, 1), (1403, 12, 30), (1404, 1, 1), (1405, 1, 1)):
            self.assertEqual(
                cc.gregorian_to_jalali(*cc.jalali_to_gregorian(*jalali)), jalali
            )
        self.assertTrue(cc.is_jalali_leap_year(1403))
        self.assertFalse(cc.is_jalali_leap_year(1404))
        self.assertFalse(cc.is_jalali_leap_year(1405))
        self.assertEqual(cc.jalali_month_length(1403, 12), 30)
        self.assertEqual(cc.jalali_month_length(1404, 12), 29)
        with self.assertRaises(ValueError):
            cc.jalali_to_gregorian(1404, 12, 30)
        with self.assertRaises(ValueError):
            cc.jalali_to_gregorian(1403, 13, 1)

    def test_bar_start_to_close_conversion_is_one_time(self):
        start = tehran_epoch(2026, 12, 15, 12, 0)
        self.assertEqual(cc.bar_start_to_close_epoch(start), start + 300)
        closed = cc.ClosedBar.from_start(start, venue="ABSHODEH")
        self.assertEqual(closed.close_epoch, start + 300)
        with self.assertRaises(TypeError):
            cc.bar_start_to_close_epoch(closed)  # type: ignore[arg-type]
        with self.assertRaises(TypeError):
            cc.ClosedBar.from_start(closed)  # type: ignore[arg-type]
        with self.assertRaises(ValueError):
            cc.ClosedBar(start_epoch=start, close_epoch=start + 299)

    def test_herat_0835_open_while_tehran_0835_closed(self):
        epoch = tehran_epoch(2026, 12, 15, 8, 35)  # Tuesday
        herat = cc.classify_venue_instant("HERAT", epoch)
        tehran = cc.classify_venue_instant("TEHRAN", epoch)
        self.assertEqual(herat.status, cc.STATUS_OPEN)
        self.assertTrue(herat.is_open)
        self.assertEqual(tehran.status, cc.STATUS_CLOSED)
        self.assertFalse(tehran.is_open)
        self.assertEqual(
            cc.classify_venue_instant("HERAT", epoch + 30).status, cc.STATUS_OPEN
        )
        jdate = cc.gregorian_to_jalali(2026, 12, 15)
        holiday_herat = cc.CalendarConfig(herat_holidays=frozenset({jdate}))
        self.assertFalse(cc.is_venue_open_at("HERAT", epoch, holiday_herat))
        holiday_tehran = cc.CalendarConfig(tehran_holidays=frozenset({jdate}))
        self.assertFalse(cc.is_venue_open_at("TEHRAN", epoch + 3600, holiday_tehran))

    def test_boundary_closing_bar_valid_while_new_trade_unavailable(self):
        tehran_close = tehran_epoch(2026, 12, 15, 22, 0)  # Tuesday normal close
        status = cc.boundary_bar_and_trade_status("TEHRAN", tehran_close, True)
        self.assertTrue(status.is_aligned_bar_close)
        self.assertTrue(status.is_session_close_boundary)
        self.assertTrue(status.last_valid_bar_ending_at_close)
        self.assertFalse(status.new_trade_available)
        self.assertFalse(status.venue_open_at_instant)
        after = cc.boundary_bar_and_trade_status("TEHRAN", tehran_close + 300, True)
        self.assertFalse(after.last_valid_bar_ending_at_close)
        self.assertFalse(after.new_trade_available)
        before = cc.boundary_bar_and_trade_status("TEHRAN", tehran_close - 300, True)
        self.assertTrue(before.last_valid_bar_ending_at_close)
        self.assertTrue(before.new_trade_available)
        herat_early = tehran_epoch(2026, 12, 17, 17, 30)  # Thursday early close
        status = cc.boundary_bar_and_trade_status("HERAT", herat_early, True)
        self.assertTrue(status.is_session_close_boundary)
        self.assertTrue(status.last_valid_bar_ending_at_close)
        self.assertFalse(status.new_trade_available)
        later = cc.boundary_bar_and_trade_status("HERAT", herat_early + 300, True)
        self.assertFalse(later.last_valid_bar_ending_at_close)
        self.assertFalse(later.new_trade_available)

    def test_closed_market_and_reopen_windows(self):
        tehran_friday = tehran_epoch(2026, 12, 18, 12, 0)
        self.assertEqual(
            cc.classify_venue_instant("TEHRAN", tehran_friday).status,
            cc.STATUS_CLOSED,
        )
        herat_friday_window = cc.classify_venue_window(
            "HERAT", tehran_epoch(2026, 12, 18, 12, 30), 30
        )
        self.assertEqual(herat_friday_window.status, cc.STATUS_EARLY_CLOSE)
        self.assertTrue(herat_friday_window.open_leg_required)
        herat_friday_late = cc.classify_venue_window(
            "HERAT", tehran_epoch(2026, 12, 18, 13, 30), 30
        )
        self.assertEqual(herat_friday_late.status, cc.STATUS_CLOSED)
        xau_reopen = cc.classify_venue_window(
            "XAU", utc_epoch(2026, 12, 20, 19, 0), 240
        )
        self.assertEqual(xau_reopen.status, cc.STATUS_REOPEN_TRANSITION)
        self.assertTrue(xau_reopen.open_leg_required)
        xau_friday_close = cc.classify_venue_window(
            "XAU", utc_epoch(2026, 12, 18, 18, 0), 240
        )
        self.assertEqual(xau_friday_close.status, cc.STATUS_OPEN)
        self.assertTrue(xau_friday_close.open_leg_required)
        normal_close = cc.classify_venue_window(
            "TEHRAN", tehran_epoch(2026, 12, 15, 21, 0), 60
        )
        self.assertEqual(normal_close.status, cc.STATUS_OPEN)
        self.assertTrue(normal_close.open_leg_required)
        jdate = cc.gregorian_to_jalali(2026, 12, 15)
        custom = cc.CalendarConfig(tehran_early_closes={jdate: (17, 0)})
        custom_window = cc.classify_venue_window(
            "TEHRAN", tehran_epoch(2026, 12, 15, 16, 30), 30, custom
        )
        self.assertEqual(custom_window.status, cc.STATUS_EARLY_CLOSE)
        self.assertTrue(custom_window.open_leg_required)
        self.assertEqual(custom_window.calendar_version, custom.calendar_version)

    def test_historical_tehran_dst_2021_07_05(self):
        historical = int(
            datetime(2021, 7, 5, 9, 0, tzinfo=TEHRAN).timestamp()
        )
        self.assertEqual(historical, int(datetime(2021, 7, 5, 4, 30, tzinfo=UTC).timestamp()))
        post = int(datetime(2026, 7, 5, 9, 0, tzinfo=TEHRAN).timestamp())
        self.assertEqual(post, int(datetime(2026, 7, 5, 5, 30, tzinfo=UTC).timestamp()))

    def test_early_close_rejects_1440_and_24_0(self):
        jdate = cc.gregorian_to_jalali(2026, 12, 15)
        for bad in (1440, (24, 0), (12, 60)):
            with self.assertRaises(ValueError):
                cc.CalendarConfig(tehran_early_closes={jdate: bad})

    def test_reopen_0900_first_completed_bar_boundary(self):
        open_0900 = tehran_epoch(2026, 12, 15, 9, 0)
        boundary = cc.boundary_bar_and_trade_status("TEHRAN", open_0900, True)
        self.assertTrue(boundary.is_session_open_boundary)
        self.assertTrue(boundary.venue_open_at_instant)
        self.assertFalse(boundary.first_completed_bar_available)
        self.assertFalse(boundary.last_valid_bar_ending_at_close)
        later = cc.boundary_bar_and_trade_status("TEHRAN", open_0900 + 300, True)
        self.assertTrue(later.first_completed_bar_available)
        self.assertFalse(later.is_session_open_boundary)
        window = cc.classify_venue_window("TEHRAN", open_0900 - 1800, 30)
        self.assertEqual(window.status, cc.STATUS_REOPEN_TRANSITION)
        self.assertFalse(window.open_leg_required)
        self.assertFalse(window.target_first_bar_completed)

    # -- 8. Delivery deduplication, quarantine and revision replay -----------

    def test_transport_redelivery_is_deduped_once(self):
        ledger = EventDeliveryLedger()
        first = ledger.ingest(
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
        self.assertEqual(first.disposition, "REVISION_APPLIED")
        self.assertTrue(first.applied)
        self.assertEqual(second.disposition, "REDELIVERY_DEDUPED")
        self.assertFalse(second.applied)
        self.assertEqual(second.duplicate_of_delivery, "D1")
        self.assertEqual(ledger.total_deliveries, 2)
        self.assertEqual(ledger.applied_economic_count, 1)
        self.assertEqual(ledger.insertion_cursor, 1)
        snapshot = ledger.state_snapshot()
        self.assertEqual(list(snapshot), [("S", "E", 1)])
        self.assertEqual(dict(snapshot[("S", "E", 1)])["value"], 1.0)
        self.assertEqual(
            {record.delivery_key for record in ledger.deliveries()},
            {("S", "E", 1, "D1"), ("S", "E", 1, "D2")},
        )

    def test_conflicting_payload_is_quarantined(self):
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
        conflict = ledger.ingest(
            {
                "source": "S",
                "event_id": "E",
                "revision_seq": 1,
                "delivery_id": "D2",
                "payload": {"value": 2.0},
            }
        )
        self.assertEqual(
            conflict.disposition, "CONFLICTING_PAYLOAD_QUARANTINE"
        )
        self.assertTrue(conflict.quarantined)
        self.assertFalse(conflict.applied)
        self.assertEqual(ledger.applied_economic_count, 0)
        self.assertIn(("S", "E", 1), ledger.quarantine())
        repeated = ledger.ingest(
            {
                "source": "S",
                "event_id": "E",
                "revision_seq": 1,
                "delivery_id": "D3",
                "payload": {"value": 1.0},
            }
        )
        self.assertEqual(repeated.disposition, "QUARANTINED_IGNORED")
        self.assertFalse(repeated.applied)
        self.assertEqual(ledger.total_deliveries, 3)

    def test_revision_replay_updates_present_snapshot_only(self):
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
        locked = ledger.state_snapshot()
        applied = ledger.ingest(
            {
                "source": "S",
                "event_id": "E",
                "revision_seq": 2,
                "delivery_id": "D3",
                "payload": {"value": 2.0},
            }
        )
        self.assertEqual(applied.disposition, "REVISION_APPLIED")
        self.assertTrue(applied.applied)
        self.assertEqual(applied.insertion_cursor, 2)
        self.assertEqual(list(locked), [("S", "E", 1)])
        self.assertEqual(dict(locked[("S", "E", 1)])["value"], 1.0)
        current = ledger.state_snapshot()
        self.assertEqual(list(current), [("S", "E", 2)])
        self.assertEqual(dict(current[("S", "E", 2)])["value"], 2.0)
        with self.assertRaises(TypeError):
            current[("S", "E", 2)]["value"] = 9.0  # type: ignore[index]
        stale = ledger.ingest(
            {
                "source": "S",
                "event_id": "E",
                "revision_seq": 1,
                "delivery_id": "D4",
                "payload": {"value": 9.0},
            }
        )
        self.assertEqual(stale.disposition, "STALE_REVISION_REJECTED")
        self.assertFalse(stale.applied)
        self.assertEqual(ledger.insertion_cursor, 2)

    # -- 9. Parity formula ---------------------------------------------------

    def test_official_parity_formula_exact(self):
        xauusd = 3700.0
        herat = 290000.0
        expected = xauusd * herat * (4.6083 * 0.705 / 31.1034768)
        self.assertEqual(PARITY_FACTOR, 4.6083 * 0.705 / 31.1034768)
        self.assertAlmostEqual(
            compute_official_parity_toman(xauusd, herat), expected, places=6
        )
        for bad in (0.0, -1.0, math.inf, math.nan):
            with self.assertRaises(ValueError):
                compute_official_parity_toman(bad, herat)
            with self.assertRaises(ValueError):
                compute_official_parity_toman(xauusd, bad)
        with self.assertRaises(ValueError):
            compute_official_parity_toman(True, herat)

    # -- 10. Disposable incumbent bypass ------------------------------------

    def test_disposable_incumbent_bypass_is_deterministic_and_write_free(self):
        requests = [
            {"request_id": "r1", "horizon_minutes": 60},
            {"request_id": "r2", "horizon_minutes": 30},
        ]
        with tempfile.TemporaryDirectory() as directory:
            fixture = Path(directory)
            first = run_disposable_incumbent_bypass_check(fixture, requests)
            second = run_disposable_incumbent_bypass_check(fixture, requests)
        self.assertTrue(first.ok(), first.violations)
        self.assertTrue(first.identical)
        self.assertTrue(first.store_unchanged)
        self.assertEqual(first.writes_outside_sandbox, ())
        self.assertEqual(
            first.incumbent_store_sha256_before,
            first.incumbent_store_sha256_after,
        )
        self.assertEqual(
            dict(first.mode_digests["incumbent"]),
            dict(second.mode_digests["incumbent"]),
        )
        for artifact in (
            "store",
            "request_queue",
            "cache",
            "predictions",
            "capabilities",
        ):
            self.assertEqual(
                first.mode_digests["incumbent"][artifact],
                first.mode_digests["v32_bypass"][artifact],
            )
        root = Path(first.sandbox_root)
        self.assertTrue(
            all(Path(path).is_relative_to(root) for path in first.writes)
        )
        self.assertFalse(root.exists())  # TemporaryDirectory disposed

    def test_disposable_bypass_clones_fixture_without_touching_incumbent(self):
        from hashlib import sha256

        with tempfile.TemporaryDirectory() as directory:
            fixture = Path(directory)
            source = fixture / "incumbent.db"
            connection = sqlite3.connect(str(source))
            try:
                connection.executescript(
                    """
                    CREATE TABLE incumbent_state (key TEXT PRIMARY KEY, value TEXT NOT NULL);
                    CREATE TABLE incumbent_predictions (horizon_minutes INTEGER PRIMARY KEY, payload TEXT NOT NULL);
                    CREATE TABLE incumbent_requests (request_id TEXT PRIMARY KEY, payload TEXT NOT NULL);
                    INSERT INTO incumbent_state VALUES ('center', '112000000.0');
                    INSERT INTO incumbent_state VALUES ('scale', '2.0');
                    INSERT INTO incumbent_predictions VALUES (60, '{"center":112000000.0,"scale":2.0}');
                    """
                )
                connection.commit()
            finally:
                connection.close()
            before = sha256(source.read_bytes()).hexdigest()
            result = run_disposable_incumbent_bypass_check(
                fixture, [{"request_id": "r1", "horizon_minutes": 60}]
            )
            after = sha256(source.read_bytes()).hexdigest()
        self.assertEqual(before, after)
        self.assertTrue(result.ok(), result.violations)
        self.assertTrue(result.store_unchanged)

    def test_disposable_bypass_detects_leaked_incumbent_write(self):
        with tempfile.TemporaryDirectory() as directory:
            result = run_disposable_incumbent_bypass_check(
                Path(directory),
                [{"request_id": "r1", "horizon_minutes": 60}],
                inject_fault="incumbent_write",
            )
        self.assertFalse(result.ok())
        self.assertFalse(result.store_unchanged)
        self.assertIn("INCUMBENT_STORE_MUTATED", result.violations)
        self.assertNotEqual(
            result.incumbent_store_sha256_before,
            result.incumbent_store_sha256_after,
        )

    def test_policy_only_messages_reject_numeric_quantiles_or_delta(self):
        for kind in ("WATCHDOG", "CONTEXT"):
            self.assert_contract_code(
                "NON_NUMERIC_MESSAGE_PAYLOAD",
                lambda kind=kind: make_message(
                    output_kind=kind,
                    target="bubble_delta",
                    capabilities=resolve_capability_grant(
                        ("decision_policy",),
                        declared_capabilities=("decision_policy",),
                    ),
                    delta_bps=50.0,
                    quantiles_bps=None,
                ),
            )
            self.assert_contract_code(
                "NON_NUMERIC_MESSAGE_PAYLOAD",
                lambda kind=kind: make_message(
                    output_kind=kind,
                    target="bubble_delta",
                    capabilities=resolve_capability_grant(
                        ("decision_policy",),
                        declared_capabilities=("decision_policy",),
                    ),
                    quantiles_bps={
                        "P10": -5.0,
                        "P25": -2.0,
                        "P50": 0.0,
                        "P75": 2.0,
                        "P90": 5.0,
                    },
                ),
            )

class V32Stage0HarnessProfileTests(unittest.TestCase):
    """Non-recursive harness CLI/API evidence.

    The harness self-test loads only ``V32Stage0ContractTests`` so these
    subprocess tests can never recurse into themselves.
    """

    maxDiff = None

    def run_harness(self, *args: str, timeout: int = 900):
        env = dict(os.environ)
        env.setdefault("APP_ENV_FILE", "config/unit-test.env.example")
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        existing = env.get("PYTHONPATH", "")
        env["PYTHONPATH"] = str(REPO_ROOT) + (
            os.pathsep + existing if existing else ""
        )
        return subprocess.run(
            [
                sys.executable,
                str(REPO_ROOT / "tests" / "v32_acceptance_harness.py"),
                *args,
            ],
            cwd=str(REPO_ROOT),
            env=env,
            capture_output=True,
            text=True,
            timeout=timeout,
        )

    def test_self_test_profile_exits_zero(self):
        process = self.run_harness("--profile", "self-test")
        self.assertEqual(process.returncode, 0, process.stdout + process.stderr)
        self.assertIn("SELF-TEST PASSED", process.stdout)
        self.assertIn("Stage 0: IMPLEMENTED_AND_VERIFIED", process.stdout)
        self.assertIn("OUTSTANDING", process.stdout)

    def test_full_profile_exits_one_listing_outstanding(self):
        process = self.run_harness("--profile", "full")
        self.assertEqual(process.returncode, 1, process.stdout + process.stderr)
        self.assertIn("OUTSTANDING", process.stdout)
        for adapter in harness.OUTSTANDING_ADAPTERS:
            self.assertIn(adapter, process.stdout)

    def test_unknown_flag_exits_two(self):
        process = self.run_harness("--definitely-unknown")
        self.assertEqual(process.returncode, 2)

    def test_missing_profile_exits_two(self):
        process = self.run_harness()
        self.assertEqual(process.returncode, 2)

    def test_poisoned_fixtures_are_rejected_by_meta_checks(self):
        executed = harness.run_fail_closed_meta_checks()
        self.assertGreaterEqual(len(executed), 49)
        for expected in (
            "missing_adapter",
            "skipped_mandatory_case",
            "empty_mandatory_slice",
            "early_bar_minus_300",
            "later_bar_plus_300_tolerated",
            "later_bar_plus_900_too_late",
            "unsynchronized_open_xau",
            "wrong_cycle_authority_replay",
            "leaked_future_actual",
            "duplicate_economic_application",
            "late_4b_response",
            "leaked_incumbent_store_write",
            "herat_0835_misclassified_closed",
        ):
            self.assertIn(expected, executed)
        self.assertEqual(
            set(harness.OUTSTANDING_ADAPTERS),
            {
                "live_shadow_soak_40_sessions_evidence",
            },
        )

    def test_harness_meta_framework_rejects_missing_adapter_and_skips(self):
        with self.assertRaises(harness.HarnessFailure) as missing:
            harness.require_adapter({}, "absent")
        self.assertEqual(missing.exception.code, "MISSING_ADAPTER")
        with self.assertRaises(harness.HarnessFailure) as skipped:
            harness.execute_mandatory_cases(
                [harness.HarnessCase("c1", lambda: None, skip_reason="skip")]
            )
        self.assertEqual(skipped.exception.code, "SKIPPED_MANDATORY_CASE")
        with self.assertRaises(harness.HarnessFailure) as empty:
            harness.execute_mandatory_cases([])
        self.assertEqual(empty.exception.code, "EMPTY_MANDATORY_SLICE")
        self.assertEqual(
            harness.execute_mandatory_cases(
                [harness.HarnessCase("c1", lambda: None)]
            ),
            1,
        )


if __name__ == "__main__":
    unittest.main()

