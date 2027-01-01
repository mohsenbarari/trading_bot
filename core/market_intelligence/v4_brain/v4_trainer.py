"""V4.0.1 Production Trainer & Single-Pipeline OOS Evaluator.

Guarantees ZERO lab-vs-production divergence:
- ``evaluate_v4_production_oos()`` runs the EXACT same desk features, nested-OOF
  ``DynamicPatternScorer6D.fit_transform_oof``, strictly out-of-fold Desk Heads,
  additive ``STRUCTURAL_BLEND`` Master Brain, and ``AdaptiveConformalBand`` used by
  ``train_v4_bundle()`` and ``v4_live_runner.py``.
- ``train_v4_bundle()`` saves strictly under ``data_dir/models/v4_bundle_latest.pkl``
  with a ``.pkl.bak`` rollback copy and registers metadata in ``master_v4_brain.sqlite3``.
"""

from __future__ import annotations

from datetime import datetime, timezone
import json
import math
import os
from pathlib import Path
import pickle
import shutil
import time
from typing import Any

import numpy as np

from .contracts import (
    ENGINE_VERSION,
    HORIZONS_MINUTES,
    HORIZON_FLAT_BPS,
    SCHEMA_VERSION,
    V4_DATA_DIR,
    V4_INTERMARKET_DB,
    V4_OHLCV_DB,
    V4_XAU_INSTITUTIONAL_DB,
    v4_brain_lock,
)
from .db_store import init_master_db, log_master_audit, open_db
from .desk_abshodeh_price import build_abshodeh_price_dataset
from .desk_bubble import build_bubble_dataset
from .desk_heads import (
    AdaptiveConformalBand,
    V4DeskHeadCombiner,
    generate_causal_oof_desk_head,
    generate_causal_oof_offer_6d_pod,
    generate_causal_oof_tabular_pod,
)
from .desk_herat import build_herat_dataset
from .desk_xau import build_xau_dataset
from .master_brain import (
    align_desks_to_master_grid,
    build_topology_matrices,
    evaluate_conviction_ladder,
)
from .modeling import V4TabularPodModel, evaluate_predictions, purged_walk_forward_splits
from .offer_engine import (
    DynamicPatternScorer6D,
    load_abshodeh_offers_arrays,
    scan_abshodeh_offers_chronological,
)

# V4.1 Frozen Core: ALL 16 Desk Heads use IC-gated CONVEX_NONNEG; ALL 4 Master horizons use STRUCTURAL_BLEND
LOCKED_HEAD_METHODS: dict[str, dict[int, str]] = {
    "HERAT": {30: "CONVEX_NONNEG", 60: "CONVEX_NONNEG", 120: "CONVEX_NONNEG", 240: "CONVEX_NONNEG"},
    "XAU": {30: "CONVEX_NONNEG", 60: "CONVEX_NONNEG", 120: "CONVEX_NONNEG", 240: "CONVEX_NONNEG"},
    "ABSHODEH": {30: "CONVEX_NONNEG", 60: "CONVEX_NONNEG", 120: "CONVEX_NONNEG", 240: "CONVEX_NONNEG"},
    "ABSHODEH_PRICE": {30: "CONVEX_NONNEG", 60: "CONVEX_NONNEG", 120: "CONVEX_NONNEG", 240: "CONVEX_NONNEG"},
}

# Hybrid Master combiner (Alpha Lab Phase 1, 2027-01-01):
# - 30/60m: additive STRUCTURAL_BLEND (with causal XAU IC-gate > 0.02) preserves Bubble parity.
# - 120/240m: IC-gated CONVEX_NONNEG drops decaying Bubble/negative XAU legs onto HERAT + ABPRICE.
LOCKED_MASTER_METHODS: dict[int, str] = {
    30: "STRUCTURAL_BLEND",
    60: "STRUCTURAL_BLEND",
    120: "CONVEX_NONNEG",
    240: "CONVEX_NONNEG",
}

POD_SPECS: dict[str, list[tuple[str, str, str, int | None]]] = {
    "HERAT": [
        ("HERAT_POD1_TECH", "POD1", "huber_elastic", 45),
        ("HERAT_POD2_FLOW_3TAB", "POD2", "ridge_demeaned", None),
    ],
    "XAU": [
        ("XAU_POD1_TECH_MTF", "POD1", "lgbm_std", None),
        ("XAU_POD2_INTERMARKET_24H", "POD2", "ridge_demeaned", None),
    ],
    "ABSHODEH": [
        ("BUBBLE_POD1_MEANREV", "POD1", "hgb_sklearn", None),
        ("BUBBLE_POD2_OFFER_6D", "OFFER_6D", "extra_trees", None),
    ],
    "ABSHODEH_PRICE": [
        ("ABPRICE_POD1_TECH", "POD1", "extra_trees", None),
        ("ABPRICE_POD2_OFFER_6D", "OFFER_6D", "hgb_sklearn", None),
        ("ABPRICE_POD3_MICRO", "POD2", "ridge_demeaned", None),
    ],
}


def _tail_rolling_mask(epochs: np.ndarray, rolling_days: int | None) -> np.ndarray:
    if rolling_days is None or len(epochs) == 0:
        return np.ones(len(epochs), dtype=bool)
    cutoff = int(epochs[-1]) - int(rolling_days) * 86_400
    m = epochs >= cutoff
    return m if int(np.sum(m)) >= 80 else np.ones(len(epochs), dtype=bool)


def _align_pod_dict(
    pods: dict[str, dict[str, np.ndarray]],
) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray, list[str]]:
    names = list(pods.keys())
    common = pods[names[0]]["epochs"]
    for nm in names[1:]:
        common = np.intersect1d(common, pods[nm]["epochs"], assume_unique=True)
    common = np.sort(common)
    if len(common) == 0:
        return (
            np.empty(0, dtype=np.int64),
            np.empty(0, dtype=np.float64),
            np.empty((0, len(names)), dtype=np.float64),
            np.empty((0, len(names)), dtype=np.float64),
            names,
        )
    P_cols, Pb_cols = [], []
    y_ref = None
    for nm in names:
        idx = np.searchsorted(pods[nm]["epochs"], common)
        P_cols.append(pods[nm]["pred"][idx])
        Pb_cols.append(pods[nm]["prob_up"][idx])
        if y_ref is None:
            y_ref = pods[nm]["y"][idx]
    return common, np.asarray(y_ref, dtype=np.float64), np.column_stack(P_cols), np.column_stack(Pb_cols), names


def _load_desk_datasets(
    *,
    ohlcv_db: Path | str,
    offer_cache_db: Path | str | None,
    herat_cache_db: Path | str | None,
    intermarket_db: Path | str,
    xau_inst_db: Path | str,
    data_dir: Path | str,
    shared_events: tuple[np.ndarray, np.ndarray] | None,
    skip_offer_scan_if_missing: bool,
) -> dict[str, dict[str, Any]]:
    root = Path(data_dir)
    if shared_events is None:
        ab_cache = Path(offer_cache_db) if offer_cache_db is not None else (root / "archive_cache" / "abshodeh_offers_4m.sqlite3")
        if ab_cache.exists():
            ep_o, sub_o, sd_o, px_o = load_abshodeh_offers_arrays(cache_db=ab_cache)
            shared_events = scan_abshodeh_offers_chronological(ep_o, sub_o, sd_o, px_o)
            del ep_o, sub_o, sd_o, px_o
        elif skip_offer_scan_if_missing:
            shared_events = (np.empty(0, dtype=np.int64), np.empty(0, dtype=np.int8))
        else:
            raise FileNotFoundError(f"Abshodeh offer cache missing: {ab_cache}")

    hr_cache = Path(herat_cache_db) if herat_cache_db is not None else (root / "archive_cache" / "herat_offers_4m.sqlite3")
    return {
        "HERAT": build_herat_dataset(ohlcv_db=ohlcv_db, herat_cache_db=hr_cache, use_trade_quantity_weights=True),
        "XAU": build_xau_dataset(ohlcv_db=ohlcv_db, intermarket_db=intermarket_db, xau_inst_db=xau_inst_db),
        "ABSHODEH": build_bubble_dataset(ohlcv_db=ohlcv_db, shared_offer_events=shared_events),
        "ABSHODEH_PRICE": build_abshodeh_price_dataset(ohlcv_db=ohlcv_db, shared_offer_events=shared_events),
    }


def _compute_strict_oof_pipeline_for_horizon(
    desk_datasets: dict[str, dict[str, Any]],
    horizon_min: int,
    *,
    n_oof_folds: int = 6,
) -> dict[str, Any]:
    """Run strictly leak-free OOF generation for Desks 1-4 heads and Master Brain."""
    h_i = int(horizon_min)
    h_sec = h_i * 60
    h_flat = float(HORIZON_FLAT_BPS.get(h_i, 2.0))
    oof_heads: dict[str, dict[str, np.ndarray]] = {}
    desk_pod_oof: dict[str, tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray, list[str]]] = {}
    desk_oos_metrics: dict[str, dict[str, Any]] = {}

    for dk, specs in POD_SPECS.items():
        ds = desk_datasets[dk]
        pod_oof_map: dict[str, dict[str, np.ndarray]] = {}
        for pnm, dispatch, kind, roll_days in specs:
            if dispatch == "OFFER_6D":
                pod_oof_map[pnm] = generate_causal_oof_offer_6d_pod(
                    ds["pat_counts"], ds["ctx_6d"], ds["targets"][h_i], ds["grid_epochs"],
                    kind=kind, sample_weight=ds["warmup_weight"], n_folds=n_oof_folds, min_train_frac=0.25,
                )
            elif dispatch == "POD1":
                pod_oof_map[pnm] = generate_causal_oof_tabular_pod(
                    ds["X_pod1"], ds["targets"][h_i], ds["grid_epochs"],
                    kind=kind, rolling_days=roll_days, sample_weight=ds["warmup_weight"], n_folds=n_oof_folds, min_train_frac=0.25,
                )
            else:
                pod_oof_map[pnm] = generate_causal_oof_tabular_pod(
                    ds["X_pod2"], ds["targets"][h_i], ds["grid_epochs"],
                    kind=kind, rolling_days=roll_days, sample_weight=ds["warmup_weight"], n_folds=n_oof_folds, min_train_frac=0.25,
                )
        ep_c, y_c, P_c, Pb_c, pn_c = _align_pod_dict(pod_oof_map)
        desk_pod_oof[dk] = (ep_c, y_c, P_c, Pb_c, pn_c)
        # Strictly OOF Desk Head predictions (NEVER in-sample hd.predict(P_c)!)
        oof_heads[dk] = generate_causal_oof_desk_head(
            P_c, Pb_c, y_c, ep_c,
            method=LOCKED_HEAD_METHODS[dk][h_i],
            horizon_sec=h_sec,
            n_folds=n_oof_folds,
            min_train_frac=0.25,
        )
        pod_mets: dict[str, dict[str, Any]] = {}
        for j_p, pnm in enumerate(pn_c):
            pod_mets[pnm] = evaluate_predictions(y_c, P_c[:, j_p], prob_up=Pb_c[:, j_p], flat_bps=h_flat)
        hd_d = oof_heads[dk]
        hd_met = evaluate_predictions(
            hd_d["y"], hd_d["pred"], q10=hd_d.get("q10"), q90=hd_d.get("q90"),
            prob_up=hd_d["prob_up"], flat_bps=h_flat,
        )
        desk_oos_metrics[dk] = {"head": hd_met, "head_method": LOCKED_HEAD_METHODS[dk][h_i], "pods": pod_mets}

    d_ap = desk_datasets["ABSHODEH_PRICE"]
    ap_ep = oof_heads["ABSHODEH_PRICE"]["epochs"]
    ap_y = oof_heads["ABSHODEH_PRICE"]["y"]
    start_eps = [
        int(oof_heads[dk]["epochs"][0])
        for dk in ("HERAT", "XAU", "ABSHODEH", "ABSHODEH_PRICE")
        if len(oof_heads[dk]["epochs"]) > 0
    ]
    if start_eps and len(ap_ep) > 0:
        common_start = max(start_eps)
        cm = ap_ep >= common_start
        if int(np.sum(cm)) >= 40:
            ap_ep = ap_ep[cm]
            ap_y = ap_y[cm]
    pos_ap = np.searchsorted(d_ap["grid_epochs"], ap_ep)
    pos_ap = np.clip(pos_ap, 0, max(0, len(d_ap["grid_epochs"]) - 1))
    aligned = align_desks_to_master_grid(
        ap_ep,
        ap_y,
        herat=oof_heads["HERAT"],
        xau=oof_heads["XAU"],
        bubble=oof_heads["ABSHODEH"],
        abprice=oof_heads["ABSHODEH_PRICE"],
        vol_60m_bps=d_ap["vol_60m_bps"][pos_ap] if len(d_ap["grid_epochs"]) > 0 else None,
    )
    Pm, Pbm, ctx_m, dnames = build_topology_matrices(aligned, "TOPOLOGY_B_DIRECT_4DESK")
    m_method = LOCKED_MASTER_METHODS[h_i]
    m_folds = purged_walk_forward_splits(ap_ep, n_folds=n_oof_folds, min_train_frac=0.25, embargo_sec=14_400)

    ep_l, y_l, pr_l, ql_l, qh_l, pb_l, ag_l = [], [], [], [], [], [], []
    for f in m_folds:
        m_hd = V4DeskHeadCombiner(method=m_method).fit(
            Pm[f.train_idx], Pbm[f.train_idx], ap_y[f.train_idx],
            ctx=ctx_m[f.train_idx] if ctx_m is not None else None,
            epochs=ap_ep[f.train_idx],
            horizon_sec=h_sec,
        )
        pr, ql, qh, pb = m_hd.predict(
            Pm[f.test_idx], Pbm[f.test_idx],
            ctx=ctx_m[f.test_idx] if ctx_m is not None else None,
        )
        ep_l.append(ap_ep[f.test_idx]); y_l.append(ap_y[f.test_idx])
        pr_l.append(pr); ql_l.append(ql); qh_l.append(qh); pb_l.append(pb)
        ag_l.append(aligned["agreement"][f.test_idx])

    if ep_l:
        m_ep_oof = np.concatenate(ep_l)
        m_y_oof = np.concatenate(y_l)
        m_pr_oof = np.concatenate(pr_l)
        m_ql_raw = np.concatenate(ql_l)
        m_qh_raw = np.concatenate(qh_l)
        m_pb_oof = np.concatenate(pb_l)
        m_ag_oof = np.concatenate(ag_l)
        cal = AdaptiveConformalBand(alpha=0.20, window=360, min_settled=25)
        m_ql_oof, m_qh_oof = cal.calibrate_sequence(m_ep_oof, m_pr_oof, m_ql_raw, m_qh_raw, m_y_oof, horizon_sec=h_sec)
        # Signed CQR nonconformity scores for live AdaptiveConformalBand warm start
        raw_cqr_scores = np.maximum(m_ql_raw - m_y_oof, m_y_oof - m_qh_raw)
        cqr_tail = [float(s) for s in raw_cqr_scores[np.isfinite(raw_cqr_scores)][-360:]]
        resid_q80 = float(np.percentile(np.abs(m_y_oof - m_pr_oof), 80)) if len(m_y_oof) >= 20 else 30.0
        ladder = evaluate_conviction_ladder(m_y_oof, m_pr_oof, m_pb_oof, m_ql_oof, m_qh_oof, agreement=m_ag_oof, flat_bps=h_flat)
        tier_cutoffs = ladder.get("_cutoffs", {"TIER_B_TOP50": 0.04, "TIER_A_TOP25": 0.09, "TIER_S_TOP15": 0.14})
        metrics = evaluate_predictions(
            m_y_oof, m_pr_oof, q10=m_ql_oof, q90=m_qh_oof, prob_up=m_pb_oof,
            flat_bps=HORIZON_FLAT_BPS.get(int(horizon_min), 2.0),
        )
    else:
        e0 = np.empty(0, dtype=np.int64)
        f0 = np.empty(0, dtype=np.float64)
        m_ep_oof, m_y_oof, m_pr_oof, m_ql_oof, m_qh_oof, m_pb_oof, m_ag_oof = e0, f0, f0, f0, f0, f0, f0
        cqr_tail = []
        resid_q80 = 30.0
        tier_cutoffs = {"TIER_B_TOP50": 0.04, "TIER_A_TOP25": 0.09, "TIER_S_TOP15": 0.14}
        metrics = evaluate_predictions(f0, f0)

    return {
        "desk_pod_oof": desk_pod_oof,
        "oof_heads": oof_heads,
        "aligned_master": aligned,
        "Pm": Pm,
        "Pbm": Pbm,
        "ctx_m": ctx_m,
        "desk_names": dnames,
        "master_ep": ap_ep,
        "master_y": ap_y,
        "oos_arrays": {
            "epochs": m_ep_oof,
            "y": m_y_oof,
            "pred": m_pr_oof,
            "q10": m_ql_oof,
            "q90": m_qh_oof,
            "prob_up": m_pb_oof,
            "agreement": m_ag_oof,
        },
        "conformal_half_width_bps": max(10.0, resid_q80),
        "cqr_scores_tail": cqr_tail,
        "oos_raw_ql": m_ql_raw if ep_l else np.empty(0, dtype=np.float64),
        "oos_raw_qh": m_qh_raw if ep_l else np.empty(0, dtype=np.float64),
        "oos_raw_pr": m_pr_oof if ep_l else np.empty(0, dtype=np.float64),
        "oos_raw_y": m_y_oof if ep_l else np.empty(0, dtype=np.float64),
        "tier_cutoffs": tier_cutoffs,
        "metrics": metrics,
        "desk_oos_metrics": desk_oos_metrics,
    }


def evaluate_v4_production_oos(
    *,
    ohlcv_db: Path | str = V4_OHLCV_DB,
    offer_cache_db: Path | str | None = None,
    herat_cache_db: Path | str | None = None,
    intermarket_db: Path | str = V4_INTERMARKET_DB,
    xau_inst_db: Path | str = V4_XAU_INSTITUTIONAL_DB,
    data_dir: Path | str = V4_DATA_DIR,
    shared_events: tuple[np.ndarray, np.ndarray] | None = None,
    n_oof_folds: int = 6,
    horizons: tuple[int, ...] = HORIZONS_MINUTES,
    skip_offer_scan_if_missing: bool = False,
) -> dict[int, dict[str, Any]]:
    """Single source of truth for V4.0.1 OOS evaluation (identical to ``train_v4_bundle``)."""
    desk_datasets = _load_desk_datasets(
        ohlcv_db=ohlcv_db,
        offer_cache_db=offer_cache_db,
        herat_cache_db=herat_cache_db,
        intermarket_db=intermarket_db,
        xau_inst_db=xau_inst_db,
        data_dir=data_dir,
        shared_events=shared_events,
        skip_offer_scan_if_missing=skip_offer_scan_if_missing,
    )
    return {
        int(h): _compute_strict_oof_pipeline_for_horizon(desk_datasets, int(h), n_oof_folds=n_oof_folds)
        for h in horizons
    }


def _check_head_reachability_and_monotonicity(
    head: V4DeskHeadCombiner,
    k_inputs: int,
    *,
    label: str,
    ctx_dim: int = 0,
    flat_bps: float = 2.0,
) -> list[str]:
    """Verify head spans <0< with adequate dynamic range & is monotone on diagonal."""
    issues: list[str] = []
    if int(ctx_dim) < 0:
        issues.append(f"{label}: invalid negative ctx_dim={ctx_dim}")
        return issues
    grid = np.linspace(-30.0, 30.0, 25)
    Pm = np.repeat(grid[:, None], k_inputs, axis=1)
    # Companion probabilities monotone with return grid
    pb_g = np.clip(0.5 + grid / 100.0, 0.05, 0.95)
    Pbm = np.repeat(pb_g[:, None], k_inputs, axis=1)
    ctx_g = np.zeros((len(grid), int(ctx_dim)), dtype=np.float64) if int(ctx_dim) > 0 else None
    try:
        pr, ql, qh, pb = head.predict(Pm, Pbm, ctx=ctx_g)
    except Exception as exc:
        issues.append(f"{label}: predict failed (ctx_dim={ctx_dim}): {type(exc).__name__}: {exc}")
        return issues
    if not (np.all(np.isfinite(pr)) and np.all(np.isfinite(pb)) and np.all(np.isfinite(ql)) and np.all(np.isfinite(qh))):
        issues.append(f"{label}: non-finite diagonal outputs (pred/prob/quantiles)")
        return issues
    if np.any(ql > pr + 1e-6) or np.any(pr > qh + 1e-6):
        issues.append(f"{label}: quantile ordering violated on diagonal grid")
    p_min = float(np.min(pr))
    p_max = float(np.max(pr))
    min_span = max(2.0, 2.0 * float(flat_bps))
    if not (p_min < 0.0 < p_max):
        issues.append(f"{label}: collapsed reachability [{p_min:.3f}, {p_max:.3f}] (must span 0)")
    elif (p_max - p_min) < min_span:
        issues.append(
            f"{label}: collapsed span {p_max - p_min:.3f} < {min_span:.3f} [{p_min:.3f}, {p_max:.3f}]"
        )
    diffs = np.diff(pr)
    min_diff = float(np.min(diffs)) if len(diffs) else 0.0
    if min_diff < -1e-6:
        issues.append(f"{label}: non-monotone diagonal step min_diff={min_diff:.4f}")
    pb_min = float(np.min(pb))
    pb_max = float(np.max(pb))
    if not (pb_min < 0.50 < pb_max):
        issues.append(f"{label}: collapsed prob_up reachability [{pb_min:.3f}, {pb_max:.3f}] (must span 0.50)")
    pb_diffs = np.diff(pb)
    pb_min_diff = float(np.min(pb_diffs)) if len(pb_diffs) else 0.0
    if pb_min_diff < -1e-6:
        issues.append(f"{label}: non-monotone prob_up step min_diff={pb_min_diff:.4f}")
    return issues


def train_v4_bundle(
    *,
    ohlcv_db: Path | str = V4_OHLCV_DB,
    offer_cache_db: Path | str | None = None,
    herat_cache_db: Path | str | None = None,
    intermarket_db: Path | str = V4_INTERMARKET_DB,
    xau_inst_db: Path | str = V4_XAU_INSTITUTIONAL_DB,
    data_dir: Path | str = V4_DATA_DIR,
    shared_events: tuple[np.ndarray, np.ndarray] | None = None,
    n_oof_folds: int = 6,
    horizons: tuple[int, ...] = HORIZONS_MINUTES,
    skip_offer_scan_if_missing: bool = False,
    enforce_promotion_gate: bool = True,
) -> dict[str, Any]:
    """Train complete leak-free V4.0.1 multi-desk bundle & save atomically under ``data_dir/models/``."""
    t0 = time.time()
    root = Path(data_dir)
    models_dir = root / "models"
    models_dir.mkdir(parents=True, exist_ok=True)
    with v4_brain_lock(root, blocking=False) as got_lock:
        if not got_lock:
            raise RuntimeError(f"Another V4 train/run process holds .v4_brain.lock under {root}")
        return _train_v4_bundle_locked(
            t0=t0,
            root=root,
            models_dir=models_dir,
            ohlcv_db=ohlcv_db,
            offer_cache_db=offer_cache_db,
            herat_cache_db=herat_cache_db,
            intermarket_db=intermarket_db,
            xau_inst_db=xau_inst_db,
            shared_events=shared_events,
            n_oof_folds=n_oof_folds,
            horizons=horizons,
            skip_offer_scan_if_missing=skip_offer_scan_if_missing,
            enforce_promotion_gate=enforce_promotion_gate,
        )


def _train_v4_bundle_locked(
    *,
    t0: float,
    root: Path,
    models_dir: Path,
    ohlcv_db: Path | str,
    offer_cache_db: Path | str | None,
    herat_cache_db: Path | str | None,
    intermarket_db: Path | str,
    xau_inst_db: Path | str,
    shared_events: tuple[np.ndarray, np.ndarray] | None,
    n_oof_folds: int,
    horizons: tuple[int, ...],
    skip_offer_scan_if_missing: bool,
    enforce_promotion_gate: bool,
) -> dict[str, Any]:

    desk_datasets = _load_desk_datasets(
        ohlcv_db=ohlcv_db,
        offer_cache_db=offer_cache_db,
        herat_cache_db=herat_cache_db,
        intermarket_db=intermarket_db,
        xau_inst_db=xau_inst_db,
        data_dir=root,
        shared_events=shared_events,
        skip_offer_scan_if_missing=skip_offer_scan_if_missing,
    )

    trained_ep = int(time.time())
    bundle: dict[str, Any] = {
        "engine_version": ENGINE_VERSION,
        "schema_version": SCHEMA_VERSION,
        "trained_epoch": trained_ep,
        "horizons": tuple(int(h) for h in horizons),
        "desks": {},
        "master": {},
    }
    meta_summary: dict[str, Any] = {
        "engine_version": ENGINE_VERSION,
        "schema_version": SCHEMA_VERSION,
        "trained_epoch": trained_ep,
        "trained_utc": datetime.now(timezone.utc).isoformat(),
        "horizons": list(horizons),
        "master_weights": {},
        "oos_metrics": {},
        "desk_oos_metrics": {dk: {} for dk in POD_SPECS},
        "desk_counts": {dk: int(len(ds["grid_epochs"])) for dk, ds in desk_datasets.items()},
    }

    for h in horizons:
        h_i = int(h)
        h_sec = h_i * 60
        pipe = _compute_strict_oof_pipeline_for_horizon(desk_datasets, h_i, n_oof_folds=n_oof_folds)

        for dk, specs in POD_SPECS.items():
            ds = desk_datasets[dk]
            ok = np.isfinite(ds["targets"][h_i])
            ep_ok = ds["grid_epochs"][ok]
            y_ok = ds["targets"][h_i][ok]
            sw_ok = ds["warmup_weight"][ok]
            pod_models: dict[str, V4TabularPodModel] = {}
            pod_dispatch: dict[str, str] = {}
            scorer_6d: DynamicPatternScorer6D | None = None

            for pnm, dispatch, kind, roll_days in specs:
                pod_dispatch[pnm] = dispatch
                if dispatch == "OFFER_6D":
                    ctx_ok = {k: v[ok] for k, v in ds["ctx_6d"].items()}
                    scorer_6d = DynamicPatternScorer6D(prior_k=40.0, top_pairs=10, min_pair_support=25)
                    # Nested purged OOF encoding; train ONLY on valid OOF rows (no fake-zero warm-start!)
                    tr_scores, valid_oof_m = scorer_6d.fit_transform_oof(
                        ds["pat_counts"][ok], y_ok, ctx_ok, ep_ok,
                        n_inner_folds=3, embargo_sec=14_400, return_mask=True,
                    )
                    if int(np.sum(valid_oof_m)) >= 40:
                        Xp_tr = np.hstack([tr_scores[valid_oof_m], np.log1p(ds["pat_counts"][ok][valid_oof_m])])
                        y_fit_p = y_ok[valid_oof_m]
                        sw_fit_p = sw_ok[valid_oof_m]
                    else:
                        Xp_tr = np.hstack([tr_scores, np.log1p(ds["pat_counts"][ok])])
                        y_fit_p = y_ok
                        sw_fit_p = sw_ok
                    pod_models[pnm] = V4TabularPodModel(kind=kind, demean_target=True).fit(
                        Xp_tr, y_fit_p, sample_weight=sw_fit_p
                    )
                else:
                    m_r = _tail_rolling_mask(ep_ok, roll_days)
                    X_src = ds["X_pod1"][ok] if dispatch == "POD1" else ds["X_pod2"][ok]
                    pod_models[pnm] = V4TabularPodModel(kind=kind, demean_target=True).fit(
                        X_src[m_r], y_ok[m_r], sample_weight=sw_ok[m_r]
                    )

            ep_c, y_c, P_c, Pb_c, pn_c = pipe["desk_pod_oof"][dk]
            hd = V4DeskHeadCombiner(method=LOCKED_HEAD_METHODS[dk][h_i]).fit(
                P_c, Pb_c, y_c, epochs=ep_c, horizon_sec=h_sec
            )
            entry: dict[str, Any] = {
                "pod_models": pod_models,
                "pod_dispatch": pod_dispatch,
                "pod_names": pn_c,
                "head": hd,
                "head_method": LOCKED_HEAD_METHODS[dk][h_i],
            }
            if scorer_6d is not None:
                entry["scorer_6d"] = scorer_6d
            bundle["desks"].setdefault(dk, {})[h_i] = entry

        # Fit final Master Brain strictly on OOF Desk Head predictions!
        m_method = LOCKED_MASTER_METHODS[h_i]
        master_hd = V4DeskHeadCombiner(method=m_method).fit(
            pipe["Pm"], pipe["Pbm"], pipe["master_y"],
            ctx=pipe["ctx_m"], epochs=pipe["master_ep"], horizon_sec=h_sec,
        )
        dnames = pipe["desk_names"]
        w_dict = {
            dnames[j]: round(float(master_hd.weights[j]), 4)
            for j in range(len(dnames))
        } if master_hd.weights is not None else {}
        if not all(math.isfinite(v) for v in w_dict.values()):
            raise RuntimeError(f"Non-finite Master weights for h={h_i}: {w_dict}")

        # Recompute cqr_scores_tail strictly relative to FINAL master_hd residual bounds
        # so live AdaptiveConformalBand matches final model's actual raw [q10, q90] width!
        oos_pr = pipe.get("oos_raw_pr")
        oos_y = pipe.get("oos_raw_y")
        if oos_pr is not None and oos_y is not None and len(oos_pr) > 0:
            fin_ql = np.minimum(oos_pr, oos_pr + float(master_hd._res_q10))
            fin_qh = np.maximum(oos_pr, oos_pr + float(master_hd._res_q90))
            fin_cqr = np.maximum(fin_ql - oos_y, oos_y - fin_qh)
            cqr_scores_final = [float(s) for s in fin_cqr[np.isfinite(fin_cqr)][-360:]]
        else:
            cqr_scores_final = list(pipe["cqr_scores_tail"][-360:])

        bundle["master"][h_i] = {
            "topology": "TOPOLOGY_B_DIRECT_4DESK",
            "combiner_method": m_method,
            "combiner": master_hd,
            "desk_names": dnames,
            "weights": w_dict,
            "ctx_dim": int(pipe["ctx_m"].shape[1]) if pipe["ctx_m"] is not None else 0,
            "conformal_half_width_bps": float(pipe["conformal_half_width_bps"]),
            "cqr_scores_tail": cqr_scores_final,
            "tier_cutoffs": pipe["tier_cutoffs"],
        }
        meta_summary["master_weights"][str(h_i)] = w_dict
        meta_summary["oos_metrics"][str(h_i)] = pipe["metrics"]
        for dk_m, dmet_m in (pipe.get("desk_oos_metrics") or {}).items():
            meta_summary["desk_oos_metrics"].setdefault(dk_m, {})[str(h_i)] = dmet_m

    # Pre-promotion gate: verify EVERY (desk, h) head reachability/monotonicity + ALL 52 components Lock 4
    def _check_balance_lock(lbl: str, met: dict[str, Any], out_fails: list[str]) -> None:
        if not isinstance(met, dict) or not met:
            out_fails.append(f"{lbl}: missing OOS metrics")
            return
        n_m = int(met.get("n") or 0)
        if n_m < 20:
            out_fails.append(f"{lbl}: insufficient OOS n={n_m} < 20")
            return
        fl_m = met.get("flat_share")
        up_m = met.get("pred_up_share")
        if fl_m is None or isinstance(fl_m, bool) or not (math.isfinite(float(fl_m)) and float(fl_m) <= 0.65):
            out_fails.append(f"{lbl}: flat_share={fl_m} invalid or > 0.65 (n={n_m})")
        if up_m is None or isinstance(up_m, bool) or not (math.isfinite(float(up_m)) and 0.15 <= float(up_m) <= 0.85):
            out_fails.append(f"{lbl}: pred_up_share={up_m} invalid or outside [0.15, 0.85] (n={n_m})")

    gate_failures: list[str] = []
    for h in horizons:
        h_i = int(h)
        h_flat = float(HORIZON_FLAT_BPS.get(h_i, 2.0))
        for dk, specs in POD_SPECS.items():
            entry = bundle["desks"][dk][h_i]
            hd = entry["head"]
            k_in = len(entry["pod_names"])
            gate_failures.extend(
                _check_head_reachability_and_monotonicity(
                    hd, k_in, label=f"{dk}.h{h_i}({entry['head_method']})", flat_bps=h_flat,
                )
            )
            if enforce_promotion_gate:
                dmet_h = (meta_summary["desk_oos_metrics"].get(dk) or {}).get(str(h_i)) or {}
                hd_met = dmet_h.get("head") or {}
                _check_balance_lock(f"{dk}_HEAD.h{h_i}({entry['head_method']})", hd_met, gate_failures)
                pods_met = dmet_h.get("pods") or {}
                for pnm, _disp, _kind, _rd in specs:
                    _check_balance_lock(f"{pnm}.h{h_i}", pods_met.get(pnm) or {}, gate_failures)
        m_entry = bundle["master"][h_i]
        gate_failures.extend(
            _check_head_reachability_and_monotonicity(
                m_entry["combiner"], len(m_entry["desk_names"]),
                label=f"MASTER.h{h_i}({m_entry['combiner_method']})",
                ctx_dim=int(m_entry.get("ctx_dim") or 0),
                flat_bps=h_flat,
            )
        )
        m_met = meta_summary["oos_metrics"][str(h_i)]
        n_oos = int(m_met.get("n") or 0)
        if enforce_promotion_gate:
            if n_oos < 200:
                gate_failures.append(f"MASTER.h{h_i}: OOS n={n_oos} < 200")
            ic_v = m_met.get("spearman_ic")
            if ic_v is None or isinstance(ic_v, bool) or not (math.isfinite(float(ic_v)) and float(ic_v) > 0.0):
                gate_failures.append(f"MASTER.h{h_i}: spearman_ic={ic_v} invalid or <= 0.0")
            _check_balance_lock(f"MASTER.h{h_i}", m_met, gate_failures)
            cov_v = m_met.get("band_coverage_80")
            if cov_v is None or isinstance(cov_v, bool) or not (math.isfinite(float(cov_v)) and 0.72 <= float(cov_v) <= 0.88):
                gate_failures.append(f"MASTER.h{h_i}: band_coverage_80={cov_v} invalid or outside [0.72, 0.88]")
    meta_summary["pre_promotion_gate"] = {"enforced": enforce_promotion_gate, "passed": len(gate_failures) == 0, "failures": gate_failures}
    if enforce_promotion_gate and gate_failures:
        raise RuntimeError(f"V4 pre-promotion gate FAILED (bundle NOT saved): {gate_failures}")

    bundle_path = models_dir / "v4_bundle_latest.pkl"
    bak_path = models_dir / "v4_bundle_latest.pkl.bak"
    meta_path = models_dir / "v4_bundle_meta.json"
    meta_summary["bundle_path"] = str(bundle_path)
    meta_summary["elapsed_sec"] = round(time.time() - t0, 2)
    meta_json_text = json.dumps(meta_summary, ensure_ascii=False, indent=2, allow_nan=False)
    weights_json_text = json.dumps(meta_summary["master_weights"], ensure_ascii=False, allow_nan=False)

    tmp_pkl = models_dir / f".v4_bundle_latest.{os.getpid()}.tmp"
    tmp_bak = models_dir / f".v4_bundle_latest.{os.getpid()}.bak.tmp"
    tmp_m = models_dir / f".v4_bundle_meta.{os.getpid()}.tmp"
    pkl_replaced = False
    try:
        with tmp_pkl.open("wb") as fh:
            pickle.dump(bundle, fh, protocol=pickle.HIGHEST_PROTOCOL)
            fh.flush()
            os.fsync(fh.fileno())
        with tmp_m.open("w", encoding="utf-8") as fh:
            fh.write(meta_json_text)
            fh.flush()
            os.fsync(fh.fileno())
        if bundle_path.exists():
            shutil.copy2(bundle_path, tmp_bak)
            with tmp_bak.open("rb") as fh:
                os.fsync(fh.fileno())
            tmp_bak.replace(bak_path)
        tmp_pkl.replace(bundle_path)
        pkl_replaced = True
        tmp_m.replace(meta_path)
    except Exception:
        if pkl_replaced and bak_path.exists():
            try:
                shutil.copy2(bak_path, bundle_path)
            except OSError:
                pass
        for tp in (tmp_pkl, tmp_bak, tmp_m):
            try:
                if tp.exists():
                    tp.unlink()
            except OSError:
                pass
        raise

    # Register in Master DB model_registry_log (supersede prior active bundles!)
    mdb = root / "master_v4_brain.sqlite3"
    init_master_db(mdb)
    with open_db(mdb) as con:
        con.execute(
            "UPDATE model_registry_log SET status = 'SUPERSEDED' WHERE desk_key = 'MASTER' AND status = 'ACTIVE_V4_BUNDLE'"
        )
        con.execute(
            """
            INSERT OR REPLACE INTO model_registry_log (
                registered_epoch, desk_key, model_id, engine_version, artifact_path, metrics_json, status
            ) VALUES (?, 'MASTER', ?, ?, ?, ?, 'ACTIVE_V4_BUNDLE')
            """,
            (
                int(bundle["trained_epoch"]),
                f"v4_bundle_{int(bundle['trained_epoch'])}",
                ENGINE_VERSION,
                str(bundle_path),
                weights_json_text,
            ),
        )
        log_master_audit(
            con, level="INFO", event_code="V4_BUNDLE_TRAINED",
            message=f"trained V{ENGINE_VERSION} bundle in {meta_summary['elapsed_sec']}s",
        )

    return meta_summary
