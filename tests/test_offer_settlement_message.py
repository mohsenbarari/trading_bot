import unittest

from core.enums import SettlementType
from core.offer_settlement import (
    offer_draft_prefix,
    offer_settlement_label,
    settlement_type_to_market_term,
    settlement_type_value,
    trade_settlement_emoji,
    trade_settlement_label,
    trade_settlement_message_line,
)


class TradeSettlementMessageTests(unittest.TestCase):
    def test_cash_trade_uses_sun_marker(self):
        self.assertEqual(trade_settlement_emoji(SettlementType.CASH), "☀️")
        self.assertEqual(trade_settlement_message_line("cash"), "☀️ تسویه: نقد حاضر")
        self.assertEqual(trade_settlement_label(SettlementType.CASH), "نقد حاضر")
        self.assertEqual(offer_settlement_label("cash"), "نقد حاضر ☀️")

    def test_tomorrow_trade_uses_calendar_marker(self):
        self.assertEqual(trade_settlement_emoji(SettlementType.TOMORROW), "📆")
        self.assertEqual(trade_settlement_message_line("tomorrow"), "📆 تسویه: فردایی")
        self.assertEqual(trade_settlement_label("tomorrow"), "فردایی")
        self.assertEqual(offer_settlement_label(SettlementType.TOMORROW), "فردا 📆")

    def test_day_after_tomorrow_trade_uses_warning_marker(self):
        self.assertEqual(
            trade_settlement_emoji(SettlementType.DAY_AFTER_TOMORROW), "⚠️"
        )
        self.assertEqual(
            trade_settlement_message_line("day_after_tomorrow"),
            "⚠️ تسویه: پس‌فردایی",
        )
        self.assertEqual(
            trade_settlement_label(SettlementType.DAY_AFTER_TOMORROW), "پس‌فردایی"
        )
        self.assertEqual(
            offer_settlement_label("day_after_tomorrow"), "پس‌فردا ⚠️"
        )

    def test_settlement_type_value_recognizes_all_three_values(self):
        for value, expected in (
            (SettlementType.CASH, "cash"),
            (SettlementType.TOMORROW, "tomorrow"),
            (SettlementType.DAY_AFTER_TOMORROW, "day_after_tomorrow"),
            ("CASH", "cash"),
            (" Tomorrow ", "tomorrow"),
            ("DAY_AFTER_TOMORROW", "day_after_tomorrow"),
        ):
            with self.subTest(value=value):
                self.assertEqual(settlement_type_value(value), expected)
        self.assertEqual(settlement_type_value("unsupported"), "cash")

    def test_settlement_type_to_market_term_maps_all_three_values(self):
        for value, expected in (
            (SettlementType.CASH, "CASH"),
            (SettlementType.TOMORROW, "TOMORROW"),
            (SettlementType.DAY_AFTER_TOMORROW, "DAY_AFTER_TOMORROW"),
            ("cash", "CASH"),
            ("tomorrow", "TOMORROW"),
            (" DAY_AFTER_TOMORROW ", "DAY_AFTER_TOMORROW"),
        ):
            with self.subTest(value=value):
                self.assertEqual(settlement_type_to_market_term(value), expected)
        self.assertEqual(settlement_type_to_market_term("unsupported"), "CASH")

    def test_offer_draft_prefix_covers_all_settlements_and_sides(self):
        for offer_type, cash, tomorrow, day_after_tomorrow in (
            ("buy", "خ نقد", "خ ف", "خ پس"),
            ("sell", "ف نقد", "ف ف", "ف پس"),
        ):
            with self.subTest(offer_type=offer_type):
                self.assertEqual(offer_draft_prefix(offer_type, "cash"), cash)
                self.assertEqual(offer_draft_prefix(offer_type, "tomorrow"), tomorrow)
                self.assertEqual(
                    offer_draft_prefix(offer_type, SettlementType.DAY_AFTER_TOMORROW),
                    day_after_tomorrow,
                )


if __name__ == "__main__":
    unittest.main()
