"""Phase 4 tests: 5 Anti-Bug-Loop Locks, trainer+live E2E, and accessible V4 quad-chart."""

from __future__ import annotations

from datetime import date
from pathlib import Path
import sqlite3
import sys

import numpy as np

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from core.market_intelligence.v4_brain.anti_bug_locks import run_clean_room_audit
from core.market_intelligence.v4_brain.clock_calendar import tehran_day_epoch
from core.market_intelligence.v4_brain.db_store import open_db
from core.market_intelligence.v4_brain.v4_live_runner import run_v4_live_cycle
from core.market_intelligence.v4_brain.v4_quad_chart import (
    build_v4_quad_chart_json,
    render_v4_quad_chart_html,
)
from core.market_intelligence.v4_brain.v4_trainer import train_v4_bundle


def _seed_synthetic_ohlcv(db_path: Path, days: int = 8) -> None:
    rng = np.random.default_rng(321)
    con = sqlite3.connect(str(db_path))
    con.execute(
        "CREATE TABLE minute_bars (series_code TEXT, bar_epoch INTEGER, open REAL, high REAL, low REAL, close REAL, tick_count INTEGER, trade_count INTEGER, buy_count INTEGER, sell_count INTEGER, PRIMARY KEY (series_code, bar_epoch))"
    )
    t0 = tehran_day_epoch(date(2026, 12, 14), 0, 0, 0)
    eps = np.array([t0 + i * 300 for i in range(days * 288)], dtype=np.int64)
    hr = 280_000.0 + np.cumsum(rng.normal(0, 80.0, size=len(eps)))
    xau = 3_600.0 + np.cumsum(rng.normal(0, 1.0, size=len(eps)))
    usdt = 285_000.0 + np.cumsum(rng.normal(0, 90.0, size=len(eps)))
    ab = hr * xau * 0.10445300121560687 * (1.0 + rng.normal(0.005, 0.0015, size=len(eps)))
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


def test_v4_trainer_live_cycle_audit_and_quad_chart(tmp_path: Path) -> None:
    ohlcv_db = tmp_path / "ohlcv.sqlite3"
    _seed_synthetic_ohlcv(ohlcv_db, days=9)
    data_dir = tmp_path / "v4_data"

    meta = train_v4_bundle(
        ohlcv_db=ohlcv_db,
        data_dir=data_dir,
        intermarket_db=tmp_path / "none_im.sqlite3",
        xau_inst_db=tmp_path / "none_td.sqlite3",
        n_oof_folds=3,
        horizons=(30, 60, 120, 240),
        skip_offer_scan_if_missing=True,
        enforce_promotion_gate=False,
    )
    assert Path(meta["bundle_path"]).exists()
    assert (data_dir / "models" / "v4_bundle_meta.json").exists()

    snap = run_v4_live_cycle(
        data_dir=data_dir,
        ohlcv_db=ohlcv_db,
        intermarket_db=tmp_path / "none_im.sqlite3",
        xau_inst_db=tmp_path / "none_td.sqlite3",
        news_db=tmp_path / "none_news.sqlite3",
        macro_db=tmp_path / "none_macro.sqlite3",
        enable_ai=False,
        as_of_epoch=tehran_day_epoch(date(2026, 12, 22), 12, 0),
    )
    assert snap["schema_version"] == "v4_master_latest_1"
    assert (data_dir / "v4_master_latest.json").exists()
    assert (data_dir / "estimator_context_snapshot.json").exists()

    # Clean-room audit must pass 5/5 locks!
    audit = run_clean_room_audit(data_dir, check_wall_clock=False)
    assert audit["all_passed"] is True, f"Audit failed: {audit}"

    # Quad-chart JSON & accessible HTML
    payload = build_v4_quad_chart_json(
        data_dir=data_dir, ohlcv_db=ohlcv_db, news_db=tmp_path / "none_news.sqlite3", horizon_min=60, range_days=3
    )
    assert set(payload["panels"].keys()) == {"HERAT", "XAU", "ABSHODEH", "MASTER"}
    html_text = render_v4_quad_chart_html(payload)
    assert "<header>" in html_text and "<main" in html_text and "<h1>" in html_text
    assert 'type="checkbox" switch' in html_text
    assert "toggle-desk4" in html_text and "toggle-shocks" in html_text

    # Now intentionally poison rows to prove Anti-Bug-Loop Locks catch EVERY defect!
    fri_am_ep = tehran_day_epoch(date(2026, 12, 18), 10, 0)  # Herat CLOSED Friday AM!
    with open_db(data_dir / "herat_v4_desk.sqlite3") as con:
        con.execute(
            """
            INSERT INTO pod_signals_ledger (
                origin_epoch, target_epoch, horizon_min, desk_key, pod_id, model_id,
                engine_version, tehran_hour, jalali_weekday, origin_value,
                pred_return_bps, pred_direction, pred_prob, q10_bps, q90_bps,
                is_directional_vote
            ) VALUES (?, ?, 60, 'HERAT', 'HERAT_VOL_CLOCK', 'bad', '3.5.0', 10, 6, 100000000, 10.0, 'UP', 0.6, 20.0, -20.0, 1)
            """,
            (fri_am_ep, fri_am_ep + 3600),
        )
    poisoned = run_clean_room_audit(data_dir)
    assert poisoned["all_passed"] is False
    assert not poisoned["locks"]["1_schema_and_version"]["passed"]
    assert not poisoned["locks"]["2_calendar_closed_market"]["passed"]
    assert not poisoned["locks"]["3_numeric_sanity_and_quantile"]["passed"]
