"""Tests for the read-only 48h Bubble Shadow Timeline dashboard tab & reader."""

from __future__ import annotations

from email.message import Message
import gzip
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

from core.market_intelligence.bubble_shadow_dashboard_reader import (
    build_bubble_shadow_timeline_document,
    load_bubble_shadow_tab_pills,
    load_complementary_ta_block,
    load_ta_sr_overlay_for_series,
)
from core.market_intelligence.pod_dashboard_html import render_pod_scenarios_page
from core.market_intelligence.pod_dashboard_reader import (
    V2_POD_ORDER,
    load_pod_scenarios_payload,
)


def _insert_prediction_row(db_path: Path, row: tuple) -> None:
    """Insert a single full-width ``shadow_predictions`` row (test helper)."""

    conn = sqlite3.connect(db_path)
    try:
        conn.execute(
            "INSERT INTO shadow_predictions VALUES (" + ",".join(["?"] * 35) + ")",
            row,
        )
        conn.commit()
    finally:
        conn.close()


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
            self.assertEqual(doc["multi_model_series"], {})
            self.assertEqual(doc["multi_model_summary"], {})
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
            # Bubble bps are log-space: exact back-conversion uses expm1, not a linear scale.
            expected_pred_bub = int(round(110_000_000 * math.expm1(-180.0 / 10_000.0)))
            expected_act_bub = int(round(110_000_000 * math.expm1(-150.0 / 10_000.0)))
            self.assertEqual(expected_pred_bub, -1_962_286)
            self.assertEqual(expected_act_bub, -1_637_687)
            self.assertEqual(m0["pred_bubble_toman"], expected_pred_bub)
            self.assertEqual(m0["actual_bubble_toman"], expected_act_bub)
            self.assertEqual(m0["target_abshodeh_toman"], 108_350_000)
            self.assertEqual(m0["target_parity_toman"], 110_000_000)
            self.assertEqual(m0["error_toman"], expected_act_bub - expected_pred_bub)
            self.assertEqual(m0["error_toman"], 324_599)
            self.assertEqual(doc["summary"]["mae_toman"], 324_599)
            self.assertEqual(doc["summary"]["skill_pct"], 40.0)
            self.assertEqual(doc["summary"]["dir_acc"], 1.0)
            self.assertEqual(len(doc["latest_horizons"]), 2)
            self.assertEqual(doc["latest_horizons"][0]["pred_change_bps"], 10.0)
            self.assertIsNone(doc["latest_horizons"][0]["offer_seq_pred_bubble_toman"])

            # Insert an offer_seq_hybrid row at the latest bar and verify side-by-side comparison + joint isolation.
            _insert_prediction_row(
                db_path,
                (
                    now_ep - 300, "30m", "offer_seq_hybrid", "shadow-test-1", 30, 8.0,
                    "2026-12-07T06:25:00+00:00", now_ep - 300, 1, now_ep + 1500, 0,
                    -170.0, "NEGATIVE", 110_000_000.0, 108_130_000.0, 15.0, -155.0, 30.0,
                    0.2, 0.1, 0.2, 0.5, 0.0, 0.0, "TOWARD_PARITY", "[]",
                    None, None, None, None, None, None, None, None, None,
                ),
            )
            doc_cmp = build_bubble_shadow_timeline_document(
                {"horizon": ["30m"], "hours": ["48"], "model": ["regime_ensemble_v2"]},
                ledger_path=db_path,
                meta_path=meta_path,
                live_vs_prod_path=lvp_path,
                now_epoch=now_ep,
            )
            self.assertEqual(
                doc_cmp["latest_horizons"][0]["offer_seq_pred_bubble_toman"],
                int(round(110_000_000 * math.expm1(-155.0 / 10_000.0))),
            )
            self.assertEqual(doc_cmp["latest_horizons"][0]["offer_seq_pred_change_bps"], 15.0)
            doc_off = build_bubble_shadow_timeline_document(
                {"horizon": ["30m"], "hours": ["48"], "model": ["offer_seq_hybrid"]},
                ledger_path=db_path,
                meta_path=meta_path,
                live_vs_prod_path=lvp_path,
                now_epoch=now_ep,
            )
            self.assertTrue(all(pt["joint"] is None for pt in doc_off["points"]))
            self.assertIn("regime_ensemble_v2", doc_cmp["multi_model_series"])
            self.assertIn("offer_seq_hybrid", doc_cmp["multi_model_series"])
            self.assertEqual(len(doc_cmp["multi_model_series"]["regime_ensemble_v2"]), 3)
            self.assertEqual(len(doc_cmp["multi_model_series"]["offer_seq_hybrid"]), 1)
            expected_off_bub = int(round(110_000_000 * math.expm1(-155.0 / 10_000.0)))
            self.assertEqual(
                doc_cmp["multi_model_series"]["offer_seq_hybrid"][0]["pred_bubble_toman"],
                expected_off_bub,
            )
            self.assertEqual(
                doc_cmp["multi_model_summary"]["regime_ensemble_v2"]["mae_toman"],
                324_599,
            )
            self.assertEqual(
                doc_cmp["multi_model_summary"]["offer_seq_hybrid"]["total_points"],
                1,
            )
            self.assertEqual(
                doc_cmp["multi_model_summary"]["offer_seq_hybrid"]["latest_pred_bubble_toman"],
                expected_off_bub,
            )

            pills = load_bubble_shadow_tab_pills(db_path, now_epoch=now_ep)
            self.assertTrue(pills["available"])
            self.assertEqual(
                pills["pred_bubble_toman"],
                int(round(110_000_000 * math.expm1(-160.0 / 10_000.0))),
            )
            self.assertEqual(pills["pred_bubble_toman"], -1_745_995)
            self.assertEqual(pills["matured_48h"], 1)

            # --- window guard: origin older than cutoff must be excluded even when its
            # target_epoch still falls inside the requested window (overnight cross-window leak).
            leak_origin = now_ep - 25 * 3600
            leak_target = now_ep - 3600  # inside the 24h window
            _insert_prediction_row(
                db_path,
                (
                    leak_origin, "30m", "regime_ensemble_v2", "shadow-test-1", 30, 8.0,
                    "2026-12-06T05:25:00+00:00", leak_origin, 1, leak_target, 1,
                    -190.0, "NEGATIVE", 110_000_000.0, 107_910_000.0, 10.0, -180.0, 30.0,
                    0.2, 0.1, 0.2, 0.5, 0.0, 0.0, "TOWARD_PARITY", "[]",
                    None, None, None, None, None, None, None, None, None,
                ),
            )

            # --- sign consistency: a small positive change on a deeply negative bubble must
            # produce a positive Toman delta (no linear-conversion sign flip).
            sign_origin = now_ep - 600
            sign_parity = 110_000_000.0
            sign_absh = round(sign_parity * math.exp(-180.0 / 10_000.0))
            sign_target = sign_origin + 1800
            _insert_prediction_row(
                db_path,
                (
                    sign_origin, "30m", "regime_ensemble_v2", "shadow-test-1", 30, 8.0,
                    "2026-12-07T06:20:00+00:00", sign_origin, 1, sign_target, 0,
                    -180.0, "NEGATIVE", sign_parity, float(sign_absh), 0.5, -179.5, 20.0,
                    0.2, 0.1, 0.2, 0.5, 0.0, 0.0, "TOWARD_PARITY", "[]",
                    None, None, None, None, None, None, None, None, None,
                ),
            )

            doc_24 = build_bubble_shadow_timeline_document(
                {"horizon": ["30m"], "hours": ["24"], "model": ["regime_ensemble_v2"]},
                ledger_path=db_path,
                meta_path=meta_path,
                live_vs_prod_path=lvp_path,
                now_epoch=now_ep,
            )
            self.assertTrue(doc_24["available"])
            origins_24 = [p["origin_epoch"] for p in doc_24["points"]]
            self.assertNotIn(leak_origin, origins_24)
            self.assertIn(now_ep - 3600, origins_24)
            self.assertIn(now_ep - 300, origins_24)

            sign_pt = next(p for p in doc_24["points"] if p["origin_epoch"] == sign_origin)
            self.assertEqual(sign_pt["origin_bubble_toman"], sign_absh - 110_000_000)
            self.assertEqual(sign_pt["pred_change_bps"], 0.5)
            self.assertGreater(sign_pt["pred_change_toman"], 0)
            self.assertEqual(
                sign_pt["pred_change_toman"],
                sign_pt["pred_bubble_toman"] - sign_pt["origin_bubble_toman"],
            )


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
        # Tab 4 chart now compresses overnight session gaps and labels the timeline window
        # dynamically (24h / 48h / 168h) through the heading id below.
        self.assertIn("makeCompressedTimeScale", page)
        self.assertIn('id="bs-timeline-heading"', page)
        self.assertIn('value="offer_seq_hybrid"', page)
        self.assertIn("isChampionModel", page)
        self.assertIn("توالی آفرها (Offer-Seq)", page)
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


    def test_offer_rent_time_10d_route_serves_chart_or_503(self) -> None:
        chart_path = self.path("offer_rent_time_10d_chart.html")
        with mock.patch.object(
            self.live_server, "DEFAULT_OFFER_RENT_TIME_CHART_PATH", chart_path
        ):
            missing = self.handler()
            missing.path = "/estimate/offer-rent-time-10d"
            missing.do_GET()
            status, content_type, _length = missing._headers.call_args.args[:3]
            self.assertEqual(status, 503)
            self.assertEqual(content_type, "text/html; charset=utf-8")
            note = missing.wfile.getvalue().decode("utf-8")
            self.assertIn("تولید نشده", note)
            self.assertIn("run_offer_rent_time_10d.py", note)

            chart_path.write_text(
                "<!DOCTYPE html><html><body><h1>rent-time</h1></body></html>",
                encoding="utf-8",
            )
            served = self.handler()
            served.path = "/estimate/offer-rent-time-10d"
            served.do_GET()
            status, content_type, _length = served._headers.call_args.args[:3]
            self.assertEqual(status, 200)
            self.assertEqual(content_type, "text/html; charset=utf-8")
            self.assertEqual(
                served._headers.call_args.kwargs.get("extra_headers"),
                {"Cache-Control": "no-store"},
            )
            self.assertIn("rent-time", served.wfile.getvalue().decode("utf-8"))

            anonymous = self.handler(token=None)
            anonymous._redirect = mock.Mock()
            anonymous.path = "/offer-rent-time-10d"
            anonymous.do_GET()
            anonymous._redirect.assert_called_once_with("/estimate/login")

            auth = self.handler()
            auth._redirect = mock.Mock()
            auth.path = "/offer-rent-time-10d"
            auth.do_GET()
            auth._redirect.assert_called_once_with("/estimate/offer-rent-time-10d")


    def test_offer_rent_time_v2_10d_route_serves_chart_or_503(self) -> None:
        chart_path = self.path("offer_rent_time_v2_10d_chart.html")
        with mock.patch.object(
            self.live_server, "DEFAULT_OFFER_RENT_TIME_V2_CHART_PATH", chart_path
        ):
            missing = self.handler()
            missing.path = "/estimate/offer-rent-time-v2-10d"
            missing.do_GET()
            status, content_type, _length = missing._headers.call_args.args[:3]
            self.assertEqual(status, 503)
            self.assertEqual(content_type, "text/html; charset=utf-8")
            note = missing.wfile.getvalue().decode("utf-8")
            self.assertIn("تولید نشده", note)
            self.assertIn("run_offer_rent_time_v2_10d.py", note)

            chart_path.write_text(
                "<!DOCTYPE html><html><body><h1>rent-time-v2</h1></body></html>",
                encoding="utf-8",
            )
            served = self.handler()
            served.path = "/estimate/offer-rent-time-v2-10d"
            served.do_GET()
            status, content_type, _length = served._headers.call_args.args[:3]
            self.assertEqual(status, 200)
            self.assertEqual(content_type, "text/html; charset=utf-8")
            self.assertEqual(
                served._headers.call_args.kwargs.get("extra_headers"),
                {"Cache-Control": "no-store"},
            )
            self.assertIn("rent-time-v2", served.wfile.getvalue().decode("utf-8"))

            anonymous = self.handler(token=None)
            anonymous._redirect = mock.Mock()
            anonymous.path = "/offer-rent-time-v2-10d"
            anonymous.do_GET()
            anonymous._redirect.assert_called_once_with("/estimate/login")

            auth = self.handler()
            auth._redirect = mock.Mock()
            auth.path = "/offer-rent-time-v2-10d"
            auth.do_GET()
            auth._redirect.assert_called_once_with("/estimate/offer-rent-time-v2-10d")

    def test_offer_rent_time_v3_gpu_10d_route_serves_chart_or_503(self) -> None:
        chart_path = self.path("offer_rent_time_v3_gpu_10d_chart.html")
        with mock.patch.object(
            self.live_server, "DEFAULT_OFFER_RENT_TIME_V3_GPU_CHART_PATH", chart_path
        ):
            missing = self.handler()
            missing.path = "/estimate/offer-rent-time-v3-gpu-10d"
            missing.do_GET()
            status, content_type, _length = missing._headers.call_args.args[:3]
            self.assertEqual(status, 503)
            self.assertEqual(content_type, "text/html; charset=utf-8")
            note = missing.wfile.getvalue().decode("utf-8")
            self.assertIn("تولید نشده", note)
            self.assertIn("run_offer_rent_time_v3_gpu_10d.py", note)

            chart_path.write_text(
                "<!DOCTYPE html><html><body><h1>rent-time-v3-gpu</h1></body></html>",
                encoding="utf-8",
            )
            served = self.handler()
            served.path = "/estimate/offer-rent-time-v3-gpu-10d"
            served.do_GET()
            status, content_type, _length = served._headers.call_args.args[:3]
            self.assertEqual(status, 200)
            self.assertEqual(content_type, "text/html; charset=utf-8")
            self.assertEqual(
                served._headers.call_args.kwargs.get("extra_headers"),
                {"Cache-Control": "no-store"},
            )
            self.assertIn("rent-time-v3-gpu", served.wfile.getvalue().decode("utf-8"))

            anonymous = self.handler(token=None)
            anonymous._redirect = mock.Mock()
            anonymous.path = "/offer-rent-time-v3-gpu-10d"
            anonymous.do_GET()
            anonymous._redirect.assert_called_once_with("/estimate/login")

            auth = self.handler()
            auth._redirect = mock.Mock()
            auth.path = "/offer-rent-time-v3-gpu-10d"
            auth.do_GET()
            auth._redirect.assert_called_once_with("/estimate/offer-rent-time-v3-gpu-10d")

    def test_herat_ta_v2_10d_route_serves_chart_or_503(self) -> None:
        chart_path = self.path("herat_ta_v2_10d_chart.html")
        with mock.patch.object(
            self.live_server, "DEFAULT_HERAT_TA_V2_CHART_PATH", chart_path
        ):
            missing = self.handler()
            missing.path = "/estimate/herat-ta-v2-10d"
            missing.do_GET()
            status, content_type, _length = missing._headers.call_args.args[:3]
            self.assertEqual(status, 503)
            self.assertEqual(content_type, "text/html; charset=utf-8")
            note = missing.wfile.getvalue().decode("utf-8")
            self.assertIn("تولید نشده", note)
            self.assertIn("run_herat_pattern_ta_v2_10d.py", note)

            chart_path.write_text(
                "<!DOCTYPE html><html><body><h1>herat-ta-v2</h1></body></html>",
                encoding="utf-8",
            )
            served = self.handler()
            served.path = "/estimate/herat-ta-v2-10d"
            served.do_GET()
            status, content_type, _length = served._headers.call_args.args[:3]
            self.assertEqual(status, 200)
            self.assertEqual(content_type, "text/html; charset=utf-8")
            self.assertEqual(
                served._headers.call_args.kwargs.get("extra_headers"),
                {"Cache-Control": "no-store"},
            )
            self.assertIn("herat-ta-v2", served.wfile.getvalue().decode("utf-8"))

            anonymous = self.handler(token=None)
            anonymous._redirect = mock.Mock()
            anonymous.path = "/herat-ta-v2-10d"
            anonymous.do_GET()
            anonymous._redirect.assert_called_once_with("/estimate/login")

            auth = self.handler()
            auth._redirect = mock.Mock()
            auth.path = "/herat-ta-v2-10d"
            auth.do_GET()
            auth._redirect.assert_called_once_with("/estimate/herat-ta-v2-10d")


POD_LEDGER_SCHEMA = """
CREATE TABLE scenario_forecasts (
    tick_epoch INTEGER NOT NULL,
    horizon TEXT NOT NULL,
    minutes INTEGER NOT NULL,
    target_epoch INTEGER NOT NULL,
    crosses_overnight INTEGER NOT NULL,
    origin_abshodeh_toman REAL NOT NULL,
    origin_parity_toman REAL NOT NULL,
    origin_herat_toman REAL NOT NULL,
    origin_xauusd REAL NOT NULL,
    start_bubble_bps REAL NOT NULL,
    anchor_price_toman REAL NOT NULL,
    bubble_only_price_toman REAL NOT NULL,
    dollar_implied_price_toman REAL NOT NULL,
    divergence_gap_toman REAL NOT NULL,
    conflict_state TEXT NOT NULL,
    conflict_score REAL NOT NULL,
    consensus_direction TEXT NOT NULL,
    main_scenario_id TEXT NOT NULL,
    main_target_toman REAL NOT NULL,
    main_p10_toman REAL NOT NULL,
    main_p90_toman REAL NOT NULL,
    prob_main REAL NOT NULL,
    prob_alt REAL NOT NULL,
    prob_risk REAL NOT NULL,
    alt_target_toman REAL NOT NULL,
    risk_target_toman REAL NOT NULL,
    ai_mode TEXT NOT NULL,
    ai_verified INTEGER NOT NULL,
    scenarios_json TEXT NOT NULL,
    ai_narrative_json TEXT NOT NULL,
    matured_at_utc TEXT,
    matched_bar_epoch INTEGER,
    actual_abshodeh_toman REAL,
    actual_herat_toman REAL,
    actual_xauusd REAL,
    actual_ret_bps REAL,
    winning_scenario_id TEXT,
    main_hit INTEGER,
    top2_hit INTEGER,
    in_main_band INTEGER,
    scenario_brier REAL,
    anchor_abs_err_toman REAL,
    zero_abs_err_toman REAL,
    PRIMARY KEY (tick_epoch, horizon)
);
"""

_POD_FORECAST_DEFAULTS: dict = {
    "crosses_overnight": 0,
    "origin_abshodeh_toman": 113_800_000.0,
    "origin_parity_toman": 114_407_194.14,
    "origin_herat_toman": 290_500.0,
    "origin_xauusd": 3765.6,
    "start_bubble_bps": -40.042,
    "anchor_price_toman": 113_818_170.38,
    "bubble_only_price_toman": 113_813_638.93,
    "dollar_implied_price_toman": 113_813_910.53,
    "divergence_gap_toman": -271.6,
    "conflict_score": 0.0448,
    "consensus_direction": "UP",
    "main_scenario_id": "SCENARIO_A_MAIN",
    "main_target_toman": 113_825_671.49,
    "main_p10_toman": 113_371_278.2,
    "main_p90_toman": 114_281_886.0,
    "prob_main": 0.56,
    "prob_alt": 0.28,
    "prob_risk": 0.16,
    "alt_target_toman": 114_934_757.49,
    "risk_target_toman": 111_621_747.41,
    "ai_mode": "GPU_AI_VERIFIED",
    "ai_verified": 1,
    "scenarios_json": "[]",
    "ai_narrative_json": "{}",
}


def _insert_pod_forecast(conn: sqlite3.Connection, **values) -> None:
    row = dict(_POD_FORECAST_DEFAULTS)
    row.update(values)
    row.setdefault("target_epoch", int(row["tick_epoch"]) + int(row["minutes"]) * 60)
    columns = ", ".join(row)
    placeholders = ", ".join(["?"] * len(row))
    conn.execute(
        f"INSERT INTO scenario_forecasts ({columns}) VALUES ({placeholders})",
        tuple(row.values()),
    )


def _pod_horizon_block(
    horizon: str,
    minutes: int,
    *,
    now_epoch: int,
    conflict_state: str,
    conflict_label_fa: str,
    divergence_gap_toman: float,
) -> dict:
    return {
        "horizon": horizon,
        "minutes": minutes,
        "tick_epoch": now_epoch,
        "target_epoch": now_epoch + minutes * 60,
        "crosses_overnight": False,
        "origin_abshodeh_toman": 113_800_000.0,
        "origin_parity_toman": 114_407_194.14,
        "origin_herat_toman": 290_500.0,
        "origin_xauusd": 3765.6,
        "start_bubble_bps": -40.042,
        "anchor_price_toman": 113_818_170.38,
        "bubble_only_price_toman": 113_813_638.93,
        "dollar_implied_price_toman": 113_813_910.53,
        "divergence_gap_toman": divergence_gap_toman,
        "conflict_state": conflict_state,
        "conflict_label_fa": conflict_label_fa,
        "conflict_score": 0.0448,
        "consensus_direction": "UP",
        "scenarios": [
            {
                "scenario_id": "SCENARIO_A_MAIN",
                "title_fa": "ادامه صعود هم‌سو (سناریوی اصلی)",
                "probability": 0.56,
                "direction": "UP",
                "target_price_toman": 113_825_671.49,
                "expected_move_toman": 25_671.49,
                "expected_move_bps": 2.26,
                "p10_price_toman": 113_371_278.2,
                "p90_price_toman": 114_281_886.0,
                "expected_bubble_delta_bps": 0.01,
                "trigger_fa": "تثبیت قیمت بالای 114,476,850 تومان",
                "invalidation_fa": "بازگشت زیر 112,070,028 تومان",
                "rationale_fa": "حباب داخلی و دلار/اونس هم‌جهت‌اند.",
                "trader_action_fa": "خرید پله‌ای در بازگشت به حمایت.",
                "trap_warning_fa": "تله شکست کاذب مقاومت.",
                "support_pods": ["bubble_pod", "price_anchor_pod"],
            },
            {
                "scenario_id": "SCENARIO_B_ALTERNATIVE",
                "title_fa": "شکست صعودی بالای مقاومت",
                "probability": 0.28,
                "direction": "UP",
                "target_price_toman": 114_934_757.49,
                "expected_move_toman": 1_134_757.49,
                "expected_move_bps": 99.22,
                "p10_price_toman": 114_606_513.69,
                "p90_price_toman": 115_263_941.4,
                "expected_bubble_delta_bps": 0.84,
                "trigger_fa": "عبور و تثبیت بالای 114,476,850 تومان",
                "invalidation_fa": "بازگشت زیر مقاومت",
                "rationale_fa": "شکست مقاومت نزدیک فضای صعودی باز می‌کند.",
                "support_pods": ["structure_global_pod"],
            },
            {
                "scenario_id": "SCENARIO_C_RISK",
                "title_fa": "شکست نزولی زیر حمایت",
                "probability": 0.16,
                "direction": "DOWN",
                "target_price_toman": 111_621_747.41,
                "expected_move_toman": -2_178_252.59,
                "expected_move_bps": -193.27,
                "p10_price_toman": 111_274_030.28,
                "p90_price_toman": 111_970_551.11,
                "expected_bubble_delta_bps": 0.96,
                "trigger_fa": "شکست و تثبیت زیر 112,070,028 تومان",
                "invalidation_fa": "بازگشت بالای حمایت",
                "rationale_fa": "شکست حمایت ریسک ادامه نزول را بالا می‌برد.",
                "support_pods": ["herat_pod"],
            },
        ],
        "trader_note_fa": "یادداشت معامله‌گر برای این افق.",
    }


_POD_EVIDENCE = {
    "bubble_pod": {
        "start_bubble_bps": -40.042,
        "predicted_state": "TOWARD_PARITY",
        "sigma_bps": 26.669,
        "agreement_ratio": 0.4,
        "bundle_id": "shadow-test-1",
    },
    "orderflow_rent_pod": {
        "buy_sell_ratio_60m": 0.943,
        "imbalance_60m": -0.0294,
        "conditional_share_60m": 0.187,
        "burst_intensity": 0.9126,
        "offer_count_60m": 2658,
    },
    "herat_pod": {
        "tom_minus_cash_bps": 103.807,
        "tom_minus_today_bps": 0.0,
        "active_patterns": [
            {"code": "bear_usdt_gap_reopen", "title_fa": "گپ منفی تتر در بازگشایی / توقف هرات"}
        ],
        "ta_v1_rule_bps": 2.977,
        "ta_v1_ens_bps": 2.754,
        "mtf_trend_confluence": 0.0,
    },
    "structure_global_pod": {
        "xauusd_forecast_bps": -1.489,
        "xauusd_regime_fa": "رنج فشرده",
        "xauusd_rsi_14": 49.695,
        "tri_asset_alignment": 58.46,
        "zones": {
            "nearest_support": {"level": 3759.2767},
            "nearest_resistance": {"level": 3770.3589},
        },
        "abshodeh_support": [{"level": 112_070_027.52}],
        "abshodeh_resistance": [{"level": 114_476_850.09}],
        "abshodeh_levels": {
            "pdh": 113_700_000.0,
            "pdl": 112_100_000.0,
            "dist_session_vwap_bps": 27.724,
        },
    },
    "price_anchor_pod": {
        "joint_pred_toman": 113_818_170.38,
        "joint_pred_ret_bps": 1.597,
        "confluence_state": "NEUTRAL",
        "risk_gate_status": "NORMAL",
        "combination_tag": "60m_intraday_joint_v2_meta",
        "ta_tf": "15m",
        "gated_bubble_delta_bps": -0.085,
    },
    "xau_cloud_news_pod": {
        "phase": 4,
        "note_fa": "رزرو برای فاز ۴: اخبار لحظه‌ای جهانی و تحلیل کلاد اونس",
    },
}

_POD_HEALTH_FIXTURE = (
    ("bubble_pod", "پاد حباب و پاریتی", "اختلاف قیمت آبشده با پریتی", "OK", False, 145, 1.216),
    ("orderflow_rent_pod", "پاد جریان سفارش و رانت", "فشار خرید و فروش آفرها", "OK", False, 145, 36.147),
    ("herat_pod", "پاد دلار هرات (الگو + تکنیکال V2)", "الگوهای هرات و جریان تتر", "OK", False, 1345, 966.48),
    ("structure_global_pod", "پاد ساختار جهانی و اونس", "رژیم اونس و حمایت/مقاومت", "OK", False, 1345, 199.326),
    ("price_anchor_pod", "پاد لنگر قیمت (Joint V2 Meta)", "لنگر نقطه‌ای قیمت آبشده", "OK", False, 745, 0.392),
    ("xau_cloud_news_pod", "پاد رزرو اونس و اخبار (فاز ۴)", "رزرو برای فاز ۴", "RESERVED", True, 0, 0.0),
)


def _pod_bus_document(now_epoch: int) -> dict:
    health = [
        {
            "pod_name": name,
            "label_fa": label,
            "role_fa": role,
            "status": status,
            "optional": optional,
            "last_tick_epoch": now_epoch,
            "last_ok_epoch": now_epoch if status == "OK" else None,
            "freshness_sec": freshness,
            "latency_ms": latency,
            "error_msg": "",
            "version": "pod_bus_v1",
        }
        for name, label, role, status, optional, freshness, latency in _POD_HEALTH_FIXTURE
    ]
    signals = []
    for item in health:
        for horizon in ("30m", "60m", "240m"):
            signals.append(
                {
                    "schema_version": "pod_bus_v1",
                    "tick_epoch": now_epoch,
                    "pod_name": item["pod_name"],
                    "horizon": horizon,
                    "status": item["status"],
                    "direction": "DOWN" if horizon == "240m" else "UP",
                    "strength": 0.21,
                    "confidence": 0.62,
                    "pred_bps": -6.22 if horizon == "240m" else 2.11,
                    "pred_toman": -70_883.99 if horizon == "240m" else 24_032.46,
                    "regime": "STABLE",
                    "freshness_sec": item["freshness_sec"],
                    "latency_ms": item["latency_ms"],
                    "evidence": dict(_POD_EVIDENCE[item["pod_name"]]),
                }
            )
    return {
        "schema_version": "pod_bus_v1",
        "tick_epoch": now_epoch,
        "generated_at_utc": "2026-12-09T07:52:27+00:00",
        "signals": signals,
        "health": health,
    }


def _create_pod_orchestrator_dir(root: Path, *, now_epoch: int = 1796802745) -> Path:
    """Minimal but schema-faithful pod-orchestrator artifact directory."""

    root.mkdir(parents=True, exist_ok=True)
    horizons = {
        "30m": _pod_horizon_block(
            "30m",
            30,
            now_epoch=now_epoch,
            conflict_state="NEUTRAL_RANGE",
            conflict_label_fa="رنج خنثی بدون فشار ساختاری",
            divergence_gap_toman=-271.6,
        ),
        "60m": _pod_horizon_block(
            "60m",
            60,
            now_epoch=now_epoch,
            conflict_state="DIVERGENCE_BUBBLE_UP_DOLLAR_DOWN",
            conflict_label_fa="واگرایی: حباب صعودی، دلار/اونس نزولی",
            divergence_gap_toman=-51_043.55,
        ),
        "240m": _pod_horizon_block(
            "240m",
            240,
            now_epoch=now_epoch,
            conflict_state="ALIGNED_BEAR",
            conflict_label_fa="هم‌سویی نزولی حباب و دلار/اونس",
            divergence_gap_toman=59_503.0,
        ),
    }
    scenarios = {
        "schema_version": "pod_bus_v1",
        "tick_epoch": now_epoch,
        "generated_at_utc": "2026-12-09T07:52:27+00:00",
        "market_snapshot": {
            "origin_abshodeh_toman": 113_800_000.0,
            "origin_parity_toman": 114_407_194.14,
            "origin_herat_toman": 290_500.0,
            "origin_xauusd": 3765.6,
            "start_bubble_bps": -40.042,
            "anchor_price_toman": 113_818_170.38,
            "support_price_toman": 112_070_027.52,
            "resistance_price_toman": 114_476_850.09,
            "ta_v1_rule_bps": 2.977,
            "active_patterns": ["گپ منفی تتر در بازگشایی / توقف هرات"],
            "session_fa": "میان‌روز",
        },
        "pods_status": {
            "bubble_pod": "OK",
            "orderflow_rent_pod": "OK",
            "herat_pod": "OK",
            "structure_global_pod": "OK",
            "price_anchor_pod": "OK",
            "xau_cloud_news_pod": "RESERVED",
        },
        "horizons": horizons,
        "packs": [horizons["30m"], horizons["60m"], horizons["240m"]],
        "ai_mode": "GPU_AI_VERIFIED",
        "ai_verified": 1,
        "ai_model": "Qwen/Qwen2.5-3B-Instruct",
        "gpu_latency_ms": 812.5,
        "peak_vram_mib": 2225.71,
        "rejection_reasons": [],
        "headline_fa": "تصویر لحظه‌ای طلا: هم‌سویی حباب و دلار/اونس.",
        "conflict_diagnosis_fa": "بیشترین فاصله مسیر حباب و دلار کوچک است.",
        "pod_latency_ms": 123.4,
    }
    (root / "scenarios_latest.json").write_text(
        json.dumps(scenarios, ensure_ascii=False), encoding="utf-8"
    )
    (root / "pod_bus_latest.json").write_text(
        json.dumps(_pod_bus_document(now_epoch), ensure_ascii=False), encoding="utf-8"
    )
    empty_block = {
        "n": 0,
        "main_hit_rate": None,
        "top2_hit_rate": None,
        "main_band_coverage": None,
        "mean_scenario_brier": None,
        "anchor_mae_toman": None,
        "zero_mae_toman": None,
        "anchor_skill_pct": None,
        "direction_accuracy": None,
    }
    replay = {
        "generated_at_utc": "2026-12-09T07:52:27+00:00",
        "cutoff_epoch": now_epoch - 259_200,
        "horizons": ["60m", "240m"],
        "uniform_brier_baseline": 0.6667,
        "status": "OK",
        "n_rows": 3074,
        "overall": {
            "n": 3074,
            "main_hit_rate": 0.6623,
            "top2_hit_rate": 0.8634,
            "main_band_coverage": 0.7840,
            "mean_scenario_brier": 0.5598,
            "anchor_mae_toman": 462_415.21,
            "zero_mae_toman": 480_042.29,
            "anchor_skill_pct": 3.672,
            "direction_accuracy": 0.5164,
        },
        "by_horizon": {
            "60m": {
                "n": 1537,
                "main_hit_rate": 0.7996,
                "top2_hit_rate": 0.9343,
                "main_band_coverage": 0.8009,
                "mean_scenario_brier": 0.5038,
                "anchor_mae_toman": 291_382.18,
                "zero_mae_toman": 299_076.12,
                "anchor_skill_pct": 2.5726,
                "direction_accuracy": 0.5127,
            },
            "240m": {
                "n": 1537,
                "main_hit_rate": 0.5250,
                "top2_hit_rate": 0.7925,
                "main_band_coverage": 0.7671,
                "mean_scenario_brier": 0.6158,
                "anchor_mae_toman": 633_448.25,
                "zero_mae_toman": 661_008.46,
                "anchor_skill_pct": 4.1694,
                "direction_accuracy": 0.5171,
            },
        },
        "by_conflict_state": {
            "ALIGNED": {
                "n": 760,
                "main_hit_rate": 0.5053,
                "top2_hit_rate": 0.8737,
                "main_band_coverage": 0.7474,
                "mean_scenario_brier": 0.6050,
                "anchor_mae_toman": 540_083.87,
                "zero_mae_toman": 560_881.58,
                "anchor_skill_pct": 3.7080,
                "direction_accuracy": 0.5330,
            },
            "DIVERGENCE": {
                "n": 640,
                "main_hit_rate": 0.3938,
                "top2_hit_rate": 0.6984,
                "main_band_coverage": 0.7813,
                "mean_scenario_brier": 0.6634,
                "anchor_mae_toman": 589_625.25,
                "zero_mae_toman": 615_593.75,
                "anchor_skill_pct": 4.2184,
                "direction_accuracy": 0.4329,
            },
            "NEUTRAL": {
                "n": 1674,
                "main_hit_rate": 0.8363,
                "top2_hit_rate": 0.9217,
                "main_band_coverage": 0.8017,
                "mean_scenario_brier": 0.4997,
                "anchor_mae_toman": 378_518.80,
                "zero_mae_toman": 391_517.32,
                "anchor_skill_pct": 3.3200,
                "direction_accuracy": 0.6316,
            },
        },
        "conflict_mix": {
            "ALIGNED_BULL": 468,
            "ALIGNED_BEAR": 292,
            "DIVERGENCE_BUBBLE_UP_DOLLAR_DOWN": 255,
            "DIVERGENCE_BUBBLE_DOWN_DOLLAR_UP": 385,
            "NEUTRAL_RANGE": 1674,
        },
        "brier_edge_vs_uniform": 0.1069,
    }
    (root / "pod_replay_10d_report.json").write_text(
        json.dumps(replay, ensure_ascii=False), encoding="utf-8"
    )
    (root / "scoreboard.json").write_text(
        json.dumps(
            {
                "lookback_hours": 168,
                "generated_at_utc": "2026-12-09T07:52:27+00:00",
                "window_start_epoch": now_epoch - 168 * 3600,
                "settled": 0,
                "pending_matured": 0,
                "overall": dict(empty_block),
                "by_horizon": {
                    "30m": dict(empty_block),
                    "60m": dict(empty_block),
                    "240m": dict(empty_block),
                },
                "by_conflict_state": {
                    "ALIGNED": dict(empty_block),
                    "DIVERGENCE": dict(empty_block),
                    "NEUTRAL": dict(empty_block),
                },
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    conn = sqlite3.connect(root / "scenario_ledger.sqlite3")
    try:
        conn.executescript(POD_LEDGER_SCHEMA)
        _insert_pod_forecast(
            conn,
            tick_epoch=now_epoch,
            horizon="60m",
            minutes=60,
            conflict_state="DIVERGENCE_BUBBLE_UP_DOLLAR_DOWN",
            main_target_toman=113_900_000.0,
            matured_at_utc="2026-12-09T08:52:27+00:00",
            matched_bar_epoch=now_epoch + 3600,
            actual_abshodeh_toman=113_950_000.0,
            actual_ret_bps=12.4,
            winning_scenario_id="SCENARIO_A_MAIN",
            main_hit=1,
            top2_hit=1,
            in_main_band=1,
            scenario_brier=0.31,
            anchor_abs_err_toman=90_000.0,
            zero_abs_err_toman=180_000.0,
        )
        _insert_pod_forecast(
            conn,
            tick_epoch=now_epoch,
            horizon="240m",
            minutes=240,
            conflict_state="ALIGNED_BEAR",
            main_target_toman=113_757_885.34,
            matured_at_utc="2026-12-09T12:52:27+00:00",
            matched_bar_epoch=now_epoch + 14_400,
            actual_abshodeh_toman=113_400_000.0,
            actual_ret_bps=-22.0,
            winning_scenario_id="SCENARIO_C_RISK",
            main_hit=0,
            top2_hit=1,
            in_main_band=0,
            scenario_brier=0.52,
            anchor_abs_err_toman=310_000.0,
            zero_abs_err_toman=640_000.0,
        )
        _insert_pod_forecast(
            conn,
            tick_epoch=now_epoch,
            horizon="30m",
            minutes=30,
            conflict_state="NEUTRAL_RANGE",
            main_target_toman=113_809_085.19,
        )
        _insert_pod_forecast(
            conn,
            tick_epoch=now_epoch - 400 * 3600,
            horizon="60m",
            minutes=60,
            conflict_state="ALIGNED_BULL",
            matured_at_utc="2026-11-24T09:00:00+00:00",
            matched_bar_epoch=now_epoch - 400 * 3600 + 3600,
            actual_abshodeh_toman=113_000_000.0,
            actual_ret_bps=5.0,
            main_hit=1,
            top2_hit=1,
            in_main_band=1,
            scenario_brier=0.2,
            anchor_abs_err_toman=10_000.0,
            zero_abs_err_toman=20_000.0,
        )
        conn.commit()
    finally:
        conn.close()
    return root


_POD_EVIDENCE_V2 = {
    "market_regime_pod": {
        "regime_code": "CALM_RANGE",
        "regime_fa": "بازار آرام و کم‌نوسان",
        "probabilities": {
            "TREND_UP_HIGH_VOL": 0.12,
            "TREND_DOWN_HIGH_VOL": 0.08,
            "CALM_RANGE": 0.68,
            "SHOCK_DIVERGENCE": 0.12,
        },
        "vol_scale": 2.1,
        "vol_ratio": 0.936,
        "bubble_abs_z": 0.418,
        "dollar_herat_gap_bps": 18.42,
        "crosses_overnight": False,
        "contextual_pod": True,
    },
    "offer_microstructure_pod": {
        "order_flow_imbalance": 0.1842,
        "sweep_pressure": 1.423,
        "active_micro_patterns": [
            {"code": "offer_sweep_buy", "title_fa": "جاروب زنجیره‌ای آفر خرید"},
            {"code": "fast_cancel_sell", "title_fa": "قطعی سریع آفر فروش"},
        ],
        "crosses_overnight": False,
        "raw_bps": 2.412,
        "offers_in_window": 2190,
    },
    "regime_time_pod": {
        "regime_code": "CALM_RANGE",
        "regime_fa": "بازار آرام و کم‌نوسان",
        "session_block": "MIDDAY",
        "session_fa": "میان‌روز",
        "weekday_group_fa": "روزهای میانی هفته",
        "tehran_hour": 13.5,
        "eb_prior_bps": 1.842,
        "gbm_bps": 2.118,
        "sample_n": 412,
    },
    "cross_asset_leadlag_pod": {
        "xau_lead_bps": 4.118,
        "tether_herat_lead_bps": -1.352,
        "spread_z": 0.862,
        "slide_score": 0.371,
        "gbm_bps": 1.924,
        "linear_bps": 1.411,
    },
    "price_anchor_pod": {
        "joint_pred_toman": 113_818_170.38,
        "joint_pred_ret_bps": 1.597,
        "confluence_state": "NEUTRAL",
        "risk_gate_status": "NORMAL",
        "combination_tag": "60m_intraday_joint_v2_meta",
        "ta_tf": "15m",
        "gated_bubble_delta_bps": -0.085,
        "anchor_weight": 0.382,
        "joint_v2_meta": "central_meta_v2",
        "clock_prior_bps": 1.124,
        "ta_v1_rule_bps": 2.977,
    },
}

_V2_POD_HEALTH_FIXTURE = (
    ("market_regime_pod", "پاد رژیم بازار", "تشخیص روند/رنج/شوک بازار", "OK", True, 120, 18.42),
    ("offer_microstructure_pod", "پاد ریزساختار آفر", "الگوهای رابطه‌ای آفر به آفر", "OK", True, 95, 61.28),
    ("regime_time_pod", "پاد رژیم و زمان تهران", "تمایل تاریخی رژیم در سانس تهران", "OK", True, 0, 4.86),
    ("cross_asset_leadlag_pod", "پاد هم‌سویی بین‌بازاری", "لید-لگ اونس، تتر و هرات", "OK", True, 180, 71.51),
    ("bubble_pod", "پاد حباب و پاریتی", "اختلاف قیمت آبشده با پریتی", "OK", False, 145, 1.216),
    ("herat_pod", "پاد دلار هرات (الگو + تکنیکال V2)", "الگوهای هرات و جریان تتر", "OK", False, 1345, 966.48),
    ("structure_global_pod", "پاد ساختار جهانی و اونس", "رژیم اونس و حمایت/مقاومت", "OK", False, 1345, 199.326),
    ("price_anchor_pod", "پاد لنگر قیمت (Joint V2 Meta)", "لنگر نقطه‌ای قیمت آبشده", "OK", False, 745, 0.392),
    ("xau_cloud_news_pod", "پاد رزرو اونس و اخبار (فاز ۴)", "رزرو برای فاز ۴", "RESERVED", True, 0, 0.0),
)

_V2_LEARNED_WEIGHTS = {
    "30m": {
        "price_anchor_pod": 0.34,
        "bubble_pod": 0.16,
        "offer_microstructure_pod": 0.13,
        "regime_time_pod": 0.1,
        "cross_asset_leadlag_pod": 0.07,
        "herat_pod": 0.11,
        "structure_global_pod": 0.09,
    },
    "60m": {
        "price_anchor_pod": 0.38,
        "bubble_pod": 0.14,
        "offer_microstructure_pod": 0.12,
        "regime_time_pod": 0.09,
        "cross_asset_leadlag_pod": 0.07,
        "herat_pod": 0.11,
        "structure_global_pod": 0.09,
    },
    "240m": {
        "price_anchor_pod": 0.41,
        "bubble_pod": 0.12,
        "offer_microstructure_pod": 0.09,
        "regime_time_pod": 0.11,
        "cross_asset_leadlag_pod": 0.08,
        "herat_pod": 0.1,
        "structure_global_pod": 0.09,
    },
}


def _v2_pod_evidence(pod_name: str) -> dict:
    if pod_name in _POD_EVIDENCE_V2:
        return dict(_POD_EVIDENCE_V2[pod_name])
def _v2_replay_blocks() -> dict:
    """V2-only ``pod_replay_10d_report.json`` blocks (router, regimes, ablations)."""

    router = {
        "n": 3074,
        "mae_bps": 41.82,
        "rmse_bps": 96.41,
        "bias_bps": 1.12,
        "direction_accuracy": 0.5742,
        "zero_mae_bps": 45.6,
        "skill_vs_zero_pct": 8.289,
    }
    baseline = {
        "n": 3011,
        "mae_bps": 45.6,
        "rmse_bps": 101.2,
        "bias_bps": -0.42,
        "direction_accuracy": 0.5164,
        "zero_mae_bps": 45.6,
        "skill_vs_zero_pct": 0.0,
    }
    joint = {
        "n": 3074,
        "mae_bps": 40.11,
        "rmse_bps": 94.02,
        "bias_bps": 0.87,
        "direction_accuracy": 0.5881,
        "zero_mae_bps": 45.6,
        "skill_vs_zero_pct": 12.039,
    }
    ablation_pods = (
        "price_anchor_pod",
        "bubble_pod",
        "offer_microstructure_pod",
        "regime_time_pod",
        "cross_asset_leadlag_pod",
        "herat_pod",
        "structure_global_pod",
    )
    ablations = {}
    for index, pod in enumerate(ablation_pods):
        single_mae = round(52.4 + index * 1.35, 2)
        loo_mae = round(43.1 + index * 1.15, 2)
        ablations[pod] = {
            "single_pod": {**router, "mae_bps": single_mae},
            "leave_one_out": {**router, "mae_bps": loo_mae},
        }
    return {
        "schema_version": "pod_bus_v2",
        "n_v1_rows": 3011,
        "models_comparison": {
            "pod_v2_meta_router": dict(router),
            "pod_v1_baseline": dict(baseline),
            "joint_v2_meta": dict(joint),
        },
        "v2_vs_v1": {
            "pod_v2_meta_router": {**router, "meta_model_version": "central_meta_v2"},
            "pod_v1_baseline": {**baseline, "meta_model_version": "layer1_v1"},
            "joint_v2_meta": dict(joint),
            "delta": {
                "mae_bps_improvement_vs_v1": 3.78,
                "brier_improvement_vs_v1": 0.0421,
                "main_hit_rate_improvement_vs_v1": 0.0614,
                "band_coverage_improvement_vs_v1": 0.0207,
            },
        },
        "per_regime": {
            "CALM_RANGE": {
                "label_fa": "بازار آرام و کم‌نوسان",
                "scenario": {
                    "n": 1204,
                    "main_hit_rate": 0.8121,
                    "top2_hit_rate": 0.9288,
                    "main_band_coverage": 0.8021,
                    "mean_scenario_brier": 0.4982,
                    "anchor_mae_toman": 361_204.5,
                    "zero_mae_toman": 372_014.8,
                    "anchor_skill_pct": 2.9061,
                    "direction_accuracy": 0.6394,
                },
            },
            "SHOCK_DIVERGENCE": {
                "label_fa": "شوک نوسانی یا کشیدگی حباب",
                "scenario": {
                    "n": 705,
                    "main_hit_rate": 0.4322,
                    "top2_hit_rate": 0.7011,
                    "main_band_coverage": 0.7612,
                    "mean_scenario_brier": 0.6211,
                    "anchor_mae_toman": 601_402.7,
                    "zero_mae_toman": 640_811.2,
                    "anchor_skill_pct": 6.1512,
                    "direction_accuracy": 0.4318,
                },
            },
            "TREND_DOWN_HIGH_VOL": {
                "label_fa": "روند نزولی پرنوسان",
                "scenario": {
                    "n": 590,
                    "main_hit_rate": 0.5211,
                    "top2_hit_rate": 0.7902,
                    "main_band_coverage": 0.7748,
                    "mean_scenario_brier": 0.5804,
                    "anchor_mae_toman": 522_881.4,
                    "zero_mae_toman": 561_204.9,
                    "anchor_skill_pct": 6.8312,
                    "direction_accuracy": 0.5102,
                },
            },
            "TREND_UP_HIGH_VOL": {
                "label_fa": "روند صعودی پرنوسان",
                "scenario": {
                    "n": 575,
                    "main_hit_rate": 0.5872,
                    "top2_hit_rate": 0.8114,
                    "main_band_coverage": 0.7911,
                    "mean_scenario_brier": 0.5702,
                    "anchor_mae_toman": 508_112.6,
                    "zero_mae_toman": 548_902.3,
                    "anchor_skill_pct": 7.4312,
                    "direction_accuracy": 0.5221,
                },
            },
        },
        "pod_ablations": ablations,
        "learned_weights_summary": {
            "pod_order": list(ablation_pods),
            "weights_by_regime": {
                "CALM_RANGE": dict(_V2_LEARNED_WEIGHTS["60m"]),
                "SHOCK_DIVERGENCE": dict(_V2_LEARNED_WEIGHTS["30m"]),
            },
            "residual_betas_by_regime": {
                "CALM_RANGE": {
                    "price_anchor_pod": 1.0,
                    "bubble_pod": 0.184,
                    "herat_pod": 0.071,
                }
            },
            "global_weights": dict(_V2_LEARNED_WEIGHTS["60m"]),
        },
    }



    return dict(_POD_EVIDENCE[pod_name])



def _create_pod_orchestrator_v2_dir(root: Path, *, now_epoch: int = 1796802745) -> Path:
    """``pod_bus_v2`` artifact directory: 9 pods + V2 replay blocks."""

    root = _create_pod_orchestrator_dir(root, now_epoch=now_epoch)

    scenarios = json.loads((root / "scenarios_latest.json").read_text(encoding="utf-8"))
    scenarios["schema_version"] = "pod_bus_v2"
    scenarios["market_regime"] = "CALM_RANGE"
    scenarios["market_regime_fa"] = "بازار آرام و کم‌نوسان"
    scenarios["meta_model_version"] = "central_meta_v2"
    scenarios["active_micro_patterns"] = [
        "جاروب زنجیره‌ای آفر خرید",
        "قطعی سریع آفر فروش",
    ]
    scenarios["market_snapshot"]["market_regime"] = "CALM_RANGE"
    scenarios["market_snapshot"]["market_regime_fa"] = "بازار آرام و کم‌نوسان"
    scenarios["market_snapshot"]["vol_scale"] = 2.1
    for horizon in ("30m", "60m", "240m"):
        block = scenarios["horizons"][horizon]
        block["market_regime"] = "CALM_RANGE"
        block["market_regime_fa"] = "بازار آرام و کم‌نوسان"
        block["meta_model_version"] = "central_meta_v2"
        block["learned_pod_weights"] = dict(_V2_LEARNED_WEIGHTS[horizon])
        block["active_micro_patterns"] = ["جاروب زنجیره‌ای آفر خرید"]
    scenarios["packs"] = [
        scenarios["horizons"][horizon] for horizon in ("30m", "60m", "240m")
    ]
    scenarios["pods_status"] = {
        name: status
        for name, _label, _role, status, _optional, _fresh, _lat in (
            _V2_POD_HEALTH_FIXTURE
        )
    }
    (root / "scenarios_latest.json").write_text(
        json.dumps(scenarios, ensure_ascii=False), encoding="utf-8"
    )

    health = [
        {
            "pod_name": name,
            "label_fa": label,
            "role_fa": role,
            "status": status,
            "optional": optional,
            "last_tick_epoch": now_epoch,
            "last_ok_epoch": now_epoch if status == "OK" else None,
            "freshness_sec": freshness,
            "latency_ms": latency,
            "error_msg": "",
            "version": "pod_bus_v2",
        }
        for name, label, role, status, optional, freshness, latency in (
            _V2_POD_HEALTH_FIXTURE
        )
    ]
    signals = []
    for item in health:
        for horizon in ("30m", "60m", "240m"):
            signals.append(
                {
                    "schema_version": "pod_bus_v2",
                    "tick_epoch": now_epoch,
                    "pod_name": item["pod_name"],
                    "horizon": horizon,
                    "status": item["status"],
                    "direction": "DOWN" if horizon == "240m" else "UP",
                    "strength": 0.21,
                    "confidence": 0.62,
                    "pred_bps": -6.22 if horizon == "240m" else 2.11,
                    "pred_toman": -70_883.99 if horizon == "240m" else 24_032.46,
                    "regime": "CALM_RANGE",
                    "freshness_sec": item["freshness_sec"],
                    "latency_ms": item["latency_ms"],
                    "evidence": _v2_pod_evidence(item["pod_name"]),
                }
            )
    (root / "pod_bus_latest.json").write_text(
        json.dumps(
            {
                "schema_version": "pod_bus_v2",
                "tick_epoch": now_epoch,
                "generated_at_utc": "2026-12-09T07:52:27+00:00",
                "signals": signals,
                "health": health,
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    replay = json.loads(
        (root / "pod_replay_10d_report.json").read_text(encoding="utf-8")
    )
    replay.update(_v2_replay_blocks())
    (root / "pod_replay_10d_report.json").write_text(
        json.dumps(replay, ensure_ascii=False), encoding="utf-8"
    )
    return root



class PodScenariosDashboardTests(_ChartsDashboardCase):

    """Read-only Phase 3 ``/pod-scenarios`` command room route + renderer."""

    def test_pod_scenarios_route_and_data_json(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            empty_dir = Path(tmp) / "empty-pod"
            empty_dir.mkdir()
            with mock.patch.dict(
                os.environ, {"POD_ORCHESTRATOR_DIR": str(empty_dir)}
            ):
                html_handler = self.handler()
                html_handler.path = "/estimate/pod-scenarios"
                html_handler.do_GET()
                status, content_type, _length = html_handler._headers.call_args.args[:3]
                self.assertEqual(status, 200)
                self.assertEqual(content_type, "text/html; charset=utf-8")
                self.assertEqual(
                    html_handler._headers.call_args.kwargs.get("extra_headers"),
                    {"Cache-Control": "no-store"},
                )
                unavailable_html = html_handler.wfile.getvalue().decode("utf-8")
                self.assertIn(
                    "اتاق فرمان پادهای تخصصی و سناریوهای مرکزی", unavailable_html
                )
                self.assertIn('id="pod-scenarios-root"', unavailable_html)
                self.assertIn("اتاق فرمان پادها در دسترس نیست", unavailable_html)

                data_handler = self.handler()
                data_handler.path = "/estimate/pod-scenarios/data.json"
                data_handler.do_GET()
                status, content_type, _length = data_handler._headers.call_args.args[:3]
                self.assertEqual(status, 200)
                self.assertEqual(content_type, "application/json; charset=utf-8")
                unavailable_payload = json.loads(
                    data_handler.wfile.getvalue().decode("utf-8")
                )
                self.assertFalse(unavailable_payload["available"])
                self.assertTrue(unavailable_payload["reason_fa"])
                self.assertEqual(unavailable_payload["pod_dir"], str(empty_dir))
                self.assertEqual(unavailable_payload["pods"], [])

                anonymous = self.handler(token=None)
                anonymous.path = "/estimate/pod-scenarios/data.json"
                anonymous.do_GET()
                self.assertEqual(
                    anonymous.wfile.getvalue(), b'{"error":"unauthorized"}'
                )

                short = self.handler()
                short._redirect = mock.Mock()
                short.path = "/pod-scenarios"
                short.do_GET()
                short._redirect.assert_called_once_with("/estimate/pod-scenarios")

            pod_dir = _create_pod_orchestrator_dir(Path(tmp) / "pod-orchestrator")
            with mock.patch.dict(
                os.environ, {"POD_ORCHESTRATOR_DIR": str(pod_dir)}
            ):
                page_handler = self.handler()
                page_handler.path = "/estimate/pod-scenarios"
                page_handler.do_GET()
                status, content_type, _length = page_handler._headers.call_args.args[:3]
                self.assertEqual(status, 200)
                self.assertEqual(content_type, "text/html; charset=utf-8")
                page = page_handler.wfile.getvalue().decode("utf-8")
                self.assertIn("پاد حباب", page)
                self.assertIn("پاد جریان آفر و رانت", page)
                self.assertIn("پاد لنگر قیمت آبشده", page)
                self.assertIn("رزرو فاز ۴", page)
                self.assertIn('id="pod-body"', page)
                self.assertIn('id="pod-refresh-btn"', page)
                self.assertIn(
                    'data-pod-data-url="/estimate/pod-scenarios/data.json"', page
                )
                self.assertIn('id="pod-back-link"', page)
                self.assertIn('href="/estimate/bubble-shadow"', page)
                self.assertEqual(page.count("</script>"), 1)

                payload_handler = self.handler()
                payload_handler.path = "/estimate/pod-scenarios/data.json"
                payload_handler.do_GET()
                status, content_type, _length = payload_handler._headers.call_args.args[:3]
                self.assertEqual(status, 200)
                self.assertEqual(content_type, "application/json; charset=utf-8")
                self.assertEqual(
                    payload_handler._headers.call_args.kwargs.get("extra_headers"),
                    {"Cache-Control": "no-store"},
                )
                payload = json.loads(payload_handler.wfile.getvalue().decode("utf-8"))
                self.assertTrue(payload["available"])
                self.assertEqual(payload["ai_mode"], "GPU_AI_VERIFIED")
                self.assertEqual(payload["ai_verified"], 1)
                self.assertEqual(payload["ai_model"], "Qwen/Qwen2.5-3B-Instruct")
                self.assertEqual(payload["active_horizon"], "60m")
                self.assertEqual(payload["pod_dir"], str(pod_dir))
                self.assertEqual(payload["market_snapshot"]["herat_toman"], 290_500.0)

                self.assertEqual(len(payload["pods"]), 6)
                pods_by_name = {pod["pod_name"]: pod for pod in payload["pods"]}
                self.assertTrue(pods_by_name["xau_cloud_news_pod"]["reserved"])
                self.assertEqual(
                    pods_by_name["xau_cloud_news_pod"]["status"], "RESERVED"
                )
                self.assertEqual(pods_by_name["bubble_pod"]["title_fa"], "پاد حباب")
                self.assertIn("60m", pods_by_name["bubble_pod"]["horizons"])
                orderflow_bullets = pods_by_name["orderflow_rent_pod"][
                    "evidence_bullets"
                ]
                self.assertTrue(
                    any("نسبت خرید/فروش" in bullet for bullet in orderflow_bullets)
                )
                structure_bullets = pods_by_name["structure_global_pod"][
                    "evidence_bullets"
                ]
                self.assertTrue(
                    any("پیش‌بینی اونس" in bullet for bullet in structure_bullets)
                )

                horizons = payload["horizons"]
                self.assertEqual(sorted(horizons), ["240m", "30m", "60m"])
                active_block = horizons["60m"]
                self.assertTrue(active_block["conflict_is_divergence"])
                self.assertEqual(
                    active_block["conflict_label_fa"],
                    "واگرایی: حباب صعودی، دلار/اونس نزولی",
                )
                self.assertEqual(
                    [item["role"] for item in active_block["scenarios"]],
                    ["main", "alt", "risk"],
                )
                self.assertEqual(active_block["scenarios"][0]["role_label_fa"], "اصلی")
                self.assertEqual(
                    active_block["scenarios"][0]["trader_action_fa"],
                    "خرید پله‌ای در بازگشت به حمایت.",
                )

                ledger = payload["ledger"]
                self.assertTrue(ledger["available"])
                self.assertEqual(ledger["total_rows"], 3)
                self.assertEqual(ledger["settled_rows"], 2)
                self.assertAlmostEqual(ledger["main_hit_rate"], 0.5)
                self.assertAlmostEqual(ledger["band_coverage"], 0.5)
                self.assertAlmostEqual(ledger["mean_brier"], 0.415)
                self.assertAlmostEqual(ledger["anchor_mae_toman"], 200_000.0)
                self.assertAlmostEqual(ledger["zero_mae_toman"], 410_000.0)
                self.assertAlmostEqual(ledger["anchor_skill_pct"], 51.2195, places=3)
                self.assertAlmostEqual(ledger["direction_accuracy"], 0.5)
                divergence_group = ledger["aligned_vs_divergence"]["DIVERGENCE"]
                self.assertAlmostEqual(divergence_group["main_hit_rate"], 1.0)
                aligned_group = ledger["aligned_vs_divergence"]["ALIGNED"]
                self.assertAlmostEqual(aligned_group["main_hit_rate"], 0.0)
                self.assertEqual(len(ledger["recent_history"]), 2)
                self.assertEqual(
                    {row["horizon"] for row in ledger["recent_history"]},
                    {"60m", "240m"},
                )

                replay = payload["replay"]
                self.assertTrue(replay["available"])
                self.assertEqual(replay["n_rows"], 3074)
                self.assertAlmostEqual(replay["overall"]["main_hit_rate"], 0.6623)
                self.assertAlmostEqual(
                    replay["by_conflict_state"]["DIVERGENCE"]["anchor_mae_toman"],
                    589_625.25,
                )
                self.assertEqual(
                    replay["conflict_mix"]["DIVERGENCE_BUBBLE_DOWN_DOLLAR_UP"], 385
                )
                self.assertTrue(payload["scoreboard"]["available"])

        tab_page = self.live_server.render_page(
            self.state,
            page="bubble_shadow",
            charts_path="/estimate/charts",
            charts_data_path="/estimate/charts/data.json",
            bubble_shadow_path="/estimate/bubble-shadow",
            bubble_shadow_data_path="/estimate/bubble-shadow/data.json",
        ).decode("utf-8")
        self.assertIn('id="bs-pod-scenarios-link"', tab_page)
        self.assertIn('href="/estimate/pod-scenarios"', tab_page)
        self.assertIn("اتاق فرمان پادها و سناریوها", tab_page)

    def test_node_check_accepts_pod_scenarios_script(self) -> None:
        node = shutil.which("node")
        if not node:
            self.skipTest("node is not installed")
        root = Path(tempfile.mkdtemp(prefix="pod-scenarios-js-"))
        self.addCleanup(shutil.rmtree, root, True)
        with tempfile.TemporaryDirectory() as tmp:
            populated = load_pod_scenarios_payload(
                _create_pod_orchestrator_dir(Path(tmp) / "pod-orchestrator")
            )
            missing_dir = Path(tmp) / "missing-pod"
            missing_dir.mkdir()
            unavailable = load_pod_scenarios_payload(missing_dir)

        for name, payload in (
            ("pod-scenarios.js", populated),
            ("pod-scenarios-unavailable.js", unavailable),
        ):
            page = render_pod_scenarios_page(
                "/estimate/pod-scenarios/data.json",
                payload,
                home_url="/estimate/bubble-shadow",
            )
            self.assertEqual(page.count("</script>"), 1)
            script = page.split("<script>", 1)[1].split("</script>", 1)[0]
            script_path = root / name
            script_path.write_text(script, encoding="utf-8")
            result = subprocess.run(
                [node, "--check", str(script_path)],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(result.returncode, 0, f"{name}: {result.stderr}")

        sneaky = render_pod_scenarios_page(
            "/x",
            {
                "available": True,
                "headline_fa": "</script><b>bad</b>",
                "pods": [],
            },
        )
        self.assertEqual(sneaky.count("</script>"), 1)
        self.assertIn("<\\/script>", sneaky)
    def test_pod_scenarios_accepts_cloud_verified_modes_and_node_check(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pod_dir = _create_pod_orchestrator_dir(Path(tmp) / "pod-orchestrator")
            scenarios_path = pod_dir / "scenarios_latest.json"
            base = json.loads(scenarios_path.read_text(encoding="utf-8"))
            expectations = (
                (
                    "CLOUD_DEEPSEEK_VERIFIED",
                    1,
                    "cloud_deepseek",
                    "deepseek/deepseek-v4.1-flash-1017",
                ),
                ("CLOUD_GEMINI_VERIFIED", 1, "cloud_gemini", "models/gemini-4-hydrogen"),
                (
                    "CLOUD_GPT_LUNA_VERIFIED",
                    1,
                    "cloud_gpt_luna",
                    "openai/gpt-6-luna",
                ),
                (
                    "CLOUD_CLAUDE_HAIKU_VERIFIED",
                    1,
                    "cloud_claude_haiku",
                    "anthropic/claude-haiku-5.5",
                ),
                ("CLOUD_AI_VERIFIED", 1, "cloud_ai", "cloud-router"),
                ("GPU_AI_VERIFIED", 1, "local_gpu", "Qwen/Qwen2.5-3B-Instruct"),
                ("CPU_ONLY_OFFLINE", 0, "cpu", ""),
            )
            for ai_mode, verified, backend, model in expectations:
                doc = dict(base)
                doc["ai_mode"] = ai_mode
                doc["ai_verified"] = verified
                doc["ai_model"] = model
                scenarios_path.write_text(
                    json.dumps(doc, ensure_ascii=False), encoding="utf-8"
                )
                payload = load_pod_scenarios_payload(pod_dir)
                self.assertTrue(payload["available"])
                self.assertEqual(payload["ai_mode_raw"], ai_mode)
                self.assertEqual(payload["ai_backend"], backend)
                self.assertEqual(payload["ai_model"], model)
                if verified:
                    # A verified cloud mode still surfaces as verified AI.
                    self.assertEqual(payload["ai_mode"], "GPU_AI_VERIFIED")
                    self.assertEqual(payload["ai_verified"], 1)
                else:
                    self.assertEqual(payload["ai_mode"], "CPU_ONLY_OFFLINE")
                    self.assertEqual(payload["ai_verified"], 0)

            deepseek_doc = dict(base)
            deepseek_doc["ai_mode"] = "CLOUD_DEEPSEEK_VERIFIED"
            deepseek_doc["ai_verified"] = 1
            deepseek_doc["ai_model"] = "deepseek/deepseek-v4.1-flash-1017"
            deepseek_doc["gpu_latency_ms"] = 640.0
            scenarios_path.write_text(
                json.dumps(deepseek_doc, ensure_ascii=False), encoding="utf-8"
            )
            payload = load_pod_scenarios_payload(pod_dir)
            page = render_pod_scenarios_page(
                "/estimate/pod-scenarios/data.json", payload
            )
            self.assertIn("هوش مصنوعی کلود تاییدشده (DeepSeek)", page)
            self.assertIn("DeepSeek V4.1 Flash ۲۴/۷", page)
            self.assertIn("pod-deepseek-pill", page)
            self.assertIn("هوش مصنوعی کلود تاییدشده (Gemini)", page)
            self.assertIn("هوش مصنوعی کلود تاییدشده (GPT-6 Luna)", page)
            self.assertIn("هوش مصنوعی کلود تاییدشده (Claude Haiku)", page)
            self.assertIn("GPT-6 Luna ۲۴/۷", page)
            self.assertIn("Claude Haiku 5.5 ۲۴/۷", page)
            self.assertIn("هوش مصنوعی کلود تاییدشده ۲۴/۷", page)
            self.assertIn("هوش مصنوعی GPU تاییدشده (RTX 3050 Ti)", page)
            self.assertIn("حالت پایدار CPU ۲۴/۷", page)
            self.assertIn("تاخیر AI: ", page)
            self.assertEqual(page.count("</script>"), 1)

            node = shutil.which("node")
            if not node:
                return
            script = page.split("<script>", 1)[1].split("</script>", 1)[0]
            script_path = Path(tmp) / "pod-cloud-modes.js"
            script_path.write_text(script, encoding="utf-8")
            result = subprocess.run(
                [node, "--check", str(script_path)],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(result.returncode, 0, result.stderr)

    def test_pod_scenarios_shadow_bubble_second_opinion_and_postmortem(self) -> None:
        shadow_doc = {
            "available": True,
            "last_run_utc": "2026-12-16T08:00:00+00:00",
            "latest_by_role": {
                "claude_haiku": {
                    "pred_id": 7,
                    "status": "VERIFIED",
                    "model_id": "anthropic/claude-haiku-5.5",
                    "market_regime": "CALM_RANGE",
                    "ts_utc": "2026-12-16T08:00:00+00:00",
                    "est_cost_usd": 0.00021,
                    "bubble_dir_60m": "UP",
                    "bubble_delta_bps_60m": 40.0,
                    "herat_dir_60m": "UP",
                    "herat_delta_toman_60m": 1000.0,
                    "final_abshodeh_delta_toman_60m": 744827.59,
                    "confidence_60m": 0.62,
                    "parity_mismatch_bps_60m": 0.0,
                    "bubble_dir_240m": "UP",
                    "bubble_delta_bps_240m": 55.0,
                    "herat_dir_240m": "UP",
                    "herat_delta_toman_240m": 1500.0,
                    "final_abshodeh_delta_toman_240m": 1067241.38,
                    "confidence_240m": 0.55,
                    "parity_mismatch_bps_240m": 0.0,
                    "key_drivers_fa": "رشد دلار هرات",
                    "invalidation_fa": "بازگشت حباب به زیر صفر",
                    "analysis_fa": "هم‌سویی حباب و دلار هرات",
                },
                "gpt_luna": {
                    "pred_id": 8,
                    "status": "VERIFIED",
                    "model_id": "openai/gpt-6-luna",
                    "market_regime": "CALM_RANGE",
                    "ts_utc": "2026-12-16T08:00:00+00:00",
                    "est_cost_usd": 0.00019,
                    "bubble_dir_60m": "DOWN",
                    "bubble_delta_bps_60m": -100.0,
                    "herat_dir_60m": "DOWN",
                    "herat_delta_toman_60m": -5000.0,
                    "final_abshodeh_delta_toman_60m": -2724137.93,
                    "confidence_60m": 0.48,
                    "parity_mismatch_bps_60m": 0.0,
                    "bubble_dir_240m": "DOWN",
                    "bubble_delta_bps_240m": -120.0,
                    "herat_dir_240m": "DOWN",
                    "herat_delta_toman_240m": -6000.0,
                    "final_abshodeh_delta_toman_240m": -3096551.72,
                    "confidence_240m": 0.44,
                    "parity_mismatch_bps_240m": 0.0,
                    "key_drivers_fa": "فشار فروش آبشده",
                    "invalidation_fa": "عبور از مقاومت",
                    "analysis_fa": "اصلاح حباب داخلی",
                },
            },
            "recent_history": [],
            "scorecard": [
                {
                    "role": "claude_haiku",
                    "model_id": "anthropic/claude-haiku-5.5",
                    "horizon_label": "60m",
                    "total": 2,
                    "settled": 2,
                    "closed_skipped": 0,
                    "bubble_dir_hit_pct": 100.0,
                    "herat_dir_hit_pct": 50.0,
                    "abshodeh_dir_hit_pct": 100.0,
                    "mean_bubble_err_bps": 12.3,
                    "mean_herat_err_toman": 1200.0,
                    "mean_abshodeh_err_toman": 180000.0,
                    "mean_layer1_err_toman": 400000.0,
                    "beat_layer1_pct": 100.0,
                },
                {
                    "role": "gpt_luna",
                    "model_id": "openai/gpt-6-luna",
                    "horizon_label": "60m",
                    "total": 2,
                    "settled": 1,
                    "closed_skipped": 1,
                    "bubble_dir_hit_pct": 0.0,
                    "herat_dir_hit_pct": 0.0,
                    "abshodeh_dir_hit_pct": 0.0,
                    "mean_bubble_err_bps": 140.0,
                    "mean_herat_err_toman": 6100.0,
                    "mean_abshodeh_err_toman": 3320000.0,
                    "mean_layer1_err_toman": 400000.0,
                    "beat_layer1_pct": 0.0,
                },
            ],
        }

        postmortem_doc = {
            "available": True,
            "last_run_utc": "2026-12-16T09:00:00+00:00",
            "status": "OK",
            "headline_fa": "هفتهٔ پرنوسان و خطای جهت در افق ۲۴۰ دقیقه",
            "top_failure_patterns": ["خطای جهت در افق ۲۴۰ دقیقه"],
            "bubble_herat_challenger_verdict_fa": "چلنجر سایه در ۶۰ دقیقه بهتر از لایه ۱ بود",
            "xau_strategist_diagnosis_fa": "تأخیر واکنش اونس به داده‌های کلان",
            "calibration_actions": ["کاهش وزن پاد حباب در رژیم پرنوسان"],
        }

        with tempfile.TemporaryDirectory() as tmp:
            pod_dir = _create_pod_orchestrator_dir(Path(tmp) / "pod-orchestrator")
            (pod_dir / "shadow_bubble_herat_latest.json").write_text(
                json.dumps(shadow_doc, ensure_ascii=False), encoding="utf-8"
            )
            (pod_dir / "weekly_post_mortem_latest.json").write_text(
                json.dumps(postmortem_doc, ensure_ascii=False), encoding="utf-8"
            )
            payload = load_pod_scenarios_payload(pod_dir)
            self.assertTrue(payload["available"])
            self.assertTrue(payload["shadow_bubble_herat"]["available"])
            self.assertEqual(
                payload["shadow_bubble_herat"]["latest_by_role"]["claude_haiku"][
                    "pred_id"
                ],
                7,
            )
            self.assertEqual(
                payload["shadow_bubble_herat"]["last_run_utc"],
                "2026-12-16T08:00:00+00:00",
            )
            self.assertTrue(payload["weekly_post_mortem"]["available"])
            self.assertEqual(
                payload["weekly_post_mortem"]["headline_fa"],
                postmortem_doc["headline_fa"],
            )

            payload["news_intel"] = {
                "available": True,
                "counts": {},
                "budget": {"calls_today": 3, "daily_cap": 45},
                "combined_shock_multiplier": 1.1,
                "iran_news_pod": {},
                "global_macro_news_pod": {},
                "xau_strategist": {
                    "available": True,
                    "calls_today": 2,
                    "daily_cap": 22,
                    "last_run_utc": "2026-12-16T08:00:00+00:00",
                    "macro_drivers": {
                        "dxy": 99.1,
                        "us10y": 4.25,
                        "vix": 17.2,
                        "cot_mm_net_pct_oi": 21.0,
                    },
                    "snapshot": {
                        "anchor_mode": "SPOT_AND_MACRO",
                        "spot_xau_usd": 3710.0,
                        "tokenized_gold_usd": 3712.0,
                        "weekend_gap_bps": 5.0,
                        "headline_fa": "سرخط استراتژیست اونس",
                        "reasoning_fa": "دلیل استراتژیست اونس",
                        "prob_up": 0.5,
                        "prob_range": 0.3,
                        "prob_down": 0.2,
                        "priced_in_verdict": "FRESH_CATALYST",
                        "key_support_usd": 3650.0,
                        "key_resistance_usd": 3800.0,
                        "invalidation_usd": 3600.0,
                    },
                    "second_opinion": {
                        "model_id": "deepseek/deepseek-v4.1-flash-1214",
                        "agreement_state": "CONFLICT",
                        "second_bias_60m": "BEARISH",
                        "second_bias_240m": "BEARISH",
                        "second_confidence": 0.71,
                        "conflict_note_fa": "تعارض روایت خبری با ساختار فنی",
                    },
                },
                "hybrid_ai": {
                    "gemini_budget": {
                        "spend_today_usd": 0.42,
                        "daily_budget_usd": 1.15,
                        "remaining_usd": 0.73,
                        "budget_available": True,
                        "monthly_est_usd": 12.6,
                        "calls_today": 9,
                    }
                },
                "scorecard": [],
                "theme_sensitivity": [],
                "recent_feed": [],
            }

            page = render_pod_scenarios_page(
                "/estimate/pod-scenarios/data.json", payload
            )

        self.assertIn("pod-xau-neon-panel", page)
        self.assertIn("داور مستقل ثانویه (", page)
        self.assertIn("secondOpinionModelLabel", page)
        self.assertIn("DeepSeek V4.1 Flash (1214)", page)
        self.assertIn("CONFLICT", page)
        self.assertIn("یادداشت تعارض", page)
        self.assertIn("تعارض روایت خبری با ساختار فنی", page)

        self.assertIn("pod-shadow-bubble-panel", page)
        self.assertIn(
            "⚖️ رقابت سایهٔ حباب و هرات (Claude Haiku vs GPT-6 Luna vs DeepSeek V4.1 Flash vs لایه ۱)", page
        )
        self.assertIn("Claude Haiku 5.5", page)
        self.assertIn("GPT-6 Luna", page)
        self.assertIn("DeepSeek V4.1 Flash (1214)", page)
        self.assertIn("بهتر از لایه ۱", page)
        self.assertIn("گیج بودجهٔ اعتبار رایگان Gemini 4", page)

        self.assertIn("pod-weekly-postmortem-panel", page)
        self.assertIn("🧾 پست‌مورتم هفتگی (Gemini 4 Hydrogen)", page)
        self.assertIn(postmortem_doc["headline_fa"], page)
        self.assertIn(postmortem_doc["calibration_actions"][0], page)
        self.assertIn(postmortem_doc["bubble_herat_challenger_verdict_fa"], page)

        self.assertEqual(page.count("</script>"), 1)
        node = shutil.which("node")
        if not node:
            return
        script = page.split("<script>", 1)[1].split("</script>", 1)[0]
        script_dir = Path(tempfile.mkdtemp(prefix="pod-shadow-js-"))
        self.addCleanup(shutil.rmtree, script_dir, True)
        script_path = script_dir / "shadow.js"
        script_path.write_text(script, encoding="utf-8")
        result = subprocess.run(
            [node, "--check", str(script_path)],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_shadow_bubble_reader_falls_back_to_db_and_fails_open(self) -> None:
        from core.market_intelligence.shadow_bubble_herat_predictor import (
            init_shadow_bubble_schema,
        )

        with tempfile.TemporaryDirectory() as tmp:
            db_only_dir = Path(tmp) / "db-only"
            db_only_dir.mkdir()
            init_shadow_bubble_schema(db_only_dir / "shadow_bubble_herat.sqlite3")
            payload = load_pod_scenarios_payload(db_only_dir)
            self.assertTrue(payload["shadow_bubble_herat"]["available"])
            self.assertIsNone(
                payload["shadow_bubble_herat"]["latest_by_role"]["claude_haiku"]
            )
            self.assertEqual(payload["shadow_bubble_herat"]["scorecard"], [])
            self.assertFalse(payload["weekly_post_mortem"]["available"])

            empty_dir = Path(tmp) / "empty"
            empty_dir.mkdir()
            empty_payload = load_pod_scenarios_payload(empty_dir)
            self.assertFalse(empty_payload["shadow_bubble_herat"]["available"])
            self.assertFalse(empty_payload["weekly_post_mortem"]["available"])


    def test_pod_scenarios_market_closed_badge_and_script(self) -> None:
        from core.market_intelligence.pod_dashboard_reader import STATUS_LABELS_FA

        node = shutil.which("node")
        if not node:
            self.skipTest("node is not installed")
        self.assertEqual(STATUS_LABELS_FA["MARKET_CLOSED"], "بازار بسته")

        root = Path(tempfile.mkdtemp(prefix="pod-closed-js-"))
        self.addCleanup(shutil.rmtree, root, True)
        payload = {
            "available": True,
            "schema_version": "pod_bus_v2",
            "tick_epoch": 1_796_000_100,
            "generated_at_utc": "2026-12-07T20:00:00Z",
            "headline_fa": "بازار بسته است",
            "pods": [
                {
                    "pod_name": "bubble_pod",
                    "label_fa": "پاد حباب و پاریتی",
                    "status": "MARKET_CLOSED",
                    "status_fa": STATUS_LABELS_FA["MARKET_CLOSED"],
                }
            ],
            "horizons": {"60m": {"horizon": "60m", "scenarios": []}},
        }
        page = render_pod_scenarios_page(
            "/estimate/pod-scenarios/data.json",
            payload,
            home_url="/estimate/bubble-shadow",
        )
        self.assertIn("pod-status-closed", page)
        self.assertIn(".pod-status-closed", page)
        self.assertIn("MARKET_CLOSED: \"pod-status-closed\"", page)
        self.assertIn("بازار بسته", page)

        script = page.split("<script>", 1)[1].split("</script>", 1)[0]
        script_path = root / "pod-scenarios-closed.js"
        script_path.write_text(script, encoding="utf-8")
        result = subprocess.run(
            [node, "--check", str(script_path)],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_pod_scenarios_supports_v2_9pods_and_replay_blocks(self) -> None:
        repo_root = Path(__file__).resolve().parents[1]
        with tempfile.TemporaryDirectory() as tmp:
            pod_dir = _create_pod_orchestrator_v2_dir(
                Path(tmp) / "pod-orchestrator-v2"
            )
            payload = load_pod_scenarios_payload(pod_dir)

            self.assertTrue(payload["available"])
            self.assertEqual(payload["schema_version"], "pod_bus_v2")
            self.assertTrue(payload["is_v2"])
            self.assertEqual(len(payload["pods"]), 9)
            self.assertEqual(
                [pod["pod_name"] for pod in payload["pods"]], list(V2_POD_ORDER)
            )
            self.assertEqual(payload["market_regime"], "CALM_RANGE")
            self.assertEqual(payload["market_regime_fa"], "بازار آرام و کم‌نوسان")
            self.assertEqual(payload["meta_model_version"], "central_meta_v2")
            self.assertEqual(
                payload["active_micro_patterns"][0], "جاروب زنجیره‌ای آفر خرید"
            )

            weights = payload["learned_pod_weights"]
            self.assertEqual(set(weights), set(_V2_LEARNED_WEIGHTS["60m"]))
            for weight in weights.values():
                self.assertIsInstance(weight, float)
            self.assertAlmostEqual(weights["price_anchor_pod"], 0.38)

            pods_by_name = {pod["pod_name"]: pod for pod in payload["pods"]}
            self.assertAlmostEqual(
                pods_by_name["price_anchor_pod"]["learned_weight"], 0.38
            )
            self.assertEqual(pods_by_name["market_regime_pod"]["group_fa"], "زمینه‌ای")
            self.assertEqual(pods_by_name["price_anchor_pod"]["group_fa"], "مرکزی")
            self.assertTrue(pods_by_name["xau_cloud_news_pod"]["reserved"])
            self.assertEqual(
                pods_by_name["xau_cloud_news_pod"]["group_fa"], "رزرو فاز ۴"
            )
            self.assertIsNone(pods_by_name["market_regime_pod"]["learned_weight"])

            regime_bullets = pods_by_name["market_regime_pod"]["evidence_bullets"]
            self.assertTrue(
                any("رژیم فعال بازار" in bullet for bullet in regime_bullets)
            )
            micro_bullets = pods_by_name["offer_microstructure_pod"][
                "evidence_bullets"
            ]
            self.assertTrue(
                any("الگوهای خرد فعال" in bullet for bullet in micro_bullets)
            )
            self.assertEqual(
                pods_by_name["offer_microstructure_pod"]["active_micro_patterns"][0],
                "جاروب زنجیره‌ای آفر خرید",
            )
            regime_time_bullets = pods_by_name["regime_time_pod"]["evidence_bullets"]
            self.assertTrue(
                any("پیشین تجربی رژیم" in bullet for bullet in regime_time_bullets)
            )
            leadlag_bullets = pods_by_name["cross_asset_leadlag_pod"][
                "evidence_bullets"
            ]
            self.assertTrue(any("لید اونس" in bullet for bullet in leadlag_bullets))
            anchor_bullets = pods_by_name["price_anchor_pod"]["evidence_bullets"]
            self.assertTrue(
                any("وزن لنگر در متا" in bullet for bullet in anchor_bullets)
            )
            self.assertTrue(any("پیشین زمانی" in bullet for bullet in anchor_bullets))

            active_block = payload["horizons"]["60m"]
            self.assertEqual(active_block["market_regime"], "CALM_RANGE")
            self.assertEqual(active_block["meta_model_version"], "central_meta_v2")
            self.assertAlmostEqual(
                active_block["learned_pod_weights"]["bubble_pod"], 0.14
            )
            self.assertEqual(
                active_block["active_micro_patterns"], ["جاروب زنجیره‌ای آفر خرید"]
            )








            replay = payload["replay"]
            self.assertTrue(replay["available"])
            self.assertEqual(replay["schema_version"], "pod_bus_v2")
            self.assertEqual(replay["n_v1_rows"], 3011)
            self.assertAlmostEqual(
                replay["v2_vs_v1"]["pod_v2_meta_router"]["mae_bps"], 41.82
            )
            self.assertAlmostEqual(
                replay["v2_vs_v1"]["pod_v1_baseline"]["mae_bps"], 45.6
            )
            self.assertAlmostEqual(
                replay["v2_vs_v1"]["delta"]["mae_bps_improvement_vs_v1"], 3.78
            )
            self.assertEqual(
                set(replay["per_regime"]),
                {
                    "CALM_RANGE",
                    "SHOCK_DIVERGENCE",
                    "TREND_DOWN_HIGH_VOL",
                    "TREND_UP_HIGH_VOL",
                },
            )
            calm = replay["per_regime"]["CALM_RANGE"]
            self.assertEqual(calm["label_fa"], "بازار آرام و کم‌نوسان")
            self.assertEqual(calm["scenario"]["n"], 1204)
            self.assertAlmostEqual(calm["scenario"]["anchor_skill_pct"], 2.9061)
            ablations = replay["pod_ablations"]
            self.assertEqual(
                set(ablations), set(replay["learned_weights_summary"]["pod_order"])
            )
            self.assertAlmostEqual(
                ablations["price_anchor_pod"]["single_pod"]["mae_bps"], 52.4
            )
            self.assertAlmostEqual(
                ablations["price_anchor_pod"]["leave_one_out"]["mae_bps"], 43.1
            )
            self.assertAlmostEqual(
                ablations["price_anchor_pod"]["loo_delta_mae_bps"], -9.3
            )
            summary = replay["learned_weights_summary"]
            self.assertEqual(summary["pod_order"][0], "price_anchor_pod")
            self.assertAlmostEqual(summary["global_weights"]["price_anchor_pod"], 0.38)
            self.assertAlmostEqual(
                summary["residual_betas_by_regime"]["CALM_RANGE"]["bubble_pod"], 0.184
            )

            page = render_pod_scenarios_page(
                "/estimate/pod-scenarios/data.json",
                payload,
                home_url="/estimate/bubble-shadow",
            )
            self.assertEqual(page.count("</script>"), 1)
            for label in (
                "مقایسه V2 در برابر V1",
                "عملکرد به تفکیک رژیم بازار",
                "ابلیشن",
                "ΔMAE",
                "وزن متا: ",
                "pod-regime-pill",
                "pod-meta-pill",
                "پاد رژیم بازار",
            ):
                self.assertIn(label, page)
            script = page.split("<script>", 1)[1].split("</script>", 1)[0]

            node = shutil.which("node")
            if node:
                js_path = Path(tmp) / "pod-scenarios-v2.js"
                js_path.write_text(script, encoding="utf-8")
                result = subprocess.run(
                    [node, "--check", str(js_path)],
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertEqual(result.returncode, 0, result.stderr)

            guard = "\n".join(
                [
                    "import sys",
                    "BLOCKED = {'numpy', 'pandas', 'lightgbm', 'torch', 'sklearn'}",
                    "class Blocker:",
                    "    def find_spec(self, name, path=None, target=None):",
                    "        if name.split('.')[0] in BLOCKED:",
                    "            raise ImportError('blocked third-party import: ' + name)",
                    "        return None",
                    "sys.meta_path.insert(0, Blocker())",
                    "from core.market_intelligence.pod_dashboard_reader import (",
                    "    load_pod_scenarios_payload,",
                    ")",
                    "from core.market_intelligence.pod_dashboard_html import (",
                    "    render_pod_scenarios_page,",
                    ")",
                    f"payload = load_pod_scenarios_payload({str(pod_dir)!r})",
                    "page = render_pod_scenarios_page('/x/data.json', payload)",
                    "assert payload['is_v2'] is True",
                    "assert len(payload['pods']) == 9",
                    "assert page.count('</script>') == 1",
                    "print('STDLIB_ONLY_OK')",
                ]
            )
            probe = subprocess.run(
                [sys.executable, "-c", guard],
                capture_output=True,
                text=True,
                check=False,
                cwd=str(repo_root),
            )
            self.assertEqual(probe.returncode, 0, probe.stderr)
            self.assertIn("STDLIB_ONLY_OK", probe.stdout)







if __name__ == "__main__":
    unittest.main()


TA_JOINT_SCHEMA = """
CREATE TABLE joint_shadow_predictions (
    origin_epoch INTEGER NOT NULL,
    horizon TEXT NOT NULL,
    minutes INTEGER NOT NULL,
    target_epoch INTEGER NOT NULL,
    crosses_overnight INTEGER NOT NULL,
    origin_abshodeh_toman REAL NOT NULL,
    origin_parity_toman REAL NOT NULL,
    start_bubble_bps REAL NOT NULL,
    bubble_pred_change_bps REAL NOT NULL,
    bubble_only_pred_toman REAL NOT NULL,
    herat_rule_bps REAL NOT NULL,
    herat_ens_bps REAL NOT NULL,
    herat_regime TEXT NOT NULL,
    ta_fx_bps REAL NOT NULL,
    joint_pred_toman REAL NOT NULL,
    joint_pred_ret_bps REAL NOT NULL,
    confluence_state TEXT NOT NULL,
    risk_gate_status TEXT NOT NULL,
    combination_tag TEXT NOT NULL,
    matured_at_utc TEXT,
    matched_target_epoch INTEGER,
    actual_abshodeh_toman REAL,
    bubble_err_toman REAL,
    joint_err_toman REAL,
    zero_err_toman REAL,
    bubble_dir_hit INTEGER,
    joint_dir_hit INTEGER,
    PRIMARY KEY (origin_epoch, horizon)
)
"""


def _write_ta_snapshot(path: Path, *, now_epoch: int) -> None:
    support = [
        {"kind": "SWING_LOW", "level": 107_000_000.0, "touches": 3, "strength": 0.7},
        {"kind": "SWING_LOW", "level": 105_000_000.0, "touches": 2, "strength": 0.5},
    ]
    resistance = [
        {"kind": "SWING_HIGH", "level": 110_000_000.0, "touches": 4, "strength": 0.8},
        {"kind": "SWING_HIGH", "level": 112_000_000.0, "touches": 2, "strength": 0.4},
    ]
    assets = {
        "ABSHODEH_PAPER_TOMORROW|1h": {
            "asset": "ABSHODEH_PAPER_TOMORROW",
            "timeframe": "1h",
            "timestamp": now_epoch - 3600,
            "latest_close": 108_500_000.0,
            "regime": "RANGE_COMPRESSED",
            "regime_fa": "رنج فشرده",
            "trend_state": 1,
            "rsi_14": 52.3,
            "support_zones": support,
            "resistance_zones": resistance,
        },
        "HERAT_PAPER_TOMORROW|1h": {
            "asset": "HERAT_PAPER_TOMORROW",
            "timeframe": "1h",
            "timestamp": now_epoch - 3600,
            "latest_close": 100_000.0,
            "regime": "BULL_CALM",
            "regime_fa": "صعودی آرام",
            "trend_state": 2,
            "rsi_14": 61.0,
            "support_zones": [{"kind": "SWING_LOW", "level": 99_000.0}],
            "resistance_zones": [{"kind": "SWING_HIGH", "level": 102_000.0}],
        },
        "XAUUSD|1h": {
            "asset": "XAUUSD",
            "timeframe": "1h",
            "timestamp": now_epoch - 3600,
            "latest_close": 3700.0,
            "regime": "HIGH_VOL_BEAR",
            "regime_fa": "پرنوسان / نزولی",
            "trend_state": 0,
            "rsi_14": 44.0,
            "support_zones": [{"kind": "SWING_LOW", "level": 3650.0}],
            "resistance_zones": [{"kind": "SWING_HIGH", "level": 3750.0}],
        },
    }
    joint_latest = [
        {
            "horizon": "60m",
            "minutes": 60,
            "origin_epoch": now_epoch - 1800,
            "target_epoch": now_epoch + 1800,
            "crosses_overnight": False,
            "herat_regime": "RANGE_COMPRESSED",
            "herat_regime_fa": "رنج فشرده",
            "confluence_state": "ALIGNED",
            "confluence_fa": "هم‌سو (تایید دوگانه)",
            "risk_gate_status": "HIGH_CONFIDENCE",
            "risk_gate_fa": "اطمینان بالا (هم‌سو)",
            "origin_abshodeh_toman": 108_000_000.0,
            "joint_pred_toman": 108_300_000.0,
            "bubble_only_pred_toman": 108_100_000.0,
            "herat_rule_bps": 8.0,
            "herat_ens_bps": 6.0,
        },
        {
            "horizon": "240m",
            "minutes": 240,
            "origin_epoch": now_epoch - 1800,
            "target_epoch": now_epoch + 12_600,
            "crosses_overnight": True,
            "herat_regime": "BULL_CALM",
            "herat_regime_fa": "صعودی آرام",
            "confluence_state": "NEUTRAL",
            "confluence_fa": "خنثی",
            "risk_gate_status": "OVERNIGHT_CAUTION",
            "risk_gate_fa": "احتیاط: افق شبانه ۴ ساعته",
            "joint_pred_toman": 107_900_000.0,
            "bubble_only_pred_toman": 107_700_000.0,
            "herat_rule_bps": 4.0,
            "herat_ens_bps": 3.0,
        },
    ]
    path.write_text(
        json.dumps(
            {
                "bundle_id": "ta-shadow-test-1",
                "generated_at_epoch": now_epoch,
                "assets": assets,
                "joint_latest": joint_latest,
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )



def _create_ta_joint_ledger(path: Path, *, now_epoch: int) -> None:
    conn = sqlite3.connect(path)
    try:
        conn.executescript(TA_JOINT_SCHEMA)
        rows = [
            (
                now_epoch - 3600,
                "60m",
                60,
                now_epoch - 1800,
                0,
                108_000_000.0,
                110_000_000.0,
                -180.0,
                12.0,
                108_132_000.0,
                9.0,
                7.0,
                "RANGE_COMPRESSED",
                4.5,
                108_150_000.0,
                13.9,
                "ALIGNED",
                "HIGH_CONFIDENCE",
                "60m_intraday_half_herat_rule_plus_gated_bubble",
                "2026-12-07T06:00:00+00:00",
                now_epoch - 1800,
                108_120_000.0,
                -12_000.0,
                -30_000.0,
                120_000.0,
                1,
                1,
            ),
            (
                now_epoch - 900,
                "240m",
                240,
                now_epoch + 13_500,
                1,
                108_100_000.0,
                110_000_000.0,
                -170.0,
                -8.0,
                107_912_000.0,
                -6.0,
                -5.0,
                "HIGH_VOL_BEAR",
                -1.5,
                107_950_000.0,
                -13.9,
                "CONFLICTED",
                "HIGH_VOL_CAUTION",
                "240m_overnight_shrunk_025",
                None,
                None,
                None,
                None,
                None,
                None,
                None,
                None,
            ),
        ]
        conn.executemany(
            "INSERT INTO joint_shadow_predictions VALUES ("
            + ",".join(["?"] * 27)
            + ")",
            rows,
        )
        conn.commit()
    finally:
        conn.close()



class ComplementaryTABlockTests(unittest.TestCase):
    def test_complementary_ta_block_populates_and_fails_open(self) -> None:
        now_ep = 1796625000
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            snapshot = root / "ta_shadow_latest_snapshot.json"
            ledger = root / "ta_shadow_ledger.sqlite3"
            _write_ta_snapshot(snapshot, now_epoch=now_ep)
            _create_ta_joint_ledger(ledger, now_epoch=now_ep)

            block = load_complementary_ta_block(
                snapshot, ledger, hours=48, now_epoch=now_ep
            )
            self.assertTrue(block["available"])
            self.assertEqual(block["bundle_id"], "ta-shadow-test-1")
            self.assertIn("ABSHODEH_PAPER_TOMORROW|1h", block["assets"])
            self.assertIn("HERAT_PAPER_TOMORROW|1h", block["assets"])
            self.assertIn("XAUUSD|1h", block["assets"])
            abs_entry = block["assets"]["ABSHODEH_PAPER_TOMORROW|1h"]
            self.assertEqual(abs_entry["regime_fa"], "رنج فشرده")
            self.assertTrue(abs_entry["updated_jalali"])
            self.assertEqual(len(block["joint_latest"]), 2)
            horizons = {item["horizon"] for item in block["joint_latest"]}
            self.assertEqual(horizons, {"60m", "240m"})
            self.assertTrue(block["joint_latest"][0]["origin_jalali"])
            self.assertTrue(block["joint_latest"][0]["target_time"])
            self.assertEqual(block["joint_latest"][0]["joint_change_toman"], 300_000)
            self.assertEqual(block["joint_latest"][0]["bubble_change_toman"], 100_000)
            self.assertEqual(block["joint_latest"][0]["ta_adjustment_toman"], 200_000)
            by_h = block["joint_series_by_horizon"]
            self.assertEqual(len(by_h["60m"]), 1)
            self.assertEqual(len(by_h["240m"]), 1)
            self.assertEqual(by_h["60m"][0]["joint_change_toman"], 150_000)
            self.assertEqual(by_h["60m"][0]["bubble_change_toman"], 132_000)
            self.assertEqual(by_h["60m"][0]["ta_adjustment_toman"], 18_000)
            self.assertTrue(by_h["60m"][0]["target_time"])
            scoreboard = block["joint_scoreboard"]
            self.assertEqual(
                scoreboard["horizons"]["60m"]["all"]["n"], 1
            )
            self.assertEqual(scoreboard["horizons"]["240m"]["all"]["n"], 0)
            self.assertIsNotNone(
                scoreboard["horizons"]["60m"]["all"]["joint_skill_pct"]
            )
            self.assertEqual(len(block["joint_points"]), 2)
            statuses = {point["horizon"]: point["status"] for point in block["joint_points"]}
            self.assertEqual(statuses["60m"], "matured")
            self.assertEqual(statuses["240m"], "pending")

            missing = load_complementary_ta_block(
                root / "missing.json", root / "missing.sqlite3", now_epoch=now_ep
            )
            self.assertEqual(missing, {"available": False})

    def test_timeline_document_carries_complementary_ta(self) -> None:
        now_ep = 1796625000
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db_path = root / "shadow_ledger.sqlite3"
            snapshot = root / "ta_snapshot.json"
            ta_ledger = root / "ta_ledger.sqlite3"
            _create_shadow_db(db_path, now_epoch=now_ep)
            _write_ta_snapshot(snapshot, now_epoch=now_ep)
            _create_ta_joint_ledger(ta_ledger, now_epoch=now_ep)

            doc = build_bubble_shadow_timeline_document(
                {"horizon": ["30m"], "hours": ["48"]},
                ledger_path=db_path,
                now_epoch=now_ep,
                ta_snapshot_path=snapshot,
                ta_ledger_path=ta_ledger,
            )
            self.assertTrue(doc["available"])
            self.assertTrue(doc["complementary_ta"]["available"])
            self.assertEqual(doc["complementary_ta"]["bundle_id"], "ta-shadow-test-1")
            self.assertTrue(all(pt["joint"] is None for pt in doc["points"]))

            conn = sqlite3.connect(ta_ledger)
            try:
                conn.execute(
                    "INSERT INTO joint_shadow_predictions VALUES ("
                    + ",".join(["?"] * 27)
                    + ")",
                    (
                        now_ep - 300,
                        "60m",
                        60,
                        now_ep + 3300,
                        0,
                        108_130_000.0,
                        110_000_000.0,
                        -170.0,
                        25.0,
                        108_405_000.0,
                        10.0,
                        8.0,
                        "RANGE_COMPRESSED",
                        5.0,
                        108_460_000.0,
                        30.5,
                        "ALIGNED",
                        "HIGH_CONFIDENCE",
                        "60m_intraday_half_herat_rule_plus_gated_bubble",
                        None,
                        None,
                        None,
                        None,
                        None,
                        None,
                        None,
                        None,
                    ),
                )
                conn.commit()
            finally:
                conn.close()

            doc_60 = build_bubble_shadow_timeline_document(
                {"horizon": ["60m"], "hours": ["48"]},
                ledger_path=db_path,
                now_epoch=now_ep,
                ta_snapshot_path=snapshot,
                ta_ledger_path=ta_ledger,
            )
            self.assertEqual(len(doc_60["points"]), 1)
            self.assertIsNotNone(doc_60["points"][0]["joint"])
            self.assertEqual(doc_60["points"][0]["joint"]["joint_pred_toman"], 108_460_000)
            self.assertIn("joint_ta", doc_60["multi_model_summary"])
            self.assertEqual(doc_60["multi_model_summary"]["joint_ta"]["total_points"], 2)
            self.assertEqual(
                doc_60["multi_model_summary"]["joint_ta"]["latest_pred_abshodeh_toman"],
                108_460_000,
            )

            empty = build_bubble_shadow_timeline_document(
                {"horizon": ["30m"], "hours": ["48"]},
                ledger_path=db_path,
                now_epoch=now_ep,
                ta_snapshot_path=root / "missing.json",
                ta_ledger_path=root / "missing.sqlite3",
            )
            self.assertEqual(empty["complementary_ta"], {"available": False})

    def test_all_three_charts_unify_actual_abshodeh_to_closed_5m_ohlcv_and_keep_pending_45m(self) -> None:
        from core.market_intelligence.bubble_shadow_dashboard_reader import (
            _load_closed_5m_abshodeh_closes,
        )

        now_ep = 1796825000
        tgt_ep = now_ep - 1800
        origin = 110_000_000.0
        closed_px = 111_500_000
        unclosed_px = 119_000_000
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            shadow_db = root / "shadow_ledger.sqlite3"
            ta_snapshot = root / "ta_shadow_latest_snapshot.json"
            ta_ledger = root / "ta_shadow_ledger.sqlite3"
            scenario_db = root / "scenario_ledger.sqlite3"
            v3_db = root / "v3_eval_ledger.sqlite3"
            ohlcv_db = root / "herat-abshodeh-ohlcv.sqlite3"

            _create_shadow_db(shadow_db, now_epoch=now_ep)
            _write_ta_snapshot(ta_snapshot, now_epoch=now_ep)
            _create_ta_joint_ledger(ta_ledger, now_epoch=now_ep)

            # Chart 1 deliberately-stale ledger actual vs a divergent target bar price.
            conn = sqlite3.connect(shadow_db)
            try:
                conn.execute(
                    "UPDATE shadow_predictions SET abshodeh_price_toman = ? "
                    "WHERE bar_end_epoch = ? AND horizon = '30m' "
                    "AND model = 'regime_ensemble_v2'",
                    (111_370_000.0, tgt_ep),
                )
                conn.commit()
            finally:
                conn.close()
            conn = sqlite3.connect(ta_ledger)
            try:
                conn.execute(
                    "UPDATE joint_shadow_predictions SET actual_abshodeh_toman = ? "
                    "WHERE horizon = '60m'",
                    (111_370_000.0,),
                )
                conn.commit()
            finally:
                conn.close()

            # Chart 2: a partial (stale) settlement value in the scenario ledger.
            conn = sqlite3.connect(scenario_db)
            try:
                conn.executescript(
                    """
                    CREATE TABLE scenario_forecasts (
                        tick_epoch INTEGER NOT NULL, horizon TEXT NOT NULL, minutes INTEGER NOT NULL,
                        target_epoch INTEGER NOT NULL, crosses_overnight INTEGER NOT NULL,
                        origin_abshodeh_toman REAL NOT NULL, origin_parity_toman REAL NOT NULL,
                        origin_herat_toman REAL NOT NULL, origin_xauusd REAL NOT NULL,
                        start_bubble_bps REAL NOT NULL, anchor_price_toman REAL NOT NULL,
                        bubble_only_price_toman REAL NOT NULL, dollar_implied_price_toman REAL NOT NULL,
                        divergence_gap_toman REAL NOT NULL, conflict_state TEXT NOT NULL,
                        conflict_score REAL NOT NULL, consensus_direction TEXT NOT NULL,
                        main_scenario_id TEXT NOT NULL, main_target_toman REAL NOT NULL,
                        main_p10_toman REAL NOT NULL, main_p90_toman REAL NOT NULL,
                        prob_main REAL NOT NULL, prob_alt REAL NOT NULL, prob_risk REAL NOT NULL,
                        alt_target_toman REAL NOT NULL, risk_target_toman REAL NOT NULL,
                        ai_mode TEXT NOT NULL, ai_verified INTEGER NOT NULL,
                        scenarios_json TEXT NOT NULL, ai_narrative_json TEXT NOT NULL,
                        matured_at_utc TEXT, matched_bar_epoch INTEGER,
                        actual_abshodeh_toman REAL, actual_herat_toman REAL,
                        actual_xauusd REAL, actual_ret_bps REAL, winning_scenario_id TEXT,
                        main_hit INTEGER, top2_hit INTEGER, in_main_band INTEGER,
                        scenario_brier REAL, anchor_abs_err_toman REAL, zero_abs_err_toman REAL,
                        PRIMARY KEY (tick_epoch, horizon)
                    )
                    """
                )
                conn.execute(
                    "INSERT INTO scenario_forecasts VALUES (" + ",".join(["?"] * 43) + ")",
                    (
                        now_ep - 3600, "60m", 60, tgt_ep, 0, origin, origin, origin * 0.99, 2650.0,
                        0.0, 100_100_000.0, 100_150_000.0, 99_950_000.0, 200_000.0,
                        "DIVERGENCE_BUBBLE_UP_DOLLAR_DOWN", 0.5, "UP", "SCENARIO_A_MAIN",
                        100_120_000.0, 99_700_000.0, 100_500_000.0, 0.50, 0.30, 0.20,
                        99_950_000.0, 100_150_000.0, "GPU_AI_VERIFIED", 1, "[]", "{}",
                        "2026-12-12T12:00:00Z", tgt_ep, 111_360_000.0, origin * 0.99,
                        2651.0, 17.98, "SCENARIO_A_MAIN", 1, 1, 1, 0.25, 80_000.0, 180_000.0,
                    ),
                )
                conn.commit()
            finally:
                conn.close()


            # Chart 3: one matured V3 tick plus a 20-minute-old pending tick.
            conn = sqlite3.connect(v3_db)
            try:
                conn.executescript(
                    """
                    CREATE TABLE eval_ticks (
                        tick_epoch INTEGER NOT NULL, horizon TEXT NOT NULL,
                        origin_bar_epoch INTEGER NOT NULL, target_epoch INTEGER NOT NULL,
                        crosses_overnight INTEGER DEFAULT 0,
                        origin_abshodeh_toman REAL, market_regime TEXT,
                        xau_state TEXT, herat_state TEXT, tehran_state TEXT,
                        PRIMARY KEY (tick_epoch, horizon)
                    );
                    CREATE TABLE eval_outcomes (
                        tick_epoch INTEGER NOT NULL, horizon TEXT NOT NULL,
                        status TEXT NOT NULL DEFAULT 'PENDING',
                        abshodeh_status TEXT DEFAULT 'PENDING',
                        matched_abshodeh_bar_epoch INTEGER,
                        actual_abshodeh_toman REAL,
                        actual_abshodeh_log_bps REAL,
                        abshodeh_event TEXT,
                        PRIMARY KEY (tick_epoch, horizon)
                    );
                    CREATE TABLE eval_branch_predictions (
                        tick_epoch INTEGER NOT NULL, horizon TEXT NOT NULL,
                        branch_id TEXT NOT NULL, decision_state TEXT,
                        abstain_reason TEXT, p10_bps REAL, p50_bps REAL, p90_bps REAL,
                        prob_up REAL, prob_range REAL, prob_down REAL, confidence REAL,
                        meta_json TEXT, available INTEGER DEFAULT 1,
                        PRIMARY KEY (tick_epoch, horizon, branch_id)
                    );
                    """
                )

                def _ins_v3_tick(t_ep: int, bar_ep: int, target: int) -> None:
                    conn.execute(
                        "INSERT INTO eval_ticks (tick_epoch, horizon, origin_bar_epoch, "
                        "target_epoch, crosses_overnight, origin_abshodeh_toman, "
                        "market_regime, xau_state, herat_state, tehran_state) "
                        "VALUES (?, '60m', ?, ?, 0, ?, 'CALM_RANGE', 'OPEN', 'OPEN', 'OPEN')",
                        (t_ep, bar_ep, target, origin),
                    )
                    conn.execute(
                        "INSERT INTO eval_branch_predictions (tick_epoch, horizon, "
                        "branch_id, decision_state, abstain_reason, p10_bps, p50_bps, "
                        "p90_bps, prob_up, prob_range, prob_down, confidence, "
                        "meta_json, available) "
                        "VALUES (?, '60m', 'quant_core_4a', 'CALL_UP', '', -10.0, "
                        "12.0, 40.0, 0.55, 0.30, 0.15, 0.62, '{}', 1)",
                        (t_ep,),
                    )

                matured_tick = now_ep - 3600
                _ins_v3_tick(matured_tick, now_ep - 3600, tgt_ep)
                conn.execute(
                    "INSERT INTO eval_outcomes (tick_epoch, horizon, status, "
                    "abshodeh_status, matched_abshodeh_bar_epoch, actual_abshodeh_toman) "
                    "VALUES (?, '60m', 'SETTLED', 'SETTLED', ?, ?)",
                    (matured_tick, tgt_ep, float(closed_px)),
                )
                pending_tick = now_ep - 600
                _ins_v3_tick(pending_tick, now_ep - 600, now_ep - 1200)
                conn.execute(
                    "INSERT INTO eval_outcomes (tick_epoch, horizon, status, "
                    "abshodeh_status, matched_abshodeh_bar_epoch, actual_abshodeh_toman) "
                    "VALUES (?, '60m', 'PENDING', 'PENDING', NULL, NULL)",
                    (pending_tick,),
                )
                conn.commit()
            finally:
                conn.close()


            # Finalized closed 5m bar + a future/unclosed in-progress bar.
            conn = sqlite3.connect(ohlcv_db)
            try:
                conn.executescript(
                    """
                    CREATE TABLE rollup_bars (
                        timeframe TEXT NOT NULL, series_code TEXT NOT NULL,
                        bar_epoch INTEGER NOT NULL, open REAL NOT NULL, high REAL NOT NULL,
                        low REAL NOT NULL, close REAL NOT NULL, tick_count INTEGER NOT NULL,
                        PRIMARY KEY (timeframe, series_code, bar_epoch)
                    )
                    """
                )
                conn.executemany(
                    "INSERT INTO rollup_bars VALUES ('5m', ?, ?, ?, ?, ?, ?, 5)",
                    [
                        (
                            "ABSHODEH_PAPER_TOMORROW",
                            tgt_ep - 300,
                            float(closed_px),
                            float(closed_px),
                            float(closed_px),
                            float(closed_px),
                        ),
                        (
                            "ABSHODEH_PAPER_TOMORROW",
                            now_ep - 60,
                            float(unclosed_px),
                            float(unclosed_px),
                            float(unclosed_px),
                            float(unclosed_px),
                        ),
                    ],
                )
                conn.commit()
            finally:
                conn.close()

            closes = _load_closed_5m_abshodeh_closes(
                ohlcv_db, min_close_epoch=now_ep - 86_400, max_close_epoch=now_ep
            )
            self.assertEqual(closes.get(tgt_ep), closed_px)
            self.assertNotIn(now_ep + 240, closes)

            doc = build_bubble_shadow_timeline_document(
                {"horizon": ["30m"], "hours": ["48"]},
                ohlcv_db_path=ohlcv_db,
                now_epoch=now_ep,
                ledger_path=shadow_db,
                ta_snapshot_path=ta_snapshot,
                ta_ledger_path=ta_ledger,
                pod_signal_bus_path=root / "signal_bus.sqlite3",
                pod_scenario_ledger_path=scenario_db,
                pod_v3_eval_ledger_path=v3_db,
            )

            chart1_points = [p for p in doc["points"] if p["status"] == "matured"]
            self.assertEqual(len(chart1_points), 1)
            self.assertEqual(chart1_points[0]["target_abshodeh_toman"], closed_px)
            chart1_mm = [
                p
                for p in doc["multi_model_series"]["regime_ensemble_v2"]
                if p["status"] == "matured"
            ]
            self.assertEqual(chart1_mm[0]["target_abshodeh_toman"], closed_px)
            joint_rows = doc["complementary_ta"]["joint_series_by_horizon"]["60m"]
            self.assertTrue(joint_rows)
            self.assertEqual(joint_rows[0]["actual_abshodeh_toman"], closed_px)

            chart2_rows = doc["pod_models"]["horizons"]["60m"]["series"]["pod_v2_meta"]
            chart2_matured = [p for p in chart2_rows if p["status"] == "matured"]
            self.assertEqual(len(chart2_matured), 1)
            self.assertEqual(chart2_matured[0]["actual_abshodeh_toman"], closed_px)
            self.assertEqual(chart2_matured[0]["matched_bar_epoch"], tgt_ep)

            chart3_rows = doc["pod_v3_models"]["horizons"]["60m"]["series"]["quant_core_4a"]
            chart3_matured = [p for p in chart3_rows if p["status"] == "matured"]
            self.assertEqual(len(chart3_matured), 1)
            self.assertEqual(chart3_matured[0]["actual_abshodeh_toman"], closed_px)
            chart3_pending = [p for p in chart3_rows if p["status"] == "pending"]
            self.assertTrue(
                any(p["target_epoch"] == now_ep - 1200 for p in chart3_pending)
            )

            all_actuals = (
                [p["target_abshodeh_toman"] for p in chart1_points]
                + [p["target_abshodeh_toman"] for p in chart1_mm]
                + [p["actual_abshodeh_toman"] for p in joint_rows]
                + [p["actual_abshodeh_toman"] for p in chart2_rows]
                + [p["actual_abshodeh_toman"] for p in chart3_rows]
            )
            self.assertNotIn(unclosed_px, all_actuals)
            self.assertEqual(
                {
                    chart1_points[0]["target_abshodeh_toman"],
                    chart1_mm[0]["target_abshodeh_toman"],
                    joint_rows[0]["actual_abshodeh_toman"],
                    chart2_matured[0]["actual_abshodeh_toman"],
                    chart3_matured[0]["actual_abshodeh_toman"],
                },
                {closed_px},
            )


    def test_ta_sr_overlay_series_mapping_and_fail_open(self) -> None:
        now_ep = 1796625000
        with tempfile.TemporaryDirectory() as tmp:
            snapshot = Path(tmp) / "ta_snapshot.json"
            _write_ta_snapshot(snapshot, now_epoch=now_ep)

            abs_overlay = load_ta_sr_overlay_for_series(
                "ABSHODEH_PAPER_TOMORROW", ta_snapshot_path=snapshot
            )
            self.assertTrue(abs_overlay["available"])
            self.assertEqual(abs_overlay["asset"], "ABSHODEH_PAPER_TOMORROW")
            self.assertEqual(abs_overlay["timeframe"], "1h")
            self.assertEqual(abs_overlay["regime_fa"], "رنج فشرده")
            self.assertEqual(len(abs_overlay["support_zones"]), 2)
            self.assertEqual(len(abs_overlay["resistance_zones"]), 2)

            abs_alias = load_ta_sr_overlay_for_series(
                "ABSHODEH_CASH", ta_snapshot_path=snapshot
            )
            self.assertTrue(abs_alias["available"])
            self.assertEqual(abs_alias["asset"], "ABSHODEH_PAPER_TOMORROW")

            herat_overlay = load_ta_sr_overlay_for_series(
                "HERAT_PAPER_TOMORROW", ta_snapshot_path=snapshot
            )
            self.assertTrue(herat_overlay["available"])
            self.assertEqual(herat_overlay["asset"], "HERAT_PAPER_TOMORROW")

            xau_overlay = load_ta_sr_overlay_for_series(
                "XAUUSD", ta_snapshot_path=snapshot
            )
            self.assertTrue(xau_overlay["available"])
            self.assertEqual(xau_overlay["asset"], "XAUUSD")
            self.assertEqual(xau_overlay["regime_fa"], "پرنوسان / نزولی")

            missing = load_ta_sr_overlay_for_series(
                "ABSHODEH_CASH", ta_snapshot_path=Path(tmp) / "nope.json"
            )
            self.assertFalse(missing["available"])
            self.assertEqual(missing["series_code"], "ABSHODEH_CASH")
            self.assertEqual(missing["support_zones"], [])
            self.assertEqual(missing["resistance_zones"], [])



class ComplementaryTAServerTests(_ChartsDashboardCase):
    def test_bubble_panel_includes_complementary_section(self) -> None:
        page = self.live_server.render_page(
            self.state,
            page="bubble_shadow",
            charts_path="/estimate/charts",
            charts_data_path="/estimate/charts/data.json",
            bubble_shadow_path="/estimate/bubble-shadow",
            bubble_shadow_data_path="/estimate/bubble-shadow/data.json",
        ).decode("utf-8")
        self.assertIn('id="bs-complementary-panel"', page)
        self.assertIn('id="bs-series-controls"', page)
        self.assertIn('id="bs-model-pills"', page)
        self.assertIn('id="bs-fade-mode-btns"', page)
        self.assertIn('id="bs-series-preset-btns"', page)
        self.assertIn('data-bs-fade-mode="ghost"', page)
        self.assertIn('data-bs-series-preset="only_actual"', page)
        self.assertIn('id="bs-v2-10d-link"', page)
        self.assertIn('href="/estimate/offer-rent-time-v2-10d"', page)
        self.assertIn('id="bs-v3-gpu-10d-link"', page)
        self.assertIn('href="/estimate/offer-rent-time-v3-gpu-10d"', page)
        self.assertIn('id="bs-herat-ta-v2-10d-link"', page)
        self.assertIn('href="/estimate/herat-ta-v2-10d"', page)
        self.assertIn('id="bs-comp-details-panel"', page)
        self.assertIn('id="bs-comp-updated"', page)
        self.assertIn('id="bs-comp-joint-cards"', page)
        self.assertIn('id="bs-comp-asset-cards"', page)
        self.assertIn('id="bs-comp-scoreboard"', page)
        self.assertIn('id="bs-joint-tbody"', page)
        self.assertIn('data-bs-chart-mode="joint_price"', page)
        self.assertIn('data-bs-chart-mode="joint_delta"', page)
        self.assertIn('data-bs-chart-mode="bubble"', page)
        self.assertIn('id="bs-upcoming-strip"', page)
        self.assertLess(
            page.index('id="bs-complementary-panel"'),
            page.index('id="bs-timeline-canvas"'),
        )
        self.assertLess(
            page.index('id="bs-hud"'),
            page.index('id="bs-canvas-wrap"'),
        )
        self.assertIn("ترکیب حباب با تحلیل تکنیکال هرات و اونس", page)
        script = self.live_server.BUBBLE_SHADOW_JS
        self.assertIn("function renderComplementary(doc)", script)
        self.assertIn("function drawJointPriceChart(", script)
        self.assertIn("function drawJointDeltaChart(", script)
        self.assertIn("function renderUpcomingStrip(", script)
        self.assertIn("function renderModelPills(", script)
        self.assertIn("function buildUnifiedTimeline(", script)
        self.assertIn("data-bs-focus-joint", script)
        self.assertIn("bs-comp-joint-cards", script)

    def test_bubble_panel_includes_separate_pod_chart(self) -> None:
        page = self.live_server.render_page(
            self.state,
            page="bubble_shadow",
            charts_path="/estimate/charts",
            charts_data_path="/estimate/charts/data.json",
            bubble_shadow_path="/estimate/bubble-shadow",
            bubble_shadow_data_path="/estimate/bubble-shadow/data.json",
        ).decode("utf-8")
        self.assertIn('id="bs-pod-chart-panel"', page)
        self.assertIn('id="bs-pod-timeline-canvas"', page)
        self.assertIn('id="bs-pod-horizon-btns"', page)
        self.assertIn('id="bs-pod-mode-btns"', page)
        self.assertIn('data-bs-pod-mode="spread_vs_meta"', page)
        self.assertIn('id="bs-pod-model-pills"', page)
        self.assertIn('id="bs-pod-hud"', page)
        self.assertLess(
            page.index('id="bs-timeline-canvas"'),
            page.index('id="bs-pod-chart-panel"'),
        )
        script = self.live_server.BUBBLE_SHADOW_JS
        self.assertIn("function drawPodChart(", script)
        self.assertIn("function renderPodHud(", script)
        self.assertIn("spread_vs_meta", script)

    def test_pod_timeline_block_reads_signals_and_computes_toman_and_diff(self) -> None:
        from core.market_intelligence.bubble_shadow_dashboard_reader import (
            load_pod_timeline_block,
        )

        now_ep = 1796825000
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db_path = root / "shadow_ledger.sqlite3"
            bus_path = root / "signal_bus.sqlite3"
            sc_path = root / "scenario_ledger.sqlite3"
            _create_shadow_db(db_path, now_epoch=now_ep)

            empty = load_pod_timeline_block(
                root / "missing_bus.sqlite3",
                root / "missing_sc.sqlite3",
                hours=48,
                now_epoch=now_ep,
            )
            self.assertFalse(empty["available"])
            self.assertEqual(empty["horizons"], {})

            b_conn = sqlite3.connect(bus_path)
            s_conn = sqlite3.connect(sc_path)
            try:
                b_conn.execute(
                    """
                    CREATE TABLE pod_signals (
                        schema_version TEXT NOT NULL, tick_epoch INTEGER NOT NULL,
                        pod_name TEXT NOT NULL, horizon TEXT NOT NULL, status TEXT NOT NULL,
                        direction TEXT NOT NULL, strength REAL NOT NULL, confidence REAL NOT NULL,
                        pred_bps REAL NOT NULL, pred_toman REAL NOT NULL, p10_bps REAL NOT NULL,
                        p50_bps REAL NOT NULL, p90_bps REAL NOT NULL, regime TEXT NOT NULL,
                        source_bar_epoch INTEGER NOT NULL, freshness_sec INTEGER NOT NULL,
                        latency_ms REAL NOT NULL, evidence_json TEXT NOT NULL,
                        PRIMARY KEY (tick_epoch, pod_name, horizon)
                    )
                    """
                )
                s_conn.execute(
                    """
                    CREATE TABLE scenario_forecasts (
                        tick_epoch INTEGER NOT NULL, horizon TEXT NOT NULL, minutes INTEGER NOT NULL,
                        target_epoch INTEGER NOT NULL, crosses_overnight INTEGER NOT NULL,
                        origin_abshodeh_toman REAL NOT NULL, origin_parity_toman REAL NOT NULL,
                        origin_herat_toman REAL NOT NULL, origin_xauusd REAL NOT NULL,
                        start_bubble_bps REAL NOT NULL, anchor_price_toman REAL NOT NULL,
                        bubble_only_price_toman REAL NOT NULL, dollar_implied_price_toman REAL NOT NULL,
                        divergence_gap_toman REAL NOT NULL, conflict_state TEXT NOT NULL,
                        conflict_score REAL NOT NULL, consensus_direction TEXT NOT NULL,
                        main_scenario_id TEXT NOT NULL, main_target_toman REAL NOT NULL,
                        main_p10_toman REAL NOT NULL, main_p90_toman REAL NOT NULL,
                        prob_main REAL NOT NULL, prob_alt REAL NOT NULL, prob_risk REAL NOT NULL,
                        alt_target_toman REAL NOT NULL, risk_target_toman REAL NOT NULL,
                        ai_mode TEXT NOT NULL, ai_verified INTEGER NOT NULL,
                        scenarios_json TEXT NOT NULL, ai_narrative_json TEXT NOT NULL,
                        matured_at_utc TEXT, matched_bar_epoch INTEGER,
                        actual_abshodeh_toman REAL, actual_herat_toman REAL,
                        actual_xauusd REAL, actual_ret_bps REAL, winning_scenario_id TEXT,
                        main_hit INTEGER, top2_hit INTEGER, in_main_band INTEGER,
                        scenario_brier REAL, anchor_abs_err_toman REAL, zero_abs_err_toman REAL,
                        PRIMARY KEY (tick_epoch, horizon)
                    )
                    """
                )
                origin = 100_000_000.0
                tick_closed = now_ep - 10_800
                tick1 = now_ep - 4200
                tick2 = now_ep - 600
                s_conn.execute(
                    "INSERT INTO scenario_forecasts VALUES (" + ",".join(["?"] * 43) + ")",
                    (
                        tick_closed, "60m", 60, tick_closed + 3600, 1, origin, origin, origin * 0.99, 2650.0,
                        0.0, 100_020_000.0, 100_030_000.0, 100_010_000.0, 20_000.0,
                        "NEUTRAL_RANGE", 0.1, "RANGE", "SCENARIO_A_MAIN",
                        100_020_000.0, 99_600_000.0, 100_400_000.0, 0.70, 0.20, 0.10,
                        100_100_000.0, 99_900_000.0, "CPU_ONLY_OFFLINE", 0, "[]", "{}",
                        "2026-12-09T11:00:00Z", None, None, None,
                        None, None, "MARKET_CLOSED", None, None, None, None, None, None,
                    ),
                )
                s_conn.execute(
                    "INSERT INTO scenario_forecasts VALUES (" + ",".join(["?"] * 43) + ")",
                    (
                        tick1, "60m", 60, tick1 + 3600, 0, origin, origin, origin * 0.99, 2650.0,
                        0.0, 100_100_000.0, 100_150_000.0, 99_950_000.0, 200_000.0,
                        "DIVERGENCE_BUBBLE_UP_DOLLAR_DOWN", 0.5, "UP", "SCENARIO_A_MAIN",
                        100_120_000.0, 99_700_000.0, 100_500_000.0, 0.50, 0.30, 0.20,
                        99_950_000.0, 100_150_000.0, "GPU_AI_VERIFIED", 1, "[]", "{}",
                        "2026-12-09T13:00:00Z", tick1 + 3600, 100_180_000.0, origin * 0.99,
                        2651.0, 17.98, "SCENARIO_A_MAIN", 1, 1, 1, 0.25, 80_000.0, 180_000.0,
                    ),
                )
                s_conn.execute(
                    "INSERT INTO scenario_forecasts VALUES (" + ",".join(["?"] * 43) + ")",
                    (
                        tick2, "60m", 60, tick2 + 3600, 0, origin, origin, origin * 0.99, 2650.0,
                        0.0, 100_050_000.0, 99_980_000.0, 100_080_000.0, -100_000.0,
                        "NEUTRAL_RANGE", 0.1, "RANGE", "SCENARIO_A_MAIN",
                        100_025_000.0, 99_650_000.0, 100_450_000.0, 0.85, 0.10, 0.05,
                        100_200_000.0, 99_800_000.0, "GPU_AI_VERIFIED", 1, "[]", "{}",
                        None, None, None, None, None, None, None, None, None, None, None, None, None,
                    ),
                )
                # Heterogeneous pred_toman units (delta vs Herat vs 0.0 vs Abshodeh)
                pod_rows = [
                    ("pod_bus_v2", tick1, "offer_microstructure_pod", "60m", "OK", "UP", 0.5, 0.7, 20.0, 200_000.0, 0.0, 20.0, 40.0, "CALM_RANGE", tick1, 0, 1.0, "{}"),
                    ("pod_bus_v2", tick1, "herat_pod", "60m", "OK", "DOWN", 0.3, 0.6, -10.0, -100_000.0, -20.0, -10.0, 0.0, "CALM_RANGE", tick1, 0, 1.0, "{}"),
                    ("pod_bus_v2", tick2, "regime_time_pod", "60m", "OK", "UP", 0.2, 0.5, 15.0, 0.0, 0.0, 15.0, 30.0, "CALM_RANGE", tick2, 0, 1.0, "{}"),
                    ("pod_bus_v2", tick2, "price_anchor_pod", "60m", "OK", "UP", 0.3, 0.6, 5.0, 100_050_000.0, -10.0, 5.0, 20.0, "CALM_RANGE", tick2, 0, 1.0, "{}"),
                ]
                b_conn.executemany(
                    "INSERT INTO pod_signals VALUES (" + ",".join(["?"] * 18) + ")",
                    pod_rows,
                )
                b_conn.commit()
                s_conn.commit()
            finally:
                b_conn.close()
                s_conn.close()

            doc = build_bubble_shadow_timeline_document(
                {"horizon": ["60m"], "hours": ["48"]},
                ledger_path=db_path,
                now_epoch=now_ep,
                pod_signal_bus_path=bus_path,
                pod_scenario_ledger_path=sc_path,
            )
            pm = doc["pod_models"]
            self.assertTrue(pm["available"])
            h60 = pm["horizons"]["60m"]
            self.assertEqual(h60["scoreboard"]["total_ticks"], 2)
            self.assertEqual(h60["scoreboard"]["matured_count"], 1)
            self.assertEqual(h60["scoreboard"]["pending_count"], 1)
            self.assertEqual(h60["scoreboard"]["closed_count"], 1)
            self.assertEqual(h60["scoreboard"]["meta_mae_toman"], 80_000)
            matured_targets = [p["target_epoch"] for p in h60["series"]["pod_v2_meta"] if p["status"] == "matured"]
            pending_targets = [p["target_epoch"] for p in h60["series"]["pod_v2_meta"] if p["status"] == "pending"]
            self.assertEqual(len(matured_targets), 1)
            self.assertEqual(len(pending_targets), 1)
            self.assertGreater(min(pending_targets), max(matured_targets))
            offer_pt = h60["series"]["offer_microstructure_pod"][0]
            # +20 bps on 100M origin = ~100,200,200 T, never raw 200,000 delta Toman!
            self.assertGreater(offer_pt["pred_abshodeh_toman"], 100_190_000)
            self.assertEqual(offer_pt["diff_vs_meta_toman"], offer_pt["pred_abshodeh_toman"] - 100_100_000)
            rt_pt = h60["series"]["regime_time_pod"][0]
            self.assertGreater(rt_pt["pred_abshodeh_toman"], 100_140_000)
            self.assertEqual(rt_pt["diff_vs_meta_toman"], rt_pt["pred_abshodeh_toman"] - 100_050_000)

    def test_bubble_panel_includes_separate_pod_v3_chart(self) -> None:
        page = self.live_server.render_page(
            self.state,
            page="bubble_shadow",
            charts_path="/estimate/charts",
            charts_data_path="/estimate/charts/data.json",
            bubble_shadow_path="/estimate/bubble-shadow",
            bubble_shadow_data_path="/estimate/bubble-shadow/data.json",
        ).decode("utf-8")
        self.assertIn('id="bs-pod-v3-chart-panel"', page)
        self.assertIn('id="bs-pod-v3-timeline-canvas"', page)
        self.assertIn('id="bs-pod-v3-horizon-btns"', page)
        self.assertIn('id="bs-pod-v3-mode-btns"', page)
        self.assertIn('data-bs-pod-v3-mode="spread_vs_v3"', page)
        self.assertIn('data-bs-pod-v3-preset="vs_v2_p2"', page)
        self.assertIn('id="bs-pod-v3-model-pills"', page)
        self.assertIn('id="bs-pod-v3-hud"', page)
        self.assertLess(
            page.index('id="bs-timeline-canvas"'),
            page.index('id="bs-pod-chart-panel"'),
        )
        self.assertLess(
            page.index('id="bs-pod-chart-panel"'),
            page.index('id="bs-pod-v3-chart-panel"'),
        )
        script = self.live_server.BUBBLE_SHADOW_JS
        self.assertIn("function drawPodV3Chart(", script)
        self.assertIn("function renderPodV3Hud(", script)
        self.assertIn("spread_vs_v3", script)

    def test_bubble_shadow_page_renders_independent_pod_v32_chart_panel(self) -> None:
        page = self.live_server.render_page(
            self.state,
            page="bubble_shadow",
            charts_path="/estimate/charts",
            charts_data_path="/estimate/charts/data.json",
            bubble_shadow_path="/estimate/bubble-shadow",
            bubble_shadow_data_path="/estimate/bubble-shadow/data.json",
        ).decode("utf-8")
        # All V3.2 DOM identifiers must exist.
        self.assertIn('id="bs-pod-v32-chart-panel"', page)
        self.assertIn('id="bs-pod-v32-timeline-canvas"', page)
        self.assertIn('id="bs-pod-v32-summary-badges"', page)
        self.assertIn('id="bs-pod-v32-horizon-btns"', page)
        self.assertIn('id="bs-pod-v32-mode-btns"', page)
        self.assertIn('id="bs-pod-v32-chart-legend"', page)
        self.assertIn('id="bs-pod-v32-chart-note"', page)
        self.assertIn('id="bs-pod-v32-fade-mode-btns"', page)
        self.assertIn('id="bs-pod-v32-preset-btns"', page)
        self.assertIn('id="bs-pod-v32-model-pills"', page)
        self.assertIn('id="bs-pod-v32-hud"', page)
        self.assertIn('id="bs-pod-v32-canvas-wrap"', page)
        self.assertIn('id="bs-pod-v32-empty"', page)
        # Control wiring attributes.
        self.assertIn('data-bs-pod-v32-horizon="30m"', page)
        self.assertIn('data-bs-pod-v32-horizon="60m"', page)
        self.assertIn('data-bs-pod-v32-horizon="240m"', page)
        self.assertIn('data-bs-pod-v32-mode="price"', page)
        self.assertIn('data-bs-pod-v32-mode="delta"', page)
        self.assertIn('data-bs-pod-v32-mode="spread_vs_v32"', page)
        self.assertIn('data-bs-pod-v32-fade="hide"', page)
        self.assertIn('data-bs-pod-v32-fade="ghost"', page)
        self.assertIn('data-bs-pod-v32-preset="v32_vs_baselines"', page)
        self.assertIn('data-bs-pod-v32-preset="ablations"', page)
        self.assertIn('data-bs-pod-v32-preset="only_v32"', page)
        self.assertIn('data-bs-pod-v32-preset="all"', page)
        # Placement: directly after #bs-pod-v3-chart-panel, before the grid-two tables.
        self.assertLess(
            page.index('id="bs-pod-v3-chart-panel"'),
            page.index('id="bs-pod-v32-chart-panel"'),
        )
        self.assertLess(
            page.index('id="bs-pod-v32-chart-panel"'),
            page.index('class="bs-grid-two"'),
        )
        # Charts 1-3 must remain present and untouched.
        self.assertIn('id="bs-timeline-canvas"', page)
        self.assertIn('id="bs-pod-chart-panel"', page)
        self.assertIn('id="bs-pod-v3-chart-panel"', page)
        # V3.2 JS functions and preset wiring.
        script = self.live_server.BUBBLE_SHADOW_JS
        for fn in (
            "function getPodV32Block(",
            "function getPodV32HorizonBlock(",
            "function getAvailablePodV32Series(",
            "function getPodV32SeriesVal(",
            "function buildPodV32Timeline(",
            "function renderPodV32SummaryBadges(",
            "function renderPodV32Legend(",
            "function renderPodV32Pills(",
            "function syncPodV32ControlButtons(",
            "function renderPodV32Hud(",
            "function drawPodV32Chart(",
            "function renderPodV32ChartPanel(",
        ):
            self.assertIn(fn, script)
        self.assertIn("POD_V32_SERIES_ORDER", script)
        self.assertIn("POD_V32_SERIES_META", script)
        self.assertIn("spread_vs_v32", script)
        self.assertIn("renderPodV32ChartPanel();", script)
        self.assertIn("drawPodV32Chart();", script)


    def test_pod_v3_timeline_block_reads_eval_ledger_and_computes_metrics(self) -> None:
        from core.market_intelligence.bubble_shadow_dashboard_reader import (
            load_pod_v3_timeline_block,
        )

        now_ep = 1796825000
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db_path = root / "shadow_ledger.sqlite3"
            v3_db = root / "v3_eval_ledger.sqlite3"
            _create_shadow_db(db_path, now_epoch=now_ep)

            empty = load_pod_v3_timeline_block(
                root / "missing_v3_eval_ledger.sqlite3",
                hours=48,
                now_epoch=now_ep,
            )
            self.assertFalse(empty["available"])
            self.assertEqual(empty["horizons"], {})

            conn = sqlite3.connect(v3_db)
            try:
                conn.executescript(
                    """
                    CREATE TABLE eval_ticks (
                        tick_epoch INTEGER NOT NULL,
                        horizon TEXT NOT NULL,
                        schema_version TEXT NOT NULL,
                        recorded_utc TEXT,
                        origin_bar_epoch INTEGER NOT NULL,
                        target_epoch INTEGER NOT NULL,
                        tehran_date TEXT,
                        event_cluster_key TEXT,
                        market_regime TEXT,
                        xau_state TEXT,
                        herat_state TEXT,
                        tehran_state TEXT,
                        crosses_overnight INTEGER DEFAULT 0,
                        origin_abshodeh_toman REAL,
                        origin_herat_toman REAL,
                        origin_xauusd REAL,
                        origin_parity_toman REAL,
                        origin_log_bubble_bps REAL,
                        model_bundle_versions_json TEXT,
                        tags_json TEXT,
                        PRIMARY KEY (tick_epoch, horizon)
                    );
                    CREATE TABLE eval_branch_predictions (
                        tick_epoch INTEGER NOT NULL,
                        horizon TEXT NOT NULL,
                        branch_id TEXT NOT NULL,
                        desk_group TEXT,
                        native_asset TEXT,
                        available INTEGER DEFAULT 1,
                        decision_state TEXT,
                        abstain_reason TEXT,
                        p10_bps REAL,
                        p50_bps REAL,
                        p90_bps REAL,
                        prob_up REAL,
                        prob_range REAL,
                        prob_down REAL,
                        confidence REAL,
                        implied_abshodeh_p10_bps REAL,
                        implied_abshodeh_p50_bps REAL,
                        implied_abshodeh_p90_bps REAL,
                        meta_json TEXT,
                        PRIMARY KEY (tick_epoch, horizon, branch_id)
                    );
                    CREATE TABLE eval_outcomes (
                        tick_epoch INTEGER NOT NULL,
                        horizon TEXT NOT NULL,
                        origin_bar_epoch INTEGER,
                        target_epoch INTEGER NOT NULL,
                        status TEXT NOT NULL DEFAULT 'PENDING',
                        settled_epoch INTEGER,
                        abshodeh_status TEXT DEFAULT 'PENDING',
                        herat_status TEXT DEFAULT 'PENDING',
                        xau_status TEXT DEFAULT 'PENDING',
                        bubble_status TEXT DEFAULT 'PENDING',
                        matched_abshodeh_bar_epoch INTEGER,
                        actual_abshodeh_toman REAL,
                        actual_abshodeh_log_bps REAL,
                        abshodeh_event TEXT,
                        matched_herat_bar_epoch INTEGER,
                        actual_herat_toman REAL,
                        actual_herat_log_bps REAL,
                        herat_event TEXT,
                        matched_xau_bar_epoch INTEGER,
                        actual_xauusd REAL,
                        actual_xau_log_bps REAL,
                        xau_event TEXT,
                        actual_log_bubble_bps REAL,
                        actual_delta_log_bubble_bps REAL,
                        bubble_event TEXT,
                        PRIMARY KEY (tick_epoch, horizon)
                    );
                    CREATE TABLE eval_branch_scores (
                        tick_epoch INTEGER NOT NULL,
                        horizon TEXT NOT NULL,
                        branch_id TEXT NOT NULL,
                        desk_group TEXT,
                        native_asset TEXT,
                        tehran_date TEXT,
                        event_cluster_key TEXT,
                        settled_epoch INTEGER,
                        native_actual_bps REAL,
                        native_err_bps REAL,
                        native_winkler_80_bps REAL,
                        native_in_band_80 INTEGER,
                        native_event_brier REAL,
                        native_actual_event TEXT,
                        decision_state TEXT,
                        called_hit INTEGER,
                        abstained INTEGER,
                        abshodeh_err_bps REAL,
                        abshodeh_err_delta_vs_unchanged_bps REAL,
                        PRIMARY KEY (tick_epoch, horizon, branch_id)
                    );
                    """
                )
                origin = 100_000_000.0
                tick_closed = now_ep - 10_800
                tick_pre4a = now_ep - 7_200
                tick_matured_old = now_ep - 4_200
                tick_matured_dup = now_ep - 4_140  # same bar as tick_matured_old -> wins dedup
                bar_matured = now_ep - 4_200
                tick_pending = now_ep - 300
                bar_pending = now_ep - 300

                def _ins_tick(t_ep: int, bar_ep: int, ov: int = 0) -> None:
                    conn.execute(
                        "INSERT INTO eval_ticks VALUES (" + ",".join(["?"] * 20) + ")",
                        (
                            t_ep, "60m", "v3_eval_ledger_v1", "2026-12-12T10:00:00Z",
                            bar_ep, bar_ep + 3600, "1405/09/21", "CLUSTER:TEST",
                            "CALM_RANGE", "OPEN", "OPEN", "OPEN", ov,
                            origin, origin * 0.99, 2650.0, origin, 0.0, "{}", "{}",
                        ),
                    )

                _ins_tick(tick_closed, tick_closed, 1)
                _ins_tick(tick_pre4a, tick_pre4a, 0)
                _ins_tick(tick_matured_old, bar_matured, 0)
                _ins_tick(tick_matured_dup, bar_matured, 0)
                _ins_tick(tick_pending, bar_pending, 0)

                def _ins_out(t_ep: int, bar_ep: int, status: str, abs_status: str, actual: float | None) -> None:
                    conn.execute(
                        "INSERT INTO eval_outcomes VALUES (" + ",".join(["?"] * 25) + ")",
                        (
                            t_ep, "60m", bar_ep, bar_ep + 3600, status,
                            bar_ep + 3600 if actual else None, abs_status,
                            "MARKET_CLOSED" if abs_status == "SETTLED" and status == "PENDING" else abs_status,
                            "MARKET_CLOSED", abs_status,
                            bar_ep + 3600 if actual else None, actual,
                            18.0 if actual else None, "UP" if actual else None,
                            None, None, None, None, None, None, None, None, None, None, None,
                        ),
                    )

                _ins_out(tick_closed, tick_closed, "MARKET_CLOSED", "MARKET_CLOSED", None)
                _ins_out(tick_pre4a, tick_pre4a, "PENDING", "SETTLED", origin + 100_000.0)
                _ins_out(tick_matured_old, bar_matured, "PENDING", "SETTLED", origin + 200_000.0)
                # Weekend/XAU-closed behavior: overall status=PENDING while abshodeh_status=SETTLED
                _ins_out(tick_matured_dup, bar_matured, "PENDING", "SETTLED", origin + 200_000.0)
                _ins_out(tick_pending, bar_pending, "PENDING", "PENDING", None)

                def _ins_pred(
                    t_ep: int, bid: str, avail: int, ds: str, reason: str,
                    p10: float | None, p50: float | None, p90: float | None,
                    meta: dict | None = None,
                ) -> None:
                    conn.execute(
                        "INSERT INTO eval_branch_predictions VALUES (" + ",".join(["?"] * 19) + ")",
                        (
                            t_ep, "60m", bid, "BRAIN", "ABSHODEH_PAPER_TOMORROW",
                            avail, ds, reason, p10, p50, p90,
                            0.55 if ds == "CALL_UP" else 0.30,
                            0.30 if ds == "CALL_UP" else 0.45,
                            0.15 if ds == "CALL_UP" else 0.25,
                            0.62, None, None, None, json.dumps(meta or {}),
                        ),
                    )

                # Pre-4A tick has only v2_main_scenario -> must be filtered out from V3 chart
                _ins_pred(tick_pre4a, "v2_main_scenario", 1, "CALL_RANGE", "", -20.0, 2.0, 22.0)
                # Closed tick has quant_core_4a -> counted as closed_count=1
                _ins_pred(tick_closed, "quant_core_4a", 1, "ABSTAIN", "CLOSED", -30.0, 0.0, 30.0)
                # Older duplicate on matured bar -> deduplicated out
                _ins_pred(tick_matured_old, "quant_core_4a", 1, "ABSTAIN", "NO_EDGE", -25.0, 4.0, 35.0)
                # Winning deduplicated matured tick: +12 bps vs actual +200k (~+20 bps)
                q4a_meta = {
                    "factor_means_bps": {"xau_bps": 2.0, "herat_bps": 6.0, "delta_bubble_bps": 4.0},
                    "desk_conflict_score": 0.12,
                    "abstain_mean_damped": False,
                    "fusion_mode": "QUANT_CORE_JOINT_MC",
                    "residual_source": "EMPIRICAL_V3",
                }
                _ins_pred(tick_matured_dup, "quant_core_4a", 1, "CALL_UP", "", -15.0, 12.0, 40.0, q4a_meta)
                _ins_pred(tick_matured_dup, "brain_final_4b", 0, "ABSTAIN", "COMMITTEE_COOLDOWN", None, None, None)
                _ins_pred(tick_matured_dup, "v2_main_scenario", 1, "CALL_RANGE", "", -40.0, 2.0, 42.0)
                # Latest pending tick: quant_core_4a + active brain_final_4b + 3 desks + V2 + P2
                _ins_pred(tick_pending, "quant_core_4a", 1, "CALL_UP", "", -10.0, 18.0, 48.0, q4a_meta)
                _ins_pred(tick_pending, "brain_final_4b", 1, "CALL_UP", "", -8.0, 20.0, 50.0, {"applied_shift_bps": 2.0, "committee_mode": "3AGENT_V3"})
                _ins_pred(tick_pending, "xau_desk_fused", 1, "CALL_UP", "", -12.0, 6.0, 24.0)
                _ins_pred(tick_pending, "herat_desk_fused", 1, "CALL_UP", "", -14.0, 8.0, 30.0)
                _ins_pred(tick_pending, "bubble_with_offer_session", 1, "CALL_UP", "", -18.0, 4.0, 26.0)
                _ins_pred(tick_pending, "v2_main_scenario", 1, "CALL_RANGE", "", -45.0, -3.0, 39.0)
                _ins_pred(tick_pending, "p2_shadow", 1, "CALL_UP", "", -12.0, 14.0, 40.0)

                conn.execute(
                    "INSERT INTO eval_branch_scores VALUES (" + ",".join(["?"] * 19) + ")",
                    (
                        tick_matured_dup, "60m", "quant_core_4a", "BRAIN", "ABSHODEH_PAPER_TOMORROW",
                        "1405/09/21", "CLUSTER:TEST", bar_matured + 3600,
                        19.98, 7.98, 55.0, 1, 0.42, "UP", "CALL_UP", 1, 0, 7.98, -12.0,
                    ),
                )
                conn.commit()
            finally:
                conn.close()

            doc = build_bubble_shadow_timeline_document(
                {"horizon": ["60m"], "hours": ["48"]},
                ledger_path=db_path,
                now_epoch=now_ep,
                pod_v3_eval_ledger_path=v3_db,
            )
            pv3 = doc["pod_v3_models"]
            self.assertTrue(pv3["available"])
            h60 = pv3["horizons"]["60m"]
            sb = h60["scoreboard"]
            self.assertEqual(sb["total_ticks"], 2)
            self.assertEqual(sb["matured_count"], 1)
            self.assertEqual(sb["pending_count"], 1)
            self.assertEqual(sb["closed_count"], 1)
            self.assertEqual(sb["v3_winkler_80_bps"], 55.0)
            self.assertEqual(sb["v3_coverage_80"], 1.0)
            self.assertEqual(sb["v3_mean_brier"], 0.42)
            self.assertEqual(sb["latest_decision_state"], "CALL_UP")
            self.assertEqual(sb["latest_factor_herat_bps"], 6.0)

            q_pts = h60["series"]["quant_core_4a"]
            self.assertEqual(len(q_pts), 2)
            self.assertEqual(q_pts[0]["origin_epoch"], tick_matured_dup)
            self.assertEqual(q_pts[0]["status"], "matured")
            self.assertEqual(q_pts[1]["status"], "pending")
            self.assertLess(q_pts[1]["p10_toman"], q_pts[1]["pred_abshodeh_toman"])
            self.assertGreater(q_pts[1]["p90_toman"], q_pts[1]["pred_abshodeh_toman"])
            self.assertEqual(q_pts[1]["factor_xau_bps"], 2.0)

            b4b_pts = h60["series"]["brain_final_4b"]
            self.assertEqual(len(b4b_pts), 1)
            self.assertEqual(b4b_pts[0]["applied_shift_bps"], 2.0)
            self.assertEqual(
                b4b_pts[0]["diff_vs_v3_toman"],
                b4b_pts[0]["pred_abshodeh_toman"] - q_pts[1]["pred_abshodeh_toman"],
            )

    def test_charts_ta_sr_route_and_toggle(self) -> None:
        page = self.live_server.render_page(
            self.state,
            page="charts",
            charts_path="/charts",
            charts_data_path="/charts/data.json",
        ).decode("utf-8")
        self.assertIn("data-chart-ta-sr='1'", page)
        self.assertIn("سطوح S/R (Shadow)", page)
        self.assertIn('data-charts-ta-sr-path="/charts/ta-sr.json"', page)
        self.assertIn('id="chart-ind-active-count">۴<', page)

        now_ep = 1796625000
        snapshot = self.path("ta_snapshot.json")
        _write_ta_snapshot(snapshot, now_epoch=now_ep)
        with mock.patch.dict(
            os.environ, {"TA_LAB_SHADOW_SNAPSHOT_PATH": str(snapshot)}
        ):
            handler = self.handler()
            handler.path = (
                "/estimate/charts/ta-sr.json?series=ABSHODEH_PAPER_TOMORROW"
            )
            handler.do_GET()
            payload = json.loads(handler.wfile.getvalue().decode("utf-8"))
            self.assertTrue(payload["available"])
            self.assertEqual(payload["asset"], "ABSHODEH_PAPER_TOMORROW")

            anon = self.handler(token=None)
            anon.path = "/estimate/charts/ta-sr.json?series=ABSHODEH_PAPER_TOMORROW"
            anon.do_GET()
            self.assertEqual(
                anon.wfile.getvalue(), b'{"error":"unauthorized"}'
            )

    def test_node_check_accepts_bubble_and_charts_scripts(self) -> None:
        node = shutil.which("node")
        if not node:
            self.skipTest("node is not installed")
        root = Path(tempfile.mkdtemp(prefix="ta-shadow-js-"))
        self.addCleanup(shutil.rmtree, root, True)
        for name, source in (
            ("bubble-shadow.js", self.live_server.BUBBLE_SHADOW_JS),
            ("charts-studio.js", self.live_server.HERAT_GOLD_CHARTS_JS),
        ):
            script_path = root / name
            script_path.write_text(source, encoding="utf-8")
            result = subprocess.run(
                [node, "--check", str(script_path)],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(result.returncode, 0, f"{name}: {result.stderr}")


class PodV3HonestMetricsTests(unittest.TestCase):
    def test_directional_and_component_metrics_are_honest(self) -> None:
        from core.market_intelligence.bubble_shadow_dashboard_reader import (
            load_pod_v3_timeline_block,
        )

        now_ep = 1796825000
        with tempfile.TemporaryDirectory() as tmp:
            v3_db = Path(tmp) / "v3_eval_ledger.sqlite3"
            origin = 100_000_000.0
            actual = origin + 200_000.0  # ≈ +19.98 bps
            conn = sqlite3.connect(v3_db)
            try:
                conn.executescript(
                    """
                    CREATE TABLE eval_ticks (
                        tick_epoch INTEGER, horizon TEXT, origin_bar_epoch INTEGER,
                        target_epoch INTEGER, crosses_overnight INTEGER DEFAULT 0,
                        origin_abshodeh_toman REAL, market_regime TEXT,
                        xau_state TEXT, herat_state TEXT, tehran_state TEXT,
                        PRIMARY KEY (tick_epoch, horizon)
                    );
                    CREATE TABLE eval_branch_predictions (
                        tick_epoch INTEGER, horizon TEXT, branch_id TEXT,
                        decision_state TEXT, abstain_reason TEXT, p10_bps REAL,
                        p50_bps REAL, p90_bps REAL, prob_up REAL, prob_range REAL,
                        prob_down REAL, confidence REAL, meta_json TEXT,
                        available INTEGER DEFAULT 1,
                        PRIMARY KEY (tick_epoch, horizon, branch_id)
                    );
                    CREATE TABLE eval_outcomes (
                        tick_epoch INTEGER, horizon TEXT, status TEXT,
                        abshodeh_status TEXT, actual_abshodeh_toman REAL,
                        actual_abshodeh_log_bps REAL, abshodeh_event TEXT,
                        matched_abshodeh_bar_epoch INTEGER,
                        PRIMARY KEY (tick_epoch, horizon)
                    );
                    CREATE TABLE eval_branch_scores (
                        tick_epoch INTEGER, horizon TEXT, branch_id TEXT,
                        native_err_bps REAL, native_winkler_80_bps REAL,
                        native_in_band_80 INTEGER, native_event_brier REAL,
                        called_hit INTEGER, abstained INTEGER,
                        PRIMARY KEY (tick_epoch, horizon, branch_id)
                    );
                    """
                )
                ticks = [
                    (now_ep - 6200, now_ep - 2600),
                    (now_ep - 6000, now_ep - 2400),
                    (now_ep - 5800, now_ep - 2200),
                ]
                for t_ep, tgt_ep in ticks:
                    conn.execute(
                        "INSERT INTO eval_ticks (tick_epoch, horizon, origin_bar_epoch, "
                        "target_epoch, crosses_overnight, origin_abshodeh_toman, "
                        "market_regime, xau_state, herat_state, tehran_state) "
                        "VALUES (?, '60m', ?, ?, 0, ?, 'CALM_RANGE', 'OPEN', 'OPEN', 'OPEN')",
                        (t_ep, t_ep, tgt_ep, origin),
                    )
                    conn.execute(
                        "INSERT INTO eval_outcomes (tick_epoch, horizon, status, "
                        "abshodeh_status, actual_abshodeh_toman, "
                        "actual_abshodeh_log_bps, abshodeh_event, "
                        "matched_abshodeh_bar_epoch) "
                        "VALUES (?, '60m', 'SETTLED', 'SETTLED', ?, 19.98, 'UP', ?)",
                        (t_ep, actual, tgt_ep),
                    )
                def _pred(t_ep: int, bid: str, ds: str, p50: float) -> None:
                    conn.execute(
                        "INSERT INTO eval_branch_predictions (tick_epoch, horizon, "
                        "branch_id, decision_state, abstain_reason, p10_bps, p50_bps, "
                        "p90_bps, prob_up, prob_range, prob_down, confidence, meta_json, "
                        "available) VALUES (?, '60m', ?, ?, '', ?, ?, ?, 0.4, 0.4, 0.2, "
                        "0.6, '{}', 1)",
                        (t_ep, bid, ds, p50 - 20.0, p50, p50 + 20.0),
                    )

                t1, t2, t3 = (t[0] for t in ticks)
                # Non-directional tick: ABSTAIN / CALL_RANGE never score a hit.
                _pred(t1, "quant_core_4a", "ABSTAIN", 0.0)
                _pred(t1, "brain_final_4b", "CALL_RANGE", 2.0)
                _pred(t1, "xau_desk_fused", "CALL_UP", 6.0)
                _pred(t1, "herat_desk_fused", "CALL_UP", 8.0)
                _pred(t1, "bubble_with_offer_session", "CALL_RANGE", 4.0)
                # Directional native calls (+12 bps / -12 bps).
                _pred(t2, "quant_core_4a", "CALL_UP", 12.0)
                _pred(t3, "quant_core_4a", "CALL_DOWN", -12.0)
                # Authoritative deadband-aware called_hit for the CALL_DOWN tick.
                conn.execute(
                    "INSERT INTO eval_branch_scores (tick_epoch, horizon, branch_id, "
                    "native_err_bps, native_winkler_80_bps, native_in_band_80, "
                    "native_event_brier, called_hit, abstained) "
                    "VALUES (?, '60m', 'quant_core_4a', -7.98, 55.0, 1, 0.42, 0, 0)",
                    (t3,),
                )
                conn.commit()
            finally:
                conn.close()

            doc = load_pod_v3_timeline_block(
                v3_db, hours=48, now_epoch=now_ep, ohlcv_closes={}
            )
            self.assertTrue(doc["available"])
            h60 = doc["horizons"]["60m"]
            summary = h60["summary"]
            scoreboard = h60["scoreboard"]

            # ABSTAIN / CALL_RANGE ticks produce ZERO directional calls.
            b4b = summary["brain_final_4b"]
            self.assertEqual(b4b["call_count"], 0)
            self.assertIsNone(b4b["dir_acc"])
            self.assertFalse(b4b["is_factor_component"])

            # 2 directional calls (CALL_UP hit, CALL_DOWN miss) -> 50% max.
            q4a = summary["quant_core_4a"]
            self.assertEqual(q4a["call_count"], 2)
            self.assertEqual(q4a["dir_acc"], 0.5)
            self.assertEqual(scoreboard["v3_call_count"], 2)
            self.assertEqual(scoreboard["v3_dir_acc"], 0.5)
            self.assertIsNotNone(q4a["price_mae_toman"])
            self.assertFalse(q4a["is_factor_component"])

            # Component factor desks never report a fake Abshodeh price MAE.
            for sid in (
                "xau_desk_fused",
                "herat_desk_fused",
                "bubble_with_offer_session",
            ):
                block = summary[sid]
                self.assertTrue(block["is_factor_component"], sid)
                self.assertIsNone(block["price_mae_toman"], sid)
                self.assertIsNone(block["mae_bps"], sid)
                self.assertIsNone(block["skill_pct"], sid)
            self.assertIsNone(summary["xau_desk_fused"]["dir_acc"])


class P2ShadowDashboardTests(unittest.TestCase):
    """The read-only P2 shadow block renders on the /pod-scenarios page."""

    def test_p2_shadow_payload_panel_and_blind_card(self) -> None:
        from core.market_intelligence.pod_orchestrator import central_p2_shadow as p2

        with tempfile.TemporaryDirectory() as tmp:
            pod_dir = _create_pod_orchestrator_dir(Path(tmp) / "pod-orchestrator")
            scenarios = json.loads(
                (pod_dir / "scenarios_latest.json").read_text(encoding="utf-8")
            )
            tick = int(scenarios.get("tick_epoch") or 0)
            dash = p2.run_p2_shadow_cycle(
                scenarios,
                [],
                db_path=pod_dir / p2.DEFAULT_P2_SHADOW_DB.name,
                latest_json_path=pod_dir / p2.DEFAULT_P2_SHADOW_LATEST_JSON.name,
                ohlcv_db_path=pod_dir / "missing-ohlcv.sqlite3",
                now_epoch=tick,
            )
            self.assertTrue(dash["available"])
            payload = load_pod_scenarios_payload(pod_dir)
            self.assertTrue(payload["p2_shadow"]["available"])
            self.assertIn("60m", payload["p2_shadow"]["latest_by_horizon"])

            # DB-only fallback path (latest JSON removed) must stay available.
            (pod_dir / p2.DEFAULT_P2_SHADOW_LATEST_JSON.name).unlink()
            fallback = load_pod_scenarios_payload(pod_dir)
            self.assertTrue(fallback["p2_shadow"]["available"])
            self.assertIn("promotion_gate", fallback["p2_shadow"])

            page = render_pod_scenarios_page(
                "/estimate/pod-scenarios/data.json",
                payload,
                home_url="/estimate/bubble-shadow",
            )
            self.assertIn("pod-p2-shadow-panel", page)
            self.assertIn("claude_haiku_blind", page)
            self.assertIn("deepseek_v41_flash", page)
            self.assertIn("deepseek_v41_flash_blind", page)

        node = shutil.which("node")
        if not node:
            return
        script = page.split("<script>", 1)[1].split("</script>", 1)[0]
        script_path = Path(tempfile.mkdtemp(prefix="p2-shadow-page-js-")) / "page.js"
        self.addCleanup(shutil.rmtree, script_path.parent, True)
        script_path.write_text(script, encoding="utf-8")
        result = subprocess.run(
            [node, "--check", str(script_path)],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)


class ActualTapeAndLiveQuoteTests(unittest.TestCase):
    """Continuous 5m actual tape + live quote fallback and test-DB isolation."""

    def test_live_quote_waterfall_and_continuous_tape(self) -> None:
        from datetime import datetime, timezone
        from core.market_intelligence.bubble_shadow_dashboard_reader import (
            _build_actual_price_tape,
            _load_live_abshodeh_quote,
            build_bubble_shadow_timeline_document,
        )

        base = 1796824800  # multiple of 300
        now_ep = base + 420  # 2 minutes into (base+300 .. base+600)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ohlcv = root / "herat-abshodeh-ohlcv.sqlite3"
            conn = sqlite3.connect(ohlcv)
            try:
                conn.execute(
                    "CREATE TABLE rollup_bars (timeframe TEXT, series_code TEXT, bar_epoch INTEGER, close REAL)"
                )
                # Closed 5m bars: base-300 -> close at base, base -> close at base+300
                conn.execute(
                    "INSERT INTO rollup_bars VALUES ('5m', 'ABSHODEH_PAPER_TOMORROW', ?, ?)",
                    (base - 300, 111_800_000.0),
                )
                conn.execute(
                    "INSERT INTO rollup_bars VALUES ('5m', 'ABSHODEH_PAPER_TOMORROW', ?, ?)",
                    (base, 111_900_000.0),
                )
                # In-progress 5m bar starting at base+300 (closes base+600 > now_ep)
                conn.execute(
                    "INSERT INTO rollup_bars VALUES ('5m', 'ABSHODEH_PAPER_TOMORROW', ?, ?)",
                    (base + 300, 112_020_000.0),
                )
                conn.commit()
            finally:
                conn.close()

            snap = root / "latest-estimator-snapshot.json"
            occ_iso = datetime.fromtimestamp(now_ep - 8, tz=timezone.utc).strftime(
                "%Y-%m-%dT%H:%M:%SZ"
            )
            snap.write_text(
                json.dumps(
                    {
                        "inputs": [
                            {
                                "component": "MELTED_PAPER_TOMORROW",
                                "freshness": "FRESH",
                                "point_value": "112150000",
                                "age_seconds": 8.0,
                                "occurred_at_utc": occ_iso,
                            }
                        ]
                    }
                ),
                encoding="utf-8",
            )

            closes = {base: 111_800_000, base + 300: 111_900_000}

            # 1. Live snapshot wins when FRESH
            live_q = _load_live_abshodeh_quote(snap, ohlcv, closes, now_epoch=now_ep)
            self.assertIsNotNone(live_q)
            assert live_q is not None
            self.assertEqual(live_q["source"], "estimator_live_snapshot")
            self.assertTrue(live_q["is_live"])
            self.assertEqual(live_q["price_toman"], 112_150_000)

            tape = _build_actual_price_tape(
                closes, live_q, min_epoch=base - 600, max_epoch=now_ep
            )
            self.assertEqual(len(tape), 3)
            self.assertFalse(tape[0]["is_live"])
            self.assertFalse(tape[1]["is_live"])
            self.assertTrue(tape[-1]["is_live"])
            self.assertEqual(tape[-1]["price_toman"], 112_150_000)

            # 2. Stale/missing snapshot falls back to in-progress 5m bar
            snap.write_text(
                json.dumps(
                    {
                        "inputs": [
                            {
                                "component": "MELTED_PAPER_TOMORROW",
                                "freshness": "STALE",
                                "point_value": "110000000",
                                "age_seconds": 5000.0,
                            }
                        ]
                    }
                ),
                encoding="utf-8",
            )
            prog_q = _load_live_abshodeh_quote(snap, ohlcv, closes, now_epoch=now_ep)
            assert prog_q is not None
            self.assertEqual(prog_q["source"], "ohlcv_5m_in_progress")
            self.assertTrue(prog_q["is_live"])
            self.assertEqual(prog_q["price_toman"], 112_020_000)

            # 3. Missing snapshot + missing in-progress bar falls back to latest closed 5m close
            closed_q = _load_live_abshodeh_quote(
                None, root / "missing-ohlcv.sqlite3", closes, now_epoch=now_ep
            )
            assert closed_q is not None
            self.assertEqual(closed_q["source"], "ohlcv_5m_closed")
            self.assertFalse(closed_q["is_live"])
            self.assertEqual(closed_q["price_toman"], 111_900_000)

            # 4. Isolated temp-DB directory (no OHLCV or snapshot) must NOT read live prod DBs
            iso_dir = root / "isolated"
            iso_dir.mkdir(parents=True, exist_ok=True)
            doc_iso = build_bubble_shadow_timeline_document(
                ledger_path=iso_dir / "missing_shadow.sqlite3",
                pod_v3_eval_ledger_path=iso_dir / "missing_v3.sqlite3",
                pod_scenario_ledger_path=iso_dir / "missing_v2.sqlite3",
                now_epoch=now_ep,
            )
            self.assertEqual(doc_iso["now_epoch"], now_ep)
            self.assertEqual(doc_iso["actual_price_tape"], [])
            self.assertIsNone(doc_iso["live_abshodeh"])

            # Even when root has ohlcv, primary_snapshot_path omitted isolates from live prod snapshot
            missing_ledger = root / "missing_shadow.sqlite3"
            doc_no_prod_snap = build_bubble_shadow_timeline_document(
                ledger_path=missing_ledger,
                pod_v3_eval_ledger_path=root / "missing_v3.sqlite3",
                pod_scenario_ledger_path=root / "missing_v2.sqlite3",
                now_epoch=now_ep,
            )
            self.assertEqual(
                doc_no_prod_snap["live_abshodeh"]["source"], "ohlcv_5m_in_progress"
            )
            self.assertEqual(len(doc_no_prod_snap["actual_price_tape"]), 3)

            # With explicit primary_snapshot_path & ohlcv_db_path, returns continuous tape
            snap.write_text(
                json.dumps(
                    {
                        "inputs": [
                            {
                                "component": "MELTED_PAPER_TOMORROW",
                                "freshness": "FRESH",
                                "point_value": "112150000",
                                "age_seconds": 8.0,
                                "occurred_at_utc": occ_iso,
                            }
                        ]
                    }
                ),
                encoding="utf-8",
            )
            doc_full = build_bubble_shadow_timeline_document(
                ledger_path=missing_ledger,
                pod_v3_eval_ledger_path=root / "missing_v3.sqlite3",
                pod_scenario_ledger_path=root / "missing_v2.sqlite3",
                ohlcv_db_path=ohlcv,
                primary_snapshot_path=snap,
                now_epoch=now_ep,
            )
            self.assertTrue(doc_full["live_abshodeh"]["is_live"])
            self.assertEqual(doc_full["live_abshodeh"]["price_toman"], 112_150_000)
            self.assertEqual(len(doc_full["actual_price_tape"]), 3)



class PodV32TimelineTests(unittest.TestCase):
    """Independent Pod V3.2 shadow-soak timeline block (Chart 4)."""

    _MODELS = ("V3.2", "V3.1", "B0_zero", "B0_mr", "H0", "X0", "Unchanged")

    @staticmethod
    def _create_v32_schema(db_path: Path) -> None:
        conn = sqlite3.connect(db_path)
        try:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS shadow_cycles (
                    origin_close_epoch INTEGER PRIMARY KEY,
                    recorded_wall_epoch INTEGER NOT NULL,
                    tehran_session_id TEXT NOT NULL,
                    market_status TEXT NOT NULL,
                    bundle_id TEXT NOT NULL,
                    bundle_sha256 TEXT NOT NULL,
                    git_commit_sha TEXT NOT NULL,
                    origin_abshodeh_toman REAL NOT NULL,
                    origin_herat_toman REAL NOT NULL,
                    origin_xau_usd REAL NOT NULL,
                    origin_parity_toman REAL NOT NULL,
                    origin_bubble_bps REAL NOT NULL,
                    is_xau_open_origin INTEGER NOT NULL,
                    bubble_regime_bin TEXT NOT NULL,
                    offer_count_window INTEGER NOT NULL,
                    incremental_inference_ms REAL NOT NULL,
                    total_tick_ms REAL NOT NULL,
                    rss_mb REAL NOT NULL,
                    max_identity_err REAL NOT NULL,
                    max_recon_err REAL NOT NULL,
                    ttm_enabled INTEGER NOT NULL DEFAULT 0,
                    notes_json TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS shadow_predictions (
                    origin_close_epoch INTEGER NOT NULL,
                    horizon_minutes INTEGER NOT NULL,
                    model_name TEXT NOT NULL,
                    target_close_epoch INTEGER NOT NULL,
                    tehran_session_id TEXT NOT NULL,
                    venue_regime TEXT NOT NULL,
                    policy_active_call INTEGER NOT NULL,
                    raw_p10_bps REAL NOT NULL,
                    raw_p25_bps REAL NOT NULL,
                    raw_p50_bps REAL NOT NULL,
                    raw_p75_bps REAL NOT NULL,
                    raw_p90_bps REAL NOT NULL,
                    raw_sigma_bps REAL NOT NULL,
                    raw_pred_toman REAL NOT NULL,
                    raw_prob_up REAL NOT NULL,
                    raw_prob_range REAL NOT NULL,
                    raw_prob_down REAL NOT NULL,
                    policy_p10_bps REAL NOT NULL,
                    policy_p25_bps REAL NOT NULL,
                    policy_p50_bps REAL NOT NULL,
                    policy_p75_bps REAL NOT NULL,
                    policy_p90_bps REAL NOT NULL,
                    policy_sigma_bps REAL NOT NULL,
                    policy_pred_toman REAL NOT NULL,
                    policy_prob_up REAL NOT NULL,
                    policy_prob_range REAL NOT NULL,
                    policy_prob_down REAL NOT NULL,
                    calibration_stage TEXT NOT NULL,
                    xau_p50_bps REAL NOT NULL,
                    herat_p50_bps REAL NOT NULL,
                    bubble_p50_bps REAL NOT NULL,
                    samples_json TEXT NOT NULL,
                    meta_json TEXT NOT NULL,
                    PRIMARY KEY (origin_close_epoch, horizon_minutes, model_name)
                );
                CREATE TABLE IF NOT EXISTS shadow_outcomes (
                    origin_close_epoch INTEGER NOT NULL,
                    horizon_minutes INTEGER NOT NULL,
                    target_close_epoch INTEGER NOT NULL,
                    tehran_session_id TEXT NOT NULL,
                    status TEXT NOT NULL,
                    settled_wall_epoch INTEGER,
                    matched_abshodeh_close_epoch INTEGER,
                    matched_herat_close_epoch INTEGER,
                    matched_xau_close_epoch INTEGER,
                    signed_lag_sec INTEGER,
                    actual_abshodeh_toman REAL,
                    actual_herat_toman REAL,
                    actual_xau_usd REAL,
                    actual_bubble_bps REAL,
                    realized_r_a_bps REAL,
                    realized_r_x_bps REAL,
                    realized_r_h_bps REAL,
                    realized_delta_b_bps REAL,
                    realized_class TEXT,
                    PRIMARY KEY (origin_close_epoch, horizon_minutes)
                );
                CREATE TABLE IF NOT EXISTS shadow_scores (
                    origin_close_epoch INTEGER NOT NULL,
                    horizon_minutes INTEGER NOT NULL,
                    model_name TEXT NOT NULL,
                    tehran_session_id TEXT NOT NULL,
                    settled_wall_epoch INTEGER NOT NULL,
                    abs_err_toman_raw REAL NOT NULL,
                    abs_err_toman_policy REAL NOT NULL,
                    energy_score_raw_bps REAL NOT NULL,
                    energy_score_policy_bps REAL NOT NULL,
                    winkler_80_raw_bps REAL NOT NULL,
                    winkler_80_policy_bps REAL NOT NULL,
                    in_band_80_raw INTEGER NOT NULL,
                    in_band_80_policy INTEGER NOT NULL,
                    brier_3class_raw REAL NOT NULL,
                    brier_3class_policy REAL NOT NULL,
                    PRIMARY KEY (origin_close_epoch, horizon_minutes, model_name)
                );
                """
            )
            conn.commit()
        finally:
            conn.close()


    def test_pod_v32_timeline_block_handles_missing_empty_and_populated_shadow_ledger(
        self,
    ) -> None:
        from core.market_intelligence.bubble_shadow_dashboard_reader import (
            POD_V32_SERIES_ORDER,
            load_pod_v32_timeline_block,
        )

        now_ep = 1796825000
        origin = 100_000_000.0
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)

            # ---- Missing ledger + soak => unavailable, empty horizons. ----
            missing = load_pod_v32_timeline_block(
                root / "missing_v32_ledger.sqlite3",
                soak_status_path=root / "missing_v32_soak.json",
                hours=48,
                now_epoch=now_ep,
            )
            self.assertFalse(missing["available"])
            self.assertFalse(missing["has_points"])
            self.assertEqual(missing["horizons"], {})
            self.assertEqual(missing["soak_status"], {})
            self.assertEqual(list(missing["series_order"]), list(POD_V32_SERIES_ORDER))

            # ---- Empty ledger + soak telemetry => available, no points. ----
            empty_db = root / "empty_v32_ledger.sqlite3"
            self._create_v32_schema(empty_db)
            soak_path = root / "v32_shadow_soak_status.json"
            soak_path.write_text(
                json.dumps(
                    {
                        "bundle_id": "bundle-v32",
                        "bundle_sha256": "sha",
                        "git_commit_sha": "git",
                        "last_market_status": "OPEN",
                        "last_origin_close_epoch": now_ep - 600,
                        "generated_wall_epoch": now_ep - 120,
                        "open_cycles_logged": 7,
                        "settled_exact_count": 0,
                        "settled_late_excluded_count": 1,
                        "settled_missing_count": 0,
                        "pending_count": 7,
                        "independent_sessions_settled": {"30": 3, "60": 3, "240": 2},
                        "min_independent_sessions_settled": 3,
                        "ready_for_release_gate": False,
                        "p50_ms": 12.5,
                        "p95_ms": 30.0,
                        "p99_ms": 40.0,
                        "max_rss_mb": 210.5,
                        "max_identity_err": 0.0,
                        "max_recon_err": 0.0,
                        "ttm_enabled": False,
                    }
                ),
                encoding="utf-8",
            )
            empty = load_pod_v32_timeline_block(
                empty_db,
                soak_status_path=soak_path,
                hours=48,
                now_epoch=now_ep,
            )
            self.assertTrue(empty["available"])
            self.assertFalse(empty["has_points"])
            self.assertEqual(empty["horizons"], {})
            self.assertEqual(empty["soak_status"]["target_soak_sessions"], 40)
            self.assertEqual(empty["soak_status"]["min_independent_sessions_settled"], 3)
            self.assertEqual(empty["soak_status"]["last_market_status"], "OPEN")
            self.assertTrue(empty["soak_status"]["generated_jalali"])
            self.assertTrue(empty["soak_status"]["last_origin_jalali"])
            self.assertEqual(empty["soak_status"]["p99_ms"], 40.0)
            self.assertFalse(empty["soak_status"]["ttm_enabled"])


            # ---- Populated ledger: EXACT / PENDING / LATE_EXCLUDED / MISSING. ----
            db = root / "v32_shadow_ledger.sqlite3"
            ohlcv_db = root / "herat-abshodeh-ohlcv.sqlite3"
            self._create_v32_schema(db)

            tgt_a = now_ep - 600
            c_a = now_ep - 4200
            c_b = now_ep - 8000
            c_c = now_ep - 10000
            c_d = now_ep - 300
            closed_px = 100_150_000

            conn = sqlite3.connect(ohlcv_db)
            try:
                conn.executescript(
                    """
                    CREATE TABLE rollup_bars (
                        timeframe TEXT NOT NULL, series_code TEXT NOT NULL,
                        bar_epoch INTEGER NOT NULL, open REAL NOT NULL, high REAL NOT NULL,
                        low REAL NOT NULL, close REAL NOT NULL, tick_count INTEGER NOT NULL,
                        PRIMARY KEY (timeframe, series_code, bar_epoch)
                    )
                    """
                )
                conn.execute(
                    "INSERT INTO rollup_bars VALUES ('5m', 'ABSHODEH_PAPER_TOMORROW', ?, ?, ?, ?, ?, 5)",
                    (
                        tgt_a - 300,
                        float(closed_px),
                        float(closed_px),
                        float(closed_px),
                        float(closed_px),
                    ),
                )
                conn.commit()
            finally:
                conn.close()

            conn = sqlite3.connect(db)
            try:
                def _ins_cycle(c_ep: int, session: str) -> None:
                    conn.execute(
                        "INSERT INTO shadow_cycles VALUES ("
                        + ",".join(["?"] * 22)
                        + ")",
                        (
                            c_ep,
                            now_ep,
                            session,
                            "OPEN",
                            "bundle-v32",
                            "bundle-sha",
                            "git-sha",
                            origin,
                            origin * 0.99,
                            2650.0,
                            origin,
                            4.0,
                            1,
                            "CALM_RANGE",
                            12,
                            8.0,
                            22.0,
                            210.0,
                            0.0,
                            0.0,
                            0,
                            "{}",
                        ),
                    )

                def _ins_preds(c_ep: int, session: str, p50_overrides: dict) -> None:
                    target = c_ep + 3600
                    for model in self._MODELS:
                        p50 = float(p50_overrides.get(model, 0.0))
                        conn.execute(
                            "INSERT INTO shadow_predictions VALUES ("
                            + ",".join(["?"] * 33)
                            + ")",
                            (
                                c_ep,
                                60,
                                model,
                                target,
                                session,
                                "XAU_OPEN",
                                1,
                                -25.0,
                                -8.0,
                                p50,
                                p50 + 6.0,
                                p50 + 20.0,
                                12.0,
                                origin * math.exp(p50 / 10000.0),
                                0.55,
                                0.30,
                                0.15,
                                -25.0,
                                -8.0,
                                p50,
                                p50 + 6.0,
                                p50 + 20.0,
                                12.0,
                                origin * math.exp(p50 / 10000.0),
                                0.55,
                                0.30,
                                0.15,
                                "stage1",
                                2.0,
                                6.0,
                                4.0,
                                "[]",
                                "{}",
                            ),
                        )

                def _ins_outcome(
                    c_ep: int, status: str, matched: int | None, actual: float | None
                ) -> None:
                    conn.execute(
                        "INSERT INTO shadow_outcomes VALUES ("
                        + ",".join(["?"] * 19)
                        + ")",
                        (
                            c_ep,
                            60,
                            c_ep + 3600,
                            "S",
                            status,
                            c_ep + 3600 if status == "EXACT" else None,
                            matched,
                            None,
                            None,
                            0 if status == "EXACT" else None,
                            actual,
                            None,
                            None,
                            None,
                            None,
                            None,
                            None,
                            None,
                            "UP" if status == "EXACT" else None,
                        ),
                    )


                def _ins_scores(c_ep: int, session: str) -> None:
                    for model in self._MODELS:
                        conn.execute(
                            "INSERT INTO shadow_scores VALUES ("
                            + ",".join(["?"] * 15)
                            + ")",
                            (
                                c_ep,
                                60,
                                model,
                                session,
                                c_ep + 3600,
                                100.0,
                                100.0,
                                40.0,
                                40.0,
                                25.0,
                                25.0,
                                1,
                                1,
                                0.1,
                                0.1,
                            ),
                        )

                _ins_cycle(c_a, "S1")
                _ins_cycle(c_b, "S2")
                _ins_cycle(c_c, "S3")
                _ins_cycle(c_d, "S4")

                _ins_preds(
                    c_a,
                    "S1",
                    {"V3.2": 10.0, "V3.1": 8.0, "B0_zero": 0.0, "Unchanged": 0.0},
                )
                _ins_preds(c_b, "S2", {"V3.2": 20.0})
                _ins_preds(c_c, "S3", {"V3.2": 25.0})
                _ins_preds(c_d, "S4", {"V3.2": 15.0})

                _ins_outcome(c_a, "EXACT", tgt_a, origin * 1.0018)
                _ins_outcome(c_b, "LATE_EXCLUDED", None, origin * 1.0030)
                _ins_outcome(c_c, "MISSING", None, None)
                _ins_outcome(c_d, "PENDING", None, None)

                _ins_scores(c_a, "S1")
                conn.commit()
            finally:
                conn.close()


            block = load_pod_v32_timeline_block(
                db,
                soak_status_path=soak_path,
                hours=48,
                now_epoch=now_ep,
                ohlcv_db_path=ohlcv_db,
            )
            self.assertTrue(block["available"])
            self.assertTrue(block["has_points"])
            self.assertEqual(list(block["series_order"]), list(POD_V32_SERIES_ORDER))
            h60 = block["horizons"]["60m"]

            v32_pts = h60["series"]["V3.2"]
            self.assertEqual(len(v32_pts), 4)
            statuses = {
                p["origin_epoch"]: (p["status"], p["settlement_status"])
                for p in v32_pts
            }
            self.assertEqual(statuses[c_a], ("matured", "EXACT"))
            self.assertEqual(statuses[c_b], ("excluded", "LATE_EXCLUDED"))
            self.assertEqual(statuses[c_c], ("excluded", "MISSING"))
            self.assertEqual(statuses[c_d], ("pending", "PENDING"))

            matured = [p for p in v32_pts if p["status"] == "matured"][0]
            # The ledger settlement price stays authoritative; the OHLCV close is
            # exposed only as a signed revision so MAE/skill remain 100%
            # consistent with the shadow_scores Energy/Winkler metrics.
            ledger_settlement = int(round(origin * 1.0018))
            self.assertEqual(matured["actual_abshodeh_toman"], ledger_settlement)
            self.assertEqual(matured["ohlcv_actual_abshodeh_toman"], closed_px)
            self.assertEqual(
                matured["actual_price_revision_toman"],
                closed_px - ledger_settlement,
            )
            self.assertEqual(
                matured["price_error_toman"],
                ledger_settlement - matured["pred_abshodeh_toman"],
            )
            self.assertEqual(matured["xau_p50_bps"], 2.0)
            self.assertEqual(matured["herat_p50_bps"], 6.0)
            self.assertEqual(matured["bubble_p50_bps"], 4.0)
            self.assertEqual(matured["calibration_stage"], "stage1")
            self.assertEqual(matured["venue_regime"], "XAU_OPEN")
            self.assertEqual(matured["tehran_session_id"], "S1")
            self.assertEqual(matured["offer_count_window"], 12)
            self.assertEqual(matured["incremental_inference_ms"], 8.0)
            self.assertEqual(matured["bundle_id"], "bundle-v32")
            self.assertFalse(matured["ttm_enabled"])
            self.assertEqual(matured["signed_lag_sec"], 0)
            self.assertLess(matured["p10_toman"], matured["pred_abshodeh_toman"])
            self.assertGreater(matured["p90_toman"], matured["pred_abshodeh_toman"])

            # Excluded rows carry predictions but no realized metrics whatsoever.
            for c_ep, expected in ((c_b, "LATE_EXCLUDED"), (c_c, "MISSING")):
                pt = [p for p in v32_pts if p["origin_epoch"] == c_ep][0]
                self.assertEqual(pt["settlement_status"], expected)
                self.assertIsNone(pt["actual_abshodeh_toman"])
                self.assertIsNone(pt["price_error_toman"])
                self.assertIsNone(pt["energy_score_bps"])
                self.assertIsNone(pt["winkler_80_bps"])
                self.assertIsNone(pt["in_band_80"])
                self.assertIsNone(pt["brier_3class"])

            sb = h60["scoreboard"]
            self.assertEqual(sb["exact_count"], 1)
            self.assertEqual(sb["matured_count"], 1)
            self.assertEqual(sb["pending_count"], 1)
            self.assertEqual(sb["excluded_count"], 2)
            self.assertEqual(sb["late_excluded_count"], 1)
            self.assertEqual(sb["missing_count"], 1)
            self.assertEqual(sb["distinct_sessions_in_window"], 4)
            # MAE / Winkler / Coverage / Energy reflect the single EXACT row only.
            raw_v32_err = abs(ledger_settlement - matured["pred_abshodeh_toman"])
            raw_unchanged_err = abs(ledger_settlement - origin)
            self.assertEqual(sb["v32_mae_toman"], int(round(raw_v32_err)))
            self.assertEqual(sb["v32_energy_score_bps"], 40.0)
            self.assertEqual(sb["v32_winkler_80_bps"], 25.0)
            self.assertEqual(sb["v32_coverage_80"], 1.0)
            self.assertEqual(sb["v32_brier_3class"], 0.1)
            self.assertEqual(sb["unchanged_mae_toman"], int(round(raw_unchanged_err)))
            self.assertEqual(
                sb["v32_skill_vs_unchanged_pct"],
                round(100.0 * (1.0 - raw_v32_err / raw_unchanged_err), 2),
            )

            # ---- build_bubble_shadow_timeline_document integration. ----
            shadow_db = root / "shadow_ledger.sqlite3"
            _create_shadow_db(shadow_db, now_epoch=now_ep)
            doc = build_bubble_shadow_timeline_document(
                {"horizon": ["60m"], "hours": ["48"]},
                ledger_path=shadow_db,
                now_epoch=now_ep,
                ohlcv_db_path=ohlcv_db,
                pod_v32_shadow_ledger_path=db,
                pod_v32_soak_status_path=soak_path,
            )
            self.assertIn("pod_v32_models", doc)
            p32 = doc["pod_v32_models"]
            self.assertTrue(p32["has_points"])
            self.assertEqual(len(p32["horizons"]["60m"]["series"]["V3.2"]), 4)
            self.assertEqual(
                p32["soak_status"]["min_independent_sessions_settled"], 3
            )
            # Charts 1-3 keys remain present and independent.
            self.assertIn("points", doc)
            self.assertIn("pod_models", doc)
            self.assertIn("pod_v3_models", doc)

    def test_pod_v32_series_meta_labels_and_preopen_copy_match_contract(self) -> None:
        source = (
            Path(__file__).resolve().parents[1]
            / "apps"
            / "coin_rate_estimator"
            / "live_server.py"
        ).read_text(encoding="utf-8")
        for label in (
            'label: "Pod V3.2 (سایه آزمایشی)"',
            'label: "B0_zero (حباب بدون تغییر)"',
            'label: "H0 (اونس + حباب، بدون هرات)"',
            'label: "X0 (هرات + حباب، بدون اونس)"',
        ):
            self.assertIn(label, source)
        # Pre-open copy must name both the Tehran open and the first timer.
        self.assertIn("۰۹:۱۵ تهران / اولین تایمر ۰۹:۲۲", source)

    def test_pod_v32_soak_status_normalizes_paired_and_cycle_counters(self) -> None:
        from core.market_intelligence.bubble_shadow_dashboard_reader import (
            load_pod_v32_timeline_block,
        )

        now_ep = 1796825000
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ledger = root / "v32_shadow_ledger.sqlite3"
            self._create_v32_schema(ledger)
            soak_path = root / "v32_shadow_soak_status.json"
            soak_path.write_text(
                json.dumps(
                    {
                        "bundle_id": "bundle-v32",
                        "bundle_sha256": "sha",
                        "mixed_bundle_hashes": True,
                        "prospective_cycle_count": 9,
                        "replay_cycle_count": 4,
                        "fully_paired_prospective_sessions_by_horizon": {
                            "30m": 5,
                            "60m": 4,
                            "240m": 2,
                            "999m": 99,
                        },
                    }
                ),
                encoding="utf-8",
            )
            block = load_pod_v32_timeline_block(
                ledger,
                soak_status_path=soak_path,
                hours=48,
                now_epoch=now_ep,
            )
            soak = block["soak_status"]
            self.assertEqual(
                soak["fully_paired_prospective_sessions_by_horizon"],
                {"30m": 5, "60m": 4, "240m": 2},
            )
            # The strictest horizon (240m -> 2) gates the paired-session counter.
            self.assertEqual(soak["min_paired_sessions_settled"], 2)
            self.assertEqual(soak["prospective_cycle_count"], 9)
            self.assertEqual(soak["replay_cycle_count"], 4)
            self.assertTrue(soak["mixed_bundle_hashes"])

if __name__ == "__main__":
    unittest.main()
