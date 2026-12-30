#!/usr/bin/env python3
"""Train the isolated V4.0.1 production model bundle under /srv/trading-bot/market-data/v4-brain/."""

from __future__ import annotations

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

from core.market_intelligence.v4_brain.contracts import V4_DATA_DIR, v4_brain_lock  # noqa: E402
from core.market_intelligence.v4_brain.v4_trainer import train_v4_bundle  # noqa: E402


def main() -> None:
    with v4_brain_lock(V4_DATA_DIR, blocking=False) as got:
        if not got:
            print(json.dumps({"status": "LOCKED_SKIP", "reason": "another v4 train/run process holds .v4_brain.lock"}))
            sys.exit(1)
        meta = train_v4_bundle()
        print(json.dumps(meta, ensure_ascii=False, indent=2, allow_nan=False))


if __name__ == "__main__":
    main()
