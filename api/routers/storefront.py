"""Public/customer FastAPI router for multi-tenant storefronts (*.talahub.net)."""

from __future__ import annotations

import asyncio
from decimal import Decimal
import json
import logging
import time

from fastapi import (
    APIRouter,
    Body,
    Depends,
    File,
    Form,
    HTTPException,
    Query,
    Request,
    UploadFile,
    WebSocket,
    WebSocketDisconnect,
    status,
)
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
import redis.asyncio as redis

from core.broker_order_expiry import (
    publish_storefront_realtime_event,
    storefront_events_channel,
)
from core.db import AsyncSessionLocal, get_db
from core.redis import get_redis_client, pool
from core.request_logging import client_ip_from_request
from core.services.broker_storefront_auth import (
    STOREFRONT_ACCESS_TOKEN_TYPE,
    STOREFRONT_REFRESH_TOKEN_TYPE,
    StorefrontHostKind,
    StorefrontTokenClaims,
    decode_storefront_token,
    is_storefront_token_revoked,
    request_storefront_customer_otp,
    resolve_storefront_for_host,
    revoke_storefront_token_jti,
    verify_storefront_customer_otp,
)
from core.services.broker_storefront_customer_ops import (
    build_storefront_price_board,
    get_customer_receipt_message,
    list_customer_chat_messages,
    list_customer_orders,
    place_customer_order,
    sanitize_customer_chat_text,
    send_customer_chat_message,
)
from core.services.broker_storefront_schedule import (
    build_settlement_calendar,
    evaluate_storefront_trading_status,
    resolve_customer_messages,
)
from core.services.broker_storefront_media import (
    MAX_RECEIPT_UPLOAD_BYTES,
    resolve_contained_storefront_file,
    safe_remove_storefront_file,
    save_storefront_receipt_image,
)
from core.services.broker_storefront_pwa import (
    STOREFRONT_MANIFEST_HEADERS,
    build_storefront_manifest,
)
from core.services.broker_storefront_service import (
    BrokerStorefrontError,
    build_storefront_url,
)
from core.utils import utc_now
from models.broker_storefront import (
    BrokerChatMessage,
    BrokerCustomer,
    BrokerOrder,
    BrokerStorefront,
)

logger = logging.getLogger(__name__)

router = APIRouter()

STOREFRONT_NOT_FOUND_DETAIL = "وب‌اپ اختصاصی یافت نشد."
STOREFRONT_SUSPENDED_DETAIL = "این وب‌اپ در حال حاضر غیرفعال است."
INVALID_SESSION_DETAIL = "نشست شما معتبر نیست؛ لطفاً دوباره وارد شوید."
CUSTOMER_INACTIVE_DETAIL = "حساب کاربری شما توسط مدیر مجموعه غیرفعال شده است."
PUBLIC_MEDIA_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "Cache-Control": "public, max-age=300",
}
PUBLIC_IMMUTABLE_MEDIA_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "Cache-Control": "public, max-age=31536000, immutable",
}
PRIVATE_RECEIPT_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "Cache-Control": "private, no-store",
}
_HEARTBEAT_INTERVAL_SECONDS = 30.0


# ------------------------------------------------------------------ schemas


class RequestOTPBody(BaseModel):
    mobile_number: str = Field(min_length=1, max_length=32)


class VerifyOTPBody(BaseModel):
    mobile_number: str = Field(min_length=1, max_length=32)
    code: str = Field(min_length=1, max_length=16)


class RefreshBody(BaseModel):
    refresh_token: str = Field(min_length=1)


class LogoutBody(BaseModel):
    refresh_token: str | None = None


class OrderCreateBody(BaseModel):
    commodity_id: int
    side: str
    quantity: Decimal
    expected_price_toman: int | None = None
    idempotency_key: str | None = None
    customer_note: str | None = None
    settlement_type: str = "cash"


# ---------------------------------------------------------------- utilities


def _raise_http_for_storefront_error(exc: BrokerStorefrontError) -> None:
    raise HTTPException(
        status_code=exc.status_code,
        detail=exc.detail,
        headers={"X-Error-Code": exc.code},
    )


def _redis_client():
    try:
        return get_redis_client()
    except RuntimeError:
        return redis.Redis(connection_pool=pool)


def _extract_bearer_token(request: Request) -> str | None:
    authorization = request.headers.get("authorization") or ""
    scheme, _, token = authorization.partition(" ")
    if scheme.lower() != "bearer" or not token.strip():
        return None
    return token.strip()


def _unauthorized(
    detail: str = INVALID_SESSION_DETAIL,
    code: str = "invalid_storefront_token",
) -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail=detail,
        headers={"WWW-Authenticate": "Bearer", "X-Error-Code": code},
    )


def _enum_value(value: object) -> str | None:
    if value is None:
        return None
    return str(getattr(value, "value", value))


def _serialize_customer(customer: BrokerCustomer) -> dict:
    return {
        "id": int(customer.id),
        "storefront_id": int(customer.storefront_id),
        "full_name": customer.full_name,
        "mobile_number": customer.normalized_mobile_number or customer.mobile_number,
        "min_trade_quantity": (
            float(customer.min_trade_quantity)
            if customer.min_trade_quantity is not None
            else None
        ),
        "max_trade_quantity": (
            float(customer.max_trade_quantity)
            if customer.max_trade_quantity is not None
            else None
        ),
        "max_daily_trades": customer.max_daily_trades,
        "is_active": bool(customer.is_active),
        "trading_restricted_until": (
            customer.trading_restricted_until.isoformat()
            if customer.trading_restricted_until is not None
            else None
        ),
        "last_login_at": (
            customer.last_login_at.isoformat()
            if customer.last_login_at is not None
            else None
        ),
    }


def _serialize_order(order: BrokerOrder) -> dict:
    return {
        "id": int(order.id),
        "order_public_id": order.order_public_id,
        "storefront_id": int(order.storefront_id),
        "commodity_id": int(order.commodity_id),
        "commodity_name_snapshot": order.commodity_name_snapshot,
        "side": _enum_value(order.side),
        "quantity": float(order.quantity),
        "quoted_price_toman": int(order.quoted_price_toman),
        "settlement_type": str(getattr(order, "settlement_type", "cash") or "cash"),
        "settlement_label_snapshot": getattr(order, "settlement_label_snapshot", None),
        "total_amount_toman": int(order.total_amount_toman),
        "status": _enum_value(order.status),
        "customer_note": order.customer_note,
        "rejection_reason": order.rejection_reason,
        "expires_at": (
            order.expires_at.isoformat() if order.expires_at is not None else None
        ),
        "decided_at": (
            order.decided_at.isoformat() if order.decided_at is not None else None
        ),
        "created_at": (
            order.created_at.isoformat()
            if getattr(order, "created_at", None) is not None
            else None
        ),
        "version_id": int(order.version_id),
    }


def _serialize_message(message: BrokerChatMessage) -> dict:
    return {
        "id": int(message.id) if message.id is not None else None,
        "storefront_id": int(message.storefront_id),
        "broker_customer_id": int(message.broker_customer_id),
        "sender_role": _enum_value(message.sender_role),
        "related_order_id": message.related_order_id,
        "text": message.text,
        "receipt_file_id": message.receipt_file_id,
        "receipt_mime_type": message.receipt_mime_type,
        "receipt_size_bytes": message.receipt_size_bytes,
        "is_read_by_broker": bool(message.is_read_by_broker),
        "is_read_by_customer": bool(message.is_read_by_customer),
        "created_at": (
            message.created_at.isoformat() if message.created_at is not None else None
        ),
    }


def _storefront_public_payload(storefront: BrokerStorefront) -> dict:
    version_id = int(getattr(storefront, "version_id", 1) or 1)
    trading_status = evaluate_storefront_trading_status(storefront)
    settlement_calendar = build_settlement_calendar(storefront)
    messages = resolve_customer_messages(storefront)
    return {
        "id": int(storefront.id),
        "subdomain": storefront.subdomain,
        "full_url": build_storefront_url(storefront.subdomain),
        "brand_name": storefront.brand_name,
        "primary_color": storefront.primary_color,
        "contact_phone": storefront.contact_phone,
        "contact_address": storefront.contact_address,
        "welcome_note": storefront.welcome_note,
        "is_trading_open": trading_status["is_open"],
        "trading_status": trading_status,
        "settlement_calendar": settlement_calendar,
        "market_header_message": messages["market_header_message"],
        "entry_notice": messages["entry_notice"],
        "order_approval_mode": _enum_value(storefront.order_approval_mode),
        "order_timeout_seconds": int(
            getattr(storefront, "order_timeout_seconds", 60) or 60
        ),
        "version_id": version_id,
        "has_logo": bool(getattr(storefront, "logo_file_path", None)),
        "logo_url": (
            f"/api/storefront/public/logo?v={version_id}"
            if getattr(storefront, "logo_file_path", None)
            else None
        ),
        "icon_192_url": (
            f"/api/storefront/public/icon-192.png?v={version_id}"
            if getattr(storefront, "icon_192_file_path", None)
            else None
        ),
        "icon_512_url": (
            f"/api/storefront/public/icon-512.png?v={version_id}"
            if getattr(storefront, "icon_512_file_path", None)
            else None
        ),
    }


# -------------------------------------------------------------- dependencies


async def get_active_storefront(
    request: Request,
    db: AsyncSession = Depends(get_db),
) -> BrokerStorefront:
    resolution = await resolve_storefront_for_host(db, request.headers.get("host"))
    if resolution.kind in {
        StorefrontHostKind.NOT_STOREFRONT,
        StorefrontHostKind.NOT_FOUND,
        StorefrontHostKind.APEX,
    }:
        raise HTTPException(
            status_code=404,
            detail=STOREFRONT_NOT_FOUND_DETAIL,
            headers={"X-Error-Code": "storefront_not_found"},
        )
    if resolution.kind is StorefrontHostKind.SUSPENDED:
        raise HTTPException(
            status_code=503,
            detail=STOREFRONT_SUSPENDED_DETAIL,
            headers={"X-Error-Code": "storefront_suspended"},
        )
    if resolution.storefront is None:
        raise HTTPException(
            status_code=404,
            detail=STOREFRONT_NOT_FOUND_DETAIL,
            headers={"X-Error-Code": "storefront_not_found"},
        )
    return resolution.storefront


async def get_current_storefront_customer(
    request: Request,
    storefront: BrokerStorefront = Depends(get_active_storefront),
    db: AsyncSession = Depends(get_db),
) -> tuple[BrokerCustomer, StorefrontTokenClaims]:
    token = _extract_bearer_token(request)
    if token is None:
        raise _unauthorized()
    try:
        claims = decode_storefront_token(
            token,
            expected_token_type=STOREFRONT_ACCESS_TOKEN_TYPE,
            expected_storefront_id=int(storefront.id),
            expected_subdomain=str(storefront.subdomain),
        )
    except BrokerStorefrontError as exc:
        _raise_http_for_storefront_error(exc)

    if await is_storefront_token_revoked(_redis_client(), claims.jti):
        raise _unauthorized()

    stmt = select(BrokerCustomer).where(
        BrokerCustomer.id == int(claims.customer_id),
        BrokerCustomer.storefront_id == int(storefront.id),
        BrokerCustomer.deleted_at.is_(None),
    )
    customer = (await db.execute(stmt)).scalar_one_or_none()
    if customer is None:
        raise _unauthorized()
    if not bool(customer.is_active):
        raise HTTPException(
            status_code=403,
            detail=CUSTOMER_INACTIVE_DETAIL,
            headers={"X-Error-Code": "customer_inactive"},
        )
    return customer, claims


# ----------------------------------------------------------- public endpoints


@router.get("/public/bootstrap")
async def public_bootstrap(
    storefront: BrokerStorefront = Depends(get_active_storefront),
):
    payload = _storefront_public_payload(storefront)
    payload["manifest_url"] = "/manifest.webmanifest"
    return payload


def _public_media_response(stored_path: str | None, *, versioned: bool = False):
    if not stored_path:
        return JSONResponse({"detail": "Not Found"}, status_code=404)
    try:
        resolved = resolve_contained_storefront_file(
            stored_path, expected_subdir="logos"
        )
    except BrokerStorefrontError as exc:
        _raise_http_for_storefront_error(exc)
    return FileResponse(
        resolved,
        media_type="image/png",
        headers=PUBLIC_IMMUTABLE_MEDIA_HEADERS if versioned else PUBLIC_MEDIA_HEADERS,
    )


@router.get("/public/logo")
async def public_logo(
    v: str | None = Query(default=None),
    storefront: BrokerStorefront = Depends(get_active_storefront),
):
    return _public_media_response(
        getattr(storefront, "logo_file_path", None),
        versioned=bool(v and v.strip()),
    )


@router.get("/public/icon-192.png")
async def public_icon_192(
    v: str | None = Query(default=None),
    storefront: BrokerStorefront = Depends(get_active_storefront),
):
    return _public_media_response(
        getattr(storefront, "icon_192_file_path", None),
        versioned=bool(v and v.strip()),
    )


@router.get("/public/icon-512.png")
async def public_icon_512(
    v: str | None = Query(default=None),
    storefront: BrokerStorefront = Depends(get_active_storefront),
):
    return _public_media_response(
        getattr(storefront, "icon_512_file_path", None),
        versioned=bool(v and v.strip()),
    )


@router.get("/manifest.webmanifest")
async def storefront_manifest(
    storefront: BrokerStorefront = Depends(get_active_storefront),
):
    return JSONResponse(
        build_storefront_manifest(storefront),
        media_type="application/manifest+json",
        headers=STOREFRONT_MANIFEST_HEADERS,
    )


# -------------------------------------------------------------- auth endpoints


@router.post("/auth/request-otp")
async def request_otp(
    body: RequestOTPBody,
    request: Request,
    storefront: BrokerStorefront = Depends(get_active_storefront),
    db: AsyncSession = Depends(get_db),
):
    client_ip = client_ip_from_request(request)
    try:
        return await request_storefront_customer_otp(
            db,
            _redis_client(),
            storefront=storefront,
            mobile_number=body.mobile_number,
            client_ip=client_ip,
        )
    except BrokerStorefrontError as exc:
        _raise_http_for_storefront_error(exc)


@router.post("/auth/verify-otp")
async def verify_otp(
    body: VerifyOTPBody,
    storefront: BrokerStorefront = Depends(get_active_storefront),
    db: AsyncSession = Depends(get_db),
):
    try:
        customer, token_pair = await verify_storefront_customer_otp(
            db,
            _redis_client(),
            storefront=storefront,
            mobile_number=body.mobile_number,
            code=body.code,
        )
    except BrokerStorefrontError as exc:
        _raise_http_for_storefront_error(exc)
    await db.commit()
    return {
        **token_pair,
        "customer": _serialize_customer(customer),
    }


@router.post("/auth/refresh")
async def refresh_tokens(
    body: RefreshBody,
    storefront: BrokerStorefront = Depends(get_active_storefront),
    db: AsyncSession = Depends(get_db),
):
    try:
        claims = decode_storefront_token(
            body.refresh_token,
            expected_token_type=STOREFRONT_REFRESH_TOKEN_TYPE,
            expected_storefront_id=int(storefront.id),
            expected_subdomain=str(storefront.subdomain),
        )
    except BrokerStorefrontError as exc:
        _raise_http_for_storefront_error(exc)

    redis_client = _redis_client()
    if await is_storefront_token_revoked(redis_client, claims.jti):
        raise _unauthorized()

    stmt = select(BrokerCustomer).where(
        BrokerCustomer.id == int(claims.customer_id),
        BrokerCustomer.storefront_id == int(storefront.id),
        BrokerCustomer.deleted_at.is_(None),
    )
    customer = (await db.execute(stmt)).scalar_one_or_none()
    if customer is None:
        raise _unauthorized()
    if not bool(customer.is_active):
        raise HTTPException(
            status_code=403,
            detail=CUSTOMER_INACTIVE_DETAIL,
            headers={"X-Error-Code": "customer_inactive"},
        )

    # Rotate: the presented refresh token can never be replayed.
    remaining_ttl = max(1, int(claims.exp) - int(utc_now().timestamp()))
    await revoke_storefront_token_jti(redis_client, claims.jti, remaining_ttl)

    from core.services.broker_storefront_auth import create_storefront_token_pair

    token_pair = create_storefront_token_pair(
        storefront_id=int(storefront.id),
        subdomain=str(storefront.subdomain),
        customer_id=int(customer.id),
    )
    return {
        **token_pair,
        "customer": _serialize_customer(customer),
    }


@router.post("/auth/logout")
async def logout(
    body: LogoutBody | None = Body(default=None),
    current: tuple[BrokerCustomer, StorefrontTokenClaims] = Depends(
        get_current_storefront_customer
    ),
    storefront: BrokerStorefront = Depends(get_active_storefront),
):
    customer, claims = current
    redis_client = _redis_client()
    remaining_ttl = max(1, int(claims.exp) - int(utc_now().timestamp()))
    await revoke_storefront_token_jti(redis_client, claims.jti, remaining_ttl)

    refresh_token = getattr(body, "refresh_token", None)
    if refresh_token:
        try:
            refresh_claims = decode_storefront_token(
                refresh_token,
                expected_token_type=STOREFRONT_REFRESH_TOKEN_TYPE,
                expected_storefront_id=int(storefront.id),
                expected_subdomain=str(storefront.subdomain),
            )
        except BrokerStorefrontError:
            refresh_claims = None
        if (
            refresh_claims is not None
            and int(refresh_claims.customer_id) == int(customer.id)
        ):
            refresh_ttl = max(
                1, int(refresh_claims.exp) - int(utc_now().timestamp())
            )
            await revoke_storefront_token_jti(
                redis_client, refresh_claims.jti, refresh_ttl
            )

    return {"logged_out": True}


@router.get("/me")
async def me(
    current: tuple[BrokerCustomer, StorefrontTokenClaims] = Depends(
        get_current_storefront_customer
    ),
    storefront: BrokerStorefront = Depends(get_active_storefront),
):
    customer, _claims = current
    messages = resolve_customer_messages(storefront, customer)
    return {
        **_serialize_customer(customer),
        "market_header_message": messages["market_header_message"],
        "entry_notice": messages["entry_notice"],
    }


# ------------------------------------------------------------ prices & orders


@router.get("/prices")
async def prices(
    current: tuple[BrokerCustomer, StorefrontTokenClaims] = Depends(
        get_current_storefront_customer
    ),
    storefront: BrokerStorefront = Depends(get_active_storefront),
    db: AsyncSession = Depends(get_db),
):
    customer, _claims = current
    return await build_storefront_price_board(
        db, storefront=storefront, customer=customer
    )


@router.post("/orders")
async def create_order(
    body: OrderCreateBody,
    current: tuple[BrokerCustomer, StorefrontTokenClaims] = Depends(
        get_current_storefront_customer
    ),
    storefront: BrokerStorefront = Depends(get_active_storefront),
    db: AsyncSession = Depends(get_db),
):
    customer, _claims = current
    try:
        order, created = await place_customer_order(
            db,
            storefront=storefront,
            customer=customer,
            commodity_id=body.commodity_id,
            side=body.side,
            quantity=body.quantity,
            expected_price_toman=body.expected_price_toman,
            idempotency_key=body.idempotency_key,
            customer_note=body.customer_note,
            settlement_type=body.settlement_type,
        )
        if not created:
            return JSONResponse(_serialize_order(order), status_code=200)
        await db.commit()
    except BrokerStorefrontError as exc:
        await db.rollback()
        _raise_http_for_storefront_error(exc)
    except IntegrityError:
        await db.rollback()
        cleaned_key = (
            body.idempotency_key.strip()
            if isinstance(body.idempotency_key, str) and body.idempotency_key.strip()
            else None
        )
        if cleaned_key is not None:
            existing_stmt = select(BrokerOrder).where(
                BrokerOrder.storefront_id == int(storefront.id),
                BrokerOrder.broker_customer_id == int(customer.id),
                BrokerOrder.idempotency_key == cleaned_key,
            )
            existing = (await db.execute(existing_stmt)).scalar_one_or_none()
            if existing is not None:
                return JSONResponse(_serialize_order(existing), status_code=200)
        raise
    except Exception:
        await db.rollback()
        raise

    payload = _serialize_order(order)
    publish_storefront_realtime_event(
        int(storefront.id),
        int(getattr(storefront, "owner_user_id", 0) or 0) or None,
        "broker_storefront:order_created",
        {**payload, "broker_customer_id": int(customer.id)},
    )
    return JSONResponse(payload, status_code=201)


@router.get("/orders")
async def list_orders(
    status_filter: str | None = Query(default=None, alias="status"),
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    current: tuple[BrokerCustomer, StorefrontTokenClaims] = Depends(
        get_current_storefront_customer
    ),
    storefront: BrokerStorefront = Depends(get_active_storefront),
    db: AsyncSession = Depends(get_db),
):
    customer, _claims = current
    try:
        orders = await list_customer_orders(
            db,
            storefront_id=int(storefront.id),
            customer_id=int(customer.id),
            status=status_filter,
            limit=limit,
            offset=offset,
        )
    except BrokerStorefrontError as exc:
        _raise_http_for_storefront_error(exc)
    return [_serialize_order(order) for order in orders]


# -------------------------------------------------------------- chat & receipts


async def _preflight_customer_chat(
    db: AsyncSession,
    *,
    storefront_id: int,
    customer_id: int,
    text: str | None,
    related_order_id: int | None,
    has_receipt: bool = False,
) -> None:
    """Validate identity, text and order ownership BEFORE writing any file."""

    stmt = select(BrokerCustomer).where(
        BrokerCustomer.id == int(customer_id),
        BrokerCustomer.storefront_id == int(storefront_id),
        BrokerCustomer.deleted_at.is_(None),
    )
    customer = (await db.execute(stmt)).scalar_one_or_none()
    if customer is None:
        raise HTTPException(
            status_code=404,
            detail="مشتری یافت نشد یا قبلاً حذف شده است.",
            headers={"X-Error-Code": "broker_customer_not_found"},
        )
    if not bool(customer.is_active):
        raise HTTPException(
            status_code=403,
            detail=CUSTOMER_INACTIVE_DETAIL,
            headers={"X-Error-Code": "customer_inactive"},
        )

    if related_order_id is not None:
        if isinstance(related_order_id, bool) or not isinstance(related_order_id, int):
            raise HTTPException(
                status_code=400,
                detail="سفارش مرتبط نامعتبر است.",
                headers={"X-Error-Code": "invalid_related_order"},
            )
        order_stmt = select(BrokerOrder.id).where(
            BrokerOrder.id == int(related_order_id),
            BrokerOrder.storefront_id == int(storefront_id),
            BrokerOrder.broker_customer_id == int(customer_id),
        )
        if (await db.execute(order_stmt)).scalar_one_or_none() is None:
            raise HTTPException(
                status_code=404,
                detail="سفارش مرتبط یافت نشد.",
                headers={"X-Error-Code": "related_order_not_found"},
            )

    try:
        cleaned_text = sanitize_customer_chat_text(text)
    except BrokerStorefrontError as exc:
        _raise_http_for_storefront_error(exc)

    if cleaned_text is None and not has_receipt:
        raise HTTPException(
            status_code=400,
            detail="متن پیام یا فایل رسید الزامی است.",
            headers={"X-Error-Code": "empty_chat_message"},
        )


@router.get("/chat/messages")
async def get_chat_messages(
    before_id: int | None = Query(default=None),
    limit: int = Query(default=50, ge=1, le=100),
    current: tuple[BrokerCustomer, StorefrontTokenClaims] = Depends(
        get_current_storefront_customer
    ),
    storefront: BrokerStorefront = Depends(get_active_storefront),
    db: AsyncSession = Depends(get_db),
):
    customer, _claims = current
    messages = await list_customer_chat_messages(
        db,
        storefront_id=int(storefront.id),
        customer_id=int(customer.id),
        before_id=before_id,
        limit=limit,
        mark_read_by_customer=True,
    )
    if getattr(messages, "marked_read", False):
        await db.commit()
    return [_serialize_message(message) for message in messages]


@router.post("/chat/messages")
async def post_chat_message(
    text: str | None = Form(default=None),
    related_order_id: int | None = Form(default=None),
    receipt: UploadFile | None = File(default=None),
    current: tuple[BrokerCustomer, StorefrontTokenClaims] = Depends(
        get_current_storefront_customer
    ),
    storefront: BrokerStorefront = Depends(get_active_storefront),
    db: AsyncSession = Depends(get_db),
):
    customer, _claims = current

    # Validate before touching disk with an untrusted upload.
    await _preflight_customer_chat(
        db,
        storefront_id=int(storefront.id),
        customer_id=int(customer.id),
        text=text,
        related_order_id=related_order_id,
        has_receipt=receipt is not None,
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
                int(customer.id),
                raw_bytes,
            )
        except BrokerStorefrontError as exc:
            _raise_http_for_storefront_error(exc)

    try:
        message = await send_customer_chat_message(
            db,
            storefront_id=int(storefront.id),
            customer_id=int(customer.id),
            text=text,
            receipt_file=stored_receipt,
            related_order_id=related_order_id,
        )
    except BrokerStorefrontError as exc:
        await db.rollback()
        if stored_receipt is not None:
            safe_remove_storefront_file(
                stored_receipt.file_path, expected_subdir="receipts"
            )
        _raise_http_for_storefront_error(exc)
    except Exception:
        await db.rollback()
        if stored_receipt is not None:
            safe_remove_storefront_file(
                stored_receipt.file_path, expected_subdir="receipts"
            )
        raise

    try:
        await db.commit()
    except Exception:
        await db.rollback()
        if stored_receipt is not None:
            safe_remove_storefront_file(
                stored_receipt.file_path, expected_subdir="receipts"
            )
        raise

    payload = _serialize_message(message)
    publish_storefront_realtime_event(
        int(storefront.id),
        int(getattr(storefront, "owner_user_id", 0) or 0) or None,
        "broker_storefront:chat_message",
        payload,
    )
    return payload


@router.get("/chat/receipts/{receipt_file_id}")
async def get_chat_receipt(
    receipt_file_id: str,
    current: tuple[BrokerCustomer, StorefrontTokenClaims] = Depends(
        get_current_storefront_customer
    ),
    storefront: BrokerStorefront = Depends(get_active_storefront),
    db: AsyncSession = Depends(get_db),
):
    customer, _claims = current
    try:
        message = await get_customer_receipt_message(
            db,
            storefront_id=int(storefront.id),
            customer_id=int(customer.id),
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
        resolved = resolve_contained_storefront_file(
            message.receipt_file_path, expected_subdir="receipts"
        )
    except BrokerStorefrontError as exc:
        _raise_http_for_storefront_error(exc)
    return FileResponse(
        resolved,
        media_type=message.receipt_mime_type or "application/octet-stream",
        headers=PRIVATE_RECEIPT_HEADERS,
    )


# -------------------------------------------------------------- realtime WS


STOREFRONT_PUBLIC_BROADCAST_EVENTS = frozenset(
    {
        "broker_storefront:board_updated",
        "broker_storefront:trading_status_changed",
        "broker_storefront:storefront_updated",
    }
)


def _coerce_customer_id(value: object) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        candidate = value.strip()
        if candidate.isdigit():
            return int(candidate)
    return None


def _event_customer_source(event: dict) -> dict | None:
    data = event.get("data")
    if isinstance(data, dict):
        return data
    return event


def storefront_event_visible_to_customer(event: object, customer_id: int) -> bool:
    """Forward explicit broadcast events only and scope customer events strictly."""

    if not isinstance(event, dict):
        return False
    source = _event_customer_source(event)
    if source is None:
        return False
    if "broker_customer_id" not in source:
        # Fail closed: only allowlisted public broadcast events reach everyone.
        return event.get("event") in STOREFRONT_PUBLIC_BROADCAST_EVENTS
    event_customer_id = _coerce_customer_id(source.get("broker_customer_id"))
    if event_customer_id is None:
        # Malformed customer identity fails closed (never leak).
        return False
    return event_customer_id == int(customer_id)


async def _revalidate_storefront_ws_session(
    redis_client,
    *,
    claims: StorefrontTokenClaims,
    storefront_id: int,
    host: str | None,
) -> tuple[int, str] | None:
    if int(utc_now().timestamp()) >= int(claims.exp):
        return 4003, "Token expired"
    if await is_storefront_token_revoked(redis_client, claims.jti):
        return 4003, "Token revoked"

    async with AsyncSessionLocal() as db:
        resolution = await resolve_storefront_for_host(db, host)
        if (
            resolution.kind is not StorefrontHostKind.ACTIVE
            or resolution.storefront is None
            or int(resolution.storefront.id) != int(storefront_id)
        ):
            return 4004, "Storefront unavailable"
        customer_stmt = select(BrokerCustomer.id).where(
            BrokerCustomer.id == int(claims.customer_id),
            BrokerCustomer.storefront_id == int(storefront_id),
            BrokerCustomer.deleted_at.is_(None),
            BrokerCustomer.is_active.is_(True),
        )
        customer_row = (await db.execute(customer_stmt)).scalar_one_or_none()
        if customer_row is None:
            return 4003, "Customer unavailable"
    return None


async def _consume_ws_client_frames(websocket: WebSocket) -> None:
    try:
        while True:
            data = await websocket.receive_text()
            if data == "ping":
                await websocket.send_text("pong")
    except (WebSocketDisconnect, asyncio.CancelledError):
        return
    except Exception:
        logger.debug("Storefront WS client frame reader stopped", exc_info=True)
        return


@router.websocket("/realtime/ws")
async def storefront_realtime_ws(
    websocket: WebSocket,
    token: str | None = Query(default=None),
):
    """Authenticated storefront customer realtime channel with strict filtering."""

    if not token:
        await websocket.close(code=4001, reason="Missing authentication token")
        return

    host = websocket.headers.get("host")
    try:
        async with AsyncSessionLocal() as db:
            resolution = await resolve_storefront_for_host(db, host)
            if (
                resolution.kind is not StorefrontHostKind.ACTIVE
                or resolution.storefront is None
            ):
                await websocket.close(code=4004, reason="Storefront unavailable")
                return
            storefront = resolution.storefront
            try:
                claims = decode_storefront_token(
                    token,
                    expected_token_type=STOREFRONT_ACCESS_TOKEN_TYPE,
                    expected_storefront_id=int(storefront.id),
                    expected_subdomain=str(storefront.subdomain),
                )
            except BrokerStorefrontError:
                await websocket.close(code=4003, reason="Invalid or expired token")
                return
            if await is_storefront_token_revoked(_redis_client(), claims.jti):
                await websocket.close(code=4003, reason="Invalid or expired token")
                return
            customer_stmt = select(BrokerCustomer.id).where(
                BrokerCustomer.id == int(claims.customer_id),
                BrokerCustomer.storefront_id == int(storefront.id),
                BrokerCustomer.deleted_at.is_(None),
                BrokerCustomer.is_active.is_(True),
            )
            customer_row = (await db.execute(customer_stmt)).scalar_one_or_none()
            if customer_row is None:
                await websocket.close(code=4003, reason="Customer unavailable")
                return
            customer_id = int(customer_row)
            storefront_id = int(storefront.id)
    except Exception:
        logger.exception("Storefront realtime authentication failed")
        await websocket.close(code=1011, reason="Server error")
        return

    channel = storefront_events_channel(storefront_id)
    await websocket.accept()
    pubsub = None
    reader_task = asyncio.create_task(_consume_ws_client_frames(websocket))
    try:
        async with redis.Redis(connection_pool=pool) as redis_client:
            pubsub = redis_client.pubsub()
            await pubsub.subscribe(channel)
            last_heartbeat = time.monotonic()
            while True:
                if reader_task.done():
                    break
                message = await pubsub.get_message(
                    ignore_subscribe_messages=True, timeout=1.0
                )
                if message and message.get("type") == "message":
                    raw_data = message.get("data", "")
                    data_str = (
                        raw_data.decode("utf-8")
                        if isinstance(raw_data, (bytes, bytearray))
                        else str(raw_data)
                    )
                    try:
                        event = json.loads(data_str)
                    except (TypeError, ValueError):
                        continue
                    if not storefront_event_visible_to_customer(event, customer_id):
                        continue
                    if (
                        int(utc_now().timestamp()) >= int(claims.exp)
                        or await is_storefront_token_revoked(redis_client, claims.jti)
                    ):
                        await websocket.close(
                            code=4003, reason="Invalid or expired token"
                        )
                        break
                    await websocket.send_json(event)
                    last_heartbeat = time.monotonic()
                elif (
                    time.monotonic() - last_heartbeat
                    >= _HEARTBEAT_INTERVAL_SECONDS
                ):
                    denial = await _revalidate_storefront_ws_session(
                        redis_client,
                        claims=claims,
                        storefront_id=storefront_id,
                        host=host,
                    )
                    if denial is not None:
                        await websocket.close(code=denial[0], reason=denial[1])
                        break
                    await websocket.send_json({"type": "heartbeat"})
                    last_heartbeat = time.monotonic()
    except WebSocketDisconnect:
        pass
    except Exception:
        logger.debug("Storefront realtime stream closed", exc_info=True)
    finally:
        if not reader_task.done():
            reader_task.cancel()
        try:
            await reader_task
        except (asyncio.CancelledError, Exception):
            pass
        if pubsub is not None:
            try:
                await pubsub.unsubscribe(channel)
            except Exception:
                pass
            try:
                await pubsub.aclose()
            except Exception:
                pass


__all__ = [
    "PRIVATE_RECEIPT_HEADERS",
    "PUBLIC_MEDIA_HEADERS",
    "STOREFRONT_PUBLIC_BROADCAST_EVENTS",
    "get_active_storefront",
    "get_current_storefront_customer",
    "router",
    "storefront_event_visible_to_customer",
]
