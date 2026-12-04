#!/usr/bin/env python3
"""Refresh the macro/geopolitical event intelligence sidecar (stdlib only).

Two independent feeds are merged into one document next to the estimator
snapshot:

1. **Economic calendar** — TradingView's public economic calendar (all covered
   countries, ``now - 9d`` .. ``now + 10d``) enriched by the Faireconomy weekly
   JSON as a fallback so a single provider outage never empties the table.
2. **News** — Google News RSS in Persian (Iran coin/bullion auctions and CBI FX
   interventions) and English (gold, NFP, Fed, central banks).

Every HTTP call is fail-open: if a provider fails transiently while a previous
document exists, the cached calendar/news rows are re-published untouched and
only ``fetch_warning`` changes.  The output is written atomically with ``0o644``
so the dashboard container can read it.
"""

from __future__ import annotations

import argparse
import concurrent.futures
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import sys
import urllib.parse
import urllib.request
from typing import Any, Callable, Mapping, Sequence


REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from core.market_intelligence.macro_event_intelligence import (  # noqa: E402
    CALENDAR_FUTURE_DAYS,
    CALENDAR_PAST_DAYS,
    GLOBAL_MARKET_SCANNER_COLUMNS,
    GLOBAL_MARKET_SYMBOLS,
    MACRO_INTELLIGENCE_SCHEMA,
    build_macro_event_intelligence,
    load_custom_iran_events,
    normalize_calendar_event,
    normalize_event_title,
    parse_news_feed,
    write_macro_sidecar_atomic,
)


DEFAULT_OUTPUT_PATH = (
    "/srv/trading-bot/production-data/market-pipeline/snapshots/"
    "latest-macro-event-intelligence.json"
)
DEFAULT_GOLD_SIDECAR_PATH = (
    "/srv/trading-bot/production-data/market-pipeline/snapshots/"
    "latest-private-gold-intelligence.json"
)
DEFAULT_CUSTOM_IRAN_EVENTS = (
    "/srv/trading-bot/production-data/market-pipeline/snapshots/"
    "iran-custom-events.json"
)
DEFAULT_TIMEOUT = 10.0

TRADINGVIEW_URL = "https://economic-calendar.tradingview.com/events"
TRADINGVIEW_SCANNER_URL = "https://scanner.tradingview.com/global/scan"
FAIRECONOMY_URL = "https://nfs.faireconomy.media/ff_calendar_thisweek.json"
GOOGLE_NEWS_URL = "https://news.google.com/rss/search"

FETCH_COUNTRIES: tuple[str, ...] = (
    "US",
    "EU",
    "DE",
    "CN",
    "JP",
    "GB",
    "SG",
    "CH",
    "CA",
    "AU",
)

IRAN_NEWS_QUERIES: tuple[str, ...] = (
    "بانک مرکزی عرضه ارز دلار",
    "فروش سکه بانک مرکزی مرکز مبادله",
    "حراج شمش طلا سکه مرکز مبادله",
    "قیمت طلای آبشده دلار هرات",
)
GLOBAL_NEWS_QUERIES: tuple[str, ...] = (
    "gold XAUUSD Nonfarm Payrolls Unemployment Fed",
    "central bank gold rate decision ECB BoJ BoE China",
)
EQUITY_NEWS_QUERIES_EN: tuple[str, ...] = (
    "Wall Street S&P 500 Nasdaq VIX stock market",
    "China stock market Shanghai Hang Seng PBOC stimulus",
    "European stocks DAX FTSE Nikkei KOSPI Asian markets",
)
EQUITY_NEWS_QUERIES_FA: tuple[str, ...] = (
    "بورس آمریکا وال استریت نزدک فدرال رزرو",
    "بورس چین شانگهای هنگ کنگ بورس آسیا اروپا",
)

NEWS_FETCH_WORKERS = 6

USER_AGENT = "Mozilla/5.0 (compatible; gold-macro-intelligence/1.0)"


class MacroFetchError(RuntimeError):
    """Raised when a provider answer cannot be parsed into calendar rows."""


def fetch_http(url: str, timeout: float) -> str:
    """Minimal stdlib GET with an explicit timeout and tolerant decoding."""

    headers = {
        "User-Agent": USER_AGENT,
        "Accept": "application/json, application/rss+xml, application/xml, */*",
    }
    if "tradingview.com" in url:
        headers["Origin"] = "https://www.tradingview.com"
        headers["Referer"] = "https://www.tradingview.com/"
    request = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(request, timeout=float(timeout)) as response:
        charset = response.headers.get_content_charset() or "utf-8"
        return response.read().decode(charset, errors="replace")


def post_http_json(
    url: str, payload: Mapping[str, Any], timeout: float
) -> str:
    """Minimal stdlib JSON POST (TradingView scanner needs a body)."""

    headers = {
        "User-Agent": USER_AGENT,
        "Content-Type": "application/json",
        "Accept": "application/json, */*",
        "Origin": "https://www.tradingview.com",
        "Referer": "https://www.tradingview.com/",
    }
    request = urllib.request.Request(
        url,
        data=json.dumps(dict(payload), ensure_ascii=False).encode("utf-8"),
        headers=headers,
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=float(timeout)) as response:
        charset = response.headers.get_content_charset() or "utf-8"
        return response.read().decode(charset, errors="replace")


def parse_tradingview_scanner_payload(body: object) -> list[dict[str, Any]]:
    """Extract ``{"s": ..., "d": [...]}`` rows from a scan response."""

    try:
        payload = json.loads(str(body or ""))
    except (TypeError, ValueError) as exc:
        raise MacroFetchError("TradingView scanner returned non-JSON") from exc
    rows = payload.get("data") if isinstance(payload, Mapping) else payload
    if not isinstance(rows, list):
        raise MacroFetchError("TradingView scanner payload has no rows")
    return [
        dict(row)
        for row in rows
        if isinstance(row, Mapping) and str(row.get("s") or "").strip()
    ]


def fetch_tradingview_global_markets(
    *,
    timeout: float = DEFAULT_TIMEOUT,
    post_json: Callable[[str, Mapping[str, Any], float], str] = post_http_json,
) -> list[dict[str, Any]]:
    """One batched scanner call for every canonical global-market ticker."""

    payload = {
        "symbols": {
            "tickers": list(GLOBAL_MARKET_SYMBOLS),
            "query": {"types": []},
        },
        "columns": list(GLOBAL_MARKET_SCANNER_COLUMNS),
    }
    body = post_json(TRADINGVIEW_SCANNER_URL, payload, timeout)
    return parse_tradingview_scanner_payload(body)


def load_gold_context(path: str | Path | None) -> dict[str, Any]:
    """Read live ounce/channel/FX references from the gold sidecar."""

    if not path:
        return {}
    try:
        document = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return {}
    if not isinstance(document, Mapping):
        return {}
    fair = document.get("fair_value")
    fair = fair if isinstance(fair, Mapping) else {}
    context: dict[str, Any] = {}
    for key in (
        "xau_eff_usd",
        "fx_eff_toman",
        "channel_price_toman",
        "usdt_herat_spread_bps",
        "coin_imam_bubble_bps",
    ):
        value = fair.get(key)
        if value is None:
            value = document.get(key)
        if value is not None:
            context[key] = value
    return context


def _tradingview_row(item: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "country": item.get("country"),
        "title": item.get("title") or item.get("event"),
        "date": item.get("date") or item.get("time"),
        "importance": (
            item.get("importance")
            if item.get("importance") is not None
            else item.get("volatility")
        ),
        "actual": item.get("actual"),
        "forecast": item.get("forecast"),
        "previous": item.get("previous"),
        "unit": item.get("unit"),
        "source": "tradingview",
    }


def fetch_tradingview_calendar(
    now: datetime,
    *,
    timeout: float = DEFAULT_TIMEOUT,
    fetch_text: Callable[[str, float], str] = fetch_http,
) -> list[dict[str, Any]]:
    """All High/Medium events for every covered country in the study window."""

    start = now - timedelta(days=CALENDAR_PAST_DAYS)
    end = now + timedelta(days=CALENDAR_FUTURE_DAYS)
    query = urllib.parse.urlencode(
        {
            "from": start.strftime("%Y-%m-%dT%H:%M:%S.000Z"),
            "to": end.strftime("%Y-%m-%dT%H:%M:%S.000Z"),
            "countries": ",".join(FETCH_COUNTRIES),
        }
    )
    body = fetch_text(f"{TRADINGVIEW_URL}?{query}", timeout)
    try:
        payload = json.loads(body)
    except (TypeError, ValueError) as exc:
        raise MacroFetchError("TradingView calendar returned non-JSON") from exc
    rows = payload.get("result") if isinstance(payload, Mapping) else payload
    if not isinstance(rows, list):
        raise MacroFetchError("TradingView calendar payload has no rows")
    return [
        _tradingview_row(item)
        for item in rows
        if isinstance(item, Mapping) and (item.get("title") or item.get("event"))
    ]


def fetch_faireconomy_calendar(
    now: datetime,
    *,
    timeout: float = DEFAULT_TIMEOUT,
    fetch_text: Callable[[str, float], str] = fetch_http,
) -> list[dict[str, Any]]:
    """Weekly JSON fallback/enrichment with actual/forecast/previous values."""

    body = fetch_text(FAIRECONOMY_URL, timeout)
    try:
        payload = json.loads(body)
    except (TypeError, ValueError) as exc:
        raise MacroFetchError("Faireconomy calendar returned non-JSON") from exc
    rows = payload.get("events") if isinstance(payload, Mapping) else payload
    if not isinstance(rows, list):
        raise MacroFetchError("Faireconomy calendar payload has no rows")
    events: list[dict[str, Any]] = []
    for item in rows:
        if not isinstance(item, Mapping) or not item.get("title"):
            continue
        events.append(
            {
                "country": item.get("country"),
                "title": item.get("title"),
                "date": item.get("date"),
                "importance": item.get("impact"),
                "actual": item.get("actual"),
                "forecast": item.get("forecast"),
                "previous": item.get("previous"),
                "unit": item.get("unit"),
                "source": "faireconomy",
            }
        )
    return events


def _event_merge_key(event: Mapping[str, Any]) -> tuple[str, str, int]:
    return (
        str(event.get("country") or ""),
        normalize_event_title(event.get("title")),
        int(event.get("event_epoch") or 0) // 3600,
    )


def merge_calendar_events(
    *groups: Iterable[Mapping[str, Any]],
) -> list[dict[str, Any]]:
    """Merge providers, keeping the richest row per country/title/hour."""

    merged: dict[tuple[str, str, int], dict[str, Any]] = {}
    for group in groups:
        for row in group or ():
            event = normalize_calendar_event(row)
            if event is None:
                continue
            key = _event_merge_key(event)
            existing = merged.get(key)
            if existing is None:
                merged[key] = event
                continue
            for field in ("actual", "forecast", "previous"):
                if existing.get(field) is None and event.get(field) is not None:
                    existing[field] = event[field]
                    existing[f"{field}_text"] = event.get(f"{field}_text", "—")
            if not existing.get("unit") and event.get("unit"):
                existing["unit"] = event["unit"]
    return sorted(
        merged.values(), key=lambda item: int(item.get("event_epoch") or 0)
    )


def _google_news_url(query: str, *, hl: str, gl: str, ceid: str) -> str:
    return f"{GOOGLE_NEWS_URL}?" + urllib.parse.urlencode(
        {"q": query, "hl": hl, "gl": gl, "ceid": ceid}
    )


def fetch_news_items(
    now: datetime,
    *,
    timeout: float = DEFAULT_TIMEOUT,
    fetch_text: Callable[[str, float], str] = fetch_http,
) -> tuple[list[dict[str, Any]], list[str]]:
    """Iran, macro & global-equity Google News feeds; advisory on failure.

    The eleven feeds are fetched by a small thread pool so the whole refresh
    stays under the dashboard's latency budget, while results are still
    consumed in submission order (fully deterministic).
    """

    feeds = (
        tuple(
            (_google_news_url(q, hl="fa", gl="IR", ceid="IR:fa"), "Google News فارسی")
            for q in IRAN_NEWS_QUERIES
        )
        + tuple(
            (_google_news_url(q, hl="fa", gl="IR", ceid="IR:fa"), "Google News فارسی")
            for q in EQUITY_NEWS_QUERIES_FA
        )
        + tuple(
            (_google_news_url(q, hl="en-US", gl="US", ceid="US:en"), "Google News")
            for q in GLOBAL_NEWS_QUERIES + EQUITY_NEWS_QUERIES_EN
        )
    )
    bodies: list[tuple[str | None, str]] = []
    with concurrent.futures.ThreadPoolExecutor(
        max_workers=NEWS_FETCH_WORKERS
    ) as executor:
        futures = [executor.submit(fetch_text, url, timeout) for url, _ in feeds]
        for future in futures:
            try:
                bodies.append((future.result(), ""))
            except Exception as exc:  # noqa: BLE001 - provider failures stay advisory
                bodies.append((None, type(exc).__name__))

    items: list[dict[str, Any]] = []
    warnings: list[str] = []
    seen_titles: set[str] = set()
    for (_url, source), (body, error_name) in zip(feeds, bodies):
        if body is None:
            warnings.append(
                f"خبر {source} در دسترس نبود ({error_name or 'MacroFetchError'})"
            )
            continue
        for parsed in parse_news_feed(body, source=source, now=now):
            title_key = str(parsed.get("title") or "").strip().lower()
            if title_key and title_key in seen_titles:
                continue
            if title_key:
                seen_titles.add(title_key)
            items.append(parsed)
    return items, warnings



def _read_cached_document(path: Path) -> dict[str, Any]:
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return {}
    if not isinstance(document, dict):
        return {}
    if document.get("schema_version") != MACRO_INTELLIGENCE_SCHEMA:
        return {}
    return document


def _cached_calendar_events(document: Mapping[str, Any]) -> list[dict[str, Any]]:
    calendar = document.get("calendar")
    calendar = calendar if isinstance(calendar, Mapping) else {}
    rows = calendar.get("events") or calendar.get("rows") or []
    return [dict(row) for row in rows if isinstance(row, Mapping)]


def _cached_news_items(document: Mapping[str, Any]) -> list[dict[str, Any]]:
    news = document.get("news")
    news = news if isinstance(news, Mapping) else {}
    items = news.get("items") or news.get("digest") or []
    return [dict(item) for item in items if isinstance(item, Mapping)]


def _cached_global_markets(document: Mapping[str, Any]) -> list[dict[str, Any]]:
    board = document.get("global_markets")
    board = board if isinstance(board, Mapping) else {}
    quotes = board.get("quotes") or []
    return [dict(quote) for quote in quotes if isinstance(quote, Mapping)]


def refresh(
    *,
    output_path: str | Path = DEFAULT_OUTPUT_PATH,
    gold_sidecar_path: str | Path | None = DEFAULT_GOLD_SIDECAR_PATH,
    custom_iran_events: str | Path | None = DEFAULT_CUSTOM_IRAN_EVENTS,
    timeout: float = DEFAULT_TIMEOUT,
    now: datetime | None = None,
    fetch_text: Callable[[str, float], str] = fetch_http,
    post_json: Callable[[str, Mapping[str, Any], float], str] | None = None,
) -> dict[str, Any]:
    """Fetch every feed, build the document, publish it, and return it."""

    observed_at = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    target = Path(output_path)
    cached = _read_cached_document(target)
    warnings: list[str] = []

    # An injected ``fetch_text`` means we are under test (or fully offline):
    # never reach the real scanner, route the POST through the stub instead.
    injected = fetch_text is not fetch_http
    if post_json is not None:
        global_post: Callable[[str, Mapping[str, Any], float], str] | None = post_json
    elif injected:
        global_post = None
    else:
        global_post = post_http_json

    calendar_events: list[dict[str, Any]] = []
    sources: dict[str, Any] = {
        "tradingview": "unknown",
        "faireconomy": "unknown",
        "google_news": "unknown",
        "global_markets": "unknown",
        "cache_used": False,
    }
    try:
        tradingview_rows = fetch_tradingview_calendar(
            observed_at, timeout=timeout, fetch_text=fetch_text
        )
        sources["tradingview"] = "ok"
    except Exception as exc:  # noqa: BLE001 - a provider outage must fail open
        tradingview_rows = []
        sources["tradingview"] = "error"
        warnings.append(f"تقویم TradingView در دسترس نبود ({type(exc).__name__})")
    try:
        faireconomy_rows = fetch_faireconomy_calendar(
            observed_at, timeout=timeout, fetch_text=fetch_text
        )
        sources["faireconomy"] = "ok"
    except Exception as exc:  # noqa: BLE001
        faireconomy_rows = []
        sources["faireconomy"] = "error"
        warnings.append(f"تقویم Faireconomy در دسترس نبود ({type(exc).__name__})")
    if tradingview_rows or faireconomy_rows:
        calendar_events = merge_calendar_events(tradingview_rows, faireconomy_rows)

    global_rows: list[dict[str, Any]] = []
    try:
        if global_post is not None:
            global_rows = fetch_tradingview_global_markets(
                timeout=timeout, post_json=global_post
            )
        else:
            global_rows = parse_tradingview_scanner_payload(
                fetch_text(TRADINGVIEW_SCANNER_URL, timeout)
            )
        sources["global_markets"] = "ok" if global_rows else "empty"
    except Exception as exc:  # noqa: BLE001 - the board is advisory, never fatal
        global_rows = []
        sources["global_markets"] = "error"
        warnings.append(
            f"بازارهای جهانی TradingView در دسترس نبود ({type(exc).__name__})"
        )

    news_items, news_warnings = fetch_news_items(
        observed_at, timeout=timeout, fetch_text=fetch_text
    )
    warnings.extend(news_warnings)
    sources["google_news"] = "ok" if news_items else "error"

    if not calendar_events:
        cached_events = _cached_calendar_events(cached)
        if cached_events:
            calendar_events = cached_events
            sources["cache_used"] = True
    if not news_items:
        cached_news = _cached_news_items(cached)
        if cached_news:
            news_items = cached_news
            sources["cache_used"] = True
    if not global_rows:
        cached_quotes = _cached_global_markets(cached)
        if cached_quotes:
            global_rows = cached_quotes
            sources["global_markets"] = "cached"
            sources["cache_used"] = True

    fetch_warning = "؛ ".join(warnings) if warnings else None
    if sources["cache_used"]:
        fetch_warning = (
            f"{fetch_warning}؛ استفاده از نسخه کش‌شده قبلی"
            if fetch_warning
            else "استفاده از نسخه کش‌شده قبلی"
        )

    document = build_macro_event_intelligence(
        events=calendar_events,
        news_items=news_items,
        global_markets=global_rows,
        now=observed_at,
        gold_context=load_gold_context(gold_sidecar_path),
        custom_iran_events=load_custom_iran_events(custom_iran_events),
        fetch_warning=fetch_warning,
        sources=sources,
    )
    write_macro_sidecar_atomic(target, document)
    return document


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Refresh the private gold macro/geopolitical event sidecar."
    )
    parser.add_argument("--output-path", default=DEFAULT_OUTPUT_PATH)
    parser.add_argument("--gold-sidecar-path", default=DEFAULT_GOLD_SIDECAR_PATH)
    parser.add_argument("--custom-iran-events", default=DEFAULT_CUSTOM_IRAN_EVENTS)
    parser.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    document = refresh(
        output_path=args.output_path,
        gold_sidecar_path=args.gold_sidecar_path,
        custom_iran_events=args.custom_iran_events,
        timeout=args.timeout,
    )
    calendar = document.get("calendar") or {}
    news = document.get("news") or {}
    global_markets = document.get("global_markets") or {}
    print(
        json.dumps(
            {
                "output_path": str(args.output_path),
                "status": document.get("status"),
                "spotlight_events": len(document.get("spotlight_events") or []),
                "calendar_rows": calendar.get("row_count", 0),
                "iran_domestic_events": (document.get("iran_domestic") or {}).get(
                    "count", 0
                ),
                "news_items": len(news.get("digest") or []),
                "global_markets": global_markets.get("status"),
                "global_market_quotes": len(global_markets.get("quotes") or []),
                "fetch_warning": document.get("fetch_warning"),
            },
            ensure_ascii=False,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

