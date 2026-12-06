"""CLI for Phase 2B isolated read-only Bubble Lab Live Shadow Mode.

Modes:
    --train-bundle   Train & save frozen bundle from research parquet archive
    --forward-smoke  Score unseen post-archive bars from live Postgres tail
    --tick           Sync tail, settle matured rows, emit live bar, update scoreboard
    --report         Regenerate shadow_scoreboard.{json,md} from ledger only
"""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
import math
from pathlib import Path
import sys
import tempfile
import time
from typing import Any

import numpy as np

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from core.market_intelligence import bubble_lab_calendar as cal  # noqa: E402
from core.market_intelligence import bubble_lab_shadow as shadow  # noqa: E402
from core.market_intelligence.bubble_lab_tape import (  # noqa: E402
    build_lab_bar_dataset,
    build_unified_event_tape,
)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Bubble Pattern Lab Phase 2B Read-Only Live Shadow Mode"
    )
    parser.add_argument("--shadow-dir", default=str(shadow.DEFAULT_SHADOW_DIR))
    parser.add_argument(
        "--data-dir",
        default="/srv/trading-bot/market-data/research-models/bubble-pattern-lab/data",
    )
    parser.add_argument(
        "--prod-ledger", default=str(shadow.DEFAULT_PROD_LEDGER_PATH)
    )
    parser.add_argument("--merge-tail-cache", action="store_true")
    parser.add_argument("--horizons", default=",".join(shadow.SHADOW_PASS_HORIZONS))
    parser.add_argument("--lookback-days", type=int, default=10)
    parser.add_argument("--embargo-seconds", type=int, default=86_400)
    parser.add_argument("--ttm-epochs", type=int, default=6)
    parser.add_argument("--ttm-max-windows", type=int, default=4_000)
    parser.add_argument("--n-jobs", type=int, default=12)
    parser.add_argument("--seed", type=int, default=0)
    parser.add_argument("--train-bundle", action="store_true")
    parser.add_argument("--forward-smoke", action="store_true")
    parser.add_argument("--tick", action="store_true")
    parser.add_argument("--report", action="store_true")
    parser.add_argument("--quiet", action="store_true")
    return parser.parse_args(argv)


def _log(msg: str, *, quiet: bool = False) -> None:
    if not quiet:
        print(f"[bubble-shadow] {msg}", flush=True)


def _write_scoreboard(
    shadow_dir: Path, prod_ledger_path: Path | None = shadow.DEFAULT_PROD_LEDGER_PATH
) -> dict[str, Any]:
    ledger_path = shadow_dir / "shadow_ledger.sqlite3"
    scoreboard = shadow.build_shadow_scoreboard(ledger_path, pre_maturity_only=True)
    shadow._atomic_write_text(
        shadow_dir / "shadow_scoreboard.json",
        json.dumps(scoreboard, indent=2, ensure_ascii=False) + "\n",
    )
    shadow._atomic_write_text(
        shadow_dir / "shadow_scoreboard.md",
        shadow.render_shadow_scoreboard_md(scoreboard),
    )
    live_vs_prod = shadow.build_live_vs_prod_report(
        ledger_path, prod_ledger_path, pre_maturity_only=True
    )
    shadow._atomic_write_text(
        shadow_dir / "live_vs_prod_report.json",
        json.dumps(live_vs_prod, indent=2, ensure_ascii=False) + "\n",
    )
    shadow._atomic_write_text(
        shadow_dir / "live_vs_prod_report.md",
        shadow.render_live_vs_prod_md(live_vs_prod),
    )
    return scoreboard


def _cmd_train_bundle(args: argparse.Namespace) -> int:
    shadow_dir = Path(args.shadow_dir)
    data_dir = Path(args.data_dir)
    offers_p = data_dir / "offers.parquet"
    quotes_p = data_dir / "quotes.parquet"
    if not offers_p.exists() or not quotes_p.exists():
        raise SystemExit(f"missing parquet exports in {data_dir}")
    horizons = tuple(h.strip() for h in args.horizons.split(",") if h.strip())
    quiet = bool(args.quiet)
    if args.merge_tail_cache:
        tail_dir = shadow_dir / "tail_cache"
        shadow.sync_live_postgres_tail(tail_dir, lookback_days=int(args.lookback_days))
        with tempfile.TemporaryDirectory(dir=shadow_dir, prefix=".train_merge_") as tmp_dir:
            m_offers, m_quotes, m_stats = shadow.merge_archive_and_tail(
                data_dir, tail_dir, tmp_dir
            )
            _log(
                f"merged archive+tail: offers={m_stats['archive_offers']}->{m_stats['merged_offers']} "
                f"quotes={m_stats['archive_quotes']}->{m_stats['merged_quotes']}",
                quiet=quiet,
            )
            tape = build_unified_event_tape(m_offers, m_quotes)
            dataset = build_lab_bar_dataset(tape)
    else:
        _log(f"loading training tape from {data_dir}", quiet=quiet)
        tape = build_unified_event_tape(offers_p, quotes_p)
        dataset = build_lab_bar_dataset(tape)
    _log(f"training frozen bundle for horizons={list(horizons)} bars={dataset.n_bars}", quiet=quiet)
    bundle, ttm_state, meta = shadow.train_shadow_bundle(
        dataset,
        tape,
        horizons=horizons,
        embargo_seconds=int(args.embargo_seconds),
        ttm_epochs=int(args.ttm_epochs),
        ttm_max_windows=int(args.ttm_max_windows),
        n_jobs=int(args.n_jobs),
        seed=int(args.seed),
        progress=(lambda m: _log(m, quiet=quiet)),
    )
    shadow.save_shadow_bundle(shadow_dir, bundle, ttm_state, meta)
    _log(f"saved frozen bundle {meta['bundle_id']} to {shadow_dir}", quiet=quiet)
    return 0


def _cmd_forward_smoke(args: argparse.Namespace) -> int:
    shadow_dir = Path(args.shadow_dir)
    bundle, ttm_state, _ = shadow.load_shadow_bundle(shadow_dir)
    quiet = bool(args.quiet)
    offers_p, quotes_p, sync_stats = shadow.sync_live_postgres_tail(
        shadow_dir / "tail_cache", lookback_days=int(args.lookback_days)
    )
    tape = build_unified_event_tape(offers_p, quotes_p)
    dataset = build_lab_bar_dataset(tape)
    last_train_ep = int(bundle["last_train_bar_epoch"])
    unseen_idx = np.flatnonzero(dataset.bar_end_epoch > last_train_ep)
    if unseen_idx.size == 0:
        _log("no unseen bars strictly after bundle last_train_bar_epoch", quiet=quiet)
        summary = {
            "generated_at_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "bundle_id": bundle["bundle_id"],
            "last_train_bar_epoch": last_train_ep,
            "unseen_bars": 0,
            "sync_stats": sync_stats,
            "horizons": [],
        }
        shadow._atomic_write_text(
            shadow_dir / "shadow_forward_smoke.json",
            json.dumps(summary, indent=2, ensure_ascii=False) + "\n",
        )
        return 0

    preds = shadow.predict_shadow_bars(
        bundle,
        ttm_state,
        dataset,
        tape,
        bar_indices=unseen_idx.tolist(),
        force_pre_maturity=False,
    )
    labels_by_h = cal.label_trading_time_horizons(
        dataset.bar_end_epoch,
        dataset.bubble_bps,
        tuple(cal.horizon_spec(h) for h in bundle["horizons"]),
    )
    bar_ep_to_idx = {int(ep): idx for idx, ep in enumerate(dataset.bar_end_epoch.tolist())}
    stats: dict[tuple[str, str], dict[str, list[float]]] = {}
    for row in preds:
        b_idx = bar_ep_to_idx.get(int(row["bar_end_epoch"]))
        if b_idx is None:
            continue
        lbl = labels_by_h[row["horizon"]]
        if not lbl.matched()[b_idx]:
            continue
        actual = float(lbl.target_change_bps[b_idx])
        if not math.isfinite(actual):
            continue
        bucket = stats.setdefault(
            (row["horizon"], row["model"]),
            {"abs_err": [], "zero_err": [], "brier": [], "dir_hit": []},
        )
        bucket["abs_err"].append(abs(actual - float(row["pred_change_bps"])))
        bucket["zero_err"].append(abs(actual))
        probs = np.asarray(
            [
                row["prob_stable"],
                row["prob_more_negative"],
                row["prob_more_positive"],
                row["prob_toward_parity"],
                row["prob_enter_positive"],
                row["prob_enter_negative"],
            ],
            dtype=np.float64,
        )
        code = int(
            cal.transition_codes(
                np.asarray([float(row["start_bubble_bps"])]),
                np.asarray([actual]),
                float(row["threshold_bps"]),
            )[0]
        )
        if 0 <= code < 6:
            oh = np.zeros(6, dtype=np.float64)
            oh[code] = 1.0
            bucket["brier"].append(float(np.sum((probs - oh) ** 2)))
        if abs(actual) >= float(row["threshold_bps"]):
            bucket["dir_hit"].append(
                float(np.sign(float(row["pred_change_bps"])) == np.sign(actual))
            )

    rows = []
    for (horizon, model_name), bucket in sorted(
        stats.items(), key=lambda kv: (cal.horizon_spec(kv[0][0])[1], kv[0][1])
    ):
        mae = float(np.mean(bucket["abs_err"]))
        z_mae = float(np.mean(bucket["zero_err"]))
        rows.append(
            {
                "horizon": horizon,
                "model": model_name,
                "matured_bars": len(bucket["abs_err"]),
                "mae_bps": round(mae, 2),
                "zero_mae_bps": round(z_mae, 2),
                "skill_pct": round(100.0 * (1.0 - mae / z_mae), 2) if z_mae > 0 else 0.0,
                "dir_acc": round(float(np.mean(bucket["dir_hit"])), 3)
                if bucket["dir_hit"]
                else None,
                "transition_brier": round(float(np.mean(bucket["brier"])), 4)
                if bucket["brier"]
                else None,
            }
        )
    summary = {
        "generated_at_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "bundle_id": bundle["bundle_id"],
        "last_train_bar_epoch": last_train_ep,
        "unseen_bars": int(unseen_idx.size),
        "first_unseen_bar_epoch": int(dataset.bar_end_epoch[int(unseen_idx[0])]),
        "last_unseen_bar_epoch": int(dataset.bar_end_epoch[int(unseen_idx[-1])]),
        "sync_stats": sync_stats,
        "horizons": rows,
    }
    shadow._atomic_write_text(
        shadow_dir / "shadow_forward_smoke.json",
        json.dumps(summary, indent=2, ensure_ascii=False) + "\n",
    )
    _log(
        f"forward-smoke: unseen_bars={summary['unseen_bars']} "
        f"scored_pairs={len(rows)} saved to shadow_forward_smoke.json",
        quiet=quiet,
    )
    return 0


def _cmd_tick(args: argparse.Namespace) -> int:
    shadow_dir = Path(args.shadow_dir)
    started_utc = datetime.now(timezone.utc).isoformat(timespec="seconds")
    quiet = bool(args.quiet)
    bundle, ttm_state, _ = shadow.load_shadow_bundle(shadow_dir)
    ledger_path = shadow_dir / "shadow_ledger.sqlite3"
    bundle_id = str(bundle["bundle_id"])
    try:
        offers_p, quotes_p, sync_stats = shadow.sync_live_postgres_tail(
            shadow_dir / "tail_cache", lookback_days=int(args.lookback_days)
        )
        tape = build_unified_event_tape(offers_p, quotes_p)
        dataset = build_lab_bar_dataset(tape)
        now_ep = int(time.time())
        completed = np.flatnonzero(dataset.bar_end_epoch <= now_ep)
        target_bar = int(completed[-1]) if completed.size else int(dataset.n_bars - 1)
        latest_bar_ep = int(dataset.bar_end_epoch[target_bar]) if dataset.n_bars else None
        rows = (
            shadow.predict_shadow_bars(
                bundle,
                ttm_state,
                dataset,
                tape,
                bar_indices=[target_bar],
                emitted_epoch=now_ep,
            )
            if dataset.n_bars
            else []
        )
        with shadow.ShadowLedger(ledger_path) as ledger:
            settled = ledger.settle_matured_predictions(dataset)
            inserted = ledger.record_predictions(rows)
            ledger.log_run(
                started_at_utc=started_utc,
                finished_at_utc=datetime.now(timezone.utc).isoformat(timespec="seconds"),
                status="OK",
                bundle_id=bundle_id,
                latest_bar_epoch=latest_bar_ep,
                offers_total=sync_stats["offers_total"],
                quotes_total=sync_stats["quotes_total"],
                inserted_rows=inserted,
                settled_rows=settled,
                message=f"offers_new={sync_stats['offers_new']} quotes_new={sync_stats['quotes_new']}",
            )
        _write_scoreboard(shadow_dir, Path(args.prod_ledger) if args.prod_ledger else None)
        _log(
            f"tick OK bar={latest_bar_ep} inserted={inserted} settled={settled} "
            f"offers_total={sync_stats['offers_total']}",
            quiet=quiet,
        )
        return 0
    except Exception as exc:
        with shadow.ShadowLedger(ledger_path) as ledger:
            ledger.log_run(
                started_at_utc=started_utc,
                finished_at_utc=datetime.now(timezone.utc).isoformat(timespec="seconds"),
                status="ERROR",
                bundle_id=bundle_id,
                latest_bar_epoch=None,
                offers_total=None,
                quotes_total=None,
                inserted_rows=0,
                settled_rows=0,
                message=str(exc)[:400],
            )
        raise


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    if args.train_bundle:
        rc = _cmd_train_bundle(args)
        if rc != 0:
            return rc
    if args.forward_smoke:
        rc = _cmd_forward_smoke(args)
        if rc != 0:
            return rc
    if args.tick:
        rc = _cmd_tick(args)
        if rc != 0:
            return rc
    if args.report or not (args.train_bundle or args.forward_smoke or args.tick):
        _write_scoreboard(
            Path(args.shadow_dir),
            Path(args.prod_ledger) if args.prod_ledger else None,
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
