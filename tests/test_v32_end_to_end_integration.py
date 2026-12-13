"""Package 4 end-to-end integration tests for POD V3.2 (Section 9 / 11).

This file lives OUTSIDE ``core/market_intelligence/pod_v32`` and is the only
place allowed to import the pure-stdlib frozen V3.1 ``pod_orchestrator`` modules
to prove real incumbent Route B cutback parity on disposable temp sandboxes.
"""

from __future__ import annotations

import dataclasses
from datetime import datetime
from hashlib import sha256
import json
import math
from pathlib import Path
import shutil
import tempfile
from types import SimpleNamespace
import unittest

from core.market_intelligence.pod_v32 import (
    arb_4b as arb,
    clock_calendar as cc,
    isolation as iso,
    ledger as led,
    offer_engines as oe,
    offer_intake as oi,
    offer_relations as orel,
    offline_pipeline as op,
    oof_combiner as oof,
    sim_4a as sim,
    stage5_release as release,
    wave2_memory_cal as mem,
    wave2_ttm as ttm,
)
from core.market_intelligence.pod_v32.contracts import (
    ContractViolation,
    CycleSnapshot,
    DecisionSpec,
    canonical_json,
    compute_official_parity_toman,
    resolve_capability_grant,
    validate_message_for_decision,
)
from tests.test_v32_stage3_4a_4b import (
    blind_packet as s3_blind_packet,
    committee_capabilities as s3_committee_caps,
    make_cycle as s3_cycle,
    make_curve as s3_curve,
    make_decisions as s3_decisions,
    make_innovations as s3_innovations,
    make_messages as s3_messages,
    make_origin as s3_origin,
    make_proposal as s3_proposal,
    open_masks as s3_open_masks,
    registry as s3_registry,
    run_4a as s3_run_4a,
)
from tests.test_v32_stage5_release import (
    build_anchors,
    comparators_for,
    holdout_metadata,
    make_anchor,
    operational_snapshot,
    owner_approval_for,
    valid_bundle,
)


def _quote(
    event_id: str,
    *,
    occurred: int,
    known: int,
    price: float,
    revision: int = 1,
    delivery: str = "",
    side: str = "BUY",
    conditional: bool = False,
) -> oi.QuoteDelivery:
    return oi.QuoteDelivery(
        source="ABSHODEH",
        event_id=event_id,
        revision_seq=revision,
        delivery_id=delivery or f"del-{event_id}-{revision}",
        occurred_epoch=occurred,
        effective_known_epoch=known,
        side=side,
        price_toman=price,
        quantity=1.0,
        conditional=conditional,
    )


def _engine_pair(deliveries, cutoff):
    quotes = []
    for delivery in deliveries:
        if delivery.message_type != "QUOTE" or delivery.price_toman is None:
            continue
        quotes.append(
            orel.OfferRelationQuote(
                occurred_epoch=delivery.occurred_epoch,
                side=str(delivery.side).upper(),
                price_toman=float(delivery.price_toman),
                effective_known_epoch=delivery.effective_known_epoch,
                source_sequence=delivery.source_sequence,
                event_id=delivery.event_id,
                quantity=float(delivery.quantity or 1.0),
            )
        )
    transitions = orel.OfferRelationTracker().process_batch(quotes)
    events = [op._to_engine_event(i, t) for i, t in enumerate(transitions)]
    return (
        oe.extract_engine_a_features(events, cutoff_epoch=cutoff),
        oe.extract_engine_b_features(events, cutoff_epoch=cutoff),
    )


EXACT_CAPABILITY = ("center", "scale")


class V32EndToEndIntegrationTests(unittest.TestCase):
    """Codex Section 11 end-to-end regressions plus offline pipeline proofs."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.cycle_input = op.build_canonical_offline_cycle_input(num_paths=8)
        cls.artifacts = op.fit_offline_pipeline_artifacts(
            fit_cutoff_epoch=cls.cycle_input.cycle.information_cutoff_epoch
        )
        cls.granted = resolve_capability_grant(
            ("center", "committee_exposure"),
            declared_capabilities=("center", "committee_exposure"),
        )
        cls.candidate = op.run_offline_cycle(
            cls.cycle_input,
            artifacts=cls.artifacts,
            mode="candidate",
            committee_capabilities=cls.granted,
        )

    def _authorization(self, desk: str, names) -> dict:
        return {
            other: {
                name: (other != desk or name not in names)
                for name in self.artifacts.specialist_names[other]
            }
            for other in self.artifacts.specialist_names
        }

    # -- 1. Section-11 causality and offer intake ---------------------------

    def test_full_rejects_project_synthetic_valid_bundle(self):
        bundle = valid_bundle(
            bundle_kind=release.BUNDLE_KIND_SYNTHETIC,
            bundle_origin=release.BUNDLE_ORIGIN_TEST_FIXTURE,
            is_live_shadow_soak=False,
        )
        verdict = release.evaluate_release_gate(
            bundle, owner_approval=owner_approval_for(bundle)
        )
        self.assertFalse(verdict.passed)
        self.assertIn("SYNTHETIC_EVIDENCE_FORBIDDEN_FOR_RELEASE", verdict.violations)

    def test_future_known_offer_never_enters_engine_a(self):
        cutoff = 10_000
        base = [
            _quote("a", occurred=9_000, known=9_000, price=100.0),
            _quote("b", occurred=9_500, known=9_500, price=101.0),
        ]
        future = base + [
            _quote("future", occurred=9_500, known=20_000, price=999.0)
        ]
        base_a, _ = _engine_pair(base, cutoff)
        future_a, _ = _engine_pair(future, cutoff)
        self.assertEqual(base_a.event_count, future_a.event_count)
        self.assertEqual(base_a.last_event_id, future_a.last_event_id)
        self.assertEqual(base_a.features.values, future_a.features.values)

    def test_future_known_offer_never_enters_engine_b(self):
        cutoff = 10_000
        base = [
            _quote("a", occurred=9_000, known=9_000, price=100.0),
            _quote("b", occurred=9_500, known=9_500, price=101.0),
        ]
        future = base + [
            _quote("future", occurred=9_500, known=20_000, price=999.0)
        ]
        _, base_b = _engine_pair(base, cutoff)
        _, future_b = _engine_pair(future, cutoff)
        self.assertEqual(base_b.event_count, future_b.event_count)
        self.assertEqual(base_b.selected_event_ids, future_b.selected_event_ids)

    def test_retry_with_later_delivery_time_is_idempotent(self):
        intake = oi.OfferIntake()
        first = _quote("retry", occurred=1_000, known=1_000, price=400000.0)
        intake.ingest(first)
        before = dict(intake.reconcile_counts(2_000))
        before_offers = [
            (offer.event_id, offer.price_toman) for offer in intake.as_of(2_000).offers
        ]
        retry = dataclasses.replace(first, delivery_id="del-retry-late")
        outcome = intake.ingest(retry)
        after = dict(intake.reconcile_counts(2_000))
        after_offers = [
            (offer.event_id, offer.price_toman) for offer in intake.as_of(2_000).offers
        ]
        self.assertTrue(outcome.duplicate)
        self.assertEqual(before["PRIMARY"], after["PRIMARY"])
        self.assertEqual(before_offers, after_offers)
        self.assertEqual(after["DUPLICATE"], before["DUPLICATE"] + 1)

    def test_future_conflict_cannot_mutate_past_projection(self):
        intake = oi.OfferIntake()
        intake.ingest(_quote("e1", occurred=100, known=100, price=100.0))
        before = [
            (offer.event_id, offer.price_toman, offer.revision_seq)
            for offer in intake.as_of(150).offers
        ]
        intake.ingest(
            _quote(
                "e1", occurred=100, known=160, price=999.0,
                delivery="del-future-conflict",
            )
        )
        after = [
            (offer.event_id, offer.price_toman, offer.revision_seq)
            for offer in intake.as_of(150).offers
        ]
        self.assertEqual(before, after)

    def test_conditional_revision_replaces_primary(self):
        intake = oi.OfferIntake()
        intake.ingest(_quote("rev", occurred=100, known=100, price=100.0))
        intake.ingest(
            _quote(
                "rev", occurred=200, known=200, price=120.0,
                revision=2, delivery="del-rev-2", conditional=True,
            )
        )
        snapshot = intake.as_of(1_000)
        self.assertEqual(snapshot.offers, ())
        self.assertEqual(snapshot.disposition_counts["CONDITIONAL"], 1)


    # -- 2. Combiner authority / clone / zero-authority invariants ----------

    def test_unknown_specialist_has_zero_authority(self):
        desk = "XAU"
        decision = self.cycle_input.decisions[60]
        result = self.artifacts.combiner_for(desk).predict(
            self.artifacts.fit_for(desk),
            origin_epoch=decision.origin_close_epoch,
            baseline_p50_bps=0.0,
            baseline_sigma_bps=4.0,
            specialist_signals={"alien": 9.0, "xau_tech": 5.0, "xau_news": 5.0},
            authorized={"alien": True},
            cycle=self.cycle_input.cycle,
            decision=decision,
        )
        self.assertEqual(result.authority_count, 0)
        self.assertEqual(result.p50_bps, 0.0)

    def test_clone_invariance_with_multiple_independent_groups(self):
        cutoff = 2_000_000
        boundary = cutoff - 86_400 - 300
        rows = []
        for index in range(12):
            x = 1.0 + index * 0.3
            y = 2.0 + ((index * 3) % 5)
            rows.append(
                oof.SpecialistTrainingRow(
                    target_close_epoch=boundary - 60 * (12 - index),
                    label_available_epoch=boundary - 60 * (12 - index) + 30,
                    baseline_p50_bps=0.0,
                    realized_delta_bps=0.3 * x + 0.2 * y,
                    specialist_signals={"a": x, "b": x, "c": y, "d": y},
                )
            )
        specs = tuple(oof.SpecialistSpec(name) for name in ("a", "b", "c", "d"))
        combiner = oof.DeskOOFCombiner("XAU", min_sigma_bps=0.0)
        fit = combiner.fit(rows, fit_cutoff_epoch=cutoff, specialists=specs, lam=0.5)
        self.assertEqual(len(fit.clusters), 2)
        cycle = CycleSnapshot.build(
            "clone", {"x": "1"}, clock_basis="closed_bar",
            calendar_version="v32-native-1", information_cutoff_epoch=cutoff,
        )
        decision = DecisionSpec(
            "d-clone", "clone", 60, cutoff, cutoff + 3600, cutoff + 300
        )
        signals = {"a": 3.0, "b": 3.0, "c": 4.0, "d": 4.0}
        both = combiner.predict(
            fit, origin_epoch=cutoff, baseline_p50_bps=0.0, baseline_sigma_bps=4.0,
            specialist_signals=signals,
            authorized={"a": True, "b": True, "c": True, "d": True},
            cycle=cycle, decision=decision,
        )
        drop = combiner.predict(
            fit, origin_epoch=cutoff, baseline_p50_bps=0.0, baseline_sigma_bps=4.0,
            specialist_signals=signals,
            authorized={"a": True, "b": False, "c": True, "d": False},
            cycle=cycle, decision=decision,
        )
        self.assertAlmostEqual(both.p50_bps, drop.p50_bps, places=12)

    def test_zero_authority_restores_full_baseline_distribution(self):
        desk = "HERAT"
        decision = self.cycle_input.decisions[60]
        result = self.artifacts.combiner_for(desk).predict(
            self.artifacts.fit_for(desk),
            origin_epoch=decision.origin_close_epoch,
            baseline_p50_bps=7.0,
            baseline_sigma_bps=4.0,
            specialist_signals={"herat_tech": 9.0, "herat_news": 9.0},
            authorized={
                name: False for name in self.artifacts.specialist_names[desk]
            },
            cycle=self.cycle_input.cycle,
            decision=decision,
        )
        self.assertEqual(result.p50_bps, 7.0)
        self.assertEqual(result.message.quantiles_bps["P50"], 7.0)
        self.assertAlmostEqual(result.sigma_bps, 4.0)


    def test_future_fit_rejected_at_prediction(self):
        desk = "XAU"
        fit = self.artifacts.fit_for(desk)
        cutoff = fit.fit_cutoff_epoch - 60
        cycle = CycleSnapshot.build(
            "future-fit", {"x": "1"}, clock_basis="closed_bar",
            calendar_version="v32-native-1", information_cutoff_epoch=cutoff,
        )
        decision = DecisionSpec(
            "d-future-fit", "future-fit", 60, cutoff, cutoff + 3600, cutoff + 300
        )
        with self.assertRaises(ContractViolation) as ctx:
            self.artifacts.combiner_for(desk).predict(
                fit, origin_epoch=cutoff, baseline_p50_bps=0.0,
                baseline_sigma_bps=4.0,
                specialist_signals={"xau_tech": 1.0},
                authorized={"xau_tech": True},
                cycle=cycle, decision=decision,
            )
        self.assertEqual(ctx.exception.code, "FUTURE_FIT_CUTOFF")

    def test_missing_settlement_can_be_completed(self):
        origin = int(datetime(2026, 12, 15, 10, 0, tzinfo=cc.TEHRAN_TZ).timestamp())
        with tempfile.TemporaryDirectory() as tmp:
            ledger = led.CandidateOutcomeLedger(Path(tmp) / "settle.db")
            try:
                cycle = CycleSnapshot.build(
                    "c-settle", {"x": "1"}, clock_basis="closed_bar",
                    calendar_version="v32-native-1",
                    information_cutoff_epoch=origin - 600,
                )
                decision = DecisionSpec(
                    "d-settle", "c-settle", 60, origin, origin + 3600, origin + 300
                )
                parity = compute_official_parity_toman(2400.0, 300000.0)
                ledger.record_cycle(cycle, origin - 600)
                ledger.record_decision(
                    decision,
                    origin_abshodeh_toman=400000.0,
                    origin_herat_toman=300000.0,
                    origin_xauusd=2400.0,
                    origin_parity_toman=parity,
                    origin_bubble_bps=10000.0 * math.log(400000.0 / parity),
                    tehran_session_id="s",
                    event_cluster_id="e",
                )
                missing = ledger.record_settlement("d-settle", candidates=())
                self.assertEqual(missing.settlement_status, "MISSING")
                target = decision.target_close_epoch
                candidates = [
                    led.ClosedBarCandidate(venue, target, price, target)
                    for venue, price in (
                        ("ABSHODEH", 400000.0),
                        ("HERAT", 300000.0),
                        ("XAU", 2400.0),
                    )
                ]
                repaired = ledger.record_settlement("d-settle", candidates=candidates)
                self.assertEqual(repaired.settlement_status, "EXACT")
            finally:
                ledger.close()


    # -- 3. 4A message mutation / bubble anchor / watchdog -----------------

    def _candidate_curve(self):
        return sim.ConditionalBubbleCurve(
            flat_p50_bps=float(self.candidate.desk_results["BUBBLE"].p50_bps),
            beta_up=-0.4,
            beta_down=-0.4,
        )

    def _run_4a_with_messages(self, messages, curve=None):
        ci = self.cycle_input
        return sim.run_4a_trajectory_cycle(
            cycle=ci.cycle,
            decisions=ci.decisions,
            origin=ci.origin,
            masks=ci.masks,
            curve=curve or self._candidate_curve(),
            innovations=ci.latent_innovations,
            messages=messages,
        )

    def _mutated_messages(self, venue: str, shift: float):
        messages = dict(self.candidate.desk_messages)
        for (desk, horizon), message in list(messages.items()):
            if desk != venue:
                continue
            quantiles = {
                key: float(value) + shift
                for key, value in message.quantiles_bps.items()
            }
            messages[(desk, horizon)] = dataclasses.replace(
                message, quantiles_bps=quantiles
            )
        return messages

    def test_xau_message_mutation_changes_4a_distribution(self):
        mutated = self._run_4a_with_messages(
            self._mutated_messages("XAU", 12.0)
        )
        baseline = self.candidate.result_4a.horizon_quantiles_bps
        diff = abs(
            mutated.horizon_quantiles_bps[240]["P50"] - baseline[240]["P50"]
        )
        self.assertGreater(diff, 1e-6)

    def test_herat_message_mutation_changes_4a_distribution(self):
        mutated = self._run_4a_with_messages(
            self._mutated_messages("HERAT", -9.0)
        )
        baseline = self.candidate.result_4a.horizon_quantiles_bps
        diff = abs(
            mutated.horizon_quantiles_bps[240]["P50"] - baseline[240]["P50"]
        )
        self.assertGreater(diff, 1e-6)

    def test_bubble_flat_anchor_changes_trajectory(self):
        ci = self.cycle_input
        low = self._run_4a_with_messages(
            self.candidate.desk_messages,
            curve=sim.ConditionalBubbleCurve(
                flat_p50_bps=0.0, beta_up=-0.4, beta_down=-0.4
            ),
        )
        high = self._run_4a_with_messages(
            self.candidate.desk_messages,
            curve=sim.ConditionalBubbleCurve(
                flat_p50_bps=20.0, beta_up=-0.4, beta_down=-0.4
            ),
        )
        self.assertNotEqual(
            low.horizon_quantiles_bps[240]["P50"],
            high.horizon_quantiles_bps[240]["P50"],
        )

    def test_watchdog_cannot_replace_factor_message(self):
        cycle = s3_cycle()
        decision = s3_decisions()[60]
        watchdog = mem.WatchdogEscalationEngine().evaluate(latency_ms=0.0)
        message = mem.build_watchdog_message(
            cycle=cycle,
            decision=decision,
            artifact_id="pod_v32.watchdog",
            decision_result=watchdog,
        )
        self.assertEqual(message.output_kind, "WATCHDOG")
        self.assertIsNone(message.quantiles_bps)
        with self.assertRaises(ContractViolation):
            validate_message_for_decision(
                message,
                decision,
                cycle,
                consumed_epoch=decision.origin_close_epoch,
                expected_target="xau_ret",
                require_numeric_capability=True,
            )

    def test_4a_output_cannot_predate_input_consumption(self):
        messages = self.candidate.desk_messages
        by_artifact = {msg.artifact_id: msg for msg in messages.values()}
        self.assertTrue(self.candidate.result_4a.consumption_records)
        for record in self.candidate.result_4a.consumption_records:
            message = by_artifact[record.artifact_id]
            self.assertGreaterEqual(
                record.consumed_epoch, message.first_readable_epoch
            )


    # -- 4. 4B factor-only committee invariants ----------------------------

    def _committee(self, result_4a, proposals):
        return arb.run_4b_committee(
            result_4a=result_4a,
            cycle=s3_cycle(),
            decisions=s3_decisions(),
            proposals=proposals,
            capabilities=s3_committee_caps(),
            verified_evidence_registry=s3_registry(),
        )

    def test_4b_preserves_existing_4a_factor_shift(self):
        result_4a = s3_run_4a()
        proposal = s3_proposal(shifts={"XAU": 10.0})
        result = self._committee(result_4a, (proposal,))
        base = result_4a.horizon_quantiles_bps[60]["P50"]
        final = result.final_quantiles_bps[60]["P50"]
        self.assertGreater(final, base)

    def test_4b_duplicate_evidence_has_zero_incremental_effect(self):
        result_4a = s3_run_4a()
        first = s3_proposal(proposal_id="p1", evidence=("ev-good",), shifts={"XAU": 5.0})
        second = s3_proposal(proposal_id="p2", evidence=("ev-good",), shifts={"XAU": 5.0})
        solo = self._committee(result_4a, (first,))
        duplicate = self._committee(result_4a, (first, second))
        self.assertEqual(
            [item.proposal_id for item in duplicate.rejected_proposals], ["p2"]
        )
        for horizon in (30, 60, 240):
            self.assertEqual(
                dict(solo.final_quantiles_bps[horizon]),
                dict(duplicate.final_quantiles_bps[horizon]),
            )

    def test_4b_cap_rechecked_after_calibration(self):
        result_4a = s3_run_4a()
        proposal = s3_proposal(shifts={"XAU": 500.0})
        result = self._committee(result_4a, (proposal,))
        for horizon, cap in arb.COLLECTIVE_CAPS_BPS.items():
            base = result_4a.horizon_quantiles_bps[horizon]["P50"]
            final = result.final_quantiles_bps[horizon]["P50"]
            self.assertLessEqual(abs(final - base), cap + 1e-6)

    def test_4b_replay_is_idempotent(self):
        result_4a = s3_run_4a()
        proposal = s3_proposal(shifts={"XAU": 7.0})
        first = self._committee(result_4a, (proposal,))
        second = self._committee(result_4a, (proposal,))
        for horizon in (30, 60, 240):
            self.assertEqual(
                dict(first.final_quantiles_bps[horizon]),
                dict(second.final_quantiles_bps[horizon]),
            )


    # -- 5. Wave-2 memory / calibration / TTM invariants -------------------

    def test_memory_recovery_rejects_duplicate_outcomes(self):
        cutoff = 1_000_000
        outcomes = []
        for index in range(24):
            target = cutoff - 5_000 - 100 * index
            outcomes.append(
                mem.PairedSettledOutcome(
                    outcome_id=("dup" if index in (0, 1) else f"mem-{index:03d}"),
                    channel="slow",
                    origin_close_epoch=target - 300,
                    target_close_epoch=target,
                    label_available_epoch=target + 40,
                    settlement_status="EXACT",
                    exact_eligible=True,
                    tehran_session_id=f"sess-{index:03d}",
                    event_cluster_id=f"cluster-{index:03d}",
                    candidate_loss=1.0,
                    control_loss=3.0,
                    raw_signal_bps=4.0,
                )
            )
        with self.assertRaises(ContractViolation) as ctx:
            mem.CanonicalMemoryEngine().evaluate(
                outcomes, cutoff_epoch=cutoff, channel="slow", strict=True
            )
        self.assertEqual(ctx.exception.code, "CONFLICTING_MEMORY_OUTCOME")

    def test_calibration_preserves_both_locked_tails(self):
        quantiles = {"P10": -12.0, "P25": -4.0, "P50": 1.0, "P75": 5.0, "P90": 14.0}
        calibration = self.artifacts.calibrator.calibrate(
            quantiles,
            fit=self.artifacts.calibrator_fit,
            horizon_minutes=60,
            venue_state="OPEN",
            regime="NEUTRAL",
            origin_epoch=self.cycle_input.decisions[60].origin_close_epoch,
        )
        ordered = [
            float(calibration.quantiles_bps[key])
            for key in ("P10", "P25", "P50", "P75", "P90")
        ]
        self.assertEqual(ordered, sorted(ordered))
        self.assertLess(ordered[0], ordered[-1])

    def _ttm_result(self, mode):
        config = ttm.TtmChallengerConfig(
            enabled=True,
            session_state=ttm.TTM_SESSION_INTRADAY,
            mode=mode,
            horizon_minutes=240,
            shift_240m_bps=30.0,
        )
        return ttm.run_ttm_four_cell_comparison(
            cycle=s3_cycle(),
            decisions=s3_decisions(),
            origin=s3_origin(),
            masks=s3_open_masks(),
            curve=s3_curve(),
            baseline_innovations=s3_innovations(),
            config=config,
        )

    def test_ttm_prefix_includes_committee_messages(self):
        for mode in (ttm.TTM_MODE_POST60_CONTINUATION, ttm.TTM_MODE_TERMINAL_STANDALONE):
            result = self._ttm_result(mode)
            self.assertTrue(result.prefix_frozen_b_vs_d)
            for horizon in (30, 60):
                self.assertEqual(
                    dict(result.cell_b.quantiles_bps[horizon]),
                    dict(result.cell_d.quantiles_bps[horizon]),
                )

    def test_ttm_cell_has_one_canonical_numerical_result(self):
        for mode in (ttm.TTM_MODE_POST60_CONTINUATION, ttm.TTM_MODE_TERMINAL_STANDALONE):
            result = self._ttm_result(mode)
            for cell in (result.cell_a, result.cell_b, result.cell_c, result.cell_d):
                if cell.committee is None:
                    continue
                for horizon in (30, 60, 240):
                    self.assertEqual(
                        dict(cell.committee.final_quantiles_bps[horizon]),
                        dict(cell.quantiles_bps[horizon]),
                    )

    # -- 6. Stage 5 holdout/support/gate invariants -----------------------

    def test_holdout_metadata_rejects_string_instead_of_array(self):
        payload = {
            "training_cutoff_epoch": 1,
            "holdout_start_epoch": 2,
            "used_train_origin_ids": "not-an-array",
            "used_train_session_ids": ["s"],
            "used_train_cluster_ids": ["c"],
            "used_selection_origin_ids": ["o"],
            "used_selection_session_ids": ["s"],
            "used_selection_cluster_ids": ["c"],
            "used_calibration_origin_ids": ["o"],
            "used_calibration_session_ids": ["s"],
            "used_calibration_cluster_ids": ["c"],
        }
        with self.assertRaises(ContractViolation) as ctx:
            release.HoldoutAuditMetadata.from_dict(payload)
        self.assertEqual(ctx.exception.code, "INVALID_EVIDENCE_BUNDLE")

    def test_each_horizon_requires_independent_support(self):
        support = release.evaluate_regime_slice_support(build_anchors())
        self.assertEqual(
            {entry.horizon_minutes for entry in support}, {30, 60, 240}
        )
        for entry in support:
            self.assertGreaterEqual(entry.session_count, 40)
            self.assertTrue(entry.meets_stage1_40)

    def test_gate_rejects_zero_active_calls(self):
        anchors = [
            dataclasses.replace(anchor, policy_active_call=False)
            for anchor in build_anchors()
        ]
        bundle = valid_bundle(
            candidate_anchors=tuple(anchors),
            comparator_anchors_by_name=comparators_for(anchors),
        )
        verdict = release.evaluate_release_gate(
            bundle, owner_approval=owner_approval_for(bundle)
        )
        self.assertFalse(verdict.passed)
        self.assertTrue(
            any("ZERO_ACTIVE_CALLS" in item for item in verdict.violations)
        )

    def test_release_thresholds_cannot_come_from_evidence(self):
        # Stricter evidence values never become the gate policy, and relaxed
        # evidence overrides fail closed with PREREGISTERED_POLICY_OVERRIDE_FORBIDDEN.
        strict_bundle = valid_bundle(
            min_abshodeh_mae_improvement_toman=10**9,
            min_energy_improvement_bps=10**9,
            max_abstention_rate=0.0,
        )
        verdict = release.evaluate_release_gate(
            strict_bundle, owner_approval=owner_approval_for(strict_bundle)
        )
        self.assertTrue(verdict.passed, verdict.violations)
        relaxed_bundle = valid_bundle(
            min_abshodeh_mae_improvement_toman=1.0,
            min_energy_improvement_bps=0.0001,
            max_abstention_rate=0.95,
        )
        relaxed_verdict = release.evaluate_release_gate(
            relaxed_bundle, owner_approval=owner_approval_for(relaxed_bundle)
        )
        self.assertFalse(relaxed_verdict.passed)
        self.assertIn(
            "PREREGISTERED_POLICY_OVERRIDE_FORBIDDEN", relaxed_verdict.violations
        )

    # -- 7. Real frozen V3.1 incumbent Route B cutback --------------------

    def test_real_incumbent_cutback_matches_frozen_execution(self):
        import core.market_intelligence.pod_orchestrator.brain_committee as brain_committee
        import core.market_intelligence.pod_orchestrator.eval_ledger as eval_ledger
        import core.market_intelligence.pod_orchestrator.master_brain as master_brain
        from tests.test_master_brain_4a import (
            ORIGIN_TOMAN,
            _bubble_synthesis,
            _desk_synthesis,
        )

        fixed_tick = 1797159600

        def digest(payload) -> str:
            return sha256(canonical_json(payload).encode("utf-8")).hexdigest()

        def frozen_incumbent_artifacts(db_path, requests):
            base = dict(iso._run_incumbent_profile(db_path, requests))
            with tempfile.TemporaryDirectory(prefix="v31-incumbent-") as tmp:
                snapshot = Path(tmp) / "v31_eval_ledger.sqlite3"
                shutil.copyfile(db_path, snapshot)
                store = eval_ledger.EvalLedgerStore(snapshot)
                store.init_schema()
                scoreboard = store.compute_scoreboard(as_of_epoch=fixed_tick)
                xau_syn = _desk_synthesis(
                    state_attr="xau_market_state",
                    branch_id="xau_desk_fused",
                    p50=18.0,
                )
                herat_syn = _desk_synthesis(
                    state_attr="herat_market_state",
                    branch_id="herat_desk_fused",
                    p50=12.0,
                )
                bubble_syn = _bubble_synthesis()
                synthesis = master_brain.synthesize_master_brain_4a(
                    xau_synthesis=xau_syn,
                    herat_synthesis=herat_syn,
                    bubble_synthesis=bubble_syn,
                    tick_epoch=fixed_tick,
                    layer1_snapshot={
                        "market_snapshot": {"origin_abshodeh_toman": ORIGIN_TOMAN}
                    },
                    ohlcv_db_path=None,
                    eval_ledger_db_path=snapshot,
                    priors={"mc_paths": 64},
                )
                committee_store = brain_committee.BrainCommitteeStore(
                    Path(tmp) / "v31_committee.sqlite3"
                )
                committee_store.init_schema()
            horizon_summary = {
                hz: {
                    "p10_bps": round(verdict.quant_branch.p10_bps, 8),
                    "p50_bps": round(verdict.quant_branch.p50_bps, 8),
                    "p90_bps": round(verdict.quant_branch.p90_bps, 8),
                    "prob_up": round(verdict.quant_branch.prob_up, 8),
                    "prob_range": round(verdict.quant_branch.prob_range, 8),
                    "prob_down": round(verdict.quant_branch.prob_down, 8),
                    "target_p50_toman": round(
                        float(verdict.target_p50_toman or 0.0), 4
                    ),
                }
                for hz, verdict in sorted(synthesis.horizons.items())
            }
            blind_sys = brain_committee._HAIKU_BLIND_SYSTEM_PROMPT
            luna_sys = brain_committee._LUNA_SYSTEM_PROMPT
            prompt_payload = {
                "class": type(synthesis).__name__,
                "horizons": len(horizon_summary),
                "blind_sha": digest(blind_sys),
                "luna_sha": digest(luna_sys),
                "requests": [request.get("request_id") for request in requests],
            }
            base["predictions"] = digest(
                {
                    "base": base["predictions"],
                    "v31_horizons": horizon_summary,
                }
            )
            base["prompts"] = digest(prompt_payload)
            base["feedback"] = digest(scoreboard)
            return base

        def v32_bypass_runner(db_path, requests):
            # Genuine V3.2 cutback profile: revoke all V3.2 capabilities via
            # resolve_capability_grant + baseline offline_pipeline + frozen V3.1
            # fallback execution on its own independent snapshot copy.
            grant = resolve_capability_grant(
                iso.V32_CAPABILITIES, declared_capabilities=()
            )
            self.assertEqual(len(grant.effective_permissions), 0)
            baseline_run = op.run_offline_cycle(
                self.cycle_input, artifacts=self.artifacts, mode="baseline"
            )
            self.assertFalse(baseline_run.result_4b.permission_applied)
            return frozen_incumbent_artifacts(db_path, requests)

        def leaky_profile(db_path, requests):
            artifacts = v32_bypass_runner(db_path, requests)
            # ``+0.5 bps`` injected leak in the bypass predictions.
            artifacts["predictions"] = digest({"leak_bps": 0.5})
            return artifacts

        parity = release.run_rollback_route_b_full_incumbent_fallback(
            incumbent_runner=frozen_incumbent_artifacts,
            bypass_runner=v32_bypass_runner,
        )
        self.assertTrue(parity.ok(), parity.violations)
        self.assertTrue(parity.bypass_ok)
        self.assertTrue(parity.prompt_parity)
        self.assertTrue(parity.feedback_parity)

        leak = release.run_rollback_route_b_full_incumbent_fallback(
            incumbent_runner=frozen_incumbent_artifacts,
            bypass_runner=leaky_profile,
        )
        self.assertFalse(leak.ok())
        self.assertIn("INCIDENT_BYPASS_PARITY_FAILED", leak.violations)


    # -- 8. Dedicated offline pipeline proofs -----------------------------

    def test_offline_pipeline_runs_full_chain_offers_to_settlement(self):
        ci = self.cycle_input
        candidates = []
        for decision in ci.decisions.values():
            for venue, price in (
                ("ABSHODEH", 400000.0),
                ("HERAT", 300000.0),
                ("XAU", 2400.0),
            ):
                candidates.append(
                    led.ClosedBarCandidate(
                        venue, decision.target_close_epoch, price,
                        decision.target_close_epoch,
                    )
                )
        with_settlement = dataclasses.replace(
            ci, settlement_candidates=tuple(candidates)
        )
        result = op.run_offline_cycle(
            with_settlement,
            artifacts=self.artifacts,
            mode="candidate",
            committee_capabilities=self.granted,
        )
        self.assertGreater(result.engine_a.event_count, 0)
        self.assertTrue(result.transitions)
        stage_names = {audit.stage_name for audit in result.connection_audits}
        self.assertEqual(
            stage_names,
            {"intake_relations_engines", "4a_trajectory", "4b_committee"},
        )
        self.assertGreater(result.ledger_consumption_count, 0)
        self.assertTrue(result.settlements)
        for record in result.settlements.values():
            self.assertEqual(record.settlement_status, "EXACT")

    def test_offline_pipeline_ablation_and_input_mutation_propagate(self):
        ablated = op.run_offline_ablation(
            self.cycle_input,
            artifacts=self.artifacts,
            desk="XAU",
            specialist_to_zero="xau_tech",
        )
        deltas = ablated["p50_delta_bps_by_horizon"]
        self.assertTrue(any(abs(value) > 1e-9 for value in deltas.values()))
        degraded_bars = tuple(
            dataclasses.replace(
                bar,
                open=3000.0 - index * 30.0,
                high=3000.0 - index * 30.0 + 8.0,
                low=3000.0 - index * 30.0 - 4.0,
                close=3000.0 - index * 30.0 + 6.0,
            )
            for index, bar in enumerate(self.cycle_input.xau_bars)
        )
        mutated = dataclasses.replace(self.cycle_input, xau_bars=degraded_bars)
        mutated_result = op.run_offline_cycle(
            mutated, artifacts=self.artifacts, mode="candidate",
            committee_capabilities=self.granted,
        )
        self.assertNotEqual(
            dict(self.candidate.final_quantiles_bps[60]),
            dict(mutated_result.final_quantiles_bps[60]),
        )

    def test_offline_pipeline_interruption_recovery_idempotent(self):
        with tempfile.TemporaryDirectory(prefix="offline-resume-") as tmp:
            checkpoint = Path(tmp) / "checkpoint.json"
            ledger_path = Path(tmp) / "ledger.db"
            with self.assertRaises(op.PipelineInterruptedError) as ctx:
                op.run_offline_cycle(
                    self.cycle_input,
                    artifacts=self.artifacts,
                    ledger_path=ledger_path,
                    mode="candidate",
                    committee_capabilities=self.granted,
                    checkpoint_path=checkpoint,
                    interrupt_after_stage="desks",
                )
            self.assertEqual(ctx.exception.stage, "desks")
            payload = json.loads(checkpoint.read_text(encoding="utf-8"))
            self.assertEqual(payload["stage_completed"], "desks")
            resumed = op.run_offline_cycle(
                self.cycle_input,
                artifacts=self.artifacts,
                ledger_path=ledger_path,
                mode="candidate",
                committee_capabilities=self.granted,
                checkpoint_path=checkpoint,
            )
            completed = json.loads(checkpoint.read_text(encoding="utf-8"))
            self.assertEqual(completed["stage_completed"], "COMPLETED")
            for horizon in (30, 60, 240):
                self.assertEqual(
                    dict(resumed.final_quantiles_bps[horizon]),
                    dict(self.candidate.final_quantiles_bps[horizon]),
                )

    def test_offline_pipeline_intake_filters_duplicates_and_revisions_before_engines(
        self,
    ):
        cutoff = self.cycle_input.cycle.information_cutoff_epoch
        deliveries = (
            _quote("e-keep", occurred=cutoff - 600, known=cutoff - 600, price=400000.0, side="BUY"),
            _quote("e-keep", occurred=cutoff - 600, known=cutoff - 500, price=400000.0, side="BUY", delivery="del-dup"),
            _quote("e-rev", occurred=cutoff - 400, known=cutoff - 400, price=401000.0, side="SELL"),
            _quote(
                "e-rev", occurred=cutoff - 300, known=cutoff - 300, price=401500.0,
                revision=2, delivery="del-rev2-cond", side="SELL", conditional=True,
            ),
            _quote("e-future", occurred=cutoff - 200, known=cutoff + 300, price=499999.0, side="BUY"),
            _quote("e-conf", occurred=cutoff - 350, known=cutoff - 350, price=400500.0, side="SELL"),
            _quote(
                "e-conf", occurred=cutoff - 350, known=cutoff - 340, price=499000.0,
                delivery="del-conflict", side="SELL",
            ),
        )
        filtered_input = dataclasses.replace(
            self.cycle_input,
            quote_deliveries=deliveries,
            abshodeh_matched_origin_ids=("e-keep",),
        )
        result = op.run_offline_cycle(
            filtered_input,
            artifacts=self.artifacts,
            mode="candidate",
            committee_capabilities=self.granted,
        )
        self.assertEqual(len(result.intake_snapshot.offers), 1)
        self.assertEqual(result.intake_snapshot.offers[0].event_id, "e-keep")
        self.assertEqual(len(result.transitions), 1)
        self.assertEqual(result.transitions[0].event_id, "e-keep")
        self.assertEqual(result.engine_a.event_count, 1)
        self.assertEqual(result.engine_b.event_count, 1)


    # -- 9. P2 hardening regressions --------------------------------------

    def test_p2_01_historical_tehran_dst_2021_07_05(self):
        epoch = int(datetime(2021, 7, 5, 9, 0, tzinfo=cc.TEHRAN_TZ).timestamp())
        expected = int(
            datetime(2021, 7, 5, 4, 30, tzinfo=cc.UTC_TZ).timestamp()
        )
        self.assertEqual(epoch, expected)
        post = int(datetime(2026, 7, 5, 9, 0, tzinfo=cc.TEHRAN_TZ).timestamp())
        post_utc = int(datetime(2026, 7, 5, 5, 30, tzinfo=cc.UTC_TZ).timestamp())
        self.assertEqual(post, post_utc)

    def test_p2_02_early_close_rejects_1440_and_24_0(self):
        jdate = cc.gregorian_to_jalali(2026, 12, 15)
        for bad in (1440, (24, 0), (12, 60)):
            with self.assertRaises(ValueError):
                cc.CalendarConfig(tehran_early_closes={jdate: bad})

    def test_p2_03_reopen_0900_separates_first_completed_5m_bar(self):
        open_0900 = int(
            datetime(2026, 12, 15, 9, 0, tzinfo=cc.TEHRAN_TZ).timestamp()
        )
        boundary = cc.boundary_bar_and_trade_status("TEHRAN", open_0900, True)
        self.assertTrue(boundary.is_session_open_boundary)
        self.assertTrue(boundary.venue_open_at_instant)
        self.assertFalse(boundary.first_completed_bar_available)
        self.assertFalse(boundary.last_valid_bar_ending_at_close)
        later = cc.boundary_bar_and_trade_status(
            "TEHRAN", open_0900 + 300, True
        )
        self.assertTrue(later.first_completed_bar_available)
        self.assertTrue(later.last_valid_bar_ending_at_close)
        window = cc.classify_venue_window("TEHRAN", open_0900 - 1800, 30)
        self.assertEqual(window.status, cc.STATUS_REOPEN_TRANSITION)
        self.assertFalse(window.open_leg_required)
        self.assertFalse(window.target_first_bar_completed)

    def test_p2_08_harness_rejects_expected_failure(self):
        from tests import v32_acceptance_harness as harness

        class _ExpectedFailure(unittest.TestCase):
            @unittest.expectedFailure
            def test_xfail(self):
                self.fail("expected")

        suite = unittest.TestLoader().loadTestsFromTestCase(_ExpectedFailure)
        with self.assertRaises(harness.HarnessFailure) as ctx:
            harness._run_named_suite(
                lambda: (suite, suite.countTestCases()), "xfail"
            )
        self.assertEqual(ctx.exception.code, "EXPECTED_FAILURE_FORBIDDEN")

    def test_p2_09_harness_rejects_omitted_or_duplicate_meta_check(self):
        from tests import v32_acceptance_harness as harness

        self.assertEqual(len(harness.REQUIRED_META_CHECK_IDS), 49)
        with self.assertRaises(harness.HarnessFailure) as missing:
            harness.run_fail_closed_meta_checks(checks=())
        self.assertEqual(missing.exception.code, "MISSING_REQUIRED_META_CHECK")
        with self.assertRaises(harness.HarnessFailure) as duplicate:
            harness.run_fail_closed_meta_checks(
                checks=(("dup", lambda: None), ("dup", lambda: None))
            )
        self.assertEqual(duplicate.exception.code, "DUPLICATE_META_CHECK_ID")

    def test_p2_11_ledger_blocks_production_path_even_with_flag(self):
        with self.assertRaises(led.LedgerRejection) as plain:
            led.CandidateOutcomeLedger(Path("/srv/trading-bot/v32_shadow.db"))
        self.assertEqual(plain.exception.code, "REFUSED_PRODUCTION_PATH")
        with self.assertRaises(led.LedgerRejection) as flagged:
            led.CandidateOutcomeLedger(
                Path("/srv/trading-bot/v32_shadow.db"),
                allow_production_path=True,
            )
        self.assertEqual(flagged.exception.code, "ALLOW_PRODUCTION_PATH_FORBIDDEN")
        with tempfile.TemporaryDirectory() as tmp:
            ok_path = (
                Path(tmp)
                / led.ISOLATED_SHADOW_SUBDIR
                / (led.ISOLATED_SHADOW_FILE_PREFIX + "ok.db")
            )
            store = led.CandidateOutcomeLedger(ok_path, isolated_shadow_root=tmp)
            store.close()
            with self.assertRaises(led.LedgerRejection) as bad_prefix:
                led.CandidateOutcomeLedger(
                    Path(tmp) / led.ISOLATED_SHADOW_SUBDIR / "wrong_prefix.db",
                    isolated_shadow_root=tmp,
                )
            self.assertEqual(bad_prefix.exception.code, "REFUSED_SHADOW_PATH")

