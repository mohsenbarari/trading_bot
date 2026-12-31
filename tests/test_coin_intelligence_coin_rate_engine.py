"""Offline contract tests for deterministic coin-rate ranges."""

from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
import tempfile
import unittest

from core.market_intelligence.coin_rate_engine import _coin_anchor, build_coin_rate_estimates
from core.market_intelligence.market_contracts import (
    MarketObservation,
    MarketStoreContractError,
    derive_event_key,
)
from core.market_intelligence.market_store import connect_market_store, initialize_market_store, upsert_observation


class CoinRateEngineTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tempdir = tempfile.TemporaryDirectory()
        self.connection = connect_market_store(Path(self.tempdir.name) / "market.sqlite3")
        initialize_market_store(self.connection)

    def tearDown(self) -> None:
        self.connection.close()
        self.tempdir.cleanup()

    def add(self, key: str, *, instrument: str, price: int, unit: str, at: str, settlement: str, form: str, event_type: str = "QUOTE", is_conditional: bool = False, source_code: str = "TEST_RATE", side: str = "MID", attributes: dict[str, object] | None = None) -> None:
        event_key = derive_event_key("rate-engine", key)
        upsert_observation(
            self.connection,
            MarketObservation(
                event_key=event_key, source_code=source_code, source_family="MANUAL_REVIEW",
                event_time_utc=at, available_at_utc=at, instrument=instrument, market_label="TEST_RATE",
                settlement_term=settlement, trade_form=form, event_type=event_type, side=side,
                price=Decimal(price), price_unit=unit, quantity=None, quantity_unit=None,
                is_conditional=is_conditional, attributes=attributes or {},
            ),
        )
        self.connection.execute(
            "UPDATE market_observations SET inserted_at_utc=? WHERE event_key=?",
            (at, event_key),
        )

    def rate(self, code: str, settlement: str):
        return next(item for item in build_coin_rate_estimates(self.connection, as_of_utc="2026-08-04T10:10:00Z") if item.commodity_code == code and item.settlement_term == settlement)

    def rate_at(self, code: str, settlement: str, *, at: str):
        return next(
            item
            for item in build_coin_rate_estimates(self.connection, as_of_utc=at)
            if item.commodity_code == code and item.settlement_term == settlement
        )

    def anchor_at(self, code: str, settlement: str, *, at: str):
        return _coin_anchor(
            self.connection,
            as_of=datetime.fromisoformat(at.replace("Z", "+00:00")).astimezone(timezone.utc),
            code=code,
            settlement=settlement,
        )

    def test_rate_excludes_fact_inserted_after_evaluation_time(self) -> None:
        self.add(
            "late-local-insert",
            instrument="MELTED_GOLD_PRIVATE",
            price=80_300_000,
            unit="TOMAN_PER_MESGHAL_750",
            at="2026-08-04T10:09:30Z",
            settlement="TODAY",
            form="PHYSICAL",
        )
        self.connection.execute(
            "UPDATE market_observations SET inserted_at_utc=?",
            ("2026-08-04T10:10:00.000001Z",),
        )
        self.connection.commit()

        rate = self.rate("BAHAR", "CASH")

        self.assertEqual((rate.status, rate.reason), ("NO_DATA", "NO_FRESH_MELTED"))

    def test_private_minute_prevents_public_cash_and_single_physical_bid_poison(self) -> None:
        self.add("public-117300000", instrument="MELTED_GOLD_AGGREGATE", price=117_300_000, unit="TOMAN_PER_MESGHAL_750", at="2026-08-04T10:09:40Z", settlement="UNKNOWN", form="PHYSICAL", source_code="MELTED_AGGREGATE")
        self.add("physical-bid-112000000", instrument="MELTED_GOLD_PRIVATE", price=112_000_000, unit="TOMAN_PER_MESGHAL_750", at="2026-08-04T10:09:50Z", settlement="TOMORROW", form="PHYSICAL", event_type="OFFER", source_code="PRIVATE_GOLD_CHANNEL")
        self.add("private-minute", instrument="MELTED_GOLD_PRIVATE", price=113_300_000, unit="TOMAN_PER_MESGHAL_750", at="2026-08-04T10:08:59Z", settlement="TOMORROW", form="PAPER_NORMAL", source_code="PRIVATE_GOLD_PAPER_MINUTE")
        # Raw constituents must not be counted again with their minute summary.
        self.add("paper-raw-outlier", instrument="MELTED_GOLD_PRIVATE", price=117_000_000, unit="TOMAN_PER_MESGHAL_750", at="2026-08-04T10:09:55Z", settlement="TOMORROW", form="PAPER_NORMAL", event_type="OFFER", source_code="PRIVATE_GOLD_CHANNEL")
        self.connection.commit()
        cash = self.rate("BAHAR", "CASH")
        tomorrow = self.rate("BAHAR", "TOMORROW")
        self.assertEqual(cash.underlying_source, "PRIVATE_PAPER_TOMORROW_CASH_BRIDGE")
        self.assertEqual(tomorrow.underlying_source, "PRIVATE_PAPER_TOMORROW")
        self.assertEqual(cash.estimated_project_price, 255_250)
        self.assertEqual(tomorrow.estimated_project_price, 255_250)
        self.assertEqual(cash.confidence, "LOW_PAPER_FALLBACK")

    def test_fresh_confirmed_physical_trade_still_outranks_paper_reference(self) -> None:
        self.add("private-minute", instrument="MELTED_GOLD_PRIVATE", price=113_300_000, unit="TOMAN_PER_MESGHAL_750", at="2026-08-04T10:08:59Z", settlement="TOMORROW", form="PAPER_NORMAL", source_code="PRIVATE_GOLD_PAPER_MINUTE")
        self.add("confirmed-physical", instrument="MELTED_GOLD_PRIVATE", price=113_100_000, unit="TOMAN_PER_MESGHAL_750", at="2026-08-04T10:09:20Z", settlement="TOMORROW", form="PHYSICAL", event_type="TRADE", source_code="PRIVATE_GOLD_CHANNEL")
        self.add("isolated-low-bid", instrument="MELTED_GOLD_PRIVATE", price=112_000_000, unit="TOMAN_PER_MESGHAL_750", at="2026-08-04T10:09:50Z", settlement="TOMORROW", form="PHYSICAL", event_type="OFFER", source_code="PRIVATE_GOLD_CHANNEL")
        self.connection.commit()
        rate = self.rate("BAHAR", "TOMORROW")
        self.assertEqual(rate.underlying_source, "PRIVATE_PHYSICAL_TOMORROW")
        self.assertEqual(rate.estimated_project_price, 254_800)

    def test_unsettled_public_physical_price_cannot_establish_cash_authority(self) -> None:
        self.add("public-physical", instrument="MELTED_GOLD_AGGREGATE", price=117_300_000, unit="TOMAN_PER_MESGHAL_750", at="2026-08-04T10:09:40Z", settlement="UNKNOWN", form="PHYSICAL", source_code="MELTED_AGGREGATE")
        self.connection.commit()
        self.assertEqual(self.rate("BAHAR", "CASH").status, "NO_DATA")

    def test_private_minute_unavailable_at_evaluation_time_is_not_used(self) -> None:
        self.add("late-private-minute", instrument="MELTED_GOLD_PRIVATE", price=113_300_000, unit="TOMAN_PER_MESGHAL_750", at="2026-08-04T10:08:59Z", settlement="TOMORROW", form="PAPER_NORMAL", source_code="PRIVATE_GOLD_PAPER_MINUTE")
        self.connection.execute("UPDATE market_observations SET available_at_utc='2026-08-04T10:10:01Z'")
        self.connection.commit()
        self.assertEqual(self.rate("BAHAR", "CASH").status, "NO_DATA")

    def test_historical_anchor_does_not_claim_high_confidence(self) -> None:
        self.add("anchor-gold", instrument="MELTED_GOLD_PRIVATE", price=80_300_000, unit="TOMAN_PER_MESGHAL_750", at="2026-08-04T10:00:00Z", settlement="TODAY", form="PHYSICAL")
        self.add("old-coin", instrument="COIN_IMAM", price=186_900, unit="PROJECT_THOUSAND_TOMAN", at="2026-08-04T10:00:30Z", settlement="CASH", form="PHYSICAL", event_type="TRADE")
        self.add("current-gold", instrument="MELTED_GOLD_PRIVATE", price=81_000_000, unit="TOMAN_PER_MESGHAL_750", at="2026-08-04T10:09:30Z", settlement="TODAY", form="PHYSICAL")
        self.connection.commit()
        rate = self.rate("IMAM", "CASH")
        self.assertEqual(rate.estimated_project_price, 188_500)
        self.assertEqual(rate.anchor_age_seconds, 570)
        self.assertEqual(rate.confidence, "MEDIUM")

    def test_low_date_uses_physical_melted_without_any_coin_offer(self) -> None:
        self.add("gold", instrument="MELTED_GOLD_PRIVATE", price=80_300_000, unit="TOMAN_PER_MESGHAL_750", at="2026-08-04T10:09:30Z", settlement="TODAY", form="PHYSICAL")
        self.connection.commit()
        bahar = self.rate("BAHAR", "CASH")
        self.assertEqual((bahar.status, bahar.method, bahar.estimated_project_price), ("ESTIMATED", "LOW_DATE_MELTED_INTRINSIC", 180_900))
        self.assertEqual(bahar.underlying_age_seconds, 30.0)
        self.assertLess(bahar.upper_project_price - bahar.lower_project_price, 5_000)

    def test_after_close_hold_carries_only_quote_fresh_at_2200_until_2300(self) -> None:
        # Tehran is UTC+03:30: 18:29:30Z is 21:59:30 local.
        self.add("closing-gold", instrument="MELTED_GOLD_PRIVATE", price=80_300_000, unit="TOMAN_PER_MESGHAL_750", at="2026-08-04T18:29:30Z", settlement="TODAY", form="PHYSICAL")
        self.add("closing-imam", instrument="COIN_IMAM", price=186_900, unit="PROJECT_THOUSAND_TOMAN", at="2026-08-04T18:29:40Z", settlement="CASH", form="PHYSICAL", event_type="TRADE")
        self.connection.commit()

        live = self.rate_at("IMAM", "CASH", at="2026-08-04T18:29:50Z")
        held = self.rate_at("IMAM", "CASH", at="2026-08-04T19:15:00Z")
        closed = self.rate_at("IMAM", "CASH", at="2026-08-04T19:30:00Z")

        self.assertEqual(held.status, "ESTIMATED")
        self.assertEqual(held.underlying_age_seconds, 2_730.0)
        self.assertEqual(
            held.underlying_source,
            "PRIVATE_PHYSICAL_TODAY_AFTER_CLOSE_HOLD",
        )
        self.assertTrue(held.method.endswith("_AFTER_CLOSE_HOLD"))
        self.assertGreater(
            held.upper_project_price - held.lower_project_price,
            live.upper_project_price - live.lower_project_price,
        )
        self.assertEqual((closed.status, closed.reason), ("NO_DATA", "NO_FRESH_MELTED"))

    def test_after_close_hold_carries_paper_that_was_fresh_at_close(self) -> None:
        self.add("closing-paper", instrument="MELTED_GOLD_PRIVATE", price=80_500_000, unit="TOMAN_PER_MESGHAL_750", at="2026-08-04T18:28:00Z", settlement="TOMORROW", form="PAPER_NORMAL")
        self.add("closing-imam", instrument="COIN_IMAM", price=187_000, unit="PROJECT_THOUSAND_TOMAN", at="2026-08-04T18:28:30Z", settlement="TOMORROW", form="PHYSICAL", event_type="OFFER")
        self.connection.commit()

        held = self.rate_at("IMAM", "TOMORROW", at="2026-08-04T19:20:00Z")

        self.assertEqual(held.status, "ESTIMATED")
        self.assertEqual(
            held.underlying_source,
            "PRIVATE_PAPER_TOMORROW_AFTER_CLOSE_HOLD",
        )
        self.assertEqual(held.confidence, "LOW_PAPER_FALLBACK")

    def test_after_close_hold_does_not_revive_quote_stale_before_close(self) -> None:
        # This paper quote was already 181 seconds old at 22:00 and therefore
        # cannot gain a new lifetime merely because the product remains open.
        self.add("stale-before-close", instrument="MELTED_GOLD_PRIVATE", price=80_500_000, unit="TOMAN_PER_MESGHAL_750", at="2026-08-04T18:26:59Z", settlement="TOMORROW", form="PAPER_NORMAL")
        self.add("imam", instrument="COIN_IMAM", price=187_000, unit="PROJECT_THOUSAND_TOMAN", at="2026-08-04T18:27:00Z", settlement="TOMORROW", form="PHYSICAL", event_type="OFFER")
        self.connection.commit()

        rate = self.rate_at("IMAM", "TOMORROW", at="2026-08-04T19:00:00Z")

        self.assertEqual((rate.status, rate.reason), ("NO_DATA", "NO_FRESH_MELTED"))

    def test_low_date_does_not_carry_multi_hour_market_premium(self) -> None:
        self.add("old-gold", instrument="MELTED_GOLD_PRIVATE", price=78_000_000, unit="TOMAN_PER_MESGHAL_750", at="2026-08-04T07:00:00Z", settlement="TODAY", form="PHYSICAL")
        self.add("stale-bahar", instrument="COIN_BAHAR", price=190_000, unit="PROJECT_THOUSAND_TOMAN", at="2026-08-04T07:05:00Z", settlement="CASH", form="PHYSICAL", event_type="TRADE")
        self.add("current-gold", instrument="MELTED_GOLD_PRIVATE", price=80_300_000, unit="TOMAN_PER_MESGHAL_750", at="2026-08-04T10:09:30Z", settlement="TODAY", form="PHYSICAL")
        self.connection.commit()

        bahar = self.rate("BAHAR", "CASH")

        self.assertEqual(
            (bahar.status, bahar.method, bahar.estimated_project_price),
            ("ESTIMATED", "LOW_DATE_MELTED_INTRINSIC", 180_900),
        )
        self.assertIsNone(bahar.anchor_age_seconds)

    def test_comparable_physical_condition_is_used_but_outlier_condition_is_not(self) -> None:
        self.add("normal-1", instrument="MELTED_GOLD_PRIVATE", price=80_300_000, unit="TOMAN_PER_MESGHAL_750", at="2026-08-04T10:09:00Z", settlement="TODAY", form="PHYSICAL", event_type="OFFER")
        self.add("normal-2", instrument="MELTED_GOLD_PRIVATE", price=80_310_000, unit="TOMAN_PER_MESGHAL_750", at="2026-08-04T10:09:05Z", settlement="TODAY", form="PHYSICAL", event_type="OFFER")
        self.add("comparable", instrument="MELTED_GOLD_PRIVATE", price=80_320_000, unit="TOMAN_PER_MESGHAL_750", at="2026-08-04T10:09:10Z", settlement="TODAY", form="PHYSICAL", event_type="OFFER", is_conditional=True)
        for index, at in enumerate(("15", "20", "25"), start=1):
            self.add(f"outlier-{index}", instrument="MELTED_GOLD_PRIVATE", price=82_000_000, unit="TOMAN_PER_MESGHAL_750", at=f"2026-08-04T10:09:{at}Z", settlement="TODAY", form="PHYSICAL", event_type="OFFER", is_conditional=True)
        self.connection.commit()

        bahar = self.rate("BAHAR", "CASH")

        self.assertEqual((bahar.status, bahar.underlying_source), ("ESTIMATED", "PRIVATE_PHYSICAL_TODAY"))
        self.assertEqual(bahar.estimated_project_price, 180_950)

    def test_same_coin_anchor_moves_with_new_underlying_price(self) -> None:
        self.add("gold-old", instrument="MELTED_GOLD_PRIVATE", price=80_300_000, unit="TOMAN_PER_MESGHAL_750", at="2026-08-04T10:00:00Z", settlement="TODAY", form="PHYSICAL")
        self.add("gold-now", instrument="MELTED_GOLD_PRIVATE", price=81_000_000, unit="TOMAN_PER_MESGHAL_750", at="2026-08-04T10:09:30Z", settlement="TODAY", form="PHYSICAL")
        self.add("imam", instrument="COIN_IMAM", price=186_900, unit="PROJECT_THOUSAND_TOMAN", at="2026-08-04T10:01:00Z", settlement="CASH", form="PHYSICAL", event_type="TRADE")
        self.connection.commit()
        imam = self.rate("IMAM", "CASH")
        self.assertEqual((imam.status, imam.method, imam.estimated_project_price), ("ESTIMATED", "SAME_SETTLEMENT_COIN_ANCHOR_TRANSFER", 188_500))
        self.assertLess(imam.upper_project_price - imam.lower_project_price, 6_000)

    def test_newest_trade_time_wins_over_later_inserted_backfill(self) -> None:
        self.add("gold-old", instrument="MELTED_GOLD_PRIVATE", price=80_300_000, unit="TOMAN_PER_MESGHAL_750", at="2026-08-04T10:00:00Z", settlement="TODAY", form="PHYSICAL")
        self.add("newer-trade", instrument="COIN_IMAM", price=186_900, unit="PROJECT_THOUSAND_TOMAN", at="2026-08-04T10:05:00Z", settlement="CASH", form="PHYSICAL", event_type="TRADE")
        # Backfill is inserted later (larger id) but represents an older event.
        self.add("older-backfill", instrument="COIN_IMAM", price=180_000, unit="PROJECT_THOUSAND_TOMAN", at="2026-08-04T10:01:00Z", settlement="CASH", form="PHYSICAL", event_type="TRADE")
        self.add("gold-now", instrument="MELTED_GOLD_PRIVATE", price=81_000_000, unit="TOMAN_PER_MESGHAL_750", at="2026-08-04T10:09:30Z", settlement="TODAY", form="PHYSICAL")
        self.connection.commit()

        imam = self.rate("IMAM", "CASH")

        self.assertEqual(imam.method, "SAME_SETTLEMENT_COIN_ANCHOR_TRANSFER")
        self.assertEqual(imam.anchor_age_seconds, 300.0)
        self.assertEqual(imam.estimated_project_price, 188_500)

    def test_days_old_trade_does_not_mask_new_same_day_offer(self) -> None:
        self.add("old-gold", instrument="MELTED_GOLD_PRIVATE", price=78_000_000, unit="TOMAN_PER_MESGHAL_750", at="2026-08-01T10:00:00Z", settlement="TODAY", form="PHYSICAL")
        self.add("old-trade", instrument="COIN_IMAM", price=190_000, unit="PROJECT_THOUSAND_TOMAN", at="2026-08-01T10:01:00Z", settlement="CASH", form="PHYSICAL", event_type="TRADE")
        self.add("fresh-gold", instrument="MELTED_GOLD_PRIVATE", price=80_300_000, unit="TOMAN_PER_MESGHAL_750", at="2026-08-04T10:00:00Z", settlement="TODAY", form="PHYSICAL")
        self.add("fresh-offer", instrument="COIN_IMAM", price=186_900, unit="PROJECT_THOUSAND_TOMAN", at="2026-08-04T10:01:00Z", settlement="CASH", form="PHYSICAL", event_type="OFFER")
        self.add("current-gold", instrument="MELTED_GOLD_PRIVATE", price=81_000_000, unit="TOMAN_PER_MESGHAL_750", at="2026-08-04T10:09:30Z", settlement="TODAY", form="PHYSICAL")
        self.connection.commit()

        imam = self.rate("IMAM", "CASH")

        self.assertEqual(imam.anchor_age_seconds, 540.0)
        self.assertEqual(imam.estimated_project_price, 188_500)

    def test_nearby_confirmed_trade_remains_stronger_than_newer_offer(self) -> None:
        self.add("anchor-gold", instrument="MELTED_GOLD_PRIVATE", price=80_300_000, unit="TOMAN_PER_MESGHAL_750", at="2026-08-04T10:00:00Z", settlement="TODAY", form="PHYSICAL")
        self.add("nearby-trade", instrument="COIN_IMAM", price=186_900, unit="PROJECT_THOUSAND_TOMAN", at="2026-08-04T10:04:00Z", settlement="CASH", form="PHYSICAL", event_type="TRADE")
        self.add("newer-offer", instrument="COIN_IMAM", price=190_000, unit="PROJECT_THOUSAND_TOMAN", at="2026-08-04T10:08:00Z", settlement="CASH", form="PHYSICAL", event_type="OFFER")
        self.add("current-gold", instrument="MELTED_GOLD_PRIVATE", price=81_000_000, unit="TOMAN_PER_MESGHAL_750", at="2026-08-04T10:09:30Z", settlement="TODAY", form="PHYSICAL")
        self.connection.commit()

        imam = self.rate("IMAM", "CASH")

        self.assertEqual(imam.anchor_age_seconds, 360.0)
        self.assertEqual(imam.estimated_project_price, 188_500)

    def test_nonfallback_anchor_transfer_does_not_mix_melted_sources(self) -> None:
        self.add("public-anchor-gold", instrument="MELTED_GOLD_AGGREGATE", price=75_000_000, unit="TOMAN_PER_MESGHAL_750", at="2026-08-04T10:00:00Z", settlement="UNKNOWN", form="PHYSICAL", source_code="MELTED_AGGREGATE")
        self.add("newer-incompatible-offer", instrument="COIN_IMAM", price=190_000, unit="PROJECT_THOUSAND_TOMAN", at="2026-08-04T10:01:00Z", settlement="CASH", form="PHYSICAL", event_type="OFFER")
        self.add("private-anchor-gold", instrument="MELTED_GOLD_PRIVATE", price=80_300_000, unit="TOMAN_PER_MESGHAL_750", at="2026-08-04T09:40:00Z", settlement="TODAY", form="PHYSICAL")
        self.add("older-compatible-offer", instrument="COIN_IMAM", price=186_900, unit="PROJECT_THOUSAND_TOMAN", at="2026-08-04T09:41:00Z", settlement="CASH", form="PHYSICAL", event_type="OFFER")
        self.add("current-gold", instrument="MELTED_GOLD_PRIVATE", price=81_000_000, unit="TOMAN_PER_MESGHAL_750", at="2026-08-04T10:09:30Z", settlement="TODAY", form="PHYSICAL")
        self.connection.commit()

        imam = self.rate("IMAM", "CASH")

        self.assertEqual(imam.anchor_age_seconds, 1_740.0)
        self.assertEqual(imam.estimated_project_price, 188_500)

    def test_stale_trade_does_not_mask_fresh_offer_anchor(self) -> None:
        self.add(
            "stale-one-gram-trade",
            instrument="COIN_ONE_GRAM",
            price=20_000,
            unit="PROJECT_THOUSAND_TOMAN",
            at="2026-08-01T09:59:59Z",
            settlement="CASH",
            form="PHYSICAL",
            event_type="TRADE",
        )
        self.add(
            "fresh-one-gram-offer",
            instrument="COIN_ONE_GRAM",
            price=21_000,
            unit="PROJECT_THOUSAND_TOMAN",
            at="2026-08-08T09:59:00Z",
            settlement="CASH",
            form="PHYSICAL",
            event_type="OFFER",
        )
        self.connection.commit()

        anchor = self.anchor_at("ONE_GRAM", "CASH", at="2026-08-08T10:00:00Z")

        self.assertIsNotNone(anchor)
        assert anchor is not None
        self.assertEqual(anchor[0], 21_000)
        self.assertEqual(anchor[1].isoformat(), "2026-08-08T09:59:00+00:00")

    def test_fresh_trade_is_preferred_over_fresh_offer_anchor(self) -> None:
        self.add(
            "fresh-one-gram-offer",
            instrument="COIN_ONE_GRAM",
            price=21_000,
            unit="PROJECT_THOUSAND_TOMAN",
            at="2026-08-08T09:59:00Z",
            settlement="CASH",
            form="PHYSICAL",
            event_type="OFFER",
        )
        self.add(
            "fresh-one-gram-trade",
            instrument="COIN_ONE_GRAM",
            price=20_500,
            unit="PROJECT_THOUSAND_TOMAN",
            at="2026-08-08T09:58:00Z",
            settlement="CASH",
            form="PHYSICAL",
            event_type="TRADE",
        )
        self.connection.commit()

        anchor = self.anchor_at("ONE_GRAM", "CASH", at="2026-08-08T10:00:00Z")

        self.assertIsNotNone(anchor)
        assert anchor is not None
        self.assertEqual(anchor[0], 20_500)
        self.assertEqual(anchor[1].isoformat(), "2026-08-08T09:58:00+00:00")

    def test_trade_without_point_in_time_underlying_does_not_mask_offer(self) -> None:
        self.add(
            "trade-without-underlying",
            instrument="COIN_IMAM",
            price=186_000,
            unit="PROJECT_THOUSAND_TOMAN",
            at="2026-08-04T10:01:00Z",
            settlement="TOMORROW",
            form="PHYSICAL",
            event_type="TRADE",
        )
        self.add(
            "offer-with-underlying",
            instrument="COIN_IMAM",
            price=187_000,
            unit="PROJECT_THOUSAND_TOMAN",
            at="2026-08-04T10:09:00Z",
            settlement="TOMORROW",
            form="PHYSICAL",
            event_type="OFFER",
        )
        self.add(
            "offer-underlying",
            instrument="MELTED_GOLD_PRIVATE",
            price=80_300_000,
            unit="TOMAN_PER_MESGHAL_750",
            at="2026-08-04T10:08:30Z",
            settlement="TOMORROW",
            form="PAPER_NORMAL",
        )
        self.add(
            "current-underlying",
            instrument="MELTED_GOLD_PRIVATE",
            price=81_000_000,
            unit="TOMAN_PER_MESGHAL_750",
            at="2026-08-04T10:09:30Z",
            settlement="TOMORROW",
            form="PAPER_NORMAL",
        )
        self.connection.commit()

        imam = self.rate("IMAM", "TOMORROW")

        self.assertEqual(imam.status, "ESTIMATED")
        self.assertTrue(
            imam.method.startswith("SAME_SETTLEMENT_COIN_ANCHOR_TRANSFER")
        )
        self.assertEqual(imam.anchor_age_seconds, 60.0)

    def test_all_stale_coin_anchors_abstain(self) -> None:
        self.add(
            "stale-one-gram-offer",
            instrument="COIN_ONE_GRAM",
            price=21_000,
            unit="PROJECT_THOUSAND_TOMAN",
            at="2026-08-01T09:59:59Z",
            settlement="CASH",
            form="PHYSICAL",
            event_type="OFFER",
        )
        self.add(
            "older-one-gram-trade",
            instrument="COIN_ONE_GRAM",
            price=20_500,
            unit="PROJECT_THOUSAND_TOMAN",
            at="2026-08-01T09:00:00Z",
            settlement="CASH",
            form="PHYSICAL",
            event_type="TRADE",
        )
        self.connection.commit()

        anchor = self.anchor_at("ONE_GRAM", "CASH", at="2026-08-08T10:00:00Z")

        self.assertIsNone(anchor)

    def test_coin_anchor_at_exact_seven_day_boundary_is_fresh(self) -> None:
        self.add(
            "boundary-one-gram-trade",
            instrument="COIN_ONE_GRAM",
            price=20_500,
            unit="PROJECT_THOUSAND_TOMAN",
            at="2026-08-01T10:00:00Z",
            settlement="CASH",
            form="PHYSICAL",
            event_type="TRADE",
        )
        self.connection.commit()

        anchor = self.anchor_at("ONE_GRAM", "CASH", at="2026-08-08T10:00:00Z")

        self.assertIsNotNone(anchor)
        assert anchor is not None
        self.assertEqual(anchor[0], 20_500)
        self.assertEqual(anchor[1].isoformat(), "2026-08-01T10:00:00+00:00")

    def test_future_trade_is_ignored_instead_of_becoming_age_zero(self) -> None:
        self.add(
            "fresh-one-gram-offer",
            instrument="COIN_ONE_GRAM",
            price=21_000,
            unit="PROJECT_THOUSAND_TOMAN",
            at="2026-08-08T09:59:00Z",
            settlement="CASH",
            form="PHYSICAL",
            event_type="OFFER",
        )
        self.add(
            "future-one-gram-trade",
            instrument="COIN_ONE_GRAM",
            price=20_500,
            unit="PROJECT_THOUSAND_TOMAN",
            at="2026-08-08T10:00:01Z",
            settlement="CASH",
            form="PHYSICAL",
            event_type="TRADE",
        )
        self.connection.execute(
            "UPDATE market_observations SET inserted_at_utc=? WHERE event_key=?",
            (
                "2026-08-08T09:59:30Z",
                derive_event_key("rate-engine", "future-one-gram-trade"),
            ),
        )
        self.connection.commit()

        anchor = self.anchor_at("ONE_GRAM", "CASH", at="2026-08-08T10:00:00Z")

        self.assertIsNotNone(anchor)
        assert anchor is not None
        self.assertEqual(anchor[0], 21_000)

    def test_invalid_anchor_timestamp_remains_fail_closed(self) -> None:
        self.add(
            "invalid-one-gram-trade",
            instrument="COIN_ONE_GRAM",
            price=20_500,
            unit="PROJECT_THOUSAND_TOMAN",
            at="2026-08-08T09:59:00Z",
            settlement="CASH",
            form="PHYSICAL",
            event_type="TRADE",
        )
        self.connection.execute(
            "UPDATE market_observations SET event_time_utc=? WHERE event_key=?",
            (
                "0000",
                derive_event_key("rate-engine", "invalid-one-gram-trade"),
            ),
        )
        self.connection.commit()

        with self.assertRaisesRegex(
            MarketStoreContractError,
            "coin_anchor_event_time_utc_invalid",
        ):
            self.anchor_at("ONE_GRAM", "CASH", at="2026-08-08T10:00:00Z")

    def test_paper_fallback_is_visible_and_no_high_coin_anchor_abstains(self) -> None:
        self.add("paper", instrument="MELTED_GOLD_PRIVATE", price=80_500_000, unit="TOMAN_PER_MESGHAL_750", at="2026-08-04T10:09:30Z", settlement="TOMORROW", form="PAPER_NORMAL")
        self.connection.commit()
        low = self.rate("QUARTER_LOW_DATE", "TOMORROW")
        high = self.rate("IMAM", "TOMORROW")
        self.assertEqual((low.status, low.confidence), ("ESTIMATED", "LOW_PAPER_FALLBACK"))
        self.assertEqual((high.status, high.reason), ("NO_DATA", "NO_SAFE_SAME_COMMODITY_ANCHOR"))

    def test_fresh_tomorrow_paper_bridges_quiet_cash_book(self) -> None:
        """Cash must not go blank after physical quotes age out post-bank-hours."""

        self.add("cash-physical", instrument="MELTED_GOLD_PRIVATE", price=80_300_000, unit="TOMAN_PER_MESGHAL_750", at="2026-08-04T10:00:00Z", settlement="TODAY", form="PHYSICAL")
        self.add("cash-imam", instrument="COIN_IMAM", price=186_900, unit="PROJECT_THOUSAND_TOMAN", at="2026-08-04T10:01:00Z", settlement="CASH", form="PHYSICAL", event_type="TRADE")
        self.add("tomorrow-paper", instrument="MELTED_GOLD_PRIVATE", price=81_000_000, unit="TOMAN_PER_MESGHAL_750", at="2026-08-04T10:19:30Z", settlement="TOMORROW", form="PAPER_NORMAL")
        self.connection.commit()

        imam = self.rate_at("IMAM", "CASH", at="2026-08-04T10:20:00Z")

        self.assertEqual((imam.status, imam.confidence), ("ESTIMATED", "LOW_PAPER_FALLBACK"))
        self.assertEqual(imam.underlying_source, "PRIVATE_PAPER_TOMORROW_CASH_BRIDGE")
        self.assertEqual(imam.estimated_project_price, 188_500)
        self.assertNotEqual(imam.reason, "NO_FRESH_MELTED")

    def test_unsettled_aggregate_paper_is_last_resort_low_confidence_only(self) -> None:
        """A live aggregate quote keeps preview useful without price authority."""

        self.add(
            "cash-imam-anchor",
            instrument="COIN_IMAM",
            price=186_900,
            unit="PROJECT_THOUSAND_TOMAN",
            at="2026-08-04T10:01:00Z",
            settlement="CASH",
            form="PHYSICAL",
            event_type="TRADE",
        )
        self.add(
            "tomorrow-imam-anchor",
            instrument="COIN_IMAM",
            price=187_300,
            unit="PROJECT_THOUSAND_TOMAN",
            at="2026-08-04T10:01:00Z",
            settlement="TOMORROW",
            form="PHYSICAL",
            event_type="TRADE",
        )
        self.add(
            "unsettled-public-paper-anchor",
            instrument="MELTED_GOLD_AGGREGATE",
            price=80_300_000,
            unit="TOMAN_PER_MESGHAL_750",
            at="2026-08-04T10:00:00Z",
            settlement="UNKNOWN",
            form="PAPER_NORMAL",
            source_code="MELTED_AGGREGATE",
        )
        self.add(
            "unsettled-public-paper",
            instrument="MELTED_GOLD_AGGREGATE",
            price=81_000_000,
            unit="TOMAN_PER_MESGHAL_750",
            at="2026-08-04T10:09:30Z",
            settlement="UNKNOWN",
            form="PAPER_NORMAL",
            source_code="MELTED_AGGREGATE",
        )
        self.connection.commit()

        cash = self.rate("IMAM", "CASH")
        tomorrow = self.rate("IMAM", "TOMORROW")

        self.assertEqual((cash.status, cash.confidence), ("ESTIMATED", "LOW_PAPER_FALLBACK"))
        self.assertEqual(
            cash.underlying_source,
            "PUBLIC_PAPER_UNSPECIFIED_CASH_BRIDGE",
        )
        self.assertEqual(
            (tomorrow.status, tomorrow.confidence, tomorrow.underlying_source),
            (
                "ESTIMATED",
                "LOW_PAPER_FALLBACK",
                "PUBLIC_PAPER_UNSPECIFIED_TOMORROW_BRIDGE",
            ),
        )

    def test_settled_flow_outranks_unsettled_aggregate_paper(self) -> None:
        self.add(
            "settled-flow",
            instrument="MELTED_GOLD_FLOW",
            price=80_700_000,
            unit="TOMAN_PER_MESGHAL_750",
            at="2026-08-04T10:09:20Z",
            settlement="TOMORROW",
            form="PAPER_NORMAL",
            source_code="MELTED_FLOW",
        )
        self.add(
            "unsettled-aggregate",
            instrument="MELTED_GOLD_AGGREGATE",
            price=81_000_000,
            unit="TOMAN_PER_MESGHAL_750",
            at="2026-08-04T10:09:30Z",
            settlement="UNKNOWN",
            form="PAPER_NORMAL",
            source_code="MELTED_AGGREGATE",
        )
        self.connection.commit()

        rate = self.rate("QUARTER_LOW_DATE", "TOMORROW")

        self.assertEqual(rate.underlying_source, "PUBLIC_PAPER_TOMORROW")

    def test_paper_up_regime_only_widens_positive_side_with_a_bounded_interval(self) -> None:
        for index, price in enumerate((80_000_000, 80_020_000, 80_100_000, 80_400_000), start=6):
            self.add(f"paper-{index}", instrument="MELTED_GOLD_PRIVATE", price=price, unit="TOMAN_PER_MESGHAL_750", at=f"2026-08-04T10:{index:02d}:00Z", settlement="TOMORROW", form="PAPER_NORMAL", source_code="PRIVATE_GOLD_PAPER_MINUTE")
        self.connection.commit()
        low = self.rate("BAHAR", "TOMORROW")
        self.assertEqual(low.market_regime, "UP")
        self.assertGreaterEqual(low.upper_project_price - low.estimated_project_price, low.estimated_project_price - low.lower_project_price)
        self.assertLess(low.upper_project_price - low.lower_project_price, 5_000)

    def test_tomorrow_anchor_uses_same_form_paper_herat_basis(self) -> None:
        self.add("gold-old", instrument="MELTED_GOLD_PRIVATE", price=80_300_000, unit="TOMAN_PER_MESGHAL_750", at="2026-08-04T10:00:00Z", settlement="TOMORROW", form="PAPER_NORMAL")
        self.add("gold-now", instrument="MELTED_GOLD_PRIVATE", price=81_000_000, unit="TOMAN_PER_MESGHAL_750", at="2026-08-04T10:09:30Z", settlement="TOMORROW", form="PAPER_NORMAL")
        self.add("imam", instrument="COIN_IMAM", price=186_900, unit="PROJECT_THOUSAND_TOMAN", at="2026-08-04T10:01:00Z", settlement="TOMORROW", form="PHYSICAL", event_type="TRADE")
        self.add("herat-old", instrument="USD_HERAT", price=100_000, unit="TOMAN_PER_USD", at="2026-08-04T10:00:00Z", settlement="TOMORROW", form="PAPER_NORMAL")
        self.add("herat-now", instrument="USD_HERAT", price=102_000, unit="TOMAN_PER_USD", at="2026-08-04T10:09:30Z", settlement="TOMORROW", form="PAPER_NORMAL")
        self.connection.commit()
        imam = self.rate("IMAM", "TOMORROW")
        self.assertEqual(imam.estimated_project_price, 188_750)
        self.assertEqual(imam.herat_source, "HERAT_PAPER_TOMORROW")
        self.assertIn("HERAT_BASIS_BRIDGE", imam.method)
        self.assertGreater(imam.herat_basis_relative, 0.01)

    def test_private_paper_minute_survives_lag_up_to_300s_while_raw_paper_expires_at_180s(self) -> None:
        self.add("pm", instrument="MELTED_GOLD_PRIVATE", price=81_000_000, unit="TOMAN_PER_MESGHAL_750", at="2026-08-04T10:05:30Z", settlement="TOMORROW", form="PAPER_NORMAL", source_code="PRIVATE_GOLD_PAPER_MINUTE")
        self.add("imam", instrument="COIN_IMAM", price=186_900, unit="PROJECT_THOUSAND_TOMAN", at="2026-08-04T10:05:40Z", settlement="TOMORROW", form="PHYSICAL", event_type="TRADE")
        self.connection.commit()
        # 270s after 10:05:30Z -> still valid for PRIVATE_GOLD_PAPER_MINUTE (<300s)
        valid = self.rate_at("IMAM", "TOMORROW", at="2026-08-04T10:10:00Z")
        self.assertEqual((valid.status, valid.underlying_source), ("ESTIMATED", "PRIVATE_PAPER_TOMORROW"))
        # 301s after 10:05:30Z -> expires
        expired = self.rate_at("IMAM", "TOMORROW", at="2026-08-04T10:10:31Z")
        self.assertEqual((expired.status, expired.reason), ("NO_DATA", "NO_FRESH_MELTED"))

        # Raw non-minute PAPER_NORMAL still expires at 181s
        self.add("raw-paper", instrument="MELTED_GOLD_PRIVATE", price=81_000_000, unit="TOMAN_PER_MESGHAL_750", at="2026-08-05T10:06:59Z", settlement="TOMORROW", form="PAPER_NORMAL", source_code="PRIVATE_GOLD_CHANNEL")
        self.connection.commit()
        raw_expired = self.rate_at("BAHAR", "TOMORROW", at="2026-08-05T10:10:00Z")
        self.assertEqual((raw_expired.status, raw_expired.reason), ("NO_DATA", "NO_FRESH_MELTED"))

    def test_four_level_settlement_routes_today_to_cash_and_isolates_day_after_tomorrow(self) -> None:
        self.add("g-today", instrument="MELTED_GOLD_PRIVATE", price=80_000_000, unit="TOMAN_PER_MESGHAL_750", at="2026-08-04T10:09:00Z", settlement="TODAY", form="PHYSICAL")
        self.add("g-tom", instrument="MELTED_GOLD_PRIVATE", price=80_000_000, unit="TOMAN_PER_MESGHAL_750", at="2026-08-04T10:09:00Z", settlement="TOMORROW", form="PHYSICAL")
        self.add("imam-today", instrument="COIN_IMAM", price=185_000, unit="PROJECT_THOUSAND_TOMAN", at="2026-08-04T10:09:10Z", settlement="TODAY", form="PHYSICAL", event_type="TRADE", source_code="GROUP_2")
        self.add("imam-dat", instrument="COIN_IMAM", price=195_000, unit="PROJECT_THOUSAND_TOMAN", at="2026-08-04T10:09:20Z", settlement="DAY_AFTER_TOMORROW", form="PHYSICAL", event_type="TRADE", source_code="GROUP_2")
        self.connection.commit()

        cash = self.rate("IMAM", "CASH")
        tom = self.rate("IMAM", "TOMORROW")
        self.assertEqual((cash.status, cash.estimated_project_price), ("ESTIMATED", 185_000))
        self.assertEqual((tom.status, tom.reason), ("NO_DATA", "NO_SAFE_SAME_COMMODITY_ANCHOR"))

    def test_cross_settlement_tomorrow_to_cash_bridges_missing_and_stale_cash_only(self) -> None:
        # Build 4 causal TOMORROW/CASH IMAM pairs + fresh TOMORROW trade + gold
        for idx, day in enumerate(("01", "02", "03", "04"), start=1):
            ts_c = f"2026-08-{day}T10:01:00Z"
            ts_t = f"2026-08-{day}T10:02:00Z"
            self.add(f"g-t-{idx}", instrument="MELTED_GOLD_PRIVATE", price=80_000_000, unit="TOMAN_PER_MESGHAL_750", at=ts_c, settlement="TODAY", form="PHYSICAL")
            self.add(f"g-m-{idx}", instrument="MELTED_GOLD_PRIVATE", price=80_400_000, unit="TOMAN_PER_MESGHAL_750", at=ts_t, settlement="TOMORROW", form="PHYSICAL")
            self.add(f"i-c-{idx}", instrument="COIN_IMAM", price=185_000, unit="PROJECT_THOUSAND_TOMAN", at=ts_c, settlement="CASH", form="PHYSICAL", event_type="TRADE")
            if idx < 4:
                self.add(f"i-t-{idx}", instrument="COIN_IMAM", price=186_850, unit="PROJECT_THOUSAND_TOMAN", at=ts_t, settlement="TOMORROW", form="PHYSICAL", event_type="TRADE")
        # At day 04 10:05 only TOMORROW trades at 188,850 while gold is unchanged -> CASH anchor from 10:01 (4m) is still fresh!
        self.add("g-t-now", instrument="MELTED_GOLD_PRIVATE", price=80_000_000, unit="TOMAN_PER_MESGHAL_750", at="2026-08-04T10:04:30Z", settlement="TODAY", form="PHYSICAL")
        self.add("g-m-now", instrument="MELTED_GOLD_PRIVATE", price=80_400_000, unit="TOMAN_PER_MESGHAL_750", at="2026-08-04T10:04:30Z", settlement="TOMORROW", form="PHYSICAL")
        self.add("i-t-now", instrument="COIN_IMAM", price=188_850, unit="PROJECT_THOUSAND_TOMAN", at="2026-08-04T10:04:40Z", settlement="TOMORROW", form="PHYSICAL", event_type="TRADE")
        self.connection.commit()

        # When CASH anchor is 4m old (< 15m), CASH stays anchored at 185,000 without TOMORROW leakage
        fresh_cash = self.rate_at("IMAM", "CASH", at="2026-08-04T10:05:00Z")
        self.assertEqual(fresh_cash.estimated_project_price, 185_000)

        # At day 04 10:25 CASH anchor from 10:01 is 24m old (> 15m) -> blends smoothly toward TOMORROW - 1% carry
        self.add("g-t-later", instrument="MELTED_GOLD_PRIVATE", price=80_000_000, unit="TOMAN_PER_MESGHAL_750", at="2026-08-04T10:24:30Z", settlement="TODAY", form="PHYSICAL")
        self.add("g-m-later", instrument="MELTED_GOLD_PRIVATE", price=80_400_000, unit="TOMAN_PER_MESGHAL_750", at="2026-08-04T10:24:30Z", settlement="TOMORROW", form="PHYSICAL")
        self.add("i-t-later", instrument="COIN_IMAM", price=190_000, unit="PROJECT_THOUSAND_TOMAN", at="2026-08-04T10:24:40Z", settlement="TOMORROW", form="PHYSICAL", event_type="TRADE")
        self.connection.commit()
        stale_cash = self.rate_at("IMAM", "CASH", at="2026-08-04T10:25:00Z")
        self.assertGreater(stale_cash.estimated_project_price, 185_200)
        self.assertLess(stale_cash.estimated_project_price, 188_500)

    def test_post_trade_one_sided_crossing_shifts_and_passive_bid_does_not(self) -> None:
        self.add("gold", instrument="MELTED_GOLD_PRIVATE", price=80_000_000, unit="TOMAN_PER_MESGHAL_750", at="2026-08-04T10:08:00Z", settlement="TOMORROW", form="PHYSICAL")
        self.add("trade", instrument="COIN_IMAM", price=187_000, unit="PROJECT_THOUSAND_TOMAN", at="2026-08-04T10:08:10Z", settlement="TOMORROW", form="PHYSICAL", event_type="TRADE", source_code="GROUP_2")
        self.add("higher-bid", instrument="COIN_IMAM", price=188_000, unit="PROJECT_THOUSAND_TOMAN", at="2026-08-04T10:09:10Z", settlement="TOMORROW", form="PHYSICAL", event_type="OFFER", side="BUY", source_code="GROUP_2")
        self.connection.commit()
        shifted = self.rate("IMAM", "TOMORROW")
        self.assertGreater(shifted.estimated_project_price, 187_200)

        # Passive bid BELOW the last trade must NOT drag the trade down
        self.add("gold-2", instrument="MELTED_GOLD_PRIVATE", price=80_000_000, unit="TOMAN_PER_MESGHAL_750", at="2026-08-05T10:08:00Z", settlement="TOMORROW", form="PHYSICAL")
        self.add("trade-2", instrument="COIN_IMAM", price=187_000, unit="PROJECT_THOUSAND_TOMAN", at="2026-08-05T10:08:10Z", settlement="TOMORROW", form="PHYSICAL", event_type="TRADE", source_code="GROUP_2")
        self.add("passive-bid", instrument="COIN_IMAM", price=186_200, unit="PROJECT_THOUSAND_TOMAN", at="2026-08-05T10:09:10Z", settlement="TOMORROW", form="PHYSICAL", event_type="OFFER", side="BUY", source_code="GROUP_2")
        self.connection.commit()
        unshifted = self.rate_at("IMAM", "TOMORROW", at="2026-08-05T10:10:00Z")
        self.assertEqual(unshifted.estimated_project_price, 187_000)

    def test_low_severity_conditional_fallback_only_when_unconditional_stale_and_blocks_high_severity(self) -> None:
        self.add("gold", instrument="MELTED_GOLD_PRIVATE", price=80_000_000, unit="TOMAN_PER_MESGHAL_750", at="2026-08-04T10:09:00Z", settlement="TOMORROW", form="PHYSICAL")
        self.add(
            "high-sev-offer",
            instrument="COIN_IMAM",
            price=180_000,
            unit="PROJECT_THOUSAND_TOMAN",
            at="2026-08-04T10:09:30Z",
            settlement="TOMORROW",
            form="PHYSICAL",
            event_type="OFFER",
            is_conditional=True,
            source_code="GROUP_2",
            attributes={"condition_severity_score": 80, "quality_reason_codes": ["CONDITIONAL_MARKET_FACT", "CONDITION_SEVERITY_HIGH"]},
        )
        self.add(
            "untagged-cond-offer",
            instrument="COIN_IMAM",
            price=181_000,
            unit="PROJECT_THOUSAND_TOMAN",
            at="2026-08-04T10:09:35Z",
            settlement="TOMORROW",
            form="PHYSICAL",
            event_type="OFFER",
            is_conditional=True,
            source_code="GROUP_2",
        )
        self.connection.commit()
        abstained = self.rate("IMAM", "TOMORROW")
        self.assertEqual((abstained.status, abstained.reason), ("NO_DATA", "NO_SAFE_SAME_COMMODITY_ANCHOR"))

        self.add(
            "low-sev-offer",
            instrument="COIN_IMAM",
            price=187_500,
            unit="PROJECT_THOUSAND_TOMAN",
            at="2026-08-04T10:09:40Z",
            settlement="TOMORROW",
            form="PHYSICAL",
            event_type="OFFER",
            is_conditional=True,
            source_code="GROUP_2",
            attributes={"condition_severity_score": 25, "quality_reason_codes": ["CONDITIONAL_MARKET_FACT", "CONDITION_SEVERITY_LOW"]},
        )
        self.connection.commit()
        recovered = self.rate("IMAM", "TOMORROW")
        self.assertEqual((recovered.status, recovered.estimated_project_price), ("ESTIMATED", 187_500))

    def test_one_gram_outlier_shrinkage_and_wider_band_vs_imam(self) -> None:
        self.add("gold-early", instrument="MELTED_GOLD_PRIVATE", price=80_000_000, unit="TOMAN_PER_MESGHAL_750", at="2026-08-04T05:59:00Z", settlement="TOMORROW", form="PHYSICAL")
        self.add("gold-6", instrument="MELTED_GOLD_PRIVATE", price=80_000_000, unit="TOMAN_PER_MESGHAL_750", at="2026-08-04T06:59:00Z", settlement="TOMORROW", form="PHYSICAL")
        self.add("gold-7", instrument="MELTED_GOLD_PRIVATE", price=80_000_000, unit="TOMAN_PER_MESGHAL_750", at="2026-08-04T07:59:00Z", settlement="TOMORROW", form="PHYSICAL")
        self.add("gold", instrument="MELTED_GOLD_PRIVATE", price=80_000_000, unit="TOMAN_PER_MESGHAL_750", at="2026-08-04T10:09:00Z", settlement="TOMORROW", form="PHYSICAL")
        self.add("imam", instrument="COIN_IMAM", price=187_000, unit="PROJECT_THOUSAND_TOMAN", at="2026-08-04T10:09:10Z", settlement="TOMORROW", form="PHYSICAL", event_type="TRADE", source_code="GROUP_2")
        self.add("g1", instrument="COIN_ONE_GRAM", price=34_500, unit="PROJECT_THOUSAND_TOMAN", at="2026-08-04T06:00:00Z", settlement="TOMORROW", form="PHYSICAL", event_type="OFFER", side="SELL", source_code="GROUP_2")
        self.add("g2", instrument="COIN_ONE_GRAM", price=34_000, unit="PROJECT_THOUSAND_TOMAN", at="2026-08-04T07:00:00Z", settlement="TOMORROW", form="PHYSICAL", event_type="OFFER", side="BUY", source_code="GROUP_2")
        self.add("g3", instrument="COIN_ONE_GRAM", price=34_400, unit="PROJECT_THOUSAND_TOMAN", at="2026-08-04T08:00:00Z", settlement="TOMORROW", form="PHYSICAL", event_type="OFFER", side="SELL", source_code="GROUP_2")
        self.add("g4-lowball", instrument="COIN_ONE_GRAM", price=25_000, unit="PROJECT_THOUSAND_TOMAN", at="2026-08-04T10:09:20Z", settlement="TOMORROW", form="PHYSICAL", event_type="OFFER", side="BUY", source_code="GROUP_2")
        self.connection.commit()

        imam = self.rate("IMAM", "TOMORROW")
        one_gram = self.rate("ONE_GRAM", "TOMORROW")
        self.assertGreater(one_gram.estimated_project_price, 33_500)
        imam_rel_w = (imam.upper_project_price - imam.lower_project_price) / imam.estimated_project_price
        one_gram_rel_w = (one_gram.upper_project_price - one_gram.lower_project_price) / one_gram.estimated_project_price
        self.assertLess(imam_rel_w, 0.012)
        self.assertGreater(one_gram_rel_w, 0.05)

    def test_herat_bridge_never_mixes_anchor_and_current_forms(self) -> None:
        self.add("gold-old", instrument="MELTED_GOLD_PRIVATE", price=80_300_000, unit="TOMAN_PER_MESGHAL_750", at="2026-08-04T10:00:00Z", settlement="TOMORROW", form="PAPER_NORMAL")
        self.add("gold-now", instrument="MELTED_GOLD_PRIVATE", price=81_000_000, unit="TOMAN_PER_MESGHAL_750", at="2026-08-04T10:09:30Z", settlement="TOMORROW", form="PAPER_NORMAL")
        self.add("imam", instrument="COIN_IMAM", price=186_900, unit="PROJECT_THOUSAND_TOMAN", at="2026-08-04T10:01:00Z", settlement="TOMORROW", form="PHYSICAL", event_type="TRADE")
        self.add("herat-today", instrument="USD_HERAT", price=100_000, unit="TOMAN_PER_USD", at="2026-08-04T10:00:00Z", settlement="TODAY", form="PAPER_NORMAL")
        self.add("herat-tomorrow", instrument="USD_HERAT", price=102_000, unit="TOMAN_PER_USD", at="2026-08-04T10:09:30Z", settlement="TOMORROW", form="PAPER_NORMAL")
        self.connection.commit()
        imam = self.rate("IMAM", "TOMORROW")
        self.assertEqual(imam.estimated_project_price, 188_500)
        self.assertNotIn("HERAT_BASIS_BRIDGE", imam.method)
        self.assertIsNone(imam.herat_source)

    def test_day_after_tomorrow_independent_book_and_default_14_rate_invariance(self) -> None:
        # Native DAY_AFTER_TOMORROW melted + IMAM offer, plus TOMORROW pairs for HALF_BAHAR fallback carry
        for idx, offset in enumerate(("09:10:00Z", "09:20:00Z", "09:30:00Z")):
            at_utc = f"2026-08-04T{offset}"
            self.add(f"m-tom-{idx}", instrument="MELTED_GOLD_PRIVATE", price=80_000_000, unit="TOMAN_PER_MESGHAL_750", at=at_utc, settlement="TOMORROW", form="PHYSICAL")
            self.add(f"m-dat-{idx}", instrument="MELTED_GOLD_PRIVATE", price=80_200_000, unit="TOMAN_PER_MESGHAL_750", at=at_utc, settlement="DAY_AFTER_TOMORROW", form="PHYSICAL")
            self.add(f"c-tom-{idx}", instrument="COIN_IMAM", price=186_000, unit="PROJECT_THOUSAND_TOMAN", at=at_utc, settlement="TOMORROW", form="PHYSICAL", event_type="OFFER")
            self.add(f"c-dat-{idx}", instrument="COIN_IMAM", price=186_500, unit="PROJECT_THOUSAND_TOMAN", at=at_utc, settlement="DAY_AFTER_TOMORROW", form="PHYSICAL", event_type="OFFER")

        self.add("m-dat-old", instrument="MELTED_GOLD_PRIVATE", price=80_200_000, unit="TOMAN_PER_MESGHAL_750", at="2026-08-04T10:00:00Z", settlement="DAY_AFTER_TOMORROW", form="PHYSICAL")
        self.add("c-dat-anchor", instrument="COIN_IMAM", price=186_500, unit="PROJECT_THOUSAND_TOMAN", at="2026-08-04T10:01:00Z", settlement="DAY_AFTER_TOMORROW", form="PHYSICAL", event_type="TRADE")
        self.add("m-tom-now", instrument="MELTED_GOLD_PRIVATE", price=81_000_000, unit="TOMAN_PER_MESGHAL_750", at="2026-08-04T10:09:00Z", settlement="TOMORROW", form="PHYSICAL")
        self.add("m-dat-now", instrument="MELTED_GOLD_PRIVATE", price=81_200_000, unit="TOMAN_PER_MESGHAL_750", at="2026-08-04T10:09:30Z", settlement="DAY_AFTER_TOMORROW", form="PHYSICAL")
        self.add("c-tom-now", instrument="COIN_IMAM", price=188_200, unit="PROJECT_THOUSAND_TOMAN", at="2026-08-04T10:09:10Z", settlement="TOMORROW", form="PHYSICAL", event_type="TRADE")
        self.add("hb-tom-now", instrument="COIN_HALF_BAHAR", price=98_000, unit="PROJECT_THOUSAND_TOMAN", at="2026-08-04T10:09:10Z", settlement="TOMORROW", form="PHYSICAL", event_type="TRADE")
        self.connection.commit()

        from core.market_intelligence.coin_rate_engine import EXTENDED_SETTLEMENTS

        default_rates = build_coin_rate_estimates(self.connection, as_of_utc="2026-08-04T10:10:00Z")
        self.assertEqual(len(default_rates), 14)
        self.assertEqual({r.settlement_term for r in default_rates}, {"CASH", "TOMORROW"})

        ext_rates = build_coin_rate_estimates(
            self.connection,
            as_of_utc="2026-08-04T10:10:00Z",
            settlements=EXTENDED_SETTLEMENTS,
        )
        self.assertEqual(len(ext_rates), 21)
        by_key = {(r.commodity_code, r.settlement_term): r for r in ext_rates}
        dat_imam = by_key[("IMAM", "DAY_AFTER_TOMORROW")]
        tom_half = by_key[("HALF_BAHAR", "TOMORROW")]
        dat_half = by_key[("HALF_BAHAR", "DAY_AFTER_TOMORROW")]
        dat_bahar = by_key[("BAHAR", "DAY_AFTER_TOMORROW")]
        tom_bahar = by_key[("BAHAR", "TOMORROW")]

        self.assertEqual(dat_imam.status, "ESTIMATED")
        self.assertEqual(dat_imam.underlying_source, "PRIVATE_PHYSICAL_DAY_AFTER_TOMORROW")
        self.assertEqual(dat_imam.method, "SAME_SETTLEMENT_COIN_ANCHOR_TRANSFER")
        self.assertGreater(dat_imam.estimated_project_price, by_key[("IMAM", "TOMORROW")].estimated_project_price)

        self.assertEqual(dat_half.method, "CROSS_SETTLEMENT_TOMORROW_TO_DAY_AFTER_CARRY_BRIDGE")
        self.assertGreater(dat_half.estimated_project_price, tom_half.estimated_project_price)
        self.assertGreater(dat_bahar.estimated_project_price, tom_bahar.estimated_project_price)

    def test_storefront_feed_sidecar_and_extended_prediction_ledger_record_day_after_tomorrow(self) -> None:
        for idx, offset in enumerate(("09:10:00Z", "09:20:00Z", "09:30:00Z")):
            at_utc = f"2026-08-04T{offset}"
            self.add(f"sf-m-tom-{idx}", instrument="MELTED_GOLD_PRIVATE", price=80_000_000, unit="TOMAN_PER_MESGHAL_750", at=at_utc, settlement="TOMORROW", form="PHYSICAL")
            self.add(f"sf-m-dat-{idx}", instrument="MELTED_GOLD_PRIVATE", price=80_250_000, unit="TOMAN_PER_MESGHAL_750", at=at_utc, settlement="DAY_AFTER_TOMORROW", form="PHYSICAL")
            self.add(f"sf-c-tom-{idx}", instrument="COIN_IMAM", price=186_000, unit="PROJECT_THOUSAND_TOMAN", at=at_utc, settlement="TOMORROW", form="PHYSICAL", event_type="OFFER")
            self.add(f"sf-c-dat-{idx}", instrument="COIN_IMAM", price=186_600, unit="PROJECT_THOUSAND_TOMAN", at=at_utc, settlement="DAY_AFTER_TOMORROW", form="PHYSICAL", event_type="OFFER")

        self.add("sf-m-tom-now", instrument="MELTED_GOLD_PRIVATE", price=81_000_000, unit="TOMAN_PER_MESGHAL_750", at="2026-08-04T10:09:00Z", settlement="TOMORROW", form="PHYSICAL")
        self.add("sf-m-dat-now", instrument="MELTED_GOLD_PRIVATE", price=81_250_000, unit="TOMAN_PER_MESGHAL_750", at="2026-08-04T10:09:30Z", settlement="DAY_AFTER_TOMORROW", form="PHYSICAL")
        self.add("sf-c-dat-trade", instrument="COIN_IMAM", price=188_900, unit="PROJECT_THOUSAND_TOMAN", at="2026-08-04T10:09:10Z", settlement="DAY_AFTER_TOMORROW", form="PHYSICAL", event_type="TRADE")
        self.add("sf-c-tom-trade", instrument="COIN_IMAM", price=188_200, unit="PROJECT_THOUSAND_TOMAN", at="2026-08-04T10:09:10Z", settlement="TOMORROW", form="PHYSICAL", event_type="TRADE")
        self.connection.commit()

        from core.market_intelligence.estimator_snapshot_receiver import update_extended_prediction_ledger
        from core.market_intelligence.estimator_snapshot_runtime import (
            EXTENDED_ESTIMATOR_RATES_SCHEMA,
            publish_extended_estimator_rates_sidecar,
        )
        from core.market_intelligence.storefront_estimator_feed import build_storefront_estimator_feed
        import json
        import sqlite3

        as_of = datetime(2026, 8, 4, 10, 10, tzinfo=timezone.utc)
        feed = build_storefront_estimator_feed(self.connection, as_of_utc=as_of)
        dat_imam_item = next(
            item
            for item in feed["items"]
            if item["commodity_code"] == "IMAM" and item["settlement_term"] == "DAY_AFTER_TOMORROW"
        )
        self.assertEqual(dat_imam_item["estimator"]["status"], "ESTIMATED")
        self.assertIsNotNone(dat_imam_item["estimator"]["estimated_toman"])

        market_path = Path(self.tempdir.name) / "market.sqlite3"
        sidecar_path = Path(self.tempdir.name) / "extended-estimator-rates.json"
        payload = publish_extended_estimator_rates_sidecar(
            market_store_path=market_path,
            output_path=sidecar_path,
            as_of_utc=as_of,
            snapshot_version=77,
            feed_mode="PRIVATE_PRIMARY",
        )
        self.assertEqual(payload["schema_version"], EXTENDED_ESTIMATOR_RATES_SCHEMA)
        self.assertEqual(len(payload["rates"]), 7)
        self.assertEqual(json.loads(sidecar_path.read_text(encoding="utf-8"))["snapshot_version"], 77)
        self.assertEqual(payload["melted_input"]["sample_count"], 1)

        ledger_path = Path(self.tempdir.name) / "prediction-ledger.sqlite3"
        recorded = update_extended_prediction_ledger(
            ledger_path,
            generated_at_utc=str(payload["generated_at_utc"]),
            created_at_utc="2026-08-04T10:10:01Z",
            snapshot_version=77,
            model_version=str(payload["model_version"]),
            feed_mode="PRIVATE_PRIMARY",
            rates=payload["rates"],
        )
        self.assertGreaterEqual(recorded, 1)
        ledger_conn = sqlite3.connect(ledger_path)
        ledger_rows = ledger_conn.execute(
            "SELECT id, model_id, commodity, settlement, authority_epoch FROM coin_estimate_predictions ORDER BY id"
        ).fetchall()
        ledger_conn.close()
        self.assertEqual(len(ledger_rows), recorded)
        self.assertTrue(all(row[0] % 2 == 1 and row[1] == "MAIN_ONLINE" and row[3] == "DAY_AFTER_TOMORROW" for row in ledger_rows))

    def test_melted_carry_survives_weekend_tomorrow_volume_without_limit_drowning(self) -> None:
        from datetime import timedelta
        from core.market_intelligence.coin_rate_engine import (
            EXTENDED_SETTLEMENTS,
            _causal_melted_carry_rel,
        )

        # Seed 8 paired TODAY + TOMORROW paper minute bars 48h earlier (~50 bps carry)
        base_pair = datetime(2026, 8, 2, 10, 0, tzinfo=timezone.utc)
        for idx in range(8):
            ts = (base_pair + timedelta(minutes=idx)).isoformat().replace("+00:00", "Z")
            self.add(
                f"pair-today-{idx}",
                instrument="MELTED_GOLD_PRIVATE",
                price=100_000_000,
                unit="TOMAN_PER_MESGHAL_750",
                at=ts,
                settlement="TODAY",
                form="PAPER_NORMAL",
                source_code="PRIVATE_GOLD_PAPER_MINUTE",
            )
            self.add(
                f"pair-tom-{idx}",
                instrument="MELTED_GOLD_PRIVATE",
                price=100_500_000,
                unit="TOMAN_PER_MESGHAL_750",
                at=ts,
                settlement="TOMORROW",
                form="PAPER_NORMAL",
                source_code="PRIVATE_GOLD_PAPER_MINUTE",
            )

        # Flood 1,350 TOMORROW-only paper minute rows afterward (exceeding old LIMIT 1200)
        start_tom = datetime(2026, 8, 3, 11, 30, tzinfo=timezone.utc)
        for idx in range(1350):
            ts = (start_tom + timedelta(minutes=idx)).isoformat().replace("+00:00", "Z")
            self.add(
                f"flood-tom-{idx}",
                instrument="MELTED_GOLD_PRIVATE",
                price=108_000_000,
                unit="TOMAN_PER_MESGHAL_750",
                at=ts,
                settlement="TOMORROW",
                form="PAPER_NORMAL",
                source_code="PRIVATE_GOLD_PAPER_MINUTE",
            )
        self.connection.commit()

        as_of = start_tom + timedelta(minutes=1350)
        carry = _causal_melted_carry_rel(self.connection, as_of=as_of)
        self.assertIsNotNone(carry)
        self.assertAlmostEqual(float(carry), 0.005, places=4)

        rates = build_coin_rate_estimates(
            self.connection,
            as_of_utc=as_of,
            settlements=EXTENDED_SETTLEMENTS,
        )
        by_key = {(r.commodity_code, r.settlement_term): r for r in rates}
        self.assertLess(
            by_key[("BAHAR", "CASH")].estimated_project_price,
            by_key[("BAHAR", "TOMORROW")].estimated_project_price,
        )
        self.assertLess(
            by_key[("BAHAR", "TOMORROW")].estimated_project_price,
            by_key[("BAHAR", "DAY_AFTER_TOMORROW")].estimated_project_price,
        )

    def test_day_after_tomorrow_passive_buy_bid_brackets_with_recent_sell_and_avoids_false_inversion(self) -> None:
        from datetime import timedelta
        from core.market_intelligence.coin_rate_engine import EXTENDED_SETTLEMENTS

        # Seed paired IMAM TOMORROW/DAY_AFTER_TOMORROW carry earlier in the day
        for idx, offset in enumerate(("06:00:00Z", "06:30:00Z", "07:00:00Z")):
            ts = f"2026-08-04T{offset}"
            self.add(f"b-m-{idx}", instrument="MELTED_GOLD_PRIVATE", price=108_000_000, unit="TOMAN_PER_MESGHAL_750", at=ts, settlement="TOMORROW", form="PAPER_NORMAL")
            self.add(f"b-ct-{idx}", instrument="COIN_IMAM", price=251_800, unit="PROJECT_THOUSAND_TOMAN", at=ts, settlement="TOMORROW", form="PHYSICAL", event_type="OFFER", side="SELL", source_code="GROUP_2")
            self.add(f"b-cd-{idx}", instrument="COIN_IMAM", price=252_400, unit="PROJECT_THOUSAND_TOMAN", at=ts, settlement="DAY_AFTER_TOMORROW", form="PHYSICAL", event_type="OFFER", side="SELL", source_code="GROUP_2")

        # Reproduce exact live pattern: fresh TOMORROW trade at 251,800, DAT SELL 20m prior at 253,000, passive DAT BUY 10m prior at 251,500
        self.add("m-0938", instrument="MELTED_GOLD_PRIVATE", price=108_200_000, unit="TOMAN_PER_MESGHAL_750", at="2026-08-04T09:38:00Z", settlement="TOMORROW", form="PAPER_NORMAL")
        self.add("m-1002", instrument="MELTED_GOLD_PRIVATE", price=108_100_000, unit="TOMAN_PER_MESGHAL_750", at="2026-08-04T10:02:00Z", settlement="TOMORROW", form="PAPER_NORMAL")
        self.add("m-now", instrument="MELTED_GOLD_PRIVATE", price=108_100_000, unit="TOMAN_PER_MESGHAL_750", at="2026-08-04T10:09:30Z", settlement="TOMORROW", form="PAPER_NORMAL")
        self.add("tom-trade", instrument="COIN_IMAM", price=251_800, unit="PROJECT_THOUSAND_TOMAN", at="2026-08-04T10:02:30Z", settlement="TOMORROW", form="PHYSICAL", event_type="TRADE", side="SELL", source_code="GROUP_2")
        self.add("dat-sell", instrument="COIN_IMAM", price=253_000, unit="PROJECT_THOUSAND_TOMAN", at="2026-08-04T09:22:20Z", settlement="DAY_AFTER_TOMORROW", form="PHYSICAL", event_type="OFFER", side="SELL", source_code="GROUP_2")
        self.add("dat-buy", instrument="COIN_IMAM", price=251_500, unit="PROJECT_THOUSAND_TOMAN", at="2026-08-04T09:38:15Z", settlement="DAY_AFTER_TOMORROW", form="PHYSICAL", event_type="OFFER", side="BUY", source_code="GROUP_2")
        self.connection.commit()

        rates = build_coin_rate_estimates(
            self.connection,
            as_of_utc="2026-08-04T10:10:00Z",
            settlements=EXTENDED_SETTLEMENTS,
        )
        by_key = {(r.commodity_code, r.settlement_term): r for r in rates}
        self.assertGreater(
            by_key[("IMAM", "DAY_AFTER_TOMORROW")].estimated_project_price,
            by_key[("IMAM", "TOMORROW")].estimated_project_price,
        )

    def test_day_after_tomorrow_preserves_genuine_confirmed_backwardation(self) -> None:
        from core.market_intelligence.coin_rate_engine import EXTENDED_SETTLEMENTS

        for idx, offset in enumerate(("06:00:00Z", "06:30:00Z", "07:00:00Z")):
            ts = f"2026-08-04T{offset}"
            self.add(f"g-m-{idx}", instrument="MELTED_GOLD_PRIVATE", price=108_000_000, unit="TOMAN_PER_MESGHAL_750", at=ts, settlement="TOMORROW", form="PAPER_NORMAL")
            self.add(f"g-ct-{idx}", instrument="COIN_IMAM", price=252_000, unit="PROJECT_THOUSAND_TOMAN", at=ts, settlement="TOMORROW", form="PHYSICAL", event_type="TRADE", source_code="GROUP_2")
            self.add(f"g-cd-{idx}", instrument="COIN_IMAM", price=252_500, unit="PROJECT_THOUSAND_TOMAN", at=ts, settlement="DAY_AFTER_TOMORROW", form="PHYSICAL", event_type="TRADE", source_code="GROUP_2")

        self.add("g-m-pre", instrument="MELTED_GOLD_PRIVATE", price=108_000_000, unit="TOMAN_PER_MESGHAL_750", at="2026-08-04T10:07:30Z", settlement="TOMORROW", form="PAPER_NORMAL")
        self.add("g-m-now", instrument="MELTED_GOLD_PRIVATE", price=108_000_000, unit="TOMAN_PER_MESGHAL_750", at="2026-08-04T10:09:30Z", settlement="TOMORROW", form="PAPER_NORMAL")
        self.add("g-tom-trade", instrument="COIN_IMAM", price=252_000, unit="PROJECT_THOUSAND_TOMAN", at="2026-08-04T10:08:00Z", settlement="TOMORROW", form="PHYSICAL", event_type="TRADE", source_code="GROUP_2")
        self.add("g-dat-real-trade", instrument="COIN_IMAM", price=250_500, unit="PROJECT_THOUSAND_TOMAN", at="2026-08-04T10:08:30Z", settlement="DAY_AFTER_TOMORROW", form="PHYSICAL", event_type="TRADE", source_code="GROUP_2")
        self.connection.commit()

        rates = build_coin_rate_estimates(
            self.connection,
            as_of_utc="2026-08-04T10:10:00Z",
            settlements=EXTENDED_SETTLEMENTS,
        )
        by_key = {(r.commodity_code, r.settlement_term): r for r in rates}
        self.assertLess(
            by_key[("IMAM", "DAY_AFTER_TOMORROW")].estimated_project_price,
            by_key[("IMAM", "TOMORROW")].estimated_project_price,
        )

    def test_sidecar_melted_input_uses_active_bridged_price_not_days_old_physical_row(self) -> None:
        from core.market_intelligence.estimator_snapshot_runtime import publish_extended_estimator_rates_sidecar

        # Old 48h DAY_AFTER_TOMORROW physical row that must NOT show as the active melted_input price
        self.add("old-dat-phys", instrument="MELTED_GOLD_PRIVATE", price=109_300_000, unit="TOMAN_PER_MESGHAL_750", at="2026-08-02T10:00:00Z", settlement="DAY_AFTER_TOMORROW", form="PHYSICAL")
        self.add("fresh-tom-paper", instrument="MELTED_GOLD_PRIVATE", price=108_100_000, unit="TOMAN_PER_MESGHAL_750", at="2026-08-04T10:09:30Z", settlement="TOMORROW", form="PAPER_NORMAL", source_code="PRIVATE_GOLD_PAPER_MINUTE", event_type="QUOTE")
        self.add("fresh-coin", instrument="COIN_IMAM", price=251_800, unit="PROJECT_THOUSAND_TOMAN", at="2026-08-04T10:09:00Z", settlement="TOMORROW", form="PHYSICAL", event_type="TRADE", source_code="GROUP_2")
        self.connection.commit()

        payload = publish_extended_estimator_rates_sidecar(
            market_store_path=Path(self.tempdir.name) / "market.sqlite3",
            output_path=Path(self.tempdir.name) / "extended-estimator-rates.json",
            as_of_utc=datetime(2026, 8, 4, 10, 10, tzinfo=timezone.utc),
            snapshot_version=88,
            feed_mode="PRIVATE_PRIMARY",
        )
        self.assertAlmostEqual(float(payload["melted_input"]["point_price"]), 108_100_000.0, delta=1000.0)
        self.assertEqual(payload["melted_input"]["sample_count"], 0)
        self.assertEqual(payload["melted_input"]["underlying_source"], "PRIVATE_PAPER_TOMORROW_DAY_AFTER_BRIDGE")

    def test_private_paper_minute_is_authoritative_only_on_live_same_settlement(self) -> None:
        # Live same-settlement closed private normal-paper minutes produce HIGH/MEDIUM
        # with narrower tolerance than fallback, while bridges, holds, raw offers,
        # and public paper stay strictly LOW_PAPER_FALLBACK.
        self.add(
            "pm-tom-prev",
            instrument="MELTED_GOLD_PRIVATE",
            price=109_950_000,
            unit="TOMAN_PER_MESGHAL_750",
            at="2026-08-04T10:07:59Z",
            settlement="TOMORROW",
            form="PAPER_NORMAL",
            event_type="QUOTE",
            source_code="PRIVATE_GOLD_PAPER_MINUTE",
        )
        self.add(
            "pm-tom",
            instrument="MELTED_GOLD_PRIVATE",
            price=110_000_000,
            unit="TOMAN_PER_MESGHAL_750",
            at="2026-08-04T10:08:59Z",
            settlement="TOMORROW",
            form="PAPER_NORMAL",
            event_type="QUOTE",
            source_code="PRIVATE_GOLD_PAPER_MINUTE",
        )
        self.add(
            "pm-tod-prev",
            instrument="MELTED_GOLD_PRIVATE",
            price=109_450_000,
            unit="TOMAN_PER_MESGHAL_750",
            at="2026-08-04T10:01:59Z",
            settlement="TODAY",
            form="PAPER_NORMAL",
            event_type="QUOTE",
            source_code="PRIVATE_GOLD_PAPER_MINUTE",
        )
        self.add(
            "pm-tod",
            instrument="MELTED_GOLD_PRIVATE",
            price=109_500_000,
            unit="TOMAN_PER_MESGHAL_750",
            at="2026-08-04T10:08:59Z",
            settlement="TODAY",
            form="PAPER_NORMAL",
            event_type="QUOTE",
            source_code="PRIVATE_GOLD_PAPER_MINUTE",
        )
        self.add(
            "imam-tom-fresh",
            instrument="COIN_IMAM",
            price=255_000,
            unit="PROJECT_THOUSAND_TOMAN",
            at="2026-08-04T10:08:30Z",
            settlement="TOMORROW",
            form="PHYSICAL",
            event_type="TRADE",
        )
        self.add(
            "imam-cash-old",
            instrument="COIN_IMAM",
            price=253_800,
            unit="PROJECT_THOUSAND_TOMAN",
            at="2026-08-04T10:02:00Z",
            settlement="CASH",
            form="PHYSICAL",
            event_type="TRADE",
        )
        self.connection.commit()

        tom = self.rate_at("IMAM", "TOMORROW", at="2026-08-04T10:09:10Z")
        cash = self.rate_at("IMAM", "CASH", at="2026-08-04T10:09:10Z")
        self.assertEqual((tom.underlying_source, tom.confidence), ("PRIVATE_PAPER_TOMORROW", "HIGH"))
        self.assertEqual((cash.underlying_source, cash.confidence), ("PRIVATE_PAPER_TODAY", "MEDIUM"))
        self.assertLess(tom.upper_project_price - tom.lower_project_price, 4_000)

        # Negative 1: cross-settlement bridge (PRIVATE_PAPER_TOMORROW_DAY_AFTER_BRIDGE) remains LOW_PAPER_FALLBACK
        self.add(
            "imam-dat-fresh",
            instrument="COIN_IMAM",
            price=256_000,
            unit="PROJECT_THOUSAND_TOMAN",
            at="2026-08-04T10:08:30Z",
            settlement="DAY_AFTER_TOMORROW",
            form="PHYSICAL",
            event_type="TRADE",
        )
        self.connection.commit()
        dat = next(
            item
            for item in build_coin_rate_estimates(
                self.connection,
                as_of_utc="2026-08-04T10:09:10Z",
                settlements=("CASH", "TOMORROW", "DAY_AFTER_TOMORROW"),
            )
            if item.commodity_code == "IMAM" and item.settlement_term == "DAY_AFTER_TOMORROW"
        )
        self.assertEqual(dat.underlying_source, "PRIVATE_PAPER_TOMORROW_DAY_AFTER_BRIDGE")
        self.assertEqual(dat.confidence, "LOW_PAPER_FALLBACK")

        # Negative 2: after-close held minute remains LOW_PAPER_FALLBACK
        self.add(
            "pm-close",
            instrument="MELTED_GOLD_PRIVATE",
            price=110_100_000,
            unit="TOMAN_PER_MESGHAL_750",
            at="2026-08-04T18:28:59Z",
            settlement="TOMORROW",
            form="PAPER_NORMAL",
            event_type="QUOTE",
            source_code="PRIVATE_GOLD_PAPER_MINUTE",
        )
        self.add(
            "imam-close",
            instrument="COIN_IMAM",
            price=255_100,
            unit="PROJECT_THOUSAND_TOMAN",
            at="2026-08-04T18:28:30Z",
            settlement="TOMORROW",
            form="PHYSICAL",
            event_type="TRADE",
        )
        self.connection.commit()
        held = self.rate_at("IMAM", "TOMORROW", at="2026-08-04T19:10:00Z")
        self.assertTrue(held.underlying_source.endswith("_AFTER_CLOSE_HOLD"))
        self.assertEqual(held.confidence, "LOW_PAPER_FALLBACK")

        # Negative 3: raw un-aggregated PRIVATE_GOLD_CHANNEL paper offer stays LOW_PAPER_FALLBACK
        self.add(
            "raw-paper",
            instrument="MELTED_GOLD_PRIVATE",
            price=110_200_000,
            unit="TOMAN_PER_MESGHAL_750",
            at="2026-08-05T10:09:30Z",
            settlement="TOMORROW",
            form="PAPER_NORMAL",
            event_type="OFFER",
            source_code="PRIVATE_GOLD_CHANNEL",
        )
        self.add(
            "imam-next",
            instrument="COIN_IMAM",
            price=255_500,
            unit="PROJECT_THOUSAND_TOMAN",
            at="2026-08-05T10:09:00Z",
            settlement="TOMORROW",
            form="PHYSICAL",
            event_type="TRADE",
        )
        self.connection.commit()
        raw_rate = self.rate_at("IMAM", "TOMORROW", at="2026-08-05T10:10:00Z")
        self.assertEqual(raw_rate.confidence, "LOW_PAPER_FALLBACK")

    def test_phase3_calibrated_tolerances_tighten_liquid_while_preserving_shallow_and_shock_widening(self) -> None:
        from core.market_intelligence.coin_rate_engine import MeltedPoint, _tolerance

        live_pt = MeltedPoint(
            value_project=110_000.0,
            age_seconds=10.0,
            spread_relative=0.0,
            source_kind="PRIVATE_PAPER_TOMORROW",
            fallback=False,
        )
        hold_pt = MeltedPoint(
            value_project=110_000.0,
            age_seconds=10.0,
            spread_relative=0.0,
            source_kind="PRIVATE_PAPER_TOMORROW_AFTER_CLOSE_HOLD",
            fallback=True,
        )

        # Liquid IMAM live NORMAL tolerance is calibrated (< 35 bps/side, < 70 bps total).
        n_lo, n_hi = _tolerance(
            point=live_pt,
            anchor_age=60.0,
            regime="NORMAL",
            structural_only=False,
            herat_basis_relative=0.002,
            herat_fallback=False,
            commodity_code="IMAM",
            settlement_term="TOMORROW",
        )
        self.assertEqual(n_lo, n_hi)
        self.assertLess(n_lo + n_hi, 0.0070)

        # Asymmetric UP / DOWN widening and symmetric VOLATILE widening remain active.
        u_lo, u_hi = _tolerance(
            point=live_pt, anchor_age=60.0, regime="UP", structural_only=False,
            herat_basis_relative=0.002, commodity_code="IMAM", settlement_term="TOMORROW",
        )
        d_lo, d_hi = _tolerance(
            point=live_pt, anchor_age=60.0, regime="DOWN", structural_only=False,
            herat_basis_relative=0.002, commodity_code="IMAM", settlement_term="TOMORROW",
        )
        v_lo, v_hi = _tolerance(
            point=live_pt, anchor_age=60.0, regime="VOLATILE", structural_only=False,
            herat_basis_relative=0.002, commodity_code="IMAM", settlement_term="TOMORROW",
        )
        self.assertGreater(u_hi, u_lo)
        self.assertGreater(d_lo, d_hi)
        self.assertEqual(v_lo, v_hi)
        self.assertGreater(v_lo, n_lo)

        # After-close hold and news shock widening remain intact.
        h_lo, h_hi = _tolerance(
            point=hold_pt, anchor_age=60.0, regime="NORMAL", structural_only=False,
            commodity_code="IMAM", settlement_term="TOMORROW",
        )
        self.assertGreater(h_lo, n_lo)
        nw_lo, nw_hi = _tolerance(
            point=live_pt, anchor_age=60.0, regime="NORMAL", structural_only=False,
            herat_basis_relative=0.002, commodity_code="IMAM", settlement_term="TOMORROW",
            news_extra_tolerance=0.003,
        )
        self.assertAlmostEqual(nw_lo - n_lo, 0.003, places=6)
        self.assertAlmostEqual(nw_hi - n_hi, 0.003, places=6)

        # Herat basis extra stays capped at <= 15 bps/side even at max basis.
        hb_lo, _ = _tolerance(
            point=live_pt, anchor_age=60.0, regime="NORMAL", structural_only=False,
            herat_basis_relative=0.015, herat_fallback=True, commodity_code="IMAM", settlement_term="TOMORROW",
        )
        hb_zero, _ = _tolerance(
            point=live_pt, anchor_age=60.0, regime="NORMAL", structural_only=False,
            herat_basis_relative=None, commodity_code="IMAM", settlement_term="TOMORROW",
        )
        self.assertLessEqual(hb_lo - hb_zero, 0.0015 + 1e-9)

        # Shallow ONE_GRAM retains wide protection (>= 700 bps total, > 5x IMAM).
        og_lo, og_hi = _tolerance(
            point=live_pt, anchor_age=60.0, regime="NORMAL", structural_only=False,
            commodity_code="ONE_GRAM", settlement_term="TOMORROW",
        )
        self.assertGreaterEqual(og_lo + og_hi, 0.0700)
        self.assertGreater(og_lo + og_hi, 5.0 * (n_lo + n_hi))

        # End-to-end live IMAM TOMORROW width stays calibrated (< 1_750 thousand Toman).
        self.add(
            "p3-pm-prev", instrument="MELTED_GOLD_PRIVATE", price=109_950_000,
            unit="TOMAN_PER_MESGHAL_750", at="2026-08-06T10:07:59Z",
            settlement="TOMORROW", form="PAPER_NORMAL", event_type="QUOTE",
            source_code="PRIVATE_GOLD_PAPER_MINUTE",
        )
        self.add(
            "p3-pm", instrument="MELTED_GOLD_PRIVATE", price=110_000_000,
            unit="TOMAN_PER_MESGHAL_750", at="2026-08-06T10:08:59Z",
            settlement="TOMORROW", form="PAPER_NORMAL", event_type="QUOTE",
            source_code="PRIVATE_GOLD_PAPER_MINUTE",
        )
        self.add(
            "p3-imam", instrument="COIN_IMAM", price=255_000,
            unit="PROJECT_THOUSAND_TOMAN", at="2026-08-06T10:08:30Z",
            settlement="TOMORROW", form="PHYSICAL", event_type="TRADE",
        )
        self.connection.commit()
        imam = self.rate_at("IMAM", "TOMORROW", at="2026-08-06T10:09:10Z")
        self.assertLess(imam.lower_project_price, imam.estimated_project_price)
        self.assertLess(imam.estimated_project_price, imam.upper_project_price)
        self.assertLess(imam.upper_project_price - imam.lower_project_price, 1_750)


if __name__ == "__main__":
    unittest.main()
