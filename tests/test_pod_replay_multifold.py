"""Unit tests for the Option B zero-leakage multi-fold 20-day replay suite.

Fast, synthetic and fully isolated from production/shadow stores::

    /srv/trading-bot/market-data/bubble-lab-venv/bin/python \
        -m unittest tests/test_pod_replay_multifold.py -v
"""

from __future__ import annotations

import dataclasses
import json
from pathlib import Path
import tempfile
import unittest

import numpy as np

from core.market_intelligence.pod_orchestrator import replay_multifold as mf
from core.market_intelligence.pod_orchestrator import specialists_v2 as sv

REPO_ROOT = Path(__file__).resolve().parents[1]
MODULE_PATH = (
    REPO_ROOT / "core" / "market_intelligence" / "pod_orchestrator" / "replay_multifold.py"
)
SCRIPT_PATH = REPO_ROOT / "scripts" / "run_pod_orchestrator.py"
FORBIDDEN_TOKEN = "".join(["life", "time", "_", "sec", "onds"])

T0 = 1_795_000_000
SPACING = 1_800
HORIZONS = ("60m", "240m")


# ---------------------------------------------------------------------------
# Synthetic fixtures
# ---------------------------------------------------------------------------


def _forward_targets(absh: np.ndarray, steps: int) -> tuple[np.ndarray, np.ndarray]:
    n = int(absh.size)
    forward = np.zeros(n, dtype=np.float64)
    valid = np.zeros(n, dtype=bool)
    if n > steps:
        forward[:-steps] = 10_000.0 * np.log(absh[steps:] / absh[:-steps])
        valid[:-steps] = True
    return forward, valid


def _minimal_dataset(
    n_rows: int = 4_320,
    *,
    spacing: int = SPACING,
    t0: int = T0,
) -> sv.PodDataset:
    """Small but complete causal ``PodDataset`` (5m-style grid, no OHLCV)."""

    epochs = (int(t0) + int(spacing) * np.arange(int(n_rows), dtype=np.int64)).astype(
        np.int64
    )
    rng = np.random.default_rng(11)
    absh = 1e8 * np.exp(np.cumsum(rng.normal(0.0, 3e-4, int(n_rows))))
    parity = absh * np.exp(rng.normal(0.0, 2e-4, int(n_rows)))
    bubble = np.log(absh / parity) * 10_000.0
    regime_feats = sv.compute_regime_features(absh, bubble)
    fit_rows = np.arange(0, int(0.6 * int(n_rows)), dtype=np.int64)
    thresholds = sv.fit_regime_thresholds(regime_feats, fit_rows)
    classified = sv.classify_regime_series(regime_feats, thresholds)
    calendar = sv.build_calendar_context(
        epochs, np.asarray(classified["probs"], dtype=np.float64)
    )
    targets: dict[str, np.ndarray] = {}
    matured: dict[str, np.ndarray] = {}
    overnight: dict[str, np.ndarray] = {}
    for horizon, steps in sv.HORIZON_STEPS_BARS.items():
        forward, valid = _forward_targets(absh, int(steps))
        targets[horizon] = forward
        matured[horizon] = valid
        overnight[horizon] = np.zeros(int(n_rows), dtype=bool)
    return sv.PodDataset(
        epochs=epochs,
        absh_close=absh,
        parity_toman=parity,
        bubble_bps=bubble,
        offer_names=["offer_feature"],
        offer_X=np.zeros((int(n_rows), 1), dtype=np.float64),
        regime_feats=regime_feats,
        regime_thresholds=thresholds,
        regime_probs=np.asarray(classified["probs"], dtype=np.float64),
        regime_codes=np.asarray(classified["regime_codes"], dtype=np.int64),
        vol_scale=np.asarray(classified["vol_scale"], dtype=np.float64),
        calendar=calendar,
        leadlag_names=[],
        leadlag_X=np.zeros((int(n_rows), 0), dtype=np.float64),
        targets=targets,
        overnight=overnight,
        matured=matured,
        fit_rows=fit_rows,
        val_rows=np.arange(
            int(0.6 * int(n_rows)), int(0.8 * int(n_rows)), dtype=np.int64
        ),
        eval_rows=np.arange(int(0.8 * int(n_rows)), int(n_rows), dtype=np.int64),
        bars_by_asset={},
        meta={"snapshot_path": ""},
    )


def _write_synthetic_snapshot(root: Path, *, n_rows: int = 2_113) -> Path:
    """Write a synthetic ``gpu_v3_snapshot.npz`` that spans ~44 days of 30m bars."""

    rng = np.random.default_rng(29)
    epochs = (T0 + SPACING * np.arange(int(n_rows), dtype=np.int64)).astype(np.int64)
    absh = 1e8 * np.exp(np.cumsum(rng.normal(0.0, 3e-4, int(n_rows))))
    parity = absh * np.exp(rng.normal(0.0, 2e-4, int(n_rows)))
    bubble = np.log(absh / parity) * 10_000.0
    n_features = 110
    feature_names = np.asarray(
        [f"f{index}" for index in range(n_features)], dtype="<U30"
    )
    payload: dict[str, np.ndarray] = {
        "bar_end_epoch": epochs,
        "X": rng.normal(0, 0.5, (int(n_rows), n_features)).astype(np.float32),
        "feature_names": feature_names,
        "bubble_bps": bubble.astype(np.float32),
        "parity_toman": parity,
        "abshodeh_toman": absh,
        "seq_cont": rng.normal(0, 0.3, (int(n_rows), 64, 14)).astype(np.float16),
        "seq_valid": np.ones((int(n_rows), 64), dtype=bool),
        "seq_side": np.tile(np.where(np.arange(64) % 2, 2, 1), (int(n_rows), 1)).astype(
            np.uint8
        ),
        "seq_quantity": np.full((int(n_rows), 64), 2, dtype=np.uint8),
        "seq_conditional": np.ones((int(n_rows), 64), dtype=np.uint8),
        "seq_coded_ending": np.tile(np.arange(64) % 10, (int(n_rows), 1)).astype(
            np.uint8
        ),
        "fit_rows": np.arange(0, int(0.5 * int(n_rows)), dtype=np.int64),
        "val_rows": np.arange(
            int(0.5 * int(n_rows)), int(0.7 * int(n_rows)), dtype=np.int64
        ),
        "eval_rows": np.arange(int(0.7 * int(n_rows)), int(n_rows), dtype=np.int64),
        "cutoff_epoch": np.asarray([int(epochs[int(0.7 * int(n_rows))])]),
        "embargo_seconds": np.asarray([86_400]),
    }
    for horizon, steps in sv.HORIZON_STEPS_BARS.items():
        forward, valid = _forward_targets(absh, int(steps))
        payload[f"targets_{horizon}"] = forward.astype(np.float32)
        payload[f"overnight_{horizon}"] = np.zeros(int(n_rows), dtype=bool)
        payload[f"matured_{horizon}"] = valid
    snapshot_path = root / "gpu_v3_snapshot.npz"
    np.savez(snapshot_path, **payload)
    return snapshot_path


# ---------------------------------------------------------------------------
# 1. Walk-forward causality + embargo
# ---------------------------------------------------------------------------


class WalkForwardSplitTests(unittest.TestCase):
    def test_walk_forward_splits_strict_causality_and_embargo(self) -> None:
        dataset = _dataset()
        epochs = np.asarray(dataset.epochs, dtype=np.int64)
        splits = mf.build_walk_forward_splits(dataset)
        self.assertEqual(
            [item["fold_id"] for item in splits],
            ["wf_fold_1", "wf_fold_2", "wf_fold_3"],
        )
        guard = mf.DEFAULT_HORIZON_GUARD_SEC
        evaluated = 0
        for split in splits:
            fit_tr = np.asarray(split["fit_tr"], dtype=np.int64)
            fit_es = np.asarray(split["fit_es"], dtype=np.int64)
            val_rows = np.asarray(split["val_rows"], dtype=np.int64)
            eval_rows = np.asarray(split["eval_rows"], dtype=np.int64)
            self.assertGreater(fit_tr.size, 0)
            self.assertGreater(fit_es.size, 0)
            self.assertGreater(val_rows.size, 0)
            self.assertGreater(eval_rows.size, 0)
            embargo = int(split["fit_embargo_sec"])
            self.assertLess(
                int(epochs[fit_tr].max()),
                int(epochs[fit_es].min()) - embargo,
            )
            self.assertLess(int(epochs[fit_es].max()), int(epochs[val_rows].min()))
            self.assertLessEqual(
                int(epochs[val_rows].max()) + guard,
                int(epochs[eval_rows].min()) - mf.EMBARGO,
            )
            self.assertLessEqual(
                int(epochs[fit_es].max()) + guard,
                int(epochs[val_rows].min()) - mf.EMBARGO,
            )
            self.assertLess(int(epochs[eval_rows].min()), int(split["test_end"]))
            self.assertGreaterEqual(
                int(epochs[eval_rows].min()), int(split["test_start"])
            )
            sets = [
                set(fit_tr.tolist()),
                set(fit_es.tolist()),
                set(val_rows.tolist()),
                set(eval_rows.tolist()),
            ]
            for left in range(len(sets)):
                for right in range(left + 1, len(sets)):
                    self.assertFalse(sets[left] & sets[right], "row sets must not overlap")
            evaluated += eval_rows.size
        self.assertGreater(evaluated, 0)

    def test_walk_forward_test_windows_are_20_days(self) -> None:
        dataset = _dataset()
        splits = mf.build_walk_forward_splits(dataset)
        epochs = np.asarray(dataset.epochs, dtype=np.int64)
        t0 = int(epochs[0])
        self.assertEqual(splits[0]["test_start"], t0 + 40 * mf.DAY)
        self.assertEqual(splits[0]["test_end"], t0 + 60 * mf.DAY)
        self.assertEqual(splits[1]["test_start"], t0 + 60 * mf.DAY)
        self.assertEqual(splits[1]["test_end"], t0 + 80 * mf.DAY)
        self.assertEqual(splits[2]["test_start"], t0 + 80 * mf.DAY)
        self.assertEqual(splits[2]["test_end"], int(epochs[-1]) + 1)
        for split in splits:
            self.assertLessEqual(
                int(split["test_end"]) - int(split["test_start"]), 20 * mf.DAY + 1
            )


# ---------------------------------------------------------------------------
# 2. Purged block CV: bilateral purge + label maturity + ordering
# ---------------------------------------------------------------------------


class BlockCvSplitTests(unittest.TestCase):
    def test_purged_block_cv_splits_bilateral_purge_and_order(self) -> None:
        dataset = _dataset()
        epochs = np.asarray(dataset.epochs, dtype=np.int64)
        guard = mf.DEFAULT_HORIZON_GUARD_SEC
        splits = mf.build_purged_block_cv_splits(dataset, n_blocks=5)
        self.assertEqual(len(splits), 5)
        for split in splits:
            test_start = int(split["test_start"])
            test_end = int(split["test_end"])
            purge = int(split["purge_sec"])
            self.assertEqual(purge, mf.DEFAULT_PURGE_SEC)
            fit_tr = np.asarray(split["fit_tr"], dtype=np.int64)
            fit_es = np.asarray(split["fit_es"], dtype=np.int64)
            val_rows = np.asarray(split["val_rows"], dtype=np.int64)
            eval_rows = np.asarray(split["eval_rows"], dtype=np.int64)
            self.assertGreater(eval_rows.size, 0)
            self.assertGreater(fit_tr.size, 0)
            self.assertGreater(fit_es.size, 0)
            self.assertGreater(val_rows.size, 0)
            purge_low = test_start - purge
            purge_high = test_end + purge
            for rows in (fit_tr, fit_es, val_rows):
                times = epochs[rows]
                self.assertFalse(
                    np.any((times >= purge_low) & (times <= purge_high)),
                    "no training/validation bar may sit inside the purged window",
                )
                before = times[times < test_start]
                self.assertTrue(
                    np.all(before + guard <= purge_low),
                    "pre-test labels must mature before the purged window",
                )
                after = times[times > test_end]
                self.assertTrue(np.all(after >= purge_high))
            self.assertLess(
                int(epochs[fit_tr].max()),
                int(epochs[fit_es].min()) - int(split["fit_embargo_sec"]),
            )
            self.assertLess(int(epochs[fit_es].max()), int(epochs[val_rows].min()))
            self.assertFalse(
                set(fit_tr.tolist()) & set(fit_es.tolist()),
                "fit_tr / fit_es must be disjoint",
            )
            self.assertFalse(set(fit_es.tolist()) & set(val_rows.tolist()))
            start_times = epochs[eval_rows]
            self.assertTrue(np.all(start_times >= test_start))
            self.assertTrue(np.all(start_times < test_end))



# ---------------------------------------------------------------------------
# 3. Fold dataset re-fits regime thresholds on fit rows only
# ---------------------------------------------------------------------------


class FoldDatasetTests(unittest.TestCase):
    def test_fold_dataset_refits_regime_thresholds_without_eval_leakage(self) -> None:
        base = _dataset()
        split = mf.build_walk_forward_splits(base)[0]
        fit_rows = np.asarray(split["fit_rows"], dtype=np.int64)
        val_rows = np.asarray(split["val_rows"], dtype=np.int64)
        eval_rows = np.asarray(split["eval_rows"], dtype=np.int64)
        clean = mf._make_fold_dataset(
            base,
            fit_rows=fit_rows,
            val_rows=val_rows,
            eval_rows=eval_rows,
            cutoff_epoch=int(split["test_start"]),
        )
        self.assertEqual(clean.meta["cutoff_epoch"], int(split["test_start"]))
        self.assertEqual(clean.meta["n_fit_rows"], int(fit_rows.size))
        self.assertEqual(clean.meta["n_val_rows"], int(val_rows.size))
        self.assertEqual(clean.meta["n_eval_rows"], int(eval_rows.size))
        self.assertEqual(
            clean.regime_thresholds, sv.fit_regime_thresholds(base.regime_feats, fit_rows)
        )

        absh = np.asarray(base.absh_close, dtype=np.float64).copy()
        bubble = np.asarray(base.bubble_bps, dtype=np.float64).copy()
        absh[eval_rows] = absh[eval_rows] * 1.5 + 5_000_000.0
        bubble[eval_rows] = bubble[eval_rows] + 750.0
        feats = sv.compute_regime_features(absh, bubble)
        self.assertFalse(
            np.allclose(
                np.asarray(feats["bubble_z_288"])[eval_rows],
                np.asarray(base.regime_feats["bubble_z_288"])[eval_rows],
            ),
            "the eval-row perturbation must actually change the eval features",
        )
        perturbed = dataclasses.replace(
            base, absh_close=absh, bubble_bps=bubble, regime_feats=feats
        )
        dirty = mf._make_fold_dataset(
            perturbed,
            fit_rows=fit_rows,
            val_rows=val_rows,
            eval_rows=eval_rows,
            cutoff_epoch=int(split["test_start"]),
        )
        self.assertEqual(clean.regime_thresholds, dirty.regime_thresholds)
        observed = np.concatenate([fit_rows, val_rows])
        self.assertTrue(
            np.allclose(clean.regime_probs[observed], dirty.regime_probs[observed])
        )
        self.assertTrue(
            np.array_equal(clean.regime_codes[observed], dirty.regime_codes[observed])
        )
        self.assertTrue(
            np.allclose(clean.vol_scale[observed], dirty.vol_scale[observed])
        )
        self.assertTrue(
            np.array_equal(
                np.asarray(clean.calendar["tehran_hour"])[observed],
                np.asarray(dirty.calendar["tehran_hour"])[observed],
            )
        )
        self.assertTrue(
            np.allclose(
                np.asarray(clean.calendar["regime_probs"])[observed],
                np.asarray(dirty.calendar["regime_probs"])[observed],
            )
        )


# ---------------------------------------------------------------------------
# 4. Non-overlapping selection + paired block bootstrap
# ---------------------------------------------------------------------------


class OverlapAndBootstrapTests(unittest.TestCase):
    def test_non_overlapping_and_paired_block_bootstrap(self) -> None:
        rows: list[dict[str, object]] = []
        for index in range(20):
            rows.append(
                {"fold_id": "f1", "horizon": "60m", "epoch": T0 + 300 * index}
            )
        for index in range(20):
            rows.append(
                {"fold_id": "f1", "horizon": "240m", "epoch": T0 + 300 * index}
            )
        for index in range(6):
            rows.append(
                {"fold_id": "f2", "horizon": "60m", "epoch": T0 + 300 * index}
            )
        picked = mf.non_overlapping_indices(rows)
        per_group: dict[tuple[str, str], list[int]] = {}
        for index in picked:
            key = (str(rows[index]["fold_id"]), str(rows[index]["horizon"]))
            per_group.setdefault(key, []).append(int(rows[index]["epoch"]))
        self.assertEqual(sorted(per_group[("f1", "60m")]), [T0, T0 + 3_600])
        self.assertEqual(sorted(per_group[("f1", "240m")]), [T0])
        self.assertEqual(sorted(per_group[("f2", "60m")]), [T0])
        for key, epochs in per_group.items():
            stride = 3_600 if key[1] == "60m" else 14_400
            ordered = sorted(epochs)
            for left, right in zip(ordered, ordered[1:]):
                self.assertGreaterEqual(right - left, stride)
        self.assertEqual(len(picked), 4)

        positive = mf.paired_block_bootstrap(
            {"60m": np.full(240, 5.0), "240m": np.full(240, 3.0)},
            n_boot=300,
            seed=7,
        )
        self.assertEqual(positive["n"], 480)
        self.assertAlmostEqual(float(positive["mean_diff"]), 4.0, places=6)
        self.assertGreater(float(positive["ci95_low"]), 0.0)
        self.assertGreater(float(positive["ci95_high"]), 0.0)
        self.assertTrue(positive["significant_95"])
        self.assertAlmostEqual(float(positive["p_value_one_sided"]), 0.0, places=6)

        negative = mf.paired_block_bootstrap(
            {"60m": np.full(120, -2.0)}, n_boot=200, seed=7
        )
        self.assertEqual(negative["n"], 120)
        self.assertLess(float(negative["ci95_high"]), 0.0)
        self.assertFalse(negative["significant_95"])
        self.assertAlmostEqual(
            float(negative["p_value_one_sided"]), 1.0, places=6
        )

        empty = mf.paired_block_bootstrap({"60m": np.zeros(0)}, n_boot=50)
        self.assertEqual(empty["n"], 0)
        self.assertIsNone(empty["mean_diff"])
        self.assertFalse(empty["significant_95"])



# ---------------------------------------------------------------------------
# 5. End-to-end synthetic multi-fold report
# ---------------------------------------------------------------------------


class MultiFoldEndToEndTests(unittest.TestCase):
    def test_end_to_end_synthetic_multifold_report_and_no_lifetime_token(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            snapshot = _write_synthetic_snapshot(root)
            out_dir = root / "out"
            report = mf.run_pod_replay_multifold(
                output_dir=out_dir,
                snapshot_path=snapshot,
                ohlcv_db_path=root / "missing-ohlcv.sqlite3",
                suite="both",
                n_jobs=2,
                n_blocks=3,
                n_boot=120,
            )
            self.assertEqual(report["status"], "OK")
            self.assertEqual(report["schema_version"], mf.MULTIFOLD_SCHEMA_VERSION)
            self.assertFalse(report["environment"]["real_ohlcv_pipeline"])
            walk_forward = report["walk_forward_20d"]
            block_cv = report["block_cv_20d"]
            self.assertTrue(walk_forward["causal"])
            self.assertFalse(block_cv["causal"])
            self.assertGreater(walk_forward["n_scored_rows"], 0)
            self.assertGreater(block_cv["n_scored_rows"], 0)
            for block in (walk_forward, block_cv):
                self.assertGreaterEqual(block["n_folds"], 1)
                models = block["pooled_overall"]["models"]
                for name in ("pod_v2_meta_router", "pod_v1_baseline", "joint_v2_meta"):
                    self.assertIn(name, models)
                    self.assertIsNotNone(models[name]["mae_bps"])
                self.assertEqual(len(block["pod_ablations"]), 7)
                self.assertGreater(block["non_overlapping"]["n_predictions"], 0)
                for key in ("v2_vs_joint_mae_bps", "v2_vs_v1_mae_bps", "v2_vs_v1_brier"):
                    self.assertIn(key, block["bootstrap_95"])
                    self.assertIn("ci95_low", block["bootstrap_95"][key])
                self.assertIn("stability", block)
                self.assertIn("pooled_by_horizon", block)
                self.assertIn("pooled_by_session", block)
                self.assertIn("per_regime", block)
                fold = block["folds"][0]
                for key in (
                    "fold_id",
                    "date_start",
                    "date_end",
                    "absh_start_toman",
                    "absh_end_toman",
                    "price_change_pct",
                    "dominant_regime",
                    "n_eval",
                    "v2",
                    "v1",
                    "joint_v2_meta",
                    "delta_v2_vs_joint_bps",
                    "delta_v2_vs_v1_brier",
                ):
                    self.assertIn(key, fold)

            json_path = out_dir / "pod_replay_multifold_report.json"
            md_path = out_dir / "pod_replay_multifold_report.md"
            self.assertTrue(json_path.exists())
            self.assertTrue(md_path.exists())
            payload = json.loads(json_path.read_text(encoding="utf-8"))
            self.assertEqual(payload["status"], "OK")
            self.assertEqual(
                payload["walk_forward_20d"]["n_scored_rows"],
                walk_forward["n_scored_rows"],
            )
            self.assertEqual(
                payload["block_cv_20d"]["n_scored_rows"],
                block_cv["n_scored_rows"],
            )
            markdown = md_path.read_text(encoding="utf-8")
            self.assertIn("walk_forward_20d", markdown)
            self.assertIn("block_cv_20d", markdown)
            self.assertIn("بوت‌استرپ", markdown)
            self.assertNotIn(FORBIDDEN_TOKEN, markdown)
            self.assertNotIn(FORBIDDEN_TOKEN, json_path.read_text(encoding="utf-8"))
            self.assertNotIn(
                FORBIDDEN_TOKEN, MODULE_PATH.read_text(encoding="utf-8")
            )
            self.assertNotIn(FORBIDDEN_TOKEN, Path(__file__).read_text(encoding="utf-8"))

    def test_cli_flags_are_purely_additive(self) -> None:
        import importlib.util

        spec = importlib.util.spec_from_file_location(
            "run_pod_orchestrator_multifold", SCRIPT_PATH
        )
        module = importlib.util.module_from_spec(spec)
        assert spec.loader is not None
        spec.loader.exec_module(module)
        args = module._parse_args(["--replay-multifold"])
        self.assertTrue(args.replay_multifold)
        self.assertEqual(args.multifold_suite, "both")
        args = module._parse_args(
            ["--replay-multifold", "--multifold-suite", "block-cv"]
        )
        self.assertEqual(args.multifold_suite, "block-cv")
        default_args = module._parse_args([])
        self.assertFalse(default_args.replay_multifold)
        self.assertEqual(default_args.multifold_suite, "both")
        # the pre-existing flags keep working unchanged (purely additive)
        legacy = module._parse_args(["--replay-10d", "--n-jobs", "2"])
        self.assertTrue(legacy.replay_10d)
        self.assertFalse(legacy.replay_multifold)
        self.assertEqual(legacy.n_jobs, 2)


_DATASET_CACHE: dict[tuple[int, int, int], sv.PodDataset] = {}


def _dataset(
    n_rows: int = 4_320, *, spacing: int = SPACING, t0: int = T0
) -> sv.PodDataset:
    """Memoised synthetic dataset so the split tests stay fast."""

    key = (int(n_rows), int(spacing), int(t0))
    if key not in _DATASET_CACHE:
        _DATASET_CACHE[key] = _minimal_dataset(n_rows, spacing=spacing, t0=t0)
    return _DATASET_CACHE[key]


if __name__ == "__main__":  # pragma: no cover - unittest entry point
    unittest.main()

