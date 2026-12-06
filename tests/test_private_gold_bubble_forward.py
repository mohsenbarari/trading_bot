"""Stage 8 forward freezing, snapshot loading and reconciliation."""

from __future__ import annotations

from datetime import datetime, timezone
import importlib.util
import io
import json
from pathlib import Path
import shutil
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout

import numpy as np

from core.market_intelligence.private_gold_bubble_forward import (
    FORWARD_MANIFEST_FILENAME,
    FORWARD_MANIFEST_SCHEMA,
    FORWARD_SCORE_FILENAME,
    FORWARD_SCORE_SCHEMA,
    LoadedForwardSnapshot,
    freeze_bubble_forward_snapshot_from_arrays,
    load_forward_snapshot,
    parse_snapshot_arg,
    score_forward_snapshots,
)
from core.market_intelligence.private_gold_bubble_research import (
    CONTROL_COLUMNS,
    _causal_center,
    label_bubble_changes,
    prepare_bubble_market_inputs,
)
from core.market_intelligence.private_gold_bubble_transitions import (
    TRANSITIONS,
    transition_classes,
)
from core.market_intelligence.private_gold_factor_features import BPS
from core.market_intelligence.private_gold_research_core import (
    HORIZON_BY_NAME,
    nonoverlapping_label_windows,
)
from core.market_intelligence.private_gold_research_fixtures import synthetic_replay
from core.market_intelligence.private_gold_research_inputs import MarketReplay
from core.market_intelligence.private_gold_research_pipeline import write_json


REPO_ROOT = Path(__file__).resolve().parents[1]
LOCAL_ROOT = REPO_ROOT / ".local"
LOCAL_ROOT.mkdir(parents=True, exist_ok=True)
SCRIPT_PATH = REPO_ROOT / "scripts" / "private_gold_research.py"
START = 1_800_000_000
ARRAY_NAMES = (
    "bubble_level_bps",
    "bubble_vs_recent_center_bps",
    "herat_ret_15m_bps",
    "usdt_herat_spread_bps",
    "herat_today__quote_delay_5m",
    "weekday_closure",
    "paper_normal__tomorrow__buy__age_s",
)


def load_cli_module():
    spec = importlib.util.spec_from_file_location("private_gold_research_forward", SCRIPT_PATH)
    if spec is None or spec.loader is None:  # pragma: no cover - defensive
        raise AssertionError("CLI module could not be loaded")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _array_dataset(rows: int = 400):
    rng = np.random.default_rng(31)
    origins = np.asarray([START + 300 * row for row in range(rows)], dtype=np.int64)
    levels = rng.normal(0.0, 20.0, rows)
    signal = rng.normal(size=rows)
    target = 40.0 * np.sign(signal) + rng.normal(0.0, 1.0, rows)
    matrix = np.column_stack((
        levels,
        levels * 0.3 + rng.normal(0, 0.1, rows),
        signal,
        rng.normal(size=rows),
        rng.normal(size=rows),
        rng.normal(size=rows),
        rng.normal(size=rows),
    ))
    return origins, levels, matrix, ARRAY_NAMES, target


def _freeze_arrays(folder: Path, cutoff: int, variant: str = "quote_spreads_only") -> dict:
    origins, levels, matrix, names, target = _array_dataset()
    return freeze_bubble_forward_snapshot_from_arrays(
        origins, levels, matrix, names,
        {"15m": target}, {"15m": origins + 1_200},
        output_dir=folder, horizons=("15m",), variant=variant,
        threads=1, cutoff_epoch=cutoff,
    )


def _replay_arrays(replay: MarketReplay):
    dataset, reference, _, candidates, cutoff = prepare_bubble_market_inputs(replay)
    origins = np.asarray(dataset.bar_end_epoch, dtype=np.int64)
    prices = np.asarray(dataset.bar_price_toman, dtype=float)
    basis = np.full(origins.size, np.nan)
    valid = np.isfinite(reference.parity) & np.isfinite(prices) & (prices > 0)
    basis[valid] = BPS * np.log(prices[valid] / reference.parity[valid])
    names = (*CONTROL_COLUMNS, *candidates.columns)
    matrix = np.column_stack((
        basis.astype(np.float32),
        (basis - _causal_center(origins, basis)).astype(np.float32),
        *candidates.columns.values(),
    ))
    labels = label_bubble_changes(
        origins, basis, HORIZON_BY_NAME["15m"], closed_cutoff=cutoff
    )
    return origins, basis, matrix, names, labels, cutoff


def _iso(epoch: int) -> str:
    return datetime.fromtimestamp(int(epoch), tz=timezone.utc).isoformat()


def _write_offers(path: Path, replay: MarketReplay) -> None:
    lines = [
        json.dumps({
            "occurred_at_utc": _iso(int(offer.occurred_epoch)),
            "available_at_utc": _iso(int(offer.available_epoch)),
            "trade_form": offer.trade_form,
            "settlement": offer.settlement,
            "side": offer.side,
            "clean_price_toman": int(offer.clean_price_toman),
            "quantity": float(offer.quantity),
            "is_ml_spot_eligible": bool(offer.is_ml_spot_eligible),
        })
        for offer in replay.offers
    ]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def _write_quotes(path: Path, replay: MarketReplay) -> None:
    lines = [
        json.dumps({
            "occurred_at_utc": _iso(int(quote.occurred_epoch)),
            "available_at_utc": _iso(int(quote.available_epoch)),
            "series": quote.series,
            "price": float(quote.price),
        })
        for quote in replay.external_quotes
    ]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


class ForwardFreezingTests(unittest.TestCase):
    def setUp(self) -> None:
        self.folder = Path(tempfile.mkdtemp(prefix="v8-forward-", dir=str(LOCAL_ROOT)))
        self.addCleanup(shutil.rmtree, self.folder, ignore_errors=True)

    def test_freeze_writes_immutable_artifacts_with_proven_bounds(self) -> None:
        origins, _, _, _, _ = _array_dataset()
        cutoff = int(origins[-10])
        manifest = _freeze_arrays(self.folder / "snapshot", cutoff)
        snapshot = self.folder / "snapshot"
        self.assertTrue((snapshot / FORWARD_MANIFEST_FILENAME).is_file())
        self.assertEqual(manifest["schema_version"], FORWARD_MANIFEST_SCHEMA)
        self.assertEqual(manifest["market_inputs"], ["offers", "quotes"])
        self.assertEqual(manifest["closed_bar_history_cutoff_epoch"], cutoff)
        self.assertEqual(manifest["variant"], "quote_spreads_only")
        model = manifest["models"]["15m"]
        self.assertTrue((snapshot / model["artifact"]).is_file())
        self.assertTrue((snapshot / model["historical_baseline"]).is_file())
        self.assertTrue(model["artifact"].endswith(".txt"))
        self.assertTrue(model["historical_baseline"].endswith(".npz"))
        self.assertLess(
            model["latest_training_label_maturity"],
            model["latest_calibration_label_maturity"],
        )
        self.assertLessEqual(model["latest_calibration_label_maturity"], cutoff)
        self.assertGreaterEqual(model["train_rows"], 120)
        self.assertGreaterEqual(model["calibration_rows"], 45)
        self.assertGreaterEqual(len(model["feature_names"]), 1)
        self.assertTrue(model["top_features"])
        json.dumps(manifest, allow_nan=False)

        loaded = load_forward_snapshot(snapshot)
        self.assertIsInstance(loaded, LoadedForwardSnapshot)
        self.assertEqual(loaded.variant, "quote_spreads_only")
        self.assertEqual(loaded.closed_bar_history_cutoff_epoch, cutoff)
        self.assertEqual(loaded.market_inputs, ("offers", "quotes"))
        self.assertEqual(set(loaded.models), {"15m"})

    def test_freeze_rejects_insufficient_matured_rows(self) -> None:
        origins, _, _, _, _ = _array_dataset()
        with self.assertRaises(ValueError):
            _freeze_arrays(self.folder / "too-small", int(origins[100]))


class ForwardLoaderTests(unittest.TestCase):
    def setUp(self) -> None:
        self.folder = Path(tempfile.mkdtemp(prefix="v8-forward-", dir=str(LOCAL_ROOT)))
        self.addCleanup(shutil.rmtree, self.folder, ignore_errors=True)
        origins, _, _, _, _ = _array_dataset()
        self.cutoff = int(origins[-10])
        self.manifest = _freeze_arrays(self.folder / "snapshot", self.cutoff)
        self.snapshot = self.folder / "snapshot"

    def _legacy_directory(self, *, market_inputs=("offers", "quotes"), leaky=False) -> Path:
        legacy = self.folder / "legacy"
        legacy.mkdir(exist_ok=True)
        model = dict(self.manifest["models"]["15m"])
        for key in ("artifact", "historical_baseline"):
            shutil.copy(self.snapshot / model[key], legacy / model[key])
        document = {
            "market_inputs": list(market_inputs),
            "closed_bar_history_cutoff_epoch": self.cutoff,
            "model_15m": model,
        }
        if leaky:
            document["closed_bar_history_cutoff_epoch"] = (
                model["latest_calibration_label_maturity"] - 1
            )
        (legacy / "forward-snapshot.json").write_text(
            json.dumps(document), encoding="utf-8"
        )
        return legacy

    def test_load_accepts_a_directory_or_the_manifest_file(self) -> None:
        from_directory = load_forward_snapshot(self.snapshot)
        from_manifest = load_forward_snapshot(self.snapshot / FORWARD_MANIFEST_FILENAME)
        self.assertEqual(from_directory, from_manifest)
        labelled = load_forward_snapshot(self.snapshot, label="champion")
        self.assertEqual(labelled.label, "champion")

    def test_load_normalizes_the_codex_legacy_document(self) -> None:
        legacy = self._legacy_directory()
        snapshot = load_forward_snapshot(legacy)
        self.assertEqual(snapshot.variant, "codex_full")
        self.assertEqual(snapshot.label, "legacy")
        self.assertEqual(set(snapshot.models), {"15m"})
        self.assertEqual(snapshot.closed_bar_history_cutoff_epoch, self.cutoff)
        self.assertEqual(
            snapshot.models["15m"]["latest_calibration_label_maturity"],
            self.manifest["models"]["15m"]["latest_calibration_label_maturity"],
        )

    def test_load_rejects_bad_market_inputs_and_leaky_bounds(self) -> None:
        with self.assertRaises(ValueError):
            load_forward_snapshot(self._legacy_directory(market_inputs=("offers",)))
        with self.assertRaises(ValueError):
            load_forward_snapshot(self._legacy_directory(leaky=True))

    def test_parse_snapshot_arg_accepts_label_and_bare_path(self) -> None:
        self.assertEqual(parse_snapshot_arg("/some/path"), (None, Path("/some/path")))
        label, path = parse_snapshot_arg("lean=/some/path")
        self.assertEqual(label, "lean")
        self.assertEqual(path, Path("/some/path"))
        self.assertEqual(parse_snapshot_arg(str(self.snapshot)), (None, Path(str(self.snapshot))))



class ForwardScoringTests(unittest.TestCase):
    def setUp(self) -> None:
        self.folder = Path(tempfile.mkdtemp(prefix="v8-forward-", dir=str(LOCAL_ROOT)))
        self.addCleanup(shutil.rmtree, self.folder, ignore_errors=True)
        self.replay, _ = synthetic_replay(bars=900, seed=4_242)
        origins, basis, matrix, names, labels, _ = _replay_arrays(self.replay)
        self.train_cutoff = int(origins[-60])
        self.lean_dir = self.folder / "lean"
        freeze_bubble_forward_snapshot_from_arrays(
            origins, basis, matrix, names,
            {"15m": labels.change_bps}, {"15m": labels.maturity_epoch},
            output_dir=self.lean_dir, horizons=("15m",),
            variant="quote_spreads_only", threads=1, cutoff_epoch=self.train_cutoff,
        )
        codex_dir = self.folder / "codex"
        manifest = freeze_bubble_forward_snapshot_from_arrays(
            origins, basis, matrix, names,
            {"15m": labels.change_bps}, {"15m": labels.maturity_epoch},
            output_dir=codex_dir, horizons=("15m",),
            variant="controls_only", threads=1, cutoff_epoch=self.train_cutoff,
        )
        legacy = {
            "market_inputs": manifest["market_inputs"],
            "closed_bar_history_cutoff_epoch": manifest["closed_bar_history_cutoff_epoch"],
            "model_15m": manifest["models"]["15m"],
        }
        (codex_dir / "forward-snapshot.json").write_text(
            json.dumps(legacy), encoding="utf-8"
        )
        (codex_dir / FORWARD_MANIFEST_FILENAME).unlink()
        self.snapshots = [
            load_forward_snapshot(self.lean_dir, label="lean"),
            load_forward_snapshot(codex_dir),
        ]

    def _score(self, **kwargs):
        return score_forward_snapshots(
            kwargs.pop("replay", self.replay), self.snapshots,
            session_start_epoch=self.train_cutoff, threads=1, **kwargs,
        )

    @staticmethod
    def _completed(block: dict) -> list[dict]:
        return [row for row in block["rows"] if "actual_change_bps" in row]

    def _hand_transition_brier(self, rows: list[dict], method: str) -> float:
        basis = np.asarray([row["bubble_at_origin_bps"] for row in rows])
        changes = np.asarray([row["actual_change_bps"] for row in rows])
        actual = transition_classes(basis, changes)
        probabilities = np.asarray([
            [row["predictions"][method]["transition_probabilities"][name] for name in TRANSITIONS]
            for row in rows
        ])
        error = probabilities.copy()
        error[np.arange(actual.size), actual] -= 1.0
        return float(np.mean(np.square(error).sum(axis=1)))

    def test_scores_are_coherent_and_match_hand_computed_truth(self) -> None:
        report = self._score()
        self.assertEqual(report["schema_version"], FORWARD_SCORE_SCHEMA)
        self.assertEqual([entry["label"] for entry in report["snapshots"]], ["lean", "codex"])
        block = report["horizons"]["15m"]
        self.assertEqual(set(block["methods"]), {"historical_state", "lean", "codex"})
        self.assertGreater(block["session_rows"], 0)
        rows = self._completed(block)
        self.assertGreater(len(rows), 0)
        for row in block["rows"]:
            for prediction in row["predictions"].values():
                total = sum(prediction["transition_probabilities"].values())
                self.assertAlmostEqual(total, 1.0, places=12)
                self.assertIn(prediction["most_likely_transition"], TRANSITIONS)
                self.assertGreaterEqual(prediction["negative_probability"], 0.0)
                self.assertGreaterEqual(prediction["positive_probability"], 0.0)
        windows = nonoverlapping_label_windows(
            [(row["origin_epoch"], row["maturity_epoch"]) for row in rows]
        )
        self.assertEqual(block["nonoverlapping_rows"], windows)
        self.assertEqual(block["matured_rows"], len(rows))
        for method in block["methods"]:
            self.assertAlmostEqual(
                block["all_matured_scores"][method]["transition_brier"],
                self._hand_transition_brier(rows, method),
                places=12,
            )
        basis = np.asarray([row["bubble_at_origin_bps"] for row in rows])
        changes = np.asarray([row["actual_change_bps"] for row in rows])
        for label, eligible, positive in (
            ("negative_to_positive", basis < 0, True),
            ("positive_to_negative", basis > 0, False),
        ):
            if label not in block["event_brier"]:
                continue
            observed = (basis + changes > 0) if positive else (basis + changes < 0)
            key = "positive_probability" if positive else "negative_probability"
            for method in block["methods"]:
                expected = float(np.mean(np.square(
                    np.asarray([
                        row["predictions"][method][key] for row in rows
                    ])[eligible] - observed[eligible]
                )))
                self.assertAlmostEqual(
                    block["event_brier"][label]["brier"][method], expected, places=12
                )
        json.dumps(report, allow_nan=False)


    def test_two_stage_scoring_keeps_earlier_predictions_and_rejects_tampering(self) -> None:
        stage_one_replay = MarketReplay(
            self.replay.offers, self.replay.external_quotes, self.replay.bar_seconds,
            int(self.train_cutoff + 1_200), self.replay.provenance,
        )
        stage_one = score_forward_snapshots(
            stage_one_replay, self.snapshots,
            session_start_epoch=self.train_cutoff, threads=1,
        )
        first_path = write_json(stage_one, self.folder / "stage-one.json", compact=True)
        stage_two = self._score(existing_report_path=first_path)
        self.assertGreaterEqual(
            stage_two["horizons"]["15m"]["matured_rows"],
            stage_one["horizons"]["15m"]["matured_rows"],
        )
        prior_rows = {
            int(row["origin_epoch"]): row
            for row in stage_one["horizons"]["15m"]["rows"]
        }
        for row in stage_two["horizons"]["15m"]["rows"]:
            old = prior_rows.get(int(row["origin_epoch"]))
            if old is None:
                continue
            for method, prediction in old["predictions"].items():
                self.assertEqual(
                    prediction["most_likely_transition"],
                    row["predictions"][method]["most_likely_transition"],
                )
                for name, value in prediction["transition_probabilities"].items():
                    self.assertAlmostEqual(
                        value,
                        row["predictions"][method]["transition_probabilities"][name],
                        places=12,
                    )

        document = json.loads(first_path.read_text(encoding="utf-8"))
        block = document["horizons"]["15m"]
        row = block["rows"][0]
        method = sorted(row["predictions"])[0]
        first_name = TRANSITIONS[0]
        row["predictions"][method]["transition_probabilities"][first_name] = (
            row["predictions"][method]["transition_probabilities"][first_name] + 1e-6
        )
        tampered = self.folder / "tampered.json"
        tampered.write_text(json.dumps(document), encoding="utf-8")
        with self.assertRaises(ValueError):
            self._score(existing_report_path=tampered)

    def test_overlap_parity_confirms_a_matching_cached_matrix(self) -> None:
        origins, basis, matrix, names, _, _ = _replay_arrays(self.replay)
        cache = self.folder / "overlap.npz"
        np.savez(
            cache, origins=origins, basis=basis, matrix=matrix,
            feature_names=np.asarray(names),
        )
        report = self._score(overlap_npz_path=cache)
        self.assertEqual(set(report["overlap_parity"]), {"lean", "codex"})
        for parity in report["overlap_parity"].values():
            self.assertGreater(parity["verified_bars"], 0)
            self.assertTrue(parity["parity_ok"])
            self.assertEqual(parity["mismatched_features"], [])
            self.assertLessEqual(parity["basis_max_abs_diff"], 1e-4)

    def test_noncontiguous_session_maturities_stay_aligned(self) -> None:
        origins, _, _, _, _, _ = _replay_arrays(self.replay)
        # Drop offers inside one mid-session window so mature rows are noncontiguous
        gap_origin = int(origins[-30])
        trimmed_offers = tuple(
            offer for offer in self.replay.offers
            if not (gap_origin - 300 <= offer.occurred_epoch <= gap_origin)
        )
        gap_replay = MarketReplay(
            trimmed_offers, self.replay.external_quotes, self.replay.bar_seconds,
            self.replay.cutoff_epoch, self.replay.provenance,
        )
        report = score_forward_snapshots(
            gap_replay, self.snapshots,
            session_start_epoch=self.train_cutoff, threads=1,
        )
        block = report["horizons"]["15m"]
        rows = self._completed(block)
        self.assertGreater(block["session_rows"], block["matured_rows"])
        for method in block["methods"]:
            self.assertAlmostEqual(
                block["all_matured_scores"][method]["transition_brier"],
                self._hand_transition_brier(rows, method),
                places=12,
            )


class ForwardCliTests(unittest.TestCase):
    def setUp(self) -> None:
        self.folder = Path(tempfile.mkdtemp(prefix="v8-forward-", dir=str(LOCAL_ROOT)))
        self.addCleanup(shutil.rmtree, self.folder, ignore_errors=True)
        self.replay, _ = synthetic_replay(bars=700, seed=9_191)
        origins, _, _, _, _, _ = _replay_arrays(self.replay)
        self.cutoff = int(origins[-40])
        self.offers = self.folder / "offers.jsonl"
        self.quotes = self.folder / "quotes.jsonl"
        _write_offers(self.offers, self.replay)
        _write_quotes(self.quotes, self.replay)

    def test_cli_freezes_and_scores_the_same_snapshot(self) -> None:
        cli = load_cli_module()
        snapshot = self.folder / "snapshot"
        with redirect_stdout(io.StringIO()):
            frozen = cli.main([
                "bubble-forward-freeze",
                "--offers", str(self.offers), "--quotes", str(self.quotes),
                "--cutoff", _iso(self.cutoff), "--horizons", "15m",
                "--variant", "quote_spreads_only", "--threads", "1",
                "--output-dir", str(snapshot), "--quiet",
            ])
        self.assertEqual(frozen, 0)
        self.assertTrue((snapshot / FORWARD_MANIFEST_FILENAME).is_file())
        loaded = load_forward_snapshot(snapshot)
        self.assertEqual(loaded.variant, "quote_spreads_only")

        output = self.folder / "score"
        stdout = io.StringIO()
        with redirect_stdout(stdout):
            scored = cli.main([
                "bubble-forward-score",
                "--snapshot-dir", f"lean={snapshot}",
                "--offers", str(self.offers), "--quotes", str(self.quotes),
                "--session-start", _iso(self.cutoff),
                "--threads", "1", "--output-dir", str(output),
            ])
        self.assertEqual(scored, 0)
        report_path = output / FORWARD_SCORE_FILENAME
        self.assertTrue(report_path.is_file())
        report = json.loads(report_path.read_text(encoding="utf-8"))
        self.assertEqual(report["schema_version"], FORWARD_SCORE_SCHEMA)
        self.assertEqual([entry["label"] for entry in report["snapshots"]], ["lean"])
        self.assertIn("15m", report["horizons"])
        summary = json.loads(stdout.getvalue())
        self.assertEqual(summary["report"], FORWARD_SCORE_FILENAME)
        self.assertEqual(summary["snapshots"], ["lean"])

        with redirect_stderr(io.StringIO()):
            rejected = cli.main([
                "bubble-forward-freeze",
                "--offers", str(self.offers), "--quotes", str(self.quotes),
                "--horizons", "15m", "--output-dir", str(self.folder / "live-out"),
                "--quiet",
            ])
        self.assertEqual(rejected, 2)


if __name__ == "__main__":
    unittest.main()

