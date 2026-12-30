"""First-pass private coin-group parsing tests; no raw inputs are persisted."""

from __future__ import annotations

from pathlib import Path
import json
import tempfile
import unittest

from core.market_intelligence.coin_groups import (
    CoinGroupMessageInput,
    coin_group_settlement_conflict_reason,
    coin_group_offer_observations,
    parse_coin_group_offers,
)
from core.market_intelligence.market_store import (
    connect_market_store,
    initialize_market_store,
    upsert_observation,
)


class CoinGroupParserTests(unittest.TestCase):
    def source(self, text: str, **changes: object) -> CoinGroupMessageInput:
        values: dict[str, object] = {
            "group_number": 1,
            "source_event_id": "private-message-1",
            "published_at_utc": "2026-08-04T10:00:00Z",
            "available_at_utc": "2026-08-04T10:00:05Z",
            "text": text,
        }
        values.update(changes)
        return CoinGroupMessageInput(**values)  # type: ignore[arg-type]

    def test_explicit_coin_offer_preserves_market_dimensions(self) -> None:
        parsed = parse_coin_group_offers(self.source("امامی فروش 186,900 / 5 تا نقدی"))

        self.assertEqual(len(parsed), 1)
        offer = parsed[0]
        self.assertEqual(
            (
                offer.commodity_code,
                offer.price_project_thousand_toman,
                offer.quantity,
                offer.side,
                offer.settlement_term,
                offer.trade_form,
                offer.quality_state,
            ),
            ("IMAM", 186_900, 5, "SELL", "CASH", "PHYSICAL", "ELIGIBLE"),
        )

    def test_unnamed_offer_is_not_silently_defaulted_to_imam(self) -> None:
        parsed = parse_coin_group_offers(self.source("خرید 181,900 / 5 تا فردایی"))

        self.assertEqual(len(parsed), 1)
        self.assertIsNone(parsed[0].commodity_code)
        self.assertEqual(parsed[0].quality_state, "PENDING_REVIEW")
        self.assertIn("POINT_IN_TIME", parsed[0].resolution_reason)

    def test_low_date_and_price_shorthand_are_normalized(self) -> None:
        parsed = parse_coin_group_offers(self.source("ربع تاریخ پایین خ 458 / 10 تا"))

        self.assertEqual(len(parsed), 1)
        self.assertEqual(
            (parsed[0].commodity_code, parsed[0].price_project_thousand_toman),
            ("QUARTER_LOW_DATE", 45_800),
        )
        self.assertEqual(parsed[0].settlement_term, "TOMORROW")

    def test_old_and_new_settlement_syntax_and_nagh_are_distinguished(self) -> None:
        cases = {
            "خ ن ف امام 10 تا 183000": "TOMORROW",
            "خ ن امام 10 تا 183000": "CASH",
            "خن امام 10 تا 183000": "CASH",
            "خ ف امام 10 تا 183000": "TOMORROW",
            "خنف امام 10 تا 183000": "TOMORROW",
            "خ امام 10 تا 183000": "TOMORROW",
            "خ نق امام 10 تا 183000": "CASH",
            "10 تا نق خ 183000 امام": "CASH",
        }
        for text, expected in cases.items():
            with self.subTest(text=text):
                parsed = parse_coin_group_offers(self.source(text))
                self.assertEqual(len(parsed), 1)
                self.assertEqual(parsed[0].settlement_term, expected)

        self.assertEqual(
            coin_group_settlement_conflict_reason("خ ن ف امام 10 تا 183000", "CASH"),
            "SETTLEMENT_LABEL_CASH_BUT_TEXT_TOMORROW",
        )
        self.assertEqual(
            coin_group_settlement_conflict_reason("10 تا نق خ 183000", "TOMORROW"),
            "SETTLEMENT_LABEL_TOMORROW_BUT_TEXT_CASH",
        )

    def test_mint_year_is_metadata_and_thursday_uses_calendar_settlement(self) -> None:
        dated = parse_coin_group_offers(
            self.source("امام 1404 فروش 186,900 / 5 تا")
        )
        self.assertEqual(len(dated), 1)
        self.assertEqual(dated[0].price_project_thousand_toman, 186_900)
        # 2026-08-04 is Tuesday in Tehran; Thursday is DAY_AFTER_TOMORROW per calendar rules.
        thursday = parse_coin_group_offers(self.source("امام فروش 186,900 / 5 تا پنجشنبه"))
        self.assertEqual(len(thursday), 1)
        self.assertEqual(thursday[0].settlement_term, "DAY_AFTER_TOMORROW")
        mixed = parse_coin_group_offers(
            self.source("امام 1404 فروش 186,900 / 5 تا\nنیم بهار فروش 94,500 / 5 تا")
        )
        self.assertEqual(
            [item.commodity_code for item in mixed],
            ["IMAM", "HALF_BAHAR"],
        )

    def test_dot_and_attached_slash_are_exact_thousands_separators(self) -> None:
        cases = {
            "نیم ف 95.200 5": (95_200, 5),
            "نیم ف 95/600 ده تا": (95_600, 10),
            "امام ف 188.300 / 5 تا": (188_300, 5),
        }
        for text, expected in cases.items():
            with self.subTest(text=text):
                parsed = parse_coin_group_offers(self.source(text))
                self.assertEqual(len(parsed), 1)
                self.assertEqual(
                    (parsed[0].price_project_thousand_toman, parsed[0].quantity),
                    expected,
                )

    def test_glued_and_bare_quantities_are_contextual_not_prices(self) -> None:
        cases = {
            "189ف 20": (189_000, 20, "SELL"),
            "188600خ 10": (188_600, 10, "BUY"),
            "١٠تا١٨٩ف": (189_000, 10, "SELL"),
            "۱ خريد نقد ۱۸۸": (188_000, 1, "BUY"),
            "۱۰ نیم ۴۰۴ ف ۹۴۵۰۰": (94_500, 10, "SELL"),
            "۲تاف94500 نیم": (94_500, 2, "SELL"),
            "3تا نقدی 187خ": (187_000, 3, "BUY"),
            "5 تا 188/600 ف": (188_600, 5, "SELL"),
        }
        for text, expected in cases.items():
            with self.subTest(text=text):
                parsed = parse_coin_group_offers(self.source(text))
                self.assertEqual(len(parsed), 1)
                self.assertEqual(
                    (
                        parsed[0].price_project_thousand_toman,
                        parsed[0].quantity,
                        parsed[0].side,
                    ),
                    expected,
                )

        cash = parse_coin_group_offers(self.source("3تا نقدی 187خ"))[0]
        self.assertIsNone(cash.commodity_code)
        self.assertEqual(cash.settlement_term, "CASH")

    def test_unnamed_market_prices_use_only_the_canonical_scale(self) -> None:
        cases = {
            "10 تا 209700 ف": (209_700, 10, "SELL"),
            "10 تا 210 خ": (210_000, 10, "BUY"),
        }
        for text, expected in cases.items():
            with self.subTest(text=text):
                parsed = parse_coin_group_offers(self.source(text))
                self.assertEqual(len(parsed), 1)
                self.assertEqual(
                    (
                        parsed[0].price_project_thousand_toman,
                        parsed[0].quantity,
                        parsed[0].side,
                    ),
                    expected,
                )

        # Four digits have no unambiguous project price scale and must not be
        # guessed into a valid market band.
        self.assertEqual(parse_coin_group_offers(self.source("10 تا 2097 خ")), [])

    def test_price_formats_use_explicit_family_or_causal_same_time_context(self) -> None:
        explicit_cases = {
            "20 تا نیم ف 112": ("HALF_BAHAR", 112_000, 20),
            "15 تا ربع بالای 80 ف 54.2": ("QUARTER_LOW_DATE", 54_200, 15),
            "20 تا نیم ف 10300": ("HALF_BAHAR", 103_000, 20),
            "1 دونه ربع خ 5400": ("QUARTER_BAHAR", 54_000, 1),
        }
        for text, expected in explicit_cases.items():
            with self.subTest(text=text):
                item = parse_coin_group_offers(self.source(text))[0]
                self.assertEqual(
                    (item.commodity_code, item.price_project_thousand_toman, item.quantity),
                    expected,
                )

        contextual = parse_coin_group_offers(
            self.source("100 تا 2181 خ"),
            price_context={"IMAM": (217_900, 218_000)},
        )
        self.assertEqual(
            (
                contextual[0].price_project_thousand_toman,
                contextual[0].quantity,
            ),
            (218_100, 100),
        )
        redundant = parse_coin_group_offers(
            self.source("10 تا 585000 ف"),
            price_context={"QUARTER_BAHAR": (58_400, 58_600)},
        )[0]
        self.assertEqual(redundant.price_project_thousand_toman, 58_500)
        tail = parse_coin_group_offers(
            self.source("500 خرید 5 تا"),
            price_context={"IMAM": (214_300, 214_500)},
        )[0]
        self.assertEqual(tail.price_project_thousand_toman, 214_500)
        missing_hundreds = parse_coin_group_offers(
            self.source("10 تا 14/800 ف"),
            price_context={"IMAM": (214_700, 214_900)},
        )[0]
        self.assertEqual(missing_hundreds.price_project_thousand_toman, 214_800)
        missing_full_zero = parse_coin_group_offers(
            self.source("10 تا نقدی خ 21900000"),
            price_context={"IMAM": (218_900, 219_100)},
        )[0]
        self.assertEqual(missing_full_zero.price_project_thousand_toman, 219_000)

    def test_quantity_aliases_and_multiple_clauses_are_parsed(self) -> None:
        cases = {
            "یدونه نیم 110400 خ": (1, 110_400),
            "دونه نیم 110400 خ": (1, 110_400),
            "یکی نیم نقدی 110.400 خ": (1, 110_400),
            "امام 201 خ بیستا": (20, 201_000),
            "ا عدد 217 ف": (1, 217_000),
            "1 امام نقدی 86 203400 ف": (1, 203_400),
            "45 ف 55500 ربع 86": (45, 55_500),
            "203/50005 تا ن خ": (5, 203_500),
            "20 تا خرید202/50000": (20, 202_500),
        }
        for text, expected in cases.items():
            with self.subTest(text=text):
                item = parse_coin_group_offers(self.source(text))[0]
                self.assertEqual(
                    (item.quantity, item.price_project_thousand_toman),
                    expected,
                )

        # Two-sided buy+sell offers in one post must be ignored per Owner Rule R14.
        self.assertEqual(
            parse_coin_group_offers(self.source("امام 20 تا 211 خ 20 تا 212500 ف")),
            [],
        )
        # Same-side multi-offer remains valid.
        same_side_multi = parse_coin_group_offers(
            self.source("امام 20 تا 212 خ 10 تا 211500 خ")
        )
        self.assertEqual(
            [(item.side, item.quantity, item.price_project_thousand_toman) for item in same_side_multi],
            [("BUY", 20, 212_000), ("BUY", 10, 211_500)],
        )
        malformed = parse_coin_group_offers(
            self.source("9 تا 217.500 ف 3 تا امام 403 و 404 2.15.500 ف")
        )
        self.assertEqual(
            [item.price_project_thousand_toman for item in malformed],
            [217_500, 215_500],
        )
        conditional_quantity = parse_coin_group_offers(
            self.source("100 تا نیم خ یکجا نهایت 2 تا حساب 104500")
        )
        self.assertEqual(
            [
                (
                    item.commodity_code,
                    item.quantity,
                    item.price_project_thousand_toman,
                )
                for item in conditional_quantity
            ],
            [("HALF_BAHAR", 100, 104_500)],
        )

    def test_full_toman_and_redundant_zero_prices_and_low_date_shorthand(self) -> None:
        cases = {
            "۴ گرمی سالم ف ۲۷.۷۰۰.۰۰۰": ("ONE_GRAM", 4, "SELL", 27_700),
            "۴ گرمی سالم ف ۲۷۷۰۰۰۰۰": ("ONE_GRAM", 4, "SELL", 27_700),
            "۲ تا ف ۱۸۸.۷۵۰.۰۰۰": (None, 2, "SELL", 188_750),
            "10 تا ربع نقدی ف۵۱۵۰۰۰": ("QUARTER_BAHAR", 10, "SELL", 51_500),
            "۴ نیم خ ۹۴.۸۰۰.۰۰۰": ("HALF_BAHAR", 4, "BUY", 94_800),
            "۳۰ تا ربع ف۵۱۹۰۰۰": ("QUARTER_BAHAR", 30, "SELL", 51_900),
            "20 تا رب پایبن بالا 80 47 ف": ("QUARTER_LOW_DATE", 20, "SELL", 47_000),
            "۱۲ تا ربع بالا ۸۰ ف نقدی ۴۶۵۰۰": ("QUARTER_LOW_DATE", 12, "SELL", 46_500),
            "۶ نیم ف ۹۵.۵۰۰.۰۰۰": ("HALF_BAHAR", 6, "SELL", 95_500),
            "۴ نیم پ خ ۹۴.۸۰۰.۰۰۰": ("HALF_LOW_DATE", 4, "BUY", 94_800),
            "۴ رب پ ف ۴۷.۰۰۰.۰۰۰": ("QUARTER_LOW_DATE", 4, "SELL", 47_000),
        }
        for text, expected in cases.items():
            with self.subTest(text=text):
                parsed = parse_coin_group_offers(self.source(text))
                self.assertEqual(len(parsed), 1)
                self.assertEqual(
                    (
                        parsed[0].commodity_code,
                        parsed[0].quantity,
                        parsed[0].side,
                        parsed[0].price_project_thousand_toman,
                    ),
                    expected,
                )

        cash = parse_coin_group_offers(self.source("10 تا ربع نقدی ف۵۱۵۰۰۰"))[0]
        self.assertEqual(cash.settlement_term, "CASH")

    def test_single_offer_split_across_visual_lines_is_collapsed_as_fallback(self) -> None:
        parsed = parse_coin_group_offers(
            self.source("10 تا ربع نقدی\nف ۵۱.۹۰۰")
        )

        self.assertEqual(len(parsed), 1)
        self.assertEqual(
            (
                parsed[0].commodity_code,
                parsed[0].quantity,
                parsed[0].side,
                parsed[0].price_project_thousand_toman,
            ),
            ("QUARTER_BAHAR", 10, "SELL", 51_900),
        )

        separate_incomplete_offers = parse_coin_group_offers(
            self.source("10 تا امام\nخ 210\n20 تا نیم\nف 110")
        )
        self.assertEqual(separate_incomplete_offers, [])

    def test_explicit_low_price_family_accepts_duplicated_terminal_zero(self) -> None:
        parsed = parse_coin_group_offers(self.source("10 تا ربع ف ۵۱۹۰۰۰۰"))

        self.assertEqual(len(parsed), 1)
        self.assertEqual(
            (parsed[0].commodity_code, parsed[0].price_project_thousand_toman),
            ("QUARTER_BAHAR", 51_900),
        )

        unnamed = parse_coin_group_offers(self.source("10 تا 2144000 خ"))
        self.assertEqual(len(unnamed), 1)
        self.assertEqual(unnamed[0].price_project_thousand_toman, 214_400)

    def test_payment_timing_is_conditional(self) -> None:
        for text in (
            "امام ف 188900 / 5 تا حساب شب",
            "امام ف 188900 / 5 تا شب ح",
            "امام ف 188900 / 5 تا تا 9 شب",
        ):
            with self.subTest(text=text):
                parsed = parse_coin_group_offers(self.source(text))
                self.assertEqual(len(parsed), 1)
                self.assertTrue(parsed[0].is_conditional)

    def test_paper_variant_is_separate_from_physical_and_bad_text_is_ignored(self) -> None:
        parsed = parse_coin_group_offers(
            self.source("نیم بهار خرید 94,500 / 15 تا کاغذی معکوس فردایی")
        )

        self.assertEqual(len(parsed), 1)
        self.assertEqual((parsed[0].trade_form, parsed[0].settlement_term), ("PAPER_REVERSE", "TOMORROW"))
        self.assertEqual(parse_coin_group_offers(self.source("شروع معاملات امروز ساعت 10")), [])

    def test_owner_rules_calendar_ignores_low_date_and_truncated_imam(self) -> None:
        # R02 & R15: 4-level calendar (CASH / TODAY / TOMORROW / DAY_AFTER_TOMORROW)
        tuesday_utc = "2026-12-15T08:00:00Z"   # Tue in Tehran
        wednesday_utc = "2026-12-16T08:00:00Z" # Wed in Tehran
        sunday_utc = "2026-12-13T08:00:00Z"    # Sun in Tehran
        calendar_cases = [
            ("۱۰ تا ۲۵۵ ف شنبه", tuesday_utc, "DAY_AFTER_TOMORROW"),
            ("۳۰ تا ۲۵۳۳۰۰ خ پنجشنبه", wednesday_utc, "TOMORROW"),
            ("۱۰ تا ۲۵۴ ف شنبه", wednesday_utc, "TOMORROW"),
            ("۵ تا ۲۵۴ ف یکشنبه", wednesday_utc, "DAY_AFTER_TOMORROW"),
            ("۵ تا ۲۵۴ ف یکشنبه", sunday_utc, "TODAY"),
            ("۵ تا ۲۵۴ ف سه شنبه", sunday_utc, "DAY_AFTER_TOMORROW"),
            ("۵ تا ۲۵۴ ف پس فردا", sunday_utc, "DAY_AFTER_TOMORROW"),
        ]
        for text, ts, expected_term in calendar_cases:
            with self.subTest(text=text, ts=ts):
                parsed = parse_coin_group_offers(self.source(text, published_at_utc=ts, available_at_utc=ts))
                self.assertEqual(len(parsed), 1)
                self.assertEqual(parsed[0].settlement_term, expected_term)

        # R06/R09/R13/R14/R17: Owner ignore rules & low-date tokens
        for ignored_text in (
            "۱۰ تا ف ملت ۲۴۸ تک حساب",
            "۱۱ تا نیم ۱۳۰ تخت ف",
            "۴۰تانقدی ۲۴۴ف\n۴۰تا۲۴۶۲۰۰ خ\nباهم",
            "48تا ربع 403و4 ف 67 | یا تعویض با 3",
            "۸۶ میدم ۴۰۳ و ۴۰۴ میگیرم 10 تا ف",
            "۲۵۱/۱۰۰ دادم ۱۰ تا فردا",
            "۸۰ نیم فروشنده قیمت",
        ):
            with self.subTest(ignored_text=ignored_text):
                self.assertEqual(parse_coin_group_offers(self.source(ignored_text)), [])

        # R06/R07/R08/R11: Same-bank, half-hour guard against نیم ساعته, low-date, condition severity
        semi_hour = parse_coin_group_offers(self.source("۲۰تانقدی فقط ملت به ملت ۲۵۲ف فیش نیم ساعته"))
        self.assertEqual(len(semi_hour), 1)
        self.assertIsNone(semi_hour[0].commodity_code)
        self.assertEqual((semi_hour[0].is_conditional, semi_hour[0].condition_severity_score), (True, 85))

        quarter_low = parse_coin_group_offers(self.source("۲۰ تا ربع زیر ۶۲۵۰۰ ف"))
        self.assertEqual((quarter_low[0].commodity_code, quarter_low[0].price_project_thousand_toman), ("QUARTER_LOW_DATE", 62_500))

        paeen = parse_coin_group_offers(self.source("4تاپایین 246500ف پنجشنبه", published_at_utc=wednesday_utc, available_at_utc=wednesday_utc))
        self.assertEqual((paeen[0].commodity_code, paeen[0].settlement_term, paeen[0].is_conditional), ("BAHAR", "TOMORROW", False))

        # R18: Truncated 5-digit Imam restore (`53000` -> `253000`)
        restored = parse_coin_group_offers(
            self.source("۵۰ تا ف ن ۵۳۰۰۰"),
            price_context={"IMAM": (253_400, 253_500), "QUARTER_BAHAR": (70_800,)},
        )
        self.assertEqual(len(restored), 1)
        self.assertEqual(restored[0].price_project_thousand_toman, 253_000)


class CoinGroupObservationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tempdir = tempfile.TemporaryDirectory()
        self.connection = connect_market_store(Path(self.tempdir.name) / "market.sqlite3")
        initialize_market_store(self.connection)

    def tearDown(self) -> None:
        self.connection.close()
        self.tempdir.cleanup()

    def test_final_market_fact_has_no_text_or_private_message_identity(self) -> None:
        source = CoinGroupMessageInput(
            group_number=2,
            source_event_id="private-telegram-id-999",
            published_at_utc="2026-08-04T10:00:00Z",
            available_at_utc="2026-08-04T10:00:05Z",
            text="امام فروش 186,900 / 5 تا",
        )
        observations = coin_group_offer_observations(source)
        self.assertEqual(len(observations), 1)
        upsert_observation(self.connection, observations[0])
        self.connection.commit()

        row = self.connection.execute(
            """
            SELECT source_code, instrument, price_num, quality_state, attributes_json
            FROM market_observations
            """
        ).fetchone()
        columns = {
            item["name"] for item in self.connection.execute("PRAGMA table_info(market_observations)")
        }
        self.assertEqual(
            (row["source_code"], row["instrument"], row["price_num"], row["quality_state"]),
            ("GROUP_2", "COIN_IMAM", 186_900.0, "ELIGIBLE"),
        )
        self.assertNotIn("raw_text", columns)
        self.assertNotIn("message_id", columns)
        self.assertNotIn("private-telegram-id", row["attributes_json"])
        self.assertNotIn("امام", row["attributes_json"])
        attributes = json.loads(row["attributes_json"])
        self.assertEqual(
            attributes["field_evidence"]["settlement"],
            ["DEFAULT_TOMORROW_BOOK"],
        )
        self.assertEqual(
            attributes["field_evidence"]["instrument"],
            ["EXPLICIT_COMMODITY_TOKEN"],
        )

    def test_estimator_default_rejects_single_account_and_ambiguous_choices(self) -> None:
        # Estimator default allow_single_account=False MUST keep rejecting single-account/takht offers.
        single_res = parse_coin_group_offers(
            CoinGroupMessageInput(
                group_number=2,
                source_event_id="single-acct-1",
                published_at_utc="2026-12-28T09:00:00Z",
                available_at_utc="2026-12-28T09:00:05Z",
                text="10 تا امام تک حساب 252100 خ",
            )
        )
        self.assertEqual([o for o in single_res if o.quality_state == "ELIGIBLE"], [])

        # Bridge/parser mode allow_single_account=True accepts the same offer with severity 85.
        allowed_res = parse_coin_group_offers(
            CoinGroupMessageInput(
                group_number=2,
                source_event_id="single-acct-2",
                published_at_utc="2026-12-28T09:00:00Z",
                available_at_utc="2026-12-28T09:00:05Z",
                text="10 تا امام تک حساب شب حساب 252100 خ",
            ),
            allow_single_account=True,
        )
        eligible = [o for o in allowed_res if o.quality_state == "ELIGIBLE"]
        self.assertEqual(len(eligible), 1)
        self.assertEqual(eligible[0].price_project_thousand_toman, 252100)

        # Ambiguous quantity choices remain rejected in coin_groups (weekday alternatives are blocked by parser_api).
        res = parse_coin_group_offers(
            CoinGroupMessageInput(
                group_number=2,
                source_event_id="ambig-qty-1",
                published_at_utc="2026-12-28T09:00:00Z",
                available_at_utc="2026-12-28T09:00:05Z",
                text="5 یا 10 امام 252000 خ",
            ),
            allow_single_account=True,
        )
        self.assertEqual([o for o in res if o.quality_state == "ELIGIBLE"], [])

    def test_condition_regex_recoveries_without_stray_leftovers(self) -> None:
        from core.market_intelligence.coin_offer_conditions import extract_offer_conditions

        cases = [
            ("۱۰ تا تک حساب\nشب حساب ۲۵۲۱۰۰ خ", "10 تا 252100 خ", 85),
            ("۲۰ تا ۲۴۸۸۰۰ خ تک حساب تا ۱۰ شب", "20 تا 248800 خ", 85),
            ("۱۰تانقدی فیش نیم ساعته ۲۵۱خ", "10تانقدی 251خ", 85),
            ("١٢ تا ربع ٧٠ تخت خ", "12 تا ربع 70 خ", 85),
            ("۶ تا ۲۵۰ خ ، حساب.    ۵۰۰  تایم بانک", "6 تا 250 خ", 25),
            ("۲۰تاپنجشنبه با چک ملت ۲۴۹خ", "20تاپنجشنبه 249خ", 85),
        ]
        for raw, expected_core, expected_sev in cases:
            with self.subTest(raw=raw):
                axes = extract_offer_conditions(
                    raw,
                    event_time_utc="2026-12-28T09:00:00Z",
                    settlement_term="TOMORROW",
                    trade_form="PHYSICAL",
                )
                self.assertEqual(axes.offer_core_text, expected_core)
                self.assertEqual(axes.condition_severity_score, expected_sev)


if __name__ == "__main__":
    unittest.main()
