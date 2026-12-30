#!/usr/bin/env python3
"""CLI entrypoint for the standalone 15-second Abshodeh trajectory daemon & SSE server."""

from __future__ import annotations

import argparse
from pathlib import Path
import signal
import sys
import threading

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from core.market_intelligence.abshodeh_trajectory.bundle import (
    DEFAULT_BUNDLE_META_PATH,
    DEFAULT_BUNDLE_PATH,
)
from core.market_intelligence.abshodeh_trajectory.live_daemon import (
    AbshodehTrajectoryEngine,
    DEFAULT_LATEST_JSON_PATH,
    DEFAULT_SESSIONS_DB,
    create_http_server,
)
from core.market_intelligence.abshodeh_trajectory.live_store import DEFAULT_LIVE_LEDGER_DB
from core.market_intelligence.abshodeh_trajectory.offer_stream import DEFAULT_LIVE_MARKET_STORE_DB


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=30488)
    ap.add_argument("--bundle", type=Path, default=DEFAULT_BUNDLE_PATH)
    ap.add_argument("--meta", type=Path, default=DEFAULT_BUNDLE_META_PATH)
    ap.add_argument("--live-store-db", type=Path, default=DEFAULT_LIVE_MARKET_STORE_DB)
    ap.add_argument("--ledger-db", type=Path, default=DEFAULT_LIVE_LEDGER_DB)
    ap.add_argument("--latest-json", type=Path, default=DEFAULT_LATEST_JSON_PATH)
    ap.add_argument("--sessions-db", type=Path, default=DEFAULT_SESSIONS_DB)
    ap.add_argument("--no-auth", action="store_true", help="Disable cookie auth (local dev/tests only)")
    ap.add_argument("--warmup-hours", type=float, default=3.0)
    ap.add_argument("--once", action="store_true", help="Run warmup + single tick and exit")
    args = ap.parse_args()

    engine = AbshodehTrajectoryEngine(
        bundle_path=args.bundle,
        meta_path=args.meta,
        live_store_db=args.live_store_db,
        ledger_db=args.ledger_db,
        latest_json_path=args.latest_json,
    )
    engine.warmup(lookback_hours=args.warmup_hours)

    if args.once:
        engine.step_tick(engine.last_tick_epoch + 15)
        return 0

    stop_event = threading.Event()
    sessions_db = None if args.no_auth else args.sessions_db
    server = create_http_server(
        engine,
        host=args.host,
        port=args.port,
        sessions_db=sessions_db,
    )

    def _handle_sig(signum: int, _frame: object) -> None:
        print(f"[daemon] Received signal {signum}, shutting down...", flush=True)
        stop_event.set()
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, _handle_sig)
    signal.signal(signal.SIGINT, _handle_sig)

    worker = threading.Thread(target=engine.run_forever, args=(stop_event,), daemon=True)
    worker.start()
    print(f"[daemon] Serving HTTP/SSE on http://{args.host}:{args.port}/ (auth={'off' if args.no_auth else 'cookie'})", flush=True)
    try:
        server.serve_forever(poll_interval=0.5)
    finally:
        stop_event.set()
        server.server_close()
        worker.join(timeout=5.0)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
