"""Stage 1 tests: schedule/calendar, 1-minute pricing, feed and zero-commission."""

from __future__ import annotations

import asyncio
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import stat
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from api.routers import storefront as storefront_router
from core import broker_order_expiry
from core.market_intelligence import storefront_estimator_feed as feed
from core.market_intelligence.market_store import initialize_market_store
from core.market_intelligence.v33_brain.clock_calendar import (
    TEHRAN_TZ,
    gregorian_to_jalali,
)
from core.services import broker_storefront_customer_ops as ops
from core.services import broker_storefront_ops as storefront_ops
from core.services import broker_storefront_pricing as pricing
from core.services import broker_storefront_pwa as pwa
from core.services import broker_storefront_schedule as schedule
from core.services.broker_storefront_service import (
    BrokerCustomerValidationError,
    BrokerStorefrontError,
    MAX_COMMISSION_TOMAN,
    StorefrontPricingError,
    calculate_storefront_quote_price_toman,
    normalize_commission_toman_value,
    normalize_commodity_commissions_toman,
)
from models.broker_storefront import StorefrontPricingMode, StorefrontSpreadType


_MISSING = object()
NOW_UTC = datetime(2026, 12, 17, 12, 0, tzinfo=timezone.utc)
TEHRAN_NOON = datetime(2026, 12, 17, 12, 0, tzinfo=TEHRAN_TZ)


class FakeScalarResult:
    def __init__(self, values):
        self._values = list(values or [])

    def all(self):
        return list(self._values)

    def unique(self):
        return self

    def first(self):
        return self._values[0] if self._values else None


class FakeExecuteResult:
    def __init__(self, values=None, scalar_one_value=_MISSING, rows=None):
        self._values = list(values or [])
        self._scalar_one_value = scalar_one_value
        self._rows = list(rows or [])

    def scalars(self):
        return FakeScalarResult(self._values)

    def scalar_one_or_none(self):
        return None if self._scalar_one_value is _MISSING else self._scalar_one_value

    def scalar_one(self):
        if self._scalar_one_value is _MISSING:
            raise AssertionError("scalar_one requested without a configured value")
        return self._scalar_one_value

    def all(self):
        return list(self._rows)


class FakeAsyncDB:
    def __init__(self, execute_results=None, get_result=None):
        self.execute_results = list(execute_results or [])
        self.get_result = get_result
        self.executed_statements = []
        self.added = []
        self.deleted = []
        self.flush_count = 0
        self.commit_count = 0
        self.rollback_count = 0
        self._next_id = 900

    async def execute(self, stmt):
        self.executed_statements.append(stmt)
        if not self.execute_results:
            raise AssertionError("Unexpected execute() call")
        return self.execute_results.pop(0)

    async def get(self, model, pk):
        return self.get_result

    def add(self, obj):
        self.added.append(obj)
        if getattr(obj, "id", None) is None:
            self._next_id += 1
            obj.id = self._next_id

    async def delete(self, obj):
        self.deleted.append(obj)

    async def flush(self):
        self.flush_count += 1

    async def commit(self):
        self.commit_count += 1

    async def rollback(self):
        self.rollback_count += 1


def _run(coro):
    return asyncio.run(coro)


def make_storefront(**overrides):
    data = {
        "id": 5,
        "owner_user_id": 10,
        "subdomain": "ali-gold",
        "brand_name": "طلای علی",
        "primary_color": "#8C5A00",
        "logo_file_path": None,
        "icon_192_file_path": None,
        "icon_512_file_path": None,
        "contact_phone": None,
        "contact_address": None,
        "welcome_note": None,
        "is_active": True,
        "is_trading_open": True,
        "order_approval_mode": "manual_approval",
        "order_timeout_seconds": 60,
        "default_commission_rate": Decimal("0.00"),
        "version_id": 3,
    }
    data.update(overrides)
    return SimpleNamespace(**data)


def make_customer(**overrides):
    data = {
        "id": 7,
        "storefront_id": 5,
        "full_name": "مشتری هفت",
        "mobile_number": "09120000007",
        "normalized_mobile_number": "09120000007",
        "commission_rate": None,
        "min_trade_quantity": None,
        "max_trade_quantity": None,
        "max_daily_trades": None,
        "is_active": True,
        "trading_restricted_until": None,
        "notes": None,
        "deleted_at": None,
        "last_login_at": None,
        "created_at": datetime(2026, 1, 1, tzinfo=timezone.utc),
    }
    data.update(overrides)
    return SimpleNamespace(**data)


def make_cfg(**overrides):
    data = {
        "id": 11,
        "storefront_id": 5,
        "commodity_id": 9,
        "display_name": None,
        "display_order": 0,
        "is_enabled": True,
        "pricing_mode": StorefrontPricingMode.AUTO_MARKET,
        "spread_type": StorefrontSpreadType.FIXED_TOMAN,
        "buy_spread_value": Decimal("0.00"),
        "sell_spread_value": Decimal("0.00"),
        "manual_buy_price_toman": None,
        "manual_sell_price_toman": None,
        "min_quantity": None,
        "max_quantity": None,
        "commodity": SimpleNamespace(id=9, name="امام"),
    }
    data.update(overrides)
    return SimpleNamespace(**data)


def _date_for_weekday(target_weekday: int, start: date = date(2026, 12, 1)) -> date:
    candidate = start
    while candidate.weekday() != target_weekday:
        candidate += timedelta(days=1)
    return candidate


def _tehran_at(day: date, hour: int, minute: int = 0) -> datetime:
    return datetime.combine(day, time(hour=hour, minute=minute), tzinfo=TEHRAN_TZ)


def _assert_no_keys_recursive(test_case, value, forbidden):
    if isinstance(value, dict):
        for key, item in value.items():
            test_case.assertNotIn(str(key).lower(), forbidden)
            _assert_no_keys_recursive(test_case, item, forbidden)
    elif isinstance(value, list):
        for item in value:
            _assert_no_keys_recursive(test_case, item, forbidden)



class ScheduleEvaluationTests(unittest.TestCase):
    def test_manual_open_close_and_inactive_precedence(self):
        storefront = make_storefront(is_trading_open=False)
        status = schedule.evaluate_storefront_trading_status(storefront, now=TEHRAN_NOON)
        self.assertFalse(status["is_open"])
        self.assertEqual(status["reason_code"], "manual_closed")
        self.assertEqual(status["reason_label_fa"], "معاملات به صورت دستی بسته شده است.")

        inactive = make_storefront(is_active=False)
        status = schedule.evaluate_storefront_trading_status(inactive, now=TEHRAN_NOON)
        self.assertFalse(status["is_open"])
        self.assertEqual(status["reason_code"], "storefront_inactive")

        open_storefront = make_storefront(is_trading_open=True)
        status = schedule.evaluate_storefront_trading_status(
            open_storefront, now=TEHRAN_NOON
        )
        self.assertTrue(status["is_open"])
        self.assertIsNone(status["reason_code"])
        self.assertEqual(status["reason_label_fa"], "معاملات باز است.")

    def test_schedule_trading_days_and_hours_boundaries(self):
        monday = _date_for_weekday(0)
        tuesday = monday + timedelta(days=1)
        storefront = make_storefront(
            trading_schedule_enabled=True,
            trading_days="mon",
            trading_open_time="10:00",
            trading_close_time="20:00",
        )
        self.assertTrue(
            schedule.evaluate_storefront_trading_status(
                storefront, now=_tehran_at(monday, 12)
            )["is_open"]
        )
        wrong_day = schedule.evaluate_storefront_trading_status(
            storefront, now=_tehran_at(tuesday, 12)
        )
        self.assertFalse(wrong_day["is_open"])
        self.assertEqual(wrong_day["reason_code"], "outside_trading_days")
        self.assertIn("روزهای مجاز", wrong_day["reason_label_fa"])

        self.assertFalse(
            schedule.evaluate_storefront_trading_status(
                storefront, now=_tehran_at(monday, 9, 59)
            )["is_open"]
        )
        self.assertTrue(
            schedule.evaluate_storefront_trading_status(
                storefront, now=_tehran_at(monday, 10, 0)
            )["is_open"]
        )
        self.assertTrue(
            schedule.evaluate_storefront_trading_status(
                storefront, now=_tehran_at(monday, 19, 59)
            )["is_open"]
        )
        at_close = schedule.evaluate_storefront_trading_status(
            storefront, now=_tehran_at(monday, 20, 0)
        )
        self.assertFalse(at_close["is_open"])
        self.assertEqual(at_close["reason_code"], "outside_trading_hours")
        self.assertIn("10:00", at_close["reason_label_fa"])

    def test_validators(self):
        self.assertEqual(
            schedule.normalize_trading_days("thu, sat, sat, mon"),
            "sat,mon,thu",
        )
        self.assertEqual(
            schedule.normalize_trading_days(["fri", "sat"]), "sat,fri"
        )
        with self.assertRaises(BrokerStorefrontError) as ctx:
            schedule.normalize_trading_days("sat,holiday")
        self.assertEqual(ctx.exception.code, "invalid_trading_days")
        with self.assertRaises(BrokerStorefrontError):
            schedule.normalize_trading_days("")

        self.assertEqual(
            schedule.normalize_hhmm_time("۹:۰۵", field_label="ساعت"),
            "09:05",
        )
        self.assertIsNone(
            schedule.normalize_hhmm_time(None, field_label="ساعت", allow_none=True)
        )
        for bad in ("24:00", "10:60", "10", "ab:cd"):
            with self.subTest(bad=bad), self.assertRaises(BrokerStorefrontError):
                schedule.normalize_hhmm_time(bad, field_label="ساعت")

        schedule.validate_trading_hours("10:00", "20:00", schedule_enabled=True)
        schedule.validate_trading_hours("20:00", "10:00", schedule_enabled=False)
        for open_time, close_time in (("20:00", "10:00"), (None, "10:00")):
            with self.subTest(open_time=open_time), self.assertRaises(
                BrokerStorefrontError
            ) as ctx:
                schedule.validate_trading_hours(
                    open_time, close_time, schedule_enabled=True
                )
            self.assertEqual(ctx.exception.code, "invalid_trading_hours")

        self.assertEqual(
            schedule.normalize_persian_weekday_override(
                " پنج‌شنبه ", field_label="روز"
            ),
            "پنج‌شنبه",
        )
        with self.assertRaises(BrokerStorefrontError):
            schedule.normalize_persian_weekday_override("Monday", field_label="روز")

        self.assertEqual(
            schedule.normalize_jalali_date_override(
                "۱۴۰۵-۱۰-۰۱", field_label="تاریخ"
            ),
            "1405/10/01",
        )
        for bad in ("1200/01/01", "1405/13/01", "1405/01/32", "<b>"):
            with self.subTest(bad=bad), self.assertRaises(BrokerStorefrontError):
                schedule.normalize_jalali_date_override(bad, field_label="تاریخ")



def _jalali_str(value: date) -> str:
    jy, jm, jd = gregorian_to_jalali(value.year, value.month, value.day)
    return f"{jy:04d}/{jm:02d}/{jd:02d}"


class CalendarAndCashCutoffTests(unittest.TestCase):
    def test_next_trading_day_skips_only_friday(self):
        thursday = _date_for_weekday(3)
        friday = _date_for_weekday(4)
        self.assertEqual(
            schedule.next_iran_trading_day(thursday), thursday + timedelta(days=2)
        )
        self.assertEqual(
            schedule.next_iran_trading_day(friday), friday + timedelta(days=1)
        )

    def test_calendar_regular_thursday_and_friday(self):
        monday = _date_for_weekday(0)
        storefront = make_storefront()
        calendar = schedule.build_settlement_calendar(
            storefront, now=_tehran_at(monday, 12)
        )
        tuesday = monday + timedelta(days=1)
        wednesday = monday + timedelta(days=2)
        self.assertEqual(calendar["effective_tomorrow"]["weekday"], "سه‌شنبه")
        self.assertEqual(
            calendar["effective_tomorrow"]["jalali_date"], _jalali_str(tuesday)
        )
        self.assertEqual(calendar["effective_day_after"]["weekday"], "چهارشنبه")
        self.assertEqual(
            calendar["effective_day_after"]["jalali_date"], _jalali_str(wednesday)
        )
        self.assertEqual(
            calendar["effective_tomorrow"]["label"],
            f"فردا — سه‌شنبه {_jalali_str(tuesday)}",
        )

        thursday = _date_for_weekday(3)
        thursday_calendar = schedule.build_settlement_calendar(
            storefront, now=_tehran_at(thursday, 12)
        )
        self.assertEqual(thursday_calendar["effective_tomorrow"]["weekday"], "شنبه")
        self.assertEqual(
            thursday_calendar["effective_tomorrow"]["jalali_date"],
            _jalali_str(thursday + timedelta(days=2)),
        )
        self.assertEqual(thursday_calendar["effective_day_after"]["weekday"], "یکشنبه")

        friday = _date_for_weekday(4)
        friday_calendar = schedule.build_settlement_calendar(
            storefront, now=_tehran_at(friday, 12)
        )
        self.assertEqual(friday_calendar["effective_tomorrow"]["weekday"], "شنبه")
        self.assertEqual(friday_calendar["effective_day_after"]["weekday"], "یکشنبه")

    def test_calendar_overrides_and_messages(self):
        storefront = make_storefront(
            market_header_message="سربرگ پیش‌فرض",
            entry_notice_message="اطلاعیه پیش‌فرض",
            tomorrow_weekday_override="جمعه",
            tomorrow_date_override="1405/10/02",
            day_after_weekday_override="شنبه",
            day_after_date_override="1405/10/03",
        )
        calendar = schedule.build_settlement_calendar(storefront, now=TEHRAN_NOON)
        self.assertEqual(calendar["effective_tomorrow"]["weekday"], "جمعه")
        self.assertEqual(calendar["effective_tomorrow"]["jalali_date"], "1405/10/02")
        self.assertEqual(
            calendar["effective_tomorrow"]["label"], "فردا — جمعه 1405/10/02"
        )
        self.assertEqual(
            calendar["effective_day_after"]["label"], "پس‌فردا — شنبه 1405/10/03"
        )

        default_messages = schedule.resolve_customer_messages(
            storefront, customer=None, now=TEHRAN_NOON
        )
        self.assertEqual(default_messages["market_header_message"], "سربرگ پیش‌فرض")
        self.assertEqual(default_messages["entry_notice"]["message"], "اطلاعیه پیش‌فرض")
        self.assertEqual(len(default_messages["entry_notice"]["notice_version_hash"]), 16)

        customer = make_customer(
            custom_market_header_message="سربرگ مشتری",
            custom_entry_notice_message="اطلاعیه مشتری",
        )
        custom_messages = schedule.resolve_customer_messages(
            storefront, customer=customer, now=TEHRAN_NOON
        )
        self.assertEqual(custom_messages["market_header_message"], "سربرگ مشتری")
        self.assertEqual(custom_messages["entry_notice"]["message"], "اطلاعیه مشتری")
        self.assertNotEqual(
            custom_messages["entry_notice"]["notice_version_hash"],
            default_messages["entry_notice"]["notice_version_hash"],
        )

    def test_cash_cutoff_visibility_and_board_rows(self):
        storefront = make_storefront(cash_cutoff_time="15:00")
        before = datetime(2026, 12, 17, 14, 59, tzinfo=TEHRAN_TZ)
        at_cutoff = datetime(2026, 12, 17, 15, 0, tzinfo=TEHRAN_TZ)
        after = datetime(2026, 12, 17, 15, 30, tzinfo=TEHRAN_TZ)
        self.assertTrue(schedule.is_cash_settlement_visible(storefront, now=before))
        self.assertFalse(schedule.is_cash_settlement_visible(storefront, now=at_cutoff))
        self.assertFalse(schedule.is_cash_settlement_visible(storefront, now=after))
        self.assertTrue(
            schedule.is_cash_settlement_visible(make_storefront(), now=after)
        )

        cfg = make_cfg(
            pricing_mode=StorefrontPricingMode.MANUAL,
            manual_buy_price_toman=10_000_000,
            manual_sell_price_toman=9_000_000,
        )
        before_board = _run(
            ops.build_storefront_price_board(
                FakeAsyncDB([FakeExecuteResult(values=[cfg]), FakeExecuteResult(rows=[])]),
                storefront=storefront,
                now=before,
            )
        )
        self.assertTrue(before_board["settlement_calendar"]["cash_visible"])
        self.assertEqual(
            [row["settlement_type"] for row in before_board["items"][0]["rows"]],
            ["cash", "tomorrow", "day_after"],
        )
        self.assertEqual(before_board["items"][0]["rows"][0]["label"], "نقد")

        after_board = _run(
            ops.build_storefront_price_board(
                FakeAsyncDB([FakeExecuteResult(values=[cfg]), FakeExecuteResult(rows=[])]),
                storefront=storefront,
                now=after,
            )
        )
        self.assertFalse(after_board["settlement_calendar"]["cash_visible"])
        self.assertFalse(after_board["entry_notice"]["cash_visible"])
        row_keys = [row["settlement_type"] for row in after_board["items"][0]["rows"]]
        self.assertEqual(row_keys, ["tomorrow", "day_after"])
        self.assertNotIn("cash", row_keys)
        self.assertEqual(after_board["items"][0]["buy_price_toman"], 10_000_000)
        self.assertEqual(after_board["refresh_interval_seconds"], 60)

    def test_cash_order_rejected_after_cutoff_and_settlement_snapshot(self):
        storefront = make_storefront(cash_cutoff_time="15:00")
        after = datetime(2026, 12, 17, 15, 30, tzinfo=TEHRAN_TZ)
        cfg = make_cfg(
            pricing_mode=StorefrontPricingMode.MANUAL,
            manual_buy_price_toman=10_000_000,
            manual_sell_price_toman=9_000_000,
        )
        with self.assertRaises(BrokerStorefrontError) as ctx:
            _run(
                ops.place_customer_order(
                    FakeAsyncDB([]),
                    storefront=storefront,
                    customer=make_customer(),
                    commodity_id=9,
                    side="buy",
                    quantity="1.000",
                    settlement_type="cash",
                    now=after,
                )
            )
        self.assertEqual(ctx.exception.status_code, 409)
        self.assertEqual(ctx.exception.code, "cash_settlement_closed")

        with self.assertRaises(BrokerStorefrontError) as invalid_ctx:
            _run(
                ops.place_customer_order(
                    FakeAsyncDB([]),
                    storefront=storefront,
                    customer=make_customer(),
                    commodity_id=9,
                    side="buy",
                    quantity="1.000",
                    settlement_type="spot",
                    now=after,
                )
            )
        self.assertEqual(invalid_ctx.exception.status_code, 400)
        self.assertEqual(invalid_ctx.exception.code, "invalid_settlement_type")

        order, created = _run(
            ops.place_customer_order(
                FakeAsyncDB(
                    [
                        FakeExecuteResult(scalar_one_value=make_customer()),
                        FakeExecuteResult(scalar_one_value=cfg),
                    ]
                ),
                storefront=storefront,
                customer=make_customer(),
                commodity_id=9,
                side="buy",
                quantity="1.000",
                settlement_type="tomorrow",
                now=after,
            )
        )
        self.assertTrue(created)
        self.assertEqual(order.settlement_type, "tomorrow")
        self.assertTrue(order.settlement_label_snapshot.startswith("فردا — "))



def _signal(price, age=10.0, same_day=True):
    return {
        "price_toman": price,
        "age_seconds": age,
        "same_tehran_day": same_day,
    }


def _estimator(
    lower=9_400_000,
    upper=9_900_000,
    underlying_age=20.0,
    anchor_age=60.0,
    status="ESTIMATED",
):
    return {
        "status": status,
        "estimated_toman": (lower + upper) // 2,
        "lower_toman": lower,
        "upper_toman": upper,
        "anchor_age_seconds": anchor_age,
        "underlying_age_seconds": underlying_age,
        "confidence": "HIGH",
        "method": "TEST",
    }


def _quote(**overrides):
    params = {
        "commodity_code": "IMAM",
        "buy_offer": None,
        "sell_offer": None,
        "latest_trade": None,
        "estimator_point": None,
        "now_utc": NOW_UTC,
    }
    params.update(overrides)
    return pricing.compute_market_maker_base_quote(**params)


class PricingEngineTests(unittest.TestCase):
    def test_full_signal_and_crossed_offer_handling(self):
        result = _quote(
            buy_offer=_signal(9_500_000),
            sell_offer=_signal(9_600_000),
            latest_trade=_signal(9_560_000, age=5),
        )
        self.assertEqual(result["regime"], "full_signal")
        self.assertEqual(result["source"], "market_offers")
        self.assertGreater(result["buy_base_toman"], result["sell_base_toman"])
        self.assertLessEqual(result["buy_base_toman"], 9_600_000)
        self.assertGreaterEqual(result["sell_base_toman"], 9_500_000)

        crossed = _quote(
            buy_offer=_signal(9_700_000),
            sell_offer=_signal(9_500_000),
            latest_trade=_signal(9_600_000),
        )
        self.assertNotEqual(crossed["regime"], "unavailable")
        self.assertGreaterEqual(crossed["buy_base_toman"], crossed["sell_base_toman"])

        locked_book = _quote(
            buy_offer=_signal(10_000_000),
            sell_offer=_signal(10_000_000),
            latest_trade=_signal(10_000_000),
        )
        self.assertEqual(locked_book["regime"], "full_signal")
        self.assertGreater(locked_book["buy_base_toman"], locked_book["sell_base_toman"])

    def test_offers_no_trade_is_strictly_wider_than_full_signal(self):
        full = _quote(
            buy_offer=_signal(9_500_000),
            sell_offer=_signal(9_600_000),
            latest_trade=_signal(9_560_000, age=5),
        )
        no_trade = _quote(
            buy_offer=_signal(9_500_000),
            sell_offer=_signal(9_600_000),
        )
        self.assertEqual(no_trade["regime"], "offers_no_trade")
        full_width = full["buy_base_toman"] - full["sell_base_toman"]
        no_trade_width = no_trade["buy_base_toman"] - no_trade["sell_base_toman"]
        self.assertGreater(no_trade_width, full_width)

    def test_one_sided_buy_and_sell_offer_regimes(self):
        buy_only = _quote(
            buy_offer=_signal(9_500_000),
            latest_trade=_signal(9_530_000),
        )
        self.assertEqual(buy_only["regime"], "buy_offer_only")
        self.assertGreater(buy_only["buy_base_toman"], 9_500_000)
        self.assertLess(buy_only["sell_base_toman"], 9_500_000)

        buy_only_no_trade = _quote(buy_offer=_signal(9_500_000))
        self.assertEqual(buy_only_no_trade["regime"], "buy_offer_only")
        self.assertGreater(
            buy_only_no_trade["buy_base_toman"] - buy_only_no_trade["sell_base_toman"],
            buy_only["buy_base_toman"] - buy_only["sell_base_toman"],
        )

        sell_only = _quote(
            sell_offer=_signal(9_600_000),
            latest_trade=_signal(9_570_000),
        )
        self.assertEqual(sell_only["regime"], "sell_offer_only")
        self.assertGreater(sell_only["buy_base_toman"], 9_600_000)
        self.assertLess(sell_only["sell_base_toman"], 9_600_000)
        self.assertGreater(sell_only["buy_base_toman"], sell_only["sell_base_toman"])

        sell_only_no_trade = _quote(sell_offer=_signal(9_600_000))
        self.assertEqual(sell_only_no_trade["regime"], "sell_offer_only")
        up_buffer = sell_only_no_trade["buy_base_toman"] - 9_600_000
        down_buffer = 9_600_000 - sell_only_no_trade["sell_base_toman"]
        self.assertGreater(down_buffer, up_buffer)

    def test_trade_only_and_estimator_fallback_regimes(self):
        trade_only = _quote(latest_trade=_signal(9_560_000))
        self.assertEqual(trade_only["regime"], "trade_only")
        self.assertEqual(trade_only["buy_base_toman"], 9_574_340)
        self.assertEqual(trade_only["sell_base_toman"], 9_545_660)
        self.assertEqual(
            trade_only["buy_base_toman"] - trade_only["sell_base_toman"],
            28_680,
        )

        estimator_only = _quote(
            estimator_point=_estimator(lower=9_630_700, upper=9_669_300)
        )
        self.assertEqual(estimator_only["regime"], "estimator_fallback")
        self.assertEqual(estimator_only["source"], "estimator")
        self.assertEqual(estimator_only["buy_base_toman"], 9_669_300)
        self.assertEqual(estimator_only["sell_base_toman"], 9_630_700)

    def test_estimator_fallback_stays_tight_around_estimated_when_range_is_wide(self):
        estimator_only = _quote(
            commodity_code="HALF_BAHAR",
            estimator_point=_estimator(lower=129_300_000, upper=132_900_000),
        )
        self.assertEqual(estimator_only["regime"], "estimator_fallback")
        self.assertEqual(estimator_only["source"], "estimator")
        self.assertEqual(estimator_only["buy_base_toman"], 131_414_640)
        self.assertEqual(estimator_only["sell_base_toman"], 130_785_360)
        width = estimator_only["buy_base_toman"] - estimator_only["sell_base_toman"]
        self.assertEqual(width, 629_280)
        self.assertLess(width, 3_600_000)

    def test_freshness_gate_rejects_stale_and_previous_day_inputs(self):
        for estimator_point in (
            _estimator(anchor_age=7200),
            _estimator(anchor_age=1201),
            _estimator(anchor_age=None),
            _estimator(underlying_age=181),
            _estimator(status="ABSTAIN"),
        ):
            with self.subTest(estimator_point=estimator_point):
                result = _quote(estimator_point=estimator_point)
                self.assertEqual(result["regime"], "unavailable")
                self.assertIsNone(result["buy_base_toman"])
                self.assertIsNone(result["sell_base_toman"])

        fresh_boundary = _quote(estimator_point=_estimator(anchor_age=1200))
        self.assertEqual(fresh_boundary["regime"], "estimator_fallback")

        previous_day_now = datetime(2026, 12, 16, 20, 40, tzinfo=timezone.utc)
        previous_day_anchor = _quote(
            estimator_point=_estimator(anchor_age=1200),
            now_utc=previous_day_now,
        )
        self.assertEqual(previous_day_anchor["regime"], "unavailable")

        stale_signal = _quote(
            buy_offer=_signal(9_500_000, age=1201),
            sell_offer=_signal(9_600_000, age=10),
        )
        # Only the sell offer survives; one-sided cautious quote is produced.
        self.assertEqual(stale_signal["regime"], "sell_offer_only")

        all_stale = _quote(
            buy_offer=_signal(9_500_000, age=1201),
            sell_offer=_signal(9_600_000, age=10, same_day=False),
            latest_trade=_signal(9_560_000, age=-1),
        )
        self.assertEqual(all_stale["regime"], "unavailable")



class FakePublishRedis:
    def __init__(self, *args, **kwargs):
        self.published = []
        self.kwargs = kwargs

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc_info):
        return False

    async def publish(self, channel, envelope):
        self.published.append((channel, envelope))
        return 1


class ZeroCommissionExposureTests(unittest.TestCase):
    FORBIDDEN_KEYS = {
        "commission",
        "commission_rate",
        "commission_rate_snapshot",
        "commission_amount_toman_snapshot",
        "default_commissions_toman",
        "commodity_commissions_toman",
        "effective_commission_rate",
        "base_reference_price_toman",
    }

    def test_board_applies_commission_internally_without_exposing_fields(self):
        cfg = make_cfg(
            pricing_mode=StorefrontPricingMode.MANUAL,
            manual_buy_price_toman=10_000_000,
            manual_sell_price_toman=9_000_000,
        )
        customer = make_customer(
            commodity_commissions_toman={"9": 200_000},
            commission_rate=Decimal("2.00"),
        )
        board = _run(
            ops.build_storefront_price_board(
                FakeAsyncDB(
                    [FakeExecuteResult(values=[cfg]), FakeExecuteResult(rows=[])]
                ),
                storefront=make_storefront(),
                customer=customer,
                now=TEHRAN_NOON,
            )
        )
        item = board["items"][0]
        self.assertEqual(item["buy_price_toman"], 10_200_000)
        self.assertEqual(item["sell_price_toman"], 8_800_000)
        self.assertEqual(len(item["rows"]), 3)
        for row in item["rows"]:
            # Customer buys with +commission, sells with -commission.
            self.assertEqual(row["buy_price_toman"], 10_200_000)
            self.assertEqual(row["sell_price_toman"], 8_800_000)
        _assert_no_keys_recursive(self, board, self.FORBIDDEN_KEYS)
        self.assertNotIn(
            "commission", json.dumps(board, ensure_ascii=False, default=str)
        )

    def test_storefront_api_public_and_pwa_never_expose_commission(self):
        storefront = make_storefront(
            market_header_message="سربرگ",
            entry_notice_message="اطلاعیه",
            default_commissions_toman={"9": 100000},
        )
        customer = make_customer(
            commission_rate=Decimal("2.00"),
            commodity_commissions_toman={"9": 100000},
        )
        serialized_customer = storefront_router._serialize_customer(customer)
        self.assertNotIn("commission_rate", serialized_customer)
        _assert_no_keys_recursive(self, serialized_customer, self.FORBIDDEN_KEYS)

        order = SimpleNamespace(
            id=1,
            order_public_id="TH-1",
            storefront_id=5,
            commodity_id=9,
            commodity_name_snapshot="امام",
            side="buy",
            quantity=Decimal("1.000"),
            base_reference_price_toman=10_000_000,
            quoted_price_toman=10_000_000,
            commission_rate_snapshot=Decimal("2.00"),
            commission_amount_toman_snapshot=100000,
            settlement_type="tomorrow",
            settlement_label_snapshot="فردا — شنبه 1405/10/01",
            total_amount_toman=10_000_000,
            status="pending",
            customer_note=None,
            rejection_reason=None,
            expires_at=NOW_UTC + timedelta(seconds=60),
            decided_at=None,
            created_at=NOW_UTC,
            version_id=1,
        )
        serialized_order = storefront_router._serialize_order(order)
        self.assertEqual(serialized_order["settlement_type"], "tomorrow")
        self.assertEqual(
            serialized_order["settlement_label_snapshot"], "فردا — شنبه 1405/10/01"
        )
        _assert_no_keys_recursive(self, serialized_order, self.FORBIDDEN_KEYS)

        claims = SimpleNamespace(customer_id=7)
        me_payload = _run(
            storefront_router.me(current=(customer, claims), storefront=storefront)
        )
        self.assertEqual(me_payload["market_header_message"], "سربرگ")
        self.assertEqual(me_payload["entry_notice"]["message"], "اطلاعیه")
        _assert_no_keys_recursive(self, me_payload, self.FORBIDDEN_KEYS)

        public_payload = storefront_router._storefront_public_payload(storefront)
        self.assertIn("trading_status", public_payload)
        self.assertIn("settlement_calendar", public_payload)
        self.assertEqual(public_payload["market_header_message"], "سربرگ")
        self.assertIn("entry_notice", public_payload)
        _assert_no_keys_recursive(self, public_payload, self.FORBIDDEN_KEYS)

        bootstrap = pwa._bootstrap_payload(storefront)
        self.assertIn("trading_status", bootstrap["storefront"])
        self.assertIn("settlement_calendar", bootstrap["storefront"])
        self.assertEqual(bootstrap["storefront"]["market_header_message"], "سربرگ")
        self.assertIn("entry_notice", bootstrap["storefront"])
        _assert_no_keys_recursive(self, bootstrap, self.FORBIDDEN_KEYS)

    def test_websocket_customer_channel_strips_commission_snapshot(self):
        payload = {
            "id": 1,
            "order_public_id": "TH-1",
            "broker_customer_id": 7,
            "base_reference_price_toman": 10_000_000,
            "commission_rate_snapshot": 2.0,
            "commission_amount_toman_snapshot": 100000,
            "default_commissions_toman": {"9": 100000},
            "commodity_commissions_toman": {"9": 100000},
            "quoted_price_toman": 10_200_000,
            "settlement_type": "cash",
        }
        fake_redis = FakePublishRedis()
        publish_user = AsyncMock()
        with patch.object(
            broker_order_expiry.redis, "Redis", return_value=fake_redis
        ), patch.object(broker_order_expiry, "publish_user_event", publish_user):
            _run(
                broker_order_expiry._publish_storefront_realtime_event_async(
                    5, 10, "broker_storefront:order_updated", payload
                )
            )
        publish_user.assert_awaited_once_with(
            10, "broker_storefront:order_updated", payload
        )
        self.assertEqual(len(fake_redis.published), 1)
        channel, envelope = fake_redis.published[0]
        self.assertEqual(channel, "storefront:5:events")
        event = json.loads(envelope)
        self.assertEqual(event["event"], "broker_storefront:order_updated")
        self.assertNotIn("commission_rate_snapshot", event["data"])
        self.assertNotIn("commission_amount_toman_snapshot", event["data"])
        self.assertNotIn("default_commissions_toman", event["data"])
        self.assertNotIn("commodity_commissions_toman", event["data"])
        self.assertNotIn("base_reference_price_toman", event["data"])
        self.assertEqual(event["data"]["quoted_price_toman"], 10_200_000)



class PerCoinTomanCommissionTests(unittest.TestCase):
    def test_quote_price_math_with_toman_commission(self):
        self.assertEqual(
            calculate_storefront_quote_price_toman(
                base_price_toman=10_000_000,
                side="buy",
                commission_toman=100_000,
            ),
            10_100_000,
        )
        self.assertEqual(
            calculate_storefront_quote_price_toman(
                base_price_toman=10_000_000,
                side="sell",
                commission_toman=100_000,
            ),
            9_900_000,
        )
        self.assertEqual(
            calculate_storefront_quote_price_toman(
                base_price_toman=10_000_000,
                side="buy",
                spread_value=Decimal("100000"),
                commission_toman="100_000",
            ),
            10_200_000,
        )
        # BUY rounds UP and SELL rounds DOWN to the 1,000 Toman unit.
        self.assertEqual(
            calculate_storefront_quote_price_toman(
                base_price_toman=10_000_500,
                side="buy",
                commission_toman=100_000,
            ),
            10_101_000,
        )
        self.assertEqual(
            calculate_storefront_quote_price_toman(
                base_price_toman=10_000_500,
                side="sell",
                commission_toman=100_000,
            ),
            9_900_000,
        )
        # Percent and fixed Toman commission combine.
        self.assertEqual(
            calculate_storefront_quote_price_toman(
                base_price_toman=10_000_000,
                side="buy",
                commission_rate=Decimal("1.00"),
                commission_toman=50_000,
            ),
            10_150_000,
        )
        self.assertEqual(
            calculate_storefront_quote_price_toman(
                base_price_toman=10_000_000,
                side="sell",
                commission_rate=Decimal("1.00"),
                commission_toman=50_000,
            ),
            9_850_000,
        )

        for bad_commission in (-1, True, "1.5", MAX_COMMISSION_TOMAN + 1):
            with self.subTest(bad_commission=bad_commission):
                with self.assertRaises(StorefrontPricingError):
                    calculate_storefront_quote_price_toman(
                        base_price_toman=10_000_000,
                        side="buy",
                        commission_toman=bad_commission,
                    )

    def test_normalize_commission_toman_validation(self):
        self.assertIsNone(normalize_commission_toman_value(None))
        self.assertEqual(normalize_commission_toman_value(None, allow_none=False), 0)
        self.assertIsNone(normalize_commission_toman_value("   "))
        self.assertEqual(normalize_commission_toman_value("0"), 0)
        self.assertEqual(normalize_commission_toman_value("۱۰۰٬۰۰۰"), 100000)
        self.assertEqual(normalize_commission_toman_value("1,000_000"), 1000000)
        self.assertEqual(
            normalize_commission_toman_value(MAX_COMMISSION_TOMAN), MAX_COMMISSION_TOMAN
        )

        cases = [
            (-1, "commission_toman_out_of_range"),
            (MAX_COMMISSION_TOMAN + 1, "commission_toman_out_of_range"),
            ("1.5", "invalid_commission_toman"),
            (True, "invalid_commission_toman"),
            ("abc", "invalid_commission_toman"),
        ]
        for raw, expected_code in cases:
            with self.subTest(raw=raw):
                with self.assertRaises(BrokerCustomerValidationError) as ctx:
                    normalize_commission_toman_value(raw)
                self.assertEqual(ctx.exception.code, expected_code)

        self.assertEqual(normalize_commodity_commissions_toman(None), {})
        self.assertEqual(
            normalize_commodity_commissions_toman(
                {"9": 100000, "10": 0, "11": None, "۱۲": "50_000"}
            ),
            {"9": 100000, "10": 0, "12": 50000},
        )
        for bad_map in (["9"], "bad", {"9": -1}, {"9": "1.5"}, {True: 1}, {"0": 1}, {"abc": 1}):
            with self.subTest(bad_map=bad_map):
                with self.assertRaises(BrokerCustomerValidationError):
                    normalize_commodity_commissions_toman(bad_map)



    def test_board_per_coin_toman_commission_and_explicit_zero_override(self):
        storefront = make_storefront(
            default_commissions_toman={"9": 100000, "10": 250000}
        )
        cfg_imam = make_cfg(
            commodity_id=9,
            pricing_mode=StorefrontPricingMode.MANUAL,
            manual_buy_price_toman=10_000_000,
            manual_sell_price_toman=9_000_000,
            commodity=SimpleNamespace(id=9, name="امام"),
        )
        cfg_bahar = make_cfg(
            id=12,
            commodity_id=10,
            pricing_mode=StorefrontPricingMode.MANUAL,
            manual_buy_price_toman=20_000_000,
            manual_sell_price_toman=18_000_000,
            commodity=SimpleNamespace(id=10, name="بهار"),
        )

        board_default = _run(
            ops.build_storefront_price_board(
                FakeAsyncDB(
                    [
                        FakeExecuteResult(values=[cfg_imam, cfg_bahar]),
                        FakeExecuteResult(rows=[]),
                    ]
                ),
                storefront=storefront,
                customer=make_customer(),
                now=TEHRAN_NOON,
            )
        )
        items = {item["commodity_id"]: item for item in board_default["items"]}
        self.assertEqual(items[9]["buy_price_toman"], 10_100_000)
        self.assertEqual(items[9]["sell_price_toman"], 8_900_000)
        self.assertEqual(items[10]["buy_price_toman"], 20_250_000)
        self.assertEqual(items[10]["sell_price_toman"], 17_750_000)
        _assert_no_keys_recursive(
            self, board_default, ZeroCommissionExposureTests.FORBIDDEN_KEYS
        )
        self.assertNotIn(
            "commission",
            json.dumps(board_default, ensure_ascii=False, default=str),
        )

        customer_override = make_customer(commodity_commissions_toman={"9": 0})
        self.assertEqual(
            ops._effective_commission_for_commodity(storefront, customer_override, 9),
            (0, Decimal("0.00")),
        )
        self.assertEqual(
            ops._effective_commission_for_commodity(storefront, make_customer(), 9),
            (100000, Decimal("0.00")),
        )
        self.assertEqual(
            ops._effective_commission_for_commodity(
                storefront,
                make_customer(commission_rate=Decimal("2.00")),
                11,
            ),
            (0, Decimal("0.00")),
        )
        self.assertEqual(
            ops._effective_commission_for_commodity(
                make_storefront(default_commission_rate=Decimal("1.50")),
                make_customer(commission_rate=Decimal("2.00")),
                11,
            ),
            (0, Decimal("0.00")),
        )

        board_override = _run(
            ops.build_storefront_price_board(
                FakeAsyncDB(
                    [
                        FakeExecuteResult(values=[cfg_imam, cfg_bahar]),
                        FakeExecuteResult(rows=[]),
                    ]
                ),
                storefront=storefront,
                customer=customer_override,
                now=TEHRAN_NOON,
            )
        )
        items_override = {
            item["commodity_id"]: item for item in board_override["items"]
        }
        self.assertEqual(items_override[9]["buy_price_toman"], 10_000_000)
        self.assertEqual(items_override[9]["sell_price_toman"], 9_000_000)
        self.assertEqual(items_override[10]["buy_price_toman"], 20_250_000)
        self.assertEqual(items_override[10]["sell_price_toman"], 17_750_000)



    def test_place_customer_order_persists_commission_amount_toman_snapshot(self):
        storefront = make_storefront(
            default_commissions_toman={"9": 100000},
            is_trading_open=True,
        )
        cfg = make_cfg(
            commodity_id=9,
            pricing_mode=StorefrontPricingMode.MANUAL,
            manual_buy_price_toman=10_000_000,
            manual_sell_price_toman=9_000_000,
            commodity=SimpleNamespace(id=9, name="امام"),
        )
        locked_customer = make_customer()
        order, created = _run(
            ops.place_customer_order(
                FakeAsyncDB(
                    [
                        FakeExecuteResult(scalar_one_value=locked_customer),
                        FakeExecuteResult(scalar_one_value=cfg),
                    ]
                ),
                storefront=storefront,
                customer=make_customer(),
                commodity_id=9,
                side="buy",
                quantity="1.000",
                settlement_type="tomorrow",
                now=TEHRAN_NOON,
            )
        )
        self.assertTrue(created)
        self.assertEqual(order.quoted_price_toman, 10_100_000)
        self.assertEqual(order.commission_amount_toman_snapshot, 100000)
        self.assertEqual(order.commission_rate_snapshot, Decimal("0.00"))

        override_customer = make_customer(
            commodity_commissions_toman={"9": 250000},
            commission_rate=Decimal("1.50"),
        )
        override_order, _ = _run(
            ops.place_customer_order(
                FakeAsyncDB(
                    [
                        FakeExecuteResult(scalar_one_value=override_customer),
                        FakeExecuteResult(scalar_one_value=cfg),
                    ]
                ),
                storefront=storefront,
                customer=override_customer,
                commodity_id=9,
                side="sell",
                quantity="1.000",
                settlement_type="tomorrow",
                now=TEHRAN_NOON,
            )
        )
        self.assertEqual(override_order.quoted_price_toman, 8_750_000)
        self.assertEqual(override_order.commission_amount_toman_snapshot, 250000)
        self.assertEqual(override_order.commission_rate_snapshot, Decimal("0.00"))

        legacy_customer = make_customer(commission_rate=Decimal("2.00"))
        legacy_order, _ = _run(
            ops.place_customer_order(
                FakeAsyncDB(
                    [
                        FakeExecuteResult(scalar_one_value=legacy_customer),
                        FakeExecuteResult(scalar_one_value=cfg),
                    ]
                ),
                storefront=make_storefront(is_trading_open=True),
                customer=legacy_customer,
                commodity_id=9,
                side="buy",
                quantity="1.000",
                settlement_type="tomorrow",
                now=TEHRAN_NOON,
            )
        )
        self.assertEqual(legacy_order.commission_amount_toman_snapshot, 0)
        self.assertEqual(legacy_order.commission_rate_snapshot, Decimal("0.00"))
        self.assertEqual(legacy_order.quoted_price_toman, 10_000_000)



def _z(value: datetime) -> str:
    return (
        value.astimezone(timezone.utc)
        .replace(microsecond=0)
        .isoformat()
        .replace("+00:00", "Z")
    )


def _insert_observation(
    connection,
    *,
    code,
    term,
    event_type,
    side,
    price_num,
    event_time,
    available_at=None,
    quality_state="ELIGIBLE",
    is_conditional=0,
):
    local = event_time.astimezone(TEHRAN_TZ)
    connection.execute(
        """
        INSERT INTO market_observations (
            event_key, source_code, source_family, event_time_utc,
            available_at_utc, tehran_datetime, tehran_date, tehran_minute,
            tehran_weekday, instrument, market_label, settlement_term,
            trade_form, event_type, side, price_value, price_num, price_unit,
            currency, quantity_value, quantity_num, quantity_unit,
            parse_confidence, parser_version, quality_state,
            quality_policy_version, is_conditional, attributes_json,
            inserted_at_utc
        ) VALUES (
            ?, 'TEST_SOURCE', 'TEST', ?, ?, ?, ?, ?, ?, ?, 'TEST', ?,
            'PHYSICAL', ?, ?, ?, ?, 'PROJECT_THOUSAND_TOMAN', 'TOMAN',
            NULL, NULL, NULL, 1.0, 'test-parser', ?, 'test-policy', ?, '{}', ?
        )
        """,
        (
            os.urandom(16),
            _z(event_time),
            _z(available_at or event_time),
            local.isoformat(),
            local.date().isoformat(),
            local.strftime("%Y-%m-%dT%H:%M"),
            local.weekday(),
            f"COIN_{code}",
            term,
            event_type,
            side,
            str(price_num),
            float(price_num),
            quality_state,
            int(is_conditional),
            _z(event_time),
        ),
    )


class FeedBuilderTests(unittest.TestCase):
    def _build_feed(self):
        connection = sqlite3.connect(":memory:")
        connection.row_factory = sqlite3.Row
        initialize_market_store(connection)
        event_time = NOW_UTC - timedelta(seconds=30)
        available_at = NOW_UTC - timedelta(seconds=20)
        _insert_observation(
            connection,
            code="IMAM",
            term="CASH",
            event_type="OFFER",
            side="BUY",
            price_num=9500,
            event_time=event_time,
            available_at=available_at,
        )
        _insert_observation(
            connection,
            code="IMAM",
            term="CASH",
            event_type="OFFER",
            side="SELL",
            price_num=10000,
            event_time=event_time,
            available_at=available_at,
        )
        _insert_observation(
            connection,
            code="IMAM",
            term="CASH",
            event_type="TRADE",
            side="UNKNOWN",
            price_num=9750,
            event_time=event_time,
            available_at=available_at,
        )
        _insert_observation(
            connection,
            code="IMAM",
            term="TOMORROW",
            event_type="OFFER",
            side="SELL",
            price_num=10100,
            event_time=event_time,
            available_at=available_at,
        )
        _insert_observation(
            connection,
            code="IMAM",
            term="DAY_AFTER_TOMORROW",
            event_type="TRADE",
            side="UNKNOWN",
            price_num=10200,
            event_time=event_time,
            available_at=available_at,
        )
        document = feed.build_storefront_estimator_feed(
            connection, as_of_utc=NOW_UTC
        )
        connection.close()
        return document


    def test_feed_builds_public_quotes_for_all_settlement_terms(self):
        document = self._build_feed()
        self.assertEqual(document["schema_version"], 1)
        self.assertEqual(document["generated_at_utc"], "2026-12-17T12:00:00Z")
        self.assertEqual(len(document["items"]), 15)
        feed_codes = {item["commodity_code"] for item in document["items"]}
        self.assertEqual(feed_codes, set(feed.STOREFRONT_ESTIMATOR_COMMODITY_CODES))
        self.assertNotIn("HALF_LOW_DATE", feed_codes)
        self.assertNotIn("QUARTER_LOW_DATE", feed_codes)
        index = {
            (item["commodity_code"], item["settlement_term"]): item
            for item in document["items"]
        }
        cash = index[("IMAM", "CASH")]
        self.assertEqual(cash["buy_offer"]["price_toman"], 9_500_000)
        self.assertEqual(cash["sell_offer"]["price_toman"], 10_000_000)
        self.assertEqual(cash["latest_trade"]["price_toman"], 9_750_000)
        self.assertEqual(cash["buy_offer"]["age_seconds"], 30.0)
        self.assertTrue(cash["buy_offer"]["same_tehran_day"])
        self.assertEqual(cash["buy_offer"]["event_time_utc"], "2026-12-17T11:59:30Z")

        tomorrow = index[("IMAM", "TOMORROW")]
        self.assertIsNone(tomorrow["buy_offer"])
        self.assertEqual(tomorrow["sell_offer"]["price_toman"], 10_100_000)

        day_after = index[("IMAM", "DAY_AFTER_TOMORROW")]
        self.assertEqual(day_after["latest_trade"]["price_toman"], 10_200_000)
        self.assertEqual(
            set(cash["estimator"].keys()),
            {
                "status",
                "estimated_toman",
                "lower_toman",
                "upper_toman",
                "anchor_age_seconds",
                "underlying_age_seconds",
                "confidence",
                "method",
                "news_ctx_applied",
                "news_ctx_flags",
            },
        )
        forbidden = (
            "raw",
            "text",
            "message",
            "telegram",
            "channel",
            "chat",
            "sender",
            "username",
            "phone",
            "link",
        )

        def _walk(value):
            if isinstance(value, dict):
                for key, item in value.items():
                    lowered = str(key).lower()
                    for token in forbidden:
                        self.assertNotIn(token, lowered)
                    _walk(item)
            elif isinstance(value, list):
                for item in value:
                    _walk(item)

        _walk(document)

    def test_atomic_publish_writes_mode_and_digest(self):
        payload = {"schema_version": 1, "items": [], "generated_at_utc": "x"}
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / feed.STOREFRONT_QUOTES_FILENAME
            digest = feed.publish_storefront_estimator_feed_atomically(path, payload)
            body = path.read_bytes()
            self.assertEqual(hashlib.sha256(body).hexdigest(), digest)
            self.assertEqual(json.loads(body), payload)
            self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o644)
            self.assertEqual(
                [entry.name for entry in Path(tmp).iterdir()],
                [feed.STOREFRONT_QUOTES_FILENAME],
            )


    def test_quotes_document_reads_fresh_sidecar_and_rejects_stale_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / feed.STOREFRONT_QUOTES_FILENAME
            payload = {
                "schema_version": 1,
                "generated_at_utc": "2026-12-17T11:59:30Z",
                "items": [{"commodity_code": "IMAM", "settlement_term": "CASH"}],
            }
            path.write_text(json.dumps(payload), encoding="utf-8")
            with patch.object(
                pricing, "resolve_quotes_file_path", return_value=path
            ), patch.object(
                pricing,
                "product_snapshot_reader_from_settings",
                side_effect=RuntimeError("no fallback"),
            ):
                fresh = pricing.load_storefront_quotes_document(NOW_UTC)
                self.assertEqual(fresh["items"], payload["items"])
                stale = pricing.load_storefront_quotes_document(
                    NOW_UTC + timedelta(seconds=600)
                )
                self.assertEqual(stale["items"], [])

    def test_one_minute_cache_and_refresh_cycle_broadcast(self):
        with pricing._QUOTES_CACHE_LOCK:
            pricing._QUOTES_CACHE["document"] = None
            pricing._QUOTES_CACHE["fetched_at"] = None
        document = {
            "schema_version": 1,
            "generated_at_utc": "2026-12-17T12:00:00Z",
            "items": [],
        }
        with patch.object(
            pricing,
            "load_storefront_quotes_document",
            return_value=document,
        ) as loader:
            first = pricing.get_cached_storefront_estimator_quotes(now=NOW_UTC)
            second = pricing.get_cached_storefront_estimator_quotes(
                now=NOW_UTC + timedelta(seconds=30)
            )
        self.assertIs(first, second)
        loader.assert_called_once()

        class FakeRefreshRedis:
            def __init__(self):
                self.set_calls = []
                self.published = []

            async def set(self, key, value, ex=None, nx=False):
                self.set_calls.append((key, value, ex, nx))
                return True

            async def publish(self, channel, envelope):
                self.published.append((channel, envelope))
                return 1

        class FakeSessionContext:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc_info):
                return False

            async def execute(self, stmt):
                return FakeExecuteResult(values=[5, 6])

        fake_redis = FakeRefreshRedis()
        with patch.object(
            pricing, "load_storefront_quotes_document", return_value=document
        ), patch("core.redis.get_redis_client", return_value=fake_redis), patch(
            "core.db.AsyncSessionLocal", return_value=FakeSessionContext()
        ):
            ok = _run(
                pricing.refresh_storefront_estimator_quotes_cycle(now=NOW_UTC)
            )
        self.assertTrue(ok)
        set_keys = [call[0] for call in fake_redis.set_calls]
        self.assertIn(pricing.STOREFRONT_QUOTES_REDIS_KEY, set_keys)
        lock_call = next(
            call
            for call in fake_redis.set_calls
            if call[0] == pricing.STOREFRONT_PRICING_REFRESH_LOCK_KEY
        )
        self.assertTrue(lock_call[3])
        self.assertEqual(lock_call[2], 55)
        self.assertEqual(
            [channel for channel, _envelope in fake_redis.published],
            ["storefront:5:events", "storefront:6:events"],
        )
        for _channel, envelope in fake_redis.published:
            self.assertEqual(
                json.loads(envelope)["event"], "broker_storefront:board_updated"
            )

    def test_estimator_sidecar_precedence_and_fail_closed_over_direct_offers(self):
        sidecar_doc = {
            "schema_version": 1,
            "generated_at_utc": pricing.iso_z(NOW_UTC),
            "items": [
                {
                    "commodity_code": "IMAM",
                    "settlement_term": "CASH",
                    "buy_offer": _signal(9_800_000, age=10),
                    "sell_offer": _signal(9_900_000, age=10),
                    "latest_trade": _signal(9_850_000, age=5),
                    "estimator": None,
                },
                {
                    "commodity_code": "IMAM",
                    "settlement_term": "TOMORROW",
                    "buy_offer": _signal(9_800_000, age=7200),
                    "sell_offer": _signal(9_900_000, age=7200),
                    "latest_trade": None,
                    "estimator": _estimator(anchor_age=7200),
                },
            ],
        }
        cfg = make_cfg(pricing_mode=StorefrontPricingMode.AUTO_MARKET)
        db = FakeAsyncDB(
            [
                FakeExecuteResult(values=[cfg]),
                FakeExecuteResult(rows=[(9, "sell", 11_000), (9, "buy", 10_500)]),
            ]
        )
        with patch.object(
            ops,
            "get_cached_storefront_estimator_quotes",
            return_value=sidecar_doc,
        ):
            board = _run(
                ops.build_storefront_price_board(
                    db,
                    storefront=make_storefront(),
                    now=NOW_UTC,
                )
            )
        rows = {row["settlement_type"]: row for row in board["items"][0]["rows"]}
        self.assertEqual(rows["cash"]["pricing_source"], "market_offers")
        self.assertEqual(rows["cash"]["pricing_regime"], "full_signal")
        self.assertLess(rows["cash"]["buy_price_toman"], 10_500_000)
        # Stale sidecar TOMORROW must fail closed even though main Offers returned rows.
        self.assertEqual(rows["tomorrow"]["pricing_source"], "unavailable")
        self.assertEqual(rows["tomorrow"]["pricing_regime"], "unavailable")
        self.assertIsNone(rows["tomorrow"]["buy_price_toman"])


class FeedSnapshotFallbackTests(unittest.TestCase):
    def _snapshot_item(self, code, term, *, anchor_age=60, status="ESTIMATED"):
        return {
            "commodity_code": code,
            "settlement_term": term,
            "status": status,
            "estimated_project_price": 9_700,
            "lower_project_price": 9_400,
            "upper_project_price": 9_900,
            "anchor_age_seconds": anchor_age,
            "underlying_age_seconds": 20,
            "confidence": "HIGH",
            "method": "TEST",
        }

    def test_rate_snapshot_filters_excluded_codes_and_keeps_stale_anchor_items(self):
        snapshot = {
            "rates": {
                "items": [
                    self._snapshot_item("IMAM", "CASH"),
                    self._snapshot_item("BAHAR", "TOMORROW", anchor_age=1201),
                    self._snapshot_item("BAHAR", "CASH", anchor_age=None),
                    self._snapshot_item("HALF_LOW_DATE", "CASH"),
                    self._snapshot_item("QUARTER_LOW_DATE", "CASH"),
                ]
            }
        }
        items = pricing._feed_items_from_rate_snapshot(snapshot)
        self.assertEqual(len(items), 3)
        self.assertEqual({item["commodity_code"] for item in items}, {"IMAM", "BAHAR"})
        by_key = {
            (item["commodity_code"], item["settlement_term"]): item
            for item in items
        }
        fresh = by_key[("IMAM", "CASH")]["estimator"]
        self.assertEqual(fresh["status"], "ESTIMATED")
        self.assertEqual(fresh["lower_toman"], 9_400_000)
        stale = by_key[("BAHAR", "TOMORROW")]["estimator"]
        self.assertEqual(stale["status"], "STALE_ANCHOR")
        self.assertIsNone(stale["estimated_toman"])
        self.assertIsNone(stale["lower_toman"])
        self.assertIsNone(stale["upper_toman"])
        self.assertEqual(stale["anchor_age_seconds"], 1201.0)
        missing = by_key[("BAHAR", "CASH")]["estimator"]
        self.assertEqual(missing["status"], "STALE_ANCHOR")
        self.assertIsNone(missing["anchor_age_seconds"])

    def test_stale_anchor_sidecar_item_fails_closed_instead_of_main_db_offers(self):
        cfg = make_cfg(pricing_mode=StorefrontPricingMode.AUTO_MARKET)
        db = FakeAsyncDB(
            [
                FakeExecuteResult(values=[cfg]),
                FakeExecuteResult(rows=[(9, "sell", 11_000), (9, "buy", 10_500)]),
            ]
        )
        stale_document = {
            "schema_version": 1,
            "generated_at_utc": pricing.iso_z(NOW_UTC),
            "items": [
                {
                    "commodity_code": "IMAM",
                    "settlement_term": "CASH",
                    "buy_offer": None,
                    "sell_offer": None,
                    "latest_trade": None,
                    "estimator": {
                        "status": "STALE_ANCHOR",
                        "estimated_toman": None,
                        "lower_toman": None,
                        "upper_toman": None,
                        "anchor_age_seconds": 1201.0,
                        "underlying_age_seconds": 20,
                        "confidence": "NONE",
                        "method": "STALE_ANCHOR",
                    },
                }
            ],
        }
        with patch.object(
            ops,
            "get_cached_storefront_estimator_quotes",
            return_value=stale_document,
        ):
            board = _run(
                ops.build_storefront_price_board(
                    db,
                    storefront=make_storefront(),
                    now=NOW_UTC,
                )
            )
        rows = {row["settlement_type"]: row for row in board["items"][0]["rows"]}
        self.assertEqual(rows["cash"]["pricing_source"], "unavailable")
        self.assertEqual(rows["cash"]["pricing_regime"], "unavailable")
        self.assertIsNone(rows["cash"]["buy_price_toman"])
        self.assertIsNone(rows["cash"]["sell_price_toman"])


class StorefrontCommodityCatalogTests(unittest.TestCase):
    def test_catalog_commodities_are_filtered_and_ordered_canonically(self):
        catalog = [
            SimpleNamespace(id=1, name="یک گرمی"),
            SimpleNamespace(id=2, name="ربع بهار"),
            SimpleNamespace(id=3, name="نيم بهار"),
            SimpleNamespace(id=4, name="بهار"),
            SimpleNamespace(id=5, name="امام"),
            SimpleNamespace(id=6, name="نیم تاریخ پایین"),
            SimpleNamespace(id=7, name="ربع تاریخ پایین"),
        ]
        db = FakeAsyncDB([FakeExecuteResult(values=catalog)])
        ordered = _run(storefront_ops.list_storefront_catalog_commodities(db))
        self.assertEqual([int(c.id) for c in ordered], [5, 4, 3, 2, 1])

    def test_ensure_default_storefront_commodities_creates_only_missing_rows(self):
        catalog = [
            SimpleNamespace(id=5, name="امام"),
            SimpleNamespace(id=4, name="بهار"),
            SimpleNamespace(id=3, name="نیم بهار"),
        ]
        existing = make_cfg(
            id=11,
            commodity_id=5,
            display_order=0,
            is_enabled=False,
            buy_spread_value=Decimal("99.00"),
            commodity=SimpleNamespace(id=5, name="امام"),
        )
        db = FakeAsyncDB(
            [
                FakeExecuteResult(values=catalog),
                FakeExecuteResult(values=[existing]),
            ]
        )
        rows = _run(
            storefront_ops.ensure_default_storefront_commodities(db, storefront_id=5)
        )
        self.assertEqual([int(r.commodity_id) for r in rows], [5, 4, 3])
        self.assertEqual(len(db.added), 2)
        self.assertEqual(db.flush_count, 1)
        added_by_commodity = {int(r.commodity_id): r for r in db.added}
        self.assertEqual(added_by_commodity[4].display_order, 1)
        self.assertEqual(added_by_commodity[3].display_order, 2)
        for row in db.added:
            self.assertEqual(int(row.storefront_id), 5)
            self.assertTrue(row.is_enabled)
            self.assertIsNone(row.display_name)
            self.assertEqual(row.pricing_mode, StorefrontPricingMode.AUTO_MARKET)
            self.assertEqual(row.spread_type, StorefrontSpreadType.FIXED_TOMAN)
            self.assertEqual(row.buy_spread_value, Decimal("0.00"))
            self.assertEqual(row.sell_spread_value, Decimal("0.00"))
            self.assertIsNotNone(row.commodity)
        # Existing rows are never overwritten or re-enabled.
        self.assertFalse(existing.is_enabled)
        self.assertEqual(existing.buy_spread_value, Decimal("99.00"))

    def test_upsert_rejects_excluded_low_date_commodities(self):
        for raw_name in ("نیم تاریخ پایین", "ربع تاریخ پایین"):
            with self.subTest(raw_name=raw_name):
                commodity = SimpleNamespace(id=20, name=raw_name)
                db = FakeAsyncDB(
                    [FakeExecuteResult(scalar_one_value=make_storefront())],
                    get_result=commodity,
                )
                with self.assertRaises(BrokerStorefrontError) as ctx:
                    _run(
                        storefront_ops.upsert_storefront_commodity(
                            db,
                            storefront_id=5,
                            owner_user_id=10,
                            commodity_id=20,
                        )
                    )
                self.assertEqual(
                    ctx.exception.code, "unsupported_storefront_commodity"
                )
                self.assertEqual(ctx.exception.status_code, 400)
                self.assertEqual(db.flush_count, 0)

    def test_build_console_commodity_live_rows_uses_public_reference_prices(self):
        cfg = make_cfg(
            pricing_mode=StorefrontPricingMode.AUTO_MARKET,
            commodity=SimpleNamespace(id=9, name="امام"),
        )
        db = FakeAsyncDB([FakeExecuteResult(rows=[])])
        sidecar_doc = {
            "schema_version": 1,
            "generated_at_utc": pricing.iso_z(NOW_UTC),
            "items": [
                {
                    "commodity_code": "IMAM",
                    "settlement_term": "CASH",
                    "buy_offer": _signal(9_800_000, age=10),
                    "sell_offer": _signal(9_900_000, age=10),
                    "latest_trade": _signal(9_850_000, age=5),
                    "estimator": None,
                },
                {
                    "commodity_code": "IMAM",
                    "settlement_term": "TOMORROW",
                    "buy_offer": _signal(9_800_000, age=7200),
                    "sell_offer": _signal(9_900_000, age=7200),
                    "latest_trade": None,
                    "estimator": _estimator(anchor_age=7200),
                },
            ],
        }
        with patch.object(
            ops,
            "get_cached_storefront_estimator_quotes",
            return_value=sidecar_doc,
        ):
            live_rows = _run(
                ops.build_console_commodity_live_rows(
                    db,
                    storefront=make_storefront(),
                    configs=[cfg],
                    now=NOW_UTC,
                )
            )
        rows = {row["settlement_type"]: row for row in live_rows[9]}
        self.assertEqual(set(rows), {"cash", "tomorrow", "day_after"})
        self.assertEqual(rows["cash"]["title"], "نقد")
        self.assertEqual(rows["cash"]["pricing_source"], "market_offers")
        self.assertTrue(rows["cash"]["buy_available"])
        self.assertTrue(rows["cash"]["sell_available"])
        self.assertIsNotNone(rows["cash"]["buy_price_toman"])
        self.assertIsNotNone(rows["cash"]["sell_price_toman"])
        self.assertEqual(rows["tomorrow"]["pricing_source"], "unavailable")
        self.assertIsNone(rows["tomorrow"]["buy_price_toman"])
        self.assertFalse(rows["tomorrow"]["buy_available"])
        self.assertEqual(rows["day_after"]["title"], "پس‌فردا")
        for row in rows.values():
            self.assertEqual(
                set(row),
                {
                    "settlement_type",
                    "title",
                    "label",
                    "buy_price_toman",
                    "sell_price_toman",
                    "buy_available",
                    "sell_available",
                    "pricing_source",
                    "pricing_regime",
                    "auto_buy_price_toman",
                    "auto_sell_price_toman",
                    "manual_buy_price_toman",
                    "manual_sell_price_toman",
                    "is_manual_override",
                    "is_visible_to_customers",
                },
            )
            self.assertNotIn("commission", json.dumps(row, ensure_ascii=False).lower())
            self.assertNotIn("base_reference_price_toman", row)


if __name__ == "__main__":
    unittest.main()

