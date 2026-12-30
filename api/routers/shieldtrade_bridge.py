"""Internal ShieldTrade ⇄ trading_bot bridge endpoints.

Only loopback callers with the configured bearer token may access these routes.
They create bridged group offers with a fixed group-rule lifetime (normal 2m +
overtime 3m by default) and close them when the group side ends the offer.
"""
from __future__ import annotations

import hmac
import ipaddress
import logging
import time
from typing import Literal, Optional

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from core.config import settings
from core.db import get_db
from core.enums import UserRole
from core.offer_identity import build_offer_public_link
from core.offer_lifecycle import project_offer_lifecycle
from core.offer_settlement import settlement_type_value
from core.offer_source import OfferSourceSurface
from core.market_intelligence.coin_offer_conditions import (
    has_whole_only_quantity_restriction,
)
from core.pack_commodities import is_pack_commodity_name
from core.services.market_transition_service import evaluate_current_market_schedule
from core.services.offer_overtime_request_service import (
    invalidate_overtime_requests_for_offer,
    list_nonterminal_overtime_requests,
    invalidate_request,
    promote_next_for_owner,
)
from core.services.trade_service import (
    compute_floating_lot_sizes,
    get_available_trade_amounts,
)
from core.services.offer_creation_service import (
    OfferCreationAdmissionError,
    OfferCreationCommand,
    OfferCreationQuotaPolicy,
    OfferCreationValidationError,
    create_authoritative_offer_with_outcome,
)
from core.services.offer_expiry_service import (
    OfferAlreadyInactiveError,
    OfferExpiryCommand,
    OfferExpirySourceSurface,
    expire_offer_authoritatively,
)
from core.services.telegram_offer_publication_service import (
    get_or_create_telegram_publication_state,
    initial_telegram_publication_publisher_identity,
)
from core.services.user_account_status_service import is_user_trade_blocked
from core.telegram_delivery_runtime_policy import (
    TelegramDeliveryRuntimeMode,
    configured_telegram_delivery_producer_mode,
)
from core.trading_settings import get_trading_settings_async
from core.utils import check_user_limits, to_jalali_str, utc_now_naive
from models.commodity import Commodity, CommodityAlias
from models.offer import Offer, OfferStatus, OfferType
from models.user import User


logger = logging.getLogger(__name__)

BRIDGE_GROUP_SOURCE = "shieldtrade_group"
BRIDGE_MAX_SOURCE_MESSAGE_AGE_SECONDS = 120
BRIDGE_CLOSED_DETAIL = "این لفظ در گروه معامله یا بسته شده است."
BRIDGE_CLOSED_DETAIL_FINAL = "این لفظ هم‌اکنون در گروه معامله یا بسته شده است."

_CLOSE_REASON_ALIASES = {
    "expired": "group_expired",
    "traded": "group_traded",
    "cancelled": "group_cancelled",
    "closed": "group_cancelled",
}
_PROXY_HEADERS = {"x-forwarded-for", "x-real-ip", "forwarded"}

COMMODITY_CODE_MAP = {
    "IMAM": "امام",
    "BAHAR": "بهار",
    "HALF_BAHAR": "نیم بهار",
    "QUARTER_BAHAR": "ربع بهار",
    "HALF_LOW_DATE": "نیم تاریخ پایین",
    "QUARTER_LOW_DATE": "ربع تاریخ پایین",
    "ONE_GRAM": "یک گرمی",
    "PACK_FULL": "پک تمام",
    "PACK_HALF": "پک نیم",
    "PACK_QUARTER": "پک ربع",
}

_EXCLUDED_ROLES = [UserRole.WATCH]
for _role_name in ("ACCOUNTANT", "CUSTOMER"):
    _role = getattr(UserRole, _role_name, None)
    if _role is not None and _role not in _EXCLUDED_ROLES:
        _EXCLUDED_ROLES.append(_role)


class ShieldTradeOfferCreateRequest(BaseModel):
    external_source_key: str = Field(min_length=1, max_length=96)
    chat_id: int = Field(lt=0)
    message_id: int = Field(gt=0)
    telegram_user_id: int = Field(gt=0)
    side: Literal["buy", "sell"]
    commodity_code: str = Field(min_length=1, max_length=64)
    quantity: int = Field(gt=0)
    price: int = Field(gt=0)
    settlement_type: Literal["cash", "tomorrow", "day_after_tomorrow"]
    normal_lifetime_minutes: int = Field(default=2, ge=1, le=15)
    overtime_minutes: int = Field(default=3, ge=0, le=10)
    notes: Optional[str] = Field(default=None, max_length=200)
    source_message_ts: Optional[int] = Field(default=None, gt=0)
    is_conditional: bool = False
    condition_severity_score: int = Field(default=0, ge=0, le=100)
    is_whole_only: bool = False


class ShieldTradeOfferReduceRequest(BaseModel):
    external_source_key: str = Field(min_length=1, max_length=96)
    delta_quantity: int = Field(gt=0)
    new_remaining_quantity: int = Field(ge=0)
    group_event_key: Optional[str] = Field(default=None, max_length=96)


class ShieldTradeOfferCloseRequest(BaseModel):
    external_source_key: str = Field(min_length=1, max_length=96)
    reason: Literal[
        "group_traded",
        "group_cancelled",
        "group_expired",
        "bridge_disabled",
    ]

    @field_validator("reason", mode="before")
    @classmethod
    def _normalize_reason(cls, value):
        if isinstance(value, str):
            normalized = value.strip().lower()
            return _CLOSE_REASON_ALIASES.get(normalized, normalized)
        return value


def _is_allowed_bridge_client_host(client_host: str | None) -> bool:
    if client_host == "testclient":
        return True
    if not isinstance(client_host, str) or not client_host.strip():
        return False
    try:
        addr = ipaddress.ip_address(client_host.strip())
    except ValueError:
        return False
    if addr.is_loopback:
        return True
    raw_cidrs = str(
        getattr(
            settings,
            "shieldtrade_bridge_allowed_client_cidrs",
            "127.0.0.1/32,::1/128,172.16.0.0/12",
        )
        or ""
    )
    for entry in raw_cidrs.split(","):
        cidr = entry.strip()
        if not cidr:
            continue
        try:
            network = ipaddress.ip_network(cidr, strict=False)
        except ValueError:
            continue
        if addr in network:
            return True
    return False


async def require_shieldtrade_bridge_auth(request: Request) -> None:
    configured_token = str(getattr(settings, "shieldtrade_bridge_token", "") or "")
    if not configured_token:
        raise HTTPException(
            status_code=401,
            detail="shieldtrade_bridge_not_configured",
        )
    authorization = request.headers.get("authorization") or ""
    scheme, _, supplied_token = authorization.partition(" ")
    supplied_token = supplied_token.strip()
    if (
        scheme.lower() != "bearer"
        or not supplied_token
        or not hmac.compare_digest(supplied_token, configured_token)
    ):
        raise HTTPException(
            status_code=401,
            detail="shieldtrade_bridge_unauthorized",
        )

    client = getattr(request, "client", None)
    client_host = getattr(client, "host", None) if client is not None else None
    if not _is_allowed_bridge_client_host(client_host):
        raise HTTPException(
            status_code=403,
            detail="shieldtrade_bridge_loopback_required",
        )
    if any(str(name).lower() in _PROXY_HEADERS for name in request.headers.keys()):
        raise HTTPException(
            status_code=403,
            detail="shieldtrade_bridge_proxy_forbidden",
        )


router = APIRouter(
    prefix="/internal/shieldtrade-bridge",
    tags=["ShieldTrade Bridge"],
    dependencies=[Depends(require_shieldtrade_bridge_auth)],
)


async def _safe_rollback_async(db: AsyncSession) -> None:
    rollback = getattr(db, "rollback", None)
    if callable(rollback):
        try:
            result = rollback()
            if hasattr(result, "__await__"):
                await result
        except Exception:
            pass


async def _load_eligible_bridge_user(
    db: AsyncSession,
    *,
    telegram_user_id: int,
    quantity: int,
) -> tuple[User | None, str | None]:
    result = await db.execute(
        select(User).where(
            User.telegram_id == telegram_user_id,
            User.deleted_at.is_(None),
            User.role.notin_(_EXCLUDED_ROLES),
        )
    )
    user = result.scalar_one_or_none()
    if user is None:
        return None, "user_not_eligible"
    if is_user_trade_blocked(user):
        return None, "user_not_eligible"
    restricted_until = getattr(user, "trading_restricted_until", None)
    if restricted_until is not None:
        now = utc_now_naive()
        compare_now = now
        if getattr(restricted_until, "tzinfo", None) is not None:
            compare_now = now.replace(tzinfo=restricted_until.tzinfo)
        try:
            is_restricted = restricted_until > compare_now
        except TypeError:
            is_restricted = restricted_until > now
        if is_restricted:
            return None, "user_not_eligible"
    allowed, _error_message = check_user_limits(user, "offer", quantity)
    if not allowed:
        return None, "user_limit_exceeded"
    return user, None


async def _resolve_bridge_commodity(
    db: AsyncSession,
    commodity_code: str,
) -> Commodity | None:
    mapped_name = COMMODITY_CODE_MAP.get(commodity_code)
    if not mapped_name:
        return None
    result = await db.execute(select(Commodity).where(Commodity.name == mapped_name))
    commodity = result.scalar_one_or_none()
    if commodity is not None:
        return commodity
    alias_result = await db.execute(
        select(CommodityAlias)
        .options(selectinload(CommodityAlias.commodity))
        .where(
            or_(
                CommodityAlias.alias == mapped_name,
                CommodityAlias.alias == commodity_code,
            )
        )
        .limit(1)
    )
    alias_row = alias_result.scalar_one_or_none()
    if alias_row is None:
        return None
    return getattr(alias_row, "commodity", None)


async def _load_existing_bridge_offer(
    db: AsyncSession,
    *,
    idempotency_key: str,
    external_source_key: str,
) -> Offer | None:
    result = await db.execute(
        select(Offer)
        .where(
            or_(
                Offer.idempotency_key == idempotency_key,
                Offer.external_source_key == external_source_key,
            )
        )
        .limit(1)
    )
    return result.scalar_one_or_none()


async def _publish_offer_event_safely(
    event_type: str,
    payload: dict,
    *,
    reason: str,
) -> None:
    try:
        from .realtime import publish_event

        await publish_event(event_type, payload)
    except Exception as exc:
        logger.warning(
            "ShieldTrade bridge realtime publish failed",
            extra={
                "event": "shieldtrade_bridge.realtime_publish_failed",
                "offer_id": payload.get("id"),
                "reason": reason,
                "error_class": type(exc).__name__,
            },
        )


def _enum_value(value):
    return getattr(value, "value", value)


def _bridge_lifecycle_fields(offer: Offer, ts) -> dict:
    default = {
        "expires_at_ts": None,
        "normal_deadline_ts": None,
        "final_deadline_ts": None,
        "lifecycle_phase": None,
        "overtime_minutes_snapshot": int(
            getattr(offer, "overtime_minutes_snapshot", 0) or 0
        ),
        "timer_total_seconds": None,
        "accepts_new_public_interaction": None,
        "accepts_automatic_trade": None,
        "accepts_overtime_request": None,
        "overtime_trade_committed": bool(
            getattr(offer, "overtime_trade_committed", False)
        ),
    }
    try:
        projection = project_offer_lifecycle(
            offer,
            normal_lifetime_minutes=int(
                getattr(ts, "offer_expiry_minutes", 0) or 0
            ),
        )
    except Exception:
        return default
    return {
        "expires_at_ts": projection.expires_at_ts,
        "normal_deadline_ts": projection.normal_deadline_ts,
        "final_deadline_ts": projection.final_deadline_ts,
        "lifecycle_phase": projection.phase.value,
        "overtime_minutes_snapshot": projection.overtime_minutes_snapshot,
        "timer_total_seconds": projection.timer_total_seconds,
        "accepts_new_public_interaction": projection.accepts_new_public_interaction,
        "accepts_automatic_trade": projection.accepts_automatic_trade,
        "accepts_overtime_request": projection.accepts_overtime_request,
        "overtime_trade_committed": default["overtime_trade_committed"],
    }


@router.post("/offers")
async def create_shieldtrade_offer(
    req: ShieldTradeOfferCreateRequest,
    db: AsyncSession = Depends(get_db),
):
    if (req.is_conditional or req.condition_severity_score > 0) and not (req.notes or "").strip():
        logger.info(
            "ShieldTrade bridge offer rejected: condition_text_missing",
            extra={
                "event": "shieldtrade_bridge.offer_rejected",
                "external_source_key": req.external_source_key,
                "reason": "condition_text_missing",
            },
        )
        return {"accepted": False, "reason": "condition_text_missing"}

    if req.source_message_ts is not None:
        age_seconds = time.time() - int(req.source_message_ts)
        if age_seconds > BRIDGE_MAX_SOURCE_MESSAGE_AGE_SECONDS:
            logger.info(
                "ShieldTrade bridge offer rejected: stale_offer",
                extra={
                    "event": "shieldtrade_bridge.offer_rejected",
                    "external_source_key": req.external_source_key,
                    "reason": "stale_offer",
                    "age_seconds": int(age_seconds),
                },
            )
            return {"accepted": False, "reason": "stale_offer"}

    user, ineligible_reason = await _load_eligible_bridge_user(
        db,
        telegram_user_id=req.telegram_user_id,
        quantity=req.quantity,
    )
    if user is None:
        reason = ineligible_reason or "user_not_eligible"
        logger.info(
            "ShieldTrade bridge offer rejected: %s",
            reason,
            extra={
                "event": "shieldtrade_bridge.offer_rejected",
                "external_source_key": req.external_source_key,
                "reason": reason,
            },
        )
        return {"accepted": False, "reason": reason}

    commodity = await _resolve_bridge_commodity(db, req.commodity_code)
    if commodity is None:
        logger.info(
            "ShieldTrade bridge offer rejected: commodity_not_mapped",
            extra={
                "event": "shieldtrade_bridge.offer_rejected",
                "external_source_key": req.external_source_key,
                "reason": "commodity_not_mapped",
                "commodity_code": req.commodity_code,
            },
        )
        return {"accepted": False, "reason": "commodity_not_mapped"}

    market_evaluation = await evaluate_current_market_schedule(db)
    if not bool(getattr(market_evaluation, "is_open", False)):
        logger.info(
            "ShieldTrade bridge offer rejected: market_closed",
            extra={
                "event": "shieldtrade_bridge.offer_rejected",
                "external_source_key": req.external_source_key,
                "reason": "market_closed",
            },
        )
        return {"accepted": False, "reason": "market_closed"}

    idempotency_key = f"stb:{req.external_source_key}"
    existing = await _load_existing_bridge_offer(
        db,
        idempotency_key=idempotency_key,
        external_source_key=req.external_source_key,
    )
    if existing is not None:
        return {
            "accepted": True,
            "offer_id": getattr(existing, "id", None),
            "offer_public_id": getattr(existing, "offer_public_id", None),
            "replay": True,
        }

    ts = await get_trading_settings_async()
    queue_owns_telegram_delivery = (
        configured_telegram_delivery_producer_mode()
        == TelegramDeliveryRuntimeMode.QUEUE_V1
    )
    whole_only = (
        bool(req.is_whole_only)
        or has_whole_only_quantity_restriction(req.notes or "")
        or is_pack_commodity_name(getattr(commodity, "name", None))
    )
    floating_lots = (
        None
        if whole_only
        else compute_floating_lot_sizes(int(req.quantity), int(req.quantity))
    )
    command = OfferCreationCommand(
        source_surface=OfferSourceSurface.TELEGRAM_BOT,
        owner_user_id=int(user.id),
        actor_user_id=int(user.id),
        offer_type=OfferType.BUY if req.side == "buy" else OfferType.SELL,
        commodity_id=int(commodity.id),
        commodity_name=getattr(commodity, "name", None),
        settlement_type=req.settlement_type,
        quantity=int(req.quantity),
        price=int(req.price),
        is_wholesale=(floating_lots is None),
        lot_sizes=floating_lots,
        original_lot_sizes=floating_lots,
        notes=((req.notes or "").strip() or None),
        is_conditional=bool(req.is_conditional or req.condition_severity_score > 0),
        condition_severity_score=int(req.condition_severity_score),
        idempotency_key=idempotency_key,
        normal_lifetime_minutes_override=int(req.normal_lifetime_minutes),
        overtime_minutes_snapshot_override=int(req.overtime_minutes),
        external_source=BRIDGE_GROUP_SOURCE,
        external_source_key=req.external_source_key,
        external_chat_id=int(req.chat_id),
        external_message_id=int(req.message_id),
    )
    try:
        outcome = await create_authoritative_offer_with_outcome(
            db,
            command,
            validate_market=True,
            enforce_market_admission=True,
            quota_policy=OfferCreationQuotaPolicy(
                max_active_offers=ts.max_active_offers,
                enforce_user_limits=True,
            ),
            commit=not queue_owns_telegram_delivery,
            refresh=not queue_owns_telegram_delivery,
        )
        new_offer = outcome.offer
        if not outcome.created:
            return {
                "accepted": True,
                "offer_id": getattr(new_offer, "id", None),
                "offer_public_id": getattr(new_offer, "offer_public_id", None),
                "replay": True,
            }
        if queue_owns_telegram_delivery:
            await db.flush()
            await get_or_create_telegram_publication_state(
                db,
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
            await db.commit()
    except OfferCreationValidationError as exc:
        await _safe_rollback_async(db)
        logger.info(
            "ShieldTrade bridge offer rejected: validation_rejected",
            extra={
                "event": "shieldtrade_bridge.offer_rejected",
                "external_source_key": req.external_source_key,
                "reason": "validation_rejected",
                "detail": str(exc),
            },
        )
        return {
            "accepted": False,
            "reason": "validation_rejected",
            "detail": str(exc),
        }
    except OfferCreationAdmissionError as exc:
        await _safe_rollback_async(db)
        detail = getattr(exc, "detail", None) or str(exc)
        logger.info(
            "ShieldTrade bridge offer rejected: validation_rejected",
            extra={
                "event": "shieldtrade_bridge.offer_rejected",
                "external_source_key": req.external_source_key,
                "reason": "validation_rejected",
                "detail": detail,
            },
        )
        return {
            "accepted": False,
            "reason": "validation_rejected",
            "detail": detail,
        }
    except IntegrityError:
        await _safe_rollback_async(db)
        replay = None
        try:
            replay = await _load_existing_bridge_offer(
                db,
                idempotency_key=idempotency_key,
                external_source_key=req.external_source_key,
            )
        except Exception:
            replay = None
        if replay is not None:
            return {
                "accepted": True,
                "offer_id": getattr(replay, "id", None),
                "offer_public_id": getattr(replay, "offer_public_id", None),
                "replay": True,
            }
        return {
            "accepted": False,
            "reason": "validation_rejected",
            "detail": "offer_conflict",
        }

    try:
        from core.offer_priority_sync import dispatch_offer_priority_sync_once

        await dispatch_offer_priority_sync_once(
            db,
            offer_public_id=getattr(new_offer, "offer_public_id", None),
        )
    except Exception as exc:
        logger.warning(
            "ShieldTrade bridge priority sync dispatch failed",
            extra={
                "event": "shieldtrade_bridge.priority_sync_failed",
                "offer_id": getattr(new_offer, "id", None),
                "error_class": type(exc).__name__,
            },
        )

    commodity_obj = getattr(new_offer, "commodity", None) or commodity
    lifecycle_fields = _bridge_lifecycle_fields(new_offer, ts)
    remaining_quantity = getattr(new_offer, "remaining_quantity", None)
    if remaining_quantity is None:
        remaining_quantity = getattr(new_offer, "quantity", req.quantity)
    await _publish_offer_event_safely(
        "offer:created",
        {
            "id": getattr(new_offer, "id", None),
            "offer_public_id": getattr(new_offer, "offer_public_id", None),
            "public_link": build_offer_public_link(
                getattr(new_offer, "offer_public_id", None)
            ),
            "user_id": None,
            "offer_type": _enum_value(getattr(new_offer, "offer_type", None)),
            "settlement_type": settlement_type_value(
                getattr(new_offer, "settlement_type", None)
            ),
            "commodity_id": getattr(new_offer, "commodity_id", None),
            "commodity_name": getattr(commodity_obj, "name", None) or "نامشخص",
            "quantity": int(getattr(new_offer, "quantity", req.quantity) or 0),
            "remaining_quantity": int(remaining_quantity or 0),
            "price": int(getattr(new_offer, "price", req.price) or 0),
            "status": _enum_value(getattr(new_offer, "status", None)),
            "created_at": to_jalali_str(getattr(new_offer, "created_at", None)) or "",
            "user_account_name": "",
            "is_own_offer": False,
            "notes": getattr(new_offer, "notes", None),
            "is_conditional": bool(getattr(new_offer, "is_conditional", False)),
            "condition_severity_score": int(
                getattr(new_offer, "condition_severity_score", 0) or 0
            ),
            "is_wholesale": bool(getattr(new_offer, "is_wholesale", True)),
            "lot_sizes": getattr(new_offer, "lot_sizes", None),
            "original_lot_sizes": getattr(new_offer, "original_lot_sizes", None),
            **lifecycle_fields,
        },
        reason="shieldtrade_bridge_create",
    )

    try:
        from core.web_push import schedule_market_offer_web_push

        schedule_market_offer_web_push(getattr(new_offer, "id", None))
    except Exception as exc:
        logger.warning(
            "ShieldTrade bridge web push schedule failed",
            extra={
                "event": "shieldtrade_bridge.web_push_schedule_failed",
                "offer_id": getattr(new_offer, "id", None),
                "error_class": type(exc).__name__,
            },
        )

    logger.info(
        "ShieldTrade bridge offer accepted",
        extra={
            "event": "shieldtrade_bridge.offer_accepted",
            "offer_id": getattr(new_offer, "id", None),
            "external_source_key": req.external_source_key,
            "commodity_code": req.commodity_code,
            "side": req.side,
            "price": req.price,
            "quantity": req.quantity,
            "settlement_type": req.settlement_type,
        },
    )

    return {
        "accepted": True,
        "offer_id": getattr(new_offer, "id", None),
        "offer_public_id": getattr(new_offer, "offer_public_id", None),
        "replay": False,
    }


@router.post("/offers/close")
async def close_shieldtrade_offer(
    req: ShieldTradeOfferCloseRequest,
    db: AsyncSession = Depends(get_db),
):
    result = await db.execute(
        select(Offer)
        .where(Offer.external_source_key == req.external_source_key)
        .with_for_update()
    )
    offer = result.scalar_one_or_none()
    if offer is None:
        return {"closed": False, "reason": "not_found"}
    status_value = _enum_value(getattr(offer, "status", None))
    if status_value != OfferStatus.ACTIVE.value:
        return {
            "closed": False,
            "reason": "already_inactive",
            "status": status_value,
        }

    try:
        await expire_offer_authoritatively(
            db,
            offer,
            OfferExpiryCommand(
                reason=req.reason[:32],
                source_surface=OfferExpirySourceSurface.SYSTEM,
            ),
            commit=False,
        )
        await db.commit()
    except OfferAlreadyInactiveError:
        await _safe_rollback_async(db)
        current_status = _enum_value(getattr(offer, "status", None))
        return {
            "closed": False,
            "reason": "already_inactive",
            "status": current_status,
        }

    await _publish_offer_event_safely(
        "offer:expired",
        {
            "id": getattr(offer, "id", None),
            "offer_public_id": getattr(offer, "offer_public_id", None),
            "status": _enum_value(getattr(offer, "status", None)),
            "overtime_trade_committed": bool(
                getattr(offer, "overtime_trade_committed", False)
            ),
            "overtime_minutes_snapshot": int(
                getattr(offer, "overtime_minutes_snapshot", 0) or 0
            ),
            "lifecycle_phase": "expired",
        },
        reason=f"shieldtrade_bridge_close:{req.reason}",
    )

    try:
        from api.routers.trades import _update_channel_buttons_async

        remaining_quantity = getattr(offer, "remaining_quantity", None)
        if remaining_quantity is None:
            remaining_quantity = getattr(offer, "quantity", 0) or 0
        await _update_channel_buttons_async(
            getattr(offer, "id", None),
            int(remaining_quantity or 0),
            getattr(offer, "status", None),
            getattr(offer, "lot_sizes", None),
        )
    except Exception as exc:
        logger.debug(
            "ShieldTrade bridge channel buttons update failed: %s",
            exc,
        )

    return {"closed": True, "offer_id": getattr(offer, "id", None)}


@router.post("/offers/reduce")
async def reduce_shieldtrade_offer(
    req: ShieldTradeOfferReduceRequest,
    db: AsyncSession = Depends(get_db),
):
    from sqlalchemy.orm.attributes import flag_modified

    result = await db.execute(
        select(Offer)
        .options(selectinload(Offer.commodity))
        .where(Offer.external_source_key == req.external_source_key)
        .with_for_update()
    )
    offer = result.scalar_one_or_none()
    if offer is None:
        return {"updated": False, "reason": "not_found"}
    status_value = _enum_value(getattr(offer, "status", None))
    if status_value != OfferStatus.ACTIVE.value:
        return {"updated": False, "reason": "not_active", "status": status_value}

    current_remaining = getattr(offer, "remaining_quantity", None)
    if current_remaining is None:
        current_remaining = int(getattr(offer, "quantity", 0) or 0)
    else:
        current_remaining = int(current_remaining)

    target_remaining = int(req.new_remaining_quantity)
    if target_remaining >= current_remaining:
        return {
            "updated": False,
            "reason": "already_applied",
            "remaining_quantity": current_remaining,
        }

    ts = await get_trading_settings_async()
    normal_minutes = int(getattr(ts, "offer_expiry_minutes", 0) or 0)
    owner_changed_text = "⚠️ موجودی یا وضعیت لفظ در گروه تغییر کرد؛ درخواست بسته شد."
    requester_changed_text = "⚠️ موجودی یا وضعیت این لفظ در گروه تغییر کرد و درخواست انجام نشد."

    if target_remaining <= 0:
        try:
            await expire_offer_authoritatively(
                db,
                offer,
                OfferExpiryCommand(
                    reason="group_traded",
                    source_surface=OfferExpirySourceSurface.SYSTEM,
                ),
                commit=False,
            )
        except OfferAlreadyInactiveError:
            await _safe_rollback_async(db)
            return {"updated": False, "reason": "already_inactive"}
        invalidated = await invalidate_overtime_requests_for_offer(
            db,
            offer,
            reason="group_traded",
            normal_lifetime_minutes=normal_minutes,
            promote_next=False,
        )
        from bot.overtime_request_status import (
            edit_owner_overtime_approval_message,
            edit_requester_overtime_status,
        )
        for req_row in invalidated:
            owner_id = getattr(req_row, "offer_owner_user_id", None)
            if owner_id is not None:
                owner = await db.get(User, int(owner_id))
                if owner is not None:
                    await edit_owner_overtime_approval_message(
                        session=db, owner=owner, ledger=req_row, text=owner_changed_text
                    )
            requester_id = getattr(req_row, "requester_user_id", None)
            if requester_id is not None:
                requester = await db.get(User, int(requester_id))
                if requester is not None:
                    await edit_requester_overtime_status(
                        session=db,
                        user=requester,
                        ledger=req_row,
                        text=requester_changed_text,
                        keep_cancel=False,
                    )
        await db.commit()
        await _publish_offer_event_safely(
            "offer:expired",
            {
                "id": getattr(offer, "id", None),
                "offer_public_id": getattr(offer, "offer_public_id", None),
                "status": _enum_value(getattr(offer, "status", None)),
                "remaining_quantity": 0,
                "lifecycle_phase": "expired",
            },
            reason="shieldtrade_bridge_reduce_complete",
        )
        try:
            from api.routers.trades import _update_channel_buttons_async
            await _update_channel_buttons_async(
                getattr(offer, "id", None),
                0,
                getattr(offer, "status", None),
                None,
            )
        except Exception as exc:
            logger.debug("ShieldTrade bridge channel buttons update failed: %s", exc)
        return {"updated": True, "offer_id": getattr(offer, "id", None), "remaining_quantity": 0, "closed": True}

    offer.remaining_quantity = target_remaining
    if not bool(getattr(offer, "is_wholesale", True)):
        new_lots = compute_floating_lot_sizes(int(offer.quantity), target_remaining)
        offer.lot_sizes = new_lots
        if new_lots is None:
            offer.is_wholesale = True
        flag_modified(offer, "lot_sizes")

    available_amounts = set(
        get_available_trade_amounts(
            offer.quantity,
            offer.remaining_quantity,
            bool(getattr(offer, "is_wholesale", True)),
            getattr(offer, "lot_sizes", None),
        )
    )
    pending_rows = await list_nonterminal_overtime_requests(
        db,
        local_offer_id=int(offer.id),
        for_update=True,
    )
    invalidated_rows = []
    affected_scopes: set[tuple[int, str]] = set()
    for req_row in pending_rows:
        req_qty = int(getattr(req_row, "requested_quantity", 0) or 0)
        if req_qty > target_remaining or req_qty not in available_amounts:
            await invalidate_request(db, req_row, reason="group_quantity_reduced", flush=False)
            invalidated_rows.append(req_row)
            owner_id = getattr(req_row, "offer_owner_user_id", None)
            home = getattr(req_row, "request_home_server", None)
            if owner_id is not None and home:
                affected_scopes.add((int(owner_id), str(home)))
    await db.flush()
    for owner_id, home in sorted(affected_scopes):
        await promote_next_for_owner(
            db,
            request_home_server=home,
            offer_owner_user_id=owner_id,
            normal_lifetime_minutes=normal_minutes,
            flush=True,
        )
    if invalidated_rows:
        from bot.overtime_request_status import (
            edit_owner_overtime_approval_message,
            edit_requester_overtime_status,
        )
        for req_row in invalidated_rows:
            owner_id = getattr(req_row, "offer_owner_user_id", None)
            if owner_id is not None:
                owner = await db.get(User, int(owner_id))
                if owner is not None:
                    await edit_owner_overtime_approval_message(
                        session=db, owner=owner, ledger=req_row, text=owner_changed_text
                    )
            requester_id = getattr(req_row, "requester_user_id", None)
            if requester_id is not None:
                requester = await db.get(User, int(requester_id))
                if requester is not None:
                    await edit_requester_overtime_status(
                        session=db,
                        user=requester,
                        ledger=req_row,
                        text=requester_changed_text,
                        keep_cancel=False,
                    )
    await db.commit()

    lifecycle_fields = _bridge_lifecycle_fields(offer, ts)
    commodity_obj = getattr(offer, "commodity", None)
    await _publish_offer_event_safely(
        "offer:updated",
        {
            "id": getattr(offer, "id", None),
            "offer_public_id": getattr(offer, "offer_public_id", None),
            "status": _enum_value(getattr(offer, "status", None)),
            "commodity_id": getattr(offer, "commodity_id", None),
            "commodity_name": getattr(commodity_obj, "name", None) or "نامشخص",
            "quantity": int(getattr(offer, "quantity", 0) or 0),
            "remaining_quantity": int(offer.remaining_quantity),
            "price": int(getattr(offer, "price", 0) or 0),
            "is_wholesale": bool(getattr(offer, "is_wholesale", True)),
            "lot_sizes": getattr(offer, "lot_sizes", None),
            "original_lot_sizes": getattr(offer, "original_lot_sizes", None),
            **lifecycle_fields,
        },
        reason="shieldtrade_bridge_reduce",
    )
    try:
        from api.routers.trades import _update_channel_buttons_async
        await _update_channel_buttons_async(
            getattr(offer, "id", None),
            int(offer.remaining_quantity),
            getattr(offer, "status", None),
            getattr(offer, "lot_sizes", None),
        )
    except Exception as exc:
        logger.debug("ShieldTrade bridge channel buttons update failed: %s", exc)
    return {
        "updated": True,
        "offer_id": getattr(offer, "id", None),
        "remaining_quantity": int(offer.remaining_quantity),
        "lot_sizes": getattr(offer, "lot_sizes", None),
        "is_wholesale": bool(getattr(offer, "is_wholesale", True)),
    }

