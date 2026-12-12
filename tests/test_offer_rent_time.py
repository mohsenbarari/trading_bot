"""Unit tests for the offer-by-offer coded-rent + Tehran-time 10-day study.

Run with the isolated lab interpreter::

    /srv/trading-bot/market-data/bubble-lab-venv/bin/python \\
        -m unittest tests/test_offer_rent_time.py -v
"""

from __future__ import annotations

import ast
from dataclasses import replace
from datetime import datetime
import json
import math
from pathlib import Path
import shutil
import tempfile
import unittest
from zoneinfo import ZoneInfo

import numpy as np

from core.market_intelligence import offer_rent_time_chart as chart
from core.market_intelligence import offer_rent_time_models as models
from core.market_intelligence import offer_rent_time_stream as stream_mod

TEHRAN = ZoneInfo("Asia/Tehran")
PROJECT_ROOT = Path(__file__).resolve().parents[1]
NEW_MODULES = (
    PROJECT_ROOT / "core/market_intelligence/offer_rent_time_stream.py",
    PROJECT_ROOT / "core/market_intelligence/offer_rent_time_models.py",
    PROJECT_ROOT / "core/market_intelligence/offer_rent_time_chart.py",
    PROJECT_ROOT / "scripts/run_offer_rent_time_10d.py",
)
# The forbidden market-wide constant: identical for every offer, zero signal.
FORBIDDEN_COLUMN = "lifetime_seconds"
DAYS = 16
MINUTES_PER_DAY = 300
OFFERS_PER_MINUTE = 2
CODED_SUFFIX = 77_000


def _tehran_epoch(year: int, month: int, day: int, hour: int, minute: int) -> int:
    return int(datetime(year, month, day, hour, minute, tzinfo=TEHRAN).timestamp())


HOUR_BIAS = {
    9: -40.0, 10: -25.0, 11: -10.0, 12: 5.0, 13: 18.0,
    14: 30.0, 15: 22.0, 16: 6.0, 17: -18.0, 18: -30.0,
}
WEEKDAY_BIAS = {0: 12.0, 1: 8.0, 2: -6.0, 3: -14.0, 4: 4.0, 5: -22.0, 6: 0.0}
FORMS = (
    ("PAPER_NORMAL", "TOMORROW"),
    ("PHYSICAL", "TOMORROW"),
    ("PAPER_NORMAL", "TODAY"),
    ("PAPER_SWIM", "TOMORROW"),
    ("PAPER_REVERSE", "TOMORROW"),
)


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
    market_wide_constant: list[int] = []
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
                # Repeated lot=3 streaks: four consecutive lot-3 offers.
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
                    # Injected coded-rent fingerprint: price % 100_000 == 77_000.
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
                burst = form[0] == "PAPER_SWIM" and (serial // 4) % 11 == 0
                conditional.append(bool(burst))
                quality.append("REJECTED" if serial % 313 == 0 else "ELIGIBLE")
                market_wide_constant.append(120)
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
            FORBIDDEN_COLUMN: pa.array(market_wide_constant, pa.int64()),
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
    """One synthetic stream + dataset shared by the whole test module."""

    if _SHARED:
        return _SHARED
    tmpdir = Path(tempfile.mkdtemp(prefix="offer-rent-time-"))
    offers_path, quotes_path = _write_fixture(tmpdir)
    stream, dataset = stream_mod.load_and_build_dataset(
        offers_path, quotes_path, seq_len=48
    )
    _SHARED.update(
        {
            "tmpdir": tmpdir,
            "offers_path": offers_path,
            "quotes_path": quotes_path,
            "stream": stream,
            "dataset": dataset,
        }
    )
    return _SHARED


def tearDownModule() -> None:
    tmpdir = _SHARED.get("tmpdir")
    if tmpdir is not None:
        shutil.rmtree(tmpdir, ignore_errors=True)
        _SHARED.clear()


class ForbiddenConstantTests(unittest.TestCase):
    """The market-wide constant must never appear in features, tokens or prompts."""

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

    def test_features_tokens_and_prompts_are_free_of_the_constant(self) -> None:
        dataset = shared_fixture()["dataset"]
        self.assertFalse(
            any(FORBIDDEN_COLUMN in name for name in dataset.feature_names)
        )
        cutoff = int(dataset.grid_epoch[-1]) - stream_mod.DEFAULT_CUTOFF_DAYS * 86_400
        mining = stream_mod.fit_rent_time_mining(dataset, cutoff_epoch=cutoff)
        _matrix, names = stream_mod.apply_rent_time_mining(dataset, mining)
        self.assertFalse(any(FORBIDDEN_COLUMN in name for name in names))
        self.assertFalse(
            any(FORBIDDEN_COLUMN in name for name in stream_mod.SEQ_ID_NAMES)
        )
        row = int(np.flatnonzero(dataset.eval_mask(cutoff))[0])
        prompt = stream_mod.format_offer_sequence_prompt(dataset, row, mining)
        self.assertNotIn(FORBIDDEN_COLUMN, prompt)
        self.assertIn("offer-rent-tehran", prompt)
        window = stream_mod.sequence_arrays(dataset, [row])
        self.assertNotIn(FORBIDDEN_COLUMN, " ".join(window["ids"].keys()))


class OfferStreamTests(unittest.TestCase):
    """Raw-offer preservation, clean spot labels and strict causality."""

    def setUp(self) -> None:
        fixture = shared_fixture()
        self.stream = fixture["stream"]
        self.dataset = fixture["dataset"]

    def test_conditional_and_non_spot_offers_stay_visible(self) -> None:
        stream = self.stream
        self.assertGreater(int(np.count_nonzero(stream.is_conditional)), 0)
        self.assertFalse(bool(np.any(stream.is_spot & stream.is_conditional)))
        for code in (1, 2, 3, 4):
            self.assertGreater(
                int(np.count_nonzero(stream.submarket_code == code)), 0
            )
        self.assertGreater(stream.meta["rejected_rows"], 0)
        self.assertEqual(
            stream.meta["rows_after_quality_filter"],
            stream.meta["rows_in_parquet"] - stream.meta["rejected_rows"],
        )
        burst = np.asarray(stream.features["dup_1s"], dtype=np.float64)
        self.assertEqual(burst.size, len(stream))
        shares = self.dataset.X[
            :, self.dataset.feature_names.index("conditional_share_300s")
        ]
        self.assertGreater(float(np.max(shares)), 0.0)

    def test_labels_come_only_from_eligible_spot_offers(self) -> None:
        stream = self.stream
        spot_times = set(np.rint(stream.spot_times).astype(np.int64).tolist())
        self.assertTrue(spot_times)
        for key in self.dataset.horizons:
            target_epoch = np.asarray(
                self.dataset.targets[key]["target_epoch"], dtype=np.int64
            )
            resolved = target_epoch[target_epoch > 0]
            self.assertGreater(resolved.size, 0)
            self.assertTrue(
                all(int(value) in spot_times for value in resolved[:200].tolist())
            )
        spot_mask = stream.spot_mask
        forms = set(np.asarray(stream.trade_form[spot_mask], dtype=object).tolist())
        settlements = set(
            np.asarray(stream.settlement[spot_mask], dtype=object).tolist()
        )
        self.assertEqual(forms, {"PAPER_NORMAL"})
        self.assertEqual(settlements, {"TOMORROW"})

    def test_features_and_sequences_ignore_future_offers(self) -> None:
        dataset = self.dataset
        stream = self.stream
        probe_row = int(dataset.n_rows // 2)
        probe_epoch = float(dataset.grid_epoch[probe_row])
        future = np.asarray(stream.occurred_epoch, dtype=np.float64) > probe_epoch
        self.assertGreater(int(np.count_nonzero(future)), 0)
        base_features = dict(stream.features)
        mutated_mods = {}
        for name, modulus in stream_mod.RENT_MODS:
            values = np.asarray(stream.rent_mods[name], dtype=np.int64)
            mutated_mods[name] = np.where(future, (values + 4_321) % int(modulus), values)

        mutated = replace(
            stream,
            clean_price_toman=np.where(
                future,
                np.asarray(stream.clean_price_toman, dtype=np.float64) * 1.83 + 11_000.0,
                np.asarray(stream.clean_price_toman, dtype=np.float64),
            ),
            quantity=np.where(
                future,
                np.asarray(stream.quantity, dtype=np.float64) * 9.0 + 2.0,
                np.asarray(stream.quantity, dtype=np.float64),
            ),
            side_sign=np.where(
                future,
                -np.asarray(stream.side_sign, dtype=np.int64),
                np.asarray(stream.side_sign, dtype=np.int64),
            ),
            submarket_code=np.where(
                future,
                (np.asarray(stream.submarket_code, dtype=np.int64) + 3) % 6,
                np.asarray(stream.submarket_code, dtype=np.int64),
            ).astype(np.int8),
            is_conditional=np.where(
                future, True, np.asarray(stream.is_conditional, dtype=bool)
            ),
            offer_bubble_bps=np.where(
                future,
                np.asarray(stream.offer_bubble_bps, dtype=np.float64) + 240.0,
                np.asarray(stream.offer_bubble_bps, dtype=np.float64),
            ),
            parity_toman=np.where(
                future,
                np.asarray(stream.parity_toman, dtype=np.float64) * 1.07,
                np.asarray(stream.parity_toman, dtype=np.float64),
            ),
            rent_mods=mutated_mods,
        )
        mutated.features = stream_mod.build_offer_state_features(mutated)
        self.assertNotEqual(
            float(np.nansum(np.asarray(mutated.clean_price_toman, np.float64))),
            float(np.nansum(np.asarray(stream.clean_price_toman, np.float64))),
        )
        rebuilt = stream_mod.build_offer_rent_time_dataset(mutated, seq_len=48)
        causal_rows = np.flatnonzero(
            np.asarray(dataset.grid_epoch, dtype=np.int64) <= probe_epoch
        )
        self.assertGreater(int(causal_rows.size), 0)
        np.testing.assert_allclose(
            dataset.X[causal_rows],
            rebuilt.X[causal_rows],
            rtol=1e-6,
            atol=1e-6,
            err_msg="future offers leaked into the minute snapshot features",
        )
        np.testing.assert_array_equal(
            dataset.seq_index[causal_rows], rebuilt.seq_index[causal_rows]
        )
        window_base = stream_mod.sequence_arrays(dataset, causal_rows)
        window_new = stream_mod.sequence_arrays(rebuilt, causal_rows)
        for name in ("cont", "valid"):
            np.testing.assert_allclose(
                np.asarray(window_base[name], dtype=np.float64),
                np.asarray(window_new[name], dtype=np.float64),
                rtol=1e-6,
                atol=1e-6,
                err_msg=f"future offers leaked into sequence channel {name}",
            )
        for name, values in window_base["ids"].items():
            np.testing.assert_array_equal(
                values,
                window_new["ids"][name],
                err_msg=f"future offers leaked into sequence id {name}",
            )
        for name, values in base_features.items():
            np.testing.assert_allclose(
                np.asarray(values, dtype=np.float64)[~future],
                np.asarray(mutated.features[name], dtype=np.float64)[~future],
                rtol=0.0,
                atol=0.0,
            )

    def test_mining_is_frozen_against_post_cutoff_offers(self) -> None:
        dataset = self.dataset
        stream = self.stream
        cutoff = int(dataset.grid_epoch[-1]) - stream_mod.DEFAULT_CUTOFF_DAYS * 86_400
        base = stream_mod.fit_rent_time_mining(dataset, cutoff_epoch=cutoff)
        future = np.asarray(stream.occurred_epoch, dtype=np.float64) > float(cutoff)
        self.assertGreater(int(np.count_nonzero(future)), 0)
        mutated_mods = {}
        for name, modulus in stream_mod.RENT_MODS:
            values = np.asarray(stream.rent_mods[name], dtype=np.int64)
            mutated_mods[name] = np.where(future, (values + 999) % int(modulus), values)
        mutated = replace(
            stream,
            rent_mods=mutated_mods,
            clean_price_toman=np.where(
                future,
                np.asarray(stream.clean_price_toman, dtype=np.float64) * 1.4,
                np.asarray(stream.clean_price_toman, dtype=np.float64),
            ),
        )
        mutated.features = stream_mod.build_offer_state_features(mutated)
        rebuilt = stream_mod.build_offer_rent_time_dataset(mutated, seq_len=48)
        after = stream_mod.fit_rent_time_mining(rebuilt, cutoff_epoch=cutoff)
        self.assertEqual(base.train_rows, after.train_rows)
        self.assertEqual(base.top_signatures, after.top_signatures)
        self.assertEqual(base.priors, after.priors)


class NeuralMaskTests(unittest.TestCase):
    """The causal attention mask must never produce ``NaN`` on padded prefixes."""

    def test_attention_mask_is_nan_free_for_short_prefixes(self) -> None:
        try:
            import torch
        except ImportError:  # pragma: no cover - defensive
            self.skipTest("torch is not installed")
        torch.manual_seed(0)
        net = models.OfferRentTimeNet(
            num_horizons=3, snapshot_dim=4, d_model=16, nhead=2, num_layers=1
        )
        batch, length = 4, 16
        cont = torch.zeros(batch, length, stream_mod.SEQ_CONT_CHANNELS)
        valid = torch.zeros(batch, length, dtype=torch.bool)
        valid[0, -1] = True  # a single known offer
        valid[1, -2:] = True  # two known offers
        valid[2, -4:-1] = True  # three known offers
        ids = {
            "submarket": torch.full((batch, length), stream_mod.PAD_SUBMARKET_ID),
            "side": torch.full((batch, length), stream_mod.PAD_SIDE_ID),
            "quantity": torch.full((batch, length), stream_mod.PAD_QTY_ID),
            "conditional": torch.full((batch, length), stream_mod.PAD_COND_ID),
            "coded_ending": torch.full((batch, length), stream_mod.PAD_ENDING_ID),
            "time_gap": torch.full((batch, length), stream_mod.PAD_GAP_ID),
        }
        ids["submarket"][0, -1] = 1
        ids["side"][1, -1] = 1
        ids["quantity"][2, -1] = 3
        time_ids = {
            "hour": torch.tensor([9, 10, 11, 12], dtype=torch.long),
            "weekday": torch.zeros(batch, dtype=torch.long),
            "jalali_day": torch.full((batch,), 5, dtype=torch.long),
        }
        snapshot = torch.randn(batch, 4)
        output = net(cont, ids, valid, time_ids, snapshot)
        self.assertEqual(tuple(output.shape), (batch, 3))
        self.assertTrue(bool(torch.isfinite(output).all()), msg="NaN in network output")
        output.sum().backward()
        for name, parameter in net.named_parameters():
            if parameter.grad is None:
                continue
            self.assertTrue(
                bool(torch.isfinite(parameter.grad).all()),
                msg=f"NaN gradient in {name}",
            )

    def test_first_grid_rows_predict_finite(self) -> None:
        dataset = shared_fixture()["dataset"]
        if models.torch is None:  # pragma: no cover - defensive
            self.skipTest("torch is not installed")
        cutoff = int(dataset.grid_epoch[-1]) - stream_mod.DEFAULT_CUTOFF_DAYS * 86_400
        mining = stream_mod.fit_rent_time_mining(dataset, cutoff_epoch=cutoff)
        matrix, _names = stream_mod.apply_rent_time_mining(dataset, mining)
        targets = {
            key: np.asarray(dataset.targets[key]["delta_bps"], dtype=np.float64)
            for key in dataset.horizons
        }
        train_rows = np.flatnonzero(dataset.train_mask(cutoff))[:300]
        self.assertGreater(int(train_rows.size), 20)
        model = models.RentTimeNeuralModel(
            epochs=1, d_model=16, num_layers=1, nhead=2, threads=1, seed=0
        )
        model.fit(dataset, matrix, targets, train_rows, None, threads=1, seed=0)
        probe = np.arange(0, 4, dtype=np.int64)
        prediction = model.predict(dataset, matrix, probe)
        self.assertEqual(prediction.shape, (4, len(dataset.horizons)))
        self.assertTrue(bool(np.isfinite(prediction).all()))


class ThreeArmEndToEndTests(unittest.TestCase):
    """The full three-arm study plus the offline dashboard artefacts."""

    def test_three_arms_mock_chart_and_outputs(self) -> None:
        dataset = shared_fixture()["dataset"]
        result = models.fit_parallel_three_arms(
            dataset,
            llm_backend="mock",
            n_jobs=3,
            neural_epochs=2,
            max_llm_epochs=1,
            max_llm_train_samples=150,
        )
        self.assertEqual(result["arm_failures"], {})
        self.assertEqual(
            result["cutoff_epoch"],
            int(dataset.grid_epoch[-1]) - stream_mod.DEFAULT_CUTOFF_DAYS * 86_400,
        )
        self.assertEqual(result["embargo_seconds"], stream_mod.DEFAULT_EMBARGO_SECONDS)
        for horizon in result["horizons"]:
            for arm in chart.MODEL_ARMS:
                block = result["metrics"][horizon][arm]
                self.assertIsNotNone(block["mae_bps"], msg=f"{horizon}/{arm} mae")
                self.assertTrue(math.isfinite(float(block["mae_bps"])))
                self.assertTrue(math.isfinite(float(block["mae_toman"])))
                self.assertGreater(int(block["n"]), 0)
            points = result["series"][horizon]["points"]
            self.assertGreater(len(points), 0)
            for point in points:
                for value in point[6:14]:
                    self.assertTrue(math.isfinite(float(value)), msg=str(point))
        for row in result["consensus_weights"].values():
            self.assertAlmostEqual(sum(row), 1.0, places=6)
            self.assertTrue(all(value >= 0.0 for value in row))

        mining = stream_mod.fit_rent_time_mining(
            dataset, cutoff_epoch=int(result["cutoff_epoch"])
        )
        prompt = stream_mod.format_offer_sequence_prompt(dataset, 0, mining)
        _ids, length = models._hash_token_ids(prompt, max_len=models.MAX_PROMPT_TOKENS)
        self.assertLessEqual(length, models.MAX_PROMPT_TOKENS)

        out_dir = Path(tempfile.mkdtemp(prefix="offer-rent-out-"))
        self.addCleanup(shutil.rmtree, out_dir, True)
        written = chart.write_offer_rent_time_outputs(out_dir, result)
        for name in ("chart", "report", "results", "predictions"):
            self.assertTrue(written[name].exists(), msg=name)
        html = written["chart"].read_text(encoding="utf-8")
        for marker in (
            'id="main-chart"',
            'data-horizon="H60"',
            'data-mode="price"',
            'data-arm="Consensus"',
            'id="rent-time-data"',
            "function drawSeries",
            "function updateTooltip",
            "function drawCrosshair",
        ):
            self.assertIn(marker, html)
        blocks = chart.extract_script_blocks(html)
        self.assertTrue(blocks)
        ok, message = chart.validate_embedded_scripts(html)
        self.assertTrue(ok, msg=message)
        payload_text = html.split('id="rent-time-data" type="application/json">', 1)[1]
        payload = json.loads(payload_text.split("</script>", 1)[0])
        self.assertEqual(payload["study"], "offer-rent-time-10d")
        self.assertIn("H60", payload["series"])
        report = written["report"].read_text(encoding="utf-8")
        self.assertIn("اثر انگشت", report)
        summary = json.loads(written["results"].read_text(encoding="utf-8"))
        self.assertEqual(summary["cutoff_epoch"], result["cutoff_epoch"])

        import polars as pl

        frame = pl.read_parquet(written["predictions"])
        self.assertGreater(frame.height, 0)
        for column in chart.PREDICTION_COLUMNS:
            self.assertIn(column, frame.columns)


PARITY_BASE_EPOCH = _tehran_epoch(2026, 5, 6, 10, 0)
LATE_XAU = 3_730.16
LIVE_HERAT_TOMORROW = 285_200.0
STALE_HERAT_TODAY = 289_500.0
STALE_HERAT_UNSPECIFIED = 292_000.0


def _write_parity_fixture(
    tmpdir: Path, *, include_tomorrow: bool = True
) -> tuple[Path, Path]:
    """Offers next to a live ``HERAT_TOMORROW`` and stale higher Herat marks."""

    import pyarrow as pa
    import pyarrow.parquet as pq

    base = PARITY_BASE_EPOCH
    occurred = [float(base + offset) for offset in (60, 120, 240, 360, 420)]
    quote_rows = [
        (base - 60, "XAUUSD", LATE_XAU),
        (base - 2 * 86_400, "HERAT_TODAY", STALE_HERAT_TODAY),
        (base - 2 * 86_400 + 30, "HERAT_UNSPECIFIED", STALE_HERAT_UNSPECIFIED),
    ]
    if include_tomorrow:
        quote_rows.append((base - 45, "HERAT_TOMORROW", LIVE_HERAT_TOMORROW))
    quote_rows.sort(key=lambda row: row[0])
    offers = pa.table(
        {
            "occurred_epoch": pa.array(occurred, pa.float64()),
            "available_epoch": pa.array([moment + 2.0 for moment in occurred], pa.float64()),
            "persisted_epoch": pa.array([moment + 3.0 for moment in occurred], pa.float64()),
            "source_sequence": pa.array(list(range(1, len(occurred) + 1)), pa.int64()),
            "trade_form": pa.array(["PAPER_NORMAL"] * len(occurred), pa.string()),
            "settlement": pa.array(["TOMORROW"] * len(occurred), pa.string()),
            "side": pa.array(["BUY", "SELL", "BUY", "SELL", "BUY"], pa.string()),
            "raw_price_toman": pa.array(
                [120_000_000.0, 120_100_000.0, 120_050_000.0, 120_200_000.0, 120_150_000.0],
                pa.float64(),
            ),
            "quantity": pa.array([1.0] * len(occurred), pa.float64()),
            "is_ml_spot_eligible": pa.array([True] * len(occurred), pa.bool_()),
            "is_conditional": pa.array([False] * len(occurred), pa.bool_()),
            "quality_state": pa.array(["ELIGIBLE"] * len(occurred), pa.string()),
        }
    )
    quotes = pa.table(
        {
            "occurred_epoch": pa.array([float(row[0]) for row in quote_rows], pa.float64()),
            "available_epoch": pa.array(
                [float(row[0]) + 2.0 for row in quote_rows], pa.float64()
            ),
            "persisted_epoch": pa.array(
                [float(row[0]) + 3.0 for row in quote_rows], pa.float64()
            ),
            "series": pa.array([row[1] for row in quote_rows], pa.string()),
            "price": pa.array([row[2] for row in quote_rows], pa.float64()),
        }
    )
    offers_path = tmpdir / "parity-offers.parquet"
    quotes_path = tmpdir / "parity-quotes.parquet"
    pq.write_table(offers, offers_path)
    pq.write_table(quotes, quotes_path)
    return offers_path, quotes_path


class OfferRentParityPolicyTests(unittest.TestCase):
    """The offer-rent parity joins the live ``HERAT_TOMORROW`` mark only."""

    def _stream(self, *, include_tomorrow: bool = True):
        tmpdir = Path(tempfile.mkdtemp(prefix="offer-rent-parity-"))
        self.addCleanup(shutil.rmtree, tmpdir, ignore_errors=True)
        offers_path, quotes_path = _write_parity_fixture(
            tmpdir, include_tomorrow=include_tomorrow
        )
        return stream_mod.load_offer_stream(offers_path, quotes_path)

    def test_stream_parity_uses_only_the_live_herat_tomorrow_mark(self) -> None:
        stream = self._stream()
        expected = stream_mod.parity_price_toman(LATE_XAU, LIVE_HERAT_TOMORROW)
        self.assertNotEqual(
            expected, stream_mod.parity_price_toman(LATE_XAU, STALE_HERAT_TODAY)
        )
        np.testing.assert_allclose(stream.parity_toman, expected)

    def test_stream_parity_is_zero_without_herat_tomorrow(self) -> None:
        stream = self._stream(include_tomorrow=False)
        np.testing.assert_array_equal(stream.parity_toman, 0.0)
        self.assertTrue(np.isnan(stream.offer_bubble_bps).all())


if __name__ == "__main__":
    unittest.main()
