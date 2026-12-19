"""Broker console operations for multi-tenant storefronts.

Reuses the Phase 1 validation primitives and structured error contract so the
HTTP layer can map every failure to an exact Persian detail plus X-Error-Code.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime, timezone
from decimal import Decimal

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import joinedload, selectinload

from core.market_intelligence.coin_inference import CANONICAL_COMMODITY_NAMES
from core.market_intelligence.storefront_estimator_feed import (
    STOREFRONT_ESTIMATOR_COMMODITY_CODES,
    STOREFRONT_EXCLUDED_COMMODITY_CODES,
)
from core.services.broker_storefront_media import StoredReceiptFile
from core.services.broker_storefront_service import (
    BrokerStorefrontError,
    _UNSET,
    _coerce_finite_decimal,
    _normalize_optional_text,
    _normalize_spread_type,
    normalize_commission_rate,
    normalize_commodity_commissions_toman,
    normalize_commission_toman_value,
    normalize_trade_quantity,
    validate_quantity_bounds,
)
from core.utils import utc_now
from models.broker_storefront import (
    BrokerChatMessage,
    BrokerChatSenderRole,
    BrokerCustomer,
    BrokerOrder,
    BrokerOrderStatus,
    BrokerStorefront,
    BrokerStorefrontCommodity,
    StorefrontPricingMode,
    StorefrontSpreadType,
)
from models.commodity import Commodity


_STOREFRONT_NOT_FOUND_DETAIL = "وب‌اپ اختصاصی یافت نشد."
_CUSTOMER_NOT_FOUND_DETAIL = "مشتری یافت نشد یا قبلاً حذف شده است."
_ORDER_NOT_FOUND_DETAIL = "سفارش یافت نشد."
_MAX_PERCENT_SPREAD = Decimal("25")
_PERCENT_SPREAD_ERROR = "اختلاف قیمت درصدی نمی‌تواند بیشتر از ۲۵ درصد باشد."
_SETTLEMENT_PRICE_KEYS = ("cash", "tomorrow", "day_after")
_SETTLEMENT_PRICE_LABELS = {
    "cash": "نقد",
    "tomorrow": "فردا",
    "day_after": "پس‌فردا",
}


def _error(code: str, detail: str, status_code: int = 400) -> BrokerStorefrontError:
    return BrokerStorefrontError(code=code, detail=detail, status_code=status_code)


def _require_no_control_chars(value: str | None, *, field_label: str, code: str) -> str | None:
    if value is None:
        return None
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in value):
        raise _error(code, f"مقدار «{field_label}» شامل کاراکتر غیرمجاز است.")
    return value


def _to_utc(value: datetime) -> datetime:
    """Normalize naive (assumed UTC) and aware datetimes for safe comparison."""

    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _require_bool(value: object, *, field_label: str, code: str) -> bool:
    if not isinstance(value, bool):
        raise _error(code, f"مقدار «{field_label}» نامعتبر است.")
    return value


def _normalize_display_order(value: object) -> int:
    if isinstance(value, bool):
        raise _error("invalid_display_order", "ترتیب نمایش کالا نامعتبر است.")
    try:
        normalized = int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError) as exc:
        raise _error("invalid_display_order", "ترتیب نمایش کالا نامعتبر است.") from exc
    if normalized < 0:
        raise _error("invalid_display_order", "ترتیب نمایش کالا نمی‌تواند منفی باشد.")
    return normalized


def _normalize_manual_price_toman(value: object, *, field_label: str) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool):
        raise _error("invalid_manual_price", f"قیمت دستی «{field_label}» نامعتبر است.")
    if isinstance(value, str) and not value.strip():
        return None
    try:
        dec = _coerce_finite_decimal(value, field_label=field_label)
    except BrokerStorefrontError as exc:
        raise _error("invalid_manual_price", exc.detail) from exc
    if dec != dec.to_integral_value() or dec <= Decimal("0"):
        raise _error(
            "invalid_manual_price",
            f"قیمت دستی «{field_label}» باید عدد صحیح و بزرگ‌تر از صفر باشد.",
        )
    return int(dec)


def _is_blank_price_input(value: object) -> bool:
    return value is None or (isinstance(value, str) and not value.strip())


def normalize_settlement_prices_toman(raw_value: object) -> dict[str, dict[str, int]]:
    """Normalize per-settlement manual base-price overrides for a commodity."""

    if raw_value is None:
        return {}
    if not isinstance(raw_value, Mapping):
        raise _error(
            "invalid_settlement_prices",
            "ساختار قیمت‌های تابلو نامعتبر است.",
        )

    normalized: dict[str, dict[str, int]] = {}
    for key, value in raw_value.items():
        if key not in _SETTLEMENT_PRICE_KEYS:
            raise _error(
                "invalid_settlement_prices",
                "نوع تسویه قیمت تابلو نامعتبر است.",
            )
        if value is None:
            continue
        if not isinstance(value, Mapping):
            raise _error(
                "invalid_settlement_prices",
                "ساختار قیمت تسویه نامعتبر است.",
            )
        raw_buy = value.get("buy_toman")
        raw_sell = value.get("sell_toman")
        if _is_blank_price_input(raw_buy) and _is_blank_price_input(raw_sell):
            continue
        label = _SETTLEMENT_PRICE_LABELS.get(str(key), str(key))
        buy_toman = _normalize_manual_price_toman(
            raw_buy,
            field_label=f"قیمت خرید تسویه {label}",
        )
        sell_toman = _normalize_manual_price_toman(
            raw_sell,
            field_label=f"قیمت فروش تسویه {label}",
        )
        if buy_toman is None or sell_toman is None:
            raise _error(
                "manual_prices_required",
                "برای ثبت قیمت دستی هر ردیف تسویه، هر دو قیمت خرید و فروش الزامی است.",
            )
        if buy_toman < sell_toman:
            raise _error(
                "manual_buy_below_sell",
                "قیمت خرید مشتری از شما نمی‌تواند از قیمت فروش مشتری کمتر باشد.",
            )
        normalized[str(key)] = {
            "buy_toman": int(buy_toman),
            "sell_toman": int(sell_toman),
        }
    return normalized


def _normalize_spread_decimal(
    value: object,
    *,
    field_label: str,
    spread_type: str,
) -> Decimal:
    try:
        dec = _coerce_finite_decimal(value, field_label=field_label)
    except BrokerStorefrontError as exc:
        raise _error("invalid_spread_value", exc.detail) from exc
    if dec < Decimal("0"):
        raise _error("negative_spread", "اختلاف قیمت نمی‌تواند منفی باشد.")
    if spread_type == StorefrontSpreadType.PERCENT.value and dec > _MAX_PERCENT_SPREAD:
        raise _error("spread_percent_out_of_range", _PERCENT_SPREAD_ERROR)
    return dec.quantize(Decimal("0.01"))


def _normalize_pricing_mode(value: object) -> str:
    raw = getattr(value, "value", value)
    normalized = str(raw).strip().lower() if isinstance(raw, str) else ""
    if normalized not in {mode.value for mode in StorefrontPricingMode}:
        raise _error("invalid_pricing_mode", "حالت قیمت‌گذاری کالا نامعتبر است.")
    return normalized


def _normalize_max_daily_trades(value: object) -> int | None:
    if value is None or (isinstance(value, str) and not value.strip()):
        return None
    if isinstance(value, bool):
        raise _error("invalid_max_daily_trades", "سقف تعداد معاملات روزانه نامعتبر است.")
    try:
        normalized = int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError) as exc:
        raise _error("invalid_max_daily_trades", "سقف تعداد معاملات روزانه نامعتبر است.") from exc
    if normalized < 0:
        raise _error("invalid_max_daily_trades", "سقف تعداد معاملات روزانه نمی‌تواند منفی باشد.")
    return normalized


def _normalize_optional_datetime(value: object, *, field_label: str) -> datetime | None:
    if value is None:
        return None
    if not isinstance(value, datetime):
        raise _error("invalid_datetime", f"مقدار «{field_label}» نامعتبر است.")
    return value


async def lock_owned_storefront(
    db: AsyncSession,
    *,
    storefront_id: int,
    owner_user_id: int,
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
        raise _error("storefront_not_found", _STOREFRONT_NOT_FOUND_DETAIL, 404)
    return storefront


_lock_owned_storefront = lock_owned_storefront


async def ensure_storefront_customer_exists(
    db: AsyncSession,
    *,
    storefront_id: int,
    customer_id: int,
    lock: bool = False,
) -> BrokerCustomer:
    stmt = select(BrokerCustomer).where(
        BrokerCustomer.id == int(customer_id),
        BrokerCustomer.storefront_id == int(storefront_id),
        BrokerCustomer.deleted_at.is_(None),
    )
    if lock:
        stmt = stmt.with_for_update()
    customer = (await db.execute(stmt)).scalar_one_or_none()
    if customer is None:
        raise _error("broker_customer_not_found", _CUSTOMER_NOT_FOUND_DETAIL, 404)
    return customer


async def _lock_storefront_customer(
    db: AsyncSession,
    *,
    storefront_id: int,
    customer_id: int,
) -> BrokerCustomer:
    return await ensure_storefront_customer_exists(
        db,
        storefront_id=storefront_id,
        customer_id=customer_id,
        lock=True,
    )


async def list_platform_commodities(db: AsyncSession) -> list[Commodity]:
    stmt = select(Commodity).order_by(Commodity.id.asc())
    return list((await db.execute(stmt)).scalars().all())


def _normalize_commodity_name(name: str | None) -> str:
    return " ".join(
        str(name or "")
        .replace("ي", "ی")
        .replace("ك", "ک")
        .replace("\u200c", " ")
        .split()
    )


def _estimator_commodity_names() -> set[str]:
    return {
        _normalize_commodity_name(CANONICAL_COMMODITY_NAMES[code])
        for code in STOREFRONT_ESTIMATOR_COMMODITY_CODES
        if code in CANONICAL_COMMODITY_NAMES
    }


def _excluded_commodity_names() -> set[str]:
    return {
        _normalize_commodity_name(CANONICAL_COMMODITY_NAMES[code])
        for code in STOREFRONT_EXCLUDED_COMMODITY_CODES
        if code in CANONICAL_COMMODITY_NAMES
    }


def is_auto_priced_storefront_commodity(name: str | None) -> bool:
    """Return True when the normalized commodity name is estimator-priced."""

    normalized = _normalize_commodity_name(name)
    if not normalized:
        return False
    return normalized in _estimator_commodity_names()


async def list_storefront_catalog_commodities(db: AsyncSession) -> list[Commodity]:
    """Return estimator commodities first, then other non-excluded commodities."""

    commodities = await list_platform_commodities(db)
    by_name: dict[str, Commodity] = {}
    for commodity in commodities:
        normalized = _normalize_commodity_name(getattr(commodity, "name", None))
        if normalized and normalized not in by_name:
            by_name[normalized] = commodity

    ordered: list[Commodity] = []
    included_ids: set[int] = set()
    included_names: set[str] = set()
    for code in STOREFRONT_ESTIMATOR_COMMODITY_CODES:
        canonical_name = CANONICAL_COMMODITY_NAMES.get(code)
        if canonical_name is None:
            continue
        normalized_name = _normalize_commodity_name(canonical_name)
        commodity = by_name.get(normalized_name)
        if commodity is None:
            continue
        commodity_id = int(commodity.id)
        if commodity_id in included_ids or normalized_name in included_names:
            continue
        ordered.append(commodity)
        included_ids.add(commodity_id)
        included_names.add(normalized_name)

    excluded_names = _excluded_commodity_names()
    for commodity in sorted(commodities, key=lambda item: int(item.id)):
        normalized = _normalize_commodity_name(getattr(commodity, "name", None))
        if not normalized:
            continue
        if normalized in excluded_names or normalized in included_names:
            continue
        commodity_id = int(commodity.id)
        if commodity_id in included_ids:
            continue
        ordered.append(commodity)
        included_ids.add(commodity_id)
        included_names.add(normalized)
    return ordered


async def ensure_default_storefront_commodities(
    db: AsyncSession,
    *,
    storefront_id: int,
) -> list[BrokerStorefrontCommodity]:
    """Seed missing estimator commodities without touching existing rows."""

    catalog = await list_storefront_catalog_commodities(db)
    existing = await list_storefront_commodities(
        db, storefront_id=int(storefront_id)
    )
    existing_ids = {int(row.commodity_id) for row in existing}
    added_rows: list[BrokerStorefrontCommodity] = []
    for idx, commodity in enumerate(catalog):
        commodity_id = int(commodity.id)
        if commodity_id in existing_ids:
            continue
        row = BrokerStorefrontCommodity(
            storefront_id=int(storefront_id),
            commodity_id=commodity_id,
            display_name=None,
            display_order=idx,
            is_enabled=True,
            pricing_mode=StorefrontPricingMode.AUTO_MARKET,
            spread_type=StorefrontSpreadType.FIXED_TOMAN,
            buy_spread_value=Decimal("0.00"),
            sell_spread_value=Decimal("0.00"),
        )
        row.commodity = commodity
        db.add(row)
        added_rows.append(row)
        existing_ids.add(commodity_id)
    if added_rows:
        await db.flush()
    return sorted(
        [*existing, *added_rows],
        key=lambda r: (
            int(getattr(r, "display_order", 0) or 0),
            int(getattr(r, "id", 0) or 0),
        ),
    )


async def list_storefront_commodities(
    db: AsyncSession,
    *,
    storefront_id: int,
) -> list[BrokerStorefrontCommodity]:
    stmt = (
        select(BrokerStorefrontCommodity)
        .options(joinedload(BrokerStorefrontCommodity.commodity))
        .where(BrokerStorefrontCommodity.storefront_id == int(storefront_id))
        .order_by(
            BrokerStorefrontCommodity.display_order.asc(),
            BrokerStorefrontCommodity.id.asc(),
        )
    )
    return list((await db.execute(stmt)).scalars().unique().all())


async def upsert_storefront_commodity(
    db: AsyncSession,
    *,
    storefront_id: int,
    owner_user_id: int,
    commodity_id: int,
    display_name: object = None,
    display_order: object = 0,
    is_enabled: object = True,
    pricing_mode: StorefrontPricingMode | str = StorefrontPricingMode.AUTO_MARKET,
    spread_type: StorefrontSpreadType | str = StorefrontSpreadType.FIXED_TOMAN,
    buy_spread_value: object = Decimal("0"),
    sell_spread_value: object = Decimal("0"),
    manual_buy_price_toman: object = None,
    manual_sell_price_toman: object = None,
    min_quantity: object = None,
    max_quantity: object = None,
    default_commission_toman: object = _UNSET,
    settlement_prices_toman: object = _UNSET,
) -> BrokerStorefrontCommodity:
    """Create or update one storefront commodity configuration atomically."""

    storefront = await _lock_owned_storefront(
        db, storefront_id=storefront_id, owner_user_id=owner_user_id
    )

    if isinstance(commodity_id, bool) or not isinstance(commodity_id, int) or commodity_id <= 0:
        raise _error("invalid_commodity_id", "شناسه کالا نامعتبر است.")
    commodity = await db.get(Commodity, int(commodity_id))
    if commodity is None:
        raise _error("commodity_not_found", "کالای انتخاب‌شده یافت نشد.", 404)
    excluded_names = {
        _normalize_commodity_name(CANONICAL_COMMODITY_NAMES[code])
        for code in STOREFRONT_EXCLUDED_COMMODITY_CODES
        if code in CANONICAL_COMMODITY_NAMES
    }
    if _normalize_commodity_name(getattr(commodity, "name", None)) in excluded_names:
        raise _error(
            "unsupported_storefront_commodity",
            "این کالا در لیست کالاهای مجاز وب‌اپ اختصاصی نیست.",
            400,
        )

    cleaned_display_name = _require_no_control_chars(
        _normalize_optional_text(
            display_name,
            field_label="نام نمایشی کالا",
            max_length=120,
        ),
        field_label="نام نمایشی کالا",
        code="unsafe_text_field",
    )
    normalized_display_order = _normalize_display_order(display_order)
    normalized_is_enabled = _require_bool(
        is_enabled,
        field_label="وضعیت فعال بودن کالا",
        code="invalid_enabled_flag",
    )
    normalized_pricing_mode = _normalize_pricing_mode(pricing_mode)
    normalized_spread_type = _normalize_spread_type(spread_type)

    normalized_buy_spread = _normalize_spread_decimal(
        buy_spread_value,
        field_label="اختلاف قیمت خرید",
        spread_type=normalized_spread_type,
    )
    normalized_sell_spread = _normalize_spread_decimal(
        sell_spread_value,
        field_label="اختلاف قیمت فروش",
        spread_type=normalized_spread_type,
    )

    normalized_manual_buy = _normalize_manual_price_toman(
        manual_buy_price_toman,
        field_label="قیمت دستی خرید",
    )
    normalized_manual_sell = _normalize_manual_price_toman(
        manual_sell_price_toman,
        field_label="قیمت دستی فروش",
    )

    normalized_settlement_prices: dict[str, dict[str, int]] | None = None
    if settlement_prices_toman is not _UNSET:
        normalized_settlement_prices = normalize_settlement_prices_toman(
            settlement_prices_toman
        )

    if normalized_pricing_mode == StorefrontPricingMode.MANUAL.value and normalized_is_enabled:
        has_manual_pair = (
            normalized_manual_buy is not None and normalized_manual_sell is not None
        )
        if has_manual_pair and normalized_manual_buy < normalized_manual_sell:
            raise _error(
                "manual_buy_below_sell",
                "قیمت دستی خرید نمی‌تواند از قیمت دستی فروش کمتر باشد.",
            )
        if not has_manual_pair and not normalized_settlement_prices:
            raise _error(
                "manual_prices_required",
                "در حالت قیمت دستی، وارد کردن قیمت خرید و فروش الزامی است.",
            )

    normalized_min_quantity = normalize_trade_quantity(
        min_quantity,
        field_name="حداقل مقدار سفارش",
        allow_none=True,
    )
    normalized_max_quantity = normalize_trade_quantity(
        max_quantity,
        field_name="حداکثر مقدار سفارش",
        allow_none=True,
    )
    validate_quantity_bounds(normalized_min_quantity, normalized_max_quantity)

    if default_commission_toman is not _UNSET:
        normalized_default_commission = normalize_commission_toman_value(
            default_commission_toman,
            field_label="کمیسیون پیش‌فرض کالا",
            allow_none=True,
        )
        updated_default_map = dict(
            getattr(storefront, "default_commissions_toman", None) or {}
        )
        commodity_key = str(int(commodity_id))
        if normalized_default_commission is None:
            updated_default_map.pop(commodity_key, None)
        else:
            updated_default_map[commodity_key] = int(normalized_default_commission)
        storefront.default_commissions_toman = updated_default_map
        storefront.version_id = (
            max(int(getattr(storefront, "version_id", 1) or 1), 1) + 1
        )

    stmt = select(BrokerStorefrontCommodity).where(
        BrokerStorefrontCommodity.storefront_id == int(storefront_id),
        BrokerStorefrontCommodity.commodity_id == int(commodity_id),
    )
    row = (await db.execute(stmt)).scalar_one_or_none()
    if row is None:
        row = BrokerStorefrontCommodity(
            storefront_id=int(storefront_id),
            commodity_id=int(commodity_id),
            settlement_prices_toman={},
        )
        db.add(row)

    row.display_name = cleaned_display_name
    row.display_order = normalized_display_order
    row.is_enabled = normalized_is_enabled
    row.pricing_mode = StorefrontPricingMode(normalized_pricing_mode)
    row.spread_type = StorefrontSpreadType(normalized_spread_type)
    row.buy_spread_value = normalized_buy_spread
    row.sell_spread_value = normalized_sell_spread
    row.manual_buy_price_toman = normalized_manual_buy
    row.manual_sell_price_toman = normalized_manual_sell
    if normalized_settlement_prices is not None:
        row.settlement_prices_toman = normalized_settlement_prices
    row.min_quantity = normalized_min_quantity
    row.max_quantity = normalized_max_quantity
    row.commodity = commodity

    await db.flush()
    return row


async def delete_storefront_commodity(
    db: AsyncSession,
    *,
    storefront_id: int,
    owner_user_id: int,
    commodity_id: int,
) -> None:
    await _lock_owned_storefront(db, storefront_id=storefront_id, owner_user_id=owner_user_id)
    stmt = select(BrokerStorefrontCommodity).where(
        BrokerStorefrontCommodity.storefront_id == int(storefront_id),
        BrokerStorefrontCommodity.commodity_id == int(commodity_id),
    )
    row = (await db.execute(stmt)).scalar_one_or_none()
    if row is None:
        raise _error("broker_storefront_commodity_not_found", "تنظیمات این کالا یافت نشد.", 404)
    await db.delete(row)
    await db.flush()


async def list_broker_customers(
    db: AsyncSession,
    *,
    storefront_id: int,
    search: str | None = None,
    include_inactive: bool = True,
) -> list[BrokerCustomer]:
    stmt = select(BrokerCustomer).where(
        BrokerCustomer.storefront_id == int(storefront_id),
        BrokerCustomer.deleted_at.is_(None),
    )
    if not include_inactive:
        stmt = stmt.where(BrokerCustomer.is_active.is_(True))
    cleaned_search = search.strip() if isinstance(search, str) else ""
    if cleaned_search:
        pattern = f"%{cleaned_search}%"
        stmt = stmt.where(
            or_(
                BrokerCustomer.full_name.ilike(pattern),
                BrokerCustomer.normalized_mobile_number.ilike(pattern),
            )
        )
    stmt = stmt.order_by(BrokerCustomer.created_at.desc(), BrokerCustomer.id.desc())
    return list((await db.execute(stmt)).scalars().all())


async def update_broker_customer(
    db: AsyncSession,
    *,
    storefront_id: int,
    owner_user_id: int,
    customer_id: int,
    full_name: object = _UNSET,
    commission_rate: object = _UNSET,
    commodity_commissions_toman: object = _UNSET,
    min_trade_quantity: object = _UNSET,
    max_trade_quantity: object = _UNSET,
    max_daily_trades: object = _UNSET,
    is_active: object = _UNSET,
    trading_restricted_until: object = _UNSET,
    notes: object = _UNSET,
    custom_market_header_message: object = _UNSET,
    custom_entry_notice_message: object = _UNSET,
) -> BrokerCustomer:
    await _lock_owned_storefront(db, storefront_id=storefront_id, owner_user_id=owner_user_id)
    customer = await _lock_storefront_customer(
        db,
        storefront_id=storefront_id,
        customer_id=customer_id,
    )

    if full_name is not _UNSET:
        cleaned_name = _normalize_optional_text(
            full_name,
            field_label="نام مشتری",
            max_length=120,
        )
        if not cleaned_name or len(cleaned_name) < 2:
            raise _error("invalid_customer_name", "نام مشتری باید حداقل ۲ کاراکتر باشد.")
        customer.full_name = cleaned_name

    if commission_rate is not _UNSET:
        customer.commission_rate = normalize_commission_rate(commission_rate, allow_none=True)

    if commodity_commissions_toman is not _UNSET:
        customer.commodity_commissions_toman = normalize_commodity_commissions_toman(
            commodity_commissions_toman
        )

    new_min = (
        normalize_trade_quantity(min_trade_quantity, field_name="حداقل مقدار معامله", allow_none=True)
        if min_trade_quantity is not _UNSET
        else customer.min_trade_quantity
    )
    new_max = (
        normalize_trade_quantity(max_trade_quantity, field_name="حداکثر مقدار معامله", allow_none=True)
        if max_trade_quantity is not _UNSET
        else customer.max_trade_quantity
    )
    validate_quantity_bounds(new_min, new_max)
    if min_trade_quantity is not _UNSET:
        customer.min_trade_quantity = new_min
    if max_trade_quantity is not _UNSET:
        customer.max_trade_quantity = new_max

    if max_daily_trades is not _UNSET:
        customer.max_daily_trades = _normalize_max_daily_trades(max_daily_trades)

    if is_active is not _UNSET:
        customer.is_active = _require_bool(
            is_active,
            field_label="وضعیت فعال بودن مشتری",
            code="invalid_active_flag",
        )

    if trading_restricted_until is not _UNSET:
        customer.trading_restricted_until = _normalize_optional_datetime(
            trading_restricted_until,
            field_label="زمان محدودیت معامله",
        )

    if notes is not _UNSET:
        customer.notes = _normalize_optional_text(notes, field_label="یادداشت", max_length=300)

    if custom_market_header_message is not _UNSET:
        customer.custom_market_header_message = _normalize_optional_text(
            custom_market_header_message,
            field_label="پیام سربرگ بازار مشتری",
            max_length=500,
        )
    if custom_entry_notice_message is not _UNSET:
        customer.custom_entry_notice_message = _normalize_optional_text(
            custom_entry_notice_message,
            field_label="پیام اطلاع‌رسانی ورود مشتری",
            max_length=1000,
        )

    await db.flush()
    return customer


async def list_broker_orders(
    db: AsyncSession,
    *,
    storefront_id: int,
    status: BrokerOrderStatus | str | None = None,
    customer_id: int | None = None,
    limit: int = 50,
    offset: int = 0,
) -> list[BrokerOrder]:
    normalized_limit = max(1, min(int(limit), 200)) if not isinstance(limit, bool) else 50
    normalized_offset = max(0, int(offset)) if not isinstance(offset, bool) else 0

    stmt = (
        select(BrokerOrder)
        .options(joinedload(BrokerOrder.broker_customer))
        .where(BrokerOrder.storefront_id == int(storefront_id))
    )
    if status is not None:
        raw_status = str(getattr(status, "value", status)).strip().lower()
        if raw_status not in {item.value for item in BrokerOrderStatus}:
            raise _error("invalid_order_status", "وضعیت سفارش نامعتبر است.")
        stmt = stmt.where(BrokerOrder.status == BrokerOrderStatus(raw_status))
    if customer_id is not None:
        stmt = stmt.where(BrokerOrder.broker_customer_id == int(customer_id))
    stmt = (
        stmt.order_by(BrokerOrder.created_at.desc(), BrokerOrder.id.desc())
        .limit(normalized_limit)
        .offset(normalized_offset)
    )
    return list((await db.execute(stmt)).scalars().unique().all())


def _bump_order_version(order: BrokerOrder) -> None:
    try:
        current = int(getattr(order, "version_id", 1) or 1)
    except (TypeError, ValueError):
        current = 1
    order.version_id = max(current, 1) + 1


async def decide_broker_order(
    db: AsyncSession,
    *,
    storefront_id: int,
    owner_user_id: int,
    order_id: int,
    approve: bool,
    rejection_reason: str | None = None,
    now: datetime | None = None,
) -> BrokerOrder:
    """Approve/reject a pending order with an expiry-safe atomic transition."""

    await _lock_owned_storefront(db, storefront_id=storefront_id, owner_user_id=owner_user_id)

    stmt = (
        select(BrokerOrder)
        .options(selectinload(BrokerOrder.broker_customer))
        .where(
            BrokerOrder.id == int(order_id),
            BrokerOrder.storefront_id == int(storefront_id),
        )
        .with_for_update()
    )
    order = (await db.execute(stmt)).scalar_one_or_none()
    if order is None:
        raise _error("broker_order_not_found", _ORDER_NOT_FOUND_DETAIL, 404)

    if order.status != BrokerOrderStatus.PENDING:
        raise _error(
            "order_already_decided",
            "وضعیت این سفارش قبلاً مشخص شده است.",
            409,
        )

    current_time = now or utc_now()
    if order.expires_at is not None and _to_utc(order.expires_at) <= _to_utc(current_time):
        order.status = BrokerOrderStatus.EXPIRED
        order.decided_at = current_time
        _bump_order_version(order)
        await db.flush()
        raise _error(
            "order_expired",
            "مهلت تأیید این سفارش به پایان رسیده است.",
            409,
        )

    if approve:
        order.status = BrokerOrderStatus.APPROVED
        order.rejection_reason = None
    else:
        cleaned_reason = _require_no_control_chars(
            _normalize_optional_text(
                rejection_reason,
                field_label="دلیل رد سفارش",
                max_length=300,
            ),
            field_label="دلیل رد سفارش",
            code="unsafe_text_field",
        )
        order.status = BrokerOrderStatus.REJECTED
        order.rejection_reason = cleaned_reason

    order.decided_at = current_time
    order.decided_by_user_id = int(owner_user_id)
    _bump_order_version(order)
    await db.flush()
    return order


async def expire_due_broker_orders(
    db: AsyncSession,
    *,
    now: datetime | None = None,
    batch_limit: int = 100,
) -> list[BrokerOrder]:
    current_time = now or utc_now()
    normalized_limit = max(1, int(batch_limit)) if not isinstance(batch_limit, bool) else 100

    stmt = (
        select(BrokerOrder)
        .options(joinedload(BrokerOrder.storefront))
        .where(
            BrokerOrder.status == BrokerOrderStatus.PENDING,
            BrokerOrder.expires_at.is_not(None),
            BrokerOrder.expires_at <= current_time,
        )
        .order_by(BrokerOrder.expires_at.asc(), BrokerOrder.id.asc())
        .limit(normalized_limit)
        .with_for_update(skip_locked=True, of=BrokerOrder)
    )
    orders = list((await db.execute(stmt)).scalars().unique().all())
    for order in orders:
        order.status = BrokerOrderStatus.EXPIRED
        order.decided_at = current_time
        _bump_order_version(order)
    if orders:
        await db.flush()
    return orders


async def _latest_chat_messages_by_customer(
    db: AsyncSession,
    *,
    storefront_id: int,
) -> dict[int, BrokerChatMessage]:
    last_id_stmt = (
        select(
            BrokerChatMessage.broker_customer_id,
            func.max(BrokerChatMessage.id).label("last_message_id"),
        )
        .where(BrokerChatMessage.storefront_id == int(storefront_id))
        .group_by(BrokerChatMessage.broker_customer_id)
    )
    last_ids = [
        int(last_message_id)
        for _customer_id, last_message_id in (await db.execute(last_id_stmt)).all()
        if last_message_id is not None
    ]
    if not last_ids:
        return {}
    message_stmt = select(BrokerChatMessage).where(BrokerChatMessage.id.in_(last_ids))
    messages = list((await db.execute(message_stmt)).scalars().all())
    return {int(message.broker_customer_id): message for message in messages}


async def list_broker_chat_threads(
    db: AsyncSession,
    *,
    storefront_id: int,
) -> list[dict]:
    customer_stmt = select(BrokerCustomer).where(
        BrokerCustomer.storefront_id == int(storefront_id),
        BrokerCustomer.deleted_at.is_(None),
    )
    customers = list((await db.execute(customer_stmt)).scalars().all())

    latest_by_customer = await _latest_chat_messages_by_customer(db, storefront_id=storefront_id)

    unread_stmt = (
        select(BrokerChatMessage.broker_customer_id, func.count(BrokerChatMessage.id))
        .where(
            BrokerChatMessage.storefront_id == int(storefront_id),
            BrokerChatMessage.sender_role == BrokerChatSenderRole.CUSTOMER,
            BrokerChatMessage.is_read_by_broker.is_(False),
        )
        .group_by(BrokerChatMessage.broker_customer_id)
    )
    unread_by_customer = {
        int(customer_id): int(count or 0)
        for customer_id, count in (await db.execute(unread_stmt)).all()
        if customer_id is not None
    }

    receipt_stmt = (
        select(BrokerChatMessage.broker_customer_id)
        .where(
            BrokerChatMessage.storefront_id == int(storefront_id),
            BrokerChatMessage.receipt_file_id.is_not(None),
        )
        .group_by(BrokerChatMessage.broker_customer_id)
    )
    customers_with_receipts = {
        int(customer_id)
        for (customer_id,) in (await db.execute(receipt_stmt)).all()
        if customer_id is not None
    }

    threads: list[dict] = []
    for customer in customers:
        customer_id = int(customer.id)
        latest = latest_by_customer.get(customer_id)
        threads.append(
            {
                "customer_id": customer_id,
                "customer_name": customer.full_name,
                "mobile_number": customer.normalized_mobile_number or customer.mobile_number,
                "last_message_text": getattr(latest, "text", None),
                "has_receipt": customer_id in customers_with_receipts,
                "last_message_at": getattr(latest, "created_at", None),
                "unread_count": unread_by_customer.get(customer_id, 0),
            }
        )

    def _thread_sort_key(thread: dict):
        last_message_at = thread["last_message_at"]
        if isinstance(last_message_at, datetime):
            normalized_last_message_at = _to_utc(last_message_at)
        else:
            normalized_last_message_at = datetime.min.replace(tzinfo=timezone.utc)
        return (
            isinstance(last_message_at, datetime),
            normalized_last_message_at,
            int(thread["customer_id"]),
        )

    threads.sort(key=_thread_sort_key, reverse=True)
    return threads


async def list_broker_chat_messages(
    db: AsyncSession,
    *,
    storefront_id: int,
    customer_id: int,
    before_id: int | None = None,
    limit: int = 50,
    mark_read_by_broker: bool = True,
) -> list[BrokerChatMessage]:
    await ensure_storefront_customer_exists(
        db,
        storefront_id=storefront_id,
        customer_id=customer_id,
        lock=mark_read_by_broker,
    )

    normalized_limit = max(1, min(int(limit), 100)) if not isinstance(limit, bool) else 50
    stmt = select(BrokerChatMessage).where(
        BrokerChatMessage.storefront_id == int(storefront_id),
        BrokerChatMessage.broker_customer_id == int(customer_id),
    )
    if before_id is not None:
        stmt = stmt.where(BrokerChatMessage.id < int(before_id))
    stmt = stmt.order_by(BrokerChatMessage.id.desc()).limit(normalized_limit)
    messages = list((await db.execute(stmt)).scalars().all())

    if mark_read_by_broker:
        changed = False
        for message in messages:
            if (
                message.sender_role == BrokerChatSenderRole.CUSTOMER
                and not bool(message.is_read_by_broker)
            ):
                message.is_read_by_broker = True
                changed = True
        if changed:
            await db.flush()

    messages.sort(key=lambda message: int(message.id or 0))
    return messages


async def send_broker_chat_reply(
    db: AsyncSession,
    *,
    storefront_id: int,
    owner_user_id: int,
    customer_id: int,
    text: str | None = None,
    receipt_file: StoredReceiptFile | None = None,
    related_order_id: int | None = None,
) -> BrokerChatMessage:
    await _lock_owned_storefront(db, storefront_id=storefront_id, owner_user_id=owner_user_id)
    await ensure_storefront_customer_exists(
        db,
        storefront_id=storefront_id,
        customer_id=customer_id,
        lock=True,
    )

    normalized_order_id: int | None = None
    if related_order_id is not None:
        if isinstance(related_order_id, bool) or not isinstance(related_order_id, int):
            raise _error("invalid_related_order", "سفارش مرتبط نامعتبر است.")
        order_stmt = select(BrokerOrder.id).where(
            BrokerOrder.id == int(related_order_id),
            BrokerOrder.storefront_id == int(storefront_id),
            BrokerOrder.broker_customer_id == int(customer_id),
        )
        if (await db.execute(order_stmt)).scalar_one_or_none() is None:
            raise _error("related_order_not_found", "سفارش مرتبط یافت نشد.", 404)
        normalized_order_id = int(related_order_id)

    cleaned_text: str | None = None
    if text is not None:
        if not isinstance(text, str):
            raise _error("invalid_chat_text", "متن پیام نامعتبر است.")
        if "<" in text or ">" in text or "\x00" in text:
            raise _error("unsafe_chat_text", "متن پیام شامل کاراکتر غیرمجاز است.")
        stripped = text.strip()
        if len(stripped) > 1000:
            raise _error("chat_text_too_long", "حداکثر طول پیام ۱۰۰۰ کاراکتر است.")
        cleaned_text = stripped or None

    if cleaned_text is None and receipt_file is None:
        raise _error("empty_chat_message", "متن پیام یا فایل رسید الزامی است.")

    message = BrokerChatMessage(
        storefront_id=int(storefront_id),
        broker_customer_id=int(customer_id),
        sender_role=BrokerChatSenderRole.BROKER,
        sender_user_id=int(owner_user_id),
        related_order_id=normalized_order_id,
        text=cleaned_text,
        receipt_file_id=getattr(receipt_file, "file_id", None),
        receipt_file_path=getattr(receipt_file, "file_path", None),
        receipt_mime_type=getattr(receipt_file, "mime_type", None),
        receipt_size_bytes=getattr(receipt_file, "size_bytes", None),
        is_read_by_broker=True,
        is_read_by_customer=False,
    )
    db.add(message)
    await db.flush()
    return message


async def get_storefront_receipt_message(
    db: AsyncSession,
    *,
    storefront_id: int,
    receipt_file_id: str,
) -> BrokerChatMessage:
    if not isinstance(receipt_file_id, str) or not receipt_file_id.strip():
        raise _error("storefront_receipt_not_found", "رسید یافت نشد.", 404)
    stmt = select(BrokerChatMessage).where(
        BrokerChatMessage.storefront_id == int(storefront_id),
        BrokerChatMessage.receipt_file_id == receipt_file_id.strip(),
    )
    message = (await db.execute(stmt)).scalar_one_or_none()
    if message is None:
        # Strict storefront scoping prevents cross-tenant receipt IDOR.
        raise _error("storefront_receipt_not_found", "رسید یافت نشد.", 404)
    return message
