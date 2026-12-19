"""Stage 2: first-class DAY_AFTER_TOMORROW settlement coverage."""

import inspect
import re
import unittest
from types import SimpleNamespace

from pydantic import ValidationError
from sqlalchemy import select

from api.routers import offers, trades
from api.routers.offers import (
    CoinInferencePreviewRequest,
    OfferCreate,
    get_active_offer_page,
)
from api.routers.shieldtrade_bridge import ShieldTradeOfferCreateRequest
from bot.callbacks import TradeSettlementCallback
from bot.handlers.trade_utils import (
    get_settlement_type_keyboard,
    get_wizard_edit_keyboard,
)
from bot.utils import offer_parser
from bot.utils.offer_parser import RESIDUAL_SETTLEMENT_MARKER_MESSAGE
from core.enums import SettlementType
from core.offer_settlement import build_offer_draft_text
from models.trade import Trade


ZWNJ = "\u200c"


class DayAfterTomorrowOfferParserTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.original_find_commodity = offer_parser.find_commodity
        self.original_get_trading_settings = offer_parser.get_trading_settings
        offer_parser.get_trading_settings = lambda: SimpleNamespace(
            offer_min_quantity=5,
            offer_max_quantity=50,
            lot_min_size=5,
            lot_max_count=5,
        )

        async def fake_find_commodity(text, *, include_resolution=False):
            return (None, None, "OMITTED") if include_resolution else (None, None)

        offer_parser.find_commodity = fake_find_commodity

    async def asyncTearDown(self):
        offer_parser.find_commodity = self.original_find_commodity
        offer_parser.get_trading_settings = self.original_get_trading_settings

    async def test_offer_parser_accepts_full_day_after_tomorrow_forms(self):
        day_after_tomorrow_forms = (
            f"پس{ZWNJ}فردا",
            "پس فردا",
            "پسفردا",
            f"پس{ZWNJ}فردایی",
            "پس فردایی",
            "پسفردایی",
        )
        for verb, expected_side in (("خرید", "buy"), ("فروش", "sell")):
            for settlement in day_after_tomorrow_forms:
                with self.subTest(verb=verb, settlement=settlement):
                    result, error = await offer_parser.parse_offer_text(
                        f"{verb} {settlement} امام 10 عدد 120000"
                    )
                    self.assertIsNone(error)
                    self.assertIsNotNone(result)
                    self.assertEqual(
                        (result.trade_type, result.settlement_type),
                        (expected_side, SettlementType.DAY_AFTER_TOMORROW.value),
                    )

    async def test_offer_parser_accepts_compact_day_after_tomorrow_forms(self):
        cases = (
            ("خ پف", "buy"),
            (f"خ پ{ZWNJ}ف", "buy"),
            ("خ پ ف", "buy"),
            ("خپف", "buy"),
            ("خ پس", "buy"),
            (f"خ پ{ZWNJ}س", "buy"),
            ("خپس", "buy"),
            ("ف پف", "sell"),
            (f"ف پ{ZWNJ}ف", "sell"),
            ("ف پ ف", "sell"),
            ("فپف", "sell"),
            ("ف پس", "sell"),
            (f"ف پ{ZWNJ}س", "sell"),
            ("فپس", "sell"),
        )
        for prefix, expected_side in cases:
            with self.subTest(prefix=prefix):
                result, error = await offer_parser.parse_offer_text(
                    f"{prefix} امام 10 عدد 120000"
                )
                self.assertIsNone(error)
                self.assertIsNotNone(result)
                self.assertEqual(
                    (result.trade_type, result.settlement_type),
                    (expected_side, SettlementType.DAY_AFTER_TOMORROW.value),
                )

    async def test_day_after_tomorrow_context_works_in_trailing_position(self):
        trade_type, settlement_type, remaining, error = (
            offer_parser.extract_offer_context("10 امام 255000 خ پس")
        )
        self.assertEqual(
            (trade_type, settlement_type, remaining, error),
            ("buy", SettlementType.DAY_AFTER_TOMORROW.value, "10 امام 255000", None),
        )

        trade_type, settlement_type, remaining, error = (
            offer_parser.extract_offer_context("10 امام 255000 ف پس")
        )
        self.assertEqual(
            (trade_type, settlement_type, remaining, error),
            ("sell", SettlementType.DAY_AFTER_TOMORROW.value, "10 امام 255000", None),
        )

        result, parse_error = await offer_parser.parse_offer_text(
            "10 عدد امام 255000 خ پس"
        )
        self.assertIsNone(parse_error)
        self.assertIsNotNone(result)
        self.assertEqual(
            (result.trade_type, result.settlement_type),
            ("buy", SettlementType.DAY_AFTER_TOMORROW.value),
        )

    async def test_low_date_and_pack_markers_do_not_collide(self):
        # Exact compact token strings: context extraction must keep «پ»/«پک».
        trade_type, settlement_type, remaining, error = (
            offer_parser.extract_offer_context("خ پ 10 نیم 120000")
        )
        self.assertEqual(
            (trade_type, settlement_type, remaining, error),
            ("buy", SettlementType.CASH.value, "پ 10 نیم 120000", None),
        )
        stripped, low_date_hint, marker_error = offer_parser.extract_low_date_hint(
            remaining
        )
        self.assertIsNone(marker_error)
        self.assertTrue(low_date_hint)
        self.assertNotIn("پ", stripped.split())

        result, parse_error = await offer_parser.parse_offer_text(
            "خ پ 10 عدد نیم 120000"
        )
        self.assertIsNone(parse_error)
        self.assertIsNotNone(result)
        self.assertEqual(
            (result.trade_type, result.settlement_type),
            ("buy", SettlementType.CASH.value),
        )
        self.assertTrue(result.low_date_hint)
        self.assertFalse(result.pack_hint)

        trade_type, settlement_type, remaining, error = (
            offer_parser.extract_offer_context("خ پف پ 10 نیم 120000")
        )
        self.assertEqual(
            (trade_type, settlement_type, remaining, error),
            (
                "buy",
                SettlementType.DAY_AFTER_TOMORROW.value,
                "پ 10 نیم 120000",
                None,
            ),
        )
        result, parse_error = await offer_parser.parse_offer_text(
            "خ پف پ 10 عدد نیم 120000"
        )
        self.assertIsNone(parse_error)
        self.assertIsNotNone(result)
        self.assertEqual(
            (result.trade_type, result.settlement_type),
            ("buy", SettlementType.DAY_AFTER_TOMORROW.value),
        )
        self.assertTrue(result.low_date_hint)

        trade_type, settlement_type, remaining, error = (
            offer_parser.extract_offer_context("خ پس پک 100 70000")
        )
        self.assertEqual(
            (trade_type, settlement_type, remaining, error),
            ("buy", SettlementType.DAY_AFTER_TOMORROW.value, "پک 100 70000", None),
        )
        pack_hint, pack_error = offer_parser.extract_pack_hint(remaining)
        self.assertIsNone(pack_error)
        self.assertTrue(pack_hint)

        result, parse_error = await offer_parser.parse_offer_text(
            "خ پس پک 100 عدد 70000"
        )
        self.assertIsNone(parse_error)
        self.assertIsNotNone(result)
        self.assertEqual(
            (result.trade_type, result.settlement_type),
            ("buy", SettlementType.DAY_AFTER_TOMORROW.value),
        )
        self.assertTrue(result.pack_hint)
        self.assertEqual(result.quantity, 100)
        self.assertEqual(result.price, 70000)


    async def test_residual_settlement_markers_are_rejected(self):
        samples = (
            f"خ 10 امام 255000 پس{ZWNJ}فردا",
            "خ 10 امام 255000 پس فردا",
            "خ 10 امام 255000 پسفردا",
            f"خ 10 امام 255000 پس{ZWNJ}فردایی",
            "خ 10 امام 255000 پف",
            "خ 10 امام 255000 پس",
        )
        for sample in samples:
            with self.subTest(sample=sample):
                result, error = await offer_parser.parse_offer_text(sample)
                self.assertIsNone(result)
                self.assertIsNotNone(error)
                self.assertEqual(error.message, RESIDUAL_SETTLEMENT_MARKER_MESSAGE)

        # ZWNJ-separated «پ‌ف» is rejected by the pre-existing trade-marker
        # residual guard, and the settlement residual pattern also sees it.
        result, error = await offer_parser.parse_offer_text(
            f"خ 10 امام 255000 پ{ZWNJ}ف"
        )
        self.assertIsNone(result)
        self.assertIsNotNone(error)

        for residual in (
            "10 امام 255000 پس",
            "10 امام 255000 پس فردا",
            f"10 امام 255000 پس{ZWNJ}فردایی",
            "10 امام 255000 پف",
            f"10 امام 255000 پ{ZWNJ}ف",
        ):
            with self.subTest(residual=residual):
                self.assertIsNotNone(
                    offer_parser.RESIDUAL_SETTLEMENT_PATTERN.search(residual)
                )

        self.assertIsNone(offer_parser.RESIDUAL_SETTLEMENT_PATTERN.search("پ 10 امام"))
        self.assertIsNone(offer_parser.RESIDUAL_SETTLEMENT_PATTERN.search("پک 100 امام"))

    async def test_draft_round_trip_preserves_day_after_tomorrow(self):
        buy_draft = build_offer_draft_text(
            offer_type="buy",
            settlement_type="day_after_tomorrow",
            commodity_name="امام",
            quantity=30,
            price=75800,
        )
        self.assertEqual(buy_draft, "خ پس امام 30 عدد 75800")
        result, error = await offer_parser.parse_offer_text(buy_draft)
        self.assertIsNone(error)
        self.assertIsNotNone(result)
        self.assertEqual(
            (result.trade_type, result.settlement_type),
            ("buy", SettlementType.DAY_AFTER_TOMORROW.value),
        )

        sell_draft = build_offer_draft_text(
            offer_type="sell",
            settlement_type="day_after_tomorrow",
            commodity_name="ربع بهار",
            quantity=40,
            price=178000,
            is_wholesale=False,
            lot_sizes=[30, 10],
            notes="تحویل هماهنگ شود",
        )
        self.assertEqual(sell_draft, "ف پس ربع بهار 40 عدد 178000 30 10: تحویل هماهنگ شود")
        result, error = await offer_parser.parse_offer_text(sell_draft)
        self.assertIsNone(error)
        self.assertIsNotNone(result)
        self.assertEqual(
            (result.trade_type, result.settlement_type),
            ("sell", SettlementType.DAY_AFTER_TOMORROW.value),
        )
        self.assertEqual(result.lot_sizes, [30, 10])
        self.assertEqual(result.notes, "تحویل هماهنگ شود")



class DayAfterTomorrowApiAndKeyboardTests(unittest.TestCase):
    @staticmethod
    def _query_pattern(default):
        for metadata in getattr(default, "metadata", ()):
            pattern = getattr(metadata, "pattern", None)
            if pattern:
                return pattern
        return None

    @staticmethod
    def _bridge_payload(**overrides):
        payload = {
            "external_source_key": "group:-100123:456",
            "chat_id": -100123,
            "message_id": 456,
            "telegram_user_id": 789,
            "side": "buy",
            "commodity_code": "IMAM",
            "quantity": 10,
            "price": 120000,
            "settlement_type": "day_after_tomorrow",
        }
        payload.update(overrides)
        return payload

    @staticmethod
    def _offer_create_payload(**overrides):
        payload = {
            "offer_type": "buy",
            "settlement_type": "day_after_tomorrow",
            "commodity_id": 1,
            "quantity": 10,
            "price": 120000,
            "idempotency_key": "day-after-tomorrow-key",
        }
        payload.update(overrides)
        return payload

    def test_shieldtrade_request_accepts_day_after_tomorrow(self):
        request = ShieldTradeOfferCreateRequest(**self._bridge_payload())
        self.assertEqual(request.settlement_type, "day_after_tomorrow")

        for invalid in ("DAY_AFTER_TOMORROW", "day_after_tomorrow ", "after_tomorrow"):
            with self.subTest(invalid=invalid):
                with self.assertRaises(ValidationError):
                    ShieldTradeOfferCreateRequest(
                        **self._bridge_payload(settlement_type=invalid)
                    )

    def test_offers_schema_and_query_accept_day_after_tomorrow(self):
        for value in ("cash", "tomorrow", "day_after_tomorrow"):
            with self.subTest(value=value):
                offer = OfferCreate(
                    **self._offer_create_payload(settlement_type=value)
                )
                self.assertEqual(offer.settlement_type, value)
                preview = CoinInferencePreviewRequest(
                    price=120000, settlement_type=value
                )
                self.assertEqual(preview.settlement_type, value)

        for invalid in ("DAY_AFTER_TOMORROW", "day_after_tomorrow ", "invalid"):
            with self.subTest(invalid=invalid):
                with self.assertRaises(ValidationError):
                    OfferCreate(**self._offer_create_payload(settlement_type=invalid))
                with self.assertRaises(ValidationError):
                    CoinInferencePreviewRequest(
                        price=120000, settlement_type=invalid
                    )

        page_param = inspect.signature(get_active_offer_page).parameters[
            "settlement_type"
        ]
        pattern = self._query_pattern(page_param.default)
        self.assertIsNotNone(pattern)
        self.assertIsNotNone(re.fullmatch(pattern, "day_after_tomorrow"))
        self.assertIsNone(re.fullmatch(pattern, "DAY_AFTER_TOMORROW"))
        self.assertIsNone(re.fullmatch(pattern, "invalid"))

        statement = offers._build_active_offer_page_query(
            owner_user_id=1,
            offer_type=None,
            settlement_type="day_after_tomorrow",
            commodity_id=None,
            own_only=False,
            cursor_position=None,
            limit=10,
        )
        compiled = str(statement.compile(compile_kwargs={"literal_binds": True}))
        self.assertIn("offers.settlement_type = 'DAY_AFTER_TOMORROW'", compiled)


    def test_trades_query_regex_and_filter_accept_day_after_tomorrow(self):
        endpoint_names = (
            "get_my_trades",
            "get_my_trades_page",
            "export_my_trades",
            "get_trades_with_user",
            "get_trades_with_user_page",
            "export_trades_with_user",
        )
        for endpoint_name in endpoint_names:
            with self.subTest(endpoint=endpoint_name):
                endpoint = getattr(trades, endpoint_name)
                parameter = inspect.signature(endpoint).parameters["settlement_type"]
                pattern = self._query_pattern(parameter.default)
                self.assertIsNotNone(pattern)
                self.assertIsNotNone(re.fullmatch(pattern, "day_after_tomorrow"))
                self.assertIsNone(re.fullmatch(pattern, "DAY_AFTER_TOMORROW"))
                self.assertIsNone(re.fullmatch(pattern, "invalid"))

        query = trades._apply_trade_history_filters(
            select(Trade),
            from_date=None,
            to_date=None,
            commodity_id=None,
            commodity_query=None,
            settlement_type="day_after_tomorrow",
            perspective_trade_type=None,
            perspective_user_id=None,
        )
        compiled = str(query.compile(compile_kwargs={"literal_binds": True}))
        self.assertIn("trades.settlement_type = 'DAY_AFTER_TOMORROW'", compiled)

    def test_settlement_keyboards_include_day_after_tomorrow(self):
        keyboard = get_settlement_type_keyboard()
        buttons = [
            button
            for row in keyboard.inline_keyboard
            for button in row
        ]
        day_after_tomorrow = [
            button for button in buttons if button.text == "⚠️ پس‌فردایی"
        ]
        self.assertEqual(len(day_after_tomorrow), 1)
        self.assertEqual(
            day_after_tomorrow[0].callback_data,
            TradeSettlementCallback(
                type=SettlementType.DAY_AFTER_TOMORROW.value
            ).pack(),
        )
        self.assertEqual(
            [button.callback_data for button in keyboard.inline_keyboard[0]],
            [
                TradeSettlementCallback(type=SettlementType.CASH.value).pack(),
                TradeSettlementCallback(type=SettlementType.TOMORROW.value).pack(),
                TradeSettlementCallback(
                    type=SettlementType.DAY_AFTER_TOMORROW.value
                ).pack(),
            ],
        )

        edit_keyboard = get_wizard_edit_keyboard(is_wholesale=True)
        settlement_labels = [
            button.text
            for row in edit_keyboard.inline_keyboard
            for button in row
            if "نقدی" in button.text
        ]
        self.assertEqual(
            settlement_labels,
            ["نقدی / فردایی / پس‌فردایی"],
        )


if __name__ == "__main__":
    unittest.main()

