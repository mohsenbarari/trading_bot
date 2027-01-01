"""Read-only Postgres archive cache & V4.0 1-minute OHLCV store builder.

Strictly read-only against upstream sources:
- Postgres ``market_archive``: opened with ``default_transaction_read_only=on`` and
  server-side cursors (``itersize=20_000``).
- ``herat-abshodeh-ohlcv.sqlite3``: opened ``?mode=ro``.
- ``market-store.sqlite``: opened ``?mode=ro``.

Outputs strictly under ``/srv/trading-bot/market-data/v4-brain/``:
- ``v4_ohlcv_1m.sqlite3`` — copies all existing series from ``herat-abshodeh-ohlcv.sqlite3``
  and backfills 4-month 1m candles for:
    - ``ABSHODEH_REVERSE_TOMORROW`` (from ``TOMORROW / PAPER_REVERSE``)
    - ``ABSHODEH_PHYSICAL_DAY_AFTER_TOMORROW`` (from ``DAY_AFTER_TOMORROW / PHYSICAL``)
- ``archive_cache/abshodeh_offers_4m.sqlite3`` — compact offer-by-offer archive for Phase 2 6D analysis
- ``archive_cache/herat_offers_4m.sqlite3`` — compact Herat offer-by-offer archive
"""

from __future__ import annotations

from contextlib import closing
from datetime import datetime, timezone
import math
import os
from pathlib import Path
import sqlite3
import subprocess
import time
import urllib.parse
from typing import Any, Iterator, Mapping

from .contracts import (
    DEFAULT_MARKET_STORE_DB,
    DEFAULT_SOURCE_OHLCV_DB,
    HERAT_TYPO_HI,
    HERAT_TYPO_LO,
    SERIES_ABSHODEH_PHYSICAL_DAT,
    SERIES_ABSHODEH_REVERSE_TOMORROW,
    V4_ARCHIVE_CACHE_DIR,
    V4_OHLCV_DB,
    is_valid_price,
)
from .offer_engine import HeratTypoScrubber


def _ro_uri(path: Path | str) -> str:
    return f"file:{urllib.parse.quote(str(Path(path).resolve()), safe='/:')}?mode=ro"

DEFAULT_POSTGRES_HOST = "127.0.0.1"
DEFAULT_POSTGRES_PORT = "5432"
DEFAULT_POSTGRES_DB = "market_archive"
DEFAULT_POSTGRES_USER = "market_data"
DEFAULT_PASSWORD_FILE = "/srv/trading-bot/secure/market-data/postgres-password"
MARKET_DB_CONTAINER = "market-private-pipeline-primary-market-database-1"
SERVER_SIDE_ITERSIZE = 20_000

V4_OHLCV_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS minute_bars (
    series_code TEXT NOT NULL,
    bar_epoch INTEGER NOT NULL,
    open REAL NOT NULL,
    high REAL NOT NULL,
    low REAL NOT NULL,
    close REAL NOT NULL,
    tick_count INTEGER NOT NULL,
    trade_count INTEGER NOT NULL DEFAULT 0,
    buy_count INTEGER NOT NULL DEFAULT 0,
    sell_count INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (series_code, bar_epoch)
);
CREATE TABLE IF NOT EXISTS v4_ohlcv_meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_v4_mb_epoch ON minute_bars(bar_epoch);
"""

OFFER_CACHE_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS abshodeh_offers (
    occurred_epoch INTEGER NOT NULL,
    settlement TEXT NOT NULL,
    trade_form TEXT NOT NULL,
    side TEXT NOT NULL,
    price_toman REAL NOT NULL,
    quantity REAL,
    is_scrubbed INTEGER NOT NULL DEFAULT 0,
    condition_tag TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_ab_off_ep ON abshodeh_offers(occurred_epoch);
CREATE INDEX IF NOT EXISTS idx_ab_off_sf ON abshodeh_offers(settlement, trade_form, occurred_epoch);

CREATE TABLE IF NOT EXISTS cache_meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""

HERAT_CACHE_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS herat_offers (
    occurred_epoch INTEGER NOT NULL,
    event_type TEXT NOT NULL,
    settlement TEXT NOT NULL,
    trade_form TEXT NOT NULL,
    side TEXT NOT NULL,
    price_toman REAL NOT NULL,
    quantity REAL
);
CREATE INDEX IF NOT EXISTS idx_hr_off_ep ON herat_offers(occurred_epoch);

CREATE TABLE IF NOT EXISTS cache_meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""


def resolve_postgres_host(env: Mapping[str, str] | None = None) -> str:
    """Resolve Postgres container IP from env or docker inspect."""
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
                "{{range .NetworkSettings.Networks}}{{.IPAddress}} {{end}}",
                MARKET_DB_CONTAINER,
            ],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return DEFAULT_POSTGRES_HOST
    addr_raw = (probe.stdout or "").strip()
    if probe.returncode == 0 and addr_raw:
        # Handle multi-network Docker containers safely (first IP only)
        parts = [p for p in addr_raw.split() if p]
        if parts:
            # Handle unspaced concatenation of IPv4 addresses if template had no delimiter
            tok = parts[0]
            import re as _re
            m = _re.match(r"(\d{1,3}(?:\.\d{1,3}){3})", tok)
            return m.group(1) if m else tok
    return DEFAULT_POSTGRES_HOST


def load_market_password(path: Path | str | None = None) -> str:
    """Read Postgres password from root-only file (never printed/logged)."""
    secret_path = Path(
        path or os.environ.get("MARKET_POSTGRES_PASSWORD_FILE") or DEFAULT_PASSWORD_FILE
    )
    try:
        secret = secret_path.read_text(encoding="utf-8").strip()
    except OSError as exc:
        raise RuntimeError(f"Postgres password file unreadable: {secret_path}") from exc
    if not secret:
        raise RuntimeError(f"Postgres password file is empty: {secret_path}")
    return secret


def connect_postgres_readonly(
    *,
    password_file: Path | str | None = None,
    application_name: str = "v4-brain-ro",
) -> Any:
    """Open a strictly read-only psycopg2 connection to ``market_archive``."""
    import psycopg2

    con = psycopg2.connect(
        host=resolve_postgres_host(),
        port=os.environ.get("MARKET_POSTGRES_PORT", DEFAULT_POSTGRES_PORT),
        dbname=os.environ.get("MARKET_POSTGRES_DB", DEFAULT_POSTGRES_DB),
        user=os.environ.get("MARKET_POSTGRES_USER", DEFAULT_POSTGRES_USER),
        password=load_market_password(password_file),
        connect_timeout=20,
        application_name=application_name,
        options="-c default_transaction_read_only=on",
    )
    con.set_session(readonly=True, autocommit=False)
    return con


def _canonical_abshodeh_price(raw_val: Any) -> float | None:
    try:
        p = float(raw_val)
    except (TypeError, ValueError):
        return None
    if p <= 0.0:
        return None
    # Handle occasional project-unit values (thousands of toman) vs full toman
    # Narrowed to >=50,000 to avoid mistaking stray low-value USD/qty figures for Abshodeh.
    if 50_000.0 <= p <= 300_000.0:
        p *= 1_000.0
    if not is_valid_price("ABSHODEH", p):
        return None
    return p


def _canonical_herat_price(raw_val: Any) -> float | None:
    try:
        p = float(raw_val)
    except (TypeError, ValueError):
        return None
    if not is_valid_price("HERAT", p):
        return None
    return p


def _epoch_from_dt(val: Any) -> int:
    if isinstance(val, datetime):
        if val.tzinfo is None:
            val = val.replace(tzinfo=timezone.utc)
        return int(val.timestamp())
    if isinstance(val, (int, float)):
        return int(val)
    text = str(val).replace("Z", "+00:00")
    dt = datetime.fromisoformat(text)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return int(dt.timestamp())


def aggregate_ticks_to_1m_bars(
    ticks: Iterator[tuple[int, str, float]] | list[tuple[int, str, float]],
    *,
    series_code: str,
) -> list[tuple[str, int, float, float, float, float, int, int, int, int]]:
    """Aggregate sorted or unsorted ``(epoch_sec, side, price)`` ticks into 1m OHLC bars."""
    buckets: dict[int, list[tuple[int, str, float]]] = {}
    for ep, side, price in ticks:
        bar_ep = (int(ep) // 60) * 60
        buckets.setdefault(bar_ep, []).append((int(ep), str(side or "").upper(), float(price)))

    out: list[tuple[str, int, float, float, float, float, int, int, int, int]] = []
    for bar_ep in sorted(buckets):
        items = sorted(buckets[bar_ep], key=lambda x: x[0])
        prices = [x[2] for x in items]
        buys = sum(1 for x in items if x[1] == "BUY")
        sells = sum(1 for x in items if x[1] == "SELL")
        out.append(
            (
                series_code,
                bar_ep,
                prices[0],
                max(prices),
                min(prices),
                prices[-1],
                len(items),
                0,
                buys,
                sells,
            )
        )
    return out


def _is_valid_ohlcv_row(row: tuple[Any, ...], closed_cutoff_open: int) -> bool:
    import math as _math

    sc, ep, o, h, l, c = row[0], row[1], row[2], row[3], row[4], row[5]
    try:
        ep_i = int(ep)
        of, hf, lf, cf = float(o), float(h), float(l), float(c)
    except (TypeError, ValueError):
        return False
    if ep_i <= 0 or (ep_i % 60) != 0 or ep_i > closed_cutoff_open:
        return False
    if not (_math.isfinite(of) and _math.isfinite(hf) and _math.isfinite(lf) and _math.isfinite(cf)):
        return False
    if hf < max(of, cf) or lf > min(of, cf) or min(of, hf, lf, cf) <= 0.0:
        return False
    sc_u = str(sc).upper()
    if "HERAT" in sc_u:
        asset = "HERAT"
    elif "USDT" in sc_u:
        asset = "USDT_IRT"
    elif "XAU" in sc_u or "PAXG" in sc_u:
        asset = "XAU"
    else:
        asset = "ABSHODEH"
    return (
        is_valid_price(asset, of)
        and is_valid_price(asset, hf)
        and is_valid_price(asset, lf)
        and is_valid_price(asset, cf)
    )


def _read_source_watermarks(scon: sqlite3.Connection) -> tuple[bool, dict[str, int]]:
    """Read upstream ``sync_watermarks`` table if present.

    Returns ``(table_exists, {source_name: last_epoch})``. Never fails open on SQLite errors
    when the table exists (returns ``(True, {})`` on read errors).
    """
    try:
        tbl = scon.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='sync_watermarks'"
        ).fetchone()
    except sqlite3.Error:
        return True, {}
    if tbl is None:
        return False, {}
    try:
        out: dict[str, int] = {}
        for row in scon.execute("SELECT source_name, last_epoch FROM sync_watermarks").fetchall():
            if row and row[0] is not None and row[1] is not None:
                out[str(row[0]).strip()] = int(row[1])
        return True, out
    except sqlite3.Error:
        return True, {}


def _source_series_closed_cutoff_open(
    scon: sqlite3.Connection,
    series_code: str,
    now_ep: int,
    *,
    watermarks: tuple[bool, dict[str, int]] | None = None,
) -> int:
    """Return max closed bar_open epoch capped by upstream snapshot sync_watermarks.

    - ``ABSHODEH_*`` uses ``max(pg_live_gold, pg_scrubbed_gold)`` (and never falls back
      to ``pg_herat_and_companions``).
    - Non-``ABSHODEH_*`` (``HERAT_*``, ``XAUUSD``, ``USDT_IRT``) uses ``pg_herat_and_companions``
      (never falls back to stale ``pg_scrubbed_gold``).
    - If ``sync_watermarks`` table exists but the required watermark is missing/0/unreadable,
      returns ``-1`` (fail-closed: copy 0 bars rather than admitting partial frontier bars).
    - If ``sync_watermarks`` table does not exist at all, uses ``((now_ep // 60) * 60) - 60``.
    """
    has_table, wm_map = watermarks if watermarks is not None else _read_source_watermarks(scon)
    if not has_table:
        return ((int(now_ep) // 60) * 60) - 60
    sc_u = str(series_code).strip().upper()
    if sc_u.startswith("ABSHODEH_"):
        wm_ep = max(int(wm_map.get("pg_live_gold") or 0), int(wm_map.get("pg_scrubbed_gold") or 0))
    else:
        wm_ep = int(wm_map.get("pg_herat_and_companions") or 0)
    if wm_ep <= 0:
        return -1
    eff_now = min(int(now_ep), wm_ep)
    return ((eff_now // 60) * 60) - 60


def copy_base_ohlcv_store(
    *,
    source_db: Path | str = DEFAULT_SOURCE_OHLCV_DB,
    target_db: Path | str = V4_OHLCV_DB,
    now_epoch: int | None = None,
) -> dict[str, int]:
    """Copy all closed 1m series from ``herat-abshodeh-ohlcv.sqlite3`` (read-only) into V4 store."""
    src = Path(source_db)
    dst = Path(target_db)
    dst.parent.mkdir(parents=True, exist_ok=True)
    now_ep = int(now_epoch if now_epoch is not None else time.time())
    scon = sqlite3.connect(_ro_uri(src), uri=True, timeout=30.0)
    dcon = sqlite3.connect(str(dst), timeout=30.0)
    try:
        dcon.execute("PRAGMA busy_timeout=30000")
        dcon.execute("PRAGMA journal_mode=WAL")
        dcon.execute("PRAGMA synchronous=NORMAL")
        dcon.executescript(V4_OHLCV_SCHEMA_SQL)
        watermarks = _read_source_watermarks(scon)
        counts: dict[str, int] = {}
        series_list = [r[0] for r in scon.execute("SELECT DISTINCT series_code FROM minute_bars ORDER BY series_code")]
        for sc in series_list:
            sc_cutoff = _source_series_closed_cutoff_open(scon, sc, now_ep, watermarks=watermarks)
            cur = scon.execute(
                """
                SELECT series_code, bar_epoch, open, high, low, close,
                       tick_count, trade_count, buy_count, sell_count
                FROM minute_bars WHERE series_code = ? AND bar_epoch <= ? ORDER BY bar_epoch ASC
                """,
                (sc, sc_cutoff),
            )
            batch = cur.fetchmany(25_000)
            total = 0
            while batch:
                valid = [r for r in batch if _is_valid_ohlcv_row(r, sc_cutoff)]
                if valid:
                    dcon.executemany(
                        "INSERT OR REPLACE INTO minute_bars VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        valid,
                    )
                    total += len(valid)
                batch = cur.fetchmany(25_000)
            counts[sc] = total
        dcon.execute(
            "INSERT OR REPLACE INTO v4_ohlcv_meta VALUES ('base_copy_epoch', ?)",
            (str(int(time.time())),),
        )
        dcon.commit()
        return counts
    finally:
        scon.close()
        dcon.close()


def purge_herat_offer_typos(
    *,
    cache_db: Path | str = V4_ARCHIVE_CACHE_DIR / "herat_offers_4m.sqlite3",
    ohlcv_db: Path | str = V4_OHLCV_DB,
) -> int:
    """Causally remove dropped-digit Herat offer prints using the shared ``HeratTypoScrubber``."""
    cp = Path(cache_db)
    if not cp.exists():
        return 0
    anchor_px: float | None = None
    op = Path(ohlcv_db)
    if op.exists():
        with closing(sqlite3.connect(_ro_uri(op), uri=True, timeout=30.0)) as ocon:
            ar = ocon.execute(
                "SELECT close FROM minute_bars WHERE series_code = 'HERAT_PAPER_TOMORROW' AND close > 0 ORDER BY bar_epoch ASC LIMIT 1"
            ).fetchone()
            if ar and ar[0] is not None:
                anchor_px = float(ar[0])

    scrubber = HeratTypoScrubber(lo=HERAT_TYPO_LO, hi=HERAT_TYPO_HI)
    if anchor_px is not None:
        scrubber.last_session_med = anchor_px

    con = sqlite3.connect(str(cp), timeout=30.0)
    try:
        con.execute("PRAGMA busy_timeout=30000")
        rows_o = con.execute(
            "SELECT rowid, occurred_epoch, price_toman FROM herat_offers ORDER BY occurred_epoch ASC, rowid ASC"
        ).fetchall()
        bad_ids: list[tuple[int,]] = []
        for rid, ep_v, px_v in rows_o:
            try:
                ep_i = int(ep_v)
                px = float(px_v)
            except (TypeError, ValueError):
                bad_ids.append((int(rid),))
                continue
            if not scrubber.accept(ep_i, px):
                bad_ids.append((int(rid),))
        if bad_ids:
            con.executemany("DELETE FROM herat_offers WHERE rowid = ?", bad_ids)
            con.commit()
        return len(bad_ids)
    finally:
        con.close()


def backfill_missing_abshodeh_series_and_caches(
    *,
    since_epoch: int,
    target_ohlcv_db: Path | str = V4_OHLCV_DB,
    cache_dir: Path | str = V4_ARCHIVE_CACHE_DIR,
    export_abshodeh_offers: bool = True,
    export_herat_offers: bool = True,
    pg_conn: Any | None = None,
    now_epoch: int | None = None,
    herat_since_epoch: int | None = None,
    rev_dat_since_epoch: int | None = None,
) -> dict[str, Any]:
    """Stream Postgres archive read-only with strict closed-bar cutoff & per-target watermarks."""
    owns_pg = pg_conn is None
    con = pg_conn if pg_conn is not None else connect_postgres_readonly(application_name="v4-brain-backfill")
    cdir = Path(cache_dir)
    cdir.mkdir(parents=True, exist_ok=True)
    ohlcv_path = Path(target_ohlcv_db)
    ohlcv_path.parent.mkdir(parents=True, exist_ok=True)

    now_ep = int(now_epoch if now_epoch is not None else time.time())
    closed_cutoff_open = ((now_ep // 60) * 60) - 60  # max bar_open whose close <= now_ep
    aligned_since = (int(since_epoch) // 60) * 60
    rd_since = (int(rev_dat_since_epoch) // 60) * 60 if rev_dat_since_epoch is not None else aligned_since
    ab_stream_since = min(aligned_since, rd_since)
    hr_since = (int(herat_since_epoch) // 60) * 60 if herat_since_epoch is not None else aligned_since
    rev_ticks: list[tuple[int, str, float]] = []
    dat_ticks: list[tuple[int, str, float]] = []
    ab_rows_written = 0
    hr_rows_written = 0

    try:
        # 1. Stream private_gold_offers joined with market_facts in [ab_stream_since, now_ep]
        #    Decouple abshodeh_offers DELETE/INSERT (aligned_since) from rd_since!
        ab_db_path = cdir / "abshodeh_offers_4m.sqlite3"
        ab_con: sqlite3.Connection | None = None
        cur = None
        try:
            if export_abshodeh_offers:
                ab_con = sqlite3.connect(str(ab_db_path), timeout=30.0)
                ab_con.execute("PRAGMA busy_timeout=30000")
                ab_con.execute("PRAGMA journal_mode=WAL")
                ab_con.execute("PRAGMA synchronous=NORMAL")
                ab_con.executescript(OFFER_CACHE_SCHEMA_SQL)
                ab_con.execute(
                    "DELETE FROM abshodeh_offers WHERE occurred_epoch >= ? AND occurred_epoch < ?",
                    (int(aligned_since), int(now_ep)),
                )

            cur = con.cursor(name="v4_abshodeh_stream")
            cur.itersize = SERVER_SIDE_ITERSIZE
            cur.execute(
                """
                SELECT mf.occurred_at_utc, pgo.settlement, pgo.trade_form, pgo.side,
                       pgo.offered_price, pgo.offered_quantity
                FROM market_data.market_facts AS mf
                JOIN market_data.private_gold_offers AS pgo ON pgo.fact_id = mf.fact_id
                LEFT JOIN market_data.private_gold_scrubbed_offers AS pgs ON pgs.fact_id = mf.fact_id
                WHERE mf.quality_state = 'ELIGIBLE'
                  AND NOT ('CONDITIONAL_MARKET_FACT' = ANY(COALESCE(mf.quality_reason_codes, ARRAY[]::text[])))
                  AND COALESCE(pgs.is_ml_spot_eligible, TRUE)
                  AND mf.occurred_at_utc >= to_timestamp(%s::double precision)
                  AND mf.occurred_at_utc < to_timestamp(%s::double precision)
                ORDER BY mf.occurred_at_utc ASC
                """,
                (float(ab_stream_since), float(now_ep)),
            )
            ab_scrubber = HeratTypoScrubber(lo=0.75, hi=1.30)
            ab_seed_rows: list[tuple[int, float]] = []
            ab_anchor_px: float | None = None
            if ab_con is not None:
                try:
                    ab_seed_rows = [
                        (int(r[0]), float(r[1]))
                        for r in ab_con.execute(
                            "SELECT occurred_epoch, price_toman FROM abshodeh_offers WHERE occurred_epoch < ? AND price_toman > 0 ORDER BY occurred_epoch DESC LIMIT 50",
                            (int(rd_since),),
                        ).fetchall()
                    ]
                except sqlite3.Error:
                    ab_seed_rows = []
            if len(ab_seed_rows) < 5 and Path(target_ohlcv_db).exists():
                try:
                    with closing(sqlite3.connect(_ro_uri(Path(target_ohlcv_db)), uri=True, timeout=10.0)) as otmp:
                        arow = otmp.execute(
                            "SELECT close FROM minute_bars WHERE series_code = 'ABSHODEH_PAPER_TOMORROW' AND bar_epoch < ? AND close > 0 ORDER BY bar_epoch DESC LIMIT 1",
                            (int(rd_since),),
                        ).fetchone()
                        if arow and arow[0] is not None:
                            ab_anchor_px = float(arow[0])
                except sqlite3.Error:
                    ab_anchor_px = None
            ab_scrubber.seed_from_session(ab_seed_rows, fallback_anchor_px=ab_anchor_px)
            batch_rows: list[tuple[int, str, str, str, float, float | None, int, str]] = []
            for occurred_at, settlement, trade_form, side, price_raw, qty_raw in cur:
                price = _canonical_abshodeh_price(price_raw)
                if price is None:
                    continue
                ep = _epoch_from_dt(occurred_at)
                st = str(settlement or "").strip().upper()
                tf = str(trade_form or "").strip().upper()
                sd = str(side or "").strip().upper()
                try:
                    _qf = float(qty_raw) if qty_raw is not None else None
                    qty = _qf if (_qf is not None and math.isfinite(_qf)) else None
                except (TypeError, ValueError):
                    qty = None

                if ep >= rd_since and ((tf == "PAPER_REVERSE" and st == "TOMORROW") or (tf == "PHYSICAL" and st == "DAY_AFTER_TOMORROW")):
                    if ab_scrubber.accept(ep, price):
                        if tf == "PAPER_REVERSE" and st == "TOMORROW":
                            rev_ticks.append((ep, sd, price))
                        else:
                            dat_ticks.append((ep, sd, price))

                if ab_con is not None and ep >= aligned_since:
                    batch_rows.append((ep, st, tf, sd, price, qty, 0, ""))
                    if len(batch_rows) >= 20_000:
                        ab_con.executemany(
                            "INSERT INTO abshodeh_offers VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                            batch_rows,
                        )
                        ab_rows_written += len(batch_rows)
                        batch_rows.clear()
            if ab_con is not None:
                if batch_rows:
                    ab_con.executemany(
                        "INSERT INTO abshodeh_offers VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                        batch_rows,
                    )
                    ab_rows_written += len(batch_rows)
                    batch_rows.clear()
                min_row = ab_con.execute("SELECT MIN(occurred_epoch) FROM abshodeh_offers").fetchone()
                keep_since = int(min_row[0]) if (min_row and min_row[0] is not None) else int(aligned_since)
                ab_con.execute(
                    "INSERT OR REPLACE INTO cache_meta VALUES ('since_epoch', ?)",
                    (str(keep_since),),
                )
                ab_con.execute(
                    "INSERT OR REPLACE INTO cache_meta VALUES ('built_epoch', ?)",
                    (str(int(time.time())),),
                )
                ab_con.commit()
        except Exception:
            if ab_con is not None:
                try:
                    ab_con.rollback()
                except Exception:
                    pass
            raise
        finally:
            if cur is not None:
                try:
                    cur.close()
                except Exception:
                    pass
            if ab_con is not None:
                ab_con.close()

        # 2. Write ONLY strictly closed 1m candles (bar_epoch <= closed_cutoff_open)
        rev_bars = [
            b for b in aggregate_ticks_to_1m_bars(rev_ticks, series_code=SERIES_ABSHODEH_REVERSE_TOMORROW)
            if int(b[1]) <= closed_cutoff_open
        ]
        dat_bars = [
            b for b in aggregate_ticks_to_1m_bars(dat_ticks, series_code=SERIES_ABSHODEH_PHYSICAL_DAT)
            if int(b[1]) <= closed_cutoff_open
        ]
        ocon = sqlite3.connect(str(ohlcv_path), timeout=30.0)
        try:
            ocon.execute("PRAGMA busy_timeout=30000")
            ocon.execute("PRAGMA journal_mode=WAL")
            ocon.execute("PRAGMA synchronous=NORMAL")
            ocon.executescript(V4_OHLCV_SCHEMA_SQL)
            if rev_bars:
                ocon.executemany(
                    "INSERT OR REPLACE INTO minute_bars VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    rev_bars,
                )
            if dat_bars:
                ocon.executemany(
                    "INSERT OR REPLACE INTO minute_bars VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    dat_bars,
                )
            prev_rd_row = ocon.execute(
                "SELECT value FROM v4_ohlcv_meta WHERE key = 'reverse_dat_built_epoch'"
            ).fetchone()
            keep_rd_ep = int(now_ep)
            if prev_rd_row and prev_rd_row[0] is not None:
                try:
                    keep_rd_ep = max(int(prev_rd_row[0]), keep_rd_ep)
                except (TypeError, ValueError):
                    pass
            ocon.execute(
                "INSERT OR REPLACE INTO v4_ohlcv_meta VALUES ('reverse_dat_built_epoch', ?)",
                (str(keep_rd_ep),),
            )
            ocon.commit()
        finally:
            ocon.close()

        # 3. Export compact Herat offers cache (with independent hr_since watermark & seeded typo scrubber)
        hr_db_path = cdir / "herat_offers_4m.sqlite3"
        if export_herat_offers:
            hr_anchor_px: float | None = None
            if ohlcv_path.exists():
                try:
                    with closing(sqlite3.connect(_ro_uri(ohlcv_path), uri=True, timeout=15.0)) as _ocon:
                        _ar = _ocon.execute(
                            """
                            SELECT close FROM minute_bars
                            WHERE series_code = 'HERAT_PAPER_TOMORROW' AND bar_epoch < ? AND close > 0
                            ORDER BY bar_epoch DESC LIMIT 1
                            """,
                            (int(hr_since),),
                        ).fetchone()
                        if _ar is not None and _ar[0] is not None:
                            hr_anchor_px = float(_ar[0])
                except sqlite3.Error:
                    hr_anchor_px = None
            hr_con = sqlite3.connect(str(hr_db_path), timeout=30.0)
            hcur = None
            try:
                hr_con.execute("PRAGMA busy_timeout=30000")
                hr_con.execute("PRAGMA journal_mode=WAL")
                hr_con.execute("PRAGMA synchronous=NORMAL")
                hr_con.executescript(HERAT_CACHE_SCHEMA_SQL)
                seed_rows = hr_con.execute(
                    "SELECT occurred_epoch, price_toman FROM herat_offers WHERE occurred_epoch < ? AND price_toman > 0 ORDER BY occurred_epoch DESC LIMIT 50",
                    (int(hr_since),),
                ).fetchall()
                hr_scrubber = HeratTypoScrubber(lo=HERAT_TYPO_LO, hi=HERAT_TYPO_HI)
                hr_scrubber.seed_from_session(seed_rows, fallback_anchor_px=hr_anchor_px)
                hr_con.execute(
                    "DELETE FROM herat_offers WHERE occurred_epoch >= ? AND occurred_epoch < ?",
                    (int(hr_since), int(now_ep)),
                )
                hcur = con.cursor(name="v4_herat_stream")
                hcur.itersize = SERVER_SIDE_ITERSIZE
                hcur.execute(
                    """
                    SELECT occurred_at_utc, payload
                    FROM market_data.market_facts
                    WHERE source_code = 'USD_HERAT'
                      AND quality_state = 'ELIGIBLE'
                      AND occurred_at_utc >= to_timestamp(%s::double precision)
                      AND occurred_at_utc < to_timestamp(%s::double precision)
                    ORDER BY occurred_at_utc ASC
                    """,
                    (float(hr_since), float(now_ep)),
                )
                hbatch: list[tuple[int, str, str, str, str, float, float | None]] = []
                for occurred_at, payload in hcur:
                    if not isinstance(payload, dict):
                        continue
                    price = _canonical_herat_price(payload.get("price_value"))
                    if price is None or not math.isfinite(price) or price <= 0.0:
                        continue
                    ep = _epoch_from_dt(occurred_at)
                    if not hr_scrubber.accept(ep, price):
                        continue
                    qv = payload.get("quantity_value")
                    try:
                        _qf = float(qv) if qv is not None else None
                        qty = _qf if (_qf is not None and math.isfinite(_qf)) else None
                    except (TypeError, ValueError):
                        qty = None
                    hbatch.append(
                        (
                            ep,
                            str(payload.get("event_type") or "").strip().upper(),
                            str(payload.get("settlement") or "UNKNOWN").strip().upper(),
                            str(payload.get("trade_form") or "UNKNOWN").strip().upper(),
                            str(payload.get("side") or "MID").strip().upper(),
                            price,
                            qty,
                        )
                    )
                    if len(hbatch) >= 20_000:
                        hr_con.executemany(
                            "INSERT INTO herat_offers VALUES (?, ?, ?, ?, ?, ?, ?)",
                            hbatch,
                        )
                        hr_rows_written += len(hbatch)
                        hbatch.clear()
                if hbatch:
                    hr_con.executemany(
                        "INSERT INTO herat_offers VALUES (?, ?, ?, ?, ?, ?, ?)",
                        hbatch,
                    )
                    hr_rows_written += len(hbatch)
                    hbatch.clear()
                min_hr_row = hr_con.execute("SELECT MIN(occurred_epoch) FROM herat_offers").fetchone()
                keep_hr_since = int(min_hr_row[0]) if (min_hr_row and min_hr_row[0] is not None) else int(hr_since)
                hr_con.execute(
                    "INSERT OR REPLACE INTO cache_meta VALUES ('since_epoch', ?)",
                    (str(keep_hr_since),),
                )
                hr_con.commit()
            except Exception:
                try:
                    hr_con.rollback()
                except Exception:
                    pass
                raise
            finally:
                if hcur is not None:
                    try:
                        hcur.close()
                    except Exception:
                        pass
                hr_con.close()

        return {
            "since_epoch": int(since_epoch),
            "reverse_ticks": len(rev_ticks),
            "reverse_1m_bars": len(rev_bars),
            "dat_ticks": len(dat_ticks),
            "dat_1m_bars": len(dat_bars),
            "abshodeh_offers_cached": ab_rows_written,
            "herat_offers_cached": hr_rows_written,
            "ohlcv_db": str(ohlcv_path),
            "cache_dir": str(cdir),
        }
    finally:
        if owns_pg:
            con.close()


def read_hot_market_observations(
    *,
    source_code: str,
    since_iso_utc: str,
    market_store_db: Path | str = DEFAULT_MARKET_STORE_DB,
    limit: int = 10_000,
) -> list[dict[str, Any]]:
    """Fast strictly read-only reader for the hot 10-day ``market-store.sqlite``."""
    path = Path(market_store_db)
    con = sqlite3.connect(_ro_uri(path), uri=True, timeout=15.0)
    con.row_factory = sqlite3.Row
    try:
        rows = con.execute(
            """
            SELECT event_time_utc, tehran_date, tehran_weekday, trade_form,
                   settlement_term, side, quantity_num, price_num, instrument
            FROM market_observations
            WHERE source_code = ?
              AND event_time_utc >= ?
              AND quality_state = 'ELIGIBLE'
              AND is_conditional = 0
            ORDER BY event_time_utc DESC
            LIMIT ?
            """,
            (str(source_code), str(since_iso_utc), int(limit)),
        ).fetchall()
        return [dict(r) for r in reversed(rows)]
    finally:
        con.close()


def sync_base_ohlcv_incremental(
    *,
    source_db: Path | str = DEFAULT_SOURCE_OHLCV_DB,
    target_db: Path | str = V4_OHLCV_DB,
    now_epoch: int | None = None,
    overlap_sec: int = 600,
) -> dict[str, int]:
    """Incrementally copy ONLY newly closed 1m bars (``bar_epoch + 60 <= min(now_epoch, src_watermark)``)."""
    src = Path(source_db)
    dst = Path(target_db)
    if not src.exists():
        raise FileNotFoundError(f"Upstream OHLCV store missing: {src}")
    now_ep = int(now_epoch if now_epoch is not None else time.time())

    dst.parent.mkdir(parents=True, exist_ok=True)
    scon = sqlite3.connect(_ro_uri(src), uri=True, timeout=30.0)
    dcon = sqlite3.connect(str(dst), timeout=30.0, isolation_level=None)
    try:
        dcon.execute("PRAGMA busy_timeout=30000")
        dcon.execute("PRAGMA journal_mode=WAL")
        dcon.execute("PRAGMA synchronous=NORMAL")
        dcon.executescript(V4_OHLCV_SCHEMA_SQL)
        dcon.execute("BEGIN IMMEDIATE")
        watermarks = _read_source_watermarks(scon)
        added: dict[str, int] = {}
        series_list = [r[0] for r in scon.execute("SELECT DISTINCT series_code FROM minute_bars ORDER BY series_code")]
        for sc in series_list:
            sc_cutoff = _source_series_closed_cutoff_open(scon, sc, now_ep, watermarks=watermarks)
            row = dcon.execute("SELECT MAX(bar_epoch) FROM minute_bars WHERE series_code = ?", (sc,)).fetchone()
            since_ep = max(0, (int(row[0]) - int(overlap_sec)) if (row and row[0] is not None) else 0)
            since_ep = (since_ep // 60) * 60
            rows = scon.execute(
                """
                SELECT series_code, bar_epoch, open, high, low, close,
                       tick_count, trade_count, buy_count, sell_count
                FROM minute_bars
                WHERE series_code = ? AND bar_epoch >= ? AND bar_epoch <= ?
                ORDER BY bar_epoch ASC
                """,
                (sc, since_ep, sc_cutoff),
            ).fetchall()
            if rows:
                valid_rows = [r for r in rows if _is_valid_ohlcv_row(r, sc_cutoff)]
                if valid_rows:
                    dcon.executemany(
                        "INSERT OR REPLACE INTO minute_bars VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        valid_rows,
                    )
                added[sc] = len(valid_rows)
            else:
                added[sc] = 0
        dcon.execute(
            "INSERT OR REPLACE INTO v4_ohlcv_meta VALUES ('incremental_sync_epoch', ?)",
            (str(now_ep),),
        )
        dcon.commit()
        return added
    finally:
        scon.close()
        dcon.close()


def sync_v4_live_feeds(
    *,
    data_dir: Path | str | None = None,
    ohlcv_db: Path | str = V4_OHLCV_DB,
    source_ohlcv_db: Path | str = DEFAULT_SOURCE_OHLCV_DB,
    intermarket_db: Path | str | None = None,
    xau_inst_db: Path | str | None = None,
    now_epoch: int | None = None,
    sync_postgres: bool = True,
    sync_yahoo: bool = True,
    sync_twelvedata: bool = False,
) -> dict[str, Any]:
    """Fail-open incremental refresh of all V4 local caches before live inference."""
    from .contracts import V4_DATA_DIR, V4_INTERMARKET_DB, V4_XAU_INSTITUTIONAL_DB

    root = Path(data_dir) if data_dir is not None else Path(ohlcv_db).parent
    cdir = root / "archive_cache"
    im_db = Path(intermarket_db) if intermarket_db is not None else (root / "intermarket_v4_1h.sqlite3")
    xau_db = Path(xau_inst_db) if xau_inst_db is not None else (root / "xau_institutional_ohlcv.sqlite3")
    now_ep = int(now_epoch if now_epoch is not None else time.time())
    report: dict[str, Any] = {"now_epoch": now_ep, "ohlcv": None, "postgres": None, "yahoo": None, "twelvedata": None}

    # 1. Incremental 1m OHLCV sync from read-only upstream snapshot
    try:
        report["ohlcv"] = {
            "ok": True,
            "series_rows": sync_base_ohlcv_incremental(
                source_db=source_ohlcv_db, target_db=ohlcv_db, now_epoch=now_ep
            ),
        }
    except Exception as exc:
        report["ohlcv"] = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}

    # 2. Incremental Postgres offer caches + missing REVERSE_TOMORROW / PHYSICAL_DAT 1m bars
    #    (independent watermark per target DB so partial outage never creates permanent gaps!)
    if sync_postgres:
        try:
            default_since = now_ep - 3 * 86_400
            ab_since = default_since
            hr_since = default_since
            rd_since = default_since
            ab_db = cdir / "abshodeh_offers_4m.sqlite3"
            if ab_db.exists():
                with closing(sqlite3.connect(_ro_uri(ab_db), uri=True, timeout=15.0)) as acon:
                    mx = acon.execute("SELECT MAX(occurred_epoch) FROM abshodeh_offers").fetchone()
                    if mx and mx[0] is not None:
                        ab_since = max(0, int(mx[0]) - 300)
            hr_db = cdir / "herat_offers_4m.sqlite3"
            if hr_db.exists():
                with closing(sqlite3.connect(_ro_uri(hr_db), uri=True, timeout=15.0)) as hcon:
                    mx = hcon.execute("SELECT MAX(occurred_epoch) FROM herat_offers").fetchone()
                    if mx and mx[0] is not None:
                        hr_since = max(0, int(mx[0]) - 300)
            if Path(ohlcv_db).exists():
                with closing(sqlite3.connect(_ro_uri(ohlcv_db), uri=True, timeout=15.0)) as ocon:
                    mx = ocon.execute(
                        "SELECT COUNT(*), MIN(m) FROM (SELECT MAX(bar_epoch) AS m FROM minute_bars WHERE series_code IN (?, ?) GROUP BY series_code)",
                        (SERIES_ABSHODEH_REVERSE_TOMORROW, SERIES_ABSHODEH_PHYSICAL_DAT),
                    ).fetchone()
                    if mx and int(mx[0] or 0) == 2 and mx[1] is not None:
                        rd_since = max(0, int(mx[1]) - 300)
            report["postgres"] = {
                "ok": True,
                "result": backfill_missing_abshodeh_series_and_caches(
                    since_epoch=(ab_since // 60) * 60,
                    herat_since_epoch=(hr_since // 60) * 60,
                    rev_dat_since_epoch=(rd_since // 60) * 60,
                    now_epoch=now_ep,
                    target_ohlcv_db=ohlcv_db,
                    cache_dir=cdir,
                ),
            }
        except Exception as exc:
            report["postgres"] = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}

    # 3. Per-symbol Yahoo 1h freshness check (pulls final Fri 16:00-17:00 ET bar even after close!)
    if sync_yahoo:
        try:
            from .clock_calendar import xau_market_state
            from .contracts import INTERMARKET_SYMBOLS
            from .db_store import _last_open_close_before
            from .xau_external_feeds import INTERMARKET_SCHEMA_SQL, purge_unaligned_yahoo_bars, sync_yahoo_intermarket

            stale_5d: dict[str, str] = {}
            stale_1mo: dict[str, str] = {}
            backfill_6mo: dict[str, str] = {}
            sym_stats: dict[str, tuple[int, int]] = {}
            last_poll_map: dict[str, int] = {}
            if im_db.exists():
                purge_unaligned_yahoo_bars(im_db)
                with closing(sqlite3.connect(_ro_uri(im_db), uri=True, timeout=15.0)) as icon:
                    for sym, cnt, mx in icon.execute(
                        "SELECT symbol_key, COUNT(*), MAX(bar_epoch) FROM intermarket_1h_bars GROUP BY symbol_key"
                    ).fetchall():
                        sym_stats[str(sym).upper()] = (int(cnt), int(mx) if mx is not None else 0)
                    has_ym = icon.execute(
                        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='yahoo_sync_meta'"
                    ).fetchone()
                    if has_ym is not None:
                        for mk, mv in icon.execute("SELECT key, value FROM yahoo_sync_meta").fetchall():
                            try:
                                last_poll_map[str(mk).upper()] = int(mv)
                            except (TypeError, ValueError):
                                pass
            us_cash_only = {"SPX", "US10Y"}
            dt_utc = datetime.fromtimestamp(now_ep, tz=timezone.utc)
            us_weekday = dt_utc.weekday() < 5
            us_session_window = us_weekday and (13 <= dt_utc.hour <= 22)
            vix_session_window = us_weekday and (7 <= dt_utc.hour <= 22)
            xau_open_now = bool(xau_market_state(now_ep).is_open)
            last_xau_close = 0 if xau_open_now else _last_open_close_before(xau_market_state, now_ep)
            polled_keys: list[str] = []
            for key, ticker in INTERMARKET_SYMBOLS.items():
                key_u = key.upper()
                cnt, mx = sym_stats.get(key_u, (0, 0))
                if 0 <= (now_ep - int(last_poll_map.get(key_u) or 0)) < 900:
                    continue
                if cnt < 100:
                    backfill_6mo[key] = ticker
                    polled_keys.append(key_u)
                    continue
                age_sec = now_ep - (mx + 3600)
                if key_u in us_cash_only:
                    need_pull = (us_session_window and age_sec >= 3600) or (age_sec >= 4 * 86_400)
                elif key_u == "VIX":
                    need_pull = (vix_session_window and age_sec >= 3600) or (age_sec >= 4 * 86_400)
                else:
                    # Catch up the final closed 1h bar right after Fri 17:00 ET / maintenance / early close!
                    missed_close_bar = (not xau_open_now) and last_xau_close > 0 and (mx + 3600) < last_xau_close
                    need_pull = (xau_open_now and age_sec >= 3600) or missed_close_bar or (age_sec >= 4 * 86_400)
                if not need_pull:
                    continue
                polled_keys.append(key_u)
                if age_sec > 28 * 86_400:
                    backfill_6mo[key] = ticker
                elif age_sec > 5 * 86_400:
                    stale_1mo[key] = ticker
                else:
                    stale_5d[key] = ticker
            y_res: dict[str, Any] = {}
            if backfill_6mo:
                y_res.update(sync_yahoo_intermarket(symbols=backfill_6mo, range_str="6mo", db_path=im_db, now_epoch=now_ep))
            if stale_1mo:
                y_res.update(sync_yahoo_intermarket(symbols=stale_1mo, range_str="1mo", db_path=im_db, now_epoch=now_ep))
            if stale_5d:
                y_res.update(sync_yahoo_intermarket(symbols=stale_5d, range_str="5d", db_path=im_db, now_epoch=now_ep))
            if polled_keys:
                try:
                    with closing(sqlite3.connect(str(im_db), timeout=15.0)) as ywcon:
                        ywcon.execute("PRAGMA journal_mode=WAL")
                        ywcon.executescript(INTERMARKET_SCHEMA_SQL)
                        ywcon.execute("CREATE TABLE IF NOT EXISTS yahoo_sync_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
                        ywcon.executemany(
                            "INSERT OR REPLACE INTO yahoo_sync_meta (key, value) VALUES (?, ?)",
                            [(k, str(now_ep)) for k in polled_keys],
                        )
                        ywcon.commit()
                except sqlite3.Error:
                    pass
            if y_res:
                y_ok = all(bool(v.get("ok")) for v in y_res.values() if isinstance(v, dict))
                report["yahoo"] = {"ok": y_ok, "result": y_res}
            else:
                report["yahoo"] = {"ok": True, "skipped": "fresh"}
        except Exception as exc:
            report["yahoo"] = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}

    # 4. Twelve Data 1h refresh (catches final Fri 16:00-17:00 ET bar & reports error_backoff honestly!)
    if sync_twelvedata:
        try:
            from .clock_calendar import xau_market_state
            from .db_store import _last_open_close_before
            from .xau_external_feeds import XAU_INST_SCHEMA_SQL, backfill_xau_from_twelvedata

            xau_open_td = bool(xau_market_state(now_ep).is_open)
            last_xau_close_td = 0 if xau_open_td else _last_open_close_before(xau_market_state, now_ep)
            mx_td_close = 0
            skip_reason = ""
            last_err_ep = 0
            if xau_db.exists():
                with closing(sqlite3.connect(_ro_uri(xau_db), uri=True, timeout=15.0)) as tcon:
                    has_td = tcon.execute(
                        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='xau_twelvedata_bars'"
                    ).fetchone()
                    if has_td is not None:
                        mx = tcon.execute("SELECT MAX(bar_epoch) FROM xau_twelvedata_bars WHERE interval='1h'").fetchone()
                        if mx and mx[0] is not None:
                            mx_td_close = int(mx[0]) + 3600
                    try:
                        lf = tcon.execute("SELECT value FROM twelvedata_budget WHERE key='last_fetch_epoch:1h'").fetchone()
                        if lf and lf[0] is not None and 0 <= (now_ep - int(lf[0])) < 900:
                            skip_reason = "fetch_cooldown"
                        else:
                            le = tcon.execute("SELECT value FROM twelvedata_budget WHERE key='last_err_epoch:1h'").fetchone()
                            if le and le[0] is not None and 0 <= (now_ep - int(le[0])) < 900:
                                skip_reason = "error_backoff"
                                last_err_ep = int(le[0])
                    except sqlite3.Error:
                        pass

            missed_td_close = (not xau_open_td) and last_xau_close_td > 0 and mx_td_close < last_xau_close_td
            if (not xau_open_td) and (not missed_td_close):
                report["twelvedata"] = {"ok": True, "skipped": "xau_closed"}
            elif xau_open_td and mx_td_close > 0 and (now_ep - mx_td_close) < 3600:
                report["twelvedata"] = {"ok": True, "skipped": "fresh"}
            elif skip_reason == "error_backoff":
                report["twelvedata"] = {"ok": False, "skipped": "error_backoff", "last_err_epoch": last_err_ep}
            elif skip_reason == "fetch_cooldown":
                report["twelvedata"] = {"ok": True, "skipped": "fetch_cooldown"}
            else:
                td_res = backfill_xau_from_twelvedata(
                    intervals=("1h",), outputsize=120, db_path=xau_db, updated_epoch=now_ep
                )
                td_ok = all(bool(v.get("ok")) for v in td_res.values() if isinstance(v, dict))
                try:
                    with closing(sqlite3.connect(str(xau_db), timeout=15.0)) as twcon:
                        twcon.executescript(XAU_INST_SCHEMA_SQL)
                        if td_ok:
                            twcon.execute(
                                "INSERT OR REPLACE INTO twelvedata_budget (key, value) VALUES ('last_fetch_epoch:1h', ?)",
                                (str(now_ep),),
                            )
                        else:
                            twcon.execute(
                                "INSERT OR REPLACE INTO twelvedata_budget (key, value) VALUES ('last_err_epoch:1h', ?)",
                                (str(now_ep),),
                            )
                        twcon.commit()
                except sqlite3.Error:
                    pass
                report["twelvedata"] = {"ok": td_ok, "result": td_res}
        except Exception as exc:
            report["twelvedata"] = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}

    return report
