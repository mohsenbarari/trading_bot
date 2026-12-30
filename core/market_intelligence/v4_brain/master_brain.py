"""V4.1 Master Brain: Inter-Desk Topologies, Simplified Convex/Structural Combiners & Conviction Ladder.

Topologies:
- ``TOPOLOGY_A_PARITY_3DESK``: strictly Desks 1+2+3 (HERAT + XAU + BUBBLE) + structural parity sum.
- ``TOPOLOGY_B_DIRECT_4DESK``: all 4 Desks (HERAT + XAU + BUBBLE + ABSHODEH_PRICE) + parity mode & vol.
- ``TOPOLOGY_C_REGIME_GATED``: all 4 Desks + regime gating (`NORMAL`, `FRI_AM_EST_HERAT`,
  `WKND_XAU_CLOSED`, `L4_SHOCK`) + cross-desk conflict & sign-agreement interactions.

Combiners:
- ``STRUCTURAL_IDENTITY`` (deterministic baseline on Topology A)
- ``STRUCTURAL_BLEND`` (additive gold-parity blend + shared calibrated binary logit)
- ``NONNEG_CONVEX`` (SLSQP non-negative weights over desk predictions)
"""

from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Any, Final, Mapping

import numpy as np

from .bubble_parity import MODE_FRI_AM_EST_HERAT, MODE_NORMAL, MODE_WKND_XAU_CLOSED
from .clock_calendar import herat_market_state, tehran_clock_fields, xau_market_state
from .contracts import ENGINE_VERSION, HORIZON_FLAT_BPS, SCHEMA_VERSION
from .db_store import init_master_db, insert_master_signal, log_master_audit, open_db
from .desk_heads import AdaptiveConformalBand, V4DeskHeadCombiner
from .modeling import coherent_direction, evaluate_predictions

TOPOLOGIES: Final[tuple[str, ...]] = (
    "TOPOLOGY_A_PARITY_3DESK",
    "TOPOLOGY_B_DIRECT_4DESK",
    "TOPOLOGY_C_REGIME_GATED",
)

MASTER_COMBINERS: Final[tuple[str, ...]] = (
    "STRUCTURAL_IDENTITY",
    "STRUCTURAL_BLEND",
    "NONNEG_CONVEX",
)


def _causal_align_desk(
    master_ep: np.ndarray,
    desk_ep: np.ndarray,
    desk_pred: np.ndarray,
    desk_prob: np.ndarray,
    *,
    max_age_sec: int = 1_800,
) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
    """Return ``(pred, prob, age_sec, is_fresh)`` using last known desk row ``<= master_ep``."""
    n = len(master_ep)
    pr = np.zeros(n, dtype=np.float64)
    pb = np.full(n, 0.5, dtype=np.float64)
    age = np.full(n, 999_999.0, dtype=np.float64)
    fresh = np.zeros(n, dtype=np.float64)
    if len(desk_ep) == 0 or n == 0:
        return pr, pb, age, fresh
    pos = np.searchsorted(desk_ep, master_ep, side="right") - 1
    ok = pos >= 0
    ii = np.flatnonzero(ok)
    if len(ii) == 0:
        return pr, pb, age, fresh
    p = pos[ii]
    a = (master_ep[ii] - desk_ep[p]).astype(np.float64)
    f = a <= float(max_age_sec)
    age[ii] = a
    fresh[ii[f]] = 1.0
    pr[ii[f]] = np.where(np.isfinite(desk_pred[p[f]]), desk_pred[p[f]], 0.0)
    pb[ii[f]] = np.clip(np.where(np.isfinite(desk_prob[p[f]]), desk_prob[p[f]], 0.5), 0.01, 0.99)
    return pr, pb, age, fresh


def align_desks_to_master_grid(
    master_epochs: np.ndarray,
    y_master_bps: np.ndarray,
    *,
    herat: Mapping[str, np.ndarray],
    xau: Mapping[str, np.ndarray],
    bubble: Mapping[str, np.ndarray],
    abprice: Mapping[str, np.ndarray],
    vol_60m_bps: np.ndarray | None = None,
    shock_epochs: np.ndarray | None = None,
) -> dict[str, np.ndarray]:
    """Build strictly causal aligned cross-desk matrices on the Master 15m grid."""
    ep = np.asarray(master_epochs, dtype=np.int64)
    n = len(ep)

    hr_pr, hr_pb, hr_age, hr_ok = _causal_align_desk(ep, herat["epochs"], herat["pred"], herat["prob_up"], max_age_sec=1_800)
    x_pr, x_pb, x_age, x_ok = _causal_align_desk(ep, xau["epochs"], xau["pred"], xau["prob_up"], max_age_sec=1_800)
    bb_pr, bb_pb, bb_age, bb_ok = _causal_align_desk(ep, bubble["epochs"], bubble["pred"], bubble["prob_up"], max_age_sec=1_800)
    ap_pr, ap_pb, ap_age, ap_ok = _causal_align_desk(ep, abprice["epochs"], abprice["pred"], abprice["prob_up"], max_age_sec=1_800)

    # Mask XAU when closed by calendar AND mask Herat when closed (e.g. Fri AM)
    xau_open = np.array([1.0 if xau_market_state(int(t)).is_open else 0.0 for t in ep], dtype=np.float64)
    x_active = x_ok * xau_open
    x_pr_eff = x_pr * x_active
    x_pb_eff = np.where(x_active > 0.5, x_pb, 0.5)

    hr_open = np.array([1.0 if herat_market_state(int(t)).is_open else 0.0 for t in ep], dtype=np.float64)
    hr_active = hr_ok * hr_open
    hr_pr_eff = hr_pr * hr_active
    hr_pb_eff = np.where(hr_active > 0.5, hr_pb, 0.5)

    # Parity regime tags
    is_fri_am = np.array(
        [1.0 if (tehran_clock_fields(int(t))["jalali_weekday"] == 6 and int(tehran_clock_fields(int(t))["tehran_hour"]) < 13) else 0.0 for t in ep],
        dtype=np.float64,
    )
    is_wknd_xau = 1.0 - xau_open

    # Desk 5 shock mask (HIGH news within past 60m)
    shock = np.zeros(n, dtype=np.float64)
    if shock_epochs is not None and len(shock_epochs) > 0:
        s_pos = np.searchsorted(shock_epochs, ep, side="right") - 1
        s_ok = s_pos >= 0
        ii = np.flatnonzero(s_ok)
        shock[ii] = ((ep[ii] - shock_epochs[s_pos[ii]]) <= 3_600).astype(np.float64)

    structural = hr_pr_eff + x_pr_eff + bb_pr
    conflict_bps = np.abs(structural - ap_pr)
    # Signed agreement between desks (fraction matching majority sign)
    signs = np.sign(np.column_stack([hr_pr_eff, x_pr_eff, bb_pr, ap_pr]))
    active_cnt = np.maximum(1.0, hr_active + x_active + bb_ok + ap_ok)
    agreement = np.abs(np.sum(signs, axis=1)) / active_cnt
    # Structural vs Independent Abshodeh Price directional agreement (1 if same sign, 0 otherwise)
    struct_ap_agree = ((structural * ap_pr) > 0.0).astype(np.float64)

    vol = np.asarray(vol_60m_bps, dtype=np.float64) if vol_60m_bps is not None else np.full(n, 15.0)
    vol = np.where(np.isfinite(vol) & (vol > 0), vol, 15.0)

    return {
        "epochs": ep,
        "y": np.asarray(y_master_bps, dtype=np.float64),
        "herat_pred": hr_pr_eff, "herat_prob": hr_pb_eff, "herat_age": hr_age, "herat_fresh": hr_active,
        "xau_pred": x_pr_eff, "xau_prob": x_pb_eff, "xau_age": x_age, "xau_fresh": x_active,
        "bubble_pred": bb_pr, "bubble_prob": bb_pb, "bubble_age": bb_age, "bubble_fresh": bb_ok,
        "abprice_pred": ap_pr, "abprice_prob": ap_pb, "abprice_age": ap_age, "abprice_fresh": ap_ok,
        "structural_pred": structural,
        "conflict_bps": conflict_bps,
        "agreement": agreement,
        "struct_ap_agree": struct_ap_agree,
        "is_fri_am": is_fri_am,
        "is_wknd_xau": is_wknd_xau,
        "shock_active": shock,
        "vol_60m_bps": vol,
    }


def build_topology_matrices(
    aligned: Mapping[str, np.ndarray],
    topology: str,
) -> tuple[np.ndarray, np.ndarray, np.ndarray | None, list[str]]:
    """Return ``(P_desks, Prob_desks, ctx_or_None, desk_names)`` for Topologies A, B, or C."""
    topo = str(topology).strip().upper()
    if topo == "TOPOLOGY_A_PARITY_3DESK":
        P = np.column_stack([aligned["herat_pred"], aligned["xau_pred"], aligned["bubble_pred"]])
        Pb = np.column_stack([aligned["herat_prob"], aligned["xau_prob"], aligned["bubble_prob"]])
        return P, Pb, None, ["HERAT", "XAU", "ABSHODEH"]

    if topo == "TOPOLOGY_B_DIRECT_4DESK":
        P = np.column_stack([
            aligned["herat_pred"], aligned["xau_pred"], aligned["bubble_pred"], aligned["abprice_pred"]
        ])
        Pb = np.column_stack([
            aligned["herat_prob"], aligned["xau_prob"], aligned["bubble_prob"], aligned["abprice_prob"]
        ])
        ctx = np.column_stack([
            aligned["vol_60m_bps"], aligned["is_wknd_xau"], aligned["is_fri_am"], aligned["shock_active"]
        ])
        return P, Pb, ctx, ["HERAT", "XAU", "ABSHODEH", "ABSHODEH_PRICE"]

    if topo == "TOPOLOGY_C_REGIME_GATED":
        P = np.column_stack([
            aligned["herat_pred"], aligned["xau_pred"], aligned["bubble_pred"], aligned["abprice_pred"]
        ])
        Pb = np.column_stack([
            aligned["herat_prob"], aligned["xau_prob"], aligned["bubble_prob"], aligned["abprice_prob"]
        ])
        ctx = np.column_stack([
            aligned["vol_60m_bps"],
            aligned["conflict_bps"],
            aligned["agreement"],
            aligned["struct_ap_agree"],
            aligned["is_wknd_xau"],
            aligned["is_fri_am"],
            aligned["shock_active"],
            aligned["structural_pred"] * aligned["struct_ap_agree"],
        ])
        return P, Pb, ctx, ["HERAT", "XAU", "ABSHODEH", "ABSHODEH_PRICE"]

    raise ValueError(f"Unsupported topology: {topology!r}")


def evaluate_conviction_ladder(
    y_true: np.ndarray,
    y_pred: np.ndarray,
    prob_up: np.ndarray,
    q10: np.ndarray,
    q90: np.ndarray,
    *,
    agreement: np.ndarray | None = None,
    flat_bps: float = 3.0,
) -> dict[str, Any]:
    """Evaluate balanced two-sided accuracy at 4 transparent coverage tiers."""
    yt = np.asarray(y_true, dtype=np.float64)
    yp = np.asarray(y_pred, dtype=np.float64)
    pb = np.asarray(prob_up, dtype=np.float64)
    ql = np.asarray(q10, dtype=np.float64)
    qh = np.asarray(q90, dtype=np.float64)
    conf = np.abs(pb - 0.50)
    if agreement is not None:
        # Mild boost when desks agree (strictly monotone, never flips sign)
        conf_rank = conf * (0.75 + 0.50 * np.clip(np.asarray(agreement, dtype=np.float64), 0.0, 1.0))
    else:
        conf_rank = conf

    out: dict[str, Any] = {}
    cutoffs: dict[str, float] = {}
    for label, pct in (("ALL_100", 0.0), ("TIER_B_TOP50", 50.0), ("TIER_A_TOP25", 75.0), ("TIER_S_TOP15", 85.0)):
        if pct <= 0.0:
            m = np.ones(len(yt), dtype=bool)
        else:
            fin_cr = conf_rank[np.isfinite(conf_rank)]
            thr = float(np.percentile(fin_cr, pct)) if len(fin_cr) else 0.0
            cutoffs[label] = round(thr, 4)
            m = conf_rank >= thr
        res = evaluate_predictions(yt[m], yp[m], q10=ql[m], q90=qh[m], prob_up=pb[m], flat_bps=flat_bps)
        res["coverage_pct"] = round(float(np.mean(m) * 100.0), 1)
        out[label] = res
    out["_cutoffs"] = cutoffs
    return out


def run_master_topology_combiner(
    aligned: Mapping[str, np.ndarray],
    *,
    topology: str,
    combiner: str,
    horizon_min: int,
    folds: list[Any],
) -> dict[str, Any]:
    """Run one ``(topology, combiner)`` across strict purged walk-forward folds."""
    P, Pb, ctx, desk_names = build_topology_matrices(aligned, topology)
    ep = aligned["epochs"]
    y = aligned["y"]
    h_sec = int(horizon_min) * 60

    if not folds:
        empty_eval = evaluate_predictions(np.empty(0), np.empty(0), flat_bps=HORIZON_FLAT_BPS.get(int(horizon_min), 2.0))
        return {
            "topology": topology,
            "combiner": combiner,
            "horizon_min": horizon_min,
            "weights_last_fold": {},
            "overall": empty_eval,
            "no_shock": empty_eval,
            "conviction_ladder": {"_cutoffs": {}},
            "pos_ic_folds": 0,
            "n_folds": 0,
            "slices": [],
            "oos_arrays": {
                "indices": np.empty(0, dtype=np.int64),
                "epochs": np.empty(0, dtype=np.int64),
                "y": np.empty(0, dtype=np.float64),
                "pred": np.empty(0, dtype=np.float64),
                "q10": np.empty(0, dtype=np.float64),
                "q90": np.empty(0, dtype=np.float64),
                "prob_up": np.empty(0, dtype=np.float64),
            },
        }
    if combiner == "STRUCTURAL_IDENTITY":
        # Pure deterministic sum on Topology A
        pr_all = aligned["structural_pred"]
        pb_all = np.mean(np.column_stack([aligned["herat_prob"], aligned["xau_prob"], aligned["bubble_prob"]]), axis=1)
        ql_all = pr_all - 30.0
        qh_all = pr_all + 30.0
        # Evaluate on exact union of test fold indices for apples-to-apples comparison
        te_idx = np.concatenate([f.test_idx for f in folds])
        pr_te, pb_te = pr_all[te_idx], pb_all[te_idx]
        cal = AdaptiveConformalBand(alpha=0.20)
        ql_te, qh_te = cal.calibrate_sequence(ep[te_idx], pr_te, ql_all[te_idx], qh_all[te_idx], y[te_idx], horizon_sec=h_sec)
        y_te = y[te_idx]
        ep_te = ep[te_idx]
        ag_te = aligned["agreement"][te_idx]
        sh_te = aligned["shock_active"][te_idx]
        last_w = {nm: 1.0 for nm in ["HERAT", "XAU", "ABSHODEH"]}
        fold_ranges = [(f.fold_id, f.test_idx) for f in folds]
    else:
        method_map = {
            "NONNEG_CONVEX": "CONVEX_NONNEG",
            "STRUCTURAL_BLEND": "STRUCTURAL_BLEND",
        }
        if combiner not in method_map:
            raise ValueError(f"Unsupported master combiner: {combiner!r}")
        m_name = method_map[combiner]
        te_list, y_list, ep_list, pr_list, ql_list, qh_list, pb_list, ag_list, sh_list = [], [], [], [], [], [], [], [], []
        slice_pos = []
        cursor = 0
        last_w = {}
        for f in folds:
            head = V4DeskHeadCombiner(method=m_name).fit(
                P[f.train_idx], Pb[f.train_idx], y[f.train_idx],
                ctx=ctx[f.train_idx] if ctx is not None else None,
            )
            pr, ql, qh, pb = head.predict(
                P[f.test_idx], Pb[f.test_idx],
                ctx=ctx[f.test_idx] if ctx is not None else None,
            )
            n_f = len(f.test_idx)
            slice_pos.append((f.fold_id, cursor, cursor + n_f))
            cursor += n_f
            te_list.append(f.test_idx); y_list.append(y[f.test_idx]); ep_list.append(ep[f.test_idx])
            pr_list.append(pr); ql_list.append(ql); qh_list.append(qh); pb_list.append(pb)
            ag_list.append(aligned["agreement"][f.test_idx]); sh_list.append(aligned["shock_active"][f.test_idx])
            if head.weights is not None:
                last_w = {desk_names[j]: round(float(head.weights[j]), 4) for j in range(len(desk_names))}

        te_idx = np.concatenate(te_list)
        y_te = np.concatenate(y_list)
        ep_te = np.concatenate(ep_list)
        pr_te = np.concatenate(pr_list)
        ql_raw = np.concatenate(ql_list)
        qh_raw = np.concatenate(qh_list)
        pb_te = np.concatenate(pb_list)
        ag_te = np.concatenate(ag_list)
        sh_te = np.concatenate(sh_list)
        cal = AdaptiveConformalBand(alpha=0.20)
        ql_te, qh_te = cal.calibrate_sequence(ep_te, pr_te, ql_raw, qh_raw, y_te, horizon_sec=h_sec)
        fold_ranges = None

    h_flat = HORIZON_FLAT_BPS.get(int(horizon_min), 2.0)
    overall = evaluate_predictions(y_te, pr_te, q10=ql_te, q90=qh_te, prob_up=pb_te, flat_bps=h_flat)
    no_shock = evaluate_predictions(y_te[sh_te < 0.5], pr_te[sh_te < 0.5], q10=ql_te[sh_te < 0.5], q90=qh_te[sh_te < 0.5], prob_up=pb_te[sh_te < 0.5], flat_bps=h_flat) if np.any(sh_te < 0.5) else overall
    ladder = evaluate_conviction_ladder(y_te, pr_te, pb_te, ql_te, qh_te, agreement=ag_te, flat_bps=h_flat)

    # Per-slice breakdown (always using horizon-scaled flat_bps!)
    slices = []
    pos_ic = 0
    if combiner == "STRUCTURAL_IDENTITY":
        c_cur = 0
        for fid, fidx in fold_ranges:
            n_f = len(fidx)
            sm = evaluate_predictions(y_te[c_cur:c_cur+n_f], pr_te[c_cur:c_cur+n_f], prob_up=pb_te[c_cur:c_cur+n_f], flat_bps=h_flat)
            if (sm["spearman_ic"] or 0.0) > 0:
                pos_ic += 1
            slices.append({"fold": fid, "n": sm["n"], "bacc": sm["balanced_acc"], "clf_bacc": sm["clf_bacc"], "ic": sm["spearman_ic"], "up_share": sm["pred_up_share"]})
            c_cur += n_f
    else:
        for fid, s0, s1 in slice_pos:
            sm = evaluate_predictions(y_te[s0:s1], pr_te[s0:s1], prob_up=pb_te[s0:s1], flat_bps=h_flat)
            if (sm["spearman_ic"] or 0.0) > 0:
                pos_ic += 1
            slices.append({"fold": fid, "n": sm["n"], "bacc": sm["balanced_acc"], "clf_bacc": sm["clf_bacc"], "ic": sm["spearman_ic"], "up_share": sm["pred_up_share"]})

    return {
        "topology": topology,
        "combiner": combiner,
        "horizon_min": horizon_min,
        "weights_last_fold": last_w,
        "overall": overall,
        "no_shock": no_shock,
        "conviction_ladder": ladder,
        "pos_ic_folds": pos_ic,
        "n_folds": len(folds),
        "slices": slices,
        "oos_arrays": {
            "indices": te_idx,
            "epochs": ep_te,
            "y": y_te,
            "pred": pr_te,
            "q10": ql_te,
            "q90": qh_te,
            "prob_up": pb_te,
        },
    }


def write_master_sample_to_db(
    db_path: Path | str,
    *,
    horizon_min: int,
    model_id: str,
    epochs: np.ndarray,
    origin_prices: np.ndarray,
    pred_bps: np.ndarray,
    q10_bps: np.ndarray,
    q90_bps: np.ndarray,
    prob_up: np.ndarray,
    aligned: Mapping[str, np.ndarray],
    orig_indices: np.ndarray,
    weights: Mapping[str, float] | None = None,
) -> int:
    """Persist standardized rows across all 5 tables of ``master_v4_brain.sqlite3``."""
    if len(epochs) == 0:
        return 0
    init_master_db(db_path)
    h_flat = HORIZON_FLAT_BPS.get(int(horizon_min), 2.0)
    with open_db(db_path) as con:
        for k in range(len(epochs)):
            ep = int(epochs[k])
            ai = int(orig_indices[k])
            clk = tehran_clock_fields(ep)
            op = float(origin_prices[k])
            pr = float(pred_bps[k])
            ql = min(pr, float(q10_bps[k]))
            qh = max(pr, float(q90_bps[k]))
            pb = float(np.clip(prob_up[k], 0.0, 1.0))
            mode = (
                MODE_WKND_XAU_CLOSED if aligned["is_wknd_xau"][ai] > 0.5
                else MODE_FRI_AM_EST_HERAT if aligned["is_fri_am"][ai] > 0.5
                else MODE_NORMAL
            )
            con.execute(
                """
                INSERT OR REPLACE INTO master_market_state (
                    origin_epoch, engine_version, schema_version, tehran_hour, jalali_weekday, jalali_date,
                    abshodeh_spot, herat_spot, xau_spot, bubble_bps, parity_mode, parity_valid, shock_mask_active, meta_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, NULL, NULL, NULL, ?, 0, ?, '{}')
                """,
                (ep, ENGINE_VERSION, SCHEMA_VERSION, int(clk["tehran_hour"]), int(clk["jalali_weekday"]), str(clk["jalali_date"]), op, mode, int(aligned["shock_active"][ai] > 0.5)),
            )
            for dk, pk, pbk, ak, fk in (
                ("HERAT", "herat_pred", "herat_prob", "herat_age", "herat_fresh"),
                ("XAU", "xau_pred", "xau_prob", "xau_age", "xau_fresh"),
                ("ABSHODEH", "bubble_pred", "bubble_prob", "bubble_age", "bubble_fresh"),
                ("ABSHODEH_PRICE", "abprice_pred", "abprice_prob", "abprice_age", "abprice_fresh"),
            ):
                dp = float(aligned[pk][ai])
                dpb = float(aligned[pbk][ai])
                con.execute(
                    """
                    INSERT OR REPLACE INTO master_desk_inputs (
                        origin_epoch, horizon_min, desk_key, engine_version, model_id,
                        tehran_hour, jalali_weekday, desk_pred_return_bps, desk_pred_direction,
                        desk_pred_prob, desk_age_sec, is_fresh, weight_used
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        ep, int(horizon_min), dk, ENGINE_VERSION, "v4_desk_head_1",
                        int(clk["tehran_hour"]), int(clk["jalali_weekday"]),
                        dp, coherent_direction(dp, dpb, flat_bps=h_flat), dpb,
                        float(aligned[ak][ai]), int(aligned[fk][ai] > 0.5),
                        float((weights or {}).get(dk, 0.0)),
                    ),
                )
            insert_master_signal(
                con,
                origin_epoch=ep,
                horizon_min=int(horizon_min),
                model_id=model_id,
                origin_price=op,
                pred_price=op * math.exp(pr / 10_000.0),
                pred_return_bps=pr,
                pred_direction=coherent_direction(pr, pb, flat_bps=h_flat),
                pred_prob=pb,
                q10_bps=min(pr, ql),
                q90_bps=max(pr, qh),
                payload=weights or {},
            )
        con.execute(
            """
            INSERT OR REPLACE INTO model_registry_log (
                registered_epoch, desk_key, model_id, engine_version, status, metrics_json
            ) VALUES (?, 'MASTER', ?, ?, 'PHASE3_WINNER', ?)
            """,
            (int(epochs[-1]), model_id, ENGINE_VERSION, json.dumps(weights or {}, ensure_ascii=False)),
        )
        log_master_audit(
            con, level="INFO", event_code="PHASE3_MASTER_WRITE",
            message=f"wrote {len(epochs)} rows ({model_id}) h={horizon_min}m",
        )
    return len(epochs)
