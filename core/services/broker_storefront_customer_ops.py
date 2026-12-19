"""Customer-facing storefront operations: live pricing board, orders and chat.

The live pricing board is fail-closed: a customer never sees a price that cannot
be proven from fresh market offers or a fresh estimator snapshot, and an
inverted (buy < sell) quote disables trading for that commodity instead of
silently producing a loss-making price.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
import math

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import joinedload

from core.config import settings
from core.enums import SettlementType
from core.market_intelligence.coin_inference import CANONICAL_COMMODITY_NAMES
from core.market_intelligence.product_snapshot_reader import (
    product_snapshot_reader_from_settings,
)
from core.market_intelligence.storefront_estimator_feed import (
    STOREFRONT_ESTIMATOR_COMMODITY_CODES,
    STOREFRONT_SIGNAL_MAX_AGE_SECONDS,
)
from core.market_intelligence.v33_brain.clock_calendar import TEHRAN_TZ
from core.services.broker_storefront_ops import (
    is_auto_priced_storefront_commodity,
)
from core.services.broker_storefront_pricing import (
    compute_market_maker_base_quote,
    get_cached_storefront_estimator_quotes,
)
from core.services.broker_storefront_schedule import (
    build_settlement_calendar,
    evaluate_storefront_trading_status,
    is_cash_settlement_visible,
    normalize_settlement_type,
    resolve_customer_messages,
)
from core.services.broker_storefront_service import (
    BrokerStorefrontError,
    _normalize_order_side,
    calculate_order_total_toman,
    calculate_storefront_quote_price_toman,
    generate_broker_order_public_id,
    normalize_trade_quantity,
)
from core.utils import utc_now
from models.broker_storefront import (
    BrokerChatMessage,
    BrokerChatSenderRole,
    BrokerCustomer,
    BrokerOrder,
    BrokerOrderSide,
    BrokerOrderStatus,
    BrokerStorefront,
    BrokerStorefrontCommodity,
    StorefrontOrderApprovalMode,
    StorefrontPricingMode,
)
from models.offer import Offer, OfferStatus, OfferType


PROJECT_PRICE_UNIT_TOMAN = 1000
STOREFRONT_MAX_CUSTOMER_NOTE_LENGTH = 300
STOREFRONT_MAX_CHAT_TEXT_LENGTH = 1000
STOREFRONT_MAX_IDEMPOTENCY_KEY_LENGTH = 128
_ESTIMATOR_MAX_TOTAL_UNDERLYING_AGE_SECONDS = 120
_TEHRAN_FALLBACK_OFFSET = timedelta(hours=3, minutes=30)


def _error(code: str, detail: str, status_code: int = 400) -> BrokerStorefrontError:
    return BrokerStorefrontError(code=code, detail=detail, status_code=status_code)


def _to_utc(value: datetime | None) -> datetime:
    if value is None:
        return utc_now()
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _as_decimal(value: object) -> Decimal | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        dec = Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError):
        return None
    if not dec.is_finite():
        return None
    return dec


def _has_control_chars(value: str) -> bool:
    return any(ord(ch) < 32 or ord(ch) == 127 for ch in value)


def _has_unsafe_multiline_control_chars(value: str) -> bool:
    return any(
        (ord(ch) < 32 and ch not in {"\n", "\r", "\t"}) or ord(ch) == 127
        for ch in value
    )


def _normalize_commodity_name(value: object) -> str:
    return " ".join(
        str(value or "").replace("ي", "ی").replace("ك", "ک").strip().split()
    )


def _tehran_timezone():
    try:
        from zoneinfo import ZoneInfo

        return ZoneInfo("Asia/Tehran")
    except Exception:
        return timezone(_TEHRAN_FALLBACK_OFFSET)


def _tehran_day_window_utc(current_time: datetime) -> tuple[datetime, datetime]:
    local_now = current_time.astimezone(_tehran_timezone())
    local_start = local_now.replace(hour=0, minute=0, second=0, microsecond=0)
    start_utc = local_start.astimezone(timezone.utc)
    end_utc = (local_start + timedelta(days=1)).astimezone(timezone.utc)
    return start_utc, end_utc


class ChatMessageList(list):
    """List of chat messages that also reports whether reads were marked."""

    __slots__ = ("marked_read",)


# ------------------------------------------------------ live reference prices


def _estimator_max_age_seconds() -> int:
    try:
        return max(
            1,
            int(
                getattr(
                    settings,
                    "product_estimator_snapshot_max_age_seconds",
                    120,
                )
            ),
        )
    except (TypeError, ValueError):
        return 120


def _snapshot_rate_items(snapshot: object) -> list[dict]:
    if not isinstance(snapshot, dict):
        return []
    rates = snapshot.get("rates")
    if not isinstance(rates, dict):
        return []
    items = rates.get("items")
    if not isinstance(items, list):
        return []
    return [item for item in items if isinstance(item, dict)]


def _parse_snapshot_time(snapshot: dict) -> datetime | None:
    raw = snapshot.get("generated_at_utc")
    if not isinstance(raw, str) or not raw.strip():
        return None
    try:
        parsed = datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _fresh_estimator_prices(
    snapshot: dict,
    *,
    commodity_code: str,
    current_time: datetime,
    max_age_seconds: int,
) -> tuple[int, int] | None:
    """Return (buy_base_toman, sell_base_toman) from a fresh CASH estimate."""

    normalized_code = str(commodity_code or "").strip().upper()
    if normalized_code not in STOREFRONT_ESTIMATOR_COMMODITY_CODES:
        return None
    generated_at = _parse_snapshot_time(snapshot)
    if generated_at is None:
        return None
    snapshot_age = (current_time - generated_at).total_seconds()
    if snapshot_age < 0 or snapshot_age > max_age_seconds:
        return None

    for item in _snapshot_rate_items(snapshot):
        if str(item.get("status")) != "ESTIMATED":
            continue
        if str(item.get("commodity_code")) != normalized_code:
            continue
        if str(item.get("settlement_term") or "").upper() != "CASH":
            continue

        underlying_age_raw = item.get("underlying_age_seconds")
        if isinstance(underlying_age_raw, bool) or not isinstance(
            underlying_age_raw, (int, float)
        ):
            return None
        underlying_age = float(underlying_age_raw)
        if not math.isfinite(underlying_age) or underlying_age < 0:
            return None
        if (
            underlying_age + max(0.0, snapshot_age)
            > _ESTIMATOR_MAX_TOTAL_UNDERLYING_AGE_SECONDS
        ):
            return None

        anchor_age_raw = item.get("anchor_age_seconds")
        if anchor_age_raw is None:
            return None
        if isinstance(anchor_age_raw, bool) or not isinstance(
            anchor_age_raw, (int, float)
        ):
            return None
        anchor_age = float(anchor_age_raw)
        if (
            not math.isfinite(anchor_age)
            or anchor_age < 0
            or anchor_age > STOREFRONT_SIGNAL_MAX_AGE_SECONDS
        ):
            return None
        if (
            (current_time - timedelta(seconds=anchor_age))
            .astimezone(TEHRAN_TZ)
            .date()
            != current_time.astimezone(TEHRAN_TZ).date()
        ):
            return None

        lower = item.get("lower_project_price")
        upper = item.get("upper_project_price")
        if (
            isinstance(lower, bool)
            or isinstance(upper, bool)
            or not isinstance(lower, int)
            or not isinstance(upper, int)
            or lower <= 0
            or upper <= 0
            or upper < lower
        ):
            return None
        return upper * PROJECT_PRICE_UNIT_TOMAN, lower * PROJECT_PRICE_UNIT_TOMAN
    return None


def _load_estimator_snapshot(current_time: datetime) -> dict | None:
    """Fail closed: any reader error simply disables the fallback."""

    try:
        reader = product_snapshot_reader_from_settings(
            settings,
            maximum_age_seconds=_estimator_max_age_seconds(),
        )
        return dict(reader.load(now_utc=current_time).snapshot)
    except Exception:
        return None


async def load_live_market_reference_prices(
    db: AsyncSession,
    commodities: list[tuple[int, str]],
    now: datetime | None = None,
) -> dict[int, dict]:
    """Resolve authoritative buy/sell reference prices per commodity (Toman)."""

    current_time = _to_utc(now)

    commodity_pairs: list[tuple[int, str]] = []
    seen: set[int] = set()
    for item in commodities or []:
        try:
            commodity_id = int(item[0])
        except (TypeError, ValueError, IndexError):
            continue
        if commodity_id in seen:
            continue
        seen.add(commodity_id)
        commodity_pairs.append(
            (commodity_id, str(item[1] if len(item) > 1 else ""))
        )

    prices: dict[int, dict] = {
        commodity_id: {
            "buy_base_toman": None,
            "sell_base_toman": None,
            "source": "unavailable",
        }
        for commodity_id, _name in commodity_pairs
    }
    if not commodity_pairs:
        return prices

    commodity_ids = [commodity_id for commodity_id, _name in commodity_pairs]
    stmt = select(Offer.commodity_id, Offer.offer_type, Offer.price).where(
        Offer.status == OfferStatus.ACTIVE,
        Offer.settlement_type == SettlementType.CASH,
        Offer.expired_at.is_(None),
        Offer.exclude_from_competitive_price.is_(False),
        Offer.commodity_id.in_(commodity_ids),
    )
    rows = (await db.execute(stmt)).all()

    best_sell_offer: dict[int, int] = {}
    best_buy_offer: dict[int, int] = {}
    for row in rows:
        try:
            commodity_id, offer_type, price = row
            commodity_id = int(commodity_id)
            price_value = int(price)
        except (TypeError, ValueError):
            continue
        if price_value <= 0:
            continue
        normalized_type = str(getattr(offer_type, "value", offer_type)).lower()
        if normalized_type == OfferType.SELL.value:
            existing = best_sell_offer.get(commodity_id)
            if existing is None or price_value < existing:
                best_sell_offer[commodity_id] = price_value
        elif normalized_type == OfferType.BUY.value:
            existing = best_buy_offer.get(commodity_id)
            if existing is None or price_value > existing:
                best_buy_offer[commodity_id] = price_value

    missing: list[int] = []
    for commodity_id, _name in commodity_pairs:
        entry = prices[commodity_id]
        if commodity_id in best_sell_offer:
            entry["buy_base_toman"] = (
                best_sell_offer[commodity_id] * PROJECT_PRICE_UNIT_TOMAN
            )
        if commodity_id in best_buy_offer:
            entry["sell_base_toman"] = (
                best_buy_offer[commodity_id] * PROJECT_PRICE_UNIT_TOMAN
            )
        if entry["buy_base_toman"] is not None or entry["sell_base_toman"] is not None:
            entry["source"] = "market_offers"
        if entry["buy_base_toman"] is None or entry["sell_base_toman"] is None:
            missing.append(commodity_id)

    if missing:
        snapshot = _load_estimator_snapshot(current_time)
        if snapshot is not None:
            code_by_name = {
                _normalize_commodity_name(name): code
                for code, name in CANONICAL_COMMODITY_NAMES.items()
                if code in STOREFRONT_ESTIMATOR_COMMODITY_CODES
            }
            max_age = _estimator_max_age_seconds()
            for commodity_id, name in commodity_pairs:
                if commodity_id not in missing:
                    continue
                code = code_by_name.get(_normalize_commodity_name(name))
                if code is None:
                    continue
                fallback = _fresh_estimator_prices(
                    snapshot,
                    commodity_code=code,
                    current_time=current_time,
                    max_age_seconds=max_age,
                )
                if fallback is None:
                    continue
                entry = prices[commodity_id]
                buy_base, sell_base = fallback
                filled_any = False
                if entry["buy_base_toman"] is None:
                    entry["buy_base_toman"] = buy_base
                    filled_any = True
                if entry["sell_base_toman"] is None:
                    entry["sell_base_toman"] = sell_base
                    filled_any = True
                if filled_any:
                    entry["source"] = "estimator"

    for commodity_id, _name in commodity_pairs:
        entry = prices[commodity_id]
        if entry["buy_base_toman"] is None and entry["sell_base_toman"] is None:
            entry["source"] = "unavailable"

    return prices


def _snapshot_item_to_estimator_point(item: dict) -> dict | None:
    anchor_raw = item.get("anchor_age_seconds")
    if anchor_raw is None:
        return None
    if isinstance(anchor_raw, bool) or not isinstance(anchor_raw, (int, float)):
        return None
    anchor_age = float(anchor_raw)
    if (
        not math.isfinite(anchor_age)
        or anchor_age < 0
        or anchor_age > STOREFRONT_SIGNAL_MAX_AGE_SECONDS
    ):
        return None

    def _to_toman(key: str) -> int | None:
        raw = item.get(key)
        if isinstance(raw, bool) or not isinstance(raw, int) or raw <= 0:
            return None
        return raw * PROJECT_PRICE_UNIT_TOMAN

    return {
        "status": str(item.get("status") or "NO_DATA"),
        "estimated_toman": _to_toman("estimated_project_price"),
        "lower_toman": _to_toman("lower_project_price"),
        "upper_toman": _to_toman("upper_project_price"),
        "anchor_age_seconds": anchor_age,
        "underlying_age_seconds": item.get("underlying_age_seconds"),
        "confidence": str(item.get("confidence") or "NONE"),
        "method": str(item.get("method") or "NO_DATA"),
    }


async def load_live_market_reference_matrix(
    db: AsyncSession,
    commodities: list[tuple[int, str]],
    now: datetime | None = None,
) -> dict[int, dict[str, dict]]:
    """Resolve per-(commodity, settlement) wholesale reference quotes."""

    current_time = _to_utc(now)
    commodity_pairs: list[tuple[int, str]] = []
    seen: set[int] = set()
    for item in commodities or []:
        try:
            commodity_id = int(item[0])
        except (TypeError, ValueError, IndexError):
            continue
        if commodity_id in seen:
            continue
        seen.add(commodity_id)
        commodity_pairs.append(
            (commodity_id, str(item[1] if len(item) > 1 else ""))
        )

    settlement_keys = ("cash", "tomorrow", "day_after")
    matrix: dict[int, dict[str, dict]] = {}
    for commodity_id, _name in commodity_pairs:
        matrix[commodity_id] = {
            key: {
                "buy_base_toman": None,
                "sell_base_toman": None,
                "source": "unavailable",
                "regime": "unavailable",
            }
            for key in settlement_keys
        }
    if not commodity_pairs:
        return matrix

    commodity_ids = [commodity_id for commodity_id, _name in commodity_pairs]
    stmt = select(
        Offer.commodity_id,
        Offer.offer_type,
        Offer.price,
        Offer.settlement_type,
    ).where(
        Offer.status == OfferStatus.ACTIVE,
        Offer.settlement_type.in_(
            [
                SettlementType.CASH,
                SettlementType.TOMORROW,
                SettlementType.DAY_AFTER_TOMORROW,
            ]
        ),
        Offer.expired_at.is_(None),
        Offer.exclude_from_competitive_price.is_(False),
        Offer.commodity_id.in_(commodity_ids),
    )
    rows = (await db.execute(stmt)).all()
    offer_best: dict[int, dict[str, dict[str, int]]] = {}
    for row in rows:
        try:
            row_len = len(row)
            commodity_id = int(row[0])
            offer_type = row[1]
            price_value = int(row[2])
            settlement_raw = row[3] if row_len >= 4 else None
        except (TypeError, ValueError, IndexError):
            continue
        if price_value <= 0:
            continue
        settlement_key = "cash"
        if settlement_raw is not None:
            normalized_settlement = str(
                getattr(settlement_raw, "value", settlement_raw)
            ).strip().lower()
            if normalized_settlement == SettlementType.TOMORROW.value:
                settlement_key = "tomorrow"
            elif normalized_settlement == SettlementType.CASH.value:
                settlement_key = "cash"
            elif normalized_settlement == SettlementType.DAY_AFTER_TOMORROW.value:
                settlement_key = "day_after"
            else:
                continue
        normalized_type = str(getattr(offer_type, "value", offer_type)).lower()
        bucket = offer_best.setdefault(commodity_id, {}).setdefault(
            settlement_key, {}
        )
        if normalized_type == OfferType.SELL.value:
            existing = bucket.get("sell")
            if existing is None or price_value < existing:
                bucket["sell"] = price_value
        elif normalized_type == OfferType.BUY.value:
            existing = bucket.get("buy")
            if existing is None or price_value > existing:
                bucket["buy"] = price_value

    feed_index: dict[tuple[str, str], dict] = {}
    try:
        document = get_cached_storefront_estimator_quotes(now=current_time)
    except Exception:
        document = {}
    for item in document.get("items") or []:
        if not isinstance(item, dict):
            continue
        code = str(item.get("commodity_code") or "").strip().upper()
        term = str(item.get("settlement_term") or "").strip().upper()
        if code and term:
            feed_index[(code, term)] = item

    legacy_snapshot_points: dict[tuple[str, str], dict] | None = None

    def _legacy_point(code: str, term: str) -> dict | None:
        nonlocal legacy_snapshot_points
        if legacy_snapshot_points is None:
            legacy_snapshot_points = {}
            snapshot = _load_estimator_snapshot(current_time)
            if isinstance(snapshot, dict):
                for raw_item in _snapshot_rate_items(snapshot):
                    item_code = str(raw_item.get("commodity_code") or "").upper()
                    item_term = str(raw_item.get("settlement_term") or "").upper()
                    point = _snapshot_item_to_estimator_point(raw_item)
                    if item_code and item_term and point is not None:
                        legacy_snapshot_points[(item_code, item_term)] = point
        return legacy_snapshot_points.get((code, term))

    code_by_name = {
        _normalize_commodity_name(name): code
        for code, name in CANONICAL_COMMODITY_NAMES.items()
        if code in STOREFRONT_ESTIMATOR_COMMODITY_CODES
    }
    term_by_key = {
        "cash": "CASH",
        "tomorrow": "TOMORROW",
        "day_after": "DAY_AFTER_TOMORROW",
    }
    offer_key_by_term = {
        "cash": "cash",
        "tomorrow": "tomorrow",
        "day_after": "day_after",
    }

    for commodity_id, name in commodity_pairs:
        entry_map = matrix[commodity_id]
        code = code_by_name.get(_normalize_commodity_name(name))
        for settlement_key in settlement_keys:
            term = term_by_key[settlement_key]
            feed_item = feed_index.get((code, term)) if code is not None else None
            if feed_item is not None:
                entry_map[settlement_key] = compute_market_maker_base_quote(
                    commodity_code=code,
                    buy_offer=feed_item.get("buy_offer"),
                    sell_offer=feed_item.get("sell_offer"),
                    latest_trade=feed_item.get("latest_trade"),
                    estimator_point=feed_item.get("estimator"),
                    now_utc=current_time,
                )
                continue

            offer_key = offer_key_by_term[settlement_key]
            if offer_key is not None:
                offer_bucket = offer_best.get(commodity_id, {}).get(offer_key) or {}
                direct_buy = (
                    offer_bucket["sell"] * PROJECT_PRICE_UNIT_TOMAN
                    if "sell" in offer_bucket
                    else None
                )
                direct_sell = (
                    offer_bucket["buy"] * PROJECT_PRICE_UNIT_TOMAN
                    if "buy" in offer_bucket
                    else None
                )
                if direct_buy is not None or direct_sell is not None:
                    entry_map[settlement_key] = {
                        "buy_base_toman": direct_buy,
                        "sell_base_toman": direct_sell,
                        "source": "market_offers",
                        "regime": "direct_offers",
                    }
                    continue

            if code is None:
                continue
            estimator_point = _legacy_point(code, term)
            entry_map[settlement_key] = compute_market_maker_base_quote(
                commodity_code=code,
                buy_offer=None,
                sell_offer=None,
                latest_trade=None,
                estimator_point=estimator_point,
                now_utc=current_time,
            )

    return matrix



# ----------------------------------------------------------- pricing board


def _effective_commission_rate(
    storefront: BrokerStorefront,
    customer: BrokerCustomer | None,
) -> Decimal:
    if customer is not None:
        customer_rate = _as_decimal(getattr(customer, "commission_rate", None))
        if customer_rate is not None:
            return customer_rate
    default_rate = _as_decimal(getattr(storefront, "default_commission_rate", None))
    return default_rate if default_rate is not None else Decimal("0.00")


def _lookup_commodity_commission_toman(raw_map: object, commodity_id: int) -> int | None:
    if not isinstance(raw_map, Mapping):
        return None
    if isinstance(commodity_id, bool):
        return None
    try:
        commodity_key_int = int(commodity_id)
    except (TypeError, ValueError):
        return None
    for key in (str(commodity_key_int), commodity_key_int):
        if key in raw_map:
            value = raw_map[key]
            if isinstance(value, bool) or value is None:
                return None
            try:
                parsed = int(value)
            except (TypeError, ValueError):
                return None
            if parsed < 0:
                return None
            return parsed
    return None


def _effective_commission_for_commodity(
    storefront: BrokerStorefront,
    customer: BrokerCustomer | None,
    commodity_id: int,
) -> tuple[int, Decimal]:
    if customer is not None:
        customer_toman = _lookup_commodity_commission_toman(
            getattr(customer, "commodity_commissions_toman", None),
            commodity_id,
        )
        if customer_toman is not None:
            return customer_toman, Decimal("0.00")
    storefront_toman = _lookup_commodity_commission_toman(
        getattr(storefront, "default_commissions_toman", None),
        commodity_id,
    )
    if storefront_toman is not None:
        return storefront_toman, Decimal("0.00")
    return 0, _effective_commission_rate(storefront, customer)


def _effective_quantity_bounds(
    cfg: BrokerStorefrontCommodity,
    customer: BrokerCustomer | None,
) -> tuple[Decimal | None, Decimal | None]:
    minimums = [
        value
        for value in (
            _as_decimal(getattr(cfg, "min_quantity", None)),
            _as_decimal(getattr(customer, "min_trade_quantity", None))
            if customer is not None
            else None,
        )
        if value is not None
    ]
    maximums = [
        value
        for value in (
            _as_decimal(getattr(cfg, "max_quantity", None)),
            _as_decimal(getattr(customer, "max_trade_quantity", None))
            if customer is not None
            else None,
        )
        if value is not None
    ]
    effective_min = max(minimums) if minimums else None
    effective_max = min(maximums) if maximums else None
    return effective_min, effective_max


def _parse_positive_price_toman(value: object) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        normalized = int(value)
    except (TypeError, ValueError):
        return None
    if normalized <= 0:
        return None
    return normalized


def _settlement_override_pair(
    cfg: BrokerStorefrontCommodity,
    settlement_key: str,
) -> tuple[int | None, int | None]:
    raw_map = getattr(cfg, "settlement_prices_toman", None)
    if not isinstance(raw_map, Mapping):
        return None, None
    entry = raw_map.get(settlement_key)
    if not isinstance(entry, Mapping):
        return None, None
    buy_toman = _parse_positive_price_toman(entry.get("buy_toman"))
    sell_toman = _parse_positive_price_toman(entry.get("sell_toman"))
    if buy_toman is None or sell_toman is None:
        return None, None
    return buy_toman, sell_toman


def _compute_auto_market_price(
    *,
    cfg: BrokerStorefrontCommodity,
    side: str,
    reference: dict | None,
) -> int | None:
    if reference is None:
        return None
    base_reference = reference.get(
        "buy_base_toman" if side == BrokerOrderSide.BUY.value else "sell_base_toman"
    )
    if base_reference is None:
        return None
    spread_value = (
        cfg.buy_spread_value
        if side == BrokerOrderSide.BUY.value
        else cfg.sell_spread_value
    )
    try:
        return calculate_storefront_quote_price_toman(
            base_price_toman=int(base_reference),
            side=side,
            spread_type=cfg.spread_type,
            spread_value=spread_value if spread_value is not None else Decimal("0"),
            commission_rate=Decimal("0.00"),
            commission_toman=0,
        )
    except (BrokerStorefrontError, ValueError, TypeError):
        return None


def _compute_quoted_price(
    *,
    cfg: BrokerStorefrontCommodity,
    side: str,
    commission_rate: Decimal = Decimal("0.00"),
    commission_toman: int = 0,
    reference: dict | None,
    settlement_key: str = "cash",
) -> tuple[int, int] | None:
    """Return (base_reference_toman, quoted_toman) or None when unavailable."""

    mode = str(getattr(cfg.pricing_mode, "value", cfg.pricing_mode)).lower()
    try:
        override_buy, override_sell = _settlement_override_pair(cfg, settlement_key)
        if override_buy is not None and override_sell is not None:
            base_price = (
                override_buy if side == BrokerOrderSide.BUY.value else override_sell
            )
            quoted = calculate_storefront_quote_price_toman(
                base_price_toman=int(base_price),
                side=side,
                spread_value=Decimal("0"),
                commission_rate=commission_rate,
                commission_toman=commission_toman,
            )
            return int(base_price), quoted

        if mode == StorefrontPricingMode.MANUAL.value:
            base_price = (
                cfg.manual_buy_price_toman
                if side == BrokerOrderSide.BUY.value
                else cfg.manual_sell_price_toman
            )
            if base_price is None:
                return None
            quoted = calculate_storefront_quote_price_toman(
                base_price_toman=int(base_price),
                side=side,
                spread_value=Decimal("0"),
                commission_rate=commission_rate,
                commission_toman=commission_toman,
            )
            return int(base_price), quoted

        if reference is None:
            return None
        base_reference = reference.get(
            "buy_base_toman"
            if side == BrokerOrderSide.BUY.value
            else "sell_base_toman"
        )
        if base_reference is None:
            return None
        spread_value = (
            cfg.buy_spread_value
            if side == BrokerOrderSide.BUY.value
            else cfg.sell_spread_value
        )
        quoted = calculate_storefront_quote_price_toman(
            base_price_toman=int(base_reference),
            side=side,
            spread_type=cfg.spread_type,
            spread_value=spread_value if spread_value is not None else Decimal("0"),
            commission_rate=commission_rate,
            commission_toman=commission_toman,
        )
        return int(base_reference), quoted
    except (BrokerStorefrontError, ValueError, TypeError):
        return None


async def build_storefront_price_board(
    db: AsyncSession,
    *,
    storefront: BrokerStorefront,
    customer: BrokerCustomer | None = None,
    now: datetime | None = None,
) -> dict:
    """Build the fail-closed customer-facing price board for one storefront."""

    current_time = _to_utc(now)
    stmt = (
        select(BrokerStorefrontCommodity)
        .options(joinedload(BrokerStorefrontCommodity.commodity))
        .where(
            BrokerStorefrontCommodity.storefront_id == int(storefront.id),
            BrokerStorefrontCommodity.is_enabled.is_(True),
        )
        .order_by(
            BrokerStorefrontCommodity.display_order.asc(),
            BrokerStorefrontCommodity.id.asc(),
        )
    )
    configs = list((await db.execute(stmt)).scalars().unique().all())

    commodity_pairs: list[tuple[int, str]] = []
    for cfg in configs:
        commodity = getattr(cfg, "commodity", None)
        commodity_pairs.append(
            (int(cfg.commodity_id), str(getattr(commodity, "name", "") or ""))
        )

    reference_matrix = await load_live_market_reference_matrix(
        db, commodity_pairs, now=current_time
    )
    trading_status = evaluate_storefront_trading_status(storefront, now=current_time)
    calendar = build_settlement_calendar(storefront, now=current_time)
    messages = resolve_customer_messages(storefront, customer=customer, now=current_time)

    settlement_rows_spec: list[tuple[str, str, str | None, str | None, str]] = []
    if calendar.get("cash_visible"):
        settlement_rows_spec.append(("cash", "نقد", None, None, "نقد"))
    settlement_rows_spec.append(
        (
            "tomorrow",
            "فردا",
            calendar["effective_tomorrow"]["weekday"],
            calendar["effective_tomorrow"]["jalali_date"],
            calendar["effective_tomorrow"]["label"],
        )
    )
    settlement_rows_spec.append(
        (
            "day_after",
            "پس‌فردا",
            calendar["effective_day_after"]["weekday"],
            calendar["effective_day_after"]["jalali_date"],
            calendar["effective_day_after"]["label"],
        )
    )

    items: list[dict] = []
    for cfg in configs:
        commodity_id = int(cfg.commodity_id)
        commodity = getattr(cfg, "commodity", None)
        display_name = getattr(cfg, "display_name", None) or getattr(
            commodity, "name", ""
        )
        matrix_entry = reference_matrix.get(commodity_id) or {}
        mode = str(getattr(cfg.pricing_mode, "value", cfg.pricing_mode)).lower()
        comm_toman, comm_rate = _effective_commission_for_commodity(
            storefront, customer, commodity_id
        )

        effective_min, effective_max = _effective_quantity_bounds(cfg, customer)
        bounds_valid = not (
            effective_min is not None
            and effective_max is not None
            and effective_min > effective_max
        )

        rows: list[dict] = []
        for (
            settlement_key,
            title,
            weekday,
            jalali_date,
            label,
        ) in settlement_rows_spec:
            reference = matrix_entry.get(settlement_key)
            override_pair = _settlement_override_pair(cfg, settlement_key)
            has_settlement_override = override_pair != (None, None)
            buy_quote = _compute_quoted_price(
                cfg=cfg,
                side=BrokerOrderSide.BUY.value,
                commission_rate=comm_rate,
                commission_toman=comm_toman,
                reference=reference,
                settlement_key=settlement_key,
            )
            sell_quote = _compute_quoted_price(
                cfg=cfg,
                side=BrokerOrderSide.SELL.value,
                commission_rate=comm_rate,
                commission_toman=comm_toman,
                reference=reference,
                settlement_key=settlement_key,
            )
            buy_price = buy_quote[1] if buy_quote else None
            sell_price = sell_quote[1] if sell_quote else None

            if buy_price is not None or sell_price is not None:
                if has_settlement_override or mode == StorefrontPricingMode.MANUAL.value:
                    pricing_source = "manual"
                else:
                    pricing_source = str(
                        (reference or {}).get("source", "unavailable")
                    )
            else:
                pricing_source = "unavailable"

            if buy_price is not None and sell_price is not None and buy_price < sell_price:
                # Never expose a loss-making (inverted) two-sided quote.
                buy_price = None
                sell_price = None
                pricing_source = "unavailable"

            if not bounds_valid:
                buy_price = None
                sell_price = None
                pricing_source = "unavailable"

            if pricing_source not in {"manual", "market_offers", "estimator"}:
                pricing_source = "unavailable"
                pricing_regime = "unavailable"
            elif pricing_source == "manual":
                pricing_regime = "manual"
            else:
                pricing_regime = str((reference or {}).get("regime") or "unavailable")

            rows.append(
                {
                    "settlement_type": settlement_key,
                    "title": title,
                    "weekday": weekday,
                    "jalali_date": jalali_date,
                    "label": label,
                    "buy_price_toman": buy_price,
                    "sell_price_toman": sell_price,
                    "buy_available": buy_price is not None and bounds_valid,
                    "sell_available": sell_price is not None and bounds_valid,
                    "pricing_source": pricing_source,
                    "pricing_regime": pricing_regime,
                }
            )

        primary_row = rows[0] if rows else {
            "buy_price_toman": None,
            "sell_price_toman": None,
            "buy_available": False,
            "sell_available": False,
            "pricing_source": "unavailable",
        }
        items.append(
            {
                "commodity_id": commodity_id,
                "display_name": display_name,
                "commodity_name": getattr(commodity, "name", display_name),
                "buy_price_toman": primary_row["buy_price_toman"],
                "sell_price_toman": primary_row["sell_price_toman"],
                "buy_available": primary_row["buy_available"],
                "sell_available": primary_row["sell_available"],
                "pricing_source": primary_row["pricing_source"],
                "min_quantity": (
                    float(effective_min) if effective_min is not None else None
                ),
                "max_quantity": (
                    float(effective_max) if effective_max is not None else None
                ),
                "rows": rows,
            }
        )

    return {
        "is_trading_open": trading_status["is_open"],
        "trading_status": trading_status,
        "generated_at": current_time,
        "refresh_interval_seconds": 60,
        "market_header_message": messages["market_header_message"],
        "entry_notice": messages["entry_notice"],
        "settlement_calendar": calendar,
        "items": items,
    }


def _live_row_from_quote(
    *,
    cfg: BrokerStorefrontCommodity,
    settlement_key: str,
    title: str,
    label: str | None,
    reference: dict | None,
    is_visible_to_customers: bool = True,
) -> dict:
    mode = str(getattr(cfg.pricing_mode, "value", cfg.pricing_mode)).lower()
    override_pair = _settlement_override_pair(cfg, settlement_key)
    has_settlement_override = override_pair != (None, None)
    buy_quote = _compute_quoted_price(
        cfg=cfg,
        side=BrokerOrderSide.BUY.value,
        commission_rate=Decimal("0.00"),
        reference=reference,
        settlement_key=settlement_key,
    )
    sell_quote = _compute_quoted_price(
        cfg=cfg,
        side=BrokerOrderSide.SELL.value,
        commission_rate=Decimal("0.00"),
        reference=reference,
        settlement_key=settlement_key,
    )
    buy_price = buy_quote[1] if buy_quote else None
    sell_price = sell_quote[1] if sell_quote else None

    if buy_price is not None or sell_price is not None:
        if has_settlement_override or mode == StorefrontPricingMode.MANUAL.value:
            pricing_source = "manual"
        else:
            pricing_source = str((reference or {}).get("source", "unavailable"))
    else:
        pricing_source = "unavailable"

    if buy_price is not None and sell_price is not None and buy_price < sell_price:
        # Never expose a loss-making (inverted) two-sided quote.
        buy_price = None
        sell_price = None
        pricing_source = "unavailable"

    if pricing_source not in {"manual", "market_offers", "estimator"}:
        pricing_source = "unavailable"
        pricing_regime = "unavailable"
    elif pricing_source == "manual":
        pricing_regime = "manual"
    else:
        pricing_regime = str((reference or {}).get("regime") or "unavailable")

    commodity = getattr(cfg, "commodity", None)
    auto_priced = is_auto_priced_storefront_commodity(
        getattr(commodity, "name", None)
    )
    auto_buy_price = (
        _compute_auto_market_price(
            cfg=cfg,
            side=BrokerOrderSide.BUY.value,
            reference=reference,
        )
        if auto_priced
        else None
    )
    auto_sell_price = (
        _compute_auto_market_price(
            cfg=cfg,
            side=BrokerOrderSide.SELL.value,
            reference=reference,
        )
        if auto_priced
        else None
    )

    return {
        "settlement_type": settlement_key,
        "title": title,
        "label": label,
        "buy_price_toman": buy_price,
        "sell_price_toman": sell_price,
        "buy_available": buy_price is not None,
        "sell_available": sell_price is not None,
        "pricing_source": pricing_source,
        "pricing_regime": pricing_regime,
        "auto_buy_price_toman": auto_buy_price,
        "auto_sell_price_toman": auto_sell_price,
        "manual_buy_price_toman": override_pair[0] if has_settlement_override else None,
        "manual_sell_price_toman": override_pair[1] if has_settlement_override else None,
        "is_manual_override": has_settlement_override,
        "is_visible_to_customers": bool(is_visible_to_customers),
    }


async def build_console_commodity_live_rows(
    db: AsyncSession,
    *,
    storefront: BrokerStorefront,
    configs: list[BrokerStorefrontCommodity],
    now: datetime | None = None,
) -> dict[int, list[dict]]:
    """Return per-commodity live rows for the broker console cards."""

    current_time = _to_utc(now)
    config_list = list(configs or [])
    commodity_pairs: list[tuple[int, str]] = []
    for cfg in config_list:
        commodity = getattr(cfg, "commodity", None)
        commodity_pairs.append(
            (
                int(cfg.commodity_id),
                str(getattr(commodity, "name", "") or ""),
            )
        )

    reference_matrix = await load_live_market_reference_matrix(
        db, commodity_pairs, now=current_time
    )
    calendar = build_settlement_calendar(storefront, now=current_time)

    settlement_rows_spec: list[tuple[str, str, str | None, bool]] = [
        ("cash", "نقد", "نقد", bool(calendar.get("cash_visible"))),
        (
            "tomorrow",
            "فردا",
            calendar["effective_tomorrow"]["label"],
            True,
        ),
        (
            "day_after",
            "پس‌فردا",
            calendar["effective_day_after"]["label"],
            True,
        ),
    ]

    live_rows: dict[int, list[dict]] = {}
    for cfg in config_list:
        commodity_id = int(cfg.commodity_id)
        matrix_entry = reference_matrix.get(commodity_id) or {}
        rows: list[dict] = []
        for settlement_key, title, label, is_visible in settlement_rows_spec:
            rows.append(
                _live_row_from_quote(
                    cfg=cfg,
                    settlement_key=settlement_key,
                    title=title,
                    label=label,
                    reference=matrix_entry.get(settlement_key),
                    is_visible_to_customers=is_visible,
                )
            )
        live_rows[commodity_id] = rows
    return live_rows


# --------------------------------------------------------- customer orders


def _normalize_idempotency_key(value: object) -> str | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, str):
        raise _error("invalid_idempotency_key", "کلید تکرارپذیری سفارش نامعتبر است.")
    cleaned = value.strip()
    if not cleaned:
        return None
    if _has_control_chars(cleaned) or len(cleaned) > STOREFRONT_MAX_IDEMPOTENCY_KEY_LENGTH:
        raise _error("invalid_idempotency_key", "کلید تکرارپذیری سفارش نامعتبر است.")
    return cleaned


def _sanitize_customer_note(value: object) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise _error("invalid_customer_note", "یادداشت سفارش نامعتبر است.")
    if "<" in value or ">" in value or _has_unsafe_multiline_control_chars(value):
        raise _error("unsafe_customer_note", "یادداشت سفارش شامل کاراکتر غیرمجاز است.")
    cleaned = value.replace("\r\n", "\n").replace("\r", "\n").strip()
    if not cleaned:
        return None
    if len(cleaned) > STOREFRONT_MAX_CUSTOMER_NOTE_LENGTH:
        raise _error(
            "customer_note_too_long",
            "حداکثر طول یادداشت سفارش ۳۰۰ کاراکتر است.",
        )
    return cleaned


async def _load_enabled_storefront_commodity(
    db: AsyncSession,
    *,
    storefront_id: int,
    commodity_id: int,
) -> BrokerStorefrontCommodity:
    stmt = (
        select(BrokerStorefrontCommodity)
        .options(joinedload(BrokerStorefrontCommodity.commodity))
        .where(
            BrokerStorefrontCommodity.storefront_id == int(storefront_id),
            BrokerStorefrontCommodity.commodity_id == int(commodity_id),
        )
    )
    cfg = (await db.execute(stmt)).scalar_one_or_none()
    if cfg is None:
        raise _error("commodity_not_found", "کالای انتخاب‌شده در این مجموعه یافت نشد.", 404)
    if not bool(cfg.is_enabled):
        raise _error("commodity_disabled", "این کالا در حال حاضر در این مجموعه غیرفعال است.", 409)
    return cfg


def _validate_quantity_bounds(
    *,
    cfg: BrokerStorefrontCommodity,
    customer: BrokerCustomer,
    quantity: Decimal,
) -> None:
    effective_min, effective_max = _effective_quantity_bounds(cfg, customer)
    if (
        effective_min is not None
        and effective_max is not None
        and effective_min > effective_max
    ):
        raise _error(
            "quantity_bounds_inverted",
            "محدوده مقدار مجاز این کالا برای حساب شما معتبر نیست.",
        )
    if effective_min is not None and quantity < effective_min:
        raise _error(
            "quantity_below_minimum",
            "مقدار سفارش کمتر از حداقل مجاز است.",
        )
    if effective_max is not None and quantity > effective_max:
        raise _error(
            "quantity_above_maximum",
            "مقدار سفارش بیشتر از حداکثر مجاز است.",
        )


async def _count_today_customer_orders(
    db: AsyncSession,
    *,
    customer_id: int,
    current_time: datetime,
) -> int:
    start_utc, end_utc = _tehran_day_window_utc(current_time)
    stmt = select(func.count(BrokerOrder.id)).where(
        BrokerOrder.broker_customer_id == int(customer_id),
        BrokerOrder.created_at >= start_utc,
        BrokerOrder.created_at < end_utc,
        BrokerOrder.status.in_(
            [BrokerOrderStatus.PENDING, BrokerOrderStatus.APPROVED]
        ),
    )
    result = (await db.execute(stmt)).scalar_one()
    return int(result or 0)


async def place_customer_order(
    db: AsyncSession,
    *,
    storefront: BrokerStorefront,
    customer: BrokerCustomer,
    commodity_id: int,
    side: BrokerOrderSide | str,
    quantity: object,
    expected_price_toman: int | None = None,
    idempotency_key: str | None = None,
    customer_note: str | None = None,
    settlement_type: str = "cash",
    now: datetime | None = None,
) -> tuple[BrokerOrder, bool]:
    """Place one customer order with an authoritative server-side quote."""

    current_time = _to_utc(now)

    trading_status = evaluate_storefront_trading_status(storefront, now=current_time)
    if not trading_status["is_open"]:
        raise _error(
            "storefront_trading_closed",
            trading_status["reason_label_fa"]
            or "معاملات این مجموعه در حال حاضر بسته است.",
            409,
        )

    normalized_settlement = normalize_settlement_type(settlement_type)
    if normalized_settlement == "cash" and not is_cash_settlement_visible(
        storefront, now=current_time
    ):
        raise _error(
            "cash_settlement_closed",
            "مهلت ثبت سفارش نقدی امروز به پایان رسیده است.",
            409,
        )

    if not bool(getattr(customer, "is_active", False)) or getattr(
        customer, "deleted_at", None
    ) is not None:
        raise _error(
            "customer_inactive",
            "حساب کاربری شما توسط مدیر مجموعه غیرفعال شده است.",
            403,
        )

    restricted_until = getattr(customer, "trading_restricted_until", None)
    if restricted_until is not None and _to_utc(restricted_until) > current_time:
        raise _error(
            "customer_trading_restricted",
            "حساب شما موقتاً محدود به معامله شده است.",
            403,
        )

    normalized_key = _normalize_idempotency_key(idempotency_key)
    normalized_side = _normalize_order_side(side)
    normalized_quantity = normalize_trade_quantity(
        quantity, field_name="مقدار سفارش"
    )
    normalized_note = _sanitize_customer_note(customer_note)

    if isinstance(commodity_id, bool):
        raise _error("commodity_not_found", "کالای انتخاب‌شده یافت نشد.", 404)
    try:
        normalized_commodity_id = int(commodity_id)
    except (TypeError, ValueError):
        raise _error("commodity_not_found", "کالای انتخاب‌شده یافت نشد.", 404)
    if normalized_commodity_id <= 0:
        raise _error("commodity_not_found", "کالای انتخاب‌شده یافت نشد.", 404)

    customer_stmt = (
        select(BrokerCustomer)
        .where(
            BrokerCustomer.id == int(customer.id),
            BrokerCustomer.storefront_id == int(storefront.id),
            BrokerCustomer.deleted_at.is_(None),
        )
        .with_for_update()
    )
    locked_customer = (await db.execute(customer_stmt)).scalar_one_or_none()
    if locked_customer is None or not bool(getattr(locked_customer, "is_active", False)):
        raise _error(
            "customer_inactive",
            "حساب کاربری شما توسط مدیر مجموعه غیرفعال شده است.",
            403,
        )
    restricted_until = getattr(locked_customer, "trading_restricted_until", None)
    if restricted_until is not None and _to_utc(restricted_until) > current_time:
        raise _error(
            "customer_trading_restricted",
            "حساب شما موقتاً محدود به معامله شده است.",
            403,
        )
    customer = locked_customer

    if normalized_key is not None:
        existing_stmt = select(BrokerOrder).where(
            BrokerOrder.storefront_id == int(storefront.id),
            BrokerOrder.broker_customer_id == int(customer.id),
            BrokerOrder.idempotency_key == normalized_key,
        )
        existing = (await db.execute(existing_stmt)).scalar_one_or_none()
        if existing is not None:
            return existing, False

    cfg = await _load_enabled_storefront_commodity(
        db,
        storefront_id=int(storefront.id),
        commodity_id=normalized_commodity_id,
    )

    _validate_quantity_bounds(
        cfg=cfg,
        customer=customer,
        quantity=normalized_quantity,
    )

    max_daily_trades = getattr(customer, "max_daily_trades", None)
    if max_daily_trades is not None:
        today_count = await _count_today_customer_orders(
            db, customer_id=int(customer.id), current_time=current_time
        )
        if int(max_daily_trades) >= 0 and today_count >= int(max_daily_trades):
            raise _error(
                "daily_trade_limit_reached",
                "سقف تعداد معاملات روزانه شما تکمیل شده است.",
                409,
            )


    reference: dict | None = None
    mode = str(getattr(cfg.pricing_mode, "value", cfg.pricing_mode)).lower()
    if mode != StorefrontPricingMode.MANUAL.value:
        commodity = getattr(cfg, "commodity", None)
        reference_matrix = await load_live_market_reference_matrix(
            db,
            [(normalized_commodity_id, str(getattr(commodity, "name", "") or ""))],
            now=current_time,
        )
        reference = (reference_matrix.get(normalized_commodity_id) or {}).get(
            normalized_settlement
        )

    comm_toman, comm_rate = _effective_commission_for_commodity(
        storefront, customer, normalized_commodity_id
    )
    buy_quote = _compute_quoted_price(
        cfg=cfg,
        side=BrokerOrderSide.BUY.value,
        commission_rate=comm_rate,
        commission_toman=comm_toman,
        reference=reference,
        settlement_key=normalized_settlement,
    )
    sell_quote = _compute_quoted_price(
        cfg=cfg,
        side=BrokerOrderSide.SELL.value,
        commission_rate=comm_rate,
        commission_toman=comm_toman,
        reference=reference,
        settlement_key=normalized_settlement,
    )
    if (
        buy_quote is not None
        and sell_quote is not None
        and buy_quote[1] < sell_quote[1]
    ):
        raise _error(
            "market_price_unavailable",
            "قیمت لحظه‌ای این کالا در دسترس نیست.",
            409,
        )
    quote = (
        buy_quote if normalized_side == BrokerOrderSide.BUY.value else sell_quote
    )
    if quote is None:
        raise _error(
            "market_price_unavailable",
            "قیمت لحظه‌ای این کالا در دسترس نیست.",
            409,
        )
    base_reference_price_toman, quoted_price_toman = quote

    if expected_price_toman is not None:
        if isinstance(expected_price_toman, bool):
            raise _error("invalid_expected_price", "قیمت مورد انتظار نامعتبر است.")
        try:
            normalized_expected_price = int(expected_price_toman)
        except (TypeError, ValueError):
            raise _error("invalid_expected_price", "قیمت مورد انتظار نامعتبر است.")
        if normalized_expected_price <= 0:
            raise _error("invalid_expected_price", "قیمت مورد انتظار نامعتبر است.")
        if normalized_expected_price != quoted_price_toman:
            raise _error(
                "price_changed",
                f"قیمت تغییر کرده است؛ قیمت جدید: {quoted_price_toman:,} تومان",
                409,
            )

    total_amount_toman = calculate_order_total_toman(
        quoted_price_toman, normalized_quantity
    )

    approval_mode = str(
        getattr(storefront.order_approval_mode, "value", storefront.order_approval_mode)
    ).lower()
    if approval_mode == StorefrontOrderApprovalMode.AUTO_APPROVE.value:
        status = BrokerOrderStatus.APPROVED
        decided_at = current_time
        expires_at = None
    else:
        status = BrokerOrderStatus.PENDING
        decided_at = None
        timeout_seconds = int(getattr(storefront, "order_timeout_seconds", 60) or 60)
        expires_at = current_time + timedelta(seconds=timeout_seconds)

    commodity = getattr(cfg, "commodity", None)
    commodity_name_snapshot = str(
        getattr(cfg, "display_name", None)
        or getattr(commodity, "name", "")
        or f"کالا {normalized_commodity_id}"
    )
    settlement_calendar = build_settlement_calendar(storefront, now=current_time)
    if normalized_settlement == "cash":
        settlement_label_snapshot = "نقد"
    elif normalized_settlement == "tomorrow":
        settlement_label_snapshot = settlement_calendar["effective_tomorrow"]["label"]
    else:
        settlement_label_snapshot = settlement_calendar["effective_day_after"]["label"]

    order = BrokerOrder(
        order_public_id=generate_broker_order_public_id(),
        storefront_id=int(storefront.id),
        broker_customer_id=int(customer.id),
        commodity_id=normalized_commodity_id,
        commodity_name_snapshot=commodity_name_snapshot,
        side=BrokerOrderSide(normalized_side),
        quantity=normalized_quantity,
        base_reference_price_toman=int(base_reference_price_toman),
        quoted_price_toman=int(quoted_price_toman),
        commission_rate_snapshot=Decimal(comm_rate).quantize(
            Decimal("0.01")
        ),
        commission_amount_toman_snapshot=int(comm_toman),
        settlement_type=normalized_settlement,
        settlement_label_snapshot=str(settlement_label_snapshot)[:120],
        total_amount_toman=int(total_amount_toman),
        status=status,
        idempotency_key=normalized_key,
        customer_note=normalized_note,
        expires_at=expires_at,
        decided_at=decided_at,
        version_id=1,
    )
    order.broker_customer = customer
    db.add(order)
    await db.flush()
    return order, True


# ------------------------------------------------------------ order history


async def list_customer_orders(
    db: AsyncSession,
    *,
    storefront_id: int,
    customer_id: int,
    status: BrokerOrderStatus | str | None = None,
    limit: int = 50,
    offset: int = 0,
) -> list[BrokerOrder]:
    normalized_limit = (
        max(1, min(int(limit), 200)) if not isinstance(limit, bool) else 50
    )
    normalized_offset = max(0, int(offset)) if not isinstance(offset, bool) else 0

    stmt = select(BrokerOrder).where(
        BrokerOrder.storefront_id == int(storefront_id),
        BrokerOrder.broker_customer_id == int(customer_id),
    )
    if status is not None:
        raw_status = str(getattr(status, "value", status)).strip().lower()
        if raw_status not in {item.value for item in BrokerOrderStatus}:
            raise _error("invalid_order_status", "وضعیت سفارش نامعتبر است.")
        stmt = stmt.where(BrokerOrder.status == BrokerOrderStatus(raw_status))
    stmt = (
        stmt.order_by(BrokerOrder.created_at.desc(), BrokerOrder.id.desc())
        .limit(normalized_limit)
        .offset(normalized_offset)
    )
    return list((await db.execute(stmt)).scalars().unique().all())


# ------------------------------------------------------------------- chat


async def _load_customer_for_chat(
    db: AsyncSession,
    *,
    storefront_id: int,
    customer_id: int,
) -> BrokerCustomer:
    stmt = select(BrokerCustomer).where(
        BrokerCustomer.id == int(customer_id),
        BrokerCustomer.storefront_id == int(storefront_id),
        BrokerCustomer.deleted_at.is_(None),
    )
    customer = (await db.execute(stmt)).scalar_one_or_none()
    if customer is None:
        raise _error(
            "broker_customer_not_found",
            "مشتری یافت نشد یا قبلاً حذف شده است.",
            404,
        )
    if not bool(customer.is_active):
        raise _error(
            "customer_inactive",
            "حساب کاربری شما توسط مدیر مجموعه غیرفعال شده است.",
            403,
        )
    return customer


async def list_customer_chat_messages(
    db: AsyncSession,
    *,
    storefront_id: int,
    customer_id: int,
    before_id: int | None = None,
    limit: int = 50,
    mark_read_by_customer: bool = True,
) -> list[BrokerChatMessage]:
    normalized_limit = (
        max(1, min(int(limit), 100)) if not isinstance(limit, bool) else 50
    )
    stmt = select(BrokerChatMessage).where(
        BrokerChatMessage.storefront_id == int(storefront_id),
        BrokerChatMessage.broker_customer_id == int(customer_id),
    )
    if before_id is not None and not isinstance(before_id, bool):
        try:
            stmt = stmt.where(BrokerChatMessage.id < int(before_id))
        except (TypeError, ValueError):
            pass
    stmt = stmt.order_by(BrokerChatMessage.id.desc()).limit(normalized_limit)
    messages = list((await db.execute(stmt)).scalars().all())

    marked_read = False
    if mark_read_by_customer:
        for message in messages:
            if (
                message.sender_role == BrokerChatSenderRole.BROKER
                and not bool(message.is_read_by_customer)
            ):
                message.is_read_by_customer = True
                marked_read = True
        if marked_read:
            await db.flush()

    messages.sort(key=lambda message: int(message.id or 0))
    result = ChatMessageList(messages)
    result.marked_read = marked_read
    return result


async def _resolve_related_order_id(
    db: AsyncSession,
    *,
    storefront_id: int,
    customer_id: int,
    related_order_id: int | None,
) -> int | None:
    if related_order_id is None:
        return None
    if isinstance(related_order_id, bool) or not isinstance(related_order_id, int):
        raise _error("invalid_related_order", "سفارش مرتبط نامعتبر است.")
    stmt = select(BrokerOrder.id).where(
        BrokerOrder.id == int(related_order_id),
        BrokerOrder.storefront_id == int(storefront_id),
        BrokerOrder.broker_customer_id == int(customer_id),
    )
    if (await db.execute(stmt)).scalar_one_or_none() is None:
        raise _error("related_order_not_found", "سفارش مرتبط یافت نشد.", 404)
    return int(related_order_id)


def _sanitize_chat_text(text: object) -> str | None:
    if text is None:
        return None
    if not isinstance(text, str):
        raise _error("invalid_chat_text", "متن پیام نامعتبر است.")
    if "<" in text or ">" in text or _has_unsafe_multiline_control_chars(text):
        raise _error("unsafe_chat_text", "متن پیام شامل کاراکتر غیرمجاز است.")
    stripped = text.replace("\r\n", "\n").replace("\r", "\n").strip()
    if len(stripped) > STOREFRONT_MAX_CHAT_TEXT_LENGTH:
        raise _error(
            "chat_text_too_long",
            "حداکثر طول پیام ۱۰۰۰ کاراکتر است.",
        )
    return stripped or None


sanitize_customer_chat_text = _sanitize_chat_text
effective_commission_rate = _effective_commission_rate


async def send_customer_chat_message(
    db: AsyncSession,
    *,
    storefront_id: int,
    customer_id: int,
    text: str | None = None,
    receipt_file=None,
    related_order_id: int | None = None,
) -> BrokerChatMessage:
    """Persist one customer chat message (optionally with a receipt image)."""

    await _load_customer_for_chat(
        db, storefront_id=storefront_id, customer_id=customer_id
    )
    normalized_order_id = await _resolve_related_order_id(
        db,
        storefront_id=storefront_id,
        customer_id=customer_id,
        related_order_id=related_order_id,
    )
    cleaned_text = _sanitize_chat_text(text)

    if cleaned_text is None and receipt_file is None:
        raise _error("empty_chat_message", "متن پیام یا فایل رسید الزامی است.")

    message = BrokerChatMessage(
        storefront_id=int(storefront_id),
        broker_customer_id=int(customer_id),
        sender_role=BrokerChatSenderRole.CUSTOMER,
        sender_user_id=None,
        related_order_id=normalized_order_id,
        text=cleaned_text,
        receipt_file_id=getattr(receipt_file, "file_id", None),
        receipt_file_path=getattr(receipt_file, "file_path", None),
        receipt_mime_type=getattr(receipt_file, "mime_type", None),
        receipt_size_bytes=getattr(receipt_file, "size_bytes", None),
        is_read_by_customer=True,
        is_read_by_broker=False,
    )
    db.add(message)
    await db.flush()
    return message


async def get_customer_receipt_message(
    db: AsyncSession,
    *,
    storefront_id: int,
    customer_id: int,
    receipt_file_id: str,
) -> BrokerChatMessage:
    """Return a receipt only when it belongs to this storefront AND customer."""

    if not isinstance(receipt_file_id, str) or not receipt_file_id.strip():
        raise _error("storefront_receipt_not_found", "رسید یافت نشد.", 404)
    stmt = select(BrokerChatMessage).where(
        BrokerChatMessage.storefront_id == int(storefront_id),
        BrokerChatMessage.broker_customer_id == int(customer_id),
        BrokerChatMessage.receipt_file_id == receipt_file_id.strip(),
    )
    message = (await db.execute(stmt)).scalar_one_or_none()
    if message is None:
        # Customer-scoped lookup blocks cross-customer receipt IDOR.
        raise _error("storefront_receipt_not_found", "رسید یافت نشد.", 404)
    return message


__all__ = [
    "ChatMessageList",
    "PROJECT_PRICE_UNIT_TOMAN",
    "STOREFRONT_MAX_CHAT_TEXT_LENGTH",
    "STOREFRONT_MAX_CUSTOMER_NOTE_LENGTH",
    "build_console_commodity_live_rows",
    "build_storefront_price_board",
    "effective_commission_rate",
    "get_customer_receipt_message",
    "list_customer_chat_messages",
    "list_customer_orders",
    "load_live_market_reference_matrix",
    "load_live_market_reference_prices",
    "place_customer_order",
    "sanitize_customer_chat_text",
    "send_customer_chat_message",
]
