"""Offline and live scrubber tests for the private melted-gold channel."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from collections import Counter
import contextlib
from dataclasses import replace
from hashlib import sha256
import hmac
import importlib.util
import io
import json
from pathlib import Path
import sys
import tempfile
import time
import types
import unittest
from unittest import mock

from core.market_intelligence.capture_event_adapter import (
    decode_market_channel_event,
    initialize_capture_adapter,
    project_capture_changes,
    stage_capture_event,
)
from core.market_intelligence.coin_group_staging import connect_coin_group_staging
from core.market_intelligence.market_store import (
    connect_market_store,
    initialize_market_store,
    upsert_observation,
)
from core.market_intelligence.private_gold import (
    PRIVATE_GOLD_SOURCE_CODE,
    PrivateGoldOfferInput,
    apply_causal_private_gold_sanity,
    ingest_private_gold_offer,
    parse_private_gold_offer,
    private_gold_observations,
    refresh_private_gold_paper_minutes,
)
from core.market_intelligence.private_gold_scrubber import (
    CLEAN,
    CORRECTED_DESCRIPTION_PRICE,
    CORRECTED_MILLION_OFFSET,
    QUARANTINED_OUTLIER,
    TAGGED_CONDITIONAL_OFFER,
    TAGGED_DEFERRED_SETTLEMENT,
    ScrubOfferInput,
    extract_description_signals,
    normalize_scrubber_text,
    scrub_private_gold_offers,
)


BASE_MOMENT = datetime(2026, 8, 4, 10, 0, tzinfo=timezone.utc)
BASELINE_TODAY_TOMAN = 113_500_000
BASELINE_TOMORROW_TOMAN = 114_000_000


def _iso(moment: datetime) -> str:
    return moment.isoformat(timespec="seconds").replace("+00:00", "Z")


def _scrub_offer(
    fact_id: str,
    *,
    seconds: int,
    price: int,
    trade_form: str = "PAPER_NORMAL",
    settlement: str = "TODAY",
    side: str = "BUY",
    text: str | None = None,
    conditional: bool = False,
) -> ScrubOfferInput:
    moment = BASE_MOMENT + timedelta(seconds=seconds)
    return ScrubOfferInput(
        fact_id=fact_id,
        occurred_epoch=moment.timestamp(),
        occurred_at_utc=_iso(moment),
        available_at_utc=_iso(moment + timedelta(seconds=5)),
        trade_form=trade_form,
        settlement=settlement,
        side=side,
        raw_price_toman=price,
        is_conditional_fact=conditional,
        desc_signals=extract_description_signals(text),
    )


def _by_fact_id(results: list) -> dict:
    return {result.fact_id: result for result in results}


class DescriptionSignalTests(unittest.TestCase):
    def test_persian_digits_and_zwnj_are_normalized(self) -> None:
        self.assertEqual(
            normalize_scrubber_text("۱۱۴\u200c۵۰۰\u200f۰۰۰"),
            "114 500 000",
        )

    def test_deferred_weekday_is_tagged_inside_description_only(self) -> None:
        signals = extract_description_signals(
            "114,750,000 فروش 5 تا با حواله توضیحات ❗️ : ۵۰۰ گرم یکشنبه"
        )

        self.assertTrue(signals.has_description)
        self.assertEqual(signals.deferred_day_tag, "SUNDAY")
        self.assertIsNone(signals.condition_tag)
        self.assertIsNone(signals.explicit_price_toman)
        self.assertIsNone(
            extract_description_signals("114,750,000 فروش 5 تا یکشنبه").deferred_day_tag
        )

    def test_pas_farda_and_next_week_are_canonical_tags(self) -> None:
        self.assertEqual(
            extract_description_signals("توضیحات: پس‌فردا ۵۰۰ گرم").deferred_day_tag,
            "PASFARDA",
        )
        self.assertEqual(
            extract_description_signals("توضیحات: هفته بعد ۵۰۰ گرم").deferred_day_tag,
            "NEXT_WEEK",
        )

    def test_plain_weight_note_is_not_a_condition(self) -> None:
        for text in ("توضیحات: ۲۰۰ گرم", "توضیحات: ۵۰۰ گ"):
            signals = extract_description_signals(text)
            self.assertIsNone(signals.deferred_day_tag)
            self.assertIsNone(signals.condition_tag)

    def test_payment_and_swap_conditions_are_tagged(self) -> None:
        slip = extract_description_signals("توضیحات: فقط یک فقره فیش تا ساعت 12")
        swap = extract_description_signals("توضیحات: تعویض 2 خط")

        self.assertEqual((slip.condition_tag, slip.explicit_price_toman), ("PAYMENT_SLIP", None))
        self.assertEqual(swap.condition_tag, "SWAP_LINE")

    def test_explicit_price_accepts_precise_and_thousand_toman_forms(self) -> None:
        self.assertEqual(
            extract_description_signals("توضیحات: اصلاح 113,520,000").explicit_price_toman,
            113_520_000,
        )
        self.assertEqual(
            extract_description_signals("توضیحات: اصلاح 113520").explicit_price_toman,
            113_520_000,
        )
        self.assertEqual(
            extract_description_signals("توضیحات: اصلاح 113/500").explicit_price_toman,
            113_500_000,
        )

    def test_amounts_weights_and_clock_values_are_never_prices(self) -> None:
        for text in (
            "توضیحات: ۲.۵ میلیارد تومن",
            "توضیحات: ۵۰۰ گرم",
            "توضیحات: تا ساعت 12:30",
            "توضیحات: ۳۰۰ گرم عدد",
        ):
            self.assertIsNone(
                extract_description_signals(text).explicit_price_toman,
                text,
            )


class OfflineScrubberTests(unittest.TestCase):
    def _baseline(
        self,
        *,
        settlement: str = "TODAY",
        count: int = 4,
        price: int = BASELINE_TODAY_TOMAN,
    ):
        return [
            _scrub_offer(
                f"baseline-{settlement}-{index}",
                seconds=index * 5,
                price=price,
                settlement=settlement,
            )
            for index in range(count)
        ]

    def test_exact_million_typo_is_corrected_and_offset_is_signed(self) -> None:
        offers = [
            *self._baseline(),
            *self._baseline(settlement="TOMORROW", price=BASELINE_TOMORROW_TOMAN),
            _scrub_offer("typo", seconds=30, price=114_500_000),
        ]

        results = _by_fact_id(scrub_private_gold_offers(offers))
        typo = results["typo"]

        self.assertEqual(typo.scrub_status, CORRECTED_MILLION_OFFSET)
        self.assertEqual(typo.clean_price_toman, BASELINE_TODAY_TOMAN)
        self.assertEqual(typo.offset_toman, 1_000_000)
        self.assertEqual(typo.reference_price_toman, BASELINE_TODAY_TOMAN)
        self.assertTrue(typo.is_ml_spot_eligible)
        self.assertAlmostEqual(typo.confidence, 0.96)
        for index in range(4):
            self.assertEqual(results[f"baseline-TODAY-{index}"].scrub_status, CLEAN)

    def test_market_wide_jump_is_never_rewritten(self) -> None:
        offers = [
            *self._baseline(),
            *self._baseline(settlement="TOMORROW", price=BASELINE_TOMORROW_TOMAN),
        ]
        offers += [
            _scrub_offer(
                f"jump-today-{index}", seconds=2_400 + index * 10, price=114_500_000
            )
            for index in range(4)
        ]
        offers += [
            _scrub_offer(
                f"jump-tomorrow-{index}",
                seconds=2_400 + index * 10,
                price=115_000_000,
                settlement="TOMORROW",
            )
            for index in range(4)
        ]

        results = _by_fact_id(scrub_private_gold_offers(offers))

        for index in range(4):
            jumped = results[f"jump-today-{index}"]
            self.assertEqual(jumped.scrub_status, CLEAN)
            self.assertEqual(jumped.clean_price_toman, 114_500_000)
            self.assertEqual(jumped.offset_toman, 0)
            self.assertTrue(jumped.is_ml_spot_eligible)

    def test_reverse_bid_ask_spread_is_partitioned_by_side(self) -> None:
        offers = []
        for index in range(6):
            offers.append(
                _scrub_offer(
                    f"reverse-sell-{index}",
                    seconds=index * 10,
                    price=110_000_000,
                    trade_form="PAPER_REVERSE",
                    side="SELL",
                )
            )
            offers.append(
                _scrub_offer(
                    f"reverse-buy-{index}",
                    seconds=index * 10 + 5,
                    price=110_900_000,
                    trade_form="PAPER_REVERSE",
                    side="BUY",
                )
            )

        results = scrub_private_gold_offers(offers)

        for result in results:
            self.assertEqual(result.scrub_status, CLEAN)
            self.assertEqual(result.offset_toman, 0)
            self.assertEqual(result.clean_price_toman, result.raw_price_toman)
            # A real same-side reference existed: 0.70 means "no reference".
            self.assertAlmostEqual(result.confidence, 0.99)

    def test_deferred_settlement_carry_is_tagged_not_corrected(self) -> None:
        offers = [
            *self._baseline(settlement="TOMORROW", price=BASELINE_TOMORROW_TOMAN),
            _scrub_offer(
                "deferred",
                seconds=25,
                price=114_750_000,
                settlement="TOMORROW",
                text="توضیحات ❗️ : ۵۰۰ گرم یکشنبه",
            ),
            _scrub_offer(
                "conditional",
                seconds=35,
                price=114_900_000,
                settlement="TOMORROW",
                text="توضیحات: فقط یک فقره فیش تا ساعت 12",
            ),
        ]

        results = _by_fact_id(scrub_private_gold_offers(offers))
        deferred = results["deferred"]
        conditional = results["conditional"]

        self.assertEqual(deferred.scrub_status, TAGGED_DEFERRED_SETTLEMENT)
        self.assertEqual(deferred.clean_price_toman, 114_750_000)
        self.assertEqual(deferred.offset_toman, 0)
        self.assertEqual(deferred.deferred_day_tag, "SUNDAY")
        self.assertFalse(deferred.is_ml_spot_eligible)
        self.assertAlmostEqual(deferred.confidence, 0.98)
        self.assertEqual(conditional.scrub_status, TAGGED_CONDITIONAL_OFFER)
        self.assertEqual(conditional.condition_tag, "PAYMENT_SLIP")
        self.assertFalse(conditional.is_ml_spot_eligible)
        self.assertEqual(conditional.offset_toman, 0)

    def test_explicit_description_price_wins_over_the_headline(self) -> None:
        offers = [
            *self._baseline(),
            _scrub_offer(
                "described",
                seconds=30,
                price=114_500_000,
                text="114,500,000 فروش 5 تا روز توضیحات: اصلاح 113,520,000",
            ),
            _scrub_offer(
                "described-short",
                seconds=35,
                price=114_500_000,
                text="114,500,000 فروش 5 تا روز توضیحات:اصلاح 113520",
            ),
        ]

        results = _by_fact_id(scrub_private_gold_offers(offers))

        for fact_id in ("described", "described-short"):
            result = results[fact_id]
            self.assertEqual(result.scrub_status, CORRECTED_DESCRIPTION_PRICE)
            self.assertEqual(result.clean_price_toman, 113_520_000)
            self.assertEqual(result.offset_toman, 114_500_000 - 113_520_000)
            self.assertTrue(result.is_ml_spot_eligible)
            self.assertAlmostEqual(result.confidence, 0.97)

    def test_severe_non_million_outlier_is_quarantined(self) -> None:
        offers = [
            *self._baseline(),
            _scrub_offer("severe", seconds=30, price=195_000_000),
        ]

        result = _by_fact_id(scrub_private_gold_offers(offers))["severe"]

        self.assertEqual(result.scrub_status, QUARANTINED_OUTLIER)
        self.assertIsNone(result.clean_price_toman)
        self.assertEqual(result.offset_toman, 0)
        self.assertFalse(result.is_ml_spot_eligible)
        self.assertAlmostEqual(result.confidence, 0.95)

    def test_dense_history_is_scrubbed_with_a_bounded_window(self) -> None:
        offers = [
            _scrub_offer(
                f"dense-{index}",
                seconds=index,
                price=BASELINE_TODAY_TOMAN + (index % 5) * 1_000,
            )
            for index in range(4_000)
        ]

        started = time.monotonic()
        results = scrub_private_gold_offers(offers)
        elapsed = time.monotonic() - started

        self.assertEqual(len(results), 4_000)
        self.assertTrue(
            all(result.reference_price_toman is not None for result in results)
        )
        self.assertTrue(all(result.scrub_status == CLEAN for result in results))
        self.assertLess(elapsed, 20.0)

    def test_stale_overnight_anchor_does_not_corrupt_next_day_open(self) -> None:
        offers = [
            _scrub_offer(
                f"prev-night-tmr-{index}",
                seconds=index * 10,
                price=114_000_000,
                settlement="TOMORROW",
            )
            for index in range(6)
        ] + [
            _scrub_offer(
                f"prev-night-phys-{index}",
                seconds=index * 10,
                price=113_800_000,
                trade_form="PHYSICAL",
                settlement="TOMORROW",
            )
            for index in range(6)
        ]
        # 12 hours later, physical opens +2,000,000 higher with only 1 quote so far.
        offers.append(
            _scrub_offer(
                "morning-open-phys",
                seconds=12 * 3_600,
                price=115_800_000,
                trade_form="PHYSICAL",
                settlement="TOMORROW",
            )
        )

        morning = _by_fact_id(scrub_private_gold_offers(offers))["morning-open-phys"]

        self.assertEqual(morning.scrub_status, CLEAN)
        self.assertEqual(morning.clean_price_toman, 115_800_000)


class LiveCausalIngressGuardTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tempdir = tempfile.TemporaryDirectory()
        self.connection = connect_market_store(
            Path(self.tempdir.name) / "market.sqlite3"
        )
        initialize_market_store(self.connection)

    def tearDown(self) -> None:
        self.connection.close()
        self.tempdir.cleanup()

    def _source(
        self,
        key: str,
        text: str,
        second: int,
        available_second: int | None = None,
    ) -> PrivateGoldOfferInput:
        published = _iso(BASE_MOMENT + timedelta(seconds=second))
        available = _iso(
            BASE_MOMENT
            + timedelta(
                seconds=second + 1 if available_second is None else available_second
            )
        )
        return PrivateGoldOfferInput(
            source_event_id=key,
            published_at_utc=published,
            available_at_utc=available,
            text=text,
        )

    def _ingest(self, key: str, text: str, *, second: int) -> None:
        ingest_private_gold_offer(self.connection, self._source(key, text, second))
        self.connection.commit()

    def _seed_trusted(self, key: str, text: str, *, second: int) -> None:
        """Store an observation that predates the guard (already trusted)."""

        for item in private_gold_observations(self._source(key, text, second)):
            upsert_observation(self.connection, item)
        self.connection.commit()

    def _offer_row(self, moment: datetime):
        return self.connection.execute(
            """
            SELECT price_num,quality_state,is_conditional,attributes_json,id
            FROM market_observations
            WHERE source_code = ? AND event_type = 'OFFER' AND event_time_utc = ?
            """,
            (PRIVATE_GOLD_SOURCE_CODE, _iso(moment)),
        ).fetchone()

    def test_million_typo_is_corrected_before_it_reaches_the_store(self) -> None:
        for index in range(4):
            self._ingest(f"base-{index}", "113,500,000 فروش 5 تا روز", second=index * 5)
        for index in range(2):
            self._ingest(f"tmr-{index}", "114,000,000 فروش 5 تا با حواله", second=index * 5)

        self._ingest("typo", "114,500,000 فروش 5 تا روز", second=30)
        row = self._offer_row(BASE_MOMENT + timedelta(seconds=30))

        attributes = json.loads(row["attributes_json"])
        self.assertEqual(row["price_num"], float(BASELINE_TODAY_TOMAN))
        self.assertEqual(row["quality_state"], "ELIGIBLE")
        self.assertEqual(attributes["price_sanity_action"], CORRECTED_MILLION_OFFSET)
        self.assertEqual(attributes["quoted_headline_price_toman"], 114_500_000)
        self.assertEqual(attributes["price_offset_toman"], 1_000_000)
        self.assertNotIn("raw_headline_price_toman", attributes)

    def test_market_wide_jump_is_never_treated_as_a_typo(self) -> None:
        for index in range(4):
            self._seed_trusted(
                f"base-{index}", "113,500,000 فروش 5 تا روز", second=index * 5
            )
            self._seed_trusted(
                f"base-tmr-{index}",
                "114,000,000 فروش 5 تا با حواله",
                second=index * 5,
            )
        for index in range(3):
            self._seed_trusted(
                f"jump-tmr-{index}",
                "115,000,000 فروش 5 تا با حواله",
                second=300 + index * 10,
            )

        source = self._source("subject", "114,500,000 فروش 5 تا روز", 330)
        sanitized = apply_causal_private_gold_sanity(
            self.connection,
            private_gold_observations(source),
            source_text=source.text,
        )

        offer = next(item for item in sanitized if item.event_type == "OFFER")
        self.assertEqual(int(offer.price), 114_500_000)
        self.assertEqual(offer.quality_state, "ELIGIBLE")
        self.assertNotIn("price_sanity_action", offer.attributes)

    def test_static_tomorrow_carry_never_masks_today_million_typo(self) -> None:
        # TOMORROW sits flat +650k higher due to normal Thursday/multi-day carry.
        for index in range(4):
            self._ingest(
                f"base-today-{index}",
                "113,500,000 فروش 5 تا روز",
                second=index * 40,
            )
            self._ingest(
                f"flat-tmr-{index}",
                "114,150,000 فروش 5 تا با حواله",
                second=index * 40 + 5,
            )
        for index in range(2):
            self._ingest(
                f"recent-tmr-{index}",
                "114,150,000 فروش 5 تا با حواله",
                second=250 + index * 10,
            )

        self._ingest("typo-today", "114,500,000 فروش 5 تا روز", second=280)
        row = self._offer_row(BASE_MOMENT + timedelta(seconds=280))
        attributes = json.loads(row["attributes_json"])

        self.assertEqual(row["price_num"], float(BASELINE_TODAY_TOMAN))
        self.assertEqual(attributes["price_sanity_action"], CORRECTED_MILLION_OFFSET)
        self.assertEqual(attributes["price_offset_toman"], 1_000_000)

    def test_reverse_bid_ask_quotes_are_never_cross_compared(self) -> None:
        for index in range(6):
            self._ingest(
                f"rev-sell-{index}", "110,000,000 فروش 5 تا روز معکوس", second=index * 10
            )
            self._ingest(
                f"rev-buy-{index}", "110,900,000 خرید 5 تا روز معکوس", second=index * 10 + 5
            )

        rows = self.connection.execute(
            """
            SELECT price_num,attributes_json FROM market_observations
            WHERE source_code = ? AND event_type = 'OFFER'
            """,
            (PRIVATE_GOLD_SOURCE_CODE,),
        ).fetchall()

        self.assertEqual(len(rows), 12)
        for row in rows:
            self.assertIn(row["price_num"], (110_000_000.0, 110_900_000.0))
            self.assertNotIn("price_sanity_action", json.loads(row["attributes_json"]))

    def test_deferred_settlement_note_gates_the_offer(self) -> None:
        text = "114,750,000 فروش 5 تا با حواله توضیحات ❗️ : ۵۰۰ گرم یکشنبه"
        parsed = parse_private_gold_offer(self._source("deferred", text, 25))

        self.assertIsNotNone(parsed)
        assert parsed is not None
        self.assertEqual(parsed.condition_class, "CONFIRMED")
        self.assertEqual(parsed.conditional_reason, "DEFERRED_SETTLEMENT_NOTE")
        self.assertTrue(parsed.is_conditional)
        self.assertEqual(parsed.settlement_term, "TOMORROW")
        headline_only = parse_private_gold_offer(
            self._source("headline", "114,750,000 فروش 5 تا با حواله یکشنبه", 20)
        )
        self.assertIsNotNone(headline_only)
        assert headline_only is not None
        self.assertFalse(headline_only.is_conditional)

        for index in range(2):
            self._ingest(
                f"tmr-{index}", "114,000,000 فروش 5 تا با حواله", second=index * 5
            )
        self._ingest("deferred", text, second=25)
        row = self._offer_row(BASE_MOMENT + timedelta(seconds=25))

        self.assertEqual(row["is_conditional"], 1)
        self.assertEqual(row["price_num"], 114_750_000.0)
        self.assertNotIn("price_sanity_action", json.loads(row["attributes_json"]))
        written = refresh_private_gold_paper_minutes(
            self.connection,
            minute_books=(("TOMORROW", "NORMAL", "2026-08-04T10:00:00Z"),),
            available_at_utc="2026-08-04T10:02:00Z",
        )
        self.assertIn(("TOMORROW", "NORMAL", "2026-08-04T10:00:00Z"), written)
        aggregate = self.connection.execute(
            """
            SELECT price_num FROM market_observations
            WHERE source_code = 'PRIVATE_GOLD_PAPER_MINUTE'
            """
        ).fetchone()
        self.assertEqual(aggregate["price_num"], float(BASELINE_TOMORROW_TOMAN))

    def test_description_price_hint_corrects_the_live_quote(self) -> None:
        for index in range(4):
            self._ingest(f"base-{index}", "113,500,000 فروش 5 تا روز", second=index * 5)

        self._ingest(
            "described",
            "114,500,000 فروش 5 تا روز توضیحات: اصلاح 113,520,000",
            second=30,
        )
        row = self._offer_row(BASE_MOMENT + timedelta(seconds=30))

        attributes = json.loads(row["attributes_json"])
        self.assertEqual(row["price_num"], 113_520_000.0)
        self.assertEqual(row["quality_state"], "ELIGIBLE")
        self.assertEqual(attributes["price_sanity_action"], CORRECTED_DESCRIPTION_PRICE)
        self.assertEqual(attributes["price_offset_toman"], 980_000)

    def test_severe_outlier_is_rejected_with_contract_safe_attributes(self) -> None:
        for index in range(4):
            self._ingest(f"base-{index}", "113,500,000 فروش 5 تا روز", second=index * 5)

        self._ingest("severe", "195,000,000 فروش 5 تا روز", second=30)
        row = self._offer_row(BASE_MOMENT + timedelta(seconds=30))
        attributes = json.loads(row["attributes_json"])

        self.assertEqual(row["quality_state"], "REJECTED")
        self.assertEqual(attributes["price_sanity_action"], QUARANTINED_OUTLIER)
        self.assertEqual(attributes["resolution_reason"], "PRICE_OUTLIER_QUARANTINED")
        self.assertEqual(attributes["quoted_headline_price_toman"], 195_000_000)
        observation = next(
            item
            for item in apply_causal_private_gold_sanity(
                self.connection,
                private_gold_observations(
                    self._source("severe-2", "195,000,000 فروش 5 تا روز", 35)
                ),
            )
            if item.event_type == "OFFER"
        )
        self.assertEqual(observation.quality_state, "REJECTED")
        normalized = observation.normalized()
        self.assertEqual(normalized.quality_state, "REJECTED")
        self.assertIn("QUARANTINED_OUTLIER", normalized.attributes_json)

        written = refresh_private_gold_paper_minutes(
            self.connection,
            minute_books=(("TODAY", "NORMAL", "2026-08-04T10:00:00Z"),),
            available_at_utc="2026-08-04T10:02:00Z",
        )
        self.assertIn(("TODAY", "NORMAL", "2026-08-04T10:00:00Z"), written)
        aggregate = self.connection.execute(
            """
            SELECT price_num FROM market_observations
            WHERE source_code = 'PRIVATE_GOLD_PAPER_MINUTE'
            """
        ).fetchone()
        self.assertEqual(aggregate["price_num"], float(BASELINE_TODAY_TOMAN))

    def test_future_quotes_never_move_a_past_price(self) -> None:
        for index in range(4):
            self._seed_trusted(
                f"later-{index}", "113,500,000 فروش 5 تا روز", second=60 + index * 5
            )

        source = self._source("earlier", "114,500,000 فروش 5 تا روز", 30)
        sanitized = apply_causal_private_gold_sanity(
            self.connection,
            private_gold_observations(source),
            source_text=source.text,
        )

        offer = next(item for item in sanitized if item.event_type == "OFFER")
        self.assertEqual(int(offer.price), 114_500_000)
        self.assertNotIn("price_sanity_action", offer.attributes)

    def test_confirmed_trade_inherits_the_scrubbed_offer_price(self) -> None:
        for index in range(4):
            self._ingest(f"base-{index}", "113,500,000 فروش 5 تا روز", second=index * 5)

        ingest_private_gold_offer(
            self.connection,
            PrivateGoldOfferInput(
                source_event_id="traded",
                published_at_utc="2026-08-04T10:00:30Z",
                available_at_utc="2026-08-04T10:00:31Z",
                edited_at_utc="2026-08-04T10:00:45Z",
                trade_status="FULL",
                traded_quantity=5,
                text="114,500,000 فروش 5 تا روز",
            ),
        )
        self.connection.commit()

        rows = self.connection.execute(
            """
            SELECT event_type,price_num,attributes_json
            FROM market_observations
            WHERE source_code = ? AND event_time_utc IN ('2026-08-04T10:00:30Z',
                '2026-08-04T10:00:45Z')
            """,
            (PRIVATE_GOLD_SOURCE_CODE,),
        ).fetchall()
        traded = {
            str(row["event_type"]): (row["price_num"], json.loads(row["attributes_json"]))
            for row in rows
        }

        self.assertEqual(traded["OFFER"][0], float(BASELINE_TODAY_TOMAN))
        self.assertEqual(traded["TRADE"][0], float(BASELINE_TODAY_TOMAN))
        self.assertEqual(
            traded["OFFER"][1]["price_sanity_action"], CORRECTED_MILLION_OFFSET
        )
        self.assertEqual(
            traded["TRADE"][1]["price_sanity_action"], CORRECTED_MILLION_OFFSET
        )


class CaptureAdapterIngressTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tempdir = tempfile.TemporaryDirectory()
        root = Path(self.tempdir.name)
        self.staging = connect_coin_group_staging(root / "capture.sqlite3")
        self.market = connect_market_store(root / "market.sqlite3")
        initialize_capture_adapter(self.staging)
        initialize_market_store(self.market)

    def tearDown(self) -> None:
        self.staging.close()
        self.market.close()
        self.tempdir.cleanup()

    def _stage(self, sequence: int, *, text: str, message_id: int, second: int) -> None:
        published = _iso(BASE_MOMENT + timedelta(seconds=second))
        available = _iso(BASE_MOMENT + timedelta(seconds=second + 1))
        stage_capture_event(
            self.staging,
            decode_market_channel_event(
                {
                    "schema": "market_channel_event",
                    "schema_version": "1.0",
                    "event_id": f"00000000-0000-7000-8000-{sequence:012d}",
                    "event_type": "message_created",
                    "source": {
                        "market": "coin_intelligence",
                        "source_id": "MELTED_PRIMARY_FLOW",
                        "parser_profile": "MELTED_FLOW",
                    },
                    "message": {
                        "message_id": str(message_id),
                        "published_at_utc": published,
                        "edited_at_utc": None,
                        "text": text,
                        "text_sha256": sha256(text.encode("utf-8")).hexdigest(),
                        "is_forwarded": False,
                        "entities": [],
                        "content_type": "text",
                    },
                    "producer": {"available_at_utc": available, "is_backfill": False},
                }
            ),
        )
        self.staging.commit()

    def test_poisoned_primary_offer_is_corrected_before_projection(self) -> None:
        for index in range(4):
            self._stage(
                index + 1,
                text="113,500,000 فروش 5 تا روز",
                message_id=index + 1,
                second=index,
            )
        self._stage(
            5,
            text="114,500,000 فروش 5 تا روز",
            message_id=5,
            second=20,
        )

        project_capture_changes(
            self.staging,
            self.market,
            as_of_utc="2026-08-04T10:02:00Z",
        )
        self.market.commit()
        self.staging.commit()

        rows = self.market.execute(
            """
            SELECT price_num,quality_state,attributes_json
            FROM market_observations
            WHERE source_code = 'PRIVATE_GOLD_CHANNEL'
            ORDER BY event_time_utc
            """
        ).fetchall()

        self.assertEqual(len(rows), 5)
        last = rows[-1]
        self.assertEqual(last["price_num"], float(BASELINE_TODAY_TOMAN))
        self.assertEqual(last["quality_state"], "ELIGIBLE")
        self.assertEqual(
            json.loads(last["attributes_json"])["price_sanity_action"],
            CORRECTED_MILLION_OFFSET,
        )


class _FakeArchiveCursor:
    """Minimal server-side cursor stand-in for the archive reader."""

    def __init__(self, rows: list[dict], log: list) -> None:
        self._rows = rows
        self._log = log
        self.itersize = 0

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, sql, params=()):
        self._log.append(("execute", sql, params))

    def __iter__(self):
        return iter(self._rows)


class _FakeArchiveConnection:
    def __init__(self, rows: list[dict]) -> None:
        self._rows = rows
        self.log: list = []

    def cursor(self, name=None):
        self.log.append(("cursor", name))
        return _FakeArchiveCursor(self._rows, self.log)


class HistoryScrubberScriptTests(unittest.TestCase):
    """Exercise the CLI surface without PostgreSQL, psycopg2, or pyaes."""

    @classmethod
    def setUpClass(cls) -> None:
        path = (
            Path(__file__).resolve().parents[1]
            / "scripts"
            / "scrub_private_gold_history.py"
        )
        spec = importlib.util.spec_from_file_location(
            "scrub_private_gold_history", path
        )
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        # ``dataclasses`` resolves ``cls.__module__`` through ``sys.modules``.
        sys.modules[spec.name] = module
        spec.loader.exec_module(module)
        cls.script = module

    def _seal(self, plaintext: str, *, key_id: str = "market-research-v1") -> bytes:
        """Reproduce the research_archive envelope with the same key schedule."""

        from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

        master = b"unit-test-master-key-material-32b!"
        encryption_key = hmac.new(
            master, b"research-archive/encryption/v1", sha256
        ).digest()
        authentication_key = hmac.new(
            master, b"research-archive/authentication/v1", sha256
        ).digest()
        nonce = b"\x11" * 16
        encryptor = Cipher(algorithms.AES(encryption_key), modes.CTR(nonce)).encryptor()
        ciphertext = encryptor.update(plaintext.encode("utf-8")) + encryptor.finalize()
        aad = (
            b"research-archive-v1\0"
            + b"RAW_TEXT"
            + b"\0"
            + key_id.encode("ascii")
            + b"\0"
            + nonce
            + ciphertext
        )
        self.master_key = master
        return (
            b"research-archive-v1\0"
            + nonce
            + ciphertext
            + hmac.new(authentication_key, aad, sha256).digest()
        )

    def test_cli_requires_exactly_one_mode_and_accepts_a_limit(self) -> None:
        dry_run = self.script.parse_args(["--dry-run", "--limit", "25"])
        apply = self.script.parse_args(["--apply"])

        self.assertTrue(dry_run.dry_run)
        self.assertEqual(dry_run.limit, 25)
        self.assertTrue(apply.apply)
        for invalid in (
            [],
            ["--dry-run", "--apply"],
            ["--dry-run", "--limit", "0"],
        ):
            with self.assertRaises(SystemExit, msg=str(invalid)):
                with contextlib.redirect_stderr(io.StringIO()):
                    self.script.parse_args(invalid)

    def test_envelope_round_trip_matches_the_archive_layout(self) -> None:
        plaintext = "114,500,000 فروش 5 تا روز توضیحات: اصلاح 113,520,000"
        envelope = self._seal(plaintext)
        decryptor = self.script.ResearchEnvelopeDecryptor(
            self.master_key, key_id="market-research-v1"
        )

        self.assertEqual(
            decryptor.decrypt(envelope, stored_key_id="market-research-v1"),
            plaintext,
        )
        self.assertIsNone(decryptor.decrypt(envelope, stored_key_id="other-key-id"))
        tampered = bytearray(envelope)
        tampered[-1] ^= 0xFF
        self.assertIsNone(
            decryptor.decrypt(bytes(tampered), stored_key_id="market-research-v1")
        )
        # Also verify the OpenSSL libcrypto backend directly (used in slim containers).
        openssl = self.script._OpenSslAes256Ctr()
        nonce = envelope[len(b"research-archive-v1\0") : len(b"research-archive-v1\0") + 16]
        ct = envelope[len(b"research-archive-v1\0") + 16 : -32]
        enc_key = hmac.new(
            self.master_key, b"research-archive/encryption/v1", sha256
        ).digest()
        self.assertEqual(openssl.decrypt(enc_key, nonce, ct).decode("utf-8"), plaintext)

    def _records_and_results(self):
        records = [
            self.script.ArchivedOffer(
                fact_id=bytes([index]) * 32,
                occurred_at_utc=BASE_MOMENT,
                available_at_utc=BASE_MOMENT + timedelta(seconds=1),
                offer=_scrub_offer(
                    f"archive-{index}", seconds=index * 5, price=BASELINE_TODAY_TOMAN
                ),
            )
            for index in range(3)
        ]
        return records, scrub_private_gold_offers([record.offer for record in records])

    def test_report_counts_offsets_and_redacted_samples(self) -> None:
        records, results = self._records_and_results()
        corrected = replace(
            results[0],
            raw_price_toman=114_500_000,
            clean_price_toman=BASELINE_TODAY_TOMAN,
            scrub_status=CORRECTED_MILLION_OFFSET,
            offset_toman=1_000_000,
            reference_price_toman=BASELINE_TODAY_TOMAN,
            confidence=0.96,
        )

        report = self.script.build_report(
            records,
            [corrected, *results[1:]],
            mode="dry-run",
            stats=Counter({"raw_envelopes": 0}),
            elapsed_seconds=0.5,
        )

        self.assertEqual(report["rows_read"], 3)
        self.assertEqual(report["status_counts"][CORRECTED_MILLION_OFFSET], 1)
        self.assertEqual(report["offset_counts"], {"+1000000": 1})
        self.assertEqual(report["book_counts"], {"PAPER_NORMAL/TODAY": 3})
        self.assertEqual(report["ml_spot_eligible_rows"], 3)
        self.assertEqual(len(report["samples"]), 1)
        self.assertEqual(
            set(report["samples"][0]),
            {
                "fact_digest_prefix",
                "trade_form",
                "settlement",
                "side",
                "scrub_status",
                "raw_price_toman",
                "clean_price_toman",
                "offset_toman",
                "reference_price_toman",
                "confidence",
            },
        )

    def test_apply_batches_rows_and_creates_the_projection(self) -> None:
        records, results = self._records_and_results()
        calls: list[tuple[str, object]] = []

        class _Cursor:
            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def execute(self, sql, params=()):
                calls.append(("ddl", "private_gold_scrubbed_offers" in sql))

        class _Connection:
            def cursor(self):
                return _Cursor()

        fake_extras = types.SimpleNamespace(
            execute_values=lambda cursor, sql, values, page_size=0: calls.append(
                ("values", (len(values), page_size))
            )
        )
        with mock.patch.dict(
            sys.modules,
            {
                "psycopg2": types.SimpleNamespace(extras=fake_extras),
                "psycopg2.extras": fake_extras,
            },
        ):
            written = self.script.apply_results(_Connection(), records, results)

        self.assertEqual(written, 3)
        self.assertEqual(calls[0], ("ddl", True))
        self.assertIn(("values", (3, self.script.WRITE_BATCH_SIZE)), calls)

    def test_archive_reader_extracts_signals_and_drops_raw_text(self) -> None:
        envelope = self._seal("114,750,000 فروش 5 تا با حواله توضیحات: پس‌فردا")
        decryptor = self.script.ResearchEnvelopeDecryptor(
            self.master_key, key_id="market-research-v1"
        )
        row = {
            "fact_id": b"\x02" * 32,
            "occurred_at_utc": BASE_MOMENT,
            "available_at_utc": BASE_MOMENT + timedelta(seconds=1),
            "trade_form": "PAPER_NORMAL",
            "settlement": "TOMORROW",
            "side": "SELL",
            "offered_price_value": "114750000",
            "quantity_value": "5",
            "is_conditional": False,
            "ciphertext": envelope,
            "encryption_key_id": "market-research-v1",
        }
        connection = _FakeArchiveConnection([row])
        stats = Counter()

        records = list(
            self.script.iter_archived_offers(
                connection, limit=1, decryptor=decryptor, stats=stats
            )
        )

        self.assertEqual(stats["raw_decrypted"], 1)
        self.assertEqual(len(records), 1)
        offer = records[0].offer
        self.assertEqual(offer.raw_price_toman, 114_750_000)
        self.assertEqual(offer.desc_signals.deferred_day_tag, "PASFARDA")
        self.assertFalse(hasattr(offer, "raw_text"))
        self.assertEqual(connection.log[0], ("cursor", "private_gold_scrub_reader"))
        self.assertEqual(connection.log[1][2], (1,), "limit must be parameterized")

    def test_archive_reader_accepts_native_psycopg2_positional_tuples(self) -> None:
        envelope = self._seal("114,500,000 فروش 5 تا روز توضیحات: اصلاح 113,520,000")
        decryptor = self.script.ResearchEnvelopeDecryptor(
            self.master_key, key_id="market-research-v1"
        )
        tuple_row = (
            memoryview(b"\x09" * 32),
            BASE_MOMENT,
            BASE_MOMENT + timedelta(seconds=2),
            "PAPER_NORMAL",
            "TODAY",
            "SELL",
            "114500000",
            "5",
            False,
            memoryview(envelope),
            "market-research-v1",
        )
        connection = _FakeArchiveConnection([tuple_row])  # type: ignore[list-item]
        stats = Counter()

        records = list(
            self.script.iter_archived_offers(
                connection, limit=1, decryptor=decryptor, stats=stats
            )
        )

        self.assertEqual(len(records), 1)
        self.assertEqual(stats["raw_decrypted"], 1)
        self.assertEqual(records[0].fact_id, b"\x09" * 32)
        self.assertEqual(
            records[0].offer.desc_signals.explicit_price_toman, 113_520_000
        )

    def test_dry_run_writes_a_json_report_and_never_touches_the_projection(self) -> None:
        rows = [
            {
                "fact_id": bytes([index]) * 32,
                "occurred_at_utc": BASE_MOMENT + timedelta(seconds=index * 5),
                "available_at_utc": BASE_MOMENT + timedelta(seconds=index * 5 + 1),
                "trade_form": "PAPER_NORMAL",
                "settlement": "TODAY",
                "side": "SELL",
                "offered_price_value": str(price),
                "quantity_value": "5",
                "is_conditional": False,
                "ciphertext": None,
                "encryption_key_id": None,
            }
            for index, price in enumerate(
                (
                    BASELINE_TODAY_TOMAN,
                    BASELINE_TODAY_TOMAN,
                    BASELINE_TODAY_TOMAN,
                    114_500_000,
                )
            )
        ]
        connection = _FakeRunConnection(rows)
        report_path = Path(self.enterContext(tempfile.TemporaryDirectory())) / "report.json"
        stdout = io.StringIO()

        with mock.patch.object(self.script, "connect", lambda: connection), \
            mock.patch.object(
                self.script.ResearchEnvelopeDecryptor,
                "from_environment",
                classmethod(lambda cls: None),
            ), \
            contextlib.redirect_stdout(stdout):
            exit_code = self.script.main(
                [
                    "--dry-run",
                    "--limit",
                    str(len(rows)),
                    "--report-json",
                    str(report_path),
                ]
            )

        self.assertEqual(exit_code, 0)
        self.assertTrue(connection.rolled_back)
        self.assertFalse(connection.ddl_executed)
        written = json.loads(report_path.read_text(encoding="utf-8"))
        self.assertEqual(written["mode"], "dry-run")
        self.assertEqual(written["rows_read"], 4)
        self.assertEqual(written["rows_written"], 0)
        self.assertEqual(written["status_counts"][CORRECTED_MILLION_OFFSET], 1)
        self.assertEqual(written["status_counts"][CLEAN], 3)
        self.assertEqual(written["offset_counts"], {"+1000000": 1})
        self.assertEqual(written["book_counts"], {"PAPER_NORMAL/TODAY": 4})
        self.assertIn("report_json", json.loads(stdout.getvalue()))

    def test_apply_mode_writes_and_commits_the_projection(self) -> None:
        rows = [
            {
                "fact_id": b"\x07" * 32,
                "occurred_at_utc": BASE_MOMENT,
                "available_at_utc": BASE_MOMENT + timedelta(seconds=1),
                "trade_form": "PAPER_NORMAL",
                "settlement": "TODAY",
                "side": "SELL",
                "offered_price_value": str(BASELINE_TODAY_TOMAN),
                "quantity_value": "5",
                "is_conditional": False,
                "ciphertext": None,
                "encryption_key_id": None,
            }
        ]
        connection = _FakeRunConnection(rows)
        applied: list[int] = []

        with mock.patch.object(self.script, "connect", lambda: connection), \
            mock.patch.object(
                self.script.ResearchEnvelopeDecryptor,
                "from_environment",
                classmethod(lambda cls: None),
            ), \
            mock.patch.object(
                self.script,
                "apply_results",
                lambda conn, records, results: applied.append(len(records)) or 1,
            ), \
            contextlib.redirect_stdout(io.StringIO()):
            exit_code = self.script.main(["--apply"])

        self.assertEqual(exit_code, 0)
        self.assertEqual(applied, [1])
        self.assertTrue(connection.committed)
        self.assertFalse(connection.ddl_executed)


class _FakeRunConnection(_FakeArchiveConnection):
    def __init__(self, rows: list[dict]) -> None:
        super().__init__(rows)
        self.rolled_back = False
        self.ddl_executed = False
        self.closed = False
        self.committed = False

    def cursor(self, name=None):
        self.log.append(("cursor", name))
        return _FakeRunCursor(self._rows, self.log, self)

    def rollback(self) -> None:
        self.rolled_back = True

    def commit(self) -> None:
        self.committed = True

    def close(self) -> None:
        self.closed = True


class _FakeRunCursor(_FakeArchiveCursor):
    def __init__(self, rows: list[dict], log: list, connection: "_FakeRunConnection"):
        super().__init__(rows, log)
        self._connection = connection

    def execute(self, sql, params=()):
        super().execute(sql, params)
        if "private_gold_scrubbed_offers" in sql:
            self._connection.ddl_executed = True


if __name__ == "__main__":
    unittest.main()
