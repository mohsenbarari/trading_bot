"""Read-only live feed loaders for the V3.3 Master Brain Engine.

Every SQLite connection is opened strictly read-only via ``mode=ro`` URIs.
The module returns numpy containers whose schemas/units match the verified
v3.3 labs:

* OHLCV minute bars (completed bars only when ``until_epoch`` is supplied)
* market-store offer/reference streams (``PRIVATE_GOLD_CHANNEL`` submarket
  mapping ``0..6`` + side ``+1/-1``, ``USD_HERAT`` three-tab quotes with causal
  ``herat_price_normalization``, ``WALLEX_PUBLIC_API`` and
  ``BINANCE_PAXG_PUBLIC_API``)
* News Intel and Macro Calendar SQLite tables
* cached Yahoo hourly intermarket context (fail-open)
"""

from __future__ import annotations

import json
import math
import os
import shutil
import sqlite3
import urllib.parse
import urllib.request
from collections import deque
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

import numpy as np

from .contracts import (
    DEFAULT_MACRO_CALENDAR_DB,
    DEFAULT_MARKET_STORE_DB,
    DEFAULT_NEWS_DB,
    DEFAULT_OHLCV_DB,
    DEFAULT_V33_CACHE_DIR,
    V33_DATA_DIR,
)

try:  # sibling production helper (pure stdlib)
    from ..herat_price_normalization import (
        HERAT_LOOKBACK_SECONDS,
        normalize_herat_price,
    )
except ImportError:  # pragma: no cover
    from core.market_intelligence.herat_price_normalization import (  # type: ignore
        HERAT_LOOKBACK_SECONDS,
        normalize_herat_price,
    )

PRIVATE_GOLD_SOURCE = "PRIVATE_GOLD_CHANNEL"
USD_HERAT_SOURCE = "USD_HERAT"
WALLEX_SOURCE = "WALLEX_PUBLIC_API"
BINANCE_PAXG_SOURCE = "BINANCE_PAXG_PUBLIC_API"
XAUUSD_SOURCE = "XAUUSD"

# Verified lab outlier bounds.
PRIVATE_GOLD_PRICE_LO = 30_000_000.0
PRIVATE_GOLD_PRICE_HI = 250_000_000.0
USD_HERAT_PRICE_LO = 10_000.0
USD_HERAT_PRICE_HI = 2_000_000.0
WALLEX_PRICE_LO = 10_000.0
WALLEX_PRICE_HI = 5_000_000.0
USD_QUOTE_PRICE_LO = 100.0
USD_QUOTE_PRICE_HI = 100_000.0

YAHOO_CACHE_FILENAME = "intermarket_yahoo_1h.npz"
YAHOO_KEYS: tuple[str, ...] = ("DXY", "US10Y", "VIX", "SPX", "SILVER", "COMEX_GC")
YAHOO_SYMBOLS: dict[str, str] = {
    "DXY": "DX-Y.NYB",
    "US10Y": "^TNX",
    "VIX": "^VIX",
    "SPX": "^GSPC",
    "SILVER": "SI=F",
    "COMEX_GC": "GC=F",
}
YAHOO_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36"
)
SEED_YAHOO_CACHE_PATHS: tuple[Path, ...] = (
    Path(
        "/root/.gemini/antigravity/brain/"
        "e062b51e-a05f-44cb-9c9d-8b49939b8b4b/scratch/"
        "v33_xau_desk_lab/results/intermarket_yahoo_1h.npz"
    ),
    V33_DATA_DIR / "cache" / YAHOO_CACHE_FILENAME,
)


# ---------------------------------------------------------------------------
# Read-only connection + time helpers
# ---------------------------------------------------------------------------
def _open_ro(path: Path | str) -> sqlite3.Connection:
    target = Path(path)
    if not target.exists():
        raise FileNotFoundError(str(target))
    uri = f"{target.expanduser().resolve().as_uri()}?mode=ro"
    conn = sqlite3.connect(uri, uri=True)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=15000")
    conn.execute("PRAGMA query_only=ON")
    return conn


def _iso_utc(epoch: int | float) -> str:
    return datetime.fromtimestamp(int(epoch), tz=timezone.utc).strftime(
        "%Y-%m-%dT%H:%M:%SZ"
    )


def _parse_iso_epoch(value: Any) -> int | None:
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return int(dt.timestamp())


def _parse_json_obj(text: Any) -> dict[str, Any]:
    if not text:
        return {}
    try:
        value = json.loads(text)
    except (TypeError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}
# ---------------------------------------------------------------------------
# OHLCV
# ---------------------------------------------------------------------------
def _empty_ohlcv_arrays() -> dict[str, np.ndarray]:
    return {
        "bar_epoch": np.asarray([], dtype=np.int64),
        "open": np.asarray([], dtype=np.float64),
        "high": np.asarray([], dtype=np.float64),
        "low": np.asarray([], dtype=np.float64),
        "close": np.asarray([], dtype=np.float64),
        "tick_count": np.asarray([], dtype=np.int64),
        "trade_count": np.asarray([], dtype=np.int64),
        "buy_count": np.asarray([], dtype=np.int64),
        "sell_count": np.asarray([], dtype=np.int64),
    }


def load_ohlcv_bars(
    series_codes: Sequence[str] | str,
    since_epoch: int,
    until_epoch: int | None = None,
    ohlcv_db: Path | str = DEFAULT_OHLCV_DB,
) -> dict[str, dict[str, np.ndarray]]:
    """Load minute bars per series, optionally restricted to completed bars.

    With ``until_epoch`` supplied, only bars satisfying
    ``bar_epoch + 60 <= until_epoch`` are returned.
    """

    if isinstance(series_codes, str):
        codes = [series_codes]
    else:
        codes = [str(code) for code in series_codes]
    result: dict[str, dict[str, np.ndarray]] = {
        code: _empty_ohlcv_arrays() for code in codes
    }
    unique_codes = list(dict.fromkeys(codes))
    if not unique_codes:
        return result

    conn = _open_ro(ohlcv_db)
    try:
        placeholders = ", ".join(["?"] * len(unique_codes))
        sql = (
            "SELECT series_code, bar_epoch, open, high, low, close, "
            "tick_count, trade_count, buy_count, sell_count "
            f"FROM minute_bars WHERE series_code IN ({placeholders}) "
            "AND bar_epoch >= ?"
        )
        params: list[Any] = [*unique_codes, int(since_epoch)]
        if until_epoch is not None:
            sql += " AND bar_epoch + 60 <= ?"
            params.append(int(until_epoch))
        sql += " ORDER BY series_code ASC, bar_epoch ASC"
        rows = conn.execute(sql, params).fetchall()
    finally:
        conn.close()

    buckets: dict[str, list[sqlite3.Row]] = {code: [] for code in unique_codes}
    for row in rows:
        code = str(row[0])
        if code in buckets:
            buckets[code].append(row)

    for code, rows_for_code in buckets.items():
        if not rows_for_code:
            continue
        result[code] = {
            "bar_epoch": np.asarray([int(r[1]) for r in rows_for_code], dtype=np.int64),
            "open": np.asarray([float(r[2]) for r in rows_for_code], dtype=np.float64),
            "high": np.asarray([float(r[3]) for r in rows_for_code], dtype=np.float64),
            "low": np.asarray([float(r[4]) for r in rows_for_code], dtype=np.float64),
            "close": np.asarray([float(r[5]) for r in rows_for_code], dtype=np.float64),
            "tick_count": np.asarray([int(r[6]) for r in rows_for_code], dtype=np.int64),
            "trade_count": np.asarray([int(r[7]) for r in rows_for_code], dtype=np.int64),
            "buy_count": np.asarray([int(r[8]) for r in rows_for_code], dtype=np.int64),
            "sell_count": np.asarray([int(r[9]) for r in rows_for_code], dtype=np.int64),
        }
    return result

# ---------------------------------------------------------------------------
# Market-store offer/reference stream helpers
# ---------------------------------------------------------------------------
(
    _R_EPOCH,
    _R_AVAIL,
    _R_SEQ,
    _R_PRICE,
    _R_SIDE,
    _R_SUB,
    _R_TAB,
    _R_QTY,
    _R_RAW,
    _R_ADJ,
    _R_ST,
    _R_TF,
    _R_ETYPE,
    _R_QKIND,
) = range(14)


def _private_submarket(settlement_term: str, trade_form: str) -> int:
    """Exact Herat 3-tab + Abshodeh 6-submarket mapping from the labs."""

    if trade_form == "PAPER_NORMAL" and settlement_term == "TOMORROW":
        return 0
    if trade_form == "PAPER_NORMAL" and settlement_term == "TODAY":
        return 1
    if trade_form == "PHYSICAL" and settlement_term == "TOMORROW":
        return 2
    if trade_form == "PHYSICAL" and settlement_term == "TODAY":
        return 3
    if trade_form == "PAPER_SWIM" and settlement_term == "TOMORROW":
        return 4
    if trade_form == "PAPER_REVERSE" and settlement_term == "TOMORROW":
        return 5
    return 6


def _usd_herat_tab(settlement_term: str, trade_form: str) -> int:
    """USD_HERAT three-tab mapping: 0=tomorrow, 1=today, 2=physical/cash."""

    if trade_form == "PAPER_NORMAL" and settlement_term == "TOMORROW":
        return 0
    if trade_form == "PAPER_NORMAL" and settlement_term == "TODAY":
        return 1
    if trade_form == "PHYSICAL":
        return 2
    return 3


def _map_side(source_code: str, side_text: str) -> int:
    text = side_text.strip().upper()
    if text in ("BUY", "BID"):
        return 1
    if text in ("SELL", "ASK"):
        return -1
    return 0


def _extract_seq(attrs: Mapping[str, Any], fallback_id: Any) -> int:
    for key in ("delivery_sequence", "source_sequence", "sequence"):
        value = attrs.get(key)
        if value is not None:
            try:
                return int(value)
            except (TypeError, ValueError):
                continue
    try:
        return int(fallback_id)
    except (TypeError, ValueError):
        return 0


def _parse_offer_row(row: sqlite3.Row, source_code: str) -> tuple[Any, ...] | None:
    event_epoch = _parse_iso_epoch(row["event_time_utc"])
    available_epoch = _parse_iso_epoch(row["available_at_utc"])
    if event_epoch is None or available_epoch is None:
        return None
    try:
        price = float(row["price_num"])
    except (TypeError, ValueError):
        return None
    if not math.isfinite(price) or price <= 0.0:
        return None

    raw_qty = row["quantity_num"]
    try:
        qty = float(raw_qty) if raw_qty is not None else 0.0
    except (TypeError, ValueError):
        qty = 0.0
    if not math.isfinite(qty) or qty <= 0.0:
        qty = 1.0 if source_code == PRIVATE_GOLD_SOURCE else 0.0

    attrs = _parse_json_obj(row["attributes_json"])
    seq = _extract_seq(attrs, row["id"])
    st = str(row["settlement_term"] or "").strip().upper()
    tf = str(row["trade_form"] or "").strip().upper()
    etype = str(row["event_type"] or "").strip().upper()
    side_text = str(row["side"] or "")
    qkind = str(attrs.get("quote_kind") or "").strip().upper()
    side = _map_side(source_code, side_text)
    submarket = _private_submarket(st, tf)
    tab = _usd_herat_tab(st, tf)
    return (
        event_epoch,
        available_epoch,
        seq,
        price,
        side,
        submarket,
        tab,
        qty,
        price,
        0,
        st,
        tf,
        etype,
        qkind,
    )


def _normalise_usd_herat_rows(
    rows: Sequence[tuple[Any, ...]],
) -> list[tuple[Any, ...]]:
    """Causal per-book ``herat_price_normalization`` in chronological order."""

    refs: dict[tuple[str, str], deque[tuple[int, Decimal]]] = {}
    pending: list[tuple[tuple[str, str], int, Decimal]] = []
    current_epoch: int | None = None
    out: list[tuple[Any, ...]] = []
    for rec in rows:
        epoch = int(rec[_R_EPOCH])
        st = str(rec[_R_ST])
        tf = str(rec[_R_TF])
        if current_epoch is None:
            current_epoch = epoch
        elif epoch != current_epoch:
            for book_key, pe, pv in pending:
                refs.setdefault(book_key, deque()).append((pe, pv))
            pending = []
            current_epoch = epoch
        book = (st, tf)
        dq = refs.setdefault(book, deque())
        cutoff = epoch - int(HERAT_LOOKBACK_SECONDS)
        while dq and dq[0][0] < cutoff:
            dq.popleft()
        while len(dq) > 32:
            dq.popleft()
        prior = [value for _, value in dq]
        raw_price = float(rec[_R_PRICE])
        try:
            decision = normalize_herat_price(
                Decimal(str(raw_price)),
                strictly_prior_same_book_prices=prior,
            )
        except (ArithmeticError, ValueError):
            continue
        norm_price = float(decision.price)
        if not math.isfinite(norm_price) or norm_price <= 0.0:
            continue
        pending.append((book, epoch, decision.price))
        mutable = list(rec)
        mutable[_R_PRICE] = norm_price
        mutable[_R_RAW] = raw_price
        mutable[_R_ADJ] = 1 if decision.adjusted else 0
        out.append(tuple(mutable))
    return out


def _price_in_bounds(source_code: str, price: float) -> bool:
    if not math.isfinite(price) or price <= 0.0:
        return False
    if source_code == PRIVATE_GOLD_SOURCE:
        return PRIVATE_GOLD_PRICE_LO <= price <= PRIVATE_GOLD_PRICE_HI
    if source_code == USD_HERAT_SOURCE:
        return USD_HERAT_PRICE_LO <= price <= USD_HERAT_PRICE_HI
    if source_code == WALLEX_SOURCE:
        return WALLEX_PRICE_LO <= price <= WALLEX_PRICE_HI
    if source_code in (BINANCE_PAXG_SOURCE, XAUUSD_SOURCE):
        return USD_QUOTE_PRICE_LO <= price <= USD_QUOTE_PRICE_HI
    return True

def _string_array(values: Sequence[str]) -> np.ndarray:
    if not values:
        return np.asarray([], dtype="<U1")
    return np.asarray(list(values), dtype=str)


def _build_offer_result(
    source_code: str, records: Sequence[tuple[Any, ...]]
) -> dict[str, Any]:
    out: dict[str, Any] = {
        "source_code": source_code,
        "epoch_s": np.asarray([r[_R_EPOCH] for r in records], dtype=np.int64),
        "available_epoch_s": np.asarray(
            [r[_R_AVAIL] for r in records], dtype=np.int64
        ),
        "seq": np.asarray([r[_R_SEQ] for r in records], dtype=np.int64),
        "price": np.asarray([r[_R_PRICE] for r in records], dtype=np.float64),
        "side": np.asarray([r[_R_SIDE] for r in records], dtype=np.int8),
    }
    if source_code == PRIVATE_GOLD_SOURCE:
        out["submarket_id"] = np.asarray(
            [r[_R_SUB] for r in records], dtype=np.int8
        )
        out["price_toman"] = out["price"].copy()
        out["qty"] = np.asarray([r[_R_QTY] for r in records], dtype=np.float64)
        out["settlement_term"] = _string_array([r[_R_ST] for r in records])
        out["trade_form"] = _string_array([r[_R_TF] for r in records])
    elif source_code == USD_HERAT_SOURCE:
        out["price_toman"] = out["price"].copy()
        out["raw_price_toman"] = np.asarray(
            [r[_R_RAW] for r in records], dtype=np.float64
        )
        out["price_adjusted"] = np.asarray(
            [r[_R_ADJ] for r in records], dtype=np.uint8
        )
        out["tab_id"] = np.asarray([r[_R_TAB] for r in records], dtype=np.int8)
        out["settlement_term"] = _string_array([r[_R_ST] for r in records])
        out["trade_form"] = _string_array([r[_R_TF] for r in records])
        out["event_type"] = _string_array([r[_R_ETYPE] for r in records])
    elif source_code == WALLEX_SOURCE:
        out["price_toman"] = out["price"].copy()
        out["quote_kind"] = _string_array([r[_R_QKIND] for r in records])
    elif source_code in (BINANCE_PAXG_SOURCE, XAUUSD_SOURCE):
        out["price_usd"] = out["price"].copy()
        out["quote_kind"] = _string_array([r[_R_QKIND] for r in records])
    return out


def load_recent_offers(
    source_code: str,
    since_epoch: int,
    until_epoch: int | None = None,
    market_store_db: Path | str = DEFAULT_MARKET_STORE_DB,
    limit: int | None = 500000,
) -> dict[str, Any]:
    """Load market-store observations for one source strictly read-only.

    Queries use the indexed ``(source_code, available_at_utc)`` access path and
    filter to ``quality_state='ELIGIBLE'`` rows.  ``PRIVATE_GOLD_CHANNEL`` rows
    map into the exact lab tuple semantics ``(epoch_s, seq, submarket_id, side,
    price_toman, qty)`` with ``submarket_id`` ``0..6`` and side ``+1/-1``.
    ``USD_HERAT`` prices pass through causal per-book price normalization;
    ``WALLEX_PUBLIC_API`` / ``BINANCE_PAXG_PUBLIC_API`` map cleanly to
    structured numpy arrays.
    """

    code = str(source_code).strip()
    if not code:
        raise ValueError("source_code must be a non-empty string")
    since = int(since_epoch)
    until = None if until_epoch is None else int(until_epoch)
    lookback = HERAT_LOOKBACK_SECONDS if code == USD_HERAT_SOURCE else 0
    query_since = since - int(lookback)

    where = [
        "source_code = ?",
        "available_at_utc >= ?",
        "quality_state = 'ELIGIBLE'",
        "price_num IS NOT NULL",
    ]
    params: list[Any] = [code, _iso_utc(query_since)]
    if until is not None:
        where.append("available_at_utc <= ?")
        params.append(_iso_utc(until))
    if code == PRIVATE_GOLD_SOURCE:
        where.append("is_conditional = 0")
        where.append("price_unit = ?")
        params.append("TOMAN_PER_MESGHAL_750")

    sql = (
        "SELECT id, event_time_utc, available_at_utc, settlement_term, "
        "trade_form, event_type, side, price_num, quantity_num, attributes_json "
        "FROM market_observations WHERE "
        + " AND ".join(where)
        + " ORDER BY available_at_utc DESC, id DESC"
    )
    if limit is not None:
        lim = int(limit)
        if lim <= 0:
            raise ValueError("limit must be positive or None")
        sql += " LIMIT ?"
        params.append(lim)

    conn = _open_ro(market_store_db)
    try:
        rows = conn.execute(sql, params).fetchall()
    finally:
        conn.close()

    records: list[tuple[Any, ...]] = []
    for row in reversed(rows):
        rec = _parse_offer_row(row, code)
        if rec is not None:
            records.append(rec)
    records.sort(key=lambda r: (r[_R_EPOCH], r[_R_SEQ]))
    if code == USD_HERAT_SOURCE:
        records = _normalise_usd_herat_rows(records)

    filtered: list[tuple[Any, ...]] = []
    for rec in records:
        epoch = int(rec[_R_EPOCH])
        if epoch < since:
            continue
        if until is not None and epoch > until:
            continue
        if not _price_in_bounds(code, float(rec[_R_PRICE])):
            continue
        filtered.append(rec)
    return _build_offer_result(code, filtered)

# ---------------------------------------------------------------------------
# News Intel / Macro Calendar loaders
# ---------------------------------------------------------------------------
def _existing_tables(conn: sqlite3.Connection) -> set[str]:
    return {
        str(r[0])
        for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        ).fetchall()
    }


def _query_dicts(
    conn: sqlite3.Connection, sql: str, params: Sequence[Any] = ()
) -> list[dict[str, Any]]:
    cur = conn.execute(sql, params)
    columns = [d[0] for d in cur.description]
    rows: list[dict[str, Any]] = []
    for raw in cur.fetchall():
        if isinstance(raw, sqlite3.Row):
            rows.append({col: raw[col] for col in columns})
        else:
            rows.append(dict(zip(columns, raw)))
    return rows


def load_recent_news(
    since_epoch: int,
    until_epoch: int | None = None,
    news_db: Path | str = DEFAULT_NEWS_DB,
) -> dict[str, list[dict[str, Any]]]:
    """Load news raw items, clusters, and analyses from ``news_intel.sqlite3``.

    Connections are strictly read-only.  When ``until_epoch`` is provided the
    causal knowledge boundary is respected (``fetched_epoch`` / ``first_seen``
    / ``analyzed_epoch`` must not exceed it).
    """

    since = int(since_epoch)
    until = None if until_epoch is None else int(until_epoch)
    conn = _open_ro(news_db)
    try:
        tables = _existing_tables(conn)
        raw_items: list[dict[str, Any]] = []
        clusters: list[dict[str, Any]] = []
        analyses: list[dict[str, Any]] = []

        if "news_raw_items" in tables:
            raw_cols = {
                str(r[1])
                for r in conn.execute("PRAGMA table_info(news_raw_items)").fetchall()
            }
            sql = "SELECT * FROM news_raw_items WHERE published_epoch >= ?"
            params: list[Any] = [since]
            if "filter_status" in raw_cols:
                sql += " AND (filter_status IS NULL OR UPPER(filter_status) = 'KEPT')"
            if until is not None:
                sql += " AND published_epoch <= ? AND fetched_epoch <= ?"
                params.extend([until, until])
            sql += " ORDER BY published_epoch ASC, raw_id ASC"
            raw_items = _query_dicts(conn, sql, params)

        if "news_clusters" in tables:
            sql = "SELECT * FROM news_clusters WHERE published_epoch >= ?"
            params = [since]
            if until is not None:
                sql += " AND published_epoch <= ? AND first_seen_epoch <= ?"
                params.extend([until, until])
            sql += " ORDER BY published_epoch ASC, cluster_id ASC"
            clusters = _query_dicts(conn, sql, params)

        if "news_analyses" in tables:
            sql = "SELECT * FROM news_analyses WHERE analyzed_epoch >= ?"
            params = [since]
            if until is not None:
                sql += " AND analyzed_epoch <= ?"
                params.append(until)
            sql += " ORDER BY analyzed_epoch ASC, analysis_id ASC"
            analyses = _query_dicts(conn, sql, params)
    finally:
        conn.close()
    return {
        "raw_items": raw_items,
        "clusters": clusters,
        "analyses": analyses,
    }


def _mask_future_macro_event(ev: Mapping[str, Any], until_epoch: int) -> dict[str, Any]:
    out = dict(ev)
    ep = int(out.get("event_epoch") or 0)
    ia_ep_raw = out.get("initial_actual_epoch")
    ia_ep = int(ia_ep_raw) if ia_ep_raw is not None else None
    if ep > until_epoch or (ia_ep is not None and ia_ep > until_epoch):
        for field in (
            "initial_actual",
            "initial_actual_epoch",
            "revised_actual",
            "revised_actual_epoch",
            "surprise_abs",
            "surprise_z",
            "initial_surprise_z",
        ):
            if field in out:
                out[field] = None
        return out
    ra_ep_raw = out.get("revised_actual_epoch")
    if ra_ep_raw is not None and int(ra_ep_raw) > until_epoch:
        out["revised_actual"] = None
        out["revised_actual_epoch"] = None
        if "initial_surprise_z" in out and "surprise_z" in out:
            out["surprise_z"] = out.get("initial_surprise_z")
    return out


def load_recent_macro(
    since_epoch: int,
    until_epoch: int | None = None,
    macro_db: Path | str = DEFAULT_MACRO_CALENDAR_DB,
    *,
    include_upcoming_sec: int = 0,
) -> dict[str, Any]:
    """Load macro events, US equity watch snapshots, and meta key/values."""

    since = int(since_epoch)
    until = None if until_epoch is None else int(until_epoch)
    horizon_sec = max(0, int(include_upcoming_sec))
    conn = _open_ro(macro_db)
    try:
        tables = _existing_tables(conn)
        events: list[dict[str, Any]] = []
        watch: list[dict[str, Any]] = []
        meta: dict[str, Any] = {}

        if "macro_calendar_events" in tables:
            sql = "SELECT * FROM macro_calendar_events WHERE event_epoch >= ?"
            params: list[Any] = [since]
            if until is not None:
                sql += " AND event_epoch <= ?"
                params.append(until + horizon_sec)
            sql += " ORDER BY event_epoch ASC, event_id ASC"
            events = _query_dicts(conn, sql, params)
            if until is not None:
                events = [_mask_future_macro_event(ev, until) for ev in events]

        if "us_equity_watch_snapshots" in tables:
            sql = "SELECT * FROM us_equity_watch_snapshots WHERE ts_epoch >= ?"
            params = [since]
            if until is not None:
                sql += " AND ts_epoch <= ?"
                params.append(until)
            sql += " ORDER BY ts_epoch ASC, snapshot_id ASC"
            watch = _query_dicts(conn, sql, params)

        if "macro_calendar_meta" in tables:
            for row in conn.execute(
                "SELECT key, value FROM macro_calendar_meta ORDER BY key"
            ).fetchall():
                meta[str(row[0])] = row[1]
    finally:
        conn.close()
    return {
        "events": events,
        "us_equity_watch": watch,
        "meta": meta,
    }

# ---------------------------------------------------------------------------
# Cached Yahoo intermarket context (fail-open)
# ---------------------------------------------------------------------------
_YAHOO_FIELDS: tuple[str, ...] = (
    "open_epoch",
    "avail_epoch",
    "open",
    "high",
    "low",
    "close",
    "volume",
)


def _validate_yahoo_store(store: Mapping[str, Mapping[str, Any]]) -> bool:
    for key in YAHOO_KEYS:
        if key not in store:
            return False
        arrs = store[key]
        try:
            lengths = {int(np.asarray(arrs[f]).size) for f in _YAHOO_FIELDS}
            if len(lengths) != 1:
                return False
            n = next(iter(lengths))
            if n <= 0:
                return False
            for field in ("open", "high", "low", "close", "volume"):
                if not bool(np.isfinite(np.asarray(arrs[field], dtype=np.float64)).all()):
                    return False
        except (KeyError, TypeError, ValueError):
            return False
    return True


def _load_yahoo_npz(path: Path) -> dict[str, dict[str, np.ndarray]]:
    if not path.exists():
        return {}
    try:
        with np.load(path, allow_pickle=False) as data:
            files = set(data.files)
            store: dict[str, dict[str, np.ndarray]] = {}
            for key in YAHOO_KEYS:
                if not all(f"{key}_{f}" in files for f in _YAHOO_FIELDS):
                    return {}
                store[key] = {
                    "open_epoch": data[f"{key}_open_epoch"].astype(np.int64),
                    "avail_epoch": data[f"{key}_avail_epoch"].astype(np.int64),
                    "open": data[f"{key}_open"].astype(np.float64),
                    "high": data[f"{key}_high"].astype(np.float64),
                    "low": data[f"{key}_low"].astype(np.float64),
                    "close": data[f"{key}_close"].astype(np.float64),
                    "volume": data[f"{key}_volume"].astype(np.float64),
                }
    except Exception:  # fail-open on corrupt/missing/offline cache
        return {}
    return store if _validate_yahoo_store(store) else {}


def _copy_seed_to_cache(target: Path) -> dict[str, dict[str, np.ndarray]]:
    for seed in SEED_YAHOO_CACHE_PATHS:
        try:
            if seed.resolve() == target.resolve():
                continue
        except OSError:
            pass
        if not seed.exists():
            continue
        store = _load_yahoo_npz(seed)
        if not store:
            continue
        tmp = target.with_name(f".{target.name}.tmp-{os.getpid()}")
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(seed, tmp)
            os.replace(tmp, target)
        except OSError:
            try:
                tmp.unlink()
            except OSError:
                pass
            return store
        return store
    return {}


def _fetch_yahoo_symbol(sym: str) -> dict[str, np.ndarray]:
    url = (
        "https://query1.finance.yahoo.com/v8/finance/chart/"
        f"{urllib.parse.quote(sym)}?interval=1h&range=6mo"
    )
    req = urllib.request.Request(
        url, headers={"User-Agent": YAHOO_UA, "Accept": "application/json"}
    )
    payload = None
    last_err: Exception | None = None
    for _attempt in range(2):
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                payload = json.loads(resp.read().decode("utf-8"))
            break
        except Exception as exc:  # noqa: BLE001
            last_err = exc
    if payload is None:
        raise RuntimeError(f"Yahoo fetch failed for {sym}: {last_err}")
    result = payload["chart"]["result"][0]
    ts = np.asarray(result.get("timestamp") or [], dtype=np.int64)
    quote = result["indicators"]["quote"][0]
    op = np.asarray(quote.get("open") or [], dtype=np.float64)
    hi = np.asarray(quote.get("high") or [], dtype=np.float64)
    lo = np.asarray(quote.get("low") or [], dtype=np.float64)
    cl = np.asarray(quote.get("close") or [], dtype=np.float64)
    vo = np.asarray(quote.get("volume") or [], dtype=np.float64)
    n = min(ts.size, op.size, hi.size, lo.size, cl.size, vo.size)
    ts, op, hi, lo, cl, vo = (
        ts[:n], op[:n], hi[:n], lo[:n], cl[:n], vo[:n]
    )
    vol = np.where(np.isfinite(vo), vo, 0.0)
    import time

    now_ep = int(time.time())
    mask = (
        np.isfinite(op)
        & np.isfinite(hi)
        & np.isfinite(lo)
        & np.isfinite(cl)
        & (cl > 0.0)
        & (ts > 0)
        & ((ts + 3600) <= now_ep)
    )
    ts = ts[mask].astype(np.int64)
    op, hi, lo, cl, vol = op[mask], hi[mask], lo[mask], cl[mask], vol[mask]
    order = np.argsort(ts, kind="mergesort")
    ts = ts[order]
    return {
        "open_epoch": ts,
        "avail_epoch": ts + 3600,
        "open": op[order],
        "high": hi[order],
        "low": lo[order],
        "close": cl[order],
        "volume": vol[order],
    }

def _refresh_yahoo_cache(target: Path) -> dict[str, dict[str, np.ndarray]]:
    store: dict[str, dict[str, np.ndarray]] = {}
    save: dict[str, np.ndarray] = {}
    for key in YAHOO_KEYS:
        arrs = _fetch_yahoo_symbol(YAHOO_SYMBOLS[key])
        store[key] = arrs
        for field in _YAHOO_FIELDS:
            save[f"{key}_{field}"] = arrs[field]
    if not _validate_yahoo_store(store):
        raise RuntimeError("Yahoo intermarket payload validation failed")
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(f".{target.name}.tmp-{os.getpid()}")
    try:
        with open(tmp, "wb") as fh:
            np.savez_compressed(fh, **save)
        os.replace(tmp, target)
    except Exception:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise
    return store


def _yahoo_store_is_stale(
    path: Path, store: Mapping[str, Mapping[str, np.ndarray]], max_age_sec: int
) -> bool:
    import time
    from datetime import datetime, timezone

    now_ep = int(time.time())
    age = max(0, int(max_age_sec))
    try:
        mtime = int(path.stat().st_mtime)
    except OSError:
        return True
    latest_vals: list[int] = []
    for key in YAHOO_KEYS:
        arr = store.get(key, {}).get("avail_epoch")
        if arr is None or len(arr) == 0:
            return True
        latest_vals.append(int(np.max(arr)))
    if not latest_vals:
        return True
    latest = min(latest_vals)
    if latest <= 0:
        return True
    # Avoid 15-min weekend re-fetch loops when Yahoo stops emitting bars.
    from zoneinfo import ZoneInfo

    et = datetime.fromtimestamp(now_ep, tz=ZoneInfo("America/New_York"))
    wd = et.weekday()
    is_weekend = (wd == 5) or (wd == 4 and et.hour >= 17) or (wd == 6 and et.hour < 18)
    if is_weekend and (now_ep - mtime <= 6 * 3600):
        return False
    if now_ep - mtime > age:
        return True
    if (
        not is_weekend
        and (now_ep - mtime > 1800)
        and (now_ep - latest > max(age, 12 * 3600))
    ):
        return True
    return False


def load_cached_yahoo_intermarket(
    cache_dir: Path | str = DEFAULT_V33_CACHE_DIR,
    refresh: bool = False,
    *,
    max_age_sec: int | None = None,
) -> dict[str, dict[str, np.ndarray]]:
    """Fail-open loader for cached hourly Yahoo intermarket bars.

    Reads ``intermarket_yahoo_1h.npz`` from ``cache_dir``.  Missing/corrupt
    caches try a read-only seed copy; ``refresh=True`` (or stale cache when
    ``max_age_sec`` is set) attempts a network refresh and atomically writes
    the cache.  Any offline/network failure falls back to existing/seed data
    or returns ``{}`` without raising.
    """

    cache_path = Path(cache_dir) / YAHOO_CACHE_FILENAME
    should_refresh = bool(refresh)
    if not should_refresh and max_age_sec is not None:
        existing = _load_yahoo_npz(cache_path)
        if not existing or _yahoo_store_is_stale(cache_path, existing, int(max_age_sec)):
            should_refresh = True
        else:
            return existing
    if should_refresh:
        try:
            return _refresh_yahoo_cache(cache_path)
        except Exception:  # noqa: BLE001 - fail-open offline
            pass
    try:
        store = _load_yahoo_npz(cache_path)
        if store:
            return store
        return _copy_seed_to_cache(cache_path)
    except Exception:  # noqa: BLE001 - fail-open
        return {}

