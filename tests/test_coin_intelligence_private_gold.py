"""Offline tests for the private melted-gold normalization rules."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
import tempfile
import unittest

from core.market_intelligence.market_store import (
    connect_market_store,
    initialize_market_store,
)
from core.market_intelligence.market_snapshot import build_market_snapshot
from core.market_intelligence.private_gold import (
    PrivateGoldOfferInput,
    ingest_private_gold_offer,
    parse_private_gold_offer,
    private_gold_observations,
    refresh_private_gold_paper_minute,
)


class PrivateGoldParserTests(unittest.TestCase):
    def source(self, text: str, **changes: object) -> PrivateGoldOfferInput:
        values: dict[str, object] = {
            "source_event_id": "private-test-1",
            "published_at_utc": "2026-08-04T10:00:05Z",
            "available_at_utc": "2026-08-04T10:01:00Z",
            "text": text,
        }
        values.update(changes)
        return PrivateGoldOfferInput(**values)  # type: ignore[arg-type]

    def test_with_havale_without_day_is_paper_tomorrow(self) -> None:
        parsed = parse_private_gold_offer(
            self.source("80,300,000 فروش 5 تا باحواله")
        )

        self.assertIsNotNone(parsed)
        assert parsed is not None
        self.assertEqual(
            (parsed.trade_form, parsed.settlement_term, parsed.paper_variant),
            ("PAPER_NORMAL", "TOMORROW", "NORMAL"),
        )

    def test_bare_day_is_paper_today_and_not_physical(self) -> None:
        parsed = parse_private_gold_offer(
            self.source("80,300,000 فروشروز 5 تا")
        )

        self.assertIsNotNone(parsed)
        assert parsed is not None
        self.assertEqual(
            (parsed.trade_form, parsed.settlement_term),
            ("PAPER_NORMAL", "TODAY"),
        )

    def test_physical_markers_are_explicit_and_preserve_tomorrow(self) -> None:
        today = parse_private_gold_offer(
            self.source("80,300,000 خرید 5 تا نقد حاضر")
        )
        tomorrow = parse_private_gold_offer(
            self.source("80,300,000 فروش 5 تا بدون حواله")
        )

        self.assertEqual((today.trade_form, today.settlement_term), ("PHYSICAL", "TODAY"))
        self.assertEqual((tomorrow.trade_form, tomorrow.settlement_term), ("PHYSICAL", "TOMORROW"))

    def test_ordinary_description_is_not_treated_as_a_condition(self) -> None:
        parsed = parse_private_gold_offer(
            self.source("80,300,000 فروش 5 تا نقد حاضر توضیحات: تحویل تهران")
        )

        self.assertIsNotNone(parsed)
        assert parsed is not None
        self.assertFalse(parsed.is_conditional)
        self.assertEqual(parsed.condition_class, "NON_CONDITIONAL_NOTE")
        self.assertTrue(parsed.has_description)
        observations = private_gold_observations(
            self.source("80,300,000 فروش 5 تا نقد حاضر توضیحات: تحویل تهران")
        )
        self.assertFalse(observations[0].is_conditional)
        attributes_json = observations[0].normalized().attributes_json
        self.assertIn('"condition_class":"NON_CONDITIONAL_NOTE"', attributes_json)
        self.assertNotIn("تهران", attributes_json)

    def test_description_amount_does_not_override_the_headline_offer_price(self) -> None:
        parsed = parse_private_gold_offer(
            self.source(
                "94,250,000 خرید نقد حاضر 1 تا\n"
                "توضیحات: ۶.۶۰۰.۰۰۰.۰۰۰ تومن"
            )
        )

        self.assertIsNotNone(parsed)
        assert parsed is not None
        self.assertEqual(parsed.price_toman, 94_250_000)
        self.assertEqual((parsed.side, parsed.quantity), ("BUY", 1))

    def test_real_payment_condition_and_ambiguous_payment_note_are_gated(self) -> None:
        confirmed = parse_private_gold_offer(
            self.source(
                "80,300,000 فروش 5 تا نقد حاضر توضیحات: فقط یک فقره فیش تا ساعت 12"
            )
        )
        ambiguous = parse_private_gold_offer(
            self.source("80,300,000 فروش 5 تا نقد حاضر توضیحات: فیش همراه")
        )

        self.assertIsNotNone(confirmed)
        self.assertIsNotNone(ambiguous)
        assert confirmed is not None and ambiguous is not None
        self.assertEqual((confirmed.is_conditional, confirmed.condition_class), (True, "CONFIRMED"))
        self.assertEqual(confirmed.conditional_reason, "ONE_PAYMENT_SLIP")
        self.assertEqual((ambiguous.is_conditional, ambiguous.condition_class), (True, "AMBIGUOUS"))
        self.assertEqual(ambiguous.conditional_reason, "AMBIGUOUS_PAYMENT_NOTE")

    def test_unmarked_offer_abstains_instead_of_guessing_physical(self) -> None:
        self.assertIsNone(parse_private_gold_offer(self.source("80,300,000 فروش 5 تا")))

    def test_edit_time_is_trade_time_and_price_remains_toman(self) -> None:
        observations = private_gold_observations(
            self.source(
                "80,300,000 فروش 5 تا با حواله",
                edited_at_utc="2026-08-04T10:02:00Z",
                trade_detected_at_utc="2026-08-04T10:04:00Z",
                trade_status="FULL",
            )
        )

        self.assertEqual([item.event_type for item in observations], ["OFFER", "TRADE"])
        self.assertEqual(str(observations[0].price), "80300000")
        self.assertEqual(str(observations[1].event_time_utc), "2026-08-04T10:02:00Z")
        self.assertEqual(observations[1].quantity, 5)

    def test_partial_without_quantity_does_not_become_a_full_trade(self) -> None:
        observations = private_gold_observations(
            self.source(
                "80,300,000 فروش 5 تا با حواله",
                edited_at_utc="2026-08-04T10:02:00Z",
                trade_status="PARTIAL",
            )
        )

        self.assertEqual([item.event_type for item in observations], ["OFFER"])

    def test_edit_without_verifier_is_not_trade_evidence(self) -> None:
        observations = private_gold_observations(
            self.source(
                "80,300,000 فروش 5 تا با حواله",
                edited_at_utc="2026-08-04T10:02:00Z",
            )
        )

        self.assertEqual([item.event_type for item in observations], ["OFFER"])

    def test_explicit_no_trade_overrides_an_edit(self) -> None:
        observations = private_gold_observations(
            self.source(
                "80,300,000 فروش 5 تا با حواله",
                edited_at_utc="2026-08-04T10:02:00Z",
                trade_status="NONE",
            )
        )

        self.assertEqual([item.event_type for item in observations], ["OFFER"])

    def test_physical_3level_settlements_calendar_and_conditions(self) -> None:
        # Arabic chars + typos + shorthand پسفردا / پس / مال روز / حاضر / swaps / conditions
        tue = "2026-12-15T10:00:00Z"  # Tue 13:30 Tehran
        wed = "2026-12-16T10:00:00Z"  # Wed 13:30 Tehran
        thu = "2026-12-17T10:00:00Z"  # Thu 13:30 Tehran
        fri = "2026-12-18T10:00:00Z"  # Fri 13:30 Tehran

        # Shorthand پس & پسفردا
        pas_short = parse_private_gold_offer(
            self.source("108,250,000 فروش بی حواله فردا 1 تا\nتوضیحات ❗️ : ۵۰۰ گ پس", published_at_utc=fri)
        )
        assert pas_short is not None
        self.assertEqual((pas_short.trade_form, pas_short.settlement_term, pas_short.is_conditional), ("PHYSICAL", "DAY_AFTER_TOMORROW", False))

        pas_joined = parse_private_gold_offer(
            self.source("108,450,000 خرید بی حواله فردا 1 تا\nتوضیحات ❗️ : ۵۰۰ گرم پسفردا", published_at_utc=fri)
        )
        assert pas_joined is not None
        self.assertEqual((pas_joined.trade_form, pas_joined.settlement_term, pas_joined.is_conditional), ("PHYSICAL", "DAY_AFTER_TOMORROW", False))

        # Iran weekday resolution + Arabic/typo normalization
        tue_sat = parse_private_gold_offer(
            self.source("108,200,000 خرید بی حواله فردا 1 تا\nتوضیحات ❗️ : 700گ شمبه", published_at_utc=tue)
        )
        assert tue_sat is not None
        self.assertEqual((tue_sat.settlement_term, tue_sat.is_conditional), ("DAY_AFTER_TOMORROW", False))

        wed_sat = parse_private_gold_offer(
            self.source("109,200,000 فروش بی حواله فردا 1 تا\nتوضیحات ❗️ : 500 گرم شنیه", published_at_utc=wed)
        )
        assert wed_sat is not None
        self.assertEqual((wed_sat.settlement_term, wed_sat.is_conditional), ("TOMORROW", False))

        wed_sun = parse_private_gold_offer(
            self.source("109,400,000 خرید بی حواله فردا 1 تا\nتوضیحات ❗️ : ۵۰۰ گرم يكشنبه", published_at_utc=wed)
        )
        assert wed_sun is not None
        self.assertEqual((wed_sun.settlement_term, wed_sun.is_conditional), ("DAY_AFTER_TOMORROW", False))

        wed_thu = parse_private_gold_offer(
            self.source("109,150,000 فروش بی حواله فردا 1 تا\nتوضیحات ❗️ : پنجشنبه", published_at_utc=wed)
        )
        assert wed_thu is not None
        self.assertEqual((wed_thu.settlement_term, wed_thu.is_conditional, wed_thu.conditional_reason), ("TOMORROW", True, "HALF_HOLIDAY_THURSDAY_SETTLEMENT"))

        # حاضر and مال روز inside بی حواله -> TODAY
        thu_hazer = parse_private_gold_offer(
            self.source("108,600,000 خرید بی حواله فردا 1 تا\nتوضیحات ❗️ : ۴۰۰گ حاضر", published_at_utc=thu)
        )
        mal_rooz = parse_private_gold_offer(
            self.source("108,650,000 خرید بی حواله فردا 1 تا\nتوضیحات ❗️ : مال روز ۲ك", published_at_utc=wed)
        )
        assert thu_hazer is not None and mal_rooz is not None
        self.assertEqual((thu_hazer.settlement_term, thu_hazer.is_conditional), ("TODAY", False))
        self.assertEqual((mal_rooz.settlement_term, mal_rooz.is_conditional), ("TODAY", False))

        # Swaps / خط / اختلافی -> ignored (None)
        for swap_text in (
            "108,500,000 خرید بی حواله فردا 2 تا\nتوضیحات ❗️ : حواله میدم نقدی میگیرم ۳۵۰ خط میگیرم",
            "108,700,000 خرید بی حواله فردا 1 تا\nتوضیحات ❗️ : مال روز احتلافی",
        ):
            self.assertIsNone(parse_private_gold_offer(self.source(swap_text, published_at_utc=fri)))

        # Condition classifications: شب حساب (AMBIGUOUS), ملت به ملت (CONFIRMED SAME_BANK_CONDITION)
        shab = parse_private_gold_offer(
            self.source("108,000,000 فروش بی حواله فردا 1 تا\nتوضیحات ❗️ : ۲۵۰گرم شب حساب", published_at_utc=fri)
        )
        bank = parse_private_gold_offer(
            self.source("106,800,000 خرید نقد حاضر 1 تا\nتوضیحات ❗️ : 3ملیارد ملت ب ملت", published_at_utc=tue)
        )
        assert shab is not None and bank is not None
        self.assertEqual((shab.is_conditional, shab.condition_class, shab.conditional_reason), (True, "AMBIGUOUS", "NIGHT_ACCOUNT_CONDITION"))
        self.assertEqual((bank.is_conditional, bank.condition_class, bank.conditional_reason), (True, "CONFIRMED", "SAME_BANK_CONDITION"))


class PrivateGoldMinuteAggregationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tempdir = tempfile.TemporaryDirectory()
        self.database = Path(self.tempdir.name) / "market.sqlite3"
        self.connection = connect_market_store(self.database)
        initialize_market_store(self.connection)

    def tearDown(self) -> None:
        self.connection.close()
        self.tempdir.cleanup()

    def _ingest(self, source_event_id: str, text: str, **changes: object) -> None:
        values: dict[str, object] = {
            "source_event_id": source_event_id,
            "published_at_utc": "2026-08-04T10:00:05Z",
            "available_at_utc": "2026-08-04T10:01:00Z",
            "text": text,
        }
        values.update(changes)
        previous_id = int(
            self.connection.execute(
                "SELECT COALESCE(MAX(id),0) FROM market_observations"
            ).fetchone()[0]
        )
        ingest_private_gold_offer(
            self.connection,
            PrivateGoldOfferInput(**values),  # type: ignore[arg-type]
        )
        self.connection.execute(
            "UPDATE market_observations SET inserted_at_utc=? WHERE id>?",
            (str(values["available_at_utc"]), previous_id),
        )
        self.connection.commit()

    def test_paper_minute_weights_confirmed_trades_and_keeps_raw_facts(self) -> None:
        self._ingest("p1", "80,000,000 خرید 5 تا با حواله")
        self._ingest(
            "p2",
            "81,000,000 فروش 5 تا با حواله",
            published_at_utc="2026-08-04T10:00:20Z",
            edited_at_utc="2026-08-04T10:00:40Z",
            trade_status="FULL",
        )
        aggregate_id = refresh_private_gold_paper_minute(
            self.connection,
            settlement_term="TOMORROW",
            paper_variant="NORMAL",
            minute_utc="2026-08-04T10:00:00Z",
            available_at_utc="2026-08-04T10:01:00Z",
        )
        self.connection.execute(
            "UPDATE market_observations SET inserted_at_utc=? WHERE id=?",
            ("2026-08-04T10:01:00Z", aggregate_id),
        )
        self.connection.commit()

        self.assertIsNotNone(aggregate_id)
        raw_count = self.connection.execute(
            """
            SELECT COUNT(*) FROM market_observations
            WHERE source_code = 'PRIVATE_GOLD_CHANNEL'
            """
        ).fetchone()[0]
        aggregate = self.connection.execute(
            """
            SELECT price_num, attributes_json FROM market_observations
            WHERE source_code = 'PRIVATE_GOLD_PAPER_MINUTE'
            """
        ).fetchone()
        self.assertEqual(raw_count, 3)  # two offers + one edited confirmation
        self.assertEqual(aggregate["price_num"], 80_800_000.0)
        self.assertIn('"trade_count":1', aggregate["attributes_json"])
        snapshot = build_market_snapshot(
            self.connection,
            as_of_utc="2026-08-04T10:01:00Z",
        )
        self.assertEqual(
            snapshot["signals"]["PRIVATE_GOLD_PAPER_NORMAL_TOMORROW"]["latest_price"],
            80_800_000.0,
        )
        self.assertEqual(
            snapshot["signals"]["PRIVATE_GOLD_PAPER_REVERSE_TOMORROW"]["status"],
            "MISSING",
        )

    def test_conditional_paper_is_retained_but_excluded_from_normal_minute(self) -> None:
        self._ingest("normal", "80,000,000 خرید 5 تا با حواله")
        self._ingest("conditional", "60,000,000 فروش 5 تا با حواله فیش تا ساعت 12")
        aggregate_id = refresh_private_gold_paper_minute(
            self.connection,
            settlement_term="TOMORROW",
            paper_variant="NORMAL",
            minute_utc=datetime(2026, 8, 4, 10, tzinfo=timezone.utc),
            available_at_utc="2026-08-04T10:01:00Z",
        )
        self.connection.commit()

        self.assertIsNotNone(aggregate_id)
        aggregate = self.connection.execute(
            """
            SELECT price_num FROM market_observations
            WHERE source_code = 'PRIVATE_GOLD_PAPER_MINUTE'
            """
        ).fetchone()
        conditional = self.connection.execute(
            """
            SELECT is_conditional FROM market_observations
            WHERE source_code = 'PRIVATE_GOLD_CHANNEL'
              AND price_num = 60000000
            """
        ).fetchone()
        self.assertEqual(aggregate["price_num"], 80_000_000.0)
        self.assertEqual(conditional["is_conditional"], 1)

    def test_physical_condition_needs_market_comparability_but_normal_note_does_not(self) -> None:
        self._ingest(
            "physical-normal-1",
            "80,000,000 خرید 5 تا نقد حاضر",
            published_at_utc="2026-08-04T10:00:05Z",
            available_at_utc="2026-08-04T10:00:05Z",
        )
        self._ingest(
            "physical-normal-2",
            "80,100,000 فروش 5 تا نقد حاضر توضیحات: تحویل تهران",
            published_at_utc="2026-08-04T10:00:15Z",
            available_at_utc="2026-08-04T10:00:15Z",
        )
        self._ingest(
            "physical-comparable-condition",
            "80,200,000 فروش 5 تا نقد حاضر توضیحات: فقط یک فقره فیش",
            published_at_utc="2026-08-04T10:00:25Z",
            available_at_utc="2026-08-04T10:00:25Z",
        )
        self._ingest(
            "physical-out-of-market-condition",
            "85,000,000 فروش 5 تا نقد حاضر توضیحات: فقط یک فقره فیش",
            published_at_utc="2026-08-04T10:00:35Z",
            available_at_utc="2026-08-04T10:00:35Z",
        )

        snapshot = build_market_snapshot(
            self.connection,
            as_of_utc="2026-08-04T10:00:50Z",
        )
        physical = snapshot["signals"]["PRIVATE_GOLD_PHYSICAL_TODAY"]
        raw_conditions = self.connection.execute(
            """
            SELECT COUNT(*) FROM market_observations
            WHERE source_code='PRIVATE_GOLD_CHANNEL' AND is_conditional=1
            """
        ).fetchone()[0]

        self.assertEqual(raw_conditions, 2)
        self.assertEqual(physical["latest_price"], 80_200_000.0)
        self.assertEqual(physical["observation_count"], 3)
        self.assertEqual(
            physical["method"],
            "private_physical_market_comparable_conditions_v2",
        )

    def test_minute_quote_cannot_be_published_before_the_minute_closes(self) -> None:
        self._ingest("p1", "80,000,000 خرید 5 تا با حواله")

        with self.assertRaisesRegex(ValueError, "private_gold_minute_not_closed"):
            refresh_private_gold_paper_minute(
                self.connection,
                settlement_term="TOMORROW",
                paper_variant="NORMAL",
                minute_utc="2026-08-04T10:00:00Z",
                available_at_utc="2026-08-04T10:00:30Z",
            )

    def test_comparable_physical_filter_handles_unsorted_future_availability_and_outliers(self) -> None:
        import sqlite3
        from core.market_intelligence.private_gold import filter_comparable_private_gold_physical_rows

        con = sqlite3.connect(":memory:")
        con.row_factory = sqlite3.Row
        con.execute(
            "CREATE TABLE r (id INTEGER PRIMARY KEY, event_time_utc TEXT, available_at_utc TEXT, price_num REAL, is_conditional INTEGER)"
        )
        rows_data = [
            (10, "2026-08-04T10:00:20Z", "2026-08-04T10:00:20Z", 80_220_000.0, 1),  # comparable
            (11, "2026-08-04T10:00:25Z", "2026-08-04T10:00:25Z", 84_000_000.0, 1),  # outlier rejected
            (12, "2026-08-04T10:00:15Z", "2026-08-04T10:00:15Z", 80_210_000.0, 1),  # normal references arrive later in input order!
            (1, "2026-08-04T10:00:00Z", "2026-08-04T10:00:00Z", 80_200_000.0, 0),
            (2, "2026-08-04T10:00:05Z", "2026-08-04T10:00:05Z", 80_205_000.0, 0),
            (3, "2026-08-04T10:00:10Z", "2026-08-04T10:05:00Z", 80_205_000.0, 0),  # future availability relative to cond!
            (99, "bad-ts", "2026-08-04T10:00:00Z", 80_200_000.0, 0),
        ]
        con.executemany("INSERT INTO r VALUES (?,?,?,?,?)", rows_data)
        raw_rows = con.execute("SELECT * FROM r ORDER BY id DESC").fetchall()
        filtered = filter_comparable_private_gold_physical_rows(raw_rows)
        self.assertEqual([int(row["id"]) for row in filtered], [10, 12, 3, 2, 1])
        con.close()


if __name__ == "__main__":
    unittest.main()
