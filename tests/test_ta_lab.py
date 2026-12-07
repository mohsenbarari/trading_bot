"""Unit tests for the isolated multi-asset TA & CPU AI lab.

Run with the lab interpreter from the worktree root::

    /srv/trading-bot/market-data/bubble-lab-venv/bin/python \
        -m unittest tests.test_ta_lab -v
"""

from __future__ import annotations

import json
from pathlib import Path
import shutil
import sqlite3
import tempfile
import unittest

import numpy as np

from core.market_intelligence import ta_lab_ai as ai
from core.market_intelligence import ta_lab_data as data
from core.market_intelligence import ta_lab_indicators as ind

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
    for offset, (asset, base) in enumerate(bases.items()):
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
        if asset == "XAUUSD":
            buy_count = np.zeros(bars)
            sell_count = np.zeros(bars)
        else:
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


def create_synthetic_db(
    path: Path,
    *,
    bars: int = BARS,
    gaps: dict[str, tuple[int, int]] | None = None,
    invalid_indices: dict[str, tuple[int, ...]] | None = None,
    seed: int = 7,
) -> None:
    """Build a deterministic two-timeframe, four-series OHLCV snapshot."""

    gaps = gaps or {}
    invalid_indices = invalid_indices or {}
    connection = sqlite3.connect(path)
    try:
        connection.execute(SCHEMA)
        rng = np.random.default_rng(seed)
        prices_by_asset = _series_prices(seed, bars)
        for timeframe, step in (("15m", 900), ("1h", 3600)):
            start = 1787000000 - (1787000000 % step)
            for asset, prices in prices_by_asset.items():
                epochs = start + step * np.arange(bars, dtype=np.int64)
                skip = gaps.get(asset)
                invalid = set(invalid_indices.get(asset, ()))
                rows = []
                for index in range(bars):
                    if skip is not None and skip[0] <= index < skip[1]:
                        continue
                    epoch = int(epochs[index])
                    if index in invalid:
                        rows.append(
                            (
                                timeframe,
                                asset,
                                epoch,
                                0.0,
                                0.0,
                                0.0,
                                0.0,
                                10,
                                0,
                                0,
                                0,
                            )
                        )
                        continue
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
                rng.shuffle(rows)
                connection.executemany(
                    "INSERT INTO rollup_bars VALUES (?,?,?,?,?,?,?,?,?,?,?)", rows
                )
        connection.commit()
    finally:
        connection.close()


def _bars_from_prices(
    asset: str, timeframe: str, epochs: np.ndarray, prices: dict[str, np.ndarray]
) -> data.AssetBars:
    return data.AssetBars(
        asset=asset,
        timeframe=timeframe,
        bar_epoch=np.asarray(epochs, dtype=np.int64),
        open=np.asarray(prices["open"], dtype=np.float64),
        high=np.asarray(prices["high"], dtype=np.float64),
        low=np.asarray(prices["low"], dtype=np.float64),
        close=np.asarray(prices["close"], dtype=np.float64),
        tick_count=np.asarray(prices["tick_count"], dtype=np.float64),
        trade_count=np.asarray(prices["trade_count"], dtype=np.float64),
        buy_count=np.asarray(prices["buy_count"], dtype=np.float64),
        sell_count=np.asarray(prices["sell_count"], dtype=np.float64),
    )


def _build_market(seed: int = 11, bars: int = BARS, step: int = 900):
    start = 1787000000 - (1787000000 % step)
    epochs = start + step * np.arange(bars, dtype=np.int64)
    prices = _series_prices(seed, bars)
    market = {
        asset: _bars_from_prices(asset, "15m", epochs, series)
        for asset, series in prices.items()
    }
    return market, epochs
class TALabDataTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = Path(tempfile.mkdtemp(prefix="ta-lab-test-"))
        self.addCleanup(shutil.rmtree, self._tmp, ignore_errors=True)

    def test_loader_and_causal_companion_alignment(self) -> None:
        db_path = self._tmp / "ohlcv.sqlite3"
        gaps = {"HERAT_PAPER_TOMORROW": (200, 300), "XAUUSD": (400, 408)}
        invalid = {"ABSHODEH_PAPER_TOMORROW": (10, 20, 30, 40)}
        create_synthetic_db(db_path, bars=BARS, gaps=gaps, invalid_indices=invalid)

        abs_bars = data.load_asset_bars(db_path, "15m", "ABSHODEH_PAPER_TOMORROW")
        self.assertEqual(abs_bars.n_bars, BARS - 4)
        self.assertTrue(np.all(np.diff(abs_bars.bar_epoch) > 0))
        self.assertTrue(np.all(abs_bars.high >= abs_bars.open))
        self.assertTrue(np.all(abs_bars.high >= abs_bars.close))
        self.assertTrue(np.all(abs_bars.low <= abs_bars.open))
        self.assertTrue(np.all(abs_bars.low <= abs_bars.close))
        self.assertTrue(np.all(abs_bars.tick_count >= 0.0))

        start = 1787000000 - (1787000000 % 900)
        grid = start + 900 * np.arange(BARS, dtype=np.int64)
        present = set(int(epoch) for epoch in abs_bars.bar_epoch)
        for index in invalid["ABSHODEH_PAPER_TOMORROW"]:
            self.assertNotIn(int(grid[index]), present)
            self.assertNotIn(int(grid[index]), set(int(e) for e in abs_bars.bar_epoch))

        # Causal as-of join: long Herat gap -> stale mask + NaN return during gap.
        herat = data.load_asset_bars(db_path, "15m", "HERAT_PAPER_TOMORROW")
        herat_aligned = data.align_companion_series(
            abs_bars.bar_epoch,
            herat,
            max_staleness_seconds=data.COMPANION_MAX_STALENESS_SECONDS[
                "HERAT_PAPER_TOMORROW"
            ],
        )
        stale_epoch = int(herat.bar_epoch[200]) - 900  # last missing 15m slot
        stale_target = int(np.searchsorted(abs_bars.bar_epoch, stale_epoch))
        self.assertEqual(int(abs_bars.bar_epoch[stale_target]), stale_epoch)
        self.assertEqual(float(herat_aligned["is_fresh"][stale_target]), 0.0)
        self.assertTrue(np.isnan(herat_aligned["ret_1_bps"][stale_target]))
        self.assertGreater(
            float(stale_epoch - herat.bar_epoch[199]),
            data.COMPANION_MAX_STALENESS_SECONDS["HERAT_PAPER_TOMORROW"],
        )

        resume_epoch = int(herat.bar_epoch[200])
        resume_target = int(np.searchsorted(abs_bars.bar_epoch, resume_epoch))
        self.assertEqual(float(herat_aligned["is_fresh"][resume_target]), 1.0)
        self.assertAlmostEqual(
            float(herat_aligned["close"][resume_target]),
            float(herat.close[200]),
            places=9,
        )

        # Short XAU weekend gap -> carry-forward within 72h tolerance.
        xau = data.load_asset_bars(db_path, "15m", "XAUUSD")
        xau_aligned = data.align_companion_series(
            abs_bars.bar_epoch,
            xau,
            max_staleness_seconds=data.COMPANION_MAX_STALENESS_SECONDS["XAUUSD"],
        )
        carry_epoch = int(xau.bar_epoch[399]) + 4 * 900  # inside the missing gap
        carry_target = int(np.searchsorted(abs_bars.bar_epoch, carry_epoch))
        self.assertEqual(int(abs_bars.bar_epoch[carry_target]), carry_epoch)
        self.assertEqual(float(xau_aligned["is_fresh"][carry_target]), 1.0)
        self.assertAlmostEqual(
            float(xau_aligned["close"][carry_target]), float(xau.close[399]), places=9
        )
        self.assertTrue(np.isfinite(xau_aligned["ret_1_bps"][carry_target]))
        self.assertLessEqual(
            float(carry_epoch - xau.bar_epoch[399]),
            data.COMPANION_MAX_STALENESS_SECONDS["XAUUSD"],
        )
        resume_epoch = int(xau.bar_epoch[400])
        resume_target = int(np.searchsorted(abs_bars.bar_epoch, resume_epoch))
        self.assertEqual(float(xau_aligned["is_fresh"][resume_target]), 1.0)
        self.assertAlmostEqual(
            float(xau_aligned["close"][resume_target]), float(xau.close[400]), places=9
        )

        # Parity / bubble formula and OUNCE_TO_MESGHAL_705 constant.
        herat_close = herat_aligned["close"]
        xau_close = xau_aligned["close"]
        parity, bubble = data.compute_parity_and_bubble(
            abs_bars.close, herat_close, xau_close
        )
        usable = np.isfinite(parity)
        self.assertGreater(int(usable.sum()), 0)
        expected_parity = (
            xau_close[usable] * herat_close[usable] / data.OUNCE_TO_MESGHAL_705
        )
        np.testing.assert_allclose(parity[usable], expected_parity, rtol=1e-12)
        expected_bubble = 10000.0 * (abs_bars.close[usable] / expected_parity - 1.0)
        np.testing.assert_allclose(bubble[usable], expected_bubble, rtol=1e-12)
    def test_pivot_confirmation_delay_and_sr_zones(self) -> None:
        market, epochs = _build_market(seed=21, bars=BARS)
        template = market["ABSHODEH_PAPER_TOMORROW"]
        close = np.full(BARS, 100.0)
        open_ = close.copy()
        high = close + 0.05
        low = close - 0.05
        high[100] = 200.0
        bars = data.AssetBars(
            asset=template.asset,
            timeframe=template.timeframe,
            bar_epoch=epochs,
            open=open_,
            high=high,
            low=low,
            close=close,
            tick_count=template.tick_count,
            trade_count=template.trade_count,
            buy_count=template.buy_count,
            sell_count=template.sell_count,
        )

        pivots = ind.find_swing_pivots(bars, pivot_k=3)
        spike = [
            pivot
            for pivot in pivots
            if pivot[1] == 100
            and pivot[2] == ind.SWING_HIGH
            and abs(pivot[3] - 200.0) < 1e-9
        ]
        self.assertTrue(spike, "synthetic spike is not a confirmed swing high")
        self.assertEqual(int(spike[0][0]), 103)

        for t in (100, 101, 102):
            supports, resistances = ind.compute_sr_zones(bars, t, pivot_k=3)
            self.assertFalse(
                any(zone.level >= 150.0 for zone in resistances),
                f"unconfirmed spike leaked into resistance zones at bar {t}",
            )

        supports, resistances = ind.compute_sr_zones(bars, 103, pivot_k=3)
        self.assertTrue(
            any(abs(zone.level - 200.0) <= 1.0 for zone in resistances),
            "confirmed spike is missing from resistance zones at bar 103",
        )
        for zone in resistances[:3]:
            self.assertGreaterEqual(zone.touches, 1)
            self.assertGreater(zone.strength, 0.0)
            self.assertIn(zone.kind, ("SUPPORT", "RESISTANCE"))

    def test_strict_future_perturbation_zero_leakage(self) -> None:
        market, epochs = _build_market(seed=31, bars=BARS)
        threshold_epoch = int(epochs[400])
        cutoff = 401
        rng = np.random.default_rng(99)
        perturbed: dict[str, data.AssetBars] = {}
        for asset, bars in market.items():
            mask = bars.bar_epoch > threshold_epoch
            open_ = bars.open.copy()
            high = bars.high.copy()
            low = bars.low.copy()
            close = bars.close.copy()
            open_[mask] *= 3.0
            high[mask] *= 3.0
            low[mask] *= 3.0
            close[mask] = close[mask] * 3.0 + rng.normal(0.0, 25.0, int(mask.sum()))
            high[mask] = np.maximum.reduce([high[mask], open_[mask], close[mask]])
            low[mask] = np.minimum.reduce([low[mask], open_[mask], close[mask]])
            perturbed[asset] = data.AssetBars(
                asset=asset,
                timeframe=bars.timeframe,
                bar_epoch=bars.bar_epoch.copy(),
                open=open_,
                high=high,
                low=low,
                close=close,
                tick_count=bars.tick_count.copy(),
                trade_count=bars.trade_count.copy(),
                buy_count=bars.buy_count.copy(),
                sell_count=bars.sell_count.copy(),
            )

        target = "ABSHODEH_PAPER_TOMORROW"
        names_o, features_o = ind.compute_ta_features(market[target])
        names_p, features_p = ind.compute_ta_features(perturbed[target])
        self.assertEqual(names_o, names_p)
        np.testing.assert_allclose(
            features_o[:cutoff], features_p[:cutoff], rtol=1e-12, atol=1e-12
        )

        structure_names_o, structure_o, _ = ind.compute_causal_structure(market[target])
        structure_names_p, structure_p, _ = ind.compute_causal_structure(
            perturbed[target]
        )
        self.assertEqual(structure_names_o, structure_names_p)
        np.testing.assert_allclose(
            structure_o[:cutoff], structure_p[:cutoff], rtol=1e-12, atol=1e-12
        )

        regime_cols = [names_o.index(name) for name in ai.REGIME_FEATURE_NAMES]
        regime_o = features_o[:, regime_cols]
        regime_p = features_p[:, regime_cols]
        hmm_o = ai.CausalRegimeHMM(seed=3).fit(regime_o[:300])
        hmm_p = ai.CausalRegimeHMM(seed=3).fit(regime_p[:300])
        probability_o = hmm_o.filter_proba(regime_o)
        probability_p = hmm_p.filter_proba(regime_p)
        np.testing.assert_allclose(
            probability_o[:cutoff], probability_p[:cutoff], rtol=1e-12, atol=1e-12
        )

        ret_index = names_o.index("ret_1_bps")
        vol_index = names_o.index("realized_vol_12_bps")
        breaks_o = ai.causal_ruptures_break_features(
            features_o[:, ret_index], features_o[:, vol_index]
        )
        breaks_p = ai.causal_ruptures_break_features(
            features_p[:, ret_index], features_p[:, vol_index]
        )
        np.testing.assert_allclose(
            breaks_o[:cutoff], breaks_p[:cutoff], rtol=1e-12, atol=1e-12
        )

        analog_names_o, analog_o, _ = ai.causal_stumpy_analog_features(
            market[target].close
        )
        analog_names_p, analog_p, _ = ai.causal_stumpy_analog_features(
            perturbed[target].close
        )
        self.assertEqual(analog_names_o, analog_names_p)
        np.testing.assert_allclose(
            analog_o[:cutoff], analog_p[:cutoff], rtol=1e-12, atol=1e-12
        )

        tri_names_o, tri_o, _ = ai.build_tri_asset_features(
            target, market[target], market, timeframe="15m"
        )
        tri_names_p, tri_p, _ = ai.build_tri_asset_features(
            target, perturbed[target], perturbed, timeframe="15m"
        )
        self.assertEqual(tri_names_o, tri_names_p)
        self.assertIn("bubble_z_48", tri_names_o)
        np.testing.assert_allclose(
            tri_o[:cutoff], tri_p[:cutoff], rtol=1e-12, atol=1e-12
        )
    def test_purged_folds_embargo_and_quantile_non_crossing(self) -> None:
        for horizon in (4, 16):
            folds = ai.build_purged_folds(BARS, horizon)
            self.assertGreaterEqual(len(folds), 2)
            for fold in folds:
                train_idx = fold["train_idx"]
                val_idx = fold["val_idx"]
                eval_idx = fold["eval_idx"]
                embargo = int(fold["embargo_bars"])
                bars_horizon = int(fold["horizon_bars"])
                self.assertEqual(embargo, max(4, horizon + 4))
                self.assertLessEqual(
                    int(train_idx[-1]) + bars_horizon + embargo, int(val_idx[0])
                )
                self.assertLessEqual(
                    int(val_idx[-1]) + bars_horizon + embargo, int(eval_idx[0])
                )
                self.assertLess(int(train_idx[0]), int(train_idx[-1]))
                self.assertLess(int(val_idx[0]), int(val_idx[-1]))
                self.assertLess(int(eval_idx[0]), int(eval_idx[-1]))

        rng = np.random.default_rng(0)
        close = 100.0 * np.exp(np.cumsum(rng.normal(0.0, 0.001, BARS)))
        feature_names = list(ai.RULE_INPUTS) + [
            "ret_1_bps",
            "realized_vol_12_bps",
            "atr_pct_bps",
            "ema_21_slope_bps",
        ]
        feature_matrix = rng.normal(0.0, 1.0, (BARS, len(feature_names)))
        regime_cols = [
            feature_names.index(name) for name in ai.REGIME_FEATURE_NAMES
        ]
        regime_matrix = feature_matrix[:, regime_cols]
        y = ai.forward_return_bps(close, 4)
        fold = ai.build_purged_folds(BARS, 4)[0]
        predictions, regimes = ai._fit_predict_fold(
            feature_names,
            feature_matrix,
            y,
            fold["train_idx"],
            fold["val_idx"],
            fold["eval_idx"],
            regime_matrix,
            horizon_bars=4,
            close=close,
            n_jobs=2,
        )
        self.assertIn(ai.ZERO_RETURN, predictions)
        self.assertIn(ai.TA_RULE, predictions)
        self.assertIn(ai.LGBM_QUANTILE, predictions)
        self.assertIn(ai.REGIME_ENSEMBLE, predictions)
        for model, (p10, p50, p90) in predictions.items():
            self.assertEqual(p10.shape[0], int(fold["eval_idx"].shape[0]))
            self.assertTrue(np.all(np.isfinite(p10)), model)
            self.assertTrue(np.all(np.isfinite(p50)), model)
            self.assertTrue(np.all(np.isfinite(p90)), model)
            self.assertTrue(np.all(p10 <= p50 + 1e-9), model)
            self.assertTrue(np.all(p50 <= p90 + 1e-9), model)
        self.assertEqual(int(regimes.shape[0]), int(fold["eval_idx"].shape[0]))

    def test_cli_end_to_end_smoke(self) -> None:
        import importlib.util

        db_path = self._tmp / "ohlcv.sqlite3"
        out_dir = self._tmp / "out"
        create_synthetic_db(db_path, bars=BARS)
        script_path = Path(__file__).resolve().parents[1] / "scripts" / "run_ta_lab.py"
        spec = importlib.util.spec_from_file_location("ta_lab_cli_smoke", script_path)
        module = importlib.util.module_from_spec(spec)
        assert spec.loader is not None
        spec.loader.exec_module(module)
        exit_code = module.main(
            [
                "--db-path",
                str(db_path),
                "--out-dir",
                str(out_dir),
                "--timeframes",
                "15m",
                "--assets",
                "XAUUSD",
                "--n-jobs",
                "2",
                "--seed",
                "0",
                "--quiet",
            ]
        )
        self.assertEqual(exit_code, 0)

        benchmark_path = out_dir / "ta_lab_benchmark.json"
        snapshot_path = out_dir / "ta_lab_latest_snapshot.json"
        report_path = out_dir / "ta_lab_report.md"
        for path in (benchmark_path, snapshot_path, report_path):
            self.assertTrue(path.exists(), f"missing artifact {path}")
            self.assertGreater(path.stat().st_size, 0)

        benchmark = json.loads(benchmark_path.read_text(encoding="utf-8"))
        self.assertTrue(benchmark["results"])
        self.assertIn("errors", benchmark)
        result = next(iter(benchmark["results"].values()))
        self.assertIn("models", result)
        self.assertTrue(result["models"])
        for metrics in result["models"].values():
            for key in (
                "n",
                "mae_bps",
                "zero_mae_bps",
                "skill_pct",
                "dir_acc",
                "dir_n",
                "p10_p90_coverage",
                "avg_pinball_loss",
                "regime_skills",
            ):
                self.assertIn(key, metrics)

        snapshot = json.loads(snapshot_path.read_text(encoding="utf-8"))
        self.assertTrue(snapshot["assets"])
        entry = next(iter(snapshot["assets"].values()))
        for key in (
            "asset",
            "timeframe",
            "latest_close",
            "regime",
            "bars_since_ruptures_break",
            "support_zones",
            "resistance_zones",
            "last_bos",
            "last_choch",
            "latest_analogs",
            "tri_asset_alignment_score",
            "bubble_bps",
            "forecasts",
        ):
            self.assertIn(key, entry)
        self.assertIn(entry["regime"]["name"], ai.REGIME_NAMES)
        self.assertTrue(any(entry["forecasts"].values()))

        report = report_path.read_text(encoding="utf-8")
        self.assertIn("Benchmark Performance", report)
        self.assertIn("Latest Multi-Asset", report)

    def test_tehran_weekday_open_saturday_closed_friday(self) -> None:
        # 2026-12-04 08:30:00Z -> 12:00 Tehran (Friday); 2026-12-05 08:30:00Z -> 12:00 Tehran (Saturday).
        import datetime

        friday_noon = int(
            datetime.datetime(2026, 12, 4, 8, 30, tzinfo=datetime.timezone.utc).timestamp()
        )
        saturday_noon = int(
            datetime.datetime(2026, 12, 5, 8, 30, tzinfo=datetime.timezone.utc).timestamp()
        )
        sunday_noon = int(
            datetime.datetime(2026, 12, 6, 8, 30, tzinfo=datetime.timezone.utc).timestamp()
        )
        epochs = np.asarray([friday_noon, saturday_noon, sunday_noon], dtype=np.int64)
        _, _, is_open = ind._tehran_cyclical(epochs)
        self.assertEqual(float(is_open[0]), 0.0)
        self.assertEqual(float(is_open[1]), 1.0)
        self.assertEqual(float(is_open[2]), 1.0)

    def test_nearest_sr_distance_used_for_features(self) -> None:
        market, epochs = _build_market(seed=41, bars=200)
        template = market["XAUUSD"]
        n = template.n_bars
        # Strictly increasing baseline avoids spurious flat-bar swing lows.
        close = 100.0 + 0.02 * np.arange(n, dtype=np.float64)
        open_ = close.copy()
        high = close + 0.3
        low = close - 0.3
        # Strong support at ~90 (4 touches -> higher summed strength) vs closer support at ~99 (1 touch).
        for idx in (120, 135, 150, 165):
            low[idx] = 90.0
            close[idx] = 91.0
        low[185] = 99.0
        bars = data.AssetBars(
            asset=template.asset,
            timeframe=template.timeframe,
            bar_epoch=epochs,
            open=open_,
            high=high,
            low=low,
            close=close,
            tick_count=template.tick_count,
            trade_count=template.trade_count,
            buy_count=template.buy_count,
            sell_count=template.sell_count,
        )
        names, matrix, meta = ind.compute_causal_structure(bars, pivot_k=3, sr_lookback=120)
        dist_idx = names.index("dist_support_atr")
        self.assertGreaterEqual(len(meta["support_zones"]), 2)
        strongest = meta["support_zones"][0]
        nearest = min(meta["support_zones"], key=lambda z: (z.distance_atr, -z.strength))
        self.assertLess(abs(strongest.level - 90.0), 1.5)
        self.assertLess(abs(nearest.level - 99.0), 1.5)
        self.assertAlmostEqual(float(matrix[-1, dist_idx]), nearest.distance_atr, places=6)

    def test_hmm_fallback_canonical_order_and_continuous_filtering(self) -> None:
        rng = np.random.default_rng(7)
        X_small = rng.normal(0.0, 1.0, (9, 4))
        hmm = ai.CausalRegimeHMM(seed=0).fit(X_small)
        self.assertTrue(hmm._fallback)
        probe = np.asarray(
            [
                [5.0, 0.0, 0.0, 0.0],
                [0.0, 0.0, 0.0, 0.0],
                [-5.0, 0.0, 0.0, 0.0],
            ],
            dtype=np.float64,
        )
        proba = hmm.filter_proba(probe)
        self.assertEqual(int(np.argmax(proba[0])), 0)
        self.assertEqual(int(np.argmax(proba[2])), 2)

        market, _ = _build_market(seed=43, bars=BARS)
        bars = market["XAUUSD"]
        names, ta_mat = ind.compute_ta_features(bars)
        reg_cols = [names.index(col) for col in ai.REGIME_FEATURE_NAMES]
        reg = ta_mat[:, reg_cols]
        hmm_full = ai.CausalRegimeHMM(seed=0).fit(reg[:300])
        p_orig = hmm_full.filter_proba(reg)
        reg_mut = reg.copy()
        reg_mut[350:] *= -4.0
        p_mut = hmm_full.filter_proba(reg_mut)
        np.testing.assert_allclose(p_orig[:350], p_mut[:350], rtol=1e-12, atol=1e-12)

    def test_feature_assembly_includes_ruptures_and_per_horizon_stumpy(self) -> None:
        import importlib.util

        script_path = Path(__file__).resolve().parents[1] / "scripts" / "run_ta_lab.py"
        spec = importlib.util.spec_from_file_location("ta_lab_cli_assemble", script_path)
        module = importlib.util.module_from_spec(spec)
        assert spec.loader is not None
        spec.loader.exec_module(module)

        market, _ = _build_market(seed=51, bars=BARS)
        bars = market["ABSHODEH_PAPER_TOMORROW"]
        bundle = module._assemble_features("ABSHODEH_PAPER_TOMORROW", "1h", bars, market)
        self.assertIn("ruptures_bars_since_break", bundle["base_names"])
        self.assertIn("ruptures_recent_break", bundle["base_names"])

        names_4, mat_4, analogs_4 = module._with_horizon_analogs(bundle, bars, 4)
        names_12, mat_12, analogs_12 = module._with_horizon_analogs(bundle, bars, 12)
        self.assertIn("ruptures_bars_since_break", names_4)
        self.assertEqual(names_4, names_12)
        idx_ret = names_4.index("analog_mean_ret_bps")
        self.assertFalse(np.allclose(mat_4[:, idx_ret], mat_12[:, idx_ret]))
        self.assertEqual(len(analogs_4), len(analogs_12))

    def test_non_stationary_price_levels_excluded_and_forecast_latest_purged(self) -> None:
        self.assertIn("atr_14", ai.NON_STATIONARY_ML_EXCLUDE)
        self.assertIn("parity_toman", ai.NON_STATIONARY_ML_EXCLUDE)

        rng = np.random.default_rng(11)
        y_noise = rng.normal(0.0, 20.0, 120)
        opposite_preds = [-2.0 * y_noise, -1.5 * y_noise]
        w_zero = ai._solve_shrunk_mae_weights(opposite_preds, y_noise)
        self.assertEqual(float(np.sum(w_zero)), 0.0)

        market, _ = _build_market(seed=61, bars=BARS)
        bars = market["HERAT_PAPER_TOMORROW"]
        ta_names, ta_mat = ind.compute_ta_features(bars)
        tri_names, tri_mat, _ = ai.build_tri_asset_features(
            "HERAT_PAPER_TOMORROW", bars, market, timeframe="15m"
        )
        names = list(ta_names) + list(tri_names)
        mat = np.column_stack([ta_mat, tri_mat])
        reg_cols = [names.index(col) for col in ai.REGIME_FEATURE_NAMES]
        res = ai.forecast_latest(
            names,
            mat,
            bars.close,
            mat[:, reg_cols],
            horizon_bars=4,
            seed=0,
            n_jobs=2,
        )
        self.assertIsNotNone(res)
        assert res is not None
        self.assertIn(ai.REGIME_ENSEMBLE, res["models"])
        p_map = res["models"][ai.REGIME_ENSEMBLE]["ret_bps"]
        self.assertLessEqual(p_map["p10"], p_map["p50"] + 1e-9)
        self.assertLessEqual(p_map["p50"], p_map["p90"] + 1e-9)




