"""Stage 3 tests for POD V3.2 (4A trajectory + factor-only 4B committee).

Every fixture is synthetic and in-memory.  No live ``/srv`` store, incumbent
module, network provider, model training or feature flag is touched.
"""

from __future__ import annotations

import dataclasses
from datetime import datetime
import math
import unittest

from core.market_intelligence.pod_v32 import sim_4a as sim
from core.market_intelligence.pod_v32 import arb_4b as arb
from core.market_intelligence.pod_v32.clock_calendar import TEHRAN_TZ
from core.market_intelligence.pod_v32.contracts import (
    PARITY_FACTOR,
    AuthorityKey,
    ContractViolation,
    CycleSnapshot,
    DecisionSpec,
    PodMessage,
    resolve_capability_grant,
    validate_message_for_decision,
    validate_quantiles,
)

ORIGIN = int(datetime(2026, 12, 15, 10, 0, tzinfo=TEHRAN_TZ).timestamp())
HORIZONS = (30, 60, 240)
CYCLE_ID = "cycle-stage3"


def make_cycle(cycle_id: str = CYCLE_ID, cutoff: int = ORIGIN - 600) -> CycleSnapshot:
    return CycleSnapshot.build(
        cycle_id,
        {"xau": "rev-x3", "herat": "rev-h3", "bubble": "rev-b3"},
        clock_basis="closed_bar",
        calendar_version="v32-native-1",
        information_cutoff_epoch=cutoff,
    )


def make_decisions(cycle_id: str = CYCLE_ID) -> dict[int, DecisionSpec]:
    return {
        horizon: DecisionSpec(
            decision_id=f"dec-stage3-{horizon}",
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


def make_masks(
    *, xau=None, herat=None, tehran=None, xau_jumps=(), herat_jumps=()
) -> sim.VenueStepMasks:
    all_open = (True,) * sim.STEPS_PER_TRAJECTORY
    return sim.VenueStepMasks(
        xau_open=tuple(all_open if xau is None else xau),
        herat_open=tuple(all_open if herat is None else herat),
        tehran_open=tuple(all_open if tehran is None else tehran),
        xau_reopen_jump_steps=tuple(xau_jumps),
        herat_reopen_jump_steps=tuple(herat_jumps),
    )


def make_origin() -> sim.OriginPrices:
    return sim.OriginPrices(2400.0, 300000.0, 400000.0)


def make_curve(**overrides) -> sim.ConditionalBubbleCurve:
    values = dict(flat_p50_bps=0.0, beta_up=-0.4, beta_down=-0.4)
    values.update(overrides)
    return sim.ConditionalBubbleCurve(**values)


def make_innovations(
    n_paths: int = 6,
    covariance=((4.0, 0.0, 0.0), (0.0, 4.0, 0.0), (0.0, 0.0, 0.5)),
    seed_tag: str = "stage3-tests",
    origin_epoch: int = ORIGIN,
) -> sim.LatentInnovations:
    grid = sim.SharedLatentGrid(CYCLE_ID, origin_epoch, n_paths, seed_tag)
    return sim.gaussian_fallback(grid, covariance)


def constant_innovations(
    n_paths: int = 3,
    r_h: dict[int, float] | None = None,
    r_x: dict[int, float] | None = None,
) -> sim.LatentInnovations:
    r_h = r_h or {}
    r_x = r_x or {}
    rx = [[0.0] * sim.STEPS_PER_TRAJECTORY for _ in range(n_paths)]
    rh = [[0.0] * sim.STEPS_PER_TRAJECTORY for _ in range(n_paths)]
    eps = [[0.0] * sim.STEPS_PER_TRAJECTORY for _ in range(n_paths)]
    for path in range(n_paths):
        for step, value in r_h.items():
            rh[path][step] = value
        for step, value in r_x.items():
            rx[path][step] = value
    return sim.LatentInnovations(
        r_x_bps=rx,
        r_h_bps=rh,
        eps_b_bps=eps,
        generator_mode=sim.GENERATOR_GAUSSIAN_FALLBACK,
    )


def make_message(venue: str, horizon: int, decision: DecisionSpec) -> PodMessage:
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
        emitted_epoch=ORIGIN,
        first_readable_epoch=ORIGIN,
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


def make_messages(decisions=None, venues=("XAU", "HERAT", "BUBBLE")):
    decisions = decisions or make_decisions()
    return {
        (venue, horizon): make_message(venue, horizon, decisions[horizon])
        for venue in venues
        for horizon in decisions
    }


def run_4a(
    *,
    cycle=None,
    decisions=None,
    masks=None,
    origin=None,
    curve=None,
    innovations=None,
    messages=None,
    **kwargs,
):
    cycle = cycle or make_cycle()
    decisions = decisions or make_decisions(cycle.cycle_id)
    return sim.run_4a_trajectory_cycle(
        cycle=cycle,
        decisions=decisions,
        origin=origin or make_origin(),
        masks=masks or open_masks(),
        curve=curve or make_curve(),
        innovations=innovations or make_innovations(),
        messages=make_messages(decisions) if messages is None else messages,
        **kwargs,
    )


def make_proposal(
    *,
    proposal_id: str = "prop-1",
    cycle_id: str = CYCLE_ID,
    decision_id: str = "dec-stage3-60",
    shifts=None,
    evidence=("ev-good",),
    emitted: int = ORIGIN,
    consumed: int = ORIGIN,
    target: str = "XAU",
    common_cause=None,
    weight: float = 1.0,
    dabshodeh_bps: float = 0.0,
    branch: str = "catalyst",
) -> arb.FactorShiftProposal:
    return arb.FactorShiftProposal(
        proposal_id=proposal_id,
        cycle_id=cycle_id,
        decision_id=decision_id,
        emitted_epoch=emitted,
        consumed_epoch=consumed,
        target_factor=target,
        factor_shifts_bps=shifts if shifts is not None else {"XAU": 10.0},
        incremental_evidence_ids=tuple(evidence),
        common_cause_id=common_cause,
        branch=branch,
        committee_weight=weight,
        dabshodeh_bps=dabshodeh_bps,
    )


def registry() -> dict:
    return {"ev-good": ORIGIN - 1000, "ev-future": ORIGIN + 100}


def committee_capabilities():
    return resolve_capability_grant(
        ("committee_exposure", "center"),
        declared_capabilities=("committee_exposure", "center"),
    )


def blind_packet(
    headlines=(), cycle_id: str = CYCLE_ID, as_of_epoch: int = ORIGIN - 600
) -> arb.BlindObservationPacket:
    return arb.BlindObservationPacket(
        cycle_id=cycle_id,
        as_of_epoch=as_of_epoch,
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


class V32Stage3TrajectoryAndCommitteeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.cycle = make_cycle()
        cls.decisions = make_decisions()
        cls.origin = make_origin()
        cls.curve = make_curve()
        cls.masks = open_masks()
        cls.innovations = make_innovations()
        cls.result_4a = run_4a(
            cycle=cls.cycle,
            decisions=cls.decisions,
            origin=cls.origin,
            curve=cls.curve,
            masks=cls.masks,
            innovations=cls.innovations,
        )

    # 1-3 OriginPrices and constants -------------------------------------
    def test_origin_prices_use_exact_official_parity(self):
        origin = make_origin()
        expected_parity = 2400.0 * 300000.0 * PARITY_FACTOR
        self.assertAlmostEqual(origin.parity_toman, expected_parity, places=9)
        expected_bubble = 10000.0 * math.log(400000.0 / expected_parity)
        self.assertAlmostEqual(origin.bubble_log_0_bps, expected_bubble, places=9)

    def test_origin_prices_reject_nonpositive_and_nonfinite(self):
        for values in (
            (0.0, 300000.0, 400000.0),
            (-1.0, 300000.0, 400000.0),
            (2400.0, float("nan"), 400000.0),
            (2400.0, 300000.0, float("inf")),
        ):
            with self.assertRaises(ValueError):
                sim.OriginPrices(*values)

    def test_stage3_constants_are_exact(self):
        self.assertEqual(sim.STEPS_PER_TRAJECTORY, 48)
        self.assertEqual(sim.STEP_SECONDS, 300)
        self.assertEqual(dict(sim.HORIZON_STEP_INDEX), {30: 6, 60: 12, 240: 48})

    # 4-7 ConditionalBubbleCurve -----------------------------------------
    def test_absorption_piecewise_and_clipped(self):
        curve = make_curve(beta_down=-0.8, clip_min_bps=-5.0, clip_max_bps=4.0)
        self.assertAlmostEqual(curve.absorption_only(10.0), -4.0)
        self.assertAlmostEqual(curve.absorption_only(-10.0), 4.0)
        self.assertAlmostEqual(curve.absorption_only(-1.0), 0.8)
        self.assertAlmostEqual(curve.absorption_only(100.0), -5.0)

    def test_expected_delta_retains_flat_anchor_on_slope_ablation(self):
        curve = make_curve(
            flat_p50_bps=6.0, beta_up=0.0, beta_down=0.0
        )
        self.assertAlmostEqual(curve.expected_delta_bps(25.0), 6.0)
        self.assertAlmostEqual(curve.expected_delta_bps(-25.0), 6.0)

    def test_curve_rejects_inverted_clip_bounds(self):
        with self.assertRaises(ValueError):
            make_curve(clip_min_bps=5.0, clip_max_bps=-5.0)

    def test_curve_freezes_evidence_tuples(self):
        curve = make_curve(
            fitted_evidence_ids=["a"], excluded_evidence_ids=["b"]
        )
        self.assertEqual(curve.fitted_evidence_ids, ("a",))
        self.assertEqual(curve.excluded_evidence_ids, ("b",))
        with self.assertRaises(dataclasses.FrozenInstanceError):
            curve.flat_p50_bps = 3.0

    # 8-11 Venue masks and once-only reopen -----------------------------
    def test_venue_masks_from_calendar_are_deterministic(self):
        first = sim.VenueStepMasks.from_calendar(ORIGIN)
        second = sim.VenueStepMasks.from_calendar(ORIGIN)
        self.assertEqual(first, second)
        for mask in (first.xau_open, first.herat_open, first.tehran_open):
            self.assertEqual(len(mask), 48)

    def test_reopen_jump_on_closed_step_is_rejected(self):
        xau = [False] * 48
        with self.assertRaises(ContractViolation) as ctx:
            sim.VenueStepMasks(
                xau_open=tuple(xau),
                herat_open=(True,) * 48,
                tehran_open=(True,) * 48,
                xau_reopen_jump_steps=(0,),
            )
        self.assertEqual(ctx.exception.code, "REOPEN_JUMP_ON_CLOSED_STEP")

    def test_reopen_steps_derived_once_from_transition(self):
        xau = [False, False, True, True] + [True] * 44
        masks = make_masks(xau=xau)
        self.assertEqual(masks.reopen_steps("XAU"), (2,))
        self.assertTrue(masks.any_reopen)
        self.assertFalse(masks.all_tehran_closed)

    def test_all_tehran_closed_property(self):
        masks = make_masks(tehran=[False] * 48)
        self.assertTrue(masks.all_tehran_closed)
        self.assertFalse(open_masks().all_tehran_closed)

    # 12-19 Simulation identity, absorption, Jensen, closed venues ------
    def test_dual_identity_and_dual_price_reconstruction(self):
        ensemble = sim.simulate_trajectory_ensemble(
            make_origin(), open_masks(), make_curve(), make_innovations(),
            cycle_id=CYCLE_ID,
        )
        sim.validate_trajectory_ensemble(ensemble)
        self.assertLessEqual(ensemble.max_bps_identity_err, 1e-9)
        self.assertLessEqual(ensemble.max_rel_price_recon_err, 1e-12)
        for path in range(ensemble.n_paths):
            for step in range(48):
                self.assertAlmostEqual(
                    ensemble.r_a_bps[path][step],
                    ensemble.r_x_bps[path][step]
                    + ensemble.r_h_bps[path][step]
                    + ensemble.delta_b_bps[path][step],
                    places=12,
                )

    def test_slope_minus_04_maps_plus_10_herat_to_plus_6(self):
        ensemble = sim.simulate_trajectory_ensemble(
            make_origin(),
            open_masks(),
            make_curve(flat_p50_bps=0.0),
            constant_innovations(4, r_h={10: 10.0}),
            cycle_id=CYCLE_ID,
        )
        self.assertEqual(max(abs(v) for v in ensemble.jensen_centering_bps), 0.0)
        for path in range(4):
            self.assertAlmostEqual(
                ensemble.cumulative_r_a_bps[path][47], 6.0, places=12
            )
            self.assertAlmostEqual(
                ensemble.cumulative_bubble_bps[path][47], -4.0, places=12
            )

    def test_asymmetric_zigzag_absorption_telescopes_to_zero(self):
        ensemble = sim.simulate_trajectory_ensemble(
            make_origin(),
            open_masks(),
            make_curve(beta_up=-0.4, beta_down=-0.8),
            constant_innovations(2, r_h={5: 10.0, 6: -10.0}),
            cycle_id=CYCLE_ID,
        )
        for path in range(2):
            self.assertAlmostEqual(
                ensemble.cumulative_bubble_bps[path][47], 0.0, places=12
            )
            self.assertAlmostEqual(
                ensemble.cumulative_r_a_bps[path][47], 0.0, places=12
            )

    def test_jensen_centering_preserves_ensemble_mean_absorption(self):
        curve = make_curve(beta_up=-0.4, beta_down=-0.9, clip_min_bps=-3.0)
        ensemble = sim.simulate_trajectory_ensemble(
            make_origin(), open_masks(), curve, make_innovations(8),
            cycle_id=CYCLE_ID,
        )
        for step in range(48):
            mean_delta = sum(
                ensemble.delta_b_bps[path][step] - ensemble.eps_b_bps[path][step]
                for path in range(ensemble.n_paths)
            ) / ensemble.n_paths
            mean_par = sum(
                sum(
                    ensemble.r_x_bps[path][k] + ensemble.r_h_bps[path][k]
                    for k in range(step + 1)
                )
                for path in range(ensemble.n_paths)
            ) / ensemble.n_paths
            mean_step = sum(
                ensemble.r_x_bps[path][step] + ensemble.r_h_bps[path][step]
                for path in range(ensemble.n_paths)
            ) / ensemble.n_paths
            expected = curve.absorption_only(mean_par) - curve.absorption_only(
                mean_par - mean_step
            )
            self.assertAlmostEqual(mean_delta, expected, places=9)

    def test_tehran_closed_step_cancels_implied_bubble(self):
        tehran = [True] * 10 + [False] * 10 + [True] * 28
        ensemble = sim.simulate_trajectory_ensemble(
            make_origin(),
            make_masks(tehran=tehran),
            make_curve(),
            constant_innovations(3, r_h={12: 8.0}, r_x={13: 5.0}),
            cycle_id=CYCLE_ID,
        )
        sim.validate_trajectory_ensemble(ensemble)
        for path in range(3):
            for step in (10, 12, 13, 19):
                self.assertEqual(ensemble.r_a_bps[path][step], 0.0)
                self.assertEqual(
                    ensemble.delta_b_bps[path][step],
                    -(ensemble.r_x_bps[path][step] + ensemble.r_h_bps[path][step]),
                )
            self.assertEqual(ensemble.cumulative_r_a_bps[path][19], 0.0)
        self.assertTrue(all(ensemble.is_tehran_closed_steps[10:20]))
        self.assertFalse(any(ensemble.missing_step_flags))

    def test_closed_xau_steps_zero_innovation_and_reopen_jumps_once(self):
        xau = [True, True, False, False, False, True] + [True] * 42
        masks = make_masks(xau=xau)
        ensemble = sim.simulate_trajectory_ensemble(
            make_origin(), masks, make_curve(), make_innovations(4),
            cycle_id=CYCLE_ID,
        )
        self.assertEqual(masks.reopen_steps("XAU"), (5,))
        self.assertEqual(ensemble.reopen_jump_applied_steps, (5,))
        for path in range(4):
            for step in (2, 3, 4):
                self.assertEqual(ensemble.r_x_bps[path][step], 0.0)
            self.assertNotEqual(ensemble.r_x_bps[path][5], 0.0)

    def test_factor_shift_distributes_and_preserves_identity(self):
        ensemble = sim.simulate_trajectory_ensemble(
            make_origin(), open_masks(), make_curve(),
            constant_innovations(4),
            cycle_id=CYCLE_ID,
            factor_shift=sim.FactorShift(
                xau_total_bps=48.0, herat_total_bps=-24.0, bubble_total_bps=12.0
            ),
        )
        sim.validate_trajectory_ensemble(ensemble)
        for path in range(4):
            self.assertAlmostEqual(
                ensemble.cumulative_r_x_bps[path][47], 48.0, places=9
            )
            self.assertAlmostEqual(
                ensemble.cumulative_r_h_bps[path][47], -24.0, places=9
            )
            self.assertAlmostEqual(
                ensemble.cumulative_bubble_bps[path][47], 2.4, places=9
            )
            self.assertAlmostEqual(
                ensemble.cumulative_r_a_bps[path][47], 26.4, places=9
            )

    def test_shared_latent_grid_is_seed_deterministic(self):
        first = sim.SharedLatentGrid(CYCLE_ID, ORIGIN, 5, "seed-a")
        second = sim.SharedLatentGrid(CYCLE_ID, ORIGIN, 5, "seed-a")
        third = sim.SharedLatentGrid(CYCLE_ID, ORIGIN, 5, "seed-b")
        self.assertEqual(first.seed_hex, second.seed_hex)
        self.assertNotEqual(first.seed_hex, third.seed_hex)
        self.assertEqual(first.latent_ids, tuple(f"z:{i:04d}" for i in range(5)))
        self.assertEqual(first.normal(1, 2), second.normal(1, 2))
        self.assertNotEqual(first.normal(1, 2), third.normal(1, 2))

    def test_ten_bps_uses_single_division_by_10000(self):
        ensemble = sim.simulate_trajectory_ensemble(
            make_origin(), open_masks(), make_curve(beta_up=0.0, beta_down=0.0),
            constant_innovations(2, r_x={0: 10.0}),
            cycle_id=CYCLE_ID,
        )
        expected = make_origin().abshodeh_toman * math.exp(10.0 / 10000.0)
        self.assertAlmostEqual(ensemble.a_direct_toman[0][0], expected, places=6)

    # 20-24 Historical blocks, Gaussian fallback, seed sensitivity ------
    def _block(self, block_id, end, label, regime="calm", r_h=None):
        r_h = r_h or {}
        herat = [0.0] * 48
        for step, value in r_h.items():
            herat[step] = value
        return sim.HistoricalFactorBlock(
            block_id=block_id,
            block_end_epoch=end,
            label_available_epoch=label,
            regime_tag=regime,
            r_x_bps=(0.0,) * 48,
            r_h_bps=tuple(herat),
            eps_b_bps=(0.0,) * 48,
        )

    def test_historical_block_generator_filters_future_blocks(self):
        generator = sim.HistoricalBlockGenerator(
            [
                self._block("past", ORIGIN - 2000, ORIGIN - 1900),
                self._block("future", ORIGIN - 100, ORIGIN + 100),
            ]
        )
        eligible = generator.eligible_blocks(ORIGIN - 500)
        self.assertEqual([block.block_id for block in eligible], ["past"])
        innovations = generator.generate(
            sim.SharedLatentGrid(CYCLE_ID, ORIGIN, 3, "hist"),
            information_cutoff_epoch=ORIGIN - 500,
        )
        self.assertEqual(innovations.generator_mode, sim.GENERATOR_HISTORICAL_BLOCK)
        self.assertEqual(innovations.provenance["historical_blocks_eligible"], 1)
        self.assertGreaterEqual(len(innovations.provenance["seed_hex"]), 64)

    def test_historical_block_generator_strict_raises_future_leak(self):
        generator = sim.HistoricalBlockGenerator(
            [self._block("future", ORIGIN + 10, ORIGIN + 20)]
        )
        with self.assertRaises(ContractViolation) as ctx:
            generator.eligible_blocks(ORIGIN, strict=True)
        self.assertEqual(ctx.exception.code, "FUTURE_BLOCK_LEAK")

    def test_historical_block_generator_without_match_raises(self):
        generator = sim.HistoricalBlockGenerator(
            [self._block("past", ORIGIN - 1000, ORIGIN - 900)]
        )
        with self.assertRaises(ContractViolation) as ctx:
            generator.generate(
                sim.SharedLatentGrid(CYCLE_ID, ORIGIN, 2, "hist"),
                information_cutoff_epoch=ORIGIN,
                regime_tag="missing",
            )
        self.assertEqual(ctx.exception.code, "NO_ELIGIBLE_BLOCKS")

    def test_gaussian_fallback_rejects_non_psd_and_wrong_shape(self):
        grid = sim.SharedLatentGrid(CYCLE_ID, ORIGIN, 2, "gauss")
        with self.assertRaises(ContractViolation) as ctx:
            sim.gaussian_fallback(
                grid, ((1.0, 2.0, 0.0), (2.0, 1.0, 0.0), (0.0, 0.0, 1.0))
            )
        self.assertEqual(ctx.exception.code, "COVARIANCE_NOT_PSD")
        with self.assertRaises(ContractViolation) as shape:
            sim.gaussian_fallback(grid, ((1.0, 0.0), (0.0, 1.0)))
        self.assertEqual(shape.exception.code, "COVARIANCE_SHAPE")

    def test_seed_sensitivity_reports_bounded_drift(self):
        report = sim.evaluate_seed_sensitivity(
            origin=make_origin(),
            masks=open_masks(),
            curve=make_curve(),
            cycle_id=CYCLE_ID,
            n_paths=4,
            seed_tags=("seed-a", "seed-b", "seed-c"),
            covariance=((4.0, 0.0, 0.0), (0.0, 4.0, 0.0), (0.0, 0.0, 0.5)),
        )
        self.assertEqual(report.n_seeds, 3)
        self.assertEqual(set(report.seed_p50_bps), {"seed-a", "seed-b", "seed-c"})
        self.assertGreaterEqual(report.max_abs_drift_bps, 0.0)
        self.assertTrue(math.isfinite(report.max_abs_drift_bps))

    # 25-31 Trajectory validation ---------------------------------------
    def test_validation_allows_non_monotonic_variance(self):
        positives = [0.0] * 48
        positives[0] = 10.0
        positives[6] = -8.0
        positives[12] = 5.0
        negatives = [-value for value in positives]
        ensemble = sim.simulate_trajectory_ensemble(
            make_origin(),
            open_masks(),
            make_curve(beta_up=0.0, beta_down=0.0),
            sim.LatentInnovations(
                r_x_bps=(tuple(positives), tuple(negatives)),
                r_h_bps=((0.0,) * 48, (0.0,) * 48),
                eps_b_bps=((0.0,) * 48, (0.0,) * 48),
                generator_mode=sim.GENERATOR_GAUSSIAN_FALLBACK,
            ),
            cycle_id=CYCLE_ID,
        )
        variances = [ensemble.step_variance_bps2[i] for i in (5, 11, 47)]
        self.assertEqual([round(v, 9) for v in variances], [100.0, 4.0, 49.0])
        sim.validate_trajectory_ensemble(ensemble)

    def test_validation_rejects_step_count(self):
        ensemble = sim.simulate_trajectory_ensemble(
            make_origin(), open_masks(), make_curve(), make_innovations(3),
            cycle_id=CYCLE_ID,
        )
        tampered = dataclasses.replace(
            ensemble, step_variance_bps2=ensemble.step_variance_bps2[:47]
        )
        with self.assertRaises(ContractViolation) as ctx:
            sim.validate_trajectory_ensemble(tampered)
        self.assertEqual(ctx.exception.code, "STEP_COUNT")

    def test_validation_rejects_horizon_prefix_mismatch(self):
        ensemble = sim.simulate_trajectory_ensemble(
            make_origin(), open_masks(), make_curve(), make_innovations(3),
            cycle_id=CYCLE_ID,
        )
        summary = ensemble.horizon_summaries[60]
        bone = dataclasses.replace(
            summary,
            quantiles_bps={
                key: value + 1.0 for key, value in summary.quantiles_bps.items()
            },
        )
        tampered = dataclasses.replace(
            ensemble,
            horizon_summaries={**dict(ensemble.horizon_summaries), 60: bone},
        )
        with self.assertRaises(ContractViolation) as ctx:
            sim.validate_trajectory_ensemble(tampered)
        self.assertEqual(ctx.exception.code, "HORIZON_PREFIX_MISMATCH")

    def test_validation_rejects_nonfinite_values(self):
        ensemble = sim.simulate_trajectory_ensemble(
            make_origin(), open_masks(), make_curve(), make_innovations(3),
            cycle_id=CYCLE_ID,
        )
        row = list(ensemble.r_a_bps[0])
        row[0] = float("inf")
        tampered = dataclasses.replace(
            ensemble, r_a_bps=(tuple(row),) + ensemble.r_a_bps[1:]
        )
        with self.assertRaises(ContractViolation) as ctx:
            sim.validate_trajectory_ensemble(tampered)
        self.assertEqual(ctx.exception.code, "NONFINITE_TRAJECTORY")

    def test_validation_rejects_decreasing_hit_probability(self):
        ensemble = sim.simulate_trajectory_ensemble(
            make_origin(), open_masks(), make_curve(), make_innovations(3),
            cycle_id=CYCLE_ID,
        )
        hits = list(ensemble.prob_max_up_hit)
        hits[1] = hits[0] - 0.5
        tampered = dataclasses.replace(ensemble, prob_max_up_hit=tuple(hits))
        with self.assertRaises(ContractViolation) as ctx:
            sim.validate_trajectory_ensemble(tampered)
        self.assertEqual(ctx.exception.code, "HIT_PROBABILITY_MONOTONICITY")

    def test_validation_rejects_negative_variance(self):
        ensemble = sim.simulate_trajectory_ensemble(
            make_origin(), open_masks(), make_curve(), make_innovations(3),
            cycle_id=CYCLE_ID,
        )
        variances = list(ensemble.step_variance_bps2)
        variances[0] = -1.0
        tampered = dataclasses.replace(ensemble, step_variance_bps2=tuple(variances))
        with self.assertRaises(ContractViolation) as ctx:
            sim.validate_trajectory_ensemble(tampered)
        self.assertEqual(ctx.exception.code, "NEGATIVE_VARIANCE")

    def test_validation_rejects_price_reconstruction_error(self):
        ensemble = sim.simulate_trajectory_ensemble(
            make_origin(), open_masks(), make_curve(), make_innovations(3),
            cycle_id=CYCLE_ID,
        )
        row = list(ensemble.a_independent_toman[0])
        row[0] = row[0] * 1.001
        tampered = dataclasses.replace(
            ensemble,
            a_independent_toman=(tuple(row),) + ensemble.a_independent_toman[1:],
        )
        with self.assertRaises(ContractViolation) as ctx:
            sim.validate_trajectory_ensemble(tampered)
        self.assertEqual(ctx.exception.code, "PRICE_RECONSTRUCTION_ERROR")

    # 32-36 Energy score, path metrics, barrier classification ----------
    def test_energy_score_zero_for_exact_realized_path(self):
        realized = [1.0] * 48
        result = sim.score_trajectory_paths([realized], realized)
        self.assertAlmostEqual(result.energy_score, 0.0, places=12)
        self.assertEqual(result.n_paths, 1)

    def test_energy_score_penalizes_far_path(self):
        realized = [1.0] * 48
        near = sim.score_trajectory_paths([realized], realized).energy_score
        far = sim.score_trajectory_paths([[100.0] * 48], realized).energy_score
        self.assertLess(near, far)

    def test_energy_score_formula_matches_definition(self):
        realized = [0.0] * 48
        paths = [[1.0] * 48, [-1.0] * 48]
        result = sim.score_trajectory_paths(paths, realized)
        distance = math.sqrt(48.0)
        pairwise = (0.0 + 2.0 * math.sqrt(192.0) + 0.0) / 4.0
        expected = distance - 0.5 * pairwise
        self.assertAlmostEqual(result.energy_score, expected, places=12)

    def test_pathwise_excursion_and_first_passage_metrics(self):
        path = [10.0, 10.0, -30.0] + [0.0] * 45
        score = sim.score_trajectory_paths(
            [path], path, barrier_upper_bps=15.0, barrier_lower_bps=-15.0
        ).path_scores[0]
        self.assertEqual(score.first_passage_step, 2)
        self.assertEqual(score.time_to_threshold_minutes, 10.0)
        self.assertTrue(score.reversal_detected)
        self.assertAlmostEqual(score.max_up_excursion_bps, 20.0)
        self.assertAlmostEqual(score.max_down_excursion_bps, -10.0)

    def test_barrier_outcome_classification_all_branches(self):
        self.assertEqual(
            sim.classify_barrier_outcome(
                20.0, 5.0, 10.0, upper_barrier_bps=15.0, lower_barrier_bps=-15.0
            ),
            sim.BARRIER_OUTCOME_INTRABAR_UP,
        )
        self.assertEqual(
            sim.classify_barrier_outcome(
                5.0, -20.0, 0.0, upper_barrier_bps=15.0, lower_barrier_bps=-15.0
            ),
            sim.BARRIER_OUTCOME_INTRABAR_DOWN,
        )
        self.assertEqual(
            sim.classify_barrier_outcome(
                30.0, -30.0, 0.0, upper_barrier_bps=15.0, lower_barrier_bps=-15.0
            ),
            sim.BARRIER_OUTCOME_AMBIGUOUS,
        )
        self.assertEqual(
            sim.classify_barrier_outcome(
                5.0, -5.0, 20.0, upper_barrier_bps=15.0, lower_barrier_bps=-15.0
            ),
            sim.BARRIER_OUTCOME_CLOSE_ONLY,
        )
        self.assertEqual(
            sim.classify_barrier_outcome(
                5.0, -5.0, 0.0, upper_barrier_bps=15.0, lower_barrier_bps=-15.0
            ),
            sim.BARRIER_OUTCOME_INTRABAR_NONE,
        )
        with self.assertRaises(ValueError):
            sim.classify_barrier_outcome(
                1.0, 2.0, 0.0, upper_barrier_bps=15.0, lower_barrier_bps=-15.0
            )

    def test_matched_abstention_scores_cover_all_anchors(self):
        realized = [1.0] * 48
        fallback = [[50.0] * 48]
        anchors = [
            sim.MatchedAnchor("active", (tuple(realized),), abstained=False),
            sim.MatchedAnchor("abstained", None, abstained=True),
        ]
        summary = sim.summarize_matched_abstention_scores(
            anchors, realized, fallback
        )
        self.assertEqual(summary.n_total, 2)
        self.assertEqual(summary.n_active, 1)
        self.assertEqual(summary.n_abstained, 1)
        self.assertEqual(summary.active_call_coverage, 0.5)
        self.assertLess(summary.raw_forecast_score, summary.deployed_fallback_score)

    def test_4a_consumes_desk_message_p50_and_applies_curve_flat_p50(self):
        decisions = make_decisions()
        base_messages = make_messages(decisions)
        desk_messages = {}
        for key, message in base_messages.items():
            venue, _ = key
            if venue == "BUBBLE":
                desk_messages[key] = message
                continue
            desk_messages[key] = dataclasses.replace(
                message,
                quantiles_bps={
                    "P10": 190.0,
                    "P25": 195.0,
                    "P50": 200.0,
                    "P75": 205.0,
                    "P90": 210.0,
                },
                evidence_ids=(f"ev-{venue.lower()}",),
                common_cause_ids=("cc-desk",),
            )
        without_desk = run_4a(messages=base_messages)
        with_desk = run_4a(messages=desk_messages)
        self.assertGreater(
            with_desk.quantiles(60)["P50"],
            without_desk.quantiles(60)["P50"] + 100.0,
        )
        self.assertIn("cc-desk", with_desk.applied_common_cause_ids)
        message60 = with_desk.message(60)
        self.assertIn("stage3-XAU-60", message60.parent_ids)
        self.assertIn("stage3-HERAT-60", message60.parent_ids)
        self.assertIn("ev-xau", message60.evidence_ids)
        self.assertIn("ev-herat", message60.evidence_ids)
        # The conditional flat curve now genuinely applies to open Tehran steps.
        flat = run_4a(curve=make_curve(flat_p50_bps=120.0))
        self.assertAlmostEqual(
            flat.quantiles(240)["P50"] - without_desk.quantiles(240)["P50"],
            120.0,
            places=9,
        )

    def test_4a_singular_psd_cholesky_and_consumption_consistent_timestamps_and_abstain_message(
        self,
    ):
        grid = sim.SharedLatentGrid(CYCLE_ID, ORIGIN, 4, "singular-psd")
        # A valid rank-deficient covariance must factor with zeroed pivots.
        innovations = sim.gaussian_fallback(
            grid,
            ((4.0, 4.0, 0.0), (4.0, 4.0, 0.0), (0.0, 0.0, 1.0)),
        )
        self.assertEqual(len(innovations.r_x_bps), 4)
        # A truly inconsistent singular matrix still fails closed.
        with self.assertRaises(ContractViolation) as caught:
            sim._cholesky(((0.0, 1.0), (1.0, 0.0)))
        self.assertEqual(caught.exception.code, "COVARIANCE_NOT_PSD")
        # Messages first readable later than the origin gate 4A emission.
        decisions = make_decisions()
        delayed = {
            key: dataclasses.replace(
                message, emitted_epoch=ORIGIN, first_readable_epoch=ORIGIN + 100
            )
            for key, message in make_messages(decisions).items()
        }
        result = run_4a(messages=delayed)
        self.assertIsNone(result.abstain_reason)
        for horizon, message in result.messages.items():
            self.assertEqual(message.emitted_epoch, ORIGIN + 100)
            self.assertEqual(message.first_readable_epoch, ORIGIN + 100)
            validate_message_for_decision(
                message,
                self.decisions[horizon],
                self.cycle,
                consumed_epoch=ORIGIN + 100,
            )
        # An abstained 4A emits a distinct policy-only variant, not a numeric one.
        abstained = run_4a(shield_active=True)
        message = abstained.message(60)
        self.assertEqual(
            message.authority_key.variant, f"abstain:{sim.LOCK_SHIELD_ABSTAIN}"
        )
        self.assertEqual(message.output_kind, "FULL_DISTRIBUTION")
        self.assertEqual(
            frozenset(message.capabilities.effective_permissions),
            frozenset({"decision_policy"}),
        )
        self.assertEqual(set(message.quantiles_bps.values()), {0.0})

    def test_4a_matched_abstention_separates_raw_deployed_policy_and_fallback_views(
        self,
    ):
        realized = [1.0] * 48
        fallback = [[50.0] * 48]
        perfect = (tuple(realized),)
        anchors = [
            sim.MatchedAnchor("active", perfect, abstained=False),
            sim.MatchedAnchor(
                "abstained", (tuple([50.0] * 48),), abstained=True
            ),
        ]
        summary = sim.summarize_matched_abstention_scores(
            anchors, realized, fallback
        )
        # ``P1-17``: the three views stay analytically distinct.
        self.assertEqual(summary.active_only_score, 0.0)
        self.assertGreater(
            summary.deployed_policy_score, summary.active_only_score
        )
        self.assertGreater(
            summary.deployed_fallback_score, summary.deployed_policy_score
        )
        self.assertEqual(
            summary.raw_forecast_score, summary.deployed_policy_score
        )
        self.assertEqual(summary.active_call_coverage, 0.5)
        # A per-anchor realized path overrides the shared realized curve.
        override = sim.MatchedAnchor(
            "override",
            (tuple([50.0] * 48),),
            abstained=True,
            realized_returns_bps=tuple([50.0] * 48),
        )
        isolated = sim.summarize_matched_abstention_scores(
            [override], realized, fallback
        )
        self.assertEqual(isolated.deployed_policy_score, 0.0)

    def test_4b_preserves_4a_shift_and_locks_direct_recompose_on_abstain_and_post_cal_cap(
        self,
    ):
        pillar = sim.PillarInput(
            "pillar-xau", "XAU", "XAU", delta_bps=10.0
        )
        result_4a = run_4a(pillar_inputs=[pillar])
        self.assertEqual(result_4a.ensemble.factor_shift.xau_total_bps, 10.0)
        recomposed = arb.recompose_4b_factor_only(
            result_4a,
            make_proposal(proposal_id="add-xau", shifts={"XAU": 2.0}),
            cycle=self.cycle,
            decisions=self.decisions,
            verified_evidence_registry=registry(),
        )
        # ``P0-07``: the 4B shift composes with the 4A factor shift.
        self.assertEqual(recomposed.alpha, 1.0)
        self.assertEqual(
            recomposed.ensemble.factor_shift.xau_total_bps, 12.0
        )
        # ``P0-08``: direct recomposition can never revive an abstained cycle.
        abstained = run_4a(shield_active=True)
        locked = arb.recompose_4b_factor_only(
            abstained,
            make_proposal(proposal_id="locked", shifts={"XAU": 2.0}),
            cycle=self.cycle,
            decisions=self.decisions,
            verified_evidence_registry=registry(),
        )
        self.assertTrue(locked.preserved_4a)
        self.assertEqual(locked.fallback_reason, sim.LOCK_SHIELD_ABSTAIN)
        for horizon in HORIZONS:
            self.assertEqual(
                dict(locked.horizon_quantiles_bps[horizon]),
                dict(abstained.quantiles(horizon)),
            )

        class _CapBreachingCalibrator:
            def apply(self, quantiles_bps):
                center = float(quantiles_bps["P50"]) + 1000.0
                return sim.validate_quantiles(
                    {
                        "P10": center - 5.0,
                        "P25": center - 2.0,
                        "P50": center,
                        "P75": center + 2.0,
                        "P90": center + 5.0,
                    }
                )

        with self.assertRaises(ContractViolation) as caught:
            arb.recompose_4b_factor_only(
                result_4a,
                make_proposal(proposal_id="cal-breach", shifts={"XAU": 2.0}),
                cycle=self.cycle,
                decisions=self.decisions,
                verified_evidence_registry=registry(),
                calibrator=_CapBreachingCalibrator(),
            )
        self.assertEqual(
            caught.exception.code, "POST_CALIBRATION_CAP_BREACH"
        )

    def test_4b_closes_all_committee_authorization_evidence_trust_idempotency_and_blind_bypasses(
        self,
    ):
        # ``P0-08``: committee exposure without numeric ``center`` is inert.
        committee_only = resolve_capability_grant(
            ("committee_exposure",), declared_capabilities=("committee_exposure",)
        )
        preserved = arb.run_4b_committee(
            result_4a=self.result_4a,
            cycle=self.cycle,
            decisions=self.decisions,
            proposals=[make_proposal(proposal_id="no-center")],
            capabilities=committee_only,
            verified_evidence_registry=registry(),
        )
        self.assertFalse(preserved.permission_applied)
        self.assertEqual(
            preserved.rejected_proposals[0].code, "CENTER_CAPABILITY_MISSING"
        )
        for horizon in HORIZONS:
            self.assertEqual(
                dict(preserved.quantiles(horizon)),
                dict(self.result_4a.quantiles(horizon)),
            )
        # A response emitted after the consumption is a premature read.
        with self.assertRaises(ContractViolation) as premature:
            arb.validate_4b_proposal(
                make_proposal(emitted=ORIGIN + 10, consumed=ORIGIN),
                cycle=self.cycle,
                decisions=self.decisions,
                verified_evidence_registry=registry(),
            )
        self.assertEqual(premature.exception.code, "PREMATURE_READ")
        # A single-factor proposal cannot smuggle another factor's shift.
        with self.assertRaises(ContractViolation) as mismatch:
            arb.validate_4b_proposal(
                make_proposal(shifts={"HERAT": 5.0}),
                cycle=self.cycle,
                decisions=self.decisions,
                verified_evidence_registry=registry(),
            )
        self.assertEqual(mismatch.exception.code, "FACTOR_TARGET_MISMATCH")
        # Evidence without an observed_epoch proof is not evidence.
        with self.assertRaises(ContractViolation) as unproven:
            arb.validate_4b_proposal(
                make_proposal(),
                cycle=self.cycle,
                decisions=self.decisions,
                verified_evidence_registry={"ev-good": {}},
            )
        self.assertEqual(
            unproven.exception.code, "UNVERIFIED_INCREMENTAL_EVIDENCE"
        )
        # Incremental evidence can fund exactly one accepted proposal.
        duplicate_ws = arb.IsolatedCommitteeWorkspace(max_calls=4)
        duplicated = arb.run_4b_committee(
            result_4a=self.result_4a,
            cycle=self.cycle,
            decisions=self.decisions,
            proposals=[
                make_proposal(proposal_id="dup-1"),
                make_proposal(proposal_id="dup-2"),
            ],
            capabilities=committee_capabilities(),
            verified_evidence_registry=registry(),
            workspace=duplicate_ws,
        )
        self.assertEqual(duplicate_ws.call_count, 2)
        self.assertIn(
            "DUPLICATE_INCREMENTAL_EVIDENCE",
            [item.code for item in duplicated.rejected_proposals],
        )
        cross_call_dup = arb.run_4b_committee(
            result_4a=self.result_4a,
            cycle=self.cycle,
            decisions=self.decisions,
            proposals=[make_proposal(proposal_id="dup-3")],
            capabilities=committee_capabilities(),
            verified_evidence_registry=registry(),
            workspace=duplicate_ws,
        )
        self.assertEqual(
            [item.code for item in cross_call_dup.rejected_proposals],
            ["DUPLICATE_INCREMENTAL_EVIDENCE"],
        )
        # Trust caps only ever tighten, including already-set weights.
        trust_ws = arb.IsolatedCommitteeWorkspace()
        trust_ws.register_trust("node", 0.8)
        self.assertEqual(trust_ws.set_weight("node", 0.9), 0.8)
        trust_ws.register_trust("node", 0.2)
        self.assertEqual(trust_ws.trust_weight("node"), 0.2)
        # Re-running on the same workspace is idempotent and charges once.
        idem_ws = arb.IsolatedCommitteeWorkspace(max_calls=4)
        proposal = make_proposal(proposal_id="idem", shifts={"XAU": 5.0})
        first = arb.run_4b_committee(
            result_4a=self.result_4a,
            cycle=self.cycle,
            decisions=self.decisions,
            proposals=[proposal],
            capabilities=committee_capabilities(),
            verified_evidence_registry=registry(),
            workspace=idem_ws,
        )
        second = arb.run_4b_committee(
            result_4a=self.result_4a,
            cycle=self.cycle,
            decisions=self.decisions,
            proposals=[proposal],
            capabilities=committee_capabilities(),
            verified_evidence_registry=registry(),
            workspace=idem_ws,
        )
        self.assertEqual(idem_ws.call_count, 1)
        for horizon in HORIZONS:
            self.assertEqual(
                dict(second.quantiles(horizon)), dict(first.quantiles(horizon))
            )
        # A duplicate occurrence within one call list is collapsed.
        dup_occ_ws = arb.IsolatedCommitteeWorkspace(max_calls=4)
        collapsed = arb.run_4b_committee(
            result_4a=self.result_4a,
            cycle=self.cycle,
            decisions=self.decisions,
            proposals=[proposal, proposal],
            capabilities=committee_capabilities(),
            verified_evidence_registry=registry(),
            workspace=dup_occ_ws,
        )
        self.assertEqual(dup_occ_ws.call_count, 1)
        self.assertEqual(collapsed.rejected_proposals, ())
        # Blind pass-1 enforces a venue-state enum and a causal packet stamp.
        with self.assertRaises(ContractViolation) as bad_state:
            dataclasses.replace(
                blind_packet(),
                venue_states={"XAU": "BOGUS", "HERAT": "OPEN", "BUBBLE": "OPEN"},
            )
        self.assertEqual(bad_state.exception.code, "BLIND_INVALID_VENUE_STATE")
        with self.assertRaises(ContractViolation) as future_packet:
            arb.run_4b_committee(
                result_4a=self.result_4a,
                cycle=self.cycle,
                decisions=self.decisions,
                capabilities=committee_capabilities(),
                verified_evidence_registry=registry(),
                blind_packets=[blind_packet(as_of_epoch=ORIGIN)],
            )
        self.assertEqual(future_packet.exception.code, "BLIND_FUTURE_PACKET")

    # 37-40 Ex-ante conflict gate ---------------------------------------
    def test_conflict_gate_exact_arithmetic_and_abstain(self):
        curve = make_curve()
        assessment = sim.evaluate_post_absorption_conflict(
            tested_evidence_id="ev-live",
            reference_curve=curve,
            tested_bubble_observation_bps=-18.0,
            parity_forecast_bps=20.0,
            remaining_edge_bps=1.0,
            conflict_threshold_bps=5.0,
            min_calibrated_edge_bps=3.0,
        )
        self.assertAlmostEqual(assessment.expected_bubble_bps, -8.0)
        self.assertAlmostEqual(assessment.expected_total_bps, 12.0)
        self.assertAlmostEqual(assessment.signed_residual_bps, -10.0)
        self.assertAlmostEqual(assessment.severity_bps, 10.0)
        self.assertTrue(assessment.abstain_triggered)

    def test_conflict_gate_rejects_self_contamination(self):
        curve = make_curve(fitted_evidence_ids=("ev-fit",))
        with self.assertRaises(ContractViolation) as ctx:
            sim.evaluate_post_absorption_conflict(
                tested_evidence_id="ev-fit",
                reference_curve=curve,
                tested_bubble_observation_bps=0.0,
                parity_forecast_bps=10.0,
                remaining_edge_bps=1.0,
                conflict_threshold_bps=5.0,
                min_calibrated_edge_bps=2.0,
            )
        self.assertEqual(ctx.exception.code, "CONFLICT_SELF_CONTAMINATION")

    def test_conflict_gate_rejects_realized_or_future_observation(self):
        curve = make_curve()
        with self.assertRaises(ContractViolation) as realized:
            sim.evaluate_post_absorption_conflict(
                tested_evidence_id="ev-live",
                reference_curve=curve,
                tested_bubble_observation_bps=0.0,
                parity_forecast_bps=10.0,
                remaining_edge_bps=1.0,
                conflict_threshold_bps=5.0,
                min_calibrated_edge_bps=2.0,
                is_realized_outcome=True,
            )
        self.assertEqual(
            realized.exception.code, "REALIZED_MOVE_IN_EX_ANTE_CONFLICT"
        )
        with self.assertRaises(ContractViolation) as future:
            sim.evaluate_post_absorption_conflict(
                tested_evidence_id="ev-live",
                reference_curve=curve,
                tested_bubble_observation_bps=0.0,
                parity_forecast_bps=10.0,
                remaining_edge_bps=1.0,
                conflict_threshold_bps=5.0,
                min_calibrated_edge_bps=2.0,
                observed_epoch=ORIGIN + 10,
                information_cutoff_epoch=ORIGIN,
            )
        self.assertEqual(future.exception.code, "REALIZED_MOVE_IN_EX_ANTE_CONFLICT")

    def test_conflict_gate_does_not_abstain_with_edge(self):
        assessment = sim.evaluate_post_absorption_conflict(
            tested_evidence_id="ev-live",
            reference_curve=make_curve(),
            tested_bubble_observation_bps=-18.0,
            parity_forecast_bps=20.0,
            remaining_edge_bps=9.0,
            conflict_threshold_bps=5.0,
            min_calibrated_edge_bps=3.0,
        )
        self.assertFalse(assessment.abstain_triggered)

    # 41-47 run_4A cycle and safety locks -------------------------------
    def test_4a_emits_derived_messages_and_consumption_records(self):
        result = self.result_4a
        self.assertIsNone(result.abstain_reason)
        self.assertTrue(result.has_factor_paths)
        self.assertEqual(set(result.messages), {30, 60, 240})
        self.assertEqual(len(result.consumption_records), 9)
        for horizon, message in result.messages.items():
            self.assertTrue(message.predicts_abshodeh_return)
            self.assertEqual(message.target, "abshodeh_total")
            self.assertEqual(message.output_kind, "FULL_DISTRIBUTION")
            validate_quantiles(message.quantiles_bps)
            validate_message_for_decision(
                message,
                self.decisions[horizon],
                self.cycle,
                consumed_epoch=ORIGIN,
            )

    def test_4a_single_widening_per_common_cause_across_pillars(self):
        pillars = [
            sim.PillarInput(
                f"pillar-{index}",
                ("XAU", "HERAT", "ABSHODEH")[index % 3],
                ("XAU", "HERAT", "BUBBLE")[index % 3],
                delta_bps=1.0,
                common_cause_id="cc-shared" if index < 2 else None,
                sigma_multiplier=1.2 if index == 0 else 1.5,
            )
            for index in range(10)
        ]
        result = run_4a(pillar_inputs=pillars)
        self.assertEqual(len(result.pillar_ledger), 10)
        self.assertEqual(result.applied_common_cause_ids, ("cc-shared",))
        self.assertEqual(result.duplicate_widening_suppressed, ("cc-shared",))
        self.assertAlmostEqual(result.widening_factor, 1.2)
        self.assertFalse(result.pillar_ledger[1].widening_applied)

    def test_4a_degraded_missing_bubble_message_abstains(self):
        messages = make_messages(venues=("XAU", "HERAT"))
        result = run_4a(messages=messages)
        self.assertEqual(result.abstain_reason, sim.LOCK_DEGRADED_OPEN_DESK_ABSTAIN)
        for horizon in (30, 60, 240):
            self.assertEqual(
                dict(result.quantiles(horizon)),
                {key: 0.0 for key in ("P10", "P25", "P50", "P75", "P90")},
            )
        self.assertTrue(
            any(
                event.code == sim.LOCK_DEGRADED_OPEN_DESK_ABSTAIN
                for event in result.safety_events
            )
        )

    def test_4a_shield_bazaar_and_closed_zero_locks(self):
        shielded = run_4a(shield_active=True)
        self.assertEqual(shielded.abstain_reason, sim.LOCK_SHIELD_ABSTAIN)
        bazaar = run_4a(shield_active=True, bazaar_closure=True)
        self.assertEqual(bazaar.abstain_reason, sim.LOCK_BAZAAR_CLOSURE_ABSTAIN)
        closed = run_4a(masks=make_masks(tehran=[False] * 48))
        self.assertEqual(closed.abstain_reason, sim.LOCK_CLOSED_ZERO)
        self.assertTrue(
            all(value == 0.0 for value in closed.quantiles(60).values())
        )

    def test_4a_conflict_abstain_stops_before_4b(self):
        conflict = sim.ConflictAssessment(
            tested_evidence_id="ev-live",
            expected_bubble_bps=-8.0,
            expected_total_bps=12.0,
            signed_residual_bps=-10.0,
            severity_bps=10.0,
            abstain_triggered=True,
            conflict_threshold_bps=5.0,
            min_calibrated_edge_bps=3.0,
            remaining_edge_bps=1.0,
        )
        result = run_4a(conflicts=(conflict,))
        self.assertEqual(result.abstain_reason, sim.LOCK_CONFLICT_ABSTAIN)
        self.assertIn(
            sim.LOCK_CONFLICT_ABSTAIN, [event.code for event in result.safety_events]
        )

    def test_4a_late_message_is_degraded(self):
        decisions = make_decisions()
        messages = make_messages(decisions)
        late_authority = AuthorityKey(
            source="XAU",
            variant="stage3",
            model_version="factor",
            feature_version="stage3",
            output_kind="FACT",
            target="xau_ret",
            horizon="60",
            three_venue_state="x",
            availability_mask="111",
            policy_version="p",
        )
        messages[("XAU", 60)] = PodMessage(
            artifact_id="late-xau",
            cycle_id=CYCLE_ID,
            decision_id=decisions[60].decision_id,
            authority_key=late_authority,
            emitted_epoch=ORIGIN + 400,
            first_readable_epoch=ORIGIN + 410,
            expiry_epoch=decisions[60].target_close_epoch + 60,
            model_available=True,
            units="bps",
            validity="VALID",
            support=1,
            output_kind="FACT",
            target="xau_ret",
            predicts_abshodeh_return=False,
            capabilities=resolve_capability_grant(
                ("center",), declared_capabilities=("center",)
            ),
        )
        result = run_4a(messages=messages)
        self.assertEqual(result.abstain_reason, sim.LOCK_DEGRADED_OPEN_DESK_ABSTAIN)

    def test_4a_reopen_gap_guard_can_strictly_abstain(self):
        xau = [False, False, False, True] + [True] * 44
        result = run_4a(
            masks=make_masks(xau=xau),
            reopen_gap_floor_bps=1e6,
            strict_reopen_gap_guard=True,
        )
        self.assertEqual(result.abstain_reason, sim.LOCK_REOPEN_GAP_GUARD)
        self.assertIn(
            sim.LOCK_REOPEN_GAP_GUARD, [event.code for event in result.safety_events]
        )

    # 48-52 Blind pass-1 wall -------------------------------------------
    def test_blind_pass1_is_canonical_and_stable(self):
        early = arb.BlindHeadline("h1", "wire", "Gold steadies", ORIGIN - 660)
        late = arb.BlindHeadline("h2", "wire", "Herat opens", ORIGIN - 630)
        first = arb.build_blind_pass1_request(blind_packet((early, late)))
        second = arb.build_blind_pass1_request(blind_packet((late, early)))
        self.assertEqual(first.prompt_bytes, second.prompt_bytes)
        self.assertEqual(first.cache_key, second.cache_key)
        self.assertEqual(len(first.cache_key), 64)
        for token in arb.BLIND_FORBIDDEN_TOKENS:
            self.assertNotIn(token.lower(), first.prompt_bytes.decode("utf-8").lower())

    def test_blind_packet_rejects_future_headlines(self):
        future = arb.BlindHeadline("h", "wire", "future", ORIGIN + 60)
        with self.assertRaises(ContractViolation) as ctx:
            blind_packet((future,))
        self.assertEqual(ctx.exception.code, "BLIND_FUTURE_HEADLINE")

    def test_blind_wall_rejects_leaked_quantile_tokens(self):
        leaked = arb.BlindHeadline("h", "wire", "p50_bps 42", ORIGIN - 10)
        with self.assertRaises(ContractViolation) as ctx:
            arb.build_blind_pass1_request(
                blind_packet((leaked,), as_of_epoch=ORIGIN)
            )
        self.assertEqual(ctx.exception.code, "BLIND_WALL_BREACH")

    def test_blind_packet_mapping_rejects_upstream_fields(self):
        with self.assertRaises(ContractViolation) as ctx:
            arb.BlindObservationPacket.from_observation_mapping(
                {"quant_core_4a": {"p50_bps": 1.0}}
            )
        self.assertEqual(ctx.exception.code, "BLIND_UNKNOWN_FIELD")

    def test_cache_store_detects_content_collision_and_miss(self):
        request = arb.build_blind_pass1_request(blind_packet())
        cache = arb.IsolatedCacheStore()
        self.assertIsNone(cache.lookup(request))
        cache.record(request, "response")
        self.assertEqual(cache.lookup(request), "response")
        # ``P2-05``: a write-time content collision is rejected (no silent overwrite).
        with self.assertRaises(ContractViolation) as ctx:
            cache.record_raw(request.cache_key, request.prompt_bytes + b"x", "bad")
        self.assertEqual(ctx.exception.code, "CACHE_CONTENT_COLLISION")
        # A same-bytes different-response write is a response conflict.
        with self.assertRaises(ContractViolation) as conflict:
            cache.record_raw(request.cache_key, request.prompt_bytes, "different")
        self.assertEqual(conflict.exception.code, "CACHE_RESPONSE_CONFLICT")
        # Identical replay is idempotent, not an error.
        cache.record(request, "response")
        self.assertEqual(cache.lookup(request), "response")
        # A seeded store whose bytes differ is still caught at read time.
        seeded = arb.IsolatedCacheStore()
        seeded.record_raw(request.cache_key, request.prompt_bytes + b"x", "bad")
        with self.assertRaises(ContractViolation) as read_ctx:
            seeded.lookup(request)
        self.assertEqual(read_ctx.exception.code, "CACHE_CONTENT_COLLISION")

    # 53-62 Proposal validation and factor-only recomposition ----------
    def test_4b_rejects_direct_abshodeh_forms(self):
        cases = [
            make_proposal(dabshodeh_bps=4.0),
            make_proposal(shifts={"ABSHODEH": 5.0}),
            make_proposal(target="ABSHODEH"),
        ]
        for proposal in cases:
            with self.assertRaises(ContractViolation) as ctx:
                arb.validate_4b_proposal(
                    proposal,
                    cycle=self.cycle,
                    decisions=self.decisions,
                    verified_evidence_registry=registry(),
                )
            self.assertEqual(
                ctx.exception.code, "DIRECT_ABSHODEH_SHIFT_FORBIDDEN"
            )

    def test_4b_rejects_missing_or_future_incremental_evidence(self):
        for evidence in ((), ("missing",), ("ev-future",)):
            proposal = make_proposal(evidence=evidence)
            with self.assertRaises(ContractViolation) as ctx:
                arb.validate_4b_proposal(
                    proposal,
                    cycle=self.cycle,
                    decisions=self.decisions,
                    verified_evidence_registry=registry(),
                )
            self.assertEqual(
                ctx.exception.code, "UNVERIFIED_INCREMENTAL_EVIDENCE"
            )

    def test_4b_rejects_late_and_wrong_identity(self):
        late = make_proposal(emitted=ORIGIN + 400)
        with self.assertRaises(ContractViolation) as ctx:
            arb.validate_4b_proposal(
                late,
                cycle=self.cycle,
                decisions=self.decisions,
                verified_evidence_registry=registry(),
            )
        self.assertEqual(ctx.exception.code, "LATE_4B_RESPONSE")
        wrong_cycle = make_proposal(cycle_id="other-cycle")
        with self.assertRaises(ContractViolation) as ctx:
            arb.validate_4b_proposal(
                wrong_cycle,
                cycle=self.cycle,
                decisions=self.decisions,
                verified_evidence_registry=registry(),
            )
        self.assertEqual(ctx.exception.code, "WRONG_CYCLE_REPLAY")
        wrong_decision = make_proposal(decision_id="dec-missing")
        with self.assertRaises(ContractViolation) as ctx:
            arb.validate_4b_proposal(
                wrong_decision,
                cycle=self.cycle,
                decisions=self.decisions,
                verified_evidence_registry=registry(),
            )
        self.assertEqual(ctx.exception.code, "WRONG_DECISION_REPLAY")

    def test_4b_missing_factor_paths_preserves_4a_without_flat_shift(self):
        placeholder = dataclasses.replace(
            self.result_4a, ensemble=None, innovations=None
        )
        result = arb.recompose_4b_factor_only(
            placeholder,
            make_proposal(shifts={"XAU": 40.0}),
            cycle=self.cycle,
            decisions=self.decisions,
            verified_evidence_registry=registry(),
        )
        self.assertEqual(
            result.fallback_reason, arb.FALLBACK_MISSING_FACTOR_PATHS
        )
        self.assertFalse(result.flat_shift_fallback_used)
        self.assertTrue(result.preserved_4a)
        self.assertEqual(result.alpha, 0.0)
        for horizon in HORIZONS:
            self.assertEqual(
                dict(result.horizon_quantiles_bps[horizon]),
                dict(self.result_4a.quantiles(horizon)),
            )

    def test_4b_collective_caps_scale_and_keep_identity(self):
        result = arb.recompose_4b_factor_only(
            self.result_4a,
            make_proposal(shifts={"XAU": 2000.0}),
            cycle=self.cycle,
            decisions=self.decisions,
            verified_evidence_registry=registry(),
        )
        self.assertLess(result.alpha, 1.0)
        self.assertLessEqual(result.factor_identity_error, 1e-9)
        for horizon, cap in arb.COLLECTIVE_CAPS_BPS.items():
            drift = abs(
                result.p50_after_bps[horizon] - result.p50_4a_bps[horizon]
            )
            self.assertLessEqual(drift, cap + 1e-9)

    def test_4b_bubble_factor_shift_is_nonlinear_safe(self):
        result_4a = run_4a(innovations=constant_innovations(4))
        result = arb.recompose_4b_factor_only(
            result_4a,
            make_proposal(target="BUBBLE", shifts={"BUBBLE": 20.0}),
            cycle=self.cycle,
            decisions=self.decisions,
            verified_evidence_registry=registry(),
        )
        self.assertGreater(result.alpha, 0.0)
        self.assertLessEqual(result.factor_identity_error, 1e-9)
        for path in range(result.ensemble.n_paths):
            self.assertAlmostEqual(
                result.ensemble.cumulative_bubble_bps[path][47],
                20.0 * result.alpha,
                places=9,
            )

    def test_4b_zero_committee_weight_preserves_4a(self):
        result = arb.recompose_4b_factor_only(
            self.result_4a,
            make_proposal(weight=0.0),
            cycle=self.cycle,
            decisions=self.decisions,
            verified_evidence_registry=registry(),
        )
        self.assertEqual(result.alpha, 0.0)
        self.assertTrue(result.preserved_4a)
        self.assertEqual(
            dict(result.effective_shift_bps),
            {"XAU": 0.0, "HERAT": 0.0, "BUBBLE": 0.0},
        )

    def test_compatible_calibrator_orders_and_sums_probabilities(self):
        calibrator = arb.CompatibleCalibrator()
        ordered = calibrator.apply(
            {"P10": -5.0, "P25": -2.0, "P50": 0.0, "P75": 3.0, "P90": 4.0}
        )
        validate_quantiles(ordered)
        probabilities = calibrator.validate_probabilities(0.5, 0.2, 0.3)
        self.assertAlmostEqual(sum(probabilities.values()), 1.0)
        with self.assertRaises(ContractViolation) as ctx:
            calibrator.validate_probabilities(0.5, 0.5, 0.5)
        self.assertEqual(ctx.exception.code, "PROBABILITY_SUM")

    # 63-72 Committee isolation, authority and counterfactuals --------
    def test_committee_zero_exposure_preserves_4a_with_zero_calls(self):
        workspace = arb.IsolatedCommitteeWorkspace()
        result = arb.run_4b_committee(
            result_4a=self.result_4a,
            cycle=self.cycle,
            decisions=self.decisions,
            proposals=[make_proposal()],
            capabilities=None,
            verified_evidence_registry=registry(),
            workspace=workspace,
        )
        self.assertFalse(result.permission_applied)
        self.assertEqual(workspace.call_count, 0)
        for horizon in HORIZONS:
            self.assertEqual(
                dict(result.quantiles(horizon)),
                dict(self.result_4a.quantiles(horizon)),
            )
        self.assertTrue(
            all(item.code == "COMMITTEE_EXPOSURE_MISSING" for item in result.rejected_proposals)
        )

    def test_committee_abstained_4a_is_locked(self):
        shielded = run_4a(shield_active=True)
        result = arb.run_4b_committee(
            result_4a=shielded,
            cycle=self.cycle,
            decisions=self.decisions,
            proposals=[make_proposal()],
            capabilities=committee_capabilities(),
            verified_evidence_registry=registry(),
        )
        self.assertEqual(result.abstain_reason, sim.LOCK_SHIELD_ABSTAIN)
        self.assertEqual(
            [event.code for event in result.lock_events],
            [sim.LOCK_SHIELD_ABSTAIN],
        )
        self.assertEqual(
            dict(result.quantiles(60)), dict(shielded.quantiles(60))
        )

    def test_passive_family_mutation_is_numerically_inert(self):
        first = arb.run_4b_committee(
            result_4a=self.result_4a,
            cycle=self.cycle,
            decisions=self.decisions,
            capabilities=committee_capabilities(),
            verified_evidence_registry=registry(),
            passive_family_forecasts={"p2_shadow": 0.0, "price_anchor": 0.0},
        )
        second = arb.run_4b_committee(
            result_4a=self.result_4a,
            cycle=self.cycle,
            decisions=self.decisions,
            capabilities=committee_capabilities(),
            verified_evidence_registry=registry(),
            passive_family_forecasts={"p2_shadow": 99.0, "price_anchor": -99.0},
        )
        for horizon in HORIZONS:
            self.assertEqual(
                dict(first.quantiles(horizon)), dict(second.quantiles(horizon))
            )
        self.assertEqual(second.passive_observation.applied_weight, 0.0)
        self.assertTrue(second.passive_observation.ignored)
        guard = arb.PassiveFamilyGuard(())
        self.assertEqual(guard.family_id, arb.PASSIVE_FAMILY_ID)
        self.assertEqual(guard.authorize_numeric_weight(0.0), 0.0)
        with self.assertRaises(ContractViolation) as ctx:
            guard.authorize_numeric_weight(0.5)
        self.assertEqual(ctx.exception.code, "PASSIVE_FAMILY_UNAUTHORIZED")

    def test_workspace_budget_fails_closed(self):
        workspace = arb.IsolatedCommitteeWorkspace(max_calls=1)
        with self.assertRaises(ContractViolation) as ctx:
            arb.run_4b_committee(
                result_4a=self.result_4a,
                cycle=self.cycle,
                decisions=self.decisions,
                proposals=[
                    make_proposal(proposal_id="p1"),
                    make_proposal(proposal_id="p2"),
                ],
                capabilities=committee_capabilities(),
                verified_evidence_registry=registry(),
                workspace=workspace,
            )
        self.assertEqual(ctx.exception.code, "BUDGET_EXHAUSTED")

    def test_workspace_retry_is_idempotent_and_charged_once(self):
        workspace = arb.IsolatedCommitteeWorkspace(max_calls=5)
        proposal = make_proposal()
        result = arb.run_4b_committee(
            result_4a=self.result_4a,
            cycle=self.cycle,
            decisions=self.decisions,
            proposals=[proposal, proposal],
            capabilities=committee_capabilities(),
            verified_evidence_registry=registry(),
            workspace=workspace,
        )
        self.assertEqual(workspace.call_count, 1)
        self.assertEqual(result.rejected_proposals, ())
        single = arb.run_4b_committee(
            result_4a=self.result_4a,
            cycle=self.cycle,
            decisions=self.decisions,
            proposals=[proposal],
            capabilities=committee_capabilities(),
            verified_evidence_registry=registry(),
        )
        for horizon in HORIZONS:
            self.assertEqual(
                dict(result.quantiles(horizon)), dict(single.quantiles(horizon))
            )

    def test_workspace_trust_store_is_zero_floored_and_capped(self):
        workspace = arb.IsolatedCommitteeWorkspace()
        self.assertEqual(workspace.set_weight("node", 2.0), 1.0)
        self.assertEqual(workspace.set_weight("node", -3.0), 0.0)
        workspace.register_trust("capped", 0.4)
        self.assertEqual(workspace.set_weight("capped", 0.9), 0.4)
        snapshot = workspace.snapshot()
        self.assertEqual(snapshot.trust_weights["node"], 0.0)
        self.assertEqual(snapshot.trust_weights["capped"], 0.4)

    def test_committee_emits_all_paired_counterfactual_branches(self):
        result = arb.run_4b_committee(
            result_4a=self.result_4a,
            cycle=self.cycle,
            decisions=self.decisions,
            proposals=[make_proposal()],
            capabilities=committee_capabilities(),
            verified_evidence_registry=registry(),
        )
        self.assertEqual(set(result.branches), set(arb.COMMITTEE_BRANCHES))
        for horizon in HORIZONS:
            self.assertEqual(
                dict(result.branch(arb.BRANCH_QUANT_CORE_4A, horizon)),
                dict(self.result_4a.quantiles(horizon)),
            )
            self.assertEqual(
                dict(result.branch(arb.BRANCH_CRITIC, horizon)),
                dict(self.result_4a.quantiles(horizon)),
            )
            self.assertEqual(
                dict(result.branch(arb.BRANCH_CATALYST, horizon)),
                dict(result.branch(arb.BRANCH_FINAL, horizon)),
            )
        self.assertTrue(result.permission_applied)

    def test_committee_rejects_direct_abshodeh_and_preserves_4a(self):
        direct = make_proposal(proposal_id="direct", dabshodeh_bps=6.0)
        result = arb.run_4b_committee(
            result_4a=self.result_4a,
            cycle=self.cycle,
            decisions=self.decisions,
            proposals=[direct],
            capabilities=committee_capabilities(),
            verified_evidence_registry=registry(),
        )
        self.assertEqual(
            [item.code for item in result.rejected_proposals],
            ["DIRECT_ABSHODEH_SHIFT_FORBIDDEN"],
        )
        for horizon in HORIZONS:
            self.assertEqual(
                dict(result.quantiles(horizon)),
                dict(self.result_4a.quantiles(horizon)),
            )

    def test_committee_rejects_late_response_and_preserves_4a(self):
        late = make_proposal(
            proposal_id="late", emitted=ORIGIN + 400, consumed=ORIGIN + 401
        )
        result = arb.run_4b_committee(
            result_4a=self.result_4a,
            cycle=self.cycle,
            decisions=self.decisions,
            proposals=[late],
            capabilities=committee_capabilities(),
            verified_evidence_registry=registry(),
        )
        self.assertEqual(
            [item.code for item in result.rejected_proposals], ["LATE_4B_RESPONSE"]
        )
        self.assertEqual(
            dict(result.quantiles(60)), dict(self.result_4a.quantiles(60))
        )

    def test_committee_reopen_gap_guard_falls_back_to_4a(self):
        xau = [False, False, False, True] + [True] * 44
        result_4a = run_4a(masks=make_masks(xau=xau))
        result = arb.run_4b_committee(
            result_4a=result_4a,
            cycle=self.cycle,
            decisions=self.decisions,
            proposals=[make_proposal()],
            capabilities=committee_capabilities(),
            verified_evidence_registry=registry(),
            reopen_z=1000.0,
        )
        self.assertIn(
            sim.LOCK_REOPEN_GAP_GUARD,
            [event.code for event in result.lock_events],
        )
        self.assertEqual(
            dict(result.quantiles(60)), dict(result_4a.quantiles(60))
        )

    def test_committee_blind_retry_uses_cache_without_extra_call(self):
        workspace = arb.IsolatedCommitteeWorkspace(max_calls=5)
        packet = blind_packet()
        result = arb.run_4b_committee(
            result_4a=self.result_4a,
            cycle=self.cycle,
            decisions=self.decisions,
            capabilities=committee_capabilities(),
            verified_evidence_registry=registry(),
            blind_packets=[packet, packet],
            blind_response_fn=lambda request: "{}",
            workspace=workspace,
        )
        self.assertEqual(len(result.blind_requests), 2)
        self.assertEqual(workspace.call_count, 1)
        self.assertEqual(len(workspace.provider_recordings), 1)
        self.assertEqual(workspace.snapshot().cache_size, 1)

    def test_committee_derived_message_is_valid_and_predicts_total(self):
        result = arb.run_4b_committee(
            result_4a=self.result_4a,
            cycle=self.cycle,
            decisions=self.decisions,
            proposals=[make_proposal()],
            capabilities=committee_capabilities(),
            verified_evidence_registry=registry(),
        )
        for horizon, message in result.messages.items():
            self.assertTrue(message.predicts_abshodeh_return)
            self.assertEqual(message.target, "abshodeh_total")
            validate_message_for_decision(
                message,
                self.decisions[horizon],
                self.cycle,
                consumed_epoch=ORIGIN,
            )
        self.assertTrue(
            any(
                record.consumer_node == "pod_v32.4b_selfcheck"
                for record in result.consumption_records
            )
        )

    def test_committee_consumes_4a_messages_into_records(self):
        result = arb.run_4b_committee(
            result_4a=self.result_4a,
            cycle=self.cycle,
            decisions=self.decisions,
            proposals=[make_proposal()],
            capabilities=committee_capabilities(),
            verified_evidence_registry=registry(),
        )
        input_records = [
            record
            for record in result.consumption_records
            if record.consumer_node == "pod_v32.4b_input"
        ]
        self.assertEqual(len(input_records), 3)
        self.assertTrue(
            all(
                record.consumed_capabilities == frozenset({"center"})
                for record in input_records
            )
        )

    def test_committee_single_widening_marks_already_applied_cause(self):
        stacked = run_4a(
            pillar_inputs=[
                sim.PillarInput(
                    "pillar",
                    "XAU",
                    "XAU",
                    delta_bps=1.0,
                    common_cause_id="cc-4a",
                    sigma_multiplier=1.3,
                )
            ]
        )
        result = arb.run_4b_committee(
            result_4a=stacked,
            cycle=self.cycle,
            decisions=self.decisions,
            proposals=[make_proposal(common_cause="cc-4a")],
            capabilities=committee_capabilities(),
            verified_evidence_registry=registry(),
        )
        self.assertEqual(result.already_applied_common_causes, ("cc-4a",))
        self.assertIn("cc-4a", result.applied_common_cause_ids)

    # -- Adversarial break-test regressions --------------------------------

    def test_widening_preserves_p50_and_survives_4b_recomposition(self):
        base_4a = run_4a(
            pillar_inputs=[
                sim.PillarInput(
                    "directional", "XAU", "XAU", delta_bps=24.0
                )
            ]
        )
        widened_4a = run_4a(
            pillar_inputs=[
                sim.PillarInput(
                    "directional",
                    "XAU",
                    "XAU",
                    delta_bps=24.0,
                    common_cause_id="cc-widen",
                    sigma_multiplier=1.5,
                )
            ]
        )
        for horizon in HORIZONS:
            base_q = base_4a.quantiles(horizon)
            wide_q = widened_4a.quantiles(horizon)
            self.assertAlmostEqual(wide_q["P50"], base_q["P50"], places=9)
            base_iqr = base_q["P90"] - base_q["P10"]
            wide_iqr = wide_q["P90"] - wide_q["P10"]
            self.assertAlmostEqual(wide_iqr, 1.5 * base_iqr, places=9)

        recomp = arb.run_4b_committee(
            result_4a=widened_4a,
            cycle=self.cycle,
            decisions=self.decisions,
            proposals=[make_proposal(shifts={"XAU": 5.0})],
            capabilities=committee_capabilities(),
            verified_evidence_registry=registry(),
        )
        self.assertGreater(
            recomp.quantiles(60)["P90"] - recomp.quantiles(60)["P10"],
            (base_4a.quantiles(60)["P90"] - base_4a.quantiles(60)["P10"]) * 1.4,
        )

    def test_tehran_closed_parity_does_not_shift_open_kink(self):
        tehran_open = tuple(step >= 12 for step in range(48))
        masks = sim.VenueStepMasks(
            xau_open=(True,) * 48,
            herat_open=(True,) * 48,
            tehran_open=tehran_open,
        )
        r_x = [[0.0] * 48]
        r_h = [[0.0] * 48]
        r_x[0][2] = -100.0
        r_h[0][15] = 10.0
        innovations = sim.LatentInnovations(
            r_x_bps=tuple(tuple(row) for row in r_x),
            r_h_bps=tuple(tuple(row) for row in r_h),
            eps_b_bps=((0.0,) * 48,),
            generator_mode=sim.GENERATOR_GAUSSIAN_FALLBACK,
        )
        curve = sim.ConditionalBubbleCurve(
            flat_p50_bps=0.0, beta_up=-0.6, beta_down=-0.2
        )
        ensemble = sim.simulate_trajectory_ensemble(
            make_origin(), masks, curve, innovations, cycle_id="closed-kink"
        )
        self.assertAlmostEqual(ensemble.delta_b_bps[0][2], 100.0, places=9)
        self.assertAlmostEqual(ensemble.delta_b_bps[0][15], -6.0, places=9)
        self.assertAlmostEqual(ensemble.cumulative_r_a_bps[0][47], 4.0, places=9)

    def test_authority_key_reflects_actual_venue_open_states(self):
        masks = sim.VenueStepMasks(
            xau_open=(False,) * 48,
            herat_open=(True,) * 48,
            tehran_open=(True,) * 48,
        )
        result_4a = run_4a(
            masks=masks,
            messages=make_messages(venues=("HERAT", "BUBBLE")),
        )
        key_4a = result_4a.message(60).authority_key
        self.assertEqual(key_4a.three_venue_state, "TEHRAN_OPEN|HERAT_OPEN|XAU_CLOSED")
        self.assertEqual(key_4a.availability_mask, "011")

        result_4b = arb.run_4b_committee(
            result_4a=result_4a,
            cycle=self.cycle,
            decisions=self.decisions,
            proposals=[make_proposal(target="HERAT", shifts={"HERAT": 5.0})],
            capabilities=committee_capabilities(),
            verified_evidence_registry=registry(),
        )
        key_4b = result_4b.message(60).authority_key
        self.assertEqual(key_4b.three_venue_state, "TEHRAN_OPEN|HERAT_OPEN|XAU_CLOSED")
        self.assertEqual(key_4b.availability_mask, "011")

    def test_decayed_zero_trust_workspace_weight_collapses_committee_to_4a(self):
        workspace = arb.IsolatedCommitteeWorkspace()
        workspace.set_weight("catalyst", 0.0)
        result = arb.run_4b_committee(
            result_4a=self.result_4a,
            cycle=self.cycle,
            decisions=self.decisions,
            proposals=[make_proposal(shifts={"XAU": 15.0})],
            capabilities=committee_capabilities(),
            verified_evidence_registry=registry(),
            workspace=workspace,
        )
        for horizon in HORIZONS:
            self.assertEqual(
                dict(result.quantiles(horizon)),
                dict(self.result_4a.quantiles(horizon)),
            )

    def test_dabshodeh_bps_key_variant_rejected_as_direct_abshodeh(self):
        with self.assertRaises(ContractViolation) as caught:
            arb.validate_4b_proposal(
                make_proposal(shifts={"dabshodeh_bps": 5.0}),
                cycle=self.cycle,
                decisions=self.decisions,
                verified_evidence_registry=registry(),
            )
        self.assertEqual(caught.exception.code, "DIRECT_ABSHODEH_SHIFT_FORBIDDEN")

    def test_stage3_pure_stdlib_ast_check(self):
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
        for filename in ("sim_4a.py", "arb_4b.py"):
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


if __name__ == "__main__":
    unittest.main()
