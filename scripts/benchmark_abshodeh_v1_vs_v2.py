#!/usr/bin/env python3
"""Full 4.4-month 6-fold purged walk-forward benchmark: V1 vs V2 on clean non-conditional data.

CRITICAL FAIRNESS LOCK:
- Both ``ds_v1`` (``legacy_v1_mode=True``) and ``ds_v2`` (``legacy_v1_mode=False``)
  are built from the EXACT same canonical clean archive (``abshodeh_offers_clean_4m.sqlite3``).
- EVERY candidate (including ``V1_BASELINE``!) is scored against the EXACT SAME
  V2 clean midpoint target ``Y_v2`` on identical intersecting timestamps across
  ``delay = +0s, +15s, +30s, +60s``.
- Zero imports from ``v4_brain``.
"""

from __future__ import annotations

from collections import defaultdict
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

from core.market_intelligence.abshodeh_trajectory import STEP_SEC, build_15s_dataset
from core.market_intelligence.abshodeh_trajectory.clock import (
    JALALI_WEEKDAY_FA,
    session_block_label,
    tehran_clock_info,
)
from core.market_intelligence.abshodeh_trajectory.models import (
    HawkesPropagatorKalmanModel,
    OOFPhysicsNeuralBlend,
    OnlineGRUTrajectoryModel,
)
from core.market_intelligence.abshodeh_trajectory.offer_stream import (
    DEFAULT_CLEAN_OFFERS_ARCHIVE_DB,
    DEFAULT_DATASET_CACHE_PATH,
    V2_STRUCTURAL_FEATURE_NAMES,
)

V1_CACHE_PATH = Path("/srv/trading-bot/market-data/abshodeh-trajectory/cache/dataset_15s_v1_clean.npz")
OUT_JSON = Path("/srv/trading-bot/market-data/abshodeh-trajectory/benchmark_v1_vs_v2_results.json")

EMBARGO_SEC = 2 * 3_600
VAL_DAYS = 7.0
N_FOLDS = 6
TEST_DAYS = 72.0
KEY_STEPS: tuple[tuple[str, int], ...] = (("1m", 3), ("3m", 11), ("5m", 19), ("10m", 39), ("15m", 59))


def _safe_ic(a: np.ndarray, b: np.ndarray) -> float:
    if len(a) < 25 or float(np.std(a)) < 1e-9 or float(np.std(b)) < 1e-9:
        return 0.0
    v = float(spearmanr(a, b).statistic)
    return v if math.isfinite(v) else 0.0


def _delayed_targets(
    mid_v2: np.ndarray,
    ts: np.ndarray,
    sess: np.ndarray,
    valid: np.ndarray,
    Y_v2: np.ndarray,
    delay_steps: int,
) -> tuple[np.ndarray, np.ndarray]:
    """Return ``(mask, Y_delayed)`` shifted by ``delay_steps * 15s`` entry lag."""
    n = len(mid_v2)
    if delay_steps == 0:
        return valid.copy(), Y_v2.copy()
    mask = valid.copy()
    mask[-delay_steps:] = False
    ok_span = (sess[:-delay_steps] == sess[delay_steps:]) & ((ts[delay_steps:] - ts[:-delay_steps]) == delay_steps * STEP_SEC)
    mask[:-delay_steps] &= ok_span
    log_m = np.log(np.maximum(1.0, mid_v2)) * 10_000.0
    y_del = Y_v2.copy()
    idx = np.flatnonzero(mask)
    shift = (log_m[idx + delay_steps] - log_m[idx]).astype(np.float32)
    y_del[idx] -= shift[:, None]
    return mask, y_del


def _eval_model(
    name: str,
    p10: np.ndarray,
    p50: np.ndarray,
    p90: np.ndarray,
    Y_v2: np.ndarray,
    mid_v2: np.ndarray,
    ts: np.ndarray,
    sess: np.ndarray,
    valid: np.ndarray,
    latency_ms: float,
) -> dict[str, Any]:
    idx = np.flatnonzero(valid)
    p10_ok, p50_ok, p90_ok, y_ok = p10[idx], p50[idx], p90[idx], Y_v2[idx]
    rmse = float(np.sqrt(np.mean((y_ok - p50_ok) ** 2)))
    cov80 = float(np.mean((y_ok >= p10_ok) & (y_ok <= p90_ok)) * 100.0)

    delays_out: dict[str, Any] = {}
    for d_steps, d_label in ((0, "d0"), (1, "d15"), (2, "d30"), (4, "d60")):
        d_mask, y_del = _delayed_targets(mid_v2, ts, sess, valid, Y_v2, d_steps)
        d_idx = np.flatnonzero(d_mask)
        hm: dict[str, Any] = {}
        for h_lbl, hi in KEY_STEPS:
            pv = p50[d_idx, hi]
            yv = y_del[d_idx, hi]
            ic = _safe_ic(pv, yv)
            nz = (np.abs(yv) > 1e-6) & (np.abs(pv) > 1e-6)
            hit = float(np.mean((pv[nz] > 0) == (yv[nz] > 0)) * 100.0) if nz.any() else 0.0
            thr20 = float(np.percentile(np.abs(pv), 80)) if len(pv) >= 50 else 0.0
            t20 = (np.abs(pv) >= thr20) & (np.abs(yv) > 1e-6)
            t20_hit = float(np.mean((pv[t20] > 0) == (yv[t20] > 0)) * 100.0) if t20.any() else 0.0
            t20_ret = float(np.mean(np.sign(pv[t20]) * yv[t20])) if t20.any() else 0.0
            bias = float(np.mean(pv - yv))
            hm[h_lbl] = {
                "ic": round(ic, 4),
                "hit_pct": round(hit, 1),
                "top20_hit_pct": round(t20_hit, 1),
                "top20_ret_bps": round(t20_ret, 2),
                "bias_bps": round(bias, 3),
            }
        delays_out[d_label] = hm

    # Hour blocks (0s & +15s) and Jalali weekdays (+15s)
    d1_mask, y_d1 = _delayed_targets(mid_v2, ts, sess, valid, Y_v2, 1)
    by_block: dict[str, list[int]] = defaultdict(list)
    by_wd: dict[str, list[int]] = defaultdict(list)
    for ii in np.flatnonzero(d1_mask):
        clk = tehran_clock_info(int(ts[ii]))
        by_block[session_block_label(clk.tehran_hour)].append(int(ii))
        by_wd[JALALI_WEEKDAY_FA[clk.jalali_weekday]].append(int(ii))

    hour_blocks: dict[str, Any] = {}
    for blk in ("09-11", "11-14", "14-17", "17-20", "20-22"):
        bi = np.asarray(by_block.get(blk, []), dtype=np.int64)
        if len(bi) < 50:
            continue
        hour_blocks[blk] = {
            "n": int(len(bi)),
            "ic_5m_d0": round(_safe_ic(p50[bi, 19], Y_v2[bi, 19]), 4),
            "ic_15m_d0": round(_safe_ic(p50[bi, 59], Y_v2[bi, 59]), 4),
            "ic_5m_d15": round(_safe_ic(p50[bi, 19], y_d1[bi, 19]), 4),
            "ic_15m_d15": round(_safe_ic(p50[bi, 59], y_d1[bi, 59]), 4),
        }

    weekdays: dict[str, Any] = {}
    for wd in JALALI_WEEKDAY_FA:
        wi = np.asarray(by_wd.get(wd, []), dtype=np.int64)
        if len(wi) < 50:
            continue
        weekdays[wd] = {
            "n": int(len(wi)),
            "ic_5m_d15": round(_safe_ic(p50[wi, 19], y_d1[wi, 19]), 4),
            "ic_15m_d15": round(_safe_ic(p50[wi, 59], y_d1[wi, 59]), 4),
        }

    # 50 random stratified 60-minute slices on delay=+15s
    rng = np.random.default_rng(2027)
    d1_idx = np.flatnonzero(d1_mask)
    slice_pos = {"1m": 0, "5m": 0, "15m": 0}
    n_slices = 0
    if len(d1_idx) > 400:
        for _ in range(50):
            s_pick = int(rng.choice(d1_idx[:-1]))
            t_start = int(ts[s_pick])
            sm = d1_mask & (ts >= t_start) & (ts < t_start + 3_600)
            si = np.flatnonzero(sm)
            if len(si) < 30:
                continue
            n_slices += 1
            for lbl, hi in (("1m", 3), ("5m", 19), ("15m", 59)):
                if _safe_ic(p50[si, hi], y_d1[si, hi]) > 0.0:
                    slice_pos[lbl] += 1

    mean_d15_ic = round(
        (delays_out["d15"]["1m"]["ic"] + delays_out["d15"]["5m"]["ic"] + delays_out["d15"]["15m"]["ic"]) / 3.0,
        4,
    )
    neg_blocks_15m_d0 = sum(1 for v in hour_blocks.values() if v["ic_15m_d0"] < 0.0)
    neg_blocks_15m_d15 = sum(1 for v in hour_blocks.values() if v["ic_15m_d15"] < 0.0)

    return {
        "model": name,
        "n": int(len(idx)),
        "rmse_60pt": round(rmse, 3),
        "cov80_pct": round(cov80, 1),
        "latency_ms": round(float(latency_ms), 3),
        "mean_d15_ic": mean_d15_ic,
        "neg_blocks_15m_d0": neg_blocks_15m_d0,
        "neg_blocks_15m_d15": neg_blocks_15m_d15,
        "delays": delays_out,
        "hour_blocks": hour_blocks,
        "weekdays": weekdays,
        "slices_50_d15_pos_pct": {k: round(v / max(1, n_slices) * 100.0, 1) for k, v in slice_pos.items()},
    }


def main() -> int:
    t_all = time.time()
    print("[bench] Building/loading clean V1 and V2 datasets (100% non-conditional archive) ...")
    ds_v1 = build_15s_dataset(
        archive_db=DEFAULT_CLEAN_OFFERS_ARCHIVE_DB,
        cache_path=V1_CACHE_PATH,
        legacy_v1_mode=True,
        log_progress=True,
    )
    ds_v2 = build_15s_dataset(
        archive_db=DEFAULT_CLEAN_OFFERS_ARCHIVE_DB,
        cache_path=DEFAULT_DATASET_CACHE_PATH,
        legacy_v1_mode=False,
        log_progress=True,
    )

    # Align identically on intersecting timestamps (exact apples-to-apples fairness!)
    ts1 = ds_v1["timestamps"]
    ts2 = ds_v2["timestamps"]
    common_ts, i1, i2 = np.intersect1d(ts1, ts2, return_indices=True)
    print(f"[bench] Aligned common ticks: {len(common_ts):,} (v1={len(ts1):,}, v2={len(ts2):,})")

    X1 = ds_v1["X"][i1]
    Y1_raw = ds_v1["Y"][i1]
    s1 = ds_v1["session_ids"][i1]
    v1_ok = ds_v1["target_valid"][i1]

    X2 = ds_v2["X"][i2]
    Y2 = ds_v2["Y"][i2]
    mid2 = ds_v2["mid_px"][i2]
    s2 = ds_v2["session_ids"][i2]
    v2_ok = ds_v2["target_valid"][i2]
    both_ok = v1_ok & v2_ok

    max_ts = int(common_ts[-1])
    test_start_all = max_ts - int(TEST_DAYS * 86_400)
    fold_edges = np.linspace(test_start_all, max_ts + 1, N_FOLDS + 1, dtype=np.int64)

    names = [
        "V1_BASELINE",
        "V2_HAWKES",
        "V2_RECENCY_GRU",
        "V2_BLEND",
    ]
    preds_all: dict[str, tuple[list[np.ndarray], list[np.ndarray], list[np.ndarray]]] = {
        nm: ([], [], []) for nm in names
    }
    te_idx_all: list[np.ndarray] = []
    latencies: dict[str, list[float]] = {nm: [] for nm in names}

    for f in range(N_FOLDS):
        t0_f = time.time()
        te_lo = int(fold_edges[f])
        te_hi = int(fold_edges[f + 1])
        va_lo = te_lo - int(VAL_DAYS * 86_400)
        va_hi = te_lo - EMBARGO_SEC
        tr_hi = va_lo - EMBARGO_SEC

        m_tr = common_ts <= tr_hi
        m_va = (common_ts >= va_lo) & (common_ts <= va_hi)
        m_te = (common_ts >= te_lo) & (common_ts < te_hi)
        te_idx = np.flatnonzero(m_te)
        te_idx_all.append(te_idx)
        print(f"\n[bench] Fold {f+1}/{N_FOLDS}: train={int(m_tr.sum()):,} val={int(m_va.sum()):,} test={int(len(te_idx)):,}")

        # 0. V1 BASELINE (legacy_v1_mode features + V1 Hawkes settings, trained on Y1_raw!)
        m_v1 = HawkesPropagatorKalmanModel(
            ridge_alphas=(2_000.0, 10_000.0, 30_000.0, 80_000.0, 200_000.0),
            exclude_calendar=False,
            exclude_features=V2_STRUCTURAL_FEATURE_NAMES,
            zero_intercept=False,
            horizon_normalize=False,
        )
        m_v1.fit(X1[m_tr], Y1_raw[m_tr], s1[m_tr], both_ok[m_tr], X1[m_va], Y1_raw[m_va], s1[m_va], both_ok[m_va], ts_train=common_ts[m_tr])
        p_v1 = m_v1.predict_trajectory_batch(X1[m_te], s1[m_te])
        latencies["V1_BASELINE"].append(m_v1.benchmark_step_latency_ms(X1[te_idx[0]], 100))

        # 1. V2 HAWKES (ablation-proven defaults: sin_day/cos_day kept, weekday excluded, zero_intercept=False, horizon_normalize=False)
        m_v2h = HawkesPropagatorKalmanModel()
        fh = m_v2h.fit(X2[m_tr], Y2[m_tr], s2[m_tr], both_ok[m_tr], X2[m_va], Y2[m_va], s2[m_va], both_ok[m_va], ts_train=common_ts[m_tr])
        p_h_va = m_v2h.predict_trajectory_batch(X2[m_va], s2[m_va])
        p_h_te = m_v2h.predict_trajectory_batch(X2[m_te], s2[m_te])
        lat_h = m_v2h.benchmark_step_latency_ms(X2[te_idx[0]], 100)
        latencies["V2_HAWKES"].append(lat_h)

        # 2. V2 RECENCY GRU (ablation-proven defaults: sin_day/cos_day kept, weekday excluded, 45d recency, horizon_normalize=True)
        m_v2g = OnlineGRUTrajectoryModel(
            seq_len=60,
            hidden_dim=64,
            num_layers=2,
            dropout=0.15,
            train_stride=12,
            batch_size=1024,
            epochs=10,
            early_stop_patience=3,
            lr=1.5e-3,
            seed=42 + f,
            num_threads=12,
        )
        fg = m_v2g.fit(X2[m_tr], Y2[m_tr], s2[m_tr], both_ok[m_tr], X2[m_va], Y2[m_va], s2[m_va], both_ok[m_va], ts_train=common_ts[m_tr])
        p_g_va = m_v2g.predict_trajectory_batch(X2[m_va], s2[m_va])
        p_g_te = m_v2g.predict_trajectory_batch(X2[m_te], s2[m_te])
        lat_g = m_v2g.benchmark_step_latency_ms(X2[te_idx[0]], 50)
        latencies["V2_RECENCY_GRU"].append(lat_g)

        # 3. V2 BLEND (fast 2-model SLSQP blend on purged val, ~0.54 ms total — no HGB!)
        bl = OOFPhysicsNeuralBlend(["V2_HAWKES", "V2_RECENCY_GRU"])
        bw = bl.fit_from_val_predictions([p_h_va, p_g_va], Y2[m_va], both_ok[m_va], horizon_normalize=False)
        p_b_te = bl.combine([p_h_te, p_g_te], calibrate=True)
        latencies["V2_BLEND"].append(lat_h + lat_g)

        print(f"  hawkes_a={fh['best_alpha']} k={fh['kalman_gain']} | gru_ep={fg['epochs_run']} | blend_w={bw} ({time.time()-t0_f:.1f}s)")
        for nm, pp in (
            ("V1_BASELINE", p_v1),
            ("V2_HAWKES", p_h_te),
            ("V2_RECENCY_GRU", p_g_te),
            ("V2_BLEND", p_b_te),
        ):
            preds_all[nm][0].append(pp[0])
            preds_all[nm][1].append(pp[1])
            preds_all[nm][2].append(pp[2])

    cat_idx = np.concatenate(te_idx_all)
    ts_ev = common_ts[cat_idx]
    s_ev = s2[cat_idx]
    mid_ev = mid2[cat_idx]
    Y_ev = Y2[cat_idx]
    v_ev = both_ok[cat_idx]

    results: dict[str, Any] = {
        "generated_epoch": int(time.time()),
        "total_common_ticks": int(len(common_ts)),
        "oos_valid_ticks": int(v_ev.sum()),
        "models": {},
    }
    print("\n================ FINAL OOS COMPARISON (EXACT SAME V2 CLEAN TARGET Y_v2) ================")
    for nm in names:
        p10 = np.vstack(preds_all[nm][0])
        p50 = np.vstack(preds_all[nm][1])
        p90 = np.vstack(preds_all[nm][2])
        lat = float(np.median(latencies[nm]))
        ev = _eval_model(nm, p10, p50, p90, Y_ev, mid_ev, ts_ev, s_ev, v_ev, lat)
        results["models"][nm] = ev
        d0, d15, d30 = ev["delays"]["d0"], ev["delays"]["d15"], ev["delays"]["d30"]
        print(
            f"{nm:20s} | RMSE={ev['rmse_60pt']:.3f} Cov={ev['cov80_pct']:.1f}% lat={ev['latency_ms']:.2f}ms | "
            f"d0(1/5/15)={d0['1m']['ic']:+.3f}/{d0['5m']['ic']:+.3f}/{d0['15m']['ic']:+.3f} | "
            f"d15(1/5/15)={d15['1m']['ic']:+.3f}/{d15['5m']['ic']:+.3f}/{d15['15m']['ic']:+.3f} (mean={ev['mean_d15_ic']:+.4f}) | "
            f"d30(5/15)={d30['5m']['ic']:+.3f}/{d30['15m']['ic']:+.3f} | "
            f"negBlk15(d0/d15)={ev['neg_blocks_15m_d0']}/{ev['neg_blocks_15m_d15']} | "
            f"bias(5/15)={d0['5m']['bias_bps']:+.2f}/{d0['15m']['bias_bps']:+.2f}"
        )

    # Evaluate strict promotion gate against V1_BASELINE
    v1_m = results["models"]["V1_BASELINE"]
    cands = ["V2_HAWKES", "V2_RECENCY_GRU", "V2_BLEND"]
    best_cand = max(cands, key=lambda c: results["models"][c]["mean_d15_ic"])
    bc = results["models"][best_cand]
    gate = {
        "champion": best_cand,
        "beat_mean_d15_ic": bc["mean_d15_ic"] > v1_m["mean_d15_ic"],
        "beat_d15_5m_ic": bc["delays"]["d15"]["5m"]["ic"] > v1_m["delays"]["d15"]["5m"]["ic"],
        "beat_d15_15m_ic": bc["delays"]["d15"]["15m"]["ic"] > v1_m["delays"]["d15"]["15m"]["ic"],
        "fewer_or_zero_neg_blocks_15m": (bc["neg_blocks_15m_d0"] <= v1_m["neg_blocks_15m_d0"]) and (bc["neg_blocks_15m_d15"] <= v1_m["neg_blocks_15m_d15"]),
        "smaller_abs_bias_5_15": (
            abs(bc["delays"]["d0"]["5m"]["bias_bps"]) <= abs(v1_m["delays"]["d0"]["5m"]["bias_bps"])
            and abs(bc["delays"]["d0"]["15m"]["bias_bps"]) <= abs(v1_m["delays"]["d0"]["15m"]["bias_bps"])
        ),
        "cov80_in_band": 75.0 <= bc["cov80_pct"] <= 85.0,
        "latency_under_3ms": bc["latency_ms"] < 3.0,
    }
    gate["all_passed"] = all(v for k, v in gate.items() if k != "champion")
    results["promotion_gate"] = gate
    results["elapsed_sec"] = round(time.time() - t_all, 1)

    OUT_JSON.parent.mkdir(parents=True, exist_ok=True)
    OUT_JSON.write_text(json.dumps(results, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"\n[bench] Promotion gate: {json.dumps(gate, ensure_ascii=False)}")
    print(f"[bench] Saved full results to {OUT_JSON} ({results['elapsed_sec']:.1f}s)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
