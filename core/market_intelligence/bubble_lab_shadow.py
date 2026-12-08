"""Isolated Phase 2B read-only Live Shadow Mode for the 7 Phase 2A PASS horizons.

Trains a strictly causal frozen champion bundle (frozen pattern rules,
calibrated LightGBM point + 6-class transition heads, stabilized Granite TTM-r2.1
weights, and regime-aware intraday/overnight ensemble weights), incrementally
syncs a read-only 10-day Postgres tail cache, and logs every 5-minute
pre-maturity forecast alongside its settled ground-truth outcome in an
isolated SQLite ledger.

Never imports or mutates ``apps/``, live production ``private_gold*.py`` state,
``ml-venv``, Docker containers, or production systemd units.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timezone
import json
import math
import os
from pathlib import Path
import pickle
import sqlite3
import subprocess
import time
from typing import Any, Callable, Sequence
import uuid

import numpy as np
import pyarrow as pa
import pyarrow.parquet as pq

from core.market_intelligence.bubble_lab_calendar import (
    HorizonLabels,
    TRANSITION_CODES,
    TRANSITION_STATES,
    advance_trading_time,
    horizon_spec,
    horizon_step_index,
    label_trading_time_horizons,
    transition_codes,
    zone_names,
)
from core.market_intelligence.bubble_lab_dual_memory import (
    evaluate_dual_memory_from_frozen_specs,
    fit_control_model_params,
    predict_control_from_params,
    time_decayed_pattern_lift,
)
from core.market_intelligence.bubble_lab_models import (
    PAST_STATE_MAX_OVERNIGHT_WEIGHT,
    TTM_MAX_OVERNIGHT_MINUTES,
    GraniteTTMHarness,
    _empirical_probs_by_regime,
    _past_state_priors_for_rows,
    _sigma_from_residuals,
    _solve_shrunk_mae_weights,
    _solve_simplex_brier_weights,
    _temperature_scale_probs,
    build_ttm_future_grid,
    configure_hf_home,
    fit_lightgbm,
    ttm_context_rows,
    ttm_standardized_channels,
)
from core.market_intelligence.bubble_lab_patterns import (
    MinedPattern,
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
from core.market_intelligence.bubble_lab_tape import EventTape, LabBarDataset

SHADOW_PASS_HORIZONS: tuple[str, ...] = (
    "30m",
    "45m",
    "60m",
    "90m",
    "120m",
    "240m",
    "300m",
)
DUAL_MEMORY_HORIZONS: tuple[str, ...] = ("30m", "45m", "60m")
SHADOW_MODELS: tuple[str, ...] = (
    "past_state",
    "lgbm_quote_spreads",
    "lgbm_spreads_plus_patterns",
    "granite_ttm_finetuned",
    "offer_seq_hybrid",
    "regime_ensemble_v2",
)
DEFAULT_SHADOW_DIR = Path(
    "/srv/trading-bot/market-data/research-models/bubble-pattern-lab-shadow"
)
DEFAULT_PROD_LEDGER_PATH = Path(
    "/srv/trading-bot/market-data/state/coin-estimator/coin-estimator/private-gold-calibration.sqlite3"
)
POSTGRES_CONTAINER = "market-private-pipeline-primary-market-database-1"
OFFER_FORMS = {"PHYSICAL", "PAPER_NORMAL", "PAPER_REVERSE", "PAPER_SWIM"}
OFFER_TERMS = {"CASH", "TODAY", "TOMORROW", "SPOT", "UNKNOWN"}
OFFER_SIDES = {"BUY", "SELL", "MID", "UNKNOWN"}
QUOTE_SOURCES: dict[str, tuple[str, str, float, float]] = {
    "XAUUSD": ("XAUUSD", "USD_PER_TROY_OUNCE", 1500.0, 10000.0),
    "PAXG_USD_PROXY": ("PAXG", "USD_PER_TROY_OUNCE", 1500.0, 10000.0),
    "USDT_IRT": ("USDT_TOMAN", "TOMAN_PER_USDT", 40000.0, 1000000.0),
    "MELTED_GOLD_AGGREGATE": (
        "GOLD_AGGREGATE",
        "TOMAN_PER_MESGHAL_750",
        30000000.0,
        250000000.0,
    ),
    "MELTED_GOLD_UNION": (
        "GOLD_UNION",
        "TOMAN_PER_MESGHAL_750",
        30000000.0,
        250000000.0,
    ),
}


def _atomic_write_bytes(path: Path, payload: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp.{os.getpid()}.{uuid.uuid4().hex}")
    tmp.write_bytes(payload)
    os.replace(tmp, path)


def _atomic_write_text(path: Path, text: str) -> None:
    _atomic_write_bytes(path, text.encode("utf-8"))


def _fit_past_state_table(
    labels: HorizonLabels, fit_rows: np.ndarray
) -> dict[str, Any]:
    target = np.asarray(labels.target_change_bps, dtype=np.float64)
    zone = np.asarray(labels.start_zone, dtype=object)
    overnight = np.asarray(labels.crosses_overnight, dtype=bool)
    transitions = transition_codes(
        np.asarray(labels.target_final_bps, dtype=np.float64) - target,
        target,
        float(labels.threshold_bps),
    )
    clean = np.asarray(fit_rows, dtype=np.int64)
    clean = clean[np.isfinite(target[clean])]
    global_mean = float(np.mean(target[clean])) if clean.size else 0.0
    global_counts = np.ones(6, dtype=np.float64)
    if clean.size:
        valid = transitions[clean] >= 0
        if np.any(valid):
            global_counts = (
                np.bincount(transitions[clean][valid], minlength=6).astype(np.float64)
                + 1.0
            )
    global_prob = global_counts / global_counts.sum()
    groups: dict[tuple[str, bool], tuple[float, np.ndarray]] = {}
    if clean.size:
        for key in {(str(z), bool(o)) for z, o in zip(zone[clean], overnight[clean])}:
            grp = clean[(zone[clean] == key[0]) & (overnight[clean] == key[1])]
            if grp.size == 0:
                continue
            counts = np.ones(6, dtype=np.float64)
            valid = transitions[grp] >= 0
            if np.any(valid):
                counts += np.bincount(transitions[grp][valid], minlength=6)
            groups[key] = (float(np.mean(target[grp])), counts / counts.sum())
    return {
        "global_mean": global_mean,
        "global_prob": global_prob,
        "groups": groups,
    }


def _apply_past_state_table(
    table: dict[str, Any],
    start_zone: np.ndarray,
    crosses_overnight: np.ndarray,
) -> tuple[np.ndarray, np.ndarray]:
    n = len(start_zone)
    pred = np.full(n, float(table["global_mean"]), dtype=np.float64)
    prob = np.tile(np.asarray(table["global_prob"], dtype=np.float64), (n, 1))
    groups = table["groups"]
    for idx in range(n):
        key = (str(start_zone[idx]), bool(crosses_overnight[idx]))
        if key in groups:
            pred[idx] = float(groups[key][0])
            prob[idx] = np.asarray(groups[key][1], dtype=np.float64)
    return pred, prob


def _scatter_clf_proba(
    clf: Any, present: np.ndarray, X_block: np.ndarray
) -> np.ndarray:
    if X_block.shape[0] == 0:
        return np.zeros((0, 6), dtype=np.float64)
    raw = np.asarray(clf.predict_proba(X_block), dtype=np.float64)
    if raw.ndim == 1:
        raw = np.column_stack([1.0 - raw, raw])
    full = np.full((X_block.shape[0], 6), 1e-5, dtype=np.float64)
    full[:, present] = np.clip(raw, 1e-5, 1.0)
    return full / full.sum(axis=1, keepdims=True)


def _fit_transition_head_and_calibrator(
    X_train: np.ndarray,
    y_train_codes: np.ndarray,
    X_val: np.ndarray,
    y_val_codes: np.ndarray,
    prior_val: np.ndarray,
    *,
    seed: int,
    n_jobs: int,
) -> tuple[dict[str, Any], np.ndarray]:
    """Fit 6-class LightGBM head on ``train`` and calibrate blend + T on ``val``."""

    import lightgbm as lgb

    train_codes = np.asarray(y_train_codes, dtype=np.int64)
    valid_train = (train_codes >= 0) & (train_codes < 6)
    p_val = np.asarray(prior_val, dtype=np.float64)
    fallback_head = {
        "clf": None,
        "present": np.empty(0, dtype=np.int64),
        "clf_weight": 0.0,
        "temperature": 1.0,
    }
    if np.count_nonzero(valid_train) < 40:
        return fallback_head, p_val
    y_tr = train_codes[valid_train]
    present = np.sort(np.unique(y_tr))
    if present.size < 2:
        return fallback_head, p_val
    y_mapped = np.searchsorted(present, y_tr)
    min_child = min(40, max(5, int(y_mapped.size // 8)))
    if present.size == 2:
        clf = lgb.LGBMClassifier(
            objective="binary",
            n_estimators=250,
            learning_rate=0.03,
            num_leaves=15,
            max_depth=5,
            min_child_samples=min_child,
            subsample=0.8,
            subsample_freq=1,
            colsample_bytree=0.8,
            reg_lambda=5.0,
            random_state=int(seed),
            n_jobs=int(n_jobs),
            verbose=-1,
        )
    else:
        clf = lgb.LGBMClassifier(
            objective="multiclass",
            num_class=int(present.size),
            n_estimators=250,
            learning_rate=0.03,
            num_leaves=15,
            max_depth=5,
            min_child_samples=min_child,
            subsample=0.8,
            subsample_freq=1,
            colsample_bytree=0.8,
            reg_lambda=5.0,
            random_state=int(seed),
            n_jobs=int(n_jobs),
            verbose=-1,
        )
    val_codes = np.asarray(y_val_codes, dtype=np.int64)
    val_usable = np.isin(val_codes, present)
    fit_kwargs: dict[str, Any] = {}
    if np.count_nonzero(val_usable) >= 20:
        fit_kwargs["eval_set"] = [
            (X_val[val_usable], np.searchsorted(present, val_codes[val_usable]))
        ]
        fit_kwargs["callbacks"] = [
            lgb.early_stopping(stopping_rounds=30, verbose=False)
        ]
    clf.fit(X_train[valid_train], y_mapped, **fit_kwargs)
    raw_val = _scatter_clf_proba(clf, present, X_val)
    val_valid = (val_codes >= 0) & (val_codes < 6)
    best_w, best_t = 0.0, 1.4
    if np.count_nonzero(val_valid) >= 10:
        y_onehot = np.zeros((int(np.count_nonzero(val_valid)), 6), dtype=np.float64)
        y_onehot[np.arange(y_onehot.shape[0]), val_codes[val_valid]] = 1.0
        best_brier = float("inf")
        for w in (0.0, 0.15, 0.30, 0.50, 0.70, 0.85, 1.0):
            for temp in (0.7, 1.0, 1.4, 2.0, 3.0):
                scaled = _temperature_scale_probs(raw_val[val_valid], temp)
                blend = w * scaled + (1.0 - w) * p_val[val_valid]
                brier = float(np.mean(np.sum((blend - y_onehot) ** 2, axis=1)))
                if brier < best_brier:
                    best_brier = brier
                    best_w = float(w)
                    best_t = float(temp)
    cal_val = best_w * _temperature_scale_probs(raw_val, best_t) + (1.0 - best_w) * p_val
    return {
        "clf": clf,
        "present": present,
        "clf_weight": best_w,
        "temperature": best_t,
    }, cal_val


def _predict_transition_head(
    head: dict[str, Any], X_query: np.ndarray, prior_query: np.ndarray
) -> np.ndarray:
    clf = head.get("clf")
    w = float(head.get("clf_weight", 0.0))
    if clf is None or w <= 0.0:
        return np.asarray(prior_query, dtype=np.float64)
    raw = _scatter_clf_proba(clf, np.asarray(head["present"], dtype=np.int64), X_query)
    scaled = _temperature_scale_probs(raw, float(head.get("temperature", 1.0)))
    blend = w * scaled + (1.0 - w) * np.asarray(prior_query, dtype=np.float64)
    blend = np.clip(blend, 1e-6, 1.0)
    return blend / blend.sum(axis=1, keepdims=True)


def _design_for_horizon(
    dataset: LabBarDataset,
    quote_names: Sequence[str],
    crosses_overnight: np.ndarray,
    extra: np.ndarray | None = None,
) -> np.ndarray:
    blocks = [
        dataset.matrix(tuple(quote_names)),
        np.asarray(crosses_overnight, dtype=np.float32)[:, None],
    ]
    if extra is not None:
        blocks.append(np.asarray(extra, dtype=np.float32))
    return np.nan_to_num(
        np.column_stack(blocks).astype(np.float32), nan=0.0, posinf=0.0, neginf=0.0
    )


def train_shadow_bundle(
    dataset: LabBarDataset,
    tape: EventTape,
    *,
    horizons: Sequence[str] = SHADOW_PASS_HORIZONS,
    embargo_seconds: int = 86_400,
    val_fraction: float = 0.15,
    min_support: int = 30,
    min_weeks: int = 3,
    min_t_stat: float = 2.0,
    ttm_epochs: int = 6,
    ttm_max_windows: int = 4_000,
    n_jobs: int = 12,
    seed: int = 0,
    dual_memory_horizons: Sequence[str] = DUAL_MEMORY_HORIZONS,
    dual_memory_half_life_days: float = 14.0,
    dual_memory_fast_half_life_hours: float = 6.0,
    use_stationary_v2: bool = True,
    train_offer_seq: bool = True,
    offer_seq_len: int = 128,
    offer_seq_epochs: int = 14,
    progress: Callable[[str], None] | None = None,
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    """Train a frozen causal Phase 2A/V2 bundle on ``(dataset, tape)``."""

    from core.market_intelligence.bubble_ta_finetune_v2 import (
        compute_stationary_bubble_features,
        fit_lightgbm_l1,
    )

    horizon_names = tuple(horizons)
    specs = tuple(horizon_spec(h) for h in horizon_names)
    labels_by_horizon = label_trading_time_horizons(
        dataset.bar_end_epoch, dataset.bubble_bps, specs
    )
    driver = max(horizon_names, key=lambda h: labels_by_horizon[h].minutes)
    driver_labels = labels_by_horizon[driver]
    matched_driver = np.flatnonzero(driver_labels.matched())
    if matched_driver.size < 40:
        raise ValueError(
            f"need >=40 matched bars on driver horizon {driver}, got {matched_driver.size}"
        )
    val_n = min(
        max(int(round(matched_driver.size * val_fraction)), 30),
        max(matched_driver.size // 3, 1),
    )
    val_idx = matched_driver[-val_n:]
    val_start_epoch = int(dataset.bar_end_epoch[int(val_idx[0])])
    train_cutoff = val_start_epoch - int(embargo_seconds)
    driver_train_idx = matched_driver[driver_labels.maturity_epoch[matched_driver] <= train_cutoff]
    if driver_train_idx.size < 30:
        driver_train_idx = matched_driver[:-val_n]
    # Standardize TTM channels strictly on driver_train_idx before TTM training.
    aggregates = bar_event_aggregates(tape, dataset)
    streams_all = build_token_streams(tape, dataset, np.arange(dataset.n_bars, dtype=np.int64))
    weeks = iso_weeks(dataset.bar_end_epoch)
    bundle_id = datetime.now(timezone.utc).strftime("shadow-%Y%m%dT%H%M%SZ")

    horizon_artifacts: dict[str, dict[str, Any]] = {}
    driver_extra_channel: np.ndarray | None = None
    dual_h_set = set(dual_memory_horizons)
    stat_names: tuple[str, ...] = ()
    stat_mat: np.ndarray | None = None
    if use_stationary_v2:
        stat_names, stat_mat = compute_stationary_bubble_features(dataset)

    for horizon in horizon_names:
        labels = labels_by_horizon[horizon]
        target = np.asarray(labels.target_change_bps, dtype=np.float64)
        codes = transition_codes(
            np.asarray(labels.target_final_bps, dtype=np.float64) - target,
            target,
            float(labels.threshold_bps),
        )
        h_matched = np.flatnonzero(labels.matched() & np.isfinite(target))
        h_train_idx = h_matched[labels.maturity_epoch[h_matched] <= train_cutoff]
        if h_train_idx.size < 25:
            h_train_idx = h_matched[h_matched < int(val_idx[0])]
        h_val_idx = val_idx[labels.matched()[val_idx] & np.isfinite(target[val_idx])]
        if h_val_idx.size < 5:
            h_val_idx = h_matched[-min(val_n, h_matched.size) :]

        use_dual = horizon in dual_h_set
        control_params: dict[str, Any] | None = None
        if use_dual:
            control_params = fit_control_model_params(dataset, labels, h_train_idx)
            control = predict_control_from_params(
                dataset, labels.crosses_overnight, control_params
            )
        else:
            control = fit_control_baseline(dataset, labels, h_train_idx)
        excess = target - control
        candidates = mine_atomic_events(
            dataset, h_train_idx, horizon, aggregates=aggregates
        )
        candidates += mine_gapped_sequences(
            tape,
            dataset,
            h_train_idx,
            horizon,
            min_support=min_support,
            min_weeks=min_weeks,
            streams=streams_all.for_train(h_train_idx),
            weeks=weeks,
        )
        candidates += mine_stumpy_motifs(
            dataset, h_train_idx, horizon, m=12, max_motifs=12, backend="auto"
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
        composites = mine_composite_patterns(dataset, horizon, level1)
        score_candidates(composites, excess, h_train_idx, weeks)
        candidates += composites
        selected_ids = {
            p.pattern_id
            for p in candidates
            if p.selectable(
                min_support=min_support, min_weeks=min_weeks, min_t_stat=min_t_stat
            )
        }
        if use_dual and control_params is not None:
            candidates_for_export = [
                replace(
                    p,
                    shrunk_lift_bps=time_decayed_pattern_lift(
                        p.mask,
                        h_train_idx,
                        excess,
                        dataset.bar_end_epoch,
                        half_life_days=dual_memory_half_life_days,
                    )[0],
                )
                if p.pattern_id in selected_ids
                else p
                for p in candidates
            ]
            frozen_specs = serialize_pattern_specs(candidates_for_export, selected_ids)
            pattern_matrix, _ = evaluate_dual_memory_from_frozen_specs(
                dataset,
                tape,
                frozen_specs,
                control_params,
                horizon=horizon,
                half_life_hours=dual_memory_fast_half_life_hours,
                sparse_mode=True,
            )
        else:
            frozen_specs = serialize_pattern_specs(candidates, selected_ids)
            pattern_matrix, _ = evaluate_frozen_patterns(dataset, tape, frozen_specs)
        if horizon == driver and pattern_matrix.shape[1] >= 3:
            driver_extra_channel = pattern_matrix[:, 2].astype(np.float64)

        past_tr_table = _fit_past_state_table(labels, h_train_idx)
        past_full_table = _fit_past_state_table(labels, np.union1d(h_train_idx, h_val_idx))
        val_past_pred, val_past_prob = _apply_past_state_table(
            past_tr_table,
            labels.start_zone[h_val_idx],
            labels.crosses_overnight[h_val_idx],
        )

        if use_stationary_v2 and stat_mat is not None:
            ov_col = np.asarray(labels.crosses_overnight, dtype=np.float32)[:, None]
            quote_design = np.nan_to_num(
                np.hstack([stat_mat, ov_col]), nan=0.0, posinf=0.0, neginf=0.0
            ).astype(np.float32)
            reg_quote = fit_lightgbm_l1(
                quote_design[h_train_idx],
                target[h_train_idx],
                X_val=quote_design[h_val_idx] if h_val_idx.size >= 20 else None,
                y_val=target[h_val_idx] if h_val_idx.size >= 20 else None,
                num_leaves=9,
                max_depth=4,
                min_child_samples=60,
                colsample_bytree=0.75,
                reg_lambda=15.0,
                reg_alpha=1.0,
                learning_rate=0.025,
                n_estimators=400,
                seed=seed,
                n_jobs=n_jobs,
            )
        else:
            quote_design = _design_for_horizon(
                dataset, dataset.quote_feature_names, labels.crosses_overnight
            )
            reg_quote = fit_lightgbm(
                quote_design[h_train_idx],
                target[h_train_idx],
                seed=seed,
                n_jobs=n_jobs,
                X_val=quote_design[h_val_idx] if h_val_idx.size >= 20 else None,
                y_val=target[h_val_idx] if h_val_idx.size >= 20 else None,
            )
        val_quote_pred = np.asarray(reg_quote.predict(quote_design[h_val_idx]), dtype=np.float64)
        quote_head, val_quote_prob = _fit_transition_head_and_calibrator(
            quote_design[h_train_idx],
            codes[h_train_idx],
            quote_design[h_val_idx],
            codes[h_val_idx],
            val_past_prob,
            seed=seed,
            n_jobs=n_jobs,
        )

        intrabar = dataset.matrix(dataset.intrabar_feature_names)
        if use_stationary_v2 and stat_mat is not None:
            ov_col = np.asarray(labels.crosses_overnight, dtype=np.float32)[:, None]
            pat_design = np.nan_to_num(
                np.hstack([stat_mat, ov_col, intrabar, pattern_matrix]),
                nan=0.0,
                posinf=0.0,
                neginf=0.0,
            ).astype(np.float32)
            reg_pat = fit_lightgbm_l1(
                pat_design[h_train_idx],
                target[h_train_idx],
                X_val=pat_design[h_val_idx] if h_val_idx.size >= 20 else None,
                y_val=target[h_val_idx] if h_val_idx.size >= 20 else None,
                num_leaves=9,
                max_depth=4,
                min_child_samples=60,
                colsample_bytree=0.75,
                reg_lambda=15.0,
                reg_alpha=1.0,
                learning_rate=0.025,
                n_estimators=400,
                seed=seed,
                n_jobs=n_jobs,
            )
        else:
            extra_pat = np.hstack([intrabar, pattern_matrix])
            pat_design = _design_for_horizon(
                dataset,
                dataset.quote_feature_names,
                labels.crosses_overnight,
                extra=extra_pat,
            )
            reg_pat = fit_lightgbm(
                pat_design[h_train_idx],
                target[h_train_idx],
                seed=seed,
                n_jobs=n_jobs,
                X_val=pat_design[h_val_idx] if h_val_idx.size >= 20 else None,
                y_val=target[h_val_idx] if h_val_idx.size >= 20 else None,
            )
        val_pat_pred = np.asarray(reg_pat.predict(pat_design[h_val_idx]), dtype=np.float64)
        pat_head, val_pat_prob = _fit_transition_head_and_calibrator(
            pat_design[h_train_idx],
            codes[h_train_idx],
            pat_design[h_val_idx],
            codes[h_val_idx],
            val_past_prob,
            seed=seed,
            n_jobs=n_jobs,
        )

        horizon_artifacts[horizon] = {
            "spec": horizon_spec(horizon),
            "h_train_idx": h_train_idx,
            "h_val_idx": h_val_idx,
            "frozen_specs": frozen_specs,
            "selected_pattern_count": len(selected_ids),
            "past_state_train": past_tr_table,
            "past_state_full": past_full_table,
            "reg_quote": reg_quote,
            "head_quote": quote_head,
            "sigma_quote": _sigma_from_residuals(target[h_val_idx] - val_quote_pred),
            "val_res_quote": target[h_val_idx] - val_quote_pred,
            "reg_patterns": reg_pat,
            "head_patterns": pat_head,
            "sigma_patterns": _sigma_from_residuals(target[h_val_idx] - val_pat_pred),
            "val_res_patterns": target[h_val_idx] - val_pat_pred,
            "val_past_pred": val_past_pred,
            "val_past_prob": val_past_prob,
            "val_quote_pred": val_quote_pred,
            "val_quote_prob": val_quote_prob,
            "val_pat_pred": val_pat_pred,
            "val_pat_prob": val_pat_prob,
            "dual_memory_enabled": bool(use_dual and control_params is not None),
            "control_params": control_params,
            "dual_memory_fast_half_life_hours": float(dual_memory_fast_half_life_hours),
        }
        if progress is not None:
            progress(
                f"shadow-train {horizon}: patterns={len(selected_ids)} "
                f"train={h_train_idx.size} val={h_val_idx.size}"
            )

    extra_channels = (driver_extra_channel,) if driver_extra_channel is not None else ()
    bubble = dataset.bubble_bps.astype(np.float64)
    raw_channels = [bubble]
    raw_channels.extend(dataset.column(c).astype(np.float64) for c in dataset.ttm_covariates)
    raw_channels.extend(np.asarray(c, dtype=np.float64) for c in extra_channels)
    stacked_raw = np.vstack(raw_channels)
    train_mat = stacked_raw[:, driver_train_idx]
    ch_mean = train_mat.mean(axis=1, keepdims=True)
    ch_scale = train_mat.std(axis=1, keepdims=True)
    ch_scale = np.where(ch_scale < 1e-9, 1.0, ch_scale)
    standardized, bubble_mean, bubble_scale = ttm_standardized_channels(
        dataset, driver_train_idx, extra_channels
    )

    targets_delta_bps, observed, maturity = build_ttm_future_grid(dataset, 96)
    origin_std = standardized[0, :][:, None]
    targets_level_std = np.nan_to_num(
        origin_std + targets_delta_bps / bubble_scale, nan=0.0
    ).astype(np.float32)

    harness = GraniteTTMHarness(
        context_length=512,
        prediction_length=96,
        num_channels=int(standardized.shape[0]),
        max_epochs=int(ttm_epochs),
        batch_size=64,
        max_train_windows=int(ttm_max_windows),
        threads=int(n_jobs),
        seed=int(seed),
    )
    train_observed = observed[driver_train_idx] & (maturity[driver_train_idx] <= train_cutoff)
    if not np.any(train_observed):
        train_observed = observed[driver_train_idx]
    val_cutoff = int(dataset.bar_end_epoch[-1])
    val_observed = observed[val_idx] & (maturity[val_idx] <= val_cutoff)
    fit_info = harness.fit(
        ttm_context_rows(dataset, driver_train_idx, standardized, 512).transpose(0, 2, 1),
        targets_level_std[driver_train_idx],
        train_observed,
        val_context=ttm_context_rows(dataset, val_idx, standardized, 512).transpose(0, 2, 1),
        val_targets=targets_level_std[val_idx],
        val_observed=val_observed,
    )
    val_ttm_forecast = harness.predict(
        ttm_context_rows(dataset, val_idx, standardized, 512).transpose(0, 2, 1)
    )
    val_idx_pos = {int(r): pos for pos, r in enumerate(val_idx.tolist())}
    ttm_state_dict = {
        k: v.detach().cpu().clone() for k, v in harness.load().state_dict().items()
    }
    if progress is not None:
        progress(
            f"shadow-train ttm: epochs={fit_info['epochs']:.0f} "
            f"best_val_loss={fit_info['best_loss']:.4f} in {fit_info['train_seconds']:.1f}s"
        )

    offer_seq_bundle_saved: dict[str, Any] | None = None
    offer_seq_meta: dict[str, Any] = {"enabled": False}
    offer_seq_val_by_horizon: dict[str, np.ndarray] = {}
    if train_offer_seq:
        from core.market_intelligence.bubble_offer_seq_shadow import (
            extract_causal_offer_windows,
            predict_offer_seq_model,
            train_offer_seq_model,
        )

        offer_windows = extract_causal_offer_windows(
            tape,
            dataset.bar_end_epoch,
            dataset.bubble_bps,
            seq_len=int(offer_seq_len),
        )
        offer_targets: dict[str, np.ndarray] = {}
        offer_overnight: dict[str, np.ndarray] = {}
        train_flag = np.zeros(dataset.n_bars, dtype=bool)
        train_flag[driver_train_idx] = True
        for horizon in horizon_names:
            lbl_h = labels_by_horizon[horizon]
            vec = np.array(lbl_h.target_change_bps, dtype=np.float64, copy=True)
            unsafe = ~lbl_h.matched() | (
                train_flag & (np.asarray(lbl_h.maturity_epoch, dtype=np.int64) > train_cutoff)
            )
            vec[unsafe] = np.nan
            offer_targets[horizon] = vec
            offer_overnight[horizon] = np.asarray(lbl_h.crosses_overnight, dtype=bool)
        use_ctx_offer = bool(use_stationary_v2 and stat_mat is not None)
        offer_bundle = train_offer_seq_model(
            offer_windows,
            stat_mat if use_ctx_offer else None,
            offer_targets,
            offer_overnight,
            driver_train_idx,
            val_idx,
            horizons=horizon_names,
            use_context=use_ctx_offer,
            epochs=int(offer_seq_epochs),
            n_jobs=int(n_jobs),
            seed=int(seed),
        )
        offer_val_union = np.unique(
            np.concatenate([art["h_val_idx"] for art in horizon_artifacts.values()])
        )
        offer_val_preds = predict_offer_seq_model(
            offer_bundle,
            offer_windows,
            stat_mat if use_ctx_offer else None,
            offer_overnight,
            offer_val_union,
        )
        union_pos = {int(r): pos for pos, r in enumerate(offer_val_union.tolist())}
        for horizon in horizon_names:
            h_v_idx = horizon_artifacts[horizon]["h_val_idx"]
            pos_v = [union_pos[int(r)] for r in h_v_idx.tolist()]
            offer_seq_val_by_horizon[horizon] = np.asarray(
                offer_val_preds[horizon][pos_v], dtype=np.float64
            )
        offer_state_np = {
            k: v.detach().cpu().numpy()
            for k, v in (offer_bundle.get("state_dict") or {}).items()
        }
        offer_seq_bundle_saved = {
            k: v for k, v in offer_bundle.items() if k not in ("state_dict", "_model")
        }
        offer_seq_bundle_saved["state_dict"] = offer_state_np
        offer_seq_meta = {
            "enabled": True,
            "seq_len": int(offer_bundle.get("seq_len", offer_seq_len)),
            "use_context": bool(offer_bundle.get("use_context", False)),
            "epochs_run": int(offer_bundle.get("epochs_run", 0)),
            "best_epoch": int(offer_bundle.get("best_epoch", 0)),
            "best_val_mae_bps": offer_bundle.get("best_val_mae_bps"),
            "n_parameters": int(sum(int(v.size) for v in offer_state_np.values())),
        }
        if progress is not None:
            progress(
                f"shadow-train offer_seq_hybrid: epochs={offer_seq_meta['epochs_run']} "
                f"best_val_mae={offer_seq_meta['best_val_mae_bps']} params={offer_seq_meta['n_parameters']}"
            )

    final_horizons: dict[str, dict[str, Any]] = {}
    val_summary: dict[str, Any] = {}
    for horizon in horizon_names:
        art = horizon_artifacts[horizon]
        labels = labels_by_horizon[horizon]
        target = np.asarray(labels.target_change_bps, dtype=np.float64)
        codes = transition_codes(
            np.asarray(labels.target_final_bps, dtype=np.float64) - target,
            target,
            float(labels.threshold_bps),
        )
        h_val_idx = art["h_val_idx"]
        step = horizon_step_index(labels.minutes)
        pos_list = [val_idx_pos[int(r)] for r in h_val_idx.tolist()]
        val_ttm_level = (
            val_ttm_forecast[pos_list, step].astype(np.float64) * bubble_scale + bubble_mean
        )
        val_ttm_pred = val_ttm_level - dataset.bubble_bps[h_val_idx]
        val_ttm_res = target[h_val_idx] - val_ttm_pred
        val_over_mask = np.asarray(labels.crosses_overnight, dtype=bool)[h_val_idx]
        sigma_ttm = _sigma_from_residuals(val_ttm_res)
        val_ttm_prob = _empirical_probs_by_regime(
            dataset.bubble_bps[h_val_idx],
            val_ttm_pred,
            val_over_mask,
            val_ttm_res,
            val_over_mask,
            float(labels.threshold_bps),
        )

        val_reg_matrix = np.column_stack(
            [
                art["val_quote_pred"],
                art["val_pat_pred"],
                val_ttm_pred,
                art["val_past_pred"],
            ]
        )
        val_target = target[h_val_idx]
        intra_mask = (
            ~val_over_mask
            if np.count_nonzero(~val_over_mask) >= 20
            else np.ones(h_val_idx.size, dtype=bool)
        )
        min_sum = 0.0 if use_stationary_v2 else 0.25
        intra_sub = _solve_shrunk_mae_weights(
            val_reg_matrix[intra_mask, :2],
            val_target[intra_mask],
            min_weight_sum=min_sum,
        )
        intra_w = np.array(
            [float(intra_sub[0]), float(intra_sub[1]), 0.0, 0.0], dtype=np.float64
        )
        ttm_over_cap = (
            1.0 if int(labels.minutes) <= TTM_MAX_OVERNIGHT_MINUTES else 0.0
        )
        over_upper = [1.0, 1.0, ttm_over_cap, PAST_STATE_MAX_OVERNIGHT_WEIGHT]
        over_w = (
            _solve_shrunk_mae_weights(
                val_reg_matrix[val_over_mask],
                val_target[val_over_mask],
                min_weight_sum=min_sum,
                max_weights=over_upper,
            )
            if np.count_nonzero(val_over_mask) >= 15
            else intra_w.copy()
        )
        val_ens_pred = np.where(
            val_over_mask, val_reg_matrix @ over_w, val_reg_matrix @ intra_w
        )
        val_ens_res = val_target - val_ens_pred
        sigma_ens = _sigma_from_residuals(val_ens_res)

        prob_names = [
            "past_state",
            "lgbm_quote_spreads",
            "lgbm_spreads_plus_patterns",
            "granite_ttm_finetuned",
        ]
        prob_w = _solve_simplex_brier_weights(
            [art["val_past_prob"], art["val_quote_prob"], art["val_pat_prob"], val_ttm_prob],
            codes[h_val_idx],
        )
        val_offer_pred = offer_seq_val_by_horizon.get(horizon)
        if val_offer_pred is not None and val_offer_pred.size == h_val_idx.size:
            val_offer_res = (target[h_val_idx] - val_offer_pred).astype(np.float32)
            sigma_offer = float(_sigma_from_residuals(val_offer_res))
            offer_mae = float(np.mean(np.abs(val_offer_res)))
        else:
            val_offer_res = np.empty(0, dtype=np.float32)
            sigma_offer = float(sigma_ens)
            offer_mae = None

        ens_mae = float(np.mean(np.abs(val_target - val_ens_pred)))
        zero_mae = float(np.mean(np.abs(val_target)))
        val_summary[horizon] = {
            "val_n": int(h_val_idx.size),
            "val_mae_bps": round(ens_mae, 3),
            "val_zero_mae_bps": round(zero_mae, 3),
            "val_skill_pct": round(100.0 * (1.0 - ens_mae / zero_mae), 2)
            if zero_mae > 0
            else 0.0,
            "offer_seq_val_skill_pct": round(100.0 * (1.0 - offer_mae / zero_mae), 2)
            if (offer_mae is not None and zero_mae > 0)
            else None,
            "patterns_selected": int(art["selected_pattern_count"]),
            "overnight_ttm_weight": round(float(over_w[2]), 4),
            "overnight_past_weight": round(float(over_w[3]), 4),
        }

        final_horizons[horizon] = {
            "spec": art["spec"],
            "frozen_specs": art["frozen_specs"],
            "selected_pattern_count": int(art["selected_pattern_count"]),
            "past_state": art["past_state_full"],
            "reg_quote": art["reg_quote"],
            "head_quote": art["head_quote"],
            "sigma_quote": float(art["sigma_quote"]),
            "reg_patterns": art["reg_patterns"],
            "head_patterns": art["head_patterns"],
            "sigma_patterns": float(art["sigma_patterns"]),
            "ttm_step": int(step),
            "sigma_ttm": float(sigma_ttm),
            "val_res_ttm": val_ttm_res.astype(np.float32),
            "val_over_mask": val_over_mask.astype(bool),
            "sigma_ensemble": float(sigma_ens),
            "reg_weight_names": [
                "lgbm_quote_spreads",
                "lgbm_spreads_plus_patterns",
                "granite_ttm_finetuned",
                "past_state",
            ],
            "intraday_weights": intra_w.astype(np.float64),
            "overnight_weights": over_w.astype(np.float64),
            "prob_names": prob_names,
            "prob_weights": prob_w.astype(np.float64),
            "dual_memory_enabled": bool(art.get("dual_memory_enabled", False)),
            "control_params": art.get("control_params"),
            "dual_memory_fast_half_life_hours": float(
                art.get("dual_memory_fast_half_life_hours", 6.0)
            ),
            "sigma_offer_seq": float(sigma_offer),
            "val_res_offer_seq": val_offer_res,
        }

    bundle = {
        "bundle_id": bundle_id,
        "created_at_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "horizons": list(horizon_names),
        "use_stationary_v2": bool(use_stationary_v2),
        "stationary_feature_names": list(stat_names),
        "quote_feature_names": list(dataset.quote_feature_names),
        "intrabar_feature_names": list(dataset.intrabar_feature_names),
        "ttm": {
            "context_length": 512,
            "prediction_length": 96,
            "num_channels": int(standardized.shape[0]),
            "cov_names": list(dataset.ttm_covariates),
            "driver_horizon": driver,
            "has_extra_pattern_channel": driver_extra_channel is not None,
            "channel_mean": ch_mean.astype(np.float64),
            "channel_scale": ch_scale.astype(np.float64),
            "bubble_mean": float(bubble_mean),
            "bubble_scale": float(bubble_scale),
            "best_val_loss": float(fit_info["best_loss"]),
            "epochs": float(fit_info["epochs"]),
        },
        "train_cutoff_epoch": int(train_cutoff),
        "val_start_epoch": int(val_start_epoch),
        "last_train_bar_epoch": int(dataset.bar_end_epoch[-1]),
        "offer_seq_hybrid": offer_seq_bundle_saved,
        "horizon_models": final_horizons,
    }
    meta = {
        "bundle_id": bundle_id,
        "created_at_utc": bundle["created_at_utc"],
        "horizons": list(horizon_names),
        "dataset_bars": int(dataset.n_bars),
        "first_bar_epoch": int(dataset.bar_end_epoch[0]),
        "last_bar_epoch": int(dataset.bar_end_epoch[-1]),
        "train_cutoff_epoch": int(train_cutoff),
        "val_start_epoch": int(val_start_epoch),
        "ttm": {
            "best_val_loss": float(fit_info["best_loss"]),
            "epochs": float(fit_info["epochs"]),
            "train_seconds": round(float(fit_info["train_seconds"]), 2),
            "num_channels": int(standardized.shape[0]),
        },
        "offer_seq_hybrid": offer_seq_meta,
        "validation_summary": val_summary,
        "dual_memory_horizons": [h for h in horizon_names if h in dual_h_set],
        "dual_memory_half_life_days": float(dual_memory_half_life_days),
        "dual_memory_fast_half_life_hours": float(dual_memory_fast_half_life_hours),
        "use_stationary_v2": bool(use_stationary_v2),
        "stationary_feature_names": list(stat_names),
    }
    return bundle, ttm_state_dict, meta


def save_shadow_bundle(
    shadow_dir: str | Path,
    bundle: dict[str, Any],
    ttm_state_dict: dict[str, Any],
    meta: dict[str, Any],
) -> Path:
    import torch

    root = Path(shadow_dir)
    root.mkdir(parents=True, exist_ok=True)
    _atomic_write_bytes(
        root / "shadow_bundle.pkl",
        pickle.dumps(bundle, protocol=pickle.HIGHEST_PROTOCOL),
    )
    tmp_pt = root / f".shadow_ttm_weights.pt.tmp.{os.getpid()}.{uuid.uuid4().hex}"
    torch.save(ttm_state_dict, tmp_pt)
    os.replace(tmp_pt, root / "shadow_ttm_weights.pt")
    _atomic_write_text(
        root / "shadow_bundle_meta.json",
        json.dumps(meta, indent=2, ensure_ascii=False) + "\n",
    )
    return root


def load_shadow_bundle(
    shadow_dir: str | Path,
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    import torch

    root = Path(shadow_dir)
    with (root / "shadow_bundle.pkl").open("rb") as handle:
        bundle = pickle.load(handle)
    ttm_state_dict = torch.load(
        root / "shadow_ttm_weights.pt", map_location="cpu", weights_only=True
    )
    meta = json.loads((root / "shadow_bundle_meta.json").read_text(encoding="utf-8"))
    return bundle, ttm_state_dict, meta


def _load_frozen_ttm_model(ttm_cfg: dict[str, Any], state_dict: dict[str, Any]) -> Any:
    configure_hf_home()
    import torch
    from tsfm_public.models.tinytimemixer import TinyTimeMixerForPrediction

    model = TinyTimeMixerForPrediction.from_pretrained(
        GraniteTTMHarness.MODEL_ID,
        revision=GraniteTTMHarness.REVISION,
        context_length=int(ttm_cfg["context_length"]),
        prediction_length=int(ttm_cfg["prediction_length"]),
        decoder_mode="mix_channel",
        num_input_channels=int(ttm_cfg["num_channels"]),
        prediction_channel_indices=[0],
        exogenous_channel_indices=None,
        enable_forecast_channel_mixing=False,
        ignore_mismatched_sizes=True,
    )
    model.load_state_dict(state_dict, strict=True)
    model.eval()
    return model, torch


def predict_shadow_bars(
    bundle: dict[str, Any],
    ttm_state_dict: dict[str, Any],
    dataset: LabBarDataset,
    tape: EventTape,
    *,
    bar_indices: Sequence[int],
    emitted_epoch: int | None = None,
    force_pre_maturity: bool | None = None,
) -> list[dict[str, Any]]:
    """Run live/forward Shadow inference on ``bar_indices`` using the frozen bundle."""

    bars = np.asarray(bar_indices, dtype=np.int64)
    if bars.size == 0:
        return []
    now_epoch = int(time.time()) if emitted_epoch is None else int(emitted_epoch)
    emitted_at_utc = datetime.fromtimestamp(now_epoch, tz=timezone.utc).isoformat(
        timespec="seconds"
    )
    horizons: list[str] = list(bundle["horizons"])
    h_models = bundle["horizon_models"]
    quote_names: Sequence[str] = bundle["quote_feature_names"]
    intrabar_names: Sequence[str] = bundle["intrabar_feature_names"]
    ttm_cfg = bundle["ttm"]

    pat_matrices: dict[str, np.ndarray] = {}
    triggered_last_map: dict[str, list[str]] = {}
    for horizon in horizons:
        h_art = h_models[horizon]
        if h_art.get("dual_memory_enabled") and h_art.get("control_params") is not None:
            mat, trig = evaluate_dual_memory_from_frozen_specs(
                dataset,
                tape,
                h_art["frozen_specs"],
                h_art["control_params"],
                horizon=horizon,
                half_life_hours=float(h_art.get("dual_memory_fast_half_life_hours", 6.0)),
                sparse_mode=True,
            )
        else:
            mat, trig = evaluate_frozen_patterns(dataset, tape, h_art["frozen_specs"])
        pat_matrices[horizon] = mat
        triggered_last_map[horizon] = trig[:10]

    # Build TTM channels with frozen train-fold standardization.
    raw_channels = [dataset.bubble_bps.astype(np.float64)]
    raw_channels.extend(dataset.column(c).astype(np.float64) for c in ttm_cfg["cov_names"])
    driver_h = str(ttm_cfg["driver_horizon"])
    if ttm_cfg.get("has_extra_pattern_channel") and driver_h in pat_matrices:
        raw_channels.append(pat_matrices[driver_h][:, 2].astype(np.float64))
    stacked = np.vstack(raw_channels)
    ch_mean = np.asarray(ttm_cfg["channel_mean"], dtype=np.float64)
    ch_scale = np.asarray(ttm_cfg["channel_scale"], dtype=np.float64)
    standardized = ((stacked - ch_mean) / ch_scale).astype(np.float32)

    ttm_model, torch = _load_frozen_ttm_model(ttm_cfg, ttm_state_dict)
    ttm_ctx = ttm_context_rows(
        dataset, bars, standardized, int(ttm_cfg["context_length"])
    ).transpose(0, 2, 1)
    freq = torch.full((bars.size,), GraniteTTMHarness.FREQ_TOKEN, dtype=torch.long)
    ttm_chunks: list[np.ndarray] = []
    with torch.no_grad():
        for start in range(0, bars.size, 64):
            stop = min(start + 64, bars.size)
            x_b = torch.from_numpy(np.ascontiguousarray(ttm_ctx[start:stop]))
            out = ttm_model(
                past_values=x_b,
                past_observed_mask=torch.ones_like(x_b, dtype=torch.bool),
                freq_token=freq[start:stop],
            )
            ttm_chunks.append(out.prediction_outputs[..., 0].cpu().numpy())
    ttm_forecast = np.vstack(ttm_chunks)

    intrabar = dataset.matrix(tuple(intrabar_names))
    start_bubbles = dataset.bubble_bps[bars].astype(np.float64)
    start_zones = zone_names(start_bubbles)
    bar_epochs = dataset.bar_end_epoch[bars].astype(np.int64)
    parities = dataset.parity_price_toman[bars].astype(np.float64)
    abshodehs = dataset.channel_price_toman[bars].astype(np.float64)
    bubble_scale = float(ttm_cfg["bubble_scale"])
    bubble_mean = float(ttm_cfg["bubble_mean"])
    use_stat_v2 = bool(bundle.get("use_stationary_v2", False))
    stat_mat: np.ndarray | None = None
    if use_stat_v2:
        from core.market_intelligence.bubble_ta_finetune_v2 import (
            compute_stationary_bubble_features,
        )

        _, stat_mat = compute_stationary_bubble_features(dataset)

    offer_preds_map: dict[str, np.ndarray] | None = None
    offer_cfg = bundle.get("offer_seq_hybrid")
    if isinstance(offer_cfg, dict) and offer_cfg.get("state_dict"):
        from core.market_intelligence.bubble_offer_seq_shadow import (
            extract_causal_offer_windows,
            predict_offer_seq_model,
        )

        offer_windows_q = extract_causal_offer_windows(
            tape,
            bar_epochs,
            start_bubbles,
            seq_len=int(offer_cfg.get("seq_len", 128)),
        )
        offer_ctx_q = (
            stat_mat[bars]
            if (offer_cfg.get("use_context") and stat_mat is not None)
            else None
        )
        offer_ov_q = {
            h: np.asarray(
                [
                    advance_trading_time(int(ep), int(h_models[h]["spec"][1]))[1]
                    for ep in bar_epochs.tolist()
                ],
                dtype=bool,
            )
            for h in horizons
        }
        offer_preds_map = predict_offer_seq_model(
            offer_cfg,
            offer_windows_q,
            offer_ctx_q,
            offer_ov_q,
            np.arange(bars.size, dtype=np.int64),
        )

    records: list[dict[str, Any]] = []
    for horizon in horizons:
        art = h_models[horizon]
        _, minutes, _tier, threshold_bps = art["spec"]
        target_epochs = np.asarray(
            [advance_trading_time(int(ep), int(minutes))[0] for ep in bar_epochs.tolist()],
            dtype=np.int64,
        )
        crosses_ov = np.asarray(
            [advance_trading_time(int(ep), int(minutes))[1] for ep in bar_epochs.tolist()],
            dtype=bool,
        )
        # Evaluate quote + pattern design on queried bars cleanly.
        if use_stat_v2 and stat_mat is not None:
            stat_q = stat_mat[bars]
            ov_f = crosses_ov[:, None].astype(np.float32)
            quote_q = np.nan_to_num(
                np.hstack([stat_q, ov_f]), nan=0.0, posinf=0.0, neginf=0.0
            ).astype(np.float32)
            pat_q = np.nan_to_num(
                np.hstack([stat_q, ov_f, intrabar[bars], pat_matrices[horizon][bars]]),
                nan=0.0,
                posinf=0.0,
                neginf=0.0,
            ).astype(np.float32)
        else:
            quote_all = _design_for_horizon(
                dataset, quote_names, np.zeros(dataset.n_bars, dtype=bool)
            )
            quote_q = np.array(quote_all[bars], dtype=np.float32, copy=True)
            quote_q[:, -1] = crosses_ov.astype(np.float32)

            extra_pat_all = np.hstack([intrabar, pat_matrices[horizon]])
            pat_all = _design_for_horizon(
                dataset, quote_names, np.zeros(dataset.n_bars, dtype=bool), extra=extra_pat_all
            )
            pat_q = np.array(pat_all[bars], dtype=np.float32, copy=True)
            pat_q[:, len(quote_names)] = crosses_ov.astype(np.float32)

        past_pred, past_prob = _apply_past_state_table(
            art["past_state"], start_zones, crosses_ov
        )
        quote_pred = np.asarray(art["reg_quote"].predict(quote_q), dtype=np.float64)
        quote_prob = _predict_transition_head(art["head_quote"], quote_q, past_prob)

        pat_pred = np.asarray(art["reg_patterns"].predict(pat_q), dtype=np.float64)
        pat_prob = _predict_transition_head(art["head_patterns"], pat_q, past_prob)

        ttm_level = ttm_forecast[:, int(art["ttm_step"])].astype(np.float64) * bubble_scale + bubble_mean
        ttm_pred = ttm_level - start_bubbles
        ttm_prob = _empirical_probs_by_regime(
            start_bubbles,
            ttm_pred,
            crosses_ov,
            np.asarray(art["val_res_ttm"], dtype=np.float64),
            np.asarray(art["val_over_mask"], dtype=bool),
            float(threshold_bps),
        )

        intra_w = np.asarray(art["intraday_weights"], dtype=np.float64)
        over_w = np.asarray(art["overnight_weights"], dtype=np.float64)
        if intra_w.size == 4:
            reg_mat = np.column_stack([quote_pred, pat_pred, ttm_pred, past_pred])
        else:
            reg_mat = np.column_stack([quote_pred, pat_pred, ttm_pred])
        ens_pred = np.where(crosses_ov, reg_mat @ over_w, reg_mat @ intra_w)

        prob_w = np.asarray(art["prob_weights"], dtype=np.float64)
        prob_stack = np.stack([past_prob, quote_prob, pat_prob, ttm_prob], axis=0)
        ens_prob = np.tensordot(prob_w, prob_stack, axes=(0, 0))
        ens_prob = np.clip(ens_prob, 1e-6, 1.0)
        ens_prob /= ens_prob.sum(axis=1, keepdims=True)

        payload_list = [
            ("past_state", past_pred, past_prob, art["sigma_quote"]),
            ("lgbm_quote_spreads", quote_pred, quote_prob, art["sigma_quote"]),
            ("lgbm_spreads_plus_patterns", pat_pred, pat_prob, art["sigma_patterns"]),
            ("granite_ttm_finetuned", ttm_pred, ttm_prob, art["sigma_ttm"]),
        ]
        if offer_preds_map is not None and horizon in offer_preds_map:
            offer_pred = np.asarray(offer_preds_map[horizon], dtype=np.float64)
            val_res_offer = np.asarray(
                art.get("val_res_offer_seq", np.empty(0)), dtype=np.float64
            )
            if val_res_offer.size:
                offer_prob = _empirical_probs_by_regime(
                    start_bubbles,
                    offer_pred,
                    crosses_ov,
                    val_res_offer,
                    np.asarray(art["val_over_mask"], dtype=bool),
                    float(threshold_bps),
                )
            else:
                offer_prob = pat_prob
            payload_list.append(
                (
                    "offer_seq_hybrid",
                    offer_pred,
                    offer_prob,
                    float(art.get("sigma_offer_seq", art["sigma_patterns"])),
                )
            )
        payload_list.append(
            ("regime_ensemble_v2", ens_pred, ens_prob, art["sigma_ensemble"])
        )
        model_payloads = tuple(payload_list)
        for pos, bar_idx in enumerate(bars.tolist()):
            is_last_bar = bar_idx == dataset.n_bars - 1
            trig_list = triggered_last_map[horizon] if is_last_bar else []
            trig_json = json.dumps(trig_list, ensure_ascii=False)
            pre_mat = (
                int(force_pre_maturity)
                if force_pre_maturity is not None
                else int(now_epoch < int(target_epochs[pos]))
            )
            for model_name, preds_arr, probs_arr, sig in model_payloads:
                p_vec = probs_arr[pos]
                records.append(
                    {
                        "bundle_id": bundle["bundle_id"],
                        "bar_end_epoch": int(bar_epochs[pos]),
                        "horizon": horizon,
                        "minutes": int(minutes),
                        "threshold_bps": float(threshold_bps),
                        "model": model_name,
                        "emitted_at_utc": emitted_at_utc,
                        "emitted_epoch": int(now_epoch),
                        "is_pre_maturity": pre_mat,
                        "target_epoch": int(target_epochs[pos]),
                        "crosses_overnight": int(bool(crosses_ov[pos])),
                        "start_bubble_bps": float(start_bubbles[pos]),
                        "start_zone": str(start_zones[pos]),
                        "parity_price_toman": float(parities[pos]),
                        "abshodeh_price_toman": float(abshodehs[pos]),
                        "pred_change_bps": float(preds_arr[pos]),
                        "pred_final_bps": float(start_bubbles[pos] + preds_arr[pos]),
                        "sigma_bps": float(sig),
                        "prob_stable": float(p_vec[0]),
                        "prob_more_negative": float(p_vec[1]),
                        "prob_more_positive": float(p_vec[2]),
                        "prob_toward_parity": float(p_vec[3]),
                        "prob_enter_positive": float(p_vec[4]),
                        "prob_enter_negative": float(p_vec[5]),
                        "predicted_state": TRANSITION_STATES[int(np.argmax(p_vec))],
                        "top_active_patterns_json": trig_json,
                    }
                )
    return records


def _run_psql_lines(sql: str, container: str = POSTGRES_CONTAINER) -> list[str]:
    proc = subprocess.run(
        [
            "docker",
            "exec",
            "-i",
            container,
            "psql",
            "-U",
            "market_data",
            "-d",
            "market_archive",
            "-AtF",
            "\t",
            "-c",
            sql,
        ],
        capture_output=True,
        text=True,
        check=True,
        timeout=90,
    )
    return [line for line in proc.stdout.splitlines() if line and line != "SET"]


def sync_live_postgres_tail(
    cache_dir: str | Path,
    *,
    lookback_days: int = 10,
    container: str = POSTGRES_CONTAINER,
) -> tuple[Path, Path, dict[str, int]]:
    """Read-only incremental sync of the recent Postgres tail to Parquet."""

    out = Path(cache_dir)
    out.mkdir(parents=True, exist_ok=True)
    offers_path = out / "offers.parquet"
    quotes_path = out / "quotes.parquet"
    offers_keys_path = out / "offers_fact_ids.parquet"
    quotes_keys_path = out / "quotes_fact_ids.parquet"
    now_epoch = time.time()
    floor_epoch = now_epoch - float(lookback_days) * 86_400.0

    # --- Offers ---
    offer_since = floor_epoch
    existing_offers_tbl: pa.Table | None = None
    if offers_path.exists() and offers_keys_path.exists():
        existing_offers_tbl = pq.read_table(offers_keys_path)
        if existing_offers_tbl.num_rows > 0:
            max_occ = float(np.max(existing_offers_tbl["occurred_epoch"].to_numpy()))
            offer_since = max(floor_epoch, max_occ - 600.0)
    offer_sql = f"""
    SET default_transaction_read_only = on;
    SELECT f.fact_id::text,
           extract(epoch FROM f.occurred_at_utc)::double precision,
           extract(epoch FROM f.available_at_utc)::double precision,
           extract(epoch FROM f.persisted_at_utc)::double precision,
           coalesce(f.source_sequence, 0)::bigint,
           o.trade_form,
           o.settlement,
           o.side,
           o.offered_price::double precision,
           coalesce(o.offered_quantity, 0)::double precision,
           CASE WHEN f.quality_state = 'ELIGIBLE' AND NOT ('CONDITIONAL_MARKET_FACT' = ANY(f.quality_reason_codes)) THEN 't' ELSE 'f' END,
           CASE WHEN 'CONDITIONAL_MARKET_FACT' = ANY(f.quality_reason_codes) THEN 't' ELSE 'f' END,
           f.quality_state
    FROM market_data.private_gold_offers o
    JOIN market_data.market_facts f USING (fact_id)
    WHERE f.quality_state IN ('ELIGIBLE', 'REJECTED')
      AND f.occurred_at_utc >= to_timestamp({offer_since:.3f})
    ORDER BY f.occurred_at_utc, f.available_at_utc, f.source_sequence, f.fact_id;
    """
    offer_key_schema = pa.schema([
        ("fact_id", pa.string()),
        ("occurred_epoch", pa.float64()),
        ("available_epoch", pa.float64()),
        ("persisted_epoch", pa.float64()),
        ("source_sequence", pa.int64()),
        ("trade_form", pa.string()),
        ("settlement", pa.string()),
        ("side", pa.string()),
        ("raw_price_toman", pa.float64()),
        ("quantity", pa.float64()),
        ("is_ml_spot_eligible", pa.bool_()),
        ("is_conditional", pa.bool_()),
        ("quality_state", pa.string()),
    ])
    obuf: dict[str, list[Any]] = {f.name: [] for f in offer_key_schema}
    for line in _run_psql_lines(offer_sql, container=container):
        row = line.split("\t")
        if len(row) != 13:
            continue
        fid, occ_s, avail_s, pers_s, seq_s, form, term, side, price_s, qty_s, elig_s, cond_s, qstate = row
        try:
            occ, avail, pers = float(occ_s), float(avail_s), float(pers_s)
            seq = int(seq_s)
            price, qty = float(price_s), float(qty_s)
        except ValueError:
            continue
        if (
            not all(map(math.isfinite, (occ, avail, pers, price, qty)))
            or occ > avail
            or price <= 0
            or qty < 0
            or form not in OFFER_FORMS
            or term not in OFFER_TERMS
            or side not in OFFER_SIDES
        ):
            continue
        obuf["fact_id"].append(fid)
        obuf["occurred_epoch"].append(occ)
        obuf["available_epoch"].append(avail)
        obuf["persisted_epoch"].append(pers)
        obuf["source_sequence"].append(seq)
        obuf["trade_form"].append(form)
        obuf["settlement"].append(term)
        obuf["side"].append(side)
        obuf["raw_price_toman"].append(price)
        obuf["quantity"].append(qty)
        obuf["is_ml_spot_eligible"].append(
            elig_s == "t" and 30000000.0 <= price <= 250000000.0
        )
        obuf["is_conditional"].append(cond_s == "t")
        obuf["quality_state"].append(qstate)

    import polars as pl

    new_offers_pl = pl.from_arrow(pa.table(obuf, schema=offer_key_schema))
    if existing_offers_tbl is not None and existing_offers_tbl.num_rows > 0:
        merged_offers_pl = (
            pl.concat([pl.from_arrow(existing_offers_tbl), new_offers_pl], how="vertical")
            .filter(pl.col("occurred_epoch") >= floor_epoch)
            .unique(subset=["fact_id"], keep="last")
            .sort(["occurred_epoch", "available_epoch", "source_sequence", "fact_id"])
        )
    else:
        merged_offers_pl = (
            new_offers_pl.filter(pl.col("occurred_epoch") >= floor_epoch)
            .unique(subset=["fact_id"], keep="last")
            .sort(["occurred_epoch", "available_epoch", "source_sequence", "fact_id"])
        )
    tmp_ok = out / f".offers_keys.{os.getpid()}.parquet"
    tmp_o = out / f".offers.{os.getpid()}.parquet"
    merged_offers_pl.write_parquet(tmp_ok, compression="zstd")
    merged_offers_pl.drop("fact_id").write_parquet(tmp_o, compression="zstd")
    os.replace(tmp_ok, offers_keys_path)
    os.replace(tmp_o, offers_path)

    # --- Quotes ---
    quote_since = floor_epoch
    existing_quotes_tbl: pa.Table | None = None
    if quotes_path.exists() and quotes_keys_path.exists():
        existing_quotes_tbl = pq.read_table(quotes_keys_path)
        if existing_quotes_tbl.num_rows > 0:
            max_q_occ = float(np.max(existing_quotes_tbl["occurred_epoch"].to_numpy()))
            quote_since = max(floor_epoch, max_q_occ - 600.0)
    quote_sql = f"""
    SET default_transaction_read_only = on;
    SELECT f.fact_id::text,
           extract(epoch FROM f.occurred_at_utc)::double precision,
           extract(epoch FROM f.available_at_utc)::double precision,
           extract(epoch FROM f.persisted_at_utc)::double precision,
           f.payload->>'instrument',
           coalesce(f.payload->>'settlement', 'UNKNOWN'),
           coalesce(f.payload->>'price_unit', ''),
           coalesce(f.payload->>'price_value', '')
    FROM market_data.market_facts f
    WHERE f.quality_state = 'ELIGIBLE'
      AND f.occurred_at_utc >= to_timestamp({quote_since:.3f})
      AND (
        f.fact_kind = 'EXTERNAL_QUOTE'
        OR (
          f.fact_kind = 'OBSERVATION'
          AND f.payload->>'event_type' IN ('REFERENCE', 'QUOTE', 'OFFER')
          AND f.payload->>'instrument' IN ('USD_HERAT', 'MELTED_GOLD_AGGREGATE', 'MELTED_GOLD_UNION')
        )
      )
    ORDER BY f.occurred_at_utc, f.available_at_utc, f.fact_id;
    """
    quote_key_schema = pa.schema([
        ("fact_id", pa.string()),
        ("occurred_epoch", pa.float64()),
        ("available_epoch", pa.float64()),
        ("persisted_epoch", pa.float64()),
        ("series", pa.string()),
        ("price", pa.float64()),
    ])
    qbuf: dict[str, list[Any]] = {f.name: [] for f in quote_key_schema}
    for line in _run_psql_lines(quote_sql, container=container):
        row = line.split("\t")
        if len(row) != 8:
            continue
        fid, occ_s, avail_s, pers_s, inst, term, unit, val_s = row
        try:
            occ, avail, pers, price = float(occ_s), float(avail_s), float(pers_s), float(val_s)
        except ValueError:
            continue
        if not all(map(math.isfinite, (occ, avail, pers, price))) or occ > avail:
            continue
        if inst == "USD_HERAT":
            series = {
                "TODAY": "HERAT_TODAY",
                "TOMORROW": "HERAT_TOMORROW",
            }.get(term.upper(), "HERAT_UNSPECIFIED")
            expected, low, high = "TOMAN_PER_USD", 40000.0, 1000000.0
        elif inst in QUOTE_SOURCES:
            series, expected, low, high = QUOTE_SOURCES[inst]
        else:
            continue
        if unit != expected or not (low <= price <= high):
            continue
        qbuf["fact_id"].append(fid)
        qbuf["occurred_epoch"].append(occ)
        qbuf["available_epoch"].append(avail)
        qbuf["persisted_epoch"].append(pers)
        qbuf["series"].append(series)
        qbuf["price"].append(price)

    new_quotes_pl = pl.from_arrow(pa.table(qbuf, schema=quote_key_schema))
    if existing_quotes_tbl is not None and existing_quotes_tbl.num_rows > 0:
        merged_quotes_pl = (
            pl.concat([pl.from_arrow(existing_quotes_tbl), new_quotes_pl], how="vertical")
            .filter(pl.col("occurred_epoch") >= floor_epoch)
            .unique(subset=["fact_id"], keep="last")
            .sort(["occurred_epoch", "available_epoch", "fact_id"])
        )
    else:
        merged_quotes_pl = (
            new_quotes_pl.filter(pl.col("occurred_epoch") >= floor_epoch)
            .unique(subset=["fact_id"], keep="last")
            .sort(["occurred_epoch", "available_epoch", "fact_id"])
        )
    tmp_qk = out / f".quotes_keys.{os.getpid()}.parquet"
    tmp_q = out / f".quotes.{os.getpid()}.parquet"
    merged_quotes_pl.write_parquet(tmp_qk, compression="zstd")
    merged_quotes_pl.drop("fact_id").write_parquet(tmp_q, compression="zstd")
    os.replace(tmp_qk, quotes_keys_path)
    os.replace(tmp_q, quotes_path)

    return offers_path, quotes_path, {
        "offers_new": int(new_offers_pl.height),
        "offers_total": int(merged_offers_pl.height),
        "quotes_new": int(new_quotes_pl.height),
        "quotes_total": int(merged_quotes_pl.height),
    }


def merge_archive_and_tail(
    data_dir: str | Path,
    tail_dir: str | Path,
    out_dir: str | Path,
) -> tuple[Path, Path, dict[str, int]]:
    """Merge frozen research Parquets with recent tail-cache Parquets without duplicates."""

    import polars as pl

    arch = Path(data_dir)
    tail = Path(tail_dir)
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)

    offers_arch = pl.read_parquet(arch / "offers.parquet")
    quotes_arch = pl.read_parquet(arch / "quotes.parquet")
    arch_offers_rows = int(offers_arch.height)
    arch_quotes_rows = int(quotes_arch.height)

    offers_tail_path = tail / "offers.parquet"
    if offers_tail_path.exists():
        offers_tail = pl.read_parquet(offers_tail_path).select(
            [pl.col(c).cast(offers_arch.schema[c]) for c in offers_arch.columns if c in pl.read_parquet_schema(offers_tail_path)]
        )
        merged_offers = pl.concat([offers_arch, offers_tail], how="diagonal_relaxed")
    else:
        merged_offers = offers_arch
    offer_dedup = [
        c
        for c in (
            "occurred_epoch",
            "available_epoch",
            "source_sequence",
            "trade_form",
            "settlement",
            "side",
            "raw_price_toman",
            "quantity",
        )
        if c in merged_offers.columns
    ]
    if offer_dedup:
        merged_offers = merged_offers.unique(subset=offer_dedup, keep="last")
    offer_sort = [
        c for c in ("occurred_epoch", "available_epoch", "source_sequence") if c in merged_offers.columns
    ]
    if offer_sort:
        merged_offers = merged_offers.sort(offer_sort)

    quotes_tail_path = tail / "quotes.parquet"
    if quotes_tail_path.exists():
        quotes_tail = pl.read_parquet(quotes_tail_path).select(
            [pl.col(c).cast(quotes_arch.schema[c]) for c in quotes_arch.columns if c in pl.read_parquet_schema(quotes_tail_path)]
        )
        merged_quotes = pl.concat([quotes_arch, quotes_tail], how="diagonal_relaxed")
    else:
        merged_quotes = quotes_arch
    quote_dedup = [
        c for c in ("occurred_epoch", "available_epoch", "series", "price") if c in merged_quotes.columns
    ]
    if quote_dedup:
        merged_quotes = merged_quotes.unique(subset=quote_dedup, keep="last")
    quote_sort = [
        c for c in ("occurred_epoch", "available_epoch", "series") if c in merged_quotes.columns
    ]
    if quote_sort:
        merged_quotes = merged_quotes.sort(quote_sort)

    out_offers = out / "offers.parquet"
    out_quotes = out / "quotes.parquet"
    merged_offers.write_parquet(out_offers, compression="zstd")
    merged_quotes.write_parquet(out_quotes, compression="zstd")
    return out_offers, out_quotes, {
        "archive_offers": arch_offers_rows,
        "archive_quotes": arch_quotes_rows,
        "merged_offers": int(merged_offers.height),
        "merged_quotes": int(merged_quotes.height),
    }


_SHADOW_SCHEMA = """
CREATE TABLE IF NOT EXISTS shadow_predictions (
    bar_end_epoch INTEGER NOT NULL,
    horizon TEXT NOT NULL,
    model TEXT NOT NULL,
    bundle_id TEXT NOT NULL,
    minutes INTEGER NOT NULL,
    threshold_bps REAL NOT NULL,
    emitted_at_utc TEXT NOT NULL,
    emitted_epoch INTEGER NOT NULL,
    is_pre_maturity INTEGER NOT NULL,
    target_epoch INTEGER NOT NULL,
    crosses_overnight INTEGER NOT NULL,
    start_bubble_bps REAL NOT NULL,
    start_zone TEXT NOT NULL,
    parity_price_toman REAL NOT NULL,
    abshodeh_price_toman REAL NOT NULL,
    pred_change_bps REAL NOT NULL,
    pred_final_bps REAL NOT NULL,
    sigma_bps REAL NOT NULL,
    prob_stable REAL NOT NULL,
    prob_more_negative REAL NOT NULL,
    prob_more_positive REAL NOT NULL,
    prob_toward_parity REAL NOT NULL,
    prob_enter_positive REAL NOT NULL,
    prob_enter_negative REAL NOT NULL,
    predicted_state TEXT NOT NULL,
    top_active_patterns_json TEXT NOT NULL,
    matured_at_utc TEXT,
    matched_bar_epoch INTEGER,
    actual_final_bps REAL,
    actual_change_bps REAL,
    actual_state TEXT,
    abs_error_bps REAL,
    zero_abs_error_bps REAL,
    dir_hit INTEGER,
    brier_score REAL,
    PRIMARY KEY (bar_end_epoch, horizon, model)
);
CREATE INDEX IF NOT EXISTS idx_shadow_pending ON shadow_predictions (matured_at_utc, target_epoch);
CREATE INDEX IF NOT EXISTS idx_shadow_horizon_model ON shadow_predictions (horizon, model, is_pre_maturity);

CREATE TABLE IF NOT EXISTS shadow_runs (
    run_id INTEGER PRIMARY KEY AUTOINCREMENT,
    started_at_utc TEXT NOT NULL,
    finished_at_utc TEXT NOT NULL,
    status TEXT NOT NULL,
    bundle_id TEXT NOT NULL,
    latest_bar_epoch INTEGER,
    offers_total INTEGER,
    quotes_total INTEGER,
    inserted_rows INTEGER NOT NULL,
    settled_rows INTEGER NOT NULL,
    message TEXT
);
"""


class ShadowLedger:
    """WAL SQLite ledger storing live Shadow predictions and settled outcomes."""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.conn: sqlite3.Connection | None = None

    def __enter__(self) -> "ShadowLedger":
        self.connect()
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    def connect(self) -> sqlite3.Connection:
        if self.conn is None:
            self.conn = sqlite3.connect(str(self.path), timeout=30.0)
            self.conn.execute("PRAGMA journal_mode=WAL")
            self.conn.execute("PRAGMA synchronous=NORMAL")
            self.conn.executescript(_SHADOW_SCHEMA)
        return self.conn

    def close(self) -> None:
        if self.conn is not None:
            self.conn.commit()
            self.conn.close()
            self.conn = None

    def record_predictions(self, rows: Sequence[dict[str, Any]]) -> int:
        if not rows:
            return 0
        conn = self.connect()
        before = conn.total_changes
        conn.executemany(
            """
            INSERT OR IGNORE INTO shadow_predictions (
                bar_end_epoch, horizon, model, bundle_id, minutes, threshold_bps,
                emitted_at_utc, emitted_epoch, is_pre_maturity, target_epoch,
                crosses_overnight, start_bubble_bps, start_zone,
                parity_price_toman, abshodeh_price_toman,
                pred_change_bps, pred_final_bps, sigma_bps,
                prob_stable, prob_more_negative, prob_more_positive,
                prob_toward_parity, prob_enter_positive, prob_enter_negative,
                predicted_state, top_active_patterns_json
            ) VALUES (
                :bar_end_epoch, :horizon, :model, :bundle_id, :minutes, :threshold_bps,
                :emitted_at_utc, :emitted_epoch, :is_pre_maturity, :target_epoch,
                :crosses_overnight, :start_bubble_bps, :start_zone,
                :parity_price_toman, :abshodeh_price_toman,
                :pred_change_bps, :pred_final_bps, :sigma_bps,
                :prob_stable, :prob_more_negative, :prob_more_positive,
                :prob_toward_parity, :prob_enter_positive, :prob_enter_negative,
                :predicted_state, :top_active_patterns_json
            )
            """,
            rows,
        )
        conn.commit()
        return int(conn.total_changes - before)

    def settle_matured_predictions(
        self,
        dataset: LabBarDataset,
        *,
        now_utc: str | None = None,
        max_bar_epoch: int | None = None,
    ) -> int:
        conn = self.connect()
        pending = conn.execute(
            """
            SELECT bar_end_epoch, horizon, model, minutes, threshold_bps,
                   target_epoch, start_bubble_bps, pred_change_bps,
                   prob_stable, prob_more_negative, prob_more_positive,
                   prob_toward_parity, prob_enter_positive, prob_enter_negative
            FROM shadow_predictions
            WHERE matured_at_utc IS NULL
            ORDER BY target_epoch ASC
            """
        ).fetchall()
        if not pending or dataset.n_bars == 0:
            return 0
        bar_epochs = np.asarray(dataset.bar_end_epoch, dtype=np.int64)
        bubbles = np.asarray(dataset.bubble_bps, dtype=np.float64)
        if max_bar_epoch is not None:
            mask = bar_epochs <= int(max_bar_epoch)
            if not np.any(mask):
                return 0
            bar_epochs = bar_epochs[mask]
            bubbles = bubbles[mask]
        latest_bar_epoch = int(bar_epochs[-1])
        settled_ts = now_utc or datetime.now(timezone.utc).isoformat(timespec="seconds")
        updates: list[tuple[Any, ...]] = []
        for row in pending:
            (
                bar_ep,
                horizon,
                model_name,
                minutes,
                threshold_bps,
                target_ep,
                start_bps,
                pred_change,
                p0,
                p1,
                p2,
                p3,
                p4,
                p5,
            ) = row
            tolerance = int(min(600, max(300, int(minutes) * 20)))
            tgt_ep = int(target_ep)
            if latest_bar_epoch < tgt_ep:
                continue
            pos = int(np.searchsorted(bar_epochs, tgt_ep))
            best_idx = -1
            best_gap = tolerance + 1
            if pos < bar_epochs.size and int(bar_epochs[pos]) == tgt_ep:
                best_idx = pos
                best_gap = 0
            else:
                # No exact bar at tgt_ep yet: only fall back to nearest closed bar within tolerance
                # once a closed bar strictly past tgt_ep exists or full tolerance window has elapsed.
                has_post_target_bar = pos < bar_epochs.size and int(bar_epochs[pos]) > tgt_ep
                if not has_post_target_bar and latest_bar_epoch < tgt_ep + tolerance:
                    continue
                for cand in (pos - 1, pos):
                    if 0 <= cand < bar_epochs.size:
                        gap = abs(int(bar_epochs[cand]) - tgt_ep)
                        if gap < best_gap:
                            best_gap = gap
                            best_idx = cand
            if best_idx < 0 or best_gap > tolerance:
                continue
            actual_final = float(bubbles[best_idx])
            if not math.isfinite(actual_final):
                continue
            actual_change = actual_final - float(start_bps)
            actual_code = int(
                transition_codes(
                    np.asarray([float(start_bps)]),
                    np.asarray([actual_change]),
                    float(threshold_bps),
                )[0]
            )
            actual_state = (
                TRANSITION_STATES[actual_code] if 0 <= actual_code < 6 else "UNKNOWN"
            )
            abs_err = abs(actual_change - float(pred_change))
            zero_err = abs(actual_change)
            dir_hit = (
                int(np.sign(float(pred_change)) == np.sign(actual_change))
                if abs(actual_change) >= float(threshold_bps)
                else None
            )
            probs = np.asarray([p0, p1, p2, p3, p4, p5], dtype=np.float64)
            brier = None
            if 0 <= actual_code < 6:
                onehot = np.zeros(6, dtype=np.float64)
                onehot[actual_code] = 1.0
                brier = float(np.sum((probs - onehot) ** 2))
            updates.append(
                (
                    settled_ts,
                    int(bar_epochs[best_idx]),
                    actual_final,
                    actual_change,
                    actual_state,
                    float(abs_err),
                    float(zero_err),
                    dir_hit,
                    brier,
                    int(bar_ep),
                    str(horizon),
                    str(model_name),
                )
            )
        if not updates:
            return 0
        conn.executemany(
            """
            UPDATE shadow_predictions
            SET matured_at_utc = ?,
                matched_bar_epoch = ?,
                actual_final_bps = ?,
                actual_change_bps = ?,
                actual_state = ?,
                abs_error_bps = ?,
                zero_abs_error_bps = ?,
                dir_hit = ?,
                brier_score = ?
            WHERE bar_end_epoch = ? AND horizon = ? AND model = ?
            """,
            updates,
        )
        conn.commit()
        return len(updates)

    def log_run(
        self,
        *,
        started_at_utc: str,
        finished_at_utc: str,
        status: str,
        bundle_id: str,
        latest_bar_epoch: int | None,
        offers_total: int | None,
        quotes_total: int | None,
        inserted_rows: int,
        settled_rows: int,
        message: str = "",
    ) -> None:
        conn = self.connect()
        conn.execute(
            """
            INSERT INTO shadow_runs (
                started_at_utc, finished_at_utc, status, bundle_id,
                latest_bar_epoch, offers_total, quotes_total,
                inserted_rows, settled_rows, message
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                started_at_utc,
                finished_at_utc,
                status,
                bundle_id,
                latest_bar_epoch,
                offers_total,
                quotes_total,
                int(inserted_rows),
                int(settled_rows),
                message,
            ),
        )
        conn.commit()


def build_shadow_scoreboard(
    ledger_path: str | Path,
    *,
    pre_maturity_only: bool = True,
) -> dict[str, Any]:
    """Summarize pending + settled live Shadow accuracy across horizons & models."""

    path = Path(ledger_path)
    if not path.exists():
        return {"generated_at_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"), "rows": [], "latest": []}
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        filter_sql = "WHERE is_pre_maturity = 1" if pre_maturity_only else ""
        agg_rows = conn.execute(
            f"""
            SELECT horizon, model,
                   COUNT(*) AS emitted,
                   SUM(CASE WHEN matured_at_utc IS NULL THEN 1 ELSE 0 END) AS pending,
                   SUM(CASE WHEN matured_at_utc IS NOT NULL THEN 1 ELSE 0 END) AS matured,
                   AVG(CASE WHEN matured_at_utc IS NOT NULL THEN abs_error_bps END) AS mae_bps,
                   AVG(CASE WHEN matured_at_utc IS NOT NULL THEN zero_abs_error_bps END) AS zero_mae_bps,
                   AVG(CASE WHEN dir_hit IS NOT NULL THEN CAST(dir_hit AS REAL) END) AS dir_acc,
                   COUNT(dir_hit) AS dir_n,
                   AVG(CASE WHEN brier_score IS NOT NULL THEN brier_score END) AS transition_brier
            FROM shadow_predictions
            {filter_sql}
            GROUP BY horizon, model
            ORDER BY MIN(minutes) ASC, model ASC
            """
        ).fetchall()
        summary_rows: list[dict[str, Any]] = []
        for (
            horizon,
            model_name,
            emitted,
            pending,
            matured,
            mae,
            zero_mae,
            dir_acc,
            dir_n,
            tb,
        ) in agg_rows:
            skill_pct = (
                round(100.0 * (1.0 - float(mae) / float(zero_mae)), 2)
                if mae is not None and zero_mae is not None and float(zero_mae) > 0.0
                else None
            )
            summary_rows.append(
                {
                    "horizon": horizon,
                    "model": model_name,
                    "emitted": int(emitted),
                    "pending": int(pending),
                    "matured": int(matured),
                    "mae_bps": round(float(mae), 2) if mae is not None else None,
                    "zero_mae_bps": round(float(zero_mae), 2) if zero_mae is not None else None,
                    "skill_pct": skill_pct,
                    "dir_acc": round(float(dir_acc), 3) if dir_acc is not None else None,
                    "dir_n": int(dir_n),
                    "transition_brier": round(float(tb), 4) if tb is not None else None,
                }
            )
        latest_rows = conn.execute(
            f"""
            SELECT bar_end_epoch, horizon, model, start_bubble_bps,
                   pred_change_bps, pred_final_bps, predicted_state,
                   target_epoch, crosses_overnight, actual_change_bps,
                   top_active_patterns_json
            FROM shadow_predictions
            {filter_sql}
            {"AND" if filter_sql else "WHERE"} model = 'regime_ensemble_v2'
              AND bar_end_epoch = (SELECT MAX(bar_end_epoch) FROM shadow_predictions {filter_sql})
            ORDER BY minutes ASC
            """
        ).fetchall()
        latest = [
            {
                "bar_end_epoch": int(r[0]),
                "horizon": r[1],
                "model": r[2],
                "start_bubble_bps": round(float(r[3]), 2),
                "pred_change_bps": round(float(r[4]), 2),
                "pred_final_bps": round(float(r[5]), 2),
                "predicted_state": r[6],
                "target_epoch": int(r[7]),
                "crosses_overnight": bool(r[8]),
                "actual_change_bps": round(float(r[9]), 2) if r[9] is not None else None,
                "top_active_patterns": json.loads(r[10]),
            }
            for r in latest_rows
        ]
        recent_runs = conn.execute(
            """
            SELECT started_at_utc, status, latest_bar_epoch, offers_total, quotes_total,
                   inserted_rows, settled_rows, message
            FROM shadow_runs
            ORDER BY run_id DESC
            LIMIT 10
            """
        ).fetchall()
        runs = [
            {
                "started_at_utc": r[0],
                "status": r[1],
                "latest_bar_epoch": r[2],
                "offers_total": r[3],
                "quotes_total": r[4],
                "inserted_rows": r[5],
                "settled_rows": r[6],
                "message": r[7],
            }
            for r in recent_runs
        ]
    finally:
        conn.close()
    return {
        "generated_at_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "pre_maturity_only": pre_maturity_only,
        "rows": summary_rows,
        "latest": latest,
        "recent_runs": runs,
    }


def render_shadow_scoreboard_md(scoreboard: dict[str, Any]) -> str:
    lines = [
        "# Bubble Pattern Lab - Phase 2B Live Shadow Scoreboard",
        "",
        f"- generated_at_utc: `{scoreboard.get('generated_at_utc', '')}`",
        f"- pre_maturity_only: `{scoreboard.get('pre_maturity_only', True)}`",
        "",
    ]
    latest = scoreboard.get("latest", [])
    if latest:
        lines.append("## Latest Live Champion Forecasts (`regime_ensemble_v2`)")
        lines.append("")
        lines.append(
            "| bar_end_epoch | horizon | start_bps | pred_change_bps | pred_final_bps | state | overnight | target_epoch |"
        )
        lines.append(
            "|---|---|---:|---:|---:|---|---|---|"
        )
        for item in latest:
            lines.append(
                f"| {item['bar_end_epoch']} | {item['horizon']} | "
                f"{item['start_bubble_bps']:.2f} | {item['pred_change_bps']:+.2f} | "
                f"{item['pred_final_bps']:.2f} | {item['predicted_state']} | "
                f"{'yes' if item['crosses_overnight'] else 'no'} | {item['target_epoch']} |"
            )
        lines.append("")
    rows = scoreboard.get("rows", [])
    if rows:
        lines.append("## Shadow Accuracy Breakdown")
        lines.append("")
        lines.append(
            "| horizon | model | emitted | pending | matured | mae_bps | zero_mae_bps | skill_pct | dir_acc | transition_brier |"
        )
        lines.append("|---|---|---:|---:|---:|---:|---:|---:|---:|---:|")
        for r in rows:
            mae_s = f"{r['mae_bps']:.2f}" if r["mae_bps"] is not None else "—"
            z_s = f"{r['zero_mae_bps']:.2f}" if r["zero_mae_bps"] is not None else "—"
            sk_s = f"{r['skill_pct']:+.2f}%" if r["skill_pct"] is not None else "—"
            da_s = f"{r['dir_acc']:.3f}" if r["dir_acc"] is not None else "—"
            tb_s = (
                f"{r['transition_brier']:.4f}"
                if r["transition_brier"] is not None
                else "—"
            )
            lines.append(
                f"| {r['horizon']} | {r['model']} | {r['emitted']} | {r['pending']} | "
                f"{r['matured']} | {mae_s} | {z_s} | {sk_s} | {da_s} | {tb_s} |"
            )
        lines.append("")
    return "\n".join(lines) + "\n"


def _summarize_settled_slice(
    rows: list[tuple[float, float, float, int | None, float | None, float]],
) -> dict[str, Any]:
    """Compute bps + Toman/mesghal + Brier metrics over settled prediction tuples."""

    if not rows:
        return {
            "n": 0,
            "mae_bps": None,
            "zero_mae_bps": None,
            "skill_pct": None,
            "mae_toman": None,
            "zero_mae_toman": None,
            "toman_saved": None,
            "dir_acc": None,
            "dir_n": 0,
            "transition_brier": None,
        }
    abs_err = np.asarray([r[0] for r in rows], dtype=np.float64)
    zero_err = np.asarray([r[1] for r in rows], dtype=np.float64)
    parity = np.asarray([r[2] for r in rows], dtype=np.float64)
    toman_per_bp = np.where(np.isfinite(parity) & (parity > 0.0), parity / 10_000.0, 11_000.0)
    mae_bps = float(np.mean(abs_err))
    zero_bps = float(np.mean(zero_err))
    mae_t = float(np.mean(abs_err * toman_per_bp))
    zero_t = float(np.mean(zero_err * toman_per_bp))
    dirs = [int(r[3]) for r in rows if r[3] is not None]
    briers = [float(r[4]) for r in rows if r[4] is not None and math.isfinite(float(r[4]))]
    return {
        "n": int(abs_err.size),
        "mae_bps": round(mae_bps, 2),
        "zero_mae_bps": round(zero_bps, 2),
        "skill_pct": round(100.0 * (1.0 - mae_bps / zero_bps), 2) if zero_bps > 0.0 else None,
        "mae_toman": int(round(mae_t)),
        "zero_mae_toman": int(round(zero_t)),
        "toman_saved": int(round(zero_t - mae_t)),
        "dir_acc": round(float(np.mean(dirs)), 3) if dirs else None,
        "dir_n": len(dirs),
        "transition_brier": round(float(np.mean(briers)), 4) if briers else None,
    }


def build_live_vs_prod_report(
    shadow_ledger_path: str | Path,
    prod_ledger_path: str | Path | None = DEFAULT_PROD_LEDGER_PATH,
    *,
    pre_maturity_only: bool = True,
) -> dict[str, Any]:
    """Build live Shadow settlement scorecard and head-to-head overlap vs production ledger."""

    s_path = Path(shadow_ledger_path)
    now_utc = datetime.now(timezone.utc).isoformat(timespec="seconds")
    if not s_path.exists():
        return {
            "generated_at_utc": now_utc,
            "pre_maturity_only": pre_maturity_only,
            "distinct_tehran_days": 0,
            "matured_ensemble_rows": 0,
            "bundle_ids": [],
            "shadow_slices": [],
            "prod_overlap": [],
            "promotion_readiness": {
                "status": "COLLECTING",
                "reason": "Shadow ledger does not exist yet.",
            },
        }

    s_conn = sqlite3.connect(f"file:{s_path}?mode=ro", uri=True)
    try:
        filter_sql = "is_pre_maturity = 1 AND " if pre_maturity_only else ""
        settled = s_conn.execute(
            f"""
            SELECT bar_end_epoch, horizon, minutes, model, bundle_id, crosses_overnight,
                   parity_price_toman, threshold_bps, pred_change_bps, actual_change_bps,
                   abs_error_bps, zero_abs_error_bps, dir_hit, brier_score
            FROM shadow_predictions
            WHERE {filter_sql} matured_at_utc IS NOT NULL
              AND abs_error_bps IS NOT NULL
              AND zero_abs_error_bps IS NOT NULL
            ORDER BY minutes ASC, bar_end_epoch ASC, model ASC
            """
        ).fetchall()
    finally:
        s_conn.close()

    from datetime import timedelta

    tehran_tz = timezone(timedelta(hours=3, minutes=30))
    tehran_days: set[str] = set()
    bundle_ids: set[str] = set()
    matured_ens = 0
    buckets: dict[tuple[str, int, str, str], list[tuple[float, float, float, int | None, float | None, float]]] = {}
    shadow_index: dict[tuple[int, str, str], tuple[float, float, float, float, float, int]] = {}

    for (
        bar_ep,
        horizon,
        minutes,
        model_name,
        bundle_id,
        crosses_ov,
        parity,
        thr_bps,
        pred_chg,
        act_chg,
        abs_err,
        zero_err,
        dir_hit,
        brier,
    ) in settled:
        ep_i = int(bar_ep)
        h_s = str(horizon)
        m_s = str(model_name)
        m_i = int(minutes)
        bundle_ids.add(str(bundle_id))
        if m_s == "regime_ensemble_v2":
            matured_ens += 1
            tehran_days.add(datetime.fromtimestamp(ep_i, tehran_tz).strftime("%Y-%m-%d"))
        tup = (
            float(abs_err),
            float(zero_err),
            float(parity),
            int(dir_hit) if dir_hit is not None else None,
            float(brier) if brier is not None else None,
            float(thr_bps),
        )
        for slice_name in ("all", "overnight" if int(crosses_ov) else "intraday"):
            buckets.setdefault((h_s, m_i, slice_name, m_s), []).append(tup)
        shadow_index[(ep_i, h_s, m_s)] = (
            float(pred_chg),
            float(act_chg),
            float(parity),
            float(thr_bps),
            float(brier) if brier is not None else float("nan"),
            int(crosses_ov),
        )

    shadow_slices: list[dict[str, Any]] = []
    slice_order = {"all": 0, "intraday": 1, "overnight": 2}
    for (h_s, m_i, slice_name, m_s), rows in sorted(
        buckets.items(), key=lambda kv: (kv[0][1], slice_order[kv[0][2]], kv[0][3])
    ):
        stats = _summarize_settled_slice(rows)
        shadow_slices.append(
            {
                "horizon": h_s,
                "minutes": m_i,
                "regime_slice": slice_name,
                "model": m_s,
                **stats,
            }
        )

    prod_overlap: list[dict[str, Any]] = []
    p_path = Path(prod_ledger_path) if prod_ledger_path is not None else None
    if p_path is not None and p_path.exists():
        p_conn = sqlite3.connect(f"file:{p_path}?mode=ro", uri=True)
        try:
            p_rows = p_conn.execute(
                """
                SELECT bar_end_epoch, horizon, raw_pred_basis_change_bps
                FROM private_gold_prediction_ledger
                WHERE horizon IN ('15m', '2h')
                  AND raw_pred_basis_change_bps IS NOT NULL
                """
            ).fetchall()
        finally:
            p_conn.close()
        prod_map: dict[tuple[int, str], float] = {
            (int(ep), "15m" if ph == "15m" else "120m"): float(raw_chg)
            for ep, ph, raw_chg in p_rows
        }
        for horizon in ("15m", "120m"):
            # Anchor overlapping epochs on the champion rows so all candidates match cleanly.
            overlap_eps = sorted(
                {
                    ep
                    for (ep, h_k, m_k) in shadow_index
                    if h_k == horizon
                    and m_k == "regime_ensemble_v2"
                    and (ep, horizon) in prod_map
                }
            )
            if not overlap_eps:
                continue
            zero_tuples: list[tuple[float, float, float, int | None, float | None, float]] = []
            prod_tuples: list[tuple[float, float, float, int | None, float | None, float]] = []
            for ep in overlap_eps:
                _, act, par, thr, _br, _ov = shadow_index[(ep, horizon, "regime_ensemble_v2")]
                p_chg = prod_map[(ep, horizon)]
                d_hit = int(np.sign(p_chg) == np.sign(act)) if abs(act) >= thr else None
                prod_tuples.append((abs(act - p_chg), abs(act), par, d_hit, None, thr))
                zero_tuples.append((abs(act), abs(act), par, None, None, thr))
            prod_overlap.append(
                {"horizon": horizon, "model": "live_old_prod", **_summarize_settled_slice(prod_tuples)}
            )
            prod_overlap.append(
                {"horizon": horizon, "model": "zero_change", **_summarize_settled_slice(zero_tuples)}
            )
            for m_name in SHADOW_MODELS:
                m_tuples = []
                for ep in overlap_eps:
                    row = shadow_index.get((ep, horizon, m_name))
                    if row is None:
                        continue
                    pred_chg, act, par, thr, br, _ov = row
                    d_hit = int(np.sign(pred_chg) == np.sign(act)) if abs(act) >= thr else None
                    m_tuples.append(
                        (
                            abs(act - pred_chg),
                            abs(act),
                            par,
                            d_hit,
                            br if math.isfinite(br) else None,
                            thr,
                        )
                    )
                if m_tuples:
                    prod_overlap.append(
                        {"horizon": horizon, "model": m_name, **_summarize_settled_slice(m_tuples)}
                    )

    ens_all = [r for r in shadow_slices if r["regime_slice"] == "all" and r["model"] == "regime_ensemble_v2"]
    pos_horizons = [r["horizon"] for r in ens_all if (r["skill_pct"] or 0.0) > 0.0]
    if len(tehran_days) < 7 or matured_ens < 50:
        promo_status = "COLLECTING"
        promo_reason = (
            f"Collected {len(tehran_days)}/7 distinct Tehran days "
            f"and {matured_ens}/50 matured regime_ensemble_v2 rows."
        )
    else:
        beats_zero_majority = len(ens_all) > 0 and len(pos_horizons) > len(ens_all) / 2.0
        overlap_ens = {r["horizon"]: r for r in prod_overlap if r["model"] == "regime_ensemble_v2"}
        overlap_prod = {r["horizon"]: r for r in prod_overlap if r["model"] == "live_old_prod"}
        beats_prod = all(
            (overlap_ens[h]["mae_bps"] or 1e9) < (overlap_prod[h]["mae_bps"] or -1.0)
            for h in overlap_ens
            if h in overlap_prod
        )
        if beats_zero_majority and (not overlap_ens or beats_prod):
            promo_status = "PASS"
            promo_reason = (
                f"Beating zero_change on {len(pos_horizons)}/{len(ens_all)} horizons "
                f"over {len(tehran_days)} Tehran days and outperforming live_old_prod."
            )
        elif pos_horizons:
            promo_status = "WATCH"
            promo_reason = (
                f"Positive on {len(pos_horizons)}/{len(ens_all)} horizons "
                f"over {len(tehran_days)} Tehran days; continue observation."
            )
        else:
            promo_status = "HOLD"
            promo_reason = "No matured horizon is currently outperforming zero_change."

    return {
        "generated_at_utc": now_utc,
        "pre_maturity_only": pre_maturity_only,
        "distinct_tehran_days": len(tehran_days),
        "matured_ensemble_rows": matured_ens,
        "bundle_ids": sorted(bundle_ids),
        "shadow_slices": shadow_slices,
        "prod_overlap": prod_overlap,
        "promotion_readiness": {
            "status": promo_status,
            "reason": promo_reason,
            "positive_horizons": pos_horizons,
        },
    }


def render_live_vs_prod_md(report: dict[str, Any]) -> str:
    """Render readable Markdown live Shadow vs production ledger report."""

    pr = report.get("promotion_readiness", {})
    lines = [
        "# Bubble Pattern Lab - Live Shadow vs Production Ledger Report",
        "",
        f"- generated_at_utc: `{report.get('generated_at_utc', '')}`",
        f"- distinct_tehran_days: `{report.get('distinct_tehran_days', 0)}`",
        f"- matured_ensemble_rows: `{report.get('matured_ensemble_rows', 0)}`",
        f"- bundle_ids: `{', '.join(report.get('bundle_ids', []))}`",
        f"- promotion_readiness: **`{pr.get('status', 'COLLECTING')}`** — {pr.get('reason', '')}",
        "",
    ]
    overlap = report.get("prod_overlap", [])
    if overlap:
        lines.append("## Head-to-Head Overlapping Bars vs Live Production Ledger")
        lines.append("")
        lines.append(
            "| horizon | model | n | mae_bps | zero_bps | skill% | mae_toman | toman_saved | dir_acc |"
        )
        lines.append("|---|---|---:|---:|---:|---:|---:|---:|---:|")
        for r in overlap:
            mae_s = f"{r['mae_bps']:.2f}" if r["mae_bps"] is not None else "—"
            z_s = f"{r['zero_mae_bps']:.2f}" if r["zero_mae_bps"] is not None else "—"
            sk_s = f"{r['skill_pct']:+.2f}%" if r["skill_pct"] is not None else "—"
            mt_s = f"{r['mae_toman']:,}" if r["mae_toman"] is not None else "—"
            ts_s = f"{r['toman_saved']:+,}" if r["toman_saved"] is not None else "—"
            da_s = f"{r['dir_acc']:.3f}" if r["dir_acc"] is not None else "—"
            lines.append(
                f"| {r['horizon']} | {r['model']} | {r['n']} | {mae_s} | {z_s} | {sk_s} | {mt_s} | {ts_s} | {da_s} |"
            )
        lines.append("")
    slices = report.get("shadow_slices", [])
    if slices:
        lines.append("## Matured Shadow Performance (`all` / `intraday` / `overnight`)")
        lines.append("")
        lines.append(
            "| horizon | slice | model | n | mae_bps | zero_bps | skill% | mae_toman | toman_saved | dir_acc | t_brier |"
        )
        lines.append("|---|---|---|---:|---:|---:|---:|---:|---:|---:|---:|")
        for r in slices:
            mae_s = f"{r['mae_bps']:.2f}" if r["mae_bps"] is not None else "—"
            z_s = f"{r['zero_mae_bps']:.2f}" if r["zero_mae_bps"] is not None else "—"
            sk_s = f"{r['skill_pct']:+.2f}%" if r["skill_pct"] is not None else "—"
            mt_s = f"{r['mae_toman']:,}" if r["mae_toman"] is not None else "—"
            ts_s = f"{r['toman_saved']:+,}" if r["toman_saved"] is not None else "—"
            da_s = f"{r['dir_acc']:.3f}" if r["dir_acc"] is not None else "—"
            tb_s = f"{r['transition_brier']:.4f}" if r["transition_brier"] is not None else "—"
            lines.append(
                f"| {r['horizon']} | {r['regime_slice']} | {r['model']} | {r['n']} | "
                f"{mae_s} | {z_s} | {sk_s} | {mt_s} | {ts_s} | {da_s} | {tb_s} |"
            )
        lines.append("")
    return "\n".join(lines) + "\n"
