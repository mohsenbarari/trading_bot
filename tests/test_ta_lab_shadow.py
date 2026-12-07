"""Unit tests for the isolated live TA Lab Shadow + Bubble+TA joint engine.

Run with the lab interpreter from the worktree root::

    /srv/trading-bot/market-data/bubble-lab-venv/bin/python \
        -m unittest tests.test_ta_lab_shadow -v
"""

from __future__ import annotations

import json
import math
from pathlib import Path
import sqlite3
import tempfile
import unittest

import numpy as np

from core.market_intelligence import ta_lab_data as data
from core.market_intelligence import ta_lab_shadow as shadow

BARS = 600
SCHEMA = """
CREATE TABLE rollup_bars (
    timeframe TEXT NOT NULL,
    series_code TEXT NOT NULL,
    bar_epoch INTEGER NOT NULL,
    open REAL NOT NULL,
    high REAL NOT NULL,
    low REAL NOT NULL,
    close REAL NOT NULL,
    tick_count INTEGER NOT NULL,
    trade_count INTEGER NOT NULL DEFAULT 0,
    buy_count INTEGER NOT NULL DEFAULT 0,
    sell_count INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (timeframe, series_code, bar_epoch)
)
"""


def _series_prices(seed: int, bars: int) -> dict[str, dict[str, np.ndarray]]:
    rng = np.random.default_rng(seed)
    parity = 3700.0 * 100000.0 / data.OUNCE_TO_MESGHAL_705
    bases = {
        "XAUUSD": 3700.0,
        "HERAT_PAPER_TOMORROW": 100000.0,
        "USDT_IRT": 100000.0,
        "ABSHODEH_PAPER_TOMORROW": parity * 1.02,
    }
    series: dict[str, dict[str, np.ndarray]] = {}
    for asset, base in bases.items():
        returns = rng.normal(0.0, 0.0008, bars)
        close = base * np.exp(np.cumsum(returns))
        open_ = np.empty(bars)
        open_[0] = base
        open_[1:] = close[:-1]
        wick = np.abs(rng.normal(0.0, 0.0004, bars)) + 1e-5
        high = np.maximum(open_, close) * (1.0 + wick)
        low = np.minimum(open_, close) * (1.0 - wick)
        tick_count = rng.integers(1, 120, bars).astype(float)
        trade_count = rng.integers(0, 12, bars).astype(float)
        buy_count = rng.integers(0, 60, bars).astype(float)
        sell_count = rng.integers(0, 60, bars).astype(float)
        series[asset] = {
            "open": open_,
            "high": high,
            "low": low,
            "close": close,
            "tick_count": tick_count,
            "trade_count": trade_count,
            "buy_count": buy_count,
            "sell_count": sell_count,
        }
    return series


def create_synthetic_db(path: Path, *, bars: int = BARS, seed: int = 7) -> None:
    connection = sqlite3.connect(path)
    try:
        connection.executescript(SCHEMA)
        prices_by_asset = _series_prices(seed, bars)
        for timeframe, step in (("15m", 900), ("1h", 3600)):
            end = 1796544000 - (1796544000 % step)
            start = end - step * (bars - 1)
            for asset, prices in prices_by_asset.items():
                rows = []
                for index in range(bars):
                    epoch = int(start + step * index)
                    rows.append(
                        (
                            timeframe,
                            asset,
                            epoch,
                            float(prices["open"][index]),
                            float(prices["high"][index]),
                            float(prices["low"][index]),
                            float(prices["close"][index]),
                            int(prices["tick_count"][index]),
                            int(prices["trade_count"][index]),
                            int(prices["buy_count"][index]),
                            int(prices["sell_count"][index]),
                        )
                    )
                connection.executemany(
                    "INSERT INTO rollup_bars VALUES (?,?,?,?,?,?,?,?,?,?,?)", rows
                )
        connection.commit()
    finally:
        connection.close()


_BUBBLE_SCHEMA = """
CREATE TABLE shadow_predictions (
    bar_end_epoch INTEGER NOT NULL,
    horizon TEXT NOT NULL,
    model TEXT NOT NULL,
    bundle_id TEXT NOT NULL,
    minutes INTEGER NOT NULL,
    threshold_bps REAL NOT NULL,
    emitted_at_utc TEXT NOT NULL,
    emitted_epoch INTEGER NOT NULL,
    is_pre_maturity INTEGER NOT NULL,
    target_epoch INTEGER NOT NULL,
    crosses_overnight INTEGER NOT NULL,
    start_bubble_bps REAL NOT NULL,
    start_zone TEXT NOT NULL,
    parity_price_toman REAL NOT NULL,
    abshodeh_price_toman REAL NOT NULL,
    pred_change_bps REAL NOT NULL,
    pred_final_bps REAL NOT NULL,
    sigma_bps REAL NOT NULL,
    prob_stable REAL NOT NULL,
    prob_more_negative REAL NOT NULL,
    prob_more_positive REAL NOT NULL,
    prob_toward_parity REAL NOT NULL,
    prob_enter_positive REAL NOT NULL,
    prob_enter_negative REAL NOT NULL,
    predicted_state TEXT NOT NULL,
    top_active_patterns_json TEXT NOT NULL,
    matured_at_utc TEXT,
    matched_bar_epoch INTEGER,
    actual_final_bps REAL,
    actual_change_bps REAL,
    actual_state TEXT,
    abs_error_bps REAL,
    zero_abs_error_bps REAL,
    dir_hit INTEGER,
    brier_score REAL,
    PRIMARY KEY (bar_end_epoch, horizon, model)
);
CREATE TABLE shadow_runs (
    run_id INTEGER PRIMARY KEY AUTOINCREMENT,
    started_at_utc TEXT NOT NULL,
    finished_at_utc TEXT NOT NULL,
    status TEXT NOT NULL,
    bundle_id TEXT NOT NULL,
    latest_bar_epoch INTEGER,
    offers_total INTEGER,
    quotes_total INTEGER,
    inserted_rows INTEGER NOT NULL,
    settled_rows INTEGER NOT NULL,
    message TEXT
);
"""


def _insert_bubble_row(
    conn: sqlite3.Connection,
    *,
    origin: int,
    horizon: str,
    minutes: int,
    target: int,
    crosses: int,
    start_bps: float,
    parity: float,
    absh: float,
    pred_change: float,
    matured_utc: str | None = None,
    matched: int | None = None,
    actual_final: float | None = None,
    model: str = "regime_ensemble_v2",
) -> None:
    conn.execute(
        """
        INSERT OR REPLACE INTO shadow_predictions VALUES (
            ?, ?, ?, 'bubble-test-1', ?, 8.0, '2026-12-07T00:00:00+00:00',
            ?, 1, ?, ?, ?, 'NEGATIVE', ?, ?, ?, ?, 20.0,
            0.2, 0.1, 0.2, 0.5, 0.0, 0.0, 'TOWARD_PARITY', '[]',
            ?, ?, ?, ?, NULL, NULL, NULL, NULL, NULL
        )
        """,
        (
            origin,
            horizon,
            model,
            minutes,
            origin,
            target,
            crosses,
            start_bps,
            parity,
            absh,
            pred_change,
            pred_change,
            matured_utc,
            matched,
            actual_final,
            (actual_final - start_bps) if actual_final is not None else None,
        ),
    )


def _create_bubble_ledger(path: Path, *, db_path: Path) -> tuple[int, int]:
    bars_15m = data.load_asset_bars(db_path, "15m", "HERAT_PAPER_TOMORROW")
    bars_1h = data.load_asset_bars(db_path, "1h", "HERAT_PAPER_TOMORROW")
    latest_15m = int(bars_15m.bar_epoch[-1])
    latest_1h = int(bars_1h.bar_epoch[-1])
    origin_60_pending = latest_15m - 10 * 900
    origin_240_pending = latest_1h - 5 * 3600
    origin_60_matured = latest_15m - 4 * 3600
    matched_60 = origin_60_matured + 4 * 900

    conn = sqlite3.connect(path)
    try:
        conn.executescript(_BUBBLE_SCHEMA)
        parity = 100_000_000.0
        _insert_bubble_row(
            conn,
            origin=origin_60_pending,
            horizon="60m",
            minutes=60,
            target=origin_60_pending + 3600,
            crosses=0,
            start_bps=-150.0,
            parity=parity,
            absh=parity * 0.985,
            pred_change=8.0,
        )
        _insert_bubble_row(
            conn,
            origin=origin_240_pending,
            horizon="240m",
            minutes=240,
            target=origin_240_pending + 14400,
            crosses=1,
            start_bps=-120.0,
            parity=parity,
            absh=parity * 0.988,
            pred_change=-6.0,
        )
        _insert_bubble_row(
            conn,
            origin=origin_60_matured,
            horizon="60m",
            minutes=60,
            target=matched_60,
            crosses=0,
            start_bps=-90.0,
            parity=parity,
            absh=parity * 0.991,
            pred_change=4.0,
            matured_utc="2026-12-07T00:00:00+00:00",
            matched=matched_60,
            actual_final=-56.0,
        )
        _insert_bubble_row(
            conn,
            origin=matched_60,
            horizon="30m",
            minutes=30,
            target=matched_60 + 1800,
            crosses=0,
            start_bps=-56.0,
            parity=parity,
            absh=parity * (1.0 - 56.0 / 10000.0),
            pred_change=0.0,
        )
        conn.commit()
    finally:
        conn.close()
    return latest_15m, latest_1h



def _write_replay_csv(path: Path, *, db_path: Path) -> int:
    bars_15m = data.load_asset_bars(db_path, "15m", "HERAT_PAPER_TOMORROW")
    bars_1h = data.load_asset_bars(db_path, "1h", "HERAT_PAPER_TOMORROW")
    latest_15m = int(bars_15m.bar_epoch[-1])
    cutoff = latest_15m - 24 * 3600
    rows: list[list[object]] = []
    parity = 100_000_000.0
    index = 0
    for epoch in bars_15m.bar_epoch[bars_15m.bar_epoch >= cutoff][::4]:
        origin = int(epoch)
        start_bps = -200.0 + (index % 5) * 40.0
        pred_change = 6.0 if index % 2 == 0 else -7.0
        absh = parity * (1.0 + start_bps / 10000.0)
        actual = absh * (1.0 + (0.6 * pred_change) / 10000.0)
        rows.append(
            [origin, "60m", origin + 3600, 0, start_bps, parity, absh,
             pred_change, actual]
        )
        index += 1
    for epoch in bars_1h.bar_epoch[bars_1h.bar_epoch >= cutoff]:
        origin = int(epoch)
        start_bps = -180.0 + (index % 3) * 30.0
        pred_change = -9.0 if index % 2 == 0 else 5.0
        absh = parity * (1.0 + start_bps / 10000.0)
        actual = absh * (1.0 + (0.5 * pred_change) / 10000.0)
        rows.append(
            [origin, "240m", origin + 14400, 1, start_bps, parity, absh,
             pred_change, actual]
        )
        index += 1
    header = [
        "bar_end_epoch",
        "horizon",
        "target_epoch",
        "crosses_overnight",
        "start_bubble_bps",
        "parity_price_toman",
        "abshodeh_price_toman",
        "pred_change_bps",
        "actual_abshodeh_toman",
    ]
    with open(path, "w", encoding="utf-8", newline="") as handle:
        handle.write(",".join(header) + "\n")
        for row in rows:
            handle.write(",".join(str(value) for value in row) + "\n")
    return len(rows)



class TALabShadowTests(unittest.TestCase):
    def test_train_bundle_save_load_and_frozen_inference_determinism(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db_path = root / "ohlcv.sqlite3"
            out_dir = root / "shadow"
            create_synthetic_db(db_path)
            bundle = shadow.train_ta_shadow_bundle(
                db_path, out_dir, n_jobs=2, seed=0, save=True
            )
            self.assertTrue((out_dir / "ta_shadow_bundle.pkl").exists())
            self.assertTrue((out_dir / "ta_shadow_bundle_meta.json").exists())
            self.assertTrue(bundle["entries"])
            meta = json.loads(
                (out_dir / "ta_shadow_bundle_meta.json").read_text(encoding="utf-8")
            )
            self.assertEqual(meta["bundle_id"], bundle["bundle_id"])

            loaded = shadow.load_ta_shadow_bundle(out_dir)
            self.assertEqual(
                set(loaded["entries"].keys()), set(bundle["entries"].keys())
            )
            key = "HERAT_PAPER_TOMORROW|15m|H4"
            self.assertIn(key, loaded["entries"])
            entry = loaded["entries"][key]

            bars_by_asset = {
                asset: data.load_asset_bars(db_path, "15m", asset)
                for asset in data.ALL_ASSETS
            }
            bars = bars_by_asset["HERAT_PAPER_TOMORROW"]
            features = shadow.assemble_asset_horizon_features(
                "HERAT_PAPER_TOMORROW", "15m", bars, bars_by_asset, 4
            )
            eval_idx = np.arange(bars.n_bars - 20, bars.n_bars, dtype=np.int64)
            pred_a, regimes_a, probs_a = shadow.predict_from_frozen_entry(
                entry,
                features["names"],
                features["matrix"],
                features["regime_matrix"],
                eval_idx,
            )
            pred_b, regimes_b, probs_b = shadow.predict_from_frozen_entry(
                entry,
                features["names"],
                features["matrix"],
                features["regime_matrix"],
                eval_idx,
            )
            self.assertEqual(set(pred_a), set(pred_b))
            for name in pred_a:
                for left, right in zip(pred_a[name], pred_b[name]):
                    self.assertTrue(np.allclose(left, right))
                    self.assertTrue(np.isfinite(left).all())
                p10, p50, p90 = pred_a[name]
                self.assertTrue(np.all(p10 <= p50 + 1e-9))
                self.assertTrue(np.all(p50 <= p90 + 1e-9))
            self.assertTrue(np.array_equal(regimes_a, regimes_b))
            self.assertTrue(np.allclose(probs_a, probs_b))
            self.assertTrue(np.allclose(probs_a.sum(axis=1), 1.0, atol=1e-9))
            self.assertIn("metrics", meta["entries"][key])
            self.assertIn(shadow.REGIME_ENSEMBLE, meta["entries"][key]["metrics"])
            self.assertIn("joint_v2_meta_weights", meta)
            self.assertIn("60m", meta["joint_v2_meta_weights"])
            self.assertIn("240m", meta["joint_v2_meta_weights"])
            self.assertEqual(len(meta["joint_v2_meta_weights"]["60m"]["intraday"]), 5)

            v2_fc = shadow.compute_complementary_joint_forecast(
                horizon="60m",
                origin_abshodeh_toman=1.0e8,
                origin_parity_toman=1.02e8,
                start_bubble_bps=-200.0,
                bubble_pred_change_bps=10.0,
                crosses_overnight=False,
                herat_rule_bps=12.0,
                herat_ens_bps=8.0,
                herat_lgbm_bps=6.0,
                xau_lgbm_bps=4.0,
                clock_prior_bps=5.0,
                joint_v2_weights={
                    "intraday": [0.2, 0.3, 0.1, 0.05, 0.2],
                    "overnight": [0.0, 0.0, 0.2, 0.0, 0.8],
                },
            )
            self.assertEqual(v2_fc["combination_tag"], "60m_intraday_joint_v2_meta")
            self.assertAlmostEqual(v2_fc["gated_bubble_delta_bps"], 2.0)
            self.assertAlmostEqual(v2_fc["ta_fx_bps"], 0.3 * 12.0 + 0.1 * 6.0 + 0.05 * 4.0 + 0.2 * 5.0)
            self.assertAlmostEqual(
                v2_fc["joint_pred_toman"],
                1.0e8 * math.exp((2.0 + v2_fc["ta_fx_bps"]) / 10000.0),
            )


    def test_complementary_joint_logic_alignment_conflict_and_high_vol(self) -> None:
        aligned = shadow.compute_complementary_joint_forecast(
            horizon="60m",
            origin_abshodeh_toman=1.0e8,
            origin_parity_toman=1.02e8,
            start_bubble_bps=-200.0,
            bubble_pred_change_bps=10.0,
            crosses_overnight=False,
            herat_rule_bps=12.0,
            herat_ens_bps=8.0,
            herat_regime_name="RANGE_COMPRESSED",
        )
        self.assertEqual(aligned["confluence_state"], "ALIGNED")
        self.assertEqual(aligned["risk_gate_status"], "HIGH_CONFIDENCE")
        self.assertEqual(
            aligned["combination_tag"],
            "60m_intraday_half_herat_rule_plus_gated_bubble",
        )
        self.assertAlmostEqual(aligned["ta_fx_bps"], 6.0)
        self.assertAlmostEqual(aligned["gated_bubble_delta_bps"], 10.0)
        expected_bubble_only = 1.02e8 * (1.0 + (-200.0 + 10.0) / 10000.0)
        expected_joint = (
            1.02e8
            * math.exp(6.0 / 10000.0)
            * (1.0 + (-200.0 + 10.0) / 10000.0)
        )
        self.assertAlmostEqual(aligned["bubble_only_pred_toman"], expected_bubble_only)
        self.assertAlmostEqual(aligned["joint_pred_toman"], expected_joint)
        self.assertIn("هم‌سو", aligned["confluence_fa"])
        self.assertIn("اطمینان", aligned["risk_gate_fa"])

        conflicted = shadow.compute_complementary_joint_forecast(
            horizon="60m",
            origin_abshodeh_toman=1.0e8,
            origin_parity_toman=1.02e8,
            start_bubble_bps=-200.0,
            bubble_pred_change_bps=10.0,
            crosses_overnight=False,
            herat_rule_bps=-12.0,
            herat_ens_bps=-8.0,
        )
        self.assertEqual(conflicted["confluence_state"], "CONFLICTED")
        self.assertEqual(conflicted["risk_gate_status"], "CONFLICT_CAUTION")
        self.assertIn("تعارض", conflicted["confluence_fa"])

        high_vol = shadow.compute_complementary_joint_forecast(
            horizon="60m",
            origin_abshodeh_toman=1.0e8,
            origin_parity_toman=1.02e8,
            start_bubble_bps=-200.0,
            bubble_pred_change_bps=10.0,
            crosses_overnight=False,
            herat_rule_bps=12.0,
            herat_ens_bps=8.0,
            herat_regime_name="HIGH_VOL_BEAR",
        )
        self.assertEqual(high_vol["risk_gate_status"], "HIGH_VOL_CAUTION")
        self.assertAlmostEqual(high_vol["gated_bubble_delta_bps"], 5.0)
        self.assertEqual(high_vol["regime_fa"], "پرنوسان / نزولی")

        overnight = shadow.compute_complementary_joint_forecast(
            horizon="240m",
            origin_abshodeh_toman=1.0e8,
            origin_parity_toman=1.02e8,
            start_bubble_bps=-200.0,
            bubble_pred_change_bps=8.0,
            crosses_overnight=True,
            herat_rule_bps=12.0,
            herat_ens_bps=8.0,
        )
        self.assertEqual(overnight["combination_tag"], "240m_overnight_shrunk_025")
        self.assertEqual(overnight["risk_gate_status"], "OVERNIGHT_CAUTION")
        self.assertAlmostEqual(overnight["ta_fx_bps"], 2.0)
        self.assertAlmostEqual(overnight["gated_bubble_delta_bps"], 2.0)
        self.assertIn("شبانه", overnight["risk_gate_fa"])

        neutral = shadow.compute_complementary_joint_forecast(
            horizon="60m",
            origin_abshodeh_toman=1.0e8,
            origin_parity_toman=1.02e8,
            start_bubble_bps=-200.0,
            bubble_pred_change_bps=0.4,
            crosses_overnight=False,
            herat_rule_bps=0.3,
            herat_ens_bps=0.3,
        )
        self.assertEqual(neutral["confluence_state"], "NEUTRAL")
        self.assertEqual(neutral["risk_gate_status"], "NORMAL")


    def test_run_ta_shadow_tick_idempotent_and_settles_with_bubble_ledger(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db_path = root / "ohlcv.sqlite3"
            out_dir = root / "shadow"
            bubble_path = root / "bubble_ledger.sqlite3"
            create_synthetic_db(db_path)
            latest_15m, _latest_1h = _create_bubble_ledger(
                bubble_path, db_path=db_path
            )

            first = shadow.run_ta_shadow_tick(
                db_path,
                out_dir,
                bubble_ledger_path=bubble_path,
                lookback_hours=72,
                n_jobs=2,
                seed=0,
                now_epoch=latest_15m,
            )
            self.assertEqual(first["status"], "OK")
            self.assertGreater(first["inserted_ta_rows"], 0)
            self.assertGreater(first["settled_ta_rows"], 0)
            self.assertGreater(first["inserted_joint_rows"], 0)
            self.assertGreater(first["settled_joint_rows"], 0)

            second = shadow.run_ta_shadow_tick(
                db_path,
                out_dir,
                bubble_ledger_path=bubble_path,
                lookback_hours=72,
                n_jobs=2,
                seed=0,
                now_epoch=latest_15m,
            )
            self.assertEqual(second["inserted_ta_rows"], 0)
            self.assertEqual(second["inserted_joint_rows"], 0)
            self.assertEqual(second["settled_ta_rows"], 0)
            self.assertEqual(second["settled_joint_rows"], 0)

            self.assertTrue((out_dir / "ta_shadow_latest_snapshot.json").exists())
            self.assertTrue((out_dir / "ta_shadow_scoreboard.json").exists())
            scoreboard = json.loads(
                (out_dir / "ta_shadow_scoreboard.json").read_text(encoding="utf-8")
            )
            self.assertIn("windows", scoreboard)
            self.assertIn("48h", scoreboard["windows"])
            overall = scoreboard["windows"]["48h"]["all"]["all"]
            self.assertGreater(overall["n"], 0)
            self.assertIsNotNone(overall["joint_mae_toman"])
            snapshot = json.loads(
                (out_dir / "ta_shadow_latest_snapshot.json").read_text(encoding="utf-8")
            )
            self.assertIn("HERAT_PAPER_TOMORROW|1h", snapshot["assets"])
            self.assertTrue(snapshot["joint_latest"])

            ledger = out_dir / "ta_shadow_ledger.sqlite3"
            conn = sqlite3.connect(ledger)
            try:
                ta_total = conn.execute(
                    "SELECT COUNT(*) FROM ta_shadow_predictions"
                ).fetchone()[0]
                ta_settled = conn.execute(
                    "SELECT COUNT(*) FROM ta_shadow_predictions "
                    "WHERE matured_at_utc IS NOT NULL"
                ).fetchone()[0]
                joint_total = conn.execute(
                    "SELECT COUNT(*) FROM joint_shadow_predictions"
                ).fetchone()[0]
                joint_settled = conn.execute(
                    "SELECT COUNT(*) FROM joint_shadow_predictions "
                    "WHERE matured_at_utc IS NOT NULL"
                ).fetchone()[0]
            finally:
                conn.close()
            self.assertGreater(ta_total, 0)
            self.assertGreater(ta_settled, 0)
            self.assertGreaterEqual(joint_total, 2)
            self.assertGreater(joint_settled, 0)

            wal_path = Path(str(ledger) + "-wal")
            self.assertTrue((not wal_path.exists()) or wal_path.stat().st_size == 0)


    def test_run_joint_10d_cutoff_replay_synthetic(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db_path = root / "ohlcv.sqlite3"
            out_dir = root / "shadow"
            replay_csv = root / "replay_10d_rows.csv"
            create_synthetic_db(db_path)
            row_count = _write_replay_csv(replay_csv, db_path=db_path)
            self.assertGreater(row_count, 0)

            report = shadow.run_joint_10d_cutoff_replay(
                replay_csv, db_path, out_dir, n_jobs=2, seed=0
            )
            self.assertTrue((out_dir / "ta_joint_10d_replay.json").exists())
            self.assertTrue((out_dir / "ta_joint_10d_replay.md").exists())
            self.assertGreater(report["n_evaluated"], 0)
            self.assertLessEqual(report["n_evaluated"], report["n_rows"])
            groups = report["groups"]
            for group_name in ("all", "intraday", "overnight"):
                payload = groups[group_name]
                for strategy in shadow._REPLAY_STRATEGIES:
                    metrics = payload[strategy]
                    for key in ("mae_toman", "skill_pct", "dir_acc"):
                        self.assertTrue(math.isfinite(float(metrics[key])))
            self.assertIn("ALIGNED", groups["confluence"])
            self.assertIn("HIGH_VOL_BEAR", groups["regime"])
            all_metrics = groups["all"]
            self.assertGreater(all_metrics["n"], 0)
            self.assertTrue(
                math.isfinite(float(all_metrics["complementary_joint"]["mae_toman"]))
            )
            on_disk = json.loads(
                (out_dir / "ta_joint_10d_replay.json").read_text(encoding="utf-8")
            )
            self.assertEqual(on_disk["cutoff_epoch"], report["cutoff_epoch"])
            self.assertEqual(float(all_metrics["zero_change"]["dir_acc"]), 0.0)
            self.assertIn("horizon_session", groups)
            self.assertIn("60m_intraday", groups["horizon_session"])

    def test_read_replay_rows_supports_real_phase2c_csv_schema(self) -> None:
        from core.market_intelligence.bubble_lab_calendar import advance_trading_time

        with tempfile.TemporaryDirectory() as tmp:
            csv_path = Path(tmp) / "real_schema_replay.csv"
            # Two bars during Tehran session [09:00, 22:00] separated by 60m trading time
            orig_ep = 1795766400  # 2026-11-27 11:30 Tehran
            tgt_ep, _ = advance_trading_time(orig_ep, 60)
            csv_path.write_text(
                "tehran_time,bar_end_epoch,horizon,overnight,abshodeh_toman,parity_toman,"
                "start_bubble_bps,start_bubble_toman,actual_change_bps,actual_final_bps,"
                "old_lgbm_pred_bps,new_lgbm_pat_pred_bps,new_ensemble_pred_bps,"
                "old_abs_err_toman,new_abs_err_toman\n"
                f"2026-11-27 11:30,{orig_ep},60m,0,112500000,111000000,135.1,1500000,5.0,140.1,1.0,2.0,3.5,50000,40000\n"
                f"2026-11-27 12:30,{tgt_ep},60m,0,113100000,111500000,140.1,1600000,2.0,142.1,1.0,1.5,2.0,30000,25000\n",
                encoding="utf-8",
            )
            parsed = shadow._read_replay_rows(csv_path)
            self.assertEqual(len(parsed), 1)
            row = parsed[0]
            self.assertEqual(row["origin_epoch"], orig_ep)
            self.assertEqual(row["target_epoch"], tgt_ep)
            self.assertAlmostEqual(row["abshodeh_price_toman"], 112_500_000.0)
            self.assertAlmostEqual(row["parity_price_toman"], 111_000_000.0)
            self.assertAlmostEqual(row["pred_change_bps"], 3.5)
            self.assertAlmostEqual(row["actual_abshodeh_toman"], 113_100_000.0)


if __name__ == "__main__":
    unittest.main()

