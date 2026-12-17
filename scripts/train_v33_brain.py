#!/usr/bin/env python3
"""Train and atomically save the production V3.3 Master Brain bundle."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.market_intelligence.v33_brain.trainer import train_and_save_bundle


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Train the V3.3 Master Brain bundle")
    parser.add_argument("--data-dir", default=None)
    parser.add_argument("--models-dir", default=None)
    parser.add_argument("--ohlcv-db", default=None)
    parser.add_argument("--market-store-db", default=None)
    parser.add_argument("--news-db", default=None)
    parser.add_argument("--macro-db", default=None)
    parser.add_argument("--smoke", action="store_true")
    parser.add_argument("--max-origins", type=int, default=None)
    parser.add_argument("--cutoff-epoch", type=int, default=None)
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--verbose", action="store_true")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    summary = train_and_save_bundle(
        data_dir=args.data_dir,
        models_dir=args.models_dir,
        ohlcv_db=args.ohlcv_db,
        market_store_db=args.market_store_db,
        news_db=args.news_db,
        macro_db=args.macro_db,
        smoke=bool(args.smoke),
        max_origins=args.max_origins,
        cutoff_epoch=args.cutoff_epoch,
        verbose=bool(args.verbose),
    )
    if args.json:
        print(json.dumps(summary, ensure_ascii=False, sort_keys=True, allow_nan=False))
    else:
        print(f"V3.3 bundle saved: {summary['bundle_path']}")
        print(f"Metadata: {summary['meta_path']}")
        print(f"SHA256: {summary['bundle_sha256']}")
        print(f"Smoke: {summary['smoke']}  cutoff={summary['cutoff_epoch']}")
        print(f"Runtime: {summary['runtime_sec']}s")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
