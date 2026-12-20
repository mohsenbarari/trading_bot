#!/usr/bin/env python3
"""Run one production V3.3 Master Brain live cycle."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.market_intelligence.v33_brain.live_runner import run_live_cycle


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Run the V3.3 Master Brain live cycle")
    parser.add_argument("--data-dir", default=None)
    parser.add_argument("--models-dir", default=None)
    parser.add_argument("--latest-json", default=None)
    parser.add_argument("--ohlcv-db", default=None)
    parser.add_argument("--market-store-db", default=None)
    parser.add_argument("--news-db", default=None)
    parser.add_argument("--macro-db", default=None)
    parser.add_argument("--bootstrap-dbs", action="store_true")
    parser.add_argument("--lab-dir", default=None)
    parser.add_argument("--overwrite-bootstrap", action="store_true")
    parser.add_argument("--settle-only", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--no-llm", action="store_true")
    parser.add_argument("--allow-off-hours-llm", action="store_true")
    parser.add_argument("--origin-epoch", type=int, default=None)
    parser.add_argument("--json", action="store_true")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    result = run_live_cycle(
        data_dir=args.data_dir,
        models_dir=args.models_dir,
        latest_json_path=args.latest_json,
        ohlcv_db=args.ohlcv_db,
        market_store_db=args.market_store_db,
        news_db=args.news_db,
        macro_db=args.macro_db,
        bootstrap_dbs=bool(args.bootstrap_dbs),
        lab_dir=args.lab_dir,
        overwrite_bootstrap=bool(args.overwrite_bootstrap),
        settle_only=bool(args.settle_only),
        dry_run=bool(args.dry_run),
        use_llm=not bool(args.no_llm),
        skip_llm_off_hours=not bool(args.allow_off_hours_llm),
        origin_epoch=args.origin_epoch,
    )
    if args.json:
        print(json.dumps(result, ensure_ascii=False, sort_keys=True, allow_nan=False))
    elif result.get("settle_only"):
        counts = result.get("settlement_counts") or {}
        print(
            "V3.3 settle-only: "
            f"HERAT={counts.get('HERAT', 0)} XAU={counts.get('XAU', 0)} "
            f"ABSHODEH={counts.get('ABSHODEH', 0)} MASTER={counts.get('MASTER', 0)}"
        )
        print(f"Latest closed bar epoch: {result.get('latest_closed_bar_epoch')}")
        print(f"Scorecard settled: {(result.get('scorecard') or {}).get('n_settled', 0)}")
    else:
        print(
            f"V3.3 live cycle origin={result.get('origin_epoch')} "
            f"tehran={result.get('origin_tehran')} "
            f"xau_weekend_closed={result.get('xau_is_weekend_closed')}"
        )
        for h in ("30m", "60m", "120m", "240m"):
            item = (result.get("master_horizons") or {}).get(h) or {}
            print(
                f"  {h}: M2={item.get('pred_return_log_bps')} bps "
                f"direction={item.get('direction')} confidence={item.get('confidence')}"
            )
        print(f"Latest JSON: {result.get('latest_json_path')}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
