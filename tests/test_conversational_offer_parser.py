"""Unit tests for the unified conversational + standard offer parser and lotting rules."""

from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from core.market_intelligence.coin_offer_conditions import (
    extract_offer_conditions,
    score_offer_condition_severity,
)
from core.services.conversational_offer_parser import (
    classify_text_offer_ingress,
    parse_unified_offer_text,
)
from core.services.shieldtrade_bridge_client import (
    has_auto_floating_lots,
    is_bridged_offer,
)


CATALOG = {
    "امام": (1, "امام"),
    "بهار": (2, "بهار"),
    "نیم بهار": (3, "نیم بهار"),
    "ربع بهار": (4, "ربع بهار"),
    "نیم تاریخ پایین": (5, "نیم تاریخ پایین"),
    "ربع تاریخ پایین": (6, "ربع تاریخ پایین"),
    "یک گرمی": (7, "یک گرمی"),
}


async def fake_find_commodity(text: str, *, include_resolution: bool = True):
    for name in sorted(CATALOG, key=len, reverse=True):
        if name in text:
            cid, cname = CATALOG[name]
            return (cid, cname, "EXPLICIT") if include_resolution else (cid, cname)
    if include_resolution:
        return None, None, "OMITTED"
    return None, None


FAKE_SETTINGS = SimpleNamespace(
    offer_min_quantity=1,
    offer_max_quantity=200,
    lot_min_size=1,
    lot_max_count=3,
)

# Wednesday 2026-12-30 10:00 UTC (13:30 Tehran)
FIXED_NOW = datetime(2026, 12, 30, 10, 0, 0, tzinfo=timezone.utc)


class ConversationalOfferParserTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self._p = patch(
            "bot.utils.offer_parser.get_trading_settings",
            return_value=FAKE_SETTINGS,
        )
        self._p.start()

    def tearDown(self) -> None:
        self._p.stop()

    async def test_settlement_precedence_omitted_defaults_to_tomorrow(self) -> None:
        for sample in (
            "خ امام 10تا 255000",
            "15 تا ف 255200",
            "۶ تا خ ۲۵۴۸۰۰",
            "ف 10 بهار 248000",
        ):
            with self.subTest(sample=sample):
                out = await parse_unified_offer_text(
                    sample,
                    now_utc=FIXED_NOW,
                    find_commodity_fn=fake_find_commodity,
                )
                self.assertEqual(out.status, "COMPLETE")
                self.assertEqual(out.offer.settlement_type, "tomorrow")

    async def test_explicit_cash_tomorrow_day_after_and_weekdays(self) -> None:
        cases = (
            ("خ نقد امام 10تا 255000", "cash"),
            ("۵تانقدی ۲۵۴۵۰۰خ", "cash"),
            ("4تانقدی 255خ", "cash"),
            ("ف ۱۰ امروز ۲۵۵۰۰۰", "cash"),
            ("خ ن امام 5تا 255000", "cash"),
            ("ف ف ربع بهار 5تا 71500", "tomorrow"),
            ("خ پس امام 5تا 256000", "day_after_tomorrow"),
            ("ف پف نیم 5تا 131000", "day_after_tomorrow"),
            ("5 تا ربع ف پس فردا 70200", "day_after_tomorrow"),
            # Wednesday -> Saturday (R02: Fri closed) -> tomorrow
            ("10 تا ف 255000 شنبه", "tomorrow"),
            # Wednesday -> Sunday (R02) -> day_after_tomorrow
            ("10 تا خ 255000 یکشنبه", "day_after_tomorrow"),
        )
        for text, expected in cases:
            with self.subTest(text=text):
                out = await parse_unified_offer_text(
                    text,
                    now_utc=FIXED_NOW,
                    find_commodity_fn=fake_find_commodity,
                )
                self.assertEqual(out.status, "COMPLETE", msg=str(out))
                self.assertEqual(out.offer.settlement_type, expected)

    async def test_glued_conversational_and_half_thousand_prices(self) -> None:
        out1 = await parse_unified_offer_text(
            "۲۰تاف۲۵۵۱۰۰",
            now_utc=FIXED_NOW,
            find_commodity_fn=fake_find_commodity,
        )
        self.assertEqual(out1.status, "COMPLETE")
        self.assertEqual((out1.offer.trade_type, out1.offer.quantity, out1.offer.price), ("sell", 20, 255100))

        out2 = await parse_unified_offer_text(
            "10تابهار 248ف",
            now_utc=FIXED_NOW,
            find_commodity_fn=fake_find_commodity,
        )
        self.assertEqual(out2.status, "COMPLETE")
        self.assertEqual((out2.offer.trade_type, out2.offer.commodity_name, out2.offer.quantity, out2.offer.price), ("sell", "بهار", 10, 248000))

        out3 = await parse_unified_offer_text(
            "۲۵۵/۵۰۰خ ۲۰ تا ح درش",
            now_utc=FIXED_NOW,
            find_commodity_fn=fake_find_commodity,
        )
        self.assertEqual(out3.status, "COMPLETE")
        self.assertEqual((out3.offer.trade_type, out3.offer.quantity, out3.offer.price), ("buy", 20, 255500))
        self.assertTrue(out3.offer.is_conditional)
        self.assertGreaterEqual(out3.offer.condition_severity_score, 80)

        out4 = await parse_unified_offer_text(
            "10 تا امام خ 255 و نیم",
            now_utc=FIXED_NOW,
            find_commodity_fn=fake_find_commodity,
        )
        self.assertEqual(out4.status, "COMPLETE")
        self.assertEqual(out4.offer.price, 255500)

    async def test_lotting_rule_manual_vs_whole_only_vs_auto_floating(self) -> None:
        # 1) Manual lots -> respected, auto_floating_lots=False (instant trade!)
        manual = await parse_unified_offer_text(
            "خ امام 30تا 255000 10 10 10",
            now_utc=FIXED_NOW,
            find_commodity_fn=fake_find_commodity,
        )
        self.assertEqual(manual.status, "COMPLETE")
        self.assertFalse(manual.offer.is_wholesale)
        self.assertEqual(manual.offer.lot_sizes, [10, 10, 10])
        self.assertFalse(manual.offer.auto_floating_lots)

        # 2) Explicit whole-only -> wholesale, auto_floating_lots=False
        whole = await parse_unified_offer_text(
            "خ امام 30تا 255000 یکجا",
            now_utc=FIXED_NOW,
            find_commodity_fn=fake_find_commodity,
        )
        self.assertEqual(whole.status, "COMPLETE")
        self.assertTrue(whole.offer.is_wholesale)
        self.assertIsNone(whole.offer.lot_sizes)
        self.assertFalse(whole.offer.auto_floating_lots)

        # 3) Neither manual lots nor whole-only -> auto floating lots (20% floor)!
        auto = await parse_unified_offer_text(
            "خ امام 30تا 255000",
            now_utc=FIXED_NOW,
            find_commodity_fn=fake_find_commodity,
        )
        self.assertEqual(auto.status, "COMPLETE")
        self.assertFalse(auto.offer.is_wholesale)
        self.assertTrue(auto.offer.auto_floating_lots)
        self.assertEqual(sum(auto.offer.lot_sizes), 30)
        self.assertTrue(all(lot >= 6 for lot in auto.offer.lot_sizes))

        # 4) Native auto_floating_lots triggers has_auto_floating_lots() WITHOUT is_bridged_offer()!
        native_offer = SimpleNamespace(external_source=None, external_source_key=None, auto_floating_lots=True)
        manual_offer = SimpleNamespace(external_source=None, external_source_key=None, auto_floating_lots=False)
        self.assertTrue(has_auto_floating_lots(native_offer))
        self.assertFalse(is_bridged_offer(native_offer))
        self.assertFalse(has_auto_floating_lots(manual_offer))

    async def test_regressions_ta_pa_omitted_pack_decimals_weekdays_and_conflicts(self) -> None:
        # Extended catalog matching production aliases
        ext_catalog = [
            (1, "امام", ("امام", "امامی", "تمام")),
            (2, "بهار", ("بهار", "آزادی", "ت پ", "ت.پ", "تاریخ پایین")),
            (3, "ربع بهار", ("ربع بهار", "ربع", "ربع‌بهار")),
            (4, "نیم بهار", ("نیم بهار", "نیم", "نیم‌بهار")),
            (5, "ربع تاریخ پایین", ("ربع تاریخ پایین", "ربع ت.پ", "ربع پ", "ربع پایین")),
            (6, "نیم تاریخ پایین", ("نیم تاریخ پایین", "نیم ت.پ", "نیم پ", "نیم پایین")),
            (7, "یک گرمی", ("یک گرمی", "مرکزی", "یک گرمی مرکزی")),
        ]
        from bot.utils.offer_parser import _extract_residual_commodity_text, _match_commodity_name

        async def ext_find(text: str, *, include_resolution: bool = True):
            mapping = {alias: (cid, cname) for cid, cname, aliases in ext_catalog for alias in aliases}
            cid, cname = _match_commodity_name(text, mapping)
            if cid is not None:
                return (cid, cname, "EXPLICIT") if include_resolution else (cid, cname)
            res = "OMITTED" if not _extract_residual_commodity_text(text) else "UNRESOLVED"
            return (None, None, res) if include_resolution else (None, None)

        # `ت پ ف ف 30تا 75800` -> sell, tomorrow, بهار (id=2) — NOT day_after_tomorrow!
        r_tp = await parse_unified_offer_text("ت پ ف ف 30تا 75800", now_utc=FIXED_NOW, find_commodity_fn=ext_find)
        self.assertEqual(r_tp.status, "COMPLETE", msg=str(r_tp))
        self.assertEqual((r_tp.offer.trade_type, r_tp.offer.settlement_type, r_tp.offer.commodity_id), ("sell", "tomorrow", 2))

        # `تاریخ` must NOT be mangled into `تا ریخ`
        for txt, expected_cid in (
            ("خ ف ربع تاریخ پایین 30تا 75800", 5),
            ("خ ف نیم تاریخ پایین 30تا 75800", 6),
            ("خ ف تاریخ پایین 30تا 75800", 2),
        ):
            with self.subTest(txt=txt):
                out = await parse_unified_offer_text(txt, now_utc=FIXED_NOW, find_commodity_fn=ext_find)
                self.assertEqual(out.status, "COMPLETE", msg=str(out))
                self.assertEqual(out.offer.commodity_id, expected_cid)

        # Omitted commodity must stay `OMITTED`, never `UNRESOLVED`
        r_omit = await parse_unified_offer_text("خ ف 30تا 75800", now_utc=FIXED_NOW, find_commodity_fn=ext_find)
        self.assertEqual(r_omit.status, "COMPLETE")
        self.assertEqual(r_omit.offer.commodity_resolution, "OMITTED")

        # Catalog alias `مرکزی` must NOT leak into notes
        r_merk = await parse_unified_offer_text(
            "خ ف مرکزی ۳۰ عدد ۷۵۸۰۰ ۱۵ ۱۵: تحویل هماهنگ شود",
            now_utc=FIXED_NOW,
            find_commodity_fn=ext_find,
        )
        self.assertEqual(r_merk.status, "COMPLETE", msg=str(r_merk))
        self.assertEqual(r_merk.offer.commodity_id, 7)
        self.assertEqual(r_merk.offer.notes, "تحویل هماهنگ شود")

        # Genuine pack offer: clean metadata, extra numeric parts rejected
        r_pack = await parse_unified_offer_text("خ ف پک 100600", now_utc=FIXED_NOW, find_commodity_fn=ext_find)
        self.assertEqual(r_pack.status, "COMPLETE", msg=str(r_pack))
        self.assertTrue(r_pack.offer.pack_hint)
        self.assertFalse(r_pack.offer.is_conditional)
        self.assertEqual(r_pack.offer.condition_severity_score, 0)
        self.assertIsNone(r_pack.offer.notes)
        for bad_pack in ("خ پک 100تا 100600 50 50", "خ پک 100600 100"):
            with self.subTest(bad_pack=bad_pack):
                r_bad = await parse_unified_offer_text(bad_pack, now_utc=FIXED_NOW, find_commodity_fn=ext_find)
                self.assertEqual(r_bad.status, "ERROR")
                self.assertEqual(r_bad.error, "آفر پک فقط یکجا و با تعداد ۱۰۰ ثبت می‌شود.")

        # Glued full-word prefix + conflicting settlement rejection
        r_glued = await parse_unified_offer_text("خریدفردا امام 30تا 75800", now_utc=FIXED_NOW, find_commodity_fn=ext_find)
        self.assertEqual(r_glued.status, "COMPLETE", msg=str(r_glued))
        self.assertEqual((r_glued.offer.trade_type, r_glued.offer.settlement_type), ("buy", "tomorrow"))
        for bad_sett in ("امام خ ن فردا 30تا 75800", "خ ن ف امام 30تا 75800", "فروش نقد فردا امام 30تا 75800"):
            with self.subTest(bad_sett=bad_sett):
                r_c = await parse_unified_offer_text(bad_sett, now_utc=FIXED_NOW, find_commodity_fn=ext_find)
                self.assertEqual(r_c.status, "ERROR")

        # Persian decimal separator `٫`, weekday digit `۵شنبه`, and `به شرط بانکی پک`
        r_dec = await parse_unified_offer_text("۵ تا ۲۵۵٫۷ خ", now_utc=FIXED_NOW, find_commodity_fn=ext_find)
        self.assertEqual(r_dec.status, "COMPLETE", msg=str(r_dec))
        self.assertEqual((r_dec.offer.trade_type, r_dec.offer.quantity, r_dec.offer.price), ("buy", 5, 255700))

        # Wednesday 2026-12-30 -> Thursday (۵شنبه) = tomorrow
        r_wd = await parse_unified_offer_text("۶تا ۲۵۳۵۰۰ف ۵شنبه", now_utc=FIXED_NOW, find_commodity_fn=ext_find)
        self.assertEqual(r_wd.status, "COMPLETE", msg=str(r_wd))
        self.assertEqual((r_wd.offer.trade_type, r_wd.offer.quantity, r_wd.offer.price, r_wd.offer.settlement_type), ("sell", 6, 253500, "tomorrow"))

        r_cond_pack = await parse_unified_offer_text(
            "۱۰ تا نیم ۴۰۴ به شرط بانکی پک ف ۱۲۵۰۰۰",
            now_utc=FIXED_NOW,
            find_commodity_fn=ext_find,
        )
        self.assertEqual(r_cond_pack.status, "COMPLETE", msg=str(r_cond_pack))
        self.assertEqual(r_cond_pack.offer.quantity, 10)
        self.assertFalse(r_cond_pack.offer.pack_hint)
        self.assertTrue(r_cond_pack.offer.is_conditional)

    async def test_progressive_slot_filling_missing_quantity_price_and_cancel(self) -> None:
        # Missing quantity
        inc_qty = await parse_unified_offer_text(
            "ف امام 255000",
            now_utc=FIXED_NOW,
            find_commodity_fn=fake_find_commodity,
        )
        self.assertEqual(inc_qty.status, "INCOMPLETE")
        self.assertEqual(inc_qty.missing_field, "quantity")
        self.assertIn("امام", inc_qty.prompt)
        done_qty = await parse_unified_offer_text(
            "10 یکجا",
            partial_draft=inc_qty.partial_draft,
            now_utc=FIXED_NOW,
            find_commodity_fn=fake_find_commodity,
        )
        self.assertEqual(done_qty.status, "COMPLETE")
        self.assertEqual((done_qty.offer.quantity, done_qty.offer.is_wholesale), (10, True))

        # Missing price
        inc_price = await parse_unified_offer_text(
            "خ 5 تا ربع",
            now_utc=FIXED_NOW,
            find_commodity_fn=fake_find_commodity,
        )
        self.assertEqual(inc_price.status, "INCOMPLETE")
        self.assertEqual(inc_price.missing_field, "price")
        done_price = await parse_unified_offer_text(
            "71/5",
            partial_draft=inc_price.partial_draft,
            now_utc=FIXED_NOW,
            find_commodity_fn=fake_find_commodity,
        )
        self.assertEqual(done_price.status, "COMPLETE")
        self.assertEqual(done_price.offer.price, 71500)

        # Cancel mid-flow
        cancelled = await parse_unified_offer_text(
            "لغو",
            partial_draft=inc_qty.partial_draft,
            now_utc=FIXED_NOW,
            find_commodity_fn=fake_find_commodity,
        )
        self.assertEqual(cancelled.status, "NOT_OFFER")

        # Multi-offer rejected cleanly
        multi = await parse_unified_offer_text(
            "10 تا امام ف 255000\n5 تا نیم خ 130000",
            now_utc=FIXED_NOW,
            find_commodity_fn=fake_find_commodity,
        )
        self.assertEqual(multi.status, "ERROR")

    async def test_strengthened_conditions(self) -> None:
        for sample, min_score in (
            ("10 تا ف 255000 کیشیک", 45),
            ("10 تا خ 255000 ح درش", 80),
            ("10 تا خ 255000 توحساب", 80),
            ("10 تا ف 255000 اول وقت", 80),
            ("10 تا خ 255000 فیش الان", 80),
            ("10 تا ف 255000 تک ح", 85),
            ("10 تا ف 255000 آخر وقت", 25),
        ):
            with self.subTest(sample=sample):
                is_c, score, _ = score_offer_condition_severity(sample)
                self.assertTrue(is_c)
                self.assertGreaterEqual(score, min_score)
        axes = extract_offer_conditions(
            "10 تا ف 255000 بانکی جنس آماده",
            event_time_utc=FIXED_NOW,
            settlement_term="TOMORROW",
            trade_form="PHYSICAL",
        )
        self.assertIn("ITEM_QUALITY_PACKAGING", axes.condition_families)
        self.assertIn("DELIVERY_HANDOFF", axes.condition_families)

    def test_anti_noise_ingress_prefilter_rejects_chat_and_noise(self) -> None:
        noise = (
            "",
            "سلام وقت بخیر",
            "امروز فروش دارید؟",
            "خ",
            "ف",
            "امام",
            "https://t.me/example",
            "@trader_name 10 تا 255000 خ",
            "09121234567",
            "6037991234567890",
            "255000 مع شد",
            "10 تا برکت",
            "آبشده فردایی 110200000 خ",
            "5 مثقال فروش",
            "نشد",
            "لغو",
        )
        for text in noise:
            with self.subTest(noise=text):
                self.assertFalse(classify_text_offer_ingress(text).is_candidate)


if __name__ == "__main__":
    unittest.main()
