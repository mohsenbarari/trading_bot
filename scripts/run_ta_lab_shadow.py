"""CLI wrapper for the isolated TA Lab Shadow + complementary Bubble+TA joint engine.

Usage (isolated lab interpreter only)::

    /srv/trading-bot/market-data/bubble-lab-venv/bin/python \
        scripts/run_ta_lab_shadow.py --mode tick --lookback-hours 72

Never writes to the production snapshot or the Bubble Shadow ledger: it only
reads ``rollup_bars`` / ``shadow_predictions`` read-only and writes isolated
artifacts inside ``--out-dir``.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import Any, Sequence

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from core.market_intelligence import ta_lab_shadow as shadow  # noqa: E402


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Isolated live TA Lab Shadow + Bubble+TA joint engine.",
    )
    parser.add_argument(
        "--mode",
        action="append",
        choices=("train", "tick", "replay"),
        default=None,
        help="Repeatable action; defaults to a single 'tick'.",
    )
    parser.add_argument(
        "--train-bundle",
        action="store_true",
        default=False,
        help="Alias to append the 'train' action.",
    )
    parser.add_argument(
        "--tick",
        action="store_true",
        default=False,
        help="Alias to append the 'tick' action.",
    )
    parser.add_argument(
        "--replay-10d",
        action="store_true",
        default=False,
        help="Alias to append the 'replay' action.",
    )
    parser.add_argument(
        "--db-path",
        default=str(shadow.DEFAULT_OHLCV_DB),
        help="Read-only OHLCV snapshot SQLite path.",
    )
    parser.add_argument(
        "--out-dir",
        default=str(shadow.DEFAULT_TA_SHADOW_DIR),
        help="Directory for bundle/ledger/scoreboard artifacts.",
    )
    parser.add_argument(
        "--bubble-ledger-path",
        default=str(shadow.DEFAULT_BUBBLE_SHADOW_LEDGER),
        help="Read-only Bubble Shadow ledger path for the joint layer.",
    )
    parser.add_argument(
        "--replay-csv",
        default=str(shadow.DEFAULT_REPLAY_10D_CSV),
        help="10-day Bubble replay CSV used by the frozen-cutoff replay.",
    )
    parser.add_argument(
        "--lookback-hours", type=int, default=72, help="Live tick lookback window."
    )
    parser.add_argument(
        "--n-jobs", type=int, default=8, help="LightGBM worker threads."
    )
    parser.add_argument("--seed", type=int, default=0, help="Deterministic model seed.")
    parser.add_argument(
        "--quiet",
        action="store_true",
        default=False,
        help="Suppress the human summary on stdout.",
    )
    return parser


def _log(quiet: bool, message: str) -> None:
    if not quiet:
        print(message, flush=True)


def _summary_line(action: str, payload: dict[str, Any]) -> str:
    if action == "train":
        return (
            f"[ta-shadow] train bundle={payload.get('bundle_id')} "
            f"entries={len(payload.get('entries') or {})} "
            f"skipped={len(payload.get('skipped') or [])}"
        )
    if action == "tick":
        return (
            f"[ta-shadow] tick ta+{payload.get('inserted_ta_rows', 0)}"
            f"/settled{payload.get('settled_ta_rows', 0)} "
            f"joint+{payload.get('inserted_joint_rows', 0)}"
            f"/settled{payload.get('settled_joint_rows', 0)}"
        )
    return (
        f"[ta-shadow] replay bundle={payload.get('bundle_id')} "
        f"evaluated={payload.get('n_evaluated')}/{payload.get('n_rows')}"
    )


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    modes = list(args.mode or [])
    if args.train_bundle and "train" not in modes:
        modes.append("train")
    if args.tick and "tick" not in modes:
        modes.append("tick")
    if args.replay_10d and "replay" not in modes:
        modes.append("replay")
    if not modes:
        modes = ["tick"]
    for action in modes:
        if action == "train":
            payload = shadow.train_ta_shadow_bundle(
                args.db_path,
                args.out_dir,
                n_jobs=args.n_jobs,
                seed=args.seed,
                save=True,
            )
        elif action == "tick":
            payload = shadow.run_ta_shadow_tick(
                args.db_path,
                args.out_dir,
                bubble_ledger_path=args.bubble_ledger_path,
                lookback_hours=args.lookback_hours,
                n_jobs=args.n_jobs,
                seed=args.seed,
            )
        else:
            payload = shadow.run_joint_10d_cutoff_replay(
                args.replay_csv,
                args.db_path,
                args.out_dir,
                n_jobs=args.n_jobs,
                seed=args.seed,
            )
        _log(args.quiet, _summary_line(action, payload))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
