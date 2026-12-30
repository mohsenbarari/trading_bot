"""Phase 1 tests for V4.1 external feeds, Desk 5 news & hygiene, and 1m aggregation."""

from __future__ import annotations

import json
from pathlib import Path
import sqlite3
import sys

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from core.market_intelligence.v4_brain.data_feeds import aggregate_ticks_to_1m_bars
from core.market_intelligence.v4_brain.desk_news import (
    compute_anti_desensitization_floor,
    detect_denial_before_dedup,
    evaluate_desk_news_snapshot,
    macro_release_state_at,
    pre_ai_hygiene_filter,
    resolve_news_domain,
    shock_mask_for_horizon,
)
from core.market_intelligence.v4_brain.xau_external_feeds import (
    TwelveDataXAUClient,
    upsert_yahoo_intermarket_bars,
)


def test_twelvedata_client_budget_and_fail_open(tmp_path: Path) -> None:
    unconf = TwelveDataXAUClient(api_key="")
    r0 = unconf.fetch_time_series()
    assert not r0["ok"] and r0["status"] == "UNCONFIGURED"

    calls = 0

    def fake_get(_url: str) -> tuple[int, bytes]:
        nonlocal calls
        calls += 1
        data = {
            "status": "ok",
            "values": [
                {
                    "datetime": "2026-12-28 10:00:00",
                    "open": "3600.0",
                    "high": "3602.0",
                    "low": "3599.5",
                    "close": "3601.5",
                    "volume": "12",
                }
            ],
        }
        return 200, json.dumps(data).encode("utf-8")

    t_now = 1_798_452_000.0
    client = TwelveDataXAUClient(
        api_key="DUMMY_KEY_FOR_TEST",
        max_per_minute=2,
        max_per_day=5,
        fetch_fn=fake_get,
        budget_db_path=tmp_path / "budget.sqlite3",
        clock_fn=lambda: t_now,
    )
    assert client.fetch_time_series()["ok"]
    assert client.fetch_time_series()["ok"]
    # 3rd call inside same minute must be blocked by budget guard
    r3 = client.fetch_time_series()
    assert not r3["ok"] and r3["status"] == "BUDGET_EXCEEDED"
    assert calls == 2


def test_yahoo_intermarket_upsert_preserves_older_history(tmp_path: Path) -> None:
    dbp = tmp_path / "intermarket.sqlite3"
    upsert_yahoo_intermarket_bars(
        symbol_key="DXY",
        yahoo_ticker="DX-Y.NYB",
        bars=[{"bar_epoch": 1_700_000_000, "open": 104.0, "high": 104.2, "low": 103.8, "close": 104.1, "volume": 10}],
        db_path=dbp,
    )
    upsert_yahoo_intermarket_bars(
        symbol_key="DXY",
        yahoo_ticker="DX-Y.NYB",
        bars=[{"bar_epoch": 1_790_000_000, "open": 102.0, "high": 102.3, "low": 101.9, "close": 102.2, "volume": 12}],
        db_path=dbp,
    )
    con = sqlite3.connect(str(dbp))
    count = con.execute("SELECT COUNT(*) FROM intermarket_1h_bars WHERE symbol_key='DXY'").fetchone()[0]
    con.close()
    assert count == 2  # older history preserved!


def test_desk5_fixes_domain_plurals_denial_exact_release_and_hygiene(tmp_path: Path) -> None:
    # 1. Domain no longer defaults global English news to IRAN
    assert resolve_news_domain("rss_unknown", "Fed signals two rate cuts next year") == "GLOBAL"

    # 2. Denial detected before dedup & plural regexes
    assert detect_denial_before_dedup("Official denies missile strikes reported earlier")
    assert compute_anti_desensitization_floor("New US sanctions target oil exports") >= 0.80
    # V4.0.1 Guardrail 0: denials must cap floor <= 0.25 and never arm L4 shock.
    assert compute_anti_desensitization_floor("Denial of ceasefire talks collapse", is_denial=True) <= 0.25

    # 3. Exact macro release minute (delta_ep == 0) is INCLUDED (fixes V3.5 bug!)
    # Uses live DB importance enum RED_TIER1 (never fake "HIGH").
    ev_ep = 1_798_450_000
    mstate = macro_release_state_at(
        [{"event_id": "cpi1", "country": "US", "title_en": "CPI YoY", "importance": "RED_TIER1", "event_epoch": ev_ep}],
        as_of_epoch=ev_ep,
    )
    assert mstate["in_release_window"] is True
    assert len(mstate["active_post_events"]) == 1

    # 4. Priority tg_tahliil_farzad keshik/closure must be kept
    dec_farzad = pre_ai_hygiene_filter(
        {"source_id": "tg_tahliil_farzad", "title": "شعب کشیک بانک ها فردا باز هستند و پله فردا تعطیل است"}
    )
    assert dec_farzad.keep_for_ai and dec_farzad.is_keshik and dec_farzad.is_settlement_shift

    # 5. Sports noise dropped
    dec_noise = pre_ai_hygiene_filter(
        {"source_id": "tg_khabar_fouri", "title": "نتیجه بازی پرسپولیس و استقلال در لیگ برتر فوتبال"}
    )
    assert not dec_noise.keep_for_ai

    # 6. 30m/60m shock mask rule & standardized DB + estimator snapshot write
    assert shock_mask_for_horizon(30, l4_breaking_shock=True, active_macro_release=False)["mask_active"] is True
    assert shock_mask_for_horizon(60, l4_breaking_shock=True, active_macro_release=False)["mask_active"] is True
    assert shock_mask_for_horizon(120, l4_breaking_shock=True, active_macro_release=False)["mask_active"] is False

    out_db = tmp_path / "news_v4_desk.sqlite3"
    out_snap = tmp_path / "estimator_context_snapshot.json"
    res = evaluate_desk_news_snapshot(
        as_of_epoch=ev_ep,
        news_items=[
            {"source_id": "tg_tahliil_farzad", "title": "شعب کشیک بانک ها فردا فعال است", "published_epoch": ev_ep - 60},
            {"source_id": "rss_cbi", "title": "اعلام زمان حراج سکه در مرکز مبادله", "published_epoch": ev_ep - 60},
            {"source_id": "rss_gnews_global_macro", "title": "New US sanctions hit tankers", "published_epoch": ev_ep - 60},
        ],
        macro_events=[{"event_id": "cpi1", "country": "US", "title_en": "CPI", "importance": "RED_TIER1", "event_epoch": ev_ep}],
        db_path=out_db,
        snapshot_path=out_snap,
    )
    assert res["keshik_banks_active"] is True
    assert res["cbi_coin_auction_flag"] is True
    assert res["l4_breaking_shock"] is True
    assert res["herat_settlement_regime"] == "NORMAL"  # Tehran keshik does NOT shift Herat!
    assert out_db.exists() and out_snap.exists()


def test_aggregate_ticks_to_1m_bars() -> None:
    bars = aggregate_ticks_to_1m_bars(
        [
            (600, "BUY", 100_000_000.0),
            (620, "SELL", 100_200_000.0),
            (640, "BUY", 100_100_000.0),
        ],
        series_code="ABSHODEH_REVERSE_TOMORROW",
    )
    assert len(bars) == 1
    assert bars[0][0] == "ABSHODEH_REVERSE_TOMORROW"
    assert bars[0][2] == 100_000_000.0
    assert bars[0][3] == 100_200_000.0
    assert bars[0][5] == 100_100_000.0
    assert bars[0][8] == 2 and bars[0][9] == 1
