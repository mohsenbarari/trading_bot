"""V4.1 Desk Head combiners & Adaptive Conformal interval calibration.

Simplified, single-source-of-truth design:
- ``generate_causal_oof_pod_matrix`` produces out-of-fold pod predictions using
  ``purged_walk_forward_splits(..., embargo_sec=14_400)`` so NO Desk Head or Master
  Brain ever fits on in-sample pod outputs.
- ONLY 2 convex, monotone, transparent combiners (eliminates 4 redundant/buggy modes):
  1. ``CONVEX_NONNEG`` — SLSQP non-negative weights (w >= 0, sum w = 1) with in-fold
     Spearman IC gate (zeroes out non-predictive/negative-IC pods when a positive pod exists)
     + shared calibrated binary logit probability stacker (excludes exact zero-return bars!).
  2. ``STRUCTURAL_BLEND`` — Additive gold parity blend (Pillar 1 = w_hr*HERAT + w_x*XAU +
     w_bb*BUBBLE vs Pillar 2 = ABSHODEH_PRICE) + same shared calibrated binary logit stacker.
- ``AdaptiveConformalBand`` — strictly causal rolling CQR residual quantile targeting 80% coverage.
"""

from __future__ import annotations

import math
from pathlib import Path
from typing import Any, Final, Mapping, Sequence

import numpy as np
from scipy.optimize import minimize

from .contracts import HORIZON_FLAT_BPS, is_finite_number
from .db_store import (
    init_desk_db,
    insert_desk_head_signal,
    log_desk_audit,
    open_db,
)
from .modeling import (
    V4TabularPodModel,
    coherent_direction,
    purged_walk_forward_splits,
)
from .offer_engine import DynamicPatternScorer6D

DESK_HEAD_METHODS: Final[tuple[str, ...]] = (
    "CONVEX_NONNEG",
    "STRUCTURAL_BLEND",
)


def _huber_loss(residual: np.ndarray, delta: float = 15.0) -> np.ndarray:
    a = np.abs(residual)
    return np.where(a <= delta, 0.5 * a * a, delta * (a - 0.5 * delta))


def _sigmoid(x: np.ndarray) -> np.ndarray:
    z = np.clip(x, -20.0, 20.0)
    return 1.0 / (1.0 + np.exp(-z))


def _spearman_rank_corr(a: np.ndarray, b: np.ndarray) -> float:
    from scipy.stats import spearmanr

    if len(a) < 10 or float(np.std(a)) < 1e-12 or float(np.std(b)) < 1e-12:
        return 0.0
    c_raw = spearmanr(a, b).statistic
    if c_raw is None:
        return 0.0
    c = float(c_raw)
    return c if math.isfinite(c) else 0.0


def _fit_calibrated_binary_logit(
    Pbf: np.ndarray,
    yf: np.ndarray,
    k: int,
    *,
    active_mask: np.ndarray | None = None,
) -> tuple[np.ndarray, float]:
    """Single shared calibrated log-odds stacker excluding exact zero-return bars.

    Enforces a strict two-class guard (``n_pos >= 2 and n_neg >= 2``) and locks
    gated-out pods (``active_mask[j] == False``) to weight ``0.0``.
    """
    if active_mask is None:
        mask = np.ones(k, dtype=bool)
    else:
        mask = np.asarray(active_mask, dtype=bool).copy()
        if not np.any(mask):
            mask = np.ones(k, dtype=bool)
    n_act = int(np.sum(mask))
    u_vec = np.where(mask, 1.0 / n_act, 0.0).astype(np.float64)

    nz = np.abs(yf) > 1e-9
    if int(np.sum(nz)) < 10:
        return u_vec, 0.0
    yb = (yf[nz] > 0.0).astype(np.float64)
    n_pos = int(np.sum(yb == 1.0))
    n_neg = int(np.sum(yb == 0.0))
    if n_pos < 2 or n_neg < 2:
        return u_vec, 0.0

    n_nz = float(len(yb))
    sw_b = np.where(yb == 1.0, n_nz / (2.0 * n_pos), n_nz / (2.0 * n_neg))
    z_pods = np.log(np.clip(Pbf[nz], 0.02, 0.98) / np.clip(1.0 - Pbf[nz], 0.02, 0.98))

    def nll(theta: np.ndarray) -> float:
        w = theta[:k]
        b = theta[k]
        p = _sigmoid(z_pods @ w + b)
        loss = -float(np.mean(sw_b * (yb * np.log(np.clip(p, 1e-6, 1.0)) + (1.0 - yb) * np.log(np.clip(1.0 - p, 1e-6, 1.0)))))
        reg = 0.01 * float(np.sum((w - u_vec) ** 2)) + 0.05 * float(b * b)
        return loss + reg

    # Floor active pod weights at 0.20 / n_act (so sum(w) >= 0.20 even on weak/negative-IC desks)
    # and clamp intercept within [-0.80 * sum(w), +0.80 * sum(w)] so diagonal prob_up spans 0.50!
    w_lo = 0.20 / float(n_act)
    bounds = [((w_lo, 4.0) if bool(mask[j]) else (0.0, 0.0)) for j in range(k)] + [(-0.35, 0.35)]
    opt = minimize(
        nll,
        x0=np.append(u_vec.copy(), 0.0),
        method="L-BFGS-B",
        bounds=bounds,
    )
    if opt.success and np.all(np.isfinite(opt.x)):
        w_out = np.asarray(opt.x[:k], dtype=np.float64)
        w_sum = float(np.sum(w_out))
        b_out = max(-0.80 * w_sum, min(0.80 * w_sum, float(opt.x[k])))
        return w_out, b_out
    return u_vec, 0.0


def fit_nonneg_convex_weights(
    P: np.ndarray,
    y: np.ndarray,
    *,
    l2_to_uniform: float = 0.01,
    huber_delta: float = 1.5,
    ic_gate: float = 0.02,
    return_active_mask: bool = False,
) -> Any:
    """Solve ``min_{w>=0, sum w = 1} Huber((y - P w)/scale) + lam * ||w - u||^2`` with in-fold IC gate."""
    arr = np.asarray(P, dtype=np.float64)
    yv = np.asarray(y, dtype=np.float64)
    if arr.ndim == 1:
        arr = arr.reshape(-1, 1)
    k = arr.shape[1]
    full_mask = np.ones(k, dtype=bool)
    if k == 1:
        w1 = np.ones(1, dtype=np.float64)
        return (w1, full_mask) if return_active_mask else w1
    ok = np.isfinite(yv) & np.all(np.isfinite(arr), axis=1)
    if int(np.sum(ok)) < 15:
        wu = np.full(k, 1.0 / k, dtype=np.float64)
        return (wu, full_mask) if return_active_mask else wu
    Pf = arr[ok]
    yf = yv[ok]

    # In-fold Spearman IC gate: never hand 40-57% weight to a negative/zero-IC pod
    # when a sibling pod carries positive rank IC > ic_gate!
    ics = np.array([_spearman_rank_corr(Pf[:, j], yf) for j in range(k)], dtype=np.float64)
    active = ics > float(ic_gate)
    if not np.any(active):
        # All pods near/below gate: keep strictly the single least-bad pod if negative spread exists, else all
        if float(np.max(ics) - np.min(ics)) > 0.02:
            active = np.zeros(k, dtype=bool)
            active[int(np.argmax(ics))] = True
        else:
            active = full_mask.copy()

    n_act = int(np.sum(active))
    u = np.where(active, 1.0 / n_act, 0.0).astype(np.float64)
    if n_act == 1:
        return (u, active) if return_active_mask else u

    yc = yf - float(np.median(yf))
    Pc = Pf - np.median(Pf, axis=0, keepdims=True)
    scale = max(1.0, float(np.mean(np.abs(yc))))

    def obj(w: np.ndarray) -> float:
        res_n = (yc - Pc @ w) / scale
        loss = float(np.mean(_huber_loss(res_n, delta=huber_delta)))
        reg = float(l2_to_uniform) * float(np.sum((w - u) ** 2))
        return loss + reg

    bounds = [((0.0, 1.0) if bool(active[j]) else (0.0, 0.0)) for j in range(k)]
    res = minimize(
        obj,
        x0=u.copy(),
        method="SLSQP",
        bounds=bounds,
        constraints=[{"type": "eq", "fun": lambda w: float(np.sum(w) - 1.0)}],
        options={"ftol": 1e-8, "maxiter": 200},
    )
    w = np.clip(np.asarray(res.x if res.success else u, dtype=np.float64), 0.0, 1.0)
    w = np.where(active, w, 0.0)
    s = float(np.sum(w))
    w_out = (w / s) if s > 1e-12 else u
    return (w_out, active) if return_active_mask else w_out


class AdaptiveConformalBand:
    """Strictly causal rolling CQR/residual conformal calibrator targeting ``1 - alpha`` coverage."""

    def __init__(self, *, alpha: float = 0.20, window: int = 360, min_settled: int = 25) -> None:
        if not (math.isfinite(float(alpha)) and 0.0 < float(alpha) < 1.0):
            raise ValueError(f"alpha must be finite in (0, 1), got {alpha!r}")
        self.alpha = float(alpha)
        self.window = max(20, int(window))
        self.min_settled = max(10, int(min_settled))
        if self.window < self.min_settled:
            raise ValueError(f"window ({self.window}) must be >= min_settled ({self.min_settled})")

    def calibrate_sequence(
        self,
        epochs: np.ndarray,
        pred: np.ndarray,
        q10: np.ndarray,
        q90: np.ndarray,
        y_true: np.ndarray,
        *,
        horizon_sec: int,
        target_lag_sec: int = 600,
    ) -> tuple[np.ndarray, np.ndarray]:
        ep = np.asarray(epochs, dtype=np.int64)
        pr = np.asarray(pred, dtype=np.float64)
        ql = np.minimum(np.asarray(q10, dtype=np.float64), pr)
        qh = np.maximum(np.asarray(q90, dtype=np.float64), pr)
        yv = np.asarray(y_true, dtype=np.float64)
        n = len(ep)
        out_l = ql.copy()
        out_h = qh.copy()
        if n == 0:
            return out_l, out_h

        order = np.argsort(ep, kind="mergesort")
        ep_s = ep[order]
        tgt_s = ep_s + int(horizon_sec) + int(target_lag_sec)
        scores: list[float] = []
        s_ptr = 0

        for i in range(n):
            t_now = int(ep_s[i])
            while s_ptr < i and int(tgt_s[s_ptr]) <= t_now:
                oi = int(order[s_ptr])
                yi = float(yv[oi])
                if math.isfinite(yi) and math.isfinite(ql[oi]) and math.isfinite(qh[oi]):
                    # Signed CQR nonconformity score: positive when actual falls outside [q10, q90]
                    sc = max(ql[oi] - yi, yi - qh[oi])
                    scores.append(float(sc))
                    if len(scores) > self.window:
                        scores.pop(0)
                s_ptr += 1

            oi = int(order[i])
            if not (math.isfinite(pr[oi]) and math.isfinite(ql[oi]) and math.isfinite(qh[oi])):
                out_l[oi] = ql[oi]
                out_h[oi] = qh[oi]
            elif len(scores) >= self.min_settled:
                # Finite-sample conformal quantile adjustment with per-side 50% anti-collapse floor
                m = len(scores)
                q_lvl = min(0.99, max(0.01, (1.0 - self.alpha) * (m + 1.0) / m))
                adj = float(np.quantile(scores, q_lvl))
                min_lo_tail = 0.50 * max(0.0, pr[oi] - ql[oi])
                min_hi_tail = 0.50 * max(0.0, qh[oi] - pr[oi])
                lo_new = ql[oi] - adj
                hi_new = qh[oi] + adj
                out_l[oi] = min(pr[oi], lo_new, pr[oi] - min_lo_tail)
                out_h[oi] = max(pr[oi], hi_new, pr[oi] + min_hi_tail)
            else:
                out_l[oi] = min(pr[oi], ql[oi])
                out_h[oi] = max(pr[oi], qh[oi])
        return out_l, out_h


class V4DeskHeadCombiner:
    """Fits and predicts one of the 2 simplified leak-free combiners."""

    def __init__(self, method: str = "CONVEX_NONNEG", *, random_state: int = 42) -> None:
        m = str(method).strip().upper()
        if m not in DESK_HEAD_METHODS:
            raise ValueError(f"Unsupported head method: {method!r}")
        self.method = m
        self.random_state = int(random_state)
        self._reset_state()

    def _reset_state(self) -> None:
        self.weights: np.ndarray | None = None
        self._active_mask: np.ndarray | None = None
        self._logit_w: np.ndarray | None = None
        self._logit_b: float = 0.0
        self._y_center: float = 0.0
        self._res_q10: float = -25.0
        self._res_q90: float = 25.0
        self._structural_alpha: float = 0.50

    def fit(
        self,
        P: np.ndarray,
        probs: np.ndarray,
        y: np.ndarray,
        *,
        ctx: np.ndarray | None = None,
        epochs: np.ndarray | None = None,
        horizon_sec: int = 3_600,
    ) -> "V4DeskHeadCombiner":
        del ctx, epochs, horizon_sec
        self._reset_state()
        Pm = np.asarray(P, dtype=np.float64)
        Pbm = np.asarray(probs, dtype=np.float64)
        yv = np.asarray(y, dtype=np.float64)
        if Pm.ndim == 1:
            Pm = Pm.reshape(-1, 1)
        if Pbm.ndim == 1:
            Pbm = Pbm.reshape(-1, 1)
        ok = np.isfinite(yv) & np.all(np.isfinite(Pm), axis=1) & np.all(np.isfinite(Pbm), axis=1)
        Pf = Pm[ok]
        Pbf = Pbm[ok]
        yf = yv[ok]
        k = Pm.shape[1]
        n = len(yf)

        if n < 20:
            self.weights = np.full(k, 1.0 / max(1, k), dtype=np.float64)
            self._active_mask = np.ones(k, dtype=bool)
            self._logit_w = np.full(k, 1.0 / max(1, k), dtype=np.float64)
            self._logit_b = 0.0
            self._y_center = float(np.median(yf)) if n else 0.0
            return self

        self._y_center = float(np.median(yf))

        if self.method == "STRUCTURAL_BLEND":
            if k == 4:
                scale = max(1.0, float(np.mean(np.abs(yf))))
                # Causal train-fold IC gate on XAU (col 1): drop noisy/inverted XAU leg
                # while keeping HERAT (0) and BUBBLE (2) ungated to preserve additive parity.
                xau_active = _spearman_rank_corr(Pf[:, 1], yf) > 0.02
                xau_prior = 0.85 if xau_active else 0.0
                xau_bounds = (0.0, 1.25) if xau_active else (0.0, 0.0)

                def obj_sb(theta: np.ndarray) -> float:
                    w_hr, w_x, w_bb, alpha = theta
                    p1 = w_hr * Pf[:, 0] + w_x * Pf[:, 1] + w_bb * Pf[:, 2]
                    pred_i = alpha * p1 + (1.0 - alpha) * Pf[:, 3]
                    res_n = (yf - pred_i) / scale
                    loss = float(np.mean(_huber_loss(res_n, delta=1.5)))
                    reg = (
                        0.015 * ((w_hr - 0.85) ** 2 + (w_x - xau_prior) ** 2 + (w_bb - 0.85) ** 2)
                        + 0.02 * ((alpha - 0.50) ** 2)
                    )
                    return loss + reg

                opt = minimize(
                    obj_sb,
                    x0=np.array([0.85, xau_prior, 0.85, 0.50], dtype=np.float64),
                    method="L-BFGS-B",
                    bounds=[(0.0, 1.25), xau_bounds, (0.0, 1.25), (0.15, 0.85)],
                )
                w_hr, w_x, w_bb, alpha = (
                    opt.x if (opt.success and np.all(np.isfinite(opt.x))) else (0.85, xau_prior, 0.85, 0.50)
                )
                if not xau_active:
                    w_x = 0.0
                self._structural_alpha = float(alpha)
                self.weights = np.array(
                    [alpha * w_hr, alpha * w_x, alpha * w_bb, 1.0 - alpha], dtype=np.float64
                )
                self._active_mask = np.array([True, xau_active, True, True], dtype=bool)
            else:
                self.weights, self._active_mask = fit_nonneg_convex_weights(
                    Pf, yf, l2_to_uniform=0.01, return_active_mask=True
                )
            pred_tr = Pf @ self.weights
            res = yf - pred_tr
            self._res_q10 = float(np.percentile(res, 10))
            self._res_q90 = float(np.percentile(res, 90))
            self._logit_w, self._logit_b = _fit_calibrated_binary_logit(
                Pbf, yf, k, active_mask=self._active_mask
            )
            return self

        # CONVEX_NONNEG: IC-gated non-negative SLSQP weights + shared calibrated binary logit
        self.weights, self._active_mask = fit_nonneg_convex_weights(
            Pf, yf, l2_to_uniform=0.01, return_active_mask=True
        )
        pred_tr = Pf @ self.weights
        res = yf - pred_tr
        self._res_q10 = float(np.percentile(res, 10))
        self._res_q90 = float(np.percentile(res, 90))
        self._logit_w, self._logit_b = _fit_calibrated_binary_logit(
            Pbf, yf, k, active_mask=self._active_mask
        )
        return self

    def predict(
        self,
        P: np.ndarray,
        probs: np.ndarray,
        *,
        ctx: np.ndarray | None = None,
    ) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
        del ctx
        Pm = np.asarray(P, dtype=np.float64)
        Pbm = np.asarray(probs, dtype=np.float64)
        if Pm.ndim == 1:
            Pm = Pm.reshape(-1, 1)
        if Pbm.ndim == 1:
            Pbm = Pbm.reshape(-1, 1)
        n, k = Pm.shape
        if n == 0:
            z0 = np.empty(0, dtype=np.float64)
            return z0, z0.copy(), z0.copy(), z0.copy()
        Pm = np.where(np.isfinite(Pm), Pm, 0.0)
        Pbm = np.clip(np.where(np.isfinite(Pbm), Pbm, 0.5), 0.01, 0.99)
        w = self.weights if self.weights is not None else np.full(k, 1.0 / max(1, k))

        pred = Pm @ w
        if self._logit_w is not None and len(self._logit_w) == k:
            z_pods = np.log(np.clip(Pbm, 0.02, 0.98) / np.clip(1.0 - Pbm, 0.02, 0.98))
            prob = _sigmoid(z_pods @ self._logit_w + self._logit_b)
        else:
            prob = Pbm @ w

        pred = np.where(np.isfinite(pred), pred, 0.0)
        q10 = np.minimum(pred, pred + self._res_q10)
        q90 = np.maximum(pred, pred + self._res_q90)
        prob = np.clip(np.where(np.isfinite(prob), prob, 0.5), 0.01, 0.99)
        return pred, q10, q90, prob


def generate_causal_oof_tabular_pod(
    X: np.ndarray,
    y: np.ndarray,
    epochs: np.ndarray,
    *,
    kind: str,
    rolling_days: int | None = None,
    sample_weight: np.ndarray | None = None,
    n_folds: int = 5,
    min_train_frac: float = 0.40,
    embargo_sec: int = 14_400,
) -> dict[str, np.ndarray]:
    """Generate strictly out-of-fold ``(epochs, y, pred, q10, q90, prob_up)`` for one pod."""
    ok = np.isfinite(y)
    X_ok, y_ok, ep_ok = X[ok], y[ok], epochs[ok]
    sw_ok = sample_weight[ok] if sample_weight is not None else None
    roll_sec = rolling_days * 86_400 if rolling_days is not None else None
    folds = purged_walk_forward_splits(
        ep_ok, n_folds=n_folds, min_train_frac=min_train_frac,
        embargo_sec=embargo_sec, rolling_train_sec=roll_sec,
    )
    ep_l, y_l, pr_l, ql_l, qh_l, pb_l = [], [], [], [], [], []
    for f in folds:
        m = V4TabularPodModel(kind=kind, demean_target=True).fit(
            X_ok[f.train_idx], y_ok[f.train_idx],
            sample_weight=sw_ok[f.train_idx] if sw_ok is not None else None,
        )
        pr, ql, qh, pb = m.predict(X_ok[f.test_idx])
        ep_l.append(ep_ok[f.test_idx]); y_l.append(y_ok[f.test_idx])
        pr_l.append(pr); ql_l.append(ql); qh_l.append(qh); pb_l.append(pb)
    if not ep_l:
        e0 = np.empty(0, dtype=np.int64)
        f0 = np.empty(0, dtype=np.float64)
        return {"epochs": e0, "y": f0, "pred": f0, "q10": f0, "q90": f0, "prob_up": f0}
    return {
        "epochs": np.concatenate(ep_l),
        "y": np.concatenate(y_l),
        "pred": np.concatenate(pr_l),
        "q10": np.concatenate(ql_l),
        "q90": np.concatenate(qh_l),
        "prob_up": np.concatenate(pb_l),
    }


def generate_causal_oof_offer_6d_pod(
    pat_counts: np.ndarray,
    ctx_6d: Mapping[str, np.ndarray],
    y: np.ndarray,
    epochs: np.ndarray,
    *,
    kind: str,
    sample_weight: np.ndarray | None = None,
    n_folds: int = 5,
    min_train_frac: float = 0.40,
    embargo_sec: int = 14_400,
) -> dict[str, np.ndarray]:
    """Generate strictly out-of-fold predictions for ``DynamicPatternScorer6D`` + tabular head.

    Uses ``scorer.fit_transform_oof(...)`` inside each outer train fold so NO training row's
    target ever leaks into its 8D target-encoded features!
    """
    ok = np.isfinite(y)
    xc_ok, y_ok, ep_ok = pat_counts[ok], y[ok], epochs[ok]
    sw_ok = sample_weight[ok] if sample_weight is not None else None
    ctx_ok = {k: v[ok] for k, v in ctx_6d.items()}
    folds = purged_walk_forward_splits(
        ep_ok, n_folds=n_folds, min_train_frac=min_train_frac, embargo_sec=embargo_sec
    )
    ep_l, y_l, pr_l, ql_l, qh_l, pb_l = [], [], [], [], [], []
    for f in folds:
        tr_ctx = {k: v[f.train_idx] for k, v in ctx_ok.items()}
        te_ctx = {k: v[f.test_idx] for k, v in ctx_ok.items()}
        scorer = DynamicPatternScorer6D(prior_k=40.0, top_pairs=10, min_pair_support=25)
        tr_scores, valid_oof_m = scorer.fit_transform_oof(
            xc_ok[f.train_idx],
            y_ok[f.train_idx],
            tr_ctx,
            ep_ok[f.train_idx],
            n_inner_folds=3,
            embargo_sec=embargo_sec,
            return_mask=True,
        )
        # Drop warm-start all-zero rows so model trains ONLY on genuine OOF-encoded rows
        if int(np.sum(valid_oof_m)) >= 40:
            X_tr = np.hstack([tr_scores[valid_oof_m], np.log1p(xc_ok[f.train_idx][valid_oof_m])])
            y_tr_fit = y_ok[f.train_idx][valid_oof_m]
            sw_tr_fit = sw_ok[f.train_idx][valid_oof_m] if sw_ok is not None else None
        else:
            X_tr = np.hstack([tr_scores, np.log1p(xc_ok[f.train_idx])])
            y_tr_fit = y_ok[f.train_idx]
            sw_tr_fit = sw_ok[f.train_idx] if sw_ok is not None else None
        X_te = np.hstack([scorer.transform_scores(xc_ok[f.test_idx], te_ctx), np.log1p(xc_ok[f.test_idx])])
        m = V4TabularPodModel(kind=kind, demean_target=True).fit(
            X_tr,
            y_tr_fit,
            sample_weight=sw_tr_fit,
        )
        pr, ql, qh, pb = m.predict(X_te)
        ep_l.append(ep_ok[f.test_idx]); y_l.append(y_ok[f.test_idx])
        pr_l.append(pr); ql_l.append(ql); qh_l.append(qh); pb_l.append(pb)
    if not ep_l:
        e0 = np.empty(0, dtype=np.int64)
        f0 = np.empty(0, dtype=np.float64)
        return {"epochs": e0, "y": f0, "pred": f0, "q10": f0, "q90": f0, "prob_up": f0}
    return {
        "epochs": np.concatenate(ep_l),
        "y": np.concatenate(y_l),
        "pred": np.concatenate(pr_l),
        "q10": np.concatenate(ql_l),
        "q90": np.concatenate(qh_l),
        "prob_up": np.concatenate(pb_l),
    }


def generate_causal_oof_desk_head(
    P: np.ndarray,
    probs: np.ndarray,
    y: np.ndarray,
    epochs: np.ndarray,
    *,
    method: str,
    horizon_sec: int,
    ctx: np.ndarray | None = None,
    n_folds: int = 4,
    min_train_frac: float = 0.35,
    embargo_sec: int = 14_400,
) -> dict[str, np.ndarray]:
    """Generate strictly out-of-fold Desk Head predictions for leak-free Master stacking."""
    ok = np.isfinite(y) & np.all(np.isfinite(P), axis=1) & np.all(np.isfinite(probs), axis=1)
    Pf, Pbf, yf, epf = P[ok], probs[ok], y[ok], epochs[ok]
    cf = ctx[ok] if ctx is not None else None
    folds = purged_walk_forward_splits(
        epf, n_folds=n_folds, min_train_frac=min_train_frac, embargo_sec=embargo_sec
    )
    ep_l, y_l, pr_l, ql_l, qh_l, pb_l = [], [], [], [], [], []
    for f in folds:
        hd = V4DeskHeadCombiner(method=method).fit(
            Pf[f.train_idx], Pbf[f.train_idx], yf[f.train_idx],
            ctx=cf[f.train_idx] if cf is not None else None,
            epochs=epf[f.train_idx],
            horizon_sec=horizon_sec,
        )
        pr, ql, qh, pb = hd.predict(
            Pf[f.test_idx], Pbf[f.test_idx],
            ctx=cf[f.test_idx] if cf is not None else None,
        )
        ep_l.append(epf[f.test_idx]); y_l.append(yf[f.test_idx])
        pr_l.append(pr); ql_l.append(ql); qh_l.append(qh); pb_l.append(pb)
    if not ep_l:
        e0 = np.empty(0, dtype=np.int64)
        f0 = np.empty(0, dtype=np.float64)
        return {"epochs": e0, "y": f0, "pred": f0, "q10": f0, "q90": f0, "prob_up": f0}
    return {
        "epochs": np.concatenate(ep_l),
        "y": np.concatenate(y_l),
        "pred": np.concatenate(pr_l),
        "q10": np.concatenate(ql_l),
        "q90": np.concatenate(qh_l),
        "prob_up": np.concatenate(pb_l),
    }


def write_desk_head_rows_to_db(
    db_path: Path | str,
    *,
    desk_key: str,
    horizon_min: int,
    head_id: str,
    model_id: str,
    epochs: np.ndarray,
    origin_values: np.ndarray,
    pred_bps: np.ndarray,
    q10_bps: np.ndarray,
    q90_bps: np.ndarray,
    prob_up: np.ndarray,
    weights: Mapping[str, float] | None = None,
    ai_used: bool = False,
    ai_model_id: str = "",
    reasoning_fa: str = "",
) -> int:
    """Persist standardized Desk Head rows into ``desk_head_ledger``."""
    init_desk_db(db_path)
    dk = str(desk_key).upper()
    is_bubble = dk == "ABSHODEH"
    with open_db(db_path) as con:
        for i in range(len(epochs)):
            ep = int(epochs[i])
            ov = float(origin_values[i]) if is_finite_number(origin_values[i]) else None
            pr = float(pred_bps[i])
            ql = min(pr, float(q10_bps[i]))
            qh = max(pr, float(q90_bps[i]))
            pb = float(np.clip(prob_up[i], 0.0, 1.0))
            pv = None
            if ov is not None:
                pv = max(-2_400.0, min(2_400.0, ov + pr)) if is_bubble else ov * math.exp(pr / 10_000.0)
            insert_desk_head_signal(
                con,
                origin_epoch=ep,
                horizon_min=horizon_min,
                desk_key=dk,
                head_id=head_id,
                model_id=model_id,
                origin_value=ov,
                pred_value=pv,
                pred_return_bps=pr,
                pred_direction=coherent_direction(pr, pb, flat_bps=HORIZON_FLAT_BPS.get(int(horizon_min), 2.0)),
                pred_prob=pb,
                q10_bps=ql,
                q90_bps=qh,
                ai_used=ai_used,
                ai_model_id=ai_model_id,
                weights=weights,
                reasoning_fa=reasoning_fa,
            )
        log_desk_audit(
            con, desk_key=dk, level="INFO", event_code="PHASE3_HEAD_WRITE",
            message=f"wrote {len(epochs)} head rows ({head_id}) h={horizon_min}m",
        )
    return len(epochs)
