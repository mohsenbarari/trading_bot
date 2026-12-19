"""Background expiry worker and realtime helper for broker storefront orders."""

from __future__ import annotations

import asyncio
from datetime import datetime
import json
import logging

import redis.asyncio as redis

from core.background_job_authority import (
    JOB_BROKER_ORDER_EXPIRY,
    assert_background_job_authority,
)
from core.db import AsyncSessionLocal
from core.redis import pool
from core.services.broker_storefront_ops import expire_due_broker_orders
from core.utils import publish_user_event

logger = logging.getLogger(__name__)

BROKER_ORDER_EXPIRED_EVENT = "broker_storefront:order_expired"
STOREFRONT_EVENT_CHANNEL_TEMPLATE = "storefront:{storefront_id}:events"
DEFAULT_BROKER_ORDER_EXPIRY_INTERVAL_SECONDS = 2.0
_BACKGROUND_PUBLISH_TASKS: set[asyncio.Task] = set()


def storefront_events_channel(storefront_id: int) -> str:
    return STOREFRONT_EVENT_CHANNEL_TEMPLATE.format(storefront_id=int(storefront_id))


_CUSTOMER_HIDDEN_REALTIME_FIELDS = (
    "commission_rate_snapshot",
    "commission_amount_toman_snapshot",
    "base_reference_price_toman",
)


def _customer_safe_realtime_payload(payload: dict) -> dict:
    if not isinstance(payload, dict):
        return payload
    return {
        key: value
        for key, value in payload.items()
        if key not in _CUSTOMER_HIDDEN_REALTIME_FIELDS
        and "commission" not in str(key).lower()
    }


async def _publish_storefront_realtime_event_async(
    storefront_id: int,
    owner_user_id: int | None,
    event_type: str,
    payload: dict,
    customer_payload: dict | None = None,
) -> None:
    if owner_user_id is not None:
        try:
            await publish_user_event(int(owner_user_id), event_type, payload)
        except Exception:
            logger.exception(
                "Failed to publish broker storefront user realtime event",
                extra={
                    "event": "broker_storefront.realtime.user_publish_failed",
                    "storefront_id": storefront_id,
                    "realtime_event": event_type,
                },
            )

    try:
        channel_payload = (
            customer_payload
            if customer_payload is not None
            else _customer_safe_realtime_payload(payload)
        )
        envelope = json.dumps(
            {"event": event_type, "data": channel_payload},
            ensure_ascii=False,
            default=str,
        )
        async with redis.Redis(connection_pool=pool) as redis_client:
            await redis_client.publish(storefront_events_channel(storefront_id), envelope)
    except Exception:
        # Redis hiccups must never fail an HTTP commit or the expiry worker cycle.
        logger.exception(
            "Failed to publish broker storefront channel realtime event",
            extra={
                "event": "broker_storefront.realtime.channel_publish_failed",
                "storefront_id": storefront_id,
                "realtime_event": event_type,
            },
        )


def publish_storefront_realtime_event(
    storefront_id: int,
    owner_user_id: int | None,
    event_type: str,
    payload: dict,
    customer_payload: dict | None = None,
) -> None:
    """Best-effort realtime fanout: broker user channel plus storefront channel."""

    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        loop = None

    if customer_payload is not None:
        coroutine = _publish_storefront_realtime_event_async(
            storefront_id,
            owner_user_id,
            event_type,
            payload,
            customer_payload,
        )
    else:
        coroutine = _publish_storefront_realtime_event_async(
            storefront_id,
            owner_user_id,
            event_type,
            payload,
        )
    try:
        if loop is not None and loop.is_running():
            task = loop.create_task(coroutine)
            _BACKGROUND_PUBLISH_TASKS.add(task)
            task.add_done_callback(_BACKGROUND_PUBLISH_TASKS.discard)
        else:
            asyncio.run(coroutine)
    except Exception:
        try:
            coroutine.close()
        except RuntimeError:
            pass
        logger.exception(
            "Failed to schedule broker storefront realtime event",
            extra={
                "event": "broker_storefront.realtime.schedule_failed",
                "storefront_id": storefront_id,
                "realtime_event": event_type,
            },
        )


async def run_broker_order_expiry_cycle(*, now: datetime | None = None) -> int:
    """Expire one bounded batch of due pending broker orders."""

    expired_orders = []
    async with AsyncSessionLocal() as db:
        expired_orders = await expire_due_broker_orders(db, now=now)
        if expired_orders:
            await db.commit()

    for order in expired_orders:
        decided_at_val = getattr(order, "decided_at", None)
        payload = {
            "order_id": getattr(order, "id", None),
            "order_public_id": getattr(order, "order_public_id", None),
            "storefront_id": getattr(order, "storefront_id", None),
            "broker_customer_id": getattr(order, "broker_customer_id", None),
            "status": "expired",
            "decided_at": decided_at_val.isoformat() if hasattr(decided_at_val, "isoformat") else decided_at_val,
        }
        storefront = getattr(order, "storefront", None)
        owner_user_id = getattr(storefront, "owner_user_id", None) if storefront is not None else None
        try:
            publish_storefront_realtime_event(
                int(getattr(order, "storefront_id")),
                owner_user_id,
                BROKER_ORDER_EXPIRED_EVENT,
                payload,
            )
        except Exception:
            logger.exception(
                "Failed to publish broker order expired realtime event",
                extra={
                    "event": "broker_storefront.order_expiry.publish_failed",
                    "order_id": getattr(order, "id", None),
                },
            )

    return len(expired_orders)


async def broker_order_expiry_loop(
    interval_seconds: float = DEFAULT_BROKER_ORDER_EXPIRY_INTERVAL_SECONDS,
) -> None:
    assert_background_job_authority(JOB_BROKER_ORDER_EXPIRY)
    try:
        interval = max(0.1, float(interval_seconds))
    except (TypeError, ValueError):
        interval = DEFAULT_BROKER_ORDER_EXPIRY_INTERVAL_SECONDS

    while True:
        try:
            await asyncio.sleep(interval)
            await run_broker_order_expiry_cycle()
        except asyncio.CancelledError:
            logger.info(
                "Broker order expiry loop cancelled",
                extra={"event": "broker_storefront.order_expiry.cancelled"},
            )
            return
        except Exception:
            logger.exception(
                "Broker order expiry cycle failed; continuing",
                extra={"event": "broker_storefront.order_expiry.error"},
            )
