"""Unit and strict zero-leakage tests for Forensic Fine-Tuning V2."""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta, timezone
import json
import math
from pathlib import Path
import sqlite3
import tempfile
import unittest

import numpy as np
import pyarrow as pa
import pyarrow.parquet as pq

from core.market_intelligence import bubble_lab_tape as tape_mod
from core.market_intelligence import bubble_ta_finetune_v2 as ftv2

TEHRAN = timezone(timedelta(hours=3, minutes=30))


def _tehran_ep(year: int, month: int, day: int, hour: int, minute: int) -> int:
    return int(datetime(year, month, day, hour, minute, tzinfo=TEHRAN).timestamp())


def _build_synthetic_offers_quotes_and_ohlcv(root: Path) -> tuple[Path, Path, Path]:
    """Build deterministic multi-day synthetic offers, quotes, and OHLCV SQLite."""

    start_day = _tehran_ep(2026, 10, 3, 0, 0)  # Saturday Tehran (5 consecutive open days)
    rng = np.random.default_rng(17)
    occurred: list[float] = []
    available: list[float] = []
    persisted: list[float] = []
    sequence: list[int] = []
    trade_form: list[str] = []
    settlement: list[str] = []
    side: list[str] = []
    price: list[float] = []
    quantity: list[float] = []
    eligible: list[bool] = []
    conditional: list[bool] = []
    quality: list[str] = []

    q_occ: list[float] = []
    q_av: list[float] = []
    q_per: list[float] = []
    q_series: list[str] = []
    q_price: list[float] = []

    submarkets = [
        ("PAPER_NORMAL", "TOMORROW"),
        ("PHYSICAL", "TOMORROW"),
        ("PAPER_NORMAL", "TODAY"),
        ("PAPER_SWIM", "TOMORROW"),
        ("PAPER_REVERSE", "TOMORROW"),
    ]
    serial = 0
    # 5 full Tehran sessions (9:00..17:00 => 96 5m bars/day -> 480 bars), 2 eligible offers/bar
    for d in range(5):
        sess = start_day + d * 86_400 + 9 * 3600
        for b in range(96):
            bar_ep = sess + b * 300
            step_i = d * 96 + b
            mid = 112_000_000.0 + 180_000.0 * math.sin(step_i / 18.0) + rng.normal(0.0, 20_000.0)
            for idx in range(6):
                serial += 1
                mom = float(bar_ep - 250 + idx * 40)
                form, settle = submarkets[idx % len(submarkets)]
                is_buy = idx % 2 == 1
                occurred.append(mom)
                available.append(mom + 2.0)
                persisted.append(mom + 3.0)
                sequence.append(serial)
                trade_form.append(form)
                settlement.append(settle)
                side.append("BUY" if is_buy else "SELL")
                price.append(mid + (4_000.0 if is_buy else -4_000.0))
                quantity.append(1.0 + idx)
                eligible.append(form == "PAPER_NORMAL" and settle == "TOMORROW")
                conditional.append(False)
                quality.append("ELIGIBLE")
            for name, val in (
                ("XAUUSD", 3800.0 + 4.0 * math.sin(step_i / 15.0)),
                ("PAXG", 3803.0 + 4.0 * math.sin(step_i / 15.0)),
                ("HERAT_TOMORROW", 290_000.0 + 800.0 * math.sin(step_i / 20.0)),
                ("HERAT_TODAY", 288_500.0 + 700.0 * math.sin(step_i / 20.0)),
                ("USDT_TOMAN", 300_000.0 + 600.0 * math.sin(step_i / 20.0)),
                ("GOLD_UNION", mid + 50_000.0),
                ("GOLD_AGGREGATE", mid + 30_000.0),
            ):
                q_occ.append(float(bar_ep))
                q_av.append(float(bar_ep + 3))
                q_per.append(float(bar_ep + 4))
                q_series.append(name)
                q_price.append(float(val))
        # Inject one stale late-persisted backfill overwrite during session
        stale_ep = float(sess - 3 * 86_400)
        q_occ.append(stale_ep)
        q_av.append(float(sess + 40_000))
        q_per.append(float(sess + 40_000))
        q_series.append("XAUUSD")
        q_price.append(3500.0)

    offers_p = root / "offers.parquet"
    quotes_p = root / "quotes.parquet"
    pq.write_table(
        pa.table(
            {
                "occurred_epoch": pa.array(occurred, pa.float64()),
                "available_epoch": pa.array(available, pa.float64()),
                "persisted_epoch": pa.array(persisted, pa.float64()),
                "source_sequence": pa.array(sequence, pa.int64()),
                "trade_form": pa.array(trade_form, pa.string()),
                "settlement": pa.array(settlement, pa.string()),
                "side": pa.array(side, pa.string()),
                "raw_price_toman": pa.array(price, pa.float64()),
                "quantity": pa.array(quantity, pa.float64()),
                "is_ml_spot_eligible": pa.array(eligible, pa.bool_()),
                "is_conditional": pa.array(conditional, pa.bool_()),
                "quality_state": pa.array(quality, pa.string()),
            }
        ),
        offers_p,
    )
    pq.write_table(
        pa.table(
            {
                "occurred_epoch": pa.array(q_occ, pa.float64()),
                "available_epoch": pa.array(q_av, pa.float64()),
                "persisted_epoch": pa.array(q_per, pa.float64()),
                "series": pa.array(q_series, pa.string()),
                "price": pa.array(q_price, pa.float64()),
            }
        ),
        quotes_p,
    )

    # Matching OHLCV store for 15m and 1h with ample pre-warmup bars
    ohlcv_p = root / "ohlcv.sqlite3"
    conn = sqlite3.connect(ohlcv_p)
    conn.execute(
        """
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
    )
    end_ep = start_day + 5 * 86_400 + 20 * 3600
    for tf, step, n_bars in (("15m", 900, 1200), ("1h", 3600, 450)):
        t0 = end_ep - (n_bars - 1) * step
        for asset, base in (
            ("XAUUSD", 3800.0),
            ("HERAT_PAPER_TOMORROW", 290_000.0),
            ("USDT_IRT", 300_000.0),
            ("ABSHODEH_PAPER_TOMORROW", 112_000_000.0),
        ):
            rows = []
            c_prev = base
            for k in range(n_bars):
                ep = int(t0 + k * step)
                c = base * math.exp(0.004 * math.sin(k / 14.0) + rng.normal(0.0, 0.0005))
                o = c_prev
                h = max(o, c) * 1.0008
                lo = min(o, c) * 0.9992
                rows.append((tf, asset, ep, float(o), float(h), float(lo), float(c), 20, 5, 10, 10))
                c_prev = c
            conn.executemany("INSERT INTO rollup_bars VALUES (?,?,?,?,?,?,?,?,?,?,?)", rows)
    conn.commit()
    conn.close()
    return offers_p, quotes_p, ohlcv_p


class FineTuneV2Tests(unittest.TestCase):
    def test_filter_monotonic_quote_grids_drops_stale_overwrites(self) -> None:
        times = np.array([100.0, 200.0, 300.0, 400.0])
        prices = np.array([3800.0, 3810.0, 3500.0, 3820.0])
        # Row at known=300 actually occurred at 50 (stale backfill overwrite!)
        occ = np.array([95.0, 195.0, 50.0, 395.0])
        c_grids, c_occ, stats = ftv2.filter_monotonic_quote_grids(
            {"XAUUSD": (times, prices)}, {"XAUUSD": occ}
        )
        np.testing.assert_allclose(c_grids["XAUUSD"][0], [100.0, 200.0, 400.0])
        np.testing.assert_allclose(c_grids["XAUUSD"][1], [3800.0, 3810.0, 3820.0])
        np.testing.assert_allclose(c_occ["XAUUSD"], [95.0, 195.0, 395.0])
        self.assertEqual(stats["XAUUSD"], {"total": 4, "kept": 3, "dropped": 1})

    def test_stationary_features_and_clock_prior_strictly_causal(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            offers_p, quotes_p, _ = _build_synthetic_offers_quotes_and_ohlcv(root)
            orig_loader = tape_mod.load_quote_grids
            _, ds, stats = ftv2.build_clean_tape_and_dataset(offers_p, quotes_p)
            self.assertIs(tape_mod.load_quote_grids, orig_loader)
            self.assertGreater(stats["XAUUSD"]["kept"], 0)
            q_grids, q_occ = tape_mod.load_quote_grids(quotes_p)
            self.assertEqual(len(q_grids["XAUUSD"][0]), 5 * 96)
            self.assertTrue(np.all(np.diff(q_occ["XAUUSD"]) >= 0))

            names, mat_base = ftv2.compute_stationary_bubble_features(ds)
            self.assertNotIn("union_to_parity_bps", names)
            self.assertNotIn("gold_aggregate_to_parity_bps", names)
            self.assertNotIn("bubble_level_bps", names)

            probe = ds.n_bars // 2
            mat_ep = ds.bar_end_epoch + 3600
            ret = np.sin(np.arange(ds.n_bars, dtype=np.float64) * 0.1) * 15.0
            clk_base = ftv2.compute_causal_clock_prior(ds.bar_end_epoch, ret, mat_ep)

            # Perturb everything strictly after probe + immature outcomes
            mut_bub = ds.bubble_bps.copy()
            mut_bub[probe + 1 :] += 500.0
            mut_X = ds.X.copy()
            mut_X[probe + 1 :, :] -= 250.0
            mut_ds = replace(ds, bubble_bps=mut_bub, X=mut_X)
            _, mat_mut = ftv2.compute_stationary_bubble_features(mut_ds)
            np.testing.assert_allclose(mat_mut[: probe + 1], mat_base[: probe + 1], atol=1e-6)

            probe_ep = int(ds.bar_end_epoch[probe])
            mut_ret = ret.copy()
            mut_ret[mat_ep > probe_ep] += 999.0
            mut_ret[probe + 1 :] -= 777.0
            clk_mut = ftv2.compute_causal_clock_prior(ds.bar_end_epoch, mut_ret, mat_ep)
            np.testing.assert_allclose(clk_mut[: probe + 1], clk_base[: probe + 1], atol=1e-9)

    def test_debiased_ta_ridge_removes_constant_drift(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _, _, ohlcv_p = _build_synthetic_offers_quotes_and_ohlcv(root)
            from core.market_intelligence.ta_lab_data import ALL_ASSETS, TIMEFRAME_SECONDS, load_asset_bars
            from core.market_intelligence.ta_lab_shadow import assemble_asset_base

            bars_tf = {"15m": {a: load_asset_bars(ohlcv_p, "15m", a) for a in ALL_ASSETS}}
            ta_bases = {
                (a, "15m"): assemble_asset_base(a, "15m", bars_tf["15m"][a], bars_tf["15m"])
                for a in ("HERAT_PAPER_TOMORROW", "XAUUSD")
            }
            hb = bars_tf["15m"]["HERAT_PAPER_TOMORROW"]
            cutoff = int(hb.bar_epoch[-40])
            sigs = ftv2.train_debiased_ta_signals(
                bars_tf, ta_bases, "15m", 4, hb.bar_epoch + TIMEFRAME_SECONDS["15m"], cutoff_epoch=cutoff, n_jobs=2
            )
            rule_mean = float(np.mean(sigs["HERAT_PAPER_TOMORROW"]["rule_zi"][-40:]))
            self.assertLess(abs(rule_mean), 20.0)
            self.assertEqual(sigs["XAUUSD"]["lgb"].shape[0], hb.n_bars)

    def test_finetune_v2_10d_benchmark_synthetic_end_to_end(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            offers_p, quotes_p, ohlcv_p = _build_synthetic_offers_quotes_and_ohlcv(root)
            orig_loader = tape_mod.load_quote_grids
            report = ftv2.run_finetune_v2_10d_cutoff_benchmark(
                offers_p,
                quotes_p,
                ohlcv_p,
                bubble_horizons=("30m", "60m", "240m"),
                joint_horizons=("60m", "240m"),
                test_days=1,
                embargo_seconds=1_800,
                min_support=5,
                min_weeks=1,
                min_t_stat=1.0,
                n_jobs=2,
                seed=0,
            )
            self.assertIs(tape_mod.load_quote_grids, orig_loader)
            self.assertEqual(set(report["part_a_bubble"].keys()), {"30m", "60m", "240m"})
            for h in ("30m", "60m", "240m"):
                ct = report["part_a_bubble"][h]["clean_truth"]["all"]
                for arm in ftv2.PART_A_ARMS:
                    self.assertGreater(ct[arm]["n"], 0)
                    self.assertIsNotNone(ct[arm]["mae_bps"])
            pb = report["part_b_joint"]
            self.assertGreater(pb["n_records"], 0)
            for strat in ftv2.PART_B_STRATEGIES:
                m = pb["groups"]["all"][strat]
                self.assertGreater(m["n"], 0)
                self.assertTrue(math.isfinite(float(m["mae_toman"])))

            out_dir = root / "out"
            jp, mp = ftv2.save_finetune_v2_report(out_dir, report)
            self.assertTrue(jp.exists())
            self.assertTrue(mp.exists())
            loaded = json.loads(jp.read_text(encoding="utf-8"))
            self.assertEqual(loaded["test_days"], 1)
            self.assertIn("Part B · Final Abshodeh Price", mp.read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
