"""Phase 3 tests for Desk Heads, Master Topologies A/B/C, Conformal bands, and AI fail-open guardrails."""

from __future__ import annotations

from datetime import date
from pathlib import Path
import sqlite3
import sys

import numpy as np

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from core.market_intelligence.v4_brain.ai_agents import (
    evaluate_ai_case,
    should_trigger_ai,
)
from core.market_intelligence.v4_brain.clock_calendar import tehran_day_epoch
from core.market_intelligence.v4_brain.db_store import open_db, settle_ledger_rows
from core.market_intelligence.v4_brain.desk_heads import (
    AdaptiveConformalBand,
    DESK_HEAD_METHODS,
    V4DeskHeadCombiner,
    _fit_calibrated_binary_logit,
)
from core.market_intelligence.v4_brain.master_brain import (
    TOPOLOGIES,
    align_desks_to_master_grid,
    run_master_topology_combiner,
    write_master_sample_to_db,
)
from core.market_intelligence.v4_brain.modeling import purged_walk_forward_splits


def test_convex_nonneg_ic_gate_and_calibrated_logit_invariants() -> None:
    assert DESK_HEAD_METHODS == ("CONVEX_NONNEG", "STRUCTURAL_BLEND")
    rng = np.random.default_rng(42)
    n = 260
    P = rng.normal(0.0, 15.0, size=(n, 3))
    probs = np.clip(0.5 + P / 50.0, 0.05, 0.95)
    # Pod 0 strongly positive, Pod 1 negative-IC noise, Pod 2 moderately positive
    y = 0.7 * P[:, 0] + 0.3 * P[:, 2] - 0.35 * P[:, 1] + rng.normal(0.0, 6.0, size=n)

    cx = V4DeskHeadCombiner("CONVEX_NONNEG").fit(P, probs, y)
    assert cx.weights is not None
    assert np.all(cx.weights >= 0.0) and abs(float(np.sum(cx.weights)) - 1.0) < 1e-6
    assert cx.weights[1] == 0.0, f"negative-IC pod should be gated to 0.0: {cx.weights}"
    assert cx._active_mask is not None and bool(cx._active_mask[1]) is False

    # Zero-return bars excluded from calibrated logit AND weak/negative-IC desk stays reachable
    y_zero = np.zeros(120, dtype=np.float64)
    y_zero[:40] = 10.0
    y_zero[40:80] = -10.0
    pb_neg = np.clip(0.5 - rng.normal(0.0, 0.25, size=(120, 2)), 0.05, 0.95)
    w_lg, b_lg = _fit_calibrated_binary_logit(pb_neg, y_zero, 2)
    assert float(np.sum(w_lg)) >= 0.20 - 1e-9, f"logit weights collapsed: {w_lg}"
    assert abs(b_lg) <= 0.80 * float(np.sum(w_lg)) + 1e-9, f"intercept dominates slope: w={w_lg}, b={b_lg}"

    # Verify diagonal monotonicity and span across 0.50
    hd_neg = V4DeskHeadCombiner("CONVEX_NONNEG").fit(rng.normal(0, 10, (120, 2)), pb_neg, y_zero)
    g = np.linspace(-30.0, 30.0, 25)
    pg = np.clip(0.5 + g / 100.0, 0.05, 0.95)
    _pr, ql, qh, pb_diag = hd_neg.predict(np.column_stack([g, g]), np.column_stack([pg, pg]))
    assert float(pb_diag[0]) < 0.50 < float(pb_diag[-1])
    assert np.all(np.diff(pb_diag) >= -1e-6)
    assert np.all(ql <= _pr) and np.all(_pr <= qh)


def test_adaptive_conformal_band_ordering_and_coverage() -> None:
    rng = np.random.default_rng(7)
    n = 300
    t0 = tehran_day_epoch(date(2026, 12, 1), 9, 0)
    ep = np.array([t0 + i * 900 for i in range(n)], dtype=np.int64)
    pr = rng.normal(0.0, 5.0, size=n)
    y = pr + rng.normal(0.0, 20.0, size=n)
    cal = AdaptiveConformalBand(alpha=0.20, window=150, min_settled=20)
    ql, qh = cal.calibrate_sequence(ep, pr, pr - 5.0, pr + 5.0, y, horizon_sec=3_600)
    assert np.all(ql <= pr) and np.all(pr <= qh)
    cov = float(np.mean((y[60:] >= ql[60:]) & (y[60:] <= qh[60:])))
    assert 0.65 <= cov <= 0.92


def test_master_topologies_and_db_settlement(tmp_path: Path) -> None:
    rng = np.random.default_rng(19)
    n = 200
    t0 = tehran_day_epoch(date(2026, 12, 1), 9, 0)
    ep = np.array([t0 + i * 900 for i in range(n)], dtype=np.int64)
    s = lambda: {"epochs": ep, "pred": rng.normal(0, 12, size=n), "prob_up": np.clip(rng.normal(0.5, 0.15, size=n), 0.1, 0.9)}
    hr, xau, bb, ap = s(), s(), s(), s()
    y = 0.4 * hr["pred"] + 0.4 * bb["pred"] + 0.2 * ap["pred"] + rng.normal(0, 6, size=n)
    aligned = align_desks_to_master_grid(ep, y, herat=hr, xau=xau, bubble=bb, abprice=ap)
    folds = purged_walk_forward_splits(ep, n_folds=3, min_train_frac=0.40, embargo_sec=14_400)

    for topo in TOPOLOGIES:
        res = run_master_topology_combiner(aligned, topology=topo, combiner="NONNEG_CONVEX", horizon_min=60, folds=folds)
        assert res["overall"]["n"] > 20
        assert "TIER_A_TOP25" in res["conviction_ladder"]

    # Master DB write + settlement roundtrip
    ohlcv_db = tmp_path / "ohlcv.sqlite3"
    ocon = sqlite3.connect(str(ohlcv_db))
    ocon.execute("CREATE TABLE minute_bars (series_code TEXT, bar_epoch INTEGER, open REAL, high REAL, low REAL, close REAL, tick_count INTEGER, trade_count INTEGER, buy_count INTEGER, sell_count INTEGER)")
    for i in range(n + 10):
        px = 100_000_000.0 + i * 50_000.0
        ocon.execute("INSERT INTO minute_bars VALUES ('ABSHODEH_PAPER_TOMORROW', ?, ?, ?, ?, ?, 5, 0, 2, 3)", (int(t0 + i * 900), px, px + 10_000, px - 10_000, px))
    ocon.commit()

    mdb = tmp_path / "master_v4.sqlite3"
    oos = res["oos_arrays"]
    write_master_sample_to_db(
        mdb, horizon_min=60, model_id="v4_test",
        epochs=oos["epochs"][:10],
        origin_prices=np.full(10, 100_000_000.0),
        pred_bps=oos["pred"][:10],
        q10_bps=oos["q10"][:10],
        q90_bps=oos["q90"][:10],
        prob_up=oos["prob_up"][:10],
        aligned=aligned,
        orig_indices=oos["indices"][:10],
        weights=res["weights_last_fold"],
    )
    with open_db(mdb) as con:
        st = settle_ledger_rows(con, table="master_signals_ledger", ohlcv_con=ocon, series_code="ABSHODEH_PAPER_TOMORROW", as_of_epoch=int(t0 + (n + 10) * 900), max_target_lag_sec=900)
        assert st["settled"] == 10
    ocon.close()


def test_ai_agents_fail_open_and_critic_guardrails() -> None:
    assert should_trigger_ai("CONFLICT_OR_SHOCK", desk_conflict_bps=30.0, l4_shock_active=False, conviction_tier="TIER_B")
    assert not should_trigger_ai("HIGH_CONVICTION_GUARD", desk_conflict_bps=30.0, l4_shock_active=True, conviction_tier="TIER_B")
    assert should_trigger_ai("HIGH_CONVICTION_GUARD", desk_conflict_bps=5.0, l4_shock_active=False, conviction_tier="TIER_A")

    # Bounded clamping
    def fake_ok(_mid: str, _sp: str, _uc: str):
        return ({"verdict": "DOWNGRADE_TO_FLAT", "confidence_adj": -0.99, "band_multiplier": 5.0, "trap_detected": True, "reasoning_fa": "تله آخر هفته"}, 0.002, 120, None)

    out = evaluate_ai_case({"horizon": 60}, mode="ANALYST_PLUS_CRITIC", call_fn=fake_ok)
    assert out["ai_used"] is True
    assert out["verdict"] == "DOWNGRADE_TO_FLAT"
    assert out["confidence_adj"] == -0.15  # clamped!
    assert out["band_multiplier"] == 1.8    # clamped!

    # Fail-open on error
    def fake_fail(_mid: str, _sp: str, _uc: str):
        return (None, 0.0, 50, "timeout")

    out_f = evaluate_ai_case({"horizon": 60}, mode="ANALYST_PLUS_CRITIC", call_fn=fake_fail)
    assert out_f["ai_used"] is False
    assert out_f["verdict"] == "CONFIRM"
    assert out_f["band_multiplier"] == 1.0
