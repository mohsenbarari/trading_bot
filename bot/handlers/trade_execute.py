import asyncio
import logging
import json
import hashlib
from aiogram import Router, F, types, Bot
from typing import Optional, Mapping
from sqlalchemy import select
from sqlalchemy.orm import selectinload
from datetime import datetime
from fastapi import BackgroundTasks, HTTPException
from fastapi.responses import JSONResponse

from models.user import User
from models.offer import Offer, OfferType, OfferStatus
from models.offer_request import OfferRequest, OfferRequestSourceSurface, OfferRequestStatus
from models.trade import Trade
from core.config import settings
from core.db import AsyncSessionLocal
from bot.utils.customer_display import resolve_customer_display_name_for_viewer
from bot.utils.redis_helpers import check_double_click
from core.utils import check_user_limits, to_jalali_str, utc_now
from core.enums import UserRole
from core.offer_settlement import settlement_type_value, trade_settlement_message_line
from core.offer_quantity import coalesce_offer_remaining_quantity
from core.services.bot_access_policy import bot_access_denial_message, evaluate_bot_access, evaluate_bot_access_local_state
from core.services.block_service import is_trade_blocked_by_principals
from core.services.customer_relation_service import (
    CUSTOMER_ACTIVITY_NOT_ALLOWED_PUBLIC_MESSAGE,
)
from bot.callbacks import ChannelTradeCallback, ChannelTradePublicCallback
from bot.telegram_callback_answer import answer_callback_query_via_runtime
from bot.telegram_interaction_message import (
    answer_callback_message_via_runtime,
    edit_callback_message_via_runtime,
    edit_callback_reply_markup_via_runtime,
    schedule_delivery_receipt_markup_cleanup_via_runtime,
)
from api.deps import EffectiveOwnerActor
from api.routers.trades import TradeCreate, _execute_trade_authoritatively_with_transient_retry
from core.services.trade_service import (
    build_lot_unavailable_suggestion_payload,
    get_available_trade_amounts,
    rebind_lot_unavailable_suggestion_payload,
    validate_offer_trade_amount,
)
from core.services.telegram_offer_channel_service import apply_offer_channel_state
from core.services.telegram_offer_publication_service import (
    load_telegram_publication_state_for_update,
)
from core.services.telegram_offer_queue_service import (
    TelegramOfferQueueError,
    enqueue_current_offer_delivery,
)
from core.server_routing import current_server, is_remote_home
from core.trade_forwarding import forward_trade_to_home_server
from core.trade_forward_pending import (
    AMBIGUOUS_FORWARD_PENDING_MESSAGE,
    mark_trade_forward_pending,
    reconcile_trade_forward_pending,
)
from core.trading_observability import log_trading_event
from core.telegram_delivery_runtime_policy import (
    TelegramDeliveryRuntimeMode,
    configured_telegram_delivery_runtime,
)
from core.telegram_delivery_queue_contract import TelegramDeliveryAction
from bot.utils.trade_suggestion_messages import (
    PRIVATE_SUGGESTION_CONFIRM_TIMEOUT,
    build_offer_trade_buttons,
    build_trade_amount_buttons,
    remove_trade_suggestion_record,
    schedule_trade_suggestion_cleanup,
    schedule_trade_suggestion_pending_reset,
    upsert_trade_suggestion_record,
)


logger = logging.getLogger(__name__)

router = Router()

OFFER_UNAVAILABLE_CALLBACK_MESSAGE = "این لفظ دیگر در دسترس نیست."
OFFER_INACTIVE_CALLBACK_MESSAGE = "این لفظ دیگر فعال نیست."
BOT_REMOTE_HOME_FORWARD_TIMEOUT_SECONDS = 2.0

TRADE_TERMINAL_ERROR_MESSAGES = {
    "overtime_cancelled_by_requester": "این درخواست قبلاً لغو شده است.",
    "overtime_rejected_by_owner": "این درخواست قبلاً رد شده است.",
    "overtime_expired": "مهلت این درخواست پایان یافته است.",
    "overtime_completed": "این درخواست قبلاً نهایی شده است.",
}


def _user_facing_trade_error(detail: object) -> str:
    """Return a short Telegram-safe error without exposing structured API fields."""
    fallback = "امکان انجام این معامله وجود ندارد."
    if isinstance(detail, Mapping):
        error_code = str(detail.get("error_code") or "").strip().lower()
        if error_code in TRADE_TERMINAL_ERROR_MESSAGES:
            return TRADE_TERMINAL_ERROR_MESSAGES[error_code]
        message = detail.get("message")
        return str(message).strip() if isinstance(message, str) and message.strip() else fallback
    if isinstance(detail, str) and detail.strip():
        return detail.strip()
    return fallback


def _presented_trade_error(detail: object) -> str:
    message = _user_facing_trade_error(detail)
    if message == CUSTOMER_ACTIVITY_NOT_ALLOWED_PUBLIC_MESSAGE:
        return message
    return f"❌ {message}"


async def _queue_authoritative_channel_offer_refresh(
    session,
    offer: Offer,
    *,
    invalid_active_action: bool,
) -> bool:
    """Expedite a canonical channel refresh after a stale button click."""
    if current_server() != "foreign":
        return False
    if (
        configured_telegram_delivery_runtime().mode
        != TelegramDeliveryRuntimeMode.QUEUE_V1
    ):
        return False
    try:
        state = await load_telegram_publication_state_for_update(session, offer)
        if state is None or not getattr(state, "telegram_message_id", None):
            return False
        action = (
            TelegramDeliveryAction.INVALID_ACTION_BUTTON_EDIT
            if invalid_active_action
            else None
        )
        await enqueue_current_offer_delivery(
            session,
            current_server=current_server(),
            offer=offer,
            state=state,
            expected_channel_id=settings.channel_id,
            offer_expiry_minutes=None,
            action=action,
        )
        await session.commit()
        return True
    except TelegramOfferQueueError as exc:
        await session.rollback()
        logger.warning(
            "Rejected unsafe channel refresh after stale offer action",
            extra={
                "event": "telegram.invalid_offer_action_refresh_rejected",
                "offer_public_id": str(
                    getattr(offer, "offer_public_id", "") or ""
                )[:40],
                "reason": str(exc)[:120],
            },
        )
        return False
    except Exception as exc:
        await session.rollback()
        logger.warning(
            "Failed to queue channel refresh after stale offer action",
            extra={
                "event": "telegram.invalid_offer_action_refresh_failed",
                "offer_public_id": str(
                    getattr(offer, "offer_public_id", "") or ""
                )[:40],
                "error_class": type(exc).__name__,
            },
        )
        return False


def _callback_offer_public_id(callback_data) -> str | None:
    public_id = getattr(callback_data, "offer_public_id", None)
    if public_id is None:
        return None
    public_id = str(public_id).strip()
    return public_id or None


def _callback_offer_id(callback_data) -> int | None:
    try:
        offer_id = int(getattr(callback_data, "offer_id", 0))
    except (TypeError, ValueError):
        return None
    return offer_id if offer_id > 0 else None


async def _load_callback_offer(session, callback_data, *, lock_for_update: bool = True) -> Offer | None:
    public_id = _callback_offer_public_id(callback_data)
    if public_id:
        stmt = select(Offer).where(Offer.offer_public_id == public_id)
    else:
        offer_id = _callback_offer_id(callback_data)
        if offer_id is None:
            return None
        stmt = select(Offer).where(Offer.id == offer_id)
    if lock_for_update:
        stmt = stmt.with_for_update()
    return (await session.execute(stmt)).scalar_one_or_none()


def _compact_idempotency_key(prefix: str, raw_value: object, *, max_length: int = 64) -> str:
    raw_text = str(raw_value or "").strip()
    candidate = f"{prefix}:{raw_text}"
    if len(candidate) <= max_length:
        return candidate
    digest = hashlib.sha256(raw_text.encode("utf-8")).hexdigest()[:32]
    return f"{prefix}:{digest}"[:max_length]


def _channel_trade_idempotency_key(
    *,
    callback: types.CallbackQuery,
    user: User,
    offer: Offer,
    actual_amount: int,
) -> str:
    callback_message = getattr(callback, "message", None)
    message_id = getattr(callback_message, "message_id", None)
    offer_ref = getattr(offer, "offer_public_id", None) or f"legacy_offer:{getattr(offer, 'id', '')}"
    remaining = getattr(offer, "remaining_quantity", None)
    if remaining is None:
        remaining = getattr(offer, "quantity", "")
    return _compact_idempotency_key(
        "telegram_callback",
        f"{getattr(user, 'id', '')}:{offer_ref}:{actual_amount}:remaining:{remaining}:{message_id or 'no_message'}",
    )


def _snapshot_get(snapshot: object, key: str, default: object = None) -> object:
    if isinstance(snapshot, Mapping):
        return snapshot.get(key, default)
    return getattr(snapshot, key, default)


def _safe_offer_snapshot_id(snapshot: object) -> object:
    if isinstance(snapshot, Mapping):
        return snapshot.get("id")
    return getattr(snapshot, "__dict__", {}).get("id")


def _safe_enum_value(value: object) -> object:
    return getattr(value, "value", value)


def _remote_trade_offer_snapshot(
    offer: Offer | object,
    *,
    counterparty_name: str | None,
) -> dict[str, object]:
    """Capture offer fields while the ORM object is still attached and loaded."""
    commodity = getattr(offer, "commodity", None)
    offer_user = getattr(offer, "user", None)
    return {
        "id": getattr(offer, "id", None),
        "offer_type": _safe_enum_value(getattr(offer, "offer_type", None)),
        "settlement_type": settlement_type_value(getattr(offer, "settlement_type", None)),
        "price": getattr(offer, "price", None),
        "notes": getattr(offer, "notes", None),
        "commodity_name": getattr(commodity, "name", None),
        "counterparty_name": counterparty_name,
    }


def _build_remote_trade_success_message(body: object, fallback_offer: object, amount: int) -> str:
    fallback_notes = _snapshot_get(fallback_offer, "notes")
    if isinstance(body, dict):
        trade_type = str(body.get("trade_type") or "").lower()
        if trade_type == "buy":
            trade_emoji = "🟢"
            trade_label = "خرید"
        elif trade_type == "sell":
            trade_emoji = "🔴"
            trade_label = "فروش"
        else:
            trade_emoji = "✅"
            trade_label = "معامله"

        price = body.get("price") or _snapshot_get(fallback_offer, "price", 0) or 0
        quantity = body.get("quantity") or amount
        commodity_name = body.get("commodity_name") or _snapshot_get(fallback_offer, "commodity_name") or "نامشخص"
        counterparty_name = (
            body.get("counterparty_name")
            or body.get("offer_user_name")
            or _snapshot_get(fallback_offer, "counterparty_name")
            or "نامشخص"
        )
        trade_number = body.get("trade_number")
        created_at = body.get("created_at")
        offer_notes = body.get("offer_notes") or fallback_notes
        settlement_type = body.get("settlement_type") or _snapshot_get(fallback_offer, "settlement_type")

        lines = [
            f"{trade_emoji} {trade_label}",
            "",
            f"💰 فی: {int(price):,}" if isinstance(price, (int, float)) else f"💰 فی: {price}",
            f"📦 تعداد: {quantity}",
            f"🏷️ کالا: {commodity_name}",
            trade_settlement_message_line(settlement_type),
            f"👤 طرف معامله: {counterparty_name}",
        ]
        normalized_notes = " ".join(str(offer_notes or "").split())
        if normalized_notes:
            lines.append(f"📝 توضیحات: {normalized_notes}")
        if trade_number:
            lines.append(f"🔢 شماره معامله: {trade_number}")
        if created_at:
            lines.append(f"🕐 زمان معامله: {created_at}")
        return "\n".join(lines)

    fallback_offer_type = str(_safe_enum_value(_snapshot_get(fallback_offer, "offer_type")) or "").lower()
    if fallback_offer_type == OfferType.SELL.value:
        fallback_trade_emoji = "🟢"
        fallback_trade_label = "خرید"
    elif fallback_offer_type == OfferType.BUY.value:
        fallback_trade_emoji = "🔴"
        fallback_trade_label = "فروش"
    else:
        fallback_trade_emoji = "✅"
        fallback_trade_label = "معامله"

    lines = [
        f"{fallback_trade_emoji} {fallback_trade_label}",
        "",
        f"💰 فی: {(_snapshot_get(fallback_offer, 'price', 0) or 0):,}",
        f"📦 تعداد: {amount}",
        f"🏷️ کالا: {_snapshot_get(fallback_offer, 'commodity_name') or 'نامشخص'}",
        trade_settlement_message_line(_snapshot_get(fallback_offer, "settlement_type")),
    ]
    fallback_counterparty = _snapshot_get(fallback_offer, "counterparty_name")
    if fallback_counterparty:
        lines.append(f"👤 طرف معامله: {fallback_counterparty}")
    normalized_notes = " ".join(str(fallback_notes or "").split())
    if normalized_notes:
        lines.append(f"📝 توضیحات: {normalized_notes}")
    return "\n".join(lines)


async def _notify_remote_trade_success(
    bot: Bot,
    user: User,
    offer: object,
    amount: int,
    body: object,
    *,
    fallback_chat_id: int | None = None,
    idempotency_key: str | None = None,
) -> None:
    log_trading_event(
        logger,
        "remote_home_trade_success_message.receipt_backed",
        action="trading_side_effect",
        result="noop",
        side_effect="telegram_message",
        offer_id=_safe_offer_snapshot_id(offer),
        has_idempotency_key=bool(idempotency_key),
        reason="receipt_backed_delivery",
    )


async def _notify_remote_trade_success_when_recovered(
    *,
    bot: Bot,
    user: User,
    offer_snapshot: object,
    amount: int,
    idempotency_key: str,
    fallback_chat_id: int | None,
) -> None:
    try:
        recovered_body = await _wait_for_forwarded_trade_completion(
            idempotency_key,
            viewer_user_id=user.id,
            grace_seconds=max(settings.trade_forward_grace_seconds, 8),
        )
        if not recovered_body:
            log_trading_event(
                logger,
                "remote_home_trade_success_message.recovery_missed",
                level="warning",
                action="trading_side_effect",
                result="noop",
                side_effect="telegram_message",
                offer_id=_safe_offer_snapshot_id(offer_snapshot),
                has_idempotency_key=bool(idempotency_key),
            )
            return
        await _notify_remote_trade_success(
            bot,
            user,
            offer_snapshot,
            amount,
            recovered_body,
            fallback_chat_id=fallback_chat_id,
            idempotency_key=idempotency_key,
        )
    except Exception as exc:
        log_trading_event(
            logger,
            "remote_home_trade_success_message.recovery_failed",
            level="warning",
            action="trading_side_effect",
            result="failure",
            side_effect="telegram_message",
            offer_id=_safe_offer_snapshot_id(offer_snapshot),
            has_idempotency_key=bool(idempotency_key),
            error_class=type(exc).__name__,
        )


def _schedule_remote_trade_success_recovery(
    *,
    bot: Bot,
    user: User,
    offer_snapshot: object,
    amount: int,
    idempotency_key: str,
    fallback_chat_id: int | None,
) -> None:
    asyncio.create_task(
        _notify_remote_trade_success_when_recovered(
            bot=bot,
            user=user,
            offer_snapshot=offer_snapshot,
            amount=amount,
            idempotency_key=idempotency_key,
            fallback_chat_id=fallback_chat_id,
        )
    )


async def update_offer_channel_markup(bot: Bot, offer: Offer) -> None:
    """همیشه دکمه‌های کانال را با channel_message_id واقعی به‌روزرسانی کن."""
    if not offer.channel_message_id:
        return
    if (
        configured_telegram_delivery_runtime().mode
        == TelegramDeliveryRuntimeMode.QUEUE_V1
    ):
        return

    if offer.remaining_quantity <= 0 or offer.status != OfferStatus.ACTIVE:
        await apply_offer_channel_state(offer, reason="bot_channel_trade")
        return

    new_keyboard = build_offer_trade_buttons(
        offer.id,
        offer.quantity,
        offer.remaining_quantity,
        offer.is_wholesale,
        list(offer.lot_sizes) if offer.lot_sizes else None,
        offer_public_id=getattr(offer, "offer_public_id", None),
    )
    await bot.edit_message_reply_markup(
        chat_id=settings.channel_id,
        message_id=offer.channel_message_id,
        reply_markup=new_keyboard,
    )


async def send_or_update_trade_suggestion_message(
    callback: types.CallbackQuery,
    bot: Bot,
    target_chat_id: int,
    payload: dict,
    user: User | None = None,
) -> None:
    """ارسال یا به‌روزرسانی پیام پیشنهاد معامله با دکمه‌های لات باقی‌مانده."""
    reply_markup = build_trade_amount_buttons(
        payload["offer_id"],
        payload["available_lots"],
        offer_public_id=payload.get("offer_public_id"),
    )
    callback_message = callback.message
    is_private_suggestion_message = bool(
        callback_message
        and callback_message.chat
        and callback_message.chat.id == target_chat_id
        and callback_message.chat.id != settings.channel_id
    )

    if is_private_suggestion_message:
        try:
            if (
                configured_telegram_delivery_runtime().mode
                == TelegramDeliveryRuntimeMode.QUEUE_V1
            ):
                if user is None:
                    raise ValueError("trade_suggestion_user_missing")
                await edit_callback_message_via_runtime(
                    callback,
                    user,
                    payload["message"],
                    action=TelegramDeliveryAction.TRADE_ALTERNATIVE,
                    reply_markup=reply_markup,
                )
            else:
                await callback_message.edit_text(
                    payload["message"],
                    reply_markup=reply_markup,
                )
            await upsert_trade_suggestion_record(
                offer_id=int(payload["offer_id"]),
                chat_id=target_chat_id,
                message_id=callback_message.message_id,
                requested_amount=int(payload["requested_amount"]),
            )
            await schedule_trade_suggestion_cleanup(bot, int(payload["offer_id"]), target_chat_id, callback_message.message_id)
            return
        except Exception as exc:
            logger.debug(f"Failed to update existing trade suggestion message: {exc}")

    if user is not None and int(user.telegram_id or 0) == int(target_chat_id):
        sent_message = await answer_callback_message_via_runtime(
            callback,
            user,
            payload["message"],
            action=TelegramDeliveryAction.TRADE_ALTERNATIVE,
            reply_markup=reply_markup,
        )
    else:
        if (
            configured_telegram_delivery_runtime().mode
            == TelegramDeliveryRuntimeMode.QUEUE_V1
        ):
            raise ValueError("trade_suggestion_queue_route_invalid")
        sent_message = await bot.send_message(
            chat_id=target_chat_id,
            text=payload["message"],
            reply_markup=reply_markup,
        )
    if sent_message.message_id is None:
        receipt_id = int(sent_message.notification.outbox.id)
        await schedule_delivery_receipt_markup_cleanup_via_runtime(
            callback,
            user,
            receipt_id,
            delay_seconds=15.2,
            source_key="trade-suggestion-cleanup",
        )
        return
    await upsert_trade_suggestion_record(
        offer_id=int(payload["offer_id"]),
        chat_id=target_chat_id,
        message_id=sent_message.message_id,
        requested_amount=int(payload["requested_amount"]),
    )
    await schedule_trade_suggestion_cleanup(bot, int(payload["offer_id"]), target_chat_id, sent_message.message_id)


def _json_response_body(response: JSONResponse) -> dict:
    try:
        return json.loads(response.body.decode("utf-8"))
    except Exception:
        return {}


async def _acknowledge_overtime_request(
    *,
    callback: types.CallbackQuery,
    bot: Bot,
    session,
    user: User,
    body: Mapping[str, object] | dict,
) -> None:
    """Ack overtime 202 with a private M10/M11 status message + لغو درخواست."""
    from bot.overtime_request_status import (
        cancel_inline_keyboard,
        requester_status_text_for_result_status,
        send_requester_overtime_status,
    )
    from core.services.offer_overtime_request_service import (
        load_overtime_request_by_public_id,
    )

    result_status = str(body.get("result_status") or "")
    is_bridged_partial = str(body.get("approval_reason") or "") == "partial_lot"
    raw_req_qty = body.get("requested_quantity")
    req_qty = (
        int(raw_req_qty)
        if isinstance(raw_req_qty, int) and not isinstance(raw_req_qty, bool) and raw_req_qty > 0
        else None
    )
    ack = requester_status_text_for_result_status(
        result_status,
        requested_quantity=req_qty,
        is_bridged_partial=is_bridged_partial,
    )
    await answer_callback_query_via_runtime(callback, ack, show_alert=False)

    public_id = str(body.get("request_public_id") or "").strip()
    chat_id = user.telegram_id or (callback.from_user.id if callback.from_user else None)
    if not public_id or not chat_id:
        return
    ledger = await load_overtime_request_by_public_id(session, public_id)
    if ledger is not None:
        await send_requester_overtime_status(
            bot=bot,
            session=session,
            user=user,
            ledger=ledger,
            chat_id=chat_id,
            is_bridged_partial=is_bridged_partial,
        )
        commit = getattr(session, "commit", None)
        if callable(commit):
            await commit()
        return
    # Remote-home: no local ledger yet; still send status + cancel using public id.
    # Cancel clicks home-check and refuse until sync lands or Stage 7+ forward exists.
    from types import SimpleNamespace

    from models.offer_request import OfferRequestStatus

    await send_requester_overtime_status(
        bot=bot,
        session=session,
        user=user,
        ledger=SimpleNamespace(
            request_public_id=public_id,
            result_status=result_status or OfferRequestStatus.OVERTIME_QUEUED.value,
            requested_quantity=req_qty,
            telegram_message_id=None,
            requester_status_outbox_id=None,
        ),
        chat_id=chat_id,
        is_bridged_partial=is_bridged_partial,
    )


def _trade_model_to_remote_home_body(
    trade: Trade | object,
    *,
    counterparty_name: str | None,
) -> dict[str, object | None]:
    commodity = getattr(trade, "commodity", None)
    offer_user = getattr(trade, "offer_user", None)
    offer = getattr(trade, "offer", None)
    return {
        "trade_number": getattr(trade, "trade_number", None),
        "trade_type": getattr(getattr(trade, "trade_type", None), "value", getattr(trade, "trade_type", None)),
        "settlement_type": settlement_type_value(getattr(trade, "settlement_type", None)),
        "commodity_name": getattr(commodity, "name", None),
        "quantity": getattr(trade, "quantity", None),
        "price": getattr(trade, "price", None),
        "created_at": to_jalali_str(getattr(trade, "created_at", None)) or "",
        "counterparty_name": counterparty_name,
        "offer_notes": getattr(offer, "notes", None),
    }


async def _wait_for_forwarded_trade_completion(
    idempotency_key: str | None,
    *,
    viewer_user_id: int,
    grace_seconds: int | float | None = None,
) -> dict[str, object | None] | None:
    if not idempotency_key:
        return None
    wait_seconds = max(grace_seconds if grace_seconds is not None else settings.trade_forward_grace_seconds, 1)
    attempts = max(1, int(wait_seconds / 0.25))
    for attempt in range(attempts):
        async with AsyncSessionLocal() as session:
            result = await session.execute(
                select(OfferRequest)
                .where(
                    OfferRequest.idempotency_key == idempotency_key,
                    OfferRequest.result_status == OfferRequestStatus.COMPLETED_TRADE,
                )
                .order_by(OfferRequest.id.desc())
            )
            ledger = result.scalar_one_or_none()
            trade_id = getattr(ledger, "resulting_trade_id", None) if ledger else None
            if trade_id:
                trade_result = await session.execute(
                    select(Trade)
                    .options(
                        selectinload(Trade.offer_user),
                        selectinload(Trade.responder_user),
                        selectinload(Trade.commodity),
                        selectinload(Trade.offer),
                    )
                    .where(Trade.id == trade_id)
                )
                trade = trade_result.scalar_one_or_none()
                if trade:
                    counterparty_name = await resolve_customer_display_name_for_viewer(
                        session,
                        trade.offer_user,
                        viewer_user_id=viewer_user_id,
                        fallback="نامشخص",
                    )
                    return _trade_model_to_remote_home_body(
                        trade,
                        counterparty_name=counterparty_name,
                    )
        if attempt < attempts - 1:
            await asyncio.sleep(0.25)
    return None


async def _execute_confirmed_channel_trade_via_shared_command(
    *,
    callback: types.CallbackQuery,
    callback_data: ChannelTradeCallback,
    user: User,
    bot: Bot,
    session,
    offer: Offer,
    actual_amount: int,
    request_pre_gated: bool = False,
) -> None:
    if not hasattr(user, "role"):
        setattr(user, "role", UserRole.STANDARD)
    if not hasattr(user, "trading_restricted_until"):
        setattr(user, "trading_restricted_until", None)
    background_tasks = BackgroundTasks()
    offer_id = int(offer.id)
    offer_public_id = getattr(offer, "offer_public_id", None)
    idempotency_key = _channel_trade_idempotency_key(
        callback=callback,
        user=user,
        offer=offer,
        actual_amount=actual_amount,
    )
    expunge_offer = getattr(session, "expunge", None)
    if callable(expunge_offer):
        expunge_offer(offer)
    try:
        result = await _execute_trade_authoritatively_with_transient_retry(
            trade_data=TradeCreate(
                offer_id=offer_id,
                offer_public_id=offer_public_id,
                quantity=actual_amount,
                idempotency_key=idempotency_key,
            ),
            background_tasks=background_tasks,
            db=session,
            context=EffectiveOwnerActor(
                owner_user=user,
                actor_user=user,
                relation=None,
                is_accountant_context=False,
            ),
            edge_received_at=datetime.utcnow(),
            request_source_surface=OfferRequestSourceSurface.TELEGRAM_BOT,
            request_source_server=current_server(),
            request_pre_gated=request_pre_gated,
        )
    except HTTPException as exc:
        await answer_callback_query_via_runtime(
            callback,
            _presented_trade_error(exc.detail),
            show_alert=True,
        )
        return

    if isinstance(result, JSONResponse):
        body = _json_response_body(result)
        if result.status_code == 409 and body.get("error_code") == "TRADE_LOT_UNAVAILABLE":
            target_chat_id = user.telegram_id or callback.from_user.id
            await send_or_update_trade_suggestion_message(
                callback=callback,
                bot=bot,
                target_chat_id=target_chat_id,
                payload=body,
                user=user,
            )
            await answer_callback_query_via_runtime(
                callback,
                "پیشنهاد جدید برای شما ارسال شد.",
                show_alert=False,
            )
            return
        if result.status_code == 202 and str(body.get("workflow") or "") == "overtime":
            await _acknowledge_overtime_request(
                callback=callback,
                bot=bot,
                session=session,
                user=user,
                body=body,
            )
            return
        detail = body.get("detail") if isinstance(body, dict) else None
        await answer_callback_query_via_runtime(
            callback,
            _presented_trade_error(detail),
            show_alert=True,
        )
        return

    # The authoritative command above has committed before this acknowledgement.
    # Do not make the user wait for optional private-button cleanup or background
    # notifications once the final outcome is already known.
    try:
        await answer_callback_query_via_runtime(
            callback,
            "معامله ثبت شد ✅",
            show_alert=False,
        )
    except Exception as exc:
        # The trade is already committed.  A callback receipt failure must not
        # suppress cleanup or the durable counterparty/trade notifications.
        logger.debug(f"Failed to answer local trade callback: {exc}")

    try:
        if callback.message and callback.message.chat.id != settings.channel_id:
            await edit_callback_reply_markup_via_runtime(callback, user, reply_markup=None)
            await remove_trade_suggestion_record(offer_id, callback.message.chat.id, callback.message.message_id)
    except Exception as exc:
        logger.debug(f"Failed to clear private suggestion buttons: {exc}")

    try:
        await background_tasks()
    except Exception as exc:
        logger.debug(f"Failed to run channel trade background tasks: {exc}")


@router.callback_query(ChannelTradeCallback.filter())
async def handle_channel_trade(
    callback: types.CallbackQuery,
    callback_data: ChannelTradeCallback,
    user: Optional[User],
    bot: Bot,
    trade_contention_preconfirmed: bool = False,
    trade_contention_pre_gated: bool = False,
):
    await _handle_channel_trade(
        callback,
        callback_data,
        user,
        bot,
        trade_contention_preconfirmed=trade_contention_preconfirmed,
        trade_contention_pre_gated=trade_contention_pre_gated,
    )


@router.callback_query(ChannelTradePublicCallback.filter())
async def handle_channel_trade_public(
    callback: types.CallbackQuery,
    callback_data: ChannelTradePublicCallback,
    user: Optional[User],
    bot: Bot,
    trade_contention_preconfirmed: bool = False,
    trade_contention_pre_gated: bool = False,
):
    await _handle_channel_trade(
        callback,
        callback_data,
        user,
        bot,
        trade_contention_preconfirmed=trade_contention_preconfirmed,
        trade_contention_pre_gated=trade_contention_pre_gated,
    )


async def _handle_channel_trade(
    callback: types.CallbackQuery,
    callback_data,
    user: Optional[User],
    bot: Bot,
    *,
    trade_contention_preconfirmed: bool = False,
    trade_contention_pre_gated: bool = False,
):
    """کلیک روی دکمه پست کانال - دابل‌کلیک برای تایید"""
    if not user:
        await answer_callback_query_via_runtime(callback)
        return

    local_access = evaluate_bot_access_local_state(user)
    if not local_access.allowed:
        await answer_callback_query_via_runtime(
            callback,
            bot_access_denial_message(local_access.reason),
            show_alert=True,
        )
        return
    
    # ===== بررسی مسدودیت کاربر =====
    if user.trading_restricted_until and user.trading_restricted_until > datetime.utcnow():
        await answer_callback_query_via_runtime(
            callback,
            "⛔ حساب شما مسدود است",
            show_alert=True,
        )
        return
    
    # پارس callback_data
    offer_id = _callback_offer_id(callback_data)
    trade_amount = callback_data.amount
    
    # ===== بررسی محدودیت کاربر =====
    # باید قبل از قفل offer انجام شود
    allowed, error_msg = check_user_limits(user, 'trade', trade_amount or 1)
    if not allowed:
        await answer_callback_query_via_runtime(
            callback,
            f"⚠️ {error_msg}",
            show_alert=True,
        )
        return
    
    async with AsyncSessionLocal() as session:
        if getattr(user, "id", None) is not None and isinstance(user, User):
            bot_access = await evaluate_bot_access(session, user)
            if not bot_access.allowed:
                await answer_callback_query_via_runtime(
                    callback,
                    bot_access_denial_message(bot_access.reason),
                    show_alert=True,
                )
                return

        offer = await _load_callback_offer(session, callback_data, lock_for_update=False)

        if offer:
            # The authoritative trade command acquires the hot-offer advisory lock
            # before the row lock. Keep callback lookup lock-free to preserve that order.
            await session.refresh(offer, ["user", "commodity"])
            offer_user = getattr(offer, "user", None)
        
        if not offer:
            await answer_callback_query_via_runtime(
                callback,
                OFFER_UNAVAILABLE_CALLBACK_MESSAGE,
                show_alert=True,
            )
            return

        resolved_offer_id = getattr(offer, "id", None)
        if resolved_offer_id is not None:
            offer_id = resolved_offer_id
        
        if offer.status != OfferStatus.ACTIVE:
            await _queue_authoritative_channel_offer_refresh(
                session,
                offer,
                invalid_active_action=False,
            )
            await answer_callback_query_via_runtime(
                callback,
                OFFER_INACTIVE_CALLBACK_MESSAGE,
                show_alert=True,
            )
            return
        
        if offer.user_id == user.id:
            await answer_callback_query_via_runtime(callback)
            return
        
        # ===== بررسی بلاک =====
        is_blocked_check, blocker_id, _, _ = await is_trade_blocked_by_principals(
            session,
            offer.user_id,
            user.id,
        )
        if is_blocked_check:
            if blocker_id == user.id:
                # کاربر فعلی این لفظ‌دهنده را بلاک کرده
                await answer_callback_query_via_runtime(
                    callback,
                    "⚠️ شما این کاربر را مسدود کرده‌اید!",
                    show_alert=True,
                )
            else:
                # لفظ‌دهنده کاربر فعلی را بلاک کرده
                await answer_callback_query_via_runtime(
                    callback,
                    "❌ این لفظ در دسترس نیست.",
                    show_alert=True,
                )
            return
        # =======================
        
        # تعداد واقعی معامله
        actual_amount = trade_amount or coalesce_offer_remaining_quantity(
            offer.remaining_quantity,
            offer.quantity,
        )
        if is_remote_home(getattr(offer, "home_server", None)):
            is_confirmed = bool(trade_contention_preconfirmed) or await check_double_click(
                user.id,
                offer_id,
                actual_amount,
                timeout=PRIVATE_SUGGESTION_CONFIRM_TIMEOUT,
            )
            local_available_amounts = get_available_trade_amounts(
                quantity=offer.quantity,
                remaining_quantity=coalesce_offer_remaining_quantity(
                    offer.remaining_quantity,
                    offer.quantity,
                ),
                is_wholesale=offer.is_wholesale,
                lot_sizes=offer.lot_sizes,
            )

            if not is_confirmed:
                # The Redis confirmation marker is already authoritative for
                # the first tap.  Acknowledge it before best-effort private
                # markup/cleanup work so Telegram does not keep the user
                # waiting on bookkeeping that is not required for tap two.
                await answer_callback_query_via_runtime(
                    callback,
                    "برای تایید دوباره روی همان دکمه بزنید ☑️",
                    show_alert=False,
                )
                if callback.message and callback.message.chat.id != settings.channel_id:
                    try:
                        pending_keyboard = build_trade_amount_buttons(
                            offer.id,
                            local_available_amounts,
                            pending_amount=actual_amount,
                            offer_public_id=getattr(offer, "offer_public_id", None),
                        )
                        await edit_callback_reply_markup_via_runtime(callback, user, reply_markup=pending_keyboard)
                        await upsert_trade_suggestion_record(
                            offer_id=offer.id,
                            chat_id=callback.message.chat.id,
                            message_id=callback.message.message_id,
                            requested_amount=actual_amount,
                            preserve_requested_amount=True,
                        )
                        await schedule_trade_suggestion_cleanup(bot, offer.id, callback.message.chat.id, callback.message.message_id)
                        await schedule_trade_suggestion_pending_reset(bot, offer.id)
                    except Exception as exc:
                        logger.debug(f"Failed to set pending state for remote-home offer: {exc}")
                return

            idempotency_key = _channel_trade_idempotency_key(
                callback=callback,
                user=user,
                offer=offer,
                actual_amount=actual_amount,
            )
            offer_snapshot = _remote_trade_offer_snapshot(
                offer,
                counterparty_name=await resolve_customer_display_name_for_viewer(
                    session,
                    offer_user,
                    viewer_user_id=user.id,
                    fallback="نامشخص",
                ),
            )
            callback_chat_id = getattr(getattr(callback, "from_user", None), "id", None)
            forward_payload = {
                "offer_id": offer.id,
                "offer_public_id": getattr(offer, "offer_public_id", None),
                "quantity": actual_amount,
                "responder_user_id": user.id,
                "edge_received_at": utc_now().isoformat(),
                "source_surface": OfferRequestSourceSurface.TELEGRAM_BOT.value,
                "source_server": current_server(),
                "idempotency_key": idempotency_key,
            }
            if trade_contention_pre_gated:
                forward_payload["request_pre_gated"] = True
            offer_home_server = offer.home_server
            remote_offer_id = offer.id
            try:
                await session.rollback()
            except Exception as exc:
                logger.debug(f"Failed to rollback local mirror transaction before remote-home trade forward: {exc}")
            configured_forward_timeout = getattr(
                settings,
                "trade_forward_timeout_seconds",
                BOT_REMOTE_HOME_FORWARD_TIMEOUT_SECONDS,
            )
            status_code, body = await forward_trade_to_home_server(
                offer_home_server,
                forward_payload,
                timeout_seconds=min(configured_forward_timeout, BOT_REMOTE_HOME_FORWARD_TIMEOUT_SECONDS),
            )

            if status_code == 409 and isinstance(body, dict) and body.get("error_code") == "TRADE_LOT_UNAVAILABLE":
                body = rebind_lot_unavailable_suggestion_payload(
                    body,
                    source_offer_id=remote_offer_id,
                    source_offer_public_id=getattr(offer, "offer_public_id", None),
                )
                target_chat_id = user.telegram_id or callback.from_user.id
                await send_or_update_trade_suggestion_message(
                    callback=callback,
                    bot=bot,
                    target_chat_id=target_chat_id,
                    payload=body,
                    user=user,
                )
                await answer_callback_query_via_runtime(
                    callback,
                    "پیشنهاد جدید برای شما ارسال شد.",
                    show_alert=False,
                )
                return

            body_dict = body if isinstance(body, dict) else {}
            workflow = body_dict.get("workflow")

            # Ambiguous timeout: retain pending marker (M18) and reconcile later.
            if status_code == 504:
                try:
                    await session.rollback()
                except Exception as exc:
                    logger.debug(f"Failed to rollback before remote-home completion recovery: {exc}")
                await mark_trade_forward_pending(
                    idempotency_key=idempotency_key,
                    home_server=offer_home_server,
                    payload=forward_payload,
                )
                asyncio.create_task(reconcile_trade_forward_pending(idempotency_key))
                _schedule_remote_trade_success_recovery(
                    bot=bot,
                    user=user,
                    offer_snapshot=offer_snapshot,
                    amount=actual_amount,
                    idempotency_key=idempotency_key,
                    fallback_chat_id=callback_chat_id,
                )
                await answer_callback_query_via_runtime(
                    callback,
                    AMBIGUOUS_FORWARD_PENDING_MESSAGE,
                    show_alert=False,
                )
                return

            # Overtime / forward-pending accepted without a completed trade.
            if status_code == 202 and workflow in {"overtime", "forward_pending"}:
                if workflow == "forward_pending":
                    await mark_trade_forward_pending(
                        idempotency_key=idempotency_key,
                        home_server=offer_home_server,
                        payload=forward_payload,
                    )
                    asyncio.create_task(reconcile_trade_forward_pending(idempotency_key))
                    await answer_callback_query_via_runtime(
                        callback,
                        AMBIGUOUS_FORWARD_PENDING_MESSAGE,
                        show_alert=False,
                    )
                    return
                async with AsyncSessionLocal() as overtime_session:
                    await _acknowledge_overtime_request(
                        callback=callback,
                        bot=bot,
                        session=overtime_session,
                        user=user,
                        body=body_dict,
                    )
                    await overtime_session.commit()
                return

            if 200 <= status_code < 300:
                # The home server has already committed the trade.  Report
                # that authoritative outcome before non-critical local button
                # cleanup and notification enrichment.
                try:
                    await answer_callback_query_via_runtime(
                        callback,
                        "معامله ثبت شد ✅",
                        show_alert=False,
                    )
                except Exception as exc:
                    logger.debug(f"Failed to answer remote-home trade callback: {exc}")
                try:
                    if callback.message and callback.message.chat.id != settings.channel_id:
                        await edit_callback_reply_markup_via_runtime(callback, user, reply_markup=None)
                        await remove_trade_suggestion_record(remote_offer_id, callback.message.chat.id, callback.message.message_id)
                except Exception as exc:
                    logger.debug(f"Failed to clear remote-home suggestion buttons: {exc}")
                await _notify_remote_trade_success(
                    bot,
                    user,
                    offer_snapshot,
                    actual_amount,
                    body,
                    fallback_chat_id=callback_chat_id,
                    idempotency_key=idempotency_key,
                )
                return

            # Definite pre-send / peer-down failure (M19).
            if status_code == 503:
                from core.offer_overtime_bot_copy import M19_REQUEST_SEND_FAILED_MESSAGE

                await answer_callback_query_via_runtime(
                    callback,
                    M19_REQUEST_SEND_FAILED_MESSAGE,
                    show_alert=True,
                )
                return

            detail = body_dict.get("detail")
            await answer_callback_query_via_runtime(
                callback,
                _presented_trade_error(detail),
                show_alert=True,
            )
            return

        
        remaining = coalesce_offer_remaining_quantity(
            offer.remaining_quantity,
            offer.quantity,
        )
        is_valid_amount, amount_error, actual_amount, available_amounts = validate_offer_trade_amount(
            quantity=offer.quantity,
            remaining_quantity=remaining,
            is_wholesale=offer.is_wholesale,
            lot_sizes=offer.lot_sizes,
            requested_amount=actual_amount,
        )
        if not is_valid_amount:
            await _queue_authoritative_channel_offer_refresh(
                session,
                offer,
                invalid_active_action=True,
            )
            if not offer.is_wholesale and available_amounts and amount_error == "این لات دیگر موجود نیست.":
                suggestion_payload = build_lot_unavailable_suggestion_payload(
                    offer_id=offer.id,
                    offer_public_id=getattr(offer, "offer_public_id", None),
                    requested_amount=actual_amount,
                    offer_type=offer.offer_type,
                    settlement_type=getattr(offer, "settlement_type", None),
                    commodity_name=offer.commodity.name if offer.commodity else None,
                    price=offer.price,
                    remaining_quantity=remaining,
                    available_amounts=available_amounts,
                )
                target_chat_id = user.telegram_id or callback.from_user.id
                await send_or_update_trade_suggestion_message(
                    callback=callback,
                    bot=bot,
                    target_chat_id=target_chat_id,
                    payload=suggestion_payload,
                    user=user,
                )
                await answer_callback_query_via_runtime(
                    callback,
                    "پیشنهاد جدید برای شما ارسال شد.",
                    show_alert=False,
                )
            else:
                await answer_callback_query_via_runtime(
                    callback,
                    f"❌ {amount_error}",
                    show_alert=True,
                )
            return
        
        # بررسی دابل‌کلیک با Redis (0.5 ثانیه)
        is_confirmed = bool(trade_contention_preconfirmed) or await check_double_click(
            user.id,
            offer_id,
            actual_amount,
            timeout=PRIVATE_SUGGESTION_CONFIRM_TIMEOUT,
        )
        
        if is_confirmed:
            await _execute_confirmed_channel_trade_via_shared_command(
                callback=callback,
                callback_data=callback_data,
                user=user,
                bot=bot,
                session=session,
                offer=offer,
                actual_amount=actual_amount,
                request_pre_gated=bool(trade_contention_pre_gated),
            )
            return
        else:
            # کلیک اول - Redis ثبت کرده، راهنمایی به کاربر
            await answer_callback_query_via_runtime(
                callback,
                "برای تایید دوباره روی همان دکمه بزنید ☑️",
                show_alert=False,
            )
            if callback.message and callback.message.chat.id != settings.channel_id:
                try:
                    pending_keyboard = build_trade_amount_buttons(
                        offer.id,
                        available_amounts,
                        pending_amount=actual_amount,
                        offer_public_id=getattr(offer, "offer_public_id", None),
                    )
                    await edit_callback_reply_markup_via_runtime(callback, user, reply_markup=pending_keyboard)
                    await upsert_trade_suggestion_record(
                        offer_id=offer.id,
                        chat_id=callback.message.chat.id,
                        message_id=callback.message.message_id,
                        requested_amount=actual_amount,
                        preserve_requested_amount=True,
                    )
                    await schedule_trade_suggestion_cleanup(bot, offer.id, callback.message.chat.id, callback.message.message_id)
                    await schedule_trade_suggestion_pending_reset(bot, offer.id)
                except Exception as exc:
                    logger.debug(f"Failed to set pending confirmation state for suggestion message: {exc}")
