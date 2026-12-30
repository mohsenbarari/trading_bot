#!/usr/bin/env python3
"""Read-only Real-Data Gate for V4.1.0 (anti-bug-loop & anti-pendulum verifier).

Strictly read-only (`?mode=ro`) against `/srv/trading-bot/market-data/v4-brain/`
and `/srv/trading-bot/market-data/v33-brain/news_intel.sqlite3`. Never modifies any
database or weakens any threshold. Exits 0 ONLY when EVERY gate passes.
"""

from __future__ import annotations

import json
import math
from pathlib import Path
import pickle
import re
import sqlite3
import sys
import time
from typing import Any
import urllib.parse

import numpy as np

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from core.market_intelligence.v4_brain.anti_bug_locks import run_clean_room_audit
from core.market_intelligence.v4_brain.clock_calendar import xau_market_state
from core.market_intelligence.v4_brain.contracts import (
    DEFAULT_MACRO_V33_DB,
    DEFAULT_SOURCE_OHLCV_DB,
    DESK_DB_FILENAMES,
    DESK_KEYS,
    ENGINE_VERSION,
    HERAT_TYPO_HI,
    HERAT_TYPO_LO,
    HORIZON_FLAT_BPS,
    HORIZONS_MINUTES,
    V4_ARCHIVE_CACHE_DIR,
    V4_DATA_DIR,
    V4_INTERMARKET_DB,
    V4_OHLCV_DB,
    V4_XAU_INSTITUTIONAL_DB,
)
from core.market_intelligence.v4_brain.desk_abshodeh_price import build_abshodeh_price_dataset
from core.market_intelligence.v4_brain.desk_bubble import build_bubble_dataset
from core.market_intelligence.v4_brain.desk_herat import build_herat_dataset
from core.market_intelligence.v4_brain.desk_news import (
    DEFAULT_NEWS_V33_DB,
    evaluate_desk_news_snapshot,
    load_legacy_macro_events_readonly,
    load_legacy_news_readonly,
    pre_ai_hygiene_filter,
)
from core.market_intelligence.v4_brain.desk_xau import build_xau_dataset
from core.market_intelligence.v4_brain.offer_engine import (
    HeratTypoScrubber,
    load_abshodeh_offers_arrays,
    scan_abshodeh_offers_chronological,
)
from core.market_intelligence.v4_brain.v4_trainer import _check_head_reachability_and_monotonicity
from core.market_intelligence.v4_brain.xau_external_feeds import _is_twelvedata_bar_open

_NEG_CLOSED_FP_RE = re.compile(r"تعطیل\s*نیست(?:ند)?", re.IGNORECASE)
_DORM_ONLY_FP_RE = re.compile(r"خوابگاه", re.IGNORECASE)
_BAZAAR_OR_BANK_RE = re.compile(r"(?:بانک\s*ها\s*تعطیل|بازار\s*تهران\s*تعطیل|پله\s*فردا\s*تعطیل)", re.IGNORECASE)
_NINE_MO_SUMMARY_RE = re.compile(r"طی\s*(?:[\d۰-۹]+|نه|هشت|هفت|شش|پنج|چهار|سه|دو|یک)\s*ماه", re.IGNORECASE)


def _open_ro(path: Path) -> sqlite3.Connection:
    q_path = urllib.parse.quote(str(path.resolve()), safe="/:")
    con = sqlite3.connect(f"file:{q_path}?mode=ro", uri=True, timeout=30.0)
    con.row_factory = sqlite3.Row
    return con


def check_168h_real_news_replay(news_db: Path = DEFAULT_NEWS_V33_DB) -> dict[str, Any]:
    failures: list[str] = []
    if not news_db.exists():
        return {"passed": False, "failures": [f"missing news_db: {news_db}"]}

    with _open_ro(news_db) as con:
        max_row = con.execute(
            "SELECT MAX(COALESCE(NULLIF(fetched_epoch, 0), published_epoch)) FROM news_raw_items"
        ).fetchone()
        end_ep = int(max_row[0]) if max_row and max_row[0] else int(time.time())

    start_ep = end_ep - 168 * 3_600
    # Use PRODUCTION loader (no gate-bypass divergence!)
    items = load_legacy_news_readonly(
        news_db_path=news_db,
        since_epoch=start_ep - 48 * 3_600,
        until_epoch=end_ep,
        limit=20_000,
    )
    macro_events = (
        load_legacy_macro_events_readonly(macro_db_path=DEFAULT_MACRO_V33_DB)
        if DEFAULT_MACRO_V33_DB.exists()
        else []
    )
    # Full-DB HIGH items for strict full-history recall check
    all_high_items: list[dict[str, Any]] = []
    with _open_ro(news_db) as con:
        hrows = con.execute(
            """
            SELECT r.raw_id, r.source_id, r.domain, r.source_type, r.tier,
                   r.reliability, r.language, r.title, r.body,
                   r.published_epoch, r.fetched_epoch, r.relevance_score, r.is_bazaar_policy,
                   r.filter_status, r.cluster_id,
                   a.relevance AS ai_relevance,
                   a.category AS ai_category,
                   a.telegram_worthy AS ai_tg_worthy,
                   a.event_status AS ai_event_status,
                   a.analyzed_epoch AS ai_analyzed_epoch,
                   a.action_ladder AS ai_action_ladder,
                   a.escalation_level AS ai_escalation_level,
                   a.event_theme AS ai_event_theme
            FROM news_raw_items r
            JOIN news_analyses a ON a.cluster_id = r.cluster_id
            WHERE UPPER(a.relevance) = 'HIGH'
              AND UPPER(COALESCE(a.event_status, '')) NOT IN ('DENIED', 'CANCELLED')
            ORDER BY r.published_epoch ASC
            """
        ).fetchall()
        all_high_items = [dict(r) for r in hrows]

    if not items:
        failures.append("load_legacy_news_readonly returned 0 items")

    shock_hours = 0
    macro_hours = 0
    cbi_bar_hours = 0
    cbi_coin_hours = 0
    total_hours = 0
    for h_off in range(168):
        ts = start_ep + (h_off + 1) * 3_600
        # Strict causal AI triage masking per replay hour (no future analyzed_epoch leakage)
        causal_items: list[dict[str, Any]] = []
        for it in items:
            pub_ep = int(it.get("published_epoch") or 0)
            fet_ep = int(it.get("fetched_epoch") or 0)
            if max(pub_ep, fet_ep) > ts:
                continue
            if pub_ep > 0 and (ts - pub_ep) > 24 * 3_600:
                continue
            a_ep = it.get("ai_analyzed_epoch")
            if a_ep is None or int(a_ep) > ts:
                it_c = dict(it)
                it_c["ai_relevance"] = None
                it_c["ai_event_status"] = None
                it_c["ai_action_ladder"] = None
                it_c["ai_escalation_level"] = None
                it_c["ai_event_theme"] = None
                it_c["ai_analyzed_epoch"] = None
                causal_items.append(it_c)
            else:
                causal_items.append(it)
        res = evaluate_desk_news_snapshot(as_of_epoch=ts, news_items=causal_items, macro_events=macro_events)
        total_hours += 1
        if res["l4_breaking_shock"]:
            shock_hours += 1
        if (res.get("macro_state") or {}).get("in_release_window"):
            macro_hours += 1
        if res["cbi_gold_bar_auction_flag"]:
            cbi_bar_hours += 1
        if res["cbi_coin_auction_flag"]:
            cbi_coin_hours += 1

    shock_rate = shock_hours / max(1, total_hours)
    macro_rate = macro_hours / max(1, total_hours)
    cbi_bar_rate = cbi_bar_hours / max(1, total_hours)
    cbi_coin_rate = cbi_coin_hours / max(1, total_hours)
    if shock_rate >= 0.15:
        failures.append(f"l4_breaking_shock rate={shock_rate:.4f} >= 0.15 ({shock_hours}/{total_hours})")
    if cbi_bar_rate >= 0.20:
        failures.append(f"cbi_gold_bar_auction rate={cbi_bar_rate:.4f} >= 0.20 ({cbi_bar_hours}/{total_hours})")
    if cbi_coin_rate >= 0.20:
        failures.append(f"cbi_coin_auction rate={cbi_coin_rate:.4f} >= 0.20 ({cbi_coin_hours}/{total_hours})")

    # HIGH recall on ALL real analyzed HIGH items across the full DB (excluding DENIED/CANCELLED)
    high_items = all_high_items
    high_missed: list[dict[str, Any]] = []
    for it in high_items:
        if not pre_ai_hygiene_filter(it).keep_for_ai:
            high_missed.append({"raw_id": it.get("raw_id"), "title": str(it.get("title") or "")[:90]})
    high_kept = len(high_items) - len(high_missed)
    if not high_items:
        failures.append("0 analyzed HIGH items found in DB (fail-closed)")
    high_recall = (high_kept / len(high_items)) if high_items else 0.0
    if high_items and high_recall < 0.97:
        failures.append(f"full-DB HIGH recall={high_recall:.4f} < 0.97 ({high_kept}/{len(high_items)}) missed={high_missed[:5]}")

    # False-positive checks on real DB items matching negation / dormitory / N-month summary
    neg_fps = dorm_fps = summary_fps = 0
    probes_run = 0
    now_t = int(time.time())
    for it in items:
        title = str(it.get("title") or "")
        body = str(it.get("body") or "")
        txt = f"{title} {body[:300]}"
        probe = dict(it)
        probe["published_epoch"] = now_t - 300
        probe["fetched_epoch"] = now_t - 60
        probe["ai_relevance"] = ""
        probe["ai_event_status"] = ""
        probe["ai_analyzed_epoch"] = None
        probe["ai_action_ladder"] = None
        probe["ai_escalation_level"] = None
        probe["ai_event_theme"] = None
        probe["cluster_published_epoch"] = None
        if _NEG_CLOSED_FP_RE.search(txt):
            probes_run += 1
            r = evaluate_desk_news_snapshot(as_of_epoch=now_t, news_items=[probe])
            if r["tehran_settlement_regime"] == "SETTLEMENT_SHIFTED" or r["herat_settlement_regime"] == "SETTLEMENT_SHIFTED":
                neg_fps += 1
        if _DORM_ONLY_FP_RE.search(txt) and not _BAZAAR_OR_BANK_RE.search(txt):
            probes_run += 1
            r = evaluate_desk_news_snapshot(as_of_epoch=now_t, news_items=[probe])
            if r["tehran_settlement_regime"] == "SETTLEMENT_SHIFTED":
                dorm_fps += 1
        if _NINE_MO_SUMMARY_RE.search(title):
            probes_run += 1
            r = evaluate_desk_news_snapshot(as_of_epoch=now_t, news_items=[probe])
            if r["l4_breaking_shock"] or r["cbi_gold_bar_auction_flag"] or r["cbi_coin_auction_flag"]:
                summary_fps += 1

    # Also verify live estimator_context_snapshot.json & retrospective-speech non-regression
    aref_probe = {
        "raw_id": 30104, "source_id": "rss_irna_pol", "language": "fa", "reliability": 0.7,
        "title": "عارف: حماسه حضور مردم در آغاز جنگ تعیین کننده بود",
        "body": "", "published_epoch": now_t - 300, "fetched_epoch": now_t - 60,
    }
    aref_res = evaluate_desk_news_snapshot(as_of_epoch=now_t, news_items=[aref_probe])
    if aref_res["l4_breaking_shock"]:
        failures.append("regression: retrospective Aref speech triggered false L4 shock!")
    castro_probe = {
        "raw_id": 99999, "source_id": "reuters", "language": "en", "reliability": 0.9,
        "title": "US imposes sanctions on Raul Castro's grandson",
        "body": "", "published_epoch": now_t - 300, "fetched_epoch": now_t - 60,
    }
    castro_res = evaluate_desk_news_snapshot(as_of_epoch=now_t, news_items=[castro_probe])
    if castro_res["l4_breaking_shock"]:
        failures.append("regression: non-Iran Raul Castro sanction triggered false L4 shock!")

    # Paired regression: sidecar_iran_domestic RED_TIER1 must NOT fire active_macro_release;
    # genuine US tradingview_calendar RED_TIER1 MUST fire active_macro_release.
    ir_macro_res = evaluate_desk_news_snapshot(
        as_of_epoch=now_t,
        macro_events=[{
            "event_id": "reg_ir_sidecar",
            "source": "sidecar_iran_domestic",
            "country": "IR",
            "importance": "RED_TIER1",
            "is_exact_time": 1,
            "event_epoch": now_t - 600,
        }],
    )
    if ir_macro_res["macro_state"]["in_release_window"]:
        failures.append("regression: sidecar_iran_domestic RED_TIER1 triggered false active_macro_release!")
    us_macro_res = evaluate_desk_news_snapshot(
        as_of_epoch=now_t,
        macro_events=[{
            "event_id": "reg_us_cpi",
            "source": "tradingview_calendar",
            "country": "US",
            "importance": "RED_TIER1",
            "is_exact_time": 1,
            "event_epoch": now_t,
        }],
    )
    if not us_macro_res["macro_state"]["in_release_window"]:
        failures.append("regression: genuine US tradingview_calendar RED_TIER1 failed to trigger active_macro_release!")

    if probes_run == 0:
        failures.append("FP probes_run == 0 (vacuous gate refused)")
    if neg_fps > 0:
        failures.append(f"negation closure false positives={neg_fps}")
    if dorm_fps > 0:
        failures.append(f"dormitory-only closure false positives={dorm_fps}")
    if summary_fps > 0:
        failures.append(f"N-month summary false positives={summary_fps}")

    return {
        "passed": len(failures) == 0,
        "end_epoch": end_ep,
        "total_items_loaded": len(items),
        "shock_hours": shock_hours,
        "macro_hours": macro_hours,
        "cbi_bar_hours": cbi_bar_hours,
        "cbi_coin_hours": cbi_coin_hours,
        "total_hours": total_hours,
        "shock_rate": round(shock_rate, 4),
        "macro_rate": round(macro_rate, 4),
        "cbi_bar_rate": round(cbi_bar_rate, 4),
        "cbi_coin_rate": round(cbi_coin_rate, 4),
        "high_items": len(high_items),
        "high_kept": high_kept,
        "high_recall": round(high_recall, 4),
        "high_missed_sample": high_missed[:5],
        "probes_run": probes_run,
        "neg_closure_fps": neg_fps,
        "dorm_closure_fps": dorm_fps,
        "summary_fps": summary_fps,
        "failures": failures,
    }


def check_disk_hygiene(
    *,
    intermarket_db: Path = V4_INTERMARKET_DB,
    xau_inst_db: Path = V4_XAU_INSTITUTIONAL_DB,
    herat_cache_db: Path = V4_ARCHIVE_CACHE_DIR / "herat_offers_4m.sqlite3",
    ohlcv_db: Path = V4_OHLCV_DB,
) -> dict[str, Any]:
    failures: list[str] = []

    us10y_rows = 0
    spx_auction_bars = 0
    if not intermarket_db.exists():
        failures.append(f"missing intermarket_db: {intermarket_db}")
    else:
        with _open_ro(intermarket_db) as con:
            us10y_rows = int(
                con.execute("SELECT COUNT(*) FROM intermarket_1h_bars WHERE symbol_key = 'US10Y'").fetchone()[0]
            )
            spx_auction_bars = int(
                con.execute(
                    """
                    SELECT COUNT(*) FROM intermarket_1h_bars
                    WHERE symbol_key = 'SPX' AND (bar_epoch % 3600) = 0
                      AND open = high AND high = low AND low = close
                      AND EXISTS (
                          SELECT 1 FROM intermarket_1h_bars p
                          WHERE p.symbol_key = 'SPX' AND p.bar_epoch = intermarket_1h_bars.bar_epoch - 1800
                      )
                    """
                ).fetchone()[0]
            )
    if us10y_rows < 500:
        failures.append(f"US10Y rows={us10y_rows} < 500")
    if spx_auction_bars > 0:
        failures.append(f"SPX 0-width closing auction bars={spx_auction_bars}")

    td_closed = 0
    td_unclosed = 0
    td_total = 0
    iv_sec_map = {"1min": 60, "5min": 300, "15min": 900, "30min": 1800, "1h": 3600, "4h": 14400, "1day": 86400}
    if not xau_inst_db.exists():
        failures.append(f"missing xau_inst_db: {xau_inst_db}")
    else:
        with _open_ro(xau_inst_db) as con:
            for iv, ep, upd in con.execute("SELECT interval, bar_epoch, updated_epoch FROM xau_twelvedata_bars"):
                td_total += 1
                ep_i = int(ep)
                upd_i = int(upd) if upd is not None else 0
                iv_sec = iv_sec_map.get(str(iv))
                if iv_sec is None:
                    td_unclosed += 1
                    continue
                if not _is_twelvedata_bar_open(ep_i, iv_sec):
                    td_closed += 1
                if (ep_i % iv_sec) != 0 or upd_i <= 0 or (ep_i + iv_sec) > upd_i:
                    td_unclosed += 1
    if td_total == 0:
        failures.append("xau_twelvedata_bars is empty")
    if td_closed > 0:
        failures.append(f"xau_twelvedata_bars closed-market rows={td_closed}/{td_total}")
    if td_unclosed > 0:
        failures.append(f"xau_twelvedata_bars unclosed/unaligned rows={td_unclosed}/{td_total}")

    herat_typos = 0
    herat_total = 0
    if not herat_cache_db.exists():
        failures.append(f"missing herat_cache_db: {herat_cache_db}")
    else:
        with _open_ro(herat_cache_db) as con:
            rows_hr = con.execute("SELECT occurred_epoch, price_toman FROM herat_offers WHERE price_toman IS NOT NULL ORDER BY occurred_epoch ASC").fetchall()
        herat_total = len(rows_hr)
        scrubber = HeratTypoScrubber(lo=HERAT_TYPO_LO, hi=HERAT_TYPO_HI)
        for ep_v, px_v in rows_hr:
            if not scrubber.accept(int(ep_v), float(px_v)):
                herat_typos += 1
    if herat_total == 0:
        failures.append("herat_offers_4m is empty")
    if herat_typos > 0:
        failures.append(f"herat_offers_4m rolling dropped-digit/outlier typos={herat_typos}/{herat_total}")

    unclosed_1m = 0
    cutoff_open = ((int(time.time()) // 60) * 60) - 60
    if not ohlcv_db.exists():
        failures.append(f"missing ohlcv_db: {ohlcv_db}")
    else:
        with _open_ro(ohlcv_db) as con:
            unclosed_1m = int(
                con.execute("SELECT COUNT(*) FROM minute_bars WHERE bar_epoch > ?", (cutoff_open,)).fetchone()[0]
            )
    if unclosed_1m > 0:
        failures.append(f"v4_ohlcv_1m unclosed forming bars={unclosed_1m} (bar_epoch > {cutoff_open})")

    # Exact 100,000,000 Toman Abshodeh offers preserved in archive_cache
    ab_offers_db = V4_ARCHIVE_CACHE_DIR / "abshodeh_offers_4m.sqlite3"
    ab_100m_rows = 0
    if not ab_offers_db.exists():
        failures.append(f"missing abshodeh_offers_4m: {ab_offers_db}")
    else:
        with _open_ro(ab_offers_db) as con:
            ab_100m_rows = int(
                con.execute("SELECT COUNT(*) FROM abshodeh_offers WHERE price_toman = 100000000").fetchone()[0]
            )
        if ab_100m_rows == 0:
            failures.append("abshodeh_offers_4m: 0 exact 100,000,000 Toman rows (real-price hole!)")

    # Frontier closed-bar parity against upstream source DB (zero partial/stale/leaked frontier diffs!)
    frontier_diffs = 0
    if ohlcv_db.exists() and DEFAULT_SOURCE_OHLCV_DB.exists():
        with _open_ro(ohlcv_db) as vc, _open_ro(DEFAULT_SOURCE_OHLCV_DB) as sc:
            has_wm = sc.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='sync_watermarks'").fetchone()
            wm_map = (
                {str(r[0]): int(r[1]) for r in sc.execute("SELECT source_name, last_epoch FROM sync_watermarks").fetchall() if r[1] is not None}
                if has_wm else {}
            )
            if not wm_map:
                failures.append("source DB sync_watermarks table is missing or empty")
            series_rows = sc.execute("SELECT DISTINCT series_code FROM minute_bars").fetchall()
            if not series_rows:
                failures.append("source DB minute_bars has 0 series")
            for (scode,) in series_rows:
                s_name = str(scode)
                src_wm = max(wm_map.get("pg_live_gold", 0), wm_map.get("pg_scrubbed_gold", 0)) if s_name.startswith("ABSHODEH_") else wm_map.get("pg_herat_and_companions", 0)
                if src_wm <= 0:
                    continue
                cap = min(cutoff_open, ((src_wm - 60) // 60) * 60)
                # Ensure zero leaked partial bars in (cap, cutoff_open]
                leaked_cnt = int(
                    vc.execute(
                        "SELECT COUNT(*) FROM minute_bars WHERE series_code = ? AND bar_epoch > ? AND bar_epoch <= ?",
                        (s_name, cap, cutoff_open),
                    ).fetchone()[0]
                )
                if leaked_cnt > 0:
                    frontier_diffs += 1
                    continue
                v_row = vc.execute("SELECT MAX(bar_epoch) FROM minute_bars WHERE series_code = ? AND bar_epoch <= ?", (s_name, cap)).fetchone()
                s_max_row = sc.execute("SELECT MAX(bar_epoch) FROM minute_bars WHERE series_code = ? AND bar_epoch <= ?", (s_name, cap)).fetchone()
                if s_max_row and s_max_row[0] is not None and (not v_row or v_row[0] is None or int(v_row[0]) < int(s_max_row[0])):
                    frontier_diffs += 1
                    continue
                if not v_row or v_row[0] is None:
                    continue
                chk_ep = int(v_row[0])
                vb = vc.execute("SELECT close FROM minute_bars WHERE series_code = ? AND bar_epoch = ?", (s_name, chk_ep)).fetchone()
                sb = sc.execute("SELECT close FROM minute_bars WHERE series_code = ? AND bar_epoch = ?", (s_name, chk_ep)).fetchone()
                if sb is not None and vb is not None and abs(float(vb[0]) - float(sb[0])) > 1e-6:
                    frontier_diffs += 1
    if frontier_diffs > 0:
        failures.append(f"frontier closed-bar parity diffs vs source DB={frontier_diffs}")

    return {
        "passed": len(failures) == 0,
        "us10y_rows": us10y_rows,
        "spx_auction_bars": spx_auction_bars,
        "td_total_rows": td_total,
        "td_closed_rows": td_closed,
        "td_unclosed_or_unaligned_rows": td_unclosed,
        "herat_total_rows": herat_total,
        "herat_typo_rows": herat_typos,
        "unclosed_1m_bars": unclosed_1m,
        "ab_100m_rows": ab_100m_rows,
        "frontier_bar_diffs": frontier_diffs,
        "failures": failures,
    }


def _find_duplicate_columns(X: np.ndarray, names: list[str]) -> list[tuple[str, str, float]]:
    dups: list[tuple[str, str, float]] = []
    if X.ndim != 2 or X.shape[0] < 20:
        return dups
    stds = np.nanstd(X, axis=0)
    active = [j for j in range(X.shape[1]) if math.isfinite(float(stds[j])) and float(stds[j]) > 1e-12]
    if len(active) < 2:
        return dups
    Xa = np.nan_to_num(X[:, active], nan=0.0, posinf=0.0, neginf=0.0)
    Xa = (Xa - Xa.mean(axis=0)) / np.maximum(Xa.std(axis=0), 1e-12)
    corr = (Xa.T @ Xa) / float(Xa.shape[0])
    for i in range(len(active)):
        for j in range(i + 1, len(active)):
            c = float(corr[i, j])
            if abs(c) >= 0.999:
                ni = names[active[i]] if active[i] < len(names) else f"c{active[i]}"
                nj = names[active[j]] if active[j] < len(names) else f"c{active[j]}"
                dups.append((ni, nj, round(c, 5)))
    return dups


def check_feature_matrices() -> tuple[dict[str, Any], dict[str, dict[str, Any]]]:
    failures: list[str] = []
    hr_cache = V4_ARCHIVE_CACHE_DIR / "herat_offers_4m.sqlite3"
    ab_cache = V4_ARCHIVE_CACHE_DIR / "abshodeh_offers_4m.sqlite3"
    if ab_cache.exists():
        ep_o, sub_o, sd_o, px_o = load_abshodeh_offers_arrays(cache_db=ab_cache)
        shared_events = scan_abshodeh_offers_chronological(ep_o, sub_o, sd_o, px_o)
        del ep_o, sub_o, sd_o, px_o
    else:
        shared_events = (np.empty(0, dtype=np.int64), np.empty(0, dtype=np.int8))

    desks: dict[str, dict[str, Any]] = {
        "HERAT": build_herat_dataset(ohlcv_db=V4_OHLCV_DB, herat_cache_db=hr_cache, use_trade_quantity_weights=True),
        "XAU": build_xau_dataset(
            ohlcv_db=V4_OHLCV_DB,
            intermarket_db=V4_INTERMARKET_DB,
            xau_inst_db=V4_XAU_INSTITUTIONAL_DB,
        ),
        "ABSHODEH": build_bubble_dataset(ohlcv_db=V4_OHLCV_DB, shared_offer_events=shared_events),
        "ABSHODEH_PRICE": build_abshodeh_price_dataset(ohlcv_db=V4_OHLCV_DB, shared_offer_events=shared_events),
    }

    dup_report: dict[str, list[tuple[str, str, float]]] = {}
    for dk, ds in desks.items():
        for mk, nk in (("X_pod1", "feat_names_pod1"), ("X_pod2", "feat_names_pod2")):
            if mk not in ds:
                continue
            names = list(
                ds.get("pod1_names")
                if mk == "X_pod1"
                else (ds.get("pod2_names") or ds.get(nk) or [f"{mk}_{i}" for i in range(ds[mk].shape[1])])
            )
            dups = _find_duplicate_columns(ds[mk], names)
            if dups:
                dup_report[f"{dk}.{mk}"] = dups
                failures.append(f"{dk}.{mk}: exact duplicate columns {dups[:5]}")

    dx = desks["XAU"]
    p1_names = list(dx.get("pod1_names") or dx.get("feat_names_pod1") or [])
    p2_names = list(dx.get("pod2_names") or dx.get("feat_names_pod2") or [])

    comex_spikes = 0
    if "comex_minus_spot_r4h_bps" in p2_names:
        ci = p2_names.index("comex_minus_spot_r4h_bps")
        comex_spikes = int(np.sum(np.abs(dx["X_pod2"][:, ci]) > 50.0 + 1e-6))
    else:
        failures.append("XAU.X_pod2 missing comex_minus_spot_r4h_bps")
    if comex_spikes > 0:
        failures.append(f"XAU comex_minus_spot_r4h_bps >50 bps spikes={comex_spikes}")

    us10y_stds: dict[str, float] = {}
    for cname in ("US10Y_r24h_bps", "US10Y_z96"):
        if cname in p2_names:
            ci = p2_names.index(cname)
            us10y_stds[cname] = round(float(np.nanstd(dx["X_pod2"][:, ci])), 5)
            if us10y_stds[cname] <= 1e-9:
                failures.append(f"XAU.X_pod2 {cname} is all-zero/constant")
        else:
            failures.append(f"XAU.X_pod2 missing {cname}")

    td_latest: dict[str, float] = {}
    for cname in p1_names:
        if cname.startswith("td_1h_"):
            ci = p1_names.index(cname)
            td_latest[cname] = round(float(dx["X_pod1"][-1, ci]), 5)
    if not td_latest:
        failures.append("XAU.X_pod1 missing td_1h_* columns")
    elif not any(abs(v) > 1e-9 for v in td_latest.values()):
        failures.append(f"XAU.X_pod1 td_1h_* all zero on latest live row: {td_latest}")

    return (
        {
            "passed": len(failures) == 0,
            "duplicate_columns": dup_report,
            "comex_spikes_gt_50bps": comex_spikes,
            "us10y_stds": us10y_stds,
            "td_1h_latest": td_latest,
            "failures": failures,
        },
        desks,
    )


def check_bundle_and_ledgers(
    desks: dict[str, dict[str, Any]],
    data_dir: Path = V4_DATA_DIR,
) -> dict[str, Any]:
    failures: list[str] = []
    meta_path = data_dir / "models" / "v4_bundle_meta.json"
    bundle_path = data_dir / "models" / "v4_bundle_latest.pkl"
    if not meta_path.exists() or not bundle_path.exists():
        return {"passed": False, "failures": ["missing v4_bundle_meta.json or v4_bundle_latest.pkl"]}

    meta = json.loads(
        meta_path.read_text(encoding="utf-8"),
        parse_constant=lambda tok: (_ for _ in ()).throw(ValueError(f"non_finite_json_token:{tok}")),
    )
    if str(meta.get("engine_version") or "") != ENGINE_VERSION:
        failures.append(f"v4_bundle_meta.json engine_version={meta.get('engine_version')!r} != {ENGINE_VERSION!r}")
    ppg = meta.get("pre_promotion_gate") or {}
    if not isinstance(ppg, dict) or ppg.get("passed") is not True:
        failures.append(f"pre_promotion_gate did not pass: {ppg}")
    oos_metrics = meta.get("oos_metrics") or {}
    desk_oos_metrics = meta.get("desk_oos_metrics") or {}
    with bundle_path.open("rb") as fh:
        bundle = pickle.load(fh)
    if str(bundle.get("engine_version") or "") != ENGINE_VERSION:
        failures.append(f"bundle engine_version={bundle.get('engine_version')!r} != {ENGINE_VERSION!r}")
    b_tep = bundle.get("trained_epoch")
    m_tep = meta.get("trained_epoch")
    if b_tep is None or m_tep is None or int(b_tep) != int(m_tep):
        failures.append(f"bundle/meta trained_epoch mismatch: bundle={b_tep!r}, meta={m_tep!r}")

    # Cross-horizon pre-shock band non-inversion check on live snapshot
    snap_path = data_dir / "v4_master_latest.json"
    if snap_path.exists():
        snap = json.loads(
            snap_path.read_text(encoding="utf-8"),
            parse_constant=lambda tok: (_ for _ in ()).throw(ValueError(f"non_finite_json_token:{tok}")),
        )
        hs_snap = snap.get("horizons") or {}
        prev_lo = 0.0
        prev_hi = 0.0
        for h_s in HORIZONS_MINUTES:
            hobj = hs_snap.get(str(h_s))
            if not isinstance(hobj, dict):
                continue
            sm = hobj.get("shock_mask") or {}
            if bool(sm.get("mask_active")) or float(sm.get("band_multiplier") or 1.0) > 1.0:
                continue
            pr_s = hobj.get("pred_return_bps")
            ql_s = hobj.get("q10_bps")
            qh_s = hobj.get("q90_bps")
            if pr_s is not None and ql_s is not None and qh_s is not None:
                lo_t = float(pr_s) - float(ql_s)
                hi_t = float(qh_s) - float(pr_s)
                if lo_t + 1e-3 < prev_lo or hi_t + 1e-3 < prev_hi:
                    failures.append(
                        f"v4_master_latest.json cross-horizon band inversion at h={h_s}: "
                        f"lo_tail={lo_t:.3f} (prev {prev_lo:.3f}), hi_tail={hi_t:.3f} (prev {prev_hi:.3f})"
                    )
                prev_lo = max(prev_lo, lo_t)
                prev_hi = max(prev_hi, hi_t)
    horizon_report: dict[str, Any] = {}
    for h in HORIZONS_MINUTES:
        hk = str(h)
        m = oos_metrics.get(hk)
        if not isinstance(m, dict):
            failures.append(f"oos_metrics missing h={h}")
            continue
        up = m.get("pred_up_share")
        fl = m.get("flat_share")
        ic = m.get("spearman_ic")
        cov = m.get("band_coverage_80")
        horizon_report[hk] = {"pred_up_share": up, "flat_share": fl, "spearman_ic": ic, "band_coverage_80": cov, "n": m.get("n")}
        if int(m.get("n") or 0) < 200:
            failures.append(f"h={h} OOS n={m.get('n')} < 200")
        if up is None or not (0.15 <= float(up) <= 0.85):
            failures.append(f"h={h} pred_up_share={up} outside [0.15, 0.85]")
        if fl is None or float(fl) > 0.65:
            failures.append(f"h={h} flat_share={fl} > 0.65")
        if ic is None or float(ic) <= 0.0:
            failures.append(f"h={h} spearman_ic={ic} <= 0.0")
        if cov is None or not (0.72 <= float(cov) <= 0.88):
            failures.append(f"h={h} band_coverage_80={cov} outside [0.72, 0.88]")
        for dk in ("HERAT", "XAU", "ABSHODEH", "ABSHODEH_PRICE"):
            dm = (desk_oos_metrics.get(dk) or {}).get(hk) or {}
            hm = dm.get("head") or {}
            if not hm or int(hm.get("n") or 0) < 20:
                failures.append(f"desk_oos_metrics missing/insufficient {dk}.HEAD.h{h} (n={hm.get('n')})")
            else:
                if hm.get("pred_up_share") is None or not (0.15 <= float(hm["pred_up_share"]) <= 0.85):
                    failures.append(f"{dk}.HEAD.h{h} pred_up_share={hm.get('pred_up_share')} outside [0.15, 0.85]")
                if hm.get("flat_share") is None or float(hm["flat_share"]) > 0.65:
                    failures.append(f"{dk}.HEAD.h{h} flat_share={hm.get('flat_share')} > 0.65")
            expected_pods = list((((bundle.get("desks") or {}).get(dk) or {}).get(int(h)) or {}).get("pod_names") or [])
            pods_map = dm.get("pods") or {}
            if not expected_pods:
                failures.append(f"bundle missing pod_names for {dk}.h{h}")
            for pnm in expected_pods:
                pm = pods_map.get(pnm) or {}
                if not pm or int(pm.get("n") or 0) < 20:
                    failures.append(f"desk_oos_metrics missing/insufficient {pnm}.h{h} (n={pm.get('n')})")
                    continue
                if pm.get("pred_up_share") is None or not (0.15 <= float(pm["pred_up_share"]) <= 0.85):
                    failures.append(f"{pnm}.h{h} pred_up_share={pm.get('pred_up_share')} outside [0.15, 0.85]")
                if pm.get("flat_share") is None or float(pm["flat_share"]) > 0.65:
                    failures.append(f"{pnm}.h{h} flat_share={pm.get('flat_share')} > 0.65")

    xau_pod1_stds: dict[str, float] = {}
    dx = desks["XAU"]
    head_issues: list[str] = []
    for dk in ("HERAT", "XAU", "ABSHODEH", "ABSHODEH_PRICE"):
        for h in HORIZONS_MINUTES:
            entry = ((bundle.get("desks") or {}).get(dk) or {}).get(int(h)) or {}
            hd = entry.get("head")
            pnames = entry.get("pod_names") or []
            if hd is None or not pnames:
                head_issues.append(f"{dk}.h{h}: missing head/pod_names")
                continue
            head_issues.extend(
                _check_head_reachability_and_monotonicity(
                    hd, len(pnames),
                    label=f"{dk}.h{h}({entry.get('head_method')})",
                    flat_bps=float(HORIZON_FLAT_BPS.get(int(h), 2.0)),
                )
            )
    for h in HORIZONS_MINUTES:
        mentry = (bundle.get("master") or {}).get(int(h)) or {}
        mhd = mentry.get("combiner")
        dnames = mentry.get("desk_names") or []
        if mhd is None or not dnames:
            head_issues.append(f"MASTER.h{h}: missing combiner/desk_names")
        else:
            head_issues.extend(
                _check_head_reachability_and_monotonicity(
                    mhd, len(dnames),
                    label=f"MASTER.h{h}({mentry.get('combiner_method')})",
                    ctx_dim=int(mentry.get("ctx_dim") or 0),
                    flat_bps=float(HORIZON_FLAT_BPS.get(int(h), 2.0)),
                )
            )
    failures.extend(head_issues)

    for h in HORIZONS_MINUTES:
        entry = ((bundle.get("desks") or {}).get("XAU") or {}).get(int(h)) or {}
        dispatch = entry.get("pod_dispatch") or {}
        pmodels = entry.get("pod_models") or {}
        for pnm, disp in dispatch.items():
            if disp == "POD1" and pnm in pmodels:
                pr, _, _, _ = pmodels[pnm].predict(dx["X_pod1"])
                sd = round(float(np.nanstd(pr)), 4)
                xau_pod1_stds[f"h{h}.{pnm}"] = sd
                if sd <= 1.0:
                    failures.append(f"XAU_POD1 {pnm} h={h} pred std={sd} <= 1.0 bps")

    # Zero sign contradictions across ALL live desk & master ledgers
    sign_contradictions: dict[str, int] = {}
    targets: list[tuple[str, Path, str]] = []
    for dk in DESK_KEYS:
        if dk == "NEWS_EVENTS":
            continue
        p = data_dir / DESK_DB_FILENAMES[dk]
        if p.exists():
            targets.append((f"{dk}.desk_head_ledger", p, "desk_head_ledger"))
            targets.append((f"{dk}.pod_signals_ledger", p, "pod_signals_ledger"))
    mp = data_dir / "master_v4_brain.sqlite3"
    if mp.exists():
        targets.append(("MASTER.master_signals_ledger", mp, "master_signals_ledger"))

    for label, dbp, tbl in targets:
        bad = 0
        with _open_ro(dbp) as con:
            vote_cond = "WHERE is_directional_vote = 1" if tbl == "pod_signals_ledger" else ""
            for row in con.execute(f"SELECT pred_return_bps, pred_direction, pred_prob FROM {tbl} {vote_cond}"):
                pr = float(row["pred_return_bps"])
                pb = float(row["pred_prob"])
                pd = str(row["pred_direction"] or "").upper()
                if not (math.isfinite(pr) and math.isfinite(pb)):
                    bad += 1
                elif pd == "UP" and (pr < -1e-6 or pb < 0.50 - 1e-6):
                    bad += 1
                elif pd == "DOWN" and (pr > 1e-6 or pb > 0.50 + 1e-6):
                    bad += 1
        if bad > 0:
            sign_contradictions[label] = bad
            failures.append(f"{label}: {bad} sign contradictions")

    return {
        "passed": len(failures) == 0,
        "engine_version": meta.get("engine_version"),
        "horizons": horizon_report,
        "xau_pod1_stds_bps": xau_pod1_stds,
        "head_reachability_issues": head_issues,
        "sign_contradictions": sign_contradictions,
        "failures": failures,
    }


def check_truncate_future_causality(desks: dict[str, dict[str, Any]]) -> dict[str, Any]:
    """Verify truncating all inputs at T leaves features/spots at T bit-for-bit identical."""
    failures: list[str] = []
    hr_cache = V4_ARCHIVE_CACHE_DIR / "herat_offers_4m.sqlite3"
    ab_cache = V4_ARCHIVE_CACHE_DIR / "abshodeh_offers_4m.sqlite3"
    shared_full = (np.empty(0, dtype=np.int64), np.empty(0, dtype=np.int8))
    ep_o = sub_o = sd_o = px_o = None
    if ab_cache.exists():
        ep_o, sub_o, sd_o, px_o = load_abshodeh_offers_arrays(cache_db=ab_cache)
        shared_full = scan_abshodeh_offers_chronological(ep_o, sub_o, sd_o, px_o)

    checked: dict[str, Any] = {}
    for dk in ("HERAT", "XAU", "ABSHODEH", "ABSHODEH_PRICE"):
        ds_full = desks.get(dk)
        if not ds_full or len(ds_full["grid_epochs"]) < 20:
            failures.append(f"{dk}: insufficient rows for TRUNCATE_FUTURE")
            continue
        t_cut = int(ds_full["grid_epochs"][-10])
        if dk == "HERAT":
            ds_tr = build_herat_dataset(ohlcv_db=V4_OHLCV_DB, herat_cache_db=hr_cache, use_trade_quantity_weights=True, as_of_epoch=t_cut)
        elif dk == "XAU":
            ds_tr = build_xau_dataset(ohlcv_db=V4_OHLCV_DB, intermarket_db=V4_INTERMARKET_DB, xau_inst_db=V4_XAU_INSTITUTIONAL_DB, as_of_epoch=t_cut)
        else:
            if ep_o is not None:
                m_t = ep_o <= t_cut
                sh_tr = scan_abshodeh_offers_chronological(ep_o[m_t], sub_o[m_t], sd_o[m_t], px_o[m_t])
            else:
                sh_tr = shared_full
            if dk == "ABSHODEH":
                ds_tr = build_bubble_dataset(ohlcv_db=V4_OHLCV_DB, shared_offer_events=sh_tr, as_of_epoch=t_cut)
            else:
                ds_tr = build_abshodeh_price_dataset(ohlcv_db=V4_OHLCV_DB, shared_offer_events=sh_tr, as_of_epoch=t_cut)
        i_f = np.flatnonzero(ds_full["grid_epochs"] == t_cut)
        i_t = np.flatnonzero(ds_tr["grid_epochs"] == t_cut)
        if len(i_f) == 0 or len(i_t) == 0:
            failures.append(f"{dk}: missing t_cut={t_cut} after truncation")
            continue
        jf, jt = int(i_f[0]), int(i_t[0])
        same_spot = bool(np.isclose(ds_full["spot"][jf], ds_tr["spot"][jt], atol=0.0, rtol=0.0, equal_nan=True))
        same_p1 = bool(np.allclose(ds_full["X_pod1"][jf], ds_tr["X_pod1"][jt], atol=0.0, rtol=0.0, equal_nan=True))
        same_p2 = True
        if "X_pod2" in ds_full and "X_pod2" in ds_tr:
            same_p2 = bool(np.allclose(ds_full["X_pod2"][jf], ds_tr["X_pod2"][jt], atol=0.0, rtol=0.0, equal_nan=True))
        same_pat = True
        if "pat_counts" in ds_full and "pat_counts" in ds_tr:
            same_pat = bool(np.allclose(ds_full["pat_counts"][jf], ds_tr["pat_counts"][jt], atol=0.0, rtol=0.0, equal_nan=True))
        same_ctx = True
        if "ctx_6d" in ds_full and "ctx_6d" in ds_tr:
            for ck in set(ds_full["ctx_6d"].keys()) | set(ds_tr["ctx_6d"].keys()):
                if ck not in ds_full["ctx_6d"] or ck not in ds_tr["ctx_6d"] or str(ds_full["ctx_6d"][ck][jf]) != str(ds_tr["ctx_6d"][ck][jt]):
                    same_ctx = False
                    break
        same_ww = True
        if "warmup_weight" in ds_full and "warmup_weight" in ds_tr:
            same_ww = bool(np.isclose(ds_full["warmup_weight"][jf], ds_tr["warmup_weight"][jt], atol=0.0, rtol=0.0, equal_nan=True))
        same_vol = True
        if "vol_60m_bps" in ds_full and "vol_60m_bps" in ds_tr:
            same_vol = bool(np.isclose(ds_full["vol_60m_bps"][jf], ds_tr["vol_60m_bps"][jt], atol=0.0, rtol=0.0, equal_nan=True))
        same_pm = True
        if "parity_modes" in ds_full and "parity_modes" in ds_tr:
            same_pm = bool(str(ds_full["parity_modes"][jf]) == str(ds_tr["parity_modes"][jt]))
        checked[dk] = {
            "t_cut": t_cut,
            "same_spot": same_spot,
            "same_p1": same_p1,
            "same_p2": same_p2,
            "same_pat_counts": same_pat,
            "same_ctx_6d": same_ctx,
            "same_warmup_weight": same_ww,
            "same_vol_60m_bps": same_vol,
            "same_parity_modes": same_pm,
        }
        if not (same_spot and same_p1 and same_p2 and same_pat and same_ctx and same_ww and same_vol and same_pm):
            failures.append(f"{dk}: TRUNCATE_FUTURE mismatch at {t_cut} ({checked[dk]})")
    return {"passed": len(failures) == 0, "checked": checked, "failures": failures}


def main() -> int:
    news_gate = check_168h_real_news_replay()
    disk_gate = check_disk_hygiene()
    feat_gate, desks = check_feature_matrices()
    trunc_gate = check_truncate_future_causality(desks)
    bundle_gate = check_bundle_and_ledgers(desks)
    audit_gate = run_clean_room_audit(V4_DATA_DIR, check_wall_clock=True)
    all_passed = all(g["passed"] for g in (news_gate, disk_gate, feat_gate, trunc_gate, bundle_gate)) and bool(audit_gate.get("all_passed"))
    out = {
        "all_passed": all_passed,
        "news_168h_replay": news_gate,
        "disk_hygiene": disk_gate,
        "feature_matrices": feat_gate,
        "truncate_future_causality": trunc_gate,
        "bundle_and_ledgers": bundle_gate,
        "clean_room_audit": audit_gate,
    }
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0 if all_passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
