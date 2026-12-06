"""Stage 8 lean bubble benchmark: label resolution, selection and the CLI."""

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

from core.market_intelligence.private_gold_bubble_lean import (
    LEAN_REPORT_FILENAME,
    LEAN_REPORT_SCHEMA,
    LEAN_VARIANTS,
    resolve_feature_label_fa,
    run_bubble_lean_from_arrays,
    run_bubble_lean_from_npz,
    select_lean_variant_columns,
)


REPO_ROOT = Path(__file__).resolve().parents[1]
LOCAL_ROOT = REPO_ROOT / ".local"
LOCAL_ROOT.mkdir(parents=True, exist_ok=True)
SCRIPT_PATH = REPO_ROOT / "scripts" / "private_gold_research.py"
START = 1_800_000_000
BOOK_FAMILIES = (
    "BOOK_FLOW_AND_AGE",
    "BOOK_SPREADS",
    "BOOK_PRICE_DIGITS",
    "BOOK_SEQUENCES",
)
CONTROL_NAMES = ("bubble_level_bps", "bubble_vs_recent_center_bps")


def load_cli_module():
    spec = importlib.util.spec_from_file_location("private_gold_research_lean", SCRIPT_PATH)
    if spec is None or spec.loader is None:  # pragma: no cover - defensive
        raise AssertionError("CLI module could not be loaded")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _numbers(value: object) -> list[float]:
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


def _feature_names() -> tuple[str, ...]:
    quote = [f"herat_ret_{minutes}m_bps" for minutes in (5, 15, 30, 60, 120, 240, 1440)]
    quote += [f"xau_ret_{minutes}m_bps" for minutes in (5, 15, 60, 240)]
    quote += [f"usdt_ret_{minutes}m_bps" for minutes in (5, 15, 60)]
    quote += [
        "usdt_herat_spread_bps", "usdt_herat_spread_chg_60m_bps",
        "paxg_xau_spread_bps", "herat_tomorrow_today_carry_bps",
        "union_to_parity_bps", "herat_reference_is_today",
    ]
    events = [f"xauusd__quote_receipts_{minutes}m" for minutes in (5, 15, 60)]
    events += [f"herat_today__quote_delay_{minutes}m" for minutes in (5, 15)]
    calendar = [
        "weekday_closure", "intraday_minute_of_day", "day_of_year_sin",
        "is_saturday", "is_thursday", "is_tehran_open_session",
    ]
    books = [
        "paper_normal__tomorrow__buy__age_s",
        "paper_normal__tomorrow__buy__arrivals_5m",
        "paper_normal__tomorrow__buy__vs__paper_swim__today__sell__spread",
        "paper_swim__today__sell__then__paper_normal__tomorrow__buy_15m",
        "paper_normal__tomorrow__buy__digit_10000_3_15m",
    ]
    return (*CONTROL_NAMES, *quote, *events, *calendar, *books)


def _selection_frames(rows: int = 640, train_rows: int = 420):
    rng = np.random.default_rng(23)
    names = _feature_names()
    matrix = np.column_stack([rng.normal(size=rows) for _ in names])
    matrix[:, 0] *= 35.0
    matrix[:, 1] = matrix[:, 0] * -0.4 + rng.normal(0, 0.05, rows)
    classes = rng.integers(0, 6, size=rows)
    return names, matrix, classes, train_rows


class LeanLabelTests(unittest.TestCase):
    def test_labels_cover_control_quote_book_and_fallback(self) -> None:
        self.assertEqual(resolve_feature_label_fa("bubble_level_bps"), "سطح حباب آغاز")
        self.assertEqual(
            resolve_feature_label_fa("bubble_vs_recent_center_bps"),
            "فاصلهٔ حباب از مرکز اخیر",
        )
        quote = resolve_feature_label_fa("herat_ret_15m_bps")
        self.assertNotEqual(quote, "herat_ret_15m_bps")
        self.assertIn("هرات", quote)
        event = resolve_feature_label_fa("xauusd__quote_receipts_5m")
        self.assertNotEqual(event, "xauusd__quote_receipts_5m")
        book = resolve_feature_label_fa("paper_normal__tomorrow__buy__age_s")
        self.assertNotEqual(book, "paper_normal__tomorrow__buy__age_s")
        fallback = resolve_feature_label_fa("totally_unknown_feature_xyz")
        self.assertEqual(fallback, "totally_unknown_feature_xyz")
        self.assertTrue(fallback)


class LeanSelectionTests(unittest.TestCase):
    def test_every_variant_returns_columns_and_unknown_is_rejected(self) -> None:
        names, matrix, classes, train_rows = _selection_frames()
        train = matrix[:train_rows]
        train_classes = classes[:train_rows]
        for variant in LEAN_VARIANTS:
            columns = select_lean_variant_columns(
                train, train_classes, names, variant, threads=1
            )
            self.assertGreater(columns.size, 0, variant)
            self.assertTrue(np.all(np.diff(columns) > 0), variant)
            self.assertLess(int(columns.max()), len(names), variant)
        with self.assertRaises(ValueError):
            select_lean_variant_columns(train, train_classes, names, "not_a_variant")

    def test_lean_variants_never_select_book_families(self) -> None:
        from core.market_intelligence.private_gold_bubble_ablation import (
            classify_bubble_feature_family,
        )

        names, matrix, classes, train_rows = _selection_frames()
        train = matrix[:train_rows]
        train_classes = classes[:train_rows]
        for variant in (
            "controls_only", "quote_spreads_only", "quote_all", "quote_plus_calendar",
            "quote_all_plus_calendar", "lean_top_25", "lean_top_50", "lean_top_80",
        ):
            columns = select_lean_variant_columns(
                train, train_classes, names, variant, threads=1
            )
            families = {classify_bubble_feature_family(names[int(col)]) for col in columns}
            self.assertFalse(families & set(BOOK_FAMILIES), (variant, families))
        full = select_lean_variant_columns(
            train, train_classes, names, "full_all", threads=1
        )
        self.assertEqual(full.size, len(names))

    def test_selection_never_reads_calibration_or_holdout_rows(self) -> None:
        names, matrix, classes, train_rows = _selection_frames()
        train = matrix[:train_rows]
        train_classes = classes[:train_rows]
        rng = np.random.default_rng(97)
        perturbed = matrix.copy()
        perturbed[train_rows:] = rng.normal(size=(matrix.shape[0] - train_rows, matrix.shape[1]))
        for variant in LEAN_VARIANTS:
            first = select_lean_variant_columns(train, train_classes, names, variant, threads=1)
            second = select_lean_variant_columns(
                perturbed[:train_rows], train_classes, names, variant, threads=1
            )
            np.testing.assert_array_equal(first, second, err_msg=variant)

    def test_lean_top_25_caps_columns_and_protects_controls(self) -> None:
        names, matrix, classes, train_rows = _selection_frames()
        train = matrix[:train_rows]
        train_classes = classes[:train_rows]
        controls = {names.index(name) for name in CONTROL_NAMES}
        for variant, cap in (("lean_top_25", 25), ("lean_top_50", 50), ("lean_top_80", 80)):
            columns = select_lean_variant_columns(
                train, train_classes, names, variant, threads=1
            )
            self.assertLessEqual(int(columns.size), cap, variant)
            self.assertTrue(controls <= set(int(col) for col in columns), variant)
        small = select_lean_variant_columns(
            train, train_classes, names, "lean_top_25", threads=1
        )
        self.assertLessEqual(int(small.size), 25)



def _synthetic_study(rows: int = 600):
    rng = np.random.default_rng(7)
    origins = np.asarray([START + 300 * row for row in range(rows)], dtype=np.int64)
    names = _feature_names()
    signal = rng.normal(size=rows)
    levels = -20.0 + 6.0 * rng.normal(size=rows)
    target = np.where(signal > 0, 38.0, -6.0) + rng.normal(0, 0.9, rows)
    columns = [levels, levels * 0.4 + rng.normal(0, 0.2, rows), signal]
    columns.extend(rng.normal(size=rows) for _ in range(len(names) - 3))
    matrix = np.column_stack(columns)
    return origins, levels, matrix, names, target


class LeanEndToEndTests(unittest.TestCase):
    def setUp(self) -> None:
        self.folder = Path(tempfile.mkdtemp(prefix="v8-lean-", dir=str(LOCAL_ROOT)))
        self.addCleanup(shutil.rmtree, self.folder, ignore_errors=True)

    def _report(self) -> dict:
        origins, levels, matrix, names, target = _synthetic_study()
        return run_bubble_lean_from_arrays(
            origins, levels, matrix, names,
            {"15m": target}, {"15m": origins + 1_200},
            horizons=("15m",), threads=1, forward_start=int(origins[-60]),
        )

    def test_report_contains_every_lean_variant_and_paired_evidence(self) -> None:
        report = self._report()
        self.assertEqual(report["schema_version"], LEAN_REPORT_SCHEMA)
        self.assertEqual(report["market_inputs"], ["offers", "quotes"])
        self.assertEqual(report["feature_columns"], len(_feature_names()))
        self.assertEqual(list(report["variants_requested"]), list(LEAN_VARIANTS))
        block = report["horizons"]["15m"]
        self.assertEqual(block["status"], "EVIDENCE_ESTIMATED")
        self.assertGreater(block["holdout_rows"], 0)
        self.assertEqual(list(block["variants"]), list(LEAN_VARIANTS))
        for name, configuration in block["variants"].items():
            self.assertGreaterEqual(configuration["avg_columns_used"], 1.0, name)
            self.assertGreaterEqual(configuration["avg_direct_weight"], 0.0, name)
            self.assertLessEqual(configuration["avg_direct_weight"], 1.0, name)
            self.assertGreaterEqual(configuration["scores"]["direct_transition_brier"], 0.0)
            self.assertLessEqual(configuration["scores"]["direct_transition_brier"], 2.0)
            self.assertEqual(
                set(configuration["vs_past_state"]),
                {"direct_transition", "direct_sign", "shape_transition", "shape_interval"},
            )
            self.assertEqual(
                set(configuration["vs_controls_only"]), set(configuration["vs_past_state"])
            )
            self.assertEqual(
                set(configuration["vs_full_all"]), set(configuration["vs_past_state"])
            )
            self.assertIsNotNone(configuration["forward"])
            self.assertTrue(configuration["top_features"])
            for entry in configuration["top_features"]:
                self.assertEqual(
                    set(entry),
                    {
                        "feature", "label_fa", "family", "folds_selected",
                        "mean_gain_share", "mean_split_share",
                    },
                )
                self.assertTrue(entry["label_fa"])
        top_labels = [
            entry["label_fa"]
            for configuration in block["variants"].values()
            for entry in configuration["top_features"]
        ]
        self.assertTrue(any(
            any("\u0600" <= char <= "\u06ff" for char in label) for label in top_labels
        ))
        summary = block["summary"]
        self.assertEqual(set(summary["ranking"]), set(LEAN_VARIANTS))
        self.assertEqual(set(summary["ranking_gain"]), set(LEAN_VARIANTS))
        self.assertEqual(summary["best_variant"], summary["ranking"][0])
        self.assertNotIn(summary["best_lean_variant"], {"full_all", "controls_only"})
        self.assertIsNotNone(summary["best_lean_gain_vs_past_state"])
        self.assertIsNotNone(summary["best_lean_gain_vs_full_all"])
        numbers = _numbers(report)
        self.assertTrue(numbers)
        self.assertTrue(all(np.isfinite(value) for value in numbers))
        json.dumps(report, allow_nan=False)


    def test_event_brier_reports_the_paired_direct_shape_and_past_state(self) -> None:
        block = self._report()["horizons"]["15m"]
        for configuration in block["variants"].values():
            for events in configuration["event_brier"].values():
                self.assertEqual(set(events["brier"]), {"direct", "shape", "past_state"})
                self.assertGreaterEqual(events["rows"], 1)

    def test_npz_cache_reproduces_the_array_report(self) -> None:
        origins, levels, matrix, names, target = _synthetic_study(rows=520)
        cache = self.folder / "cache.npz"
        np.savez(
            cache, origins=origins, basis=levels, matrix=matrix,
            feature_names=np.asarray(names), target_15m=target,
            maturity_15m=origins + 1_200,
        )
        report = run_bubble_lean_from_npz(
            cache, horizons=("15m",), variants=("controls_only", "lean_top_25"),
            threads=1,
        )
        self.assertEqual(report["schema_version"], LEAN_REPORT_SCHEMA)
        block = report["horizons"]["15m"]
        self.assertEqual(set(block["variants"]), {"controls_only", "lean_top_25"})
        self.assertEqual(block["variants"]["controls_only"]["vs_full_all"], {})
        json.dumps(report, allow_nan=False)

    def test_cli_writes_the_lean_report_and_rejects_live_paths(self) -> None:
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
                "bubble-lean", "--npz-cache", str(cache), "--horizons", "15m",
                "--variants", "controls_only", "quote_spreads_only", "lean_top_25", "full_all",
                "--output-dir", str(output), "--threads", "1",
                "--forward-test-from", "2027-01-05T00:00:00Z",
            ])
        self.assertEqual(code, 0)
        report_path = output / LEAN_REPORT_FILENAME
        self.assertTrue(report_path.is_file())
        report = json.loads(report_path.read_text(encoding="utf-8"))
        self.assertEqual(report["schema_version"], LEAN_REPORT_SCHEMA)
        self.assertEqual(report["max_corr"], 0.95)
        forward = report["horizons"]["15m"]["variants"]["controls_only"]["forward"]
        self.assertIsNotNone(forward)
        self.assertEqual(forward["start_epoch"], 1_799_107_200)
        self.assertGreater(forward["rows"], 0)
        summary = json.loads(stdout.getvalue())
        self.assertEqual(summary["report"], LEAN_REPORT_FILENAME)
        self.assertIn("15m", summary["horizons"])

        with redirect_stderr(io.StringIO()):
            rejected = cli.main([
                "bubble-lean", "--npz-cache", str(cache), "--horizons", "15m",
                "--variants", "controls_only", "--output-dir", str(self.folder / "live-out"),
            ])
        self.assertEqual(rejected, 2)


if __name__ == "__main__":
    unittest.main()

