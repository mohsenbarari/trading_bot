"""Stage 5A: causal Herat dollar & melted-gold OHLCV candlestick engine.

Every fixture here is synthetic and deterministic.  The runtime module must stay
100% standard library, so one test parses its imports and asserts none of them
live outside ``sys.stdlib_module_names`` (the repository's own ``core`` package
is the only allowed local import).
"""

from __future__ import annotations

import ast
from datetime import datetime, timedelta, timezone
from email.message import Message
import gzip
from http import HTTPStatus
import io
import json
import math
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock


REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from core.market_intelligence import herat_gold_chart_engine as engine  # noqa: E402
from core.market_intelligence.market_contracts import (  # noqa: E402
    MarketObservation,
    derive_event_key,
)
from core.market_intelligence.market_store import (  # noqa: E402
    connect_market_store,
    initialize_market_store,
    upsert_observation,
)
from scripts import refresh_herat_abshodeh_charts as refresh  # noqa: E402


UTC = timezone.utc
TEHRAN = timezone(timedelta(hours=3, minutes=30))

_INSTRUMENT_UNITS = {
    "MELTED_GOLD_PRIVATE": "TOMAN_PER_MESGHAL_750",
    "USD_HERAT": "TOMAN_PER_USD",
    "USDT_IRT": "TOMAN_PER_USDT",
    "XAUUSD": "USD_PER_TROY_OUNCE",
    "PAXG_USD_PROXY": "USD_PER_TROY_OUNCE",
}

_INSTRUMENT_LABELS = {
    "MELTED_GOLD_PRIVATE": "PRIVATE_GOLD",
    "USD_HERAT": "HERAT_DOLLAR",
    "USDT_IRT": "EXTERNAL_REFERENCE",
    "XAUUSD": "EXTERNAL_REFERENCE",
    "PAXG_USD_PROXY": "EXTERNAL_REFERENCE",
}


def _iso(moment: datetime) -> str:
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _observation(
    key: str,
    moment: datetime,
    *,
    instrument: str = "MELTED_GOLD_PRIVATE",
    price: float,
    settlement: str = "TOMORROW",
    trade_form: str = "PAPER_NORMAL",
    event_type: str = "OFFER",
    side: str = "SELL",
    quality_state: str = "ELIGIBLE",
    source_code: str | None = None,
    source_family: str = "TELEGRAM_PRIVATE",
    attributes: dict[str, object] | None = None,
) -> MarketObservation:
    unit = _INSTRUMENT_UNITS[instrument]
    return MarketObservation(
        event_key=derive_event_key("herat-gold-charts-test", key),
        source_code=source_code or "PRIVATE_GOLD_CHANNEL",
        source_family=source_family,
        event_time_utc=_iso(moment),
        available_at_utc=_iso(moment + timedelta(seconds=2)),
        instrument=instrument,
        market_label=_INSTRUMENT_LABELS[instrument],
        settlement_term=settlement,
        trade_form=trade_form,
        event_type=event_type,
        side=side,
        price=price,
        price_unit=unit,
        currency="USD" if unit.startswith("USD") else "TOMAN",
        parse_confidence=1.0,
        parser_version="herat-gold-charts-test",
        quality_state=quality_state,
        quality_policy_version="herat-gold-charts-test",
        attributes=attributes or {},
    )


def _write_market_store(path: Path, observations: list[MarketObservation]) -> None:
    connection = connect_market_store(path)
    try:
        initialize_market_store(connection)
        for observation in observations:
            upsert_observation(connection, observation)
        connection.commit()
    finally:
        connection.close()


def _tehran_day_start(moment: datetime) -> int:
    """Independent Jalali-day bucket start (Tehran local midnight, UTC epoch)."""

    local = moment.astimezone(TEHRAN)
    midnight = local.replace(hour=0, minute=0, second=0, microsecond=0)
    return int(midnight.timestamp())


class ChartEngineTestCase(unittest.TestCase):
    """Shared temporary workspace (never ``/tmp``, never the live trees)."""

    def setUp(self) -> None:
        self.root = Path(
            tempfile.mkdtemp(prefix="herat-gold-charts-", dir=str(REPO_ROOT))
        )
        self.addCleanup(shutil.rmtree, self.root, True)

    def path(self, name: str) -> Path:
        return self.root / name

    def write_chart_store(self, name: str, ticks: list[tuple]) -> Path:
        db_path = self.path(name)
        writer = engine.ChartStoreWriter(db_path)
        try:
            writer.write_ticks(ticks)
        finally:
            writer.close()
        return db_path


def _minute_ticks(
    start: datetime,
    count: int,
    *,
    base: float = 114_000_000.0,
    series_code: str = engine.ABSHODEH_PAPER_TOMORROW,
    side: str = "SELL",
    is_trade: bool = False,
) -> list[tuple[str, int, float, bool, str]]:
    """Four deterministic ticks per minute: open, high, low, close."""

    ticks: list[tuple[str, int, float, bool, str]] = []
    for index in range(count):
        minute = start + timedelta(minutes=index)
        open_price = base + index * 100.0
        for second, price in (
            (5, open_price),
            (20, open_price + 500.0),
            (35, open_price - 500.0),
            (50, open_price + 200.0),
        ):
            moment = minute + timedelta(seconds=second)
            ticks.append((series_code, int(moment.timestamp()), price, is_trade, side))
    return ticks


# ---------------------------------------------------------------------------
# 1. Causal rolling-median despiker
# ---------------------------------------------------------------------------


class CausalTickDespikerTests(unittest.TestCase):
    EPOCH = 1_796_000_000.0

    def _seeded(self, prices=(190_000.0, 190_100.0, 190_200.0, 190_000.0, 190_050.0)):
        despiker = engine.CausalTickDespiker()
        for offset, price in enumerate(prices):
            despiker.seed(engine.HERAT_PAPER_TOMORROW, self.EPOCH + offset, price)
        return despiker
    def test_rejects_fat_finger_typo(self) -> None:
        despiker = self._seeded()
        self.assertFalse(
            despiker.accept(engine.HERAT_PAPER_TOMORROW, self.EPOCH + 60, 62_900.0)
        )
        self.assertEqual(despiker.window_size(engine.HERAT_PAPER_TOMORROW), 5)

    def test_rejects_fifteen_percent_outliers_both_directions(self) -> None:
        despiker = self._seeded()
        self.assertFalse(
            despiker.accept(engine.HERAT_PAPER_TOMORROW, self.EPOCH + 60, 220_000.0)
        )
        self.assertFalse(
            despiker.accept(engine.HERAT_PAPER_TOMORROW, self.EPOCH + 61, 160_000.0)
        )
        self.assertTrue(
            despiker.accept(engine.HERAT_PAPER_TOMORROW, self.EPOCH + 62, 195_000.0)
        )

    def test_rejects_non_finite_and_out_of_bounds_prices(self) -> None:
        despiker = self._seeded()
        for price in (float("nan"), float("inf"), 1.0, 1_000_000.0, -190_000.0):
            self.assertFalse(
                despiker.accept(engine.HERAT_PAPER_TOMORROW, self.EPOCH + 60, price)
            )

    def test_accepts_overnight_gap_open_after_four_hours(self) -> None:
        despiker = engine.CausalTickDespiker()
        for price in (190_000.0, 190_100.0, 190_200.0, 190_000.0, 190_050.0):
            despiker.seed(engine.HERAT_PAPER_TOMORROW, self.EPOCH, price)
        self.assertEqual(despiker.window_size(engine.HERAT_PAPER_TOMORROW), 5)
        gap_open = self.EPOCH + engine.DESPIKE_WINDOW_SECONDS + 1
        self.assertTrue(
            despiker.accept(engine.HERAT_PAPER_TOMORROW, gap_open, 250_000.0)
        )
        self.assertEqual(
            despiker.window(engine.HERAT_PAPER_TOMORROW),
            ((gap_open, 250_000.0),),
        )

    def test_young_window_does_not_reject(self) -> None:
        despiker = engine.CausalTickDespiker()
        for offset, price in enumerate((115_000_000.0, 115_000_100.0)):
            despiker.seed(engine.ABSHODEH_PAPER_TOMORROW, self.EPOCH + offset, price)
        self.assertTrue(
            despiker.accept(
                engine.ABSHODEH_PAPER_TOMORROW, self.EPOCH + 10, 120_000_000.0
            )
        )

    def test_window_is_size_bounded(self) -> None:
        despiker = engine.CausalTickDespiker()
        for offset in range(40):
            despiker.seed(engine.HERAT_PAPER_TOMORROW, self.EPOCH + offset, 190_000.0)
        self.assertEqual(
            despiker.window_size(engine.HERAT_PAPER_TOMORROW),
            engine.DESPIKE_WINDOW_MAXLEN,
        )

    def test_unknown_series_is_rejected(self) -> None:
        despiker = engine.CausalTickDespiker()
        self.assertFalse(despiker.accept("NOT_A_SERIES", self.EPOCH, 1.0))

    def test_would_accept_does_not_mutate_state(self) -> None:
        despiker = self._seeded()
        before = despiker.window(engine.HERAT_PAPER_TOMORROW)
        self.assertTrue(
            despiker.would_accept(engine.HERAT_PAPER_TOMORROW, self.EPOCH + 60, 191_000.0)
        )
        self.assertEqual(despiker.window(engine.HERAT_PAPER_TOMORROW), before)


# ---------------------------------------------------------------------------
# 2. Canonical catalog and series mapping
# ---------------------------------------------------------------------------


class SeriesCatalogTests(unittest.TestCase):
    def test_catalog_covers_eleven_stored_series(self) -> None:
        self.assertEqual(len(engine.STORED_SERIES_CODES), 11)
        self.assertEqual(len(engine.CHART_SERIES_SPECS), 12)
        self.assertIn(engine.PARITY_ABSHODEH, engine.CHART_SERIES_SPECS)
        self.assertTrue(engine.CHART_SERIES_SPECS[engine.PARITY_ABSHODEH]["synthetic"])
        self.assertNotIn(engine.PARITY_ABSHODEH, engine.STORED_SERIES_CODES)

    def test_abshodeh_specs_match_stage_contract(self) -> None:
        for code in (
            engine.ABSHODEH_PAPER_TOMORROW,
            engine.ABSHODEH_PHYSICAL_TOMORROW,
            engine.ABSHODEH_PHYSICAL_TODAY,
            engine.ABSHODEH_PAPER_TODAY,
            engine.ABSHODEH_SWIM_TOMORROW,
        ):
            spec = engine.CHART_SERIES_SPECS[code]
            self.assertEqual(spec["family"], "ABSHODEH")
            self.assertEqual(spec["unit"], "TOMAN_PER_MESGHAL_750")
            self.assertEqual(spec["unit_label_fa"], "تومان (مثقال ۷۵۰)")
            self.assertEqual(spec["min_valid_price"], 60_000_000.0)
            self.assertEqual(spec["max_valid_price"], 250_000_000.0)
            self.assertEqual(spec["despike_rel_tol"], 0.045)
            self.assertTrue(spec["label_fa"])
            self.assertTrue(spec["short_fa"])

    def test_herat_and_companion_specs(self) -> None:
        herat = engine.CHART_SERIES_SPECS[engine.HERAT_PAPER_TOMORROW]
        self.assertEqual(herat["family"], "HERAT")
        self.assertEqual(herat["unit"], "TOMAN_PER_USD")
        self.assertEqual(herat["unit_label_fa"], "تومان (دلار)")
        self.assertEqual(herat["min_valid_price"], 150_000.0)
        self.assertEqual(herat["max_valid_price"], 600_000.0)
        self.assertEqual(herat["despike_rel_tol"], 0.055)
        self.assertEqual(
            engine.CHART_SERIES_SPECS[engine.HERAT_CASH]["short_fa"], "هرات نقدی"
        )
        tether = engine.CHART_SERIES_SPECS[engine.USDT_IRT]
        self.assertEqual(tether["unit"], "TOMAN_PER_USDT")
        self.assertEqual(tether["unit_label_fa"], "تومان")
        ounce = engine.CHART_SERIES_SPECS[engine.XAUUSD]
        self.assertEqual(ounce["unit"], "USD_PER_TROY_OUNCE")
        self.assertEqual(ounce["min_valid_price"], 1_800.0)
        self.assertEqual(ounce["max_valid_price"], 8_000.0)
        self.assertEqual(ounce["despike_rel_tol"], 0.04)

    def test_parity_factor_matches_gold_parity_constant(self) -> None:
        self.assertAlmostEqual(
            engine.MESGHAL_750_TROY_OUNCE_FACTOR, 0.1044530012, places=10
        )
        self.assertAlmostEqual(
            engine.parity_price_toman(3_645.0, 294_600.0),
            3_645.0 * 294_600.0 * engine.MESGHAL_750_TROY_OUNCE_FACTOR,
            places=6,
        )
        self.assertIsNone(engine.parity_price_toman(None, 294_600.0))
        self.assertIsNone(engine.parity_price_toman(3_645.0, None))

    def test_catalog_is_ui_ready(self) -> None:
        catalog = engine.chart_series_catalog()
        self.assertEqual(len(catalog), 11)
        self.assertEqual(catalog[0]["code"], engine.ABSHODEH_PAPER_TOMORROW)
        self.assertEqual(catalog[0]["label_fa"], "آبشده کاغذی فردایی (مرجع)")
        self.assertEqual(catalog[0]["short_fa"], "آبشده کاغذ فردا")
        for row in catalog:
            self.assertEqual(
                set(row),
                {"code", "label_fa", "short_fa", "family", "unit", "unit_label_fa"},
            )

    def test_runtime_module_is_standard_library_only(self) -> None:
        source = Path(engine.__file__).read_text(encoding="utf-8")
        roots: set[str] = set()
        for node in ast.walk(ast.parse(source)):
            if isinstance(node, ast.Import):
                roots.update(alias.name.split(".")[0] for alias in node.names)
            elif isinstance(node, ast.ImportFrom):
                if node.level == 0 and node.module:
                    roots.add(node.module.split(".")[0])
        local = {"core"}
        external = sorted(
            root
            for root in roots
            if root not in sys.stdlib_module_names and root not in local
        )
        self.assertEqual(external, [])


class SeriesMappingTests(unittest.TestCase):
    def test_all_five_abshodeh_submarkets(self) -> None:
        self.assertEqual(
            engine.map_melted_gold_series("TOMORROW", "PAPER_NORMAL"),
            (engine.ABSHODEH_PAPER_TOMORROW,),
        )
        self.assertEqual(
            engine.map_melted_gold_series("TOMORROW", "PHYSICAL"),
            (engine.ABSHODEH_PHYSICAL_TOMORROW,),
        )
        self.assertEqual(
            engine.map_melted_gold_series("TODAY", "PHYSICAL"),
            (engine.ABSHODEH_PHYSICAL_TODAY,),
        )
        self.assertEqual(
            engine.map_melted_gold_series("CASH", "PHYSICAL"),
            (engine.ABSHODEH_PHYSICAL_TODAY,),
        )
        self.assertEqual(
            engine.map_melted_gold_series("TODAY", "PAPER_NORMAL"),
            (engine.ABSHODEH_PAPER_TODAY,),
        )
        self.assertEqual(
            engine.map_melted_gold_series("TOMORROW", "PAPER_SWIM"),
            (engine.ABSHODEH_SWIM_TOMORROW,),
        )

    def test_abshodeh_unmapped_forms_are_dropped(self) -> None:
        self.assertEqual(engine.map_melted_gold_series("TOMORROW", "PAPER_REVERSE"), ())
        self.assertEqual(engine.map_melted_gold_series("UNKNOWN", "PAPER_NORMAL"), ())
        self.assertEqual(engine.map_melted_gold_series("SPOT", "PAPER_SWIM"), ())

    def test_herat_paper_tomorrow_absorbs_unknown_settlement(self) -> None:
        expected = (engine.HERAT_PAPER_TOMORROW,)
        for settlement in ("TOMORROW", None, "", "UNKNOWN"):
            self.assertEqual(
                engine.map_herat_series(settlement, "PAPER_NORMAL", "OFFER"), expected
            )
        self.assertEqual(
            engine.map_herat_series(None, "PAPER_NORMAL", None), expected
        )

    def test_herat_today_cash_and_trades(self) -> None:
        self.assertEqual(
            engine.map_herat_series("TODAY", "PAPER_NORMAL", "OFFER"),
            (engine.HERAT_PAPER_TODAY,),
        )
        self.assertEqual(
            engine.map_herat_series("TOMORROW", "PHYSICAL", "OFFER"),
            (engine.HERAT_CASH,),
        )
        self.assertEqual(
            engine.map_herat_series("CASH", "PAPER_NORMAL", "OFFER"),
            (engine.HERAT_CASH,),
        )
        self.assertEqual(
            engine.map_herat_series("TOMORROW", "PAPER_NORMAL", "TRADE"),
            (engine.HERAT_TRADES,),
        )
        self.assertEqual(
            engine.map_herat_series("TODAY", "PHYSICAL", "TRADE"),
            (engine.HERAT_TRADES,),
        )
        self.assertEqual(
            engine.map_herat_series(None, "PAPER_NORMAL", "TRADE"),
            (engine.HERAT_TRADES,),
        )
        # Execution ticks stay isolated: the quote series are never appended.
        for settlement, form in (
            (None, "PAPER_NORMAL"),
            ("TOMORROW", "PAPER_NORMAL"),
            ("TODAY", "PHYSICAL"),
            ("CASH", "PAPER_NORMAL"),
        ):
            for quote in (engine.HERAT_PAPER_TOMORROW, engine.HERAT_PAPER_TODAY, engine.HERAT_CASH):
                self.assertNotIn(quote, engine.map_herat_series(settlement, form, "TRADE"))

    def test_companion_mapping(self) -> None:
        self.assertEqual(engine.map_companion_series("USDT_IRT"), (engine.USDT_IRT,))
        self.assertEqual(engine.map_companion_series("XAUUSD"), (engine.XAUUSD,))
        self.assertEqual(engine.map_companion_series("paxg_usd_proxy"), ())
        self.assertEqual(
            engine.map_companion_series("PAXG_USD_PROXY", xau_silent_seconds=600.0), ()
        )
        self.assertEqual(
            engine.map_companion_series("PAXG_USD_PROXY", xau_silent_seconds=4_000.0),
            (engine.XAUUSD,),
        )
        self.assertEqual(engine.map_companion_series("UNKNOWN"), ())

    def test_observation_dispatch(self) -> None:
        self.assertEqual(
            engine.map_observation_series(
                "MELTED_GOLD_PRIVATE", "TOMORROW", "PAPER_SWIM"
            ),
            (engine.ABSHODEH_SWIM_TOMORROW,),
        )
        self.assertEqual(
            engine.map_observation_series("USD_HERAT", None, "PAPER_NORMAL", "OFFER"),
            (engine.HERAT_PAPER_TOMORROW,),
        )
        self.assertEqual(engine.map_observation_series("USDT_IRT"), (engine.USDT_IRT,))
        self.assertEqual(engine.map_observation_series("MELTED_GOLD_AGGREGATE"), ())


# ---------------------------------------------------------------------------
# 3. Chart store writer, live tail merge and multi-timeframe rollup
# ---------------------------------------------------------------------------


class ChartStoreWriterTests(ChartEngineTestCase):
    START = datetime(2026, 12, 1, 20, 0, tzinfo=UTC)
    BASE = 114_000_000.0

    def test_store_schema_and_file_mode(self) -> None:
        db_path = self.path("schema.sqlite3")
        connection = engine.initialize_chart_store(db_path)
        try:
            self.assertEqual(
                connection.execute("PRAGMA journal_mode").fetchone()[0].lower(), "wal"
            )
            columns = [
                row[1] for row in connection.execute("PRAGMA table_info(minute_bars)")
            ]
            self.assertEqual(
                columns,
                [
                    "series_code",
                    "bar_epoch",
                    "open",
                    "high",
                    "low",
                    "close",
                    "tick_count",
                    "trade_count",
                    "buy_count",
                    "sell_count",
                ],
            )
            watermark_columns = [
                row[1]
                for row in connection.execute("PRAGMA table_info(sync_watermarks)")
            ]
            self.assertEqual(
                watermark_columns,
                ["source_name", "last_epoch", "last_cursor", "updated_at_utc"],
            )
        finally:
            connection.close()
        self.assertEqual(db_path.stat().st_mode & 0o777, 0o644)

    def test_minute_bars_aggregate_open_high_low_close(self) -> None:
        ticks = _minute_ticks(self.START, 10)
        db_path = self.write_chart_store("minute.sqlite3", ticks)
        connection = sqlite3.connect(db_path)
        try:
            rows = connection.execute(
                "SELECT bar_epoch, open, high, low, close, tick_count, buy_count, "
                "sell_count FROM minute_bars ORDER BY bar_epoch"
            ).fetchall()
        finally:
            connection.close()
        self.assertEqual(len(rows), 10)
        for index, row in enumerate(rows):
            expected_open = self.BASE + index * 100.0
            self.assertEqual(
                row[0], int((self.START + timedelta(minutes=index)).timestamp())
            )
            self.assertEqual(row[1], expected_open)
            self.assertEqual(row[2], expected_open + 500.0)
            self.assertEqual(row[3], expected_open - 500.0)
            self.assertEqual(row[4], expected_open + 200.0)
            self.assertEqual(row[5], 4)
            self.assertEqual(row[6], 0)
            self.assertEqual(row[7], 4)

    def test_watermark_prevents_boundary_minute_double_counting(self) -> None:
        db_path = self.path("idempotent.sqlite3")
        ticks = _minute_ticks(self.START, 10)
        writer = engine.ChartStoreWriter(db_path)
        try:
            first = writer.write_ticks(ticks, source_name="pg_scrubbed_gold")
            second = writer.write_ticks(ticks, source_name="pg_scrubbed_gold")
            extra = _minute_ticks(self.START + timedelta(minutes=10), 1)
            third = writer.write_ticks(
                ticks[-8:] + extra, source_name="pg_scrubbed_gold"
            )
            watermark = engine.read_watermark(writer.connection, "pg_scrubbed_gold")
        finally:
            writer.close()
        self.assertEqual(first["bars_written"], 10)
        self.assertEqual(first["ticks_accepted"], 40)
        self.assertEqual(second["bars_written"], 0)
        self.assertEqual(second["ticks_skipped"], 40)
        self.assertEqual(third["bars_written"], 1)
        self.assertEqual(third["ticks_accepted"], 4)
        self.assertEqual(
            watermark[0],
            int((self.START + timedelta(minutes=10, seconds=50)).timestamp()),
        )
        connection = sqlite3.connect(db_path)
        try:
            total = connection.execute(
                "SELECT SUM(tick_count) FROM minute_bars"
            ).fetchone()[0]
        finally:
            connection.close()
        self.assertEqual(total, 44)

    def test_partial_minute_merge_keeps_open_and_adds_ticks(self) -> None:
        db_path = self.path("merge.sqlite3")
        ticks = _minute_ticks(self.START, 1)
        writer = engine.ChartStoreWriter(db_path)
        try:
            writer.write_ticks(ticks[:2], source_name="pg_live_gold")
            writer.write_ticks(ticks[2:], source_name="pg_live_gold")
        finally:
            writer.close()
        connection = sqlite3.connect(db_path)
        try:
            row = connection.execute(
                "SELECT open, high, low, close, tick_count FROM minute_bars"
            ).fetchone()
        finally:
            connection.close()
        self.assertEqual(row[0], self.BASE)
        self.assertEqual(row[1], self.BASE + 500.0)
        self.assertEqual(row[2], self.BASE - 500.0)
        self.assertEqual(row[3], self.BASE + 200.0)
        self.assertEqual(row[4], 4)

    def test_trade_and_side_counters(self) -> None:
        start = int(self.START.timestamp())
        ticks = [
            (engine.HERAT_TRADES, start + 5, 190_000.0, True, "BUY"),
            (engine.HERAT_TRADES, start + 15, 190_100.0, False, "SELL"),
        ]
        db_path = self.write_chart_store("counters.sqlite3", ticks)
        connection = sqlite3.connect(db_path)
        try:
            row = connection.execute(
                "SELECT tick_count, trade_count, buy_count, sell_count FROM minute_bars"
            ).fetchone()
        finally:
            connection.close()
        self.assertEqual(row, (2, 1, 1, 1))

    def test_unknown_series_and_bad_prices_are_skipped(self) -> None:
        db_path = self.path("skip.sqlite3")
        writer = engine.ChartStoreWriter(db_path)
        try:
            result = writer.write_ticks(
                [
                    ("NOT_A_SERIES", int(self.START.timestamp()), 1.0, False, "SELL"),
                    (engine.HERAT_CASH, "not-a-time", 190_000.0, False, "SELL"),
                    (
                        engine.HERAT_CASH,
                        int(self.START.timestamp()),
                        "not-a-price",
                        False,
                        "SELL",
                    ),
                ]
            )
        finally:
            writer.close()
        self.assertEqual(result["bars_written"], 0)
        self.assertEqual(result["ticks_skipped"], 3)


class TimeframeRollupTests(ChartEngineTestCase):
    """1m -> 1d rollups, including the Tehran-local daily bucket."""

    START = datetime(2026, 12, 1, 20, 0, tzinfo=UTC)  # 23:30 Tehran
    BASE = 114_000_000.0

    def setUp(self) -> None:
        super().setUp()
        self.chart_db = self.write_chart_store(
            "rollup.sqlite3", _minute_ticks(self.START, 60)
        )
        self.missing_store = self.path("no-market-store.sqlite3")

    def _query(self, timeframe: str, range_code: str = "1d", max_bars: int = 5_000):
        return engine.query_chart_data(
            engine.ABSHODEH_PAPER_TOMORROW,
            timeframe,
            range_code,
            max_bars=max_bars,
            chart_db_path=self.chart_db,
            market_store_path=self.missing_store,
            now_utc=self.START + timedelta(minutes=61),
        )

    def test_one_minute_bars(self) -> None:
        document = self._query("1m")
        self.assertEqual(document["timeframe"], "1m")
        bars = document["bars"]
        self.assertEqual(len(bars), 60)
        for index, bar in enumerate(bars):
            expected_open = self.BASE + index * 100.0
            self.assertEqual(
                bar["t"], int((self.START + timedelta(minutes=index)).timestamp())
            )
            self.assertEqual(bar["o"], expected_open)
            self.assertEqual(bar["h"], expected_open + 500.0)
            self.assertEqual(bar["l"], expected_open - 500.0)
            self.assertEqual(bar["c"], expected_open + 200.0)
            self.assertEqual(bar["v"], 4)
            self.assertIn(" - ", bar["fa_dt"])

    def test_five_minute_bars(self) -> None:
        bars = self._query("5m")["bars"]
        self.assertEqual(len(bars), 12)
        for index, bar in enumerate(bars):
            first_open = self.BASE + index * 500.0
            last_open = self.BASE + (index * 5 + 4) * 100.0
            self.assertEqual(bar["t"] % 300, 0)
            self.assertEqual(bar["o"], first_open)
            self.assertEqual(bar["h"], last_open + 500.0)
            self.assertEqual(bar["l"], first_open - 500.0)
            self.assertEqual(bar["c"], last_open + 200.0)
            self.assertEqual(bar["v"], 20)

    def test_fifteen_minute_bars(self) -> None:
        bars = self._query("15m")["bars"]
        self.assertEqual(len(bars), 4)
        for index, bar in enumerate(bars):
            first_open = self.BASE + index * 1_500.0
            last_open = self.BASE + (index * 15 + 14) * 100.0
            self.assertEqual(bar["t"] % 900, 0)
            self.assertEqual(bar["o"], first_open)
            self.assertEqual(bar["h"], last_open + 500.0)
            self.assertEqual(bar["l"], first_open - 500.0)
            self.assertEqual(bar["c"], last_open + 200.0)
            self.assertEqual(bar["v"], 60)

    def test_one_hour_and_four_hour_bars(self) -> None:
        hourly = self._query("1h")["bars"]
        self.assertEqual(len(hourly), 1)
        self.assertEqual(hourly[0]["t"] % 3_600, 0)
        self.assertEqual(hourly[0]["o"], self.BASE)
        self.assertEqual(hourly[0]["v"], 240)
        self.assertEqual(hourly[0]["c"], self.BASE + 5_900.0 + 200.0)
        four_hour = self._query("4h")["bars"]
        self.assertEqual(len(four_hour), 1)
        self.assertEqual(four_hour[0]["t"] % 14_400, 0)
        self.assertEqual(four_hour[0]["v"], 240)

    def test_tehran_local_daily_bars(self) -> None:
        bars = self._query("1d")["bars"]
        self.assertEqual(len(bars), 2)
        self.assertEqual(bars[0]["t"], _tehran_day_start(self.START))
        self.assertEqual(
            bars[1]["t"], _tehran_day_start(self.START + timedelta(hours=1))
        )
        self.assertEqual(bars[0]["v"], 120)
        self.assertEqual(bars[1]["v"], 120)
        self.assertEqual(bars[0]["o"], self.BASE)
        self.assertEqual(bars[0]["c"], self.BASE + 2_900.0 + 200.0)
        self.assertEqual(bars[1]["o"], self.BASE + 3_000.0)
        self.assertEqual(bars[1]["c"], self.BASE + 5_900.0 + 200.0)
        for bar in bars:
            self.assertTrue(bar["fa_dt"])
            self.assertNotIn(" - ", bar["fa_dt"])

    def test_payload_summary_and_indicators(self) -> None:
        document = self._query("5m")
        self.assertEqual(document["summary"]["bar_count"], 12)
        self.assertEqual(document["summary"]["total_ticks"], 240)
        self.assertEqual(document["summary"]["last_price"], document["bars"][-1]["c"])
        self.assertEqual(document["summary"]["first_price"], document["bars"][0]["c"])
        self.assertEqual(len(document["ema20"]), 12)
        self.assertEqual(len(document["ema50"]), 12)
        self.assertEqual(len(document["bb_upper"]), 12)
        self.assertEqual(len(document["bb_lower"]), 12)
        self.assertEqual(document["overlay"], [])
        self.assertEqual(document["forecast_points"], [])
        self.assertEqual(document["overlay_code"], "NONE")
        self.assertEqual(document["series"]["code"], engine.ABSHODEH_PAPER_TOMORROW)
        self.assertEqual(document["series"]["unit_label_fa"], "تومان (مثقال ۷۵۰)")
        self.assertEqual(document["options"]["timeframes"], list(engine.TIMEFRAME_ORDER))
        self.assertEqual(
            document["options"]["ranges"], list(engine.RANGE_SECONDS)
        )
        self.assertTrue(document["summary"]["first_fa_dt"])
        self.assertTrue(document["summary"]["last_fa_dt"])

    def test_timeframe_auto_upgrade_keeps_payload_bounded(self) -> None:
        document = engine.query_chart_data(
            engine.ABSHODEH_PAPER_TOMORROW,
            "1m",
            "1d",
            chart_db_path=self.chart_db,
            market_store_path=self.missing_store,
            now_utc=self.START + timedelta(minutes=61),
        )
        self.assertEqual(document["requested_timeframe"], "1m")
        self.assertEqual(document["timeframe"], "5m")
        self.assertEqual(document["effective_timeframe"], "5m")
        self.assertLessEqual(len(document["bars"]), document["options"]["max_bars"])
        wide = engine.query_chart_data(
            engine.ABSHODEH_PAPER_TOMORROW,
            "1m",
            "all",
            chart_db_path=self.chart_db,
            market_store_path=self.missing_store,
            now_utc=self.START + timedelta(minutes=61),
        )
        self.assertEqual(wide["timeframe"], "4h")

    def test_unknown_inputs_raise(self) -> None:
        with self.assertRaises(ValueError):
            self._query("2m")
        with self.assertRaises(ValueError):
            engine.query_chart_data(
                engine.PARITY_ABSHODEH, "5m", "1d", chart_db_path=self.chart_db
            )
        with self.assertRaises(ValueError):
            engine.query_chart_data(
                engine.ABSHODEH_PAPER_TOMORROW,
                "5m",
                "2d",
                chart_db_path=self.chart_db,
            )
        with self.assertRaises(ValueError):
            engine.query_chart_data(
                engine.ABSHODEH_PAPER_TOMORROW,
                "5m",
                "1d",
                "NOT_AN_OVERLAY",
                chart_db_path=self.chart_db,
            )


class LiveTailMergeTests(ChartEngineTestCase):
    """History from the SQLite store plus the live ``market-store`` tail."""

    START = datetime(2026, 12, 1, 20, 0, tzinfo=UTC)
    BASE = 114_000_000.0

    def setUp(self) -> None:
        super().setUp()
        observations = []
        for index in range(63):
            minute = self.START + timedelta(minutes=index)
            open_price = self.BASE + index * 100.0
            for second, price in (
                (5, open_price),
                (20, open_price + 500.0),
                (35, open_price - 500.0),
                (50, open_price + 200.0),
            ):
                observations.append(
                    _observation(
                        f"gold-{index}-{second}",
                        minute + timedelta(seconds=second),
                        price=price,
                    )
                )
        self.market_store = self.path("market-store/market-store.sqlite")
        _write_market_store(self.market_store, observations)
        self.chart_db = self.write_chart_store(
            "history.sqlite3", _minute_ticks(self.START, 60)
        )

    def _query(self, **overrides):
        options = {
            "series_code": engine.ABSHODEH_PAPER_TOMORROW,
            "timeframe": "1m",
            "range_code": "1d",
            "max_bars": 5_000,
            "chart_db_path": self.chart_db,
            "market_store_path": self.market_store,
            "now_utc": self.START + timedelta(minutes=63),
        }
        options.update(overrides)
        return engine.query_chart_data(**options)

    def test_live_tail_fills_minutes_after_stored_history(self) -> None:
        document = self._query()
        bars = document["bars"]
        self.assertEqual(len(bars), 63)
        self.assertTrue(document["diagnostics"]["chart_db_available"])
        self.assertEqual(document["diagnostics"]["stored_bars"], 60)
        self.assertEqual(document["diagnostics"]["live_tail"]["ticks"], 12)
        self.assertEqual(
            bars[60]["t"], int((self.START + timedelta(minutes=60)).timestamp())
        )
        self.assertEqual(bars[60]["o"], self.BASE + 6_000.0)
        self.assertEqual(bars[60]["v"], 4)
        self.assertEqual(bars[62]["c"], self.BASE + 6_200.0 + 200.0)

    def test_boundary_minute_is_never_double_counted(self) -> None:
        document = self._query()
        bars = document["bars"]
        self.assertEqual(bars[59]["v"], 4)
        self.assertEqual(sum(bar["v"] for bar in bars), 63 * 4)
        self.assertEqual(document["summary"]["total_ticks"], 63 * 4)

    def test_query_serves_live_ticks_without_any_chart_db(self) -> None:
        document = self._query(chart_db_path=self.path("absent.sqlite3"))
        bars = document["bars"]
        self.assertEqual(len(bars), 63)
        self.assertFalse(document["diagnostics"]["chart_db_available"])
        self.assertEqual(document["diagnostics"]["stored_bars"], 0)
        self.assertEqual(sum(bar["v"] for bar in bars), 63 * 4)

    def test_ineligible_quality_state_is_ignored(self) -> None:
        pending = self.path("quality/market-store.sqlite3")
        _write_market_store(
            pending,
            [
                _observation(
                    "gold-pending", self.START + timedelta(minutes=64), price=200_000_000.0
                ),
                _observation(
                    "gold-rejected",
                    self.START + timedelta(minutes=64, seconds=10),
                    price=200_000_000.0,
                    quality_state="REJECTED",
                ),
            ],
        )
        document = self._query(market_store_path=pending)
        for bar in document["bars"]:
            self.assertLess(bar["h"], 200_000_000.0)

    def test_live_tail_uses_a_per_series_cutoff(self) -> None:
        """A lagging series must not inherit another series' newer history."""

        chart_db = self.write_chart_store(
            "lagging.sqlite3",
            _minute_ticks(self.START, 56)
            + _flat_ticks(
                self.START + timedelta(minutes=59),
                4,
                304_300.0,
                series_code=engine.USDT_IRT,
            ),
        )
        document = engine.query_chart_data(
            engine.ABSHODEH_PAPER_TOMORROW,
            "1m",
            "1d",
            max_bars=5_000,
            chart_db_path=chart_db,
            market_store_path=self.market_store,
            now_utc=self.START + timedelta(minutes=63),
        )
        bars = document["bars"]
        self.assertEqual(len(bars), 63)
        self.assertEqual([bar["v"] for bar in bars[54:57]], [4, 4, 4])
        self.assertEqual(document["diagnostics"]["live_tail"]["ticks"], 28)

    def test_despiker_rejects_herat_fat_finger_in_live_tail(self) -> None:
        observations = []
        for index in range(10):
            minute = self.START + timedelta(minutes=index)
            for second in (5, 25, 45):
                observations.append(
                    _observation(
                        f"herat-{index}-{second}",
                        minute + timedelta(seconds=second),
                        instrument="USD_HERAT",
                        price=190_000.0 + index * 10.0,
                        source_code="USD_HERAT",
                    )
                )
        observations.append(
            _observation(
                "herat-typo",
                self.START + timedelta(minutes=5, seconds=30),
                instrument="USD_HERAT",
                price=62_900.0,
                source_code="USD_HERAT",
            )
        )
        store = self.path("herat-market-store/market-store.sqlite")
        _write_market_store(store, observations)
        document = engine.query_chart_data(
            engine.HERAT_PAPER_TOMORROW,
            "1m",
            "1d",
            max_bars=5_000,
            chart_db_path=self.path("no-chart.sqlite3"),
            market_store_path=store,
            now_utc=self.START + timedelta(minutes=11),
        )
        self.assertGreaterEqual(
            document["diagnostics"]["live_tail"]["rejected_spikes"], 1
        )
        self.assertGreaterEqual(
            min(bar["l"] for bar in document["bars"]), 189_000.0
        )
        self.assertLessEqual(max(bar["h"] for bar in document["bars"]), 191_000.0)
        self.assertEqual(document["summary"]["high_price"] <= 191_000.0, True)


def _flat_ticks(
    start: datetime, count: int, price: float, *, series_code: str
) -> list[tuple[str, int, float, bool, str]]:
    """Four identical ticks per minute: open == high == low == close."""

    ticks: list[tuple[str, int, float, bool, str]] = []
    for index in range(count):
        minute = start + timedelta(minutes=index)
        for second in (5, 20, 35, 50):
            moment = minute + timedelta(seconds=second)
            ticks.append((series_code, int(moment.timestamp()), price, False, "MID"))
    return ticks


class OverlayAndIndicatorTests(ChartEngineTestCase):
    START = datetime(2026, 12, 1, 20, 0, tzinfo=UTC)
    GOLD = 114_000_000.0
    XAU = 3_600.0
    HERAT = 294_600.0
    TETHER = 304_300.0

    def setUp(self) -> None:
        super().setUp()
        self.chart_db = self.write_chart_store(
            "overlays.sqlite3",
            _flat_ticks(
                self.START, 6, self.GOLD, series_code=engine.ABSHODEH_PAPER_TOMORROW
            )
            + _flat_ticks(self.START, 6, self.XAU, series_code=engine.XAUUSD)
            + _flat_ticks(
                self.START, 6, self.HERAT, series_code=engine.HERAT_PAPER_TOMORROW
            )
            + _flat_ticks(self.START, 4, self.TETHER, series_code=engine.USDT_IRT),
        )
        self.missing_store = self.path("no-market-store.sqlite3")

    def _query(self, overlay: str | None):
        return engine.query_chart_data(
            engine.ABSHODEH_PAPER_TOMORROW,
            "1m",
            "1d",
            overlay,
            max_bars=5_000,
            chart_db_path=self.chart_db,
            market_store_path=self.missing_store,
            now_utc=self.START + timedelta(minutes=7),
        )

    def test_parity_overlay_matches_gold_parity_factor(self) -> None:
        document = self._query(engine.PARITY_ABSHODEH)
        self.assertEqual(document["overlay_code"], engine.PARITY_ABSHODEH)
        self.assertEqual(
            document["overlay_label_fa"],
            engine.CHART_SERIES_SPECS[engine.PARITY_ABSHODEH]["label_fa"],
        )
        expected = round(
            self.XAU * self.HERAT * engine.MESGHAL_750_TROY_OUNCE_FACTOR, 2
        )
        self.assertEqual(len(document["overlay"]), len(document["bars"]))
        for point, bar in zip(document["overlay"], document["bars"]):
            self.assertEqual(point["t"], bar["t"])
            self.assertEqual(point["value"], expected)

    def test_usdt_overlay_carries_the_last_close_forward(self) -> None:
        document = self._query(engine.USDT_IRT)
        self.assertEqual(document["overlay_code"], engine.USDT_IRT)
        values = [point["value"] for point in document["overlay"]]
        self.assertEqual(values, [self.TETHER] * 6)

    def test_herat_overlay_points(self) -> None:
        document = self._query(engine.HERAT_PAPER_TOMORROW)
        values = [point["value"] for point in document["overlay"]]
        self.assertEqual(values, [self.HERAT] * 6)

    def test_overlay_carry_forward_tolerance(self) -> None:
        moment = int(self.START.timestamp())
        inside = [{"t": moment - engine.OVERLAY_CARRY_FORWARD_SECONDS, "c": 42.0}]
        outside = [{"t": moment - engine.OVERLAY_CARRY_FORWARD_SECONDS - 1, "c": 42.0}]
        self.assertEqual(engine.carried_values([moment], inside), [42.0])
        self.assertEqual(engine.carried_values([moment], outside), [None])
        self.assertEqual(engine.carried_values([moment], []), [None])

    def test_overlay_is_absent_by_default(self) -> None:
        document = self._query(None)
        self.assertEqual(document["overlay_code"], "NONE")
        self.assertIsNone(document["overlay_label_fa"])
        self.assertEqual(document["overlay"], [])

    def test_ema_series_is_aligned_and_causal(self) -> None:
        self.assertEqual(engine.ema_series([], 20), [])
        self.assertEqual(engine.ema_series([5.0] * 4, 20), [5.0] * 4)
        values = engine.ema_series([10.0, 20.0, 30.0], 20)
        alpha = 2.0 / 21.0
        running = 10.0
        expected = [10.0]
        for value in (20.0, 30.0):
            running += alpha * (value - running)
            expected.append(round(running, 2))
        self.assertEqual(values, expected)

    def test_bollinger_bands_use_population_deviation(self) -> None:
        upper, lower = engine.bollinger_bands([1.0, 2.0, 3.0, 4.0, 5.0])
        self.assertEqual(upper[:4], [None, None, None, None])
        self.assertEqual(lower[:4], [None, None, None, None])
        self.assertAlmostEqual(upper[4], 3.0 + 2.0 * 2**0.5, places=2)
        self.assertAlmostEqual(lower[4], 3.0 - 2.0 * 2**0.5, places=2)
        flat_upper, flat_lower = engine.bollinger_bands([7.0] * 6)
        self.assertEqual(flat_upper[4:], [7.0, 7.0])
        self.assertEqual(flat_lower[4:], [7.0, 7.0])

    def test_forecast_projection_from_gold_intel(self) -> None:
        gold_intel = {
            "status": "OK",
            "fair_value": {"nowcast_fair_price_toman": 114_207_319},
            "horizons": {
                "15m": {"pred_target_price_toman": 114_358_265},
                "2h": {"pred_target_price_toman": 114_500_000},
                "1d": {"pred_target_price_toman": 115_000_000},
                "7d": {"pred_target_price_toman": 118_000_000},
            },
        }
        last_t = int(self.START.timestamp())
        points = engine.forecast_points(
            engine.ABSHODEH_PAPER_TOMORROW, last_t, gold_intel
        )
        self.assertEqual(
            [point["horizon"] for point in points], ["nowcast", "15m", "2h", "1d"]
        )
        self.assertEqual(
            [point["label_fa"] for point in points],
            ["نرخ منصفانه مدل", "پیش‌بینی ۱۵دقیقه", "پیش‌بینی ۲ساعت", "پیش‌بینی ۱روز"],
        )
        self.assertEqual(
            [point["t"] for point in points],
            [last_t, last_t + 900, last_t + 7_200, last_t + 86_400],
        )
        self.assertEqual(points[0]["price"], 114_207_319)
        self.assertEqual(points[1]["price"], 114_358_265)

    def test_forecast_projection_requires_ok_status_and_reference_series(self) -> None:
        last_t = int(self.START.timestamp())
        stale = {"status": "STALE", "fair_value": {"nowcast_fair_price_toman": 1}}
        self.assertEqual(
            engine.forecast_points(engine.ABSHODEH_PAPER_TOMORROW, last_t, stale), []
        )
        ok = {"status": "OK", "fair_value": {"nowcast_fair_price_toman": 114_000_000}}
        self.assertEqual(engine.forecast_points(engine.HERAT_CASH, last_t, ok), [])
        self.assertEqual(
            engine.forecast_points(engine.ABSHODEH_PAPER_TOMORROW, last_t, None), []
        )
        self.assertEqual(
            engine.forecast_points(engine.ABSHODEH_PAPER_TOMORROW, None, ok), []
        )

    def test_query_document_carries_forecast_points(self) -> None:
        gold_intel = {
            "status": "OK",
            "fair_value": {"nowcast_fair_price_toman": 114_207_319},
            "horizons": {"15m": {"pred_target_price_toman": 114_358_265}},
        }
        document = engine.query_chart_data(
            engine.ABSHODEH_PAPER_TOMORROW,
            "1m",
            "1d",
            max_bars=5_000,
            chart_db_path=self.chart_db,
            market_store_path=self.missing_store,
            gold_intel=gold_intel,
            now_utc=self.START + timedelta(minutes=7),
        )
        points = document["forecast_points"]
        self.assertEqual(len(points), 2)
        self.assertEqual(points[0]["t"], document["bars"][-1]["t"])
        self.assertEqual(points[0]["price"], 114_207_319)
        self.assertEqual(points[1]["t"], document["bars"][-1]["t"] + 900)


# ---------------------------------------------------------------------------
# 4. Incremental refresh CLI (Postgres streams + SQLite fallback)
# ---------------------------------------------------------------------------


class _FakeCursor:
    """Minimal server-side cursor double: records SQL and replays fixtures."""

    def __init__(self, connection: "_FakeConnection") -> None:
        self._connection = connection
        self._rows: list[tuple] = []
        self._position = 0
        self.executed: list[tuple[str, tuple]] = []
        self.closed = False

    def execute(self, sql: str, parameters: tuple | None = None) -> None:
        self.executed.append((sql, tuple(parameters or ())))
        if "private_gold_scrubbed_offers" in sql:
            key = "scrubbed"
        elif "private_gold_offers" in sql:
            key = "live_gold"
        elif "'USD_HERAT'" in sql:
            key = "companions"
        else:  # pragma: no cover - guards a query rename
            raise AssertionError(f"unexpected SQL: {sql}")
        self._rows = list(self._connection.rows_by_query.get(key, []))
        self._position = 0
        self._connection.queries.append((key, tuple(parameters or ())))

    def fetchmany(self, size: int) -> list[tuple]:
        chunk = self._rows[self._position : self._position + size]
        self._position += len(chunk)
        return chunk

    def close(self) -> None:
        self.closed = True


class _FakeConnection:
    """Enough of a psycopg2 connection for the watermarked streaming code."""

    autocommit = False

    def __init__(self, rows_by_query: dict[str, list[tuple]]) -> None:
        self.rows_by_query = rows_by_query
        self.queries: list[tuple[str, tuple]] = []
        self.cursors: list[_FakeCursor] = []

    def cursor(self, name: str | None = None) -> _FakeCursor:
        cursor = _FakeCursor(self)
        self.cursors.append(cursor)
        return cursor


class RefreshScriptTests(ChartEngineTestCase):
    START = datetime(2026, 12, 2, 9, 0, tzinfo=UTC)

    def _rows(self) -> dict[str, list[tuple]]:
        minute = self.START
        return {
            "scrubbed": [
                (minute, "TOMORROW", "PAPER_NORMAL", "SELL", 114_050_000),
                (
                    minute + timedelta(minutes=1),
                    "TOMORROW",
                    "PAPER_NORMAL",
                    "BUY",
                    114_120_000,
                ),
                (
                    minute + timedelta(minutes=2),
                    "TOMORROW",
                    "PHYSICAL",
                    "SELL",
                    113_900_000,
                ),
            ],
            "live_gold": [
                (
                    minute + timedelta(minutes=3),
                    "TOMORROW",
                    "PAPER_SWIM",
                    "SELL",
                    114_300_000,
                )
            ],
            "companions": [
                (
                    "USD_HERAT",
                    minute + timedelta(minutes=1, seconds=5),
                    {
                        "instrument": "USD_HERAT",
                        "settlement": None,
                        "trade_form": "PAPER_NORMAL",
                        "event_type": "OFFER",
                        "side": "SELL",
                        "price_value": "294600",
                        "price_unit": "TOMAN_PER_USD",
                    },
                ),
                (
                    "USD_HERAT",
                    minute + timedelta(minutes=1, seconds=25),
                    json.dumps(
                        {
                            "instrument": "USD_HERAT",
                            "settlement": "TOMORROW",
                            "trade_form": "PAPER_NORMAL",
                            "event_type": "TRADE",
                            "side": "BUY",
                            "price_value": "294500",
                        }
                    ),
                ),
                (
                    "XAUUSD",
                    minute + timedelta(minutes=2, seconds=5),
                    {
                        "instrument": "XAUUSD",
                        "quote_kind": "MID",
                        "price_value": "3755.26",
                        "price_unit": "USD_PER_TROY_OUNCE",
                    },
                ),
                (
                    "WALLEX_PUBLIC_API",
                    minute + timedelta(minutes=3, seconds=5),
                    {
                        "instrument": "USDT_IRT",
                        "quote_kind": "BID",
                        "price_value": "304300",
                    },
                ),
                (
                    "WALLEX_PUBLIC_API",
                    minute + timedelta(minutes=3, seconds=5),
                    {
                        "instrument": "USDT_IRT",
                        "quote_kind": "ASK",
                        "price_value": "304500",
                    },
                ),
            ],
        }

    def test_postgres_streams_fill_every_series_once(self) -> None:
        db_path = self.path("postgres.sqlite3")
        writer = engine.ChartStoreWriter(db_path)
        try:
            result = refresh.refresh_from_postgres(_FakeConnection(self._rows()), writer)
            counts = dict(
                writer.connection.execute(
                    "SELECT series_code, COUNT(*) FROM minute_bars GROUP BY 1"
                ).fetchall()
            )
            trades = writer.connection.execute(
                "SELECT trade_count FROM minute_bars WHERE series_code = ?",
                (engine.HERAT_TRADES,),
            ).fetchone()[0]
            paper_trades = writer.connection.execute(
                "SELECT COALESCE(SUM(trade_count), 0) FROM minute_bars "
                "WHERE series_code = ?",
                (engine.HERAT_PAPER_TOMORROW,),
            ).fetchone()[0]
            watermarks = {
                name: engine.read_watermark(writer.connection, name)
                for name in (
                    refresh.WATERMARK_SCRUBBED_GOLD,
                    refresh.WATERMARK_LIVE_GOLD,
                    refresh.WATERMARK_HERAT_COMPANIONS,
                )
            }
            stored_names = {
                row[0]
                for row in writer.connection.execute(
                    "SELECT source_name FROM sync_watermarks"
                )
            }
        finally:
            writer.close()
        self.assertEqual(counts[engine.ABSHODEH_PAPER_TOMORROW], 2)
        self.assertEqual(counts[engine.ABSHODEH_PHYSICAL_TOMORROW], 1)
        self.assertEqual(counts[engine.ABSHODEH_SWIM_TOMORROW], 1)
        self.assertEqual(counts[engine.HERAT_PAPER_TOMORROW], 1)
        self.assertEqual(counts[engine.HERAT_TRADES], 1)
        self.assertEqual(counts[engine.XAUUSD], 1)
        self.assertEqual(counts[engine.USDT_IRT], 1)
        self.assertEqual(trades, 1)
        self.assertEqual(paper_trades, 0)
        self.assertEqual(result["bars_written"], sum(counts.values()))
        self.assertEqual(result["mode"], "postgres")
        for name, watermark in watermarks.items():
            self.assertIsNotNone(watermark, name)
        self.assertEqual(
            stored_names,
            {
                "pg_scrubbed_gold",
                "pg_live_gold",
                "pg_herat_and_companions",
            },
        )
        self.assertEqual(
            watermarks[refresh.WATERMARK_SCRUBBED_GOLD][0],
            int((self.START + timedelta(minutes=2)).timestamp()),
        )
        self.assertEqual(
            watermarks[refresh.WATERMARK_HERAT_COMPANIONS][0],
            int((self.START + timedelta(minutes=3, seconds=5)).timestamp()),
        )

    def test_second_run_reads_the_overlapping_watermark_window(self) -> None:
        db_path = self.path("watermarks.sqlite3")
        writer = engine.ChartStoreWriter(db_path)
        try:
            refresh.refresh_from_postgres(_FakeConnection(self._rows()), writer)
            before = writer.connection.execute(
                "SELECT SUM(tick_count) FROM minute_bars"
            ).fetchone()[0]
            connection = _FakeConnection(self._rows())
            second = refresh.refresh_from_postgres(connection, writer)
            after = writer.connection.execute(
                "SELECT SUM(tick_count) FROM minute_bars"
            ).fetchone()[0]
            scrub = engine.read_watermark(
                writer.connection, refresh.WATERMARK_SCRUBBED_GOLD
            )
            companions = engine.read_watermark(
                writer.connection, refresh.WATERMARK_HERAT_COMPANIONS
            )
        finally:
            writer.close()
        parameters = dict(connection.queries)
        self.assertEqual(parameters["scrubbed"][0], scrub[0] - refresh.OVERLAP_SECONDS)
        self.assertEqual(parameters["live_gold"][0], scrub[0])
        self.assertEqual(
            parameters["companions"][0], companions[0] - refresh.OVERLAP_SECONDS
        )
        self.assertEqual(second["bars_written"], 0)
        self.assertGreater(second["ticks_skipped"], 0)
        self.assertEqual(before, after)

    def test_rebuild_herat_series_strips_trades_keeps_companions(self) -> None:
        db_path = self.path("rebuild-herat.sqlite3")
        writer = engine.ChartStoreWriter(db_path)
        minute = self.START
        tick = int(minute.timestamp())
        saved_watermark = tick + 900
        try:
            # A pre-Step-2 store: an executed TRADE tick was folded into the
            # paper-tomorrow candle, plus untouched companion history.
            writer.write_ticks(
                [
                    (engine.HERAT_PAPER_TOMORROW, tick + 5, 294_000.0, False, "SELL"),
                    (engine.HERAT_PAPER_TOMORROW, tick + 25, 300_000.0, True, "BUY"),
                    (engine.HERAT_TRADES, tick + 25, 300_500.0, True, "BUY"),
                    (
                        engine.ABSHODEH_PAPER_TOMORROW,
                        tick + 5,
                        114_000_000.0,
                        False,
                        "SELL",
                    ),
                    (engine.XAUUSD, tick + 5, 3_755.0, False, "MID"),
                    (engine.USDT_IRT, tick + 5, 304_000.0, False, "MID"),
                ]
            )
            engine.write_watermark(
                writer.connection,
                refresh.WATERMARK_HERAT_COMPANIONS,
                saved_watermark,
            )
            writer.connection.commit()
            companions_before = self._rows_for(
                writer.connection,
                (
                    engine.ABSHODEH_PAPER_TOMORROW,
                    engine.XAUUSD,
                    engine.USDT_IRT,
                ),
            )
            result = refresh.rebuild_herat_series_from_postgres(
                # ``HERAT_ONLY_QUERY`` only ever returns ``USD_HERAT`` facts.
                _FakeConnection(
                    {
                        "companions": [
                            row
                            for row in self._rows()["companions"]
                            if row[0] == "USD_HERAT"
                        ]
                    }
                ),
                writer,
            )
            quote_trades = {
                code: writer.connection.execute(
                    "SELECT COALESCE(SUM(trade_count), 0) FROM minute_bars "
                    "WHERE series_code = ?",
                    (code,),
                ).fetchone()[0]
                for code in (
                    engine.HERAT_PAPER_TOMORROW,
                    engine.HERAT_PAPER_TODAY,
                    engine.HERAT_CASH,
                )
            }
            paper_row = writer.connection.execute(
                "SELECT close, tick_count, trade_count FROM minute_bars "
                "WHERE series_code = ?",
                (engine.HERAT_PAPER_TOMORROW,),
            ).fetchone()
            trades_row = writer.connection.execute(
                "SELECT close, tick_count, trade_count FROM minute_bars "
                "WHERE series_code = ?",
                (engine.HERAT_TRADES,),
            ).fetchone()
            rollup_rows = {
                (row[0], row[1]): int(row[2])
                for row in writer.connection.execute(
                    "SELECT timeframe, series_code, SUM(trade_count) FROM rollup_bars "
                    "WHERE series_code IN (?, ?) GROUP BY 1, 2",
                    (engine.HERAT_PAPER_TOMORROW, engine.HERAT_TRADES),
                ).fetchall()
            }
            companions_after = self._rows_for(
                writer.connection,
                (
                    engine.ABSHODEH_PAPER_TOMORROW,
                    engine.XAUUSD,
                    engine.USDT_IRT,
                ),
            )
            watermark = engine.read_watermark(
                writer.connection, refresh.WATERMARK_HERAT_COMPANIONS
            )
        finally:
            writer.close()
        self.assertEqual(result["mode"], "postgres_rebuild_herat")
        self.assertEqual(quote_trades, {
            engine.HERAT_PAPER_TOMORROW: 0,
            engine.HERAT_PAPER_TODAY: 0,
            engine.HERAT_CASH: 0,
        })
        self.assertEqual(paper_row, (294_600.0, 1, 0))
        self.assertEqual(trades_row, (294_500.0, 1, 1))
        self.assertEqual(rollup_rows[("5m", engine.HERAT_PAPER_TOMORROW)], 0)
        self.assertEqual(rollup_rows[("5m", engine.HERAT_TRADES)], 1)
        self.assertEqual(companions_after, companions_before)
        self.assertIsNotNone(watermark)
        self.assertEqual(watermark[0], saved_watermark)
        self.assertGreaterEqual(int(result["herat_watermark_epoch"]), saved_watermark)

    def _rows_for(self, connection: sqlite3.Connection, codes: tuple[str, ...]) -> list:
        placeholders = ", ".join("?" for _ in codes)
        return connection.execute(
            "SELECT series_code, bar_epoch, open, high, low, close, tick_count, "
            f"trade_count FROM minute_bars WHERE series_code IN ({placeholders}) "
            "ORDER BY series_code, bar_epoch",
            codes,
        ).fetchall()

    def test_rebuild_herat_flag_wires_through_run_and_cli(self) -> None:
        args = refresh.build_parser().parse_args(
            ["--rebuild-herat", "--output-db", str(self.path("cli.sqlite3"))]
        )
        self.assertTrue(args.rebuild_herat)
        self.assertFalse(refresh.build_parser().parse_args([]).rebuild_herat)
        herat_only = {
            "companions": [
                row for row in self._rows()["companions"] if row[0] == "USD_HERAT"
            ]
        }
        db_path = self.path("cli-rebuild.sqlite3")
        with mock.patch.object(
            refresh,
            "connect_market_archive",
            return_value=_FakeConnection(herat_only),
        ):
            result = refresh.run(
                output_db=db_path,
                market_store_db=self.path("unused.sqlite"),
                rebuild_herat=True,
            )
        self.assertEqual(result["status"], "OK")
        self.assertEqual(result["mode"], "postgres_rebuild_herat")
        connection = sqlite3.connect(db_path)
        try:
            paper = connection.execute(
                "SELECT close, trade_count FROM minute_bars WHERE series_code = ?",
                (engine.HERAT_PAPER_TOMORROW,),
            ).fetchone()
            trades = connection.execute(
                "SELECT close, trade_count FROM minute_bars WHERE series_code = ?",
                (engine.HERAT_TRADES,),
            ).fetchone()
        finally:
            connection.close()
        self.assertEqual(paper, (294_600.0, 0))
        self.assertEqual(trades, (294_500.0, 1))
        cli_db = self.path("cli-main.sqlite3")
        with mock.patch.object(
            refresh,
            "connect_market_archive",
            return_value=_FakeConnection(herat_only),
        ):
            exit_code = refresh.main(
                ["--rebuild-herat", "--quiet", "--output-db", str(cli_db)]
            )
        self.assertEqual(exit_code, 0)
        self.assertTrue(cli_db.exists())

    def test_market_store_fallback_rebuilds_and_is_idempotent(self) -> None:
        store = self.path("fallback/market-store.sqlite")
        observations = []
        for index in range(10):
            minute = self.START + timedelta(minutes=index)
            base = 114_000_000.0 + index * 100.0
            for second, price in ((5, base), (35, base + 200.0)):
                observations.append(
                    _observation(
                        f"fallback-{index}-{second}",
                        minute + timedelta(seconds=second),
                        price=price,
                    )
                )
        _write_market_store(store, observations)
        db_path = self.path("fallback.sqlite3")
        now = self.START + timedelta(minutes=11)
        first = refresh.run(
            output_db=db_path,
            market_store_db=store,
            market_store_only=True,
            now=now,
        )
        connection = sqlite3.connect(db_path)
        try:
            first_ticks = connection.execute(
                "SELECT SUM(tick_count) FROM minute_bars"
            ).fetchone()[0]
        finally:
            connection.close()
        second = refresh.run(
            output_db=db_path,
            market_store_db=store,
            market_store_only=True,
            now=now,
        )
        connection = sqlite3.connect(db_path)
        try:
            second_ticks = connection.execute(
                "SELECT SUM(tick_count) FROM minute_bars"
            ).fetchone()[0]
        finally:
            connection.close()
        self.assertEqual(first["mode"], "market-store")
        self.assertEqual(first["bars_written"], 10)
        self.assertEqual(first_ticks, 20)
        self.assertEqual(second["bars_written"], 0)
        self.assertEqual(second_ticks, 20)

    def test_unreachable_postgres_falls_back_to_market_store(self) -> None:
        store = self.path("fallback-only/market-store.sqlite")
        _write_market_store(
            store, [_observation("one", self.START, price=114_000_000.0)]
        )
        db_path = self.path("fallback-only.sqlite3")
        with mock.patch.object(
            refresh, "connect_market_archive", side_effect=RuntimeError("down")
        ):
            result = refresh.run(
                output_db=db_path,
                market_store_db=store,
                now=self.START + timedelta(minutes=1),
            )
        self.assertEqual(result["status"], "FALLBACK")
        self.assertEqual(result["fallback_reason"], "RuntimeError")
        self.assertEqual(result["mode"], "market-store")
        self.assertEqual(result["bars_written"], 1)

    def test_summary_document_is_chart_studio_ready(self) -> None:
        result = {
            "status": "OK",
            "mode": "postgres",
            "bars_written": 3,
            "series_counts": {"B_SERIES": 1, "A_SERIES": 2},
            "min_bar_epoch": int(self.START.timestamp()),
            "max_bar_epoch": int(self.START.timestamp()) + 60,
            "ticks_accepted": 5,
            "ticks_rejected": 1,
            "ticks_skipped": 0,
        }
        summary = refresh.summarize(
            result, elapsed_seconds=1.2345, output_db="/srv/x/charts.sqlite3"
        )
        self.assertEqual(
            set(summary),
            {
                "status",
                "schema_version",
                "mode",
                "output_db",
                "bars_written",
                "series_counts",
                "min_bar_utc",
                "max_bar_utc",
                "ticks_accepted",
                "ticks_rejected",
                "ticks_skipped",
                "elapsed_seconds",
                "fallback_reason",
            },
        )
        self.assertEqual(summary["schema_version"], engine.CHART_ENGINE_VERSION)
        self.assertEqual(summary["series_counts"], {"A_SERIES": 2, "B_SERIES": 1})
        self.assertEqual(summary["min_bar_utc"], "2026-12-02T09:00:00Z")
        self.assertEqual(summary["max_bar_utc"], "2026-12-02T09:01:00Z")
        self.assertEqual(summary["elapsed_seconds"], 1.234)

    def test_cli_defaults(self) -> None:
        parser = refresh.build_parser()
        args = parser.parse_args([])
        self.assertEqual(args.output_db, refresh.DEFAULT_OUTPUT_DB)
        self.assertEqual(args.market_store_db, refresh.DEFAULT_MARKET_STORE)
        self.assertFalse(args.market_store_only)
        self.assertEqual(args.lookback_days, refresh.DEFAULT_LOOKBACK_DAYS)
        custom = parser.parse_args(
            ["--output-db", "/x/y.sqlite3", "--market-store-only", "--quiet"]
        )
        self.assertEqual(custom.output_db, "/x/y.sqlite3")
        self.assertTrue(custom.market_store_only)
        self.assertTrue(custom.quiet)

    def test_postgres_host_resolution_prefers_the_environment(self) -> None:
        self.assertEqual(
            refresh.resolve_postgres_host({"MARKET_POSTGRES_HOST": "db.internal"}),
            "db.internal",
        )
        probe = mock.Mock(returncode=0, stdout="10.0.0.7\n")
        with mock.patch.object(refresh.subprocess, "run", return_value=probe):
            self.assertEqual(refresh.resolve_postgres_host({}), "10.0.0.7")
        failing = mock.Mock(returncode=1, stdout="")
        with mock.patch.object(refresh.subprocess, "run", return_value=failing):
            self.assertEqual(
                refresh.resolve_postgres_host({}), refresh.DEFAULT_POSTGRES_HOST
            )

    def test_market_password_file_is_required(self) -> None:
        secret_path = self.path("postgres-password")
        secret_path.write_text("unit-test-secret\n", encoding="utf-8")
        self.assertEqual(refresh.load_market_password(secret_path), "unit-test-secret")
        with self.assertRaises(RuntimeError):
            refresh.load_market_password(self.path("missing-password"))
        empty = self.path("empty-password")
        empty.write_text("\n", encoding="utf-8")
        with self.assertRaises(RuntimeError):
            refresh.load_market_password(empty)


# ---------------------------------------------------------------------------
# 7. Stage 5B: Tab 3 dashboard integration and /charts/data.json route
# ---------------------------------------------------------------------------

APP_DIR = REPO_ROOT / "apps" / "coin_rate_estimator"


def _load_live_server():
    if str(APP_DIR) not in sys.path:
        sys.path.insert(0, str(APP_DIR))
    import live_server as module  # noqa: PLC0415 - intentional late import

    return module


class _SyntheticSessions:
    """Session store stand-in so no dashboard runtime file is ever created."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = Path(db_path)

    def create_session(self, username: str) -> str:
        return "synthetic-session-token"

    def validate_session(self, token: str | None) -> str | None:
        return "operator" if token else None

    def revoke_session(self, token: str | None) -> None:
        return None


class _SyntheticGroupControl:
    def get(self) -> dict:
        return {
            "enabled": True,
            "disabled_since_utc": None,
            "changed_at_utc": None,
        }


def _charts_state() -> dict:
    return {
        "service_status": "RUNNING",
        "generated_at_utc": "2026-12-04T10:00:00Z",
        "window_start_utc": "2026-12-04T09:59:00Z",
        "window_end_utc": "2026-12-04T10:00:00Z",
        "settlements": {},
        "private_gold_intelligence": {
            "status": "OK",
            "fair_value": {"nowcast_fair_price_toman": 114_500_000},
            "horizons": {
                "15m": {"pred_target_price_toman": 114_800_000},
                "2h": {"pred_target_price_toman": 115_200_000},
            },
        },
    }


def _charts_ticks(now: datetime, *, count: int = 180) -> list[tuple]:
    """Four synthetic series, interleaved chronologically for the writer."""

    start = now - timedelta(minutes=count)
    ticks: list[tuple] = []
    for base, code in (
        (114_000_000.0, engine.ABSHODEH_PAPER_TOMORROW),
        (190_000.0, engine.HERAT_PAPER_TOMORROW),
        (188_000.0, engine.USDT_IRT),
        (4_000.0, engine.XAUUSD),
    ):
        ticks.extend(_minute_ticks(start, count, base=base, series_code=code))
    ticks.sort(key=lambda tick: (tick[1], tick[0]))
    return ticks


class _ChartsDashboardCase(ChartEngineTestCase):
    """Real dashboard handler wired to synthetic chart stores."""

    def setUp(self) -> None:
        super().setUp()
        self.live_server = _load_live_server()
        self.now = datetime.now(timezone.utc).replace(microsecond=0)
        self.chart_db = self.write_chart_store(
            "herat-abshodeh-ohlcv.sqlite3", _charts_ticks(self.now)
        )
        self.market_store = self.path("market-store.sqlite")
        self.state = _charts_state()
        for patch in (
            mock.patch.object(
                self.live_server, "DEFAULT_HERAT_GOLD_CHART_DB", self.chart_db
            ),
            mock.patch.object(
                self.live_server,
                "DEFAULT_PRIVATE_MARKET_STORE_DB",
                self.market_store,
            ),
            mock.patch.object(self.live_server, "SessionStore", _SyntheticSessions),
            mock.patch.object(self.live_server, "RUNTIME_ROOT", self.root),
        ):
            patch.start()
            self.addCleanup(patch.stop)

    def handler(self, *, token: str | None = "synthetic-session-token"):
        state_store = self.live_server.StateStore()
        state_store.set(self.state)
        handler_class = self.live_server.handler_factory(
            "/estimate",
            state_store,
            market_db=self.path("market.sqlite"),
            conversation_db=self.path("conversation.sqlite"),
            calibration_db=self.path("calibration.sqlite"),
            feedback_db=self.path("feedback.sqlite"),
            calibration_corpus_db=self.path("corpus.sqlite"),
            coin_group_staging_db=None,
            write_token=None,
            refresh_estimate=lambda: None,
            group_live_control=_SyntheticGroupControl(),
        )
        instance = handler_class.__new__(handler_class)
        instance.path = "/estimate"
        instance.headers = Message()
        instance.rfile = io.BytesIO()
        instance.wfile = io.BytesIO()
        instance.connection = mock.Mock()
        instance.close_connection = False
        instance._headers = mock.Mock()
        instance._get_session_token = lambda: token
        return instance


class DashboardChartsTabRenderingTests(_ChartsDashboardCase):
    """Tab 3 markup, visibility states, and the inline studio assets."""

    def test_unprefixed_tab_links_redirect_to_the_private_prefix(self) -> None:
        for short, full in (
            ("/gold-intelligence", "/estimate/gold-intelligence"),
            ("/charts", "/estimate/charts"),
        ):
            handler = self.handler()
            handler._redirect = mock.Mock()
            handler.path = short
            handler.do_GET()
            handler._redirect.assert_called_once_with(full)
        anonymous = self.handler(token=None)
        anonymous._redirect = mock.Mock()
        anonymous.path = "/gold-intelligence"
        anonymous.do_GET()
        anonymous._redirect.assert_called_once_with("/estimate/login")

    def test_three_workspace_tabs_exist_and_home_keeps_the_chart_panel_hidden(self) -> None:
        page = self.live_server.render_page(
            self.state,
            page="home",
            home_path="/estimate",
            gold_intel_path="/estimate/gold-intelligence",
            charts_path="/estimate/charts",
            charts_data_path="/estimate/charts/data.json",
        ).decode("utf-8")

        for tab in ("coins", "gold-intel", "charts"):
            self.assertIn(f'data-workspace-tab="{tab}"', page)
        self.assertIn('href="/estimate/charts"', page)
        self.assertIn("تب ۳ · نمودار کندل‌استیک و تکنیکال", page)
        self.assertIn("چارت زنده طلای آب‌شده و دلار هرات", page)
        self.assertIn(
            "کندل‌استیک ۱ دقیقه تا روزانه شمسی · همگام‌سازی آب‌شده، هرات، تتر و اونس",
            page,
        )
        coins_open = page.split('id="workspace-panel-coins"')[1].split(">")[0]
        gold_open = page.split('id="workspace-panel-gold-intel"')[1].split(">")[0]
        charts_open = page.split('id="workspace-panel-charts"')[1].split(">")[0]
        self.assertNotIn("hidden", coins_open)
        self.assertIn("hidden", gold_open)
        self.assertIn("hidden", charts_open)
        self.assertIn("workspace-chart-pills", page)

    def test_charts_page_activates_tab_three_and_shows_only_its_panel(self) -> None:
        page = self.live_server.render_page(
            self.state,
            page="charts",
            home_path="/estimate",
            gold_intel_path="/estimate/gold-intelligence",
            charts_path="/estimate/charts",
            charts_data_path="/estimate/charts/data.json",
        ).decode("utf-8")

        coins_open = page.split('id="workspace-panel-coins"')[1].split(">")[0]
        gold_open = page.split('id="workspace-panel-gold-intel"')[1].split(">")[0]
        charts_open = page.split('id="workspace-panel-charts"')[1].split(">")[0]
        self.assertIn("hidden", coins_open)
        self.assertIn("hidden", gold_open)
        self.assertNotIn("hidden", charts_open)

        charts_tab = page.split('data-workspace-tab="charts"')[0].rsplit("<a ", 1)[1]
        self.assertIn("is-active", charts_tab)
        coins_tab = page.split('data-workspace-tab="coins"')[0].rsplit("<a ", 1)[1]
        self.assertNotIn("is-active", coins_tab)

        self.assertIn('id="charts-studio"', page)
        self.assertIn('data-charts-autostart="1"', page)
        self.assertIn('data-chart-data-path="/estimate/charts/data.json"', page)

    def test_studio_markup_carries_every_canvas_pill_and_selector(self) -> None:
        page = self.live_server.render_page(
            self.state, page="charts", charts_path="/charts",
            charts_data_path="/charts/data.json",
        ).decode("utf-8")

        for canvas in ("abshodeh", "herat", "compare"):
            self.assertIn(f'<canvas id="chart-canvas-{canvas}"', page)
            self.assertIn(f'id="chart-hud-{canvas}"', page)
        self.assertIn('id="chart-select-abshodeh"', page)
        self.assertIn('id="chart-select-herat"', page)
        for layout in ("dual", "abshodeh", "herat", "compare"):
            self.assertIn(f'data-chart-layout="{layout}"', page)
        for timeframe in ("1m", "5m", "15m", "1h", "4h", "1d"):
            self.assertIn(f'data-chart-tf="{timeframe}"', page)
        for window in ("1d", "3d", "7d", "30d", "all"):
            self.assertIn(f'data-chart-range="{window}"', page)
        for style in ("candle", "area", "ohlc"):
            self.assertIn(f'data-chart-style="{style}"', page)
        for indicator in ("ema", "bb", "overlay"):
            self.assertIn(f'data-chart-ind="{indicator}"', page)
        self.assertIn("data-chart-reset-zoom", page)
        for code in (
            "ABSHODEH_PAPER_TOMORROW",
            "ABSHODEH_PHYSICAL_TOMORROW",
            "ABSHODEH_PHYSICAL_TODAY",
            "ABSHODEH_PAPER_TODAY",
            "ABSHODEH_SWIM_TOMORROW",
            "HERAT_PAPER_TOMORROW",
            "HERAT_PAPER_TODAY",
            "HERAT_CASH",
            "HERAT_TRADES",
        ):
            self.assertIn(f'value="{code}"', page)
            self.assertIn(engine.CHART_SERIES_SPECS[code]["label_fa"], page)
        self.assertIn("آخرین نرخ", page)
        self.assertIn("تغییر بازه", page)
        self.assertIn("حجم آفر", page)
        self.assertIn("data-workspace-tab=\"charts\"", page)

    def test_tab_two_filter_bar_links_straight_to_the_chart_studio(self) -> None:
        page = self.live_server.render_page(
            self.state, page="home", charts_path="/estimate/charts"
        ).decode("utf-8")
        self.assertIn("intel-zone-chart-link", page)
        self.assertIn("نمودار تعاملی آب‌شده و هرات ↗", page)
        link = page.split("intel-zone-chart-link")[1].split("</a>")[0]
        self.assertIn('data-workspace-tab="charts"', link)
        self.assertIn('href="/estimate/charts"', link)

    def test_rendered_page_has_no_external_urls_and_balanced_scripts(self) -> None:
        page = self.live_server.render_page(
            self.state, page="charts", charts_path="/charts",
            charts_data_path="/charts/data.json",
        ).decode("utf-8")
        self.assertNotIn("http://", page)
        self.assertNotIn("https://", page)
        self.assertEqual(page.count("<script>"), page.count("</script>"))
        self.assertIn("__heratGoldChartsBooted", page)

        fragment = self.live_server.render_page(
            self.state, estimate_fragment=True
        ).decode("utf-8")
        self.assertIn('<div id="chart-tab-pills-fragment">', fragment)


class DashboardChartsRouteTests(_ChartsDashboardCase):
    """Real ``do_GET`` requests against the dashboard handler."""

    def _get(self, path: str, *, token: str | None = "synthetic-session-token") -> dict:
        instance = self.handler(token=token)
        instance.path = path
        instance.do_GET()
        status, content_type = instance._headers.call_args.args[:2]
        return {
            "status": status,
            "content_type": content_type,
            "body": instance.wfile.getvalue(),
        }

    def test_charts_page_route_serves_the_studio_with_strict_csp_defaults(self) -> None:
        response = self._get("/estimate/charts")
        self.assertEqual(response["status"], HTTPStatus.OK)
        self.assertEqual(response["content_type"], "text/html; charset=utf-8")
        page = response["body"].decode("utf-8")
        self.assertIn('<canvas id="chart-canvas-abshodeh"', page)
        self.assertIn('<canvas id="chart-canvas-herat"', page)
        for timeframe in ("1m", "5m", "15m", "1h", "4h", "1d"):
            self.assertIn(f'data-chart-tf="{timeframe}"', page)
        for window in ("1d", "3d", "7d", "30d", "all"):
            self.assertIn(f'data-chart-range="{window}"', page)
        self.assertNotIn("http://", page)
        self.assertNotIn("https://", page)
        self.assertIn('data-chart-data-path="/estimate/charts/data.json"', page)
        self.assertNotIn(
            "hidden", page.split('id="workspace-panel-charts"')[1].split(">")[0]
        )

    def test_dual_data_route_returns_both_series_with_indicators_and_forecast(self) -> None:
        response = self._get("/estimate/charts/data.json?mode=dual&tf=5m&range=3d")
        self.assertEqual(response["status"], HTTPStatus.OK)
        self.assertEqual(response["content_type"], "application/json; charset=utf-8")
        payload = json.loads(response["body"].decode("utf-8"))
        self.assertEqual(payload["options"]["mode"], "dual")
        self.assertEqual(payload["options"]["tf"], "5m")
        for key in ("abshodeh", "herat"):
            document = payload[key]
            self.assertTrue(document["bars"], key)
            self.assertEqual(document["requested_timeframe"], "5m")
            self.assertEqual(document["timeframe"], document["effective_timeframe"])
            self.assertIn(
                document["effective_timeframe"], ("5m", "15m", "1h", "4h", "1d")
            )
            self.assertTrue(document["ema20"])
            self.assertTrue(document["ema50"])
            self.assertIn("bb_upper", document)
            self.assertIn("overlay", document)
            self.assertIn("summary", document)
            self.assertIsNotNone(document["summary"]["last_price"])
            self.assertGreater(document["summary"]["bar_count"], 0)
            self.assertTrue(document["bars"][0]["fa_dt"])
        self.assertTrue(payload["forecast_points"])
        self.assertEqual(
            [point["horizon"] for point in payload["forecast_points"]],
            ["nowcast", "15m", "2h"],
        )
        self.assertNotIn("xauusd", payload)

    def test_compare_mode_adds_the_ounce_series(self) -> None:
        response = self._get("/estimate/charts/data.json?mode=compare&tf=1h&range=7d")
        self.assertEqual(response["status"], HTTPStatus.OK)
        payload = json.loads(response["body"].decode("utf-8"))
        for key in ("abshodeh", "herat", "xauusd"):
            self.assertTrue(payload[key]["bars"], key)
        self.assertEqual(payload["options"]["mode"], "compare")
        self.assertEqual(payload["xauusd"]["series"]["unit"], "USD_PER_TROY_OUNCE")


    def test_invalid_query_parameters_fall_back_to_safe_defaults(self) -> None:
        response = self._get(
            "/estimate/charts/data.json?mode=../../etc/passwd&tf=bad"
            "&range=nope&abshodeh_series=DROP_TABLE"
            "&herat_series=%3Cscript%3E&abshodeh_overlay=SQL"
            "&herat_overlay=DROP"
        )
        self.assertEqual(response["status"], HTTPStatus.OK)
        payload = json.loads(response["body"].decode("utf-8"))
        self.assertEqual(
            payload["options"],
            {
                "mode": "dual",
                "tf": "5m",
                "range": "3d",
                "abshodeh_series": "ABSHODEH_PAPER_TOMORROW",
                "herat_series": "HERAT_PAPER_TOMORROW",
                "abshodeh_overlay": "PARITY_ABSHODEH",
                "herat_overlay": "USDT_IRT",
            },
        )
        self.assertTrue(payload["abshodeh"]["bars"])
        self.assertTrue(payload["herat"]["bars"])

    def test_unauthenticated_data_request_is_rejected_with_json(self) -> None:
        response = self._get("/estimate/charts/data.json?mode=dual", token=None)
        self.assertEqual(response["status"], HTTPStatus.UNAUTHORIZED)
        self.assertEqual(response["content_type"], "application/json; charset=utf-8")
        self.assertEqual(
            json.loads(response["body"].decode("utf-8")),
            {"error": "unauthorized"},
        )

    def test_overlay_toggle_removes_the_overlay_series(self) -> None:
        response = self._get(
            "/estimate/charts/data.json?mode=dual&tf=5m&range=3d"
            "&abshodeh_overlay=NONE&herat_overlay=NONE"
        )
        payload = json.loads(response["body"].decode("utf-8"))
        self.assertEqual(payload["abshodeh"]["overlay_code"], "NONE")
        self.assertEqual(payload["abshodeh"]["overlay"], [])
        self.assertEqual(payload["herat"]["overlay_code"], "NONE")


class ChartsStudioInlineAssetTests(unittest.TestCase):
    """The inline CSS/JS payload must be self-contained and syntactically valid."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.live_server = _load_live_server()

    def test_inline_assets_are_local_only_and_balanced(self) -> None:
        script = self.live_server.HERAT_GOLD_CHARTS_JS
        styles = self.live_server.HERAT_GOLD_CHARTS_CSS
        for payload in (script, styles):
            self.assertNotIn("http://", payload)
            self.assertNotIn("https://", payload)
            self.assertNotIn("<script", payload)
        self.assertEqual(script.count("{"), script.count("}"))
        self.assertEqual(script.count("("), script.count(")"))
        self.assertEqual(styles.count("{"), styles.count("}"))
        self.assertTrue(script.rstrip().endswith("})();"))
        self.assertIn("devicePixelRatio", script)
        self.assertIn("ResizeObserver", script)
        self.assertIn("15000", script)

    def test_node_check_accepts_the_inline_studio_script(self) -> None:
        script = self.live_server.HERAT_GOLD_CHARTS_JS
        root = Path(tempfile.mkdtemp(prefix="herat-charts-js-", dir=str(REPO_ROOT)))
        self.addCleanup(shutil.rmtree, root, True)
        script_path = root / "charts-studio.js"
        script_path.write_text(script, encoding="utf-8")
        node = shutil.which("node")
        if node:
            result = subprocess.run(
                [node, "--check", str(script_path)],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            return
        # No node available: fall back to a balanced-script extraction check.
        extracted = script_path.read_text(encoding="utf-8")
        self.assertIn("(function () {", extracted)
        self.assertIn("})();", extracted)
        self.assertEqual(extracted.count("{"), extracted.count("}"))


# ---------------------------------------------------------------------------
# 8. Stage 9: rollup_bars, true "all" archive, tail isolation and indicators
# ---------------------------------------------------------------------------


class AllRangeArchiveTests(ChartEngineTestCase):
    """``"all"`` is open-ended: it must never truncate early history."""

    START = datetime(2026, 6, 1, tzinfo=UTC)
    BASE = 100_000_000.0

    def _hourly_ticks(self, days: int) -> list[tuple]:
        ticks: list[tuple] = []
        for hour in range(days * 24):
            moment = self.START + timedelta(hours=hour)
            ticks.append(
                (
                    engine.ABSHODEH_PAPER_TOMORROW,
                    int(moment.timestamp()),
                    self.BASE + hour * 1_000.0,
                    False,
                    "SELL",
                )
            )
        return ticks

    def test_all_range_keeps_more_than_one_hundred_and_twenty_days(self) -> None:
        db_path = self.write_chart_store("stage9-all.sqlite3", self._hourly_ticks(150))
        document = engine.query_chart_data(
            engine.ABSHODEH_PAPER_TOMORROW,
            "1m",
            "all",
            max_bars=750,
            chart_db_path=db_path,
            market_store_path=self.path("missing-market-store.sqlite3"),
            now_utc=self.START + timedelta(days=151),
        )
        bars = document["bars"]
        self.assertEqual(document["timeframe"], "1d")
        self.assertGreaterEqual(len(bars), 145)
        self.assertLessEqual(len(bars), 750)
        span_days = (bars[-1]["t"] - bars[0]["t"]) / 86_400.0
        self.assertGreater(span_days, 145.0)
        self.assertEqual(
            bars[0]["t"],
            engine.bucket_epoch(int(self.START.timestamp()), "1d"),
        )
        self.assertEqual(bars[-1]["c"], self.BASE + (150 * 24 - 1) * 1_000.0)
        window = document["window"]
        self.assertTrue(window["is_full_archive"])
        self.assertGreaterEqual(window["archive_days"], 145.0)
        self.assertEqual(window["seconds"], bars[-1]["t"] - bars[0]["t"])
        self.assertTrue(window["start_utc"].startswith("2026-"))

    def test_all_range_metadata_for_fixed_ranges(self) -> None:
        db_path = self.write_chart_store("stage9-fixed.sqlite3", self._hourly_ticks(3))
        document = engine.query_chart_data(
            engine.ABSHODEH_PAPER_TOMORROW,
            "1h",
            "3d",
            max_bars=5_000,
            chart_db_path=db_path,
            market_store_path=self.path("missing-market-store.sqlite3"),
            now_utc=self.START + timedelta(days=3),
        )
        window = document["window"]
        self.assertFalse(window["is_full_archive"])
        self.assertEqual(window["seconds"], 3 * 86_400)
        self.assertEqual(window["archive_days"], 3.0)
        self.assertEqual(document["timeframe"], "1h")

    def test_effective_timeframe_scales_with_the_real_archive(self) -> None:
        self.assertEqual(
            engine.effective_timeframe("1m", "all", 750, actual_span_seconds=None),
            "4h",
        )
        self.assertEqual(
            engine.effective_timeframe(
                "1m", "all", 750, actual_span_seconds=108 * 86_400
            ),
            "4h",
        )
        self.assertEqual(
            engine.effective_timeframe(
                "1m", "all", 750, actual_span_seconds=150 * 86_400
            ),
            "1d",
        )
        self.assertEqual(engine.effective_timeframe("1m", "6h", 750), "1m")
        self.assertEqual(engine.effective_timeframe("1m", "90d", 750), "4h")
        self.assertEqual(engine.RANGE_SECONDS["all"], 0)
        self.assertEqual(engine.ALL_RANGE_FLOOR_SECONDS, 120 * 86_400)
        self.assertEqual(
            set(engine.RANGE_SECONDS),
            {"6h", "1d", "3d", "7d", "30d", "90d", "all"},
        )


class LiveTailIsolationTests(ChartEngineTestCase):
    """A weekend-silent instrument must not drag the other series back in time."""

    START = datetime(2026, 12, 4, 12, 0, tzinfo=UTC)

    def setUp(self) -> None:
        super().setUp()
        observations = []
        for minute in range(0, 34 * 60):
            moment = self.START + timedelta(minutes=minute)
            observations.append(
                _observation(
                    f"gold-{minute}", moment, price=114_000_000.0 + minute * 10.0
                )
            )
        observations.append(
            _observation(
                "ounce-open",
                self.START,
                instrument="XAUUSD",
                price=4_000.0,
                settlement="SPOT",
                trade_form="NOT_APPLICABLE",
                event_type="QUOTE",
                side="MID",
            )
        )
        self.store = self.path("isolation/market-store.sqlite")
        _write_market_store(self.store, observations)

    def test_per_series_since_limits_each_instrument_scan(self) -> None:
        now_epoch = (self.START + timedelta(minutes=34 * 60)).timestamp()
        window_start = now_epoch - 34 * 3600
        _legacy_ticks, legacy = engine.read_market_store_ticks(
            self.store,
            since_epoch=window_start,
            series_codes=[engine.ABSHODEH_PAPER_TOMORROW, engine.XAUUSD],
        )
        self.assertGreaterEqual(
            legacy["instrument_rows"]["MELTED_GOLD_PRIVATE"], 34 * 60
        )
        recent_start = now_epoch - 3600
        _ticks, isolated = engine.read_market_store_ticks(
            self.store,
            since_epoch=window_start,
            series_codes=[engine.ABSHODEH_PAPER_TOMORROW, engine.XAUUSD],
            per_series_since={
                engine.ABSHODEH_PAPER_TOMORROW: recent_start,
                engine.XAUUSD: window_start,
            },
        )
        self.assertLessEqual(isolated["instrument_rows"]["MELTED_GOLD_PRIVATE"], 61)
        self.assertLess(
            isolated["instrument_rows"]["MELTED_GOLD_PRIVATE"],
            legacy["instrument_rows"]["MELTED_GOLD_PRIVATE"],
        )
        self.assertEqual(isolated["instruments"][0], "MELTED_GOLD_PRIVATE")
        self.assertIn("XAUUSD", isolated["instruments"])
        self.assertNotIn("USD_HERAT", isolated["instruments"])
        self.assertGreater(isolated["ticks"], 0)

    def test_paxg_proxy_only_fills_real_xau_gaps(self) -> None:
        store = self.path("paxg/market-store.sqlite")
        observations = [
            _observation(
                "xau-open",
                self.START,
                instrument="XAUUSD",
                price=4_000.0,
                settlement="SPOT",
                trade_form="NOT_APPLICABLE",
                event_type="QUOTE",
                side="MID",
            ),
            _observation(
                "paxg-inside-gap",
                self.START + timedelta(minutes=30),
                instrument="PAXG_USD_PROXY",
                price=4_010.0,
                settlement="SPOT",
                trade_form="NOT_APPLICABLE",
                event_type="QUOTE",
                side="MID",
            ),
            _observation(
                "paxg-after-gap",
                self.START + timedelta(hours=3),
                instrument="PAXG_USD_PROXY",
                price=4_020.0,
                settlement="SPOT",
                trade_form="NOT_APPLICABLE",
                event_type="QUOTE",
                side="MID",
            ),
        ]
        _write_market_store(store, observations)
        ticks, diagnostics = engine.read_market_store_ticks(
            store,
            since_epoch=self.START.timestamp(),
            series_codes=[engine.XAUUSD],
        )
        prices = [tick[2] for tick in ticks if tick[0] == engine.XAUUSD]
        self.assertEqual(prices, [4_000.0, 4_020.0])
        self.assertEqual(diagnostics["xau_gap_fill_ticks"], 1)
        self.assertEqual(diagnostics["instrument_rows"]["PAXG_USD_PROXY"], 1)

    def test_query_only_reads_the_instruments_it_needs(self) -> None:
        chart_db = self.write_chart_store(
            "isolation-history.sqlite3", _minute_ticks(self.START, 30)
        )
        document = engine.query_chart_data(
            engine.ABSHODEH_PAPER_TOMORROW,
            "1m",
            "1d",
            max_bars=5_000,
            chart_db_path=chart_db,
            market_store_path=self.store,
            now_utc=self.START + timedelta(minutes=31),
        )
        live_tail = document["diagnostics"]["live_tail"]
        self.assertEqual(live_tail["instruments"], ["MELTED_GOLD_PRIVATE"])
        self.assertLessEqual(live_tail["instrument_rows"]["MELTED_GOLD_PRIVATE"], 5)
        self.assertGreaterEqual(len(document["bars"]), 30)


class Stage9IndicatorTests(unittest.TestCase):
    """SMA / VWAP / RSI / MACD are pure, aligned and bounded."""

    def test_sma_series_is_aligned_and_lagged(self) -> None:
        self.assertEqual(engine.sma_series([], 20), [])
        values = [float(index) for index in range(10)]
        sma = engine.sma_series(values, 4)
        self.assertEqual(len(sma), 10)
        self.assertEqual(sma[:3], [None, None, None])
        self.assertEqual(sma[3], 1.5)
        self.assertEqual(sma[9], 7.5)

    def test_vwap_resets_each_tehran_session(self) -> None:
        start = datetime(2026, 12, 1, 20, 0, tzinfo=UTC)
        bars = []
        for minute in range(120):
            moment = start + timedelta(minutes=minute)
            bars.append(
                {
                    "t": int(moment.timestamp()),
                    "o": 100.0,
                    "h": 101.0,
                    "l": 99.0,
                    "c": 100.0,
                    "v": 3,
                }
            )
        intraday = engine.vwap_series(bars, "5m")
        self.assertEqual(len(intraday), len(bars))
        self.assertAlmostEqual(intraday[0], 100.0, places=2)
        self.assertAlmostEqual(intraday[-1], 100.0, places=2)
        daily = engine.vwap_series(bars, "1d")
        self.assertTrue(all(value is not None for value in daily))

    def test_rsi_is_bounded_and_delayed(self) -> None:
        flat = engine.rsi_series([100.0] * 20, 14)
        self.assertEqual(len(flat), 20)
        self.assertIsNone(flat[0])
        self.assertAlmostEqual(flat[-1], 50.0, places=2)
        rising = engine.rsi_series([float(index) for index in range(40)], 14)
        self.assertIsNone(rising[13])
        self.assertIsNotNone(rising[14])
        self.assertAlmostEqual(rising[-1], 100.0, places=2)
        for value in rising:
            if value is None:
                continue
            self.assertGreaterEqual(value, 0.0)
            self.assertLessEqual(value, 100.0)

    def test_macd_returns_three_aligned_series(self) -> None:
        values = [100.0 + index * 0.5 for index in range(80)]
        macd = engine.macd_series(values)
        self.assertEqual(set(macd), {"line", "signal", "hist"})
        for key in ("line", "signal", "hist"):
            self.assertEqual(len(macd[key]), len(values))
            for value in macd[key]:
                self.assertIsNotNone(value)
        self.assertGreater(macd["line"][-1], 0.0)
        self.assertAlmostEqual(
            macd["hist"][-1], macd["line"][-1] - macd["signal"][-1], places=3
        )
        self.assertEqual(
            engine.macd_series([]), {"line": [], "signal": [], "hist": []}
        )

    def test_documents_carry_every_indicator(self) -> None:
        root = Path(tempfile.mkdtemp(prefix="stage9-indicators-", dir=str(REPO_ROOT)))
        self.addCleanup(shutil.rmtree, root, True)
        start = datetime(2026, 12, 1, 20, 0, tzinfo=UTC)
        writer = engine.ChartStoreWriter(root / "indicators.sqlite3")
        try:
            writer.write_ticks(_minute_ticks(start, 90))
        finally:
            writer.close()
        document = engine.query_chart_data(
            engine.ABSHODEH_PAPER_TOMORROW,
            "5m",
            "1d",
            max_bars=5_000,
            chart_db_path=root / "indicators.sqlite3",
            market_store_path=root / "absent.sqlite3",
            now_utc=start + timedelta(minutes=91),
        )
        bar_count = len(document["bars"])
        for key in ("sma20", "ema200", "vwap", "rsi14"):
            self.assertEqual(len(document[key]), bar_count, key)
        for key in ("line", "signal", "hist"):
            self.assertEqual(len(document["macd"][key]), bar_count, key)
        for value in document["rsi14"]:
            if value is None:
                continue
            self.assertGreaterEqual(value, 0.0)
            self.assertLessEqual(value, 100.0)


class RollupBarTests(ChartEngineTestCase):
    """``rollup_bars`` must equal ``aggregate_bars`` for every timeframe."""

    START = datetime(2026, 12, 1, 20, 0, tzinfo=UTC)

    def _rollup_rows(self, db_path: Path, timeframe: str) -> list[dict]:
        connection = sqlite3.connect(db_path)
        try:
            rows = connection.execute(
                "SELECT bar_epoch, open, high, low, close, tick_count, "
                "trade_count, buy_count, sell_count FROM rollup_bars "
                "WHERE timeframe = ? ORDER BY bar_epoch",
                (timeframe,),
            ).fetchall()
        finally:
            connection.close()
        return [
            {
                "t": int(row[0]),
                "o": float(row[1]),
                "h": float(row[2]),
                "l": float(row[3]),
                "c": float(row[4]),
                "v": int(row[5]),
                "trades": int(row[6]),
                "buys": int(row[7]),
                "sells": int(row[8]),
            }
            for row in rows
        ]

    def _minute_rows(self, db_path: Path) -> list[tuple[int, list[float]]]:
        connection = sqlite3.connect(db_path)
        try:
            rows = connection.execute(
                "SELECT bar_epoch, open, high, low, close, tick_count, "
                "trade_count, buy_count, sell_count FROM minute_bars "
                "ORDER BY bar_epoch"
            ).fetchall()
        finally:
            connection.close()
        return [
            (
                int(row[0]),
                [
                    float(row[1]),
                    float(row[2]),
                    float(row[3]),
                    float(row[4]),
                    int(row[5]),
                    int(row[6]),
                    int(row[7]),
                    int(row[8]),
                ],
            )
            for row in rows
        ]

    def _assert_parity(self, db_path: Path) -> None:
        minute_rows = self._minute_rows(db_path)
        self.assertTrue(minute_rows)
        for timeframe in engine.ROLLUP_TIMEFRAMES:
            self.assertEqual(
                self._rollup_rows(db_path, timeframe),
                engine.aggregate_bars(minute_rows, timeframe),
                timeframe,
            )

    def test_write_ticks_creates_and_maintains_every_rollup(self) -> None:
        db_path = self.path("stage9-rollup.sqlite3")
        writer = engine.ChartStoreWriter(db_path)
        try:
            writer.write_ticks(_minute_ticks(self.START, 45))
            writer.write_ticks(_minute_ticks(self.START + timedelta(minutes=45), 45))
        finally:
            writer.close()
        connection = sqlite3.connect(db_path)
        try:
            timeframes = {
                row[0]
                for row in connection.execute("SELECT DISTINCT timeframe FROM rollup_bars")
            }
        finally:
            connection.close()
        self.assertEqual(timeframes, set(engine.ROLLUP_TIMEFRAMES))
        self._assert_parity(db_path)

    def test_rebuild_rollup_bars_full_and_incremental(self) -> None:
        db_path = self.write_chart_store(
            "stage9-rebuild.sqlite3", _minute_ticks(self.START, 150)
        )
        connection = sqlite3.connect(db_path)
        try:
            connection.execute("DELETE FROM rollup_bars")
            first = engine.rebuild_rollup_bars(connection)
            connection.commit()
            self.assertEqual(set(first), set(engine.ROLLUP_TIMEFRAMES))
            self.assertGreater(first["1d"], 0)
            second = engine.rebuild_rollup_bars(
                connection,
                [engine.ABSHODEH_PAPER_TOMORROW],
                since_epoch=int((self.START + timedelta(minutes=120)).timestamp()),
            )
            connection.commit()
        finally:
            connection.close()
        self.assertLessEqual(second["5m"], first["5m"])
        self._assert_parity(db_path)

    def test_store_without_rollups_falls_back_to_aggregate(self) -> None:
        db_path = self.write_chart_store(
            "stage9-legacy.sqlite3", _minute_ticks(self.START, 30)
        )
        connection = sqlite3.connect(db_path)
        try:
            connection.execute("DROP TABLE rollup_bars")
            connection.commit()
        finally:
            connection.close()
        document = engine.query_chart_data(
            engine.ABSHODEH_PAPER_TOMORROW,
            "5m",
            "1d",
            max_bars=5_000,
            chart_db_path=db_path,
            market_store_path=self.path("missing-market-store.sqlite3"),
            now_utc=self.START + timedelta(minutes=31),
        )
        self.assertEqual(len(document["bars"]), 6)
        self.assertEqual(document["diagnostics"]["rollup_timeframes"], [])

    def test_rebuild_rollup_bars_uses_every_stored_series(self) -> None:
        db_path = self.write_chart_store(
            "stage9-multi.sqlite3",
            _minute_ticks(self.START, 10)
            + _flat_ticks(self.START, 10, 304_300.0, series_code=engine.USDT_IRT),
        )
        connection = sqlite3.connect(db_path)
        try:
            counts = engine.rebuild_rollup_bars(connection)
            connection.commit()
            codes = {
                row[0]
                for row in connection.execute("SELECT DISTINCT series_code FROM rollup_bars")
            }
        finally:
            connection.close()
        self.assertEqual(codes, {engine.ABSHODEH_PAPER_TOMORROW, engine.USDT_IRT})
        self.assertGreater(counts["5m"], 0)


class RefreshRollupCliTests(ChartEngineTestCase):
    """``--rebuild-rollups`` keeps the incremental CLI rollup-aware."""

    START = datetime(2026, 12, 1, 20, 0, tzinfo=UTC)

    def _store(self) -> Path:
        store = self.path("refresh-rollups/market-store.sqlite")
        observations = []
        for index in range(20):
            moment = self.START + timedelta(minutes=index)
            observations.append(
                _observation(f"cli-{index}", moment, price=114_000_000.0 + index * 100.0)
            )
        _write_market_store(store, observations)
        return store

    def test_cli_exposes_rebuild_rollups_flag(self) -> None:
        parser = refresh.build_parser()
        self.assertFalse(parser.parse_args([]).rebuild_rollups)
        self.assertTrue(parser.parse_args(["--rebuild-rollups"]).rebuild_rollups)

    def test_run_rebuilds_rollups_on_request(self) -> None:
        store = self._store()
        db_path = self.path("refresh-rollups.sqlite3")
        result = refresh.run(
            output_db=db_path,
            market_store_db=store,
            market_store_only=True,
            rebuild_rollups=True,
            now=self.START + timedelta(minutes=21),
        )
        self.assertEqual(result["mode"], "market-store")
        self.assertEqual(
            refresh.summarize(result, elapsed_seconds=0.1, output_db=db_path)["status"],
            "OK",
        )
        self.assertGreater(result["bars_written"], 0)
        self.assertEqual(
            set(result["rollup_bars_rebuilt"]), set(engine.ROLLUP_TIMEFRAMES)
        )
        self.assertGreater(result["rollup_bars_rebuilt"]["5m"], 0)

    def test_run_auto_builds_missing_rollups(self) -> None:
        store = self._store()
        db_path = self.path("refresh-auto.sqlite3")
        refresh.run(
            output_db=db_path,
            market_store_db=store,
            market_store_only=True,
            now=self.START + timedelta(minutes=21),
        )
        connection = sqlite3.connect(db_path)
        try:
            connection.execute("DELETE FROM rollup_bars")
            connection.commit()
        finally:
            connection.close()
        result = refresh.run(
            output_db=db_path,
            market_store_db=store,
            market_store_only=True,
            now=self.START + timedelta(minutes=22),
        )
        self.assertIn("rollup_bars_rebuilt", result)
        self.assertGreater(result["rollup_bars_rebuilt"]["1d"], 0)


class Stage9StudioMarkupTests(_ChartsDashboardCase):
    """Tab 3 markup must expose every Stage 9 control."""

    def _page(self) -> str:
        return self.live_server.render_page(
            self.state,
            page="charts",
            charts_path="/charts",
            charts_data_path="/charts/data.json",
        ).decode("utf-8")

    def test_range_style_and_indicator_pills(self) -> None:
        page = self._page()
        self.assertIn("کل تاریخچه", page)
        self.assertNotIn("۱۰۶ روزه", page)
        for code in ("6h", "1d", "3d", "7d", "30d", "90d", "all"):
            self.assertIn(f'data-chart-range="{code}"', page)
        for style in ("candle", "hollow", "heikin", "area", "ohlc"):
            self.assertIn(f'data-chart-style="{style}"', page)
        self.assertIn("کندل توخالی", page)
        self.assertIn("هیکین‌آشی", page)
        for indicator in (
            "ema",
            "ema200",
            "vwap",
            "bb",
            "rsi",
            "macd",
            "volume",
            "overlay",
            "forecast",
        ):
            self.assertIn(f'data-chart-ind="{indicator}"', page)
        self.assertIn("EMA 200", page)
        self.assertIn("RSI 14", page)
        self.assertIn("پیش‌بینی مدل", page)
        self.assertIn("۶ ساعت", page)
        self.assertIn("۳ ماه", page)

    def test_pro_tools_prefs_drawer_and_banner_exist(self) -> None:
        page = self._page()
        for attribute in (
            'data-chart-scale="linear"',
            'data-chart-scale="log"',
            'data-chart-tool="pan"',
            'data-chart-tool="ruler"',
            'data-chart-tool="hline"',
            'data-chart-zoom="in"',
            'data-chart-zoom="out"',
            'data-chart-reset-zoom="1"',
            'data-chart-snap-live="1"',
            'data-chart-pause-live="1"',
            'data-chart-refresh-now="1"',
            'data-chart-prefs-toggle="1"',
        ):
            self.assertIn(attribute, page)
        self.assertIn("خط‌کش ٪", page)
        self.assertIn("خط قیمت", page)
        self.assertIn('id="charts-prefs-drawer"', page)
        self.assertIn("data-chart-pref='theme'", page)
        self.assertIn("data-chart-pref='height'", page)
        for toggle in ("grid", "volSplit", "syncCrosshair", "lastLine"):
            self.assertIn(f"data-chart-pref='{toggle}'", page)
        self.assertIn('data-chart-prefs-reset="1"', page)
        self.assertIn('id="charts-effective-banner"', page)
        self.assertIn("کلاسیک تیره", page)
        self.assertIn("کنتراست بالا", page)

    def test_card_badges_overlay_selectors_and_actions(self) -> None:
        page = self._page()
        for kind in ("abshodeh", "herat"):
            self.assertIn(f'id="chart-span-{kind}"', page)
            self.assertIn(f'id="chart-overlay-{kind}"', page)
            self.assertIn(f'data-chart-overlay="{kind}"', page)
            self.assertIn(f'data-chart-clear-hlines="{kind}"', page)
            self.assertIn(f'data-chart-png="{kind}"', page)
            self.assertIn(f'data-chart-fullscreen="{kind}"', page)
        for code in (
            "NONE",
            "PARITY_ABSHODEH",
            "USDT_IRT",
            "XAUUSD",
            "HERAT_PAPER_TOMORROW",
            "ABSHODEH_PAPER_TOMORROW",
        ):
            self.assertIn(f'value="{code}"', page)
        self.assertIn("خروجی PNG", page)
        self.assertIn("تمام‌صفحه", page)
        self.assertIn("پاک‌سازی خطوط", page)

    def test_inline_script_is_a_zero_drop_pro_engine(self) -> None:
        script = self.live_server.HERAT_GOLD_CHARTS_JS
        for token in (
            "AbortController",
            "requestSeq",
            "clientCache",
            "requestAnimationFrame",
            "fullRange",
            "heikinBars",
            "hollow",
            "hline",
            "ruler",
            "Math.log",
            "herat_gold_charts_hlines_v1",
            "herat_gold_charts_prefs_v2",
            "toDataURL",
            "requestFullscreen",
            "devicePixelRatio",
            "ResizeObserver",
            "15000",
        ):
            self.assertIn(token, script)
        self.assertNotIn("DEFAULT_WINDOW = 220", script)
        self.assertNotIn("if (state.loading) return;", script.split("function loadCharts")[1][:200])
        self.assertEqual(script.count("{"), script.count("}"))
        self.assertEqual(script.count("("), script.count(")"))
        self.assertTrue(script.rstrip().endswith("})();"))


class Stage9ScriptSyntaxTests(unittest.TestCase):
    """``node --check`` must accept the inline Stage 9 studio script."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.live_server = _load_live_server()

    def test_node_check_passes_or_script_is_structurally_balanced(self) -> None:
        script = self.live_server.HERAT_GOLD_CHARTS_JS
        root = Path(tempfile.mkdtemp(prefix="stage9-js-", dir=str(REPO_ROOT)))
        self.addCleanup(shutil.rmtree, root, True)
        script_path = root / "charts-studio.js"
        script_path.write_text(script, encoding="utf-8")
        node = shutil.which("node")
        if node:
            result = subprocess.run(
                [node, "--check", str(script_path)],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            return
        extracted = script_path.read_text(encoding="utf-8")
        self.assertIn("(function () {", extracted)
        self.assertIn("})();", extracted)
        self.assertEqual(extracted.count("{"), extracted.count("}"))


class ChartsBundlePayloadTests(_ChartsDashboardCase):
    """The bundled query must return exactly the single-query documents."""

    def test_bundle_matches_single_query_documents(self) -> None:
        requests = [
            ("abshodeh", engine.ABSHODEH_PAPER_TOMORROW, engine.PARITY_ABSHODEH),
            ("herat", engine.HERAT_PAPER_TOMORROW, engine.USDT_IRT),
        ]
        bundle = engine.query_chart_bundle(
            requests,
            timeframe="5m",
            range_code="7d",
            chart_db_path=self.chart_db,
            market_store_path=self.market_store,
        )
        self.assertEqual(set(bundle), {"abshodeh", "herat"})
        for key, series, overlay in requests:
            single = engine.query_chart_data(
                series,
                "5m",
                "7d",
                overlay,
                chart_db_path=self.chart_db,
                market_store_path=self.market_store,
            )
            document = bundle[key]
            self.assertEqual(document["bars"], single["bars"], key)
            self.assertEqual(document["overlay"], single["overlay"], key)
            self.assertEqual(document["timeframe"], single["timeframe"], key)
            self.assertEqual(document["options"], single["options"], key)
            self.assertEqual(document["window"], single["window"], key)

    def test_payload_keeps_exactly_seven_option_keys(self) -> None:
        payload = self.live_server.build_charts_data_document(
            {"mode": "compare", "tf": "1h", "range": "7d"}
        )
        self.assertEqual(
            payload["options"],
            {
                "mode": "compare",
                "tf": "1h",
                "range": "7d",
                "abshodeh_series": "ABSHODEH_PAPER_TOMORROW",
                "herat_series": "HERAT_PAPER_TOMORROW",
                "abshodeh_overlay": "PARITY_ABSHODEH",
                "herat_overlay": "USDT_IRT",
            },
        )
        self.assertIn("xauusd", payload)
        for key in ("abshodeh", "herat", "xauusd"):
            self.assertTrue(payload[key]["bars"], key)


class _FrozenClock:
    """Freeze ``time.time`` for deterministic cache-bucket assertions."""

    def __init__(self, fixed: float) -> None:
        self.fixed = fixed

    def time(self) -> float:
        return self.fixed

    def monotonic(self) -> float:
        return time.monotonic()

    def __getattr__(self, name: str):
        return getattr(time, name)


class ChartsDataCacheTests(_ChartsDashboardCase):
    """The TTL cache must hit, must key on options, and must follow the store."""

    def test_cache_hits_and_invalidates_on_store_changes(self) -> None:
        module = self.live_server
        module.clear_charts_data_cache()
        clock = _FrozenClock(1_700_000_000.0)
        with mock.patch.object(module, "time", clock), mock.patch.object(
            module,
            "query_herat_gold_chart_bundle",
            wraps=module.query_herat_gold_chart_bundle,
        ) as bundled:
            first = module.build_charts_data_document(
                {"mode": "dual", "tf": "5m", "range": "1d"}
            )
            second = module.build_charts_data_document(
                {"mode": "dual", "tf": "5m", "range": "1d"}
            )
            self.assertEqual(bundled.call_count, 1)
            self.assertEqual(first["options"], second["options"])
            self.assertEqual(len(first["abshodeh"]["bars"]), len(second["abshodeh"]["bars"]))

            module.build_charts_data_document(
                {"mode": "dual", "tf": "15m", "range": "1d"}
            )
            self.assertEqual(bundled.call_count, 2)

            writer = engine.ChartStoreWriter(self.chart_db)
            try:
                writer.write_ticks(_minute_ticks(self.now + timedelta(minutes=1), 2))
            finally:
                writer.close()
            module.build_charts_data_document(
                {"mode": "dual", "tf": "5m", "range": "1d"}
            )
            self.assertEqual(bundled.call_count, 3)

    def test_expired_entries_are_rebuilt(self) -> None:
        module = self.live_server
        module.clear_charts_data_cache()
        clock = _FrozenClock(1_700_000_000.0)
        with mock.patch.object(module, "time", clock), mock.patch.object(
            module,
            "query_herat_gold_chart_bundle",
            wraps=module.query_herat_gold_chart_bundle,
        ) as bundled:
            module.build_charts_data_document({"mode": "dual", "tf": "5m", "range": "1d"})
            self.assertEqual(bundled.call_count, 1)
            module._CHARTS_DATA_CACHE_LOCK.acquire()
            try:
                for key, (stored_at, payload) in list(module._CHARTS_DATA_CACHE.items()):
                    module._CHARTS_DATA_CACHE[key] = (
                        stored_at - module.CHARTS_DATA_CACHE_TTL_SECONDS - 1.0,
                        payload,
                    )
            finally:
                module._CHARTS_DATA_CACHE_LOCK.release()
            module.build_charts_data_document({"mode": "dual", "tf": "5m", "range": "1d"})
            self.assertEqual(bundled.call_count, 2)
        module.clear_charts_data_cache()




# ---------------------------------------------------------------------------
# 8. Stage 9B: read-only WAL fallback, weekend parity, WAL checkpoint, gzip,
#    degraded-cache guard, and the zero-scroll Chart Studio chrome
# ---------------------------------------------------------------------------


def _wal_blocking_connect(attempts):
    """``sqlite3.connect`` stand-in that fails ``mode=ro`` on the first query.

    This reproduces the production ``ReadOnlyPaths=...`` failure exactly: the
    open itself succeeds, and ``sqlite3.OperationalError`` only surfaces when
    the first statement runs (SQLite tries to create the ``-shm`` sibling).
    """

    real_connect = sqlite3.connect

    class _ReadOnlyWalHandle:
        def __init__(self, connection):
            self._connection = connection

        def execute(self, *_args, **_kwargs):
            raise sqlite3.OperationalError("unable to open database file")

        def close(self):
            self._connection.close()

    def fake_connect(database, *args, **kwargs):
        attempts.append(str(database))
        connection = real_connect(database, *args, **kwargs)
        if "immutable=1" in str(database):
            return connection
        return _ReadOnlyWalHandle(connection)

    return fake_connect


class Stage9bReadOnlyStoreFallbackTests(ChartEngineTestCase):
    """A read-only WAL mount must fall back to ``immutable=1``, never ``None``."""

    def setUp(self) -> None:
        super().setUp()
        self.now = datetime.now(timezone.utc).replace(second=0, microsecond=0)
        self.chart_db = self.write_chart_store(
            "readonly-ohlcv.sqlite3",
            _minute_ticks(self.now - timedelta(minutes=20), 12),
        )
        self.market_store = self.path("readonly-market-store.sqlite")
        _write_market_store(
            self.market_store,
            [
                _observation(
                    f"readonly-{index}",
                    self.now - timedelta(minutes=10) + timedelta(minutes=index),
                    price=114_000_000.0 + index,
                )
                for index in range(3)
            ],
        )

    def test_chart_store_falls_back_to_immutable_readonly(self) -> None:
        attempts = []
        with mock.patch.object(
            engine.sqlite3, "connect", side_effect=_wal_blocking_connect(attempts)
        ):
            connection = engine.open_chart_store_readonly(self.chart_db)
        self.assertIsNotNone(connection)
        try:
            count = connection.execute("SELECT COUNT(*) FROM minute_bars").fetchone()[0]
        finally:
            connection.close()
        self.assertEqual(count, 12)
        self.assertEqual(len(attempts), 2)
        self.assertEqual(attempts[0], f"file:{self.chart_db}?mode=ro")
        self.assertEqual(attempts[1], f"file:{self.chart_db}?mode=ro&immutable=1")

    def test_market_store_falls_back_to_immutable_readonly(self) -> None:
        attempts = []
        with mock.patch.object(
            engine.sqlite3, "connect", side_effect=_wal_blocking_connect(attempts)
        ):
            connection = engine.open_market_store_readonly(self.market_store)
        self.assertIsNotNone(connection)
        try:
            count = connection.execute(
                "SELECT COUNT(*) FROM market_observations"
            ).fetchone()[0]
        finally:
            connection.close()
        self.assertEqual(count, 3)
        self.assertEqual(len(attempts), 2)
        self.assertIn("immutable=1", attempts[1])

    def test_direct_mode_ro_open_is_used_when_it_works(self) -> None:
        connection = engine.open_chart_store_readonly(self.chart_db)
        self.assertIsNotNone(connection)
        try:
            self.assertEqual(
                connection.execute("SELECT COUNT(*) FROM minute_bars").fetchone()[0],
                12,
            )
        finally:
            connection.close()

    def test_missing_paths_and_foreign_stores_return_none(self) -> None:
        self.assertIsNone(engine.open_chart_store_readonly(None))
        self.assertIsNone(engine.open_chart_store_readonly(self.path("absent.sqlite3")))
        empty = self.path("empty.sqlite3")
        sqlite3.connect(str(empty)).close()
        self.assertIsNone(engine.open_chart_store_readonly(empty))
        self.assertIsNone(engine.open_market_store_readonly(self.chart_db))

    def test_immutable_fallback_warns_once_about_a_non_empty_wal(self) -> None:
        Path(f"{self.chart_db}-wal").write_bytes(b"uncheckpointed-pages")
        attempts = []
        with mock.patch.object(
            engine.sqlite3, "connect", side_effect=_wal_blocking_connect(attempts)
        ):
            with self.assertLogs(engine.logger, level="WARNING") as captured:
                connection = engine.open_chart_store_readonly(self.chart_db)
            self.assertIsNotNone(connection)
            connection.close()
        self.assertEqual(len(captured.records), 1)
        self.assertIn("immutable read-only fallback", captured.output[0])




class Stage9bWeekendParityContinuityTests(ChartEngineTestCase):
    """``PARITY_ABSHODEH`` must stay continuous across a 48h XAU weekend."""

    # Friday 20:00 UTC: ``XAUUSD`` closes, Iranian melted gold keeps trading.
    START = datetime(2026, 12, 4, 20, 0, tzinfo=timezone.utc)

    def test_carry_tolerance_widens_only_for_xau_and_parity(self) -> None:
        self.assertEqual(engine.OVERLAY_CARRY_FORWARD_SECONDS, 14_400)
        self.assertEqual(engine.XAU_PARITY_CARRY_FORWARD_SECONDS, 72 * 3_600)
        self.assertEqual(
            engine._overlay_carry_tolerance(engine.XAUUSD, "5m"), 259_200.0
        )
        self.assertEqual(
            engine._overlay_carry_tolerance(engine.PARITY_ABSHODEH, "4h"), 259_200.0
        )
        self.assertEqual(
            engine._overlay_carry_tolerance(engine.USDT_IRT, "5m"), 14_400.0
        )
        self.assertEqual(
            engine._overlay_carry_tolerance(engine.USDT_IRT, "1d"), 172_800.0
        )
        self.assertEqual(
            engine._overlay_carry_tolerance(engine.HERAT_PAPER_TOMORROW, "4h"),
            28_800.0,
        )

    def test_weekend_gap_keeps_parity_non_null_on_aggregated_bars(self) -> None:
        start = int(self.START.timestamp())
        # ``XAUUSD`` prints once before the weekend; melted gold/Herat keep
        # printing every 4h right through Saturday and Sunday.
        xau = [{"t": start, "c": 4_000.0}]
        herat = [
            {"t": start + hours * 3_600, "c": 190_000.0}
            for hours in range(0, 49, 4)
        ]
        targets = [{"t": start + hours * 3_600} for hours in range(0, 49, 4)]
        points = engine.overlay_points_from_bars(
            engine.PARITY_ABSHODEH,
            targets,
            {engine.XAUUSD: xau, engine.HERAT_PAPER_TOMORROW: herat},
            timeframe="4h",
        )
        self.assertEqual(len(points), len(targets))
        self.assertTrue(all(point["value"] is not None for point in points))
        self.assertEqual(
            points[0]["value"],
            round(4_000.0 * 190_000.0 * engine.MESGHAL_750_TROY_OUNCE_FACTOR, 2),
        )
        # The previous 4h window is exactly what blanked 134/411 weekend points.
        legacy = engine.carried_values(
            [start + 48 * 3_600],
            xau,
            tolerance=engine.OVERLAY_CARRY_FORWARD_SECONDS,
        )
        self.assertEqual(legacy, [None])

    def test_weekend_tolerance_still_expires_after_three_days(self) -> None:
        start = int(self.START.timestamp())
        xau = [{"t": start, "c": 4_000.0}]
        herat = [
            {"t": start, "c": 190_000.0},
            {"t": start + 80 * 3_600, "c": 190_000.0},
        ]
        points = engine.overlay_points_from_bars(
            engine.PARITY_ABSHODEH,
            [{"t": start + 80 * 3_600}],
            {engine.XAUUSD: xau, engine.HERAT_PAPER_TOMORROW: herat},
            timeframe="4h",
        )
        self.assertEqual(points[0]["value"], None)

    def test_direct_carried_values_keeps_the_default_window(self) -> None:
        moment = int(self.START.timestamp())
        source = [{"t": moment - engine.OVERLAY_CARRY_FORWARD_SECONDS, "c": 42.0}]
        outside = [
            {"t": moment - engine.OVERLAY_CARRY_FORWARD_SECONDS - 1, "c": 42.0}
        ]
        self.assertEqual(engine.carried_values([moment], source), [42.0])
        self.assertEqual(engine.carried_values([moment], outside), [None])
        self.assertEqual(engine.carried_values([moment], []), [None])

    def test_minute_bar_overlay_path_uses_the_weekend_tolerance(self) -> None:
        start = int(self.START.timestamp())
        minute_row = [190_000.0, 190_000.0, 190_000.0, 190_000.0, 1, 0, 0, 0]
        minute_rows = {
            engine.XAUUSD: [(start, [4_000.0, 4_000.0, 4_000.0, 4_000.0, 1, 0, 0, 0])],
            engine.HERAT_PAPER_TOMORROW: [
                (start + hours * 3_600, list(minute_row))
                for hours in range(0, 49, 4)
            ],
        }
        targets = [{"t": start + hours * 3_600} for hours in range(0, 49, 4)]
        points = engine.overlay_points(
            engine.PARITY_ABSHODEH, targets, minute_rows, "4h"
        )
        self.assertEqual(len(points), len(targets))
        self.assertTrue(all(point["value"] is not None for point in points))

    def test_query_chart_data_serves_non_null_weekend_parity(self) -> None:
        start = self.START
        ticks: list[tuple] = []
        for step in range(0, 73, 4):
            moment = start + timedelta(hours=step)
            ticks.extend(
                _minute_ticks(
                    moment,
                    1,
                    base=114_000_000.0 + step * 1_000.0,
                    series_code=engine.ABSHODEH_PAPER_TOMORROW,
                )
            )
            ticks.extend(
                _minute_ticks(
                    moment,
                    1,
                    base=190_000.0 + step * 10.0,
                    series_code=engine.HERAT_PAPER_TOMORROW,
                )
            )
        ticks.extend(_minute_ticks(start, 1, base=4_000.0, series_code=engine.XAUUSD))
        ticks.sort(key=lambda tick: (tick[1], tick[0]))
        chart_db = self.write_chart_store("weekend-ohlcv.sqlite3", ticks)
        document = engine.query_chart_data(
            engine.ABSHODEH_PAPER_TOMORROW,
            "4h",
            "7d",
            engine.PARITY_ABSHODEH,
            chart_db_path=chart_db,
            market_store_path=self.path("absent-market-store.sqlite"),
            now_utc=start + timedelta(hours=73),
        )
        self.assertEqual(document["overlay_code"], engine.PARITY_ABSHODEH)
        self.assertGreaterEqual(len(document["overlay"]), 12)
        self.assertEqual(len(document["overlay"]), len(document["bars"]))
        self.assertTrue(
            all(point["value"] is not None for point in document["overlay"])
        )


class Stage9bWalCheckpointTests(ChartEngineTestCase):
    """Every writer close must truncate ``-wal`` so ``immutable=1`` sees rows."""

    START = datetime(2026, 12, 1, 10, 0, tzinfo=timezone.utc)

    def _wal_size(self, db_path: Path) -> int:
        wal = Path(f"{db_path}-wal")
        return 0 if not wal.exists() else wal.stat().st_size

    def _immutable_count(self, db_path: Path, sql: str) -> int:
        connection = sqlite3.connect(f"file:{db_path}?mode=ro&immutable=1", uri=True)
        try:
            return int(connection.execute(sql).fetchone()[0])
        finally:
            connection.close()

    def test_writer_close_checkpoints_the_wal(self) -> None:
        db_path = self.path("writer-checkpoint.sqlite3")
        writer = engine.ChartStoreWriter(db_path)
        try:
            result = writer.write_ticks(_minute_ticks(self.START, 5))
            self.assertEqual(result["bars_written"], 5)
        finally:
            writer.close()
        self.assertEqual(self._wal_size(db_path), 0)
        self.assertEqual(
            self._immutable_count(db_path, "SELECT COUNT(*) FROM minute_bars"), 5
        )

    def test_refresh_run_checkpoints_the_wal(self) -> None:
        store = self.path("wal-store/market-store.sqlite")
        observations = []
        for index in range(10):
            minute = self.START + timedelta(minutes=index)
            for second, offset in ((5, 0.0), (35, 200.0)):
                observations.append(
                    _observation(
                        f"wal-{index}-{second}",
                        minute + timedelta(seconds=second),
                        price=114_000_000.0 + index * 100.0 + offset,
                    )
                )
        _write_market_store(store, observations)
        db_path = self.path("refresh-checkpoint.sqlite3")
        result = refresh.run(
            output_db=db_path,
            market_store_db=store,
            market_store_only=True,
            now=self.START + timedelta(minutes=11),
        )
        self.assertEqual(result["bars_written"], 10)
        self.assertEqual(self._wal_size(db_path), 0)
        self.assertEqual(
            self._immutable_count(db_path, "SELECT COUNT(*) FROM minute_bars"), 10
        )
        self.assertEqual(
            self._immutable_count(
                db_path, "SELECT SUM(tick_count) FROM minute_bars"
            ),
            20,
        )

    def test_postgres_and_fallback_paths_both_truncate_the_wal(self) -> None:
        store = self.path("wal-fallback-store/market-store.sqlite")
        _write_market_store(
            store, [_observation("wal-fallback", self.START, price=114_000_000.0)]
        )
        db_path = self.path("fallback-checkpoint.sqlite3")
        with mock.patch.object(
            refresh, "connect_market_archive", side_effect=RuntimeError("down")
        ):
            result = refresh.run(
                output_db=db_path,
                market_store_db=store,
                now=self.START + timedelta(minutes=1),
            )
        self.assertEqual(result["status"], "FALLBACK")
        self.assertEqual(self._wal_size(db_path), 0)
        self.assertEqual(
            self._immutable_count(db_path, "SELECT COUNT(*) FROM minute_bars"), 1
        )

    def test_checkpoint_helper_swallows_sqlite_errors(self) -> None:
        writer = engine.ChartStoreWriter(self.path("helper-checkpoint.sqlite3"))
        try:
            writer.connection.close()
            # A closed handle must never raise out of the checkpoint helper.
            refresh.checkpoint_chart_store(writer)
        finally:
            writer.connection = mock.Mock()
            writer._owns_connection = False
            writer.close()



class Stage9bChartsDataGzipTests(_ChartsDashboardCase):
    """``/charts/data.json`` compresses itself (nginx has no gzip_proxied)."""

    DATA_PATH = "/estimate/charts/data.json?mode=dual&tf=5m&range=1d"

    def _get(self, *, accept_encoding: str | None = None) -> dict:
        instance = self.handler()
        instance.path = self.DATA_PATH
        if accept_encoding is not None:
            instance.headers["Accept-Encoding"] = accept_encoding
        instance.do_GET()
        args, kwargs = instance._headers.call_args
        return {
            "status": args[0],
            "content_type": args[1],
            "length": args[2],
            "extra_headers": dict(kwargs.get("extra_headers") or {}),
            "body": instance.wfile.getvalue(),
        }

    def test_gzip_body_is_served_when_accepted(self) -> None:
        response = self._get(accept_encoding="gzip, deflate, br")
        self.assertEqual(response["status"], HTTPStatus.OK)
        self.assertEqual(response["content_type"], "application/json; charset=utf-8")
        self.assertEqual(
            response["extra_headers"].get("Content-Encoding"), "gzip"
        )
        self.assertEqual(
            response["extra_headers"].get("Vary"), "Accept-Encoding"
        )
        self.assertEqual(response["length"], len(response["body"]))
        payload = json.loads(gzip.decompress(response["body"]).decode("utf-8"))
        self.assertIn("abshodeh", payload)
        self.assertIn("herat", payload)
        self.assertTrue(payload["abshodeh"]["bars"])

    def test_plain_json_without_accept_encoding(self) -> None:
        response = self._get()
        self.assertEqual(response["status"], HTTPStatus.OK)
        self.assertNotIn("Content-Encoding", response["extra_headers"])
        self.assertEqual(response["extra_headers"].get("Vary"), "Accept-Encoding")
        self.assertEqual(response["length"], len(response["body"]))
        payload = json.loads(response["body"].decode("utf-8"))
        self.assertIn("abshodeh", payload)

    def test_identity_encoding_is_not_compressed(self) -> None:
        response = self._get(accept_encoding="identity")
        self.assertNotIn("Content-Encoding", response["extra_headers"])
        json.loads(response["body"].decode("utf-8"))


class Stage9bDegradedCacheGuardTests(_ChartsDashboardCase):
    """A degraded (``chart_db_available=False``) payload must never be cached."""

    OPTIONS = {"mode": "dual", "tf": "5m", "range": "1d"}

    def setUp(self) -> None:
        super().setUp()
        self.live_server.clear_charts_data_cache()
        self.addCleanup(self.live_server.clear_charts_data_cache)

    def _degraded_documents(self) -> dict:
        return engine.query_chart_bundle(
            [
                ("abshodeh", engine.ABSHODEH_PAPER_TOMORROW, engine.PARITY_ABSHODEH),
                ("herat", engine.HERAT_PAPER_TOMORROW, engine.USDT_IRT),
            ],
            timeframe="5m",
            range_code="1d",
            chart_db_path=self.path("unopened.sqlite3"),
            market_store_path=self.path("unopened-market.sqlite3"),
        )

    def test_degraded_payload_is_rebuilt_while_the_store_file_exists(self) -> None:
        documents = self._degraded_documents()
        self.assertFalse(documents["abshodeh"]["diagnostics"]["chart_db_available"])
        with mock.patch.object(
            self.live_server, "query_herat_gold_chart_bundle", return_value=documents
        ) as bundled:
            first = self.live_server.build_charts_data_document(self.OPTIONS)
            second = self.live_server.build_charts_data_document(self.OPTIONS)
        self.assertEqual(bundled.call_count, 2)
        self.assertEqual(first["options"], second["options"])
        self.assertEqual(self.live_server._CHARTS_DATA_CACHE, {})

    def test_degraded_payload_is_cached_when_the_store_file_is_absent(self) -> None:
        missing = self.path("absent-chart-store.sqlite3")
        documents = self._degraded_documents()
        with mock.patch.object(
            self.live_server, "DEFAULT_HERAT_GOLD_CHART_DB", missing
        ), mock.patch.object(
            self.live_server, "query_herat_gold_chart_bundle", return_value=documents
        ) as bundled:
            self.live_server.build_charts_data_document(self.OPTIONS)
            self.live_server.build_charts_data_document(self.OPTIONS)
        self.assertEqual(bundled.call_count, 1)

    def test_healthy_payload_is_still_cached(self) -> None:
        with mock.patch.object(
            self.live_server,
            "query_herat_gold_chart_bundle",
            wraps=self.live_server.query_herat_gold_chart_bundle,
        ) as bundled:
            first = self.live_server.build_charts_data_document(self.OPTIONS)
            second = self.live_server.build_charts_data_document(self.OPTIONS)
        self.assertTrue(first["abshodeh"]["diagnostics"]["chart_db_available"])
        self.assertEqual(bundled.call_count, 1)
        self.assertEqual(len(first["abshodeh"]["bars"]), len(second["abshodeh"]["bars"]))



class Stage9bZeroScrollStudioMarkupTests(_ChartsDashboardCase):
    """Sticky dock, floating popovers, and floating HUD markup/CSS/JS."""

    def _page(self, page: str = "charts") -> str:
        return self.live_server.render_page(
            self.state,
            page=page,
            charts_path="/charts",
            charts_data_path="/charts/data.json",
        ).decode("utf-8")

    def test_sticky_dock_and_floating_popovers_exist(self) -> None:
        page = self._page()
        self.assertIn('id="charts-dock"', page)
        self.assertIn('class="charts-dock"', page)
        self.assertIn('id="charts-popover-style"', page)
        self.assertIn('id="charts-popover-indicators"', page)
        self.assertIn('id="charts-prefs-drawer"', page)
        self.assertIn('class="charts-prefs-drawer chart-popover-panel"', page)
        for name in ("style", "indicators", "prefs"):
            self.assertIn(f'data-chart-popover-toggle="{name}"', page)
        self.assertIn('data-chart-studio-fullscreen="1"', page)
        self.assertIn("تمام‌صفحه استودیو", page)
        self.assertIn('id="chart-style-active-label"', page)
        self.assertIn("سبک: ", page)
        self.assertIn('id="chart-ind-active-count"', page)
        self.assertIn("اندیکاتورها (", page)
        self.assertIn('id="charts-studio-status"', page)
        self.assertIn('id="charts-effective-banner"', page)

    def test_style_and_indicator_pills_live_inside_their_popovers(self) -> None:
        page = self._page()
        style_panel = page.split('id="charts-popover-style"')[1].split(
            "chart-popover-wrap"
        )[0]
        for style in ("candle", "hollow", "heikin", "area", "ohlc"):
            self.assertIn(f'data-chart-style="{style}"', style_panel)
        indicator_panel = page.split('id="charts-popover-indicators"')[1].split(
            "chart-popover-wrap"
        )[0]
        for indicator in (
            "ema",
            "ema200",
            "vwap",
            "bb",
            "rsi",
            "macd",
            "volume",
            "overlay",
            "forecast",
        ):
            self.assertIn(f'data-chart-ind="{indicator}"', indicator_panel)
        self.assertIn('data-chart-reset-zoom="1"', indicator_panel)
        self.assertIn("بازنشانی بزرگ‌نمایی", indicator_panel)

    def test_tall_chrome_is_gone_but_every_pill_survives(self) -> None:
        page = self._page()
        self.assertNotIn("charts-studio-head", page)
        self.assertNotIn("chart-card-kicker", page)
        self.assertNotIn("chart-card-controls", page)
        for code in ("dual", "abshodeh", "herat", "compare"):
            self.assertIn(f'data-chart-layout="{code}"', page)
        for code in ("6h", "1d", "3d", "7d", "30d", "90d", "all"):
            self.assertIn(f'data-chart-range="{code}"', page)
        for code in ("1m", "5m", "15m", "1h", "4h", "1d"):
            self.assertIn(f'data-chart-tf="{code}"', page)
        for label in ("۶ ساعت", "۲۴ ساعت", "۳ روز", "۱ هفته", "۱ ماه", "۳ ماه"):
            self.assertIn(label, page)
        self.assertIn("کل تاریخچه", page)
        self.assertNotIn("۱۰۶ روزه", page)
        for label in ("۱ دقیقه", "۵ دقیقه", "۱۵ دقیقه", "۱ ساعت", "۴ ساعت"):
            self.assertIn(label, page)
        self.assertIn("روزانه شمسی", page)
        for attribute in (
            'data-chart-scale="linear"',
            'data-chart-scale="log"',
            'data-chart-tool="pan"',
            'data-chart-tool="ruler"',
            'data-chart-tool="hline"',
            'data-chart-zoom="in"',
            'data-chart-zoom="out"',
            'data-chart-snap-live="1"',
            'data-chart-pause-live="1"',
            'data-chart-refresh-now="1"',
            'data-chart-prefs-toggle="1"',
            'data-chart-prefs-reset="1"',
        ):
            self.assertIn(attribute, page)
        for pref in (
            "theme",
            "height",
            "grid",
            "volSplit",
            "syncCrosshair",
            "lastLine",
        ):
            self.assertIn(f"data-chart-pref='{pref}'", page)
        for label in (
            "کلاسیک تیره",
            "کنتراست بالا",
            "طلایی-آبی",
            "خط‌کش ٪",
            "خط قیمت",
        ):
            self.assertIn(label, page)


    def test_hud_floats_inside_the_canvas_wrap(self) -> None:
        page = self._page()
        for kind in ("abshodeh", "herat", "compare"):
            card = page.split(f'id="chart-card-{kind}"')[1]
            wrap_index = card.find('class="chart-canvas-wrap"')
            hud_index = card.find(f'id="chart-hud-{kind}"')
            canvas_index = card.find(f'id="chart-canvas-{kind}"')
            self.assertGreater(wrap_index, -1, kind)
            self.assertGreater(hud_index, wrap_index, kind)
            self.assertGreater(canvas_index, hud_index, kind)
        self.assertLess(
            page.find('id="chart-kpi-abshodeh"'),
            page.find('class="chart-canvas-wrap"'),
        )

    def test_compact_css_dock_and_fullscreen_rules(self) -> None:
        css = self.live_server.HERAT_GOLD_CHARTS_CSS
        for rule in (
            ".charts-dock {",
            "position: sticky;",
            ".chart-popover-panel {",
            ".chart-pill.is-effective {",
            "#charts-studio:fullscreen {",
            "height: calc(100vh - 205px) !important;",
            "body.workspace-charts-active .wrap",
            "body.workspace-charts-active .dashboard-hero {",
            "body.workspace-charts-active .workspace-tab {",
            "display: inline-flex;",
            "padding: 2px 7px;",
        ):
            self.assertIn(rule, css)
        self.assertIn("@media (min-width: 1000px)", css)
        self.assertNotIn("http://", css)
        self.assertNotIn("https://", css)

    def test_charts_body_class_marks_only_the_charts_tab(self) -> None:
        charts_page = self._page("charts")
        self.assertIn('<body class="workspace-charts-active">', charts_page)
        home_page = self._page("home")
        self.assertIn("<body>", home_page)
        self.assertNotIn('<body class="workspace-charts-active">', home_page)
        coins_open = home_page.split('id="workspace-panel-coins"')[1].split(">")[0]
        charts_open = home_page.split('id="workspace-panel-charts"')[1].split(">")[0]
        self.assertNotIn("hidden", coins_open)
        self.assertIn("hidden", charts_open)

    def test_popover_and_fullscreen_javascript_contract(self) -> None:
        script = self.live_server.HERAT_GOLD_CHARTS_JS
        for token in (
            "togglePopover",
            "closeAllPopovers",
            "markEffectiveTimeframe",
            "is-effective",
            "toggleStudioFullscreen",
            "data-chart-studio-fullscreen",
            "fullscreenchange",
            "chart-popover-wrap",
            "chart-style-active-label",
            "chart-ind-active-count",
            "Escape",
        ):
            self.assertIn(token, script)
        self.assertNotIn("DEFAULT_WINDOW = 220", script)
        self.assertNotIn(
            "if (state.loading) return;", script.split("function loadCharts")[1][:200]
        )
        self.assertEqual(script.count("{"), script.count("}"))
        self.assertEqual(script.count("("), script.count(")"))
        # Exactly one click handler per popover trigger: the prefs button
        # carries both ``data-chart-prefs-toggle`` and
        # ``data-chart-popover-toggle`` and must be bound only through the
        # coordinator (a second binding would cancel its own toggle).
        self.assertEqual(
            script.count('querySelectorAll("[data-chart-popover-toggle]")'), 1
        )
        self.assertNotIn('querySelectorAll("[data-chart-prefs-toggle]")', script)
        self.assertNotIn("drawer.hidden = !drawer.hidden", script)
        command_center = self.live_server.GOLD_COMMAND_CENTER_JS
        self.assertIn(
            "document.body.classList.toggle(\"workspace-charts-active\", "
            "target === \"charts\");",
            command_center,
        )

    def test_node_check_accepts_both_inline_scripts(self) -> None:
        node = shutil.which("node")
        if not node:
            self.skipTest("node is not installed")
        root = Path(tempfile.mkdtemp(prefix="stage9b-js-", dir=str(REPO_ROOT)))
        self.addCleanup(shutil.rmtree, root, True)
        for name, source in (
            ("charts-studio.js", self.live_server.HERAT_GOLD_CHARTS_JS),
            ("command-center.js", self.live_server.GOLD_COMMAND_CENTER_JS),
        ):
            script_path = root / name
            script_path.write_text(source, encoding="utf-8")
            result = subprocess.run(
                [node, "--check", str(script_path)],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(result.returncode, 0, f"{name}: {result.stderr}")


# ---------------------------------------------------------------------------
# 10. Stage 9C: historical 15-minute forecast track beside the closing candle
# ---------------------------------------------------------------------------

PREDICTION_LEDGER_SCHEMA = """
CREATE TABLE IF NOT EXISTS private_gold_prediction_ledger (
    bar_end_epoch INTEGER NOT NULL,
    horizon TEXT NOT NULL,
    base_price_toman REAL NOT NULL,
    calibrated_pred_bps REAL NOT NULL,
    realized_bps REAL,
    PRIMARY KEY (bar_end_epoch, horizon)
)
"""

# 2026-12-05 07:30 UTC == 11:00 Tehran (the origin in the documented example).
STAGE9C_ORIGIN_EPOCH = int(datetime(2026, 12, 5, 7, 30, tzinfo=UTC).timestamp())
STAGE9C_BASE_PRICE = 111_970_000.0
STAGE9C_PRED_BPS = 12.5


def _expected_pred_price(base_price: float, pred_bps: float) -> int:
    return int(round(base_price * math.exp(pred_bps / 10_000.0)))


def _write_prediction_ledger(
    path: Path, rows: list[tuple[int, str, float, float, float | None]]
) -> Path:
    """Create/append rows in a ledger that mirrors the live estimator schema."""

    connection = sqlite3.connect(path)
    try:
        connection.execute(PREDICTION_LEDGER_SCHEMA)
        connection.executemany(
            "INSERT OR REPLACE INTO private_gold_prediction_ledger"
            " (bar_end_epoch, horizon, base_price_toman, calibrated_pred_bps,"
            " realized_bps) VALUES (?, ?, ?, ?, ?)",
            rows,
        )
        connection.commit()
    finally:
        connection.close()
    return path


class Stage9cForecast15mHistoryTests(ChartEngineTestCase):
    """The matured 15-minute prediction must sit beside its closing candle."""

    def bars(self, *, start: int, step: int, count: int) -> list[dict[str, int]]:
        return [{"t": start + index * step} for index in range(count)]

    def ledger(self, name: str = "private-gold-calibration.sqlite3") -> Path:
        return _write_prediction_ledger(
            self.path(name),
            [
                (
                    STAGE9C_ORIGIN_EPOCH,
                    "15m",
                    STAGE9C_BASE_PRICE,
                    STAGE9C_PRED_BPS,
                    None,
                )
            ],
        )

    def test_five_minute_target_lands_on_the_candle_closing_at_the_target(self) -> None:
        ledger = self.ledger()
        bars = self.bars(start=STAGE9C_ORIGIN_EPOCH, step=300, count=12)
        aligned = engine.load_forecast_15m_history(
            bars, "5m", calibration_ledger_path=ledger
        )
        self.assertEqual(len(aligned), len(bars))
        mapped = [index for index, item in enumerate(aligned) if item]
        # 11:00 -> 11:15 (target) is the ``t = 11:10`` bar (``close = 11:15``).
        self.assertEqual(mapped, [2])
        entry = aligned[2]
        self.assertIsNotNone(entry)
        self.assertEqual(int(bars[2]["t"]) + 300, entry["t"])
        self.assertEqual(entry["t"], STAGE9C_ORIGIN_EPOCH + 900)
        self.assertEqual(entry["origin_t"], STAGE9C_ORIGIN_EPOCH)
        self.assertEqual(entry["origin_fa_time"], "۱۱:۰۰")

    def test_one_minute_target_maps_to_a_single_bar_without_a_plateau(self) -> None:
        ledger = self.ledger()
        bars = self.bars(start=STAGE9C_ORIGIN_EPOCH, step=60, count=30)
        aligned = engine.load_forecast_15m_history(
            bars, "1m", calibration_ledger_path=ledger
        )
        mapped = [index for index, item in enumerate(aligned) if item]
        self.assertEqual(mapped, [14])
        self.assertEqual(int(bars[14]["t"]) + 60, STAGE9C_ORIGIN_EPOCH + 900)
        self.assertIsNone(aligned[13])
        self.assertIsNone(aligned[15])

    def test_fifteen_minute_target_lands_on_the_bucket_closing_at_the_target(self) -> None:
        ledger = self.ledger()
        bars = self.bars(start=STAGE9C_ORIGIN_EPOCH, step=900, count=8)
        aligned = engine.load_forecast_15m_history(
            bars, "15m", calibration_ledger_path=ledger
        )
        mapped = [index for index, item in enumerate(aligned) if item]
        self.assertEqual(mapped, [0])
        self.assertEqual(int(bars[0]["t"]) + 900, STAGE9C_ORIGIN_EPOCH + 900)

    def test_predicted_price_uses_the_calibrated_bps_formula(self) -> None:
        ledger = self.ledger()
        bars = self.bars(start=STAGE9C_ORIGIN_EPOCH, step=300, count=12)
        entry = [
            item
            for item in engine.load_forecast_15m_history(
                bars, "5m", calibration_ledger_path=ledger
            )
            if item
        ][0]
        self.assertEqual(
            entry["pred_price"],
            _expected_pred_price(STAGE9C_BASE_PRICE, STAGE9C_PRED_BPS),
        )
        self.assertEqual(entry["base_price"], int(round(STAGE9C_BASE_PRICE)))
        self.assertEqual(entry["pred_bps"], STAGE9C_PRED_BPS)
        self.assertEqual(
            set(entry),
            {"t", "origin_t", "origin_fa_time", "pred_price", "base_price", "pred_bps"},
        )

    def test_herat_series_never_reads_the_ledger(self) -> None:
        ledger = self.ledger()
        bars = self.bars(start=STAGE9C_ORIGIN_EPOCH, step=300, count=12)
        self.assertEqual(
            engine.load_forecast_15m_history(
                bars,
                "5m",
                series_code=engine.HERAT_PAPER_TOMORROW,
                calibration_ledger_path=ledger,
            ),
            [],
        )

    def test_missing_corrupt_or_wrong_schema_ledger_fails_open(self) -> None:
        bars = self.bars(start=STAGE9C_ORIGIN_EPOCH, step=300, count=12)
        self.assertEqual(
            engine.load_forecast_15m_history(
                bars, "5m", calibration_ledger_path=self.path("absent.sqlite3")
            ),
            [],
        )
        corrupt = self.path("corrupt.sqlite3")
        corrupt.write_bytes(b"not a sqlite database at all")
        self.assertEqual(
            engine.load_forecast_15m_history(bars, "5m", calibration_ledger_path=corrupt),
            [],
        )
        other = self.path("other.sqlite3")
        connection = sqlite3.connect(other)
        try:
            connection.execute("CREATE TABLE unrelated (id INTEGER)")
            connection.commit()
        finally:
            connection.close()
        self.assertEqual(
            engine.load_forecast_15m_history(bars, "5m", calibration_ledger_path=other),
            [],
        )
        self.assertEqual(engine.load_forecast_15m_history([], "5m"), [])

    def test_unmatured_or_other_horizon_rows_are_ignored(self) -> None:
        ledger = _write_prediction_ledger(
            self.path("future.sqlite3"),
            [
                (STAGE9C_ORIGIN_EPOCH + 3_600, "15m", STAGE9C_BASE_PRICE, 0.0, None),
                (STAGE9C_ORIGIN_EPOCH, "2h", STAGE9C_BASE_PRICE, 0.0, None),
            ],
        )
        bars = self.bars(start=STAGE9C_ORIGIN_EPOCH, step=300, count=12)
        self.assertEqual(
            engine.load_forecast_15m_history(bars, "5m", calibration_ledger_path=ledger),
            [],
        )

    def test_calibration_ledger_path_resolution_order(self) -> None:
        explicit = self.path("explicit.sqlite3")
        self.assertEqual(engine.resolve_calibration_ledger_path(explicit), explicit)
        with mock.patch.dict(
            os.environ,
            {engine.CALIBRATION_LEDGER_ENV: str(self.path("env.sqlite3"))},
        ):
            self.assertEqual(
                engine.resolve_calibration_ledger_path(), self.path("env.sqlite3")
            )
        with mock.patch.dict(os.environ, {engine.CALIBRATION_LEDGER_ENV: ""}):
            self.assertEqual(
                engine.resolve_calibration_ledger_path(),
                engine.DEFAULT_CALIBRATION_LEDGER_PATH,
            )


class Stage9cChartsDataDocumentTests(_ChartsDashboardCase):
    """``/charts/data.json`` carries the aligned history and follows ledger writes."""

    OPTIONS = {"mode": "dual", "tf": "5m", "range": "1d"}

    def setUp(self) -> None:
        super().setUp()
        self.live_server.clear_charts_data_cache()
        self.addCleanup(self.live_server.clear_charts_data_cache)
        self.calibration_ledger = _write_prediction_ledger(
            self.path("private-gold-calibration.sqlite3"), []
        )

    def _bump_mtime(self) -> None:
        info = self.calibration_ledger.stat()
        os.utime(
            self.calibration_ledger,
            ns=(info.st_atime_ns, info.st_mtime_ns + 5_000_000_000),
        )

    def _ledger_rows(self, bars: list[dict], count: int) -> list[tuple]:
        rows = []
        for bar in bars[2 : 2 + count]:
            origin = int(bar["t"]) + 300 - 900
            rows.append((origin, "15m", float(bar["c"]), 9.0, None))
        return rows

    def test_abshodeh_document_carries_the_history_track(self) -> None:
        payload = self.live_server.build_charts_data_document(
            self.OPTIONS, calibration_ledger_path=self.calibration_ledger
        )
        document = payload["abshodeh"]
        self.assertIn("forecast_15m_history", document)
        self.assertEqual(document["forecast_15m_history"], [])
        self.assertEqual(len(payload["options"]), 7)
        self.assertIn("forecast_15m_history", payload["herat"])

    def test_ttl_cache_invalidates_when_the_calibration_ledger_changes(self) -> None:
        module = self.live_server
        clock = _FrozenClock(1_700_000_000.0)
        with mock.patch.object(module, "time", clock), mock.patch.object(
            module,
            "query_herat_gold_chart_bundle",
            wraps=module.query_herat_gold_chart_bundle,
        ) as bundled:
            first = module.build_charts_data_document(
                self.OPTIONS, calibration_ledger_path=self.calibration_ledger
            )
            second = module.build_charts_data_document(
                self.OPTIONS, calibration_ledger_path=self.calibration_ledger
            )
            self.assertEqual(bundled.call_count, 1)
            self.assertEqual(first["abshodeh"]["forecast_15m_history"], [])
            self.assertEqual(second["abshodeh"]["forecast_15m_history"], [])

            bars = first["abshodeh"]["bars"]
            _write_prediction_ledger(
                self.calibration_ledger, self._ledger_rows(bars, 5)
            )
            self._bump_mtime()
            third = module.build_charts_data_document(
                self.OPTIONS, calibration_ledger_path=self.calibration_ledger
            )
        self.assertEqual(bundled.call_count, 2)
        history = third["abshodeh"]["forecast_15m_history"]
        self.assertEqual(len(history), len(bars))
        entries = [
            (index, item) for index, item in enumerate(history) if item is not None
        ]
        self.assertEqual(len(entries), 5)
        for index, item in entries:
            self.assertEqual(int(bars[index]["t"]) + 300, item["t"])
            self.assertEqual(item["origin_t"] + 900, item["t"])
            self.assertGreater(item["pred_price"], 0)
        self.assertTrue(
            all(item is None for item in third["herat"]["forecast_15m_history"])
        )

    def test_rendered_page_carries_the_history_overlay_without_external_urls(self) -> None:
        page = self.live_server.render_page(
            self.state,
            page="charts",
            charts_path="/charts",
            charts_data_path="/charts/data.json",
        ).decode("utf-8")
        for token in (
            "forecast15mHistory",
            "drawForecast15mHistory",
            "پیش‌بینی ۱۵د قبل",
            "خطای مدل",
        ):
            self.assertIn(token, page)
        self.assertNotIn("http://", page)
        self.assertNotIn("https://", page)
        self.assertEqual(page.count("<script>"), page.count("</script>"))


class Stage9cChartsStudioHistoryScriptTests(unittest.TestCase):
    """The inline studio script stays dependency-free and syntactically valid."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.live_server = _load_live_server()

    def test_script_ships_the_historical_forecast_track(self) -> None:
        script = self.live_server.HERAT_GOLD_CHARTS_JS
        for token in (
            "forecast15mHistory",
            "drawForecast15mHistory",
            "پیش‌بینی ۱۵د قبل",
            "میانگین خطا",
            "دقت جهت",
            "خطای مدل",
        ):
            self.assertIn(token, script)
        self.assertNotIn("http://", script)
        self.assertNotIn("https://", script)
        self.assertEqual(script.count("{"), script.count("}"))

    def test_node_check_accepts_the_history_overlay(self) -> None:
        node = shutil.which("node")
        if not node:
            self.skipTest("node is not installed")
        root = Path(tempfile.mkdtemp(prefix="stage9c-js-", dir=str(REPO_ROOT)))
        self.addCleanup(shutil.rmtree, root, True)
        script_path = root / "charts-studio.js"
        script_path.write_text(self.live_server.HERAT_GOLD_CHARTS_JS, encoding="utf-8")
        result = subprocess.run(
            [node, "--check", str(script_path)],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)


class ConditionalOfferFilterTests(ChartEngineTestCase):
    """Ensure conditional offers never enter live gold candles or hot fallback."""

    START = datetime(2026, 12, 10, 18, 29, tzinfo=UTC)

    def test_live_gold_query_excludes_conditional_market_fact(self) -> None:
        sql = refresh.LIVE_GOLD_QUERY
        self.assertIn("CONDITIONAL_MARKET_FACT", sql)
        self.assertIn("NOT ('CONDITIONAL_MARKET_FACT'", sql)
        self.assertNotIn("private_gold_scrubbed_offers", sql)

    def test_read_market_store_ticks_skips_conditional_rows(self) -> None:
        store_path = self.path("hot-cond.sqlite3")
        con = sqlite3.connect(str(store_path))
        con.execute(
            """
            CREATE TABLE market_observations (
                id INTEGER PRIMARY KEY,
                instrument TEXT,
                event_time_utc TEXT,
                price_num REAL,
                settlement_term TEXT,
                trade_form TEXT,
                event_type TEXT,
                side TEXT,
                quality_state TEXT,
                is_conditional INTEGER DEFAULT 0
            )
            """
        )
        t0 = "2026-12-15T10:00:10Z"
        t1 = "2026-12-15T10:00:20Z"
        con.executemany(
            "INSERT INTO market_observations VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                (1, "MELTED_GOLD_PRIVATE", t0, 108_000_000.0, "TOMORROW", "PHYSICAL", "OFFER", "BUY", "ELIGIBLE", 0),
                (2, "MELTED_GOLD_PRIVATE", t1, 107_100_000.0, "TOMORROW", "PHYSICAL", "OFFER", "SELL", "ELIGIBLE", 1),
            ],
        )
        con.commit()
        con.close()
        ticks, diag = engine.read_market_store_ticks(
            store_path,
            since_epoch=datetime(2026, 12, 15, 9, 55, tzinfo=UTC).timestamp(),
            until_epoch=datetime(2026, 12, 15, 10, 5, tzinfo=UTC).timestamp(),
        )
        self.assertEqual(diag["rows"], 1)
        self.assertEqual(len(ticks), 1)
        self.assertEqual(ticks[0][0], engine.ABSHODEH_PHYSICAL_TOMORROW)
        self.assertEqual(ticks[0][2], 108_000_000.0)

    def test_rebuild_live_gold_replaces_only_post_scrub_melted_bars(self) -> None:
        db_path = self.path("rebuild-live-gold.sqlite3")
        writer = engine.ChartStoreWriter(db_path)
        t_pre = int(self.START.timestamp())
        t_scrub_wm = t_pre + 60  # 18:30:00 UTC
        t_post = t_scrub_wm + 120  # 18:32:00 UTC
        try:
            writer.write_ticks(
                [
                    (engine.ABSHODEH_PHYSICAL_TOMORROW, t_pre + 5, 107_500_000.0, False, "BUY"),
                    (engine.ABSHODEH_PHYSICAL_TOMORROW, t_scrub_wm + 5, 107_600_000.0, False, "BUY"),
                    # Contaminated post-scrub bar that must be wiped
                    (engine.ABSHODEH_PHYSICAL_TOMORROW, t_post + 5, 101_000_000.0, False, "SELL"),
                    # Companion series that must remain untouched
                    (engine.HERAT_PAPER_TOMORROW, t_post + 5, 294_000.0, False, "BUY"),
                    (engine.XAUUSD, t_post + 5, 3_755.0, False, "MID"),
                ]
            )
            engine.write_watermark(writer.connection, refresh.WATERMARK_SCRUBBED_GOLD, t_scrub_wm)
            # Simulate existing high live-gold watermark that MUST be reset on rebuild
            engine.write_watermark(writer.connection, refresh.WATERMARK_LIVE_GOLD, t_post + 3600)
            writer.connection.commit()

            clean_dt = datetime.fromtimestamp(t_post + 15, tz=UTC)
            conn = _FakeConnection(
                {
                    "live_gold": [
                        (clean_dt, "TOMORROW", "PHYSICAL", "BUY", 107_900_000),
                    ]
                }
            )
            res = refresh.rebuild_live_gold_from_postgres(conn, writer)
            self.assertEqual(res["mode"], "postgres_rebuild_live_gold")
            self.assertEqual(conn.queries[0][0], "live_gold")

            # Pre-scrub and boundary minute untouched
            pre_rows = writer.connection.execute(
                "SELECT bar_epoch, close FROM minute_bars WHERE series_code = ? AND bar_epoch <= ? ORDER BY bar_epoch",
                (engine.ABSHODEH_PHYSICAL_TOMORROW, t_scrub_wm),
            ).fetchall()
            self.assertEqual(pre_rows, [(t_pre, 107_500_000.0), (t_scrub_wm, 107_600_000.0)])

            # Post-scrub bar replaced with clean row
            post_rows = writer.connection.execute(
                "SELECT bar_epoch, close FROM minute_bars WHERE series_code = ? AND bar_epoch > ? ORDER BY bar_epoch",
                (engine.ABSHODEH_PHYSICAL_TOMORROW, t_scrub_wm),
            ).fetchall()
            self.assertEqual(post_rows, [(t_post, 107_900_000.0)])

            # Companion series untouched
            hr_rows = writer.connection.execute(
                "SELECT bar_epoch, close FROM minute_bars WHERE series_code = ?",
                (engine.HERAT_PAPER_TOMORROW,),
            ).fetchall()
            self.assertEqual(hr_rows, [(t_post, 294_000.0)])
            self.assertEqual(
                engine.read_watermark(writer.connection, refresh.WATERMARK_SCRUBBED_GOLD)[0],
                t_scrub_wm,
            )
        finally:
            writer.close()


if __name__ == "__main__":  # pragma: no cover - unittest entry point
    unittest.main()

