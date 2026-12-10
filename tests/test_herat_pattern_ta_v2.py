"""Unit tests for Herat Rise/Fall Pattern Lab, Enhanced TA V2, and GPU Net."""

from __future__ import annotations

from pathlib import Path
import tempfile
import unittest

import numpy as np
import torch

from core.market_intelligence import herat_pattern_ta_v2 as herat_v2
from core.market_intelligence import herat_pattern_ta_v2_chart as herat_chart
from core.market_intelligence.ta_lab_data import AssetBars
from scripts.train_herat_ta_v2_gpu import HeratConvTransformerNet


def _synthetic_bars(
    asset: str,
    timeframe: str,
    epochs: np.ndarray,
    prices: np.ndarray,
    *,
    rng: np.random.Generator,
    with_flow: bool = True,
) -> AssetBars:
    n = epochs.size
    noise = rng.normal(0.0, 0.0008, n)
    op = prices * np.exp(-0.5 * noise)
    cl = prices.copy()
    hi = np.maximum(op, cl) * (1.0 + np.abs(rng.normal(0.0, 0.0006, n)))
    lo = np.minimum(op, cl) * (1.0 - np.abs(rng.normal(0.0, 0.0006, n)))
    if with_flow:
        buy = rng.integers(1, 20, size=n).astype(np.float64)
        sell = rng.integers(1, 20, size=n).astype(np.float64)
        tr = rng.integers(0, 10, size=n).astype(np.float64)
    else:
        buy = np.zeros(n, dtype=np.float64)
        sell = np.zeros(n, dtype=np.float64)
        tr = rng.integers(1, 15, size=n).astype(np.float64)
    return AssetBars(
        asset=asset,
        timeframe=timeframe,
        bar_epoch=epochs.astype(np.int64),
        open=op,
        high=hi,
        low=lo,
        close=cl,
        tick_count=(buy + sell + tr + 1.0),
        trade_count=tr,
        buy_count=buy,
        sell_count=sell,
    )


def _synthetic_bundle(n_5m: int = 1200, *, seed: int = 7) -> tuple[dict[str, AssetBars], dict[str, AssetBars], np.ndarray]:
    rng = np.random.default_rng(seed)
    start = 1_794_000_000
    ep = start + 300 * np.arange(n_5m, dtype=np.int64)
    drift = np.cumsum(rng.normal(0.0, 0.0009, n_5m))
    herat_px = 290_000.0 * np.exp(drift)
    usdt_px = 292_500.0 * np.exp(drift + 0.002 * np.sin(np.arange(n_5m) / 20.0))
    cash_px = herat_px * np.exp(rng.normal(-0.0005, 0.0005, n_5m))
    today_px = herat_px * np.exp(rng.normal(-0.0002, 0.0004, n_5m))
    tr_px = herat_px * np.exp(rng.normal(0.0, 0.0005, n_5m))
    xau_px = 3_750.0 * np.exp(np.cumsum(rng.normal(0.0, 0.0005, n_5m)))
    absh_px = (xau_px * herat_px / 6.605) * np.exp(rng.normal(0.005, 0.001, n_5m))

    bars_5m = {
        "HERAT_PAPER_TOMORROW": _synthetic_bars("HERAT_PAPER_TOMORROW", "5m", ep, herat_px, rng=rng),
        "HERAT_CASH": _synthetic_bars("HERAT_CASH", "5m", ep[::2], cash_px[::2], rng=rng),
        "HERAT_PAPER_TODAY": _synthetic_bars("HERAT_PAPER_TODAY", "5m", ep[::3], today_px[::3], rng=rng),
        "HERAT_TRADES": _synthetic_bars("HERAT_TRADES", "5m", ep, tr_px, rng=rng, with_flow=False),
        "USDT_IRT": _synthetic_bars("USDT_IRT", "5m", ep, usdt_px, rng=rng, with_flow=False),
        "XAUUSD": _synthetic_bars("XAUUSD", "5m", ep, xau_px, rng=rng, with_flow=False),
        "ABSHODEH_PAPER_TOMORROW": _synthetic_bars("ABSHODEH_PAPER_TOMORROW", "5m", ep, absh_px, rng=rng),
    }
    mtf = {
        "15m": _synthetic_bars("HERAT_PAPER_TOMORROW", "15m", ep[::3], herat_px[::3], rng=rng),
        "1h": _synthetic_bars("HERAT_PAPER_TOMORROW", "1h", ep[::12], herat_px[::12], rng=rng),
        "4h": _synthetic_bars("HERAT_PAPER_TOMORROW", "4h", ep[::48], herat_px[::48], rng=rng),
    }
    return bars_5m, mtf, ep


class CausalityHeratV2Tests(unittest.TestCase):
    def test_strict_causal_suffix_perturbation_is_bit_identical(self) -> None:
        bars_a, mtf_a, ep = _synthetic_bundle(900, seed=11)
        cutoff_idx = 620
        cutoff_ep = int(ep[cutoff_idx])
        bars_b: dict[str, AssetBars] = {}
        for k, b in bars_a.items():
            mask = b.bar_epoch > cutoff_ep
            cl = b.close.copy()
            cl[mask] *= 1.35
            hi = b.high.copy()
            hi[mask] *= 1.40
            lo = b.low.copy()
            lo[mask] *= 0.80
            op = b.open.copy()
            op[mask] *= 1.15
            buy = b.buy_count.copy()
            buy[mask] += 999.0
            sell = b.sell_count.copy()
            sell[mask] += 1.0
            tr = b.trade_count.copy()
            tr[mask] += 777.0
            bars_b[k] = AssetBars(
                asset=b.asset,
                timeframe=b.timeframe,
                bar_epoch=b.bar_epoch,
                open=op,
                high=hi,
                low=lo,
                close=cl,
                tick_count=b.tick_count,
                trade_count=tr,
                buy_count=buy,
                sell_count=sell,
            )
        mtf_b: dict[str, AssetBars] = {}
        for tf, b in mtf_a.items():
            mask = b.bar_epoch > cutoff_ep
            cl = b.close.copy()
            cl[mask] *= 1.35
            mtf_b[tf] = AssetBars(
                asset=b.asset,
                timeframe=b.timeframe,
                bar_epoch=b.bar_epoch,
                open=b.open.copy(),
                high=b.high.copy(),
                low=b.low.copy(),
                close=cl,
                tick_count=b.tick_count,
                trade_count=b.trade_count,
                buy_count=b.buy_count,
                sell_count=b.sell_count,
            )

        ds_a = herat_v2.build_herat_v2_dataset(
            cutoff_epoch=cutoff_ep,
            last_bar_epoch=int(ep[-1]),
            embargo_seconds=3600,
            bars_5m_fixture=bars_a,
            mtf_fixture=mtf_a,
        )
        ds_b = herat_v2.build_herat_v2_dataset(
            cutoff_epoch=cutoff_ep,
            last_bar_epoch=int(ep[-1]),
            embargo_seconds=3600,
            bars_5m_fixture=bars_b,
            mtf_fixture=mtf_b,
        )
        np.testing.assert_allclose(
            ds_a.domain_X[: cutoff_idx + 1], ds_b.domain_X[: cutoff_idx + 1], rtol=0.0, atol=0.0
        )
        np.testing.assert_allclose(
            ds_a.ta_v2_X[: cutoff_idx + 1], ds_b.ta_v2_X[: cutoff_idx + 1], rtol=0.0, atol=0.0
        )
        np.testing.assert_allclose(
            ds_a.pattern_X[: cutoff_idx + 1], ds_b.pattern_X[: cutoff_idx + 1], rtol=0.0, atol=0.0
        )


class HeratTradesIsolationTests(unittest.TestCase):
    """Step 2: the executed ``HERAT_TRADES`` tape never reaches the models."""

    def test_trades_series_and_patterns_are_gone(self) -> None:
        self.assertNotIn("HERAT_TRADES", herat_v2.HERAT_SERIES)
        codes = {spec.code for spec in herat_v2.PATTERN_CATALOG}
        self.assertEqual(len(herat_v2.PATTERN_CATALOG), 20)
        self.assertNotIn("bull_trades_above_quote", codes)
        self.assertNotIn("bear_trades_below_quote", codes)
        self.assertEqual([code for code in codes if "trades" in code], [])

    def test_perturbing_trades_bars_keeps_domain_and_patterns_bit_identical(self) -> None:
        bars_a, mtf, ep = _synthetic_bundle(900, seed=23)
        trades = bars_a["HERAT_TRADES"]
        bars_b = dict(bars_a)
        bars_b["HERAT_TRADES"] = AssetBars(
            asset=trades.asset,
            timeframe=trades.timeframe,
            bar_epoch=trades.bar_epoch,
            open=trades.open * 1.50,
            high=trades.high * 1.70,
            low=trades.low * 0.50,
            close=trades.close * 1.40,
            tick_count=trades.tick_count * 3.0,
            trade_count=trades.trade_count * 25.0,
            buy_count=trades.buy_count + 500.0,
            sell_count=trades.sell_count + 500.0,
        )
        cutoff_ep = int(ep[620])
        kwargs = {
            "cutoff_epoch": cutoff_ep,
            "last_bar_epoch": int(ep[-1]),
            "embargo_seconds": 3600,
            "mtf_fixture": mtf,
        }
        ds_a = herat_v2.build_herat_v2_dataset(bars_5m_fixture=bars_a, **kwargs)
        ds_b = herat_v2.build_herat_v2_dataset(bars_5m_fixture=bars_b, **kwargs)
        self.assertEqual(ds_a.domain_names, ds_b.domain_names)
        self.assertEqual(
            [name for name in ds_a.domain_names if "trades" in name], []
        )
        self.assertEqual(
            [name for name in ds_a.pattern_names if "trades" in name], []
        )
        np.testing.assert_array_equal(ds_a.domain_X, ds_b.domain_X)
        np.testing.assert_array_equal(ds_a.pattern_X, ds_b.pattern_X)


class ForbiddenConstantTests(unittest.TestCase):
    def test_no_forbidden_lifetime_constant(self) -> None:
        forbidden = "lifetime" + "_seconds"
        root = Path(__file__).resolve().parents[1]
        for rel in (
            "core/market_intelligence/herat_pattern_ta_v2.py",
            "core/market_intelligence/herat_pattern_ta_v2_chart.py",
            "scripts/train_herat_ta_v2_gpu.py",
            "scripts/run_herat_pattern_ta_v2_10d.py",
        ):
            src = (root / rel).read_text(encoding="utf-8")
            self.assertNotIn(forbidden, src, f"Found {forbidden} in {rel}")


class EndToEndHeratV2Tests(unittest.TestCase):
    def test_gpu_net_edge_lengths_and_synthetic_eval_chart(self) -> None:
        net = HeratConvTransformerNet(seq_channels=32, static_dim=64, d_model=48, n_heads=4, n_layers=2)
        net.eval()
        with torch.no_grad():
            for seq_len in (1, 16, 128):
                x_seq = torch.randn(2, seq_len, 32)
                x_st = torch.randn(2, 64)
                ck = torch.randn(2, 6)
                ov = torch.tensor([[True, False, True, False], [False, True, False, True]])
                out, _ = net(x_seq, x_st, ck, ov)
                self.assertEqual(tuple(out.shape), (2, 4))
                self.assertTrue(torch.isfinite(out).all())

        bars_5m, mtf, ep = _synthetic_bundle(1200, seed=19)
        cutoff_ep = int(ep[920])
        ds = herat_v2.build_herat_v2_dataset(
            cutoff_epoch=cutoff_ep,
            last_bar_epoch=int(ep[-1]),
            embargo_seconds=3600,
            bars_5m_fixture=bars_5m,
            mtf_fixture=mtf,
        )
        with tempfile.TemporaryDirectory() as tmp:
            tmp_p = Path(tmp)
            snap_paths = herat_v2.export_herat_v2_snapshot(tmp_p / "snap", dataset=ds)
            self.assertTrue(snap_paths["snapshot"].exists())
            result = herat_v2.evaluate_herat_pattern_ta_v2_10d(
                output_dir=tmp_p / "out",
                include_joint_v4=False,
                dataset_override=ds,
                n_jobs=2,
            )
            paths = herat_chart.write_herat_ta_v2_outputs(result, tmp_p / "out")
            html_txt = paths["chart"].read_text(encoding="utf-8")
            ok_js, msg_js = herat_chart.validate_embedded_scripts(html_txt)
            self.assertTrue(ok_js, msg_js)
            self.assertGreater(len(result["pattern_discovery"]), 20)


if __name__ == "__main__":
    unittest.main()
