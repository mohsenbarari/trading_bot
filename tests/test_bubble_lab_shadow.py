"""Unit tests for Phase 2B read-only Live Shadow Mode.

Run with the isolated lab interpreter::

    /srv/trading-bot/market-data/bubble-lab-venv/bin/python \
        -m unittest tests/test_bubble_lab_shadow.py tests/test_bubble_pattern_lab.py -q
"""

from __future__ import annotations

from dataclasses import replace
import json
import math
from pathlib import Path
import sqlite3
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
        horizons = ("30m", "60m", "240m")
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
            offer_seq_len=32,
            offer_seq_epochs=2,
            n_jobs=4,
        )
        self.assertEqual(bundle["horizons"], list(horizons))
        self.assertIn("validation_summary", meta)
        self.assertTrue((meta.get("offer_seq_hybrid") or {}).get("enabled"))
        self.assertIn("offer_seq_hybrid", bundle)
        for h in horizons:
            intra_w = bundle["horizon_models"][h]["intraday_weights"]
            over_w = bundle["horizon_models"][h]["overnight_weights"]
            self.assertEqual(len(intra_w), 4)
            self.assertEqual(float(intra_w[2]), 0.0)
            self.assertEqual(float(intra_w[3]), 0.0)
            self.assertLessEqual(float(over_w[3]), 0.25 + 1e-6)
        self.assertEqual(float(bundle["horizon_models"]["240m"]["overnight_weights"][2]), 0.0)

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
            self.assertIn("offer_seq_hybrid", {r["model"] for r in preds_early})
            self.assertIn("offer_seq_hybrid", {r["model"] for r in preds_late})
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

    def test_settlement_waits_for_target_epoch_and_closed_bars(self) -> None:
        """Settlement must never use an unclosed/late bar before the target epoch."""

        target_ep = 1_800_000_000
        minutes = 30  # tolerance == min(600, max(300, 30 * 20)) == 600
        tolerance = int(min(600, max(300, minutes * 20)))
        origin_ep = target_ep - minutes * 60

        def probe(name: str, epochs: list[int], *, max_bar_epoch: int | None = None):
            root = Path(tmp_root) / name
            root.mkdir(parents=True, exist_ok=True)
            ledger_path = root / "shadow_ledger.sqlite3"
            bar_epochs = np.asarray(epochs, dtype=np.int64)
            bubbles = np.asarray(
                [-100.0 - float(i) for i in range(bar_epochs.size)], dtype=np.float64
            )
            dataset = replace(self.dataset, bar_end_epoch=bar_epochs, bubble_bps=bubbles)
            with shadow.ShadowLedger(ledger_path) as ledger:
                ledger.record_predictions(
                    [
                        {
                            "bar_end_epoch": origin_ep,
                            "horizon": "30m",
                            "model": "regime_ensemble_v2",
                            "bundle_id": "shadow-settlement-probe",
                            "minutes": minutes,
                            "threshold_bps": 8.0,
                            "emitted_at_utc": "2026-12-08T00:00:00+00:00",
                            "emitted_epoch": origin_ep,
                            "is_pre_maturity": 1,
                            "target_epoch": target_ep,
                            "crosses_overnight": 0,
                            "start_bubble_bps": -100.0,
                            "start_zone": "NEGATIVE",
                            "parity_price_toman": 110_000_000.0,
                            "abshodeh_price_toman": 108_900_000.0,
                            "pred_change_bps": 25.0,
                            "pred_final_bps": -75.0,
                            "sigma_bps": 25.0,
                            "prob_stable": 0.1,
                            "prob_more_negative": 0.1,
                            "prob_more_positive": 0.2,
                            "prob_toward_parity": 0.6,
                            "prob_enter_positive": 0.0,
                            "prob_enter_negative": 0.0,
                            "predicted_state": "TOWARD_PARITY",
                            "top_active_patterns_json": "[]",
                        }
                    ]
                )
                settled = ledger.settle_matured_predictions(
                    dataset,
                    now_utc="2026-12-08T00:00:00+00:00",
                    max_bar_epoch=max_bar_epoch,
                )
                row = ledger.connect().execute(
                    """
                    SELECT matured_at_utc, matched_bar_epoch, actual_final_bps
                    FROM shadow_predictions
                    WHERE bar_end_epoch = ? AND horizon = '30m'
                    """,
                    (origin_ep,),
                ).fetchone()
            return settled, row, bubbles

        with tempfile.TemporaryDirectory() as tmp:
            tmp_root = tmp

            # (1) Latest closed bar sits inside the old "-tolerance" window (T - 600):
            # the previous implementation settled 10 minutes early here.
            settled, row, _ = probe("early_window", [target_ep - 1200, target_ep - 900, target_ep - 600])
            self.assertEqual(settled, 0)
            self.assertIsNone(row[0])
            self.assertIsNone(row[1])

            # (2) Dataset already holds the target bar, but it is not closed yet
            # (max_bar_epoch still strictly before T).
            settled, row, _ = probe(
                "unclosed_target_bar",
                [target_ep - 600, target_ep, target_ep + 600],
                max_bar_epoch=target_ep - 1,
            )
            self.assertEqual(settled, 0)
            self.assertIsNone(row[0])
            self.assertIsNone(row[1])

            # (3) Once the target bar is closed it settles exactly on the target epoch.
            settled, row, bubbles = probe(
                "closed_target_bar",
                [target_ep - 600, target_ep, target_ep + 600],
                max_bar_epoch=target_ep,
            )
            self.assertEqual(settled, 1)
            self.assertIsNotNone(row[0])
            self.assertEqual(int(row[1]), target_ep)
            # actual_final_bps is the bubble observed on the bar closed at target_ep.
            self.assertAlmostEqual(float(row[2]), float(bubbles[1]), places=6)
            self.assertAlmostEqual(float(row[2]), -101.0, places=6)

            # (4) The target bar is genuinely missing from the tape: a bar at T - 300
            # must NOT settle before a bar strictly past T closes.
            settled, row, _ = probe("missing_target", [target_ep - 900, target_ep - 600, target_ep - 300])
            self.assertEqual(settled, 0)
            self.assertIsNone(row[0])
            self.assertIsNone(row[1])

            settled, row, _ = probe(
                "missing_target_pre_gap",
                [target_ep - 900, target_ep - 600, target_ep - 300, target_ep + 300],
                max_bar_epoch=target_ep + 299,
            )
            self.assertEqual(settled, 0)
            self.assertIsNone(row[0])
            self.assertIsNone(row[1])

            settled, row, _ = probe(
                "missing_target_post_gap",
                [target_ep - 900, target_ep - 600, target_ep - 300, target_ep + 300],
                max_bar_epoch=target_ep + 300,
            )
            self.assertEqual(settled, 1)
            self.assertIsNotNone(row[0])
            self.assertLessEqual(abs(int(row[1]) - target_ep), tolerance)

    def test_live_vs_prod_report_joins_2h_and_120m(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            shadow_db = root / "shadow.sqlite3"
            prod_db = root / "prod.sqlite3"
            bar_ep = 1796500000
            with shadow.ShadowLedger(shadow_db) as ledger:
                conn = ledger.connect()
                rows = []
                for model_name, pred_chg in (
                    ("past_state", 5.0),
                    ("lgbm_quote_spreads", 10.0),
                    ("lgbm_spreads_plus_patterns", 12.0),
                    ("granite_ttm_finetuned", 8.0),
                    ("regime_ensemble_v2", 14.0),
                ):
                    rows.append(
                        (
                            bar_ep,
                            "120m",
                            model_name,
                            "shadow-test",
                            120,
                            20.0,
                            "2026-12-06T10:00:00+00:00",
                            bar_ep,
                            1,
                            bar_ep + 7200,
                            0,
                            -100.0,
                            "NEGATIVE",
                            110_000_000.0,
                            108_900_000.0,
                            pred_chg,
                            -100.0 + pred_chg,
                            25.0,
                            0.1,
                            0.1,
                            0.2,
                            0.6,
                            0.0,
                            0.0,
                            "TOWARD_PARITY",
                            "[]",
                            "2026-12-06T12:00:00+00:00",
                            bar_ep + 7200,
                            -75.0,
                            25.0,
                            "TOWARD_PARITY",
                            abs(25.0 - pred_chg),
                            25.0,
                            1,
                            0.3,
                        )
                    )
                conn.executemany(
                    """
                    INSERT INTO shadow_predictions (
                        bar_end_epoch, horizon, model, bundle_id, minutes, threshold_bps,
                        emitted_at_utc, emitted_epoch, is_pre_maturity, target_epoch, crosses_overnight,
                        start_bubble_bps, start_zone, parity_price_toman, abshodeh_price_toman,
                        pred_change_bps, pred_final_bps, sigma_bps,
                        prob_stable, prob_more_negative, prob_more_positive,
                        prob_toward_parity, prob_enter_positive, prob_enter_negative,
                        predicted_state, top_active_patterns_json,
                        matured_at_utc, matched_bar_epoch, actual_final_bps, actual_change_bps,
                        actual_state, abs_error_bps, zero_abs_error_bps, dir_hit, brier_score
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    rows,
                )
                conn.commit()
            pconn = sqlite3.connect(prod_db)
            pconn.execute(
                """
                CREATE TABLE private_gold_prediction_ledger (
                    bar_end_epoch INTEGER,
                    horizon TEXT,
                    raw_pred_basis_change_bps REAL,
                    realized_bps REAL
                )
                """
            )
            pconn.execute(
                "INSERT INTO private_gold_prediction_ledger VALUES (?, '2h', ?, ?)",
                (bar_ep, -5.0, 25.0),
            )
            pconn.commit()
            pconn.close()

            report = shadow.build_live_vs_prod_report(shadow_db, prod_db, pre_maturity_only=True)
            self.assertEqual(report["distinct_tehran_days"], 1)
            self.assertEqual(report["matured_ensemble_rows"], 1)
            self.assertEqual(report["promotion_readiness"]["status"], "COLLECTING")
            overlap = {(r["horizon"], r["model"]): r for r in report["prod_overlap"]}
            self.assertEqual(overlap[("120m", "live_old_prod")]["mae_bps"], 30.0)
            self.assertEqual(overlap[("120m", "regime_ensemble_v2")]["mae_bps"], 11.0)
            self.assertEqual(overlap[("120m", "regime_ensemble_v2")]["mae_toman"], 121_000)
            md = shadow.render_live_vs_prod_md(report)
            self.assertIn("Head-to-Head Overlapping Bars", md)
            self.assertIn("live_old_prod", md)

    def test_dual_memory_enabled_only_on_short_horizons_and_causal_in_shadow_predict(self) -> None:
        horizons = ("30m", "60m", "240m")
        bundle, ttm_state, meta = shadow.train_shadow_bundle(
            self.dataset,
            self.tape,
            horizons=horizons,
            embargo_seconds=3600,
            min_support=5,
            min_weeks=1,
            min_t_stat=1.0,
            ttm_epochs=1,
            ttm_max_windows=80,
            offer_seq_len=32,
            offer_seq_epochs=2,
            n_jobs=2,
            seed=0,
        )
        self.assertTrue(bundle["horizon_models"]["30m"]["dual_memory_enabled"])
        self.assertTrue(bundle["horizon_models"]["60m"]["dual_memory_enabled"])
        self.assertFalse(bundle["horizon_models"]["240m"]["dual_memory_enabled"])
        self.assertEqual(meta["dual_memory_horizons"], ["30m", "60m"])
        base_cols = (
            len(bundle["stationary_feature_names"])
            if bundle.get("use_stationary_v2")
            else len(bundle["quote_feature_names"])
        )
        self.assertEqual(bundle["horizon_models"]["30m"]["reg_patterns"].n_features_in_,
                         base_cols + 1 + len(bundle["intrabar_feature_names"]) + 14)
        self.assertEqual(bundle["horizon_models"]["240m"]["reg_patterns"].n_features_in_,
                         base_cols + 1 + len(bundle["intrabar_feature_names"]) + 7)

        t_probe = int(self.dataset.n_bars - 25)
        base_rows = shadow.predict_shadow_bars(
            bundle,
            ttm_state,
            self.dataset,
            self.tape,
            bar_indices=[t_probe],
            emitted_epoch=int(self.dataset.bar_end_epoch[t_probe]),
        )
        # Mutate features & bubbles strictly after t_probe — prediction at t_probe must stay identical.
        mut_X = self.dataset.X.copy()
        mut_X[t_probe + 1 :, :] += 123.0
        mut_bub = self.dataset.bubble_bps.copy()
        mut_bub[t_probe + 1 :] -= 450.0
        mut_ds = replace(self.dataset, X=mut_X, bubble_bps=mut_bub)
        mut_rows = shadow.predict_shadow_bars(
            bundle,
            ttm_state,
            mut_ds,
            self.tape,
            bar_indices=[t_probe],
            emitted_epoch=int(self.dataset.bar_end_epoch[t_probe]),
        )
        base_map = {(r["horizon"], r["model"]): r["pred_change_bps"] for r in base_rows}
        mut_map = {(r["horizon"], r["model"]): r["pred_change_bps"] for r in mut_rows}
        for key, val in base_map.items():
            self.assertAlmostEqual(mut_map[key], val, places=6, msg=f"leakage on {key}")


if __name__ == "__main__":
    unittest.main()
