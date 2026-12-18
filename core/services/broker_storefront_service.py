"""Core domain logic for multi-tenant broker storefronts (*.talahub.net)."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation, ROUND_CEILING, ROUND_FLOOR, ROUND_HALF_UP
import re
import secrets

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from core.config import settings
from core.enums import UserAccountStatus
from core.registration_identity import normalize_persian_numerals
from core.services.accountant_relation_service import is_user_accountant
from core.services.broker_storefront_schedule import (
    normalize_hhmm_time,
    normalize_jalali_date_override,
    normalize_persian_weekday_override,
    normalize_trading_days,
    validate_trading_hours,
)
from core.services.customer_relation_service import is_user_customer
from core.utils import utc_now
from models.broker_storefront import (
    BrokerCustomer,
    BrokerOrderSide,
    BrokerStorefront,
    StorefrontOrderApprovalMode,
    StorefrontPricingMode,
    StorefrontSpreadType,
)
from models.user import User, UserRole


SUBDOMAIN_LOCKED_WITH_CUSTOMERS_MESSAGE = (
    "به‌علت اتصال مشتریان فعلی به این آدرس، تغییر ساب‌دامنه ممکن نیست؛ "
    "در صورت حذف همه مشتریان، امکان تغییر دوباره فعال می‌شود."
)

DEFAULT_BRAND_PRIMARY_COLOR = "#8C5A00"
DEFAULT_STOREFRONT_ROUNDING_TOMAN = Decimal("1000")
MAX_COMMISSION_RATE_PERCENT = Decimal("25.00")
MAX_COMMISSION_TOMAN = 500_000_000

ALLOWED_STOREFRONT_OWNER_ROLES = frozenset(
    {
        UserRole.STANDARD,
        UserRole.POLICE,
        UserRole.MIDDLE_MANAGER,
        UserRole.SUPER_ADMIN,
    }
)

RESERVED_SUBDOMAINS: frozenset[str] = frozenset(
    {
        "www",
        "api",
        "admin",
        "app",
        "mail",
        "smtp",
        "imap",
        "pop",
        "ftp",
        "ns1",
        "ns2",
        "ns3",
        "ns4",
        "dns",
        "cdn",
        "static",
        "assets",
        "media",
        "files",
        "uploads",
        "ws",
        "wss",
        "auth",
        "login",
        "logout",
        "register",
        "signup",
        "signin",
        "panel",
        "console",
        "dashboard",
        "ops",
        "operations",
        "support",
        "help",
        "status",
        "health",
        "metrics",
        "docs",
        "blog",
        "news",
        "tala",
        "talahub",
        "gold",
        "coin",
        "seke",
        "sekke",
        "abshodeh",
        "broker",
        "market",
        "trade",
        "trading",
        "shop",
        "store",
        "storefront",
        "test",
        "staging",
        "stage",
        "dev",
        "demo",
        "sandbox",
        "local",
        "localhost",
        "root",
        "system",
        "sys",
        "billing",
        "pay",
        "payment",
        "verify",
        "security",
        "abuse",
        "postmaster",
        "webmaster",
        "hostmaster",
        "m",
        "mobile",
        "web",
        "bot",
        "telegram",
        "my",
        "me",
        "account",
        "profile",
    }
)

_SUBDOMAIN_PATTERN = re.compile(r"^[a-z0-9](?:[a-z0-9-]{1,30})[a-z0-9]$")
_HEX_COLOR_PATTERN = re.compile(r"^#[0-9a-fA-F]{6}$")
_IRAN_MOBILE_PATTERN = re.compile(r"^09[0-9]{9}$")


class BrokerStorefrontError(ValueError):
    """Base domain error with structured machine code and HTTP status."""

    def __init__(self, *, code: str, detail: str, status_code: int = 400):
        self.code = str(code)
        self.detail = str(detail)
        self.status_code = int(status_code)
        super().__init__(self.detail)


class SubdomainValidationError(BrokerStorefrontError):
    def __init__(self, *, code: str = "invalid_subdomain", detail: str):
        super().__init__(code=code, detail=detail, status_code=400)


class SubdomainUnavailableError(BrokerStorefrontError):
    def __init__(
        self,
        *,
        code: str = "subdomain_taken",
        detail: str = "این ساب‌دامنه قبلاً توسط کاربر دیگری ثبت شده است.",
    ):
        super().__init__(code=code, detail=detail, status_code=409)


class SubdomainLockedError(BrokerStorefrontError):
    def __init__(
        self,
        *,
        code: str = "subdomain_locked_has_customers",
        detail: str = SUBDOMAIN_LOCKED_WITH_CUSTOMERS_MESSAGE,
    ):
        super().__init__(code=code, detail=detail, status_code=409)


class StorefrontPermissionError(BrokerStorefrontError):
    def __init__(self, *, code: str = "storefront_forbidden", detail: str):
        super().__init__(code=code, detail=detail, status_code=403)


class StorefrontPricingError(BrokerStorefrontError):
    def __init__(self, *, code: str = "invalid_storefront_pricing", detail: str):
        super().__init__(code=code, detail=detail, status_code=400)


class BrokerCustomerValidationError(BrokerStorefrontError):
    def __init__(self, *, code: str = "invalid_broker_customer", detail: str):
        super().__init__(code=code, detail=detail, status_code=400)


class BrokerCustomerConflictError(BrokerStorefrontError):
    def __init__(
        self,
        *,
        code: str = "broker_customer_duplicate_mobile",
        detail: str = "مشتری با این شماره موبایل قبلاً در لیست مشتریان شما ثبت شده است.",
    ):
        super().__init__(code=code, detail=detail, status_code=409)


@dataclass(frozen=True)
class SubdomainCheckResult:
    normalized: str
    full_url: str | None
    valid: bool
    available: bool
    reason_code: str | None = None
    message: str | None = None


def _configured_base_domain(base_domain: str | None = None) -> str:
    candidate = base_domain if base_domain is not None else getattr(settings, "storefront_base_domain", "talahub.net")
    cleaned = str(candidate or "").strip().lower()
    for prefix in ("https://", "http://"):
        if cleaned.startswith(prefix):
            cleaned = cleaned[len(prefix):]
    cleaned = cleaned.split("/", 1)[0].split(":", 1)[0].rstrip(".").strip()
    if not cleaned:
        raise ValueError("storefront_base_domain is empty")
    return cleaned


def _has_control_or_unsafe_chars(value: str) -> bool:
    return any(ord(ch) < 32 or ord(ch) == 127 for ch in value)


def normalize_and_validate_subdomain(raw_value: object) -> str:
    """Validate and canonicalize a broker subdomain slug."""
    if isinstance(raw_value, bool) or not isinstance(raw_value, str):
        raise SubdomainValidationError(
            code="subdomain_type_invalid",
            detail="ساب‌دامنه باید یک عبارت متنی معتبر باشد.",
        )
    if _has_control_or_unsafe_chars(raw_value):
        raise SubdomainValidationError(
            code="subdomain_invalid_chars",
            detail="ساب‌دامنه شامل کاراکترهای غیرمجاز است.",
        )

    cleaned = raw_value.strip().lower()
    if cleaned in RESERVED_SUBDOMAINS:
        raise SubdomainValidationError(
            code="subdomain_reserved",
            detail="این نام رزرو شده است و قابل انتخاب نیست.",
        )
    if len(cleaned) < 3 or len(cleaned) > 32:
        raise SubdomainValidationError(
            code="subdomain_length_invalid",
            detail="ساب‌دامنه باید بین ۳ تا ۳۲ کاراکتر باشد.",
        )
    if "--" in cleaned or cleaned.startswith("xn--"):
        raise SubdomainValidationError(
            code="subdomain_double_hyphen_forbidden",
            detail="استفاده از دو خط تیره پیاپی در ساب‌دامنه مجاز نیست.",
        )
    if not _SUBDOMAIN_PATTERN.fullmatch(cleaned):
        raise SubdomainValidationError(
            code="subdomain_format_invalid",
            detail="ساب‌دامنه فقط می‌تواند شامل حروف کوچک انگلیسی، عدد و خط تیره (بدون ابتدا یا انتهای خط تیره) باشد.",
        )
    return cleaned


def build_storefront_url(subdomain: str, *, base_domain: str | None = None) -> str:
    normalized_sub = normalize_and_validate_subdomain(subdomain)
    domain = _configured_base_domain(base_domain)
    return f"https://{normalized_sub}.{domain}"


def extract_subdomain_from_host(host: str | None, *, base_domain: str | None = None) -> str | None:
    """Extract a valid storefront subdomain from an HTTP Host header, or return None."""
    if not isinstance(host, str) or not host.strip() or _has_control_or_unsafe_chars(host):
        return None
    raw_host = host.split(",", 1)[0].strip().lower()
    host_without_port = raw_host.split(":", 1)[0].rstrip(".")
    domain = _configured_base_domain(base_domain)
    suffix = f".{domain}"
    if host_without_port == domain or not host_without_port.endswith(suffix):
        return None
    prefix = host_without_port[: -len(suffix)]
    if not prefix or "." in prefix:
        return None
    try:
        return normalize_and_validate_subdomain(prefix)
    except SubdomainValidationError:
        return None


def normalize_and_validate_brand_name(raw_value: object) -> str:
    if isinstance(raw_value, bool) or not isinstance(raw_value, str):
        raise BrokerStorefrontError(
            code="invalid_brand_name",
            detail="نام تجاری باید متن معتبر باشد.",
        )
    if _has_control_or_unsafe_chars(raw_value) or "<" in raw_value or ">" in raw_value:
        raise BrokerStorefrontError(
            code="unsafe_brand_name",
            detail="نام تجاری شامل کاراکتر غیرمجاز است.",
        )
    cleaned = " ".join(raw_value.strip().split())
    if len(cleaned) < 2 or len(cleaned) > 80:
        raise BrokerStorefrontError(
            code="brand_name_length_invalid",
            detail="نام تجاری باید بین ۲ تا ۸۰ کاراکتر باشد.",
        )
    return cleaned


def normalize_and_validate_hex_color(raw_value: object) -> str:
    if raw_value is None:
        return DEFAULT_BRAND_PRIMARY_COLOR
    if isinstance(raw_value, bool) or not isinstance(raw_value, str):
        raise BrokerStorefrontError(
            code="invalid_primary_color",
            detail="کد رنگ باید در قالب هگز (#RRGGBB) باشد.",
        )
    cleaned = raw_value.strip()
    if not _HEX_COLOR_PATTERN.fullmatch(cleaned):
        raise BrokerStorefrontError(
            code="invalid_primary_color",
            detail="کد رنگ نامعتبر است؛ فرمت صحیح مانند #8C5A00 است.",
        )
    return cleaned.upper()


def _normalize_optional_text(
    raw_value: object,
    *,
    field_label: str,
    max_length: int,
) -> str | None:
    if raw_value is None:
        return None
    if isinstance(raw_value, bool) or not isinstance(raw_value, str):
        raise BrokerStorefrontError(
            code="invalid_text_field",
            detail=f"مقدار «{field_label}» نامعتبر است.",
        )
    if "<" in raw_value or ">" in raw_value or "\x00" in raw_value:
        raise BrokerStorefrontError(
            code="unsafe_text_field",
            detail=f"مقدار «{field_label}» شامل کاراکتر غیرمجاز است.",
        )
    cleaned = raw_value.strip()
    if not cleaned:
        return None
    if len(cleaned) > max_length:
        raise BrokerStorefrontError(
            code="text_field_too_long",
            detail=f"حداکثر طول «{field_label}» برابر {max_length} کاراکتر است.",
        )
    return cleaned


def normalize_iran_mobile_number(raw_value: object) -> str:
    if isinstance(raw_value, bool) or not isinstance(raw_value, str):
        raise BrokerCustomerValidationError(
            code="invalid_mobile_number",
            detail="شماره موبایل باید به صورت متن معتبر وارد شود.",
        )
    if _has_control_or_unsafe_chars(raw_value):
        raise BrokerCustomerValidationError(
            code="invalid_mobile_number",
            detail="شماره موبایل شامل کاراکتر غیرمجاز است.",
        )
    cleaned = normalize_persian_numerals(raw_value.strip())
    cleaned = re.sub(r"[\s\-()]+", "", cleaned)
    if cleaned.startswith("+98"):
        cleaned = "0" + cleaned[3:]
    elif cleaned.startswith("0098"):
        cleaned = "0" + cleaned[4:]
    elif cleaned.startswith("98") and len(cleaned) == 12:
        cleaned = "0" + cleaned[2:]
    if not _IRAN_MOBILE_PATTERN.fullmatch(cleaned):
        raise BrokerCustomerValidationError(
            code="invalid_mobile_number",
            detail="شماره موبایل باید ۱۱ رقم و با ۰۹ شروع شود.",
        )
    return cleaned


def _coerce_finite_decimal(raw_value: object, *, field_label: str) -> Decimal:
    if isinstance(raw_value, bool) or raw_value is None:
        raise StorefrontPricingError(
            code="invalid_numeric_value",
            detail=f"مقدار عددی «{field_label}» نامعتبر است.",
        )
    if isinstance(raw_value, str):
        raw_text = normalize_persian_numerals(raw_value.strip())
        if not raw_text:
            raise StorefrontPricingError(
                code="invalid_numeric_value",
                detail=f"مقدار عددی «{field_label}» خالی است.",
            )
    else:
        raw_text = str(raw_value)
    try:
        dec = raw_value if isinstance(raw_value, Decimal) else Decimal(raw_text)
    except (InvalidOperation, ValueError, TypeError) as exc:
        raise StorefrontPricingError(
            code="invalid_numeric_value",
            detail=f"مقدار عددی «{field_label}» نامعتبر است.",
        ) from exc
    if not dec.is_finite():
        raise StorefrontPricingError(
            code="non_finite_numeric_value",
            detail=f"مقدار عددی «{field_label}» مجاز نیست.",
        )
    return dec


def normalize_commission_rate(raw_value: object, *, allow_none: bool = True) -> Decimal | None:
    if raw_value is None or (isinstance(raw_value, str) and not raw_value.strip()):
        if allow_none:
            return None
        return Decimal("0.00")
    try:
        dec = _coerce_finite_decimal(raw_value, field_label="نرخ کمیسیون")
    except StorefrontPricingError as exc:
        raise BrokerCustomerValidationError(code=exc.code, detail=exc.detail) from exc
    if dec < Decimal("0") or dec > MAX_COMMISSION_RATE_PERCENT:
        raise BrokerCustomerValidationError(
            code="commission_rate_out_of_range",
            detail="نرخ کمیسیون باید بین ۰ تا ۲۵ درصد باشد.",
        )
    return dec.quantize(Decimal("0.01"))


def normalize_commission_toman_value(
    raw_value: object,
    *,
    field_label: str = "مبلغ کمیسیون",
    allow_none: bool = True,
) -> int | None:
    if raw_value is None or (isinstance(raw_value, str) and not raw_value.strip()):
        return None if allow_none else 0
    if isinstance(raw_value, bool):
        raise BrokerCustomerValidationError(
            code="invalid_commission_toman",
            detail=f"مقدار «{field_label}» نامعتبر است.",
        )
    candidate: object = raw_value
    if isinstance(raw_value, str):
        cleaned = normalize_persian_numerals(raw_value.strip())
        cleaned = (
            cleaned.replace(",", "")
            .replace("،", "")
            .replace("_", "")
            .replace("٬", "")
        )
        candidate = re.sub(r"\s+", "", cleaned)
    try:
        dec = _coerce_finite_decimal(candidate, field_label=field_label)
    except StorefrontPricingError as exc:
        raise BrokerCustomerValidationError(
            code="invalid_commission_toman",
            detail=exc.detail,
        ) from exc
    if dec != dec.to_integral_value():
        raise BrokerCustomerValidationError(
            code="invalid_commission_toman",
            detail=f"مقدار «{field_label}» باید عدد صحیح به تومان باشد.",
        )
    value = int(dec)
    if value < 0 or value > MAX_COMMISSION_TOMAN:
        raise BrokerCustomerValidationError(
            code="commission_toman_out_of_range",
            detail=f"مقدار «{field_label}» باید بین ۰ تا ۵۰۰٬۰۰۰٬۰۰۰ تومان باشد.",
        )
    return value


def normalize_commodity_commissions_toman(raw_value: object) -> dict[str, int]:
    if raw_value is None:
        return {}
    if not isinstance(raw_value, Mapping):
        raise BrokerCustomerValidationError(
            code="invalid_commodity_commissions",
            detail="ساختار کمیسیون سکه‌ها نامعتبر است.",
        )
    normalized: dict[str, int] = {}
    for raw_key, raw_amount in raw_value.items():
        if isinstance(raw_key, bool):
            raise BrokerCustomerValidationError(
                code="invalid_commodity_commissions",
                detail="شناسه کالا در کمیسیون سکه‌ها نامعتبر است.",
            )
        if isinstance(raw_key, str):
            key_text = normalize_persian_numerals(raw_key.strip())
            key_text = (
                key_text.replace(",", "")
                .replace("،", "")
                .replace("_", "")
                .replace("٬", "")
            )
            key_text = re.sub(r"\s+", "", key_text)
            try:
                commodity_id = int(key_text)
            except (TypeError, ValueError) as exc:
                raise BrokerCustomerValidationError(
                    code="invalid_commodity_commissions",
                    detail="شناسه کالا در کمیسیون سکه‌ها نامعتبر است.",
                ) from exc
        elif isinstance(raw_key, int):
            commodity_id = raw_key
        else:
            raise BrokerCustomerValidationError(
                code="invalid_commodity_commissions",
                detail="شناسه کالا در کمیسیون سکه‌ها نامعتبر است.",
            )
        if commodity_id <= 0:
            raise BrokerCustomerValidationError(
                code="invalid_commodity_commissions",
                detail="شناسه کالا در کمیسیون سکه‌ها نامعتبر است.",
            )
        amount = normalize_commission_toman_value(
            raw_amount,
            field_label="مبلغ کمیسیون",
            allow_none=True,
        )
        if amount is not None:
            normalized[str(int(commodity_id))] = int(amount)
    return normalized


def normalize_trade_quantity(
    raw_value: object,
    *,
    field_name: str,
    allow_none: bool = False,
) -> Decimal | None:
    if raw_value is None or (isinstance(raw_value, str) and not raw_value.strip()):
        if allow_none:
            return None
        raise BrokerCustomerValidationError(
            code="quantity_required",
            detail=f"مقدار «{field_name}» الزامی است.",
        )
    try:
        dec = _coerce_finite_decimal(raw_value, field_label=field_name)
    except StorefrontPricingError as exc:
        raise BrokerCustomerValidationError(code=exc.code, detail=exc.detail) from exc
    if dec <= Decimal("0"):
        raise BrokerCustomerValidationError(
            code="quantity_not_positive",
            detail=f"مقدار «{field_name}» باید بزرگ‌تر از صفر باشد.",
        )
    return dec.quantize(Decimal("0.001"))


def validate_quantity_bounds(min_qty: Decimal | None, max_qty: Decimal | None) -> None:
    if min_qty is not None and max_qty is not None and min_qty > max_qty:
        raise BrokerCustomerValidationError(
            code="quantity_bounds_inverted",
            detail="حداقل مقدار معامله نمی‌تواند از حداکثر بیشتر باشد.",
        )


def _normalize_order_side(side: BrokerOrderSide | str) -> str:
    raw = getattr(side, "value", side)
    if not isinstance(raw, str):
        raise StorefrontPricingError(code="invalid_side", detail="جهت معامله نامعتبر است.")
    normalized = raw.strip().lower()
    if normalized not in {BrokerOrderSide.BUY.value, BrokerOrderSide.SELL.value}:
        raise StorefrontPricingError(code="invalid_side", detail="جهت معامله باید خرید یا فروش باشد.")
    return normalized


def _normalize_spread_type(spread_type: StorefrontSpreadType | str) -> str:
    raw = getattr(spread_type, "value", spread_type)
    if not isinstance(raw, str):
        raise StorefrontPricingError(code="invalid_spread_type", detail="نوع اختلاف قیمت نامعتبر است.")
    normalized = raw.strip().lower()
    if normalized not in {StorefrontSpreadType.FIXED_TOMAN.value, StorefrontSpreadType.PERCENT.value}:
        raise StorefrontPricingError(code="invalid_spread_type", detail="نوع اختلاف قیمت نامعتبر است.")
    return normalized


def calculate_storefront_quote_price_toman(
    *,
    base_price_toman: int | Decimal | str,
    side: BrokerOrderSide | str,
    spread_type: StorefrontSpreadType | str = StorefrontSpreadType.FIXED_TOMAN,
    spread_value: Decimal | int | float | str = Decimal("0"),
    commission_rate: Decimal | int | float | str | None = Decimal("0"),
    commission_toman: int | Decimal | str | None = 0,
    rounding_unit_toman: Decimal | int = DEFAULT_STOREFRONT_ROUNDING_TOMAN,
) -> int:
    """Compute customer-facing buy/sell price in canonical full Toman.

    Customer BUY adds spread + commission and rounds UP to `rounding_unit_toman`.
    Customer SELL subtracts spread + commission and rounds DOWN to `rounding_unit_toman`.
    """
    base_dec = _coerce_finite_decimal(base_price_toman, field_label="قیمت مرجع")
    if base_dec <= Decimal("0") or base_dec != base_dec.to_integral_value():
        raise StorefrontPricingError(
            code="invalid_base_price",
            detail="قیمت مرجع باید عدد صحیح و بزرگ‌تر از صفر (تومان) باشد.",
        )

    normalized_side = _normalize_order_side(side)
    normalized_spread_type = _normalize_spread_type(spread_type)

    spread_dec = _coerce_finite_decimal(spread_value, field_label="اختلاف قیمت")
    if spread_dec < Decimal("0"):
        raise StorefrontPricingError(
            code="negative_spread",
            detail="اختلاف قیمت نمی‌تواند منفی باشد.",
        )
    if normalized_spread_type == StorefrontSpreadType.PERCENT.value and spread_dec > MAX_COMMISSION_RATE_PERCENT:
        raise StorefrontPricingError(
            code="spread_percent_out_of_range",
            detail="اختلاف قیمت درصدی نمی‌تواند بیشتر از ۲۵ درصد باشد.",
        )

    rate_dec = (
        Decimal("0")
        if commission_rate is None
        else _coerce_finite_decimal(commission_rate, field_label="نرخ کمیسیون")
    )
    if rate_dec < Decimal("0") or rate_dec > MAX_COMMISSION_RATE_PERCENT:
        raise StorefrontPricingError(
            code="commission_out_of_range",
            detail="نرخ کمیسیون باید بین ۰ تا ۲۵ درصد باشد.",
        )

    try:
        normalized_commission_toman = normalize_commission_toman_value(
            commission_toman,
            field_label="مبلغ کمیسیون",
            allow_none=True,
        )
    except BrokerCustomerValidationError as exc:
        raise StorefrontPricingError(code=exc.code, detail=exc.detail) from exc
    comm_toman_int = int(normalized_commission_toman or 0)

    unit_dec = _coerce_finite_decimal(rounding_unit_toman, field_label="واحد رندکردن")
    if unit_dec < Decimal("1") or unit_dec != unit_dec.to_integral_value():
        raise StorefrontPricingError(
            code="invalid_rounding_unit",
            detail="واحد رندکردن قیمت باید عدد صحیح مثبت باشد.",
        )

    spread_delta = (
        spread_dec
        if normalized_spread_type == StorefrontSpreadType.FIXED_TOMAN.value
        else (base_dec * spread_dec / Decimal("100"))
    )
    commission_delta = Decimal(comm_toman_int) + (base_dec * rate_dec / Decimal("100"))
    total_delta = spread_delta + commission_delta

    if normalized_side == BrokerOrderSide.BUY.value:
        raw_adjusted = base_dec + total_delta
        rounding_mode = ROUND_CEILING
    else:
        raw_adjusted = base_dec - total_delta
        rounding_mode = ROUND_FLOOR

    if raw_adjusted <= Decimal("0"):
        raise StorefrontPricingError(
            code="resulting_price_non_positive",
            detail="قیمت نهایی محاسبه‌شده صفر یا منفی شد.",
        )

    rounded_units = (raw_adjusted / unit_dec).to_integral_value(rounding=rounding_mode)
    final_price = int(rounded_units * unit_dec)
    if final_price <= 0:
        raise StorefrontPricingError(
            code="resulting_price_non_positive",
            detail="قیمت نهایی پس از رندکردن صفر یا منفی شد.",
        )
    return final_price


def calculate_order_total_toman(quoted_price_toman: int, quantity: Decimal | int | str) -> int:
    price_dec = _coerce_finite_decimal(quoted_price_toman, field_label="قیمت سفارش")
    if price_dec <= Decimal("0") or price_dec != price_dec.to_integral_value():
        raise StorefrontPricingError(
            code="invalid_quoted_price",
            detail="قیمت سفارش باید عدد صحیح مثبت باشد.",
        )
    qty_dec = normalize_trade_quantity(quantity, field_name="مقدار سفارش", allow_none=False)
    total_dec = (price_dec * qty_dec).quantize(Decimal("1"), rounding=ROUND_HALF_UP)
    total = int(total_dec)
    if total <= 0:
        raise StorefrontPricingError(
            code="order_total_non_positive",
            detail="مبلغ کل سفارش باید بزرگ‌تر از صفر باشد.",
        )
    return total


def generate_broker_order_public_id() -> str:
    return f"TH-{secrets.token_hex(6).upper()}"


async def check_user_storefront_eligibility(
    db: AsyncSession,
    user: User | object | None,
) -> tuple[bool, str | None]:
    """Verify whether a user can own and operate a broker storefront."""
    if user is None:
        return False, "user_not_found"
    if getattr(user, "is_deleted", False):
        return False, "user_deleted"

    status = getattr(user, "account_status", None)
    status_val = getattr(status, "value", status)
    if status_val != UserAccountStatus.ACTIVE.value:
        return False, "user_inactive"

    if getattr(user, "role", None) not in ALLOWED_STOREFRONT_OWNER_ROLES:
        return False, "role_not_allowed"

    if not bool(getattr(user, "can_use_storefront", True)):
        return False, "storefront_disabled_by_admin"

    user_id = getattr(user, "id", None)
    if user_id is None:
        return False, "user_not_found"

    if await is_user_accountant(db, int(user_id)):
        return False, "accountant_not_allowed"
    if await is_user_customer(db, int(user_id)):
        return False, "platform_customer_not_allowed"

    return True, None


async def count_active_storefront_customers(db: AsyncSession, storefront_id: int) -> int:
    stmt = select(func.count(BrokerCustomer.id)).where(
        BrokerCustomer.storefront_id == int(storefront_id),
        BrokerCustomer.deleted_at.is_(None),
    )
    count = (await db.execute(stmt)).scalar_one()
    return int(count or 0)


async def get_storefront_by_owner(db: AsyncSession, owner_user_id: int) -> BrokerStorefront | None:
    stmt = select(BrokerStorefront).where(BrokerStorefront.owner_user_id == int(owner_user_id))
    return (await db.execute(stmt)).scalar_one_or_none()


async def get_storefront_by_subdomain(db: AsyncSession, raw_subdomain: object) -> BrokerStorefront | None:
    normalized = normalize_and_validate_subdomain(raw_subdomain)
    stmt = select(BrokerStorefront).where(BrokerStorefront.subdomain == normalized)
    return (await db.execute(stmt)).scalar_one_or_none()


async def check_subdomain_availability(
    db: AsyncSession,
    raw_subdomain: object,
    *,
    exclude_storefront_id: int | None = None,
    base_domain: str | None = None,
) -> SubdomainCheckResult:
    try:
        normalized = normalize_and_validate_subdomain(raw_subdomain)
    except SubdomainValidationError as exc:
        raw_preview = raw_subdomain.strip().lower() if isinstance(raw_subdomain, str) else ""
        return SubdomainCheckResult(
            normalized=raw_preview,
            full_url=None,
            valid=False,
            available=False,
            reason_code=exc.code,
            message=exc.detail,
        )

    stmt = select(BrokerStorefront.id).where(BrokerStorefront.subdomain == normalized)
    if exclude_storefront_id is not None:
        stmt = stmt.where(BrokerStorefront.id != int(exclude_storefront_id))
    existing_id = (await db.execute(stmt)).scalar_one_or_none()
    full_url = build_storefront_url(normalized, base_domain=base_domain)

    if existing_id is not None:
        return SubdomainCheckResult(
            normalized=normalized,
            full_url=full_url,
            valid=True,
            available=False,
            reason_code="subdomain_taken",
            message="این ساب‌دامنه قبلاً ثبت شده است؛ عبارت دیگری انتخاب کنید.",
        )

    return SubdomainCheckResult(
        normalized=normalized,
        full_url=full_url,
        valid=True,
        available=True,
        reason_code=None,
        message="این آدرس آزاد است و می‌توانید ثبت کنید.",
    )


async def create_broker_storefront(
    db: AsyncSession,
    *,
    owner_user: User | object,
    subdomain: object,
    brand_name: object,
    primary_color: object = DEFAULT_BRAND_PRIMARY_COLOR,
    contact_phone: object = None,
    contact_address: object = None,
    welcome_note: object = None,
) -> BrokerStorefront:
    eligible, reason = await check_user_storefront_eligibility(db, owner_user)
    if not eligible:
        raise StorefrontPermissionError(
            code=reason or "storefront_forbidden",
            detail="دسترسی ساخت وب‌اپ اختصاصی برای این حساب فعال نیست.",
        )

    owner_id = int(owner_user.id)
    existing_owner_storefront = await get_storefront_by_owner(db, owner_id)
    if existing_owner_storefront is not None:
        raise BrokerStorefrontError(
            code="storefront_already_exists",
            detail="شما قبلاً وب‌اپ اختصاصی خود را ثبت کرده‌اید.",
            status_code=409,
        )

    normalized_sub = normalize_and_validate_subdomain(subdomain)
    existing_sub = await db.execute(
        select(BrokerStorefront.id).where(BrokerStorefront.subdomain == normalized_sub)
    )
    if existing_sub.scalar_one_or_none() is not None:
        raise SubdomainUnavailableError()

    normalized_brand = normalize_and_validate_brand_name(brand_name)
    normalized_color = normalize_and_validate_hex_color(primary_color)
    normalized_phone = _normalize_optional_text(contact_phone, field_label="شماره تماس", max_length=32)
    normalized_address = _normalize_optional_text(contact_address, field_label="آدرس", max_length=500)
    normalized_note = _normalize_optional_text(welcome_note, field_label="پیام خوش‌آمد", max_length=300)

    storefront = BrokerStorefront(
        owner_user_id=owner_id,
        subdomain=normalized_sub,
        brand_name=normalized_brand,
        primary_color=normalized_color,
        contact_phone=normalized_phone,
        contact_address=normalized_address,
        welcome_note=normalized_note,
        is_active=True,
        is_trading_open=False,
        order_approval_mode=StorefrontOrderApprovalMode.MANUAL_APPROVAL,
        order_timeout_seconds=int(getattr(settings, "storefront_default_order_timeout_seconds", 60)),
        default_commission_rate=Decimal("0.00"),
        version_id=1,
    )
    db.add(storefront)
    await db.flush()
    return storefront


_UNSET = object()


async def update_broker_storefront(
    db: AsyncSession,
    *,
    storefront_id: int,
    owner_user_id: int,
    subdomain: object = _UNSET,
    brand_name: object = _UNSET,
    primary_color: object = _UNSET,
    contact_phone: object = _UNSET,
    contact_address: object = _UNSET,
    welcome_note: object = _UNSET,
    is_trading_open: object = _UNSET,
    order_approval_mode: object = _UNSET,
    order_timeout_seconds: object = _UNSET,
    default_commission_rate: object = _UNSET,
    default_commissions_toman: object = _UNSET,
    trading_schedule_enabled: object = _UNSET,
    trading_days: object = _UNSET,
    trading_open_time: object = _UNSET,
    trading_close_time: object = _UNSET,
    cash_cutoff_time: object = _UNSET,
    tomorrow_weekday_override: object = _UNSET,
    tomorrow_date_override: object = _UNSET,
    day_after_weekday_override: object = _UNSET,
    day_after_date_override: object = _UNSET,
    market_header_message: object = _UNSET,
    entry_notice_message: object = _UNSET,
) -> BrokerStorefront:
    stmt = (
        select(BrokerStorefront)
        .where(
            BrokerStorefront.id == int(storefront_id),
            BrokerStorefront.owner_user_id == int(owner_user_id),
        )
        .with_for_update()
    )
    storefront = (await db.execute(stmt)).scalar_one_or_none()
    if storefront is None:
        raise BrokerStorefrontError(
            code="storefront_not_found",
            detail="وب‌اپ اختصاصی یافت نشد.",
            status_code=404,
        )

    if subdomain is not _UNSET:
        normalized_sub = normalize_and_validate_subdomain(subdomain)
        if normalized_sub != storefront.subdomain:
            active_customer_count = await count_active_storefront_customers(db, storefront.id)
            if active_customer_count > 0:
                raise SubdomainLockedError(
                    code="subdomain_locked_has_customers",
                    detail=SUBDOMAIN_LOCKED_WITH_CUSTOMERS_MESSAGE,
                )
            dup_stmt = select(BrokerStorefront.id).where(
                BrokerStorefront.subdomain == normalized_sub,
                BrokerStorefront.id != storefront.id,
            )
            if (await db.execute(dup_stmt)).scalar_one_or_none() is not None:
                raise SubdomainUnavailableError()
            storefront.subdomain = normalized_sub

    if brand_name is not _UNSET:
        storefront.brand_name = normalize_and_validate_brand_name(brand_name)
    if primary_color is not _UNSET:
        storefront.primary_color = normalize_and_validate_hex_color(primary_color)
    if contact_phone is not _UNSET:
        storefront.contact_phone = _normalize_optional_text(
            contact_phone,
            field_label="شماره تماس",
            max_length=32,
        )
    if contact_address is not _UNSET:
        storefront.contact_address = _normalize_optional_text(
            contact_address,
            field_label="آدرس",
            max_length=500,
        )
    if welcome_note is not _UNSET:
        storefront.welcome_note = _normalize_optional_text(
            welcome_note,
            field_label="پیام خوش‌آمد",
            max_length=300,
        )
    if is_trading_open is not _UNSET:
        if not isinstance(is_trading_open, bool):
            raise BrokerStorefrontError(
                code="invalid_trading_open_flag",
                detail="وضعیت باز یا بسته بودن معاملات نامعتبر است.",
            )
        storefront.is_trading_open = is_trading_open
    if order_approval_mode is not _UNSET:
        raw_mode = getattr(order_approval_mode, "value", order_approval_mode)
        try:
            storefront.order_approval_mode = StorefrontOrderApprovalMode(str(raw_mode).strip().lower())
        except ValueError as exc:
            raise BrokerStorefrontError(
                code="invalid_order_approval_mode",
                detail="حالت تأیید سفارش نامعتبر است.",
            ) from exc
    if order_timeout_seconds is not _UNSET:
        if isinstance(order_timeout_seconds, bool):
            raise BrokerStorefrontError(
                code="invalid_order_timeout",
                detail="مهلت تأیید سفارش نامعتبر است.",
            )
        try:
            timeout_val = int(order_timeout_seconds)
        except (TypeError, ValueError) as exc:
            raise BrokerStorefrontError(
                code="invalid_order_timeout",
                detail="مهلت تأیید سفارش نامعتبر است.",
            ) from exc
        if timeout_val < 15 or timeout_val > 600:
            raise BrokerStorefrontError(
                code="order_timeout_out_of_range",
                detail="مهلت تأیید سفارش باید بین ۱۵ تا ۶۰۰ ثانیه باشد.",
            )
        storefront.order_timeout_seconds = timeout_val
    if default_commission_rate is not _UNSET:
        normalized_default_rate = normalize_commission_rate(
            default_commission_rate,
            allow_none=False,
        )
        storefront.default_commission_rate = (
            normalized_default_rate if normalized_default_rate is not None else Decimal("0.00")
        )
    if default_commissions_toman is not _UNSET:
        storefront.default_commissions_toman = normalize_commodity_commissions_toman(
            default_commissions_toman
        )

    if trading_schedule_enabled is not _UNSET:
        if not isinstance(trading_schedule_enabled, bool):
            raise BrokerStorefrontError(
                code="invalid_trading_schedule_flag",
                detail="وضعیت زمان‌بندی معاملات نامعتبر است.",
            )
        storefront.trading_schedule_enabled = trading_schedule_enabled
    if trading_days is not _UNSET:
        storefront.trading_days = normalize_trading_days(trading_days)
    if trading_open_time is not _UNSET:
        storefront.trading_open_time = normalize_hhmm_time(
            trading_open_time,
            field_label="ساعت شروع معاملات",
            allow_none=True,
        )
    if trading_close_time is not _UNSET:
        storefront.trading_close_time = normalize_hhmm_time(
            trading_close_time,
            field_label="ساعت پایان معاملات",
            allow_none=True,
        )
    if (
        trading_schedule_enabled is not _UNSET
        or trading_open_time is not _UNSET
        or trading_close_time is not _UNSET
    ):
        validate_trading_hours(
            getattr(storefront, "trading_open_time", None),
            getattr(storefront, "trading_close_time", None),
            schedule_enabled=bool(
                getattr(storefront, "trading_schedule_enabled", False)
            ),
        )
    if cash_cutoff_time is not _UNSET:
        storefront.cash_cutoff_time = normalize_hhmm_time(
            cash_cutoff_time,
            field_label="ساعت پایان ثبت سفارش نقدی",
            allow_none=True,
        )
    if tomorrow_weekday_override is not _UNSET:
        storefront.tomorrow_weekday_override = normalize_persian_weekday_override(
            tomorrow_weekday_override,
            field_label="روز هفته فردا",
        )
    if tomorrow_date_override is not _UNSET:
        storefront.tomorrow_date_override = normalize_jalali_date_override(
            tomorrow_date_override,
            field_label="تاریخ فردا",
        )
    if day_after_weekday_override is not _UNSET:
        storefront.day_after_weekday_override = normalize_persian_weekday_override(
            day_after_weekday_override,
            field_label="روز هفته پس‌فردا",
        )
    if day_after_date_override is not _UNSET:
        storefront.day_after_date_override = normalize_jalali_date_override(
            day_after_date_override,
            field_label="تاریخ پس‌فردا",
        )
    if market_header_message is not _UNSET:
        storefront.market_header_message = _normalize_optional_text(
            market_header_message,
            field_label="پیام سربرگ بازار",
            max_length=500,
        )
    if entry_notice_message is not _UNSET:
        storefront.entry_notice_message = _normalize_optional_text(
            entry_notice_message,
            field_label="پیام اطلاع‌رسانی ورود",
            max_length=1000,
        )

    storefront.version_id = max(int(getattr(storefront, "version_id", 1) or 1), 1) + 1
    await db.flush()
    return storefront


async def create_broker_customer(
    db: AsyncSession,
    *,
    storefront_id: int,
    owner_user_id: int,
    full_name: object,
    mobile_number: object,
    commission_rate: object = None,
    commodity_commissions_toman: object = None,
    min_trade_quantity: object = None,
    max_trade_quantity: object = None,
    max_daily_trades: object = None,
    notes: object = None,
    custom_market_header_message: object = None,
    custom_entry_notice_message: object = None,
) -> BrokerCustomer:
    # Lock the parent storefront row so concurrent subdomain updates serialize against customer creation.
    sf_stmt = (
        select(BrokerStorefront)
        .where(
            BrokerStorefront.id == int(storefront_id),
            BrokerStorefront.owner_user_id == int(owner_user_id),
        )
        .with_for_update()
    )
    storefront = (await db.execute(sf_stmt)).scalar_one_or_none()
    if storefront is None:
        raise BrokerStorefrontError(
            code="storefront_not_found",
            detail="وب‌اپ اختصاصی یافت نشد.",
            status_code=404,
        )

    cleaned_name = _normalize_optional_text(full_name, field_label="نام مشتری", max_length=120)
    if not cleaned_name or len(cleaned_name) < 2:
        raise BrokerCustomerValidationError(
            code="invalid_customer_name",
            detail="نام مشتری باید حداقل ۲ کاراکتر باشد.",
        )

    normalized_mobile = normalize_iran_mobile_number(mobile_number)
    normalized_rate = normalize_commission_rate(commission_rate, allow_none=True)
    normalized_commodity_commissions = normalize_commodity_commissions_toman(
        commodity_commissions_toman
    )
    min_qty = normalize_trade_quantity(min_trade_quantity, field_name="حداقل مقدار معامله", allow_none=True)
    max_qty = normalize_trade_quantity(max_trade_quantity, field_name="حداکثر مقدار معامله", allow_none=True)
    validate_quantity_bounds(min_qty, max_qty)

    normalized_daily_trades: int | None = None
    if max_daily_trades is not None and str(max_daily_trades).strip() != "":
        if isinstance(max_daily_trades, bool):
            raise BrokerCustomerValidationError(
                code="invalid_max_daily_trades",
                detail="سقف تعداد معاملات روزانه نامعتبر است.",
            )
        try:
            normalized_daily_trades = int(max_daily_trades)
        except (TypeError, ValueError) as exc:
            raise BrokerCustomerValidationError(
                code="invalid_max_daily_trades",
                detail="سقف تعداد معاملات روزانه نامعتبر است.",
            ) from exc
        if normalized_daily_trades < 0:
            raise BrokerCustomerValidationError(
                code="invalid_max_daily_trades",
                detail="سقف تعداد معاملات روزانه نمی‌تواند منفی باشد.",
            )

    cleaned_notes = _normalize_optional_text(notes, field_label="یادداشت", max_length=300)
    cleaned_custom_header = _normalize_optional_text(
        custom_market_header_message,
        field_label="پیام سربرگ بازار مشتری",
        max_length=500,
    )
    cleaned_custom_notice = _normalize_optional_text(
        custom_entry_notice_message,
        field_label="پیام اطلاع‌رسانی ورود مشتری",
        max_length=1000,
    )

    dup_stmt = select(BrokerCustomer.id).where(
        BrokerCustomer.storefront_id == storefront.id,
        BrokerCustomer.normalized_mobile_number == normalized_mobile,
        BrokerCustomer.deleted_at.is_(None),
    )
    if (await db.execute(dup_stmt)).scalar_one_or_none() is not None:
        raise BrokerCustomerConflictError()

    customer = BrokerCustomer(
        storefront_id=storefront.id,
        full_name=cleaned_name,
        mobile_number=normalized_mobile,
        normalized_mobile_number=normalized_mobile,
        commission_rate=normalized_rate,
        commodity_commissions_toman=normalized_commodity_commissions,
        min_trade_quantity=min_qty,
        max_trade_quantity=max_qty,
        max_daily_trades=normalized_daily_trades,
        is_active=True,
        notes=cleaned_notes,
        custom_market_header_message=cleaned_custom_header,
        custom_entry_notice_message=cleaned_custom_notice,
    )
    db.add(customer)
    await db.flush()
    return customer


async def soft_delete_broker_customer(
    db: AsyncSession,
    *,
    storefront_id: int,
    owner_user_id: int,
    customer_id: int,
) -> BrokerCustomer:
    # Lock the storefront so deleting the last customer serializes cleanly with subdomain updates.
    sf_stmt = (
        select(BrokerStorefront)
        .where(
            BrokerStorefront.id == int(storefront_id),
            BrokerStorefront.owner_user_id == int(owner_user_id),
        )
        .with_for_update()
    )
    storefront = (await db.execute(sf_stmt)).scalar_one_or_none()
    if storefront is None:
        raise BrokerStorefrontError(
            code="storefront_not_found",
            detail="وب‌اپ اختصاصی یافت نشد.",
            status_code=404,
        )

    cust_stmt = (
        select(BrokerCustomer)
        .where(
            BrokerCustomer.id == int(customer_id),
            BrokerCustomer.storefront_id == storefront.id,
            BrokerCustomer.deleted_at.is_(None),
        )
        .with_for_update()
    )
    customer = (await db.execute(cust_stmt)).scalar_one_or_none()
    if customer is None:
        raise BrokerStorefrontError(
            code="broker_customer_not_found",
            detail="مشتری یافت نشد یا قبلاً حذف شده است.",
            status_code=404,
        )

    customer.deleted_at = utc_now()
    customer.is_active = False
    await db.flush()
    return customer
