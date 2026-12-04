"""Purged training, out-of-sample evaluation, and TreeSHAP factor discovery.

Three complementary models are trained on the causal 5-minute bars produced by
``private_gold_factor_features``:

* **Model A** - structural factor discovery on Families 1-7 only, with no
  autoregressive ``basis`` level so the premium cannot mask *why* it exists;
* **Model B** - the full causal fair-value nowcaster, Families 1-8, where the
  lagged basis state is legal because every lag is ``<= t - bar_seconds``;
* **Model C** - a 15-minute-ahead basis-change forecaster whose forward label
  is computed strictly after the fact and never enters a feature.

Every split is chronological with a 24-hour purged embargo, so a 24h rolling
window can never straddle the boundary between train, validation and test.
Nothing here writes beside the live estimator models: the caller supplies an
isolated ``output_dir`` and this module only returns plain dictionaries.
"""

from __future__ import annotations

from dataclasses import dataclass
import json
import math
from pathlib import Path
import time
from typing import Any, Callable, Mapping, Sequence

import lightgbm as lgb
import numpy as np
from scipy.stats import spearmanr
from sklearn.impute import SimpleImputer
from sklearn.linear_model import Ridge
from sklearn.pipeline import Pipeline
from sklearn.preprocessing import StandardScaler

from core.market_intelligence.private_gold_factor_features import (
    BPS,
    CAUSAL_AUTOREGRESSIVE_STATE_FEATURES,
    EXOGENOUS_STRUCTURAL_FEATURE_NAMES,
    FAMILY_FEATURE_NAMES,
    FEATURE_FAMILIES,
    FEATURE_FAMILY_MAP,
    FEATURE_VERSION,
    FULL_FEATURE_NAMES,
    IRANIAN_WEEKDAY_LABELS,
    JALALI_MONTH_POSITION_BUCKETS,
    STRUCTURAL_FAMILIES,
    STRUCTURAL_FEATURE_NAMES,
    CausalBarDataset,
)


MODEL_VERSION = "private-gold-factor-model-v1"
DEFAULT_TRAIN_FRACTION = 0.70
DEFAULT_VAL_FRACTION = 0.15
DEFAULT_EMBARGO_SECONDS = 86_400
REFERENCE_PRICE_TOMAN = 115_000_000.0
TOMAN_PER_BPS_AT_REFERENCE = REFERENCE_PRICE_TOMAN / BPS
FORWARD_HORIZON_SECONDS = 900
DIRECTIONAL_MOVE_THRESHOLD_BPS = 5.0
SHAP_SAMPLE_CAP = 8_000
WALK_FORWARD_FOLDS = 3

LGBM_PARAMETERS: dict[str, Any] = {
    "objective": "huber",
    "alpha": 1.0,
    "n_estimators": 1_200,
    "learning_rate": 0.03,
    "num_leaves": 31,
    "min_child_samples": 60,
    "subsample": 0.8,
    "subsample_freq": 1,
    "colsample_bytree": 0.8,
    "reg_alpha": 2.0,
    "reg_lambda": 5.0,
    "random_state": 42,
    "n_jobs": 4,
    "verbose": -1,
}

# ---------------------------------------------------------------------------
# Purged chronological split
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class PurgedSplit:
    """Index arrays plus the realised epoch boundaries of one audit trail."""

    train: np.ndarray
    val: np.ndarray
    test: np.ndarray
    embargo_seconds: int

    def boundaries(self, bar_epochs: np.ndarray) -> dict[str, int | float]:
        train_epochs = bar_epochs[self.train]
        val_epochs = bar_epochs[self.val]
        test_epochs = bar_epochs[self.test]
        return {
            "train_rows": int(self.train.size),
            "val_rows": int(self.val.size),
            "test_rows": int(self.test.size),
            "train_end_epoch": int(train_epochs[-1]),
            "val_start_epoch": int(val_epochs[0]),
            "val_end_epoch": int(val_epochs[-1]),
            "test_start_epoch": int(test_epochs[0]),
            "train_val_gap_seconds": int(val_epochs[0] - train_epochs[-1]),
            "val_test_gap_seconds": int(test_epochs[0] - val_epochs[-1]),
            "embargo_seconds": int(self.embargo_seconds),
            "forward_label_clear_seconds": int(
                val_epochs[0] - train_epochs[-1] - FORWARD_HORIZON_SECONDS
            ),
        }


def purged_chronological_split(
    bar_epochs: Sequence[int] | np.ndarray,
    train_frac: float = DEFAULT_TRAIN_FRACTION,
    val_frac: float = DEFAULT_VAL_FRACTION,
    embargo_seconds: int = DEFAULT_EMBARGO_SECONDS,
) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Chronological 70/15/15 split with a purged embargo on both edges.

    The two embargo gaps are carved out of the total span first and the
    remaining *usable* time is divided by the requested fractions.  That makes
    the guarantees structural for any corpus, dense or sparse:

    * ``min(val) - max(train) >= embargo_seconds``
    * ``min(test) - max(val) >= embargo_seconds``

    Only whole rows are assigned, so a 24-hour rolling window can never
    straddle a boundary, and no future row is ever used to predict the past.
    """

    epochs = np.asarray(bar_epochs, dtype=np.int64)
    total = int(epochs.size)
    if total < 8:
        raise ValueError("at least eight bars are required for a purged split")
    if np.any(np.diff(epochs) < 0):
        raise ValueError("bar epochs must be sorted ascending")
    if not 0.0 < train_frac < 1.0 or not 0.0 < val_frac < 1.0:
        raise ValueError("split fractions must lie strictly inside (0, 1)")
    if train_frac + val_frac >= 1.0:
        raise ValueError("train_frac + val_frac must leave room for test rows")
    embargo = int(embargo_seconds)
    if embargo <= 0:
        raise ValueError("embargo_seconds must be positive")

    first = int(epochs[0])
    last = int(epochs[-1])
    span = last - first
    if span <= 2 * embargo:
        raise ValueError(
            "history span is too short to purge two embargo gaps of "
            f"{embargo} seconds"
        )
    usable = span - 2 * embargo
    train_cut = first + usable * float(train_frac)
    val_start_time = train_cut + embargo
    val_end_time = val_start_time + usable * float(val_frac)
    test_start_time = val_end_time + embargo

    train_end = int(np.searchsorted(epochs, int(train_cut), side="right"))
    val_start = int(np.searchsorted(epochs, int(val_start_time), side="left"))
    val_end = int(np.searchsorted(epochs, int(val_end_time), side="right"))
    test_start = int(np.searchsorted(epochs, int(test_start_time), side="left"))

    if train_end < 1 or val_start >= val_end or test_start >= total:
        raise ValueError("purged split produced an empty partition")
    train = np.arange(0, train_end, dtype=np.int64)
    val = np.arange(val_start, val_end, dtype=np.int64)
    test = np.arange(test_start, total, dtype=np.int64)
    if val.size < 1 or test.size < 1:
        raise ValueError("purged split produced an empty partition")
    return train, val, test


# ---------------------------------------------------------------------------
# Metrics and model fitting primitives
# ---------------------------------------------------------------------------


def design_matrix(
    dataset: CausalBarDataset, names: Sequence[str]
) -> np.ndarray:
    """Dense ``float64`` matrix with the requested columns in order."""

    if len(dataset) == 0:
        return np.zeros((0, len(names)), dtype=np.float64)
    return np.asarray(dataset.feature_matrix(names), dtype=np.float64)


def basis_to_toman(
    pred_basis_bps: np.ndarray, parity_price_toman: np.ndarray
) -> np.ndarray:
    """Invert the log-basis target back to a Toman per-Mesghal price."""

    return parity_price_toman * np.exp(pred_basis_bps / BPS)


def regression_metrics(
    y_true_bps: np.ndarray,
    pred_bps: np.ndarray,
    parity_price_toman: np.ndarray,
) -> dict[str, float | int]:
    """Report the same error in basis points and in Toman per Mesghal."""

    y_true = np.asarray(y_true_bps, dtype=np.float64)
    y_pred = np.asarray(pred_bps, dtype=np.float64)
    parity = np.asarray(parity_price_toman, dtype=np.float64)
    usable = np.isfinite(y_true) & np.isfinite(y_pred) & (parity > 0.0)
    if not usable.any():
        return {
            "rows": 0,
            "mae_bps": float("nan"),
            "rmse_bps": float("nan"),
            "median_ae_bps": float("nan"),
            "mean_bias_bps": float("nan"),
            "r2_bps": float("nan"),
            "mae_toman": float("nan"),
            "rmse_toman": float("nan"),
            "median_ae_toman": float("nan"),
        }
    truth = y_true[usable]
    prediction = y_pred[usable]
    reference_parity = parity[usable]
    error_bps = prediction - truth
    truth_toman = basis_to_toman(truth, reference_parity)
    pred_toman = basis_to_toman(prediction, reference_parity)
    error_toman = pred_toman - truth_toman
    variance = float(np.var(truth))
    denominator = variance if variance > 1e-12 else float("nan")
    return {
        "rows": int(truth.size),
        "mae_bps": float(np.mean(np.abs(error_bps))),
        "rmse_bps": float(np.sqrt(np.mean(error_bps**2))),
        "median_ae_bps": float(np.median(np.abs(error_bps))),
        "mean_bias_bps": float(np.mean(error_bps)),
        "r2_bps": float(1.0 - np.mean(error_bps**2) / denominator),
        "mae_toman": float(np.mean(np.abs(error_toman))),
        "rmse_toman": float(np.sqrt(np.mean(error_toman**2))),
        "median_ae_toman": float(np.median(np.abs(error_toman))),
    }


def _lgbm(parameters: Mapping[str, Any], n_estimators: int, n_jobs: int) -> lgb.LGBMRegressor:
    resolved = dict(LGBM_PARAMETERS)
    resolved.update(parameters)
    resolved["n_estimators"] = int(n_estimators)
    resolved["n_jobs"] = int(n_jobs)
    return lgb.LGBMRegressor(**resolved)


def _fit(
    model: lgb.LGBMRegressor,
    train_x: np.ndarray,
    train_y: np.ndarray,
    val_x: np.ndarray | None,
    val_y: np.ndarray | None,
    early_stopping_rounds: int,
    *,
    train_init_score: np.ndarray | None = None,
    val_init_score: np.ndarray | None = None,
) -> lgb.LGBMRegressor:
    if val_x is not None and val_y is not None and early_stopping_rounds > 0:
        callbacks = [
            lgb.early_stopping(
                stopping_rounds=int(early_stopping_rounds), verbose=False
            ),
            lgb.log_evaluation(period=0),
        ]
        eval_init = [val_init_score] if val_init_score is not None else None
        model.fit(
            train_x,
            train_y,
            init_score=train_init_score,
            eval_set=[(val_x, val_y)],
            eval_init_score=eval_init,
            eval_metric="l1",
            callbacks=callbacks,
        )
    else:
        model.fit(train_x, train_y, init_score=train_init_score)
    return model


def _causal_ewma_baseline(
    basis_bps: np.ndarray, epochs: np.ndarray, half_life_seconds: float = 259_200.0
) -> np.ndarray:
    """Strictly causal 72h EWMA baseline (uses only bars <= i - 1) to isolate
    cyclical calendar, weekday, intraday, and microstructure deviations from
    slow multi-month macro drift without any lookahead."""

    n = int(basis_bps.size)
    out = np.zeros(n, dtype=np.float64)
    if n == 0:
        return out
    ewma = float(basis_bps[0])
    out[0] = ewma
    ln2 = math.log(2.0)
    for idx in range(1, n):
        out[idx] = ewma
        dt = max(300.0, float(epochs[idx] - epochs[idx - 1]))
        alpha = 1.0 - math.exp(-ln2 * dt / half_life_seconds)
        ewma = (1.0 - alpha) * ewma + alpha * float(basis_bps[idx])
    return out


def purged_kfold_exogenous_discovery(
    dataset: CausalBarDataset,
    *,
    folds: int = 5,
    embargo_seconds: int = DEFAULT_EMBARGO_SECONDS,
    n_estimators: int = 400,
    n_jobs: int = 4,
    reference_price_toman: float = REFERENCE_PRICE_TOMAN,
) -> dict[str, Any]:
    """Out-of-fold purged TreeSHAP across the ENTIRE archive on detrended
    local-regime basis deviations ``basis_bps - causal_72h_ewma``.

    Why this matters scientifically:
    1. Covering all 5 purged folds evaluates every Jalali month-end, weekday,
       and session across the full archive instead of a single 2-week slice.
    2. Subtracting strictly causal 72h EWMA removes slow multi-month drift so
       calendar, hour, weekday, FX-shock, and order-flow effects are quantified
       purely in Toman & bps without confounding macro level shifts.
    3. Excludes co-determined ``union_to_parity_bps`` and sub-annual monotonic
       ``jalali_day_of_year`` so 100% of SHAP belongs to repeatable drivers.
    """

    epochs = np.asarray(dataset.bar_end_epoch, dtype=np.int64)
    basis = np.asarray(dataset.target_basis_bps, dtype=np.float64)
    total = int(epochs.size)
    names = list(EXOGENOUS_STRUCTURAL_FEATURE_NAMES)
    if total < max(80, folds * 20):
        return {"enabled": False, "reason": "insufficient_bars"}
    X = design_matrix(dataset, names)
    slow_ewma = _causal_ewma_baseline(basis, epochs)
    detrended = basis - slow_ewma

    fold_len = total // folds
    oof_shap = np.zeros_like(X, dtype=np.float64)
    oof_mask = np.zeros(total, dtype=bool)
    for k in range(folds):
        test_lo = k * fold_len
        test_hi = total if k == folds - 1 else (k + 1) * fold_len
        t_start = int(epochs[test_lo])
        t_end = int(epochs[test_hi - 1])
        train_mask = (epochs <= t_start - embargo_seconds) | (
            epochs >= t_end + embargo_seconds
        )
        if int(train_mask.sum()) < 40:
            continue
        mdl = _lgbm(
            {"min_child_samples": 40, "learning_rate": 0.03, "num_leaves": 23},
            n_estimators=n_estimators,
            n_jobs=n_jobs,
        )
        mdl.fit(X[train_mask], detrended[train_mask])
        oof_shap[test_lo:test_hi] = tree_shap_matrix(mdl, X[test_lo:test_hi])
        oof_mask[test_lo:test_hi] = True

    if not oof_mask.any():
        return {"enabled": False, "reason": "embargo_left_no_folds"}
    context = {
        "weekday": np.asarray(dataset.feature("iran_weekday"), dtype=np.float64)[oof_mask],
        "hour": np.floor(
            np.asarray(dataset.feature("tehran_hour_float"), dtype=np.float64)[oof_mask]
        ),
        "day_of_month": np.asarray(
            dataset.feature("jalali_day_of_month"), dtype=np.float64
        )[oof_mask],
        "day_of_year": np.asarray(
            dataset.feature("jalali_day_of_year"), dtype=np.float64
        )[oof_mask],
    }
    explained = explain_structural_factors(
        None,
        X[oof_mask],
        names,
        detrended[oof_mask],
        context,
        reference_price_toman=reference_price_toman,
        shap_matrix=oof_shap[oof_mask],
    )
    explained["enabled"] = True
    explained["target_definition"] = "basis_bps - causal_72h_ewma_basis_bps"
    return explained

# ---------------------------------------------------------------------------
# TreeSHAP attribution and empirical regime profiles
# ---------------------------------------------------------------------------


def tree_shap_matrix(model: Any, features: np.ndarray) -> np.ndarray:
    """Exact TreeSHAP values as a ``(rows, features)`` matrix."""

    import shap

    explainer = shap.TreeExplainer(model)
    values = explainer.shap_values(features)
    if isinstance(values, list):
        values = values[0]
    matrix = np.asarray(values, dtype=np.float64)
    if matrix.ndim == 3:
        matrix = matrix[:, :, 0]
    if matrix.ndim != 2:
        raise ValueError(f"unexpected TreeSHAP shape: {matrix.shape}")
    return matrix


def _safe_spearman(left: np.ndarray, right: np.ndarray) -> float:
    if left.size < 3:
        return float("nan")
    if float(np.std(left)) <= 1e-12 or float(np.std(right)) <= 1e-12:
        return float("nan")
    correlation = float(spearmanr(left, right).correlation)
    return correlation if math.isfinite(correlation) else float("nan")


def _mean_or_none(values: np.ndarray) -> float | None:
    return float(np.mean(values)) if values.size else None


def explain_structural_factors(
    model: Any,
    features: np.ndarray,
    feature_names: Sequence[str],
    actual_basis_bps: np.ndarray,
    calendar_context: Mapping[str, np.ndarray],
    *,
    reference_price_toman: float = REFERENCE_PRICE_TOMAN,
    shap_matrix: np.ndarray | None = None,
) -> dict[str, Any]:
    """Exact TreeSHAP family/feature attribution plus empirical profiles."""

    names = list(feature_names)
    shap_values = (
        tree_shap_matrix(model, features) if shap_matrix is None else shap_matrix
    )
    if shap_values.shape[1] != len(names):
        raise ValueError(
            f"TreeSHAP width {shap_values.shape[1]} does not match {len(names)} features"
        )
    toman_per_bps = float(reference_price_toman) / BPS
    mean_abs = np.mean(np.abs(shap_values), axis=0)
    total = float(np.sum(mean_abs))
    column_index = {name: index for index, name in enumerate(names)}

    family_rows: list[dict[str, Any]] = []
    family_total = 0.0
    for family in FEATURE_FAMILIES:
        members = [
            name for name in names if FEATURE_FAMILY_MAP.get(name) == family
        ]
        if not members:
            continue
        member_total = float(sum(mean_abs[column_index[name]] for name in members))
        family_total += member_total
        family_rows.append(
            {
                "family": family,
                "feature_count": len(members),
                "mean_abs_shap_bps": member_total,
                "mean_abs_toman_impact": member_total * toman_per_bps,
                "share_pct": 0.0,
            }
        )
    for row in family_rows:
        row["share_pct"] = (
            100.0 * row["mean_abs_shap_bps"] / family_total if family_total > 0 else 0.0
        )
    family_rows.sort(key=lambda row: row["mean_abs_shap_bps"], reverse=True)

    feature_rows: list[dict[str, Any]] = []
    for name in names:
        index = column_index[name]
        values = features[:, index]
        shap_column = shap_values[:, index]
        finite = np.isfinite(values) & np.isfinite(shap_column)
        if not finite.any():
            continue
        usable_values = values[finite]
        usable_shap = shap_column[finite]
        low = float(np.quantile(usable_values, 0.2))
        high = float(np.quantile(usable_values, 0.8))
        bottom = usable_shap[usable_values <= low]
        top = usable_shap[usable_values >= high]
        difference = float(np.mean(top) - np.mean(bottom)) if top.size and bottom.size else 0.0
        feature_rows.append(
            {
                "feature": name,
                "family": FEATURE_FAMILY_MAP.get(name, "UNKNOWN"),
                "mean_abs_shap_bps": float(mean_abs[index]),
                "mean_abs_toman_at_115m": float(mean_abs[index]) * toman_per_bps,
                "share_pct": 100.0 * float(mean_abs[index]) / total if total else 0.0,
                "spearman_feature_vs_shap": _safe_spearman(usable_values, usable_shap),
                "q80_minus_q20_bps": difference,
                "q80_minus_q20_toman": difference * toman_per_bps,
            }
        )
    feature_rows.sort(key=lambda row: row["mean_abs_shap_bps"], reverse=True)
    return {
        "samples": int(features.shape[0]),
        "reference_price_toman": float(reference_price_toman),
        "toman_per_bps": toman_per_bps,
        "family_importance": family_rows,
        "top_individual_factors": feature_rows,
        "weekday_profile": _weekday_profile(
            shap_values, names, actual_basis_bps, calendar_context, toman_per_bps
        ),
        "hourly_tehran_profile": _hourly_profile(
            shap_values, names, actual_basis_bps, calendar_context, toman_per_bps
        ),
        "jalali_month_position_profile": _month_position_profile(
            shap_values, names, actual_basis_bps, calendar_context, toman_per_bps
        ),
        "jalali_year_season_profile": _year_season_profile(
            shap_values, names, actual_basis_bps, calendar_context, toman_per_bps
        ),
    }


def _family_shap(
    shap_values: np.ndarray, names: Sequence[str], family: str
) -> np.ndarray:
    columns = [
        index for index, name in enumerate(names) if FEATURE_FAMILY_MAP.get(name) == family
    ]
    if not columns:
        return np.zeros(shap_values.shape[0], dtype=np.float64)
    return np.sum(shap_values[:, columns], axis=1)


def _weekday_profile(
    shap_values: np.ndarray,
    names: Sequence[str],
    actual_basis_bps: np.ndarray,
    context: Mapping[str, np.ndarray],
    toman_per_bps: float,
) -> list[dict[str, Any]]:
    weekday = np.asarray(context["weekday"], dtype=np.float64)
    effect = _family_shap(shap_values, names, "WEEKDAY_CLOSURE")
    rows: list[dict[str, Any]] = []
    for index, label in enumerate(IRANIAN_WEEKDAY_LABELS):
        mask = weekday == float(index)
        rows.append(
            {
                "iran_weekday": index,
                "label": label,
                "samples": int(mask.sum()),
                "mean_actual_basis_bps": _mean_or_none(actual_basis_bps[mask]),
                "mean_weekday_shap_bps": _mean_or_none(effect[mask]),
                "mean_weekday_shap_toman": (
                    float(np.mean(effect[mask])) * toman_per_bps if mask.any() else None
                ),
            }
        )
    return rows


def _hourly_profile(
    shap_values: np.ndarray,
    names: Sequence[str],
    actual_basis_bps: np.ndarray,
    context: Mapping[str, np.ndarray],
    toman_per_bps: float,
) -> list[dict[str, Any]]:
    hour = np.asarray(context["hour"], dtype=np.float64)
    effect = _family_shap(shap_values, names, "INTRADAY_TIME")
    rows: list[dict[str, Any]] = []
    for index in range(24):
        mask = hour == float(index)
        rows.append(
            {
                "tehran_hour": index,
                "samples": int(mask.sum()),
                "mean_actual_basis_bps": _mean_or_none(actual_basis_bps[mask]),
                "mean_intraday_shap_bps": _mean_or_none(effect[mask]),
                "mean_intraday_shap_toman": (
                    float(np.mean(effect[mask])) * toman_per_bps if mask.any() else None
                ),
            }
        )
    return rows


def _month_position_profile(
    shap_values: np.ndarray,
    names: Sequence[str],
    actual_basis_bps: np.ndarray,
    context: Mapping[str, np.ndarray],
    toman_per_bps: float,
) -> list[dict[str, Any]]:
    day_of_month = np.asarray(context["day_of_month"], dtype=np.float64)
    effect = _family_shap(shap_values, names, "CALENDAR_JALALI")
    rows: list[dict[str, Any]] = []
    for label, low, high in JALALI_MONTH_POSITION_BUCKETS:
        mask = (day_of_month >= float(low)) & (day_of_month <= float(high))
        rows.append(
            {
                "bucket": label,
                "day_from": low,
                "day_to": high,
                "samples": int(mask.sum()),
                "mean_actual_basis_bps": _mean_or_none(actual_basis_bps[mask]),
                "mean_calendar_shap_bps": _mean_or_none(effect[mask]),
                "mean_calendar_shap_toman": (
                    float(np.mean(effect[mask])) * toman_per_bps if mask.any() else None
                ),
            }
        )
    return rows


def _year_season_profile(
    shap_values: np.ndarray,
    names: Sequence[str],
    actual_basis_bps: np.ndarray,
    context: Mapping[str, np.ndarray],
    toman_per_bps: float,
) -> list[dict[str, Any]]:
    if "day_of_year" not in context:
        return []
    doy = np.asarray(context["day_of_year"], dtype=np.float64)
    effect = _family_shap(shap_values, names, "CALENDAR_JALALI")
    # Jalali months: 1..6 have 31 days (1..186); 7..11 have 30 days (187..336); 12 has 29/30.
    month_bounds = (
        (1, "فروردین", 1, 31),
        (2, "اردیبهشت", 32, 62),
        (3, "خرداد", 63, 93),
        (4, "تیر", 94, 124),
        (5, "مرداد", 125, 155),
        (6, "شهریور", 156, 186),
        (7, "مهر", 187, 216),
        (8, "آبان", 217, 246),
        (9, "آذر", 247, 276),
        (10, "دی", 277, 306),
        (11, "بهمن", 307, 336),
        (12, "اسفند", 337, 366),
    )
    rows: list[dict[str, Any]] = []
    for jm, label, low, high in month_bounds:
        mask = (doy >= float(low)) & (doy <= float(high))
        if not mask.any():
            continue
        rows.append(
            {
                "jalali_month": jm,
                "label": label,
                "samples": int(mask.sum()),
                "mean_actual_basis_bps": _mean_or_none(actual_basis_bps[mask]),
                "mean_calendar_shap_bps": _mean_or_none(effect[mask]),
                "mean_calendar_shap_toman": (
                    float(np.mean(effect[mask])) * toman_per_bps
                ),
            }
        )
    return rows


def walk_forward_cv_stability(
    dataset: CausalBarDataset,
    *,
    folds: int = WALK_FORWARD_FOLDS,
    embargo_seconds: int = DEFAULT_EMBARGO_SECONDS,
    n_estimators: int = 300,
    n_jobs: int = 4,
    shap_cap: int = 1_500,
) -> dict[str, Any]:
    """Expanding-window CV rank stability of the structural family importances.

    Each fold trains on everything before its window and attributes the window
    itself, so a factor that only mattered in one regime shows up as a low rank
    correlation instead of a false discovery.
    """

    epochs = np.asarray(dataset.bar_end_epoch, dtype=np.int64)
    total = int(epochs.size)
    if total < folds * 4:
        return {"folds": [], "rank_correlations": [], "mean_rank_correlation": None}
    features = design_matrix(dataset, STRUCTURAL_FEATURE_NAMES)
    target = np.asarray(dataset.target_basis_bps, dtype=np.float64)
    fold_size = total // (folds + 1)
    importance_by_fold: list[dict[str, float]] = []
    fold_rows: list[dict[str, Any]] = []
    for fold in range(folds):
        train_end = fold_size * (fold + 1)
        eval_start = train_end
        while eval_start < total and epochs[eval_start] - epochs[train_end - 1] < embargo_seconds:
            eval_start += 1
        eval_end = min(total, eval_start + fold_size)
        if eval_start >= eval_end or train_end < 200:
            continue
        model = _fit(
            _lgbm({}, n_estimators, n_jobs),
            features[:train_end],
            target[:train_end],
            None,
            None,
            0,
        )
        eval_features = features[eval_start:eval_end]
        if eval_features.shape[0] > shap_cap:
            stride = int(math.ceil(eval_features.shape[0] / shap_cap))
            eval_features = eval_features[::stride]
        shap_values = tree_shap_matrix(model, eval_features)
        mean_abs = np.mean(np.abs(shap_values), axis=0)
        total_effect = float(np.sum(mean_abs)) or 1.0
        shares: dict[str, float] = {}
        for family in STRUCTURAL_FAMILIES:
            columns = [
                index
                for index, name in enumerate(STRUCTURAL_FEATURE_NAMES)
                if FEATURE_FAMILY_MAP.get(name) == family
            ]
            shares[family] = 100.0 * float(sum(mean_abs[i] for i in columns)) / total_effect
        importance_by_fold.append(shares)
        fold_rows.append(
            {
                "fold": fold,
                "train_rows": int(train_end),
                "eval_rows": int(eval_end - eval_start),
                "family_share_pct": shares,
            }
        )
    correlations: list[float] = []
    for left, right in zip(importance_by_fold, importance_by_fold[1:]):
        correlation = _safe_spearman(
            np.asarray([left[family] for family in STRUCTURAL_FAMILIES]),
            np.asarray([right[family] for family in STRUCTURAL_FAMILIES]),
        )
        if math.isfinite(correlation):
            correlations.append(correlation)
    return {
        "folds": fold_rows,
        "rank_correlations": correlations,
        "mean_rank_correlation": (
            float(np.mean(correlations)) if correlations else None
        ),
    }

# ---------------------------------------------------------------------------
# Principal training / evaluation entry point
# ---------------------------------------------------------------------------


def build_feature_schema() -> dict[str, Any]:
    """Machine-readable feature contract written beside the trained models."""

    return {
        "feature_version": FEATURE_VERSION,
        "model_version": MODEL_VERSION,
        "bar_seconds": 300,
        "families": [
            {"family": family, "features": list(FAMILY_FEATURE_NAMES[family])}
            for family in FEATURE_FAMILIES
        ],
        "structural_feature_names": list(STRUCTURAL_FEATURE_NAMES),
        "autoregressive_feature_names": list(CAUSAL_AUTOREGRESSIVE_STATE_FEATURES),
        "full_feature_names": list(FULL_FEATURE_NAMES),
        "feature_count": {
            "structural": len(STRUCTURAL_FEATURE_NAMES),
            "autoregressive": len(CAUSAL_AUTOREGRESSIVE_STATE_FEATURES),
            "full": len(FULL_FEATURE_NAMES),
        },
        "targets": {
            "target_basis_bps": "10000 * ln(bar_price_toman / parity_price_toman)",
            "target_basis_toman": "bar_price_toman - parity_price_toman",
            "target_fwd_basis_change_15m_bps": (
                "target_basis_bps(t + 900) - target_basis_bps(t)"
            ),
        },
        "causality": {
            "target_bar": "(t - bar_seconds, t]",
            "external_quote_rule": "max(occurred_epoch, available_epoch) <= t",
            "channel_feature_rule": (
                "max(occurred_epoch, available_epoch) <= t - bar_seconds"
            ),
            "purged_embargo_seconds": DEFAULT_EMBARGO_SECONDS,
        },
    }


def jsonable(value: Any) -> Any:
    """Recursively convert numpy/NaN payloads into strict JSON values."""

    if isinstance(value, Mapping):
        return {str(key): jsonable(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [jsonable(item) for item in value]
    if isinstance(value, np.ndarray):
        return [jsonable(item) for item in value.tolist()]
    if isinstance(value, (np.floating, float)):
        number = float(value)
        return number if math.isfinite(number) else None
    if isinstance(value, (np.integer, int)) and not isinstance(value, bool):
        return int(value)
    if isinstance(value, np.bool_):
        return bool(value)
    return value


def train_and_explain_factor_models(
    dataset: CausalBarDataset,
    *,
    train_frac: float = DEFAULT_TRAIN_FRACTION,
    val_frac: float = DEFAULT_VAL_FRACTION,
    embargo_seconds: int = DEFAULT_EMBARGO_SECONDS,
    n_estimators: int = 1_200,
    early_stopping_rounds: int = 60,
    n_jobs: int = 4,
    shap_max_samples: int = SHAP_SAMPLE_CAP,
    reference_price_toman: float = REFERENCE_PRICE_TOMAN,
    run_walk_forward: bool = True,
    walk_forward_folds: int = WALK_FORWARD_FOLDS,
    log: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    """Train the three models, attribute Model A with TreeSHAP, and report.

    Returns a strict-JSON-ready dictionary.  The caller owns every side effect
    (writing files, choosing an isolated research directory).
    """

    if len(dataset) == 0:
        raise ValueError("cannot train on an empty bar dataset")
    started = time.time()
    epochs = np.asarray(dataset.bar_end_epoch, dtype=np.int64)
    basis = np.asarray(dataset.target_basis_bps, dtype=np.float64)
    parity = np.asarray(dataset.parity_price_toman, dtype=np.float64)
    train_idx, val_idx, test_idx = purged_chronological_split(
        epochs,
        train_frac=train_frac,
        val_frac=val_frac,
        embargo_seconds=embargo_seconds,
    )
    split = PurgedSplit(
        train=train_idx,
        val=val_idx,
        test=test_idx,
        embargo_seconds=int(embargo_seconds),
    )
    structural = design_matrix(dataset, STRUCTURAL_FEATURE_NAMES)
    full = design_matrix(dataset, FULL_FEATURE_NAMES)

    train_y = basis[train_idx]
    val_y = basis[val_idx]
    test_y = basis[test_idx]
    test_parity = parity[test_idx]

    models: dict[str, dict[str, Any]] = {}
    train_median = float(np.median(train_y))
    models["baseline_zero_basis"] = {
        "description": "pred_basis_bps = 0 (P_hat = P_parity)",
        "test": regression_metrics(test_y, np.zeros_like(test_y), test_parity),
    }
    models["baseline_static_median_basis"] = {
        "description": f"pred_basis_bps = median(train) = {train_median:.6f}",
        "train_median_basis_bps": train_median,
        "test": regression_metrics(
            test_y, np.full_like(test_y, train_median), test_parity
        ),
    }

    ridge = Pipeline(
        steps=[
            ("imputer", SimpleImputer(strategy="median")),
            ("scaler", StandardScaler()),
            ("ridge", Ridge(alpha=100.0)),
        ]
    )
    ridge.fit(structural[train_idx], train_y)
    models["baseline_ridge_structural"] = {
        "description": "SimpleImputer(median)+StandardScaler+Ridge(alpha=100)",
        "test": regression_metrics(
            test_y, ridge.predict(structural[test_idx]), test_parity
        ),
    }

    # Hybrid Model A: Ridge linear macro anchor + LightGBM nonlinear trees via
    # init_score so continuous spread shifts extrapolate cleanly out-of-range
    # while TreeSHAP still captures every nonlinear structural interaction.
    ridge_train_pred = ridge.predict(structural[train_idx])
    ridge_val_pred = ridge.predict(structural[val_idx])
    ridge_test_pred = ridge.predict(structural[test_idx])
    span_days = (float(epochs[-1]) - float(epochs[0])) / 86_400.0
    # On short synthetic windows (< 45d) pure trees capture sharp step regimes
    # cleanly; on multi-month real archives (>= 45d), anchoring on Ridge lets
    # LightGBM extrapolate linear macro regime shifts across months.
    use_macro_anchor = span_days >= 45.0
    model_a = _fit(
        _lgbm({}, n_estimators, n_jobs),
        structural[train_idx],
        train_y,
        structural[val_idx],
        val_y,
        early_stopping_rounds,
        train_init_score=ridge_train_pred if use_macro_anchor else None,
        val_init_score=ridge_val_pred if use_macro_anchor else None,
    )
    pred_a_val = (
        (ridge_val_pred if use_macro_anchor else 0.0)
        + model_a.predict(structural[val_idx])
    )
    pred_a_test = (
        (ridge_test_pred if use_macro_anchor else 0.0)
        + model_a.predict(structural[test_idx])
    )
    models["model_a_structural_lgbm"] = {
        "description": (
            "Hybrid Ridge Macro Anchor + LightGBM(huber) on Families 1-7"
            if use_macro_anchor
            else "LightGBM(huber) on Families 1-7, no lagged basis level"
        ),
        "features": len(STRUCTURAL_FEATURE_NAMES),
        "macro_linear_anchor": use_macro_anchor,
        "best_iteration": int(getattr(model_a, "best_iteration_", 0) or 0),
        "val": regression_metrics(val_y, pred_a_val, parity[val_idx]),
        "test": regression_metrics(test_y, pred_a_test, test_parity),
    }

    ar1_column = FULL_FEATURE_NAMES.index("basis_lag_5m_bps")
    ar1_train = full[train_idx][:, ar1_column]
    ar1_val = full[val_idx][:, ar1_column]
    ar1_test = full[test_idx][:, ar1_column]

    model_b = _fit(
        _lgbm({"learning_rate": 0.02, "num_leaves": 23, "min_child_samples": 80}, n_estimators, n_jobs),
        full[train_idx],
        train_y,
        full[val_idx],
        val_y,
        early_stopping_rounds,
        train_init_score=ar1_train,
        val_init_score=ar1_val,
    )
    pred_b_val = ar1_val + model_b.predict(full[val_idx])
    pred_b_test = ar1_test + model_b.predict(full[test_idx])
    models["model_b_nowcast_lgbm"] = {
        "description": "Causal AR(1) Anchor + LightGBM(huber) innovation on Families 1-8",
        "features": len(FULL_FEATURE_NAMES),
        "best_iteration": int(getattr(model_b, "best_iteration_", 0) or 0),
        "val": regression_metrics(val_y, pred_b_val, parity[val_idx]),
        "test": regression_metrics(test_y, pred_b_test, test_parity),
    }

    models["baseline_ar1_lag5m"] = {
        "description": "pred_basis_bps = basis_lag_5m_bps (Model B sanity floor)",
        "test": regression_metrics(test_y, ar1_test, test_parity),
    }

    # -- Model C: 15-minute-ahead basis change ---------------------------
    fwd_labels = np.asarray(dataset.target_fwd_basis_change_15m_bps, dtype=np.float64)
    usable_fwd = np.isfinite(fwd_labels)
    # A forward label must never reach the purge gap: ``t + 900`` has to stay
    # inside the training window, which is always true for a 24h embargo but is
    # asserted here so the guarantee cannot silently rot.
    train_last_epoch = int(epochs[int(train_idx[-1])])
    forward_safe = epochs + FORWARD_HORIZON_SECONDS <= train_last_epoch
    train_c = train_idx[usable_fwd[train_idx] & forward_safe[train_idx]]
    val_c = val_idx[usable_fwd[val_idx]]
    test_c = test_idx[usable_fwd[test_idx]]
    model_c_report: dict[str, Any] = {
        "description": (
            "LightGBM(huber) on Families 1-8 predicting "
            "basis_bps(t + 900) - basis_bps(t)"
        ),
        "train_rows": int(train_c.size),
        "val_rows": int(val_c.size),
        "test_rows": int(test_c.size),
        "forward_label_guard_seconds": int(embargo_seconds),
    }
    model_c = None
    if train_c.size >= 50 and test_c.size >= 10:
        model_c = _fit(
            _lgbm({}, n_estimators, n_jobs),
            full[train_c],
            fwd_labels[train_c],
            full[val_c] if val_c.size else None,
            fwd_labels[val_c] if val_c.size else None,
            early_stopping_rounds,
        )
        predicted = model_c.predict(full[test_c])
        actual = fwd_labels[test_c]
        absolute = np.abs(actual)
        moving = absolute >= DIRECTIONAL_MOVE_THRESHOLD_BPS
        directional = None
        if moving.any():
            directional = float(
                np.mean(np.sign(predicted[moving]) == np.sign(actual[moving]))
            )
        model_c_shap_sample = full[test_c[: min(1_500, test_c.size)]]
        c_shap = tree_shap_matrix(model_c, model_c_shap_sample)
        c_abs = np.mean(np.abs(c_shap), axis=0)
        c_tot = float(np.sum(c_abs)) or 1.0
        c_ranked = sorted(
            (
                {
                    "feature": name,
                    "family": FEATURE_FAMILY_MAP.get(name, "UNKNOWN"),
                    "mean_abs_shap_bps": float(c_abs[idx]),
                    "share_pct": 100.0 * float(c_abs[idx]) / c_tot,
                    "spearman_feature_vs_shap": _safe_spearman(
                        model_c_shap_sample[:, idx], c_shap[:, idx]
                    ),
                }
                for idx, name in enumerate(FULL_FEATURE_NAMES)
            ),
            key=lambda r: r["mean_abs_shap_bps"],
            reverse=True,
        )[:15]
        model_c_report.update(
            {
                "best_iteration": int(getattr(model_c, "best_iteration_", 0) or 0),
                "mae_bps": float(np.mean(np.abs(predicted - actual))),
                "zero_change_mae_bps": float(np.mean(np.abs(actual))),
                "ic_spearman": _safe_spearman(predicted, actual),
                "directional_accuracy": directional,
                "directional_move_rows": int(moving.sum()),
                "directional_move_threshold_bps": DIRECTIONAL_MOVE_THRESHOLD_BPS,
                "no_move_share_under_threshold": (
                    float(np.mean(absolute < DIRECTIONAL_MOVE_THRESHOLD_BPS))
                ),
                "top_leading_predictors": c_ranked,
            }
        )
    else:
        model_c_report["skipped_reason"] = "insufficient_forward-labelled rows"

    # -- TreeSHAP structural discovery on the out-of-training rows --------
    out_of_train = np.concatenate([val_idx, test_idx])
    if out_of_train.size > shap_max_samples > 0:
        stride = int(math.ceil(out_of_train.size / float(shap_max_samples)))
        out_of_train = out_of_train[::stride]
    eval_struct = structural[out_of_train]
    shap_values = tree_shap_matrix(model_a, eval_struct)
    calendar_context = {
        "weekday": dataset.feature("iran_weekday"),
        "hour": dataset.feature("tehran_hour_float"),
        "day_of_month": dataset.feature("jalali_day_of_month"),
        "day_of_year": dataset.feature("jalali_day_of_year"),
    }
    trimmed_context = {
        key: np.asarray(values, dtype=np.float64)[out_of_train]
        for key, values in calendar_context.items()
    }
    trimmed_context["hour"] = np.floor(trimmed_context["hour"])
    discovery = explain_structural_factors(
        model_a,
        eval_struct,
        STRUCTURAL_FEATURE_NAMES,
        basis[out_of_train],
        trimmed_context,
        reference_price_toman=reference_price_toman,
        shap_matrix=shap_values,
    )
    discovery["sample_stride"] = int(
        max(1, math.ceil((val_idx.size + test_idx.size) / float(eval_struct.shape[0])))
    )

    stability: dict[str, Any] = {
        "folds": [],
        "rank_correlations": [],
        "mean_rank_correlation": None,
    }
    oof_exogenous_discovery: dict[str, Any] = {"enabled": False}
    if run_walk_forward:
        stability = walk_forward_cv_stability(
            dataset,
            folds=walk_forward_folds,
            embargo_seconds=embargo_seconds,
            n_jobs=n_jobs,
        )
        oof_exogenous_discovery = purged_kfold_exogenous_discovery(
            dataset,
            folds=5,
            embargo_seconds=embargo_seconds,
            n_jobs=n_jobs,
            reference_price_toman=reference_price_toman,
        )

    top_factors = discovery["top_individual_factors"][:15]
    report: dict[str, Any] = {
        "report_version": MODEL_VERSION,
        "feature_version": FEATURE_VERSION,
        "generated_at_epoch": time.time(),
        "elapsed_seconds": time.time() - started,
        "reference_price_toman": float(reference_price_toman),
        "dataset": {
            "bars": int(len(dataset)),
            "bar_seconds": int(dataset.bar_seconds),
            "first_bar_epoch": int(epochs[0]),
            "last_bar_epoch": int(epochs[-1]),
            "basis_bps": {
                "mean": float(np.mean(basis)),
                "stdev": float(np.std(basis)),
                "min": float(np.min(basis)),
                "max": float(np.max(basis)),
            },
        },
        "purged_split": split.boundaries(epochs),
        "evaluation": {
            "holdout": "out-of-sample test partition only",
            "models": models,
        },
        "model_c_forecast_15m": model_c_report,
        "shap_structural_discovery": discovery,
        "oof_detrended_exogenous_discovery": oof_exogenous_discovery,
        "walk_forward_cv_stability": stability,
        "summary": {
            "top_family": (
                discovery["family_importance"][0]["family"]
                if discovery["family_importance"]
                else None
            ),
            "top_factors": [row["feature"] for row in top_factors[:10]],
            "model_a_beats_zero_basis": (
                models["model_a_structural_lgbm"]["test"]["mae_bps"]
                < models["baseline_zero_basis"]["test"]["mae_bps"]
            ),
            "model_a_beats_static_median": (
                models["model_a_structural_lgbm"]["test"]["mae_bps"]
                < models["baseline_static_median_basis"]["test"]["mae_bps"]
            ),
            "model_b_beats_ar1": (
                models["model_b_nowcast_lgbm"]["test"]["mae_bps"]
                < models["baseline_ar1_lag5m"]["test"]["mae_bps"]
            ),
        },
        "feature_schema": build_feature_schema(),
    }
    fitted = {
        "model_a_structural_lgbm": model_a,
        "model_b_nowcast_lgbm": model_b,
    }
    if model_c is not None:
        fitted["model_c_forecast_15m_lgbm"] = model_c
    return {"report": jsonable(report), "models": fitted, "raw_report": report}


# ---------------------------------------------------------------------------
# Research artefact writer (always inside the caller's isolated directory)
# ---------------------------------------------------------------------------

REPORT_FILENAME = "factor_discovery_report.json"
FEATURE_SCHEMA_FILENAME = "feature_schema.json"
MODEL_FILENAMES: dict[str, str] = {
    "model_a_structural_lgbm": "model_a_structural.txt",
    "model_b_nowcast_lgbm": "model_b_nowcast.txt",
    "model_c_forecast_15m_lgbm": "model_c_forecast15m.txt",
}


def write_research_artifacts(
    output_dir: str | Path, result: Mapping[str, Any]
) -> dict[str, str]:
    """Persist report, feature schema, and LightGBM boosters as research only.

    The caller has already resolved ``output_dir`` through the CLI path guard;
    this function never chooses a directory of its own and never touches the
    live estimator model tree.
    """

    target = Path(output_dir)
    target.mkdir(parents=True, exist_ok=True)
    report = result["report"]
    written: dict[str, str] = {}
    report_path = target / REPORT_FILENAME
    report_path.write_text(
        json.dumps(report, indent=2, sort_keys=False, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    written["report"] = str(report_path)
    schema_path = target / FEATURE_SCHEMA_FILENAME
    schema_path.write_text(
        json.dumps(report["feature_schema"], indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    written["feature_schema"] = str(schema_path)
    for key, filename in MODEL_FILENAMES.items():
        model = result["models"].get(key)
        if model is None:
            continue
        model_path = target / filename
        model.booster_.save_model(str(model_path))
        written[key] = str(model_path)
    return written
