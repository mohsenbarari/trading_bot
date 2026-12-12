"""Unit tests for the offline bubble pattern lab (Phase 1, Steps 1 & 2).

Run with the isolated lab interpreter::

    /srv/trading-bot/market-data/bubble-lab-venv/bin/python \
        -m unittest tests/test_bubble_pattern_lab.py -v
"""

from __future__ import annotations

from datetime import datetime, timedelta
import json
import math
from pathlib import Path
import shutil
import tempfile
import unittest
from zoneinfo import ZoneInfo

import numpy as np

from core.market_intelligence import bubble_lab_calendar as cal
from core.market_intelligence import bubble_lab_models as lab_models
from core.market_intelligence import bubble_lab_patterns as lab_patterns
from core.market_intelligence import bubble_lab_tape as tape_mod
from core.market_intelligence.bubble_lab_tape import (
    DESPIKE_CLEAN,
    FLAG_CROSSED,
    FLAG_HIGH8090_SELL,
    FLAG_JUMP_UP,
    FLAG_MID3060_BUY,
    FLAG_ODD_DIGIT,
    FLAG_RARE5K,
    DESPIKE_CORRECTED,
    DESPIKE_QUARANTINED,
    EventTape,
    annotate_offer_events,
    asof_quote,
    build_lab_bar_dataset,
    build_unified_event_tape,
    causal_despike_offers,
    MICRO_TOKEN_DEFS,
)

TEHRAN = ZoneInfo("Asia/Tehran")


def tehran_epoch(year: int, month: int, day: int, hour: int, minute: int) -> int:
    return int(datetime(year, month, day, hour, minute, tzinfo=TEHRAN).timestamp())


def synthetic_parquet(tmpdir: Path) -> tuple[Path, Path]:
    """Deterministic two-session offer + quote export used by the tape tests."""

    import pyarrow as pa
    import pyarrow.parquet as pq

    rng = np.random.default_rng(7)
    day = tehran_epoch(2026, 5, 6, 0, 0)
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
    quotes_occurred: list[float] = []
    quotes_available: list[float] = []
    quotes_persisted: list[float] = []
    series: list[str] = []
    quote_price: list[float] = []
    submarkets = [
        ("PAPER_NORMAL", "TOMORROW"),
        ("PHYSICAL", "TOMORROW"),
        ("PAPER_NORMAL", "TODAY"),
        ("PAPER_SWIM", "TOMORROW"),
        ("PAPER_REVERSE", "TOMORROW"),
    ]
    serial = 0
    for session in range(2):
        session_start = day + session * 86_400 + 9 * 3_600
        for bar in range(0, 120):
            base_epoch = session_start + bar * 300 + 60
            for index in range(6):
                moment = base_epoch + index * 7
                serial += 1
                form, settle = submarkets[index % len(submarkets)]
                drift = 60_000.0 * math.sin((session * 120 + bar) / 40.0)
                mid = 112_000_000.0 + drift
                is_buy = index % 2 == 1
                occurred.append(float(moment))
                available.append(float(moment + 2))
                persisted.append(float(moment + 3))
                sequence.append(serial)
                trade_form.append(form)
                settlement.append(settle)
                side.append("BUY" if is_buy else "SELL")
                price.append(mid + (5_000.0 if is_buy else -5_000.0) + index * 1_000.0)
                quantity.append(1.0 + index)
                eligible.append(form == "PAPER_NORMAL" and settle == "TOMORROW")
                conditional.append(index == 5 and form == "PAPER_SWIM")
                quality.append("REJECTED" if serial % 211 == 0 else "ELIGIBLE")
        for minute in range(0, 130):
            moment = session_start + minute * 300
            serial += 1
            for name, value in (
                ("XAUUSD", 3_800.0 + 2.0 * math.sin(minute / 20.0)),
                ("PAXG", 3_805.0 + 2.0 * math.sin(minute / 20.0)),
                ("HERAT_TOMORROW", 290_000.0 + 900.0 * math.sin(minute / 30.0)),
                ("HERAT_TODAY", 288_000.0 + 800.0 * math.sin(minute / 25.0)),
                ("USDT_TOMAN", 302_000.0 + 500.0 * math.sin(minute / 15.0)),
                ("GOLD_UNION", 112_200_000.0 + 40_000.0 * math.sin(minute / 12.0)),
                ("GOLD_AGGREGATE", 112_100_000.0 + 30_000.0 * math.sin(minute / 11.0)),
            ):
                quotes_occurred.append(float(moment))
                quotes_available.append(float(moment + 4))
                quotes_persisted.append(float(moment + 5))
                series.append(name)
                quote_price.append(value)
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
            "occurred_epoch": pa.array(quotes_occurred, pa.float64()),
            "available_epoch": pa.array(quotes_available, pa.float64()),
            "persisted_epoch": pa.array(quotes_persisted, pa.float64()),
            "series": pa.array(series, pa.string()),
            "price": pa.array(quote_price, pa.float64()),
        }
    )
    offers_path = tmpdir / "offers.parquet"
    quotes_path = tmpdir / "quotes.parquet"
    pq.write_table(offers, offers_path)
    pq.write_table(quotes, quotes_path)
    return offers_path, quotes_path

LATE_XAU = 3_730.16
LIVE_HERAT_TOMORROW = 285_200.0
EARLIER_HERAT_TOMORROW = 284_000.0
STALE_HERAT_TODAY = 289_500.0
STALE_HERAT_UNSPECIFIED = 292_000.0
PARITY_BASE_EPOCH = tehran_epoch(2026, 5, 6, 10, 0)


def parity_parquet(
    tmpdir: Path, *, include_tomorrow: bool = True
) -> tuple[Path, Path]:
    """Two 5m bars whose only live dollar leg is ``HERAT_TOMORROW``.

    The higher ``HERAT_TODAY`` (289,500) and ``HERAT_UNSPECIFIED`` (292,000)
    marks are two days old, so the legacy ``max(HERAT_TODAY, HERAT_TOMORROW)``
    rule would have selected them and inflated the parity by ~1.7M Toman.
    """

    import pyarrow as pa
    import pyarrow.parquet as pq

    base = PARITY_BASE_EPOCH
    occurred = [float(base + offset) for offset in (60, 120, 240, 360, 420)]
    sides = ["BUY", "SELL", "BUY", "SELL", "BUY"]
    prices = [
        120_000_000.0, 120_100_000.0, 120_050_000.0, 120_200_000.0, 120_150_000.0,
    ]
    quote_rows = [
        (base - 1_800, "XAUUSD", LATE_XAU),
        (base - 2 * 86_400, "HERAT_TODAY", STALE_HERAT_TODAY),
        (base - 2 * 86_400 + 30, "HERAT_UNSPECIFIED", STALE_HERAT_UNSPECIFIED),
    ]
    if include_tomorrow:
        quote_rows.append((base - 1_200, "HERAT_TOMORROW", EARLIER_HERAT_TOMORROW))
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
            "side": pa.array(sides, pa.string()),
            "raw_price_toman": pa.array(prices, pa.float64()),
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



_SHARED: dict[str, object] = {}


def shared_fixture() -> dict[str, object]:
    """One synthetic tape/dataset/labels/discovery shared by the heavy suites."""

    if _SHARED:
        return _SHARED
    tmpdir = Path(tempfile.mkdtemp(prefix="bubble-lab-shared-"))
    offers_path, quotes_path = synthetic_parquet(tmpdir)
    tape = build_unified_event_tape(offers_path, quotes_path)
    dataset = build_lab_bar_dataset(tape, max_bars=220)
    labels = cal.label_trading_time_horizons(
        dataset.bar_end_epoch, dataset.bubble_bps
    )
    horizons = ("15m", "60m")
    folds = {
        horizon: cal.purged_expanding_walk_forward_folds(
            dataset.bar_end_epoch,
            labels[horizon].maturity_epoch,
            n_folds=2,
            embargo_seconds=1_800,
        )
        for horizon in horizons
    }
    result = lab_patterns.run_pattern_discovery_pipeline(
        dataset,
        tape,
        labels,
        horizons=list(horizons),
        n_folds=2,
        embargo_seconds=1_800,
        registry_path=tmpdir / "pattern_registry.sqlite3",
        min_support=8,
        min_weeks=1,
        stumpy_backend="numpy",
    )
    _SHARED.update(
        {
            "tmpdir": tmpdir,
            "tape": tape,
            "dataset": dataset,
            "labels": labels,
            "horizons": horizons,
            "folds": folds,
            "result": result,
        }
    )
    return _SHARED


def tearDownModule() -> None:
    tmpdir = _SHARED.get("tmpdir")
    if tmpdir is not None:
        shutil.rmtree(tmpdir, ignore_errors=True)
        _SHARED.clear()


def intrabar_probe(occurred, submarket, side, prices) -> dict[str, float]:
    """Expose the private intra-bar geometry with named fields for assertions."""

    from core.market_intelligence.bubble_lab_tape import (
        INTRABAR_FEATURE_NAMES,
        _intrabar_row,
    )

    row = _intrabar_row(
        np.asarray(occurred, dtype=np.float64),
        np.asarray(submarket, dtype=np.int8),
        np.asarray(side, dtype=np.int8),
        np.asarray(prices, dtype=np.float64),
        np.ones(len(occurred), dtype=np.float64),
        np.zeros(len(occurred), dtype=np.uint16),
        float(prices[-1]),
        0.0,
    )
    return dict(zip(INTRABAR_FEATURE_NAMES, row))


class TradingCalendarTests(unittest.TestCase):
    def test_session_bounds_are_inclusive_at_close(self) -> None:
        self.assertTrue(cal.is_in_active_session(tehran_epoch(2026, 5, 6, 9, 0)))
        self.assertFalse(cal.is_in_active_session(tehran_epoch(2026, 5, 6, 8, 59)))
        self.assertTrue(cal.is_in_active_session(tehran_epoch(2026, 5, 6, 22, 0)))
        self.assertFalse(cal.is_in_active_session(tehran_epoch(2026, 5, 6, 22, 1)))
        self.assertTrue(cal.is_bar_close_in_session(tehran_epoch(2026, 5, 6, 9, 5)))
        self.assertFalse(cal.is_bar_close_in_session(tehran_epoch(2026, 5, 6, 9, 0)))
        self.assertEqual(cal.TRADING_MINUTES_PER_DAY, 780)
        self.assertEqual(len(cal.LAB_HORIZONS), 9)

    def test_advance_trading_time_matches_reference_examples(self) -> None:
        cases = (
            ((11, 0), 45, (11, 45), False),
            ((21, 45), 15, (22, 0), False),
            ((21, 45), 30, (9, 15), True),
            ((20, 30), 180, (10, 30), True),
            ((8, 0), 30, (9, 30), True),
        )
        for (hour, minute), horizon, (target_hour, target_minute), overnight in cases:
            origin = tehran_epoch(2026, 5, 6, hour, minute)
            target, crosses = cal.advance_trading_time(origin, horizon)
            local = cal.local_time(target)
            self.assertEqual(
                (local.hour, local.minute),
                (target_hour, target_minute),
                msg=f"{hour}:{minute}+{horizon}m",
            )
            self.assertEqual(crosses, overnight)

    def test_horizon_labels_respect_the_trading_clock(self) -> None:
        start = tehran_epoch(2026, 5, 6, 9, 5)
        bars = np.arange(start, start + 156 * 300, 300, dtype=np.int64)
        bubble = np.linspace(-40.0, 40.0, bars.size)
        labels = cal.label_trading_time_horizons(bars, bubble)
        self.assertEqual(set(labels), set(cal.HORIZON_NAMES))
        short = labels["15m"]
        self.assertGreater(short.matched().mean(), 0.9)
        self.assertTrue(np.all(short.target_epoch[short.matched()] % 300 == 0))
        self.assertTrue(np.all(short.maturity_epoch[short.matched()] > 0))
        long = labels["300m"]
        self.assertGreater(long.crosses_overnight.mean(), 0.2)
        self.assertTrue(bool(long.crosses_overnight[-1]))
        self.assertTrue(
            np.all(np.isnan(labels["300m"].target_change_bps[~long.matched()]))
        )
        transitions = set(np.unique(short.transition_class).tolist())
        self.assertTrue(transitions <= set(cal.TRANSITION_STATES) | {cal.UNKNOWN_STATE})

    def test_purged_folds_separate_by_maturity_and_embargo(self) -> None:
        start = tehran_epoch(2026, 5, 6, 9, 5)
        bars = np.arange(start, start + 400 * 300, 300, dtype=np.int64)
        maturity = bars + 1_800
        embargo = 3_600
        folds = cal.purged_expanding_walk_forward_folds(
            bars, maturity, n_folds=3, embargo_seconds=embargo
        )
        self.assertGreaterEqual(len(folds), 2)
        for fold in folds:
            self.assertTrue(
                np.all(bars[fold.train_idx] <= fold.eval_start_epoch - embargo)
            )
            self.assertTrue(
                np.all(maturity[fold.train_idx] <= fold.eval_start_epoch - embargo)
            )
            self.assertLess(fold.train_end_epoch, fold.eval_start_epoch)
        self.assertLess(folds[0].eval_end_epoch, folds[-1].eval_start_epoch + 1)
        unmatched = np.full(bars.size, -1, dtype=np.int64)
        self.assertEqual(
            cal.purged_expanding_walk_forward_folds(bars, unmatched, n_folds=2), []
        )

    def test_nonoverlapping_indices_skip_overlapping_targets(self) -> None:
        bars = np.array([0, 300, 600, 900, 1200], dtype=np.int64)
        targets = np.array([600, 900, 1200, 1500, 1800], dtype=np.int64)
        selected = cal.nonoverlapping_indices(bars, targets, np.arange(5))
        self.assertEqual(selected.tolist(), [0, 2, 4])

    def test_gaussian_transition_probabilities_are_distributions(self) -> None:
        prob = cal.transition_probabilities_gaussian(
            np.array([20.0, -20.0, 2.0, 0.0]),
            np.array([1.0, -3.0, 12.0, 0.0]),
            np.array([6.0, 6.0, 6.0, 6.0]),
            12.0,
        )
        np.testing.assert_allclose(prob.sum(axis=1), 1.0, atol=1e-9)
        self.assertTrue(np.all(prob >= 0.0))
        near_row = prob[2]
        self.assertGreaterEqual(
            near_row[cal.TRANSITION_CODES["ENTER_POSITIVE"]],
            near_row[cal.TRANSITION_CODES["STABLE"]],
        )



class EventTapeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        fixture = shared_fixture()
        cls.tmpdir = Path(fixture["tmpdir"])
        cls.tape = fixture["tape"]
        cls.offers_path = cls.tmpdir / "offers.parquet"
        cls.quotes_path = cls.tmpdir / "quotes.parquet"
        cls.dataset = fixture["dataset"]

    def test_deterministic_ordering_for_same_second_bursts(self) -> None:
        occurred = self.tape.occurred_epoch
        sequence = self.tape.source_sequence
        self.assertTrue(np.all(np.diff(occurred) >= 0))
        self.assertGreater(np.unique(occurred).size, 100)
        self.assertTrue(np.all(np.diff(sequence) > 0))
        rebuilt = build_unified_event_tape(self.offers_path, self.quotes_path)
        np.testing.assert_array_equal(rebuilt.occurred_epoch, occurred)
        np.testing.assert_array_equal(rebuilt.source_sequence, sequence)
        np.testing.assert_array_equal(rebuilt.event_code, self.tape.event_code)
        np.testing.assert_array_equal(rebuilt.known_order, self.tape.known_order)

    def test_asof_quote_never_peeks_one_second_ahead(self) -> None:
        grid = (np.array([100.0, 200.0]), np.array([10.0, 20.0]))
        values, index = asof_quote(grid, np.array([99.0, 100.0, 199.0, 200.0, 201.0]))
        np.testing.assert_allclose(values, [np.nan, 10.0, 10.0, 20.0, 20.0])
        self.assertEqual(index.tolist(), [-1, 0, 0, 1, 1])
        for bar in self.dataset.bar_end_epoch.tolist():
            for name in ("XAUUSD", "HERAT_TOMORROW", "USDT_TOMAN"):
                price, occurred = self.tape.quote_at(name, bar)
                if math.isfinite(price):
                    self.assertLessEqual(
                        occurred, bar, msg=f"{name} quote {occurred} leaked into {bar}"
                    )
        for row in range(min(50, self.dataset.n_bars)):
            bar = int(self.dataset.bar_end_epoch[row])
            start, stop = self.dataset.bar_offer_slices[row]
            known = self.tape.known_effective[start:stop]
            self.assertTrue(np.all(known <= bar - 300))
            self.assertGreater(np.all(known > bar - 600), 0)
            window = self.tape.known_order[start:stop]
            self.assertTrue(
                np.all(self.tape.effective_known_epoch[window] <= bar - 300)
            )
            self.assertGreater(int(self.tape.is_ml_spot_eligible[window].sum()), 0)
            eligible_rows = window[self.tape.is_ml_spot_eligible[window]]
            self.assertTrue(np.all(np.isfinite(self.tape.clean_price_toman[eligible_rows])))

    def test_causal_despike_repairs_and_quarantines(self) -> None:
        base = 112_000_000.0
        occurred = np.array([0.0, 60.0, 120.0, 180.0, 240.0, 300.0, 360.0])
        submarket = np.zeros(occurred.size, dtype=np.int8)
        price = np.array(
            [base, base + 1_000, base - 1_000, base + 2_000, base, base + 1_000_000, base]
        )
        eligible = np.ones(occurred.size, dtype=bool)
        repaired, status = causal_despike_offers(occurred, submarket, price, eligible)
        self.assertEqual(status[:5].tolist(), [DESPIKE_CLEAN] * 5)
        self.assertEqual(int(status[5]), DESPIKE_CORRECTED)
        self.assertAlmostEqual(float(repaired[5]), base, delta=260_000)
        far = np.array([0.0, 60.0, 120.0, 180.0, 240.0, 300.0])
        far_price = np.array(
            [base, base + 1_000, base - 1_000, base + 2_000, base, base + 5_000_000]
        )
        _, far_status = causal_despike_offers(
            far, np.zeros(far.size, dtype=np.int8), far_price, np.ones(far.size, bool)
        )
        self.assertEqual(int(far_status[5]), DESPIKE_QUARANTINED)

    def test_intrabar_slope_and_flags_are_exact(self) -> None:
        occurred = np.array([0.0, 60.0, 120.0, 180.0])
        submarket = np.zeros(occurred.size, dtype=np.int8)
        side = np.array([1, -1, 1, -1], dtype=np.int8)
        prices = np.array([100_000_000.0, 110_000_000.0, 120_000_000.0, 130_000_000.0])
        dt_prev, flags, codes = annotate_offer_events(
            occurred,
            submarket,
            side,
            prices,
            np.ones(4, dtype=np.float64),
            np.ones(4, dtype=bool),
        )
        self.assertTrue(math.isnan(float(dt_prev[0])))
        np.testing.assert_allclose(dt_prev[1:], [60.0, 60.0, 60.0])
        self.assertEqual(codes[0], MICRO_TOKEN_DEFS.index("PN_TMR_BUY_L1"))
        self.assertEqual(codes[1], MICRO_TOKEN_DEFS.index("PN_TMR_SELL_L23"))
        self.assertEqual(int(flags[0]), 0)
        self.assertEqual(int(flags[1] & FLAG_JUMP_UP), FLAG_JUMP_UP)
        self.assertEqual(int(flags[2] & FLAG_CROSSED), FLAG_CROSSED)
        row = intrabar_probe(occurred, submarket, side, prices)
        self.assertGreater(row["intrabar_slope_bps"], 4_300.0)
        self.assertLess(row["intrabar_slope_bps"], 4_400.0)
        flat = intrabar_probe(occurred, submarket, side, np.full(4, 100_000_000.0))
        self.assertAlmostEqual(flat["intrabar_slope_bps"], 0.0, places=9)
        self.assertAlmostEqual(
            row["intrabar_range_bps"], math.log(1.3) * 10_000.0, places=4
        )
        # three strictly rising quotes -> (ups+1)/(downs+1) == 4
        self.assertAlmostEqual(row["intrabar_v_up_ratio"], 4.0, places=6)
        self.assertAlmostEqual(row["intrabar_v_dn_ratio"], 0.25, places=6)

        # Verify Toman digit flags (113,280,000 sell = 80k high digit + odd,
        # 113,230,000 buy = 30k mid digit + odd, 113,255,000 buy = rare 5k).
        _, dflags, _ = annotate_offer_events(
            np.array([0.0, 60.0, 120.0]),
            np.zeros(3, dtype=np.int8),
            np.array([-1, 1, 1], dtype=np.int8),
            np.array([113_280_000.0, 113_230_000.0, 113_255_000.0]),
            np.ones(3, dtype=np.float64),
            np.ones(3, dtype=bool),
        )
        self.assertTrue(bool(dflags[0] & FLAG_HIGH8090_SELL))
        self.assertTrue(bool(dflags[0] & FLAG_ODD_DIGIT))
        self.assertTrue(bool(dflags[1] & FLAG_MID3060_BUY))
        self.assertFalse(bool(dflags[1] & FLAG_RARE5K))
        self.assertTrue(bool(dflags[2] & FLAG_RARE5K))

    def test_bar_dataset_is_strictly_causal_and_finite(self) -> None:
        dataset = self.dataset
        self.assertGreater(dataset.n_bars, 100)
        self.assertTrue(np.all(np.isfinite(dataset.X)))
        self.assertEqual(dataset.X.dtype, np.float32)
        self.assertEqual(dataset.X.shape[1], len(dataset.feature_names))
        self.assertEqual(dataset.bar_seq_tensor.shape[1], 9)
        self.assertEqual(dataset.offer_seq_tensor.shape[1], 8)
        tail = dataset.tail(50)
        self.assertEqual(tail.n_bars, 50)
        np.testing.assert_allclose(tail.X, dataset.X[-50:])
        context = dataset.ttm_context_tensor(context_length=64)
        self.assertEqual(context.shape, (dataset.n_bars, 9, 64))
        volume = np.abs(dataset.offer_seq_tensor).sum(axis=(1, 2))
        self.assertGreater(float((volume > 0).mean()), 0.5)



class PatternRegistryTests(unittest.TestCase):
    HORIZONS = ("15m", "60m")

    @classmethod
    def setUpClass(cls) -> None:
        fixture = shared_fixture()
        cls.tmpdir = Path(fixture["tmpdir"])
        cls.tape = fixture["tape"]
        cls.dataset = fixture["dataset"]
        cls.labels = fixture["labels"]
        cls.registry_path = cls.tmpdir / "pattern_registry.sqlite3"
        cls.result = fixture["result"]

    def _fold_patterns(self, result, horizon: str, fold_index: int):
        return [
            pattern
            for pattern in result.patterns[horizon]
            if pattern.fold_index == fold_index
        ]

    def test_discovery_produces_all_families_and_features(self) -> None:
        families = {
            pattern.family
            for horizon in self.HORIZONS
            for pattern in self.result.patterns[horizon]
        }
        self.assertIn("atomic", families)
        self.assertTrue({"sequence", "motif"} & families)
        for horizon in self.HORIZONS:
            self.assertGreater(len(self.result.fold_features[horizon]), 0)
            for matrix in self.result.fold_features[horizon].values():
                self.assertEqual(matrix.shape, (self.dataset.n_bars, 7))
                self.assertTrue(np.all(np.isfinite(matrix)))
        self.assertTrue(self.result.validation_rows)
        self.assertTrue(self.result.live_states)
        states = {row["lifecycle_state"] for row in self.result.live_states}
        self.assertTrue(states <= set(lab_patterns.LIFECYCLE_STATES))


    def test_future_label_mutation_never_changes_train_patterns(self) -> None:
        horizon = "15m"
        folds = cal.purged_expanding_walk_forward_folds(
            self.dataset.bar_end_epoch,
            self.labels[horizon].maturity_epoch,
            n_folds=2,
            embargo_seconds=1_800,
        )
        fold = folds[0]
        target = np.array(self.labels[horizon].target_change_bps, dtype=np.float64)
        target[fold.eval_idx] = 999.0
        corrupt = dict(self.labels)
        corrupt[horizon] = cal.HorizonLabels(
            horizon=horizon,
            minutes=self.labels[horizon].minutes,
            tier=self.labels[horizon].tier,
            threshold_bps=self.labels[horizon].threshold_bps,
            target_change_bps=target,
            target_final_bps=self.labels[horizon].target_final_bps,
            target_epoch=self.labels[horizon].target_epoch,
            maturity_epoch=self.labels[horizon].maturity_epoch,
            crosses_overnight=self.labels[horizon].crosses_overnight,
            start_zone=self.labels[horizon].start_zone,
            transition_class=self.labels[horizon].transition_class,
        )
        mutated = lab_patterns.run_pattern_discovery_pipeline(
            self.dataset,
            self.tape,
            corrupt,
            horizons=[horizon],
            n_folds=2,
            embargo_seconds=1_800,
            registry_path=self.tmpdir / "mutated_registry.sqlite3",
            min_support=8,
            min_weeks=1,
            stumpy_backend="numpy",
        )
        baseline = {
            pattern.pattern_id: pattern
            for pattern in self._fold_patterns(self.result, horizon, fold.fold_index)
        }
        candidate = {
            pattern.pattern_id: pattern
            for pattern in self._fold_patterns(mutated, horizon, fold.fold_index)
        }
        self.assertEqual(set(baseline), set(candidate))
        for pattern_id, original in baseline.items():
            other = candidate[pattern_id]
            np.testing.assert_array_equal(original.mask, other.mask)
            self.assertEqual(original.train_support, other.train_support)
            self.assertAlmostEqual(original.train_t_stat, other.train_t_stat, places=9)
            self.assertAlmostEqual(
                original.shrunk_lift_bps, other.shrunk_lift_bps, places=9
            )
        np.testing.assert_allclose(
            self.result.fold_features[horizon][fold.fold_index],
            mutated.fold_features[horizon][fold.fold_index],
        )

    def test_future_offer_mutation_never_changes_train_features(self) -> None:
        folds = cal.purged_expanding_walk_forward_folds(
            self.dataset.bar_end_epoch,
            self.labels["15m"].maturity_epoch,
            n_folds=2,
            embargo_seconds=1_800,
        )
        fold = folds[0]
        cutoff = fold.train_end_epoch + 1_800
        corrupted = EventTape(
            occurred_epoch=self.tape.occurred_epoch.copy(),
            effective_known_epoch=self.tape.effective_known_epoch.copy(),
            source_sequence=self.tape.source_sequence.copy(),
            submarket_code=self.tape.submarket_code.copy(),
            side_sign=self.tape.side_sign.copy(),
            clean_price_toman=self.tape.clean_price_toman.copy(),
            quantity=self.tape.quantity.copy(),
            is_ml_spot_eligible=self.tape.is_ml_spot_eligible.copy(),
            is_paper_normal_tomorrow=self.tape.is_paper_normal_tomorrow.copy(),
            event_code=self.tape.event_code.copy(),
            event_flags=self.tape.event_flags.copy(),
            offer_bubble_bps=self.tape.offer_bubble_bps.copy(),
            parity_toman=self.tape.parity_toman.copy(),
            dt_prev_s=self.tape.dt_prev_s.copy(),
            bar_bucket_id=self.tape.bar_bucket_id.copy(),
            quote_grid=self.tape.quote_grid,
            known_order=self.tape.known_order.copy(),
            despike_status=self.tape.despike_status.copy(),
            quote_occurred=self.tape.quote_occurred,
        )
        future = corrupted.effective_known_epoch > cutoff
        self.assertGreater(int(future.sum()), 0)
        corrupted.clean_price_toman[future] *= 1.45
        corrupted.event_flags[future] = 0
        corrupted.event_code[future] = 0
        corrupted.quantity[future] = 0.0
        mutated = build_lab_bar_dataset(corrupted, max_bars=self.dataset.n_bars)
        np.testing.assert_array_equal(
            mutated.bar_end_epoch, self.dataset.bar_end_epoch
        )
        train_rows = fold.train_idx
        self.assertTrue(np.all(self.dataset.bar_end_epoch[train_rows] <= cutoff - 300))
        np.testing.assert_allclose(
            mutated.X[train_rows], self.dataset.X[train_rows], atol=1e-5
        )
        np.testing.assert_allclose(
            mutated.bar_seq_tensor[train_rows],
            self.dataset.bar_seq_tensor[train_rows],
            atol=1e-5,
        )
        np.testing.assert_allclose(
            mutated.offer_seq_tensor[train_rows],
            self.dataset.offer_seq_tensor[train_rows],
            atol=1e-5,
        )
        early = self.dataset.bar_end_epoch <= cutoff - 300
        self.assertTrue(np.all(early[train_rows]))
        np.testing.assert_allclose(
            mutated.bubble_bps[early], self.dataset.bubble_bps[early], atol=1e-6
        )
        self.assertGreater(
            float(np.max(np.abs(mutated.bubble_bps[~early] - self.dataset.bubble_bps[~early]))),
            1.0,
        )


    def test_benjamini_hochberg_matches_reference(self) -> None:
        p_values = [0.001, 0.01, 0.02, 0.5]
        q_values = lab_patterns.benjamini_hochberg(p_values)
        expected = [0.004, 0.02, 0.02666666666666667, 0.5]
        np.testing.assert_allclose(q_values, expected, rtol=1e-9)
        self.assertTrue(np.all(np.diff(q_values[np.argsort(p_values)]) >= 0))
        nan_values = lab_patterns.benjamini_hochberg([0.02, float("nan"), 0.5])
        self.assertTrue(math.isnan(nan_values[1]))
        self.assertAlmostEqual(float(nan_values[0]), 0.04, places=9)
        self.assertAlmostEqual(float(nan_values[2]), 0.5, places=9)

    def test_matrix_profile_matches_brute_force(self) -> None:
        rng = np.random.default_rng(3)
        series = np.cumsum(rng.normal(size=90))
        window = 8
        profile = lab_patterns.matrix_profile(series[None, :], window, backend="numpy")
        windows = lab_patterns.znorm_windows(series[None, :], window)[0]
        brute = np.full(windows.shape[0], np.inf)
        for index in range(windows.shape[0]):
            for other in range(windows.shape[0]):
                if abs(index - other) < window:
                    continue
                distance = math.sqrt(
                    float(np.sum((windows[index] - windows[other]) ** 2))
                )
                brute[index] = min(brute[index], distance)
        np.testing.assert_allclose(profile["profile"], brute, atol=1e-8)
        self.assertEqual(profile["backend"], "numpy")
        self.assertEqual(profile["index"].shape, brute.shape)

    def test_streaming_motif_monitor_detects_repetition(self) -> None:
        monitor = lab_patterns.StreamingMotifMonitor(m=8, backend="numpy", maxlen=128)
        pattern = np.array([0.0, 1.0, 0.0, -1.0, 0.0, 1.0, 0.0, -1.0])
        for _ in range(6):
            for value in pattern:
                monitor.update(value)
        self.assertTrue(math.isfinite(monitor.last_distance))
        self.assertEqual(monitor.last_backend, "numpy")
        self.assertGreaterEqual(monitor.updates, 48)
        self.assertGreaterEqual(monitor.discord(), -1)
        stumpy_module = lab_patterns.import_stumpy()
        self.assertTrue(stumpy_module is None or hasattr(stumpy_module, "stump"))

    def test_river_adwin_flags_hit_rate_collapse(self) -> None:
        stable = lab_patterns.adwin_drift([0.65] * 120)
        self.assertFalse(stable[0])
        collapsed = lab_patterns.adwin_drift([0.9] * 100 + [0.05] * 100)
        self.assertTrue(collapsed[0])
        self.assertTrue(math.isfinite(collapsed[1]))
        self.assertFalse(lab_patterns.adwin_drift([1.0, 0.0, 1.0])[0])


    def test_registry_roundtrip_writes_all_five_tables(self) -> None:
        path = self.tmpdir / "roundtrip.sqlite3"
        pattern = self.result.patterns["15m"][0]
        with lab_patterns.PatternRegistry(path) as registry:
            registry.write_definition(
                pattern,
                lifecycle_state="ACTIVE",
                first_fold_discovered=0,
                folds_validated=2,
            )
            registry.write_lineage(
                "child", "parent", "followed_by", 300, 1_800, "trigger"
            )
            registry.write_occurrences(
                [
                    (
                        pattern.pattern_id,
                        "15m",
                        1_000,
                        0,
                        "eval",
                        1.0,
                        2.0,
                        0.5,
                        1.5,
                        0,
                    )
                ]
            )
            registry.write_validation(
                {
                    "pattern_id": pattern.pattern_id,
                    "horizon": "15m",
                    "fold_index": 0,
                    "train_n": 10,
                    "oos_n": 5,
                    "oos_nonov_n": 4,
                    "train_excess_mean_bps": 1.5,
                    "oos_excess_mean_bps": 1.2,
                    "oos_nonov_excess_mean_bps": 1.1,
                    "oos_hit_rate": 0.75,
                    "p_value": 0.04,
                    "q_value_fdr": 0.05,
                    "adwin_drift_detected": 0,
                }
            )
            registry.write_live_state(
                {
                    "pattern_id": pattern.pattern_id,
                    "horizon": "15m",
                    "updated_epoch": 2_000,
                    "partial_progress": 0.5,
                    "trigger_state": "TRIGGERED",
                    "last_trigger_epoch": 1_900,
                    "rolling_ewma_hit_rate": 0.7,
                    "lifecycle_state": "ACTIVE",
                }
            )
            registry.commit()
            counts = registry.table_counts()
        self.assertEqual(
            counts,
            {
                "pattern_definitions": 1,
                "pattern_lineage": 1,
                "pattern_occurrences": 1,
                "pattern_validation_stats": 1,
                "pattern_live_states": 1,
            },
        )
        with lab_patterns.PatternRegistry(path) as registry:
            definitions = registry.fetch_definitions("ACTIVE")
            self.assertEqual(len(definitions), 1)
            self.assertEqual(definitions[0]["horizon"], "15m")
            self.assertEqual(json.loads(definitions[0]["rule_json"]), pattern.rule)
            validation = registry.fetch_validation("15m")
            self.assertAlmostEqual(validation[0]["q_value_fdr"], 0.05)
        columns = {row[1] for row in self._table_info(path, "pattern_occurrences")}
        self.assertTrue(
            {"occurrence_id", "pattern_id", "excess_change_bps", "crosses_overnight"}
            <= columns
        )

    @staticmethod
    def _table_info(path: Path, table: str) -> list[tuple]:
        import sqlite3

        con = sqlite3.connect(str(path))
        try:
            return con.execute(f"PRAGMA table_info({table})").fetchall()
        finally:
            con.close()



class ModelHarnessTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        fixture = shared_fixture()
        cls.tmpdir = Path(fixture["tmpdir"])
        cls.tape = fixture["tape"]
        cls.dataset = fixture["dataset"]
        cls.labels = fixture["labels"]
        cls.folds_by_horizon = fixture["folds"]
        cls.pattern_result = fixture["result"]

    def _assert_prediction(self, prediction, expected_rows: int) -> None:
        self.assertEqual(prediction.pred_change_bps.shape, (expected_rows,))
        self.assertTrue(np.all(np.isfinite(prediction.pred_change_bps)))
        self.assertEqual(prediction.prob_transitions.shape, (expected_rows, 6))
        np.testing.assert_allclose(
            prediction.prob_transitions.sum(axis=1), 1.0, atol=1e-6
        )
        self.assertGreater(prediction.sigma_bps, 0.0)
        self.assertGreaterEqual(prediction.train_seconds, 0.0)
        self.assertGreaterEqual(prediction.inference_seconds, 0.0)

    def test_past_state_lgbm_and_hybrid_predictions(self) -> None:
        horizon = "15m"
        labels = self.labels[horizon]
        folds = self.folds_by_horizon[horizon]
        self.assertTrue(folds)
        fold = folds[0]
        rows = int(fold.eval_idx.size)
        pattern_features = self.pattern_result.features(
            horizon, fold.fold_index, self.dataset.n_bars
        )
        outputs = [
            lab_models.past_state_predictions(self.dataset, labels, fold),
            lab_models.lgbm_predictions(
                self.dataset,
                labels,
                fold,
                model_name="lgbm_quote_spreads",
                n_estimators=40,
                n_jobs=4,
            ),
            lab_models.lgbm_predictions(
                self.dataset,
                labels,
                fold,
                model_name="lgbm_spreads_plus_patterns",
                pattern_features=pattern_features,
                n_estimators=40,
                n_jobs=4,
            ),
        ]
        for prediction in outputs:
            self._assert_prediction(prediction, rows)
        metrics = lab_models.evaluate_model(
            self.dataset, labels, folds, outputs, model="lgbm_quote_spreads"
        )
        self.assertEqual(metrics["horizon"], horizon)
        for slice_name in ("all", "nonoverlapping", "intraday", "overnight"):
            self.assertIn(slice_name, metrics)
        self.assertGreater(metrics["all"]["n"], 0)
        self.assertTrue(math.isfinite(metrics["all"]["mae_bps"]))
        self.assertGreaterEqual(metrics["all"]["directional_move_count"], 0)
        self.assertTrue(math.isfinite(metrics["all"]["transition_brier"]))
        self.assertTrue(math.isfinite(metrics["all"]["exact_sign_brier"]))
        self.assertGreaterEqual(metrics["inference_ms_per_bar"], 0.0)

    def test_rocket_and_hybrid_contract(self) -> None:
        horizon = "15m"
        labels = self.labels[horizon]
        fold = self.folds_by_horizon[horizon][0]
        features = lab_models.rocket_features_for_fold(
            self.dataset,
            fold,
            kind="minirocket",
            n_kernels=8,
            n_jobs=4,
            max_train=120,
        )
        self.assertEqual(features["train"].shape[0], min(120, fold.train_idx.size))
        rocket, rocket_eval = lab_models.rocket_predictions(
            self.dataset,
            labels,
            fold,
            kind="minirocket",
            n_kernels=8,
            max_train=120,
            n_jobs=4,
            features=features,
        )
        self._assert_prediction(rocket, int(fold.eval_idx.size))
        np.testing.assert_allclose(
            rocket.pred_change_bps, rocket_eval, rtol=1e-6, atol=1e-6
        )
        self.assertIn("rocket", rocket.notes)
        hybrid = lab_models.hybrid_predictions(
            self.dataset,
            labels,
            fold,
            rocket_features=features,
            pattern_features=self.pattern_result.features(
                horizon, fold.fold_index, self.dataset.n_bars
            ),
            n_jobs=4,
        )
        self._assert_prediction(hybrid, int(fold.eval_idx.size))


    def test_ttm_future_grid_and_single_pass_horizons(self) -> None:
        targets, observed, maturity = lab_models.build_ttm_future_grid(
            self.dataset, prediction_length=96
        )
        self.assertEqual(targets.shape, (self.dataset.n_bars, 96))
        self.assertEqual(observed.shape, targets.shape)
        self.assertTrue(np.all(np.isfinite(targets[:-96])))
        self.assertFalse(np.any(observed[-1, 1:]))
        self.assertTrue(np.all(maturity[observed] >= 0))
        np.testing.assert_allclose(
            targets[10, 2],
            self.dataset.bubble_bps[13] - self.dataset.bubble_bps[10],
            rtol=1e-5,
        )
        horizons = ("15m", "60m")
        outputs = lab_models.granite_ttm_predictions(
            self.dataset,
            self.labels,
            {h: self.folds_by_horizon[h][:1] for h in horizons},
            horizons=horizons,
            max_epochs=1,
            batch_size=8,
            max_train_windows=8,
            embargo_seconds=1_800,
            threads=4,
        )
        self.assertTrue(outputs)
        produced = 0
        for horizon, predictions in outputs.items():
            for prediction in predictions:
                rows = int(prediction.eval_idx.size)
                self.assertEqual(prediction.model, "granite_ttm_finetuned")
                self.assertEqual(prediction.horizon, horizon)
                self.assertEqual(prediction.pred_change_bps.shape, (rows,))
                self.assertTrue(np.all(np.isfinite(prediction.pred_change_bps)))
                self.assertEqual(prediction.notes["decoder_mode"], "mix_channel")
                self.assertTrue(prediction.notes["frozen_backbone"])
                self.assertTrue(math.isfinite(float(prediction.notes["val_loss"])))
                self.assertLess(float(np.max(np.abs(prediction.pred_change_bps))), 500.0)
                produced += 1
        self.assertGreater(produced, 0)
        grid_rows, grid_observed, _ = lab_models.build_ttm_future_grid(
            self.dataset, prediction_length=8
        )
        context = lab_models.ttm_context_rows(
            self.dataset,
            np.arange(4),
            self.dataset.X[:, :3].T.astype(np.float32),
            context_length=32,
        )
        self.assertEqual(context.shape, (4, 3, 32))
        self.assertTrue(np.all(context[0, :, :31] == 0.0))

    def test_tabicl_zero_shot_contract(self) -> None:
        horizon = "15m"
        fold = self.folds_by_horizon[horizon][0]
        prediction = lab_models.tabicl_predictions(
            self.dataset,
            self.labels[horizon],
            fold,
            n_estimators=1,
            n_jobs=4,
            batch_size=4,
            max_context=120,
        )
        rows = int(fold.eval_idx.size)
        self.assertEqual(prediction.model, "tabicl_zero_shot")
        self.assertEqual(prediction.pred_change_bps.shape, (rows,))
        self.assertTrue(np.all(np.isfinite(prediction.pred_change_bps)))
        self.assertLessEqual(prediction.notes["context_rows"], min(120, int(fold.train_idx.size)))
        self.assertFalse(prediction.notes["val_in_context"])
        self.assertGreater(prediction.sigma_bps, 0.0)
        metrics = lab_models.evaluate_model(
            self.dataset,
            self.labels[horizon],
            self.folds_by_horizon[horizon],
            [prediction],
            model="tabicl_zero_shot",
        )
        self.assertEqual(metrics["all"]["n"], rows)
        self.assertTrue(math.isfinite(metrics["all"]["mae_bps"]))

    def test_empirical_transition_scorer_and_phase2a_ensemble_gate(self) -> None:
        start = np.array([-30.0, 0.0, 40.0], dtype=np.float64)
        pred = np.array([5.0, 0.0, -5.0], dtype=np.float64)
        residuals = np.concatenate([np.full(40, -25.0), np.full(40, 25.0)])
        emp_probs = cal.transition_probabilities_empirical(start, pred, residuals, 10.0)
        self.assertEqual(emp_probs.shape, (3, 6))
        np.testing.assert_allclose(emp_probs.sum(axis=1), 1.0, atol=1e-6)
        self.assertTrue(np.all(emp_probs >= 0.0))

        horizon = "15m"
        labels = self.labels[horizon]
        folds = self.folds_by_horizon[horizon]
        candidates: dict[str, list[lab_models.ModelPrediction]] = {
            "past_state": [],
            "lgbm_quote_spreads": [],
            "lgbm_spreads_plus_patterns": [],
            "granite_ttm_finetuned": [],
        }
        for fold in folds:
            p_state = lab_models.past_state_predictions(self.dataset, labels, fold)
            p_quote = lab_models.lgbm_predictions(
                self.dataset,
                labels,
                fold,
                model_name="lgbm_quote_spreads",
                n_estimators=30,
                n_jobs=4,
            )
            p_pat = lab_models.lgbm_predictions(
                self.dataset,
                labels,
                fold,
                model_name="lgbm_spreads_plus_patterns",
                pattern_features=self.pattern_result.features(
                    horizon, fold.fold_index, self.dataset.n_bars
                ),
                n_estimators=30,
                n_jobs=4,
            )
            self.assertIn("clf_weight", p_quote.notes)
            self.assertIsNotNone(p_quote.val_idx)
            self.assertIsNotNone(p_quote.val_prob_transitions)
            candidates["past_state"].append(p_state)
            candidates["lgbm_quote_spreads"].append(p_quote)
            candidates["lgbm_spreads_plus_patterns"].append(p_pat)

        ttm_out = lab_models.granite_ttm_predictions(
            self.dataset,
            self.labels,
            {horizon: folds[:1]},
            horizons=(horizon,),
            max_epochs=1,
            batch_size=8,
            max_train_windows=8,
            embargo_seconds=1_800,
            threads=4,
        )
        candidates["granite_ttm_finetuned"] = list(ttm_out.get(horizon, []))
        if candidates["granite_ttm_finetuned"]:
            self.assertEqual(candidates["granite_ttm_finetuned"][0].notes["loss"], "huber")

        ens_out = lab_models.build_regime_ensemble_predictions(
            self.dataset,
            self.labels,
            folds_by_horizon={horizon: folds},
            candidate_predictions=candidates,
            horizons=(horizon,),
        )
        ens_preds = ens_out["regime_ensemble_v2"]
        self.assertTrue(ens_preds)
        for fold_pred in ens_preds:
            self._assert_prediction(fold_pred, int(fold_pred.eval_idx.size))
            intra_w = sum(fold_pred.notes["intraday_weights"].values())
            over_w = sum(fold_pred.notes["overnight_weights"].values())
            prob_w = sum(fold_pred.notes["prob_weights"].values())
            self.assertGreaterEqual(intra_w, 0.25 - 1e-4)
            self.assertGreaterEqual(over_w, 0.25 - 1e-4)
            self.assertLessEqual(intra_w, 1.0 + 1e-6)
            self.assertLessEqual(over_w, 1.0 + 1e-6)
            self.assertEqual(
                float(fold_pred.notes["intraday_weights"].get("granite_ttm_finetuned", 0.0)),
                0.0,
            )
            self.assertEqual(
                float(fold_pred.notes["intraday_weights"].get("past_state", 0.0)),
                0.0,
            )
            self.assertLessEqual(
                float(fold_pred.notes["overnight_weights"].get("past_state", 0.0)),
                lab_models.PAST_STATE_MAX_OVERNIGHT_WEIGHT + 1e-6,
            )
            self.assertNotIn("empirical_ensemble", fold_pred.notes["prob_weights"])
            np.testing.assert_allclose(prob_w, 1.0, atol=1e-4)

        all_metrics = lab_models.evaluate_all(
            self.dataset,
            self.labels,
            {horizon: folds},
            {**candidates, **ens_out},
            horizons=(horizon,),
            models=("past_state", "lgbm_quote_spreads", "regime_ensemble_v2"),
        )
        gate = lab_models.promotion_gate_summary(all_metrics)
        self.assertEqual(len(gate), 1)
        self.assertEqual(gate[0]["horizon"], horizon)
        self.assertIn(gate[0]["status"], ("PASS", "WATCH", "HOLD"))

    def test_phase2c_solver_caps_and_overnight_ttm_gating(self) -> None:
        rng = np.random.default_rng(7)
        target = rng.normal(0.0, 10.0, size=60)
        preds = np.column_stack(
            [
                rng.normal(0.0, 8.0, size=60),
                rng.normal(0.0, 8.0, size=60),
                target * 0.99,  # artificially perfect column 2 capped to 0.0
                target * 0.99,  # artificially perfect column 3 capped to 0.25
            ]
        )
        w = lab_models._solve_shrunk_mae_weights(
            preds, target, min_weight_sum=0.25, max_weights=[1.0, 1.0, 0.0, 0.25]
        )
        self.assertEqual(w.shape, (4,))
        self.assertEqual(float(w[2]), 0.0)
        self.assertLessEqual(float(w[3]), 0.25 + 1e-6)
        self.assertGreaterEqual(float(np.sum(w)), 0.25 - 1e-6)
        self.assertLessEqual(float(np.sum(w)), 1.0 + 1e-6)

        horizon = "240m"
        labels_240 = cal.label_trading_time_horizons(
            self.dataset.bar_end_epoch,
            self.dataset.bubble_bps,
            (cal.horizon_spec(horizon),),
        )
        lbl = labels_240[horizon]
        val_idx = np.arange(0, 120, dtype=np.int64)
        eval_idx = np.arange(120, self.dataset.n_bars, dtype=np.int64)
        train_idx = np.arange(0, 80, dtype=np.int64)
        fold = cal.WalkForwardFold(
            fold_index=0,
            train_idx=train_idx,
            val_idx=val_idx,
            eval_idx=eval_idx,
            train_end_epoch=int(self.dataset.bar_end_epoch[79]),
            val_start_epoch=int(self.dataset.bar_end_epoch[0]),
            eval_start_epoch=int(self.dataset.bar_end_epoch[120]),
            eval_end_epoch=int(self.dataset.bar_end_epoch[-1]),
        )
        fake_val = np.nan_to_num(lbl.target_change_bps[val_idx], nan=0.0)
        fake_eval = np.nan_to_num(lbl.target_change_bps[eval_idx], nan=0.0)
        p_state = lab_models.past_state_predictions(self.dataset, lbl, fold)
        p_quote = lab_models.lgbm_predictions(
            self.dataset, lbl, fold, model_name="lgbm_quote_spreads", n_estimators=20, n_jobs=2
        )
        p_ttm_bad = lab_models.pack_prediction(
            model="granite_ttm_finetuned",
            horizon=horizon,
            fold=fold,
            labels=lbl,
            eval_idx=eval_idx,
            pred_change_bps=fake_eval,
            sigma_bps=15.0,
            train_seconds=0.01,
            inference_seconds=0.01,
            val_idx=val_idx,
            val_pred_change_bps=fake_val,
            val_prob_transitions=p_quote.val_prob_transitions,
            val_residuals_bps=np.zeros_like(fake_val),
        )
        ens_out = lab_models.build_regime_ensemble_predictions(
            self.dataset,
            labels_240,
            folds_by_horizon={horizon: [fold]},
            candidate_predictions={
                "past_state": [p_state],
                "lgbm_quote_spreads": [p_quote],
                "granite_ttm_finetuned": [p_ttm_bad],
            },
            horizons=(horizon,),
        )
        pred = ens_out["regime_ensemble_v2"][0]
        self.assertEqual(float(pred.notes["intraday_weights"]["granite_ttm_finetuned"]), 0.0)
        self.assertEqual(float(pred.notes["intraday_weights"]["past_state"]), 0.0)
        self.assertEqual(float(pred.notes["overnight_weights"]["granite_ttm_finetuned"]), 0.0)
        self.assertLessEqual(
            float(pred.notes["overnight_weights"]["past_state"]),
            lab_models.PAST_STATE_MAX_OVERNIGHT_WEIGHT + 1e-6,
        )


class ParityPolicyTests(unittest.TestCase):
    """The parity/bubble dollar leg is the live ``HERAT_TOMORROW`` mark only."""

    def _paths(self, *, include_tomorrow: bool = True) -> tuple[Path, Path]:
        tmpdir = Path(tempfile.mkdtemp(prefix="bubble-lab-parity-"))
        self.addCleanup(shutil.rmtree, tmpdir, ignore_errors=True)
        return parity_parquet(tmpdir, include_tomorrow=include_tomorrow)

    def test_parity_uses_the_live_herat_tomorrow_mark_only(self) -> None:
        offers_path, quotes_path = self._paths()
        expected = tape_mod.parity_price_toman(LATE_XAU, LIVE_HERAT_TOMORROW)
        self.assertEqual(tape_mod.PARITY_POLICY, "last_xau_last_herat_tomorrow")
        self.assertNotEqual(
            expected, tape_mod.parity_price_toman(LATE_XAU, STALE_HERAT_TODAY)
        )
        tape = build_unified_event_tape(offers_path, quotes_path)
        np.testing.assert_allclose(tape.parity_toman, expected)
        dataset = build_lab_bar_dataset(tape)
        np.testing.assert_allclose(dataset.parity_price_toman, expected)
        features, parity, _gold, herat = tape_mod._quote_block(
            tape, dataset.bar_end_epoch
        )
        np.testing.assert_allclose(parity, expected)
        np.testing.assert_allclose(herat, LIVE_HERAT_TOMORROW)
        np.testing.assert_allclose(
            features["herat_age_seconds"],
            dataset.bar_end_epoch - (PARITY_BASE_EPOCH - 45),
        )
        lagged = tape_mod.BPS * math.log(LIVE_HERAT_TOMORROW / EARLIER_HERAT_TOMORROW)
        np.testing.assert_allclose(features["parity_ret_15m_bps"], lagged)

    def test_missing_herat_tomorrow_never_falls_back_to_stale_marks(self) -> None:
        offers_path, quotes_path = self._paths(include_tomorrow=False)
        tape = build_unified_event_tape(offers_path, quotes_path)
        np.testing.assert_array_equal(tape.parity_toman, 0.0)
        self.assertTrue(np.isnan(tape.offer_bubble_bps).all())
        dataset = build_lab_bar_dataset(tape)
        np.testing.assert_array_equal(dataset.parity_price_toman, 0.0)
        features, parity, _gold, herat = tape_mod._quote_block(
            tape, dataset.bar_end_epoch
        )
        np.testing.assert_array_equal(parity, 0.0)
        self.assertTrue(np.isnan(herat).all())
        np.testing.assert_array_equal(features["herat_age_seconds"], 86_400.0)
        np.testing.assert_array_equal(features["usdt_herat_spread_bps"], 0.0)


if __name__ == "__main__":
    unittest.main()
