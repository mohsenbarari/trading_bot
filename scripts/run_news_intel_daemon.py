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

from core.market_intelligence.macro_calendar_engine import (  # noqa: E402
    run_event_clock_sniper_poll,
    run_macro_calendar_cycle,
)
from core.market_intelligence.news_intel import (  # noqa: E402
    DEFAULT_DAILY_CALL_CAP,
    DEFAULT_MACRO_SIDECAR,
    DEFAULT_MAX_CALLS_PER_CYCLE,
    DEFAULT_OHLCV_DB,
    build_news_dashboard_summary,
    run_news_intel_cycle,
)
from core.market_intelligence.news_telegram_publisher import (  # noqa: E402
    publish_pending_telegram_alerts,
)
from core.market_intelligence.v33_brain.contracts import (  # noqa: E402
    DEFAULT_MACRO_CALENDAR_DB,
    DEFAULT_MACRO_CALENDAR_LATEST_JSON,
    DEFAULT_NEWS_DB,
    DEFAULT_NEWS_ENV_PATH,
    DEFAULT_NEWS_LATEST_JSON,
    DEFAULT_VIP_TELEGRAM_LATEST_JSON,
)
from core.market_intelligence.vip_telegram_publisher import (  # noqa: E402
    run_vip_telegram_cycle,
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
    parser.add_argument("--skip-telegram", action="store_true", help="Skip Telegram channel publishing")
    parser.add_argument(
        "--skip-macro-calendar",
        action="store_true",
        help="Skip the Phase 0B macro calendar / equity watch cycle",
    )
    parser.add_argument(
        "--force-macro-calendar",
        action="store_true",
        help="Force a full 35-day macro calendar refresh now",
    )
    parser.add_argument(
        "--sniper-only",
        action="store_true",
        help="Run one event-clock sniper poll and print JSON, then exit",
    )
    parser.add_argument(
        "--macro-calendar-db", default=str(DEFAULT_MACRO_CALENDAR_DB)
    )
    parser.add_argument(
        "--macro-calendar-json", default=str(DEFAULT_MACRO_CALENDAR_LATEST_JSON)
    )
    parser.add_argument(
        "--vip-telegram-dry-run",
        action="store_true",
        help="Run the Phase 5 VIP Telegram desk in dry-run preview mode and exit (zero HTTP calls)",
    )
    parser.add_argument(
        "--skip-vip-telegram",
        action="store_true",
        help="Skip the Phase 5 VIP Telegram desk inside --tick",
    )
    parser.add_argument(
        "--vip-telegram-live",
        action="store_true",
        help="Explicitly allow live Phase 5 VIP Telegram delivery (otherwise respects VIP_TG_LIVE_ENABLED=1, defaulting to dry-run)",
    )
    parser.add_argument(
        "--vip-telegram-force",
        default="",
        help="Comma-separated Phase 5 VIP post types to force preview/send",
    )
    parser.add_argument(
        "--vip-telegram-json", default=str(DEFAULT_VIP_TELEGRAM_LATEST_JSON)
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)

    if args.sniper_only:
        sniper = run_event_clock_sniper_poll(args.macro_calendar_db)
        print(json.dumps(sniper, ensure_ascii=False, indent=2))
        return 0

    if args.vip_telegram_dry_run:
        forced_types = [
            p.strip()
            for p in str(args.vip_telegram_force or "").split(",")
            if p.strip()
        ]
        vip_preview = run_vip_telegram_cycle(
            news_db_path=args.news_db,
            macro_calendar_db_path=args.macro_calendar_db,
            macro_calendar_json_path=args.macro_calendar_json,
            ohlcv_db_path=args.ohlcv_db,
            latest_json_path=args.vip_telegram_json,
            env_path=args.env_path,
            dry_run=True,
            force_post_types=forced_types,
        )
        print(json.dumps(vip_preview, ensure_ascii=False, indent=2))
        return 0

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

    # ---- Phase 0B: 35-day macro calendar / equity watch / event clock -------
    # Run BEFORE news scraping so approaching Tier-1 calendar events feed
    # directly into this tick's dynamic news radar & LLM scenario context.
    macro_cycle: dict[str, object] = {"status": "SKIPPED"}
    if not args.skip_macro_calendar and not args.settle_only:
        try:
            macro_summary = run_macro_calendar_cycle(
                db_path=args.macro_calendar_db,
                latest_json_path=args.macro_calendar_json,
                sidecar_path=args.sidecar_path,
                force=bool(args.force_macro_calendar),
            )
            macro_cycle = dict(
                macro_summary.get("last_cycle") or {"status": "OK"}
            )
        except Exception as exc:  # noqa: BLE001 - calendar must never break a run
            macro_cycle = {"status": f"ERROR:{type(exc).__name__}"}

    summary = run_news_intel_cycle(
        db_path=args.news_db,
        latest_json_path=args.latest_json,
        env_path=args.env_path,
        ohlcv_db_path=args.ohlcv_db,
        sidecar_path=args.sidecar_path,
        macro_calendar_db_path=args.macro_calendar_db,
        scrape=scrape,
        analyze=analyze,
        settle=settle,
        daily_call_cap=int(args.daily_cap),
        max_calls_per_cycle=int(args.max_calls),
    )
    tg_cycle: dict[str, object] = {"status": "SKIPPED"}

    if analyze and not args.skip_telegram:
        tg_cycle = publish_pending_telegram_alerts(
            args.news_db, env_path=args.env_path, ohlcv_db_path=args.ohlcv_db
        )

    # ---- Phase 5: Unified VIP Telegram Intelligence Desk -------------------
    # Safe by default: runs strictly in dry-run preview mode until the owner
    # sets VIP_TG_LIVE_ENABLED=1 (or passes --vip-telegram-live). Shares the
    # telegram_dispatches ledger with news_telegram_publisher (zero duplicates).
    vip_tg_cycle: dict[str, object] = {"status": "SKIPPED"}
    if not args.skip_vip_telegram and not args.skip_telegram and not args.settle_only:
        try:
            forced_types = [
                p.strip()
                for p in str(args.vip_telegram_force or "").split(",")
                if p.strip()
            ]
            vip_summary = run_vip_telegram_cycle(
                news_db_path=args.news_db,
                macro_calendar_db_path=args.macro_calendar_db,
                macro_calendar_json_path=args.macro_calendar_json,
                ohlcv_db_path=args.ohlcv_db,
                latest_json_path=args.vip_telegram_json,
                env_path=args.env_path,
                live=True if args.vip_telegram_live else None,
                force_post_types=forced_types,
            )
            vip_tg_cycle = {
                "status": vip_summary.get("status"),
                "dry_run": vip_summary.get("dry_run"),
                "mode_reason": vip_summary.get("mode_reason"),
                "counts": vip_summary.get("counts"),
            }
        except Exception as exc:  # noqa: BLE001 - VIP desk never breaks daemon
            vip_tg_cycle = {"status": f"ERROR:{type(exc).__name__}"}

    compact = {
        "available": summary.get("available"),
        "last_cycle": summary.get("last_cycle"),
        "telegram_cycle": tg_cycle,
        "vip_telegram_cycle": vip_tg_cycle,
        "macro_calendar_cycle": macro_cycle,
        "counts": summary.get("counts"),
        "budget": summary.get("budget"),
        "combined_shock_multiplier": summary.get("combined_shock_multiplier"),
    }
    print(json.dumps(compact, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
