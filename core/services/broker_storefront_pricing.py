"""1-minute storefront market-maker pricing engine and quotes refresher.

The engine converts public market observations (fresh offers/trades and the
1-minute estimator sidecar) into conservative wholesale base quotes.  Customer
storefront spreads and commissions are applied later and never exposed.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation, ROUND_CEILING, ROUND_FLOOR
import json
import logging
import math
from pathlib import Path
import threading
from typing import Any, Mapping
from uuid import uuid4

from core.background_job_authority import (
    JOB_BROKER_STOREFRONT_PRICING_REFRESH,
    assert_background_job_authority,
)
from core.config import settings
from core.market_intelligence.product_snapshot_reader import (
    product_snapshot_reader_from_settings,
)
from core.market_intelligence.storefront_estimator_feed import (
    STOREFRONT_ESTIMATOR_COMMODITY_CODES,
    STOREFRONT_QUOTES_FILENAME,
    STOREFRONT_QUOTES_MAX_SNAPSHOT_AGE_SECONDS,
    STOREFRONT_QUOTES_SCHEMA_VERSION,
    STOREFRONT_SIGNAL_MAX_AGE_SECONDS,
    STOREFRONT_UNDERLYING_MAX_AGE_SECONDS,
    iso_z,
)
from core.market_intelligence.v33_brain.clock_calendar import TEHRAN_TZ
from core.utils import utc_now

logger = logging.getLogger(__name__)

STOREFRONT_QUOTES_REDIS_KEY = "storefront:estimator_quotes:v1"
STOREFRONT_QUOTES_REDIS_TTL_SECONDS = 120
STOREFRONT_PRICING_REFRESH_LOCK_KEY = "storefront:pricing_refresh:lock"
STOREFRONT_PRICING_REFRESH_LOCK_TTL_SECONDS = 55
STOREFRONT_PRICING_REFRESH_INTERVAL_SECONDS = 60.0
STOREFRONT_QUOTES_CACHE_TTL_SECONDS = 60
_STOREFRONT_EVENTS_CHANNEL_TEMPLATE = "storefront:{storefront_id}:events"

_HALF_SPREAD_MARGIN_BY_COMMODITY: dict[str, Decimal] = {
    "IMAM": Decimal("0.0010"),
    "BAHAR": Decimal("0.0010"),
    "HALF_BAHAR": Decimal("0.0012"),
    "QUARTER_BAHAR": Decimal("0.0012"),
    "HALF_LOW_DATE": Decimal("0.0012"),
    "QUARTER_LOW_DATE": Decimal("0.0012"),
    "ONE_GRAM": Decimal("0.0025"),
}
_DEFAULT_HALF_SPREAD_MARGIN = Decimal("0.0012")
_TRADE_CLAMP_REL = Decimal("0.03")


def _utc(value: datetime | None) -> datetime:
    if value is None:
        return utc_now()
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _decimal(value: object) -> Decimal | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        dec = Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError):
        return None
    if not dec.is_finite():
        return None
    return dec


def _finite_age(value: object) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        age = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(age) or age < 0:
        return None
    return age


def _parse_utc(value: object) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _fresh_signal(
    signal: object,
    *,
    max_age_seconds: float,
) -> tuple[Decimal, float] | None:
    if not isinstance(signal, Mapping):
        return None
    price = _decimal(signal.get("price_toman"))
    if price is None or price <= 0:
        return None
    age = _finite_age(signal.get("age_seconds"))
    if age is None or age > float(max_age_seconds):
        return None
    if signal.get("same_tehran_day") is False:
        return None
    return price, age


def _fresh_estimator_point(
    point: object,
    *,
    now_utc: datetime,
    max_signal_age_seconds: float,
    max_underlying_age_seconds: float,
) -> dict | None:
    if not isinstance(point, Mapping):
        return None
    if str(point.get("status") or "") != "ESTIMATED":
        return None
    lower = _decimal(point.get("lower_toman"))
    upper = _decimal(point.get("upper_toman"))
    if lower is None or upper is None or lower <= 0 or upper < lower:
        return None
    underlying_age = _finite_age(point.get("underlying_age_seconds"))
    if underlying_age is None or underlying_age > float(max_underlying_age_seconds):
        return None

    anchor_age = _finite_age(point.get("anchor_age_seconds"))
    if anchor_age is None or anchor_age > float(max_signal_age_seconds):
        return None
    today_local = now_utc.astimezone(TEHRAN_TZ).date()
    anchor_date = (
        (now_utc - timedelta(seconds=anchor_age))
        .astimezone(TEHRAN_TZ)
        .date()
    )
    if anchor_date != today_local:
        return None
    estimated = _decimal(point.get("estimated_toman"))
    if estimated is None or estimated <= 0:
        estimated = None
    return {
        "lower": lower,
        "upper": upper,
        "estimated": estimated,
        "anchor_age": anchor_age,
        "underlying_age": underlying_age,
    }


def _estimator_center(estimator: Mapping[str, Any]) -> Decimal:
    estimated = estimator["estimated"]
    if (
        estimated is not None
        and estimator["lower"] <= estimated <= estimator["upper"]
    ):
        return estimated
    return (estimator["lower"] + estimator["upper"]) / Decimal("2")


def _round_quote(
    fair: Decimal,
    *,
    buy_margin: Decimal,
    sell_margin: Decimal,
) -> tuple[int, int] | None:
    if fair <= 0:
        return None
    buy_raw = fair * (Decimal("1") + buy_margin)
    sell_raw = fair * (Decimal("1") - sell_margin)
    buy_int = int(buy_raw.to_integral_value(rounding=ROUND_CEILING))
    sell_int = int(sell_raw.to_integral_value(rounding=ROUND_FLOOR))
    if buy_int <= 0 or sell_int <= 0 or buy_int < sell_int:
        return None
    return buy_int, sell_int


def _clamp_trade_to_band(
    trade: Decimal,
    *,
    mid: Decimal,
    bid: Decimal,
    ask: Decimal,
) -> Decimal:
    band = mid * _TRADE_CLAMP_REL
    clamped = min(max(trade, mid - band), mid + band)
    return min(max(clamped, bid), ask)



def compute_market_maker_base_quote(
    *,
    commodity_code: object,
    buy_offer: object,
    sell_offer: object,
    latest_trade: object,
    estimator_point: object,
    now_utc: datetime,
    max_signal_age_seconds: float = STOREFRONT_SIGNAL_MAX_AGE_SECONDS,
    max_underlying_age_seconds: float = STOREFRONT_UNDERLYING_MAX_AGE_SECONDS,
) -> dict:
    """Compute conservative wholesale buy/sell base prices in Toman."""

    now = _utc(now_utc)
    code = str(commodity_code or "").strip().upper()
    m_base = _HALF_SPREAD_MARGIN_BY_COMMODITY.get(code, _DEFAULT_HALF_SPREAD_MARGIN)

    buy_signal = _fresh_signal(buy_offer, max_age_seconds=max_signal_age_seconds)
    sell_signal = _fresh_signal(sell_offer, max_age_seconds=max_signal_age_seconds)
    trade_signal = _fresh_signal(latest_trade, max_age_seconds=max_signal_age_seconds)
    estimator = _fresh_estimator_point(
        estimator_point,
        now_utc=now,
        max_signal_age_seconds=max_signal_age_seconds,
        max_underlying_age_seconds=max_underlying_age_seconds,
    )

    B = buy_signal[0] if buy_signal is not None else None
    b_age = buy_signal[1] if buy_signal is not None else None
    S = sell_signal[0] if sell_signal is not None else None
    s_age = sell_signal[1] if sell_signal is not None else None
    T = trade_signal[0] if trade_signal is not None else None
    t_age = trade_signal[1] if trade_signal is not None else None

    def _result(buy: int | None, sell: int | None, source: str, regime: str) -> dict:
        if buy is None or sell is None or buy <= 0 or sell <= 0 or buy < sell:
            return {
                "buy_base_toman": None,
                "sell_base_toman": None,
                "source": "unavailable",
                "regime": "unavailable",
            }
        return {
            "buy_base_toman": int(buy),
            "sell_base_toman": int(sell),
            "source": source,
            "regime": regime,
        }

    # 1) Full two-sided fresh book, optionally with a fresh trade.
    if B is not None and S is not None:
        eff_bid, eff_ask = (S, B) if B > S else (B, S)
        mid = (eff_bid + eff_ask) / Decimal("2")
        if T is not None and t_age is not None:
            clamped_trade = _clamp_trade_to_band(
                T, mid=mid, bid=eff_bid, ask=eff_ask
            )
            offer_age = min(b_age or 0.0, s_age or 0.0)
            if t_age <= offer_age:
                fair = clamped_trade * Decimal("0.60") + mid * Decimal("0.40")
            else:
                fair = mid * Decimal("0.60") + clamped_trade * Decimal("0.40")
            half = fair * m_base * Decimal("0.5")
            buy_dec = max(fair + half, eff_ask)
            sell_dec = min(fair - half, eff_bid)
            if buy_dec < sell_dec:
                return _result(None, None, "unavailable", "unavailable")
            buy_int = int(buy_dec.to_integral_value(rounding=ROUND_CEILING))
            sell_int = int(sell_dec.to_integral_value(rounding=ROUND_FLOOR))
            return _result(buy_int, sell_int, "market_offers", "full_signal")

        # 2) Two-sided offers but no fresh trade: wider cautious spread.
        fair = mid
        if estimator is not None:
            center = _estimator_center(estimator)
            if mid > 0 and abs(center - mid) / mid <= Decimal("0.02"):
                fair = mid * Decimal("0.75") + center * Decimal("0.25")
        extra = fair * m_base * Decimal("0.5")
        half = fair * m_base * Decimal("0.5")
        buy_dec = max(eff_ask, fair + half) + extra
        sell_dec = min(eff_bid, fair - half) - extra
        if buy_dec <= 0 or sell_dec <= 0 or buy_dec < sell_dec:
            return _result(None, None, "unavailable", "unavailable")
        buy_int = int(buy_dec.to_integral_value(rounding=ROUND_CEILING))
        sell_int = int(sell_dec.to_integral_value(rounding=ROUND_FLOOR))
        return _result(buy_int, sell_int, "market_offers", "offers_no_trade")

    # 3) Only a fresh market BUY offer (bid): cautious asymmetric quote.
    if B is not None:
        anchor = B
        adaptable = False
        if T is not None and B > 0 and abs(T - B) / B <= _TRADE_CLAMP_REL:
            anchor = B * Decimal("0.75") + T * Decimal("0.25")
            adaptable = True
        buy_margin = m_base * (Decimal("1.25") if adaptable else Decimal("2.25"))
        sell_margin = m_base * (Decimal("0.75") if adaptable else Decimal("1.25"))
        buy_dec = max(anchor, B) * (Decimal("1") + buy_margin)
        sell_dec = min(anchor, B) * (Decimal("1") - sell_margin)
        buy_int = int(buy_dec.to_integral_value(rounding=ROUND_CEILING))
        sell_int = int(sell_dec.to_integral_value(rounding=ROUND_FLOOR))
        return _result(buy_int, sell_int, "market_offers", "buy_offer_only")

    # 4) Only a fresh market SELL offer (ask): mirror cautious quote.
    if S is not None:
        anchor = S
        adaptable = False
        if T is not None and S > 0 and abs(T - S) / S <= _TRADE_CLAMP_REL:
            anchor = S * Decimal("0.75") + T * Decimal("0.25")
            adaptable = True
        buy_margin = m_base * (Decimal("0.75") if adaptable else Decimal("1.25"))
        sell_margin = m_base * (Decimal("1.25") if adaptable else Decimal("2.25"))
        buy_dec = max(anchor, S) * (Decimal("1") + buy_margin)
        sell_dec = min(anchor, S) * (Decimal("1") - sell_margin)
        buy_int = int(buy_dec.to_integral_value(rounding=ROUND_CEILING))
        sell_int = int(sell_dec.to_integral_value(rounding=ROUND_FLOOR))
        return _result(buy_int, sell_int, "market_offers", "sell_offer_only")

    # 5) Only a fresh trade: symmetric wide margin.
    if T is not None:
        half_margin = m_base * Decimal("1.5")
        rounded = _round_quote(T, buy_margin=half_margin, sell_margin=half_margin)
        if rounded is None:
            return _result(None, None, "unavailable", "unavailable")
        return _result(rounded[0], rounded[1], "market_offers", "trade_only")

    # 6) Only a fresh estimator range: cautious band around the center.
    if estimator is not None:
        center = _estimator_center(estimator)
        half_margin = m_base * Decimal("2.0")
        rounded = _round_quote(
            center, buy_margin=half_margin, sell_margin=half_margin
        )
        if rounded is None:
            return _result(None, None, "unavailable", "unavailable")
        return _result(rounded[0], rounded[1], "estimator", "estimator_fallback")

    return _result(None, None, "unavailable", "unavailable")



# --------------------------------------------------- quotes file & fallback


def resolve_quotes_file_path() -> Path | None:
    explicit = str(
        getattr(settings, "storefront_estimator_quotes_path", "") or ""
    ).strip()
    if explicit:
        return Path(explicit)
    snapshot_path = str(
        getattr(settings, "coin_intelligence_inference_snapshot_path", "") or ""
    ).strip()
    if snapshot_path:
        return Path(snapshot_path).parent / STOREFRONT_QUOTES_FILENAME
    return None


def _project_price_to_toman(value: object) -> int | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        converted = int(round(float(value) * 1000))
    except (TypeError, ValueError, OverflowError):
        return None
    return converted if converted > 0 else None


def _feed_items_from_rate_snapshot(snapshot: Mapping[str, Any]) -> list[dict]:
    rates = snapshot.get("rates")
    raw_items = rates.get("items") if isinstance(rates, Mapping) else None
    if not isinstance(raw_items, list):
        return []
    output: list[dict] = []
    for item in raw_items:
        if not isinstance(item, Mapping):
            continue
        code = str(item.get("commodity_code") or "").strip().upper()
        term = str(item.get("settlement_term") or "").strip().upper()
        if not code or term not in {
            "CASH",
            "TOMORROW",
            "DAY_AFTER_TOMORROW",
        }:
            continue
        if code not in STOREFRONT_ESTIMATOR_COMMODITY_CODES:
            continue
        anchor_age = _finite_age(item.get("anchor_age_seconds"))
        stale_anchor = (
            anchor_age is None
            or anchor_age > STOREFRONT_SIGNAL_MAX_AGE_SECONDS
        )
        if stale_anchor:
            estimator = {
                "status": "STALE_ANCHOR",
                "estimated_toman": None,
                "lower_toman": None,
                "upper_toman": None,
                "anchor_age_seconds": anchor_age,
                "underlying_age_seconds": item.get("underlying_age_seconds"),
                "confidence": "NONE",
                "method": "STALE_ANCHOR",
            }
        else:
            estimator = {
                "status": str(item.get("status") or "NO_DATA"),
                "estimated_toman": _project_price_to_toman(
                    item.get("estimated_project_price")
                ),
                "lower_toman": _project_price_to_toman(
                    item.get("lower_project_price")
                ),
                "upper_toman": _project_price_to_toman(
                    item.get("upper_project_price")
                ),
                "anchor_age_seconds": anchor_age,
                "underlying_age_seconds": item.get("underlying_age_seconds"),
                "confidence": str(item.get("confidence") or "NONE"),
                "method": str(item.get("method") or "NO_DATA"),
            }
        output.append(
            {
                "commodity_code": code,
                "settlement_term": term,
                "buy_offer": None,
                "sell_offer": None,
                "latest_trade": None,
                "estimator": estimator,
            }
        )
    return output


def _empty_quotes_document(now_utc: datetime) -> dict:
    return {
        "schema_version": STOREFRONT_QUOTES_SCHEMA_VERSION,
        "generated_at_utc": iso_z(now_utc),
        "items": [],
    }


def load_storefront_quotes_document(now_utc: datetime) -> dict:
    """Read the fresh storefront sidecar, falling back safely to coin-rates."""

    now = _utc(now_utc)
    quotes_path = resolve_quotes_file_path()
    if quotes_path is not None:
        try:
            if quotes_path.is_file():
                document = json.loads(quotes_path.read_text(encoding="utf-8"))
                if (
                    isinstance(document, dict)
                    and int(document.get("schema_version") or 0)
                    == STOREFRONT_QUOTES_SCHEMA_VERSION
                    and isinstance(document.get("items"), list)
                ):
                    generated = _parse_utc(document.get("generated_at_utc"))
                    if generated is not None:
                        age = (now - generated).total_seconds()
                        if (
                            0
                            <= age
                            <= STOREFRONT_QUOTES_MAX_SNAPSHOT_AGE_SECONDS
                        ):
                            return document
        except Exception:
            logger.debug(
                "Storefront quotes sidecar unreadable; trying coin-rates fallback",
                exc_info=True,
            )

    try:
        reader = product_snapshot_reader_from_settings(
            settings,
            maximum_age_seconds=STOREFRONT_QUOTES_MAX_SNAPSHOT_AGE_SECONDS,
        )
        snapshot = dict(reader.load(now_utc=now).snapshot)
    except Exception:
        return _empty_quotes_document(now)

    return {
        "schema_version": STOREFRONT_QUOTES_SCHEMA_VERSION,
        "generated_at_utc": str(
            snapshot.get("generated_at_utc") or iso_z(now)
        ),
        "items": _feed_items_from_rate_snapshot(snapshot),
    }



# --------------------------------------------------- 1-minute cache & refresh

_QUOTES_CACHE_LOCK = threading.Lock()
_QUOTES_CACHE: dict[str, Any] = {"fetched_at": None, "document": None}


def _store_quotes_cache(document: dict, fetched_at: datetime) -> None:
    with _QUOTES_CACHE_LOCK:
        _QUOTES_CACHE["document"] = document
        _QUOTES_CACHE["fetched_at"] = fetched_at


def get_cached_storefront_estimator_quotes(
    *,
    now: datetime | None = None,
) -> dict:
    current = _utc(now)
    with _QUOTES_CACHE_LOCK:
        cached_document = _QUOTES_CACHE.get("document")
        cached_at = _QUOTES_CACHE.get("fetched_at")
    if isinstance(cached_document, dict) and isinstance(cached_at, datetime):
        age = (current - cached_at).total_seconds()
        if 0 <= age < STOREFRONT_QUOTES_CACHE_TTL_SECONDS:
            return cached_document
    try:
        document = load_storefront_quotes_document(current)
    except Exception:
        document = None
    if not isinstance(document, dict):
        with _QUOTES_CACHE_LOCK:
            return _QUOTES_CACHE.get("document") or _empty_quotes_document(current)
    _store_quotes_cache(document, current)
    return document


async def refresh_storefront_estimator_quotes_cache_async(
    *,
    now: datetime | None = None,
) -> dict:
    current = _utc(now)
    document = load_storefront_quotes_document(current)
    _store_quotes_cache(document, current)
    return document


def _storefront_events_channel(storefront_id: int) -> str:
    return _STOREFRONT_EVENTS_CHANNEL_TEMPLATE.format(
        storefront_id=int(storefront_id)
    )


async def refresh_storefront_estimator_quotes_cycle(
    *,
    now: datetime | None = None,
) -> bool:
    """Refresh the 1-minute quotes cache and broadcast board updates once."""

    current = _utc(now)
    try:
        document = load_storefront_quotes_document(current)
    except Exception:
        logger.exception(
            "Failed to load storefront estimator quotes document",
            extra={"event": "broker_storefront.pricing.load_failed"},
        )
        return False
    _store_quotes_cache(document, current)

    try:
        import redis.asyncio as redis
        from core.redis import get_redis_client

        try:
            redis_client = get_redis_client()
        except RuntimeError:
            from core.redis import pool

            redis_client = redis.Redis(connection_pool=pool)

        payload_json = json.dumps(
            document, ensure_ascii=False, sort_keys=True, default=str
        )
        await redis_client.set(
            STOREFRONT_QUOTES_REDIS_KEY,
            payload_json,
            ex=STOREFRONT_QUOTES_REDIS_TTL_SECONDS,
        )
        acquired = await redis_client.set(
            STOREFRONT_PRICING_REFRESH_LOCK_KEY,
            uuid4().hex,
            nx=True,
            ex=STOREFRONT_PRICING_REFRESH_LOCK_TTL_SECONDS,
        )
        if not acquired:
            return False

        from sqlalchemy import select

        from core.db import AsyncSessionLocal
        from models.broker_storefront import BrokerStorefront

        async with AsyncSessionLocal() as db:
            rows = (
                await db.execute(
                    select(BrokerStorefront.id).where(
                        BrokerStorefront.is_active.is_(True)
                    )
                )
            ).scalars().all()
        envelope = json.dumps(
            {
                "event": "broker_storefront:board_updated",
                "data": {},
            },
            ensure_ascii=False,
        )
        for storefront_id in rows:
            if storefront_id is None:
                continue
            await redis_client.publish(
                _storefront_events_channel(int(storefront_id)), envelope
            )
        return True
    except asyncio.CancelledError:
        raise
    except Exception:
        logger.exception(
            "Storefront estimator quotes refresh cycle failed",
            extra={"event": "broker_storefront.pricing.refresh_failed"},
        )
        return False


async def broker_storefront_pricing_refresh_loop(
    interval_seconds: float = STOREFRONT_PRICING_REFRESH_INTERVAL_SECONDS,
) -> None:
    assert_background_job_authority(JOB_BROKER_STOREFRONT_PRICING_REFRESH)
    try:
        interval = max(
            0.1, float(interval_seconds)
        )
    except (TypeError, ValueError):
        interval = STOREFRONT_PRICING_REFRESH_INTERVAL_SECONDS

    while True:
        try:
            await asyncio.sleep(interval)
            await refresh_storefront_estimator_quotes_cycle()
        except asyncio.CancelledError:
            logger.info(
                "Broker storefront pricing refresh loop cancelled",
                extra={"event": "broker_storefront.pricing.cancelled"},
            )
            return
        except Exception:
            logger.exception(
                "Broker storefront pricing refresh cycle failed; continuing",
                extra={"event": "broker_storefront.pricing.loop_error"},
            )


__all__ = [
    "STOREFRONT_PRICING_REFRESH_LOCK_KEY",
    "STOREFRONT_PRICING_REFRESH_LOCK_TTL_SECONDS",
    "STOREFRONT_PRICING_REFRESH_INTERVAL_SECONDS",
    "STOREFRONT_QUOTES_CACHE_TTL_SECONDS",
    "STOREFRONT_QUOTES_REDIS_KEY",
    "STOREFRONT_QUOTES_REDIS_TTL_SECONDS",
    "broker_storefront_pricing_refresh_loop",
    "compute_market_maker_base_quote",
    "get_cached_storefront_estimator_quotes",
    "load_storefront_quotes_document",
    "refresh_storefront_estimator_quotes_cache_async",
    "refresh_storefront_estimator_quotes_cycle",
    "resolve_quotes_file_path",
]

