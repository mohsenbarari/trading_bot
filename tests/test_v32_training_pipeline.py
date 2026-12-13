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
from core.market_intelligence.pod_v32_training.brain_4a_and_eval import (
    _v31_quantiles_and_samples,
    build_holdout_record,
    crosscheck_vectorized_engine,
    desk_curves_to_step_drifts,
    run_anchor_4a,
    run_dev_pipeline,
    run_holdout_pipeline,
    sample_historical_innovations,
    simulate_trajectory_vectorized,
    verify_future_label_invariance,
)
from core.market_intelligence.pod_v32.sim_4a import (
    ConditionalBubbleCurve,
    OriginPrices,
    VenueStepMasks,
)
from core.market_intelligence.pod_v32_training.dataset_builder import (
    FEATURE_BLOCKS,
    AnchorRow,
    TrainingDataset,
    assign_fold_ids,
    build_chronological_splits,
    candidate_anchor_epochs,
    compute_anchor_label,
    load_ohlcv_grid,
)
from core.market_intelligence.pod_v32_training.desk_models import (
    SequenceHead,
    _TORCH_AVAILABLE,
)
from core.market_intelligence.pod_v32_training.offer_features_fast import (
    DEFAULT_OFFERS_TAIL,
    OfferEngineEvent,
    OfferFeatureTensors,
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


if __name__ == "__main__":
    unittest.main()
