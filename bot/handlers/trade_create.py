import logging
from collections.abc import Mapping
from aiogram import Router, F, types, Bot
from aiogram.filters import StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.types import InlineKeyboardMarkup, InlineKeyboardButton
from aiogram.exceptions import TelegramBadRequest
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import selectinload
from sqlalchemy.orm.exc import StaleDataError
from typing import Optional
from types import SimpleNamespace
from datetime import datetime, timedelta, timezone
from uuid import uuid4

from models.user import User
from models.offer import Offer, OfferType, OfferStatus
from models.commodity import Commodity
from bot.states import Trade
from core.config import settings
from core.enums import SettlementType, UserRole
from core.db import AsyncSessionLocal
from core.offer_source import OfferSourceSurface
from core.offer_settlement import settlement_type_to_market_term, trade_settlement_label
from core.pack_commodities import (
    PACK_OFFER_SHAPE_ERROR,
    PACK_QUANTITY,
    is_pack_commodity_name,
    validate_pack_offer_shape,
)
from core.services.offer_creation_service import (
    OfferCreationAdmissionError,
    OfferCreationCommand,
    OfferCreationCustomerLimitExceededError,
    OfferCreationLimitExceededError,
    OfferCreationQuotaPolicy,
    OfferCreationQuotaUnavailableError,
    create_authoritative_offer_with_outcome,
)
from core.services.market_transition_service import (
    MarketOfferAdmissionError,
    acquire_market_offer_admission_fence,
)
from core.services.bot_access_policy import bot_access_denial_message, evaluate_bot_access, evaluate_bot_access_local_state
from core.server_routing import SERVER_FOREIGN, current_server
from core.services.offer_republish_service import (
    OfferNotRepeatableError,
    ensure_republish_payload_matches_source,
    lock_repeatable_offer,
)
from core.services.offer_model_price_guard import evaluate_offer_model_price_guard
from core.telegram_trade_callbacks import build_channel_trade_callback_data
from core.services.offer_expiry_service import (
    OfferExpiryCommand,
    OfferExpiryReason,
    OfferExpirySourceSurface,
    expire_offer_authoritatively,
)
from core.services.offer_cancel_all_service import (
    cancel_all_active_offers_authoritatively,
    format_offer_cancel_all_bot_message,
)
from core.services.trade_service import (
    validate_lot_sizes,
    normalize_offer_price_input,
    get_available_trade_amounts,
)
from core.services.telegram_offer_channel_service import apply_offer_channel_state
from core.services.telegram_offer_publication_service import (
    get_or_create_telegram_publication_state,
    initial_telegram_publication_publisher_identity,
    publish_offer_to_telegram_channel_once,
)
from core.services.telegram_callback_queue_service import (
    enqueue_telegram_callback_answer,
)
from core.telegram_delivery_runtime_policy import (
    TelegramDeliveryRuntimeMode,
    configured_telegram_delivery_runtime,
)
from core.utils import to_jalali_str, check_user_limits, utc_now
from bot.handlers.trade_utils import (
    get_trade_type_keyboard,
    get_settlement_type_keyboard,
    get_lot_type_keyboard,
    get_commodities_keyboard,
    get_quantity_keyboard,
    get_wizard_review_keyboard,
    get_wizard_edit_keyboard,
)
from bot.callbacks import (
    TradeTypeCallback,
    TradeSettlementCallback,
    CommodityCallback,
    PageCallback,
    QuantityCallback,
    LotTypeCallback,
    TradeActionCallback,
    AcceptLotsCallback,
    SkipNotesCallback,
    TextOfferActionCallback,
    TextOfferInferenceCandidateCallback,
    TradeWizardActionCallback,
    TradeWizardEditCallback,
)
from bot.repeat_offer import (
    BOT_REPEAT_OFFER_BUTTON_PREFIX,
    build_persistent_navigation_keyboard,
    enqueue_repeat_offer_response_if_queue_owner,
    resolve_bot_repeat_offer_button_candidate,
)
from bot.telegram_callback_answer import answer_callback_query_via_runtime
from bot.telegram_interaction_message import (
    answer_callback_message_via_runtime,
    answer_incoming_message_via_runtime,
    edit_callback_message_via_runtime,
    edit_delivery_receipt_via_runtime,
    edit_explicit_private_message_via_runtime,
    edit_known_message_via_runtime,
)
from core.services.telegram_notification_outbox_service import (
    TELEGRAM_OFFER_REPEAT_MENU_REFRESH_TEXT,
    TELEGRAM_OFFER_REPEAT_RESPONSE_KIND_MENU_REFRESH,
    TELEGRAM_OFFER_REPEAT_RESPONSE_KIND_STALE_BUTTON,
    TELEGRAM_OFFER_REPEAT_STALE_BUTTON_TEXT,
    TelegramNotificationRecipient,
    enqueue_telegram_action_notification_once,
    enqueue_offer_success_preview_notification_once,
)
from core.telegram_delivery_queue_contract import TelegramDeliveryAction
from core.telegram_delivery_offer_success_contract import build_offer_success_text
from core.market_intelligence.coin_inference_shadow import observe_coin_inference_shadow
from core.market_intelligence.coin_inference_selection import (
    CoinInferenceSelectionRejected,
    revalidate_coin_inference_selection,
)
from core.market_intelligence.product_snapshot_reader import (
    configured_product_snapshot_authority_path,
    product_snapshot_reader_from_settings,
)
from core.market_intelligence.coin_inference_outcome import (
    CoinInferenceAcceptedSelection,
    append_coin_inference_accepted_selection,
)
from core.market_intelligence.coin_inference import (
    COIN_INFERENCE_CANDIDATE_SCOPE_LOW_DATE_ONLY,
    COIN_INFERENCE_CANDIDATE_SCOPE_PACK_ONLY,
)


logger = logging.getLogger(__name__)

router = Router()


def _configured_product_snapshot_reader():
    return product_snapshot_reader_from_settings(
        settings,
        maximum_age_seconds=getattr(
            settings, "product_estimator_snapshot_max_age_seconds", 120
        ),
    )


def _assert_legacy_repeat_offer_delivery_owner() -> None:
    if (
        configured_telegram_delivery_runtime().mode
        != TelegramDeliveryRuntimeMode.LEGACY
    ):
        raise RuntimeError("repeat_offer_direct_delivery_requires_legacy_owner")


BOT_MARKET_CLOSED_MESSAGE = (
    "بعلت بسته بودن بازار درخواست شما ثبت نشد\n"
    "لطفا در زمان فعال بودن بازار اقدام به ثبت درخواست کنید."
)
INVISIBLE_CHANNEL_PADDING = "\u2800" * 35
STALE_TRADE_BUILDER_GUIDANCE = (
    "این مرحله با دکمه‌های پیام قبلی ادامه پیدا می‌کند. "
    "برای شروع مجدد، دکمه «📈 معامله» را بزنید یا لفظ کامل ارسال کنید."
)
STALE_TRADE_CREATION_CALLBACK_TEXT = (
    "این دکمه دیگر فعال نیست. ثبت آفر را دوباره شروع کنید."
)
UNRECOGNIZED_TEXT_OFFER_MESSAGE = (
    "❌ متن لفظ قابل تشخیص نیست. لطفاً نوع معامله، نام کالا، تعداد و قیمت "
    "را در یک پیام بفرستید.\n\n"
    "نمونه: `خ امام ۵تا ۱۰۰۰۰۰`"
)


def _build_channel_offer_text(
    *,
    trade_type: object,
    commodity_name: object,
    quantity: object,
    price: object,
    settlement_type: object = None,
    notes: object = None,
) -> str:
    from core.offer_settlement import build_offer_summary_text

    message = build_offer_summary_text(
        offer_type=trade_type,
        settlement_type=settlement_type,
        commodity_name=commodity_name,
        quantity=quantity,
        price=price,
    )
    normalized_notes = str(notes or "").strip()
    if normalized_notes:
        message += f"\nتوضیحات: {normalized_notes}"
    return f"{message}\n{INVISIBLE_CHANNEL_PADDING}"


async def _text_offer_shadow_inference_summary(result: object) -> str | None:
    """Build an observation-only inference note for an omitted commodity name.

    This runs only behind the off-by-default preview flag.  It never changes
    the parser output, FSM data, or eventual offer command; an unavailable
    model simply produces an explicit shadow abstention in the preview.
    """

    if not getattr(settings, "coin_intelligence_inference_preview_enabled", False):
        return None
    if getattr(result, "commodity_resolution", None) != "OMITTED":
        return None
    snapshot_path = configured_product_snapshot_authority_path(settings)
    if not snapshot_path:
        return (
            "🔬 تشخیص آزمایشی کالا: Snapshot محلی آماده نیست؛ "
            "کالای آفر بدون تغییر می‌ماند."
        )

    settlement_value = getattr(result, "settlement_type", SettlementType.CASH.value)
    normalized_settlement = getattr(settlement_value, "value", settlement_value)
    settlement_term = settlement_type_to_market_term(normalized_settlement)
    try:
        async with AsyncSessionLocal() as session:
            observation = await observe_coin_inference_shadow(
                session,
                snapshot_path=snapshot_path,
                submitted_project_price=int(getattr(result, "price")),
                settlement_term=settlement_term,
                source_surface="TELEGRAM_BOT",
                snapshot_reader=_configured_product_snapshot_reader(),
            )
            await session.commit()
    except Exception as exc:
        logger.warning(
            "Coin inference shadow is unavailable for bot text preview",
            extra={
                "event": "coin_inference_bot_shadow.unavailable",
                "error_class": type(exc).__name__,
            },
        )
        return (
            "🔬 تشخیص آزمایشی کالا: فعلاً نتیجهٔ قابل اتکا ندارد؛ "
            "کالای آفر بدون تغییر می‌ماند."
        )

    decision = observation.decision
    candidate_names = "، ".join(item.commodity_name for item in decision.candidates)
    current_commodity_name = str(getattr(result, "commodity_name", None) or "نامشخص")
    if decision.status == "AUTO_SELECT" and decision.candidates:
        return (
            f"🔬 تشخیص آزمایشی کالا: مدل قیمت را نزدیک به «{decision.candidates[0].commodity_name}» "
            f"می‌بیند؛ کالای آفر همچنان «{current_commodity_name}» است و ثبت آفر تغییری نمی‌کند."
        )
    if decision.status == "CONFIRM":
        return (
            "🔬 تشخیص آزمایشی کالا: مدل بین چند کالا به نتیجهٔ یکتا نرسیده است "
            f"({candidate_names or 'بدون گزینه'})؛ هیچ کالایی خودکار انتخاب نمی‌شود."
        )
    return (
        "🔬 تشخیص آزمایشی کالا: مدل برای این قیمت نتیجهٔ قابل اتکا ندارد؛ "
        "کالای آفر بدون تغییر می‌ماند."
    )


async def _text_offer_selection_observation(result: object):
    """Return an audited local decision for a missing bot commodity name.

    The feature is separately opt-in.  It does not alter any offer until the
    user confirms an auto-choice or picks an explicit same-family candidate.
    """

    if not getattr(settings, "coin_intelligence_inference_selection_enabled", False):
        return None
    snapshot_path = configured_product_snapshot_authority_path(settings)
    if not snapshot_path:
        return None
    settlement_value = getattr(result, "settlement_type", SettlementType.CASH.value)
    normalized_settlement = getattr(settlement_value, "value", settlement_value)
    settlement_term = settlement_type_to_market_term(normalized_settlement)
    candidate_scope = (
        COIN_INFERENCE_CANDIDATE_SCOPE_PACK_ONLY
        if bool(getattr(result, "pack_hint", False))
        else COIN_INFERENCE_CANDIDATE_SCOPE_LOW_DATE_ONLY
        if bool(getattr(result, "low_date_hint", False))
        else "ALL"
    )
    try:
        async with AsyncSessionLocal() as session:
            observation = await observe_coin_inference_shadow(
                session,
                snapshot_path=snapshot_path,
                submitted_project_price=int(getattr(result, "price")),
                settlement_term=settlement_term,
                source_surface="TELEGRAM_BOT",
                candidate_scope=candidate_scope,
                force_confirmation=not bool(
                    getattr(settings, "coin_intelligence_inference_auto_selection_enabled", False)
                ),
                snapshot_reader=_configured_product_snapshot_reader(),
            )
            await session.commit()
        return observation
    except Exception as exc:
        logger.warning(
            "Coin inference selection is unavailable for bot text offer",
            extra={
                "event": "coin_inference_bot_selection.unavailable",
                "error_class": type(exc).__name__,
            },
        )
        return None


async def _canonical_commodity_name_from_session(session, commodity_id: object, fallback: object = None) -> str:
    try:
        normalized_commodity_id = int(commodity_id)
    except (TypeError, ValueError):
        return str(fallback or "نامشخص").strip() or "نامشخص"
    try:
        commodity = await session.get(Commodity, normalized_commodity_id)
    except Exception as exc:
        logger.debug("canonical_commodity_lookup_failed: %s", exc)
        commodity = None
    canonical_name = getattr(commodity, "name", None)
    return str(canonical_name or fallback or "نامشخص").strip() or "نامشخص"


async def _expire_offer_after_publication_failure(session, offer: Offer, user_id: int) -> None:
    if (
        getattr(offer, "republished_from_offer_public_id", None)
        and str(getattr(offer, "home_server", "") or "").strip().lower() == SERVER_FOREIGN
    ):
        # A failed Telegram publication must not consume the bot-side repeat slot.
        offer.republished_from_offer_public_id = None
    await expire_offer_authoritatively(
        session,
        offer,
        OfferExpiryCommand(
            reason=OfferExpiryReason.TELEGRAM_SEND_FAILED,
            source_surface=OfferExpirySourceSurface.TELEGRAM_BOT,
            source_server=current_server(),
            expired_by_user_id=user_id,
            expired_by_actor_user_id=user_id,
        ),
        require_authority=False,
    )


async def _bot_market_is_open() -> bool:
    from core.services.market_transition_service import evaluate_current_market_schedule

    async with AsyncSessionLocal() as session:
        evaluation = await evaluate_current_market_schedule(session)
    return bool(getattr(evaluation, "is_open", False))


async def _bot_trade_access_denial_reason(user: User | object | None) -> str | None:
    decision = evaluate_bot_access_local_state(user)
    if not decision.allowed:
        return decision.reason
    if getattr(user, "id", None) is None or not isinstance(user, User):
        return None
    async with AsyncSessionLocal() as session:
        decision = await evaluate_bot_access(session, user)
    return None if decision.allowed else decision.reason


def _get_price_warning_keyboard(confirm_callback_data: str, cancel_callback_data: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(text="⚠️ با وجود هشدار منتشر کن", callback_data=confirm_callback_data),
                InlineKeyboardButton(text="❌ انصراف", callback_data=cancel_callback_data),
            ]
        ]
    )


def _trade_type_label(value: object) -> str:
    return "خرید" if str(getattr(value, "value", value) or "buy") == "buy" else "فروش"


def _settlement_type_label(value: object) -> str:
    return trade_settlement_label(value)


def _wizard_navigation_keyboard(*, back_action: str, return_to_review: bool) -> InlineKeyboardMarkup:
    if return_to_review:
        back_button = InlineKeyboardButton(
            text="🔙 بازگشت به خلاصه",
            callback_data=TradeWizardActionCallback(action="review").pack(),
        )
    else:
        back_button = InlineKeyboardButton(
            text="🔙 بازگشت",
            callback_data=TradeActionCallback(action=back_action).pack(),
        )
    return InlineKeyboardMarkup(inline_keyboard=[
        [back_button],
        [InlineKeyboardButton(text="❌ انصراف", callback_data=TradeActionCallback(action="cancel").pack())],
    ])


async def _show_price_prompt(
    message: types.Message,
    state: FSMContext,
    *,
    edit: bool,
    user: Optional[User] = None,
) -> None:
    data = await state.get_data()
    return_to_review = bool(data.get("wizard_return_to_review"))
    markup = _wizard_navigation_keyboard(
        back_action=(
            "back_to_commodity"
            if is_pack_commodity_name(data.get("commodity_name"))
            else "back_to_lot_type"
        ),
        return_to_review=return_to_review,
    )
    text = "💰 قیمت را وارد کنید؛ کامل بنویسید یا سه صفر آخر را حذف کنید (مثال: 197 یعنی 197000):"
    if edit:
        await edit_known_message_via_runtime(
            message,
            user,
            text,
            action=TelegramDeliveryAction.OFFER_VALIDATION_RESPONSE,
            reply_markup=markup,
        )
    else:
        await answer_incoming_message_via_runtime(
            message,
            user,
            text,
            source_key="offer-price-prompt",
            action=TelegramDeliveryAction.OFFER_VALIDATION_RESPONSE,
            reply_markup=markup,
            temporary_context_keyboard=True,
        )
    await state.set_state(Trade.awaiting_price)


async def _show_lot_sizes_prompt(
    message: types.Message,
    state: FSMContext,
    *,
    edit: bool,
    user: Optional[User] = None,
) -> None:
    data = await state.get_data()
    if is_pack_commodity_name(data.get("commodity_name")):
        await state.update_data(
            quantity=PACK_QUANTITY,
            is_wholesale=True,
            lot_sizes=None,
        )
        # A stale callback must not expose the lot editor for an indivisible
        # pack. Return to the nearest valid step instead.
        if data.get("wizard_return_to_review"):
            await _show_wizard_review(message_or_callback, state, edit=edit, user=user)
        else:
            await _show_price_prompt(message_or_callback, state, edit=edit, user=user)
        return
    quantity = int(data.get("quantity") or 0)
    return_to_review = bool(data.get("wizard_return_to_review"))
    markup = _wizard_navigation_keyboard(
        back_action="back_to_lot_type",
        return_to_review=return_to_review,
    )
    text = (
        "🔢 ترکیب بخش‌ها را با فاصله وارد کنید:\n"
        "(مثال: 10 15 25)\n\n"
        f"⚠️ جمع باید برابر {quantity} باشد\n"
        "⚠️ حداقل و حداکثر هر بخش مطابق تنظیمات بازار است"
    )
    if edit:
        await edit_known_message_via_runtime(
            message,
            user,
            text,
            action=TelegramDeliveryAction.OFFER_VALIDATION_RESPONSE,
            reply_markup=markup,
        )
    else:
        await answer_incoming_message_via_runtime(
            message,
            user,
            text,
            source_key="offer-lot-sizes-prompt",
            action=TelegramDeliveryAction.OFFER_VALIDATION_RESPONSE,
            reply_markup=markup,
            temporary_context_keyboard=True,
        )
    await state.set_state(Trade.awaiting_lot_sizes)


async def _show_notes_prompt(
    message: types.Message,
    state: FSMContext,
    *,
    edit: bool,
    user: Optional[User] = None,
) -> None:
    data = await state.get_data()
    return_to_review = bool(data.get("wizard_return_to_review"))
    if return_to_review:
        back_button = InlineKeyboardButton(
            text="🔙 بازگشت به خلاصه",
            callback_data=TradeWizardActionCallback(action="review").pack(),
        )
    else:
        back_button = InlineKeyboardButton(
            text="🔙 بازگشت",
            callback_data=TradeActionCallback(action="back_to_price").pack(),
        )
    markup = InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text="⏭️ بدون توضیحات", callback_data=SkipNotesCallback(target="notes").pack())],
        [back_button],
        [InlineKeyboardButton(text="❌ انصراف", callback_data=TradeActionCallback(action="cancel").pack())],
    ])
    text = (
        "📝 توضیحات یا شرایط (اختیاری)\n\n"
        "اگر توضیحی ندارید، «بدون توضیحات» را بزنید.\n"
        "حداکثر 200 کاراکتر"
    )
    if edit:
        await edit_known_message_via_runtime(
            message,
            user,
            text,
            action=TelegramDeliveryAction.OFFER_VALIDATION_RESPONSE,
            reply_markup=markup,
        )
    else:
        await answer_incoming_message_via_runtime(
            message,
            user,
            text,
            source_key="offer-notes-prompt",
            action=TelegramDeliveryAction.OFFER_VALIDATION_RESPONSE,
            reply_markup=markup,
            temporary_context_keyboard=True,
        )
    await state.set_state(Trade.awaiting_notes)


async def _show_wizard_review(
    message: types.Message,
    state: FSMContext,
    *,
    edit: bool,
    user: Optional[User] = None,
) -> None:
    from core.offer_settlement import build_offer_draft_text

    data = await state.get_data()
    if is_pack_commodity_name(data.get("commodity_name")):
        await state.update_data(
            quantity=PACK_QUANTITY,
            is_wholesale=True,
            lot_sizes=None,
        )
        data = {**data, "quantity": PACK_QUANTITY, "is_wholesale": True, "lot_sizes": None}
    draft_text = build_offer_draft_text(
        offer_type=data.get("trade_type"),
        settlement_type=data.get("settlement_type"),
        commodity_name=data.get("commodity_name"),
        quantity=data.get("quantity"),
        price=data.get("price"),
        is_wholesale=bool(data.get("is_wholesale", True)),
        lot_sizes=data.get("lot_sizes"),
        notes=data.get("notes"),
    )
    await state.update_data(
        generated_offer_text=draft_text,
        wizard_return_to_review=False,
        wizard_edit_field=None,
    )
    review_text = f"متن استاندارد آفر شما:\n\n{draft_text}\n\nاطلاعات را بررسی کنید."
    if edit:
        await edit_known_message_via_runtime(
            message,
            user,
            review_text,
            action=TelegramDeliveryAction.OFFER_VALIDATION_RESPONSE,
            reply_markup=get_wizard_review_keyboard(),
        )
    else:
        await answer_incoming_message_via_runtime(
            message,
            user,
            review_text,
            source_key="offer-review-prompt",
            action=TelegramDeliveryAction.OFFER_VALIDATION_RESPONSE,
            reply_markup=get_wizard_review_keyboard(),
            temporary_context_keyboard=True,
        )
    await state.set_state(Trade.awaiting_wizard_review)


def _wizard_data_is_complete(data: dict) -> bool:
    required_fields = ("trade_type", "settlement_type", "commodity_id", "commodity_name", "quantity", "price")
    if any(data.get(field) in (None, "") for field in required_fields):
        return False
    if data.get("is_wholesale") is None:
        return False
    if data.get("is_wholesale") is False and not data.get("lot_sizes"):
        return False
    pack_valid, _pack_error = validate_pack_offer_shape(
        commodity_name=data.get("commodity_name"),
        quantity=data.get("quantity"),
        is_wholesale=data.get("is_wholesale"),
        lot_sizes=data.get("lot_sizes"),
    )
    if not pack_valid:
        return False
    return True


@router.message(F.text == "📈 معامله")
async def handle_trade_button(message: types.Message, state: FSMContext, user: Optional[User]):
    """شروع سازنده دکمه‌ای متن آفر بدون ساخت مستقیم آفر."""
    if not user:
        return

    denial_reason = await _bot_trade_access_denial_reason(user)
    if denial_reason:
        await answer_incoming_message_via_runtime(
            message,
            user,
            bot_access_denial_message(denial_reason),
            source_key="offer-start-access-denied",
            action=TelegramDeliveryAction.OFFER_VALIDATION_RESPONSE,
        )
        return

    if user.trading_restricted_until:
        now = datetime.utcnow()
        if user.trading_restricted_until > now:
            remaining = user.trading_restricted_until - now
            total_seconds = int(remaining.total_seconds())
            days = total_seconds // 86400
            hours = (total_seconds % 86400) // 3600
            minutes = (total_seconds % 3600) // 60
            countdown = f"{days:02d}:{hours:02d}:{minutes:02d}"
            expiry_jalali = to_jalali_str(user.trading_restricted_until, "%Y/%m/%d - %H:%M")
            await answer_incoming_message_via_runtime(
                message,
                user,
                f"⛔️ **حساب شما مسدود است**\n\n"
                f"📅 تاریخ رفع مسدودیت: {expiry_jalali}\n"
                f"⏳ زمان باقی‌مانده: {countdown}\n\n"
                f"تا رفع مسدودیت امکان انتشار لفظ در کانال را ندارید.",
                source_key="offer-start-restricted",
                action=TelegramDeliveryAction.OFFER_VALIDATION_RESPONSE,
                parse_mode="Markdown",
            )
            return

    if not await _bot_market_is_open():
        await answer_incoming_message_via_runtime(
            message,
            user,
            BOT_MARKET_CLOSED_MESSAGE,
            source_key="offer-start-market-closed",
            action=TelegramDeliveryAction.OFFER_VALIDATION_RESPONSE,
        )
        return

    await state.clear()
    await state.update_data(wizard_return_to_review=False)
    await answer_incoming_message_via_runtime(
        message,
        user,
        "📈 ثبت آفر\n\nنوع معامله را انتخاب کنید:",
        source_key="offer-wizard-start",
        action=TelegramDeliveryAction.OFFER_VALIDATION_RESPONSE,
        reply_markup=get_trade_type_keyboard(),
        temporary_context_keyboard=True,
    )
    await state.set_state(Trade.awaiting_trade_type)


@router.callback_query(Trade.awaiting_trade_type, TradeTypeCallback.filter())
async def handle_trade_type_selection(
    callback: types.CallbackQuery,
    state: FSMContext,
    user: Optional[User],
    callback_data: TradeTypeCallback,
):
    if not user:
        return

    trade_type = callback_data.type
    if trade_type not in {"buy", "sell"}:
        await answer_callback_query_via_runtime(callback, "انتخاب نامعتبر است.", show_alert=True)
        return
    data = await state.get_data()
    return_to_review = bool(data.get("wizard_return_to_review"))
    trade_type_fa = "🟢 خرید" if trade_type == "buy" else "🔴 فروش"
    await state.update_data(trade_type=trade_type, trade_type_fa=trade_type_fa)
    if return_to_review:
        await _show_wizard_review(callback.message, state, edit=True, user=user)
        await answer_callback_query_via_runtime(callback)
        return

    await answer_callback_query_via_runtime(callback)
    await edit_callback_message_via_runtime(callback, user,
        f"📈 **ثبت لفظ جدید**\n\n"
        f"نوع معامله: {trade_type_fa}\n\n"
        "نوع تسویه را انتخاب کنید:",
        parse_mode="Markdown",
        reply_markup=get_settlement_type_keyboard(),
    )
    await state.set_state(Trade.awaiting_settlement_type)


@router.callback_query(Trade.awaiting_settlement_type, TradeSettlementCallback.filter())
async def handle_settlement_type_selection(
    callback: types.CallbackQuery,
    state: FSMContext,
    user: Optional[User],
    callback_data: TradeSettlementCallback,
):
    if not user:
        await answer_callback_query_via_runtime(callback)
        return

    settlement_type = callback_data.type
    if settlement_type not in {SettlementType.CASH.value, SettlementType.TOMORROW.value, SettlementType.DAY_AFTER_TOMORROW.value}:
        await answer_callback_query_via_runtime(callback, "انتخاب نامعتبر است.", show_alert=True)
        return

    data = await state.get_data()
    return_to_review = bool(data.get("wizard_return_to_review"))
    await state.update_data(settlement_type=settlement_type)
    if return_to_review:
        await _show_wizard_review(callback.message, state, edit=True, user=user)
        await answer_callback_query_via_runtime(callback)
        return

    trade_type = str(data.get("trade_type") or "buy")
    await answer_callback_query_via_runtime(callback)
    keyboard = await get_commodities_keyboard(trade_type)
    await edit_callback_message_via_runtime(callback, user,
        "📈 **ثبت لفظ جدید**\n\n"
        f"نوع معامله: {_trade_type_label(trade_type)}\n"
        f"تسویه: {_settlement_type_label(settlement_type)}\n\n"
        "کالای مورد نظر را انتخاب کنید:",
        parse_mode="Markdown",
        reply_markup=keyboard,
    )
    await state.set_state(Trade.awaiting_commodity)


@router.callback_query(Trade.awaiting_commodity, PageCallback.filter())
async def handle_commodity_page(
    callback: types.CallbackQuery,
    state: FSMContext,
    user: Optional[User],
    callback_data: PageCallback,
):
    if not user:
        return

    data = await state.get_data()
    trade_type = str(data.get("trade_type") or "")
    if callback_data.trade_type != trade_type:
        await answer_callback_query_via_runtime(callback, "این صفحه منقضی شده است.", show_alert=True)
        return
    trade_type_fa = "🟢 خرید" if trade_type == "buy" else "🔴 فروش"
    keyboard = await get_commodities_keyboard(
        trade_type,
        page=callback_data.page,
        return_to_review=bool(data.get("wizard_return_to_review")),
    )
    await edit_callback_message_via_runtime(callback, user,
        f"📈 **ثبت لفظ جدید**\n\n"
        f"نوع معامله: {trade_type_fa}\n\n"
        f"کالای مورد نظر را انتخاب کنید:",
        parse_mode="Markdown",
        reply_markup=keyboard,
    )
    await answer_callback_query_via_runtime(callback)


@router.callback_query(Trade.awaiting_commodity, CommodityCallback.filter())
async def handle_commodity_selection(
    callback: types.CallbackQuery,
    state: FSMContext,
    user: Optional[User],
    callback_data: CommodityCallback,
):
    if not user:
        return

    async with AsyncSessionLocal() as session:
        result = await session.execute(select(Commodity).where(Commodity.id == callback_data.id))
        commodity = result.scalar_one_or_none()

    if not commodity:
        await answer_callback_query_via_runtime(callback, "❌ کالا یافت نشد!", show_alert=True)
        return

    from core.trading_settings import get_trading_settings_async

    ts = await get_trading_settings_async()

    data = await state.get_data()
    return_to_review = bool(data.get("wizard_return_to_review"))
    pack_offer = is_pack_commodity_name(commodity.name)
    await state.update_data(
        commodity_id=commodity.id,
        commodity_name=commodity.name,
        **(
            {"quantity": PACK_QUANTITY, "is_wholesale": True, "lot_sizes": None}
            if pack_offer
            else {}
        ),
    )
    if return_to_review:
        await _show_wizard_review(callback.message, state, edit=True, user=user)
        await answer_callback_query_via_runtime(callback)
        return
    if pack_offer:
        await answer_callback_query_via_runtime(callback)
        await _show_price_prompt(callback.message, state, edit=True, user=user)
        return
    await answer_callback_query_via_runtime(callback)
    await edit_callback_message_via_runtime(callback, user,
        f"📈 **ثبت لفظ جدید**\n\n"
        f"نوع معامله: {data.get('trade_type_fa', '🟢 خرید')}\n"
        f"کالا: {commodity.name}\n\n"
        f"تعداد را انتخاب کنید یا عدد دلخواه را وارد کنید:",
        parse_mode="Markdown",
        reply_markup=get_quantity_keyboard(
            min_quantity=ts.offer_min_quantity,
            max_quantity=ts.offer_max_quantity,
        ),
    )
    await state.set_state(Trade.awaiting_quantity)


@router.callback_query(Trade.awaiting_quantity, QuantityCallback.filter())
async def handle_quick_quantity(
    callback: types.CallbackQuery,
    state: FSMContext,
    user: Optional[User],
    callback_data: QuantityCallback,
):
    if not user:
        return

    if callback_data.value == "manual":
        await answer_callback_query_via_runtime(callback)
        await answer_callback_message_via_runtime(
            callback,
            user,
            "✏️ لطفاً تعداد مورد نظر را به عدد وارد کنید:",
            source_key="offer-manual-quantity-prompt",
            action=TelegramDeliveryAction.OFFER_VALIDATION_RESPONSE,
        )
        return

    from core.trading_settings import get_trading_settings_async

    try:
        quantity = int(callback_data.value)
    except (TypeError, ValueError):
        await answer_callback_query_via_runtime(callback, "تعداد نامعتبر است.", show_alert=True)
        return
    ts = await get_trading_settings_async()
    if quantity < ts.offer_min_quantity or quantity > ts.offer_max_quantity:
        await answer_callback_query_via_runtime(
            callback,
            f"❌ تعداد مجاز باید بین {ts.offer_min_quantity} تا {ts.offer_max_quantity} باشد.",
            show_alert=True,
        )
        return

    data = await state.get_data()
    await state.update_data(quantity=quantity)
    if data.get("wizard_return_to_review"):
        if data.get("is_wholesale") is False:
            await state.update_data(lot_sizes=None, wizard_edit_field="lot_sizes")
            await _show_lot_sizes_prompt(callback.message, state, edit=True, user=user)
        else:
            await _show_wizard_review(callback.message, state, edit=True, user=user)
        await answer_callback_query_via_runtime(callback)
        return
    await answer_callback_query_via_runtime(callback)
    await edit_callback_message_via_runtime(callback, user,
        f"📈 **ثبت لفظ جدید**\n\n"
        f"نوع معامله: {data.get('trade_type_fa', '🟢 خرید')}\n"
        f"کالا: {data.get('commodity_name', 'نامشخص')}\n"
        f"تعداد: {quantity}\n\n"
        f"📦 نحوه معامله را انتخاب کنید:",
        parse_mode="Markdown",
        reply_markup=get_lot_type_keyboard(),
    )
    await state.set_state(Trade.awaiting_lot_type)


@router.message(Trade.awaiting_quantity)
async def handle_manual_quantity(message: types.Message, state: FSMContext, user: Optional[User]):
    if not user:
        return

    if await _handoff_stale_wizard_state_to_text_offer(message, state, user):
        return

    from core.trading_settings import get_trading_settings

    from bot.utils.offer_parser import normalize_digits

    try:
        quantity = int(normalize_digits((message.text or "").strip()))
        if quantity <= 0:
            raise ValueError()
    except ValueError:
        await answer_incoming_message_via_runtime(
            message,
            user,
            "❌ لطفاً یک عدد صحیح مثبت وارد کنید.",
            source_key="offer-quantity-invalid",
            action=TelegramDeliveryAction.OFFER_VALIDATION_RESPONSE,
        )
        return

    ts = get_trading_settings()
    if quantity < ts.offer_min_quantity:
        await answer_incoming_message_via_runtime(
            message,
            user,
            f"❌ حداقل تعداد باید {ts.offer_min_quantity} باشد.",
            source_key="offer-quantity-below-min",
            action=TelegramDeliveryAction.OFFER_VALIDATION_RESPONSE,
        )
        return
    if quantity > ts.offer_max_quantity:
        await answer_incoming_message_via_runtime(
            message,
            user,
            f"❌ حداکثر تعداد می‌تواند {ts.offer_max_quantity} باشد.",
            source_key="offer-quantity-above-max",
            action=TelegramDeliveryAction.OFFER_VALIDATION_RESPONSE,
        )
        return

    data = await state.get_data()
    await state.update_data(quantity=quantity)
    if data.get("wizard_return_to_review"):
        if data.get("is_wholesale") is False:
            await state.update_data(lot_sizes=None, wizard_edit_field="lot_sizes")
            await _show_lot_sizes_prompt(message, state, edit=False, user=user)
        else:
            await _show_wizard_review(message, state, edit=False, user=user)
        return
    await answer_incoming_message_via_runtime(
        message,
        user,
        f"📈 **ثبت لفظ جدید**\n\n"
        f"نوع معامله: {data.get('trade_type_fa', '🟢 خرید')}\n"
        f"کالا: {data.get('commodity_name', 'نامشخص')}\n"
        f"تعداد: {quantity}\n\n"
        f"📦 نحوه معامله را انتخاب کنید:",
        source_key="offer-lot-type-prompt",
        action=TelegramDeliveryAction.OFFER_VALIDATION_RESPONSE,
        parse_mode="Markdown",
        reply_markup=get_lot_type_keyboard(),
        temporary_context_keyboard=True,
    )
    await state.set_state(Trade.awaiting_lot_type)


@router.callback_query(Trade.awaiting_lot_type, LotTypeCallback.filter(F.type == "wholesale"))
async def handle_lot_wholesale(callback: types.CallbackQuery, state: FSMContext, user: Optional[User]):
    if not user:
        await answer_callback_query_via_runtime(callback)
        return

    data = await state.get_data()
    await state.update_data(is_wholesale=True, lot_sizes=None)
    await answer_callback_query_via_runtime(callback)
    if data.get("wizard_return_to_review"):
        await _show_wizard_review(callback.message, state, edit=True, user=user)
    else:
        await _show_price_prompt(callback.message, state, edit=True, user=user)


@router.callback_query(Trade.awaiting_lot_type, LotTypeCallback.filter(F.type == "retail"))
async def handle_lot_split(callback: types.CallbackQuery, state: FSMContext, user: Optional[User]):
    if not user:
        await answer_callback_query_via_runtime(callback)
        return

    await state.update_data(is_wholesale=False, lot_sizes=None)
    await answer_callback_query_via_runtime(callback)
    await _show_lot_sizes_prompt(callback.message, state, edit=True, user=user)


@router.message(Trade.awaiting_lot_sizes)
async def handle_lot_sizes_input(message: types.Message, state: FSMContext, user: Optional[User]):
    if not user:
        return

    if await _handoff_stale_wizard_state_to_text_offer(message, state, user):
        return

    data = await state.get_data()
    quantity = data.get("quantity", 1)
    from bot.utils.offer_parser import normalize_digits

    try:
        lot_sizes = [int(part.strip()) for part in normalize_digits((message.text or "").strip()).split()]
        if not lot_sizes:
            raise ValueError()
    except ValueError:
        await answer_incoming_message_via_runtime(
            message,
            user,
            "❌ لطفاً اعداد را با فاصله وارد کنید (مثال: 10 15 25)",
            source_key="offer-lots-invalid-format",
            action=TelegramDeliveryAction.OFFER_VALIDATION_RESPONSE,
        )
        return

    is_valid, error_msg, suggested = validate_lot_sizes(quantity, lot_sizes)
    if not is_valid:
        keyboard_rows = []
        if suggested:
            suggested_str = "_".join(str(item) for item in suggested)
            keyboard_rows.append([
                InlineKeyboardButton(
                    text=f"✅ قبول: {' '.join(str(item) for item in suggested)}",
                    callback_data=AcceptLotsCallback(lots=suggested_str).pack(),
                )
            ])
        if data.get("wizard_return_to_review"):
            keyboard_rows.append([
                InlineKeyboardButton(
                    text="🔙 بازگشت به خلاصه",
                    callback_data=TradeWizardActionCallback(action="review").pack(),
                )
            ])
        keyboard = InlineKeyboardMarkup(inline_keyboard=keyboard_rows) if keyboard_rows else None
        await answer_incoming_message_via_runtime(
            message,
            user,
            error_msg,
            source_key="offer-lots-invalid-allocation",
            action=TelegramDeliveryAction.OFFER_VALIDATION_RESPONSE,
            reply_markup=keyboard,
        )
        return

    await state.update_data(lot_sizes=sorted(lot_sizes, reverse=True))
    if data.get("wizard_return_to_review"):
        await _show_wizard_review(message, state, edit=False, user=user)
    else:
        await _show_price_prompt(message, state, edit=False, user=user)


@router.callback_query(Trade.awaiting_lot_sizes, AcceptLotsCallback.filter())
async def handle_accept_suggested_lots(
    callback: types.CallbackQuery,
    state: FSMContext,
    user: Optional[User],
    callback_data: AcceptLotsCallback,
):
    if not user:
        await answer_callback_query_via_runtime(callback)
        return

    data = await state.get_data()
    try:
        lot_sizes = [int(item) for item in callback_data.lots.split("_")]
    except (TypeError, ValueError):
        await answer_callback_query_via_runtime(callback, "ترکیب بخش‌بندی نامعتبر است.", show_alert=True)
        return
    is_valid, error_msg, _suggested = validate_lot_sizes(int(data.get("quantity") or 0), lot_sizes)
    if not is_valid:
        await answer_callback_query_via_runtime(callback, error_msg or "ترکیب بخش‌بندی نامعتبر است.", show_alert=True)
        return
    await state.update_data(lot_sizes=lot_sizes)
    await answer_callback_query_via_runtime(callback)
    if data.get("wizard_return_to_review"):
        await _show_wizard_review(callback.message, state, edit=True, user=user)
    else:
        await _show_price_prompt(callback.message, state, edit=True, user=user)


@router.message(Trade.awaiting_price)
async def handle_price_input(message: types.Message, state: FSMContext, user: Optional[User], bot: Bot):
    if not user:
        return

    if await _handoff_stale_wizard_state_to_text_offer(message, state, user, bot):
        return

    from bot.utils.offer_parser import normalize_digits

    price_text = normalize_digits((message.text or "").strip())
    normalized_price, price_error = normalize_offer_price_input(price_text)
    if normalized_price is None:
        await answer_incoming_message_via_runtime(
            message,
            user,
            price_error.replace("price", "قیمت"),
            source_key="offer-price-invalid",
            action=TelegramDeliveryAction.OFFER_VALIDATION_RESPONSE,
        )
        return

    data = await state.get_data()
    await state.update_data(price=normalized_price)
    if data.get("wizard_return_to_review"):
        await _show_wizard_review(message, state, edit=False, user=user)
    else:
        await _show_notes_prompt(message, state, edit=False, user=user)


@router.callback_query(Trade.awaiting_notes, SkipNotesCallback.filter(F.target == "notes"))
async def handle_skip_notes(callback: types.CallbackQuery, state: FSMContext, user: Optional[User]):
    if not user:
        await answer_callback_query_via_runtime(callback)
        return

    await state.update_data(notes=None)
    await answer_callback_query_via_runtime(callback)
    await _show_wizard_review(callback.message, state, edit=True, user=user)


@router.message(Trade.awaiting_notes)
async def handle_notes_input(message: types.Message, state: FSMContext, user: Optional[User]):
    if not user:
        return

    if await _handoff_stale_wizard_state_to_text_offer(message, state, user):
        return

    notes = (message.text or "").strip()
    if len(notes) > 200:
        await answer_incoming_message_via_runtime(
            message,
            user,
            "❌ توضیحات نباید بیش از 200 کاراکتر باشد.",
            source_key="offer-notes-too-long",
            action=TelegramDeliveryAction.OFFER_VALIDATION_RESPONSE,
        )
        return

    await state.update_data(notes=notes)
    await _show_wizard_review(message, state, edit=False, user=user)


async def show_trade_preview(
    message_or_callback,
    state: FSMContext,
    edit: bool = False,
    user: Optional[User] = None,
):
    """Compatibility wrapper for tests and old callers; no longer creates a direct-confirm path."""
    await _show_wizard_review(message_or_callback, state, edit=edit, user=user)


_WIZARD_STATE_VALUES = {
    Trade.awaiting_trade_type.state,
    Trade.awaiting_settlement_type.state,
    Trade.awaiting_commodity.state,
    Trade.awaiting_quantity.state,
    Trade.awaiting_lot_type.state,
    Trade.awaiting_lot_sizes.state,
    Trade.awaiting_price.state,
    Trade.awaiting_notes.state,
    Trade.awaiting_wizard_review.state,
    Trade.awaiting_wizard_edit.state,
}

_TEXT_OFFER_EXISTING_HANDOFF_STATES = (
    Trade.awaiting_quantity,
    Trade.awaiting_lot_sizes,
    Trade.awaiting_price,
    Trade.awaiting_notes,
)

_TEXT_OFFER_RECOVERY_STATES = (
    Trade.awaiting_trade_type,
    Trade.awaiting_settlement_type,
    Trade.awaiting_commodity,
    Trade.awaiting_lot_type,
    Trade.awaiting_wizard_review,
    Trade.awaiting_wizard_edit,
    Trade.awaiting_legacy_confirm,
)

# States where a preview is already on screen and new offer text replaces it.
_TEXT_OFFER_PENDING_CONFIRMATION_STATES = (
    Trade.awaiting_text_confirm,
    Trade.awaiting_text_inference_choice,
)


async def _wizard_callback_is_current(callback: types.CallbackQuery, state: FSMContext) -> bool:
    if await state.get_state() in _WIZARD_STATE_VALUES:
        return True
    await answer_callback_query_via_runtime(callback, "این فرآیند دیگر فعال نیست.", show_alert=True)
    return False


@router.callback_query(Trade.awaiting_wizard_review, TradeWizardActionCallback.filter(F.action == "edit"))
async def handle_wizard_edit(
    callback: types.CallbackQuery,
    state: FSMContext,
    user: Optional[User],
):
    if not user:
        await answer_callback_query_via_runtime(callback)
        return
    data = await state.get_data()
    await answer_callback_query_via_runtime(callback)
    await edit_callback_message_via_runtime(callback, user,
        "کدام بخش آفر را می‌خواهید اصلاح کنید؟",
        reply_markup=get_wizard_edit_keyboard(
            is_wholesale=bool(data.get("is_wholesale", True)),
            is_pack=is_pack_commodity_name(data.get("commodity_name")),
        ),
    )
    await state.set_state(Trade.awaiting_wizard_edit)


@router.callback_query(Trade.awaiting_wizard_edit, TradeWizardEditCallback.filter())
async def handle_wizard_edit_field(
    callback: types.CallbackQuery,
    state: FSMContext,
    user: Optional[User],
    callback_data: TradeWizardEditCallback,
):
    if not user:
        await answer_callback_query_via_runtime(callback)
        return

    field = callback_data.field
    allowed_fields = {
        "trade_type",
        "settlement_type",
        "commodity",
        "quantity",
        "lot_type",
        "lot_sizes",
        "price",
        "notes",
    }
    if field not in allowed_fields:
        await answer_callback_query_via_runtime(callback, "گزینه اصلاح نامعتبر است.", show_alert=True)
        return

    data = await state.get_data()
    if (
        is_pack_commodity_name(data.get("commodity_name"))
        and field in {"quantity", "lot_type", "lot_sizes"}
    ):
        await answer_callback_query_via_runtime(
            callback,
            PACK_OFFER_SHAPE_ERROR,
            show_alert=True,
        )
        return
    if field == "lot_sizes" and data.get("is_wholesale") is not False:
        await answer_callback_query_via_runtime(callback, "برای آفر یکجا بخش‌بندی وجود ندارد.", show_alert=True)
        return

    await state.update_data(wizard_return_to_review=True, wizard_edit_field=field)
    await answer_callback_query_via_runtime(callback)
    if field == "trade_type":
        await edit_callback_message_via_runtime(callback, user,
            "نوع معامله را انتخاب کنید:",
            reply_markup=get_trade_type_keyboard(return_to_review=True),
        )
        await state.set_state(Trade.awaiting_trade_type)
    elif field == "settlement_type":
        await edit_callback_message_via_runtime(callback, user,
            "نوع تسویه را انتخاب کنید:",
            reply_markup=get_settlement_type_keyboard(return_to_review=True),
        )
        await state.set_state(Trade.awaiting_settlement_type)
    elif field == "commodity":
        trade_type = str(data.get("trade_type") or "buy")
        await edit_callback_message_via_runtime(callback, user,
            "کالای مورد نظر را انتخاب کنید:",
            reply_markup=await get_commodities_keyboard(trade_type, return_to_review=True),
        )
        await state.set_state(Trade.awaiting_commodity)
    elif field == "quantity":
        from core.trading_settings import get_trading_settings_async

        ts = await get_trading_settings_async()
        await edit_callback_message_via_runtime(callback, user,
            "تعداد را انتخاب کنید یا عدد دلخواه را وارد کنید:",
            reply_markup=get_quantity_keyboard(
                min_quantity=ts.offer_min_quantity,
                max_quantity=ts.offer_max_quantity,
                return_to_review=True,
            ),
        )
        await state.set_state(Trade.awaiting_quantity)
    elif field == "lot_type":
        await edit_callback_message_via_runtime(callback, user,
            "نحوه معامله را انتخاب کنید:",
            reply_markup=get_lot_type_keyboard(return_to_review=True),
        )
        await state.set_state(Trade.awaiting_lot_type)
    elif field == "lot_sizes":
        await _show_lot_sizes_prompt(callback.message, state, edit=True, user=user)
    elif field == "price":
        await _show_price_prompt(callback.message, state, edit=True, user=user)
    else:
        await _show_notes_prompt(callback.message, state, edit=True, user=user)


@router.callback_query(TradeWizardActionCallback.filter(F.action == "review"))
async def handle_wizard_return_to_review(
    callback: types.CallbackQuery,
    state: FSMContext,
    user: Optional[User],
):
    if not user or not await _wizard_callback_is_current(callback, state):
        return
    if not _wizard_data_is_complete(await state.get_data()):
        await answer_callback_query_via_runtime(callback, "اطلاعات این آفر کامل نیست؛ فرآیند را از ابتدا شروع کنید.", show_alert=True)
        return
    await answer_callback_query_via_runtime(callback)
    await _show_wizard_review(callback.message, state, edit=True, user=user)


@router.callback_query(Trade.awaiting_wizard_review, TradeWizardActionCallback.filter(F.action == "continue"))
async def handle_wizard_continue(
    callback: types.CallbackQuery,
    state: FSMContext,
    user: Optional[User],
):
    if not user:
        await answer_callback_query_via_runtime(callback)
        return
    data = await state.get_data()
    draft_text = str(data.get("generated_offer_text") or "").strip()
    if not draft_text:
        await answer_callback_query_via_runtime(callback, "متن آفر تولید نشده است.", show_alert=True)
        return
    await answer_callback_query_via_runtime(callback)
    await _prepare_text_offer(
        callback.message,
        state,
        user,
        draft_text,
        edit_response=True,
        wizard_source=True,
    )


@router.callback_query(TradeWizardActionCallback.filter(F.action == "cancel"))
async def handle_wizard_cancel(
    callback: types.CallbackQuery,
    state: FSMContext,
    user: Optional[User],
):
    if not user or not await _wizard_callback_is_current(callback, state):
        return
    await state.clear()
    await answer_callback_query_via_runtime(callback)
    await edit_callback_message_via_runtime(callback, user, "❌ فرآیند ثبت آفر لغو شد.")


async def _revalidate_bot_inferred_commodity(data: Mapping[str, object]) -> tuple[str | None, object | None]:
    """Return a user-safe error and the revalidated candidate when available."""

    decision_key = str(data.get("coin_inference_decision_key") or "").strip()
    selected_commodity_id = data.get("coin_inference_selected_commodity_id")
    if not decision_key and selected_commodity_id is None:
        return None, None
    if not decision_key or selected_commodity_id is None:
        return "رسید تشخیص کالا کامل نیست؛ لفظ را دوباره ثبت کنید.", None
    if not getattr(settings, "coin_intelligence_inference_selection_enabled", False):
        return "تشخیص قیمت‌محور کالا در حال حاضر فعال نیست؛ نام کالا را در لفظ وارد کنید.", None
    snapshot_path = configured_product_snapshot_authority_path(settings)
    if not snapshot_path:
        return "دادهٔ لحظه‌ای تشخیص کالا آماده نیست؛ نام کالا را در لفظ وارد کنید.", None
    settlement_value = data.get("settlement_type", SettlementType.CASH.value)
    settlement_term = settlement_type_to_market_term(settlement_value)
    try:
        async with AsyncSessionLocal() as session:
            revalidation = await revalidate_coin_inference_selection(
                session,
                snapshot_path=snapshot_path,
                decision_key=decision_key,
                selected_commodity_id=int(selected_commodity_id),
                submitted_project_price=int(data.get("price") or 0),
                settlement_term=settlement_term,
                source_surface="TELEGRAM_BOT",
                snapshot_reader=_configured_product_snapshot_reader(),
            )
    except CoinInferenceSelectionRejected as exc:
        logger.info(
            "Rejected stale bot commodity inference selection",
            extra={
                "event": "coin_inference_bot_submit.rejected",
                "reason": exc.reason,
            },
        )
        return "نتیجهٔ تشخیص کالا تغییر کرده یا دیگر معتبر نیست؛ لفظ را دوباره بررسی کنید.", None
    except Exception:
        logger.warning("Could not revalidate bot commodity inference", exc_info=True)
        return "امکان بررسی دوبارهٔ کالا نیست؛ نام کالا را در لفظ وارد کنید.", None
    return None, revalidation


async def _record_bot_inference_accepted_selection(
    *,
    data: Mapping[str, object],
    revalidation: object | None,
) -> None:
    """Best-effort P7 telemetry after a Bot Offer is authoritatively accepted."""

    if revalidation is None:
        return
    decision_key = str(data.get("coin_inference_decision_key") or "").strip()
    if not decision_key:
        return
    try:
        async with AsyncSessionLocal() as session:
            await append_coin_inference_accepted_selection(
                session,
                CoinInferenceAcceptedSelection(
                    decision_key=decision_key,
                    source_surface="TELEGRAM_BOT",
                    candidate=revalidation.candidate,
                ),
            )
            await session.commit()
    except Exception as exc:
        logger.warning(
            "Could not record accepted Bot commodity-inference outcome",
            extra={
                "event": "coin_inference_outcome.bot_unavailable",
                "error_class": type(exc).__name__,
            },
        )


async def _handle_trade_confirm_core(
    callback: types.CallbackQuery,
    state: FSMContext,
    user: Optional[User],
    bot: Bot,
    *,
    check_user_limits_fn,
    to_jalali_str_fn,
    success_message_text: str,
    unexpected_error_prefix: str,
    warning_confirm_callback_data: str,
    cancel_callback_data: str,
    warning_acknowledged: bool = False,
) -> None:
    if not user:
        await answer_callback_query_via_runtime(callback)
        return

    # Stop Telegram's callback spinner as soon as this valid confirmation
    # reaches the authoritative handler.  The acknowledgement is deliberately
    # empty: every success, warning, and rejection below is still reported by
    # the durable message edit, so this changes perceived latency without
    # claiming that an Offer was accepted before its transaction commits.
    # In particular, this receipt never bypasses market, account, quantity,
    # inference, price, quota, or publication-admission checks.  Those checks
    # remain authoritative and the edited confirmation message remains the
    # only user-visible statement of their final outcome.
    await answer_callback_query_via_runtime(callback)

    if not await _bot_market_is_open():
        await edit_callback_message_via_runtime(callback, user, BOT_MARKET_CLOSED_MESSAGE)
        await state.clear()
        return

    from core.trading_settings import get_trading_settings
    from core.services.trade_service import detect_offer_price_warning, validate_competitive_price

    ts = get_trading_settings()
    data = await state.get_data()
    quantity = data.get("quantity", 1)

    allowed, error_msg = check_user_limits_fn(user, "channel_message")
    if not allowed:
        if user.limitations_expire_at:
            remaining = user.limitations_expire_at - datetime.utcnow()
            total_seconds = max(0, int(remaining.total_seconds()))
            days = total_seconds // 86400
            hours = (total_seconds % 86400) // 3600
            minutes = (total_seconds % 3600) // 60
            countdown = f"{days:02d}:{hours:02d}:{minutes:02d}"
            expiry_jalali = to_jalali_str_fn(user.limitations_expire_at, "%Y/%m/%d - %H:%M")
            error_msg += f"\n\n📅 رفع محدودیت: {expiry_jalali}\n⏳ زمان باقی‌مانده: {countdown}"
        await edit_callback_message_via_runtime(callback, user, f"⚠️ **محدودیت**\n\n{error_msg}", parse_mode="Markdown")
        await state.clear()
        return

    allowed, error_msg = check_user_limits_fn(user, "trade", quantity)
    if not allowed:
        if user.limitations_expire_at:
            remaining = user.limitations_expire_at - datetime.utcnow()
            total_seconds = max(0, int(remaining.total_seconds()))
            days = total_seconds // 86400
            hours = (total_seconds % 86400) // 3600
            minutes = (total_seconds % 3600) // 60
            countdown = f"{days:02d}:{hours:02d}:{minutes:02d}"
            expiry_jalali = to_jalali_str_fn(user.limitations_expire_at, "%Y/%m/%d - %H:%M")
            error_msg += f"\n\n📅 رفع محدودیت: {expiry_jalali}\n⏳ زمان باقی‌مانده: {countdown}"
        await edit_callback_message_via_runtime(callback, user, f"⚠️ **محدودیت**\n\n{error_msg}", parse_mode="Markdown")
        await state.clear()
        return

    async with AsyncSessionLocal() as session:
        from sqlalchemy import func

        active_count = await session.scalar(
            select(func.count(Offer.id)).where(
                Offer.user_id == user.id,
                Offer.status == OfferStatus.ACTIVE,
            )
        )
        if active_count >= ts.max_active_offers:
            await edit_callback_message_via_runtime(callback, user,
                f"❌ شما حداکثر {ts.max_active_offers} لفظ فعال دارید.\n"
                f"لطفاً ابتدا یکی از لفظ‌های قبلی را منقضی کنید.",
                parse_mode="Markdown",
            )
            await state.clear()
            return

    trade_type = data.get("trade_type")
    commodity_id = data.get("commodity_id")
    commodity_name = data.get("commodity_name")
    price = data.get("price")
    settlement_type = data.get("settlement_type", SettlementType.CASH.value)
    is_wholesale = data.get("is_wholesale", True)
    auto_floating_lots = bool(data.get("auto_floating_lots", False))
    is_conditional = data.get("is_conditional")
    condition_severity_score = data.get("condition_severity_score")
    lot_sizes = data.get("lot_sizes")
    notes = data.get("notes")
    republish_source_public_id = str(
        data.get("republished_from_offer_public_id") or ""
    ).strip()
    republish_source_local_id = data.get("republished_from_offer_id")
    republish_idempotency_key = str(data.get("republish_idempotency_key") or "").strip()

    inference_error, inference_revalidation = await _revalidate_bot_inferred_commodity(data)
    if inference_error:
        await edit_callback_message_via_runtime(callback, user, f"❌ {inference_error}")
        await state.clear()
        return

    pack_shape_valid, pack_shape_error = validate_pack_offer_shape(
        commodity_name=commodity_name,
        quantity=quantity,
        is_wholesale=is_wholesale,
        lot_sizes=lot_sizes,
    )
    if not pack_shape_valid:
        await edit_callback_message_via_runtime(callback, user, f"❌ {pack_shape_error}")
        await state.clear()
        return
    if (
        is_pack_commodity_name(commodity_name)
        and inference_revalidation is None
        and not republish_source_public_id
    ):
        await edit_callback_message_via_runtime(
            callback,
            user,
            "❌ برای ثبت آفر پک، عبارت «پک» را در لفظ بنویسید.",
        )
        await state.clear()
        return

    price_warning = None
    async with AsyncSessionLocal() as session:
        model_price_decision = await evaluate_offer_model_price_guard(
            session,
            commodity_id=commodity_id,
            settlement_type=settlement_type,
            offer_type=trade_type,
            proposed_price=price,
        )
        if not model_price_decision.allowed:
            await edit_callback_message_via_runtime(
                callback,
                user,
                model_price_decision.message,
            )
            await state.clear()
            return
        is_valid_comp, err_comp = True, ""
        if not bool(getattr(settings, "offer_model_price_guard_enabled", False)):
            is_valid_comp, err_comp = await validate_competitive_price(
                db=session,
                offer_type=trade_type,
                settlement_type=settlement_type,
                commodity_id=commodity_id,
                quantity=quantity,
                proposed_price=price,
                user_id=user.id,
            )
        if is_valid_comp:
            price_warning = await detect_offer_price_warning(
                db=session,
                offer_type=trade_type,
                settlement_type=settlement_type,
                commodity_id=commodity_id,
                quantity=quantity,
                proposed_price=price,
                user_id=user.id,
            )
    if not is_valid_comp:
        await edit_callback_message_via_runtime(callback, user, err_comp, parse_mode="Markdown")
        await state.clear()
        return

    if price_warning and not warning_acknowledged:
        await edit_callback_message_via_runtime(callback, user,
            price_warning["message"],
            reply_markup=_get_price_warning_keyboard(
                confirm_callback_data=warning_confirm_callback_data,
                cancel_callback_data=cancel_callback_data,
            ),
        )
        return

    if not settings.channel_id:
        await edit_callback_message_via_runtime(callback, user, "❌ کانال تنظیم نشده است.")
        await state.clear()
        return

    queue_owns_telegram_delivery = (
        configured_telegram_delivery_runtime().mode
        == TelegramDeliveryRuntimeMode.QUEUE_V1
    )
    offer_acceptance_committed = False
    try:
        async with AsyncSessionLocal() as session:
            if republish_source_public_id:
                await acquire_market_offer_admission_fence(session)
                republish_source = await lock_repeatable_offer(
                    session,
                    owner_user_id=user.id,
                    offer_public_id=republish_source_public_id,
                    expected_local_id=republish_source_local_id,
                    market_is_open=True,
                    replacement_home_server=SERVER_FOREIGN,
                )
                ensure_republish_payload_matches_source(
                    republish_source,
                    offer_type=trade_type,
                    settlement_type=settlement_type,
                    commodity_id=commodity_id,
                    quantity=quantity,
                    price=price,
                    is_wholesale=is_wholesale,
                    lot_sizes=lot_sizes,
                    notes=notes,
                )
            creation_outcome = await create_authoritative_offer_with_outcome(
                session,
                OfferCreationCommand(
                    source_surface=OfferSourceSurface.TELEGRAM_BOT,
                    owner_user_id=user.id,
                    actor_user_id=user.id,
                    offer_type=OfferType.BUY if trade_type == "buy" else OfferType.SELL,
                    settlement_type=settlement_type,
                    commodity_id=commodity_id,
                    commodity_name=commodity_name,
                    quantity=quantity,
                    price=price,
                    exclude_from_competitive_price=bool(price_warning),
                    price_warning_type=price_warning["warning_type"] if price_warning else None,
                    is_wholesale=is_wholesale,
                    auto_floating_lots=auto_floating_lots,
                    lot_sizes=lot_sizes,
                    original_lot_sizes=lot_sizes,
                    notes=notes,
                    is_conditional=(bool(is_conditional) if is_conditional is not None else None),
                    condition_severity_score=(
                        int(condition_severity_score)
                        if condition_severity_score is not None
                        else None
                    ),
                    status=OfferStatus.ACTIVE,
                    idempotency_key=republish_idempotency_key or None,
                    republished_from_offer_public_id=republish_source_public_id or None,
                ),
                validate_market=not bool(republish_source_public_id),
                enforce_market_admission=True,
                quota_policy=OfferCreationQuotaPolicy(
                    max_active_offers=ts.max_active_offers,
                ),
                commit=not queue_owns_telegram_delivery,
                refresh=not queue_owns_telegram_delivery,
            )
            new_offer = creation_outcome.offer
            if queue_owns_telegram_delivery:
                # Offer acceptance and its Telegram publication intent are one
                # transaction with the private success-preview edit. A failure
                # here means no accepted Offer is exposed to the user and no
                # Telegram obligation is lost.
                await session.flush()
                await get_or_create_telegram_publication_state(
                    session,
                    new_offer,
                    publisher_bot_identity=initial_telegram_publication_publisher_identity(
                        multi_publisher_enabled=bool(
                            getattr(settings, "telegram_multi_publisher_enabled", False)
                        ),
                        b2b_dispatch_enabled=bool(
                            getattr(settings, "telegram_b2b_dispatch_enabled", False)
                        ),
                    ),
                )
                success_commodity_name = await _canonical_commodity_name_from_session(
                    session,
                    getattr(new_offer, "commodity_id", None) or commodity_id,
                    commodity_name,
                )
                success_offer_text = _build_channel_offer_text(
                    trade_type=(
                        getattr(getattr(new_offer, "offer_type", None), "value", None)
                        or trade_type
                    ),
                    settlement_type=(
                        getattr(new_offer, "settlement_type", None)
                        or settlement_type
                    ),
                    commodity_name=success_commodity_name,
                    quantity=getattr(new_offer, "quantity", None) or quantity,
                    price=getattr(new_offer, "price", None) or price,
                    notes=getattr(new_offer, "notes", None) or notes,
                )
                await enqueue_offer_success_preview_notification_once(
                    session,
                    recipient=TelegramNotificationRecipient(
                        user_id=int(user.id),
                        telegram_id=int(callback.message.chat.id),
                    ),
                    offer_public_id=str(new_offer.offer_public_id),
                    offer_version=int(getattr(new_offer, "version_id", 1) or 1),
                    preview_message_id=int(callback.message.message_id),
                    success_copy=success_message_text,
                    offer_text=success_offer_text,
                    user_sync_version=int(getattr(user, "sync_version", 1) or 1),
                )
                await session.commit()
            # Legacy create commits inside the authoritative service; queue-v1
            # commits above only after publication and success-preview intents.
            # From this point onward an exception is a background side-effect
            # failure and must never mutate or misreport the accepted Offer.
            offer_acceptance_committed = True
            offer_id = new_offer.id
            offer_public_id = getattr(new_offer, "offer_public_id", None)

        if offer_acceptance_committed:
            await _record_bot_inference_accepted_selection(
                data=data,
                revalidation=inference_revalidation,
            )

        from bot.callbacks import ExpireOfferCallback

        if is_wholesale or not lot_sizes:
            trade_keyboard = InlineKeyboardMarkup(
                inline_keyboard=[
                    [
                        InlineKeyboardButton(
                            text=f"{quantity} عدد",
                            callback_data=build_channel_trade_callback_data(
                                offer_id=offer_id,
                                offer_public_id=offer_public_id,
                                amount=quantity,
                            ),
                        )
                    ]
                ]
            )
        else:
            all_amounts = get_available_trade_amounts(
                quantity=quantity,
                remaining_quantity=quantity,
                is_wholesale=False,
                lot_sizes=sorted(lot_sizes, reverse=True),
            )
            unique_amounts: list[int] = []
            seen_amounts: set[int] = set()
            for amount in all_amounts:
                if amount in seen_amounts:
                    continue
                seen_amounts.add(amount)
                unique_amounts.append(amount)
            trade_keyboard = InlineKeyboardMarkup(
                inline_keyboard=[
                    [
                        InlineKeyboardButton(
                            text=f"{amount} عدد",
                            callback_data=build_channel_trade_callback_data(
                                offer_id=offer_id,
                                offer_public_id=offer_public_id,
                                amount=amount,
                            ),
                        )
                        for amount in unique_amounts
                    ]
                ]
            )

        published_channel_message: str | None = None
        published_channel_message_id: int | None = None
        async with AsyncSessionLocal() as session:
            offer = await session.get(Offer, offer_id)
            if not offer:
                raise RuntimeError("offer_not_found_for_channel_publication")
            canonical_commodity_name = await _canonical_commodity_name_from_session(
                session,
                getattr(offer, "commodity_id", None) or commodity_id,
                commodity_name,
            )
            canonical_channel_message = _build_channel_offer_text(
                trade_type=getattr(getattr(offer, "offer_type", None), "value", None) or trade_type,
                settlement_type=getattr(offer, "settlement_type", None) or settlement_type,
                commodity_name=canonical_commodity_name,
                quantity=getattr(offer, "quantity", None) or quantity,
                price=getattr(offer, "price", None) or price,
                notes=getattr(offer, "notes", None) or notes,
            )

            if queue_owns_telegram_delivery:
                # Intent was committed atomically with the Offer above.
                # Telegram latency, 429, or an editor outage never leaks into
                # this ordinary successful interaction.
                pass
            else:
                async def send_created_offer_to_channel(_offer, _user):
                    nonlocal published_channel_message, published_channel_message_id
                    published_channel_message = canonical_channel_message
                    sent_msg = await bot.send_message(
                        chat_id=settings.channel_id,
                        text=canonical_channel_message,
                        reply_markup=trade_keyboard,
                    )
                    published_channel_message_id = int(sent_msg.message_id)
                    return published_channel_message_id

                for publication_attempt in range(2):
                    try:
                        publish_result = await publish_offer_to_telegram_channel_once(
                            session,
                            offer,
                            user,
                            send_offer_to_channel=send_created_offer_to_channel,
                            raise_send_errors=True,
                        )
                        await session.commit()
                        break
                    except StaleDataError:
                        await session.rollback()
                        if publication_attempt > 0:
                            raise
                        logger.warning(
                            "Retrying offer publication after concurrent offer update",
                            extra={
                                "event": "telegram.offer_publication_stale_retry",
                                "offer_id": offer_id,
                            },
                        )
                        offer = await session.get(Offer, offer_id)
                        if offer is None:
                            raise RuntimeError("offer_not_found_after_publication_retry")
                        # Telegram side effects cannot be rolled back. If this
                        # handler sent the message before its DB commit conflicted,
                        # reuse that message instead of sending a duplicate.
                        if published_channel_message_id and not offer.channel_message_id:
                            offer.channel_message_id = published_channel_message_id
                    except Exception:
                        # A Telegram send exception leaves a valid transaction with
                        # a FAILED publication state that should be persisted. A DB
                        # flush exception leaves an inactive Session and must only
                        # be rolled back.
                        if getattr(session, "is_active", True):
                            try:
                                await session.commit()
                            except Exception as publication_state_commit_error:
                                await session.rollback()
                                logger.warning(
                                    "Could not persist failed Telegram publication state",
                                    exc_info=publication_state_commit_error,
                                    extra={
                                        "event": "telegram.offer_publication_failure_state_commit_failed",
                                        "offer_id": offer_id,
                                    },
                                )
                        else:
                            await session.rollback()
                        raise
                if not publish_result.message_id:
                    raise RuntimeError(
                        publish_result.error_code
                        or "telegram_channel_publication_failed"
                    )

        if published_channel_message is None:
            published_channel_message = canonical_channel_message

        from core.cache import incr_active_offer_count

        await incr_active_offer_count(user.id)

        try:
            from core.web_push import schedule_market_offer_web_push

            schedule_market_offer_web_push(offer_id)
        except Exception as push_error:
            logger.warning(f"Market offer Web Push schedule error: {push_error}")

        if not queue_owns_telegram_delivery:
            await edit_callback_message_via_runtime(callback, user,
                build_offer_success_text(
                    success_copy=success_message_text,
                    offer_text=published_channel_message,
                ),
                parse_mode="Markdown",
                reply_markup=InlineKeyboardMarkup(
                    inline_keyboard=[
                        [InlineKeyboardButton(text="❌ منقضی کردن", callback_data=ExpireOfferCallback(offer_id=offer_id).pack())]
                    ]
                ),
            )
        if republish_source_public_id:
            await _send_repeat_offer_menu_refresh(
                bot,
                chat_id=callback.from_user.id,
                user=user,
                source_id=(
                    "repeat-success:"
                    f"{republish_idempotency_key or offer_public_id or republish_source_public_id}"
                ),
            )
    except OfferNotRepeatableError as exc:
        logger.info(
            "Telegram repeat-offer source became ineligible",
            extra={
                "event": "telegram.repeat_offer.ineligible",
                "user_id": getattr(user, "id", None),
                "source_offer_public_id": republish_source_public_id or None,
                "reason": exc.reason,
            },
        )
        await edit_callback_message_via_runtime(callback, user,
            "این لفظ دیگر قابل تکرار نیست. منو را دوباره باز کنید."
        )
        await _send_repeat_offer_menu_refresh(
            bot,
            chat_id=callback.from_user.id,
            user=user,
            source_id=(
                "repeat-ineligible:"
                f"{republish_idempotency_key or republish_source_public_id}"
            ),
        )
    except IntegrityError as exc:
        logger.warning(
            "Telegram repeat-offer uniqueness conflict",
            exc_info=exc,
            extra={
                "event": "telegram.repeat_offer.uniqueness_conflict",
                "user_id": getattr(user, "id", None),
                "source_offer_public_id": republish_source_public_id or None,
            },
        )
        if republish_source_public_id:
            await edit_callback_message_via_runtime(callback, user,
                "این لفظ قبلاً از طریق بات تکرار شده است."
            )
            await _send_repeat_offer_menu_refresh(
                bot,
                chat_id=callback.from_user.id,
                user=user,
                source_id=(
                    "repeat-conflict:"
                    f"{republish_idempotency_key or republish_source_public_id}"
                ),
            )
        else:
            await edit_callback_message_via_runtime(callback, user,
                f"{unexpected_error_prefix}. لطفاً مجدداً تلاش کنید."
            )
    except MarketOfferAdmissionError as exc:
        logger.info(
            "Offer creation rejected at final market admission",
            extra={
                "event": "telegram.offer_create_final_admission_rejected",
                "user_id": getattr(user, "id", None),
                "error_class": type(exc).__name__,
            },
        )
        await edit_callback_message_via_runtime(callback, user, BOT_MARKET_CLOSED_MESSAGE)
    except OfferCreationCustomerLimitExceededError as exc:
        logger.info(
            "Customer offer creation rejected by relation policy",
            extra={
                "event": "telegram.offer_create_customer_limit_rejected",
                "user_id": getattr(user, "id", None),
                "reason": exc.reason,
            },
        )
        await edit_callback_message_via_runtime(callback, user, exc.detail)
    except OfferCreationLimitExceededError as exc:
        logger.info(
            "Offer creation rejected at final local quota admission",
            extra={
                "event": "telegram.offer_create_final_quota_rejected",
                "user_id": getattr(user, "id", None),
                "reason": exc.reason,
            },
        )
        await edit_callback_message_via_runtime(callback, user, f"⚠️ **محدودیت**\n\n{exc.detail}", parse_mode="Markdown")
    except OfferCreationQuotaUnavailableError as exc:
        logger.warning(
            "Offer creation local quota admission unavailable",
            extra={
                "event": "telegram.offer_create_final_quota_unavailable",
                "user_id": getattr(user, "id", None),
                "reason": exc.reason,
            },
        )
        await edit_callback_message_via_runtime(callback, user, exc.detail)
    except OfferCreationAdmissionError as exc:
        logger.warning(
            "Offer creation rejected by local quota admission",
            extra={
                "event": "telegram.offer_create_final_quota_error",
                "user_id": getattr(user, "id", None),
                "reason": exc.reason,
            },
        )
        await edit_callback_message_via_runtime(callback, user, exc.detail)
    except TelegramBadRequest as exc:
        logger.warning(
            "Telegram rejected offer channel publication",
            exc_info=exc,
            extra={"event": "telegram.offer_publication_rejected", "offer_id": locals().get("offer_id")},
        )
        if queue_owns_telegram_delivery and offer_acceptance_committed:
            logger.warning(
                "Accepted offer retained after post-commit Telegram rejection",
                extra={
                    "event": "telegram.offer_post_commit_failure_suppressed",
                    "offer_id": locals().get("offer_id"),
                    "error_class": type(exc).__name__,
                },
            )
        elif "offer_id" in locals():
            try:
                async with AsyncSessionLocal() as session:
                    offer = await session.get(Offer, offer_id)
                    if offer:
                        await _expire_offer_after_publication_failure(session, offer, user.id)
            except Exception as rollback_error:
                logger.debug(f"Rollback failed after Telegram error: {rollback_error}")
        if not (queue_owns_telegram_delivery and offer_acceptance_committed):
            await edit_callback_message_via_runtime(callback, user, "❌ خطا در ارسال به کانال. لطفاً مجدداً تلاش کنید.")
    except Exception as exc:
        logger.exception(
            "Unexpected offer channel publication failure",
            exc_info=exc,
            extra={"event": "telegram.offer_publication_unexpected_failure", "offer_id": locals().get("offer_id")},
        )
        if queue_owns_telegram_delivery and offer_acceptance_committed:
            logger.warning(
                "Accepted offer retained after post-commit auxiliary failure",
                extra={
                    "event": "telegram.offer_post_commit_failure_suppressed",
                    "offer_id": locals().get("offer_id"),
                    "error_class": type(exc).__name__,
                },
            )
        elif "offer_id" in locals():
            try:
                async with AsyncSessionLocal() as session:
                    offer = await session.get(Offer, offer_id)
                    if offer:
                        await _expire_offer_after_publication_failure(session, offer, user.id)
            except Exception as rollback_error:
                logger.debug(f"Rollback failed after unexpected error: {rollback_error}")
        if not (queue_owns_telegram_delivery and offer_acceptance_committed):
            await edit_callback_message_via_runtime(callback, user, f"{unexpected_error_prefix}. لطفاً مجدداً تلاش کنید.")

    await state.clear()
    # The callback receipt was already persisted at handler entry.


@router.callback_query(Trade.awaiting_legacy_confirm, TradeActionCallback.filter(F.action == "confirm"))
async def handle_trade_confirm(callback: types.CallbackQuery, state: FSMContext, user: Optional[User], bot: Bot):
    await _handle_trade_confirm_core(
        callback,
        state,
        user,
        bot,
        check_user_limits_fn=check_user_limits,
        to_jalali_str_fn=to_jalali_str,
        success_message_text="✅ لفظ شما با موفقیت در کانال ارسال شد!",
        unexpected_error_prefix="❌ لفظ ثبت نشد",
        warning_confirm_callback_data=TradeActionCallback(action="confirm_warning").pack(),
        cancel_callback_data=TradeActionCallback(action="cancel").pack(),
    )


@router.callback_query(Trade.awaiting_legacy_confirm, TradeActionCallback.filter(F.action == "confirm_warning"))
async def handle_trade_warning_confirm(callback: types.CallbackQuery, state: FSMContext, user: Optional[User], bot: Bot):
    await _handle_trade_confirm_core(
        callback,
        state,
        user,
        bot,
        check_user_limits_fn=check_user_limits,
        to_jalali_str_fn=to_jalali_str,
        success_message_text="✅ لفظ شما با موفقیت در کانال ارسال شد!",
        unexpected_error_prefix="❌ لفظ ثبت نشد",
        warning_confirm_callback_data=TradeActionCallback(action="confirm_warning").pack(),
        cancel_callback_data=TradeActionCallback(action="cancel").pack(),
        warning_acknowledged=True,
    )


@router.callback_query(Trade.awaiting_settlement_type, TradeActionCallback.filter(F.action == "back_to_type"))
async def handle_back_to_type(callback: types.CallbackQuery, state: FSMContext, user: Optional[User]):
    if not user:
        await answer_callback_query_via_runtime(callback)
        return

    await state.update_data(wizard_return_to_review=False)
    await edit_callback_message_via_runtime(callback, user,
        "📈 **ثبت لفظ جدید**\n\nنوع معامله را انتخاب کنید:",
        parse_mode="Markdown",
        reply_markup=get_trade_type_keyboard(),
    )
    await state.set_state(Trade.awaiting_trade_type)
    await answer_callback_query_via_runtime(callback)


@router.callback_query(Trade.awaiting_commodity, TradeActionCallback.filter(F.action == "back_to_settlement"))
async def handle_back_to_settlement(callback: types.CallbackQuery, state: FSMContext, user: Optional[User]):
    if not user:
        await answer_callback_query_via_runtime(callback)
        return
    await edit_callback_message_via_runtime(callback, user,
        "نوع تسویه را انتخاب کنید:",
        reply_markup=get_settlement_type_keyboard(),
    )
    await state.set_state(Trade.awaiting_settlement_type)
    await answer_callback_query_via_runtime(callback)


@router.callback_query(Trade.awaiting_quantity, TradeActionCallback.filter(F.action == "back_to_commodity"))
async def handle_back_to_commodity(callback: types.CallbackQuery, state: FSMContext, user: Optional[User]):
    if not user:
        await answer_callback_query_via_runtime(callback)
        return
    data = await state.get_data()
    trade_type = str(data.get("trade_type") or "buy")
    await edit_callback_message_via_runtime(callback, user,
        "کالای مورد نظر را انتخاب کنید:",
        reply_markup=await get_commodities_keyboard(trade_type),
    )
    await state.set_state(Trade.awaiting_commodity)
    await answer_callback_query_via_runtime(callback)


@router.callback_query(Trade.awaiting_lot_type, TradeActionCallback.filter(F.action == "back_to_quantity"))
async def handle_back_to_quantity(callback: types.CallbackQuery, state: FSMContext, user: Optional[User]):
    if not user:
        await answer_callback_query_via_runtime(callback)
        return
    from core.trading_settings import get_trading_settings_async

    ts = await get_trading_settings_async()
    await edit_callback_message_via_runtime(callback, user,
        "تعداد را انتخاب کنید یا عدد دلخواه را وارد کنید:",
        reply_markup=get_quantity_keyboard(
            min_quantity=ts.offer_min_quantity,
            max_quantity=ts.offer_max_quantity,
        ),
    )
    await state.set_state(Trade.awaiting_quantity)
    await answer_callback_query_via_runtime(callback)


@router.callback_query(TradeActionCallback.filter(F.action == "back_to_lot_type"))
async def handle_back_to_lot_type(callback: types.CallbackQuery, state: FSMContext, user: Optional[User]):
    if not user or await state.get_state() not in {Trade.awaiting_lot_sizes.state, Trade.awaiting_price.state}:
        await answer_callback_query_via_runtime(callback, "این مرحله دیگر فعال نیست.", show_alert=True)
        return
    await edit_callback_message_via_runtime(callback, user,
        "نحوه معامله را انتخاب کنید:",
        reply_markup=get_lot_type_keyboard(),
    )
    await state.set_state(Trade.awaiting_lot_type)
    await answer_callback_query_via_runtime(callback)


@router.callback_query(Trade.awaiting_notes, TradeActionCallback.filter(F.action == "back_to_price"))
async def handle_back_to_price(callback: types.CallbackQuery, state: FSMContext, user: Optional[User]):
    if not user:
        await answer_callback_query_via_runtime(callback)
        return
    await _show_price_prompt(callback.message, state, edit=True, user=user)
    await answer_callback_query_via_runtime(callback)


@router.callback_query(TradeActionCallback.filter(F.action == "cancel"))
async def handle_trade_cancel(callback: types.CallbackQuery, state: FSMContext, user: Optional[User]):
    if not user:
        await answer_callback_query_via_runtime(callback)
        return

    if not await _wizard_callback_is_current(callback, state):
        return
    await state.clear()
    await edit_callback_message_via_runtime(callback, user, "❌ فرآیند ثبت لفظ لغو شد.")
    await answer_callback_query_via_runtime(callback)

# ============================================
# TEXT OFFER HANDLER
# ============================================

def _get_offer_suggestion(original_text: str, error_message: str) -> str:
    """پیشنهاد فرمت صحیح بر اساس نوع خطا"""
    # نمونه‌های صحیح
    examples = [
        "خ ربع 30تا 75800",
        "نیم 50عدد فروش فردا 758000",
        "امام 40تا 87000 خرید: فقط نقدی",
        "امام 30تا 75800 ف 15 15"
    ]

    hint = "💡 **فرمت صحیح:**\n"
    hint += "`[کالا اختیاری] [تعداد]تا [قیمت] + [خ/ف/خ ف/ف ف]`\n"
    hint += "ترتیب بخش‌ها آزاد است.\n\n"

    # پیشنهادات بر اساس نوع خطا
    if "تعداد" in error_message:
        hint += "📌 تعداد باید با `تا` یا `عدد` همراه باشد\n"
        hint += "مثال: `30تا` یا `30 عدد`\n"

    elif "قیمت" in error_message:
        if "چندین" in error_message:
            hint += "📌 فقط یک قیمت مجاز است\n"
        else:
            hint += "📌 قیمت را کامل بنویسید یا دقیقاً سه صفر آخر را حذف کنید\n"
        hint += "مثال: `197` یعنی `197000` و `59` یعنی `59000`؛ `1876` معتبر نیست\n"

    elif any(
        marker in error_message
        for marker in ("خرید", "فروش", "نوع معامله", "تسویه")
    ):
        hint += "📌 نوع معامله و تسویه باید یک بلوک کامل و فقط یک بار باشند؛ جای بلوک آزاد است\n"
        hint += "نقد حاضر: `خ` یا `ف`\n"
        hint += "فردایی: `خ ف` یا `ف ف` (چسبیده و نیم‌فاصله هم مجاز است)\n"
        hint += "پس‌فردایی: `خ پس` / `ف پس` / `خ پف` / `ف پف` (چسبیده و نیم‌فاصله هم مجاز است)\n"

    elif "بخش" in error_message or "جمع" in error_message:
        hint += "📌 برای خُرده‌فروشی:\n"
        hint += "- حداکثر 3 بخش\n"
        hint += "- هر بخش حداقل 5 عدد\n"
        hint += "- جمع بخش‌ها = تعداد کل\n"
        hint += "مثال: `خ 30تا 75800 15 15`\n"

    elif "کاراکتر" in error_message:
        hint += "📌 از علائم خاص استفاده نکنید\n"
        hint += "فقط: حروف، اعداد، فاصله، `-` `/` `,`\n"

    elif "حداقل" in error_message or "حداکثر" in error_message:
        from core.trading_settings import get_trading_settings
        ts = get_trading_settings()
        hint += f"📌 تعداد مجاز: {ts.offer_min_quantity} تا {ts.offer_max_quantity}\n"

    else:
        hint += "📌 نمونه‌های صحیح:\n"
        for ex in examples[:2]:
            hint += f"  `{ex}`\n"

    return hint

# فیلتر اولیه برای پیام‌هایی که ممکن است درخواست آفر باشند.
def has_trade_indicator(text: str) -> bool:
    """چک می‌کند آیا متن حاوی نشانگر معامله است"""
    import re
    if not text:
        return False
    offer_part = text.split(':')[0]  # فقط قبل از توضیحات
    # Keep ingress aligned with the parser's compact settlement grammar.  The
    # longer forms must be matched as one block so «خف»/«فف» do not depend on
    # the fallback quantity/price heuristic (which intentionally cannot infer
    # every valid short-price or pack shape).
    pattern = (
        r'(?<![\u0600-\u06FF\u200c])'
        r'(?:خ[\s\u200c]*ف|ف[\s\u200c]*ف|[خف])'
        r'(?![\u0600-\u06FF\u200c])'
        r'|خرید|فروش'
    )
    return bool(re.search(pattern, offer_part))


def looks_like_text_offer(text: str) -> bool:
    """Strict anti-noise pre-filter backed by the unified conversational parser."""
    from core.services.conversational_offer_parser import classify_text_offer_ingress

    return classify_text_offer_ingress(text).is_candidate


async def _handoff_stale_wizard_state_to_text_offer(
    message: types.Message,
    state: FSMContext,
    user: Optional[User],
    bot: Optional[Bot] = None,
) -> bool:
    """اگر کاربر وسط FSM قدیمی یک لفظ متنی کامل فرستاد، همان را پردازش کن."""
    if not user:
        return False

    from bot.handlers.panel import handoff_navigation_button

    if await handoff_navigation_button(message, state, user):
        return True

    if not looks_like_text_offer(message.text or ""):
        return False

    await state.clear()
    await handle_text_offer(message, state, user, bot)
    return True


@router.message(F.text.func(lambda text: text and text.strip() == "نشد"))
async def handle_cancel_all_offers_bot(message: types.Message, state: FSMContext, user: Optional[User]):
    if not user:
        return

    result = await cancel_all_active_offers_authoritatively(
        owner_user_id=user.id,
        actor_user_id=user.id,
        source_surface=OfferExpirySourceSurface.TELEGRAM_BOT,
        expire_reason=OfferExpiryReason.BOT_CANCEL_ALL,
        session_factory=AsyncSessionLocal,
    )

    from api.routers.realtime import publish_event
    from core.cache import set_active_offer_count

    for offer in result.locally_cancelled_offers:
        try:
            await apply_offer_channel_state(offer, reason="bot_cancel_all", timeout=5)
        except Exception as exc:
            logger.warning("bot_cancel_all_channel_state_failed: %s", type(exc).__name__)
        try:
            realtime_payload = {"id": offer.id}
            if getattr(offer, "offer_public_id", None):
                realtime_payload["offer_public_id"] = offer.offer_public_id
            await publish_event("offer:expired", realtime_payload)
        except Exception as exc:
            logger.warning("bot_cancel_all_realtime_failed: %s", type(exc).__name__)
    if result.total_count and result.remaining_active_count is not None:
        try:
            await set_active_offer_count(user.id, result.remaining_active_count)
        except Exception as exc:
            logger.warning("bot_cancel_all_cache_failed: %s", type(exc).__name__)

    await answer_incoming_message_via_runtime(
        message,
        user,
        format_offer_cancel_all_bot_message(result),
        source_key="offer-cancel-all-result",
        action=TelegramDeliveryAction.OFFER_VALIDATION_RESPONSE,
    )


async def _text_offer_response(
    message: types.Message,
    user: User | object,
    text: str,
    *,
    edit: bool,
    reply_markup: InlineKeyboardMarkup | None = None,
    parse_mode: str | None = None,
) -> types.Message | None:
    kwargs = {}
    if reply_markup is not None:
        kwargs["reply_markup"] = reply_markup
    if parse_mode is not None:
        kwargs["parse_mode"] = parse_mode
    if edit:
        response = await edit_known_message_via_runtime(
            message,
            user,
            text,
            action=TelegramDeliveryAction.OFFER_VALIDATION_RESPONSE,
            **kwargs,
        )
    else:
        response = await answer_incoming_message_via_runtime(
            message,
            user,
            text,
            action=TelegramDeliveryAction.OFFER_VALIDATION_RESPONSE,
            **kwargs,
        )
    return response


async def _disable_pending_text_offer_confirmation(
    state: FSMContext,
    bot: Bot | object,
    *,
    message: types.Message | None = None,
    user: User | object | None = None,
) -> None:
    """Best-effort removal of buttons from the superseded offer preview."""
    data = await state.get_data()
    if not isinstance(data, Mapping):
        return
    receipt_id = data.get("text_offer_confirmation_receipt_id")
    if (
        configured_telegram_delivery_runtime().mode
        == TelegramDeliveryRuntimeMode.QUEUE_V1
        and isinstance(receipt_id, int)
        and not isinstance(receipt_id, bool)
    ):
        if message is None or user is None:
            raise ValueError("text_offer_confirmation_receipt_context_missing")
        await edit_delivery_receipt_via_runtime(
            message,
            user,
            receipt_id,
            "این پیش‌نمایش با درخواست جدیدتر جایگزین شد.",
            action=TelegramDeliveryAction.OFFER_VALIDATION_RESPONSE,
            reply_markup={"inline_keyboard": []},
        )
        return
    chat_id = data.get("text_offer_confirmation_chat_id")
    message_id = data.get("text_offer_confirmation_message_id")
    if not isinstance(chat_id, int) or not isinstance(message_id, int):
        return

    if (
        configured_telegram_delivery_runtime().mode
        == TelegramDeliveryRuntimeMode.QUEUE_V1
    ):
        if message is None or user is None or message.chat.id != chat_id:
            raise ValueError("text_offer_confirmation_target_context_missing")
        await edit_explicit_private_message_via_runtime(
            message,
            user,
            message_id,
            "این پیش‌نمایش با درخواست جدیدتر جایگزین شد.",
            action=TelegramDeliveryAction.OFFER_VALIDATION_RESPONSE,
            reply_markup={"inline_keyboard": []},
        )
        return

    try:
        await bot.edit_message_reply_markup(
            chat_id=chat_id,
            message_id=message_id,
            reply_markup=None,
        )
    except Exception:
        logger.info(
            "Could not remove superseded text-offer confirmation buttons",
            exc_info=True,
            extra={
                "event": "telegram.text_offer.superseded_markup_remove_failed",
                "chat_id": chat_id,
                "message_id": message_id,
            },
        )


async def _reject_stale_text_offer_callback(
    callback: types.CallbackQuery,
    state: FSMContext,
) -> bool:
    """Prevent an older preview button from confirming the current FSM draft."""
    get_data = getattr(state, "get_data", None)
    if not callable(get_data):
        return False
    data = await get_data()
    if not isinstance(data, Mapping):
        return False
    expected_message_id = data.get("text_offer_confirmation_message_id")
    actual_message_id = getattr(getattr(callback, "message", None), "message_id", None)
    if not isinstance(expected_message_id, int) or actual_message_id == expected_message_id:
        return False

    await answer_callback_query_via_runtime(callback, "این پیش\u200cنمایش قدیمی است.", show_alert=True)
    return True


async def _send_repeat_offer_menu_refresh(
    bot: Bot,
    *,
    chat_id: int,
    user: User | object,
    source_id: str = "",
) -> None:
    """Best-effort refresh for Telegram's non-editable reply keyboard."""
    from core.public_webapp_url import user_facing_webapp_url

    try:
        queued = await enqueue_repeat_offer_response_if_queue_owner(
            chat_id=chat_id,
            user=user,
            source_id=source_id,
            response_kind=TELEGRAM_OFFER_REPEAT_RESPONSE_KIND_MENU_REFRESH,
            text=TELEGRAM_OFFER_REPEAT_MENU_REFRESH_TEXT,
        )
        if queued is not None:
            return
        _assert_legacy_repeat_offer_delivery_owner()
        keyboard = await build_persistent_navigation_keyboard(
            user,
            user_facing_webapp_url(settings_obj=settings),
        )
        await bot.send_message(
            chat_id=chat_id,
            text=TELEGRAM_OFFER_REPEAT_MENU_REFRESH_TEXT,
            reply_markup=keyboard,
        )
    except Exception:
        logger.warning(
            "Failed to refresh repeat-offer navigation keyboard",
            exc_info=True,
            extra={
                "event": "telegram.repeat_offer.menu_refresh_failed",
                "user_id": getattr(user, "id", None),
            },
        )


async def _show_text_offer_preview(
    message: types.Message,
    state: FSMContext,
    user: User | object,
    result: object,
    *,
    edit_response: bool,
    inference_selection: dict[str, object] | None = None,
    inference_edit_candidates: list[Mapping[str, object]] | None = None,
) -> bool:
    """Persist a validated draft and show its final Telegram confirmation."""

    shadow_inference_summary = await _text_offer_shadow_inference_summary(result)
    await state.update_data(
        trade_type=result.trade_type,
        settlement_type=getattr(result, "settlement_type", SettlementType.CASH.value),
        commodity_id=result.commodity_id,
        commodity_name=result.commodity_name,
        quantity=result.quantity,
        price=result.price,
        is_wholesale=result.is_wholesale,
        auto_floating_lots=bool(getattr(result, "auto_floating_lots", False)),
        is_conditional=bool(getattr(result, "is_conditional", False)),
        condition_severity_score=int(getattr(result, "condition_severity_score", 0) or 0),
        lot_sizes=result.lot_sizes,
        notes=result.notes,
        coin_inference_decision_key=(
            inference_selection.get("decision_key") if inference_selection else None
        ),
        coin_inference_selected_commodity_id=(
            inference_selection.get("selected_commodity_id") if inference_selection else None
        ),
    )
    channel_text = _build_channel_offer_text(
        trade_type=result.trade_type,
        commodity_name=result.commodity_name,
        quantity=result.quantity,
        price=result.price,
        settlement_type=getattr(result, "settlement_type", SettlementType.CASH.value),
        notes=result.notes,
    )
    lot_info = "یکجا" if result.is_wholesale else f"خُرد {result.lot_sizes}"
    shadow_section = f"{shadow_inference_summary}\n\n" if shadow_inference_summary else ""
    preview = (
        "پیش‌نمایش لفظ:\n\n"
        f"{channel_text}\n\n"
        f"📦 نوع: {lot_info}\n\n"
        f"{shadow_section}"
        "آیا تایید می‌کنید؟"
    )
    confirm_row = [
        InlineKeyboardButton(
            text="✅ تایید و ارسال",
            callback_data=TextOfferActionCallback(action="confirm").pack(),
        )
    ]
    if inference_edit_candidates:
        confirm_row.append(
            InlineKeyboardButton(
                text="✏️ ویرایش کالا",
                callback_data=TextOfferActionCallback(action="edit_commodity").pack(),
            )
        )
    confirm_kb = InlineKeyboardMarkup(inline_keyboard=[
        confirm_row,
        [
            InlineKeyboardButton(
                text="❌ انصراف",
                callback_data=TextOfferActionCallback(action="cancel").pack(),
            )
        ],
    ])
    confirmation_message = await _text_offer_response(
        message,
        user,
        preview,
        edit=edit_response,
        reply_markup=confirm_kb,
    )
    if isinstance(confirmation_message, types.Message):
        await state.update_data(
            text_offer_confirmation_chat_id=confirmation_message.chat.id,
            text_offer_confirmation_message_id=confirmation_message.message_id,
        )
        if inference_edit_candidates:
            await state.update_data(
                text_offer_inference_message_id=confirmation_message.message_id,
            )
    else:
        outbox = getattr(
            getattr(confirmation_message, "notification", None),
            "outbox",
            None,
        )
        receipt_id = getattr(outbox, "id", None)
        if isinstance(receipt_id, int) and not isinstance(receipt_id, bool):
            await state.update_data(
                text_offer_confirmation_receipt_id=(
                    None if edit_response else receipt_id
                ),
                text_offer_confirmation_chat_id=(
                    message.chat.id if edit_response else None
                ),
                text_offer_confirmation_message_id=(
                    message.message_id if edit_response else None
                ),
            )
    if inference_edit_candidates:
        await state.update_data(
            text_offer_inference_edit_candidates=inference_edit_candidates,
            text_offer_inference_mode="model",
        )
    await state.set_state(Trade.awaiting_text_confirm)
    return True


async def _prepare_text_offer(
    message: types.Message,
    state: FSMContext,
    user: User | object,
    offer_text: str,
    *,
    edit_response: bool,
    wizard_source: bool,
    partial_draft: dict[str, object] | None = None,
) -> bool:
    """Parse and prepare one offer through the single text-offer confirmation path."""
    denial_reason = await _bot_trade_access_denial_reason(user)
    if denial_reason:
        await _text_offer_response(
            message,
            user,
            bot_access_denial_message(denial_reason),
            edit=edit_response,
        )
        if wizard_source:
            await state.clear()
        return False

    if getattr(user, "trading_restricted_until", None):
        now = datetime.utcnow()
        if user.trading_restricted_until > now:
            remaining = user.trading_restricted_until - now
            total_seconds = int(remaining.total_seconds())
            days = total_seconds // 86400
            hours = (total_seconds % 86400) // 3600
            minutes = (total_seconds % 3600) // 60
            countdown = f"{days:02d}:{hours:02d}:{minutes:02d}"
            expiry_jalali = to_jalali_str(user.trading_restricted_until, "%Y/%m/%d - %H:%M")
            await _text_offer_response(
                message,
                user,
                "⛔️ حساب شما مسدود است\n\n"
                f"📅 تاریخ رفع مسدودیت: {expiry_jalali}\n"
                f"⏳ زمان باقی‌مانده: {countdown}\n\n"
                f"تا رفع مسدودیت امکان انتشار لفظ در کانال را ندارید.",
                edit=edit_response,
            )
            if wizard_source:
                await state.clear()
            return False

    if not await _bot_market_is_open():
        await _text_offer_response(message, user, BOT_MARKET_CLOSED_MESSAGE, edit=edit_response)
        if wizard_source:
            await state.clear()
        return False

    from bot.utils.offer_parser import find_commodity
    from core.services.conversational_offer_parser import (
        _format_partial_prompt,
        parse_unified_offer_text,
    )

    outcome = await parse_unified_offer_text(
        offer_text,
        partial_draft=partial_draft,
        find_commodity_fn=find_commodity,
    )
    if outcome.status == "INCOMPLETE" and outcome.partial_draft is not None:
        draft = dict(outcome.partial_draft)
        if (
            draft.get("price")
            and draft.get("commodity_id") is None
            and outcome.missing_field != "commodity"
            and draft.get("commodity_resolution") in {"OMITTED", "LOW_DATE_HINT", "PACK_HINT"}
        ):
            stub = SimpleNamespace(
                price=int(draft["price"]),
                settlement_type=str(draft.get("settlement_type") or SettlementType.TOMORROW.value),
                commodity_resolution=str(draft.get("commodity_resolution") or "OMITTED"),
                low_date_hint=bool(draft.get("low_date_hint", False)),
                pack_hint=bool(draft.get("pack_hint", False)),
            )
            obs = await _text_offer_selection_observation(stub)
            if obs is not None and obs.decision.candidates and obs.decision.status in {"AUTO_SELECT", "CONFIRM"}:
                top = obs.decision.candidates[0]
                draft["commodity_id"] = int(top.commodity_id)
                draft["commodity_name"] = str(top.commodity_name)
                draft["commodity_resolution"] = "INFERRED"
        prompt = _format_partial_prompt(draft, str(outcome.missing_field or "quantity"))
        expires_at = (datetime.now(timezone.utc) + timedelta(seconds=120)).isoformat()
        await state.update_data(
            text_offer_partial_draft=draft,
            text_offer_partial_expires_at=expires_at,
        )
        await state.set_state(Trade.awaiting_text_missing_field)
        await _text_offer_response(
            message,
            user,
            prompt,
            edit=edit_response,
            reply_markup=InlineKeyboardMarkup(
                inline_keyboard=[
                    [
                        InlineKeyboardButton(
                            text="❌ انصراف",
                            callback_data=TextOfferActionCallback(action="cancel").pack(),
                        )
                    ]
                ]
            ),
        )
        return False

    result = outcome.offer if outcome.status == "COMPLETE" else None
    error = SimpleNamespace(message=outcome.error) if outcome.status == "ERROR" else None
    if result is None and error is None:
        if wizard_source:
            await _text_offer_response(
                message,
                user,
                "متن ساخته‌شده قابل تشخیص نیست. گزینه‌ها را اصلاح کنید.",
                edit=edit_response,
                reply_markup=get_wizard_review_keyboard(),
            )
        elif partial_draft is not None:
            await state.clear()
            await _text_offer_response(
                message,
                user,
                outcome.prompt or "❌ ثبت لفظ لغو شد.",
                edit=edit_response,
            )
        logger.info(
            "Offer-shaped Telegram message was rejected by the parser",
            extra={
                "event": "telegram.offer_text.unrecognized",
                "wizard_source": bool(wizard_source),
                "user_id": getattr(user, "id", None),
            },
        )
        return False

    if error:
        suggestion = _get_offer_suggestion(offer_text, error.message)
        error_msg = f"{error.message}\n\n{suggestion}"
        await _text_offer_response(
            message,
            user,
            error_msg,
            edit=edit_response,
            reply_markup=get_wizard_review_keyboard() if wizard_source else None,
            parse_mode="Markdown",
        )
        return False

    inference_selection: dict[str, object] | None = None
    # A missing/unknown commodity fails closed unless the explicitly enabled
    # local selector returns an audited fresh decision.  This code never uses
    # a default commodity and never creates an offer from an ABSTAIN result.
    if getattr(result, "commodity_id", None) is None:
        resolution = getattr(result, "commodity_resolution", "UNRESOLVED")
        observation = None
        if resolution in {"OMITTED", "LOW_DATE_HINT", "PACK_HINT"}:
            observation = await _text_offer_selection_observation(result)
        if observation is not None and observation.decision.status == "AUTO_SELECT":
            selected = observation.decision.candidates[0]
            result.commodity_id = selected.commodity_id
            result.commodity_name = selected.commodity_name
            result.commodity_resolution = "INFERRED"
            inference_selection = {
                "decision_key": observation.decision_key,
                "selected_commodity_id": selected.commodity_id,
            }
        elif observation is not None and observation.decision.status == "CONFIRM":
            candidates = list(observation.decision.candidates)
            if not candidates:
                observation = None
            else:
                edit_candidates = (
                    []
                    if bool(getattr(result, "pack_hint", False))
                    else list(getattr(observation, "edit_candidates", ()) or candidates)
                )
                await state.update_data(
                    text_offer_inference_draft={
                        "trade_type": result.trade_type,
                        "settlement_type": getattr(result, "settlement_type", SettlementType.CASH.value),
                        "quantity": result.quantity,
                        "price": result.price,
                        "is_wholesale": result.is_wholesale,
                        "auto_floating_lots": bool(getattr(result, "auto_floating_lots", False)),
                        "is_conditional": bool(getattr(result, "is_conditional", False)),
                        "condition_severity_score": int(getattr(result, "condition_severity_score", 0) or 0),
                        "lot_sizes": result.lot_sizes,
                        "notes": result.notes,
                        "pack_hint": bool(getattr(result, "pack_hint", False)),
                    },
                    text_offer_inference_decision_key=observation.decision_key,
                    text_offer_inference_candidates=[
                        {"commodity_id": item.commodity_id, "commodity_name": item.commodity_name}
                        for item in candidates
                    ],
                    text_offer_inference_edit_candidates=[
                        {"commodity_id": item.commodity_id, "commodity_name": item.commodity_name}
                        for item in edit_candidates
                    ],
                    text_offer_inference_mode="model",
                )
                if len(candidates) == 1:
                    suggested = candidates[0]
                    result.commodity_id = suggested.commodity_id
                    result.commodity_name = suggested.commodity_name
                    result.commodity_resolution = "INFERRED"
                    return await _show_text_offer_preview(
                        message,
                        state,
                        user,
                        result,
                        edit_response=edit_response,
                        inference_selection={
                            "decision_key": observation.decision_key,
                            "selected_commodity_id": suggested.commodity_id,
                        },
                        inference_edit_candidates=[
                            {"commodity_id": item.commodity_id, "commodity_name": item.commodity_name}
                            for item in edit_candidates
                        ],
                    )
                else:
                    choice_keyboard = InlineKeyboardMarkup(inline_keyboard=[
                        *[
                            [
                                InlineKeyboardButton(
                                    text=item.commodity_name,
                                    callback_data=TextOfferInferenceCandidateCallback(
                                        commodity_id=item.commodity_id
                                    ).pack(),
                                )
                            ]
                            for item in candidates
                        ],
                        [
                            InlineKeyboardButton(
                                text="❌ انصراف",
                                callback_data=TextOfferActionCallback(action="cancel").pack(),
                            )
                        ],
                    ])
                    prompt = (
                        "نوع پک را انتخاب کنید."
                        if resolution == "PACK_HINT"
                        else "کالای آفر را انتخاب کنید."
                    )
                selection_message = await _text_offer_response(
                    message,
                    user,
                    prompt,
                    edit=edit_response,
                    reply_markup=choice_keyboard,
                )
                if isinstance(selection_message, types.Message):
                    await state.update_data(
                        text_offer_inference_message_id=selection_message.message_id,
                    )
                await state.set_state(Trade.awaiting_text_inference_choice)
                return True

        if getattr(result, "commodity_id", None) is not None:
            pass
        elif resolution == "LOW_DATE_HINT":
            commodity_message = (
                "نام کالای تاریخ پایین از روی قیمت به نتیجهٔ قابل اتکا نرسید. "
                "نام کالا را نیز وارد کنید."
            )
        elif resolution == "OMITTED":
            commodity_message = (
                "نام کالا در لفظ نیامده و مدل برای این قیمت گزینهٔ امنی ندارد. "
                "نام کالا را اضافه کنید."
            )
        elif resolution == "PACK_HINT":
            commodity_message = (
                "نوع پک از روی قیمت به نتیجهٔ قابل اتکا نرسید. "
                "قیمت را بررسی کنید."
            )
        else:
            commodity_message = (
                "نام کالا در فهرست کالاهای پروژه تشخیص داده نشد. "
                "نام یا نام مستعار معتبر را بررسی کنید."
            )
        if getattr(result, "commodity_id", None) is None:
            await _text_offer_response(
                message,
                user,
                f"❌ {commodity_message}",
                edit=edit_response,
                reply_markup=get_wizard_review_keyboard() if wizard_source else None,
            )
            return False

    from core.trading_settings import get_trading_settings
    ts = get_trading_settings()

    async with AsyncSessionLocal() as session:
        from sqlalchemy import func
        active_count = await session.scalar(
            select(func.count(Offer.id)).where(
                Offer.user_id == user.id,
                Offer.status == OfferStatus.ACTIVE
            )
        )
        if active_count >= ts.max_active_offers:
            await _text_offer_response(
                message,
                user,
                f"❌ شما حداکثر {ts.max_active_offers} لفظ فعال دارید.\n"
                "لطفاً ابتدا یکی از لفظ‌های قبلی را منقضی کنید.",
                edit=edit_response,
                reply_markup=get_wizard_review_keyboard() if wizard_source else None,
            )
            return False

    return await _show_text_offer_preview(
        message,
        state,
        user,
        result,
        edit_response=edit_response,
        inference_selection=inference_selection,
    )


@router.message(StateFilter(None), F.text.startswith(BOT_REPEAT_OFFER_BUTTON_PREFIX))
async def handle_repeat_offer_button(
    message: types.Message,
    state: FSMContext,
    user: Optional[User],
    bot: Optional[Bot] = None,
):
    """Prepare the selected eligible source through the normal text-offer flow."""
    if not user:
        return

    try:
        async with AsyncSessionLocal() as session:
            candidate, _, _ = (
                await resolve_bot_repeat_offer_button_candidate(
                    session,
                    owner_user_id=user.id,
                    button_text=message.text or "",
                )
            )
    except Exception:
        logger.warning(
            "Failed to resolve Telegram repeat-offer button",
            exc_info=True,
            extra={
                "event": "telegram.repeat_offer.resolve_failed",
                "user_id": user.id,
            },
        )
        candidate = None

    if candidate is None:
        from core.public_webapp_url import user_facing_webapp_url

        await state.clear()
        message_id = getattr(message, "message_id", None)
        if isinstance(message_id, bool) or not isinstance(message_id, int):
            message_id = uuid4().hex
        chat_id = getattr(getattr(message, "chat", None), "id", None)
        if not isinstance(chat_id, int) or isinstance(chat_id, bool) or chat_id <= 0:
            chat_id = getattr(user, "telegram_id", 0)
        queued = await enqueue_repeat_offer_response_if_queue_owner(
            chat_id=int(chat_id or 0),
            user=user,
            source_id=f"stale-button:{message_id}",
            response_kind=TELEGRAM_OFFER_REPEAT_RESPONSE_KIND_STALE_BUTTON,
            text=TELEGRAM_OFFER_REPEAT_STALE_BUTTON_TEXT,
        )
        if queued is None:
            _assert_legacy_repeat_offer_delivery_owner()
            await message.answer(
                TELEGRAM_OFFER_REPEAT_STALE_BUTTON_TEXT,
                reply_markup=await build_persistent_navigation_keyboard(
                    user,
                    user_facing_webapp_url(settings_obj=settings),
                ),
            )
        return

    await state.clear()
    prepared = await _prepare_text_offer(
        message,
        state,
        user,
        candidate.draft_text,
        edit_response=False,
        wizard_source=False,
    )
    if not prepared:
        return

    await state.update_data(
        republished_from_offer_public_id=candidate.source_offer_public_id,
        republished_from_offer_id=candidate.source_offer_id,
        republish_idempotency_key=f"bot-repeat:{uuid4().hex}",
    )


@router.message(Trade.awaiting_text_missing_field, F.text)
async def handle_text_offer_missing_field(
    message: types.Message,
    state: FSMContext,
    user: Optional[User],
    bot: Optional[Bot] = None,
):
    """Receive the missing field for a conversational draft (2-minute TTL)."""
    if not user:
        return
    data = await state.get_data()
    draft = data.get("text_offer_partial_draft")
    expires_raw = data.get("text_offer_partial_expires_at")
    expired = True
    if isinstance(expires_raw, str):
        try:
            expires_dt = datetime.fromisoformat(expires_raw.replace("Z", "+00:00"))
            if expires_dt.tzinfo is None:
                expires_dt = expires_dt.replace(tzinfo=timezone.utc)
            expired = datetime.now(timezone.utc) >= expires_dt
        except ValueError:
            expired = True
    if expired or not isinstance(draft, dict):
        await state.clear()
        if looks_like_text_offer(message.text or ""):
            await _prepare_text_offer(
                message,
                state,
                user,
                message.text or "",
                edit_response=False,
                wizard_source=False,
            )
        return

    raw_text = (message.text or "").strip()
    if raw_text in {"لغو", "انصراف", "کنسل"}:
        await state.clear()
        await _text_offer_response(message, user, "❌ ثبت لفظ لغو شد.", edit=False)
        return

    await _prepare_text_offer(
        message,
        state,
        user,
        raw_text,
        edit_response=False,
        wizard_source=False,
        partial_draft=draft,
    )


@router.callback_query(
    Trade.awaiting_text_missing_field,
    TextOfferActionCallback.filter(F.action == "cancel"),
)
async def handle_text_offer_missing_field_cancel(
    callback: types.CallbackQuery,
    state: FSMContext,
    user: Optional[User],
):
    await state.clear()
    await answer_callback_query_via_runtime(callback)
    if user:
        await edit_callback_message_via_runtime(callback, user, "❌ لفظ لغو شد.")


@router.message(StateFilter(None), F.text.func(looks_like_text_offer))
async def handle_text_offer(message: types.Message, state: FSMContext, user: Optional[User], bot: Optional[Bot] = None):
    """پردازش آفر متنی با بلوک دقیق و جابه‌جاپذیر نوع معامله و تسویه."""
    if not user:
        return

    if await state.get_state() is not None:
        return

    await _prepare_text_offer(
        message,
        state,
        user,
        message.text or "",
        edit_response=False,
        wizard_source=False,
    )


@router.message(
    StateFilter(*_TEXT_OFFER_PENDING_CONFIRMATION_STATES),
    F.text.func(looks_like_text_offer),
)
async def handle_text_offer_while_confirmation_pending(
    message: types.Message,
    state: FSMContext,
    user: Optional[User],
    bot: Optional[Bot] = None,
):
    """Treat a newly typed offer as a replacement for the pending preview."""
    if not user:
        return

    runtime_bot = bot or message.bot
    await _disable_pending_text_offer_confirmation(
        state,
        runtime_bot,
        message=message,
        user=user,
    )
    await state.clear()
    await handle_text_offer(message, state, user, runtime_bot)


async def _send_stale_trade_builder_guidance(
    message: types.Message,
    *,
    user: User,
) -> None:
    """Keep the recovered main behavior while respecting queue ownership."""
    if (
        configured_telegram_delivery_runtime().mode
        != TelegramDeliveryRuntimeMode.QUEUE_V1
    ):
        await message.answer(STALE_TRADE_BUILDER_GUIDANCE)
        return

    async with AsyncSessionLocal() as session:
        current_user = await session.get(User, user.id)
        telegram_id = getattr(current_user, "telegram_id", None)
        if current_user is None or telegram_id is None:
            return
        message_id = getattr(message, "message_id", None)
        if isinstance(message_id, bool) or not isinstance(message_id, int):
            message_id = uuid4().hex
        await enqueue_telegram_action_notification_once(
            session,
            recipient=TelegramNotificationRecipient(
                user_id=int(current_user.id),
                telegram_id=int(telegram_id),
            ),
            action=TelegramDeliveryAction.OFFER_VALIDATION_RESPONSE,
            source_id=f"stale-trade-builder:{message_id}",
            text=STALE_TRADE_BUILDER_GUIDANCE,
            user_sync_version=int(getattr(current_user, "sync_version", 0) or 0),
        )
        await session.commit()


async def _answer_stale_trade_creation_callback(
    callback: types.CallbackQuery,
    *,
    received_at: datetime,
    text: str | None = None,
    show_alert: bool = False,
) -> None:
    """Answer stale builder callbacks directly only under legacy ownership."""
    if (
        configured_telegram_delivery_runtime().mode
        != TelegramDeliveryRuntimeMode.QUEUE_V1
    ):
        if text is None and not show_alert:
            await callback.answer()
        else:
            await callback.answer(text, show_alert=show_alert)
        return

    answered_at_edge = False
    try:
        if text is None and not show_alert:
            await callback.answer()
        else:
            await callback.answer(text, show_alert=show_alert)
        answered_at_edge = True
    except Exception:
        answered_at_edge = False

    async with AsyncSessionLocal() as session:
        await enqueue_telegram_callback_answer(
            session,
            current_server=current_server(),
            callback_query_id=callback.id,
            received_at=received_at,
            text=text,
            show_alert=show_alert,
            answered_at_edge=answered_at_edge,
        )
        await session.commit()


@router.message(StateFilter(*_TEXT_OFFER_RECOVERY_STATES), F.text.func(looks_like_text_offer))
async def handle_text_offer_from_stale_trade_state(
    message: types.Message,
    state: FSMContext,
    user: Optional[User],
    bot: Optional[Bot] = None,
):
    """Restart normal text-offer processing from a callback-only trade state."""
    if not user:
        return

    previous_state = await state.get_state()
    await state.clear()
    logger.info(
        "Recovering text offer from stale trade state",
        extra={
            "event": "telegram.offer_fsm_recovered",
            "previous_state": previous_state,
            "user_id": user.id,
        },
    )
    await handle_text_offer(message, state, user, bot or message.bot)


@router.message(StateFilter(*_TEXT_OFFER_RECOVERY_STATES))
async def handle_unexpected_trade_builder_message(
    message: types.Message,
    state: FSMContext,
    user: Optional[User],
):
    """Explain callback-only trade states instead of silently consuming input."""
    if not user:
        return

    logger.info(
        "Unexpected message while trade builder awaits a callback",
        extra={
            "event": "telegram.offer_fsm_unexpected_message",
            "trade_state": await state.get_state(),
            "user_id": user.id,
        },
    )
    await _send_stale_trade_builder_guidance(message, user=user)


async def _current_text_offer_inference_data(
    callback: types.CallbackQuery,
    state: FSMContext,
) -> Mapping[str, object] | None:
    data = await state.get_data()
    expected_message_id = data.get("text_offer_inference_message_id")
    actual_message_id = getattr(getattr(callback, "message", None), "message_id", None)
    if isinstance(expected_message_id, int) and actual_message_id != expected_message_id:
        await answer_callback_query_via_runtime(
            callback,
            "این انتخاب قدیمی است.",
            show_alert=True,
        )
        return None
    return data


@router.callback_query(
    Trade.awaiting_text_inference_choice,
    TextOfferInferenceCandidateCallback.filter(),
)
async def handle_text_offer_inference_choice(
    callback: types.CallbackQuery,
    callback_data: TextOfferInferenceCandidateCallback,
    state: FSMContext,
    user: Optional[User],
):
    """Accept only a candidate shown in the current same-family selector."""

    if not user:
        await answer_callback_query_via_runtime(callback)
        return
    data = await _current_text_offer_inference_data(callback, state)
    if data is None:
        return
    selection_mode = str(data.get("text_offer_inference_mode") or "model")
    if selection_mode not in {"model", "edit"}:
        await answer_callback_query_via_runtime(
            callback,
            "این انتخاب دیگر معتبر نیست.",
            show_alert=True,
        )
        return
    candidates = data.get(
        "text_offer_inference_edit_candidates"
        if selection_mode == "edit"
        else "text_offer_inference_candidates"
    )
    draft = data.get("text_offer_inference_draft")
    decision_key = str(data.get("text_offer_inference_decision_key") or "").strip()
    if not isinstance(candidates, list) or not isinstance(draft, Mapping) or not decision_key:
        await edit_callback_message_via_runtime(callback, user, "❌ این انتخاب دیگر معتبر نیست. لفظ را دوباره ثبت کنید.")
        await state.clear()
        await answer_callback_query_via_runtime(callback)
        return
    selected = None
    for item in candidates:
        if not isinstance(item, Mapping):
            continue
        try:
            candidate_id = int(item.get("commodity_id") or 0)
        except (TypeError, ValueError):
            continue
        if candidate_id == int(callback_data.commodity_id):
            selected = item
            break
    if selected is None:
        await answer_callback_query_via_runtime(callback, "این گزینه معتبر نیست.", show_alert=True)
        return
    result = SimpleNamespace(
        **dict(draft),
        commodity_id=int(selected["commodity_id"]),
        commodity_name=str(selected["commodity_name"]),
        commodity_resolution=("EXPLICIT" if selection_mode == "edit" else "INFERRED"),
    )
    await _show_text_offer_preview(
        callback.message,
        state,
        user,
        result,
        edit_response=True,
        inference_selection=(
            None
            if selection_mode == "edit"
            else {
                "decision_key": decision_key,
                "selected_commodity_id": int(selected["commodity_id"]),
            }
        ),
    )
    await answer_callback_query_via_runtime(callback)


@router.callback_query(
    Trade.awaiting_text_inference_choice,
    TextOfferActionCallback.filter(F.action == "confirm_commodity"),
)
async def handle_text_offer_inference_suggestion_confirm(
    callback: types.CallbackQuery,
    state: FSMContext,
    user: Optional[User],
):
    """Confirm the sole model suggestion before entering publish preview."""

    if not user:
        await answer_callback_query_via_runtime(callback)
        return
    data = await _current_text_offer_inference_data(callback, state)
    if data is None:
        return
    candidates = data.get("text_offer_inference_candidates")
    draft = data.get("text_offer_inference_draft")
    decision_key = str(data.get("text_offer_inference_decision_key") or "").strip()
    selection_mode = str(data.get("text_offer_inference_mode") or "model")
    if (
        selection_mode != "model"
        or not isinstance(candidates, list)
        or len(candidates) != 1
        or not isinstance(draft, Mapping)
        or not decision_key
    ):
        await answer_callback_query_via_runtime(
            callback,
            "این پیشنهاد دیگر معتبر نیست.",
            show_alert=True,
        )
        return
    selected = candidates[0]
    result = SimpleNamespace(
        **dict(draft),
        commodity_id=int(selected["commodity_id"]),
        commodity_name=str(selected["commodity_name"]),
        commodity_resolution="INFERRED",
    )
    await _show_text_offer_preview(
        callback.message,
        state,
        user,
        result,
        edit_response=True,
        inference_selection={
            "decision_key": decision_key,
            "selected_commodity_id": int(selected["commodity_id"]),
        },
    )
    await answer_callback_query_via_runtime(callback)


@router.callback_query(
    Trade.awaiting_text_inference_choice,
    TextOfferActionCallback.filter(F.action == "edit_commodity"),
)
@router.callback_query(
    Trade.awaiting_text_confirm,
    TextOfferActionCallback.filter(F.action == "edit_commodity"),
)
async def handle_text_offer_inference_suggestion_edit(
    callback: types.CallbackQuery,
    state: FSMContext,
    user: Optional[User],
):
    """Show explicit nearby same-family alternatives for a unique suggestion."""

    if not user:
        await answer_callback_query_via_runtime(callback)
        return
    data = await _current_text_offer_inference_data(callback, state)
    if data is None:
        return
    candidates = data.get("text_offer_inference_edit_candidates")
    model_candidates = data.get("text_offer_inference_candidates")
    selection_mode = str(data.get("text_offer_inference_mode") or "model")
    if (
        selection_mode != "model"
        or not isinstance(model_candidates, list)
        or len(model_candidates) != 1
        or not isinstance(candidates, list)
        or not candidates
    ):
        await answer_callback_query_via_runtime(
            callback,
            "گزینهٔ دیگری در دسترس نیست.",
            show_alert=True,
        )
        return
    state_update: dict[str, object] = {"text_offer_inference_mode": "edit"}
    message_id = getattr(getattr(callback, "message", None), "message_id", None)
    if isinstance(message_id, int) and not isinstance(message_id, bool):
        state_update["text_offer_inference_message_id"] = message_id
    await state.update_data(**state_update)
    await state.set_state(Trade.awaiting_text_inference_choice)
    await answer_callback_query_via_runtime(callback)
    keyboard = InlineKeyboardMarkup(inline_keyboard=[
        *[
            [
                InlineKeyboardButton(
                    text=str(item["commodity_name"]),
                    callback_data=TextOfferInferenceCandidateCallback(
                        commodity_id=int(item["commodity_id"])
                    ).pack(),
                )
            ]
            for item in candidates
            if isinstance(item, Mapping)
        ],
        [
            InlineKeyboardButton(
                text="❌ انصراف",
                callback_data=TextOfferActionCallback(action="cancel").pack(),
            )
        ],
    ])
    await edit_callback_message_via_runtime(
        callback,
        user,
        "کالای درست را از گزینه‌های نزدیک به قیمت لفظ انتخاب کنید.",
        reply_markup=keyboard,
    )


@router.callback_query(
    Trade.awaiting_text_inference_choice,
    TextOfferActionCallback.filter(F.action == "cancel"),
)
async def handle_text_offer_inference_choice_cancel(
    callback: types.CallbackQuery,
    state: FSMContext,
    user: Optional[User],
):
    await state.clear()
    await answer_callback_query_via_runtime(callback)
    if user:
        await edit_callback_message_via_runtime(callback, user, "❌ لفظ لغو شد.")


@router.callback_query(Trade.awaiting_text_confirm, TextOfferActionCallback.filter(F.action == "confirm"))
async def handle_text_offer_confirm(callback: types.CallbackQuery, state: FSMContext, user: Optional[User], bot: Bot):
    """تایید و ارسال لفظ متنی به کانال (از لاجیک مشترک handle_trade_confirm استفاده می‌کند)"""
    if await _reject_stale_text_offer_callback(callback, state):
        return

    from core.utils import check_user_limits as runtime_check_user_limits
    from core.utils import to_jalali_str as runtime_to_jalali_str

    await _handle_trade_confirm_core(
        callback,
        state,
        user,
        bot,
        check_user_limits_fn=runtime_check_user_limits,
        to_jalali_str_fn=runtime_to_jalali_str,
        success_message_text="✅ لفظ شما با موفقیت در کانال منتشر شد!",
        unexpected_error_prefix="❌ خطا در ارسال به کانال",
        warning_confirm_callback_data=TextOfferActionCallback(action="confirm_warning").pack(),
        cancel_callback_data=TextOfferActionCallback(action="cancel").pack(),
    )


@router.callback_query(Trade.awaiting_text_confirm, TextOfferActionCallback.filter(F.action == "confirm_warning"))
async def handle_text_offer_warning_confirm(callback: types.CallbackQuery, state: FSMContext, user: Optional[User], bot: Bot):
    if await _reject_stale_text_offer_callback(callback, state):
        return

    from core.utils import check_user_limits as runtime_check_user_limits
    from core.utils import to_jalali_str as runtime_to_jalali_str

    await _handle_trade_confirm_core(
        callback,
        state,
        user,
        bot,
        check_user_limits_fn=runtime_check_user_limits,
        to_jalali_str_fn=runtime_to_jalali_str,
        success_message_text="✅ لفظ شما با موفقیت در کانال منتشر شد!",
        unexpected_error_prefix="❌ خطا در ارسال به کانال",
        warning_confirm_callback_data=TextOfferActionCallback(action="confirm_warning").pack(),
        cancel_callback_data=TextOfferActionCallback(action="cancel").pack(),
        warning_acknowledged=True,
    )


@router.callback_query(Trade.awaiting_text_confirm, TextOfferActionCallback.filter(F.action == "cancel"))
async def handle_text_offer_cancel(callback: types.CallbackQuery, state: FSMContext, user: Optional[User]):
    """انصراف از لفظ متنی"""
    if await _reject_stale_text_offer_callback(callback, state):
        return

    await edit_callback_message_via_runtime(callback, user, "❌ لفظ لغو شد.")
    await state.clear()
    await answer_callback_query_via_runtime(callback)


@router.callback_query(TradeTypeCallback.filter())
@router.callback_query(TradeSettlementCallback.filter())
@router.callback_query(CommodityCallback.filter())
@router.callback_query(PageCallback.filter())
@router.callback_query(QuantityCallback.filter())
@router.callback_query(LotTypeCallback.filter())
@router.callback_query(AcceptLotsCallback.filter())
@router.callback_query(TradeActionCallback.filter())
@router.callback_query(SkipNotesCallback.filter())
@router.callback_query(TextOfferActionCallback.filter())
@router.callback_query(TextOfferInferenceCandidateCallback.filter())
@router.callback_query(TradeWizardActionCallback.filter())
@router.callback_query(TradeWizardEditCallback.filter())
async def handle_stale_trade_creation_callback(
    callback: types.CallbackQuery,
    state: FSMContext,
    user: Optional[User],
):
    """Acknowledge stale offer-builder buttons without changing current state."""
    callback_received_at = utc_now()
    if not user:
        await _answer_stale_trade_creation_callback(
            callback,
            received_at=callback_received_at,
        )
        return

    callback_prefix = str(callback.data or "").partition(":")[0] or None
    logger.info(
        "Rejected stale trade creation callback",
        extra={
            "event": "telegram.offer_fsm_stale_callback",
            "callback_prefix": callback_prefix,
            "trade_state": await state.get_state(),
            "user_id": user.id,
        },
    )
    await _answer_stale_trade_creation_callback(
        callback,
        received_at=callback_received_at,
        text=STALE_TRADE_CREATION_CALLBACK_TEXT,
        show_alert=True,
    )
