"""Bounded rolling retention for ``change_log`` in co-located Finland mode.

When WebApp and Telegram Bot share one PostgreSQL database on Finland Primary
and Iran Standby uses periodic encrypted snapshot staging rather than a live
``sync_worker``, committed ``change_log`` rows are retained for audit and
future delta-sync compatibility up to ``change_log_retention_hours`` and then
pruned in small parameterized batches.
"""
from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta, timezone

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from core.background_job_authority import (
    JOB_CHANGE_LOG_RETENTION,
    check_background_job_authority,
)
from core.config import settings
from core.db import AsyncSessionLocal
from core.server_routing import is_co_located_finland_mode
from models.change_log import ChangeLog

logger = logging.getLogger(__name__)

RETENTION_CHECK_INTERVAL_SECONDS = 3600
RETENTION_BATCH_LIMIT = 5000


async def prune_expired_change_log_batch(
    db: AsyncSession,
    *,
    retention_hours: int,
    batch_limit: int = RETENTION_BATCH_LIMIT,
    now: datetime | None = None,
) -> int:
    """Delete at most ``batch_limit`` expired ``change_log`` rows safely."""
    if retention_hours <= 0:
        return 0
    reference_now = now or datetime.now(timezone.utc)
    if reference_now.tzinfo is None:
        reference_now = reference_now.replace(tzinfo=timezone.utc)
    cutoff = reference_now - timedelta(hours=int(retention_hours))
    safe_limit = max(1, min(int(batch_limit), 20_000))

    candidate_ids_subq = (
        select(ChangeLog.id)
        .where(ChangeLog.timestamp < cutoff)
        .order_by(ChangeLog.id.asc())
        .limit(safe_limit)
    )
    result = await db.execute(
        delete(ChangeLog).where(ChangeLog.id.in_(candidate_ids_subq))
    )
    await db.commit()
    return int(result.rowcount or 0)


async def change_log_retention_loop() -> None:
    """Singleton background loop pruning expired ``change_log`` rows."""
    decision = check_background_job_authority(JOB_CHANGE_LOG_RETENTION)
    if not decision.ok or not is_co_located_finland_mode(settings):
        logger.info(
            "Skipping change_log retention loop",
            extra={
                **decision.as_log_extra(),
                "co_located_finland_mode": is_co_located_finland_mode(settings),
            },
        )
        return

    logger.info("🧹 Co-located change_log retention loop started")
    while True:
        try:
            retention_hours = int(getattr(settings, "change_log_retention_hours", 168) or 0)
            if retention_hours > 0:
                async with AsyncSessionLocal() as session:
                    deleted = await prune_expired_change_log_batch(
                        session,
                        retention_hours=retention_hours,
                    )
                if deleted > 0:
                    logger.info(
                        "Pruned expired change_log rows",
                        extra={
                            "event": "change_log.retention_pruned",
                            "deleted_count": deleted,
                            "retention_hours": retention_hours,
                        },
                    )
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception(
                "change_log retention cycle failed",
                extra={"event": "change_log.retention_error"},
            )
        await asyncio.sleep(RETENTION_CHECK_INTERVAL_SECONDS)
