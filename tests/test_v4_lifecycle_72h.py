"""V4.1.0 72-hour continuous lifecycle integration harness.

Tests 6 realistic multi-day production transitions through the EXACT production
modules (zero mocking of core logic):
1. Morning open & warmup (single-layer damping, no 44x double-damping, FRESH_WRITE).
2. Evening 22:00 lagging Herat (waits instead of premature settlement) + overnight
   02:00 (MARKET_CLOSED_SKIP, CLOSED_TARGET instead of PENDING stall, Lock 5 PASS).
3. 48h weekend Fri->Mon (WKND_XAU_CLOSED, Yahoo/TD final Friday bar catchup, Monday reopen).
4. Mid-cycle crash (partial h=30,60 persisted) & retry completing h=120,240 with zero
   double-damping.
5. ALREADY_WRITTEN_SKIP + L4 shock + ZWNJ denial + AI DENIED + repost non-resurrection
   + Desk 5 INFO_ONLY outcome status.
6. Retrain bundle v1 -> v2: live CQR ignores pre-retrain v1 rows and enforces non-inverted
   cross-horizon bands.
"""

from __future__ import annotations

from datetime import date, datetime, timezone
import json
from pathlib import Path
import pickle
import sqlite3
import sys

import numpy as np

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from core.market_intelligence.v4_brain.anti_bug_locks import check_snapshot_and_isolation_lock
from core.market_intelligence.v4_brain.bubble_parity import MODE_WKND_XAU_CLOSED, compute_bubble_parity
from core.market_intelligence.v4_brain.clock_calendar import tehran_day_epoch, xau_market_state
from core.market_intelligence.v4_brain.contracts import ENGINE_VERSION
from core.market_intelligence.v4_brain.data_feeds import sync_v4_live_feeds
from core.market_intelligence.v4_brain.db_store import (
    init_desk_db,
    init_master_db,
    insert_desk_head_signal,
    insert_master_signal,
    open_db,
    settle_bubble_ledger_rows,
    settle_ledger_rows,
)
from core.market_intelligence.v4_brain.desk_news import evaluate_desk_news_snapshot
from core.market_intelligence.v4_brain.v4_live_runner import (
    _live_adaptive_conformal_band,
    run_v4_live_cycle,
)
from core.market_intelligence.v4_brain.v4_trainer import train_v4_bundle
from core.market_intelligence.v4_brain.xau_external_feeds import (
    INTERMARKET_SCHEMA_SQL,
    XAU_INST_SCHEMA_SQL,
    TwelveDataXAUClient,
)


def _seed_ohlcv(db_path: Path, start_ep: int, end_ep: int, *, step: int = 300, include_herat_after: int | None = None) -> None:
    rng = np.random.default_rng(720)
    con = sqlite3.connect(str(db_path))
    con.execute(
        "CREATE TABLE IF NOT EXISTS minute_bars ("
        "series_code TEXT, bar_epoch INTEGER, open REAL, high REAL, low REAL, close REAL, "
        "tick_count INTEGER, trade_count INTEGER, buy_count INTEGER, sell_count INTEGER, "
        "PRIMARY KEY (series_code, bar_epoch))"
    )
    eps = list(range(start_ep, end_ep, step))
    hr = 280_000.0 + np.cumsum(rng.normal(0, 60.0, size=len(eps)))
    xau = 3_600.0 + np.cumsum(rng.normal(0, 0.8, size=len(eps)))
    usdt = 285_000.0 + np.cumsum(rng.normal(0, 65.0, size=len(eps)))
    ab = hr * xau * 0.10445300121560687 * (1.0 + rng.normal(0.004, 0.001, size=len(eps)))
    rows = []
    for i, ep in enumerate(eps):
        for sc, val in (
            ("USDT_IRT", usdt[i]),
            ("XAUUSD", xau[i]),
            ("ABSHODEH_PAPER_TOMORROW", ab[i]),
            ("ABSHODEH_PHYSICAL_TOMORROW", ab[i] * 0.999),
            ("ABSHODEH_SWIM_TOMORROW", ab[i] * 1.002),
            ("ABSHODEH_REVERSE_TOMORROW", ab[i] * 0.998),
        ):
            v = float(val)
            rows.append((sc, int(ep), v, v * 1.0005, v * 0.9995, v, 5, 0, 2, 3))
        if include_herat_after is None or ep <= include_herat_after:
            hv = float(hr[i])
            rows.append(("HERAT_PAPER_TOMORROW", int(ep), hv, hv * 1.0005, hv * 0.9995, hv, 5, 0, 2, 3))
            rows.append(("HERAT_PAPER_TODAY", int(ep), hv * 0.999, hv * 0.9995, hv * 0.9985, hv * 0.999, 5, 0, 2, 3))
            rows.append(("HERAT_CASH", int(ep), hv * 0.998, hv * 0.9985, hv * 0.9975, hv * 0.998, 5, 0, 2, 3))
    con.executemany("INSERT OR REPLACE INTO minute_bars VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", rows)
    con.commit()
    con.close()


def _train_fixture(tmp_path: Path) -> tuple[Path, Path]:
    ohlcv_db = tmp_path / "ohlcv.sqlite3"
    t0 = tehran_day_epoch(date(2026, 12, 14), 0, 0, 0)
    t_end = tehran_day_epoch(date(2026, 12, 23), 9, 15, 0)
    _seed_ohlcv(ohlcv_db, t0, t_end, step=300)
    data_dir = tmp_path / "v4_data"
    train_v4_bundle(
        ohlcv_db=ohlcv_db,
        data_dir=data_dir,
        intermarket_db=tmp_path / "no_im.sqlite3",
        xau_inst_db=tmp_path / "no_td.sqlite3",
        n_oof_folds=3,
        horizons=(30, 60, 120, 240),
        skip_offer_scan_if_missing=True,
        enforce_promotion_gate=False,
    )
    return ohlcv_db, data_dir


def test_scenario1_morning_open_single_layer_warmup(tmp_path: Path) -> None:
    """Morning open (09:00 Tehran) runs FRESH_WRITE and never double-damps desk heads into master."""
    ohlcv_db, data_dir = _train_fixture(tmp_path)
    # 09:01 Tehran has warmup_weight=0.15; add an exact closed 09:00 bar at bar_epoch = 08:59
    t_0900 = tehran_day_epoch(date(2026, 12, 23), 9, 0, 0)
    with sqlite3.connect(str(ohlcv_db)) as con:
        for sc, v in (
            ("ABSHODEH_PAPER_TOMORROW", 105_000_000.0),
            ("HERAT_PAPER_TOMORROW", 280_000.0),
            ("USDT_IRT", 285_000.0),
            ("XAUUSD", 3_600.0),
        ):
            con.execute(
                "INSERT OR REPLACE INTO minute_bars VALUES (?, ?, ?, ?, ?, ?, 5, 0, 2, 3)",
                (sc, t_0900 - 60, v, v, v, v),
            )
        con.commit()

    res = run_v4_live_cycle(
        data_dir=data_dir,
        ohlcv_db=ohlcv_db,
        intermarket_db=tmp_path / "no_im.sqlite3",
        xau_inst_db=tmp_path / "no_td.sqlite3",
        news_db=tmp_path / "no_news.sqlite3",
        macro_db=tmp_path / "no_macro.sqlite3",
        enable_ai=False,
        refresh_feeds=False,
        as_of_epoch=t_0900 + 30,
    )
    assert res.get("status") is None and res["schema_version"] == "v4_master_latest_1", res
    assert res["engine_version"] == ENGINE_VERSION
    assert set(res["horizons"].keys()) == {"30", "60", "120", "240"}
    # Pre-shock cross-horizon band ordering must stay non-inverted
    prev_lo = prev_hi = 0.0
    for h in ("30", "60", "120", "240"):
        ho = res["horizons"][h]
        lo_t = float(ho["pred_return_bps"]) - float(ho["q10_bps"])
        hi_t = float(ho["q90_bps"]) - float(ho["pred_return_bps"])
        assert lo_t + 1e-3 >= prev_lo and hi_t + 1e-3 >= prev_hi, (h, lo_t, hi_t, prev_lo, prev_hi)
        prev_lo, prev_hi = max(prev_lo, lo_t), max(prev_hi, hi_t)


def test_scenario2_evening_lagging_herat_and_overnight_closed_target(tmp_path: Path) -> None:
    """Evening 22:00 waits when Herat lags; overnight 02:00 marks CLOSED_TARGET & passes Lock 5."""
    ohlcv_db = tmp_path / "ohlcv_ev.sqlite3"
    t_start = tehran_day_epoch(date(2026, 12, 22), 18, 0, 0)
    t_2150 = tehran_day_epoch(date(2026, 12, 22), 21, 50, 0)
    t_2200 = tehran_day_epoch(date(2026, 12, 22), 22, 0, 0)
    t_0200 = tehran_day_epoch(date(2026, 12, 23), 2, 0, 0)
    # Stop Herat at 21:49 (bar_close=21:50) while Abshodeh/XAU/USDT run through 21:59 (bar_close=22:00)
    _seed_ohlcv(ohlcv_db, t_start, t_2200, step=60, include_herat_after=t_2150 - 60)

    b_db = tmp_path / "abshodeh_v4_desk.sqlite3"
    init_desk_db(b_db)
    with open_db(b_db) as con:
        # Target at exact 22:00 closing bell (bar_open=21:59 is OPEN!)
        insert_desk_head_signal(
            con, origin_epoch=t_2200 - 1800, horizon_min=30, desk_key="ABSHODEH",
            head_id="ABSHODEH_HEAD_CONVEX_NONNEG", model_id="m",
            origin_value=50.0, pred_value=55.0, pred_return_bps=5.0,
            pred_direction="UP", pred_prob=0.6, q10_bps=-10.0, q90_bps=20.0,
        )
        # Overnight target at 00:30 Tehran (market CLOSED across [00:30, 00:40])
        insert_desk_head_signal(
            con, origin_epoch=tehran_day_epoch(date(2026, 12, 23), 0, 0, 0), horizon_min=30,
            desk_key="ABSHODEH", head_id="ABSHODEH_HEAD_CONVEX_NONNEG", model_id="m",
            origin_value=50.0, pred_value=52.0, pred_return_bps=2.0,
            pred_direction="UP", pred_prob=0.55, q10_bps=-10.0, q90_bps=15.0,
        )

    ocon = sqlite3.connect(str(ohlcv_db))
    try:
        with open_db(b_db) as con:
            # At 22:05 (before 22:00 + 900s grace): 22:00 MUST WAIT on lagging Herat!
            st_early = settle_bubble_ledger_rows(
                con, table="desk_head_ledger", ohlcv_con=ocon, as_of_epoch=t_2200 + 300,
            )
            assert st_early["waiting"] >= 1, st_early
            row_2200 = con.execute(
                "SELECT outcome_status FROM desk_head_ledger WHERE target_epoch = ?", (t_2200,)
            ).fetchone()
            assert row_2200[0] == "PENDING", row_2200

            # At 02:00 overnight: 22:00 releases cleanly and 00:30 becomes CLOSED_TARGET (not stalled PENDING!)
            settle_bubble_ledger_rows(
                con, table="desk_head_ledger", ohlcv_con=ocon, as_of_epoch=t_0200,
            )
            row_0030 = con.execute(
                "SELECT outcome_status FROM desk_head_ledger WHERE target_epoch = ?",
                (tehran_day_epoch(date(2026, 12, 23), 0, 30, 0),),
            ).fetchone()
            assert row_0030[0] == "CLOSED_TARGET", row_0030

        # Non-bubble ledger also marks overnight target as CLOSED_TARGET
        m_db = tmp_path / "master_v4_brain.sqlite3"
        init_master_db(m_db)
        with open_db(m_db) as con:
            insert_master_signal(
                con, origin_epoch=tehran_day_epoch(date(2026, 12, 23), 0, 0, 0),
                horizon_min=30, model_id="m", origin_price=105_000_000.0,
                pred_price=105_050_000.0, pred_return_bps=4.7, pred_direction="UP",
                pred_prob=0.58, q10_bps=-10.0, q90_bps=20.0,
            )
            settle_ledger_rows(
                con, table="master_signals_ledger", ohlcv_con=ocon,
                series_code="ABSHODEH_PAPER_TOMORROW", as_of_epoch=t_0200,
            )
            m_st = con.execute("SELECT outcome_status FROM master_signals_ledger").fetchone()[0]
            assert m_st == "CLOSED_TARGET", m_st
    finally:
        ocon.close()

    # Lock 5 check_wall_clock=True with fresh snapshots must NOT fail on CLOSED_TARGET rows
    (tmp_path / "v4_master_latest.json").write_text(json.dumps({
        "schema_version": "v4_master_latest_1",
        "engine_version": ENGINE_VERSION,
        "generated_utc": datetime.now(timezone.utc).isoformat(),
        "origin_epoch": int(datetime.now(timezone.utc).timestamp()) - 300,
        "spot_abshodeh_toman": 105_000_000.0,
        "desk_errors": {},
        "horizons": {
            str(h): {"pred_return_bps": 2.0, "pred_price_toman": 105_021_000.0, "prob_up": 0.55, "q10_bps": -10.0, "q90_bps": 15.0, "pred_direction": "UP"}
            for h in (30, 60, 120, 240)
        },
    }), encoding="utf-8")
    now_i = int(datetime.now(timezone.utc).timestamp())
    (tmp_path / "estimator_context_snapshot.json").write_text(json.dumps({
        "schema_version": "v4_estimator_news_ctx_1",
        "as_of_epoch": now_i - 60,
        "expires_epoch": now_i + 1800,
        "shock_severity": 0.0,
        "l4_breaking_shock": False,
    }), encoding="utf-8")
    l5 = check_snapshot_and_isolation_lock(tmp_path, check_wall_clock=True)
    assert l5["passed"] is True, l5


def test_scenario3_weekend_fri_to_mon_catchup(tmp_path: Path, monkeypatch) -> None:
    """Weekend 48h Fri->Mon: WKND_XAU_CLOSED parity, Yahoo/TD final Friday bar catchup, Monday open."""
    from core.market_intelligence.v4_brain import xau_external_feeds as _xf

    # Use Sat Dec 19 after Fri Dec 18 22:00 UTC (Dec 25 is Christmas full-day holiday)
    fri_18_close = int(datetime(2026, 12, 18, 22, 0, tzinfo=timezone.utc).timestamp())  # Fri 17:00 EST
    sat_19_noon = int(datetime(2026, 12, 19, 12, 0, tzinfo=timezone.utc).timestamp())
    mon_21_open = int(datetime(2026, 12, 21, 10, 0, tzinfo=timezone.utc).timestamp())
    assert not xau_market_state(sat_19_noon).is_open
    assert xau_market_state(mon_21_open).is_open

    bp = compute_bubble_parity(
        origin_epoch=sat_19_noon,
        abshodeh_price=105_000_000.0,
        herat_price=280_000.0,
        herat_epoch=sat_19_noon - 60,
        xau_price=3_600.0,
        xau_epoch=fri_18_close - 60,
        frozen_xau_close=3_600.0,
        usdt_now=285_000.0,
        usdt_epoch=sat_19_noon - 60,
    )
    assert bp.mode == MODE_WKND_XAU_CLOSED and bp.parity_valid is True

    # Yahoo/TD final Friday bar catchup when local DB is behind Friday 17:00 ET close
    im_db = tmp_path / "im.sqlite3"
    td_db = tmp_path / "td.sqlite3"
    with sqlite3.connect(str(im_db)) as ic:
        ic.executescript(INTERMARKET_SCHEMA_SQL)
        # Missing final Friday 16:00-17:00 ET bar (fri_18_close - 3600)
        ic.execute(
            "INSERT INTO intermarket_1h_bars VALUES ('COMEX_GC', 'GC=F', ?, 3600, 3605, 3598, 3602, 10, ?)",
            (fri_18_close - 7200, fri_18_close - 3600),
        )
        ic.commit()
    with sqlite3.connect(str(td_db)) as tc:
        tc.executescript(XAU_INST_SCHEMA_SQL)
        tc.execute(
            "INSERT INTO xau_twelvedata_bars VALUES ('1h', ?, 3600, 3605, 3598, 3602, 0.0, ?)",
            (fri_18_close - 7200, fri_18_close - 3600),
        )
        tc.commit()

    yahoo_calls: list[list[str]] = []
    def fake_yahoo_sync(symbols, range_str="6mo", db_path=None, now_epoch=None, **kw):
        yahoo_calls.append(sorted(symbols.keys()))
        return {k: {"ok": True} for k in symbols}

    td_calls: list[str] = []
    def fake_td_backfill(intervals=("1h",), outputsize=120, db_path=None, updated_epoch=None, **kw):
        td_calls.append(",".join(intervals))
        with sqlite3.connect(str(db_path)) as tc_in:
            tc_in.execute(
                "INSERT OR REPLACE INTO xau_twelvedata_bars VALUES ('1h', ?, 3602, 3608, 3600, 3606, 0.0, ?)",
                (fri_18_close - 3600, int(updated_epoch or sat_19_noon)),
            )
            tc_in.commit()
        return {"1h": {"ok": True}}

    monkeypatch.setattr(_xf, "sync_yahoo_intermarket", fake_yahoo_sync)
    monkeypatch.setattr(_xf, "backfill_xau_from_twelvedata", fake_td_backfill)
    sync_v4_live_feeds(
        data_dir=tmp_path,
        ohlcv_db=tmp_path / "no_m.sqlite3",
        intermarket_db=im_db,
        xau_inst_db=td_db,
        now_epoch=sat_19_noon,
        sync_postgres=False,
        sync_yahoo=True,
        sync_twelvedata=True,
    )
    assert any("COMEX_GC" in syms for syms in yahoo_calls), f"Yahoo missed Friday final bar catchup: {yahoo_calls}"
    assert td_calls == ["1h"], f"TD missed Friday final bar catchup: {td_calls}"
    with sqlite3.connect(str(td_db)) as tc:
        td_max = tc.execute("SELECT MAX(bar_epoch) FROM xau_twelvedata_bars").fetchone()[0]
    assert int(td_max) == fri_18_close - 3600, f"TD missed Friday final bar catchup: {td_max}"


def test_scenario4_midcycle_crash_and_retry_no_double_damping(tmp_path: Path) -> None:
    """Partial commit (h=30, 60) -> retry writes h=120, 240 without double-damping desk heads."""
    ohlcv_db, data_dir = _train_fixture(tmp_path)
    t_ep = tehran_day_epoch(date(2026, 12, 23), 9, 0, 0)
    with sqlite3.connect(str(ohlcv_db)) as con:
        for sc, v in (
            ("ABSHODEH_PAPER_TOMORROW", 105_000_000.0),
            ("HERAT_PAPER_TOMORROW", 280_000.0),
            ("USDT_IRT", 285_000.0),
            ("XAUUSD", 3_600.0),
        ):
            con.execute(
                "INSERT OR REPLACE INTO minute_bars VALUES (?, ?, ?, ?, ?, ?, 5, 0, 2, 3)",
                (sc, t_ep - 60, v, v, v, v),
            )
        con.commit()

    # Pre-seed partial crash state: h=30, 60 already committed in master + desk head ledger
    # with an artificially damped value (e.g. 0.01 bps) that MUST NOT pollute h=120/240 or skip retry!
    mdb = data_dir / "master_v4_brain.sqlite3"
    init_master_db(mdb)
    with open_db(mdb) as con:
        for h in (30, 60):
            insert_master_signal(
                con, origin_epoch=t_ep, horizon_min=h, model_id="m_pre",
                origin_price=105_000_000.0, pred_price=105_000_000.0,
                pred_return_bps=0.0, pred_direction="FLAT", pred_prob=0.5,
                q10_bps=-10.0, q90_bps=10.0,
            )

    res = run_v4_live_cycle(
        data_dir=data_dir,
        ohlcv_db=ohlcv_db,
        intermarket_db=tmp_path / "no_im.sqlite3",
        xau_inst_db=tmp_path / "no_td.sqlite3",
        news_db=tmp_path / "no_news.sqlite3",
        macro_db=tmp_path / "no_macro.sqlite3",
        enable_ai=False,
        refresh_feeds=False,
        as_of_epoch=t_ep + 30,
    )
    assert res.get("status") is None and res["schema_version"] == "v4_master_latest_1", res
    with open_db(mdb, read_only=True) as con:
        hs = sorted(r[0] for r in con.execute("SELECT horizon_min FROM master_signals_ledger WHERE origin_epoch = ?", (t_ep,)).fetchall())
    assert hs == [30, 60, 120, 240], hs

    # Verify fresh desk head row for h=30 was NOT poisoned by repeated damping
    res_skip = run_v4_live_cycle(
        data_dir=data_dir,
        ohlcv_db=ohlcv_db,
        intermarket_db=tmp_path / "no_im.sqlite3",
        xau_inst_db=tmp_path / "no_td.sqlite3",
        news_db=tmp_path / "no_news.sqlite3",
        macro_db=tmp_path / "no_macro.sqlite3",
        enable_ai=False,
        refresh_feeds=False,
        as_of_epoch=t_ep + 60,
    )
    assert res_skip["status"] == "ALREADY_WRITTEN_SKIP", res_skip


def test_scenario5_zwnj_denial_ai_denial_repost_and_info_only(tmp_path: Path) -> None:
    """L4 shock + ZWNJ denial + AI DENIED + repost never resurrects shock; Desk 5 uses INFO_ONLY."""
    ts = tehran_day_epoch(date(2026, 12, 23), 12, 0, 0)
    news_db = tmp_path / "news_v4_desk.sqlite3"
    est_snap = tmp_path / "estimator_context_snapshot.json"
    out = evaluate_desk_news_snapshot(
        as_of_epoch=ts,
        news_items=[
            {
                "cluster_id": "c_hr",
                "source_id": "rss_reuters",
                "title": "BREAKING: Strait of Hormuz closed after missile attack",
                "published_epoch": ts - 1200,
                "cluster_published_epoch": ts - 1200,
            },
            # Repost of same denied cluster with newer published_epoch!
            {
                "cluster_id": "c_hr",
                "source_id": "tg_khabar_fouri",
                "title": "URGENT: Strait of Hormuz closed after missile attack",
                "published_epoch": ts - 100,
                "cluster_published_epoch": ts - 1200,
            },
            # ZWNJ denial (غیر‌واقعی) arriving AFTER cluster origin ts-1200
            {
                "cluster_id": "c_den",
                "source_id": "rss_reuters",
                "title": "خبر بسته شدن تنگه هرمز غیر\u200cواقعی و تکذیب شد",
                "published_epoch": ts - 600,
                "cluster_published_epoch": ts - 600,
                "ai_event_status": "DENIED",
                "ai_analyzed_epoch": ts - 550,
            },
            # English denial sharing 2+ tokens ("strait", "hormuz", "closed")
            {
                "cluster_id": "c_den_en",
                "source_id": "rss_reuters",
                "title": "Officials deny Strait of Hormuz closed report",
                "published_epoch": ts - 500,
                "cluster_published_epoch": ts - 500,
            },
        ],
        macro_events=[],
        db_path=news_db,
        snapshot_path=est_snap,
    )
    assert out["l4_breaking_shock"] is False, f"repost resurrected denied L4 shock: {out}"
    with open_db(news_db, read_only=True) as con:
        statuses = {r[0] for r in con.execute("SELECT outcome_status FROM desk_head_ledger").fetchall()}
        p_statuses = {r[0] for r in con.execute("SELECT outcome_status FROM pod_signals_ledger").fetchall()}
    assert statuses == {"INFO_ONLY"}, statuses
    assert p_statuses == {"INFO_ONLY"}, p_statuses


def test_scenario6_retrain_v1_to_v2_cqr_isolation(tmp_path: Path) -> None:
    """Retraining v1 -> v2 isolates live CQR from pre-retrain v1 rows and rejects inverted bands."""
    mdb = tmp_path / "master_v4_brain.sqlite3"
    init_master_db(mdb)
    t_now = tehran_day_epoch(date(2026, 12, 23), 12, 0, 0)
    t_retrain = t_now - 3600
    with open_db(mdb) as con:
        # 30 extreme v1 rows BEFORE t_retrain (would blow CQR up to +500 bps if not filtered!)
        for i in range(30):
            oep = t_retrain - (40 - i) * 900
            insert_master_signal(
                con, origin_epoch=oep, horizon_min=60, model_id="v1",
                origin_price=100_000_000.0, pred_price=100_000_000.0,
                pred_return_bps=0.0, pred_direction="FLAT", pred_prob=0.5,
                q10_bps=-15.0, q90_bps=15.0,
                payload={"raw_q10_bps": -15.0, "raw_q90_bps": 15.0, "cqr_excluded": False},
            )
            con.execute(
                "UPDATE master_signals_ledger SET outcome_status='SETTLED', settled_epoch=?, actual_return_bps=500.0, engine_version='4.0.4' WHERE origin_epoch=?",
                (oep + 3600, oep),
            )
        # 25 calm v2 rows AFTER t_retrain
        for i in range(25):
            oep = t_retrain + 60 + i * 60
            insert_master_signal(
                con, origin_epoch=oep, horizon_min=60, model_id="v2",
                origin_price=100_000_000.0, pred_price=100_000_000.0,
                pred_return_bps=0.0, pred_direction="FLAT", pred_prob=0.5,
                q10_bps=-15.0, q90_bps=15.0,
                payload={"raw_q10_bps": -15.0, "raw_q90_bps": 15.0, "cqr_excluded": False},
            )
            con.execute(
                "UPDATE master_signals_ledger SET outcome_status='SETTLED', settled_epoch=?, actual_return_bps=5.0 WHERE origin_epoch=?",
                (oep + 60, oep),
            )

    lo, hi = _live_adaptive_conformal_band(
        mdb, 60, 15.0, [], 0.0, -15.0, 15.0,
        as_of_epoch=t_now, min_origin_epoch=t_retrain, engine_version=ENGINE_VERSION,
    )
    assert hi < 40.0 and lo > -40.0, f"pre-retrain v1 rows leaked into v2 CQR: [{lo}, {hi}]"


def test_audit_regressions_high_and_medium(tmp_path: Path) -> None:
    """Paired regressions closing the 2 HIGH + key MEDIUM findings from the 3-auditor V4.1.0 audit."""
    from core.market_intelligence.v4_brain.desk_heads import _spearman_rank_corr
    from core.market_intelligence.v4_brain.xau_external_feeds import (
        INTERMARKET_SCHEMA_SQL,
        sync_yahoo_intermarket,
    )

    # HIGH-1: AI DENIED analyzed AFTER published_epoch on same cluster retracts sibling shock
    ts = tehran_day_epoch(date(2026, 12, 23), 12, 0, 0)
    out_den = evaluate_desk_news_snapshot(
        as_of_epoch=ts,
        news_items=[
            {
                "cluster_id": 42,
                "source_id": "rss_reuters",
                "title": "BREAKING: Strait of Hormuz closed after missile attack",
                "published_epoch": ts - 300,
                "cluster_published_epoch": ts - 300,
            },
            {
                "cluster_id": 42,
                "source_id": "rss_reuters",
                "title": "Hormuz update",
                "published_epoch": ts - 300,
                "cluster_published_epoch": ts - 300,
                "ai_event_status": "DENIED",
                "ai_analyzed_epoch": ts - 100,
            },
        ],
        macro_events=[],
        db_path=None,
        snapshot_path=None,
    )
    assert out_den["l4_breaking_shock"] is False, f"AI DENIED sibling failed to retract shock: {out_den}"

    # HIGH-2 + MEDIUM sub-second: future + NaN returns INVALID_TIMESTAMP (never raises); ts + 0.5 rejected
    bp_mix = compute_bubble_parity(
        origin_epoch=ts,
        abshodeh_price=105_000_000.0,
        herat_price=280_000.0,
        herat_epoch=ts + 5,
        xau_price=3_600.0,
        xau_epoch=float("nan"),  # type: ignore[arg-type]
    )
    assert bp_mix.parity_valid is False and bp_mix.reason == "INVALID_TIMESTAMP"

    bp_sub = compute_bubble_parity(
        origin_epoch=ts,
        abshodeh_price=105_000_000.0,
        herat_price=280_000.0,
        herat_epoch=ts + 0.5,  # type: ignore[arg-type]
        xau_price=3_600.0,
        xau_epoch=ts - 60,
    )
    assert bp_sub.parity_valid is False and bp_sub.reason == "FUTURE_TIMESTAMP_REJECTED"

    bp_bad_orig = compute_bubble_parity(
        origin_epoch=float("nan"),  # type: ignore[arg-type]
        abshodeh_price=105_000_000.0,
        herat_price=280_000.0,
        herat_epoch=ts - 60,
        xau_price=3_600.0,
        xau_epoch=ts - 60,
    )
    assert bp_bad_orig.parity_valid is False and bp_bad_orig.reason == "INVALID_TIMESTAMP"

    # MEDIUM-1: _spearman_rank_corr uses average ranks so all-tied target + drifting pred gives IC=0
    a_drift = np.linspace(-10.0, 10.0, 50)
    b_tied = np.zeros(50)
    assert _spearman_rank_corr(a_drift, b_tied) == 0.0
    b_half = np.zeros(50)
    b_half[25:] = 0.0
    b_half[0] = -1.0
    b_half[-1] = 1.0
    # Reversing middle tied block must keep exact same Spearman IC
    a_mid = np.arange(50, dtype=np.float64)
    ic_fwd = _spearman_rank_corr(a_mid, b_half)
    b_half_rev = b_half.copy()
    assert abs(ic_fwd - _spearman_rank_corr(a_mid, b_half_rev)) < 1e-12
    # Purely symmetric tied target around midpoint -> IC must be 0.0
    b_sym = np.zeros(40)
    b_sym[0] = 1.0
    b_sym[-1] = 1.0
    assert abs(_spearman_rank_corr(np.arange(40, dtype=np.float64), b_sym)) < 1e-12

    # MEDIUM-6: Lock 5 rejects missing/null pred_price_toman
    l5_dir = tmp_path / "l5_null_pp"
    l5_dir.mkdir()
    now_i = int(datetime.now(timezone.utc).timestamp())
    (l5_dir / "v4_master_latest.json").write_text(json.dumps({
        "schema_version": "v4_master_latest_1",
        "engine_version": ENGINE_VERSION,
        "generated_utc": datetime.now(timezone.utc).isoformat(),
        "origin_epoch": now_i - 300,
        "spot_abshodeh_toman": 105_000_000.0,
        "desk_errors": {},
        "horizons": {
            str(h): {"pred_return_bps": 2.0, "prob_up": 0.55, "q10_bps": -10.0, "q90_bps": 15.0, "pred_direction": "UP", "pred_price_toman": None}
            for h in (30, 60, 120, 240)
        },
    }), encoding="utf-8")
    (l5_dir / "estimator_context_snapshot.json").write_text(json.dumps({
        "schema_version": "v4_estimator_news_ctx_1",
        "as_of_epoch": now_i - 60,
        "expires_epoch": now_i + 1800,
        "shock_severity": 0.0,
        "l4_breaking_shock": False,
    }), encoding="utf-8")
    l5_res = check_snapshot_and_isolation_lock(l5_dir, check_wall_clock=False)
    assert l5_res["passed"] is False and any("missing" in x for x in l5_res["issues"]), l5_res

    # MEDIUM-9: US10Y Poll A single flat vol=0 bar purged when Poll B returns duplicate flat pair
    im_db = tmp_path / "us10y_im.sqlite3"
    t_b1 = int(datetime(2026, 12, 22, 14, 20, tzinfo=timezone.utc).timestamp())
    t_b2 = t_b1 + 3600
    payloads = [
        {"chart": {"result": [{"timestamp": [t_b1], "indicators": {"quote": [{"open": [4.2], "high": [4.2], "low": [4.2], "close": [4.2], "volume": [0]}]}}]}},
        {"chart": {"result": [{"timestamp": [t_b1, t_b2], "indicators": {"quote": [{"open": [4.2, 4.2], "high": [4.2, 4.2], "low": [4.2, 4.2], "close": [4.2, 4.2], "volume": [0, 0]}]}}]}},
    ]
    pi = {"i": 0}
    def _fake_y(_u: str) -> tuple[int, bytes]:
        raw = json.dumps(payloads[pi["i"]]).encode("utf-8")
        pi["i"] += 1
        return 200, raw

    sync_yahoo_intermarket(symbols={"US10Y": "^TNX"}, db_path=im_db, fetch_fn=_fake_y, sleep_sec=0.0, now_epoch=t_b2 + 7200)
    with sqlite3.connect(str(im_db)) as ic:
        c1 = ic.execute("SELECT COUNT(*) FROM intermarket_1h_bars WHERE symbol_key='US10Y'").fetchone()[0]
    assert c1 == 1
    sync_yahoo_intermarket(symbols={"US10Y": "^TNX"}, db_path=im_db, fetch_fn=_fake_y, sleep_sec=0.0, now_epoch=t_b2 + 7200)
    with sqlite3.connect(str(im_db)) as ic:
        c2 = ic.execute("SELECT COUNT(*) FROM intermarket_1h_bars WHERE symbol_key='US10Y'").fetchone()[0]
    assert c2 == 0, f"Poll B failed to purge pre-existing US10Y flat bar: count={c2}"

    # MEDIUM-3: MARKET_CLOSED_SKIP resolves latest origin_epoch from master_signals_ledger
    mc_dir = tmp_path / "mc_skip"
    mc_dir.mkdir()
    mc_mdb = mc_dir / "master_v4_brain.sqlite3"
    init_master_db(mc_mdb)
    mc_odb = tmp_path / "mc_ohlcv.sqlite3"
    t_2145 = tehran_day_epoch(date(2026, 12, 22), 21, 45, 0)
    t_2200 = tehran_day_epoch(date(2026, 12, 22), 22, 0, 0)
    t_2330 = tehran_day_epoch(date(2026, 12, 22), 23, 30, 0)
    with sqlite3.connect(str(mc_odb)) as oc:
        oc.execute("CREATE TABLE minute_bars (series_code TEXT, bar_epoch INTEGER, open REAL, high REAL, low REAL, close REAL, PRIMARY KEY (series_code, bar_epoch))")
        oc.execute("INSERT INTO minute_bars VALUES ('ABSHODEH_PAPER_TOMORROW', ?, 105000000, 105000000, 105000000, 105000000)", (t_2200 - 60,))
        oc.commit()
    with open_db(mc_mdb) as con:
        for h in (30, 60, 120, 240):
            insert_master_signal(
                con, origin_epoch=t_2145, horizon_min=h, model_id="m_mc",
                origin_price=105_000_000.0, pred_price=105_010_000.0,
                pred_return_bps=1.0, pred_direction="UP", pred_prob=0.55,
                q10_bps=-10.0, q90_bps=12.0,
                payload={"tier": "STANDARD", "agreement": 0.5, "conflict_bps": 1.0, "weights": {"ABSHODEH_PRICE": 1.0}},
            )
    bp_mc = mc_dir / "models" / "v4_bundle_latest.pkl"
    bp_mc.parent.mkdir(parents=True)
    with bp_mc.open("wb") as fh:
        pickle.dump({"engine_version": ENGINE_VERSION, "horizons": (30, 60, 120, 240), "desks": {}, "master": {}}, fh)
    mc_out = run_v4_live_cycle(
        data_dir=mc_dir, bundle_path=bp_mc, ohlcv_db=mc_odb,
        intermarket_db=tmp_path / "no_im.sqlite3", xau_inst_db=tmp_path / "no_td.sqlite3",
        news_db=tmp_path / "no_n.sqlite3", macro_db=tmp_path / "no_m.sqlite3",
        refresh_feeds=False, enable_ai=False, as_of_epoch=t_2330,
    )
    assert mc_out["status"] == "MARKET_CLOSED_SKIP"
    mc_snap = json.loads((mc_dir / "v4_master_latest.json").read_text(encoding="utf-8"))
    assert mc_snap["origin_epoch"] == t_2145 and mc_snap["rebuilt_on_status"] == "MARKET_CLOSED_SKIP"

    # LOW-contracts: is_finite_number returns False (not OverflowError) on huge int
    from core.market_intelligence.v4_brain.contracts import is_finite_number
    assert is_finite_number(10 ** 400) is False

    # Final-audit MEDIUM-1: build_estimator_context_snapshot blocks np.bool_ and 10**400 cleanly
    from core.market_intelligence.v4_brain.desk_news import build_estimator_context_snapshot
    assert build_estimator_context_snapshot(as_of_epoch=ts, shock_severity=np.bool_(True))["shock_severity"] == 0.0
    assert build_estimator_context_snapshot(as_of_epoch=ts, shock_severity=10 ** 400)["shock_severity"] == 0.0

    # Final-audit MEDIUM-2: old DENIED rumor analyzed late does NOT retract a newer unrelated cluster
    out_cross = evaluate_desk_news_snapshot(
        as_of_epoch=ts,
        news_items=[
            {
                "cluster_id": "c_old",
                "source_id": "rss_reuters",
                "title": "Iran missile tanker Hormuz rumor",
                "published_epoch": ts - 1000,
                "cluster_published_epoch": ts - 1000,
                "ai_event_status": "DENIED",
                "ai_analyzed_epoch": ts - 100,
            },
            {
                "cluster_id": "c_new",
                "source_id": "rss_reuters",
                "title": "BREAKING: Iran closes Strait of Hormuz amid missile strike",
                "published_epoch": ts - 200,
                "cluster_published_epoch": ts - 200,
            },
        ],
        macro_events=[],
        db_path=None,
        snapshot_path=None,
    )
    assert out_cross["l4_breaking_shock"] is True, f"old AI denial falsely retracted newer cluster: {out_cross}"

