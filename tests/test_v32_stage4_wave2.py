"""Stage 4 tests for POD V3.2 wave-2 challengers.

Every fixture is synthetic and in-memory.  No live ``/srv`` store, incumbent
module, network provider, model training or feature flag is touched.
"""

from __future__ import annotations

from datetime import datetime
import math
import unittest

from core.market_intelligence.pod_v32 import sim_4a as sim
from core.market_intelligence.pod_v32 import arb_4b as arb
from core.market_intelligence.pod_v32 import wave2_leadlag as leadlag
from core.market_intelligence.pod_v32 import wave2_memory_cal as memory
from core.market_intelligence.pod_v32 import wave2_ttm as ttm
from core.market_intelligence.pod_v32.clock_calendar import TEHRAN_TZ
from core.market_intelligence.pod_v32.contracts import (
    AuthorityKey,
    ContractViolation,
    CycleSnapshot,
    DecisionSpec,
    PodMessage,
    resolve_capability_grant,
    validate_message_for_decision,
)

ORIGIN = int(datetime(2026, 12, 15, 10, 0, tzinfo=TEHRAN_TZ).timestamp())
HORIZONS = (30, 60, 240)
CYCLE_ID = "cycle-wave2"
Q = {"P10": -10.0, "P25": -4.0, "P50": 1.0, "P75": 6.0, "P90": 12.0}


def make_cycle(cycle_id: str = CYCLE_ID, cutoff: int | None = None) -> CycleSnapshot:
    return CycleSnapshot.build(
        cycle_id,
        {"xau": "rev-x4", "herat": "rev-h4", "bubble": "rev-b4"},
        clock_basis="closed_bar",
        calendar_version="v32-native-1",
        information_cutoff_epoch=ORIGIN - 600 if cutoff is None else cutoff,
    )


def make_decisions(cycle_id: str = CYCLE_ID) -> dict[int, DecisionSpec]:
    return {
        horizon: DecisionSpec(
            decision_id=f"dec-w2-{horizon}",
            cycle_id=cycle_id,
            horizon_minutes=horizon,
            origin_close_epoch=ORIGIN,
            target_close_epoch=ORIGIN + 60 * horizon,
            decision_deadline_epoch=ORIGIN + 300,
        )
        for horizon in HORIZONS
    }


def open_masks() -> sim.VenueStepMasks:
    all_open = (True,) * sim.STEPS_PER_TRAJECTORY
    return sim.VenueStepMasks(
        xau_open=all_open, herat_open=all_open, tehran_open=all_open
    )


def make_origin() -> sim.OriginPrices:
    return sim.OriginPrices(2400.0, 300000.0, 400000.0)


def make_curve() -> sim.ConditionalBubbleCurve:
    return sim.ConditionalBubbleCurve(
        flat_p50_bps=0.0, beta_up=-0.4, beta_down=-0.4
    )


def make_innovations(n_paths: int = 4) -> sim.LatentInnovations:
    grid = sim.SharedLatentGrid(CYCLE_ID, ORIGIN, n_paths, "wave2-tests")
    return sim.gaussian_fallback(
        grid, ((4.0, 0.0, 0.0), (0.0, 4.0, 0.0), (0.0, 0.0, 0.5))
    )


def make_config(**overrides) -> ttm.TtmChallengerConfig:
    values = dict(
        enabled=True,
        session_state=ttm.TTM_SESSION_INTRADAY,
        mode=ttm.TTM_MODE_POST60_CONTINUATION,
        horizon_minutes=240,
        shift_240m_bps=30.0,
    )
    values.update(overrides)
    return ttm.TtmChallengerConfig(**values)


def caps(*names: str):
    return resolve_capability_grant(names, declared_capabilities=names)


def points_return(
    return_bps: float,
    *,
    t_end: int = 48300,
    cutoff: int | None = None,
) -> leadlag.DualEndpointReturn:
    cutoff = t_end if cutoff is None else cutoff
    start_close = 100.0
    end_close = start_close * math.exp(return_bps / 10000.0)
    bars = [
        leadlag.AssetBarPoint(t_end - 300, t_end - 300, start_close),
        leadlag.AssetBarPoint(t_end, t_end, end_close),
    ]
    return leadlag.compute_dual_endpoint_return(
        bars, query_epoch=t_end, information_cutoff_epoch=cutoff
    )


def missing_return(reason: str) -> leadlag.DualEndpointReturn:
    return leadlag.DualEndpointReturn(
        return_bps=None,
        is_missing=True,
        missing_reason=reason,
        query_epoch=48300,
        t_end=48300,
        t_start=None,
        actual_elapsed_sec=None,
        lookback_sec=300,
        tol_sec=300,
        n_visible_bars=1,
    )


def codex_outage_fixture():
    usdt = [
        leadlag.AssetBarPoint(t, t, 100.0) for t in (0, 48600, 48900)
    ]
    herat = [
        leadlag.AssetBarPoint(0, 0, 100.0),
        leadlag.AssetBarPoint(48900, 48900, 101.0),
    ]
    usdt_return = leadlag.compute_dual_endpoint_return(
        usdt, query_epoch=48900, information_cutoff_epoch=48900
    )
    herat_return = leadlag.compute_dual_endpoint_return(
        herat, query_epoch=48900, information_cutoff_epoch=48900
    )
    return usdt_return, herat_return

class V32Stage4Wave2ChallengersTests(unittest.TestCase):
    """Adversarial Stage 4 challenger tests."""

    # ------------------------------------------------------------------
    # Dual-endpoint lead-lag and outage guard
    # ------------------------------------------------------------------

    def test_asset_bar_point_rejects_bool_and_bad_prices(self):
        with self.assertRaises(TypeError):
            leadlag.AssetBarPoint(True, 0, 100.0)
        with self.assertRaises(ValueError):
            leadlag.AssetBarPoint(0, -1, 100.0)
        for bad in (0.0, -1.0, float("nan"), float("inf"), True):
            with self.assertRaises(ValueError):
                leadlag.AssetBarPoint(0, 0, bad)
        self.assertEqual(leadlag.AssetBarPoint(5, 5, 3).close, 3.0)

    def test_dual_endpoint_return_latest_causal_bar(self):
        bars = [
            leadlag.AssetBarPoint(47700, 47700, 100.0),
            leadlag.AssetBarPoint(48000, 48000, 101.0),
            leadlag.AssetBarPoint(48300, 48300, 102.0),
        ]
        result = leadlag.compute_dual_endpoint_return(
            bars, query_epoch=48300, information_cutoff_epoch=48300
        )
        self.assertFalse(result.is_missing)
        self.assertEqual(result.t_end, 48300)
        self.assertEqual(result.t_start, 48000)
        self.assertEqual(result.actual_elapsed_sec, 300)
        self.assertAlmostEqual(
            result.return_bps, 10000.0 * math.log(102.0 / 101.0), places=9
        )

    def test_dual_endpoint_ignores_future_bars(self):
        bars = [
            leadlag.AssetBarPoint(48000, 48000, 100.0),
            leadlag.AssetBarPoint(48300, 49000, 200.0),
        ]
        result = leadlag.compute_dual_endpoint_return(
            bars, query_epoch=48300, information_cutoff_epoch=48300
        )
        self.assertTrue(result.is_missing)
        self.assertEqual(result.n_visible_bars, 1)
        self.assertEqual(result.missing_reason, leadlag.MISSING_START_ENDPOINT)
        future_only = leadlag.compute_dual_endpoint_return(
            [leadlag.AssetBarPoint(48300, 49000, 200.0)],
            query_epoch=48300,
            information_cutoff_epoch=48300,
        )
        self.assertEqual(future_only.missing_reason, leadlag.MISSING_END_ENDPOINT)
        self.assertEqual(future_only.n_visible_bars, 0)

    def test_dual_endpoint_missing_end_endpoint(self):
        result = leadlag.compute_dual_endpoint_return(
            [leadlag.AssetBarPoint(0, 0, 100.0)],
            query_epoch=48300,
            information_cutoff_epoch=48300,
        )
        self.assertEqual(result.missing_reason, leadlag.MISSING_STALE_END_ENDPOINT)
        self.assertTrue(result.is_missing)

    def test_dual_endpoint_missing_start_endpoint(self):
        result = leadlag.compute_dual_endpoint_return(
            [leadlag.AssetBarPoint(48000, 48000, 100.0)],
            query_epoch=48300,
            information_cutoff_epoch=48300,
        )
        self.assertEqual(result.missing_reason, leadlag.MISSING_START_ENDPOINT)

    def test_dual_endpoint_rejects_non_asset_bar_points(self):
        with self.assertRaises(TypeError):
            leadlag.compute_dual_endpoint_return(
                [(0, 0, 100.0)],
                query_epoch=0,
                information_cutoff_epoch=0,
            )

    def test_codex_48900_outage_masks_herat_and_catchup(self):
        usdt_return, herat_return = codex_outage_fixture()
        self.assertFalse(usdt_return.is_missing)
        self.assertEqual(usdt_return.return_bps, 0.0)
        self.assertTrue(herat_return.is_missing)
        self.assertIsNone(herat_return.return_bps)
        self.assertEqual(
            herat_return.missing_reason, leadlag.MISSING_STALE_START_ENDPOINT
        )
        self.assertEqual(herat_return.actual_elapsed_sec, 48900)
        catchup = leadlag.compute_catchup_usdt_minus_herat_5m(
            usdt_return, herat_return
        )
        self.assertTrue(catchup.is_missing)
        self.assertIsNone(catchup.catchup_bps)
        self.assertNotEqual(catchup.catchup_bps, -99.5)

    def test_catchup_requires_every_leg(self):
        usdt = points_return(20.0)
        herat = points_return(-5.0)
        abshodeh = missing_return(leadlag.MISSING_STALE_END_ENDPOINT)
        catchup = leadlag.compute_catchup_usdt_minus_herat_5m(
            usdt, herat, abshodeh
        )
        self.assertTrue(catchup.is_missing)
        self.assertIn(
            leadlag.MISSING_STALE_END_ENDPOINT, catchup.missing_reason
        )
        valid_spread = leadlag.compute_catchup_usdt_minus_herat_5m(usdt, herat)
        self.assertFalse(valid_spread.is_missing)
        self.assertAlmostEqual(valid_spread.catchup_bps, 20.0 - (-5.0), places=9)
        valid_parity = leadlag.compute_parity_catchup_5m(
            xau_return=points_return(10.0),
            herat_return=herat,
            abshodeh_return=points_return(3.0),
        )
        self.assertFalse(valid_parity.is_missing)
        self.assertAlmostEqual(valid_parity.catchup_bps, 10.0 - 5.0 - 3.0, places=9)

    def test_classify_gap_normal_and_mid_session_outage(self):
        normal = leadlag.classify_gap_event("HERAT_FX", 48600, 48900)
        self.assertEqual(normal.classification, leadlag.GAP_NORMAL)
        self.assertTrue(normal.eligible_for_reopen_jump)
        outage = leadlag.classify_gap_event("HERAT_FX", 48600, 50100)
        self.assertEqual(outage.classification, leadlag.GAP_MID_SESSION_OUTAGE)
        self.assertFalse(outage.eligible_for_reopen_jump)
        self.assertEqual(outage.gap_sec, 1500)

    def test_classify_gap_genuine_reopen_across_closed_session(self):
        event = leadlag.classify_gap_event("HERAT_FX", 0, 48900)
        self.assertEqual(event.classification, leadlag.GAP_GENUINE_REOPEN)
        self.assertTrue(event.eligible_for_reopen_jump)
        self.assertIsNone(event.prev_session_start_epoch)
        self.assertIsNotNone(event.curr_session_start_epoch)
        with self.assertRaises(ValueError):
            leadlag.classify_gap_event("HERAT_FX", 500, 400)

    def test_filter_reopen_jump_samples_excludes_outage_and_missing(self):
        outage = leadlag.classify_gap_event("HERAT_FX", 48600, 50100)
        reopen = leadlag.classify_gap_event("HERAT_FX", 0, 48900)
        samples = [
            leadlag.ReopenJumpSample("HERAT_FX", 48600, 50100, 12.0, outage),
            leadlag.ReopenJumpSample("HERAT_FX", 0, 48900, None, reopen),
            leadlag.ReopenJumpSample("HERAT_FX", 0, 48900, 7.5, reopen),
        ]
        selection = leadlag.filter_reopen_jump_samples(samples)
        self.assertEqual(len(selection.included), 1)
        self.assertEqual(selection.included[0].jump_bps, 7.5)
        self.assertEqual(len(selection.excluded), 2)
        reasons = {sample.exclusion_reason for sample in selection.excluded}
        self.assertIn(leadlag.GAP_MID_SESSION_OUTAGE, reasons)
        self.assertIn("MISSING_RETURN_DURING_OUTAGE", reasons)

    def test_leadlag_disabled_mode_preserves_h0(self):
        head = leadlag.UsdtHeratLeadLagHead(
            mode=leadlag.LEADLAG_MODE_DISABLED, capabilities=caps("center")
        )
        result = head.evaluate(
            usdt_return=points_return(40.0),
            herat_return=points_return(2.0),
            h0_center_bps=7.0,
        )
        self.assertFalse(result.enabled)
        self.assertEqual(result.delta_bps, 0.0)
        self.assertEqual(result.h0_center_bps, 7.0)
        self.assertTrue(result.baseline_preserved)
        self.assertFalse(result.predicts_abshodeh_return)

    def test_leadlag_missing_center_capability_disables_head(self):
        head = leadlag.UsdtHeratLeadLagHead(
            mode=leadlag.LEADLAG_MODE_REPLACEMENT, capabilities=caps()
        )
        result = head.evaluate(
            usdt_return=points_return(40.0), herat_return=points_return(1.0)
        )
        self.assertFalse(result.enabled)
        self.assertFalse(head.has_center)
        self.assertEqual(result.delta_bps, 0.0)

    def test_leadlag_trimmed_fusion_is_bounded_and_benchmarked(self):
        head = leadlag.UsdtHeratLeadLagHead(
            mode=leadlag.LEADLAG_MODE_TRIMMED_FUSION,
            capabilities=caps("center"),
            trim_bps=10.0,
            fusion_weight=0.5,
        )
        result = head.evaluate(
            usdt_return=points_return(100.0), herat_return=points_return(0.0)
        )
        self.assertTrue(result.enabled)
        self.assertEqual(result.delta_bps, 10.0)
        self.assertEqual(
            result.benchmark_bps[leadlag.LEADLAG_MODE_TRIMMED_FUSION], 10.0
        )
        self.assertAlmostEqual(
            result.benchmark_bps[leadlag.LEADLAG_MODE_REPLACEMENT], 100.0, places=6
        )
        self.assertEqual(result.benchmark_bps["H0"], 0.0)
        self.assertEqual(result.target, leadlag.LEADLAG_TARGET)

    def test_leadlag_missing_endpoint_zeroes_active_residual(self):
        head = leadlag.UsdtHeratLeadLagHead(
            mode=leadlag.LEADLAG_MODE_REPLACEMENT, capabilities=caps("center")
        )
        result = head.evaluate(
            usdt_return=points_return(40.0),
            herat_return=missing_return(leadlag.MISSING_STALE_START_ENDPOINT),
        )
        self.assertTrue(result.enabled)
        self.assertEqual(result.delta_bps, 0.0)
        self.assertTrue(result.baseline_preserved)
        self.assertEqual(
            result.missing_reason, leadlag.MISSING_STALE_START_ENDPOINT
        )

    def test_parity_catchup_head_active_and_disabled(self):
        head = leadlag.ParityCatchup5mHead(
            mode=leadlag.CATCHUP_MODE_ACTIVE, capabilities=caps("center")
        )
        with_xau = head.evaluate(
            usdt_return=points_return(20.0),
            xau_return=points_return(10.0),
            herat_return=points_return(5.0),
            abshodeh_return=points_return(2.0),
            b0_mr_center_bps=-1.5,
        )
        self.assertTrue(with_xau.enabled)
        self.assertAlmostEqual(with_xau.delta_bps, 13.0, places=9)
        without_xau = head.evaluate(
            usdt_return=points_return(20.0),
            herat_return=points_return(5.0),
            abshodeh_return=points_return(2.0),
            xau_closed=True,
            b0_mr_center_bps=-1.5,
        )
        self.assertAlmostEqual(without_xau.delta_bps, 3.0, places=9)
        # An open XAU venue with a *missing* XAU leg can never be filled with 0.0.
        open_without_xau = head.evaluate(
            usdt_return=points_return(20.0),
            herat_return=points_return(5.0),
            abshodeh_return=points_return(2.0),
        )
        self.assertEqual(open_without_xau.delta_bps, 0.0)
        self.assertTrue(open_without_xau.baseline_preserved)
        self.assertEqual(open_without_xau.missing_reason, leadlag.MISSING_XAU_LEG)
        self.assertEqual(with_xau.target, leadlag.CATCHUP_TARGET)
        self.assertEqual(with_xau.benchmark_bps["B0_mr"], -1.5)
        self.assertEqual(with_xau.benchmark_bps["B0_zero"], 0.0)
        disabled = leadlag.ParityCatchup5mHead(
            mode=leadlag.CATCHUP_MODE_DISABLED, capabilities=caps("center")
        ).evaluate(
            usdt_return=points_return(20.0),
            herat_return=points_return(5.0),
            abshodeh_return=points_return(2.0),
        )
        self.assertFalse(disabled.enabled)
        self.assertEqual(disabled.delta_bps, 0.0)

    def test_residual_shift_message_is_valid_stage0(self):
        cycle = make_cycle()
        decision = make_decisions()[60]
        message = leadlag.build_residual_shift_message(
            cycle=cycle,
            decision=decision,
            artifact_id="w2-leadlag-60",
            target=leadlag.LEADLAG_TARGET,
            variant=leadlag.LEADLAG_MODE_TRIMMED_FUSION,
            delta_bps=4.0,
            support=3,
        )
        self.assertIsInstance(message, PodMessage)
        self.assertEqual(message.output_kind, "RESIDUAL_SHIFT")
        self.assertFalse(message.predicts_abshodeh_return)
        record = validate_message_for_decision(
            message,
            decision,
            cycle,
            consumed_epoch=decision.origin_close_epoch + 60,
        )
        self.assertEqual(record.artifact_id, "w2-leadlag-60")
        with self.assertRaises(ContractViolation) as ctx:
            leadlag.build_residual_shift_message(
                cycle=cycle,
                decision=decision,
                artifact_id="bad",
                target="abshodeh_total",
                variant="bad",
                delta_bps=1.0,
            )
        self.assertEqual(ctx.exception.code, "TARGET_ASSERTION")

    def test_residual_shift_messages_carry_exact_and_distinct_delta(self):
        cycle = make_cycle()
        decision = make_decisions()[60]
        up = leadlag.build_residual_shift_message(
            cycle=cycle,
            decision=decision,
            artifact_id="w2-up",
            target=leadlag.LEADLAG_TARGET,
            variant="replacement",
            delta_bps=50.0,
            support=3,
        )
        down = leadlag.build_residual_shift_message(
            cycle=cycle,
            decision=decision,
            artifact_id="w2-down",
            target=leadlag.LEADLAG_TARGET,
            variant="replacement",
            delta_bps=-50.0,
            support=3,
        )
        self.assertEqual(up.delta_bps, 50.0)
        self.assertEqual(down.delta_bps, -50.0)
        self.assertNotEqual(up, down)

    def test_parity_catchup_rejects_unsynchronized_and_missing_xau(self):
        unsynchronized = leadlag.compute_parity_catchup_5m(
            xau_return=points_return(10.0, t_end=48600),
            herat_return=points_return(5.0),
            abshodeh_return=points_return(2.0),
        )
        self.assertTrue(unsynchronized.is_missing)
        self.assertEqual(
            unsynchronized.missing_reason, leadlag.UNSYNCHRONIZED_LEADLAG_ENDPOINTS
        )
        missing_xau = leadlag.compute_parity_catchup_5m(
            herat_return=points_return(5.0),
            abshodeh_return=points_return(2.0),
        )
        self.assertTrue(missing_xau.is_missing)
        self.assertEqual(missing_xau.missing_reason, leadlag.MISSING_XAU_LEG)
        head = leadlag.ParityCatchup5mHead(
            mode=leadlag.CATCHUP_MODE_ACTIVE, capabilities=caps("center")
        )
        # A missing USDT leg can never disable an otherwise valid parity catch-up.
        usdt_missing = head.evaluate(
            usdt_return=missing_return(leadlag.MISSING_END_ENDPOINT),
            xau_return=points_return(10.0),
            herat_return=points_return(5.0),
            abshodeh_return=points_return(2.0),
        )
        self.assertTrue(usdt_missing.enabled)
        self.assertAlmostEqual(usdt_missing.delta_bps, 13.0, places=9)

    def test_reopen_jump_filter_excludes_normal_and_closed_closed_gaps(self):
        normal = leadlag.classify_gap_event("HERAT_FX", 48600, 48900)
        self.assertEqual(normal.classification, leadlag.GAP_NORMAL)
        closed_closed = leadlag.classify_gap_event("HERAT_FX", 0, 300)
        self.assertFalse(closed_closed.eligible_for_reopen_jump)
        self.assertIsNone(closed_closed.prev_session_start_epoch)
        self.assertIsNone(closed_closed.curr_session_start_epoch)
        samples = [
            leadlag.ReopenJumpSample("HERAT_FX", 48600, 48900, 5.0, normal),
            leadlag.ReopenJumpSample("HERAT_FX", 0, 300, 5.0, closed_closed),
        ]
        selection = leadlag.filter_reopen_jump_samples(samples)
        self.assertEqual(selection.included, ())
        reasons = {sample.exclusion_reason for sample in selection.excluded}
        self.assertIn(leadlag.GAP_NORMAL, reasons)
        self.assertIn(leadlag.GAP_MID_SESSION_OUTAGE, reasons)

    # ------------------------------------------------------------------
    # Soft-shrinkage memory
    # ------------------------------------------------------------------

    def test_memory_rejects_unknown_channel_and_negative_epoch(self):
        with self.assertRaises(ValueError):
            memory.PairedSettledOutcome(
                "o1",
                "ultra",
                0,
                300,
                400,
                "EXACT",
                True,
                "s1",
                "c1",
                1.0,
                2.0,
                1.0,
            )
        with self.assertRaises(ValueError):
            memory.PairedSettledOutcome(
                "o1",
                "slow",
                -1,
                300,
                400,
                "EXACT",
                True,
                "s1",
                "c1",
                1.0,
                2.0,
                1.0,
            )

    def test_memory_zero_support_is_explicitly_disabled(self):
        engine = memory.CanonicalMemoryEngine(capabilities=caps("center"))
        decision = engine.evaluate([], cutoff_epoch=200000)
        self.assertFalse(decision.enabled)
        self.assertEqual(decision.reliability_weight, 0.0)
        self.assertEqual(decision.status, memory.STATUS_DISABLED_INSUFFICIENT)
        self.assertEqual(decision.n_pairs, 0)

    def test_memory_insufficient_sessions_disabled(self):
        engine = memory.CanonicalMemoryEngine(
            min_pairs=10, min_sessions=10, capabilities=caps("center")
        )
        rows = paired_rows(40, sessions=3)
        decision = engine.evaluate(rows, cutoff_epoch=200000)
        self.assertEqual(decision.status, memory.STATUS_DISABLED_INSUFFICIENT)
        self.assertEqual(decision.independent_sessions, 3)

    def test_memory_strict_mode_rejects_unsettled_or_future_rows(self):
        engine = memory.CanonicalMemoryEngine(
            min_pairs=1, min_sessions=1, capabilities=caps("center")
        )
        settled = paired_rows(2, sessions=2)
        pending = [
            memory.PairedSettledOutcome(
                "pending",
                "slow",
                0,
                300,
                400,
                "PENDING",
                False,
                "s9",
                "c9",
                1.0,
                2.0,
                1.0,
            )
        ]
        with self.assertRaises(ContractViolation) as ctx:
            engine.evaluate(settled + pending, cutoff_epoch=200000)
        self.assertEqual(ctx.exception.code, "UNSETTLED_OR_FUTURE_MEMORY_INPUT")
        future = [
            memory.PairedSettledOutcome(
                "future",
                "slow",
                0,
                300000,
                300100,
                "EXACT",
                True,
                "s9",
                "c9",
                1.0,
                2.0,
                1.0,
            )
        ]
        with self.assertRaises(ContractViolation) as ctx:
            engine.evaluate(future, cutoff_epoch=200000)
        self.assertEqual(ctx.exception.code, "UNSETTLED_OR_FUTURE_MEMORY_INPUT")
        tolerant = engine.evaluate(future, cutoff_epoch=200000, strict=False)
        self.assertEqual(tolerant.n_pairs, 0)

    def test_memory_counts_sessions_and_clusters_independently(self):
        engine = memory.CanonicalMemoryEngine(
            min_pairs=10, min_sessions=5, capabilities=caps("center")
        )
        rows = paired_rows(25, sessions=7, clusters=3)
        decision = engine.evaluate(rows, cutoff_epoch=200000)
        self.assertEqual(decision.n_pairs, 25)
        self.assertEqual(decision.independent_sessions, 7)
        self.assertEqual(decision.event_clusters, 3)
        self.assertTrue(decision.enabled)
        self.assertEqual(decision.status, memory.STATUS_ACTIVE)

    def test_memory_integrity_halt_not_bypassed_by_soft_floor(self):
        engine = memory.CanonicalMemoryEngine(
            min_pairs=5,
            min_sessions=2,
            soft_floor=0.15,
            data_integrity_halt=True,
            capabilities=caps("center"),
        )
        decision = engine.evaluate(
            paired_rows(40, sessions=10, lift=9.0), cutoff_epoch=200000
        )
        self.assertEqual(decision.status, memory.STATUS_HALTED_INTEGRITY)
        self.assertEqual(decision.reliability_weight, 0.0)
        self.assertFalse(decision.enabled)

    def test_memory_policy_halt_and_missing_capability(self):
        policy = memory.CanonicalMemoryEngine(
            min_pairs=5,
            min_sessions=2,
            soft_floor=0.15,
            policy_halt=True,
            capabilities=caps("center"),
        )
        self.assertEqual(
            policy.evaluate(paired_rows(40, sessions=10), cutoff_epoch=200000).status,
            memory.STATUS_HALTED_POLICY,
        )
        no_cap = memory.CanonicalMemoryEngine(
            min_pairs=5, min_sessions=2, soft_floor=0.15, capabilities=caps()
        )
        decision = no_cap.evaluate(paired_rows(40, sessions=10), cutoff_epoch=200000)
        self.assertEqual(decision.status, memory.STATUS_DISABLED)
        self.assertEqual(decision.reliability_weight, 0.0)

    def test_memory_degrade_pauses_and_never_recovers_on_pre_pause_rows(self):
        engine = memory.CanonicalMemoryEngine(
            min_pairs=5,
            min_sessions=2,
            degrade_threshold=0.0,
            recovery_min_pairs=3,
            capabilities=caps("center"),
        )
        degraded = engine.evaluate(
            paired_rows(20, sessions=5, lift=-1.0, start=90000),
            cutoff_epoch=100000,
        )
        self.assertEqual(degraded.status, memory.STATUS_PAUSED)
        self.assertTrue(degraded.entered_pause)
        self.assertEqual(degraded.paused_at_epoch, 100000)
        self.assertEqual(engine.paused_at_epoch, 100000)
        pre_pause = engine.evaluate(
            paired_rows(20, sessions=5, lift=5.0, start=90000),
            cutoff_epoch=100100,
        )
        self.assertEqual(pre_pause.status, memory.STATUS_PAUSED)
        self.assertEqual(pre_pause.recovery_pairs, 0)
        post_pause = paired_rows(4, sessions=2, lift=3.0, start=100000)
        recovered = engine.evaluate(
            paired_rows(20, sessions=5, lift=-1.0, start=90000) + post_pause,
            cutoff_epoch=300000,
        )
        self.assertEqual(recovered.status, memory.STATUS_ACTIVE_RECOVERED)
        self.assertGreaterEqual(recovered.recovery_pairs, 3)
        self.assertGreater(recovered.reliability_weight, 0.0)

    def test_memory_mean_lift_and_signal_are_paired_means(self):
        engine = memory.CanonicalMemoryEngine(
            min_pairs=2, min_sessions=1, capabilities=caps("center")
        )
        rows = [
            memory.PairedSettledOutcome(
                "a", "slow", 0, 300, 400, "EXACT", True, "s1", "c1", 8.0, 10.0, 2.0
            ),
            memory.PairedSettledOutcome(
                "b", "slow", 0, 300, 400, "EXACT", True, "s2", "c2", 6.0, 10.0, 4.0
            ),
        ]
        decision = engine.evaluate(rows, cutoff_epoch=200000)
        self.assertAlmostEqual(decision.mean_lift, 3.0, places=12)
        self.assertAlmostEqual(decision.mean_raw_signal_bps, 3.0, places=12)

    # ------------------------------------------------------------------
    # Staged session-gated calibration
    # ------------------------------------------------------------------

    def test_calibration_embargo_below_86400_rejected(self):
        calibrator = memory.StagedSessionCalibrator(capabilities=caps("scale"))
        rows = calibration_rows(5, sessions=5)
        with self.assertRaises(ContractViolation) as ctx:
            calibrator.fit(rows, fit_cutoff_epoch=500000, embargo_seconds=86399)
        self.assertEqual(ctx.exception.code, "EMBARGO_TOO_SHORT")
        fit = calibrator.fit(rows, fit_cutoff_epoch=500000, embargo_seconds=86400)
        self.assertEqual(fit.embargo_seconds, 86400)

    def test_calibration_fit_excludes_rows_beyond_embargo_cutoff(self):
        calibrator = memory.StagedSessionCalibrator(capabilities=caps("scale"))
        cutoff = 500000
        rows = [
            memory.CalibrationRow(
                "inside", 30, "OPEN", "CALM", "s1", cutoff - 90000,
                cutoff - 90000, 0.0, 5.0
            ),
            memory.CalibrationRow(
                "too_new", 30, "OPEN", "CALM", "s2", cutoff - 1000,
                cutoff - 1000, 0.0, 500.0
            ),
        ]
        fit = calibrator.fit(rows, fit_cutoff_epoch=cutoff)
        self.assertEqual(fit.n_rows, 1)
        self.assertEqual(fit.n_sessions, 1)

    def test_calibration_stage0_identity_even_with_many_bars(self):
        calibrator = memory.StagedSessionCalibrator(capabilities=caps("scale"))
        rows = calibration_rows(34, sessions=15)
        self.assertGreater(len(rows), 500)
        fit = calibrator.fit(rows, fit_cutoff_epoch=500000)
        result = calibrator.calibrate(
            Q, fit=fit, horizon_minutes=30, venue_state="OPEN", regime="CALM"
        )
        self.assertEqual(result.stage, memory.CALIBRATION_STAGE_0)
        self.assertEqual(result.session_count, 15)
        for key, value in Q.items():
            self.assertEqual(result.quantiles_bps[key], value)

    def test_calibration_stage1_scale_ge_one_and_p50_preserved(self):
        calibrator = memory.StagedSessionCalibrator(capabilities=caps("scale"))
        rows = calibration_rows(2, sessions=50)
        fit = calibrator.fit(rows, fit_cutoff_epoch=500000)
        result = calibrator.calibrate(
            Q, fit=fit, horizon_minutes=30, venue_state="OPEN", regime="CALM"
        )
        self.assertEqual(result.stage, memory.CALIBRATION_STAGE_1)
        self.assertEqual(result.session_count, 50)
        self.assertGreaterEqual(result.scale, 1.0)
        self.assertEqual(result.quantiles_bps["P50"], Q["P50"])
        self.assertGreater(
            result.quantiles_bps["P90"] - result.quantiles_bps["P10"],
            Q["P90"] - Q["P10"],
        )
        values = [result.quantiles_bps[key] for key in ("P10", "P25", "P50", "P75", "P90")]
        self.assertEqual(values, sorted(values))

    def test_calibration_stage2_regime_conditional_ordered(self):
        calibrator = memory.StagedSessionCalibrator(capabilities=caps("scale"))
        rows = calibration_rows(1, sessions=130, varying=True)
        fit = calibrator.fit(rows, fit_cutoff_epoch=500000)
        stage1_rows = calibration_rows(2, sessions=50)
        stage1_fit = calibrator.fit(stage1_rows, fit_cutoff_epoch=500000)
        stage2 = calibrator.calibrate(
            Q, fit=fit, horizon_minutes=30, venue_state="OPEN", regime="CALM"
        )
        stage1 = calibrator.calibrate(
            Q, fit=stage1_fit, horizon_minutes=30, venue_state="OPEN", regime="CALM"
        )
        self.assertEqual(stage2.stage, memory.CALIBRATION_STAGE_2)
        self.assertEqual(stage2.session_count, 130)
        self.assertNotEqual(dict(stage2.quantiles_bps), dict(stage1.quantiles_bps))
        self.assertEqual(stage2.quantiles_bps["P50"], Q["P50"])
        values = [stage2.quantiles_bps[key] for key in ("P10", "P25", "P50", "P75", "P90")]
        self.assertEqual(values, sorted(values))

    def test_calibration_disabled_or_missing_permission_is_identity(self):
        rows = calibration_rows(2, sessions=130, varying=True)
        for calibrator in (
            memory.StagedSessionCalibrator(enabled=False, capabilities=caps("scale")),
            memory.StagedSessionCalibrator(capabilities=caps("center")),
        ):
            fit = calibrator.fit(rows, fit_cutoff_epoch=500000)
            result = calibrator.calibrate(
                Q, fit=fit, horizon_minutes=30, venue_state="OPEN", regime="CALM"
            )
            self.assertEqual(result.stage, memory.CALIBRATION_STAGE_DISABLED)
            self.assertFalse(result.enabled)
            for key, value in Q.items():
                self.assertEqual(result.quantiles_bps[key], value)

    # ------------------------------------------------------------------
    # Regime dispersion context and watchdog escalation
    # ------------------------------------------------------------------

    def test_regime_dispersion_context_is_pure_context(self):
        rows = calibration_rows(2, sessions=6, varying=True)
        context = memory.RegimeDispersionContext.from_rows(rows, regime="CALM")
        self.assertEqual(context.output_kind, "CONTEXT")
        self.assertFalse(context.predicts_abshodeh_return)
        self.assertEqual(context.center_shift_bps, 0.0)
        self.assertEqual(context.n_rows, len(rows))
        self.assertGreaterEqual(context.dispersion_bps, 0.0)
        with self.assertRaises(ContractViolation) as ctx:
            memory.RegimeDispersionContext(
                regime="CALM",
                n_rows=1,
                n_sessions=1,
                dispersion_bps=1.0,
                iqr_bps=1.0,
                entropy=0.5,
                center_shift_bps=3.0,
            )
        self.assertEqual(ctx.exception.code, "CONTEXT_NUMERIC_SHIFT_FORBIDDEN")
        cycle = make_cycle()
        decision = make_decisions()[60]
        message = memory.build_context_message(
            cycle=cycle,
            decision=decision,
            artifact_id="w2-context",
            context=context,
        )
        self.assertEqual(message.output_kind, "CONTEXT")
        self.assertFalse(message.predicts_abshodeh_return)
        validate_message_for_decision(
            message, decision, cycle, consumed_epoch=decision.origin_close_epoch + 60
        )

    def test_watchdog_passive_alert_never_changes_quantiles(self):
        engine = memory.WatchdogEscalationEngine()
        decision = engine.evaluate(passive_family_divergence_bps=100.0)
        self.assertEqual(decision.state, memory.WATCHDOG_ALERT_PASSIVE)
        self.assertTrue(decision.passive_alert)
        self.assertTrue(decision.escalate_review)
        self.assertFalse(decision.halt_trading)
        self.assertEqual(decision.numeric_shift_bps, 0.0)
        self.assertEqual(dict(engine.apply_to_quantiles(Q)), dict(Q))
        self.assertEqual(engine.family_members, ("p2_shadow", "price_anchor"))

    def test_watchdog_integrity_halt_and_escalation_precedence(self):
        engine = memory.WatchdogEscalationEngine()
        halt = engine.evaluate(nonfinite_inputs=True, latency_ms=9999.0)
        self.assertEqual(halt.state, memory.WATCHDOG_HALT_INTEGRITY)
        self.assertTrue(halt.halt_trading)
        self.assertTrue(halt.escalate_review)
        drift = engine.evaluate(settlement_clock_drift_sec=120.0)
        self.assertEqual(drift.state, memory.WATCHDOG_HALT_INTEGRITY)
        stale = engine.evaluate(stale_feed_sec=1000.0)
        self.assertEqual(stale.state, memory.WATCHDOG_HALT_INTEGRITY)
        latency = engine.evaluate(latency_ms=500.0)
        self.assertEqual(latency.state, memory.WATCHDOG_ESCALATE_REVIEW)
        self.assertFalse(latency.halt_trading)
        ok = engine.evaluate()
        self.assertEqual(ok.state, memory.WATCHDOG_OK)
        self.assertEqual(ok.alerts, ())

    def test_watchdog_numeric_shift_forbidden(self):
        with self.assertRaises(ContractViolation) as ctx:
            memory.WatchdogDecision(
                state=memory.WATCHDOG_OK,
                halt_trading=False,
                escalate_review=False,
                passive_alert=False,
                alerts=(),
                numeric_shift_bps=5.0,
            )
        self.assertEqual(ctx.exception.code, "WATCHDOG_NUMERIC_SHIFT_FORBIDDEN")
        engine = memory.WatchdogEscalationEngine()
        decision = engine.evaluate()
        with self.assertRaises(ContractViolation) as ctx:
            engine.attach_numeric_shift(decision, 1.0)
        self.assertEqual(ctx.exception.code, "WATCHDOG_NUMERIC_SHIFT_FORBIDDEN")
        cycle = make_cycle()
        spec = make_decisions()[60]
        message = memory.build_watchdog_message(
            cycle=cycle,
            decision=spec,
            artifact_id="w2-watchdog",
            decision_result=decision,
        )
        self.assertEqual(message.output_kind, "WATCHDOG")
        self.assertFalse(message.predicts_abshodeh_return)
        validate_message_for_decision(
            message, spec, cycle, consumed_epoch=spec.origin_close_epoch + 60
        )

    def test_watchdog_disabled_is_exact_ok_pass_through(self):
        engine = memory.WatchdogEscalationEngine(enabled=False)
        decision = engine.evaluate(
            nonfinite_inputs=True,
            latency_ms=9999.0,
            passive_family_divergence_bps=999.0,
        )
        self.assertEqual(decision.state, memory.WATCHDOG_OK)
        self.assertFalse(decision.halt_trading)
        self.assertFalse(decision.escalate_review)
        self.assertFalse(decision.passive_alert)
        self.assertEqual(decision.alerts, ())

    # ------------------------------------------------------------------
    # granite_ttm 240m challenger and 12-step prefix freeze
    # ------------------------------------------------------------------

    def test_ttm_config_rejects_short_horizon_and_nested_legacy(self):
        for bad in (
            make_config(horizon_minutes=30),
            make_config(horizon_minutes=60),
            make_config(horizon_30m_bps=1.0),
            make_config(horizon_60m_bps=-1.0),
            make_config(nested_legacy_ttm_active=True),
        ):
            with self.assertRaises(ContractViolation) as ctx:
                ttm.validate_ttm_request(bad)
            self.assertEqual(ctx.exception.code, "TTM_FORBIDDEN_SHORT_HORIZON")
        ttm.validate_ttm_request(make_config())

    def test_ttm_config_rejects_early_parameter_mutation(self):
        for bad in (
            make_config(early_scale_delta=0.1),
            make_config(early_policy_override="aggressive"),
            make_config(early_committee_shift_bps=2.0),
        ):
            with self.assertRaises(ContractViolation) as ctx:
                ttm.validate_ttm_request(bad)
            self.assertEqual(ctx.exception.code, "TTM_EARLY_PARAMETER_MUTATION")

    def test_post60_continuation_keeps_prefix_bit_for_bit(self):
        base = make_innovations(4)
        config = make_config()
        shifted = ttm.build_post60_continuation_innovations(
            base, config=config, masks=open_masks()
        )
        for path in range(base.n_paths):
            self.assertEqual(
                shifted.eps_b_bps[path][: ttm.TTM_FROZEN_PREFIX_STEPS],
                base.eps_b_bps[path][: ttm.TTM_FROZEN_PREFIX_STEPS],
            )
            self.assertEqual(shifted.r_x_bps[path], base.r_x_bps[path])
            self.assertEqual(shifted.r_h_bps[path], base.r_h_bps[path])
            self.assertNotEqual(
                shifted.eps_b_bps[path][12], base.eps_b_bps[path][12]
            )
            total = math.fsum(shifted.eps_b_bps[path][12:]) - math.fsum(
                base.eps_b_bps[path][12:]
            )
            self.assertAlmostEqual(total, 30.0, places=9)

    def test_post60_continuation_disabled_or_overnight_is_baseline(self):
        base = make_innovations(3)
        for config in (
            make_config(enabled=False),
            make_config(session_state=ttm.TTM_SESSION_OVERNIGHT),
        ):
            shifted = ttm.build_post60_continuation_innovations(
                base, config=config, masks=open_masks()
            )
            self.assertIs(shifted, base)
            self.assertEqual(shifted.eps_b_bps, base.eps_b_bps)

    def test_post60_continuation_closed_continuation_is_zero(self):
        base = make_innovations(2)
        all_open = (True,) * sim.STEPS_PER_TRAJECTORY
        closed_tehran = (True,) * 12 + (False,) * 36
        masks = sim.VenueStepMasks(
            xau_open=all_open, herat_open=all_open, tehran_open=closed_tehran
        )
        shifted = ttm.build_post60_continuation_innovations(
            base, config=make_config(), masks=masks
        )
        self.assertEqual(shifted.eps_b_bps, base.eps_b_bps)

    def test_p2_12_terminal_standalone_distinct_from_post60_continuation(self):
        base = make_innovations(3)
        continuation = ttm.build_post60_continuation_innovations(
            base,
            config=make_config(mode=ttm.TTM_MODE_POST60_CONTINUATION),
            masks=open_masks(),
        )
        terminal = ttm.build_post60_continuation_innovations(
            base,
            config=make_config(mode=ttm.TTM_MODE_TERMINAL_STANDALONE),
            masks=open_masks(),
        )
        terminal_step = ttm.STEPS_PER_TRAJECTORY - 1
        for path in range(base.n_paths):
            for shifted in (continuation, terminal):
                self.assertEqual(
                    shifted.eps_b_bps[path][: ttm.TTM_FROZEN_PREFIX_STEPS],
                    base.eps_b_bps[path][: ttm.TTM_FROZEN_PREFIX_STEPS],
                )
            # continuation shifts intermediate steps; terminal leaves 0..46 frozen
            self.assertNotEqual(
                continuation.eps_b_bps[path][12], base.eps_b_bps[path][12]
            )
            self.assertEqual(
                terminal.eps_b_bps[path][:terminal_step],
                base.eps_b_bps[path][:terminal_step],
            )
            self.assertAlmostEqual(
                terminal.eps_b_bps[path][terminal_step],
                base.eps_b_bps[path][terminal_step] + 30.0,
                places=9,
            )
            self.assertNotEqual(
                continuation.eps_b_bps[path][terminal_step],
                terminal.eps_b_bps[path][terminal_step],
            )
        self.assertEqual(
            continuation.provenance["ttm_open_continuation_steps"],
            ttm.STEPS_PER_TRAJECTORY - ttm.TTM_FROZEN_PREFIX_STEPS,
        )
        self.assertEqual(
            terminal.provenance["ttm_open_continuation_steps"], 1
        )
        for mode in (
            ttm.TTM_MODE_POST60_CONTINUATION,
            ttm.TTM_MODE_TERMINAL_STANDALONE,
        ):
            result = ttm.run_ttm_four_cell_comparison(
                cycle=make_cycle(),
                decisions=make_decisions(),
                origin=make_origin(),
                masks=open_masks(),
                curve=make_curve(),
                baseline_innovations=make_innovations(3),
                config=make_config(mode=mode),
            )
            self.assertTrue(result.prefix_frozen_a_vs_c)
            self.assertTrue(result.prefix_frozen_b_vs_d)
            for horizon in (30, 60):
                self.assertEqual(
                    dict(result.cell_b.quantiles_bps[horizon]),
                    dict(result.cell_d.quantiles_bps[horizon]),
                )

    def test_assert_ttm_prefix_frozen_catches_naive_backward_spread(self):
        base = make_innovations(3)
        baseline = ttm.simulate_ttm_continuation(
            origin=make_origin(),
            masks=open_masks(),
            curve=make_curve(),
            baseline_innovations=base,
            config=make_config(enabled=False),
            cycle_id="ttm-baseline",
        )
        spread = ttm.apply_naive_backward_spread(base, 48.0)
        candidate = sim.simulate_trajectory_ensemble(
            make_origin(), open_masks(), make_curve(), spread, cycle_id="ttm-spread"
        )
        # The deliberately wrong spread yields +6 at 30m and +12 at 60m.
        self.assertAlmostEqual(
            candidate.cumulative_bubble_bps[0][5]
            - baseline.cumulative_bubble_bps[0][5],
            6.0,
            places=9,
        )
        self.assertAlmostEqual(
            candidate.cumulative_bubble_bps[0][11]
            - baseline.cumulative_bubble_bps[0][11],
            12.0,
            places=9,
        )
        with self.assertRaises(ContractViolation) as ctx:
            ttm.assert_ttm_prefix_frozen(baseline, candidate)
        self.assertEqual(ctx.exception.code, ttm.PREFIX_FORBIDDEN_REASON)

    def test_four_cell_intraday_moves_240m_only(self):
        result = ttm.run_ttm_four_cell_comparison(
            cycle=make_cycle(),
            decisions=make_decisions(),
            origin=make_origin(),
            masks=open_masks(),
            curve=make_curve(),
            baseline_innovations=make_innovations(4),
            config=make_config(),
        )
        self.assertTrue(result.prefix_frozen_a_vs_c)
        self.assertTrue(result.prefix_frozen_b_vs_d)
        self.assertFalse(result.overnight_exact)
        for horizon in (30, 60):
            self.assertEqual(
                dict(result.cell_a.quantiles_bps[horizon]),
                dict(result.cell_c.quantiles_bps[horizon]),
            )
        delta = (
            result.cell_c.quantiles_bps[240]["P50"]
            - result.cell_a.quantiles_bps[240]["P50"]
        )
        self.assertAlmostEqual(delta, 30.0, places=6)
        self.assertEqual(result.cell("a").name, "A")

    def test_four_cell_overnight_a_equals_c_and_b_equals_d(self):
        result = ttm.run_ttm_four_cell_comparison(
            cycle=make_cycle(),
            decisions=make_decisions(),
            origin=make_origin(),
            masks=open_masks(),
            curve=make_curve(),
            baseline_innovations=make_innovations(4),
            config=make_config(session_state=ttm.TTM_SESSION_OVERNIGHT),
        )
        self.assertTrue(result.overnight_exact)
        ttm.assert_ensembles_identical(result.cell_a.ensemble, result.cell_c.ensemble)
        ttm.assert_ensembles_identical(result.cell_b.ensemble, result.cell_d.ensemble)
        for field in ("eps_b_bps", "delta_b_bps", "cumulative_r_a_bps", "a_direct_toman"):
            self.assertEqual(
                getattr(result.cell_a.ensemble, field),
                getattr(result.cell_c.ensemble, field),
            )
            self.assertEqual(
                getattr(result.cell_b.ensemble, field),
                getattr(result.cell_d.ensemble, field),
            )
        for horizon in HORIZONS:
            self.assertEqual(
                dict(result.cell_a.quantiles_bps[horizon]),
                dict(result.cell_c.quantiles_bps[horizon]),
            )

    def test_four_cell_4b_preserves_prefix_b_vs_d(self):
        proposal = arb.FactorShiftProposal(
            proposal_id="w2-4b",
            cycle_id=CYCLE_ID,
            decision_id="dec-w2-30",
            emitted_epoch=ORIGIN,
            consumed_epoch=ORIGIN,
            target_factor="XAU",
            factor_shifts_bps={"XAU": 8.0},
            incremental_evidence_ids=("ev-w2",),
        )
        result = ttm.run_ttm_four_cell_comparison(
            cycle=make_cycle(),
            decisions=make_decisions(),
            origin=make_origin(),
            masks=open_masks(),
            curve=make_curve(),
            baseline_innovations=make_innovations(4),
            config=make_config(),
            capabilities=caps("committee_exposure", "center"),
            verified_evidence_registry={"ev-w2": ORIGIN - 1000},
            proposals=[proposal],
        )
        self.assertTrue(result.prefix_frozen_b_vs_d)
        for horizon in (30, 60):
            self.assertEqual(
                dict(result.cell_b.quantiles_bps[horizon]),
                dict(result.cell_d.quantiles_bps[horizon]),
            )
        self.assertIsNotNone(result.cell_b.committee)
        self.assertTrue(result.cell_b.committee.permission_applied)
        self.assertNotEqual(
            result.cell_b.quantiles_bps[240]["P50"],
            result.cell_a.quantiles_bps[240]["P50"],
        )
        self.assertAlmostEqual(
            result.cell_d.quantiles_bps[240]["P50"]
            - result.cell_b.quantiles_bps[240]["P50"],
            30.0,
            places=6,
        )

    def test_simulate_ttm_continuation_is_validated(self):
        ensemble = ttm.simulate_ttm_continuation(
            origin=make_origin(),
            masks=open_masks(),
            curve=make_curve(),
            baseline_innovations=make_innovations(3),
            config=make_config(),
            cycle_id="ttm-validated",
        )
        sim.validate_trajectory_ensemble(ensemble)
        self.assertEqual(ensemble.n_steps, 48)

    def test_incremental_lift_computes_paired_deltas(self):
        candidate = [
            ttm.HorizonScoreSample("s1", 8.0, 6.0, 0.9, 4.0),
            ttm.HorizonScoreSample("s2", 10.0, 10.0, 1.1, 6.0),
        ]
        control = [
            ttm.HorizonScoreSample("s1", 10.0, 6.0, 1.2, 5.0),
            ttm.HorizonScoreSample("s2", 10.0, 12.0, 1.3, 5.0),
        ]
        result = ttm.evaluate_challenger_incremental_lift(candidate, control)
        self.assertEqual(result.n_pairs, 2)
        self.assertEqual(result.baseline, ttm.MATCHED_LIFT_BASELINE)
        self.assertAlmostEqual(result.toman_mae_delta, -1.0, places=12)
        self.assertAlmostEqual(result.bps_mae_delta, -1.0, places=12)
        self.assertAlmostEqual(result.energy_score_delta, -0.25, places=12)
        self.assertAlmostEqual(result.winkler_delta, 0.0, places=12)

    def test_incremental_lift_rejects_unpaired_and_legacy_benchmark(self):
        candidate = [ttm.HorizonScoreSample("s1", 8.0, 6.0, 0.9, 4.0)]
        with self.assertRaises(ContractViolation) as ctx:
            ttm.evaluate_challenger_incremental_lift(candidate, None)
        self.assertEqual(ctx.exception.code, "INVALID_LIFT_BENCHMARK")
        with self.assertRaises(ContractViolation) as ctx:
            ttm.evaluate_challenger_incremental_lift(
                candidate, [ttm.HorizonScoreSample("s2", 8.0, 6.0, 0.9, 4.0)]
            )
        self.assertEqual(ctx.exception.code, "INVALID_LIFT_BENCHMARK")
        with self.assertRaises(ContractViolation) as ctx:
            ttm.evaluate_challenger_incremental_lift(
                candidate,
                [ttm.HorizonScoreSample("s1", 8.0, 6.0, 0.9, 4.0)],
                baseline="LEGACY_VS_ZERO_CHANGE",
            )
        self.assertEqual(ctx.exception.code, "INVALID_LIFT_BENCHMARK")

    # -- Adversarial break-test regressions --------------------------------

    def test_memory_pause_is_channel_isolated(self):
        engine = memory.CanonicalMemoryEngine(
            min_pairs=5,
            min_sessions=2,
            degrade_threshold=0.0,
            capabilities=caps("center"),
        )
        fast_bad = paired_rows(6, sessions=3, lift=-10.0, start=10000, channel="fast")
        slow_good = paired_rows(6, sessions=3, lift=8.0, start=12000, channel="slow")
        all_rows = fast_bad + slow_good
        fast_dec = engine.evaluate(all_rows, cutoff_epoch=20000, channel="fast")
        slow_dec = engine.evaluate(all_rows, cutoff_epoch=20000, channel="slow")
        self.assertEqual(fast_dec.status, memory.STATUS_PAUSED)
        self.assertFalse(fast_dec.enabled)
        self.assertEqual(slow_dec.status, memory.STATUS_ACTIVE)
        self.assertTrue(slow_dec.enabled)

    def test_calibration_never_shrinks_upstream_safety_floor_or_zero_width(self):
        calibrator = memory.StagedSessionCalibrator(
            capabilities=caps("scale"), floor_sigma_bps=10.0
        )
        fit = calibrator.fit(
            calibration_rows(1, sessions=130, varying=False),
            fit_cutoff_epoch=500000,
        )
        wide_input = {
            "P10": -40.0,
            "P25": -20.0,
            "P50": 0.0,
            "P75": 20.0,
            "P90": 40.0,
        }
        res_wide = calibrator.calibrate(
            wide_input, fit=fit, horizon_minutes=30, venue_state="OPEN", regime="CALM"
        )
        self.assertGreaterEqual(res_wide.quantiles_bps["P90"] - res_wide.quantiles_bps["P50"], 40.0)
        flat_input = {key: 2.0 for key in ("P10", "P25", "P50", "P75", "P90")}
        res_flat = calibrator.calibrate(
            flat_input, fit=fit, horizon_minutes=30, venue_state="OPEN", regime="CALM"
        )
        self.assertGreaterEqual(res_flat.quantiles_bps["P90"] - res_flat.quantiles_bps["P10"], 20.0)
        self.assertEqual(res_flat.quantiles_bps["P50"], 2.0)

    def test_four_cell_enforces_collective_cap_without_prefix_leakage(self):
        from core.market_intelligence.pod_v32.arb_4b import FactorShiftProposal

        decisions = make_decisions()
        huge = FactorShiftProposal(
            proposal_id="prop-ttm-huge",
            cycle_id=CYCLE_ID,
            decision_id=decisions[60].decision_id,
            emitted_epoch=ORIGIN,
            consumed_epoch=ORIGIN,
            target_factor="XAU",
            factor_shifts_bps={"XAU": 2000.0},
            incremental_evidence_ids=("ev-w2",),
            branch="catalyst",
            committee_weight=1.0,
        )
        result = ttm.run_ttm_four_cell_comparison(
            cycle=make_cycle(),
            decisions=decisions,
            origin=make_origin(),
            masks=open_masks(),
            curve=make_curve(),
            baseline_innovations=make_innovations(4),
            config=make_config(),
            capabilities=caps("committee_exposure", "center"),
            verified_evidence_registry={"ev-w2": ORIGIN - 1000},
            proposals=[huge],
        )
        self.assertTrue(result.prefix_frozen_b_vs_d)
        for horizon in (30, 60):
            self.assertEqual(
                dict(result.cell_b.quantiles_bps[horizon]),
                dict(result.cell_d.quantiles_bps[horizon]),
            )
        self.assertLessEqual(
            abs(result.cell_b.quantiles_bps[240]["P50"] - result.cell_a.quantiles_bps[240]["P50"]),
            45.0 + 1e-6,
        )
        self.assertLessEqual(
            abs(result.cell_d.quantiles_bps[240]["P50"] - result.cell_c.quantiles_bps[240]["P50"]),
            45.0 + 1e-6,
        )

    def test_parity_catchup_never_substitutes_usdt_when_xau_missing(self):
        head = leadlag.ParityCatchup5mHead(
            mode=leadlag.CATCHUP_MODE_ACTIVE, capabilities=caps("center")
        )
        result = head.evaluate(
            usdt_return=points_return(20.0),
            xau_return=missing_return(leadlag.MISSING_STALE_START_ENDPOINT),
            herat_return=points_return(5.0),
            abshodeh_return=points_return(2.0),
        )
        self.assertEqual(result.delta_bps, 0.0)
        self.assertTrue(result.baseline_preserved)
        self.assertIn(leadlag.MISSING_STALE_START_ENDPOINT, result.missing_reason)

    def test_memory_deduplicates_outcomes_and_global_pause_blocks_per_channel(self):
        engine = memory.CanonicalMemoryEngine(
            min_pairs=3,
            min_sessions=2,
            degrade_threshold=-1.0,
            recovery_min_pairs=10,
            capabilities=caps("center"),
        )
        rows = paired_rows(4, sessions=2, lift=5.0, start=10000)
        # ``P1-20``: an identical duplicate collapses to a single observation.
        collapsed = memory.CanonicalMemoryEngine._eligible_outcomes(
            rows + rows[:1], 20000, strict=True
        )
        self.assertEqual(len(collapsed), 4)
        # A conflicting duplicate of the same outcome id is a fatal conflict.
        conflicting = rows + [
            memory.PairedSettledOutcome(
                "o10000-0",
                "fast",
                10000,
                10300,
                10400,
                "EXACT",
                True,
                "s-other",
                "c0",
                20.0,
                10.0,
                1.0,
            )
        ]
        with self.assertRaises(ContractViolation) as caught:
            memory.CanonicalMemoryEngine._eligible_outcomes(
                conflicting, 20000, strict=True
            )
        self.assertEqual(caught.exception.code, "CONFLICTING_MEMORY_OUTCOME")
        self.assertEqual(
            len(
                memory.CanonicalMemoryEngine._eligible_outcomes(
                    conflicting, 20000, strict=False
                )
            ),
            4,
        )
        # A global pause blocks a per-channel evaluation and is not cleared by it.
        engine.force_pause(15000)
        post = paired_rows(3, sessions=2, lift=5.0, start=16000)
        decision = engine.evaluate(post, cutoff_epoch=30000, channel="fast")
        self.assertEqual(decision.status, memory.STATUS_PAUSED)
        self.assertFalse(decision.enabled)
        self.assertEqual(engine.paused_at_epoch, 15000)

    def test_calibration_stage2_preserves_independent_left_and_right_tail_floors(
        self,
    ):
        calibrator = memory.StagedSessionCalibrator(
            capabilities=caps("scale"), floor_sigma_bps=1.0
        )
        rows = [
            memory.CalibrationRow(
                f"row-{index}",
                30,
                "OPEN",
                "CALM",
                f"session-{index}",
                100000,
                100000,
                0.0,
                0.0,
            )
            for index in range(120)
        ]
        fit = calibrator.fit(rows, fit_cutoff_epoch=500000)
        asymmetric = {
            "P10": -60.0,
            "P25": -10.0,
            "P50": 0.0,
            "P75": 10.0,
            "P90": 10.0,
        }
        # A relative-only fit would symmetrise the tails; the independent
        # floors must preserve each side of the asymmetric input exactly.
        stage1 = calibrator.calibrate(
            {
                "P10": -1.0,
                "P25": -0.5,
                "P50": 0.0,
                "P75": 0.5,
                "P90": 1.0,
            },
            fit=fit,
            horizon_minutes=30,
            venue_state="OPEN",
            regime="CALM",
            origin_epoch=600000,
        )
        self.assertEqual(stage1.stage, memory.CALIBRATION_STAGE_2)
        self.assertEqual(stage1.quantiles_bps["P50"], 0.0)
        self.assertLessEqual(stage1.quantiles_bps["P10"], -1.0)
        self.assertGreaterEqual(stage1.quantiles_bps["P90"], 1.0)
        stage_result = calibrator.calibrate(
            asymmetric,
            fit=fit,
            horizon_minutes=30,
            venue_state="OPEN",
            regime="CALM",
            origin_epoch=600000,
        )
        self.assertEqual(stage_result.quantiles_bps["P10"], -60.0)
        self.assertEqual(stage_result.quantiles_bps["P90"], 10.0)
        self.assertLessEqual(stage_result.quantiles_bps["P25"], 0.0)
        self.assertGreaterEqual(stage_result.quantiles_bps["P75"], 0.0)
        # A fit frozen after the requested origin is rejected.
        with self.assertRaises(ContractViolation) as caught:
            calibrator.calibrate(
                asymmetric,
                fit=fit,
                horizon_minutes=30,
                venue_state="OPEN",
                regime="CALM",
                origin_epoch=100000,
            )
        self.assertEqual(caught.exception.code, "FUTURE_CALIBRATION_FIT")

    def test_ttm_cell_d_canonical_single_result_matches_committee_under_asymmetric_cap(
        self,
    ):
        decisions = make_decisions()
        proposal = arb.FactorShiftProposal(
            proposal_id="ttm-cap",
            cycle_id=CYCLE_ID,
            decision_id=decisions[60].decision_id,
            emitted_epoch=ORIGIN,
            consumed_epoch=ORIGIN,
            target_factor="XAU",
            factor_shifts_bps={"XAU": 100.0},
            incremental_evidence_ids=("ev-w2",),
        )
        result = ttm.run_ttm_four_cell_comparison(
            cycle=make_cycle(),
            decisions=decisions,
            origin=make_origin(),
            masks=open_masks(),
            curve=make_curve(),
            baseline_innovations=make_innovations(4),
            config=make_config(),
            capabilities=caps("committee_exposure", "center"),
            verified_evidence_registry={"ev-w2": ORIGIN - 1000},
            proposals=[proposal],
        )
        # ``P1-22``: every cell's committee agrees with its canonical result.
        for cell in (result.cell_b, result.cell_d):
            self.assertIsNotNone(cell.committee)
            for horizon in HORIZONS:
                self.assertEqual(
                    dict(cell.committee.final_quantiles_bps[horizon]),
                    dict(cell.quantiles_bps[horizon]),
                )
        for horizon in (30, 60):
            self.assertEqual(
                dict(result.cell_d.quantiles_bps[horizon]),
                dict(result.cell_b.quantiles_bps[horizon]),
            )
        # The 240m horizon stays within the asymmetric late-only cap of C.
        p50_c_240 = result.cell_c.quantiles_bps[240]["P50"]
        self.assertLessEqual(
            abs(result.cell_d.quantiles_bps[240]["P50"] - p50_c_240),
            45.0 + 1e-9,
        )

    def test_incremental_lift_rejects_unregistered_baseline_duplicate_ids_and_negative_loss(
        self,
    ):
        candidate = [
            ttm.HorizonScoreSample(
                "s1",
                8.0,
                6.0,
                0.9,
                4.0,
                origin_epoch=ORIGIN,
                horizon_minutes=30,
                capability_tag="center",
            )
        ]
        control = [
            ttm.HorizonScoreSample(
                "s1",
                9.0,
                7.0,
                1.0,
                5.0,
                origin_epoch=ORIGIN,
                horizon_minutes=30,
                capability_tag="no_center",
            )
        ]
        accepted = ttm.evaluate_challenger_incremental_lift(candidate, control)
        self.assertEqual(accepted.n_pairs, 1)
        with self.assertRaises(ContractViolation) as unregistered:
            ttm.evaluate_challenger_incremental_lift(
                candidate, control, baseline="UNREGISTERED_BENCHMARK"
            )
        self.assertEqual(
            unregistered.exception.code, "INVALID_LIFT_BENCHMARK"
        )
        with self.assertRaises(ContractViolation) as duplicated:
            ttm.evaluate_challenger_incremental_lift(
                candidate + candidate, control + control
            )
        self.assertEqual(duplicated.exception.code, "DUPLICATE_SAMPLE_ID")
        with self.assertRaises(ValueError):
            ttm.HorizonScoreSample("neg", -1.0, 6.0, 0.9, 4.0)
        same_capability = [
            ttm.HorizonScoreSample(
                "s1",
                8.0,
                6.0,
                0.9,
                4.0,
                capability_tag="center",
            )
        ]
        same_capability_control = [
            ttm.HorizonScoreSample(
                "s1",
                9.0,
                7.0,
                1.0,
                5.0,
                capability_tag="center",
            )
        ]
        with self.assertRaises(ContractViolation) as no_ablation:
            ttm.evaluate_challenger_incremental_lift(
                same_capability, same_capability_control
            )
        self.assertEqual(no_ablation.exception.code, "INVALID_LIFT_BENCHMARK")

    def test_stage4_pure_stdlib_ast_check(self):
        import ast
        from pathlib import Path

        forbidden = {
            "numpy",
            "pandas",
            "scipy",
            "torch",
            "requests",
            "httpx",
            "pod_orchestrator",
        }
        for filename in ("wave2_leadlag.py", "wave2_memory_cal.py", "wave2_ttm.py"):
            path = (
                Path(__file__).resolve().parents[1]
                / "core"
                / "market_intelligence"
                / "pod_v32"
                / filename
            )
            tree = ast.parse(path.read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        self.assertFalse(
                            any(tok in alias.name for tok in forbidden), alias.name
                        )
                elif isinstance(node, ast.ImportFrom) and node.module:
                    self.assertFalse(
                        any(tok in node.module for tok in forbidden), node.module
                    )


def paired_rows(
    count: int,
    *,
    sessions: int = 1,
    clusters: int = 1,
    lift: float = 2.0,
    start: int = 90000,
    channel: str = "slow",
) -> list:
    return [
        memory.PairedSettledOutcome(
            f"o{start}-{index}",
            channel,
            start,
            start + 300,
            start + 400,
            "EXACT",
            True,
            f"s{start}-{index % sessions}",
            f"c{index % clusters}",
            10.0 - lift,
            10.0,
            1.0,
        )
        for index in range(count)
    ]


def calibration_rows(
    per_session: int,
    *,
    sessions: int,
    varying: bool = False,
) -> list:
    rows = []
    for session in range(sessions):
        for index in range(per_session):
            if varying:
                residual = float(((session + index) % 9) - 4) * 3.0
            else:
                residual = 5.0
            rows.append(
                memory.CalibrationRow(
                    f"row-{session}-{index}",
                    30,
                    "OPEN",
                    "CALM",
                    f"session-{session}",
                    100000,
                    100000,
                    0.0,
                    residual,
                )
            )
    return rows


if __name__ == "__main__":
    unittest.main()
