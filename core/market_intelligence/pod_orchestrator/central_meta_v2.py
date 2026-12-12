"""Learned Regime-Gated Meta-Router for the V2 pod bus (``central_meta_v2``).

The meta-router is trained **only** on ``val_rows`` (strictly before
``cutoff - embargo``) with inner chronological cross-validation, and applies
three learned blocks per horizon:

1. regime-gated pod weights (non-negative, summing to ``1.0``) that anchor on
   ``price_anchor_pod`` and only keep specialist tilts that genuinely improved
   inner-CV MAE over the anchor;
2. a calibrated 3-class direction model (``P(UP)`` / ``P(DOWN)`` / ``P(RANGE)``)
   mapped to ``SCENARIO_A_MAIN`` / ``B`` / ``C`` with a tuned confidence margin;
3. regime-adaptive empirical conformal ``P10..P90`` half-widths.

``apply_central_meta_v2`` fails open: with no bundle it returns the incoming
packs unchanged.
"""

from __future__ import annotations

import math
import pickle
import time
from pathlib import Path
from typing import Any, Mapping, Sequence

import numpy as np

from core.market_intelligence.pod_orchestrator.contracts import (
    DEFAULT_MARKET_REGIME,
    HORIZON_MINUTES,
    MARKET_REGIME_LABELS_FA,
    MARKET_REGIMES,
    POD_HORIZONS,
    SCENARIO_IDS,
    HorizonScenarioPack,
    PodSignal,
    ScenarioItem,
    direction_from_bps,
    is_signal_expired,
    normalize_probabilities,
)

BPS = 10_000.0
META_SCHEMA_VERSION = "central_meta_v2_bundle_v2"
META_POD_ORDER: tuple[str, ...] = (
    "price_anchor_pod",
    "bubble_pod",
    "offer_microstructure_pod",
    "regime_time_pod",
    "cross_asset_leadlag_pod",
    "herat_pod",
    "structure_global_pod",
)
META_GLOBAL_LAMBDAS: tuple[float, ...] = (0.25, 1.0, 4.0, 15.0, 60.0, 1e6)
META_REGIME_LAMBDAS: tuple[float, ...] = (2.0, 10.0, 40.0, 1e6)
META_MAX_SPECIALIST_BETA = 0.20
META_MAX_TOTAL_BETA = 0.35
META_DIRECTION_C: tuple[float, ...] = (0.02, 0.05, 0.15, 0.5)
META_PROB_BLENDS: tuple[float, ...] = (0.0, 0.2, 0.4, 0.6, 0.8, 1.0)
META_DEADBAND_BPS = 1.5
META_CONFORMAL_PRIOR_MASS = 50.0
META_CONFORMAL_MIN_BPS = 24.0
META_CONFORMAL_MAX_BPS = 170.0
META_MIN_REGIME_ROWS = 50
META_MIN_REGIME_TILT_ROWS = 150
META_SCENARIO_PRIOR_MASS = 60.0
#: DIVERGENCE layout marker. ``external_led_v2`` means the Dollar/XAU-led leg
#: owns ``SCENARIO_A_MAIN``, the domestic bubble leg owns
#: ``SCENARIO_B_ALTERNATIVE`` and ``RANGE`` sits in ``SCENARIO_C_RISK`` (the
#: legacy layout was RANGE-first). Older ``.pkl`` bundles lack this marker and
#: therefore keep RANGE-first conflict priors/targets.
DIVERGENCE_LAYOUT_VERSION = "external_led_v2"
CONFLICT_PRIOR_PROBS: dict[str, tuple[float, float, float]] = {
    "ALIGNED": (0.56, 0.28, 0.16),
    "DIVERGENCE": (0.45, 0.33, 0.22),
    "NEUTRAL": (0.46, 0.28, 0.26),
}


def _conflict_group(state: str) -> str:
    text = str(state or "")
    if text.startswith("ALIGNED"):
        return "ALIGNED"
    if text.startswith("DIVERGENCE"):
        return "DIVERGENCE"
    return "NEUTRAL"
META_HORIZON_WIDTH_FLOORS_BPS: dict[str, float] = {
    "30m": 24.0,
    "60m": 38.0,
    "240m": 84.0,
}
META_DIRECTION_FEATURES: tuple[str, ...] = (
    "meta_pred_bps",
    "anchor_bps",
    "offer_micro_bps",
    "regime_time_bps",
    "leadlag_bps",
    "bubble_bps",
    "herat_bps",
    "structure_bps",
    "conflict_score",
    "vol_scale",
    "crosses_overnight",
    "p_trend_up",
    "p_trend_down",
    "p_calm",
    "p_shock",
)
META_DIRECTION_CLASSES: tuple[str, ...] = ("UP", "DOWN", "RANGE")
#: Legacy (pre-``MARKET_REGIMES``) regime names that may still appear in older
#: callers/bundles. Canonical reads never rely on them, but they keep backward
#: compatibility for replay harnesses that still emit the short codes.
_LEGACY_REGIME_ALIASES: dict[str, str] = {
    "TREND_UP_HIGH_VOL": "TREND_UP",
    "TREND_DOWN_HIGH_VOL": "TREND_DOWN",
    "SHOCK_DIVERGENCE": "STRESS_SHOCK",
}


def _regime_prob_for(regime_probs: Mapping[str, float], code: str) -> float:
    """Read one regime probability by canonical code, then legacy alias."""

    if code in regime_probs:
        return _safe_float(regime_probs.get(code), 0.0)
    legacy = _LEGACY_REGIME_ALIASES.get(code)
    if legacy and legacy in regime_probs:
        return _safe_float(regime_probs.get(legacy), 0.0)
    return 0.0


def _safe_float(value: Any, default: float = 0.0) -> float:
    try:
        out = float(value)
    except (TypeError, ValueError):
        return default
    return out if math.isfinite(out) else default


def _clip(value: float, low: float, high: float) -> float:
    return float(min(max(value, low), high))


def _direction_class(bps: float, deadband_bps: float = META_DEADBAND_BPS) -> str:
    word = direction_from_bps(bps, deadband_bps)
    return "RANGE" if word == "FLAT" else word


def _normalize_weights(values: Sequence[float]) -> list[float]:
    arr = np.clip(np.asarray(values, dtype=np.float64), 0.0, None)
    total = float(arr.sum())
    if not math.isfinite(total) or total <= 0.0:
        arr = np.zeros(len(META_POD_ORDER), dtype=np.float64)
        arr[0] = 1.0
        return [float(value) for value in arr]
    return [float(value) for value in arr / total]


def _inner_splits(
    ordered_idx: np.ndarray,
    blocks: int = 3,
    *,
    origin_epochs: np.ndarray | None = None,
    target_epochs: np.ndarray | None = None,
    horizon_seconds: int = 0,
) -> list[tuple[np.ndarray, np.ndarray]]:
    """Chronological expanding-window ``(train_idx, test_idx)`` splits.

    When ``origin_epochs`` is provided the training side of every inner split is
    additionally purged of rows whose label only matures *after* the first test
    decision, so an inner fold can never peek at a label that was still unknown
    at validation time.
    """

    idx = np.asarray(ordered_idx, dtype=np.int64)
    n_rows = int(idx.size)
    if n_rows < 30:
        return []
    if origin_epochs is not None:
        origins_full = np.asarray(origin_epochs, dtype=np.float64).reshape(-1)
        if idx.size and origins_full.size > int(np.max(idx)):
            order = np.argsort(origins_full[idx], kind="stable")
            if not np.array_equal(order, np.arange(idx.size)):
                idx = idx[order]
    count = max(int(blocks), 2)
    edges = np.linspace(0, n_rows, count + 1).astype(int)
    splits: list[tuple[np.ndarray, np.ndarray]] = []
    for pos in range(1, count):
        train_end = int(edges[pos])
        test_end = int(edges[pos + 1])
        train_slice = idx[:train_end]
        test_slice = idx[train_end:test_end]
        if origin_epochs is not None and test_slice.size:
            origins = np.asarray(origin_epochs, dtype=np.float64).reshape(-1)
            val_start = int(np.min(origins[test_slice]))
            train_origins = origins[train_slice]
            if target_epochs is not None:
                labels = np.asarray(target_epochs, dtype=np.float64).reshape(-1)
                train_targets = labels[train_slice]
                train_maturity = np.where(
                    train_targets > 0.0,
                    train_targets,
                    train_origins + float(int(horizon_seconds)),
                )
            else:
                train_maturity = train_origins + float(int(horizon_seconds))
            train_slice = train_slice[train_maturity <= float(val_start)]
        if train_slice.size >= 20 and test_slice.size >= 10:
            splits.append((train_slice, test_slice))
    return splits


def _solve_residual_betas(
    preds: np.ndarray,
    actual: np.ndarray,
    *,
    prior_betas: Sequence[float] | None = None,
    lam: float = 1.0,
    max_beta: float = META_MAX_SPECIALIST_BETA,
    max_total_beta: float = META_MAX_TOTAL_BETA,
) -> list[float]:
    """Bounded L2-regularized additive tilts on top of ``price_anchor_pod``."""

    from scipy.optimize import minimize

    n_pods = int(preds.shape[1]) if preds.ndim == 2 else 0
    k_spec = max(n_pods - 1, 0)
    if k_spec == 0:
        return []
    cap = float(max_beta)
    total_cap = float(max_total_beta)
    if prior_betas is not None and len(prior_betas) == k_spec:
        prior = np.clip(np.asarray(prior_betas, dtype=np.float64), 0.0, cap)
    else:
        prior = np.zeros(k_spec, dtype=np.float64)
    prior_sum = float(np.sum(prior))
    if prior_sum > total_cap > 0.0:
        prior = prior * (total_cap / prior_sum)
    if int(preds.shape[0]) < 15 or float(lam) >= 1e5:
        return [float(v) for v in prior]

    clean_preds = np.nan_to_num(np.asarray(preds, dtype=np.float64), nan=0.0)
    anchor = clean_preds[:, 0]
    spec = clean_preds[:, 1:]
    clean_y = np.asarray(actual, dtype=np.float64)
    penalty = float(lam)

    def _objective(betas: np.ndarray) -> float:
        err = (anchor + (spec - anchor[:, None]) @ betas) - clean_y
        abs_err = np.sqrt(err * err + 0.0625) - 0.25
        diff = betas - prior
        return float(np.mean(abs_err) + penalty * np.sum(diff * diff))

    constraints = (
        ({"type": "ineq", "fun": lambda betas: total_cap - float(np.sum(betas))},)
        if total_cap > 0.0
        else ()
    )
    res = minimize(
        _objective,
        x0=prior.copy(),
        method="SLSQP",
        bounds=[(0.0, cap)] * k_spec,
        constraints=constraints,
        options={"maxiter": 200, "ftol": 1e-8},
    )
    if not res.success or not np.all(np.isfinite(res.x)):
        return [float(v) for v in prior]
    clipped = np.clip(np.asarray(res.x, dtype=np.float64), 0.0, cap)
    clipped_sum = float(np.sum(clipped))
    if clipped_sum > total_cap > 0.0:
        clipped = clipped * (total_cap / clipped_sum)
    return [float(v) for v in clipped]


def _betas_to_normalized_weights(betas: Sequence[float]) -> list[float]:
    """Express ``(1 - sum beta_j) * anchor + sum beta_j * spec_j`` as convex weights."""

    spec = [max(0.0, float(b)) for b in betas]
    total_spec = float(sum(spec))
    if total_spec > 1.0:
        spec = [val / total_spec for val in spec]
        anchor_w = 0.0
    else:
        anchor_w = max(0.0, 1.0 - total_spec)
    return _normalize_weights([anchor_w] + spec)


def _residual_meta_prediction(
    preds: np.ndarray, betas: Sequence[float]
) -> np.ndarray:
    """Evaluate strictly convex residual blending: ``anchor + (spec - anchor) @ betas``."""

    clean = np.nan_to_num(np.asarray(preds, dtype=np.float64), nan=0.0)
    if clean.shape[1] <= 1 or not betas:
        return clean[:, 0]
    b = np.asarray(betas, dtype=np.float64)
    return clean[:, 0] + (clean[:, 1:] - clean[:, 0:1]) @ b


def _meta_prediction(
    preds: np.ndarray, weights: Sequence[float]
) -> np.ndarray:
    w = np.asarray(weights, dtype=np.float64)
    return preds @ w



def _fit_direction_model(
    features: np.ndarray,
    labels: Sequence[str],
    *,
    rows: np.ndarray,
    C: float,
) -> dict[str, Any] | None:
    """Fit a standardised multinomial logistic model and return raw arrays."""

    from sklearn.linear_model import LogisticRegression

    idx = np.asarray(rows, dtype=np.int64)
    y = np.asarray([str(labels[int(position)]) for position in idx], dtype=object)
    if idx.size < 60 or len(set(y.tolist())) < 2:
        return None
    X = np.asarray(features[idx], dtype=np.float64)
    mean = np.mean(X, axis=0)
    std = np.maximum(np.std(X, axis=0), 1e-6)
    Z = (X - mean) / std
    model = LogisticRegression(
        C=float(C),
        max_iter=600,
        solver="lbfgs",
    )
    try:
        model.fit(Z, y)
    except (ValueError, np.linalg.LinAlgError):
        return None
    return {
        "classes": [str(value) for value in model.classes_],
        "coef": np.asarray(model.coef_, dtype=np.float64).tolist(),
        "intercept": np.asarray(model.intercept_, dtype=np.float64).tolist(),
        "feature_mean": mean.tolist(),
        "feature_std": std.tolist(),
        "C": float(C),
    }


def _direction_probs(model: Mapping[str, Any], row: np.ndarray) -> dict[str, float]:
    classes = [str(value) for value in (model.get("classes") or [])]
    coef = np.asarray(model.get("coef") or [], dtype=np.float64)
    intercept = np.asarray(model.get("intercept") or [], dtype=np.float64)
    mean = np.asarray(model.get("feature_mean") or [], dtype=np.float64)
    std = np.asarray(model.get("feature_std") or [], dtype=np.float64)
    if coef.size == 0 or coef.shape[0] != len(classes):
        return {"UP": 1.0 / 3.0, "DOWN": 1.0 / 3.0, "RANGE": 1.0 / 3.0}
    z = (np.asarray(row, dtype=np.float64) - mean) / np.maximum(std, 1e-6)
    logits = coef @ z + intercept
    if logits.ndim == 1:
        logits = logits[None, :]
    shifted = logits - np.max(logits, axis=-1, keepdims=True)
    exp = np.exp(np.clip(shifted, -30.0, 30.0))
    probs = exp / np.maximum(np.sum(exp, axis=-1, keepdims=True), 1e-12)
    vector = probs[0] if probs.ndim > 1 else probs
    out = {"UP": 0.0, "DOWN": 0.0, "RANGE": 0.0}
    for position, name in enumerate(classes):
        if name in out:
            out[name] = float(vector[position])
    total = float(sum(out.values()))
    if total <= 0.0:
        return {"UP": 1.0 / 3.0, "DOWN": 1.0 / 3.0, "RANGE": 1.0 / 3.0}
    return {key: value / total for key, value in out.items()}


def _brier_multiclass(prob_rows: Sequence[Mapping[str, float]], labels: Sequence[str]) -> float:
    total = 0.0
    for row, label in zip(prob_rows, labels):
        for name in META_DIRECTION_CLASSES:
            target = 1.0 if name == str(label) else 0.0
            total += (float(row.get(name, 0.0)) - target) ** 2
    return total / max(len(labels), 1)


def _confidence_margin(
    prob_rows: Sequence[Mapping[str, float]],
    actual: np.ndarray,
    *,
    candidates: Sequence[float] = (0.0, 0.02, 0.04, 0.06, 0.08, 0.10),
) -> tuple[float, float]:
    """Tune the RANGE margin so committed direction calls are the accurate ones."""

    best_margin, best_accuracy = 0.0, -1.0
    for margin in candidates:
        hits: list[float] = []
        for row, value in zip(prob_rows, actual):
            realised = _direction_class(float(value))
            if realised == "RANGE":
                continue
            ordered = sorted(row.items(), key=lambda item: -item[1])
            top_name, top_prob = ordered[0]
            second = ordered[1][1]
            if top_name == "RANGE" or top_prob - second < margin:
                continue
            hits.append(1.0 if top_name == realised else 0.0)
        accuracy = float(np.mean(hits)) if hits else 0.0
        if accuracy > best_accuracy + 1e-9:
            best_margin, best_accuracy = float(margin), accuracy
    return best_margin, max(best_accuracy, 0.0)



def _direction_features(
    meta_pred: np.ndarray,
    preds: np.ndarray,
    *,
    conflict: np.ndarray,
    vol_scale: np.ndarray,
    night: np.ndarray,
    probs: np.ndarray,
) -> np.ndarray:
    """Feature block for the calibrated 3-class direction model."""

    return np.column_stack(
        [
            np.asarray(meta_pred, dtype=np.float64),
            preds[:, 0],
            preds[:, 2],
            preds[:, 3],
            preds[:, 4],
            preds[:, 1],
            preds[:, 5],
            preds[:, 6],
            np.asarray(conflict, dtype=np.float64),
            np.asarray(vol_scale, dtype=np.float64),
            np.asarray(night, dtype=np.float64),
            np.asarray(probs)[:, 0],
            np.asarray(probs)[:, 1],
            np.asarray(probs)[:, 2],
            np.asarray(probs)[:, 3],
        ]
    )


def train_central_meta_v2_bundle(
    *,
    base_preds: Mapping[str, np.ndarray],
    regime_probs: np.ndarray,
    regime_codes: np.ndarray,
    vol_scale: np.ndarray,
    crosses_overnight: Mapping[str, np.ndarray],
    actual_ret_bps: Mapping[str, np.ndarray],
    conflict_score: Mapping[str, np.ndarray] | None = None,
    horizons: Sequence[str] = POD_HORIZONS,
    ridge_alphas: Sequence[float] = META_GLOBAL_LAMBDAS,
    direction_C: Sequence[float] = META_DIRECTION_C,
    inner_blocks: int = 3,
    bundle_path: Path | str | None = None,
    extra_meta: Mapping[str, Any] | None = None,
    origin_epochs: np.ndarray | None = None,
    target_epochs: Mapping[str, np.ndarray] | None = None,
) -> dict[str, Any]:
    """Train the learned regime-gated meta-router on ``val_rows`` only."""

    started = time.perf_counter()
    probs = np.asarray(regime_probs, dtype=np.float64)
    codes = np.asarray(regime_codes, dtype=np.int64).reshape(-1)
    n_rows = int(codes.size)
    origin_ep = (
        None
        if origin_epochs is None
        else np.asarray(origin_epochs, dtype=np.int64).reshape(-1)
    )
    weights: dict[str, dict[str, dict[str, float]]] = {}
    global_weights: dict[str, dict[str, float]] = {}
    residual_betas_by_regime: dict[str, dict[str, dict[str, float]]] = {}
    global_residual_betas: dict[str, dict[str, float]] = {}
    conformal: dict[str, dict[str, Any]] = {}
    scenario_priors: dict[str, list[float]] = {}
    direction: dict[str, dict[str, Any]] = {}
    validation: dict[str, dict[str, Any]] = {}
    inner_cv: dict[str, dict[str, Any]] = {}
    k_spec = max(len(META_POD_ORDER) - 1, 0)
    zero_betas = [0.0] * k_spec

    for horizon in horizons:
        preds = np.asarray(base_preds.get(horizon), dtype=np.float64)
        actual = np.asarray(actual_ret_bps.get(horizon), dtype=np.float64)
        if preds.ndim != 2 or preds.shape[1] != len(META_POD_ORDER):
            continue
        if actual.size != preds.shape[0]:
            continue
        usable = np.flatnonzero(np.isfinite(actual))
        if usable.size < META_MIN_REGIME_ROWS:
            continue
        night = np.asarray(
            crosses_overnight.get(horizon, np.zeros(n_rows, dtype=bool)), dtype=bool
        )
        anchor = preds[:, 0]
        anchor_mae = float(np.mean(np.abs(anchor[usable] - actual[usable])))

        t_ep_h = (
            None
            if not target_epochs or horizon not in target_epochs
            else np.asarray(target_epochs[horizon], dtype=np.int64).reshape(-1)
        )
        horizon_seconds = int(HORIZON_MINUTES.get(horizon, 0)) * 60
        purge_kwargs: dict[str, Any] = {
            "origin_epochs": origin_ep,
            "target_epochs": t_ep_h,
            "horizon_seconds": horizon_seconds,
        }
        splits = _inner_splits(usable, inner_blocks, **purge_kwargs)
        chosen_lam = 1e6
        best_score = float("inf")
        best_gains: list[float] = []
        anchor_cv_scores: list[float] = []
        fold_report: list[dict[str, Any]] = []
        for lam in ridge_alphas:
            scores: list[float] = []
            gains: list[float] = []
            fold_anchor_scores: list[float] = []
            for train_rows, test_rows in splits:
                fold_betas = _solve_residual_betas(
                    preds[train_rows],
                    actual[train_rows],
                    prior_betas=zero_betas,
                    lam=float(lam),
                )
                fold_mae = float(
                    np.mean(
                        np.abs(
                            _residual_meta_prediction(preds[test_rows], fold_betas)
                            - actual[test_rows]
                        )
                    )
                )
                base_mae = float(np.mean(np.abs(anchor[test_rows] - actual[test_rows])))
                scores.append(fold_mae)
                fold_anchor_scores.append(base_mae)
                gains.append(base_mae - fold_mae)
            if not scores:
                continue
            score = float(np.mean(scores))
            if not anchor_cv_scores:
                anchor_cv_scores = fold_anchor_scores
            fold_report.append(
                {
                    "lambda": float(lam),
                    "mean_fold_mae_bps": round(score, 4),
                    "mean_fold_gain_bps": round(float(np.mean(gains)), 4),
                }
            )
            if score < best_score - 1e-9:
                best_score, chosen_lam, best_gains = score, float(lam), list(gains)

        anchor_cv_mae = (
            float(np.mean(anchor_cv_scores)) if anchor_cv_scores else anchor_mae
        )
        required_wins = (
            min(len(best_gains), max(2, len(best_gains) - 1)) if best_gains else 0
        )
        improved = (
            bool(best_score < anchor_cv_mae - 0.05)
            and bool(best_gains)
            and sum(1 for g in best_gains if g > 0.0) >= required_wins
            if anchor_cv_scores
            else False
        )
        if improved:
            glob_betas = _solve_residual_betas(
                preds[usable],
                actual[usable],
                prior_betas=zero_betas,
                lam=chosen_lam,
            )
            glob_mae = float(
                np.mean(
                    np.abs(_residual_meta_prediction(preds[usable], glob_betas) - actual[usable])
                )
            )
            if not anchor_cv_scores and glob_mae >= anchor_mae - 1e-9:
                improved = False
                glob_betas = list(zero_betas)
                glob_mae = anchor_mae
        else:
            glob_betas = list(zero_betas)
            glob_mae = anchor_mae

        glob_weights = _betas_to_normalized_weights(glob_betas)
        global_weights[horizon] = {
            name: round(float(value), 6)
            for name, value in zip(META_POD_ORDER, glob_weights)
        }
        glob_anchor_beta = max(0.0, 1.0 - float(sum(max(0.0, float(v)) for v in glob_betas)))
        global_residual_betas[horizon] = {
            name: round(float(value), 6)
            for name, value in zip(META_POD_ORDER, [glob_anchor_beta] + list(glob_betas))
        }

        by_regime: dict[str, dict[str, float]] = {}
        betas_by_reg: dict[str, dict[str, float]] = {}
        raw_betas_by_reg: dict[str, list[float]] = {}
        for position, code in enumerate(MARKET_REGIMES):
            regime_rows = usable[codes[usable] == position]
            if regime_rows.size < META_MIN_REGIME_TILT_ROWS:
                by_regime[code] = dict(global_weights[horizon])
                betas_by_reg[code] = dict(global_residual_betas[horizon])
                raw_betas_by_reg[code] = list(glob_betas)
                continue
            r_splits = _inner_splits(regime_rows, 2, **purge_kwargs)
            best_r_lam = 1e6
            best_r_cv = float("inf")
            global_cv = float("inf")
            if r_splits:
                global_cv_vals = [
                    float(
                        np.mean(
                            np.abs(
                                _residual_meta_prediction(preds[te], glob_betas) - actual[te]
                            )
                        )
                    )
                    for _tr, te in r_splits
                ]
                global_cv = float(np.mean(global_cv_vals))
                for r_lam in META_REGIME_LAMBDAS:
                    r_scores = []
                    for tr_rows, te_rows in r_splits:
                        rb = _solve_residual_betas(
                            preds[tr_rows],
                            actual[tr_rows],
                            prior_betas=glob_betas,
                            lam=float(r_lam),
                        )
                        r_scores.append(
                            float(
                                np.mean(
                                    np.abs(
                                        _residual_meta_prediction(preds[te_rows], rb)
                                        - actual[te_rows]
                                    )
                                )
                            )
                        )
                    mean_r_cv = float(np.mean(r_scores))
                    if mean_r_cv < best_r_cv - 1e-9:
                        best_r_cv, best_r_lam = mean_r_cv, float(r_lam)
            if best_r_cv < global_cv - 0.08:
                regime_betas = _solve_residual_betas(
                    preds[regime_rows],
                    actual[regime_rows],
                    prior_betas=glob_betas,
                    lam=best_r_lam,
                )
            else:
                regime_betas = list(glob_betas)
            regime_weights = _betas_to_normalized_weights(regime_betas)
            by_regime[code] = {
                name: round(float(value), 6)
                for name, value in zip(META_POD_ORDER, regime_weights)
            }
            reg_anchor_beta = max(
                0.0, 1.0 - float(sum(max(0.0, float(v)) for v in regime_betas))
            )
            betas_by_reg[code] = {
                name: round(float(value), 6)
                for name, value in zip(
                    META_POD_ORDER, [reg_anchor_beta] + list(regime_betas)
                )
            }
            raw_betas_by_reg[code] = list(regime_betas)
        weights[horizon] = by_regime
        residual_betas_by_regime[horizon] = betas_by_reg

        meta_pred = np.zeros(n_rows, dtype=np.float64)
        for row in range(n_rows):
            code = MARKET_REGIMES[int(codes[row])]
            meta_pred[row] = _residual_meta_prediction(
                preds[row : row + 1], raw_betas_by_reg[code]
            )[0]

        horizon_floor = max(
            META_HORIZON_WIDTH_FLOORS_BPS.get(horizon, 32.0), META_CONFORMAL_MIN_BPS
        )
        residual = np.abs(actual[usable] - meta_pred[usable])
        global_q80 = float(np.percentile(residual, 80)) if residual.size else 0.0
        by_regime_q: dict[str, float] = {}
        for position, code in enumerate(MARKET_REGIMES):
            mask = codes[usable] == position
            cell = np.abs(actual[usable][mask] - meta_pred[usable][mask])
            if cell.size == 0:
                by_regime_q[code] = _clip(
                    global_q80, horizon_floor, META_CONFORMAL_MAX_BPS
                )
                continue
            cell_q80 = float(np.percentile(cell, 80))
            shrunk = (
                cell.size * cell_q80 + META_CONFORMAL_PRIOR_MASS * global_q80
            ) / (cell.size + META_CONFORMAL_PRIOR_MASS)
            by_regime_q[code] = _clip(shrunk, horizon_floor, META_CONFORMAL_MAX_BPS)
        conformal[horizon] = {
            "global_q80": round(
                _clip(global_q80, horizon_floor, META_CONFORMAL_MAX_BPS), 4
            ),
            "by_regime": {
                key: round(float(value), 4) for key, value in by_regime_q.items()
            },
        }
        p_a_emp = _clip(
            float(np.mean(residual <= 0.65 * max(global_q80, horizon_floor)))
            if residual.size
            else 0.54,
            0.46,
            0.58,
        )
        rem = 1.0 - p_a_emp
        scenario_priors[horizon] = [
            round(p_a_emp, 4),
            round(rem * 0.58, 4),
            round(rem * 0.42, 4),
        ]
        validation[horizon] = {
            "val_n": int(usable.size),
            "anchor_mae_bps": round(anchor_mae, 4),
            "meta_mae_bps": round(glob_mae, 4),
            "improved_over_anchor": bool(improved),
            "lambda": chosen_lam,
        }
        inner_cv[horizon] = {
            "folds": fold_report,
            "purged_inner_splits": bool(origin_ep is not None),
        }

        features = _direction_features(
            meta_pred,
            preds,
            conflict=np.asarray(
                (conflict_score or {}).get(horizon, np.zeros(n_rows)), dtype=np.float64
            ),
            vol_scale=np.asarray(vol_scale, dtype=np.float64),
            night=night,
            probs=probs,
        )
        labels = [_direction_class(float(value)) for value in actual]
        best_model: dict[str, Any] | None = None
        best_brier = float("inf")
        for penalty in direction_C:
            cv_probs: list[dict[str, float]] = []
            cv_labels: list[str] = []
            for tr_rows, te_rows in splits:
                m_cv = _fit_direction_model(
                    features, labels, rows=tr_rows, C=float(penalty)
                )
                if m_cv is None:
                    continue
                for r in te_rows:
                    cv_probs.append(_direction_probs(m_cv, features[r]))
                    cv_labels.append(labels[int(r)])
            if not cv_probs:
                continue
            brier = _brier_multiclass(cv_probs, cv_labels)
            if brier < best_brier - 1e-12:
                best_brier = brier
                best_model = _fit_direction_model(
                    features, labels, rows=usable, C=float(penalty)
                )
        if best_model is None:
            best_model = _fit_direction_model(
                features, labels, rows=usable, C=float(direction_C[0])
            )
        if best_model is not None:
            prob_rows = [_direction_probs(best_model, features[row]) for row in usable]
            margin, accuracy = _confidence_margin(prob_rows, actual[usable])
            best_model["margin"] = float(margin)
            best_model["prob_blend"] = 0.10
            best_model["feature_names"] = list(META_DIRECTION_FEATURES)
            direction[horizon] = best_model
            validation[horizon]["direction_brier"] = round(
                best_brier if math.isfinite(best_brier) else 0.0, 6
            )
            validation[horizon]["direction_accuracy_val"] = round(accuracy, 4)
            validation[horizon]["direction_margin"] = round(margin, 4)


    if not weights:
        raise RuntimeError("central_meta_v2 could not be trained on the val rows")

    bundle: dict[str, Any] = {
        "schema_version": META_SCHEMA_VERSION,
        "created_at_utc": _utc_now_iso(),
        "pod_order": list(META_POD_ORDER),
        "horizons": [horizon for horizon in horizons if horizon in weights],
        "regimes": list(MARKET_REGIMES),
        "weights_by_regime": weights,
        "global_weights": global_weights,
        "residual_betas_by_regime": residual_betas_by_regime,
        "global_residual_betas": global_residual_betas,
        "conformal": conformal,
        "scenario_priors": scenario_priors,
        "scenario_priors_by_conflict": {},
        "divergence_layout": DIVERGENCE_LAYOUT_VERSION,
        "direction": direction,
        "direction_features": list(META_DIRECTION_FEATURES),
        "validation": validation,
        "inner_cv": inner_cv,
        "n_val_rows": int(n_rows),
        "train_seconds": round(time.perf_counter() - started, 2),
        **dict(extra_meta or {}),
    }
    bundle["bundle_path"] = _write_bundle(bundle_path, bundle)
    return bundle


def _utc_now_iso() -> str:
    from datetime import datetime, timezone

    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def _write_bundle(bundle_path: Path | str | None, bundle: Mapping[str, Any]) -> str:
    if bundle_path is None:
        return ""
    path = Path(bundle_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "wb") as handle:
        handle.write(pickle.dumps(dict(bundle), protocol=5))
    return str(path)


def load_central_meta_bundle(
    bundle_path: Path | str | None,
) -> dict[str, Any] | None:
    """Read a meta bundle defensively (``None`` when absent/corrupt)."""

    if bundle_path is None:
        return None
    path = Path(bundle_path)
    if not path.exists():
        return None
    try:
        with open(path, "rb") as handle:
            payload = pickle.load(handle)
    except Exception:  # noqa: BLE001 - any corrupt bundle must fail open
        return None
    return payload if isinstance(payload, dict) else None


def _regime_for_pack(
    signals: Sequence[PodSignal],
    market_ctx: Mapping[str, Any] | None,
) -> tuple[str, str]:
    """Resolve active market regime code and Persian label for a tick."""

    ctx = dict(market_ctx or {})
    candidates: list[str] = []
    if ctx.get("market_regime"):
        candidates.append(str(ctx["market_regime"]))
    for signal in signals:
        if signal.pod_name == "market_regime_pod":
            if signal.regime:
                candidates.append(str(signal.regime))
            evidence = dict(signal.evidence or {})
            for key in ("regime_code", "regime", "market_regime"):
                if evidence.get(key):
                    candidates.append(str(evidence[key]))
    for signal in signals:
        if signal.regime:
            candidates.append(str(signal.regime))
    code = DEFAULT_MARKET_REGIME
    for candidate in candidates:
        if candidate in MARKET_REGIMES:
            code = candidate
            break
    return code, MARKET_REGIME_LABELS_FA.get(code, code)


def _pod_bps_index(
    signals: Sequence[PodSignal],
    horizon: str,
    tick_epoch: int | None = None,
) -> dict[str, float]:
    """Collect finite, active ``pred_bps`` values per pod for one horizon."""

    out: dict[str, float] = {}
    for signal in signals:
        if str(signal.horizon) != str(horizon):
            continue
        status = str(signal.status or "OK").upper()
        if status in ("OFFLINE", "RESERVED"):
            continue
        if is_signal_expired(signal, tick_epoch):
            continue
        value = _safe_float(signal.pred_bps, float("nan"))
        if math.isfinite(value):
            out[str(signal.pod_name)] = value
    return out


def _direction_row(
    *,
    meta_bps: float,
    pod_bps: Mapping[str, float],
    conflict: float,
    vol_scale: float,
    night: bool,
    regime_probs: Mapping[str, float],
) -> np.ndarray:
    """Build the 15-element feature vector matching ``META_DIRECTION_FEATURES``."""

    return np.asarray(
        [
            _safe_float(meta_bps, 0.0),
            _safe_float(pod_bps.get("price_anchor_pod"), 0.0),
            _safe_float(pod_bps.get("offer_microstructure_pod"), 0.0),
            _safe_float(pod_bps.get("regime_time_pod"), 0.0),
            _safe_float(pod_bps.get("cross_asset_leadlag_pod"), 0.0),
            _safe_float(pod_bps.get("bubble_pod"), 0.0),
            _safe_float(pod_bps.get("herat_pod"), 0.0),
            _safe_float(pod_bps.get("structure_global_pod"), 0.0),
            _safe_float(conflict, 0.0),
            _safe_float(vol_scale, 1.0),
            1.0 if night else 0.0,
            *[_regime_prob_for(regime_probs, code) for code in MARKET_REGIMES],
        ],
        dtype=np.float64,
    )


def _consensus_from_probs(probs: Mapping[str, float], margin: float) -> str:
    """Pick ``UP`` / ``DOWN`` / ``RANGE`` from calibrated probs & confidence margin."""

    p_up = _safe_float(probs.get("UP"), 1.0 / 3.0)
    p_down = _safe_float(probs.get("DOWN"), 1.0 / 3.0)
    p_range = _safe_float(probs.get("RANGE"), 1.0 / 3.0)
    req = max(_safe_float(margin, 0.0), 0.0)
    if p_up >= p_down and (p_up - max(p_down, p_range)) >= req:
        return "UP"
    if p_down > p_up and (p_down - max(p_up, p_range)) >= req:
        return "DOWN"
    return "RANGE"


def _rescore_scenario(
    item: ScenarioItem,
    *,
    target: float,
    probability: float,
    width_bps: float,
    origin: float,
    bubble_delta_bps: float,
) -> ScenarioItem:
    """Return a re-centered and conformal-banded ``ScenarioItem``."""

    safe_origin = max(_safe_float(origin, 1.0), 1.0)
    safe_target = max(_safe_float(target, safe_origin), 1.0)
    half_width = max(_safe_float(width_bps, META_CONFORMAL_MIN_BPS), 1.0)
    exp_bps = BPS * math.log(safe_target / safe_origin)
    p10 = safe_target * math.exp(-half_width / BPS)
    p90 = safe_target * math.exp(half_width / BPS)
    return ScenarioItem(
        scenario_id=str(item.scenario_id),
        title_fa=str(item.title_fa),
        probability=round(_safe_float(probability, 1.0 / 3.0), 6),
        direction=direction_from_bps(exp_bps),
        target_price_toman=round(safe_target, 2),
        expected_move_toman=round(safe_target - safe_origin, 2),
        expected_move_bps=round(exp_bps, 4),
        p10_price_toman=round(p10, 2),
        p90_price_toman=round(p90, 2),
        expected_bubble_delta_bps=round(_safe_float(bubble_delta_bps, 0.0), 2),
        trigger_fa=str(item.trigger_fa),
        invalidation_fa=str(item.invalidation_fa),
        rationale_fa=str(item.rationale_fa),
        support_pods=list(item.support_pods),
    )


def _preserve_scenario_targets(
    pack: HorizonScenarioPack,
    *,
    base_price: float,
    meta_price: float,
    old_anchor: float = 0.0,
    divergence_layout: str = "",
) -> list[float]:
    """Update Scenario A center without crossing ALIGNED scenario geometry.

    ``DIVERGENCE`` keeps both directional legs untouched (clipped inside
    ``[low_bound, high_bound]``) and re-centers only the ``RANGE`` slot with the
    meta price — slot 2 for ``external_led_v2`` packs and slot 0 for any legacy
    RANGE-first pack.
    """

    existing = [
        _safe_float(item.target_price_toman, base_price) for item in pack.scenarios
    ]
    while len(existing) < 3:
        existing.append(base_price)
    state = str(pack.conflict_state or "")
    low_bound = base_price * 0.965
    high_bound = base_price * 1.035
    if state.startswith("ALIGNED"):
        ref_anchor = old_anchor if old_anchor > 0.0 else base_price
        main_target = _clip(
            existing[0] + 0.35 * (meta_price - ref_anchor), low_bound, high_bound
        )
        alt_target = _clip(0.5 * (base_price + meta_price), low_bound, high_bound)
        if (state == "ALIGNED_BULL" and main_target < alt_target) or (
            state == "ALIGNED_BEAR" and main_target > alt_target
        ):
            main_target = _clip(existing[0], low_bound, high_bound)
            alt_target = _clip(existing[1], low_bound, high_bound)
    elif state.startswith("DIVERGENCE"):
        targets = [_clip(value, low_bound, high_bound) for value in existing[:3]]
        range_slot = 2 if divergence_layout == "external_led_v2" else 0
        for position, item in enumerate(pack.scenarios[:3]):
            if str(getattr(item, "direction", "RANGE")) == "RANGE":
                range_slot = position
                break
        targets[range_slot] = _clip(meta_price, low_bound, high_bound)
        return targets
    else:
        main_target = _clip(0.5 * (base_price + meta_price), low_bound, high_bound)
        alt_target = existing[1]
    risk_target = existing[2]
    return [main_target, alt_target, risk_target]


def _calibrated_pack_probabilities(
    pack: HorizonScenarioPack,
    probs: Mapping[str, float],
    *,
    prob_blend: float = 0.10,
    scenario_prior: Sequence[float] | None = None,
    conflict_prior: Sequence[float] | None = None,
) -> list[float]:
    """Calibrated scenario probabilities preserving ``p_main >= p_alt >= p_risk``."""

    _ = (prob_blend, scenario_prior)
    has_conflict_prior = (
        conflict_prior is not None
        and len(conflict_prior) >= 3
        and all(math.isfinite(_safe_float(v, float("nan"))) for v in conflict_prior[:3])
    )
    if has_conflict_prior and conflict_prior is not None:
        raw = [max(_safe_float(conflict_prior[i], 1.0 / 3.0), 1e-4) for i in range(3)]
    else:
        raw = [
            max(_safe_float(item.probability, 1.0 / 3.0), 1e-4)
            for item in pack.scenarios[:3]
        ]
    while len(raw) < 3:
        raw.append(1.0 / 3.0)
    dirs = [str(getattr(item, "direction", "RANGE")) for item in pack.scenarios[:3]]
    p_up = _safe_float(probs.get("UP"), float("nan"))
    p_dn = _safe_float(probs.get("DOWN"), float("nan"))
    if (
        math.isfinite(p_up)
        and math.isfinite(p_dn)
        and (p_up + p_dn) > 1e-6
        and "UP" in dirs
        and "DOWN" in dirs
    ):
        up_idx = dirs.index("UP")
        dn_idx = dirs.index("DOWN")
        pair_sum = raw[up_idx] + raw[dn_idx]
        emp_up_share = raw[up_idx] / max(pair_sum, 1e-9)
        dir_up_share = p_up / (p_up + p_dn)
        new_up_share = 0.96 * emp_up_share + 0.04 * dir_up_share
        raw[up_idx] = max(pair_sum * new_up_share, 1e-4)
        raw[dn_idx] = max(pair_sum * (1.0 - new_up_share), 1e-4)
    p0 = max(raw[0], 1e-4)
    p1 = min(max(raw[1], 1e-4), p0)
    p2 = min(max(raw[2], 1e-4), p1)
    return normalize_probabilities([p0, p1, p2])


def apply_central_meta_v2(
    tick_epoch: int,
    signals: Sequence[PodSignal],
    packs: Sequence[HorizonScenarioPack],
    market_ctx: Mapping[str, Any] | None = None,
    *,
    meta_bundle: Mapping[str, Any] | None = None,
) -> list[HorizonScenarioPack]:
    """Enrich Layer-1 packs with the learned regime-gated meta-router.

    Fails open: with ``meta_bundle is None`` the incoming packs come back
    completely unchanged.
    """

    if not meta_bundle or not meta_bundle.get("weights_by_regime"):
        return list(packs)
    weights_table = meta_bundle.get("weights_by_regime") or {}
    global_table = meta_bundle.get("global_weights") or {}
    betas_table = meta_bundle.get("residual_betas_by_regime") or {}
    global_betas_table = meta_bundle.get("global_residual_betas") or {}
    conformal = meta_bundle.get("conformal") or {}
    scenario_priors_table = meta_bundle.get("scenario_priors") or {}
    conflict_priors_table = meta_bundle.get("scenario_priors_by_conflict") or {}
    direction_table = meta_bundle.get("direction") or {}
    regime_code, regime_fa = _regime_for_pack(signals, market_ctx)
    ctx = dict(market_ctx or {})
    out: list[HorizonScenarioPack] = []
    for pack in packs:
        horizon = str(pack.horizon)
        horizon_weights = weights_table.get(horizon) or {}
        weights = horizon_weights.get(regime_code) or global_table.get(horizon) or {}
        betas = (
            (betas_table.get(horizon) or {}).get(regime_code)
            or global_betas_table.get(horizon)
            or {}
        )
        pod_bps = _pod_bps_index(signals, horizon, tick_epoch=tick_epoch)
        origin = _safe_float(pack.origin_abshodeh_toman)
        anchor_price = _safe_float(pack.anchor_price_toman)
        base = origin if origin > 0.0 else max(anchor_price, 1.0)
        if betas and "price_anchor_pod" in pod_bps:
            spec_terms = {
                name: max(0.0, _safe_float(betas.get(name), 0.0))
                for name in META_POD_ORDER[1:]
                if name in pod_bps
            }
            spec_sum = float(sum(spec_terms.values()))
            if spec_sum > 1.0:
                spec_terms = {name: val / spec_sum for name, val in spec_terms.items()}
                spec_sum = 1.0
            anchor_share = max(0.0, 1.0 - spec_sum)
            meta_bps = anchor_share * float(pod_bps["price_anchor_pod"]) + sum(
                weight * float(pod_bps[name]) for name, weight in spec_terms.items()
            )
            learned = {
                "price_anchor_pod": round(anchor_share, 6),
                **{name: round(val, 6) for name, val in spec_terms.items()},
            }
        else:
            available = {
                name: value
                for name, value in pod_bps.items()
                if name in weights and float(weights.get(name, 0.0)) > 1e-9
            }
            total_weight = float(sum(float(weights[name]) for name in available))
            if total_weight <= 0.0:
                # Every weighted pod (e.g. an expired anchor) was excluded: emit
                # a neutral zero tilt and never report fake weights for pods that
                # did not actually contribute.
                meta_bps = 0.0
                learned = {}
            else:
                meta_bps = (
                    float(
                        sum(
                            float(weights[name]) * value
                            for name, value in available.items()
                        )
                    )
                    / total_weight
                )
                learned = {
                    name: round(float(weights[name]) / total_weight, 6)
                    for name in weights
                    if name in available
                }
        overlay_bps = _clip(
            _safe_float((ctx.get("xau_cloud_overlay_bps") or {}).get(horizon), 0.0),
            -20.0,
            20.0,
        )
        meta_bps = meta_bps + overlay_bps
        meta_price = _clip(base * math.exp(meta_bps / BPS), base * 0.965, base * 1.035)
        band = conformal.get(horizon) or {}
        horizon_floor = max(
            META_HORIZON_WIDTH_FLOORS_BPS.get(horizon, 32.0), META_CONFORMAL_MIN_BPS
        )
        news_shock = _clip(_safe_float(ctx.get("news_shock_multiplier"), 1.0), 1.0, 1.22)
        horizon_shock = 1.0 + (news_shock - 1.0) * (0.55 if horizon == "240m" else 1.0)
        width = _clip(
            _safe_float(
                (band.get("by_regime") or {}).get(regime_code) or band.get("global_q80"),
                horizon_floor,
            )
            * horizon_shock,
            horizon_floor,
            META_CONFORMAL_MAX_BPS,
        )
        targets = _preserve_scenario_targets(
            pack,
            base_price=base,
            meta_price=meta_price,
            old_anchor=anchor_price,
            divergence_layout=str(meta_bundle.get("divergence_layout") or ""),
        )

        model = direction_table.get(horizon) or {}
        feature_row = _direction_row(
            meta_bps=meta_bps,
            pod_bps=pod_bps,
            conflict=_safe_float(pack.conflict_score),
            vol_scale=_safe_float(ctx.get("vol_scale"), 1.0),
            night=bool(pack.crosses_overnight),
            regime_probs=dict(ctx.get("regime_probabilities") or {}),
        )
        if model:
            probs = _direction_probs(model, feature_row)
        else:
            probs = {"UP": 1.0 / 3.0, "DOWN": 1.0 / 3.0, "RANGE": 1.0 / 3.0}
        _ = _safe_float(model.get("margin"), 0.0)
        prob_blend = _safe_float(model.get("prob_blend"), 0.10)
        layer1_dir = str(pack.consensus_direction or "RANGE")
        if layer1_dir in ("UP", "DOWN"):
            if (
                str(pack.conflict_state or "").startswith("DIVERGENCE")
                and abs(meta_bps) < 4.0
            ):
                consensus = "RANGE"
            else:
                consensus = layer1_dir
        else:
            consensus = "RANGE"
        conflict_group = _conflict_group(str(pack.conflict_state or ""))
        conflict_prior = (conflict_priors_table.get(horizon) or {}).get(conflict_group)
        if (
            conflict_group == "DIVERGENCE"
            and meta_bundle.get("divergence_layout") != DIVERGENCE_LAYOUT_VERSION
        ):
            # Legacy ``.pkl`` bundles store RANGE-first DIVERGENCE priors; the
            # empirical ``external_led_v2`` ordering must win immediately, with
            # no retraining required.
            conflict_prior = CONFLICT_PRIOR_PROBS["DIVERGENCE"]
        probability_values = _calibrated_pack_probabilities(
            pack,
            probs,
            prob_blend=prob_blend,
            scenario_prior=scenario_priors_table.get(horizon),
            conflict_prior=conflict_prior,
        )

        scenarios: list[ScenarioItem] = []
        width_scales = (1.0, 1.15, 1.30)
        for position, item in enumerate(pack.scenarios):
            target = targets[position % 3]
            # Each scenario keeps its own Layer-1 bubble *delta*; mixing the
            # bubble *level* (``start_bubble_bps + 0.5 * meta_bps``) into all
            # three slots erased the per-scenario differentiation.
            item_bubble_delta = _safe_float(
                getattr(item, "expected_bubble_delta_bps", 0.0), 0.0
            )
            scenarios.append(
                _rescore_scenario(
                    item,
                    target=target,
                    probability=probability_values[position % 3],
                    width_bps=width * width_scales[position % 3],
                    origin=origin if origin > 0.0 else base,
                    bubble_delta_bps=item_bubble_delta,
                )
            )
        pack.scenarios = scenarios
        pack.anchor_price_toman = round(meta_price, 2)
        pack.consensus_direction = consensus
        pack.market_regime = regime_code
        pack.market_regime_fa = regime_fa
        pack.meta_model_version = "central_meta_v2"
        pack.learned_pod_weights = dict(learned)
        out.append(pack)
    return out

