"""Model harness for the bubble pattern lab: Step 1 tabular/rocket and Step 2 CPU AI.

Every model is trained per purged walk-forward fold with the same contract:

* features/targets of ``train_idx`` (and ``val_idx``) only,
* predictions on ``eval_idx`` only,
* one uniform residual-Gaussian transition scorer (``sigma`` measured on
  ``val_idx``, never on ``eval_idx``) so ``transition_brier`` is comparable
  across LightGBM, Rocket, Granite TTM-r2 and TabICL.

The evaluator reports ``all`` and ``nonoverlapping`` OOS masks plus the
``intraday`` / ``overnight`` split of the ``all`` mask.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import math
import os
from pathlib import Path
import time
from typing import Any, Callable, Iterable, Sequence

import numpy as np

from core.market_intelligence.bubble_lab_calendar import (
    BAR_SECONDS,
    HorizonLabels,
    WalkForwardFold,
    horizon_step_index,
    nonoverlapping_indices,
    transition_codes,
    transition_probabilities_gaussian,
)
from core.market_intelligence.bubble_lab_tape import (
    LabBarDataset,
    TARGET_SUBMARKET,
)
from core.market_intelligence.bubble_lab_patterns import ensure_numpy_aliases

# ``numba`` (pulled in by ``aeon``/``stumpy``) needs a handful of removed NumPy
# aliases to import at all in this interpreter; install them before any
# optional dependency is touched.
ensure_numpy_aliases()

STEP1_MODELS: tuple[str, ...] = (
    "past_state",
    "lgbm_quote_spreads",
    "lgbm_spreads_plus_patterns",
    "aeon_multirocket_offers",
    "hybrid_lgbm_multirocket",
)
STEP2_MODELS: tuple[str, ...] = ("granite_ttm_finetuned", "tabicl_zero_shot")
ALL_MODELS: tuple[str, ...] = STEP1_MODELS + STEP2_MODELS

NAN_BPS = float("nan")


def _default_hf_home() -> str | None:
    candidate = os.environ.get("BUBBLE_LAB_HF_HOME") or os.environ.get("HF_HOME")
    if candidate:
        return candidate
    pre_cached = (
        "/srv/trading-bot/market-data/research-models/bubble-pattern-lab/hf-cache"
    )
    return pre_cached if os.path.isdir(pre_cached) else None


def configure_hf_home() -> None:
    """Point ``HF_HOME`` at the pre-cached lab cache when it exists on disk."""

    home = _default_hf_home()
    if home:
        os.environ.setdefault("HF_HOME", home)
        os.environ.setdefault("TRANSFORMERS_OFFLINE", "1")


def resolve_cached_tabicl_checkpoint() -> str | None:
    """Local path of the pre-cached TabICL regressor checkpoint (if present)."""

    home = _default_hf_home()
    if not home:
        return None
    pattern = "hub/models--jingang--TabICL/snapshots/*/*.ckpt"
    matches = sorted(Path(home).glob(pattern))
    return str(matches[-1]) if matches else None


@dataclass
class ModelPrediction:
    """One model's ``eval_idx`` prediction for one horizon and one fold."""

    model: str
    horizon: str
    fold_index: int
    eval_idx: np.ndarray
    pred_change_bps: np.ndarray
    prob_transitions: np.ndarray
    sigma_bps: float
    train_seconds: float
    inference_seconds: float
    notes: dict[str, Any] = field(default_factory=dict)


def _sigma_from_residuals(values: np.ndarray) -> float:
    data = np.asarray(values, dtype=np.float64)
    data = data[np.isfinite(data)]
    if data.size < 5:
        return 10.0
    scale = float(data.std(ddof=1))
    return max(scale, 1e-3)


def pack_prediction(
    *,
    model: str,
    horizon: str,
    fold: WalkForwardFold,
    labels: HorizonLabels,
    eval_idx: np.ndarray,
    pred_change_bps: np.ndarray,
    sigma_bps: float,
    train_seconds: float,
    inference_seconds: float,
    empirical_probabilities: np.ndarray | None = None,
    notes: dict[str, Any] | None = None,
) -> ModelPrediction:
    """Attach either empirical or residual-Gaussian transition probabilities."""

    eval_idx = np.asarray(eval_idx, dtype=np.int64)
    pred = np.asarray(pred_change_bps, dtype=np.float64)
    start = np.full(eval_idx.size, np.nan)
    valid = labels.maturity_epoch[eval_idx] >= 0
    start[valid] = np.nan_to_num(
        np.asarray(labels.target_final_bps, dtype=np.float64)[eval_idx][valid]
        - np.asarray(labels.target_change_bps, dtype=np.float64)[eval_idx][valid],
        nan=0.0,
    )
    if empirical_probabilities is not None:
        prob = np.asarray(empirical_probabilities, dtype=np.float64)
    else:
        prob = transition_probabilities_gaussian(
            start, pred, float(sigma_bps), float(labels.threshold_bps)
        )
    return ModelPrediction(
        model=model,
        horizon=horizon,
        fold_index=int(fold.fold_index),
        eval_idx=eval_idx,
        pred_change_bps=pred,
        prob_transitions=prob,
        sigma_bps=float(sigma_bps),
        train_seconds=float(train_seconds),
        inference_seconds=float(inference_seconds),
        notes=dict(notes or {}),
    )


TRANSITION_INDEX: dict[str, int] = {
    name: code
    for code, name in enumerate(
        (
            "STABLE",
            "MORE_NEGATIVE",
            "MORE_POSITIVE",
            "TOWARD_PARITY",
            "ENTER_POSITIVE",
            "ENTER_NEGATIVE",
        )
    )
}


def _sign_probability(prob: np.ndarray, start_bps: np.ndarray) -> np.ndarray:
    """Zone-aware probability that the final bubble ends strictly positive."""

    st = TRANSITION_INDEX
    start = np.asarray(start_bps, dtype=np.float64)
    out = np.zeros(prob.shape[0], dtype=np.float64)
    pos = start > 10.0
    neg = start < -10.0
    near = ~pos & ~neg
    if np.any(pos):
        out[pos] = (
            prob[pos, st["MORE_POSITIVE"]]
            + prob[pos, st["STABLE"]]
            + prob[pos, st["TOWARD_PARITY"]]
        )
    if np.any(neg):
        out[neg] = prob[neg, st["ENTER_POSITIVE"]]
    if np.any(near):
        out[near] = prob[near, st["ENTER_POSITIVE"]] + 0.5 * prob[near, st["STABLE"]]
    return np.clip(out, 0.0, 1.0)


def _metrics_block(
    actual: np.ndarray,
    predicted: np.ndarray,
    prob: np.ndarray,
    transition_targets: np.ndarray,
    threshold_bps: float,
    start_bps: np.ndarray,
) -> dict[str, Any]:
    rows = np.isfinite(actual) & np.isfinite(predicted) & np.isfinite(start_bps)
    actual = actual[rows]
    predicted = predicted[rows]
    prob = prob[rows]
    start = start_bps[rows]
    transition_targets = transition_targets[rows]
    n = int(actual.size)
    if n == 0:
        return {
            "n": 0,
            "mae_bps": NAN_BPS,
            "median_ae_bps": NAN_BPS,
            "zero_change_mae_bps": NAN_BPS,
            "skill_pct": NAN_BPS,
            "directional_accuracy": NAN_BPS,
            "directional_move_count": 0,
            "transition_brier": NAN_BPS,
            "exact_sign_brier": NAN_BPS,
        }
    error = np.abs(actual - predicted)
    mae = float(error.mean())
    zero_mae = float(np.abs(actual).mean())
    directional_rows = np.abs(actual) >= float(threshold_bps)
    if np.any(directional_rows):
        accuracy = float(
            np.mean(
                np.sign(predicted[directional_rows]) == np.sign(actual[directional_rows])
            )
        )
    else:
        accuracy = NAN_BPS
    brier_rows = transition_targets >= 0
    if np.any(brier_rows):
        onehot = np.zeros((int(brier_rows.sum()), prob.shape[1]), dtype=np.float64)
        onehot[np.arange(onehot.shape[0]), transition_targets[brier_rows]] = 1.0
        transition_brier = float(
            np.mean(np.sum((prob[brier_rows] - onehot) ** 2, axis=1))
        )
    else:
        transition_brier = NAN_BPS
    p_positive = _sign_probability(prob, start)
    sign_target = ((start + actual) > 0.0).astype(np.float64)
    exact_sign_brier = float(np.mean((p_positive - sign_target) ** 2))
    return {
        "n": n,
        "mae_bps": mae,
        "median_ae_bps": float(np.median(error)),
        "zero_change_mae_bps": zero_mae,
        "skill_pct": float(100.0 * (1.0 - mae / zero_mae)) if zero_mae > 0 else NAN_BPS,
        "directional_accuracy": accuracy,
        "directional_move_count": int(np.count_nonzero(directional_rows)),
        "transition_brier": transition_brier,
        "exact_sign_brier": exact_sign_brier,
    }



def evaluate_model(
    dataset: LabBarDataset,
    labels: HorizonLabels,
    folds: Sequence[WalkForwardFold],
    predictions: Sequence[ModelPrediction],
    *,
    model: str | None = None,
) -> dict[str, Any]:
    """Aggregate one model's fold predictions into every evaluation slice."""

    target = np.asarray(labels.target_change_bps, dtype=np.float64)
    final = np.asarray(labels.target_final_bps, dtype=np.float64)
    start = final - target
    transition_target = transition_codes(start, target, float(labels.threshold_bps))
    overnight = np.asarray(labels.crosses_overnight, dtype=bool)
    buckets: dict[str, list[np.ndarray]] = {
        key: [] for key in (
            "actual", "pred", "prob", "transition", "start",
            "nonov_actual", "nonov_pred", "nonov_prob", "nonov_transition",
            "nonov_start", "intraday",
        )
    }
    total_train = 0.0
    total_inference = 0.0
    total_rows = 0
    for prediction in predictions:
        if model is not None and prediction.model != model:
            continue
        eval_idx = np.asarray(prediction.eval_idx, dtype=np.int64)
        if eval_idx.size == 0:
            continue
        predicted = np.asarray(prediction.pred_change_bps, dtype=np.float64)
        prob = np.asarray(prediction.prob_transitions, dtype=np.float64)
        nonov_rows = nonoverlapping_indices(
            dataset.bar_end_epoch, labels.target_epoch, eval_idx
        )
        position = {int(row): index for index, row in enumerate(eval_idx.tolist())}
        keep = np.asarray(
            [position[int(row)] for row in nonov_rows.tolist() if int(row) in position],
            dtype=np.int64,
        )
        buckets["actual"].append(target[eval_idx])
        buckets["pred"].append(predicted)
        buckets["prob"].append(prob)
        buckets["transition"].append(transition_target[eval_idx])
        buckets["start"].append(start[eval_idx])
        buckets["intraday"].append(~overnight[eval_idx])
        if keep.size:
            buckets["nonov_actual"].append(target[eval_idx][keep])
            buckets["nonov_pred"].append(predicted[keep])
            buckets["nonov_prob"].append(prob[keep])
            buckets["nonov_transition"].append(transition_target[eval_idx][keep])
            buckets["nonov_start"].append(start[eval_idx][keep])
        total_train += float(prediction.train_seconds)
        total_inference += float(prediction.inference_seconds)
        total_rows += int(eval_idx.size)
    if not buckets["actual"]:
        return {"model": model, "horizon": labels.horizon, "folds": 0}
    actual = np.concatenate(buckets["actual"])
    predicted = np.concatenate(buckets["pred"])
    prob = np.concatenate(buckets["prob"])
    transition_target_all = np.concatenate(buckets["transition"])
    start_all = np.concatenate(buckets["start"])
    intraday = np.concatenate(buckets["intraday"])
    threshold = float(labels.threshold_bps)
    overall = _metrics_block(
        actual, predicted, prob, transition_target_all, threshold, start_all
    )
    intraday_metrics = _metrics_block(
        actual[intraday],
        predicted[intraday],
        prob[intraday],
        transition_target_all[intraday],
        threshold,
        start_all[intraday],
    )
    overnight_metrics = _metrics_block(
        actual[~intraday],
        predicted[~intraday],
        prob[~intraday],
        transition_target_all[~intraday],
        threshold,
        start_all[~intraday],
    )
    if buckets["nonov_actual"]:
        nonov = _metrics_block(
            np.concatenate(buckets["nonov_actual"]),
            np.concatenate(buckets["nonov_pred"]),
            np.concatenate(buckets["nonov_prob"]),
            np.concatenate(buckets["nonov_transition"]),
            threshold,
            np.concatenate(buckets["nonov_start"]),
        )
    else:
        nonov = _metrics_block(
            np.empty(0), np.empty(0), np.zeros((0, 6)), np.empty(0), threshold,
            np.empty(0),
        )
    return {
        "model": model or predictions[0].model,
        "horizon": labels.horizon,
        "folds": len(predictions),
        "all": overall,
        "nonoverlapping": nonov,
        "intraday": intraday_metrics,
        "overnight": overnight_metrics,
        "train_seconds": round(total_train, 3),
        "inference_ms_per_bar": round(1e3 * total_inference / total_rows, 4)
        if total_rows
        else NAN_BPS,
        "sigma_bps": float(np.mean([p.sigma_bps for p in predictions]))
        if predictions
        else NAN_BPS,
    }



def design_matrix(
    dataset: LabBarDataset,
    names: Sequence[str],
    labels: HorizonLabels,
    extra: np.ndarray | None = None,
) -> np.ndarray:
    """``crosses_overnight`` + named lab columns (+ optional pattern block)."""

    blocks = [
        dataset.matrix(tuple(names)),
        np.asarray(labels.crosses_overnight, dtype=np.float32)[:, None],
    ]
    if extra is not None:
        blocks.append(np.asarray(extra, dtype=np.float32))
    return np.nan_to_num(
        np.column_stack(blocks).astype(np.float32), nan=0.0, posinf=0.0, neginf=0.0
    )


def _clean_rows(*arrays: np.ndarray) -> np.ndarray:
    mask = np.ones(arrays[0].shape[0], dtype=bool)
    for values in arrays:
        mask &= np.isfinite(values)
    return mask


def past_state_predictions(
    dataset: LabBarDataset,
    labels: HorizonLabels,
    fold: WalkForwardFold,
) -> ModelPrediction:
    """Empirical ``(start_zone, crosses_overnight)`` mean change and transitions."""

    started = time.perf_counter()
    target = np.asarray(labels.target_change_bps, dtype=np.float64)
    zone = np.asarray(labels.start_zone, dtype=object)
    overnight = np.asarray(labels.crosses_overnight, dtype=bool)
    transitions = transition_codes(
        np.asarray(labels.target_final_bps, dtype=np.float64) - target,
        target,
        float(labels.threshold_bps),
    )
    fit_rows = np.union1d(fold.train_idx, fold.val_idx)
    fit_rows = fit_rows[np.isfinite(target[fit_rows])]
    global_mean = float(np.mean(target[fit_rows])) if fit_rows.size else 0.0
    global_counts = np.ones(6, dtype=np.float64)
    if fit_rows.size:
        valid = transitions[fit_rows] >= 0
        if np.any(valid):
            global_counts = np.bincount(
                transitions[fit_rows][valid], minlength=6
            ).astype(np.float64) + 1.0
    global_prob = global_counts / global_counts.sum()
    group_mean: dict[tuple[str, bool], float] = {}
    group_prob: dict[tuple[str, bool], np.ndarray] = {}
    for key in {(str(z), bool(o)) for z, o in zip(zone[fit_rows], overnight[fit_rows])}:
        rows = fit_rows[(zone[fit_rows] == key[0]) & (overnight[fit_rows] == key[1])]
        rows = rows[np.isfinite(target[rows])]
        if rows.size == 0:
            continue
        group_mean[key] = float(np.mean(target[rows]))
        valid = transitions[rows] >= 0
        counts = np.ones(6, dtype=np.float64)
        if np.any(valid):
            counts += np.bincount(transitions[rows][valid], minlength=6)
        group_prob[key] = counts / counts.sum()
    eval_idx = fold.eval_idx
    pred = np.full(eval_idx.size, global_mean, dtype=np.float64)
    prob = np.tile(global_prob, (eval_idx.size, 1))
    for position, row in enumerate(eval_idx.tolist()):
        key = (str(zone[row]), bool(overnight[row]))
        if key in group_mean:
            pred[position] = group_mean[key]
            prob[position] = group_prob[key]
    sigma_rows = fold.val_idx if fold.val_idx.size else fold.train_idx
    sigma_rows = sigma_rows[np.isfinite(target[sigma_rows])]
    if sigma_rows.size:
        sigma_predictions = np.asarray(
            [group_mean.get((str(zone[row]), bool(overnight[row])), global_mean)
             for row in sigma_rows.tolist()],
            dtype=np.float64,
        )
        sigma = _sigma_from_residuals(target[sigma_rows] - sigma_predictions)
    else:
        sigma = 10.0
    elapsed = time.perf_counter() - started
    return pack_prediction(
        model="past_state",
        horizon=labels.horizon,
        fold=fold,
        labels=labels,
        eval_idx=eval_idx,
        pred_change_bps=pred,
        sigma_bps=sigma,
        train_seconds=elapsed,
        inference_seconds=elapsed * 0.05,
        empirical_probabilities=prob,
        notes={"groups": len(group_mean)},
    )


def fit_lightgbm(
    X_train: np.ndarray,
    y_train: np.ndarray,
    *,
    seed: int = 0,
    n_jobs: int = 12,
    n_estimators: int = 300,
) -> Any:
    """Regularized Huber LightGBM regressor (CPU)."""

    import lightgbm as lgb

    model = lgb.LGBMRegressor(
        objective="huber",
        n_estimators=int(n_estimators),
        learning_rate=0.05,
        num_leaves=15,
        max_depth=5,
        min_child_samples=20,
        subsample=0.8,
        subsample_freq=1,
        colsample_bytree=0.8,
        reg_lambda=1.0,
        random_state=int(seed),
        n_jobs=int(n_jobs),
        verbose=-1,
    )
    model.fit(X_train, y_train)
    return model



def _fit_and_predict_lgbm(
    design: np.ndarray,
    target: np.ndarray,
    fold: WalkForwardFold,
    *,
    seed: int,
    n_jobs: int,
    n_estimators: int = 300,
) -> tuple[np.ndarray, np.ndarray, float, dict[str, float]]:
    """Fit on ``train_idx``, measure ``sigma`` on ``val_idx``, predict ``eval_idx``."""

    started = time.perf_counter()
    train_rows = fold.train_idx[_clean_rows(target[fold.train_idx])]
    model = fit_lightgbm(
        design[train_rows],
        target[train_rows],
        seed=seed,
        n_jobs=n_jobs,
        n_estimators=n_estimators,
    )
    train_seconds = time.perf_counter() - started
    sigma_rows = fold.val_idx[_clean_rows(target[fold.val_idx])]
    if sigma_rows.size >= 5:
        residuals = target[sigma_rows] - model.predict(design[sigma_rows])
    elif train_rows.size >= 5:
        residuals = target[train_rows] - model.predict(design[train_rows])
    else:
        residuals = np.empty(0)
    sigma = _sigma_from_residuals(residuals)
    inference_started = time.perf_counter()
    prediction = model.predict(design[fold.eval_idx])
    inference_seconds = time.perf_counter() - inference_started
    return (
        np.asarray(prediction, dtype=np.float64),
        np.empty(0),
        sigma,
        {"train_seconds": train_seconds, "inference_seconds": inference_seconds},
    )


def lgbm_predictions(
    dataset: LabBarDataset,
    labels: HorizonLabels,
    fold: WalkForwardFold,
    *,
    model_name: str = "lgbm_quote_spreads",
    pattern_features: np.ndarray | None = None,
    seed: int = 0,
    n_jobs: int = 12,
    n_estimators: int = 300,
) -> ModelPrediction:
    """LightGBM on quote spreads (optionally plus intrabar + pattern columns)."""

    quote_design = design_matrix(dataset, dataset.quote_feature_names, labels)
    if pattern_features is None:
        design = quote_design
        extra = np.empty((0, 0))
    else:
        intrabar = dataset.matrix(dataset.intrabar_feature_names)
        extra = np.hstack([intrabar, np.asarray(pattern_features, dtype=np.float32)])
        design = np.hstack(
            [
                quote_design,
                np.nan_to_num(extra, nan=0.0, posinf=0.0, neginf=0.0),
            ]
        ).astype(np.float32)
    target = np.asarray(labels.target_change_bps, dtype=np.float64)
    started = time.perf_counter()
    prediction, _, sigma, timings = _fit_and_predict_lgbm(
        design, target, fold, seed=seed, n_jobs=n_jobs, n_estimators=n_estimators
    )
    return pack_prediction(
        model=model_name,
        horizon=labels.horizon,
        fold=fold,
        labels=labels,
        eval_idx=fold.eval_idx,
        pred_change_bps=prediction,
        sigma_bps=sigma,
        train_seconds=timings["train_seconds"],
        inference_seconds=timings["inference_seconds"],
        notes={"features": int(design.shape[1])},
    )



def rocket_transformer(
    kind: str = "minirocket",
    *,
    n_kernels: int = 2_016,
    n_jobs: int = 12,
    seed: int = 0,
) -> Any:
    """Construct an aeon Rocket transformer (1.6.0 ``n_kernels`` signature)."""

    from aeon.transformations.collection.convolution_based import (
        MiniRocket,
        MultiRocket,
    )

    name = kind.lower()
    if name == "multirocket":
        return MultiRocket(n_kernels=int(n_kernels), n_jobs=int(n_jobs), random_state=int(seed))
    return MiniRocket(n_kernels=int(n_kernels), n_jobs=int(n_jobs), random_state=int(seed))


def _rocket_block(
    train: np.ndarray,
    others: Sequence[np.ndarray],
    *,
    kind: str,
    n_kernels: int,
    n_jobs: int,
    seed: int,
) -> tuple[np.ndarray, list[np.ndarray], str]:
    transformer = rocket_transformer(
        kind, n_kernels=n_kernels, n_jobs=n_jobs, seed=seed
    )
    fitted = transformer.fit_transform(np.asarray(train, dtype=np.float32))
    outputs = [
        transformer.transform(np.asarray(values, dtype=np.float32))
        for values in others
    ]
    return np.asarray(fitted, dtype=np.float32), outputs, kind


def rocket_projection_for_rows(
    dataset: LabBarDataset,
    train_rows: np.ndarray,
    *,
    kind: str = "minirocket",
    n_kernels: int = 504,
    n_jobs: int = 12,
    seed: int = 0,
    max_train: int = 6_000,
) -> np.ndarray:
    """Fit Rocket once on ``train_rows`` and project all bars causally."""

    rows = np.asarray(train_rows, dtype=np.int64)
    if rows.size > max_train:
        rows = rows[-max_train:]
    offer_tr = rocket_transformer(
        kind, n_kernels=n_kernels, n_jobs=n_jobs, seed=seed
    )
    offer_tr.fit(np.asarray(dataset.offer_seq_tensor[rows], dtype=np.float32))
    offer_all = np.asarray(
        offer_tr.transform(np.asarray(dataset.offer_seq_tensor, dtype=np.float32)),
        dtype=np.float32,
    )
    bar_tr = rocket_transformer(
        kind, n_kernels=n_kernels, n_jobs=n_jobs, seed=seed + 1
    )
    bar_tr.fit(np.asarray(dataset.bar_seq_tensor[rows], dtype=np.float32))
    bar_all = np.asarray(
        bar_tr.transform(np.asarray(dataset.bar_seq_tensor, dtype=np.float32)),
        dtype=np.float32,
    )
    return np.hstack([offer_all, bar_all]).astype(np.float32, copy=False)


def rocket_features_for_fold(
    dataset: LabBarDataset,
    fold: WalkForwardFold,
    *,
    kind: str = "minirocket",
    n_kernels: int = 2_016,
    n_jobs: int = 12,
    seed: int = 0,
    max_train: int = 6_000,
) -> dict[str, np.ndarray]:
    """Rocket features fitted on ``train_idx`` for train/val/eval rows."""

    train_rows = np.asarray(fold.train_idx, dtype=np.int64)
    if train_rows.size > max_train:
        train_rows = train_rows[-max_train:]
    val_rows = np.asarray(fold.val_idx, dtype=np.int64)
    eval_rows = np.asarray(fold.eval_idx, dtype=np.int64)
    offer_train = dataset.offer_seq_tensor[train_rows]
    bar_train = dataset.bar_seq_tensor[train_rows]
    offer_blocks, offer_others, kind_used = _rocket_block(
        offer_train,
        [dataset.offer_seq_tensor[val_rows], dataset.offer_seq_tensor[eval_rows]],
        kind=kind,
        n_kernels=n_kernels,
        n_jobs=n_jobs,
        seed=seed,
    )
    bar_blocks, bar_others, _ = _rocket_block(
        bar_train,
        [dataset.bar_seq_tensor[val_rows], dataset.bar_seq_tensor[eval_rows]],
        kind=kind,
        n_kernels=n_kernels,
        n_jobs=n_jobs,
        seed=seed + 1,
    )
    return {
        "train": np.hstack([offer_blocks, bar_blocks]),
        "val": np.hstack([offer_others[0], bar_others[0]]),
        "eval": np.hstack([offer_others[1], bar_others[1]]),
        "kind": np.asarray([kind_used]),
    }


def rocket_predictions(
    dataset: LabBarDataset,
    labels: HorizonLabels,
    fold: WalkForwardFold,
    *,
    kind: str = "minirocket",
    n_kernels: int = 2_016,
    n_jobs: int = 12,
    seed: int = 0,
    max_train: int = 6_000,
    features: dict[str, np.ndarray] | None = None,
) -> tuple[ModelPrediction, np.ndarray]:
    """Rocket features on the two sequence tensors + regularized RidgeCV."""

    from sklearn.linear_model import RidgeCV

    target = np.asarray(labels.target_change_bps, dtype=np.float64)
    started = time.perf_counter()
    if features is None:
        features = rocket_features_for_fold(
            dataset,
            fold,
            kind=kind,
            n_kernels=n_kernels,
            n_jobs=n_jobs,
            seed=seed,
            max_train=max_train,
        )
    feature_seconds = time.perf_counter() - started
    train_rows = np.asarray(fold.train_idx, dtype=np.int64)[- (
        features["train"].shape[0]
    ) :]
    valid = np.isfinite(target[train_rows])
    train_rows = train_rows[valid]
    train_matrix = features["train"][valid]
    fit_started = time.perf_counter()
    model = RidgeCV(alphas=(0.1, 1.0, 10.0, 100.0))
    model.fit(train_matrix, target[train_rows])
    train_seconds = feature_seconds + (time.perf_counter() - fit_started)
    sigma_rows = np.asarray(fold.val_idx, dtype=np.int64)
    sigma_valid = np.isfinite(target[sigma_rows])
    if np.any(sigma_valid):
        residuals = target[sigma_rows][sigma_valid] - model.predict(
            features["val"][sigma_valid]
        )
    else:
        residuals = target[train_rows] - model.predict(train_matrix)
    sigma = _sigma_from_residuals(residuals)
    inference_started = time.perf_counter()
    prediction = model.predict(features["eval"])
    inference_seconds = time.perf_counter() - inference_started
    packed = pack_prediction(
        model="aeon_multirocket_offers",
        horizon=labels.horizon,
        fold=fold,
        labels=labels,
        eval_idx=fold.eval_idx,
        pred_change_bps=np.asarray(prediction, dtype=np.float64),
        sigma_bps=sigma,
        train_seconds=train_seconds,
        inference_seconds=inference_seconds,
        notes={
            "rocket": str(kind),
            "n_kernels": int(n_kernels),
            "features": int(features["train"].shape[1]),
            "alpha": float(model.alpha_),
        },
    )
    return packed, np.asarray(prediction, dtype=np.float64)



def hybrid_predictions(
    dataset: LabBarDataset,
    labels: HorizonLabels,
    fold: WalkForwardFold,
    *,
    rocket_features: dict[str, np.ndarray],
    pattern_features: np.ndarray | None = None,
    seed: int = 0,
    n_jobs: int = 12,
) -> ModelPrediction:
    """LightGBM over quote/intrabar/pattern columns plus the Rocket meta-feature."""

    from sklearn.linear_model import Ridge, RidgeCV

    target = np.asarray(labels.target_change_bps, dtype=np.float64)
    started = time.perf_counter()
    train_rows = np.asarray(fold.train_idx, dtype=np.int64)[
        -rocket_features["train"].shape[0] :
    ]
    valid = np.isfinite(target[train_rows])
    train_rows = train_rows[valid]
    train_rocket = rocket_features["train"][valid]
    ridge = RidgeCV(alphas=(0.1, 1.0, 10.0, 100.0))
    ridge.fit(train_rocket, target[train_rows])
    # Chronological 3-block OOF Ridge predictions inside train_rows so LightGBM
    # never relies on overfit in-sample Ridge outputs.
    rocket_train_oof = np.zeros(train_rows.size, dtype=np.float32)
    n_blocks = 3
    if train_rows.size >= 30:
        blocks = np.array_split(np.arange(train_rows.size), n_blocks)
        for bi, val_pos in enumerate(blocks):
            fit_parts = [blocks[j] for j in range(n_blocks) if j != bi]
            fit_pos = np.concatenate(fit_parts)
            sub_ridge = Ridge(alpha=float(ridge.alpha_))
            sub_ridge.fit(train_rocket[fit_pos], target[train_rows[fit_pos]])
            rocket_train_oof[val_pos] = sub_ridge.predict(train_rocket[val_pos]).astype(
                np.float32
            )
    else:
        rocket_train_oof = ridge.predict(train_rocket).astype(np.float32)
    rocket_eval = ridge.predict(rocket_features["eval"]).astype(np.float32)
    quote_design = design_matrix(dataset, dataset.quote_feature_names, labels)
    intrabar = dataset.matrix(dataset.intrabar_feature_names)
    pattern_block = (
        np.zeros((dataset.n_bars, 0), dtype=np.float32)
        if pattern_features is None
        else np.asarray(pattern_features, dtype=np.float32)
    )
    design = np.hstack(
        [
            quote_design,
            np.nan_to_num(intrabar, nan=0.0, posinf=0.0, neginf=0.0),
            pattern_block,
        ]
    ).astype(np.float32)
    train_matrix = np.hstack([design[train_rows], rocket_train_oof[:, None]])
    eval_matrix = np.hstack(
        [design[fold.eval_idx], rocket_eval[:, None]]
    )
    model = fit_lightgbm(train_matrix, target[train_rows], seed=seed, n_jobs=n_jobs)
    train_seconds = time.perf_counter() - started
    sigma_rows = np.asarray(fold.val_idx, dtype=np.int64)
    sigma_valid = np.isfinite(target[sigma_rows])
    if np.any(sigma_valid):
        val_matrix = np.hstack(
            [
                design[sigma_rows][sigma_valid],
                ridge.predict(rocket_features["val"][sigma_valid])[:, None],
            ]
        )
        residuals = target[sigma_rows][sigma_valid] - model.predict(val_matrix)
    else:
        residuals = target[train_rows] - model.predict(train_matrix)
    sigma = _sigma_from_residuals(residuals)
    inference_started = time.perf_counter()
    prediction = model.predict(eval_matrix)
    inference_seconds = time.perf_counter() - inference_started
    return pack_prediction(
        model="hybrid_lgbm_multirocket",
        horizon=labels.horizon,
        fold=fold,
        labels=labels,
        eval_idx=fold.eval_idx,
        pred_change_bps=np.asarray(prediction, dtype=np.float64),
        sigma_bps=sigma,
        train_seconds=train_seconds,
        inference_seconds=inference_seconds,
        notes={"features": int(eval_matrix.shape[1]), "rocket_alpha": float(ridge.alpha_)},
    )


def build_ttm_future_grid(
    dataset: LabBarDataset, prediction_length: int = 96
) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """``(targets_delta_bps, observed, maturity_epoch)`` on the active-session grid."""

    bubble = dataset.bubble_bps.astype(np.float64)
    n = bubble.size
    steps = int(prediction_length)
    targets = np.full((n, steps), np.nan, dtype=np.float32)
    observed = np.zeros((n, steps), dtype=bool)
    maturity = np.full((n, steps), -1, dtype=np.int64)
    horizon_rows = np.arange(n)
    for step in range(steps):
        future = horizon_rows + step + 1
        inside = future < n
        targets[inside, step] = (
            bubble[future[inside]] - bubble[horizon_rows[inside]]
        ).astype(np.float32)
        observed[inside, step] = True
        maturity[inside, step] = dataset.bar_end_epoch[future[inside]]
    return targets, observed, maturity


def ttm_context_rows(
    dataset: LabBarDataset,
    rows: np.ndarray,
    channels: np.ndarray,
    context_length: int = 512,
) -> np.ndarray:
    """``(len(rows), C, context_length)`` causal windows ending at each row."""

    rows = np.asarray(rows, dtype=np.int64)
    length = int(context_length)
    out = np.zeros((rows.size, channels.shape[0], length), dtype=np.float32)
    for position, row in enumerate(rows.tolist()):
        start = max(0, row - length + 1)
        block = channels[:, start : row + 1]
        out[position, :, length - block.shape[1] :] = block
    return out



class GraniteTTMHarness:
    """CPU fine-tune of IBM ``granite-timeseries-ttm-r2`` (decoder + head only)."""

    MODEL_ID = "ibm-granite/granite-timeseries-ttm-r2"
    REVISION = "512-96-ft-r2.1"
    FREQ_TOKEN = 3  # DEFAULT_FREQUENCY_MAPPING["5min"]

    def __init__(
        self,
        *,
        context_length: int = 512,
        prediction_length: int = 96,
        num_channels: int = 9,
        max_epochs: int = 6,
        batch_size: int = 64,
        learning_rate: float = 1e-3,
        patience: int = 2,
        max_train_windows: int = 6_000,
        threads: int = 12,
        seed: int = 0,
        device: str = "cpu",
    ) -> None:
        self.context_length = int(context_length)
        self.prediction_length = int(prediction_length)
        self.num_channels = int(num_channels)
        self.max_epochs = int(max_epochs)
        self.batch_size = int(batch_size)
        self.learning_rate = float(learning_rate)
        self.patience = int(patience)
        self.max_train_windows = int(max_train_windows)
        self.threads = int(threads)
        self.seed = int(seed)
        self.device = device
        self.model: Any | None = None
        self.history: list[dict[str, float]] = []
        self.inference_seconds = 0.0

    def load(self) -> Any:
        """Load (once) the pre-cached Granite TTM-r2 checkpoint."""

        if self.model is not None:
            return self.model
        configure_hf_home()
        import torch
        from tsfm_public.models.tinytimemixer import TinyTimeMixerForPrediction

        torch.manual_seed(self.seed)
        torch.set_num_threads(self.threads)
        self.model = TinyTimeMixerForPrediction.from_pretrained(
            self.MODEL_ID,
            revision=self.REVISION,
            context_length=self.context_length,
            prediction_length=self.prediction_length,
            decoder_mode="mix_channel",
            num_input_channels=self.num_channels,
            prediction_channel_indices=[0],
            exogenous_channel_indices=None,
            enable_forecast_channel_mixing=False,
            ignore_mismatched_sizes=True,
        )
        for parameter in self.model.backbone.parameters():
            parameter.requires_grad = False
        self.model.train()
        return self.model

    def _freq(self, batch: int, torch: Any) -> Any:
        return torch.full((batch,), self.FREQ_TOKEN, dtype=torch.long)


    def fit(
        self,
        context: np.ndarray,
        targets: np.ndarray,
        observed: np.ndarray,
        *,
        val_context: np.ndarray | None = None,
        val_targets: np.ndarray | None = None,
        val_observed: np.ndarray | None = None,
    ) -> dict[str, float]:
        """Train decoder/head on masked future residuals with early stopping."""

        import torch

        model = self.load()
        rows = np.arange(context.shape[0])
        if rows.size > self.max_train_windows:
            rows = rows[-self.max_train_windows :]
        x = torch.from_numpy(np.ascontiguousarray(context[rows]))
        y = torch.from_numpy(
            np.ascontiguousarray(targets[rows])[..., None].astype(np.float32)
        )
        m = torch.from_numpy(np.ascontiguousarray(observed[rows])[..., None])
        observed_mask = torch.ones_like(x, dtype=torch.bool)
        parameters = [p for p in model.parameters() if p.requires_grad]
        optimizer = torch.optim.AdamW(parameters, lr=self.learning_rate)
        best_loss = float("inf")
        stale = 0
        started = time.perf_counter()
        for epoch in range(self.max_epochs):
            model.train()
            order = np.random.default_rng(self.seed + epoch).permutation(rows.size)
            total = 0.0
            batches = 0
            for start in range(0, order.size, self.batch_size):
                index = torch.from_numpy(
                    np.ascontiguousarray(order[start : start + self.batch_size])
                )
                output = model(
                    past_values=x[index],
                    past_observed_mask=observed_mask[index],
                    future_values=y[index],
                    future_observed_mask=m[index],
                    freq_token=self._freq(int(index.shape[0]), torch),
                )
                loss = output.loss
                optimizer.zero_grad()
                loss.backward()
                torch.nn.utils.clip_grad_norm_(parameters, 1.0)
                optimizer.step()
                total += float(loss.detach())
                batches += 1
            epoch_loss = total / max(batches, 1)
            val_loss = None
            if val_context is not None and val_context.size and val_targets is not None:
                val_loss = self._validation_loss(
                    val_context, val_targets, val_observed
                )
            self.history.append(
                {
                    "epoch": float(epoch + 1),
                    "train_loss": epoch_loss,
                    "val_loss": float(val_loss) if val_loss is not None else float("nan"),
                }
            )
            monitor = val_loss if val_loss is not None else epoch_loss
            if monitor < best_loss - 1e-4:
                best_loss = monitor
                stale = 0
            else:
                stale += 1
                if stale >= self.patience:
                    break
        return {
            "train_seconds": time.perf_counter() - started,
            "best_loss": float(best_loss),
            "epochs": float(len(self.history)),
        }

    def _validation_loss(
        self,
        context: np.ndarray,
        targets: np.ndarray | None,
        observed: np.ndarray | None,
    ) -> float:
        import torch

        if self.model is None or targets is None or observed is None:
            return float("nan")
        self.model.eval()
        x = torch.from_numpy(np.ascontiguousarray(context))
        y = torch.from_numpy(
            np.ascontiguousarray(targets)[..., None].astype(np.float32)
        )
        m = torch.from_numpy(np.ascontiguousarray(observed)[..., None])
        total = 0.0
        batches = 0
        with torch.no_grad():
            for start in range(0, x.shape[0], self.batch_size):
                stop = min(start + self.batch_size, x.shape[0])
                output = self.model(
                    past_values=x[start:stop],
                    past_observed_mask=torch.ones_like(
                        x[start:stop], dtype=torch.bool
                    ),
                    future_values=y[start:stop],
                    future_observed_mask=m[start:stop],
                    freq_token=self._freq(stop - start, torch),
                )
                total += float(output.loss)
                batches += 1
        return total / max(batches, 1)

    def predict(self, context: np.ndarray) -> np.ndarray:
        """``(N, prediction_length)`` future change forecast (standardized units)."""

        import torch

        model = self.load()
        model.eval()
        outputs: list[np.ndarray] = []
        started = time.perf_counter()
        with torch.no_grad():
            for start in range(0, context.shape[0], self.batch_size):
                stop = min(start + self.batch_size, context.shape[0])
                batch = torch.from_numpy(np.ascontiguousarray(context[start:stop]))
                prediction = model(
                    past_values=batch,
                    past_observed_mask=torch.ones_like(batch, dtype=torch.bool),
                    freq_token=self._freq(stop - start, torch),
                )
                outputs.append(prediction.prediction_outputs[..., 0].cpu().numpy())
        self.inference_seconds = time.perf_counter() - started
        if not outputs:
            return np.zeros((0, self.prediction_length), dtype=np.float32)
        return np.vstack(outputs)



def ttm_standardized_channels(
    dataset: LabBarDataset,
    train_rows: np.ndarray,
    extra_channels: Sequence[np.ndarray] = (),
) -> tuple[np.ndarray, float, float]:
    """Train-fold standardized ``(C, N)`` TTM channels and the bubble mean/scale.

    Channel 0 is the ``bubble_bps`` target series (observed at the forecast
    origin), the rest are the causal ``TTM_COVARIATES`` plus any extra causal
    channel (the fold's pattern net-lift column).
    """

    bubble = dataset.bubble_bps.astype(np.float64)
    channels = [bubble]
    channels.extend(dataset.column(name).astype(np.float64) for name in dataset.ttm_covariates)
    channels.extend(np.asarray(values, dtype=np.float64) for values in extra_channels)
    stacked = np.vstack(channels)
    train_values = stacked[:, np.asarray(train_rows, dtype=np.int64)]
    mean = train_values.mean(axis=1, keepdims=True)
    scale = train_values.std(axis=1, keepdims=True)
    scale = np.where(scale < 1e-9, 1.0, scale)
    standardized = ((stacked - mean) / scale).astype(np.float32)
    return standardized, float(mean[0, 0]), float(scale[0, 0])


def granite_ttm_predictions(
    dataset: LabBarDataset,
    labels_by_horizon: dict[str, HorizonLabels],
    folds_by_horizon: dict[str, Sequence[WalkForwardFold]],
    *,
    horizons: Sequence[str],
    pattern_result: Any | None = None,
    context_length: int = 512,
    prediction_length: int = 96,
    embargo_seconds: int = 86_400,
    max_epochs: int = 6,
    batch_size: int = 64,
    max_train_windows: int = 6_000,
    seed: int = 0,
    threads: int = 12,
    progress: Callable[[str], None] | None = None,
) -> dict[str, list[ModelPrediction]]:
    """One CPU fine-tune per fold; every horizon is read from a single forecast."""

    driver = max(horizons, key=lambda name: labels_by_horizon[name].minutes)
    driver_folds = {int(f.fold_index): f for f in folds_by_horizon.get(driver, [])}
    targets_delta_bps, observed, maturity = build_ttm_future_grid(dataset, prediction_length)
    results: dict[str, list[ModelPrediction]] = {name: [] for name in horizons}
    for fold_index, driver_fold in sorted(driver_folds.items()):
        extra_channels: list[np.ndarray] = []
        if pattern_result is not None:
            pattern_matrix = pattern_result.features(
                driver, fold_index, dataset.n_bars
            )
            if pattern_matrix.shape[1] >= 3:
                extra_channels.append(pattern_matrix[:, 2].astype(np.float64))
        standardized, bubble_mean, bubble_scale = ttm_standardized_channels(
            dataset, driver_fold.train_idx, extra_channels
        )
        # Future bubble LEVEL in standardized units matching RevIN input scale:
        # y_level_std = origin_std + delta_bps / bubble_scale.
        origin_std = standardized[0, :][:, None]
        targets_level_std = np.nan_to_num(
            origin_std + targets_delta_bps / bubble_scale, nan=0.0
        ).astype(np.float32)

        harness = GraniteTTMHarness(
            context_length=context_length,
            prediction_length=prediction_length,
            num_channels=int(standardized.shape[0]),
            max_epochs=max_epochs,
            batch_size=batch_size,
            max_train_windows=max_train_windows,
            seed=seed,
            threads=threads,
        )
        train_cutoff = int(driver_fold.val_start_epoch) - int(embargo_seconds)
        val_cutoff = int(driver_fold.eval_start_epoch) - int(embargo_seconds)
        train_rows = np.asarray(driver_fold.train_idx, dtype=np.int64)
        train_observed = observed[train_rows] & (maturity[train_rows] <= train_cutoff)
        if not np.any(train_observed):
            continue
        context = ttm_context_rows(
            dataset, train_rows, standardized, context_length
        ).transpose(0, 2, 1)
        val_rows = np.asarray(driver_fold.val_idx, dtype=np.int64)
        val_context = (
            ttm_context_rows(dataset, val_rows, standardized, context_length).transpose(
                0, 2, 1
            )
            if val_rows.size
            else np.zeros((0, context_length, standardized.shape[0]), dtype=np.float32)
        )
        val_observed = (
            observed[val_rows] & (maturity[val_rows] <= val_cutoff)
            if val_rows.size
            else np.zeros((0, prediction_length), dtype=bool)
        )
        has_val = bool(val_rows.size and np.any(val_observed))
        fit_info = harness.fit(
            context,
            targets_level_std[train_rows],
            train_observed,
            val_context=val_context if has_val else None,
            val_targets=targets_level_std[val_rows] if has_val else None,
            val_observed=val_observed if has_val else None,
        )
        last_val_loss = (
            float(harness.history[-1]["val_loss"]) if harness.history else float("nan")
        )
        if progress is not None:
            progress(
                f"ttm fold {fold_index}: {fit_info['epochs']:.0f} epochs in "
                f"{fit_info['train_seconds']:.1f}s (val_loss={last_val_loss:.4f})"
            )
        val_forecast = harness.predict(val_context) if val_rows.size else None
        eval_forecasts_by_idx: dict[tuple[int, int], np.ndarray] = {}
        for horizon in horizons:
            fold = next(
                (
                    item
                    for item in folds_by_horizon.get(horizon, [])
                    if int(item.fold_index) == fold_index
                ),
                None,
            )
            if fold is None or fold.eval_idx.size == 0:
                continue
            step = horizon_step_index(labels_by_horizon[horizon].minutes)
            if step >= prediction_length:
                continue
            eval_key = (int(fold.eval_idx[0]), int(fold.eval_idx[-1]))
            forecast = eval_forecasts_by_idx.get(eval_key)
            if forecast is None or forecast.shape[0] != fold.eval_idx.size:
                eval_context = ttm_context_rows(
                    dataset, fold.eval_idx, standardized, context_length
                ).transpose(0, 2, 1)
                forecast = harness.predict(eval_context)
                eval_forecasts_by_idx[eval_key] = forecast
            pred_level_bps = (
                forecast[:, step].astype(np.float64) * bubble_scale + bubble_mean
            )
            pred_change = pred_level_bps - dataset.bubble_bps[fold.eval_idx]
            horizon_labels = labels_by_horizon[horizon]
            if val_forecast is not None and val_rows.size:
                val_actual = np.asarray(horizon_labels.target_change_bps, dtype=np.float64)[val_rows]
                val_pred_level = (
                    val_forecast[:, step].astype(np.float64) * bubble_scale + bubble_mean
                )
                val_pred_change = val_pred_level - dataset.bubble_bps[val_rows]
                sigma_bps = _sigma_from_residuals(val_actual - val_pred_change)
            else:
                sigma_bps = 15.0
            results[horizon].append(
                pack_prediction(
                    model="granite_ttm_finetuned",
                    horizon=horizon,
                    fold=fold,
                    labels=horizon_labels,
                    eval_idx=fold.eval_idx,
                    pred_change_bps=pred_change,
                    sigma_bps=sigma_bps,
                    train_seconds=fit_info["train_seconds"] / max(len(horizons), 1),
                    inference_seconds=harness.inference_seconds / max(len(horizons), 1),
                    notes={
                        "context_length": context_length,
                        "prediction_length": prediction_length,
                        "step": step,
                        "decoder_mode": "mix_channel",
                        "frozen_backbone": True,
                        "epochs": fit_info["epochs"],
                        "val_loss": last_val_loss,
                        "num_channels": int(standardized.shape[0]),
                        "pattern_channel": bool(extra_channels),
                        "shared_fold_training": True,
                    },
                )
            )
    return results



def tabicl_predictions(
    dataset: LabBarDataset,
    labels: HorizonLabels,
    fold: WalkForwardFold,
    *,
    n_estimators: int = 1,
    device: str = "cpu",
    n_jobs: int = 12,
    batch_size: int = 32,
    max_context: int = 1_024,
    offload_mode: bool | str = False,
    seed: int = 0,
) -> ModelPrediction:
    """Zero-shot TabICL regressor on the quote + intrabar design."""

    configure_hf_home()
    from tabicl import TabICLRegressor

    target = np.asarray(labels.target_change_bps, dtype=np.float64)
    design = design_matrix(
        dataset,
        tuple(dataset.quote_feature_names) + tuple(dataset.intrabar_feature_names),
        labels,
    )
    context_rows = np.union1d(fold.train_idx, fold.val_idx)
    context_rows = context_rows[np.isfinite(target[context_rows])]
    if context_rows.size > max_context:
        positives = context_rows[target[context_rows] > 0]
        negatives = context_rows[target[context_rows] <= 0]
        half = max(max_context // 2, 1)
        context_rows = np.sort(
            np.concatenate([positives[-half:], negatives[-half:]])
        )[:max_context]
    started = time.perf_counter()
    model = TabICLRegressor(
        n_estimators=int(n_estimators),
        device=device,
        n_jobs=int(n_jobs),
        batch_size=int(batch_size),
        offload_mode=offload_mode,
        verbose=False,
        random_state=int(seed),
        model_path=resolve_cached_tabicl_checkpoint(),
    )
    model.fit(design[context_rows], target[context_rows])
    train_seconds = time.perf_counter() - started
    val_rows = np.asarray(fold.val_idx, dtype=np.int64)
    val_rows = val_rows[np.isfinite(target[val_rows])]
    eval_n = int(fold.eval_idx.size)
    inference_started = time.perf_counter()
    if val_rows.size >= 5:
        combined = np.vstack([design[fold.eval_idx], design[val_rows]])
        combined_pred = np.asarray(model.predict(combined), dtype=np.float64)
        prediction = combined_pred[:eval_n]
        val_pred = combined_pred[eval_n:]
        inference_seconds = (time.perf_counter() - inference_started) * (
            eval_n / max(eval_n + int(val_rows.size), 1)
        )
        residuals = target[val_rows] - val_pred
    else:
        prediction = np.asarray(model.predict(design[fold.eval_idx]), dtype=np.float64)
        inference_seconds = time.perf_counter() - inference_started
        residuals = target[context_rows] - np.asarray(
            model.predict(design[context_rows]), dtype=np.float64
        )
    sigma = _sigma_from_residuals(residuals)
    return pack_prediction(
        model="tabicl_zero_shot",
        horizon=labels.horizon,
        fold=fold,
        labels=labels,
        eval_idx=fold.eval_idx,
        pred_change_bps=prediction,
        sigma_bps=sigma,
        train_seconds=train_seconds,
        inference_seconds=inference_seconds,
        notes={
            "n_estimators": int(n_estimators),
            "context_rows": int(context_rows.size),
            "features": int(design.shape[1]),
        },
    )



def run_step1_models(
    dataset: LabBarDataset,
    labels_by_horizon: dict[str, HorizonLabels],
    folds_by_horizon: dict[str, Sequence[WalkForwardFold]],
    pattern_result: Any | None = None,
    *,
    horizons: Sequence[str] | None = None,
    rocket_kind: str = "minirocket",
    rocket_kernels: int = 504,
    rocket_max_train: int = 6_000,
    n_jobs: int = 12,
    seed: int = 0,
    models: Sequence[str] = STEP1_MODELS,
    progress: Callable[[str], None] | None = None,
) -> dict[str, list[ModelPrediction]]:
    """Run the Step 1 tabular / rocket families across every horizon and fold."""

    horizon_names = list(horizons or labels_by_horizon.keys())
    outputs: dict[str, list[ModelPrediction]] = {name: [] for name in models}
    use_rocket = (
        "aeon_multirocket_offers" in outputs
        or "hybrid_lgbm_multirocket" in outputs
    )
    rocket_projections: dict[int, np.ndarray] = {}
    if use_rocket and horizon_names:
        driver_horizon = max(
            horizon_names,
            key=lambda h: int(labels_by_horizon[h].minutes),
        )
        driver_folds = {
            fold.fold_index: fold
            for fold in folds_by_horizon.get(driver_horizon, [])
        }
        all_fold_indices = sorted(
            {
                fold.fold_index
                for horizon in horizon_names
                for fold in folds_by_horizon.get(horizon, [])
            }
        )
        for fold_idx in all_fold_indices:
            driver_fold = driver_folds.get(fold_idx)
            if driver_fold is None or driver_fold.train_idx.size == 0:
                candidates = [
                    (int(labels_by_horizon[h].minutes), f)
                    for h in horizon_names
                    for f in folds_by_horizon.get(h, [])
                    if f.fold_index == fold_idx and f.train_idx.size > 0
                ]
                if not candidates:
                    continue
                candidates.sort(key=lambda item: item[0], reverse=True)
                driver_fold = candidates[0][1]
            if progress is not None:
                progress(f"step1 rocket projection fold {fold_idx}")
            rocket_projections[fold_idx] = rocket_projection_for_rows(
                dataset,
                driver_fold.train_idx,
                kind=rocket_kind,
                n_kernels=rocket_kernels,
                n_jobs=n_jobs,
                seed=seed,
                max_train=rocket_max_train,
            )
    for horizon in horizon_names:
        labels = labels_by_horizon[horizon]
        for fold in folds_by_horizon.get(horizon, []):
            pattern_features = (
                pattern_result.features(horizon, fold.fold_index, dataset.n_bars)
                if pattern_result is not None
                else None
            )
            if "past_state" in outputs:
                outputs["past_state"].append(
                    past_state_predictions(dataset, labels, fold)
                )
            if "lgbm_quote_spreads" in outputs:
                outputs["lgbm_quote_spreads"].append(
                    lgbm_predictions(
                        dataset,
                        labels,
                        fold,
                        model_name="lgbm_quote_spreads",
                        seed=seed,
                        n_jobs=n_jobs,
                    )
                )
            if "lgbm_spreads_plus_patterns" in outputs:
                outputs["lgbm_spreads_plus_patterns"].append(
                    lgbm_predictions(
                        dataset,
                        labels,
                        fold,
                        model_name="lgbm_spreads_plus_patterns",
                        pattern_features=pattern_features,
                        seed=seed,
                        n_jobs=n_jobs,
                    )
                )
            if use_rocket:
                proj = rocket_projections.get(fold.fold_index)
                if proj is not None:
                    train_rows = np.asarray(fold.train_idx, dtype=np.int64)[
                        -min(int(fold.train_idx.size), int(rocket_max_train)) :
                    ]
                    features = {
                        "train": proj[train_rows],
                        "val": proj[np.asarray(fold.val_idx, dtype=np.int64)],
                        "eval": proj[np.asarray(fold.eval_idx, dtype=np.int64)],
                        "kind": np.asarray([rocket_kind]),
                    }
                else:
                    features = rocket_features_for_fold(
                        dataset,
                        fold,
                        kind=rocket_kind,
                        n_kernels=rocket_kernels,
                        n_jobs=n_jobs,
                        seed=seed,
                        max_train=rocket_max_train,
                    )
                if "aeon_multirocket_offers" in outputs:
                    packed, _ = rocket_predictions(
                        dataset,
                        labels,
                        fold,
                        kind=rocket_kind,
                        n_kernels=rocket_kernels,
                        n_jobs=n_jobs,
                        seed=seed,
                        max_train=rocket_max_train,
                        features=features,
                    )
                    outputs["aeon_multirocket_offers"].append(packed)
                if "hybrid_lgbm_multirocket" in outputs:
                    outputs["hybrid_lgbm_multirocket"].append(
                        hybrid_predictions(
                            dataset,
                            labels,
                            fold,
                            rocket_features=features,
                            pattern_features=pattern_features,
                            seed=seed,
                            n_jobs=n_jobs,
                        )
                    )
            if progress is not None:
                progress(f"step1 {horizon} fold {fold.fold_index} done")
    return outputs



def run_step2_models(
    dataset: LabBarDataset,
    labels_by_horizon: dict[str, HorizonLabels],
    folds_by_horizon: dict[str, Sequence[WalkForwardFold]],
    pattern_result: Any | None = None,
    *,
    horizons: Sequence[str] | None = None,
    tabicl_horizons: Sequence[str] | None = None,
    models: Sequence[str] = STEP2_MODELS,
    ttm_kwargs: dict[str, Any] | None = None,
    tabicl_kwargs: dict[str, Any] | None = None,
    seed: int = 0,
    n_jobs: int = 12,
    progress: Callable[[str], None] | None = None,
    slow_horizon_seconds: float = 180.0,
) -> tuple[dict[str, list[ModelPrediction]], dict[str, Any]]:
    """Run the Step 2 CPU AI families and return timing / contract metadata."""

    horizon_names = list(horizons or labels_by_horizon.keys())
    outputs: dict[str, list[ModelPrediction]] = {name: [] for name in models}
    details: dict[str, Any] = {}
    if "granite_ttm_finetuned" in models:
        parameters: dict[str, Any] = {
            "context_length": 512,
            "prediction_length": 96,
            "max_epochs": 6,
            "batch_size": 64,
            "max_train_windows": 6_000,
            "threads": int(n_jobs),
            "seed": seed,
        }
        parameters.update(ttm_kwargs or {})
        ttm_outputs = granite_ttm_predictions(
            dataset,
            labels_by_horizon,
            folds_by_horizon,
            horizons=horizon_names,
            pattern_result=pattern_result,
            progress=progress,
            **parameters,
        )
        outputs["granite_ttm_finetuned"] = [
            prediction
            for horizon in horizon_names
            for prediction in ttm_outputs.get(horizon, [])
        ]
        details["granite_ttm_finetuned"] = {
            "model_id": GraniteTTMHarness.MODEL_ID,
            "revision": GraniteTTMHarness.REVISION,
            "decoder_mode": "mix_channel",
            "prediction_channel_indices": [0],
            "frozen_backbone": True,
            "freq_token": GraniteTTMHarness.FREQ_TOKEN,
            **parameters,
        }
    if "tabicl_zero_shot" in models:
        parameters = {
            "n_estimators": 1,
            "device": "cpu",
            "n_jobs": int(n_jobs),
            "batch_size": 32,
            "max_context": 1_024,
            "offload_mode": False,
            "seed": seed,
        }
        parameters.update(tabicl_kwargs or {})
        selected_tabicl_horizons = (
            [h for h in tabicl_horizons if h in horizon_names]
            if tabicl_horizons is not None
            else (
                [h for h in ("15m", "60m", "180m") if h in horizon_names]
                if len(horizon_names) > 3
                else list(horizon_names)
            )
        )
        skipped: list[str] = []
        for horizon in selected_tabicl_horizons:
            labels = labels_by_horizon[horizon]
            started = time.perf_counter()
            produced = 0
            for fold in folds_by_horizon.get(horizon, []):
                outputs["tabicl_zero_shot"].append(
                    tabicl_predictions(dataset, labels, fold, **parameters)
                )
                produced += 1
                if time.perf_counter() - started > slow_horizon_seconds:
                    break
            if progress is not None:
                progress(f"step2 tabicl {horizon} done ({produced} folds)")
            if time.perf_counter() - started > slow_horizon_seconds and produced < len(
                folds_by_horizon.get(horizon, [])
            ):
                skipped.append(horizon)
        details["tabicl_zero_shot"] = {
            **parameters,
            "horizons": selected_tabicl_horizons,
            "slow_horizons": skipped,
        }
    return outputs, details


def evaluate_all(
    dataset: LabBarDataset,
    labels_by_horizon: dict[str, HorizonLabels],
    folds_by_horizon: dict[str, Sequence[WalkForwardFold]],
    predictions: dict[str, Sequence[ModelPrediction]],
    *,
    horizons: Sequence[str] | None = None,
    models: Sequence[str] | None = None,
) -> list[dict[str, Any]]:
    """Evaluate every model / horizon combination on all metric slices."""

    horizon_names = list(horizons or labels_by_horizon.keys())
    model_names = list(models or predictions.keys())
    rows: list[dict[str, Any]] = []
    for model in model_names:
        model_predictions = list(predictions.get(model, []))
        if not model_predictions:
            continue
        for horizon in horizon_names:
            subset = [p for p in model_predictions if p.horizon == horizon]
            if not subset:
                continue
            rows.append(
                evaluate_model(
                    dataset,
                    labels_by_horizon[horizon],
                    folds_by_horizon.get(horizon, []),
                    subset,
                    model=model,
                )
            )
    return rows

