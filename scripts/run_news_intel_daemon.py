#!/usr/bin/env python3
"""Continuous News Intelligence CLI runner for systemd (`pod-news-intel.timer`).

Pure stdlib entrypoint running under `/usr/bin/python3`. Scrapes verified public
Telegram channels and global/Iran RSS feeds, deduplicates & CPU-filters items,
analyzes pending clusters with Gemini 4 Hydrogen under strict daily caps,
settles historical +30m/+60m/+4h/+24h market impacts against closed 5m OHLCV
bars, and writes an atomic latest summary JSON.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from core.market_intelligence.news_intel import (  # noqa: E402
    DEFAULT_DAILY_CALL_CAP,
    DEFAULT_MACRO_SIDECAR,
    DEFAULT_MAX_CALLS_PER_CYCLE,
    DEFAULT_NEWS_DB,
    DEFAULT_NEWS_ENV_PATH,
    DEFAULT_NEWS_LATEST_JSON,
    DEFAULT_OHLCV_DB,
    build_news_dashboard_summary,
    run_news_intel_cycle,
)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Continuous News Intelligence & Market Impact Tracker CLI"
    )
    parser.add_argument(
        "--tick",
        action="store_true",
        help="Run one full scrape + Gemini 4 Hydrogen analysis + OHLCV settlement cycle",
    )
    parser.add_argument(
        "--scrape-only",
        action="store_true",
        help="Scrape, CPU-filter, deduplicate, and settle without calling Gemini",
    )
    parser.add_argument(
        "--settle-only",
        action="store_true",
        help="Settle pending OHLCV market impacts without scraping or Gemini calls",
    )
    parser.add_argument(
        "--summary",
        action="store_true",
        help="Print current DB summary JSON and exit",
    )
    parser.add_argument("--news-db", default=str(DEFAULT_NEWS_DB))
    parser.add_argument("--latest-json", default=str(DEFAULT_NEWS_LATEST_JSON))
    parser.add_argument("--env-path", default=str(DEFAULT_NEWS_ENV_PATH))
    parser.add_argument("--ohlcv-db", default=str(DEFAULT_OHLCV_DB))
    parser.add_argument("--sidecar-path", default=str(DEFAULT_MACRO_SIDECAR))
    parser.add_argument("--daily-cap", type=int, default=DEFAULT_DAILY_CALL_CAP)
    parser.add_argument("--max-calls", type=int, default=DEFAULT_MAX_CALLS_PER_CYCLE)
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)

    if args.summary and not (args.tick or args.scrape_only or args.settle_only):
        summary = build_news_dashboard_summary(args.news_db)
        print(json.dumps(summary, ensure_ascii=False, indent=2))
        return 0

    scrape = True
    analyze = True
    settle = True
    if args.scrape_only:
        analyze = False
    elif args.settle_only:
        scrape = False
        analyze = False
    elif not args.tick:
        # Default action runs full cycle when invoked without flags
        pass

    summary = run_news_intel_cycle(
        db_path=args.news_db,
        latest_json_path=args.latest_json,
        env_path=args.env_path,
        ohlcv_db_path=args.ohlcv_db,
        sidecar_path=args.sidecar_path,
        scrape=scrape,
        analyze=analyze,
        settle=settle,
        daily_call_cap=int(args.daily_cap),
        max_calls_per_cycle=int(args.max_calls),
    )
    compact = {
        "available": summary.get("available"),
        "last_cycle": summary.get("last_cycle"),
        "counts": summary.get("counts"),
        "budget": summary.get("budget"),
        "combined_shock_multiplier": summary.get("combined_shock_multiplier"),
    }
    print(json.dumps(compact, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
