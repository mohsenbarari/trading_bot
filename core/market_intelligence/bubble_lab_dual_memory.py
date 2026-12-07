"""Isolated Dual-Memory Pattern Architecture for the Bubble Pattern Lab.

Combines two strictly causal pattern layers without modifying production or
the live Phase 2B/2C Shadow bundle:

1. **Slow Structural Memory (Week/Month + Time-Decay)**:
   Uses structural patterns mined on ``train_idx``, weighted exponentially by
   age (``half_life_days=14.0`` by default, using Kish effective sample size
   ``n_eff`` for Bayesian shrinkage), and dampened causally online when a
   pattern suffers consecutive settled misses or EWMA hit-rate collapse.

2. **Fast Adaptive Intraday Memory (Minutes/Hours/Same-Day)**:
   Discovers recurring candidate microstructure surges and trajectories over
   trailing hours without requiring multi-week history, starting at ``0.0`` via
   Bayesian ramp-up (requiring ``n_eff >= 2.0`` settled non-overlapping outcomes)
   and zeroing out immediately upon ``>= 2`` consecutive misses or low EWMA hit
   rate (fast kill switch). Also tracks trailing 48h causal multi-channel
   trajectory motifs.

3. **Strict 10-Day Frozen-Cutoff Ablation**:
   Freezes all training strictly to ``maturity_epoch <= cutoff_epoch`` and
   compares 6 arms on strictly unseen bars (``bar_end_epoch > cutoff_epoch``).
"""

from __future__ import annotations

from collections import deque
from dataclasses import replace
from datetime import datetime, timezone
import json
import math
from pathlib import Path
from typing import Any, Callable, Sequence

import numpy as np
import pandas as pd

from core.market_intelligence.bubble_lab_calendar import (
    HorizonLabels,
    horizon_spec,
    label_trading_time_horizons,
    nonoverlapping_indices,
)
from core.market_intelligence.bubble_lab_models import fit_lightgbm
from core.market_intelligence.bubble_lab_patterns import (
    FLAG_SURGE_DEFS,
    MAX_LIFT_BPS,
    SHRINK_SUPPORT,
    BarEventAggregates,
    MinedPattern,
    bar_event_aggregates,
    build_token_streams,
    fit_control_baseline,
    fold_pattern_features,
    iso_weeks,
    mine_atomic_events,
    mine_composite_patterns,
    mine_gapped_sequences,
    mine_stumpy_motifs,
    replay_frozen_pattern_objects,
    score_candidates,
)
from core.market_intelligence.bubble_lab_tape import EventTape, LabBarDataset

DEFAULT_HORIZONS: tuple[str, ...] = ("30m", "60m", "240m")

SLOW_DECAY_FEATURE_NAMES: tuple[str, ...] = (
    "slow_decayed_bull_score",
    "slow_decayed_bear_score",
    "slow_decayed_net_lift_bps",
    "slow_decayed_active_count",
    "slow_decayed_seq_lift_bps",
    "slow_decayed_composite_lift_bps",
    "slow_decayed_motif_lift_bps",
)

FAST_INTRADAY_FEATURE_NAMES: tuple[str, ...] = (
    "fast_active_bull_score",
    "fast_active_bear_score",
    "fast_active_net_lift_bps",
    "fast_active_count",
    "fast_intraday_repeat_max",
    "fast_motif_lift_bps",
    "fast_motif_match_count",
)

FAST_NUMERIC_FEATURES: tuple[str, ...] = (
    "intrabar_ofi_qty_15m",
    "intrabar_slope_bps",
    "intrabar_silent_ignition_15m_bps",
    "intrabar_odd_digit_share_15m",
    "intrabar_burst_share_15m",
    "union_to_parity_bps",
    "usdt_herat_spread_bps",
    "herat_tomorrow_today_carry_bps",
    "submarket_physical_tmr_spread_bps",
    "submarket_swim_spread_bps",
)

SPARSE_FAST_NUMERIC_FEATURES: tuple[str, ...] = (
    "intrabar_silent_ignition_15m_bps",
    "intrabar_ofi_qty_15m",
    "intrabar_crossed_count",
)
COMMON_FAST_FLAGS: frozenset[str] = frozenset({"burst_lt2s", "crossed_book", "odd_digit_10k"})

ARM_ORDER: tuple[str, ...] = (
    "zero_change",
    "baseline_static",
    "slow_decay_train_only",
    "slow_time_decay",
    "fast_intraday_only",
    "dual_memory_lgbm",
    "dual_memory_residual",
)


def time_decayed_pattern_lift(
    mask: np.ndarray,
    train_idx: np.ndarray,
    excess: np.ndarray,
    bar_epochs: np.ndarray,
    *,
    half_life_days: float = 14.0,
    shrink_support: float = SHRINK_SUPPORT,
    max_lift_bps: float = MAX_LIFT_BPS,
) -> tuple[float, float, float]:
    """Return ``(shrunk_decayed_lift_bps, kish_n_eff, weighted_mean_bps)``."""

    idx = np.asarray(train_idx, dtype=np.int64)
    if idx.size == 0:
        return 0.0, 0.0, 0.0
    rows = idx[np.asarray(mask, dtype=bool)[idx]]
    if rows.size == 0:
        return 0.0, 0.0, 0.0
    vals = np.asarray(excess[rows], dtype=np.float64)
    finite = np.isfinite(vals)
    rows = rows[finite]
    vals = vals[finite]
    if rows.size == 0:
        return 0.0, 0.0, 0.0

    t_ref = float(bar_epochs[idx[-1]])
    half_life_sec = max(float(half_life_days) * 86_400.0, 1.0)
    ages = np.maximum(0.0, t_ref - np.asarray(bar_epochs[rows], dtype=np.float64))
    weights = np.power(0.5, ages / half_life_sec)
    w_sum = float(weights.sum())
    w2_sum = float(np.square(weights).sum())
    if w_sum <= 1e-12 or w2_sum <= 1e-18:
        return 0.0, 0.0, 0.0

    n_eff = (w_sum * w_sum) / w2_sum
    mean_w = float((weights * vals).sum() / w_sum)
    lift = mean_w * (n_eff / (n_eff + float(shrink_support)))
    lift = float(np.clip(lift, -float(max_lift_bps), float(max_lift_bps)))
    return lift, float(n_eff), float(mean_w)


def _settlement_buckets(
    bar_epochs: np.ndarray, maturity_epoch: np.ndarray, excess: np.ndarray
) -> list[list[int]]:
    """Map each matured bar index ``s`` to the earliest bar ``m`` at/after maturity."""

    n = int(bar_epochs.size)
    buckets: list[list[int]] = [[] for _ in range(n)]
    mat_arr = np.asarray(maturity_epoch, dtype=np.int64)
    exc_arr = np.asarray(excess, dtype=np.float64)
    valid = (mat_arr > 0) & np.isfinite(exc_arr)
    for s in np.flatnonzero(valid):
        mat_ep = int(mat_arr[s])
        m = int(np.searchsorted(bar_epochs, mat_ep, side="left"))
        if m <= s:
            m = int(s) + 1
        if m < n:
            buckets[m].append(int(s))
    return buckets


def _online_dampener(settled_n: int, ewma_hit: float, miss_streak: int) -> float:
    if miss_streak >= 3:
        return 0.0
    if settled_n >= 4 and ewma_hit < 0.45:
        return 0.25
    if settled_n >= 4 and ewma_hit < 0.50:
        return 0.60
    return 1.0


def compute_slow_decay_train_only_features(
    dataset: LabBarDataset,
    selected_patterns: Sequence[MinedPattern],
    train_idx: np.ndarray,
    excess: np.ndarray,
    *,
    half_life_days: float = 14.0,
) -> np.ndarray:
    """Compute 7 train-only 14d half-life time-decayed columns (no online dampener)."""

    if not selected_patterns or dataset.n_bars == 0:
        return np.zeros((dataset.n_bars, len(SLOW_DECAY_FEATURE_NAMES)), dtype=np.float32)
    bar_epochs = np.asarray(dataset.bar_end_epoch, dtype=np.int64)
    exc_arr = np.asarray(excess, dtype=np.float64)
    decayed = [
        replace(
            pat,
            shrunk_lift_bps=time_decayed_pattern_lift(
                pat.mask,
                train_idx,
                exc_arr,
                bar_epochs,
                half_life_days=half_life_days,
            )[0],
        )
        for pat in selected_patterns
    ]
    return fold_pattern_features(dataset, decayed)


def fit_control_model_params(
    dataset: LabBarDataset, labels: HorizonLabels, train_idx: np.ndarray
) -> dict[str, Any]:
    """Fit serialized train-only Ridge control baseline parameters."""

    target = np.asarray(labels.target_change_bps, dtype=np.float64)
    idx = np.asarray(train_idx, dtype=np.int64)
    rows = idx[np.isfinite(target[idx])]
    if rows.size < 12:
        fallback = float(np.mean(target[rows])) if rows.size else 0.0
        return {"coef": [0.0, 0.0, 0.0], "intercept": fallback}
    design = np.column_stack(
        [
            dataset.column("bubble_level_bps").astype(np.float64),
            dataset.column("bubble_vs_recent_center_bps").astype(np.float64),
            np.asarray(labels.crosses_overnight, dtype=np.float64),
        ]
    )
    from sklearn.linear_model import Ridge

    model = Ridge(alpha=1.0)
    model.fit(design[rows], target[rows])
    return {
        "coef": [float(c) for c in model.coef_.tolist()],
        "intercept": float(model.intercept_),
    }


def predict_control_from_params(
    dataset: LabBarDataset,
    crosses_overnight: np.ndarray,
    params: dict[str, Any],
) -> np.ndarray:
    """Evaluate serialized Ridge control baseline parameters causally per bar."""

    design = np.column_stack(
        [
            dataset.column("bubble_level_bps").astype(np.float64),
            dataset.column("bubble_vs_recent_center_bps").astype(np.float64),
            np.asarray(crosses_overnight, dtype=np.float64),
        ]
    )
    coef = np.asarray(params.get("coef") or [0.0, 0.0, 0.0], dtype=np.float64)
    intercept = float(params.get("intercept", 0.0))
    return np.nan_to_num(design @ coef + intercept, nan=intercept, posinf=intercept, neginf=intercept)


def compute_slow_online_from_patterns(
    dataset: LabBarDataset,
    selected_patterns: Sequence[MinedPattern],
    excess: np.ndarray,
    maturity_epoch: np.ndarray,
    *,
    horizon_seconds: int,
    ewma_alpha: float = 0.25,
) -> tuple[np.ndarray, dict[str, float]]:
    """Apply causal online miss-streak dampening over pre-scored ``selected_patterns``."""

    n = dataset.n_bars
    out = np.zeros((n, len(SLOW_DECAY_FEATURE_NAMES)), dtype=np.float32)
    if not selected_patterns or n == 0:
        return out, {"selected_count": 0.0, "mean_final_multiplier": 1.0}

    bar_epochs = np.asarray(dataset.bar_end_epoch, dtype=np.int64)
    exc_arr = np.asarray(excess, dtype=np.float64)
    h_sec = max(int(horizon_seconds), 300)

    base_lifts = [float(pat.shrunk_lift_bps) for pat in selected_patterns]
    masks = [np.asarray(pat.mask, dtype=bool) for pat in selected_patterns]
    families = [str(pat.family) for pat in selected_patterns]
    n_pat = len(base_lifts)
    ewma_hit = np.full(n_pat, 0.55, dtype=np.float64)
    settled_n = np.zeros(n_pat, dtype=np.int64)
    miss_streak = np.zeros(n_pat, dtype=np.int64)
    last_settled_origin = np.full(n_pat, -10**12, dtype=np.int64)
    fired_at: list[list[int]] = [[] for _ in range(n)]
    buckets = _settlement_buckets(bar_epochs, maturity_epoch, exc_arr)

    for t in range(n):
        for s in buckets[t]:
            val = float(exc_arr[s])
            s_ep = int(bar_epochs[s])
            for p_idx in fired_at[s]:
                lift = base_lifts[p_idx]
                if abs(lift) < 1e-12:
                    continue
                if s_ep - int(last_settled_origin[p_idx]) < h_sec:
                    continue
                last_settled_origin[p_idx] = s_ep
                if abs(val) < 1e-12:
                    continue
                hit = 1.0 if (val > 0.0) == (lift > 0.0) else 0.0
                ewma_hit[p_idx] = (1.0 - ewma_alpha) * ewma_hit[p_idx] + ewma_alpha * hit
                settled_n[p_idx] += 1
                miss_streak[p_idx] = 0 if hit > 0.5 else int(miss_streak[p_idx]) + 1

        bull = 0.0
        bear = 0.0
        net = 0.0
        cnt = 0.0
        seq = 0.0
        comp = 0.0
        motif = 0.0
        for p_idx in range(n_pat):
            if not masks[p_idx][t]:
                continue
            fired_at[t].append(p_idx)
            eff = base_lifts[p_idx] * _online_dampener(
                int(settled_n[p_idx]), float(ewma_hit[p_idx]), int(miss_streak[p_idx])
            )
            if abs(eff) < 1e-12:
                continue
            if eff > 0.0:
                bull += eff
            else:
                bear += -eff
            net += eff
            cnt += 1.0
            fam = families[p_idx]
            if fam == "sequence":
                seq += eff
            elif fam == "composite":
                comp += eff
            elif fam == "motif":
                motif += eff

        out[t, 0] = bull
        out[t, 1] = bear
        out[t, 2] = net
        out[t, 3] = cnt
        out[t, 4] = seq
        out[t, 5] = comp
        out[t, 6] = motif

    mults = [
        _online_dampener(int(settled_n[i]), float(ewma_hit[i]), int(miss_streak[i]))
        for i in range(n_pat)
    ]
    return out, {
        "selected_count": float(n_pat),
        "mean_final_multiplier": float(np.mean(mults)) if mults else 1.0,
    }


def compute_slow_decayed_features(
    dataset: LabBarDataset,
    selected_patterns: Sequence[MinedPattern],
    train_idx: np.ndarray,
    excess: np.ndarray,
    maturity_epoch: np.ndarray,
    *,
    horizon_seconds: int,
    half_life_days: float = 14.0,
    ewma_alpha: float = 0.25,
) -> tuple[np.ndarray, dict[str, float]]:
    """Compute 7 causal time-decayed & online-dampened slow pattern columns."""

    if not selected_patterns or dataset.n_bars == 0:
        return np.zeros((dataset.n_bars, len(SLOW_DECAY_FEATURE_NAMES)), dtype=np.float32), {
            "selected_count": 0.0,
            "mean_final_multiplier": 1.0,
        }
    bar_epochs = np.asarray(dataset.bar_end_epoch, dtype=np.int64)
    exc_arr = np.asarray(excess, dtype=np.float64)
    decayed = [
        replace(
            pat,
            shrunk_lift_bps=time_decayed_pattern_lift(
                pat.mask,
                train_idx,
                exc_arr,
                bar_epochs,
                half_life_days=half_life_days,
            )[0],
        )
        for pat in selected_patterns
    ]
    return compute_slow_online_from_patterns(
        dataset,
        decayed,
        exc_arr,
        maturity_epoch,
        horizon_seconds=horizon_seconds,
        ewma_alpha=ewma_alpha,
    )


def evaluate_dual_memory_from_frozen_specs(
    dataset: LabBarDataset,
    tape: EventTape,
    frozen_specs: Sequence[dict[str, Any]],
    control_params: dict[str, Any],
    *,
    horizon: str,
    half_life_hours: float = 6.0,
    sparse_mode: bool = True,
) -> tuple[np.ndarray, list[str]]:
    """Evaluate 14 causal dual-memory columns (7 slow + 7 fast) with exact train/serve parity."""

    n = dataset.n_bars
    total_cols = len(SLOW_DECAY_FEATURE_NAMES) + len(FAST_INTRADAY_FEATURE_NAMES)
    if n == 0:
        return np.zeros((0, total_cols), dtype=np.float32), []

    selected_patterns, triggered_last = replay_frozen_pattern_objects(
        dataset, tape, frozen_specs
    )
    spec = horizon_spec(horizon)
    h_sec = int(spec[1]) * 60
    labels = label_trading_time_horizons(
        dataset.bar_end_epoch, dataset.bubble_bps, (spec,)
    )[horizon]
    control = predict_control_from_params(dataset, labels.crosses_overnight, control_params)
    target = np.asarray(labels.target_change_bps, dtype=np.float64)
    excess = target - control
    aggregates = bar_event_aggregates(tape, dataset)

    slow_mat, _ = compute_slow_online_from_patterns(
        dataset,
        selected_patterns,
        excess,
        labels.maturity_epoch,
        horizon_seconds=h_sec,
    )
    fast_mat, _ = compute_fast_intraday_features(
        dataset,
        aggregates,
        excess,
        labels.maturity_epoch,
        horizon_seconds=h_sec,
        fast_half_life_hours=half_life_hours,
        sparse_mode=sparse_mode,
    )
    return np.hstack([slow_mat, fast_mat]).astype(np.float32), triggered_last


def _causal_quantile_mask(
    values: np.ndarray, *, quantile: float, high: bool, rolling_bars: int, min_val: float | None = None
) -> np.ndarray:
    arr = np.asarray(values, dtype=np.float64)
    series = pd.Series(arr)
    roll = series.rolling(window=int(rolling_bars), min_periods=24)
    q_arr = roll.quantile(float(quantile)).to_numpy(dtype=np.float64)
    med_arr = roll.median().to_numpy(dtype=np.float64)
    finite = np.isfinite(arr) & np.isfinite(q_arr) & np.isfinite(med_arr)
    mask = np.zeros(arr.size, dtype=bool)
    if high:
        thresh = q_arr if min_val is None else np.maximum(q_arr, float(min_val))
        strict_tail = (arr > med_arr) & ((q_arr > med_arr) if min_val is None else True)
        mask[finite] = strict_tail[finite] & (arr[finite] >= thresh[finite])
    else:
        strict_tail = (q_arr < med_arr) & (arr < med_arr)
        mask[finite] = strict_tail[finite] & (arr[finite] <= q_arr[finite])
    return mask


def _build_fast_candidate_masks(
    dataset: LabBarDataset,
    aggregates: BarEventAggregates,
    *,
    rolling_bars: int = 288,
    sparse_mode: bool = True,
) -> list[tuple[str, np.ndarray]]:
    """Build trailing causal microstructure & quote-extremum masks (no train split required)."""

    candidates: list[tuple[str, np.ndarray]] = []
    flag_q = 0.95 if sparse_mode else 0.85
    for name, _token in FLAG_SURGE_DEFS:
        counts = np.asarray(aggregates.flags[name], dtype=np.float64)
        min_v = 2.0 if (sparse_mode and name in COMMON_FAST_FLAGS) else 1.0
        mask = _causal_quantile_mask(
            counts, quantile=flag_q, high=True, rolling_bars=rolling_bars, min_val=min_v
        )
        candidates.append((f"fast:flag:{name}", mask))

    feat_list = SPARSE_FAST_NUMERIC_FEATURES if sparse_mode else FAST_NUMERIC_FEATURES
    hi_q = 0.95 if sparse_mode else 0.85
    lo_q = 0.05 if sparse_mode else 0.15
    for feat in feat_list:
        if feat not in dataset.feature_names:
            continue
        vals = np.asarray(dataset.column(feat), dtype=np.float64)
        candidates.append(
            (
                f"fast:num:{feat}:HIGH",
                _causal_quantile_mask(vals, quantile=hi_q, high=True, rolling_bars=rolling_bars),
            )
        )
        candidates.append(
            (
                f"fast:num:{feat}:LOW",
                _causal_quantile_mask(vals, quantile=lo_q, high=False, rolling_bars=rolling_bars),
            )
        )
    return candidates


def compute_fast_motif_features(
    dataset: LabBarDataset,
    excess: np.ndarray,
    maturity_epoch: np.ndarray,
    *,
    horizon_seconds: int,
    window_bars: int = 6,
    max_age_seconds: int = 48 * 3600,
    dist_threshold: float = 1.35,
    prior_k: float = 4.0,
    cap_bps: float = 20.0,
    half_life_hours: float = 6.0,
) -> tuple[np.ndarray, np.ndarray]:
    """Compute causal 48h streaming trajectory motif lift and match counts."""

    n = dataset.n_bars
    lift_out = np.zeros(n, dtype=np.float64)
    count_out = np.zeros(n, dtype=np.float64)
    if n < window_bars + 4:
        return lift_out, count_out

    bar_epochs = np.asarray(dataset.bar_end_epoch, dtype=np.int64)
    mat_arr = np.asarray(maturity_epoch, dtype=np.int64)
    exc_arr = np.asarray(excess, dtype=np.float64)
    bubble = np.nan_to_num(np.asarray(dataset.bubble_bps, dtype=np.float64), nan=0.0)
    dbub = np.zeros_like(bubble)
    dbub[1:] = np.diff(bubble)
    if "intrabar_ofi_qty_15m" in dataset.feature_names:
        ofi = np.nan_to_num(
            np.asarray(dataset.column("intrabar_ofi_qty_15m"), dtype=np.float64), nan=0.0
        )
    else:
        ofi = np.zeros_like(bubble)

    dim = 2 * int(window_bars)
    shapes = np.zeros((n, dim), dtype=np.float64)
    valid_shape = np.zeros(n, dtype=bool)
    for t in range(window_bars - 1, n):
        s0 = t - window_bars + 1
        c1 = dbub[s0 : t + 1]
        c2 = ofi[s0 : t + 1]
        c1_std = float(c1.std())
        c2_std = float(c2.std())
        n1 = (c1 - float(c1.mean())) / c1_std if c1_std > 1e-9 else np.zeros_like(c1)
        n2 = (c2 - float(c2.mean())) / c2_std if c2_std > 1e-9 else np.zeros_like(c2)
        vec = np.concatenate([n1, n2])
        norm = float(np.linalg.norm(vec))
        if norm > 1e-9 and np.all(np.isfinite(vec)):
            shapes[t] = vec / norm
            valid_shape[t] = True

    h_sec = max(int(horizon_seconds), 300)
    half_life_sec = max(float(half_life_hours) * 3600.0, 1.0)
    cos_min = 1.0 - (float(dist_threshold) ** 2) / 2.0

    for t in range(window_bars * 2, n):
        if not valid_shape[t]:
            continue
        t_ep = int(bar_epochs[t])
        lo_ep = t_ep - int(max_age_seconds)
        lo_idx = int(np.searchsorted(bar_epochs, lo_ep, side="left"))
        hi_idx = t - window_bars + 1
        if hi_idx <= lo_idx:
            continue
        cands = np.arange(lo_idx, hi_idx, dtype=np.int64)
        ok = (
            valid_shape[cands]
            & (mat_arr[cands] > 0)
            & (mat_arr[cands] <= t_ep)
            & np.isfinite(exc_arr[cands])
        )
        cands = cands[ok]
        if cands.size < 2:
            continue

        dots = shapes[cands] @ shapes[t]
        near_mask = dots >= cos_min
        cands = cands[near_mask]
        dots = dots[near_mask]
        if cands.size < 2:
            continue

        dists = np.sqrt(np.maximum(0.0, 2.0 - 2.0 * dots))
        # Deduplicate matches on candidate index descending (newest first) enforcing horizon spacing
        selected_pos: list[int] = []
        last_ep = 10**12
        for pos in range(int(cands.size) - 1, -1, -1):
            c_ep = int(bar_epochs[cands[pos]])
            if last_ep - c_ep >= h_sec:
                selected_pos.append(pos)
                last_ep = c_ep
        if len(selected_pos) < 2:
            continue

        sel_idx = cands[selected_pos]
        sel_d = dists[selected_pos]
        ages = np.maximum(0.0, float(t_ep) - bar_epochs[sel_idx].astype(np.float64))
        weights = np.power(0.5, ages / half_life_sec) * (1.0 / (1.0 + sel_d))
        w_sum = float(weights.sum())
        w2_sum = float(np.square(weights).sum())
        if w_sum <= 1e-12 or w2_sum <= 1e-18:
            continue
        n_eff = (w_sum * w_sum) / w2_sum
        mean_w = float((weights * exc_arr[sel_idx]).sum() / w_sum)
        lift = mean_w * (n_eff / (n_eff + float(prior_k)))
        lift_out[t] = float(np.clip(lift, -float(cap_bps), float(cap_bps)))
        count_out[t] = float(len(selected_pos))

    return lift_out, count_out


def compute_fast_intraday_features(
    dataset: LabBarDataset,
    aggregates: BarEventAggregates,
    excess: np.ndarray,
    maturity_epoch: np.ndarray,
    *,
    horizon_seconds: int,
    fast_half_life_hours: float = 6.0,
    fast_prior_k: float = 6.0,
    fast_cap_bps: float = 25.0,
    fast_net_cap_bps: float = 35.0,
    repeat_window_seconds: int = 3 * 3600,
    ewma_alpha: float = 0.35,
    include_motif: bool = True,
    sparse_mode: bool = True,
) -> tuple[np.ndarray, dict[str, Any]]:
    """Compute 7 strictly causal fast-memory intraday pattern & motif features."""

    n = dataset.n_bars
    out = np.zeros((n, len(FAST_INTRADAY_FEATURE_NAMES)), dtype=np.float32)
    if n == 0:
        return out, {"candidate_count": 0, "nonzero_rate": 0.0, "top_patterns": []}

    bar_epochs = np.asarray(dataset.bar_end_epoch, dtype=np.int64)
    exc_arr = np.asarray(excess, dtype=np.float64)
    h_sec = max(int(horizon_seconds), 300)
    hl_sec = max(float(fast_half_life_hours) * 3600.0, 1.0)
    min_n_eff = 2.5 if sparse_mode else 2.0

    cands = _build_fast_candidate_masks(dataset, aggregates, sparse_mode=sparse_mode)
    n_pat = len(cands)
    names = [name for name, _ in cands]
    masks = [mask for _, mask in cands]

    sw = np.zeros(n_pat, dtype=np.float64)
    swx = np.zeros(n_pat, dtype=np.float64)
    sw2 = np.zeros(n_pat, dtype=np.float64)
    ewma_hit = np.full(n_pat, 0.55, dtype=np.float64)
    settled_n = np.zeros(n_pat, dtype=np.int64)
    miss_streak = np.zeros(n_pat, dtype=np.int64)
    last_settled_origin = np.full(n_pat, -10**12, dtype=np.int64)
    recent_fires: list[deque[int]] = [deque() for _ in range(n_pat)]
    activation_counts = np.zeros(n_pat, dtype=np.int64)

    fired_at: list[list[int]] = [[] for _ in range(n)]
    buckets = _settlement_buckets(bar_epochs, maturity_epoch, exc_arr)

    for t in range(n):
        t_ep = int(bar_epochs[t])
        if t > 0:
            dt = max(0.0, float(t_ep - int(bar_epochs[t - 1])))
            if dt > 0.0:
                decay = 0.5 ** (dt / hl_sec)
                sw *= decay
                swx *= decay
                sw2 *= decay * decay

        for s in buckets[t]:
            val = float(exc_arr[s])
            s_ep = int(bar_epochs[s])
            age = max(0.0, float(t_ep - s_ep))
            w_s = 0.5 ** (age / hl_sec)
            for p_idx in fired_at[s]:
                if s_ep - int(last_settled_origin[p_idx]) < h_sec:
                    continue
                last_settled_origin[p_idx] = s_ep
                if sw[p_idx] > 1e-12 and sw2[p_idx] > 1e-18 and abs(val) >= 1e-12:
                    n_eff_prev = (sw[p_idx] * sw[p_idx]) / sw2[p_idx]
                    prev_mean = swx[p_idx] / sw[p_idx]
                    if n_eff_prev >= 2.0 and abs(prev_mean) >= 1e-12:
                        hit = 1.0 if (val > 0.0) == (prev_mean > 0.0) else 0.0
                        ewma_hit[p_idx] = (
                            (1.0 - ewma_alpha) * ewma_hit[p_idx] + ewma_alpha * hit
                        )
                        settled_n[p_idx] += 1
                        miss_streak[p_idx] = 0 if hit > 0.5 else int(miss_streak[p_idx]) + 1

                sw[p_idx] += w_s
                swx[p_idx] += w_s * val
                sw2[p_idx] += w_s * w_s

        bull = 0.0
        bear = 0.0
        net = 0.0
        cnt = 0.0
        repeat_max = 0.0
        for p_idx in range(n_pat):
            if not masks[p_idx][t]:
                continue
            fired_at[t].append(p_idx)
            q = recent_fires[p_idx]
            q.append(t_ep)
            cutoff_q = t_ep - int(repeat_window_seconds)
            while q and q[0] < cutoff_q:
                q.popleft()
            if len(q) > repeat_max:
                repeat_max = float(len(q))

            if sparse_mode and len(q) < 2:
                continue
            # Fast Kill Switch + Bayesian Ramp-Up
            if miss_streak[p_idx] >= 2:
                continue
            if settled_n[p_idx] >= 3 and ewma_hit[p_idx] < 0.45:
                continue
            if sw2[p_idx] <= 1e-18 or sw[p_idx] <= 1e-12:
                continue
            n_eff = (sw[p_idx] * sw[p_idx]) / sw2[p_idx]
            if n_eff < min_n_eff:
                continue
            mean_w = swx[p_idx] / sw[p_idx]
            lift = mean_w * (n_eff / (n_eff + float(fast_prior_k)))
            lift = float(np.clip(lift, -float(fast_cap_bps), float(fast_cap_bps)))
            if abs(lift) < 1e-12:
                continue
            if lift > 0.0:
                bull += lift
            else:
                bear += -lift
            net += lift
            cnt += 1.0
            activation_counts[p_idx] += 1

        out[t, 0] = bull
        out[t, 1] = bear
        out[t, 2] = float(np.clip(net, -float(fast_net_cap_bps), float(fast_net_cap_bps)))
        out[t, 3] = cnt
        out[t, 4] = repeat_max

    if include_motif:
        motif_lift, motif_cnt = compute_fast_motif_features(
            dataset,
            exc_arr,
            maturity_epoch,
            horizon_seconds=h_sec,
            dist_threshold=0.95 if sparse_mode else 1.35,
        )
        out[:, 5] = motif_lift.astype(np.float32)
        out[:, 6] = motif_cnt.astype(np.float32)

    top_order = np.argsort(-activation_counts)[:5]
    top_patterns = [
        {"name": names[i], "active_bars": int(activation_counts[i])}
        for i in top_order
        if activation_counts[i] > 0
    ]
    nonzero_rate = float(np.mean((np.abs(out[:, 2]) + np.abs(out[:, 5])) > 0.0)) if n > 0 else 0.0
    return out, {
        "candidate_count": int(n_pat),
        "nonzero_rate": round(nonzero_rate, 4),
        "top_patterns": top_patterns,
    }


def _evaluate_predictions(
    actual_bps: np.ndarray,
    pred_bps: np.ndarray,
    parity_toman: np.ndarray,
    baseline_mae_bps: float | None = None,
) -> dict[str, Any]:
    act = np.asarray(actual_bps, dtype=np.float64)
    prd = np.asarray(pred_bps, dtype=np.float64)
    par = np.asarray(parity_toman, dtype=np.float64)
    finite = np.isfinite(act) & np.isfinite(prd) & np.isfinite(par)
    n = int(np.count_nonzero(finite))
    if n <= 0:
        return {
            "n": 0,
            "mae_bps": None,
            "mae_toman": None,
            "skill_vs_zero_pct": None,
            "delta_vs_baseline_pct": None,
            "dir_acc": None,
        }
    act_f = act[finite]
    prd_f = prd[finite]
    par_f = par[finite]
    abs_err_bps = np.abs(act_f - prd_f)
    abs_err_toman = abs_err_bps * par_f / 10_000.0
    mae_bps = float(abs_err_bps.mean())
    mae_toman = float(abs_err_toman.mean())
    zero_mae = float(np.abs(act_f).mean())
    skill = round(100.0 * (1.0 - mae_bps / zero_mae), 2) if zero_mae > 1e-9 else None
    delta_base = (
        round(100.0 * (1.0 - mae_bps / baseline_mae_bps), 2)
        if baseline_mae_bps is not None and baseline_mae_bps > 1e-9
        else None
    )

    nz = np.abs(act_f) > 1e-9
    if np.any(nz):
        hits = np.where(
            np.abs(prd_f[nz]) > 1e-9,
            (np.sign(act_f[nz]) == np.sign(prd_f[nz])).astype(np.float64),
            0.0,
        )
        dir_acc = round(float(hits.mean()), 4)
    else:
        dir_acc = 0.0

    return {
        "n": n,
        "mae_bps": round(mae_bps, 3),
        "mae_toman": int(round(mae_toman)),
        "skill_vs_zero_pct": skill,
        "delta_vs_baseline_pct": delta_base,
        "dir_acc": dir_acc,
    }


def _slice_evaluations(
    bar_epochs: np.ndarray,
    labels: HorizonLabels,
    eval_idx: np.ndarray,
    preds_by_arm: dict[str, np.ndarray],
    parity_toman: np.ndarray,
) -> dict[str, dict[str, dict[str, Any]]]:
    idx = np.asarray(eval_idx, dtype=np.int64)
    if idx.size == 0:
        empty_arms = {arm: _evaluate_predictions(np.array([]), np.array([]), np.array([])) for arm in ARM_ORDER}
        return {"all": empty_arms, "intraday": empty_arms, "overnight": empty_arms, "nonoverlapping": empty_arms}

    ov = np.asarray(labels.crosses_overnight[idx], dtype=bool)
    nonov_idx = nonoverlapping_indices(bar_epochs, labels.maturity_epoch, idx)

    slices = {
        "all": idx,
        "intraday": idx[~ov],
        "overnight": idx[ov],
        "nonoverlapping": nonov_idx,
    }
    target = np.asarray(labels.target_change_bps, dtype=np.float64)
    results: dict[str, dict[str, dict[str, Any]]] = {}
    for slice_name, s_idx in slices.items():
        base_eval = _evaluate_predictions(
            target[s_idx], preds_by_arm["baseline_static"][s_idx], parity_toman[s_idx]
        )
        base_mae = float(base_eval["mae_bps"]) if base_eval["mae_bps"] is not None else None
        arm_map: dict[str, dict[str, Any]] = {}
        for arm in ARM_ORDER:
            arm_map[arm] = _evaluate_predictions(
                target[s_idx],
                preds_by_arm[arm][s_idx],
                parity_toman[s_idx],
                baseline_mae_bps=None if arm == "baseline_static" else base_mae,
            )
        results[slice_name] = arm_map
    return results


def _tune_residual_lambda(
    base_val_pred: np.ndarray,
    fast_val_sig: np.ndarray,
    y_val: np.ndarray,
) -> float:
    best_lam = 0.0
    best_mae = float("inf")
    for lam in (0.0, 0.05, 0.10, 0.15, 0.20, 0.25, 0.35, 0.50):
        pred = base_val_pred + lam * fast_val_sig
        mae = float(np.mean(np.abs(y_val - pred)))
        if mae < best_mae - 1e-9:
            best_mae = mae
            best_lam = float(lam)
    return best_lam


def _horizon_verdict(slice_metrics: dict[str, dict[str, dict[str, Any]]]) -> dict[str, Any]:
    all_m = slice_metrics.get("all", {})
    nonov_m = slice_metrics.get("nonoverlapping", {})
    base_all = all_m.get("baseline_static", {})
    base_nonov = nonov_m.get("baseline_static", {})

    best_arm = "baseline_static"
    best_mae = base_all.get("mae_bps") or float("inf")
    winners: list[str] = []
    for arm in (
        "slow_decay_train_only",
        "slow_time_decay",
        "fast_intraday_only",
        "dual_memory_lgbm",
        "dual_memory_residual",
    ):
        m_all = all_m.get(arm, {})
        m_nov = nonov_m.get(arm, {})
        mae_a = m_all.get("mae_bps")
        mae_n = m_nov.get("mae_bps")
        dir_a = m_all.get("dir_acc")
        b_all = base_all.get("mae_bps")
        b_nov = base_nonov.get("mae_bps")
        b_dir = base_all.get("dir_acc")
        if mae_a is None or mae_n is None or b_all is None or b_nov is None:
            continue
        if mae_a < best_mae:
            best_mae = mae_a
            best_arm = arm
        if mae_a < b_all and mae_n < b_nov and (b_dir is None or (dir_a is not None and dir_a >= b_dir - 0.005)):
            winners.append(arm)

    status = "PROMOTE" if winners else ("MARGINAL" if best_arm != "baseline_static" else "KEEP_BASELINE")
    return {
        "status": status,
        "best_arm": best_arm,
        "promotable_arms": winners,
    }


def run_dual_memory_10d_ablation(
    dataset: LabBarDataset,
    tape: EventTape,
    *,
    horizons: Sequence[str] = DEFAULT_HORIZONS,
    test_days: int = 10,
    embargo_seconds: int = 86_400,
    val_fraction: float = 0.15,
    min_support: int = 30,
    min_weeks: int = 3,
    min_t_stat: float = 2.0,
    half_life_days: float = 14.0,
    fast_half_life_hours: float = 6.0,
    sparse_mode: bool = True,
    n_jobs: int = 8,
    seed: int = 0,
    progress: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    """Run strictly causal 10-day frozen-cutoff ablation across 7 pattern-memory arms."""

    from core.market_intelligence.bubble_lab_shadow import _design_for_horizon

    horizon_names = tuple(horizons)
    specs = tuple(horizon_spec(h) for h in horizon_names)
    labels_by_horizon = label_trading_time_horizons(
        dataset.bar_end_epoch, dataset.bubble_bps, specs
    )
    bar_epochs = np.asarray(dataset.bar_end_epoch, dtype=np.int64)
    cutoff_epoch = int(bar_epochs[-1]) - int(test_days) * 86_400

    aggregates = bar_event_aggregates(tape, dataset)
    streams_all = build_token_streams(tape, dataset, np.arange(dataset.n_bars, dtype=np.int64))
    weeks = iso_weeks(bar_epochs)
    intrabar = dataset.matrix(dataset.intrabar_feature_names)
    parity = np.asarray(dataset.parity_price_toman, dtype=np.float64)

    per_horizon: dict[str, Any] = {}
    for h_name in horizon_names:
        labels = labels_by_horizon[h_name]
        target = np.asarray(labels.target_change_bps, dtype=np.float64)
        h_sec = int(labels.minutes) * 60
        matched = np.flatnonzero(labels.matched() & np.isfinite(target))

        pre_idx = matched[labels.maturity_epoch[matched] <= cutoff_epoch]
        test_idx = matched[bar_epochs[matched] > cutoff_epoch]
        if pre_idx.size < 40 or test_idx.size < 10:
            raise ValueError(
                f"insufficient rows for horizon {h_name}: pre={pre_idx.size}, test={test_idx.size}"
            )

        val_n = min(
            max(int(round(pre_idx.size * float(val_fraction))), 25),
            max(pre_idx.size // 3, 1),
        )
        h_val_idx = pre_idx[-val_n:]
        val_start_ep = int(bar_epochs[int(h_val_idx[0])])
        train_cutoff = val_start_ep - int(embargo_seconds)
        h_train_idx = pre_idx[labels.maturity_epoch[pre_idx] <= train_cutoff]
        if h_train_idx.size < 30:
            h_train_idx = pre_idx[:-val_n]

        # Strictly pre-cutoff control & slow pattern mining on h_train_idx ONLY
        control = fit_control_baseline(dataset, labels, h_train_idx)
        excess = target - control

        candidates = mine_atomic_events(
            dataset, h_train_idx, h_name, aggregates=aggregates
        )
        candidates += mine_gapped_sequences(
            tape,
            dataset,
            h_train_idx,
            h_name,
            min_support=min_support,
            min_weeks=min_weeks,
            streams=streams_all.for_train(h_train_idx),
            weeks=weeks,
        )
        candidates += mine_stumpy_motifs(
            dataset, h_train_idx, h_name, m=12, max_motifs=12, backend="auto"
        )
        score_candidates(candidates, excess, h_train_idx, weeks)
        level1 = [
            p
            for p in candidates
            if p.selectable(
                min_support=min_support, min_weeks=min_weeks, min_t_stat=min_t_stat
            )
        ]
        level1.sort(key=lambda p: -abs(p.train_t_stat))
        composites = mine_composite_patterns(dataset, h_name, level1)
        score_candidates(composites, excess, h_train_idx, weeks)
        candidates += composites
        selected_patterns = [
            p
            for p in candidates
            if p.selectable(
                min_support=min_support, min_weeks=min_weeks, min_t_stat=min_t_stat
            )
        ]

        static_pat = fold_pattern_features(dataset, selected_patterns)
        slow_train_pat = compute_slow_decay_train_only_features(
            dataset,
            selected_patterns,
            h_train_idx,
            excess,
            half_life_days=half_life_days,
        )
        slow_pat, slow_diag = compute_slow_decayed_features(
            dataset,
            selected_patterns,
            h_train_idx,
            excess,
            labels.maturity_epoch,
            horizon_seconds=h_sec,
            half_life_days=half_life_days,
        )
        fast_pat, fast_diag = compute_fast_intraday_features(
            dataset,
            aggregates,
            excess,
            labels.maturity_epoch,
            horizon_seconds=h_sec,
            fast_half_life_hours=fast_half_life_hours,
            sparse_mode=sparse_mode,
        )

        n_bars = dataset.n_bars
        preds_by_arm: dict[str, np.ndarray] = {
            "zero_change": np.zeros(n_bars, dtype=np.float64)
        }

        arm_designs = {
            "baseline_static": _design_for_horizon(
                dataset,
                dataset.quote_feature_names,
                labels.crosses_overnight,
                extra=np.hstack([intrabar, static_pat]),
            ),
            "slow_decay_train_only": _design_for_horizon(
                dataset,
                dataset.quote_feature_names,
                labels.crosses_overnight,
                extra=np.hstack([intrabar, slow_train_pat]),
            ),
            "slow_time_decay": _design_for_horizon(
                dataset,
                dataset.quote_feature_names,
                labels.crosses_overnight,
                extra=np.hstack([intrabar, slow_pat]),
            ),
            "fast_intraday_only": _design_for_horizon(
                dataset,
                dataset.quote_feature_names,
                labels.crosses_overnight,
                extra=np.hstack([intrabar, fast_pat]),
            ),
            "dual_memory_lgbm": _design_for_horizon(
                dataset,
                dataset.quote_feature_names,
                labels.crosses_overnight,
                extra=np.hstack([intrabar, slow_pat, fast_pat]),
            ),
        }

        for arm_name, design in arm_designs.items():
            reg = fit_lightgbm(
                design[h_train_idx],
                target[h_train_idx],
                seed=seed,
                n_jobs=n_jobs,
                X_val=design[h_val_idx] if h_val_idx.size >= 20 else None,
                y_val=target[h_val_idx] if h_val_idx.size >= 20 else None,
            )
            preds_by_arm[arm_name] = np.asarray(reg.predict(design), dtype=np.float64)

        fast_sig = fast_pat[:, 2].astype(np.float64) + fast_pat[:, 5].astype(np.float64)
        res_lambda = _tune_residual_lambda(
            preds_by_arm["baseline_static"][h_val_idx], fast_sig[h_val_idx], target[h_val_idx]
        )
        preds_by_arm["dual_memory_residual"] = (
            preds_by_arm["baseline_static"] + res_lambda * fast_sig
        )

        slice_metrics = _slice_evaluations(
            bar_epochs, labels, test_idx, preds_by_arm, parity
        )
        verdict = _horizon_verdict(slice_metrics)
        test_fast_active = float(
            np.mean((np.abs(fast_pat[test_idx, 2]) + np.abs(fast_pat[test_idx, 5])) > 0.0)
        )
        per_horizon[h_name] = {
            "minutes": int(labels.minutes),
            "selected_slow_patterns": len(selected_patterns),
            "train_n": int(h_train_idx.size),
            "val_n": int(h_val_idx.size),
            "test_n": int(test_idx.size),
            "tuned_residual_lambda": float(res_lambda),
            "slow_diagnostics": slow_diag,
            "fast_diagnostics": {
                **fast_diag,
                "test_nonzero_rate": round(test_fast_active, 4),
            },
            "slices": slice_metrics,
            "verdict": verdict,
        }
        if progress is not None:
            b_mae = slice_metrics["all"]["baseline_static"]["mae_bps"]
            d_mae = slice_metrics["all"]["dual_memory_lgbm"]["mae_bps"]
            r_mae = slice_metrics["all"]["dual_memory_residual"]["mae_bps"]
            progress(
                f"{h_name}: test={test_idx.size} slow_pats={len(selected_patterns)} "
                f"base={b_mae} dual_lgbm={d_mae} dual_res={r_mae} (lam={res_lambda}) verdict={verdict['status']}"
            )

    promote_horizons = [
        h for h in horizon_names if per_horizon[h]["verdict"]["status"] == "PROMOTE"
    ]
    overall_status = (
        "PROMOTE"
        if len(promote_horizons) == len(horizon_names)
        else ("SELECTIVE_SHORT_HORIZON_ONLY" if promote_horizons else "KEEP_BASELINE")
    )
    return {
        "generated_at_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "test_days": int(test_days),
        "cutoff_epoch": int(cutoff_epoch),
        "last_bar_epoch": int(bar_epochs[-1]),
        "embargo_seconds": int(embargo_seconds),
        "half_life_days": float(half_life_days),
        "fast_half_life_hours": float(fast_half_life_hours),
        "sparse_mode": bool(sparse_mode),
        "overall_verdict": {
            "status": overall_status,
            "promote_horizons": promote_horizons,
        },
        "horizons": per_horizon,
    }


def render_dual_memory_10d_md(report: dict[str, Any]) -> str:
    """Render a compact Markdown scorecard table for the 10-day cutoff ablation."""

    ov = report.get("overall_verdict") or {}
    lines = [
        "# Bubble Lab Dual-Memory 10-Day Frozen-Cutoff Ablation",
        "",
        f"- Generated (UTC): `{report.get('generated_at_utc', '')}`",
        f"- Frozen Cutoff Epoch: `{report.get('cutoff_epoch')}` -> Last Bar: `{report.get('last_bar_epoch')}` (`test_days={report.get('test_days')}`)",
        f"- Slow Half-Life: `{report.get('half_life_days')}d` | Fast Half-Life: `{report.get('fast_half_life_hours')}h` | Sparse Fast: `{report.get('sparse_mode')}` | Embargo: `{report.get('embargo_seconds')}s`",
        f"- Overall Verdict: **`{ov.get('status', 'KEEP_BASELINE')}`** (promotable horizons: `{ov.get('promote_horizons', [])}`)",
        "",
    ]
    for h_name, h_doc in (report.get("horizons") or {}).items():
        v = h_doc.get("verdict") or {}
        lines.extend(
            [
                f"## Horizon `{h_name}` (`{h_doc.get('minutes')}m`) — Verdict: `{v.get('status')}` (best: `{v.get('best_arm')}`)",
                "",
                f"- Samples: `train={h_doc.get('train_n')}`, `val={h_doc.get('val_n')}`, `test={h_doc.get('test_n')}` | Slow patterns: `{h_doc.get('selected_slow_patterns')}` | Residual `lambda_fast={h_doc.get('tuned_residual_lambda')}`",
                f"- Slow mean online mult: `{(h_doc.get('slow_diagnostics') or {}).get('mean_final_multiplier')}` | Fast test nonzero rate: `{(h_doc.get('fast_diagnostics') or {}).get('test_nonzero_rate')}`",
                "",
                "| Slice | Arm | n | MAE (bps) | MAE (Toman) | Skill vs Zero | vs Baseline | Dir Acc |",
                "|---|---|---:|---:|---:|---:|---:|---:|",
            ]
        )
        slices = h_doc.get("slices") or {}
        for slice_name in ("all", "intraday", "overnight", "nonoverlapping"):
            arm_map = slices.get(slice_name) or {}
            for arm in ARM_ORDER:
                m = arm_map.get(arm) or {}
                lines.append(
                    f"| `{slice_name}` | `{arm}` | {m.get('n', 0)} | {m.get('mae_bps')} | "
                    f"{m.get('mae_toman')} | {m.get('skill_vs_zero_pct')}% | "
                    f"{m.get('delta_vs_baseline_pct')}% | {m.get('dir_acc')} |"
                )
        lines.append("")
    return "\n".join(lines)


def save_dual_memory_report(out_dir: str | Path, report: dict[str, Any]) -> tuple[Path, Path]:
    dest = Path(out_dir)
    dest.mkdir(parents=True, exist_ok=True)
    json_path = dest / "dual_memory_10d_report.json"
    md_path = dest / "dual_memory_10d_report.md"
    json_path.write_text(
        json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )
    md_path.write_text(render_dual_memory_10d_md(report), encoding="utf-8")
    return json_path, md_path
