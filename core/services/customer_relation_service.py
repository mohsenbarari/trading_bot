"""Shared customer-relation helpers for the phased customer rollout."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, time as datetime_time, timedelta, timezone
from decimal import Decimal, InvalidOperation, ROUND_CEILING, ROUND_FLOOR
import re
import secrets
import string
from typing import Literal, Mapping
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import HTTPException
from sqlalchemy import and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased, joinedload, selectinload

from core.enums import ChatMembershipStatus, ChatType
from core.server_routing import SERVER_IRAN, current_server
from core.services.market_schedule_service import DEFAULT_MARKET_TIMEZONE
from core.services.canonical_invitation_creation_service import (
    CanonicalInvitationCreationError,
    create_or_reuse_canonical_invitation,
)
from core.services.invitation_identity_reservation_service import (
    release_invitation_identities_for_tokens,
    release_invitation_identity,
)
from core.services.invitation_lifecycle_service import derive_invitation_state, soft_revoke_invitation
from core.services.invitation_transition_lock_service import lock_invitation_for_transition
from core.invitation_sms_policy import invitation_sms_enabled
from core.services.invitation_sms_delivery_service import prepare_invitation_sms_delivery
from core.utils import normalize_account_name, normalize_persian_numerals, utc_now
from core.registration_contracts import InvitationDerivedState
from models.accountant_relation import AccountantRelation, AccountantRelationStatus
from models.chat import Chat
from models.chat_member import ChatMember
from models.commodity import Commodity
from models.customer_relation import CustomerRelation, CustomerRelationStatus, CustomerTier
from models.invitation import Invitation, InvitationKind
from models.offer import OfferType
from models.trade import Trade, TradeStatus
from models.user import User, UserRole


CAPACITY_TRACKED_CUSTOMER_RELATION_STATUSES = (
    CustomerRelationStatus.PENDING,
    CustomerRelationStatus.ACTIVE,
)
CUSTOMER_INVITATION_PREFIX = "CUST-"
# Deprecated compatibility constant. New invitations use core.trading_settings.
CUSTOMER_PENDING_LIFETIME = None
PRICE_ROUNDING_UNIT = Decimal("100")
MAX_CUSTOMER_COMMISSION_THOUSAND_TOMAN = 500_000
_INTEGER_ONLY_PATTERN = re.compile(r"^\d+$")
OwnerCustomerRelationDeleteAction = Literal["cancel-pending", "delete-relation", "delete-account"]
OWNER_CUSTOMER_RELATION_DELETE_CONFLICT_DETAIL = (
    "وضعیت رابطه تغییر کرده است؛ فهرست را تازه‌سازی کنید و اقدام را دوباره تأیید کنید."
)

CUSTOMER_TRADE_LIMIT_DETAILS = {
    "relation_required": "Customer relation is required",
    "relation_not_active": "Customer relation is not active",
    "quantity_not_positive": "Trade quantity must be positive",
    "temporarily_restricted": "Customer is temporarily restricted from trading",
    "below_minimum": "Trade quantity is below the customer's minimum limit",
    "above_maximum": "Trade quantity exceeds the customer's maximum limit",
    "daily_trade_limit": "Customer has reached the daily trade limit",
    "daily_volume_limit": "Customer has reached the daily commodity volume limit",
}

CUSTOMER_ACTIVITY_NOT_ALLOWED_PUBLIC_MESSAGE = "شما مجاز به انجام این فعالیت نیستید."

CUSTOMER_TRADE_LIMIT_PUBLIC_MESSAGES = {
    reason_code: CUSTOMER_ACTIVITY_NOT_ALLOWED_PUBLIC_MESSAGE
    for reason_code in CUSTOMER_TRADE_LIMIT_DETAILS
}


@dataclass(frozen=True)
class CustomerOfferReadModel:
    raw_price: int
    market_published_price: int
    viewer_effective_price: int
    customer_badge_visible: bool = False
    customer_management_name: str | None = None
    customer_tier: str | None = None


@dataclass(frozen=True)
class CustomerRelationCreationResult:
    relation: CustomerRelation
    invitation: Invitation
    created: bool


@dataclass(frozen=True)
class CustomerDailyTradeUsage:
    trades: int = 0
    commodity_volume: int = 0


class CustomerTradeLimitViolation(ValueError):
    def __init__(self, *, customer_user_id: int, relation_id: int | None, reason_code: str):
        self.customer_user_id = int(customer_user_id)
        self.relation_id = int(relation_id) if relation_id is not None else None
        self.reason_code = str(reason_code)
        super().__init__(self.reason_code)


class CustomerOfferLimitViolation(ValueError):
    def __init__(
        self,
        *,
        customer_user_id: int,
        relation_id: int | None,
        reason_code: str,
    ):
        self.customer_user_id = int(customer_user_id)
        self.relation_id = int(relation_id) if relation_id is not None else None
        self.reason_code = str(reason_code)
        super().__init__(self.reason_code)


def customer_offer_limit_failure_code(
    relation: CustomerRelation | object | None,
    *,
    quantity: int | str,
    is_wholesale: bool,
    lot_sizes: list[int] | tuple[int, ...] | None = None,
    now: datetime | None = None,
) -> str | None:
    """Return the machine-only reason an active customer cannot create an offer.

    Daily trade limits are deliberately excluded: they constrain completed
    trades, not publishing an offer. Tier-1 customers must satisfy their
    per-trade bounds both for the whole offer and for every selectable retail
    lot. Tier-2 customers cannot publish offers.
    """

    if relation is None:
        return None

    relation_status = getattr(
        getattr(relation, "status", None),
        "value",
        getattr(relation, "status", None),
    )
    if relation_status != CustomerRelationStatus.ACTIVE.value:
        return "relation_not_active"

    customer_tier = getattr(
        getattr(relation, "customer_tier", None),
        "value",
        getattr(relation, "customer_tier", None),
    )
    if customer_tier == CustomerTier.TIER_2.value:
        return "offer_not_allowed_for_tier"

    normalized_quantity = _normalize_non_negative_int(quantity, name="quantity")
    if normalized_quantity <= 0:
        return "quantity_not_positive"

    current_time = _as_utc_naive(now or utc_now())
    restricted_until = getattr(relation, "trading_restricted_until", None)
    if restricted_until is not None and _as_utc_naive(restricted_until) > current_time:
        return "temporarily_restricted"

    min_trade_quantity = getattr(relation, "min_trade_quantity", None)
    max_trade_quantity = getattr(relation, "max_trade_quantity", None)
    if min_trade_quantity is not None and normalized_quantity < int(min_trade_quantity):
        return "offer_below_minimum"
    if max_trade_quantity is not None and normalized_quantity > int(max_trade_quantity):
        return "offer_above_maximum"

    if not is_wholesale:
        for raw_lot_size in lot_sizes or ():
            lot_size = _normalize_non_negative_int(raw_lot_size, name="lot_size")
            if min_trade_quantity is not None and lot_size < int(min_trade_quantity):
                return "lot_below_minimum"
            if max_trade_quantity is not None and lot_size > int(max_trade_quantity):
                return "lot_above_maximum"
    return None


async def enforce_customer_offer_limits_for_creation(
    db: AsyncSession,
    *,
    customer_user_id: int,
    quantity: int | str,
    is_wholesale: bool,
    lot_sizes: list[int] | tuple[int, ...] | None = None,
    now: datetime | None = None,
) -> None:
    """Lock and enforce the active customer's offer-shape policy, if any."""

    normalized_customer_user_id = int(customer_user_id)
    result = await db.execute(
        select(CustomerRelation)
        .where(
            CustomerRelation.customer_user_id == normalized_customer_user_id,
            CustomerRelation.status == CustomerRelationStatus.ACTIVE,
            CustomerRelation.deleted_at.is_(None),
        )
        .order_by(CustomerRelation.id.asc())
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    relation = result.scalar_one_or_none()
    if relation is None:
        return

    failure_code = customer_offer_limit_failure_code(
        relation,
        quantity=quantity,
        is_wholesale=is_wholesale,
        lot_sizes=lot_sizes,
        now=now,
    )
    if failure_code is not None:
        raise CustomerOfferLimitViolation(
            customer_user_id=normalized_customer_user_id,
            relation_id=getattr(relation, "id", None),
            reason_code=failure_code,
        )


def mark_customer_invitation_for_authoritative_replay(
    relation: CustomerRelation,
    invitation: Invitation,
) -> None:
    """Advance Iran-owned rows so an exact retry repairs stale peer projections."""

    if current_server() != SERVER_IRAN:
        raise RuntimeError("customer_invitation_replay_requires_iran")
    now = utc_now()
    relation.sync_version = max(int(getattr(relation, "sync_version", 1) or 1), 1) + 1
    invitation.sync_version = max(int(getattr(invitation, "sync_version", 1) or 1), 1) + 1
    relation.updated_at = now
    invitation.updated_at = now


def _utcnow_naive():
    return utc_now().replace(tzinfo=None)


def _same_utc_moment(left: datetime | None, right: datetime | None) -> bool:
    def normalize(value: datetime | None) -> datetime | None:
        if value is None or value.tzinfo is None or value.utcoffset() is None:
            return value
        return value.astimezone(timezone.utc).replace(tzinfo=None)

    return normalize(left) == normalize(right)


def _normalize_mobile_number(value: str) -> str:
    return normalize_persian_numerals((value or "").strip())


def is_customer_invitation_token(token: str | None) -> bool:
    return bool((token or "").startswith(CUSTOMER_INVITATION_PREFIX))


def generate_customer_invitation_token() -> str:
    return CUSTOMER_INVITATION_PREFIX + secrets.token_hex(16)


def generate_customer_short_code() -> str:
    chars = string.ascii_letters + string.digits
    return "".join(secrets.choice(chars) for _ in range(8))


def _normalize_offer_type(offer_type: OfferType | str) -> str:
    value = offer_type.value if hasattr(offer_type, "value") else str(offer_type or "")
    normalized = value.strip().lower()
    if normalized not in {OfferType.BUY.value, OfferType.SELL.value}:
        raise ValueError("offer_type must be 'buy' or 'sell'")
    return normalized


def _normalize_decimal(value: object, *, name: str) -> Decimal:
    if isinstance(value, Decimal):
        return value
    try:
        return Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise ValueError(f"{name} is invalid") from exc


def _normalize_non_negative_int(value: object, *, name: str) -> int:
    try:
        normalized = int(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{name} is invalid") from exc
    if normalized < 0:
        raise ValueError(f"{name} must be non-negative")
    return normalized


def get_effective_max_customers(owner_user: User) -> int:
    raw_limit = getattr(owner_user, "max_customers", 5)
    try:
        normalized_limit = int(raw_limit)
    except (TypeError, ValueError):
        normalized_limit = 5
    return max(0, normalized_limit)


def _relation_status_value(value: object | None) -> str:
    return str(getattr(value, "value", value) or "").strip().lower()


def normalize_customer_management_name(value: object | None) -> str | None:
    normalized = str(value or "").strip()
    return normalized or None


def get_customer_management_name_from_relation(relation: CustomerRelation | object | None) -> str | None:
    if relation is None:
        return None
    status = getattr(relation, "status", CustomerRelationStatus.ACTIVE)
    if _relation_status_value(status) != CustomerRelationStatus.ACTIVE.value:
        return None
    return normalize_customer_management_name(getattr(relation, "management_name", None))


def customer_management_name_for_user_id(
    user_id: object,
    customer_relation_map: Mapping[int, CustomerRelation | object] | None,
) -> str | None:
    if not customer_relation_map:
        return None
    try:
        normalized_user_id = int(user_id)
    except (TypeError, ValueError):
        return None
    return get_customer_management_name_from_relation(customer_relation_map.get(normalized_user_id))


async def sweep_expired_pending_customer_relations(
    db: AsyncSession,
    *,
    owner_user_id: int | None = None,
    invitation_token: str | None = None,
) -> list[CustomerRelation]:
    if current_server() != SERVER_IRAN:
        raise RuntimeError("customer_relation_expiry_requires_iran")
    now = _utcnow_naive()
    stmt = (
        select(CustomerRelation)
        .where(
            CustomerRelation.status == CustomerRelationStatus.PENDING,
            CustomerRelation.deleted_at.is_(None),
            CustomerRelation.expires_at.is_not(None),
            CustomerRelation.expires_at <= now,
        )
        .order_by(
            CustomerRelation.invitation_token.asc(),
            CustomerRelation.id.asc(),
        )
    )
    if owner_user_id is not None:
        stmt = stmt.where(CustomerRelation.owner_user_id == owner_user_id)
    if invitation_token is not None:
        stmt = stmt.where(CustomerRelation.invitation_token == invitation_token)

    candidates = list((await db.execute(stmt)).scalars().all())
    expired_relations: list[CustomerRelation] = []
    missing_invitation_tokens: list[str] = []
    for candidate in candidates:
        relation_id = candidate.id
        relation_token = candidate.invitation_token
        invitation = await lock_invitation_for_transition(
            db,
            invitation_token=relation_token,
        )
        relation_stmt = (
            select(CustomerRelation)
            .where(
                CustomerRelation.id == relation_id,
                CustomerRelation.status == CustomerRelationStatus.PENDING,
                CustomerRelation.deleted_at.is_(None),
                CustomerRelation.expires_at.is_not(None),
                CustomerRelation.expires_at <= now,
            )
            .with_for_update()
        )
        relation = (await db.execute(relation_stmt)).scalar_one_or_none()
        if relation is None:
            continue
        relation.status = CustomerRelationStatus.EXPIRED
        relation.deleted_at = now
        expired_relations.append(relation)
        if invitation is not None and invitation.id is not None:
            await release_invitation_identity(db, invitation_id=invitation.id)
        else:
            missing_invitation_tokens.append(relation_token)

    if missing_invitation_tokens:
        await release_invitation_identities_for_tokens(
            db,
            invitation_tokens=missing_invitation_tokens,
        )

    return expired_relations


async def get_customer_relation_by_invitation_token(
    db: AsyncSession,
    invitation_token: str,
) -> CustomerRelation | None:
    stmt = (
        select(CustomerRelation)
        .options(
            joinedload(CustomerRelation.owner_user),
            joinedload(CustomerRelation.customer_user),
        )
        .where(CustomerRelation.invitation_token == invitation_token)
    )
    return (await db.execute(stmt)).scalar_one_or_none()


async def lock_customer_relation_for_registration(
    db: AsyncSession,
    invitation_token: str,
) -> CustomerRelation | None:
    """Lock one relation without taking ownership of commit or rollback."""
    stmt = (
        select(CustomerRelation)
        .where(CustomerRelation.invitation_token == invitation_token)
        .with_for_update()
    )
    return (await db.execute(stmt)).scalar_one_or_none()


def activate_customer_relation_for_registration(
    relation: CustomerRelation,
    *,
    user_id: int,
    activated_at: datetime,
) -> None:
    if relation.status != CustomerRelationStatus.PENDING or relation.deleted_at is not None:
        raise ValueError("customer_relation_not_pending")
    if relation.customer_user_id is not None:
        raise ValueError("customer_relation_already_bound")
    relation.customer_user_id = int(user_id)
    relation.status = CustomerRelationStatus.ACTIVE
    relation.activated_at = activated_at
    relation.deleted_at = None


async def get_pending_customer_relation_by_invitation_token(
    db: AsyncSession,
    invitation_token: str,
) -> CustomerRelation | None:
    if current_server() == SERVER_IRAN:
        expired_relations = await sweep_expired_pending_customer_relations(
            db,
            invitation_token=invitation_token,
        )
        if expired_relations:
            await db.commit()

    stmt = (
        select(CustomerRelation)
        .options(
            joinedload(CustomerRelation.owner_user),
            joinedload(CustomerRelation.customer_user),
        )
        .where(
            CustomerRelation.invitation_token == invitation_token,
            CustomerRelation.status == CustomerRelationStatus.PENDING,
            CustomerRelation.deleted_at.is_(None),
            CustomerRelation.expires_at.is_not(None),
            CustomerRelation.expires_at > _utcnow_naive(),
        )
    )
    return (await db.execute(stmt)).scalar_one_or_none()


async def get_active_customer_relation_for_customer(
    db: AsyncSession,
    customer_user_id: int,
) -> CustomerRelation | None:
    stmt = (
        select(CustomerRelation)
        .options(
            joinedload(CustomerRelation.owner_user),
            joinedload(CustomerRelation.customer_user),
        )
        .where(
            CustomerRelation.customer_user_id == customer_user_id,
            CustomerRelation.status == CustomerRelationStatus.ACTIVE,
            CustomerRelation.deleted_at.is_(None),
        )
        .order_by(CustomerRelation.id.asc())
    )
    return (await db.execute(stmt)).scalar_one_or_none()


async def get_active_customer_relation_for_user(
    db: AsyncSession,
    user_id: int,
) -> CustomerRelation | None:
    return await get_active_customer_relation_for_customer(db, user_id)


async def get_owner_for_customer(
    db: AsyncSession,
    customer_user_id: int,
) -> User | None:
    relation = await get_active_customer_relation_for_customer(db, customer_user_id)
    if relation is None:
        return None
    return relation.owner_user


async def is_user_customer(db: AsyncSession, user_id: int) -> bool:
    return await get_active_customer_relation_for_customer(db, user_id) is not None


async def list_active_customers_for_owner(
    db: AsyncSession,
    owner_user_id: int,
) -> list[CustomerRelation]:
    stmt = (
        select(CustomerRelation)
        .options(joinedload(CustomerRelation.customer_user))
        .where(
            CustomerRelation.owner_user_id == owner_user_id,
            CustomerRelation.status == CustomerRelationStatus.ACTIVE,
            CustomerRelation.deleted_at.is_(None),
        )
        .order_by(CustomerRelation.created_at.asc(), CustomerRelation.id.asc())
    )
    return list((await db.execute(stmt)).scalars().all())


async def list_owner_customer_relations(
    db: AsyncSession,
    owner_user_id: int,
) -> list[CustomerRelation]:
    if current_server() == SERVER_IRAN:
        expired_relations = await sweep_expired_pending_customer_relations(db, owner_user_id=owner_user_id)
        if expired_relations:
            await db.commit()

    current_time = _utcnow_naive()
    visible_status = or_(
        CustomerRelation.status == CustomerRelationStatus.ACTIVE,
        and_(
            CustomerRelation.status == CustomerRelationStatus.PENDING,
            or_(
                CustomerRelation.expires_at.is_(None),
                CustomerRelation.expires_at > current_time,
            ),
        ),
    )

    stmt = (
        select(CustomerRelation)
        .options(joinedload(CustomerRelation.customer_user))
        .where(
            CustomerRelation.owner_user_id == owner_user_id,
            CustomerRelation.deleted_at.is_(None),
            visible_status,
        )
        .order_by(CustomerRelation.created_at.desc(), CustomerRelation.id.desc())
    )
    return list((await db.execute(stmt)).scalars().all())


async def load_customer_relation_invitation_map(
    db: AsyncSession,
    invitation_tokens: list[str] | tuple[str, ...] | set[str],
) -> dict[str, Invitation]:
    normalized_tokens = [token.strip() for token in invitation_tokens if isinstance(token, str) and token.strip()]
    if not normalized_tokens:
        return {}

    stmt = select(Invitation).where(Invitation.token.in_(normalized_tokens))
    invitations = list((await db.execute(stmt)).scalars().all())
    return {invitation.token: invitation for invitation in invitations if getattr(invitation, "token", None)}


def _normalize_customer_tier_input(value: CustomerTier | str | None) -> CustomerTier:
    raw_value = getattr(value, "value", value)
    normalized = str(raw_value or CustomerTier.TIER_1.value).strip().lower()
    try:
        return CustomerTier(normalized)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="سطح مشتری نامعتبر است") from exc


def _normalize_customer_commission_rate(
    value: Decimal | float | int | str | None,
    *,
    customer_tier: CustomerTier,
) -> Decimal | None:
    if customer_tier != CustomerTier.TIER_2:
        return None
    if value is None or str(value).strip() == "":
        return None
    try:
        normalized = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise HTTPException(status_code=400, detail="نرخ کارمزد مشتری نامعتبر است") from exc
    if normalized < 0 or normalized > 100:
        raise HTTPException(status_code=400, detail="نرخ کارمزد مشتری باید بین ۰ تا ۱۰۰ باشد")
    return normalized.quantize(Decimal("0.01"))


def _normalize_customer_commodity_commissions(
    value: object,
    *,
    customer_tier: CustomerTier,
    valid_commodity_ids: set[int] | None = None,
) -> dict[str, int] | None:
    if customer_tier != CustomerTier.TIER_2:
        return None
    if value is None:
        return None
    if not isinstance(value, Mapping):
        raise HTTPException(status_code=400, detail="کمیسیون کالاهای مشتری نامعتبر است")

    normalized_pairs: dict[int, int] = {}
    for raw_key, raw_amount in value.items():
        if isinstance(raw_key, bool):
            raise HTTPException(status_code=400, detail="کمیسیون کالاهای مشتری نامعتبر است")
        key_text = normalize_persian_numerals(str(raw_key or "")).strip()
        if not _INTEGER_ONLY_PATTERN.fullmatch(key_text):
            raise HTTPException(status_code=400, detail="کمیسیون کالاهای مشتری نامعتبر است")
        commodity_id = int(key_text)
        if commodity_id <= 0:
            raise HTTPException(status_code=400, detail="کمیسیون کالاهای مشتری نامعتبر است")
        if valid_commodity_ids is not None and commodity_id not in valid_commodity_ids:
            raise HTTPException(status_code=400, detail="کالای انتخاب‌شده برای کمیسیون معتبر نیست")

        if raw_amount is None or (isinstance(raw_amount, str) and raw_amount.strip() == ""):
            continue
        if isinstance(raw_amount, bool):
            raise HTTPException(
                status_code=400,
                detail="مبلغ کمیسیون هر کالا باید عدد صحیح نامنفی (به هزار تومان) بین ۰ تا ۵۰۰٬۰۰۰ باشد",
            )
        if isinstance(raw_amount, float):
            if not raw_amount.is_integer():
                raise HTTPException(
                    status_code=400,
                    detail="مبلغ کمیسیون هر کالا باید عدد صحیح نامنفی (به هزار تومان) بین ۰ تا ۵۰۰٬۰۰۰ باشد",
                )
            amount_text = str(int(raw_amount))
        elif isinstance(raw_amount, int):
            amount_text = str(raw_amount)
        else:
            amount_text = (
                normalize_persian_numerals(str(raw_amount))
                .strip()
                .replace(" ", "")
                .replace("\u066c", "")
                .replace(",", "")
                .replace("،", "")
            )
        if not _INTEGER_ONLY_PATTERN.fullmatch(amount_text):
            raise HTTPException(
                status_code=400,
                detail="مبلغ کمیسیون هر کالا باید عدد صحیح نامنفی (به هزار تومان) بین ۰ تا ۵۰۰٬۰۰۰ باشد",
            )
        amount = int(amount_text)
        if amount < 0 or amount > MAX_CUSTOMER_COMMISSION_THOUSAND_TOMAN:
            raise HTTPException(
                status_code=400,
                detail="مبلغ کمیسیون هر کالا باید عدد صحیح نامنفی (به هزار تومان) بین ۰ تا ۵۰۰٬۰۰۰ باشد",
            )
        normalized_pairs[commodity_id] = amount

    return {str(cid): normalized_pairs[cid] for cid in sorted(normalized_pairs)}


async def _load_valid_commodity_ids(db: AsyncSession) -> set[int]:
    result = await db.execute(select(Commodity.id))
    return {int(cid) for cid in result.scalars().all() if cid is not None}


def resolve_customer_commodity_commission(
    relation: CustomerRelation | object | None,
    commodity_id: int | None,
    *,
    require_active: bool = True,
) -> tuple[int | None, Decimal | None]:
    if relation is None:
        return 0, None
    relation_status = getattr(
        getattr(relation, "status", None),
        "value",
        getattr(relation, "status", None),
    )
    relation_tier = getattr(
        getattr(relation, "customer_tier", None),
        "value",
        getattr(relation, "customer_tier", None),
    )
    if require_active and relation_status != CustomerRelationStatus.ACTIVE.value:
        return 0, None
    if relation_tier != CustomerTier.TIER_2.value:
        return 0, None

    commodity_commissions = getattr(relation, "commodity_commissions", None)
    if isinstance(commodity_commissions, Mapping) and len(commodity_commissions) > 0:
        if commodity_id is not None:
            key = str(int(commodity_id))
            if key in commodity_commissions and commodity_commissions[key] is not None:
                return int(commodity_commissions[key]), None
        return 0, None

    legacy_rate = getattr(relation, "commission_rate", None)
    if legacy_rate is not None:
        normalized_legacy = _normalize_decimal(legacy_rate, name="commission_rate")
        if normalized_legacy > 0:
            return None, normalized_legacy
    return 0, None


def _normalize_optional_customer_limit(value: object, *, name: str) -> int | None:
    if value is None or value == "":
        return None
    try:
        normalized = int(value)
    except (TypeError, ValueError) as exc:
        raise HTTPException(status_code=400, detail=f"{name} نامعتبر است") from exc
    if normalized < 0:
        raise HTTPException(status_code=400, detail=f"{name} باید صفر یا بیشتر باشد")
    return normalized


def _validate_customer_trade_limit_bounds(*, min_trade_quantity: int | None, max_trade_quantity: int | None) -> None:
    if (
        min_trade_quantity is not None
        and max_trade_quantity is not None
        and min_trade_quantity > max_trade_quantity
    ):
        raise HTTPException(status_code=400, detail="حداقل مقدار معامله نمی‌تواند از حداکثر بیشتر باشد")


def _canonical_customer_error(exc: CanonicalInvitationCreationError) -> HTTPException:
    if exc.code == "user_identity_exists":
        return HTTPException(status_code=400, detail="کاربری با این نام کاربری یا موبایل قبلاً ثبت شده است")
    if exc.code == "iran_authority_required":
        return HTTPException(status_code=403, detail="Invitation creation is Iran-authoritative")
    if exc.code == "invalid_identity":
        return HTTPException(status_code=400, detail="شماره موبایل یا نام کاربری نامعتبر است")
    return HTTPException(status_code=409, detail="یک دعوت فعال با این نام کاربری یا موبایل وجود دارد")


async def create_or_reuse_owner_customer_relation(
    db: AsyncSession,
    *,
    owner_user: User,
    account_name: str,
    management_name: str,
    mobile_number: str,
    customer_tier: CustomerTier | str = CustomerTier.TIER_1,
    commission_rate: Decimal | float | int | str | None = None,
    commodity_commissions: Mapping[str, object] | None = None,
    min_trade_quantity: int | None = None,
    max_trade_quantity: int | None = None,
    max_daily_trades: int | None = None,
    max_daily_commodity_volume: int | None = None,
) -> CustomerRelationCreationResult:
    normalized_account_name = normalize_account_name((account_name or "").strip())
    normalized_mobile = _normalize_mobile_number(mobile_number)
    normalized_management_name = (management_name or "").strip()
    normalized_tier = _normalize_customer_tier_input(customer_tier)
    normalized_min_trade = _normalize_optional_customer_limit(min_trade_quantity, name="حداقل مقدار معامله")
    normalized_max_trade = _normalize_optional_customer_limit(max_trade_quantity, name="حداکثر مقدار معامله")
    normalized_max_daily_trades = _normalize_optional_customer_limit(max_daily_trades, name="حداکثر تعداد معاملات روزانه")
    normalized_max_daily_volume = _normalize_optional_customer_limit(max_daily_commodity_volume, name="حداکثر حجم روزانه")
    normalized_commodity_commissions = _normalize_customer_commodity_commissions(
        commodity_commissions,
        customer_tier=normalized_tier,
        valid_commodity_ids=None,
    )
    if normalized_commodity_commissions:
        valid_commodity_ids = await _load_valid_commodity_ids(db)
        normalized_commodity_commissions = _normalize_customer_commodity_commissions(
            commodity_commissions,
            customer_tier=normalized_tier,
            valid_commodity_ids=valid_commodity_ids,
        )
    if normalized_commodity_commissions:
        normalized_commission_rate = None
    else:
        normalized_commission_rate = _normalize_customer_commission_rate(
            commission_rate,
            customer_tier=normalized_tier,
        )

    if not normalized_account_name:
        raise HTTPException(status_code=400, detail="نام کاربری نامعتبر است")
    if not normalized_management_name:
        raise HTTPException(status_code=400, detail="نام مدیریتی مشتری الزامی است")
    if not normalized_mobile.startswith("09") or len(normalized_mobile) != 11:
        raise HTTPException(status_code=400, detail="شماره موبایل نامعتبر است")
    _validate_customer_trade_limit_bounds(
        min_trade_quantity=normalized_min_trade,
        max_trade_quantity=normalized_max_trade,
    )

    try:
        creation = await create_or_reuse_canonical_invitation(
            db,
            creator_user_id=owner_user.id,
            account_name=normalized_account_name,
            mobile_number=normalized_mobile,
            role=UserRole.STANDARD,
            kind=InvitationKind.CUSTOMER,
        )
        invitation = creation.invitation
        if not creation.created:
            relation_stmt = (
                select(CustomerRelation)
                .where(CustomerRelation.invitation_token == invitation.token)
                .with_for_update()
            )
            relation = (await db.execute(relation_stmt)).scalar_one_or_none()
            exact_retry = bool(
                relation
                and relation.owner_user_id == owner_user.id
                and relation.created_by_user_id == owner_user.id
                and relation.customer_user_id is None
                and relation.deleted_at is None
                and relation.status == CustomerRelationStatus.PENDING
                and relation.management_name == normalized_management_name
                and relation.customer_tier == normalized_tier
                and relation.commission_rate == normalized_commission_rate
                and (getattr(relation, "commodity_commissions", None) or None) == (normalized_commodity_commissions or None)
                and relation.min_trade_quantity == normalized_min_trade
                and relation.max_trade_quantity == normalized_max_trade
                and relation.max_daily_trades == normalized_max_daily_trades
                and relation.max_daily_commodity_volume == normalized_max_daily_volume
                and _same_utc_moment(relation.expires_at, invitation.expires_at)
            )
            if not exact_retry:
                raise HTTPException(status_code=409, detail="دعوت مشتری فعال با اطلاعات متفاوت وجود دارد")
            await prepare_invitation_sms_delivery(
                db,
                invitation=invitation,
                enabled=invitation_sms_enabled(
                    InvitationKind.CUSTOMER,
                    customer_tier=relation.customer_tier,
                ),
                newly_created=False,
            )
            await db.commit()
            return CustomerRelationCreationResult(relation=relation, invitation=invitation, created=False)

        await validate_customer_capacity(db, owner_user)
        duplicate_management_stmt = select(CustomerRelation).where(
            CustomerRelation.owner_user_id == owner_user.id,
            CustomerRelation.deleted_at.is_(None),
            CustomerRelation.management_name == normalized_management_name,
        )
        if (await db.execute(duplicate_management_stmt)).scalar_one_or_none():
            raise HTTPException(status_code=400, detail="این نام مدیریتی قبلاً برای یکی از مشتریان این مالک استفاده شده است")

        relation = CustomerRelation(
            owner_user_id=owner_user.id,
            customer_user_id=None,
            created_by_user_id=owner_user.id,
            invitation_token=invitation.token,
            management_name=normalized_management_name,
            customer_tier=normalized_tier,
            commission_rate=normalized_commission_rate,
            commodity_commissions=normalized_commodity_commissions,
            min_trade_quantity=normalized_min_trade,
            max_trade_quantity=normalized_max_trade,
            max_daily_trades=normalized_max_daily_trades,
            max_daily_commodity_volume=normalized_max_daily_volume,
            status=CustomerRelationStatus.PENDING,
            expires_at=invitation.expires_at,
        )
        db.add(relation)
        await prepare_invitation_sms_delivery(
            db,
            invitation=invitation,
            enabled=invitation_sms_enabled(
                InvitationKind.CUSTOMER,
                customer_tier=normalized_tier,
            ),
            newly_created=True,
        )
        await db.commit()
        await db.refresh(invitation)
        await db.refresh(relation)
        return CustomerRelationCreationResult(relation=relation, invitation=invitation, created=True)
    except CanonicalInvitationCreationError as exc:
        await db.rollback()
        raise _canonical_customer_error(exc) from exc
    except Exception:
        await db.rollback()
        raise


async def create_owner_customer_relation(
    db: AsyncSession,
    *,
    owner_user: User,
    account_name: str,
    management_name: str,
    mobile_number: str,
    customer_tier: CustomerTier | str = CustomerTier.TIER_1,
    commission_rate: Decimal | float | int | str | None = None,
    commodity_commissions: Mapping[str, object] | None = None,
    min_trade_quantity: int | None = None,
    max_trade_quantity: int | None = None,
    max_daily_trades: int | None = None,
    max_daily_commodity_volume: int | None = None,
) -> tuple[CustomerRelation, Invitation]:
    result = await create_or_reuse_owner_customer_relation(
        db,
        owner_user=owner_user,
        account_name=account_name,
        management_name=management_name,
        mobile_number=mobile_number,
        customer_tier=customer_tier,
        commission_rate=commission_rate,
        commodity_commissions=commodity_commissions,
        min_trade_quantity=min_trade_quantity,
        max_trade_quantity=max_trade_quantity,
        max_daily_trades=max_daily_trades,
        max_daily_commodity_volume=max_daily_commodity_volume,
    )
    return result.relation, result.invitation


async def cancel_pending_customer_relation(
    db: AsyncSession,
    *,
    owner_user_id: int,
    relation_id: int,
) -> CustomerRelation:
    candidate_stmt = select(CustomerRelation.invitation_token).where(
        CustomerRelation.id == relation_id,
        CustomerRelation.owner_user_id == owner_user_id,
    )
    invitation_token = (await db.execute(candidate_stmt)).scalar_one_or_none()
    if invitation_token is None:
        raise HTTPException(status_code=404, detail="رابطه مشتری یافت نشد")
    invitation = await lock_invitation_for_transition(
        db,
        invitation_token=invitation_token,
    )
    relation_stmt = (
        select(CustomerRelation)
        .where(
            CustomerRelation.id == relation_id,
            CustomerRelation.owner_user_id == owner_user_id,
        )
        .with_for_update()
    )
    relation = (await db.execute(relation_stmt)).scalar_one_or_none()
    if relation is None:
        raise HTTPException(status_code=404, detail="رابطه مشتری یافت نشد")
    if relation.deleted_at is not None or relation.status != CustomerRelationStatus.PENDING:
        raise HTTPException(status_code=400, detail="فقط دعوت مشتری pending قابل لغو است")
    if invitation is not None and (
        invitation.is_used or getattr(invitation, "revoked_at", None) is not None
    ):
        raise HTTPException(status_code=400, detail="فقط دعوت مشتری pending قابل لغو است")

    now = _utcnow_naive()
    relation.status = CustomerRelationStatus.REVOKED
    relation.deleted_at = now

    if invitation:
        soft_revoke_invitation(invitation, revoked_at=now)
        if getattr(invitation, "id", None) is not None:
            await release_invitation_identity(db, invitation_id=invitation.id)

    await db.commit()
    await db.refresh(relation)
    return relation


async def _lock_owner_customer_relation_delete_transition(
    db: AsyncSession,
    *,
    owner_user_id: int,
    relation_id: int,
) -> tuple[Invitation | None, CustomerRelation]:
    candidate_stmt = select(CustomerRelation.invitation_token).where(
        CustomerRelation.id == relation_id,
        CustomerRelation.owner_user_id == owner_user_id,
    )
    invitation_token = (await db.execute(candidate_stmt)).scalar_one_or_none()
    if invitation_token is None:
        raise HTTPException(status_code=404, detail="رابطه مشتری یافت نشد")

    invitation = await lock_invitation_for_transition(
        db,
        invitation_token=invitation_token,
    )
    relation_stmt = (
        select(CustomerRelation)
        .options(selectinload(CustomerRelation.customer_user))
        .where(
            CustomerRelation.id == relation_id,
            CustomerRelation.owner_user_id == owner_user_id,
        )
        .with_for_update(of=CustomerRelation)
        .execution_options(populate_existing=True)
    )
    relation = (await db.execute(relation_stmt)).scalar_one_or_none()
    if relation is None:
        raise HTTPException(status_code=404, detail="رابطه مشتری یافت نشد")
    if relation.invitation_token != invitation_token:
        raise HTTPException(status_code=409, detail=OWNER_CUSTOMER_RELATION_DELETE_CONFLICT_DETAIL)
    return invitation, relation


def _customer_relation_has_live_linked_account(relation: CustomerRelation) -> bool:
    customer_user = getattr(relation, "customer_user", None)
    return bool(
        getattr(relation, "customer_user_id", None) is not None
        and customer_user is not None
        and not getattr(customer_user, "is_deleted", False)
    )


def _raise_customer_relation_delete_conflict() -> None:
    raise HTTPException(status_code=409, detail=OWNER_CUSTOMER_RELATION_DELETE_CONFLICT_DETAIL)


async def unlink_owner_customer_relation(
    db: AsyncSession,
    *,
    owner_user_id: int,
    relation_id: int,
    expected_action: OwnerCustomerRelationDeleteAction,
) -> CustomerRelation:
    invitation, relation = await _lock_owner_customer_relation_delete_transition(
        db,
        owner_user_id=owner_user_id,
        relation_id=relation_id,
    )
    has_live_linked_account = _customer_relation_has_live_linked_account(relation)
    is_open = relation.deleted_at is None

    if expected_action == "cancel-pending":
        invitation_is_pending = bool(
            invitation is not None
            and not getattr(invitation, "is_used", False)
            and getattr(invitation, "revoked_at", None) is None
            and derive_invitation_state(invitation, now=utc_now()) == InvitationDerivedState.PENDING
        )
        if not (
            is_open
            and relation.status == CustomerRelationStatus.PENDING
            and not has_live_linked_account
            and invitation_is_pending
        ):
            _raise_customer_relation_delete_conflict()

        now = _utcnow_naive()
        relation.status = CustomerRelationStatus.REVOKED
        relation.deleted_at = now
        soft_revoke_invitation(invitation, revoked_at=now)
        await release_invitation_identity(db, invitation_id=invitation.id)
        await db.commit()
        await db.refresh(relation)
        return relation

    if expected_action == "delete-relation":
        if not (
            is_open
            and relation.status == CustomerRelationStatus.ACTIVE
            and not has_live_linked_account
        ):
            _raise_customer_relation_delete_conflict()
        await release_invitation_identities_for_tokens(
            db,
            invitation_tokens=[relation.invitation_token],
        )
    elif expected_action == "delete-account":
        if not (
            is_open
            and relation.status == CustomerRelationStatus.ACTIVE
            and has_live_linked_account
        ):
            _raise_customer_relation_delete_conflict()
        from core.services.user_deletion_service import delete_user_account

        await delete_user_account(db, relation.customer_user)
    else:
        _raise_customer_relation_delete_conflict()

    now = _utcnow_naive()
    relation.status = CustomerRelationStatus.DELETED
    relation.deleted_at = now

    await db.commit()
    await db.refresh(relation)
    return relation


async def update_owner_customer_relation(
    db: AsyncSession,
    *,
    owner_user_id: int,
    relation_id: int,
    update_data: dict[str, object],
) -> CustomerRelation:
    stmt = select(CustomerRelation).where(
        CustomerRelation.id == relation_id,
        CustomerRelation.owner_user_id == owner_user_id,
    )
    relation = (await db.execute(stmt)).scalar_one_or_none()
    if not relation:
        raise HTTPException(status_code=404, detail="رابطه مشتری یافت نشد")
    if relation.deleted_at is not None or relation.status not in CAPACITY_TRACKED_CUSTOMER_RELATION_STATUSES:
        raise HTTPException(status_code=400, detail="فقط مشتری pending یا active قابل ویرایش است")

    current_tier = _normalize_customer_tier_input(getattr(relation, "customer_tier", CustomerTier.TIER_1))
    if "customer_tier" in update_data:
        current_tier = _normalize_customer_tier_input(update_data.get("customer_tier"))
        relation.customer_tier = current_tier

    if "commodity_commissions" in update_data or "customer_tier" in update_data:
        if current_tier != CustomerTier.TIER_2:
            relation.commodity_commissions = None
            relation.commission_rate = None
        elif "commodity_commissions" in update_data:
            raw_commodity_commissions = update_data.get("commodity_commissions")
            normalized_cc = _normalize_customer_commodity_commissions(
                raw_commodity_commissions,
                customer_tier=current_tier,
                valid_commodity_ids=None,
            )
            if normalized_cc:
                valid_commodity_ids = await _load_valid_commodity_ids(db)
                normalized_cc = _normalize_customer_commodity_commissions(
                    raw_commodity_commissions,
                    customer_tier=current_tier,
                    valid_commodity_ids=valid_commodity_ids,
                )
            relation.commodity_commissions = normalized_cc
            explicit_commission_rate = update_data.get("commission_rate")
            if explicit_commission_rate is None or str(explicit_commission_rate).strip() == "":
                relation.commission_rate = None

    if "commission_rate" in update_data or "customer_tier" in update_data:
        if not (
            "commodity_commissions" in update_data
            and current_tier == CustomerTier.TIER_2
            and (update_data.get("commission_rate") is None or str(update_data.get("commission_rate")).strip() == "")
        ):
            commission_input = update_data.get("commission_rate", getattr(relation, "commission_rate", None))
            relation.commission_rate = _normalize_customer_commission_rate(
                commission_input,
                customer_tier=current_tier,
            )

    if "min_trade_quantity" in update_data:
        relation.min_trade_quantity = _normalize_optional_customer_limit(
            update_data.get("min_trade_quantity"),
            name="حداقل مقدار معامله",
        )
    if "max_trade_quantity" in update_data:
        relation.max_trade_quantity = _normalize_optional_customer_limit(
            update_data.get("max_trade_quantity"),
            name="حداکثر مقدار معامله",
        )
    _validate_customer_trade_limit_bounds(
        min_trade_quantity=getattr(relation, "min_trade_quantity", None),
        max_trade_quantity=getattr(relation, "max_trade_quantity", None),
    )

    if "max_daily_trades" in update_data:
        relation.max_daily_trades = _normalize_optional_customer_limit(
            update_data.get("max_daily_trades"),
            name="حداکثر تعداد معاملات روزانه",
        )
    if "max_daily_commodity_volume" in update_data:
        relation.max_daily_commodity_volume = _normalize_optional_customer_limit(
            update_data.get("max_daily_commodity_volume"),
            name="حداکثر حجم روزانه",
        )

    await db.commit()
    await db.refresh(relation)
    return relation


async def count_capacity_tracked_customers_for_owner(
    db: AsyncSession,
    owner_user_id: int,
) -> int:
    stmt = select(func.count(CustomerRelation.id)).where(
        CustomerRelation.owner_user_id == owner_user_id,
        CustomerRelation.status.in_(CAPACITY_TRACKED_CUSTOMER_RELATION_STATUSES),
        CustomerRelation.deleted_at.is_(None),
    )
    return int((await db.execute(stmt)).scalar_one() or 0)


async def validate_customer_capacity(
    db: AsyncSession,
    owner_user: User,
    *,
    additional_slots: int = 1,
) -> tuple[int, int]:
    await sweep_expired_pending_customer_relations(db, owner_user_id=owner_user.id)
    current_count = await count_capacity_tracked_customers_for_owner(db, owner_user.id)
    max_customers = get_effective_max_customers(owner_user)
    requested_total = current_count + max(0, additional_slots)
    if requested_total > max_customers:
        raise HTTPException(
            status_code=400,
            detail="Owner has reached the maximum number of customers",
        )
    return current_count, max_customers


async def validate_owner_customer_capacity(
    db: AsyncSession,
    owner_user: User,
    *,
    additional_slots: int = 1,
) -> tuple[int, int]:
    return await validate_customer_capacity(db, owner_user, additional_slots=additional_slots)


def round_customer_price(adjusted_price: Decimal | int | str, offer_type: OfferType | str) -> int:
    normalized_price = _normalize_decimal(adjusted_price, name="adjusted_price")
    normalized_offer_type = _normalize_offer_type(offer_type)
    rounding_mode = ROUND_FLOOR if normalized_offer_type == OfferType.BUY.value else ROUND_CEILING
    rounded_units = (normalized_price / PRICE_ROUNDING_UNIT).to_integral_value(rounding=rounding_mode)
    return int(rounded_units * PRICE_ROUNDING_UNIT)


def apply_customer_commission(
    raw_price: Decimal | int | str,
    rate: Decimal | float | int | str | None,
    offer_type: OfferType | str,
) -> int:
    normalized_price = _normalize_decimal(raw_price, name="raw_price")
    normalized_offer_type = _normalize_offer_type(offer_type)
    if normalized_price <= 0:
        raise ValueError("raw_price must be positive")

    if rate is None:
        return int(normalized_price)

    normalized_rate = _normalize_decimal(rate, name="rate")
    if normalized_rate <= 0:
        return int(normalized_price)

    delta = normalized_price * normalized_rate / Decimal("100")
    adjusted_price = normalized_price - delta if normalized_offer_type == OfferType.BUY.value else normalized_price + delta
    return round_customer_price(adjusted_price, normalized_offer_type)


def apply_customer_fixed_commission(
    raw_price: Decimal | int | str,
    commission_thousand_toman: int | None,
    offer_type: OfferType | str,
    *,
    clamp_min_price: bool = False,
) -> int:
    normalized_price = int(_normalize_decimal(raw_price, name="raw_price"))
    normalized_offer_type = _normalize_offer_type(offer_type)
    if normalized_price <= 0:
        raise ValueError("raw_price must be positive")
    if commission_thousand_toman is None:
        return normalized_price
    if isinstance(commission_thousand_toman, bool) or not isinstance(commission_thousand_toman, int):
        raise ValueError("commission_thousand_toman must be an integer")
    if commission_thousand_toman < 0:
        raise ValueError("commission_thousand_toman must be non-negative")
    if commission_thousand_toman == 0:
        return normalized_price
    if normalized_offer_type == OfferType.SELL.value:
        return normalized_price + commission_thousand_toman
    adjusted = normalized_price - commission_thousand_toman
    if adjusted <= 0:
        if clamp_min_price:
            return 1
        raise ValueError("customer_commission_exceeds_raw_price")
    return adjusted


def apply_customer_commission_for_commodity(
    raw_price: Decimal | int | str,
    relation: CustomerRelation | object | None,
    offer_type: OfferType | str,
    commodity_id: int | None,
    *,
    clamp_min_price: bool = False,
    require_active: bool = True,
) -> int:
    fixed_thousand_toman, legacy_percent_rate = resolve_customer_commodity_commission(
        relation,
        commodity_id,
        require_active=require_active,
    )
    if fixed_thousand_toman is not None:
        return apply_customer_fixed_commission(
            raw_price,
            fixed_thousand_toman,
            offer_type,
            clamp_min_price=clamp_min_price,
        )
    if legacy_percent_rate is not None:
        return apply_customer_commission(raw_price, legacy_percent_rate, offer_type)
    return int(_normalize_decimal(raw_price, name="raw_price"))


def build_customer_offer_read_model(
    *,
    raw_price: Decimal | int | str,
    offer_type: OfferType | str,
    commodity_id: int | None = None,
    viewer_user_id: int | None = None,
    offer_owner_relation: CustomerRelation | object | None = None,
    viewer_customer_relation: CustomerRelation | object | None = None,
) -> CustomerOfferReadModel:
    normalized_raw_price = int(_normalize_decimal(raw_price, name="raw_price"))
    if normalized_raw_price <= 0:
        raise ValueError("raw_price must be positive")

    normalized_offer_type = _normalize_offer_type(offer_type)

    owner_relation_status = getattr(getattr(offer_owner_relation, "status", None), "value", getattr(offer_owner_relation, "status", None))
    owner_relation_tier = getattr(getattr(offer_owner_relation, "customer_tier", None), "value", getattr(offer_owner_relation, "customer_tier", None))
    owner_user_id = getattr(offer_owner_relation, "owner_user_id", None)
    customer_badge_visible = (
        offer_owner_relation is not None
        and owner_relation_status == CustomerRelationStatus.ACTIVE.value
        and viewer_user_id is not None
        and owner_user_id == viewer_user_id
    )

    viewer_relation_status = getattr(getattr(viewer_customer_relation, "status", None), "value", getattr(viewer_customer_relation, "status", None))
    viewer_relation_tier = getattr(getattr(viewer_customer_relation, "customer_tier", None), "value", getattr(viewer_customer_relation, "customer_tier", None))
    if viewer_relation_status == CustomerRelationStatus.ACTIVE.value and viewer_relation_tier == "tier2":
        viewer_effective_price = apply_customer_commission_for_commodity(
            normalized_raw_price,
            viewer_customer_relation,
            normalized_offer_type,
            commodity_id,
            clamp_min_price=True,
        )
    else:
        viewer_effective_price = normalized_raw_price

    return CustomerOfferReadModel(
        raw_price=normalized_raw_price,
        market_published_price=normalized_raw_price,
        viewer_effective_price=viewer_effective_price,
        customer_badge_visible=customer_badge_visible,
        customer_management_name=getattr(offer_owner_relation, "management_name", None) if customer_badge_visible else None,
        customer_tier=owner_relation_tier if customer_badge_visible else None,
    )


async def load_offer_customer_read_context(
    db: AsyncSession,
    *,
    offer_owner_user_ids: list[int] | tuple[int, ...] | set[int],
    viewer_user_id: int | None,
) -> tuple[dict[int, CustomerRelation], CustomerRelation | None]:
    normalized_offer_owner_ids: list[int] = []
    seen_owner_ids: set[int] = set()
    for raw_user_id in offer_owner_user_ids:
        try:
            normalized_user_id = int(raw_user_id)
        except (TypeError, ValueError):
            continue
        if normalized_user_id <= 0 or normalized_user_id in seen_owner_ids:
            continue
        seen_owner_ids.add(normalized_user_id)
        normalized_offer_owner_ids.append(normalized_user_id)

    owner_relation_map: dict[int, CustomerRelation] = {}
    if normalized_offer_owner_ids:
        owner_relation_stmt = select(CustomerRelation).where(
            CustomerRelation.customer_user_id.in_(normalized_offer_owner_ids),
            CustomerRelation.status == CustomerRelationStatus.ACTIVE,
            CustomerRelation.deleted_at.is_(None),
        )
        owner_relations = list((await db.execute(owner_relation_stmt)).scalars().all())
        owner_relation_map = {
            relation.customer_user_id: relation
            for relation in owner_relations
            if relation.customer_user_id is not None
        }

    viewer_relation: CustomerRelation | None = None
    if viewer_user_id is not None:
        viewer_relation = owner_relation_map.get(viewer_user_id)
        if viewer_relation is None:
            viewer_relation_stmt = (
                select(CustomerRelation)
                .where(
                    CustomerRelation.customer_user_id == viewer_user_id,
                    CustomerRelation.status == CustomerRelationStatus.ACTIVE,
                    CustomerRelation.deleted_at.is_(None),
                )
                .order_by(CustomerRelation.id.asc())
            )
            viewer_relation = (await db.execute(viewer_relation_stmt)).scalar_one_or_none()

    return owner_relation_map, viewer_relation


def _as_utc_naive(value: datetime) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        return value
    return value.astimezone(timezone.utc).replace(tzinfo=None)


def _customer_trade_limit_failure_code(
    relation: CustomerRelation | object | None,
    *,
    quantity: int | str,
    trades_today: int = 0,
    commodity_volume_today: int = 0,
    now: datetime | None = None,
) -> str | None:
    if relation is None:
        return "relation_required"

    relation_status = getattr(getattr(relation, "status", None), "value", getattr(relation, "status", None))
    if relation_status != CustomerRelationStatus.ACTIVE.value:
        return "relation_not_active"

    normalized_quantity = _normalize_non_negative_int(quantity, name="quantity")
    if normalized_quantity <= 0:
        return "quantity_not_positive"

    current_time = _as_utc_naive(now or utc_now())
    restricted_until = getattr(relation, "trading_restricted_until", None)
    if restricted_until is not None and _as_utc_naive(restricted_until) > current_time:
        return "temporarily_restricted"

    min_trade_quantity = getattr(relation, "min_trade_quantity", None)
    if min_trade_quantity is not None and normalized_quantity < int(min_trade_quantity):
        return "below_minimum"

    max_trade_quantity = getattr(relation, "max_trade_quantity", None)
    if max_trade_quantity is not None and normalized_quantity > int(max_trade_quantity):
        return "above_maximum"

    normalized_trades_today = _normalize_non_negative_int(trades_today, name="trades_today")
    max_daily_trades = getattr(relation, "max_daily_trades", None)
    if max_daily_trades is not None and normalized_trades_today >= int(max_daily_trades):
        return "daily_trade_limit"

    normalized_commodity_volume_today = _normalize_non_negative_int(commodity_volume_today, name="commodity_volume_today")
    max_daily_commodity_volume = getattr(relation, "max_daily_commodity_volume", None)
    if (
        max_daily_commodity_volume is not None
        and normalized_commodity_volume_today + normalized_quantity > int(max_daily_commodity_volume)
    ):
        return "daily_volume_limit"
    return None


def customer_trade_limit_public_message(reason_code: str) -> str:
    return CUSTOMER_TRADE_LIMIT_PUBLIC_MESSAGES.get(
        str(reason_code or ""),
        CUSTOMER_ACTIVITY_NOT_ALLOWED_PUBLIC_MESSAGE,
    )


def customer_trade_day_bounds(
    *,
    now: datetime | None = None,
    timezone_name: str = DEFAULT_MARKET_TIMEZONE,
) -> tuple[datetime, datetime]:
    reference = now or utc_now()
    if reference.tzinfo is None or reference.utcoffset() is None:
        reference = reference.replace(tzinfo=timezone.utc)
    else:
        reference = reference.astimezone(timezone.utc)

    try:
        local_timezone = ZoneInfo(str(timezone_name or DEFAULT_MARKET_TIMEZONE))
    except (ValueError, ZoneInfoNotFoundError):
        local_timezone = ZoneInfo(DEFAULT_MARKET_TIMEZONE)

    local_now = reference.astimezone(local_timezone)
    local_start = datetime.combine(local_now.date(), datetime_time.min, tzinfo=local_timezone)
    local_end = local_start + timedelta(days=1)
    return local_start.astimezone(timezone.utc), local_end.astimezone(timezone.utc)


def _relation_has_customer_trade_policy(relation: CustomerRelation | object) -> bool:
    return any(
        getattr(relation, field_name, None) is not None
        for field_name in (
            "trading_restricted_until",
            "min_trade_quantity",
            "max_trade_quantity",
            "max_daily_trades",
            "max_daily_commodity_volume",
        )
    )


async def _load_customer_daily_trade_usage(
    db: AsyncSession,
    *,
    customer_user_id: int,
    day_start: datetime,
    day_end: datetime,
) -> CustomerDailyTradeUsage:
    result = await db.execute(
        select(
            func.count(Trade.id),
            func.coalesce(func.sum(Trade.quantity), 0),
        ).where(
            Trade.status == TradeStatus.COMPLETED,
            Trade.created_at >= day_start,
            Trade.created_at < day_end,
            or_(
                Trade.offer_user_id == customer_user_id,
                Trade.responder_user_id == customer_user_id,
            ),
        )
    )
    trades, commodity_volume = result.one()
    return CustomerDailyTradeUsage(
        trades=int(trades or 0),
        commodity_volume=int(commodity_volume or 0),
    )


async def enforce_customer_trade_limits_for_trade(
    db: AsyncSession,
    *,
    customer_relations: Mapping[int, CustomerRelation | object | None],
    quantity: int | str,
    now: datetime | None = None,
    timezone_name: str = DEFAULT_MARKET_TIMEZONE,
) -> None:
    expected_relations: list[tuple[int, int]] = []
    for raw_customer_user_id, relation in customer_relations.items():
        if relation is None:
            continue
        customer_user_id = int(raw_customer_user_id)
        relation_id = getattr(relation, "id", None)
        if customer_user_id <= 0 or relation_id is None or int(relation_id) <= 0:
            raise ValueError("customer trade relation identity is invalid")
        expected_relations.append((customer_user_id, int(relation_id)))

    if not expected_relations:
        return

    relation_ids = sorted({relation_id for _, relation_id in expected_relations})
    locked_result = await db.execute(
        select(CustomerRelation)
        .where(
            CustomerRelation.id.in_(relation_ids),
            CustomerRelation.status == CustomerRelationStatus.ACTIVE,
            CustomerRelation.deleted_at.is_(None),
        )
        .order_by(CustomerRelation.id.asc())
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    locked_by_id = {
        int(relation.id): relation
        for relation in locked_result.scalars().all()
        if getattr(relation, "id", None) is not None
    }

    reference_time = now or utc_now()
    day_start: datetime | None = None
    day_end: datetime | None = None
    for customer_user_id, relation_id in expected_relations:
        relation = locked_by_id.get(relation_id)
        if relation is None or int(getattr(relation, "customer_user_id", 0) or 0) != customer_user_id:
            raise CustomerTradeLimitViolation(
                customer_user_id=customer_user_id,
                relation_id=relation_id,
                reason_code="relation_not_active",
            )

        if not _relation_has_customer_trade_policy(relation):
            continue

        usage = CustomerDailyTradeUsage()
        if (
            getattr(relation, "max_daily_trades", None) is not None
            or getattr(relation, "max_daily_commodity_volume", None) is not None
        ):
            if day_start is None or day_end is None:
                day_start, day_end = customer_trade_day_bounds(
                    now=reference_time,
                    timezone_name=timezone_name,
                )
            usage = await _load_customer_daily_trade_usage(
                db,
                customer_user_id=customer_user_id,
                day_start=day_start,
                day_end=day_end,
            )

        failure_code = _customer_trade_limit_failure_code(
            relation,
            quantity=quantity,
            trades_today=usage.trades,
            commodity_volume_today=usage.commodity_volume,
            now=reference_time,
        )
        if failure_code is not None:
            raise CustomerTradeLimitViolation(
                customer_user_id=customer_user_id,
                relation_id=relation_id,
                reason_code=failure_code,
            )


def validate_customer_trade_limits(
    relation: CustomerRelation | object,
    *,
    quantity: int | str,
    trades_today: int = 0,
    commodity_volume_today: int = 0,
    now=None,
) -> None:
    failure_code = _customer_trade_limit_failure_code(
        relation,
        quantity=quantity,
        trades_today=trades_today,
        commodity_volume_today=commodity_volume_today,
        now=now,
    )
    if failure_code is not None:
        raise HTTPException(status_code=400, detail=CUSTOMER_TRADE_LIMIT_DETAILS[failure_code])


async def build_allowed_customer_chat_targets(
    db: AsyncSession,
    customer_user_id: int,
) -> list[int]:
    relation = await get_active_customer_relation_for_customer(db, customer_user_id)
    if relation is None:
        return []

    owner_user_id = relation.owner_user_id
    stmt = (
        select(User.id)
        .where(
            User.is_deleted.is_(False),
            User.id != customer_user_id,
            User.id == owner_user_id,
        )
        .order_by(User.id.asc())
    )
    allowed_ids = list((await db.execute(stmt)).scalars().all())

    accountant_stmt = (
        select(AccountantRelation.accountant_user_id)
        .join(User, User.id == AccountantRelation.accountant_user_id)
        .where(
            AccountantRelation.owner_user_id == owner_user_id,
            AccountantRelation.status == AccountantRelationStatus.ACTIVE,
            AccountantRelation.deleted_at.is_(None),
            AccountantRelation.accountant_user_id.is_not(None),
            User.is_deleted.is_(False),
        )
        .order_by(AccountantRelation.accountant_user_id.asc())
    )
    accountant_ids = list((await db.execute(accountant_stmt)).scalars().all())

    shared_group_accountant_ids = await list_shared_group_accountant_ids_for_customer(db, customer_user_id)

    return sorted({*allowed_ids, *accountant_ids, *shared_group_accountant_ids})


async def list_shared_group_accountant_ids_for_customer(
    db: AsyncSession,
    customer_user_id: int,
) -> list[int]:
    current_member = aliased(ChatMember)
    accountant_member = aliased(ChatMember)

    stmt = (
        select(AccountantRelation.accountant_user_id)
        .distinct()
        .join(User, User.id == AccountantRelation.accountant_user_id)
        .join(
            accountant_member,
            and_(
                accountant_member.user_id == AccountantRelation.accountant_user_id,
                accountant_member.membership_status == ChatMembershipStatus.ACTIVE,
            ),
        )
        .join(
            Chat,
            and_(
                Chat.id == accountant_member.chat_id,
                Chat.type == ChatType.GROUP,
                Chat.is_deleted.is_(False),
            ),
        )
        .join(
            current_member,
            and_(
                current_member.chat_id == Chat.id,
                current_member.user_id == customer_user_id,
                current_member.membership_status == ChatMembershipStatus.ACTIVE,
            ),
        )
        .where(
            AccountantRelation.status == AccountantRelationStatus.ACTIVE,
            AccountantRelation.deleted_at.is_(None),
            AccountantRelation.accountant_user_id.is_not(None),
            User.is_deleted.is_(False),
        )
        .order_by(AccountantRelation.accountant_user_id.asc())
    )

    return list((await db.execute(stmt)).scalars().all())
