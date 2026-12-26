"""Workstream E1: pure-stdlib 4-panel V3.3 chart series tests."""

from __future__ import annotations

import ast
from datetime import datetime, timedelta, timezone
from email.message import Message
import gzip
from http import HTTPStatus
import io
import json
import math
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
APP_DIR = REPO_ROOT / "apps" / "coin_rate_estimator"
SYSTEM_SITE_PACKAGES = "/usr/lib/python3/dist-packages"

from core.market_intelligence.v33_brain import chart_series  # noqa: E402
from core.market_intelligence.v33_brain import dashboard_reader as reader  # noqa: E402

ANCHOR = int(datetime(2026, 12, 19, 12, 0, tzinfo=timezone.utc).timestamp())
ORIGINS = [ANCHOR - 7200, ANCHOR - 5400, ANCHOR - 3600, ANCHOR]
HORIZONS = (30, 60, 120, 240)
BUBBLE_SPOT = 108_900_000.0
BUBBLE_PARITY = 109_500_000.0
BUBBLE_TOMAN = BUBBLE_SPOT - BUBBLE_PARITY
BUBBLE_BPS = 10000.0 * math.log(BUBBLE_SPOT / BUBBLE_PARITY)


def _create_master_db(path: Path) -> None:
    connection = sqlite3.connect(str(path))
    try:
        connection.executescript(
            """
            CREATE TABLE master_decision_grid (
                origin_epoch INTEGER PRIMARY KEY,
                tehran_dt TEXT,
                xau_is_weekend_closed INTEGER,
                spot_abshodeh_toman REAL
            );
            CREATE TABLE master_brain_signals (
                origin_epoch INTEGER NOT NULL,
                spot_abshodeh_toman REAL,
                horizon_min INTEGER NOT NULL,
                model_name TEXT NOT NULL,
                direction TEXT,
                pred_return_log_bps REAL,
                pred_price_toman REAL,
                pred_delta_toman REAL,
                q10_log_bps REAL,
                q90_log_bps REAL,
                p10_toman REAL,
                p50_toman REAL,
                p90_toman REAL,
                confidence REAL,
                xau_is_weekend_closed INTEGER
            );
            CREATE TABLE master_directional_signals (
                origin_epoch INTEGER NOT NULL,
                horizon_min INTEGER NOT NULL,
                model_name TEXT NOT NULL,
                direction TEXT,
                confidence REAL,
                prob_up REAL,
                prob_down REAL,
                prob_range REAL
            );
            CREATE TABLE master_settled_outcomes (
                origin_epoch INTEGER NOT NULL,
                horizon_min INTEGER NOT NULL,
                target_epoch INTEGER,
                origin_price_toman REAL,
                target_price_toman REAL,
                actual_price_log_bps REAL,
                actual_price_delta_toman REAL,
                is_price_valid INTEGER
            );
            """
        )
        for index, origin in enumerate(ORIGINS):
            spot = 109_000_000.0 + index * 50_000.0
            connection.execute(
                "INSERT INTO master_decision_grid VALUES (?, ?, ?, ?)",
                (origin, "2026-12-19 15:30:00", 1, spot),
            )
        for index, origin in enumerate(ORIGINS):
            spot = 109_000_000.0 + index * 50_000.0
            horizons = HORIZONS if origin == ANCHOR else (60,)
            for horizon in horizons:
                bps = 5.0 + index if horizon == 60 else float(horizon) / 30.0
                pred_price = spot * math.exp(bps / 10000.0)
                connection.execute(
                    "INSERT INTO master_brain_signals VALUES "
                    "(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        origin,
                        spot,
                        horizon,
                        "M2_Causal_Cov_Identity",
                        "FLAT",
                        bps,
                        pred_price,
                        pred_price - spot,
                        bps - 20.0,
                        bps + 25.0,
                        spot * math.exp((bps - 20.0) / 10000.0),
                        pred_price,
                        spot * math.exp((bps + 25.0) / 10000.0),
                        0.2 + index * 0.05,
                        1,
                    ),
                )
                direction = "UP" if index % 2 == 0 else ("DOWN" if index == 1 else "ABSTAIN")
                connection.execute(
                    "INSERT INTO master_directional_signals VALUES "
                    "(?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        origin,
                        horizon,
                        "MASTER_C4_C8_SELECTIVE",
                        direction,
                        0.8 if direction != "ABSTAIN" else 0.5,
                        0.5,
                        0.3,
                        0.2,
                    ),
                )
        connection.execute(
            "INSERT INTO master_settled_outcomes VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                ORIGINS[0],
                60,
                ORIGINS[0] + 3600,
                109_000_000.0,
                109_100_000.0,
                10000.0 * math.log(109_100_000.0 / 109_000_000.0),
                100_000.0,
                1,
            ),
        )
        connection.commit()
    finally:
        connection.close()


def _insert_desk_rows(
    connection: sqlite3.Connection,
    *,
    spot_column: str,
    delta_column: str,
    preferred_model: str,
    spot_base: float,
    delta_scale: float,
) -> None:
    for index, origin in enumerate(ORIGINS):
        spot = spot_base + index * delta_scale
        horizons = HORIZONS if origin == ANCHOR else (60,)
        for horizon in horizons:
            rows = []
            if index in (0, 2, 3):
                rows.append((preferred_model, "UP", 8.0 + index))
            if index in (0, 1):
                rows.append(("B0_Pure_Numeric", "DOWN", -9.0 - index))
            for model_name, direction, bps in rows:
                delta = spot * math.expm1(bps / 10000.0)
                connection.execute(
                    f"INSERT INTO desk_brain_signals "
                    f"(origin_epoch, {spot_column}, horizon_min, model_name, "
                    f"direction, pred_return_bps, {delta_column}, q10_bps, "
                    "q90_bps, confidence) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        origin,
                        spot,
                        horizon,
                        model_name,
                        direction,
                        bps,
                        delta,
                        bps - 20.0,
                        bps + 30.0,
                        0.75 if model_name == preferred_model else 1.0,
                    ),
                )


def _create_herat_db(path: Path) -> None:
    connection = sqlite3.connect(str(path))
    try:
        connection.executescript(
            """
            CREATE TABLE decision_grid (
                origin_epoch INTEGER PRIMARY KEY,
                tehran_dt TEXT,
                spot_price_toman REAL
            );
            CREATE TABLE desk_brain_signals (
                origin_epoch INTEGER NOT NULL,
                spot_price_toman REAL,
                horizon_min INTEGER NOT NULL,
                model_name TEXT NOT NULL,
                direction TEXT,
                pred_return_bps REAL,
                pred_delta_toman REAL,
                q10_bps REAL,
                q50_bps REAL,
                q90_bps REAL,
                sigma_bps REAL,
                confidence REAL
            );
            CREATE TABLE settled_outcomes (
                origin_epoch INTEGER NOT NULL,
                horizon_min INTEGER NOT NULL,
                target_epoch INTEGER,
                origin_price_toman REAL,
                target_price_toman REAL,
                actual_delta_toman REAL,
                actual_return_bps REAL,
                is_valid INTEGER
            );
            """
        )
        for index, origin in enumerate(ORIGINS):
            connection.execute(
                "INSERT INTO decision_grid VALUES (?, ?, ?)",
                (origin, "2026-12-19 15:30:00", 285_200.0 + index * 30.0),
            )
        _insert_desk_rows(
            connection,
            spot_column="spot_price_toman",
            delta_column="pred_delta_toman",
            preferred_model="HERAT_DESK_BRAIN_B0",
            spot_base=285_200.0,
            delta_scale=30.0,
        )
        connection.execute(
            "INSERT INTO settled_outcomes VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                ORIGINS[0],
                60,
                ORIGINS[0] + 3600,
                285_200.0,
                286_500.0,
                1_300.0,
                10000.0 * math.log(286_500.0 / 285_200.0),
                1,
            ),
        )
        connection.commit()
    finally:
        connection.close()


def _create_xau_db(path: Path) -> None:
    connection = sqlite3.connect(str(path))
    try:
        connection.executescript(
            """
            CREATE TABLE decision_grid (
                origin_epoch INTEGER PRIMARY KEY,
                utc_dt TEXT,
                clock_regime TEXT,
                spot_price_usd REAL
            );
            CREATE TABLE desk_brain_signals (
                origin_epoch INTEGER NOT NULL,
                spot_price_usd REAL,
                horizon_min INTEGER NOT NULL,
                model_name TEXT NOT NULL,
                direction TEXT,
                pred_return_bps REAL,
                pred_delta_usd REAL,
                q10_bps REAL,
                q90_bps REAL,
                confidence REAL
            );
            CREATE TABLE settled_outcomes (
                origin_epoch INTEGER NOT NULL,
                horizon_min INTEGER NOT NULL,
                target_epoch INTEGER,
                origin_price_usd REAL,
                target_price_usd REAL,
                actual_return_bps REAL,
                actual_delta_usd REAL,
                is_valid INTEGER
            );
            """
        )
        for index, origin in enumerate(ORIGINS):
            connection.execute(
                "INSERT INTO decision_grid VALUES (?, ?, ?, ?)",
                (origin, "2026-12-19 12:00:00", "WEEKEND_CLOSED", 3678.0 + index * 0.5),
            )
        _insert_desk_rows(
            connection,
            spot_column="spot_price_usd",
            delta_column="pred_delta_usd",
            preferred_model="XAU_DESK_BRAIN_B0",
            spot_base=3678.0,
            delta_scale=0.5,
        )
        connection.execute(
            "INSERT INTO settled_outcomes VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                ORIGINS[0],
                60,
                ORIGINS[0] + 3600,
                3678.0,
                3685.0,
                7.0,
                10000.0 * math.log(3685.0 / 3678.0),
                1,
            ),
        )
        connection.commit()
    finally:
        connection.close()


def _create_abshodeh_db(path: Path) -> None:
    connection = sqlite3.connect(str(path))
    try:
        connection.executescript(
            """
            CREATE TABLE decision_grid (
                origin_epoch INTEGER PRIMARY KEY,
                spot_price_toman REAL,
                parity_toman REAL,
                bubble_toman REAL,
                bubble_level_bps REAL,
                parity_valid INTEGER
            );
            CREATE TABLE desk_brain_signals (
                origin_epoch INTEGER NOT NULL,
                spot_price_toman REAL,
                horizon_min INTEGER NOT NULL,
                model_name TEXT NOT NULL,
                direction TEXT,
                pred_return_bps REAL,
                pred_delta_toman REAL,
                q10_bps REAL,
                q90_bps REAL,
                confidence REAL
            );
            CREATE TABLE settled_outcomes (
                origin_epoch INTEGER NOT NULL,
                horizon_min INTEGER NOT NULL,
                target_epoch INTEGER,
                origin_bubble_bps REAL,
                target_bubble_bps REAL,
                actual_bubble_delta_bps REAL,
                actual_bubble_delta_toman REAL,
                is_bubble_valid INTEGER
            );
            """
        )
        for index, origin in enumerate(ORIGINS):
            swap_bubble = BUBBLE_TOMAN + index * 10_000.0
            swap_spot = BUBBLE_PARITY + swap_bubble
            connection.execute(
                "INSERT INTO decision_grid VALUES (?, ?, ?, ?, ?, ?)",
                (
                    origin,
                    swap_spot,
                    BUBBLE_PARITY,
                    swap_bubble,
                    BUBBLE_BPS + index * 0.9,
                    1,
                ),
            )
        _insert_desk_rows(
            connection,
            spot_column="spot_price_toman",
            delta_column="pred_delta_toman",
            preferred_model="ABSHODEH_DESK_BRAIN_B0",
            spot_base=BUBBLE_SPOT,
            delta_scale=25_000.0,
        )
        connection.execute(
            "INSERT INTO settled_outcomes VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                ORIGINS[0],
                60,
                ORIGINS[0] + 3600,
                BUBBLE_BPS,
                BUBBLE_BPS + 20.0,
                20.0,
                218_000.0,
                1,
            ),
        )
        connection.commit()
    finally:
        connection.close()


def _create_ohlcv_db(path: Path) -> None:
    connection = sqlite3.connect(str(path))
    try:
        connection.executescript(
            """
            CREATE TABLE minute_bars (
                series_code TEXT NOT NULL,
                bar_epoch INTEGER NOT NULL,
                close REAL NOT NULL,
                PRIMARY KEY (series_code, bar_epoch)
            );
            """
        )
        rows = []
        start = ANCHOR - 7200
        for bar_epoch in range(start, ANCHOR + 1, 60):
            step = (bar_epoch - start) // 60
            rows.append(
                (
                    "ABSHODEH_PAPER_TOMORROW",
                    bar_epoch,
                    BUBBLE_SPOT + (step % 7) * 1_000.0,
                )
            )
            rows.append(
                (
                    "HERAT_PAPER_TOMORROW",
                    bar_epoch,
                    285_200.0 + (step % 5) * 10.0,
                )
            )
            rows.append(
                (
                    "XAUUSD",
                    bar_epoch,
                    3678.0 + (step % 3) * 0.1,
                )
            )
        connection.executemany(
            "INSERT INTO minute_bars VALUES (?, ?, ?)", rows
        )
        connection.commit()
    finally:
        connection.close()


def _snapshot_fixture() -> dict:
    master_horizons = {}
    for horizon in HORIZONS:
        bps = float(horizon) / 20.0
        p50 = 110_000_000.0 + horizon * 1_000.0
        master_horizons[f"{horizon}m"] = {
            "origin_epoch": ANCHOR,
            "pred_price_toman": p50,
            "p50_toman": p50,
            "p10_toman": p50 - 100_000.0,
            "p90_toman": p50 + 100_000.0,
            "pred_return_log_bps": bps,
            "direction": "UP" if horizon == 60 else "ABSTAIN",
            "confidence": 0.77,
            "abstain_reason": None if horizon == 60 else "LOW_CONFIDENCE",
            "c4_c8": {
                "direction": "UP" if horizon == 60 else "ABSTAIN",
                "confidence": 0.66,
                "abstain_reason": None if horizon == 60 else "LOW_CONFIDENCE",
            },
        }
    desks = {}
    for desk_key, spot in (
        ("HERAT", 286_000.0),
        ("XAU", 3690.0),
        ("ABSHODEH", BUBBLE_SPOT),
    ):
        verdict = {}
        for horizon in HORIZONS:
            bps = float(horizon) / 10.0
            verdict[str(horizon)] = {
                "origin_epoch": ANCHOR,
                "horizon_min": horizon,
                "direction": "UP",
                "pred_bps": bps,
                "pred_return_bps": bps,
                "pred_delta": spot * math.expm1(bps / 10000.0),
                "q10_bps": bps - 15.0,
                "q90_bps": bps + 15.0,
                "confidence": 0.81,
            }
        desks[desk_key] = {
            "desk_key": desk_key,
            "spot_price": spot,
            "is_weekend_closed": desk_key == "XAU",
            "desk_head": {"verdict": verdict},
            "pods": {},
        }
    return {
        "schema_version": "v33_master_latest/v1",
        "generated_at_utc": datetime.now(timezone.utc)
        .replace(microsecond=0)
        .isoformat(),
        "origin_epoch": ANCHOR,
        "fresh": True,
        "abshodeh_spot_toman": BUBBLE_SPOT,
        "herat_spot_toman": 286_000.0,
        "xau_spot_usd": 3690.0,
        "xau_is_weekend_closed": True,
        "current_bubble_toman": BUBBLE_TOMAN,
        "current_bubble_bps": BUBBLE_BPS,
        "parity_toman": BUBBLE_PARITY,
        "master_horizons": master_horizons,
        "desks": desks,
        "scorecard": {},
    }


class _FixtureCase(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(
            tempfile.mkdtemp(prefix="v33-quad-charts-", dir=str(REPO_ROOT))
        )
        self.addCleanup(shutil.rmtree, self.root, True)
        self.master_db = self.root / "master_v33_brain.sqlite3"
        self.herat_db = self.root / "herat_v33_desk.sqlite3"
        self.xau_db = self.root / "xau_v33_desk.sqlite3"
        self.absh_db = self.root / "abshodeh_v33_desk.sqlite3"
        self.ohlcv_db = self.root / "herat-abshodeh-ohlcv.sqlite3"
        self.latest_json = self.root / "missing-v33.json"
        _create_master_db(self.master_db)
        _create_herat_db(self.herat_db)
        _create_xau_db(self.xau_db)
        _create_abshodeh_db(self.absh_db)
        _create_ohlcv_db(self.ohlcv_db)

    def kwargs(self, **overrides) -> dict:
        base = {
            "latest_json_path": self.latest_json,
            "master_db_path": self.master_db,
            "herat_db_path": self.herat_db,
            "xau_db_path": self.xau_db,
            "abshodeh_db_path": self.absh_db,
            "ohlcv_db_path": self.ohlcv_db,
        }
        base.update(overrides)
        return base


class PureStdlibIsolationTests(unittest.TestCase):
    def test_chart_series_and_reader_import_no_heavy_libraries(self) -> None:
        code = (
            "import sys;"
            f"sys.path.insert(0, {str(REPO_ROOT)!r});"
            "import core.market_intelligence.v33_brain.chart_series as cs;"
            "import core.market_intelligence.v33_brain.dashboard_reader as dr;"
            "bad=[n for n in ('numpy','pandas','torch','lightgbm','scipy') "
            "if n in sys.modules];"
            "assert not bad, bad;"
            "assert callable(cs.build_v33_quad_charts_payload);"
            "assert callable(dr.build_v33_bubble_shadow_json);"
            "print('STDLIB_OK')"
        )
        env = os.environ.copy()
        parts = [p for p in env.get("PYTHONPATH", "").split(os.pathsep) if p]
        if SYSTEM_SITE_PACKAGES not in parts and Path(SYSTEM_SITE_PACKAGES).is_dir():
            parts.append(SYSTEM_SITE_PACKAGES)
        env["PYTHONPATH"] = os.pathsep.join(parts)
        completed = subprocess.run(
            [sys.executable, "-B", "-c", code],
            cwd=str(REPO_ROOT),
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertIn("STDLIB_OK", completed.stdout)

    def test_chart_series_source_is_standard_library_only(self) -> None:
        source = Path(chart_series.__file__).read_text(encoding="utf-8")
        roots: set[str] = set()
        for node in ast.walk(ast.parse(source)):
            if isinstance(node, ast.Import):
                roots.update(alias.name.split(".")[0] for alias in node.names)
            elif isinstance(node, ast.ImportFrom):
                if node.level == 0 and node.module:
                    roots.add(node.module.split(".")[0])
        external = sorted(
            root
            for root in roots
            if root not in sys.stdlib_module_names and root != "core"
        )
        self.assertEqual(external, [])


def _iter_numbers(value):
    if isinstance(value, bool) or value is None:
        return
    if isinstance(value, (int, float)):
        yield float(value)
    elif isinstance(value, dict):
        for item in value.values():
            yield from _iter_numbers(item)
    elif isinstance(value, (list, tuple)):
        for item in value:
            yield from _iter_numbers(item)


class QuadChartsPanelTests(_FixtureCase):
    def _payload(self, **overrides) -> dict:
        return chart_series.build_v33_quad_charts_payload(**self.kwargs(**overrides))

    def test_all_four_panels_have_sorted_series_and_aligned_target_epochs(self) -> None:
        before = {
            path: (path.stat().st_size, path.stat().st_mtime_ns)
            for path in (
                self.master_db,
                self.herat_db,
                self.xau_db,
                self.absh_db,
                self.ohlcv_db,
            )
        }
        payload = self._payload()
        after = {
            path: (path.stat().st_size, path.stat().st_mtime_ns)
            for path in before
        }
        self.assertEqual(before, after)
        self.assertEqual(payload["schema_version"], "v33_quad_charts/v1")
        self.assertEqual(
            list(payload["panels"]),
            ["herat_usd", "xau_ounce", "abshodeh_bubble", "master_price"],
        )
        self.assertEqual(
            payload["selected"],
            {"horizon": "60m", "horizon_min": 60, "hours": 48, "bubble_unit": "toman"},
        )
        self.assertEqual(
            payload["shared_time_range"],
            {
                "min_epoch": ANCHOR - 48 * 3600,
                "now_epoch": ANCHOR,
                "max_epoch": ANCHOR + 14400,
            },
        )
        for key, panel in payload["panels"].items():
            self.assertEqual(panel["key"], key)
            self.assertTrue(panel["title_fa"])
            self.assertTrue(panel["subtitle_fa"])
            self.assertEqual(panel["is_pure_bubble"], key == "abshodeh_bubble")
            if key == "abshodeh_bubble":
                self.assertEqual(panel["zero_line"], 0.0)
                self.assertEqual(panel["unit"], "تومان")
            else:
                self.assertIsNone(panel["zero_line"])
            actual = panel["actual_series"]
            self.assertTrue(actual, key)
            self.assertEqual(
                [point["t"] for point in actual],
                sorted(point["t"] for point in actual),
            )
            for point in actual:
                self.assertIn("t", point)
                self.assertIn("v", point)
                self.assertIn("tehran", point)
                if key == "abshodeh_bubble":
                    self.assertIn("v_toman", point)
                    self.assertIn("v_bps", point)


    def test_history_forward_forecast_and_metrics_contract(self) -> None:
        payload = self._payload()
        for key, panel in payload["panels"].items():
            history = panel["predicted_history"]
            self.assertTrue(history, key)
            self.assertEqual(
                [point["t"] for point in history],
                sorted(point["t"] for point in history),
            )
            for point in history:
                for field in (
                    "origin_t",
                    "t",
                    "pred",
                    "q10",
                    "q90",
                    "pred_bps",
                    "dir",
                    "conf",
                    "abstain_reason",
                    "actual_at_target",
                    "err",
                    "err_bps",
                    "is_settled",
                ):
                    self.assertIn(field, point)
                self.assertEqual(point["t"], point["origin_t"] + 60 * 60)
                self.assertIn(point["dir"], ("UP", "DOWN", "ABSTAIN"))
            forecast = panel["forward_forecast"]
            self.assertEqual(
                [point["h_min"] for point in forecast], [30, 60, 120, 240]
            )
            for point in forecast:
                for field in (
                    "h_min",
                    "h_label",
                    "origin_t",
                    "t",
                    "pred",
                    "q10",
                    "q90",
                    "pred_bps",
                    "dir",
                    "conf",
                    "abstain_reason",
                ):
                    self.assertIn(field, point)
                self.assertEqual(point["origin_t"], ANCHOR)
                self.assertEqual(point["t"], ANCHOR + point["h_min"] * 60)
            metrics = panel["metrics"]
            for field in (
                "latest_actual",
                "latest_pred",
                "latest_pred_bps",
                "latest_dir",
                "latest_conf",
                "mae_unit",
                "mae_bps",
                "dir_hit_rate",
                "n_settled_window",
                "is_weekend_closed",
            ):
                self.assertIn(field, metrics)
            self.assertGreaterEqual(metrics["n_settled_window"], 1, key)
        json.dumps(payload, allow_nan=False)

    def test_fallback_model_deduplication_prefers_desk_brain(self) -> None:
        payload = self._payload()
        for key in ("herat_usd", "xau_ounce", "abshodeh_bubble"):
            history = payload["panels"][key]["predicted_history"]
            origins = [point["origin_t"] for point in history]
            self.assertEqual(len(origins), len(set(origins)), key)
            self.assertEqual(set(origins), set(ORIGINS), key)
        herat_by_origin = {
            point["origin_t"]: point
            for point in payload["panels"]["herat_usd"]["predicted_history"]
        }
        self.assertEqual(herat_by_origin[ORIGINS[0]]["dir"], "UP")
        self.assertAlmostEqual(herat_by_origin[ORIGINS[0]]["conf"], 0.75)
        self.assertEqual(herat_by_origin[ORIGINS[1]]["dir"], "DOWN")
        self.assertAlmostEqual(herat_by_origin[ORIGINS[1]]["conf"], 1.0)

    def test_xau_weekend_bands_and_closed_metric(self) -> None:
        payload = self._payload()
        xau = payload["panels"]["xau_ounce"]
        bands = xau["weekend_bands"]
        self.assertTrue(bands)
        for band in bands:
            self.assertLess(band["start_epoch"], band["end_epoch"])
            self.assertEqual(band["label_fa"], "تعطیل آخر هفته")
        self.assertTrue(
            any(
                band["start_epoch"] <= ANCHOR <= band["end_epoch"]
                for band in bands
            )
        )
        self.assertTrue(xau["metrics"]["is_weekend_closed"])
        for key in ("master_price", "herat_usd", "abshodeh_bubble"):
            self.assertEqual(payload["panels"][key]["weekend_bands"], [])
            self.assertFalse(payload["panels"][key]["metrics"]["is_weekend_closed"])


    def test_strict_pure_bubble_invariants_both_units(self) -> None:
        toman = self._payload(bubble_unit="toman")
        bps = self._payload(bubble_unit="bps")
        panel_toman = toman["panels"]["abshodeh_bubble"]
        panel_bps = bps["panels"]["abshodeh_bubble"]
        self.assertEqual(panel_toman["unit"], "تومان")
        self.assertEqual(panel_bps["unit"], "bps")
        self.assertEqual(toman["selected"]["bubble_unit"], "toman")
        self.assertEqual(bps["selected"]["bubble_unit"], "bps")
        for panel in (panel_toman, panel_bps):
            for number in _iter_numbers(panel):
                self.assertFalse(
                    50_000_000.0 <= abs(number) <= 200_000_000.0,
                    f"Abshodeh spot price leaked into Panel 4: {number}",
                )
        for point in panel_toman["actual_series"]:
            self.assertLess(abs(point["v_toman"]), 10_000_000.0)
            self.assertLess(abs(point["v_bps"]), 2_000.0)
            self.assertEqual(point["v"], point["v_toman"])
        for point_t, point_b in zip(
            panel_toman["actual_series"], panel_bps["actual_series"]
        ):
            self.assertEqual(point_b["t"], point_t["t"])
            self.assertEqual(point_b["v_toman"], point_t["v_toman"])
            self.assertEqual(point_b["v_bps"], point_t["v_bps"])
            self.assertEqual(point_b["v"], point_t["v_bps"])
        for point in panel_toman["predicted_history"]:
            for field in (
                "pred_toman",
                "pred_bps_level",
                "pred_delta_toman",
                "pred_delta_bps",
                "actual_toman",
                "actual_bps",
            ):
                self.assertIn(field, point)
            self.assertLess(abs(point["pred_toman"]), 10_000_000.0)
            self.assertLess(abs(point["pred_bps_level"]), 2_000.0)
            self.assertEqual(point["pred"], point["pred_toman"])
            if point["actual_toman"] is not None:
                self.assertLess(abs(point["actual_toman"]), 10_000_000.0)
            if point["actual_bps"] is not None:
                self.assertLess(abs(point["actual_bps"]), 2_000.0)
            for bound in ("q10", "q90"):
                if point[bound] is not None:
                    self.assertLess(abs(point[bound]), 10_000_000.0)
        for point in panel_bps["predicted_history"]:
            self.assertEqual(point["pred"], point["pred_bps_level"])
            for bound in ("pred", "q10", "q90"):
                if point[bound] is not None:
                    self.assertLess(abs(point[bound]), 2_000.0)
            if point["actual_bps"] is not None:
                self.assertLess(abs(point["actual_bps"]), 2_000.0)
        for point in panel_toman["forward_forecast"]:
            for field in ("pred", "q10", "q90"):
                if point[field] is not None:
                    self.assertLess(abs(point[field]), 10_000_000.0)
        for point in panel_bps["forward_forecast"]:
            for field in ("pred", "q10", "q90"):
                if point[field] is not None:
                    self.assertLess(abs(point[field]), 2_000.0)
        settled = [
            point
            for point in panel_toman["predicted_history"]
            if point["is_settled"]
        ]
        self.assertTrue(settled)
        self.assertTrue(
            any(point["actual_at_target"] is not None for point in settled)
        )

    def test_decimation_long_window_and_payload_cache_invalidation(self) -> None:
        pts = [{"t": idx, "v": float(idx)} for idx in range(1200)]
        sampled = chart_series._decimate_series(pts, 480)
        self.assertEqual(len(sampled), 480)
        self.assertEqual(sampled[0]["t"], 0)
        self.assertEqual(sampled[-1]["t"], 1199)
        self.assertEqual([p["t"] for p in sampled], sorted(p["t"] for p in sampled))
        short = pts[:100]
        self.assertIs(chart_series._decimate_series(short, 480), short)

        kwargs = self.kwargs(horizon="60m", hours=168, bubble_unit="toman")
        first = chart_series.build_v33_quad_charts_payload(**kwargs)
        second = chart_series.build_v33_quad_charts_payload(**kwargs)
        self.assertIs(first, second)

        json_path = Path(kwargs["latest_json_path"])
        json_path.write_text(json.dumps(_snapshot_fixture()), encoding="utf-8")
        third = chart_series.build_v33_quad_charts_payload(**kwargs)
        self.assertIsNot(first, third)
        json.dumps(third, allow_nan=False)

    def test_clamping_is_applied_to_all_selected_inputs(self) -> None:
        payload = self._payload(horizon="999m", hours=1, bubble_unit="invalid")
        self.assertEqual(
            payload["selected"],
            {"horizon": "60m", "horizon_min": 60, "hours": 6, "bubble_unit": "toman"},
        )
        self.assertEqual(
            payload["shared_time_range"]["min_epoch"], ANCHOR - 6 * 3600
        )
        payload = self._payload(horizon="120m", hours=999, bubble_unit="bps")
        self.assertEqual(
            payload["selected"],
            {"horizon": "120m", "horizon_min": 120, "hours": 168, "bubble_unit": "bps"},
        )
        for panel in payload["panels"].values():
            for point in panel["predicted_history"]:
                self.assertEqual(point["t"], point["origin_t"] + 120 * 60)
        self.assertEqual(
            chart_series.build_v33_quad_charts_payload(
                horizon="30m", bubble_unit="BPS"
            )["selected"]["horizon_min"],
            30,
        )


    def test_fresh_snapshot_takes_forecast_precedence_and_stays_pure(self) -> None:
        snapshot = _snapshot_fixture()
        payload = self._payload(snapshot=snapshot)
        master = payload["panels"]["master_price"]["forward_forecast"]
        self.assertEqual(len(master), 4)
        self.assertEqual(master[1]["pred"], 110_060_000.0)
        self.assertEqual(master[1]["dir"], "UP")
        self.assertEqual(master[0]["dir"], "ABSTAIN")
        self.assertEqual(master[0]["abstain_reason"], "LOW_CONFIDENCE")
        herat = payload["panels"]["herat_usd"]["forward_forecast"]
        self.assertAlmostEqual(
            herat[1]["pred"], 286_000.0 * math.exp(6.0 / 10000.0), places=4
        )
        bubble = payload["panels"]["abshodeh_bubble"]
        origin_bubble_at_anchor = BUBBLE_TOMAN + 3 * 10_000.0
        for point in bubble["forward_forecast"]:
            expected_delta = BUBBLE_SPOT * math.expm1(
                float(point["h_min"]) / 10.0 / 10000.0
            )
            self.assertAlmostEqual(
                point["pred"], origin_bubble_at_anchor + expected_delta, places=3
            )
            for number in _iter_numbers(point):
                self.assertFalse(
                    50_000_000.0 <= abs(number) <= 200_000_000.0,
                    f"Abshodeh spot price leaked into snapshot forecast: {number}",
                )


class FailOpenAndEmbeddingTests(_FixtureCase):
    def test_missing_and_corrupt_inputs_fail_open(self) -> None:
        corrupt_json = self.root / "corrupt.json"
        corrupt_json.write_text("{not-json", encoding="utf-8")
        corrupt_db = self.root / "corrupt.sqlite3"
        corrupt_db.write_bytes(b"this is not a sqlite database")
        payload = chart_series.build_v33_quad_charts_payload(
            latest_json_path=corrupt_json,
            master_db_path=corrupt_db,
            herat_db_path=corrupt_db,
            xau_db_path=self.root / "missing-herat.sqlite3",
            abshodeh_db_path=corrupt_db,
            ohlcv_db_path=self.root / "missing-ohlcv.sqlite3",
        )
        self.assertTrue(payload["available"])
        self.assertEqual(
            list(payload["panels"]),
            ["herat_usd", "xau_ounce", "abshodeh_bubble", "master_price"],
        )
        for panel in payload["panels"].values():
            self.assertEqual(panel["actual_series"], [])
            self.assertEqual(panel["predicted_history"], [])
            self.assertEqual(panel["forward_forecast"], [])
            self.assertIsNone(panel["metrics"]["latest_actual"])
            self.assertEqual(panel["metrics"]["n_settled_window"], 0)
        json.dumps(payload, allow_nan=False)

    def test_dashboard_reader_embeds_v33_quad_charts(self) -> None:
        kwargs = self.kwargs(
            horizon="30m", hours=12, bubble_unit="bps"
        )
        bubble_payload = reader.build_v33_bubble_shadow_json(
            None,
            latest_json_path=kwargs["latest_json_path"],
            master_db_path=kwargs["master_db_path"],
            herat_db_path=kwargs["herat_db_path"],
            xau_db_path=kwargs["xau_db_path"],
            abshodeh_db_path=kwargs["abshodeh_db_path"],
            ohlcv_db_path=kwargs["ohlcv_db_path"],
            horizon="30m",
            hours=12,
            bubble_unit="bps",
        )
        charts = bubble_payload["v33_quad_charts"]
        self.assertEqual(
            charts["selected"],
            {"horizon": "30m", "horizon_min": 30, "hours": 12, "bubble_unit": "bps"},
        )
        self.assertEqual(
            list(charts["panels"]),
            ["herat_usd", "xau_ounce", "abshodeh_bubble", "master_price"],
        )
        self.assertEqual(charts["panels"]["abshodeh_bubble"]["unit"], "bps")
        for number in _iter_numbers(charts["panels"]["abshodeh_bubble"]):
            self.assertFalse(50_000_000.0 <= abs(number) <= 200_000_000.0)
        # Existing caller style (snapshot only) remains intact.
        fallback_payload = reader.build_v33_bubble_shadow_json({"available": False})
        self.assertFalse(fallback_payload["available"])
        self.assertIn("v33_quad_charts", fallback_payload)

        pod_payload = reader.build_v33_pod_scenarios_json(
            _snapshot_fixture(),
            home_url="/estimate/bubble-shadow",
            latest_json_path=kwargs["latest_json_path"],
            master_db_path=kwargs["master_db_path"],
            herat_db_path=kwargs["herat_db_path"],
            xau_db_path=kwargs["xau_db_path"],
            abshodeh_db_path=kwargs["abshodeh_db_path"],
            ohlcv_db_path=kwargs["ohlcv_db_path"],
            bubble_unit="toman",
        )
        self.assertEqual(
            pod_payload["v33_quad_charts"]["selected"]["bubble_unit"], "toman"
        )
        self.assertIn("v33_quad_charts", pod_payload)
        self.assertEqual(pod_payload["home_url"], "/estimate/bubble-shadow")
        json.dumps(pod_payload, allow_nan=False)

class QuadChartsUiRenderingTests(unittest.TestCase):
    CANVAS_IDS = (
        "v33-chart-herat",
        "v33-chart-xau",
        "v33-chart-abshodeh-bubble",
        "v33-chart-master",
    )

    def test_exports_and_section_markup(self) -> None:
        for name in (
            "V33_QUAD_CHARTS_CSS",
            "V33_QUAD_CHARTS_JS",
            "render_v33_quad_charts_section",
        ):
            self.assertIn(name, reader.__all__)
        section = reader.render_v33_quad_charts_section()
        self.assertIsInstance(section, str)
        self.assertNotIn("<script", section)
        self.assertIn('id="v33-quad-charts-section"', section)
        self.assertIn('id="v33-quad-charts-grid"', section)
        self.assertIn('id="v33-quad-fullscreen-btn"', section)
        self.assertIn("تمام‌صفحه ⛶", section)
        self.assertIn('data-v33-quad-data-path="/bubble-shadow/data.json"', section)
        self.assertIn('data-v33-quad-autostart="1"', section)
        self.assertIn('data-v33-quad-horizon="60m"', section)
        self.assertIn('data-v33-quad-hours="48"', section)
        self.assertIn('data-v33-quad-bubble-unit="toman"', section)
        positions = [section.index(f'id="{canvas_id}"') for canvas_id in self.CANVAS_IDS]
        self.assertEqual(positions, sorted(positions))
        for heading in (
            "۱) میز دلار هرات — نرخ و جهت دلار هرات (تومان)",
            "۲) میز اونس جهانی — نرخ و جهت XAUUSD ($)",
            "۳) میز حباب آبشده — مقدار و جهت خالص حباب (بدون قیمت)",
            "۴) نمودار کلی — مغز مرکزی V3.3 (قیمت و جهت کلی آبشده · تومان)",
        ):
            self.assertIn(heading, section)
        for attribute, values in (
            ("data-v33-quad-horizon", ("30m", "60m", "120m", "240m")),
            ("data-v33-quad-hours", ("12", "24", "48", "72", "168")),
            ("data-v33-quad-bubble-unit", ("toman", "bps")),
        ):
            for value in values:
                self.assertIn(f'{attribute}="{value}"', section)
        for label in (
            "افق پیش‌بینی",
            "بازه زمانی",
            "واحد حباب آب‌شده (پنل ۳)",
            "۳۰ دقیقه",
            "۶۰ دقیقه",
            "۱۲۰ دقیقه",
            "۲۴۰ دقیقه",
            "۱۲ ساعت",
            "۲۴ ساعت",
            "۴۸ ساعت",
            "۷۲ ساعت",
            "۷ روز",
            "بازه اطمینان ۸۰٪",
            "نشانگرهای جهت",
            "بروزرسانی",
            "تمام‌صفحه ⛶",
            "به‌روزرسانی خودکار ۶۰ ثانیه‌ای",
            "واقعی",
            "پیش‌بینی",
            "خطا",
            "دقت جهت",
        ):
            self.assertIn(label, section)
        for badge_label in ("صعودی ↑", "نزولی ↓", "صبر ⏸", "تعطیل آخر هفته"):
            self.assertIn(badge_label, reader.V33_QUAD_CHARTS_JS)
        self.assertIn(
            'class="v33-quad-btn is-active" data-v33-quad-horizon="60m"', section
        )
        self.assertIn(
            'class="v33-quad-btn is-active" data-v33-quad-hours="48"', section
        )
        self.assertIn(
            'class="v33-quad-btn is-active" data-v33-quad-bubble-unit="toman"',
            section,
        )
        card3 = section.split('data-v33-quad-card="abshodeh_bubble"')[1].split(
            "</article>"
        )[0]
        self.assertIn("بدون قیمت", card3)
        self.assertIn("رشد حباب ▲", card3)
        self.assertIn("تخلیه حباب ▼", card3)
        self.assertIn('id="v33-chart-abshodeh-bubble"', card3)
        self.assertNotIn('id="v33-chart-master"', card3)
        for badge_label in ("صعودی ↑", "نزولی ↓", "صبر ⏸", "تعطیل آخر هفته"):
            self.assertIn(badge_label, section)

    def test_custom_defaults_validation_and_escaping(self) -> None:
        section = reader.render_v33_quad_charts_section(
            data_path="/estimate/pod-scenarios/data.json",
            autostart=False,
            default_horizon="120m",
            default_hours=72,
            default_bubble_unit="bps",
        )
        for marker in (
            'data-v33-quad-data-path="/estimate/pod-scenarios/data.json"',
            'data-v33-quad-autostart="0"',
            'data-v33-quad-horizon="120m"',
            'data-v33-quad-hours="72"',
            'data-v33-quad-bubble-unit="bps"',
            'class="v33-quad-btn is-active" data-v33-quad-horizon="120m"',
            'class="v33-quad-btn is-active" data-v33-quad-hours="72"',
            'class="v33-quad-btn is-active" data-v33-quad-bubble-unit="bps"',
        ):
            self.assertIn(marker, section)
        clamped = reader.render_v33_quad_charts_section(
            default_horizon="999m",
            default_hours=999,
            default_bubble_unit="bad",
        )
        self.assertIn('data-v33-quad-horizon="60m"', clamped)
        self.assertIn('data-v33-quad-hours="168"', clamped)
        self.assertIn('data-v33-quad-bubble-unit="toman"', clamped)
        self.assertIn('data-v33-quad-data-path="/bubble-shadow/data.json"', clamped)
        escaped = reader.render_v33_quad_charts_section(
            data_path='"/><script>x</script>'
        )
        self.assertNotIn("<script>x", escaped)
        self.assertIn("&lt;script&gt;", escaped)



    def test_css_and_js_are_hidpi_synced_and_dependency_free(self) -> None:
        css = reader.V33_QUAD_CHARTS_CSS
        for token in (
            ".v33-quad-grid",
            "#v33-quad-charts-grid",
            "flex-direction: column",
            "gap: 0",
            ".v33-quad-pane-bar",
            ".v33-quad-fullscreen",
            ".is-v33-fullscreen",
            "100vh",
            "@media (max-width: 900px)",
            "min-height: 110px",
            ".mg-v33-charts-cta",
            ".v33-quad-badge.is-up",
            ".v33-quad-badge.is-down",
            ".v33-quad-badge.is-abstain",
            ".v33-quad-badge.is-closed",
        ):
            self.assertIn(token, css)
        self.assertNotIn("repeat(2, minmax(0, 1fr))", css)
        lowered_css = css.lower()
        for bad in ("@import", "url(http", "cdn"):
            self.assertNotIn(bad, lowered_css)
        js = reader.V33_QUAD_CHARTS_JS
        js_positions = [js.index(canvas_id) for canvas_id in self.CANVAS_IDS]
        self.assertEqual(js_positions, sorted(js_positions))
        for token in (
            "devicePixelRatio",
            "requestAnimationFrame",
            "shared_time_range",
            "v33_quad_charts",
            "data-v33-quad-data-path",
            "v33-chart-abshodeh-bubble",
            "v33-quad-fullscreen-btn",
            "requestFullscreen",
            "fullscreenchange",
            "is-v33-fullscreen",
            "weekend_bands",
            "q10",
            "q90",
            "خط تعادل صفر حباب",
            "الان",
            "تعطیل",
            'cache: "no-store"',
            "bubble_unit",
            "PointerEvent",
            "AbortController",
            "requestSeq",
            "sliceWindowCharts",
            "getPreparedPanel",
            "CACHE_TTL_MS",
            "gregorianToJalali",
            "tehranClockTicks",
            "xLayout",
            "epochOfX",
            "JALALI_MONTHS",
            "منطقهٔ پیش‌بینی آینده",
            "setInterval",
            "60000",
            "__v33QuadChartsBoot",
            "▲",
            "▼",
            "⏸",
            "#38bdf8",
            "#f59e0b",
        ):
            self.assertIn(token, js)
        lowered_js = js.lower()
        for bad in ("http://", "https://", "chart.js", "cdn.", "plotly", "d3.", "echarts"):
            self.assertNotIn(bad, lowered_js)
        self.assertIn("(function ()", js)
        self.assertGreaterEqual(js.count("window.__v33QuadChartsBoot"), 2)

    @unittest.skipUnless(shutil.which("node"), "node unavailable")
    def test_quad_charts_js_syntax_is_valid(self) -> None:
        with tempfile.NamedTemporaryFile(
            "w", suffix=".js", delete=False, encoding="utf-8"
        ) as handle:
            handle.write(reader.V33_QUAD_CHARTS_JS)
            path = Path(handle.name)
        self.addCleanup(lambda: path.unlink(missing_ok=True))
        completed = subprocess.run(
            ["node", "--check", str(path)],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        self.assertEqual(completed.returncode, 0, completed.stderr)
        # Also verify JS Shamsi conversion executes accurately on known dates.
        eval_code = (
            "const m = require('fs').readFileSync(process.argv[1],'utf8')"
            ".match(/function gregorianToJalali[\\s\\S]*?\\n  \\}/);"
            "const fn = new Function(m[0] + '; return gregorianToJalali;')();"
            "console.log(JSON.stringify(["
            "fn(2026,12,17),"
            "fn(2025,3,21),"
            "fn(2025,3,20)"
            "]));"
        )
        ev = subprocess.run(
            ["node", "-e", eval_code, str(path)],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        self.assertEqual(ev.returncode, 0, ev.stderr)
        self.assertEqual(
            json.loads(ev.stdout),
            [[1405, 9, 26], [1404, 1, 1], [1403, 12, 30]],
        )

    def test_shamsi_dates_and_legend_in_ui_and_timestamps(self) -> None:
        self.assertEqual(reader._gregorian_to_jalali(2026, 12, 17), (1405, 9, 26))
        self.assertEqual(reader._gregorian_to_jalali(2025, 3, 21), (1404, 1, 1))
        self.assertEqual(reader._gregorian_to_jalali(2025, 3, 20), (1403, 12, 30))
        self.assertEqual(
            reader._tehran_timestamp({"generated_at_utc": "2026-12-17T10:00:00Z"}),
            "۱۴۰۵/۰۹/۲۶ ۱۳:۳۰",
        )
        section = reader.render_v33_quad_charts_section()
        self.assertIn("v33-quad-legend", section)
        self.assertIn("ساعت رسمی تهران (شمسی · UTC+۳:۳۰)", section)
        self.assertIn('data-v33-hud="delta"', section)
        self.assertIn('data-v33-hud="band"', section)

    def test_header_leak_reset_and_bottom_inspector_without_overlay_box(self) -> None:
        # Unscoped page-level `header {}` rules in live_server.py must not style quad panes.
        for css in (reader.V33_DASHBOARD_CSS, reader.V33_QUAD_CHARTS_CSS):
            self.assertIn("backdrop-filter: none", css)
            self.assertIn("box-shadow: none", css)
        self.assertIn(".v33-quad-charts header", reader.V33_QUAD_CHARTS_CSS)
        self.assertIn("overflow: clip", reader.V33_QUAD_CHARTS_CSS)
        self.assertIn("100dvh", reader.V33_QUAD_CHARTS_CSS)
        self.assertIn(".v33-quad-inspector", reader.V33_QUAD_CHARTS_CSS)
        # Dedicated bottom inspector strip must render right outside the clipped grid.
        section = reader.render_v33_quad_charts_section()
        self.assertIn('id="v33-quad-inspector"', section)
        for field in ("time", "mode", "herat", "xau", "bubble", "master", "detail"):
            self.assertIn(f'data-v33-insp="{field}"', section)
        grid_part, after_grid = section.split('id="v33-quad-charts-grid"', 1)[1].split("</div><div class=\"v33-quad-inspector\"", 1)
        self.assertNotIn('id="v33-quad-inspector"', grid_part)
        self.assertIn('data-v33-insp="master"', after_grid)
        # Canvas hover must use the bottom inspector & dynamic timestamp pill, not an overlapping box.
        js = reader.V33_QUAD_CHARTS_JS
        self.assertNotIn("var boxW =", js)
        self.assertNotIn("var boxH =", js)
        self.assertIn("ctx.measureText(hoverTimeText)", js)
        self.assertIn("v33-quad-inspector", js)
        self.assertIn("is-hovered", js)

    def test_rendering_quad_charts_section_stays_stdlib_only(self) -> None:
        code = (
            "import sys;"
            f"sys.path.insert(0, {str(REPO_ROOT)!r});"
            "import core.market_intelligence.v33_brain.dashboard_reader as dr;"
            "html=dr.render_v33_quad_charts_section();"
            "assert 'v33-chart-master' in html;"
            "assert 'numpy' not in sys.modules;"
            "assert dr.V33_QUAD_CHARTS_JS and dr.V33_QUAD_CHARTS_CSS;"
            "print('UI_STDLIB_OK')"
        )
        env = os.environ.copy()
        parts = [p for p in env.get("PYTHONPATH", "").split(os.pathsep) if p]
        if SYSTEM_SITE_PACKAGES not in parts and Path(SYSTEM_SITE_PACKAGES).is_dir():
            parts.append(SYSTEM_SITE_PACKAGES)
        env["PYTHONPATH"] = os.pathsep.join(parts)
        completed = subprocess.run(
            [sys.executable, "-B", "-c", code],
            cwd=str(REPO_ROOT),
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertIn("UI_STDLIB_OK", completed.stdout)









def _load_live_server():
    if str(APP_DIR) not in sys.path:
        sys.path.insert(0, str(APP_DIR))
    import live_server as module  # noqa: PLC0415 - intentional late import

    return module


class _SyntheticSessions:
    """Session store stand-in so no dashboard runtime file is ever created."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = Path(db_path)

    def create_session(self, username: str) -> str:
        return "synthetic-session-token"

    def validate_session(self, token: str | None) -> str | None:
        return "operator" if token else None

    def revoke_session(self, token: str | None) -> None:
        return None


class _SyntheticGroupControl:
    def get(self) -> dict:
        return {
            "enabled": True,
            "disabled_since_utc": None,
            "changed_at_utc": None,
        }


class _LiveServerHandlerCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.live_server = _load_live_server()

    def setUp(self) -> None:
        self.root = Path(
            tempfile.mkdtemp(prefix="v33-quad-handler-", dir=str(REPO_ROOT))
        )
        self.addCleanup(shutil.rmtree, self.root, True)
        self.state = {
            "service_status": "RUNNING",
            "generated_at_utc": "2026-12-04T10:00:00Z",
            "settlements": {},
        }
        for patch in (
            mock.patch.object(self.live_server, "SessionStore", _SyntheticSessions),
            mock.patch.object(self.live_server, "RUNTIME_ROOT", self.root),
        ):
            patch.start()
            self.addCleanup(patch.stop)

    def handler(self, *, token: str | None = "synthetic-session-token"):
        state_store = self.live_server.StateStore()
        state_store.set(self.state)
        handler_class = self.live_server.handler_factory(
            "/estimate",
            state_store,
            market_db=self.root / "market.sqlite",
            conversation_db=self.root / "conversation.sqlite",
            calibration_db=self.root / "calibration.sqlite",
            feedback_db=self.root / "feedback.sqlite",
            calibration_corpus_db=self.root / "corpus.sqlite",
            coin_group_staging_db=None,
            write_token=None,
            refresh_estimate=lambda: None,
            group_live_control=_SyntheticGroupControl(),
        )
        instance = handler_class.__new__(handler_class)
        instance.path = "/estimate"
        instance.headers = Message()
        instance.rfile = io.BytesIO()
        instance.wfile = io.BytesIO()
        instance.connection = mock.Mock()
        instance.close_connection = False
        instance._headers = mock.Mock()
        instance._redirect = mock.Mock()
        instance._get_session_token = lambda: token
        return instance

    def _get(self, path: str, *, token: str | None = "synthetic-session-token"):
        instance = self.handler(token=token)
        instance.path = path
        instance.do_GET()
        return instance



class QuadChartsHandlerQueryTests(_LiveServerHandlerCase):
    def test_bubble_shadow_data_json_query_propagation(self) -> None:
        captured: dict = {}

        def fake_builder(**kwargs):
            captured.update(kwargs)
            return {
                "available": True,
                "v33_quad_charts": {"selected": dict(kwargs)},
            }

        with mock.patch.object(
            self.live_server,
            "build_v33_bubble_shadow_json",
            side_effect=fake_builder,
        ):
            instance = self._get(
                "/estimate/bubble-shadow/data.json"
                "?horizon=120m&hours=72&bubble_unit=bps"
            )
        self.assertEqual(
            captured,
            {"horizon": "120m", "hours": 72, "bubble_unit": "bps"},
        )
        self.assertEqual(instance._headers.call_args.args[0], HTTPStatus.OK)
        body = json.loads(instance.wfile.getvalue().decode("utf-8"))
        self.assertEqual(
            body["v33_quad_charts"]["selected"],
            {"horizon": "120m", "hours": 72, "bubble_unit": "bps"},
        )

    def test_pod_scenarios_data_json_query_propagation(self) -> None:
        captured: dict = {}

        def fake_builder(**kwargs):
            captured.update(kwargs)
            return {"available": True, "v33_quad_charts": {"selected": {}}}

        with mock.patch.object(
            self.live_server,
            "build_v33_pod_scenarios_json",
            side_effect=fake_builder,
        ):
            instance = self._get(
                "/estimate/pod-scenarios/data.json"
                "?horizon=240m&hours=12&bubble_unit=bps"
            )
        self.assertEqual(
            captured,
            {
                "home_url": "/estimate/bubble-shadow",
                "horizon": "240m",
                "hours": 12,
                "bubble_unit": "bps",
            },
        )
        self.assertEqual(instance._headers.call_args.args[0], HTTPStatus.OK)

    def test_malformed_query_falls_back_to_safe_defaults(self) -> None:
        captured: dict = {}

        def fake_builder(**kwargs):
            captured.update(kwargs)
            return {"available": True, "v33_quad_charts": {"selected": {}}}

        with mock.patch.object(
            self.live_server,
            "build_v33_bubble_shadow_json",
            side_effect=fake_builder,
        ):
            self._get(
                "/estimate/bubble-shadow/data.json"
                "?horizon=../../etc&hours=abc&bubble_unit=%3Cscript%3E"
            )
        self.assertEqual(
            captured,
            {"horizon": "60m", "hours": 48, "bubble_unit": "toman"},
        )

    def test_auth_gates_preserved_on_quad_chart_routes(self) -> None:
        anonymous_json = self._get(
            "/estimate/bubble-shadow/data.json?horizon=120m", token=None
        )
        self.assertEqual(
            anonymous_json._headers.call_args.args[0], HTTPStatus.UNAUTHORIZED
        )
        self.assertEqual(
            anonymous_json.wfile.getvalue(), b'{"error":"unauthorized"}'
        )
        anonymous_html = self._get("/estimate/bubble-shadow", token=None)
        anonymous_html._redirect.assert_called_once_with("/estimate/login")

    def test_quad_chart_json_routes_compress_with_gzip(self) -> None:
        large_payload = {
            "available": True,
            "v33_quad_charts": {
                "selected": {"horizon": "60m", "hours": 168, "bubble_unit": "toman"},
                "panels": {"herat_usd": {"actual_series": [{"t": i, "v": 290000.0} for i in range(60)]}},
            },
        }
        for route, target_attr in (
            ("/estimate/bubble-shadow/data.json?horizon=60m&hours=168", "build_v33_bubble_shadow_json"),
            ("/estimate/pod-scenarios/data.json?horizon=60m&hours=168", "build_v33_pod_scenarios_json"),
        ):
            with mock.patch.object(self.live_server, target_attr, return_value=large_payload):
                instance = self.handler()
                instance.path = route
                instance.headers["Accept-Encoding"] = "gzip, deflate"
                instance.do_GET()
            self.assertEqual(instance._headers.call_args.args[0], HTTPStatus.OK)
            extra = instance._headers.call_args.kwargs.get("extra_headers") or {}
            self.assertEqual(extra.get("Content-Encoding"), "gzip")
            self.assertEqual(extra.get("Vary"), "Accept-Encoding")
            self.assertEqual(extra.get("Cache-Control"), "no-store")
            decoded = json.loads(gzip.decompress(instance.wfile.getvalue()).decode("utf-8"))
            self.assertEqual(decoded, large_payload)

