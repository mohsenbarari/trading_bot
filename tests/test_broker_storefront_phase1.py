from __future__ import annotations

from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

import sqlalchemy as sa
from sqlalchemy import MetaData, Table, Column, Integer, create_engine, event
from sqlalchemy.exc import IntegrityError

from core.config import Settings
from core.enums import UserAccountStatus
from core.services import broker_storefront_service as svc
from core.services.broker_storefront_service import (
    BrokerCustomerConflictError,
    BrokerCustomerValidationError,
    BrokerStorefrontError,
    DEFAULT_BRAND_PRIMARY_COLOR,
    RESERVED_SUBDOMAINS,
    SUBDOMAIN_LOCKED_WITH_CUSTOMERS_MESSAGE,
    StorefrontPermissionError,
    StorefrontPricingError,
    SubdomainLockedError,
    SubdomainUnavailableError,
    SubdomainValidationError,
    build_storefront_url,
    calculate_order_total_toman,
    calculate_storefront_quote_price_toman,
    check_subdomain_availability,
    check_user_storefront_eligibility,
    create_broker_customer,
    create_broker_storefront,
    extract_subdomain_from_host,
    generate_broker_order_public_id,
    normalize_and_validate_brand_name,
    normalize_and_validate_hex_color,
    normalize_and_validate_subdomain,
    normalize_commission_rate,
    normalize_iran_mobile_number,
    normalize_trade_quantity,
    soft_delete_broker_customer,
    update_broker_storefront,
    validate_quantity_bounds,
)
from models.broker_storefront import (
    BrokerChatMessage,
    BrokerCustomer,
    BrokerOrder,
    BrokerOrderSide,
    BrokerStorefront,
    BrokerStorefrontCommodity,
    StorefrontOrderApprovalMode,
    StorefrontSpreadType,
)
from models.user import UserRole


REPO_ROOT = Path(__file__).resolve().parents[1]


class FakeScalarResult:
    def __init__(self, values):
        self._values = list(values)

    def all(self):
        return self._values

    def first(self):
        return self._values[0] if self._values else None


class FakeExecuteResult:
    def __init__(self, values=None, scalar_one_value=None):
        self._values = list(values or [])
        self._scalar_one_value = scalar_one_value

    def scalars(self):
        return FakeScalarResult(self._values)

    def scalar_one(self):
        return self._scalar_one_value

    def scalar_one_or_none(self):
        return self._scalar_one_value


class FakeAsyncDB:
    def __init__(self, execute_results=None):
        self.execute_results = list(execute_results or [])
        self.executed_statements = []
        self.added = []
        self._next_id = 100

    async def execute(self, stmt):
        self.executed_statements.append(stmt)
        if not self.execute_results:
            raise AssertionError("Unexpected execute() call")
        return self.execute_results.pop(0)

    def add(self, obj):
        self.added.append(obj)

    async def flush(self):
        for obj in self.added:
            if getattr(obj, "id", None) is None:
                self._next_id += 1
                obj.id = self._next_id


def _make_user(
    *,
    user_id: int = 10,
    role: UserRole = UserRole.STANDARD,
    account_status: UserAccountStatus = UserAccountStatus.ACTIVE,
    is_deleted: bool = False,
    can_use_storefront: bool = True,
):
    return SimpleNamespace(
        id=user_id,
        role=role,
        account_status=account_status,
        is_deleted=is_deleted,
        can_use_storefront=can_use_storefront,
    )


class StorefrontValidationAndFuzzTests(unittest.TestCase):
    def test_subdomain_valid_slugs_and_normalization(self):
        self.assertEqual(normalize_and_validate_subdomain("ali-gold"), "ali-gold")
        self.assertEqual(normalize_and_validate_subdomain("  ALI-Gold-1  "), "ali-gold-1")
        self.assertEqual(normalize_and_validate_subdomain("a1b"), "a1b")
        max_len = "a" * 32
        self.assertEqual(normalize_and_validate_subdomain(max_len), max_len)
        self.assertEqual(build_storefront_url("Ali-Gold"), "https://ali-gold.talahub.net")

    def test_subdomain_adversarial_inputs_rejected(self):
        bad_inputs = [
            None,
            True,
            False,
            12345,
            "",
            "ab",
            "a" * 33,
            "-ali",
            "ali-",
            "ali--gold",
            "xn--bcher-kva",
            "ali gold",
            "ali.gold",
            "ali_gold",
            "علی",
            "ali🔥",
            "ali\x00",
            "ali\ngold",
            "<script>",
        ]
        for raw in bad_inputs:
            with self.subTest(raw=raw):
                with self.assertRaises(SubdomainValidationError):
                    normalize_and_validate_subdomain(raw)

    def test_reserved_subdomains_blocked(self):
        for reserved in ("www", "api", "admin", "talahub", "tala", "gold", "bot", "panel", "ws"):
            self.assertIn(reserved, RESERVED_SUBDOMAINS)
            with self.subTest(reserved=reserved):
                with self.assertRaises(SubdomainValidationError) as ctx:
                    normalize_and_validate_subdomain(reserved)
                self.assertEqual(ctx.exception.code, "subdomain_reserved")

    def test_host_extraction_strictness(self):
        self.assertEqual(extract_subdomain_from_host("ali.talahub.net"), "ali")
        self.assertEqual(extract_subdomain_from_host("ALI.TALAHUB.NET:443"), "ali")
        self.assertEqual(extract_subdomain_from_host("ali-gold.talahub.net."), "ali-gold")
        for non_tenant in (
            None,
            "",
            "talahub.net",
            "talahub.net:443",
            "www.talahub.net",
            "api.talahub.net",
            "a.b.talahub.net",
            "ali.not-talahub.net",
            "talahub.net.evil.com",
            "coin.gold-trade.ir",
            "ali.talahub.net\nX-Evil: 1",
        ):
            with self.subTest(host=non_tenant):
                self.assertIsNone(extract_subdomain_from_host(non_tenant))

    def test_brand_name_and_hex_color_validation(self):
        self.assertEqual(normalize_and_validate_brand_name("  طلای   علی  "), "طلای علی")
        self.assertEqual(normalize_and_validate_hex_color(None), DEFAULT_BRAND_PRIMARY_COLOR)
        self.assertEqual(normalize_and_validate_hex_color(" #1a2b3c "), "#1A2B3C")
        self.assertEqual(normalize_and_validate_hex_color("#123456"), "#123456")

        for bad_brand in (None, True, "", "a", "x" * 81, "<script>alert(1)</script>", "bad\x00name"):
            with self.subTest(bad_brand=bad_brand):
                with self.assertRaises(BrokerStorefrontError):
                    normalize_and_validate_brand_name(bad_brand)

        for bad_color in (True, 123, "#fff", "123456", "#12345G", "#123456;background:red", "red"):
            with self.subTest(bad_color=bad_color):
                with self.assertRaises(BrokerStorefrontError):
                    normalize_and_validate_hex_color(bad_color)

    def test_iran_mobile_normalization_fuzzing(self):
        self.assertEqual(normalize_iran_mobile_number("09123456789"), "09123456789")
        self.assertEqual(normalize_iran_mobile_number("۰۹۱۲۳۴۵۶۷۸۹"), "09123456789")
        self.assertEqual(normalize_iran_mobile_number("٠٩١٢٣٤٥٦٧٨٩"), "09123456789")
        self.assertEqual(normalize_iran_mobile_number("+98 912-345-6789"), "09123456789")
        self.assertEqual(normalize_iran_mobile_number("00989123456789"), "09123456789")
        self.assertEqual(normalize_iran_mobile_number("989123456789"), "09123456789")

        for bad_mobile in (None, True, 9123456789, "", "0912345678", "091234567890", "08123456789", "0912abc6789", "09123456789\n"):
            with self.subTest(bad_mobile=bad_mobile):
                with self.assertRaises(BrokerCustomerValidationError):
                    normalize_iran_mobile_number(bad_mobile)

    def test_pricing_and_commission_symmetry_and_edge_cases(self):
        base = 50_000_000
        # Fixed Toman spread + commission: BUY >= base >= SELL and BUY >= SELL
        buy_fixed = calculate_storefront_quote_price_toman(
            base_price_toman=base,
            side=BrokerOrderSide.BUY,
            spread_type=StorefrontSpreadType.FIXED_TOMAN,
            spread_value=Decimal("100000"),
            commission_rate=Decimal("0.50"),
        )
        sell_fixed = calculate_storefront_quote_price_toman(
            base_price_toman=base,
            side=BrokerOrderSide.SELL,
            spread_type=StorefrontSpreadType.FIXED_TOMAN,
            spread_value=Decimal("100000"),
            commission_rate=Decimal("0.50"),
        )
        self.assertEqual(buy_fixed, 50_350_000)
        self.assertEqual(sell_fixed, 49_650_000)
        self.assertGreaterEqual(buy_fixed, base)
        self.assertLessEqual(sell_fixed, base)
        self.assertGreaterEqual(buy_fixed, sell_fixed)

        # Percent spread ceiling/floor rounding on 1,000 Toman units
        buy_pct = calculate_storefront_quote_price_toman(
            base_price_toman=50_000_100,
            side="buy",
            spread_type="percent",
            spread_value=Decimal("0.20"),
            commission_rate=Decimal("0.10"),
        )
        sell_pct = calculate_storefront_quote_price_toman(
            base_price_toman=50_000_100,
            side="sell",
            spread_type="percent",
            spread_value=Decimal("0.20"),
            commission_rate=Decimal("0.10"),
        )
        self.assertEqual(buy_pct % 1000, 0)
        self.assertEqual(sell_pct % 1000, 0)
        self.assertGreater(buy_pct, sell_pct)

        # Fractional molten gold quantity total Toman calculation
        self.assertEqual(
            calculate_order_total_toman(50_000_000, Decimal("4.608")),
            230_400_000,
        )
        self.assertEqual(
            calculate_order_total_toman(50_000_000, Decimal("2")),
            100_000_000,
        )

        # Invalid / adversarial inputs
        for bad_kwargs in (
            {"base_price_toman": 0, "side": "buy"},
            {"base_price_toman": -1000, "side": "buy"},
            {"base_price_toman": True, "side": "buy"},
            {"base_price_toman": 1000, "side": "buy", "spread_value": Decimal("NaN")},
            {"base_price_toman": 1000, "side": "buy", "spread_value": Decimal("Infinity")},
            {"base_price_toman": 1000, "side": "buy", "spread_value": Decimal("-1")},
            {"base_price_toman": 1000, "side": "buy", "spread_type": "percent", "spread_value": Decimal("25.01")},
            {"base_price_toman": 1000, "side": "buy", "commission_rate": Decimal("26")},
            {"base_price_toman": 1000, "side": "buy", "commission_rate": True},
            {"base_price_toman": 1000, "side": "sell", "spread_value": Decimal("1000")},
            {"base_price_toman": 1000, "side": "sell", "spread_value": Decimal("2000")},
        ):
            with self.subTest(bad_kwargs=bad_kwargs):
                with self.assertRaises(StorefrontPricingError):
                    calculate_storefront_quote_price_toman(**bad_kwargs)

    def test_quantity_bounds_and_order_public_id(self):
        self.assertEqual(normalize_trade_quantity("۲.۵", field_name="مقدار"), Decimal("2.500"))
        self.assertIsNone(normalize_trade_quantity("", field_name="حداقل", allow_none=True))
        with self.assertRaises(BrokerCustomerValidationError):
            normalize_trade_quantity(Decimal("0"), field_name="مقدار")
        with self.assertRaises(BrokerCustomerValidationError):
            normalize_trade_quantity(True, field_name="مقدار")
        with self.assertRaises(BrokerCustomerValidationError):
            validate_quantity_bounds(Decimal("5"), Decimal("4"))
        with self.assertRaises(BrokerCustomerValidationError):
            normalize_commission_rate("30")
        pub_id = generate_broker_order_public_id()
        self.assertRegex(pub_id, r"^TH-[0-9A-F]{12}$")

    def test_config_storefront_base_domain_validator(self):
        base_kwargs = dict(
            database_url="postgresql+asyncpg://u:p@localhost/db",
            sync_database_url="postgresql+psycopg2://u:p@localhost/db",
            postgres_db="db",
            postgres_user="u",
            postgres_password="p",
            frontend_url="https://coin.example.com",
            redis_url="redis://localhost:6379/0",
            jwt_secret_key="test-secret-key",
        )
        cfg = Settings(**base_kwargs, storefront_base_domain=" HTTPS://TalaHub.NET/ ")
        self.assertEqual(cfg.storefront_base_domain, "talahub.net")
        with self.assertRaises(Exception):
            Settings(**base_kwargs, storefront_base_domain="localhost")


class StorefrontAsyncLifecycleTests(unittest.IsolatedAsyncioTestCase):
    async def test_user_eligibility_matrix(self):
        db = FakeAsyncDB()
        with patch.object(svc, "is_user_accountant", AsyncMock(return_value=False)), patch.object(
            svc, "is_user_customer", AsyncMock(return_value=False)
        ):
            ok, reason = await check_user_storefront_eligibility(db, _make_user(role=UserRole.STANDARD))
            self.assertTrue(ok)
            self.assertIsNone(reason)

            ok_admin, _ = await check_user_storefront_eligibility(db, _make_user(role=UserRole.SUPER_ADMIN))
            self.assertTrue(ok_admin)

            ok_watch, reason_watch = await check_user_storefront_eligibility(db, _make_user(role=UserRole.WATCH))
            self.assertFalse(ok_watch)
            self.assertEqual(reason_watch, "role_not_allowed")

            ok_disabled, reason_disabled = await check_user_storefront_eligibility(
                db, _make_user(can_use_storefront=False)
            )
            self.assertFalse(ok_disabled)
            self.assertEqual(reason_disabled, "storefront_disabled_by_admin")

            ok_inactive, reason_inactive = await check_user_storefront_eligibility(
                db, _make_user(account_status=UserAccountStatus.INACTIVE)
            )
            self.assertFalse(ok_inactive)
            self.assertEqual(reason_inactive, "user_inactive")

            ok_deleted, reason_deleted = await check_user_storefront_eligibility(
                db, _make_user(is_deleted=True)
            )
            self.assertFalse(ok_deleted)
            self.assertEqual(reason_deleted, "user_deleted")

        with patch.object(svc, "is_user_accountant", AsyncMock(return_value=True)), patch.object(
            svc, "is_user_customer", AsyncMock(return_value=False)
        ):
            ok_acc, reason_acc = await check_user_storefront_eligibility(db, _make_user())
            self.assertFalse(ok_acc)
            self.assertEqual(reason_acc, "accountant_not_allowed")

        with patch.object(svc, "is_user_accountant", AsyncMock(return_value=False)), patch.object(
            svc, "is_user_customer", AsyncMock(return_value=True)
        ):
            ok_cust, reason_cust = await check_user_storefront_eligibility(db, _make_user())
            self.assertFalse(ok_cust)
            self.assertEqual(reason_cust, "platform_customer_not_allowed")

    async def test_subdomain_availability_checks(self):
        # Free subdomain
        db_free = FakeAsyncDB([FakeExecuteResult(scalar_one_value=None)])
        res_free = await check_subdomain_availability(db_free, "Ali-Gold")
        self.assertTrue(res_free.valid)
        self.assertTrue(res_free.available)
        self.assertEqual(res_free.normalized, "ali-gold")
        self.assertEqual(res_free.full_url, "https://ali-gold.talahub.net")

        # Taken subdomain
        db_taken = FakeAsyncDB([FakeExecuteResult(scalar_one_value=42)])
        res_taken = await check_subdomain_availability(db_taken, "ali-gold")
        self.assertTrue(res_taken.valid)
        self.assertFalse(res_taken.available)
        self.assertEqual(res_taken.reason_code, "subdomain_taken")

        # Reserved subdomain (no DB query needed)
        db_reserved = FakeAsyncDB()
        res_reserved = await check_subdomain_availability(db_reserved, "admin")
        self.assertFalse(res_reserved.valid)
        self.assertFalse(res_reserved.available)
        self.assertEqual(res_reserved.reason_code, "subdomain_reserved")
        self.assertEqual(len(db_reserved.executed_statements), 0)

    async def test_create_storefront_and_permission_enforcement(self):
        user = _make_user(user_id=7, role=UserRole.STANDARD)
        db = FakeAsyncDB(
            [
                FakeExecuteResult(scalar_one_value=None),  # existing owner storefront
                FakeExecuteResult(scalar_one_value=None),  # existing subdomain
            ]
        )
        with patch.object(svc, "is_user_accountant", AsyncMock(return_value=False)), patch.object(
            svc, "is_user_customer", AsyncMock(return_value=False)
        ):
            sf = await create_broker_storefront(
                db,
                owner_user=user,
                subdomain="Gold-House",
                brand_name="  طلای خانه  ",
                primary_color="#1f2a44",
                contact_phone="021-88887777",
            )
        self.assertEqual(sf.subdomain, "gold-house")
        self.assertEqual(sf.brand_name, "طلای خانه")
        self.assertEqual(sf.primary_color, "#1F2A44")
        self.assertEqual(sf.owner_user_id, 7)

        # Disabled user fails closed
        disabled_user = _make_user(user_id=8, can_use_storefront=False)
        with patch.object(svc, "is_user_accountant", AsyncMock(return_value=False)), patch.object(
            svc, "is_user_customer", AsyncMock(return_value=False)
        ):
            with self.assertRaises(StorefrontPermissionError):
                await create_broker_storefront(
                    FakeAsyncDB(),
                    owner_user=disabled_user,
                    subdomain="blocked-shop",
                    brand_name="تست",
                )

    async def test_subdomain_lock_with_customers_and_unlock_after_delete(self):
        sf = BrokerStorefront(
            id=5,
            owner_user_id=10,
            subdomain="ali-gold",
            brand_name="طلای علی",
            primary_color="#8C5A00",
            is_active=True,
            is_trading_open=False,
            order_approval_mode=StorefrontOrderApprovalMode.MANUAL_APPROVAL,
            order_timeout_seconds=60,
            default_commission_rate=Decimal("0.00"),
            version_id=1,
        )

        # 1. With >=1 non-deleted customer (even if is_active=False), changing subdomain is blocked with exact Persian message
        db_locked = FakeAsyncDB(
            [
                FakeExecuteResult(scalar_one_value=sf),  # SELECT BrokerStorefront FOR UPDATE
                FakeExecuteResult(scalar_one_value=1),   # COUNT(BrokerCustomer) where deleted_at IS NULL
            ]
        )
        with self.assertRaises(SubdomainLockedError) as ctx:
            await update_broker_storefront(
                db_locked,
                storefront_id=5,
                owner_user_id=10,
                subdomain="ali-new",
            )
        self.assertEqual(ctx.exception.code, "subdomain_locked_has_customers")
        self.assertEqual(ctx.exception.detail, SUBDOMAIN_LOCKED_WITH_CUSTOMERS_MESSAGE)

        # 2. Updating branding/settings while keeping the SAME subdomain succeeds even when customers exist
        db_same_sub = FakeAsyncDB(
            [
                FakeExecuteResult(scalar_one_value=sf),
            ]
        )
        updated_same = await update_broker_storefront(
            db_same_sub,
            storefront_id=5,
            owner_user_id=10,
            subdomain="ALI-GOLD",
            brand_name="طلای جدید علی",
            primary_color="#0F766E",
            is_trading_open=True,
        )
        self.assertEqual(updated_same.subdomain, "ali-gold")
        self.assertEqual(updated_same.brand_name, "طلای جدید علی")
        self.assertEqual(updated_same.primary_color, "#0F766E")
        self.assertTrue(updated_same.is_trading_open)
        self.assertEqual(updated_same.version_id, 2)

        # 3. Soft-delete the customer and verify subdomain change unlocks when count == 0
        cust = BrokerCustomer(
            id=91,
            storefront_id=5,
            full_name="مشتری اول",
            mobile_number="09120000001",
            normalized_mobile_number="09120000001",
            is_active=True,
            deleted_at=None,
        )
        db_delete = FakeAsyncDB(
            [
                FakeExecuteResult(scalar_one_value=sf),
                FakeExecuteResult(scalar_one_value=cust),
            ]
        )
        deleted_cust = await soft_delete_broker_customer(
            db_delete,
            storefront_id=5,
            owner_user_id=10,
            customer_id=91,
        )
        self.assertIsNotNone(deleted_cust.deleted_at)
        self.assertFalse(deleted_cust.is_active)

        db_unlocked = FakeAsyncDB(
            [
                FakeExecuteResult(scalar_one_value=sf),    # SELECT BrokerStorefront FOR UPDATE
                FakeExecuteResult(scalar_one_value=0),     # COUNT == 0
                FakeExecuteResult(scalar_one_value=None),  # duplicate subdomain check
            ]
        )
        updated_unlocked = await update_broker_storefront(
            db_unlocked,
            storefront_id=5,
            owner_user_id=10,
            subdomain="ali-rebranded",
        )
        self.assertEqual(updated_unlocked.subdomain, "ali-rebranded")

        # 4. Duplicate active mobile on same storefront raises conflict
        db_dup_cust = FakeAsyncDB(
            [
                FakeExecuteResult(scalar_one_value=sf),
                FakeExecuteResult(scalar_one_value=999),  # existing active mobile
            ]
        )
        with self.assertRaises(BrokerCustomerConflictError):
            await create_broker_customer(
                db_dup_cust,
                storefront_id=5,
                owner_user_id=10,
                full_name="مشتری تکراری",
                mobile_number="۰۹۱۲۰۰۰۰۰۰۲",
            )


class StorefrontSqliteSchemaTests(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine("sqlite:///:memory:")

        @event.listens_for(self.engine, "connect")
        def _set_sqlite_pragma(dbapi_connection, _connection_record):
            cursor = dbapi_connection.cursor()
            cursor.execute("PRAGMA foreign_keys=ON")
            cursor.close()

        self.meta = MetaData()
        self.users_stub = Table(
            "users",
            self.meta,
            Column("id", Integer, primary_key=True),
        )
        self.commodities_stub = Table(
            "commodities",
            self.meta,
            Column("id", Integer, primary_key=True),
        )
        for model_cls in (
            BrokerStorefront,
            BrokerStorefrontCommodity,
            BrokerCustomer,
            BrokerOrder,
            BrokerChatMessage,
        ):
            model_cls.__table__.to_metadata(self.meta)

        self.meta.create_all(self.engine)

    def tearDown(self):
        self.engine.dispose()

    def test_same_mobile_allowed_across_multiple_storefronts_and_constraints_enforced(self):
        with self.engine.begin() as conn:
            conn.execute(self.users_stub.insert(), [{"id": 1}, {"id": 2}])
            conn.execute(self.commodities_stub.insert(), [{"id": 10}])
            conn.execute(
                self.meta.tables["broker_storefronts"].insert(),
                [
                    {"id": 1, "owner_user_id": 1, "subdomain": "ali-gold", "brand_name": "طلای علی"},
                    {"id": 2, "owner_user_id": 2, "subdomain": "reza-gold", "brand_name": "طلای رضا"},
                ],
            )
            # Same mobile allowed in BOTH storefronts simultaneously
            conn.execute(
                self.meta.tables["broker_customers"].insert(),
                [
                    {
                        "id": 101,
                        "storefront_id": 1,
                        "full_name": "مشتری الف",
                        "mobile_number": "09123456789",
                        "normalized_mobile_number": "09123456789",
                    },
                    {
                        "id": 102,
                        "storefront_id": 2,
                        "full_name": "مشتری الف",
                        "mobile_number": "09123456789",
                        "normalized_mobile_number": "09123456789",
                    },
                ],
            )

        # Duplicate active mobile inside the SAME storefront fails
        with self.assertRaises(IntegrityError):
            with self.engine.begin() as conn:
                conn.execute(
                    self.meta.tables["broker_customers"].insert(),
                    {
                        "storefront_id": 1,
                        "full_name": "تکراری",
                        "mobile_number": "09123456789",
                        "normalized_mobile_number": "09123456789",
                    },
                )

        # After soft delete (deleted_at != NULL), re-adding same mobile on same storefront succeeds
        with self.engine.begin() as conn:
            conn.execute(
                sa.text("UPDATE broker_customers SET deleted_at = CURRENT_TIMESTAMP WHERE id = 101")
            )
            conn.execute(
                self.meta.tables["broker_customers"].insert(),
                {
                    "id": 103,
                    "storefront_id": 1,
                    "full_name": "مشتری الف مجدد",
                    "mobile_number": "09123456789",
                    "normalized_mobile_number": "09123456789",
                },
            )

        # Duplicate (storefront_id, commodity_id) fails
        with self.engine.begin() as conn:
            conn.execute(
                self.meta.tables["broker_storefront_commodities"].insert(),
                {"storefront_id": 1, "commodity_id": 10, "buy_spread_value": 0, "sell_spread_value": 0},
            )
        with self.assertRaises(IntegrityError):
            with self.engine.begin() as conn:
                conn.execute(
                    self.meta.tables["broker_storefront_commodities"].insert(),
                    {"storefront_id": 1, "commodity_id": 10, "buy_spread_value": 0, "sell_spread_value": 0},
                )

        # Negative spread rejected
        with self.assertRaises(IntegrityError):
            with self.engine.begin() as conn:
                conn.execute(
                    self.meta.tables["broker_storefront_commodities"].insert(),
                    {"storefront_id": 2, "commodity_id": 10, "buy_spread_value": -1, "sell_spread_value": 0},
                )

        # Empty chat message without receipt rejected
        with self.assertRaises(IntegrityError):
            with self.engine.begin() as conn:
                conn.execute(
                    self.meta.tables["broker_chat_messages"].insert(),
                    {
                        "storefront_id": 1,
                        "broker_customer_id": 103,
                        "sender_role": "customer",
                        "text": "   ",
                        "receipt_file_id": None,
                    },
                )


class StorefrontMigrationContractTests(unittest.TestCase):
    def test_migration_is_idempotent_and_chains_from_head(self):
        migration_path = REPO_ROOT / "migrations/versions/a7e8f9c0d1b2_add_broker_storefront_tables.py"
        self.assertTrue(migration_path.is_file())
        source = migration_path.read_text(encoding="utf-8")
        self.assertIn('revision: str = "a7e8f9c0d1b2"', source)
        self.assertIn('down_revision: Union[str, Sequence[str], None] = "ff6c7d8e9f01"', source)
        self.assertEqual(source.count("postgresql.ENUM("), 6)
        self.assertEqual(source.count("create_type=False"), 6)
        self.assertEqual(source.count(".create(bind, checkfirst=True)"), 6)
        self.assertIn("can_use_storefront", source)
        self.assertIn("ux_broker_customers_storefront_mobile_active", source)
        self.assertIn("ux_broker_orders_customer_idempotency", source)


if __name__ == "__main__":
    unittest.main()
