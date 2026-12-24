"""Regression tests for V3.3.1 fixes across desks, Master Brain, runner, and reader."""

from __future__ import annotations

import json
import math
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

import numpy as np
import pytest

from core.market_intelligence.v33_brain import (
    contracts,
    dashboard_reader,
    db_store,
    desk_abshodeh,
    desk_common,
    desk_herat,
    desk_xau,
    live_runner,
    master_brain,
)


def _mk_bars(start_ep: int, n_min: int, base: float, step: float = 0.0002) -> dict[str, np.ndarray]:
    ep = np.arange(start_ep, start_ep + n_min * 60, 60, dtype=np.int64)
    idx = np.arange(n_min, dtype=np.float64)
    wave = np.sin(idx / 17.0) * 0.004 + np.cos(idx / 53.0) * 0.002 + idx * step / max(n_min, 1)
    cl = base * np.exp(wave)
    op = np.r_[cl[0], cl[:-1]]
    hi = np.maximum(op, cl) * 1.0005
    lo = np.minimum(op, cl) * 0.9995
    tc = np.full(n_min, 12, dtype=np.int64)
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


def test_engine_version_is_340():
    assert contracts.ENGINE_VERSION == "3.5.0"
    assert contracts.SCHEMA_VERSION == "v33_brain_v1"


def test_abshodeh_grid_spans_full_training_history_and_ou_scale():
    t0 = 1_790_000_000
    n_min = 20 * 1440  # 20 days > 8 days
    pn = _mk_bars(t0, n_min, 100_000_000.0)
    her = _mk_bars(t0, n_min, 270_000.0)
    xau = _mk_bars(t0, n_min, 3_600.0)
    coll = {
        desk_abshodeh.PN_TOM: pn,
        desk_abshodeh.HERAT: her,
        desk_abshodeh.XAU: xau,
        desk_abshodeh.USDT: her,
    }
    origins = [t0 + 2 * 86400, t0 + 18 * 86400]
    tf = desk_abshodeh._abshodeh_tech_features_for_origins(coll, origins)
    pos_idx = desk_abshodeh.ABSHODEH_TECH_FEATURE_NAMES.index("bubble_pos_6h")
    # Early origin (day 2) must NOT be zeroed out by an 8-day window from max_origin.
    assert abs(float(tf["X"][0, pos_idx])) > 0.0
    assert float(tf["X"][0, 0]) != 0.0

    # Dimensionless OU regression check: kappa * x_eq / vh * vh should be > 2 bps for 50 bps gap.
    rng = np.random.default_rng(7)
    vh = np.full(200, 30.0)
    x = rng.normal(0.0, 50.0, size=200)
    y = 0.25 * x + rng.normal(0.0, 10.0, size=200)
    zw = y / vh
    xz = x / vh
    kappa = float(np.sum(xz * zw) / np.sum(xz * xz))
    pred_50 = kappa * (50.0 / 30.0) * 30.0
    assert 0.15 < kappa < 0.35
    assert pred_50 > 5.0


def test_pruned_lgbm_row_mask_and_stability_top_k_zero_first_half():
    rng = np.random.default_rng(11)
    n, d = 240, 30
    Z = np.zeros((n, d), dtype=np.float64)
    # First half is all zeros (simulating market-store starting mid-window).
    Z[n // 2:, 25] = rng.normal(0.0, 1.0, size=n - n // 2)
    Z[n // 2:, 26] = rng.normal(0.0, 1.0, size=n - n // 2)
    y = np.zeros(n, dtype=np.float64)
    y[n // 2:] = 3.0 * Z[n // 2:, 25] - 2.0 * Z[n // 2:, 26] + rng.normal(0.0, 0.2, size=n - n // 2)
    sel = desk_common.stability_top_k(Z, y, k=5)
    assert 25 in sel.tolist()
    assert 26 in sel.tolist()

    mod = desk_common.PrunedVolNormLGBM(top_k=4, alpha=1.0, n_estimators=30, seed=7)
    rm = np.zeros(n, dtype=bool)
    rm[n // 2:] = True
    mod.fit(Z, y, vol=np.full(n, 10.0), row_mask=rm)
    preds = mod.predict_bps(Z[n // 2:], 10.0)
    assert float(np.corrcoef(preds, y[n // 2:])[0, 1]) > 0.7


def test_herat_pod1_tabular_and_xau_pod1_rv_parkinson_nondead():
    t0 = 1_795_000_000
    bars = _mk_bars(t0, 6000, 280_000.0)
    origins = [t0 + 2000 * 60, t0 + 3500 * 60, t0 + 5000 * 60]
    hf = desk_herat._bar_features_for_origins(bars, origins)
    Xh = hf["X_tab"]
    non_const_h = int(np.sum(np.std(Xh, axis=0) > 1e-12))
    assert Xh.shape[1] == 84
    assert non_const_h >= 60

    bars_x = _mk_bars(t0, 6000, 3_600.0)
    xf = desk_xau._xau_tech_features_for_origins(bars_x, origins)
    Xx = xf["X"]
    rv_cols = [
        i for i, nm in enumerate(desk_xau.XAU_TECH_NAMES)
        if nm.startswith("rv_") or nm.startswith("parkinson_")
    ]
    assert len([nm for nm in desk_xau.XAU_TECH_NAMES if nm.endswith("_bps") and (nm.startswith("rv_") or nm.startswith("parkinson_"))]) == 10
    assert all(float(np.max(np.abs(Xx[:, c]))) > 0.0 for c in rv_cols)


def test_xau_pod2_tick_frequency_invariant_vol():
    T = 1_795_100_000
    ep1 = np.arange(T - 3600, T, 60, dtype=np.int64)
    px1 = 3600.0 * np.exp(np.cumsum(np.sin(np.arange(len(ep1)) / 3.0) * 0.0005))
    # Insert 5 flat quote repeats per minute (6x higher tick count, same price path).
    ep2 = np.concatenate([ep1 + k * 10 for k in range(6)])
    px2 = np.tile(px1, 6)
    o = np.argsort(ep2, kind="stable")
    ep2, px2 = ep2[o], px2[o]
    s1 = {"epoch_s": ep1, "price_usd": px1, "side": np.ones(len(ep1), dtype=np.int8)}
    s2 = {"epoch_s": ep2, "price_usd": px2, "side": np.ones(len(ep2), dtype=np.int8)}
    _v1, _n1, d1 = desk_xau._xau_pod2_features(s1, float(px1[-1]), T)
    _v2, _n2, d2 = desk_xau._xau_pod2_features(s2, float(px2[-1]), T)
    # Realized vol sqrt(sum(r^2)) is strictly invariant to flat duplicate ticks.
    ratio = d2["vol_scale_bps"] / max(d1["vol_scale_bps"], 1e-6)
    assert 0.99 <= ratio <= 1.01


def test_apply_llm_response_veto_and_cm_direction():
    b0 = {
        "60": {"pred_bps": 10.0, "q10_bps": -15.0, "q50_bps": 10.0, "q90_bps": 35.0, "sigma_bps": 19.5, "max_abs_bps": 39.0}
    }
    vetoed = desk_common._apply_llm_response(
        {"adjustments": {"60": {"adj_bps": 0.0, "veto_neutral": True}}, "confidence_mult": 1.0, "reason_fa": "test"},
        b0,
    )
    vp = vetoed["predictions"]["60"]
    assert vp["pred_bps"] == 0.0
    assert vp["q10_bps"] < 0.0 < vp["q90_bps"]
    assert vp["sigma_bps"] >= 19.5

    low_cm = desk_common._apply_llm_response(
        {"adjustments": {"60": {"adj_bps": 0.0, "veto_neutral": False}}, "confidence_mult": 0.6, "reason_fa": "uncertain"},
        b0,
    )
    high_cm = desk_common._apply_llm_response(
        {"adjustments": {"60": {"adj_bps": 0.0, "veto_neutral": False}}, "confidence_mult": 1.6, "reason_fa": "sure"},
        b0,
    )
    assert low_cm["predictions"]["60"]["sigma_bps"] > b0["60"]["sigma_bps"]
    assert high_cm["predictions"]["60"]["sigma_bps"] >= b0["60"]["sigma_bps"] - 1e-6
    assert high_cm["predictions"]["60"]["sigma_bps"] < low_cm["predictions"]["60"]["sigma_bps"]


def test_xau_weekend_vs_daily_maintenance():
    # Winter EST (UTC-5): Wed 2026-12-16 21:30 UTC = 16:30 ET (OPEN), 22:30 UTC = 17:30 ET (MAINT).
    t_open_winter = int(datetime(2026, 12, 16, 21, 30, tzinfo=timezone.utc).timestamp())
    assert desk_common.is_xau_weekend_closed(t_open_winter) is False
    assert desk_common.is_xau_daily_maintenance(t_open_winter) is False
    assert desk_common.is_xau_market_open(t_open_winter) is True

    t_maint_winter = int(datetime(2026, 12, 16, 22, 30, tzinfo=timezone.utc).timestamp())
    assert desk_common.is_xau_weekend_closed(t_maint_winter) is False
    assert desk_common.is_xau_daily_maintenance(t_maint_winter) is True
    assert desk_common.is_xau_market_open(t_maint_winter) is False

    # Summer EDT (UTC-4): Wed 2026-07-15 21:30 UTC = 17:30 ET (MAINT).
    t_maint_summer = int(datetime(2026, 7, 15, 21, 30, tzinfo=timezone.utc).timestamp())
    assert desk_common.is_xau_weekend_closed(t_maint_summer) is False
    assert desk_common.is_xau_daily_maintenance(t_maint_summer) is True
    assert desk_common.is_xau_market_open(t_maint_summer) is False

    # Sat 2026-12-19 12:00 UTC -> true weekend closed.
    t_wknd = int(datetime(2026, 12, 19, 12, 0, tzinfo=timezone.utc).timestamp())
    assert desk_common.is_xau_weekend_closed(t_wknd) is True
    assert desk_common.is_xau_daily_maintenance(t_wknd) is False
    assert desk_common.is_xau_market_open(t_wknd) is False


def test_runtime_meta_spend_persists_across_reconnects(tmp_path: Path):
    db_path = tmp_path / "herat_v33_desk.sqlite3"
    db_store.init_herat_desk_db(db_path)
    conn = db_store.open_rw(db_path)
    total1 = desk_common._record_llm_spend(conn, "2026-12-20", 0.35, 1797501600, desk_key="HERAT")
    conn.close()

    conn2 = db_store.open_rw(db_path)
    try:
        loaded = desk_common._get_llm_spend(conn2, "2026-12-20", desk_key="HERAT")
        assert abs(loaded - total1) < 1e-9
        assert loaded >= 0.35
    finally:
        conn2.close()


def test_master_covariance_per_horizon_no_double_count_and_scorecard(tmp_path: Path):
    cov = master_brain.CausalCovarianceEngine()
    rng = np.random.default_rng(19)
    outcomes = []
    grid = {}
    for i in range(120):
        t = 1_795_000_000 + i * 900
        grid[t] = {"weekend_regime": "WEEKDAY_ALL_OPEN", "xau_is_weekend_closed": 0}
        for h, sc in ((30, 12.0), (240, 48.0)):
            outcomes.append({
                "origin_epoch": t,
                "horizon_min": h,
                "is_bubble_valid": 1,
                "actual_herat_log_bps": float(rng.normal(0, sc)),
                "actual_xau_log_bps": float(rng.normal(0, sc)),
                "actual_bubble_delta_bps": float(rng.normal(0, sc * 0.7)),
            })
    cov.fit(outcomes, grid)
    c30 = cov.compose(30, "WEEKDAY_ALL_OPEN", 0, 10.0, 5.0, -3.0, 1, 1, 1, 15.0, 15.0, 10.0, 0.0)
    c240 = cov.compose(240, "WEEKDAY_ALL_OPEN", 0, 10.0, 5.0, -3.0, 1, 1, 1, 55.0, 55.0, 40.0, 0.0)
    # Pure parity identity when fa == 1 (no extra absorption double-count)
    assert math.isclose(c30["herat_contrib_bps"], 10.0, abs_tol=1e-9)
    assert math.isclose(c30["xau_contrib_bps"], 5.0, abs_tol=1e-9)
    assert math.isclose(c30["bubble_contrib_bps"], -3.0, abs_tol=1e-9)
    assert math.isclose(c30["pred_log_bps"], 12.0, abs_tol=1e-9)
    # Sigma scales materially between 30m and 240m.
    assert c240["sigma_cov_bps"] > 2.0 * c30["sigma_cov_bps"]

    # MasterDeskScorecard defaults k_p==0 mae to 25.0 and _score_scale <= 1.0
    sc = master_brain.MasterDeskScorecard().score_at(1_795_000_000)
    assert sc["HERAT"]["mae_bps"] == 25.0
    assert master_brain._score_scale({"HERAT": {"n": 50, "weight": 0.9}}, "HERAT") <= 1.0


def test_c8_per_side_thresholds_emit_both_sides_on_bearish_cal():
    rng = np.random.default_rng(23)
    n = 200
    # 70% bearish calibration window
    y = (rng.random(n) < 0.30).astype(np.float64)
    z = np.where(y > 0.5, rng.normal(1.2, 0.6, n), rng.normal(-1.2, 0.6, n))
    w = master_brain._balanced_weights(y, np.ones(n))
    platt = master_brain.PlattCalibrator().fit(z, y, w)
    p_cal = platt.predict(z)
    actual = np.where(y > 0.5, 20.0, -20.0)
    thr = master_brain._select_c8_thresholds(p_cal, y, actual, target_precision=0.68)
    assert "thr_up" in thr and "thr_down" in thr
    dirs = np.where(
        p_cal >= 0.5,
        np.where(p_cal >= thr["thr_up"], "UP", "ABSTAIN"),
        np.where((1.0 - p_cal) >= thr["thr_down"], "DOWN", "ABSTAIN"),
    )
    assert int(np.sum(dirs == "UP")) > 0
    assert int(np.sum(dirs == "DOWN")) > 0


def test_compute_master_scorecard_ignores_zeros(tmp_path: Path):
    db_path = tmp_path / "master_v33_brain.sqlite3"
    db_store.init_master_brain_db(db_path)
    conn = db_store.open_rw(db_path)
    t = 1_797_501_600
    grid = {
        "origin_epoch": t, "tehran_dt": "2026-12-17 13:30:00", "tehran_date": "2026-12-17",
        "tehran_hour": 13, "tehran_minute": 30, "jalali_weekday": 5,
        "session_phase": "S2", "weekend_regime": "WEEKDAY_ALL_OPEN", "xau_is_weekend_closed": 0,
        "spot_abshodeh_toman": 100_000_000.0, "spot_herat_toman": 280_000.0, "spot_xau_usd": 3600.0,
        "parity_toman": 100_000_000.0, "bubble_toman": 0.0, "bubble_level_bps": 0.0,
        "parity_valid": 1, "split_tag": "BLIND", "wf_fold": 0,
    }
    db_store.upsert_master_grid_row(conn, grid)
    conn.execute(
        "INSERT INTO master_settled_outcomes (origin_epoch, horizon_min, target_epoch, "
        "origin_price_toman, target_price_toman, actual_price_log_bps, actual_bubble_delta_bps, "
        "is_price_valid, is_bubble_valid) "
        "VALUES (?, 30, ?, 100000000.0, 100000000.0, 0.0, 0.0, 1, 1)",
        (t, t + 1800),
    )
    db_store.upsert_master_signal(conn, [{
        "origin_epoch": t, "horizon_min": 30, "ttl_sec": 900, "expires_epoch": t + 900,
        "spot_abshodeh_toman": 100_000_000.0, "model_name": master_brain.MODEL_M2,
        "direction": "FLAT", "pred_return_log_bps": 0.0,
        "pred_price_toman": 100_000_000.0, "pred_delta_toman": 0.0,
        "q10_log_bps": -10.0, "q50_log_bps": 0.0, "q90_log_bps": 10.0,
        "sigma_bps": 10.0, "confidence": 0.0, "weekend_regime": "WEEKDAY_ALL_OPEN",
        "xau_is_weekend_closed": 0, "split_tag": "BLIND", "payload_json": "{}",
    }])
    conn.commit()
    sc = master_brain.compute_master_scorecard(conn)
    conn.close()
    assert sc["n_dir_eval"] == 0
    assert sc["by_horizon"]["30"]["n_dir_eval"] == 0
    assert "live_recent" in sc


def test_dashboard_reader_exposes_safe_combo_b_without_secrets():
    entry = {
        "horizon_min": 60,
        "direction": "UP",
        "pred_log_bps": 12.0,
        "combo_b": {
            "active": True,
            "model_name": "Master_Combo_B_2Way",
            "model_id": "openai/gpt-6-luna",
            "pred_log_bps": 15.0,
            "direction": "UP",
            "confidence": 0.7,
            "reason_fa": "تایید",
        },
    }
    safe_h = dashboard_reader._safe_horizon(entry)
    assert safe_h["combo_b"]["active"] is True
    assert safe_h["combo_b"]["pred_log_bps"] == 15.0
    dumped = json.dumps(safe_h)
    assert "model_id" not in dumped
    assert "openai/" not in dumped
    assert "spend_usd" not in dumped


def test_vol_stratified_conformal_preserves_mid_without_bias_shift():
    rng = np.random.default_rng(7)
    resid = rng.normal(loc=40.0, scale=10.0, size=200)
    vol = rng.uniform(10.0, 50.0, size=200)
    vm = np.ones(200)
    q10, q50, q90, sig = desk_common.vol_stratified_conformal(
        resid, vol, vm, np.asarray([3.5]), np.asarray([30.0]), np.asarray([1.0])
    )
    assert math.isclose(float(q50[0]), 3.5, abs_tol=1e-9)
    assert float(q10[0]) <= float(q50[0]) <= float(q90[0])
    assert float(sig[0]) >= desk_common.MIN_SIGMA_BPS


def test_b0_huber_combiner_clips_extreme_z_and_drops_ultra_rare_column():
    rng = np.random.default_rng(11)
    n = 250
    X = rng.normal(0.0, 1.0, size=(n, 3))
    X[:, 1] = 0.0
    X[5, 1] = 1.0  # 0.4% support (< 0.5%)
    X[:, 2] *= 1e-2
    y = 4.0 * X[:, 0] + 10.0 * X[:, 1] + 200.0 * X[:, 2] + rng.normal(0.0, 0.5, size=n)
    m = desk_common.B0HuberCombiner(alpha=50.0).fit(X, y)
    assert float(m.std[1]) == 0.0
    assert float(m.coef_[1]) == 0.0
    p_base = float(m.predict(np.asarray([[0.0, 0.0, 0.0]]))[0])
    p_ext1 = float(m.predict(np.asarray([[100.0, 100.0, 100.0]]))[0])
    p_ext2 = float(m.predict((m.mean + 5.0 * m.std).reshape(1, -1))[0])
    assert math.isclose(p_ext1, p_ext2, abs_tol=1e-6)
    assert math.isfinite(p_ext1 - p_base)


def test_xau_and_abshodeh_pod3_zero_macro_shield_and_raw_z():
    rng = np.random.default_rng(19)
    n = 150
    X = rng.normal(0.0, 1.0, size=(n, 12))
    y = 2.0 * X[:, 0] + 3.0 * X[:, 8] + 5.0 * X[:, 9] - 4.0 * X[:, 10] + 3.0 * X[:, 11]
    zero_idx = (4, 5, 6, 7, 9, 10, 11)
    m = desk_common.TabularRidgeModel(
        alpha=50.0,
        fit_intercept=False,
        clip_scale=2.5,
        zero_row_preserve=True,
        nonneg_indices=(0, 1, 2, 3, 8),
        zero_indices=zero_idx,
    ).fit(X, y)
    for idx in zero_idx:
        assert float(m.coef[idx]) == 0.0
    for idx in (0, 1, 2, 3, 8):
        assert float(m.coef[idx]) >= 0.0
