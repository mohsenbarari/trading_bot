"""Tests for the read-only 48h Bubble Shadow Timeline dashboard tab & reader."""

from __future__ import annotations

from email.message import Message
import gzip
import io
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest import mock

from core.market_intelligence.bubble_shadow_dashboard_reader import (
    build_bubble_shadow_timeline_document,
    load_bubble_shadow_tab_pills,
)


def _create_shadow_db(db_path: Path, *, now_epoch: int) -> None:
    conn = sqlite3.connect(db_path)
    conn.executescript(
        """
        CREATE TABLE shadow_predictions (
            bar_end_epoch INTEGER NOT NULL,
            horizon TEXT NOT NULL,
            model TEXT NOT NULL,
            bundle_id TEXT NOT NULL,
            minutes INTEGER NOT NULL,
            threshold_bps REAL NOT NULL,
            emitted_at_utc TEXT NOT NULL,
            emitted_epoch INTEGER NOT NULL,
            is_pre_maturity INTEGER NOT NULL,
            target_epoch INTEGER NOT NULL,
            crosses_overnight INTEGER NOT NULL,
            start_bubble_bps REAL NOT NULL,
            start_zone TEXT NOT NULL,
            parity_price_toman REAL NOT NULL,
            abshodeh_price_toman REAL NOT NULL,
            pred_change_bps REAL NOT NULL,
            pred_final_bps REAL NOT NULL,
            sigma_bps REAL NOT NULL,
            prob_stable REAL NOT NULL,
            prob_more_negative REAL NOT NULL,
            prob_more_positive REAL NOT NULL,
            prob_toward_parity REAL NOT NULL,
            prob_enter_positive REAL NOT NULL,
            prob_enter_negative REAL NOT NULL,
            predicted_state TEXT NOT NULL,
            top_active_patterns_json TEXT NOT NULL,
            matured_at_utc TEXT,
            matched_bar_epoch INTEGER,
            actual_final_bps REAL,
            actual_change_bps REAL,
            actual_state TEXT,
            abs_error_bps REAL,
            zero_abs_error_bps REAL,
            dir_hit INTEGER,
            brier_score REAL,
            PRIMARY KEY (bar_end_epoch, horizon, model)
        );
        CREATE TABLE shadow_runs (
            run_id INTEGER PRIMARY KEY AUTOINCREMENT,
            started_at_utc TEXT NOT NULL,
            finished_at_utc TEXT NOT NULL,
            status TEXT NOT NULL,
            bundle_id TEXT NOT NULL,
            latest_bar_epoch INTEGER,
            offers_total INTEGER,
            quotes_total INTEGER,
            inserted_rows INTEGER NOT NULL,
            settled_rows INTEGER NOT NULL,
            message TEXT
        );
        """
    )

    old_ep = now_epoch - 60 * 3600  # strictly older than 48h window
    orig1 = now_epoch - 3600        # 1h ago -> target 30m ago (matured)
    tgt1 = orig1 + 1800
    orig2 = now_epoch - 300         # 5m ago -> target 25m ahead (pending)
    tgt2 = orig2 + 1800

    # Parity = 110,000,000 -> 1 bps = 11,000 Toman
    rows = [
        # Old row (> 48h): must be filtered out of 48h timeline
        (
            old_ep, "30m", "regime_ensemble_v2", "shadow-test-1", 30, 8.0,
            "2026-12-04T06:00:00+00:00", old_ep, 1, old_ep + 1800, 0,
            -100.0, "NEGATIVE", 110_000_000.0, 108_900_000.0, 10.0, -90.0, 20.0,
            0.2, 0.1, 0.2, 0.5, 0.0, 0.0, "TOWARD_PARITY", "[]",
            "2026-12-04T06:30:00+00:00", old_ep + 1800, -85.0, 15.0, "TOWARD_PARITY",
            5.0, 15.0, 1, 0.35,
        ),
        # Recent matured 30m row: pred = -180 bps (-1,980,000 T), actual = -150 bps (-1,650,000 T) -> err = +330,000 T
        (
            orig1, "30m", "regime_ensemble_v2", "shadow-test-1", 30, 8.0,
            "2026-12-07T05:30:00+00:00", orig1, 1, tgt1, 0,
            -200.0, "NEGATIVE", 110_000_000.0, 107_800_000.0, 20.0, -180.0, 30.0,
            0.1, 0.1, 0.2, 0.6, 0.0, 0.0, "TOWARD_PARITY", "[]",
            "2026-12-07T06:00:00+00:00", tgt1, -150.0, 50.0, "TOWARD_PARITY",
            30.0, 50.0, 1, 0.25,
        ),
        # Bar at tgt1 to give exact Abshodeh/parity lookup at target time
        (
            tgt1, "30m", "regime_ensemble_v2", "shadow-test-1", 30, 8.0,
            "2026-12-07T06:00:00+00:00", tgt1, 1, tgt1 + 1800, 0,
            -150.0, "NEGATIVE", 110_000_000.0, 108_350_000.0, 10.0, -140.0, 30.0,
            0.2, 0.1, 0.2, 0.5, 0.0, 0.0, "TOWARD_PARITY", "[]",
            None, None, None, None, None, None, None, None, None,
        ),
        # Pending latest 30m row: pred = -160 bps (-1,760,000 T)
        (
            orig2, "30m", "regime_ensemble_v2", "shadow-test-1", 30, 8.0,
            "2026-12-07T06:25:00+00:00", orig2, 1, tgt2, 0,
            -170.0, "NEGATIVE", 110_000_000.0, 108_130_000.0, 10.0, -160.0, 30.0,
            0.2, 0.1, 0.2, 0.5, 0.0, 0.0, "TOWARD_PARITY", "[]",
            None, None, None, None, None, None, None, None, None,
        ),
        # Also include a 60m latest horizon row on orig2
        (
            orig2, "60m", "regime_ensemble_v2", "shadow-test-1", 60, 12.0,
            "2026-12-07T06:25:00+00:00", orig2, 1, orig2 + 3600, 0,
            -170.0, "NEGATIVE", 110_000_000.0, 108_130_000.0, 25.0, -145.0, 40.0,
            0.2, 0.1, 0.2, 0.5, 0.0, 0.0, "TOWARD_PARITY", "[]",
            None, None, None, None, None, None, None, None, None,
        ),
    ]
    conn.executemany(
        """
        INSERT INTO shadow_predictions VALUES (
            ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?
        )
        """,
        rows,
    )
    conn.execute(
        """
        INSERT INTO shadow_runs (
            started_at_utc, finished_at_utc, status, bundle_id, latest_bar_epoch,
            offers_total, quotes_total, inserted_rows, settled_rows, message
        ) VALUES (?, ?, 'OK', 'shadow-test-1', ?, 1000, 2000, 5, 2, '')
        """,
        ("2026-12-07T06:25:00+00:00", "2026-12-07T06:25:10+00:00", orig2),
    )
    conn.commit()
    conn.close()


class BubbleShadowDashboardReaderTests(unittest.TestCase):
    def test_missing_ledger_returns_unavailable_cleanly(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            missing = Path(tmp) / "nope.sqlite3"
            doc = build_bubble_shadow_timeline_document(
                {"horizon": ["30m"], "hours": ["48"]}, ledger_path=missing
            )
            self.assertFalse(doc["available"])
            self.assertEqual(doc["points"], [])
            self.assertEqual(doc["horizon"], "30m")
            self.assertEqual(doc["hours"], 48)
            self.assertEqual(load_bubble_shadow_tab_pills(missing), {})

    def test_48h_timeline_filters_old_rows_and_computes_exact_toman(self) -> None:
        now_ep = 1796625000
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db_path = root / "shadow_ledger.sqlite3"
            _create_shadow_db(db_path, now_epoch=now_ep)
            meta_path = root / "shadow_bundle_meta.json"
            meta_path.write_text(json.dumps({"bundle_id": "shadow-test-1"}), encoding="utf-8")
            lvp_path = root / "live_vs_prod_report.json"
            lvp_path.write_text(
                json.dumps(
                    {
                        "distinct_tehran_days": 3,
                        "promotion_readiness": {"status": "COLLECTING"},
                    }
                ),
                encoding="utf-8",
            )

            doc = build_bubble_shadow_timeline_document(
                {"horizon": ["30m"], "hours": ["48"], "model": ["regime_ensemble_v2"]},
                ledger_path=db_path,
                meta_path=meta_path,
                live_vs_prod_path=lvp_path,
                now_epoch=now_ep,
            )
            self.assertTrue(doc["available"])
            self.assertEqual(doc["bundle_id"], "shadow-test-1")
            self.assertEqual(doc["distinct_tehran_days"], 3)
            # 3 rows inside 48h (1 matured + 2 pending); old 60h row excluded.
            self.assertEqual(len(doc["points"]), 3)
            matured = [p for p in doc["points"] if p["status"] == "matured"]
            self.assertEqual(len(matured), 1)
            m0 = matured[0]
            self.assertEqual(m0["pred_bubble_toman"], -1_980_000)
            self.assertEqual(m0["actual_bubble_toman"], -1_650_000)
            self.assertEqual(m0["target_abshodeh_toman"], 108_350_000)
            self.assertEqual(m0["target_parity_toman"], 110_000_000)
            self.assertEqual(m0["error_toman"], 330_000)
            self.assertEqual(doc["summary"]["mae_toman"], 330_000)
            self.assertEqual(doc["summary"]["skill_pct"], 40.0)
            self.assertEqual(doc["summary"]["dir_acc"], 1.0)
            self.assertEqual(len(doc["latest_horizons"]), 2)

            pills = load_bubble_shadow_tab_pills(db_path, now_epoch=now_ep)
            self.assertTrue(pills["available"])
            self.assertEqual(pills["pred_bubble_toman"], -1_760_000)
            self.assertEqual(pills["matured_48h"], 1)


from tests.test_herat_gold_charts import _ChartsDashboardCase


class BubbleShadowDashboardServerTests(_ChartsDashboardCase):
    def test_tab4_rendering_and_data_route(self) -> None:
        page = self.live_server.render_page(
            self.state,
            page="bubble_shadow",
            home_path="/estimate",
            gold_intel_path="/estimate/gold-intelligence",
            charts_path="/estimate/charts",
            charts_data_path="/estimate/charts/data.json",
            bubble_shadow_path="/estimate/bubble-shadow",
            bubble_shadow_data_path="/estimate/bubble-shadow/data.json",
        ).decode("utf-8")

        for tab in ("coins", "gold-intel", "charts", "bubble-shadow"):
            self.assertIn(f'data-workspace-tab="{tab}"', page)
        self.assertIn('id="bubble-shadow-studio"', page)
        self.assertIn('data-bubble-shadow-autostart="1"', page)
        self.assertIn('data-bubble-shadow-data-path="/estimate/bubble-shadow/data.json"', page)
        bs_open = page.split('id="workspace-panel-bubble-shadow"')[1].split(">")[0]
        coins_open = page.split('id="workspace-panel-coins"')[1].split(">")[0]
        self.assertNotIn("hidden", bs_open)
        self.assertIn("hidden", coins_open)

        now_ep = 1796625000
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "shadow_ledger.sqlite3"
            _create_shadow_db(db_path, now_epoch=now_ep)
            with mock.patch.dict(
                os.environ, {"BUBBLE_LAB_SHADOW_LEDGER_PATH": str(db_path)}
            ):
                handler = self.handler()
                handler.headers = Message()
                handler.headers["Accept-Encoding"] = "gzip"
                handler.path = "/estimate/bubble-shadow/data.json?horizon=30m&hours=168"
                handler.do_GET()
                raw = handler.wfile.getvalue()
                if raw[:2] == b"\x1f\x8b":
                    raw = gzip.decompress(raw)
                payload = json.loads(raw.decode("utf-8"))
                self.assertTrue(payload["available"])
                self.assertEqual(payload["horizon"], "30m")

                anon_handler = self.handler(token=None)
                anon_handler._redirect = mock.Mock()
                anon_handler.path = "/bubble-shadow"
                anon_handler.do_GET()
                anon_handler._redirect.assert_called_once_with("/estimate/login")

                auth_handler = self.handler()
                auth_handler._redirect = mock.Mock()
                auth_handler.path = "/bubble-shadow"
                auth_handler.do_GET()
                auth_handler._redirect.assert_called_once_with("/estimate/bubble-shadow")


if __name__ == "__main__":
    unittest.main()
