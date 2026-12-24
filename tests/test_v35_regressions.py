"""Regression tests for V3.5.0 remediation across desks, catalog, Master Brain, and core."""

from __future__ import annotations

import math
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

import numpy as np
import pytest

from core.market_intelligence.v33_brain import (
    clock_calendar,
    contracts,
    db_store,
    desk_abshodeh,
    desk_common,
    desk_xau,
    live_feeds,
    master_brain,
    offer_pattern_catalog,
)


def _utc_epoch(year: int, month: int, day: int, hour: int, minute: int) -> int:
    return int(datetime(year, month, day, hour, minute, tzinfo=timezone.utc).timestamp())


def test_v35_engine_version():
    assert contracts.ENGINE_VERSION == "3.5.0"


# ---------------------------------------------------------------------------
# 1. B0 vs Combo B relay decoupling (P0 #1)
# ---------------------------------------------------------------------------
def test_b0_vs_combo_b_relay_decoupling():
    T = _utc_epoch(2026, 12, 22, 10, 0)  # Tuesday, open
    b0_hp = desk_common.make_horizon_prediction(
        desk_key="HERAT", origin_epoch=T, spot_price=100000.0, horizon_min=60,
        model_name="HERAT_DESK_BRAIN_B0", pred_bps=12.5, sigma_bps=18.0,
        q10_bps=-10.0, q50_bps=12.5, q90_bps=35.0, regime_tag="B0_NUMERIC",
    )
    combo_hp = desk_common.make_horizon_prediction(
        desk_key="HERAT", origin_epoch=T, spot_price=100000.0, horizon_min=60,
        model_name="HERAT_DESK_COMBO_B", pred_bps=-45.0, sigma_bps=22.0,
        q10_bps=-70.0, q50_bps=-45.0, q90_bps=-20.0, regime_tag="DESK_HEAD_LIVE",
    )
    desk_res = desk_common.DeskTickResult(
        desk_key="HERAT", origin_epoch=T, split_tag="LIVE", spot_price=100000.0,
        is_weekend_closed=0, pod_signals={},
        desk_brain_signals=[b0_hp.to_row("HERAT"), combo_hp.to_row("HERAT")],
        predictions={60: combo_hp},
        b0_predictions={60: b0_hp},
        relay_summary={},
        meta={"llm": {"used": True}, "news_active": 1, "macro_active": 0},
    ).to_dict()

    extracted = master_brain._extract_desk_prediction(desk_res, 60)
    assert extracted is not None
    assert extracted["model_name"] == "HERAT_DESK_BRAIN_B0"
    assert extracted["pred_simple_bps"] == pytest.approx(12.5)

    relays = master_brain._build_relay_rows_from_desk_results({"HERAT": desk_res}, T, 0)
    b0_rows = [r for r in relays if r["desk_key"] == "HERAT" and r["horizon_min"] == 60 and r["tier"] == "B0_NUMERIC"]
    cb_rows = [r for r in relays if r["desk_key"] == "HERAT" and r["horizon_min"] == 60 and r["tier"] == "DESK_HEAD_LIVE"]
    assert len(b0_rows) == 1
    assert len(cb_rows) == 1
    assert b0_rows[0]["desk_model_name"] == "HERAT_DESK_BRAIN_B0"
    assert b0_rows[0]["pred_simple_bps"] == pytest.approx(12.5)
    assert cb_rows[0]["desk_model_name"] == "HERAT_DESK_COMBO_B"
    assert cb_rows[0]["pred_simple_bps"] == pytest.approx(-45.0)

    # Fallback: even if b0_predictions absent and predictions holds COMBO, never pull COMBO into B0.
    combo_only_res = {
        "predictions": {"60": combo_hp.to_row("HERAT")},
        "desk_brain_signals": [b0_hp.to_row("HERAT"), combo_hp.to_row("HERAT")],
    }
    ext2 = master_brain._extract_desk_prediction(combo_only_res, 60)
    assert ext2 is not None and ext2["model_name"] == "HERAT_DESK_BRAIN_B0"

    combo_no_b0 = {"predictions": {"60": combo_hp.to_row("HERAT")}, "desk_brain_signals": [combo_hp.to_row("HERAT")]}
    assert master_brain._extract_desk_prediction(combo_no_b0, 60) is None


# ---------------------------------------------------------------------------
# 2. XAU DST settlement, Good Friday, ORIGIN_CLOSED (P0 #2)
# ---------------------------------------------------------------------------
def test_xau_dst_settlement_and_good_friday(tmp_path: Path):
    # Good Friday 2026-04-03 closed in both clock_calendar and desk_common
    good_fri = _utc_epoch(2026, 4, 3, 14, 0)
    assert clock_calendar.is_venue_open_at("XAU", good_fri) is False
    assert desk_common.is_xau_market_open(good_fri) is False

    # Winter EST (UTC-5): 2026-12-16 21:00 UTC = 16:00 ET (open), 21:30 UTC = 16:30 ET (open), 22:30 UTC = 17:30 ET (maint)
    p = db_store.init_xau_desk_db(tmp_path / "xau_dst.sqlite3")
    conn = db_store.open_rw(p)
    try:
        t_open = _utc_epoch(2026, 12, 16, 21, 0)
        t_valid_tgt = _utc_epoch(2026, 12, 16, 21, 30)
        t_maint = _utc_epoch(2026, 12, 16, 22, 30)
        sat = _utc_epoch(2026, 12, 19, 10, 0)
        for ep in (t_open, t_maint, sat):
            db_store.upsert_desk_grid_row(conn, "XAU", {
                "origin_epoch": ep, "utc_dt": "2026-12-16T21:00:00Z", "utc_date": "2026-12-16",
                "utc_hour": 21, "utc_minute": 0, "utc_weekday": 2, "session_phase": "S4_NY_PM_17_21UTC",
                "clock_regime": "NORMAL", "spot_price_usd": 4000.0, "last_bar_epoch": ep - 60,
                "bar_lag_sec": 0.0, "paxg_usd": None, "paxg_basis_bps": None, "dxy_level": None,
                "us10y_level": None, "vix_level": None, "spx_level": None, "silver_usd": None,
                "gold_silver_ratio": None, "comex_gc_usd": None, "comex_basis_bps": None,
                "split_tag": "LIVE", "wf_fold": 0,
            })
        epochs = [t_valid_tgt, t_maint + 1800, sat + 1800]
        prices = [4008.0, 4012.0, 4020.0]
        db_store.settle_matured_desk_outcomes(conn, "XAU", sat + 1800, epochs, prices)
        r_open = conn.execute(
            "SELECT is_valid, invalid_reason FROM settled_outcomes WHERE origin_epoch=? AND horizon_min=30",
            (t_open,),
        ).fetchone()
        r_maint = conn.execute(
            "SELECT is_valid, invalid_reason FROM settled_outcomes WHERE origin_epoch=? AND horizon_min=30",
            (t_maint,),
        ).fetchone()
        r_sat = conn.execute(
            "SELECT is_valid, invalid_reason FROM settled_outcomes WHERE origin_epoch=? AND horizon_min=30",
            (sat,),
        ).fetchone()
        assert r_open["is_valid"] == 1 and r_open["invalid_reason"] is None
        assert r_maint["is_valid"] == 0 and r_maint["invalid_reason"] == "ORIGIN_CLOSED"
        assert r_sat["is_valid"] == 0 and r_sat["invalid_reason"] == "WEEKEND_GAP"
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# 3. XAU Pod 3 FILTERED_NOISE & IRAN domain exclusion (P0 #3)
# ---------------------------------------------------------------------------
def test_xau_news_filters_noise_and_iran_domain(tmp_path: Path):
    db_path = tmp_path / "news_intel.sqlite3"
    conn = sqlite3.connect(str(db_path))
    conn.execute(
        "CREATE TABLE news_raw_items ("
        "raw_id INTEGER PRIMARY KEY, source_id TEXT, domain TEXT, title TEXT, body TEXT, "
        "published_epoch INTEGER, fetched_epoch INTEGER, filter_status TEXT)"
    )
    now_ep = _utc_epoch(2026, 12, 22, 10, 0)
    conn.execute(
        "INSERT INTO news_raw_items VALUES (1, 'reuters', 'GLOBAL', 'Gold surges on Fed cut', 'xauusd bullion rally', ?, ?, 'KEPT')",
        (now_ep - 300, now_ep - 290),
    )
    conn.execute(
        "INSERT INTO news_raw_items VALUES (2, 'spam', 'GLOBAL', 'Gold spam clickbait', 'gold coin promo', ?, ?, 'FILTERED_NOISE')",
        (now_ep - 200, now_ep - 190),
    )
    conn.execute(
        "INSERT INTO news_raw_items VALUES (3, 'irna', 'IRAN', 'Iran gold market report', 'gold bullion price', ?, ?, 'KEPT')",
        (now_ep - 100, now_ep - 90),
    )
    conn.commit()
    conn.close()

    loaded = live_feeds.load_recent_news(now_ep - 3600, until_epoch=now_ep, news_db=db_path)
    items = loaded.get("raw_items") or []
    ids = {int(r["raw_id"]) for r in items}
    assert 1 in ids
    assert 2 not in ids

    g_ir = desk_xau._gate_xau_news_item({
        "raw_id": 3, "domain": "IRAN", "title": "Iran gold bullion surge", "body": "gold xauusd fed",
        "published_epoch": now_ep - 100, "available_epoch": now_ep - 60,
    })
    assert g_ir["kept"] is False


# ---------------------------------------------------------------------------
# 4. Abshodeh OUTLIER_GLITCH preservation, sqrt(12) vol, pattern catalog
# ---------------------------------------------------------------------------
def test_abshodeh_outlier_glitch_not_resurrected_and_brv_scaled(tmp_path: Path):
    p = db_store.init_abshodeh_desk_db(tmp_path / "abs.sqlite3")
    conn = db_store.open_rw(p)
    t0 = _utc_epoch(2026, 12, 22, 8, 0)
    conn.execute(
        "INSERT INTO settled_outcomes (origin_epoch, horizon_min, target_epoch, origin_price_toman, "
        "actual_bubble_delta_bps, is_bubble_valid, is_price_valid, is_valid, invalid_reason) "
        "VALUES (?, 30, ?, 100000000.0, 999.0, 0, 1, 0, 'OUTLIER_GLITCH')",
        (t0, t0 + 1800),
    )
    conn.commit()
    conn.close()

    ep = np.arange(t0 - 3600, t0 + 7200, 60, dtype=np.int64)
    n = len(ep)
    rng = np.random.default_rng(7)
    pn_px = 100_000_000.0 * np.exp(np.cumsum(rng.normal(0.0, 0.0005, size=n)))
    her_px = 100_000.0 * np.ones(n, dtype=np.float64)
    xau_px = 4000.0 * np.ones(n, dtype=np.float64)
    mk = lambda c: {"bar_epoch": ep, "open": c, "high": c, "low": c, "close": c, "tick_count": np.full(n, 5, dtype=np.int64)}
    bars = {
        desk_abshodeh.PN_TOM: mk(pn_px),
        desk_abshodeh.HERAT: mk(her_px),
        desk_abshodeh.XAU: mk(xau_px),
    }
    Y = desk_abshodeh._abs_resolve_outcomes(None, [t0], bars, desk_db=p)
    assert math.isnan(Y[0, 0])  # OUTLIER_GLITCH row respected, NOT recomputed from bars
    assert math.isfinite(Y[0, 1])  # 60m horizon still resolves cleanly

    # Verify brv60 scales 5m step std by sqrt(12)
    g = desk_abshodeh._abshodeh_grid_arrays(bars, int(ep[-1]))
    brv60 = g["brv60"]
    assert np.nanmedian(brv60) > 10.0  # ~sqrt(12)*std(5m) >> raw 5m step std


def test_offer_pattern_catalog_backfill_lexsort_and_chop_isolation():
    t0 = 1797800000
    # Unsorted inputs with available_epoch_s=None must still lex-sort cleanly and produce identical events
    ep = np.array([t0 + 20, t0, t0 + 10, t0 + 5], dtype=np.int64)
    seq = np.array([3, 0, 2, 1], dtype=np.int64)
    sub = np.array([0, 0, 0, 0], dtype=np.int64)
    sd = np.array([1, -1, 1, -1], dtype=np.int64)
    px = np.array([100_050_000.0, 100_000_000.0, 100_020_000.0, 100_010_000.0], dtype=np.float64)
    ev1 = offer_pattern_catalog.scan_offer_stream_events(ep, seq, sub, sd, px, available_epoch_s=None)
    order = np.lexsort((seq, ep))
    ev2 = offer_pattern_catalog.scan_offer_stream_events(
        ep[order], seq[order], sub[order], sd[order], px[order], available_epoch_s=None
    )
    assert len(ev1) == len(ev2)
    if len(ev1):
        assert np.array_equal(ev1[:, 1:], ev2[:, 1:])

    # Synthetic backfill burst (avail - ep = 600 > 120) must NOT emit burst patterns 8..16 or 25
    nb = 8
    ep_b = np.array([t0 + i for i in range(nb)], dtype=np.int64)
    av_b = ep_b + 600
    ev_bf = offer_pattern_catalog.scan_offer_stream_events(
        ep_b, np.arange(nb), np.zeros(nb, dtype=np.int64), np.ones(nb, dtype=np.int64),
        np.full(nb, 100_000_000.0), available_epoch_s=av_b,
    )
    burst_pats = set(range(8, 17)) | {25}
    assert not any(int(p) in burst_pats for p in ev_bf[:, 2]) if len(ev_bf) else True

    # Chop burst (25) must NOT bleed across different submarkets
    ep_c = np.array([t0 + i * 2 for i in range(8)], dtype=np.int64)
    sub_c = np.array([0, 1, 2, 3, 0, 1, 2, 3], dtype=np.int64)
    sd_c = np.array([1, -1, 1, -1, 1, -1, 1, -1], dtype=np.int64)
    ev_ch = offer_pattern_catalog.scan_offer_stream_events(
        ep_c, np.arange(8), sub_c, sd_c, np.full(8, 100_000_000.0),
    )
    assert not any(int(p) == 25 for p in ev_ch[:, 2]) if len(ev_ch) else True


# ---------------------------------------------------------------------------
# 5. desk_common math & safety invariants
# ---------------------------------------------------------------------------
def test_desk_common_math_and_llm_safety():
    # Catastrophic cancellation stability on large constant + tiny jitter
    base = 1e8 + np.array([0.0, 1.0, -1.0, 0.5, -0.5, 0.0, 1.0, -1.0], dtype=np.float64)
    sd = desk_common.rolling_std(base, 4)
    assert np.all(np.isfinite(sd))
    assert sd[-1] == pytest.approx(np.std(base[-4:], ddof=0), rel=1e-4)

    # Flat bars RSI = 50.0
    rsi_flat = desk_common.rsi_from_returns(np.zeros(40, dtype=np.float64))
    assert float(rsi_flat[-1]) == pytest.approx(50.0)

    # normalize_news_items assigns distinct synthetic cluster IDs when cluster_id is None
    items = desk_common.normalize_news_items([
        {"raw_id": 10, "title": "A", "published_epoch": 1000, "cluster_id": None},
        {"raw_id": 11, "title": "B", "published_epoch": 1005, "cluster_id": None},
    ])
    assert len(items) == 2
    assert items[0]["cluster_id"] != items[1]["cluster_id"]
    assert str(items[0]["cluster_id"]).startswith("unclustered_")

    # B0HuberCombiner zero_indices zeros exact columns
    rng = np.random.default_rng(19)
    X = rng.normal(0.0, 1.0, size=(120, 5))
    y = 3.0 * X[:, 0] + 4.0 * X[:, 2] + rng.normal(0.0, 0.5, size=120)
    comb = desk_common.B0HuberCombiner(alpha=5.0, zero_indices=(2, 4)).fit(X, y)
    assert comb.coef_[2] == 0.0
    assert comb.coef_[4] == 0.0
    assert abs(comb.coef_[0]) > 0.5

    # _apply_llm_response rejects empty adjustments and never narrows sigma below baseline
    b0 = {"60": {"pred_bps": 10.0, "q10_bps": -10.0, "q50_bps": 10.0, "q90_bps": 30.0, "sigma_bps": 15.6, "max_abs_bps": 31.2}}
    empty = desk_common._apply_llm_response({"adjustments": {}, "confidence_mult": 1.0, "reason_fa": "x"}, b0)
    assert empty is None or empty.get("used") is False
    tight = desk_common._apply_llm_response(
        {"adjustments": {"60": {"adj_bps": 0.0, "width_mult": 0.4, "veto_neutral": False}}, "confidence_mult": 2.0, "reason_fa": "tight"},
        b0,
    )
    assert tight["predictions"]["60"]["sigma_bps"] >= b0["60"]["sigma_bps"] - 1e-6

    # compute_rolling_pod_scorecard_arrays skips act == 0 in dir_hit
    orig = np.array([1000 + i * 900 for i in range(60)], dtype=np.int64)
    p1 = np.full((60, 1), 20.0)
    p2 = np.full((60, 1), -20.0)
    p3 = np.zeros((60, 1))
    p4 = np.zeros((60, 1))
    Y = np.zeros((60, 1), dtype=np.float64)
    Y[::2, 0] = 25.0  # odd rows exact 0.0
    w_all, hw_all = desk_common.compute_rolling_pod_scorecard_arrays(
        orig, [30], (p1, p2, p3, p4), Y, np.ones(60, dtype=bool),
        half_life_sec=7 * 86400.0, mae_window=120, dir_window=200, dir_min_pred_bps=10.0,
    )
    assert w_all.shape == (60, 1, 4) and hw_all.shape == (60, 1, 4)
    assert np.allclose(np.sum(w_all, axis=2), 1.0)
    assert hw_all[-1, 0, 0] > hw_all[-1, 0, 1]


# ---------------------------------------------------------------------------
# 6. master_brain fixes
# ---------------------------------------------------------------------------
def test_master_scorecard_causality_cov_fh0_and_maint_relay(tmp_path: Path):
    # MasterDeskScorecard: zero future leak + no 387-day underflow
    base_t = 1760000000
    old_t = base_t
    far_future_t = base_t + 387 * 86400
    rows = [
        {"origin_epoch": old_t - 1800, "target_epoch": old_t, "horizon_min": 30,
         "actual_herat_log_bps": 20.0, "actual_xau_log_bps": 5.0, "actual_bubble_delta_bps": 2.0, "is_bubble_valid": 1},
        {"origin_epoch": far_future_t - 1800, "target_epoch": far_future_t, "horizon_min": 30,
         "actual_herat_log_bps": -50.0, "actual_xau_log_bps": -10.0, "actual_bubble_delta_bps": -5.0, "is_bubble_valid": 1},
    ]
    lookup = {(old_t - 1800, 30, "HERAT"): 25.0, (far_future_t - 1800, 30, "HERAT"): 50.0}
    sc = master_brain.MasterDeskScorecard.from_rows(rows, lookup)
    s_at_old = sc.score_at(old_t + 60)
    assert s_at_old["HERAT"]["n_pred"] == 1
    assert s_at_old["HERAT"]["mae_bps"] == pytest.approx(5.0)
    assert s_at_old["HERAT"]["dir_hit"] > 0.5  # smoothed above 0.5, NOT underflowed to 0.0

    # CausalCovarianceEngine.compose with fh=0 must NOT add spurious b0 or double-count Herat
    cov = master_brain.CausalCovarianceEngine()
    cov.beta_intercept["WEEKDAY_ALL_OPEN"] = 50.0
    cov.beta_herat_to_db["WEEKDAY_ALL_OPEN"] = -0.3
    out_fh0 = cov.compose(
        60, "WEEKDAY_ALL_OPEN", 0, 100.0, 0.0, 0.0, 0, 0, 0, 20.0, 10.0, 10.0, 0.0
    )
    assert out_fh0["herat_contrib_bps"] == 0.0
    assert out_fh0["pred_log_bps"] == 0.0

    # compute_master_scorecard(as_of_epoch=...) filters ALL counts strictly < as_of_epoch
    mp = db_store.init_master_brain_db(tmp_path / "master.sqlite3")
    conn = db_store.open_rw(mp)
    conn.execute(
        "INSERT INTO master_settled_outcomes (origin_epoch, horizon_min, target_epoch, origin_price_toman, "
        "actual_price_log_bps, is_price_valid, is_bubble_valid) VALUES (1000, 30, 2800, 100000000.0, 10.0, 1, 1)"
    )
    conn.execute(
        "INSERT INTO master_settled_outcomes (origin_epoch, horizon_min, target_epoch, origin_price_toman, "
        "actual_price_log_bps, is_price_valid, is_bubble_valid) VALUES (5000, 30, 6800, 100000000.0, -10.0, 1, 1)"
    )
    conn.commit()
    sc_asof = master_brain.compute_master_scorecard(conn, as_of_epoch=3000)
    conn.close()
    assert sc_asof["n_settled"] == 1
    assert sc_asof["by_horizon"]["30"]["n_settled"] == 1

    # XAU MAINT_BREAK relay marked is_fresh=0
    t_maint = _utc_epoch(2026, 12, 16, 22, 30)  # 17:30 ET maintenance
    hp_m = desk_common.make_horizon_prediction(
        desk_key="XAU", origin_epoch=t_maint, spot_price=4000.0, horizon_min=60,
        model_name="XAU_DESK_BRAIN_B0", pred_bps=0.0, sigma_bps=10.0,
        q10_bps=-10.0, q50_bps=0.0, q90_bps=10.0, regime_tag="MAINT_BREAK",
    )
    xau_res = desk_common.DeskTickResult(
        desk_key="XAU", origin_epoch=t_maint, split_tag="LIVE", spot_price=4000.0,
        is_weekend_closed=0, pod_signals={},
        desk_brain_signals=[hp_m.to_row("XAU")],
        predictions={60: hp_m}, b0_predictions={60: hp_m},
        relay_summary={}, meta={"llm": {"used": False}},
    ).to_dict()
    rr = master_brain._build_relay_rows_from_desk_results({"XAU": xau_res}, t_maint, 0)
    x60 = [r for r in rr if r["desk_key"] == "XAU" and r["horizon_min"] == 60][0]
    assert x60["is_fresh"] == 0


# ---------------------------------------------------------------------------
# 7. Clean-room audit follow-up regression tests
# ---------------------------------------------------------------------------
def test_wallex_mid_only_and_causal_rolling_std(tmp_path: Path):
    # WALLEX_PUBLIC_API must filter to quote_kind == 'MID' when MID rows exist.
    ms = tmp_path / "ms.sqlite"
    conn = sqlite3.connect(str(ms))
    conn.execute(
        "CREATE TABLE market_observations ("
        "id INTEGER PRIMARY KEY, source_code TEXT, quality_state TEXT, "
        "event_time_utc TEXT, available_at_utc TEXT, settlement_term TEXT, "
        "trade_form TEXT, event_type TEXT, side TEXT, price_num REAL, "
        "quantity_num REAL, attributes_json TEXT, is_conditional INTEGER, price_unit TEXT)"
    )
    rows = [
        (1, "WALLEX_PUBLIC_API", "ELIGIBLE", "2026-12-22T10:00:00+00:00", "2026-12-22T10:00:01+00:00",
         "", "", "QUOTE", "BID", 100000.0, 1.0, '{"quote_kind": "MID"}', 0, "TOMAN"),
        (2, "WALLEX_PUBLIC_API", "ELIGIBLE", "2026-12-22T10:00:00+00:00", "2026-12-22T10:00:01+00:00",
         "", "", "QUOTE", "ASK", 100200.0, 1.0, '{"quote_kind": "ASK"}', 0, "TOMAN"),
        (3, "WALLEX_PUBLIC_API", "ELIGIBLE", "2026-12-22T10:00:00+00:00", "2026-12-22T10:00:01+00:00",
         "", "", "QUOTE", "BID", 99800.0, 1.0, '{"quote_kind": "BID"}', 0, "TOMAN"),
    ]
    conn.executemany("INSERT INTO market_observations VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)", rows)
    conn.commit()
    conn.close()
    t0 = _utc_epoch(2026, 12, 22, 9, 50)
    t1 = _utc_epoch(2026, 12, 22, 10, 5)
    res = live_feeds.load_recent_offers("WALLEX_PUBLIC_API", t0, until_epoch=t1, market_store_db=ms)
    assert len(res["epoch_s"]) == 3
    assert set(str(x).upper() for x in res["quote_kind"]) == {"MID", "ASK", "BID"}
    # Herat Pod 2 must isolate MID quotes so BID/ASK triplicates never inflate usdt_vol_60m_bps.
    from core.market_intelligence.v33_brain import desk_herat
    ep_u = np.array([t0 + 60, t0 + 60, t0 + 60, t0 + 120, t0 + 120, t0 + 120, t0 + 180, t0 + 180, t0 + 180], dtype=np.int64)
    px_u = np.array([100000.0, 100200.0, 99800.0, 100000.0, 100200.0, 99800.0, 100000.0, 100200.0, 99800.0], dtype=np.float64)
    qk_u = np.array(["MID", "ASK", "BID"] * 3, dtype=object)
    usdt_s = desk_common.normalize_offer_stream(
        {"epoch_s": ep_u, "price_toman": px_u, "side": np.zeros(9, dtype=np.int8), "quote_kind": qk_u},
        source_code="WALLEX_PUBLIC_API",
    )
    vec_h, nm_h, _ = desk_herat._herat_offer_features(None, usdt_s, t0 + 200)
    v60_val = vec_h[nm_h.index("usdt_vol_60m_bps")]
    assert v60_val == pytest.approx(0.0, abs=1e-6)  # flat MID quotes -> 0 vol, NOT inflated BID/ASK bounce

    # rolling_std must be bit-identical when extreme future values are appended.
    base = 1e8 + np.array([0.0, 1.0, -1.0, 2.0, -2.0, 0.5, -0.5, 1.5, -1.5, 0.2], dtype=np.float64)
    future = np.full(20, 2e8, dtype=np.float64)
    sd_short = desk_common.rolling_std(base, 4)
    sd_long = desk_common.rolling_std(np.concatenate([base, future]), 4)[:len(base)]
    assert np.allclose(sd_short, sd_long, atol=1e-12, rtol=0.0)

    # rsi_from_returns must not let a single NaN poison subsequent indices.
    rets = np.array([5.0, 6.0, float("nan"), 7.0, 8.0, 9.0], dtype=np.float64)
    rsi = desk_common.rsi_from_returns(rets, period=3)
    assert np.all(np.isfinite(rsi))


def test_audit_regex_iran_drop_backfill_skip_platt_and_holiday():
    t0 = _utc_epoch(2026, 12, 22, 10, 0)

    # XAU Persian word boundary: "جنگل" must NOT match "جنگ"
    g_forest = desk_xau._gate_xau_news_item({
        "raw_id": 101, "domain": "GLOBAL", "title": "جنگل‌های شمال سوخت", "body": "",
        "published_epoch": t0 - 100, "available_epoch": t0 - 60,
    })
    assert g_forest["kept"] is False

    # XAU causal AI category IRAN_FX_POLICY must drop even domain='GLOBAL' items
    kept_xau = desk_xau._prepare_xau_news([{
        "raw_id": 102, "domain": "GLOBAL", "title": "Gold market update", "body": "gold xauusd",
        "published_epoch": t0 - 200, "available_epoch": t0 - 180,
        "ai_analyzed_epoch": t0 - 120, "ai_relevance": "HIGH", "ai_category": "IRAN_FX_POLICY",
        "ai_xau_direction": "BULLISH",
        "_ai_history": [(t0 - 120, {"ai_analyzed_epoch": t0 - 120, "ai_relevance": "HIGH", "ai_category": "IRAN_FX_POLICY", "ai_xau_direction": "BULLISH"})],
    }])
    st_xau = desk_xau._xau_news_state_at(kept_xau, t0)
    assert st_xau["active_count"] == 0

    # Abshodeh Persian ezafe "طلای جهانی" kept, US Bond Auction excluded from IR coin auction
    g_gold_fa = desk_abshodeh._gate_abshodeh_news_item({
        "raw_id": 201, "title": "رشد قیمت طلای جهانی", "body": "",
        "published_epoch": t0 - 100, "available_epoch": t0 - 60,
    })
    assert g_gold_fa["kept"] is True
    assert desk_abshodeh._abs_macro_surprise_sign({"title_en": "10-y Bond Auction", "event_category": "USD"}) != -1.0
    m_bond = desk_abshodeh._abshodeh_macro_state_at(
        [{"event_epoch": t0 + 600, "title_en": "30-y Treasury Bond Auction", "importance": "ORANGE_TIER2"}],
        t0,
    )
    assert m_bond["ir_auction_active"] == 0

    # offer_pattern_catalog: backfilled offer (avail - ep > 120) must NOT emit ANY event (incl. micro 0..7)
    ep_bf = np.array([t0, t0 + 5, t0 + 10], dtype=np.int64)
    av_bf = np.array([t0 + 500, t0 + 505, t0 + 510], dtype=np.int64)
    ev_bf = offer_pattern_catalog.scan_offer_stream_events(
        ep_bf, np.array([0, 1, 2]), np.array([0, 0, 0]), np.array([-1, 1, -1]),
        np.array([100_000_000.0, 100_500_000.0, 99_500_000.0]),
        available_epoch_s=av_bf,
    )
    assert len(ev_bf) == 0

    # PlattCalibrator: small-std noisy logits must NOT explode slope toward 1/sd
    rng = np.random.default_rng(12)
    z_small = rng.normal(0.0, 0.15, size=200)
    y_bin = (rng.random(200) < (1.0 / (1.0 + np.exp(-z_small)))).astype(np.float64)
    pl = master_brain.PlattCalibrator().fit(z_small, y_bin)
    assert 0.0 < pl.a < 3.0  # shrunk toward identity a=1.0, NOT 1/0.15=6.67

    # _extract_desk_prediction propagates regime_tag so MAINT_BREAK check triggers even on open timestamps
    t_open = _utc_epoch(2026, 12, 22, 10, 0)
    hp_tag = desk_common.make_horizon_prediction(
        desk_key="XAU", origin_epoch=t_open, spot_price=4000.0, horizon_min=60,
        model_name="XAU_DESK_BRAIN_B0", pred_bps=0.0, sigma_bps=12.0,
        q10_bps=-10.0, q50_bps=0.0, q90_bps=10.0, regime_tag="MAINT_BREAK",
    )
    xr = desk_common.DeskTickResult(
        desk_key="XAU", origin_epoch=t_open, split_tag="LIVE", spot_price=4000.0,
        is_weekend_closed=0, pod_signals={}, desk_brain_signals=[hp_tag.to_row("XAU")],
        predictions={60: hp_tag}, b0_predictions={60: hp_tag}, relay_summary={}, meta={"llm": {"used": False}},
    ).to_dict()
    ext = master_brain._extract_desk_prediction(xr, 60)
    assert ext is not None and ext["regime_tag"] == "MAINT_BREAK"
    rr_m = master_brain._build_relay_rows_from_desk_results({"XAU": xr}, t_open, 0)
    assert [r for r in rr_m if r["desk_key"] == "XAU" and r["horizon_min"] == 60][0]["is_fresh"] == 0

    # clock_calendar: post-holiday reopen fires REOPEN_TRANSITION at 00:00 ET the day after Christmas
    t_reopen_2024 = _utc_epoch(2024, 12, 26, 5, 0)  # Thursday 00:00 ET
    win = clock_calendar.classify_venue_window("XAU", t_reopen_2024, 60)
    assert win.origin_status == "REOPEN_TRANSITION"
    assert win.origin_first_bar_completed is False
    sess = clock_calendar.session_for_epoch("XAU", t_reopen_2024)
    assert sess is not None and sess.start_epoch == t_reopen_2024

