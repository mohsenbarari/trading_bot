"""Focused tests for bridged floating dynamic lotting, whole-only detection,
group partial-fill reduction, and ultra-short partial-lot owner approval."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

from api.routers import shieldtrade_bridge
from api.routers import trades
from core.config import settings
from core.db import get_db
from core.market_intelligence.coin_offer_conditions import (
    has_whole_only_quantity_restriction,
)
from core.offer_request_identity import generate_offer_request_public_id
from core.services.trade_service import compute_floating_lot_sizes
from core.telegram_delivery_overtime_owner_approval_contract import (
    M23_OWNER_APPROVAL_TITLE,
    M28_OWNER_APPROVE_BUTTON,
    M28_OWNER_REJECT_BUTTON,
    build_bridged_owner_approval_reply_markup,
    build_bridged_owner_approval_text,
    build_overtime_owner_approval_reply_markup,
    build_overtime_owner_approval_text,
)
from models.offer import OfferStatus, OfferType
from models.offer_request import OfferRequestStatus, OfferRequestWorkflow


class FloatingLotSizesTests(unittest.TestCase):
    def test_exact_walkthrough_and_small_sizes(self):
        self.assertIsNone(compute_floating_lot_sizes(1, 1))
        self.assertEqual(compute_floating_lot_sizes(2, 2), [1, 1])
        self.assertEqual(compute_floating_lot_sizes(3, 3), [2, 1])
        self.assertEqual(compute_floating_lot_sizes(3, 2), [1, 1])
        self.assertEqual(compute_floating_lot_sizes(4, 4), [2, 1, 1])
        self.assertEqual(compute_floating_lot_sizes(5, 5), [2, 2, 1])

        # Walkthrough: initial 30 -> min_lot = 6
        self.assertEqual(compute_floating_lot_sizes(30, 30), [15, 9, 6])
        self.assertEqual(compute_floating_lot_sizes(30, 23), [10, 7, 6])
        self.assertEqual(compute_floating_lot_sizes(30, 17), [10, 7])
        self.assertIsNone(compute_floating_lot_sizes(30, 10))
        self.assertIsNone(compute_floating_lot_sizes(30, 7))

        # Common large market sizes
        self.assertEqual(compute_floating_lot_sizes(10, 10), [5, 3, 2])
        self.assertEqual(compute_floating_lot_sizes(20, 20), [10, 6, 4])
        self.assertEqual(compute_floating_lot_sizes(50, 50), [25, 15, 10])
        self.assertEqual(compute_floating_lot_sizes(100, 100), [50, 30, 20])

    def test_invariants_across_1_to_100(self):
        for initial in range(1, 101):
            min_lot = max(1, initial // 5)
            for remaining in range(1, initial + 1):
                lots = compute_floating_lot_sizes(initial, remaining)
                if lots is None:
                    self.assertTrue(remaining <= 1 or remaining < 2 * min_lot, (initial, remaining, min_lot))
                    continue
                self.assertLessEqual(len(lots), 3, (initial, remaining, lots))
                self.assertGreaterEqual(len(lots), 2, (initial, remaining, lots))
                self.assertEqual(sum(lots), remaining, (initial, remaining, lots))
                self.assertEqual(lots, sorted(lots, reverse=True), (initial, remaining, lots))
                self.assertTrue(all(x >= min_lot for x in lots), (initial, remaining, min_lot, lots))
                if len(lots) == 3 and not (min_lot == 1 and remaining in (4, 5)):
                    self.assertEqual(len(set(lots)), 3, (initial, remaining, lots))


class WholeOnlyRestrictionTests(unittest.TestCase):
    def test_mined_variants_detected_and_no_false_positives(self):
        true_cases = [
            "30 تا امام 252000 یکجا",
            "30 تا یک جا",
            "30 تا یجا",
            "30 تا ی جا",
            "30 تا یه جا",
            "30 تا یهجا",
            "5 تا بکجا",
            "30تا 164500 ف یج",
            "30 تا ی ج",
            "30 تا یه ج",
            "30 تا یک ج",
            "50تا خ ۱۷۶یجاشب حساب",
            "50 تا يجا",
            "30 تا يكجا",
            "10 تا باهم",
            "10 تا با هم",
            "10 تا همه با هم",
            "10 تا فقط کل",
            "10 تا کامل",
            "10 تا بدون تک",
            "10 تا تک نمیدم",
            "10 تا خرد نمیدم",
            "50 تا حداقل 20 تا",
        ]
        false_cases = [
            "30 تا امام 252000",
            "30 تا یجوری",
            "30 تا یکجوری",
            "30 تا پله ای",
            "30 تا بخشی",
        ]
        for text in true_cases:
            with self.subTest(text=text):
                self.assertTrue(has_whole_only_quantity_restriction(text))
        for text in false_cases:
            with self.subTest(text=text):
                self.assertFalse(has_whole_only_quantity_restriction(text))


class BridgedApprovalCopyTests(unittest.TestCase):
    def test_bridged_ultra_short_copy_and_standard_copy_preserved(self):
        partial_text = build_bridged_owner_approval_text(
            offer_type="sell",
            commodity_name="امام",
            settlement_label="فردایی",
            price=252000,
            requested_quantity=6,
            remaining_quantity=23,
            is_partial_normal=True,
        )
        self.assertEqual(
            partial_text,
            "📦 درخواست معامله جزئی (6 از 23 عدد)\n"
            "🔴 فروش امام فردایی · 252,000\n"
            "به دلیل جزئی بودن، تأیید شما لازم است · ⏱ ۳۰ ثانیه",
        )
        overtime_text = build_bridged_owner_approval_text(
            offer_type="buy",
            commodity_name="ربع بهار",
            settlement_label="نقدی",
            price=70500,
            requested_quantity=10,
            remaining_quantity=10,
            is_partial_normal=False,
        )
        self.assertIn("⏳ درخواست در وقت اضافه (10 از 10 عدد)", overtime_text)
        self.assertIn("🟢 خرید ربع بهار نقدی · 70,500", overtime_text)
        valid_req_id = generate_offer_request_public_id()
        markup = build_bridged_owner_approval_reply_markup(
            request_public_id=valid_req_id,
            requested_quantity=6,
        )
        self.assertEqual(markup["inline_keyboard"][0][0]["text"], "✅ تأیید 6 عدد")
        self.assertEqual(markup["inline_keyboard"][0][1]["text"], "❌ رد")

        # Non-bridged standard copy remains untouched (M23..M28)
        std_text = build_overtime_owner_approval_text(offer_text="فروش ۱۰ امام")
        self.assertIn(M23_OWNER_APPROVAL_TITLE, std_text)
        std_markup = build_overtime_owner_approval_reply_markup(
            request_public_id=valid_req_id
        )
        self.assertEqual(std_markup["inline_keyboard"][0][0]["text"], M28_OWNER_APPROVE_BUTTON)
        self.assertEqual(std_markup["inline_keyboard"][0][1]["text"], M28_OWNER_REJECT_BUTTON)


class BridgedTradeRulesTests(unittest.IsolatedAsyncioTestCase):
    def test_requires_bridged_partial_owner_approval_helper(self):
        bridged = SimpleNamespace(external_source="shieldtrade_group", external_source_key="k1", quantity=30)
        normal = SimpleNamespace(external_source=None, external_source_key=None, quantity=30)
        self.assertFalse(trades._requires_bridged_partial_owner_approval(bridged, 30))
        self.assertTrue(trades._requires_bridged_partial_owner_approval(bridged, 23))
        self.assertTrue(trades._requires_bridged_partial_owner_approval(bridged, 6))
        self.assertFalse(trades._requires_bridged_partial_owner_approval(normal, 6))

    def test_apply_offer_trade_mutation_re_lots_bridged_offer_and_flips_wholesale(self):
        offer = SimpleNamespace(
            external_source="shieldtrade_group",
            external_source_key="st:1:2",
            quantity=30,
            remaining_quantity=23,
            is_wholesale=False,
            lot_sizes=[10, 7, 6],
            status=OfferStatus.ACTIVE,
        )
        self.assertTrue(trades._apply_offer_trade_mutation(offer, 6))
        self.assertEqual(offer.remaining_quantity, 17)
        self.assertEqual(offer.lot_sizes, [10, 7])
        self.assertFalse(offer.is_wholesale)

        self.assertTrue(trades._apply_offer_trade_mutation(offer, 7))
        self.assertEqual(offer.remaining_quantity, 10)
        self.assertIsNone(offer.lot_sizes)
        self.assertTrue(offer.is_wholesale)

    def test_normal_phase_bridged_partial_does_not_set_overtime_trade_committed(self):
        created = datetime(2026, 12, 21, 10, 0, 0)
        offer = SimpleNamespace(
            external_source="shieldtrade_group",
            external_source_key="st:1:2",
            created_at=created,
            quantity=30,
            normal_lifetime_minutes_override=2,
            overtime_minutes_snapshot=3,
            overtime_trade_committed=False,
        )
        ledger = SimpleNamespace(
            workflow_kind=OfferRequestWorkflow.OVERTIME,
            requested_quantity=6,
            received_at=created + timedelta(seconds=30),
            offer_owner_user_id=1,
            result_status=OfferRequestStatus.OVERTIME_PRESENTED,
        )
        with patch("api.routers.trades.record_completed_trade"):
            trades._finalize_successful_trade_ledger(
                ledger,
                offer=offer,
                resulting_trade_id=99,
                approving_overtime=True,
                overtime_decided_by_user_id=1,
            )
        self.assertFalse(offer.overtime_trade_committed)

        # Overtime-phase bridged approval DOES set overtime_trade_committed=True
        ot_ledger = SimpleNamespace(
            workflow_kind=OfferRequestWorkflow.OVERTIME,
            requested_quantity=6,
            received_at=created + timedelta(minutes=3),
            offer_owner_user_id=1,
            result_status=OfferRequestStatus.OVERTIME_PRESENTED,
        )
        with patch("api.routers.trades.record_completed_trade"):
            trades._finalize_successful_trade_ledger(
                ot_ledger,
                offer=offer,
                resulting_trade_id=100,
                approving_overtime=True,
                overtime_decided_by_user_id=1,
            )
        self.assertTrue(offer.overtime_trade_committed)


class ShieldTradeReduceEndpointTests(unittest.TestCase):
    def setUp(self):
        self.app = FastAPI()
        self.app.include_router(shieldtrade_bridge.router, prefix="/api")

        async def override_db():
            yield self.db

        self.db = MagicMock()
        self.db.commit = AsyncMock()
        self.db.flush = AsyncMock()
        self.db.rollback = AsyncMock()
        self.db.get = AsyncMock(return_value=None)
        self.app.dependency_overrides[get_db] = override_db
        self.client = TestClient(self.app)
        self.headers = {"Authorization": "Bearer bridge-test-token"}

    def test_reduce_re_lots_and_invalidates_impossible_pending_request(self):
        offer = SimpleNamespace(
            id=42,
            offer_public_id="ofr_br_42",
            external_source="shieldtrade_group",
            external_source_key="st:-100:300",
            commodity_id=1,
            commodity=SimpleNamespace(name="امام"),
            quantity=30,
            remaining_quantity=30,
            price=252000,
            is_wholesale=False,
            lot_sizes=[15, 9, 6],
            original_lot_sizes=[15, 9, 6],
            status=OfferStatus.ACTIVE,
            created_at=datetime.now(timezone.utc).replace(tzinfo=None),
            overtime_minutes_snapshot=3,
            normal_lifetime_minutes_override=2,
            home_server="foreign",
        )
        bad_pending = SimpleNamespace(
            id=9,
            requested_quantity=15,
            offer_owner_user_id=1,
            requester_user_id=2,
            request_home_server="foreign",
            request_public_id="orq_bad_9",
            result_status=OfferRequestStatus.OVERTIME_PRESENTED,
        )
        result_mock = MagicMock()
        result_mock.scalar_one_or_none.return_value = offer
        self.db.execute = AsyncMock(return_value=result_mock)

        with patch.object(settings, "shieldtrade_bridge_token", "bridge-test-token"), patch(
            "api.routers.shieldtrade_bridge.get_trading_settings_async",
            AsyncMock(return_value=SimpleNamespace(offer_expiry_minutes=2)),
        ), patch(
            "api.routers.shieldtrade_bridge.list_nonterminal_overtime_requests",
            AsyncMock(return_value=[bad_pending]),
        ), patch(
            "api.routers.shieldtrade_bridge.invalidate_request",
            AsyncMock(),
        ) as inv_mock, patch(
            "api.routers.shieldtrade_bridge.promote_next_for_owner",
            AsyncMock(),
        ), patch(
            "api.routers.shieldtrade_bridge._publish_offer_event_safely",
            AsyncMock(),
        ) as pub_mock, patch(
            "api.routers.trades._update_channel_buttons_async",
            AsyncMock(),
        ), patch(
            "sqlalchemy.orm.attributes.flag_modified",
        ):
            resp = self.client.post(
                "/api/internal/shieldtrade-bridge/offers/reduce",
                json={
                    "external_source_key": "st:-100:300",
                    "delta_quantity": 7,
                    "new_remaining_quantity": 23,
                    "group_event_key": "grp:-100:304",
                },
                headers=self.headers,
            )

        self.assertEqual(resp.status_code, 200)
        body = resp.json()
        self.assertTrue(body["updated"])
        self.assertEqual(body["remaining_quantity"], 23)
        self.assertEqual(body["lot_sizes"], [10, 7, 6])
        self.assertFalse(body["is_wholesale"])
        inv_mock.assert_awaited_once()
        pub_mock.assert_awaited_once()

    def test_create_whole_only_stays_wholesale(self):
        user = SimpleNamespace(
            id=11, telegram_id=777, role="standard", deleted_at=None, trading_restricted_until=None
        )
        commodity = SimpleNamespace(id=1, name="امام")
        execute_results = [
            MagicMock(scalar_one_or_none=MagicMock(return_value=user)),
            MagicMock(scalar_one_or_none=MagicMock(return_value=commodity)),
            MagicMock(scalar_one_or_none=MagicMock(return_value=None)),
        ]
        self.db.execute = AsyncMock(side_effect=execute_results)
        create_mock = AsyncMock(
            return_value=SimpleNamespace(
                created=True,
                offer=SimpleNamespace(
                    id=505,
                    offer_public_id="ofr_505",
                    offer_type=OfferType.SELL,
                    settlement_type="tomorrow",
                    commodity_id=1,
                    commodity=commodity,
                    quantity=30,
                    remaining_quantity=30,
                    price=252000,
                    status=OfferStatus.ACTIVE,
                    created_at=datetime.now(timezone.utc).replace(tzinfo=None),
                    notes="یج",
                    is_conditional=True,
                    condition_severity_score=0,
                    is_wholesale=True,
                    lot_sizes=None,
                    original_lot_sizes=None,
                    overtime_minutes_snapshot=3,
                    normal_lifetime_minutes_override=2,
                ),
            )
        )
        with patch.object(settings, "shieldtrade_bridge_token", "bridge-test-token"), patch(
            "api.routers.shieldtrade_bridge.is_user_trade_blocked", return_value=False
        ), patch(
            "api.routers.shieldtrade_bridge.check_user_limits", return_value=(True, None)
        ), patch(
            "api.routers.shieldtrade_bridge.evaluate_current_market_schedule",
            AsyncMock(return_value=SimpleNamespace(is_open=True)),
        ), patch(
            "api.routers.shieldtrade_bridge.get_trading_settings_async",
            AsyncMock(return_value=SimpleNamespace(max_active_offers=5, offer_expiry_minutes=2)),
        ), patch(
            "api.routers.shieldtrade_bridge.create_authoritative_offer_with_outcome",
            create_mock,
        ), patch(
            "api.routers.shieldtrade_bridge._publish_offer_event_safely",
            AsyncMock(),
        ), patch(
            "core.offer_priority_sync.dispatch_offer_priority_sync_once",
            AsyncMock(),
        ), patch(
            "core.web_push.schedule_market_offer_web_push",
        ):
            resp = self.client.post(
                "/api/internal/shieldtrade-bridge/offers",
                json={
                    "external_source_key": "st:-100:700",
                    "chat_id": -100,
                    "message_id": 700,
                    "telegram_user_id": 777,
                    "side": "sell",
                    "commodity_code": "IMAM",
                    "quantity": 30,
                    "price": 252000,
                    "settlement_type": "tomorrow",
                    "is_whole_only": True,
                    "is_conditional": True,
                    "condition_severity_score": 0,
                    "notes": "یج",
                },
                headers=self.headers,
            )
        self.assertEqual(resp.status_code, 200)
        cmd = create_mock.await_args.args[1]
        self.assertTrue(cmd.is_wholesale)
        self.assertIsNone(cmd.lot_sizes)
