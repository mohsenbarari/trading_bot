"""Workstream D: pure-stdlib V3.3 Master Brain dashboard reader tests."""

from __future__ import annotations

import ast
import copy
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
APP_DIR = REPO_ROOT / "apps" / "coin_rate_estimator"
ML_VENV_PYTHON = Path("/srv/trading-bot/market-data/ml-venv/bin/python")
SYSTEM_SITE_PACKAGES = "/usr/lib/python3/dist-packages"

from core.market_intelligence.v33_brain import dashboard_reader as reader  # noqa: E402

HEAVY_MODULES = ("numpy", "torch", "lightgbm", "sklearn", "scipy")
HEAVY_V33_ENGINES = (
    "trainer",
    "master_brain",
    "desk_herat",
    "desk_xau",
    "desk_abshodeh",
    "desk_common",
    "live_feeds",
    "live_runner",
)


def _iso(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).replace(microsecond=0).isoformat()


def _verdict(
    horizon: int,
    direction: str,
    pred_bps: float,
    *,
    confidence: float = 0.85,
    model_name: str = "DESK_BRAIN_B0",
) -> dict:
    return {
        "origin_epoch": 1797501600,
        "horizon_min": horizon,
        "model_name": model_name,
        "direction": direction,
        "pred_bps": pred_bps,
        "pred_return_bps": pred_bps,
        "pred_delta": pred_bps * 10.0,
        "q10_bps": pred_bps - 20.0,
        "q50_bps": pred_bps,
        "q90_bps": pred_bps + 20.0,
        "sigma_bps": 20.0,
        "confidence": confidence,
        "regime_tag": "B0_NUMERIC",
        "expires_epoch": 1797505200,
        "ttl_sec": 3600,
    }


def _master_horizon(
    horizon_min: int,
    direction: str,
    *,
    confidence: float,
    pred_bps: float,
    p10: float,
    p50: float,
    p90: float,
) -> dict:
    return {
        "horizon_min": horizon_min,
        "label_fa": f"افق {horizon_min} دقیقه",
        "summary_fa": f"افق {horizon_min} دقیقه: خلاصهٔ آزمایشی",
        "pred_log_bps": pred_bps,
        "pred_return_log_bps": pred_bps,
        "pred_price_toman": p50,
        "pred_delta_toman": p50 - 108_900_000.0,
        "q10_log_bps": pred_bps - 20.0,
        "q50_log_bps": pred_bps,
        "q90_log_bps": pred_bps + 20.0,
        "p10_toman": p10,
        "p50_toman": p50,
        "p90_toman": p90,
        "sigma_bps": 40.0,
        "confidence": confidence,
        "m2_confidence": 0.05,
        "m2_direction": "FLAT",
        "direction": direction,
        "direction_fa": "احتیاط / عدم قطعیت",
        "abstain_reason": "LOW_CONFIDENCE" if direction == "ABSTAIN" else None,
        "m2": {
            "model_name": "M2_Causal_Cov_Identity",
            "direction": "FLAT",
            "pred_log_bps": pred_bps,
            "pred_price_toman": p50,
            "pred_delta_toman": p50 - 108_900_000.0,
            "p10_toman": p10,
            "p50_toman": p50,
            "p90_toman": p90,
            "prob_up": 0.35,
            "prob_range": 0.30,
            "prob_down": 0.35,
            "confidence": 0.05,
            "herat_contrib_bps": -2.5,
            "xau_contrib_bps": 1.2,
            "bubble_contrib_bps": 0.8,
        },
        "c4_c8": {
            "model_name": "MASTER_C4_C8_SELECTIVE",
            "direction": direction,
            "direction_fa": "جهت انتخابی",
            "p_up": 0.40,
            "p_down": 0.45,
            "p_flat": 0.15,
            "confidence": confidence,
            "margin": 0.20,
            "abstain_reason": "LOW_CONFIDENCE" if direction == "ABSTAIN" else None,
        },
        "combo_b": {
            "active": False,
            "model_name": "Master_Combo_B_2Way",
            "model_id": "openai/gpt-6-luna",
        },
    }


def _desk_fixture(key: str, spot: float, *, closed: bool = False) -> dict:
    pod_horizons_template = {
        "30": _verdict(30, "FLAT", 1.1, model_name=f"{key}_POD1"),
        "60": _verdict(60, "UP" if key == "ABSHODEH" else "DOWN", -7.3),
        "120": _verdict(120, "DOWN", -11.0),
        "240": _verdict(240, "UP", 7.4),
    }
    head_verdict = {
        "30": _verdict(30, "FLAT", -1.1, confidence=1.0, model_name=f"{key}_DESK_BRAIN_B0"),
        "60": _verdict(60, "DOWN", -7.7, confidence=1.0, model_name=f"{key}_DESK_BRAIN_B0"),
        "120": _verdict(120, "UP" if key == "ABSHODEH" else "DOWN", 15.2, confidence=1.0, model_name=f"{key}_DESK_BRAIN_B0"),
        "240": _verdict(240, "UP", 10.3, confidence=1.0, model_name=f"{key}_DESK_BRAIN_B0"),
    }
    pods = {
        pod_key: {
            "health": "OK",
            "horizons": copy.deepcopy(pod_horizons_template),
        }
        for pod_key in ("pod1", "pod2", "pod3", "pod4")
    }
    return {
        "desk_key": key,
        "spot_price": spot,
        "is_weekend_closed": closed,
        "split_tag": "BLIND",
        "desk_head": {
            "used_llm": False,
            "tier": "B0_NUMERIC",
            "verdict": head_verdict,
            "combo_b": {},
            "health": "OK",
        },
        "pods": pods,
        "pod_health": {"pod1": "OK", "pod2": "OK", "pod3": "OK", "pod4": "OK"},
        "meta": {"news_active": 28, "macro_active": 6},
    }


def _snapshot_fixture(
    *,
    direction_60m: str = "UP",
    xau_closed: bool = False,
    generated_at: datetime | None = None,
) -> dict:
    moment = generated_at or datetime.now(timezone.utc).replace(microsecond=0)
    confidence_by_direction = {"UP": 0.72, "DOWN": 0.68, "ABSTAIN": 0.54}
    confidence = confidence_by_direction[direction_60m]
    return {
        "schema_version": "v33_master_latest/v1",
        "generated_at_utc": _iso(moment),
        "origin_epoch": 1797501600,
        "origin_tehran": "2026-12-17 13:30:00",
        "origin_tehran_iso": "2026-12-17T13:30:00+03:30",
        "origin_utc_iso": "2026-12-17T10:00:00+00:00",
        "abshodeh_spot_toman": 108_900_000.0,
        "herat_spot_toman": 285_100.0,
        "xau_spot_usd": 3_678.25,
        "xau_is_weekend_closed": xau_closed,
        "current_bubble_toman": -636_632.17,
        "current_bubble_bps": -58.29,
        "parity_toman": 109_536_632.17,
        "session_phase": "S2_FULL_6TAB_1130_1530",
        "weekend_regime": "WEEKDAY_ALL_OPEN",
        "master_horizons": {
            "30m": _master_horizon(
                30, "ABSTAIN", confidence=0.54, pred_bps=-1.58,
                p10=108_589_968.0, p50=108_882_765.0, p90=109_176_351.0,
            ),
            "60m": _master_horizon(
                60, direction_60m, confidence=confidence, pred_bps=12.34,
                p10=108_395_401.0, p50=108_811_048.0, p90=109_228_289.0,
            ),
            "120m": _master_horizon(
                120, "DOWN", confidence=0.68, pred_bps=-22.11,
                p10=108_327_197.0, p50=108_924_683.0, p90=109_525_463.0,
            ),
            "240m": _master_horizon(
                240, "ABSTAIN", confidence=0.50, pred_bps=-0.03,
                p10=108_038_927.0, p50=108_899_623.0, p90=109_767_176.0,
            ),
        },
        "desks": {
            "HERAT": _desk_fixture("HERAT", 285_100.0),
            "XAU": _desk_fixture("XAU", 3_678.25, closed=xau_closed),
            "ABSHODEH": _desk_fixture("ABSHODEH", 108_900_000.0),
        },
        "scorecard": {
            "n_settled": 34_728,
            "settled_count": 34_728,
            "n_price_valid": 29_970,
            "n_bubble_valid": 26_075,
            "n_origins_settled": 8_682,
            "latest_target_epoch": 1_797_439_500,
            "n_dir_eval": 200,
            "dir_hit_rate_recent": 0.65,
            "mae_bps_recent": 26.196,
            "recent_window": 200,
            "by_horizon": {
                "30": {"n_settled": 8_682, "n_dir_eval": 4_045,
                       "dir_hit_rate": 0.514, "mae_bps": 17.05},
                "60": {"n_settled": 8_682, "n_dir_eval": 3_887,
                       "dir_hit_rate": 0.489, "mae_bps": 24.76},
            },
        },
        "llm_usage": {
            "model_id": "openai/gpt-6-luna",
            "spend_usd_today": 2.0,
            "daily_budget_usd": 2.0,
            "secrets_logged": False,
        },
        "labels_fa": {
            "UP": "صعودی",
            "DOWN": "نزولی",
            "ABSTAIN": "احتیاط / عدم قطعیت",
            "FLAT": "خنثی",
            "weekend_closed": "بازار جهانی طلا تعطیل است",
        },
        "headline_fa": "مستر برین V3.3 در 2026-12-17 13:30:00: اسپات آب‌شده 108,900,000 تومان",
        "settlement_counts": {"HERAT": 0, "XAU": 0, "ABSHODEH": 0, "MASTER": 0},
    }


def _write_json(path: Path, payload: object) -> Path:
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    return path


def _create_master_db(path: Path) -> None:
    connection = sqlite3.connect(str(path))
    try:
        connection.executescript(
            """
            CREATE TABLE master_settled_outcomes (
                origin_epoch INTEGER NOT NULL,
                horizon_min INTEGER NOT NULL,
                target_epoch INTEGER,
                is_price_valid INTEGER NOT NULL,
                is_bubble_valid INTEGER NOT NULL,
                PRIMARY KEY (origin_epoch, horizon_min)
            );
            """
        )
        connection.executemany(
            "INSERT INTO master_settled_outcomes VALUES (?, ?, ?, ?, ?)",
            [
                (1797501600, 30, 1797503400, 1, 1),
                (1797501600, 60, 1797505200, 1, 0),
            ],
        )
        connection.commit()
    finally:
        connection.close()


class _TempRepoCase(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(
            tempfile.mkdtemp(prefix="v33-dashboard-reader-", dir=str(REPO_ROOT))
        )
        self.addCleanup(shutil.rmtree, self.root, True)

    def path(self, name: str) -> Path:
        return self.root / name


def _subprocess_env() -> dict[str, str]:
    env = os.environ.copy()
    parts = [p for p in env.get("PYTHONPATH", "").split(os.pathsep) if p]
    if SYSTEM_SITE_PACKAGES not in parts and Path(SYSTEM_SITE_PACKAGES).is_dir():
        parts.append(SYSTEM_SITE_PACKAGES)
    env["PYTHONPATH"] = os.pathsep.join(parts)
    return env


class PureStdlibIsolationTests(unittest.TestCase):
    def test_dashboard_reader_imports_no_heavy_libraries(self) -> None:
        code = (
            "import sys;"
            f"sys.path.insert(0, {str(REPO_ROOT)!r});"
            "import core.market_intelligence.v33_brain.dashboard_reader as m;"
            "bad=[n for n in ('numpy','torch','lightgbm','sklearn','scipy') "
            "if n in sys.modules];"
            "assert not bad, bad;"
            "print('STDLIB_OK')"
        )
        completed = subprocess.run(
            [sys.executable, "-B", "-c", code],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertIn("STDLIB_OK", completed.stdout)

    def test_dashboard_reader_source_is_standard_library_only(self) -> None:
        source = Path(reader.__file__).read_text(encoding="utf-8")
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

    @unittest.skipUnless(ML_VENV_PYTHON.is_file(), "Market Data ml-venv unavailable")
    def test_ml_venv_imports_live_server_without_heavy_v33_engines(self) -> None:
        code = (
            "import sys;"
            f"sys.path.insert(0, {str(APP_DIR)!r});"
            "import live_server as ls;"
            "heavy=[name for name in list(sys.modules) "
            "if name.startswith('core.market_intelligence.v33_brain.') "
            "and name.rsplit('.', 1)[-1] in "
            f"{HEAVY_V33_ENGINES!r}];"
            "assert not heavy, heavy;"
            "bad=[n for n in ('numpy','torch','lightgbm','sklearn','scipy') "
            "if n in sys.modules];"
            "assert not bad, bad;"
            "assert callable(ls.render_private_gold_intelligence_panel);"
            "print('LIVE_SERVER_OK')"
        )
        completed = subprocess.run(
            [str(ML_VENV_PYTHON), "-B", "-c", code],
            cwd=str(REPO_ROOT),
            env=_subprocess_env(),
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertIn("LIVE_SERVER_OK", completed.stdout)


class SnapshotLoadingTests(_TempRepoCase):
    def test_valid_json_loads_live_snapshot_and_ro_db_summary(self) -> None:
        json_path = _write_json(
            self.path("v33_master_latest.json"), _snapshot_fixture()
        )
        db_path = self.path("master_v33_brain.sqlite3")
        _create_master_db(db_path)
        before = db_path.stat()

        snapshot = reader.load_v33_master_snapshot(json_path, db_path)

        after = db_path.stat()
        self.assertTrue(snapshot["available"])
        self.assertEqual(snapshot["status"], "ACTIVE_V33")
        self.assertEqual(snapshot["schema_version"], "v33_master_latest/v1")
        self.assertIsNotNone(snapshot["age_seconds"])
        self.assertGreaterEqual(snapshot["age_seconds"], 0.0)
        self.assertIsNotNone(snapshot["age_minutes"])
        self.assertFalse(snapshot["is_stale"])
        self.assertTrue(snapshot["fresh"])
        summary = snapshot["db_summary"]
        self.assertTrue(summary["available"])
        self.assertEqual(summary["total_settled"], 2)
        self.assertEqual(summary["price_valid"], 2)
        self.assertEqual(summary["bubble_valid"], 1)
        self.assertEqual(summary["origins_settled"], 1)
        self.assertEqual(summary["latest_target_epoch"], 1797505200)
        self.assertEqual(summary["by_horizon"], {"30": 1, "60": 1})
        # Strictly read-only: the database file is never modified.
        self.assertEqual(before.st_size, after.st_size)
        self.assertEqual(before.st_mtime_ns, after.st_mtime_ns)

    def test_stale_snapshot_is_flagged_by_freshness_check(self) -> None:
        old = datetime.now(timezone.utc) - timedelta(hours=2)
        json_path = _write_json(
            self.path("v33_master_latest.json"),
            _snapshot_fixture(generated_at=old),
        )
        snapshot = reader.load_v33_master_snapshot(
            json_path, self.path("missing.sqlite3")
        )
        self.assertTrue(snapshot["available"])
        self.assertTrue(snapshot["is_stale"])
        self.assertFalse(snapshot["fresh"])
        self.assertGreaterEqual(snapshot["age_minutes"], 119.0)

    def test_missing_json_fails_open_to_migrated_status(self) -> None:
        snapshot = reader.load_v33_master_snapshot(
            self.path("missing.json"), self.path("missing.sqlite3")
        )
        self.assertFalse(snapshot["available"])
        self.assertEqual(snapshot["status"], "MIGRATED_TO_V33")
        self.assertTrue(snapshot["reason_fa"])
        self.assertEqual(snapshot["master_horizons"], {})
        self.assertEqual(snapshot["desks"], {})
        self.assertEqual(snapshot["scorecard"], {})
        self.assertFalse(snapshot["db_summary"]["available"])

    def test_corrupt_json_fails_open_to_migrated_status(self) -> None:
        corrupt = self.path("v33_master_latest.json")
        corrupt.write_text("{not-json", encoding="utf-8")
        snapshot = reader.load_v33_master_snapshot(
            corrupt, self.path("missing.sqlite3")
        )
        self.assertFalse(snapshot["available"])
        self.assertEqual(snapshot["status"], "MIGRATED_TO_V33")

    def test_non_object_json_fails_open(self) -> None:
        array_path = _write_json(self.path("array.json"), [1, 2, 3])
        snapshot = reader.load_v33_master_snapshot(
            array_path, self.path("missing.sqlite3")
        )
        self.assertFalse(snapshot["available"])
        self.assertEqual(snapshot["status"], "MIGRATED_TO_V33")

    def test_corrupt_or_tableless_db_fails_open(self) -> None:
        corrupt_db = self.path("corrupt.sqlite3")
        corrupt_db.write_bytes(b"this is not a sqlite database")
        snapshot = reader.load_v33_master_snapshot(
            self.path("missing.json"), corrupt_db
        )
        self.assertFalse(snapshot["available"])
        self.assertFalse(snapshot["db_summary"]["available"])

        tableless_db = self.path("tableless.sqlite3")
        connection = sqlite3.connect(str(tableless_db))
        try:
            connection.execute("CREATE TABLE other_table (id INTEGER)")
            connection.commit()
        finally:
            connection.close()
        snapshot = reader.load_v33_master_snapshot(
            self.path("missing.json"), tableless_db
        )
        self.assertFalse(snapshot["db_summary"]["available"])


class GoldPanelRenderingTests(unittest.TestCase):
    def _snapshot(self, **kwargs) -> dict:
        kwargs.setdefault(
            "generated_at", datetime(2026, 12, 17, 10, 0, tzinfo=timezone.utc)
        )
        return _snapshot_fixture(**kwargs)

    def test_live_gold_panel_renders_cards_signals_and_persian_digits(self) -> None:
        panel = reader.render_v33_gold_intelligence_panel(self._snapshot())

        self.assertIn('<section id="melted-gold-center" class="mg-root"', panel)
        self.assertIn('data-mg-status="ACTIVE_V33"', panel)
        for token in ("۱۰۸,۹۰۰,۰۰۰", "۲۸۵,۱۰۰", "۳,۶۷۸.۲۵", "-۶۳۶,۶۳۲", "-۵۸.۳"):
            self.assertIn(token, panel)
        for label in ("۳۰ دقیقه", "۱ ساعت", "۲ ساعت", "۴ ساعت"):
            self.assertIn(label, panel)
        for label in ("اسپات آب‌شده", "دلار هرات", "اونس جهانی", "حباب خالص فعلی"):
            self.assertIn(label, panel)
        self.assertIn("صعودی ↑", panel)
        self.assertIn("نزولی ↓", panel)
        self.assertIn("صبر (بدون سیگنال قطعی)", panel)
        self.assertIn("۷۲.۰٪", panel)
        self.assertIn("نرخ دقت واقعی", panel)
        self.assertIn("۶۵.۰٪", panel)
        self.assertIn("تعداد تسویه‌شده", panel)
        self.assertIn("۳۴,۷۲۸", panel)
        self.assertIn("زمان تهران:", panel)
        self.assertIn("۱۴۰۵/۰۹/۲۶ ۱۳:۳۰", panel)
        self.assertIn("۱۳:۳۰", panel)
        self.assertIn("سن:", panel)
        self.assertIn("دقیقه", panel)
        self.assertIn("تغییر مورد انتظار M2", panel)
        self.assertIn("bps", panel)
        self.assertNotIn("تعطیل آخر هفته", panel)

    def test_gold_panel_direction_cards_cover_up_down_and_abstain(self) -> None:
        for direction, expected, css_class in (
            ("UP", "صعودی ↑", "mg-dir-up"),
            ("DOWN", "نزولی ↓", "mg-dir-down"),
            ("ABSTAIN", "صبر (بدون سیگنال قطعی)", "mg-dir-abstain"),
        ):
            with self.subTest(direction=direction):
                panel = reader.render_v33_gold_intelligence_panel(
                    self._snapshot(direction_60m=direction)
                )
                card = panel.split("data-mg-horizon='60m'")[1].split("</article>")[0]
                self.assertIn(expected, card)
                self.assertIn(css_class, card)

    def test_xau_weekend_closed_badge_renders_when_closed(self) -> None:
        panel = reader.render_v33_gold_intelligence_panel(
            self._snapshot(xau_closed=True)
        )
        self.assertIn("تعطیل آخر هفته", panel)
        self.assertIn("mg-closed-badge", panel)

    def test_unavailable_snapshot_renders_transition_fallback(self) -> None:
        for panel in (
            reader.render_v33_gold_intelligence_panel({"available": False}),
            reader.render_v33_gold_intelligence_panel(
                latest_json_path=REPO_ROOT / "missing-v33.json",
                master_db_path=REPO_ROOT / "missing-v33.sqlite3",
            ),
        ):
            self.assertIn('<section id="melted-gold-center" class="mg-root"', panel)
            self.assertIn(
                "هوش مصنوعی آب‌شده — در حال اتصال به مغز مرکزی V3.3", panel
            )
            self.assertIn(
                "مدل‌های قدیمی و موازی حذف شدند؛ ساختار یکپارچهٔ ۳ میز هرات، "
                "آب‌شده و اونس V3.3 به‌عنوان مدل اصلی جایگزین می‌شود.",
                panel,
            )

    def test_workspace_pills_show_primary_signal_bubble_and_xau_status(self) -> None:
        for direction, expected in (
            ("UP", "صعودی"),
            ("DOWN", "نزولی"),
            ("ABSTAIN", "صبر"),
        ):
            with self.subTest(direction=direction):
                pills = reader.render_v33_workspace_pills(
                    self._snapshot(direction_60m=direction)
                )
                self.assertIn("workspace-tab-pills", pills)
                self.assertIn("سیگنال ۶۰ دقیقه", pills)
                self.assertIn(expected, pills)
        open_pills = reader.render_v33_workspace_pills(self._snapshot())
        self.assertIn("حباب آب‌شده", open_pills)
        self.assertIn("-۶۳۶,۶۳۲", open_pills)
        self.assertIn("اونس جهانی: باز", open_pills)
        closed_pills = reader.render_v33_workspace_pills(
            self._snapshot(xau_closed=True)
        )
        self.assertIn("تعطیل آخر هفته", closed_pills)
        self.assertNotIn("اونس جهانی: باز", closed_pills)
        self.assertEqual(
            reader.render_v33_workspace_pills({"available": False}),
            "<span class='workspace-tab-pills'>"
            "<span class='workspace-pill'>V3.3 در حال اتصال</span>"
            "</span>",
        )


class BubbleShadowAndPodPageTests(unittest.TestCase):
    SECRET_MARKERS = ("llm_usage", "spend_usd", "openai/", "model_id")

    def _snapshot(self, **kwargs) -> dict:
        kwargs.setdefault(
            "generated_at", datetime(2026, 12, 17, 10, 0, tzinfo=timezone.utc)
        )
        return _snapshot_fixture(**kwargs)

    def test_bubble_shadow_panel_renders_three_desks_and_pods(self) -> None:
        panel = reader.render_v33_bubble_shadow_panel(
            self._snapshot(),
            bubble_shadow_path="/estimate/bubble-shadow",
            bubble_shadow_data_path="/estimate/bubble-shadow/data.json",
            autostart=True,
        )
        self.assertIn(
            '<section id="bubble-shadow-studio" class="bs-shell"', panel
        )
        self.assertIn('data-bubble-shadow-path="/estimate/bubble-shadow"', panel)
        self.assertIn(
            'data-bubble-shadow-data-path="/estimate/bubble-shadow/data.json"',
            panel,
        )
        self.assertIn('data-bubble-shadow-autostart="1"', panel)
        self.assertIn('id="bs-timeline-heading"', panel)
        self.assertIn('id="bs-pod-scenarios-link"', panel)
        self.assertIn('href="/estimate/pod-scenarios"', panel)
        for label in ("میز دلار هرات", "میز اونس جهانی", "میز حباب آب‌شده"):
            self.assertIn(label, panel)
        for pod_label in ("پاد ۱", "پاد ۲", "پاد ۳", "پاد ۴"):
            self.assertIn(pod_label, panel)
        for label in (
            "اجماع سرِ میز (Desk Head)",
            "تفکیک حباب خالص آب‌شده",
            "سهم دلار هرات",
            "سهم اونس جهانی",
            "سهم حباب آب‌شده",
            "کارنامهٔ تسویه‌شدهٔ واقعی مغز مرکزی",
            "نرخ دقت واقعی",
            "تعداد تسویه‌شده",
        ):
            self.assertIn(label, panel)
        for direction in ("صعودی ↑", "نزولی ↓", "صبر (بدون سیگنال قطعی)"):
            self.assertIn(direction, panel)
        self.assertIn("id=\"bs-v33-refresh\"", panel)
        self.assertIn(
            'data-bs-refresh-url="/estimate/bubble-shadow/data.json"', panel
        )
        self.assertIn('id="bs-v33-refresh-btn"', panel)
        self.assertEqual(panel.count("<script>"), 1)
        self.assertEqual(panel.count("</script>"), 1)
        self.assertNotIn("http://", panel)
        self.assertNotIn("https://", panel)
        for marker in self.SECRET_MARKERS:
            self.assertNotIn(marker, panel)

    def test_bubble_shadow_and_pod_page_show_xau_weekend_badge(self) -> None:
        snapshot = self._snapshot(xau_closed=True)
        panel = reader.render_v33_bubble_shadow_panel(snapshot)
        pod_page = reader.render_v33_pod_scenarios_page(snapshot).decode("utf-8")
        for chunk in (panel, pod_page):
            self.assertIn("تعطیل آخر هفته", chunk)

    def test_bubble_shadow_panel_fallback_keeps_contract_markers(self) -> None:
        panel = reader.render_v33_bubble_shadow_panel(
            {"available": False},
            bubble_shadow_path="/bubble-shadow",
            bubble_shadow_data_path="/bubble-shadow/data.json",
            autostart=False,
        )
        self.assertIn('<section id="bubble-shadow-studio" class="bs-shell"', panel)
        self.assertIn('data-bubble-shadow-autostart="0"', panel)
        self.assertIn('id="bs-timeline-heading"', panel)
        self.assertIn('id="bs-pod-scenarios-link"', panel)
        self.assertIn('href="/pod-scenarios"', panel)
        self.assertIn(
            "هوش مصنوعی آب‌شده — در حال اتصال به مغز مرکزی V3.3", panel
        )

    def test_pod_scenarios_page_renders_full_command_room(self) -> None:
        page_bytes = reader.render_v33_pod_scenarios_page(
            self._snapshot(), home_url="/estimate/bubble-shadow"
        )
        self.assertIsInstance(page_bytes, bytes)
        page = page_bytes.decode("utf-8")
        self.assertTrue(page.lstrip().startswith("<!doctype html>"))
        self.assertIn('<html lang="fa" dir="rtl">', page)
        self.assertIn('id="pod-scenarios-root"', page)
        self.assertIn(
            'data-pod-data-url="/estimate/pod-scenarios/data.json"', page
        )
        self.assertIn('id="pod-body"', page)
        self.assertIn('id="pod-refresh-btn"', page)
        self.assertIn('id="pod-back-link"', page)
        self.assertIn('href="/estimate/bubble-shadow"', page)
        for label in (
            "اتاق فرمان پادها و سناریوها",
            "مغز مرکزی V3.3",
            "موتور عددی M2",
            "گیت انتخابی C4/C8",
            "میز دلار هرات",
            "میز اونس جهانی",
            "میز حباب آب‌شده",
            "پاد ۱",
            "پاد ۲",
            "پاد ۳",
            "پاد ۴",
            "نرخ دقت واقعی",
            "تعداد تسویه‌شده",
        ):
            self.assertIn(label, page)
        for direction in ("صعودی ↑", "نزولی ↓", "صبر (بدون سیگنال قطعی)"):
            self.assertIn(direction, page)
        # Persian digits & live numbers.
        self.assertIn("۱۰۸,۹۰۰,۰۰۰", page)
        self.assertIn("۳۴,۷۲۸", page)
        self.assertEqual(page.count("<script>"), 2)
        self.assertEqual(page.count("</script>"), 2)
        self.assertIn("window.__v33QuadChartsBoot", page)
        self.assertIn('id="v33-quad-charts-section"', page)
        for canvas_id in (
            "v33-chart-master",
            "v33-chart-herat",
            "v33-chart-xau",
            "v33-chart-abshodeh-bubble",
        ):
            self.assertIn(f'<canvas id="{canvas_id}"', page)
        self.assertNotIn("http://", page)
        self.assertNotIn("https://", page)
        for marker in self.SECRET_MARKERS:
            self.assertNotIn(marker, page)

    def test_pod_scenarios_page_fallback_is_well_formed(self) -> None:
        page = reader.render_v33_pod_scenarios_page(
            {"available": False}, home_url="/estimate/bubble-shadow"
        ).decode("utf-8")
        self.assertIn('id="pod-scenarios-root"', page)
        self.assertIn(
            'data-pod-data-url="/estimate/pod-scenarios/data.json"', page
        )
        self.assertIn('id="pod-back-link"', page)
        self.assertIn('href="/estimate/bubble-shadow"', page)
        self.assertIn(
            "هوش مصنوعی آب‌شده — در حال اتصال به مغز مرکزی V3.3", page
        )
        self.assertEqual(page.count("</script>"), 2)
        self.assertIn('id="v33-quad-charts-section"', page)
        self.assertIn("window.__v33QuadChartsBoot", page)
        for canvas_id in (
            "v33-chart-master",
            "v33-chart-herat",
            "v33-chart-xau",
            "v33-chart-abshodeh-bubble",
        ):
            self.assertIn(f'<canvas id="{canvas_id}"', page)


class JsonPayloadTests(_TempRepoCase):
    SECRET_MARKERS = ("llm_usage", "spend_usd", "openai/", "model_id")

    def test_bubble_shadow_json_active_v33_payload(self) -> None:
        payload = reader.build_v33_bubble_shadow_json(_snapshot_fixture())
        self.assertTrue(payload["available"])
        self.assertEqual(payload["status"], "ACTIVE_V33")
        self.assertEqual(payload["support_zones"], [])
        self.assertEqual(payload["resistance_zones"], [])
        self.assertEqual(list(payload["master_horizons"]), ["30m", "60m", "120m", "240m"])
        self.assertEqual(payload["master_horizons"]["60m"]["direction"], "UP")
        self.assertEqual(payload["master_horizons"]["120m"]["direction"], "DOWN")
        self.assertEqual(payload["master_horizons"]["30m"]["direction"], "ABSTAIN")
        self.assertEqual(set(payload["desks"]), {"HERAT", "XAU", "ABSHODEH"})
        for desk_key in ("HERAT", "XAU", "ABSHODEH"):
            desk = payload["desks"][desk_key]
            self.assertEqual(set(desk["pods"]), {"pod1", "pod2", "pod3", "pod4"})
            self.assertEqual(
                set(desk["desk_head"]["verdict"]), {"30", "60", "120", "240"}
            )
        self.assertEqual(payload["scorecard"]["n_settled"], 34_728)
        self.assertEqual(payload["spot"]["abshodeh_toman"], 108_900_000.0)
        self.assertEqual(payload["bubble"]["bps"], -58.29)
        serialized = json.dumps(payload, ensure_ascii=False)
        for marker in self.SECRET_MARKERS:
            self.assertNotIn(marker, serialized)

    def test_pod_scenarios_json_active_v33_payload(self) -> None:
        payload = reader.build_v33_pod_scenarios_json(
            _snapshot_fixture(xau_closed=True),
            home_url="/estimate/bubble-shadow",
        )
        self.assertTrue(payload["available"])
        self.assertEqual(payload["status"], "ACTIVE_V33")
        self.assertEqual(payload["home_url"], "/estimate/bubble-shadow")
        self.assertEqual(payload["data_url"], "/estimate/pod-scenarios/data.json")
        self.assertTrue(payload["xau_is_weekend_closed"])
        master = payload["master_brain"]
        self.assertEqual(master["model_name"], "MASTER_C4_C8_SELECTIVE")
        self.assertEqual(master["m2_model_name"], "M2_Causal_Cov_Identity")
        self.assertEqual(master["selective_gate"]["60m"]["direction"], "UP")
        self.assertEqual(master["selective_gate"]["120m"]["direction"], "DOWN")
        self.assertEqual(master["selective_gate"]["30m"]["direction"], "ABSTAIN")
        self.assertEqual(master["scorecard"]["n_settled"], 34_728)
        self.assertEqual(payload["pods"]["HERAT"].keys(), {"pod1", "pod2", "pod3", "pod4"})
        self.assertEqual(payload["desk_keys"], ["HERAT", "XAU", "ABSHODEH"])
        self.assertEqual(payload["horizon_keys"], ["30m", "60m", "120m", "240m"])
        serialized = json.dumps(payload, ensure_ascii=False)
        for marker in self.SECRET_MARKERS:
            self.assertNotIn(marker, serialized)

    def test_unavailable_json_payloads_fail_open(self) -> None:
        missing_json = REPO_ROOT / "missing-v33.json"
        missing_db = REPO_ROOT / "missing-v33.sqlite3"
        for payload in (
            reader.build_v33_bubble_shadow_json({"available": False}),
            reader.build_v33_bubble_shadow_json(
                latest_json_path=missing_json, master_db_path=missing_db
            ),
        ):
            self.assertFalse(payload["available"])
            self.assertEqual(payload["status"], "MIGRATED_TO_V33")
            self.assertTrue(payload["reason_fa"])
            self.assertEqual(payload["support_zones"], [])
            self.assertEqual(payload["resistance_zones"], [])
        for payload in (
            reader.build_v33_pod_scenarios_json({"available": False}),
            reader.build_v33_pod_scenarios_json(
                latest_json_path=missing_json, master_db_path=missing_db
            ),
        ):
            self.assertFalse(payload["available"])
            self.assertEqual(payload["status"], "MIGRATED_TO_V33")
            self.assertTrue(payload["reason_fa"])
            self.assertIn("master_brain", payload)
            self.assertEqual(payload["pods"], {})

    def test_loaded_snapshot_carries_ro_db_summary_into_json(self) -> None:
        json_path = _write_json(
            self.path("v33_master_latest.json"), _snapshot_fixture()
        )
        db_path = self.path("master_v33_brain.sqlite3")
        _create_master_db(db_path)
        payload = reader.build_v33_bubble_shadow_json(
            latest_json_path=json_path, master_db_path=db_path
        )
        self.assertTrue(payload["available"])
        self.assertEqual(payload["status"], "ACTIVE_V33")
        self.assertTrue(payload["settled_db"]["available"])
        self.assertEqual(payload["settled_db"]["total_settled"], 2)
        self.assertIsNotNone(payload["generated_at_tehran_fa"])


def _load_live_server():
    if str(APP_DIR) not in sys.path:
        sys.path.insert(0, str(APP_DIR))
    import live_server as module  # noqa: PLC0415 - intentional late import

    return module


class LiveServerIntegrationTests(_TempRepoCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.live_server = _load_live_server()

    def test_private_gold_panel_wiring_and_legacy_fallback(self) -> None:
        live_panel = self.live_server.render_private_gold_intelligence_panel(
            _snapshot_fixture()
        )
        self.assertIn('id="melted-gold-center"', live_panel)
        self.assertIn("صعودی ↑", live_panel)
        self.assertIn("۳۴,۷۲۸", live_panel)

        legacy_panel = self.live_server.render_private_gold_intelligence_panel(
            {
                "schema_version": "private_gold_intelligence/v2",
                "status": "OK",
                "fair_value": {"nowcast_fair_price_toman": 114_500_000},
            }
        )
        self.assertIn('id="melted-gold-center"', legacy_panel)
        self.assertIn(
            "هوش مصنوعی آب‌شده — در حال اتصال به مغز مرکزی V3.3", legacy_panel
        )
        self.assertNotIn("mg-drv-up", legacy_panel)
        self.assertNotIn("mg-drv-down", legacy_panel)

        disk_panel = self.live_server.render_private_gold_intelligence_panel(None)
        self.assertIn('id="melted-gold-center"', disk_panel)

    def test_bubble_shadow_panel_and_workspace_pills_wiring(self) -> None:
        snapshot = _snapshot_fixture(xau_closed=True)
        pills = self.live_server._render_workspace_bubble_shadow_pills(
            snapshot=snapshot
        )
        self.assertIn("workspace-tab-pills", pills)
        self.assertIn("سیگنال ۶۰ دقیقه", pills)
        self.assertIn("تعطیل آخر هفته", pills)

        panel = self.live_server.render_bubble_shadow_panel(
            bubble_shadow_path="/estimate/bubble-shadow",
            bubble_shadow_data_path="/estimate/bubble-shadow/data.json",
            autostart=True,
            snapshot=snapshot,
        )
        self.assertIn('id="bubble-shadow-studio"', panel)
        self.assertIn('data-bubble-shadow-autostart="1"', panel)
        self.assertIn('id="bs-timeline-heading"', panel)
        self.assertIn('id="bs-pod-scenarios-link"', panel)
        self.assertIn('href="/estimate/pod-scenarios"', panel)
        self.assertIn("میز دلار هرات", panel)
        self.assertIn("میز اونس جهانی", panel)
        self.assertIn("میز حباب آب‌شده", panel)
        self.assertIn("تعطیل آخر هفته", panel)

        fallback = self.live_server.render_bubble_shadow_panel(
            bubble_shadow_path="/bubble-shadow",
            bubble_shadow_data_path="/bubble-shadow/data.json",
            snapshot={"available": False},
        )
        self.assertIn('id="bubble-shadow-studio"', fallback)
        self.assertIn('id="bs-timeline-heading"', fallback)
        self.assertIn('id="bs-pod-scenarios-link"', fallback)
        self.assertIn(
            "هوش مصنوعی آب‌شده — در حال اتصال به مغز مرکزی V3.3", fallback
        )

    def test_pod_scenarios_renderer_wiring(self) -> None:
        page = self.live_server.render_v33_pod_scenarios_page(
            snapshot=_snapshot_fixture(),
            home_url="/estimate/bubble-shadow",
        )
        self.assertIsInstance(page, bytes)
        decoded = page.decode("utf-8")
        self.assertIn('id="pod-scenarios-root"', decoded)
        self.assertIn(
            'data-pod-data-url="/estimate/pod-scenarios/data.json"', decoded
        )
        self.assertIn("اتاق فرمان پادها و سناریوها", decoded)
        legacy_status_page = self.live_server.render_v33_pod_scenarios_status_page(
            home_url="/bubble-shadow"
        )
        self.assertIsInstance(legacy_status_page, bytes)

    def test_render_page_keeps_all_tab_markers_and_balanced_scripts(self) -> None:
        state = {
            "service_status": "RUNNING",
            "generated_at_utc": "2026-12-04T10:00:00Z",
            "settlements": {},
        }
        page = self.live_server.render_page(
            state,
            page="bubble_shadow",
            home_path="/estimate",
            gold_intel_path="/estimate/gold-intelligence",
            charts_path="/estimate/charts",
            charts_data_path="/estimate/charts/data.json",
            bubble_shadow_path="/estimate/bubble-shadow",
            bubble_shadow_data_path="/estimate/bubble-shadow/data.json",
        ).decode("utf-8")
        for marker in (
            'id="melted-gold-center"',
            'class="mg-root"',
            'id="bubble-shadow-studio"',
            'class="bs-shell"',
            'data-bubble-shadow-path="/estimate/bubble-shadow"',
            'data-bubble-shadow-data-path="/estimate/bubble-shadow/data.json"',
            'data-bubble-shadow-autostart="1"',
            'id="bs-timeline-heading"',
            'id="bs-pod-scenarios-link"',
            "workspace-bubble-shadow-pills",
            "minmax(230px, 1fr)",
        ):
            self.assertIn(marker, page)
        self.assertNotIn("http://", page)
        self.assertNotIn("https://", page)
        self.assertEqual(page.count("<script>"), page.count("</script>"))


class QuadChartsEmbeddingTests(unittest.TestCase):
    SECRET_MARKERS = ("llm_usage", "spend_usd", "openai/", "model_id")
    CANVAS_IDS = (
        "v33-chart-herat",
        "v33-chart-xau",
        "v33-chart-abshodeh-bubble",
        "v33-chart-master",
    )

    def _snapshot(self, **kwargs) -> dict:
        kwargs.setdefault(
            "generated_at", datetime(2026, 12, 17, 10, 0, tzinfo=timezone.utc)
        )
        return _snapshot_fixture(**kwargs)

    def test_bubble_shadow_panel_embeds_quad_charts_section(self) -> None:
        panel = reader.render_v33_bubble_shadow_panel(
            self._snapshot(),
            bubble_shadow_path="/estimate/bubble-shadow",
            bubble_shadow_data_path="/estimate/bubble-shadow/data.json",
            autostart=True,
        )
        self.assertIn('id="v33-quad-charts-section"', panel)
        self.assertIn('id="v33-quad-charts-grid"', panel)
        self.assertIn(
            'data-v33-quad-data-path="/estimate/bubble-shadow/data.json"', panel
        )
        self.assertIn('data-v33-quad-autostart="1"', panel)
        self.assertIn('data-v33-quad-horizon="60m"', panel)
        self.assertIn('data-v33-quad-hours="48"', panel)
        self.assertIn('data-v33-quad-bubble-unit="toman"', panel)
        for canvas_id in self.CANVAS_IDS:
            self.assertIn(f'<canvas id="{canvas_id}"', panel)
        positions = [panel.index(f'id="{canvas_id}"') for canvas_id in self.CANVAS_IDS]
        self.assertEqual(positions, sorted(positions))
        self.assertIn('id="v33-quad-fullscreen-btn"', panel)
        self.assertIn("بدون قیمت", panel)
        # Pure HTML fragment: the existing refresh script stays the only script.
        self.assertEqual(panel.count("<script>"), 1)

        fallback = reader.render_v33_bubble_shadow_panel(
            {"available": False},
            bubble_shadow_data_path="/bubble-shadow/data.json",
            autostart=False,
        )
        self.assertIn('id="v33-quad-charts-section"', fallback)
        self.assertIn('data-v33-quad-autostart="0"', fallback)
        for canvas_id in self.CANVAS_IDS:
            self.assertIn(f'<canvas id="{canvas_id}"', fallback)

    def test_gold_panel_and_fallback_carry_quad_charts_cta(self) -> None:
        live = reader.render_v33_gold_intelligence_panel(self._snapshot())
        fallback = reader.render_v33_gold_intelligence_panel({"available": False})
        for chunk in (live, fallback):
            self.assertIn(
                '<a class="mg-v33-charts-cta" href="#bubble-shadow">', chunk
            )
            self.assertIn(
                "مشاهده نمودار ۴ بخشی عملکرد و پیش‌بینی V3.3 ↗", chunk
            )

    def test_pod_page_and_fallback_embed_quad_css_js_and_canvases(self) -> None:
        pages = (
            reader.render_v33_pod_scenarios_page(
                self._snapshot(), home_url="/estimate/bubble-shadow"
            ).decode("utf-8"),
            reader.render_v33_pod_scenarios_page(
                {"available": False}, home_url="/estimate/bubble-shadow"
            ).decode("utf-8"),
        )
        for page in pages:
            self.assertIn('id="v33-quad-charts-section"', page)
            self.assertIn('id="v33-quad-charts-grid"', page)
            self.assertIn(
                'data-v33-quad-data-path="/estimate/pod-scenarios/data.json"',
                page,
            )
            self.assertIn('data-v33-quad-autostart="1"', page)
            for canvas_id in self.CANVAS_IDS:
                self.assertIn(f'<canvas id="{canvas_id}"', page)
            positions = [
                page.index(f'<canvas id="{canvas_id}"')
                for canvas_id in self.CANVAS_IDS
            ]
            self.assertEqual(positions, sorted(positions))
            self.assertIn("بدون قیمت", page)
            # Unified full-screen stacked chart CSS is embedded in the standalone page.
            self.assertIn("flex-direction: column", page)
            self.assertIn(".is-v33-fullscreen", page)
            self.assertIn("@media (max-width: 900px)", page)
            self.assertIn("min-height: 110px", page)
            self.assertNotIn("repeat(2, minmax(0, 1fr))", page)
            self.assertIn('id="v33-quad-fullscreen-btn"', page)
            # Quad chart JS is embedded in the standalone page.
            self.assertIn("window.__v33QuadChartsBoot", page)
            self.assertIn("devicePixelRatio", page)
            self.assertIn("shared_time_range", page)
            self.assertEqual(page.count("<script>"), 2)
            self.assertEqual(page.count("</script>"), 2)
            self.assertNotIn("http://", page)
            self.assertNotIn("https://", page)
            for marker in self.SECRET_MARKERS:
                self.assertNotIn(marker, page)


class QuadChartsLivePageTests(unittest.TestCase):
    CANVAS_IDS = QuadChartsEmbeddingTests.CANVAS_IDS

    @classmethod
    def setUpClass(cls) -> None:
        cls.live_server = _load_live_server()

    def test_render_page_embeds_quad_charts_assets_and_tab_boot(self) -> None:
        state = {
            "service_status": "RUNNING",
            "generated_at_utc": "2026-12-04T10:00:00Z",
            "settlements": {},
        }
        page = self.live_server.render_page(
            state,
            page="bubble_shadow",
            home_path="/estimate",
            gold_intel_path="/estimate/gold-intelligence",
            charts_path="/estimate/charts",
            charts_data_path="/estimate/charts/data.json",
            bubble_shadow_path="/estimate/bubble-shadow",
            bubble_shadow_data_path="/estimate/bubble-shadow/data.json",
        ).decode("utf-8")
        self.assertIn('id="v33-quad-charts-section"', page)
        self.assertIn('id="v33-quad-charts-grid"', page)
        for canvas_id in self.CANVAS_IDS:
            self.assertIn(f'<canvas id="{canvas_id}"', page)
        positions = [
            page.index(f'<canvas id="{canvas_id}"') for canvas_id in self.CANVAS_IDS
        ]
        self.assertEqual(positions, sorted(positions))
        self.assertIn(
            'data-v33-quad-data-path="/estimate/bubble-shadow/data.json"', page
        )
        self.assertIn('data-v33-quad-autostart="1"', page)
        self.assertIn("flex-direction: column", page)
        self.assertIn(".is-v33-fullscreen", page)
        self.assertIn("min-height: 110px", page)
        grid_css = page.split("#v33-quad-charts-grid {")[1].split("}")[0]
        self.assertIn("flex-direction: column", grid_css)
        self.assertNotIn("repeat(2, minmax(0, 1fr))", grid_css)
        self.assertIn('id="v33-quad-fullscreen-btn"', page)
        self.assertIn("window.__v33QuadChartsBoot", page)
        self.assertIn("__v33QuadChartsBoot", page)
        self.assertIn("mg-v33-charts-cta", page)
        self.assertNotIn("http://", page)
        self.assertNotIn("https://", page)
        self.assertEqual(page.count("<script>"), page.count("</script>"))

    def test_live_server_query_parsing_is_defensive(self) -> None:
        parse = self.live_server._v33_quad_chart_query_params
        self.assertEqual(
            parse({"horizon": ["120m"], "hours": ["72"], "bubble_unit": ["bps"]}),
            {"horizon": "120m", "hours": 72, "bubble_unit": "bps"},
        )
        self.assertEqual(
            parse({"horizon": ["bad"], "hours": ["oops"], "bubble_unit": ["<x>"]}),
            {"horizon": "60m", "hours": 48, "bubble_unit": "toman"},
        )
        self.assertEqual(
            parse(
                {"horizon": ["999m"], "hours": ["999"], "bubble_unit": ["BPS"]}
            ),
            {"horizon": "60m", "hours": 168, "bubble_unit": "bps"},
        )
        self.assertEqual(parse({"hours": ["1"]})["hours"], 6)
        self.assertEqual(
            parse(None),
            {"horizon": "60m", "hours": 48, "bubble_unit": "toman"},
        )


if __name__ == "__main__":
    unittest.main()








