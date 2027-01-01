#!/usr/bin/env python3
"""Train & atomically save the standalone 15-second Abshodeh trajectory V2 bundle.

Trains the V2 champion 2-model blend on ALL 4.4+ months of clean non-conditional
Abshodeh offers (``abshodeh_offers_clean_4m.sqlite3`` spliced with the latest live
tail from ``market-store.sqlite``):
  1. ``HAWKES_PROPAGATOR_KALMAN`` (physics/state-space, ~0.06 ms/step)
  2. ``ONLINE_GRU_TRAJECTORY`` (recency-weighted horizon-normalized GRU, ~0.44 ms/step)
  3. ``OOFPhysicsNeuralBlend`` (SLSQP convex blend + split-conformal 80% cone)

Uses a purged validation tail (default 7 days, 2h embargo) for calibration, reports
both ``d0`` and ``+15s`` delayed-entry (``d15``) metrics, and runs strict
pre-promotion gates before writing ``bundle_latest.pt`` + ``bundle_meta.json``.
"""

from __future__ import annotations

import argparse
import json
import math
from pathlib import Path
import sys
import time
from typing import Any

import numpy as np
from scipy.stats import spearmanr

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from core.market_intelligence.abshodeh_trajectory.basis import HORIZON_STEPS, STEP_SEC
from core.market_intelligence.abshodeh_trajectory.bundle import (
    DEFAULT_BUNDLE_META_PATH,
    DEFAULT_BUNDLE_PATH,
    TrajectoryBundle,
    save_trajectory_bundle,
)
from core.market_intelligence.abshodeh_trajectory.models import (
    HawkesPropagatorKalmanModel,
    OOFPhysicsNeuralBlend,
    OnlineGRUTrajectoryModel,
)
from core.market_intelligence.abshodeh_trajectory.offer_stream import (
    DEFAULT_CLEAN_OFFERS_ARCHIVE_DB,
    DEFAULT_DATASET_CACHE_PATH,
    DEFAULT_LIVE_MARKET_STORE_DB,
    build_15s_dataset,
    sync_clean_abshodeh_archive_from_postgres,
)


def _safe_spearman(a: np.ndarray, b: np.ndarray) -> float:
    if len(a) < 15 or float(np.std(a)) <= 1e-8 or float(np.std(b)) <= 1e-8:
        return 0.0
    val = spearmanr(a, b).statistic
    return float(val) if val is not None and math.isfinite(float(val)) else 0.0


def _top20_hit_rate(p: np.ndarray, y: np.ndarray) -> float | None:
    if len(p) < 25:
        return None
    thr = float(np.percentile(np.abs(p), 80))
    mask = (np.abs(p) >= thr) & (np.abs(y) > 1e-6)
    if int(np.sum(mask)) == 0:
        return None
    return float(np.mean((p[mask] > 0.0) == (y[mask] > 0.0)) * 100.0)


def _eval_trajectory_metrics(
    p10: np.ndarray,
    p50: np.ndarray,
    p90: np.ndarray,
    y_true: np.ndarray,
) -> dict[str, Any]:
    rmse_60pt = float(np.sqrt(np.mean((y_true - p50) ** 2)))
    cov80 = float(np.mean((y_true >= p10) & (y_true <= p90)))
    h_map = (("1m", 3), ("3m", 11), ("5m", 19), ("10m", 39), ("15m", 59))
    ics: dict[str, float] = {}
    hits: dict[str, float | None] = {}
    for label, idx in h_map:
        ics[f"ic_{label}"] = round(_safe_spearman(p50[:, idx], y_true[:, idx]), 4)
        hr = _top20_hit_rate(p50[:, idx], y_true[:, idx])
        hits[f"top20_hit_{label}"] = round(hr, 1) if hr is not None else None
    return {
        "rmse_60pt": round(rmse_60pt, 3),
        "cov80": round(cov80, 4),
        **ics,
        **hits,
    }


def _verify_pre_promotion_gate(
    p10_v: np.ndarray,
    p50_v: np.ndarray,
    p90_v: np.ndarray,
    metrics: dict[str, Any],
) -> None:
    if not (np.all(np.isfinite(p10_v)) and np.all(np.isfinite(p50_v)) and np.all(np.isfinite(p90_v))):
        raise RuntimeError("Pre-promotion FAILED: non-finite validation predictions")
    if not (np.all(p10_v <= p50_v + 1e-5) and np.all(p50_v <= p90_v + 1e-5)):
        raise RuntimeError("Pre-promotion FAILED: inverted P10/P50/P90 bands")
    for label, idx in (("1m", 3), ("5m", 19), ("15m", 59)):
        col = p50_v[:, idx]
        if not (float(np.min(col)) < 0.0 < float(np.max(col))):
            raise RuntimeError(f"Pre-promotion FAILED: {label} predictions do not span zero")
    std_5m = float(np.std(p50_v[:, 19]))
    if std_5m <= 0.25:
        raise RuntimeError(f"Pre-promotion FAILED: collapsed 5m prediction std={std_5m:.4f}")
    if float(metrics["ic_1m"]) <= 0.15:
        raise RuntimeError(f"Pre-promotion FAILED: ic_1m={metrics['ic_1m']} <= 0.15")
    if float(metrics["ic_5m"]) <= 0.08:
        raise RuntimeError(f"Pre-promotion FAILED: ic_5m={metrics['ic_5m']} <= 0.08")
    if float(metrics["ic_15m"]) <= 0.03:
        raise RuntimeError(f"Pre-promotion FAILED: ic_15m={metrics['ic_15m']} <= 0.03")
    cov = float(metrics["cov80"])
    if not (0.65 <= cov <= 0.93):
        raise RuntimeError(f"Pre-promotion FAILED: cov80={cov:.4f} outside [0.65, 0.93]")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--archive-db", type=Path, default=DEFAULT_CLEAN_OFFERS_ARCHIVE_DB)
    ap.add_argument("--live-store-db", type=Path, default=DEFAULT_LIVE_MARKET_STORE_DB)
    ap.add_argument("--cache-path", type=Path, default=DEFAULT_DATASET_CACHE_PATH)
    ap.add_argument("--output-bundle", type=Path, default=DEFAULT_BUNDLE_PATH)
    ap.add_argument("--output-meta", type=Path, default=DEFAULT_BUNDLE_META_PATH)
    ap.add_argument("--val-days", type=int, default=7)
    ap.add_argument("--embargo-sec", type=int, default=7_200)
    ap.add_argument("--threads", type=int, default=12)
    ap.add_argument("--use-cache", action="store_true")
    ap.add_argument("--skip-postgres-sync", action="store_true")
    args = ap.parse_args()

    t_start = time.time()
    if not args.use_cache and not args.skip_postgres_sync:
        print(f"[train] Syncing clean archive (excluding conditional PHYSICAL) -> {args.archive_db}")
        sync_clean_abshodeh_archive_from_postgres(args.archive_db, log_progress=True)
    print(f"[train] Building 15s dataset (use_cache={args.use_cache}) ...")
    ds = build_15s_dataset(
        archive_db=args.archive_db,
        live_store_db=args.live_store_db,
        cache_path=args.cache_path,
        force_rebuild=not args.use_cache,
        log_progress=True,
    )

    timestamps = ds["timestamps"]
    sess_ids = ds["session_ids"]
    X = ds["X"]
    Y = ds["Y"]
    valid = ds["target_valid"]
    n_ticks = len(timestamps)
    if n_ticks < 20_000:
        raise RuntimeError(f"Dataset too small for production bundle: {n_ticks} ticks")

    max_ts = int(timestamps[-1])
    min_ts = int(timestamps[0])
    val_start = max_ts - int(args.val_days) * 86_400
    tr_end = val_start - int(args.embargo_sec)

    tr_mask = timestamps <= tr_end
    va_mask = timestamps >= val_start
    X_tr, Y_tr, s_tr, v_tr, ts_tr = X[tr_mask], Y[tr_mask], sess_ids[tr_mask], valid[tr_mask], timestamps[tr_mask]
    X_va, Y_va, s_va, v_va, ts_va = X[va_mask], Y[va_mask], sess_ids[va_mask], valid[va_mask], timestamps[va_mask]
    mid_va = ds["mid_px"][va_mask]
    n_tr_ok = int(np.sum(v_tr))
    n_va_ok = int(np.sum(v_va))
    print(
        f"[train] Split: total_ticks={n_ticks:,} | train_valid={n_tr_ok:,} | "
        f"val_valid={n_va_ok:,} (val_days={args.val_days}, embargo={args.embargo_sec}s)"
    )
    if n_tr_ok < 10_000 or n_va_ok < 1_000:
        raise RuntimeError(f"Insufficient split rows: train={n_tr_ok}, val={n_va_ok}")

    # 1. Fit Hawkes Propagator + Causal Online Kalman (V2 defaults)
    t0 = time.time()
    hawkes = HawkesPropagatorKalmanModel()
    hk_fit = hawkes.fit(X_tr, Y_tr, s_tr, v_tr, X_va, Y_va, s_va, v_va, ts_train=ts_tr)
    hk_pred_va = hawkes.predict_trajectory_batch(X_va, s_va)
    hk_metrics = _eval_trajectory_metrics(
        hk_pred_va[0][v_va], hk_pred_va[1][v_va], hk_pred_va[2][v_va], Y_va[v_va]
    )
    hk_lat_ms = hawkes.benchmark_step_latency_ms(X_va[0], n_iters=200)
    print(f"[train] Hawkes done in {time.time()-t0:.1f}s | fit={hk_fit} | metrics={hk_metrics} | lat={hk_lat_ms:.3f}ms")

    # 2. Fit Online 2-Layer GRU Trajectory Network
    t0 = time.time()
    gru = OnlineGRUTrajectoryModel(
        seq_len=60,
        hidden_dim=64,
        num_layers=2,
        dropout=0.15,
        train_stride=8,
        batch_size=1024,
        epochs=12,
        early_stop_patience=3,
        lr=1.5e-3,
        seed=42,
        num_threads=int(args.threads),
    )
    gru_fit = gru.fit(X_tr, Y_tr, s_tr, v_tr, X_va, Y_va, s_va, v_va, ts_train=ts_tr)
    gru_pred_va = gru.predict_trajectory_batch(X_va, s_va)
    gru_metrics = _eval_trajectory_metrics(
        gru_pred_va[0][v_va], gru_pred_va[1][v_va], gru_pred_va[2][v_va], Y_va[v_va]
    )
    gru_lat_ms = gru.benchmark_step_latency_ms(X_va[0], n_iters=100)
    print(f"[train] GRU done in {time.time()-t0:.1f}s | fit={gru_fit} | metrics={gru_metrics} | lat={gru_lat_ms:.3f}ms")

    # 3. Fit OOF Convex Blend + Split-Conformal Cone on purged validation tail
    blend = OOFPhysicsNeuralBlend(["HAWKES_PROPAGATOR_KALMAN", "ONLINE_GRU_TRAJECTORY"])
    blend_weights = blend.fit_from_val_predictions(
        [hk_pred_va, gru_pred_va], Y_va, v_va, horizon_normalize=False
    )
    b10_va, b50_va, b90_va = blend.combine([hk_pred_va, gru_pred_va], calibrate=True)
    b10_ok, b50_ok, b90_ok, y_ok = b10_va[v_va], b50_va[v_va], b90_va[v_va], Y_va[v_va]
    val_metrics = _eval_trajectory_metrics(b10_ok, b50_ok, b90_ok, y_ok)

    # Also compute +15s delayed-entry validation metrics (d15)
    d1_mask = v_va.copy()
    d1_mask[-1] = False
    d1_mask[:-1] &= (s_va[:-1] == s_va[1:]) & ((ts_va[1:] - ts_va[:-1]) == STEP_SEC)
    log_m = np.log(np.maximum(1.0, mid_va)) * 10_000.0
    y_d1 = Y_va.copy()
    idx1 = np.flatnonzero(d1_mask)
    y_d1[idx1] -= (log_m[idx1 + 1] - log_m[idx1])[:, None]
    val_metrics_d15 = _eval_trajectory_metrics(
        b10_va[d1_mask], b50_va[d1_mask], b90_va[d1_mask], y_d1[d1_mask]
    )
    print(f"[train] Blend weights={blend_weights} | d0={val_metrics} | d15={val_metrics_d15}")

    # 4. Strict Pre-Promotion Gate
    _verify_pre_promotion_gate(b10_ok, b50_ok, b90_ok, val_metrics)
    print("[train] Pre-promotion gate PASSED!")

    abs_5m = np.abs(b50_ok[:, 19])
    p60_thr = max(1.0, float(np.percentile(abs_5m, 60)))
    p80_thr = max(p60_thr + 0.5, float(np.percentile(abs_5m, 80)))
    trained_ep = int(time.time())

    meta: dict[str, Any] = {
        "model_version": "abshodeh_traj_v2_hawkes_gru",
        "exclude_conditional_physical": True,
        "exclude_all_conditional_and_non_spot": True,
        "clean_filter_version": "v2_no_conditional_and_pgs_spot_eligible",
        "trained_epoch": trained_ep,
        "data_start_epoch": min_ts,
        "data_end_epoch": max_ts,
        "total_offers": int(ds["offer_count"]),
        "total_ticks": int(n_ticks),
        "train_valid_ticks": int(n_tr_ok),
        "val_valid_ticks": int(n_va_ok),
        "val_days": int(args.val_days),
        "embargo_sec": int(args.embargo_sec),
        "horizon_steps": HORIZON_STEPS,
        "blend_weights": blend_weights,
        "val_metrics": val_metrics,
        "val_metrics_d15": val_metrics_d15,
        "hawkes_metrics": hk_metrics,
        "hawkes_fit": hk_fit,
        "gru_metrics": gru_metrics,
        "gru_fit": gru_fit,
        "p60_abs_5m_bps": round(p60_thr, 3),
        "p80_abs_5m_bps": round(p80_thr, 3),
        "hawkes_latency_ms": round(float(hk_lat_ms), 3),
        "gru_latency_ms": round(float(gru_lat_ms), 3),
        "top_pattern_weights": hawkes.top_pattern_weights_summary(top_k=12),
        "train_elapsed_sec": round(time.time() - t_start, 1),
    }

    bundle = TrajectoryBundle(hawkes=hawkes, gru=gru, blend=blend, residual_hgb=None, meta=meta)
    save_trajectory_bundle(bundle, args.output_bundle, args.output_meta)
    print(f"[train] Saved bundle atomically to {args.output_bundle} ({args.output_bundle.stat().st_size / 1e6:.2f} MB)")
    print(json.dumps(meta, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
