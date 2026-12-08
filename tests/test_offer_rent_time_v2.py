"""Unit tests for the fast offer-by-offer coded-rent + Tehran-time V2 study.

Run with the isolated lab interpreter::

    /srv/trading-bot/market-data/bubble-lab-venv/bin/python \\
        -m unittest tests/test_offer_rent_time_v2.py -v
"""

from __future__ import annotations

import ast
from datetime import datetime
import json
import math
from pathlib import Path
import shutil
import tempfile
import unittest
from zoneinfo import ZoneInfo

import numpy as np

from core.market_intelligence import offer_rent_time_v2 as rent_v2
from core.market_intelligence import offer_rent_time_v2_chart as chart
from core.market_intelligence.bubble_ta_finetune_v2 import build_clean_tape_and_dataset
from core.market_intelligence.offer_rent_time_stream import (
    SEQ_ID_NAMES,
    build_offer_state_features,
    load_offer_stream,
)

TEHRAN = ZoneInfo("Asia/Tehran")
PROJECT_ROOT = Path(__file__).resolve().parents[1]
NEW_MODULES = (
    PROJECT_ROOT / "core/market_intelligence/offer_rent_time_v2.py",
    PROJECT_ROOT / "core/market_intelligence/offer_rent_time_v2_chart.py",
    PROJECT_ROOT / "scripts/run_offer_rent_time_v2_10d.py",
)
# The forbidden market-wide constant: identical for every offer, zero signal.
FORBIDDEN_COLUMN = "lifetime_seconds"
DAYS = 16
MINUTES_PER_DAY = 300
OFFERS_PER_MINUTE = 2
CODED_SUFFIX = 77_000
FORMS = (
    ("PAPER_NORMAL", "TOMORROW"),
    ("PHYSICAL", "TOMORROW"),
    ("PAPER_NORMAL", "TODAY"),
    ("PAPER_SWIM", "TOMORROW"),
    ("PAPER_REVERSE", "TOMORROW"),
)
HOUR_BIAS = {
    9: -40.0,
    10: -25.0,
    11: -10.0,
    12: 5.0,
    13: 18.0,
    14: 30.0,
    15: 22.0,
    16: 6.0,
    17: -18.0,
    18: -30.0,
}
WEEKDAY_BIAS = {0: 12.0, 1: 8.0, 2: -6.0, 3: -14.0, 4: 4.0, 5: -22.0, 6: 0.0}


def _tehran_epoch(year: int, month: int, day: int, hour: int, minute: int) -> int:
    return int(datetime(year, month, day, hour, minute, tzinfo=TEHRAN).timestamp())

def _write_fixture(tmpdir: Path) -> tuple[Path, Path]:
    """Synthetic offer/quote export with injected coded-rent + Tehran signals."""

    import pyarrow as pa
    import pyarrow.parquet as pq

    day0 = _tehran_epoch(2026, 9, 5, 0, 0)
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
    q_occurred: list[float] = []
    q_available: list[float] = []
    q_persisted: list[float] = []
    q_series: list[str] = []
    q_price: list[float] = []
    serial = 0
    for day in range(DAYS):
        session_start = day0 + day * 86_400 + 9 * 3_600
        weekday = (datetime.fromtimestamp(session_start, tz=TEHRAN).weekday() + 2) % 7
        for minute in range(MINUTES_PER_DAY):
            moment_base = session_start + minute * 60
            hour = 9 + minute // 60
            drift = 26.0 * math.sin((day * MINUTES_PER_DAY + minute) / 37.0)
            bias = HOUR_BIAS.get(hour, 0.0) + WEEKDAY_BIAS.get(weekday, 0.0) + drift
            parity = 118_000_000.0 * (1.0 + 0.002 * math.sin(minute / 23.0))
            spot_price = parity * math.exp(bias / 10_000.0)
            for index in range(OFFERS_PER_MINUTE):
                serial += 1
                moment = float(moment_base + index * 23)
                form = FORMS[(serial // 5) % len(FORMS)]
                is_spot = form == ("PAPER_NORMAL", "TOMORROW")
                is_buy = serial % 2 == 1
                lot = 3.0 if (serial // 4) % 5 == 0 else float(1 + serial % 2)
                tilt = (-1.0 if is_buy else 1.0) * 0.00008 * (index + 1)
                level = spot_price * (1.0 + tilt)
                if form[0] == "PHYSICAL":
                    level *= 1.00035
                elif form[0] == "PAPER_SWIM":
                    level *= 0.9997
                elif form[0] == "PAPER_REVERSE":
                    level *= 1.0002
                if form[1] == "TODAY":
                    level *= 0.99965
                if serial % 3 == 0:
                    level = round(level / 100_000.0) * 100_000.0 + CODED_SUFFIX
                occurred.append(moment)
                available.append(moment + 2.0)
                persisted.append(moment + 3.0)
                sequence.append(serial)
                trade_form.append(form[0])
                settlement.append(form[1])
                side.append("BUY" if is_buy else "SELL")
                price.append(float(level))
                quantity.append(lot)
                eligible.append(is_spot)
                conditional.append(bool(form[0] == "PAPER_SWIM" and (serial // 4) % 11 == 0))
                quality.append("REJECTED" if serial % 313 == 0 else "ELIGIBLE")
        for minute in range(0, MINUTES_PER_DAY + 20):
            moment = session_start + minute * 300
            for name, value in (
                ("XAUUSD", 3_800.0 + 2.0 * math.sin(minute / 20.0)),
                ("PAXG", 3_805.0 + 2.0 * math.sin(minute / 20.0)),
                ("HERAT_TOMORROW", 297_000.0 + 900.0 * math.sin(minute / 30.0)),
                ("HERAT_TODAY", 295_000.0 + 800.0 * math.sin(minute / 25.0)),
                ("USDT_TOMAN", 302_000.0 + 500.0 * math.sin(minute / 15.0)),
                ("GOLD_UNION", 118_200_000.0 + 40_000.0 * math.sin(minute / 12.0)),
                ("GOLD_AGGREGATE", 118_100_000.0 + 30_000.0 * math.sin(minute / 11.0)),
            ):
                q_occurred.append(float(moment))
                q_available.append(float(moment + 4))
                q_persisted.append(float(moment + 5))
                q_series.append(name)
                q_price.append(value)

    offers = pa.table(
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
    )
    quotes = pa.table(
        {
            "occurred_epoch": pa.array(q_occurred, pa.float64()),
            "available_epoch": pa.array(q_available, pa.float64()),
            "persisted_epoch": pa.array(q_persisted, pa.float64()),
            "series": pa.array(q_series, pa.string()),
            "price": pa.array(q_price, pa.float64()),
        }
    )
    offers_path = tmpdir / "offers.parquet"
    quotes_path = tmpdir / "quotes.parquet"
    pq.write_table(offers, offers_path)
    pq.write_table(quotes, quotes_path)
    return offers_path, quotes_path

_SHARED: dict[str, object] = {}


def shared_fixture() -> dict[str, object]:
    """One synthetic stream + clean dataset shared by the whole test module."""

    if _SHARED:
        return _SHARED
    tmpdir = Path(tempfile.mkdtemp(prefix="rent-time-v2-"))
    offers_path, quotes_path = _write_fixture(tmpdir)
    tape, ds_clean, stats = build_clean_tape_and_dataset(offers_path, quotes_path)
    stream = load_offer_stream(offers_path, quotes_path)
    _SHARED.update(
        {
            "tmpdir": tmpdir,
            "offers_path": offers_path,
            "quotes_path": quotes_path,
            "tape": tape,
            "ds_clean": ds_clean,
            "quote_stats": stats,
            "stream": stream,
        }
    )
    return _SHARED


def tearDownModule() -> None:
    tmpdir = _SHARED.get("tmpdir")
    if tmpdir is not None:
        shutil.rmtree(tmpdir, ignore_errors=True)
        _SHARED.clear()


class ForbiddenConstantTests(unittest.TestCase):
    """The market-wide constant must never appear in the V2 modules."""

    def test_new_modules_do_not_reference_the_constant(self) -> None:
        for path in NEW_MODULES:
            source = path.read_text(encoding="utf-8")
            self.assertNotIn(
                FORBIDDEN_COLUMN, source, msg=f"{path} references the constant"
            )
            tree = ast.parse(source)
            identifiers = {
                node.id for node in ast.walk(tree) if isinstance(node, ast.Name)
            }
            identifiers |= {
                node.attr for node in ast.walk(tree) if isinstance(node, ast.Attribute)
            }
            identifiers |= {
                node.arg for node in ast.walk(tree) if isinstance(node, ast.arg)
            }
            constants = {
                node.value
                for node in ast.walk(tree)
                if isinstance(node, ast.Constant) and isinstance(node.value, str)
            }
            self.assertNotIn(FORBIDDEN_COLUMN, identifiers)
            self.assertFalse(
                any(FORBIDDEN_COLUMN in value for value in constants),
                msg=f"{path} has a string literal with the constant",
            )

    def test_feature_and_sequence_names_are_free_of_the_constant(self) -> None:
        fixture = shared_fixture()
        dataset = rent_v2.build_rent_time_v2_dataset(
            stream=fixture["stream"], ds_clean=fixture["ds_clean"], seq_len=64
        )
        self.assertFalse(
            any(FORBIDDEN_COLUMN in name for name in dataset.feature_names)
        )
        self.assertGreaterEqual(dataset.n_features, 55)
        for name in (
            "dt_prev_s",
            "same_sec_cluster_size",
            "side_flip_rate_60s",
            "same_side_streak_max_300s",
            "dup_5s",
            "velocity_60s",
            "ofi_count_900s",
            "ofi_qty_300s",
            "share_lot3_300s",
            "ofi_lot3_60s",
            "consec_lot3_max_300s",
            "share_nonround_100k_300s",
            "rare_ending_freq_60s",
            "cond_count_900s",
            "cond_spread_vs_spot_bps_300s",
            "share_phys_tmr_300s",
            "spread_phys_tmr_vs_spot_bps",
            "bubble_vs_spot_bps",
            "bubble_vs_recent_center_bps",
            "bubble_z_288",
            "tehran_hour",
            "tehran_sec_of_day",
            "hour_sin",
            "weekday_cos",
            "tehran_weekday",
            "jalali_day",
            "tehran_session_progress",
            "tehran_minutes_to_close",
            "crosses_overnight",
            "tehran_hour_prior_bps",
            "tehran_weekday_prior_bps",
            "tehran_jalali_day_prior_bps",
        ):
            self.assertIn(name, dataset.feature_names, msg=name)
        self.assertEqual(len(SEQ_ID_NAMES), 6)
        self.assertEqual(
            dataset.sequences["cont"].shape[1:],
            (64, rent_v2.SEQ_CONT_CHANNELS_V2),
        )
        for name, values in dataset.sequences["ids"].items():
            self.assertEqual(values.shape, (dataset.n_bars, 64), msg=name)

class CausalSuffixInvarianceTests(unittest.TestCase):
    """Mutating offers strictly after ``t`` must not change rows at ``<= t``."""

    def test_behavioural_features_and_sequences_ignore_future_offers(self) -> None:
        from dataclasses import replace

        fixture = shared_fixture()
        stream = fixture["stream"]
        bar_epochs = np.asarray(fixture["ds_clean"].bar_end_epoch, dtype=np.int64)
        probe_row = int(bar_epochs.size // 2)
        probe_epoch = float(bar_epochs[probe_row])
        future = np.asarray(stream.occurred_epoch, dtype=np.float64) > probe_epoch
        self.assertGreater(int(np.count_nonzero(future)), 0)
        rare = rent_v2.fit_rare_ending_threshold(stream, fit_epoch=probe_epoch)
        base_feats = rent_v2.build_offer_bar_features(
            stream, bar_epochs, rare_ending=rare
        )
        base_seq = rent_v2.build_causal_offer_sequence_tensor(
            stream, bar_epochs, seq_len=64
        )

        mutated_mods = {}
        for name, modulus in rent_v2.RENT_MODS:
            values = np.asarray(stream.rent_mods[name], dtype=np.int64)
            mutated_mods[name] = np.where(
                future, (values + 3_211) % int(modulus), values
            )
        mutated = replace(
            stream,
            clean_price_toman=np.where(
                future,
                np.asarray(stream.clean_price_toman, np.float64) * 1.71 + 9_000.0,
                np.asarray(stream.clean_price_toman, np.float64),
            ),
            quantity=np.where(
                future,
                np.asarray(stream.quantity, np.float64) * 7.0 + 2.0,
                np.asarray(stream.quantity, np.float64),
            ),
            side_sign=np.where(
                future,
                -np.asarray(stream.side_sign, np.int64),
                np.asarray(stream.side_sign, np.int64),
            ),
            submarket_code=np.where(
                future,
                (np.asarray(stream.submarket_code, np.int64) + 2) % 6,
                np.asarray(stream.submarket_code, np.int64),
            ).astype(np.int8),
            is_conditional=np.where(
                future, True, np.asarray(stream.is_conditional, dtype=bool)
            ),
            offer_bubble_bps=np.where(
                future,
                np.asarray(stream.offer_bubble_bps, np.float64) + 260.0,
                np.asarray(stream.offer_bubble_bps, np.float64),
            ),
            rent_mods=mutated_mods,
        )
        mutated.features = build_offer_state_features(mutated)
        new_feats = rent_v2.build_offer_bar_features(
            mutated, bar_epochs, rare_ending=rare
        )
        new_seq = rent_v2.build_causal_offer_sequence_tensor(
            mutated, bar_epochs, seq_len=64
        )
        causal = bar_epochs <= probe_epoch
        self.assertGreater(int(np.count_nonzero(causal)), 0)
        self.assertGreater(int(np.count_nonzero(~causal)), 0)
        self.assertEqual(set(base_feats), set(new_feats))
        for name, values in base_feats.items():
            np.testing.assert_allclose(
                np.asarray(values, np.float64)[causal],
                np.asarray(new_feats[name], np.float64)[causal],
                rtol=0.0,
                atol=0.0,
                err_msg=f"future offers leaked into bar feature {name}",
            )
        np.testing.assert_allclose(
            np.asarray(base_seq["cont"], np.float64)[causal],
            np.asarray(new_seq["cont"], np.float64)[causal],
            rtol=0.0,
            atol=0.0,
            err_msg="future offers leaked into the sequence channels",
        )
        np.testing.assert_array_equal(
            np.asarray(base_seq["valid"])[causal],
            np.asarray(new_seq["valid"])[causal],
        )
        for name in SEQ_ID_NAMES:
            np.testing.assert_array_equal(
                np.asarray(base_seq["ids"][name])[causal],
                np.asarray(new_seq["ids"][name])[causal],
                err_msg=f"future offers leaked into sequence id {name}",
            )

    def test_rare_ending_threshold_is_frequency_only_and_pre_cutoff(self) -> None:
        fixture = shared_fixture()
        stream = fixture["stream"]
        cutoff = float(
            np.asarray(fixture["ds_clean"].bar_end_epoch, dtype=np.int64)[-1]
            - 10 * 86_400
        )
        rule = rent_v2.fit_rare_ending_threshold(stream, fit_epoch=cutoff)
        self.assertEqual(rule["fit_epoch"], int(cutoff))
        times = np.asarray(stream.occurred_epoch, np.float64)
        self.assertGreater(rule["n_pre_offers"], 0)
        self.assertLessEqual(
            rule["n_pre_offers"], int(np.count_nonzero(times < cutoff))
        )
        rare_values = np.asarray(rule["rare_values"], np.int64)
        self.assertGreater(rare_values.size, 0)
        endings = np.asarray(stream.rent_mods["1k"], np.int64)
        pre = (times < cutoff) & (endings >= 0)
        counts = np.bincount(endings[pre], minlength=1_000)
        self.assertTrue(bool(np.all(counts[rare_values] <= int(rule["threshold"]))))


class NeuralMaskTests(unittest.TestCase):
    """The causal attention mask must never produce ``NaN`` on padded prefixes."""

    def test_attention_mask_is_nan_free_for_zero_and_one_offer_prefixes(self) -> None:
        try:
            import torch
        except ImportError:  # pragma: no cover - defensive
            self.skipTest("torch is not installed")
        torch.manual_seed(0)
        net = rent_v2.OfferRentTimeV2Net(
            num_horizons=3, snapshot_dim=5, d_model=16, nhead=2, num_layers=1
        )
        batch, length = 4, 16
        cont = torch.zeros(batch, length, rent_v2.SEQ_CONT_CHANNELS_V2)
        valid = torch.zeros(batch, length, dtype=torch.bool)
        # Row 0 keeps *zero* known offers, row 1 one, row 2 two, row 3 four.
        valid[1, -1] = True
        valid[2, -2:] = True
        valid[3, -4:-1] = True
        ids = {
            "submarket": torch.full((batch, length), rent_v2.PAD_SUBMARKET_ID),
            "side": torch.full((batch, length), rent_v2.PAD_SIDE_ID),
            "quantity": torch.full((batch, length), rent_v2.PAD_QTY_ID),
            "conditional": torch.full((batch, length), rent_v2.PAD_COND_ID),
            "coded_ending": torch.full((batch, length), rent_v2.PAD_ENDING_ID),
            "time_gap": torch.full((batch, length), rent_v2.PAD_GAP_ID),
        }
        ids["submarket"][1, -1] = 1
        ids["side"][2, -1] = 2
        ids["quantity"][3, -1] = 3
        time_ids = {
            "hour": torch.tensor([9, 10, 11, 12], dtype=torch.long),
            "weekday": torch.zeros(batch, dtype=torch.long),
            "jalali_day": torch.full((batch,), 5, dtype=torch.long),
        }
        snapshot = torch.randn(batch, 5)
        output = net(cont, ids, valid, time_ids, snapshot)
        self.assertEqual(tuple(output.shape), (batch, 3, 2))
        self.assertTrue(bool(torch.isfinite(output).all()), msg="NaN in network output")
        # A zero-offer prefix is fine as long as it is finite (head bias only).
        self.assertTrue(bool(torch.isfinite(output[0]).all()))
        output.sum().backward()
        checked = 0
        for name, parameter in net.named_parameters():
            if parameter.grad is None:
                continue
            checked += 1
            self.assertTrue(
                bool(torch.isfinite(parameter.grad).all()),
                msg=f"NaN gradient in {name}",
            )
        self.assertGreater(checked, 0)

class RentTimeEndToEndTests(unittest.TestCase):
    """The full RentTime V2 study plus the offline dashboard artefacts."""

    def test_synthetic_benchmark_and_dashboard(self) -> None:
        fixture = shared_fixture()
        result = rent_v2.run_rent_time_v2_10d_benchmark(
            stream=fixture["stream"],
            ds_clean=fixture["ds_clean"],
            tape_clean=fixture["tape"],
            include_baselines=False,
            n_jobs=2,
            neural_epochs=2,
        )
        self.assertEqual(result["study"], "offer-rent-time-v2-10d")
        self.assertEqual(result["rent_time"]["arm_failures"], {})
        self.assertEqual(
            result["cutoff_epoch"],
            int(fixture["ds_clean"].bar_end_epoch[-1]) - 10 * 86_400,
        )
        self.assertFalse(result["include_baselines"])
        self.assertGreaterEqual(result["feature_count"], 55)
        bubble_pooled = next(iter(result["bubble_leaderboards"]))
        rows = result["bubble_leaderboards"][bubble_pooled]
        self.assertGreater(len(rows), 0)
        mae_values = [row["mae_bps"] for row in rows if row["mae_bps"] is not None]
        self.assertGreater(len(mae_values), 0)
        self.assertEqual(mae_values, sorted(mae_values), msg="bubble board not sorted")
        for row in rows:
            self.assertIn("rank", row)
            self.assertIn(row["model"], rent_v2.MODEL_LABELS_FA)
            if row["mae_bps"] is not None:
                self.assertTrue(math.isfinite(float(row["mae_bps"])))
        price_pooled = next(iter(result["price_leaderboards"]))
        price_rows = result["price_leaderboards"][price_pooled]
        price_mae = [
            row["mae_toman"] for row in price_rows if row["mae_toman"] is not None
        ]
        self.assertGreater(len(price_mae), 0)
        self.assertEqual(price_mae, sorted(price_mae), msg="price board not sorted")
        gate = result["promotion_gate"]
        self.assertIn(
            gate["verdict"],
            ("PASS_PROMOTE_CANDIDATE", "RESEARCH_COMPLEMENTARY_ONLY", "HOLD"),
        )
        for flag in (
            "single_mode_bubble_positive",
            "combined_price_beats_bubble_v2_ta",
            "fast_cpu_runtime",
        ):
            self.assertIn(flag, gate)
        for horizon in result["horizons"]:
            block = result["chart_series"]["bubble"][horizon]
            self.assertGreater(len(block["actual"]), 0)
            for model in rent_v2.RENT_TIME_MODELS:
                self.assertIn(model, block["models"])
        for horizon in result["price_horizons"]:
            block = result["chart_series"]["price"][horizon]
            for model in rent_v2.RENT_TIME_MODELS:
                self.assertIn(model, block["models"])

        out_dir = Path(tempfile.mkdtemp(prefix="rent-time-v2-out-"))
        self.addCleanup(shutil.rmtree, out_dir, True)
        written = chart.write_offer_rent_time_v2_outputs(out_dir, result)
        for name in ("chart", "report", "results", "predictions"):
            self.assertTrue(written[name].exists(), msg=name)
        html = written["chart"].read_text(encoding="utf-8")
        for marker in (
            'id="v2-series-pills"',
            'data-model="rent_time_consensus_v2"',
            'data-fade="hide"',
            'data-fade="ghost"',
            'id="v2-chart"',
            'id="v2-data"',
            "function drawSeries",
            "fadedModels",
            'id="v2-promotion-gate"',
        ):
            self.assertIn(marker, html, msg=marker)
        for preset in chart.PRESETS:
            self.assertIn(f'data-preset="{preset}"', html, msg=preset)
        blocks = chart.extract_script_blocks(html)
        self.assertTrue(blocks)
        ok, message = chart.validate_embedded_scripts(html)
        self.assertTrue(ok, msg=message)
        payload_text = html.split('id="v2-data" type="application/json">', 1)[1]
        payload = json.loads(payload_text.split("</script>", 1)[0])
        self.assertEqual(payload["study"], "offer-rent-time-v2-10d")
        self.assertIn("chart_series", payload)
        self.assertIn("promotion_gate", payload)
        report = written["report"].read_text(encoding="utf-8")
        self.assertIn("دروازهٔ ارتقا", report)
        summary = json.loads(written["results"].read_text(encoding="utf-8"))
        self.assertEqual(summary["cutoff_epoch"], result["cutoff_epoch"])

        import polars as pl

        frame = pl.read_parquet(written["predictions"])
        self.assertGreater(frame.height, 0)
        for column in chart.PREDICTION_COLUMNS_V2:
            self.assertIn(column, frame.columns)

    def test_dataset_snapshot_is_finite_and_covers_the_sequence_contract(self) -> None:
        fixture = shared_fixture()
        dataset = rent_v2.build_rent_time_v2_dataset(
            stream=fixture["stream"], ds_clean=fixture["ds_clean"], seq_len=16
        )
        self.assertGreater(dataset.n_bars, 8)
        self.assertTrue(bool(np.isfinite(dataset.X).all()), msg="non-finite snapshot")
        self.assertEqual(dataset.sequences["cont"].shape[1], 16)
        self.assertTrue(
            bool(dataset.sequences["valid"].any()),
            msg="no bar carries an offer window",
        )


if __name__ == "__main__":
    unittest.main()
