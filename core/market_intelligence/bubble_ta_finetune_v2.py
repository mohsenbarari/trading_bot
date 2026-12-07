"""Isolated AI-guided Forensic Fine-Tuning V2 + strict 10-day cutoff benchmark.

Combines four empirically validated improvements without modifying any live
Shadow bundles or production runtime code:

1. **Causal Monotonic Quote Filter** (``filter_monotonic_quote_grids``):
   Prevents late-persisted backfill quotes (``persisted_epoch >> occurred_epoch``)
   from overwriting fresher quotes in ``asof_quote``.
2. **Stationary Bubble Dynamics + L1-Regularized LightGBM**:
   Replaces drifting raw parity/bubble levels with stationary bubble returns,
   rolling z-scores, and spread differences, trained with regularized ``regression_l1``
   and shrunk intraday/overnight ensemble weights (``min_weight_sum=0.0``).
3. **De-Biased TA Signals** (``HERAT_PAPER_TOMORROW`` & ``XAUUSD``):
   Replaces biased 3-month OLS intercepts with median-centered zero-intercept
   ``RidgeCV`` plus 30-day time-decayed ``regression_l1`` LightGBM.
4. **Learned Complementary Joint V2 Combiner**:
   Combines clean stationary Bubble V2, de-biased Herat/XAU TA signals (strictly
   OOF across training), and causal 45-day Tehran clock-hour priors to predict
   Abshodeh return and Toman target price.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import math
from pathlib import Path
import tempfile
from typing import Any, Callable, Sequence
import warnings

import numpy as np
from scipy.optimize import minimize
from sklearn.linear_model import RidgeCV

from core.market_intelligence import bubble_lab_tape as tape_mod
from core.market_intelligence.bubble_lab_calendar import (
    HorizonLabels,
    horizon_spec,
    label_trading_time_horizons,
    nonoverlapping_indices,
    transition_codes,
)
from core.market_intelligence.bubble_lab_dual_memory import (
    evaluate_dual_memory_from_frozen_specs,
    fit_control_model_params,
    predict_control_from_params,
    time_decayed_pattern_lift,
)
from core.market_intelligence.bubble_lab_models import (
    PAST_STATE_MAX_OVERNIGHT_WEIGHT,
    _solve_shrunk_mae_weights,
    fit_lightgbm,
)
from core.market_intelligence.bubble_lab_patterns import (
    bar_event_aggregates,
    build_token_streams,
    evaluate_frozen_patterns,
    fit_control_baseline,
    iso_weeks,
    mine_atomic_events,
    mine_composite_patterns,
    mine_gapped_sequences,
    mine_stumpy_motifs,
    score_candidates,
    serialize_pattern_specs,
)
from core.market_intelligence.bubble_lab_shadow import (
    DUAL_MEMORY_HORIZONS,
    SHADOW_PASS_HORIZONS,
    _apply_past_state_table,
    _design_for_horizon,
    _fit_past_state_table,
)
from core.market_intelligence.bubble_lab_tape import EventTape, LabBarDataset
from core.market_intelligence.ta_lab_ai import (
    NON_STATIONARY_ML_EXCLUDE,
    REGIME_ENSEMBLE,
    REGIME_NAMES,
    RULE_INPUTS,
    TA_RULE,
    CausalRegimeHMM,
    forward_return_bps,
)
from core.market_intelligence.ta_lab_data import (
    ALL_ASSETS,
    DEFAULT_OHLCV_DB,
    TIMEFRAME_SECONDS,
    AssetBars,
    load_asset_bars,
)
from core.market_intelligence.ta_lab_shadow import (
    JOINT_HORIZON_PAIRS,
    assemble_asset_base,
    compute_complementary_joint_forecast,
    predict_from_frozen_entry,
    train_ta_shadow_bundle,
    with_horizon_analogs,
)

TEHRAN_TZ = timezone(timedelta(hours=3, minutes=30))
DRIFTING_QUOTE_FEATURES: frozenset[str] = frozenset(
    {"union_to_parity_bps", "gold_aggregate_to_parity_bps"}
)
STATIONARY_FEATURE_PREFIX: tuple[str, ...] = (
    "bubble_vs_recent_center_bps",
    "bubble_ret_15m_bps",
    "bubble_ret_60m_bps",
    "bubble_ret_240m_bps",
    "bubble_z_48",
    "bubble_z_288",
    "union_minus_bubble_bps",
    "gold_aggregate_minus_bubble_bps",
    "tehran_hour_sin",
    "tehran_hour_cos",
    "tehran_session_progress",
)

PART_A_ARMS: tuple[str, ...] = (
    "zero_change",
    "current_live_v1",
    "clean_quotes_v1",
    "finetuned_v2",
)
PART_B_STRATEGIES: tuple[str, ...] = (
    "zero_change",
    "current_bubble_only_v1",
    "ta_abshodeh_only",
    "current_joint_v1",
    "finetuned_bubble_only_v2",
    "finetuned_joint_v2_meta",
    "finetuned_joint_v2_direct_lgbm",
    "finetuned_joint_v2_ensemble",
)


def _rolling_zscore_causal(values: np.ndarray, window: int) -> np.ndarray:
    """Trailing causal rolling z-score computed via cumulative sums."""

    x = np.asarray(values, dtype=np.float64)
    n = x.shape[0]
    if n == 0:
        return np.zeros(0, dtype=np.float64)
    cs = np.concatenate([[0.0], np.cumsum(x)])
    cs2 = np.concatenate([[0.0], np.cumsum(x * x)])
    ar = np.arange(n, dtype=np.int64)
    st = np.maximum(0, ar - int(window) + 1)
    cnt = (ar - st + 1).astype(np.float64)
    mu = (cs[ar + 1] - cs[st]) / cnt
    var = np.maximum((cs2[ar + 1] - cs2[st]) / cnt - mu * mu, 1.0)
    return (x - mu) / np.sqrt(var)


def filter_monotonic_quote_grids(
    grids: dict[str, tuple[np.ndarray, np.ndarray]],
    occurred_grids: dict[str, np.ndarray],
) -> tuple[
    dict[str, tuple[np.ndarray, np.ndarray]],
    dict[str, np.ndarray],
    dict[str, dict[str, int]],
]:
    """Keep only causally monotonic ``occurred_epoch`` quotes per series.

    After quotes are sorted by ``known_epoch``, late-persisted historical
    backfills satisfy ``occurred[i] < running_max(occurred[:i])`` and would
    otherwise overwrite fresher prices in ``asof_quote``. Filtering them out is
    O(N) and strictly backward-looking.
    """

    clean_grids: dict[str, tuple[np.ndarray, np.ndarray]] = {}
    clean_occ: dict[str, np.ndarray] = {}
    stats: dict[str, dict[str, int]] = {}
    for name, (times, prices) in grids.items():
        occ = np.asarray(occurred_grids.get(name, np.empty(0)), dtype=np.float64)
        total = int(times.shape[0])
        if total <= 1 or occ.shape[0] != total:
            clean_grids[name] = (
                np.ascontiguousarray(times),
                np.ascontiguousarray(prices),
            )
            clean_occ[name] = np.ascontiguousarray(occ)
            stats[name] = {"total": total, "kept": total, "dropped": 0}
            continue
        run_max = np.maximum.accumulate(occ)
        keep = np.ones(total, dtype=bool)
        keep[1:] = occ[1:] >= run_max[:-1]
        kept = int(np.count_nonzero(keep))
        clean_grids[name] = (
            np.ascontiguousarray(times[keep]),
            np.ascontiguousarray(prices[keep]),
        )
        clean_occ[name] = np.ascontiguousarray(occ[keep])
        stats[name] = {"total": total, "kept": kept, "dropped": total - kept}
    return clean_grids, clean_occ, stats


def build_clean_tape_and_dataset(
    offers_parquet: str | Path,
    quotes_parquet: str | Path,
) -> tuple[EventTape, LabBarDataset, dict[str, dict[str, int]]]:
    """Build ``EventTape`` and ``LabBarDataset`` using strictly monotonic quotes."""

    orig_loader = tape_mod.load_quote_grids
    captured_stats: dict[str, dict[str, int]] = {}

    def _clean_loader(
        qpath: str | Path, *, start_epoch: float | None = None
    ) -> tuple[dict[str, tuple[np.ndarray, np.ndarray]], dict[str, np.ndarray]]:
        grids, occ_grids = orig_loader(qpath, start_epoch=start_epoch)
        c_grids, c_occ, stats = filter_monotonic_quote_grids(grids, occ_grids)
        captured_stats.update(stats)
        return c_grids, c_occ

    tape_mod.load_quote_grids = _clean_loader
    try:
        tape = tape_mod.build_unified_event_tape(offers_parquet, quotes_parquet)
        dataset = tape_mod.build_lab_bar_dataset(tape)
    finally:
        tape_mod.load_quote_grids = orig_loader
    return tape, dataset, captured_stats


def compute_stationary_bubble_features(
    dataset: LabBarDataset,
) -> tuple[tuple[str, ...], np.ndarray]:
    """Build stationary bubble dynamics + non-drifting quote feature block."""

    n = dataset.n_bars
    bub = np.asarray(dataset.bubble_bps, dtype=np.float64)
    b15 = np.zeros(n, dtype=np.float64)
    b60 = np.zeros(n, dtype=np.float64)
    b240 = np.zeros(n, dtype=np.float64)
    if n > 3:
        b15[3:] = bub[3:] - bub[:-3]
    if n > 12:
        b60[12:] = bub[12:] - bub[:-12]
    if n > 48:
        b240[48:] = bub[48:] - bub[:-48]
    bz48 = _rolling_zscore_causal(bub, 48)
    bz288 = _rolling_zscore_causal(bub, 288)
    union_minus = dataset.column("union_to_parity_bps").astype(np.float64) - bub
    agg_minus = dataset.column("gold_aggregate_to_parity_bps").astype(np.float64) - bub

    stat_quote_names = tuple(
        nm for nm in dataset.quote_feature_names if nm not in DRIFTING_QUOTE_FEATURES
    )
    cols = [
        dataset.column("bubble_vs_recent_center_bps").astype(np.float64),
        b15,
        b60,
        b240,
        bz48,
        bz288,
        union_minus,
        agg_minus,
        dataset.column("tehran_hour_sin").astype(np.float64),
        dataset.column("tehran_hour_cos").astype(np.float64),
        dataset.column("tehran_session_progress").astype(np.float64),
    ]
    mat_parts = [np.column_stack(cols)]
    if stat_quote_names:
        mat_parts.append(dataset.matrix(stat_quote_names).astype(np.float64))
    mat = np.nan_to_num(np.hstack(mat_parts), nan=0.0, posinf=0.0, neginf=0.0).astype(
        np.float32
    )
    names = STATIONARY_FEATURE_PREFIX + stat_quote_names
    return names, mat


def compute_causal_clock_prior(
    bar_epochs: np.ndarray,
    target_ret_bps: np.ndarray,
    maturity_epochs: np.ndarray,
    *,
    half_life_days: float = 45.0,
    prior_weight: float = 12.0,
) -> np.ndarray:
    """Strictly causal exponentially decayed Tehran hour-of-day prior."""

    epochs = np.asarray(bar_epochs, dtype=np.int64)
    y = np.asarray(target_ret_bps, dtype=np.float64)
    mat_ep = np.asarray(maturity_epochs, dtype=np.int64)
    n = int(epochs.shape[0])
    out = np.zeros(n, dtype=np.float64)
    if n == 0:
        return out

    hours = np.array(
        [datetime.fromtimestamp(int(ep), TEHRAN_TZ).hour for ep in epochs],
        dtype=np.int64,
    )
    order = np.argsort(mat_ep, kind="mergesort")
    ptr = 0
    sw = np.zeros(24, dtype=np.float64)
    swx = np.zeros(24, dtype=np.float64)
    last_t = np.full(24, -1.0, dtype=np.float64)
    lam = math.log(2.0) / (max(float(half_life_days), 1e-6) * 86400.0)
    pw = max(float(prior_weight), 1e-6)

    for i in range(n):
        now = float(epochs[i])
        while ptr < n:
            j = int(order[ptr])
            mep = float(mat_ep[j])
            if mep > now:
                break
            ptr += 1
            if mep <= 0.0 or not np.isfinite(y[j]):
                continue
            hr = int(hours[j])
            if last_t[hr] >= 0.0:
                dec = math.exp(-lam * max(0.0, mep - last_t[hr]))
                sw[hr] *= dec
                swx[hr] *= dec
            sw[hr] += 1.0
            swx[hr] += float(y[j])
            last_t[hr] = mep
        hr_i = int(hours[i])
        if last_t[hr_i] >= 0.0 and sw[hr_i] > 0.0:
            dec = math.exp(-lam * max(0.0, now - last_t[hr_i]))
            w_eff = sw[hr_i] * dec
            out[i] = (swx[hr_i] * dec) / (w_eff + pw)
    return out


def fit_lightgbm_l1(
    X_train: np.ndarray,
    y_train: np.ndarray,
    *,
    X_val: np.ndarray | None = None,
    y_val: np.ndarray | None = None,
    sample_weight: np.ndarray | None = None,
    num_leaves: int = 9,
    max_depth: int = 4,
    min_child_samples: int = 60,
    colsample_bytree: float = 0.75,
    reg_lambda: float = 15.0,
    reg_alpha: float = 1.0,
    learning_rate: float = 0.025,
    n_estimators: int = 400,
    early_stopping_rounds: int = 35,
    seed: int = 0,
    n_jobs: int = 8,
) -> Any:
    """Fit regularized MAE-aligned ``regression_l1`` LightGBM regressor."""

    import lightgbm as lgb

    n_rows = int(np.asarray(X_train).shape[0])
    min_child = min(int(min_child_samples), max(5, n_rows // 8))
    model = lgb.LGBMRegressor(
        objective="regression_l1",
        n_estimators=int(n_estimators),
        learning_rate=float(learning_rate),
        num_leaves=int(num_leaves),
        max_depth=int(max_depth),
        min_child_samples=min_child,
        subsample=0.8,
        subsample_freq=1,
        colsample_bytree=float(colsample_bytree),
        reg_lambda=float(reg_lambda),
        reg_alpha=float(reg_alpha),
        random_state=int(seed),
        n_jobs=int(n_jobs),
        verbosity=-1,
        deterministic=True,
        force_col_wise=True,
    )
    fit_kwargs: dict[str, Any] = {}
    if sample_weight is not None:
        fit_kwargs["sample_weight"] = np.asarray(sample_weight, dtype=np.float64)
    if (
        X_val is not None
        and y_val is not None
        and np.asarray(y_val).shape[0] >= 20
        and n_rows >= 40
    ):
        fit_kwargs["eval_set"] = [(X_val, y_val)]
        fit_kwargs["callbacks"] = [
            lgb.early_stopping(stopping_rounds=int(early_stopping_rounds), verbose=False)
        ]
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", category=UserWarning)
        model.fit(X_train, y_train, **fit_kwargs)
    return model


def _split_ta_indices(
    close_epochs: np.ndarray,
    horizon_bars: int,
    cutoff_epoch: int,
) -> tuple[np.ndarray, np.ndarray] | None:
    horizon = int(horizon_bars)
    embargo = max(4, horizon + 4)
    eval_start = int(np.searchsorted(close_epochs, int(cutoff_epoch), side="left"))
    val_end = eval_start - horizon - embargo
    if val_end < 60:
        return None
    val_cap = val_end - 35 - horizon - embargo
    val_size = min(max(int(round(0.20 * val_end)), 20), val_cap)
    if val_size < 10:
        return None
    val_start = val_end - val_size
    train_end = val_start - horizon - embargo
    if train_end < 35:
        return None
    return np.arange(0, train_end, dtype=np.int64), np.arange(
        val_start, val_end, dtype=np.int64
    )


def _train_single_ta_asset(
    asset: str,
    ta_tf: str,
    ta_h: int,
    bars: AssetBars,
    base: dict[str, Any],
    *,
    cutoff_epoch: int,
    half_life_days: float = 30.0,
    seed: int = 0,
    n_jobs: int = 8,
) -> dict[str, np.ndarray] | None:
    tf_sec = int(TIMEFRAME_SECONDS[ta_tf])
    close_ep = np.asarray(bars.bar_epoch, dtype=np.int64) + tf_sec
    split = _split_ta_indices(close_ep, ta_h, int(cutoff_epoch))
    if split is None:
        return None
    train_idx, val_idx = split
    names, mat, _ = with_horizon_analogs(base, bars, ta_h)
    y = forward_return_bps(bars.close, ta_h)

    ok_tr = np.isfinite(y[train_idx])
    ok_va = np.isfinite(y[val_idx])
    if np.count_nonzero(ok_tr) < 25 or np.count_nonzero(ok_va) < 10:
        return None
    tr_clean = train_idx[ok_tr]
    va_clean = val_idx[ok_va]

    hmm = CausalRegimeHMM(seed=seed).fit(base["regime_matrix"][train_idx])
    hmm_proba = hmm.filter_proba(base["regime_matrix"])

    rule_idx = [names.index(nm) for nm in RULE_INPUTS if nm in names]
    rule_pred = np.zeros(bars.n_bars, dtype=np.float64)
    if len(rule_idx) >= 2:
        raw_r = mat[:, rule_idx]
        rmu = raw_r[train_idx].mean(axis=0)
        rsd = raw_r[train_idx].std(axis=0)
        rsd = np.where(rsd < 1e-9, 1.0, rsd)
        rX = np.nan_to_num((raw_r - rmu) / rsd, nan=0.0, posinf=0.0, neginf=0.0)
        y_center = float(np.median(y[tr_clean]))
        ridge_zi = RidgeCV(
            alphas=(1.0, 10.0, 100.0, 500.0), fit_intercept=False
        ).fit(rX[tr_clean], y[tr_clean] - y_center)
        rule_pred = np.nan_to_num(ridge_zi.predict(rX), nan=0.0)

    ml_idx = [j for j, nm in enumerate(names) if nm not in NON_STATIONARY_ML_EXCLUDE]
    X_ml = np.column_stack([mat[:, ml_idx], hmm_proba]).astype(np.float64)
    age_days = np.maximum(
        0.0, (float(bars.bar_epoch[tr_clean[-1]]) - bars.bar_epoch[tr_clean]) / 86400.0
    )
    sw = np.power(0.5, age_days / max(float(half_life_days), 1.0))
    m_lgb = fit_lightgbm_l1(
        X_ml[tr_clean],
        y[tr_clean],
        X_val=X_ml[va_clean],
        y_val=y[va_clean],
        sample_weight=sw,
        num_leaves=7,
        max_depth=4,
        min_child_samples=40,
        colsample_bytree=0.7,
        reg_lambda=15.0,
        reg_alpha=1.0,
        learning_rate=0.03,
        n_estimators=300,
        early_stopping_rounds=30,
        seed=seed,
        n_jobs=n_jobs,
    )
    lgb_pred = np.nan_to_num(m_lgb.predict(X_ml), nan=0.0)
    return {
        "close_ep": close_ep,
        "rule_zi": rule_pred,
        "lgb": lgb_pred,
        "hmm_proba": hmm_proba,
        "recent_break": base["break_features"][:, 1] > 0.0,
    }


def _align_ta_to_bar_epochs(
    ta_series: dict[str, np.ndarray] | None,
    bar_epochs: np.ndarray,
    *,
    max_stale: int,
) -> dict[str, np.ndarray]:
    n = int(bar_epochs.shape[0])
    if ta_series is None:
        return {
            "rule_zi": np.zeros(n, dtype=np.float64),
            "lgb": np.zeros(n, dtype=np.float64),
            "hmm_proba": np.tile(np.array([0.0, 1.0, 0.0]), (n, 1)),
            "recent_break": np.zeros(n, dtype=bool),
        }
    close_ep = ta_series["close_ep"]
    pos = np.searchsorted(close_ep, bar_epochs, side="right") - 1
    valid = pos >= 0
    safe = np.where(valid, pos, 0)
    fresh = valid & ((bar_epochs - close_ep[safe]) <= int(max_stale))
    hmm_default = np.array([0.0, 1.0, 0.0], dtype=np.float64)
    return {
        "rule_zi": np.where(fresh, ta_series["rule_zi"][safe], 0.0),
        "lgb": np.where(fresh, ta_series["lgb"][safe], 0.0),
        "hmm_proba": np.where(valid[:, None], ta_series["hmm_proba"][safe], hmm_default),
        "recent_break": np.where(fresh, ta_series["recent_break"][safe], False),
    }


def train_debiased_ta_signals(
    bars_by_tf: dict[str, dict[str, AssetBars]],
    ta_bases: dict[tuple[str, str], dict[str, Any]],
    ta_tf: str,
    ta_h: int,
    bar_epochs: np.ndarray,
    *,
    cutoff_epoch: int,
    half_life_days: float = 30.0,
    seed: int = 0,
    n_jobs: int = 8,
) -> dict[str, dict[str, np.ndarray]]:
    """Train de-biased Herat & XAU TA models strictly ``< cutoff_epoch``."""

    max_stale = 7200 if ta_tf == "15m" else 14400
    out: dict[str, dict[str, np.ndarray]] = {}
    for asset in ("HERAT_PAPER_TOMORROW", "XAUUSD"):
        bars = bars_by_tf[ta_tf][asset]
        base = ta_bases[(asset, ta_tf)]
        trained = _train_single_ta_asset(
            asset,
            ta_tf,
            ta_h,
            bars,
            base,
            cutoff_epoch=cutoff_epoch,
            half_life_days=half_life_days,
            seed=seed,
            n_jobs=n_jobs,
        )
        out[asset] = _align_ta_to_bar_epochs(trained, bar_epochs, max_stale=max_stale)
    return out


def build_causal_oof_ta_signals(
    bars_by_tf: dict[str, dict[str, AssetBars]],
    ta_bases: dict[tuple[str, str], dict[str, Any]],
    ta_tf: str,
    ta_h: int,
    bar_epochs: np.ndarray,
    *,
    train_mid_epoch: int,
    val_start_epoch: int,
    cutoff_epoch: int,
    half_life_days: float = 30.0,
    seed: int = 0,
    n_jobs: int = 8,
) -> dict[str, dict[str, np.ndarray]]:
    """Stitch strictly out-of-sample TA predictions across 3 chronological eras."""

    epochs = np.asarray(bar_epochs, dtype=np.int64)
    n = int(epochs.shape[0])
    seg1_mask = (epochs >= int(train_mid_epoch)) & (epochs < int(val_start_epoch))
    seg2_mask = (epochs >= int(val_start_epoch)) & (epochs <= int(cutoff_epoch))
    seg3_mask = epochs > int(cutoff_epoch)

    sig_mid = train_debiased_ta_signals(
        bars_by_tf,
        ta_bases,
        ta_tf,
        ta_h,
        epochs,
        cutoff_epoch=int(train_mid_epoch),
        half_life_days=half_life_days,
        seed=seed,
        n_jobs=n_jobs,
    )
    sig_val = train_debiased_ta_signals(
        bars_by_tf,
        ta_bases,
        ta_tf,
        ta_h,
        epochs,
        cutoff_epoch=int(val_start_epoch),
        half_life_days=half_life_days,
        seed=seed,
        n_jobs=n_jobs,
    )
    sig_cut = train_debiased_ta_signals(
        bars_by_tf,
        ta_bases,
        ta_tf,
        ta_h,
        epochs,
        cutoff_epoch=int(cutoff_epoch),
        half_life_days=half_life_days,
        seed=seed,
        n_jobs=n_jobs,
    )

    stitched: dict[str, dict[str, np.ndarray]] = {}
    for asset in ("HERAT_PAPER_TOMORROW", "XAUUSD"):
        rule_zi = np.zeros(n, dtype=np.float64)
        lgb_arr = np.zeros(n, dtype=np.float64)
        hmm_arr = np.tile(np.array([0.0, 1.0, 0.0]), (n, 1))
        brk_arr = np.zeros(n, dtype=bool)
        for seg_mask, src in (
            (seg1_mask, sig_mid[asset]),
            (seg2_mask, sig_val[asset]),
            (seg3_mask, sig_cut[asset]),
        ):
            if np.any(seg_mask):
                rule_zi[seg_mask] = src["rule_zi"][seg_mask]
                lgb_arr[seg_mask] = src["lgb"][seg_mask]
                hmm_arr[seg_mask] = src["hmm_proba"][seg_mask]
                brk_arr[seg_mask] = src["recent_break"][seg_mask]
        stitched[asset] = {
            "rule_zi": rule_zi,
            "lgb": lgb_arr,
            "hmm_proba": hmm_arr,
            "recent_break": brk_arr,
        }
    return stitched


def _solve_l1_meta_weights(
    X_mat: np.ndarray,
    y_vec: np.ndarray,
    *,
    l2: float = 1.0,
) -> np.ndarray:
    n, k = X_mat.shape
    if n < 20 or k == 0:
        return np.zeros(k, dtype=np.float64)

    def _obj(w: np.ndarray) -> float:
        err = y_vec - X_mat @ w
        return float(np.mean(np.sqrt(err * err + 1.0)) + float(l2) * np.sum(w * w))

    res = minimize(
        _obj,
        np.zeros(k, dtype=np.float64),
        method="L-BFGS-B",
        bounds=[(0.0, 1.0)] * k,
    )
    if res.success and np.all(np.isfinite(res.x)):
        return np.clip(res.x, 0.0, 1.0)
    return np.zeros(k, dtype=np.float64)


def _eval_bubble_slice(
    y: np.ndarray,
    pred: np.ndarray,
    parity: np.ndarray,
    baseline_mae: float | None = None,
) -> dict[str, Any]:
    ok = np.isfinite(y) & np.isfinite(pred)
    n = int(np.count_nonzero(ok))
    if n == 0:
        return {
            "n": 0,
            "mae_bps": None,
            "mae_toman": None,
            "zero_mae_bps": None,
            "skill_pct": None,
            "delta_vs_v1_pct": None,
            "dir_acc": None,
        }
    yv = y[ok]
    pv = pred[ok]
    par = parity[ok]
    mae = float(np.mean(np.abs(yv - pv)))
    zmae = float(np.mean(np.abs(yv)))
    par_ok = par[np.isfinite(par) & (par > 0.0)]
    mae_t = float(np.mean(np.abs(yv - pv) / 10000.0 * np.where(par > 0.0, par, np.nan))) if par_ok.size else 0.0
    skill = round(100.0 * (1.0 - mae / zmae), 2) if zmae > 1e-12 else 0.0
    delta_v1 = (
        round(100.0 * (1.0 - mae / baseline_mae), 2)
        if baseline_mae is not None and baseline_mae > 1e-12
        else (0.0 if baseline_mae is not None else None)
    )
    dm = np.abs(yv) >= 5.0
    dir_acc = (
        round(float(np.mean(np.sign(yv[dm]) == np.sign(pv[dm]))), 4)
        if np.any(dm)
        else None
    )
    return {
        "n": n,
        "mae_bps": round(mae, 3),
        "mae_toman": int(round(mae_t)) if np.isfinite(mae_t) else None,
        "zero_mae_bps": round(zmae, 3),
        "skill_pct": skill,
        "delta_vs_v1_pct": delta_v1,
        "dir_acc": dir_acc,
    }


def _train_and_predict_v1_arm(
    dataset: LabBarDataset,
    tape: EventTape,
    labels: HorizonLabels,
    horizon: str,
    aggregates: Any,
    streams_all: Any,
    weeks: np.ndarray,
    h_train_idx: np.ndarray,
    h_val_idx: np.ndarray,
    *,
    min_support: int,
    min_weeks: int,
    min_t_stat: float,
    seed: int,
    n_jobs: int,
) -> np.ndarray:
    """Reproduce exact live Shadow V1 ensemble point forecast (without TTM=0)."""

    target = np.asarray(labels.target_change_bps, dtype=np.float64)
    use_dual = horizon in set(DUAL_MEMORY_HORIZONS)
    if use_dual:
        ctrl_params = fit_control_model_params(dataset, labels, h_train_idx)
        control = predict_control_from_params(
            dataset, labels.crosses_overnight, ctrl_params
        )
    else:
        ctrl_params = None
        control = fit_control_baseline(dataset, labels, h_train_idx)
    excess = target - control
    cands = mine_atomic_events(dataset, h_train_idx, horizon, aggregates=aggregates)
    cands += mine_gapped_sequences(
        tape,
        dataset,
        h_train_idx,
        horizon,
        min_support=min_support,
        min_weeks=min_weeks,
        streams=streams_all.for_train(h_train_idx),
        weeks=weeks,
    )
    cands += mine_stumpy_motifs(
        dataset, h_train_idx, horizon, m=12, max_motifs=12, backend="auto"
    )
    score_candidates(cands, excess, h_train_idx, weeks)
    lvl1 = [
        p
        for p in cands
        if p.selectable(min_support=min_support, min_weeks=min_weeks, min_t_stat=min_t_stat)
    ]
    lvl1.sort(key=lambda p: -abs(p.train_t_stat))
    comps = mine_composite_patterns(dataset, horizon, lvl1)
    score_candidates(comps, excess, h_train_idx, weeks)
    cands += comps
    sel_ids = {
        p.pattern_id
        for p in cands
        if p.selectable(min_support=min_support, min_weeks=min_weeks, min_t_stat=min_t_stat)
    }
    if use_dual and ctrl_params is not None:
        from dataclasses import replace

        cands_exp = [
            replace(
                p,
                shrunk_lift_bps=time_decayed_pattern_lift(
                    p.mask,
                    h_train_idx,
                    excess,
                    dataset.bar_end_epoch,
                    half_life_days=14.0,
                )[0],
            )
            if p.pattern_id in sel_ids
            else p
            for p in cands
        ]
        specs = serialize_pattern_specs(cands_exp, sel_ids)
        pat_mat, _ = evaluate_dual_memory_from_frozen_specs(
            dataset, tape, specs, ctrl_params, horizon=horizon, half_life_hours=6.0, sparse_mode=True
        )
    else:
        specs = serialize_pattern_specs(cands, sel_ids)
        pat_mat, _ = evaluate_frozen_patterns(dataset, tape, specs)

    past_table = _fit_past_state_table(labels, h_train_idx)
    past_all, _ = _apply_past_state_table(
        past_table, labels.start_zone, labels.crosses_overnight
    )

    q_design = _design_for_horizon(
        dataset, dataset.quote_feature_names, labels.crosses_overnight
    )
    reg_q = fit_lightgbm(
        q_design[h_train_idx],
        target[h_train_idx],
        seed=seed,
        n_jobs=n_jobs,
        X_val=q_design[h_val_idx] if h_val_idx.size >= 20 else None,
        y_val=target[h_val_idx] if h_val_idx.size >= 20 else None,
    )
    q_all = np.asarray(reg_q.predict(q_design), dtype=np.float64)

    intrabar = dataset.matrix(dataset.intrabar_feature_names)
    p_design = _design_for_horizon(
        dataset,
        dataset.quote_feature_names,
        labels.crosses_overnight,
        extra=np.hstack([intrabar, pat_mat]),
    )
    reg_p = fit_lightgbm(
        p_design[h_train_idx],
        target[h_train_idx],
        seed=seed,
        n_jobs=n_jobs,
        X_val=p_design[h_val_idx] if h_val_idx.size >= 20 else None,
        y_val=target[h_val_idx] if h_val_idx.size >= 20 else None,
    )
    p_all = np.asarray(reg_p.predict(p_design), dtype=np.float64)

    val_over = np.asarray(labels.crosses_overnight, dtype=bool)[h_val_idx]
    val_reg = np.column_stack([q_all[h_val_idx], p_all[h_val_idx], past_all[h_val_idx]])
    val_tgt = target[h_val_idx]
    intra_mask = ~val_over if np.count_nonzero(~val_over) >= 20 else np.ones(h_val_idx.size, bool)
    intra_sub = _solve_shrunk_mae_weights(val_reg[intra_mask, :2], val_tgt[intra_mask], min_weight_sum=0.25)
    intra_w = np.array([float(intra_sub[0]), float(intra_sub[1]), 0.0], dtype=np.float64)
    over_w = (
        _solve_shrunk_mae_weights(
            val_reg[val_over],
            val_tgt[val_over],
            min_weight_sum=0.25,
            max_weights=[1.0, 1.0, PAST_STATE_MAX_OVERNIGHT_WEIGHT],
        )
        if np.count_nonzero(val_over) >= 15
        else intra_w.copy()
    )
    full_reg = np.column_stack([q_all, p_all, past_all])
    return np.where(labels.crosses_overnight, full_reg @ over_w, full_reg @ intra_w)


def _train_and_predict_v2_arm(
    dataset: LabBarDataset,
    tape: EventTape,
    stat_mat: np.ndarray,
    labels: HorizonLabels,
    horizon: str,
    aggregates: Any,
    streams_all: Any,
    weeks: np.ndarray,
    h_train_idx: np.ndarray,
    h_val_idx: np.ndarray,
    *,
    min_support: int,
    min_weeks: int,
    min_t_stat: float,
    seed: int,
    n_jobs: int,
) -> np.ndarray:
    """Train stationary L1 Bubble V2 + shrunk (0<=w<=1) regime ensemble."""

    target = np.asarray(labels.target_change_bps, dtype=np.float64)
    use_dual = horizon in set(DUAL_MEMORY_HORIZONS)
    if use_dual:
        ctrl_params = fit_control_model_params(dataset, labels, h_train_idx)
        control = predict_control_from_params(
            dataset, labels.crosses_overnight, ctrl_params
        )
    else:
        ctrl_params = None
        control = fit_control_baseline(dataset, labels, h_train_idx)
    excess = target - control
    cands = mine_atomic_events(dataset, h_train_idx, horizon, aggregates=aggregates)
    cands += mine_gapped_sequences(
        tape,
        dataset,
        h_train_idx,
        horizon,
        min_support=min_support,
        min_weeks=min_weeks,
        streams=streams_all.for_train(h_train_idx),
        weeks=weeks,
    )
    cands += mine_stumpy_motifs(
        dataset, h_train_idx, horizon, m=12, max_motifs=12, backend="auto"
    )
    score_candidates(cands, excess, h_train_idx, weeks)
    lvl1 = [
        p
        for p in cands
        if p.selectable(min_support=min_support, min_weeks=min_weeks, min_t_stat=min_t_stat)
    ]
    lvl1.sort(key=lambda p: -abs(p.train_t_stat))
    comps = mine_composite_patterns(dataset, horizon, lvl1)
    score_candidates(comps, excess, h_train_idx, weeks)
    cands += comps
    sel_ids = {
        p.pattern_id
        for p in cands
        if p.selectable(min_support=min_support, min_weeks=min_weeks, min_t_stat=min_t_stat)
    }
    if use_dual and ctrl_params is not None:
        from dataclasses import replace

        cands_exp = [
            replace(
                p,
                shrunk_lift_bps=time_decayed_pattern_lift(
                    p.mask,
                    h_train_idx,
                    excess,
                    dataset.bar_end_epoch,
                    half_life_days=14.0,
                )[0],
            )
            if p.pattern_id in sel_ids
            else p
            for p in cands
        ]
        specs = serialize_pattern_specs(cands_exp, sel_ids)
        pat_mat, _ = evaluate_dual_memory_from_frozen_specs(
            dataset, tape, specs, ctrl_params, horizon=horizon, half_life_hours=6.0, sparse_mode=True
        )
    else:
        specs = serialize_pattern_specs(cands, sel_ids)
        pat_mat, _ = evaluate_frozen_patterns(dataset, tape, specs)

    past_table = _fit_past_state_table(labels, h_train_idx)
    past_all, _ = _apply_past_state_table(
        past_table, labels.start_zone, labels.crosses_overnight
    )

    ov_col = np.asarray(labels.crosses_overnight, dtype=np.float32)[:, None]
    q_design = np.nan_to_num(np.hstack([stat_mat, ov_col]), nan=0.0, posinf=0.0, neginf=0.0)
    reg_q = fit_lightgbm_l1(
        q_design[h_train_idx],
        target[h_train_idx],
        X_val=q_design[h_val_idx] if h_val_idx.size >= 20 else None,
        y_val=target[h_val_idx] if h_val_idx.size >= 20 else None,
        num_leaves=9,
        max_depth=4,
        min_child_samples=60,
        colsample_bytree=0.75,
        reg_lambda=15.0,
        reg_alpha=1.0,
        learning_rate=0.025,
        seed=seed,
        n_jobs=n_jobs,
    )
    q_all = np.asarray(reg_q.predict(q_design), dtype=np.float64)

    intrabar = dataset.matrix(dataset.intrabar_feature_names)
    p_design = np.nan_to_num(
        np.hstack([stat_mat, ov_col, intrabar, pat_mat]), nan=0.0, posinf=0.0, neginf=0.0
    )
    reg_p = fit_lightgbm_l1(
        p_design[h_train_idx],
        target[h_train_idx],
        X_val=p_design[h_val_idx] if h_val_idx.size >= 20 else None,
        y_val=target[h_val_idx] if h_val_idx.size >= 20 else None,
        num_leaves=9,
        max_depth=4,
        min_child_samples=60,
        colsample_bytree=0.75,
        reg_lambda=15.0,
        reg_alpha=1.0,
        learning_rate=0.025,
        seed=seed,
        n_jobs=n_jobs,
    )
    p_all = np.asarray(reg_p.predict(p_design), dtype=np.float64)

    val_over = np.asarray(labels.crosses_overnight, dtype=bool)[h_val_idx]
    val_reg = np.column_stack([q_all[h_val_idx], p_all[h_val_idx], past_all[h_val_idx]])
    val_tgt = target[h_val_idx]
    intra_mask = ~val_over if np.count_nonzero(~val_over) >= 20 else np.ones(h_val_idx.size, bool)
    intra_sub = _solve_shrunk_mae_weights(
        val_reg[intra_mask, :2], val_tgt[intra_mask], min_weight_sum=0.0
    )
    intra_w = np.array([float(intra_sub[0]), float(intra_sub[1]), 0.0], dtype=np.float64)
    over_w = (
        _solve_shrunk_mae_weights(
            val_reg[val_over],
            val_tgt[val_over],
            min_weight_sum=0.0,
            max_weights=[1.0, 1.0, PAST_STATE_MAX_OVERNIGHT_WEIGHT],
        )
        if np.count_nonzero(val_over) >= 15
        else intra_w.copy()
    )
    full_reg = np.column_stack([q_all, p_all, past_all])
    return np.where(labels.crosses_overnight, full_reg @ over_w, full_reg @ intra_w)


def _eval_price_records(records: Sequence[dict[str, Any]]) -> dict[str, Any]:
    n = len(records)
    out: dict[str, Any] = {"n": n}
    if n == 0:
        for s in PART_B_STRATEGIES:
            out[s] = {"n": 0, "mae_toman": 0, "skill_pct": 0.0, "dir_acc": 0.0}
        return out
    z_mae = sum(
        abs(float(r["zero_change"]) - float(r["actual_abshodeh_toman"])) for r in records
    ) / n
    for s in PART_B_STRATEGIES:
        errs = [
            abs(float(r[s]) - float(r["actual_abshodeh_toman"])) for r in records
        ]
        mae = sum(errs) / n
        hits: list[int] = []
        if s != "zero_change":
            for r in records:
                act_d = float(r["actual_abshodeh_toman"]) - float(r["origin_abshodeh_toman"])
                prd_d = float(r[s]) - float(r["origin_abshodeh_toman"])
                if abs(act_d) > 1e-6:
                    hits.append(1 if (abs(prd_d) > 1e-6 and (act_d > 0) == (prd_d > 0)) else 0)
        out[s] = {
            "n": n,
            "mae_toman": int(round(mae)),
            "skill_pct": round(100.0 * (1.0 - mae / z_mae), 2) if z_mae > 0 else 0.0,
            "dir_acc": round(float(sum(hits) / len(hits)), 4) if hits else 0.0,
        }
    return out


def run_finetune_v2_10d_cutoff_benchmark(
    offers_parquet: str | Path,
    quotes_parquet: str | Path,
    ohlcv_db_path: str | Path = DEFAULT_OHLCV_DB,
    *,
    bubble_horizons: Sequence[str] = SHADOW_PASS_HORIZONS,
    joint_horizons: Sequence[str] = ("60m", "240m"),
    test_days: int = 10,
    embargo_seconds: int = 86_400,
    val_fraction: float = 0.15,
    min_support: int = 30,
    min_weeks: int = 3,
    min_t_stat: float = 2.0,
    n_jobs: int = 8,
    seed: int = 0,
    progress: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    """Run strict 10-day frozen-cutoff comparison across Bubble V2 + Joint V2."""

    def _log(msg: str) -> None:
        if progress is not None:
            progress(msg)

    _log("loading raw and clean-monotonic datasets...")
    tape_raw = tape_mod.build_unified_event_tape(offers_parquet, quotes_parquet)
    ds_raw = tape_mod.build_lab_bar_dataset(tape_raw)
    tape_clean, ds_clean, quote_filter_stats = build_clean_tape_and_dataset(
        offers_parquet, quotes_parquet
    )

    if not np.array_equal(ds_raw.bar_end_epoch, ds_clean.bar_end_epoch):
        common_epochs = np.intersect1d(ds_raw.bar_end_epoch, ds_clean.bar_end_epoch)
        raise ValueError(
            f"bar_end_epoch mismatch between raw ({ds_raw.n_bars}) and clean ({ds_clean.n_bars}), common={common_epochs.size}"
        )

    bar_epochs = np.asarray(ds_clean.bar_end_epoch, dtype=np.int64)
    cutoff_epoch = int(bar_epochs[-1]) - int(test_days) * 86_400
    _log(
        f"bars={ds_clean.n_bars}, cutoff_epoch={cutoff_epoch}, last_bar={bar_epochs[-1]}"
    )

    all_h = tuple(dict.fromkeys([*bubble_horizons, *joint_horizons]))
    specs = tuple(horizon_spec(h) for h in all_h)
    lbl_raw_map = label_trading_time_horizons(bar_epochs, ds_raw.bubble_bps, specs)
    lbl_clean_map = label_trading_time_horizons(bar_epochs, ds_clean.bubble_bps, specs)

    agg_raw = bar_event_aggregates(tape_raw, ds_raw)
    agg_clean = bar_event_aggregates(tape_clean, ds_clean)
    streams_raw = build_token_streams(tape_raw, ds_raw, np.arange(ds_raw.n_bars, dtype=np.int64))
    streams_clean = build_token_streams(
        tape_clean, ds_clean, np.arange(ds_clean.n_bars, dtype=np.int64)
    )
    weeks = iso_weeks(bar_epochs)
    _, stat_mat = compute_stationary_bubble_features(ds_clean)

    # ------------------------- Part A: Bubble Path across 7 horizons
    part_a: dict[str, Any] = {}
    v1_raw_preds_by_h: dict[str, np.ndarray] = {}
    v2_clean_preds_by_h: dict[str, np.ndarray] = {}

    for h in bubble_horizons:
        lr = lbl_raw_map[h]
        lc = lbl_clean_map[h]
        matched = np.flatnonzero(
            lr.matched()
            & lc.matched()
            & np.isfinite(lr.target_change_bps)
            & np.isfinite(lc.target_change_bps)
        )
        pre_idx = matched[lc.maturity_epoch[matched] <= cutoff_epoch]
        test_idx = matched[bar_epochs[matched] > cutoff_epoch]
        if pre_idx.size < 40 or test_idx.size < 5:
            raise ValueError(f"insufficient rows for {h}: pre={pre_idx.size}, test={test_idx.size}")

        val_n = min(
            max(int(round(pre_idx.size * float(val_fraction))), 25),
            max(pre_idx.size // 3, 1),
        )
        h_val_idx = pre_idx[-val_n:]
        val_start_ep = int(bar_epochs[int(h_val_idx[0])])
        train_cut = val_start_ep - int(embargo_seconds)
        h_train_idx = pre_idx[lc.maturity_epoch[pre_idx] <= train_cut]
        if h_train_idx.size < 30:
            h_train_idx = pre_idx[:-val_n]

        p_v1_raw = _train_and_predict_v1_arm(
            ds_raw,
            tape_raw,
            lr,
            h,
            agg_raw,
            streams_raw,
            weeks,
            h_train_idx,
            h_val_idx,
            min_support=min_support,
            min_weeks=min_weeks,
            min_t_stat=min_t_stat,
            seed=seed,
            n_jobs=n_jobs,
        )
        p_v1_clean = _train_and_predict_v1_arm(
            ds_clean,
            tape_clean,
            lc,
            h,
            agg_clean,
            streams_clean,
            weeks,
            h_train_idx,
            h_val_idx,
            min_support=min_support,
            min_weeks=min_weeks,
            min_t_stat=min_t_stat,
            seed=seed,
            n_jobs=n_jobs,
        )
        p_v2 = _train_and_predict_v2_arm(
            ds_clean,
            tape_clean,
            stat_mat,
            lc,
            h,
            agg_clean,
            streams_clean,
            weeks,
            h_train_idx,
            h_val_idx,
            min_support=min_support,
            min_weeks=min_weeks,
            min_t_stat=min_t_stat,
            seed=seed,
            n_jobs=n_jobs,
        )
        v1_raw_preds_by_h[h] = p_v1_raw
        v2_clean_preds_by_h[h] = p_v2

        ov = np.asarray(lc.crosses_overnight, dtype=bool)
        nonov_idx = nonoverlapping_indices(bar_epochs, lc.maturity_epoch, test_idx)
        slice_indices = {
            "all": test_idx,
            "intraday": test_idx[~ov[test_idx]],
            "overnight": test_idx[ov[test_idx]],
            "nonoverlapping": nonov_idx,
        }
        arm_preds = {
            "zero_change": np.zeros(ds_clean.n_bars, dtype=np.float64),
            "current_live_v1": p_v1_raw,
            "clean_quotes_v1": p_v1_clean,
            "finetuned_v2": p_v2,
        }
        clean_slices: dict[str, Any] = {}
        raw_slices: dict[str, Any] = {}
        parity_clean = np.asarray(ds_clean.parity_price_toman, dtype=np.float64)
        parity_raw = np.asarray(ds_raw.parity_price_toman, dtype=np.float64)
        y_c = np.asarray(lc.target_change_bps, dtype=np.float64)
        y_r = np.asarray(lr.target_change_bps, dtype=np.float64)

        for sname, sidx in slice_indices.items():
            v1_c_base = _eval_bubble_slice(y_c[sidx], p_v1_raw[sidx], parity_clean[sidx])
            v1_r_base = _eval_bubble_slice(y_r[sidx], p_v1_raw[sidx], parity_raw[sidx])
            clean_slices[sname] = {
                arm: _eval_bubble_slice(
                    y_c[sidx],
                    pred[sidx],
                    parity_clean[sidx],
                    baseline_mae=None if arm == "zero_change" else v1_c_base["mae_bps"],
                )
                for arm, pred in arm_preds.items()
            }
            raw_slices[sname] = {
                arm: _eval_bubble_slice(
                    y_r[sidx],
                    pred[sidx],
                    parity_raw[sidx],
                    baseline_mae=None if arm == "zero_change" else v1_r_base["mae_bps"],
                )
                for arm, pred in arm_preds.items()
            }

        m_all_v1 = clean_slices["all"]["current_live_v1"]["mae_bps"] or float("inf")
        m_all_v2 = clean_slices["all"]["finetuned_v2"]["mae_bps"] or float("inf")
        m_nov_v1 = clean_slices["nonoverlapping"]["current_live_v1"]["mae_bps"] or float("inf")
        m_nov_v2 = clean_slices["nonoverlapping"]["finetuned_v2"]["mae_bps"] or float("inf")
        m_all_z = clean_slices["all"]["zero_change"]["mae_bps"] or float("inf")
        verdict = (
            "BETTER"
            if (m_all_v2 < m_all_v1 and m_nov_v2 < m_nov_v1 and m_all_v2 < m_all_z)
            else ("MIXED" if (m_all_v2 < m_all_v1 or m_nov_v2 < m_nov_v1) else "WORSE")
        )
        part_a[h] = {
            "minutes": int(lc.minutes),
            "train_n": int(h_train_idx.size),
            "val_n": int(h_val_idx.size),
            "test_n": int(test_idx.size),
            "verdict": verdict,
            "clean_truth": clean_slices,
            "raw_truth": raw_slices,
        }
        _log(
            f"Part A {h}: v1_skill={clean_slices['all']['current_live_v1']['skill_pct']}% -> "
            f"v2_skill={clean_slices['all']['finetuned_v2']['skill_pct']}% "
            f"(nonov v1={clean_slices['nonoverlapping']['current_live_v1']['skill_pct']}% -> "
            f"v2={clean_slices['nonoverlapping']['finetuned_v2']['skill_pct']}%) [{verdict}]"
        )

    # ------------------------- Part B: Final Abshodeh Price Toman MAE across 60m & 240m
    _log("training frozen TA bundle and OOF de-biased TA for Part B...")
    with tempfile.TemporaryDirectory(prefix="ftv2_ta_") as tmp_dir:
        ta_bundle_v1 = train_ta_shadow_bundle(
            ohlcv_db_path,
            tmp_dir,
            cutoff_epoch=cutoff_epoch,
            n_jobs=n_jobs,
            seed=seed,
            save=False,
        )

    bars_by_tf = {
        tf: {asset: load_asset_bars(ohlcv_db_path, tf, asset) for asset in ALL_ASSETS}
        for tf in sorted({spec[0] for spec in JOINT_HORIZON_PAIRS.values()})
    }
    ta_bases = {
        (asset, tf): assemble_asset_base(asset, tf, bars_by_tf[tf][asset], bars_by_tf[tf])
        for tf in bars_by_tf
        for asset in ("HERAT_PAPER_TOMORROW", "XAUUSD", "ABSHODEH_PAPER_TOMORROW")
        if bars_by_tf[tf][asset].n_bars > 0
    }

    absh = np.asarray(ds_clean.channel_price_toman, dtype=np.float64)
    par_clean = np.asarray(ds_clean.parity_price_toman, dtype=np.float64)
    bub_clean = np.asarray(ds_clean.bubble_bps, dtype=np.float64)
    par_raw = np.asarray(ds_raw.parity_price_toman, dtype=np.float64)
    bub_raw = np.asarray(ds_raw.bubble_bps, dtype=np.float64)
    n_bars = ds_clean.n_bars

    # Causal Abshodeh own-returns (stationary)
    log_a = np.log(np.maximum(absh, 1.0))
    a15 = np.zeros(n_bars, dtype=np.float64)
    a60 = np.zeros(n_bars, dtype=np.float64)
    a240 = np.zeros(n_bars, dtype=np.float64)
    if n_bars > 3:
        a15[3:] = 10000.0 * (log_a[3:] - log_a[:-3])
    if n_bars > 12:
        a60[12:] = 10000.0 * (log_a[12:] - log_a[:-12])
    if n_bars > 48:
        a240[48:] = 10000.0 * (log_a[48:] - log_a[:-48])
    intrabar_all = ds_clean.matrix(ds_clean.intrabar_feature_names).astype(np.float64)

    part_b_records: list[dict[str, Any]] = []
    part_b_meta_weights: dict[str, Any] = {}

    for h in joint_horizons:
        ta_tf, ta_h = JOINT_HORIZON_PAIRS[h]
        tf_sec = int(TIMEFRAME_SECONDS[ta_tf])
        max_stale = 7200 if ta_tf == "15m" else 14400
        lc = lbl_clean_map[h]
        ov = np.asarray(lc.crosses_overnight, dtype=bool)
        tgt_idx = np.searchsorted(bar_epochs, lc.maturity_epoch)
        ok_bar = (
            lc.matched()
            & (tgt_idx < n_bars)
            & (bar_epochs[np.minimum(tgt_idx, n_bars - 1)] == lc.maturity_epoch)
            & np.isfinite(absh)
            & (absh > 0.0)
            & np.isfinite(par_clean)
            & (par_clean > 0.0)
        )
        safe_tgt = np.minimum(tgt_idx, n_bars - 1)
        ok_bar &= np.isfinite(absh[safe_tgt]) & (absh[safe_tgt] > 0.0)
        y_absh = np.full(n_bars, np.nan, dtype=np.float64)
        y_absh[ok_bar] = 10000.0 * np.log(absh[safe_tgt[ok_bar]] / absh[ok_bar])

        pre_idx = np.flatnonzero(ok_bar & (lc.maturity_epoch <= cutoff_epoch) & np.isfinite(y_absh))
        test_idx = np.flatnonzero(ok_bar & (bar_epochs > cutoff_epoch) & np.isfinite(y_absh))
        val_n = min(max(int(round(pre_idx.size * float(val_fraction))), 25), max(pre_idx.size // 3, 1))
        h_val_idx = pre_idx[-val_n:]
        val_start_ep = int(bar_epochs[int(h_val_idx[0])])
        train_cut = val_start_ep - int(embargo_seconds)
        h_train_idx = pre_idx[lc.maturity_epoch[pre_idx] <= train_cut]
        if h_train_idx.size < 30:
            h_train_idx = pre_idx[:-val_n]
        train_mid_idx = h_train_idx[min(max(int(0.35 * h_train_idx.size), 20), max(h_train_idx.size - 20, 0))]
        train_mid_ep = int(bar_epochs[int(train_mid_idx)])

        # V1 bubble & V2 bubble
        bub_v1 = v1_raw_preds_by_h.get(h)
        if bub_v1 is None:
            bub_v1 = np.zeros(n_bars, dtype=np.float64)
        bub_v2 = v2_clean_preds_by_h.get(h)
        if bub_v2 is None:
            bub_v2 = np.zeros(n_bars, dtype=np.float64)

        # V1 TA signals (for test_idx via frozen bundle trained < cutoff)
        v1_her_rule = np.zeros(n_bars, dtype=np.float64)
        v1_her_ens = np.zeros(n_bars, dtype=np.float64)
        v1_her_reg = np.full(n_bars, 1, dtype=np.int64)
        v1_her_brk = np.zeros(n_bars, dtype=bool)
        v1_abs_ens = np.zeros(n_bars, dtype=np.float64)

        for asset_nm, tgt_store in (
            ("HERAT_PAPER_TOMORROW", "herat"),
            ("ABSHODEH_PAPER_TOMORROW", "absh"),
        ):
            ent = ta_bundle_v1["entries"].get(f"{asset_nm}|{ta_tf}|H{ta_h}")
            bars_a = bars_by_tf[ta_tf].get(asset_nm)
            base_a = ta_bases.get((asset_nm, ta_tf))
            if ent is None or bars_a is None or base_a is None or bars_a.n_bars == 0:
                continue
            names_a, mat_a, _ = with_horizon_analogs(base_a, bars_a, ta_h)
            all_ta_idx = np.arange(bars_a.n_bars, dtype=np.int64)
            preds_a, regs_a, _ = predict_from_frozen_entry(
                ent, names_a, mat_a, base_a["regime_matrix"], all_ta_idx
            )
            close_ep_a = np.asarray(bars_a.bar_epoch, dtype=np.int64) + tf_sec
            pos_a = np.searchsorted(close_ep_a, bar_epochs, side="right") - 1
            valid_a = pos_a >= 0
            safe_a = np.where(valid_a, pos_a, 0)
            fresh_a = valid_a & ((bar_epochs - close_ep_a[safe_a]) <= max_stale)
            if tgt_store == "herat":
                v1_her_rule = np.where(fresh_a, preds_a[TA_RULE][1][safe_a], 0.0)
                v1_her_ens = np.where(fresh_a, preds_a[REGIME_ENSEMBLE][1][safe_a], 0.0)
                v1_her_reg = np.where(valid_a, regs_a[safe_a], 1)
                v1_her_brk = np.where(fresh_a, base_a["break_features"][safe_a, 1] > 0.0, False)
            else:
                v1_abs_ens = np.where(fresh_a, preds_a[REGIME_ENSEMBLE][1][safe_a], 0.0)

        # V2 strictly causal OOF TA signals & 45d clock prior
        oof_ta = build_causal_oof_ta_signals(
            bars_by_tf,
            ta_bases,
            ta_tf,
            ta_h,
            bar_epochs,
            train_mid_epoch=train_mid_ep,
            val_start_epoch=val_start_ep,
            cutoff_epoch=cutoff_epoch,
            half_life_days=30.0,
            seed=seed,
            n_jobs=n_jobs,
        )
        her_zi = oof_ta["HERAT_PAPER_TOMORROW"]["lgb"] * 0.0 + oof_ta["HERAT_PAPER_TOMORROW"]["rule_zi"]
        her_lgb = oof_ta["HERAT_PAPER_TOMORROW"]["lgb"]
        xau_lgb = oof_ta["XAUUSD"]["lgb"]
        her_hmm = oof_ta["HERAT_PAPER_TOMORROW"]["hmm_proba"]
        clk45 = compute_causal_clock_prior(
            bar_epochs, y_absh, lc.maturity_epoch, half_life_days=45.0, prior_weight=12.0
        )

        # Meta linear combiner fitted strictly on h_val_idx split intraday / overnight
        meta_mat = np.column_stack([bub_v2, her_zi, her_lgb, xau_lgb, clk45])
        v_in = h_val_idx[~ov[h_val_idx]]
        v_ov = h_val_idx[ov[h_val_idx]]
        w_meta_in = _solve_l1_meta_weights(meta_mat[v_in], y_absh[v_in], l2=1.0)
        w_meta_ov = (
            _solve_l1_meta_weights(meta_mat[v_ov], y_absh[v_ov], l2=1.0)
            if v_ov.size >= 20
            else w_meta_in
        )
        p_meta_ret = np.where(ov, meta_mat @ w_meta_ov, meta_mat @ w_meta_in)

        # Direct L1-LGBM trained strictly on OOF rows (bar_epochs[h_train_idx] >= train_mid_ep)
        oof_train_idx = h_train_idx[bar_epochs[h_train_idx] >= train_mid_ep]
        if oof_train_idx.size < 40:
            oof_train_idx = h_train_idx
        X_direct = np.nan_to_num(
            np.column_stack(
                [
                    stat_mat,
                    a15[:, None],
                    a60[:, None],
                    a240[:, None],
                    intrabar_all,
                    clk45[:, None],
                    her_zi[:, None],
                    her_lgb[:, None],
                    xau_lgb[:, None],
                    her_hmm,
                    ov[:, None],
                ]
            ),
            nan=0.0,
            posinf=0.0,
            neginf=0.0,
        ).astype(np.float32)
        age_tr = np.maximum(
            0.0,
            (float(bar_epochs[oof_train_idx[-1]]) - bar_epochs[oof_train_idx]) / 86400.0,
        )
        sw_dir = np.power(0.5, age_tr / 30.0)
        m_dir = fit_lightgbm_l1(
            X_direct[oof_train_idx],
            y_absh[oof_train_idx],
            X_val=X_direct[h_val_idx] if h_val_idx.size >= 20 else None,
            y_val=y_absh[h_val_idx] if h_val_idx.size >= 20 else None,
            sample_weight=sw_dir,
            num_leaves=7,
            max_depth=3,
            min_child_samples=80,
            colsample_bytree=0.65,
            reg_lambda=25.0,
            reg_alpha=2.0,
            learning_rate=0.02,
            n_estimators=400,
            seed=seed,
            n_jobs=n_jobs,
        )
        p_dir_ret_raw = np.asarray(m_dir.predict(X_direct), dtype=np.float64)
        p_dir_ret = np.where(ov, 0.5 * p_dir_ret_raw, p_dir_ret_raw)

        # Validation-shrunk Ensemble over [meta, direct_lgbm, clk45]
        ens_mat = np.column_stack([p_meta_ret, p_dir_ret, clk45])
        w_ens_in = (
            _solve_shrunk_mae_weights(ens_mat[v_in], y_absh[v_in], min_weight_sum=0.0)
            if v_in.size >= 15
            else np.array([0.5, 0.5, 0.0])
        )
        w_ens_ov = (
            _solve_shrunk_mae_weights(ens_mat[v_ov], y_absh[v_ov], min_weight_sum=0.0)
            if v_ov.size >= 15
            else w_ens_in
        )
        p_ens_ret = np.where(ov, ens_mat @ w_ens_ov, ens_mat @ w_ens_in)

        part_b_meta_weights[h] = {
            "meta_names": ["bubble_v2", "herat_rule_zi", "herat_lgb", "xau_lgb", "clock45"],
            "meta_intraday_weights": [round(float(x), 4) for x in w_meta_in],
            "meta_overnight_weights": [round(float(x), 4) for x in w_meta_ov],
            "ens_names": ["meta", "direct_lgbm", "clock45"],
            "ens_intraday_weights": [round(float(x), 4) for x in w_ens_in],
            "ens_overnight_weights": [round(float(x), 4) for x in w_ens_ov],
        }

        nonov_mask = np.zeros(n_bars, dtype=bool)
        nonov_b_idx = nonoverlapping_indices(bar_epochs, lc.maturity_epoch, test_idx)
        nonov_mask[nonov_b_idx] = True

        for idx in test_idx.tolist():
            orig_a = float(absh[idx])
            act_a = float(absh[tgt_idx[idx]])
            fc_v1 = compute_complementary_joint_forecast(
                horizon=h,
                origin_abshodeh_toman=orig_a,
                origin_parity_toman=float(par_raw[idx]),
                start_bubble_bps=float(bub_raw[idx]),
                bubble_pred_change_bps=float(bub_v1[idx]),
                crosses_overnight=bool(ov[idx]),
                herat_rule_bps=float(v1_her_rule[idx]),
                herat_ens_bps=float(v1_her_ens[idx]),
                herat_regime_name=REGIME_NAMES[int(v1_her_reg[idx])],
                recent_break=bool(v1_her_brk[idx]),
            )
            bub_v2_price = float(par_clean[idx]) * (
                1.0 + (float(bub_clean[idx]) + float(bub_v2[idx])) / 10000.0
            )
            part_b_records.append(
                {
                    "horizon": h,
                    "origin_epoch": int(bar_epochs[idx]),
                    "crosses_overnight": bool(ov[idx]),
                    "nonoverlapping": bool(nonov_mask[idx]),
                    "regime": REGIME_NAMES[int(v1_her_reg[idx])],
                    "origin_abshodeh_toman": orig_a,
                    "actual_abshodeh_toman": act_a,
                    "zero_change": orig_a,
                    "current_bubble_only_v1": float(fc_v1["bubble_only_pred_toman"]),
                    "ta_abshodeh_only": orig_a * math.exp(float(v1_abs_ens[idx]) / 10000.0),
                    "current_joint_v1": float(fc_v1["joint_pred_toman"]),
                    "finetuned_bubble_only_v2": bub_v2_price,
                    "finetuned_joint_v2_meta": orig_a * math.exp(float(p_meta_ret[idx]) / 10000.0),
                    "finetuned_joint_v2_direct_lgbm": orig_a * math.exp(float(p_dir_ret[idx]) / 10000.0),
                    "finetuned_joint_v2_ensemble": orig_a * math.exp(float(p_ens_ret[idx]) / 10000.0),
                }
            )

    groups: dict[str, Any] = {
        "all": _eval_price_records(part_b_records),
        "intraday": _eval_price_records([r for r in part_b_records if not r["crosses_overnight"]]),
        "overnight": _eval_price_records([r for r in part_b_records if r["crosses_overnight"]]),
        "nonoverlapping": _eval_price_records([r for r in part_b_records if r["nonoverlapping"]]),
        "horizon": {},
        "horizon_session": {},
        "horizon_nonov": {},
        "regime": {},
    }
    for h in joint_horizons:
        h_recs = [r for r in part_b_records if r["horizon"] == h]
        groups["horizon"][h] = _eval_price_records(h_recs)
        groups["horizon_session"][f"{h}_intraday"] = _eval_price_records(
            [r for r in h_recs if not r["crosses_overnight"]]
        )
        groups["horizon_session"][f"{h}_overnight"] = _eval_price_records(
            [r for r in h_recs if r["crosses_overnight"]]
        )
        groups["horizon_nonov"][h] = _eval_price_records(
            [r for r in h_recs if r["nonoverlapping"]]
        )
    for reg in REGIME_NAMES:
        groups["regime"][reg] = _eval_price_records(
            [r for r in part_b_records if r["regime"] == reg]
        )

    return {
        "generated_at_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "cutoff_epoch": int(cutoff_epoch),
        "last_bar_epoch": int(bar_epochs[-1]),
        "test_days": int(test_days),
        "embargo_seconds": int(embargo_seconds),
        "note": "Part A current_live_v1 reproduces live Shadow V1 point architecture without Granite TTM (weight=0.0 across all 7 horizons in shadow-20261207T110512Z).",
        "quote_filter_stats": quote_filter_stats,
        "part_a_bubble": part_a,
        "part_b_joint": {
            "n_records": len(part_b_records),
            "weights": part_b_meta_weights,
            "groups": groups,
        },
    }


def render_finetune_v2_report_md(report: dict[str, Any]) -> str:
    """Render concise Markdown comparison report for Part A & Part B."""

    lines = [
        "# Forensic Fine-Tuning V2 · 10-Day Frozen-Cutoff Benchmark",
        "",
        f"- Generated (UTC): `{report.get('generated_at_utc', '')}`",
        f"- Cutoff Epoch: `{report.get('cutoff_epoch')}` -> Last Bar: `{report.get('last_bar_epoch')}` (`test_days={report.get('test_days')}`)",
        f"- Note: {report.get('note', '')}",
        "",
        "## Stale Quote Filter Stats (Causally Non-Monotonic Overwrites Removed)",
        "",
        "| Series | Total | Kept | Dropped Stale Overwrites | Dropped % |",
        "|---|---:|---:|---:|---:|",
    ]
    for name, st in (report.get("quote_filter_stats") or {}).items():
        tot = max(int(st.get("total", 0)), 1)
        drp = int(st.get("dropped", 0))
        lines.append(
            f"| `{name}` | {st.get('total', 0)} | {st.get('kept', 0)} | {drp} | {100.0 * drp / tot:.1f}% |"
        )
    lines.extend(["", "## Part A · Bubble Path (Clean Ground Truth across 7 Horizons)", ""])
    lines.append(
        "| Horizon | Verdict | Slice | Arm | n | MAE (bps) | MAE (Toman) | Skill % | vs Live V1 | Dir Acc |"
    )
    lines.append("|---|---|---|---|---:|---:|---:|---:|---:|---:|")
    for h, h_doc in (report.get("part_a_bubble") or {}).items():
        ct = h_doc.get("clean_truth") or {}
        for sname in ("all", "intraday", "overnight", "nonoverlapping"):
            smap = ct.get(sname) or {}
            for arm in PART_A_ARMS:
                m = smap.get(arm) or {}
                lines.append(
                    f"| `{h}` | `{h_doc.get('verdict')}` | `{sname}` | `{arm}` | "
                    f"{m.get('n', 0)} | {m.get('mae_bps')} | {m.get('mae_toman')} | "
                    f"{m.get('skill_pct')}% | {m.get('delta_vs_v1_pct')}% | {m.get('dir_acc')} |"
                )

    pb = report.get("part_b_joint") or {}
    groups = pb.get("groups") or {}
    lines.extend(["", "## Part B · Final Abshodeh Price Toman MAE & Skill (60m & 240m)", ""])
    lines.append("| Slice | Strategy | n | MAE (Toman) | Skill % | Dir Acc |")
    lines.append("|---|---|---:|---:|---:|---:|")

    flat_slices: list[tuple[str, dict[str, Any]]] = [
        ("all", groups.get("all") or {}),
        ("intraday", groups.get("intraday") or {}),
        ("overnight", groups.get("overnight") or {}),
        ("nonoverlapping", groups.get("nonoverlapping") or {}),
    ]
    for nested in ("horizon", "horizon_session", "horizon_nonov", "regime"):
        for k, v in (groups.get(nested) or {}).items():
            flat_slices.append((f"{nested}:{k}", v))
    for sname, smap in flat_slices:
        for strat in PART_B_STRATEGIES:
            m = smap.get(strat) or {}
            lines.append(
                f"| `{sname}` | `{strat}` | {m.get('n', 0)} | {m.get('mae_toman')} | "
                f"{m.get('skill_pct')}% | {m.get('dir_acc')} |"
            )
    lines.append("")
    return "\n".join(lines)


def save_finetune_v2_report(
    out_dir: str | Path, report: dict[str, Any]
) -> tuple[Path, Path]:
    dest = Path(out_dir)
    dest.mkdir(parents=True, exist_ok=True)
    json_path = dest / "finetune_v2_10d_report.json"
    md_path = dest / "finetune_v2_10d_report.md"
    json_tmp = dest / ".finetune_v2_10d_report.json.tmp"
    md_tmp = dest / ".finetune_v2_10d_report.md.tmp"
    json_tmp.write_text(
        json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )
    json_tmp.replace(json_path)
    md_tmp.write_text(render_finetune_v2_report_md(report), encoding="utf-8")
    md_tmp.replace(md_path)
    return json_path, md_path
