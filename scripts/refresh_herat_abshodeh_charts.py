#!/usr/bin/env python3
"""Incremental backfill of the Herat dollar & melted-gold candle store.

The dashboard charts read a compact SQLite one-minute OHLCV store
(``herat-abshodeh-ohlcv.sqlite3``).  This command fills and extends it from the
Postgres ``market_archive`` through three independent watermarked streams:

1. ``pg_scrubbed_gold`` — the scrubbed melted-gold offers (``is_ml_spot_eligible``
   only), overlapping the previous watermark by ``120`` seconds so a boundary
   minute is never split.
2. ``pg_live_gold`` — raw eligible ``private_gold_offers`` newer than the scrubbed
   stream's newest row, which keeps the submarket series current even before the
   nightly scrubber runs.
3. ``pg_herat_and_companions`` — ``USD_HERAT``, ``XAUUSD`` and the Wallex Tether
   quotes, read through a server-side cursor so ``3.5M`` rows stay under ``80 MB``
   of RSS.

``--market-store-only`` is the offline fallback: it rebuilds the same bars from
the hot ``market-store.sqlite`` when Postgres is unreachable.  ``--rebuild-herat``
deletes and re-streams only the four Herat dollar series: the
``HERAT_PAPER_TOMORROW`` / ``HERAT_PAPER_TODAY`` / ``HERAT_CASH`` quote candles
(offer-only, no executed ``TRADE`` ticks) plus the visual-only ``HERAT_TRADES``
tape, while leaving every companion series and its watermark untouched.  The
summary is a single JSON document on stdout; no estimator model tree is ever
written.
"""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import time
from typing import Any, Iterator, Mapping, Sequence


REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from core.market_intelligence.herat_gold_chart_engine import (  # noqa: E402
    ABSHODEH_PAPER_TODAY,
    ABSHODEH_PAPER_TOMORROW,
    ABSHODEH_PHYSICAL_TODAY,
    ABSHODEH_PHYSICAL_TOMORROW,
    ABSHODEH_SWIM_TOMORROW,
    CHART_ENGINE_VERSION,
    HERAT_CASH,
    HERAT_PAPER_TODAY,
    HERAT_PAPER_TOMORROW,
    HERAT_TRADES,
    ChartStoreWriter,
    epoch_seconds,
    iso_utc,
    map_companion_series,
    map_herat_series,
    map_melted_gold_series,
    read_market_store_ticks,
    read_watermark,
    rebuild_rollup_bars,
    seed_despiker_from_store,
    utc_datetime,
    write_watermark,
)


DEFAULT_OUTPUT_DB = (
    "/srv/trading-bot/production-data/market-pipeline/snapshots/"
    "herat-abshodeh-ohlcv.sqlite3"
)
DEFAULT_MARKET_STORE = "/srv/trading-bot/market-data/market-store/market-store.sqlite"
DEFAULT_POSTGRES_HOST = "127.0.0.1"
DEFAULT_POSTGRES_PORT = "5432"
DEFAULT_POSTGRES_DB = "market_archive"
DEFAULT_POSTGRES_USER = "market_data"
DEFAULT_PASSWORD_FILE = "/srv/trading-bot/secure/market-data/postgres-password"
MARKET_DB_CONTAINER = "market-private-pipeline-primary-market-database-1"

SERVER_SIDE_ITERSIZE = 20_000
OVERLAP_SECONDS = 120
DEFAULT_LOOKBACK_DAYS = 120

WATERMARK_SCRUBBED_GOLD = "pg_scrubbed_gold"
WATERMARK_LIVE_GOLD = "pg_live_gold"
WATERMARK_HERAT_COMPANIONS = "pg_herat_and_companions"
WATERMARK_MARKET_STORE = "market_store_tail"

SCRUBBED_GOLD_QUERY = """
SELECT occurred_at_utc, settlement, trade_form, side, clean_price_toman
FROM market_data.private_gold_scrubbed_offers
WHERE is_ml_spot_eligible = TRUE
  AND occurred_at_utc >= to_timestamp(%s::double precision)
ORDER BY occurred_at_utc ASC
"""

LIVE_GOLD_QUERY = """
SELECT mf.occurred_at_utc, pgo.settlement, pgo.trade_form, pgo.side,
       pgo.offered_price
FROM market_data.market_facts AS mf
JOIN market_data.private_gold_offers AS pgo ON pgo.fact_id = mf.fact_id
WHERE mf.quality_state = 'ELIGIBLE'
  AND NOT ('CONDITIONAL_MARKET_FACT' = ANY(COALESCE(mf.quality_reason_codes, ARRAY[]::text[])))
  AND mf.occurred_at_utc > to_timestamp(%s::double precision)
ORDER BY mf.occurred_at_utc ASC
"""

#: Melted-gold chart series rebuilt strictly from non-conditional live offers
#: after the scrubbed watermark.
MELTED_GOLD_CHART_SERIES: tuple[str, ...] = (
    ABSHODEH_PAPER_TOMORROW,
    ABSHODEH_PHYSICAL_TOMORROW,
    ABSHODEH_PHYSICAL_TODAY,
    ABSHODEH_PAPER_TODAY,
    ABSHODEH_SWIM_TOMORROW,
)

HERAT_COMPANIONS_QUERY = """
SELECT source_code, occurred_at_utc, payload
FROM market_data.market_facts
WHERE source_code IN ('USD_HERAT', 'XAUUSD', 'WALLEX_PUBLIC_API')
  AND quality_state = 'ELIGIBLE'
  AND occurred_at_utc >= to_timestamp(%s::double precision)
ORDER BY occurred_at_utc ASC
"""

#: Every Herat dollar series that the ``--rebuild-herat`` path owns.  Companion
#: series (``ABSHODEH_*`` / ``XAUUSD`` / ``USDT_IRT``) are never rewritten.
HERAT_REBUILD_SERIES: tuple[str, ...] = (
    HERAT_PAPER_TOMORROW,
    HERAT_PAPER_TODAY,
    HERAT_CASH,
    HERAT_TRADES,
)

HERAT_ONLY_QUERY = """
SELECT source_code, occurred_at_utc, payload
FROM market_data.market_facts
WHERE source_code = 'USD_HERAT'
  AND quality_state = 'ELIGIBLE'
ORDER BY occurred_at_utc ASC
"""


def _float(value: Any) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if number == number else None


# ---------------------------------------------------------------------------
# Postgres access
# ---------------------------------------------------------------------------


def resolve_postgres_host(env: Mapping[str, str] | None = None) -> str:
    """Resolve the archive host from the environment or the live container."""

    environment = os.environ if env is None else env
    configured = str(environment.get("MARKET_POSTGRES_HOST") or "").strip()
    if configured:
        return configured
    try:
        probe = subprocess.run(
            [
                "docker",
                "inspect",
                "-f",
                "{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}",
                MARKET_DB_CONTAINER,
            ],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except OSError:
        return DEFAULT_POSTGRES_HOST
    address = (probe.stdout or "").strip()
    if probe.returncode == 0 and address:
        return address
    return DEFAULT_POSTGRES_HOST


def load_market_password(path: Path | str | None = None) -> str:
    """Read the archive password from its root-only file (never from argv)."""

    secret_path = Path(
        path or os.environ.get("MARKET_POSTGRES_PASSWORD_FILE") or DEFAULT_PASSWORD_FILE
    )
    try:
        secret = secret_path.read_text(encoding="utf-8").strip()
    except OSError as exc:
        raise RuntimeError(
            f"market archive password file is unreadable: {secret_path}"
        ) from exc
    if not secret:
        raise RuntimeError(f"market archive password file is empty: {secret_path}")
    return secret


def connect_market_archive(
    *,
    password_file: Path | str | None = None,
    application_name: str = "herat-gold-charts",
) -> Any:
    """Open a read-only archive session (``psycopg2`` imported at runtime only)."""

    import psycopg2  # imported here so the stdlib-only engine never needs it

    connection = psycopg2.connect(
        host=resolve_postgres_host(),
        port=os.environ.get("MARKET_POSTGRES_PORT", DEFAULT_POSTGRES_PORT),
        dbname=os.environ.get("MARKET_POSTGRES_DB", DEFAULT_POSTGRES_DB),
        user=os.environ.get("MARKET_POSTGRES_USER", DEFAULT_POSTGRES_USER),
        password=load_market_password(password_file),
        connect_timeout=30,
        application_name=application_name,
    )
    connection.set_session(readonly=True, autocommit=False)
    return connection


def open_stream_cursor(connection: Any, name: str) -> Any:
    """Server-side named cursor when inside a transaction, else a plain one."""

    if getattr(connection, "autocommit", True) is False:
        return connection.cursor(name=name)
    return connection.cursor()


def iter_cursor_rows(
    cursor: Any, *, itersize: int = SERVER_SIDE_ITERSIZE
) -> Iterator[Any]:
    while True:
        rows = cursor.fetchmany(itersize)
        if not rows:
            return
        for row in rows:
            yield row


# ---------------------------------------------------------------------------
# Row -> tick mapping
# ---------------------------------------------------------------------------


class QuoteMidBuilder:
    """Collapse interleaved BID/ASK/MID facts into one causal mid per second.

    Wallex publishes ``BID`` and ``ASK`` as separate facts that share one
    ``occurred_at_utc``; the mid is emitted when the epoch moves on.  A lone side
    is carried as the mid so an intermittent book never blanks the chart.
    """

    def __init__(self) -> None:
        self._epoch: int | None = None
        self._sides: dict[str, float] = {}

    def add(self, epoch: int, quote_kind: str, price: float) -> list[tuple[int, float]]:
        emitted: list[tuple[int, float]] = []
        if self._epoch is not None and int(epoch) != self._epoch:
            emitted = self.flush()
        self._epoch = int(epoch)
        self._sides[str(quote_kind or "MID").upper()] = float(price)
        return emitted

    def flush(self) -> list[tuple[int, float]]:
        if self._epoch is None:
            return []
        epoch = self._epoch
        sides, self._sides = self._sides, {}
        mid = sides.get("MID")
        if mid is None:
            bid, ask = sides.get("BID"), sides.get("ASK")
            if bid is not None and ask is not None:
                mid = (bid + ask) / 2.0
            elif bid is not None:
                mid = bid
            elif ask is not None:
                mid = ask
        if mid is None:
            return []
        return [(epoch, float(mid))]


def scrubbed_gold_ticks(
    rows: Any,
) -> Iterator[tuple[str, int, float, bool, str]]:
    """Map scrubbed melted-gold offer rows into canonical submarket ticks."""

    if isinstance(rows, tuple) and len(rows) == 5 and not isinstance(rows[0], tuple):
        rows = (rows,)
    for row in rows:
        moment = epoch_seconds(row[0])
        price = _float(row[4])
        if moment is None or price is None or price <= 0.0:
            continue
        side = str(row[3] or "").upper()
        for code in map_melted_gold_series(row[1], row[2]):
            yield (code, int(moment), price, False, side)


def live_gold_ticks(rows: Any) -> Iterator[tuple[str, int, float, bool, str]]:
    """Map live ``private_gold_offers`` rows into canonical submarket ticks."""

    if isinstance(rows, tuple) and len(rows) == 5 and not isinstance(rows[0], tuple):
        rows = (rows,)
    for row in rows:
        moment = epoch_seconds(row[0])
        price = _float(row[4])
        if moment is None or price is None or price <= 0.0:
            continue
        side = str(row[3] or "").upper()
        for code in map_melted_gold_series(row[1], row[2]):
            yield (code, int(moment), price, False, side)


def _payload_mapping(raw: Any) -> Mapping[str, Any]:
    payload: Any = raw
    if isinstance(payload, (bytes, bytearray)):
        payload = payload.decode("utf-8", "ignore")
    if isinstance(payload, str):
        try:
            payload = json.loads(payload)
        except ValueError:
            return {}
    return payload if isinstance(payload, Mapping) else {}


def companion_ticks(
    rows: Any, *, mid_builder: QuoteMidBuilder | None = None
) -> Iterator[tuple[str, int, float, bool, str]]:
    """Map ``USD_HERAT`` / ``XAUUSD`` / Wallex rows into canonical ticks."""

    builders: dict[str, QuoteMidBuilder] = {}
    if mid_builder is not None:
        builders["USDT_IRT"] = mid_builder
    if isinstance(rows, tuple) and len(rows) == 3 and not isinstance(rows[2], tuple):
        rows = (rows,)
    for row in rows:
        source = str(row[0] or "").upper()
        moment = epoch_seconds(row[1])
        payload = _payload_mapping(row[2])
        price = _float(payload.get("price_value", payload.get("price")))
        if moment is None or price is None or price <= 0.0:
            continue
        instrument = str(
            payload.get("instrument")
            or (
                "USD_HERAT"
                if source == "USD_HERAT"
                else "XAUUSD"
                if source == "XAUUSD"
                else "USDT_IRT"
            )
        ).upper()
        if instrument == "USD_HERAT":
            kind = str(payload.get("event_type") or "").upper()
            side = str(payload.get("side") or "").upper()
            for code in map_herat_series(
                payload.get("settlement"), payload.get("trade_form"), kind
            ):
                yield (code, int(moment), price, kind == "TRADE", side)
            continue
        if not map_companion_series(instrument):
            continue
        builder = builders.setdefault(instrument, QuoteMidBuilder())
        quote_kind = str(payload.get("quote_kind") or "MID").upper()
        for epoch, mid in builder.add(int(moment), quote_kind, price):
            yield (instrument, int(epoch), mid, False, "MID")
    for instrument, builder in builders.items():
        for epoch, mid in builder.flush():
            yield (instrument, int(epoch), mid, False, "MID")


# ---------------------------------------------------------------------------
# Refresh orchestration
# ---------------------------------------------------------------------------


def _accumulate(target: dict[str, Any], result: Mapping[str, Any]) -> None:
    target["bars_written"] = target.get("bars_written", 0) + int(
        result.get("bars_written", 0)
    )
    target["ticks_accepted"] = target.get("ticks_accepted", 0) + int(
        result.get("ticks_accepted", 0)
    )
    target["ticks_rejected"] = target.get("ticks_rejected", 0) + int(
        result.get("ticks_rejected", 0)
    )
    target["ticks_skipped"] = target.get("ticks_skipped", 0) + int(
        result.get("ticks_skipped", 0)
    )
    counts = target.setdefault("series_counts", {})
    for code, count in (result.get("series_counts") or {}).items():
        counts[code] = counts.get(code, 0) + int(count)
    minimum = result.get("min_bar_epoch")
    if minimum is not None and (
        target.get("min_bar_epoch") is None or minimum < target["min_bar_epoch"]
    ):
        target["min_bar_epoch"] = int(minimum)
    maximum = result.get("max_bar_epoch")
    if maximum is not None and (
        target.get("max_bar_epoch") is None or maximum > target["max_bar_epoch"]
    ):
        target["max_bar_epoch"] = int(maximum)
    watermark_epoch = result.get("watermark_epoch")
    if watermark_epoch is not None and (
        target.get("watermark_epoch") is None
        or int(watermark_epoch) > int(target["watermark_epoch"])
    ):
        target["watermark_epoch"] = int(watermark_epoch)


def ingest_cursor(
    writer: ChartStoreWriter,
    cursor: Any,
    tick_factory: Any,
    *,
    source_name: str | None,
    batch_size: int = 100_000,
    despike: bool = True,
) -> dict[str, Any]:
    """Stream one cursor into the writer in bounded batches."""

    totals: dict[str, Any] = {}
    batch: list[tuple[str, int, float, bool, str]] = []
    for row in iter_cursor_rows(cursor):
        batch.extend(tick_factory((row,)))
        if len(batch) >= batch_size:
            _accumulate(
                totals,
                writer.write_ticks(batch, source_name=source_name, despike=despike),
            )
            batch = []
    if batch:
        _accumulate(
            totals, writer.write_ticks(batch, source_name=source_name, despike=despike)
        )
    totals.setdefault("bars_written", 0)
    totals.setdefault("series_counts", {})
    totals.setdefault("min_bar_epoch", None)
    totals.setdefault("max_bar_epoch", None)
    return totals


def maintain_rollups(
    writer: ChartStoreWriter, result: dict[str, Any], *, rebuild_rollups: bool = False
) -> dict[str, Any]:
    """Ensure ``rollup_bars`` is present and current; record what was rebuilt."""

    connection = writer.connection
    needs_build = bool(rebuild_rollups)
    if not needs_build:
        try:
            rollup_rows = connection.execute(
                "SELECT COUNT(*) FROM rollup_bars"
            ).fetchone()[0]
        except sqlite3.Error:
            rollup_rows = None
        minute_rows = connection.execute(
            "SELECT COUNT(*) FROM minute_bars"
        ).fetchone()[0]
        if not rollup_rows and int(minute_rows or 0) > 0:
            needs_build = True
    if needs_build:
        counts = rebuild_rollup_bars(connection)
        connection.commit()
        result["rollup_bars_rebuilt"] = counts
    return result


def refresh_from_postgres(
    connection: Any,
    writer: ChartStoreWriter,
    *,
    overlap_seconds: int = OVERLAP_SECONDS,
    batch_size: int = 100_000,
    now: datetime | None = None,
    rebuild_rollups: bool = False,
) -> dict[str, Any]:
    """Extend the candle store from the three watermarked archive streams."""

    seeded = seed_despiker_from_store(writer.connection, writer.despiker)
    sources: dict[str, Any] = {}
    totals: dict[str, Any] = {}

    scrub_watermark = read_watermark(writer.connection, WATERMARK_SCRUBBED_GOLD)
    scrub_since = (
        0.0
        if scrub_watermark is None
        else float(max(0, int(scrub_watermark[0]) - int(overlap_seconds)))
    )
    cursor = open_stream_cursor(connection, "herat_chart_scrubbed_gold")
    try:
        cursor.execute(SCRUBBED_GOLD_QUERY, (scrub_since,))
        sources[WATERMARK_SCRUBBED_GOLD] = ingest_cursor(
            writer,
            cursor,
            scrubbed_gold_ticks,
            source_name=WATERMARK_SCRUBBED_GOLD,
            batch_size=batch_size,
        )
    finally:
        cursor.close()
    _accumulate(totals, sources[WATERMARK_SCRUBBED_GOLD])

    companion_watermark = read_watermark(writer.connection, WATERMARK_HERAT_COMPANIONS)
    companion_since = (
        0.0
        if companion_watermark is None
        else float(max(0, int(companion_watermark[0]) - int(overlap_seconds)))
    )
    cursor = open_stream_cursor(connection, "herat_chart_companions")
    try:
        cursor.execute(HERAT_COMPANIONS_QUERY, (companion_since,))
        sources[WATERMARK_HERAT_COMPANIONS] = ingest_cursor(
            writer,
            cursor,
            companion_ticks,
            source_name=WATERMARK_HERAT_COMPANIONS,
            batch_size=batch_size,
        )
    finally:
        cursor.close()
    _accumulate(totals, sources[WATERMARK_HERAT_COMPANIONS])

    scrub_watermark = read_watermark(writer.connection, WATERMARK_SCRUBBED_GOLD)
    live_since = float(scrub_watermark[0]) if scrub_watermark is not None else 0.0
    cursor = open_stream_cursor(connection, "herat_chart_live_gold")
    try:
        cursor.execute(LIVE_GOLD_QUERY, (live_since,))
        sources[WATERMARK_LIVE_GOLD] = ingest_cursor(
            writer,
            cursor,
            live_gold_ticks,
            source_name=WATERMARK_LIVE_GOLD,
            batch_size=batch_size,
        )
    finally:
        cursor.close()
    _accumulate(totals, sources[WATERMARK_LIVE_GOLD])

    totals["mode"] = "postgres"
    totals["sources"] = sources
    totals["despiker_seeded"] = seeded
    return maintain_rollups(writer, totals, rebuild_rollups=rebuild_rollups)


def refresh_from_market_store(
    writer: ChartStoreWriter,
    *,
    market_store_path: Any = None,
    since_epoch: float | None = None,
    until_epoch: float | None = None,
    lookback_days: int = DEFAULT_LOOKBACK_DAYS,
    batch_size: int = 100_000,
    now: datetime | None = None,
    rebuild_rollups: bool = False,
) -> dict[str, Any]:
    """Rebuild the same bars from the hot store (offline Postgres fallback)."""

    moment_now = utc_datetime(now or datetime.now(timezone.utc))
    now_epoch = moment_now.timestamp()
    seeded = seed_despiker_from_store(writer.connection, writer.despiker)
    watermark = read_watermark(writer.connection, WATERMARK_MARKET_STORE)
    if since_epoch is None:
        if watermark is not None:
            since = float(max(0, int(watermark[0]) - OVERLAP_SECONDS))
        else:
            since = now_epoch - float(lookback_days) * 86_400.0
    else:
        since = float(since_epoch)
    ticks, diagnostics = read_market_store_ticks(
        market_store_path,
        since_epoch=since,
        until_epoch=now_epoch if until_epoch is None else float(until_epoch),
        despiker=writer.despiker,
    )
    totals: dict[str, Any] = {}
    for start in range(0, len(ticks), batch_size):
        _accumulate(
            totals,
            writer.write_ticks(
                ticks[start : start + batch_size],
                source_name=WATERMARK_MARKET_STORE,
                despike=False,
                now=now,
            ),
        )
    if not ticks:
        writer.write_ticks(
            (), source_name=WATERMARK_MARKET_STORE, despike=False, now=now
        )
    totals.setdefault("bars_written", 0)
    totals.setdefault("series_counts", {})
    totals.setdefault("min_bar_epoch", None)
    totals.setdefault("max_bar_epoch", None)
    totals["mode"] = "market-store"
    totals["live_tail"] = diagnostics
    totals["despiker_seeded"] = seeded
    totals["since_epoch"] = since
    return maintain_rollups(writer, totals, rebuild_rollups=rebuild_rollups)


def rebuild_herat_series_from_postgres(
    connection: Any,
    writer: ChartStoreWriter,
    *,
    batch_size: int = 100_000,
) -> dict[str, Any]:
    """Delete and re-stream **only** the Herat dollar series from Postgres.

    ``HERAT_TRADES`` stays a visual-only tape, while ``HERAT_PAPER_TOMORROW`` /
    ``HERAT_PAPER_TODAY`` / ``HERAT_CASH`` are rebuilt from offer-only facts,
    so a historical archive full of executed ``TRADE`` facts can never leak into
    the quote candles or the ML/specialist features derived from them.

    Companion series (``ABSHODEH_*`` / ``XAUUSD`` / ``USDT_IRT``) are never
    touched, and the ``pg_herat_and_companions`` watermark is preserved so the
    next incremental cron sync does not have to re-stream the whole archive.
    """

    saved_watermark = read_watermark(writer.connection, WATERMARK_HERAT_COMPANIONS)
    placeholders = ", ".join("?" for _ in HERAT_REBUILD_SERIES)
    deleted: dict[str, int] = {}
    for table in ("minute_bars", "rollup_bars"):
        cursor = writer.connection.execute(
            f"DELETE FROM {table} WHERE series_code IN ({placeholders})",
            HERAT_REBUILD_SERIES,
        )
        deleted[table] = int(cursor.rowcount or 0)
    writer.connection.commit()

    # The despiker windows are per-series deques, so dropping only the four
    # Herat keys keeps every companion window (and its causal state) intact.
    cleared_despiker: list[str] = []
    for code in HERAT_REBUILD_SERIES:
        if writer.despiker._windows.pop(code, None) is not None:  # noqa: SLF001
            cleared_despiker.append(code)

    cursor = open_stream_cursor(connection, "herat_chart_rebuild_herat")
    try:
        cursor.execute(HERAT_ONLY_QUERY)
        totals = ingest_cursor(
            writer,
            cursor,
            companion_ticks,
            source_name=None,
            batch_size=batch_size,
        )
    finally:
        cursor.close()

    # Streamed ticks never move the companion watermark, so restore it to the
    # newest of (previous, streamed) instead of letting a rebuild regress it.
    restored = max(
        int(saved_watermark[0]) if saved_watermark is not None else 0,
        int(totals.get("watermark_epoch") or 0),
    )
    if saved_watermark is not None or restored > 0:
        write_watermark(
            writer.connection,
            WATERMARK_HERAT_COMPANIONS,
            restored,
            saved_watermark[1] if saved_watermark is not None else "",
        )
        writer.connection.commit()

    totals["mode"] = "postgres_rebuild_herat"
    totals["deleted_rows"] = deleted
    totals["despiker_cleared"] = cleared_despiker
    totals["herat_watermark_epoch"] = restored
    return maintain_rollups(writer, totals, rebuild_rollups=True)


def rebuild_live_gold_from_postgres(
    connection: Any,
    writer: ChartStoreWriter,
    *,
    batch_size: int = 100_000,
) -> dict[str, Any]:
    """Delete and re-stream post-scrub melted-gold bars using non-conditional offers only.

    Leaves ``WATERMARK_SCRUBBED_GOLD``, ``WATERMARK_HERAT_COMPANIONS``, all
    pre-scrub bars (``bar_epoch <= (live_cutoff // 60) * 60``), and all
    ``HERAT_*`` / ``XAUUSD`` / ``USDT_IRT`` series completely untouched.
    """

    scrub_watermark = read_watermark(writer.connection, WATERMARK_SCRUBBED_GOLD)
    live_cutoff = int(scrub_watermark[0]) if scrub_watermark is not None else 0
    minute_cutoff = (live_cutoff // 60) * 60 if live_cutoff > 0 else -1
    placeholders = ", ".join("?" for _ in MELTED_GOLD_CHART_SERIES)

    deleted: dict[str, int] = {}
    if minute_cutoff >= 0:
        cur_m = writer.connection.execute(
            f"DELETE FROM minute_bars WHERE series_code IN ({placeholders}) AND bar_epoch > ?",
            (*MELTED_GOLD_CHART_SERIES, minute_cutoff),
        )
        cur_r = writer.connection.execute(
            f"DELETE FROM rollup_bars WHERE series_code IN ({placeholders}) AND bar_epoch >= ?",
            (*MELTED_GOLD_CHART_SERIES, minute_cutoff),
        )
    else:
        cur_m = writer.connection.execute(
            f"DELETE FROM minute_bars WHERE series_code IN ({placeholders})",
            MELTED_GOLD_CHART_SERIES,
        )
        cur_r = writer.connection.execute(
            f"DELETE FROM rollup_bars WHERE series_code IN ({placeholders})",
            MELTED_GOLD_CHART_SERIES,
        )
    deleted["minute_bars"] = int(cur_m.rowcount or 0)
    deleted["rollup_bars"] = int(cur_r.rowcount or 0)
    # Reset live-gold watermark so writer.write_ticks accepts the full rebuilt window
    writer.connection.execute(
        "DELETE FROM sync_watermarks WHERE source_name = ?",
        (WATERMARK_LIVE_GOLD,),
    )
    writer.connection.commit()

    cleared_despiker: list[str] = []
    for code in MELTED_GOLD_CHART_SERIES:
        if writer.despiker._windows.pop(code, None) is not None:  # noqa: SLF001
            cleared_despiker.append(code)
    seeded = seed_despiker_from_store(writer.connection, writer.despiker)

    cursor = open_stream_cursor(connection, "herat_chart_rebuild_live_gold")
    try:
        cursor.execute(LIVE_GOLD_QUERY, (float(live_cutoff),))
        totals = ingest_cursor(
            writer,
            cursor,
            live_gold_ticks,
            source_name=WATERMARK_LIVE_GOLD,
            batch_size=batch_size,
        )
    finally:
        cursor.close()

    totals["mode"] = "postgres_rebuild_live_gold"
    totals["deleted_rows"] = deleted
    totals["despiker_cleared"] = cleared_despiker
    totals["despiker_seeded"] = seeded
    totals["live_cutoff_epoch"] = live_cutoff
    return maintain_rollups(writer, totals, rebuild_rollups=True)


def summarize(
    result: Mapping[str, Any], *, elapsed_seconds: float, output_db: Path | str
) -> dict[str, Any]:
    """Build the single JSON summary printed on stdout."""

    minimum = result.get("min_bar_epoch")
    maximum = result.get("max_bar_epoch")
    return {
        "status": str(result.get("status") or "OK"),
        "schema_version": CHART_ENGINE_VERSION,
        "mode": result.get("mode"),
        "output_db": str(output_db),
        "bars_written": int(result.get("bars_written") or 0),
        "series_counts": dict(sorted((result.get("series_counts") or {}).items())),
        "min_bar_utc": (
            None
            if minimum is None
            else iso_utc(datetime.fromtimestamp(int(minimum), tz=timezone.utc))
        ),
        "max_bar_utc": (
            None
            if maximum is None
            else iso_utc(datetime.fromtimestamp(int(maximum), tz=timezone.utc))
        ),
        "ticks_accepted": int(result.get("ticks_accepted") or 0),
        "ticks_rejected": int(result.get("ticks_rejected") or 0),
        "ticks_skipped": int(result.get("ticks_skipped") or 0),
        "elapsed_seconds": round(float(elapsed_seconds), 3),
        "fallback_reason": result.get("fallback_reason"),
    }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Incrementally refresh the Herat dollar & melted-gold one-minute "
            "OHLCV candle store."
        )
    )
    parser.add_argument(
        "--output-db",
        default=os.environ.get("HERAT_GOLD_CHART_DB") or DEFAULT_OUTPUT_DB,
        help="canonical SQLite candle store (default: %(default)s)",
    )
    parser.add_argument(
        "--market-store-db",
        default=os.environ.get("MARKET_PIPELINE_MARKET_STORE_PATH")
        or DEFAULT_MARKET_STORE,
        help="hot market-store SQLite used by the offline fallback",
    )
    parser.add_argument(
        "--market-store-only",
        action="store_true",
        help="skip Postgres entirely and rebuild from market-store.sqlite",
    )
    parser.add_argument(
        "--lookback-days",
        type=int,
        default=DEFAULT_LOOKBACK_DAYS,
        help="first-run lookback for the market-store fallback",
    )
    parser.add_argument(
        "--quiet",
        action="store_true",
        help="print nothing on success",
    )
    parser.add_argument(
        "--rebuild-rollups",
        action="store_true",
        help="rebuild the pre-aggregated rollup_bars table from minute_bars",
    )
    parser.add_argument(
        "--rebuild-herat",
        action="store_true",
        help=(
            "delete and re-stream only the Herat dollar series from Postgres "
            "(quote-only candles plus the visual HERAT_TRADES tape)"
        ),
    )
    parser.add_argument(
        "--rebuild-live-gold",
        action="store_true",
        help=(
            "delete and re-stream post-scrub melted-gold bars from Postgres "
            "excluding CONDITIONAL_MARKET_FACT offers"
        ),
    )
    return parser


def checkpoint_chart_store(writer: ChartStoreWriter) -> None:
    """Fold the WAL back into the main ``.sqlite3`` file before closing.

    The dashboard mounts the snapshots directory read-only
    (``ReadOnlyPaths=...``), so a reader can never create the ``-shm`` sibling a
    ``journal_mode=WAL`` database needs.  Truncating the checkpoint here leaves
    the main file with 100% of the committed rows and a zero-byte ``-wal``, so
    the read-only ``immutable=1`` fallback sees the whole history.
    """

    try:
        writer.connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        writer.connection.commit()
    except sqlite3.Error:  # pragma: no cover - nothing left to checkpoint
        pass


def run(
    *,
    output_db: Path | str,
    market_store_db: Path | str,
    market_store_only: bool = False,
    lookback_days: int = DEFAULT_LOOKBACK_DAYS,
    now: datetime | None = None,
    rebuild_rollups: bool = False,
    rebuild_herat: bool = False,
    rebuild_live_gold: bool = False,
) -> dict[str, Any]:
    """Run one full refresh and return the aggregated result."""

    writer = ChartStoreWriter(output_db)
    try:
        if rebuild_live_gold:
            try:
                connection = connect_market_archive(
                    application_name="herat-gold-charts-rebuild-live-gold"
                )
            except Exception as exc:  # noqa: BLE001 - report, never fake a fix
                return {
                    "status": "FAILED",
                    "mode": "postgres_rebuild_live_gold",
                    "fallback_reason": f"{type(exc).__name__}: {exc}",
                }
            try:
                try:
                    connection.set_session(readonly=True, autocommit=False)
                except Exception:  # pragma: no cover - mocks have no sessions
                    pass
                result = rebuild_live_gold_from_postgres(connection, writer)
            finally:
                try:
                    connection.rollback()
                except Exception:  # pragma: no cover - closed session
                    pass
                try:
                    connection.close()
                except Exception:  # pragma: no cover - already closed
                    pass
            result["status"] = "OK"
            return result
        if rebuild_herat:
            # A Herat-only rebuild always needs the archive: the hot market
            # store cannot prove that older TRADE facts were folded into the
            # quote candles, so there is no safe offline fallback here.
            try:
                connection = connect_market_archive(
                    application_name="herat-gold-charts-rebuild"
                )
            except Exception as exc:  # noqa: BLE001 - report, never fake a fix
                return {
                    "status": "FAILED",
                    "mode": "postgres_rebuild_herat",
                    "fallback_reason": f"{type(exc).__name__}: {exc}",
                }
            try:
                try:
                    connection.set_session(readonly=True, autocommit=False)
                except Exception:  # pragma: no cover - mocks have no sessions
                    pass
                result = rebuild_herat_series_from_postgres(connection, writer)
            finally:
                try:
                    connection.rollback()
                except Exception:  # pragma: no cover - closed session
                    pass
                try:
                    connection.close()
                except Exception:  # pragma: no cover - already closed
                    pass
            result["status"] = "OK"
            return result
        if market_store_only:
            return refresh_from_market_store(
                writer,
                market_store_path=market_store_db,
                lookback_days=lookback_days,
                now=now,
                rebuild_rollups=rebuild_rollups,
            )
        try:
            connection = connect_market_archive()
        except Exception as exc:  # noqa: BLE001 - any archive outage falls back
            result = refresh_from_market_store(
                writer,
                market_store_path=market_store_db,
                lookback_days=lookback_days,
                now=now,
                rebuild_rollups=rebuild_rollups,
            )
            result["status"] = "FALLBACK"
            result["fallback_reason"] = type(exc).__name__
            return result
        try:
            connection.set_session(readonly=True, autocommit=False)
        except Exception:  # pragma: no cover - mocks do not implement sessions
            pass
        try:
            result = refresh_from_postgres(
                connection, writer, now=now, rebuild_rollups=rebuild_rollups
            )
        finally:
            try:
                connection.rollback()
            except Exception:  # pragma: no cover - a closed session needs no rollback
                pass
            try:
                connection.close()
            except Exception:  # pragma: no cover - already closed
                pass
        result["status"] = "OK"
        return result
    finally:
        checkpoint_chart_store(writer)
        writer.close()


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    started = time.monotonic()
    result = run(
        output_db=args.output_db,
        market_store_db=args.market_store_db,
        market_store_only=bool(args.market_store_only),
        lookback_days=int(args.lookback_days),
        rebuild_rollups=bool(getattr(args, "rebuild_rollups", False)),
        rebuild_herat=bool(getattr(args, "rebuild_herat", False)),
        rebuild_live_gold=bool(getattr(args, "rebuild_live_gold", False)),
    )
    summary = summarize(
        result,
        elapsed_seconds=time.monotonic() - started,
        output_db=args.output_db,
    )
    if not args.quiet:
        print(json.dumps(summary, ensure_ascii=False, sort_keys=True))
    return 0 if summary["status"] in {"OK", "FALLBACK"} else 1


if __name__ == "__main__":  # pragma: no cover - CLI entry point
    raise SystemExit(main())
