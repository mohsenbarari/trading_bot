"""External institutional XAU & intermarket feeds for V4.1 (strictly isolated).

Components:
1. ``TwelveDataXAUClient`` — optional live/backfill REST client with strict
   rate-budget enforcement (``<=8/min``, ``<=750/day``), reading
   ``TWELVEDATA_API_KEY`` from env or ``.v4_env`` / ``.news_ai.env`` (NEVER logged).
2. ``YahooIntermarketStore`` — non-destructive incremental UPSERT store for the
   8 intermarket companion symbols (``DXY, US10Y, USDJPY, SILVER, OIL_WTI, SPX,
   VIX, COMEX_GC``) inside ``intermarket_v4_1h.sqlite3``. Never overwrites history
   older than the fetched window.
"""

from __future__ import annotations

from collections import defaultdict
from datetime import datetime, timedelta, timezone
import json
import math
import os
from pathlib import Path
import sqlite3
import time
from typing import Any, Callable, Mapping, Sequence
import urllib.error
import urllib.parse
import urllib.request

from .contracts import (
    DEFAULT_NEWS_ENV_PATH,
    INTERMARKET_SYMBOLS,
    V4_ENV_PATH,
    V4_INTERMARKET_DB,
    V4_XAU_INSTITUTIONAL_DB,
    is_finite_number,
    is_valid_price,
)

USER_AGENT = "Mozilla/5.0 (compatible; V4MarketIntel/4.1)"

XAU_INST_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS twelvedata_budget (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS xau_twelvedata_bars (
    interval TEXT NOT NULL,
    bar_epoch INTEGER NOT NULL,
    open REAL NOT NULL,
    high REAL NOT NULL,
    low REAL NOT NULL,
    close REAL NOT NULL,
    volume REAL NOT NULL DEFAULT 0.0,
    updated_epoch INTEGER NOT NULL,
    PRIMARY KEY (interval, bar_epoch)
);
CREATE INDEX IF NOT EXISTS idx_xau_td_interval_epoch ON xau_twelvedata_bars(interval, bar_epoch);
"""

INTERMARKET_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS intermarket_1h_bars (
    symbol_key TEXT NOT NULL,
    yahoo_ticker TEXT NOT NULL,
    bar_epoch INTEGER NOT NULL,
    open REAL NOT NULL,
    high REAL NOT NULL,
    low REAL NOT NULL,
    close REAL NOT NULL,
    volume REAL NOT NULL DEFAULT 0.0,
    updated_epoch INTEGER NOT NULL,
    PRIMARY KEY (symbol_key, bar_epoch)
);
CREATE INDEX IF NOT EXISTS idx_intermarket_epoch ON intermarket_1h_bars(bar_epoch);
"""


def _open_rw(path: Path | str, schema_sql: str) -> sqlite3.Connection:
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(str(p), timeout=30.0)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA busy_timeout=30000")
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("PRAGMA synchronous=NORMAL")
    con.executescript(schema_sql)
    return con


def _default_http_get(
    url: str, *, timeout: float = 15.0, headers: Mapping[str, str] | None = None
) -> tuple[int, bytes]:
    hdrs = {"User-Agent": USER_AGENT}
    if headers:
        hdrs.update({str(k): str(v) for k, v in headers.items()})
    req = urllib.request.Request(url, headers=hdrs)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return int(resp.status), resp.read()
    except urllib.error.HTTPError as exc:
        code = int(exc.code)
        try:
            exc.close()
        except Exception:
            pass
        return code, b""


def is_aligned_yahoo_bar(symbol_key: str, bar_epoch: int) -> bool:
    """Per-symbol Yahoo 1h alignment check.

    CBOE ``^TNX`` (``US10Y``) opens at 08:20 ET, so regular-session 1h bars land on
    ``:20`` (``% 600 == 0``). All other 7 companion symbols align to ``:00`` / ``:30``
    (``% 1800 == 0``).
    """
    ep = int(bar_epoch)
    if str(symbol_key).strip().upper() == "US10Y":
        return (ep % 600) == 0
    return (ep % 1800) == 0


# ---------------------------------------------------------------------------
# Twelve Data XAUUSD client (budget-guarded, key never logged)
# ---------------------------------------------------------------------------


def _read_env_key(key_name: str, env_paths: Sequence[Path] = (V4_ENV_PATH, DEFAULT_NEWS_ENV_PATH)) -> str | None:
    """Read an API key from process env or local env files without logging its value."""
    val = (os.environ.get(key_name) or "").strip()
    if val:
        return val
    for path in env_paths:
        if not path.exists():
            continue
        try:
            for raw_line in path.read_text(encoding="utf-8").splitlines():
                line = raw_line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                if k.strip() == key_name:
                    cleaned = v.strip().strip('"').strip("'")
                    if cleaned:
                        return cleaned
        except OSError:
            continue
    return None


class TwelveDataXAUClient:
    """Budget-guarded Twelve Data REST client for XAU/USD time series."""

    BASE_URL = "https://api.twelvedata.com/time_series"

    def __init__(
        self,
        *,
        api_key: str | None = None,
        max_per_minute: int = 8,
        max_per_day: int = 750,
        fetch_fn: Callable[[str], tuple[int, bytes]] | None = None,
        budget_db_path: Path | str | None = None,
        clock_fn: Callable[[], float] | None = None,
    ) -> None:
        self._api_key = api_key if api_key is not None else _read_env_key("TWELVEDATA_API_KEY")
        self.max_per_minute = max(1, int(max_per_minute))
        self.max_per_day = max(1, int(max_per_day))
        self._fetch_fn = fetch_fn or _default_http_get
        self._budget_db_path = Path(budget_db_path) if budget_db_path is not None else None
        self._clock = clock_fn or time.time
        self._minute_hits: list[float] = []
        self._day_key: str = ""
        self._day_count: int = 0

    @property
    def is_configured(self) -> bool:
        return bool(self._api_key)

    def _check_and_consume_budget(self) -> bool:
        now = float(self._clock())
        day_str = datetime.fromtimestamp(now, tz=timezone.utc).strftime("%Y-%m-%d")
        self._minute_hits = [t for t in self._minute_hits if (now - t) < 60.0]

        if self._budget_db_path is not None:
            min_bucket = int(now // 60)
            con = _open_rw(self._budget_db_path, XAU_INST_SCHEMA_SQL)
            try:
                con.execute("BEGIN IMMEDIATE")
                row = con.execute(
                    "SELECT value FROM twelvedata_budget WHERE key = ?",
                    (f"day:{day_str}",),
                ).fetchone()
                mrow = con.execute(
                    "SELECT value FROM twelvedata_budget WHERE key = ?",
                    (f"min:{min_bucket}",),
                ).fetchone()
                day_count = int(row[0]) if row is not None else 0
                min_count = int(mrow[0]) if mrow is not None else 0
                if min_count >= self.max_per_minute or len(self._minute_hits) >= self.max_per_minute or day_count >= self.max_per_day:
                    con.rollback()
                    return False
                con.execute(
                    "INSERT OR REPLACE INTO twelvedata_budget (key, value) VALUES (?, ?)",
                    (f"day:{day_str}", str(day_count + 1)),
                )
                con.execute(
                    "INSERT OR REPLACE INTO twelvedata_budget (key, value) VALUES (?, ?)",
                    (f"min:{min_bucket}", str(min_count + 1)),
                )
                # Opportunistically prune stale minute buckets
                cutoff_bucket = min_bucket - 5
                stale_keys = [
                    str(r[0])
                    for r in con.execute("SELECT key FROM twelvedata_budget WHERE key LIKE 'min:%'").fetchall()
                    if str(r[0])[4:].isdigit() and int(str(r[0])[4:]) < cutoff_bucket
                ]
                if stale_keys:
                    con.executemany("DELETE FROM twelvedata_budget WHERE key = ?", [(k,) for k in stale_keys])
                con.commit()
                self._minute_hits.append(now)
                self._day_key = day_str
                self._day_count = day_count + 1
                return True
            except Exception:
                con.rollback()
                return False
            finally:
                con.close()

        if self._day_key != day_str:
            self._day_key = day_str
            self._day_count = 0
        if len(self._minute_hits) >= self.max_per_minute or self._day_count >= self.max_per_day:
            return False
        self._minute_hits.append(now)
        self._day_count += 1
        return True

    def fetch_time_series(
        self,
        *,
        symbol: str = "XAU/USD",
        interval: str = "1min",
        outputsize: int = 60,
    ) -> dict[str, Any]:
        """Fetch OHLC bars safely. Never raises on missing key/quota/network errors."""
        if not self._api_key:
            return {"ok": False, "status": "UNCONFIGURED", "bars": [], "error": "missing_twelvedata_key"}
        iv_sec_map = {"1min": 60, "5min": 300, "15min": 900, "30min": 1800, "1h": 3600, "4h": 14400, "1day": 86400}
        if interval not in iv_sec_map:
            return {"ok": False, "status": "INVALID_INTERVAL", "bars": [], "error": f"unsupported_interval:{interval}"}
        if not self._check_and_consume_budget():
            return {"ok": False, "status": "BUDGET_EXCEEDED", "bars": [], "error": "rate_limit_guard"}

        params = urllib.parse.urlencode(
            {
                "symbol": symbol,
                "interval": interval,
                "outputsize": str(max(1, min(5000, int(outputsize)))),
                "timezone": "UTC",
            }
        )
        url = f"{self.BASE_URL}?{params}"
        try:
            if self._fetch_fn is _default_http_get:
                http_status, raw = _default_http_get(
                    url, headers={"Authorization": f"apikey {self._api_key}"}
                )
            else:
                http_status, raw = self._fetch_fn(url)
        except Exception as exc:
            return {"ok": False, "status": "NETWORK_ERROR", "bars": [], "error": type(exc).__name__}

        if http_status != 200:
            return {"ok": False, "status": f"HTTP_{http_status}", "bars": [], "error": f"http_{http_status}"}

        try:
            payload = json.loads(raw.decode("utf-8"))
        except Exception:
            return {"ok": False, "status": "INVALID_JSON", "bars": [], "error": "json_decode_failed"}

        if str(payload.get("status") or "").lower() == "error":
            return {
                "ok": False,
                "status": "API_ERROR",
                "bars": [],
                "error": str(payload.get("code") or "api_error"),
            }

        bars: list[dict[str, float | int]] = []
        iv_sec = iv_sec_map[interval]
        now_ep = int(self._clock())
        for row in payload.get("values") or []:
            try:
                dt_s = str(row["datetime"]).strip()
                fmt = "%Y-%m-%d %H:%M:%S" if " " in dt_s else "%Y-%m-%d"
                dt = datetime.strptime(dt_s, fmt).replace(tzinfo=timezone.utc)
                o = float(row["open"])
                h = float(row["high"])
                l = float(row["low"])
                c = float(row["close"])
                v = float(row.get("volume") or 0.0)
            except (KeyError, TypeError, ValueError):
                continue
            if not (
                is_valid_price("XAU", o)
                and is_valid_price("XAU", h)
                and is_valid_price("XAU", l)
                and is_valid_price("XAU", c)
            ):
                continue
            if h < max(o, c) or l > min(o, c):
                continue
            v_clean = max(0.0, v) if is_finite_number(v) else 0.0
            b_ep = int(dt.timestamp())
            if (b_ep % iv_sec) != 0:
                continue  # reject unaligned bar timestamp
            if (b_ep + iv_sec) > now_ep:
                continue  # reject unclosed forming bar
            bars.append(
                {
                    "bar_epoch": b_ep,
                    "open": o,
                    "high": h,
                    "low": l,
                    "close": c,
                    "volume": v_clean,
                }
            )
        bars.sort(key=lambda b: int(b["bar_epoch"]))
        return {"ok": True, "status": "OK", "bars": bars, "error": None}


def _is_twelvedata_bar_open(bar_epoch: int, iv_sec: int) -> bool:
    """Check whether a Twelve Data bar represents valid open trading (allows partial early-close 1h)."""
    from .clock_calendar import NY_TZ, xau_early_close_time_et, xau_market_state

    if not xau_market_state(bar_epoch).is_open:
        return False
    if iv_sec == 3600:
        dt_ny = datetime.fromtimestamp(bar_epoch, tz=timezone.utc).astimezone(NY_TZ)
        ec = xau_early_close_time_et(dt_ny.date())
        if ec is not None:
            t_ny = dt_ny.timetz().replace(tzinfo=None)
            ec_sec = ec.hour * 3600 + ec.minute * 60 + ec.second
            open_sec = t_ny.hour * 3600 + t_ny.minute * 60 + t_ny.second
            if open_sec < ec_sec < open_sec + 3600:
                return True
    return xau_market_state(bar_epoch + iv_sec - 60).is_open


def _is_us_bond_holiday(ny_date: Any) -> bool:
    """Known US bond-market closures (SIFMA) used to drop synthetic flat US10Y bars."""
    from .clock_calendar import (
        _nth_weekday_of_month,
        good_friday,
        us_thanksgiving,
        xau_full_day_holidays,
    )

    yr = ny_date.year
    if ny_date in xau_full_day_holidays(yr):
        return True
    bond_hols = {
        _nth_weekday_of_month(yr, 1, 0, 3),   # MLK Day
        _nth_weekday_of_month(yr, 2, 0, 3),   # Presidents' Day
        _nth_weekday_of_month(yr, 10, 0, 2),  # Columbus Day
        us_thanksgiving(yr),
        good_friday(yr),
    }
    # Memorial Day (last Mon of May) & Labor Day (first Mon of Sep)
    from .clock_calendar import _last_weekday_of_month
    bond_hols.add(_last_weekday_of_month(yr, 5, 0))
    bond_hols.add(_nth_weekday_of_month(yr, 9, 0, 1))
    # Fixed bond holidays with observed Mon/Fri: Jun 19, Jul 4, Nov 11
    for mm, dd in ((6, 19), (7, 4), (11, 11)):
        from datetime import date as _date
        hd = _date(yr, mm, dd)
        bond_hols.add(hd)
        if hd.weekday() == 5:
            bond_hols.add(hd - timedelta(days=1))
        elif hd.weekday() == 6:
            bond_hols.add(hd + timedelta(days=1))
    return ny_date in bond_hols


def purge_closed_twelvedata_bars(db_path: Path | str = V4_XAU_INSTITUTIONAL_DB) -> int:
    """Purge closed-market synthetic OTC rows & invalid OHLC from ``xau_twelvedata_bars``."""
    path = Path(db_path)
    if not path.exists():
        return 0
    iv_sec_map = {"1min": 60, "5min": 300, "15min": 900, "30min": 1800, "1h": 3600, "4h": 14400, "1day": 86400}
    con = _open_rw(path, XAU_INST_SCHEMA_SQL)
    try:
        rows = con.execute(
            "SELECT interval, bar_epoch, open, high, low, close, updated_epoch FROM xau_twelvedata_bars"
        ).fetchall()
        bad: list[tuple[str, int]] = []
        for iv, ep, o, h, l, c, upd in rows:
            iv_s = str(iv)
            ep_i = int(ep)
            upd_i = int(upd) if upd is not None else 0
            iv_sec = iv_sec_map.get(iv_s)
            if iv_sec is None or (ep_i % iv_sec) != 0 or (upd_i > 0 and (ep_i + iv_sec) > upd_i):
                bad.append((iv_s, ep_i))
                continue
            if not _is_twelvedata_bar_open(ep_i, iv_sec):
                bad.append((iv_s, ep_i))
                continue
            if not (
                is_valid_price("XAU", o)
                and is_valid_price("XAU", h)
                and is_valid_price("XAU", l)
                and is_valid_price("XAU", c)
                and float(h) >= max(float(o), float(c))
                and float(l) <= min(float(o), float(c))
            ):
                bad.append((iv_s, ep_i))
        if bad:
            con.executemany(
                "DELETE FROM xau_twelvedata_bars WHERE interval = ? AND bar_epoch = ?",
                bad,
            )
            con.commit()
        return len(bad)
    finally:
        con.close()


def backfill_xau_from_twelvedata(
    *,
    intervals: Sequence[str] = ("1h", "15min", "5min", "1min"),
    outputsize: int = 5000,
    symbol: str = "XAU/USD",
    db_path: Path | str = V4_XAU_INSTITUTIONAL_DB,
    client: TwelveDataXAUClient | None = None,
    updated_epoch: int | None = None,
) -> dict[str, Any]:
    """Non-destructive multi-timeframe UPSERT backfill from Twelve Data into ``xau_twelvedata_bars``.

    Filters out closed-market synthetic OTC bars and unclosed forming bars.
    """
    now_ts = int(updated_epoch if updated_epoch is not None else time.time())
    td = (
        client
        if client is not None
        else TwelveDataXAUClient(budget_db_path=db_path, clock_fn=(lambda: float(now_ts)) if updated_epoch is not None else None)
    )
    iv_sec_map = {"1min": 60, "5min": 300, "15min": 900, "30min": 1800, "1h": 3600, "4h": 14400, "1day": 86400}
    summary: dict[str, Any] = {}
    for iv in intervals:
        iv_s = str(iv).strip()
        if iv_s not in iv_sec_map:
            summary[iv_s] = {
                "ok": False,
                "status": "INVALID_INTERVAL",
                "fetched": 0,
                "total_stored": 0,
                "min_epoch": None,
                "max_epoch": None,
                "error": f"unsupported_interval:{iv_s}",
            }
            continue
        iv_sec = iv_sec_map[iv_s]
        # Fetch BEFORE opening RW connection to avoid dual-connection WAL contention with budget table
        res = td.fetch_time_series(symbol=symbol, interval=iv_s, outputsize=outputsize)
        raw_bars = res.get("bars") or []
        bars = [
            b for b in raw_bars
            if is_valid_price("XAU", b["open"])
            and is_valid_price("XAU", b["high"])
            and is_valid_price("XAU", b["low"])
            and is_valid_price("XAU", b["close"])
            and float(b["high"]) >= max(float(b["open"]), float(b["close"]))
            and float(b["low"]) <= min(float(b["open"]), float(b["close"]))
            and (int(b["bar_epoch"]) % iv_sec) == 0
            and (int(b["bar_epoch"]) + iv_sec) <= now_ts
            and _is_twelvedata_bar_open(int(b["bar_epoch"]), iv_sec)
        ]
        con = _open_rw(db_path, XAU_INST_SCHEMA_SQL)
        try:
            if res.get("ok") and bars:
                con.executemany(
                    """
                    INSERT OR REPLACE INTO xau_twelvedata_bars (
                        interval, bar_epoch, open, high, low, close, volume, updated_epoch
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    [
                        (
                            iv_s,
                            int(b["bar_epoch"]),
                            float(b["open"]),
                            float(b["high"]),
                            float(b["low"]),
                            float(b["close"]),
                            float(b.get("volume", 0.0)),
                            now_ts,
                        )
                        for b in bars
                    ],
                )
                con.commit()
                total_row = con.execute(
                    "SELECT COUNT(*), MIN(bar_epoch), MAX(bar_epoch) FROM xau_twelvedata_bars WHERE interval = ?",
                    (iv_s,),
                ).fetchone()
                summary[iv_s] = {
                    "ok": True,
                    "status": "OK",
                    "fetched": len(bars),
                    "total_stored": int(total_row[0]),
                    "min_epoch": int(total_row[1]) if total_row[1] is not None else None,
                    "max_epoch": int(total_row[2]) if total_row[2] is not None else None,
                    "error": None,
                }
            elif res.get("ok"):
                total_row = con.execute(
                    "SELECT COUNT(*), MIN(bar_epoch), MAX(bar_epoch) FROM xau_twelvedata_bars WHERE interval = ?",
                    (iv_s,),
                ).fetchone()
                summary[iv_s] = {
                    "ok": True,
                    "status": "NO_NEW_CLOSED_BARS",
                    "fetched": 0,
                    "total_stored": int(total_row[0]),
                    "min_epoch": int(total_row[1]) if total_row[1] is not None else None,
                    "max_epoch": int(total_row[2]) if total_row[2] is not None else None,
                    "error": None,
                }
            else:
                summary[iv_s] = {
                    "ok": False,
                    "status": str(res.get("status") or "ERROR"),
                    "fetched": len(bars),
                    "total_stored": int(
                        con.execute(
                            "SELECT COUNT(*) FROM xau_twelvedata_bars WHERE interval = ?",
                            (iv_s,),
                        ).fetchone()[0]
                    ),
                    "min_epoch": None,
                    "max_epoch": None,
                    "error": res.get("error"),
                }
        finally:
            con.close()
    return summary


# ---------------------------------------------------------------------------
# Non-destructive incremental Yahoo Finance intermarket store
# ---------------------------------------------------------------------------


_YAHOO_PRICE_BOUNDS: dict[str, tuple[float, float]] = {
    "COMEX_GC": (500.0, 20_000.0),
    "SILVER": (5.0, 300.0),
    "DXY": (50.0, 200.0),
    "US10Y": (0.1, 20.0),
    "SPX": (1_000.0, 20_000.0),
    "VIX": (5.0, 150.0),
    "OIL_WTI": (10.0, 300.0),
    "USDJPY": (50.0, 300.0),
}
_YAHOO_GLOBAL_XAU_HOURS = frozenset({"COMEX_GC", "SILVER", "OIL_WTI", "DXY", "USDJPY"})


def _is_valid_yahoo_price(symbol_key: str, val: Any) -> bool:
    if not is_finite_number(val):
        return False
    vf = float(val)
    if vf <= 0.0:
        return False
    b = _YAHOO_PRICE_BOUNDS.get(str(symbol_key).strip().upper())
    if b is None:
        return True
    return b[0] <= vf <= b[1]


def parse_yahoo_chart_json(
    payload: Mapping[str, Any],
    *,
    fetch_epoch: int | None = None,
    bar_width_sec: int = 3600,
    require_aligned: bool = True,
    symbol_key: str = "",
    out_dropped_epochs: list[int] | None = None,
) -> list[dict[str, float | int]]:
    """Parse Yahoo v8 chart JSON into clean, per-symbol aligned, closed OHLCV rows."""
    from .clock_calendar import xau_market_state

    chart = payload.get("chart") or {}
    results = chart.get("result") or []
    if not results:
        return []
    r0 = results[0]
    timestamps = r0.get("timestamp") or []
    quotes = ((r0.get("indicators") or {}).get("quote") or [{}])[0]
    opens = quotes.get("open") or []
    highs = quotes.get("high") or []
    lows = quotes.get("low") or []
    closes = quotes.get("close") or []
    vols = quotes.get("volume") or []
    now_ep = int(fetch_epoch if fetch_epoch is not None else time.time())
    sym_u = str(symbol_key).strip().upper()

    # Pre-collect aligned timestamps so out-of-order Yahoo payloads still catch SPX 0-width auction bars
    aligned_ep_set: set[int] = set()
    for i, ts in enumerate(timestamps):
        if ts is None or i >= len(closes):
            continue
        ts_i = int(ts)
        if require_aligned and not is_aligned_yahoo_bar(sym_u, ts_i):
            continue
        if (ts_i + bar_width_sec) > now_ep:
            continue
        aligned_ep_set.add(ts_i)

    out: list[dict[str, float | int]] = []
    for i, ts in enumerate(timestamps):
        if ts is None or i >= len(closes):
            continue
        ts_i = int(ts)
        if ts_i not in aligned_ep_set:
            continue
        c = closes[i]
        o = opens[i] if i < len(opens) else c
        h = highs[i] if i < len(highs) else c
        l = lows[i] if i < len(lows) else c
        v = vols[i] if i < len(vols) and vols[i] is not None else 0.0
        if not (
            _is_valid_yahoo_price(sym_u, o)
            and _is_valid_yahoo_price(sym_u, h)
            and _is_valid_yahoo_price(sym_u, l)
            and _is_valid_yahoo_price(sym_u, c)
        ):
            continue
        of, hf, lf, cf = float(o), float(h), float(l), float(c)
        if hf < max(of, cf) or lf > min(of, cf):
            continue
        is_flat = (of == hf == lf == cf)
        # Drop 0-width SPX closing auction prints emitted 30m after the 15:30 ET bar
        if sym_u == "SPX" and (ts_i % 3600) == 0 and is_flat and (ts_i - 1800) in aligned_ep_set:
            continue
        # Drop 0-width closed-market / maintenance synthetic bars on global commodities/FX
        if sym_u in _YAHOO_GLOBAL_XAU_HOURS and is_flat and not xau_market_state(ts_i).is_open:
            continue
        out.append(
            {
                "bar_epoch": ts_i,
                "open": of,
                "high": hf,
                "low": lf,
                "close": cf,
                "volume": max(0.0, float(v)) if is_finite_number(v) else 0.0,
            }
        )
    # Drop synthetic US10Y bond-holiday prints (any flat vol=0 bar on a US bond holiday,
    # OR >= 2 identical flat vol=0 bars on the same NY date — closes the 2-bar live leak!)
    if sym_u == "US10Y" and out:
        from .clock_calendar import NY_TZ

        flat_by_day_val: dict[tuple[Any, float], list[int]] = defaultdict(list)
        drop_idx: set[int] = set()
        for idx_b, b in enumerate(out):
            if b["open"] == b["high"] == b["low"] == b["close"] and float(b["volume"]) == 0.0:
                ny_d = datetime.fromtimestamp(int(b["bar_epoch"]), tz=timezone.utc).astimezone(NY_TZ).date()
                if _is_us_bond_holiday(ny_d):
                    drop_idx.add(idx_b)
                flat_by_day_val[(ny_d, float(b["close"]))].append(idx_b)
        drop_idx.update(ix for ixs in flat_by_day_val.values() if len(ixs) >= 2 for ix in ixs)
        if drop_idx:
            if out_dropped_epochs is not None:
                out_dropped_epochs.extend(int(out[ix]["bar_epoch"]) for ix in sorted(drop_idx))
            out = [b for idx_b, b in enumerate(out) if idx_b not in drop_idx]
    out.sort(key=lambda b: int(b["bar_epoch"]))
    return out


def purge_unaligned_yahoo_bars(db_path: Path | str = V4_INTERMARKET_DB) -> int:
    """Remove Yahoo orphan, out-of-bounds, unaligned, and synthetic 0-width closed/holiday bars."""
    from collections import defaultdict
    from .clock_calendar import NY_TZ, xau_market_state

    path = Path(db_path)
    if not path.exists():
        return 0
    con = _open_rw(path, INTERMARKET_SCHEMA_SQL)
    try:
        cur1 = con.execute(
            "DELETE FROM intermarket_1h_bars WHERE symbol_key != 'US10Y' AND (bar_epoch % 1800) != 0"
        )
        cur2 = con.execute(
            "DELETE FROM intermarket_1h_bars WHERE symbol_key = 'US10Y' AND (bar_epoch % 600) != 0"
        )
        cur3 = con.execute(
            """
            DELETE FROM intermarket_1h_bars
            WHERE symbol_key = 'SPX'
              AND (bar_epoch % 3600) = 0
              AND open = high AND high = low AND low = close
              AND EXISTS (
                  SELECT 1 FROM intermarket_1h_bars AS prev
                  WHERE prev.symbol_key = 'SPX'
                    AND prev.bar_epoch = intermarket_1h_bars.bar_epoch - 1800
              )
            """
        )
        removed = int((cur1.rowcount or 0) + (cur2.rowcount or 0) + (cur3.rowcount or 0))
        bad_rows: list[tuple[str, int]] = []
        us10y_flat: dict[tuple[Any, float], list[int]] = defaultdict(list)
        for sym, ep, o, h, l, c, vol, upd in con.execute(
            "SELECT symbol_key, bar_epoch, open, high, low, close, volume, updated_epoch FROM intermarket_1h_bars"
        ).fetchall():
            sym_u = str(sym).upper()
            ep_i = int(ep)
            upd_i = int(upd) if upd is not None else 0
            if (
                not (
                    _is_valid_yahoo_price(sym_u, o)
                    and _is_valid_yahoo_price(sym_u, h)
                    and _is_valid_yahoo_price(sym_u, l)
                    and _is_valid_yahoo_price(sym_u, c)
                )
                or float(h) < max(float(o), float(c))
                or float(l) > min(float(o), float(c))
                or (upd_i > 0 and (ep_i + 3600) > upd_i)
            ):
                bad_rows.append((sym_u, ep_i))
                continue
            is_flat = (float(o) == float(h) == float(l) == float(c))
            if sym_u in _YAHOO_GLOBAL_XAU_HOURS and is_flat and not xau_market_state(ep_i).is_open:
                bad_rows.append((sym_u, ep_i))
                continue
            if sym_u == "US10Y" and is_flat and float(vol or 0.0) == 0.0:
                ny_d = datetime.fromtimestamp(ep_i, tz=timezone.utc).astimezone(NY_TZ).date()
                if _is_us_bond_holiday(ny_d):
                    bad_rows.append(("US10Y", ep_i))
                us10y_flat[(ny_d, float(c))].append(ep_i)
        for (_d, _val), eps in us10y_flat.items():
            if len(eps) >= 2:
                for ep_i in eps:
                    bad_rows.append(("US10Y", ep_i))
        if bad_rows:
            con.executemany(
                "DELETE FROM intermarket_1h_bars WHERE symbol_key = ? AND bar_epoch = ?",
                list(set(bad_rows)),
            )
            removed += len(set(bad_rows))
        con.commit()
        return removed
    finally:
        con.close()


def upsert_yahoo_intermarket_bars(
    *,
    symbol_key: str,
    yahoo_ticker: str,
    bars: Sequence[Mapping[str, float | int]],
    db_path: Path | str = V4_INTERMARKET_DB,
    updated_epoch: int | None = None,
) -> int:
    """Non-destructive UPSERT: NEVER deletes rows outside the incoming window."""
    if not bars:
        return 0
    now_ts = int(updated_epoch if updated_epoch is not None else time.time())
    con = _open_rw(db_path, INTERMARKET_SCHEMA_SQL)
    try:
        con.executemany(
            """
            INSERT OR REPLACE INTO intermarket_1h_bars (
                symbol_key, yahoo_ticker, bar_epoch, open, high, low, close, volume, updated_epoch
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            [
                (
                    str(symbol_key).upper(),
                    str(yahoo_ticker),
                    int(b["bar_epoch"]),
                    float(b["open"]),
                    float(b["high"]),
                    float(b["low"]),
                    float(b["close"]),
                    float(b.get("volume", 0.0)),
                    now_ts,
                )
                for b in bars
            ],
        )
        con.commit()
        return len(bars)
    finally:
        con.close()


def sync_yahoo_intermarket(
    *,
    symbols: Mapping[str, str] = INTERMARKET_SYMBOLS,
    range_str: str = "6mo",
    interval: str = "1h",
    db_path: Path | str = V4_INTERMARKET_DB,
    fetch_fn: Callable[[str], tuple[int, bytes]] | None = None,
    sleep_sec: float = 0.25,
    now_epoch: int | None = None,
) -> dict[str, Any]:
    """Fetch & incrementally UPSERT all 8 intermarket series from Yahoo Finance."""
    getter = fetch_fn or _default_http_get
    now_ep = int(now_epoch if now_epoch is not None else time.time())
    iv_map = {"1m": 60, "2m": 120, "5m": 300, "15m": 900, "30m": 1800, "60m": 3600, "1h": 3600, "1d": 86400}
    iv_key = str(interval).strip().lower()
    if iv_key not in iv_map:
        raise ValueError(f"Unsupported Yahoo interval: {interval!r}")
    bar_width_sec = iv_map[iv_key]
    summary: dict[str, Any] = {}
    for idx_s, (key, ticker) in enumerate(symbols.items()):
        if idx_s > 0 and sleep_sec > 0:
            time.sleep(float(sleep_sec))
        enc = urllib.parse.quote(ticker, safe="")
        url = f"https://query1.finance.yahoo.com/v8/finance/chart/{enc}?range={range_str}&interval={interval}"
        try:
            status, raw = getter(url)
            if status != 200:
                summary[key] = {"ok": False, "ticker": ticker, "status": f"HTTP_{status}", "upserted": 0}
                continue
            payload = json.loads(raw.decode("utf-8"))
            dropped_eps: list[int] = []
            bars = parse_yahoo_chart_json(
                payload,
                fetch_epoch=now_ep,
                bar_width_sec=bar_width_sec,
                require_aligned=True,
                symbol_key=key,
                out_dropped_epochs=dropped_eps,
            )
            n = upsert_yahoo_intermarket_bars(
                symbol_key=key,
                yahoo_ticker=ticker,
                bars=bars,
                db_path=db_path,
                updated_epoch=now_ep,
            )
            if dropped_eps:
                dcon = _open_rw(db_path, INTERMARKET_SCHEMA_SQL)
                try:
                    dcon.executemany(
                        "DELETE FROM intermarket_1h_bars WHERE symbol_key = ? AND bar_epoch = ?",
                        [(str(key).upper(), int(ep_d)) for ep_d in dropped_eps],
                    )
                    dcon.commit()
                finally:
                    dcon.close()
            summary[key] = {
                "ok": True,
                "ticker": ticker,
                "status": "OK",
                "upserted": n,
                "min_epoch": min(int(b["bar_epoch"]) for b in bars) if bars else None,
                "max_epoch": max(int(b["bar_epoch"]) for b in bars) if bars else None,
            }
        except Exception as exc:
            summary[key] = {"ok": False, "ticker": ticker, "status": f"ERR:{type(exc).__name__}", "upserted": 0}
    return summary
