"""Unit tests for Phase 2B read-only Live Shadow Mode.

Run with the isolated lab interpreter::

    /srv/trading-bot/market-data/bubble-lab-venv/bin/python \
        -m unittest tests/test_bubble_lab_shadow.py tests/test_bubble_pattern_lab.py -q
"""

from __future__ import annotations

import json
import math
from pathlib import Path
import tempfile
import unittest

import numpy as np

from core.market_intelligence import bubble_lab_calendar as cal
from core.market_intelligence import bubble_lab_patterns as lab_patterns
from core.market_intelligence import bubble_lab_shadow as shadow
from tests.test_bubble_pattern_lab import shared_fixture


class ShadowModeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        fixture = shared_fixture()
        cls.tape = fixture["tape"]
        cls.dataset = fixture["dataset"]
        cls.labels = fixture["labels"]
        cls.folds = fixture["folds"]

    def test_frozen_pattern_replay_exact_parity(self) -> None:
        horizon = "60m"
        labels = self.labels[horizon]
        fold = self.folds[horizon][0]
        target = np.asarray(labels.target_change_bps, dtype=np.float64)
        agg = lab_patterns.bar_event_aggregates(self.tape, self.dataset)
        streams = lab_patterns.build_token_streams(
            self.tape, self.dataset, np.arange(self.dataset.n_bars, dtype=np.int64)
        )
        weeks = lab_patterns.iso_weeks(self.dataset.bar_end_epoch)
        control = lab_patterns.fit_control_baseline(self.dataset, labels, fold.train_idx)
        excess = target - control
        candidates = lab_patterns.mine_atomic_events(
            self.dataset, fold.train_idx, horizon, aggregates=agg
        )
        candidates += lab_patterns.mine_gapped_sequences(
            self.tape,
            self.dataset,
            fold.train_idx,
            horizon,
            min_support=5,
            min_weeks=1,
            streams=streams.for_train(fold.train_idx),
            weeks=weeks,
        )
        candidates += lab_patterns.mine_stumpy_motifs(
            self.dataset, fold.train_idx, horizon, m=12, max_motifs=4, backend="numpy"
        )
        lab_patterns.score_candidates(candidates, excess, fold.train_idx, weeks)
        selected = [
            p
            for p in candidates
            if p.selectable(min_support=5, min_weeks=1, min_t_stat=1.0)
        ]
        selected.sort(key=lambda p: -abs(p.train_t_stat))
        composites = lab_patterns.mine_composite_patterns(
            self.dataset, horizon, selected[:8]
        )
        lab_patterns.score_candidates(composites, excess, fold.train_idx, weeks)
        all_patterns = candidates + composites
        selected_all = [
            p
            for p in all_patterns
            if p.selectable(min_support=5, min_weeks=1, min_t_stat=1.0)
        ]
        self.assertTrue(selected_all)
        expected = lab_patterns.fold_pattern_features(self.dataset, selected_all)
        specs = lab_patterns.serialize_pattern_specs(
            all_patterns, {p.pattern_id for p in selected_all}
        )
        replayed, _ = lab_patterns.evaluate_frozen_patterns(
            self.dataset, self.tape, specs
        )
        np.testing.assert_allclose(replayed, expected, rtol=1e-5, atol=1e-5)

    def test_shadow_bundle_train_save_load_predict_and_ledger_settlement(self) -> None:
        horizons = ("30m", "60m")
        bundle, ttm_state, meta = shadow.train_shadow_bundle(
            self.dataset,
            self.tape,
            horizons=horizons,
            embargo_seconds=1_800,
            min_support=5,
            min_weeks=1,
            min_t_stat=1.0,
            ttm_epochs=1,
            ttm_max_windows=16,
            n_jobs=4,
        )
        self.assertEqual(bundle["horizons"], list(horizons))
        self.assertIn("validation_summary", meta)
        for h in horizons:
            self.assertEqual(float(bundle["horizon_models"][h]["intraday_weights"][2]), 0.0)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            shadow.save_shadow_bundle(root, bundle, ttm_state, meta)
            loaded_bundle, loaded_ttm, loaded_meta = shadow.load_shadow_bundle(root)
            self.assertEqual(loaded_meta["bundle_id"], meta["bundle_id"])

            early_idx = 20
            late_idx = self.dataset.n_bars - 1
            preds_early = shadow.predict_shadow_bars(
                loaded_bundle,
                loaded_ttm,
                self.dataset,
                self.tape,
                bar_indices=[early_idx],
                emitted_epoch=int(self.dataset.bar_end_epoch[early_idx]),
            )
            preds_late = shadow.predict_shadow_bars(
                loaded_bundle,
                loaded_ttm,
                self.dataset,
                self.tape,
                bar_indices=[late_idx],
                emitted_epoch=int(self.dataset.bar_end_epoch[late_idx]),
            )
            self.assertEqual(len(preds_early), len(horizons) * len(shadow.SHADOW_MODELS))
            for row in preds_early + preds_late:
                self.assertEqual(row["is_pre_maturity"], 1)
                self.assertTrue(math.isfinite(row["pred_change_bps"]))
                p_sum = (
                    row["prob_stable"]
                    + row["prob_more_negative"]
                    + row["prob_more_positive"]
                    + row["prob_toward_parity"]
                    + row["prob_enter_positive"]
                    + row["prob_enter_negative"]
                )
                self.assertAlmostEqual(p_sum, 1.0, places=5)

            ledger_path = root / "shadow_ledger.sqlite3"
            with shadow.ShadowLedger(ledger_path) as ledger:
                inserted1 = ledger.record_predictions(preds_early)
                inserted_dup = ledger.record_predictions(preds_early)
                inserted2 = ledger.record_predictions(preds_late)
                self.assertEqual(inserted1, len(preds_early))
                self.assertEqual(inserted_dup, 0)
                self.assertEqual(inserted2, len(preds_late))
                settled = ledger.settle_matured_predictions(self.dataset)
                # Early bar targets are observed before late_idx, late bar stays pending.
                self.assertEqual(settled, len(preds_early))

            scoreboard = shadow.build_shadow_scoreboard(ledger_path, pre_maturity_only=True)
            md = shadow.render_shadow_scoreboard_md(scoreboard)
            self.assertIn("Shadow Accuracy Breakdown", md)
            ens_rows = [
                r
                for r in scoreboard["rows"]
                if r["model"] == "regime_ensemble_v2"
            ]
            self.assertEqual(len(ens_rows), len(horizons))
            for r in ens_rows:
                self.assertEqual(r["emitted"], 2)
                self.assertEqual(r["matured"], 1)
                self.assertEqual(r["pending"], 1)
                self.assertIsNotNone(r["mae_bps"])
                self.assertIsNotNone(r["transition_brier"])


if __name__ == "__main__":
    unittest.main()
