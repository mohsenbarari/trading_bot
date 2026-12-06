"""Stage 7 feature-family ablation: classification, pruning and the CLI path."""

from __future__ import annotations

import importlib.util
import io
import json
from pathlib import Path
import shutil
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout

import numpy as np

from core.market_intelligence.private_gold_bubble_ablation import (
    ABLATION_REPORT_FILENAME,
    ABLATION_REPORT_SCHEMA,
    FEATURE_FAMILIES,
    classify_bubble_feature_family,
    prune_collinear_columns,
    run_bubble_ablation_from_arrays,
)


REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPT_PATH = REPO_ROOT / "scripts" / "private_gold_research.py"
START = 1_800_000_000


def load_cli_module():
    spec = importlib.util.spec_from_file_location("private_gold_research_ablation", SCRIPT_PATH)
    if spec is None or spec.loader is None:  # pragma: no cover - defensive
        raise AssertionError("CLI module could not be loaded")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _numbers(value: object) -> list[float]:
    """Flatten every float inside a nested report so finiteness can be asserted."""

    found: list[float] = []
    if isinstance(value, dict):
        for item in value.values():
            found.extend(_numbers(item))
    elif isinstance(value, (list, tuple)):
        for item in value:
            found.extend(_numbers(item))
    elif isinstance(value, (int, float)) and not isinstance(value, bool):
        found.append(float(value))
    return found


class FeatureFamilyClassificationTests(unittest.TestCase):
    def test_every_pattern_maps_to_exactly_one_family(self) -> None:
        cases = {
            "bubble_level_bps": "BUBBLE_STATE_CONTROLS",
            "bubble_vs_recent_center_bps": "BUBBLE_STATE_CONTROLS",
            "paper_normal__tomorrow__buy__vs__paper_swim__today__sell__spread": "BOOK_SPREADS",
            "paper_normal__tomorrow__buy__vs__physical__tomorrow__sell__spread_chg_15m": "BOOK_SPREADS",
            "paper_swim__today__sell__then__paper_normal__tomorrow__buy_15m": "BOOK_SEQUENCES",
            "paper_normal__tomorrow__buy__digit_10000_3_15m": "BOOK_PRICE_DIGITS",
            "xauusd__quote_receipts_5m": "QUOTE_EVENTS_TIMING",
            "paper_normal__tomorrow__buy__age_s": "BOOK_FLOW_AND_AGE",
            "paper_normal__tomorrow__buy__ret_bps_15m": "BOOK_FLOW_AND_AGE",
            "usdt_herat_spread_bps": "QUOTE_SPREADS_AND_RETURNS",
            "herat_ret_1440m_bps": "QUOTE_SPREADS_AND_RETURNS",
            "herat_tomorrow_today_carry_bps": "QUOTE_SPREADS_AND_RETURNS",
            "herat_selected_age_s": "QUOTE_SPREADS_AND_RETURNS",
            "herat_reference_is_today": "QUOTE_SPREADS_AND_RETURNS",
            "union_to_parity_bps": "QUOTE_SPREADS_AND_RETURNS",
            "gold_union_age_s": "QUOTE_SPREADS_AND_RETURNS",
            "day_of_year_sin": "CALENDAR_AND_SESSION",
            "weekday_closure": "CALENDAR_AND_SESSION",
            "intraday_minute_of_day": "CALENDAR_AND_SESSION",
        }
        for name, expected in cases.items():
            self.assertEqual(classify_bubble_feature_family(name), expected, name)
        self.assertEqual(len(FEATURE_FAMILIES), 8)
        self.assertEqual(set(cases.values()), set(FEATURE_FAMILIES))


class CollinearityPruningTests(unittest.TestCase):
    def setUp(self) -> None:
        self.folder = Path(tempfile.mkdtemp(prefix="v7-ablation-", dir=str(REPO_ROOT)))
        self.addCleanup(shutil.rmtree, self.folder, True)

    def _matrix(self, *, train_rows: int = 400, holdout_rows: int = 120):
        rng = np.random.default_rng(11)
        shared = rng.normal(size=train_rows + holdout_rows)
        columns = {
            "control_level": shared * 40.0,
            "control_center": shared * -12.0 + rng.normal(0, 0.01, shared.size),
            "duplicate_a": shared * 39.999,
            "duplicate_b": shared * 40.001,
            "zero_variance": np.full(shared.size, 7.0),
            "mostly_nan": np.where(
                np.arange(shared.size) < int(0.02 * shared.size), 1.0, np.nan
            ),
            "independent_a": rng.normal(size=shared.size),
            "independent_b": rng.normal(size=shared.size),
        }
        return np.column_stack(list(columns.values())), tuple(columns)

    def test_duplicates_constants_and_sparse_columns_are_dropped(self) -> None:
        matrix, names = self._matrix()
        positions = {name: index for index, name in enumerate(names)}
        kept = prune_collinear_columns(
            matrix[:400],
            candidate_columns=np.arange(len(names)),
            protected_columns=(positions["control_level"], positions["control_center"]),
            max_corr=0.95,
        )
        self.assertEqual(
            list(kept),
            [
                positions["control_level"],
                positions["control_center"],
                positions["independent_a"],
                positions["independent_b"],
            ],
        )

    def test_pruning_uses_train_statistics_only(self) -> None:
        matrix, names = self._matrix()
        positions = {name: index for index, name in enumerate(names)}
        columns = np.arange(len(names))
        protected = (positions["control_level"],)
        first = prune_collinear_columns(
            matrix[:400], candidate_columns=columns, protected_columns=protected,
        )
        rng = np.random.default_rng(5)
        perturbed = matrix.copy()
        perturbed[400:] = rng.normal(size=(perturbed.shape[0] - 400, perturbed.shape[1]))
        second = prune_collinear_columns(
            perturbed[:400], candidate_columns=columns, protected_columns=protected,
        )
        np.testing.assert_array_equal(first, second)
        # A column that only varies out of sample must still be dropped.
        self.assertNotIn(positions["zero_variance"], first)

    def test_zero_and_single_column_inputs_are_handled(self) -> None:
        matrix = np.ones((10, 3))
        self.assertEqual(
            prune_collinear_columns(matrix, candidate_columns=np.arange(3)).size, 0
        )
        single = np.arange(10, dtype=float).reshape(-1, 1)
        np.testing.assert_array_equal(
            prune_collinear_columns(single, candidate_columns=np.arange(1)), [0]
        )
        self.assertEqual(
            prune_collinear_columns(single, candidate_columns=np.empty(0, dtype=int)).size,
            0,
        )


def _synthetic_study(rows: int = 600):
    rng = np.random.default_rng(7)
    origins = np.asarray([START + 300 * row for row in range(rows)], dtype=np.int64)
    signal = rng.normal(size=rows)
    levels = -20.0 + 6.0 * rng.normal(size=rows)
    target = np.where(signal > 0, 38.0, -6.0) + rng.normal(0, 0.9, rows)
    names = (
        "bubble_level_bps",
        "bubble_vs_recent_center_bps",
        "herat_ret_15m_bps",
        "usdt_herat_spread_bps",
        "paper_normal__tomorrow__buy__digit_10000_3_15m",
        "paper_swim__today__sell__then__paper_normal__tomorrow__buy_15m",
        "weekday_closure",
    )
    matrix = np.column_stack((
        levels,
        levels * 0.4 + rng.normal(0, 0.2, rows),
        signal,
        rng.normal(size=rows),
        rng.normal(size=rows),
        rng.normal(size=rows),
        rng.normal(size=rows),
    ))
    return origins, levels, matrix, names, target


class AblationEndToEndTests(unittest.TestCase):
    def setUp(self) -> None:
        self.folder = Path(tempfile.mkdtemp(prefix="v7-ablation-", dir=str(REPO_ROOT)))
        self.addCleanup(shutil.rmtree, self.folder, True)

    def test_signal_family_is_scored_against_every_other_family(self) -> None:
        origins, levels, matrix, names, target = _synthetic_study()
        report = run_bubble_ablation_from_arrays(
            origins, levels, matrix, names,
            {"15m": target}, {"15m": origins + 1_200},
            horizons=("15m",), threads=1,
        )
        self.assertEqual(report["schema_version"], ABLATION_REPORT_SCHEMA)
        self.assertEqual(report["market_inputs"], ["offers", "quotes"])
        self.assertEqual(report["feature_columns"], len(names))
        block = report["horizons"]["15m"]
        self.assertEqual(block["status"], "EVIDENCE_ESTIMATED")
        self.assertGreater(block["holdout_rows"], 0)
        configurations = block["configurations"]
        for name in (
            "controls_only",
            "controls_plus_QUOTE_SPREADS_AND_RETURNS",
            "controls_plus_BOOK_PRICE_DIGITS",
            "controls_plus_BOOK_SEQUENCES",
            "pruned_all",
            "full_all",
        ):
            self.assertIn(name, configurations)
        for name, configuration in configurations.items():
            scores = configuration["scores"]
            self.assertGreaterEqual(scores["direct_transition_brier"], 0.0, name)
            self.assertLessEqual(scores["direct_transition_brier"], 2.0, name)
            self.assertGreaterEqual(scores["direct_sign_brier"], 0.0, name)
            self.assertLessEqual(scores["direct_sign_brier"], 0.5, name)
            self.assertGreaterEqual(scores["shape_interval_score"], 0.0, name)
            self.assertGreaterEqual(scores["shape_median_mae_bps"], 0.0, name)
            self.assertGreaterEqual(configuration["avg_columns_used"], 1.0, name)
            self.assertEqual(
                set(configuration["vs_past_state"]),
                {"direct_transition", "direct_sign", "shape_transition", "shape_interval"},
            )
            self.assertEqual(
                set(configuration["vs_controls_only"]), set(configuration["vs_past_state"])
            )
        numbers = _numbers(report)
        self.assertTrue(numbers)
        self.assertTrue(all(np.isfinite(value) for value in numbers))
        json.dumps(report, allow_nan=False)

    def test_summary_ranks_the_signal_family_first(self) -> None:
        origins, levels, matrix, names, target = _synthetic_study()
        report = run_bubble_ablation_from_arrays(
            origins, levels, matrix, names,
            {"15m": target}, {"15m": origins + 1_200},
            horizons=("15m",), threads=1,
        )
        block = report["horizons"]["15m"]
        summary = block["summary"]
        self.assertEqual(summary["ranking"][0], "controls_plus_QUOTE_SPREADS_AND_RETURNS")
        self.assertEqual(
            summary["best_direct_transition_family"],
            "controls_plus_QUOTE_SPREADS_AND_RETURNS",
        )
        configurations = block["configurations"]
        self.assertGreater(
            configurations["controls_plus_QUOTE_SPREADS_AND_RETURNS"]["vs_past_state"][
                "direct_transition"
            ]["gain"],
            configurations["controls_plus_BOOK_PRICE_DIGITS"]["vs_past_state"][
                "direct_transition"
            ]["gain"],
        )
        self.assertLessEqual(
            summary["pruned_all_columns"], summary["full_all_columns"]
        )

    def test_cli_writes_the_versioned_report_from_a_cached_matrix(self) -> None:
        cli = load_cli_module()
        origins, levels, matrix, names, target = _synthetic_study(rows=520)
        cache = self.folder / "cache.npz"
        np.savez(
            cache, origins=origins, basis=levels, matrix=matrix,
            feature_names=np.asarray(names), target_15m=target,
            maturity_15m=origins + 1_200,
        )
        output = self.folder / "out"
        stdout = io.StringIO()
        with redirect_stdout(stdout):
            code = cli.main([
                "bubble-ablation", "--npz-cache", str(cache), "--horizons", "15m",
                "--output-dir", str(output), "--threads", "1",
                "--forward-test-from", "2027-01-05T00:00:00Z",
            ])
        self.assertEqual(code, 0)
        report_path = output / ABLATION_REPORT_FILENAME
        self.assertTrue(report_path.is_file())
        report = json.loads(report_path.read_text(encoding="utf-8"))
        self.assertEqual(report["schema_version"], ABLATION_REPORT_SCHEMA)
        self.assertEqual(report["max_corr"], 0.95)
        forward = report["horizons"]["15m"]["configurations"]["controls_only"]["forward"]
        self.assertIsNotNone(forward)
        self.assertEqual(forward["start_epoch"], 1_799_107_200)
        self.assertGreater(forward["rows"], 0)
        self.assertGreater(forward["scores"]["direct_transition_brier"], 0.0)
        summary = json.loads(stdout.getvalue())
        self.assertEqual(summary["report"], ABLATION_REPORT_FILENAME)
        self.assertIn("15m", summary["horizons"])
        self.assertTrue(summary["horizons"]["15m"]["ranking"])

    def test_cli_rejects_invalid_input_combinations(self) -> None:
        cli = load_cli_module()
        with redirect_stderr(io.StringIO()):
            missing = cli.main(["bubble-ablation", "--output-dir", str(self.folder / "a")])
        self.assertEqual(missing, 2)
        cache = self.folder / "cache.npz"
        np.savez(
            cache, origins=np.arange(10), basis=np.zeros(10),
            matrix=np.zeros((10, 2)), feature_names=np.asarray(["a", "b"]),
        )
        with redirect_stderr(io.StringIO()):
            mixed = cli.main([
                "bubble-ablation", "--npz-cache", str(cache),
                "--offers", "o.jsonl", "--quotes", "q.jsonl",
                "--output-dir", str(self.folder / "b"),
            ])
        self.assertEqual(mixed, 2)
        with redirect_stderr(io.StringIO()):
            bad_corr = cli.main([
                "bubble-ablation", "--npz-cache", str(cache),
                "--max-corr", "1.5", "--output-dir", str(self.folder / "c"),
            ])
        self.assertEqual(bad_corr, 2)


if __name__ == "__main__":
    unittest.main()
