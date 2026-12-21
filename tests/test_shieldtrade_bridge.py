"""Stage 3: ShieldTrade bridge, group-rule lifetime override, reservation hooks."""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from fastapi import BackgroundTasks, HTTPException
from fastapi.testclient import TestClient

from api.routers import trades
from api.routers import shieldtrade_bridge
from api.routers.trades import TradeCreate, _execute_trade_authoritatively
from core.config import settings
from core.db import get_db
from core.enums import SettlementType, UserAccountStatus, UserRole
from core.offer_lifecycle import (
    OfferLifecyclePhase,
    OfferRequestIntakePhase,
    classify_request_intake_phase,
    compute_lifecycle_deadlines,
    effective_normal_lifetime_minutes,
    offer_lifetime_end_epoch_sql,
    project_offer_lifecycle,
)
from core.services.offer_creation_service import OfferCreationOutcome
from core.services.offer_expiry_service import OfferExpiryCommand
from core.services.shieldtrade_bridge_client import (
    BridgeDecision,
    check_offer_available,
    is_bridged_offer,
    release_on_commit_failure,
    reserve_and_mark_traded,
)
from core.telegram_delivery_runtime_policy import TelegramDeliveryRuntimeMode
from models.offer import OfferStatus, OfferType
from models.offer_request import OfferRequestStatus
from models.trade import Trade


CREATED = datetime(2026, 12, 17, 12, 0, 0)


class FakeResult:
    def __init__(self, value=None, *, many=None):
        self._value = value
        self._many = many

    def scalar_one(self):
        return self._value

    def scalar_one_or_none(self):
        return self._value

    def scalars(self):
        values = self._many
        if values is None:
            values = [] if self._value is None else [self._value]
        return SimpleNamespace(all=lambda: values)


class FakeDB:
    def __init__(
        self,
        *,
        execute_results=None,
        get_results=None,
        commit_side_effect=None,
        scalar_result=None,
    ):
        self.execute_results = list(execute_results or [])
        self.get_results = list(get_results or [])
        self.scalar_result = scalar_result
        self.commit = AsyncMock(side_effect=commit_side_effect)
        self.rollback = AsyncMock()
        self.flush = AsyncMock()
        self.refresh = AsyncMock()
        self.added = []
        self.offer_requests = []

    async def execute(self, _stmt):
        if not self.execute_results:
            raise AssertionError("Unexpected execute() call")
        return self.execute_results.pop(0)

    async def get(self, _model, _id, **_kwargs):
        if not self.get_results:
            raise AssertionError("Unexpected get() call")
        return self.get_results.pop(0)

    async def scalar(self, _stmt):
        return self.scalar_result if self.scalar_result is not None else 1

    def add(self, item):
        if item.__class__.__name__ == "OfferRequest":
            self.offer_requests.append(item)
        else:
            self.added.append(item)


def make_user(**overrides):
    data = {
        "id": 12,
        "role": UserRole.STANDARD,
        "account_status": UserAccountStatus.ACTIVE,
        "deleted_at": None,
        "trading_restricted_until": None,
        "limitations_expire_at": None,
        "mobile_number": "09120000000",
        "account_name": "bridge_offerer",
        "telegram_id": 777,
    }
    data.update(overrides)
    return SimpleNamespace(**data)


def make_offer(**overrides):
    data = {
        "id": 7,
        "status": OfferStatus.ACTIVE,
        "user_id": 9,
        "quantity": 4,
        "remaining_quantity": 4,
        "is_wholesale": True,
        "lot_sizes": None,
        "offer_type": OfferType.SELL,
        "settlement_type": SettlementType.TOMORROW,
        "price": 123456,
        "offer_public_id": "ofr_bridge_7",
        "home_server": "foreign",
        "commodity_id": 1,
        "commodity": SimpleNamespace(name="Gold"),
        "user": SimpleNamespace(
            id=9,
            account_name="seller",
            mobile_number="09125555555",
            telegram_id=999,
        ),
        "external_source": "shieldtrade_group",
        "external_source_key": "stb-key-trade-1",
    }
    data.update(overrides)
    return SimpleNamespace(**data)


def make_context(owner_user, actor_user=None):
    actor = actor_user or owner_user
    return SimpleNamespace(
        owner_user=owner_user,
        actor_user=actor,
        relation=None,
        is_accountant_context=owner_user.id != actor.id,
    )


class UnixBridgeServer:
    def __init__(self, responder=None):
        self.responder = responder or (
            lambda path, payload: (200, {"allowed": True, "reply_message_id": 55})
        )
        self.requests = []
        self.server = None
        self.temp_dir = tempfile.mkdtemp(prefix="stb-bridge-")
        self.socket_path = os.path.join(self.temp_dir, "bridge.sock")

    async def start(self):
        self.server = await asyncio.start_unix_server(
            self._handle,
            path=self.socket_path,
        )
        return self

    async def stop(self):
        if self.server is not None:
            self.server.close()
            await self.server.wait_closed()
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    async def _handle(self, reader, writer):
        try:
            raw = await reader.readuntil(b"\r\n\r\n")
            lines = raw.decode("iso-8859-1").split("\r\n")
            request_line = lines[0].split(" ")
            method, path = request_line[0], request_line[1]
            headers = {}
            for line in lines[1:]:
                if ":" in line:
                    name, _, value = line.partition(":")
                    headers[name.strip().lower()] = value.strip()
            length = int(headers.get("content-length", "0") or "0")
            body = await reader.readexactly(length) if length > 0 else b""
            payload = json.loads(body.decode("utf-8")) if body else {}
            self.requests.append(
                {
                    "method": method,
                    "path": path,
                    "authorization": headers.get("authorization"),
                    "payload": payload,
                }
            )
            status, response = self.responder(path, payload)
            response_body = json.dumps(response).encode("utf-8")
            writer.write(
                (
                    f"HTTP/1.1 {status} OK\r\n"
                    "Content-Type: application/json\r\n"
                    f"Content-Length: {len(response_body)}\r\n"
                    "Connection: close\r\n\r\n"
                ).encode("ascii")
                + response_body
            )
            await writer.drain()
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except Exception:
                pass


class OfferLifetimeOverrideTests(unittest.TestCase):
    def test_effective_normal_lifetime_override_wins_over_global(self):
        offer = SimpleNamespace(normal_lifetime_minutes_override=2)
        self.assertEqual(effective_normal_lifetime_minutes(offer, 10), 2)
        self.assertEqual(effective_normal_lifetime_minutes(offer, 0), 2)
        self.assertEqual(
            effective_normal_lifetime_minutes(
                SimpleNamespace(normal_lifetime_minutes_override=None),
                10,
            ),
            10,
        )
        self.assertEqual(
            effective_normal_lifetime_minutes(
                SimpleNamespace(normal_lifetime_minutes_override=True),
                10,
            ),
            10,
        )

    def test_group_rule_2m_plus_3m_overrides_global_lifetime(self):
        offer = SimpleNamespace(
            created_at=CREATED,
            status=OfferStatus.ACTIVE,
            normal_lifetime_minutes_override=2,
            overtime_minutes_snapshot=3,
        )
        normal_deadline, final_deadline = compute_lifecycle_deadlines(
            CREATED,
            normal_lifetime_minutes=effective_normal_lifetime_minutes(offer, 10),
            overtime_minutes_snapshot=3,
        )
        self.assertEqual(normal_deadline, CREATED + timedelta(minutes=2))
        self.assertEqual(final_deadline, CREATED + timedelta(minutes=5))

        automatic = project_offer_lifecycle(
            offer,
            normal_lifetime_minutes=10,
            as_of=CREATED + timedelta(minutes=1),
        )
        self.assertEqual(automatic.phase, OfferLifecyclePhase.NORMAL)
        self.assertEqual(automatic.normal_lifetime_minutes, 2)
        self.assertEqual(
            automatic.final_deadline_ts,
            int(
                (CREATED + timedelta(minutes=5))
                .replace(tzinfo=timezone.utc)
                .timestamp()
            ),
        )
        self.assertTrue(automatic.accepts_automatic_trade)

        approval = project_offer_lifecycle(
            offer,
            normal_lifetime_minutes=0,
            as_of=CREATED + timedelta(minutes=2, seconds=30),
        )
        self.assertEqual(approval.phase, OfferLifecyclePhase.OVERTIME)
        self.assertFalse(approval.accepts_automatic_trade)
        self.assertTrue(approval.accepts_overtime_request)

        expired = project_offer_lifecycle(
            offer,
            normal_lifetime_minutes=0,
            as_of=CREATED + timedelta(minutes=5),
        )
        self.assertEqual(expired.phase, OfferLifecyclePhase.EXPIRED)
        self.assertTrue(expired.terminal_expiry_due)

    def test_intake_phase_boundaries_use_effective_override_lifetime(self):
        normal, final = compute_lifecycle_deadlines(
            CREATED,
            normal_lifetime_minutes=2,
            overtime_minutes_snapshot=3,
        )
        before = classify_request_intake_phase(
            receipt_at=normal - timedelta(seconds=1),
            normal_deadline_at=normal,
            final_deadline_at=final,
            overtime_minutes_snapshot=3,
        )
        inside = classify_request_intake_phase(
            receipt_at=normal + timedelta(seconds=1),
            normal_deadline_at=normal,
            final_deadline_at=final,
            overtime_minutes_snapshot=3,
        )
        at_final = classify_request_intake_phase(
            receipt_at=final,
            normal_deadline_at=normal,
            final_deadline_at=final,
            overtime_minutes_snapshot=3,
        )
        self.assertEqual(before, OfferRequestIntakePhase.AUTOMATIC)
        self.assertEqual(inside, OfferRequestIntakePhase.APPROVAL)
        self.assertEqual(at_final, OfferRequestIntakePhase.REJECTED)

    def test_offer_lifetime_end_epoch_sql_uses_override_column(self):
        from sqlalchemy.dialects import postgresql

        from models.offer import Offer

        expression = offer_lifetime_end_epoch_sql(
            Offer.created_at,
            Offer.overtime_minutes_snapshot,
            10,
            normal_override_column=Offer.normal_lifetime_minutes_override,
        )
        sql = str(
            expression.compile(
                dialect=postgresql.dialect(),
                compile_kwargs={"literal_binds": True},
            )
        )
        self.assertIn("coalesce(offers.normal_lifetime_minutes_override, 10)", sql)
        self.assertIn("coalesce(offers.overtime_minutes_snapshot, 0)", sql)


class ShieldTradeBridgeClientTests(unittest.IsolatedAsyncioTestCase):
    async def test_client_fails_closed_without_token_or_socket(self):
        with patch.object(settings, "shieldtrade_bridge_token", ""):
            decision = await check_offer_available("stb-missing-token")
        self.assertFalse(decision.allowed)
        self.assertEqual(decision.reason, "bridge_token_missing")

        with patch.object(settings, "shieldtrade_bridge_token", "secret"), patch.object(
            settings,
            "shieldtrade_bridge_socket_path",
            "/tmp/definitely-missing-shieldtrade-bridge.sock",
        ):
            decision = await check_offer_available("stb-missing-socket")
        self.assertFalse(decision.allowed)
        self.assertTrue(decision.reason)

    async def test_client_check_and_release_over_real_unix_socket(self):
        def responder(path, payload):
            if path == "/v1/check":
                return 200, {"allowed": True, "reply_message_id": 91}
            if path == "/v1/release-on-failure":
                return 200, {"released": True}
            return 404, {"reason": "not_found"}

        server = await UnixBridgeServer(responder).start()
        self.addAsyncCleanup(server.stop)
        with patch.object(
            settings,
            "shieldtrade_bridge_socket_path",
            server.socket_path,
        ), patch.object(
            settings,
            "shieldtrade_bridge_token",
            "bridge-secret",
        ):
            decision = await check_offer_available("stb-client-1")
            released = await release_on_commit_failure(
                "stb-client-1",
                reply_message_id=91,
            )

        self.assertTrue(decision.allowed)
        self.assertEqual(decision.reply_message_id, 91)
        self.assertTrue(released)
        self.assertEqual(
            [request["path"] for request in server.requests],
            ["/v1/check", "/v1/release-on-failure"],
        )
        self.assertEqual(
            server.requests[0]["authorization"],
            "Bearer bridge-secret",
        )
        self.assertEqual(
            server.requests[0]["payload"],
            {"external_source_key": "stb-client-1"},
        )
        self.assertEqual(
            server.requests[1]["payload"],
            {"external_source_key": "stb-client-1", "reply_message_id": 91},
        )

    def test_is_bridged_offer_shape(self):
        self.assertTrue(
            is_bridged_offer(
                SimpleNamespace(
                    external_source="shieldtrade_group",
                    external_source_key="stb-1",
                )
            )
        )
        self.assertFalse(
            is_bridged_offer(
                SimpleNamespace(
                    external_source="webapp",
                    external_source_key="stb-1",
                )
            )
        )
        self.assertFalse(
            is_bridged_offer(
                SimpleNamespace(
                    external_source="shieldtrade_group",
                    external_source_key="",
                )
            )
        )


class ShieldTradeBridgeEndpointTests(unittest.TestCase):
    TOKEN = "bridge-endpoint-secret"
    HEADERS = {"Authorization": f"Bearer {TOKEN}"}

    def _make_client(self, db):
        from main import app

        async def _override_db():
            yield db

        app.dependency_overrides[get_db] = _override_db
        self.addCleanup(lambda: app.dependency_overrides.pop(get_db, None))
        return TestClient(app, raise_server_exceptions=False)

    def _payload(self, **overrides):
        data = {
            "external_source_key": "stb-group-msg-1",
            "chat_id": -100123456,
            "message_id": 42,
            "telegram_user_id": 777,
            "side": "buy",
            "commodity_code": "IMAM",
            "quantity": 5,
            "price": 123450,
            "settlement_type": "cash",
            "normal_lifetime_minutes": 2,
            "overtime_minutes": 3,
            "notes": "گروهی",
        }
        data.update(overrides)
        return data

    def test_bridge_auth_requires_bearer_and_rejects_forwarded_requests(self):
        db = FakeDB()
        client = self._make_client(db)
        with patch.object(settings, "shieldtrade_bridge_token", self.TOKEN):
            response = client.post(
                "/api/internal/shieldtrade-bridge/offers",
                json=self._payload(),
            )
            self.assertEqual(response.status_code, 401)

            forwarded = client.post(
                "/api/internal/shieldtrade-bridge/offers",
                json=self._payload(),
                headers={**self.HEADERS, "X-Forwarded-For": "203.0.113.9"},
            )
            self.assertEqual(forwarded.status_code, 403)
            self.assertEqual(forwarded.json()["detail"], "shieldtrade_bridge_proxy_forbidden")

            x_real_ip = client.post(
                "/api/internal/shieldtrade-bridge/offers",
                json=self._payload(),
                headers={**self.HEADERS, "X-Real-IP": "203.0.113.9"},
            )
            self.assertEqual(x_real_ip.status_code, 403)
            self.assertEqual(x_real_ip.json()["detail"], "shieldtrade_bridge_proxy_forbidden")

            rfc_forwarded = client.post(
                "/api/internal/shieldtrade-bridge/offers",
                json=self._payload(),
                headers={**self.HEADERS, "Forwarded": "for=203.0.113.9"},
            )
            self.assertEqual(rfc_forwarded.status_code, 403)
            self.assertEqual(rfc_forwarded.json()["detail"], "shieldtrade_bridge_proxy_forbidden")

    def test_bridge_auth_client_ip_allowlist(self):
        def _fake_request(host, headers=None):
            return SimpleNamespace(
                client=SimpleNamespace(host=host),
                headers=headers or {"authorization": f"Bearer {self.TOKEN}"},
            )

        with patch.object(settings, "shieldtrade_bridge_token", self.TOKEN):
            for allowed_ip in ("127.0.0.1", "::1", "testclient", "172.18.0.1"):
                asyncio.run(
                    shieldtrade_bridge.require_shieldtrade_bridge_auth(
                        _fake_request(allowed_ip)
                    )
                )
            for blocked_ip in ("203.0.113.5", "8.8.8.8", "10.0.0.5", "not-an-ip", ""):
                with self.assertRaises(HTTPException) as caught:
                    asyncio.run(
                        shieldtrade_bridge.require_shieldtrade_bridge_auth(
                            _fake_request(blocked_ip)
                        )
                    )
                self.assertEqual(caught.exception.status_code, 403)
                self.assertEqual(
                    caught.exception.detail,
                    "shieldtrade_bridge_loopback_required",
                )

    def test_create_bridge_offer_rejects_stale_source_message_ts(self):
        db = FakeDB()
        client = self._make_client(db)
        stale_ts = int(datetime.now(timezone.utc).timestamp()) - 300
        with patch.object(settings, "shieldtrade_bridge_token", self.TOKEN):
            response = client.post(
                "/api/internal/shieldtrade-bridge/offers",
                json=self._payload(source_message_ts=stale_ts),
                headers=self.HEADERS,
            )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.json(),
            {"accepted": False, "reason": "stale_offer"},
        )

    def test_create_bridge_offer_accepts_fresh_source_message_ts(self):
        user = make_user()
        commodity = SimpleNamespace(id=1, name="امام")
        db = FakeDB(
            execute_results=[
                FakeResult(user),
                FakeResult(commodity),
                FakeResult(None),
            ]
        )
        offer = SimpleNamespace(
            id=102,
            offer_public_id="ofr_bridge_102",
            offer_type=OfferType.BUY,
            settlement_type=SettlementType.CASH,
            commodity_id=1,
            commodity=commodity,
            quantity=5,
            remaining_quantity=5,
            price=123450,
            status=OfferStatus.ACTIVE,
            created_at=CREATED,
            notes="گروهی",
            is_wholesale=True,
            lot_sizes=None,
            original_lot_sizes=None,
            overtime_minutes_snapshot=3,
            normal_lifetime_minutes_override=2,
            overtime_trade_committed=False,
        )
        outcome = OfferCreationOutcome(offer=offer, created=True, active_offer_count=1)
        fresh_ts = int(datetime.now(timezone.utc).timestamp()) - 5
        client = self._make_client(db)
        with patch.object(settings, "shieldtrade_bridge_token", self.TOKEN), patch(
            "api.routers.shieldtrade_bridge.evaluate_current_market_schedule",
            AsyncMock(return_value=SimpleNamespace(is_open=True, timezone="Asia/Tehran")),
        ), patch(
            "api.routers.shieldtrade_bridge.get_trading_settings_async",
            AsyncMock(return_value=SimpleNamespace(max_active_offers=5, offer_expiry_minutes=10)),
        ), patch(
            "api.routers.shieldtrade_bridge.configured_telegram_delivery_producer_mode",
            return_value=TelegramDeliveryRuntimeMode.LEGACY,
        ), patch(
            "api.routers.shieldtrade_bridge.create_authoritative_offer_with_outcome",
            AsyncMock(return_value=outcome),
        ), patch(
            "core.offer_priority_sync.dispatch_offer_priority_sync_once",
            AsyncMock(),
        ), patch(
            "core.web_push.schedule_market_offer_web_push",
        ), patch(
            "api.routers.realtime.publish_event",
            AsyncMock(),
        ):
            response = client.post(
                "/api/internal/shieldtrade-bridge/offers",
                json=self._payload(source_message_ts=fresh_ts),
                headers=self.HEADERS,
            )

        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()["accepted"])
        self.assertEqual(response.json()["offer_id"], 102)

    def test_close_bridge_offer_normalizes_legacy_reasons(self):
        cases = [
            ("expired", "group_expired"),
            ("traded", "group_traded"),
            ("closed", "group_cancelled"),
        ]
        for raw_reason, expected_reason in cases:
            offer = SimpleNamespace(
                id=56,
                offer_public_id="ofr_bridge_56",
                status=OfferStatus.ACTIVE,
                home_server="foreign",
                quantity=5,
                remaining_quantity=5,
                lot_sizes=None,
                overtime_minutes_snapshot=3,
                overtime_trade_committed=False,
                expired_at=None,
                expire_reason=None,
                expired_by_user_id=None,
                expired_by_actor_user_id=None,
                expire_source_surface=None,
                expire_source_server=None,
            )
            db = FakeDB(execute_results=[FakeResult(offer)])
            client = self._make_client(db)
            with patch.object(settings, "shieldtrade_bridge_token", self.TOKEN), patch(
                "core.services.offer_expiry_service.current_server",
                return_value="foreign",
            ), patch(
                "core.services.offer_expiry_service._invalidate_overtime_after_offer_expiry",
                AsyncMock(),
            ), patch(
                "api.routers.realtime.publish_event",
                AsyncMock(),
            ), patch(
                "api.routers.trades._update_channel_buttons_async",
                AsyncMock(return_value=True),
            ):
                response = client.post(
                    "/api/internal/shieldtrade-bridge/offers/close",
                    json={
                        "external_source_key": f"stb-key-{raw_reason}",
                        "reason": raw_reason,
                    },
                    headers=self.HEADERS,
                )

            self.assertEqual(response.status_code, 200, raw_reason)
            self.assertEqual(response.json(), {"closed": True, "offer_id": 56})
            self.assertEqual(offer.expire_reason, expected_reason)

    def test_create_bridge_offer_rejects_ineligible_user(self):
        db = FakeDB(execute_results=[FakeResult(None)])
        client = self._make_client(db)
        with patch.object(settings, "shieldtrade_bridge_token", self.TOKEN):
            response = client.post(
                "/api/internal/shieldtrade-bridge/offers",
                json=self._payload(),
                headers=self.HEADERS,
            )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.json(),
            {"accepted": False, "reason": "user_not_eligible"},
        )

    def test_create_bridged_offer_applies_overrides_and_hides_owner_identity(self):
        user = make_user()
        commodity = SimpleNamespace(id=1, name="امام")
        db = FakeDB(
            execute_results=[
                FakeResult(user),
                FakeResult(commodity),
                FakeResult(None),
            ]
        )
        offer = SimpleNamespace(
            id=101,
            offer_public_id="ofr_bridge_101",
            offer_type=OfferType.BUY,
            settlement_type=SettlementType.CASH,
            commodity_id=1,
            commodity=commodity,
            quantity=5,
            remaining_quantity=5,
            price=123450,
            status=OfferStatus.ACTIVE,
            created_at=CREATED,
            notes="گروهی",
            is_wholesale=True,
            lot_sizes=None,
            original_lot_sizes=None,
            overtime_minutes_snapshot=3,
            normal_lifetime_minutes_override=2,
            overtime_trade_committed=False,
        )
        outcome = OfferCreationOutcome(offer=offer, created=True, active_offer_count=1)
        client = self._make_client(db)
        with patch.object(settings, "shieldtrade_bridge_token", self.TOKEN), patch(
            "api.routers.shieldtrade_bridge.evaluate_current_market_schedule",
            AsyncMock(return_value=SimpleNamespace(is_open=True, timezone="Asia/Tehran")),
        ), patch(
            "api.routers.shieldtrade_bridge.get_trading_settings_async",
            AsyncMock(
                return_value=SimpleNamespace(
                    max_active_offers=5,
                    offer_expiry_minutes=10,
                )
            ),
        ), patch(
            "api.routers.shieldtrade_bridge.configured_telegram_delivery_producer_mode",
            return_value=TelegramDeliveryRuntimeMode.LEGACY,
        ), patch(
            "api.routers.shieldtrade_bridge.create_authoritative_offer_with_outcome",
            AsyncMock(return_value=outcome),
        ) as create_mock, patch(
            "core.offer_priority_sync.dispatch_offer_priority_sync_once",
            AsyncMock(),
        ) as priority_mock, patch(
            "core.web_push.schedule_market_offer_web_push",
        ) as web_push_mock, patch(
            "api.routers.realtime.publish_event",
            AsyncMock(),
        ) as publish_mock:
            response = client.post(
                "/api/internal/shieldtrade-bridge/offers",
                json=self._payload(),
                headers=self.HEADERS,
            )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.json(),
            {
                "accepted": True,
                "offer_id": 101,
                "offer_public_id": "ofr_bridge_101",
                "replay": False,
            },
        )
        create_mock.assert_awaited_once()
        command = create_mock.await_args.args[1]
        self.assertEqual(command.normal_lifetime_minutes_override, 2)
        self.assertEqual(command.overtime_minutes_snapshot_override, 3)
        self.assertFalse(command.is_wholesale)
        self.assertEqual(command.lot_sizes, [2, 2, 1])
        self.assertEqual(command.source_surface.value, "telegram_bot")
        self.assertEqual(command.external_source, "shieldtrade_group")
        self.assertEqual(command.external_source_key, "stb-group-msg-1")
        self.assertEqual(command.external_chat_id, -100123456)
        self.assertEqual(command.external_message_id, 42)
        self.assertEqual(command.idempotency_key, "stb:stb-group-msg-1")
        self.assertEqual(command.owner_user_id, user.id)
        self.assertEqual(command.offer_type, OfferType.BUY)
        self.assertEqual(command.commodity_id, 1)
        kwargs = create_mock.await_args.kwargs
        self.assertTrue(kwargs["validate_market"])
        self.assertTrue(kwargs["enforce_market_admission"])
        self.assertEqual(kwargs["quota_policy"].max_active_offers, 5)
        self.assertTrue(kwargs["quota_policy"].enforce_user_limits)
        priority_mock.assert_awaited_once()
        web_push_mock.assert_called_once_with(101)
        publish_mock.assert_awaited_once()
        event_type, realtime_payload = publish_mock.await_args.args
        self.assertEqual(event_type, "offer:created")
        self.assertIsNone(realtime_payload["user_id"])
        self.assertEqual(realtime_payload["user_account_name"], "")
        self.assertFalse(realtime_payload["is_own_offer"])
        self.assertEqual(
            realtime_payload["normal_deadline_ts"],
            int(
                (CREATED + timedelta(minutes=2))
                .replace(tzinfo=timezone.utc)
                .timestamp()
            ),
        )
        self.assertEqual(
            realtime_payload["final_deadline_ts"],
            int(
                (CREATED + timedelta(minutes=5))
                .replace(tzinfo=timezone.utc)
                .timestamp()
            ),
        )
        self.assertEqual(realtime_payload["overtime_minutes_snapshot"], 3)

    def test_close_bridged_offer_expires_and_invalidates_overtime(self):
        offer = SimpleNamespace(
            id=55,
            offer_public_id="ofr_bridge_55",
            status=OfferStatus.ACTIVE,
            home_server="foreign",
            quantity=5,
            remaining_quantity=5,
            lot_sizes=None,
            overtime_minutes_snapshot=3,
            overtime_trade_committed=False,
            expired_at=None,
            expire_reason=None,
            expired_by_user_id=None,
            expired_by_actor_user_id=None,
            expire_source_surface=None,
            expire_source_server=None,
        )
        db = FakeDB(execute_results=[FakeResult(offer)])
        client = self._make_client(db)
        with patch.object(settings, "shieldtrade_bridge_token", self.TOKEN), patch(
            "core.services.offer_expiry_service.current_server",
            return_value="foreign",
        ), patch(
            "core.services.offer_expiry_service._invalidate_overtime_after_offer_expiry",
            AsyncMock(),
        ) as invalidate_mock, patch(
            "api.routers.realtime.publish_event",
            AsyncMock(),
        ) as publish_mock, patch(
            "api.routers.trades._update_channel_buttons_async",
            AsyncMock(return_value=True),
        ) as buttons_mock:
            response = client.post(
                "/api/internal/shieldtrade-bridge/offers/close",
                json={
                    "external_source_key": "stb-key-55",
                    "reason": "group_cancelled",
                },
                headers=self.HEADERS,
            )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"closed": True, "offer_id": 55})
        self.assertEqual(offer.status, OfferStatus.EXPIRED)
        self.assertEqual(offer.expire_reason, "group_cancelled")
        self.assertEqual(offer.expire_source_surface, "system")
        db.commit.assert_awaited_once()
        invalidate_mock.assert_awaited_once()
        self.assertIn(
            "offer_expired:group_cancelled",
            invalidate_mock.await_args.kwargs["reason"],
        )
        publish_mock.assert_awaited_once()
        event_type, payload = publish_mock.await_args.args
        self.assertEqual(event_type, "offer:expired")
        self.assertEqual(payload["id"], 55)
        self.assertEqual(payload["status"], "expired")
        buttons_mock.assert_awaited_once()


class ShieldTradeTradeHooksTests(unittest.IsolatedAsyncioTestCase):
    async def test_overtime_request_checks_bridge_and_fails_closed_on_409(self):
        offer = make_offer()
        owner = make_user()
        db = FakeDB()
        trade_data = TradeCreate(
            offer_id=7,
            quantity=4,
            idempotency_key="stb-ot-denied",
        )
        with patch(
            "api.routers.trades.check_offer_available",
            AsyncMock(return_value=BridgeDecision(allowed=False, reason="group_traded")),
        ) as check_mock:
            with self.assertRaises(HTTPException) as caught:
                await trades._create_overtime_request_for_trade(
                    db,
                    offer=offer,
                    trade_data=trade_data,
                    owner_user=owner,
                    actor_user=owner,
                    request_source_surface="webapp",
                    request_source_server="foreign",
                    receipt_at=CREATED,
                    normal_lifetime_minutes=2,
                )

        check_mock.assert_awaited_once_with("stb-key-trade-1", requested_quantity=4)
        self.assertEqual(caught.exception.status_code, 409)
        self.assertEqual(
            caught.exception.detail,
            "این لفظ در گروه معامله یا بسته شده است.",
        )

    async def test_overtime_request_allows_bridge_offer_when_check_allows(self):
        offer = make_offer()
        owner = make_user()
        db = FakeDB()
        trade_data = TradeCreate(
            offer_id=7,
            quantity=4,
            idempotency_key="stb-ot-allowed",
        )
        create_mock = AsyncMock(
            return_value=SimpleNamespace(
                ledger=None,
                duplicate_replay=False,
                promoted=True,
            )
        )
        with patch(
            "api.routers.trades.check_offer_available",
            AsyncMock(return_value=BridgeDecision(allowed=True)),
        ) as check_mock, patch(
            "core.trading_settings.get_trading_settings_async",
            AsyncMock(return_value=SimpleNamespace(offer_expiry_minutes=2)),
        ), patch(
            "api.routers.trades.get_active_customer_relation_for_customer",
            AsyncMock(return_value=None),
        ), patch(
            "api.routers.trades.create_overtime_request",
            create_mock,
        ), patch(
            "api.routers.trades._overtime_request_http_response",
            return_value={"ok": True},
        ):
            result = await trades._create_overtime_request_for_trade(
                db,
                offer=offer,
                trade_data=trade_data,
                owner_user=owner,
                actor_user=owner,
                request_source_surface="webapp",
                request_source_server="foreign",
                receipt_at=CREATED,
                normal_lifetime_minutes=2,
            )

        self.assertEqual(result, {"ok": True})
        check_mock.assert_awaited_once_with("stb-key-trade-1", requested_quantity=4)
        create_mock.assert_awaited_once()
        db.commit.assert_awaited_once()

    def _trade_side_effect_patches(self, offer, locked_user):
        return [
            patch("api.routers.trades.check_user_limits", return_value=(True, None)),
            patch(
                "api.routers.trades._is_offer_expired_for_trade",
                new=AsyncMock(return_value=False),
            ),
            patch(
                "core.services.block_service.is_blocked",
                new=AsyncMock(return_value=(False, None)),
            ),
            patch(
                "api.routers.trades.validate_offer_trade_amount",
                return_value=(True, None, 4, []),
            ),
            patch(
                "api.routers.trades.get_active_customer_relation_for_customer",
                new=AsyncMock(return_value=None),
            ),
            patch(
                "api.routers.trades.enforce_customer_trade_limits_for_trade",
                new=AsyncMock(),
            ),
            patch(
                "api.routers.trades._load_trade_customer_relation_map_for_user_ids",
                new=AsyncMock(return_value={}),
            ),
            patch(
                "api.routers.trades.evaluate_current_market_schedule",
                new=AsyncMock(
                    return_value=SimpleNamespace(is_open=True, reason="open")
                ),
            ),
            patch(
                "api.routers.trades.load_offer_request_by_idempotency",
                new=AsyncMock(return_value=None),
            ),
            patch(
                "core.trading_settings.get_trading_settings_async",
                new=AsyncMock(
                    return_value=SimpleNamespace(offer_expiry_minutes=2)
                ),
            ),
            patch(
                "api.routers.trades.persist_trade_completion_delivery_intents",
                new=AsyncMock(),
            ),
            patch(
                "api.routers.realtime.publish_user_event",
                new=AsyncMock(),
            ),
            patch("api.routers.realtime.publish_event", new=AsyncMock()),
            patch(
                "api.routers.trades.build_trade_notification_audience_user_ids",
                new=AsyncMock(
                    side_effect=[[locked_user.id, 15], [offer.user_id, 19]]
                ),
            ),
            patch(
                "api.routers.trades.load_accountant_chat_identity_map",
                new=AsyncMock(return_value={}),
            ),
            patch(
                "api.routers.trades.update_channel_buttons",
                new=AsyncMock(return_value=True),
            ),
            patch(
                "api.routers.trades.create_user_notification",
                new=AsyncMock(),
            ),
            patch(
                "api.routers.trades.increment_user_counter",
                new=AsyncMock(),
            ),
            patch(
                "api.routers.trades.trade_to_response",
                return_value={"id": 88, "trade_number": 10000},
            ),
        ]

    async def test_execute_trade_reserves_over_real_socket_and_commits(self):
        from contextlib import ExitStack

        locked_user = make_user(id=5, account_name="buyer", telegram_id=555)
        offer = make_offer()
        reloaded_trade = SimpleNamespace(
            id=88,
            created_at=datetime(2026, 12, 17, 12, 0, tzinfo=timezone.utc),
        )
        db = FakeDB(
            get_results=[offer],
            execute_results=[
                FakeResult(locked_user),
                FakeResult(reloaded_trade),
            ],
            scalar_result=9999,
        )
        server = await UnixBridgeServer().start()
        self.addAsyncCleanup(server.stop)
        with ExitStack() as stack:
            for patcher in self._trade_side_effect_patches(offer, locked_user):
                stack.enter_context(patcher)
            stack.enter_context(
                patch.object(
                    settings,
                    "shieldtrade_bridge_socket_path",
                    server.socket_path,
                )
            )
            stack.enter_context(
                patch.object(
                    settings,
                    "shieldtrade_bridge_token",
                    "bridge-secret",
                )
            )
            result = await _execute_trade_authoritatively(
                TradeCreate(offer_id=7, quantity=4),
                BackgroundTasks(),
                db=db,
                context=make_context(locked_user),
            )

        self.assertEqual(result, {"id": 88, "trade_number": 10000})
        trades_created = [item for item in db.added if isinstance(item, Trade)]
        self.assertEqual(len(trades_created), 1)
        self.assertEqual(trades_created[0].offer_id, 7)
        db.commit.assert_awaited_once()
        self.assertEqual(
            [request["path"] for request in server.requests],
            ["/v1/reserve-and-mark"],
        )
        self.assertEqual(
            server.requests[0]["authorization"],
            "Bearer bridge-secret",
        )
        self.assertEqual(
            server.requests[0]["payload"],
            {
                "external_source_key": "stb-key-trade-1",
                "trade_idempotency_key": None,
                "buyer_user_id": locked_user.id,
                "quantity": 4,
            },
        )

    async def test_execute_trade_denied_reservation_raises_409_without_trade(self):
        from contextlib import ExitStack

        locked_user = make_user(id=5, account_name="buyer", telegram_id=555)
        offer = make_offer()
        db = FakeDB(
            get_results=[offer],
            execute_results=[FakeResult(locked_user)],
            scalar_result=9999,
        )
        server = await UnixBridgeServer(
            responder=lambda path, payload: (
                200,
                {"allowed": False, "reason": "group_traded"},
            )
        ).start()
        self.addAsyncCleanup(server.stop)
        with ExitStack() as stack:
            for patcher in self._trade_side_effect_patches(offer, locked_user):
                stack.enter_context(patcher)
            stack.enter_context(
                patch.object(
                    settings,
                    "shieldtrade_bridge_socket_path",
                    server.socket_path,
                )
            )
            stack.enter_context(
                patch.object(
                    settings,
                    "shieldtrade_bridge_token",
                    "bridge-secret",
                )
            )
            with self.assertRaises(HTTPException) as caught:
                await _execute_trade_authoritatively(
                    TradeCreate(offer_id=7, quantity=4),
                    BackgroundTasks(),
                    db=db,
                    context=make_context(locked_user),
                )

        self.assertEqual(caught.exception.status_code, 409)
        self.assertEqual(
            caught.exception.detail,
            "این لفظ هم‌اکنون در گروه معامله یا بسته شده است.",
        )
        self.assertEqual(
            [item for item in db.added if isinstance(item, Trade)],
            [],
        )
        self.assertEqual(len(db.offer_requests), 1)
        self.assertEqual(
            db.offer_requests[0].result_status,
            OfferRequestStatus.REJECTED_CONFLICT,
        )
        self.assertEqual(
            [request["path"] for request in server.requests],
            ["/v1/reserve-and-mark"],
        )

    async def test_execute_trade_commit_failure_releases_bridge_reservation(self):
        from contextlib import ExitStack

        locked_user = make_user(id=5, account_name="buyer", telegram_id=555)
        offer = make_offer()
        db = FakeDB(
            get_results=[offer],
            execute_results=[FakeResult(locked_user), FakeResult(None)],
            commit_side_effect=RuntimeError("db boom"),
            scalar_result=9999,
        )
        server = await UnixBridgeServer(
            responder=lambda path, payload: (
                200,
                {
                    "allowed": True,
                    "reply_message_id": (
                        55 if path == "/v1/reserve-and-mark" else None
                    ),
                    "released": True,
                },
            )
        ).start()
        self.addAsyncCleanup(server.stop)
        with ExitStack() as stack:
            for patcher in self._trade_side_effect_patches(offer, locked_user):
                stack.enter_context(patcher)
            stack.enter_context(
                patch.object(
                    settings,
                    "shieldtrade_bridge_socket_path",
                    server.socket_path,
                )
            )
            stack.enter_context(
                patch.object(
                    settings,
                    "shieldtrade_bridge_token",
                    "bridge-secret",
                )
            )
            with self.assertRaisesRegex(RuntimeError, "db boom"):
                await _execute_trade_authoritatively(
                    TradeCreate(offer_id=7, quantity=4),
                    BackgroundTasks(),
                    db=db,
                    context=make_context(locked_user),
                )

        db.rollback.assert_awaited()
        self.assertEqual(
            [request["path"] for request in server.requests],
            ["/v1/reserve-and-mark", "/v1/release-on-failure"],
        )
        self.assertEqual(
            server.requests[1]["payload"],
            {
                "external_source_key": "stb-key-trade-1",
                "reply_message_id": 55,
                "quantity": 4,
            },
        )



class OfferExpiryOverrideTests(unittest.IsolatedAsyncioTestCase):
    async def test_expire_stale_offers_expires_override_even_when_global_disabled(self):
        from core import offer_expiry

        settings_obj = SimpleNamespace(offer_expiry_minutes=0)
        offer = SimpleNamespace(
            id=1,
            status=OfferStatus.ACTIVE,
            home_server="foreign",
            channel_message_id=None,
            user_id=11,
            created_at=datetime.utcnow() - timedelta(minutes=10),
            overtime_minutes_snapshot=3,
            normal_lifetime_minutes_override=2,
        )
        session = SimpleNamespace(
            execute=AsyncMock(
                side_effect=[
                    FakeResult(many=[offer]),
                    FakeResult(many=[]),
                ]
            ),
            commit=AsyncMock(),
        )

        class SessionManager:
            async def __aenter__(self):
                return session

            async def __aexit__(self, exc_type, exc, tb):
                return False

        with patch(
            "core.trading_settings.get_trading_settings_async",
            AsyncMock(return_value=settings_obj),
        ), patch(
            "core.offer_expiry.AsyncSessionLocal",
            return_value=SessionManager(),
        ), patch(
            "core.offer_expiry.current_server",
            return_value="foreign",
        ), patch(
            "core.services.offer_expiry_service.current_server",
            return_value="foreign",
        ), patch(
            "core.offer_expiry._offer_ids_with_final_tail_requests",
            AsyncMock(return_value=set()),
        ), patch(
            "core.offer_expiry._sweep_overdue_overtime_decisions",
            AsyncMock(),
        ), patch(
            "core.services.offer_expiry_service._invalidate_overtime_after_offer_expiry",
            AsyncMock(),
        ), patch(
            "core.offer_expiry.apply_remote_stale_channel_state",
            AsyncMock(return_value=0),
        ), patch(
            "core.offer_expiry.apply_offer_channel_state",
            AsyncMock(),
        ), patch(
            "core.events.publish_event_sync",
        ), patch(
            "core.cache.decr_active_offer_count",
            AsyncMock(),
        ):
            count = await offer_expiry.expire_stale_offers()

        self.assertEqual(count, 1)
        self.assertEqual(offer.status, OfferStatus.EXPIRED)
        self.assertEqual(offer.expire_reason, "time_limit")

    async def test_next_expiry_delay_honors_override_when_global_disabled(self):
        from core import offer_expiry

        settings_obj = SimpleNamespace(offer_expiry_minutes=0)
        created_at = (
            offer_expiry.utc_now_naive() - timedelta(minutes=2) + timedelta(seconds=0.5)
        )
        session = SimpleNamespace(
            execute=AsyncMock(return_value=FakeResult()),
        )
        session.execute.return_value.all = lambda: [(created_at, 0, 2)]

        class SessionManager:
            async def __aenter__(self):
                return session

            async def __aexit__(self, exc_type, exc, tb):
                return False

        with patch(
            "core.trading_settings.get_trading_settings_async",
            AsyncMock(return_value=settings_obj),
        ), patch(
            "core.offer_expiry.AsyncSessionLocal",
            return_value=SessionManager(),
        ), patch(
            "core.offer_expiry.current_server",
            return_value="foreign",
        ):
            delay = await offer_expiry.get_next_expiry_delay_seconds()

        self.assertGreaterEqual(delay, offer_expiry.MIN_DEADLINE_SLEEP_SECONDS)
        self.assertLess(delay, offer_expiry.CHECK_INTERVAL)



class ShieldTradeCreationServiceTests(unittest.IsolatedAsyncioTestCase):
    async def test_create_authoritative_offer_applies_bridge_overrides_and_provenance(self):
        from core.offer_source import OfferSourceSurface
        from core.services.offer_creation_service import (
            OfferCreationCommand,
            create_authoritative_offer_with_outcome,
        )

        db = FakeDB()
        command = OfferCreationCommand(
            source_surface=OfferSourceSurface.WEBAPP,
            owner_user_id=12,
            actor_user_id=12,
            offer_type=OfferType.BUY,
            commodity_id=1,
            commodity_name="امام",
            settlement_type=SettlementType.CASH,
            quantity=5,
            price=123450,
            is_wholesale=True,
            idempotency_key="stb:service-key-1",
            status=OfferStatus.ACTIVE,
            normal_lifetime_minutes_override=2,
            overtime_minutes_snapshot_override=3,
            external_source="shieldtrade_group",
            external_source_key="service-key-1",
            external_chat_id=-100123,
            external_message_id=42,
        )
        with patch.object(settings, "offer_model_price_guard_enabled", False):
            outcome = await create_authoritative_offer_with_outcome(
                db,
                command,
                commit=False,
                refresh=False,
                validate_market=False,
                enforce_market_admission=False,
                quota_policy=None,
            )

        self.assertTrue(outcome.created)
        offer = outcome.offer
        self.assertEqual(offer.normal_lifetime_minutes_override, 2)
        self.assertEqual(offer.overtime_minutes_snapshot, 3)
        self.assertEqual(offer.external_source, "shieldtrade_group")
        self.assertEqual(offer.external_source_key, "service-key-1")
        self.assertEqual(offer.external_chat_id, -100123)
        self.assertEqual(offer.external_message_id, 42)
        self.assertTrue(offer.is_wholesale)
        self.assertEqual(offer.idempotency_key, "stb:service-key-1")
        self.assertEqual(db.added, [offer])

