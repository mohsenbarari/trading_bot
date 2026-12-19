"""Phase 3 tests: tenant isolation, OTP auth, live pricing, PWA and realtime."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from sqlalchemy.dialects import postgresql
from sqlalchemy.exc import IntegrityError
from fastapi import HTTPException
from starlette.responses import FileResponse, HTMLResponse, JSONResponse, Response

from api import deps
from api.routers import broker_console
from api.routers import storefront as storefront_router
from core.config import settings
from core.enums import UserAccountStatus
from core.jwt_codec import jwt
from core.services import broker_storefront_auth as auth
from core.services import broker_storefront_customer_ops as ops
from core.services import broker_storefront_pwa as pwa
from core.services.broker_storefront_service import BrokerStorefrontError
from core.sms import SMSDeliveryOutcome
from models.broker_storefront import (
    BrokerChatMessage,
    BrokerChatSenderRole,
    BrokerOrderSide,
    BrokerOrderStatus,
    BrokerStorefrontCommodity,
    StorefrontOrderApprovalMode,
    StorefrontPricingMode,
    StorefrontSpreadType,
)


_MISSING = object()
NOW = datetime(2026, 12, 14, 12, 0, tzinfo=timezone.utc)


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

    async def delete(self, obj):
        self.deleted.append(obj)

    async def flush(self):
        self.flush_count += 1
        for obj in self.added:
            if getattr(obj, "id", None) is None:
                self._next_id += 1
                obj.id = self._next_id

    async def commit(self):
        self.commit_count += 1

    async def rollback(self):
        self.rollback_count += 1


class FakeRedis:
    """Minimal async Redis double with REAL expiry bookkeeping."""

    def __init__(self):
        self.data: dict[str, object] = {}
        self.expiry: dict[str, int] = {}

    async def set(self, key, value, ex=None):
        self.data[key] = value
        if ex is None:
            self.expiry.pop(key, None)
        else:
            self.expiry[key] = int(ex)
        return True

    async def get(self, key):
        return self.data.get(key)

    async def delete(self, key):
        existed = key in self.data
        self.data.pop(key, None)
        self.expiry.pop(key, None)
        return 1 if existed else 0

    async def exists(self, key):
        return 1 if key in self.data else 0

    async def incr(self, key):
        value = int(self.data.get(key, "0")) + 1
        self.data[key] = str(value)
        return value

    async def expire(self, key, seconds):
        if key in self.data:
            self.expiry[key] = int(seconds)
            return True
        return False

    async def ttl(self, key):
        if key not in self.data:
            return -2
        return self.expiry.get(key, -1)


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
        "order_approval_mode": StorefrontOrderApprovalMode.MANUAL_APPROVAL,
        "order_timeout_seconds": 60,
        "default_commission_rate": Decimal("0.00"),
        "version_id": 3,
    }
    data.update(overrides)
    return SimpleNamespace(**data)


def make_owner(**overrides):
    data = {
        "id": 10,
        "is_deleted": False,
        "account_status": UserAccountStatus.ACTIVE,
        "can_use_storefront": True,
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


def make_commodity(**overrides):
    data = {"id": 9, "name": "امام"}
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
        "commodity": make_commodity(),
    }
    data.update(overrides)
    return SimpleNamespace(**data)


def make_message(**overrides):
    data = {
        "id": 21,
        "storefront_id": 5,
        "broker_customer_id": 7,
        "sender_role": BrokerChatSenderRole.BROKER,
        "sender_user_id": 10,
        "related_order_id": None,
        "text": "پیام اپراتور",
        "receipt_file_id": None,
        "receipt_file_path": None,
        "receipt_mime_type": None,
        "receipt_size_bytes": None,
        "is_read_by_broker": True,
        "is_read_by_customer": False,
        "created_at": NOW,
    }
    data.update(overrides)
    return SimpleNamespace(**data)


def main_app_token(sub="1", scope=None, exp_delta=3600) -> str:
    issued_at = int(datetime.now(timezone.utc).timestamp())
    payload = {
        "sub": sub,
        "iat": issued_at,
        "exp": issued_at + exp_delta,
    }
    if scope is not None:
        payload["scope"] = scope
    return jwt.encode(payload, settings.jwt_secret_key, algorithm=settings.jwt_algorithm)


class HostClassificationTests(unittest.TestCase):
    def test_host_classification_matrix(self):
        cases = [
            ("talahub.net", auth.StorefrontHostKind.APEX, None),
            ("www.talahub.net", auth.StorefrontHostKind.APEX, None),
            ("TALAHUB.NET:443", auth.StorefrontHostKind.APEX, None),
            ("talahub.net.", auth.StorefrontHostKind.APEX, None),
            ("ali-gold.talahub.net", auth.StorefrontHostKind.ACTIVE, "ali-gold"),
            ("ali-gold.talahub.net:8443", auth.StorefrontHostKind.ACTIVE, "ali-gold"),
            ("ali-gold.talahub.net, evil.example", auth.StorefrontHostKind.ACTIVE, "ali-gold"),
            ("api.talahub.net", auth.StorefrontHostKind.NOT_FOUND, None),
            ("www.talahub.net", auth.StorefrontHostKind.APEX, None),
            ("a.b.talahub.net", auth.StorefrontHostKind.NOT_FOUND, None),
            ("-bad.talahub.net", auth.StorefrontHostKind.NOT_FOUND, None),
            ("talahub.net.evil.example", auth.StorefrontHostKind.NOT_STOREFRONT, None),
            ("coin.gold-trade.ir", auth.StorefrontHostKind.NOT_STOREFRONT, None),
            ("", auth.StorefrontHostKind.NOT_STOREFRONT, None),
            (None, auth.StorefrontHostKind.NOT_STOREFRONT, None),
            ("bad\x00host.talahub.net", auth.StorefrontHostKind.NOT_STOREFRONT, None),
        ]
        for host, expected_kind, expected_subdomain in cases:
            with self.subTest(host=host):
                kind, subdomain = auth.classify_storefront_host(host)
                self.assertEqual(kind, expected_kind)
                self.assertEqual(subdomain, expected_subdomain)

    def test_storefront_host_resolution_is_suspended_for_each_admin_flag(self):
        for owner in (
            make_owner(is_deleted=True),
            make_owner(account_status=UserAccountStatus.INACTIVE),
            make_owner(can_use_storefront=False),
        ):
            with self.subTest(owner=owner):
                storefront = make_storefront(is_active=True)
                storefront.owner_user = owner
                db = FakeAsyncDB([FakeExecuteResult(scalar_one_value=storefront)])
                resolution = _run(
                    auth.resolve_storefront_for_host(db, "ali-gold.talahub.net")
                )
                self.assertIs(resolution.kind, auth.StorefrontHostKind.SUSPENDED)

        inactive = make_storefront(is_active=False)
        inactive.owner_user = make_owner()
        db = FakeAsyncDB([FakeExecuteResult(scalar_one_value=inactive)])
        resolution = _run(auth.resolve_storefront_for_host(db, "ali-gold.talahub.net"))
        self.assertIs(resolution.kind, auth.StorefrontHostKind.SUSPENDED)

    def test_missing_and_active_resolution(self):
        db = FakeAsyncDB([FakeExecuteResult(scalar_one_value=None)])
        missing = _run(auth.resolve_storefront_for_host(db, "nobody.talahub.net"))
        self.assertIs(missing.kind, auth.StorefrontHostKind.NOT_FOUND)
        self.assertEqual(missing.subdomain, "nobody")

        storefront = make_storefront()
        storefront.owner_user = make_owner()
        db = FakeAsyncDB([FakeExecuteResult(scalar_one_value=storefront)])
        active = _run(auth.resolve_storefront_for_host(db, "ali-gold.talahub.net"))
        self.assertIs(active.kind, auth.StorefrontHostKind.ACTIVE)
        self.assertIs(active.storefront, storefront)

    def test_non_storefront_hosts_never_query_the_database(self):
        for host in ("coin.gold-trade.ir", "talahub.net", None):
            with self.subTest(host=host):
                db = FakeAsyncDB([])
                resolution = _run(auth.resolve_storefront_for_host(db, host))
                self.assertIsNot(resolution.kind, auth.StorefrontHostKind.ACTIVE)
                self.assertEqual(db.executed_statements, [])


def _run(coro):
    import asyncio

    return asyncio.run(coro)


class TokenIsolationTests(unittest.TestCase):
    def test_pair_roundtrip_and_cross_tenant_rejection(self):
        pair = auth.create_storefront_token_pair(
            storefront_id=5, subdomain="ali-gold", customer_id=7
        )
        self.assertEqual(pair["token_type"], "bearer")
        self.assertEqual(pair["expires_in"], auth.STOREFRONT_ACCESS_TOKEN_TTL_SECONDS)

        claims = auth.decode_storefront_token(
            pair["access_token"],
            expected_token_type=auth.STOREFRONT_ACCESS_TOKEN_TYPE,
            expected_storefront_id=5,
            expected_subdomain="ali-gold",
        )
        self.assertEqual((claims.storefront_id, claims.customer_id), (5, 7))
        self.assertTrue(claims.jti)

        # Wrong token type.
        with self.assertRaises(BrokerStorefrontError):
            auth.decode_storefront_token(
                pair["access_token"],
                expected_token_type=auth.STOREFRONT_REFRESH_TOKEN_TYPE,
                expected_storefront_id=5,
                expected_subdomain="ali-gold",
            )
        # Cross-tenant replay (different storefront id).
        with self.assertRaises(BrokerStorefrontError):
            auth.decode_storefront_token(
                pair["access_token"],
                expected_token_type=auth.STOREFRONT_ACCESS_TOKEN_TYPE,
                expected_storefront_id=6,
                expected_subdomain="ali-gold",
            )
        # Cross-subdomain replay (same numeric id, different host).
        with self.assertRaises(BrokerStorefrontError):
            auth.decode_storefront_token(
                pair["access_token"],
                expected_token_type=auth.STOREFRONT_ACCESS_TOKEN_TYPE,
                expected_storefront_id=5,
                expected_subdomain="other-gold",
            )

    def test_storefront_pair_jti_revocation(self):
        pair = auth.create_storefront_token_pair(
            storefront_id=5, subdomain="ali-gold", customer_id=7
        )
        claims = auth.decode_storefront_token(
            pair["refresh_token"],
            expected_token_type=auth.STOREFRONT_REFRESH_TOKEN_TYPE,
            expected_storefront_id=5,
            expected_subdomain="ali-gold",
        )
        redis_client = FakeRedis()
        _run(auth.revoke_storefront_token_jti(redis_client, claims.jti, 90))
        self.assertTrue(_run(auth.is_storefront_token_revoked(redis_client, claims.jti)))
        self.assertFalse(_run(auth.is_storefront_token_revoked(redis_client, "other")))

    def test_main_app_token_is_rejected_by_storefront_decoder(self):
        with self.assertRaises(BrokerStorefrontError) as ctx:
            auth.decode_storefront_token(
                main_app_token(sub="1"),
                expected_token_type=auth.STOREFRONT_ACCESS_TOKEN_TYPE,
                expected_storefront_id=5,
                expected_subdomain="ali-gold",
            )
        self.assertEqual(ctx.exception.status_code, 401)

    def test_storefront_token_is_rejected_by_main_get_current_user(self):
        pair = auth.create_storefront_token_pair(
            storefront_id=5, subdomain="ali-gold", customer_id=7
        )
        db = FakeAsyncDB([])
        with self.assertRaises(HTTPException) as ctx:
            _run(deps.get_current_user(db=db, token=pair["access_token"]))
        self.assertEqual(ctx.exception.status_code, 401)

    def test_scope_marked_main_token_is_rejected_by_scope_check(self):
        token = main_app_token(sub="1", scope=auth.STOREFRONT_JWT_SCOPE)
        db = FakeAsyncDB([])
        with self.assertRaises(HTTPException) as ctx:
            _run(deps.get_current_user(db=db, token=token))
        self.assertEqual(ctx.exception.status_code, 401)
        self.assertEqual(db.executed_statements, [])

    def test_non_integer_subject_returns_401_not_value_error(self):
        token = main_app_token(sub="not-an-int")
        db = FakeAsyncDB([])
        with self.assertRaises(HTTPException) as ctx:
            _run(deps.get_current_user(db=db, token=token))
        self.assertEqual(ctx.exception.status_code, 401)

    def test_valid_main_token_keeps_normal_lookup_behaviour(self):
        token = main_app_token(sub="42")
        db = FakeAsyncDB(
            [
                FakeExecuteResult(scalar_one_value=None),
                FakeExecuteResult(scalar_one_value=None),
            ]
        )
        with self.assertRaises(HTTPException) as ctx:
            _run(deps.get_current_user(db=db, token=token))
        self.assertEqual(ctx.exception.status_code, 404)


class RefreshAndLogoutRouterTests(unittest.TestCase):
    def test_refresh_rotates_and_blocks_replay(self):
        storefront = make_storefront()
        customer = make_customer()
        pair = auth.create_storefront_token_pair(
            storefront_id=5, subdomain="ali-gold", customer_id=7
        )
        redis_client = FakeRedis()
        db = FakeAsyncDB([FakeExecuteResult(scalar_one_value=customer)])

        with patch.object(storefront_router, "_redis_client", return_value=redis_client):
            rotated = _run(
                storefront_router.refresh_tokens(
                    storefront_router.RefreshBody(refresh_token=pair["refresh_token"]),
                    storefront=storefront,
                    db=db,
                )
            )

        self.assertNotEqual(rotated["refresh_token"], pair["refresh_token"])
        self.assertEqual(rotated["customer"]["id"], 7)

        with patch.object(storefront_router, "_redis_client", return_value=redis_client):
            with self.assertRaises(HTTPException) as ctx:
                _run(
                    storefront_router.refresh_tokens(
                        storefront_router.RefreshBody(
                            refresh_token=pair["refresh_token"]
                        ),
                        storefront=storefront,
                        db=FakeAsyncDB([]),
                    )
                )
        self.assertEqual(ctx.exception.status_code, 401)

    def test_refresh_from_another_storefront_is_rejected(self):
        storefront = make_storefront()
        pair = auth.create_storefront_token_pair(
            storefront_id=99, subdomain="other-gold", customer_id=7
        )
        with patch.object(storefront_router, "_redis_client", return_value=FakeRedis()):
            with self.assertRaises(HTTPException) as ctx:
                _run(
                    storefront_router.refresh_tokens(
                        storefront_router.RefreshBody(
                            refresh_token=pair["refresh_token"]
                        ),
                        storefront=storefront,
                        db=FakeAsyncDB([]),
                    )
                )
        self.assertEqual(ctx.exception.status_code, 401)

    def test_logout_revokes_access_and_optional_refresh_jti(self):
        storefront = make_storefront()
        customer = make_customer()
        pair = auth.create_storefront_token_pair(
            storefront_id=5, subdomain="ali-gold", customer_id=7
        )
        access_claims = auth.decode_storefront_token(
            pair["access_token"],
            expected_token_type=auth.STOREFRONT_ACCESS_TOKEN_TYPE,
            expected_storefront_id=5,
            expected_subdomain="ali-gold",
        )
        refresh_claims = auth.decode_storefront_token(
            pair["refresh_token"],
            expected_token_type=auth.STOREFRONT_REFRESH_TOKEN_TYPE,
            expected_storefront_id=5,
            expected_subdomain="ali-gold",
        )
        redis_client = FakeRedis()
        with patch.object(storefront_router, "_redis_client", return_value=redis_client):
            result = _run(
                storefront_router.logout(
                    storefront_router.LogoutBody(refresh_token=pair["refresh_token"]),
                    current=(customer, access_claims),
                    storefront=storefront,
                )
            )
        self.assertTrue(result["logged_out"])
        self.assertTrue(
            _run(auth.is_storefront_token_revoked(redis_client, access_claims.jti))
        )
        self.assertTrue(
            _run(auth.is_storefront_token_revoked(redis_client, refresh_claims.jti))
        )

    def test_logout_ignores_another_customers_refresh_token(self):
        storefront = make_storefront()
        customer = make_customer(id=7)
        pair_7 = auth.create_storefront_token_pair(
            storefront_id=5, subdomain="ali-gold", customer_id=7
        )
        pair_8 = auth.create_storefront_token_pair(
            storefront_id=5, subdomain="ali-gold", customer_id=8
        )
        access_7 = auth.decode_storefront_token(
            pair_7["access_token"],
            expected_token_type=auth.STOREFRONT_ACCESS_TOKEN_TYPE,
            expected_storefront_id=5,
            expected_subdomain="ali-gold",
        )
        refresh_8 = auth.decode_storefront_token(
            pair_8["refresh_token"],
            expected_token_type=auth.STOREFRONT_REFRESH_TOKEN_TYPE,
            expected_storefront_id=5,
            expected_subdomain="ali-gold",
        )
        redis_client = FakeRedis()
        with patch.object(storefront_router, "_redis_client", return_value=redis_client):
            result = _run(
                storefront_router.logout(
                    storefront_router.LogoutBody(refresh_token=pair_8["refresh_token"]),
                    current=(customer, access_7),
                    storefront=storefront,
                )
            )
        self.assertTrue(result["logged_out"])
        self.assertTrue(_run(auth.is_storefront_token_revoked(redis_client, access_7.jti)))
        self.assertFalse(_run(auth.is_storefront_token_revoked(redis_client, refresh_8.jti)))


class OTPFlowTests(unittest.TestCase):
    def request(self, db, redis_client, mobile="09120000007", client_ip="1.2.3.4"):
        return _run(
            auth.request_storefront_customer_otp(
                db,
                redis_client,
                storefront=make_storefront(),
                mobile_number=mobile,
                client_ip=client_ip,
            )
        )

    def test_request_hashes_otp_and_sets_cooldown(self):
        redis_client = FakeRedis()
        db = FakeAsyncDB([FakeExecuteResult(scalar_one_value=make_customer())])
        sms = AsyncMock(return_value=SMSDeliveryOutcome.ACCEPTED)
        with patch(
            "core.services.broker_storefront_auth.send_otp_sms_result_async", new=sms
        ):
            result = self.request(db, redis_client, mobile="۰۹۱۲۰۰۰۰۰۰۷")

        self.assertTrue(result["sent"])
        code = sms.await_args.args[1]
        self.assertRegex(code, r"^[0-9]{6}$")
        record = json.loads(redis_client.data["storefront:otp:code:5:09120000007"])
        self.assertNotIn(code, json.dumps(record))
        self.assertEqual(record["attempts"], 0)
        self.assertEqual(record["hash"], auth._hash_otp(5, "09120000007", code))
        self.assertIn("storefront:otp:cooldown:5:09120000007", redis_client.data)
        self.assertEqual(
            redis_client.expiry["storefront:otp:cooldown:5:09120000007"],
            auth.OTP_COOLDOWN_SECONDS,
        )

    def test_request_rejects_unregistered_and_inactive_customers(self):
        sms = AsyncMock(return_value=SMSDeliveryOutcome.ACCEPTED)
        with patch(
            "core.services.broker_storefront_auth.send_otp_sms_result_async", new=sms
        ):
            with self.assertRaises(BrokerStorefrontError) as ctx:
                self.request(
                    FakeAsyncDB([FakeExecuteResult(scalar_one_value=None)]),
                    FakeRedis(),
                )
            self.assertEqual(ctx.exception.status_code, 403)
            self.assertEqual(ctx.exception.code, "customer_not_registered")

            with self.assertRaises(BrokerStorefrontError) as ctx:
                self.request(
                    FakeAsyncDB(
                        [
                            FakeExecuteResult(
                                scalar_one_value=make_customer(is_active=False)
                            )
                        ]
                    ),
                    FakeRedis(),
                )
            self.assertEqual(ctx.exception.code, "customer_inactive")
        self.assertEqual(sms.await_count, 0)

    def test_rate_limits_cooldown_hourly_and_ip(self):
        sms = AsyncMock(return_value=SMSDeliveryOutcome.ACCEPTED)
        with patch(
            "core.services.broker_storefront_auth.send_otp_sms_result_async", new=sms
        ):
            redis_client = FakeRedis()
            self.request(
                FakeAsyncDB([FakeExecuteResult(scalar_one_value=make_customer())]),
                redis_client,
            )
            with self.assertRaises(BrokerStorefrontError) as ctx:
                self.request(FakeAsyncDB([]), redis_client)
            self.assertEqual(ctx.exception.code, "otp_cooldown_active")
            self.assertEqual(ctx.exception.status_code, 429)

            hourly = FakeRedis()
            hourly.data["storefront:otp:rl:mobile:5:09120000007"] = "5"
            with self.assertRaises(BrokerStorefrontError) as ctx:
                self.request(FakeAsyncDB([]), hourly)
            self.assertEqual(ctx.exception.code, "otp_rate_limited")
            self.assertEqual(ctx.exception.status_code, 429)

            ip_limited = FakeRedis()
            ip_limited.data["storefront:otp:rl:ip:9.9.9.9"] = "20"
            with self.assertRaises(BrokerStorefrontError) as ctx:
                self.request(FakeAsyncDB([]), ip_limited, client_ip="9.9.9.9")
            self.assertEqual(ctx.exception.code, "otp_rate_limited")
            self.assertEqual(ctx.exception.status_code, 429)

    def test_sms_failure_rolls_back_otp_and_cooldown(self):
        redis_client = FakeRedis()
        db = FakeAsyncDB([FakeExecuteResult(scalar_one_value=make_customer())])
        with patch(
            "core.services.broker_storefront_auth.send_otp_sms_result_async",
            new=AsyncMock(return_value=SMSDeliveryOutcome.FAILED),
        ):
            with self.assertRaises(BrokerStorefrontError) as ctx:
                self.request(db, redis_client)
        self.assertEqual(ctx.exception.code, "otp_delivery_failed")
        self.assertEqual(ctx.exception.status_code, 503)
        self.assertNotIn("storefront:otp:code:5:09120000007", redis_client.data)
        self.assertNotIn("storefront:otp:cooldown:5:09120000007", redis_client.data)

    def verify(self, db, redis_client, code, mobile="09120000007"):
        return _run(
            auth.verify_storefront_customer_otp(
                db,
                redis_client,
                storefront=make_storefront(),
                mobile_number=mobile,
                code=code,
            )
        )

    def seed_code(self, redis_client, code, attempts=0, ttl=100):
        key = "storefront:otp:code:5:09120000007"
        redis_client.data[key] = json.dumps(
            {"hash": auth._hash_otp(5, "09120000007", code), "attempts": attempts}
        )
        redis_client.expiry[key] = ttl
        return key

    def test_invalid_format_and_missing_code(self):
        with self.assertRaises(BrokerStorefrontError) as ctx:
            self.verify(FakeAsyncDB([]), FakeRedis(), "12ab")
        self.assertEqual(ctx.exception.status_code, 400)
        self.assertEqual(ctx.exception.code, "invalid_otp_format")

        with self.assertRaises(BrokerStorefrontError) as ctx:
            self.verify(FakeAsyncDB([]), FakeRedis(), "123456")
        self.assertEqual(ctx.exception.status_code, 401)
        self.assertEqual(ctx.exception.code, "otp_expired_or_missing")

    def test_wrong_code_increments_attempts_and_preserves_ttl(self):
        redis_client = FakeRedis()
        key = self.seed_code(redis_client, "123456", attempts=0, ttl=100)
        with self.assertRaises(BrokerStorefrontError) as ctx:
            self.verify(FakeAsyncDB([]), redis_client, "654321")
        self.assertEqual(ctx.exception.code, "otp_invalid")
        record = json.loads(redis_client.data[key])
        self.assertEqual(record["attempts"], 1)
        self.assertEqual(redis_client.expiry[key], 100)

    def test_attempts_over_limit_deletes_code_and_returns_429(self):
        redis_client = FakeRedis()
        key = self.seed_code(redis_client, "123456", attempts=5)
        with self.assertRaises(BrokerStorefrontError) as ctx:
            self.verify(FakeAsyncDB([]), redis_client, "654321")
        self.assertEqual(ctx.exception.status_code, 429)
        self.assertEqual(ctx.exception.code, "otp_too_many_attempts")
        self.assertNotIn(key, redis_client.data)

    def test_correct_persian_digits_burn_code_once_and_issue_tokens(self):
        redis_client = FakeRedis()
        key = self.seed_code(redis_client, "123456")
        customer = make_customer()
        db = FakeAsyncDB([FakeExecuteResult(scalar_one_value=customer)])

        verified_customer, pair = self.verify(db, redis_client, "۱۲۳۴۵۶")
        self.assertIs(verified_customer, customer)
        self.assertIsNotNone(customer.last_login_at)
        self.assertNotIn(key, redis_client.data)
        self.assertIn("access_token", pair)
        self.assertIn("refresh_token", pair)
        self.assertEqual(db.flush_count, 1)

        # Replay of the consumed code must fail.
        with self.assertRaises(BrokerStorefrontError) as ctx:
            self.verify(FakeAsyncDB([]), redis_client, "123456")
        self.assertEqual(ctx.exception.code, "otp_expired_or_missing")

    def test_wrong_code_on_missing_or_persistent_ttl_never_creates_immortal_otp(self):
        # 1) Key vanished right as TTL was checked (ttl == -2): must fail as expired
        # and NEVER rewrite code_key without expiry.
        vanishing_redis = FakeRedis()
        key = self.seed_code(vanishing_redis, "123456", attempts=0, ttl=10)

        async def _vanished_ttl(k):
            vanishing_redis.data.pop(k, None)
            vanishing_redis.expiry.pop(k, None)
            return -2

        vanishing_redis.ttl = _vanished_ttl
        with self.assertRaises(BrokerStorefrontError) as ctx:
            self.verify(FakeAsyncDB([]), vanishing_redis, "654321")
        self.assertEqual(ctx.exception.code, "otp_expired_or_missing")
        self.assertEqual(ctx.exception.status_code, 401)
        self.assertNotIn(key, vanishing_redis.data)

        # 2) Persistent key without TTL (ttl == -1): rewrite MUST restore finite expiry.
        persistent_redis = FakeRedis()
        persistent_redis.data[key] = json.dumps(
            {"hash": auth._hash_otp(5, "09120000007", "123456"), "attempts": 0}
        )
        with self.assertRaises(BrokerStorefrontError) as ctx2:
            self.verify(FakeAsyncDB([]), persistent_redis, "654321")
        self.assertEqual(ctx2.exception.code, "otp_invalid")
        self.assertGreater(persistent_redis.expiry.get(key, 0), 0)

    def test_rate_limiter_restores_missing_ttl_and_sms_exception_cleans_up(self):
        redis_client = FakeRedis()
        redis_client.data["storefront:otp:rl:ip:1.2.3.4"] = "2"
        count = _run(
            auth._increment_window_counter(
                redis_client, "storefront:otp:rl:ip:1.2.3.4", 900
            )
        )
        self.assertEqual(count, 3)
        self.assertEqual(redis_client.expiry["storefront:otp:rl:ip:1.2.3.4"], 900)

        db = FakeAsyncDB([FakeExecuteResult(scalar_one_value=make_customer())])
        clean_redis = FakeRedis()
        with patch(
            "core.services.broker_storefront_auth.send_otp_sms_result_async",
            new=AsyncMock(side_effect=RuntimeError("sms timeout")),
        ):
            with self.assertRaises(BrokerStorefrontError) as ctx:
                self.request(db, clean_redis)
        self.assertEqual(ctx.exception.code, "otp_delivery_failed")
        self.assertEqual(ctx.exception.status_code, 503)
        self.assertNotIn("storefront:otp:code:5:09120000007", clean_redis.data)
        self.assertNotIn("storefront:otp:cooldown:5:09120000007", clean_redis.data)

    def test_request_otp_endpoint_uses_trusted_proxy_client_ip(self):
        captured: dict[str, object] = {}

        async def _fake_request_otp(db, redis_client, *, storefront, mobile_number, client_ip=None):
            captured["client_ip"] = client_ip
            return {"sent": True}

        proxy_request = SimpleNamespace(
            client=SimpleNamespace(host="127.0.0.1"),
            headers={"host": "ali-gold.talahub.net", "x-real-ip": "5.6.7.8"},
        )
        with (
            patch.object(settings, "trusted_proxy_cidrs", "127.0.0.1/32"),
            patch.object(storefront_router, "_redis_client", return_value=FakeRedis()),
            patch.object(
                storefront_router,
                "request_storefront_customer_otp",
                new=_fake_request_otp,
            ),
        ):
            from core import request_logging

            request_logging._trusted_proxy_networks.cache_clear()
            result = _run(
                storefront_router.request_otp(
                    storefront_router.RequestOTPBody(mobile_number="09120000007"),
                    proxy_request,
                    storefront=make_storefront(),
                    db=FakeAsyncDB([]),
                )
            )
            request_logging._trusted_proxy_networks.cache_clear()
        self.assertTrue(result["sent"])
        self.assertEqual(captured["client_ip"], "5.6.7.8")



class PricingEngineTests(unittest.TestCase):
    def snapshot(
        self,
        *,
        generated_at=None,
        lower=9_000,
        upper=10_000,
        underlying_age=10,
        anchor_age=60,
        commodity_code="IMAM",
    ):
        return {
            "generated_at_utc": (generated_at or NOW).isoformat(),
            "rates": {
                "items": [
                    {
                        "status": "ESTIMATED",
                        "commodity_code": commodity_code,
                        "settlement_term": "CASH",
                        "underlying_age_seconds": underlying_age,
                        "anchor_age_seconds": anchor_age,
                        "lower_project_price": lower,
                        "upper_project_price": upper,
                    }
                ]
            },
        }

    def test_market_offers_use_min_sell_and_max_buy_times_1000(self):
        db = FakeAsyncDB(
            [
                FakeExecuteResult(
                    rows=[
                        (9, "sell", 10_000),
                        (9, "sell", 9_800),
                        (9, "buy", 9_500),
                        (9, "buy", 9_700),
                    ]
                )
            ]
        )
        prices = _run(
            ops.load_live_market_reference_prices(db, [(9, "امام")], now=NOW)
        )
        self.assertEqual(prices[9]["buy_base_toman"], 9_800_000)
        self.assertEqual(prices[9]["sell_base_toman"], 9_700_000)
        self.assertEqual(prices[9]["source"], "market_offers")
        compiled = str(
            db.executed_statements[0].compile(dialect=postgresql.dialect())
        ).lower()
        self.assertIn("offers.settlement_type", compiled)
        self.assertIn("offers.expired_at is null", compiled)

    def test_estimator_rejects_non_finite_or_inverted_bounds_and_normalizes_arabic_letters(self):
        for bad_snapshot in (
            self.snapshot(underlying_age=float("nan")),
            self.snapshot(underlying_age=float("inf")),
            self.snapshot(lower=10_000, upper=9_000),
        ):
            with self.subTest(bad_snapshot=bad_snapshot):
                db = FakeAsyncDB([FakeExecuteResult(rows=[])])
                with patch.object(ops, "_load_estimator_snapshot", return_value=bad_snapshot):
                    prices = _run(
                        ops.load_live_market_reference_prices(db, [(9, "امام")], now=NOW)
                    )
                self.assertEqual(prices[9]["source"], "unavailable")

        half_snap = {
            "generated_at_utc": NOW.isoformat(),
            "rates": {
                "items": [
                    {
                        "status": "ESTIMATED",
                        "commodity_code": "HALF_BAHAR",
                        "settlement_term": "CASH",
                        "underlying_age_seconds": 5,
                        "anchor_age_seconds": 60,
                        "lower_project_price": 4_000,
                        "upper_project_price": 4_200,
                    }
                ]
            },
        }
        db = FakeAsyncDB([FakeExecuteResult(rows=[])])
        with patch.object(ops, "_load_estimator_snapshot", return_value=half_snap):
            prices = _run(
                ops.load_live_market_reference_prices(db, [(15, "نيم  بهار")], now=NOW)
            )
        self.assertEqual(prices[15]["buy_base_toman"], 4_200_000)
        self.assertEqual(prices[15]["sell_base_toman"], 4_000_000)
        self.assertEqual(prices[15]["source"], "estimator")

    def test_estimator_requires_fresh_same_day_anchor_and_supported_codes(self):
        for snapshot in (
            self.snapshot(anchor_age=None),
            self.snapshot(anchor_age=1201),
            self.snapshot(anchor_age=-1),
            self.snapshot(anchor_age=float("nan")),
        ):
            with self.subTest(snapshot=snapshot):
                db = FakeAsyncDB([FakeExecuteResult(rows=[])])
                with patch.object(ops, "_load_estimator_snapshot", return_value=snapshot):
                    prices = _run(
                        ops.load_live_market_reference_prices(
                            db, [(9, "امام")], now=NOW
                        )
                    )
                self.assertEqual(prices[9]["source"], "unavailable")
                self.assertIsNone(prices[9]["buy_base_toman"])

        boundary_db = FakeAsyncDB([FakeExecuteResult(rows=[])])
        with patch.object(
            ops, "_load_estimator_snapshot", return_value=self.snapshot(anchor_age=1200)
        ):
            boundary = _run(
                ops.load_live_market_reference_prices(
                    boundary_db, [(9, "امام")], now=NOW
                )
            )
        self.assertEqual(boundary[9]["source"], "estimator")

        # Previous Tehran day anchor is rejected even within 1200 seconds.
        previous_day_now = datetime(2026, 12, 16, 20, 40, tzinfo=timezone.utc)
        previous_day_db = FakeAsyncDB([FakeExecuteResult(rows=[])])
        with patch.object(
            ops,
            "_load_estimator_snapshot",
            return_value={
                **self.snapshot(anchor_age=1200),
                "generated_at_utc": previous_day_now.isoformat(),
            },
        ):
            previous_day = _run(
                ops.load_live_market_reference_prices(
                    previous_day_db, [(9, "امام")], now=previous_day_now
                )
            )
        self.assertEqual(previous_day[9]["source"], "unavailable")

        # Low-date variants are excluded from storefront fallback pricing.
        low_date_db = FakeAsyncDB([FakeExecuteResult(rows=[])])
        with patch.object(
            ops,
            "_load_estimator_snapshot",
            return_value=self.snapshot(commodity_code="HALF_LOW_DATE"),
        ):
            low_date = _run(
                ops.load_live_market_reference_prices(
                    low_date_db, [(20, "نیم تاریخ پایین")], now=NOW
                )
            )
        self.assertEqual(low_date[20]["source"], "unavailable")

    def test_one_sided_manual_quote_keeps_manual_pricing_source(self):
        cfg = make_cfg(
            pricing_mode=StorefrontPricingMode.MANUAL,
            manual_buy_price_toman=10_000_000,
            manual_sell_price_toman=None,
        )
        board = self.board(cfg, offers=[])
        item = board["items"][0]
        self.assertEqual(item["buy_price_toman"], 10_000_000)
        self.assertIsNone(item["sell_price_toman"])
        self.assertTrue(item["buy_available"])
        self.assertFalse(item["sell_available"])
        self.assertEqual(item["pricing_source"], "manual")

    def test_estimator_fallback_uses_fresh_upper_lower(self):
        db = FakeAsyncDB([FakeExecuteResult(rows=[])])
        with patch.object(ops, "_load_estimator_snapshot", return_value=self.snapshot()):
            prices = _run(
                ops.load_live_market_reference_prices(db, [(9, "امام")], now=NOW)
            )
        self.assertEqual(prices[9]["buy_base_toman"], 10_000_000)
        self.assertEqual(prices[9]["sell_base_toman"], 9_000_000)
        self.assertEqual(prices[9]["source"], "estimator")

    def test_stale_or_missing_snapshot_fails_closed(self):
        stale = self.snapshot(generated_at=NOW - timedelta(minutes=10))
        for snapshot in (stale, self.snapshot(underlying_age=10_000), None):
            with self.subTest(snapshot=snapshot):
                db = FakeAsyncDB([FakeExecuteResult(rows=[])])
                with patch.object(
                    ops, "_load_estimator_snapshot", return_value=snapshot
                ):
                    prices = _run(
                        ops.load_live_market_reference_prices(
                            db, [(9, "امام")], now=NOW
                        )
                    )
                self.assertIsNone(prices[9]["buy_base_toman"])
                self.assertIsNone(prices[9]["sell_base_toman"])
                self.assertEqual(prices[9]["source"], "unavailable")

    def board(self, cfg, customer=None, offers=None):
        db = FakeAsyncDB(
            [
                FakeExecuteResult(values=[cfg]),
                FakeExecuteResult(rows=offers or []),
            ]
        )
        return _run(
            ops.build_storefront_price_board(
                db,
                storefront=make_storefront(),
                customer=customer,
                now=NOW,
            )
        )

    def test_auto_board_computes_two_sided_quote(self):
        cfg = make_cfg()
        board = self.board(
            cfg,
            offers=[(9, "sell", 10_000), (9, "buy", 9_500)],
        )
        item = board["items"][0]
        self.assertEqual(item["buy_price_toman"], 10_000_000)
        self.assertEqual(item["sell_price_toman"], 9_500_000)
        self.assertEqual(item["pricing_source"], "market_offers")
        self.assertTrue(item["buy_available"] and item["sell_available"])

    def test_inverted_quote_fails_closed(self):
        board = self.board(
            make_cfg(), offers=[(9, "sell", 9_000), (9, "buy", 9_500)]
        )
        item = board["items"][0]
        self.assertIsNone(item["buy_price_toman"])
        self.assertIsNone(item["sell_price_toman"])
        self.assertFalse(item["buy_available"] or item["sell_available"])
        self.assertEqual(item["pricing_source"], "unavailable")

    def test_manual_mode_applies_customer_commission(self):
        cfg = make_cfg(
            pricing_mode=StorefrontPricingMode.MANUAL,
            manual_buy_price_toman=10_000_000,
            manual_sell_price_toman=9_000_000,
        )
        customer = make_customer(
            commodity_commissions_toman={"9": 200_000},
            commission_rate=Decimal("2.00"),
        )
        board = self.board(cfg, customer=customer, offers=[])
        item = board["items"][0]
        self.assertEqual(item["buy_price_toman"], 10_200_000)
        self.assertEqual(item["sell_price_toman"], 8_800_000)
        self.assertEqual(item["pricing_source"], "manual")

        legacy_customer = make_customer(commission_rate=Decimal("2.00"))
        legacy_board = self.board(cfg, customer=legacy_customer, offers=[])
        legacy_item = legacy_board["items"][0]
        self.assertEqual(legacy_item["buy_price_toman"], 10_000_000)
        self.assertEqual(legacy_item["sell_price_toman"], 9_000_000)
        self.assertEqual(legacy_item["pricing_source"], "manual")

    def test_effective_quantity_bounds_merge_commodity_and_customer(self):
        cfg = make_cfg(min_quantity=Decimal("1.000"), max_quantity=Decimal("5.000"))
        customer = make_customer(
            min_trade_quantity=Decimal("2.000"), max_trade_quantity=Decimal("10.000")
        )
        board = self.board(
            cfg,
            customer=customer,
            offers=[(9, "sell", 10_000), (9, "buy", 9_500)],
        )
        item = board["items"][0]
        self.assertEqual(item["min_quantity"], 2.0)
        self.assertEqual(item["max_quantity"], 5.0)

    def test_inverted_quantity_bounds_disable_the_item(self):
        cfg = make_cfg(min_quantity=Decimal("8.000"), max_quantity=Decimal("10.000"))
        customer = make_customer(
            min_trade_quantity=Decimal("2.000"), max_trade_quantity=Decimal("5.000")
        )
        board = self.board(
            cfg,
            customer=customer,
            offers=[(9, "sell", 10_000), (9, "buy", 9_500)],
        )
        item = board["items"][0]
        self.assertIsNone(item["buy_price_toman"])
        self.assertEqual(item["pricing_source"], "unavailable")


class OrderPlacementTests(unittest.TestCase):
    def manual_cfg(self, **overrides):
        data = {
            "pricing_mode": StorefrontPricingMode.MANUAL,
            "manual_buy_price_toman": 10_000_000,
            "manual_sell_price_toman": 9_000_000,
        }
        data.update(overrides)
        return make_cfg(**data)

    def place(self, db, *, cfg_ok=True, customer=None, storefront=None, **kwargs):
        params = {
            "storefront": storefront or make_storefront(),
            "customer": customer or make_customer(),
            "commodity_id": 9,
            "side": "buy",
            "quantity": "1.000",
            "now": NOW,
        }
        params.update(kwargs)
        return _run(ops.place_customer_order(db, **params))

    def assert_raises_domain(self, db, *, status, code, **kwargs):
        with self.assertRaises(BrokerStorefrontError) as ctx:
            self.place(db, **kwargs)
        self.assertEqual(ctx.exception.status_code, status)
        self.assertEqual(ctx.exception.code, code)
        return ctx.exception

    def test_closed_or_inactive_storefront_is_rejected(self):
        for storefront in (
            make_storefront(is_trading_open=False),
            make_storefront(is_active=False),
        ):
            with self.subTest(is_trading_open=storefront.is_trading_open):
                self.assert_raises_domain(
                    FakeAsyncDB([]),
                    status=409,
                    code="storefront_trading_closed",
                    storefront=storefront,
                )

    def test_inactive_and_restricted_customers_are_rejected(self):
        self.assert_raises_domain(
            FakeAsyncDB([]),
            status=403,
            code="customer_inactive",
            customer=make_customer(is_active=False),
        )
        self.assert_raises_domain(
            FakeAsyncDB([]),
            status=403,
            code="customer_trading_restricted",
            customer=make_customer(
                trading_restricted_until=NOW + timedelta(hours=1)
            ),
        )

    def test_invalid_side_and_quantity_are_rejected(self):
        self.assert_raises_domain(
            FakeAsyncDB([]), status=400, code="invalid_side", side="hold"
        )
        self.assert_raises_domain(
            FakeAsyncDB([]), status=400, code="quantity_not_positive", quantity="0"
        )

    def test_invalid_idempotency_key_is_rejected(self):
        self.assert_raises_domain(
            FakeAsyncDB([]),
            status=400,
            code="invalid_idempotency_key",
            idempotency_key="bad\x00key",
        )

    def test_idempotent_replay_returns_existing_order(self):
        existing = SimpleNamespace(id=77, order_public_id="TH-EXISTING")
        customer = make_customer()
        db = FakeAsyncDB(
            [
                FakeExecuteResult(scalar_one_value=customer),
                FakeExecuteResult(scalar_one_value=existing),
            ]
        )
        order, created = self.place(db, customer=customer, idempotency_key="abc-123")
        self.assertIs(order, existing)
        self.assertFalse(created)
        self.assertEqual(db.added, [])

    def test_missing_and_disabled_commodity_are_rejected(self):
        customer = make_customer()
        self.assert_raises_domain(
            FakeAsyncDB(
                [
                    FakeExecuteResult(scalar_one_value=customer),
                    FakeExecuteResult(scalar_one_value=None),
                ]
            ),
            customer=customer,
            status=404,
            code="commodity_not_found",
        )
        self.assert_raises_domain(
            FakeAsyncDB(
                [
                    FakeExecuteResult(scalar_one_value=customer),
                    FakeExecuteResult(scalar_one_value=self.manual_cfg(is_enabled=False)),
                ]
            ),
            customer=customer,
            status=409,
            code="commodity_disabled",
        )

    def test_quantity_outside_effective_bounds_is_rejected(self):
        customer = make_customer()
        self.assert_raises_domain(
            FakeAsyncDB(
                [
                    FakeExecuteResult(scalar_one_value=customer),
                    FakeExecuteResult(
                        scalar_one_value=self.manual_cfg(min_quantity=Decimal("2.000"))
                    ),
                ]
            ),
            customer=customer,
            status=400,
            code="quantity_below_minimum",
            quantity="1.000",
        )
        self.assert_raises_domain(
            FakeAsyncDB(
                [
                    FakeExecuteResult(scalar_one_value=customer),
                    FakeExecuteResult(
                        scalar_one_value=self.manual_cfg(max_quantity=Decimal("0.500"))
                    ),
                ]
            ),
            customer=customer,
            status=400,
            code="quantity_above_maximum",
            quantity="1.000",
        )

    def test_daily_trade_limit_is_enforced(self):
        customer = make_customer(max_daily_trades=2)
        db = FakeAsyncDB(
            [
                FakeExecuteResult(scalar_one_value=customer),
                FakeExecuteResult(scalar_one_value=self.manual_cfg()),
                FakeExecuteResult(scalar_one_value=2),
            ]
        )
        self.assert_raises_domain(
            db,
            status=409,
            code="daily_trade_limit_reached",
            customer=customer,
        )

    def test_unavailable_or_slipped_price_is_rejected(self):
        customer = make_customer()
        unavailable_db = FakeAsyncDB(
            [
                FakeExecuteResult(scalar_one_value=customer),
                FakeExecuteResult(scalar_one_value=make_cfg()),
                FakeExecuteResult(rows=[]),
            ]
        )
        with patch.object(ops, "_load_estimator_snapshot", return_value=None):
            self.assert_raises_domain(
                unavailable_db,
                customer=customer,
                status=409,
                code="market_price_unavailable",
            )

        slipped_db = FakeAsyncDB(
            [
                FakeExecuteResult(scalar_one_value=customer),
                FakeExecuteResult(scalar_one_value=self.manual_cfg()),
            ]
        )
        error = self.assert_raises_domain(
            slipped_db,
            customer=customer,
            status=409,
            code="price_changed",
            expected_price_toman=9_999_000,
        )
        self.assertIn("10,000,000", error.detail)

    def test_manual_approval_creates_pending_order_with_expiry(self):
        cfg = self.manual_cfg()
        customer = make_customer()
        db = FakeAsyncDB(
            [
                FakeExecuteResult(scalar_one_value=customer),
                FakeExecuteResult(scalar_one_value=None),
                FakeExecuteResult(scalar_one_value=cfg),
            ]
        )
        order, created = self.place(
            db,
            customer=customer,
            idempotency_key="  key-1  ",
            customer_note="  خرید سریع  ",
            expected_price_toman=10_000_000,
        )
        self.assertTrue(created)
        self.assertIs(order.broker_customer, customer)
        self.assertEqual(order.status, BrokerOrderStatus.PENDING)
        self.assertEqual(order.decided_at, None)
        self.assertEqual(order.expires_at, NOW + timedelta(seconds=60))
        self.assertEqual(order.idempotency_key, "key-1")
        self.assertEqual(order.customer_note, "خرید سریع")
        self.assertEqual(order.base_reference_price_toman, 10_000_000)
        self.assertEqual(order.quoted_price_toman, 10_000_000)
        self.assertEqual(order.total_amount_toman, 10_000_000)
        self.assertEqual(order.commission_rate_snapshot, Decimal("0.00"))
        self.assertIsNotNone(order.id)
        self.assertEqual(db.flush_count, 1)

    def test_auto_approve_order_is_approved_immediately(self):
        customer = make_customer()
        db = FakeAsyncDB(
            [
                FakeExecuteResult(scalar_one_value=customer),
                FakeExecuteResult(scalar_one_value=make_cfg()),
                FakeExecuteResult(rows=[(9, "sell", 10_000), (9, "buy", 9_500)]),
            ]
        )
        order, created = self.place(
            db,
            customer=customer,
            storefront=make_storefront(
                order_approval_mode=StorefrontOrderApprovalMode.AUTO_APPROVE
            ),
        )
        self.assertTrue(created)
        self.assertEqual(order.status, BrokerOrderStatus.APPROVED)
        self.assertEqual(order.decided_at, NOW)
        self.assertIsNone(order.expires_at)
        self.assertEqual(order.quoted_price_toman, 10_000_000)

    def test_order_uses_customer_commission_snapshot(self):
        customer = make_customer(
            commodity_commissions_toman={"9": 200_000},
            commission_rate=Decimal("2.00"),
        )
        db = FakeAsyncDB(
            [
                FakeExecuteResult(scalar_one_value=customer),
                FakeExecuteResult(scalar_one_value=self.manual_cfg()),
            ]
        )
        order, _created = self.place(db, customer=customer)
        self.assertEqual(order.quoted_price_toman, 10_200_000)
        self.assertEqual(order.commission_amount_toman_snapshot, 200_000)
        self.assertEqual(order.commission_rate_snapshot, Decimal("0.00"))
        self.assertEqual(order.total_amount_toman, 10_200_000)

        legacy_customer = make_customer(commission_rate=Decimal("2.00"))
        legacy_db = FakeAsyncDB(
            [
                FakeExecuteResult(scalar_one_value=legacy_customer),
                FakeExecuteResult(scalar_one_value=self.manual_cfg()),
            ]
        )
        legacy_order, _created = self.place(legacy_db, customer=legacy_customer)
        self.assertEqual(legacy_order.quoted_price_toman, 10_000_000)
        self.assertEqual(legacy_order.commission_amount_toman_snapshot, 0)
        self.assertEqual(legacy_order.commission_rate_snapshot, Decimal("0.00"))
        self.assertEqual(legacy_order.total_amount_toman, 10_000_000)

    def test_order_locks_customer_row_for_update_and_rejects_inverted_quote(self):
        customer = make_customer()
        auto_db = FakeAsyncDB(
            [
                FakeExecuteResult(scalar_one_value=customer),
                FakeExecuteResult(scalar_one_value=make_cfg()),
                FakeExecuteResult(rows=[(9, "sell", 9_000), (9, "buy", 9_500)]),
            ]
        )
        self.assert_raises_domain(
            auto_db,
            customer=customer,
            status=409,
            code="market_price_unavailable",
        )
        lock_sql = str(
            auto_db.executed_statements[0].compile(dialect=postgresql.dialect())
        ).upper()
        self.assertIn("FOR UPDATE", lock_sql)

        manual_db = FakeAsyncDB(
            [
                FakeExecuteResult(scalar_one_value=customer),
                FakeExecuteResult(
                    scalar_one_value=self.manual_cfg(
                        manual_buy_price_toman=9_000_000,
                        manual_sell_price_toman=9_500_000,
                    )
                ),
            ]
        )
        self.assert_raises_domain(
            manual_db,
            customer=customer,
            status=409,
            code="market_price_unavailable",
        )

    def test_multiline_customer_note_is_preserved_and_control_char_rejected(self):
        customer = make_customer()
        db = FakeAsyncDB(
            [
                FakeExecuteResult(scalar_one_value=customer),
                FakeExecuteResult(scalar_one_value=self.manual_cfg()),
            ]
        )
        order, _created = self.place(
            db, customer=customer, customer_note="خط ۱\r\nخط ۲"
        )
        self.assertEqual(order.customer_note, "خط ۱\nخط ۲")
        self.assert_raises_domain(
            FakeAsyncDB([]),
            customer=customer,
            status=400,
            code="unsafe_customer_note",
            customer_note="bad\x07note",
        )

    def test_create_order_recovers_from_concurrent_idempotency_integrity_error(self):
        storefront = make_storefront()
        customer = make_customer()
        existing = SimpleNamespace(
            id=88,
            order_public_id="TH-CONCURRENT",
            storefront_id=5,
            commodity_id=9,
            commodity_name_snapshot="امام",
            side=BrokerOrderSide.BUY,
            quantity=Decimal("1.000"),
            base_reference_price_toman=10_000_000,
            quoted_price_toman=10_000_000,
            commission_rate_snapshot=Decimal("0.00"),
            total_amount_toman=10_000_000,
            status=BrokerOrderStatus.PENDING,
            customer_note=None,
            rejection_reason=None,
            expires_at=NOW + timedelta(seconds=60),
            decided_at=None,
            created_at=NOW,
            version_id=1,
        )
        db = FakeAsyncDB([FakeExecuteResult(scalar_one_value=existing)])

        async def _commit_race():
            raise IntegrityError("duplicate key", {}, Exception("dup"))

        db.commit = _commit_race
        claims = auth.decode_storefront_token(
            auth.create_storefront_token_pair(
                storefront_id=5, subdomain="ali-gold", customer_id=7
            )["access_token"],
            expected_token_type=auth.STOREFRONT_ACCESS_TOKEN_TYPE,
            expected_storefront_id=5,
            expected_subdomain="ali-gold",
        )
        fake_new = SimpleNamespace(**{**existing.__dict__, "id": 99})
        with (
            patch.object(
                storefront_router,
                "place_customer_order",
                new=AsyncMock(return_value=(fake_new, True)),
            ),
            patch.object(
                storefront_router, "publish_storefront_realtime_event"
            ) as mock_publish,
        ):
            resp = _run(
                storefront_router.create_order(
                    storefront_router.OrderCreateBody(
                        commodity_id=9,
                        side="buy",
                        quantity=Decimal("1.000"),
                        idempotency_key="race-key",
                    ),
                    current=(customer, claims),
                    storefront=storefront,
                    db=db,
                )
            )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(json.loads(resp.body)["order_public_id"], "TH-CONCURRENT")
        self.assertEqual(db.rollback_count, 1)
        mock_publish.assert_not_called()



class CustomerChatAndReceiptTests(unittest.TestCase):
    def test_receipt_lookup_is_scoped_to_both_storefront_and_customer(self):
        db = FakeAsyncDB([FakeExecuteResult(scalar_one_value=None)])
        with self.assertRaises(BrokerStorefrontError) as ctx:
            _run(
                ops.get_customer_receipt_message(
                    db,
                    storefront_id=5,
                    customer_id=7,
                    receipt_file_id="abc123",
                )
            )
        self.assertEqual(ctx.exception.status_code, 404)
        self.assertEqual(ctx.exception.code, "storefront_receipt_not_found")
        compiled = str(db.executed_statements[0])
        self.assertIn("broker_chat_messages.storefront_id", compiled)
        self.assertIn("broker_chat_messages.broker_customer_id", compiled)

    def test_receipt_lookup_returns_owned_message(self):
        message = make_message(
            receipt_file_id="abc123", receipt_file_path="uploads/x.jpg"
        )
        db = FakeAsyncDB([FakeExecuteResult(scalar_one_value=message)])
        result = _run(
            ops.get_customer_receipt_message(
                db,
                storefront_id=5,
                customer_id=7,
                receipt_file_id="abc123",
            )
        )
        self.assertIs(result, message)

    def test_send_chat_message_requires_content_and_sanitizes(self):
        db = FakeAsyncDB([FakeExecuteResult(scalar_one_value=make_customer())])
        with self.assertRaises(BrokerStorefrontError) as ctx:
            _run(
                ops.send_customer_chat_message(
                    db, storefront_id=5, customer_id=7, text="   "
                )
            )
        self.assertEqual(ctx.exception.code, "empty_chat_message")

        db = FakeAsyncDB([FakeExecuteResult(scalar_one_value=make_customer())])
        with self.assertRaises(BrokerStorefrontError) as ctx:
            _run(
                ops.send_customer_chat_message(
                    db, storefront_id=5, customer_id=7, text="<script>"
                )
            )
        self.assertEqual(ctx.exception.code, "unsafe_chat_text")
        self.assertEqual(db.added, [])

    def test_send_chat_message_persists_customer_message(self):
        db = FakeAsyncDB([FakeExecuteResult(scalar_one_value=make_customer())])
        message = _run(
            ops.send_customer_chat_message(
                db, storefront_id=5, customer_id=7, text="  سلام  "
            )
        )
        self.assertEqual(message.sender_role, BrokerChatSenderRole.CUSTOMER)
        self.assertEqual(message.text, "سلام")
        self.assertTrue(message.is_read_by_customer)
        self.assertFalse(message.is_read_by_broker)
        self.assertEqual(len(db.added), 1)

    def test_send_chat_message_rejects_foreign_related_order(self):
        db = FakeAsyncDB(
            [
                FakeExecuteResult(scalar_one_value=make_customer()),
                FakeExecuteResult(scalar_one_value=None),
            ]
        )
        with self.assertRaises(BrokerStorefrontError) as ctx:
            _run(
                ops.send_customer_chat_message(
                    db,
                    storefront_id=5,
                    customer_id=7,
                    text="رسید",
                    related_order_id=123,
                )
            )
        self.assertEqual(ctx.exception.status_code, 404)
        self.assertEqual(ctx.exception.code, "related_order_not_found")
        self.assertEqual(db.added, [])

    def test_list_chat_messages_marks_broker_messages_read(self):
        unread = make_message(id=22, is_read_by_customer=False)
        db = FakeAsyncDB([FakeExecuteResult(values=[unread])])
        messages = _run(
            ops.list_customer_chat_messages(db, storefront_id=5, customer_id=7)
        )
        self.assertTrue(messages.marked_read)
        self.assertTrue(unread.is_read_by_customer)
        self.assertEqual(db.flush_count, 1)
        self.assertEqual([message.id for message in messages], [22])

        unread_again = make_message(id=23, is_read_by_customer=False)
        db = FakeAsyncDB([FakeExecuteResult(values=[unread_again])])
        messages = _run(
            ops.list_customer_chat_messages(
                db,
                storefront_id=5,
                customer_id=7,
                mark_read_by_customer=False,
            )
        )
        self.assertFalse(messages.marked_read)
        self.assertFalse(unread_again.is_read_by_customer)
        self.assertEqual(db.flush_count, 0)

    def test_list_customer_orders_scopes_and_validates_status(self):
        order = SimpleNamespace(
            id=1, created_at=datetime(2026, 1, 1, tzinfo=timezone.utc)
        )
        db = FakeAsyncDB([FakeExecuteResult(values=[order])])
        result = _run(
            ops.list_customer_orders(
                db, storefront_id=5, customer_id=7, status="pending"
            )
        )
        self.assertEqual(result, [order])
        compiled = str(db.executed_statements[0])
        self.assertIn("broker_orders.storefront_id", compiled)
        self.assertIn("broker_orders.broker_customer_id", compiled)

        with self.assertRaises(BrokerStorefrontError) as ctx:
            _run(
                ops.list_customer_orders(
                    FakeAsyncDB([]), storefront_id=5, customer_id=7, status="bogus"
                )
            )
        self.assertEqual(ctx.exception.code, "invalid_order_status")

    def test_multiline_chat_message_and_preflight_blocks_empty_or_control_chars(self):
        db = FakeAsyncDB([FakeExecuteResult(scalar_one_value=make_customer())])
        msg = _run(
            ops.send_customer_chat_message(
                db, storefront_id=5, customer_id=7, text="سلام\r\nفیش واریز"
            )
        )
        self.assertEqual(msg.text, "سلام\nفیش واریز")

        with self.assertRaises(HTTPException) as ctx:
            _run(
                storefront_router._preflight_customer_chat(
                    FakeAsyncDB([FakeExecuteResult(scalar_one_value=make_customer())]),
                    storefront_id=5,
                    customer_id=7,
                    text="   ",
                    related_order_id=None,
                    has_receipt=False,
                )
            )
        self.assertEqual(ctx.exception.status_code, 400)
        self.assertEqual(ctx.exception.headers["X-Error-Code"], "empty_chat_message")

        with self.assertRaises(HTTPException) as ctx2:
            _run(
                storefront_router._preflight_customer_chat(
                    FakeAsyncDB([FakeExecuteResult(scalar_one_value=make_customer())]),
                    storefront_id=5,
                    customer_id=7,
                    text="سلام\x07",
                    related_order_id=None,
                    has_receipt=True,
                )
            )
        self.assertEqual(ctx2.exception.status_code, 400)
        self.assertEqual(ctx2.exception.headers["X-Error-Code"], "unsafe_chat_text")


class PWAManifestAndShellTests(unittest.TestCase):
    def test_manifest_uses_branding_and_fallback_icons(self):
        manifest = pwa.build_storefront_manifest(
            make_storefront(brand_name="طلای علی", version_id=3)
        )
        self.assertEqual(manifest["name"], "طلای علی")
        self.assertEqual(manifest["short_name"], "طلای علی")
        self.assertEqual(manifest["lang"], "fa")
        self.assertEqual(manifest["dir"], "rtl")
        self.assertEqual(manifest["theme_color"], "#8C5A00")
        self.assertEqual(manifest["background_color"], "#FCF9F4")
        self.assertEqual(manifest["display_override"], ["standalone", "minimal-ui"])
        self.assertIs(manifest["prefer_related_applications"], False)
        self.assertEqual(
            manifest["launch_handler"], {"client_mode": ["focus-existing", "auto"]}
        )
        self.assertEqual(manifest["start_url"], "/")
        self.assertEqual(
            manifest["icons"],
            [
                {
                    "src": "/pwa-192x192.png",
                    "sizes": "192x192",
                    "type": "image/png",
                    "purpose": "any",
                },
                {
                    "src": "/pwa-512x512.png",
                    "sizes": "512x512",
                    "type": "image/png",
                    "purpose": "any",
                },
                {
                    "src": "/pwa-192x192.png",
                    "sizes": "192x192",
                    "type": "image/png",
                    "purpose": "maskable",
                },
                {
                    "src": "/pwa-512x512.png",
                    "sizes": "512x512",
                    "type": "image/png",
                    "purpose": "maskable",
                },
            ],
        )

    def test_manifest_versions_custom_icons(self):
        manifest = pwa.build_storefront_manifest(
            make_storefront(
                icon_192_file_path="uploads/storefront/logos/5/a.png",
                icon_512_file_path="uploads/storefront/logos/5/b.png",
                primary_color="#8c5a00",
            )
        )
        self.assertEqual(
            [(icon["src"], icon["purpose"]) for icon in manifest["icons"]],
            [
                ("/api/storefront/public/icon-192.png?v=3", "any"),
                ("/api/storefront/public/icon-512.png?v=3", "any"),
                ("/api/storefront/public/icon-192.png?v=3", "maskable"),
                ("/api/storefront/public/icon-512.png?v=3", "maskable"),
            ],
        )
        self.assertEqual(manifest["theme_color"], "#8C5A00")

    def test_html_shell_escapes_xss_and_injects_pwa_metadata(self):
        storefront = make_storefront(
            brand_name='<script>alert("x")</script>',
            welcome_note="خوش آمدید </script> <b>",
            contact_phone='021" onx="1',
            primary_color="#8c5a00",
        )
        template = (
            '<!doctype html><html lang="fa" dir="rtl"><head>'
            "<title>Old</title>"
            '<meta name="theme-color" content="#000000">'
            '</head><body><div id="app"></div></body></html>'
        )
        document = pwa.render_storefront_html_shell(template, storefront)

        self.assertIn("<title>&lt;script&gt;", document)
        self.assertNotIn("<title><script>", document)
        self.assertNotIn('content="<script>', document)
        self.assertEqual(document.count('content="#8C5A00"'), 1)
        self.assertIn('<meta name="apple-mobile-web-app-title"', document)
        self.assertIn('<meta name="application-name"', document)
        self.assertIn('<link rel="manifest" href="/manifest.webmanifest">', document)
        self.assertIn('id="storefront-bootstrap"', document)
        self.assertIn("<\\/script>", document)
        # Only the bootstrap closing tag remains literal.
        self.assertEqual(document.count("</script>"), 1)
        self.assertNotIn('021" onx="1', document)

    def test_html_shell_handles_regex_special_characters_in_brand(self):
        storefront = make_storefront(
            brand_name="back\\slash\\g<1> & co",
            welcome_note="note \\1 \\g<0>",
        )
        template = "<html><head><title>Old</title></head><body></body></html>"
        document = pwa.render_storefront_html_shell(template, storefront)
        self.assertIn("back\\slash\\g&lt;1&gt; &amp; co", document)
        self.assertIn('id="storefront-bootstrap"', document)

    def test_not_found_and_suspended_pages_escape_inputs(self):
        not_found = pwa.render_storefront_not_found_html("<evil>")
        self.assertIn("&lt;evil&gt;", not_found)
        self.assertNotIn("<evil>", not_found)

        suspended = pwa.render_storefront_suspended_html("<b>brand</b>")
        self.assertIn("&lt;b&gt;brand&lt;/b&gt;", suspended)
        self.assertNotIn("<b>brand</b>", suspended)

    def test_html_shell_deduplicates_links_meta_and_uses_fallback_touch_icon(self):
        storefront = make_storefront(
            welcome_note="خوش آمدید",
            contact_phone="0218888",
            icon_192_file_path=None,
        )
        template = (
            '<!doctype html><html lang="fa" dir="rtl"><head>'
            "<title>Old</title>"
            '<meta name="description" content="old">'
            '<link rel="icon" type="image/svg+xml" href="/favicon.svg">'
            '<link rel="manifest" href="/old.webmanifest">'
            '<link rel="apple-touch-icon" href="/old-icon.png">'
            '<script id="storefront-bootstrap" type="application/json">{}</script>'
            "</head><body></body></html>"
        )
        document = pwa.render_storefront_html_shell(template, storefront)
        self.assertEqual(document.count('rel="manifest"'), 1)
        self.assertEqual(document.count('rel="apple-touch-icon"'), 1)
        self.assertEqual(document.count('name="description"'), 1)
        self.assertEqual(document.count('id="storefront-bootstrap"'), 1)
        self.assertIn('href="/pwa-192x192.png"', document)
        self.assertIn('href="/favicon.svg"', document)
        self.assertIn("خوش آمدید", document)

        custom_storefront = make_storefront(
            icon_192_file_path="uploads/storefront/logos/5/i192.png",
            version_id=7,
        )
        custom_document = pwa.render_storefront_html_shell(template, custom_storefront)
        self.assertEqual(custom_document.count('rel="icon"'), 1)
        self.assertIn(
            '<link rel="icon" href="/api/storefront/public/icon-192.png?v=7">',
            custom_document,
        )
        self.assertIn(
            '<link rel="apple-touch-icon" href="/api/storefront/public/icon-192.png?v=7">',
            custom_document,
        )
        self.assertNotIn("/favicon.svg", custom_document)

    def test_public_payload_order_serializer_and_me_include_complete_fields(self):
        storefront = make_storefront(
            order_timeout_seconds=90,
            logo_file_path="uploads/storefront/logos/5/logo.png",
            icon_192_file_path="uploads/storefront/logos/5/i192.png",
            icon_512_file_path="uploads/storefront/logos/5/i512.png",
            version_id=7,
        )
        pub = storefront_router._storefront_public_payload(storefront)
        self.assertEqual(pub["order_timeout_seconds"], 90)
        self.assertEqual(pub["logo_url"], "/api/storefront/public/logo?v=7")
        self.assertEqual(pub["icon_192_url"], "/api/storefront/public/icon-192.png?v=7")
        self.assertEqual(pub["icon_512_url"], "/api/storefront/public/icon-512.png?v=7")

        order = SimpleNamespace(
            id=1,
            order_public_id="TH-1",
            storefront_id=5,
            commodity_id=9,
            commodity_name_snapshot="امام",
            side=BrokerOrderSide.BUY,
            quantity=Decimal("1.000"),
            base_reference_price_toman=10_000_000,
            quoted_price_toman=10_000_000,
            commission_rate_snapshot=Decimal("0.50"),
            total_amount_toman=10_000_000,
            status=BrokerOrderStatus.PENDING,
            customer_note=None,
            rejection_reason=None,
            expires_at=NOW + timedelta(seconds=60),
            decided_at=None,
            created_at=NOW,
            version_id=1,
        )
        serialized = storefront_router._serialize_order(order)
        self.assertEqual(serialized["created_at"], NOW.isoformat())
        self.assertNotIn("commission_rate_snapshot", serialized)
        self.assertNotIn("base_reference_price_toman", serialized)
        self.assertEqual(serialized["settlement_type"], "cash")

        customer = make_customer(commission_rate=Decimal("1.50"))
        claims = SimpleNamespace(customer_id=7)
        me_payload = _run(
            storefront_router.me(current=(customer, claims), storefront=storefront)
        )
        self.assertNotIn("effective_commission_rate", me_payload)
        self.assertNotIn("commission_rate", me_payload)
        self.assertIn("market_header_message", me_payload)
        self.assertIn("entry_notice", me_payload)

    def test_versioned_public_media_is_immutable_and_unversioned_logo_is_short_cached(self):
        storefront = make_storefront(
            logo_file_path="uploads/storefront/logos/5/logo.png",
            icon_192_file_path="uploads/storefront/logos/5/icon-192.png",
            icon_512_file_path="uploads/storefront/logos/5/icon-512.png",
        )
        with tempfile.TemporaryDirectory() as tmp:
            resolved = Path(tmp) / "media.png"
            resolved.write_bytes(b"png-bytes")
            with patch.object(
                storefront_router,
                "resolve_contained_storefront_file",
                return_value=resolved,
            ):
                logo_v10 = _run(
                    storefront_router.public_logo(v="10", storefront=storefront)
                )
                logo_unversioned = _run(
                    storefront_router.public_logo(v=None, storefront=storefront)
                )
                icon_192_v = _run(
                    storefront_router.public_icon_192(v="10", storefront=storefront)
                )
                icon_512_v = _run(
                    storefront_router.public_icon_512(v="10", storefront=storefront)
                )

        self.assertEqual(
            logo_v10.headers["cache-control"],
            "public, max-age=31536000, immutable",
        )
        self.assertEqual(
            icon_192_v.headers["cache-control"],
            "public, max-age=31536000, immutable",
        )
        self.assertEqual(
            icon_512_v.headers["cache-control"],
            "public, max-age=31536000, immutable",
        )
        self.assertEqual(logo_unversioned.headers["cache-control"], "public, max-age=300")
        self.assertEqual(logo_v10.headers["x-content-type-options"], "nosniff")


class StorefrontHostResponseTests(unittest.TestCase):
    def response(self, db, host, full_path="", dist=None):
        return _run(
            pwa.storefront_host_response(
                db, host=host, full_path=full_path, storefront_dist_dir=dist
            )
        )

    def test_main_app_host_returns_none(self):
        self.assertIsNone(self.response(FakeAsyncDB([]), "coin.gold-trade.ir"))
        self.assertIsNone(self.response(FakeAsyncDB([]), "www.gold-trade.ir"))

    def test_apex_landing_and_unknown_subdomain(self):
        apex = self.response(FakeAsyncDB([]), "talahub.net")
        self.assertIsInstance(apex, HTMLResponse)
        self.assertEqual(apex.status_code, 200)

        www = self.response(FakeAsyncDB([]), "www.talahub.net")
        self.assertEqual(www.status_code, 200)

        missing = self.response(
            FakeAsyncDB([FakeExecuteResult(scalar_one_value=None)]),
            "nobody.talahub.net",
        )
        self.assertIsInstance(missing, HTMLResponse)
        self.assertEqual(missing.status_code, 404)

    def test_suspended_storefronts_return_503(self):
        for storefront, owner in (
            (make_storefront(is_active=False), make_owner()),
            (make_storefront(), make_owner(can_use_storefront=False)),
            (make_storefront(), make_owner(is_deleted=True)),
        ):
            with self.subTest(owner=owner):
                storefront.owner_user = owner
                response = self.response(
                    FakeAsyncDB([FakeExecuteResult(scalar_one_value=storefront)]),
                    "ali-gold.talahub.net",
                )
                self.assertIsInstance(response, HTMLResponse)
                self.assertEqual(response.status_code, 503)

    def test_manifest_and_probe_paths(self):
        storefront = make_storefront()
        storefront.owner_user = make_owner()
        db = FakeAsyncDB([FakeExecuteResult(scalar_one_value=storefront)])
        manifest = self.response(db, "ali-gold.talahub.net", "manifest.webmanifest")
        self.assertIsInstance(manifest, JSONResponse)
        self.assertEqual(manifest.media_type, "application/manifest+json")
        self.assertEqual(manifest.headers["cache-control"], "no-cache, must-revalidate")
        self.assertEqual(json.loads(manifest.body)["name"], "طلای علی")

        probe = self.response(FakeAsyncDB([]), "ali-gold.talahub.net", "api/secrets")
        self.assertIsInstance(probe, JSONResponse)
        self.assertEqual(probe.status_code, 404)
        docs_probe = self.response(
            FakeAsyncDB([]), "ali-gold.talahub.net", "openapi.json"
        )
        self.assertEqual(docs_probe.status_code, 404)

    def test_dist_index_and_stale_js_behaviour(self):
        storefront = make_storefront()
        storefront.owner_user = make_owner()
        with tempfile.TemporaryDirectory() as tmp:
            dist = Path(tmp)
            (dist / "index.html").write_text(
                "<html><head><title>Main</title></head><body></body></html>",
                encoding="utf-8",
            )
            page = self.response(
                FakeAsyncDB([FakeExecuteResult(scalar_one_value=storefront)]),
                "ali-gold.talahub.net",
                "orders/123",
                dist=dist,
            )
            self.assertIsInstance(page, HTMLResponse)
            self.assertEqual(page.status_code, 200)
            self.assertIn("طلای علی", page.body.decode("utf-8"))
            self.assertEqual(
                page.headers["cache-control"], "no-store, no-cache, must-revalidate"
            )
            self.assertEqual(page.headers["referrer-policy"], "no-referrer")

            stale = self.response(
                FakeAsyncDB([FakeExecuteResult(scalar_one_value=storefront)]),
                "ali-gold.talahub.net",
                "assets/old.js",
                dist=dist,
            )
            self.assertIsInstance(stale, Response)
            self.assertEqual(stale.status_code, 410)

    def test_sw_file_response_headers_and_inactive_states(self):
        storefront = make_storefront()
        storefront.owner_user = make_owner()
        with tempfile.TemporaryDirectory() as tmp:
            dist = Path(tmp)
            (dist / "sw.js").write_text(
                "self.addEventListener('install', () => self.skipWaiting());",
                encoding="utf-8",
            )
            response = self.response(
                FakeAsyncDB([FakeExecuteResult(scalar_one_value=storefront)]),
                "ali-gold.talahub.net",
                "sw.js",
                dist=dist,
            )
            self.assertIsInstance(response, FileResponse)
            self.assertEqual(response.media_type, "application/javascript")
            self.assertEqual(response.headers["cache-control"], "no-cache, must-revalidate")
            self.assertEqual(response.headers["service-worker-allowed"], "/")
            self.assertEqual(response.headers["referrer-policy"], "no-referrer")

        suspended = make_storefront(is_active=False)
        suspended.owner_user = make_owner()
        suspended_response = self.response(
            FakeAsyncDB([FakeExecuteResult(scalar_one_value=suspended)]),
            "ali-gold.talahub.net",
            "sw.js",
        )
        self.assertEqual(suspended_response.status_code, 503)

        unknown_response = self.response(
            FakeAsyncDB([FakeExecuteResult(scalar_one_value=None)]),
            "nobody.talahub.net",
            "sw.js",
        )
        self.assertEqual(unknown_response.status_code, 404)

    def test_unsafe_traversal_paths_return_404_even_without_dist_dir(self):
        for unsafe_path in ("../etc/passwd", "assets\\evil.js", "bad\x00file", "C:/secret"):
            with self.subTest(unsafe_path=unsafe_path):
                resp = self.response(
                    FakeAsyncDB([]), "ali-gold.talahub.net", unsafe_path, dist=None
                )
                self.assertIsInstance(resp, JSONResponse)
                self.assertEqual(resp.status_code, 404)


class _FakeRequest:
    def __init__(self, headers):
        self.headers = headers


class CrossBoundaryIntegrationTests(unittest.TestCase):
    def test_otp_token_dependency_board_and_order_chain(self):
        storefront = make_storefront()
        customer = make_customer()
        redis_client = FakeRedis()

        # 1) OTP verification issues a real token pair.
        redis_client.data["storefront:otp:code:5:09120000007"] = json.dumps(
            {"hash": auth._hash_otp(5, "09120000007", "123456"), "attempts": 0}
        )
        _verified, pair = _run(
            auth.verify_storefront_customer_otp(
                FakeAsyncDB([FakeExecuteResult(scalar_one_value=customer)]),
                redis_client,
                storefront=storefront,
                mobile_number="09120000007",
                code="123456",
            )
        )

        # 2) That access token authenticates the router dependency.
        request = _FakeRequest(
            {
                "host": "ali-gold.talahub.net",
                "authorization": f"Bearer {pair['access_token']}",
            }
        )
        with patch.object(storefront_router, "_redis_client", return_value=redis_client):
            authenticated_customer, claims = _run(
                storefront_router.get_current_storefront_customer(
                    request,
                    storefront=storefront,
                    db=FakeAsyncDB([FakeExecuteResult(scalar_one_value=customer)]),
                )
            )
        self.assertIs(authenticated_customer, customer)
        self.assertEqual(claims.customer_id, 7)

        # 3) The board quote becomes the order's expected price end-to-end.
        cfg = make_cfg(
            pricing_mode=StorefrontPricingMode.MANUAL,
            manual_buy_price_toman=10_000_000,
            manual_sell_price_toman=9_000_000,
        )
        board = _run(
            ops.build_storefront_price_board(
                FakeAsyncDB(
                    [FakeExecuteResult(values=[cfg]), FakeExecuteResult(rows=[])]
                ),
                storefront=storefront,
                customer=customer,
                now=NOW,
            )
        )
        quoted = board["items"][0]["buy_price_toman"]

        order, created = _run(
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
                side=BrokerOrderSide.BUY,
                quantity="2.000",
                expected_price_toman=quoted,
                now=NOW,
            )
        )
        self.assertTrue(created)
        self.assertEqual(order.quoted_price_toman, quoted)
        self.assertEqual(order.total_amount_toman, quoted * 2)


class RealtimeEventFilterTests(unittest.TestCase):
    def test_private_events_are_strictly_customer_scoped(self):
        event = {
            "event": "broker_storefront:order_created",
            "data": {"id": 1, "broker_customer_id": 7},
        }
        visible = storefront_router.storefront_event_visible_to_customer
        self.assertTrue(visible(event, 7))
        self.assertFalse(visible(event, 8))
        self.assertTrue(
            visible({"event": "x", "data": {"broker_customer_id": "7"}}, 7)
        )
        self.assertFalse(
            visible({"event": "x", "data": {"broker_customer_id": "abc"}}, 7)
        )
        self.assertFalse(
            visible({"event": "x", "data": {"broker_customer_id": True}}, 7)
        )

    def test_broadcast_board_events_reach_every_customer(self):
        for event_name in storefront_router.STOREFRONT_PUBLIC_BROADCAST_EVENTS:
            with self.subTest(event_name=event_name):
                board = {"event": event_name, "data": {"prices": []}}
                self.assertTrue(
                    storefront_router.storefront_event_visible_to_customer(board, 7)
                )
        self.assertFalse(
            storefront_router.storefront_event_visible_to_customer(
                {"event": "broker_storefront:unknown_private", "data": {"secret": 1}},
                7,
            )
        )
        self.assertFalse(
            storefront_router.storefront_event_visible_to_customer("bad", 7)
        )

    def test_ws_session_revalidation_rejects_expired_revoked_suspended_or_inactive(self):
        storefront = make_storefront()
        storefront.owner_user = make_owner()
        pair = auth.create_storefront_token_pair(
            storefront_id=5, subdomain="ali-gold", customer_id=7
        )
        claims = auth.decode_storefront_token(
            pair["access_token"],
            expected_token_type=auth.STOREFRONT_ACCESS_TOKEN_TYPE,
            expected_storefront_id=5,
            expected_subdomain="ali-gold",
        )
        redis_client = FakeRedis()

        class _SessionCtx:
            def __init__(self, db):
                self._db = db

            async def __aenter__(self):
                return self._db

            async def __aexit__(self, exc_type, exc, tb):
                return False

        # Valid session passes.
        valid_db = FakeAsyncDB(
            [
                FakeExecuteResult(scalar_one_value=storefront),
                FakeExecuteResult(scalar_one_value=7),
            ]
        )
        with patch.object(
            storefront_router, "AsyncSessionLocal", return_value=_SessionCtx(valid_db)
        ):
            self.assertIsNone(
                _run(
                    storefront_router._revalidate_storefront_ws_session(
                        redis_client,
                        claims=claims,
                        storefront_id=5,
                        host="ali-gold.talahub.net",
                    )
                )
            )

        # Suspended storefront fails with 4004.
        suspended_sf = make_storefront(is_active=False)
        suspended_sf.owner_user = make_owner()
        susp_db = FakeAsyncDB([FakeExecuteResult(scalar_one_value=suspended_sf)])
        with patch.object(
            storefront_router, "AsyncSessionLocal", return_value=_SessionCtx(susp_db)
        ):
            self.assertEqual(
                _run(
                    storefront_router._revalidate_storefront_ws_session(
                        redis_client,
                        claims=claims,
                        storefront_id=5,
                        host="ali-gold.talahub.net",
                    )
                ),
                (4004, "Storefront unavailable"),
            )

        # Deactivated customer fails with 4003.
        inactive_db = FakeAsyncDB(
            [
                FakeExecuteResult(scalar_one_value=storefront),
                FakeExecuteResult(scalar_one_value=None),
            ]
        )
        with patch.object(
            storefront_router, "AsyncSessionLocal", return_value=_SessionCtx(inactive_db)
        ):
            self.assertEqual(
                _run(
                    storefront_router._revalidate_storefront_ws_session(
                        redis_client,
                        claims=claims,
                        storefront_id=5,
                        host="ali-gold.talahub.net",
                    )
                ),
                (4003, "Customer unavailable"),
            )

        # Revoked JTI or expired claim fails with 4003 without touching DB.
        _run(auth.revoke_storefront_token_jti(redis_client, claims.jti, 60))
        self.assertEqual(
            _run(
                storefront_router._revalidate_storefront_ws_session(
                    redis_client,
                    claims=claims,
                    storefront_id=5,
                    host="ali-gold.talahub.net",
                )
            ),
            (4003, "Token revoked"),
        )
        expired_claims = auth.StorefrontTokenClaims(
            storefront_id=5,
            subdomain="ali-gold",
            customer_id=7,
            jti="fresh-jti",
            token_type=auth.STOREFRONT_ACCESS_TOKEN_TYPE,
            exp=1,
        )
        self.assertEqual(
            _run(
                storefront_router._revalidate_storefront_ws_session(
                    FakeRedis(),
                    claims=expired_claims,
                    storefront_id=5,
                    host="ali-gold.talahub.net",
                )
            ),
            (4003, "Token expired"),
        )


class MainWiringTests(unittest.TestCase):
    def test_storefront_prefixes_are_public_but_customer_api_is_not(self):
        import main

        for path in (
            "/api/storefront/public/bootstrap",
            "/api/storefront/public/logo",
            "/api/storefront/auth/request-otp",
            "/api/storefront/auth/verify-otp",
            "/api/storefront/manifest.webmanifest",
        ):
            with self.subTest(path=path):
                self.assertTrue(main._is_production_test_isolation_public_path(path))
        self.assertFalse(
            main._is_production_test_isolation_public_path("/api/storefront/orders")
        )

    def test_serve_frontend_and_root_delegate_to_host_classification(self):
        import ast

        source = (Path(__file__).resolve().parents[1] / "main.py").read_text()
        tree = ast.parse(source)
        functions = {
            node.name: node
            for node in ast.walk(tree)
            if isinstance(node, ast.AsyncFunctionDef)
        }
        for name in ("serve_frontend", "root"):
            with self.subTest(function=name):
                calls = [
                    node
                    for node in ast.walk(functions[name])
                    if isinstance(node, ast.Call)
                    and isinstance(node.func, ast.Name)
                    and node.func.id == "classify_storefront_host"
                ]
                self.assertEqual(len(calls), 1)


class ConsoleCommoditySyncTests(unittest.TestCase):
    def test_sync_storefront_estimator_commodities_returns_live_rows(self):
        storefront = make_storefront()
        row = make_cfg(
            id=11,
            commodity_id=9,
            display_order=0,
            pricing_mode=StorefrontPricingMode.AUTO_MARKET,
        )
        live_rows = {
            9: [
                {
                    "settlement_type": "cash",
                    "title": "نقد",
                    "label": "نقد",
                    "buy_price_toman": 10_000_000,
                    "sell_price_toman": 9_500_000,
                    "buy_available": True,
                    "sell_available": True,
                    "pricing_source": "market_offers",
                    "pricing_regime": "full_signal",
                }
            ]
        }
        db = FakeAsyncDB([])
        with patch.object(
            broker_console,
            "get_storefront_by_owner",
            AsyncMock(return_value=storefront),
        ), patch.object(
            broker_console,
            "lock_owned_storefront",
            AsyncMock(return_value=storefront),
        ), patch.object(
            broker_console,
            "ensure_default_storefront_commodities",
            AsyncMock(return_value=[row]),
        ) as ensure_mock, patch.object(
            broker_console,
            "build_console_commodity_live_rows",
            AsyncMock(return_value=live_rows),
        ) as live_mock, patch.object(
            broker_console, "_publish_board_updated"
        ) as publish_mock:
            result = _run(
                broker_console.sync_storefront_estimator_commodities(
                    current_user=SimpleNamespace(id=10),
                    db=db,
                )
            )
        ensure_mock.assert_awaited_once_with(db, storefront_id=5)
        live_mock.assert_awaited_once_with(
            db, storefront=storefront, configs=[row]
        )
        publish_mock.assert_called_once_with(5)
        self.assertEqual(db.commit_count, 1)
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]["commodity_id"], 9)
        self.assertEqual(result[0]["live_rows"], live_rows[9])
        self.assertEqual(result[0]["default_commission_toman"], 0)
        serialized = json.dumps(result, ensure_ascii=False, default=str).lower()
        self.assertNotIn("commission_rate", serialized)
        self.assertNotIn("base_reference_price_toman", serialized)


if __name__ == "__main__":
    unittest.main()
