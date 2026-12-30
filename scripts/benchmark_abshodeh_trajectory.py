#!/usr/bin/env python3
"""Full 4.4-month expanding walk-forward + 50 random stratified slices benchmark
for the standalone 15-second continuous Abshodeh trajectory models.

Models compared on identical unseen OOS 15-second ticks (2-hour purged embargo):
  0. ZERO_PERSISTENCE baseline (predicts flat 0 bps trajectory)
  1. HAWKES_PROPAGATOR_KALMAN (Pure NumPy/SciPy order-flow physics + online Kalman)
  2. ONLINE_GRU_TRAJECTORY (PyTorch CPU 2-layer online recurrent GRU + basis head)
  3. CAUSAL_TCN_TRAJECTORY (PyTorch CPU multi-scale dilated causal CNN + basis head)
  4. PHYSICS_NEURAL_BLEND (Non-negative convex blend fitted strictly on purged val OOF)
"""

from __future__ import annotations

from collections import defaultdict
from datetime import datetime, timezone
import json
from pathlib import Path
import sys
import time
from typing import Any

import numpy as np
from scipy.stats import spearmanr

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from core.market_intelligence.abshodeh_trajectory import (
    HORIZON_STEPS,
    STEP_SEC,
    build_15s_dataset,
)
from core.market_intelligence.abshodeh_trajectory.offer_stream import (
    DEFAULT_DATASET_CACHE_PATH,
    DEFAULT_OFFERS_ARCHIVE_DB,
    FEATURE_NAMES,
)
from core.market_intelligence.abshodeh_trajectory.clock import (
    JALALI_WEEKDAY_FA,
    session_block_label,
    tehran_clock_info,
)
from core.market_intelligence.abshodeh_trajectory.models import (
    CausalTCNTrajectoryModel,
    HawkesPropagatorKalmanModel,
    OOFPhysicsNeuralBlend,
    OnlineGRUTrajectoryModel,
)

OUT_JSON = Path("/srv/trading-bot/market-data/abshodeh-trajectory/benchmark_4m_results.json")
EMBARGO_SEC = 2 * 3_600  # Strict 2-hour purge between train / val / test
VAL_DAYS = 7.0           # Purged validation tail before each test fold
N_FOLDS = 6              # 6 expanding folds covering final ~72 days
TEST_DAYS = 72.0         # ~12 unseen days per fold

KEY_STEPS: tuple[tuple[str, int], ...] = (
    ("1m", 3),    # +60s  (index 3)
    ("3m", 11),   # +180s (index 11)
    ("5m", 19),   # +300s (index 19)
    ("10m", 39),  # +600s (index 39)
    ("15m", 59),  # +900s (index 59)
)


def _safe_ic(a: np.ndarray, b: np.ndarray) -> float:
    if len(a) < 25:
        return 0.0
    if float(np.std(a)) < 1e-9 or float(np.std(b)) < 1e-9:
        return 0.0
    val = float(spearmanr(a, b).statistic)
    return val if np.isfinite(val) else 0.0


def _compute_metrics(
    p10: np.ndarray,
    p50: np.ndarray,
    p90: np.ndarray,
    y: np.ndarray,
    *,
    y_delay_15: np.ndarray | None = None,
    y_delay_30: np.ndarray | None = None,
    delay_15_mask: np.ndarray | None = None,
    delay_30_mask: np.ndarray | None = None,
) -> dict[str, Any]:
    n = len(y)
    if n == 0:
        return {"n": 0}
    by_h: dict[str, Any] = {}
    for label, idx in KEY_STEPS:
        pred = p50[:, idx].astype(np.float64)
        true = y[:, idx].astype(np.float64)
        err = true - pred
        rmse = float(np.sqrt(np.mean(err * err)))
        mae = float(np.mean(np.abs(err)))
        ic = _safe_ic(pred, true)
        nz = np.abs(true) > 1e-6
        nz_p = nz & (np.abs(pred) > 1e-6)
        hit_all = float(np.mean(np.sign(pred[nz_p]) == np.sign(true[nz_p]))) if nz_p.sum() >= 20 else 0.5
        up_share = float(np.mean(pred > 0.0))
        # Top-20% highest-conviction signals by |pred|
        q80 = float(np.quantile(np.abs(pred), 0.80))
        top_m = (np.abs(pred) >= q80) & nz & (q80 > 0.05)
        hit_top20 = float(np.mean(np.sign(pred[top_m]) == np.sign(true[top_m]))) if top_m.sum() >= 20 else 0.5
        mean_ret_top20 = float(np.mean(np.sign(pred[top_m]) * true[top_m])) if top_m.sum() >= 20 else 0.0
        cov = float(np.mean((true >= p10[:, idx]) & (true <= p90[:, idx])))
        band_w = float(np.mean(p90[:, idx] - p10[:, idx]))
        entry: dict[str, Any] = {
            "ic": round(ic, 4),
            "rmse_bps": round(rmse, 3),
            "mae_bps": round(mae, 3),
            "hit_all": round(hit_all, 4),
            "hit_top20": round(hit_top20, 4),
            "avg_top20_bps": round(mean_ret_top20, 3),
            "up_share": round(up_share, 4),
            "cov_80": round(cov, 4),
            "band_w_bps": round(band_w, 2),
        }
        # Realistic delayed execution (+15s and +30s after signal emission!)
        if y_delay_15 is not None and delay_15_mask is not None and idx < HORIZON_STEPS - 1:
            dm = delay_15_mask & (np.abs(pred) > 1e-6)
            if dm.sum() >= 30:
                entry["ic_delay15s"] = round(_safe_ic(pred[dm], y_delay_15[dm, idx]), 4)
                top_d = dm & (np.abs(pred) >= q80) & (q80 > 0.05)
                if top_d.sum() >= 20:
                    entry["hit_top20_delay15s"] = round(
                        float(np.mean(np.sign(pred[top_d]) == np.sign(y_delay_15[top_d, idx]))), 4
                    )
                    entry["avg_top20_delay15s_bps"] = round(
                        float(np.mean(np.sign(pred[top_d]) * y_delay_15[top_d, idx])), 3
                    )
        if y_delay_30 is not None and delay_30_mask is not None and idx < HORIZON_STEPS - 2:
            dm = delay_30_mask & (np.abs(pred) > 1e-6)
            if dm.sum() >= 30:
                entry["ic_delay30s"] = round(_safe_ic(pred[dm], y_delay_30[dm, idx]), 4)
                top_d = dm & (np.abs(pred) >= q80) & (q80 > 0.05)
                if top_d.sum() >= 20:
                    entry["hit_top20_delay30s"] = round(
                        float(np.mean(np.sign(pred[top_d]) == np.sign(y_delay_30[top_d, idx]))), 4
                    )
                    entry["avg_top20_delay30s_bps"] = round(
                        float(np.mean(np.sign(pred[top_d]) * y_delay_30[top_d, idx])), 3
                    )
        by_h[label] = entry

    # Full 60-step trajectory metrics
    full_rmse = float(np.sqrt(np.mean((y - p50) ** 2)))
    full_mae = float(np.mean(np.abs(y - p50)))
    full_cov = float(np.mean((y >= p10) & (y <= p90)))
    # Mean path shape correlation (cosine similarity of 60-point predicted vs actual curve)
    p_norm = np.linalg.norm(p50, axis=1)
    y_norm = np.linalg.norm(y, axis=1)
    ok_cos = (p_norm > 0.1) & (y_norm > 1.0)
    mean_cos = float(np.mean(np.sum(p50[ok_cos] * y[ok_cos], axis=1) / (p_norm[ok_cos] * y_norm[ok_cos]))) if ok_cos.sum() >= 20 else 0.0
    # Smoothness metric (mean abs second diff along 60-point predicted curve)
    if HORIZON_STEPS >= 3:
        d2 = np.diff(p50, n=2, axis=1)
        smoothness = float(np.mean(np.abs(d2)))
    else:
        smoothness = 0.0
    return {
        "n": int(n),
        "full_60pt_rmse_bps": round(full_rmse, 3),
        "full_60pt_mae_bps": round(full_mae, 3),
        "full_60pt_cov80": round(full_cov, 4),
        "path_cosine_sim": round(mean_cos, 4),
        "path_jitter_d2_bps": round(smoothness, 4),
        "horizons": by_h,
    }


def _run_50_random_slices(
    ts_oos: np.ndarray,
    vol_oos: np.ndarray,
    y_oos: np.ndarray,
    preds_by_model: dict[str, tuple[np.ndarray, np.ndarray, np.ndarray]],
    seed: int = 20261230,
) -> dict[str, Any]:
    """Sample 50 random 2-hour windows stratified across all 7 weekdays & all 5 session blocks."""
    # Group candidate 2-hour windows (bucket = 7200s) that have >= 120 valid 15s ticks (30+ minutes active)
    by_cell: dict[tuple[int, str], list[int]] = defaultdict(list)
    all_buckets: list[int] = []
    bucket_rows: dict[int, list[int]] = defaultdict(list)
    for idx, t in enumerate(ts_oos):
        bucket_rows[int(t) // 7_200].append(idx)
    for bk, idxs in bucket_rows.items():
        if len(idxs) < 120:
            continue
        mid_t = int(ts_oos[idxs[len(idxs) // 2]])
        clk = tehran_clock_info(mid_t)
        if not clk.is_open:
            continue
        by_cell[(clk.jalali_weekday, session_block_label(clk.tehran_hour))].append(bk)
        all_buckets.append(bk)

    rng = np.random.default_rng(seed)
    chosen: list[int] = []
    chosen_set: set[int] = set()
    # Pass 1: 1 random window from every available (weekday, session_block) cell (up to 35 cells!)
    cells = sorted(by_cell.keys())
    rng.shuffle(cells)
    for cell in cells:
        cands = by_cell[cell]
        pick = int(cands[int(rng.integers(0, len(cands)))])
        chosen.append(pick)
        chosen_set.add(pick)
        if len(chosen) >= 50:
            break
    # Pass 2: fill remaining up to 50 completely randomly from remaining windows
    rem = [b for b in all_buckets if b not in chosen_set]
    rng.shuffle(rem)
    for b in rem:
        if len(chosen) >= 50:
            break
        chosen.append(b)
        chosen_set.add(b)
    chosen.sort()

    slice_meta = []
    per_model_slices: dict[str, dict[str, list[float]]] = {
        m: {"ic_1m": [], "ic_5m": [], "ic_15m": [], "rmse_60pt": [], "cos": []}
        for m in preds_by_model
    }
    for bk in chosen:
        idxs = np.asarray(bucket_rows[bk], dtype=np.int64)
        mid_t = int(ts_oos[idxs[len(idxs) // 2]])
        clk = tehran_clock_info(mid_t)
        slice_meta.append({
            "utc": datetime.fromtimestamp(mid_t, tz=timezone.utc).strftime("%Y-%m-%d %H:%MZ"),
            "weekday": JALALI_WEEKDAY_FA[clk.jalali_weekday],
            "weekday_idx": clk.jalali_weekday,
            "session": session_block_label(clk.tehran_hour),
            "n": int(len(idxs)),
        })
        yb = y_oos[idxs]
        for mname, (_, p50, _) in preds_by_model.items():
            pb = p50[idxs]
            per_model_slices[mname]["ic_1m"].append(_safe_ic(pb[:, 3], yb[:, 3]))
            per_model_slices[mname]["ic_5m"].append(_safe_ic(pb[:, 19], yb[:, 19]))
            per_model_slices[mname]["ic_15m"].append(_safe_ic(pb[:, 59], yb[:, 59]))
            per_model_slices[mname]["rmse_60pt"].append(float(np.sqrt(np.mean((yb - pb) ** 2))))
            pn = np.linalg.norm(pb, axis=1)
            yn = np.linalg.norm(yb, axis=1)
            ok = (pn > 0.1) & (yn > 1.0)
            cs = float(np.mean(np.sum(pb[ok] * yb[ok], axis=1) / (pn[ok] * yn[ok]))) if ok.sum() >= 10 else 0.0
            per_model_slices[mname]["cos"].append(cs)

    wd_covered = sorted({s["weekday"] for s in slice_meta})
    sess_covered = sorted({s["session"] for s in slice_meta})
    summary: dict[str, Any] = {
        "n_slices": len(chosen),
        "weekdays_covered": wd_covered,
        "sessions_covered": sess_covered,
        "models": {},
    }
    for mname, d in per_model_slices.items():
        summary["models"][mname] = {}
        for k in ("ic_1m", "ic_5m", "ic_15m"):
            arr = np.asarray(d[k], dtype=np.float64)
            summary["models"][mname][k] = {
                "mean": round(float(np.mean(arr)), 4),
                "median": round(float(np.median(arr)), 4),
                "pct_positive": round(100.0 * float(np.mean(arr > 0.0)), 1),
                "worst": round(float(np.min(arr)), 4),
                "best": round(float(np.max(arr)), 4),
            }
        summary["models"][mname]["mean_rmse_60pt"] = round(float(np.mean(d["rmse_60pt"])), 3)
        summary["models"][mname]["mean_cos"] = round(float(np.mean(d["cos"])), 4)

    # Breakdown by Weekday, Session Block, and Volatility Regime
    q33, q67 = np.quantile(vol_oos, [0.33, 0.67])
    wd_arr = np.asarray([tehran_clock_info(int(t)).jalali_weekday for t in ts_oos], dtype=np.int32)
    sess_arr = np.asarray([session_block_label(tehran_clock_info(int(t)).tehran_hour) for t in ts_oos], dtype=object)
    vol_regime = np.where(vol_oos <= q33, "CALM", np.where(vol_oos >= q67, "VOLATILE", "NORMAL"))

    by_wd: dict[str, dict[str, Any]] = {}
    for w_idx, w_name in enumerate(JALALI_WEEKDAY_FA):
        mm = wd_arr == w_idx
        if mm.sum() < 100:
            continue
        by_wd[w_name] = {
            m: {
                "n": int(mm.sum()),
                "ic_1m": round(_safe_ic(p50[mm, 3], y_oos[mm, 3]), 4),
                "ic_5m": round(_safe_ic(p50[mm, 19], y_oos[mm, 19]), 4),
                "ic_15m": round(_safe_ic(p50[mm, 59], y_oos[mm, 59]), 4),
            }
            for m, (_, p50, _) in preds_by_model.items()
        }

    by_sess: dict[str, dict[str, Any]] = {}
    for sb in ("09-11", "11-14", "14-17", "17-20", "20-22"):
        mm = sess_arr == sb
        if mm.sum() < 100:
            continue
        by_sess[sb] = {
            m: {
                "n": int(mm.sum()),
                "ic_1m": round(_safe_ic(p50[mm, 3], y_oos[mm, 3]), 4),
                "ic_5m": round(_safe_ic(p50[mm, 19], y_oos[mm, 19]), 4),
                "ic_15m": round(_safe_ic(p50[mm, 59], y_oos[mm, 59]), 4),
            }
            for m, (_, p50, _) in preds_by_model.items()
        }

    by_vol: dict[str, dict[str, Any]] = {}
    for vr in ("CALM", "NORMAL", "VOLATILE"):
        mm = vol_regime == vr
        if mm.sum() < 100:
            continue
        by_vol[vr] = {
            m: {
                "n": int(mm.sum()),
                "ic_1m": round(_safe_ic(p50[mm, 3], y_oos[mm, 3]), 4),
                "ic_5m": round(_safe_ic(p50[mm, 19], y_oos[mm, 19]), 4),
                "ic_15m": round(_safe_ic(p50[mm, 59], y_oos[mm, 59]), 4),
            }
            for m, (_, p50, _) in preds_by_model.items()
        }

    return {
        "random_50_slices": summary,
        "by_weekday": by_wd,
        "by_session": by_sess,
        "by_vol_regime": by_vol,
    }


def main() -> None:
    t_all = time.time()
    ds = build_15s_dataset(
        archive_db=DEFAULT_OFFERS_ARCHIVE_DB,
        cache_path=DEFAULT_DATASET_CACHE_PATH,
        force_rebuild=False,
        log_progress=True,
    )
    timestamps: np.ndarray = ds["timestamps"]
    session_ids: np.ndarray = ds["session_ids"]
    mid_px: np.ndarray = ds["mid_px"]
    X: np.ndarray = ds["X"]
    Y: np.ndarray = ds["Y"]
    valid: np.ndarray = ds["target_valid"]

    n = len(timestamps)
    t_min = int(timestamps[0])
    t_max = int(timestamps[-1])
    total_days = (t_max - t_min) / 86_400.0
    print(f"[bench] Span: {total_days:.1f} days | ticks={n:,} | valid={int(valid.sum()):,} | features={X.shape[1]}")

    # Build 6 expanding walk-forward OOS folds over final ~72 days
    oos_start = t_max - int(TEST_DAYS * 86_400)
    fold_width = (t_max - oos_start) / float(N_FOLDS)

    model_keys = ("ZERO_BASELINE", "HAWKES_PROPAGATOR_KALMAN", "ONLINE_GRU_TRAJECTORY", "CAUSAL_TCN_TRAJECTORY", "PHYSICS_NEURAL_BLEND")
    oos_indices: list[np.ndarray] = []
    oos_preds: dict[str, list[tuple[np.ndarray, np.ndarray, np.ndarray]]] = {k: [] for k in model_keys}
    fold_logs: list[dict[str, Any]] = []
    latencies_ms: dict[str, list[float]] = defaultdict(list)
    hawkes_weights_last: list[tuple[str, float]] = []

    for fi in range(N_FOLDS):
        ft0 = time.time()
        te_start = int(oos_start + fi * fold_width)
        te_end = int(t_max + 1 if fi == N_FOLDS - 1 else oos_start + (fi + 1) * fold_width)
        va_end = te_start - EMBARGO_SEC
        va_start = va_end - int(VAL_DAYS * 86_400)
        tr_end = va_start - EMBARGO_SEC

        m_tr = timestamps <= tr_end
        m_va = (timestamps >= va_start) & (timestamps <= va_end)
        m_te = (timestamps >= te_start) & (timestamps < te_end)

        # Slice contiguous arrays per split (keeps session rollout intact!)
        tr_idx = np.flatnonzero(m_tr)
        va_idx = np.flatnonzero(m_va)
        te_idx = np.flatnonzero(m_te)
        te_valid_local = valid[te_idx]
        if tr_idx.size < 5_000 or va_idx.size < 500 or te_valid_local.sum() < 200:
            print(f"[bench] Skipping fold {fi+1}: insufficient rows")
            continue

        s_tr, e_tr = int(tr_idx[0]), int(tr_idx[-1]) + 1
        s_va, e_va = int(va_idx[0]), int(va_idx[-1]) + 1
        s_te, e_te = int(te_idx[0]), int(te_idx[-1]) + 1

        X_tr, Y_tr, sid_tr, v_tr, ts_tr = X[s_tr:e_tr], Y[s_tr:e_tr], session_ids[s_tr:e_tr], valid[s_tr:e_tr], timestamps[s_tr:e_tr]
        X_va, Y_va, sid_va, v_va = X[s_va:e_va], Y[s_va:e_va], session_ids[s_va:e_va], valid[s_va:e_va]
        X_te, sid_te, v_te = X[s_te:e_te], session_ids[s_te:e_te], valid[s_te:e_te]

        print(
            f"\n[bench] === Fold {fi+1}/{N_FOLDS} === "
            f"train={int(v_tr.sum()):,} ({(ts_tr[-1]-ts_tr[0])/86400:.1f}d) | "
            f"val={int(v_va.sum()):,} | test={int(v_te.sum()):,} "
            f"({datetime.fromtimestamp(te_start, tz=timezone.utc).strftime('%m-%d')}.."
            f"{datetime.fromtimestamp(te_end-1, tz=timezone.utc).strftime('%m-%d')})"
        )

        # 1. Hawkes + Propagator + Online Kalman (Pure NumPy/SciPy)
        t1 = time.time()
        m_hk = HawkesPropagatorKalmanModel(half_life_days=45.0)
        hk_info = m_hk.fit(X_tr, Y_tr, sid_tr, v_tr, X_va, Y_va, sid_va, v_va, ts_train=ts_tr)
        pv_hk = m_hk.predict_trajectory_batch(X_va, sid_va)
        pt_hk = m_hk.predict_trajectory_batch(X_te, sid_te)
        lat_hk = m_hk.benchmark_step_latency_ms(X_te[0], n_iters=200)
        latencies_ms["HAWKES_PROPAGATOR_KALMAN"].append(lat_hk)
        hawkes_weights_last = m_hk.top_pattern_weights_summary(top_k=14)
        print(f"  [HAWKES] {time.time()-t1:.1f}s | lat={lat_hk:.3f}ms | {hk_info}")

        # 2. Online GRU Trajectory (PyTorch CPU — full 4.4m history, decorrelated stride=12)
        t1 = time.time()
        m_gru = OnlineGRUTrajectoryModel(
            seq_len=60, hidden_dim=64, num_layers=2, dropout=0.15,
            train_stride=12, batch_size=1024, epochs=10, early_stop_patience=3,
            lr=2e-3, seed=42 + fi, num_threads=12,
        )
        gru_info = m_gru.fit(X_tr, Y_tr, sid_tr, v_tr, X_va, Y_va, sid_va, v_va)
        pv_gru = m_gru.predict_trajectory_batch(X_va, sid_va)
        pt_gru = m_gru.predict_trajectory_batch(X_te, sid_te)
        lat_gru = m_gru.benchmark_step_latency_ms(X_te[0], n_iters=100)
        latencies_ms["ONLINE_GRU_TRAJECTORY"].append(lat_gru)
        print(f"  [GRU]    {time.time()-t1:.1f}s | lat={lat_gru:.3f}ms | {gru_info}")

        # 3. Causal Dilated TCN Trajectory (PyTorch CPU — full 4.4m history, decorrelated stride=12)
        t1 = time.time()
        m_tcn = CausalTCNTrajectoryModel(
            seq_len=60, channels=48, dilations=(1, 2, 4, 8, 16), dropout=0.15,
            train_stride=12, batch_size=1024, epochs=10, early_stop_patience=3,
            lr=2e-3, seed=1337 + fi, num_threads=12,
        )
        tcn_info = m_tcn.fit(X_tr, Y_tr, sid_tr, v_tr, X_va, Y_va, sid_va, v_va)
        pv_tcn = m_tcn.predict_trajectory_batch(X_va, sid_va)
        pt_tcn = m_tcn.predict_trajectory_batch(X_te, sid_te)
        lat_tcn = m_tcn.benchmark_step_latency_ms(X_te[:60], n_iters=50)
        latencies_ms["CAUSAL_TCN_TRAJECTORY"].append(lat_tcn)
        print(f"  [TCN]    {time.time()-t1:.1f}s | lat={lat_tcn:.3f}ms | {tcn_info}")

        # 4. OOF Physics + Neural Convex Blend (weights fitted strictly on purged val!)
        blend = OOFPhysicsNeuralBlend(["HAWKES", "GRU", "TCN"])
        b_weights = blend.fit_from_val_predictions([pv_hk, pv_gru, pv_tcn], Y_va, v_va)
        pt_bl = blend.combine([pt_hk, pt_gru, pt_tcn], calibrate=True)
        print(f"  [BLEND]  weights={b_weights} | fold elapsed={time.time()-ft0:.1f}s")

        # Keep strictly valid unseen test rows
        keep_local = np.flatnonzero(v_te)
        global_idx = s_te + keep_local
        oos_indices.append(global_idx)
        z0 = np.zeros((len(keep_local), HORIZON_STEPS), dtype=np.float32)
        oos_preds["ZERO_BASELINE"].append((z0 - 10.0, z0, z0 + 10.0))
        oos_preds["HAWKES_PROPAGATOR_KALMAN"].append((pt_hk[0][keep_local], pt_hk[1][keep_local], pt_hk[2][keep_local]))
        oos_preds["ONLINE_GRU_TRAJECTORY"].append((pt_gru[0][keep_local], pt_gru[1][keep_local], pt_gru[2][keep_local]))
        oos_preds["CAUSAL_TCN_TRAJECTORY"].append((pt_tcn[0][keep_local], pt_tcn[1][keep_local], pt_tcn[2][keep_local]))
        oos_preds["PHYSICS_NEURAL_BLEND"].append((pt_bl[0][keep_local], pt_bl[1][keep_local], pt_bl[2][keep_local]))

        # Log quick fold headline
        y_k = Y[global_idx]
        fold_logs.append({
            "fold": fi + 1,
            "test_start_utc": datetime.fromtimestamp(te_start, tz=timezone.utc).strftime("%Y-%m-%d"),
            "test_end_utc": datetime.fromtimestamp(te_end - 1, tz=timezone.utc).strftime("%Y-%m-%d"),
            "train_valid_n": int(v_tr.sum()),
            "test_valid_n": int(len(global_idx)),
            "blend_weights": b_weights,
            "hawkes": hk_info,
            "gru": gru_info,
            "tcn": tcn_info,
            "fold_ic_5m": {
                k: round(_safe_ic(oos_preds[k][-1][1][:, 19], y_k[:, 19]), 4)
                for k in ("HAWKES_PROPAGATOR_KALMAN", "ONLINE_GRU_TRAJECTORY", "CAUSAL_TCN_TRAJECTORY", "PHYSICS_NEURAL_BLEND")
            },
            "fold_ic_15m": {
                k: round(_safe_ic(oos_preds[k][-1][1][:, 59], y_k[:, 59]), 4)
                for k in ("HAWKES_PROPAGATOR_KALMAN", "ONLINE_GRU_TRAJECTORY", "CAUSAL_TCN_TRAJECTORY", "PHYSICS_NEURAL_BLEND")
            },
        })

    # Concatenate ALL unseen OOS ticks
    all_idx = np.concatenate(oos_indices)
    ts_oos = timestamps[all_idx]
    y_oos = Y[all_idx]
    vol_oos = X[all_idx, FEATURE_NAMES.index("vol_3m_bps")]

    # Build realistic delayed execution returns:
    # +15s entry: log(mid[i+1+k+1] / mid[i+1])  for k=0..58
    # +30s entry: log(mid[i+2+k+1] / mid[i+2])  for k=0..57
    log_mid = np.log(np.maximum(1.0, mid_px)) * 10_000.0
    m_oos = len(all_idx)
    y_d15 = np.zeros((m_oos, HORIZON_STEPS), dtype=np.float32)
    y_d30 = np.zeros((m_oos, HORIZON_STEPS), dtype=np.float32)
    d15_ok = np.zeros(m_oos, dtype=bool)
    d30_ok = np.zeros(m_oos, dtype=bool)
    for j, gi in enumerate(all_idx):
        g = int(gi)
        if g + 1 + HORIZON_STEPS < n and session_ids[g + 1 + HORIZON_STEPS] == session_ids[g] and (timestamps[g + 1 + HORIZON_STEPS] - timestamps[g]) == (HORIZON_STEPS + 1) * STEP_SEC:
            y_d15[j, :HORIZON_STEPS - 1] = (log_mid[g + 2:g + 1 + HORIZON_STEPS] - log_mid[g + 1]).astype(np.float32)
            d15_ok[j] = True
        if g + 2 + HORIZON_STEPS < n and session_ids[g + 2 + HORIZON_STEPS] == session_ids[g] and (timestamps[g + 2 + HORIZON_STEPS] - timestamps[g]) == (HORIZON_STEPS + 2) * STEP_SEC:
            y_d30[j, :HORIZON_STEPS - 2] = (log_mid[g + 3:g + 1 + HORIZON_STEPS] - log_mid[g + 2]).astype(np.float32)
            d30_ok[j] = True

    merged_preds: dict[str, tuple[np.ndarray, np.ndarray, np.ndarray]] = {
        k: (
            np.concatenate([p[0] for p in oos_preds[k]], axis=0),
            np.concatenate([p[1] for p in oos_preds[k]], axis=0),
            np.concatenate([p[2] for p in oos_preds[k]], axis=0),
        )
        for k in model_keys
    }

    global_scores = {
        k: _compute_metrics(
            merged_preds[k][0], merged_preds[k][1], merged_preds[k][2], y_oos,
            y_delay_15=y_d15, y_delay_30=y_d30, delay_15_mask=d15_ok, delay_30_mask=d30_ok,
        )
        for k in model_keys
    }
    strat_scores = _run_50_random_slices(
        ts_oos, vol_oos, y_oos,
        {k: merged_preds[k] for k in model_keys if k != "ZERO_BASELINE"},
    )

    results = {
        "generated_utc": datetime.now(timezone.utc).isoformat(),
        "elapsed_sec": round(time.time() - t_all, 1),
        "dataset": {
            "offer_count": ds["offer_count"],
            "total_ticks_15s": int(n),
            "total_valid_targets": int(valid.sum()),
            "dropped_extreme_targets": ds["dropped_extreme_targets"],
            "feature_dim": int(X.shape[1]),
            "span_days": round(total_days, 1),
            "start_utc": datetime.fromtimestamp(t_min, tz=timezone.utc).strftime("%Y-%m-%d %H:%MZ"),
            "end_utc": datetime.fromtimestamp(t_max, tz=timezone.utc).strftime("%Y-%m-%d %H:%MZ"),
            "oos_total_ticks": int(m_oos),
        },
        "avg_step_latency_ms": {
            k: round(float(np.mean(v)), 3) for k, v in latencies_ms.items()
        },
        "hawkes_top_features": hawkes_weights_last,
        "folds": fold_logs,
        "global_oos": global_scores,
        "stratified_analysis": strat_scores,
    }
    OUT_JSON.parent.mkdir(parents=True, exist_ok=True)
    OUT_JSON.write_text(json.dumps(results, ensure_ascii=False, indent=2), encoding="utf-8")

    print("\n================ GLOBAL UNSEEN OOS SCORECARD ================")
    for k in model_keys:
        g = global_scores[k]
        h = g["horizons"]
        lat = results["avg_step_latency_ms"].get(k, 0.0)
        print(
            f"{k:26s} | 60pt_RMSE={g['full_60pt_rmse_bps']:6.3f} | cos={g['path_cosine_sim']:+.4f} | "
            f"cov={g['full_60pt_cov80']:.3f} | lat={lat:.3f}ms\n"
            f"   1m: IC={h['1m']['ic']:+.4f} (d15={h['1m'].get('ic_delay15s',0):+.4f}) top20={h['1m']['hit_top20']*100:4.1f}% ({h['1m']['avg_top20_bps']:+.2f}bps) | "
            f"5m: IC={h['5m']['ic']:+.4f} (d15={h['5m'].get('ic_delay15s',0):+.4f}, d30={h['5m'].get('ic_delay30s',0):+.4f}) top20={h['5m']['hit_top20']*100:4.1f}% ({h['5m']['avg_top20_bps']:+.2f}bps) | "
            f"15m: IC={h['15m']['ic']:+.4f} (d30={h['15m'].get('ic_delay30s',0):+.4f}) top20={h['15m']['hit_top20']*100:4.1f}% ({h['15m']['avg_top20_bps']:+.2f}bps)"
        )
    print(f"\n[bench] Saved full results to {OUT_JSON} ({results['elapsed_sec']}s total)")


if __name__ == "__main__":
    main()
