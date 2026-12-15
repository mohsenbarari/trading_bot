"""Unit tests for Phase-4 Continuous News Intelligence & Dual News Pods."""

from __future__ import annotations

import json
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest import mock

from core.market_intelligence import llm_router, news_intel as ni
from core.market_intelligence.news_intel import (
    CALENDAR_SOURCE,
    NewsIntelStore,
    NewsSourceSpec,
    RawNewsCandidate,
    analyze_pending_clusters_hybrid,
    analyze_pending_clusters_with_gemini,
    build_news_dashboard_summary,
    build_news_pod_snapshot,
    parse_rss_xml,
    parse_telegram_public_html,
    score_relevance_and_filter,
    settle_news_market_impacts,
    should_escalate_cluster_to_gemini,
)


def _create_mock_ohlcv_db(db_path: Path, bars: list[tuple[str, int, float]]) -> None:
    conn = sqlite3.connect(str(db_path))
    conn.execute(
        """
        CREATE TABLE rollup_bars (
            timeframe TEXT NOT NULL,
            series_code TEXT NOT NULL,
            bar_epoch INTEGER NOT NULL,
            open REAL, high REAL, low REAL, close REAL,
            tick_count INTEGER,
            PRIMARY KEY (timeframe, series_code, bar_epoch)
        )
        """
    )
    for series_code, bar_epoch, close in bars:
        conn.execute(
            "INSERT INTO rollup_bars VALUES ('5m', ?, ?, ?, ?, ?, ?, 10)",
            (series_code, int(bar_epoch), close, close, close, close),
        )
    conn.commit()
    conn.close()


class NewsIntelUnitTests(unittest.TestCase):
    def test_telegram_html_and_bazaar_closure_filter(self) -> None:
        src = NewsSourceSpec(
            source_id="tg_tahliil_farzad",
            domain="IRAN",
            source_type="telegram_desk",
            tier=1,
            reliability=0.84,
            url="https://t.me/s/tahliil_farzad",
            title_fa="تحلیل فرزاد",
            language="fa",
            min_relevance=0.15,
        )
        html_doc = """
        <div class="tgme_widget_message_wrap">
          <div class="tgme_widget_message" data-post="tahliil_farzad/901">
            <div class="tgme_widget_message_text">خبر فوری: بازار طلای تهران برای شنبه و یکشنبه تعطیل اعلام شد<br/>اتحادیه طلا از توقف معاملات حضوری خبر داد.</div>
            <time datetime="2026-12-09T14:00:00+00:00"></time>
          </div>
        </div>
        <div class="tgme_widget_message_wrap">
          <div class="tgme_widget_message" data-post="tahliil_farzad/902">
            <div class="tgme_widget_message_text">تبلیغات پذیرفته می شود سفارش تبلیغ برای کانال</div>
            <time datetime="2026-12-09T14:05:00+00:00"></time>
          </div>
        </div>
        """
        items = parse_telegram_public_html(html_doc, src, now_epoch=1796830000)
        self.assertEqual(len(items), 2)
        score1, keep1, bazaar1, _ = score_relevance_and_filter(items[0])
        self.assertTrue(keep1)
        self.assertTrue(bazaar1)
        self.assertGreaterEqual(score1, 0.72)

        score2, keep2, _, reason2 = score_relevance_and_filter(items[1])
        self.assertFalse(keep2)
        self.assertIn("noise_fa", reason2)

    def test_rss_and_atom_parsing(self) -> None:
        src = NewsSourceSpec(
            source_id="rss_fed",
            domain="GLOBAL",
            source_type="rss",
            tier=1,
            reliability=0.99,
            url="https://www.federalreserve.gov/feeds/press_all.xml",
            title_fa="Fed",
            language="en",
            min_relevance=0.10,
        )
        rss_xml = b"""<?xml version="1.0" encoding="UTF-8"?>
        <rss version="2.0"><channel><item>
          <title>Federal Reserve cuts interest rate by 25 bps</title>
          <link>https://www.federalreserve.gov/newsevents/pressreleases/monetary20261209a.htm</link>
          <guid>fed-2026-1209a</guid>
          <pubDate>Wed, 09 Dec 2026 19:00:00 GMT</pubDate>
          <description>FOMC voted to lower target range.</description>
        </item></channel></rss>"""
        parsed = parse_rss_xml(rss_xml, src, now_epoch=1796850000)
        self.assertEqual(len(parsed), 1)
        self.assertIn("Federal Reserve", parsed[0].title)
        score, keep, _, _ = score_relevance_and_filter(parsed[0])
        self.assertTrue(keep)
        self.assertGreater(score, 0.5)

    def test_dedup_gemini_budget_causal_snapshot_and_settlement(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            news_db = tmp_dir / "news_intel.sqlite3"
            ohlcv_db = tmp_dir / "ohlcv.sqlite3"
            store = NewsIntelStore(news_db)

            pub_ts = 1_796_824_800  # t0
            c1 = RawNewsCandidate(
                source_id="tg_tahliil_farzad",
                external_id="tahliil_farzad/101",
                domain="IRAN",
                source_type="telegram_desk",
                tier=1,
                reliability=0.84,
                language="fa",
                url="https://t.me/tahliil_farzad/101",
                title="تعطیلی بازار طلای تهران برای شنبه و یکشنبه اعلام شد",
                body="اتحادیه طلا تهران فردا و پس فردا به دلیل مصوبه صنفی بازار طلای تهران را تعطیل اعلام کرد.",
                published_epoch=pub_ts,
            )
            c2 = RawNewsCandidate(
                source_id="tg_khabar_fouri",
                external_id="Khabar_Fouri/5001",
                domain="IRAN",
                source_type="telegram_news",
                tier=1,
                reliability=0.84,
                language="fa",
                url="https://t.me/Khabar_Fouri/5001",
                title="بازار طلای تهران برای شنبه و یکشنبه تعطیل شد",
                body="طبق اعلام اتحادیه طلا بازار طلای تهران شنبه و یکشنبه تعطیل است.",
                published_epoch=pub_ts + 60,
            )
            c3 = RawNewsCandidate(
                source_id="rss_fed",
                external_id="fed-1",
                domain="GLOBAL",
                source_type="rss",
                tier=1,
                reliability=0.99,
                language="en",
                url="https://fed.gov/1",
                title="Federal Reserve surprises with dovish 25 bps rate cut",
                body="FOMC lowers benchmark interest rate and gold bullion rallies.",
                published_epoch=pub_ts,
            )
            stats = store.ingest_candidates([c1, c2, c3], now_epoch=pub_ts + 120)
            self.assertEqual(stats["new_clusters"], 2)
            self.assertEqual(stats["merged_clusters"], 1)

            def fake_gemini(clusters, *, api_key, timeout_sec=40):
                out = []
                for cl in clusters:
                    if cl["domain"] == "IRAN":
                        out.append(
                            {
                                "cluster_id": cl["cluster_id"],
                                "relevance": "HIGH",
                                "category": "IRAN_GOLD_BAZAAR",
                                "horizon": "INTRADAY",
                                "xau_direction": "NEUTRAL",
                                "iran_fx_direction": "NEUTRAL",
                                "abshodeh_direction": "BULLISH",
                                "impact_magnitude": 0.82,
                                "volatility_risk": 0.85,
                                "confidence": 0.80,
                                "bazaar_status_note_fa": "تعطیلی بازار طلای تهران",
                                "summary_fa": "تعطیلی بازار طلای تهران باعث افزایش ریسک و پرمیوم آبشده شد.",
                            }
                        )
                    else:
                        out.append(
                            {
                                "cluster_id": cl["cluster_id"],
                                "relevance": "HIGH",
                                "category": "FED_MACRO",
                                "horizon": "IMMEDIATE",
                                "xau_direction": "BULLISH",
                                "iran_fx_direction": "NEUTRAL",
                                "abshodeh_direction": "BULLISH",
                                "impact_magnitude": 0.78,
                                "volatility_risk": 0.65,
                                "confidence": 0.85,
                                "bazaar_status_note_fa": "عادی",
                                "summary_fa": "کاهش غیرمنتظره نرخ بهره فدرال رزرو محرک صعودی اونس طلا است.",
                            }
                        )
                return out, {"prompt_tokens": 300, "candidates_tokens": 180, "thoughts_tokens": 40}, None

            ai_res = analyze_pending_clusters_with_gemini(
                store,
                now_epoch=pub_ts + 180,
                api_key="dummy-key",
                daily_call_cap=1,
                call_fn=fake_gemini,
            )
            self.assertEqual(ai_res["analyzed"], 2)
            self.assertEqual(ai_res["calls"], 1)

            # Daily cap guard prevents second call on same UTC day
            c4 = RawNewsCandidate(
                source_id="rss_forexlive",
                external_id="fx-99",
                domain="GLOBAL",
                source_type="rss",
                tier=1,
                reliability=0.88,
                language="en",
                url="https://forexlive.com/99",
                title="Hot US CPI sends Treasury yields higher, weighs on XAUUSD gold",
                body="CPI inflation print above consensus puts pressure on gold.",
                published_epoch=pub_ts + 200,
            )
            store.ingest_candidates([c4], now_epoch=pub_ts + 240)
            capped = analyze_pending_clusters_with_gemini(
                store,
                now_epoch=pub_ts + 260,
                api_key="dummy-key",
                daily_call_cap=1,
                call_fn=fake_gemini,
            )
            self.assertEqual(capped["status"], "DAILY_CAP_REACHED")
            self.assertEqual(capped["calls"], 0)

            store.record_run(
                now_epoch=pub_ts + 180,
                status="OK",
                fetched_count=3,
                kept_count=3,
                new_clusters=2,
                analyzed_count=2,
                settled_count=0,
                source_health=[],
                duration_ms=100,
            )

            # Strictly causal check: BEFORE pub_ts + 180, AI analysis must NOT appear!
            pre_snap = build_news_pod_snapshot(news_db, as_of_epoch=pub_ts + 100)
            self.assertEqual(pre_snap["iran_news_pod"]["active_headline_count"], 0)

            post_snap = build_news_pod_snapshot(news_db, as_of_epoch=pub_ts + 240)
            self.assertEqual(post_snap["global_macro_news_pod"]["status"], "OK")
            self.assertEqual(post_snap["iran_news_pod"]["status"], "OK")
            self.assertTrue(post_snap["iran_news_pod"]["bazaar_closure_alert"])
            self.assertEqual(post_snap["combined_shock_multiplier"], 1.30)

            # Create causal OHLCV 5m bars (closed bar start + 300 <= epoch)
            # Origin bar closed at pub_ts (bar_epoch = pub_ts - 300)
            # +30m bar closed at pub_ts + 1800 (bar_epoch = pub_ts + 1500)
            bars = [
                ("XAUUSD", pub_ts - 300, 2650.0),
                ("XAUUSD", pub_ts + 1500, 2665.0),  # +56.6 bps -> INCREASE
                ("ABSHODEH_PAPER_TOMORROW", pub_ts - 300, 20_000_000.0),
                ("ABSHODEH_PAPER_TOMORROW", pub_ts + 1500, 20_120_000.0),  # +60 bps -> INCREASE
                ("USDT_IRT", pub_ts - 300, 70_000.0),
                ("USDT_IRT", pub_ts + 1500, 70_010.0),  # +1.4 bps -> NO_EFFECT
                ("HERAT_PAPER_TOMORROW", pub_ts - 300, 70_200.0),
                ("HERAT_PAPER_TOMORROW", pub_ts + 1500, 70_210.0),
            ]
            _create_mock_ohlcv_db(ohlcv_db, bars)
            # At pub_ts + 1700, 30m closed bar at pub_ts + 1800 isn't ready yet!
            self.assertEqual(
                settle_news_market_impacts(store, ohlcv_db_path=ohlcv_db, now_epoch=pub_ts + 1700),
                0,
            )
            # At pub_ts + 2100 (target_epoch = pub_ts + 1800 <= now - 300), settle succeeds
            settled = settle_news_market_impacts(
                store, ohlcv_db_path=ohlcv_db, now_epoch=pub_ts + 2100
            )
            self.assertEqual(settled, 8)  # 2 clusters * 4 symbols for 30m

            summary = build_news_dashboard_summary(news_db, as_of_epoch=pub_ts + 2100)
            self.assertTrue(summary["available"])
            xau_30m = next(
                r
                for r in summary["scorecard"]
                if r["symbol"] == "XAUUSD" and r["horizon_label"] == "30m"
            )
            self.assertEqual(xau_30m["increase"], 2)
            self.assertEqual(xau_30m["no_effect"], 0)
            self.assertEqual(xau_30m["ai_hits"], 1)

            abshodeh_30m = next(
                r
                for r in summary["scorecard"]
                if r["symbol"] == "ABSHODEH_PAPER_TOMORROW" and r["horizon_label"] == "30m"
            )
            self.assertEqual(abshodeh_30m["increase"], 2)
            self.assertEqual(abshodeh_30m["ai_hits"], 2)

            usdt_30m = next(
                r
                for r in summary["scorecard"]
                if r["symbol"] == "USDT_IRT" and r["horizon_label"] == "30m"
            )
            self.assertEqual(usdt_30m["no_effect"], 2)
            self.assertEqual(usdt_30m["ai_hits"], 2)

    def test_dashboard_payload_and_html_render_news_intel(self) -> None:
        from core.market_intelligence.pod_dashboard_html import (
            render_pod_scenarios_page,
        )
        from core.market_intelligence.pod_dashboard_reader import (
            load_pod_scenarios_payload,
        )

        with tempfile.TemporaryDirectory() as tmp:
            pod_dir = Path(tmp)
            now_ts = 1_796_830_000
            store = NewsIntelStore(pod_dir / "news_intel.sqlite3")
            c1 = RawNewsCandidate(
                source_id="tg_tahliil_farzad",
                external_id="tahliil_farzad/801",
                domain="IRAN",
                source_type="telegram_desk",
                tier=1,
                reliability=0.84,
                language="fa",
                url="https://t.me/tahliil_farzad/801",
                title="تعطیلی بازار طلای تهران اعلام شد",
                body="اتحادیه طلا از تعطیلی بازار طلای تهران خبر داد.",
                published_epoch=now_ts - 120,
            )
            store.ingest_candidates([c1], now_epoch=now_ts - 60)
            pending = store.fetch_pending_clusters(now_epoch=now_ts)
            store.save_analyses(
                [
                    {
                        "cluster_id": pending[0]["cluster_id"],
                        "relevance": "HIGH",
                        "category": "IRAN_GOLD_BAZAAR",
                        "horizon": "INTRADAY",
                        "xau_direction": "NEUTRAL",
                        "iran_fx_direction": "NEUTRAL",
                        "abshodeh_direction": "BULLISH",
                        "impact_magnitude": 0.85,
                        "volatility_risk": 0.90,
                        "confidence": 0.82,
                        "bazaar_status_note_fa": "تعطیلی بازار طلای تهران",
                        "summary_fa": "تعطیلی بازار باعث افزایش ریسک آبشده شد.",
                    }
                ],
                now_epoch=now_ts,
            )
            store.record_run(
                now_epoch=now_ts,
                status="OK",
                fetched_count=1,
                kept_count=1,
                new_clusters=1,
                analyzed_count=1,
                settled_count=0,
                source_health=[],
                duration_ms=50,
            )
            (pod_dir / "scenarios_latest.json").write_text(
                json.dumps(
                    {
                        "schema_version": "pod_bus_v2",
                        "tick_epoch": now_ts,
                        "generated_at_utc": "2026-12-09T14:00:00Z",
                        "market_snapshot": {"origin_abshodeh_toman": 20_000_000},
                        "pods_status": {"iran_news_pod": "OK"},
                        "horizons": {"60m": {"horizon": "60m", "scenarios": []}},
                    }
                ),
                encoding="utf-8",
            )
            payload = load_pod_scenarios_payload(pod_dir)
            self.assertTrue(payload["news_intel"]["available"])
            html_out = render_pod_scenarios_page("/pod-scenarios/data.json", payload)
            self.assertIn("pod-news-intel-panel", html_out)
            self.assertIn("Gemini 4 Hydrogen", html_out)

    def test_xau_neon_strategist_weekend_event_trigger_settlement_and_telegram(self) -> None:
        from datetime import datetime, timezone
        from core.market_intelligence.news_telegram_publisher import (
            format_high_news_telegram_html,
            format_xau_neon_telegram_html,
            publish_pending_telegram_alerts,
        )
        from core.market_intelligence.xau_cloud_strategist import (
            XAU_NEON_MODEL_ID,
            build_xau_cloud_pod_snapshot,
            is_global_xau_weekend,
            run_xau_strategist_cycle,
            should_run_xau_strategist,
        )

        # Friday 23:00 UTC -> weekend; Monday 00:00 UTC -> weekday
        fri_late = int(datetime(2026, 12, 11, 23, 0, tzinfo=timezone.utc).timestamp())
        sat_noon = int(datetime(2026, 12, 12, 12, 0, tzinfo=timezone.utc).timestamp())
        mon_open = int(datetime(2026, 12, 14, 0, 0, tzinfo=timezone.utc).timestamp())
        self.assertTrue(is_global_xau_weekend(fri_late))
        self.assertTrue(is_global_xau_weekend(sat_noon))
        self.assertFalse(is_global_xau_weekend(mon_open))

        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            news_db = tmp_dir / "news_intel.sqlite3"
            ohlcv_db = tmp_dir / "ohlcv.sqlite3"
            xau_json = tmp_dir / "xau_latest.json"
            env_file = tmp_dir / "empty.env"
            env_file.write_text("GEMINI_API_KEY=dummy-key\n", encoding="utf-8")

            t0 = sat_noon
            bars = [
                ("XAUUSD", t0 - 300, 3780.0),
                ("XAUUSD", t0 + 3300, 3805.0),  # +66.1 bps -> INCREASE
                ("ABSHODEH_PAPER_TOMORROW", t0 - 300, 114_000_000.0),
                ("ABSHODEH_PAPER_TOMORROW", t0 + 3300, 114_800_000.0),  # +70.2 bps -> INCREASE
            ]
            _create_mock_ohlcv_db(ohlcv_db, bars)

            # Seed one HIGH global news item for Telegram test + budget isolation test
            store = NewsIntelStore(news_db)
            store.ingest_candidates(
                [
                    RawNewsCandidate(
                        source_id="rss_fed",
                        external_id="fed-999",
                        domain="GLOBAL",
                        source_type="rss",
                        tier=1,
                        reliability=0.99,
                        language="en",
                        url="https://fed.gov/999",
                        title="FOMC delivers emergency 50 bps rate cut",
                        body="Federal Reserve cuts policy rate by 50 bps on growth risks.",
                        published_epoch=t0 - 180,
                    )
                ],
                now_epoch=t0 - 120,
            )
            pending = store.fetch_pending_clusters(now_epoch=t0 - 60)
            store.save_analyses(
                [
                    {
                        "cluster_id": pending[0]["cluster_id"],
                        "relevance": "HIGH",
                        "category": "FED_MACRO",
                        "horizon": "IMMEDIATE",
                        "xau_direction": "BULLISH",
                        "iran_fx_direction": "NEUTRAL",
                        "abshodeh_direction": "BULLISH",
                        "impact_magnitude": 0.90,
                        "volatility_risk": 0.85,
                        "confidence": 0.88,
                        "prob_up": 0.75,
                        "prob_down": 0.10,
                        "prob_range": 0.15,
                        "bazaar_status_note_fa": "عادی",
                        "summary_fa": "کاهش ۵۰ واحدی نرخ بهره محرک صعودی قوی برای اونس جهانی است.",
                    }
                ],
                now_epoch=t0 - 60,
            )

            seen_thinking: list[str] = []

            def fake_neon(ctx, *, api_key, thinking_level="medium", timeout_sec=75):
                seen_thinking.append(thinking_level)
                return (
                    {
                        "bias_60m": "BULLISH",
                        "bias_240m": "BULLISH",
                        "bias_24h": "BULLISH",
                        "expected_move_bps_60m": 18.0,
                        "expected_move_bps_240m": 28.0,
                        "expected_move_bps_24h": 45.0,
                        "prob_up": 0.70,
                        "prob_down": 0.10,
                        "prob_range": 0.20,
                        "confidence": 0.82,
                        "volatility_risk": 0.72,
                        "shock_band_multiplier": 1.15,
                        "priced_in_verdict": "FRESH_CATALYST",
                        "key_support_usd": 3760.0,
                        "key_resistance_usd": 3825.0,
                        "invalidation_usd": 3745.0,
                        "headline_fa": "کاهش نرخ بهره و گپ مثبت توکن‌های طلا به نفع اونس",
                        "reasoning_fa": "توکن‌های طلای ۲۴/۷ بالاتر از نرخ اسپات معامله می‌شوند و جریان کلان صعودی است.",
                    },
                    {"prompt_tokens": 1100, "candidates_tokens": 220, "thoughts_tokens": 410},
                    None,
                )

            dash = run_xau_strategist_cycle(
                db_path=news_db,
                latest_json_path=xau_json,
                env_path=env_file,
                ohlcv_db_path=ohlcv_db,
                ta_snapshot_path=tmp_dir / "missing_ta.json",
                sidecar_path=tmp_dir / "missing_cal.json",
                now_epoch=t0,
                tv_fn=lambda: {
                    "status": "OK",
                    "tickers": {
                        "OANDA:XAUUSD": {"close": 3780.0},
                        "TVC:DXY": {"close": 104.2},
                        "TVC:US10Y": {"close": 4.40},
                        "TVC:VIX": {"close": 20.5},
                    },
                    "derived": {
                        "comex_basis_usd": 18.5,
                        "gold_silver_ratio": 82.0,
                        "tokenized_gold_composite": 3792.0,
                        "tokenized_vs_spot_gap_bps": 31.7,
                    },
                },
                paxg_fn=lambda: {"status": "OK", "mark_price": 3791.0, "funding_rate_8h_bps": 1.2},
                okx_fn=lambda: {"status": "OK", "last": 3793.0},
                cot_fn=lambda db, now_epoch: {"status": "FRESH", "mm_net_pct_oi": 26.4, "report_date": "2026-12-08"},
                call_fn=fake_neon,
            )
            self.assertTrue(dash["available"])
            self.assertEqual(dash["snapshot"]["anchor_mode"], "TOKENIZED_WEEKEND")
            self.assertEqual(dash["calls_today"], 1)
            # Budget separation check: hydrogen remains 0 calls
            self.assertEqual(store.get_budget_status(now_epoch=t0)["calls_today"], 0)
            self.assertEqual(
                store.get_budget_status(now_epoch=t0, model_id=XAU_NEON_MODEL_ID)["calls_today"],
                1,
            )

            # Strictly causal check before t0 returns RESERVED
            self.assertFalse(build_xau_cloud_pod_snapshot(news_db, as_of_epoch=t0 - 1)["available"])
            snap_ok = build_xau_cloud_pod_snapshot(news_db, as_of_epoch=t0 + 60)
            self.assertEqual(snap_ok["status"], "OK")
            # Phase-4F: emitted 240m size is verdict-shrunk (FRESH_CATALYST 0.72x
            # of 28bps) and horizon-dampened (x0.55, 22 bps cap).
            self.assertGreater(snap_ok["horizon_bps"]["240m"], 11.0)
            self.assertLessEqual(snap_ok["horizon_bps"]["240m"], 11.1)
            self.assertLessEqual(snap_ok["shock_band_multiplier"], 1.30)

            # Event-driven re-trigger enforces 45m cooldown at t0+1100, triggers with thinkingLevel="high" once >= 2700s elapsed
            store.ingest_candidates(
                [
                    RawNewsCandidate(
                        source_id="rss_bbc_me",
                        external_id="bbc-999",
                        domain="GLOBAL",
                        source_type="rss",
                        tier=1,
                        reliability=0.90,
                        language="en",
                        url="https://bbc.co.uk/999",
                        title="Sudden Middle East strike escalation rattles markets",
                        body="Explosions reported near strategic corridor.",
                        published_epoch=t0 + 1000,
                    )
                ],
                now_epoch=t0 + 1020,
            )
            p2 = store.fetch_pending_clusters(now_epoch=t0 + 1050)
            store.save_analyses(
                [
                    {
                        "cluster_id": p2[0]["cluster_id"],
                        "relevance": "HIGH",
                        "story_key": "mideast_strike_escalation",
                        "novelty": "NEW_CATALYST",
                        "duplicate_of_cluster_id": 0,
                        "category": "GEOPOLITICS",
                        "horizon": "IMMEDIATE",
                        "xau_direction": "BULLISH",
                        "iran_fx_direction": "BULLISH",
                        "abshodeh_direction": "BULLISH",
                        "impact_magnitude": 0.92,
                        "volatility_risk": 0.90,
                        "confidence": 0.88,
                        "prob_up": 0.78,
                        "prob_down": 0.10,
                        "prob_range": 0.12,
                        "bazaar_status_note_fa": "عادی",
                        "summary_fa": "تشدید ناگهانی تنش منطقه‌ای محرک تقاضای امن طلاست.",
                    }
                ],
                now_epoch=t0 + 1050,
            )
            due_early, reason_early, _ = should_run_xau_strategist(news_db, now_epoch=t0 + 1100)
            self.assertFalse(due_early)
            self.assertEqual(reason_early, "COOLDOWN")

            due, reason, thk = should_run_xau_strategist(news_db, now_epoch=t0 + 2760)
            self.assertTrue(due)
            self.assertEqual(reason, "EVENT_DRIVEN_HIGH_NEWS")
            self.assertEqual(thk, "high")

            # Settle 60m outcomes at t0 + 3900
            dash2 = run_xau_strategist_cycle(
                db_path=news_db,
                latest_json_path=xau_json,
                env_path=env_file,
                ohlcv_db_path=ohlcv_db,
                ta_snapshot_path=tmp_dir / "missing_ta.json",
                sidecar_path=tmp_dir / "missing_cal.json",
                now_epoch=t0 + 3900,
                tv_fn=lambda: {"status": "OK", "tickers": {}, "derived": {}},
                paxg_fn=lambda: {"status": "ERROR"},
                okx_fn=lambda: {"status": "ERROR"},
                cot_fn=lambda db, now_epoch: {"status": "ERROR"},
                call_fn=fake_neon,
            )
            self.assertIn("high", seen_thinking)
            xau_60m = next(
                r for r in dash2["scorecard"] if r["symbol"] == "XAUUSD" and r["horizon_label"] == "60m"
            )
            self.assertEqual(xau_60m["hits"], 1)

            # Telegram publisher: unconfigured fails open cleanly
            unconf = publish_pending_telegram_alerts(news_db, env_path=env_file, now_epoch=t0 + 1100)
            self.assertEqual(unconf["status"], "SKIPPED_UNCONFIGURED")

            # Configured Telegram sends HIGH news (2) + latest Neon brief (1) with idempotent dedup
            env_file.write_text(
                "GEMINI_API_KEY=dummy\nNEWS_TG_BOT_TOKEN=123:abc\nNEWS_TG_CHANNEL_ID=@test_ch\n",
                encoding="utf-8",
            )
            sent_msgs: list[str] = []

            def fake_send(tok, ch, text):
                sent_msgs.append(text)
                return True, str(len(sent_msgs))

            pub1 = publish_pending_telegram_alerts(
                news_db, env_path=env_file, now_epoch=t0 + 1100, send_fn=fake_send
            )
            self.assertEqual(pub1["status"], "OK")
            self.assertEqual(pub1["sent_news"], 2)
            self.assertEqual(pub1["sent_xau"], 1)
            self.assertTrue(any("احتمالات" in m for m in sent_msgs))

            # Second run sends zero duplicates!
            pub2 = publish_pending_telegram_alerts(
                news_db, env_path=env_file, now_epoch=t0 + 1160, send_fn=fake_send
            )
            self.assertEqual(pub2["sent_news"], 0)
            self.assertEqual(pub2["sent_xau"], 0)

    def test_gnews_publisher_filter_and_price_recap_rejection(self) -> None:
        src_gnews = NewsSourceSpec(
            source_id="rss_gnews_gold",
            domain="GLOBAL",
            source_type="rss",
            tier=2,
            reliability=0.83,
            url="https://news.google.com/rss/search?q=gold",
            title_fa="GNews Gold",
            language="en",
            min_relevance=0.22,
        )
        rss_xml = b"""<?xml version="1.0" encoding="UTF-8"?>
        <rss version="2.0"><channel>
          <item>
            <title>Gold Price Tops $3,750/oz After Fed Rate Hike - BigGo Finance</title>
            <link>https://example.com/1</link>
            <guid>g1</guid>
            <pubDate>Wed, 09 Dec 2026 20:55:00 GMT</pubDate>
            <description>Gold Price Tops $3,750/oz After Fed Rate Hike BigGo Finance</description>
          </item>
          <item>
            <title>Gold price slides as Fed signals 50 bps more tightening in 2027 - FXStreet</title>
            <link>https://example.com/2</link>
            <guid>g2</guid>
            <pubDate>Wed, 09 Dec 2026 19:14:00 GMT</pubDate>
            <description>Federal Reserve signals two hikes in 2027 putting pressure on gold bullion.</description>
          </item>
          <item>
            <title>Gold Could Fall Before It Rallies | Michael Pento - Reuters</title>
            <link>https://example.com/3</link>
            <guid>g3</guid>
            <pubDate>Wed, 09 Dec 2026 21:00:00 GMT</pubDate>
            <description>Analyst commentary on gold price.</description>
          </item>
        </channel></rss>"""
        parsed = parse_rss_xml(rss_xml, src_gnews, now_epoch=1_796_850_000)
        self.assertEqual(len(parsed), 3)
        self.assertEqual(parsed[1].title, "Gold price slides as Fed signals 50 bps more tightening in 2027")

        _, keep_untrusted, _, r1 = score_relevance_and_filter(parsed[0])
        self.assertFalse(keep_untrusted)
        self.assertIn("untrusted_gnews_publisher", r1)

        _, keep_trusted, _, _ = score_relevance_and_filter(parsed[1])
        self.assertTrue(keep_trusted)

        _, keep_recap, _, r3 = score_relevance_and_filter(parsed[2])
        self.assertFalse(keep_recap)
        self.assertIn("price_recap_en", r3)

        daily_fa = RawNewsCandidate(
            source_id="rss_donya",
            external_id="d1",
            domain="IRAN",
            source_type="rss",
            tier=1,
            reliability=0.90,
            language="fa",
            url="https://donya.ir/1",
            title="قیمت طلا و سکه امروز پنجشنبه 19 آذر 1405 / افزایش قیمت طلای 18 عیار",
            body="جدول قیمت طلا و سکه امروز در بازار تهران اعلام شد.",
            published_epoch=1_796_850_000,
        )
        _, keep_fa_recap, _, r_fa = score_relevance_and_filter(daily_fa)
        self.assertFalse(keep_fa_recap)
        self.assertIn("price_recap_fa", r_fa)

    def test_bilingual_cross_domain_dedup_and_layer2_story_consolidation(self) -> None:
        from core.market_intelligence.news_telegram_publisher import (
            publish_pending_telegram_alerts,
        )
        from core.market_intelligence.xau_cloud_strategist import (
            should_run_xau_strategist,
        )

        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            news_db = tmp_dir / "news_intel.sqlite3"
            env_file = tmp_dir / "tg.env"
            env_file.write_text(
                "GEMINI_API_KEY=k\nNEWS_TG_BOT_TOKEN=1:a\nNEWS_TG_CHANNEL_ID=ID: -100123456\n",
                encoding="utf-8",
            )
            store = NewsIntelStore(news_db)
            t0 = 1_796_842_800  # 19:00 UTC

            # Cross-language / cross-source rehashes of the SAME 25bps Fed hike collapse in Layer 1
            fed_items = [
                RawNewsCandidate(
                    source_id="rss_fed",
                    external_id="fed-stmt",
                    domain="GLOBAL",
                    source_type="rss",
                    tier=1,
                    reliability=0.99,
                    language="en",
                    url="https://fed.gov/1",
                    title="Federal Reserve raises interest rates by 25 bps in final meeting",
                    body="FOMC hikes rates 25 bps and signals more tightening in 2027.",
                    published_epoch=t0,
                ),
                RawNewsCandidate(
                    source_id="rss_gnews_gold",
                    external_id="fxs-1",
                    domain="GLOBAL",
                    source_type="rss",
                    tier=2,
                    reliability=0.83,
                    language="en",
                    url="https://fxstreet.com/1",
                    title="Gold price slides as Fed raises interest rates and signals 2027 hikes",
                    body="Spot gold fell after the Federal Reserve hike.",
                    published_epoch=t0 + 600,
                    raw_meta={"gnews_publisher": "FXStreet"},
                ),
                RawNewsCandidate(
                    source_id="tg_khabar_fouri",
                    external_id="kf-1",
                    domain="IRAN",
                    source_type="telegram_news",
                    tier=1,
                    reliability=0.84,
                    language="fa",
                    url="https://t.me/Khabar_Fouri/1",
                    title="فوری / بانک مرکزی آمریکا نرخ بهره را 25 واحد پایه افزایش داد",
                    body="فدرال رزرو نرخ بهره را به میزان 25 واحد پایه افزایش داد.",
                    published_epoch=t0 + 900,
                ),
                RawNewsCandidate(
                    source_id="tg_tahliil_farzad",
                    external_id="tf-1",
                    domain="IRAN",
                    source_type="telegram_desk",
                    tier=1,
                    reliability=0.84,
                    language="fa",
                    url="https://t.me/tahliil_farzad/1",
                    title="طبق پیش بینی ها نرخ بهره آمریکا با افزایش 25 صدم درصدی اعلام شد",
                    body="نرخ بهره آمریکا 25 صدم درصد افزایش یافت.",
                    published_epoch=t0 + 1000,
                ),
            ]
            st = store.ingest_candidates(fed_items, now_epoch=t0 + 1100)
            self.assertEqual(st["new_clusters"], 1)
            self.assertEqual(st["merged_clusters"], 3)

            # A distinct update (Warsh dovish presser) stays a separate cluster!
            presser = RawNewsCandidate(
                source_id="rss_forexlive",
                external_id="fl-presser",
                domain="GLOBAL",
                source_type="rss",
                tier=1,
                reliability=0.88,
                language="en",
                url="https://forexlive.com/presser",
                title="Fed Chair Warsh dovish press conference remarks weigh on Treasury yields",
                body="Gold hits session high as Warsh sounds dovish in press conference.",
                published_epoch=t0 + 3600,
            )
            st2 = store.ingest_candidates([presser], now_epoch=t0 + 3660)
            self.assertEqual(st2["new_clusters"], 1)

            # Smart coalescing: 2nd urgent batch triggers immediately and includes recent_stories
            captured_recent: list[list[dict]] = []

            def fake_gemini_dedup(clusters, *, api_key, recent_stories=None, timeout_sec=40):
                captured_recent.append(list(recent_stories or []))
                out = []
                for idx, cl in enumerate(clusters):
                    out.append(
                        {
                            "cluster_id": cl["cluster_id"],
                            "relevance": "HIGH",
                            "story_key": "fed_dec_hike_25bps" if idx == 0 else "fed_warsh_presser",
                            "novelty": "NEW_CATALYST",
                            "duplicate_of_cluster_id": 0,
                            "category": "FED_MACRO",
                            "horizon": "IMMEDIATE",
                            "xau_direction": "BEARISH" if idx == 0 else "BULLISH",
                            "iran_fx_direction": "NEUTRAL",
                            "abshodeh_direction": "BEARISH" if idx == 0 else "BULLISH",
                            "impact_magnitude": 0.80,
                            "volatility_risk": 0.70,
                            "confidence": 0.85,
                            "bazaar_status_note_fa": "عادی",
                            "summary_fa": "تحلیل خبر فدرال رزرو.",
                        }
                    )
                return out, {"prompt_tokens": 200, "candidates_tokens": 100, "thoughts_tokens": 20}, None

            res_ai = analyze_pending_clusters_with_gemini(
                store, now_epoch=t0 + 3700, api_key="k", call_fn=fake_gemini_dedup
            )
            self.assertEqual(res_ai["analyzed"], 2)

            # Now simulate an unrelatedly phrased rehash that bypasses Layer 1, caught by Layer 2
            rehash = RawNewsCandidate(
                source_id="rss_aljazeera",
                external_id="aj-rehash",
                domain="GLOBAL",
                source_type="rss",
                tier=2,
                reliability=0.85,
                language="en",
                url="https://aljazeera.com/99",
                title="Bullion retreats as Washington policymakers extend restrictive borrowing costs",
                body="Bullion traders weighed tighter policy signals late Wednesday.",
                published_epoch=t0 + 4000,
            )
            st3 = store.ingest_candidates([rehash], now_epoch=t0 + 4020)
            self.assertEqual(st3["new_clusters"], 1)

            def fake_gemini_dup_catch(clusters, *, api_key, recent_stories=None, timeout_sec=40):
                captured_recent.append(list(recent_stories or []))
                return (
                    [
                        {
                            "cluster_id": clusters[0]["cluster_id"],
                            "relevance": "HIGH",  # Even if Gemini forgot to lower relevance!
                            "story_key": "fed_dec_hike_25bps",
                            "novelty": "DUPLICATE_REHASH",
                            "duplicate_of_cluster_id": 1,
                            "category": "FED_MACRO",
                            "horizon": "IMMEDIATE",
                            "xau_direction": "BEARISH",
                            "iran_fx_direction": "NEUTRAL",
                            "abshodeh_direction": "BEARISH",
                            "impact_magnitude": 0.70,
                            "volatility_risk": 0.60,
                            "confidence": 0.80,
                            "bazaar_status_note_fa": "عادی",
                            "summary_fa": "تکرار خبر افزایش نرخ بهره.",
                        }
                    ],
                    {"prompt_tokens": 150, "candidates_tokens": 80, "thoughts_tokens": 10},
                    None,
                )

            analyze_pending_clusters_with_gemini(
                store,
                now_epoch=t0 + 4050,
                api_key="k",
                coalesce=False,
                call_fn=fake_gemini_dup_catch,
            )
            self.assertGreaterEqual(len(captured_recent[-1]), 2)

            with sqlite3.connect(news_db) as conn:
                dup_row = conn.execute(
                    """
                    SELECT c.canonical_cluster_id, c.novelty, a.relevance,
                           (SELECT COUNT(*) FROM news_market_impacts i WHERE i.cluster_id = c.cluster_id)
                    FROM news_clusters c JOIN news_analyses a ON a.cluster_id = c.cluster_id
                    WHERE c.canonical_title LIKE 'Bullion retreats%'
                    """
                ).fetchone()
            self.assertEqual(dup_row[0], 1)
            self.assertEqual(dup_row[1], "DUPLICATE_REHASH")
            self.assertEqual(dup_row[2], "LOW")
            self.assertEqual(dup_row[3], 0)

            # Seed an XAU Neon run right at t0+3700; duplicate rehash at t0+4050 must NOT trigger Neon!
            with sqlite3.connect(news_db) as conn:
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS xau_strategist_analyses (
                        analysis_id INTEGER PRIMARY KEY AUTOINCREMENT,
                        ts_epoch INTEGER NOT NULL, trigger_reason TEXT NOT NULL,
                        model_id TEXT NOT NULL, thinking_level TEXT NOT NULL,
                        anchor_mode TEXT NOT NULL, spot_xau_usd REAL,
                        tokenized_gold_usd REAL, weekend_gap_bps REAL,
                        bias_60m TEXT NOT NULL, bias_240m TEXT NOT NULL, bias_24h TEXT NOT NULL,
                        expected_move_bps_60m REAL NOT NULL, expected_move_bps_240m REAL NOT NULL,
                        expected_move_bps_24h REAL NOT NULL, prob_up REAL NOT NULL,
                        prob_down REAL NOT NULL, prob_range REAL NOT NULL,
                        confidence REAL NOT NULL, volatility_risk REAL NOT NULL,
                        shock_band_multiplier REAL NOT NULL, priced_in_verdict TEXT NOT NULL,
                        key_support_usd REAL, key_resistance_usd REAL, invalidation_usd REAL,
                        headline_fa TEXT NOT NULL, reasoning_fa TEXT NOT NULL,
                        context_json TEXT NOT NULL, raw_response_json TEXT NOT NULL,
                        telegram_sent_epoch INTEGER, telegram_message_id TEXT
                    )
                    """
                )
                conn.execute(
                    """
                    INSERT INTO xau_strategist_analyses (
                        ts_epoch, trigger_reason, model_id, thinking_level, anchor_mode,
                        bias_60m, bias_240m, bias_24h, expected_move_bps_60m,
                        expected_move_bps_240m, expected_move_bps_24h, prob_up, prob_down,
                        prob_range, confidence, volatility_risk, shock_band_multiplier,
                        priced_in_verdict, headline_fa, reasoning_fa, context_json, raw_response_json
                    ) VALUES (?, 'INITIAL', 'm', 'medium', 'SPOT', 'BEARISH', 'BEARISH', 'BEARISH',
                              -15, -20, -25, 0.2, 0.6, 0.2, 0.7, 0.6, 1.15, 'FRESH_CATALYST',
                              'تیتر', 'دلیل', '{}', '{}')
                    """,
                    (t0 + 3700,),
                )
            due_dup, reason_dup, _ = should_run_xau_strategist(news_db, now_epoch=t0 + 6800)
            self.assertFalse(due_dup)
            self.assertEqual(reason_dup, "COOLDOWN")

            # Layer-3 Telegram pre-send guard + ID: prefix stripping
            sent_texts: list[str] = []
            pub = publish_pending_telegram_alerts(
                news_db,
                env_path=env_file,
                now_epoch=t0 + 4100,
                send_fn=lambda tok, ch, txt: (sent_texts.append(f"{ch}:{txt}") or True, str(len(sent_texts))),
            )
            self.assertEqual(pub["sent_news"], 2)  # Fed hike + Warsh presser (NOT the rehash!)
            self.assertEqual(pub["sent_xau"], 1)
            self.assertTrue(all(x.startswith("-100123456:") for x in sent_texts))

    def test_smart_batch_coalescing_and_layer3_suppression_and_dashboard_filters(self) -> None:
        from core.market_intelligence.news_telegram_publisher import (
            publish_pending_telegram_alerts,
        )
        from core.market_intelligence.pod_dashboard_html import (
            render_pod_scenarios_page,
        )

        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            news_db = tmp_dir / "news_intel.sqlite3"
            env_file = tmp_dir / "tg.env"
            env_file.write_text(
                "GEMINI_API_KEY=k\nNEWS_TG_BOT_TOKEN=1:a\nNEWS_TG_CHANNEL_ID=-1001\n",
                encoding="utf-8",
            )
            store = NewsIntelStore(news_db)
            t0 = 1_796_842_800

            # Single non-urgent item waits to form a bigger batch!
            low_urgency = RawNewsCandidate(
                source_id="rss_donya",
                external_id="d-low-1",
                domain="IRAN",
                source_type="rss",
                tier=2,
                reliability=0.80,
                language="fa",
                url="https://donya.ir/low1",
                title="نشست بررسی نرخ تورم و سیاست نقدینگی در اتاق بازرگانی برگزار شد",
                body="کارشناسان درباره تورم و نقدینگی گفتگو کردند.",
                published_epoch=t0,
            )
            store.ingest_candidates([low_urgency], now_epoch=t0 + 10)
            wait_res = analyze_pending_clusters_with_gemini(
                store, now_epoch=t0 + 60, api_key="k", call_fn=lambda c, **kw: ([], {}, None)
            )
            self.assertEqual(wait_res["status"], "BATCHING_WAIT")
            self.assertEqual(wait_res["calls"], 0)

            # Once >= 18m elapsed, coalescer flushes even a single item
            flush_res = analyze_pending_clusters_with_gemini(
                store,
                now_epoch=t0 + 1200,
                api_key="k",
                call_fn=lambda c, **kw: (
                    [
                        {
                            "cluster_id": c[0]["cluster_id"],
                            "relevance": "MEDIUM",
                            "story_key": "tehran_chamber_inflation",
                            "novelty": "NEW_CATALYST",
                            "duplicate_of_cluster_id": 0,
                            "category": "IRAN_FX_POLICY",
                            "horizon": "INTRADAY",
                            "xau_direction": "NEUTRAL",
                            "iran_fx_direction": "NEUTRAL",
                            "abshodeh_direction": "NEUTRAL",
                            "impact_magnitude": 0.4,
                            "volatility_risk": 0.3,
                            "confidence": 0.7,
                            "bazaar_status_note_fa": "عادی",
                            "summary_fa": "بررسی تورم و نقدینگی در اتاق بازرگانی.",
                        }
                    ],
                    {"prompt_tokens": 100, "candidates_tokens": 50, "thoughts_tokens": 10},
                    None,
                ),
            )
            self.assertEqual(flush_res["status"], "OK")
            self.assertEqual(flush_res["calls"], 1)

            # Test Layer-3 Telegram guard directly when two HIGH items share story_key or >90m XAU cooldown
            c_hi1 = RawNewsCandidate(
                source_id="rss_bbc_me",
                external_id="bbc-1",
                domain="GLOBAL",
                source_type="rss",
                tier=1,
                reliability=0.90,
                language="en",
                url="https://bbc.co.uk/1",
                title="EU imposes sweeping energy sanctions on Gulf shipping routes",
                body="Sanctions package targets tankers and port insurance.",
                published_epoch=t0 + 1300,
            )
            c_hi2 = RawNewsCandidate(
                source_id="rss_aljazeera",
                external_id="aj-2",
                domain="GLOBAL",
                source_type="rss",
                tier=2,
                reliability=0.85,
                language="en",
                url="https://aj.com/2",
                title="Bullion surges after crude oil insurers halt Hormuz transit",
                body="Gold rallied as maritime insurance withdrawals disrupted crude supply.",
                published_epoch=t0 + 1400,
            )
            store.ingest_candidates([c_hi1, c_hi2], now_epoch=t0 + 1420)
            p_rows = store.fetch_pending_clusters(now_epoch=t0 + 1430)
            store.save_analyses(
                [
                    {
                        "cluster_id": p_rows[0]["cluster_id"],
                        "relevance": "HIGH",
                        "story_key": "eu_maritime_sanctions",
                        "novelty": "NEW_CATALYST",
                        "duplicate_of_cluster_id": 0,
                        "category": "GEOPOLITICS",
                        "horizon": "INTRADAY",
                        "xau_direction": "BULLISH",
                        "iran_fx_direction": "NEUTRAL",
                        "abshodeh_direction": "BULLISH",
                        "impact_magnitude": 0.78,
                        "volatility_risk": 0.72,
                        "confidence": 0.85,
                        "bazaar_status_note_fa": "عادی",
                        "summary_fa": "تحریم جدید انرژی اروپا.",
                        "event_theme": "SANCTIONS_OIL_EXPORT",
                        "escalation_level": "REGIME_SHIFT",
                    },
                    {
                        "cluster_id": p_rows[1]["cluster_id"],
                        "relevance": "HIGH",
                        "story_key": "eu_maritime_sanctions",
                        "novelty": "MATERIAL_UPDATE",
                        "duplicate_of_cluster_id": 0,
                        "category": "GEOPOLITICS",
                        "horizon": "INTRADAY",
                        "xau_direction": "BULLISH",
                        "iran_fx_direction": "NEUTRAL",
                        "abshodeh_direction": "BULLISH",
                        "impact_magnitude": 0.76,
                        "volatility_risk": 0.70,
                        "confidence": 0.82,
                        "bazaar_status_note_fa": "عادی",
                        "summary_fa": "تکمیل خبر تحریم دریایی.",
                        "event_theme": "SANCTIONS_OIL_EXPORT",
                        "escalation_level": "REGIME_SHIFT",
                    },
                ],
                now_epoch=t0 + 1440,
            )
            sent: list[str] = []
            tg_res = publish_pending_telegram_alerts(
                news_db,
                env_path=env_file,
                now_epoch=t0 + 1500,
                send_fn=lambda tok, ch, txt: (sent.append(txt) or True, str(len(sent))),
            )
            self.assertEqual(tg_res["sent_news"], 1)
            self.assertEqual(tg_res["suppressed_news"], 1)

            dash_sum = build_news_dashboard_summary(news_db, as_of_epoch=t0 + 1500)
            self.assertIn("high_unique", dash_sum["counts"])
            self.assertIn("telegram_suppressed_count", dash_sum["counts"])
            html_doc = render_pod_scenarios_page(
                "/pod-scenarios/data.json",
                {
                    "available": True,
                    "schema_version": "pod_bus_v2",
                    "horizons": {"60m": {"horizon": "60m", "scenarios": []}},
                    "news_intel": dash_sum,
                },
            )
            self.assertIn("pod-news-filter-bar", html_doc)
            self.assertIn("data-news-rel", html_doc)
            self.assertIn("data-news-dom", html_doc)
            self.assertIn("data-news-tg", html_doc)

    def test_bazaar_closure_stays_distinct_from_general_holiday_and_session_wraps_filtered(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            news_db = Path(tmp) / "news_intel.sqlite3"
            store = NewsIntelStore(news_db)
            t0 = 1_796_810_000

            items = [
                RawNewsCandidate(
                    source_id="rss_forexlive",
                    external_id="fl-wrap",
                    domain="GLOBAL",
                    source_type="rss",
                    tier=1,
                    reliability=0.88,
                    language="en",
                    url="https://forexlive.com/wrap",
                    title="investingLive European session wrap: Dollar holds steady, tech jitters linger as Fed looms",
                    body="FOMC preview: Fed rate decision ahead, interest rate expectations mixed.",
                    published_epoch=t0,
                ),
                RawNewsCandidate(
                    source_id="tg_entekhab_ir",
                    external_id="ent-breakfast",
                    domain="IRAN",
                    source_type="telegram_news",
                    tier=1,
                    reliability=0.88,
                    language="fa",
                    url="https://t.me/entekhab_ir/1",
                    title="#صبحانه_خبری ، 19 آذر 1405؛ از پیام رهبر انقلاب تا دلار و طلا",
                    body="مرور اخبار صبحگاهی دلار و بازار.",
                    published_epoch=t0 + 60,
                ),
                RawNewsCandidate(
                    source_id="tg_entekhab_ir",
                    external_id="ent-holiday",
                    domain="IRAN",
                    source_type="telegram_news",
                    tier=1,
                    reliability=0.88,
                    language="fa",
                    url="https://t.me/entekhab_ir/2",
                    title="عسگری دبیر کمیته انرژی کشور: دستور تعطیلی حداقل سه روزه استان تهران صادر شد",
                    body="به دلیل صرفه جویی انرژی دستور تعطیلی حداقل سه روزه ادارات استان تهران صادر شد.",
                    published_epoch=t0 + 120,
                ),
                RawNewsCandidate(
                    source_id="tg_tahliil_farzad",
                    external_id="tf-bazaar",
                    domain="IRAN",
                    source_type="telegram_desk",
                    tier=1,
                    reliability=0.84,
                    language="fa",
                    url="https://t.me/tahliil_farzad/11",
                    title="اطلاعیه تعطیلی بازار طلای تهران در روزهای شنبه و یکشنبه",
                    body="بازار طلای تهران به اعلام اتحادیه طلا روزهای شنبه و یکشنبه تعطیل است.",
                    published_epoch=t0 + 180,
                ),
                RawNewsCandidate(
                    source_id="tg_khabar_fouri",
                    external_id="kf-hike",
                    domain="IRAN",
                    source_type="telegram_news",
                    tier=1,
                    reliability=0.84,
                    language="fa",
                    url="https://t.me/Khabar_Fouri/239",
                    title="بانک مرکزی آمریکا نرخ بهره را به میزان 25 واحد پایه افزایش داد",
                    body="فدرال رزرو نرخ بهره را ۲۵ واحد پایه بالا برد.",
                    published_epoch=t0 + 240,
                ),
            ]
            st = store.ingest_candidates(items, now_epoch=t0 + 300)
            # Wrap & breakfast dropped by CPU filter; holiday, bazaar closure, and Fed hike each stay distinct!
            self.assertEqual(st["kept_new"], 3)
            self.assertEqual(st["new_clusters"], 3)
            self.assertEqual(st["merged_clusters"], 0)

    def test_rich_persian_telegram_format_and_strict_impact_gate_and_body_merge(self) -> None:
        from core.market_intelligence.news_telegram_publisher import (
            format_high_news_telegram_html,
            is_telegram_worthy_news,
            publish_pending_telegram_alerts,
        )

        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            news_db = tmp_dir / "news_intel.sqlite3"
            env_file = tmp_dir / "tg.env"
            env_file.write_text(
                "GEMINI_API_KEY=k\nNEWS_TG_BOT_TOKEN=1:a\nNEWS_TG_CHANNEL_ID=-1001\n",
                encoding="utf-8",
            )
            store = NewsIntelStore(news_db)
            t0 = 1_796_842_800

            # Merge stub body with longer fuller body from same story before analysis
            short_stub = RawNewsCandidate(
                source_id="rss_gnews_iran",
                external_id="gnews-hormuz-1",
                domain="IRAN",
                source_type="rss",
                tier=2,
                reliability=0.83,
                language="en",
                url="https://aa.com.tr/hormuz",
                title="Iran says oil tanker caught fire after hitting mine in Strait of Hormuz",
                body="Iran says oil tanker caught fire after hitting mine in Strait of Hormuz",
                published_epoch=t0,
                raw_meta={"gnews_publisher": "Anadolu Ajansı"},
            )
            full_report = RawNewsCandidate(
                source_id="tg_khabar_fouri",
                external_id="kf-hormuz-1",
                domain="IRAN",
                source_type="telegram_news",
                tier=1,
                reliability=0.84,
                language="fa",
                url="https://t.me/Khabar_Fouri/9001",
                title="برخورد یک نفتکش با مین در تنگه هرمز و آتش‌سوزی شدید",
                body=(
                    "سخنگوی نیروی دریایی اعلام کرد یک فروند نفتکش عبوری در شرق تنگه هرمز "
                    "بر اثر برخورد با مین دریایی دچار حریق شده و تردد موقتاً با اختلال مواجه شد."
                ),
                published_epoch=t0 + 120,
            )
            chatter_preview = RawNewsCandidate(
                source_id="rss_gnews_gold",
                external_id="fxs-preview-1",
                domain="GLOBAL",
                source_type="rss",
                tier=2,
                reliability=0.83,
                language="en",
                url="https://fxstreet.com/preview",
                title="Gold price edges higher ahead of Fed rate decision in focus",
                body="Traders await next week Federal Reserve rate decision.",
                published_epoch=t0 + 180,
                raw_meta={"gnews_publisher": "FXStreet"},
            )
            store.ingest_candidates([short_stub, full_report, chatter_preview], now_epoch=t0 + 240)
            with sqlite3.connect(news_db) as conn:
                merged_body = conn.execute(
                    "SELECT canonical_body FROM news_clusters WHERE cluster_id = 1"
                ).fetchone()[0]
            self.assertIn("حریق شده", merged_body)

            pending = store.fetch_pending_clusters(now_epoch=t0 + 250)
            self.assertEqual(len(pending), 2)
            # Save rich analysis on cluster 1 (worthy) and low-worthiness on preview cluster 2
            c_hormuz = next(p for p in pending if p["cluster_id"] == 1)
            c_preview = next(p for p in pending if p["cluster_id"] != 1)
            store.save_analyses(
                [
                    {
                        "cluster_id": c_hormuz["cluster_id"],
                        "relevance": "HIGH",
                        "story_key": "hormuz_tanker_mine_fire",
                        "novelty": "NEW_CATALYST",
                        "duplicate_of_cluster_id": 0,
                        "category": "GEOPOLITICS",
                        "horizon": "IMMEDIATE",
                        "xau_direction": "BULLISH",
                        "iran_fx_direction": "BULLISH",
                        "abshodeh_direction": "BULLISH",
                        "impact_magnitude": 0.84,
                        "volatility_risk": 0.88,
                        "confidence": 0.85,
                        "prob_up": 0.68,
                        "prob_down": 0.12,
                        "prob_range": 0.20,
                        "bazaar_status_note_fa": "عادی",
                        "summary_fa": "حریق نفتکش در تنگه هرمز ریسک انرژی و تقاضای امن طلا و ارز را بالا می‌برد.",
                        "headline_fa": "برخورد نفتکش با مین دریایی و آتش‌سوزی در شرق تنگه هرمز",
                        "news_detail_fa": "گزارش‌های رسمی نشان می‌دهد یک فروند نفتکش عبوری در شرق تنگه هرمز پس از برخورد با مین دچار حریق شده است. هم‌زمان سطح آماده‌باش کشتیرانی و بیمه نفتکش‌ها در منطقه خلیج فارس افزایش یافته است.",
                        "why_important_fa": "هرگونه اختلال در امنیت عبور انرژی از تنگه هرمز ریسک تورمی جهانی، تقاضای پناهگاه امن اونس طلا و پریمیوم ریسک ارز و آبشده تهران را به‌سرعت بالا می‌برد.",
                        "gemini_analysis_fa": "با توجه به تداوم تنش‌های منطقه‌ای، در صورت تایید توقف عبور نفتکش‌ها احتمال جهش سریع اونس جهانی و افزایش تقاضای احتیاطی دلار هرات وجود دارد؛ اما اگر عبورومرور عادی بماند نوسان اولیه می‌تواند تخلیه شود.",
                        "telegram_worthy": True,
                        "event_theme": "HORMUZ_MARITIME_INCIDENTS",
                        "escalation_level": "REGIME_SHIFT",
                        "market_surprise_score": 0.88,
                    },
                    {
                        "cluster_id": c_preview["cluster_id"],
                        "relevance": "HIGH",  # Even if rated HIGH, telegram_worthy=False & preview title blocks it
                        "story_key": "gold_ahead_fed_preview",
                        "novelty": "NEW_CATALYST",
                        "duplicate_of_cluster_id": 0,
                        "category": "FED_MACRO",
                        "horizon": "INTRADAY",
                        "xau_direction": "NEUTRAL",
                        "iran_fx_direction": "NEUTRAL",
                        "abshodeh_direction": "NEUTRAL",
                        "impact_magnitude": 0.55,
                        "volatility_risk": 0.50,
                        "confidence": 0.70,
                        "prob_up": 0.35,
                        "prob_down": 0.30,
                        "prob_range": 0.35,
                        "bazaar_status_note_fa": "عادی",
                        "summary_fa": "بازار طلا در انتظار نشست فدرال رزرو.",
                        "headline_fa": "نوسان طلا پیش از تصمیم فدرال رزرو",
                        "news_detail_fa": "معامله‌گران در انتظار نشست آتی فدرال رزرو هستند.",
                        "why_important_fa": "انتظارات نرخ بهره بر طلا اثرگذار است.",
                        "gemini_analysis_fa": "پیش از بیانیه رسمی جهت قطعی نیست.",
                        "telegram_worthy": False,
                    },
                ],
                now_epoch=t0 + 260,
            )

            sent_msgs: list[str] = []
            pub = publish_pending_telegram_alerts(
                news_db,
                env_path=env_file,
                now_epoch=t0 + 300,
                send_fn=lambda tok, ch, txt: (sent_msgs.append(txt) or True, str(len(sent_msgs))),
            )
            self.assertEqual(pub["sent_news"], 1)
            self.assertEqual(pub["suppressed_news"], 1)

            card = sent_msgs[0]
            # Verify exact section order: detail -> why -> gemini -> impact -> probs -> separator -> date -> source
            idx_detail = card.index("شرح خبر:")
            idx_why = card.index("چرا مهم است؟")
            idx_analysis = card.index("تحلیل Gemini و چشم‌انداز آینده:")
            idx_impact = card.index("اثر مورد انتظار روی بازارها:")
            idx_probs = card.index("احتمالات سناریوهای آینده:")
            idx_sep = card.index("──────────────")
            idx_date = card.index("تاریخ و ساعت:")
            idx_src = card.index("منبع:")
            self.assertTrue(
                idx_detail < idx_why < idx_analysis < idx_impact < idx_probs < idx_sep < idx_date < idx_src
            )
            self.assertIn("کانال تلگرامی خبرفوری", card)
            self.assertNotIn("tg_khabar_fouri", card)
            self.assertNotIn("rss_gnews_", card)
            self.assertEqual(card.count("\n"), card.count("\n"))
            self.assertIn("\n🗓 <b>تاریخ و ساعت:</b>", card)
            self.assertIn("\n🗞 <b>منبع:</b>", card)

            # Verify helper rejects preview chatter even if telegram_worthy omitted
            self.assertFalse(
                is_telegram_worthy_news(
                    {
                        "relevance": "HIGH",
                        "canonical_cluster_id": None,
                        "novelty": "NEW_CATALYST",
                        "is_bazaar_policy": False,
                        "impact_magnitude": 0.85,
                        "confidence": 0.85,
                        "source_ids_json": '["rss_gnews_gold"]',
                        "canonical_title": "Gold climbs ahead of Fed rate decision",
                    }
                )
            )
            dash = build_news_dashboard_summary(news_db, as_of_epoch=t0 + 320)
            hormuz_feed = next(r for r in dash["recent_feed"] if r["cluster_id"] == c_hormuz["cluster_id"])
            self.assertEqual(
                hormuz_feed["why_important_fa"],
                "هرگونه اختلال در امنیت عبور انرژی از تنگه هرمز ریسک تورمی جهانی، تقاضای پناهگاه امن اونس طلا و پریمیوم ریسک ارز و آبشده تهران را به‌سرعت بالا می‌برد.",
            )

    def test_habituated_theme_sensitivity_and_market_confirmation_gate(self) -> None:
        from core.market_intelligence.news_intel import (
            compute_theme_sensitivity_table,
        )
        from core.market_intelligence.news_telegram_publisher import (
            publish_pending_telegram_alerts,
        )
        from core.market_intelligence.pod_dashboard_html import (
            render_pod_scenarios_page,
        )
        from core.market_intelligence.xau_cloud_strategist import (
            init_xau_strategist_schema,
            should_run_xau_strategist,
        )

        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            news_db = tmp_dir / "news_intel.sqlite3"
            ohlcv_db = tmp_dir / "ohlcv.sqlite3"
            env_file = tmp_dir / "tg.env"
            env_file.write_text(
                "GEMINI_API_KEY=k\nNEWS_TG_BOT_TOKEN=1:a\nNEWS_TG_CHANNEL_ID=-1001\n",
                encoding="utf-8",
            )
            store = NewsIntelStore(news_db)
            init_xau_strategist_schema(news_db)
            t0 = 1_796_842_800  # 19:00 UTC

            # Seed an XAU Neon run at t0 - 3000 so XAU_EVENT_COOLDOWN_SEC (2700s) is satisfied
            with sqlite3.connect(news_db) as conn:
                conn.execute(
                    """
                    INSERT INTO xau_strategist_analyses (
                        ts_epoch, trigger_reason, model_id, thinking_level, anchor_mode,
                        bias_60m, bias_240m, bias_24h, expected_move_bps_60m,
                        expected_move_bps_240m, expected_move_bps_24h, prob_up, prob_down,
                        prob_range, confidence, volatility_risk, shock_band_multiplier,
                        priced_in_verdict, headline_fa, reasoning_fa, context_json, raw_response_json,
                        telegram_sent_epoch, telegram_message_id
                    ) VALUES (?, 'INITIAL', 'm', 'medium', 'SPOT', 'NEUTRAL', 'NEUTRAL', 'NEUTRAL',
                              0, 0, 0, 0.34, 0.33, 0.33, 0.6, 0.4, 1.0, 'RANGE_WAIT',
                              'تیتر', 'دلیل', '{}', '{}', ?, '1')
                    """,
                    (t0 - 3000, t0 - 3000),
                )

            # OHLCV: flat around t0..t0+1800, then +38 bps XAUUSD spike around t1=t0+2000 -> t1+1080
            t1 = t0 + 2000
            bars = [
                ("XAUUSD", t0 - 300, 3800.0),
                ("XAUUSD", t0 + 1200, 3800.8),  # +2.1 bps (flat -> NO_REACTION)
                ("ABSHODEH_PAPER_TOMORROW", t0 - 300, 115_000_000.0),
                ("ABSHODEH_PAPER_TOMORROW", t0 + 1200, 115_050_000.0),  # +4.3 bps (flat)
                ("XAUUSD", t1 - 300, 3800.0),
                ("XAUUSD", t1 + 780, 3814.5),  # +38.2 bps at +18m closed bar (3800->3814.5)
            ]
            _create_mock_ohlcv_db(ohlcv_db, bars)

            # 1. Habituated routine Hormuz cluster at t0: waits at +5m, suppresses at +26m, never wakes XAU Neon
            c1 = RawNewsCandidate(
                source_id="rss_aljazeera",
                external_id="aj-h1",
                domain="GLOBAL",
                source_type="rss",
                tier=1,
                reliability=0.88,
                language="en",
                url="https://aj.com/h1",
                title="Minor oil tanker incident reported in Strait of Hormuz",
                body="Shipping authorities inspect vessel east of Strait of Hormuz.",
                published_epoch=t0,
            )
            store.ingest_candidates([c1], now_epoch=t0 + 60)
            p1 = store.fetch_pending_clusters(now_epoch=t0 + 90)
            store.save_analyses(
                [
                    {
                        "cluster_id": p1[0]["cluster_id"],
                        "relevance": "HIGH",
                        "story_key": "hormuz_minor_incident_1",
                        "novelty": "NEW_CATALYST",
                        "duplicate_of_cluster_id": 0,
                        "category": "GEOPOLITICS",
                        "horizon": "INTRADAY",
                        "xau_direction": "BULLISH",
                        "iran_fx_direction": "BULLISH",
                        "abshodeh_direction": "BULLISH",
                        "impact_magnitude": 0.78,
                        "volatility_risk": 0.72,
                        "confidence": 0.82,
                        "bazaar_status_note_fa": "عادی",
                        "summary_fa": "حادثه دریایی جدید در تنگه هرمز گزارش شد.",
                        "telegram_worthy": False,
                        "event_theme": "HORMUZ_MARITIME_INCIDENTS",
                        "escalation_level": "ROUTINE_IN_REGIME",
                        "market_surprise_score": 0.35,
                    }
                ],
                now_epoch=t0 + 120,
            )

            # Must NOT trigger XAU Neon while habituated routine
            due_hab, _, _ = should_run_xau_strategist(news_db, now_epoch=t0 + 200)
            self.assertFalse(due_hab)

            sent_msgs: list[str] = []
            # At +5m: enters PENDING_CONFIRM
            r_wait = publish_pending_telegram_alerts(
                news_db,
                env_path=env_file,
                ohlcv_db_path=ohlcv_db,
                now_epoch=t0 + 300,
                send_fn=lambda t, c, x: (sent_msgs.append(x) or True, "10"),
            )
            self.assertEqual(r_wait["sent_news"], 0)
            self.assertEqual(r_wait["waiting_confirm_news"], 1)

            # At +26m with flat market: suppressed as SUPPRESSED_NO_REACTION
            r_noreact = publish_pending_telegram_alerts(
                news_db,
                env_path=env_file,
                ohlcv_db_path=ohlcv_db,
                now_epoch=t0 + 1560,
                send_fn=lambda t, c, x: (sent_msgs.append(x) or True, "11"),
            )
            self.assertEqual(r_noreact["sent_news"], 0)
            self.assertEqual(r_noreact["suppressed_news"], 1)
            with sqlite3.connect(news_db) as conn:
                st_c1 = conn.execute(
                    "SELECT market_confirm_status, telegram_message_id FROM news_clusters WHERE cluster_id = ?",
                    (p1[0]["cluster_id"],),
                ).fetchone()
            self.assertEqual(st_c1[0], "SUPPRESSED_NO_REACTION")
            self.assertEqual(st_c1[1], "SUPPRESSED_NO_REACTION")

            # 2. Separate habituated Houthi cluster at t1=t0+2000 where XAUUSD actually jumps +38.2 bps at +18m!
            c2 = RawNewsCandidate(
                source_id="rss_bbc_me",
                external_id="bbc-h2",
                domain="GLOBAL",
                source_type="rss",
                tier=1,
                reliability=0.90,
                language="en",
                url="https://bbc.co.uk/h2",
                title="Houthi missile drone barrage targets Riyadh district overnight",
                body="Houthi forces launched missiles and strike drones toward Saudi capital.",
                published_epoch=t1,
            )
            store.ingest_candidates([c2], now_epoch=t1 + 60)
            p2 = store.fetch_pending_clusters(now_epoch=t1 + 90)
            store.save_analyses(
                [
                    {
                        "cluster_id": p2[0]["cluster_id"],
                        "relevance": "HIGH",
                        "story_key": "houthi_riyadh_barrage_2",
                        "novelty": "NEW_CATALYST",
                        "duplicate_of_cluster_id": 0,
                        "category": "GEOPOLITICS",
                        "horizon": "INTRADAY",
                        "xau_direction": "BULLISH",
                        "iran_fx_direction": "BULLISH",
                        "abshodeh_direction": "BULLISH",
                        "impact_magnitude": 0.78,
                        "volatility_risk": 0.75,
                        "confidence": 0.85,
                        "bazaar_status_note_fa": "عادی",
                        "summary_fa": "حمله پهپادی حوثی‌ها به ریاض.",
                        "headline_fa": "حمله پهپادی جدید حوثی‌ها به ریاض",
                        "news_detail_fa": "گزارش‌ها حاکی از اصابت پرتابه‌های جدید حوثی‌ها در پایتخت عربستان است.",
                        "why_important_fa": "در صورت گسترش درگیری می‌تواند تقاضای پناهگاه امن را تحریک کند.",
                        "gemini_analysis_fa": "بازار معمولاً به حملات تکراری عادت کرده مگر واکنش قیمتی تایید شود.",
                        "telegram_worthy": False,
                        "event_theme": "HOUTHI_REGIONAL_STRIKES",
                        "escalation_level": "ROUTINE_IN_REGIME",
                        "market_surprise_score": 0.35,
                    }
                ],
                now_epoch=t1 + 120,
            )
            r_conf = publish_pending_telegram_alerts(
                news_db,
                env_path=env_file,
                ohlcv_db_path=ohlcv_db,
                now_epoch=t1 + 1080,  # +18m -> closed bar at t1+780 has +38.2 bps XAUUSD jump
                send_fn=lambda t, c, x: (sent_msgs.append(x) or True, "12"),
            )
            self.assertEqual(r_conf["sent_news"], 1)
            self.assertEqual(r_conf["confirmed_by_market_news"], 1)
            self.assertIn("تأییدشده توسط واکنش واقعی بازار", sent_msgs[-1])

            # Market confirmation now unlocks XAU Neon trigger!
            due_after_conf, reason_conf, _ = should_run_xau_strategist(
                news_db, now_epoch=t1 + 1100
            )
            self.assertTrue(due_after_conf)
            self.assertEqual(reason_conf, "EVENT_DRIVEN_HIGH_NEWS")

            # 3. REGIME_SHIFT inside habituated theme sends IMMEDIATELY
            c3 = RawNewsCandidate(
                source_id="rss_bbc_me",
                external_id="bbc-shift",
                domain="GLOBAL",
                source_type="rss",
                tier=1,
                reliability=0.92,
                language="en",
                url="https://bbc.co.uk/shift",
                title="Strait of Hormuz completely closed to all commercial tankers",
                body="Naval forces shut Strait of Hormuz transit indefinitely.",
                published_epoch=t1 + 1200,
            )
            store.ingest_candidates([c3], now_epoch=t1 + 1220)
            p3 = store.fetch_pending_clusters(now_epoch=t1 + 1230)
            store.save_analyses(
                [
                    {
                        "cluster_id": p3[0]["cluster_id"],
                        "relevance": "HIGH",
                        "story_key": "hormuz_full_closure_shift",
                        "novelty": "NEW_CATALYST",
                        "duplicate_of_cluster_id": 0,
                        "category": "GEOPOLITICS",
                        "horizon": "MULTIDAY",
                        "xau_direction": "BULLISH",
                        "iran_fx_direction": "BULLISH",
                        "abshodeh_direction": "BULLISH",
                        "impact_magnitude": 0.95,
                        "volatility_risk": 0.95,
                        "confidence": 0.92,
                        "bazaar_status_note_fa": "عادی",
                        "summary_fa": "بسته شدن کامل تنگه هرمز یک شوک بزرگ ژئوپلیتیکی است.",
                        "telegram_worthy": True,
                        "event_theme": "HORMUZ_MARITIME_INCIDENTS",
                        "escalation_level": "REGIME_SHIFT",
                        "market_surprise_score": 0.95,
                    }
                ],
                now_epoch=t1 + 1240,
            )
            r_shift = publish_pending_telegram_alerts(
                news_db,
                env_path=env_file,
                ohlcv_db_path=ohlcv_db,
                now_epoch=t1 + 1250,
                send_fn=lambda t, c, x: (sent_msgs.append(x) or True, "13"),
            )
            self.assertEqual(r_shift["sent_news"], 1)

            # 4. Empirical Bayesian sensitivity: 10 settled NO_EFFECT rows turn a theme habituated
            with sqlite3.connect(news_db) as conn:
                for k in range(10):
                    cur = conn.execute(
                        """
                        INSERT INTO news_clusters (
                            domain, canonical_title, canonical_body, tokens_json,
                            first_seen_epoch, last_seen_epoch, published_epoch,
                            mention_count, source_ids_json, max_reliability,
                            max_relevance, is_bazaar_policy, needs_analysis, analyzed_epoch
                        ) VALUES ('IRAN', ?, '', '[]', ?, ?, ?, 1, '["rss_donya"]', 0.85, 0.5, 0, 0, ?)
                        """,
                        (f"Synthetic oil sanctions chatter {k}", t0 - 50000 - k * 100, t0 - 50000, t0 - 50000 - k * 100, t0 - 49900),
                    )
                    cid_s = int(cur.lastrowid)
                    conn.execute(
                        """
                        INSERT INTO news_analyses (
                            cluster_id, analyzed_epoch, model_id, relevance, category,
                            horizon, xau_direction, iran_fx_direction, abshodeh_direction,
                            impact_magnitude, volatility_risk, confidence,
                            bazaar_status_note_fa, summary_fa, raw_response_json,
                            event_theme, escalation_level
                        ) VALUES (?, ?, 'm', 'MEDIUM', 'GEOPOLITICS', 'INTRADAY', 'NEUTRAL', 'NEUTRAL', 'NEUTRAL',
                                  0.5, 0.4, 0.7, 'عادی', 'تست', '{}', 'SANCTIONS_OIL_EXPORT', 'ROUTINE_IN_REGIME')
                        """,
                        (cid_s, t0 - 49900),
                    )
                    conn.execute(
                        """
                        INSERT INTO news_market_impacts (
                            cluster_id, domain, symbol, horizon_sec, horizon_label,
                            published_epoch, target_epoch, return_bps, actual_outcome, settled_epoch
                        ) VALUES (?, 'IRAN', 'ABSHODEH_PAPER_TOMORROW', 3600, '60m', ?, ?, 3.0, 'NO_EFFECT', ?)
                        """,
                        (cid_s, t0 - 50000 - k * 100, t0 - 46400, t0 - 46000),
                    )
            ts_table = compute_theme_sensitivity_table(news_db, as_of_epoch=t0)
            self.assertTrue(ts_table["SANCTIONS_OIL_EXPORT"]["is_habituated"])
            self.assertLessEqual(ts_table["SANCTIONS_OIL_EXPORT"]["market_sensitivity"], 0.45)

            # 5. Domain-matched primary-symbol sensitivity: noisy XAUUSD moves (e.g. FOMC day)
            # must NOT unmask 100% flat Abshodeh outcomes for US_IRAN_VERBAL_THREATS.
            with sqlite3.connect(news_db) as conn:
                for k in range(6):
                    cur = conn.execute(
                        """
                        INSERT INTO news_clusters (
                            domain, canonical_title, canonical_body, tokens_json,
                            first_seen_epoch, last_seen_epoch, published_epoch,
                            mention_count, source_ids_json, max_reliability,
                            max_relevance, is_bazaar_policy, needs_analysis, analyzed_epoch
                        ) VALUES ('GLOBAL', ?, '', '[]', ?, ?, ?, 1, '["rss_bbc_me"]', 0.88, 0.7, 0, 0, ?)
                        """,
                        (f"US-Iran verbal threat overlap {k}", t0 - 40000 - k * 100, t0 - 40000, t0 - 40000 - k * 100, t0 - 39900),
                    )
                    cid_u = int(cur.lastrowid)
                    conn.execute(
                        """
                        INSERT INTO news_analyses (
                            cluster_id, analyzed_epoch, model_id, relevance, category,
                            horizon, xau_direction, iran_fx_direction, abshodeh_direction,
                            impact_magnitude, volatility_risk, confidence,
                            bazaar_status_note_fa, summary_fa, raw_response_json,
                            event_theme, escalation_level
                        ) VALUES (?, ?, 'm', 'HIGH', 'GEOPOLITICS', 'INTRADAY', 'BULLISH', 'BULLISH', 'BULLISH',
                                  0.7, 0.6, 0.8, 'عادی', 'تست', '{}', 'US_IRAN_VERBAL_THREATS', 'ROUTINE_IN_REGIME')
                        """,
                        (cid_u, t0 - 39900),
                    )
                    conn.execute(
                        """
                        INSERT INTO news_market_impacts (
                            cluster_id, domain, symbol, horizon_sec, horizon_label,
                            published_epoch, target_epoch, return_bps, actual_outcome, settled_epoch
                        ) VALUES (?, 'GLOBAL', 'XAUUSD', 3600, '60m', ?, ?, 75.0, 'INCREASE', ?)
                        """,
                        (cid_u, t0 - 40000 - k * 100, t0 - 36400, t0 - 36000),
                    )
                    conn.execute(
                        """
                        INSERT INTO news_market_impacts (
                            cluster_id, domain, symbol, horizon_sec, horizon_label,
                            published_epoch, target_epoch, return_bps, actual_outcome, settled_epoch
                        ) VALUES (?, 'GLOBAL', 'ABSHODEH_PAPER_TOMORROW', 3600, '60m', ?, ?, 6.0, 'NO_EFFECT', ?)
                        """,
                        (cid_u, t0 - 40000 - k * 100, t0 - 36400, t0 - 36000),
                    )
            ts_table2 = compute_theme_sensitivity_table(news_db, as_of_epoch=t0)
            self.assertTrue(ts_table2["US_IRAN_VERBAL_THREATS"]["is_habituated"])
            self.assertLessEqual(ts_table2["US_IRAN_VERBAL_THREATS"]["market_sensitivity"], 0.45)

            dash_sum = build_news_dashboard_summary(news_db, as_of_epoch=t1 + 1260)
            self.assertTrue(len(dash_sum["theme_sensitivity"]) >= 5)
            html_doc = render_pod_scenarios_page(
                "/pod-scenarios/data.json",
                {
                    "available": True,
                    "schema_version": "pod_bus_v2",
                    "horizons": {"60m": {"horizon": "60m", "scenarios": []}},
                    "news_intel": dash_sum,
                },
            )
            self.assertIn("pod-news-theme-strip", html_doc)


class NewsIntelPhase4FHardeningTests(unittest.TestCase):
    """Phase-4F hardening: cap raise, stale backlog expiry, prompt compaction."""

    NOW = 1_796_842_800

    @staticmethod
    def _insert_pending_cluster(
        db_path: Path,
        *,
        title: str,
        published_epoch: int,
        is_bazaar_policy: int = 0,
        max_relevance: float = 0.60,
    ) -> int:
        conn = sqlite3.connect(str(db_path))
        try:
            cur = conn.execute(
                """
                INSERT INTO news_clusters (
                    domain, canonical_title, canonical_body, tokens_json,
                    first_seen_epoch, last_seen_epoch, published_epoch, mention_count,
                    source_ids_json, max_reliability, max_relevance, is_bazaar_policy,
                    needs_analysis
                ) VALUES ('GLOBAL', ?, 'body text', '[]', ?, ?, ?, 1, '[]', 0.90, ?, ?, 1)
                """,
                (
                    title,
                    published_epoch,
                    published_epoch,
                    published_epoch,
                    max_relevance,
                    is_bazaar_policy,
                ),
            )
            conn.commit()
            return int(cur.lastrowid)
        finally:
            conn.close()

    @staticmethod
    def _xau_indicator_payload() -> dict[str, float]:
        keys = (
            "close",
            "chg_1d_pct",
            "chg_1h_pct",
            "chg_4h_pct",
            "rsi_15m",
            "rsi_1h",
            "rsi_4h",
            "rsi_1d",
            "rec_15m",
            "rec_1h",
            "rec_4h",
            "rec_1d",
            "adx_1h",
            "atr_1h",
            "ema20_1h",
            "ema50_1h",
            "ema200_1h",
            "ema50_4h",
            "ema200_4h",
            "macd_1h",
            "macd_sig_1h",
            "pivot_s1",
            "pivot_mid",
            "pivot_r1",
        )
        return {key: 1.0 for key in keys}

    def test_daily_cap_raise_and_stale_pending_backlog_expiry(self) -> None:
        import core.market_intelligence.news_intel as ni

        self.assertEqual(ni.DEFAULT_DAILY_CALL_CAP, 70)
        self.assertEqual(ni.DEFAULT_BATCH_SIZE, 10)
        self.assertEqual(ni.DEFAULT_BATCH_MIN_NONURGENT, 5)
        self.assertEqual(ni.DEFAULT_BATCH_MAX_WAIT_SEC, 18 * 60)
        self.assertEqual(ni.DEFAULT_PENDING_MAX_AGE_SEC, 6 * 3600)
        self.assertEqual(ni.BAZAAR_POLICY_PENDING_MAX_AGE_SEC, 12 * 3600)

        now_ts = self.NOW
        with tempfile.TemporaryDirectory() as tmp:
            news_db = Path(tmp) / "news_intel.sqlite3"
            store = NewsIntelStore(news_db)
            stale_normal = self._insert_pending_cluster(
                news_db, title="stale normal 8h", published_epoch=now_ts - 8 * 3600
            )
            bazaar_kept = self._insert_pending_cluster(
                news_db,
                title="bazaar 8h kept",
                published_epoch=now_ts - 8 * 3600,
                is_bazaar_policy=1,
            )
            ancient_bazaar = self._insert_pending_cluster(
                news_db,
                title="bazaar 13h expired",
                published_epoch=now_ts - 13 * 3600,
                is_bazaar_policy=1,
            )
            fresh_normal = self._insert_pending_cluster(
                news_db, title="fresh normal 1h", published_epoch=now_ts - 3600
            )

            expired = store.expire_stale_pending_clusters(now_epoch=now_ts)
            self.assertEqual(expired, 2)
            pending_ids = {
                int(r["cluster_id"]) for r in store.fetch_pending_clusters(now_epoch=now_ts)
            }
            self.assertEqual(pending_ids, {bazaar_kept, fresh_normal})
            self.assertNotIn(stale_normal, pending_ids)
            self.assertNotIn(ancient_bazaar, pending_ids)
            # Idempotent: nothing left to expire.
            self.assertEqual(store.expire_stale_pending_clusters(now_epoch=now_ts), 0)

        # A >6h stale backlog must never consume a Gemini call.
        with tempfile.TemporaryDirectory() as tmp:
            news_db = Path(tmp) / "news_intel.sqlite3"
            store = NewsIntelStore(news_db)
            self._insert_pending_cluster(
                news_db, title="stale normal 8h", published_epoch=now_ts - 8 * 3600
            )
            kept_bazaar = self._insert_pending_cluster(
                news_db,
                title="bazaar 8h kept",
                published_epoch=now_ts - 8 * 3600,
                is_bazaar_policy=1,
            )
            self._insert_pending_cluster(
                news_db,
                title="bazaar 13h expired",
                published_epoch=now_ts - 13 * 3600,
                is_bazaar_policy=1,
            )
            kept_fresh = self._insert_pending_cluster(
                news_db, title="fresh normal 1h", published_epoch=now_ts - 3600
            )
            seen: list[list[int]] = []

            def fake_call(clusters, *, api_key, timeout_sec=40):
                seen.append([int(cl["cluster_id"]) for cl in clusters])
                return [], {}, None

            res = analyze_pending_clusters_with_gemini(
                store,
                now_epoch=now_ts,
                api_key="dummy-key",
                coalesce=False,
                call_fn=fake_call,
            )
            self.assertEqual(res["expired_stale"], 2)
            self.assertEqual(len(seen), 1)
            self.assertEqual(sorted(seen[0]), sorted([kept_bazaar, kept_fresh]))

            # The summary key is always present, even when expiry is disabled.
            res_no_expire = analyze_pending_clusters_with_gemini(
                store,
                now_epoch=now_ts,
                api_key="dummy-key",
                expire_stale=False,
                coalesce=False,
                call_fn=fake_call,
            )
            self.assertEqual(res_no_expire["expired_stale"], 0)

    def test_compact_tv_prompt_preserves_macro_drivers(self) -> None:
        from core.market_intelligence.xau_cloud_strategist import (
            TV_PROMPT_DXY_KEYS,
            TV_PROMPT_REDUNDANT_TOKEN_TICKERS,
            _compact_tv_for_prompt,
            build_xau_strategist_dashboard_summary,
            run_xau_strategist_cycle,
        )

        xau_payload = self._xau_indicator_payload()
        macro_payload = {
            "close": 4.4,
            "chg_1d_pct": 0.12,
            "chg_1h_pct": 0.05,
            "chg_4h_pct": 0.20,
            "rsi_15m": 55.0,
            "rsi_1h": 54.0,
            "rsi_4h": 53.0,
            "rsi_1d": 51.0,
            "rec_15m": 0.1,
            "rec_1h": 0.2,
            "rec_4h": 0.3,
            "rec_1d": 0.4,
            "adx_1h": 18.0,
            "atr_1h": 6.5,
            "ema50_1h": 4.3,
            "ema200_1h": 4.1,
            "macd_1h": 0.01,
            "macd_sig_1h": 0.02,
            "pivot_s1": 4.2,
            "pivot_mid": 4.35,
            "pivot_r1": 4.5,
        }
        tv_data = {
            "status": "OK",
            "tickers": {
                "OANDA:XAUUSD": xau_payload,
                "TVC:DXY": dict(macro_payload, close=104.2, chg_1d_pct=0.31),
                "TVC:US10Y": dict(macro_payload, close=4.40),
                "TVC:US02Y": dict(macro_payload, close=4.10),
                "TVC:VIX": dict(macro_payload, close=20.5),
                "SP:SPX": dict(macro_payload, close=5_600.0),
                "COMEX:GC1!": dict(macro_payload, close=3_798.5),
                "AMEX:GLD": dict(macro_payload, close=350.0),
                "TVC:SILVER": dict(macro_payload, close=46.0),
                "BINANCE:PAXGUSDT": {"close": 3_791.0, "chg_1d_pct": 0.2},
                "OKX:XAUTUSDT": {"close": 3_793.0, "chg_1d_pct": 0.2},
                "BYBIT:XAUTUSDT": {"close": 3_792.0, "chg_1d_pct": 0.2},
                "BITFINEX:XAUTUSD": {"close": 3_790.0, "chg_1d_pct": 0.2},
                "CUSTOM:FOO": {"close": 1.0, "chg_1d_pct": 2.0, "rsi_15m": 50.0, "junk": 9.0},
            },
            "derived": {
                "comex_basis_usd": 18.5,
                "gold_silver_ratio": 82.0,
                "yield_curve_2s10s": 0.30,
                "tokenized_gold_composite": 3_792.0,
                "tokenized_vs_spot_gap_bps": 31.7,
                "redundant_extra": 123,
            },
        }

        compact = _compact_tv_for_prompt(tv_data)
        self.assertEqual(compact["status"], "OK")
        self.assertEqual(len(compact["tickers"]["OANDA:XAUUSD"]), 24)
        self.assertEqual(set(compact["tickers"]["TVC:DXY"]), set(TV_PROMPT_DXY_KEYS))
        compact_keys = {"close", "chg_1d_pct", "chg_1h_pct", "chg_4h_pct", "rsi_1h", "rec_1h"}
        for macro_symbol in (
            "TVC:US10Y",
            "TVC:US02Y",
            "TVC:VIX",
            "SP:SPX",
            "COMEX:GC1!",
            "AMEX:GLD",
            "TVC:SILVER",
        ):
            self.assertEqual(set(compact["tickers"][macro_symbol]), compact_keys)
        for token_symbol in TV_PROMPT_REDUNDANT_TOKEN_TICKERS:
            self.assertNotIn(token_symbol, compact["tickers"])
        # Unknown synthetic tickers keep the compact subset only (None dropped).
        self.assertEqual(set(compact["tickers"]["CUSTOM:FOO"]), {"close", "chg_1d_pct"})
        self.assertEqual(
            set(compact["derived"]),
            {
                "comex_basis_usd",
                "gold_silver_ratio",
                "yield_curve_2s10s",
                "tokenized_gold_composite",
                "tokenized_vs_spot_gap_bps",
            },
        )
        # The raw payload must not be mutated by compaction.
        self.assertEqual(len(tv_data["tickers"]), 14)
        self.assertIn("BINANCE:PAXGUSDT", tv_data["tickers"])

        # End-to-end: the stored prompt context is compact AND the dashboard still
        # reads every macro driver out of it.
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            news_db = tmp_dir / "news_intel.sqlite3"
            env_file = tmp_dir / "env"
            env_file.write_text("GEMINI_API_KEY=dummy\n", encoding="utf-8")
            NewsIntelStore(news_db)
            captured: dict[str, object] = {}

            def fake_neon(ctx, *, api_key, thinking_level="medium", timeout_sec=75):
                captured.update(ctx)
                return (
                    {
                        "bias_60m": "NEUTRAL",
                        "bias_240m": "NEUTRAL",
                        "bias_24h": "NEUTRAL",
                        "expected_move_bps_60m": 4.0,
                        "expected_move_bps_240m": 6.0,
                        "expected_move_bps_24h": 8.0,
                        "prob_up": 0.3,
                        "prob_down": 0.3,
                        "prob_range": 0.4,
                        "confidence": 0.55,
                        "volatility_risk": 0.35,
                        "shock_band_multiplier": 1.0,
                        "priced_in_verdict": "RANGE_WAIT",
                        "key_support_usd": 3_740.0,
                        "key_resistance_usd": 3_830.0,
                        "invalidation_usd": 3_700.0,
                        "headline_fa": "بازار در حال تثبیت است",
                        "reasoning_fa": "نوسان کم و رنج‌زدگی غالب است.",
                    },
                    {"prompt_tokens": 100, "candidates_tokens": 40, "thoughts_tokens": 10},
                    None,
                )

            run_xau_strategist_cycle(
                db_path=news_db,
                latest_json_path=tmp_dir / "xau.json",
                env_path=env_file,
                ohlcv_db_path=tmp_dir / "missing_ohlcv.sqlite3",
                ta_snapshot_path=tmp_dir / "missing_ta.json",
                sidecar_path=tmp_dir / "missing_cal.json",
                now_epoch=self.NOW,
                tv_fn=lambda: tv_data,
                paxg_fn=lambda: {
                    "status": "OK",
                    "mark_price": 3_791.0,
                    "funding_rate_8h_bps": 1.2,
                },
                okx_fn=lambda: {"status": "OK", "last": 3_793.0},
                cot_fn=lambda db, now_epoch: {"status": "OK", "mm_net_pct_oi": 26.4},
                call_fn=fake_neon,
            )
            prompt_tv = captured["tradingview_macro_and_technicals"]
            self.assertEqual(len(prompt_tv["tickers"]["OANDA:XAUUSD"]), 24)
            self.assertNotIn("BINANCE:PAXGUSDT", prompt_tv["tickers"])
            self.assertIn("TVC:US10Y", prompt_tv["tickers"])
            self.assertEqual(prompt_tv["derived"]["tokenized_vs_spot_gap_bps"], 31.7)

            dash = build_xau_strategist_dashboard_summary(news_db, as_of_epoch=self.NOW)
            drivers = dash["macro_drivers"]
            self.assertAlmostEqual(drivers["dxy"], 104.2)
            self.assertAlmostEqual(drivers["us10y"], 4.40)
            self.assertAlmostEqual(drivers["us02y"], 4.10)
            self.assertAlmostEqual(drivers["vix"], 20.5)
            self.assertAlmostEqual(drivers["comex_basis_usd"], 18.5)
            self.assertAlmostEqual(drivers["gold_silver_ratio"], 82.0)
            self.assertAlmostEqual(drivers["paxg_funding_8h_bps"], 1.2)

    def test_adaptive_thinking_level_scheduled_low_and_spot_move_upgrade(self) -> None:
        from datetime import datetime as _dt, timezone as _tz

        from core.market_intelligence.xau_cloud_strategist import (
            run_xau_strategist_cycle,
            should_run_xau_strategist,
        )

        wed_noon = int(_dt(2026, 12, 16, 12, 0, tzinfo=_tz.utc).timestamp())
        sat_noon = int(_dt(2026, 12, 19, 12, 0, tzinfo=_tz.utc).timestamp())
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            news_db = tmp_dir / "news_intel.sqlite3"
            env_file = tmp_dir / "env"
            env_file.write_text("GEMINI_API_KEY=dummy\n", encoding="utf-8")
            store = NewsIntelStore(news_db)
            first_ts = wed_noon - 5500

            seen: list[str] = []

            def fake_neon(ctx, *, api_key, thinking_level="medium", timeout_sec=75):
                seen.append(thinking_level)
                return (
                    {
                        "bias_60m": "NEUTRAL",
                        "bias_240m": "NEUTRAL",
                        "bias_24h": "NEUTRAL",
                        "expected_move_bps_60m": 5.0,
                        "expected_move_bps_240m": 7.0,
                        "expected_move_bps_24h": 9.0,
                        "prob_up": 0.3,
                        "prob_down": 0.3,
                        "prob_range": 0.4,
                        "confidence": 0.55,
                        "volatility_risk": 0.35,
                        "shock_band_multiplier": 1.0,
                        "priced_in_verdict": "RANGE_WAIT",
                        "key_support_usd": 3_740.0,
                        "key_resistance_usd": 3_830.0,
                        "invalidation_usd": 3_700.0,
                        "headline_fa": "آرامش بازار",
                        "reasoning_fa": "رنج‌زدگی و نوسان پایین.",
                    },
                    {"prompt_tokens": 90, "candidates_tokens": 30, "thoughts_tokens": 5},
                    None,
                )

            def run_cycle(now_epoch: int, spot: float, gap_bps: float) -> dict:
                return run_xau_strategist_cycle(
                    db_path=news_db,
                    latest_json_path=tmp_dir / "xau.json",
                    env_path=env_file,
                    ohlcv_db_path=tmp_dir / "missing_ohlcv.sqlite3",
                    ta_snapshot_path=tmp_dir / "missing_ta.json",
                    sidecar_path=tmp_dir / "missing_cal.json",
                    now_epoch=now_epoch,
                    tv_fn=lambda: {
                        "status": "OK",
                        "tickers": {
                            "OANDA:XAUUSD": {"close": spot, "chg_1h_pct": 0.1},
                            "TVC:VIX": {"close": 17.0},
                        },
                        "derived": {
                            "tokenized_gold_composite": spot,
                            "tokenized_vs_spot_gap_bps": gap_bps,
                        },
                    },
                    paxg_fn=lambda: {"status": "OK", "mark_price": spot},
                    okx_fn=lambda: {"status": "OK", "last": spot},
                    cot_fn=lambda db, now_epoch: {"status": "OK", "mm_net_pct_oi": 20.0},
                    call_fn=fake_neon,
                )

            # Cycle 1 (INITIAL): medium
            run_cycle(first_ts, 3_780.0, 5.0)
            self.assertEqual(seen, ["medium"])

            due, reason, thinking = should_run_xau_strategist(news_db, now_epoch=wed_noon)
            self.assertTrue(due)
            self.assertEqual(reason, "SCHEDULED_1H")
            self.assertEqual(thinking, "low")

            # Cycle 2: flat tape -> routine scheduled run stays at "low".
            run_cycle(wed_noon, 3_780.0, 5.0)
            self.assertEqual(seen[-1], "low")

            # Cycle 3: spot moved >= 35 bps vs the previous stored verdict -> "medium".
            moved_spot = 3_780.0 * (1.0 + 40.0 / 10_000.0)
            run_cycle(wed_noon + 5500, moved_spot, 5.0)
            self.assertEqual(seen[-1], "medium")

            # Weekend scheduled runs also start at "low".
            due_sat, reason_sat, thinking_sat = should_run_xau_strategist(
                news_db, now_epoch=sat_noon
            )
            self.assertTrue(due_sat)
            self.assertEqual(reason_sat, "SCHEDULED_WEEKEND_3H")
            self.assertEqual(thinking_sat, "low")
            # Hydrogen budget stays untouched by Neon runs.
            self.assertEqual(store.get_budget_status(now_epoch=wed_noon)["calls_today"], 0)

            # A fresh Tier-1 HIGH global shock must escalate to "high".
            ing_ts = wed_noon + 5500
            store.ingest_candidates(
                [
                    RawNewsCandidate(
                        source_id="rss_bbc_me",
                        external_id="bbc-phase4f",
                        domain="GLOBAL",
                        source_type="rss",
                        tier=1,
                        reliability=0.92,
                        language="en",
                        url="https://bbc.co.uk/phase4f",
                        title="Sudden Middle East strike escalation rattles markets",
                        body="Explosions reported near a strategic energy corridor.",
                        published_epoch=ing_ts + 100,
                    )
                ],
                now_epoch=ing_ts + 120,
            )
            late_pending = store.fetch_pending_clusters(now_epoch=ing_ts + 150)
            store.save_analyses(
                [
                    {
                        "cluster_id": late_pending[0]["cluster_id"],
                        "relevance": "HIGH",
                        "story_key": "mideast_strike_escalation_4f",
                        "novelty": "NEW_CATALYST",
                        "duplicate_of_cluster_id": 0,
                        "category": "GEOPOLITICS",
                        "horizon": "IMMEDIATE",
                        "xau_direction": "BULLISH",
                        "iran_fx_direction": "BULLISH",
                        "abshodeh_direction": "BULLISH",
                        "impact_magnitude": 0.92,
                        "volatility_risk": 0.90,
                        "confidence": 0.88,
                        "prob_up": 0.78,
                        "prob_down": 0.10,
                        "prob_range": 0.12,
                        "bazaar_status_note_fa": "عادی",
                        "summary_fa": "تشدید تنش منطقه‌ای محرک تقاضای امن طلاست.",
                    }
                ],
                now_epoch=ing_ts + 150,
            )
            due_ev, reason_ev, thinking_ev = should_run_xau_strategist(
                news_db, now_epoch=ing_ts + 2760
            )
            self.assertTrue(due_ev)
            self.assertEqual(reason_ev, "EVENT_DRIVEN_HIGH_NEWS")
            self.assertEqual(thinking_ev, "high")

    def test_xau_second_opinion_conflict_dampening_and_settlement(self) -> None:
        from datetime import datetime, timezone

        from core.market_intelligence.xau_cloud_strategist import (
            XAU_NEON_MODEL_ID,
            build_xau_cloud_pod_snapshot,
            build_xau_strategist_dashboard_summary,
            run_xau_strategist_cycle,
            settle_xau_strategist_outcomes,
        )

        t0 = int(datetime(2026, 12, 16, 12, 0, tzinfo=timezone.utc).timestamp())
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            news_db = tmp_dir / "news_intel.sqlite3"
            ohlcv_db = tmp_dir / "ohlcv.sqlite3"
            env_file = tmp_dir / "env"
            env_file.write_text("GEMINI_API_KEY=dummy\n", encoding="utf-8")
            _create_mock_ohlcv_db(
                ohlcv_db,
                [
                    ("XAUUSD", t0 - 300, 3_780.0),
                    ("XAUUSD", t0 + 3300, 3_750.0),  # -79 bps -> DECREASE
                ],
            )

            def fake_neon(ctx, *, api_key, thinking_level="medium", timeout_sec=75):
                return (
                    {
                        "bias_60m": "BULLISH",
                        "bias_240m": "BULLISH",
                        "bias_24h": "BULLISH",
                        "expected_move_bps_60m": 18.0,
                        "expected_move_bps_240m": 28.0,
                        "expected_move_bps_24h": 45.0,
                        "prob_up": 0.70,
                        "prob_down": 0.10,
                        "prob_range": 0.20,
                        "confidence": 0.82,
                        "volatility_risk": 0.72,
                        "shock_band_multiplier": 1.15,
                        "priced_in_verdict": "FRESH_CATALYST",
                        "key_support_usd": 3_760.0,
                        "key_resistance_usd": 3_825.0,
                        "invalidation_usd": 3_745.0,
                        "headline_fa": "کاهش نرخ بهره و گپ مثبت توکن‌های طلا",
                        "reasoning_fa": "توکن‌های طلا بالاتر از اسپات و جریان کلان صعودی است.",
                    },
                    {
                        "prompt_tokens": 900,
                        "candidates_tokens": 200,
                        "thoughts_tokens": 300,
                    },
                    None,
                )

            seen_keys: list[str] = []

            def fake_second_opinion(context, verdict, *, api_key):
                seen_keys.append(api_key)
                self.assertEqual(verdict["bias_240m"], "BULLISH")
                return (
                    {
                        "model_id": "anthropic/claude-haiku-5.5",
                        "second_bias_60m": "BEARISH",
                        "second_bias_240m": "BEARISH",
                        "second_expected_move_bps_60m": -12.0,
                        "second_expected_move_bps_240m": -22.0,
                        "agreement_state": "CONFLICT",
                        "second_confidence": 0.71,
                        "conflict_note_fa": "تعارض روایت خبری با ساختار فنی",
                        "key_risk_fa": "ریسک بازگشت سریع اونس",
                    },
                    {
                        "prompt_tokens": 700,
                        "candidates_tokens": 90,
                        "thoughts_tokens": 40,
                    },
                    None,
                )

            dash = run_xau_strategist_cycle(
                db_path=news_db,
                latest_json_path=tmp_dir / "xau.json",
                env_path=env_file,
                ohlcv_db_path=tmp_dir / "missing_ohlcv.sqlite3",
                ta_snapshot_path=tmp_dir / "missing_ta.json",
                sidecar_path=tmp_dir / "missing_cal.json",
                now_epoch=t0,
                force=True,
                openrouter_api_key="test-openrouter-key",
                tv_fn=lambda: {
                    "status": "OK",
                    "tickers": {"OANDA:XAUUSD": {"close": 3_780.0}},
                    "derived": {"tokenized_vs_spot_gap_bps": 12.0},
                },
                paxg_fn=lambda: {"status": "OK", "mark_price": 3_781.0},
                okx_fn=lambda: {"status": "OK", "last": 3_782.0},
                cot_fn=lambda db, now_epoch: {"status": "FRESH", "mm_net_pct_oi": 24.0},
                call_fn=fake_neon,
                second_opinion_fn=fake_second_opinion,
            )
            self.assertEqual(dash["last_cycle"]["second_opinion"], "OK:CONFLICT")
            self.assertEqual(seen_keys, ["test-openrouter-key"])

            conn = sqlite3.connect(str(news_db))
            conn.row_factory = sqlite3.Row
            try:
                opinions = conn.execute("SELECT * FROM xau_second_opinions").fetchall()
                outcomes = conn.execute(
                    "SELECT horizon_label, predicted_bias, actual_outcome "
                    "FROM xau_second_opinion_outcomes ORDER BY horizon_sec"
                ).fetchall()
            finally:
                conn.close()
            self.assertEqual(len(opinions), 1)
            self.assertEqual(str(opinions[0]["model_id"]), "anthropic/claude-haiku-5.5")
            self.assertEqual(int(opinions[0]["analysis_id"]), 1)
            self.assertEqual(str(opinions[0]["agreement_state"]), "CONFLICT")
            self.assertAlmostEqual(float(opinions[0]["second_confidence"]), 0.71)
            self.assertEqual(
                [(str(r["horizon_label"]), str(r["predicted_bias"])) for r in outcomes],
                [("60m", "BEARISH"), ("4h", "BEARISH")],
            )
            self.assertTrue(all(str(r["actual_outcome"]) == "PENDING" for r in outcomes))

            store = NewsIntelStore(news_db)
            self.assertEqual(
                store.get_budget_status(
                    now_epoch=t0, model_id="anthropic/claude-haiku-5.5"
                )["calls_today"],
                1,
            )
            self.assertEqual(
                store.get_budget_status(now_epoch=t0, model_id=XAU_NEON_MODEL_ID)[
                    "calls_today"
                ],
                1,
            )

            # CONFLICT damps confidence (x0.80) and horizon bps (x0.75) deterministically.
            snap = build_xau_cloud_pod_snapshot(news_db, as_of_epoch=t0 + 60)
            self.assertEqual(snap["second_opinion"]["agreement_state"], "CONFLICT")
            self.assertAlmostEqual(snap["confidence"], 0.655, places=3)
            self.assertAlmostEqual(snap["horizon_bps"]["240m"], 8.29, places=2)

            settled = settle_xau_strategist_outcomes(
                news_db, ohlcv_db_path=ohlcv_db, now_epoch=t0 + 3900
            )
            self.assertGreaterEqual(settled, 1)
            conn = sqlite3.connect(str(news_db))
            conn.row_factory = sqlite3.Row
            try:
                settled_row = conn.execute(
                    "SELECT actual_outcome, ai_hit, return_bps "
                    "FROM xau_second_opinion_outcomes WHERE horizon_label = '60m'"
                ).fetchone()
            finally:
                conn.close()
            self.assertEqual(str(settled_row["actual_outcome"]), "DECREASE")
            self.assertEqual(int(settled_row["ai_hit"]), 1)
            self.assertLess(float(settled_row["return_bps"]), 0.0)

            dash_after = build_xau_strategist_dashboard_summary(
                news_db, as_of_epoch=t0 + 3900
            )
            self.assertEqual(dash_after["second_opinion"]["agreement_state"], "CONFLICT")
            score_60m = next(
                r
                for r in dash_after["second_opinion_scorecard"]
                if r["horizon_label"] == "60m"
            )
            self.assertEqual(score_60m["agreement_state"], "CONFLICT")
            self.assertEqual(score_60m["total"], 1)
            self.assertEqual(score_60m["settled"], 1)
            self.assertEqual(score_60m["hits"], 1)
            self.assertEqual(score_60m["hit_pct"], 100.0)

    def test_xau_second_opinion_defaults_to_deepseek_reasoning_off(self) -> None:
        from unittest import mock

        from core.market_intelligence import xau_cloud_strategist as xau_mod

        calls: list[tuple[str, str]] = []

        def fake_openrouter(
            *,
            system_prompt,
            user_content,
            api_key,
            model_id,
            temperature,
            max_tokens,
            timeout_sec,
            reasoning_effort="low",
        ):
            calls.append((model_id, reasoning_effort))
            return (
                {
                    "second_bias_60m": "NEUTRAL",
                    "second_bias_240m": "NEUTRAL",
                    "second_expected_move_bps_60m": 0.0,
                    "second_expected_move_bps_240m": 0.0,
                    "agreement_state": "AGREE",
                    "second_confidence": 0.65,
                    "conflict_note_fa": "هم‌سویی داده‌ها.",
                    "key_risk_fa": "ریسک نوسان داده کلان.",
                },
                {"prompt_tokens": 500, "candidates_tokens": 90, "thoughts_tokens": 0},
                None,
            )

        with mock.patch.object(xau_mod, "call_openrouter_json", side_effect=fake_openrouter):
            verdict_ds, _tokens_ds, err_ds = xau_mod._call_xau_second_opinion(
                {"spot_xau_usd": 3780.0},
                {"bias_60m": "NEUTRAL", "bias_240m": "NEUTRAL"},
                api_key="test-openrouter-key",
            )
            verdict_hk, _tokens_hk, err_hk = xau_mod._call_xau_second_opinion(
                {"spot_xau_usd": 3780.0},
                {"bias_60m": "NEUTRAL", "bias_240m": "NEUTRAL"},
                api_key="test-openrouter-key",
                model_id=xau_mod.OPENROUTER_CLAUDE_HAIKU_MODEL_ID,
            )

        self.assertIsNone(err_ds)
        self.assertIsNone(err_hk)
        self.assertEqual(verdict_ds["model_id"], "deepseek/deepseek-v4.1-flash-1214")
        self.assertEqual(verdict_hk["model_id"], "anthropic/claude-haiku-5.5")
        self.assertEqual(
            calls,
            [
                ("deepseek/deepseek-v4.1-flash-1214", "none"),
                ("anthropic/claude-haiku-5.5", "low"),
            ],
        )

    def test_xau_second_opinion_falls_back_to_haiku_when_deepseek_errors(self) -> None:
        from datetime import datetime, timezone
        from unittest import mock

        from core.market_intelligence import xau_cloud_strategist as xau_mod

        t0 = int(datetime(2026, 12, 16, 12, 0, tzinfo=timezone.utc).timestamp())
        calls: list[tuple[str, str]] = []

        def fake_openrouter(
            *,
            system_prompt,
            user_content,
            api_key,
            model_id,
            temperature,
            max_tokens,
            timeout_sec,
            reasoning_effort="low",
        ):
            calls.append((model_id, reasoning_effort))
            if "deepseek" in model_id:
                return None, {"prompt_tokens": 450}, "http_502: upstream error"
            return (
                {
                    "second_bias_60m": "BEARISH",
                    "second_bias_240m": "BEARISH",
                    "second_expected_move_bps_60m": -10.0,
                    "second_expected_move_bps_240m": -20.0,
                    "agreement_state": "CONFLICT",
                    "second_confidence": 0.72,
                    "conflict_note_fa": "تعارض با روند فنی.",
                    "key_risk_fa": "ریسک اصلاح دلار.",
                },
                {"prompt_tokens": 520, "candidates_tokens": 110, "thoughts_tokens": 40},
                None,
            )

        def fake_neon(ctx, *, api_key, thinking_level="medium", timeout_sec=75):
            return (
                {
                    "bias_60m": "BULLISH",
                    "bias_240m": "BULLISH",
                    "bias_24h": "BULLISH",
                    "expected_move_bps_60m": 15.0,
                    "expected_move_bps_240m": 25.0,
                    "expected_move_bps_24h": 40.0,
                    "prob_up": 0.65,
                    "prob_down": 0.15,
                    "prob_range": 0.20,
                    "confidence": 0.78,
                    "volatility_risk": 0.55,
                    "shock_band_multiplier": 1.1,
                    "priced_in_verdict": "FRESH_CATALYST",
                    "key_support_usd": 3760.0,
                    "key_resistance_usd": 3820.0,
                    "invalidation_usd": 3740.0,
                    "headline_fa": "تیتر صعودی",
                    "reasoning_fa": "دلیل صعودی",
                },
                {"prompt_tokens": 800, "candidates_tokens": 180, "thoughts_tokens": 200},
                None,
            )

        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            news_db = tmp_dir / "news_intel.sqlite3"
            env_file = tmp_dir / "env"
            env_file.write_text("GEMINI_API_KEY=dummy\n", encoding="utf-8")

            with mock.patch.object(xau_mod, "call_openrouter_json", side_effect=fake_openrouter):
                dash = xau_mod.run_xau_strategist_cycle(
                    db_path=news_db,
                    latest_json_path=tmp_dir / "xau.json",
                    env_path=env_file,
                    ohlcv_db_path=tmp_dir / "missing_ohlcv.sqlite3",
                    ta_snapshot_path=tmp_dir / "missing_ta.json",
                    sidecar_path=tmp_dir / "missing_cal.json",
                    now_epoch=t0,
                    force=True,
                    openrouter_api_key="test-openrouter-key",
                    tv_fn=lambda: {
                        "status": "OK",
                        "tickers": {"OANDA:XAUUSD": {"close": 3780.0}},
                        "derived": {"tokenized_vs_spot_gap_bps": 10.0},
                    },
                    paxg_fn=lambda: {"status": "OK", "mark_price": 3781.0},
                    okx_fn=lambda: {"status": "OK", "last": 3782.0},
                    cot_fn=lambda db, now_epoch: {"status": "FRESH", "mm_net_pct_oi": 20.0},
                    call_fn=fake_neon,
                )

            self.assertEqual(dash["last_cycle"]["second_opinion"], "OK:CONFLICT")
            self.assertEqual(
                calls,
                [
                    ("deepseek/deepseek-v4.1-flash-1214", "none"),
                    ("anthropic/claude-haiku-5.5", "low"),
                ],
            )
            conn = sqlite3.connect(str(news_db))
            conn.row_factory = sqlite3.Row
            try:
                opinions = conn.execute("SELECT model_id, agreement_state FROM xau_second_opinions").fetchall()
                usage_rows = conn.execute(
                    "SELECT model_id, status FROM news_api_usage ORDER BY rowid ASC"
                ).fetchall()
            finally:
                conn.close()

            self.assertEqual(len(opinions), 1)
            self.assertEqual(str(opinions[0]["model_id"]), "anthropic/claude-haiku-5.5")
            self.assertEqual(str(opinions[0]["agreement_state"]), "CONFLICT")
            self.assertEqual(
                [(str(r["model_id"]), str(r["status"])) for r in usage_rows],
                [
                    (xau_mod.XAU_NEON_MODEL_ID, "OK"),
                    ("deepseek/deepseek-v4.1-flash-1214", "ERROR"),
                    ("anthropic/claude-haiku-5.5", "OK"),
                ],
            )

    def test_xau_horizon_aware_no_effect_deadbands(self) -> None:
        from core.market_intelligence.xau_cloud_strategist import (
            XAU_OUTCOME_NO_EFFECT_BPS_BY_HORIZON,
            init_xau_strategist_schema,
            settle_xau_strategist_outcomes,
        )

        self.assertEqual(
            XAU_OUTCOME_NO_EFFECT_BPS_BY_HORIZON["XAUUSD"],
            {"60m": 12.0, "4h": 25.0, "24h": 45.0},
        )
        self.assertEqual(
            XAU_OUTCOME_NO_EFFECT_BPS_BY_HORIZON["ABSHODEH_PAPER_TOMORROW"],
            {"60m": 25.0, "4h": 45.0, "24h": 80.0},
        )

        now_ts = self.NOW
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            news_db = tmp_dir / "news_intel.sqlite3"
            ohlcv_db = tmp_dir / "ohlcv.sqlite3"
            init_xau_strategist_schema(news_db)
            # +20 bps inside the 4h band but outside the 60m band.
            _create_mock_ohlcv_db(
                ohlcv_db,
                [
                    ("XAUUSD", now_ts - 300, 3_780.0),
                    ("XAUUSD", now_ts + 3_300, 3_787.56),
                    ("XAUUSD", now_ts + 14_100, 3_787.56),
                ],
            )
            conn = sqlite3.connect(str(news_db))
            try:
                for horizon_sec, label, predicted in (
                    (3_600, "60m", "BULLISH"),
                    (14_400, "4h", "NEUTRAL"),
                ):
                    conn.execute(
                        """
                        INSERT INTO xau_strategist_outcomes (
                            analysis_id, symbol, horizon_sec, horizon_label,
                            origin_epoch, origin_bar_epoch, origin_price,
                            target_epoch, predicted_bias
                        ) VALUES (1, 'XAUUSD', ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            horizon_sec,
                            label,
                            now_ts,
                            now_ts - 300,
                            3_780.0,
                            now_ts + horizon_sec,
                            predicted,
                        ),
                    )
                conn.commit()
            finally:
                conn.close()

            settled = settle_xau_strategist_outcomes(
                news_db, ohlcv_db_path=ohlcv_db, now_epoch=now_ts + 14_700
            )
            self.assertEqual(settled, 2)

            conn = sqlite3.connect(str(news_db))
            conn.row_factory = sqlite3.Row
            try:
                rows = {
                    str(r["horizon_label"]): r
                    for r in conn.execute(
                        "SELECT horizon_label, return_bps, actual_outcome, ai_hit "
                        "FROM xau_strategist_outcomes"
                    ).fetchall()
                }
            finally:
                conn.close()
            self.assertAlmostEqual(float(rows["60m"]["return_bps"]), 20.0, places=2)
            self.assertEqual(str(rows["60m"]["actual_outcome"]), "INCREASE")
            self.assertEqual(int(rows["60m"]["ai_hit"]), 1)
            self.assertAlmostEqual(float(rows["4h"]["return_bps"]), 20.0, places=2)
            # 20 bps is inside the 25 bps 4h XAUUSD band -> NO_EFFECT/NEUTRAL hit.
            self.assertEqual(str(rows["4h"]["actual_outcome"]), "NO_EFFECT")
            self.assertEqual(int(rows["4h"]["ai_hit"]), 1)

    def test_xau_24h_bias_blend_and_partial_vs_conflict_dampening(self) -> None:
        from core.market_intelligence.xau_cloud_strategist import (
            build_xau_cloud_pod_snapshot,
            init_xau_strategist_schema,
        )

        now_ts = self.NOW
        with tempfile.TemporaryDirectory() as tmp:
            news_db = Path(tmp) / "news_intel.sqlite3"
            init_xau_strategist_schema(news_db)
            conn = sqlite3.connect(str(news_db))
            try:
                cur = conn.execute(
                    """
                    INSERT INTO xau_strategist_analyses (
                        ts_epoch, trigger_reason, model_id, thinking_level, anchor_mode,
                        bias_60m, bias_240m, bias_24h, expected_move_bps_60m,
                        expected_move_bps_240m, expected_move_bps_24h, prob_up, prob_down,
                        prob_range, confidence, volatility_risk, shock_band_multiplier,
                        priced_in_verdict, headline_fa, reasoning_fa, context_json,
                        raw_response_json
                    ) VALUES (?, 'SCHEDULED_1H', 'm', 'low', 'SPOT_AND_MACRO', 'NEUTRAL',
                              'BULLISH', 'BEARISH', 30.0, 40.0, 55.0, 0.4, 0.4, 0.2,
                              0.70, 0.6, 1.15, 'FRESH_CATALYST', 'تیتر', 'دلیل', '{}', '{}')
                    """,
                    (now_ts - 60,),
                )
                analysis_id = int(cur.lastrowid)
                conn.execute(
                    """
                    INSERT INTO xau_second_opinions (
                        analysis_id, ts_epoch, model_id, second_bias_60m,
                        second_bias_240m, agreement_state
                    ) VALUES (?, ?, 'anthropic/claude-haiku-5.5', 'NEUTRAL',
                              'BULLISH', 'PARTIAL')
                    """,
                    (analysis_id, now_ts - 30),
                )
                conn.commit()
            finally:
                conn.close()

            snap = build_xau_cloud_pod_snapshot(news_db, as_of_epoch=now_ts)
            self.assertEqual(snap["second_opinion"]["agreement_state"], "PARTIAL")
            # 0.40 * (+1 4h) + 0.60 * (-1 24h) = -0.20, so the 24h macro horizon
            # flips the emitted bias despite the bullish 4h read.
            self.assertLess(snap["directional_bias"], 0.0)
            self.assertAlmostEqual(snap["directional_bias"], -0.1399, places=3)
            # 40 bps * FRESH_CATALYST 0.72 * 4h dampening 0.55 * PARTIAL 0.90.
            self.assertAlmostEqual(snap["horizon_bps"]["240m"], 14.21, places=2)
            self.assertLessEqual(abs(snap["horizon_bps"]["240m"]), 22.0)
            partial_conf = snap["confidence"]
            partial_240 = snap["horizon_bps"]["240m"]

            conn = sqlite3.connect(str(news_db))
            try:
                conn.execute(
                    "UPDATE xau_second_opinions SET agreement_state = 'CONFLICT'"
                )
                conn.commit()
            finally:
                conn.close()

            conflict_snap = build_xau_cloud_pod_snapshot(news_db, as_of_epoch=now_ts)
            self.assertEqual(
                conflict_snap["second_opinion"]["agreement_state"], "CONFLICT"
            )
            self.assertLess(conflict_snap["confidence"], partial_conf)
            self.assertLess(conflict_snap["horizon_bps"]["240m"], partial_240)
            self.assertAlmostEqual(conflict_snap["confidence"], 0.559, places=3)
            self.assertAlmostEqual(conflict_snap["horizon_bps"]["240m"], 11.85, places=2)

    def test_xau_routine_run_deferred_when_gemini_daily_budget_spent(self) -> None:
        from core.market_intelligence.xau_cloud_strategist import (
            XAU_NEON_MODEL_ID,
            init_xau_strategist_schema,
            should_run_xau_strategist,
        )

        now_ts = int(llm_router.datetime.now(tz=llm_router.timezone.utc).timestamp())
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            news_db = tmp_dir / "news_intel.sqlite3"
            sidecar = tmp_dir / "missing_cal.json"
            store = NewsIntelStore(news_db)
            init_xau_strategist_schema(news_db)
            conn = sqlite3.connect(str(news_db))
            try:
                conn.execute(
                    """
                    INSERT INTO xau_strategist_analyses (
                        ts_epoch, trigger_reason, model_id, thinking_level, anchor_mode,
                        bias_60m, bias_240m, bias_24h, expected_move_bps_60m,
                        expected_move_bps_240m, expected_move_bps_24h, prob_up, prob_down,
                        prob_range, confidence, volatility_risk, shock_band_multiplier,
                        priced_in_verdict, headline_fa, reasoning_fa, context_json,
                        raw_response_json
                    ) VALUES (?, 'SCHEDULED_1H', 'm', 'low', 'SPOT_AND_MACRO', 'NEUTRAL',
                              'NEUTRAL', 'NEUTRAL', 5.0, 7.0, 9.0, 0.3, 0.3, 0.4, 0.55,
                              0.35, 1.0, 'RANGE_WAIT', 'تیتر', 'دلیل', '{}', '{}')
                    """,
                    (now_ts - 20_000,),
                )
                conn.commit()
            finally:
                conn.close()
            # Today's Neon spend already exceeds the free-credit daily budget.
            store.record_api_usage(
                now_epoch=now_ts,
                cluster_count=1,
                prompt_tokens=400_000,
                candidates_tokens=400_000,
                status="OK",
                model_id=XAU_NEON_MODEL_ID,
            )

            due, reason, thinking = should_run_xau_strategist(
                news_db, now_epoch=now_ts, sidecar_path=sidecar
            )
            self.assertFalse(due)
            self.assertEqual(reason, "GEMINI_DAILY_BUDGET_REACHED")
            self.assertEqual(thinking, "low")

            # A forced run always bypasses the soft budget.
            due_forced, reason_forced, _ = should_run_xau_strategist(
                news_db, now_epoch=now_ts, sidecar_path=sidecar, force=True
            )
            self.assertTrue(due_forced)
            self.assertEqual(reason_forced, "FORCED")

            # A wider explicit budget lets the routine run through again.
            due_wide, reason_wide, thinking_wide = should_run_xau_strategist(
                news_db,
                now_epoch=now_ts,
                sidecar_path=sidecar,
                daily_budget_usd=10.0,
            )
            self.assertTrue(due_wide)
            self.assertTrue(str(reason_wide).startswith("SCHEDULED_"))
            self.assertEqual(thinking_wide, "low")

    def test_calibrated_shock_multiplier_and_verdict_shrinkage(self) -> None:
        from core.market_intelligence.xau_cloud_strategist import (
            XAU_SHOCK_HALF_LIFE_SEC,
            _calibrate_shock_multiplier,
            build_xau_cloud_pod_snapshot,
            init_xau_strategist_schema,
        )

        self.assertAlmostEqual(XAU_SHOCK_HALF_LIFE_SEC, 5400.0)
        cal = _calibrate_shock_multiplier

        # RANGE_WAIT on a routine run resets any raw shock to 1.0.
        self.assertEqual(
            cal(
                1.30,
                trigger_reason="SCHEDULED_1H",
                priced_in_verdict="RANGE_WAIT",
                volatility_risk=0.90,
            ),
            1.0,
        )
        # Routine 1.30 with calm tape and priced-in verdict collapses to 1.0.
        self.assertEqual(
            cal(
                1.30,
                trigger_reason="SCHEDULED_1H",
                priced_in_verdict="PARTIALLY_PRICED_IN",
                volatility_risk=0.50,
                xau_chg_1h_pct=0.10,
                weekend_gap_bps=10.0,
                vix=18.0,
            ),
            1.0,
        )
        # ...but elevated volatility keeps the damped 1.15 band.
        self.assertEqual(
            cal(
                1.30,
                trigger_reason="SCHEDULED_1H",
                priced_in_verdict="PARTIALLY_PRICED_IN",
                volatility_risk=0.85,
                xau_chg_1h_pct=0.10,
                weekend_gap_bps=10.0,
                vix=18.0,
            ),
            1.15,
        )
        # Breaking Tier-1 event keeps the full 1.30 band.
        self.assertEqual(
            cal(
                1.30,
                trigger_reason="EVENT_DRIVEN_HIGH_NEWS",
                priced_in_verdict="FRESH_CATALYST",
                volatility_risk=0.50,
            ),
            1.30,
        )
        # |chg_1h| >= 0.9% and VIX >= 28 also justify 1.30.
        self.assertEqual(
            cal(
                1.30,
                trigger_reason="SCHEDULED_1H",
                priced_in_verdict="FRESH_CATALYST",
                volatility_risk=0.40,
                xau_chg_1h_pct=1.20,
            ),
            1.30,
        )
        self.assertEqual(
            cal(
                1.30,
                trigger_reason="SCHEDULED_1H",
                priced_in_verdict="FRESH_CATALYST",
                volatility_risk=0.40,
                vix=30.0,
            ),
            1.30,
        )
        # FRESH_CATALYST with elevated volatility keeps 1.15.
        self.assertEqual(
            cal(
                1.15,
                trigger_reason="INITIAL",
                priced_in_verdict="FRESH_CATALYST",
                volatility_risk=0.90,
            ),
            1.15,
        )

        with tempfile.TemporaryDirectory() as tmp:
            news_db = Path(tmp) / "news_intel.sqlite3"
            init_xau_strategist_schema(news_db)
            now_ts = self.NOW

            def seed(
                *,
                age_sec: int,
                verdict: str,
                shock: float,
                trigger: str,
                mv240: float = 40.0,
            ) -> None:
                conn = sqlite3.connect(str(news_db))
                try:
                    conn.execute(
                        """
                        INSERT INTO xau_strategist_analyses (
                            ts_epoch, trigger_reason, model_id, thinking_level, anchor_mode,
                            bias_60m, bias_240m, bias_24h, expected_move_bps_60m,
                            expected_move_bps_240m, expected_move_bps_24h, prob_up, prob_down,
                            prob_range, confidence, volatility_risk, shock_band_multiplier,
                            priced_in_verdict, headline_fa, reasoning_fa, context_json,
                            raw_response_json
                        ) VALUES (?, ?, 'm', 'low', 'SPOT_AND_MACRO', 'BULLISH', 'BULLISH',
                                  'BULLISH', 30.0, ?, 50.0, 0.5, 0.2, 0.3, 0.7, 0.5, ?, ?,
                                  'تیتر', 'دلیل', '{}', '{}')
                        """,
                        (now_ts - age_sec, trigger, mv240, shock, verdict),
                    )
                    conn.commit()
                finally:
                    conn.close()

            # PARTIALLY_PRICED_IN: 50% verdict shrink + shock capped at 1.10, then decayed.
            seed(
                age_sec=60,
                verdict="PARTIALLY_PRICED_IN",
                shock=1.30,
                trigger="SCHEDULED_1H",
            )
            snap = build_xau_cloud_pod_snapshot(news_db, as_of_epoch=now_ts)
            self.assertEqual(snap["status"], "OK")
            self.assertAlmostEqual(snap["horizon_bps"]["240m"], 10.97, places=2)
            self.assertLessEqual(snap["shock_band_multiplier"], 1.10)
            self.assertAlmostEqual(snap["shock_band_multiplier"], 1.099, places=3)

            # 90 minutes later the shock excess must have halved (half-life decay).
            snap_90m = build_xau_cloud_pod_snapshot(
                news_db, as_of_epoch=now_ts + int(XAU_SHOCK_HALF_LIFE_SEC)
            )
            self.assertAlmostEqual(snap_90m["shock_band_multiplier"], 1.05, places=3)
            self.assertLess(
                snap_90m["horizon_bps"]["240m"], snap["horizon_bps"]["240m"]
            )

        with tempfile.TemporaryDirectory() as tmp:
            news_db = Path(tmp) / "news_intel.sqlite3"
            init_xau_strategist_schema(news_db)
            now_ts = self.NOW
            conn = sqlite3.connect(str(news_db))
            try:
                conn.execute(
                    """
                    INSERT INTO xau_strategist_analyses (
                        ts_epoch, trigger_reason, model_id, thinking_level, anchor_mode,
                        bias_60m, bias_240m, bias_24h, expected_move_bps_60m,
                        expected_move_bps_240m, expected_move_bps_24h, prob_up, prob_down,
                        prob_range, confidence, volatility_risk, shock_band_multiplier,
                        priced_in_verdict, headline_fa, reasoning_fa, context_json,
                        raw_response_json
                    ) VALUES (?, 'SCHEDULED_1H', 'm', 'low', 'SPOT_AND_MACRO', 'NEUTRAL',
                              'NEUTRAL', 'NEUTRAL', 20.0, 40.0, 60.0, 0.4, 0.3, 0.3, 0.5, 0.4,
                              1.30, 'RANGE_WAIT', 'تیتر', 'دلیل', '{}', '{}')
                    """,
                    (now_ts - 60,),
                )
                conn.commit()
            finally:
                conn.close()
            range_snap = build_xau_cloud_pod_snapshot(news_db, as_of_epoch=now_ts)
            # RANGE_WAIT shrinks 240m by 0.30, horizon-dampens by 0.55 and resets
            # the shock band to exactly 1.0.
            self.assertAlmostEqual(range_snap["horizon_bps"]["240m"], 6.58, places=2)
            self.assertEqual(range_snap["shock_band_multiplier"], 1.0)
HYBRID_NOW = 1_796_000_100
DEEPSEEK_MODEL_ID = "deepseek/deepseek-v4.1-flash-1017"
GPT_LUNA_MODEL_ID = "openai/gpt-6-luna"
CLAUDE_HAIKU_MODEL_ID = "anthropic/claude-haiku-5.5"
GEMINI_HYDROGEN_MODEL = "models/gemini-4-hydrogen"


def _insert_hybrid_cluster(
    db_path: Path,
    *,
    title: str,
    published_epoch: int,
    is_bazaar_policy: int = 0,
    max_relevance: float = 0.60,
) -> int:
    conn = sqlite3.connect(str(db_path))
    try:
        cur = conn.execute(
            """
            INSERT INTO news_clusters (
                domain, canonical_title, canonical_body, tokens_json,
                first_seen_epoch, last_seen_epoch, published_epoch, mention_count,
                source_ids_json, max_reliability, max_relevance, is_bazaar_policy,
                needs_analysis
            ) VALUES ('GLOBAL', ?, 'body text', '[]', ?, ?, ?, 1, '[]', 0.90, ?, ?, 1)
            """,
            (
                title,
                published_epoch,
                published_epoch,
                published_epoch,
                max_relevance,
                is_bazaar_policy,
            ),
        )
        conn.commit()
        return int(cur.lastrowid)
    finally:
        conn.close()


def _saved_analysis_models(db_path: Path) -> dict[int, str]:
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute(
            "SELECT cluster_id, model_id FROM news_analyses"
        ).fetchall()
    finally:
        conn.close()
    return {int(row["cluster_id"]): str(row["model_id"]) for row in rows}


def _tier1_item(cluster_id: int, **overrides: object) -> dict:
    item: dict = {
        "cluster_id": int(cluster_id),
        "relevance": "LOW",
        "story_key": "",
        "novelty": "NEW_CATALYST",
        "duplicate_of_cluster_id": 0,
        "category": "OTHER",
        "horizon": "INTRADAY",
        "xau_direction": "NEUTRAL",
        "iran_fx_direction": "NEUTRAL",
        "abshodeh_direction": "NEUTRAL",
        "impact_magnitude": 0.2,
        "volatility_risk": 0.3,
        "confidence": 0.8,
        "prob_up": 0.3,
        "prob_down": 0.3,
        "prob_range": 0.4,
        "bazaar_status_note_fa": "",
        "summary_fa": "خلاصه آزمایشی خبر برای تحلیل لایه اول",
        "headline_fa": "تیتر آزمایشی خبر",
        "news_detail_fa": "جزئیات آزمایشی خبر برای تحلیل دقیق بازار",
        "why_important_fa": "اهمیت آزمایشی این خبر برای بازار طلا",
        "gemini_analysis_fa": "تحلیل آزمایشی مسیر انتقال اثر خبر",
        "telegram_worthy": False,
        "event_theme": "OTHER_THEME",
        "escalation_level": "ROUTINE_IN_REGIME",
        "market_surprise_score": 0.2,
    }
    item.update(overrides)
    return item
class LlmRouterHelperTests(unittest.TestCase):
    def test_extract_json_object_strips_think_blocks_and_fences(self) -> None:
        raw = (
            "preamble  thinkinginternal reasoning only</think>\n"
            '```json\n{"items": [{"cluster_id": 7}]}\n```\ntrailing prose'
        )
        self.assertEqual(
            llm_router.extract_json_object(raw), {"items": [{"cluster_id": 7}]}
        )
        self.assertEqual(
            llm_router.extract_json_object('prefix {"a": {"b": 2}} trailing'),
            {"a": {"b": 2}},
        )
        self.assertIsNone(llm_router.extract_json_object("no json here"))
        self.assertIsNone(llm_router.extract_json_object(""))
        self.assertIsNone(llm_router.extract_json_object("[1, 2, 3]"))

    def test_estimate_call_cost_usd_uses_per_model_pricing(self) -> None:
        self.assertAlmostEqual(
            llm_router.estimate_call_cost_usd(
                DEEPSEEK_MODEL_ID,
                prompt_tokens=1_000_000,
                candidates_tokens=1_000_000,
            ),
            0.295,
        )
        # DeepSeek completion_tokens already include reasoning: no double count.
        self.assertAlmostEqual(
            llm_router.estimate_call_cost_usd(
                DEEPSEEK_MODEL_ID,
                prompt_tokens=0,
                candidates_tokens=0,
                thoughts_tokens=1_000_000,
            ),
            0.0,
        )
        self.assertAlmostEqual(
            llm_router.estimate_call_cost_usd(
                GEMINI_HYDROGEN_MODEL,
                prompt_tokens=1_000_000,
                candidates_tokens=1_000_000,
            ),
            9.0,
        )
        # Gemini reports thoughts separately, so they are billed on top.
        self.assertAlmostEqual(
            llm_router.estimate_call_cost_usd(
                GEMINI_HYDROGEN_MODEL,
                prompt_tokens=0,
                candidates_tokens=0,
                thoughts_tokens=1_000_000,
            ),
            7.5,
        )
        self.assertEqual(
            llm_router.estimate_call_cost_usd(
                "unknown/model", prompt_tokens=10, candidates_tokens=10
            ),
            0.0,
        )
        self.assertEqual(llm_router.DEFAULT_OPENROUTER_MODEL_ID, GPT_LUNA_MODEL_ID)
        self.assertEqual(
            llm_router.DEFAULT_OPENROUTER_MODEL_ID,
            llm_router.OPENROUTER_GPT_LUNA_MODEL_ID,
        )
        self.assertAlmostEqual(llm_router.DEFAULT_GEMINI_DAILY_BUDGET_USD, 1.15)

    def test_openrouter_reasoning_tokens_are_not_double_counted(self) -> None:
        # OpenRouter `completion_tokens` already include `reasoning_tokens`.
        self.assertAlmostEqual(
            llm_router.estimate_call_cost_usd(
                GPT_LUNA_MODEL_ID,
                prompt_tokens=1_000_000,
                candidates_tokens=1_000_000,
                thoughts_tokens=1_000_000,
            ),
            0.6,
        )
        self.assertAlmostEqual(
            llm_router.estimate_call_cost_usd(
                CLAUDE_HAIKU_MODEL_ID,
                prompt_tokens=1_000_000,
                candidates_tokens=1_000_000,
                thoughts_tokens=1_000_000,
            ),
            0.6,
        )
        # Without billed reasoning inclusion the extra thoughts are billed.
        self.assertAlmostEqual(
            llm_router.estimate_call_cost_usd(
                "models/gemini-4-neon",
                prompt_tokens=1_000_000,
                candidates_tokens=1_000_000,
                thoughts_tokens=1_000_000,
            ),
            33.0,
        )

    def test_openrouter_omits_temperature_for_reasoning_models(self) -> None:
        captured: list[dict] = []

        class _FakeResponse:
            def __init__(self, payload: dict) -> None:
                self._payload = payload

            def read(self, _size: int = 0) -> bytes:
                return json.dumps(self._payload).encode("utf-8")

            def __enter__(self) -> "_FakeResponse":
                return self

            def __exit__(self, *_exc: object) -> bool:
                return False

        def fake_urlopen(request, timeout=0):
            captured.append(json.loads(request.data.decode("utf-8")))
            return _FakeResponse(
                {
                    "choices": [{"message": {"content": '{"ok": true}'}}],
                    "usage": {
                        "prompt_tokens": 100,
                        "completion_tokens": 40,
                        "completion_tokens_details": {"reasoning_tokens": 25},
                        "cost": 0.0042,
                    },
                }
            )

        with mock.patch.object(llm_router.urllib.request, "urlopen", fake_urlopen):
            for model_id in (GPT_LUNA_MODEL_ID, CLAUDE_HAIKU_MODEL_ID):
                decoded, tokens, err = llm_router.call_openrouter_json(
                    system_prompt="s",
                    user_content="u",
                    api_key="test-openrouter-key",
                    model_id=model_id,
                    reasoning_effort="low",
                )
                self.assertIsNone(err)
                self.assertEqual(decoded, {"ok": True})
                self.assertNotIn("temperature", captured[-1])
                self.assertEqual(
                    captured[-1]["reasoning"],
                    {"effort": "low"},
                )
                self.assertEqual(tokens["prompt_tokens"], 100)
                self.assertEqual(tokens["candidates_tokens"], 40)
                self.assertEqual(tokens["thoughts_tokens"], 25)
                self.assertAlmostEqual(tokens["billed_cost_usd"], 0.0042)

            # A non-reasoning model keeps temperature in the payload.
            _decoded, _tokens, err = llm_router.call_openrouter_json(
                system_prompt="s",
                user_content="u",
                api_key="test-openrouter-key",
                model_id=DEEPSEEK_MODEL_ID,
            )
            self.assertIsNone(err)
            self.assertIn("temperature", captured[-1])

            # Explicit ``reasoning_effort="none"`` maps cleanly to disabled reasoning.
            for disabled_model in (
                llm_router.OPENROUTER_DEEPSEEK_MODEL_ID,
                GPT_LUNA_MODEL_ID,
            ):
                _decoded, _tokens, err = llm_router.call_openrouter_json(
                    system_prompt="s",
                    user_content="u",
                    api_key="test-openrouter-key",
                    model_id=disabled_model,
                    reasoning_effort="none",
                )
                self.assertIsNone(err)
                self.assertEqual(captured[-1]["reasoning"], {"enabled": False})
                self.assertIn("temperature", captured[-1])

    def test_gemini_daily_spend_usd_reads_usage_and_fails_open(self) -> None:
        self.assertTrue(llm_router.get_gemini_daily_spend_usd(None)["budget_available"])
        self.assertEqual(
            llm_router.get_gemini_daily_spend_usd(Path("/nonexistent/x.sqlite3"))[
                "spend_usd"
            ],
            0.0,
        )
        day = llm_router.datetime.fromtimestamp(
            HYBRID_NOW, tz=llm_router.timezone.utc
        ).strftime("%Y-%m-%d")
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "news_intel.sqlite3"
            store = NewsIntelStore(db_path)
            store.record_api_usage(
                now_epoch=HYBRID_NOW,
                cluster_count=1,
                prompt_tokens=1_000_000,
                candidates_tokens=1_000_000,
                status="OK",
                model_id=GEMINI_HYDROGEN_MODEL,
            )
            store.record_api_usage(
                now_epoch=HYBRID_NOW,
                cluster_count=1,
                status="OK",
                model_id=GPT_LUNA_MODEL_ID,
            )
            spend = llm_router.get_gemini_daily_spend_usd(db_path, utc_date=day)
            self.assertEqual(spend["utc_date"], day)
            self.assertAlmostEqual(spend["spend_usd"], 9.0)
            self.assertEqual(spend["calls_today"], 1)
            self.assertFalse(spend["budget_available"])
            self.assertEqual(spend["remaining_usd"], 0.0)
            self.assertAlmostEqual(spend["daily_budget_usd"], 1.15)
            self.assertIn(GEMINI_HYDROGEN_MODEL, spend["by_model"])
            self.assertNotIn(GPT_LUNA_MODEL_ID, spend["by_model"])
            self.assertTrue(
                llm_router.get_gemini_daily_spend_usd(
                    db_path, utc_date=day, daily_budget_usd=20.0
                )["budget_available"]
            )
            # Corrupt database fails open with zero spend and a full budget.
            junk = Path(tmp) / "junk.sqlite3"
            junk.write_bytes(b"not a sqlite database at all")
            self.assertEqual(
                llm_router.get_gemini_daily_spend_usd(junk, utc_date=day)["spend_usd"],
                0.0,
            )

    def test_load_env_secret_prefers_env_then_parses_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            env_file = Path(tmp) / ".news_ai.env"
            env_file.write_text(
                "# root-only secrets\n"
                "\n"
                "OPENROUTER_API_KEY='test-deepseek-placeholder'\n"
                'GEMINI_API_KEY="test-gemini-placeholder"\n',
                encoding="utf-8",
            )
            with mock.patch.dict(os.environ):
                os.environ.pop("OPENROUTER_API_KEY", None)
                os.environ.pop("GEMINI_API_KEY", None)
                self.assertEqual(
                    llm_router.load_env_secret("OPENROUTER_API_KEY", env_file),
                    "test-deepseek-placeholder",
                )
                self.assertEqual(
                    llm_router.load_openrouter_api_key(env_file),
                    "test-deepseek-placeholder",
                )
                self.assertEqual(
                    llm_router.load_gemini_api_key(env_file),
                    "test-gemini-placeholder",
                )
                self.assertEqual(llm_router.load_env_secret("MISSING_KEY", env_file), "")
                self.assertEqual(
                    llm_router.load_env_secret(
                        "OPENROUTER_API_KEY", Path(tmp) / "absent.env"
                    ),
                    "",
                )
                self.assertEqual(llm_router.load_env_secret("", env_file), "")
                os.environ["OPENROUTER_API_KEY"] = "env-wins"
                self.assertEqual(
                    llm_router.load_env_secret("OPENROUTER_API_KEY", env_file),
                    "env-wins",
                )
class HybridNewsEscalationTests(unittest.TestCase):
    def test_escalation_gate_cases(self) -> None:
        cluster = {"cluster_id": 1, "is_bazaar_policy": 0}
        low = _tier1_item(1, relevance="LOW", impact_magnitude=0.2, confidence=0.9)
        self.assertFalse(should_escalate_cluster_to_gemini(cluster, low))
        self.assertTrue(
            should_escalate_cluster_to_gemini(cluster, _tier1_item(1, relevance="HIGH"))
        )
        self.assertTrue(
            should_escalate_cluster_to_gemini(
                cluster, _tier1_item(1, telegram_worthy=True)
            )
        )
        self.assertTrue(
            should_escalate_cluster_to_gemini(
                {"cluster_id": 1, "is_bazaar_policy": 1}, low
            )
        )
        self.assertTrue(
            should_escalate_cluster_to_gemini(
                cluster, _tier1_item(1, bazaar_status_note_fa="تعطیلی بازار طلا")
            )
        )
        self.assertTrue(
            should_escalate_cluster_to_gemini(
                cluster, _tier1_item(1, escalation_level="REGIME_SHIFT")
            )
        )
        self.assertTrue(
            should_escalate_cluster_to_gemini(
                cluster, _tier1_item(1, impact_magnitude=0.70)
            )
        )
        # MEDIUM + material impact but low confidence escalates (uncertain call).
        self.assertTrue(
            should_escalate_cluster_to_gemini(
                cluster,
                _tier1_item(1, relevance="MEDIUM", impact_magnitude=0.5, confidence=0.5),
            )
        )
        # MEDIUM + material impact with confidence stays Tier-1 cheap.
        self.assertFalse(
            should_escalate_cluster_to_gemini(
                cluster,
                _tier1_item(1, relevance="MEDIUM", impact_magnitude=0.5, confidence=0.9),
            )
        )
        # Rehashes and confirmed duplicates never spend Gemini tokens.
        self.assertFalse(
            should_escalate_cluster_to_gemini(
                cluster, _tier1_item(1, relevance="HIGH", novelty="DUPLICATE_REHASH")
            )
        )
        self.assertFalse(
            should_escalate_cluster_to_gemini(
                cluster, _tier1_item(1, relevance="HIGH", novelty="PRICE_RECAP_ONLY")
            )
        )
        self.assertFalse(
            should_escalate_cluster_to_gemini(
                cluster, _tier1_item(1, relevance="HIGH", duplicate_of_cluster_id=9)
            )
        )

    def test_hybrid_routine_batch_uses_deepseek_only(self) -> None:
        import core.market_intelligence.news_intel as ni

        with tempfile.TemporaryDirectory() as tmp:
            news_db = Path(tmp) / "news_intel.sqlite3"
            store = NewsIntelStore(news_db)
            routine = _insert_hybrid_cluster(
                news_db, title="routine macro note", published_epoch=HYBRID_NOW - 600
            )
            deepseek_seen: list[list[int]] = []
            gemini_seen: list[list[int]] = []

            def fake_deepseek(
                clusters, *, api_key, recent_stories=None, regime_memory=None, timeout_sec=45
            ):
                deepseek_seen.append([int(cl["cluster_id"]) for cl in clusters])
                return (
                    [_tier1_item(int(cl["cluster_id"])) for cl in clusters],
                    {"prompt_tokens": 100, "candidates_tokens": 50, "thoughts_tokens": 10},
                    None,
                )

            def fake_gemini(
                clusters, *, api_key, recent_stories=None, regime_memory=None, timeout_sec=40
            ):
                gemini_seen.append([int(cl["cluster_id"]) for cl in clusters])
                return [], {}, None

            result = analyze_pending_clusters_hybrid(
                store,
                now_epoch=HYBRID_NOW,
                openrouter_api_key="test-openrouter-key",
                gemini_api_key="test-gemini-key",
                coalesce=False,
                deepseek_call_fn=fake_deepseek,
                gemini_call_fn=fake_gemini,
            )
            self.assertEqual(result["status"], "OK")
            self.assertEqual(result["deepseek_calls"], 1)
            self.assertEqual(result["gemini_calls"], 0)
            self.assertEqual(result["escalated"], 0)
            self.assertEqual(result["calls"], 1)
            self.assertEqual(result["analyzed"], 1)
            self.assertEqual(deepseek_seen, [[routine]])
            self.assertEqual(gemini_seen, [])
            self.assertEqual(
                _saved_analysis_models(news_db),
                {routine: ni.OPENROUTER_TIER1_MODEL_ID},
            )
            budget = store.get_budget_status(
                now_epoch=HYBRID_NOW, model_id=ni.OPENROUTER_TIER1_MODEL_ID
            )
            self.assertEqual(budget["calls_today"], 1)
            self.assertEqual(budget["prompt_tokens_today"], 100)

    def test_hybrid_mixed_batch_escalates_only_high(self) -> None:
        import core.market_intelligence.news_intel as ni

        with tempfile.TemporaryDirectory() as tmp:
            news_db = Path(tmp) / "news_intel.sqlite3"
            store = NewsIntelStore(news_db)
            high_id = _insert_hybrid_cluster(
                news_db,
                title="Fed surprises with 50bps cut",
                published_epoch=HYBRID_NOW - 300,
                max_relevance=0.92,
            )
            low_id = _insert_hybrid_cluster(
                news_db,
                title="routine analyst commentary",
                published_epoch=HYBRID_NOW - 200,
                max_relevance=0.40,
            )
            deepseek_seen: list[list[int]] = []
            gemini_seen: list[list[int]] = []

            def fake_deepseek(
                clusters, *, api_key, recent_stories=None, regime_memory=None, timeout_sec=45
            ):
                deepseek_seen.append([int(cl["cluster_id"]) for cl in clusters])
                out = []
                for cl in clusters:
                    cid = int(cl["cluster_id"])
                    if cid == high_id:
                        out.append(
                            _tier1_item(
                                cid,
                                relevance="HIGH",
                                impact_magnitude=0.8,
                                telegram_worthy=True,
                            )
                        )
                    else:
                        out.append(_tier1_item(cid, relevance="LOW", impact_magnitude=0.1))
                return (
                    out,
                    {"prompt_tokens": 200, "candidates_tokens": 80, "thoughts_tokens": 0},
                    None,
                )

            def fake_gemini(
                clusters, *, api_key, recent_stories=None, regime_memory=None, timeout_sec=40
            ):
                gemini_seen.append([int(cl["cluster_id"]) for cl in clusters])
                return (
                    [
                        _tier1_item(
                            int(cl["cluster_id"]),
                            relevance="HIGH",
                            impact_magnitude=0.9,
                            headline_fa="تیتر ارتقا یافته تحلیل گوگل",
                        )
                        for cl in clusters
                    ],
                    {"prompt_tokens": 300, "candidates_tokens": 120, "thoughts_tokens": 40},
                    None,
                )

            result = analyze_pending_clusters_hybrid(
                store,
                now_epoch=HYBRID_NOW,
                openrouter_api_key="test-openrouter-key",
                gemini_api_key="test-gemini-key",
                coalesce=False,
                deepseek_call_fn=fake_deepseek,
                gemini_call_fn=fake_gemini,
            )
            self.assertEqual(result["status"], "OK")
            self.assertEqual(result["deepseek_calls"], 1)
            self.assertEqual(result["gemini_calls"], 1)
            self.assertEqual(result["escalated"], 1)
            self.assertEqual(result["calls"], 2)
            self.assertEqual(result["analyzed"], 2)
            self.assertEqual(len(deepseek_seen), 1)
            self.assertEqual(set(deepseek_seen[0]), {high_id, low_id})
            self.assertEqual(gemini_seen, [[high_id]])
            self.assertEqual(
                _saved_analysis_models(news_db),
                {high_id: ni.GEMINI_MODEL_ID, low_id: ni.OPENROUTER_TIER1_MODEL_ID},
            )

    def test_hybrid_deepseek_error_falls_back_to_gemini(self) -> None:
        import core.market_intelligence.news_intel as ni

        with tempfile.TemporaryDirectory() as tmp:
            news_db = Path(tmp) / "news_intel.sqlite3"
            store = NewsIntelStore(news_db)
            cid = _insert_hybrid_cluster(
                news_db, title="Hormuz tanker incident", published_epoch=HYBRID_NOW - 120
            )
            gemini_seen: list[list[int]] = []

            def failing_deepseek(
                clusters, *, api_key, recent_stories=None, regime_memory=None, timeout_sec=45
            ):
                return (
                    [],
                    {"prompt_tokens": 11, "candidates_tokens": 0, "thoughts_tokens": 0},
                    "http_503: upstream unavailable",
                )

            def fake_gemini(
                clusters, *, api_key, recent_stories=None, regime_memory=None, timeout_sec=40
            ):
                gemini_seen.append([int(cl["cluster_id"]) for cl in clusters])
                return (
                    [
                        _tier1_item(int(cl["cluster_id"]), relevance="MEDIUM")
                        for cl in clusters
                    ],
                    {"prompt_tokens": 400, "candidates_tokens": 150, "thoughts_tokens": 60},
                    None,
                )

            result = analyze_pending_clusters_hybrid(
                store,
                now_epoch=HYBRID_NOW,
                openrouter_api_key="test-openrouter-key",
                gemini_api_key="test-gemini-key",
                coalesce=False,
                deepseek_call_fn=failing_deepseek,
                gemini_call_fn=fake_gemini,
            )
            self.assertEqual(result["deepseek_calls"], 1)
            self.assertEqual(result["gemini_calls"], 1)
            self.assertEqual(result["escalated"], 0)
            self.assertEqual(result["status"], "OK")
            self.assertEqual(result["analyzed"], 1)
            self.assertEqual(gemini_seen, [[cid]])
            self.assertEqual(_saved_analysis_models(news_db), {cid: ni.GEMINI_MODEL_ID})
            deepseek_budget = store.get_budget_status(
                now_epoch=HYBRID_NOW, model_id=ni.OPENROUTER_TIER1_MODEL_ID
            )
            self.assertEqual(deepseek_budget["calls_today"], 1)
            gemini_budget = store.get_budget_status(
                now_epoch=HYBRID_NOW, model_id=ni.GEMINI_MODEL_ID
            )
            self.assertEqual(gemini_budget["calls_today"], 1)
            self.assertEqual(gemini_budget["prompt_tokens_today"], 400)

    def test_hybrid_gemini_capped_preserves_tier1_deepseek(self) -> None:
        import core.market_intelligence.news_intel as ni

        with tempfile.TemporaryDirectory() as tmp:
            news_db = Path(tmp) / "news_intel.sqlite3"
            store = NewsIntelStore(news_db)
            cid = _insert_hybrid_cluster(
                news_db,
                title="Tehran gold bazaar halts trading",
                published_epoch=HYBRID_NOW - 90,
                max_relevance=0.95,
            )
            # Burn the single allowed Gemini slot for today.
            store.record_api_usage(
                now_epoch=HYBRID_NOW,
                cluster_count=1,
                status="OK",
                model_id=ni.GEMINI_MODEL_ID,
            )
            gemini_seen: list[list[int]] = []

            def fake_deepseek(
                clusters, *, api_key, recent_stories=None, regime_memory=None, timeout_sec=45
            ):
                return (
                    [
                        _tier1_item(int(cl["cluster_id"]), relevance="HIGH")
                        for cl in clusters
                    ],
                    {"prompt_tokens": 90, "candidates_tokens": 30, "thoughts_tokens": 0},
                    None,
                )

            def fake_gemini(
                clusters, *, api_key, recent_stories=None, regime_memory=None, timeout_sec=40
            ):
                gemini_seen.append([int(cl["cluster_id"]) for cl in clusters])
                return [_tier1_item(int(cl["cluster_id"]))], {}, None

            result = analyze_pending_clusters_hybrid(
                store,
                now_epoch=HYBRID_NOW,
                openrouter_api_key="test-openrouter-key",
                gemini_api_key="test-gemini-key",
                daily_call_cap=1,
                coalesce=False,
                deepseek_call_fn=fake_deepseek,
                gemini_call_fn=fake_gemini,
            )
            self.assertEqual(result["gemini_calls"], 0)
            self.assertEqual(result["escalated"], 0)
            self.assertEqual(result["analyzed"], 1)
            self.assertEqual(gemini_seen, [])
            self.assertEqual(
                _saved_analysis_models(news_db),
                {cid: ni.OPENROUTER_TIER1_MODEL_ID},
            )

    def test_hybrid_gemini_daily_budget_keeps_tier1_analyses(self) -> None:
        import core.market_intelligence.news_intel as ni

        with tempfile.TemporaryDirectory() as tmp:
            news_db = Path(tmp) / "news_intel.sqlite3"
            store = NewsIntelStore(news_db)
            cid = _insert_hybrid_cluster(
                news_db,
                title="Tehran gold bazaar halts trading",
                published_epoch=HYBRID_NOW - 90,
                max_relevance=0.95,
            )
            # One premium Hydrogen call already exhausts today's free credit.
            today_epoch = int(
                llm_router.datetime.now(tz=llm_router.timezone.utc).timestamp()
            )
            store.record_api_usage(
                now_epoch=today_epoch,
                cluster_count=1,
                prompt_tokens=800_000,
                candidates_tokens=800_000,
                status="OK",
                model_id=ni.GEMINI_MODEL_ID,
            )
            gemini_seen: list[list[int]] = []

            def fake_tier1(
                clusters, *, api_key, recent_stories=None, regime_memory=None, timeout_sec=45
            ):
                return (
                    [
                        _tier1_item(int(cl["cluster_id"]), relevance="HIGH")
                        for cl in clusters
                    ],
                    {"prompt_tokens": 120, "candidates_tokens": 60, "thoughts_tokens": 20},
                    None,
                )

            def fake_gemini(
                clusters, *, api_key, recent_stories=None, regime_memory=None, timeout_sec=40
            ):
                gemini_seen.append([int(cl["cluster_id"]) for cl in clusters])
                return (
                    [_tier1_item(int(cl["cluster_id"])) for cl in clusters],
                    {},
                    None,
                )

            result = analyze_pending_clusters_hybrid(
                store,
                now_epoch=HYBRID_NOW,
                openrouter_api_key="test-openrouter-key",
                gemini_api_key="test-gemini-key",
                coalesce=False,
                deepseek_call_fn=fake_tier1,
                gemini_call_fn=fake_gemini,
            )
            self.assertFalse(result["gemini_budget"]["budget_available"])
            self.assertGreater(result["gemini_budget"]["spend_today_usd"], 1.15)
            self.assertEqual(gemini_seen, [])
            self.assertEqual(result["gemini_calls"], 0)
            self.assertEqual(result["escalated"], 0)
            self.assertEqual(result["analyzed"], 1)
            self.assertEqual(result["status"], "TIER1_ONLY_GEMINI_BUDGET_REACHED")
            self.assertEqual(
                _saved_analysis_models(news_db),
                {cid: ni.OPENROUTER_TIER1_MODEL_ID},
            )

    def test_hybrid_without_openrouter_key_uses_legacy_gemini_path(self) -> None:
        import core.market_intelligence.news_intel as ni

        with tempfile.TemporaryDirectory() as tmp:
            news_db = Path(tmp) / "news_intel.sqlite3"
            store = NewsIntelStore(news_db)
            cid = _insert_hybrid_cluster(
                news_db, title="FOMC statement preview", published_epoch=HYBRID_NOW - 60
            )

            def fake_gemini(
                clusters, *, api_key, recent_stories=None, regime_memory=None, timeout_sec=40
            ):
                return (
                    [
                        _tier1_item(int(cl["cluster_id"]), relevance="HIGH")
                        for cl in clusters
                    ],
                    {"prompt_tokens": 50, "candidates_tokens": 20, "thoughts_tokens": 0},
                    None,
                )

            result = analyze_pending_clusters_hybrid(
                store,
                now_epoch=HYBRID_NOW,
                openrouter_api_key="",
                gemini_api_key="test-gemini-key",
                coalesce=False,
                gemini_call_fn=fake_gemini,
            )
            self.assertEqual(result["deepseek_calls"], 0)
            self.assertEqual(result["escalated"], 0)
            self.assertEqual(result["gemini_calls"], result["calls"])
            self.assertEqual(result["calls"], 1)
            self.assertEqual(result["analyzed"], 1)
            self.assertEqual(_saved_analysis_models(news_db), {cid: ni.GEMINI_MODEL_ID})

    def test_deepseek_batch_sets_model_id_and_rejects_bad_items(self) -> None:
        import core.market_intelligence.news_intel as ni

        clusters = [
            {
                "cluster_id": 5,
                "domain": "GLOBAL",
                "published_epoch": HYBRID_NOW,
                "canonical_title": "Fed holds rates steady",
                "canonical_body": "body text",
                "source_ids_json": "[]",
                "mention_count": 1,
                "max_relevance": 0.8,
                "is_bazaar_policy": 0,
            }
        ]
        captured: dict = {}

        def fake_openrouter(**kwargs):
            captured.update(kwargs)
            return (
                {
                    "items": [
                        {"cluster_id": 5, "relevance": "HIGH"},
                        {"cluster_id": 6, "relevance": "LOW"},
                    ]
                },
                {"prompt_tokens": 10, "candidates_tokens": 5, "thoughts_tokens": 1},
                None,
            )

        with mock.patch.object(ni, "call_openrouter_json", fake_openrouter):
            items, tokens, err = ni._call_deepseek_news_batch(
                clusters, api_key="test-openrouter-key"
            )
        self.assertIsNone(err)
        self.assertEqual(tokens["prompt_tokens"], 10)
        self.assertEqual([item["cluster_id"] for item in items], [5, 6])
        self.assertTrue(
            all(item["_model_id"] == ni.OPENROUTER_TIER1_MODEL_ID for item in items)
        )
        self.assertEqual(captured["model_id"], ni.OPENROUTER_TIER1_MODEL_ID)
        self.assertEqual(captured["reasoning_effort"], "low")
        self.assertIn("cluster_id", captured["system_prompt"])
        self.assertIn("market_surprise_score", captured["system_prompt"])
        self.assertIn("news_items", captured["user_content"])

        with mock.patch.object(ni, "call_openrouter_json", lambda **_: ({}, {}, None)):
            bad_items, _, bad_err = ni._call_deepseek_news_batch(
                clusters, api_key="test-openrouter-key"
            )
        self.assertEqual(bad_items, [])
        self.assertEqual(bad_err, "missing_items_array")

        def no_transport(**_kwargs):
            raise AssertionError("transport must not run without an api key")

        with mock.patch.object(ni, "call_openrouter_json", no_transport):
            key_items, key_tokens, key_err = ni._call_deepseek_news_batch(
                clusters, api_key=""
            )
        self.assertEqual(key_items, [])
        self.assertEqual(key_tokens, {})
        self.assertEqual(key_err, "missing_api_key")

    def test_dashboard_summary_reports_hybrid_ai_breakdown(self) -> None:
        import core.market_intelligence.news_intel as ni

        with tempfile.TemporaryDirectory() as tmp:
            news_db = Path(tmp) / "news_intel.sqlite3"
            store = NewsIntelStore(news_db)
            store.record_api_usage(
                now_epoch=HYBRID_NOW,
                cluster_count=3,
                prompt_tokens=1000,
                candidates_tokens=400,
                thoughts_tokens=100,
                latency_ms=180,
                status="OK",
                model_id=ni.OPENROUTER_DEEPSEEK_MODEL_ID,
            )
            store.record_api_usage(
                now_epoch=HYBRID_NOW,
                cluster_count=1,
                prompt_tokens=2000,
                candidates_tokens=600,
                thoughts_tokens=300,
                latency_ms=640,
                status="OK",
                model_id=ni.GEMINI_MODEL_ID,
            )
            store.record_api_usage(
                now_epoch=HYBRID_NOW,
                cluster_count=1,
                prompt_tokens=100,
                candidates_tokens=50,
                thoughts_tokens=0,
                status="OK",
                model_id="custom/unpriced-model",
            )
            summary = build_news_dashboard_summary(news_db, as_of_epoch=HYBRID_NOW)
            hybrid = summary["hybrid_ai"]
            self.assertEqual(hybrid["deepseek"]["calls"], 1)
            self.assertEqual(hybrid["deepseek"]["prompt_tokens"], 1000)
            self.assertEqual(hybrid["deepseek"]["candidates_tokens"], 400)
            self.assertEqual(hybrid["deepseek"]["thoughts_tokens"], 100)
            self.assertEqual(hybrid["gemini_hydrogen"]["calls"], 1)
            self.assertEqual(hybrid["gemini_neon"]["calls"], 0)
            self.assertEqual(hybrid["other"]["calls"], 1)
            self.assertEqual(hybrid["other"]["est_cost_usd"], 0.0)
            self.assertEqual(hybrid["roles"]["deepseek"]["calls"], 1)
            expected_total = llm_router.estimate_call_cost_usd(
                ni.OPENROUTER_DEEPSEEK_MODEL_ID,
                prompt_tokens=1000,
                candidates_tokens=400,
                thoughts_tokens=100,
            ) + llm_router.estimate_call_cost_usd(
                ni.GEMINI_MODEL_ID,
                prompt_tokens=2000,
                candidates_tokens=600,
                thoughts_tokens=300,
            )
            self.assertAlmostEqual(
                hybrid["total_est_cost_usd"], round(expected_total, 6), places=6
            )
            self.assertGreater(hybrid["deepseek"]["est_cost_usd"], 0.0)
            self.assertGreater(hybrid["gemini_hydrogen"]["est_cost_usd"], 0.0)
            # The legacy Gemini-only budget block must stay intact.
            self.assertEqual(summary["budget"]["calls_today"], 1)
            self.assertEqual(summary["budget"]["prompt_tokens"], 2000)
            # Phase 3B: tiered totals + Gemini free-credit budget block.
            self.assertIn("gpt_luna", hybrid["roles"])
            self.assertIn("claude_haiku", hybrid["roles"])
            self.assertEqual(hybrid["gpt_luna"]["calls"], 0)
            self.assertEqual(hybrid["claude_haiku"]["calls"], 0)
            gemini_est = llm_router.estimate_call_cost_usd(
                ni.GEMINI_MODEL_ID,
                prompt_tokens=2000,
                candidates_tokens=600,
                thoughts_tokens=300,
            )
            self.assertAlmostEqual(
                hybrid["gemini_total_est_cost_usd"], round(gemini_est, 6), places=6
            )
            self.assertAlmostEqual(
                hybrid["openrouter_total_est_cost_usd"],
                round(expected_total - gemini_est, 6),
                places=6,
            )
            budget_block = hybrid["gemini_budget"]
            self.assertAlmostEqual(budget_block["spend_today_usd"], gemini_est, places=6)
            self.assertAlmostEqual(budget_block["daily_budget_usd"], 1.15, places=6)
            self.assertGreater(budget_block["remaining_usd"], 1.0)
            self.assertTrue(budget_block["budget_available"])
            self.assertAlmostEqual(
                budget_block["monthly_est_usd"],
                round(gemini_est * 30.0, 2),
                places=2,
            )

    def test_deepseek_v41_flash_1214_pricing_and_legacy_role_mapping(self) -> None:
        self.assertEqual(
            llm_router.OPENROUTER_DEEPSEEK_MODEL_ID,
            "deepseek/deepseek-v4.1-flash-1214",
        )
        self.assertEqual(
            llm_router.OPENROUTER_DEEPSEEK_LEGACY_MODEL_ID,
            "deepseek/deepseek-v4.1-flash-1017",
        )
        self.assertAlmostEqual(
            llm_router.estimate_call_cost_usd(
                llm_router.OPENROUTER_DEEPSEEK_MODEL_ID,
                prompt_tokens=1_000_000,
                candidates_tokens=1_000_000,
            ),
            0.18,
            places=6,
        )
        self.assertAlmostEqual(
            llm_router.estimate_call_cost_usd(
                llm_router.OPENROUTER_DEEPSEEK_LEGACY_MODEL_ID,
                prompt_tokens=1_000_000,
                candidates_tokens=1_000_000,
            ),
            0.295,
            places=6,
        )
        self.assertEqual(
            ni.HYBRID_AI_ROLE_BY_MODEL[llm_router.OPENROUTER_DEEPSEEK_MODEL_ID],
            "deepseek",
        )
        self.assertEqual(
            ni.HYBRID_AI_ROLE_BY_MODEL[llm_router.OPENROUTER_DEEPSEEK_LEGACY_MODEL_ID],
            "deepseek",
        )


class NewsIntelPhase0AFiveStageTests(unittest.TestCase):
    """Phase 0A: 5-stage scoring, live tape confirmation & dual-channel matrix."""

    @staticmethod
    def _seed_cluster(
        db_path: Path,
        *,
        domain: str,
        title: str,
        body: str,
        published_epoch: int,
        category: str,
        event_theme: str,
        xau_direction: str,
        iran_fx_direction: str,
        abshodeh_direction: str,
        impact_magnitude: float,
        source_ids: list[str],
        mention_count: int = 1,
        max_reliability: float = 0.60,
        novelty: str = "NEW_CATALYST",
        relevance: str = "HIGH",
        is_bazaar_policy: bool = False,
        escalation_level: str = "ROUTINE_IN_REGIME",
        analyzed_epoch: int | None = None,
    ) -> int:
        """Insert one cluster + analysis directly for full point-in-time control."""

        ts = int(published_epoch)
        analyzed = analyzed_epoch if analyzed_epoch is not None else ts + 60
        with sqlite3.connect(str(db_path)) as conn:
            cur = conn.execute(
                """
                INSERT INTO news_clusters (
                    domain, canonical_title, canonical_body, tokens_json,
                    first_seen_epoch, last_seen_epoch, published_epoch, mention_count,
                    source_ids_json, max_reliability, max_relevance, is_bazaar_policy,
                    needs_analysis, analyzed_epoch, story_key, novelty,
                    canonical_cluster_id
                ) VALUES (?, ?, ?, '[]', ?, ?, ?, ?, ?, ?, 0.8, ?, 0, ?, 'k', ?, NULL)
                """,
                (
                    domain,
                    title,
                    body,
                    ts,
                    ts,
                    ts,
                    int(mention_count),
                    json.dumps(source_ids),
                    float(max_reliability),
                    1 if is_bazaar_policy else 0,
                    analyzed,
                    novelty,
                ),
            )
            cluster_id = int(cur.lastrowid)
            conn.execute(
                """
                INSERT INTO news_analyses (
                    cluster_id, analyzed_epoch, model_id, relevance, category, horizon,
                    xau_direction, iran_fx_direction, abshodeh_direction,
                    impact_magnitude, volatility_risk, confidence,
                    bazaar_status_note_fa, summary_fa, raw_response_json,
                    event_theme, escalation_level
                ) VALUES (?, ?, 'mock', ?, ?, 'INTRADAY', ?, ?, ?, ?, 0.60, 0.72,
                          '', 's', '{}', ?, ?)
                """,
                (
                    cluster_id,
                    analyzed,
                    relevance,
                    category,
                    xau_direction,
                    iran_fx_direction,
                    abshodeh_direction,
                    float(impact_magnitude),
                    event_theme,
                    escalation_level,
                ),
            )
            conn.commit()
        return cluster_id


    def test_action_ladder_classification_and_rhetoric_cap(self) -> None:
        from core.market_intelligence.news_intel import (
            ACTION_LADDER_LEVELS,
            classify_action_ladder,
            compute_five_stage_cluster_scores,
        )

        self.assertEqual(ACTION_LADDER_LEVELS["L1_RHETORIC"]["multiplier"], 0.15)
        self.assertEqual(ACTION_LADDER_LEVELS["L4_KINETIC_CLOSURE"]["multiplier"], 1.00)
        self.assertEqual(
            ACTION_LADDER_LEVELS["L4_KINETIC_CLOSURE"]["half_life_xau_sec"], 43200
        )
        self.assertEqual(
            ACTION_LADDER_LEVELS["L4_KINETIC_CLOSURE"]["half_life_herat_sec"], 86400
        )

        # 1. Rhetoric can never stay L4 even if the LLM insists.
        rhetoric = classify_action_ladder(
            "US warned Iran it could consider military action, analysts say",
            "Officials warned Tehran again; no strike has been executed, only speculation.",
            category="GEOPOLITICS",
            escalation_level="REGIME_SHIFT",
            raw_ladder="L4_KINETIC_CLOSURE",
        )
        self.assertEqual(rhetoric, "L1_RHETORIC")

        # Rhetoric that is explicitly about official talks stays at L2.
        rhetoric_talks = classify_action_ladder(
            "Tehran warned ahead of nuclear talks that it may consider options",
            "Analysts say the delegation arrives in Geneva for negotiations.",
            category="GEOPOLITICS",
            raw_ladder="L4_KINETIC_CLOSURE",
        )
        self.assertEqual(rhetoric_talks, "L2_SIGNAL_TALKS")

        # 2. Confirmed macro data / CBI decree -> L3.
        self.assertEqual(
            classify_action_ladder(
                "US CPI release confirms inflation at 3.2 percent",
                "BLS published the Tier-1 macro data this morning.",
                category="FED_MACRO",
            ),
            "L3_POLICY_ACTION",
        )
        self.assertEqual(
            classify_action_ladder(
                "بانک مرکزی مصوبه جدید نرخ توافقی ارز را ابلاغ کرد",
                "بر اساس بخشنامه بانک مرکزی، حراج سکه از فردا آغاز می‌شود.",
                category="IRAN_FX_POLICY",
                is_bazaar_policy=True,
            ),
            "L3_POLICY_ACTION",
        )

        # 3. Verified kinetic execution / abrupt bazaar closure -> L4.
        self.assertEqual(
            classify_action_ladder(
                "Israeli airstrike hits Tehran missile base",
                "A direct missile strike was confirmed by local officials.",
                category="GEOPOLITICS",
                raw_ladder="L1_RHETORIC",
            ),
            "L4_KINETIC_CLOSURE",
        )
        self.assertEqual(
            classify_action_ladder(
                "تعطیلی بازار طلای تهران و توقف معاملات",
                "اتحادیه طلا اعلام کرد بازار تا اطلاع ثانوی بسته است.",
                category="IRAN_GOLD_BAZAAR",
                is_bazaar_policy=True,
            ),
            "L4_KINETIC_CLOSURE",
        )

        # 4. Ladder-specific half-life decay: L1 30m decays far faster than L4 12h.
        l1_scores = compute_five_stage_cluster_scores(
            title="Gold market commentary update",
            body="",
            domain="GLOBAL",
            category="OTHER",
            action_ladder="L1_RHETORIC",
            xau_direction="BULLISH",
            iran_fx_direction="BULLISH",
            impact_magnitude=1.0,
            source_ids=["rss_reuters", "rss_bloomberg"],
            mention_count=2,
            max_reliability=0.90,
            age_sec=1800,
        )
        l4_scores = compute_five_stage_cluster_scores(
            title="Direct airstrike destroys Tehran military site",
            body="A missile strike was confirmed.",
            domain="GLOBAL",
            category="GEOPOLITICS",
            action_ladder="L4_KINETIC_CLOSURE",
            xau_direction="BULLISH",
            iran_fx_direction="BULLISH",
            impact_magnitude=1.0,
            source_ids=["rss_reuters", "rss_bloomberg"],
            mention_count=2,
            max_reliability=0.90,
            age_sec=1800,
        )
        self.assertEqual(l1_scores["action_ladder"], "L1_RHETORIC")
        self.assertEqual(l4_scores["action_ladder"], "L4_KINETIC_CLOSURE")
        self.assertAlmostEqual(l1_scores["decay_xau"], 0.5, places=3)
        self.assertGreater(l4_scores["decay_xau"], 0.9)
        self.assertGreater(l4_scores["decay_herat"], l4_scores["decay_xau"])
        self.assertLess(l1_scores["xau_effective_score"], 0.05)
        self.assertGreater(l4_scores["xau_effective_score"], 0.30)

    def test_five_stage_rhetoric_rumor_suppression(self) -> None:
        from core.market_intelligence.news_intel import (
            compute_five_stage_cluster_scores,
        )

        fatigued_theme = {
            "event_theme": "US_IRAN_VERBAL_THREATS",
            "n_settled": 9,
            "no_effect_rate": 0.72,
            "market_sensitivity": 0.30,
        }
        scores = compute_five_stage_cluster_scores(
            title="US warned Iran of consequences, analysts say",
            body="No action taken; speculation continues in Tehran.",
            domain="GLOBAL",
            category="GEOPOLITICS",
            event_theme="US_IRAN_VERBAL_THREATS",
            xau_direction="BULLISH",
            iran_fx_direction="BULLISH",
            impact_magnitude=0.85,
            novelty="NEW_CATALYST",
            source_ids=["rss_one_blog"],
            mention_count=1,
            max_reliability=0.60,
            theme_stat=fatigued_theme,
            tape_status="TAPE_PRICED_IN_FLAT",
            age_sec=600,
        )
        self.assertEqual(scores["action_ladder"], "L1_RHETORIC")
        self.assertAlmostEqual(scores["m_ladder"], 0.15, places=4)
        self.assertAlmostEqual(scores["m_novelty_src"], 0.35, places=4)
        self.assertLessEqual(scores["m_theme_30d"], 0.30)
        self.assertGreaterEqual(scores["m_theme_30d"], 0.15)
        self.assertAlmostEqual(scores["m_tape"], 0.20, places=4)
        # Raw 0.85 collapses below 5% of its raw magnitude (practically zero).
        self.assertLess(abs(scores["xau_effective_score"]), 0.05)
        self.assertLess(abs(scores["xau_effective_score"]), 0.85 * 0.05)


    def test_dual_channel_transmission_isolation(self) -> None:
        from core.market_intelligence.news_intel import (
            compute_five_stage_cluster_scores,
        )

        # 1. Iran CBI decree -> Herat only, strict zero on global XAU.
        iran_cbi = compute_five_stage_cluster_scores(
            title="بانک مرکزی مصوبه نرخ توافقی ارز و حراج سکه را ابلاغ کرد",
            body="بخشنامه بانک مرکزی امروز اجرایی شد.",
            domain="IRAN",
            category="IRAN_FX_POLICY",
            event_theme="IRAN_CBI_FX_POLICY",
            action_ladder="L3_POLICY_ACTION",
            xau_direction="BULLISH",
            iran_fx_direction="BULLISH",
            impact_magnitude=0.90,
            source_ids=["rss_cbi"],
            max_reliability=0.90,
        )
        self.assertEqual(iran_cbi["action_ladder"], "L3_POLICY_ACTION")
        self.assertEqual(iran_cbi["w_xau"], 0.0)
        self.assertEqual(iran_cbi["xau_effective_score"], 0.0)
        self.assertEqual(iran_cbi["w_herat"], 1.0)
        self.assertGreater(iran_cbi["herat_effective_score"], 0.4)

        # 2. US CPI release -> pure global macro, zero Herat contamination.
        us_cpi = compute_five_stage_cluster_scores(
            title="US CPI release confirms inflation at 3.1 percent",
            body="BLS published the Tier-1 macro data this morning.",
            domain="GLOBAL",
            category="FED_MACRO",
            event_theme="US_MACRO_DATA",
            action_ladder="L3_POLICY_ACTION",
            xau_direction="BULLISH",
            iran_fx_direction="BULLISH",
            impact_magnitude=0.90,
            source_ids=["rss_fed"],
            max_reliability=0.92,
        )
        self.assertEqual(us_cpi["action_ladder"], "L3_POLICY_ACTION")
        self.assertEqual(us_cpi["w_xau"], 1.0)
        self.assertEqual(us_cpi["w_herat"], 0.0)
        self.assertGreater(us_cpi["xau_effective_score"], 0.3)
        self.assertEqual(us_cpi["herat_effective_score"], 0.0)

        # 3. Direct Middle-East L4 kinetic strike -> compounds on BOTH channels.
        strike = compute_five_stage_cluster_scores(
            title="Israeli airstrike hits Iranian nuclear site",
            body="A direct missile strike was confirmed by officials.",
            domain="GLOBAL",
            category="GEOPOLITICS",
            event_theme="DIRECT_MILITARY_ESCALATION",
            action_ladder="L4_KINETIC_CLOSURE",
            escalation_level="REGIME_SHIFT",
            xau_direction="BULLISH",
            iran_fx_direction="BULLISH",
            impact_magnitude=0.95,
            source_ids=["rss_reuters"],
            max_reliability=0.92,
        )
        self.assertEqual(strike["action_ladder"], "L4_KINETIC_CLOSURE")
        self.assertEqual(strike["w_xau"], 0.75)
        self.assertEqual(strike["w_herat"], 1.0)
        self.assertGreater(strike["xau_effective_score"], 0.3)
        self.assertGreater(strike["herat_effective_score"], 0.4)
        self.assertGreater(
            strike["herat_effective_score"], strike["xau_effective_score"]
        )


    def test_live_tape_confirmation_confirmed_flat_reversed(self) -> None:
        from datetime import datetime, timezone

        from core.market_intelligence.news_intel import (
            compute_five_stage_cluster_scores,
            update_cluster_tape_confirmations,
        )

        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            news_db = tmp_dir / "news_intel.sqlite3"
            ohlcv_db = tmp_dir / "ohlcv.sqlite3"
            NewsIntelStore(news_db)

            # Wednesday 2026-06-10 14:00 UTC: XAU open and Herat (17:30 Tehran) open.
            now_ts = int(datetime(2026, 6, 10, 14, 0, tzinfo=timezone.utc).timestamp())

            bars: list[tuple[str, int, float]] = []
            # Cluster A (IRAN, +15 bps confirming move).
            pub_a = now_ts - 1800
            bars += [
                ("USDT_IRT", pub_a - 300, 1_000_000.0),
                ("USDT_IRT", pub_a + 300, 1_001_500.0),
            ]
            # Cluster B (IRAN, flat inside the 5-15m window).
            pub_b = now_ts - 2700
            bars += [
                ("USDT_IRT", pub_b - 300, 1_000_000.0),
                ("USDT_IRT", pub_b + 300, 1_000_050.0),
            ]
            # Cluster C (IRAN, -15 bps opposite move).
            pub_c = now_ts - 3900
            bars += [
                ("USDT_IRT", pub_c - 300, 1_000_000.0),
                ("USDT_IRT", pub_c + 300, 998_500.0),
            ]
            # Cluster D (GLOBAL XAU, +10.5 bps confirming move).
            pub_d = now_ts - 1800
            bars += [
                ("XAUUSD", pub_d - 300, 3800.0),
                ("XAUUSD", pub_d + 300, 3804.0),
            ]
            # Cluster E (GLOBAL XAU, only a future bar -> must stay pending).
            pub_e = now_ts - 600
            bars.append(("XAUUSD", pub_e - 300, 3800.0))
            # Future bars strictly beyond now_epoch must never be used.
            bars += [
                ("USDT_IRT", now_ts + 300, 1_100_000.0),
                ("XAUUSD", now_ts + 300, 4200.0),
            ]
            _create_mock_ohlcv_db(ohlcv_db, bars)

            def _seed(domain: str, title: str, pub: int, theme: str, cat: str) -> int:
                return self._seed_cluster(
                    news_db,
                    domain=domain,
                    title=title,
                    body="Tape confirmation test cluster.",
                    published_epoch=pub,
                    category=cat,
                    event_theme=theme,
                    xau_direction="BULLISH",
                    iran_fx_direction="BULLISH",
                    abshodeh_direction="BULLISH",
                    impact_magnitude=0.80,
                    source_ids=["rss_cbi" if domain == "IRAN" else "rss_reuters"],
                    max_reliability=0.60,
                )

            cid_conf = _seed("IRAN", "بانک مرکزی نرخ توافقی ارز", pub_a, "IRAN_CBI_FX_POLICY", "IRAN_FX_POLICY")
            cid_flat = _seed("IRAN", "بانک مرکزی حراج سکه", pub_b, "IRAN_CBI_FX_POLICY", "IRAN_FX_POLICY")
            cid_rev = _seed("IRAN", "بخشنامه بانک مرکزی ارز", pub_c, "IRAN_CBI_FX_POLICY", "IRAN_FX_POLICY")
            cid_xau = _seed("GLOBAL", "Fed official confirms CPI path", pub_d, "US_MACRO_DATA", "FED_MACRO")
            cid_fut = _seed("GLOBAL", "US CPI preview data", pub_e, "US_MACRO_DATA", "FED_MACRO")

            stats = update_cluster_tape_confirmations(
                news_db, ohlcv_db_path=ohlcv_db, now_epoch=now_ts
            )
            self.assertEqual(stats["checked"], 5)
            self.assertEqual(stats["confirmed"], 2)
            self.assertEqual(stats["priced_in_flat"], 1)
            self.assertEqual(stats["reversed"], 1)
            self.assertEqual(stats["pending"], 1)

            with sqlite3.connect(news_db) as conn:
                statuses = {
                    int(row[0]): (str(row[1]), row[2])
                    for row in conn.execute(
                        "SELECT cluster_id, market_confirm_status, market_confirm_bps "
                        "FROM news_clusters"
                    ).fetchall()
                }
            self.assertEqual(statuses[cid_conf][0], "TAPE_CONFIRMED")
            self.assertGreaterEqual(float(statuses[cid_conf][1]), 12.0)
            self.assertEqual(statuses[cid_flat][0], "TAPE_PRICED_IN_FLAT")
            self.assertLess(abs(float(statuses[cid_flat][1])), 12.0)
            self.assertEqual(statuses[cid_rev][0], "TAPE_REVERSED")
            self.assertLessEqual(float(statuses[cid_rev][1]), -12.0)
            self.assertEqual(statuses[cid_xau][0], "TAPE_CONFIRMED")
            self.assertGreaterEqual(float(statuses[cid_xau][1]), 10.0)
            self.assertEqual(statuses[cid_fut][0], "TAPE_PENDING")

            # Phase 0A.1: an unverified single-source rumor the tape is reacting to
            # is capped at 0.70 (NOT 1.00) and stays explicitly unverified.
            confirmed_scores = compute_five_stage_cluster_scores(
                title="بانک مرکزی نرخ توافقی ارز",
                body="Tape confirmation test cluster.",
                domain="IRAN",
                category="IRAN_FX_POLICY",
                event_theme="IRAN_CBI_FX_POLICY",
                xau_direction="BULLISH",
                iran_fx_direction="BULLISH",
                impact_magnitude=0.80,
                source_ids=["rss_one_rumor"],
                mention_count=1,
                max_reliability=0.60,
                tape_status="TAPE_CONFIRMED",
            )
            self.assertAlmostEqual(confirmed_scores["m_novelty_src"], 0.70, places=4)
            self.assertFalse(confirmed_scores["is_factually_verified"])
            self.assertTrue(confirmed_scores["rumor_moving_tape"])
            self.assertAlmostEqual(confirmed_scores["m_tape"], 1.20, places=4)


    def test_build_news_pod_snapshot_exposes_five_stage_fields_and_keeps_legacy_keys(
        self,
    ) -> None:
        from datetime import datetime, timezone

        from core.market_intelligence.news_intel import ACTION_LADDER_ORDER

        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            news_db = tmp_dir / "news_intel.sqlite3"
            store = NewsIntelStore(news_db)
            now_ts = int(datetime(2026, 6, 10, 14, 0, tzinfo=timezone.utc).timestamp())
            pub = now_ts - 600

            cid_cpi = self._seed_cluster(
                news_db,
                domain="GLOBAL",
                title="US CPI release confirms inflation at 3.2 percent",
                body="BLS published the Tier-1 macro data this morning.",
                published_epoch=pub,
                category="FED_MACRO",
                event_theme="US_MACRO_DATA",
                xau_direction="BULLISH",
                iran_fx_direction="BULLISH",
                abshodeh_direction="BULLISH",
                impact_magnitude=0.90,
                source_ids=["rss_fed"],
                max_reliability=0.92,
            )
            cid_cbi = self._seed_cluster(
                news_db,
                domain="IRAN",
                title="بانک مرکزی مصوبه نرخ توافقی ارز را ابلاغ کرد",
                body="بخشنامه بانک مرکزی امروز اجرایی شد.",
                published_epoch=pub,
                category="IRAN_FX_POLICY",
                event_theme="IRAN_CBI_FX_POLICY",
                xau_direction="BULLISH",
                iran_fx_direction="BULLISH",
                abshodeh_direction="BULLISH",
                impact_magnitude=0.85,
                source_ids=["rss_cbi"],
                max_reliability=0.88,
            )
            cid_strike = self._seed_cluster(
                news_db,
                domain="GLOBAL",
                title="Israeli airstrike hits Iranian nuclear site",
                body="A direct missile strike was confirmed by officials.",
                published_epoch=pub,
                category="GEOPOLITICS",
                event_theme="DIRECT_MILITARY_ESCALATION",
                xau_direction="BULLISH",
                iran_fx_direction="BULLISH",
                abshodeh_direction="BULLISH",
                impact_magnitude=0.95,
                source_ids=["rss_reuters"],
                max_reliability=0.92,
                escalation_level="REGIME_SHIFT",
            )

            store.record_run(
                now_epoch=now_ts,
                status="OK",
                fetched_count=3,
                kept_count=3,
                new_clusters=3,
                analyzed_count=3,
                settled_count=0,
                source_health=[],
                duration_ms=10,
            )
            snap = build_news_pod_snapshot(news_db, as_of_epoch=now_ts)
            self.assertTrue(snap["available"])
            global_pack = snap["global_macro_news_pod"]
            iran_pack = snap["iran_news_pod"]

            legacy_keys = (
                "status",
                "stale",
                "freshness_sec",
                "shock_band_multiplier",
                "directional_bias",
                "horizon_bps",
                "confidence",
                "active_headline_count",
                "max_volatility_risk",
                "bazaar_closure_alert",
                "top_headlines_fa",
                "summary_fa",
                "high_impact_count",
                "high_top_title_fa",
                "high_xau_bias",
                "high_fx_bias",
                "high_abshodeh_bias",
            )
            phase0a_keys = (
                "effective_score",
                "dominant_ladder",
                "tape_confirmed_count",
                "priced_in_filtered_count",
                "top_catalysts",
            )
            for pack in (global_pack, iran_pack):
                for key in legacy_keys + phase0a_keys:
                    self.assertIn(key, pack)
                self.assertEqual(pack["status"], "OK")
                self.assertIn(pack["dominant_ladder"], ACTION_LADDER_ORDER)
                self.assertIsInstance(pack["tape_confirmed_count"], int)
                self.assertIsInstance(pack["priced_in_filtered_count"], int)
                self.assertIsInstance(pack["top_catalysts"], list)
                self.assertGreaterEqual(len(pack["top_catalysts"]), 1)
                self.assertLessEqual(len(pack["top_catalysts"]), 4)
                for cat in pack["top_catalysts"]:
                    for key in (
                        "cluster_id",
                        "title",
                        "action_ladder",
                        "tape_status",
                        "tape_bps",
                        "effective_score",
                        "age_min",
                        "m_ladder",
                        "m_novelty_src",
                        "m_theme_30d",
                        "m_tape",
                    ):
                        self.assertIn(key, cat)
                self.assertGreaterEqual(pack["active_headline_count"], 1)
                self.assertIsInstance(pack["directional_bias"], float)

            self.assertIn("xau_effective_score", global_pack)
            self.assertIn("herat_effective_score", iran_pack)
            self.assertEqual(
                global_pack["xau_effective_score"], global_pack["effective_score"]
            )
            self.assertEqual(
                iran_pack["herat_effective_score"], iran_pack["effective_score"]
            )
            self.assertGreater(global_pack["xau_effective_score"], 0.0)
            self.assertGreater(iran_pack["herat_effective_score"], 0.0)

            global_ids = [c["cluster_id"] for c in global_pack["top_catalysts"]]
            iran_ids = [c["cluster_id"] for c in iran_pack["top_catalysts"]]
            # Iran domestic CBI never pollutes the global XAU pod.
            self.assertNotIn(cid_cbi, global_ids)
            self.assertIn(cid_cpi, global_ids)
            # GLOBAL Middle-East L4 strike compounds into the Iran pod too.
            self.assertIn(cid_strike, iran_ids)
            self.assertIn(cid_cbi, iran_ids)
            self.assertGreaterEqual(snap["combined_shock_multiplier"], 1.0)

    def test_audit_regressions_speculative_strike_and_sublinear_rumor_cap(self) -> None:
        from datetime import datetime, timezone

        from core.market_intelligence.news_intel import classify_action_ladder

        # Speculative warning mentioning "حمله مستقیم" must NEVER become L4.
        self.assertEqual(
            classify_action_ladder(
                "تحلیلگران هشدار دادند احتمال حمله مستقیم وجود دارد",
                "گمانه‌زنی رسانه‌ها درباره احتمال تنش جدید",
                category="GEOPOLITICS",
                raw_ladder="L4_KINETIC_CLOSURE",
            ),
            "L1_RHETORIC",
        )
        # Confirmed strike STILL cleanly resolves to L4.
        self.assertEqual(
            classify_action_ladder(
                "حمله موشکی مستقیم به پایگاه تایید شد",
                "اصابت موشک به اهداف نظامی انجام شد",
                category="GEOPOLITICS",
                raw_ladder="L4_KINETIC_CLOSURE",
            ),
            "L4_KINETIC_CLOSURE",
        )

        # Ten stacked weak L1 rumors must NOT linearly pile up into a huge shock.
        with tempfile.TemporaryDirectory() as tmp:
            news_db = Path(tmp) / "news_intel.sqlite3"
            store = NewsIntelStore(news_db)
            now_ts = int(datetime(2026, 6, 10, 14, 0, tzinfo=timezone.utc).timestamp())
            for idx in range(10):
                self._seed_cluster(
                    news_db,
                    domain="IRAN",
                    title=f"گمانه‌زنی کانال غیررسمی درباره احتمال نوسان ارز #{idx}",
                    body="تحلیلگران هشدار دادند احتمال نوسان وجود دارد.",
                    published_epoch=now_ts - 600,
                    category="GEOPOLITICS",
                    event_theme="US_IRAN_VERBAL_THREATS",
                    xau_direction="BULLISH",
                    iran_fx_direction="BULLISH",
                    abshodeh_direction="BULLISH",
                    impact_magnitude=0.80,
                    source_ids=[f"tg_rumor_{idx}"],
                    max_reliability=0.60,
                )
            store.record_run(
                now_epoch=now_ts,
                status="OK",
                fetched_count=10,
                kept_count=10,
                new_clusters=10,
                analyzed_count=10,
                settled_count=0,
                source_health=[],
                duration_ms=5,
            )
            snap = build_news_pod_snapshot(news_db, as_of_epoch=now_ts)
            self.assertLess(abs(snap["iran_news_pod"]["herat_effective_score"]), 0.08)
            self.assertEqual(snap["global_macro_news_pod"]["xau_effective_score"], 0.0)


    def test_phase0a1_denial_and_cancellation_guardrails(self) -> None:
        from datetime import datetime, timezone

        from core.market_intelligence.news_intel import (
            classify_action_ladder,
            classify_event_status,
        )

        denial_title = "تعطیلی بازار طلا تکذیب شد"
        denial_body = "اتحادیه طلا شایعه تعطیلی بازار را تکذیب کرد."
        self.assertEqual(classify_event_status(denial_title, denial_body), "DENIED")
        # Guardrail 0 beats kinetic cues, bazaar policy and the LLM raw ladder.
        self.assertEqual(
            classify_action_ladder(
                denial_title,
                denial_body,
                category="IRAN_GOLD_BAZAAR",
                is_bazaar_policy=True,
                raw_ladder="L1_RHETORIC",
            ),
            "L1_RHETORIC",
        )
        self.assertEqual(
            classify_action_ladder(
                denial_title,
                denial_body,
                category="IRAN_GOLD_BAZAAR",
                is_bazaar_policy=True,
                raw_ladder="L4_KINETIC_CLOSURE",
            ),
            "L1_RHETORIC",
        )

        cancel_title = "لغو شد: حمله مستقیم به تاسیسات انجام نمی‌شود"
        self.assertEqual(classify_event_status(cancel_title), "CANCELLED")
        self.assertEqual(
            classify_action_ladder(
                cancel_title,
                "برنامه حمله مستقیم لغو شد.",
                category="GEOPOLITICS",
                raw_ladder="L4_KINETIC_CLOSURE",
            ),
            "L1_RHETORIC",
        )

        with tempfile.TemporaryDirectory() as tmp:
            news_db = Path(tmp) / "news_intel.sqlite3"
            store = NewsIntelStore(news_db)
            now_ts = int(datetime(2026, 6, 10, 14, 0, tzinfo=timezone.utc).timestamp())
            pub = now_ts - 600
            cid = self._seed_cluster(
                news_db,
                domain="IRAN",
                title=denial_title,
                body=denial_body,
                published_epoch=pub,
                category="IRAN_GOLD_BAZAAR",
                event_theme="TEHRAN_GOLD_BAZAAR",
                xau_direction="BULLISH",
                iran_fx_direction="BULLISH",
                abshodeh_direction="BULLISH",
                impact_magnitude=0.90,
                source_ids=["tg_bazaar_rumor"],
                max_reliability=0.60,
                is_bazaar_policy=True,
                escalation_level="REGIME_SHIFT",
            )
            store.record_run(
                now_epoch=now_ts,
                status="OK",
                fetched_count=1,
                kept_count=1,
                new_clusters=1,
                analyzed_count=1,
                settled_count=0,
                source_health=[],
                duration_ms=4,
            )
            snap = build_news_pod_snapshot(news_db, as_of_epoch=now_ts)
            iran_pack = snap["iran_news_pod"]
            self.assertFalse(iran_pack["bazaar_closure_alert"])
            self.assertFalse(snap["global_macro_news_pod"]["bazaar_closure_alert"])
            self.assertEqual(iran_pack["high_impact_count"], 0)
            self.assertEqual(iran_pack["high_fx_bias"], 0.0)
            self.assertLess(abs(iran_pack["herat_effective_score"]), 0.05)
            catalysts = {int(c["cluster_id"]): c for c in iran_pack["top_catalysts"]}
            self.assertIn(cid, catalysts)
            self.assertEqual(catalysts[cid]["event_status"], "DENIED")
            self.assertEqual(catalysts[cid]["action_ladder"], "L1_RHETORIC")
            self.assertGreaterEqual(iran_pack["event_status_counts"].get("DENIED", 0), 1)

    def test_phase0a1_single_source_repeated_mentions_stays_capped(self) -> None:
        from core.market_intelligence.news_intel import (
            compute_novelty_source_multiplier,
            is_cluster_factually_verified,
        )

        # Repeated mentions from the SAME single source are never corroboration.
        single = compute_novelty_source_multiplier(
            novelty="NEW_CATALYST",
            source_ids=["tg_single_rumor"],
            mention_count=3,
            max_reliability=0.65,
        )
        self.assertAlmostEqual(single, 0.35, places=4)
        self.assertFalse(
            is_cluster_factually_verified(
                source_ids=["tg_single_rumor"],
                max_reliability=0.65,
            )
        )
        # TAPE_CONFIRMED lifts an unverified single-source rumor only to 0.70.
        rumor_tape = compute_novelty_source_multiplier(
            novelty="NEW_CATALYST",
            source_ids=["tg_single_rumor"],
            mention_count=3,
            max_reliability=0.65,
            tape_status="TAPE_CONFIRMED",
        )
        self.assertAlmostEqual(rumor_tape, 0.70, places=4)
        self.assertFalse(
            is_cluster_factually_verified(
                source_ids=["tg_single_rumor"],
                max_reliability=0.65,
            )
        )
        # Two genuinely independent sources fully corroborate the story.
        multi = compute_novelty_source_multiplier(
            novelty="NEW_CATALYST",
            source_ids=["tg_a", "rss_b"],
            mention_count=1,
            max_reliability=0.60,
        )
        self.assertAlmostEqual(multi, 1.00, places=4)
        self.assertTrue(
            is_cluster_factually_verified(
                source_ids=["tg_a", "rss_b"],
                max_reliability=0.60,
            )
        )


    def test_phase0a1_neutral_direction_big_move_not_labeled_flat(self) -> None:
        from datetime import datetime, timezone

        from core.market_intelligence.news_intel import (
            TAPE_STATUS_VALUES,
            update_cluster_tape_confirmations,
        )

        self.assertIn("TAPE_MOVED_NEUTRAL_DIR", TAPE_STATUS_VALUES)
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            news_db = tmp_dir / "news_intel.sqlite3"
            ohlcv_db = tmp_dir / "ohlcv.sqlite3"
            store = NewsIntelStore(news_db)
            now_ts = int(datetime(2026, 6, 10, 14, 0, tzinfo=timezone.utc).timestamp())
            pub = now_ts - 900
            _create_mock_ohlcv_db(
                ohlcv_db,
                [
                    ("USDT_IRT", pub - 300, 1_000_000.0),
                    ("USDT_IRT", pub + 300, 1_002_000.0),  # +20 bps above deadband
                ],
            )
            cid = self._seed_cluster(
                news_db,
                domain="IRAN",
                title="گزارش تازه از وضعیت بازار ارز هرات",
                body="منابع محلی از تغییر شرایط بازار خبر دادند.",
                published_epoch=pub,
                category="IRAN_FX_POLICY",
                event_theme="IRAN_CBI_FX_POLICY",
                xau_direction="NEUTRAL",
                iran_fx_direction="NEUTRAL",
                abshodeh_direction="NEUTRAL",
                impact_magnitude=0.70,
                source_ids=["tg_herat_desk", "rss_herat_news"],
                max_reliability=0.80,
            )
            stats = update_cluster_tape_confirmations(
                news_db, ohlcv_db_path=ohlcv_db, now_epoch=now_ts
            )
            self.assertIn("neutral_moved", stats)
            self.assertEqual(stats["neutral_moved"], 1)
            self.assertEqual(stats["priced_in_flat"], 0)

            with sqlite3.connect(news_db) as conn:
                row = conn.execute(
                    "SELECT market_confirm_status, market_confirm_bps FROM news_clusters "
                    "WHERE cluster_id = ?",
                    (cid,),
                ).fetchone()
                obs = conn.execute(
                    "SELECT tape_status FROM news_tape_observations "
                    "WHERE cluster_id = ? AND channel = 'HERAT'",
                    (cid,),
                ).fetchall()
            self.assertEqual(row[0], "TAPE_MOVED_NEUTRAL_DIR")
            self.assertGreaterEqual(float(row[1]), 12.0)
            self.assertEqual([str(o[0]) for o in obs], ["TAPE_MOVED_NEUTRAL_DIR"])

            store.record_run(
                now_epoch=now_ts,
                status="OK",
                fetched_count=1,
                kept_count=1,
                new_clusters=1,
                analyzed_count=1,
                settled_count=0,
                source_health=[],
                duration_ms=3,
            )
            snap = build_news_pod_snapshot(news_db, as_of_epoch=now_ts)
            iran_pack = snap["iran_news_pod"]
            self.assertGreaterEqual(iran_pack["neutral_moved_count"], 1)
            catalysts = {int(c["cluster_id"]): c for c in iran_pack["top_catalysts"]}
            self.assertEqual(catalysts[cid]["tape_status"], "TAPE_MOVED_NEUTRAL_DIR")


    def test_phase0a1_per_channel_timestamped_tape_causal_replay(self) -> None:
        from datetime import datetime, timezone

        from core.market_intelligence.news_intel import (
            update_cluster_tape_confirmations,
        )

        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            news_db = tmp_dir / "news_intel.sqlite3"
            ohlcv_db = tmp_dir / "ohlcv.sqlite3"
            store = NewsIntelStore(news_db)
            # Saturday 2026-06-13 12:00 UTC: XAU closed, USDT_IRT open 24/7.
            now_ts = int(datetime(2026, 6, 13, 12, 0, tzinfo=timezone.utc).timestamp())
            pub = now_ts - 900
            _create_mock_ohlcv_db(
                ohlcv_db,
                [
                    ("USDT_IRT", pub - 300, 1_000_000.0),
                    ("USDT_IRT", pub + 300, 1_002_500.0),  # +25 bps jump
                ],
            )
            cid = self._seed_cluster(
                news_db,
                domain="GLOBAL",
                title="Israeli airstrike hits Iranian nuclear site",
                body="A direct missile strike was confirmed by officials.",
                published_epoch=pub,
                category="GEOPOLITICS",
                event_theme="DIRECT_MILITARY_ESCALATION",
                xau_direction="BULLISH",
                iran_fx_direction="BULLISH",
                abshodeh_direction="BULLISH",
                impact_magnitude=0.95,
                source_ids=["rss_reuters"],
                max_reliability=0.92,
                escalation_level="REGIME_SHIFT",
            )
            stats = update_cluster_tape_confirmations(
                news_db, ohlcv_db_path=ohlcv_db, now_epoch=now_ts
            )
            self.assertEqual(stats["checked"], 1)

            with sqlite3.connect(news_db) as conn:
                obs = {
                    (int(r[0]), str(r[1])): (str(r[2]), r[3], int(r[4]))
                    for r in conn.execute(
                        "SELECT cluster_id, channel, tape_status, return_bps, "
                        "checked_epoch FROM news_tape_observations"
                    ).fetchall()
                }
                legacy = conn.execute(
                    "SELECT market_confirm_status FROM news_clusters WHERE cluster_id = ?",
                    (cid,),
                ).fetchone()[0]
            # Both channels are stored independently, never overwriting each other.
            self.assertEqual(obs[(cid, "XAU")][0], "TAPE_PENDING_CLOSED")
            self.assertEqual(obs[(cid, "HERAT")][0], "TAPE_CONFIRMED")
            self.assertGreaterEqual(float(obs[(cid, "HERAT")][1]), 12.0)
            self.assertEqual(obs[(cid, "HERAT")][2], now_ts)
            # Legacy primary-channel column keeps backward compatibility.
            self.assertEqual(legacy, "TAPE_PENDING_CLOSED")

            store.record_run(
                now_epoch=pub + 60,
                status="OK",
                fetched_count=1,
                kept_count=1,
                new_clusters=1,
                analyzed_count=1,
                settled_count=0,
                source_health=[],
                duration_ms=3,
            )

            def _catalyst(pack: dict, cluster_id: int) -> dict:
                for item in pack["top_catalysts"]:
                    if int(item["cluster_id"]) == cluster_id:
                        return item
                self.fail(f"cluster {cluster_id} missing from top_catalysts")

            # Minute 2 replay (before minute-15 observation): BOTH channels must
            # see empty tape_status — zero future leakage from news_clusters!
            early = build_news_pod_snapshot(news_db, as_of_epoch=pub + 120)
            early_herat = _catalyst(early["iran_news_pod"], cid)
            early_xau = _catalyst(early["global_macro_news_pod"], cid)
            self.assertEqual(early_herat["tape_status"], "")
            self.assertEqual(early_xau["tape_status"], "")
            self.assertEqual(early["iran_news_pod"]["tape_confirmed_count"], 0)
            self.assertEqual(early["global_macro_news_pod"]["tape_confirmed_count"], 0)

            # Minute 16 replay: per-channel causal statuses & multipliers visible.
            late = build_news_pod_snapshot(news_db, as_of_epoch=pub + 960)
            late_herat = _catalyst(late["iran_news_pod"], cid)
            late_xau = _catalyst(late["global_macro_news_pod"], cid)
            self.assertEqual(late_herat["tape_status"], "TAPE_CONFIRMED")
            self.assertGreaterEqual(float(late_herat["tape_bps"]), 12.0)
            self.assertAlmostEqual(float(late_herat["m_tape"]), 1.20, places=4)
            self.assertEqual(late_xau["tape_status"], "TAPE_PENDING_CLOSED")
            self.assertAlmostEqual(float(late_xau["m_tape"]), 0.75, places=4)
            self.assertGreaterEqual(late["iran_news_pod"]["tape_confirmed_count"], 1)

            # Repeat call with unchanged tape state MUST NOT create bloat rows.
            update_cluster_tape_confirmations(
                news_db, ohlcv_db_path=ohlcv_db, now_epoch=now_ts + 180
            )
            with sqlite3.connect(news_db) as conn:
                row_count = int(
                    conn.execute(
                        "SELECT COUNT(*) FROM news_tape_observations WHERE cluster_id = ?",
                        (cid,),
                    ).fetchone()[0]
                )
            self.assertEqual(row_count, 2)

    def test_phase0a1_audit_regressions_per_channel_novelty_prompt_and_tg_preserve(self) -> None:
        from datetime import datetime, timezone

        from core.market_intelligence.news_intel import (
            _build_news_batch_prompt_payload,
            compute_five_stage_cluster_scores,
            update_cluster_tape_confirmations,
        )

        # 1. Prompt must not contain literal escaped "\n" sequences.
        sys_prompt, _ = _build_news_batch_prompt_payload([])
        self.assertNotIn("\\n", sys_prompt)
        self.assertIn("Event Status Rules", sys_prompt)

        # 2. Single-source Middle-East cluster with different per-channel tape
        #    verdicts must compute m_novelty_src independently per channel.
        sc = compute_five_stage_cluster_scores(
            title="Direct missile strike hits regional oil terminal",
            body="Direct missile strike confirmed by local witnesses.",
            domain="GLOBAL",
            category="GEOPOLITICS",
            event_theme="DIRECT_MILITARY_ESCALATION",
            escalation_level="REGIME_SHIFT",
            action_ladder="L4_KINETIC_CLOSURE",
            xau_direction="BULLISH",
            iran_fx_direction="BULLISH",
            abshodeh_direction="BULLISH",
            impact_magnitude=0.90,
            novelty="NEW_CATALYST",
            source_ids=["tg_single_unverified"],
            mention_count=2,
            max_reliability=0.60,
            xau_tape_status="TAPE_PENDING_CLOSED",
            herat_tape_status="TAPE_CONFIRMED",
        )
        self.assertAlmostEqual(sc["m_novelty_src_xau"], 0.35, places=4)
        self.assertAlmostEqual(sc["m_novelty_src_herat"], 0.70, places=4)
        self.assertAlmostEqual(sc["m_tape_xau"], 0.75, places=4)
        self.assertAlmostEqual(sc["m_tape_herat"], 1.20, places=4)
        self.assertFalse(sc["is_factually_verified"])
        self.assertTrue(sc["rumor_moving_tape"])
        self.assertGreater(sc["herat_effective_score"], sc["xau_effective_score"])

        # 3. Updating tape observations must preserve Telegram publisher states
        #    on news_clusters.market_confirm_status while still logging per-channel obs.
        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            news_db = tmp_dir / "news_intel.sqlite3"
            ohlcv_db = tmp_dir / "ohlcv.sqlite3"
            NewsIntelStore(news_db)
            now_ts = int(datetime(2026, 6, 10, 14, 0, tzinfo=timezone.utc).timestamp())
            pub = now_ts - 900
            _create_mock_ohlcv_db(
                ohlcv_db,
                [
                    ("USDT_IRT", pub - 300, 1_000_000.0),
                    ("USDT_IRT", pub + 300, 1_002_000.0),
                ],
            )
            cid = self._seed_cluster(
                news_db,
                domain="IRAN",
                title="مصوبه جدید بانک مرکزی درباره بازار ارز ابلاغ شد",
                body="بخشنامه رسمی بانک مرکزی اجرایی شد.",
                published_epoch=pub,
                category="IRAN_FX_POLICY",
                event_theme="IRAN_CBI_FX_POLICY",
                xau_direction="NEUTRAL",
                iran_fx_direction="BULLISH",
                abshodeh_direction="BULLISH",
                impact_magnitude=0.80,
                source_ids=["rss_cbi"],
                max_reliability=0.90,
            )
            with sqlite3.connect(news_db) as conn:
                conn.execute(
                    "UPDATE news_clusters SET market_confirm_status = 'CONFIRMED_BY_MARKET' "
                    "WHERE cluster_id = ?",
                    (cid,),
                )
            update_cluster_tape_confirmations(
                news_db, ohlcv_db_path=ohlcv_db, now_epoch=now_ts
            )
            with sqlite3.connect(news_db) as conn:
                legacy_st = conn.execute(
                    "SELECT market_confirm_status FROM news_clusters WHERE cluster_id = ?",
                    (cid,),
                ).fetchone()[0]
                obs_st = conn.execute(
                    "SELECT tape_status FROM news_tape_observations "
                    "WHERE cluster_id = ? AND channel = 'HERAT'",
                    (cid,),
                ).fetchone()[0]
            self.assertEqual(legacy_st, "CONFIRMED_BY_MARKET")
            self.assertEqual(obs_st, "TAPE_CONFIRMED")

    def test_phase0a2_dual_usdt_irt_and_herat_direct_tape_divergence(self) -> None:
        from datetime import datetime, timezone

        from core.market_intelligence.news_intel import (
            _evaluate_channel_tape,
            _open_readonly_sqlite,
            update_cluster_tape_confirmations,
        )

        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            news_db = tmp_dir / "news_intel.sqlite3"
            ohlcv_db = tmp_dir / "ohlcv.sqlite3"
            NewsIntelStore(news_db)
            # Wednesday 2026-06-10 14:00 UTC: XAU open, Herat open (17:30 Tehran).
            now_ts = int(datetime(2026, 6, 10, 14, 0, tzinfo=timezone.utc).timestamp())
            pub = now_ts - 900
            _create_mock_ohlcv_db(
                ohlcv_db,
                [
                    ("USDT_IRT", pub - 300, 1_000_000.0),
                    ("USDT_IRT", pub + 300, 1_001_500.0),  # +15 bps fake-out
                    ("HERAT_PAPER_TOMORROW", pub - 300, 92_000.0),
                    # The REAL Herat paper tape never moved: USDT diverged.
                    ("HERAT_PAPER_TOMORROW", pub + 300, 92_000.0),
                ],
            )
            cid = self._seed_cluster(
                news_db,
                domain="IRAN",
                title="مصوبه جدید بانک مرکزی درباره بازار ارز",
                body="بخشنامه رسمی بانک مرکزی اجرایی شد.",
                published_epoch=pub,
                category="IRAN_FX_POLICY",
                event_theme="IRAN_CBI_FX_POLICY",
                xau_direction="NEUTRAL",
                iran_fx_direction="BULLISH",
                abshodeh_direction="BULLISH",
                impact_magnitude=0.80,
                source_ids=["rss_cbi"],
                max_reliability=0.90,
            )
            conn = _open_readonly_sqlite(ohlcv_db)
            try:
                result = _evaluate_channel_tape(
                    conn,
                    channel="HERAT",
                    published_epoch=pub,
                    now_ts=now_ts,
                    predicted_sign=1.0,
                )
            finally:
                conn.close()
            self.assertEqual(result["tape_status"], "TAPE_CONFIRMED")
            self.assertEqual(result["herat_direct_tape_status"], "TAPE_PRICED_IN_FLAT")
            self.assertAlmostEqual(float(result["herat_direct_return_bps"]), 0.0, places=6)
            self.assertTrue(result["usdt_herat_diverged"])

            stats = update_cluster_tape_confirmations(
                news_db, ohlcv_db_path=ohlcv_db, now_epoch=now_ts
            )
            self.assertEqual(stats["checked"], 1)
            with sqlite3.connect(news_db) as tape_conn:
                obs = {
                    (int(row[0]), str(row[1])): (str(row[2]), str(row[3]), row[4])
                    for row in tape_conn.execute(
                        "SELECT cluster_id, channel, tape_status, symbol, return_bps "
                        "FROM news_tape_observations"
                    ).fetchall()
                }
            # Both the USDT_IRT proxy (HERAT) and the direct paper tape are kept.
            self.assertEqual(obs[(cid, "HERAT")][0], "TAPE_CONFIRMED")
            self.assertEqual(obs[(cid, "HERAT_DIRECT")][0], "TAPE_PRICED_IN_FLAT")
            self.assertEqual(obs[(cid, "HERAT_DIRECT")][1], "HERAT_PAPER_TOMORROW")

            # A second identical pass is deduplicated (no observation bloat).
            update_cluster_tape_confirmations(
                news_db, ohlcv_db_path=ohlcv_db, now_epoch=now_ts + 180
            )
            with sqlite3.connect(news_db) as tape_conn:
                count = int(
                    tape_conn.execute(
                        "SELECT COUNT(*) FROM news_tape_observations "
                        "WHERE cluster_id = ?",
                        (cid,),
                    ).fetchone()[0]
                )
            self.assertEqual(count, 2)


if __name__ == "__main__":
    unittest.main()
