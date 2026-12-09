"""Unit tests for Phase-4 Continuous News Intelligence & Dual News Pods."""

from __future__ import annotations

import json
from pathlib import Path
import sqlite3
import tempfile
import unittest

from core.market_intelligence.news_intel import (
    CALENDAR_SOURCE,
    NewsIntelStore,
    NewsSourceSpec,
    RawNewsCandidate,
    analyze_pending_clusters_with_gemini,
    build_news_dashboard_summary,
    build_news_pod_snapshot,
    parse_rss_xml,
    parse_telegram_public_html,
    score_relevance_and_filter,
    settle_news_market_impacts,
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
            self.assertGreater(snap_ok["horizon_bps"]["240m"], 27.5)
            self.assertLessEqual(snap_ok["horizon_bps"]["240m"], 28.0)

            # Event-driven re-trigger on a newer HIGH news after 15m uses thinkingLevel="high"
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
            due, reason, thk = should_run_xau_strategist(news_db, now_epoch=t0 + 1100)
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


if __name__ == "__main__":
    unittest.main()
