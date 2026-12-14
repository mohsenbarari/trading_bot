#!/usr/bin/env python3
"""Isolated V3.2 historical training + walk-forward OOF + holdout CLI.

Every live archive is opened read-only.  The CLI refuses any ``--staging-dir``
outside the allowed staging/temp roots or any incumbent filename.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

DEFAULT_STAGING_DIR = (
    "/srv/trading-bot/market-data/research-models/pod-v32-staging/run_v32_1"
)

ALLOWED_STAGING_ROOTS: tuple[Path, ...] = (
    Path("/srv/trading-bot/market-data/research-models/pod-v32-staging"),
    Path(tempfile.gettempdir()),
    Path.cwd() / "tmp",
)

FORBIDDEN_PATH_PARTS = frozenset(
    {
        "pod-orchestrator",
        "production-data",
        "bubble-pattern-lab-shadow",
        "bubble-pattern-lab",
        "bubble-pattern-lab-v2-final",
        "bubble-pattern-lab-10d-replay-phase2c",
    }
)

INCUMBENT_FILENAMES = frozenset(
    {
        "combined_offers.parquet",
        "offers.parquet",
        "pattern_registry.sqlite3",
        "news_intel.sqlite3",
        "macro_calendar.sqlite3",
        "herat-abshodeh-ohlcv.sqlite3",
    }
)


def validate_staging_dir(path: str | Path) -> Path:
    """Fail-closed staging guard: no live path, no incumbent filename."""

    resolved = Path(path).expanduser().resolve()
    if resolved.name in INCUMBENT_FILENAMES:
        raise ValueError(f"staging dir may not be an incumbent filename: {resolved}")
    for part in resolved.parts:
        if part in FORBIDDEN_PATH_PARTS:
            raise ValueError(f"staging dir may not live under {part!r}: {resolved}")
    for root in ALLOWED_STAGING_ROOTS:
        try:
            root_resolved = root.resolve()
        except OSError:
            continue
        if resolved == root_resolved or root_resolved in resolved.parents:
            return resolved
    raise ValueError(
        "staging dir must live under one of "
        f"{[str(root) for root in ALLOWED_STAGING_ROOTS]}: {resolved}"
    )


def _write_json_atomic(path: Path, payload: object) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(
        json.dumps(payload, indent=2, sort_keys=True, default=str), encoding="utf-8"
    )
    os.replace(temporary, path)
    return path


def _split_summary(plan) -> dict[str, object]:
    return {
        "sessions": len(plan.sessions),
        "warmup_sessions": list(plan.warmup_sessions),
        "dev_sessions": list(plan.dev_sessions),
        "embargo_sessions": list(plan.embargo_sessions),
        "holdout_sessions": list(plan.holdout_sessions),
        "holdout_groups": {key: list(value) for key, value in plan.holdout_groups.items()},
        "folds": [
            {
                "name": fold.name,
                "val": list(fold.val_sessions),
                "val_start_epoch": fold.val_start_epoch,
                "fit_cutoff_epoch": fold.fit_cutoff_epoch,
                "embargo_seconds": fold.val_start_epoch - fold.fit_cutoff_epoch,
                "inner_tr": list(fold.inner_tr_sessions),
                "inner_es": list(fold.inner_es_sessions),
            }
            for fold in plan.folds
        ],
        "training_cutoff_epoch": plan.training_cutoff_epoch,
        "holdout_start_epoch": plan.holdout_start_epoch,
    }


def _check_split_purging(plan) -> dict[str, object]:
    problems: list[str] = []
    dev = set(plan.warmup_sessions) | set(plan.dev_sessions)
    holdout = set(plan.holdout_sessions)
    embargo = set(plan.embargo_sessions)
    if len(plan.holdout_sessions) != 40:
        problems.append(f"holdout sessions {len(plan.holdout_sessions)} != 40")
    if dev & holdout or dev & embargo or embargo & holdout:
        problems.append("session sets overlap")
    for fold in plan.folds:
        if fold.fit_cutoff_epoch > fold.val_start_epoch - 86400:
            problems.append(f"{fold.name} embargo < 24h")
        if set(fold.val_sessions) & set(fold.train_sessions):
            problems.append(f"{fold.name} val/train overlap")
        if set(fold.inner_tr_sessions) & set(fold.val_sessions):
            problems.append(f"{fold.name} inner train touched val")
    return {"ok": not problems, "problems": problems}


def _audit(patterns: bool = True) -> dict[str, object]:
    from core.market_intelligence.pod_v32.pattern_migration import (
        reconcile_pattern_registries,
    )
    from core.market_intelligence.pod_v32_training.dataset_builder import (
        DEFAULT_MACRO_DB,
        DEFAULT_NEWS_DB,
        DEFAULT_OHLCV_DB,
        DEFAULT_PATTERN_V1_DB,
        DEFAULT_PATTERN_V2_DB,
        build_dataset,
    )

    report: dict[str, object] = {"sources": {}}
    if patterns:
        reconciliation = reconcile_pattern_registries(
            {"v1": DEFAULT_PATTERN_V1_DB, "v2": DEFAULT_PATTERN_V2_DB}
        )
        report["pattern_migration"] = {
            "sources": list(reconciliation.sources),
            "union_total": reconciliation.union_total,
            "by_horizon": dict(reconciliation.by_horizon),
            "shared_common": reconciliation.shared_common,
            "active_extras_count": reconciliation.active_extras_count,
            "newly_mined_count": reconciliation.newly_mined_count,
            "orphan_count": reconciliation.orphan_count,
        }
    dataset = build_dataset(with_splits=False)
    report["sources"] = {
        "ohlcv_db": DEFAULT_OHLCV_DB,
        "news_db": DEFAULT_NEWS_DB,
        "macro_db": DEFAULT_MACRO_DB,
    }
    report["dataset"] = {
        "rows": dataset.n_rows,
        "anchors": len(dataset.anchors()),
        "sessions": len(dataset.sessions),
        "first_session": dataset.sessions[0],
        "last_session": dataset.sessions[-1],
        "rows_by_horizon": {
            str(horizon): len(dataset.for_horizon(horizon)) for horizon in (30, 60, 240)
        },
    }
    report["split_feasibility"] = {
        "required_sessions": 108,
        "available_sessions": len(dataset.sessions),
        "ok": len(dataset.sessions) >= 108,
    }
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Isolated Pod V3.2 historical training and evaluation"
    )
    parser.add_argument("--staging-dir", default=DEFAULT_STAGING_DIR)
    parser.add_argument("--audit-only", action="store_true")
    parser.add_argument("--dev-oof-only", action="store_true")
    parser.add_argument("--full-run", action="store_true")
    parser.add_argument("--verify-leakage", action="store_true")
    parser.add_argument("--n-paths", type=int, default=128)
    parser.add_argument("--workers", type=int, default=12)
    parser.add_argument("--seq-threads", type=int, default=1)
    parser.add_argument("--horizons", default="30,60,240")
    parser.add_argument("--no-pattern-audit", action="store_true")
    args = parser.parse_args(argv)

    try:
        staging = validate_staging_dir(args.staging_dir)
    except ValueError as error:
        print(f"REFUSED: {error}", file=sys.stderr)
        return 2
    staging.mkdir(parents=True, exist_ok=True)
    horizons = tuple(int(value) for value in args.horizons.split(",") if value.strip())
    started = time.time()

    if args.audit_only or not (args.dev_oof_only or args.full_run):
        audit = _audit(patterns=not args.no_pattern_audit)
        _write_json_atomic(staging / "pattern_migration_audit.json", audit)
        _write_json_atomic(
            staging / "leakage_audit.json",
            {
                "mode": "audit_only",
                "dataset": audit["dataset"],
                "split_feasibility": audit["split_feasibility"],
                "note": "run --dev-oof-only --verify-leakage for full causal probes",
            },
        )
        print(json.dumps(audit, indent=2, default=str))
        return 0

    from core.market_intelligence.pod_v32_training.brain_4a_and_eval import (
        run_dev_pipeline,
        run_holdout_pipeline,
        verify_future_label_invariance,
    )
    from core.market_intelligence.pod_v32_training.dataset_builder import (
        build_dataset,
        load_ohlcv_grid,
    )
    from core.market_intelligence.pod_v32_training.offer_features_fast import (
        build_offer_feature_tensors,
        verify_engine_parity,
    )

    grid = load_ohlcv_grid()
    dataset = build_dataset(grid=grid, with_splits=True)
    plan = dataset.splits
    split_summary = _split_summary(plan)
    purging = _check_split_purging(plan)
    dev_sessions = set(plan.warmup_sessions) | set(plan.dev_sessions)
    dev_anchors = sorted(
        {
            row.origin_close_epoch
            for row in dataset.rows
            if row.tehran_session_id in dev_sessions
        }
    )
    dev_offer = build_offer_feature_tensors(
        dev_anchors, workers=args.workers, staging_dir=staging
    )
    artifacts = run_dev_pipeline(
        dataset,
        dev_offer,
        horizons=horizons,
        workers=args.workers,
        seq_threads=args.seq_threads,
        grid=grid,
        n_paths=args.n_paths,
    )
    dev_summary: dict[str, object] = {
        "splits": split_summary,
        "purging": purging,
        "n_anchors": len(dev_anchors),
        "horizons": {},
    }
    for horizon, bundle in artifacts["horizons"].items():
        oof = bundle["oof"]
        fb = bundle["final_bundle"]
        combiners = bundle.get("combiners", {})
        errors = [abs(item["p50"] - item["realized_delta"]) for item in oof]
        baseline_errors = [
            abs(item["baseline_p50"] - item["realized_delta"]) for item in oof
        ]
        offer_cov = (
            float(sum(1 for item in oof if item.get("has_offers"))) / float(len(oof))
            if oof
            else 0.0
        )

        def _cluster_weights(fit: Any) -> dict[str, float]:
            if fit is None:
                return {}
            return {
                str(cluster.cluster_id): float(weight)
                for cluster, weight in zip(fit.clusters, fit.weights)
            }

        dev_summary["horizons"][str(horizon)] = {
            "oof_rows": len(oof),
            "oof_sessions": bundle["oof_sessions"],
            "offer_coverage_dev": offer_cov,
            "pattern_miner_rules": int(
                getattr(fb.pattern_miner_model, "newly_mined_count", 0)
            ),
            "oof_mae_bps": float(sum(errors) / len(errors)) if errors else None,
            "b0_mae_bps": (
                float(sum(baseline_errors) / len(baseline_errors))
                if baseline_errors
                else None
            ),
            "lambda": bundle["lambda"],
            "desk_lambdas": bundle.get("desk_lambdas", {}),
            "desk_lambda_mae": bundle.get("desk_lambda_mae", {}),
            "combiner_weights": {
                desk: _cluster_weights(combiners.get(desk))
                for desk in ("XAU", "HERAT", "BUBBLE")
            },
            "desk_authority_gate": bundle.get("desk_authority_gate", {}),
            "selected_time_variant": bundle.get("selected_time_variant", "none"),
            "raw_selected_time_variant": bundle.get(
                "raw_selected_time_variant",
                bundle.get("selected_time_variant", "none"),
            ),
            "calibration": {
                "n_rows": bundle["calibration_fit"].n_rows,
                "n_sessions": bundle["calibration_fit"].n_sessions,
                "global_scale": bundle["calibration_fit"].global_scale,
                "floor_sigma_bps": bundle.get("calibration_floor_sigma_bps"),
            },
            "curve": {
                "flat_p50_bps": bundle["curve"].flat_p50_bps,
                "beta_up": bundle["curve"].beta_up,
                "beta_down": bundle["curve"].beta_down,
            },
            "dev_4a_metrics": bundle.get("dev_4a_metrics", {}),
            "dev_4a_odd_metrics": bundle.get("dev_4a_odd_metrics", {}),
            "dev_4a_even_metrics": bundle.get("dev_4a_even_metrics", {}),
            "ablations": bundle.get("ablations", {}),
        }
    _write_json_atomic(staging / "dev_oof_results.json", dev_summary)

    leakage: dict[str, object] = {"purging": purging}
    if args.verify_leakage or args.full_run:
        # ``P1-05``: up to two balanced anchors from EACH Dev fold W1..W6.
        anchors_by_session: dict[str, set[int]] = {}
        for row in dataset.rows:
            if row.tehran_session_id in dev_sessions:
                anchors_by_session.setdefault(row.tehran_session_id, set()).add(
                    int(row.origin_close_epoch)
                )
        sample_anchors: list[int] = []
        for fold in plan.folds:
            picked = 0
            for session in fold.val_sessions:
                for anchor in sorted(anchors_by_session.get(session, ())):
                    if anchor in sample_anchors:
                        continue
                    sample_anchors.append(anchor)
                    picked += 1
                    if picked >= 2:
                        break
                if picked >= 2:
                    break
        sample_anchors = sample_anchors[:12]
        from core.market_intelligence.pod_v32_training.brain_4a_and_eval import (
            verify_missing_horizon_label_invariance,
        )
        from core.market_intelligence.pod_v32_training.offer_features_fast import (
            load_offers_frame,
        )

        frame = load_offers_frame()
        leakage["sample_anchors"] = sample_anchors
        leakage["offer_engine_parity"] = verify_engine_parity(frame, sample_anchors)
        holdout_anchors = sorted(
            {
                row.origin_close_epoch
                for row in dataset.rows
                if row.tehran_session_id in set(plan.holdout_sessions)
            }
        )
        leakage_offer = build_offer_feature_tensors(
            sorted(set(dev_anchors) | set(holdout_anchors)),
            workers=args.workers,
            staging_dir=staging,
        )
        future_label_by_horizon = {
            str(horizon): verify_future_label_invariance(
                dataset,
                leakage_offer,
                workers=args.workers,
                horizon_minutes=horizon,
            )
            for horizon in (30, 60, 240)
        }
        leakage["future_label_invariance_by_horizon"] = future_label_by_horizon
        leakage["future_label_invariance"] = {
            "max_abs_pred_diff": max(
                float(report["max_abs_pred_diff"])
                for report in future_label_by_horizon.values()
            ),
            "by_horizon": future_label_by_horizon,
        }
        missing_horizon = verify_missing_horizon_label_invariance(
            dataset,
            leakage_offer,
            grid,
            artifacts=artifacts,
            workers=args.workers,
            n_paths=args.n_paths,
        )
        assert float(missing_horizon["max_abs_p50_diff_30m"]) == 0.0, missing_horizon
        assert float(missing_horizon["max_abs_p50_diff_60m"]) == 0.0, missing_horizon
        leakage["missing_horizon_label_invariance"] = missing_horizon
    _write_json_atomic(staging / "leakage_audit.json", leakage)

    staging_bundle = staging / "staging_bundle"
    staging_bundle.mkdir(parents=True, exist_ok=True)
    import pickle
    from dataclasses import fields as _dc_fields, is_dataclass as _is_dataclass
    from types import MappingProxyType as _MPT

    def _freeze_safe(obj: object) -> object:
        if isinstance(obj, _MPT):
            return {k: _freeze_safe(v) for k, v in obj.items()}
        if isinstance(obj, dict):
            return {k: _freeze_safe(v) for k, v in obj.items()}
        if isinstance(obj, tuple):
            return tuple(_freeze_safe(v) for v in obj)
        if isinstance(obj, list):
            return [_freeze_safe(v) for v in obj]
        if _is_dataclass(obj) and not isinstance(obj, type):
            return {f.name: _freeze_safe(getattr(obj, f.name)) for f in _dc_fields(obj)}
        return obj

    model_payload = {
        "horizons": {},
        "ttm": {
            "train_rows": artifacts["ttm"].train_rows,
            "model": artifacts["ttm"].model,
        },
        "splits": split_summary,
    }
    torch_weights: dict[str, object] = {
        "format": "pod-v32-training-engine-b-v2",
        "sequence_length": 128,
        "channels": 26,
        "reserved_zero_indices": [2, 4, 5],
        "horizons": {},
    }
    for horizon, bundle in artifacts["horizons"].items():
        fb = bundle["final_bundle"]
        model_payload["horizons"][str(horizon)] = {
            "lambda": bundle["lambda"],
            "desk_lambdas": bundle.get("desk_lambdas", {}),
            "combiners": {
                desk: _freeze_safe(fit)
                for desk, fit in bundle["combiners"].items()
            },
            "combiner_signature": bundle["combiner_fit"].signature(),
            "calibration_fit": _freeze_safe(bundle["calibration_fit"]),
            "calibration_floor_sigma_bps": bundle.get("calibration_floor_sigma_bps", 10.0),
            "curve": _freeze_safe(bundle["curve"]),
            "time_pillar": bundle["time_pillar"],
            "selected_time_variant": bundle.get("selected_time_variant", "none"),
            "dev_ra_empirical_sigma_bps": bundle.get("dev_ra_empirical_sigma_bps", 35.0),
            "final_bundle": {
                "horizon_minutes": fb.horizon_minutes,
                "fit_cutoff_epoch": fb.fit_cutoff_epoch,
                "b0_fit": _freeze_safe(fb.b0_fit),
                "xau_model": fb.xau_model,
                "herat_tech_model": fb.herat_tech_model,
                "herat_pattern_model": fb.herat_pattern_model,
                "abs_model": fb.abs_model,
                "engine_a_model": fb.engine_a_model,
                "pattern_miner_model": fb.pattern_miner_model,
                "cross_pod_model": fb.cross_pod_model,
                "news_xau_model": fb.news_xau_model,
                "news_herat_model": fb.news_herat_model,
                "news_abs_model": fb.news_abs_model,
                "time_pillar": fb.time_pillar,
            },
        }
        if fb.seq_head is not None:
            torch_weights["horizons"][str(horizon)] = {
                "train_rows": fb.seq_head.train_rows,
                "state_dict": {
                    k: v.detach().cpu() for k, v in fb.seq_head.model.state_dict().items()
                },
            }

    with open(staging_bundle / "models.pkl", "wb") as handle:
        pickle.dump(model_payload, handle)
    try:
        import torch

        torch.save(torch_weights, staging_bundle / "engine_b_weights.pt")
    except Exception:  # pragma: no cover - torch always present in the venv
        (staging_bundle / "engine_b_weights.pt").write_bytes(b"")
    created_epoch = int(time.time())
    try:
        git_commit_sha = (
            subprocess.check_output(
                ["git", "rev-parse", "HEAD"],
                cwd=str(ROOT),
                stderr=subprocess.DEVNULL,
            )
            .decode("utf-8")
            .strip()
        )
    except Exception:  # pragma: no cover - non-git staging environments
        git_commit_sha = ""
    bundle_id = f"pod-v32-{staging.name}-{created_epoch}"
    _write_json_atomic(
        staging_bundle / "manifest.json",
        {
            "bundle_id": bundle_id,
            "created_epoch": created_epoch,
            "git_commit_sha": git_commit_sha,
            "ttm_enabled": False,
            "elapsed_seconds": time.time() - started,
            "dataset_rows": dataset.n_rows,
            "dataset_sessions": len(dataset.sessions),
            "dev_anchors": len(dev_anchors),
            "horizons": list(horizons),
            "n_paths": args.n_paths,
            "workers": args.workers,
            "splits": split_summary,
            "source_notes": dict(dataset.source_notes),
            "bundle_sizes_bytes": {
                "models_pkl": (staging_bundle / "models.pkl").stat().st_size,
                "engine_b_pt": (staging_bundle / "engine_b_weights.pt").stat().st_size,
            },
        },
    )

    holdout_summary: dict[str, object] | None = None
    if args.full_run:
        all_anchors = sorted({row.origin_close_epoch for row in dataset.rows})
        full_offer = build_offer_feature_tensors(
            all_anchors, workers=args.workers, staging_dir=staging
        )
        holdout = run_holdout_pipeline(
            dataset,
            full_offer,
            artifacts,
            grid,
            n_paths=args.n_paths,
            workers=args.workers,
        )
        # Benchmark frozen staging bundle reload + single-anchor inference speed & peak RSS
        import numpy as _np
        import resource as _resource
        from core.market_intelligence.pod_v32_training.brain_4a_and_eval import (
            desk_curves_to_step_drifts,
            historical_innovation_pool,
            run_anchor_4a,
        )
        from core.market_intelligence.pod_v32_training.desk_models import (
            predict_desk_centers,
        )
        from core.market_intelligence.pod_v32_training.bundle_io import (
            load_staging_bundle,
        )
        from core.market_intelligence.pod_v32.sim_4a import VenueStepMasks

        t_reload = time.perf_counter()
        loaded = load_staging_bundle(staging_bundle)
        reload_ms = (time.perf_counter() - t_reload) * 1000.0
        assert 60 in loaded.horizons

        holdout_rows_60 = [
            row
            for row in dataset.for_horizon(60)
            if row.tehran_session_id in set(plan.holdout_sessions)
        ][:50]

        h60_live = artifacts["horizons"][60]
        live_probe, _ = predict_desk_centers(
            h60_live["final_bundle"],
            h60_live["combiners"],
            holdout_rows_60[:10],
            full_offer,
        )
        loaded_probe, _ = predict_desk_centers(
            loaded.horizons[60].fold_bundle,
            loaded.horizons[60].combiners,
            holdout_rows_60[:10],
            full_offer,
        )
        roundtrip_max_abs_diff = 0.0
        for live_item, loaded_item in zip(live_probe, loaded_probe):
            for desk_key in ("xau_p50", "herat_p50", "bubble_p50", "b0_mr_p50"):
                roundtrip_max_abs_diff = max(
                    roundtrip_max_abs_diff,
                    abs(float(live_item[desk_key]) - float(loaded_item[desk_key])),
                )
        assert roundtrip_max_abs_diff < 1e-6, (
            "staging bundle round-trip drift "
            f"{roundtrip_max_abs_diff} >= 1e-6"
        )

        latencies_ms: list[float] = []
        pool_h = historical_innovation_pool(grid, fit_cutoff_epoch=plan.holdout_start_epoch)
        curve60 = loaded.horizons[60].curve
        combiners60 = loaded.horizons[60].combiners
        fb60 = loaded.horizons[60].fold_bundle
        for row in holdout_rows_60:
            t0 = time.perf_counter()
            enriched, _ = predict_desk_centers(fb60, combiners60, [row], full_offer)
            item = enriched[0]
            masks = VenueStepMasks.from_calendar(row.origin_close_epoch)
            drifts = desk_curves_to_step_drifts(
                {"XAU": {60: item["xau_p50"]}, "HERAT": {60: item["herat_p50"]}, "BUBBLE": {60: item["bubble_p50"]}},
                masks,
            )
            _ = run_anchor_4a(row, curve60, pool_h, n_paths=args.n_paths, seed=17, desk_step_drifts=drifts)
            latencies_ms.append((time.perf_counter() - t0) * 1000.0)
        rss_mb = _resource.getrusage(_resource.RUSAGE_SELF).ru_maxrss / 1024.0
        holdout["staging_benchmark"] = {
            "reload_ms": float(reload_ms),
            "roundtrip_max_abs_diff": float(roundtrip_max_abs_diff),
            "bundle_id": loaded.bundle_id,
            "bundle_sha256": loaded.bundle_sha256,
            "git_commit_sha": loaded.git_commit_sha,
            "ttm_enabled": loaded.ttm_enabled,
            "n_bench_anchors": len(latencies_ms),
            "p50_ms": float(_np.percentile(latencies_ms, 50)) if latencies_ms else None,
            "p95_ms": float(_np.percentile(latencies_ms, 95)) if latencies_ms else None,
            "p99_ms": float(_np.percentile(latencies_ms, 99)) if latencies_ms else None,
            "max_rss_mb": float(rss_mb),
            "models_pkl_bytes": (staging_bundle / "models.pkl").stat().st_size,
            "engine_b_pt_bytes": (staging_bundle / "engine_b_weights.pt").stat().st_size,
        }
        _write_json_atomic(staging / "holdout_results.json", holdout)
        holdout_summary = {
            "evaluation": holdout["evaluation"],
            "v31": holdout["v31"],
            "physics_checks": holdout["physics_checks"],
            "staging_benchmark": holdout["staging_benchmark"],
        }
    print(
        json.dumps(
            {
                "staging_dir": str(staging),
                "elapsed_seconds": round(time.time() - started, 2),
                "dev": dev_summary,
                "leakage": leakage,
                "holdout": holdout_summary,
            },
            indent=2,
            default=str,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
