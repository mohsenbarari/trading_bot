"""Build the sidecar storefront market-quotes feed without touching coin-rates.

The canonical product estimator snapshot (``coin-rates.json``) keeps its exact
existing contract.  Storefronts consume this separate privacy-minimized sidecar
that contains only public market signals and estimator ranges for the three
settlement terms (CASH, TOMORROW, DAY_AFTER_TOMORROW).
"""

from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import tempfile
from typing import Any, Mapping

from core.market_intelligence.coin_rate_engine import (
    COIN_SPECS,
    build_coin_rate_estimates,
    load_estimator_news_context,
)
from core.market_intelligence.v33_brain.clock_calendar import TEHRAN_TZ


STOREFRONT_QUOTES_SCHEMA_VERSION = 1
STOREFRONT_QUOTES_FILENAME = "storefront-market-quotes.json"
STOREFRONT_SETTLEMENT_TERMS = ("CASH", "TOMORROW", "DAY_AFTER_TOMORROW")
STOREFRONT_ESTIMATOR_COMMODITY_CODES: tuple[str, ...] = (
    "IMAM",
    "BAHAR",
    "HALF_BAHAR",
    "QUARTER_BAHAR",
    "ONE_GRAM",
)
STOREFRONT_EXCLUDED_COMMODITY_CODES: frozenset[str] = frozenset(
    {"HALF_LOW_DATE", "QUARTER_LOW_DATE"}
)
STOREFRONT_SIGNAL_MAX_AGE_SECONDS = 1200
STOREFRONT_UNDERLYING_MAX_AGE_SECONDS = 180
STOREFRONT_QUOTES_MAX_SNAPSHOT_AGE_SECONDS = 180

_PROJECT_TOMAN_PER_UNIT = 1000


def _utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def iso_z(value: datetime) -> str:
    return (
        _utc(value)
        .replace(microsecond=0)
        .isoformat()
        .replace("+00:00", "Z")
    )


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


def _project_to_toman(value: object) -> int | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        converted = int(round(float(value) * _PROJECT_TOMAN_PER_UNIT))
    except (TypeError, ValueError, OverflowError):
        return None
    return converted if converted > 0 else None


def _latest_signal(
    connection: sqlite3.Connection,
    *,
    commodity_code: str,
    settlement_term: str,
    event_type: str,
    side: str | None,
    as_of_utc: datetime,
) -> dict | None:
    clauses = [
        "instrument = ?",
        "settlement_term = ?",
        "trade_form = 'PHYSICAL'",
        "event_type = ?",
        "quality_state = 'ELIGIBLE'",
        "is_conditional = 0",
        "price_unit = 'PROJECT_THOUSAND_TOMAN'",
    ]
    params: list[object] = [
        f"COIN_{commodity_code}",
        settlement_term,
        event_type,
    ]
    if side is not None:
        clauses.append("side = ?")
        params.append(side)
    clauses.extend(["event_time_utc <= ?", "available_at_utc <= ?"])
    params.append(iso_z(as_of_utc))
    params.append(iso_z(as_of_utc))
    row = connection.execute(
        f"""
        SELECT event_time_utc, price_num
        FROM market_observations
        WHERE {' AND '.join(clauses)}
        ORDER BY event_time_utc DESC, id DESC
        LIMIT 1
        """,
        params,
    ).fetchone()
    if row is None:
        return None
    event_time_raw = row["event_time_utc"] if isinstance(row, sqlite3.Row) else row[0]
    price_raw = row["price_num"] if isinstance(row, sqlite3.Row) else row[1]
    event_time = _parse_utc(event_time_raw)
    if event_time is None:
        return None
    try:
        price_toman = int(round(float(price_raw) * _PROJECT_TOMAN_PER_UNIT))
    except (TypeError, ValueError, OverflowError):
        return None
    if price_toman <= 0:
        return None
    as_of = _utc(as_of_utc)
    return {
        "price_toman": price_toman,
        "event_time_utc": iso_z(event_time),
        "age_seconds": round(max(0.0, (as_of - event_time).total_seconds()), 3),
        "same_tehran_day": (
            event_time.astimezone(TEHRAN_TZ).date()
            == as_of.astimezone(TEHRAN_TZ).date()
        ),
    }


def _empty_estimator_point() -> dict:
    return {
        "status": "NO_DATA",
        "estimated_toman": None,
        "lower_toman": None,
        "upper_toman": None,
        "anchor_age_seconds": None,
        "underlying_age_seconds": None,
        "confidence": "NONE",
        "method": "NO_DATA",
        "news_ctx_applied": False,
        "news_ctx_flags": [],
    }


def _estimator_point(estimate: object) -> dict:
    raw_flags = getattr(estimate, "news_ctx_flags", ()) or ()
    return {
        "status": str(getattr(estimate, "status", "NO_DATA")),
        "estimated_toman": _project_to_toman(
            getattr(estimate, "estimated_project_price", None)
        ),
        "lower_toman": _project_to_toman(
            getattr(estimate, "lower_project_price", None)
        ),
        "upper_toman": _project_to_toman(
            getattr(estimate, "upper_project_price", None)
        ),
        "anchor_age_seconds": getattr(estimate, "anchor_age_seconds", None),
        "underlying_age_seconds": getattr(estimate, "underlying_age_seconds", None),
        "confidence": str(getattr(estimate, "confidence", "NONE")),
        "method": str(getattr(estimate, "method", "NO_DATA")),
        "news_ctx_applied": bool(getattr(estimate, "news_ctx_applied", False)),
        "news_ctx_flags": [str(f) for f in raw_flags],
    }



def build_storefront_estimator_feed(
    connection: sqlite3.Connection,
    *,
    as_of_utc: datetime,
    news_context_path: Path | str | None = None,
) -> dict:
    """Build a public, privacy-minimized storefront quotes document."""

    as_of = _utc(as_of_utc)
    today_tehran = as_of.astimezone(TEHRAN_TZ).date().isoformat()
    _v4_news_ctx = (
        load_estimator_news_context(news_context_path, as_of=as_of)
        if news_context_path is not None
        else None
    )

    estimates = build_coin_rate_estimates(
        connection,
        as_of_utc=as_of,
        settlements=STOREFRONT_SETTLEMENT_TERMS,
        news_context=_v4_news_ctx,
    )
    estimate_by_key: dict[tuple[str, str], object] = {}
    for estimate in estimates:
        estimate_by_key[
            (
                str(getattr(estimate, "commodity_code", "")),
                str(getattr(estimate, "settlement_term", "")).upper(),
            )
        ] = estimate

    items: list[dict] = []
    for code in STOREFRONT_ESTIMATOR_COMMODITY_CODES:
        for term in STOREFRONT_SETTLEMENT_TERMS:
            estimator = estimate_by_key.get((code, term))
            estimator_payload = (
                _estimator_point(estimator)
                if estimator is not None
                else _empty_estimator_point()
            )
            items.append(
                {
                    "commodity_code": code,
                    "settlement_term": term,
                    "tehran_date": today_tehran,
                    "buy_offer": _latest_signal(
                        connection,
                        commodity_code=code,
                        settlement_term=term,
                        event_type="OFFER",
                        side="BUY",
                        as_of_utc=as_of,
                    ),
                    "sell_offer": _latest_signal(
                        connection,
                        commodity_code=code,
                        settlement_term=term,
                        event_type="OFFER",
                        side="SELL",
                        as_of_utc=as_of,
                    ),
                    "latest_trade": _latest_signal(
                        connection,
                        commodity_code=code,
                        settlement_term=term,
                        event_type="TRADE",
                        side=None,
                        as_of_utc=as_of,
                    ),
                    "estimator": estimator_payload,
                }
            )

    return {
        "schema_version": STOREFRONT_QUOTES_SCHEMA_VERSION,
        "generated_at_utc": iso_z(as_of),
        "items": items,
    }


def publish_storefront_estimator_feed_atomically(
    path: Path | str,
    payload: Mapping[str, Any],
) -> str:
    """Atomically replace the quotes file and return its SHA-256 digest."""

    destination = Path(path)
    destination.parent.mkdir(parents=True, exist_ok=True)
    body = json.dumps(
        dict(payload),
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    digest = hashlib.sha256(body).hexdigest()
    temp_fd, temp_name = tempfile.mkstemp(
        dir=str(destination.parent),
        prefix=f".{destination.name}.",
        suffix=".tmp",
    )
    try:
        with os.fdopen(temp_fd, "wb") as handle:
            handle.write(body)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(temp_name, 0o644)
        os.replace(temp_name, destination)
    except BaseException:
        try:
            os.unlink(temp_name)
        except OSError:
            pass
        raise
    return digest


__all__ = [
    "STOREFRONT_ESTIMATOR_COMMODITY_CODES",
    "STOREFRONT_EXCLUDED_COMMODITY_CODES",
    "STOREFRONT_QUOTES_FILENAME",
    "STOREFRONT_QUOTES_MAX_SNAPSHOT_AGE_SECONDS",
    "STOREFRONT_QUOTES_SCHEMA_VERSION",
    "STOREFRONT_SETTLEMENT_TERMS",
    "STOREFRONT_SIGNAL_MAX_AGE_SECONDS",
    "STOREFRONT_UNDERLYING_MAX_AGE_SECONDS",
    "build_storefront_estimator_feed",
    "iso_z",
    "publish_storefront_estimator_feed_atomically",
]

