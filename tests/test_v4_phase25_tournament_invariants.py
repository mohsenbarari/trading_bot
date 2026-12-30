"""Phase 2.5 tests: drift-neutralization anti-collapse across 7 algos, rolling splits, Lee-Ready & TD 1h."""

from __future__ import annotations

from datetime import date, datetime, timezone
from pathlib import Path
import sqlite3
import sys

import numpy as np

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from core.market_intelligence.v4_brain.clock_calendar import tehran_day_epoch
from core.market_intelligence.v4_brain.desk_xau import build_xau_twelvedata_1h_dataset
from core.market_intelligence.v4_brain.modeling import (
    ALL_ALGO_FAMILIES,
    V4TabularPodModel,
    evaluate_predictions,
    purged_walk_forward_splits,
)
from core.market_intelligence.v4_brain.offer_engine import scan_herat_stream_to_grid


def test_all_7_algos_drift_neutralization_prevents_one_sided_collapse() -> None:
    rng = np.random.default_rng(77)
    n = 360
    X = rng.normal(size=(n, 6))
    # Huge +50 bps constant secular bull drift + genuine symmetric signal X[:, 0]
    y = 50.0 + 18.0 * X[:, 0] - 10.0 * X[:, 1] + rng.normal(0.0, 12.0, size=n)
    # Zero-drift symmetric target for balanced direction classification anti-collapse check
    y0 = 18.0 * X[:, 0] - 10.0 * X[:, 1] + rng.normal(0.0, 12.0, size=n)
    X_tr, y_tr = X[:260], y[:260]
    X_te, y_te = X[260:], y[260:]
    y0_tr, y0_te = y0[:260], y0[260:]
    tr_med = float(np.median(y_tr))

    for kind in ALL_ALGO_FAMILIES:
        model = V4TabularPodModel(kind=kind, demean_target=True).fit(X_tr, y_tr)
        pr, ql, qh, pb = model.predict(X_te)
        assert np.all(np.isfinite(pr)), f"{kind} produced non-finite pred"
        assert np.all(ql <= pr) and np.all(pr <= qh), f"{kind} violated quantile ordering"
        assert np.all((pb >= 0.01) & (pb <= 0.99)), f"{kind} violated prob bounds"
        # Round-trip drift restoration recovers +50 bps accurately
        assert abs(float(np.mean(pr)) - float(np.mean(y_te))) < 8.0, f"{kind} lost drift center: {np.mean(pr)}"
        # Demeaned signal component remains balanced (zero one-sided collapse; prob_up=None since pr is drift-shifted)
        m_sig = evaluate_predictions(y_te - tr_med, pr - tr_med, q10=ql - tr_med, q90=qh - tr_med)
        assert 0.20 <= m_sig["pred_up_share"] <= 0.80, f"{kind} collapsed sig_up={m_sig['pred_up_share']}"
        # Prob_up reflects true P(y > 0) under +50 bps bull drift
        assert float(np.mean(pb)) > 0.55, f"{kind} pb failed to reflect +50 bps drift: {np.mean(pb)}"

        # Under zero drift, both regression signal (centered on train median) and classifier must remain balanced
        m0 = V4TabularPodModel(kind=kind, demean_target=True).fit(X_tr, y0_tr)
        pr0, ql0, qh0, pb0 = m0.predict(X_te)
        y0_med = float(np.median(y0_tr))
        ev0_sig = evaluate_predictions(y0_te - y0_med, pr0 - y0_med, q10=ql0 - y0_med, q90=qh0 - y0_med)
        ev0_clf = evaluate_predictions(y0_te, pr0, q10=ql0, q90=qh0, prob_up=pb0)
        assert 0.20 <= ev0_sig["pred_up_share"] <= 0.80, f"{kind} zero-drift collapsed pred_up={ev0_sig['pred_up_share']}"
        assert 0.25 <= ev0_clf["clf_up_share"] <= 0.75, f"{kind} zero-drift collapsed clf_up={ev0_clf['clf_up_share']}"


def test_rolling_window_purged_splits() -> None:
    epochs = np.arange(0, 120 * 86_400, 3_600, dtype=np.int64)
    folds = purged_walk_forward_splits(
        epochs, n_folds=5, min_train_frac=0.40, embargo_sec=14_400, rolling_train_sec=30 * 86_400
    )
    assert len(folds) == 5
    for f in folds:
        assert f.test_start_epoch - f.train_end_epoch >= 14_400
        assert f.train_end_epoch - f.train_start_epoch <= 30 * 86_400 + 3_600


def test_herat_lee_ready_quote_rule_and_qty_weights_and_causality(tmp_path: Path) -> None:
    dbp = tmp_path / "herat_offers.sqlite3"
    con = sqlite3.connect(str(dbp))
    con.execute(
        "CREATE TABLE herat_offers (occurred_epoch INTEGER, event_type TEXT, settlement TEXT, trade_form TEXT, side TEXT, price_toman REAL, quantity REAL)"
    )
    t0 = tehran_day_epoch(date(2026, 12, 28), 11, 0, 0)
    rows = [
        (t0, "OFFER", "TOMORROW", "PAPER_NORMAL", "BUY", 280_000.0, None),
        (t0 + 5, "OFFER", "TOMORROW", "PAPER_NORMAL", "SELL", 281_000.0, None),
        # Large buyer-initiated trade at ask (281_000, qty=10)
        (t0 + 10, "TRADE", "TOMORROW", "PAPER_NORMAL", "UNKNOWN", 281_000.0, 10.0),
        # Small seller-initiated trade at bid (280_000, qty=1)
        (t0 + 20, "TRADE", "TOMORROW", "PAPER_NORMAL", "UNKNOWN", 280_000.0, 1.0),
        # Future trade after grid timestamp t0+30
        (t0 + 90, "TRADE", "TOMORROW", "PAPER_NORMAL", "UNKNOWN", 275_000.0, 50.0),
    ]
    con.executemany("INSERT INTO herat_offers VALUES (?, ?, ?, ?, ?, ?, ?)", rows)
    con.commit()
    con.close()

    grid = np.array([t0 + 30], dtype=np.int64)
    X_u, names = scan_herat_stream_to_grid(grid, herat_cache_db=dbp, window_sec=900, use_trade_quantity_weights=False)
    X_q, _ = scan_herat_stream_to_grid(grid, herat_cache_db=dbp, window_sec=900, use_trade_quantity_weights=True)
    inf_idx = names.index("hr_trade_inferred_imbalance_15m")
    assert abs(X_u[0, inf_idx]) < 1e-6  # 1 buy vs 1 sell uniform -> 0.0
    assert X_q[0, inf_idx] > 0.30       # qty=10 buy vs qty=1 sell -> strongly positive!

    # Zero-lookahead: mutate future row dramatically and assert grid at t0+30 identical
    con = sqlite3.connect(str(dbp))
    con.execute("UPDATE herat_offers SET price_toman = 299000, quantity = 999 WHERE occurred_epoch = ?", (t0 + 90,))
    con.commit()
    con.close()
    X_q2, _ = scan_herat_stream_to_grid(grid, herat_cache_db=dbp, window_sec=900, use_trade_quantity_weights=True)
    assert np.allclose(X_q, X_q2)


def test_build_xau_twelvedata_1h_dataset_synthetic(tmp_path: Path) -> None:
    dbp = tmp_path / "xau_td.sqlite3"
    con = sqlite3.connect(str(dbp))
    con.execute(
        "CREATE TABLE xau_twelvedata_bars (interval TEXT, bar_epoch INTEGER, open REAL, high REAL, low REAL, close REAL, volume REAL, updated_epoch INTEGER, PRIMARY KEY (interval, bar_epoch))"
    )
    rng = np.random.default_rng(9)
    t0 = int(datetime(2026, 11, 2, 0, 0, tzinfo=timezone.utc).timestamp())
    px = 3600.0
    rows = []
    for i in range(180):
        px += float(rng.normal(0.0, 4.0))
        rows.append(("1h", t0 + i * 3600, px, px + 3.0, px - 3.0, px, 0.0, t0))
    con.executemany("INSERT INTO xau_twelvedata_bars VALUES (?, ?, ?, ?, ?, ?, ?, ?)", rows)
    con.commit()
    con.close()

    ds = build_xau_twelvedata_1h_dataset(xau_inst_db=dbp, intermarket_db=tmp_path / "none.sqlite3")
    assert len(ds["grid_epochs"]) > 80
    assert np.all(np.isfinite(ds["X_pod1"]))
    assert np.sum(np.isfinite(ds["targets"][60])) > 60
    assert np.sum(np.isfinite(ds["targets"][240])) > 50
