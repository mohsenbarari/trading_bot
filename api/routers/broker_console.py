"""Broker console API for multi-tenant storefront operators (*.talahub.net)."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime
from decimal import Decimal
import logging

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, UploadFile
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from api.deps import get_current_user
from core.config import settings
from core.db import get_db
from core.services.broker_storefront_customer_ops import (
    build_console_commodity_live_rows,
)
from core.services.broker_storefront_media import (
    MAX_LOGO_UPLOAD_BYTES,
    MAX_RECEIPT_UPLOAD_BYTES,
    resolve_contained_storefront_file,
    safe_remove_storefront_file,
    save_storefront_logo_images,
    save_storefront_receipt_image,
)
from core.services.broker_storefront_ops import (
    decide_broker_order,
    delete_storefront_commodity,
    ensure_default_storefront_commodities,
    ensure_storefront_customer_exists,
    get_storefront_receipt_message,
    is_auto_priced_storefront_commodity,
    list_broker_chat_messages,
    list_broker_chat_threads,
    list_broker_customers,
    list_broker_orders,
    list_storefront_catalog_commodities,
    list_storefront_commodities,
    lock_owned_storefront,
    send_broker_chat_reply,
    update_broker_customer,
    upsert_storefront_commodity,
)
from core.services.broker_storefront_schedule import (
    build_settlement_calendar,
    evaluate_storefront_trading_status,
)
from core.services.broker_storefront_service import (
    SUBDOMAIN_LOCKED_WITH_CUSTOMERS_MESSAGE,
    BrokerStorefrontError,
    _configured_base_domain,
    build_storefront_url,
    check_subdomain_availability,
    check_user_storefront_eligibility,
    count_active_storefront_customers,
    create_broker_customer,
    create_broker_storefront,
    get_storefront_by_owner,
    soft_delete_broker_customer,
    update_broker_storefront,
)
from core.broker_order_expiry import publish_storefront_realtime_event
from models.broker_storefront import (
    StorefrontPricingMode,
    StorefrontSpreadType,
)
from models.user import User

logger = logging.getLogger(__name__)

router = APIRouter()

NOT_ELIGIBLE_DETAIL = "دسترسی ساخت وب‌اپ اختصاصی برای این حساب فعال نیست."
STOREFRONT_NOT_FOUND_DETAIL = "وب‌اپ اختصاصی یافت نشد."
LOGO_URL = "/api/broker-console/storefront/logo"
NO_STORE_CACHE_HEADERS = {
    "Cache-Control": "private, no-store",
    "X-Content-Type-Options": "nosniff",
}


# ---------------------------------------------------------------- schemas


class EligibilityResponse(BaseModel):
    eligible: bool
    reason_code: str | None = None
    has_storefront: bool
    base_domain: str
    subdomain_lock_message: str | None = None


class SubdomainCheckResponse(BaseModel):
    normalized: str
    full_url: str | None = None
    valid: bool
    available: bool
    reason_code: str | None = None
    message: str | None = None


class StorefrontResponse(BaseModel):
    id: int
    subdomain: str
    full_url: str
    brand_name: str
    primary_color: str
    contact_phone: str | None = None
    contact_address: str | None = None
    welcome_note: str | None = None
    is_active: bool
    is_trading_open: bool
    order_approval_mode: str
    order_timeout_seconds: int
    default_commission_rate: float
    default_commissions_toman: dict[str, int] = Field(default_factory=dict)
    trading_schedule_enabled: bool = False
    trading_days: str = "sat,sun,mon,tue,wed,thu"
    trading_open_time: str | None = None
    trading_close_time: str | None = None
    cash_cutoff_time: str | None = None
    tomorrow_weekday_override: str | None = None
    tomorrow_date_override: str | None = None
    day_after_weekday_override: str | None = None
    day_after_date_override: str | None = None
    market_header_message: str | None = None
    entry_notice_message: str | None = None
    effective_trading_open: bool = False
    trading_status: dict = Field(default_factory=dict)
    settlement_calendar: dict = Field(default_factory=dict)
    version_id: int
    has_logo: bool
    logo_url: str | None = None
    active_customer_count: int
    subdomain_locked: bool
    subdomain_lock_message: str | None = None


class StorefrontCreateRequest(BaseModel):
    subdomain: str
    brand_name: str
    primary_color: str | None = None
    contact_phone: str | None = None
    contact_address: str | None = None
    welcome_note: str | None = None


class StorefrontUpdateRequest(BaseModel):
    subdomain: str | None = None
    brand_name: str | None = None
    primary_color: str | None = None
    contact_phone: str | None = None
    contact_address: str | None = None
    welcome_note: str | None = None
    is_trading_open: bool | None = None
    order_approval_mode: str | None = None
    order_timeout_seconds: int | None = None
    default_commission_rate: Decimal | None = None
    default_commissions_toman: dict[str, int | None] | None = None
    trading_schedule_enabled: bool | None = None
    trading_days: str | None = None
    trading_open_time: str | None = None
    trading_close_time: str | None = None
    cash_cutoff_time: str | None = None
    tomorrow_weekday_override: str | None = None
    tomorrow_date_override: str | None = None
    day_after_weekday_override: str | None = None
    day_after_date_override: str | None = None
    market_header_message: str | None = None
    entry_notice_message: str | None = None


class CommodityUpsertRequest(BaseModel):
    display_name: str | None = None
    display_order: int = 0
    is_enabled: bool = True
    pricing_mode: StorefrontPricingMode = StorefrontPricingMode.AUTO_MARKET
    spread_type: StorefrontSpreadType = StorefrontSpreadType.FIXED_TOMAN
    buy_spread_value: Decimal = Decimal("0")
    sell_spread_value: Decimal = Decimal("0")
    manual_buy_price_toman: int | None = None
    manual_sell_price_toman: int | None = None
    min_quantity: Decimal | None = None
    max_quantity: Decimal | None = None
    default_commission_toman: int | None = None
    settlement_prices_toman: (
        dict[str, dict[str, int | None] | None] | None
    ) = None


class CommodityLiveRowResponse(BaseModel):
    settlement_type: str
    title: str
    label: str | None = None
    buy_price_toman: int | None = None
    sell_price_toman: int | None = None
    buy_available: bool = False
    sell_available: bool = False
    pricing_source: str = "unavailable"
    pricing_regime: str = "unavailable"
    auto_buy_price_toman: int | None = None
    auto_sell_price_toman: int | None = None
    manual_buy_price_toman: int | None = None
    manual_sell_price_toman: int | None = None
    is_manual_override: bool = False
    is_visible_to_customers: bool = True


class CommodityResponse(BaseModel):
    id: int
    storefront_id: int
    commodity_id: int
    commodity_name: str | None = None
    display_name: str | None = None
    display_order: int
    is_enabled: bool
    pricing_mode: str
    spread_type: str
    buy_spread_value: float
    sell_spread_value: float
    manual_buy_price_toman: int | None = None
    manual_sell_price_toman: int | None = None
    min_quantity: float | None = None
    max_quantity: float | None = None
    default_commission_toman: int = 0
    has_auto_pricing: bool = True
    settlement_prices_toman: dict[str, dict[str, int]] = Field(default_factory=dict)
    live_rows: list[CommodityLiveRowResponse] = Field(default_factory=list)


class CommodityCatalogItemResponse(BaseModel):
    id: int
    name: str
    has_auto_pricing: bool = True


class CustomerCreateRequest(BaseModel):
    full_name: str
    mobile_number: str
    commission_rate: Decimal | None = None
    commodity_commissions_toman: dict[str, int | None] | None = None
    min_trade_quantity: Decimal | None = None
    max_trade_quantity: Decimal | None = None
    max_daily_trades: int | None = None
    notes: str | None = None
    custom_market_header_message: str | None = None
    custom_entry_notice_message: str | None = None


class CustomerUpdateRequest(BaseModel):
    full_name: str | None = None
    commission_rate: Decimal | None = None
    commodity_commissions_toman: dict[str, int | None] | None = None
    min_trade_quantity: Decimal | None = None
    max_trade_quantity: Decimal | None = None
    max_daily_trades: int | None = None
    is_active: bool | None = None
    trading_restricted_until: datetime | None = None
    notes: str | None = None
    custom_market_header_message: str | None = None
    custom_entry_notice_message: str | None = None


class CustomerResponse(BaseModel):
    id: int
    storefront_id: int
    full_name: str
    mobile_number: str
    normalized_mobile_number: str
    commission_rate: float | None = None
    commodity_commissions_toman: dict[str, int] = Field(default_factory=dict)
    min_trade_quantity: float | None = None
    max_trade_quantity: float | None = None
    max_daily_trades: int | None = None
    is_active: bool
    trading_restricted_until: datetime | None = None
    notes: str | None = None
    custom_market_header_message: str | None = None
    custom_entry_notice_message: str | None = None
    created_at: datetime | None = None


class CustomerDeleteResponse(BaseModel):
    deleted: bool
    remaining_customer_count: int
    subdomain_locked: bool
    subdomain_lock_message: str | None = None


class OrderResponse(BaseModel):
    id: int
    order_public_id: str
    storefront_id: int
    broker_customer_id: int
    customer_name: str | None = None
    customer_mobile: str | None = None
    commodity_id: int
    commodity_name_snapshot: str
    side: str
    quantity: float
    base_reference_price_toman: int
    quoted_price_toman: int
    commission_rate_snapshot: float
    commission_amount_toman_snapshot: int = 0
    settlement_type: str = "cash"
    settlement_label_snapshot: str | None = None
    total_amount_toman: int
    status: str
    customer_note: str | None = None
    rejection_reason: str | None = None
    expires_at: datetime | None = None
    decided_at: datetime | None = None
    decided_by_user_id: int | None = None
    version_id: int
    created_at: datetime | None = None


class OrderRejectRequest(BaseModel):
    reason: str | None = Field(default=None, max_length=300)


class ChatThreadResponse(BaseModel):
    customer_id: int
    customer_name: str
    mobile_number: str | None = None
    last_message_text: str | None = None
    has_receipt: bool
    last_message_at: datetime | None = None
    unread_count: int


class ChatMessageResponse(BaseModel):
    id: int
    storefront_id: int
    broker_customer_id: int
    sender_role: str
    sender_user_id: int | None = None
    related_order_id: int | None = None
    text: str | None = None
    receipt_file_id: str | None = None
    receipt_mime_type: str | None = None
    receipt_size_bytes: int | None = None
    is_read_by_broker: bool
    is_read_by_customer: bool
    created_at: datetime | None = None


class DeletedResponse(BaseModel):
    deleted: bool


# -------------------------------------------------------------- dependencies


async def get_eligible_broker_user(
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> User:
    eligible, reason_code = await check_user_storefront_eligibility(db, current_user)
    if not eligible:
        raise HTTPException(
            status_code=403,
            detail=NOT_ELIGIBLE_DETAIL,
            headers={"X-Error-Code": reason_code or "storefront_forbidden"},
        )
    return current_user


def _raise_http_for_storefront_error(exc: BrokerStorefrontError) -> None:
    raise HTTPException(
        status_code=exc.status_code,
        detail=exc.detail,
        headers={"X-Error-Code": exc.code},
    )


def _publish_board_updated(storefront_id: int) -> None:
    try:
        publish_storefront_realtime_event(
            int(storefront_id),
            None,
            "broker_storefront:board_updated",
            {},
        )
    except Exception:
        logger.debug(
            "Failed to publish storefront board_updated event",
            exc_info=True,
            extra={"storefront_id": storefront_id},
        )


async def _require_owned_storefront(db: AsyncSession, user: User):
    storefront = await get_storefront_by_owner(db, int(user.id))
    if storefront is None:
        raise HTTPException(
            status_code=404,
            detail=STOREFRONT_NOT_FOUND_DETAIL,
            headers={"X-Error-Code": "storefront_not_found"},
        )
    return storefront


# -------------------------------------------------------------- serializers


def _decimal_to_float(value) -> float | None:
    if value is None:
        return None
    return float(value)


def _enum_value(value) -> str | None:
    if value is None:
        return None
    return str(getattr(value, "value", value))


def _iso_or_none(value):
    if value is None:
        return None
    return value.isoformat() if hasattr(value, "isoformat") else value


async def _storefront_payload(db: AsyncSession, storefront) -> dict:
    active_customer_count = await count_active_storefront_customers(db, storefront.id)
    subdomain_locked = active_customer_count > 0
    has_logo = bool(getattr(storefront, "logo_file_path", None))
    trading_status = evaluate_storefront_trading_status(storefront)
    settlement_calendar = build_settlement_calendar(storefront)
    return {
        "id": int(storefront.id),
        "subdomain": storefront.subdomain,
        "full_url": build_storefront_url(storefront.subdomain),
        "brand_name": storefront.brand_name,
        "primary_color": storefront.primary_color,
        "contact_phone": storefront.contact_phone,
        "contact_address": storefront.contact_address,
        "welcome_note": storefront.welcome_note,
        "is_active": bool(storefront.is_active),
        "is_trading_open": bool(storefront.is_trading_open),
        "effective_trading_open": trading_status["is_open"],
        "trading_status": trading_status,
        "settlement_calendar": settlement_calendar,
        "order_approval_mode": _enum_value(storefront.order_approval_mode),
        "order_timeout_seconds": int(storefront.order_timeout_seconds),
        "default_commission_rate": float(storefront.default_commission_rate or 0),
        "default_commissions_toman": dict(
            getattr(storefront, "default_commissions_toman", None) or {}
        ),
        "trading_schedule_enabled": bool(
            getattr(storefront, "trading_schedule_enabled", False)
        ),
        "trading_days": str(
            getattr(storefront, "trading_days", "sat,sun,mon,tue,wed,thu")
            or "sat,sun,mon,tue,wed,thu"
        ),
        "trading_open_time": getattr(storefront, "trading_open_time", None),
        "trading_close_time": getattr(storefront, "trading_close_time", None),
        "cash_cutoff_time": getattr(storefront, "cash_cutoff_time", None),
        "tomorrow_weekday_override": getattr(
            storefront, "tomorrow_weekday_override", None
        ),
        "tomorrow_date_override": getattr(storefront, "tomorrow_date_override", None),
        "day_after_weekday_override": getattr(
            storefront, "day_after_weekday_override", None
        ),
        "day_after_date_override": getattr(
            storefront, "day_after_date_override", None
        ),
        "market_header_message": getattr(storefront, "market_header_message", None),
        "entry_notice_message": getattr(storefront, "entry_notice_message", None),
        "version_id": int(storefront.version_id or 1),
        "has_logo": has_logo,
        "logo_url": LOGO_URL if has_logo else None,
        "active_customer_count": active_customer_count,
        "subdomain_locked": subdomain_locked,
        "subdomain_lock_message": SUBDOMAIN_LOCKED_WITH_CUSTOMERS_MESSAGE if subdomain_locked else None,
    }


def _default_commission_toman_for(storefront, commodity_id: int) -> int:
    raw_map = getattr(storefront, "default_commissions_toman", None)
    if not isinstance(raw_map, Mapping) or isinstance(commodity_id, bool):
        return 0
    try:
        key_int = int(commodity_id)
    except (TypeError, ValueError):
        return 0
    for key in (str(key_int), key_int):
        if key in raw_map:
            value = raw_map[key]
            if isinstance(value, bool) or value is None:
                return 0
            try:
                parsed = int(value)
            except (TypeError, ValueError):
                return 0
            return parsed if parsed >= 0 else 0
    return 0


def _serialize_settlement_prices_toman(raw_value) -> dict[str, dict[str, int]]:
    if not isinstance(raw_value, Mapping):
        return {}
    serialized: dict[str, dict[str, int]] = {}
    for key in ("cash", "tomorrow", "day_after"):
        entry = raw_value.get(key)
        if not isinstance(entry, Mapping):
            continue
        raw_buy = entry.get("buy_toman")
        raw_sell = entry.get("sell_toman")
        if (
            raw_buy is None
            or raw_sell is None
            or isinstance(raw_buy, bool)
            or isinstance(raw_sell, bool)
        ):
            continue
        try:
            buy_toman = int(raw_buy)
            sell_toman = int(raw_sell)
        except (TypeError, ValueError):
            continue
        if buy_toman <= 0 or sell_toman <= 0:
            continue
        serialized[key] = {"buy_toman": buy_toman, "sell_toman": sell_toman}
    return serialized


def _serialize_commodity(
    row,
    live_rows: list[dict] | None = None,
    default_commission_toman: int = 0,
) -> dict:
    commodity = row.__dict__.get("commodity") if hasattr(row, "__dict__") else getattr(row, "commodity", None)
    commodity_name = getattr(commodity, "name", None)
    return {
        "id": int(row.id),
        "storefront_id": int(row.storefront_id),
        "commodity_id": int(row.commodity_id),
        "commodity_name": commodity_name,
        "display_name": row.display_name,
        "display_order": int(row.display_order or 0),
        "is_enabled": bool(row.is_enabled),
        "pricing_mode": _enum_value(row.pricing_mode),
        "spread_type": _enum_value(row.spread_type),
        "buy_spread_value": float(row.buy_spread_value or 0),
        "sell_spread_value": float(row.sell_spread_value or 0),
        "manual_buy_price_toman": row.manual_buy_price_toman,
        "manual_sell_price_toman": row.manual_sell_price_toman,
        "min_quantity": _decimal_to_float(row.min_quantity),
        "max_quantity": _decimal_to_float(row.max_quantity),
        "default_commission_toman": int(default_commission_toman or 0),
        "has_auto_pricing": is_auto_priced_storefront_commodity(commodity_name),
        "settlement_prices_toman": _serialize_settlement_prices_toman(
            getattr(row, "settlement_prices_toman", None)
        ),
        "live_rows": list(live_rows or []),
    }


def _serialize_customer(customer) -> dict:
    return {
        "id": int(customer.id),
        "storefront_id": int(customer.storefront_id),
        "full_name": customer.full_name,
        "mobile_number": customer.mobile_number,
        "normalized_mobile_number": customer.normalized_mobile_number,
        "commission_rate": _decimal_to_float(customer.commission_rate),
        "commodity_commissions_toman": dict(
            getattr(customer, "commodity_commissions_toman", None) or {}
        ),
        "min_trade_quantity": _decimal_to_float(customer.min_trade_quantity),
        "max_trade_quantity": _decimal_to_float(customer.max_trade_quantity),
        "max_daily_trades": customer.max_daily_trades,
        "is_active": bool(customer.is_active),
        "trading_restricted_until": customer.trading_restricted_until,
        "notes": customer.notes,
        "custom_market_header_message": getattr(
            customer, "custom_market_header_message", None
        ),
        "custom_entry_notice_message": getattr(
            customer, "custom_entry_notice_message", None
        ),
        "created_at": getattr(customer, "created_at", None),
    }


def _serialize_order(order) -> dict:
    customer = order.__dict__.get("broker_customer") if hasattr(order, "__dict__") else getattr(order, "broker_customer", None)
    return {
        "id": int(order.id),
        "order_public_id": order.order_public_id,
        "storefront_id": int(order.storefront_id),
        "broker_customer_id": int(order.broker_customer_id),
        "customer_name": getattr(customer, "full_name", None),
        "customer_mobile": getattr(customer, "normalized_mobile_number", None),
        "commodity_id": int(order.commodity_id),
        "commodity_name_snapshot": order.commodity_name_snapshot,
        "side": _enum_value(order.side),
        "quantity": float(order.quantity),
        "base_reference_price_toman": int(order.base_reference_price_toman),
        "quoted_price_toman": int(order.quoted_price_toman),
        "commission_rate_snapshot": float(order.commission_rate_snapshot or 0),
        "commission_amount_toman_snapshot": int(
            getattr(order, "commission_amount_toman_snapshot", 0) or 0
        ),
        "settlement_type": str(getattr(order, "settlement_type", "cash") or "cash"),
        "settlement_label_snapshot": getattr(order, "settlement_label_snapshot", None),
        "total_amount_toman": int(order.total_amount_toman),
        "status": _enum_value(order.status),
        "customer_note": order.customer_note,
        "rejection_reason": order.rejection_reason,
        "expires_at": _iso_or_none(order.expires_at),
        "decided_at": _iso_or_none(order.decided_at),
        "decided_by_user_id": order.decided_by_user_id,
        "version_id": int(order.version_id or 1),
        "created_at": _iso_or_none(getattr(order, "created_at", None)),
    }


def _serialize_chat_message(message) -> dict:
    return {
        "id": int(message.id),
        "storefront_id": int(message.storefront_id),
        "broker_customer_id": int(message.broker_customer_id),
        "sender_role": _enum_value(message.sender_role),
        "sender_user_id": message.sender_user_id,
        "related_order_id": message.related_order_id,
        "text": message.text,
        "receipt_file_id": message.receipt_file_id,
        "receipt_mime_type": message.receipt_mime_type,
        "receipt_size_bytes": message.receipt_size_bytes,
        "is_read_by_broker": bool(message.is_read_by_broker),
        "is_read_by_customer": bool(message.is_read_by_customer),
        "created_at": _iso_or_none(getattr(message, "created_at", None)),
    }


# -------------------------------------------------------------- storefront


@router.get("/eligibility", response_model=EligibilityResponse)
async def get_eligibility(
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    eligible, reason_code = await check_user_storefront_eligibility(db, current_user)
    storefront = await get_storefront_by_owner(db, int(current_user.id))
    subdomain_lock_message = None
    if storefront is not None:
        if await count_active_storefront_customers(db, storefront.id) > 0:
            subdomain_lock_message = SUBDOMAIN_LOCKED_WITH_CUSTOMERS_MESSAGE
    return {
        "eligible": eligible,
        "reason_code": reason_code,
        "has_storefront": storefront is not None,
        "base_domain": _configured_base_domain(),
        "subdomain_lock_message": subdomain_lock_message,
    }


@router.get("/subdomain-check", response_model=SubdomainCheckResponse)
async def check_subdomain(
    slug: str = Query(...),
    current_user: User = Depends(get_eligible_broker_user),
    db: AsyncSession = Depends(get_db),
):
    own_storefront = await get_storefront_by_owner(db, int(current_user.id))
    result = await check_subdomain_availability(
        db,
        slug,
        exclude_storefront_id=int(own_storefront.id) if own_storefront is not None else None,
    )
    return {
        "normalized": result.normalized,
        "full_url": result.full_url,
        "valid": result.valid,
        "available": result.available,
        "reason_code": result.reason_code,
        "message": result.message,
    }


@router.get("/storefront", response_model=StorefrontResponse)
async def get_storefront(
    current_user: User = Depends(get_eligible_broker_user),
    db: AsyncSession = Depends(get_db),
):
    storefront = await _require_owned_storefront(db, current_user)
    return await _storefront_payload(db, storefront)


@router.post("/storefront", response_model=StorefrontResponse, status_code=201)
async def create_storefront(
    payload: StorefrontCreateRequest,
    current_user: User = Depends(get_eligible_broker_user),
    db: AsyncSession = Depends(get_db),
):
    try:
        storefront = await create_broker_storefront(
            db,
            owner_user=current_user,
            subdomain=payload.subdomain,
            brand_name=payload.brand_name,
            primary_color=payload.primary_color,
            contact_phone=payload.contact_phone,
            contact_address=payload.contact_address,
            welcome_note=payload.welcome_note,
        )
        await ensure_default_storefront_commodities(
            db, storefront_id=int(storefront.id)
        )
        await db.commit()
    except BrokerStorefrontError as exc:
        await db.rollback()
        _raise_http_for_storefront_error(exc)
    return await _storefront_payload(db, storefront)


@router.patch("/storefront", response_model=StorefrontResponse)
async def patch_storefront(
    payload: StorefrontUpdateRequest,
    current_user: User = Depends(get_eligible_broker_user),
    db: AsyncSession = Depends(get_db),
):
    storefront = await _require_owned_storefront(db, current_user)
    updates = payload.model_dump(exclude_unset=True)
    try:
        updated = await update_broker_storefront(
            db,
            storefront_id=storefront.id,
            owner_user_id=int(current_user.id),
            **updates,
        )
        await db.commit()
    except BrokerStorefrontError as exc:
        await db.rollback()
        _raise_http_for_storefront_error(exc)
    _publish_board_updated(int(updated.id))
    return await _storefront_payload(db, updated)


@router.post("/storefront/logo", response_model=StorefrontResponse)
async def upload_storefront_logo(
    file: UploadFile = File(...),
    current_user: User = Depends(get_eligible_broker_user),
    db: AsyncSession = Depends(get_db),
):
    storefront = await _require_owned_storefront(db, current_user)
    try:
        storefront = await lock_owned_storefront(
            db,
            storefront_id=int(storefront.id),
            owner_user_id=int(current_user.id),
        )
    except BrokerStorefrontError as exc:
        await db.rollback()
        _raise_http_for_storefront_error(exc)

    # Read at most one byte over the limit so an oversized upload fails fast
    # without buffering the whole body into memory.
    raw_bytes = await file.read(MAX_LOGO_UPLOAD_BYTES + 1)
    if raw_bytes is None or len(raw_bytes) > MAX_LOGO_UPLOAD_BYTES:
        await db.rollback()
        raise HTTPException(
            status_code=400,
            detail="حجم فایل لوگو بیش از حد مجاز (۵ مگابایت) است.",
            headers={"X-Error-Code": "invalid_logo_image"},
        )

    try:
        new_paths = save_storefront_logo_images(
            int(storefront.id),
            raw_bytes,
            primary_color=getattr(storefront, "primary_color", None),
        )
    except BrokerStorefrontError as exc:
        await db.rollback()
        _raise_http_for_storefront_error(exc)

    old_paths = (
        getattr(storefront, "logo_file_path", None),
        getattr(storefront, "icon_192_file_path", None),
        getattr(storefront, "icon_512_file_path", None),
    )
    storefront.logo_file_path = new_paths.logo_file_path
    storefront.icon_192_file_path = new_paths.icon_192_file_path
    storefront.icon_512_file_path = new_paths.icon_512_file_path
    storefront.version_id = max(int(getattr(storefront, "version_id", 1) or 1), 1) + 1
    try:
        await db.commit()
    except Exception:
        await db.rollback()
        for new_path in (
            new_paths.logo_file_path,
            new_paths.icon_192_file_path,
            new_paths.icon_512_file_path,
        ):
            safe_remove_storefront_file(new_path, expected_subdir="logos")
        raise

    for old_path in old_paths:
        safe_remove_storefront_file(old_path, expected_subdir="logos")
    return await _storefront_payload(db, storefront)


@router.delete("/storefront/logo", response_model=StorefrontResponse)
async def delete_storefront_logo(
    current_user: User = Depends(get_eligible_broker_user),
    db: AsyncSession = Depends(get_db),
):
    storefront = await _require_owned_storefront(db, current_user)
    try:
        storefront = await lock_owned_storefront(
            db,
            storefront_id=int(storefront.id),
            owner_user_id=int(current_user.id),
        )
    except BrokerStorefrontError as exc:
        await db.rollback()
        _raise_http_for_storefront_error(exc)
    old_paths = (
        getattr(storefront, "logo_file_path", None),
        getattr(storefront, "icon_192_file_path", None),
        getattr(storefront, "icon_512_file_path", None),
    )
    storefront.logo_file_path = None
    storefront.icon_192_file_path = None
    storefront.icon_512_file_path = None
    storefront.version_id = max(int(getattr(storefront, "version_id", 1) or 1), 1) + 1
    await db.commit()
    for old_path in old_paths:
        safe_remove_storefront_file(old_path, expected_subdir="logos")
    return await _storefront_payload(db, storefront)


@router.get("/storefront/logo")
async def get_storefront_logo(
    variant: str | None = Query(default=None),
    current_user: User = Depends(get_eligible_broker_user),
    db: AsyncSession = Depends(get_db),
):
    storefront = await _require_owned_storefront(db, current_user)
    logo_path = getattr(storefront, "logo_file_path", None)
    if variant == "thumb":
        thumb_path = getattr(storefront, "icon_192_file_path", None)
        if thumb_path:
            logo_path = thumb_path
    if not logo_path:
        raise HTTPException(
            status_code=404,
            detail="فایل یافت نشد.",
            headers={"X-Error-Code": "storefront_file_not_found"},
        )
    try:
        resolved = resolve_contained_storefront_file(logo_path, expected_subdir="logos")
    except BrokerStorefrontError as exc:
        _raise_http_for_storefront_error(exc)
    return FileResponse(resolved, media_type="image/png", headers=NO_STORE_CACHE_HEADERS)


# -------------------------------------------------------------- commodities


@router.get("/commodities/catalog", response_model=list[CommodityCatalogItemResponse])
async def get_commodity_catalog(
    current_user: User = Depends(get_eligible_broker_user),
    db: AsyncSession = Depends(get_db),
):
    commodities = await list_storefront_catalog_commodities(db)
    return [
        {
            "id": int(commodity.id),
            "name": commodity.name,
            "has_auto_pricing": is_auto_priced_storefront_commodity(
                getattr(commodity, "name", None)
            ),
        }
        for commodity in commodities
    ]


@router.get("/commodities", response_model=list[CommodityResponse])
async def get_storefront_commodities(
    current_user: User = Depends(get_eligible_broker_user),
    db: AsyncSession = Depends(get_db),
):
    storefront = await _require_owned_storefront(db, current_user)
    rows = await list_storefront_commodities(db, storefront_id=int(storefront.id))
    live_rows_by_commodity = await build_console_commodity_live_rows(
        db, storefront=storefront, configs=rows
    )
    return [
        _serialize_commodity(
            row,
            live_rows_by_commodity.get(int(row.commodity_id)),
            default_commission_toman=_default_commission_toman_for(
                storefront, int(row.commodity_id)
            ),
        )
        for row in rows
    ]


@router.post("/commodities/sync-estimator", response_model=list[CommodityResponse])
async def sync_storefront_estimator_commodities(
    current_user: User = Depends(get_eligible_broker_user),
    db: AsyncSession = Depends(get_db),
):
    storefront = await _require_owned_storefront(db, current_user)
    try:
        storefront = await lock_owned_storefront(
            db,
            storefront_id=int(storefront.id),
            owner_user_id=int(current_user.id),
        )
        rows = await ensure_default_storefront_commodities(
            db, storefront_id=int(storefront.id)
        )
        await db.commit()
    except BrokerStorefrontError as exc:
        await db.rollback()
        _raise_http_for_storefront_error(exc)
    live_rows_by_commodity = await build_console_commodity_live_rows(
        db, storefront=storefront, configs=rows
    )
    _publish_board_updated(int(storefront.id))
    return [
        _serialize_commodity(
            row,
            live_rows_by_commodity.get(int(row.commodity_id)),
            default_commission_toman=_default_commission_toman_for(
                storefront, int(row.commodity_id)
            ),
        )
        for row in rows
    ]


@router.put("/commodities/{commodity_id}", response_model=CommodityResponse)
async def put_storefront_commodity(
    commodity_id: int,
    payload: CommodityUpsertRequest,
    current_user: User = Depends(get_eligible_broker_user),
    db: AsyncSession = Depends(get_db),
):
    storefront = await _require_owned_storefront(db, current_user)
    payload_data = payload.model_dump()
    provided_fields = payload.model_fields_set
    if "default_commission_toman" not in provided_fields:
        payload_data.pop("default_commission_toman", None)
    if "settlement_prices_toman" not in provided_fields:
        payload_data.pop("settlement_prices_toman", None)
    try:
        row = await upsert_storefront_commodity(
            db,
            storefront_id=int(storefront.id),
            owner_user_id=int(current_user.id),
            commodity_id=commodity_id,
            **payload_data,
        )
        await db.commit()
    except BrokerStorefrontError as exc:
        await db.rollback()
        _raise_http_for_storefront_error(exc)
    live_rows_by_commodity = await build_console_commodity_live_rows(
        db, storefront=storefront, configs=[row]
    )
    _publish_board_updated(int(storefront.id))
    return _serialize_commodity(
        row,
        live_rows_by_commodity.get(int(row.commodity_id)),
        default_commission_toman=_default_commission_toman_for(
            storefront, int(row.commodity_id)
        ),
    )


@router.delete("/commodities/{commodity_id}", response_model=DeletedResponse)
async def remove_storefront_commodity(
    commodity_id: int,
    current_user: User = Depends(get_eligible_broker_user),
    db: AsyncSession = Depends(get_db),
):
    storefront = await _require_owned_storefront(db, current_user)
    try:
        await delete_storefront_commodity(
            db,
            storefront_id=int(storefront.id),
            owner_user_id=int(current_user.id),
            commodity_id=commodity_id,
        )
        await db.commit()
    except BrokerStorefrontError as exc:
        await db.rollback()
        _raise_http_for_storefront_error(exc)
    _publish_board_updated(int(storefront.id))
    return {"deleted": True}


# ---------------------------------------------------------------- customers


@router.get("/customers", response_model=list[CustomerResponse])
async def get_broker_customers(
    search: str | None = Query(default=None),
    include_inactive: bool = Query(default=True),
    current_user: User = Depends(get_eligible_broker_user),
    db: AsyncSession = Depends(get_db),
):
    storefront = await _require_owned_storefront(db, current_user)
    customers = await list_broker_customers(
        db,
        storefront_id=int(storefront.id),
        search=search,
        include_inactive=include_inactive,
    )
    return [_serialize_customer(customer) for customer in customers]


@router.post("/customers", response_model=CustomerResponse, status_code=201)
async def create_storefront_customer(
    payload: CustomerCreateRequest,
    current_user: User = Depends(get_eligible_broker_user),
    db: AsyncSession = Depends(get_db),
):
    storefront = await _require_owned_storefront(db, current_user)
    try:
        customer = await create_broker_customer(
            db,
            storefront_id=int(storefront.id),
            owner_user_id=int(current_user.id),
            **payload.model_dump(),
        )
        await db.commit()
    except BrokerStorefrontError as exc:
        await db.rollback()
        _raise_http_for_storefront_error(exc)
    return _serialize_customer(customer)


@router.patch("/customers/{customer_id}", response_model=CustomerResponse)
async def patch_storefront_customer(
    customer_id: int,
    payload: CustomerUpdateRequest,
    current_user: User = Depends(get_eligible_broker_user),
    db: AsyncSession = Depends(get_db),
):
    storefront = await _require_owned_storefront(db, current_user)
    updates = payload.model_dump(exclude_unset=True)
    try:
        customer = await update_broker_customer(
            db,
            storefront_id=int(storefront.id),
            owner_user_id=int(current_user.id),
            customer_id=customer_id,
            **updates,
        )
        await db.commit()
    except BrokerStorefrontError as exc:
        await db.rollback()
        _raise_http_for_storefront_error(exc)
    _publish_board_updated(int(storefront.id))
    return _serialize_customer(customer)


@router.delete("/customers/{customer_id}", response_model=CustomerDeleteResponse)
async def delete_storefront_customer(
    customer_id: int,
    current_user: User = Depends(get_eligible_broker_user),
    db: AsyncSession = Depends(get_db),
):
    storefront = await _require_owned_storefront(db, current_user)
    try:
        await soft_delete_broker_customer(
            db,
            storefront_id=int(storefront.id),
            owner_user_id=int(current_user.id),
            customer_id=customer_id,
        )
        await db.commit()
    except BrokerStorefrontError as exc:
        await db.rollback()
        _raise_http_for_storefront_error(exc)

    remaining_customer_count = await count_active_storefront_customers(db, storefront.id)
    subdomain_locked = remaining_customer_count > 0
    return {
        "deleted": True,
        "remaining_customer_count": remaining_customer_count,
        "subdomain_locked": subdomain_locked,
        "subdomain_lock_message": SUBDOMAIN_LOCKED_WITH_CUSTOMERS_MESSAGE if subdomain_locked else None,
    }


# ------------------------------------------------------------------- orders


@router.get("/orders", response_model=list[OrderResponse])
async def get_broker_orders(
    status: str | None = Query(default=None),
    customer_id: int | None = Query(default=None),
    limit: int = Query(default=50),
    offset: int = Query(default=0),
    current_user: User = Depends(get_eligible_broker_user),
    db: AsyncSession = Depends(get_db),
):
    storefront = await _require_owned_storefront(db, current_user)
    try:
        orders = await list_broker_orders(
            db,
            storefront_id=int(storefront.id),
            status=status,
            customer_id=customer_id,
            limit=limit,
            offset=offset,
        )
    except BrokerStorefrontError as exc:
        _raise_http_for_storefront_error(exc)
    return [_serialize_order(order) for order in orders]


async def _decide_order_endpoint(
    *,
    db: AsyncSession,
    current_user: User,
    order_id: int,
    approve: bool,
    rejection_reason: str | None = None,
) -> dict:
    storefront = await _require_owned_storefront(db, current_user)
    try:
        order = await decide_broker_order(
            db,
            storefront_id=int(storefront.id),
            owner_user_id=int(current_user.id),
            order_id=order_id,
            approve=approve,
            rejection_reason=rejection_reason,
        )
    except BrokerStorefrontError as exc:
        if exc.code == "order_expired":
            # Persist the EXPIRED transition before returning 409 so a later
            # approve/reject cannot observe a stale PENDING row.
            await db.commit()
        else:
            await db.rollback()
        _raise_http_for_storefront_error(exc)

    await db.commit()
    payload = _serialize_order(order)
    publish_storefront_realtime_event(
        int(storefront.id),
        int(current_user.id),
        "broker_storefront:order_updated",
        payload,
    )
    return payload


@router.post("/orders/{order_id}/approve", response_model=OrderResponse)
async def approve_broker_order(
    order_id: int,
    current_user: User = Depends(get_eligible_broker_user),
    db: AsyncSession = Depends(get_db),
):
    return await _decide_order_endpoint(
        db=db,
        current_user=current_user,
        order_id=order_id,
        approve=True,
    )


@router.post("/orders/{order_id}/reject", response_model=OrderResponse)
async def reject_broker_order(
    order_id: int,
    payload: OrderRejectRequest | None = None,
    current_user: User = Depends(get_eligible_broker_user),
    db: AsyncSession = Depends(get_db),
):
    return await _decide_order_endpoint(
        db=db,
        current_user=current_user,
        order_id=order_id,
        approve=False,
        rejection_reason=payload.reason if payload is not None else None,
    )


# --------------------------------------------------------------------- chat


@router.get("/chat/threads", response_model=list[ChatThreadResponse])
async def get_chat_threads(
    current_user: User = Depends(get_eligible_broker_user),
    db: AsyncSession = Depends(get_db),
):
    storefront = await _require_owned_storefront(db, current_user)
    return await list_broker_chat_threads(db, storefront_id=int(storefront.id))


@router.get("/chat/customers/{customer_id}/messages", response_model=list[ChatMessageResponse])
async def get_chat_messages(
    customer_id: int,
    before_id: int | None = Query(default=None),
    limit: int = Query(default=50),
    current_user: User = Depends(get_eligible_broker_user),
    db: AsyncSession = Depends(get_db),
):
    storefront = await _require_owned_storefront(db, current_user)
    try:
        messages = await list_broker_chat_messages(
            db,
            storefront_id=int(storefront.id),
            customer_id=customer_id,
            before_id=before_id,
            limit=limit,
            mark_read_by_broker=True,
        )
        await db.commit()
    except BrokerStorefrontError as exc:
        await db.rollback()
        _raise_http_for_storefront_error(exc)
    return [_serialize_chat_message(message) for message in messages]


@router.post("/chat/customers/{customer_id}/messages", response_model=ChatMessageResponse)
async def post_chat_message(
    customer_id: int,
    text: str | None = Form(default=None),
    related_order_id: int | None = Form(default=None),
    receipt: UploadFile | None = File(default=None),
    current_user: User = Depends(get_eligible_broker_user),
    db: AsyncSession = Depends(get_db),
):
    storefront = await _require_owned_storefront(db, current_user)

    # Verify customer ownership before touching disk or Pillow with an untrusted upload.
    try:
        await ensure_storefront_customer_exists(
            db,
            storefront_id=int(storefront.id),
            customer_id=int(customer_id),
        )
    except BrokerStorefrontError as exc:
        _raise_http_for_storefront_error(exc)

    if text is not None:
        if "<" in text or ">" in text or "\x00" in text:
            raise HTTPException(
                status_code=400,
                detail="متن پیام شامل کاراکتر غیرمجاز است.",
                headers={"X-Error-Code": "unsafe_chat_text"},
            )
        if len(text.strip()) > 1000:
            raise HTTPException(
                status_code=400,
                detail="حداکثر طول پیام ۱۰۰۰ کاراکتر است.",
                headers={"X-Error-Code": "chat_text_too_long"},
            )

    stored_receipt = None
    if receipt is not None:
        raw_bytes = await receipt.read(MAX_RECEIPT_UPLOAD_BYTES + 1)
        if raw_bytes is None or len(raw_bytes) > MAX_RECEIPT_UPLOAD_BYTES:
            raise HTTPException(
                status_code=400,
                detail="حجم فایل رسید بیش از حد مجاز (۸ مگابایت) است.",
                headers={"X-Error-Code": "invalid_receipt_image"},
            )
        try:
            stored_receipt = save_storefront_receipt_image(
                int(storefront.id),
                int(customer_id),
                raw_bytes,
            )
        except BrokerStorefrontError as exc:
            _raise_http_for_storefront_error(exc)

    try:
        message = await send_broker_chat_reply(
            db,
            storefront_id=int(storefront.id),
            owner_user_id=int(current_user.id),
            customer_id=customer_id,
            text=text,
            receipt_file=stored_receipt,
            related_order_id=related_order_id,
        )
    except BrokerStorefrontError as exc:
        await db.rollback()
        if stored_receipt is not None:
            safe_remove_storefront_file(stored_receipt.file_path, expected_subdir="receipts")
        _raise_http_for_storefront_error(exc)

    try:
        await db.commit()
    except Exception:
        await db.rollback()
        if stored_receipt is not None:
            safe_remove_storefront_file(stored_receipt.file_path, expected_subdir="receipts")
        raise

    payload = _serialize_chat_message(message)
    publish_storefront_realtime_event(
        int(storefront.id),
        int(current_user.id),
        "broker_storefront:chat_message",
        payload,
    )
    return payload


@router.get("/chat/receipts/{receipt_file_id}")
async def get_chat_receipt(
    receipt_file_id: str,
    current_user: User = Depends(get_eligible_broker_user),
    db: AsyncSession = Depends(get_db),
):
    storefront = await _require_owned_storefront(db, current_user)
    try:
        message = await get_storefront_receipt_message(
            db,
            storefront_id=int(storefront.id),
            receipt_file_id=receipt_file_id,
        )
    except BrokerStorefrontError as exc:
        _raise_http_for_storefront_error(exc)
    if not message.receipt_file_path:
        raise HTTPException(
            status_code=404,
            detail="فایل یافت نشد.",
            headers={"X-Error-Code": "storefront_file_not_found"},
        )
    try:
        resolved = resolve_contained_storefront_file(message.receipt_file_path, expected_subdir="receipts")
    except BrokerStorefrontError as exc:
        _raise_http_for_storefront_error(exc)
    return FileResponse(
        resolved,
        media_type=message.receipt_mime_type or "application/octet-stream",
        headers=NO_STORE_CACHE_HEADERS,
    )
