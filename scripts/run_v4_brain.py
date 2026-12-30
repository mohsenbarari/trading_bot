#!/usr/bin/env python3
"""Run one isolated V4.0.1 live prediction + settlement cycle under /srv/trading-bot/market-data/v4-brain/."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import sys

os.environ.setdefault("OMP_NUM_THREADS", "1")
os.environ.setdefault("OPENBLAS_NUM_THREADS", "1")
os.environ.setdefault("MKL_NUM_THREADS", "1")

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from core.market_intelligence.v4_brain.anti_bug_locks import run_clean_room_audit  # noqa: E402
from core.market_intelligence.v4_brain.contracts import V4_DATA_DIR, v4_brain_lock  # noqa: E402
from core.market_intelligence.v4_brain.v4_live_runner import run_v4_live_cycle  # noqa: E402


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--enable-ai", action="store_true")
    parser.add_argument("--no-ai", action="store_true")
    parser.add_argument("--no-refresh", action="store_true")
    parser.add_argument("--audit", action="store_true")
    args = parser.parse_args()

    with v4_brain_lock(V4_DATA_DIR, blocking=False) as got:
        if not got:
            print(json.dumps({"status": "LOCKED_SKIP", "reason": "another v4 train/run process holds .v4_brain.lock"}))
            return

        snap = run_v4_live_cycle(
            enable_ai=(args.enable_ai and not args.no_ai),
            refresh_feeds=not args.no_refresh,
        )
        out: dict = {"cycle": snap}
        exit_code = 0
        if args.audit:
            audit = run_clean_room_audit()
            out["clean_room_audit"] = audit
            if not audit.get("all_passed"):
                exit_code = 2
        print(json.dumps(out, ensure_ascii=False, indent=2, allow_nan=False))
        if exit_code != 0:
            sys.exit(exit_code)


if __name__ == "__main__":
    main()
