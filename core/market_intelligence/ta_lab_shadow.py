"""Live ``TA Lab Shadow`` + complementary ``Bubble + TA`` joint engine (Phase 2).

This module is the read-mostly live shadow layer that fuses the causal TA lab
(features, regime HMM, quantile ensemble) with the Bubble Pattern Shadow ledger.
It never mutates the production snapshot store and never touches any live
runtime state: it only reads the read-only OHLCV snapshot and an isolated
Bubble Shadow ledger, then writes its own isolated artifacts.

Run with the isolated lab interpreter::

    /srv/trading-bot/market-data/bubble-lab-venv/bin/python
"""

from __future__ import annotations

from datetime import datetime, timezone
import csv
import json
import math
import os
from pathlib import Path
import pickle
import sqlite3
from typing import Any, Sequence

import numpy as np
from sklearn.linear_model import RidgeCV

from core.market_intelligence.bubble_lab_calendar import advance_trading_time
from core.market_intelligence.ta_lab_ai import (
    LGBM_QUANTILE,
    NON_STATIONARY_ML_EXCLUDE,
    REGIME_ENSEMBLE,
    REGIME_FEATURE_NAMES,
    REGIME_NAMES,
    RULE_INPUTS,
    TA_RULE,
    ZERO_RETURN,
    CausalRegimeHMM,
    _conformal_scale,
    _rule_matrix,
    _solve_shrunk_mae_weights,
    _sorted_quantiles,
    build_tri_asset_features,
    causal_ruptures_break_features,
    causal_stumpy_analog_features,
    evaluate_predictions,
    forward_return_bps,
)
from core.market_intelligence.ta_lab_data import (
    ALL_ASSETS,
    DEFAULT_OHLCV_DB,
    TIMEFRAME_SECONDS,
    AssetBars,
    load_asset_bars,
)
from core.market_intelligence.ta_lab_indicators import (
    SRZone,
    compute_causal_structure,
    compute_ta_features,
)

DEFAULT_TA_SHADOW_DIR = Path(
    "/srv/trading-bot/market-data/research-models/ta-lab-shadow"
)
DEFAULT_BUBBLE_SHADOW_LEDGER = Path(
    "/srv/trading-bot/market-data/research-models/bubble-pattern-lab-shadow/shadow_ledger.sqlite3"
)
DEFAULT_REPLAY_10D_CSV = Path(
    "/srv/trading-bot/market-data/research-models/bubble-pattern-lab-10d-replay-phase2c/replay_10d_rows.csv"
)

SHADOW_ASSETS: tuple[str, ...] = (
    "XAUUSD",
    "HERAT_PAPER_TOMORROW",
    "ABSHODEH_PAPER_TOMORROW",
)
SHADOW_SPECS: tuple[tuple[str, int], ...] = (
    ("15m", 4),
    ("15m", 16),
    ("1h", 4),
    ("1h", 12),
)
BREAK_FEATURE_NAMES: tuple[str, str] = (
    "ruptures_bars_since_break",
    "ruptures_recent_break",
)
REGIME_LABELS_FA: dict[str, str] = {
    "BULL_CALM": "صعودی آرام",
    "RANGE_COMPRESSED": "رنج فشرده",
    "HIGH_VOL_BEAR": "پرنوسان / نزولی",
}
CONFLUENCE_LABELS_FA: dict[str, str] = {
    "ALIGNED": "هم‌سو (تایید دوگانه)",
    "CONFLICTED": "تعارض (خلاف جهت)",
    "NEUTRAL": "خنثی",
}
RISK_GATE_LABELS_FA: dict[str, str] = {
    "HIGH_CONFIDENCE": "اطمینان بالا (هم‌سو)",
    "NORMAL": "عادی",
    "CONFLICT_CAUTION": "احتیاط: تعارض حباب و دلار",
    "HIGH_VOL_CAUTION": "هشدار: رژیم پرنوسان",
    "OVERNIGHT_CAUTION": "احتیاط: افق شبانه ۴ ساعته",
}

#: ``bubble horizon -> (ta timeframe, ta horizon_bars)`` pairing.
JOINT_HORIZON_PAIRS: dict[str, tuple[str, int]] = {
    "60m": ("15m", 4),
    "240m": ("1h", 4),
}
JOINT_HORIZON_MINUTES: dict[str, int] = {"60m": 60, "240m": 240}


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _atomic_write_bytes(path: Path, data_bytes: bytes, mode: int = 0o644) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    with open(temporary, "wb") as handle:
        handle.write(data_bytes)
    try:
        os.chmod(temporary, mode)
    except OSError:  # pragma: no cover - best effort on exotic mounts
        pass
    os.replace(temporary, path)


def _atomic_write_text(path: Path, text: str, mode: int = 0o644) -> None:
    _atomic_write_bytes(Path(path), str(text).encode("utf-8"), mode=mode)


def _json_default(value: Any) -> Any:
    if isinstance(value, np.generic):
        return value.item()
    if isinstance(value, np.ndarray):
        return value.tolist()
    if isinstance(value, Path):
        return str(value)
    raise TypeError(f"Object of type {type(value).__name__} is not JSON serialisable")


def _atomic_write_json(path: Path, payload: Any, mode: int = 0o644) -> None:
    _atomic_write_text(
        path,
        json.dumps(payload, indent=2, ensure_ascii=False, default=_json_default) + "\n",
        mode=mode,
    )


def _open_readonly_sqlite(path: Path) -> sqlite3.Connection:
    """Open an isolated ledger strictly read-only with an immutable fallback."""

    path = Path(path)
    try:
        connection = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=2.0)
        connection.execute("SELECT 1 LIMIT 1").fetchall()
        return connection
    except sqlite3.OperationalError:
        try:
            connection.close()
        except Exception:  # pragma: no cover - defensive
            pass
    fallback = sqlite3.connect(
        f"file:{path}?mode=ro&immutable=1", uri=True, timeout=2.0
    )
    fallback.execute("SELECT 1 LIMIT 1").fetchall()
    return fallback


def _zone_to_dict(zone: SRZone) -> dict[str, Any]:
    return {
        "kind": zone.kind,
        "level": float(zone.level),
        "touches": int(zone.touches),
        "strength": float(zone.strength),
        "last_touch_epoch": int(zone.last_touch_epoch),
        "distance_atr": float(zone.distance_atr),
    }


def assemble_asset_base(
    asset: str,
    timeframe: str,
    bars: AssetBars,
    bars_by_asset: dict[str, AssetBars],
) -> dict[str, Any]:
    """Compute the horizon-independent TA/Structure/Tri-asset/Ruptures base once."""

    ta_names, ta_matrix = compute_ta_features(bars)
    structure_names, structure_matrix, structure_meta = compute_causal_structure(bars)
    tri_names, tri_matrix, tri_meta = build_tri_asset_features(
        asset, bars, bars_by_asset, timeframe=timeframe
    )
    ret_1 = ta_matrix[:, ta_names.index("ret_1_bps")]
    realized_vol = ta_matrix[:, ta_names.index("realized_vol_12_bps")]
    atr_pct = ta_matrix[:, ta_names.index("atr_pct_bps")]
    break_features = causal_ruptures_break_features(ret_1, realized_vol)
    base_names = (
        list(ta_names)
        + list(structure_names)
        + list(tri_names)
        + list(BREAK_FEATURE_NAMES)
    )
    base_matrix = np.column_stack(
        [ta_matrix, structure_matrix, tri_matrix, break_features]
    ).astype(np.float64)
    regime_indices = [base_names.index(name) for name in REGIME_FEATURE_NAMES]
    return {
        "asset": asset,
        "timeframe": timeframe,
        "base_names": base_names,
        "base_matrix": base_matrix,
        "regime_matrix": base_matrix[:, regime_indices],
        "atr_pct_bps": atr_pct,
        "break_features": break_features,
        "structure_meta": structure_meta,
        "tri_meta": tri_meta,
        "ta_names": ta_names,
        "ta_matrix": ta_matrix,
        "horizon_cache": {},
    }


def with_horizon_analogs(
    base: dict[str, Any], bars: AssetBars, horizon_bars: int
) -> tuple[list[str], np.ndarray, list[dict[str, Any]]]:
    """Attach the horizon-specific historical analog columns (cached per horizon)."""

    horizon = int(horizon_bars)
    cache = base["horizon_cache"]
    if horizon not in cache:
        analog_names, analog_matrix, latest_analogs = causal_stumpy_analog_features(
            bars.close, horizon_bars=horizon
        )
        names = list(base["base_names"]) + list(analog_names)
        matrix = np.column_stack([base["base_matrix"], analog_matrix]).astype(np.float64)
        cache[horizon] = (names, matrix, latest_analogs)
    return cache[horizon]


def assemble_asset_horizon_features(
    asset: str,
    timeframe: str,
    bars: AssetBars,
    bars_by_asset: dict[str, AssetBars],
    horizon_bars: int,
) -> dict[str, Any]:
    """Assemble the exact feature block used by ``scripts/run_ta_lab.py``."""

    base = assemble_asset_base(asset, timeframe, bars, bars_by_asset)
    names, matrix, latest_analogs = with_horizon_analogs(base, bars, horizon_bars)
    return {
        "asset": asset,
        "timeframe": timeframe,
        "horizon_bars": int(horizon_bars),
        "names": names,
        "matrix": matrix,
        "regime_matrix": base["regime_matrix"],
        "atr_pct_bps": base["atr_pct_bps"],
        "break_features": base["break_features"],
        "structure_meta": base["structure_meta"],
        "tri_meta": base["tri_meta"],
        "latest_analogs": latest_analogs,
        "ta_names": base["ta_names"],
        "ta_matrix": base["ta_matrix"],
    }


def _compute_split(
    bars: AssetBars,
    timeframe: str,
    horizon_bars: int,
    cutoff_epoch: int | None,
) -> tuple[np.ndarray, np.ndarray] | None:
    """Leakage-free expanding train / held-out validation index split."""

    horizon = int(horizon_bars)
    tf_sec = int(TIMEFRAME_SECONDS[timeframe])
    embargo = max(4, horizon + 4)
    if cutoff_epoch is not None:
        post_idx = np.where((bars.bar_epoch + tf_sec) >= int(cutoff_epoch))[0]
        eval_start = int(post_idx[0]) if post_idx.size > 0 else bars.n_bars
        val_end = eval_start - horizon - embargo
    else:
        val_end = bars.n_bars - horizon
    val_cap = val_end - 50 - horizon - embargo
    val_size = min(max(int(round(0.20 * val_end)), 20), val_cap)
    if val_size < 10:
        return None
    val_start = val_end - val_size
    train_end = val_start - horizon - embargo
    if train_end < 50:
        return None
    if (train_end - 1) + horizon + embargo > val_start:
        return None
    train_idx = np.arange(0, train_end, dtype=np.int64)
    val_idx = np.arange(val_start, val_end, dtype=np.int64)
    return train_idx, val_idx


def _fit_quantile_models(
    Xtr: np.ndarray,
    ytr: np.ndarray,
    Xval: np.ndarray,
    yval: np.ndarray,
    Xval_full: np.ndarray,
    *,
    seed: int,
    n_jobs: int,
    sample_weight: np.ndarray | None = None,
) -> tuple[list[Any], np.ndarray, np.ndarray, np.ndarray] | None:
    """Fit the three regularized LightGBM quantile heads and predict on validation."""

    if ytr.size < 40 or Xtr.shape[1] < 4:
        return None
    try:
        import warnings
        import lightgbm as lgb

        models: list[Any] = []
        val_predictions: list[np.ndarray] = []
        for alpha in (0.10, 0.50, 0.90):
            model = lgb.LGBMRegressor(
                objective="quantile",
                alpha=alpha,
                n_estimators=300,
                learning_rate=0.03,
                num_leaves=7,
                max_depth=4,
                min_child_samples=40,
                subsample=0.8,
                subsample_freq=1,
                colsample_bytree=0.7,
                reg_lambda=15.0,
                reg_alpha=1.0,
                random_state=seed,
                n_jobs=n_jobs,
                verbosity=-1,
                deterministic=True,
                force_col_wise=True,
            )
            fit_kw: dict[str, Any] = {}
            if sample_weight is not None:
                fit_kw["sample_weight"] = np.asarray(sample_weight, dtype=np.float64)
            if yval.size >= 10:
                fit_kw["eval_set"] = [(Xval, yval)]
                fit_kw["callbacks"] = [lgb.early_stopping(30, verbose=False)]
            with warnings.catch_warnings():
                warnings.simplefilter("ignore", category=UserWarning)
                model.fit(Xtr, ytr, **fit_kw)
            models.append(model)
            val_predictions.append(
                np.asarray(model.predict(Xval_full), dtype=np.float64)
            )
        p10, p50, p90 = _sorted_quantiles(
            val_predictions[0], val_predictions[1], val_predictions[2]
        )
        return models, p10, p50, p90
    except Exception:  # pragma: no cover - LightGBM optional
        return None



def _train_entry(
    asset: str,
    timeframe: str,
    horizon_bars: int,
    bars: AssetBars,
    bars_by_asset: dict[str, AssetBars],
    bundle_id: str,
    *,
    cutoff_epoch: int | None,
    n_jobs: int,
    seed: int,
    base: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Train and freeze one ``(asset, timeframe, horizon)`` shadow entry."""

    horizon = int(horizon_bars)
    split = _compute_split(bars, timeframe, horizon, cutoff_epoch)
    if split is None:
        return None
    train_idx, val_idx = split
    y = forward_return_bps(bars.close, horizon)

    if base is None:
        base = assemble_asset_base(asset, timeframe, bars, bars_by_asset)
    names, matrix, _latest = with_horizon_analogs(base, bars, horizon)
    regime_matrix = base["regime_matrix"]
    atr_pct = base["atr_pct_bps"]

    hmm = CausalRegimeHMM(seed=seed).fit(regime_matrix[train_idx])
    hmm_proba = hmm.filter_proba(regime_matrix)

    ml_col_idx = [
        index
        for index, name in enumerate(names)
        if name not in NON_STATIONARY_ML_EXCLUDE
    ]
    ml_col_names = [names[index] for index in ml_col_idx]
    ml_matrix = np.column_stack([matrix[:, ml_col_idx], hmm_proba]).astype(np.float64)

    train_mask = np.isfinite(y[train_idx])
    val_mask = np.isfinite(y[val_idx])
    ytr = y[train_idx][train_mask]
    yval = y[val_idx][val_mask]
    Xtr = ml_matrix[train_idx][train_mask]
    Xval = ml_matrix[val_idx][val_mask]
    Xval_full = ml_matrix[val_idx]
    yval_full = y[val_idx]

    # ------------------------------------------------------------ zero return
    if ytr.size >= 5:
        zero_low, zero_high = np.percentile(ytr, [10.0, 90.0])
    else:  # pragma: no cover - tiny sample guard
        zero_low = zero_high = 0.0
    val_size = int(val_idx.shape[0])

    # -------------------------------------------------------------- rule ridge
    rule_col_names = [name for name in RULE_INPUTS if name in names]
    rule_col_idx = [names.index(name) for name in rule_col_names]
    ridge: RidgeCV | None = None
    rule_mean = np.zeros(len(rule_col_idx), dtype=np.float64)
    rule_std = np.ones(len(rule_col_idx), dtype=np.float64)
    if rule_col_idx:
        raw_rule = matrix[:, rule_col_idx]
        rule_mean = raw_rule[train_idx].mean(axis=0)
        rule_std = raw_rule[train_idx].std(axis=0)
        rule_std = np.where(rule_std < 1e-9, 1.0, rule_std)
    rule_p50_val = np.zeros(val_size, dtype=np.float64)
    if rule_col_idx and ytr.size >= 10:
        rule_X = _rule_matrix(matrix, names, train_idx)
        if rule_X is not None:
            try:
                y_center = float(np.median(ytr))
                ridge = RidgeCV(
                    alphas=(1.0, 10.0, 100.0, 500.0), fit_intercept=False
                )
                ridge.fit(rule_X[train_idx][train_mask], ytr - y_center)
                rule_p50_val = np.asarray(
                    ridge.predict(rule_X[val_idx]), dtype=np.float64
                )
            except Exception:  # pragma: no cover - degenerate sample
                ridge = None
                rule_p50_val = np.zeros(val_size, dtype=np.float64)
    rule_residual = yval_full - rule_p50_val
    rule_residual = rule_residual[np.isfinite(rule_residual)]
    if rule_residual.size >= 5:
        rule_low, rule_high = np.percentile(rule_residual, [10.0, 90.0])
    else:  # pragma: no cover - tiny sample guard
        rule_low = rule_high = 0.0


    # --------------------------------------------------------------- LightGBM
    tr_epochs = bars.bar_epoch[train_idx][train_mask]
    sw_tr: np.ndarray | None = None
    if tr_epochs.size > 0:
        age_days = np.maximum(
            0.0, (float(tr_epochs[-1]) - tr_epochs) / 86400.0
        )
        sw_tr = np.power(0.5, age_days / 30.0)
    fitted = _fit_quantile_models(
        Xtr, ytr, Xval, yval, Xval_full, seed=seed, n_jobs=n_jobs, sample_weight=sw_tr
    )

    candidate_names = ["rule"]
    candidate_val = [rule_p50_val]
    candidate_half_val = [
        np.full(val_size, float(rule_high - rule_low) / 2.0, dtype=np.float64)
    ]
    lgbm_models: list[Any] = []
    if fitted is not None:
        lgbm_models, p10_val, p50_val, p90_val = fitted
        candidate_names.append("lgbm")
        candidate_val.append(p50_val)
        candidate_half_val.append((p90_val - p10_val) / 2.0)

    valid_val = np.isfinite(yval_full)
    if valid_val.sum() >= 10:
        weights = _solve_shrunk_mae_weights(
            [candidate[valid_val] for candidate in candidate_val],
            yval_full[valid_val],
        )
    else:  # pragma: no cover - tiny sample guard
        weights = np.full(len(candidate_val), 1.0 / len(candidate_val))
    if weights.size != len(candidate_val):
        weights = np.full(len(candidate_val), 1.0 / len(candidate_val))

    ensemble_center_val = np.zeros(val_size, dtype=np.float64)
    ensemble_half_val = np.zeros(val_size, dtype=np.float64)
    for weight, center_val, half_val in zip(
        weights, candidate_val, candidate_half_val
    ):
        ensemble_center_val += weight * center_val
        ensemble_half_val += weight * half_val
    w_sum = float(np.sum(weights))
    y_ref = yval_full[valid_val] if valid_val.sum() >= 10 else ytr
    if y_ref.size >= 5:
        emp_half = float(np.percentile(y_ref, 90.0) - np.percentile(y_ref, 10.0)) / 2.0
    else:  # pragma: no cover - tiny sample guard
        emp_half = float(zero_high - zero_low) / 2.0
    emp_half = max(emp_half, 1e-6)
    if w_sum > 1e-6:
        ensemble_half_val = np.maximum(ensemble_half_val / w_sum, 1e-6)
    else:  # pragma: no cover - degenerate weights
        ensemble_half_val = np.full(val_size, emp_half, dtype=np.float64)
    conformal_scale = _conformal_scale(
        ensemble_center_val, ensemble_half_val, yval_full
    )

    # ------------------------------------------------- validation scoreboard
    regimes_val = np.argmax(hmm_proba[val_idx], axis=1).astype(np.int64)
    atr_val = atr_pct[val_idx] if atr_pct.shape[0] == matrix.shape[0] else None
    metrics: dict[str, Any] = {}
    model_predictions: dict[str, tuple[np.ndarray, np.ndarray, np.ndarray]] = {
        ZERO_RETURN: (
            np.full(val_size, float(zero_low)),
            np.zeros(val_size),
            np.full(val_size, float(zero_high)),
        ),
        TA_RULE: (
            rule_p50_val + float(rule_low),
            rule_p50_val,
            rule_p50_val + float(rule_high),
        ),
    }
    if fitted is not None:
        model_predictions[LGBM_QUANTILE] = fitted[1:]
    model_predictions[REGIME_ENSEMBLE] = (
        ensemble_center_val - ensemble_half_val * conformal_scale,
        ensemble_center_val,
        ensemble_center_val + ensemble_half_val * conformal_scale,
    )
    for name, (p10, p50, p90) in model_predictions.items():
        low, mid, high = _sorted_quantiles(p10, p50, p90)
        metrics[name] = evaluate_predictions(
            yval_full,
            low,
            mid,
            high,
            atr_pct_bps=atr_val,
            regimes=regimes_val,
        )

    return {
        "asset": asset,
        "timeframe": timeframe,
        "horizon_bars": horizon,
        "bundle_id": bundle_id,
        "feature_names": list(names),
        "hmm": hmm,
        "ml_col_names": ml_col_names,
        "rule_col_names": rule_col_names,
        "rule_mean": rule_mean,
        "rule_std": rule_std,
        "ridge": ridge,
        "rule_low": float(rule_low),
        "rule_high": float(rule_high),
        "zero_low": float(zero_low),
        "zero_high": float(zero_high),
        "lgbm_models": lgbm_models,
        "candidate_names": candidate_names,
        "weights": np.asarray(weights, dtype=np.float64),
        "emp_half": float(emp_half),
        "conformal_scale": float(conformal_scale),
        "train_idx": [int(train_idx[0]), int(train_idx[-1])],
        "val_idx": [int(val_idx[0]), int(val_idx[-1])],
        "last_bar_epoch": int(bars.bar_epoch[-1]),
        "metrics": metrics,
    }



def train_ta_shadow_bundle(
    db_path: Path | str = DEFAULT_OHLCV_DB,
    out_dir: Path | str = DEFAULT_TA_SHADOW_DIR,
    *,
    cutoff_epoch: int | None = None,
    n_jobs: int = 8,
    seed: int = 0,
    save: bool = True,
) -> dict[str, Any]:
    """Train one frozen, causal TA Shadow bundle across every shadow spec."""

    out_path = Path(out_dir)
    bars_by_tf: dict[str, dict[str, AssetBars]] = {}
    for timeframe in sorted({spec[0] for spec in SHADOW_SPECS}):
        bars_by_tf[timeframe] = {
            asset: load_asset_bars(db_path, timeframe, asset) for asset in ALL_ASSETS
        }
    bundle_id = f"ta-shadow-{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')}"
    entries: dict[str, Any] = {}
    skipped: list[str] = []
    base_cache: dict[tuple[str, str], dict[str, Any]] = {}
    for timeframe, horizon in SHADOW_SPECS:
        bars_by_asset = bars_by_tf[timeframe]
        for asset in SHADOW_ASSETS:
            bars = bars_by_asset.get(asset)
            key = f"{asset}|{timeframe}|H{horizon}"
            if bars is None or bars.n_bars < 120:
                skipped.append(f"{key}: insufficient bars")
                continue
            cache_key = (asset, timeframe)
            if cache_key not in base_cache:
                base_cache[cache_key] = assemble_asset_base(
                    asset, timeframe, bars, bars_by_asset
                )
            entry = _train_entry(
                asset,
                timeframe,
                horizon,
                bars,
                bars_by_asset,
                bundle_id,
                cutoff_epoch=cutoff_epoch,
                n_jobs=n_jobs,
                seed=seed,
                base=base_cache[cache_key],
            )
            if entry is None:
                skipped.append(f"{key}: insufficient train/validation window")
                continue
            entries[key] = entry

    joint_v2_meta_weights = _fit_joint_v2_meta_weights(entries, bars_by_tf, base_cache)
    bundle: dict[str, Any] = {
        "bundle_id": bundle_id,
        "created_at_utc": _utc_now_iso(),
        "db_path": str(db_path),
        "cutoff_epoch": int(cutoff_epoch) if cutoff_epoch is not None else None,
        "seed": int(seed),
        "n_jobs": int(n_jobs),
        "assets": list(SHADOW_ASSETS),
        "specs": [list(spec) for spec in SHADOW_SPECS],
        "skipped": skipped,
        "entries": entries,
        "joint_v2_meta_weights": joint_v2_meta_weights,
    }
    if save:
        out_path.mkdir(parents=True, exist_ok=True)
        payload = pickle.dumps(bundle, protocol=pickle.HIGHEST_PROTOCOL)
        _atomic_write_bytes(out_path / "ta_shadow_bundle.pkl", payload, mode=0o644)
        meta = {
            "bundle_id": bundle_id,
            "created_at_utc": bundle["created_at_utc"],
            "db_path": str(db_path),
            "cutoff_epoch": bundle["cutoff_epoch"],
            "seed": int(seed),
            "n_jobs": int(n_jobs),
            "assets": list(SHADOW_ASSETS),
            "specs": [list(spec) for spec in SHADOW_SPECS],
            "skipped": skipped,
            "joint_v2_meta_weights": joint_v2_meta_weights,
            "entries": {
                key: {
                    "asset": entry["asset"],
                    "timeframe": entry["timeframe"],
                    "horizon_bars": entry["horizon_bars"],
                    "n_features": len(entry["feature_names"]),
                    "candidate_names": list(entry["candidate_names"]),
                    "weights": [float(value) for value in entry["weights"]],
                    "conformal_scale": float(entry["conformal_scale"]),
                    "train_idx": entry["train_idx"],
                    "val_idx": entry["val_idx"],
                    "metrics": entry["metrics"],
                }
                for key, entry in entries.items()
            },
        }
        _atomic_write_json(out_path / "ta_shadow_bundle_meta.json", meta, mode=0o644)
    return bundle


_DEFAULT_BUBBLE_PASS_WEIGHTS: dict[str, tuple[float, float]] = {
    "60m": (0.20, 0.0),
    "240m": (0.35, 0.0),
}


def _fit_joint_v2_meta_weights(
    entries: dict[str, Any],
    bars_by_tf: dict[str, dict[str, AssetBars]],
    base_cache: dict[tuple[str, str], dict[str, Any]],
) -> dict[str, dict[str, Any]]:
    """Fit L1-shrunk non-negative Joint V2 meta weights strictly on held-out val."""

    from core.market_intelligence.bubble_ta_finetune_v2 import (
        _solve_l1_meta_weights,
        compute_causal_clock_prior,
    )

    out: dict[str, dict[str, Any]] = {}
    for horizon, (ta_tf, ta_h) in JOINT_HORIZON_PAIRS.items():
        abs_entry = entries.get(f"ABSHODEH_PAPER_TOMORROW|{ta_tf}|H{ta_h}")
        her_entry = entries.get(f"HERAT_PAPER_TOMORROW|{ta_tf}|H{ta_h}")
        xau_entry = entries.get(f"XAUUSD|{ta_tf}|H{ta_h}")
        abs_bars = bars_by_tf.get(ta_tf, {}).get("ABSHODEH_PAPER_TOMORROW")
        her_bars = bars_by_tf.get(ta_tf, {}).get("HERAT_PAPER_TOMORROW")
        xau_bars = bars_by_tf.get(ta_tf, {}).get("XAUUSD")
        her_base = base_cache.get(("HERAT_PAPER_TOMORROW", ta_tf))
        xau_base = base_cache.get(("XAUUSD", ta_tf))
        if (
            abs_entry is None
            or her_entry is None
            or abs_bars is None
            or her_bars is None
            or her_base is None
            or abs_bars.n_bars == 0
            or her_bars.n_bars == 0
        ):
            continue

        tf_sec = int(TIMEFRAME_SECONDS[ta_tf])
        max_stale = 7200 if ta_tf == "15m" else 14400
        v_lo, v_hi = abs_entry["val_idx"]
        v_idx = np.arange(int(v_lo), int(v_hi) + 1, dtype=np.int64)
        n_abs = int(abs_bars.n_bars)
        close_ep_abs = np.asarray(abs_bars.bar_epoch, dtype=np.int64) + tf_sec
        y_abs = forward_return_bps(abs_bars.close, ta_h)
        idx_ar = np.arange(n_abs, dtype=np.int64)
        mat_ep_abs = np.where(
            idx_ar + int(ta_h) < n_abs,
            abs_bars.bar_epoch[np.minimum(idx_ar + int(ta_h), n_abs - 1)] + tf_sec,
            -1,
        )
        clk45 = compute_causal_clock_prior(
            close_ep_abs, y_abs, mat_ep_abs, half_life_days=45.0, prior_weight=12.0
        )

        h_names, h_mat, _ = with_horizon_analogs(her_base, her_bars, ta_h)
        h_preds, _, _ = predict_from_frozen_entry(
            her_entry,
            h_names,
            h_mat,
            her_base["regime_matrix"],
            np.arange(her_bars.n_bars, dtype=np.int64),
        )
        close_ep_her = np.asarray(her_bars.bar_epoch, dtype=np.int64) + tf_sec
        pos_h = np.searchsorted(close_ep_her, close_ep_abs[v_idx], side="right") - 1
        safe_h = np.where(pos_h >= 0, pos_h, 0)
        fresh_h = (pos_h >= 0) & ((close_ep_abs[v_idx] - close_ep_her[safe_h]) <= max_stale)
        her_rule_v = np.where(fresh_h, h_preds[TA_RULE][1][safe_h], 0.0)
        her_lgb_v = np.where(
            fresh_h, h_preds.get(LGBM_QUANTILE, h_preds[REGIME_ENSEMBLE])[1][safe_h], 0.0
        )

        xau_lgb_v = np.zeros(v_idx.size, dtype=np.float64)
        if xau_entry is not None and xau_bars is not None and xau_base is not None and xau_bars.n_bars > 0:
            x_names, x_mat, _ = with_horizon_analogs(xau_base, xau_bars, ta_h)
            x_preds, _, _ = predict_from_frozen_entry(
                xau_entry,
                x_names,
                x_mat,
                xau_base["regime_matrix"],
                np.arange(xau_bars.n_bars, dtype=np.int64),
            )
            close_ep_xau = np.asarray(xau_bars.bar_epoch, dtype=np.int64) + tf_sec
            pos_x = np.searchsorted(close_ep_xau, close_ep_abs[v_idx], side="right") - 1
            safe_x = np.where(pos_x >= 0, pos_x, 0)
            fresh_x = (pos_x >= 0) & (
                (close_ep_abs[v_idx] - close_ep_xau[safe_x]) <= max_stale
            )
            xau_lgb_v = np.where(
                fresh_x, x_preds.get(LGBM_QUANTILE, x_preds[REGIME_ENSEMBLE])[1][safe_x], 0.0
            )

        y_val = y_abs[v_idx]
        ok_val = np.isfinite(y_val)
        X_meta = np.column_stack([her_rule_v, her_lgb_v, xau_lgb_v, clk45[v_idx]])
        ov_val = np.asarray(
            [
                advance_trading_time(int(ep), JOINT_HORIZON_MINUTES[horizon])[1]
                for ep in close_ep_abs[v_idx].tolist()
            ],
            dtype=bool,
        )
        m_in = ok_val & ~ov_val
        m_ov = ok_val & ov_val
        w4_in = (
            _solve_l1_meta_weights(X_meta[m_in], y_val[m_in], l2=1.0)
            if np.count_nonzero(m_in) >= 20
            else np.zeros(4, dtype=np.float64)
        )
        w4_ov = (
            _solve_l1_meta_weights(X_meta[m_ov], y_val[m_ov], l2=1.0)
            if np.count_nonzero(m_ov) >= 15
            else w4_in.copy()
        )
        w_bub_in, w_bub_ov = _DEFAULT_BUBBLE_PASS_WEIGHTS.get(horizon, (0.25, 0.0))
        out[horizon] = {
            "feature_names": ["bubble_v2", "herat_rule_zi", "herat_lgb", "xau_lgb", "clock45"],
            "intraday": [round(float(w_bub_in), 4)] + [round(float(v), 4) for v in w4_in],
            "overnight": [round(float(w_bub_ov), 4)] + [round(float(v), 4) for v in w4_ov],
        }
    return out


def load_ta_shadow_bundle(out_dir: Path | str = DEFAULT_TA_SHADOW_DIR) -> dict[str, Any]:
    """Load a frozen TA Shadow bundle from ``out_dir``."""

    path = Path(out_dir) / "ta_shadow_bundle.pkl"
    with open(path, "rb") as handle:
        return pickle.load(handle)



def predict_from_frozen_entry(
    entry: dict[str, Any],
    feature_names: list[str],
    feature_matrix: np.ndarray,
    regime_matrix: np.ndarray,
    eval_idx: np.ndarray,
) -> tuple[dict[str, tuple[np.ndarray, np.ndarray, np.ndarray]], np.ndarray, np.ndarray]:
    """Run every frozen model inside ``entry`` over ``eval_idx`` (no fitting)."""

    eval_idx = np.asarray(eval_idx, dtype=np.int64)
    n_eval = int(eval_idx.shape[0])
    feature_matrix = np.asarray(feature_matrix, dtype=np.float64)
    regime_matrix = np.asarray(regime_matrix, dtype=np.float64)

    hmm_proba = entry["hmm"].filter_proba(regime_matrix)
    hmm_eval = hmm_proba[eval_idx]
    regimes_eval = np.argmax(hmm_eval, axis=1).astype(np.int64)

    ml_col_idx = [feature_names.index(name) for name in entry["ml_col_names"]]
    ml_matrix = np.column_stack(
        [feature_matrix[:, ml_col_idx], hmm_proba]
    ).astype(np.float64)
    Xev = ml_matrix[eval_idx]

    predictions: dict[str, tuple[np.ndarray, np.ndarray, np.ndarray]] = {}
    predictions[ZERO_RETURN] = (
        np.full(n_eval, float(entry["zero_low"])),
        np.zeros(n_eval, dtype=np.float64),
        np.full(n_eval, float(entry["zero_high"])),
    )

    rule_p50 = np.zeros(n_eval, dtype=np.float64)
    rule_col_names = list(entry.get("rule_col_names") or [])
    ridge = entry.get("ridge")
    if ridge is not None and rule_col_names:
        rule_idx = [feature_names.index(name) for name in rule_col_names]
        raw = feature_matrix[eval_idx][:, rule_idx]
        mean = np.asarray(entry["rule_mean"], dtype=np.float64)
        std = np.asarray(entry["rule_std"], dtype=np.float64)
        std = np.where(std < 1e-9, 1.0, std)
        rule_X = (raw - mean) / std
        rule_p50 = np.nan_to_num(
            np.asarray(ridge.predict(rule_X), dtype=np.float64),
            nan=0.0,
            posinf=0.0,
            neginf=0.0,
        )
    predictions[TA_RULE] = (
        rule_p50 + float(entry["rule_low"]),
        rule_p50,
        rule_p50 + float(entry["rule_high"]),
    )

    candidate_centers = [rule_p50]
    candidate_halves = [
        np.full(n_eval, float(entry["rule_high"] - entry["rule_low"]) / 2.0)
    ]

    lgbm_models = list(entry.get("lgbm_models") or [])
    if lgbm_models and len(lgbm_models) == 3:
        quantiles = [
            np.nan_to_num(
                np.asarray(model.predict(Xev), dtype=np.float64),
                nan=0.0,
                posinf=0.0,
                neginf=0.0,
            )
            for model in lgbm_models
        ]
        p10, p50, p90 = _sorted_quantiles(
            quantiles[0], quantiles[1], quantiles[2]
        )
        predictions[LGBM_QUANTILE] = (p10, p50, p90)
        candidate_centers.append(p50)
        candidate_halves.append((p90 - p10) / 2.0)

    weights_raw = entry.get("weights")
    weights = np.asarray(
        [] if weights_raw is None else weights_raw, dtype=np.float64
    )
    if weights.size != len(candidate_centers):
        weights = np.full(len(candidate_centers), 1.0 / len(candidate_centers))
    center = np.zeros(n_eval, dtype=np.float64)
    half = np.zeros(n_eval, dtype=np.float64)
    for weight, cand_center, cand_half in zip(
        weights, candidate_centers, candidate_halves
    ):
        center += weight * cand_center
        half += weight * cand_half
    w_sum = float(np.sum(weights))
    if w_sum > 1e-6:
        half = np.maximum(half / w_sum, 1e-6)
    else:  # pragma: no cover - degenerate frozen weights
        half = np.full(n_eval, max(float(entry["emp_half"]), 1e-6))
    scale = float(entry["conformal_scale"])
    predictions[REGIME_ENSEMBLE] = (
        center - half * scale,
        center,
        center + half * scale,
    )

    cleaned: dict[str, tuple[np.ndarray, np.ndarray, np.ndarray]] = {}
    for name, (p10, p50, p90) in predictions.items():
        low, mid, high = _sorted_quantiles(p10, p50, p90)
        cleaned[name] = (
            np.nan_to_num(low, nan=0.0),
            np.nan_to_num(mid, nan=0.0),
            np.nan_to_num(high, nan=0.0),
        )
    return cleaned, regimes_eval, hmm_eval



def compute_complementary_joint_forecast(
    *,
    horizon: str,
    origin_abshodeh_toman: float,
    origin_parity_toman: float,
    start_bubble_bps: float,
    bubble_pred_change_bps: float,
    crosses_overnight: bool,
    herat_rule_bps: float,
    herat_ens_bps: float,
    xau_rule_bps: float = 0.0,
    xau_ens_bps: float = 0.0,
    herat_regime_name: str = "RANGE_COMPRESSED",
    recent_break: bool = False,
    herat_lgbm_bps: float | None = None,
    xau_lgbm_bps: float = 0.0,
    clock_prior_bps: float = 0.0,
    joint_v2_weights: dict[str, Sequence[float]] | None = None,
) -> dict[str, Any]:
    """Combine the Bubble Shadow forecast with the Herat/XAU TA & clock signals."""

    high_vol = (herat_regime_name == "HIGH_VOL_BEAR") or bool(recent_break)
    b_scale_intraday = 0.5 if high_vol else 1.0

    bubble_only_pred = float(origin_parity_toman) * (
        1.0 + (float(start_bubble_bps) + float(bubble_pred_change_bps)) / 10000.0
    )

    if joint_v2_weights is not None:
        w = (
            joint_v2_weights["overnight"]
            if crosses_overnight
            else joint_v2_weights["intraday"]
        )
        her_lgb = float(herat_ens_bps if herat_lgbm_bps is None else herat_lgbm_bps)
        b_delta_bps = float(w[0]) * float(bubble_pred_change_bps)
        ta_fx_bps = (
            float(w[1]) * float(herat_rule_bps)
            + float(w[2]) * her_lgb
            + float(w[3]) * float(xau_lgbm_bps)
            + float(w[4]) * float(clock_prior_bps)
        )
        joint_ret_bps = b_delta_bps + ta_fx_bps
        joint_pred = float(origin_abshodeh_toman) * math.exp(joint_ret_bps / 10000.0)
        tag = f"{horizon}_{'overnight' if crosses_overnight else 'intraday'}_joint_v2_meta"
    else:
        if horizon == "60m":
            if not crosses_overnight:
                ta_fx_bps = 0.5 * float(herat_rule_bps)
                b_delta_bps = b_scale_intraday * float(bubble_pred_change_bps)
                tag = "60m_intraday_half_herat_rule_plus_gated_bubble"
            else:
                ta_fx_bps = 0.5 * float(herat_ens_bps)
                b_delta_bps = 0.5 * float(bubble_pred_change_bps)
                tag = "60m_overnight_half_herat_ens_plus_half_bubble"
        elif horizon == "240m":
            if not crosses_overnight:
                ta_fx_bps = 1.0 * float(herat_rule_bps)
                b_delta_bps = b_scale_intraday * float(bubble_pred_change_bps)
                tag = "240m_intraday_herat_rule_plus_gated_bubble"
            else:
                ta_fx_bps = 0.25 * float(herat_ens_bps)
                b_delta_bps = 0.25 * float(bubble_pred_change_bps)
                tag = "240m_overnight_shrunk_025"
        else:  # pragma: no cover - defensive generic fallback
            ta_fx_bps = 0.5 * float(herat_ens_bps)
            b_delta_bps = b_scale_intraday * float(bubble_pred_change_bps)
            tag = "generic_half_herat_ens_plus_gated_bubble"

        joint_pred = (
            float(origin_parity_toman)
            * math.exp(ta_fx_bps / 10000.0)
            * (1.0 + (float(start_bubble_bps) + b_delta_bps) / 10000.0)
        )
        joint_ret_bps = 10000.0 * math.log(
            max(joint_pred, 1.0) / max(float(origin_abshodeh_toman), 1.0)
        )

    herat_sig = float(herat_rule_bps) if not crosses_overnight else float(herat_ens_bps)
    bubble_sig = float(bubble_pred_change_bps)
    if abs(bubble_sig) >= 1.0 and abs(herat_sig) >= 1.0 and (
        (bubble_sig > 0.0) == (herat_sig > 0.0)
    ):
        confluence_state = "ALIGNED"
    elif abs(bubble_sig) >= 1.0 and abs(herat_sig) >= 1.0:
        confluence_state = "CONFLICTED"
    else:
        confluence_state = "NEUTRAL"

    if high_vol:
        risk_gate_status = "HIGH_VOL_CAUTION"
    elif crosses_overnight and horizon == "240m":
        risk_gate_status = "OVERNIGHT_CAUTION"
    elif confluence_state == "CONFLICTED":
        risk_gate_status = "CONFLICT_CAUTION"
    elif confluence_state == "ALIGNED":
        risk_gate_status = "HIGH_CONFIDENCE"
    else:
        risk_gate_status = "NORMAL"

    return {
        "horizon": str(horizon),
        "origin_abshodeh_toman": float(origin_abshodeh_toman),
        "origin_parity_toman": float(origin_parity_toman),
        "start_bubble_bps": float(start_bubble_bps),
        "bubble_pred_change_bps": float(bubble_pred_change_bps),
        "crosses_overnight": bool(crosses_overnight),
        "herat_rule_bps": float(herat_rule_bps),
        "herat_ens_bps": float(herat_ens_bps),
        "xau_rule_bps": float(xau_rule_bps),
        "xau_ens_bps": float(xau_ens_bps),
        "herat_regime_name": str(herat_regime_name),
        "regime_fa": REGIME_LABELS_FA.get(str(herat_regime_name), str(herat_regime_name)),
        "recent_break": bool(recent_break),
        "ta_fx_bps": float(ta_fx_bps),
        "gated_bubble_delta_bps": float(b_delta_bps),
        "bubble_only_pred_toman": float(bubble_only_pred),
        "joint_pred_toman": float(joint_pred),
        "joint_pred_ret_bps": float(joint_ret_bps),
        "confluence_state": confluence_state,
        "confluence_fa": CONFLUENCE_LABELS_FA.get(confluence_state, confluence_state),
        "risk_gate_status": risk_gate_status,
        "risk_gate_fa": RISK_GATE_LABELS_FA.get(risk_gate_status, risk_gate_status),
        "combination_tag": tag,
    }



_TA_SHADOW_SCHEMA = """
CREATE TABLE IF NOT EXISTS ta_shadow_runs (
    run_id INTEGER PRIMARY KEY AUTOINCREMENT,
    started_at_utc TEXT,
    finished_at_utc TEXT,
    status TEXT,
    bundle_id TEXT,
    latest_bar_epoch INTEGER,
    inserted_ta_rows INTEGER,
    settled_ta_rows INTEGER,
    inserted_joint_rows INTEGER,
    settled_joint_rows INTEGER,
    message TEXT
);
CREATE TABLE IF NOT EXISTS ta_shadow_predictions (
    asset TEXT NOT NULL,
    timeframe TEXT NOT NULL,
    horizon_bars INTEGER NOT NULL,
    bar_epoch INTEGER NOT NULL,
    bar_close_epoch INTEGER NOT NULL,
    target_epoch INTEGER NOT NULL,
    bundle_id TEXT NOT NULL,
    close_price REAL NOT NULL,
    regime_index INTEGER NOT NULL,
    regime_name TEXT NOT NULL,
    recent_break INTEGER NOT NULL,
    rule_p50_bps REAL NOT NULL,
    lgbm_p50_bps REAL NOT NULL,
    ens_p10_bps REAL NOT NULL,
    ens_p50_bps REAL NOT NULL,
    ens_p90_bps REAL NOT NULL,
    pred_target_price REAL NOT NULL,
    matured_at_utc TEXT,
    matched_bar_epoch INTEGER,
    actual_target_price REAL,
    actual_ret_bps REAL,
    abs_err_bps REAL,
    zero_abs_err_bps REAL,
    dir_hit INTEGER,
    PRIMARY KEY (asset, timeframe, horizon_bars, bar_epoch)
);
CREATE TABLE IF NOT EXISTS joint_shadow_predictions (
    origin_epoch INTEGER NOT NULL,
    horizon TEXT NOT NULL,
    minutes INTEGER NOT NULL,
    target_epoch INTEGER NOT NULL,
    crosses_overnight INTEGER NOT NULL,
    bundle_id TEXT NOT NULL,
    bubble_bundle_id TEXT NOT NULL,
    origin_abshodeh_toman REAL NOT NULL,
    origin_parity_toman REAL NOT NULL,
    start_bubble_bps REAL NOT NULL,
    bubble_pred_change_bps REAL NOT NULL,
    bubble_only_pred_toman REAL NOT NULL,
    ta_tf TEXT NOT NULL,
    ta_h INTEGER NOT NULL,
    ta_bar_close_epoch INTEGER NOT NULL,
    herat_rule_bps REAL NOT NULL,
    herat_ens_bps REAL NOT NULL,
    herat_regime TEXT NOT NULL,
    recent_break INTEGER NOT NULL,
    ta_fx_bps REAL NOT NULL,
    gated_bubble_delta_bps REAL NOT NULL,
    joint_pred_toman REAL NOT NULL,
    joint_pred_ret_bps REAL NOT NULL,
    confluence_state TEXT NOT NULL,
    risk_gate_status TEXT NOT NULL,
    combination_tag TEXT NOT NULL,
    matured_at_utc TEXT,
    matched_target_epoch INTEGER,
    actual_abshodeh_toman REAL,
    actual_parity_toman REAL,
    bubble_err_toman REAL,
    joint_err_toman REAL,
    zero_err_toman REAL,
    bubble_dir_hit INTEGER,
    joint_dir_hit INTEGER,
    PRIMARY KEY (origin_epoch, horizon)
);
"""


def _connect_ledger(ledger_path: Path) -> sqlite3.Connection:
    ledger_path = Path(ledger_path)
    ledger_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(ledger_path), timeout=30.0)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.executescript(_TA_SHADOW_SCHEMA)
    try:
        os.chmod(ledger_path, 0o644)
    except OSError:  # pragma: no cover - best effort on exotic mounts
        pass
    return conn


def init_ta_shadow_ledger(ledger_path: Path) -> None:
    """Create (or open) the isolated TA Shadow SQLite ledger."""

    conn = _connect_ledger(ledger_path)
    conn.commit()
    conn.close()



def _bar_index_for_epoch(bars: AssetBars, bar_epoch: int) -> int | None:
    if bars.n_bars == 0:
        return None
    idx = int(np.searchsorted(bars.bar_epoch, int(bar_epoch)))
    if idx >= bars.n_bars or int(bars.bar_epoch[idx]) != int(bar_epoch):
        return None
    return idx


def _settle_ta_predictions(
    conn: sqlite3.Connection,
    bars_lookup: dict[tuple[str, str], AssetBars],
    *,
    now_utc: str,
) -> int:
    pending = conn.execute(
        """
        SELECT asset, timeframe, horizon_bars, bar_epoch, close_price, ens_p50_bps
        FROM ta_shadow_predictions
        WHERE matured_at_utc IS NULL
        """
    ).fetchall()
    updates: list[tuple[Any, ...]] = []
    for asset, timeframe, horizon, bar_epoch, close_price, ens_p50 in pending:
        bars = bars_lookup.get((str(asset), str(timeframe)))
        if bars is None:
            continue
        idx = _bar_index_for_epoch(bars, int(bar_epoch))
        if idx is None:
            continue
        horizon = int(horizon)
        if idx + horizon >= bars.n_bars:
            continue
        actual_target = float(bars.close[idx + horizon])
        actual_ret = 10000.0 * math.log(
            actual_target / max(float(close_price), 1e-12)
        )
        abs_err = abs(float(ens_p50) - actual_ret)
        zero_err = abs(actual_ret)
        if abs(actual_ret) > 1e-6:
            if abs(float(ens_p50)) > 1e-6:
                dir_hit = 1 if (actual_ret > 0.0) == (float(ens_p50) > 0.0) else 0
            else:
                dir_hit = 0
        else:
            dir_hit = None
        updates.append(
            (
                now_utc,
                int(bars.bar_epoch[idx + horizon]),
                actual_target,
                float(actual_ret),
                float(abs_err),
                float(zero_err),
                dir_hit,
                str(asset),
                str(timeframe),
                horizon,
                int(bar_epoch),
            )
        )
    if not updates:
        return 0
    conn.executemany(
        """
        UPDATE ta_shadow_predictions
        SET matured_at_utc = ?,
            matched_bar_epoch = ?,
            actual_target_price = ?,
            actual_ret_bps = ?,
            abs_err_bps = ?,
            zero_abs_err_bps = ?,
            dir_hit = ?
        WHERE asset = ? AND timeframe = ? AND horizon_bars = ? AND bar_epoch = ?
        """,
        updates,
    )
    return len(updates)


def _insert_ta_rows(conn: sqlite3.Connection, rows: Sequence[tuple[Any, ...]]) -> int:
    if not rows:
        return 0
    before = conn.total_changes
    conn.executemany(
        """
        INSERT OR IGNORE INTO ta_shadow_predictions (
            asset, timeframe, horizon_bars, bar_epoch, bar_close_epoch, target_epoch,
            bundle_id, close_price, regime_index, regime_name, recent_break,
            rule_p50_bps, lgbm_p50_bps, ens_p10_bps, ens_p50_bps, ens_p90_bps,
            pred_target_price
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        rows,
    )
    return int(conn.total_changes - before)



def _aggregate_joint(rows: Sequence[tuple[Any, ...]]) -> dict[str, Any]:
    """Aggregate settled joint rows into Toman MAE / skill / direction metrics."""

    bubble_errs = [abs(float(row[0])) for row in rows if row[0] is not None]
    joint_errs = [abs(float(row[1])) for row in rows if row[1] is not None]
    zero_errs = [abs(float(row[2])) for row in rows if row[2] is not None]
    bubble_hits = [int(row[3]) for row in rows if row[3] is not None]
    joint_hits = [int(row[4]) for row in rows if row[4] is not None]
    n = min(len(bubble_errs), len(joint_errs), len(zero_errs))
    if n <= 0:
        return {
            "n": 0,
            "bubble_mae_toman": None,
            "joint_mae_toman": None,
            "zero_mae_toman": None,
            "bubble_skill_pct": None,
            "joint_skill_pct": None,
            "bubble_dir_acc": None,
            "joint_dir_acc": None,
        }
    bubble_mae = sum(bubble_errs) / n
    joint_mae = sum(joint_errs) / n
    zero_mae = sum(zero_errs) / n
    return {
        "n": n,
        "bubble_mae_toman": float(bubble_mae),
        "joint_mae_toman": float(joint_mae),
        "zero_mae_toman": float(zero_mae),
        "bubble_skill_pct": (
            100.0 * (1.0 - bubble_mae / zero_mae) if zero_mae > 0.0 else None
        ),
        "joint_skill_pct": (
            100.0 * (1.0 - joint_mae / zero_mae) if zero_mae > 0.0 else None
        ),
        "bubble_dir_acc": (
            float(sum(bubble_hits) / len(bubble_hits)) if bubble_hits else None
        ),
        "joint_dir_acc": (
            float(sum(joint_hits) / len(joint_hits)) if joint_hits else None
        ),
    }


def _build_joint_scoreboard(
    conn: sqlite3.Connection, *, now_epoch: int
) -> dict[str, Any]:
    windows: dict[str, Any] = {}
    for label, hours in (("48h", 48), ("7d", 7 * 24)):
        cutoff = int(now_epoch) - hours * 3600
        rows = conn.execute(
            """
            SELECT bubble_err_toman, joint_err_toman, zero_err_toman,
                   bubble_dir_hit, joint_dir_hit, horizon, crosses_overnight
            FROM joint_shadow_predictions
            WHERE matured_at_utc IS NOT NULL AND target_epoch >= ?
            """,
            (cutoff,),
        ).fetchall()
        by_horizon: dict[str, Any] = {}
        for horizon in ("60m", "240m"):
            horizon_rows = [row for row in rows if str(row[5]) == horizon]
            intraday = [row for row in horizon_rows if int(row[6]) == 0]
            by_horizon[horizon] = {
                "all": _aggregate_joint(horizon_rows),
                "intraday": _aggregate_joint(intraday),
            }
        windows[label] = {
            "hours": hours,
            "horizons": by_horizon,
            "all": {
                "all": _aggregate_joint(rows),
                "intraday": _aggregate_joint(
                    [row for row in rows if int(row[6]) == 0]
                ),
            },
        }
    return {"generated_at_epoch": int(now_epoch), "windows": windows}



def _load_bubble_ledger_data(
    bubble_ledger_path: Path, *, lookback_hours: int
) -> dict[str, Any]:
    """Read the pre-maturity Bubble rows, price grid, and matured outcomes."""

    conn = _open_readonly_sqlite(Path(bubble_ledger_path))
    try:
        now_row = conn.execute(
            "SELECT MAX(bar_end_epoch) FROM shadow_predictions"
        ).fetchone()
        now_max = int(now_row[0]) if now_row and now_row[0] is not None else None
        if now_max is None:
            return {
                "now_max": None,
                "rows": [],
                "prices": {},
                "matured": {},
            }
        rows = conn.execute(
            """
            SELECT bar_end_epoch, horizon, target_epoch, crosses_overnight,
                   start_bubble_bps, parity_price_toman, abshodeh_price_toman,
                   pred_change_bps, bundle_id
            FROM shadow_predictions
            WHERE is_pre_maturity = 1
              AND model = 'regime_ensemble_v2'
              AND horizon IN ('60m', '240m')
              AND bar_end_epoch >= ?
            ORDER BY bar_end_epoch ASC
            """,
            (now_max - int(lookback_hours) * 3600,),
        ).fetchall()
        price_rows = conn.execute(
            """
            SELECT bar_end_epoch, abshodeh_price_toman, parity_price_toman
            FROM shadow_predictions
            WHERE bar_end_epoch >= ?
            GROUP BY bar_end_epoch
            """,
            (now_max - 12 * 86_400,),
        ).fetchall()
        matured_rows = conn.execute(
            """
            SELECT bar_end_epoch, horizon, matched_bar_epoch, actual_final_bps
            FROM shadow_predictions
            WHERE matured_at_utc IS NOT NULL
              AND horizon IN ('60m', '240m')
            """
        ).fetchall()
    finally:
        conn.close()
    prices = {
        int(row[0]): (float(row[1]), float(row[2]))
        for row in price_rows
        if row[1] is not None and row[2] is not None
    }
    matured: dict[tuple[int, str], tuple[int | None, float | None]] = {}
    for row in matured_rows:
        matured[(int(row[0]), str(row[1]))] = (
            int(row[2]) if row[2] is not None else None,
            float(row[3]) if row[3] is not None else None,
        )
    return {
        "now_max": now_max,
        "rows": rows,
        "prices": prices,
        "matured": matured,
    }


def _abshodeh_clock_candidates(
    bars: AssetBars | None,
    ta_tf: str,
    ta_h: int,
    *,
    min_close_epoch: int,
) -> list[dict[str, Any]]:
    """Build strictly causal 45d Tehran clock-hour priors aligned to OHLCV closes."""

    if bars is None or bars.n_bars == 0:
        return []
    from core.market_intelligence.bubble_ta_finetune_v2 import (
        compute_causal_clock_prior,
    )

    tf_sec = int(TIMEFRAME_SECONDS[ta_tf])
    n_abs = int(bars.n_bars)
    close_ep = np.asarray(bars.bar_epoch, dtype=np.int64) + tf_sec
    y_abs = forward_return_bps(bars.close, ta_h)
    idx_ar = np.arange(n_abs, dtype=np.int64)
    mat_ep = np.where(
        idx_ar + int(ta_h) < n_abs,
        bars.bar_epoch[np.minimum(idx_ar + int(ta_h), n_abs - 1)] + tf_sec,
        -1,
    )
    clk45 = compute_causal_clock_prior(
        close_ep, y_abs, mat_ep, half_life_days=45.0, prior_weight=12.0
    )
    out: list[dict[str, Any]] = []
    for i in range(n_abs):
        ep = int(close_ep[i])
        if ep >= int(min_close_epoch):
            out.append({"bar_close_epoch": ep, "clock_prior_bps": float(clk45[i])})
    return out


def _find_ta_signal(
    candidates: Sequence[dict[str, Any]],
    origin_epoch: int,
    *,
    max_stale: int,
) -> dict[str, Any] | None:
    """Newest TA prediction whose bar *closed* at or before the bubble origin."""

    best: dict[str, Any] | None = None
    for candidate in candidates:
        close_epoch = int(candidate["bar_close_epoch"])
        if close_epoch > int(origin_epoch):
            continue
        if int(origin_epoch) - close_epoch > int(max_stale):
            continue
        if best is None or close_epoch > int(best["bar_close_epoch"]):
            best = candidate
    return best



def _insert_joint_rows(conn: sqlite3.Connection, rows: Sequence[tuple[Any, ...]]) -> int:
    if not rows:
        return 0
    before = conn.total_changes
    conn.executemany(
        """
        INSERT OR IGNORE INTO joint_shadow_predictions (
            origin_epoch, horizon, minutes, target_epoch, crosses_overnight,
            bundle_id, bubble_bundle_id, origin_abshodeh_toman, origin_parity_toman,
            start_bubble_bps, bubble_pred_change_bps, bubble_only_pred_toman,
            ta_tf, ta_h, ta_bar_close_epoch, herat_rule_bps, herat_ens_bps,
            herat_regime, recent_break, ta_fx_bps, gated_bubble_delta_bps,
            joint_pred_toman, joint_pred_ret_bps, confluence_state,
            risk_gate_status, combination_tag
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?,
                  ?, ?, ?, ?, ?)
        """,
        rows,
    )
    return int(conn.total_changes - before)


def _dir_hit(pred_change: float, actual_change: float) -> int | None:
    if abs(actual_change) <= 1e-6:
        return None
    if abs(pred_change) <= 1e-6:
        return 0
    return 1 if (pred_change > 0.0) == (actual_change > 0.0) else 0


def _settle_joint_predictions(
    conn: sqlite3.Connection,
    matured: dict[tuple[int, str], tuple[int | None, float | None]],
    prices: dict[int, tuple[float, float]],
    *,
    now_utc: str,
) -> int:
    pending = conn.execute(
        """
        SELECT origin_epoch, horizon, target_epoch, origin_abshodeh_toman,
               bubble_only_pred_toman, joint_pred_toman
        FROM joint_shadow_predictions
        WHERE matured_at_utc IS NULL
        """
    ).fetchall()
    updates: list[tuple[Any, ...]] = []
    for origin, horizon, target, origin_absh, bubble_pred, joint_pred in pending:
        matched_epoch: int | None = None
        lookup: tuple[float, float] | None = None
        record = matured.get((int(origin), str(horizon)))
        if record is not None and record[0] is not None:
            matched_epoch = int(record[0])
            lookup = prices.get(int(record[0]))
        if lookup is None:
            lookup = prices.get(int(target))
            if lookup is not None:
                matched_epoch = int(target)
        if lookup is None:
            continue
        actual_absh, actual_parity = lookup
        bubble_err = actual_absh - float(bubble_pred)
        joint_err = actual_absh - float(joint_pred)
        zero_err = actual_absh - float(origin_absh)
        actual_change = actual_absh - float(origin_absh)
        bubble_dir = _dir_hit(float(bubble_pred) - float(origin_absh), actual_change)
        joint_dir = _dir_hit(float(joint_pred) - float(origin_absh), actual_change)
        updates.append(
            (
                now_utc,
                matched_epoch,
                float(actual_absh),
                float(actual_parity),
                float(bubble_err),
                float(joint_err),
                float(zero_err),
                bubble_dir,
                joint_dir,
                int(origin),
                str(horizon),
            )
        )
    if not updates:
        return 0
    conn.executemany(
        """
        UPDATE joint_shadow_predictions
        SET matured_at_utc = ?,
            matched_target_epoch = ?,
            actual_abshodeh_toman = ?,
            actual_parity_toman = ?,
            bubble_err_toman = ?,
            joint_err_toman = ?,
            zero_err_toman = ?,
            bubble_dir_hit = ?,
            joint_dir_hit = ?
        WHERE origin_epoch = ? AND horizon = ?
        """,
        updates,
    )
    return len(updates)



def _snapshot_forecast_payload(
    bars: AssetBars, horizon: int, ret_p10: float, ret_p50: float, ret_p90: float
) -> dict[str, Any]:
    close = float(bars.close[-1])
    return {
        "horizon_bars": int(horizon),
        "ret_p10_bps": float(ret_p10),
        "ret_p50_bps": float(ret_p50),
        "ret_p90_bps": float(ret_p90),
        "target_price": close * math.exp(float(ret_p50) / 10000.0),
        "direction": "UP" if ret_p50 > 1.0 else ("DOWN" if ret_p50 < -1.0 else "FLAT"),
    }


def _build_asset_snapshot(
    asset: str,
    timeframe: str,
    bars: AssetBars,
    base: dict[str, Any],
    hmm_proba: np.ndarray,
    forecasts: dict[str, Any],
) -> dict[str, Any]:
    structure_meta = base["structure_meta"]
    ta_names = base["ta_names"]
    ta_matrix = base["ta_matrix"]
    regime_index = int(np.argmax(hmm_proba[-1])) if hmm_proba.shape[0] else 1
    regime_name = REGIME_NAMES[regime_index]
    rsi_value = float(ta_matrix[-1, ta_names.index("rsi_14")]) if bars.n_bars else 0.0
    return {
        "asset": asset,
        "timeframe": timeframe,
        "timestamp": int(bars.bar_epoch[-1]),
        "latest_close": float(bars.close[-1]),
        "n_bars": int(bars.n_bars),
        "regime": regime_name,
        "regime_index": regime_index,
        "regime_fa": REGIME_LABELS_FA.get(regime_name, regime_name),
        "regime_probabilities": {
            name: float(hmm_proba[-1, index])
            for index, name in enumerate(REGIME_NAMES)
        }
        if hmm_proba.shape[0]
        else {},
        "bars_since_ruptures_break": float(base["break_features"][-1, 0]),
        "recent_ruptures_break": bool(base["break_features"][-1, 1] > 0.0),
        "support_zones": [
            _zone_to_dict(zone) for zone in structure_meta["support_zones"]
        ][:3],
        "resistance_zones": [
            _zone_to_dict(zone) for zone in structure_meta["resistance_zones"]
        ][:3],
        "last_bos": float(structure_meta["last_bos"]),
        "last_choch": float(structure_meta["last_choch"]),
        "trend_state": int(structure_meta["trend_state"]),
        "rsi_14": rsi_value,
        "tri_asset_alignment_score": float(
            base["tri_meta"].get("alignment_score", 0.0) or 0.0
        ),
        "bubble_bps": base["tri_meta"].get("bubble_bps"),
        "parity_toman": base["tri_meta"].get("parity_toman"),
        "forecasts": forecasts,
    }


def _joint_latest_payload(
    row: Sequence[Any], forecast: dict[str, Any], signal: dict[str, Any]
) -> dict[str, Any]:
    origin, horizon, minutes, target = row[0], row[1], row[2], row[3]
    return {
        "horizon": str(horizon),
        "minutes": int(minutes),
        "origin_epoch": int(origin),
        "target_epoch": int(target),
        "crosses_overnight": bool(row[4]),
        "origin_abshodeh_toman": float(row[7]),
        "origin_parity_toman": float(row[8]),
        "start_bubble_bps": float(row[9]),
        "bubble_pred_change_bps": float(row[10]),
        "bubble_only_pred_toman": float(forecast["bubble_only_pred_toman"]),
        "joint_pred_toman": float(forecast["joint_pred_toman"]),
        "joint_pred_ret_bps": float(forecast["joint_pred_ret_bps"]),
        "ta_fx_bps": float(forecast["ta_fx_bps"]),
        "gated_bubble_delta_bps": float(forecast["gated_bubble_delta_bps"]),
        "herat_rule_bps": float(signal["rule_p50_bps"]),
        "herat_ens_bps": float(signal["ens_p50_bps"]),
        "herat_regime": str(signal["regime_name"]),
        "herat_regime_fa": REGIME_LABELS_FA.get(
            str(signal["regime_name"]), str(signal["regime_name"])
        ),
        "recent_break": bool(signal["recent_break"]),
        "ta_tf": str(row[12]),
        "ta_h": int(row[13]),
        "ta_bar_close_epoch": int(row[14]),
        "confluence_state": str(forecast["confluence_state"]),
        "confluence_fa": str(forecast["confluence_fa"]),
        "risk_gate_status": str(forecast["risk_gate_status"]),
        "risk_gate_fa": str(forecast["risk_gate_fa"]),
        "combination_tag": str(forecast["combination_tag"]),
    }



def run_ta_shadow_tick(
    db_path: Path | str = DEFAULT_OHLCV_DB,
    out_dir: Path | str = DEFAULT_TA_SHADOW_DIR,
    *,
    bubble_ledger_path: Path | str | None = None,
    lookback_hours: int = 72,
    n_jobs: int = 8,
    seed: int = 0,
    now_epoch: int | None = None,
    bundle: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Run one idempotent live TA Shadow tick and settle matured outcomes."""

    started_iso = _utc_now_iso()
    out_path = Path(out_dir)
    out_path.mkdir(parents=True, exist_ok=True)
    bundle_file = out_path / "ta_shadow_bundle.pkl"
    if bundle is None:
        if bundle_file.exists():
            bundle = load_ta_shadow_bundle(out_path)
        else:
            bundle = train_ta_shadow_bundle(
                db_path, out_path, n_jobs=n_jobs, seed=seed, save=True
            )
    bundle_id = str(bundle["bundle_id"])

    timeframes = sorted({spec[0] for spec in SHADOW_SPECS})
    bars_by_tf: dict[str, dict[str, AssetBars]] = {}
    for timeframe in timeframes:
        bars_by_tf[timeframe] = {
            asset: load_asset_bars(db_path, timeframe, asset) for asset in ALL_ASSETS
        }
    latest_by_tf = {
        timeframe: max(
            (int(bars.bar_epoch[-1]) for bars in mapping.values() if bars.n_bars),
            default=0,
        )
        for timeframe, mapping in bars_by_tf.items()
    }
    latest_epoch = max(latest_by_tf.values(), default=0)
    now_ep = int(now_epoch) if now_epoch is not None else latest_epoch

    conn = _connect_ledger(out_path / "ta_shadow_ledger.sqlite3")
    base_cache: dict[tuple[str, str], dict[str, Any]] = {}
    tf_forecasts: dict[str, dict[str, Any]] = {}
    ta_signal_candidates: dict[tuple[str, int], list[dict[str, Any]]] = {}
    xau_signal_candidates: dict[tuple[str, int], list[dict[str, Any]]] = {}
    inserted_ta_rows = 0
    try:
        for timeframe, horizon in SHADOW_SPECS:
            bars_by_asset = bars_by_tf[timeframe]
            tf_sec = int(TIMEFRAME_SECONDS[timeframe])
            cutoff_epoch = latest_by_tf[timeframe] - int(lookback_hours) * 3600
            for asset in SHADOW_ASSETS:
                key = f"{asset}|{timeframe}|H{horizon}"
                entry = bundle["entries"].get(key)
                bars = bars_by_asset.get(asset)
                if entry is None or bars is None or bars.n_bars == 0:
                    continue
                cache_key = (asset, timeframe)
                base = base_cache.get(cache_key)
                if base is None:
                    base = assemble_asset_base(asset, timeframe, bars, bars_by_asset)
                    base_cache[cache_key] = base
                names, matrix, _latest = with_horizon_analogs(base, bars, horizon)
                regime_matrix = base["regime_matrix"]
                eval_idx = np.where((bars.bar_epoch + tf_sec) >= cutoff_epoch)[0]
                if eval_idx.size == 0:
                    continue
                predictions, regimes, _hmm_eval = predict_from_frozen_entry(
                    entry, names, matrix, regime_matrix, eval_idx
                )
                ens_p10, ens_p50, ens_p90 = predictions[REGIME_ENSEMBLE]
                rule_p50 = predictions[TA_RULE][1]
                lgbm_p50 = predictions.get(
                    LGBM_QUANTILE, (np.zeros_like(ens_p50),) * 3
                )[1]
                n_bars = bars.n_bars

                rows: list[tuple[Any, ...]] = []
                for position, idx_raw in enumerate(eval_idx):
                    idx = int(idx_raw)
                    if idx + horizon < n_bars:
                        target_epoch = int(bars.bar_epoch[idx + horizon]) + tf_sec
                    else:
                        target_epoch = (
                            int(bars.bar_epoch[idx]) + (horizon + 1) * tf_sec
                        )
                    close_price = float(bars.close[idx])
                    regime_index = int(regimes[position])
                    pred_target = close_price * math.exp(
                        float(ens_p50[position]) / 10000.0
                    )
                    rows.append(
                        (
                            asset,
                            timeframe,
                            int(horizon),
                            int(bars.bar_epoch[idx]),
                            int(bars.bar_epoch[idx]) + tf_sec,
                            int(target_epoch),
                            bundle_id,
                            close_price,
                            regime_index,
                            REGIME_NAMES[regime_index],
                            1
                            if float(base["break_features"][idx, 1]) > 0.0
                            else 0,
                            float(rule_p50[position]),
                            float(lgbm_p50[position]),
                            float(ens_p10[position]),
                            float(ens_p50[position]),
                            float(ens_p90[position]),
                            float(pred_target),
                        )
                    )
                inserted_ta_rows += _insert_ta_rows(conn, rows)
                if asset in ("HERAT_PAPER_TOMORROW", "XAUUSD"):
                    target_cands = (
                        ta_signal_candidates
                        if asset == "HERAT_PAPER_TOMORROW"
                        else xau_signal_candidates
                    )
                    bucket = target_cands.setdefault((timeframe, int(horizon)), [])
                    for position, idx_raw in enumerate(eval_idx):
                        idx = int(idx_raw)
                        bucket.append(
                            {
                                "bar_epoch": int(bars.bar_epoch[idx]),
                                "bar_close_epoch": int(bars.bar_epoch[idx]) + tf_sec,
                                "rule_p50_bps": float(rule_p50[position]),
                                "lgbm_p50_bps": float(lgbm_p50[position]),
                                "ens_p50_bps": float(ens_p50[position]),
                                "regime_name": REGIME_NAMES[int(regimes[position])],
                                "recent_break": bool(
                                    float(base["break_features"][idx, 1]) > 0.0
                                ),
                            }
                        )
                tf_forecasts.setdefault(f"{asset}|{timeframe}", {})[
                    f"H{horizon}"
                ] = _snapshot_forecast_payload(
                    bars,
                    horizon,
                    float(ens_p10[-1]),
                    float(ens_p50[-1]),
                    float(ens_p90[-1]),
                )
        conn.commit()
        settled_ta_rows = _settle_ta_predictions(
            conn,
            {
                (asset, timeframe): bars
                for timeframe, mapping in bars_by_tf.items()
                for asset, bars in mapping.items()
            },
            now_utc=_utc_now_iso(),
        )
        conn.commit()


        inserted_joint_rows = 0
        settled_joint_rows = 0
        joint_latest: dict[str, dict[str, Any]] = {}
        bubble_path = (
            Path(bubble_ledger_path)
            if bubble_ledger_path is not None
            else DEFAULT_BUBBLE_SHADOW_LEDGER
        )
        if bubble_path.exists():
            bubble = _load_bubble_ledger_data(
                bubble_path, lookback_hours=lookback_hours
            )
            clock_candidates: dict[tuple[str, int], list[dict[str, Any]]] = {}
            for ta_tf, ta_h in JOINT_HORIZON_PAIRS.values():
                max_stale = 7200 if ta_tf == "15m" else 14400
                min_ep = latest_by_tf.get(ta_tf, 0) - int(lookback_hours) * 3600 - max_stale
                clock_candidates[(ta_tf, int(ta_h))] = _abshodeh_clock_candidates(
                    bars_by_tf.get(ta_tf, {}).get("ABSHODEH_PAPER_TOMORROW"),
                    ta_tf,
                    int(ta_h),
                    min_close_epoch=min_ep,
                )
            v2_weights_map = bundle.get("joint_v2_meta_weights") or {}
            joint_rows: list[tuple[Any, ...]] = []
            for row in bubble["rows"]:
                origin = int(row[0])
                horizon = str(row[1])
                pair = JOINT_HORIZON_PAIRS.get(horizon)
                if pair is None:  # pragma: no cover - defensive
                    continue
                ta_tf, ta_h = pair
                max_stale = 7200 if ta_tf == "15m" else 14400
                signal = _find_ta_signal(
                    ta_signal_candidates.get((ta_tf, int(ta_h)), []),
                    origin,
                    max_stale=max_stale,
                )
                if signal is None:
                    continue
                xau_sig = _find_ta_signal(
                    xau_signal_candidates.get((ta_tf, int(ta_h)), []),
                    origin,
                    max_stale=max_stale,
                )
                clk_sig = _find_ta_signal(
                    clock_candidates.get((ta_tf, int(ta_h)), []),
                    origin,
                    max_stale=max_stale,
                )
                forecast = compute_complementary_joint_forecast(
                    horizon=horizon,
                    origin_abshodeh_toman=float(row[6]),
                    origin_parity_toman=float(row[5]),
                    start_bubble_bps=float(row[4]),
                    bubble_pred_change_bps=float(row[7]),
                    crosses_overnight=bool(row[3]),
                    herat_rule_bps=float(signal["rule_p50_bps"]),
                    herat_ens_bps=float(signal["ens_p50_bps"]),
                    xau_rule_bps=float(xau_sig["rule_p50_bps"]) if xau_sig else 0.0,
                    xau_ens_bps=float(xau_sig["ens_p50_bps"]) if xau_sig else 0.0,
                    herat_regime_name=str(signal["regime_name"]),
                    recent_break=bool(signal["recent_break"]),
                    herat_lgbm_bps=float(signal["lgbm_p50_bps"]),
                    xau_lgbm_bps=float(xau_sig["lgbm_p50_bps"]) if xau_sig else 0.0,
                    clock_prior_bps=float(clk_sig["clock_prior_bps"]) if clk_sig else 0.0,
                    joint_v2_weights=v2_weights_map.get(horizon),
                )
                minutes = JOINT_HORIZON_MINUTES[horizon]
                joint_row = (
                    origin,
                    horizon,
                    int(minutes),
                    int(row[2]),
                    1 if row[3] else 0,
                    bundle_id,
                    str(row[8] or ""),
                    float(row[6]),
                    float(row[5]),
                    float(row[4]),
                    float(row[7]),
                    float(forecast["bubble_only_pred_toman"]),
                    ta_tf,
                    int(ta_h),
                    int(signal["bar_close_epoch"]),
                    float(signal["rule_p50_bps"]),
                    float(signal["ens_p50_bps"]),
                    str(signal["regime_name"]),
                    1 if signal["recent_break"] else 0,
                    float(forecast["ta_fx_bps"]),
                    float(forecast["gated_bubble_delta_bps"]),
                    float(forecast["joint_pred_toman"]),
                    float(forecast["joint_pred_ret_bps"]),
                    str(forecast["confluence_state"]),
                    str(forecast["risk_gate_status"]),
                    str(forecast["combination_tag"]),
                )
                joint_rows.append(joint_row)
                payload = _joint_latest_payload(joint_row, forecast, signal)
                existing = joint_latest.get(horizon)
                if existing is None or payload["origin_epoch"] >= existing["origin_epoch"]:
                    joint_latest[horizon] = payload
            inserted_joint_rows = _insert_joint_rows(conn, joint_rows)
            conn.commit()
            settled_joint_rows = _settle_joint_predictions(
                conn, bubble["matured"], bubble["prices"], now_utc=_utc_now_iso()
            )
            conn.commit()


        snapshots: dict[str, Any] = {}
        for cache_key, base in base_cache.items():
            asset, timeframe = cache_key
            bars = bars_by_tf.get(timeframe, {}).get(asset)
            if bars is None or bars.n_bars == 0:
                continue
            entry: dict[str, Any] | None = None
            for horizon in (4, 16, 12):
                candidate = bundle["entries"].get(f"{asset}|{timeframe}|H{horizon}")
                if candidate is not None:
                    entry = candidate
                    break
            if entry is None:
                continue
            hmm_proba = entry["hmm"].filter_proba(base["regime_matrix"])
            key = f"{asset}|{timeframe}"
            snapshots[key] = _build_asset_snapshot(
                asset, timeframe, bars, base, hmm_proba, tf_forecasts.get(key, {})
            )

        scoreboard = _build_joint_scoreboard(conn, now_epoch=now_ep)
        snapshot_doc = {
            "bundle_id": bundle_id,
            "generated_at_utc": _utc_now_iso(),
            "generated_at_epoch": int(now_ep),
            "db_path": str(db_path),
            "assets": snapshots,
            "joint_latest": [
                joint_latest[horizon]
                for horizon in ("60m", "240m")
                if horizon in joint_latest
            ],
        }
        _atomic_write_json(
            out_path / "ta_shadow_latest_snapshot.json", snapshot_doc, mode=0o644
        )
        _atomic_write_json(
            out_path / "ta_shadow_scoreboard.json", scoreboard, mode=0o644
        )
        _atomic_write_text(
            out_path / "ta_shadow_scoreboard.md",
            _render_scoreboard_md(scoreboard, snapshot_doc),
            mode=0o644,
        )

        finished_iso = _utc_now_iso()
        conn.execute(
            """
            INSERT INTO ta_shadow_runs (
                started_at_utc, finished_at_utc, status, bundle_id,
                latest_bar_epoch, inserted_ta_rows, settled_ta_rows,
                inserted_joint_rows, settled_joint_rows, message
            ) VALUES (?, ?, 'OK', ?, ?, ?, ?, ?, ?, '')
            """,
            (
                started_iso,
                finished_iso,
                bundle_id,
                int(latest_epoch),
                int(inserted_ta_rows),
                int(settled_ta_rows),
                int(inserted_joint_rows),
                int(settled_joint_rows),
            ),
        )
        conn.commit()
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        conn.commit()
    finally:
        conn.close()

    return {
        "status": "OK",
        "bundle_id": bundle_id,
        "latest_bar_epoch": int(latest_epoch),
        "inserted_ta_rows": int(inserted_ta_rows),
        "settled_ta_rows": int(settled_ta_rows),
        "inserted_joint_rows": int(inserted_joint_rows),
        "settled_joint_rows": int(settled_joint_rows),
        "snapshot_path": str(out_path / "ta_shadow_latest_snapshot.json"),
        "scoreboard_path": str(out_path / "ta_shadow_scoreboard.json"),
        "ledger_path": str(out_path / "ta_shadow_ledger.sqlite3"),
    }


def _render_scoreboard_md(
    scoreboard: dict[str, Any], snapshot: dict[str, Any]
) -> str:
    lines: list[str] = [
        "# TA Lab Shadow · Bubble + TA Joint Scoreboard",
        "",
        f"Bundle: `{snapshot.get('bundle_id', '')}`",
        f"Generated (epoch): `{scoreboard.get('generated_at_epoch')}`",
        "",
        "| Window | Horizon | Slice | n | Bubble MAE (T) | Joint MAE (T) | Zero MAE (T) | Bubble Skill % | Joint Skill % | Bubble Dir | Joint Dir |",
        "| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |",
    ]
    for window_label, window in (scoreboard.get("windows") or {}).items():
        slices: list[tuple[str, str, dict[str, Any]]] = []
        for horizon, payload in (window.get("horizons") or {}).items():
            slices.append((horizon, "all", payload.get("all", {})))
            slices.append((horizon, "intraday", payload.get("intraday", {})))
        whole = window.get("all") or {}
        slices.append(("all", "all", whole.get("all", {})))
        slices.append(("all", "intraday", whole.get("intraday", {})))
        for horizon, slice_name, metrics in slices:
            lines.append(
                "| {window} | {horizon} | {slice} | {n} | {bmae} | {jmae} | {zmae} | "
                "{bskill} | {jskill} | {bdir} | {jdir} |".format(
                    window=window_label,
                    horizon=horizon,
                    slice=slice_name,
                    n=metrics.get("n", 0),
                    bmae=_format_metric(metrics.get("bubble_mae_toman")),
                    jmae=_format_metric(metrics.get("joint_mae_toman")),
                    zmae=_format_metric(metrics.get("zero_mae_toman")),
                    bskill=_format_metric(metrics.get("bubble_skill_pct")),
                    jskill=_format_metric(metrics.get("joint_skill_pct")),
                    bdir=_format_metric(metrics.get("bubble_dir_acc")),
                    jdir=_format_metric(metrics.get("joint_dir_acc")),
                )
            )
    lines.append("")
    return "\n".join(lines)


def _format_metric(value: Any, digits: int = 2) -> str:
    if value is None:
        return "n/a"
    try:
        return f"{float(value):.{digits}f}"
    except (TypeError, ValueError):
        return "n/a"



_REPLAY_STRATEGIES: tuple[str, ...] = (
    "zero_change",
    "bubble_only",
    "ta_abshodeh_only",
    "complementary_joint",
)


def _read_replay_rows(replay_csv: Path) -> list[dict[str, Any]]:
    raw_rows: list[dict[str, Any]] = []
    bar_lookup: dict[int, tuple[float, float]] = {}
    with open(Path(replay_csv), newline="", encoding="utf-8") as handle:
        reader = csv.DictReader(handle)
        for raw in reader:
            if not raw:
                continue
            cleaned = {str(key).strip(): value for key, value in raw.items() if key}
            origin_raw = cleaned.get("bar_end_epoch") or cleaned.get("origin_epoch")
            if origin_raw in (None, ""):
                continue
            try:
                origin_ep = int(float(origin_raw))
            except (TypeError, ValueError):
                continue
            raw_rows.append((origin_ep, cleaned))
            abs_raw = cleaned.get("abshodeh_toman") or cleaned.get("abshodeh_price_toman")
            par_raw = cleaned.get("parity_toman") or cleaned.get("parity_price_toman")
            try:
                if abs_raw not in (None, "") and par_raw not in (None, ""):
                    bar_lookup[origin_ep] = (float(abs_raw), float(par_raw))
            except (TypeError, ValueError):
                continue

    rows: list[dict[str, Any]] = []
    for origin_ep, cleaned in raw_rows:
        horizon = str(cleaned.get("horizon") or "").strip()
        if horizon not in JOINT_HORIZON_PAIRS:
            continue
        crosses_ov = str(
            cleaned.get("crosses_overnight") or cleaned.get("overnight") or "0"
        ).strip() in {"1", "true", "True", "yes"}
        try:
            abs_price = float(
                cleaned.get("abshodeh_toman")
                or cleaned.get("abshodeh_price_toman")
                or 0.0
            )
            par_price = float(
                cleaned.get("parity_toman")
                or cleaned.get("parity_price_toman")
                or 0.0
            )
            start_bubble = float(cleaned.get("start_bubble_bps") or 0.0)
            pred_change = float(
                cleaned.get("new_ensemble_pred_bps")
                or cleaned.get("pred_change_bps")
                or 0.0
            )
            actual_raw = (
                cleaned.get("actual_abshodeh_toman")
                or cleaned.get("actual_abshodeh")
                or cleaned.get("actual_target_toman")
            )
            if actual_raw not in (None, ""):
                actual_absh = float(actual_raw)
                target_ep = int(float(cleaned.get("target_epoch") or origin_ep))
            else:
                target_ep, _ = advance_trading_time(
                    origin_ep, JOINT_HORIZON_MINUTES[horizon]
                )
                target_obs = bar_lookup.get(int(target_ep))
                if target_obs is None:
                    continue
                actual_absh = float(target_obs[0])
        except (TypeError, ValueError):
            continue
        if abs_price <= 0.0 or par_price <= 0.0 or actual_absh <= 0.0:
            continue
        rows.append(
            {
                "origin_epoch": int(origin_ep),
                "horizon": horizon,
                "target_epoch": int(target_ep),
                "crosses_overnight": crosses_ov,
                "start_bubble_bps": start_bubble,
                "parity_price_toman": par_price,
                "abshodeh_price_toman": abs_price,
                "pred_change_bps": pred_change,
                "actual_abshodeh_toman": actual_absh,
            }
        )
    return rows


def _replay_slice(records: Sequence[dict[str, Any]]) -> dict[str, Any]:
    n = len(records)
    result: dict[str, Any] = {"n": n}
    if n == 0:
        for strategy in _REPLAY_STRATEGIES:
            result[strategy] = {
                "n": 0,
                "mae_toman": 0.0,
                "skill_pct": 0.0,
                "dir_acc": 0.0,
            }
        return result
    zero_mae = sum(
        abs(float(record["zero_change"]) - float(record["actual_abshodeh_toman"]))
        for record in records
    ) / n
    for strategy in _REPLAY_STRATEGIES:
        errors = [
            abs(float(record[strategy]) - float(record["actual_abshodeh_toman"]))
            for record in records
        ]
        mae = sum(errors) / n
        hits: list[int] = []
        for record in records:
            actual_change = float(record["actual_abshodeh_toman"]) - float(
                record["origin_abshodeh_toman"]
            )
            pred_change = float(record[strategy]) - float(
                record["origin_abshodeh_toman"]
            )
            hit = _dir_hit(pred_change, actual_change)
            if hit is not None:
                hits.append(hit)
        result[strategy] = {
            "n": n,
            "mae_toman": float(mae),
            "skill_pct": float(100.0 * (1.0 - mae / zero_mae))
            if zero_mae > 0.0
            else 0.0,
            "dir_acc": float(sum(hits) / len(hits)) if hits else 0.0,
        }
    return result



def run_joint_10d_cutoff_replay(
    replay_csv: Path | str = DEFAULT_REPLAY_10D_CSV,
    db_path: Path | str = DEFAULT_OHLCV_DB,
    out_dir: Path | str = DEFAULT_TA_SHADOW_DIR,
    *,
    n_jobs: int = 8,
    seed: int = 0,
) -> dict[str, Any]:
    """Frozen-cutoff 10-day replay comparing Bubble-only, TA-only, and the joint."""

    replay_rows = _read_replay_rows(Path(replay_csv))
    if not replay_rows:
        raise ValueError(f"replay CSV has no usable rows: {replay_csv}")
    cutoff_epoch = min(row["origin_epoch"] for row in replay_rows)
    out_path = Path(out_dir)
    out_path.mkdir(parents=True, exist_ok=True)

    bundle = train_ta_shadow_bundle(
        db_path,
        out_path,
        cutoff_epoch=cutoff_epoch,
        n_jobs=n_jobs,
        seed=seed,
        save=False,
    )
    bundle_id = str(bundle["bundle_id"])

    bars_by_tf: dict[str, dict[str, AssetBars]] = {}
    for timeframe in sorted({spec[0] for spec in SHADOW_SPECS}):
        bars_by_tf[timeframe] = {
            asset: load_asset_bars(db_path, timeframe, asset) for asset in ALL_ASSETS
        }

    ta_candidates: dict[tuple[str, int], list[dict[str, Any]]] = {}
    xau_candidates: dict[tuple[str, int], list[dict[str, Any]]] = {}
    ta_abs_candidates: dict[tuple[str, int], list[dict[str, Any]]] = {}
    clock_candidates: dict[tuple[str, int], list[dict[str, Any]]] = {}
    base_cache: dict[tuple[str, str], dict[str, Any]] = {}
    for _horizon_key, (ta_tf, ta_h) in JOINT_HORIZON_PAIRS.items():
        tf_sec = int(TIMEFRAME_SECONDS[ta_tf])
        max_stale = 7200 if ta_tf == "15m" else 14400
        clock_candidates[(ta_tf, int(ta_h))] = _abshodeh_clock_candidates(
            bars_by_tf.get(ta_tf, {}).get("ABSHODEH_PAPER_TOMORROW"),
            ta_tf,
            int(ta_h),
            min_close_epoch=int(cutoff_epoch) - max_stale,
        )
        for asset_name, target_map in (
            ("HERAT_PAPER_TOMORROW", ta_candidates),
            ("XAUUSD", xau_candidates),
            ("ABSHODEH_PAPER_TOMORROW", ta_abs_candidates),
        ):
            entry = bundle["entries"].get(f"{asset_name}|{ta_tf}|H{ta_h}")
            bars = bars_by_tf.get(ta_tf, {}).get(asset_name)
            if entry is None or bars is None or bars.n_bars == 0:
                continue
            cache_key = (asset_name, ta_tf)
            base = base_cache.get(cache_key)
            if base is None:
                base = assemble_asset_base(
                    asset_name,
                    ta_tf,
                    bars,
                    bars_by_tf.get(ta_tf, {}),
                )
                base_cache[cache_key] = base
            names, matrix, _latest = with_horizon_analogs(base, bars, ta_h)
            eval_idx = np.where((bars.bar_epoch + tf_sec) >= cutoff_epoch)[0]
            if eval_idx.size == 0:
                continue
            predictions, regimes, _hmm = predict_from_frozen_entry(
                entry, names, matrix, base["regime_matrix"], eval_idx
            )
            rule_p50 = predictions[TA_RULE][1]
            lgbm_p50 = predictions.get(LGBM_QUANTILE, predictions[REGIME_ENSEMBLE])[1]
            ens_p50 = predictions[REGIME_ENSEMBLE][1]
            bucket = target_map.setdefault((ta_tf, int(ta_h)), [])
            for position, idx_raw in enumerate(eval_idx):
                idx = int(idx_raw)
                bucket.append(
                    {
                        "bar_epoch": int(bars.bar_epoch[idx]),
                        "bar_close_epoch": int(bars.bar_epoch[idx]) + tf_sec,
                        "rule_p50_bps": float(rule_p50[position]),
                        "lgbm_p50_bps": float(lgbm_p50[position]),
                        "ens_p50_bps": float(ens_p50[position]),
                        "regime_name": REGIME_NAMES[int(regimes[position])],
                        "recent_break": bool(float(base["break_features"][idx, 1]) > 0.0),
                    }
                )

    v2_weights_map = bundle.get("joint_v2_meta_weights") or {}
    records: list[dict[str, Any]] = []
    for row in replay_rows:
        horizon = str(row["horizon"])
        ta_tf, ta_h = JOINT_HORIZON_PAIRS[horizon]
        max_stale = 7200 if ta_tf == "15m" else 14400
        signal = _find_ta_signal(
            ta_candidates.get((ta_tf, int(ta_h)), []),
            int(row["origin_epoch"]),
            max_stale=max_stale,
        )
        if signal is None:
            continue
        xau_sig = _find_ta_signal(
            xau_candidates.get((ta_tf, int(ta_h)), []),
            int(row["origin_epoch"]),
            max_stale=max_stale,
        )
        clk_sig = _find_ta_signal(
            clock_candidates.get((ta_tf, int(ta_h)), []),
            int(row["origin_epoch"]),
            max_stale=max_stale,
        )
        abs_sig = _find_ta_signal(
            ta_abs_candidates.get((ta_tf, int(ta_h)), []),
            int(row["origin_epoch"]),
            max_stale=max_stale,
        )
        forecast = compute_complementary_joint_forecast(
            horizon=horizon,
            origin_abshodeh_toman=float(row["abshodeh_price_toman"]),
            origin_parity_toman=float(row["parity_price_toman"]),
            start_bubble_bps=float(row["start_bubble_bps"]),
            bubble_pred_change_bps=float(row["pred_change_bps"]),
            crosses_overnight=bool(row["crosses_overnight"]),
            herat_rule_bps=float(signal["rule_p50_bps"]),
            herat_ens_bps=float(signal["ens_p50_bps"]),
            xau_rule_bps=float(xau_sig["rule_p50_bps"]) if xau_sig else 0.0,
            xau_ens_bps=float(xau_sig["ens_p50_bps"]) if xau_sig else 0.0,
            herat_regime_name=str(signal["regime_name"]),
            recent_break=bool(signal["recent_break"]),
            herat_lgbm_bps=float(signal["lgbm_p50_bps"]),
            xau_lgbm_bps=float(xau_sig["lgbm_p50_bps"]) if xau_sig else 0.0,
            clock_prior_bps=float(clk_sig["clock_prior_bps"]) if clk_sig else 0.0,
            joint_v2_weights=v2_weights_map.get(horizon),
        )
        origin_absh = float(row["abshodeh_price_toman"])
        abs_ta_pred = (
            origin_absh * math.exp(float(abs_sig["ens_p50_bps"]) / 10000.0)
            if abs_sig is not None
            else origin_absh
        )
        records.append(
            {
                "horizon": horizon,
                "crosses_overnight": bool(row["crosses_overnight"]),
                "confluence_state": str(forecast["confluence_state"]),
                "regime": str(signal["regime_name"]),
                "origin_abshodeh_toman": origin_absh,
                "actual_abshodeh_toman": float(row["actual_abshodeh_toman"]),
                "zero_change": origin_absh,
                "bubble_only": float(forecast["bubble_only_pred_toman"]),
                "ta_abshodeh_only": float(abs_ta_pred),
                "complementary_joint": float(forecast["joint_pred_toman"]),
            }
        )

    confluence_groups: dict[str, Any] = {}
    for state in ("ALIGNED", "CONFLICTED", "NEUTRAL"):
        confluence_groups[state] = _replay_slice(
            [record for record in records if record["confluence_state"] == state]
        )
    regime_groups: dict[str, Any] = {}
    for regime in REGIME_NAMES:
        regime_groups[regime] = _replay_slice(
            [record for record in records if record["regime"] == regime]
        )
    horizon_groups: dict[str, Any] = {}
    horizon_session_groups: dict[str, Any] = {}
    for horizon in ("60m", "240m"):
        h_recs = [record for record in records if record["horizon"] == horizon]
        horizon_groups[horizon] = _replay_slice(h_recs)
        horizon_session_groups[f"{horizon}_intraday"] = _replay_slice(
            [r for r in h_recs if not r["crosses_overnight"]]
        )
        horizon_session_groups[f"{horizon}_overnight"] = _replay_slice(
            [r for r in h_recs if r["crosses_overnight"]]
        )

    report: dict[str, Any] = {
        "generated_at_utc": _utc_now_iso(),
        "bundle_id": bundle_id,
        "db_path": str(db_path),
        "replay_csv": str(replay_csv),
        "cutoff_epoch": int(cutoff_epoch),
        "n_rows": len(replay_rows),
        "n_evaluated": len(records),
        "groups": {
            "all": _replay_slice(records),
            "intraday": _replay_slice(
                [record for record in records if not record["crosses_overnight"]]
            ),
            "overnight": _replay_slice(
                [record for record in records if record["crosses_overnight"]]
            ),
            "confluence": confluence_groups,
            "regime": regime_groups,
            "horizon": horizon_groups,
            "horizon_session": horizon_session_groups,
        },
    }
    _atomic_write_json(out_path / "ta_joint_10d_replay.json", report, mode=0o644)
    _atomic_write_text(
        out_path / "ta_joint_10d_replay.md",
        _render_replay_md(report),
        mode=0o644,
    )
    return report


def _render_replay_md(report: dict[str, Any]) -> str:
    lines: list[str] = [
        "# TA Lab Shadow · 10-Day Frozen-Cutoff Joint Replay",
        "",
        f"Bundle: `{report.get('bundle_id', '')}`",
        f"Cutoff (epoch): `{report.get('cutoff_epoch')}`",
        f"Replay rows: {report.get('n_rows')} (evaluated: {report.get('n_evaluated')})",
        "",
        "| Group | n | Strategy | MAE (T) | Skill % | Dir acc |",
        "| --- | --- | --- | --- | --- | --- |",
    ]
    group_map = report.get("groups") or {}
    for group_name in ("all", "intraday", "overnight"):
        payload = group_map.get(group_name) or {}
        for strategy in _REPLAY_STRATEGIES:
            metrics = payload.get(strategy) or {}
            lines.append(_replay_md_row(group_name, metrics, strategy))
    for nested in ("horizon", "horizon_session", "confluence", "regime"):
        for key, payload in (group_map.get(nested) or {}).items():
            for strategy in _REPLAY_STRATEGIES:
                metrics = payload.get(strategy) or {}
                lines.append(_replay_md_row(f"{nested}:{key}", metrics, strategy))
    lines.append("")
    return "\n".join(lines)


def _replay_md_row(group: str, metrics: dict[str, Any], strategy: str) -> str:
    return "| {group} | {n} | {strategy} | {mae} | {skill} | {dir} |".format(
        group=group,
        n=metrics.get("n", 0),
        strategy=strategy,
        mae=_format_metric(metrics.get("mae_toman")),
        skill=_format_metric(metrics.get("skill_pct")),
        dir=_format_metric(metrics.get("dir_acc"), 3),
    )

