#!/usr/bin/env python3
"""Isolated Pod V3.2 Live Paper/Shadow Soak CLI (Stage B).

Every live archive is opened strictly read-only.  ``--shadow-dir`` and
``--export-live-evidence`` are fail-closed: refusing live orchestrator,
production-data, incumbent or staging paths with exit code ``2``.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.market_intelligence.pod_v32_training.dataset_builder import (  # noqa: E402
    DEFAULT_MACRO_DB,
    DEFAULT_NEWS_DB,
    DEFAULT_OHLCV_DB,
)
from core.market_intelligence.pod_v32_training.offer_features_fast import (  # noqa: E402
    DEFAULT_OFFERS_TAIL,
)
from core.market_intelligence.pod_v32_training.shadow_runner import (  # noqa: E402
    DEFAULT_BUNDLE_DIR,
    DEFAULT_SHADOW_DIR,
    DEFAULT_V31_LEDGER_DB,
    RUN_MODE_PROSPECTIVE,
    RUN_MODE_REPLAY,
    ShadowLedgerStore,
    build_soak_status,
    export_live_evidence_bundle,
    run_shadow_tick,
    validate_output_file,
    validate_shadow_dir,
)


def _status_payload(shadow_dir: Path, bundle_dir: str) -> dict:
    ledger = shadow_dir / "v32_shadow_ledger.sqlite3"
    if not ledger.exists():
        return {
            "status": "NO_LEDGER",
            "shadow_dir": str(shadow_dir),
            "ttm_enabled": False,
        }
    bundle = None
    try:
        from core.market_intelligence.pod_v32_training.bundle_io import (
            load_staging_bundle,
        )

        bundle = load_staging_bundle(bundle_dir)
    except (FileNotFoundError, OSError, ValueError):
        bundle = None
    store = ShadowLedgerStore(ledger, read_only=True)
    try:
        return build_soak_status(store, bundle, last_market_status="STATUS_ONLY")
    finally:
        store.close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Isolated Pod V3.2 live paper/shadow soak runner"
    )
    parser.add_argument("--once", action="store_true")
    parser.add_argument("--settle-only", action="store_true")
    parser.add_argument("--status", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--origin-epoch", type=int, default=None)
    parser.add_argument("--export-live-evidence", default=None)
    parser.add_argument("--bundle-dir", default=DEFAULT_BUNDLE_DIR)
    parser.add_argument("--shadow-dir", default=DEFAULT_SHADOW_DIR)
    parser.add_argument("--ohlcv-db", default=DEFAULT_OHLCV_DB)
    parser.add_argument("--news-db", default=DEFAULT_NEWS_DB)
    parser.add_argument("--macro-db", default=DEFAULT_MACRO_DB)
    parser.add_argument("--offers-tail", default=str(DEFAULT_OFFERS_TAIL))
    parser.add_argument("--v31-ledger-db", default=DEFAULT_V31_LEDGER_DB)
    parser.add_argument("--n-paths", type=int, default=128)
    parser.add_argument(
        "--run-mode",
        choices=(RUN_MODE_PROSPECTIVE, RUN_MODE_REPLAY),
        default=None,
        help=(
            "PROSPECTIVE: live paper tick; REPLAY: historical backfill. "
            "Default auto-classifies before the shortest 30m target."
        ),
    )
    args = parser.parse_args(argv)

    try:
        shadow_dir = validate_shadow_dir(args.shadow_dir)
    except ValueError as error:
        print(f"REFUSED: {error}", file=sys.stderr)
        return 2
    if args.export_live_evidence:
        try:
            validate_output_file(args.export_live_evidence)
        except ValueError as error:
            print(f"REFUSED: {error}", file=sys.stderr)
            return 2

    if args.status:
        try:
            payload = _status_payload(shadow_dir, args.bundle_dir)
        except ValueError as error:
            print(f"ERROR: {error}", file=sys.stderr)
            return 2
        print(json.dumps(payload, indent=2, sort_keys=True, default=str))
        return 0

    if args.export_live_evidence:
        try:
            summary = export_live_evidence_bundle(
                shadow_dir, args.bundle_dir, args.export_live_evidence
            )
        except (ValueError, OSError) as error:
            print(f"ERROR: {error}", file=sys.stderr)
            return 1
        print(json.dumps(summary, indent=2, sort_keys=True, default=str))
        return 0

    try:
        result = run_shadow_tick(
            bundle_dir=args.bundle_dir,
            shadow_dir=shadow_dir,
            ohlcv_db=args.ohlcv_db,
            news_db=args.news_db,
            macro_db=args.macro_db,
            offers_tail=args.offers_tail,
            v31_ledger_db=args.v31_ledger_db,
            origin_epoch=args.origin_epoch,
            n_paths=args.n_paths,
            dry_run=args.dry_run,
            settle_only=args.settle_only,
            run_mode=args.run_mode,
        )
    except (ValueError, OSError) as error:
        print(f"ERROR: {error}", file=sys.stderr)
        return 1
    print(json.dumps(result, indent=2, sort_keys=True, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
