import uuid
from datetime import datetime, timedelta, timezone
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from sqlalchemy import and_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import joinedload, selectinload

import schemas
from api.deps import get_effective_owner_actor_context
from core.audit_logger import audit_log
from core.config import settings
from core.db import get_db
from core.customer_invite import (
    build_customer_invite_account_name,
    build_customer_invite_idempotency_key,
    normalize_customer_invite_mobile,
    normalize_customer_invite_tier,
)
from core.public_webapp_url import public_webapp_url_for_links
from core.server_routing import SERVER_FOREIGN, SERVER_IRAN, current_server, normalize_server
from core.trade_forwarding import verify_internal_signature
from core.utils import utc_now_naive
from core.services.accountant_relation_service import EffectiveOwnerActor
from core.services.accountant_relation_service import is_user_accountant
from core.services.customer_relation_service import (
    create_or_reuse_owner_customer_relation,
    is_user_customer,
    list_owner_customer_relations,
    load_customer_relation_invitation_map,
    mark_customer_invitation_for_authoritative_replay,
    OwnerCustomerRelationDeleteAction,
    sweep_expired_pending_customer_relations,
    unlink_owner_customer_relation,
    update_owner_customer_relation,
)
from core.services.invitation_sms_delivery_service import (
    deliver_invitation_sms_once,
    load_invitation_sms_status_map,
)
from core.invitation_contract_service import (
    build_canonical_invitation_web_link,
    build_invitation_contract_v2,
    is_canonical_invitation_short_code,
)
from core.registration_contracts import InvitationSMSStatus
from models.invitation import InvitationKind
from core.services.session_service import get_active_sessions, logout_session
from core.sms import send_customer_invitation_sms_result
from models.customer_relation import CustomerRelation, CustomerRelationStatus, CustomerTier
from models.trade import Trade, TradeStatus
from models.session import UserSession
from models.user import User
from core.enums import UserAccountStatus
from core.services.invitation_requester_service import (
    InvitationRequesterResolutionError,
    resolve_current_invitation_requester,
)


router = APIRouter()
CUSTOMER_STATS_PERIOD_DAYS = {1, 3, 7, 30, 90, 180}
CUSTOMER_COMMISSION_PRICE_UNIT_TOMAN = 1000


def build_customer_registration_link(invitation_short_code: object) -> str | None:
    if not is_canonical_invitation_short_code(invitation_short_code):
        return None
    return build_canonical_invitation_web_link(
        invitation_short_code,
        web_origin=public_webapp_url_for_links(),
    )


def get_loaded_relation_customer_user(relation):
    if hasattr(relation, "__dict__"):
        return relation.__dict__.get("customer_user")
    return getattr(relation, "customer_user", None)


def serialize_customer_relation(
    relation,
    invitation=None,
    *,
    sms_status: InvitationSMSStatus | None = None,
) -> dict:
    customer_user = get_loaded_relation_customer_user(relation)
    relation_status = str(getattr(relation.status, "value", relation.status))
    is_pending = relation_status == CustomerRelationStatus.PENDING.value
    invitation_matches = (
        invitation is not None
        and getattr(invitation, "token", None) == relation.invitation_token
    )
    contract = (
        build_invitation_contract_v2(
            invitation,
            bot_username=getattr(settings, "bot_username", None),
            sms_status=sms_status or InvitationSMSStatus.AMBIGUOUS,
            customer_tier=relation.customer_tier,
        )
        if invitation_matches
        else None
    )
    web_link = (contract.web_link or None) if contract is not None and is_pending else None
    return {
        "id": relation.id,
        "owner_user_id": relation.owner_user_id,
        "customer_user_id": relation.customer_user_id,
        "customer_account_name": getattr(customer_user, "account_name", None),
        "invitation_account_name": (
            getattr(invitation, "account_name", None) if invitation_matches else None
        ),
        "mobile_number": (
            getattr(invitation, "mobile_number", None) if invitation_matches else None
        ),
        "management_name": relation.management_name,
        "customer_tier": relation.customer_tier,
        "commission_rate": relation.commission_rate,
        "commodity_commissions": (
            dict(relation.commodity_commissions)
            if isinstance(getattr(relation, "commodity_commissions", None), dict)
            else None
        ),
        "min_trade_quantity": relation.min_trade_quantity,
        "max_trade_quantity": relation.max_trade_quantity,
        "max_daily_trades": relation.max_daily_trades,
        "max_daily_commodity_volume": relation.max_daily_commodity_volume,
        "status": relation.status,
        "short_code": getattr(invitation, "short_code", None) if invitation_matches else None,
        "registration_link": web_link,
        "bot_registration_link": contract.bot_link if contract and is_pending else None,
        "web_registration_link": web_link,
        "web_short_link": contract.web_short_link if contract and is_pending else None,
        "sms_status": sms_status,
        "expires_at": relation.expires_at,
        "activated_at": relation.activated_at,
        "deleted_at": relation.deleted_at,
        "created_at": relation.created_at,
    }


def serialize_customer_session(session: UserSession) -> schemas.CustomerSessionRead:
    return schemas.CustomerSessionRead(
        id=str(session.id),
        device_name=session.device_name,
        device_ip=session.device_ip,
        platform=session.platform.value if hasattr(session.platform, "value") else str(session.platform),
        home_server=session.home_server or "foreign",
        is_primary=session.is_primary,
        is_active=session.is_active,
        created_at=session.created_at,
        last_active_at=session.last_active_at,
    )


def audit_actor_context(context: EffectiveOwnerActor) -> dict:
    actor_user = getattr(context, "actor_user", None) or context.owner_user
    return {
        "actor_id": getattr(actor_user, "id", None),
        "actor_role": getattr(getattr(actor_user, "role", None), "value", getattr(actor_user, "role", None)),
    }


def _internal_source_from_headers(raw_request: Request, payload_source: object) -> tuple[str, str]:
    payload_source_server = normalize_server(str(payload_source or ""), default="")
    header_source_server = normalize_server(raw_request.headers.get("x-source-server"), default="")
    return payload_source_server, header_source_server


def _coerce_optional_int(value) -> int | None:
    if value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _trade_price(trade) -> int | None:
    return _coerce_optional_int(getattr(trade, "price", None))


def _trade_user_id(trade, field_name: str) -> int | None:
    return _coerce_optional_int(getattr(trade, field_name, None))


def _same_trade_context(left_trade, right_trade) -> bool:
    if _coerce_optional_int(getattr(left_trade, "commodity_id", None)) != _coerce_optional_int(
        getattr(right_trade, "commodity_id", None)
    ):
        return False
    if _coerce_optional_int(getattr(left_trade, "quantity", None)) != _coerce_optional_int(
        getattr(right_trade, "quantity", None)
    ):
        return False

    left_actor_id = _coerce_optional_int(getattr(left_trade, "actor_user_id", None))
    right_actor_id = _coerce_optional_int(getattr(right_trade, "actor_user_id", None))
    if left_actor_id is not None and right_actor_id is not None and left_actor_id != right_actor_id:
        return False
    return True


def _nearest_chain_trade_price(
    trade,
    *,
    owner_user_id: int,
    after_current_trade: bool,
    expected_owner_field: str,
    chain_candidates: list[Trade],
) -> int | None:
    trade_number = _coerce_optional_int(getattr(trade, "trade_number", None))
    if trade_number is None:
        return None

    matches = []
    for candidate in chain_candidates:
        candidate_trade_number = _coerce_optional_int(getattr(candidate, "trade_number", None))
        if candidate_trade_number is None or candidate_trade_number == trade_number:
            continue
        if after_current_trade and candidate_trade_number <= trade_number:
            continue
        if not after_current_trade and candidate_trade_number >= trade_number:
            continue
        if _trade_user_id(candidate, expected_owner_field) != owner_user_id:
            continue
        if not _same_trade_context(trade, candidate):
            continue
        candidate_price = _trade_price(candidate)
        if candidate_price is not None:
            matches.append((candidate_trade_number, candidate_price))

    if not matches:
        return None

    matches.sort(key=lambda item: item[0], reverse=not after_current_trade)
    return matches[0][1]


def _historical_customer_base_price(
    trade,
    *,
    owner_user_id: int,
    customer_user_id: int,
    chain_candidates: list[Trade],
) -> int | None:
    offer_price = _coerce_optional_int(getattr(getattr(trade, "offer", None), "price", None))
    if offer_price is not None:
        return offer_price

    offer_user_id = _trade_user_id(trade, "offer_user_id")
    responder_user_id = _trade_user_id(trade, "responder_user_id")
    if offer_user_id == owner_user_id and responder_user_id == customer_user_id:
        return _nearest_chain_trade_price(
            trade,
            owner_user_id=owner_user_id,
            after_current_trade=False,
            expected_owner_field="responder_user_id",
            chain_candidates=chain_candidates,
        )
    if offer_user_id == customer_user_id and responder_user_id == owner_user_id:
        return _nearest_chain_trade_price(
            trade,
            owner_user_id=owner_user_id,
            after_current_trade=True,
            expected_owner_field="offer_user_id",
            chain_candidates=chain_candidates,
        )
    return None


def calculate_customer_trade_commission_profit(
    trade,
    *,
    owner_user_id: int,
    customer_user_id: int,
    chain_candidates: list[Trade],
) -> int:
    quantity = _coerce_optional_int(getattr(trade, "quantity", None)) or 0
    trade_price = _trade_price(trade)
    base_price = _historical_customer_base_price(
        trade,
        owner_user_id=owner_user_id,
        customer_user_id=customer_user_id,
        chain_candidates=chain_candidates,
    )
    if quantity <= 0 or trade_price is None or base_price is None:
        return 0
    return abs(trade_price - base_price) * quantity * CUSTOMER_COMMISSION_PRICE_UNIT_TOMAN


def _normalize_customer_history_bound_datetime(value: object) -> datetime | None:
    if not isinstance(value, datetime):
        return None
    if value.tzinfo is None:
        return value
    return value.astimezone(timezone.utc).replace(tzinfo=None)


def _customer_relation_trade_stats_bounds(relation: CustomerRelation | object) -> tuple[datetime | None, datetime | None]:
    start_at = _normalize_customer_history_bound_datetime(
        getattr(relation, "activated_at", None) or getattr(relation, "created_at", None)
    )
    raw_status_value = getattr(relation, "status", None)
    status_value = getattr(raw_status_value, "value", raw_status_value)
    end_at = _normalize_customer_history_bound_datetime(getattr(relation, "deleted_at", None))
    if end_at is None and status_value in {
        CustomerRelationStatus.EXPIRED.value,
        CustomerRelationStatus.REVOKED.value,
        CustomerRelationStatus.DELETED.value,
    }:
        end_at = _normalize_customer_history_bound_datetime(
            getattr(relation, "expires_at", None) or getattr(relation, "updated_at", None)
        )
    return start_at, end_at


async def ensure_owner_context(context: EffectiveOwnerActor, db: AsyncSession) -> None:
    if context.is_accountant_context:
        raise HTTPException(status_code=403, detail="Accountants cannot manage owner customers")
    actor_user = getattr(context, "actor_user", None) or context.owner_user
    if hasattr(db, "execute") and await is_user_customer(db, actor_user.id):
        raise HTTPException(status_code=403, detail="Customers cannot manage owner customers")


async def get_active_owner_customer_relation(
    db: AsyncSession,
    *,
    owner_user_id: int,
    relation_id: int,
) -> CustomerRelation:
    stmt = (
        select(CustomerRelation)
        .options(joinedload(CustomerRelation.customer_user))
        .where(
            CustomerRelation.id == relation_id,
            CustomerRelation.owner_user_id == owner_user_id,
        )
    )
    relation = (await db.execute(stmt)).scalar_one_or_none()
    if relation is None:
        raise HTTPException(status_code=404, detail="رابطه مشتری یافت نشد")
    if relation.deleted_at is not None or relation.status != CustomerRelationStatus.ACTIVE:
        raise HTTPException(status_code=400, detail="فقط مشتری فعال نشست قابل مدیریت دارد")
    customer_user = relation.customer_user
    if relation.customer_user_id is None or customer_user is None or customer_user.is_deleted:
        raise HTTPException(status_code=400, detail="برای این مشتری نشست فعالی قابل مدیریت نیست")
    return relation


async def get_owner_customer_relation(
    db: AsyncSession,
    *,
    owner_user_id: int,
    relation_id: int,
) -> CustomerRelation:
    stmt = (
        select(CustomerRelation)
        .options(joinedload(CustomerRelation.customer_user))
        .where(
            CustomerRelation.id == relation_id,
            CustomerRelation.owner_user_id == owner_user_id,
        )
    )
    relation = (await db.execute(stmt)).scalar_one_or_none()
    if relation is None:
        raise HTTPException(status_code=404, detail="رابطه مشتری یافت نشد")
    return relation


async def get_active_customer_session(
    db: AsyncSession,
    *,
    customer_user_id: int,
    session_id: uuid.UUID,
) -> UserSession:
    stmt = select(UserSession).where(
        and_(
            UserSession.id == session_id,
            UserSession.user_id == customer_user_id,
            UserSession.is_active == True,
        )
    )
    session = (await db.execute(stmt)).scalar_one_or_none()
    if session is None:
        raise HTTPException(status_code=404, detail="نشست یافت نشد")
    return session


@router.get("/owner-relations", response_model=list[schemas.CustomerRelationRead])
async def list_my_customers(
    context: EffectiveOwnerActor = Depends(get_effective_owner_actor_context),
    db: AsyncSession = Depends(get_db),
):
    await ensure_owner_context(context, db)
    relations = await list_owner_customer_relations(db, owner_user_id=context.owner_user.id)
    invitation_map = await load_customer_relation_invitation_map(
        db,
        [relation.invitation_token for relation in relations],
    )
    sms_statuses = await load_invitation_sms_status_map(
        db,
        [invitation.id for invitation in invitation_map.values()],
    )
    return [
        serialize_customer_relation(
            relation,
            invitation=invitation_map.get(relation.invitation_token),
            sms_status=(
                sms_statuses.get(invitation_map[relation.invitation_token].id)
                if relation.invitation_token in invitation_map
                else None
            ),
        )
        for relation in relations
    ]


@router.post("/owner-relations", response_model=schemas.CustomerRelationRead)
async def create_my_customer(
    payload: schemas.CustomerRelationCreate,
    context: EffectiveOwnerActor = Depends(get_effective_owner_actor_context),
    db: AsyncSession = Depends(get_db),
):
    await ensure_owner_context(context, db)
    public_webapp_url_for_links()
    creation = await create_or_reuse_owner_customer_relation(
        db,
        owner_user=context.owner_user,
        account_name=payload.account_name,
        management_name=payload.management_name,
        mobile_number=payload.mobile_number,
        customer_tier=payload.customer_tier,
        commission_rate=payload.commission_rate,
        commodity_commissions=payload.commodity_commissions,
        min_trade_quantity=payload.min_trade_quantity,
        max_trade_quantity=payload.max_trade_quantity,
        max_daily_trades=payload.max_daily_trades,
        max_daily_commodity_volume=payload.max_daily_commodity_volume,
    )
    relation = creation.relation
    invitation = creation.invitation

    if not creation.created:
        mark_customer_invitation_for_authoritative_replay(relation, invitation)
        await db.commit()
        await db.refresh(invitation)
        await db.refresh(relation)

    registration_link = build_customer_registration_link(invitation.short_code)
    if registration_link is None:
        raise HTTPException(status_code=409, detail="کد کوتاه دعوت مشتری معتبر نیست")
    sms_status = await deliver_invitation_sms_once(
        db,
        invitation_id=invitation.id,
        newly_created=creation.created,
        sender=lambda: send_customer_invitation_sms_result(
            mobile=invitation.mobile_number,
            management_name=relation.management_name,
            web_link=registration_link or "",
        ),
    )

    audit_log(
        "customer.link",
        target_type="customer_relation",
        target_id=relation.id,
        after_summary={
            "owner_user_id": relation.owner_user_id,
            "customer_user_id": relation.customer_user_id,
            "customer_tier": relation.customer_tier,
            "status": relation.status,
        },
        **audit_actor_context(context),
    )

    response = serialize_customer_relation(
        relation,
        invitation=invitation,
        sms_status=sms_status,
    )
    return response


@router.post(
    "/internal/owner-relations",
    response_model=schemas.InternalCustomerInviteResponse,
    status_code=status.HTTP_201_CREATED,
)
async def create_owner_customer_internal_from_bot(
    payload: schemas.InternalCustomerInviteRequest,
    raw_request: Request,
    db: AsyncSession = Depends(get_db),
):
    body = await raw_request.body()
    payload_source_server, header_source_server = _internal_source_from_headers(raw_request, payload.source_server)
    if not verify_internal_signature(
        body,
        raw_request.headers.get("x-timestamp"),
        raw_request.headers.get("x-signature"),
        raw_request.headers.get("x-api-key"),
    ):
        audit_log(
            "customer.bot_invite_internal",
            target_type="customer_relation",
            result="denied",
            reason="bad_signature",
            extra={"source_server": payload_source_server or header_source_server},
        )
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid internal customer invite signature")

    if current_server() != SERVER_IRAN:
        raise HTTPException(status_code=403, detail="Customer invite endpoint is Iran-authoritative")

    if (
        payload_source_server != SERVER_FOREIGN
        or header_source_server != SERVER_FOREIGN
        or payload_source_server != header_source_server
    ):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid internal customer invite source")
    public_webapp_url_for_links()

    try:
        normalized_mobile = normalize_customer_invite_mobile(payload.mobile_number)
        tier = normalize_customer_invite_tier(payload.customer_tier)
        expected_account_name = build_customer_invite_account_name(normalized_mobile)
        expected_idempotency_key = build_customer_invite_idempotency_key(
            source_server=SERVER_FOREIGN,
            owner_identity=payload.owner_identity,
            mobile_number=normalized_mobile,
            customer_tier=tier,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    if payload.account_name and payload.account_name != expected_account_name:
        raise HTTPException(status_code=400, detail="نام کاربری مشتری با شماره موبایل تطابق ندارد")
    if payload.idempotency_key != expected_idempotency_key:
        raise HTTPException(status_code=400, detail="کلید تکرار دعوت مشتری نامعتبر است")

    try:
        owner_user = await resolve_current_invitation_requester(
            db,
            identity=payload.owner_identity,
        )
    except InvitationRequesterResolutionError as exc:
        if exc.code == "requester_missing":
            raise HTTPException(status_code=404, detail="سرگروه یافت نشد") from exc
        raise HTTPException(status_code=403, detail="هویت یا وضعیت سرگروه معتبر نیست") from exc
    if await is_user_customer(db, owner_user.id):
        raise HTTPException(status_code=403, detail="مشتریان اجازه دعوت مشتری ندارند")
    if await is_user_accountant(db, owner_user.id):
        raise HTTPException(status_code=403, detail="حسابداران اجازه دعوت مشتری ندارند")

    expired_relations = await sweep_expired_pending_customer_relations(db)
    if expired_relations:
        await db.commit()

    creation = await create_or_reuse_owner_customer_relation(
        db,
        owner_user=owner_user,
        account_name=expected_account_name,
        management_name=payload.management_name,
        mobile_number=normalized_mobile,
        customer_tier=CustomerTier.TIER_1,
    )
    relation = creation.relation
    invitation = creation.invitation

    if not creation.created:
        mark_customer_invitation_for_authoritative_replay(relation, invitation)
        await db.commit()
        await db.refresh(invitation)
        await db.refresh(relation)

    registration_link = build_customer_registration_link(invitation.short_code)
    if registration_link is None:
        raise HTTPException(status_code=409, detail="کد کوتاه دعوت مشتری معتبر نیست")
    sms_status = await deliver_invitation_sms_once(
        db,
        invitation_id=invitation.id,
        newly_created=creation.created,
        sender=lambda: send_customer_invitation_sms_result(
            mobile=invitation.mobile_number,
            management_name=relation.management_name,
            web_link=registration_link,
        ),
    )
    sms_sent = sms_status == InvitationSMSStatus.ACCEPTED
    contract = build_invitation_contract_v2(
        invitation,
        bot_username=getattr(settings, "bot_username", None),
        sms_status=InvitationSMSStatus.DISABLED,
        customer_tier=relation.customer_tier,
    )

    audit_log(
        "customer.link",
        target_type="customer_relation",
        target_id=relation.id,
        actor_id=owner_user.id,
        actor_role=getattr(getattr(owner_user, "role", None), "value", getattr(owner_user, "role", None)),
        after_summary={
            "owner_user_id": relation.owner_user_id,
            "customer_user_id": relation.customer_user_id,
            "customer_tier": relation.customer_tier,
            "status": relation.status,
            "source": "telegram_bot_foreign",
            "sms_sent": sms_sent,
        },
    )

    return schemas.InternalCustomerInviteResponse(
        created=creation.created,
        already_pending=not creation.created,
        relation_id=relation.id,
        short_code=invitation.short_code,
        sms_sent=sms_sent,
        idempotency_key=expected_idempotency_key,
        reason=("pending invitation already exists" if not creation.created else None),
        bot_link=contract.bot_link,
        web_link=contract.web_link,
        web_short_link=contract.web_short_link,
        expires_at=contract.expires_at,
        sms_status=sms_status,
    )


@router.get("/owner-relations/{relation_id}", response_model=schemas.CustomerRelationRead)
async def get_my_customer_relation(
    relation_id: int,
    context: EffectiveOwnerActor = Depends(get_effective_owner_actor_context),
    db: AsyncSession = Depends(get_db),
):
    await ensure_owner_context(context, db)
    relation = await get_owner_customer_relation(
        db,
        owner_user_id=context.owner_user.id,
        relation_id=relation_id,
    )
    invitation_map = await load_customer_relation_invitation_map(db, [relation.invitation_token])
    return serialize_customer_relation(relation, invitation=invitation_map.get(relation.invitation_token))


@router.delete("/owner-relations/{relation_id}", response_model=schemas.CustomerRelationRead)
async def unlink_my_customer(
    relation_id: int,
    expected_action: Annotated[
        OwnerCustomerRelationDeleteAction,
        Query(description="Required semantic precondition for the destructive action."),
    ],
    context: EffectiveOwnerActor = Depends(get_effective_owner_actor_context),
    db: AsyncSession = Depends(get_db),
):
    await ensure_owner_context(context, db)
    relation = await unlink_owner_customer_relation(
        db,
        owner_user_id=context.owner_user.id,
        relation_id=relation_id,
        expected_action=expected_action,
    )
    invitation_map = await load_customer_relation_invitation_map(db, [relation.invitation_token])
    audit_log(
        "customer.unlink",
        target_type="customer_relation",
        target_id=relation.id,
        before_summary={
            "owner_user_id": relation.owner_user_id,
            "customer_user_id": relation.customer_user_id,
            "customer_tier": relation.customer_tier,
            "status": relation.status,
        },
        after_summary={"deleted_at": relation.deleted_at, "status": relation.status},
        **audit_actor_context(context),
    )
    return serialize_customer_relation(relation, invitation=invitation_map.get(relation.invitation_token))


@router.patch("/owner-relations/{relation_id}", response_model=schemas.CustomerRelationRead)
async def update_my_customer(
    relation_id: int,
    payload: schemas.CustomerRelationUpdate,
    context: EffectiveOwnerActor = Depends(get_effective_owner_actor_context),
    db: AsyncSession = Depends(get_db),
):
    await ensure_owner_context(context, db)
    relation = await update_owner_customer_relation(
        db,
        owner_user_id=context.owner_user.id,
        relation_id=relation_id,
        update_data=payload.model_dump(exclude_unset=True),
    )
    relation = await get_owner_customer_relation(
        db,
        owner_user_id=context.owner_user.id,
        relation_id=relation.id,
    )
    invitation_map = await load_customer_relation_invitation_map(db, [relation.invitation_token])
    audit_log(
        "customer.update",
        target_type="customer_relation",
        target_id=relation.id,
        after_summary={
            "updated_fields": sorted(payload.model_dump(exclude_unset=True).keys()),
            "customer_tier": relation.customer_tier,
            "status": relation.status,
        },
        **audit_actor_context(context),
    )
    return serialize_customer_relation(relation, invitation=invitation_map.get(relation.invitation_token))


@router.get("/owner-relations/{relation_id}/trade-stats", response_model=schemas.CustomerTradeStatsRead)
async def get_my_customer_trade_stats(
    relation_id: int,
    days: int = Query(7, description="Allowed values: 1, 3, 7, 30, 90, 180"),
    context: EffectiveOwnerActor = Depends(get_effective_owner_actor_context),
    db: AsyncSession = Depends(get_db),
):
    await ensure_owner_context(context, db)
    if days not in CUSTOMER_STATS_PERIOD_DAYS:
        raise HTTPException(status_code=400, detail="بازه آمار مشتری نامعتبر است")

    relation = await get_owner_customer_relation(
        db,
        owner_user_id=context.owner_user.id,
        relation_id=relation_id,
    )
    if relation.customer_user_id is None:
        raise HTTPException(status_code=400, detail="آمار فقط برای مشتری ثبت‌شده قابل محاسبه است")

    to_date = utc_now_naive()
    from_date = to_date - timedelta(days=days)
    relation_start_at, relation_end_at = _customer_relation_trade_stats_bounds(relation)
    query_from_date = max(from_date, relation_start_at) if relation_start_at is not None else from_date
    query_to_date = min(to_date, relation_end_at) if relation_end_at is not None else to_date
    stmt = (
        select(Trade)
        .options(selectinload(Trade.offer), selectinload(Trade.commodity))
        .where(
            Trade.status == TradeStatus.COMPLETED,
            Trade.created_at >= query_from_date,
            Trade.created_at <= query_to_date,
            or_(
                Trade.offer_user_id == relation.customer_user_id,
                Trade.responder_user_id == relation.customer_user_id,
            ),
        )
        .order_by(Trade.created_at.desc(), Trade.id.desc())
    )
    trades = list((await db.execute(stmt)).scalars().all())
    trade_numbers = [
        trade_number
        for trade_number in (_coerce_optional_int(getattr(trade, "trade_number", None)) for trade in trades)
        if trade_number is not None
    ]
    chain_candidates: list[Trade] = []
    if trade_numbers:
        nearby_trade_numbers = {
            candidate_trade_number
            for trade_number in trade_numbers
            for candidate_trade_number in range(trade_number - 3, trade_number + 4)
            if candidate_trade_number > 0
        }
        chain_stmt = (
            select(Trade)
            .where(
                Trade.status == TradeStatus.COMPLETED,
                Trade.trade_number.in_(nearby_trade_numbers),
                or_(
                    Trade.offer_user_id == relation.owner_user_id,
                    Trade.responder_user_id == relation.owner_user_id,
                ),
            )
            .order_by(Trade.trade_number.asc())
        )
        chain_candidates = list((await db.execute(chain_stmt)).scalars().all())

    commodity_totals: dict[int, dict[str, int | str]] = {}
    total_quantity = 0
    commission_profit = 0
    for trade in trades:
        quantity = int(getattr(trade, "quantity", 0) or 0)
        total_quantity += quantity
        commodity_id = int(getattr(trade, "commodity_id", 0) or 0)
        commodity_name = getattr(getattr(trade, "commodity", None), "name", None) or "نامشخص"
        bucket = commodity_totals.setdefault(
            commodity_id,
            {
                "commodity_id": commodity_id,
                "commodity_name": commodity_name,
                "total_quantity": 0,
            },
        )
        bucket["total_quantity"] = int(bucket["total_quantity"]) + quantity

        commission_profit += calculate_customer_trade_commission_profit(
            trade,
            owner_user_id=relation.owner_user_id,
            customer_user_id=relation.customer_user_id,
            chain_candidates=chain_candidates,
        )

    commodities = sorted(
        commodity_totals.values(),
        key=lambda item: (-int(item["total_quantity"]), str(item["commodity_name"])),
    )
    return {
        "relation_id": relation.id,
        "customer_user_id": relation.customer_user_id,
        "period_days": days,
        "from_date": from_date,
        "to_date": to_date,
        "trade_count": len(trades),
        "total_quantity": total_quantity,
        "commission_profit_toman": commission_profit,
        "commodities": commodities,
        "profit_calculation_note": "سود از اختلاف قیمت ثبت‌شده در معامله مشتری و قیمت اصلی همان زنجیره، با تبدیل واحد قیمت بازار به تومان کامل محاسبه می‌شود.",
    }


@router.get("/owner-relations/{relation_id}/sessions", response_model=list[schemas.CustomerSessionRead])
async def list_my_customer_sessions(
    relation_id: int,
    context: EffectiveOwnerActor = Depends(get_effective_owner_actor_context),
    db: AsyncSession = Depends(get_db),
):
    await ensure_owner_context(context, db)
    relation = await get_active_owner_customer_relation(
        db,
        owner_user_id=context.owner_user.id,
        relation_id=relation_id,
    )
    sessions = await get_active_sessions(db, relation.customer_user_id)
    return [serialize_customer_session(session) for session in sessions]


@router.delete("/owner-relations/{relation_id}/sessions/{session_id}", response_model=schemas.CustomerSessionTerminateResponse)
async def terminate_my_customer_session(
    relation_id: int,
    session_id: str,
    context: EffectiveOwnerActor = Depends(get_effective_owner_actor_context),
    db: AsyncSession = Depends(get_db),
):
    await ensure_owner_context(context, db)
    try:
        normalized_session_id = uuid.UUID(session_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="شناسه نشست نامعتبر است") from exc

    relation = await get_active_owner_customer_relation(
        db,
        owner_user_id=context.owner_user.id,
        relation_id=relation_id,
    )
    session = await get_active_customer_session(
        db,
        customer_user_id=relation.customer_user_id,
        session_id=normalized_session_id,
    )
    promoted_session = await logout_session(db, session)
    audit_log(
        "customer.session_terminate",
        target_type="customer_session",
        target_id=session.id,
        after_summary={
            "relation_id": relation.id,
            "customer_user_id": relation.customer_user_id,
            "promoted_primary_session_id": str(promoted_session.id) if promoted_session else None,
        },
        **audit_actor_context(context),
    )
    return {
        "detail": "نشست مشتری با موفقیت پایان یافت",
        "terminated_session_id": str(session.id),
        "promoted_primary_session_id": str(promoted_session.id) if promoted_session else None,
    }
