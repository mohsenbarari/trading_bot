"""Purged training, out-of-sample evaluation, and TreeSHAP factor discovery.

Three complementary models are trained on the causal 5-minute bars produced by
``private_gold_factor_features``:

* **Model A** - structural factor discovery on Families 1-7 only, with no
  autoregressive ``basis`` level so the premium cannot mask *why* it exists;
* **Model B** - the full causal fair-value nowcaster, Families 1-8, where the
  lagged basis state is legal because every lag is ``<= t - bar_seconds``;
* **Model C** - a 15-minute-ahead basis-change forecaster whose forward label
  is computed strictly after the fact and never enters a feature.

The V2 suite adds three further research products on the same causal matrix:

* ``train_multi_horizon_models`` - basis-change and total price-return boosters
  for ``15m``/``2h``/``1d``/``7d``, each with its own purge embargo that is never
  shorter than the horizon;
* ``train_submarket_spread_models`` - fair-value spread estimators for the six
  private submarkets;
* ``analyze_forensic_pulses`` - persistent abnormal motifs, rotating 5-day
  regime motifs (Jalali windows), and the silent-ignition persisted/reverted
  audit.

Every historical split is chronological with a purged embargo, so a rolling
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
    ADAPTIVE_ROTATING_MOTIF_SCORES_FEATURES,
    AUTOREGRESSIVE_FEATURE_NAMES,
    BPS,
    CAUSAL_AUTOREGRESSIVE_STATE_FEATURES,
    EXOGENOUS_STRUCTURAL_FEATURE_NAMES,
    FAMILY_FEATURE_NAMES,
    FEATURE_FAMILIES,
    FEATURE_FAMILY_MAP,
    FEATURE_VERSION,
    FORWARD_HORIZONS,
    FULL_FEATURE_NAMES,
    IRANIAN_WEEKDAY_LABELS,
    JALALI_MONTH_POSITION_BUCKETS,
    MICRO_PULSE_AND_IGNITION_FEATURES,
    MULTI_SCALE_HORIZON_STATE_FEATURES,
    STRUCTURAL_FAMILIES,
    STRUCTURAL_FEATURE_NAMES,
    SUBMARKET_KEYS,
    ScrubbedOfferTick,
    CausalBarDataset,
    gregorian_to_jalali,
    price_ending_bucket,
    tehran_datetime,
)


MODEL_VERSION = "private-gold-factor-model-v2"
DEFAULT_TRAIN_FRACTION = 0.70
DEFAULT_VAL_FRACTION = 0.15
DEFAULT_EMBARGO_SECONDS = 86_400
REFERENCE_PRICE_TOMAN = 115_000_000.0
TOMAN_PER_BPS_AT_REFERENCE = REFERENCE_PRICE_TOMAN / BPS
FORWARD_HORIZON_SECONDS = 900
DIRECTIONAL_MOVE_THRESHOLD_BPS = 5.0
SHAP_SAMPLE_CAP = 8_000
WALK_FORWARD_FOLDS = 3

# The V2 suite is deliberately lighter than the flagship Models A/B/C: eight
# horizon boosters plus six submarket boosters on the same matrix must stay well
# inside the CLI's runtime budget.
MULTI_HORIZON_ESTIMATORS = 300
SUBMARKET_ESTIMATORS = 250
V2_SUITE_ESTIMATOR_CAP = 300

# ``horizon -> (horizon_seconds, embargo_seconds, directional_threshold_bps)``.
# The embargo is never shorter than the horizon, so a forward label can never
# straddle a split edge.
HORIZON_SPECS: dict[str, tuple[int, int, float]] = {
    "15m": (900, 86_400, 5.0),
    "2h": (7_200, 86_400, 15.0),
    "1d": (86_400, 172_800, 40.0),
    "7d": (604_800, 604_800, 100.0),
}

HORIZON_SKIP_MIN_SPAN_DAYS = {
    "15m": 0.0,
    "2h": 1.0,
    "1d": 4.0,
    "7d": 30.0,
}

FORENSIC_MIN_OCCURRENCES = 250
FORENSIC_REGIME_BLOCK_DAYS = 5
FORENSIC_ROTATION_TSTAT = 3.0
FORENSIC_IGNITION_THRESHOLD_BPS = 20.0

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
    names = (
        list(EXOGENOUS_STRUCTURAL_FEATURE_NAMES)
        + list(MICRO_PULSE_AND_IGNITION_FEATURES)
        + list(ADAPTIVE_ROTATING_MOTIF_SCORES_FEATURES)
    )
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
# V2: multi-horizon forecasting suite and submarket fair-value estimators
# ---------------------------------------------------------------------------


def _forward_nearest_positions(
    epochs: np.ndarray, horizon_seconds: int, tolerance_seconds: int
) -> np.ndarray:
    """Index of the nearest active bar to ``t + horizon`` inside the tolerance."""

    total = int(epochs.size)
    positions = np.full(total, -1, dtype=np.int64)
    pointer = 0
    for index in range(total):
        target = int(epochs[index]) + int(horizon_seconds)
        low = target - int(tolerance_seconds)
        high = target + int(tolerance_seconds)
        while pointer < total and int(epochs[pointer]) < low:
            pointer += 1
        best = -1
        best_delta = 0
        scan = pointer
        while scan < total and int(epochs[scan]) <= high:
            delta = abs(int(epochs[scan]) - target)
            if best < 0 or delta < best_delta:
                best = scan
                best_delta = delta
            scan += 1
        if best >= 0:
            positions[index] = best
    return positions


def _spearman(left: np.ndarray, right: np.ndarray) -> float | None:
    value = _safe_spearman(left, right)
    return None if not math.isfinite(value) else float(value)


def _top_shap_predictors(
    model: Any,
    features: np.ndarray,
    names: Sequence[str],
    limit: int = 12,
    cap: int = 800,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Top ``limit`` TreeSHAP predictors plus family-share ranking."""

    if features.shape[0] == 0:
        return [], []
    sample = features
    if sample.shape[0] > cap:
        stride = int(math.ceil(sample.shape[0] / float(cap)))
        sample = sample[::stride]
    values = tree_shap_matrix(model, sample)
    mean_abs = np.mean(np.abs(values), axis=0)
    total = float(np.sum(mean_abs)) or 1.0
    ranked = sorted(
        (
            {
                "feature": name,
                "family": FEATURE_FAMILY_MAP.get(name, "UNKNOWN"),
                "mean_abs_shap_bps": float(mean_abs[index]),
                "share_pct": 100.0 * float(mean_abs[index]) / total,
                "spearman_feature_vs_shap": _spearman(
                    sample[:, index], values[:, index]
                ),
            }
            for index, name in enumerate(names)
        ),
        key=lambda row: row["mean_abs_shap_bps"],
        reverse=True,
    )
    family_totals: dict[str, float] = {}
    for index, name in enumerate(names):
        fam = FEATURE_FAMILY_MAP.get(name, "UNKNOWN")
        family_totals[fam] = family_totals.get(fam, 0.0) + float(mean_abs[index])
    families = sorted(
        (
            {
                "family": fam,
                "mean_abs_shap_bps": val,
                "share_pct": 100.0 * val / total,
            }
            for fam, val in family_totals.items()
        ),
        key=lambda row: row["mean_abs_shap_bps"],
        reverse=True,
    )
    return ranked[:limit], families


def _regression_block(
    train_x: np.ndarray,
    train_y: np.ndarray,
    val_x: np.ndarray | None,
    val_y: np.ndarray | None,
    test_x: np.ndarray,
    test_y: np.ndarray,
    *,
    n_estimators: int,
    early_stopping_rounds: int,
    n_jobs: int,
    feature_names: Sequence[str],
    threshold_bps: float,
    lgbm_overrides: Mapping[str, Any] | None = None,
) -> tuple[dict[str, Any], Any]:
    """Fit one booster and report the out-of-sample skill diagnostics."""

    model = _fit(
        _lgbm(dict(lgbm_overrides or {}), n_estimators, n_jobs),
        train_x,
        train_y,
        val_x,
        val_y,
        early_stopping_rounds,
    )
    predicted = model.predict(test_x)
    absolute = np.abs(test_y)
    moving = absolute >= float(threshold_bps)
    directional = (
        float(np.mean(np.sign(predicted[moving]) == np.sign(test_y[moving])))
        if moving.any()
        else None
    )
    mae = float(np.mean(np.abs(predicted - test_y))) if test_y.size else float("nan")
    zero_mae = float(np.mean(np.abs(test_y))) if test_y.size else float("nan")
    skill = (
        100.0 * (1.0 - mae / zero_mae) if zero_mae and math.isfinite(zero_mae) else None
    )
    top_predictors, family_importance = _top_shap_predictors(
        model, test_x, feature_names
    )
    payload = {
        "rows": int(test_y.size),
        "mae_bps": mae,
        "zero_change_mae_bps": zero_mae,
        "skill_pct": skill,
        "ic_spearman": _spearman(predicted, test_y),
        "directional_accuracy": directional,
        "directional_move_rows": int(moving.sum()),
        "directional_move_threshold_bps": float(threshold_bps),
        "best_iteration": int(getattr(model, "best_iteration_", 0) or 0),
        "top_leading_predictors": top_predictors,
        "family_importance": family_importance,
    }
    return payload, model


def train_multi_horizon_models(
    dataset: CausalBarDataset,
    *,
    horizons: Sequence[str] = ("15m", "2h", "1d", "7d"),
    train_frac: float = DEFAULT_TRAIN_FRACTION,
    val_frac: float = DEFAULT_VAL_FRACTION,
    n_estimators: int = MULTI_HORIZON_ESTIMATORS,
    early_stopping_rounds: int = 30,
    n_jobs: int = 4,
) -> dict[str, Any]:
    """Train one basis-change and one total price-return booster per horizon.

    Each horizon re-splits the timeline with its own embargo, which is never
    shorter than the horizon itself, and every forward label is additionally
    required to mature before the next partition opens:

    * ``max(train_epochs) + horizon_seconds <= min(val_epochs)``
    * ``max(val_epochs) + horizon_seconds <= min(test_epochs)``
    """

    epochs = np.asarray(dataset.bar_end_epoch, dtype=np.int64)
    report: dict[str, Any] = {
        "enabled": bool(len(dataset)),
        "feature_count": len(FULL_FEATURE_NAMES),
        "horizons": {},
    }
    models: dict[str, Any] = {}
    if len(dataset) == 0:
        report["reason"] = "empty_dataset"
        return {"report": jsonable(report), "models": models, "raw_report": report}

    span_seconds = float(epochs[-1] - epochs[0])
    span_days = span_seconds / 86_400.0
    features = design_matrix(dataset, FULL_FEATURE_NAMES)
    for horizon in horizons:
        if horizon not in HORIZON_SPECS:
            raise ValueError(f"unknown horizon: {horizon}")
        horizon_seconds, embargo_seconds, threshold = HORIZON_SPECS[horizon]
        block: dict[str, Any] = {
            "horizon": horizon,
            "horizon_seconds": int(horizon_seconds),
            "embargo_seconds": int(embargo_seconds),
            "directional_move_threshold_bps": float(threshold),
            "span_days": span_days,
        }
        minimum_span = HORIZON_SKIP_MIN_SPAN_DAYS.get(horizon, 0.0)
        if span_days < minimum_span or span_seconds <= 2 * embargo_seconds:
            block["enabled"] = False
            block["skipped_reason"] = (
                "history_span_shorter_than_7d_embargo"
                if horizon == "7d"
                else "history_span_too_short_for_horizon_embargo"
            )
            report["horizons"][horizon] = block
            continue
        block.update(
            _horizon_partition(
                dataset,
                epochs,
                horizon,
                horizon_seconds,
                embargo_seconds,
                train_frac=train_frac,
                val_frac=val_frac,
            )
        )
        if not block.get("enabled"):
            report["horizons"][horizon] = block
            continue
        train_rows = np.asarray(block.pop("_train_rows"))
        val_rows = np.asarray(block.pop("_val_rows"))
        test_rows = np.asarray(block.pop("_test_rows"))
        if train_rows.size < 40 or test_rows.size < 8:
            block["enabled"] = False
            block["skipped_reason"] = "insufficient_forward_labelled_rows"
            report["horizons"][horizon] = block
            continue
        basis_labels = np.asarray(
            dataset.forward_basis_change(horizon), dtype=np.float64
        )
        price_labels = np.asarray(
            dataset.forward_price_return(horizon), dtype=np.float64
        )
        for target_name, labels, model_key in (
            ("basis_change", basis_labels, f"model_forecast_{horizon}"),
            ("price_return", price_labels, f"model_price_ret_{horizon}"),
        ):
            payload, model = _fit_horizon_target(
                features,
                labels,
                train_rows,
                val_rows,
                test_rows,
                horizon=horizon,
                n_estimators=int(n_estimators),
                early_stopping_rounds=int(early_stopping_rounds),
                n_jobs=int(n_jobs),
                threshold_bps=float(threshold),
            )
            block[target_name] = payload
            if model is not None:
                models[model_key] = model
        report["horizons"][horizon] = block
    report["trained_horizons"] = sorted(_horizons_with_models(models))
    return {"report": jsonable(report), "models": models, "raw_report": report}


def _horizons_with_models(models: Mapping[str, Any]) -> set[str]:
    """Horizons that produced at least one booster (audit helper)."""

    found: set[str] = set()
    for key in models:
        if key.startswith("model_forecast_"):
            found.add(key[len("model_forecast_") :])
        elif key.startswith("model_price_ret_"):
            found.add(key[len("model_price_ret_") :])
    return found


def _horizon_partition(
    dataset: CausalBarDataset,
    epochs: np.ndarray,
    horizon: str,
    horizon_seconds: int,
    embargo_seconds: int,
    *,
    train_frac: float,
    val_frac: float,
) -> dict[str, Any]:
    """Purged split for one horizon plus its non-leakage bookkeeping."""

    try:
        train_idx, val_idx, test_idx = purged_chronological_split(
            epochs,
            train_frac=train_frac,
            val_frac=val_frac,
            embargo_seconds=int(embargo_seconds),
        )
    except ValueError as exc:
        return {"enabled": False, "skipped_reason": f"purged_split_unavailable: {exc}"}
    labels = np.asarray(dataset.forward_basis_change(horizon), dtype=np.float64)
    if labels.size != epochs.size:
        return {"enabled": False, "skipped_reason": "missing_forward_labels"}
    train_end = int(epochs[train_idx[-1]])
    val_start = int(epochs[val_idx[0]])
    val_end = int(epochs[val_idx[-1]])
    test_start = int(epochs[test_idx[0]])
    train_safe = epochs + horizon_seconds <= val_start
    val_safe = epochs + horizon_seconds <= test_start
    train_rows = train_idx[train_safe[train_idx]]
    val_rows = val_idx[val_safe[val_idx]]
    return {
        "enabled": True,
        "train_rows": int(train_rows.size),
        "val_rows": int(val_rows.size),
        "test_rows": int(test_idx.size),
        "dropped_unmatured_train_rows": int(train_idx.size - train_rows.size),
        "dropped_unmatured_val_rows": int(val_idx.size - val_rows.size),
        "train_end_epoch": train_end,
        "val_start_epoch": val_start,
        "val_end_epoch": val_end,
        "test_start_epoch": test_start,
        "train_val_clear_seconds": val_start - train_end,
        "val_test_clear_seconds": test_start - val_end,
        "embargo_at_least_horizon": bool(embargo_seconds >= horizon_seconds),
        "train_label_clears_val_start": bool(train_end + horizon_seconds <= val_start),
        "val_label_clears_test_start": bool(val_end + horizon_seconds <= test_start),
        "_train_rows": train_rows,
        "_val_rows": val_rows,
        "_test_rows": test_idx,
    }


def _fit_horizon_target(
    features: np.ndarray,
    labels: np.ndarray,
    train_rows: np.ndarray,
    val_rows: np.ndarray,
    test_rows: np.ndarray,
    *,
    horizon: str = "15m",
    n_estimators: int,
    early_stopping_rounds: int,
    n_jobs: int,
    threshold_bps: float,
) -> tuple[dict[str, Any], Any]:
    """Fit one horizon/target booster, returning ``(payload, model|None)``."""

    usable_train = train_rows[np.isfinite(labels[train_rows])]
    usable_val = val_rows[np.isfinite(labels[val_rows])]
    usable_test = test_rows[np.isfinite(labels[test_rows])]
    payload: dict[str, Any] = {
        "rows": int(usable_test.size),
        "train_rows": int(usable_train.size),
    }
    if usable_train.size < 30 or usable_test.size < 8:
        payload["skipped_reason"] = "insufficient_finite_labels"
        return payload, None
    overrides: dict[str, Any] = {}
    if horizon in ("1d", "7d") and usable_train.size >= 400:
        overrides = {
            "num_leaves": 15,
            "min_child_samples": 100 if horizon == "7d" else 80,
            "colsample_bytree": 0.65,
            "subsample": 0.70,
            "reg_lambda": 12.0,
            "learning_rate": 0.02,
        }
    metrics, model = _regression_block(
        features[usable_train],
        labels[usable_train],
        features[usable_val] if usable_val.size else None,
        labels[usable_val] if usable_val.size else None,
        features[usable_test],
        labels[usable_test],
        n_estimators=int(n_estimators),
        early_stopping_rounds=int(early_stopping_rounds),
        n_jobs=int(n_jobs),
        feature_names=FULL_FEATURE_NAMES,
        threshold_bps=float(threshold_bps),
        lgbm_overrides=overrides,
    )
    payload.update(metrics)
    return payload, model


def train_submarket_spread_models(
    dataset: CausalBarDataset,
    *,
    keys: Sequence[str] = SUBMARKET_KEYS,
    train_frac: float = DEFAULT_TRAIN_FRACTION,
    val_frac: float = DEFAULT_VAL_FRACTION,
    embargo_seconds: int = DEFAULT_EMBARGO_SECONDS,
    n_estimators: int = SUBMARKET_ESTIMATORS,
    early_stopping_rounds: int = 25,
    n_jobs: int = 4,
    min_model_rows: int = 200,
    reference_price_toman: float = REFERENCE_PRICE_TOMAN,
) -> dict[str, Any]:
    """Fair-value spread estimators for the six private submarkets.

    The predictors are the exogenous structural set plus the lagged
    ``PAPER_NORMAL TOMORROW`` carry, so each model explains where that submarket
    *should* trade rather than restating its own concurrent spread.
    """

    report: dict[str, Any] = {"enabled": bool(len(dataset)), "submarkets": {}}
    models: dict[str, Any] = {}
    toman_per_bps = float(reference_price_toman) / BPS
    if len(dataset) == 0:
        report["reason"] = "empty_dataset"
        return {"report": jsonable(report), "models": models, "raw_report": report}
    names = list(EXOGENOUS_STRUCTURAL_FEATURE_NAMES) + ["lagged_today_tmr_carry_bps"]
    features = design_matrix(dataset, names)
    epochs = np.asarray(dataset.bar_end_epoch, dtype=np.int64)
    for key in keys:
        block = _submarket_block(
            dataset,
            epochs,
            features,
            names,
            key,
            train_frac=train_frac,
            val_frac=val_frac,
            embargo_seconds=embargo_seconds,
            n_estimators=n_estimators,
            early_stopping_rounds=early_stopping_rounds,
            n_jobs=n_jobs,
            min_model_rows=min_model_rows,
            toman_per_bps=toman_per_bps,
        )
        model = block.pop("_model", None)
        if model is not None:
            models[f"submarket_{key}"] = model
        report["submarkets"][key] = block
    report["trained_submarkets"] = sorted(
        key[len("submarket_") :] for key in models
    )
    return {"report": jsonable(report), "models": models, "raw_report": report}


def _submarket_block(
    dataset: CausalBarDataset,
    epochs: np.ndarray,
    features: np.ndarray,
    names: Sequence[str],
    key: str,
    *,
    train_frac: float,
    val_frac: float,
    embargo_seconds: int,
    n_estimators: int,
    early_stopping_rounds: int,
    n_jobs: int,
    min_model_rows: int,
    toman_per_bps: float,
) -> dict[str, Any]:
    """Fit (or gracefully fall back for) one submarket spread model."""

    labels = np.asarray(dataset.submarket_spread(key), dtype=np.float64)
    block: dict[str, Any] = {"submarket": key, "feature_count": len(names)}
    if labels.size != epochs.size:
        block["enabled"] = False
        block["skipped_reason"] = "missing_submarket_labels"
        return block
    usable = np.isfinite(labels)
    rows = int(usable.sum())
    block["observed_rows"] = rows
    block["median_spread_bps"] = float(np.median(labels[usable])) if rows else None
    if rows < 50:
        block["enabled"] = False
        block["skipped_reason"] = "insufficient_submarket_offers"
        return block
    sub_epochs = epochs[usable]
    sub_labels = labels[usable]
    sub_features = features[usable]
    try:
        train_idx, val_idx, test_idx = purged_chronological_split(
            sub_epochs,
            train_frac=train_frac,
            val_frac=val_frac,
            embargo_seconds=int(embargo_seconds),
        )
    except ValueError as exc:
        block["enabled"] = False
        block["skipped_reason"] = f"purged_split_unavailable: {exc}"
        return block
    train_x, train_y = sub_features[train_idx], sub_labels[train_idx]
    test_x, test_y = sub_features[test_idx], sub_labels[test_idx]
    block.update(
        {
            "enabled": True,
            "train_rows": int(train_idx.size),
            "val_rows": int(val_idx.size),
            "test_rows": int(test_idx.size),
            "embargo_seconds": int(embargo_seconds),
            "train_end_epoch": int(sub_epochs[train_idx[-1]]),
            "test_start_epoch": int(sub_epochs[test_idx[0]]),
        }
    )
    if train_y.size < 30 or test_y.size < 8:
        block["enabled"] = False
        block["skipped_reason"] = "insufficient_spread_rows"
        return block
    if train_y.size < int(min_model_rows):
        median_value = float(np.median(train_y))
        carry_column = names.index("lagged_today_tmr_carry_bps")
        carry = train_x[:, carry_column]
        usable_carry = np.isfinite(carry)
        slope = 0.0
        intercept = median_value
        if usable_carry.sum() >= 20 and float(np.std(carry[usable_carry])) > 1e-9:
            slope, intercept = np.polyfit(carry[usable_carry], train_y[usable_carry], 1)
        test_carry = test_x[:, carry_column]
        predicted = np.where(
            np.isfinite(test_carry), intercept + slope * test_carry, median_value
        )
        error = float(np.mean(np.abs(predicted - test_y)))
        block.update(
            {
                "model": "fallback_median_plus_carry_linear",
                "median_train_spread_bps": median_value,
                "carry_slope": float(slope),
                "carry_intercept": float(intercept),
                "mae_bps": error,
                "mae_toman": error * toman_per_bps,
            }
        )
        return block
    model = _fit(
        _lgbm({"num_leaves": 15, "min_child_samples": 20}, n_estimators, n_jobs),
        train_x,
        train_y,
        sub_features[val_idx] if val_idx.size else None,
        sub_labels[val_idx] if val_idx.size else None,
        early_stopping_rounds,
    )
    predicted = model.predict(test_x)
    error = float(np.mean(np.abs(predicted - test_y)))
    top_sub_predictors, sub_families = _top_shap_predictors(
        model, test_x, names, limit=8
    )
    block.update(
        {
            "model": "lightgbm_huber_submarket_spread",
            "best_iteration": int(getattr(model, "best_iteration_", 0) or 0),
            "mae_bps": error,
            "mae_toman": error * toman_per_bps,
            "ic_spearman": _spearman(predicted, test_y),
            "top_leading_predictors": top_sub_predictors,
            "family_importance": sub_families,
            "_model": model,
        }
    )
    return block


# ---------------------------------------------------------------------------
# V2: forensic syndicate-pulse surveillance
# ---------------------------------------------------------------------------


def _jalali_label(epoch: float) -> str:
    """Jalali ``YYYY-MM-DD`` label of a Tehran-local instant."""

    tehran = tehran_datetime(float(epoch))
    year, month, day = gregorian_to_jalali(tehran.year, tehran.month, tehran.day)
    return f"{year:04d}-{month:02d}-{day:02d}"


def _tehran_day_index(epoch: float, cache: dict[int, int]) -> int:
    """Tehran-local day number, memoised per UTC day."""

    utc_day = int(epoch) // 86_400
    cached = cache.get(utc_day)
    if cached is None:
        local = tehran_datetime(int(epoch)).toordinal()
        cache[utc_day] = local
        return local
    return cached


def _t_stat(values: np.ndarray) -> float:
    """Student t statistic of a mean, ``0.0`` when the sample is degenerate."""

    if values.size < 3:
        return 0.0
    mean = float(np.mean(values))
    stdev = float(np.std(values, ddof=1))
    if stdev <= 1e-12:
        return 0.0
    return mean / (stdev / math.sqrt(float(values.size)))


def _parity_forward_return(
    dataset: CausalBarDataset, horizon_seconds: int, tolerance_seconds: int
) -> np.ndarray:
    """Parity (fair-value) log return over one horizon, ``nan`` when unmatured."""

    epochs = np.asarray(dataset.bar_end_epoch, dtype=np.int64)
    parity = np.asarray(dataset.parity_price_toman, dtype=np.float64)
    positions = _forward_nearest_positions(epochs, horizon_seconds, tolerance_seconds)
    out = np.full(epochs.size, np.nan, dtype=np.float64)
    for index in range(epochs.size):
        position = int(positions[index])
        if position < 0:
            continue
        future = parity[position]
        current = parity[index]
        if future > 0.0 and current > 0.0:
            out[index] = BPS * math.log(future / current)
    return out


def _motif_label(motif: tuple) -> str:
    trade_form, settlement, side, lot, ending = motif
    ending_int = int(ending)
    if ending_int == 10:
        suffix = "5k_odd"
    elif ending_int >= 11 or ending_int < 0:
        suffix = "UNKNOWN"
    else:
        suffix = f"{ending_int * 10:02d}k"
    return f"{trade_form}|{settlement}|{side}|lot={lot}|end={suffix}"


def _classify_motif(motif: tuple, mean_excess_bps: float) -> str:
    """Name the forensic archetype of one persistent abnormal motif."""

    trade_form, settlement, side, lot, ending = motif
    if side == "SELL" and mean_excess_bps > 0.0:
        return "CONTRARIAN_SELL_TRAP_OR_SPOOF"
    if side == "BUY" and int(lot) >= 2 and mean_excess_bps > 0.0:
        return "WHALE_BUY_IGNITION"
    if trade_form == "PHYSICAL" and settlement == "TODAY" and mean_excess_bps < 0.0:
        return "CASH_LIQUIDATION"
    if int(ending) not in (0, 5) and int(ending) <= 10:
        return "ODD_DIGIT_CODE"
    return "OTHER"


def analyze_forensic_pulses(
    offers: Sequence[ScrubbedOfferTick],
    dataset: CausalBarDataset,
    *,
    min_occurrences: int = FORENSIC_MIN_OCCURRENCES,
    block_days: int = FORENSIC_REGIME_BLOCK_DAYS,
    top_n: int = 20,
    ignition_threshold_bps: float = FORENSIC_IGNITION_THRESHOLD_BPS,
) -> dict[str, Any]:
    """Forensic surveillance over the raw offers and the causal bar matrix.

    Three artefacts are produced:

    * ``persistent_abnormal_motifs`` - motif codes ranked by ``|t|`` on
      daily-demeaned 15m and 2h *excess* returns (channel minus parity), each
      labelled with its forensic archetype;
    * ``rotating_regime_motifs`` - codes whose 5-day block ``t`` statistic flips
      from ``>= +3`` to ``<= -3``, with Jalali window dates and autocorrelations;
    * ``silent_ignition_audit`` - bars where the private channel moved while XAU
      and Herat were flat, split into *persisted* (informed) and *reverted*
      (manipulative squeeze) outcomes.
    """

    report: dict[str, Any] = {
        "enabled": bool(len(offers) and len(dataset)),
        "offers_analyzed": int(len(offers)),
        "bars": int(len(dataset)),
        "min_occurrences": int(min_occurrences),
        "block_days": int(block_days),
        "persistent_abnormal_motifs": [],
        "rotating_regime_motifs": [],
        "silent_ignition_audit": {"enabled": False},
    }
    if not report["enabled"]:
        report["reason"] = "empty_offers_or_dataset"
        return report

    epochs = np.asarray(dataset.bar_end_epoch, dtype=np.int64)
    bar_count = int(epochs.size)
    horizon_map = {
        name: (seconds, tolerance) for name, seconds, tolerance in FORWARD_HORIZONS
    }
    excess: dict[str, np.ndarray] = {}
    for name in ("15m", "2h", "1d"):
        seconds, tolerance = horizon_map[name]
        price_return = np.asarray(dataset.forward_price_return(name), dtype=np.float64)
        if price_return.size != bar_count:
            continue
        excess[name] = price_return - _parity_forward_return(
            dataset, seconds, tolerance
        )

    day_cache: dict[int, int] = {}
    # Market-wide daily drift per horizon: subtracting *this* keeps each motif's
    # persistent deviation while removing the common calendar/trading-day level.
    day_means: dict[str, dict[int, float]] = {}
    for name, series in excess.items():
        buckets: dict[int, list[float]] = {}
        for position, value in enumerate(series.tolist()):
            if not math.isfinite(value):
                continue
            day = _tehran_day_index(float(epochs[position]), day_cache)
            buckets.setdefault(day, []).append(value)
        day_means[name] = {
            day: sum(values) / len(values) for day, values in buckets.items()
        }
    motif_series: dict[tuple, dict[str, list[float]]] = {}
    motif_blocks: dict[tuple, dict[str, list[float]]] = {}
    first_epoch = float(epochs[0])
    block_seconds = float(int(block_days) * 86_400)
    for offer in offers:
        if offer.scrub_status == "QUARANTINED_OUTLIER":
            continue
        occurred = float(offer.occurred_epoch)
        position = int(np.searchsorted(epochs, int(occurred), side="left"))
        if position >= bar_count:
            continue
        price = 0.0 if offer.clean_price_toman is None else float(offer.clean_price_toman)
        motif = (
            str(offer.trade_form),
            str(offer.settlement),
            str(offer.side),
            _forensic_lot(offer.quantity),
            price_ending_bucket(price),
        )
        day = _tehran_day_index(occurred, day_cache)
        block = int((occurred - first_epoch) // block_seconds)
        bucket = motif_series.get(motif)
        if bucket is None:
            bucket = {"15m": [], "2h": []}
            motif_series[motif] = bucket
            motif_blocks[motif] = {"15m": [], "15m_block": []}
        for name in ("15m", "2h"):
            series = excess.get(name)
            if series is None:
                continue
            value = float(series[position])
            if not math.isfinite(value):
                continue
            bucket[name].append(value - day_means[name].get(day, 0.0))
        series_15 = excess.get("15m")
        if series_15 is not None and math.isfinite(float(series_15[position])):
            motif_blocks[motif]["15m"].append(
                float(series_15[position]) - day_means["15m"].get(day, 0.0)
            )
            motif_blocks[motif]["15m_block"].append(block)

    report["persistent_abnormal_motifs"] = _persistent_motifs(
        motif_series, min_occurrences=min_occurrences, top_n=top_n
    )
    report["rotating_regime_motifs"] = _rotating_motifs(
        motif_blocks,
        first_epoch=first_epoch,
        block_seconds=block_seconds,
        min_occurrences=min_occurrences,
        top_n=top_n,
    )
    report["silent_ignition_audit"] = _silent_ignition_audit(
        dataset, excess, threshold_bps=ignition_threshold_bps
    )
    return report


def _forensic_lot(quantity: float | None) -> int:
    if not quantity or quantity <= 0.0:
        return 0
    return min(3, max(1, int(quantity + 0.5)))


def _persistent_motifs(
    motif_series: Mapping[tuple, dict[str, list[float]]],
    *,
    min_occurrences: int,
    top_n: int,
) -> list[dict[str, Any]]:
    """Rank motifs by ``|t|`` on daily-demeaned 15m and 2h excess returns."""

    rows: list[dict[str, Any]] = []
    for motif, bucket in motif_series.items():
        total = max(len(bucket["15m"]), len(bucket["2h"]))
        if total < int(min_occurrences):
            continue
        row: dict[str, Any] = {
            "motif": _motif_label(motif),
            "trade_form": motif[0],
            "settlement": motif[1],
            "side": motif[2],
            "lot": int(motif[3]),
            "ending_bucket": int(motif[4]),
            "occurrences": int(total),
        }
        for name in ("15m", "2h"):
            values = np.asarray(bucket[name], dtype=np.float64)
            if values.size < 30:
                row[f"excess_{name}_bps"] = None
                row[f"t_stat_{name}"] = 0.0
                continue
            row[f"excess_{name}_bps"] = float(np.mean(values))
            row[f"t_stat_{name}"] = float(_t_stat(values))
        row["abs_t_stat"] = max(
            abs(row.get("t_stat_15m") or 0.0), abs(row.get("t_stat_2h") or 0.0)
        )
        row["classification"] = _classify_motif(
            motif, float(row.get("excess_15m_bps") or 0.0)
        )
        rows.append(row)
    rows.sort(key=lambda row: row["abs_t_stat"], reverse=True)
    return rows[:top_n]


def _rotating_motifs(
    motif_blocks: Mapping[tuple, dict[str, list[float]]],
    *,
    first_epoch: float,
    block_seconds: float,
    min_occurrences: int,
    top_n: int,
) -> list[dict[str, Any]]:
    """Motifs whose 5-day block ``t`` statistic flips sign significantly."""

    rows: list[dict[str, Any]] = []
    for motif, bucket in motif_blocks.items():
        values = np.asarray(bucket["15m"], dtype=np.float64)
        if values.size < int(min_occurrences):
            continue
        blocks = np.asarray(bucket["15m_block"], dtype=np.int64)
        distinct = sorted({int(value) for value in blocks.tolist()})
        if len(distinct) < 2:
            continue
        means: list[float] = []
        windows: list[dict[str, Any]] = []
        extreme_high = -1e9
        extreme_low = 1e9
        for block in distinct:
            block_values = values[blocks == block]
            if block_values.size < 10:
                means.append(float("nan"))
                continue
            mean = float(np.mean(block_values))
            t_value = float(_t_stat(block_values))
            means.append(mean)
            extreme_high = max(extreme_high, t_value)
            extreme_low = min(extreme_low, t_value)
            start_epoch = first_epoch + block * block_seconds
            windows.append(
                {
                    "block": int(block),
                    "jalali_start_date": _jalali_label(start_epoch),
                    "jalali_end_date": _jalali_label(
                        start_epoch + block_seconds - 1
                    ),
                    "count": int(block_values.size),
                    "mean_excess_15m_bps": mean,
                    "t_stat": t_value,
                }
            )
        if (
            extreme_high < FORENSIC_ROTATION_TSTAT
            or extreme_low > -FORENSIC_ROTATION_TSTAT
        ):
            continue
        rows.append(
            {
                "motif": _motif_label(motif),
                "trade_form": motif[0],
                "settlement": motif[1],
                "side": motif[2],
                "lot": int(motif[3]),
                "ending_bucket": int(motif[4]),
                "occurrences": int(values.size),
                "max_5d_tstat": float(extreme_high),
                "min_5d_tstat": float(extreme_low),
                "active_windows": windows,
                "lag1_5d_autocorr": _lagged_correlation(means, 1),
                "periodic_lag_autocorr": _lagged_correlation(means, 7),
            }
        )
    rows.sort(
        key=lambda row: row["max_5d_tstat"] - row["min_5d_tstat"], reverse=True
    )
    return rows[:top_n]


def _lagged_correlation(values: Sequence[float], lag: int) -> float | None:
    """Pearson autocorrelation at ``lag`` blocks (``None`` when undefined)."""

    usable = [value for value in values if math.isfinite(value)]
    if len(usable) <= lag + 2:
        return None
    left = np.asarray(usable[:-lag], dtype=np.float64)
    right = np.asarray(usable[lag:], dtype=np.float64)
    if left.size < 3 or float(np.std(left)) <= 1e-12 or float(np.std(right)) <= 1e-12:
        return None
    correlation = float(np.corrcoef(left, right)[0, 1])
    return correlation if math.isfinite(correlation) else None


def _silent_ignition_audit(
    dataset: CausalBarDataset,
    excess: Mapping[str, np.ndarray],
    *,
    threshold_bps: float,
) -> dict[str, Any]:
    """Persisted vs reverted private-channel ignitions while parity was flat."""

    ignition = np.asarray(
        dataset.feature("unexplained_channel_ignition_15m_bps"), dtype=np.float64
    )
    if ignition.size != len(dataset):
        return {"enabled": False, "reason": "missing_ignition_feature"}
    total_bars = int(ignition.size)
    mask = np.isfinite(ignition) & (np.abs(ignition) >= float(threshold_bps))
    candidates = int(mask.sum())
    epochs = np.asarray(dataset.bar_end_epoch, dtype=np.int64)
    report: dict[str, Any] = {
        "enabled": True,
        "threshold_bps": float(threshold_bps),
        "bars": total_bars,
        "candidate_bars": candidates,
        "candidate_share_pct": (100.0 * candidates / total_bars if total_bars else 0.0),
        "excess_horizons_available": sorted(excess),
    }
    if candidates == 0:
        report.update(
            {
                "persisted_bars": 0,
                "persisted_share_pct": 0.0,
                "reverted_within_2h_bars": 0,
                "reverted_share_pct": 0.0,
                "mean_abs_ignition_bps": 0.0,
                "examples": [],
            }
        )
        return report
    direction = np.sign(ignition[mask])
    two_hour = np.asarray(dataset.forward_price_return("2h"), dtype=np.float64)
    one_day = np.asarray(dataset.forward_price_return("1d"), dtype=np.float64)
    two_hour_values = (
        two_hour[mask] if two_hour.size == total_bars else np.full(candidates, np.nan)
    )
    one_day_values = (
        one_day[mask] if one_day.size == total_bars else np.full(candidates, np.nan)
    )
    finite_2h = np.isfinite(two_hour_values)
    finite_1d = np.isfinite(one_day_values)
    persisted = (
        finite_2h
        & finite_1d
        & (np.sign(two_hour_values) == direction)
        & (np.sign(one_day_values) == direction)
    )
    reverted = finite_2h & (np.sign(two_hour_values) == -direction)
    magnitudes = np.abs(ignition[mask])
    order = np.argsort(-magnitudes)[:10]
    candidate_epochs = epochs[mask]
    examples = [
        {
            "bar_end_epoch": int(candidate_epochs[position]),
            "jalali_date": _jalali_label(float(candidate_epochs[position])),
            "ignition_bps": float(ignition[mask][position]),
            "return_2h_bps": (
                float(two_hour_values[position])
                if finite_2h[position]
                else None
            ),
            "return_1d_bps": (
                float(one_day_values[position]) if finite_1d[position] else None
            ),
        }
        for position in order
    ]
    report.update(
        {
            "persisted_bars": int(persisted.sum()),
            "persisted_share_pct": 100.0 * float(persisted.sum()) / candidates,
            "reverted_within_2h_bars": int(reverted.sum()),
            "reverted_share_pct": 100.0 * float(reverted.sum()) / candidates,
            "mean_abs_ignition_bps": float(np.mean(magnitudes)),
            "mean_signed_ignition_bps": float(np.mean(ignition[mask])),
            "examples": examples,
        }
    )
    return report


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
        "causal_state_feature_names": list(CAUSAL_AUTOREGRESSIVE_STATE_FEATURES),
        "autoregressive_feature_names": list(AUTOREGRESSIVE_FEATURE_NAMES),
        "micro_pulse_feature_names": list(MICRO_PULSE_AND_IGNITION_FEATURES),
        "adaptive_motif_feature_names": list(
            ADAPTIVE_ROTATING_MOTIF_SCORES_FEATURES
        ),
        "multi_scale_feature_names": list(MULTI_SCALE_HORIZON_STATE_FEATURES),
        "full_feature_names": list(FULL_FEATURE_NAMES),
        "feature_count": {
            "structural": len(STRUCTURAL_FEATURE_NAMES),
            "autoregressive": len(AUTOREGRESSIVE_FEATURE_NAMES),
            "full": len(FULL_FEATURE_NAMES),
        },
        "targets": {
            "target_basis_bps": "10000 * ln(bar_price_toman / parity_price_toman)",
            "target_basis_toman": "bar_price_toman - parity_price_toman",
            "target_fwd_basis_change_15m_bps": (
                "target_basis_bps(t + 900) - target_basis_bps(t)"
            ),
            "forward_basis_change_bps": {
                name: f"nearest active bar to t + {seconds}s (+-{tolerance}s)"
                for name, seconds, tolerance in FORWARD_HORIZONS
            },
            "forward_price_return_bps": {
                name: f"10000 * ln(P(nearest t + {seconds}s) / P(t))"
                for name, seconds, tolerance in FORWARD_HORIZONS
            },
            "submarket_spread_bps": {
                key: (
                    "10000 * ln(P_sub / P_PAPER_NORMAL_TOMORROW) inside "
                    "(t - bar_seconds, t]"
                )
                for key in SUBMARKET_KEYS
            },
        },
        "causality": {
            "target_bar": "(t - bar_seconds, t]",
            "external_quote_rule": "max(occurred_epoch, available_epoch) <= t",
            "channel_feature_rule": (
                "max(occurred_epoch, available_epoch) <= t - bar_seconds"
            ),
            "adaptive_motif_maturation_rule": (
                "bucket b ending at u enters the motif ledger only when "
                "u + horizon <= t - bar_seconds"
            ),
            "purged_embargo_seconds": DEFAULT_EMBARGO_SECONDS,
            "horizon_specs": {
                name: {
                    "horizon_seconds": spec[0],
                    "embargo_seconds": spec[1],
                    "directional_move_threshold_bps": spec[2],
                }
                for name, spec in HORIZON_SPECS.items()
            },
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
    offers: Sequence[ScrubbedOfferTick] | None = None,
    run_multi_horizon: bool = True,
    run_submarket_models: bool = True,
    run_forensic_analysis: bool = True,
    v2_n_estimators: int | None = None,
    log: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    """Train the three models, attribute Model A with TreeSHAP, and report.

    Returns a strict-JSON-ready dictionary.  The caller owns every side effect
    (writing files, choosing an isolated research directory).

    The V2 suite (``15m``/``2h``/``1d``/``7d`` horizon models, the six submarket
    spread models, and the forensic syndicate-pulse analyzer) is trained on the
    same causal matrix with a deliberately lighter booster budget so the CLI
    stays inside its runtime contract.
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
    v2_estimators = (
        int(v2_n_estimators)
        if v2_n_estimators is not None
        else min(int(n_estimators), V2_SUITE_ESTIMATOR_CAP)
    )
    multi_horizon: dict[str, Any] = {"enabled": False, "reason": "disabled"}
    submarket_models: dict[str, Any] = {"enabled": False, "reason": "disabled"}
    forensic: dict[str, Any] = {"enabled": False, "reason": "not_requested"}
    v2_models: dict[str, Any] = {}
    if run_multi_horizon:
        horizon_result = train_multi_horizon_models(
            dataset,
            train_frac=train_frac,
            val_frac=val_frac,
            n_estimators=v2_estimators,
            n_jobs=n_jobs,
        )
        multi_horizon = horizon_result["raw_report"]
        v2_models.update(horizon_result["models"])
    if run_submarket_models:
        submarket_result = train_submarket_spread_models(
            dataset,
            train_frac=train_frac,
            val_frac=val_frac,
            embargo_seconds=embargo_seconds,
            n_estimators=v2_estimators,
            n_jobs=n_jobs,
        )
        submarket_models = submarket_result["raw_report"]
        v2_models.update(submarket_result["models"])
    if run_forensic_analysis:
        forensic = analyze_forensic_pulses(offers or (), dataset)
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
        "multi_horizon_models": multi_horizon,
        "submarket_spread_models": submarket_models,
        "forensic_syndicate_pulse_report": forensic,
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
    fitted.update(v2_models)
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

# Every V2 booster keeps its own research-local filename: the four horizon
# basis-change models, the four horizon price-return models, and the six
# submarket spread models.
V2_MODEL_PREFIXES: tuple[str, ...] = ("model_forecast_", "model_price_ret_", "submarket_")


def artifact_filename(key: str) -> str | None:
    """Booster filename for a model key, or ``None`` when it is not persisted."""

    if key in MODEL_FILENAMES:
        return MODEL_FILENAMES[key]
    if key.startswith(V2_MODEL_PREFIXES):
        return f"{key}.txt"
    return None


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
    for key, model in result["models"].items():
        filename = artifact_filename(key)
        if model is None or filename is None:
            continue
        model_path = target / filename
        model.booster_.save_model(str(model_path))
        written[key] = str(model_path)
    return written
