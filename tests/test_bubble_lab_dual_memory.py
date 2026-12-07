"""Unit and strict causality tests for the Dual-Memory Pattern Architecture."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
import tempfile
import unittest

import numpy as np

from core.market_intelligence import bubble_lab_dual_memory as dual
from core.market_intelligence import bubble_lab_patterns as lab_patterns
from core.market_intelligence.bubble_lab_tape import LabBarDataset
from tests.test_bubble_pattern_lab import shared_fixture


def _minimal_dataset(n_bars: int, *, start_epoch: int = 1_790_000_000) -> LabBarDataset:
    bar_epochs = start_epoch + np.arange(n_bars, dtype=np.int64) * 300
    feature_names = ("union_to_parity_bps", "intrabar_ofi_qty_15m")
    X = np.zeros((n_bars, len(feature_names)), dtype=np.float32)
    X[:, 1] = np.sin(np.arange(n_bars, dtype=np.float32) * 0.25)
    return LabBarDataset(
        bar_end_epoch=bar_epochs,
        bubble_bps=np.zeros(n_bars, dtype=np.float64),
        channel_price_toman=np.full(n_bars, 100_000_000.0, dtype=np.float64),
        parity_price_toman=np.full(n_bars, 100_000_000.0, dtype=np.float64),
        feature_names=feature_names,
        quote_feature_names=("union_to_parity_bps",),
        control_feature_names=("union_to_parity_bps",),
        intrabar_feature_names=("intrabar_ofi_qty_15m",),
        X=X,
        crosses_xau_weekend=np.zeros(n_bars, dtype=bool),
        bar_seq_tensor=np.zeros((n_bars, 1), dtype=np.float32),
        offer_seq_tensor=np.zeros((n_bars, 1), dtype=np.float32),
        bar_offer_slices=np.zeros((n_bars, 2), dtype=np.int64),
        sequences={},
        ttm_covariates=(),
    )


class DualMemoryLabTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        fixture = shared_fixture()
        cls.tape = fixture["tape"]
        cls.dataset = fixture["dataset"]
        cls.labels = fixture["labels"]
        cls.folds = fixture["folds"]

    def test_fast_and_slow_layers_strictly_causal_under_future_mutation(self) -> None:
        horizon = "60m"
        labels = self.labels[horizon]
        fold = self.folds[horizon][0]
        agg = lab_patterns.bar_event_aggregates(self.tape, self.dataset)
        target = np.asarray(labels.target_change_bps, dtype=np.float64)
        control = lab_patterns.fit_control_baseline(self.dataset, labels, fold.train_idx)
        excess = target - control
        mat = np.asarray(labels.maturity_epoch, dtype=np.int64)
        h_sec = int(labels.minutes) * 60

        t_split = int(self.dataset.n_bars * 0.65)
        t_split_ep = int(self.dataset.bar_end_epoch[t_split])
        train_pre = fold.train_idx[mat[fold.train_idx] <= t_split_ep]
        self.assertGreater(train_pre.size, 20)

        cands = lab_patterns.mine_atomic_events(
            self.dataset, train_pre, horizon, aggregates=agg
        )
        lab_patterns.score_candidates(
            cands, excess, train_pre, lab_patterns.iso_weeks(self.dataset.bar_end_epoch)
        )
        selected = [p for p in cands if p.selectable(min_support=5, min_weeks=1, min_t_stat=1.0)]
        self.assertTrue(selected)

        fast_base, _ = dual.compute_fast_intraday_features(
            self.dataset, agg, excess, mat, horizon_seconds=h_sec, sparse_mode=True
        )
        slow_base, _ = dual.compute_slow_decayed_features(
            self.dataset, selected, train_pre, excess, mat, horizon_seconds=h_sec
        )
        slow_train_base = dual.compute_slow_decay_train_only_features(
            self.dataset, selected, train_pre, excess
        )

        # Mutate EVERYTHING strictly after t_split AND mutate outcomes that mature after t_split_ep
        rng = np.random.default_rng(123)
        mut_X = self.dataset.X.copy()
        mut_X[t_split + 1 :, :] = rng.normal(500.0, 100.0, size=mut_X[t_split + 1 :, :].shape)
        mut_bub = self.dataset.bubble_bps.copy()
        mut_bub[t_split + 1 :] = rng.normal(-900.0, 200.0, size=mut_bub[t_split + 1 :].shape)
        mut_ds = replace(self.dataset, X=mut_X, bubble_bps=mut_bub)

        mut_flags = {k: v.copy() for k, v in agg.flags.items()}
        for k in mut_flags:
            mut_flags[k][t_split + 1 :] = 999.0
        mut_agg = lab_patterns.BarEventAggregates(flags=mut_flags, tokens=agg.tokens.copy())

        mut_exc = excess.copy()
        immature_or_future = (mat > t_split_ep) | (np.arange(self.dataset.n_bars) > t_split)
        mut_exc[immature_or_future] = 9876.5

        fast_mut, _ = dual.compute_fast_intraday_features(
            mut_ds, mut_agg, mut_exc, mat, horizon_seconds=h_sec, sparse_mode=True
        )
        # Recompute slow pattern masks using ONLY pre-split mutated dataset (should be identical <= t_split)
        cands_mut = lab_patterns.mine_atomic_events(
            mut_ds, train_pre, horizon, aggregates=mut_agg
        )
        lab_patterns.score_candidates(
            cands_mut, mut_exc, train_pre, lab_patterns.iso_weeks(mut_ds.bar_end_epoch)
        )
        selected_mut = [
            p for p in cands_mut if p.selectable(min_support=5, min_weeks=1, min_t_stat=1.0)
        ]
        slow_mut, _ = dual.compute_slow_decayed_features(
            mut_ds, selected_mut, train_pre, mut_exc, mat, horizon_seconds=h_sec
        )
        slow_train_mut = dual.compute_slow_decay_train_only_features(
            mut_ds, selected_mut, train_pre, mut_exc
        )

        np.testing.assert_array_equal(fast_mut[: t_split + 1], fast_base[: t_split + 1])
        np.testing.assert_array_equal(slow_mut[: t_split + 1], slow_base[: t_split + 1])
        np.testing.assert_array_equal(
            slow_train_mut[: t_split + 1], slow_train_base[: t_split + 1]
        )

    def test_slow_time_decay_prefers_recent_over_stale_and_online_dampens(self) -> None:
        n = 120
        bar_epochs = 1_790_000_000 + np.arange(n, dtype=np.int64) * 300
        # Put first half 45 days earlier than second half
        bar_epochs[n // 2 :] += 45 * 86_400
        mask = np.zeros(n, dtype=bool)
        mask[10:35] = True
        mask[75:100] = True
        excess = np.zeros(n, dtype=np.float64)
        excess[10:35] = -20.0  # 45-day stale negative regime
        excess[75:100] = 30.0  # recent positive regime
        train_idx = np.arange(n, dtype=np.int64)

        lift_14d, n_eff, _ = dual.time_decayed_pattern_lift(
            mask, train_idx, excess, bar_epochs, half_life_days=14.0
        )
        self.assertGreater(lift_14d, 10.0)
        self.assertGreater(n_eff, 15.0)

        # Online dampener: pattern with positive decayed lift suffers 3 consecutive non-overlapping misses
        ds = _minimal_dataset(140)
        pat_mask = np.zeros(140, dtype=bool)
        pat_mask[5:35] = True  # train positive occurrences
        pat_mask[45] = True
        pat_mask[55] = True
        pat_mask[65] = True
        pat_mask[75] = True  # post-3-miss probe

        exc = np.zeros(140, dtype=np.float64)
        exc[5:35] = 25.0
        exc[45] = -20.0
        exc[55] = -20.0
        exc[65] = -20.0
        exc[75] = -20.0
        maturity = ds.bar_end_epoch + 1800  # 6 bars later
        pat = lab_patterns.MinedPattern(
            pattern_id="atomic:30m:test",
            level="ATOMIC",
            family="atomic",
            name="test",
            horizon="30m",
            mask=pat_mask,
        )
        slow_mat, diag = dual.compute_slow_decayed_features(
            ds,
            [pat],
            np.arange(40, dtype=np.int64),
            exc,
            maturity,
            horizon_seconds=1800,
        )
        self.assertGreater(float(slow_mat[45, 2]), 5.0)
        self.assertEqual(float(slow_mat[75, 2]), 0.0)
        self.assertEqual(float(slow_mat[75, 3]), 0.0)
        self.assertEqual(diag["mean_final_multiplier"], 0.0)

    def test_fast_layer_discovers_brand_new_intraday_pattern_and_kills_on_failure(self) -> None:
        n = 200
        ds = _minimal_dataset(n)
        flags = {name: np.zeros(n, dtype=np.float64) for name, _ in lab_patterns.FLAG_SURGE_DEFS}
        # Zero occurrences in first 90 bars -> brand-new pattern fires spaced >= 1800s (6 bars)
        win_bars = [95, 102, 109, 116]
        miss_bars = [130, 137]
        probe_bar = 148
        for idx in win_bars + miss_bars + [probe_bar]:
            flags["burst_lt2s"][idx] = 5.0
        agg = lab_patterns.BarEventAggregates(
            flags=flags, tokens=np.zeros((n, len(lab_patterns.MICRO_TOKEN_DEFS)), dtype=np.float32)
        )
        exc = np.zeros(n, dtype=np.float64)
        for idx in win_bars:
            exc[idx] = 25.0
        for idx in miss_bars:
            exc[idx] = -30.0
        maturity = ds.bar_end_epoch + 1800  # matures 6 bars later

        fast_mat, _ = dual.compute_fast_intraday_features(
            ds,
            agg,
            exc,
            maturity,
            horizon_seconds=1800,
            fast_half_life_hours=6.0,
            include_motif=False,
            sparse_mode=True,
        )
        # First firing starts at 0.0 (no repeat inside 3h and no settled outcomes yet)
        self.assertEqual(float(fast_mat[95, 2]), 0.0)
        self.assertEqual(float(fast_mat[102, 2]), 0.0)
        # After 3 settled positive outcomes (n_eff >= 2.5 & >=2 firings inside 3h), bar 116 ramps up positively
        self.assertGreater(float(fast_mat[116, 2]), 4.0)
        self.assertGreaterEqual(float(fast_mat[116, 3]), 1.0)
        self.assertGreaterEqual(float(fast_mat[116, 4]), 2.0)  # repeated inside 3h window
        # After 2 consecutive misses at 130 (matures 136) and 137 (matures 143), fast kill zeros out bar 148!
        self.assertEqual(float(fast_mat[probe_bar, 2]), 0.0)
        self.assertEqual(float(fast_mat[probe_bar, 3]), 0.0)

    def test_dual_memory_10d_cutoff_replay_synthetic_contract(self) -> None:
        span_days = max(
            2,
            int((int(self.dataset.bar_end_epoch[-1]) - int(self.dataset.bar_end_epoch[0])) // 86_400),
        )
        test_days = max(1, min(3, span_days // 4))
        report = dual.run_dual_memory_10d_ablation(
            self.dataset,
            self.tape,
            horizons=("30m", "60m"),
            test_days=test_days,
            embargo_seconds=3600,
            min_support=5,
            min_weeks=1,
            min_t_stat=1.0,
            sparse_mode=True,
            n_jobs=2,
            seed=0,
        )
        self.assertTrue(report["sparse_mode"])
        self.assertIn(report["overall_verdict"]["status"], {"PROMOTE", "SELECTIVE_SHORT_HORIZON_ONLY", "KEEP_BASELINE"})
        for horizon in ("30m", "60m"):
            h_doc = report["horizons"][horizon]
            self.assertGreater(h_doc["test_n"], 0)
            for slice_name in ("all", "intraday", "overnight", "nonoverlapping"):
                self.assertIn(slice_name, h_doc["slices"])
                for arm in dual.ARM_ORDER:
                    self.assertIn(arm, h_doc["slices"][slice_name])
        with tempfile.TemporaryDirectory() as tmp:
            j_path, m_path = dual.save_dual_memory_report(tmp, report)
            self.assertTrue(j_path.exists())
            self.assertTrue(m_path.exists())
            md_text = m_path.read_text(encoding="utf-8")
            self.assertIn("Dual-Memory 10-Day Frozen-Cutoff Ablation", md_text)
            self.assertIn("`slow_decay_train_only`", md_text)
            self.assertIn("`dual_memory_lgbm`", md_text)
            self.assertIn("`dual_memory_residual`", md_text)


if __name__ == "__main__":
    unittest.main()
