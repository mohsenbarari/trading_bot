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
import tempfile
import unittest
from unittest import mock

from core.market_intelligence.bubble_shadow_dashboard_reader import (
    build_bubble_shadow_timeline_document,
    load_bubble_shadow_tab_pills,
    load_complementary_ta_block,
    load_ta_sr_overlay_for_series,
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



if __name__ == "__main__":
    unittest.main()
