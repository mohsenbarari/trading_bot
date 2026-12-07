"""Unit and strict causality proof tests for Adaptive Clock-Hour Memory."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
import tempfile
import unittest

import numpy as np

from core.market_intelligence import bubble_lab_clock_memory as clk
from tests.test_bubble_pattern_lab import shared_fixture


class AdaptiveClockMemoryTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        fixture = shared_fixture()
        cls.tape = fixture["tape"]
        cls.dataset = fixture["dataset"]
        cls.labels = fixture["labels"]

    def test_clock_memory_strictly_causal_under_future_and_immature_mutation(self) -> None:
        labels = self.labels["60m"]
        bar_epochs = np.asarray(self.dataset.bar_end_epoch, dtype=np.int64)
        mat = np.asarray(labels.maturity_epoch, dtype=np.int64)
        target = np.asarray(labels.target_change_bps, dtype=np.float64)
        t_split = int(self.dataset.n_bars * 0.65)
        t_split_ep = int(bar_epochs[t_split])

        base_mat, _ = clk.compute_adaptive_clock_hour_features(bar_epochs, target, mat)

        mut_target = target.copy()
        immature_or_future = (mat > t_split_ep) | (np.arange(self.dataset.n_bars) > t_split)
        mut_target[immature_or_future] = 9999.0

        mut_mat, _ = clk.compute_adaptive_clock_hour_features(bar_epochs, mut_target, mat)
        np.testing.assert_array_equal(mut_mat[: t_split + 1], base_mat[: t_split + 1])

    def test_clock_memory_daily_spacing_and_fast_kill_on_regime_flip(self) -> None:
        # Build 6 days of Tehran hour 15:00 bars (12 five-minute bars per day inside hour 15).
        start_dt = datetime(2026, 11, 1, 15, 0, tzinfo=clk.TEHRAN_TZ)
        epochs_list: list[int] = []
        vals_list: list[float] = []
        mats_list: list[int] = []
        day_blocks: list[tuple[int, int]] = []

        day_effects = [
            20.0,   # Day 0: +20 bps across all 12 bars -> counts as ONLY 1 day (n_eff=1 < 2.5)
            20.0,   # Day 1: +20 bps -> n_eff=2 < 2.5
            20.0,   # Day 2: +20 bps -> n_eff~2.97 >= 2.5 -> ramps up on Day 3!
            -25.0,  # Day 3: 1st opposite miss -> kills on 2nd miss
            -25.0,  # Day 4: 2nd opposite miss -> Day 5 must be killed (0.0)!
            -25.0,  # Day 5 probe
        ]
        base_ts = int(start_dt.timestamp())
        for d, val in enumerate(day_effects):
            lo = len(epochs_list)
            d_ep = base_ts + d * 86_400
            for bar in range(12):
                ep = d_ep + bar * 300
                epochs_list.append(ep)
                vals_list.append(val)
                mats_list.append(ep + 3600)  # matures 1h later (still before next day!)
            day_blocks.append((lo, len(epochs_list)))

        mat, _ = clk.compute_adaptive_clock_hour_features(
            np.asarray(epochs_list, dtype=np.int64),
            np.asarray(vals_list, dtype=np.float64),
            np.asarray(mats_list, dtype=np.int64),
        )
        # Day 1 & Day 2 must STILL be 0.0 (even with 12 bars/day -> daily spacing enforced!)
        self.assertEqual(float(mat[day_blocks[1][0], 0]), 0.0)
        self.assertEqual(float(mat[day_blocks[2][0], 0]), 0.0)
        # Day 3 opens positively after 3 distinct winning days!
        self.assertGreater(float(mat[day_blocks[3][0], 0]), 5.0)
        # After 2 consecutive misses (Day 3 & Day 4), Day 5 is killed -> exactly 0.0!
        self.assertEqual(float(mat[day_blocks[5][0], 0]), 0.0)

    def test_clock_memory_10d_ablation_synthetic_contract(self) -> None:
        span_days = max(
            2,
            int((int(self.dataset.bar_end_epoch[-1]) - int(self.dataset.bar_end_epoch[0])) // 86_400),
        )
        test_days = max(1, min(3, span_days // 4))
        report = clk.run_clock_memory_10d_ablation(
            self.dataset,
            self.tape,
            bubble_horizons=("30m", "60m"),
            price_horizons=("60m",),
            test_days=test_days,
            embargo_seconds=3600,
            min_support=5,
            min_weeks=1,
            min_t_stat=1.0,
            n_jobs=2,
            seed=0,
        )
        self.assertIn("30m", report["bubble_horizons"])
        self.assertIn("60m", report["bubble_horizons"])
        self.assertIn("60m", report["abshodeh_price_horizons"])
        for h in ("30m", "60m"):
            slices = report["bubble_horizons"][h]["slices"]
            for arm in clk.BUBBLE_ARMS:
                self.assertIn(arm, slices["all"])
                self.assertIn(arm, slices["nonoverlapping"])
        with tempfile.TemporaryDirectory() as tmp:
            j_path, m_path = clk.save_clock_memory_report(tmp, report)
            self.assertTrue(j_path.exists())
            self.assertTrue(m_path.exists())
            md = m_path.read_text(encoding="utf-8")
            self.assertIn("Adaptive Clock-Hour Memory 10-Day Frozen-Cutoff Ablation", md)
            self.assertIn("Raw Abshodeh Price Returns", md)


if __name__ == "__main__":
    unittest.main()
