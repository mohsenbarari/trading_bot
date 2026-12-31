"""Stage 1 conditional-offer metadata tests for the bridge and creation service."""

from __future__ import annotations

import unittest
from contextlib import ExitStack
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from core.config import settings
from core.db import get_db
from core.enums import SettlementType, UserAccountStatus, UserRole
from core.market_intelligence.project_outbox import _offer_payload
from core.offer_source import OfferSourceSurface
from core.services.offer_creation_service import (
    OfferCreationCommand,
    OfferCreationOutcome,
    build_authoritative_offer,
)
from core.services.telegram_offer_channel_service import build_offer_channel_message
from core.telegram_delivery_runtime_policy import TelegramDeliveryRuntimeMode
from models.coin_intelligence_market_outbox import CoinIntelligenceMarketOutbox
from models.offer import Offer


CREATED = datetime(2026, 12, 17, 12, 0, 0)


class FakeResult:
    def __init__(self, value=None):
        self._value = value

    def scalar_one_or_none(self):
        return self._value


class FakeDB:
    def __init__(self, *, execute_results=None):
        self.execute_results = list(execute_results or [])
        self.commit = AsyncMock()
        self.rollback = AsyncMock()
        self.flush = AsyncMock()
        self.refresh = AsyncMock()

    async def execute(self, _stmt):
        if not self.execute_results:
            raise AssertionError("Unexpected execute() call")
        return self.execute_results.pop(0)


def make_user():
    return SimpleNamespace(
        id=12,
        role=UserRole.STANDARD,
        account_status=UserAccountStatus.ACTIVE,
        deleted_at=None,
        trading_restricted_until=None,
        limitations_expire_at=None,
        mobile_number="09120000000",
        account_name="bridge_offerer",
        telegram_id=777,
    )


class OfferConditionsBridgeTests(unittest.TestCase):
    TOKEN = "bridge-condition-secret"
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
            "external_source_key": "stb-group-condition-1",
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
            "notes": "⚠️ شرط: فیش تا 2 · ملت",
        }
        data.update(overrides)
        return data

    def _bridge_create_mocks(self, commodity):
        captured: dict[str, object] = {}

        async def fake_create(_db, command, **_kwargs):
            offer = build_authoritative_offer(command)
            offer.id = 101
            offer.created_at = CREATED
            offer.commodity = commodity
            captured["command"] = command
            captured["offer"] = offer
            return OfferCreationOutcome(
                offer=offer,
                created=True,
                active_offer_count=1,
            )

        patches = [
            patch.object(settings, "shieldtrade_bridge_token", self.TOKEN),
            patch(
                "api.routers.shieldtrade_bridge.evaluate_current_market_schedule",
                AsyncMock(
                    return_value=SimpleNamespace(
                        is_open=True, timezone="Asia/Tehran"
                    )
                ),
            ),
            patch(
                "api.routers.shieldtrade_bridge.get_trading_settings_async",
                AsyncMock(
                    return_value=SimpleNamespace(
                        max_active_offers=5, offer_expiry_minutes=10
                    )
                ),
            ),
            patch(
                "api.routers.shieldtrade_bridge.configured_telegram_delivery_producer_mode",
                return_value=TelegramDeliveryRuntimeMode.LEGACY,
            ),
            patch(
                "api.routers.shieldtrade_bridge.create_authoritative_offer_with_outcome",
                AsyncMock(side_effect=fake_create),
            ),
            patch(
                "core.offer_priority_sync.dispatch_offer_priority_sync_once",
                AsyncMock(),
            ),
            patch("core.web_push.schedule_market_offer_web_push"),
        ]
        return captured, patches

    def test_bridged_conditional_offer_persists_outbox_and_channel_card(self):
        user = make_user()
        commodity = SimpleNamespace(id=1, name="امام")
        db = FakeDB(
            execute_results=[FakeResult(user), FakeResult(commodity), FakeResult(None)]
        )
        captured, patches = self._bridge_create_mocks(commodity)

        with ExitStack() as stack:
            for item in patches:
                stack.enter_context(item)
            publish_mock = stack.enter_context(
                patch("api.routers.realtime.publish_event", AsyncMock())
            )
            client = self._make_client(db)
            response = client.post(
                "/api/internal/shieldtrade-bridge/offers",
                json=self._payload(condition_severity_score=85),
                headers=self.HEADERS,
            )

        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()["accepted"])
        command = captured["command"]
        offer = captured["offer"]
        self.assertIsInstance(command, OfferCreationCommand)
        self.assertEqual(command.notes, "⚠️ شرط: فیش تا 2 · ملت")
        self.assertTrue(command.is_conditional)
        self.assertEqual(command.condition_severity_score, 85)
        self.assertTrue(offer.is_conditional)
        self.assertEqual(offer.condition_severity_score, 85)
        self.assertTrue(offer.exclude_from_competitive_price)

        event_type, realtime_payload = publish_mock.await_args.args
        self.assertEqual(event_type, "offer:created")
        self.assertTrue(realtime_payload["is_conditional"])
        self.assertEqual(realtime_payload["condition_severity_score"], 85)

        direct_payload = _offer_payload(offer)
        self.assertTrue(direct_payload["is_conditional"])
        self.assertEqual(direct_payload["condition_severity_score"], 85)

        engine = create_engine("sqlite:///:memory:")
        Offer.__table__.create(engine)
        CoinIntelligenceMarketOutbox.__table__.create(engine)
        session = Session(engine)
        try:
            outbox_offer = build_authoritative_offer(command)
            session.add(outbox_offer)
            session.commit()
            events = list(session.scalars(select(CoinIntelligenceMarketOutbox)))
            self.assertTrue(events)
            payload = events[0].payload
            self.assertTrue(payload["is_conditional"])
            self.assertEqual(payload["condition_severity_score"], 85)
        finally:
            session.close()
            engine.dispose()

        card_text = build_offer_channel_message(offer)
        self.assertIn("توضیحات: ⚠️ شرط: فیش تا 2 · ملت", card_text)

    def test_bridged_unscored_condition_stays_conditional_without_exclusion(self):
        user = make_user()
        commodity = SimpleNamespace(id=1, name="امام")
        db = FakeDB(
            execute_results=[FakeResult(user), FakeResult(commodity), FakeResult(None)]
        )
        captured, patches = self._bridge_create_mocks(commodity)

        with ExitStack() as stack:
            for item in patches:
                stack.enter_context(item)
            stack.enter_context(
                patch("api.routers.realtime.publish_event", AsyncMock())
            )
            client = self._make_client(db)
            response = client.post(
                "/api/internal/shieldtrade-bridge/offers",
                json=self._payload(
                    notes="یکجا",
                    is_conditional=True,
                    condition_severity_score=0,
                ),
                headers=self.HEADERS,
            )

        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()["accepted"])
        offer = captured["offer"]
        self.assertTrue(offer.is_conditional)
        self.assertEqual(offer.condition_severity_score, 0)
        self.assertFalse(offer.exclude_from_competitive_price)

    def test_bridged_conditional_offer_without_notes_is_rejected(self):
        cases = (
            {"is_conditional": True, "notes": ""},
            {"is_conditional": True, "notes": "   "},
            {"condition_severity_score": 50, "notes": None},
        )
        for overrides in cases:
            with self.subTest(overrides=overrides):
                db = FakeDB()
                client = self._make_client(db)
                with patch.object(settings, "shieldtrade_bridge_token", self.TOKEN):
                    response = client.post(
                        "/api/internal/shieldtrade-bridge/offers",
                        json=self._payload(**overrides),
                        headers=self.HEADERS,
                    )
                self.assertEqual(response.status_code, 200)
                self.assertEqual(
                    response.json(),
                    {"accepted": False, "reason": "condition_text_missing"},
                )

    def test_bridged_conditional_offer_failing_price_guard_is_rejected(self):
        user = make_user()
        commodity = SimpleNamespace(id=1, name="امام")
        db = FakeDB(
            execute_results=[FakeResult(user), FakeResult(commodity), FakeResult(None)]
        )
        client = self._make_client(db)
        with patch.object(settings, "shieldtrade_bridge_token", self.TOKEN), patch.object(
            settings, "offer_model_price_guard_enabled", True
        ), patch(
            "api.routers.shieldtrade_bridge.evaluate_current_market_schedule",
            AsyncMock(
                return_value=SimpleNamespace(is_open=True, timezone="Asia/Tehran")
            ),
        ), patch(
            "api.routers.shieldtrade_bridge.get_trading_settings_async",
            AsyncMock(
                return_value=SimpleNamespace(
                    max_active_offers=5, offer_expiry_minutes=10
                )
            ),
        ), patch(
            "core.services.trade_service.get_trading_settings",
            return_value=SimpleNamespace(
                lot_min_size=1,
                lot_max_count=3,
                offer_min_quantity=1,
                offer_max_quantity=1000,
            ),
        ), patch(
            "api.routers.shieldtrade_bridge.configured_telegram_delivery_producer_mode",
            return_value=TelegramDeliveryRuntimeMode.LEGACY,
        ), patch(
            "core.services.offer_model_price_guard.evaluate_offer_model_price_guard",
            AsyncMock(
                return_value=SimpleNamespace(
                    allowed=False,
                    message="قیمت واردشده خارج از محدوده مجاز است.",
                )
            ),
        ):
            response = client.post(
                "/api/internal/shieldtrade-bridge/offers",
                json=self._payload(condition_severity_score=85),
                headers=self.HEADERS,
            )

        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertFalse(body["accepted"])
        self.assertEqual(body["reason"], "validation_rejected")
        self.assertEqual(body["detail"], "قیمت واردشده خارج از محدوده مجاز است.")

    def test_direct_command_auto_scores_condition_from_notes(self):
        offer = build_authoritative_offer(
            OfferCreationCommand(
                source_surface=OfferSourceSurface.WEBAPP,
                owner_user_id=1,
                actor_user_id=1,
                offer_type="buy",
                settlement_type=SettlementType.TOMORROW,
                commodity_id=7,
                quantity=5,
                price=1000,
                notes="فیش تا 2 ملت",
            )
        )

        self.assertTrue(offer.is_conditional)
        self.assertGreaterEqual(offer.condition_severity_score, 45)
        self.assertTrue(offer.exclude_from_competitive_price)

    def test_direct_command_with_empty_notes_is_unconditional(self):
        offer = build_authoritative_offer(
            OfferCreationCommand(
                source_surface=OfferSourceSurface.TELEGRAM_BOT,
                owner_user_id=1,
                actor_user_id=1,
                offer_type="buy",
                settlement_type="cash",
                commodity_id=7,
                quantity=5,
                price=1000,
                notes=None,
            )
        )

        self.assertFalse(offer.is_conditional)
        self.assertEqual(offer.condition_severity_score, 0)
        self.assertFalse(offer.exclude_from_competitive_price)

    def test_explicit_unconditional_flags_are_not_rescored(self):
        offer = build_authoritative_offer(
            OfferCreationCommand(
                source_surface=OfferSourceSurface.TELEGRAM_BOT,
                owner_user_id=1,
                actor_user_id=1,
                offer_type="buy",
                settlement_type="cash",
                commodity_id=7,
                quantity=5,
                price=1000,
                notes="فیش تا 2 ملت",
                is_conditional=False,
                condition_severity_score=0,
            )
        )

        self.assertFalse(offer.is_conditional)
        self.assertEqual(offer.condition_severity_score, 0)
        self.assertFalse(offer.exclude_from_competitive_price)

    def test_explicit_severity_normalizes_conditional_flag(self):
        offer = build_authoritative_offer(
            OfferCreationCommand(
                source_surface=OfferSourceSurface.TELEGRAM_BOT,
                owner_user_id=1,
                actor_user_id=1,
                offer_type="buy",
                settlement_type="cash",
                commodity_id=7,
                quantity=5,
                price=1000,
                notes="شرط",
                is_conditional=False,
                condition_severity_score=85,
            )
        )

        self.assertTrue(offer.is_conditional)
        self.assertEqual(offer.condition_severity_score, 85)
        self.assertTrue(offer.exclude_from_competitive_price)


if __name__ == "__main__":
    unittest.main()
