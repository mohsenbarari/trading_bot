"""Tenant resolution, host classification and customer OTP/JWT auth for storefronts.

Storefront customer tokens are signed with a *derived* secret (HMAC over the
main application's JWT secret), so a storefront token can never validate inside
the main application and a main-app token can never validate inside a
storefront.  Every DB and Redis operation here is scoped to a single storefront
to guarantee cross-tenant isolation.
"""

from __future__ import annotations

from dataclasses import dataclass
import enum
import hashlib
import hmac
import json
import logging
import re
import secrets
import uuid

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from core.config import settings
from core.enums import UserAccountStatus
from core.jwt_codec import JWTError, jwt
from core.registration_identity import normalize_persian_numerals
from core.services.broker_storefront_service import (
    BrokerStorefrontError,
    _configured_base_domain,
    extract_subdomain_from_host,
    normalize_iran_mobile_number,
)
from core.sms import SMSDeliveryOutcome, send_otp_sms_result_async
from core.utils import utc_now
from models.broker_storefront import BrokerCustomer, BrokerStorefront
from models.user import User


STOREFRONT_JWT_SCOPE = "storefront_customer"
STOREFRONT_ACCESS_TOKEN_TYPE = "storefront_access"
STOREFRONT_REFRESH_TOKEN_TYPE = "storefront_refresh"
STOREFRONT_ACCESS_TOKEN_TTL_SECONDS = 3600
STOREFRONT_REFRESH_TOKEN_TTL_SECONDS = 30 * 24 * 3600
STOREFRONT_JWT_DERIVATION_SALT = b"broker_storefront_jwt_v1"

OTP_LENGTH = 6
OTP_COOLDOWN_SECONDS = 60
OTP_MAX_PER_MOBILE_HOUR = 5
OTP_MAX_PER_IP_15M = 20
OTP_MAX_VERIFY_ATTEMPTS = 5
OTP_IP_WINDOW_SECONDS = 15 * 60
OTP_MOBILE_WINDOW_SECONDS = 3600

_REVOKED_JTI_KEY_TEMPLATE = "storefront:revoked_jti:{jti}"
_OTP_CODE_KEY_TEMPLATE = "storefront:otp:code:{storefront_id}:{mobile}"
_OTP_COOLDOWN_KEY_TEMPLATE = "storefront:otp:cooldown:{storefront_id}:{mobile}"
_OTP_MOBILE_RATE_KEY_TEMPLATE = "storefront:otp:rl:mobile:{storefront_id}:{mobile}"
_OTP_IP_RATE_KEY_TEMPLATE = "storefront:otp:rl:ip:{ip}"

_OTP_DIGITS_PATTERN = re.compile(r"^[0-9]{6}$")

_INVALID_TOKEN_DETAIL = "نشست شما معتبر نیست؛ لطفاً دوباره وارد شوید."
_CUSTOMER_NOT_REGISTERED_DETAIL = "شماره موبایل شما در لیست مشتریان این مجموعه ثبت نشده است."
_CUSTOMER_INACTIVE_DETAIL = "حساب کاربری شما توسط مدیر مجموعه غیرفعال شده است."

logger = logging.getLogger(__name__)


class StorefrontHostKind(str, enum.Enum):
    NOT_STOREFRONT = "not_storefront"
    APEX = "apex"
    ACTIVE = "active"
    NOT_FOUND = "not_found"
    SUSPENDED = "suspended"


@dataclass(frozen=True)
class StorefrontHostResolution:
    kind: StorefrontHostKind
    subdomain: str | None = None
    storefront: BrokerStorefront | None = None
    owner_user: User | None = None


@dataclass(frozen=True)
class StorefrontTokenClaims:
    storefront_id: int
    subdomain: str
    customer_id: int
    jti: str
    token_type: str
    exp: int


def _has_control_chars(value: str) -> bool:
    return any(ord(ch) < 32 or ord(ch) == 127 for ch in value)


def _sanitize_host_header(host: str | None) -> str | None:
    """Normalize a Host header, rejecting spoofed/multi-host/control input."""

    if not isinstance(host, str):
        return None
    if _has_control_chars(host):
        return None
    candidate = host.split(",", 1)[0].strip().lower()
    if not candidate:
        return None
    candidate = candidate.split(":", 1)[0].rstrip(".")
    return candidate or None


def classify_storefront_host(
    host: str | None,
    *,
    base_domain: str | None = None,
) -> tuple[StorefrontHostKind, str | None]:
    """Classify one HTTP Host header without touching the database."""

    normalized = _sanitize_host_header(host)
    if normalized is None:
        return StorefrontHostKind.NOT_STOREFRONT, None

    domain = _configured_base_domain(base_domain)
    if normalized == domain or normalized == f"www.{domain}":
        return StorefrontHostKind.APEX, None

    suffix = f".{domain}"
    if not normalized.endswith(suffix):
        return StorefrontHostKind.NOT_STOREFRONT, None

    subdomain = extract_subdomain_from_host(normalized, base_domain=domain)
    if not subdomain:
        return StorefrontHostKind.NOT_FOUND, None
    return StorefrontHostKind.ACTIVE, subdomain


def _owner_account_status_value(owner_user: User) -> str | None:
    status = getattr(owner_user, "account_status", None)
    if status is None:
        return None
    return str(getattr(status, "value", status))


async def resolve_storefront_for_host(
    db: AsyncSession,
    host: str | None,
    *,
    base_domain: str | None = None,
) -> StorefrontHostResolution:
    """Resolve a Host header to its active/suspended/missing storefront."""

    kind, subdomain = classify_storefront_host(host, base_domain=base_domain)
    if kind is not StorefrontHostKind.ACTIVE or not subdomain:
        return StorefrontHostResolution(kind=kind, subdomain=subdomain)

    stmt = (
        select(BrokerStorefront)
        .options(selectinload(BrokerStorefront.owner_user))
        .where(BrokerStorefront.subdomain == subdomain)
    )
    storefront = (await db.execute(stmt)).scalar_one_or_none()
    if storefront is None:
        return StorefrontHostResolution(
            kind=StorefrontHostKind.NOT_FOUND, subdomain=subdomain
        )

    owner_user = storefront.owner_user
    suspended = (
        not bool(storefront.is_active)
        or owner_user is None
        or bool(getattr(owner_user, "is_deleted", False))
        or _owner_account_status_value(owner_user) != UserAccountStatus.ACTIVE.value
        or not bool(getattr(owner_user, "can_use_storefront", True))
    )
    if suspended:
        return StorefrontHostResolution(
            kind=StorefrontHostKind.SUSPENDED,
            subdomain=subdomain,
            storefront=storefront,
            owner_user=owner_user,
        )
    return StorefrontHostResolution(
        kind=StorefrontHostKind.ACTIVE,
        subdomain=subdomain,
        storefront=storefront,
        owner_user=owner_user,
    )


# ------------------------------------------------------------- storefront JWT


def _storefront_jwt_secret() -> str:
    """Derive a storefront-only signing secret from the main JWT secret."""

    return hmac.new(
        settings.jwt_secret_key.encode("utf-8"),
        STOREFRONT_JWT_DERIVATION_SALT,
        hashlib.sha256,
    ).hexdigest()


def _invalid_token_error() -> BrokerStorefrontError:
    return BrokerStorefrontError(
        code="invalid_storefront_token",
        detail=_INVALID_TOKEN_DETAIL,
        status_code=401,
    )


def _encode_storefront_token(
    *,
    storefront_id: int,
    subdomain: str,
    customer_id: int,
    token_type: str,
    lifetime_seconds: int,
) -> str:
    issued_at = int(utc_now().timestamp())
    payload = {
        "sub": f"storefront_customer:{int(storefront_id)}:{int(customer_id)}",
        "scope": STOREFRONT_JWT_SCOPE,
        "token_type": token_type,
        "sf_id": int(storefront_id),
        "sf_sub": str(subdomain),
        "cust_id": int(customer_id),
        "jti": uuid.uuid4().hex,
        "iat": issued_at,
        "exp": issued_at + int(lifetime_seconds),
    }
    return jwt.encode(payload, _storefront_jwt_secret(), algorithm=settings.jwt_algorithm)


def create_storefront_token_pair(
    *,
    storefront_id: int,
    subdomain: str,
    customer_id: int,
) -> dict:
    """Issue a fresh access + refresh token pair for one storefront customer."""

    access_token = _encode_storefront_token(
        storefront_id=storefront_id,
        subdomain=subdomain,
        customer_id=customer_id,
        token_type=STOREFRONT_ACCESS_TOKEN_TYPE,
        lifetime_seconds=STOREFRONT_ACCESS_TOKEN_TTL_SECONDS,
    )
    refresh_token = _encode_storefront_token(
        storefront_id=storefront_id,
        subdomain=subdomain,
        customer_id=customer_id,
        token_type=STOREFRONT_REFRESH_TOKEN_TYPE,
        lifetime_seconds=STOREFRONT_REFRESH_TOKEN_TTL_SECONDS,
    )
    return {
        "access_token": access_token,
        "refresh_token": refresh_token,
        "token_type": "bearer",
        "expires_in": STOREFRONT_ACCESS_TOKEN_TTL_SECONDS,
    }


def decode_storefront_token(
    token: str,
    *,
    expected_token_type: str,
    expected_storefront_id: int,
    expected_subdomain: str,
) -> StorefrontTokenClaims:
    """Strictly validate one storefront token against its tenant boundary."""

    if not isinstance(token, str) or not token.strip():
        raise _invalid_token_error()

    try:
        expected_storefront = int(expected_storefront_id)
        expected_sub = str(expected_subdomain)
    except (TypeError, ValueError):
        raise _invalid_token_error()

    try:
        payload = jwt.decode(
            token,
            _storefront_jwt_secret(),
            algorithms=[settings.jwt_algorithm],
        )
    except (JWTError, ValueError, TypeError):
        raise _invalid_token_error()

    if not isinstance(payload, dict):
        raise _invalid_token_error()
    if payload.get("scope") != STOREFRONT_JWT_SCOPE:
        raise _invalid_token_error()
    if payload.get("token_type") != expected_token_type:
        raise _invalid_token_error()

    raw_storefront_id = payload.get("sf_id")
    raw_customer_id = payload.get("cust_id")
    if isinstance(raw_storefront_id, bool) or isinstance(raw_customer_id, bool):
        raise _invalid_token_error()
    try:
        storefront_id = int(raw_storefront_id)
        customer_id = int(raw_customer_id)
        exp = int(payload.get("exp"))
    except (TypeError, ValueError):
        raise _invalid_token_error()

    subdomain = payload.get("sf_sub")
    jti = payload.get("jti")
    if not isinstance(subdomain, str) or subdomain != expected_sub:
        raise _invalid_token_error()
    if storefront_id != expected_storefront:
        raise _invalid_token_error()
    if customer_id <= 0:
        raise _invalid_token_error()
    if not isinstance(jti, str) or not jti.strip():
        raise _invalid_token_error()
    if payload.get("sub") != f"storefront_customer:{storefront_id}:{customer_id}":
        raise _invalid_token_error()

    return StorefrontTokenClaims(
        storefront_id=storefront_id,
        subdomain=subdomain,
        customer_id=customer_id,
        jti=jti,
        token_type=str(expected_token_type),
        exp=exp,
    )


async def revoke_storefront_token_jti(
    redis_client,
    jti: str,
    ttl_seconds: int,
) -> None:
    if not isinstance(jti, str) or not jti.strip():
        return
    try:
        ttl = max(1, int(ttl_seconds))
    except (TypeError, ValueError):
        ttl = 1
    await redis_client.set(
        _REVOKED_JTI_KEY_TEMPLATE.format(jti=jti.strip()),
        "1",
        ex=ttl,
    )


async def is_storefront_token_revoked(redis_client, jti: str) -> bool:
    if not isinstance(jti, str) or not jti.strip():
        return True
    if redis_client is None:
        return True
    return bool(
        await redis_client.exists(_REVOKED_JTI_KEY_TEMPLATE.format(jti=jti.strip()))
    )


# ------------------------------------------------------------------ OTP flow


def _hash_otp(storefront_id: int, mobile: str, code: str) -> str:
    return hmac.new(
        _storefront_jwt_secret().encode("utf-8"),
        f"{int(storefront_id)}:{str(mobile)}:{str(code)}".encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()


def _safe_client_ip(client_ip: str | None) -> str:
    if not isinstance(client_ip, str):
        return "unknown"
    cleaned = client_ip.strip()
    if not cleaned or _has_control_chars(cleaned):
        return "unknown"
    return cleaned[:64]


def _otp_error(code: str, detail: str, status_code: int) -> BrokerStorefrontError:
    return BrokerStorefrontError(code=code, detail=detail, status_code=status_code)


def _otp_rate_limited_error() -> BrokerStorefrontError:
    return _otp_error(
        "otp_rate_limited",
        "تعداد درخواست‌های شما بیش از حد مجاز است؛ لطفاً کمی بعد دوباره تلاش کنید.",
        429,
    )


async def _increment_window_counter(
    redis_client, key: str, window_seconds: int
) -> int:
    count = int(await redis_client.incr(key))
    if count == 1:
        await redis_client.expire(key, int(window_seconds))
    else:
        current_ttl = await redis_client.ttl(key)
        if isinstance(current_ttl, int) and current_ttl < 0:
            await redis_client.expire(key, int(window_seconds))
    return count


async def _load_active_customer(
    db: AsyncSession,
    *,
    storefront_id: int,
    mobile: str,
) -> BrokerCustomer:
    stmt = select(BrokerCustomer).where(
        BrokerCustomer.storefront_id == int(storefront_id),
        BrokerCustomer.normalized_mobile_number == mobile,
        BrokerCustomer.deleted_at.is_(None),
    )
    customer = (await db.execute(stmt)).scalar_one_or_none()
    if customer is None:
        raise _otp_error(
            "customer_not_registered",
            _CUSTOMER_NOT_REGISTERED_DETAIL,
            403,
        )
    if not bool(customer.is_active):
        raise _otp_error("customer_inactive", _CUSTOMER_INACTIVE_DETAIL, 403)
    return customer


async def request_storefront_customer_otp(
    db: AsyncSession,
    redis_client,
    *,
    storefront: BrokerStorefront,
    mobile_number: object,
    client_ip: str | None = None,
) -> dict:
    """Send one rate-limited OTP to a registered storefront customer."""

    mobile = normalize_iran_mobile_number(mobile_number)
    storefront_id = int(storefront.id)

    ip_key = _OTP_IP_RATE_KEY_TEMPLATE.format(ip=_safe_client_ip(client_ip))
    ip_count = await _increment_window_counter(
        redis_client, ip_key, OTP_IP_WINDOW_SECONDS
    )
    if ip_count > OTP_MAX_PER_IP_15M:
        raise _otp_rate_limited_error()

    cooldown_key = _OTP_COOLDOWN_KEY_TEMPLATE.format(
        storefront_id=storefront_id, mobile=mobile
    )
    if await redis_client.exists(cooldown_key):
        raise _otp_error(
            "otp_cooldown_active",
            "درخواست کد تأیید پیش از موعد مجاز نیست؛ لطفاً کمی صبر کنید.",
            429,
        )

    mobile_key = _OTP_MOBILE_RATE_KEY_TEMPLATE.format(
        storefront_id=storefront_id, mobile=mobile
    )
    mobile_count = await _increment_window_counter(
        redis_client, mobile_key, OTP_MOBILE_WINDOW_SECONDS
    )
    if mobile_count > OTP_MAX_PER_MOBILE_HOUR:
        raise _otp_rate_limited_error()

    await _load_active_customer(db, storefront_id=storefront_id, mobile=mobile)

    code = f"{secrets.randbelow(1_000_000):06d}"
    ttl = int(getattr(settings, "otp_ttl_seconds", 120))
    code_key = _OTP_CODE_KEY_TEMPLATE.format(
        storefront_id=storefront_id, mobile=mobile
    )
    await redis_client.set(
        code_key,
        json.dumps({"hash": _hash_otp(storefront_id, mobile, code), "attempts": 0}),
        ex=ttl,
    )
    await redis_client.set(cooldown_key, "1", ex=OTP_COOLDOWN_SECONDS)

    try:
        outcome = await send_otp_sms_result_async(mobile, code)
    except Exception:
        logger.exception("Storefront OTP SMS delivery raised unexpectedly")
        await redis_client.delete(code_key)
        await redis_client.delete(cooldown_key)
        raise _otp_error(
            "otp_delivery_failed",
            "ارسال پیامک کد تأیید ناموفق بود؛ لطفاً دوباره تلاش کنید.",
            503,
        )
    if outcome == SMSDeliveryOutcome.FAILED:
        await redis_client.delete(code_key)
        await redis_client.delete(cooldown_key)
        raise _otp_error(
            "otp_delivery_failed",
            "ارسال پیامک کد تأیید ناموفق بود؛ لطفاً دوباره تلاش کنید.",
            503,
        )

    return {
        "sent": True,
        "expires_in_seconds": ttl,
        "cooldown_seconds": OTP_COOLDOWN_SECONDS,
    }


def _normalize_otp_code(code: object) -> str:
    if not isinstance(code, str):
        raise _otp_error("invalid_otp_format", "قالب کد تأیید نامعتبر است.", 400)
    normalized = normalize_persian_numerals(code.strip())
    if not _OTP_DIGITS_PATTERN.fullmatch(normalized):
        raise _otp_error("invalid_otp_format", "قالب کد تأیید نامعتبر است.", 400)
    return normalized


async def verify_storefront_customer_otp(
    db: AsyncSession,
    redis_client,
    *,
    storefront: BrokerStorefront,
    mobile_number: object,
    code: object,
) -> tuple[BrokerCustomer, dict]:
    """Verify one OTP, consume it once, and issue a token pair."""

    mobile = normalize_iran_mobile_number(mobile_number)
    normalized_code = _normalize_otp_code(code)
    storefront_id = int(storefront.id)
    code_key = _OTP_CODE_KEY_TEMPLATE.format(
        storefront_id=storefront_id, mobile=mobile
    )

    raw_record = await redis_client.get(code_key)
    if not raw_record:
        raise _otp_error(
            "otp_expired_or_missing",
            "کد تأیید منقضی شده یا نامعتبر است.",
            401,
        )
    try:
        record = json.loads(raw_record)
    except (TypeError, ValueError):
        record = None
    if not isinstance(record, dict) or not isinstance(record.get("hash"), str):
        await redis_client.delete(code_key)
        raise _otp_error(
            "otp_expired_or_missing",
            "کد تأیید منقضی شده یا نامعتبر است.",
            401,
        )

    attempts = int(record.get("attempts", 0) or 0) + 1
    expected_hash = record["hash"]

    if attempts > OTP_MAX_VERIFY_ATTEMPTS:
        await redis_client.delete(code_key)
        raise _otp_error(
            "otp_too_many_attempts",
            "تعداد تلاش‌های ناموفق بیش از حد مجاز است؛ کد جدید درخواست کنید.",
            429,
        )

    if not hmac.compare_digest(
        expected_hash, _hash_otp(storefront_id, mobile, normalized_code)
    ):
        remaining_ttl = await redis_client.ttl(code_key)
        if isinstance(remaining_ttl, int) and remaining_ttl == -2:
            raise _otp_error(
                "otp_expired_or_missing",
                "کد تأیید منقضی شده یا نامعتبر است.",
                401,
            )
        updated = json.dumps({"hash": expected_hash, "attempts": attempts})
        effective_ttl = (
            int(remaining_ttl)
            if isinstance(remaining_ttl, int) and remaining_ttl > 0
            else max(1, int(getattr(settings, "otp_ttl_seconds", 120)))
        )
        await redis_client.set(code_key, updated, ex=effective_ttl)
        raise _otp_error("otp_invalid", "کد تأیید نادرست است.", 401)

    # Correct code: burn it immediately so replay can never succeed.
    await redis_client.delete(code_key)

    customer = await _load_active_customer(
        db, storefront_id=storefront_id, mobile=mobile
    )
    customer.last_login_at = utc_now()
    await db.flush()

    token_pair = create_storefront_token_pair(
        storefront_id=storefront_id,
        subdomain=str(storefront.subdomain),
        customer_id=int(customer.id),
    )
    return customer, token_pair


__all__ = [
    "OTP_COOLDOWN_SECONDS",
    "OTP_LENGTH",
    "OTP_MAX_PER_IP_15M",
    "OTP_MAX_PER_MOBILE_HOUR",
    "OTP_MAX_VERIFY_ATTEMPTS",
    "STOREFRONT_ACCESS_TOKEN_TTL_SECONDS",
    "STOREFRONT_ACCESS_TOKEN_TYPE",
    "STOREFRONT_JWT_SCOPE",
    "STOREFRONT_REFRESH_TOKEN_TTL_SECONDS",
    "STOREFRONT_REFRESH_TOKEN_TYPE",
    "StorefrontHostKind",
    "StorefrontHostResolution",
    "StorefrontTokenClaims",
    "classify_storefront_host",
    "create_storefront_token_pair",
    "decode_storefront_token",
    "is_storefront_token_revoked",
    "request_storefront_customer_otp",
    "resolve_storefront_for_host",
    "revoke_storefront_token_jti",
    "verify_storefront_customer_otp",
]
