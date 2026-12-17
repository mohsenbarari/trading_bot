"""Pure-stdlib tests for V3.1 Phase 5 Unified VIP Telegram Intelligence Desk."""

from __future__ import annotations

import ast
from datetime import datetime, timedelta, timezone
import json
import math
from pathlib import Path
import sqlite3
import subprocess
import tempfile
import unittest

from core.market_intelligence import macro_calendar_engine as mce
from core.market_intelligence import news_intel as ni
from core.market_intelligence import news_telegram_publisher as ntp
from core.market_intelligence import vip_telegram_publisher as vtp

REPO_ROOT = Path(__file__).resolve().parents[1]
MODULE_PATH = (
    REPO_ROOT / "core" / "market_intelligence" / "vip_telegram_publisher.py"
)
DAEMON_SCRIPT = REPO_ROOT / "scripts" / "run_news_intel_daemon.py"
TEHRAN_TZ = timezone(timedelta(hours=3, minutes=30))

# V3.3 migration: the legacy ``pod_orchestrator.eval_ledger`` module was
# retired.  Tests seed the eval ledger with a local, minimal SQLite schema
# instead of importing any legacy forecasting module.
ABSHODEH_SERIES = "ABSHODEH_PAPER_TOMORROW"
XAU_SERIES = "XAUUSD"
EVAL_LEDGER_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS eval_branch_predictions (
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
CREATE TABLE IF NOT EXISTS eval_branch_scores (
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


def _tehran(year: int, month: int, day: int, hour: int, minute: int = 0) -> int:
    return int(
        datetime(year, month, day, hour, minute, tzinfo=TEHRAN_TZ).timestamp()
    )


def _seed_news_db(path: Path, clusters: list[dict]) -> None:
    ni.NewsIntelStore(path)
    conn = sqlite3.connect(str(path))
    try:
        for c in clusters:
            cid = int(c["cluster_id"])
            conn.execute(
                """
                INSERT OR REPLACE INTO news_clusters (
                    cluster_id, domain, canonical_title, canonical_body,
                    tokens_json, first_seen_epoch, last_seen_epoch, published_epoch,
                    mention_count, source_ids_json, max_reliability, max_relevance,
                    is_bazaar_policy, needs_analysis, analyzed_epoch,
                    telegram_sent_epoch, telegram_message_id, story_key, novelty,
                    canonical_cluster_id, market_confirm_status, market_confirm_bps
                ) VALUES (?, ?, ?, ?, '[]', ?, ?, ?, ?, ?, ?, 'HIGH', ?, 0, ?, ?, ?, ?, ?, NULL, ?, ?)
                """,
                (
                    cid,
                    str(c.get("domain") or "GLOBAL"),
                    str(c.get("title") or "Headline"),
                    str(c.get("body") or "Body"),
                    int(c["published_epoch"]),
                    int(c["published_epoch"]),
                    int(c["published_epoch"]),
                    int(c.get("mention_count", 2)),
                    json.dumps(list(c.get("sources") or ["rss_reuters", "rss_bloomberg"])),
                    float(c.get("max_reliability", 0.90)),
                    int(c.get("is_bazaar_policy", 0)),
                    int(c["published_epoch"]),
                    c.get("telegram_sent_epoch"),
                    c.get("telegram_message_id"),
                    str(c.get("story_key") or f"story_{cid}"),
                    str(c.get("novelty") or "NEW_CATALYST"),
                    str(c.get("market_confirm_status") or ""),
                    c.get("market_confirm_bps"),
                ),
            )
            conn.execute(
                """
                INSERT OR REPLACE INTO news_analyses (
                    cluster_id, analyzed_epoch, model_id, relevance, category,
                    horizon, xau_direction, iran_fx_direction, abshodeh_direction,
                    impact_magnitude, volatility_risk, confidence,
                    bazaar_status_note_fa, summary_fa, raw_response_json,
                    prob_up, prob_down, prob_range, headline_fa,
                    news_detail_fa, why_important_fa, gemini_analysis_fa,
                    telegram_worthy, event_theme, escalation_level,
                    market_surprise_score, effective_impact, action_ladder,
                    xau_effective_score, herat_effective_score, event_status
                ) VALUES (
                    ?, ?, 'models/gemini-4-hydrogen', ?, ?, '60m',
                    'BULLISH', 'BULLISH', 'BULLISH', 0.85, 0.70, 0.85,
                    'عادی', ?, '{}', 0.65, 0.15, 0.20, ?,
                    ?, 'مهم', ?, 1, 'FED_POLICY', 'REGIME_SHIFT',
                    0.80, 0.85, ?, 0.60, 0.50, ?
                )
                """,
                (
                    cid,
                    int(c["published_epoch"]),
                    str(c.get("relevance") or "HIGH"),
                    str(c.get("category") or "FED_MACRO"),
                    str(c.get("summary_fa") or "خلاصه تحلیلی"),
                    str(c.get("headline_fa") or c.get("title") or "تیتر"),
                    str(c.get("summary_fa") or "شرح"),
                    str(c.get("summary_fa") or "تحلیل"),
                    str(c.get("action_ladder") or "L3_POLICY_ACTION"),
                    str(c.get("event_status") or "OCCURRED"),
                ),
            )
        conn.commit()
    finally:
        conn.close()


def _seed_calendar_db(path: Path, events: list[dict], *, observed: int) -> None:
    with mce.MacroCalendarStore(path) as store:
        store.upsert_events(events, observed_epoch=observed)


def _seed_ohlcv(path: Path, bars: list[tuple[str, int, float]]) -> None:
    conn = sqlite3.connect(str(path))
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS rollup_bars (
            timeframe TEXT NOT NULL,
            series_code TEXT NOT NULL,
            bar_epoch INTEGER NOT NULL,
            open REAL, high REAL, low REAL, close REAL,
            tick_count INTEGER DEFAULT 10,
            PRIMARY KEY (timeframe, series_code, bar_epoch)
        )
        """
    )
    conn.executemany(
        "INSERT OR REPLACE INTO rollup_bars "
        "(timeframe, series_code, bar_epoch, open, high, low, close) "
        "VALUES ('5m', ?, ?, ?, ?, ?, ?)",
        [(s, int(close_ep) - 300, float(c), float(c), float(c), float(c)) for s, close_ep, c in bars],
    )
    conn.commit()
    conn.close()


def _seed_eval_ledger(path: Path, *, now_epoch: int, rows: list[dict]) -> None:
    schema_conn = sqlite3.connect(str(path))
    try:
        schema_conn.executescript(EVAL_LEDGER_SCHEMA_SQL)
        schema_conn.commit()
    finally:
        schema_conn.close()
    conn = sqlite3.connect(str(path))
    try:
        for idx, r in enumerate(rows):
            tick = int(r.get("tick_epoch", now_epoch - (idx + 1) * 3600))
            h = str(r.get("horizon", "60m"))
            day = str(r.get("tehran_date", f"2026-12-{10 + (idx % 5):02d}"))
            bid = str(r.get("branch_id", "brain_final_4b"))
            p50 = float(r.get("p50_bps", 20.0))
            actual = float(r.get("actual_bps", 25.0))
            dec = str(r.get("decision_state", "CALL_UP"))
            cov = float(r.get("covered_80", 1.0))
            err = actual - p50
            conn.execute(
                "INSERT OR REPLACE INTO eval_branch_predictions "
                "(tick_epoch, horizon, branch_id, desk_group, native_asset, "
                "available, decision_state, abstain_reason, p10_bps, p50_bps, p90_bps) "
                "VALUES (?, ?, ?, 'BRAIN', ?, 1, ?, ?, ?, ?, ?)",
                (tick, h, bid, ABSHODEH_SERIES, dec, str(r.get("abstain_reason") or ""), p50 - 20.0, p50, p50 + 20.0),
            )
            conn.execute(
                "INSERT OR REPLACE INTO eval_branch_scores "
                "(tick_epoch, horizon, branch_id, desk_group, native_asset, "
                "tehran_date, settled_epoch, native_actual_bps, native_err_bps, "
                "native_winkler_80_bps, native_in_band_80, native_event_brier) "
                "VALUES (?, ?, ?, 'BRAIN', ?, ?, ?, ?, ?, 40.0, ?, 0.15)",
                (tick, h, bid, ABSHODEH_SERIES, day, tick + 3600, actual, err, int(cov)),
            )
            # Also seed unchanged_zero_dist baseline
            conn.execute(
                "INSERT OR REPLACE INTO eval_branch_predictions "
                "(tick_epoch, horizon, branch_id, desk_group, native_asset, "
                "available, decision_state, p10_bps, p50_bps, p90_bps) "
                "VALUES (?, ?, 'unchanged_zero_dist', 'BRAIN', ?, 1, 'CALL_RANGE', -25.0, 0.0, 25.0)",
                (tick, h, ABSHODEH_SERIES),
            )
            conn.execute(
                "INSERT OR REPLACE INTO eval_branch_scores "
                "(tick_epoch, horizon, branch_id, desk_group, native_asset, "
                "tehran_date, settled_epoch, native_actual_bps, native_err_bps, "
                "native_winkler_80_bps, native_in_band_80, native_event_brier) "
                "VALUES (?, ?, 'unchanged_zero_dist', 'BRAIN', ?, ?, ?, ?, ?, 60.0, 1, 0.30)",
                (tick, h, ABSHODEH_SERIES, day, tick + 3600, actual, actual),
            )
        conn.commit()
    finally:
        conn.close()


class PureStdlibAndSafetyTests(unittest.TestCase):
    def test_pure_stdlib_import_and_no_forbidden_deps(self) -> None:
        proc = subprocess.run(
            [
                "/usr/bin/python3",
                "-c",
                "import core.market_intelligence.vip_telegram_publisher; print('STDLIB_OK')",
            ],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("STDLIB_OK", proc.stdout)

        tree = ast.parse(MODULE_PATH.read_text(encoding="utf-8"))
        forbidden = {"numpy", "pandas", "scipy", "lightgbm", "requests", "httpx", "bus"}
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for a in node.names:
                    self.assertNotIn(a.name.split(".")[0], forbidden)
            elif isinstance(node, ast.ImportFrom) and node.module:
                self.assertNotIn(node.module.split(".")[0], forbidden)
                self.assertNotEqual(node.module.split(".")[-1], "bus")

    def test_default_safe_dry_run_makes_zero_http_calls_and_never_blocks_future_live(
        self,
    ) -> None:
        now_ts = _tehran(2026, 12, 14, 8, 30)  # Monday 08:30 Tehran
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            news_db = root / "news.sqlite3"
            cal_db = root / "cal.sqlite3"
            env_file = root / ".env"
            env_file.write_text(
                "NEWS_TG_BOT_TOKEN=123456:SECRET_TOKEN_XYZ\nNEWS_TG_CHANNEL_ID=-100999\n",
                encoding="utf-8",
            )
            _seed_news_db(news_db, [])
            _seed_calendar_db(
                cal_db,
                [
                    {
                        "country": "US",
                        "title_en": "US CPI YoY",
                        "archetype": "US_CPI",
                        "importance": "RED_TIER1",
                        "event_epoch": now_ts + 2 * 86_400,
                        "source": "tradingview",
                        "timezone": "America/New_York",
                        "is_exact_time": True,
                        "forecast": 2.9,
                        "previous": 3.0,
                        "unit": "%",
                    }
                ],
                observed=now_ts,
            )
            sent_calls: list[tuple] = []

            def _explode(*args, **kwargs):
                sent_calls.append(args)
                raise AssertionError("Must NEVER send when VIP_TG_LIVE_ENABLED is off")

            res = vtp.run_vip_telegram_cycle(
                news_db_path=news_db,
                macro_calendar_db_path=cal_db,
                macro_calendar_json_path=root / "missing_cal.json",
                eval_ledger_db_path=root / "missing_eval.sqlite3",
                ohlcv_db_path=root / "missing_ohlcv.sqlite3",
                master_brain_4a_json_path=root / "m4a.json",
                master_brain_4b_json_path=root / "m4b.json",
                desk_xau_json_path=root / "dx.json",
                desk_herat_json_path=root / "dh.json",
                desk_bubble_json_path=root / "db.json",
                latest_json_path=root / "vip_latest.json",
                env_path=env_file,
                now_epoch=now_ts,
                send_fn=_explode,
            )
            self.assertTrue(res["dry_run"])
            self.assertEqual(res["status"], "DRY_RUN")
            self.assertEqual(res["mode_reason"], "DEFAULT_SAFE_DRY_RUN_TOGGLE_OFF")
            self.assertEqual(res["counts"]["sent"], 0)
            self.assertGreaterEqual(res["counts"]["dry_run_previews"], 1)
            self.assertEqual(sent_calls, [])
            self.assertTrue((root / "vip_latest.json").exists())
            # Dry-run MUST NOT mark SENT in shared ledger
            store = vtp.TelegramDispatchStore(news_db)
            self.assertFalse(store.is_dispatched(res["dispatched"][0]["dispatch_key"]))

            # Now flip VIP_TG_LIVE_ENABLED=1 -> sends live cleanly!
            env_file.write_text(
                "NEWS_TG_BOT_TOKEN=123456:SECRET_TOKEN_XYZ\n"
                "NEWS_TG_CHANNEL_ID=-100999\n"
                "VIP_TG_LIVE_ENABLED=1\n",
                encoding="utf-8",
            )
            live_sent: list[dict] = []

            def _ok_send(tok, ch, text, reply_to_message_id=None):
                live_sent.append({"ch": ch, "text": text, "reply": reply_to_message_id})
                return True, "9001"

            live_res = vtp.run_vip_telegram_cycle(
                news_db_path=news_db,
                macro_calendar_db_path=cal_db,
                macro_calendar_json_path=root / "missing_cal.json",
                eval_ledger_db_path=root / "missing_eval.sqlite3",
                ohlcv_db_path=root / "missing_ohlcv.sqlite3",
                master_brain_4a_json_path=root / "m4a.json",
                master_brain_4b_json_path=root / "m4b.json",
                desk_xau_json_path=root / "dx.json",
                desk_herat_json_path=root / "dh.json",
                desk_bubble_json_path=root / "db.json",
                latest_json_path=root / "vip_latest.json",
                env_path=env_file,
                now_epoch=now_ts,
                send_fn=_ok_send,
            )
            self.assertFalse(live_res["dry_run"])
            self.assertEqual(live_res["status"], "OK")
            self.assertEqual(live_res["counts"]["sent"], 1)
            self.assertEqual(len(live_sent), 1)
            self.assertTrue(store.is_dispatched(live_res["dispatched"][0]["dispatch_key"]))


class SharedOwnershipAndBreakingGateTests(unittest.TestCase):
    def test_zero_duplicates_across_vip_and_legacy_publishers_plus_story_key(self) -> None:
        now_ts = _tehran(2026, 12, 15, 14, 0)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            news_db = root / "news.sqlite3"
            env_file = root / ".env"
            env_file.write_text(
                "NEWS_TG_BOT_TOKEN=111111:TOKEN\nNEWS_TG_CHANNEL_ID=-100123\nVIP_TG_LIVE_ENABLED=1\n",
                encoding="utf-8",
            )
            _seed_news_db(
                news_db,
                [
                    {
                        "cluster_id": 101,
                        "published_epoch": now_ts - 600,
                        "title": "FOMC announces emergency rate cut",
                        "sources": ["rss_reuters", "rss_bloomberg"],
                        "max_reliability": 0.92,
                        "action_ladder": "L3_POLICY_ACTION",
                        "event_status": "OCCURRED",
                        "story_key": "fomc_emergency_cut",
                    },
                    {
                        "cluster_id": 102,
                        "published_epoch": now_ts - 300,
                        "title": "Same FOMC emergency rate cut follow-up",
                        "sources": ["rss_reuters", "rss_cnbc"],
                        "max_reliability": 0.90,
                        "action_ladder": "L3_POLICY_ACTION",
                        "event_status": "OCCURRED",
                        "story_key": "fomc_emergency_cut",
                    },
                ],
            )
            sent: list[str] = []

            def _send(tok, ch, text, reply_to_message_id=None):
                sent.append(text)
                return True, str(5000 + len(sent))

            # 1) VIP sends cluster 101; cluster 102 blocked by shared story_key dedup!
            r1 = vtp.run_vip_telegram_cycle(
                news_db_path=news_db,
                macro_calendar_db_path=root / "m.sqlite3",
                macro_calendar_json_path=root / "m.json",
                eval_ledger_db_path=root / "e.sqlite3",
                ohlcv_db_path=root / "o.sqlite3",
                master_brain_4a_json_path=root / "4a.json",
                master_brain_4b_json_path=root / "4b.json",
                desk_xau_json_path=root / "dx.json",
                desk_herat_json_path=root / "dh.json",
                desk_bubble_json_path=root / "db.json",
                latest_json_path=root / "vip.json",
                env_path=env_file,
                now_epoch=now_ts,
                live=True,
                send_fn=_send,
            )
            self.assertEqual(r1["counts"]["sent"], 1)
            self.assertTrue(
                any(
                    s.get("reason") == "DUPLICATE_STORY_KEY_IN_SHARED_LEDGER"
                    for s in r1["suppressed"]
                )
            )

            # 2) Legacy publisher runs right after: cluster 101 already sent & synced -> 0 sent!
            legacy = ntp.publish_pending_telegram_alerts(
                news_db,
                env_path=env_file,
                ohlcv_db_path=root / "o.sqlite3",
                now_epoch=now_ts,
                send_fn=lambda tok, ch, txt: _send(tok, ch, txt),
            )
            self.assertEqual(legacy["sent_news"], 0)
            self.assertEqual(len(sent), 1)

    def test_breaking_gate_blocks_single_source_rumors_and_denials_even_if_tape_moved(
        self,
    ) -> None:
        # Single low-reliability source even with CONFIRMED_BY_MARKET -> BLOCKED!
        ok_rumor, r_rumor = vtp.evaluate_breaking_news_vip_gate(
            {
                "relevance": "HIGH",
                "event_status": "OCCURRED",
                "source_ids_json": '["tg_channel_unknown"]',
                "max_reliability": 0.55,
                "mention_count": 3,
                "action_ladder": "L4_KINETIC_CLOSURE",
                "market_confirm_status": "CONFIRMED_BY_MARKET",
            }
        )
        self.assertFalse(ok_rumor)
        self.assertEqual(r_rumor, "UNVERIFIED_SINGLE_SOURCE_RUMOR")

        # Denied headline -> BLOCKED in BOTH VIP and legacy publisher!
        denied_row = {
            "relevance": "HIGH",
            "event_status": "DENIED",
            "source_ids_json": '["rss_reuters", "rss_bloomberg"]',
            "max_reliability": 0.95,
            "action_ladder": "L4_KINETIC_CLOSURE",
            "impact_magnitude": 0.9,
            "confidence": 0.9,
        }
        ok_denied, r_denied = vtp.evaluate_breaking_news_vip_gate(denied_row)
        self.assertFalse(ok_denied)
        self.assertEqual(r_denied, "EVENT_STATUS_DENIED")
        self.assertEqual(ntp.classify_telegram_delivery_mode(denied_row), "SKIP_LOW_IMPACT")

        # L1 rhetoric -> BLOCKED!
        ok_l1, r_l1 = vtp.evaluate_breaking_news_vip_gate(
            {
                "relevance": "HIGH",
                "event_status": "OCCURRED",
                "source_ids_json": '["rss_reuters", "rss_bloomberg"]',
                "max_reliability": 0.95,
                "action_ladder": "L1_RHETORIC",
            }
        )
        self.assertFalse(ok_l1)
        self.assertIn("LADDER_BELOW_L3", r_l1)

        # Verified 2-source L3 OCCURRED -> PASSES!
        ok_good, r_good = vtp.evaluate_breaking_news_vip_gate(
            {
                "relevance": "HIGH",
                "event_status": "OCCURRED",
                "source_ids_json": '["rss_reuters", "rss_bloomberg"]',
                "max_reliability": 0.92,
                "action_ladder": "L3_POLICY_ACTION",
            }
        )
        self.assertTrue(ok_good)
        self.assertEqual(r_good, "VERIFIED_VIP_BREAKING")


class TwoStageReleaseAndRetractionTests(unittest.TestCase):
    def test_two_stage_release_threading_and_revised_actual_edit(self) -> None:
        release_ts = _tehran(2026, 12, 16, 16, 0)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            news_db = root / "news.sqlite3"
            cal_db = root / "cal.sqlite3"
            ohlcv_db = root / "ohlcv.sqlite3"
            b4a_json = root / "4a.json"
            env_file = root / ".env"
            env_file.write_text(
                "NEWS_TG_BOT_TOKEN=111111:TOKEN\nNEWS_TG_CHANNEL_ID=-100123\nVIP_TG_LIVE_ENABLED=1\n",
                encoding="utf-8",
            )
            _seed_news_db(news_db, [])
            _seed_calendar_db(
                cal_db,
                [
                    {
                        "country": "US",
                        "title_en": "US CPI YoY",
                        "archetype": "US_CPI",
                        "importance": "RED_TIER1",
                        "event_epoch": release_ts,
                        "source": "bls",
                        "timezone": "America/New_York",
                        "is_exact_time": True,
                        "forecast": 2.9,
                        "previous": 3.0,
                        "actual": 3.3,
                        "unit": "%",
                    }
                ],
                observed=release_ts + 90,
            )
            _seed_ohlcv(
                ohlcv_db,
                [
                    (XAU_SERIES, release_ts, 2650.0),
                    (XAU_SERIES, release_ts + 900, 2658.0),  # +30 bps move
                ],
            )
            b4a_json.write_text(
                json.dumps(
                    {
                        "origin_abshodeh_toman": 111_000_000.0,
                        "horizons": {
                            "60m": {
                                "quant_branch": {
                                    "available": True,
                                    "decision_state": "CALL_UP",
                                    "p10_bps": -10.0,
                                    "p50_bps": 22.0,
                                    "p90_bps": 55.0,
                                    "prob_up": 0.62,
                                    "prob_range": 0.28,
                                    "prob_down": 0.10,
                                }
                            }
                        },
                    }
                ),
                encoding="utf-8",
            )
            sent_msgs: list[dict] = []
            edited_msgs: list[dict] = []

            def _send(tok, ch, text, reply_to_message_id=None):
                mid = str(55500 + len(sent_msgs) + 1)
                sent_msgs.append({"id": mid, "text": text, "reply_to": reply_to_message_id})
                return True, mid

            def _edit(tok, ch, mid, text):
                edited_msgs.append({"id": mid, "text": text})
                return True, mid

            common = dict(
                news_db_path=news_db,
                macro_calendar_db_path=cal_db,
                macro_calendar_json_path=root / "m.json",
                eval_ledger_db_path=root / "e.sqlite3",
                ohlcv_db_path=ohlcv_db,
                master_brain_4a_json_path=b4a_json,
                master_brain_4b_json_path=root / "4b.json",
                desk_xau_json_path=root / "dx.json",
                desk_herat_json_path=root / "dh.json",
                desk_bubble_json_path=root / "db.json",
                latest_json_path=root / "vip.json",
                env_path=env_file,
                live=True,
                send_fn=_send,
                edit_fn=_edit,
            )
            # Stage 1 at T+2m: factual flash stamped waiting for tape reaction
            r_s1 = vtp.run_vip_telegram_cycle(now_epoch=release_ts + 120, **common)
            self.assertEqual(r_s1["counts"]["sent"], 1)
            self.assertEqual(r_s1["dispatched"][0]["post_type"], "RELEASE_STAGE1")
            self.assertIn("در انتظار ارزیابی واکنش بازار", sent_msgs[0]["text"])
            self.assertIsNone(sent_msgs[0]["reply_to"])

            # Stage 2 at T+15m: threaded reply_to_message_id == Stage 1's message_id!
            r_s2 = vtp.run_vip_telegram_cycle(now_epoch=release_ts + 900, **common)
            self.assertEqual(r_s2["counts"]["sent"], 1)
            self.assertEqual(r_s2["dispatched"][0]["post_type"], "RELEASE_STAGE2")
            self.assertEqual(sent_msgs[1]["reply_to"], "55501")
            self.assertIn("واکنش معنادار و تأییدشده", sent_msgs[1]["text"])
            self.assertIn("مغز متفکر", sent_msgs[1]["text"])

            # Revised actual arrives -> edits Stage 1 message_id 55501!
            _seed_calendar_db(
                cal_db,
                [
                    {
                        "country": "US",
                        "title_en": "US CPI YoY",
                        "archetype": "US_CPI",
                        "importance": "RED_TIER1",
                        "event_epoch": release_ts,
                        "source": "bls",
                        "timezone": "America/New_York",
                        "is_exact_time": True,
                        "forecast": 2.9,
                        "previous": 3.0,
                        "actual": 3.5,
                        "unit": "%",
                    }
                ],
                observed=release_ts + 1200,
            )
            r_rev = vtp.run_vip_telegram_cycle(now_epoch=release_ts + 1260, **common)
            self.assertEqual(r_rev["counts"]["sent"], 0)
            self.assertEqual(r_rev["counts"]["retractions_or_corrections"], 1)
            self.assertEqual(len(edited_msgs), 1)
            self.assertEqual(edited_msgs[0]["id"], "55501")
            self.assertIn("اصلاحیه رسمی آمار", edited_msgs[0]["text"])

    def test_denied_breaking_news_triggers_retraction_edit_once(self) -> None:
        now_ts = _tehran(2026, 12, 15, 15, 0)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            news_db = root / "news.sqlite3"
            env_file = root / ".env"
            env_file.write_text(
                "NEWS_TG_BOT_TOKEN=111111:TOKEN\nNEWS_TG_CHANNEL_ID=-100123\nVIP_TG_LIVE_ENABLED=1\n",
                encoding="utf-8",
            )
            _seed_news_db(
                news_db,
                [
                    {
                        "cluster_id": 201,
                        "published_epoch": now_ts - 600,
                        "title": "Major port closure reported",
                        "sources": ["rss_reuters", "rss_ap"],
                        "max_reliability": 0.90,
                        "action_ladder": "L4_KINETIC_CLOSURE",
                        "event_status": "OCCURRED",
                    }
                ],
            )
            edits: list[tuple] = []
            common = dict(
                news_db_path=news_db,
                macro_calendar_db_path=root / "m.sqlite3",
                macro_calendar_json_path=root / "m.json",
                eval_ledger_db_path=root / "e.sqlite3",
                ohlcv_db_path=root / "o.sqlite3",
                master_brain_4a_json_path=root / "4a.json",
                master_brain_4b_json_path=root / "4b.json",
                desk_xau_json_path=root / "dx.json",
                desk_herat_json_path=root / "dh.json",
                desk_bubble_json_path=root / "db.json",
                latest_json_path=root / "vip.json",
                env_path=env_file,
                live=True,
                send_fn=lambda tok, ch, txt, reply_to_message_id=None: (True, "77701"),
                edit_fn=lambda tok, ch, mid, txt: (edits.append((mid, txt)) or True, mid),
            )
            r1 = vtp.run_vip_telegram_cycle(now_epoch=now_ts, **common)
            self.assertEqual(r1["counts"]["sent"], 1)

            # Cluster 201 is later DENIED
            conn = sqlite3.connect(str(news_db))
            conn.execute(
                "UPDATE news_analyses SET event_status = 'DENIED' WHERE cluster_id = 201"
            )
            conn.commit()
            conn.close()

            r2 = vtp.run_vip_telegram_cycle(now_epoch=now_ts + 300, **common)
            self.assertEqual(r2["counts"]["retractions_or_corrections"], 1)
            self.assertEqual(len(edits), 1)
            self.assertEqual(edits[0][0], "77701")
            self.assertIn("اصلاحیه / تکذیب رسمی", edits[0][1])

            # Running a third time must NOT re-edit!
            r3 = vtp.run_vip_telegram_cycle(now_epoch=now_ts + 600, **common)
            self.assertEqual(r3["counts"]["retractions_or_corrections"], 0)
            self.assertEqual(len(edits), 1)


class CalendarTechAndTransparencyTests(unittest.TestCase):
    def test_end_of_month_and_pre_event_3_scenarios(self) -> None:
        eom_ts = _tehran(2026, 12, 31, 20, 0)  # Last day of Dec, 20:00 Tehran
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cal_db = root / "cal.sqlite3"
            _seed_calendar_db(
                cal_db,
                [
                    {
                        "country": "US",
                        "title_en": "US CPI YoY",
                        "archetype": "US_CPI",
                        "importance": "RED_TIER1",
                        "event_epoch": eom_ts + 6 * 3600,
                        "source": "tradingview",
                        "timezone": "America/New_York",
                        "is_exact_time": True,
                        "forecast": 2.8,
                        "previous": 2.9,
                        "unit": "%",
                    },
                    {
                        "country": "IR",
                        "title_en": "Iran Bullion Auction",
                        "archetype": "IR_GOLD_COIN_AUCTION",
                        "importance": "RED_TIER1",
                        "event_epoch": eom_ts + 3 * 86_400,
                        "source": "cbi_ice",
                        "timezone": "Asia/Tehran",
                        "is_exact_time": True,
                    },
                ],
                observed=eom_ts,
            )
            res = vtp.run_vip_telegram_cycle(
                news_db_path=root / "news.sqlite3",
                macro_calendar_db_path=cal_db,
                macro_calendar_json_path=root / "m.json",
                eval_ledger_db_path=root / "e.sqlite3",
                ohlcv_db_path=root / "o.sqlite3",
                master_brain_4a_json_path=root / "4a.json",
                master_brain_4b_json_path=root / "4b.json",
                desk_xau_json_path=root / "dx.json",
                desk_herat_json_path=root / "dh.json",
                desk_bubble_json_path=root / "db.json",
                latest_json_path=root / "vip.json",
                env_path=root / "missing.env",
                now_epoch=eom_ts,
                dry_run=True,
            )
        types = {d["post_type"]: d["html_preview"] for d in res["dispatched"]}
        self.assertIn("MONTHLY_CALENDAR", types)
        self.assertIn("PRE_EVENT_BRIEF", types)
        self.assertIn("۲۰۲۷-۰۱", types["MONTHLY_CALENDAR"])
        self.assertIn("بالاتر از پیش‌بینی", types["PRE_EVENT_BRIEF"])
        self.assertIn("مطابق پیش‌بینی", types["PRE_EVENT_BRIEF"])
        self.assertIn("پایین‌تر از پیش‌بینی", types["PRE_EVENT_BRIEF"])

    def test_verified_tech_brief_requires_all_4_gates(self) -> None:
        tick = _tehran(2026, 12, 15, 10, 0)
        brain_4a = {
            "tick_epoch": tick,
            "origin_abshodeh_toman": 111_000_000.0,
            "horizons": {
                "60m": {
                    "tick_epoch": tick,
                    "fusion_mode": "QUANT_CORE_JOINT_MC",
                    "desk_conflict_score": 0.12,
                    "shield_active": False,
                    "bazaar_closure_alert": False,
                    "xau_market_state": "OPEN",
                    "herat_market_state": "OPEN",
                    "tehran_market_state": "OPEN",
                    "factor_means_bps": {"xau_bps": 12.0, "herat_bps": 18.0, "delta_bubble_bps": -5.0},
                    "quant_branch": {
                        "available": True,
                        "decision_state": "CALL_UP",
                        "p10_bps": 5.0,
                        "p50_bps": 25.0,
                        "p90_bps": 45.0,
                        "prob_up": 0.65,
                        "prob_range": 0.25,
                        "prob_down": 0.10,
                    },
                }
            },
        }
        brain_4b_clean = {
            "tick_epoch": tick,
            "agents": {
                "luna": {"status": "OK"},
                "haiku_critic": {"status": "OK"},
            },
            "horizons": {
                "60m": {
                    "tick_epoch": tick,
                    "trap_risk_score": 0.15,
                    "trap_flags": [],
                    "meta": {"haiku_abstain": False},
                    "branches": {
                        "brain_final_4b": {
                            "available": True,
                            "decision_state": "CALL_UP",
                            "p10_bps": 6.0,
                            "p50_bps": 27.0,
                            "p90_bps": 48.0,
                            "prob_up": 0.68,
                            "prob_range": 0.24,
                            "prob_down": 0.08,
                        }
                    },
                }
            }
        }
        good_track = {
            "settled_samples": 30,
            "distinct_days": 5,
            "balanced_directional_acc": 0.64,
            "mae_delta_vs_unchanged": -3.2,
        }

        def _desk(p50: float = 18.0) -> dict:
            return {
                "tick_epoch": tick,
                "horizons": {
                    "60m": {
                        "tick_epoch": tick,
                        "fusion_mode": "FUSED_ALIGNED",
                        "fused_branch": {
                            "available": True,
                            "decision_state": "CALL_UP",
                            "p50_bps": p50,
                        },
                    }
                },
            }

        desk_xau = _desk()
        desk_herat = _desk()
        desk_bubble = _desk()

        # Unproven track record -> BLOCKED
        ok_unproven, r1, _ = vtp.evaluate_verified_tech_brief_gate(
            brain_4a=brain_4a,
            brain_4b=brain_4b_clean,
            desk_xau=desk_xau,
            desk_herat=desk_herat,
            desk_bubble=desk_bubble,
            track_record={"settled_samples": 4, "distinct_days": 1},
            now_epoch=tick + 300,
        )
        self.assertFalse(ok_unproven)
        self.assertEqual(r1, "SUPPRESSED_UNPROVEN_TRACK_RECORD")

        # Missing/empty Pass-2 critic payload is NEVER a clean audit
        ok_nocritic, r_nocritic, _ = vtp.evaluate_verified_tech_brief_gate(
            brain_4a=brain_4a,
            brain_4b={},
            desk_xau=desk_xau,
            desk_herat=desk_herat,
            desk_bubble=desk_bubble,
            track_record=good_track,
            now_epoch=tick + 300,
        )
        self.assertFalse(ok_nocritic)
        self.assertEqual(r_nocritic, "MISSING_4B_CRITIC_VERIFICATION")

        # Missing open Herat desk while Herat is OPEN -> BLOCKED
        ok_nodesk, r_nodesk, _ = vtp.evaluate_verified_tech_brief_gate(
            brain_4a=brain_4a,
            brain_4b=brain_4b_clean,
            desk_xau=desk_xau,
            desk_herat={},
            desk_bubble=desk_bubble,
            track_record=good_track,
            now_epoch=tick + 300,
        )
        self.assertFalse(ok_nodesk)
        self.assertEqual(r_nodesk, "MISSING_OR_STALE_OPEN_DESK")

        # Stale master-brain tick -> BLOCKED
        ok_stale, r_stale, _ = vtp.evaluate_verified_tech_brief_gate(
            brain_4a=brain_4a,
            brain_4b=brain_4b_clean,
            desk_xau=desk_xau,
            desk_herat=desk_herat,
            desk_bubble=desk_bubble,
            track_record=good_track,
            now_epoch=tick + 3600,
        )
        self.assertFalse(ok_stale)
        self.assertEqual(r_stale, "STALE_MASTER_BRAIN_TICK")

        # High Haiku trap risk -> BLOCKED
        brain_4b_trap = json.loads(json.dumps(brain_4b_clean))
        brain_4b_trap["horizons"]["60m"]["trap_risk_score"] = 0.72
        ok_trap, r2, _ = vtp.evaluate_verified_tech_brief_gate(
            brain_4a=brain_4a,
            brain_4b=brain_4b_trap,
            desk_xau=desk_xau,
            desk_herat=desk_herat,
            desk_bubble=desk_bubble,
            track_record=good_track,
            now_epoch=tick + 300,
        )
        self.assertFalse(ok_trap)
        self.assertIn("FAILED_HAIKU_TRAP_AUDIT", r2)

        # All 4 gates pass -> APPROVED!
        ok_pass, r3, h = vtp.evaluate_verified_tech_brief_gate(
            brain_4a=brain_4a,
            brain_4b=brain_4b_clean,
            desk_xau=desk_xau,
            desk_herat=desk_herat,
            desk_bubble=desk_bubble,
            track_record=good_track,
            now_epoch=tick + 300,
        )
        self.assertTrue(ok_pass)
        self.assertEqual(r3, "PASSED_ALL_VIP_TECH_GATES")
        self.assertEqual(h, "60m")

        # Honest committee label: only agents actually reporting OK are claimed.
        brief_html = vtp.format_verified_tech_brief_html(
            horizon="60m",
            brain_4a=brain_4a,
            brain_4b=brain_4b_clean,
            track_record=good_track,
            now_epoch=tick,
        )
        self.assertIn("Luna + Haiku", brief_html)
        self.assertNotIn("Gemini", brief_html)

    def test_event_has_verified_schedule_rejects_approximate(self) -> None:
        tick = _tehran(2026, 12, 15, 10, 0)
        good = {
            "event_epoch": tick,
            "source": "bls",
            "timezone": "America/New_York",
            "title_en": "US CPI YoY",
            "is_exact_time": True,
        }
        self.assertTrue(vtp._event_has_verified_schedule(good))
        self.assertFalse(
            vtp._event_has_verified_schedule({**good, "is_exact_time": False})
        )
        missing_exact = {k: v for k, v in good.items() if k != "is_exact_time"}
        self.assertFalse(vtp._event_has_verified_schedule(missing_exact))
        self.assertFalse(vtp._event_has_verified_schedule({**good, "source": "estimated"}))
        self.assertFalse(
            vtp._event_has_verified_schedule(
                {**good, "source": "recurring_watch_ir_auction"}
            )
        )
        self.assertFalse(
            vtp._event_has_verified_schedule({**good, "schedule_confirmed": False})
        )

    def test_release_stage1_causality_and_stage2_parent_tape_gates(self) -> None:
        release_ts = _tehran(2026, 12, 16, 16, 0)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            news_db = root / "news.sqlite3"
            cal_db = root / "cal.sqlite3"
            ohlcv_db = root / "ohlcv.sqlite3"
            _seed_news_db(news_db, [])
            _seed_calendar_db(
                cal_db,
                [
                    {
                        "country": "US",
                        "title_en": "US CPI YoY",
                        "archetype": "US_CPI",
                        "importance": "RED_TIER1",
                        "event_epoch": release_ts,
                        "source": "bls",
                        "timezone": "America/New_York",
                        "is_exact_time": True,
                        "forecast": 2.9,
                        "previous": 3.0,
                        "actual": 3.3,
                        "unit": "%",
                    }
                ],
                observed=release_ts + 90,
            )

            def _opts(ohlcv: Path) -> dict:
                return dict(
                    news_db_path=news_db,
                    macro_calendar_db_path=cal_db,
                    macro_calendar_json_path=root / "m.json",
                    eval_ledger_db_path=root / "e.sqlite3",
                    ohlcv_db_path=ohlcv,
                    master_brain_4a_json_path=root / "4a.json",
                    master_brain_4b_json_path=root / "4b.json",
                    desk_xau_json_path=root / "dx.json",
                    desk_herat_json_path=root / "dh.json",
                    desk_bubble_json_path=root / "db.json",
                    latest_json_path=root / "vip.json",
                    env_path=root / "missing.env",
                    dry_run=True,
                )

            _seed_ohlcv(
                ohlcv_db,
                [
                    (XAU_SERIES, release_ts, 2650.0),
                    (XAU_SERIES, release_ts + 900, 2658.0),
                ],
            )

            # 1) No early flash before the scheduled release instant.
            early = vtp.run_vip_telegram_cycle(
                now_epoch=release_ts - 120, **_opts(ohlcv_db)
            )
            self.assertFalse(
                any(d["post_type"] == "RELEASE_STAGE1" for d in early["dispatched"])
            )
            self.assertFalse(
                any(d["post_type"] == "RELEASE_STAGE2" for d in early["dispatched"])
            )

            # 2) Stage 1 fires only once the release + observation really happened.
            s1 = vtp.run_vip_telegram_cycle(
                now_epoch=release_ts + 120, **_opts(ohlcv_db)
            )
            stage1 = [d for d in s1["dispatched"] if d["post_type"] == "RELEASE_STAGE1"]
            self.assertEqual(len(stage1), 1)
            self.assertFalse(
                any(d["post_type"] == "RELEASE_STAGE2" for d in s1["dispatched"])
            )

            # 3) Stage 2 must NEVER thread onto a failed (ERROR) parent.
            store = vtp.TelegramDispatchStore(news_db)
            store.record_dispatch(
                dispatch_key=stage1[0]["dispatch_key"],
                post_type="RELEASE_STAGE1",
                publisher="vip_telegram_publisher",
                status="ERROR",
                now_epoch=release_ts + 120,
                related_event_id=stage1[0]["related_event_id"],
                error_text="HTTP_500",
            )
            r_error = vtp.run_vip_telegram_cycle(
                now_epoch=release_ts + 1200, **_opts(ohlcv_db)
            )
            self.assertFalse(
                any(d["post_type"] == "RELEASE_STAGE2" for d in r_error["dispatched"])
            )
            self.assertTrue(
                any(
                    str(s.get("reason") or "").startswith("STAGE2_PARENT_NOT_SENT")
                    for s in r_error["suppressed"]
                )
            )

            # 4) Stage 2 must NEVER fire without a real tape reaction.
            store.record_dispatch(
                dispatch_key=stage1[0]["dispatch_key"],
                post_type="RELEASE_STAGE1",
                publisher="vip_telegram_publisher",
                status="DRY_RUN",
                now_epoch=release_ts + 120,
                related_event_id=stage1[0]["related_event_id"],
            )
            r_notape = vtp.run_vip_telegram_cycle(
                now_epoch=release_ts + 1200, **_opts(root / "empty_ohlcv.sqlite3")
            )
            self.assertFalse(
                any(d["post_type"] == "RELEASE_STAGE2" for d in r_notape["dispatched"])
            )
            self.assertTrue(
                any(
                    s.get("reason") == "STAGE2_NO_TAPE_DATA"
                    for s in r_notape["suppressed"]
                )
            )

    def test_pending_and_ambiguous_dispatch_statuses_block_resend(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = vtp.TelegramDispatchStore(Path(tmp) / "news.sqlite3")
            store.init_schema()
            self.assertTrue(
                store.reserve_pending_dispatch(
                    dispatch_key="k1",
                    post_type="RELEASE_STAGE1",
                    publisher="vip_telegram_publisher",
                    now_epoch=1000,
                )
            )
            # A second reservation while in flight must be refused.
            self.assertFalse(
                store.reserve_pending_dispatch(
                    dispatch_key="k1",
                    post_type="RELEASE_STAGE1",
                    publisher="vip_telegram_publisher",
                    now_epoch=1001,
                )
            )
            self.assertTrue(store.is_dispatched("k1"))
            store.record_dispatch(
                dispatch_key="k1",
                post_type="RELEASE_STAGE1",
                publisher="vip_telegram_publisher",
                status="AMBIGUOUS_SEND_ERROR",
                now_epoch=1002,
                error_text="TimeoutError: timed out",
            )
            self.assertTrue(store.is_dispatched("k1"))
            # A confirmed ERROR is retryable.
            store.record_dispatch(
                dispatch_key="k2",
                post_type="RELEASE_STAGE1",
                publisher="vip_telegram_publisher",
                status="ERROR",
                now_epoch=1003,
            )
            self.assertFalse(store.is_dispatched("k2"))
            self.assertTrue(
                store.reserve_pending_dispatch(
                    dispatch_key="k2",
                    post_type="RELEASE_STAGE1",
                    publisher="vip_telegram_publisher",
                    now_epoch=1004,
                )
            )

    def test_honest_weekly_transparency_reports_avoided_traps_and_missed_opportunities(
        self,
    ) -> None:
        fri_ts = _tehran(2026, 12, 18, 20, 0)  # Friday 20:00 Tehran
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            eval_db = root / "eval.sqlite3"
            rows = [
                # 2 UP hits + 1 UP miss
                {"decision_state": "CALL_UP", "p50_bps": 22.0, "actual_bps": 30.0},
                {"decision_state": "CALL_UP", "p50_bps": 20.0, "actual_bps": 25.0},
                {"decision_state": "CALL_UP", "p50_bps": 20.0, "actual_bps": -22.0},
                # 2 DOWN hits
                {"decision_state": "CALL_DOWN", "p50_bps": -22.0, "actual_bps": -28.0},
                {"decision_state": "CALL_DOWN", "p50_bps": -20.0, "actual_bps": -20.0},
                # 1 Avoided trap: leaned UP (+18) but abstained, market plunged (-35)!
                {"decision_state": "ABSTAIN", "p50_bps": 18.0, "actual_bps": -35.0},
                # 1 Missed opportunity (false abstain): leaned UP (+18) and abstained, market rallied (+35)!
                {"decision_state": "ABSTAIN", "p50_bps": 18.0, "actual_bps": 35.0},
                # 1 Neutral abstain: quiet market (+3)
                {"decision_state": "ABSTAIN", "p50_bps": 2.0, "actual_bps": 3.0},
            ]
            _seed_eval_ledger(eval_db, now_epoch=fri_ts, rows=rows)
            tr = vtp.compute_eval_track_record(
                eval_db, as_of_epoch=fri_ts, lookback_days=7
            )
            self.assertTrue(tr["available"])
            self.assertEqual(tr["up_calls"], 3)
            self.assertEqual(tr["up_hits"], 2)
            self.assertEqual(tr["down_calls"], 2)
            self.assertEqual(tr["down_hits"], 2)
            self.assertEqual(tr["avoided_traps"], 1)
            self.assertEqual(tr["missed_opportunities"], 1)
            self.assertEqual(tr["neutral_abstains"], 1)

            res = vtp.run_vip_telegram_cycle(
                news_db_path=root / "news.sqlite3",
                macro_calendar_db_path=root / "m.sqlite3",
                macro_calendar_json_path=root / "m.json",
                eval_ledger_db_path=eval_db,
                ohlcv_db_path=root / "o.sqlite3",
                master_brain_4a_json_path=root / "4a.json",
                master_brain_4b_json_path=root / "4b.json",
                desk_xau_json_path=root / "dx.json",
                desk_herat_json_path=root / "dh.json",
                desk_bubble_json_path=root / "db.json",
                latest_json_path=root / "vip.json",
                env_path=root / "missing.env",
                now_epoch=fri_ts,
                dry_run=True,
            )
            trans = [d for d in res["dispatched"] if d["post_type"] == "WEEKLY_TRANSPARENCY"]
            self.assertEqual(len(trans), 1)
            card = trans[0]["html_preview"]
            self.assertIn("تله‌های پرهیزشده", card)
            self.assertIn("فرصت‌های ازدست‌رفته", card)
            self.assertIn("CALL_UP", card)
            self.assertIn("CALL_DOWN", card)

    def test_daemon_cli_vip_dry_run_exits_zero(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            proc = subprocess.run(
                [
                    "/usr/bin/python3",
                    str(DAEMON_SCRIPT),
                    "--vip-telegram-dry-run",
                    "--news-db",
                    str(root / "news.sqlite3"),
                    "--macro-calendar-db",
                    str(root / "cal.sqlite3"),
                    "--macro-calendar-json",
                    str(root / "cal.json"),
                    "--ohlcv-db",
                    str(root / "ohlcv.sqlite3"),
                    "--vip-telegram-json",
                    str(root / "vip.json"),
                    "--env-path",
                    str(root / "missing.env"),
                ],
                cwd=str(REPO_ROOT),
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            payload = json.loads(proc.stdout)
            self.assertTrue(payload["dry_run"])
            self.assertEqual(payload["status"], "DRY_RUN")
            self.assertTrue((root / "vip.json").exists())


if __name__ == "__main__":
    unittest.main()
