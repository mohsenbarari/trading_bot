import os

os.environ.setdefault("APP_ENV_FILE", "config/unit-test.env.example")

import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
import uuid

from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from bot.middlewares.trading_write_fence import (
    TradingWriteFenceMiddleware,
    install_trading_write_fence_middleware,
)
from core.change_log_retention import prune_expired_change_log_batch
from core.config import settings
from core.connectivity import check_connectivity, is_internet_connected
from core.offer_priority_sync import dispatch_offer_priority_sync_once
from core.registration_contracts import (
    TelegramOTPDeliveryCommand,
    TelegramOTPDeliveryOutcome,
    TelegramOTPDeliveryResponse,
)
from core.server_routing import (
    SERVER_FOREIGN,
    SERVER_IRAN,
    is_local_home,
    is_remote_home,
    local_authoritative_servers,
    override_current_server,
    peer_server_url_for,
)
from core.services.offer_expiry_service import (
    OfferNotAuthoritativeError,
    ensure_offer_expiry_authority,
)
from core.services.telegram_otp_ephemeral_queue import enqueue_telegram_otp_and_wait
from core.session_authority import (
    assert_login_allowed_for_server,
    prepare_verified_login_for_server,
)
from core.telegram_otp_transport import forward_telegram_otp_delivery
from core.write_fence import (
    TRADING_WRITE_FENCED_CODE,
    TRADING_WRITE_FENCED_DETAIL,
    WEB_WRITE_FENCED_CODE,
    WEB_WRITE_FENCED_DETAIL,
    evaluate_http_write_fence,
)
from main import app
from models.change_log import ChangeLog


class CoLocatedFinlandRoutingAndAuthorityTests(unittest.IsolatedAsyncioTestCase):
    def test_legacy_mode_preserves_single_server_home_boundaries(self):
        with (
            patch.object(settings, "co_located_finland_mode", False),
            override_current_server(SERVER_IRAN),
        ):
            self.assertEqual(local_authoritative_servers(), (SERVER_IRAN,))
            self.assertTrue(is_local_home(SERVER_IRAN))
            self.assertFalse(is_local_home(SERVER_FOREIGN))
            self.assertTrue(is_remote_home(SERVER_FOREIGN))
            self.assertFalse(is_remote_home(SERVER_IRAN))

            foreign_offer = SimpleNamespace(home_server=SERVER_FOREIGN)
            with self.assertRaises(OfferNotAuthoritativeError):
                ensure_offer_expiry_authority(foreign_offer)

    def test_co_located_mode_treats_both_iran_and_foreign_homes_as_local(self):
        with (
            patch.object(settings, "co_located_finland_mode", True),
            patch.object(settings, "co_located_internal_api_url", "http://app:8000/"),
            override_current_server(SERVER_IRAN),
        ):
            self.assertEqual(local_authoritative_servers(), (SERVER_FOREIGN, SERVER_IRAN))
            self.assertTrue(is_local_home(SERVER_IRAN))
            self.assertTrue(is_local_home(SERVER_FOREIGN))
            self.assertFalse(is_remote_home(SERVER_FOREIGN))
            self.assertFalse(is_remote_home(SERVER_IRAN))
            self.assertIsNone(peer_server_url_for(SERVER_FOREIGN))

            ensure_offer_expiry_authority(SimpleNamespace(home_server=SERVER_FOREIGN))
            ensure_offer_expiry_authority(SimpleNamespace(home_server=SERVER_IRAN))

        with (
            patch.object(settings, "co_located_finland_mode", True),
            patch.object(settings, "co_located_internal_api_url", "http://app:8000/"),
            override_current_server(SERVER_FOREIGN),
        ):
            self.assertEqual(peer_server_url_for(SERVER_IRAN), "http://app:8000")

    async def test_co_located_mode_skips_remote_session_authority_http_calls(self):
        foreign_user = SimpleNamespace(
            id=42,
            home_server=SERVER_FOREIGN,
            mobile_number="09120000000",
        )
        with (
            patch.object(settings, "co_located_finland_mode", True),
            override_current_server(SERVER_IRAN),
            patch("core.session_authority.fetch_remote_session_authority", new_callable=AsyncMock) as mock_fetch,
            patch("core.session_authority.revoke_remote_sessions_for_login", new_callable=AsyncMock) as mock_revoke,
        ):
            check_res = await assert_login_allowed_for_server(
                db=MagicMock(),
                user=foreign_user,
                requested_server=SERVER_IRAN,
            )
            revoke_res = await prepare_verified_login_for_server(
                db=MagicMock(),
                user=foreign_user,
                requested_server=SERVER_IRAN,
            )
            self.assertIsNone(check_res)
            self.assertEqual(revoke_res, 0)
            mock_fetch.assert_not_awaited()
            mock_revoke.assert_not_awaited()

    async def test_co_located_otp_delivery_uses_shared_redis_without_http(self):
        cmd = TelegramOTPDeliveryCommand(
            otp_request_id=uuid.uuid4(),
            telegram_id=123456789,
            otp_code="12345",
            expires_at=datetime.now(timezone.utc) + timedelta(seconds=90),
        )
        fake_response = TelegramOTPDeliveryResponse(
            otp_request_id=cmd.otp_request_id,
            outcome=TelegramOTPDeliveryOutcome.SENT,
        )
        fake_redis = AsyncMock()
        with (
            patch.object(settings, "co_located_finland_mode", True),
            patch.object(settings, "telegram_login_otp_enabled", True),
            override_current_server(SERVER_IRAN),
            patch("bot.utils.redis_helpers.get_redis", AsyncMock(return_value=fake_redis)),
            patch(
                "core.telegram_otp_transport.deliver_telegram_otp_once",
                AsyncMock(return_value=fake_response),
            ) as mock_deliver,
        ):
            status_code, payload = await forward_telegram_otp_delivery(cmd)
            self.assertEqual(status_code, 200)
            self.assertEqual(payload["outcome"], TelegramOTPDeliveryOutcome.SENT.value)
            mock_deliver.assert_awaited_once_with(fake_redis, command=cmd)

    async def test_co_located_ephemeral_otp_queue_accepts_iran_api_enqueuer(self):
        expired_cmd = TelegramOTPDeliveryCommand(
            otp_request_id=uuid.uuid4(),
            telegram_id=123456789,
            otp_code="12345",
            expires_at=datetime.now(timezone.utc) - timedelta(seconds=5),
        )
        with (
            patch.object(settings, "co_located_finland_mode", True),
            override_current_server(SERVER_IRAN),
        ):
            res = await enqueue_telegram_otp_and_wait(AsyncMock(), command=expired_cmd)
            self.assertEqual(res.outcome, TelegramOTPDeliveryOutcome.INVALID)

    async def test_co_located_offer_priority_sync_short_circuits_cleanly(self):
        with (
            patch.object(settings, "co_located_finland_mode", True),
            patch.object(settings, "offer_priority_sync_enabled", True),
            override_current_server(SERVER_IRAN),
        ):
            res = await dispatch_offer_priority_sync_once(MagicMock(), offer_public_id="pub-1")
            self.assertFalse(res.attempted)
            self.assertFalse(res.delivered)
            self.assertEqual(res.skipped_reason, "co_located_shared_db")

    async def test_co_located_connectivity_probes_telegram_not_missing_peer(self):
        fake_redis = AsyncMock()
        fake_redis.get = AsyncMock(return_value=None)
        with (
            patch.object(settings, "server_mode", SERVER_IRAN),
            patch.object(settings, "co_located_finland_mode", True),
            patch.object(settings, "foreign_server_url", None),
            patch.object(settings, "peer_server_url", None),
            patch("core.connectivity.get_redis", AsyncMock(return_value=fake_redis)),
        ):
            self.assertTrue(await is_internet_connected())
            fake_redis.get = AsyncMock(return_value="false")
            self.assertFalse(await is_internet_connected())

            mock_client = AsyncMock()
            mock_client.__aenter__.return_value.get = AsyncMock(return_value=SimpleNamespace(status_code=200))
            with patch("core.connectivity.httpx.AsyncClient", return_value=mock_client):
                self.assertTrue(await check_connectivity())

    async def test_change_log_retention_prunes_only_expired_rows(self):
        sync_engine = create_engine("sqlite:///:memory:")
        ChangeLog.__table__.create(sync_engine)
        SyncSession = sessionmaker(bind=sync_engine)

        class _AsyncSQLiteAdapter:
            def __init__(self, inner):
                self._inner = inner

            async def execute(self, stmt):
                return self._inner.execute(stmt)

            async def commit(self):
                self._inner.commit()

        now = datetime.now(timezone.utc)
        with SyncSession() as sync_session:
            sync_session.add_all(
                [
                    ChangeLog(
                        operation="INSERT",
                        table_name="offers",
                        record_id=1,
                        data={"id": 1},
                        timestamp=now - timedelta(hours=200),
                        synced=False,
                    ),
                    ChangeLog(
                        operation="INSERT",
                        table_name="offers",
                        record_id=2,
                        data={"id": 2},
                        timestamp=now - timedelta(hours=10),
                        synced=False,
                    ),
                ]
            )
            sync_session.commit()

            deleted = await prune_expired_change_log_batch(
                _AsyncSQLiteAdapter(sync_session),  # type: ignore[arg-type]
                retention_hours=168,
                now=now,
            )
            self.assertEqual(deleted, 1)
            remaining = sync_session.execute(ChangeLog.__table__.select()).fetchall()
            self.assertEqual(len(remaining), 1)
            self.assertEqual(remaining[0].record_id, 2)
        sync_engine.dispose()


class WriteFenceTests(unittest.IsolatedAsyncioTestCase):
    def test_evaluate_http_write_fence_policies(self):
        fenced_web = SimpleNamespace(web_write_fenced=True, trading_write_fenced=False)
        self.assertIsNone(
            evaluate_http_write_fence(method="GET", path="/api/offers/", settings_obj=fenced_web)
        )
        self.assertEqual(
            evaluate_http_write_fence(method="POST", path="/api/chat/send", settings_obj=fenced_web),
            (WEB_WRITE_FENCED_CODE, WEB_WRITE_FENCED_DETAIL),
        )

        fenced_trading = SimpleNamespace(web_write_fenced=False, trading_write_fenced=True)
        self.assertIsNone(
            evaluate_http_write_fence(method="POST", path="/api/chat/send", settings_obj=fenced_trading)
        )
        self.assertIsNone(
            evaluate_http_write_fence(method="GET", path="/api/offers/", settings_obj=fenced_trading)
        )
        self.assertEqual(
            evaluate_http_write_fence(method="POST", path="/api/offers/", settings_obj=fenced_trading),
            (TRADING_WRITE_FENCED_CODE, TRADING_WRITE_FENCED_DETAIL),
        )
        self.assertEqual(
            evaluate_http_write_fence(method="POST", path="/api/trades/", settings_obj=fenced_trading),
            (TRADING_WRITE_FENCED_CODE, TRADING_WRITE_FENCED_DETAIL),
        )

    def test_fastapi_middleware_enforces_write_fence_with_503(self):
        client = TestClient(app, base_url="http://127.0.0.1")
        with (
            patch.object(settings, "server_mode", SERVER_IRAN),
            patch.object(settings, "web_write_fenced", True),
        ):
            res = client.post("/api/offers/", json={})
            self.assertEqual(res.status_code, 503)
            self.assertEqual(res.json()["code"], WEB_WRITE_FENCED_CODE)
            self.assertEqual(res.headers.get("cache-control"), "no-store")

    async def test_bot_trading_write_fence_middleware_blocks_callbacks_and_messages(self):
        middleware = TradingWriteFenceMiddleware()
        handler = AsyncMock(return_value="ok")

        with patch.object(settings, "trading_write_fenced", False):
            out = await middleware(handler, SimpleNamespace(answer=AsyncMock()), {})
            self.assertEqual(out, "ok")
            handler.assert_awaited_once()

        handler.reset_mock()
        fake_state = AsyncMock()
        fake_message = SimpleNamespace(answer=AsyncMock())
        with patch.object(settings, "trading_write_fenced", True):
            out = await middleware(handler, fake_message, {"state": fake_state})
            self.assertIsNone(out)
            handler.assert_not_awaited()
            fake_state.clear.assert_awaited_once()
            fake_message.answer.assert_awaited_once_with(TRADING_WRITE_FENCED_DETAIL)

        fake_callback = SimpleNamespace(data="ct:1:1", answer=AsyncMock())
        with (
            patch.object(settings, "trading_write_fenced", True),
            patch(
                "bot.middlewares.trading_write_fence.answer_callback_query_via_runtime",
                new_callable=AsyncMock,
            ) as mock_cb_answer,
        ):
            out = await middleware(handler, fake_callback, {"bot": "bot_obj"})
            self.assertIsNone(out)
            handler.assert_not_awaited()
            mock_cb_answer.assert_awaited_once_with(
                fake_callback,
                text=TRADING_WRITE_FENCED_DETAIL,
                show_alert=True,
                bot="bot_obj",
            )

    def test_install_trading_write_fence_middleware_is_idempotent(self):
        from aiogram import Router

        r = Router()
        install_trading_write_fence_middleware(r)
        install_trading_write_fence_middleware(r)
        self.assertTrue(getattr(r, "_trading_write_fence_installed", False))
