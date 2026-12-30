"""Phase 2 tests for purged walk-forward, V4TabularPodModel, and Desks 1-4 DB roundtrips."""

from __future__ import annotations

from datetime import date
from pathlib import Path
import sqlite3
import sys

import numpy as np

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from core.market_intelligence.v4_brain.clock_calendar import tehran_day_epoch, xau_market_state
from core.market_intelligence.v4_brain.db_store import (
    open_db,
    settle_bubble_ledger_rows,
    settle_ledger_rows,
)
from core.market_intelligence.v4_brain.desk_abshodeh_price import (
    build_abshodeh_price_dataset,
    write_abshodeh_price_sample_to_db,
)
from core.market_intelligence.v4_brain.desk_bubble import (
    build_bubble_dataset,
    write_bubble_sample_to_db,
)
from core.market_intelligence.v4_brain.desk_herat import (
    build_herat_dataset,
    write_herat_sample_to_db,
)
from core.market_intelligence.v4_brain.desk_xau import (
    build_xau_dataset,
    write_xau_sample_to_db,
)
from core.market_intelligence.v4_brain.modeling import (
    V4TabularPodModel,
    evaluate_predictions,
    purged_walk_forward_splits,
)


def _create_mini_ohlcv(db_path: Path, days: int = 8) -> int:
    rng = np.random.default_rng(123)
    con = sqlite3.connect(str(db_path))
    con.execute(
        "CREATE TABLE minute_bars (series_code TEXT, bar_epoch INTEGER, open REAL, high REAL, low REAL, close REAL, tick_count INTEGER, trade_count INTEGER, buy_count INTEGER, sell_count INTEGER, PRIMARY KEY (series_code, bar_epoch))"
    )
    t0 = tehran_day_epoch(date(2026, 12, 14), 0, 0, 0)
    n_min = days * 1440
    # Step every 5 min for fast fixture
    eps = np.array([t0 + i * 300 for i in range(n_min // 5)], dtype=np.int64)
    hr = 280_000.0 + np.cumsum(rng.normal(0, 60.0, size=len(eps)))
    xau = 3_600.0 + np.cumsum(rng.normal(0, 0.8, size=len(eps)))
    usdt = 285_000.0 + np.cumsum(rng.normal(0, 70.0, size=len(eps)))
    ab = hr * xau * 0.10445300121560687 * (1.0 + rng.normal(0.005, 0.001, size=len(eps)))

    rows = []
    for i, ep in enumerate(eps):
        for sc, val in (
            ("HERAT_PAPER_TOMORROW", hr[i]),
            ("HERAT_PAPER_TODAY", hr[i] * 0.999),
            ("HERAT_CASH", hr[i] * 0.998),
            ("USDT_IRT", usdt[i]),
            ("XAUUSD", xau[i]),
            ("ABSHODEH_PAPER_TOMORROW", ab[i]),
            ("ABSHODEH_PHYSICAL_TOMORROW", ab[i] * 0.999),
            ("ABSHODEH_SWIM_TOMORROW", ab[i] * 1.002),
            ("ABSHODEH_REVERSE_TOMORROW", ab[i] * 0.998),
        ):
            v = float(val)
            rows.append((sc, int(ep), v, v * 1.0005, v * 0.9995, v, 5, 0, 2, 3))
    con.executemany("INSERT INTO minute_bars VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", rows)
    con.commit()
    con.close()
    return int(eps[-1])


def test_purged_walk_forward_embargo_and_tabular_invariants() -> None:
    epochs = np.arange(0, 200 * 900, 900, dtype=np.int64)
    folds = purged_walk_forward_splits(epochs, n_folds=4, min_train_frac=0.40, embargo_sec=14_400)
    assert len(folds) == 4
    for f in folds:
        assert f.test_start_epoch - f.train_end_epoch >= 14_400

    rng = np.random.default_rng(5)
    X = rng.normal(size=(180, 6))
    y = 20.0 * X[:, 0] - 12.0 * X[:, 1] + rng.normal(0, 8.0, size=180)
    for kind in ("ridge", "lgbm"):
        m = V4TabularPodModel(kind=kind).fit(X[:130], y[:130])
        pr, ql, qh, pb = m.predict(X[130:])
        assert np.all(np.isfinite(pr))
        assert np.all(ql <= pr) and np.all(pr <= qh)
        assert np.all((pb >= 0.0) & (pb <= 1.0))
        metrics = evaluate_predictions(y[130:], pr, q10=ql, q90=qh)
        assert metrics["mae_skill_pct"] > 0.0


def test_desks_1_to_4_datasets_closed_hours_and_db_settlement(tmp_path: Path) -> None:
    ohlcv_db = tmp_path / "mini_ohlcv.sqlite3"
    end_ep = _create_mini_ohlcv(ohlcv_db, days=8)
    intermarket_db = tmp_path / "missing_im.sqlite3"
    xau_inst_db = tmp_path / "missing_td.sqlite3"

    # Desk 1: Herat (Friday AM must be absent!)
    d_hr = build_herat_dataset(ohlcv_db=ohlcv_db, herat_cache_db=tmp_path / "no_hr.sqlite3")
    assert len(d_hr["grid_epochs"]) > 50
    for ep in d_hr["grid_epochs"]:
        from core.market_intelligence.v4_brain.clock_calendar import to_tehran_dt
        dt = to_tehran_dt(int(ep))
        assert not (dt.weekday() == 4 and dt.hour < 13)  # Fri AM excluded

    # Desk 2: XAU (17:00-17:59 ET maintenance must be absent!)
    d_xau = build_xau_dataset(ohlcv_db=ohlcv_db, intermarket_db=intermarket_db, xau_inst_db=xau_inst_db)
    assert len(d_xau["grid_epochs"]) > 100
    for ep in d_xau["grid_epochs"]:
        assert xau_market_state(int(ep)).is_open

    # Desk 3: Bubble (Friday IS open!)
    d_bb = build_bubble_dataset(ohlcv_db=ohlcv_db)
    assert len(d_bb["grid_epochs"]) > 50

    # Desk 4: Abshodeh Price
    d_ap = build_abshodeh_price_dataset(ohlcv_db=ohlcv_db)
    assert len(d_ap["grid_epochs"]) > 50

    # Write & settle sample rows across all 4 desks
    dummy = (np.full(5, 10.0), np.full(5, -40.0), np.full(5, 60.0), np.full(5, 0.62))
    ocon = sqlite3.connect(str(ohlcv_db))
    for ds, writer, sc, is_bb in (
        (d_hr, write_herat_sample_to_db, "HERAT_PAPER_TOMORROW", False),
        (d_xau, write_xau_sample_to_db, "XAUUSD", False),
        (d_bb, write_bubble_sample_to_db, "ABSHODEH_PAPER_TOMORROW", True),
        (d_ap, write_abshodeh_price_sample_to_db, "ABSHODEH_PAPER_TOMORROW", False),
    ):
        dbp = tmp_path / f"{ds['desk_key'].lower()}_v4.sqlite3"
        idx = list(range(5, 10))
        writer(dbp, dataset=ds, horizon_min=60, indices=idx, pod1_preds=dummy, pod2_preds=dummy, pod3_preds=dummy)
        with open_db(dbp) as con:
            vol_votes = con.execute("SELECT is_directional_vote FROM pod_signals_ledger WHERE pod_id LIKE '%VOL_CLOCK%'").fetchall()
            assert len(vol_votes) == 5 and all(r[0] == 0 for r in vol_votes)
            if is_bb:
                res = settle_bubble_ledger_rows(
                    con, table="pod_signals_ledger", ohlcv_con=ocon,
                    as_of_epoch=end_ep, max_target_lag_sec=600,
                )
            else:
                res = settle_ledger_rows(
                    con, table="pod_signals_ledger", ohlcv_con=ocon,
                    series_code=sc, as_of_epoch=end_ep, is_bubble_series=False,
                    max_target_lag_sec=600,
                )
            assert res["checked"] == 20
            assert res["settled"] >= 15
    ocon.close()
