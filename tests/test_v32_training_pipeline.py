"""Fast unit tests for the isolated V3.2 historical training pipeline.

These tests use a tiny one-day real-offer parity slice plus synthetic datasets;
they never run the full historical training or the untouched holdout.
"""

from __future__ import annotations

import importlib.util
import math
import sys
import unittest
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.market_intelligence.pod_v32.clock_calendar import classify_venue_instant
from core.market_intelligence.pod_v32.oof_combiner import (
    ClusterSpec,
    FrozenDeskCombinerFit,
    SpecialistSpec,
)
from core.market_intelligence.pod_v32_training.brain_4a_and_eval import (
    _v31_quantiles_and_samples,
    build_holdout_record,
    crosscheck_vectorized_engine,
    desk_curves_to_step_drifts,
    effective_curve_for_drifts,
    run_anchor_4a,
    run_dev_pipeline,
    run_holdout_pipeline,
    sample_historical_innovations,
    simulate_trajectory_vectorized,
    verify_future_label_invariance,
    verify_missing_horizon_label_invariance,
)
from core.market_intelligence.pod_v32.sim_4a import (
    ConditionalBubbleCurve,
    OriginPrices,
    VenueStepMasks,
)
from core.market_intelligence.pod_v32_training.bundle_io import (
    compute_bundle_sha256,
    load_staging_bundle,
)
from core.market_intelligence.pod_v32_training.dataset_builder import (
    FEATURE_BLOCKS,
    AnchorRow,
    MacroArchive,
    NewsArchive,
    TrainingDataset,
    assign_fold_ids,
    build_chronological_splits,
    build_dataset,
    build_live_anchor_rows,
    candidate_anchor_epochs,
    compute_anchor_label,
    load_ohlcv_grid,
)
from core.market_intelligence.pod_v32_training.desk_models import (
    CausalPatternMiner,
    SequenceHead,
    TimePillarModel,
    _TORCH_AVAILABLE,
    combiner_predict_p50,
    gate_desk_combiner_on_dev_oof,
    tune_combiner_lambda_on_dev,
)
from core.market_intelligence.pod_v32_training.offer_features_fast import (
    DEFAULT_OFFERS_TAIL,
    OFFER_COLUMNS,
    OfferEngineEvent,
    OfferFeatureTensors,
    extract_single_anchor_offer_features,
    load_offers_frame,
    submarket_for,
    verify_engine_parity,
)

TEHRAN = ZoneInfo("Asia/Tehran")


def _synthetic_dataset(sessions: int = 108, horizon: int = 60) -> TrainingDataset:
    rng = np.random.default_rng(7)
    base = 1787203800  # first canonical Tehran anchor of 2026-08-20
    rows: list[AnchorRow] = []
    names: dict[str, np.ndarray] = {}
    for block, keys in FEATURE_BLOCKS.items():
        names[block] = rng.normal(size=len(keys)).astype(np.float32)
    for index in range(sessions):
        origin = base + index * 86400
        session_id = datetime.fromtimestamp(origin, TEHRAN).date().isoformat()
        features = {block: values.copy() for block, values in names.items()}
        features["time_context"] = np.array(
            [9.0, 30.0, float(index % 6), 0.0, 1.0, 0.0, 1.0], dtype=np.float32
        )
        delta = float(rng.normal() * 30.0)
        rx = float(rng.normal() * 20.0)
        rh = float(rng.normal() * 20.0)
        target = origin + 60 * horizon
        rows.append(
            AnchorRow(
                anchor_id=f"{origin}-{horizon}",
                origin_close_epoch=origin,
                target_close_epoch=target,
                horizon_minutes=horizon,
                tehran_session_id=session_id,
                label_available_epoch=target,
                origin_abshodeh_toman=110_000_000.0,
                origin_herat_toman=110_000_000.0,
                origin_xau_usd=4400.0,
                origin_parity_toman=110_000_000.0,
                origin_bubble_bps=10.0,
                target_abshodeh_toman=110_000_000.0,
                target_bubble_bps=10.0 + delta,
                r_a_bps=rx + rh + delta,
                r_x_bps=rx,
                r_h_bps=rh,
                delta_b_bps=delta,
                is_xau_open_origin=True,
                is_xau_open_target=True,
                bubble_regime_bin="NEUTRAL",
                features=features,
            )
        )
    dataset = TrainingDataset(
        rows=tuple(rows),
        sessions=tuple(sorted({row.tehran_session_id for row in rows})),
        feature_names=FEATURE_BLOCKS,
    )
    return assign_fold_ids(dataset, build_chronological_splits(dataset))


def _synthetic_offer(dataset: TrainingDataset) -> OfferFeatureTensors:
    rng = np.random.default_rng(11)
    anchors = np.asarray(dataset.anchors(), dtype=np.int64)
    count = len(anchors)
    engine_b = rng.normal(size=(count, 128, 26)).astype(np.float32)
    engine_b[:, :, [2, 4, 5]] = 0.0
    masks = np.zeros((count, 128, 4), dtype=np.float32)
    masks[:, :, 0] = 1.0
    return OfferFeatureTensors(
        anchor_epochs=anchors,
        engine_a=rng.normal(size=(count, 158)).astype(np.float32),
        engine_b=engine_b,
        masks=masks,
        skipped=rng.normal(size=(count, 6)).astype(np.float32),
    )


class OfferParityTests(unittest.TestCase):
    """One-day real-offer parity + zero future-offer leakage."""

    @classmethod
    def setUpClass(cls) -> None:
        import pandas as pd

        frame = pd.read_parquet(DEFAULT_OFFERS_TAIL, engine="pyarrow")
        frame = frame.sort_values(
            ["occurred_epoch", "available_epoch", "source_sequence"], kind="mergesort"
        ).reset_index(drop=True)
        cls.grid = load_ohlcv_grid()
        first = int(frame["occurred_epoch"].min()) + 3600
        last = int(frame["occurred_epoch"].max()) - 3600
        anchors = [
            epoch for epoch in candidate_anchor_epochs(cls.grid)
            if first <= epoch <= last
        ]
        if len(anchors) < 2:
            anchors = [
                epoch for epoch in candidate_anchor_epochs(cls.grid)
                if first <= epoch <= last + 86400
            ]
        cls.anchors = anchors[:4]
        lo = min(cls.anchors) - 3600
        hi = max(cls.anchors) + 3600
        cls.frame = frame[
            (frame["occurred_epoch"] >= lo) & (frame["occurred_epoch"] <= hi)
        ].reset_index(drop=True)

    def test_submarket_mapping(self) -> None:
        self.assertEqual(submarket_for("PAPER_NORMAL", "TOMORROW"), ("TOMORROW", "PAPER_NORMAL"))
        self.assertEqual(submarket_for("PHYSICAL", "TOMORROW"), ("PHYS_TMR", "PHYSICAL"))
        self.assertEqual(submarket_for("PAPER_SWIM", "TOMORROW"), ("SWIM_TMR", "PAPER_SWIM"))
        self.assertEqual(submarket_for("PAPER_REVERSE", "TOMORROW"), ("REV_TMR", "PAPER_REVERSE"))
        self.assertEqual(submarket_for("PHYSICAL", "TODAY"), ("PHYS_TDY", "PHYSICAL"))
        self.assertEqual(
            submarket_for("PAPER_NORMAL", "TODAY"), ("PN_TDY", "PAPER_NORMAL")
        )

    def test_engine_parity_and_zero_future_leak(self) -> None:
        self.assertTrue(len(self.frame) > 100)
        report = verify_engine_parity(self.frame, self.anchors)
        self.assertLess(report["max_abs_diff"], 1e-5)
        self.assertEqual(report["future_max_abs_diff"], 0.0)


class SplitPurgingTests(unittest.TestCase):
    def test_purged_chronological_splits(self) -> None:
        dataset = _synthetic_dataset(108)
        plan = dataset.splits
        self.assertIsNotNone(plan)
        self.assertEqual(len(plan.sessions), 108)
        self.assertEqual(len(plan.holdout_sessions), 40)
        self.assertEqual(len(plan.embargo_sessions), 2)
        self.assertEqual(len(plan.dev_sessions), 66)
        self.assertEqual(len(plan.warmup_sessions), 24)
        self.assertEqual([fold.name for fold in plan.folds], [f"W{i}" for i in range(1, 7)])
        for fold in plan.folds:
            self.assertEqual(len(fold.val_sessions), 7)
            self.assertEqual(fold.fit_cutoff_epoch, fold.val_start_epoch - 86400)
            self.assertLessEqual(len(fold.inner_tr_sessions) + len(fold.inner_es_sessions), len(fold.train_sessions))
        dev = set(plan.warmup_sessions) | set(plan.dev_sessions)
        self.assertFalse(dev & set(plan.embargo_sessions))
        self.assertFalse(dev & set(plan.holdout_sessions))
        self.assertFalse(set(plan.embargo_sessions) & set(plan.holdout_sessions))
        self.assertEqual(
            sorted(set(plan.holdout_groups["H1"]) | set(plan.holdout_groups["H2"]) | set(plan.holdout_groups["H3"]) | set(plan.holdout_groups["H4"])),
            sorted(plan.holdout_sessions),
        )
        self.assertEqual(len(plan.holdout_groups["H1"]), 10)
        self.assertGreaterEqual(plan.holdout_start_epoch - plan.training_cutoff_epoch, 48 * 3600)


class OutcomeAccountingTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.grid = load_ohlcv_grid()
        cls.anchors = candidate_anchor_epochs(cls.grid)[::137][:8]

    def test_exact_label_identity(self) -> None:
        checked = 0
        for anchor in self.anchors:
            for horizon in (30, 60, 240):
                label = compute_anchor_label(self.grid, anchor, horizon)
                if label is None:
                    continue
                checked += 1
                self.assertLess(
                    abs(label.r_a_bps - (label.r_x_bps + label.r_h_bps + label.delta_b_bps)),
                    1e-8,
                )
                self.assertGreater(label.target_abshodeh_toman, 0.0)
                self.assertEqual(label.target_close_epoch, anchor + 60 * horizon)
        self.assertGreater(checked, 0)

    def test_xau_closed_zero_innovation(self) -> None:
        for anchor in self.anchors:
            label = compute_anchor_label(self.grid, anchor, 60)
            if label is None:
                continue
            origin_open = classify_venue_instant("XAU", anchor).is_open
            if not origin_open and not label.is_xau_open_target:
                self.assertEqual(label.r_x_bps, 0.0)


@unittest.skipUnless(_TORCH_AVAILABLE, "torch is required")
class SequenceNetTests(unittest.TestCase):
    def test_forward_backward_and_reserved_zero(self) -> None:
        rng = np.random.default_rng(3)
        seq = rng.normal(size=(6, 128, 26)).astype(np.float32)
        seq[:, :, [2, 4, 5]] = 0.0
        masks = np.zeros((6, 128, 4), dtype=np.float32)
        masks[:, :, 0] = 1.0
        masks[:, 10:30, 1] = 1.0
        skipped = rng.normal(size=(6, 6)).astype(np.float32)
        target = rng.normal(size=6) * 40.0
        head = SequenceHead(seed=5, threads=1, epochs=2)
        head.fit(seq, masks, skipped, target, seq, masks, skipped, target)
        prediction = head.predict(seq, masks, skipped)
        self.assertEqual(prediction.shape, (6,))
        self.assertTrue(np.all(np.isfinite(prediction)))
        # A polluted reserved channel must fail the forward assertion.
        bad = seq.copy()
        bad[:, 0, 2] = 1.0
        with self.assertRaises(AssertionError):
            head.predict(bad, masks, skipped)


class InvarianceTests(unittest.TestCase):
    def test_synthetic_future_label_invariance(self) -> None:
        dataset = _synthetic_dataset(108)
        offer = _synthetic_offer(dataset)
        report = verify_future_label_invariance(dataset, offer, workers=1)
        self.assertEqual(report["max_abs_pred_diff"], 0.0)
        self.assertGreater(report["mutated_rows"], 0.0)
        self.assertGreater(report["evaluated_rows"], 0.0)


class VectorizedEngineTests(unittest.TestCase):
    def test_vectorized_engine_matches_sim_4a(self) -> None:
        rng = np.random.default_rng(13)
        origin = OriginPrices(xau_usd=4400.0, herat_toman=111_000_000.0, abshodeh_toman=110_500_000.0)
        masks = VenueStepMasks.from_calendar(1787230800)
        curve = ConditionalBubbleCurve(flat_p50_bps=-1.5, beta_up=-0.2, beta_down=-0.35)
        innovations = sample_historical_innovations(
            {
                "r_x": rng.normal(size=400),
                "r_h": rng.normal(size=400),
                "eps_b": rng.normal(size=400),
            },
            n_paths=32,
            seed=17,
            sigma_x_bps=25.0,
            sigma_h_bps=20.0,
            sigma_b_bps=10.0,
            masks=masks,
        )
        report = crosscheck_vectorized_engine(origin, masks, curve, innovations)
        self.assertLess(report["max_path_identity_err"], 1e-8)
        self.assertLess(report["max_quantile_diff_bps"], 1e-8)
        self.assertLess(report["max_sigma_diff_bps"], 1e-8)
        drifts = desk_curves_to_step_drifts(
            {
                "XAU": {30: 4.5, 60: 9.0, 240: 18.0},
                "HERAT": {30: -2.0, 60: -5.0, 240: -12.0},
                "BUBBLE": {30: 1.5, 60: 3.0, 240: 6.0},
            },
            masks,
        )
        zero_flat_curve = ConditionalBubbleCurve(flat_p50_bps=0.0, beta_up=-0.2, beta_down=-0.35)
        report_drift = crosscheck_vectorized_engine(
            origin, masks, zero_flat_curve, innovations, desk_step_drifts=drifts
        )
        self.assertLess(report_drift["max_path_identity_err"], 1e-8)
        self.assertLess(report_drift["max_quantile_diff_bps"], 1e-8)
        self.assertLess(report_drift["max_sigma_diff_bps"], 1e-8)


class NoDoubleCountAndEndToEndTests(unittest.TestCase):
    def test_build_holdout_record_defaults_to_ra_and_no_double_count(self) -> None:
        dataset = _synthetic_dataset(60, horizon=60)
        row = dataset.rows[0]
        q = {"P10": -20.0, "P25": -10.0, "P50": 0.0, "P75": 10.0, "P90": 20.0}
        rec = build_holdout_record(
            row,
            horizon_minutes=60,
            raw_quantiles=q,
            raw_sigma_bps=15.0,
            raw_samples=[row.r_a_bps] * 8,
            policy_quantiles=q,
            policy_sigma_bps=15.0,
        )
        self.assertAlmostEqual(rec.realized_return_bps, row.r_a_bps, places=6)

        origin = OriginPrices(xau_usd=4400.0, herat_toman=111_000_000.0, abshodeh_toman=110_500_000.0)
        masks = VenueStepMasks.from_calendar(row.origin_close_epoch)
        pool = {"r_x": np.zeros(200), "r_h": np.zeros(200), "eps_b": np.zeros(200)}
        curve = ConditionalBubbleCurve(flat_p50_bps=25.0, beta_up=0.0, beta_down=0.0)
        drifts = desk_curves_to_step_drifts({"XAU": {}, "HERAT": {}, "BUBBLE": {60: 12.0}}, masks)
        res = run_anchor_4a(row, curve, pool, n_paths=16, seed=1, desk_step_drifts=drifts)
        self.assertAlmostEqual(float(res["quantiles"][60]["P50"]), 12.0, places=5)

    def test_v31_skewed_quantiles_stay_monotone(self) -> None:
        q_map, samples = _v31_quantiles_and_samples(-82.241, -70.0, 50.0, n=128)
        self.assertLessEqual(q_map["P10"], q_map["P25"])
        self.assertLessEqual(q_map["P25"], q_map["P50"])
        self.assertLessEqual(q_map["P50"], q_map["P75"])
        self.assertLessEqual(q_map["P75"], q_map["P90"])
        self.assertEqual(len(samples), 128)
        self.assertLess(float(samples[0]), -70.0)
        self.assertGreater(float(samples[-1]), -70.0)

    def test_orthogonalized_innovations_prevent_double_absorption(self) -> None:
        rng = np.random.default_rng(29)
        n_bars = 48 * 20
        rx = rng.normal(0.0, 10.0, size=n_bars)
        rh = rng.normal(0.0, 12.0, size=n_bars)
        # Historical correlated bubble innovations (mean-reverting parity move)
        eps = -0.4 * (rx + rh) + rng.normal(0.0, 8.0, size=n_bars)
        pool = {"r_x": rx, "r_h": rh, "eps_b": eps}
        # Open Tehran / XAU / Herat weekday daytime origin (48 open steps)
        origin_epoch = 1787203800
        weekday_epoch = origin_epoch + 4 * 86400
        masks = VenueStepMasks.from_calendar(weekday_epoch)
        self.assertEqual(sum(masks.tehran_open), 48)
        curve = ConditionalBubbleCurve(flat_p50_bps=0.0, beta_up=-0.35, beta_down=-0.45)
        zero_curve = ConditionalBubbleCurve(flat_p50_bps=0.0, beta_up=0.0, beta_down=0.0)
        sx = float(np.std(rx) * math.sqrt(48))
        sh = float(np.std(rh) * math.sqrt(48))
        sb = float(np.std(eps) * math.sqrt(48))
        inn_raw = sample_historical_innovations(
            pool,
            n_paths=256,
            seed=41,
            sigma_x_bps=sx,
            sigma_h_bps=sh,
            sigma_b_bps=sb,
            masks=masks,
            curve=None,
        )
        inn_fixed = sample_historical_innovations(
            pool,
            n_paths=256,
            seed=41,
            sigma_x_bps=sx,
            sigma_h_bps=sh,
            sigma_b_bps=sb,
            masks=masks,
            curve=curve,
        )
        origin = OriginPrices(xau_usd=4400.0, herat_toman=111_000_000.0, abshodeh_toman=110_500_000.0)
        ens_true = simulate_trajectory_vectorized(origin, masks, zero_curve, inn_raw)
        ens_double = simulate_trajectory_vectorized(origin, masks, curve, inn_raw)
        ens_fixed = simulate_trajectory_vectorized(origin, masks, curve, inn_fixed)
        self.assertLess(ens_fixed.max_identity_err, 1e-8)
        self.assertLess(ens_double.sigma_bps[240] / ens_true.sigma_bps[240], 0.88)
        self.assertAlmostEqual(ens_fixed.sigma_bps[240] / ens_true.sigma_bps[240], 1.0, delta=0.05)

    def test_end_to_end_synthetic_dev_and_holdout_flow(self) -> None:
        base_60 = _synthetic_dataset(55, horizon=60)
        base_240 = _synthetic_dataset(55, horizon=240)
        rows = sorted(list(base_60.rows) + list(base_240.rows), key=lambda r: (r.origin_close_epoch, r.horizon_minutes))
        combined = TrainingDataset(
            rows=tuple(rows),
            sessions=base_60.sessions,
            feature_names=FEATURE_BLOCKS,
        )
        dataset = assign_fold_ids(combined, build_chronological_splits(combined))
        offer = _synthetic_offer(dataset)
        artifacts = run_dev_pipeline(dataset, offer, horizons=(60, 240), workers=1, seq_threads=1, grid=None, n_paths=16)
        self.assertIn("combiners", artifacts["horizons"][60])
        self.assertIn("XAU", artifacts["horizons"][60]["combiners"])
        self.assertIn("HERAT", artifacts["horizons"][60]["combiners"])
        self.assertIn("BUBBLE", artifacts["horizons"][60]["combiners"])
        holdout = run_holdout_pipeline(dataset, offer, artifacts, self.GridStub(self.grid if hasattr(self, "grid") else load_ohlcv_grid()), n_paths=16, workers=1)
        self.assertTrue(holdout["evaluation"]["integrity"]["is_valid"] if "is_valid" in holdout["evaluation"]["integrity"] else "anchor_count" in holdout["evaluation"])
        self.assertLess(holdout["physics_checks"]["max_identity_err"], 1e-8)
        self.assertIn("holdout_parity", holdout["slices"])

    class GridStub:
        def __init__(self, grid) -> None:
            self._grid = grid
            self.source_path = ""

        def get(self, code: str):
            return self._grid.get(code)


class StageACombinerAndCurveTests(unittest.TestCase):
    def test_zero_weight_combiner_collapse_suppresses_intercept(self) -> None:
        fit = FrozenDeskCombinerFit(
            desk="BUBBLE",
            model_version="stage-a-test-v1",
            fit_cutoff_epoch=1_787_000_000,
            embargo_seconds=86400,
            lam=36.0,
            total_weight_cap=1.0,
            group_weight_caps={},
            clusters=(
                ClusterSpec(
                    cluster_id="c0",
                    member_names=("abs_tech",),
                    representative_vector=(0.0,),
                    group="core",
                ),
            ),
            weights=(0.0,),
            weight_bounds=(0.0, 1.0),
            clip_bounds=(-30.0, 30.0),
            centering_medians={"abs_tech": 0.0},
            fallback_masks={},
            residual_intercept_bps=12.5,
            residual_sigma_bps=10.0,
            min_sigma_bps=1.0,
            training_rows=200,
            selection_rows=200,
            specialist_meta={"abs_tech": SpecialistSpec(name="abs_tech")},
        )
        origin = 1_787_000_000 + 86400
        kwargs = dict(
            origin_epoch=origin,
            horizon_minutes=60,
            baseline_p50_bps=7.5,
            baseline_sigma_bps=10.0,
            signals={"abs_tech": 100.0},
        )
        self.assertEqual(combiner_predict_p50(fit, **kwargs), 7.5)
        self.assertEqual(
            combiner_predict_p50(
                fit, **kwargs, suppress_unconditional_intercept=True
            ),
            7.5,
        )
        self.assertEqual(
            combiner_predict_p50(
                fit, **kwargs, suppress_unconditional_intercept=False
            ),
            7.5,
        )

    def test_effective_curve_zeroes_flat_for_explicit_drifts(self) -> None:
        curve = ConditionalBubbleCurve(
            flat_p50_bps=9.0,
            beta_up=-0.2,
            beta_down=-0.3,
            clip_min_bps=-40.0,
            clip_max_bps=40.0,
        )
        zero_drifts = {
            "BUBBLE": [0.0] * 48,
            "XAU": [0.0] * 48,
            "HERAT": [0.0] * 48,
        }
        effective = effective_curve_for_drifts(curve, zero_drifts)
        self.assertEqual(effective.flat_p50_bps, 0.0)
        self.assertEqual(effective.beta_up, curve.beta_up)
        self.assertEqual(effective.beta_down, curve.beta_down)
        self.assertEqual(effective.clip_min_bps, curve.clip_min_bps)
        self.assertEqual(effective.clip_max_bps, curve.clip_max_bps)
        # No explicit desk drift mapping always keeps the fitted flat center.
        self.assertIs(effective_curve_for_drifts(curve, None), curve)


class StageAFeatureParityTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.grid = load_ohlcv_grid()
        cls.anchors = candidate_anchor_epochs(cls.grid)

    def test_build_live_anchor_rows_bit_parity(self) -> None:
        usable = [
            anchor
            for anchor in self.anchors
            if all(
                compute_anchor_label(self.grid, anchor, horizon) is not None
                for horizon in (30, 60, 240)
            )
        ]
        self.assertGreater(len(usable), 30)
        anchor = usable[25]
        news = NewsArchive(*(np.zeros(0, dtype=np.float64) for _ in range(7)))
        macro = MacroArchive(*(np.zeros(0, dtype=np.float64) for _ in range(4)))
        dataset = build_dataset(
            grid=self.grid,
            news=news,
            macro=macro,
            end_epoch=anchor,
            with_splits=False,
        )
        historical = {
            row.horizon_minutes: row
            for row in dataset.rows
            if row.origin_close_epoch == anchor
        }
        live_rows = build_live_anchor_rows(self.grid, news, macro, anchor)
        self.assertEqual(len(live_rows), 3)
        for live_row in live_rows:
            self.assertIn(live_row.horizon_minutes, historical)
            hist = historical[live_row.horizon_minutes]
            for block in FEATURE_BLOCKS:
                self.assertEqual(live_row.features[block].dtype, np.float32)
                self.assertTrue(
                    np.array_equal(
                        live_row.features[block], hist.features[block]
                    ),
                    f"{block} drifted for horizon {live_row.horizon_minutes}",
                )
            self.assertEqual(live_row.bubble_regime_bin, hist.bubble_regime_bin)
            self.assertEqual(live_row.origin_bubble_bps, hist.origin_bubble_bps)
            self.assertEqual(live_row.origin_parity_toman, hist.origin_parity_toman)
            self.assertEqual(live_row.origin_abshodeh_toman, hist.origin_abshodeh_toman)
            self.assertEqual(live_row.origin_herat_toman, hist.origin_herat_toman)
            self.assertEqual(live_row.origin_xau_usd, hist.origin_xau_usd)
            self.assertEqual(live_row.is_xau_open_origin, hist.is_xau_open_origin)
            self.assertEqual(live_row.target_close_epoch, hist.target_close_epoch)
            self.assertEqual(live_row.label_available_epoch, live_row.target_close_epoch)
            self.assertEqual(live_row.r_a_bps, 0.0)
            self.assertEqual(live_row.r_x_bps, 0.0)
            self.assertEqual(live_row.r_h_bps, 0.0)
            self.assertEqual(live_row.delta_b_bps, 0.0)
            self.assertEqual(
                live_row.target_abshodeh_toman, live_row.origin_abshodeh_toman
            )
            self.assertEqual(live_row.target_bubble_bps, live_row.origin_bubble_bps)

    def test_extract_single_anchor_offer_features_parity_and_leakage(self) -> None:
        import pandas as pd

        from core.market_intelligence.pod_v32_training.offer_features_fast import (
            build_offer_feature_tensors,
        )

        epoch = 1787203800
        records: list[dict[str, object]] = []

        def add(
            occurred: int,
            available: int,
            side: str,
            price: float,
            form: str = "PAPER_NORMAL",
            settlement: str = "TOMORROW",
        ) -> None:
            records.append(
                {
                    "occurred_epoch": int(occurred),
                    "available_epoch": int(available),
                    "persisted_epoch": int(available),
                    "source_sequence": len(records),
                    "trade_form": form,
                    "settlement": settlement,
                    "side": side,
                    "raw_price_toman": float(price),
                    "quantity": 2.0,
                    "is_ml_spot_eligible": True,
                    "is_conditional": False,
                    "quality_state": "ELIGIBLE",
                }
            )

        for index in range(60):
            occurred = epoch - 1700 + index * 25
            add(
                occurred,
                occurred + 5,
                "BUY" if index % 2 == 0 else "SELL",
                110_000_000.0 + 1_000.0 * (index % 7),
            )
        for index in range(20):
            occurred = epoch - 1600 + index * 60
            add(
                occurred,
                occurred + 5,
                "BUY" if index % 2 == 0 else "SELL",
                111_000_000.0 + 500.0 * (index % 5),
                form="PHYSICAL",
            )
        # Not yet occurred at the anchor.
        for index in range(10):
            add(epoch + 30 + index * 30, epoch + 35 + index * 30, "BUY", 112_000_000.0)
        # Occurred in-window but only became known after the anchor.
        for index in range(5):
            add(epoch - 800 + index * 100, epoch + 300, "SELL", 109_000_000.0)

        frame = pd.DataFrame(records, columns=list(OFFER_COLUMNS))
        frame["is_ml_spot_eligible"] = frame["is_ml_spot_eligible"].astype(bool)
        frame["is_conditional"] = frame["is_conditional"].astype(bool)
        frame = frame.sort_values(
            ["occurred_epoch", "available_epoch", "source_sequence"],
            kind="mergesort",
        ).reset_index(drop=True)

        tensors, count = extract_single_anchor_offer_features(
            epoch, offers_frame=frame
        )
        fast = build_offer_feature_tensors(
            [epoch], frame=frame, workers=1, use_cache=False
        )
        self.assertEqual(count, 80)
        self.assertTrue(np.array_equal(tensors.anchor_epochs, fast.anchor_epochs))
        self.assertTrue(np.array_equal(tensors.engine_a, fast.engine_a))
        self.assertTrue(np.array_equal(tensors.engine_b, fast.engine_b))
        self.assertTrue(np.array_equal(tensors.masks, fast.masks))
        self.assertTrue(np.array_equal(tensors.skipped, fast.skipped))
        self.assertTrue(np.all(tensors.engine_b[:, :, [2, 4, 5]] == 0.0))

        future_row = {
            "occurred_epoch": epoch + 5,
            "available_epoch": epoch + 10,
            "persisted_epoch": epoch + 10,
            "source_sequence": 100_000,
            "trade_form": "PAPER_NORMAL",
            "settlement": "TOMORROW",
            "side": "BUY",
            "raw_price_toman": 1.0e12,
            "quantity": 9.0,
            "is_ml_spot_eligible": True,
            "is_conditional": False,
            "quality_state": "ELIGIBLE",
        }
        mutated = pd.concat(
            [frame, pd.DataFrame([future_row], columns=list(OFFER_COLUMNS))],
            ignore_index=True,
        )
        leaked, leaked_count = extract_single_anchor_offer_features(
            epoch, offers_frame=mutated
        )
        self.assertEqual(leaked_count, count)
        leak_diff = max(
            float(np.max(np.abs(tensors.engine_a - leaked.engine_a))),
            float(np.max(np.abs(tensors.engine_b - leaked.engine_b))),
            float(np.max(np.abs(tensors.masks - leaked.masks))),
            float(np.max(np.abs(tensors.skipped - leaked.skipped))),
        )
        self.assertEqual(leak_diff, 0.0)


class StagingGuardTests(unittest.TestCase):
    def test_refuses_live_paths(self) -> None:
        spec = importlib.util.spec_from_file_location(
            "train_and_eval_pod_v32",
            ROOT / "scripts" / "train_and_eval_pod_v32.py",
        )
        module = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = module
        assert spec.loader is not None
        spec.loader.exec_module(module)
        with self.assertRaises(ValueError):
            module.validate_staging_dir(
                "/srv/trading-bot/market-data/research-models/pod-orchestrator/run"
            )
        with self.assertRaises(ValueError):
            module.validate_staging_dir(
                "/srv/trading-bot/production-data/market-pipeline/snapshots/run"
            )
        with self.assertRaises(ValueError):
            module.validate_staging_dir("/tmp/combined_offers.parquet")
        import tempfile

        allowed = Path(tempfile.gettempdir()) / "v32_training_guard_test"
        self.assertEqual(module.validate_staging_dir(allowed), allowed.resolve())


class StagingBundleRoundTripTests(unittest.TestCase):
    @staticmethod
    def _freeze_safe(obj: object) -> object:
        from collections.abc import Mapping as _Mapping
        from dataclasses import fields as _fields, is_dataclass as _is_dataclass

        if isinstance(obj, _Mapping):
            return {
                key: StagingBundleRoundTripTests._freeze_safe(value)
                for key, value in obj.items()
            }
        if isinstance(obj, tuple):
            return tuple(
                StagingBundleRoundTripTests._freeze_safe(value) for value in obj
            )
        if isinstance(obj, list):
            return [
                StagingBundleRoundTripTests._freeze_safe(value) for value in obj
            ]
        if _is_dataclass(obj) and not isinstance(obj, type):
            return {
                field.name: StagingBundleRoundTripTests._freeze_safe(
                    getattr(obj, field.name)
                )
                for field in _fields(obj)
            }
        return obj

    def test_load_staging_bundle_roundtrip(self) -> None:
        import json
        import pickle
        import tempfile

        import torch

        from core.market_intelligence.pod_v32_training.desk_models import (
            predict_desk_centers,
        )

        dataset = _synthetic_dataset(55, horizon=60)
        offer = _synthetic_offer(dataset)
        artifacts = run_dev_pipeline(
            dataset,
            offer,
            horizons=(60,),
            workers=1,
            seq_threads=1,
            grid=None,
            n_paths=16,
        )
        bundle = artifacts["horizons"][60]
        fb = bundle["final_bundle"]
        directory = Path(tempfile.mkdtemp(prefix="pod_v32_staging_bundle_"))
        freeze = self._freeze_safe

        payload: dict[str, object] = {"horizons": {}, "ttm": {}, "splits": {}}
        torch_payload: dict[str, object] = {
            "format": "pod-v32-training-engine-b-v2",
            "sequence_length": 128,
            "channels": 26,
            "reserved_zero_indices": [2, 4, 5],
            "horizons": {},
        }
        self._populate_payload(
            payload, torch_payload, bundle, artifacts["ttm"], freeze
        )
        with open(directory / "models.pkl", "wb") as handle:
            pickle.dump(payload, handle)
        torch.save(torch_payload, directory / "engine_b_weights.pt")
        (directory / "manifest.json").write_text(
            json.dumps(
                {
                    "bundle_id": "pod-v32-stage-a-test",
                    "created_epoch": 1787203800,
                    "git_commit_sha": "deadbeef",
                    "ttm_enabled": False,
                    "splits": {},
                    "horizons": [60],
                },
                indent=2,
                sort_keys=True,
            ),
            encoding="utf-8",
        )
        self._verify_roundtrip(
            directory, dataset, offer, bundle, fb, predict_desk_centers
        )

    @staticmethod
    def _populate_payload(payload, torch_payload, bundle, ttm, freeze) -> None:
        fb = bundle["final_bundle"]
        payload["horizons"]["60"] = {
            "lambda": bundle["lambda"],
            "desk_lambdas": bundle.get("desk_lambdas", {}),
            "combiners": {
                desk: freeze(fit) for desk, fit in bundle["combiners"].items()
            },
            "combiner_signature": bundle["combiner_fit"].signature(),
            "calibration_fit": freeze(bundle["calibration_fit"]),
            "calibration_floor_sigma_bps": bundle.get(
                "calibration_floor_sigma_bps", 10.0
            ),
            "curve": freeze(bundle["curve"]),
            "time_pillar": bundle["time_pillar"],
            "selected_time_variant": bundle.get("selected_time_variant", "none"),
            "dev_ra_empirical_sigma_bps": bundle.get(
                "dev_ra_empirical_sigma_bps", 35.0
            ),
            "final_bundle": {
                "horizon_minutes": fb.horizon_minutes,
                "fit_cutoff_epoch": fb.fit_cutoff_epoch,
                "b0_fit": freeze(fb.b0_fit),
                "xau_model": fb.xau_model,
                "herat_tech_model": fb.herat_tech_model,
                "herat_pattern_model": fb.herat_pattern_model,
                "abs_model": fb.abs_model,
                "engine_a_model": fb.engine_a_model,
                "pattern_miner_model": fb.pattern_miner_model,
                "cross_pod_model": fb.cross_pod_model,
                "news_xau_model": fb.news_xau_model,
                "news_herat_model": fb.news_herat_model,
                "news_abs_model": fb.news_abs_model,
                "time_pillar": fb.time_pillar,
            },
        }
        payload["ttm"] = {"train_rows": ttm.train_rows, "model": ttm.model}
        if fb.seq_head is not None:
            torch_payload["horizons"]["60"] = {
                "train_rows": fb.seq_head.train_rows,
                "state_dict": {
                    key: value.detach().cpu()
                    for key, value in fb.seq_head.model.state_dict().items()
                },
            }

    def _verify_roundtrip(
        self, directory, dataset, offer, bundle, fb, predict_desk_centers
    ) -> None:
        loaded = load_staging_bundle(directory)
        self.assertEqual(loaded.bundle_sha256, compute_bundle_sha256(directory))
        import hashlib

        expected_sha = hashlib.sha256()
        for name in ("engine_b_weights.pt", "manifest.json", "models.pkl"):
            expected_sha.update((Path(directory) / name).read_bytes())
        self.assertEqual(loaded.bundle_sha256, expected_sha.hexdigest())
        self.assertEqual(loaded.bundle_id, "pod-v32-stage-a-test")
        self.assertEqual(loaded.git_commit_sha, "deadbeef")
        self.assertFalse(loaded.ttm_enabled)
        self.assertIn(60, loaded.horizons)
        loaded_h = loaded.horizons[60]
        self.assertEqual(
            loaded_h.combiner_signature, bundle["combiner_fit"].signature()
        )
        self.assertEqual(
            loaded_h.selected_time_variant, bundle["selected_time_variant"]
        )
        self.assertEqual(
            loaded_h.calibration_fit.global_scale,
            bundle["calibration_fit"].global_scale,
        )
        for key in loaded_h.calibration_fit.group_sessions:
            self.assertIsInstance(key, tuple)
            self.assertEqual(len(key), 3)
            self.assertIsInstance(key[0], int)
            self.assertIsInstance(key[1], str)
            self.assertIsInstance(key[2], str)
        for key in loaded_h.calibration_fit.group_residual_quantiles:
            self.assertIsInstance(key, tuple)
        self.assertEqual(len(loaded_h.combiners), 3)
        self.assertEqual(loaded_h.fold_bundle.fold_name, "FINAL")
        self.assertIsNotNone(loaded_h.fold_bundle.seq_head)

        holdout_rows = [
            row
            for row in dataset.for_horizon(60)
            if row.tehran_session_id in set(dataset.splits.holdout_sessions)
        ][:6]
        self.assertTrue(holdout_rows)
        live, _ = predict_desk_centers(fb, bundle["combiners"], holdout_rows, offer)
        reloaded, _ = predict_desk_centers(
            loaded_h.fold_bundle, loaded_h.combiners, holdout_rows, offer
        )
        roundtrip_max_abs_diff = max(
            abs(float(live_item[key]) - float(reloaded_item[key]))
            for live_item, reloaded_item in zip(live, reloaded)
            for key in ("xau_p50", "herat_p50", "bubble_p50", "b0_mr_p50")
        )
        self.assertLess(roundtrip_max_abs_diff, 1e-6)


class OfferAnchorCausalityRegressionTests(unittest.TestCase):
    """``P0-01``/``P0-02``/``P0-04``/``P1-01``/``P1-04``/``P1-05`` regressions."""

    EPOCH = 1787203800

    @staticmethod
    def _record(
        occurred: int,
        available: int,
        sequence: int,
        side: str,
        price: float,
        *,
        form: str = "PAPER_NORMAL",
        settlement: str = "TOMORROW",
        persisted: int | None = None,
        eligible: bool = True,
        conditional: bool = False,
    ) -> dict[str, object]:
        return {
            "occurred_epoch": np.int64(occurred),
            "available_epoch": np.int64(available),
            "persisted_epoch": np.int64(available if persisted is None else persisted),
            "source_sequence": np.int64(sequence),
            "trade_form": form,
            "settlement": settlement,
            "side": side,
            "raw_price_toman": np.float64(price),
            "quantity": np.float64(2.0),
            "is_ml_spot_eligible": eligible,
            "is_conditional": conditional,
            "quality_state": "ELIGIBLE",
        }

    @staticmethod
    def _frame(records: list[dict[str, object]]):
        import pandas as pd

        frame = pd.DataFrame(records, columns=list(OFFER_COLUMNS))
        frame["is_ml_spot_eligible"] = frame["is_ml_spot_eligible"].astype(bool)
        frame["is_conditional"] = frame["is_conditional"].astype(bool)
        frame["persisted_epoch"] = frame["persisted_epoch"].astype("int64")
        return frame.sort_values(
            ["occurred_epoch", "available_epoch", "persisted_epoch", "source_sequence"],
            kind="mergesort",
        ).reset_index(drop=True)

    def _primary_records(self, count: int = 30) -> list[dict[str, object]]:
        return [
            self._record(
                self.EPOCH - 1700 + index * 40,
                self.EPOCH - 1695 + index * 40,
                index,
                "BUY" if index % 2 else "SELL",
                110_000_000.0 + 2_000.0 * index,
            )
            for index in range(count)
        ]

    def test_future_persisted_and_ineligible_offers_never_leak(self) -> None:
        epoch = self.EPOCH
        baseline, baseline_count = extract_single_anchor_offer_features(
            epoch, offers_frame=self._frame(self._primary_records())
        )

        # ``P0-01``: occurred/available in the past but persisted after the
        # anchor must stay completely invisible.
        persisted_frame = self._frame(
            self._primary_records()
            + [
                self._record(
                    epoch - 20,
                    epoch - 19,
                    500,
                    "BUY",
                    1.0e12,
                    persisted=epoch + 900,
                )
            ]
        )
        leaked, leaked_count = extract_single_anchor_offer_features(
            epoch, offers_frame=persisted_frame
        )
        self.assertEqual(leaked_count, baseline_count)
        leak_diff = max(
            float(np.max(np.abs(baseline.engine_a - leaked.engine_a))),
            float(np.max(np.abs(baseline.engine_b - leaked.engine_b))),
            float(np.max(np.abs(baseline.masks - leaked.masks))),
            float(np.max(np.abs(baseline.skipped - leaked.skipped))),
        )
        self.assertEqual(leak_diff, 0.0)

        # Non-conditional, non-ML-spot-eligible offers are completely filtered out.
        ineligible_frame = self._frame(
            self._primary_records()
            + [
                self._record(
                    epoch - 700,
                    epoch - 690,
                    501,
                    "BUY",
                    120_000_000.0,
                    eligible=False,
                    conditional=False,
                )
            ]
        )
        dropped_aux, _ = extract_single_anchor_offer_features(
            epoch, offers_frame=ineligible_frame
        )
        self.assertTrue(np.array_equal(baseline.engine_b, dropped_aux.engine_b))
        self.assertTrue(np.array_equal(baseline.masks, dropped_aux.masks))
        self.assertTrue(np.array_equal(baseline.skipped, dropped_aux.skipped))
        self.assertTrue(np.array_equal(baseline.engine_a, dropped_aux.engine_a))

        # Auxiliary conditional / secondary-submarket offers stay excluded from
        # Engine B and primary spot virtual_spread_bps_last while feeding Engine A.
        from core.market_intelligence.pod_v32.offer_engines import ENGINE_A_COLUMNS

        aux_frame = self._frame(
            self._primary_records()
            + [
                self._record(
                    epoch - 200,
                    epoch - 190,
                    502,
                    "BUY",
                    125_000_000.0,
                    form="PHYSICAL",
                    settlement="TOMORROW",
                    eligible=False,
                    conditional=True,
                )
            ]
        )
        auxiliary, _ = extract_single_anchor_offer_features(
            epoch, offers_frame=aux_frame
        )
        self.assertTrue(np.array_equal(baseline.engine_b, auxiliary.engine_b))
        self.assertTrue(np.array_equal(baseline.masks, auxiliary.masks))
        self.assertTrue(np.array_equal(baseline.skipped, auxiliary.skipped))
        self.assertFalse(np.array_equal(baseline.engine_a, auxiliary.engine_a))
        vspread_idx = ENGINE_A_COLUMNS.index("virtual_spread_bps_last")
        self.assertEqual(
            float(baseline.engine_a[0, vspread_idx]),
            float(auxiliary.engine_a[0, vspread_idx]),
        )

    def test_engine_b_stays_primary_submarket_only_above_400_secondary(self) -> None:
        epoch = self.EPOCH
        primary, primary_count = extract_single_anchor_offer_features(
            epoch, offers_frame=self._frame(self._primary_records())
        )
        # ``P0-02`` / ``P1-01``: 420 SECONDARY/CASH offers arrive inside the
        # last 420 seconds, i.e. closer to the anchor than every primary offer.
        noisy = self._primary_records()
        for index in range(420):
            occurred = epoch - 420 + index
            noisy.append(
                self._record(
                    occurred,
                    occurred + 1,
                    1000 + index,
                    "BUY" if index % 2 else "SELL",
                    111_000_000.0 + 500.0 * (index % 11),
                    form="PHYSICAL" if index % 2 else "PAPER_NORMAL",
                    settlement="TOMORROW" if index % 2 else "TODAY",
                )
            )
        mixed, mixed_count = extract_single_anchor_offer_features(
            epoch, offers_frame=self._frame(noisy)
        )
        self.assertEqual(mixed_count, primary_count + 420)
        # The trailing 128-token Engine B sequence must remain primary-only.
        self.assertTrue(np.array_equal(primary.engine_b, mixed.engine_b))
        self.assertTrue(np.array_equal(primary.masks, mixed.masks))
        self.assertTrue(np.array_equal(primary.skipped, mixed.skipped))
        # Engine A intentionally still models the auxiliary submarkets.
        self.assertFalse(np.array_equal(primary.engine_a, mixed.engine_a))

    def test_carry_cache_never_peeks_before_the_first_bar(self) -> None:
        # ``P1-04``: freshness bounds are explicit contract constants.
        from core.market_intelligence.pod_v32_training.dataset_builder import (
            LABEL_PUBLICATION_LAG_SECONDS,
            XAU_OPEN_MAX_AGE_SECONDS,
            OhlcvSeries,
            _CarryCache,
        )

        self.assertEqual(XAU_OPEN_MAX_AGE_SECONDS, 1800)
        self.assertEqual(LABEL_PUBLICATION_LAG_SECONDS, 60)

        def series(code: str, epochs: list[int]) -> OhlcvSeries:
            stamps = np.asarray(epochs, dtype=np.int64)
            closes = np.asarray([100.0 + i for i in range(len(epochs))])
            zeros = np.zeros(len(epochs), dtype=np.float64)
            return OhlcvSeries(
                code=code,
                close_epochs=stamps,
                close=closes,
                high=zeros,
                low=zeros,
                buy_count=np.zeros(len(epochs), dtype=np.int64),
                sell_count=np.zeros(len(epochs), dtype=np.int64),
            )

        paper = series("ABSHODEH_PAPER_TOMORROW", [300, 600, 900, 1500, 1800, 2100])
        other = series("ABSHODEH_PHYSICAL_TOMORROW", [1200, 1500, 1800, 2100])
        cache = _CarryCache()
        stamps, carry = cache._build(paper, other)
        self.assertTrue(np.array_equal(stamps, paper.close_epochs))
        # ``P0-04``: no bar at-or-before 300/600/900 exists, so the old clipped
        # position produced a *negative* age future peek instead of NaN.
        self.assertTrue(np.all(np.isnan(carry[:3])))
        self.assertTrue(np.all(np.isfinite(carry[3:])))
        self.assertEqual(float(cache.median_at(paper, other, 900)), 0.0)

    def test_missing_horizon_labels_never_move_a_forecast(self) -> None:
        # ``P0-05``: desk centres are ex-ante, so 30m/60m 4A p50s must be
        # bit-identical whether {30}, {30, 60} or {30, 60, 240} labels survive.
        parts = [_synthetic_dataset(52, horizon=horizon) for horizon in (30, 60, 240)]
        rows = sorted(
            (row for part in parts for row in part.rows),
            key=lambda row: (row.origin_close_epoch, row.horizon_minutes),
        )
        combined = TrainingDataset(
            rows=tuple(rows),
            sessions=parts[0].sessions,
            feature_names=FEATURE_BLOCKS,
        )
        dataset = assign_fold_ids(combined, build_chronological_splits(combined))
        offer = _synthetic_offer(dataset)
        artifacts = run_dev_pipeline(
            dataset,
            offer,
            horizons=(30, 60, 240),
            workers=1,
            seq_threads=1,
            grid=None,
            n_paths=8,
        )
        report = verify_missing_horizon_label_invariance(
            dataset,
            offer,
            load_ohlcv_grid(),
            artifacts=artifacts,
            workers=1,
            n_paths=8,
        )
        self.assertEqual(report["max_abs_p50_diff_bps"], 0.0)
        self.assertEqual(report["evaluated_horizons"], 3.0)
        self.assertGreater(report["evaluated_origins"], 0.0)


class CodexV325AuditRegressionTests(unittest.TestCase):
    """Comprehensive Step 4 regressions for V3.2.5."""

    EPOCH = 1796832000

    @staticmethod
    def _build_frame(rows: list[dict[str, object]]):
        import pandas as pd

        cols = list(OFFER_COLUMNS)
        if any("fact_id" in row for row in rows):
            cols = cols + ["fact_id"]
        frame = pd.DataFrame(rows, columns=cols)
        frame["is_ml_spot_eligible"] = frame["is_ml_spot_eligible"].astype(bool)
        frame["is_conditional"] = frame["is_conditional"].astype(bool)
        return frame

    @staticmethod
    def _offer_row(
        occurred: float,
        known: float,
        seq: int,
        side: str,
        price: float,
        *,
        fact_id: str | None = None,
    ) -> dict[str, object]:
        row: dict[str, object] = {
            "occurred_epoch": float(occurred),
            "available_epoch": float(known),
            "persisted_epoch": float(known),
            "source_sequence": int(seq),
            "trade_form": "PAPER_NORMAL",
            "settlement": "TOMORROW",
            "side": side,
            "raw_price_toman": float(price),
            "quantity": 2.0,
            "is_ml_spot_eligible": True,
            "is_conditional": False,
            "quality_state": "ELIGIBLE",
        }
        if fact_id is not None:
            row["fact_id"] = fact_id
        return row

    def test_subsecond_offer_and_order_reversed_fact_dedup_and_train_live_parity(self) -> None:
        epoch = self.EPOCH
        base_rows = [
            self._offer_row(
                epoch - 1600 + i * 50,
                epoch - 1595 + i * 50,
                i,
                "BUY" if i % 2 == 0 else "SELL",
                110_000_000.0 + 1000.0 * i,
                fact_id=f"f-{i}",
            )
            for i in range(25)
        ]
        # +0.9s sub-second offer occurred in the past but becomes known after epoch.
        subsec_rows = base_rows + [
            self._offer_row(
                epoch - 5.0,
                epoch + 0.9,
                999,
                "BUY",
                125_000_000.0,
                fact_id="f-subsec",
            )
        ]
        t_base, c_base = extract_single_anchor_offer_features(
            epoch, offers_frame=self._build_frame(base_rows)
        )
        t_sub, c_sub = extract_single_anchor_offer_features(
            epoch, offers_frame=self._build_frame(subsec_rows)
        )
        self.assertEqual(c_base, c_sub)
        self.assertEqual(float(np.max(np.abs(t_base.engine_a - t_sub.engine_a))), 0.0)
        self.assertEqual(float(np.max(np.abs(t_base.engine_b - t_sub.engine_b))), 0.0)

        # Duplicate fact_id and reversed input order give bit-identical features.
        dup_rows = list(reversed(base_rows)) + [
            {**base_rows[5], "available_epoch": float(epoch - 1), "persisted_epoch": float(epoch - 1)},
        ]
        t_dup, c_dup = extract_single_anchor_offer_features(
            epoch, offers_frame=self._build_frame(dup_rows)
        )
        self.assertEqual(c_base, c_dup)
        self.assertEqual(float(np.max(np.abs(t_base.engine_a - t_dup.engine_a))), 0.0)
        self.assertEqual(float(np.max(np.abs(t_base.engine_b - t_dup.engine_b))), 0.0)

        # Train (_process_day_offers) == Live (extract_single_anchor_offer_features) exact 0.0 diff.
        from datetime import datetime
        from zoneinfo import ZoneInfo
        from core.market_intelligence.pod_v32_training.offer_features_fast import (
            _day_offer_rows,
            _process_day_offers,
        )

        tehran_day = datetime.fromtimestamp(epoch, ZoneInfo("Asia/Tehran")).date().isoformat()
        day_start = epoch - 3600
        day_end = epoch + 3600
        day_rows = _day_offer_rows(self._build_frame(base_rows), day_start, day_end)
        batch = _process_day_offers(
            {
                "anchors": [epoch],
                "rows": day_rows,
            }
        )
        self.assertEqual(
            float(np.max(np.abs(t_base.engine_a[0] - batch["engine_a"][0]))), 0.0
        )
        self.assertEqual(
            float(np.max(np.abs(t_base.engine_b[0] - batch["engine_b"][0]))), 0.0
        )

    def test_nested_walk_forward_oof_lambda_isolation(self) -> None:
        from dataclasses import replace as dc_replace
        from core.market_intelligence.pod_v32_training.desk_models import (
            predict_fold,
            run_dev_oof,
            tune_combiner_lambda_on_dev,
        )

        dataset = _synthetic_dataset(108, horizon=60)
        offer = _synthetic_offer(dataset)
        oof = run_dev_oof(dataset, offer, 60, workers=1, seq_threads=1)
        base_tune = tune_combiner_lambda_on_dev("BUBBLE", oof)
        fold_names = sorted(
            {str(r["fold"]) for r in oof},
            key=lambda f: min(int(r["origin_close_epoch"]) for r in oof if str(r["fold"]) == f),
        )
        self.assertGreaterEqual(len(fold_names), 4)
        f2, f3 = fold_names[1], fold_names[2]
        mutated_oof = [
            {**rec, "realized_delta": float(rec["realized_delta"]) + 900.0}
            if str(rec["fold"]) == f3
            else rec
            for rec in oof
        ]
        mut_tune = tune_combiner_lambda_on_dev("BUBBLE", mutated_oof)
        self.assertEqual(base_tune["fits"][f2].lam, mut_tune["fits"][f2].lam)
        self.assertEqual(base_tune["fits"][f2].weights, mut_tune["fits"][f2].weights)

    def test_macro_initial_zero_and_return_bps_max_gap(self) -> None:
        import sqlite3
        import tempfile
        from core.market_intelligence.pod_v32_training.dataset_builder import (
            OhlcvSeries,
            _return_bps,
            load_macro_archive,
        )

        with tempfile.TemporaryDirectory() as directory:
            db_path = Path(directory) / "macro.sqlite3"
            conn = sqlite3.connect(str(db_path))
            conn.execute(
                "CREATE TABLE macro_calendar_events ("
                "event_epoch INTEGER, initial_surprise_z REAL, surprise_z REAL, "
                "initial_actual_epoch INTEGER, forecast_updated_epoch INTEGER)"
            )
            conn.execute(
                "INSERT INTO macro_calendar_events VALUES (?, 0.0, 3.5, ?, ?)",
                (1796800000, 1796800010, 1796790000),
            )
            conn.commit()
            conn.close()
            macro = load_macro_archive(db_path)
            surprise, upcoming, just_rel = macro.features(1796800300)
            self.assertEqual(surprise, 0.0)
            self.assertEqual(just_rel, 1.0)
            self.assertEqual(upcoming, 0.0)

        # 48,900s overnight gap exceeds 1800s max_gap for a 15m return.
        series = OhlcvSeries(
            code="ABSHODEH_PAPER_TOMORROW",
            close_epochs=np.asarray([1_000_000, 1_048_900], dtype=np.int64),
            close=np.asarray([100_000_000.0, 120_000_000.0], dtype=np.float64),
            high=np.asarray([100_000_000.0, 120_000_000.0], dtype=np.float64),
            low=np.asarray([100_000_000.0, 120_000_000.0], dtype=np.float64),
            buy_count=np.asarray([1, 1], dtype=np.int64),
            sell_count=np.asarray([1, 1], dtype=np.int64),
        )
        self.assertEqual(_return_bps(series, 1, 15), 0.0)

    def test_causal_pattern_miner_cross_pod_outage_gating_time_guard_and_pathwise(self) -> None:
        from dataclasses import replace as dc_replace
        from core.market_intelligence.pod_v32.oof_combiner import FrozenDeskCombinerFit
        from core.market_intelligence.pod_v32_training.brain_4a_and_eval import (
            compute_pathwise_metrics,
            effective_time_variant_for_combiner,
        )
        from core.market_intelligence.pod_v32_training.desk_models import (
            CausalPatternMiner,
            fit_fold_bundle,
            predict_fold,
        )

        # 1) CausalPatternMiner + cross_pod_cond + outage zeroing
        dataset = _synthetic_dataset(60, horizon=60)
        offer = _synthetic_offer(dataset)
        fold = dataset.splits.folds[0]
        # Force strong pattern in synthetic offer so CausalPatternMiner can mine on >= 40 rows
        # (use FINAL-like fold on 24 warmup + dev rows if W1 is smaller)
        bundle = fit_fold_bundle(dataset, fold, 60, offer, workers=1, seq_threads=1, seed=7)
        val_rows = [
            r for r in dataset.for_horizon(60) if r.tehran_session_id in set(fold.val_sessions)
        ]
        preds_active = predict_fold(bundle, val_rows, offer)
        self.assertTrue(all(p["has_offers"] for p in preds_active))
        self.assertIn("abs_pattern_miner", preds_active[0]["signals"])
        self.assertIn("abs_cross_pod_cond", preds_active[0]["signals"])

        zero_masks = np.zeros_like(offer.masks)
        outage_offer = dc_replace(offer, masks=zero_masks)
        preds_outage = predict_fold(bundle, val_rows, outage_offer)
        for p in preds_outage:
            self.assertFalse(p["has_offers"])
            for k in ("abs_engine_a", "abs_engine_b", "abs_pattern_miner", "abs_cross_pod_cond"):
                self.assertEqual(p["signals"][k], 0.0)

        rng = np.random.default_rng(19)
        X = rng.normal(size=(120, 4))
        y = np.where(X[:, 0] >= np.quantile(X[:, 0], 0.85), 25.0, 0.0) + rng.normal(0.0, 1.0, 120)
        miner = CausalPatternMiner(min_support=15).fit(X, y, ("f0", "f1", "f2", "f3"))
        self.assertGreater(miner.newly_mined_count, 0)
        out_inactive = miner.predict(X, active_mask=np.zeros(120, dtype=bool))
        self.assertTrue(np.all(out_inactive == 0.0))

        # 2) TimePillar guard on zero-weight combiner
        zero_fit = FrozenDeskCombinerFit(
            desk="BUBBLE",
            model_version="v1",
            fit_cutoff_epoch=1,
            embargo_seconds=86400,
            lam=36.0,
            total_weight_cap=1.0,
            group_weight_caps={},
            clusters=(),
            weights=(),
            weight_bounds=(0.0, 1.0),
            clip_bounds=(-250.0, 250.0),
            centering_medians={},
            fallback_masks={},
            residual_intercept_bps=0.0,
            residual_sigma_bps=10.0,
            min_sigma_bps=6.0,
            training_rows=10,
            selection_rows=10,
            specialist_meta={},
        )
        self.assertEqual(effective_time_variant_for_combiner("center_only", zero_fit), "none")
        self.assertEqual(effective_time_variant_for_combiner("both", zero_fit), "scale_only")

        # 3) 48-step pathwise scoring
        sim_paths = np.zeros((32, 48), dtype=np.float64)
        sim_paths[:, 5] = 20.0
        sim_paths[:, 47] = -5.0
        real_path = np.zeros(48, dtype=np.float64)
        real_path[5] = 20.0
        real_path[10] = 35.0
        real_path[47] = -10.0
        pw = compute_pathwise_metrics([sim_paths], [real_path])
        self.assertEqual(pw["n_anchors"], 1)
        self.assertEqual(pw["reversal_brier"], 0.0)
        self.assertGreater(pw["path_energy_score_bps"], 0.0)

    def test_time_pillar_centers_around_global_mean_before_shrinkage(self) -> None:
        base_records = [
            (("WEEKDAY", "9", "0"), 3.0) for _ in range(10)
        ] + [
            (("WEEKDAY", "10", "0"), -1.0) for _ in range(30)
        ]
        shifted_records = [(key, val + 20.0) for key, val in base_records]
        tp_base = TimePillarModel(shrink_k=80.0, min_scale=1.0).fit(base_records)
        tp_shifted = TimePillarModel(shrink_k=80.0, min_scale=1.0).fit(shifted_records)
        self.assertAlmostEqual(tp_base.global_center, 0.0, places=9)
        self.assertAlmostEqual(tp_shifted.global_center, 20.0, places=9)
        for key in tp_base.center:
            self.assertAlmostEqual(tp_base.center[key], tp_shifted.center[key], places=9)

    def test_causal_pattern_miner_domain_isolation_sessions_and_inner_es_gate(self) -> None:
        n = 120
        sessions_12 = [f"2026-09-{(i // 10) + 1:02d}" for i in range(n)]
        sessions_4 = [f"2026-09-{(i // 30) + 1:02d}" for i in range(n)]
        # Non-offer column perfectly tracks y, while offer column is noisy/uncorrelated.
        y_non_offer = np.array([15.0 if i % 3 == 0 else -5.0 for i in range(n)], dtype=np.float64)
        X_domain = np.column_stack(
            [
                y_non_offer / 10.0,
                np.sin(np.arange(n, dtype=np.float64)),
            ]
        )
        miner_dom = CausalPatternMiner(min_support=20, min_sessions=8)
        miner_dom.fit(
            X_domain,
            y_non_offer,
            ("abs_bubble_z_288", "ofi_count_300s"),
            session_ids=sessions_12,
        )
        self.assertEqual(miner_dom.newly_mined_count, 0)

        # Predictive offer feature: rejected with only 4 sessions, accepted with 12 + consistent ES.
        rng = np.random.default_rng(11)
        x_sig = np.where((np.arange(n) % 4) == 0, 2.0, -0.5)
        y_sig = np.where(x_sig > 0.5, 18.0, -2.0) + rng.normal(0.0, 0.5, size=n)
        X_offer = np.column_stack([x_sig * 0.0, x_sig])
        miner_few_sess = CausalPatternMiner(min_support=20, min_sessions=8)
        miner_few_sess.fit(
            X_offer,
            y_sig,
            ("abs_bubble_z_288", "ofi_count_300s"),
            session_ids=sessions_4,
        )
        self.assertEqual(miner_few_sess.newly_mined_count, 0)

        # Opposing inner_es labels force whole-miner rejection.
        X_es = np.column_stack([np.zeros(40), np.where((np.arange(40) % 4) == 0, 2.0, -0.5)])
        y_es_bad = np.where(X_es[:, 1] > 0.5, -25.0, 5.0)
        miner_bad_es = CausalPatternMiner(min_support=20, min_sessions=8)
        miner_bad_es.fit(
            X_offer,
            y_sig,
            ("abs_bubble_z_288", "ofi_count_300s"),
            session_ids=sessions_12,
            X_es=X_es,
            y_es=y_es_bad,
        )
        self.assertEqual(miner_bad_es.newly_mined_count, 0)

        # Consistent half-splits and consistent inner_es accept the offer rule cleanly.
        y_es_good = np.where(X_es[:, 1] > 0.5, 18.0, -2.0)
        miner_good = CausalPatternMiner(min_support=20, min_sessions=8)
        miner_good.fit(
            X_offer,
            y_sig,
            ("abs_bubble_z_288", "ofi_count_300s"),
            session_ids=sessions_12,
            X_es=X_es,
            y_es=y_es_good,
        )
        self.assertGreaterEqual(miner_good.newly_mined_count, 1)
        for rule in miner_good.rules:
            self.assertNotIn("abs_bubble_z_288", str(rule))

    def test_gate_desk_combiner_on_dev_oof_zeroes_losing_desk_and_keeps_predictive(self) -> None:
        from core.market_intelligence.pod_v32.oof_combiner import (
            DeskOOFCombiner,
            SpecialistTrainingRow,
        )

        rows_fit = [
            SpecialistTrainingRow(500000, 500100, 0.0, 4.0, {"s1": 4.0}),
            SpecialistTrainingRow(600000, 600100, 0.0, -2.0, {"s1": -2.0}),
        ]
        herat_fit = DeskOOFCombiner("HERAT").fit(
            rows_fit,
            fit_cutoff_epoch=700000 + 86400,
            specialists=[SpecialistSpec("s1", group="herat_tech")],
        )
        bubble_fit = DeskOOFCombiner("BUBBLE").fit(
            rows_fit,
            fit_cutoff_epoch=700000 + 86400,
            specialists=[SpecialistSpec("s1", group="bubble_tech")],
        )
        oof_rows = []
        for idx in range(24):
            fold = f"W{(idx // 6) + 2}"
            session = f"2026-09-{(idx // 2) + 1:02d}"
            target = 10.0 if (idx % 2 == 0) else -10.0
            oof_rows.append(
                {
                    "fold": fold,
                    "session": session,
                    "realized_rh": target,
                    "oof_herat_p50": -target,
                    "realized_delta": target,
                    "oof_bubble_p50": target,
                }
            )
        gated_herat, herat_summary = gate_desk_combiner_on_dev_oof(
            "HERAT", herat_fit, oof_rows, evaluated_folds=("W2", "W3", "W4", "W5")
        )
        self.assertFalse(herat_summary["passed"])
        self.assertEqual(herat_summary["alpha"], 0.0)
        self.assertTrue(all(w == 0.0 for w in gated_herat.weights))

        gated_bubble, bubble_summary = gate_desk_combiner_on_dev_oof(
            "BUBBLE", bubble_fit, oof_rows, evaluated_folds=("W2", "W3", "W4", "W5")
        )
        self.assertTrue(bubble_summary["passed"])
        self.assertGreater(bubble_summary["alpha"], 0.0)
        self.assertGreater(bubble_summary["overall_lift_bps"], 0.02)
        self.assertTrue(any(w > 0.0 for w in gated_bubble.weights))

    def test_tune_combiner_lambda_on_dev_logarithmic_default_grid(self) -> None:
        import inspect

        sig = inspect.signature(tune_combiner_lambda_on_dev)
        default_lambdas = tuple(sig.parameters["lambdas"].default)
        self.assertGreaterEqual(len(default_lambdas), 6)
        self.assertGreaterEqual(max(default_lambdas), 1_000_000.0)
        self.assertLessEqual(min(default_lambdas), 50.0)


if __name__ == "__main__":
    unittest.main()
