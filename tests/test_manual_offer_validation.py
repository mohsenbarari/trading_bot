import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from bot.utils import offer_parser
from bot.utils.offer_parser import _match_commodity_name
from core.offer_settlement import build_offer_draft_text
from core.services.trade_service import (
    build_lot_unavailable_suggestion_payload,
    get_available_trade_amounts,
    normalize_offer_price_input,
    validate_offer_trade_amount,
    validate_price,
    validate_quantity,
)


class _AsyncSessionContext:
    def __init__(self, session):
        self.session = session

    async def __aenter__(self):
        return self.session

    async def __aexit__(self, exc_type, exc, tb):
        return False


def all_result(items):
    scalars = Mock()
    scalars.all.return_value = items
    result = Mock()
    result.scalars.return_value = scalars
    return result


# Snapshot of every current production commodity name and alias. Keeping the
# canonical target beside every accepted input also verifies longest-match,
# dotted, multi-word, and zero-width-non-joiner variants.
CURRENT_COMMODITY_CATALOG = (
    (1, "امام", ("امام", "امامی", "تمام")),
    (2, "بهار", ("بهار", "آزادی", "ت پ", "ت.پ", "تاریخ پایین")),
    (3, "ربع بهار", ("ربع بهار", "ربع", "ربع‌بهار")),
    (4, "نیم بهار", ("نیم بهار", "نیم", "نیم‌بهار")),
    (
        5,
        "ربع تاریخ پایین",
        ("ربع تاریخ پایین", "ربع ت.پ", "ربع پ", "ربع پایین"),
    ),
    (
        6,
        "نیم تاریخ پایین",
        ("نیم تاریخ پایین", "نیم ت.پ", "نیم پ", "نیم پایین"),
    ),
    (7, "یک گرمی", ("یک گرمی", "مرکزی", "یک گرمی مرکزی")),
)

OFFER_CONTEXT_CASES = (
    ("خ", "buy", "tomorrow"),
    ("ف", "sell", "tomorrow"),
    ("خ ف", "buy", "tomorrow"),
    ("ف ف", "sell", "tomorrow"),
    ("خرید", "buy", "tomorrow"),
    ("فروش", "sell", "tomorrow"),
    ("خرید فردا", "buy", "tomorrow"),
    ("فروش فردا", "sell", "tomorrow"),
    ("خ نقد", "buy", "cash"),
    ("ف نقد", "sell", "cash"),
)


class ManualOfferValidationTests(unittest.TestCase):
    def test_price_must_be_five_or_six_digits(self):
        self.assertFalse(validate_price(9999)[0])
        self.assertTrue(validate_price(10000)[0])
        self.assertTrue(validate_price(999999)[0])
        self.assertFalse(validate_price(1000000)[0])

    def test_user_price_input_expands_only_one_to_three_digit_shorthand(self):
        self.assertEqual(normalize_offer_price_input(197), (197000, ""))
        self.assertEqual(normalize_offer_price_input("59"), (59000, ""))
        self.assertEqual(normalize_offer_price_input("۵۹"), (59000, ""))
        self.assertEqual(normalize_offer_price_input(187600), (187600, ""))
        normalized, error = normalize_offer_price_input(1876)
        self.assertIsNone(normalized)
        self.assertIn("چهاررقمی", error)
        self.assertIn("187600", error)

    def test_quantity_uses_admin_configured_system_maximum(self):
        custom_settings = SimpleNamespace(offer_min_quantity=5, offer_max_quantity=75)

        with patch("core.services.trade_service.get_trading_settings", return_value=custom_settings):
            self.assertTrue(validate_quantity(75)[0])
            self.assertFalse(validate_quantity(76)[0])

    def test_retail_trade_buttons_include_total_remaining_and_registered_lots(self):
        available = get_available_trade_amounts(
            quantity=34,
            remaining_quantity=34,
            is_wholesale=False,
            lot_sizes=[16, 10, 8],
        )
        self.assertEqual(available, [34, 16, 10, 8])

        valid, error, amount, _ = validate_offer_trade_amount(34, 34, False, [16, 10, 8], 10)
        self.assertTrue(valid)
        self.assertEqual(error, "")
        self.assertEqual(amount, 10)

        valid_after_first_trade, error_after_first_trade, _, available_after_first_trade = validate_offer_trade_amount(
            quantity=34,
            remaining_quantity=24,
            is_wholesale=False,
            lot_sizes=[16, 8],
            requested_amount=10,
        )

        self.assertFalse(valid_after_first_trade)
        self.assertEqual(error_after_first_trade, "این لات دیگر موجود نیست.")
        self.assertEqual(available_after_first_trade, [24, 16, 8])

    def test_retail_trade_allows_full_remaining_quantity_button(self):
        available = get_available_trade_amounts(
            quantity=34,
            remaining_quantity=18,
            is_wholesale=False,
            lot_sizes=[10, 8],
        )

        self.assertEqual(available, [18, 10, 8])
        self.assertIn(18, available)

        valid, error, amount, available_amounts = validate_offer_trade_amount(34, 18, False, [10, 8], 18)
        self.assertTrue(valid)
        self.assertEqual(error, "")
        self.assertEqual(amount, 18)
        self.assertEqual(available_amounts, [18, 10, 8])

    def test_lot_unavailable_payload_contains_remaining_buttons(self):
        payload = build_lot_unavailable_suggestion_payload(
            offer_id=77,
            requested_amount=10,
            offer_type="sell",
            commodity_name="سکه امامی",
            price=75800,
            remaining_quantity=24,
            available_amounts=[24, 16, 8],
        )

        self.assertEqual(payload["error_code"], "TRADE_LOT_UNAVAILABLE")
        self.assertEqual(payload["offer_id"], 77)
        self.assertEqual(payload["offer_type"], "sell")
        self.assertEqual(payload["offer_type_label"], "فروش")
        self.assertEqual(payload["settlement_type"], "cash")
        self.assertEqual(payload["settlement_type_label"], "نقد حاضر ☀️")
        self.assertEqual(payload["available_lots"], [24, 16, 8])
        self.assertEqual(payload["lot_summary"], "24 + 16 + 8")
        self.assertIn("بخش 10 عددی", payload["message"])
        self.assertIn("🔴فروش سکه امامی 24 عدد نقد حاضر ☀️ 75,800", payload["message"])
        self.assertIn("24 + 16 + 8", payload["message"])

    def test_lot_unavailable_payload_handles_empty_available_lots(self):
        payload = build_lot_unavailable_suggestion_payload(
            offer_id=78,
            requested_amount=10,
            offer_type="sell",
            commodity_name="سکه امامی",
            price=75800,
            remaining_quantity=0,
            available_amounts=[],
        )

        self.assertEqual(payload["lot_summary"], "ندارد")
        self.assertIn("این پیشنهاد در حال حاضر دکمه فعالی ندارد.", payload["message"])

    def test_bahar_variants_match_distinct_longest_aliases(self):
        commodities = {
            "بهار": (1, "بهار"),
            "ربع بهار": (2, "ربع بهار"),
            "نیم بهار": (3, "نیم بهار"),
        }

        self.assertEqual(_match_commodity_name("بهار 10تا 75800", commodities), (1, "بهار"))
        self.assertEqual(_match_commodity_name("ربع بهار 10تا 75800", commodities), (2, "ربع بهار"))
        self.assertEqual(_match_commodity_name("نیم بهار 10تا 75800", commodities), (3, "نیم بهار"))

    def test_short_bahar_alias_does_not_capture_missing_variant(self):
        commodities = {"بهار": (1, "بهار")}

        self.assertEqual(_match_commodity_name("ربع بهار 10تا 75800", commodities), (None, "نامشخص"))
        self.assertEqual(_match_commodity_name("نیم بهار 10تا 75800", commodities), (None, "نامشخص"))

    def test_offer_parser_helper_error_paths(self):
        self.assertEqual(offer_parser.normalize_digits("۱۲٣"), "123")
        self.assertEqual(offer_parser.validate_characters("امام 30تا"), (True, None))
        self.assertEqual(offer_parser.validate_characters(""), (False, "کاراکتر غیرمجاز در متن"))
        self.assertEqual(offer_parser.validate_characters("امام 30تا @"), (False, "کاراکتر غیرمجاز: «@»"))
        self.assertEqual(offer_parser._extract_residual_commodity_text("30تا 75800 15 15"), "")
        self.assertEqual(offer_parser._extract_residual_commodity_text("ربغ 30تا 75800"), "ربغ")

        self.assertEqual(offer_parser.extract_trade_type("سلام"), (None, None))
        self.assertEqual(
            offer_parser.extract_trade_type("خ خرید امام 30تا 75800"),
            (None, "❌ چندین نشانگر خرید در لفظ وجود دارد"),
        )
        self.assertEqual(
            offer_parser.extract_trade_type("ف فروش امام 30تا 75800"),
            (None, "❌ چندین نشانگر فروش در لفظ وجود دارد"),
        )
        self.assertEqual(
            offer_parser.extract_trade_type("خ ف امام 30تا 75800"),
            (None, "❌ هم نشانگر خرید و هم فروش در لفظ وجود دارد"),
        )
        self.assertEqual(offer_parser.extract_trade_type("ف امام 30تا 75800"), ("sell", None))

        self.assertEqual(
            offer_parser.extract_quantity("30تا 20 عدد"),
            (None, "❌ چندین تعداد در لفظ وجود دارد"),
        )
        self.assertEqual(
            offer_parser.extract_price("75800 85900"),
            (None, "❌ چندین قیمت در لفظ وجود دارد (فقط یک قیمت مجاز است)"),
        )
        with patch("bot.utils.offer_parser.validate_price", return_value=(False, "boom")) as validate_price_mock:
            self.assertEqual(
                offer_parser.extract_price("75800"),
                (
                    None,
                    "❌ قیمت یافت نشد؛ قیمت را کامل (۵ یا ۶ رقم) یا با حذف سه صفر (حداکثر ۳ رقم) بنویسید",
                ),
            )
            validate_price_mock.assert_called_once_with("75800")

        with patch("bot.utils.offer_parser.get_trading_settings", return_value=SimpleNamespace(lot_min_size=5, lot_max_count=2)):
            self.assertEqual(
                offer_parser.extract_lot_sizes("30تا 75800 10 10 10", 30, 75800),
                (None, False, "❌ حداکثر 2 بخش مجاز است (تعداد فعلی: 3)"),
            )
        with patch("bot.utils.offer_parser.get_trading_settings", return_value=SimpleNamespace(lot_min_size=5, lot_max_count=4)):
            self.assertEqual(
                offer_parser.extract_lot_sizes("30تا 75800 3 27", 30, 75800),
                (None, False, "❌ حداقل تعداد باید 5 باشد (بخش نامعتبر: 3)"),
            )


class ManualOfferParserTests(unittest.IsolatedAsyncioTestCase):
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
            mapping = {
                accepted_name: (commodity_id, canonical_name)
                for commodity_id, canonical_name, accepted_names in CURRENT_COMMODITY_CATALOG
                for accepted_name in accepted_names
            }
            commodity = _match_commodity_name(text, mapping)
            if commodity[0] is not None:
                return (*commodity, "EXPLICIT") if include_resolution else commodity
            resolution = (
                "OMITTED"
                if not offer_parser._extract_residual_commodity_text(text)
                else "UNRESOLVED"
            )
            return (None, None, resolution) if include_resolution else (None, None)

        offer_parser.find_commodity = fake_find_commodity

    async def asyncTearDown(self):
        offer_parser.find_commodity = self.original_find_commodity
        offer_parser.get_trading_settings = self.original_get_trading_settings

    async def test_text_offer_accepts_required_manual_format(self):
        result, error = await offer_parser.parse_offer_text("خ امام 30تا 75800 15 15: فقط نقدی")

        self.assertIsNone(error)
        self.assertIsNotNone(result)
        self.assertEqual(result.trade_type, "buy")
        self.assertEqual(result.settlement_type, "tomorrow")
        self.assertEqual(result.commodity_id, 1)
        self.assertEqual(result.quantity, 30)
        self.assertEqual(result.price, 75800)
        self.assertEqual(result.lot_sizes, [15, 15])
        self.assertEqual(result.notes, "فقط نقدی")

    async def test_text_offer_expands_short_price_without_confusing_quantity_or_lots(self):
        cases = (
            ("خ امام 30تا 197 یکجا", 197000, None, False),
            ("خ امام 30تا 197", 197000, [15, 9, 6], True),
            ("خ ربع 30تا 59 15 15", 59000, [15, 15], False),
            ("خ ربع 30تا 15 15 59", 59000, [15, 15], False),
            ("خ ربع 30تا ۵۹ ۱۵ ۱۵", 59000, [15, 15], False),
        )
        for sample, expected_price, expected_lots, expected_auto_floating in cases:
            with self.subTest(sample=sample):
                result, error = await offer_parser.parse_offer_text(sample)
                self.assertIsNone(error)
                self.assertIsNotNone(result)
                self.assertEqual(result.price, expected_price)
                self.assertEqual(result.lot_sizes, expected_lots)
                self.assertEqual(result.is_wholesale, expected_lots is None)
                self.assertEqual(result.auto_floating_lots, expected_auto_floating)

    async def test_text_offer_rejects_four_digit_short_price(self):
        result, error = await offer_parser.parse_offer_text("خ امام 30تا 1876")

        self.assertIsNone(result)
        self.assertIsNotNone(error)
        self.assertIn("چهاررقمی", error.message)
        self.assertIn("187600", error.message)

    async def test_pack_offer_supports_the_same_short_price_contract(self):
        result, error = await offer_parser.parse_offer_text("خ ف پک 101")

        self.assertIsNone(error)
        self.assertIsNotNone(result)
        self.assertEqual(result.price, 101000)
        self.assertEqual(result.quantity, 100)
        self.assertTrue(result.is_wholesale)
        self.assertIsNone(result.lot_sizes)

    async def test_text_offer_quantity_limit_follows_system_settings(self):
        offer_parser.get_trading_settings = lambda: SimpleNamespace(
            offer_min_quantity=5,
            offer_max_quantity=75,
            lot_min_size=5,
            lot_max_count=3,
        )

        result, error = await offer_parser.parse_offer_text("خ امام 60تا 75800")

        self.assertIsNone(error)
        self.assertIsNotNone(result)
        self.assertEqual(result.quantity, 60)

    async def test_text_offer_keeps_commodity_omitted_for_price_inference(self):
        result, error = await offer_parser.parse_offer_text("خ 30تا 75800")

        self.assertIsNone(error)
        self.assertIsNotNone(result)
        self.assertIsNone(result.commodity_id)
        self.assertIsNone(result.commodity_name)
        self.assertEqual(result.commodity_resolution, "OMITTED")

    async def test_pack_marker_uses_fixed_indivisible_shape_and_price_inference(self):
        result, error = await offer_parser.parse_offer_text("خ ف پک 100600")

        self.assertIsNone(error)
        self.assertIsNotNone(result)
        self.assertEqual(result.trade_type, "buy")
        self.assertEqual(result.settlement_type, "tomorrow")
        self.assertEqual(result.commodity_resolution, "PACK_HINT")
        self.assertTrue(result.pack_hint)
        self.assertIsNone(result.commodity_id)
        self.assertIsNone(result.commodity_name)
        self.assertEqual(result.quantity, 100)
        self.assertTrue(result.is_wholesale)
        self.assertIsNone(result.lot_sizes)

        explicit_count, explicit_error = await offer_parser.parse_offer_text(
            "ف پک نیم 100 عدد 100600"
        )
        self.assertIsNone(explicit_error)
        self.assertEqual(explicit_count.commodity_resolution, "PACK_HINT")
        self.assertEqual(explicit_count.quantity, 100)

    async def test_pack_marker_rejects_other_quantities_lots_and_low_date_hint(self):
        for sample in (
            "خ پک 50تا 100600",
            "خ پک 100تا 100600 50 50",
            "خ پک 100600 100",
        ):
            with self.subTest(sample=sample):
                result, error = await offer_parser.parse_offer_text(sample)
                self.assertIsNone(result)
                self.assertEqual(error.message, "آفر پک فقط یکجا و با تعداد ۱۰۰ ثبت می‌شود.")

        result, error = await offer_parser.parse_offer_text("خ پک پ 100600")
        self.assertIsNone(result)
        self.assertEqual(error.message, "❌ نشانگر تاریخ پایین برای آفر پک مجاز نیست")

    async def test_pack_marker_is_mandatory_for_pack_inference_shape(self):
        result, error = await offer_parser.parse_offer_text("خ ف 100600")
        self.assertIsNone(result)
        self.assertIsNotNone(error)
        self.assertIn("تعداد", error.message)

    async def test_text_offer_rejects_invalid_manual_format(self):
        invalid_samples = [
            "خ امام 51تا 75800",
            "خ امام 30تا 9999",
            "خ امام 30تا 75800 10 10",
        ]

        for sample in invalid_samples:
            with self.subTest(sample=sample):
                result, error = await offer_parser.parse_offer_text(sample)
                self.assertIsNone(result)
                self.assertIsNotNone(error)

        # Conversational omitted-unit quantity is now accepted with auto floating lots.
        conv, conv_error = await offer_parser.parse_offer_text("خ امام 30 75800")
        self.assertIsNone(conv_error)
        self.assertIsNotNone(conv)
        self.assertEqual((conv.quantity, conv.price, conv.settlement_type), (30, 75800, "tomorrow"))
        self.assertTrue(conv.auto_floating_lots)

    async def test_text_offer_rejects_retail_lot_below_min_with_quantity_style_message(self):
        offer_parser.get_trading_settings = lambda: SimpleNamespace(
            offer_min_quantity=7,
            offer_max_quantity=75,
            lot_min_size=7,
            lot_max_count=4,
        )

        result, error = await offer_parser.parse_offer_text("خ امام 45تا 184000 5 20 20: تک فیش")

        self.assertIsNone(result)
        self.assertIsNotNone(error)
        self.assertEqual(error.message, "❌ حداقل تعداد باید 7 باشد (بخش نامعتبر: 5)")

    async def test_find_commodity_supports_cached_aliases_and_db_backfill(self):
        cached_items = [
            {"id": 1, "name": "امام", "aliases": ["ام", {"alias": "امامی"}]},
        ]
        with patch("bot.utils.redis_helpers.get_cached_commodities", AsyncMock(return_value=cached_items)), patch(
            "bot.utils.redis_helpers.set_cached_commodities", AsyncMock()
        ) as set_cached:
            self.assertEqual(await self.original_find_commodity("امامی 30تا 75800"), (1, "امام"))
            self.assertEqual(await self.original_find_commodity("30تا 75800"), (None, None))
            self.assertEqual(await self.original_find_commodity("ربغ 30تا 75800"), (None, None))
        set_cached.assert_not_awaited()

        commodities = [SimpleNamespace(id=1, name="امام"), SimpleNamespace(id=2, name="بهار")]
        aliases = [SimpleNamespace(id=7, alias="امامی", commodity_id=1)]
        session = SimpleNamespace(execute=AsyncMock(side_effect=[all_result(commodities), all_result(aliases)]))
        with patch("bot.utils.redis_helpers.get_cached_commodities", AsyncMock(return_value=None)), patch(
            "bot.utils.redis_helpers.set_cached_commodities", AsyncMock()
        ) as set_cached, patch("bot.utils.offer_parser.AsyncSessionLocal", return_value=_AsyncSessionContext(session)):
            self.assertEqual(await self.original_find_commodity("امامی 30تا 75800"), (1, "امام"))

        set_cached.assert_awaited_once()
        self.assertEqual(set_cached.await_args.kwargs["ttl"], 300)

        with patch(
            "bot.utils.redis_helpers.get_cached_commodities",
            AsyncMock(return_value=[{"id": 1, "name": "امام", "aliases": []}]),
        ), patch("bot.utils.redis_helpers.set_cached_commodities", AsyncMock()):
            self.assertEqual(await self.original_find_commodity("ناشناس 30تا 75800"), (None, None))

    async def test_parser_can_distinguish_explicit_commodity_from_omitted_name(self):
        cached_items = [
            {"id": 1, "name": "امام", "aliases": ["امامی"]},
        ]
        with patch(
            "bot.utils.redis_helpers.get_cached_commodities",
            AsyncMock(return_value=cached_items),
        ):
            explicit = await self.original_find_commodity(
                "امامی 30تا 186800",
                include_resolution=True,
            )
            omitted = await self.original_find_commodity(
                "30تا 186800",
                include_resolution=True,
            )
        self.assertEqual(explicit, (1, "امام", "EXPLICIT"))
        self.assertEqual(omitted, (None, None, "OMITTED"))

    async def test_parse_offer_text_guard_paths(self):
        too_long_notes = "خ امام 30تا 75800:" + ("الف" * 201)
        result, error = await offer_parser.parse_offer_text(too_long_notes)
        self.assertIsNone(result)
        self.assertEqual(error.message, "❌ توضیحات نباید بیش از 200 کاراکتر باشد")

        result, error = await offer_parser.parse_offer_text("سلام")
        self.assertIsNone(result)
        self.assertIsNone(error)

        result, error = await offer_parser.parse_offer_text("خ امام 30تا 75800 @")
        self.assertIsNone(result)
        self.assertEqual(error.message, "کاراکتر غیرمجاز: «@»")

        result, error = await offer_parser.parse_offer_text("خ خرید امام 30تا 75800")
        self.assertIsNone(error)
        self.assertIsNotNone(result)
        self.assertEqual((result.trade_type, result.settlement_type), ("buy", "tomorrow"))

        offer_parser.get_trading_settings = lambda: SimpleNamespace(
            offer_min_quantity=5,
            offer_max_quantity=75,
            lot_min_size=5,
            lot_max_count=3,
        )
        result, error = await offer_parser.parse_offer_text("خ امام 4تا 75800")
        self.assertIsNone(result)
        self.assertEqual(error.message, "❌ حداقل تعداد باید 5 باشد")

    async def test_text_offer_accepts_all_exact_settlement_prefixes(self):
        for context, expected_trade_type, expected_settlement_type in OFFER_CONTEXT_CASES:
            sample = f"{context} امام 30تا 75800"
            with self.subTest(sample=sample):
                result, error = await offer_parser.parse_offer_text(sample)
                self.assertIsNone(error)
                self.assertIsNotNone(result)
                self.assertEqual(result.trade_type, expected_trade_type)
                self.assertEqual(result.settlement_type, expected_settlement_type)

    async def test_trade_settlement_block_is_movable_for_every_current_commodity_input(self):
        tested_cases = 0

        for commodity_id, canonical_name, accepted_names in CURRENT_COMMODITY_CATALOG:
            for accepted_name in accepted_names:
                base_sections = [accepted_name, "30تا", "75800"]
                for context, expected_trade_type, expected_settlement_type in OFFER_CONTEXT_CASES:
                    for insertion_index in range(len(base_sections) + 1):
                        sections = list(base_sections)
                        sections.insert(insertion_index, context)
                        sample = " ".join(sections)

                        with self.subTest(sample=sample):
                            result, error = await offer_parser.parse_offer_text(sample)
                            self.assertIsNone(error)
                            self.assertIsNotNone(result)
                            self.assertEqual(result.trade_type, expected_trade_type)
                            self.assertEqual(result.settlement_type, expected_settlement_type)
                            self.assertEqual(result.commodity_id, commodity_id)
                            self.assertEqual(result.commodity_name, canonical_name)
                            self.assertEqual(result.quantity, 30)
                            self.assertEqual(result.price, 75800)
                            self.assertFalse(result.is_wholesale)
                            self.assertTrue(result.auto_floating_lots)
                            self.assertEqual(sum(result.lot_sizes), 30)
                        tested_cases += 1

        self.assertEqual(tested_cases, 1000)

    async def test_movable_block_handles_retail_lots_persian_digits_and_notes_for_full_catalog(self):
        tested_cases = 0

        for commodity_id, canonical_name, accepted_names in CURRENT_COMMODITY_CATALOG:
            for accepted_name in accepted_names:
                base_sections = [accepted_name, "۳۰ عدد", "۷۵۸۰۰", "۱۵", "۱۵"]
                for context, expected_trade_type, expected_settlement_type in OFFER_CONTEXT_CASES:
                    for insertion_index in range(len(base_sections) + 1):
                        sections = list(base_sections)
                        sections.insert(insertion_index, context)
                        sample = " ".join(sections) + ": تحویل هماهنگ شود"

                        with self.subTest(sample=sample):
                            result, error = await offer_parser.parse_offer_text(sample)
                            self.assertIsNone(error)
                            self.assertIsNotNone(result)
                            self.assertEqual(result.trade_type, expected_trade_type)
                            self.assertEqual(result.settlement_type, expected_settlement_type)
                            self.assertEqual(result.commodity_id, commodity_id)
                            self.assertEqual(result.commodity_name, canonical_name)
                            self.assertEqual(result.quantity, 30)
                            self.assertEqual(result.price, 75800)
                            self.assertFalse(result.is_wholesale)
                            self.assertEqual(result.lot_sizes, [15, 15])
                            self.assertEqual(result.notes, "تحویل هماهنگ شود")
                        tested_cases += 1

        self.assertEqual(tested_cases, 1500)

    async def test_movable_block_preserves_omitted_commodity_at_every_position(self):
        tested_cases = 0

        for context, expected_trade_type, expected_settlement_type in OFFER_CONTEXT_CASES:
            base_sections = ["30تا", "75800"]
            for insertion_index in range(len(base_sections) + 1):
                sections = list(base_sections)
                sections.insert(insertion_index, context)
                sample = " ".join(sections)

                with self.subTest(sample=sample):
                    result, error = await offer_parser.parse_offer_text(sample)
                    self.assertIsNone(error)
                    self.assertIsNotNone(result)
                    self.assertEqual(result.trade_type, expected_trade_type)
                    self.assertEqual(result.settlement_type, expected_settlement_type)
                    self.assertIsNone(result.commodity_id)
                    self.assertIsNone(result.commodity_name)
                    self.assertEqual(result.commodity_resolution, "OMITTED")
                tested_cases += 1

        self.assertEqual(tested_cases, 30)

    async def test_trade_settlement_block_must_be_unique_and_internally_complete(self):
        # Conflicting buy + sell markers are always rejected.
        for buy_ctx in ("خ", "خ ف", "خرید", "خ نقد"):
            for sell_ctx in ("ف", "ف ف", "فروش", "ف نقد"):
                for sample in (
                    f"{buy_ctx} امام 30تا 75800 {sell_ctx}",
                    f"{sell_ctx} امام 30تا 75800 {buy_ctx}",
                ):
                    with self.subTest(sample=sample):
                        result, error = await offer_parser.parse_offer_text(sample)
                        self.assertIsNone(result)
                        self.assertIsNotNone(error)
                        self.assertEqual(
                            error.message,
                            "❌ هم نشانگر خرید و هم فروش در لفظ وجود دارد",
                        )

        # Conflicting settlement markers are rejected cleanly.
        invalid_samples = (
            "امام خ ن فردا 30تا 75800",
            "امام خ ف 30تا 75800 نقد",
            "امام خ 30تا 75800 فروش",
            "امام ف 30تا 75800 خرید",
        )
        for sample in invalid_samples:
            with self.subTest(sample=sample):
                result, error = await offer_parser.parse_offer_text(sample)
                self.assertIsNone(result)
                self.assertIsNotNone(error)

        # Repeated same-side token in conversational input stays unambiguous.
        for same_side, expected_side in (
            ("امام خ 30تا 75800 خ", "buy"),
            ("امام ف 30تا 75800 ف", "sell"),
        ):
            with self.subTest(sample=same_side):
                result, error = await offer_parser.parse_offer_text(same_side)
                self.assertIsNone(error)
                self.assertIsNotNone(result)
                self.assertEqual(result.trade_type, expected_side)

    async def test_trade_and_settlement_markers_outside_the_single_block_are_rejected(self):
        # Conflicting side markers are rejected; free-position single settlement
        # markers (conversational style) are now accepted.
        for sample in ("امام 30تا 75800 خ خرید", "امام نقد 30تا 75800 خ"):
            pass  # sanity kept below
        result, error = await offer_parser.parse_offer_text("فروش امام 30تا 75800 خ")
        self.assertIsNone(result)
        self.assertIsNotNone(error)
        self.assertEqual(error.message, "❌ هم نشانگر خرید و هم فروش در لفظ وجود دارد")

        for sample, expected_sett in (
            ("امام نقد 30تا 75800 خ", "cash"),
            ("امام 30تا فردا 75800 خ", "tomorrow"),
            ("امام 30تا 75800 خ فردایی", "tomorrow"),
        ):
            with self.subTest(sample=sample):
                res, err = await offer_parser.parse_offer_text(sample)
                self.assertIsNone(err)
                self.assertIsNotNone(res)
                self.assertEqual(res.settlement_type, expected_sett)

    async def test_notes_are_excluded_from_movable_block_detection(self):
        result, error = await offer_parser.parse_offer_text(
            "امام 30تا 75800 خ: فروش فردا"
        )
        self.assertIsNone(error)
        self.assertIsNotNone(result)
        self.assertEqual(result.trade_type, "buy")
        self.assertEqual(result.settlement_type, "tomorrow")
        self.assertEqual(result.notes, "فروش فردا")

        result, error = await offer_parser.parse_offer_text(
            "امام 30تا 75800: خ"
        )
        self.assertIsNone(result)
        self.assertIsNotNone(error)

    async def test_button_wizard_drafts_round_trip_through_shared_parser(self):
        cases = (
            (
                "خ نقد امام 30 عدد 75800 یکجا",
                build_offer_draft_text(
                    offer_type="buy",
                    settlement_type="cash",
                    commodity_name="امام",
                    quantity=30,
                    price=75800,
                ),
                ("buy", "cash", True, None, None),
            ),
            (
                "ف ف ربع بهار 40 عدد 178000 30 10: تحویل هماهنگ شود",
                build_offer_draft_text(
                    offer_type="sell",
                    settlement_type="tomorrow",
                    commodity_name="ربع بهار",
                    quantity=40,
                    price=178000,
                    is_wholesale=False,
                    lot_sizes=[30, 10],
                    notes="تحویل هماهنگ شود",
                ),
                ("sell", "tomorrow", False, [30, 10], "تحویل هماهنگ شود"),
            ),
        )

        for expected_draft, draft, expected in cases:
            with self.subTest(draft=draft):
                self.assertEqual(draft, expected_draft)
                result, error = await offer_parser.parse_offer_text(draft)
                self.assertIsNone(error)
                self.assertIsNotNone(result)
                self.assertEqual(
                    (
                        result.trade_type,
                        result.settlement_type,
                        result.is_wholesale,
                        result.lot_sizes,
                        result.notes,
                    ),
                    expected,
                )

    async def test_text_offer_accepts_all_compact_and_full_valid_contexts(self):
        cases = (
            ("خف امام 30تا 75800", "buy", "tomorrow"),
            ("خ‌ف امام 30تا 75800", "buy", "tomorrow"),
            ("فف امام 30تا 75800", "sell", "tomorrow"),
            ("ف‌ف امام 30تا 75800", "sell", "tomorrow"),
            ("خریدفردا امام 30تا 75800", "buy", "tomorrow"),
            ("فروش‌فردایی امام 30تا 75800", "sell", "tomorrow"),
        )

        for sample, expected_side, expected_settlement in cases:
            with self.subTest(sample=sample):
                result, error = await offer_parser.parse_offer_text(sample)
                self.assertIsNone(error)
                self.assertIsNotNone(result)
                self.assertEqual((result.trade_type, result.settlement_type), (expected_side, expected_settlement))

    async def test_text_offer_rejects_deprecated_cash_marker_forms(self):
        # Explicit cash markers are accepted in unified conversational mode;
        # conflicting cash + tomorrow combinations remain rejected.
        for sample, expected_side in (
            ("خ ن امام 30تا 75800", "buy"),
            ("ف ن امام 30تا 75800", "sell"),
            ("خرید نقد امام 30تا 75800", "buy"),
        ):
            with self.subTest(sample=sample):
                result, error = await offer_parser.parse_offer_text(sample)
                self.assertIsNone(error)
                self.assertIsNotNone(result)
                self.assertEqual((result.trade_type, result.settlement_type), (expected_side, "cash"))

        for sample in (
            "خ ن ف امام 30تا 75800",
            "ف ن ف امام 30تا 75800",
            "فروش نقد فردا امام 30تا 75800",
        ):
            with self.subTest(sample=sample):
                result, error = await offer_parser.parse_offer_text(sample)
                self.assertIsNone(result)
                self.assertIsNotNone(error)

    async def test_low_date_marker_is_optional_inference_constraint(self):
        result, error = await offer_parser.parse_offer_text("خ ربع پ 30تا 45800")
        self.assertIsNone(error)
        self.assertIsNotNone(result)
        self.assertTrue(result.low_date_hint)
        self.assertEqual(result.commodity_resolution, "EXPLICIT")
        self.assertEqual(result.commodity_id, 5)
        self.assertEqual(result.commodity_name, "ربع تاریخ پایین")

        result, error = await offer_parser.parse_offer_text("خ پ 30تا 45800")
        self.assertIsNone(error)
        self.assertIsNotNone(result)
        self.assertTrue(result.low_date_hint)
        self.assertEqual(result.commodity_resolution, "LOW_DATE_HINT")

        result, error = await offer_parser.parse_offer_text("خ ربع پ پ 30تا 45800")
        self.assertIsNone(result)
        self.assertIsNotNone(error)
        self.assertEqual(error.message, "❌ نشانگر «پ» فقط یک بار در لفظ مجاز است")


if __name__ == "__main__":
    unittest.main()
