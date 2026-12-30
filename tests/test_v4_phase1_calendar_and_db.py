"""Phase 1 invariant & unit tests for V4.0 contracts, calendar, DB schema, and parity."""

from __future__ import annotations

from datetime import date, datetime, timezone
import math
from pathlib import Path
import sqlite3
import sys

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from core.market_intelligence.v4_brain.bubble_parity import (
    MODE_FRI_AM_EST_HERAT,
    MODE_HERAT_MISSING,
    MODE_HERAT_SILENCE_EST,
    MODE_NORMAL,
    MODE_WKND_XAU_CLOSED,
    compute_bubble_parity,
)
from core.market_intelligence.v4_brain.clock_calendar import (
    TEHRAN_TZ,
    NY_TZ,
    abshodeh_market_state,
    find_herat_warmup_anchor,
    good_friday,
    gregorian_to_jalali,
    herat_market_state,
    safe_log_return_bps,
    tehran_clock_fields,
    tehran_day_epoch,
    xau_is_live_halted,
    xau_market_state,
)
from core.market_intelligence.v4_brain.contracts import (
    DESK_KEYS,
    ENGINE_VERSION,
    HORIZONS_MINUTES,
    PARITY_FACTOR,
    is_valid_price,
)
from core.market_intelligence.v4_brain.db_store import (
    init_desk_db,
    init_master_db,
    insert_desk_head_signal,
    insert_market_state,
    insert_pod_signal,
    log_desk_audit,
    open_db,
    prune_audit_log,
    settle_ledger_rows,
)


def test_jalali_conversion_and_tehran_clock_fields() -> None:
    assert gregorian_to_jalali(2026, 3, 21) == (1405, 1, 1)
    assert gregorian_to_jalali(2026, 12, 28) == (1405, 10, 7)
    # 2026-12-28 is Monday -> Jalali weekday 2 (Doshanbeh)
    ep = tehran_day_epoch(date(2026, 12, 28), 14, 30)
    clk = tehran_clock_fields(ep)
    assert clk["tehran_hour"] == 14
    assert clk["tehran_minute"] == 30
    assert clk["jalali_weekday"] == 2
    assert clk["jalali_date"] == "1405-10-07"


def test_herat_hours_friday_closed_am_and_dynamic_warmup() -> None:
    # Monday 2026-12-28: S1_3TAB / S2_2TAB / S3_TOM_USDT
    mon = date(2026, 12, 28)
    assert not herat_market_state(tehran_day_epoch(mon, 7, 59)).is_open
    assert herat_market_state(tehran_day_epoch(mon, 10, 0)).session == "S1_3TAB"
    assert herat_market_state(tehran_day_epoch(mon, 14, 0)).session == "S2_2TAB"
    assert herat_market_state(tehran_day_epoch(mon, 18, 0)).session == "S3_TOM_USDT"
    assert not herat_market_state(tehran_day_epoch(mon, 22, 0)).is_open

    # Dynamic warmup starts from k=3 print after 07:50
    prints = [
        tehran_day_epoch(mon, 7, 55),
        tehran_day_epoch(mon, 8, 1),
        tehran_day_epoch(mon, 8, 4),  # 3rd active print -> anchor
        tehran_day_epoch(mon, 8, 10),
    ]
    anchor = find_herat_warmup_anchor(prints, mon, is_friday=False, k_prints=3)
    assert anchor == tehran_day_epoch(mon, 8, 4)
    st_warm = herat_market_state(tehran_day_epoch(mon, 8, 10), recent_print_epochs=prints)
    assert st_warm.phase == "MORNING_WARMUP_SOFT"
    assert st_warm.warmup_weight == 0.25
    st_after = herat_market_state(tehran_day_epoch(mon, 8, 19), recent_print_epochs=prints)
    assert st_after.phase == "OPEN"
    assert st_after.warmup_weight == 1.0

    # Friday 2026-12-25: morning closed, 13:00-22:00 open
    fri = date(2026, 12, 25)
    assert not herat_market_state(tehran_day_epoch(fri, 10, 0)).is_open
    assert not herat_market_state(tehran_day_epoch(fri, 12, 59)).is_open
    st_fri = herat_market_state(tehran_day_epoch(fri, 15, 0))
    assert st_fri.is_open
    assert st_fri.session == "S3_FRI_TOM_USDT"


def test_abshodeh_friday_open_warmup_and_intraday_reopen() -> None:
    fri = date(2026, 12, 25)
    assert not abshodeh_market_state(tehran_day_epoch(fri, 8, 59)).is_open
    w1 = abshodeh_market_state(tehran_day_epoch(fri, 9, 1))
    assert w1.is_open and w1.warmup_weight == 0.15 and w1.suppress_burst is True
    w2 = abshodeh_market_state(tehran_day_epoch(fri, 9, 3))
    assert w2.is_open and w2.warmup_weight == 0.50 and w2.suppress_burst is False
    w3 = abshodeh_market_state(tehran_day_epoch(fri, 11, 0))
    assert w3.is_open and w3.session == "S0_FRI_AM" and w3.warmup_weight == 1.0

    # Intraday reopen after >120s pause gives 30s damping
    ep_reopen = tehran_day_epoch(fri, 14, 0, 0)
    r1 = abshodeh_market_state(ep_reopen, last_print_epoch=ep_reopen - 180)
    assert r1.phase == "INTRADAY_REOPEN" and r1.warmup_weight == 0.50 and r1.suppress_burst is True
    r2 = abshodeh_market_state(ep_reopen + 20, reopen_anchor_epoch=ep_reopen)
    assert r2.phase == "INTRADAY_REOPEN"
    r3 = abshodeh_market_state(ep_reopen + 35, reopen_anchor_epoch=ep_reopen)
    assert r3.phase == "OPEN" and r3.warmup_weight == 1.0


def test_xau_calendar_maintenance_holidays_dst_and_silence_guard() -> None:
    # Daily maintenance 17:00-17:59 ET closed
    ep_maint = int(datetime(2026, 12, 15, 17, 30, tzinfo=NY_TZ).timestamp())
    assert not xau_market_state(ep_maint).is_open
    assert xau_market_state(ep_maint).reason == "DAILY_MAINTENANCE_17_18_ET"

    # Good Friday 2026 is April 3
    assert good_friday(2026) == date(2026, 4, 3)
    ep_gf = int(datetime(2026, 4, 3, 10, 0, tzinfo=NY_TZ).timestamp())
    assert not xau_market_state(ep_gf).is_open

    # Dec 24 early close 13:45 ET
    ep_xmas_eve_open = int(datetime(2026, 12, 24, 13, 30, tzinfo=NY_TZ).timestamp())
    ep_xmas_eve_closed = int(datetime(2026, 12, 24, 14, 0, tzinfo=NY_TZ).timestamp())
    assert xau_market_state(ep_xmas_eve_open).is_open
    assert xau_market_state(ep_xmas_eve_open).warmup_weight == 1.0
    assert not xau_market_state(ep_xmas_eve_closed).is_open

    # Feed silence guard (>900s)
    ep_norm = int(datetime(2026, 12, 15, 10, 0, tzinfo=NY_TZ).timestamp())
    assert xau_market_state(ep_norm).session == "S3_LDN_NY_OVERLAP"
    assert not xau_is_live_halted(ep_norm, ep_norm - 300)
    assert xau_is_live_halted(ep_norm, ep_norm - 1200)


def test_sanity_guards_and_gap_safe_returns() -> None:
    # V4.0.1 anti-bug-loop: 100,000,000 Toman is a real Abshodeh level, NOT a banned sentinel.
    assert is_valid_price("ABSHODEH", 100_000_000)
    assert not is_valid_price("ABSHODEH", 999_000_000)
    assert not is_valid_price("ABSHODEH", 100)
    assert not is_valid_price("HERAT", -1)
    assert not is_valid_price("XAU", float("nan"))
    assert is_valid_price("HERAT", 285_000)
    assert is_valid_price("XAU", 3600.0)
    ret_100m = safe_log_return_bps(105_000_000, 100_000_000)
    assert ret_100m is not None and abs(ret_100m - math.log(1.05) * 10_000.0) < 1e-6
    assert safe_log_return_bps(110.0, 100.0, prev_epoch=0, now_epoch=10_000, max_gap_sec=900) is None
    ret = safe_log_return_bps(101.0, 100.0, prev_epoch=0, now_epoch=60, max_gap_sec=900)
    assert ret is not None and abs(ret - math.log(1.01) * 10_000.0) < 1e-6


def test_identical_4_table_desk_schema_gates_and_settlement(tmp_path: Path) -> None:
    expected_tables = {"desk_audit_log", "desk_head_ledger", "market_state_grid", "pod_signals_ledger"}
    for dk in DESK_KEYS:
        dbp = tmp_path / f"{dk.lower()}.sqlite3"
        init_desk_db(dbp)
        with open_db(dbp, read_only=True) as con:
            tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")}
            assert tables == expected_tables

    master_db = tmp_path / "master.sqlite3"
    init_master_db(master_db)

    # Create mock 1m OHLCV store for settlement (h=30, 60, 120, 240)
    ohlcv_db = tmp_path / "ohlcv.sqlite3"
    ocon = sqlite3.connect(str(ohlcv_db))
    ocon.execute(
        "CREATE TABLE minute_bars (series_code TEXT, bar_epoch INTEGER, open REAL, high REAL, low REAL, close REAL, tick_count INTEGER, trade_count INTEGER, buy_count INTEGER, sell_count INTEGER)"
    )
    origin_ep = tehran_day_epoch(date(2026, 12, 28), 10, 0)
    for m in range(0, 250):
        px = 280_000.0 + m * 20.0
        ocon.execute(
            "INSERT INTO minute_bars VALUES (?, ?, ?, ?, ?, ?, 10, 0, 5, 5)",
            ("HERAT_PAPER_TOMORROW", origin_ep + m * 60, px, px + 100.0, px - 50.0, px),
        )
    ocon.commit()

    herat_db = tmp_path / "herat.sqlite3"
    with open_db(herat_db) as con:
        # Out-of-bounds spot must be rejected
        with pytest.raises(ValueError):
            insert_market_state(
                con, origin_epoch=origin_ep, desk_key="HERAT", session="S1_3TAB",
                is_open=True, warmup_phase="OPEN", warmup_weight=1.0, spot_value=999_000_000
            )
        # NaN return must be rejected
        with pytest.raises(ValueError):
            insert_pod_signal(
                con, origin_epoch=origin_ep, horizon_min=60, desk_key="HERAT",
                pod_id="P1", model_id="m1", pred_return_bps=float("nan"),
                pred_direction="UP", pred_prob=0.6
            )

        insert_market_state(
            con, origin_epoch=origin_ep, desk_key="HERAT", session="S1_3TAB",
            is_open=True, warmup_phase="OPEN", warmup_weight=1.0, spot_value=280_000.0
        )
        for h in HORIZONS_MINUTES:
            insert_pod_signal(
                con, origin_epoch=origin_ep, horizon_min=h, desk_key="HERAT",
                pod_id="HERAT_POD1", model_id="v4_test", origin_value=280_000.0,
                pred_value=282_000.0, pred_return_bps=50.0, pred_direction="UP",
                pred_prob=0.70, q10_bps=-50.0, q90_bps=300.0,
            )
            insert_desk_head_signal(
                con, origin_epoch=origin_ep, horizon_min=h, desk_key="HERAT",
                head_id="HERAT_HEAD", model_id="v4_head", origin_value=280_000.0,
                pred_return_bps=50.0, pred_direction="UP", pred_prob=0.70,
                q10_bps=-50.0, q90_bps=300.0,
            )

        # Audit log retention prune (30 days)
        log_desk_audit(con, desk_key="HERAT", level="INFO", event_code="OLD", message="old", ts_epoch=origin_ep - 35 * 86_400)
        log_desk_audit(con, desk_key="HERAT", level="INFO", event_code="NEW", message="new", ts_epoch=origin_ep)
        pruned = prune_audit_log(con, "desk_audit_log", now_epoch=origin_ep)
        assert pruned == 1

        res = settle_ledger_rows(
            con, table="pod_signals_ledger", ohlcv_con=ocon,
            series_code="HERAT_PAPER_TOMORROW", as_of_epoch=origin_ep + 245 * 60,
        )
        assert res["settled"] == 4
        rows = con.execute("SELECT horizon_min, outcome_status, direction_hit, inside_band, path_max_bps, path_min_bps, engine_version FROM pod_signals_ledger ORDER BY horizon_min").fetchall()
        assert len(rows) == 4
        for r in rows:
            assert r["outcome_status"] == "SETTLED"
            assert r["direction_hit"] == 1
            assert r["inside_band"] == 1
            assert r["path_max_bps"] > 0
            assert r["engine_version"] == ENGINE_VERSION
    ocon.close()


def test_bubble_parity_4_modes_and_smooth_friday_transition() -> None:
    herat_base = 285_000.0
    xau_base = 3_600.0
    implied = herat_base * xau_base * PARITY_FACTOR
    ab_base = implied * 1.005  # +50 bps bubble

    # 1. NORMAL (Monday afternoon Tehran)
    ep_mon = tehran_day_epoch(date(2026, 12, 28), 15, 0)
    r1 = compute_bubble_parity(
        origin_epoch=ep_mon, abshodeh_price=ab_base,
        herat_price=herat_base, herat_epoch=ep_mon - 30,
        xau_price=xau_base, xau_epoch=ep_mon - 30,
    )
    assert r1.mode == MODE_NORMAL and r1.parity_valid and abs(r1.bubble_bps - 50.0) < 0.1

    # 2. FRI_AM_EST_HERAT (Friday 10:00 Tehran)
    ep_fri_am = tehran_day_epoch(date(2026, 12, 18), 10, 0)
    r2 = compute_bubble_parity(
        origin_epoch=ep_fri_am, abshodeh_price=ab_base,
        herat_price=herat_base, herat_epoch=ep_fri_am - 12 * 3600,
        xau_price=xau_base, xau_epoch=ep_fri_am - 30,
        usdt_now=295_000.0, usdt_epoch=ep_fri_am - 30,
        usdt_at_last_herat=290_000.0,
    )
    assert r2.mode == MODE_FRI_AM_EST_HERAT and r2.parity_valid
    assert r2.herat_used > herat_base  # beta=0.25 positive USDT move

    # Smooth transition on Friday 13:02
    ep_fri_pm = tehran_day_epoch(date(2026, 12, 18), 13, 2)
    r2b = compute_bubble_parity(
        origin_epoch=ep_fri_pm, abshodeh_price=ab_base,
        herat_price=288_000.0, herat_epoch=ep_fri_pm - 10,
        xau_price=xau_base, xau_epoch=ep_fri_pm - 20,
        usdt_now=295_000.0, usdt_epoch=ep_fri_pm - 20,
        usdt_at_last_herat=290_000.0,
        prev_herat_anchor=herat_base,
        usdt_at_prev_herat=290_000.0,
        first_fri_herat_epoch=tehran_day_epoch(date(2026, 12, 18), 13, 0),
        blend_window_sec=300,
    )
    assert r2b.parity_valid and 0.0 < r2b.blend_alpha < 1.0

    # 3. WKND_XAU_CLOSED (Saturday afternoon) with separate PAXG feature
    ep_sat = tehran_day_epoch(date(2026, 12, 19), 14, 0)
    r3 = compute_bubble_parity(
        origin_epoch=ep_sat, abshodeh_price=ab_base,
        herat_price=herat_base, herat_epoch=ep_sat - 30,
        xau_price=None, xau_epoch=ep_sat - 86_400,
        frozen_xau_close=xau_base,
        paxg_now=3_636.0, paxg_at_xau_close=3_600.0,
    )
    assert r3.mode == MODE_WKND_XAU_CLOSED and r3.parity_valid
    assert r3.xau_used == xau_base  # PAXG NOT substituted 1:1 into parity
    assert r3.paxg_wknd_move_bps is not None and r3.paxg_wknd_move_bps > 90.0

    # 4. HERAT_SILENCE_EST (30m gap) vs HERAT_MISSING (>60m gap)
    r4 = compute_bubble_parity(
        origin_epoch=ep_mon, abshodeh_price=ab_base,
        herat_price=herat_base, herat_epoch=ep_mon - 1_800,
        xau_price=xau_base, xau_epoch=ep_mon - 30,
        usdt_now=292_000.0, usdt_epoch=ep_mon - 30,
        usdt_at_last_herat=290_000.0,
    )
    assert r4.mode == MODE_HERAT_SILENCE_EST and r4.parity_valid

    r5 = compute_bubble_parity(
        origin_epoch=ep_mon, abshodeh_price=ab_base,
        herat_price=herat_base, herat_epoch=ep_mon - 5_000,
        xau_price=xau_base, xau_epoch=ep_mon - 30,
    )
    assert r5.mode == MODE_HERAT_MISSING and not r5.parity_valid
