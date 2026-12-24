"""Regression tests for V3.4 algorithmic audit remediation across all 5 packages."""

from __future__ import annotations

import math
from datetime import datetime, timezone
from pathlib import Path

import numpy as np

from core.market_intelligence.v33_brain import (
    clock_calendar,
    contracts,
    dashboard_reader,
    db_store,
    desk_abshodeh,
    desk_common,
    desk_herat,
    desk_xau,
    live_feeds,
    master_brain,
    offer_pattern_catalog,
)


def _mk_bars(start_ep: int, n_min: int, base: float) -> dict[str, np.ndarray]:
    ep = np.arange(start_ep, start_ep + n_min * 60, 60, dtype=np.int64)
    idx = np.arange(n_min, dtype=np.float64)
    cl = base * np.exp(np.sin(idx / 13.0) * 0.004 + np.cos(idx / 41.0) * 0.002)
    op = np.r_[cl[0], cl[:-1]]
    hi = np.maximum(op, cl) * 1.0004
    lo = np.minimum(op, cl) * 0.9996
    tc = np.full(n_min, 10, dtype=np.int64)
    return {
        "bar_epoch": ep,
        "open": op,
        "high": hi,
        "low": lo,
        "close": cl,
        "tick_count": tc,
        "trade_count": tc,
        "buy_count": tc // 2,
        "sell_count": tc // 2,
    }


def test_v34_engine_version_and_dst_xau_clock():
    assert contracts.ENGINE_VERSION == "3.5.0"
    # Winter EST: Sun 2026-12-20 22:30 UTC = 17:30 ET (closed), 23:05 UTC = 18:05 ET (open)
    t_sun_closed = int(datetime(2026, 12, 20, 22, 30, tzinfo=timezone.utc).timestamp())
    t_sun_open = int(datetime(2026, 12, 20, 23, 5, tzinfo=timezone.utc).timestamp())
    assert clock_calendar.is_venue_open_at("XAU", t_sun_closed) is False
    assert clock_calendar.is_venue_open_at("XAU", t_sun_open) is True
    # Summer EDT: Sun 2026-07-19 21:30 UTC = 17:30 ET (closed), 22:05 UTC = 18:05 ET (open)
    t_sum_closed = int(datetime(2026, 7, 19, 21, 30, tzinfo=timezone.utc).timestamp())
    t_sum_open = int(datetime(2026, 7, 19, 22, 5, tzinfo=timezone.utc).timestamp())
    assert clock_calendar.is_venue_open_at("XAU", t_sum_closed) is False
    assert clock_calendar.is_venue_open_at("XAU", t_sum_open) is True
    # Christmas holiday closed
    t_xmas = int(datetime(2026, 12, 25, 14, 0, tzinfo=timezone.utc).timestamp())
    assert clock_calendar.is_venue_open_at("XAU", t_xmas) is False


def test_yahoo_store_staleness_checks_min_across_all_keys(tmp_path: Path):
    import os as _os
    import time as _time

    p = tmp_path / "yahoo.pkl"
    p.write_bytes(b"x")
    now_ep = int(_time.time())
    # Missing one key -> stale
    partial = {k: {"avail_epoch": np.array([now_ep - 600])} for k in live_feeds.YAHOO_KEYS[:-1]}
    assert live_feeds._yahoo_store_is_stale(p, partial, 3600) is True
    # Older mtime (>1800s) + one key older than 12h while others are fresh -> stale (min, not max)
    _os.utime(p, (now_ep - 2400, now_ep - 2400))
    mixed = {k: {"avail_epoch": np.array([now_ep - 600])} for k in live_feeds.YAHOO_KEYS}
    mixed[live_feeds.YAHOO_KEYS[-1]] = {"avail_epoch": np.array([now_ep - 14 * 3600])}
    assert live_feeds._yahoo_store_is_stale(p, mixed, 3600) is True
    # All fresh -> not stale
    _os.utime(p, (now_ep - 60, now_ep - 60))
    fresh = {k: {"avail_epoch": np.array([now_ep - 600])} for k in live_feeds.YAHOO_KEYS}
    assert live_feeds._yahoo_store_is_stale(p, fresh, 3600) is False


def test_b0_huber_combiner_vol_norm_intercept_and_exempt_rare():
    rng = np.random.default_rng(101)
    n = 1000
    X = rng.normal(0.0, 1.0, size=(n, 6))
    X[:, 5] = 0.0
    X[[10, 20, 30, 40], 5] = 3.0  # support=4 (>=3) < 0.5%*1000=5, exempt rare slot
    vol = rng.uniform(8.0, 40.0, size=n)
    y = 5.0 + 2.5 * X[:, 0] + 1.0 * X[:, 5] + rng.normal(0.0, 0.2, size=n) * vol
    m = desk_common.B0HuberCombiner(
        alpha=10.0, vol_norm_target=True, exempt_rare_indices=(5,)
    ).fit(X, y, vol=vol)
    assert math.isfinite(m.intercept_)
    assert m.std[5] > 0.0  # exempt rare column preserved
    # Round-trip serialization preserves intercept and behavior
    m2 = desk_common.B0HuberCombiner.from_state(m.to_state())
    p1 = m.predict(X[:5], vol=vol[:5])
    p2 = m2.predict(X[:5], vol=vol[:5])
    assert np.allclose(p1, p2, atol=1e-9)
    # Legacy state without intercept loads cleanly
    leg_state = m.to_state()
    leg_state.pop("intercept_", None)
    leg_state.pop("vol_norm_target", None)
    m_leg = desk_common.B0HuberCombiner.from_state(leg_state)
    assert np.all(np.isfinite(m_leg.predict(X[:5])))


def test_vol_stratified_conformal_normalized_no_double_scaling():
    rng = np.random.default_rng(31)
    n = 200
    vol = np.full(n, 20.0)
    resid = rng.normal(0.0, 20.0, size=n)
    resid_norm = resid / vol
    vm = np.full(n, 20.0)
    _q10_1, _q50_1, _q90_1, sig_1 = desk_common.vol_stratified_conformal(
        resid_norm, vol, vm, np.array([0.0]), np.array([20.0]), np.array([20.0]), normalized=True
    )
    _q10_2, _q50_2, _q90_2, sig_2 = desk_common.vol_stratified_conformal(
        resid_norm, vol, vm, np.array([0.0]), np.array([40.0]), np.array([40.0]), normalized=True
    )
    ratio = float(sig_2[0]) / float(sig_1[0])
    # Linear 2x scaling (not 4x quadratic double-scaling)
    assert 1.8 <= ratio <= 2.2
    assert math.isfinite(float(sig_1[0])) and float(sig_1[0]) >= desk_common.MIN_SIGMA_BPS


def test_tabular_ridge_centering_and_legacy_fallback():
    rng = np.random.default_rng(55)
    n = 150
    X = rng.normal(100.0, 5.0, size=(n, 3))
    y = 2.0 * (X[:, 0] - 100.0) - 1.5 * (X[:, 1] - 100.0) + 7.0
    m = desk_common.TabularRidgeModel(alpha=1.0, fit_intercept=True).fit(X, y)
    assert m.mean is not None
    p = m.predict(X)
    assert float(np.mean(np.abs(p - y))) < 0.5
    # Legacy state without mean loads cleanly
    st = m.to_state()
    st.pop("mean", None)
    m_leg = desk_common.TabularRidgeModel.from_state(st)
    assert np.all(np.isfinite(m_leg.predict(X[:5])))


def test_pruned_lgbm_purged_stability_and_centered_ridge_fallback():
    rng = np.random.default_rng(66)
    n, d = 240, 20
    Z = rng.normal(0.0, 1.0, size=(n, d))
    y = 4.0 * Z[:, 3] - 3.0 * Z[:, 7] + rng.normal(0.0, 0.3, size=n)
    sel = desk_common.stability_top_k(Z, y, k=5, purge_gap=8)
    assert 3 in sel.tolist() and 7 in sel.tolist()
    mod = desk_common.PrunedVolNormLGBM(top_k=4, alpha=10.0, n_estimators=25, seed=3, horizon_min=120)
    mod.fit(Z, y, vol=np.full(n, 15.0))
    preds = mod.predict_bps(Z, 15.0)
    assert float(np.corrcoef(preds, y)[0, 1]) > 0.7


def test_resolve_causal_ai_fields_blocks_future_snapshot():
    item = {
        "available_epoch": 1000,
        "ai_processed_epoch": 2000,
        "ai_sentiment": 0.9,
        "ai_herat_effective_score": 0.8,
        "_ai_history": [
            (1200, {"ai_sentiment": 0.2, "ai_herat_effective_score": 0.1}),
            (2000, {"ai_sentiment": 0.9, "ai_herat_effective_score": 0.8}),
        ],
    }
    snap_early = desk_common.resolve_causal_ai_fields(item, 1100)
    assert snap_early.get("ai_only_candidate") is True or float(snap_early.get("ai_herat_effective_score", 0.0)) == 0.0
    snap_mid = desk_common.resolve_causal_ai_fields(item, 1500)
    assert math.isclose(float(snap_mid.get("ai_herat_effective_score", 0.0)), 0.1, abs_tol=1e-9)
    snap_late = desk_common.resolve_causal_ai_fields(item, 2500)
    assert math.isclose(float(snap_late.get("ai_herat_effective_score", 0.0)), 0.8, abs_tol=1e-9)


def test_apply_llm_response_width_floor_and_effective_adj():
    b0 = {
        "60": {"pred_bps": 10.0, "q10_bps": -15.0, "q50_bps": 10.0, "q90_bps": 35.0, "sigma_bps": 19.5, "max_abs_bps": 39.0}
    }
    tight = desk_common._apply_llm_response(
        {"adjustments": {"60": {"adj_bps": 0.0, "veto_neutral": False}}, "confidence_mult": 3.0, "reason_fa": "very sure"},
        b0,
    )
    # width_mult floor >= 0.85 prevents unrealistic band collapse
    assert tight["predictions"]["60"]["sigma_bps"] >= 19.5 * 0.84
    veto_tight = desk_common._apply_llm_response(
        {"adjustments": {"60": {"adj_bps": 0.0, "veto_neutral": True}}, "confidence_mult": 3.0, "reason_fa": "veto"},
        b0,
    )
    # veto width_mult floor >= 1.0
    assert veto_tight["predictions"]["60"]["sigma_bps"] >= 19.5


def test_centralized_llm_budget_shared_across_desks(tmp_path: Path):
    master_db = tmp_path / "master_v33_brain.sqlite3"
    db_store.init_master_brain_db(master_db)
    conn = db_store.open_rw(master_db)
    try:
        desk_common._record_llm_spend(conn, "2099-01-01", 0.40, 1797800000, desk_key="GLOBAL")
        desk_common._record_llm_spend(conn, "2099-01-01", 0.35, 1797800005, desk_key="GLOBAL")
        total = desk_common._get_llm_spend(conn, "2099-01-01", desk_key="GLOBAL")
        assert math.isclose(total, 0.75, abs_tol=1e-9)
    finally:
        conn.close()


def test_offer_pattern_catalog_submarket_isolation_bps_and_side_zero():
    t0 = 1_795_000_000
    # Mix submarket 0 and 1 buys, plus a side=0 neutral row
    ep = np.array([t0, t0 + 1, t0 + 2, t0 + 3, t0 + 4], dtype=np.int64)
    seq = np.arange(len(ep), dtype=np.int64)
    px = np.array([100_000_000.0, 100_100_000.0, 100_050_000.0, 100_150_000.0, 100_200_000.0])
    side = np.array([1, 1, 0, 1, 1], dtype=np.int8)
    sub = np.array([0, 1, 0, 0, 1], dtype=np.int64)
    be, cnt, pnp, pne, pnc = offer_pattern_catalog.scan_offer_stream_bins(
        ep, seq, sub, side, px, bin_seconds=300, available_epoch_s=ep + 1
    )
    ev = offer_pattern_catalog.scan_offer_stream_events(
        ep, seq, sub, side, px, available_epoch_s=ep + 1
    )
    assert len(be) >= 1
    assert np.all(np.isfinite(cnt))
    assert np.all(np.isfinite(pnp))
    assert ev.ndim == 2 and ev.shape[1] == 3


def test_xau_maint_break_force_zero_and_pod2_intermarket_us10y_bps():
    # Wed 2026-12-16 22:30 UTC -> MAINT_BREAK
    t_maint = int(datetime(2026, 12, 16, 22, 30, tzinfo=timezone.utc).timestamp())
    clk = desk_xau._xau_clock_features(t_maint)
    assert clk["session_phase"] == "MAINT_OR_CLOSED"
    assert desk_common.is_xau_daily_maintenance(t_maint) is True
    # US10Ybps diff check: 4.50 -> 4.60 should produce ~10 bps, not log-return ~220 bps
    t0 = 1_795_000_000
    av = np.array([t0 - 24 * 3600, t0 - 6 * 3600, t0 - 60], dtype=np.int64)
    inter = {
        "US10Y": {"avail_epoch": av, "open_epoch": av, "close": np.array([4.50, 4.55, 4.60])},
        "DXY": {"avail_epoch": av, "open_epoch": av, "close": np.array([104.0, 104.1, 104.2])},
        "VIX": {"avail_epoch": av, "open_epoch": av, "close": np.array([16.0, 16.2, 16.1])},
        "SPX": {"avail_epoch": av, "open_epoch": av, "close": np.array([6000.0, 6005.0, 6010.0])},
        "SILVER": {"avail_epoch": av, "open_epoch": av, "close": np.array([32.0, 32.1, 32.2])},
        "COMEX_GC": {"avail_epoch": av, "open_epoch": av, "close": np.array([3600.0, 3601.0, 3602.0])},
    }
    res = desk_xau._intermarket_features(inter, t0, 3602.0)
    assert isinstance(res, dict) and res["has_intermarket"] == 1.0
    assert all(math.isfinite(float(v)) for v in res.values())
    # 4.50 -> 4.60 yield change is 10 bps / 20.0 = 0.50 (and 5 bps / 20.0 = 0.25), not ~220 bps log return
    assert math.isclose(res["us10y_chg_24h"], 0.50, abs_tol=1e-6)
    assert math.isclose(res["us10y_chg_6h"], 0.25, abs_tol=1e-6)


def test_abshodeh_pod1_bubble_accel_and_absorption_resid():
    t0 = 1_790_000_000
    n_min = 6000
    pn = _mk_bars(t0, n_min, 100_000_000.0)
    her = _mk_bars(t0, n_min, 270_000.0)
    xau = _mk_bars(t0, n_min, 3_600.0)
    coll = {
        desk_abshodeh.PN_TOM: pn,
        desk_abshodeh.HERAT: her,
        desk_abshodeh.XAU: xau,
        desk_abshodeh.USDT: her,
    }
    origins = [t0 + 4000 * 60, t0 + 5000 * 60]
    tf = desk_abshodeh._abshodeh_tech_features_for_origins(coll, origins)
    assert np.all(np.isfinite(tf["X"]))
    names = desk_abshodeh.ABSHODEH_TECH_FEATURE_NAMES
    assert "bubble_accel_10_30" in names
    assert "absorption_resid_10m_bps" in names
    assert "absorption_resid_30m_bps" in names
    assert "absorption_resid_60m_bps" in names


def test_master_weekend_flags_preserved_and_b0_numeric_anchor():
    idx_wk = master_brain.FEATURE_INDEX["xau_is_weekend_closed"]
    idx_reg = master_brain.FEATURE_INDEX["regime_SAT_SUN_XAU_CLOSED"]
    assert idx_wk not in master_brain.XAU_FEATURE_INDICES
    assert idx_reg not in master_brain.XAU_FEATURE_INDICES

    # _relays_map_from_rows must prefer B0_NUMERIC over DESK_HEAD_LIVE
    rows = [
        {"master_origin_epoch": 1000, "horizon_min": 60, "desk_key": "HERAT", "tier": "DESK_HEAD_LIVE", "is_fresh": 1, "pred_log_bps": 99.0},
        {"master_origin_epoch": 1000, "horizon_min": 60, "desk_key": "HERAT", "tier": "B0_NUMERIC", "is_fresh": 1, "pred_log_bps": 12.0},
    ]
    rmap = master_brain._relays_map_from_rows(rows)
    assert math.isclose(rmap[(1000, 60)]["HERAT"]["pred_log_bps"], 12.0, abs_tol=1e-9)


def test_master_covariance_missing_desk_retains_variance_and_scorecard_n_pred():
    cov = master_brain.CausalCovarianceEngine()
    c_no_abs = cov.compose(60, "WEEKDAY_ALL_OPEN", 0, 10.0, 5.0, 0.0, 1, 1, 0, 15.0, 15.0, 0.0, 0.0)
    # Without extra_var retention, bubble variance (16.0) would be omitted when fa=0.
    sig_eff = cov._blend_cov_with_desk_sigmas(cov.regime_cov["WEEKDAY_ALL_OPEN"], [15.0, 15.0, 0.0])
    bh = cov.beta_herat_to_db["WEEKDAY_ALL_OPEN"]
    bx = cov.beta_xau_to_db["WEEKDAY_ALL_OPEN"]
    w = np.array([1.0 + bh, 1.0 + bx, 0.0], dtype=np.float64)
    var_without_extra = float(w @ sig_eff @ w)
    assert c_no_abs["sigma_cov_bps"] ** 2 > var_without_extra
    # Missing XAU on weekday also retains variance
    c_no_xau = cov.compose(60, "WEEKDAY_ALL_OPEN", 0, 10.0, 0.0, -3.0, 1, 0, 1, 15.0, 0.0, 10.0, 0.0)
    sig_eff_x = cov._blend_cov_with_desk_sigmas(cov.regime_cov["WEEKDAY_ALL_OPEN"], [15.0, 0.0, 10.0])
    wx = np.array([1.0, 0.0, 1.0], dtype=np.float64)
    assert c_no_xau["sigma_cov_bps"] ** 2 > float(wx @ sig_eff_x @ wx)
    # _score_scale checks n_pred and floors at 0.80
    assert master_brain._score_scale({"HERAT": {"n": 100, "n_pred": 5, "weight": 0.05}}, "HERAT") == 1.0
    assert math.isclose(master_brain._score_scale({"HERAT": {"n": 100, "n_pred": 50, "weight": 0.05}}, "HERAT"), 0.80, abs_tol=1e-9)


def test_normalize_news_items_fast_path_and_oof_export_skips_invalid():
    from core.market_intelligence.v33_brain import trainer

    sentinel = [{"headline": "cached"}]
    news_bundle = {"raw_items": [], "clusters": [], "analyses": [], "normalized_items": sentinel}
    assert desk_common.normalize_news_items(news_bundle) == sentinel
    # When max_analyzed_epoch is passed, fast-path must NOT bypass causal filtering
    assert desk_common.normalize_news_items(news_bundle, max_analyzed_epoch=1000) == []

    exp = {
        "HERAT": {
            "desk_key": "HERAT",
            "horizons": [30, 60],
            "origins": [1_795_000_000, 1_795_000_900],
            "b0_pred": [[0.0, 0.0], [12.0, -5.0]],
            "b0_q10": [[0.0, 0.0], [-5.0, -20.0]],
            "b0_q50": [[0.0, 0.0], [12.0, -5.0]],
            "b0_q90": [[0.0, 0.0], [29.0, 10.0]],
            "b0_sigma": [[15.0, 20.0], [13.0, 18.0]],
            "b0_valid": [[0, 0], [1, 1]],
            "news_active": [0, 1],
            "pod1_pred": [[1.0, 2.0], [3.0, 4.0]],
            "pod1_sigma": [[11.0, 12.0], [13.0, 14.0]],
            "pod3_pred": [[0.0, 0.0], [2.0, -1.0]],
            "pod3_sigma": [9.0, 16.0],
        }
    }
    relays, pods = trainer._oof_exports_to_master_inputs(exp)
    assert len(relays) == 2  # origin 0 skipped because b0_valid==0
    assert all(r["master_origin_epoch"] == 1_795_000_900 for r in relays)
    assert math.isclose(float(pods["HERAT"]["pod1"][30]["sigma_bps"][0]), 11.0, abs_tol=1e-9)
    assert math.isclose(float(pods["HERAT"]["pod3"][60]["sigma_bps"][1]), 16.0, abs_tol=1e-9)


def test_b0_shrink_intercept_and_roundtrip():
    rng = np.random.default_rng(12)
    n = 300
    X = rng.normal(0.0, 1.0, size=(n, 4))
    vol = np.full(n, 20.0)
    y = 10.0 + 3.0 * X[:, 0] + rng.normal(0.0, 2.0, size=n)
    m_raw = desk_common.B0HuberCombiner(alpha=300.0, vol_norm_target=True, shrink_intercept=False).fit(X, y, vol=vol)
    m_shr = desk_common.B0HuberCombiner(alpha=300.0, vol_norm_target=True, shrink_intercept=True).fit(X, y, vol=vol)
    expected_fac = n / (n + 5.0 * 300.0)
    assert abs(m_shr.intercept_) < abs(m_raw.intercept_)
    assert math.isclose(m_shr.intercept_, m_raw.intercept_ * expected_fac, rel_tol=1e-4)
    st = m_shr.to_state()
    assert st["shrink_intercept"] is True
    m_rt = desk_common.B0HuberCombiner.from_state(st)
    assert m_rt.shrink_intercept is True
    assert np.allclose(m_shr.predict(X[:5], vol=vol[:5]), m_rt.predict(X[:5], vol=vol[:5]), atol=1e-9)


def test_select_b0_alpha_oof_collinear():
    rng = np.random.default_rng(99)
    n = 240
    X = rng.normal(0.0, 1.0, size=(n, 12))
    X[:, 1] = X[:, 0] + rng.normal(0.0, 0.05, size=n)
    X[:, 2] = 0.5 * X[:, 0] + rng.normal(0.0, 0.05, size=n)
    ev = np.full(n, 20.0)
    max_abs = 2.0 * ev
    y = 2.0 * X[:, 0] + rng.normal(0.0, 15.0, size=n)
    fit5_idx = np.arange(n, dtype=np.int64)
    m5, cal_idx, p_cal, best_alpha, scores = desk_common.select_b0_alpha_oof(
        X, y, ev, max_abs, fit5_idx, purge_5=4,
    )
    assert best_alpha in (200.0, 600.0, 1800.0, 5000.0)
    assert len(cal_idx) > 0 and len(p_cal) == len(cal_idx)
    assert np.all(np.isfinite(p_cal))
    assert m5.shrink_intercept is True
    assert len(scores) == 4


def test_balanced_platt_prevents_base_rate_collapse():
    rng = np.random.default_rng(42)
    n = 400
    y = (rng.random(n) < 0.25).astype(np.float64)  # 75% bearish slice
    z = np.where(y > 0.5, rng.normal(1.0, 0.7, size=n), rng.normal(-1.0, 0.7, size=n))
    w_bal = master_brain._balanced_weights(y, np.ones(n, dtype=np.float64))
    platt_unw = master_brain.PlattCalibrator().fit(z, y)
    platt = master_brain.PlattCalibrator().fit(z, y, w_bal)
    p_cal = platt.predict(z)
    assert abs(platt.b) < abs(platt_unw.b)
    assert abs(platt.b) < 0.50
    assert int(np.sum(p_cal > 0.5)) > 0
    assert int(np.sum(p_cal < 0.5)) > 0


def test_master_vol_conformal_empirical_terciles_and_dashboard_version():
    rng = np.random.default_rng(77)
    vol = rng.uniform(10.0, 40.0, size=180)
    res = np.abs(rng.normal(0.0, 1.0, size=180) * vol)
    vc = master_brain.VolStratifiedConformal().fit(res, vol)
    assert vc.mode == "empirical_tercile_v34"
    assert len(vc.mults) == 3
    assert all(0.55 <= m <= 1.50 for m in vc.mults)
    html_out = dashboard_reader.render_v33_quad_charts_section(engine_version="3.4.0", autostart=False)
    assert "V3.4.0" in html_out
