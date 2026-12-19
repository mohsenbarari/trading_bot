"""Stage A tests: per-settlement manual overrides and extended storefront catalog."""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from decimal import Decimal
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from api.routers import broker_console
from core.services import broker_storefront_customer_ops as ops
from core.services import broker_storefront_ops as storefront_ops
from core.services.broker_storefront_service import BrokerStorefrontError
from core.market_intelligence.v33_brain.clock_calendar import TEHRAN_TZ
from models.broker_storefront import (
    BrokerStorefrontCommodity,
    StorefrontPricingMode,
    StorefrontSpreadType,
)


_MISSING = object()
NOW_UTC = datetime(2026, 12, 17, 12, 0, tzinfo=timezone.utc)
TEHRAN_AFTER_CUTOFF = datetime(2026, 12, 17, 15, 30, tzinfo=TEHRAN_TZ)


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

    async def execute(self, stmt):
        self.executed_statements.append(stmt)
        if not self.execute_results:
            raise AssertionError("Unexpected execute() call")
        return self.execute_results.pop(0)

    async def get(self, model, pk):
        return self.get_result

    def add(self, obj):
        self.added.append(obj)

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
        "settlement_prices_toman": {},
        "min_quantity": None,
        "max_quantity": None,
        "commodity": SimpleNamespace(id=9, name="امام"),
    }
    data.update(overrides)
    return SimpleNamespace(**data)


def _reference_matrix():
    return {
        9: {
            "cash": {
                "buy_base_toman": 20_000_000,
                "sell_base_toman": 19_000_000,
                "source": "market_offers",
                "regime": "direct_offers",
            },
            "tomorrow": {
                "buy_base_toman": 20_000_000,
                "sell_base_toman": 19_000_000,
                "source": "market_offers",
                "regime": "direct_offers",
            },
            "day_after": {
                "buy_base_toman": None,
                "sell_base_toman": None,
                "source": "unavailable",
                "regime": "unavailable",
            },
        }
    }


class SettlementPriceNormalizeTests(unittest.TestCase):
    def test_normalize_valid_and_auto_entries(self):
        normalized = storefront_ops.normalize_settlement_prices_toman(
            {
                "cash": {"buy_toman": "۱۰۰۰۰۰۰۰", "sell_toman": 9_000_000},
                "tomorrow": None,
                "day_after": {"buy_toman": " ", "sell_toman": None},
            }
        )
        self.assertEqual(
            normalized,
            {"cash": {"buy_toman": 10_000_000, "sell_toman": 9_000_000}},
        )
        self.assertEqual(storefront_ops.normalize_settlement_prices_toman(None), {})
        self.assertEqual(storefront_ops.normalize_settlement_prices_toman({}), {})
        self.assertEqual(
            storefront_ops.normalize_settlement_prices_toman(
                {
                    "cash": {"buy_toman": None, "sell_toman": ""},
                    "tomorrow": {"buy_toman": "", "sell_toman": " "},
                    "day_after": None,
                }
            ),
            {},
        )

    def test_normalize_rejects_invalid_structures_and_settlement_keys(self):
        for raw, expected_detail in (
            (["cash"], "ساختار قیمت‌های تابلو نامعتبر است."),
            ("bad", "ساختار قیمت‌های تابلو نامعتبر است."),
            ({"cash": ["buy"]}, "ساختار قیمت تسویه نامعتبر است."),
            (
                {"spot": {"buy_toman": 1, "sell_toman": 1}},
                "نوع تسویه قیمت تابلو نامعتبر است.",
            ),
        ):
            with self.subTest(raw=raw):
                with self.assertRaises(BrokerStorefrontError) as ctx:
                    storefront_ops.normalize_settlement_prices_toman(raw)
                self.assertEqual(ctx.exception.code, "invalid_settlement_prices")
                self.assertEqual(ctx.exception.detail, expected_detail)

    def test_normalize_rejects_single_sided_and_inverted_prices(self):
        for raw in (
            {"cash": {"buy_toman": 10_000_000, "sell_toman": None}},
            {"cash": {"buy_toman": "", "sell_toman": 9_000_000}},
        ):
            with self.subTest(raw=raw):
                with self.assertRaises(BrokerStorefrontError) as ctx:
                    storefront_ops.normalize_settlement_prices_toman(raw)
                self.assertEqual(ctx.exception.code, "manual_prices_required")
                self.assertEqual(
                    ctx.exception.detail,
                    "برای ثبت قیمت دستی هر ردیف تسویه، هر دو قیمت خرید و فروش الزامی است.",
                )

        with self.assertRaises(BrokerStorefrontError) as ctx:
            storefront_ops.normalize_settlement_prices_toman(
                {"cash": {"buy_toman": 9_000_000, "sell_toman": 10_000_000}}
            )
        self.assertEqual(ctx.exception.code, "manual_buy_below_sell")
        self.assertEqual(
            ctx.exception.detail,
            "قیمت خرید مشتری از شما نمی‌تواند از قیمت فروش مشتری کمتر باشد.",
        )


class SettlementOverridePricingTests(unittest.TestCase):
    def test_board_override_precedes_auto_with_customer_commission(self):
        storefront = make_storefront()
        customer = make_customer(
            commodity_commissions_toman={"9": 200_000},
            commission_rate=Decimal("2.00"),
        )
        cfg = make_cfg(
            pricing_mode=StorefrontPricingMode.AUTO_MARKET,
            settlement_prices_toman={
                "tomorrow": {"buy_toman": 10_000_000, "sell_toman": 9_000_000}
            },
        )
        db = FakeAsyncDB([FakeExecuteResult(values=[cfg])])
        with patch.object(
            ops,
            "load_live_market_reference_matrix",
            AsyncMock(return_value=_reference_matrix()),
        ):
            board = _run(
                ops.build_storefront_price_board(
                    db,
                    storefront=storefront,
                    customer=customer,
                    now=NOW_UTC,
                )
            )
        rows = {row["settlement_type"]: row for row in board["items"][0]["rows"]}
        # BUY: 10,000,000 + 200,000 = 10,200,000 ; SELL: 9,000,000 - 200,000 = 8,800,000
        self.assertEqual(rows["tomorrow"]["buy_price_toman"], 10_200_000)
        self.assertEqual(rows["tomorrow"]["sell_price_toman"], 8_800_000)
        self.assertEqual(rows["tomorrow"]["pricing_source"], "manual")
        self.assertEqual(rows["tomorrow"]["pricing_regime"], "manual")
        # Non-overridden cash row keeps the live reference + customer commission.
        self.assertEqual(rows["cash"]["buy_price_toman"], 20_200_000)
        self.assertEqual(rows["cash"]["sell_price_toman"], 18_800_000)
        self.assertEqual(rows["cash"]["pricing_source"], "market_offers")
        self.assertEqual(rows["cash"]["pricing_regime"], "direct_offers")

        legacy_customer = make_customer(commission_rate=Decimal("2.00"))
        legacy_db = FakeAsyncDB([FakeExecuteResult(values=[cfg])])
        with patch.object(
            ops,
            "load_live_market_reference_matrix",
            AsyncMock(return_value=_reference_matrix()),
        ):
            legacy_board = _run(
                ops.build_storefront_price_board(
                    legacy_db,
                    storefront=storefront,
                    customer=legacy_customer,
                    now=NOW_UTC,
                )
            )
        legacy_rows = {
            row["settlement_type"]: row for row in legacy_board["items"][0]["rows"]
        }
        self.assertEqual(legacy_rows["tomorrow"]["buy_price_toman"], 10_000_000)
        self.assertEqual(legacy_rows["tomorrow"]["sell_price_toman"], 9_000_000)
        self.assertEqual(legacy_rows["cash"]["buy_price_toman"], 20_000_000)
        self.assertEqual(legacy_rows["cash"]["sell_price_toman"], 19_000_000)

    def test_place_order_override_precedes_auto_and_applies_commission(self):
        storefront = make_storefront(default_commissions_toman={"9": 100_000})
        customer = make_customer()
        cfg = make_cfg(
            pricing_mode=StorefrontPricingMode.AUTO_MARKET,
            settlement_prices_toman={
                "tomorrow": {"buy_toman": 10_000_000, "sell_toman": 9_000_000}
            },
        )
        auto_matrix = {
            9: {
                "tomorrow": {
                    "buy_base_toman": 50_000_000,
                    "sell_base_toman": 49_000_000,
                    "source": "market_offers",
                    "regime": "direct_offers",
                }
            }
        }
        with patch.object(
            ops,
            "load_live_market_reference_matrix",
            AsyncMock(return_value=auto_matrix),
        ):
            buy_order, created = _run(
                ops.place_customer_order(
                    FakeAsyncDB(
                        [
                            FakeExecuteResult(scalar_one_value=customer),
                            FakeExecuteResult(scalar_one_value=cfg),
                        ]
                    ),
                    storefront=storefront,
                    customer=customer,
                    commodity_id=9,
                    side="buy",
                    quantity="1.000",
                    settlement_type="tomorrow",
                    now=NOW_UTC,
                )
            )
            sell_order, _ = _run(
                ops.place_customer_order(
                    FakeAsyncDB(
                        [
                            FakeExecuteResult(scalar_one_value=customer),
                            FakeExecuteResult(scalar_one_value=cfg),
                        ]
                    ),
                    storefront=storefront,
                    customer=customer,
                    commodity_id=9,
                    side="sell",
                    quantity="1.000",
                    settlement_type="tomorrow",
                    now=NOW_UTC,
                )
            )
        self.assertTrue(created)
        self.assertEqual(buy_order.base_reference_price_toman, 10_000_000)
        self.assertEqual(buy_order.quoted_price_toman, 10_100_000)
        self.assertEqual(buy_order.commission_amount_toman_snapshot, 100_000)
        self.assertEqual(sell_order.base_reference_price_toman, 9_000_000)
        self.assertEqual(sell_order.quoted_price_toman, 8_900_000)
        self.assertEqual(sell_order.commission_amount_toman_snapshot, 100_000)


    def test_clearing_override_reverts_to_auto_quote(self):
        storefront = make_storefront()
        override_cfg = make_cfg(
            pricing_mode=StorefrontPricingMode.AUTO_MARKET,
            settlement_prices_toman={
                "tomorrow": {"buy_toman": 10_000_000, "sell_toman": 9_000_000}
            },
        )
        cleared_cfg = make_cfg(
            pricing_mode=StorefrontPricingMode.AUTO_MARKET,
            settlement_prices_toman={},
        )
        with patch.object(
            ops,
            "load_live_market_reference_matrix",
            AsyncMock(return_value=_reference_matrix()),
        ):
            override_board = _run(
                ops.build_storefront_price_board(
                    FakeAsyncDB([FakeExecuteResult(values=[override_cfg])]),
                    storefront=storefront,
                    now=NOW_UTC,
                )
            )
            cleared_board = _run(
                ops.build_storefront_price_board(
                    FakeAsyncDB([FakeExecuteResult(values=[cleared_cfg])]),
                    storefront=storefront,
                    now=NOW_UTC,
                )
            )
        override_rows = {
            row["settlement_type"]: row
            for row in override_board["items"][0]["rows"]
        }
        cleared_rows = {
            row["settlement_type"]: row for row in cleared_board["items"][0]["rows"]
        }
        self.assertEqual(override_rows["tomorrow"]["buy_price_toman"], 10_000_000)
        self.assertEqual(override_rows["tomorrow"]["pricing_source"], "manual")
        self.assertEqual(cleared_rows["tomorrow"]["buy_price_toman"], 20_000_000)
        self.assertEqual(cleared_rows["tomorrow"]["sell_price_toman"], 19_000_000)
        self.assertEqual(cleared_rows["tomorrow"]["pricing_source"], "market_offers")
        self.assertEqual(cleared_rows["tomorrow"]["pricing_regime"], "direct_offers")


class ConsoleLiveRowsTests(unittest.TestCase):
    def test_console_always_returns_three_rows_and_board_still_hides_cash(self):
        storefront = make_storefront(cash_cutoff_time="15:00")
        cfg = make_cfg(
            pricing_mode=StorefrontPricingMode.AUTO_MARKET,
            settlement_prices_toman={
                "tomorrow": {"buy_toman": 10_000_000, "sell_toman": 9_000_000}
            },
            commodity=SimpleNamespace(id=9, name="امام"),
        )
        with patch.object(
            ops,
            "load_live_market_reference_matrix",
            AsyncMock(return_value=_reference_matrix()),
        ):
            live_rows = _run(
                ops.build_console_commodity_live_rows(
                    FakeAsyncDB([]),
                    storefront=storefront,
                    configs=[cfg],
                    now=TEHRAN_AFTER_CUTOFF,
                )
            )
            board = _run(
                ops.build_storefront_price_board(
                    FakeAsyncDB([FakeExecuteResult(values=[cfg])]),
                    storefront=storefront,
                    now=TEHRAN_AFTER_CUTOFF,
                )
            )
        rows = live_rows[9]
        self.assertEqual(
            [row["settlement_type"] for row in rows],
            ["cash", "tomorrow", "day_after"],
        )
        by_key = {row["settlement_type"]: row for row in rows}
        self.assertFalse(by_key["cash"]["is_visible_to_customers"])
        self.assertTrue(by_key["tomorrow"]["is_visible_to_customers"])
        self.assertTrue(by_key["day_after"]["is_visible_to_customers"])
        # Cash still carries auto pricing/effective quote in the console.
        self.assertEqual(by_key["cash"]["auto_buy_price_toman"], 20_000_000)
        self.assertEqual(by_key["cash"]["auto_sell_price_toman"], 19_000_000)
        self.assertEqual(by_key["cash"]["buy_price_toman"], 20_000_000)
        self.assertIsNone(by_key["cash"]["manual_buy_price_toman"])
        self.assertIsNone(by_key["cash"]["manual_sell_price_toman"])
        self.assertFalse(by_key["cash"]["is_manual_override"])
        # Tomorrow override is exposed alongside auto and effective prices.
        self.assertEqual(by_key["tomorrow"]["auto_buy_price_toman"], 20_000_000)
        self.assertEqual(by_key["tomorrow"]["auto_sell_price_toman"], 19_000_000)
        self.assertEqual(by_key["tomorrow"]["manual_buy_price_toman"], 10_000_000)
        self.assertEqual(by_key["tomorrow"]["manual_sell_price_toman"], 9_000_000)
        self.assertEqual(by_key["tomorrow"]["buy_price_toman"], 10_000_000)
        self.assertEqual(by_key["tomorrow"]["sell_price_toman"], 9_000_000)
        self.assertTrue(by_key["tomorrow"]["is_manual_override"])
        self.assertEqual(by_key["tomorrow"]["pricing_source"], "manual")
        self.assertEqual(by_key["tomorrow"]["pricing_regime"], "manual")
        for row in rows:
            self.assertIn("auto_buy_price_toman", row)
            self.assertIn("auto_sell_price_toman", row)
            self.assertIn("manual_buy_price_toman", row)
            self.assertIn("manual_sell_price_toman", row)
            self.assertIn("is_manual_override", row)
            self.assertIn("is_visible_to_customers", row)

        # Customer-facing board still hides cash after the cutoff.
        board_row_keys = [
            row["settlement_type"] for row in board["items"][0]["rows"]
        ]
        self.assertEqual(board_row_keys, ["tomorrow", "day_after"])
        self.assertNotIn("cash", board_row_keys)


    def test_non_auto_commodity_auto_prices_are_none(self):
        storefront = make_storefront()
        cfg = make_cfg(
            pricing_mode=StorefrontPricingMode.MANUAL,
            manual_buy_price_toman=10_000_000,
            manual_sell_price_toman=9_000_000,
            commodity=SimpleNamespace(id=30, name="پک تمام"),
        )
        matrix = {
            9: {
                "cash": {
                    "buy_base_toman": 20_000_000,
                    "sell_base_toman": 19_000_000,
                    "source": "market_offers",
                    "regime": "direct_offers",
                },
                "tomorrow": {
                    "buy_base_toman": 20_000_000,
                    "sell_base_toman": 19_000_000,
                    "source": "market_offers",
                    "regime": "direct_offers",
                },
                "day_after": {
                    "buy_base_toman": None,
                    "sell_base_toman": None,
                    "source": "unavailable",
                    "regime": "unavailable",
                },
            }
        }
        with patch.object(
            ops,
            "load_live_market_reference_matrix",
            AsyncMock(return_value=matrix),
        ):
            live_rows = _run(
                ops.build_console_commodity_live_rows(
                    FakeAsyncDB([]),
                    storefront=storefront,
                    configs=[cfg],
                    now=NOW_UTC,
                )
            )
        for row in live_rows[9]:
            self.assertIsNone(row["auto_buy_price_toman"])
            self.assertIsNone(row["auto_sell_price_toman"])
            self.assertEqual(row["buy_price_toman"], 10_000_000)
            self.assertEqual(row["sell_price_toman"], 9_000_000)


class CatalogTests(unittest.TestCase):
    def test_catalog_orders_estimator_first_then_non_excluded_others(self):
        catalog = [
            SimpleNamespace(id=20, name="یک گرمی"),
            SimpleNamespace(id=19, name="ربع بهار"),
            SimpleNamespace(id=18, name="نيم بهار"),
            SimpleNamespace(id=17, name="بهار"),
            SimpleNamespace(id=16, name="امام"),
            SimpleNamespace(id=21, name="نیم تاریخ پایین"),
            SimpleNamespace(id=22, name="ربع تاریخ پایین"),
            SimpleNamespace(id=10, name="پک تمام"),
            SimpleNamespace(id=8, name="پک نیم"),
        ]
        db = FakeAsyncDB([FakeExecuteResult(values=catalog)])
        ordered = _run(storefront_ops.list_storefront_catalog_commodities(db))
        self.assertEqual(
            [int(item.id) for item in ordered],
            [16, 17, 18, 19, 20, 8, 10],
        )
        names = [item.name for item in ordered]
        self.assertNotIn("نیم تاریخ پایین", names)
        self.assertNotIn("ربع تاریخ پایین", names)

    def test_is_auto_priced_commodity_and_api_serializers(self):
        self.assertTrue(storefront_ops.is_auto_priced_storefront_commodity("امام"))
        self.assertTrue(storefront_ops.is_auto_priced_storefront_commodity("نيم بهار"))
        self.assertTrue(storefront_ops.is_auto_priced_storefront_commodity(" یک گرمی "))
        self.assertFalse(storefront_ops.is_auto_priced_storefront_commodity("پک تمام"))
        self.assertFalse(
            storefront_ops.is_auto_priced_storefront_commodity("نیم تاریخ پایین")
        )
        self.assertFalse(storefront_ops.is_auto_priced_storefront_commodity(None))

        auto_row = SimpleNamespace(
            id=1,
            storefront_id=5,
            commodity_id=16,
            display_name=None,
            display_order=0,
            is_enabled=True,
            pricing_mode=StorefrontPricingMode.AUTO_MARKET,
            spread_type=StorefrontSpreadType.FIXED_TOMAN,
            buy_spread_value=Decimal("0"),
            sell_spread_value=Decimal("0"),
            manual_buy_price_toman=None,
            manual_sell_price_toman=None,
            settlement_prices_toman={
                "cash": {"buy_toman": 10_000_000, "sell_toman": 9_000_000}
            },
            min_quantity=None,
            max_quantity=None,
            commodity=SimpleNamespace(id=16, name="امام"),
        )
        serialized_auto = broker_console._serialize_commodity(auto_row)
        self.assertTrue(serialized_auto["has_auto_pricing"])
        self.assertEqual(
            serialized_auto["settlement_prices_toman"],
            {"cash": {"buy_toman": 10_000_000, "sell_toman": 9_000_000}},
        )

        pack_row = SimpleNamespace(
            id=2,
            storefront_id=5,
            commodity_id=10,
            display_name=None,
            display_order=1,
            is_enabled=True,
            pricing_mode=StorefrontPricingMode.MANUAL,
            spread_type=StorefrontSpreadType.FIXED_TOMAN,
            buy_spread_value=Decimal("0"),
            sell_spread_value=Decimal("0"),
            manual_buy_price_toman=10_000_000,
            manual_sell_price_toman=9_000_000,
            settlement_prices_toman={},
            min_quantity=None,
            max_quantity=None,
            commodity=SimpleNamespace(id=10, name="پک تمام"),
        )
        serialized_pack = broker_console._serialize_commodity(pack_row)
        self.assertFalse(serialized_pack["has_auto_pricing"])
        self.assertEqual(serialized_pack["settlement_prices_toman"], {})

        with patch.object(
            broker_console,
            "list_storefront_catalog_commodities",
            AsyncMock(
                return_value=[
                    SimpleNamespace(id=16, name="امام"),
                    SimpleNamespace(id=10, name="پک تمام"),
                ]
            ),
        ):
            catalog_payload = _run(
                broker_console.get_commodity_catalog(
                    current_user=SimpleNamespace(id=10),
                    db=FakeAsyncDB([]),
                )
            )
        self.assertEqual(
            catalog_payload,
            [
                {"id": 16, "name": "امام", "has_auto_pricing": True},
                {"id": 10, "name": "پک تمام", "has_auto_pricing": False},
            ],
        )


class SettlementPriceUpsertTests(unittest.TestCase):
    def test_manual_enabled_row_accepts_non_empty_settlement_prices(self):
        storefront = make_storefront()
        commodity = SimpleNamespace(id=9, name="امام")
        db = FakeAsyncDB(
            [
                FakeExecuteResult(scalar_one_value=storefront),
                FakeExecuteResult(scalar_one_value=None),
            ],
            get_result=commodity,
        )
        row = _run(
            storefront_ops.upsert_storefront_commodity(
                db,
                storefront_id=5,
                owner_user_id=10,
                commodity_id=9,
                pricing_mode=StorefrontPricingMode.MANUAL,
                settlement_prices_toman={
                    "cash": {"buy_toman": 10_000_000, "sell_toman": 9_000_000}
                },
            )
        )
        self.assertIsInstance(row, BrokerStorefrontCommodity)
        self.assertEqual(
            row.settlement_prices_toman,
            {"cash": {"buy_toman": 10_000_000, "sell_toman": 9_000_000}},
        )

        empty_db = FakeAsyncDB(
            [
                FakeExecuteResult(scalar_one_value=storefront),
                FakeExecuteResult(scalar_one_value=None),
            ],
            get_result=commodity,
        )
        with self.assertRaises(BrokerStorefrontError) as ctx:
            _run(
                storefront_ops.upsert_storefront_commodity(
                    empty_db,
                    storefront_id=5,
                    owner_user_id=10,
                    commodity_id=9,
                    pricing_mode=StorefrontPricingMode.MANUAL,
                    settlement_prices_toman={},
                )
            )
        self.assertEqual(ctx.exception.code, "manual_prices_required")

    def test_upsert_clears_and_preserves_settlement_prices(self):
        storefront = make_storefront()
        commodity = SimpleNamespace(id=9, name="امام")
        existing = SimpleNamespace(
            id=11,
            storefront_id=5,
            commodity_id=9,
            display_name=None,
            display_order=0,
            is_enabled=True,
            pricing_mode=StorefrontPricingMode.AUTO_MARKET,
            spread_type=StorefrontSpreadType.FIXED_TOMAN,
            buy_spread_value=Decimal("0"),
            sell_spread_value=Decimal("0"),
            manual_buy_price_toman=None,
            manual_sell_price_toman=None,
            settlement_prices_toman={
                "cash": {"buy_toman": 10_000_000, "sell_toman": 9_000_000}
            },
            min_quantity=None,
            max_quantity=None,
        )
        preserved_db = FakeAsyncDB(
            [
                FakeExecuteResult(scalar_one_value=storefront),
                FakeExecuteResult(scalar_one_value=existing),
            ],
            get_result=commodity,
        )
        _run(
            storefront_ops.upsert_storefront_commodity(
                preserved_db,
                storefront_id=5,
                owner_user_id=10,
                commodity_id=9,
                pricing_mode=StorefrontPricingMode.AUTO_MARKET,
            )
        )
        self.assertEqual(
            existing.settlement_prices_toman,
            {"cash": {"buy_toman": 10_000_000, "sell_toman": 9_000_000}},
        )

        cleared_db = FakeAsyncDB(
            [
                FakeExecuteResult(scalar_one_value=storefront),
                FakeExecuteResult(scalar_one_value=existing),
            ],
            get_result=commodity,
        )
        _run(
            storefront_ops.upsert_storefront_commodity(
                cleared_db,
                storefront_id=5,
                owner_user_id=10,
                commodity_id=9,
                pricing_mode=StorefrontPricingMode.AUTO_MARKET,
                settlement_prices_toman=None,
            )
        )
        self.assertEqual(existing.settlement_prices_toman, {})


class ConsoleRoutePayloadTests(unittest.TestCase):
    def test_put_commodity_passes_settlement_prices_only_when_provided(self):
        storefront = make_storefront()
        row = make_cfg(
            commodity=SimpleNamespace(id=9, name="امام"),
        )
        db = FakeAsyncDB([])
        with patch.object(
            broker_console,
            "get_storefront_by_owner",
            AsyncMock(return_value=storefront),
        ), patch.object(
            broker_console,
            "upsert_storefront_commodity",
            AsyncMock(return_value=row),
        ) as upsert_mock, patch.object(
            broker_console,
            "build_console_commodity_live_rows",
            AsyncMock(return_value={}),
        ), patch.object(broker_console, "_publish_board_updated"):
            _run(
                broker_console.put_storefront_commodity(
                    commodity_id=9,
                    payload=broker_console.CommodityUpsertRequest(),
                    current_user=SimpleNamespace(id=10),
                    db=db,
                )
            )
        first_kwargs = upsert_mock.await_args.kwargs
        self.assertNotIn("settlement_prices_toman", first_kwargs)

        with patch.object(
            broker_console,
            "get_storefront_by_owner",
            AsyncMock(return_value=storefront),
        ), patch.object(
            broker_console,
            "upsert_storefront_commodity",
            AsyncMock(return_value=row),
        ) as upsert_mock, patch.object(
            broker_console,
            "build_console_commodity_live_rows",
            AsyncMock(return_value={}),
        ), patch.object(broker_console, "_publish_board_updated"):
            _run(
                broker_console.put_storefront_commodity(
                    commodity_id=9,
                    payload=broker_console.CommodityUpsertRequest(
                        settlement_prices_toman={
                            "cash": {"buy_toman": 10_000_000, "sell_toman": 9_000_000}
                        }
                    ),
                    current_user=SimpleNamespace(id=10),
                    db=db,
                )
            )
        second_kwargs = upsert_mock.await_args.kwargs
        self.assertEqual(
            second_kwargs["settlement_prices_toman"],
            {"cash": {"buy_toman": 10_000_000, "sell_toman": 9_000_000}},
        )


if __name__ == "__main__":
    unittest.main()

