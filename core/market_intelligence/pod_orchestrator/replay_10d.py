"""Strict zero-lookahead 10-day frozen OOS replay of the V2 pod bus.

Inputs are read-only research artifacts produced by the frozen 10-day runs:

* ``gpu_v3_snapshot.npz`` - frozen offer/bubble bar context with strict
  ``fit_rows`` / ``val_rows`` / ``eval_rows``
* ``predictions_v3_gpu_10d.parquet`` - RentTime V3 price/bubble predictions
* ``predictions_herat_ta_v2_10d.parquet`` - Herat V2 + TA V2 predictions
* ``herat-abshodeh-ohlcv.sqlite3`` - strictly close-shifted closed bars

Leakage contract:

* every V2 base pod is trained on ``fit_rows`` (``epoch <= 1794053400``) only;
* the learned ``central_meta_v2`` router is trained on ``val_rows``
  (``1794140100 <= epoch <= 1795788000``, i.e. strictly ``< cutoff - embargo``);
* ``eval_rows`` (``epoch >= 1795874400``) is scored untouched and never joined
  back into any fit.

The report keeps every V1 top-level key (``overall``, ``by_horizon``,
``by_conflict_state``, ``conflict_mix``) but populates them with the **V2**
numbers, next to the full ``v2_vs_v1`` / ``models_comparison`` / ``per_regime``
/ ``pod_ablations`` / ``learned_weights_summary`` comparison blocks.
"""

from __future__ import annotations

from datetime import datetime
import math
from pathlib import Path
import time
from typing import Any, Mapping, Sequence

import numpy as np

from core.market_intelligence.bubble_lab_calendar import TEHRAN_TZ
from core.market_intelligence.bubble_ta_finetune_v2 import fit_lightgbm_l1
from core.market_intelligence.pod_orchestrator.bus import (
    _aggregate_scoreboard,
    _direction_word,
    _winning_scenario,
    write_json_atomic,
)
from core.market_intelligence.pod_orchestrator.central_layer1 import (
    V1_BUBBLE_WEIGHTS,
    V1_EXTERNAL_WEIGHTS,
    synthesize_central_layer1,
)
from core.market_intelligence.pod_orchestrator.central_meta_v2 import (
    CONFLICT_PRIOR_PROBS,
    META_POD_ORDER,
    META_SCENARIO_PRIOR_MASS,
    _conflict_group,
    _write_bundle,
    train_central_meta_v2_bundle,
)
from core.market_intelligence.pod_orchestrator.contracts import (
    DEFAULT_OHLCV_DB,
    DEFAULT_POD_OUTPUT_DIR,
    HORIZON_SECONDS,
    MARKET_REGIME_LABELS_FA,
    MARKET_REGIMES,
    POD_HORIZONS,
    SCENARIO_IDS,
    HorizonScenarioPack,
    PodHealth,
    PodSignal,
    direction_from_bps,
    normalize_probabilities,
    utc_now_iso,
)
from core.market_intelligence.pod_orchestrator.specialists_v2 import (
    HORIZON_MATCH_TOLERANCE_SECONDS,
    _fit_shrinkage,
    build_pod_dataset_from_snapshot,
    match_exact_horizon_targets,
    train_cross_asset_leadlag_bundle,
    train_offer_microstructure_bundle,
    train_regime_time_bundle,
)

BPS = 10_000.0
REPLAY_CUTOFF_EPOCH = 1795874400
REPLAY_HORIZONS: tuple[str, ...] = ("60m", "240m")
HORIZONS_MINUTES: dict[str, int] = {"30m": 30, "60m": 60, "240m": 240}
HERAT_MAX_STALENESS_SECONDS = 4 * 3_600

DEFAULT_BUBBLE_PARQUET = Path(
    "/srv/trading-bot/market-data/research-models/bubble-pattern-lab/"
    "offer-rent-time-v3-gpu-10d/predictions_v3_gpu_10d.parquet"
)
DEFAULT_HERAT_PARQUET = Path(
    "/srv/trading-bot/market-data/research-models/herat-pattern-ta-v2-10d/"
    "predictions_herat_ta_v2_10d.parquet"
)
DEFAULT_BUBBLE_SNAPSHOT = Path(
    "/srv/trading-bot/market-data/research-models/bubble-pattern-lab/"
    "offer-rent-time-v3-gpu-10d/snapshot/gpu_v3_snapshot.npz"
)

V1_PODS: tuple[str, ...] = (
    "bubble_pod",
    "orderflow_rent_pod",
    "herat_pod",
    "structure_global_pod",
    "price_anchor_pod",
)
JOINT_MODEL = "joint_v2_meta"
BUBBLE_AUX_FEATURES: tuple[str, ...] = (
    "bubble_vs_recent_center_bps",
    "bubble_ret_15m_bps",
    "bubble_ret_60m_bps",
    "bubble_ret_240m_bps",
    "bubble_z_48",
    "bubble_z_288",
)
HERAT_AUX_FEATURES: tuple[str, ...] = (
    "ret_herat_5m",
    "ret_herat_15m",
    "ret_herat_60m",
    "ret_herat_240m",
    "z_herat_15m",
    "z_herat_60m",
    "z_herat_240m",
    "herat_tom_vs_cash_bps",
    "ret_usdt_60m",
)
XAU_AUX_FEATURES: tuple[str, ...] = (
    "ret_xau_5m",
    "ret_xau_15m",
    "ret_xau_60m",
    "ret_xau_240m",
    "z_xau_15m",
    "z_xau_60m",
    "z_xau_240m",
    "stale_hours_xau",
)


def _safe_float(value: Any, default: float = 0.0) -> float:
    try:
        out = float(value)
    except (TypeError, ValueError):
        return default
    return out if math.isfinite(out) else default


def _clip(value: float, low: float, high: float) -> float:
    return float(min(max(value, low), high))


def _bps_change(price: float, origin: float) -> float:
    if price <= 0.0 or origin <= 0.0:
        return 0.0
    return BPS * math.log(price / origin)


def _horizon_bubble_target(dataset: Any, horizon: str) -> np.ndarray:
    """Exact elapsed-time bubble delta target for ``horizon``.

    The frozen :class:`PodDataset` carries ``bubble_targets`` already matched to
    the real bar that printed ``horizon`` seconds later; any dataset that
    predates that field (or a hand-built fixture) recomputes the identical label
    with :func:`match_exact_horizon_targets` instead of a fixed row offset.
    """

    n = int(getattr(dataset, "n_rows", len(dataset.epochs)))
    stored = getattr(dataset, "bubble_targets", None) or {}
    target = stored.get(horizon)
    if target is not None and np.asarray(target).size == n:
        return np.asarray(target, dtype=np.float64)
    bubble = np.asarray(dataset.bubble_bps, dtype=np.float64)
    if n == 0:
        return np.zeros(0, dtype=np.float64)
    t_idx, _t_ep, matched = match_exact_horizon_targets(
        np.asarray(dataset.epochs, dtype=np.int64),
        int(HORIZON_SECONDS.get(horizon, 3_600)),
        max_slip_seconds=HORIZON_MATCH_TOLERANCE_SECONDS,
    )
    safe_idx = np.clip(t_idx, 0, n - 1)
    return np.where(matched, bubble[safe_idx] - bubble, 0.0)


def _horizon_maturity_epochs(dataset: Any, horizon: str) -> np.ndarray:
    """Epoch at which each row's ``horizon`` label really becomes observable."""

    n = int(getattr(dataset, "n_rows", len(dataset.epochs)))
    stored = getattr(dataset, "target_epochs", None) or {}
    t_ep = stored.get(horizon)
    if t_ep is None or np.asarray(t_ep).size != n:
        _t_idx, t_ep, _matched = match_exact_horizon_targets(
            np.asarray(dataset.epochs, dtype=np.int64),
            int(HORIZON_SECONDS.get(horizon, 3_600)),
            max_slip_seconds=HORIZON_MATCH_TOLERANCE_SECONDS,
        )
    values = np.asarray(t_ep, dtype=np.int64).reshape(-1)
    return np.where(values > 0, values, np.iinfo(np.int64).max).astype(np.int64)


# ---------------------------------------------------------------------------
# Frozen artifact loaders
# ---------------------------------------------------------------------------


def _load_price_grid(
    parquet_path: Path | str,
    models: Sequence[str],
    horizons: Sequence[str],
) -> tuple[dict[tuple[int, str], dict[str, float]], dict[tuple[int, str], float]]:
    """``(epoch, horizon) -> {model: price}`` plus the realised price."""

    import pandas as pd

    frame = pd.read_parquet(Path(parquet_path))
    frame = frame[
        (frame["mode"] == "price")
        & (frame["horizon"].isin(list(horizons)))
        & (frame["model"].isin(list(models) + ["actual"]))
    ]
    grid: dict[tuple[int, str], dict[str, float]] = {}
    actuals: dict[tuple[int, str], float] = {}
    for row in frame.itertuples(index=False):
        key = (int(row.epoch), str(row.horizon))
        if str(row.model) == "actual":
            actual = _safe_float(row.actual)
            if actual > 0.0:
                actuals[key] = actual
            continue
        grid.setdefault(key, {})[str(row.model)] = _safe_float(row.value)
        actual = _safe_float(row.actual)
        if actual > 0.0 and key not in actuals:
            actuals[key] = actual
    return grid, actuals


class HeratAsOfIndex:
    """Strictly causal as-of index over the frozen Herat prediction parquet.

    Bug 4 fix: the V1 replay used an exact ``(epoch, horizon)`` lookup, so every
    row whose parquet epoch was shifted by 5m silently became a fake ``0.0``.
    This index resolves the freshest row with ``epoch <= query`` and reports
    explicit ``DEGRADED`` (no row at all) / ``STALE`` (> 4h old) states instead.
    """

    def __init__(
        self, parquet_path: Path | str, horizons: Sequence[str] = REPLAY_HORIZONS
    ) -> None:
        import pandas as pd

        frame = pd.read_parquet(Path(parquet_path))
        frame = frame[frame["horizon"].isin(list(horizons))]
        self._series: dict[tuple[str, str], tuple[np.ndarray, np.ndarray]] = {}
        for (horizon, model), block in frame.groupby(["horizon", "model"]):
            ordered = block.sort_values("epoch")
            epochs = np.asarray(ordered["epoch"], dtype=np.int64)
            values = np.asarray(ordered["pred_bps"], dtype=np.float64)
            if epochs.size:
                self._series[(str(horizon), str(model))] = (epochs, values)

    def lookup(
        self, epoch: int, horizon: str, model: str
    ) -> tuple[float, str, int]:
        """``(pred_bps, status, staleness_seconds)`` with explicit degraded states."""

        series = self._series.get((str(horizon), str(model)))
        if series is None:
            return 0.0, "DEGRADED", 0
        epochs, values = series
        position = int(np.searchsorted(epochs, int(epoch), side="right")) - 1
        if position < 0:
            return 0.0, "DEGRADED", 0
        staleness = max(int(epoch) - int(epochs[position]), 0)
        if staleness > HERAT_MAX_STALENESS_SECONDS:
            return float(values[position]), "STALE", staleness
        return float(values[position]), "OK", staleness

    def blend(self, epoch: int, horizon: str) -> tuple[float, str, int]:
        """70/30 LGBM + Chronos blend (falls back cleanly when one is missing)."""

        lgbm, lgbm_status, lgbm_stale = self.lookup(
            epoch, horizon, "herat_patterns_plus_ta_v2_lgbm"
        )
        chronos, chronos_status, chronos_stale = self.lookup(
            epoch, horizon, "herat_chronos2_gpu"
        )
        usable_lgbm = lgbm_status != "DEGRADED"
        usable_chronos = chronos_status != "DEGRADED"
        if not usable_lgbm and not usable_chronos:
            return 0.0, "DEGRADED", 0
        if usable_lgbm and usable_chronos:
            value = 0.7 * lgbm + 0.3 * chronos
        else:
            value = lgbm if usable_lgbm else chronos
        statuses = [
            lgbm_status if usable_lgbm else "",
            chronos_status if usable_chronos else "",
        ]
        if "STALE" in statuses:
            return value, "STALE", max(lgbm_stale, chronos_stale)
        return value, "OK", max(lgbm_stale, chronos_stale)


def _column_subset(
    names: Sequence[str], matrix: np.ndarray, wanted: Sequence[str]
) -> np.ndarray:
    index = {name: position for position, name in enumerate(names)}
    out = np.zeros((np.asarray(matrix).shape[0], len(wanted)), dtype=np.float64)
    for column, name in enumerate(wanted):
        position = index.get(name)
        if position is None:
            continue
        out[:, column] = np.nan_to_num(
            np.asarray(matrix[:, position], dtype=np.float64),
            nan=0.0,
            posinf=0.0,
            neginf=0.0,
        )
    return out



# ---------------------------------------------------------------------------
# Auxiliary causal stand-ins for the ledger-based V1 pods (replay only)
# ---------------------------------------------------------------------------


def _fit_aux_pod(
    X: np.ndarray,
    targets: Mapping[str, np.ndarray],
    overnight: Mapping[str, np.ndarray],
    matured: Mapping[str, np.ndarray],
    fit_rows: np.ndarray,
    val_rows: np.ndarray,
    *,
    horizons: Sequence[str],
    n_jobs: int,
    seed: int = 0,
) -> dict[str, Any]:
    """Fit a small L1 model per horizon strictly on ``fit_rows``."""

    matrix = np.asarray(X, dtype=np.float64)
    models: dict[str, Any] = {}
    shrink: dict[str, dict[str, float]] = {}
    for index, horizon in enumerate(horizons):
        y = np.asarray(targets.get(horizon, np.zeros(0)), dtype=np.float64)
        if y.size != matrix.shape[0]:
            continue
        night = np.asarray(
            overnight.get(horizon, np.zeros(y.size, dtype=bool)), dtype=bool
        )
        mature = np.asarray(matured.get(horizon, np.ones(y.size, dtype=bool)), dtype=bool)
        ok_fit = fit_rows[mature[fit_rows] & np.isfinite(y[fit_rows])]
        ok_val = val_rows[np.isfinite(y[val_rows])]
        if ok_fit.size < 120 or ok_val.size < 20:
            continue
        model = fit_lightgbm_l1(
            matrix[ok_fit],
            y[ok_fit],
            X_val=matrix[ok_val],
            y_val=y[ok_val],
            num_leaves=7,
            max_depth=3,
            min_child_samples=120,
            colsample_bytree=0.7,
            reg_alpha=5.0,
            reg_lambda=30.0,
            n_estimators=200,
            learning_rate=0.03,
            n_jobs=int(n_jobs),
            seed=int(seed + index),
        )
        raw = np.asarray(model.predict(matrix), dtype=np.float64)
        day_rows = ok_val[~night[ok_val]]
        night_rows = ok_val[night[ok_val]]
        models[horizon] = model
        shrink[horizon] = {
            "intraday": float(_fit_shrinkage(raw, y, day_rows)),
            "overnight": float(_fit_shrinkage(raw, y, night_rows)),
        }
    if not models:
        return {"models": {}, "shrinkage": {}, "predictions": {}}
    predictions: dict[str, np.ndarray] = {}
    for horizon, model in models.items():
        night = np.asarray(overnight.get(horizon, np.zeros(matrix.shape[0], bool)), bool)
        raw = np.asarray(model.predict(matrix), dtype=np.float64)
        alpha_in = shrink[horizon]["intraday"]
        alpha_ov = shrink[horizon]["overnight"]
        predictions[horizon] = np.where(night, alpha_ov, alpha_in) * raw
    return {"models": models, "shrinkage": shrink, "predictions": predictions}


def _fit_parity_anchor(
    bubble_bps: np.ndarray, targets: Mapping[str, np.ndarray], fit_rows: np.ndarray
) -> dict[str, float]:
    """One-parameter causal parity anchor: ``pred_bps = -k * bubble_bps``."""

    bubble = np.asarray(bubble_bps, dtype=np.float64)
    out: dict[str, float] = {}
    for horizon, y in targets.items():
        values = np.asarray(y, dtype=np.float64)
        rows = np.asarray(fit_rows, dtype=np.int64)
        rows = rows[np.isfinite(values[rows])]
        if rows.size < 50:
            out[horizon] = 0.0
            continue
        denom = float(np.sum(bubble[rows] ** 2))
        if denom <= 1e-9:
            out[horizon] = 0.0
            continue
        kappa = -float(np.sum(bubble[rows] * values[rows])) / denom
        out[horizon] = float(_clip(kappa, 0.0, 1.0))
    return out


def _trailing_range(
    epochs: np.ndarray, closes: np.ndarray, epoch: int, bars: int = 288
) -> tuple[float, float]:
    position = int(np.searchsorted(epochs, int(epoch), side="right"))
    if position <= 0:
        return 0.0, 0.0
    window = np.asarray(closes[max(0, position - bars) : position], dtype=np.float64)
    if window.size == 0:
        return 0.0, 0.0
    return float(np.min(window)), float(np.max(window))


def _make_signal(
    *,
    epoch: int,
    pod: str,
    horizon: str,
    bps: float,
    sigma_bps: float,
    origin: float,
    evidence: Mapping[str, Any],
    status: str = "OK",
    regime: str = "UNKNOWN",
) -> PodSignal:
    return PodSignal(
        tick_epoch=int(epoch),
        pod_name=str(pod),
        horizon=str(horizon),
        status=str(status),
        direction=direction_from_bps(bps),
        strength=_clip(abs(bps) / 30.0, 0.0, 1.0),
        confidence=_clip(0.35 + abs(bps) / 80.0, 0.0, 1.0),
        pred_bps=float(bps),
        pred_toman=float(origin * math.exp(float(bps) / BPS)) if origin > 0 else 0.0,
        p10_bps=float(bps - 1.2816 * sigma_bps),
        p50_bps=float(bps),
        p90_bps=float(bps + 1.2816 * sigma_bps),
        regime=str(regime),
        source_bar_epoch=int(epoch),
        freshness_sec=0,
        latency_ms=0.0,
        evidence=dict(evidence),
    )



def _score_pack(
    pack: HorizonScenarioPack, actual_price: float, origin_price: float
) -> dict[str, Any]:
    """Score one issued pack against the realised Abshodeh price."""

    main = pack.scenario(SCENARIO_IDS[0])
    winner = _winning_scenario(pack.scenarios, actual_price)
    probabilities = {item.scenario_id: float(item.probability) for item in pack.scenarios}
    brier = float(
        sum(
            (probabilities.get(scenario_id, 0.0) - (1.0 if scenario_id == winner else 0.0))
            ** 2
            for scenario_id in SCENARIO_IDS
        )
    )
    in_band = 0
    if main is not None and main.p10_price_toman > 0.0:
        in_band = int(main.p10_price_toman <= actual_price <= main.p90_price_toman)
    return {
        "tick_epoch": int(pack.tick_epoch),
        "horizon": str(pack.horizon),
        "conflict_state": str(pack.conflict_state),
        "consensus_direction": str(pack.consensus_direction),
        "market_regime": str(pack.market_regime),
        "meta_model_version": str(pack.meta_model_version),
        "main_direction": str(main.direction) if main else "RANGE",
        "main_target_toman": float(main.target_price_toman) if main else 0.0,
        "winning_scenario_id": winner,
        "main_hit": int(winner == SCENARIO_IDS[0]),
        "top2_hit": int(winner in (SCENARIO_IDS[0], SCENARIO_IDS[1])),
        "in_main_band": in_band,
        "scenario_brier": brier,
        "anchor_abs_err_toman": abs(float(pack.anchor_price_toman) - actual_price),
        "zero_abs_err_toman": abs(float(origin_price) - actual_price),
        "actual_ret_bps": _bps_change(actual_price, origin_price),
    }


def _model_metrics(pairs: Sequence[tuple[float, float]]) -> dict[str, Any]:
    """``(pred_bps, actual_bps)`` accuracy block reused for every model row."""

    if not pairs:
        return {
            "n": 0,
            "mae_bps": None,
            "rmse_bps": None,
            "bias_bps": None,
            "direction_accuracy": None,
            "zero_mae_bps": None,
            "skill_vs_zero_pct": None,
        }
    pred = np.asarray([item[0] for item in pairs], dtype=np.float64)
    actual = np.asarray([item[1] for item in pairs], dtype=np.float64)
    error = pred - actual
    mae = float(np.mean(np.abs(error)))
    zero_mae = float(np.mean(np.abs(actual)))
    hits: list[float] = []
    for pred_value, actual_value in zip(pred, actual):
        realised = _direction_word(float(actual_value))
        if realised == "RANGE":
            continue
        called = direction_from_bps(float(pred_value))
        called_word = "RANGE" if called == "FLAT" else called
        hits.append(1.0 if called_word == realised else 0.0)
    return {
        "n": int(pred.size),
        "mae_bps": round(mae, 4),
        "rmse_bps": round(float(np.sqrt(np.mean(error * error))), 4),
        "bias_bps": round(float(np.mean(error)), 4),
        "direction_accuracy": round(float(np.mean(hits)), 4) if hits else None,
        "zero_mae_bps": round(zero_mae, 4),
        "skill_vs_zero_pct": round(100.0 * (1.0 - mae / zero_mae), 3)
        if zero_mae > 0.0
        else None,
    }


def _weighted_meta_bps(
    preds: Mapping[str, float],
    weights: Mapping[str, float],
    *,
    drop: str | None = None,
    residual_betas: Mapping[str, float] | None = None,
) -> float:
    """Residual-stacked or renormalised weighted pod blend, optionally dropping one pod."""

    if residual_betas and drop != "price_anchor_pod" and "price_anchor_pod" in preds:
        anchor = float(preds["price_anchor_pod"])
        spec_w = {
            pod: max(0.0, float(residual_betas.get(pod, 0.0)))
            for pod in META_POD_ORDER[1:]
            if pod != drop and pod in preds
        }
        spec_sum = float(sum(spec_w.values()))
        if spec_sum > 1.0:
            spec_w = {pod: val / spec_sum for pod, val in spec_w.items()}
            spec_sum = 1.0
        anchor_w = max(0.0, 1.0 - spec_sum)
        return anchor_w * anchor + sum(
            weight * float(preds[pod]) for pod, weight in spec_w.items()
        )

    total = 0.0
    weight_sum = 0.0
    for pod, weight in weights.items():
        if pod == drop:
            continue
        value = preds.get(pod)
        if value is None or float(weight) <= 0.0:
            continue
        total += float(weight) * float(value)
        weight_sum += float(weight)
    if weight_sum <= 0.0:
        return float(preds.get("price_anchor_pod") or 0.0)
    return total / weight_sum



# ---------------------------------------------------------------------------
# V2 base-pod training (fit_rows only)
# ---------------------------------------------------------------------------


def _offer_predictions(
    bundle: Mapping[str, Any],
    X: np.ndarray,
    overnight: Mapping[str, np.ndarray],
    horizons: Sequence[str],
) -> dict[str, np.ndarray]:
    matrix = np.asarray(X, dtype=np.float64)
    out: dict[str, np.ndarray] = {}
    for horizon in horizons:
        model = (bundle.get("models") or {}).get(horizon)
        if model is None:
            continue
        night = np.asarray(
            overnight.get(horizon, np.zeros(matrix.shape[0], dtype=bool)), dtype=bool
        )
        shrink = (bundle.get("shrinkage") or {}).get(horizon) or {}
        alpha = np.where(
            night,
            _safe_float(shrink.get("overnight"), 1.0),
            _safe_float(shrink.get("intraday"), 1.0),
        )
        raw = np.asarray(model.predict(matrix), dtype=np.float64)
        out[horizon] = alpha * raw
    return out


def _regime_time_predictions(
    dataset: Any, bundle: Mapping[str, Any], horizons: Sequence[str]
) -> dict[str, np.ndarray]:
    from core.market_intelligence.pod_orchestrator.specialists_v2 import (
        EB_BLEND_WEIGHTS,
        build_regime_time_matrix,
    )

    out: dict[str, np.ndarray] = {}
    for horizon in horizons:
        model = (bundle.get("models") or {}).get(horizon)
        tables = (bundle.get("eb_tables") or {}).get(horizon)
        if model is None or not tables:
            continue
        night = np.asarray(
            dataset.overnight.get(horizon, np.zeros(dataset.n_rows, dtype=bool)),
            dtype=bool,
        )
        matrix = build_regime_time_matrix(
            dataset.calendar, tables, horizon, overnight=night
        )
        eb_column = (
            EB_BLEND_WEIGHTS["session"] * matrix[:, 12]
            + EB_BLEND_WEIGHTS["weekday"] * matrix[:, 13]
            + EB_BLEND_WEIGHTS["overnight"] * matrix[:, 14]
        )
        gbm = np.asarray(model.predict(matrix), dtype=np.float64)
        settings = (bundle.get("blend") or {}).get(horizon) or {}
        w_in = _safe_float(
            settings.get("w_gbm_intraday"), _safe_float(settings.get("w_gbm"), 0.5)
        )
        a_in = _safe_float(
            settings.get("alpha_intraday"), _safe_float(settings.get("alpha"), 1.0)
        )
        w_ov = _safe_float(
            settings.get("w_gbm_overnight"), _safe_float(settings.get("w_gbm"), 0.5)
        )
        a_ov = _safe_float(
            settings.get("alpha_overnight"), _safe_float(settings.get("alpha"), 1.0)
        )
        out[horizon] = np.where(
            night,
            a_ov * (w_ov * gbm + (1.0 - w_ov) * eb_column),
            a_in * (w_in * gbm + (1.0 - w_in) * eb_column),
        )
    return out


def _ridge_predict_rows(model: Mapping[str, Any], X: np.ndarray) -> np.ndarray:
    matrix = np.asarray(X, dtype=np.float64)
    mean = np.asarray(model.get("mean", []), dtype=np.float64)
    std = np.asarray(model.get("std", []), dtype=np.float64)
    weights = np.asarray(model.get("weights", []), dtype=np.float64)
    if weights.size == 0 or mean.size != matrix.shape[1]:
        return np.zeros(matrix.shape[0], dtype=np.float64)
    design = np.column_stack([np.ones(matrix.shape[0]), (matrix - mean) / std])
    return np.clip(design @ weights, -250.0, 250.0)


def _leadlag_predictions(
    bundle: Mapping[str, Any],
    X: np.ndarray,
    horizons: Sequence[str],
    *,
    overnight: Mapping[str, np.ndarray] | None = None,
) -> dict[str, np.ndarray]:
    matrix = np.asarray(X, dtype=np.float64)
    overnight_map = dict(overnight or {})
    out: dict[str, np.ndarray] = {}
    for horizon in horizons:
        model = (bundle.get("models") or {}).get(horizon)
        if model is None:
            continue
        night = np.asarray(
            overnight_map.get(horizon, np.zeros(matrix.shape[0], dtype=bool)),
            dtype=bool,
        )
        gbm = np.asarray(model.predict(matrix), dtype=np.float64)
        linear = _ridge_predict_rows(
            (bundle.get("linear") or {}).get(horizon) or {}, matrix
        )
        settings = (bundle.get("blend") or {}).get(horizon) or {}
        w_in = _safe_float(
            settings.get("w_gbm_intraday"), _safe_float(settings.get("w_gbm"), 0.5)
        )
        a_in = _safe_float(
            settings.get("alpha_intraday"), _safe_float(settings.get("alpha"), 1.0)
        )
        w_ov = _safe_float(
            settings.get("w_gbm_overnight"), _safe_float(settings.get("w_gbm"), 0.5)
        )
        a_ov = _safe_float(
            settings.get("alpha_overnight"), _safe_float(settings.get("alpha"), 1.0)
        )
        out[horizon] = np.where(
            night,
            a_ov * (w_ov * gbm + (1.0 - w_ov) * linear),
            a_in * (w_in * gbm + (1.0 - w_in) * linear),
        )
    return out



def _load_or_compute_frozen_ta_signals(
    ohlcv_db_path: Path | str,
    dataset: Any,
    horizons: Sequence[str],
    *,
    cutoff_epoch: int,
    fit_rows: np.ndarray,
    val_rows: np.ndarray,
    n_jobs: int,
    out_dir: Path | str | None,
) -> tuple[dict[str, dict[str, np.ndarray]], dict[str, Any]]:
    """Compute or load cached strictly pre-cutoff OOF TA signals."""

    from core.market_intelligence.offer_rent_time_v2 import _frozen_ta_signals
    from core.market_intelligence.ta_lab_shadow import JOINT_HORIZON_PAIRS

    ta_horizons = [h for h in horizons if h in JOINT_HORIZON_PAIRS]
    if not ta_horizons:
        return {}, {}
    keys = ("herat_rule", "herat_ens", "her_lgb", "xau_lgb")
    cache_path: Path | None = None
    if out_dir is not None and fit_rows.size and val_rows.size:
        fit_end = int(dataset.epochs[int(fit_rows[-1])])
        val_end = int(dataset.epochs[int(val_rows[-1])])
        cache_path = (
            Path(out_dir)
            / f"ta_signals_cache_{int(cutoff_epoch)}_{dataset.n_rows}_{fit_end}_{val_end}.npz"
        )
        if cache_path.exists():
            try:
                cached = np.load(cache_path, allow_pickle=False)
                signals: dict[str, dict[str, np.ndarray]] = {}
                valid = True
                for h in ta_horizons:
                    signals[h] = {}
                    for k in keys:
                        name = f"{h}__{k}"
                        if name not in cached:
                            valid = False
                            break
                        arr = np.asarray(cached[name], dtype=np.float64)
                        if arr.size != dataset.n_rows:
                            valid = False
                            break
                        signals[h][k] = arr
                    if not valid:
                        break
                if valid:
                    return signals, {"cache": "hit"}
            except Exception:  # noqa: BLE001 - recompute on corrupt cache
                pass

    signals, notes = _frozen_ta_signals(
        ohlcv_db_path,
        dataset.epochs,
        ta_horizons,
        cutoff_epoch=int(cutoff_epoch),
        train_idx=fit_rows,
        val_idx=val_rows,
        seed=7,
        n_jobs=int(n_jobs),
    )
    if (
        cache_path is not None
        and all(
            h in signals
            and all(
                k in signals[h] and np.asarray(signals[h][k]).size == dataset.n_rows
                for k in keys
            )
            for h in ta_horizons
        )
    ):
        try:
            cache_path.parent.mkdir(parents=True, exist_ok=True)
            arrays = {
                f"{h}__{k}": np.asarray(signals[h][k], dtype=np.float64)
                for h in ta_horizons
                for k in keys
            }
            np.savez_compressed(cache_path, **arrays)
        except Exception:  # noqa: BLE001 - cache write failure is non-fatal
            pass
    return signals, notes


def _stationary_snapshot_matrix(dataset: Any) -> np.ndarray | None:
    """Load pre-computed stationary bubble features from ``gpu_v3_snapshot.npz``."""

    from core.market_intelligence.offer_rent_time_v2 import STATIONARY_BUBBLE_FEATURES

    snap_raw = (dataset.meta or {}).get("snapshot_path")
    if not snap_raw:
        return None
    snap_path = Path(str(snap_raw))
    if not snap_path.exists():
        return None
    try:
        payload = np.load(snap_path, allow_pickle=True)
        epochs = np.asarray(payload["bar_end_epoch"], dtype=np.int64)
        if epochs.size != dataset.n_rows:
            return None
        order = np.argsort(epochs, kind="stable")
        names = [str(name) for name in payload["feature_names"]]
        wanted = ["bubble_vs_spot_bps", *STATIONARY_BUBBLE_FEATURES]
        cols = [names.index(name) for name in wanted if name in names]
        if not cols:
            return None
        X = np.asarray(payload["X"], dtype=np.float64)[order][:, cols]
        return np.nan_to_num(X, nan=0.0, posinf=0.0, neginf=0.0)
    except Exception:  # noqa: BLE001 - fall back to aux bubble matrix
        return None


def _fit_joint_v2_meta_oof_and_eval(
    *,
    dataset: Any,
    horizon: str,
    bubble_delta: np.ndarray,
    ta: Mapping[str, np.ndarray],
    fit_rows: np.ndarray,
    val_rows: np.ndarray,
) -> tuple[np.ndarray, dict[str, Any]]:
    """Causal 3-fold chronological OOF ``Joint V2 Meta`` on ``val_rows`` + eval."""

    from core.market_intelligence.bubble_lab_models import _solve_shrunk_mae_weights
    from core.market_intelligence.bubble_ta_finetune_v2 import (
        compute_causal_clock_prior,
    )
    from core.market_intelligence.offer_rent_time_v2 import (
        HALF_LIFE_DAYS,
        PRIOR_WEIGHT,
    )

    n = int(dataset.n_rows)
    maturity = _horizon_maturity_epochs(dataset, horizon)
    target_ret = np.nan_to_num(
        np.asarray(dataset.targets.get(horizon, np.zeros(n)), dtype=np.float64),
        nan=0.0,
    )
    clock = compute_causal_clock_prior(
        dataset.epochs,
        target_ret,
        maturity,
        half_life_days=float(HALF_LIFE_DAYS),
        prior_weight=float(PRIOR_WEIGHT),
    )
    matrix = np.nan_to_num(
        np.column_stack(
            [
                np.asarray(bubble_delta, dtype=np.float64),
                np.asarray(ta["herat_rule"], dtype=np.float64),
                np.asarray(ta["her_lgb"], dtype=np.float64),
                np.asarray(ta["xau_lgb"], dtype=np.float64),
                clock,
            ]
        ),
        nan=0.0,
        posinf=0.0,
        neginf=0.0,
    )
    matured = np.asarray(
        dataset.matured.get(horizon, np.ones(n, dtype=bool)), dtype=bool
    )
    night = np.asarray(
        dataset.overnight.get(horizon, np.zeros(n, dtype=bool)), dtype=bool
    )
    preds = np.zeros(n, dtype=np.float64)
    ta_fx_preds = np.zeros(n, dtype=np.float64)
    fit_tail = fit_rows
    val_epochs = dataset.epochs[val_rows] if val_rows.size else np.zeros(0, dtype=np.int64)

    for block in np.array_split(val_rows, 3):
        if block.size == 0:
            continue
        fold_start = int(dataset.epochs[int(block[0])])
        past_val = (
            val_rows[val_epochs <= (fold_start - 86_400)]
            if val_rows.size
            else np.zeros(0, dtype=np.int64)
        )
        tr_pool = (
            np.concatenate([fit_tail, past_val]) if past_val.size else fit_tail
        )
        tr = tr_pool[matured[tr_pool] & (maturity[tr_pool] <= fold_start)]
        w_in = np.asarray([1.0, 0.0, 0.0, 0.0, 0.0], dtype=np.float64)
        tr_in = tr[~night[tr]]
        if tr_in.size >= 15:
            w_in = np.asarray(
                _solve_shrunk_mae_weights(
                    matrix[tr_in], target_ret[tr_in], min_weight_sum=0.0
                ),
                dtype=np.float64,
            )
        w_ov = w_in
        tr_ov = tr[night[tr]]
        if tr_ov.size >= 15:
            w_ov = np.asarray(
                _solve_shrunk_mae_weights(
                    matrix[tr_ov], target_ret[tr_ov], min_weight_sum=0.0
                ),
                dtype=np.float64,
            )
        preds[block] = np.where(night[block], matrix[block] @ w_ov, matrix[block] @ w_in)
        ta_fx_preds[block] = np.where(
            night[block],
            matrix[block][:, 1:] @ w_ov[1:],
            matrix[block][:, 1:] @ w_in[1:],
        )

    vr = val_rows[matured[val_rows]]
    full_w_in = np.asarray([1.0, 0.0, 0.0, 0.0, 0.0], dtype=np.float64)
    full_w_ov = full_w_in
    vr_in = vr[~night[vr]]
    if vr_in.size >= 15:
        full_w_in = np.asarray(
            _solve_shrunk_mae_weights(
                matrix[vr_in], target_ret[vr_in], min_weight_sum=0.0
            ),
            dtype=np.float64,
        )
    vr_ov = vr[night[vr]]
    if vr_ov.size >= 15:
        full_w_ov = np.asarray(
            _solve_shrunk_mae_weights(
                matrix[vr_ov], target_ret[vr_ov], min_weight_sum=0.0
            ),
            dtype=np.float64,
        )
    else:
        full_w_ov = full_w_in

    eval_mask = np.ones(n, dtype=bool)
    eval_mask[val_rows] = False
    preds[eval_mask] = np.where(
        night[eval_mask],
        matrix[eval_mask] @ full_w_ov,
        matrix[eval_mask] @ full_w_in,
    )
    ta_fx_preds[eval_mask] = np.where(
        night[eval_mask],
        matrix[eval_mask][:, 1:] @ full_w_ov[1:],
        matrix[eval_mask][:, 1:] @ full_w_in[1:],
    )
    return np.nan_to_num(preds, nan=0.0, posinf=0.0, neginf=0.0), {
        "intraday_weights": [round(float(v), 6) for v in full_w_in],
        "overnight_weights": [round(float(v), 6) for v in full_w_ov],
        "ta_fx_bps": np.nan_to_num(
            ta_fx_preds, nan=0.0, posinf=0.0, neginf=0.0
        ),
    }


def _train_v2_base_pods(
    dataset: Any,
    *,
    n_jobs: int,
    ohlcv_db_path: Path | str | None = None,
    cutoff_epoch: int | None = None,
    out_dir: Path | str | None = None,
    herat_index: HeratAsOfIndex | None = None,
    horizons: Sequence[str] = REPLAY_HORIZONS,
) -> dict[str, Any]:
    """Train all seven directional V2 pods strictly before ``cutoff_epoch``."""

    fit_rows = np.asarray(dataset.fit_rows, dtype=np.int64)
    val_rows = np.asarray(dataset.val_rows, dtype=np.int64)
    target_horizons = list(horizons)
    bundles: dict[str, Any] = {}
    predictions: dict[str, dict[str, np.ndarray]] = {pod: {} for pod in META_POD_ORDER}

    use_real_pipeline = bool(
        ohlcv_db_path is not None
        and Path(ohlcv_db_path).exists()
        and int(dataset.n_rows) >= 1000
    )
    if use_real_pipeline and fit_rows.size >= 200:
        split_pt = int(0.70 * fit_rows.size)
        fit_es = fit_rows[split_pt:]
        es_start = int(dataset.epochs[int(fit_es[0])])
        fit_tr = fit_rows[dataset.epochs[fit_rows] <= (es_start - 86_400)]
        if fit_tr.size < 40 or fit_es.size < 20:
            fit_tr, fit_es = fit_rows, val_rows
    else:
        fit_tr, fit_es = fit_rows, val_rows

    offer_bundle = train_offer_microstructure_bundle(
        dataset.offer_X,
        dataset.targets,
        dataset.overnight,
        dataset.matured,
        fit_tr,
        fit_es,
        horizons=POD_HORIZONS,
        n_jobs=int(n_jobs),
        feature_names=dataset.offer_names,
    )
    bundles["offer_microstructure_pod"] = offer_bundle
    predictions["offer_microstructure_pod"] = _offer_predictions(
        offer_bundle, dataset.offer_X, dataset.overnight, target_horizons
    )

    regime_time_bundle = train_regime_time_bundle(
        dataset.calendar,
        dataset.targets,
        fit_tr,
        fit_es,
        overnight=dataset.overnight,
        matured=dataset.matured,
        horizons=POD_HORIZONS,
        n_jobs=int(n_jobs),
    )
    bundles["regime_time_pod"] = regime_time_bundle
    predictions["regime_time_pod"] = _regime_time_predictions(
        dataset, regime_time_bundle, target_horizons
    )

    leadlag_bundle = train_cross_asset_leadlag_bundle(
        dataset.leadlag_X,
        dataset.targets,
        dataset.overnight,
        dataset.matured,
        fit_tr,
        fit_es,
        horizons=POD_HORIZONS,
        n_jobs=int(n_jobs),
        feature_names=dataset.leadlag_names,
    )
    bundles["cross_asset_leadlag_pod"] = leadlag_bundle
    predictions["cross_asset_leadlag_pod"] = _leadlag_predictions(
        leadlag_bundle,
        dataset.leadlag_X,
        target_horizons,
        overnight=dataset.overnight,
    )

    ta_signals: dict[str, dict[str, np.ndarray]] = {}
    ta_notes: dict[str, Any] = {}
    eff_cutoff = (
        int(cutoff_epoch)
        if cutoff_epoch is not None and int(cutoff_epoch) > 0
        else (int(dataset.epochs[-1]) + 1 if dataset.n_rows else 0)
    )
    if use_real_pipeline:
        try:
            ta_signals, ta_notes = _load_or_compute_frozen_ta_signals(
                ohlcv_db_path,  # type: ignore[arg-type]
                dataset,
                target_horizons,
                cutoff_epoch=eff_cutoff,
                fit_rows=fit_rows,
                val_rows=val_rows,
                n_jobs=int(n_jobs),
                out_dir=out_dir,
            )
        except Exception as exc:  # noqa: BLE001 - fall back to aux pods if TA fails
            ta_signals = {}
            ta_notes["error"] = f"{type(exc).__name__}: {exc}"

    if use_real_pipeline and ta_signals:
        stat_X = _stationary_snapshot_matrix(dataset)
        if stat_X is None:
            stat_X = np.column_stack(
                [
                    _column_subset(
                        dataset.leadlag_names, dataset.leadlag_X, BUBBLE_AUX_FEATURES
                    ),
                    dataset.bubble_bps,
                ]
            )
        bubble_bundles: dict[str, Any] = {}
        anchor_weights: dict[str, Any] = {}
        ta_fx_by_horizon: dict[str, np.ndarray] = {}
        bubble_shrinkage: dict[str, float] = {}
        _ = herat_index
        for horizon in target_horizons:
            if horizon not in ta_signals:
                continue
            b_target = _horizon_bubble_target(dataset, horizon)
            matured_h = np.asarray(
                dataset.matured.get(horizon, np.ones(dataset.n_rows, dtype=bool)),
                dtype=bool,
            )
            tr_rows = fit_tr[matured_h[fit_tr]]
            va_rows = fit_es[matured_h[fit_es]]
            if tr_rows.size >= 30:
                model = fit_lightgbm_l1(
                    stat_X[tr_rows],
                    b_target[tr_rows],
                    X_val=stat_X[va_rows] if va_rows.size >= 20 else None,
                    y_val=b_target[va_rows] if va_rows.size >= 20 else None,
                    seed=11,
                    n_jobs=int(n_jobs),
                )
                b_raw = np.nan_to_num(
                    np.asarray(model.predict(stat_X), dtype=np.float64), nan=0.0
                )
                y_ret = np.nan_to_num(
                    np.asarray(dataset.targets.get(horizon, np.zeros(dataset.n_rows)), dtype=np.float64),
                    nan=0.0,
                )
                best_alpha = 0.0
                if va_rows.size >= 20:
                    best_mae = float(np.mean(np.abs(y_ret[va_rows])))
                    for alpha_cand in np.linspace(0.0, 1.0, 21):
                        cand_mae = float(
                            np.mean(np.abs(alpha_cand * b_raw[va_rows] - y_ret[va_rows]))
                        )
                        if cand_mae < best_mae - 1e-9:
                            best_mae = cand_mae
                            best_alpha = float(alpha_cand)
                else:
                    best_alpha = 0.2
                b_pred = best_alpha * b_raw
                bubble_bundles[horizon] = model
                bubble_shrinkage[horizon] = round(best_alpha, 4)
            else:
                b_pred = np.zeros(dataset.n_rows, dtype=np.float64)
                bubble_shrinkage[horizon] = 0.0
            predictions["bubble_pod"][horizon] = b_pred

            ta_h = ta_signals[horizon]
            predictions["structure_global_pod"][horizon] = np.nan_to_num(
                np.asarray(ta_h["xau_lgb"], dtype=np.float64), nan=0.0
            )
            predictions["herat_pod"][horizon] = 0.5 * np.nan_to_num(
                np.asarray(ta_h["her_lgb"], dtype=np.float64), nan=0.0
            ) + 0.5 * np.nan_to_num(
                np.asarray(ta_h["herat_ens"], dtype=np.float64), nan=0.0
            )

            anchor_pred, joint_w = _fit_joint_v2_meta_oof_and_eval(
                dataset=dataset,
                horizon=horizon,
                bubble_delta=b_pred,
                ta=ta_h,
                fit_rows=fit_es,
                val_rows=val_rows,
            )
            predictions["price_anchor_pod"][horizon] = anchor_pred
            ta_fx_arr = joint_w.pop("ta_fx_bps", None)
            anchor_weights[horizon] = joint_w
            if ta_fx_arr is not None:
                ta_fx_by_horizon[horizon] = np.asarray(ta_fx_arr, dtype=np.float64)

        # "30m" is not present in JOINT_HORIZON_PAIRS: derive it exactly like the
        # live ``price_anchor_pod`` (``pods.py``): ``0.5 * ta_fx_60m`` plus
        # ``0.20 * bubble_30m``, where the other pods scale their 60m forecast by
        # ``0.55``.
        for horizon in target_horizons:
            if horizon in predictions["price_anchor_pod"]:
                continue
            ref = "60m" if "60m" in predictions["price_anchor_pod"] else None
            if ref is not None:
                for pod_name in (
                    "bubble_pod",
                    "structure_global_pod",
                    "herat_pod",
                ):
                    predictions[pod_name][horizon] = 0.55 * predictions[pod_name][ref]
                ta_fx_ref = ta_fx_by_horizon.get(ref)
                if ta_fx_ref is not None:
                    predictions["price_anchor_pod"][horizon] = (
                        0.5 * ta_fx_ref + 0.20 * predictions["bubble_pod"][horizon]
                    )
                else:
                    predictions["price_anchor_pod"][horizon] = (
                        0.55 * predictions["price_anchor_pod"][ref]
                    )

        bundles["bubble_pod"] = {
            "models": bubble_bundles,
            "shrinkage": bubble_shrinkage,
            "source": "stationary_bubble_lgb",
        }
        bundles["herat_pod"] = {"source": "frozen_ta_her_lgb_ens", "notes": ta_notes}
        bundles["structure_global_pod"] = {"source": "frozen_ta_xau_lgb"}
        bundles["price_anchor_pod"] = {"joint_v2_meta_weights": anchor_weights}
        return {
            "bundles": bundles,
            "predictions": predictions,
            "ta_notes": ta_notes,
        }

    bubble_matrix = np.column_stack(
        [
            _column_subset(
                dataset.leadlag_names, dataset.leadlag_X, BUBBLE_AUX_FEATURES
            ),
            dataset.bubble_bps,
        ]
    )
    herat_matrix = _column_subset(
        dataset.leadlag_names, dataset.leadlag_X, HERAT_AUX_FEATURES
    )
    xau_matrix = _column_subset(
        dataset.leadlag_names, dataset.leadlag_X, XAU_AUX_FEATURES
    )

    for pod_name, matrix, seed in (
        ("bubble_pod", bubble_matrix, 11),
        ("herat_pod", herat_matrix, 21),
        ("structure_global_pod", xau_matrix, 31),
    ):
        result = _fit_aux_pod(
            matrix,
            dataset.targets,
            dataset.overnight,
            dataset.matured,
            fit_rows,
            val_rows,
            horizons=POD_HORIZONS,
            n_jobs=int(n_jobs),
            seed=seed,
        )
        bundles[pod_name] = result
        for horizon, values in (result.get("predictions") or {}).items():
            predictions[pod_name][horizon] = values

    anchor_kappa = _fit_parity_anchor(dataset.bubble_bps, dataset.targets, fit_rows)
    bundles["price_anchor_pod"] = {"kappa": anchor_kappa}
    for horizon in target_horizons:
        predictions["price_anchor_pod"][horizon] = (
            -_safe_float(anchor_kappa.get(horizon)) * dataset.bubble_bps
        )
    return {
        "bundles": bundles,
        "predictions": predictions,
        "anchor_kappa": anchor_kappa,
    }


def _fit_val_scenario_priors_by_conflict(
    dataset: Any,
    predictions: Mapping[str, Mapping[str, np.ndarray]],
    meta_bundle: Mapping[str, Any],
    horizons: Sequence[str],
) -> dict[str, dict[str, list[float]]]:
    """Fit empirical Scenario A/B/C priors per conflict group strictly on ``val_rows``."""

    val_rows = np.asarray(dataset.val_rows, dtype=np.int64)
    bars_map = getattr(dataset, "bars_by_asset", None) or {}
    herat_series = _bars_series(bars_map.get("HERAT_PAPER_TOMORROW"))
    xau_series = _bars_series(bars_map.get("XAUUSD"))
    counts: dict[str, dict[str, np.ndarray]] = {
        str(horizon): {grp: np.zeros(3, dtype=np.float64) for grp in CONFLICT_PRIOR_PROBS}
        for horizon in horizons
    }
    first_horizon = str(horizons[0]) if horizons else "60m"
    for row_val in val_rows:
        row = int(row_val)
        origin = _safe_float(dataset.absh_close[row])
        if origin <= 0.0:
            continue
        epoch = int(dataset.epochs[row])
        parity = _safe_float(dataset.parity_toman[row]) or origin
        regime_code = MARKET_REGIMES[int(dataset.regime_codes[row])]
        anchor_first = _safe_float(
            (predictions.get("price_anchor_pod") or {}).get(first_horizon, np.zeros(row + 1))[row]
            if first_horizon in (predictions.get("price_anchor_pod") or {})
            else 0.0
        )
        ctx = _eval_market_ctx(
            dataset,
            row,
            epoch=epoch,
            origin=origin,
            parity=parity,
            anchor_bps=anchor_first,
            herat_series=herat_series,
            xau_series=xau_series,
        )
        signals: list[PodSignal] = []
        valid_horizons: list[str] = []
        for horizon in horizons:
            h_str = str(horizon)
            actual_arr = dataset.targets.get(h_str)
            if actual_arr is None or not math.isfinite(_safe_float(actual_arr[row], float("nan"))):
                continue
            matured_h = np.asarray(
                (getattr(dataset, "matured", None) or {}).get(
                    h_str, np.ones(int(dataset.n_rows), dtype=bool)
                ),
                dtype=bool,
            )
            if not bool(matured_h[row]):
                continue
            valid_horizons.append(h_str)
            signals.append(_regime_signal(dataset, row, h_str, epoch))
            for pod in META_POD_ORDER:
                arr = (predictions.get(pod) or {}).get(h_str)
                val_bps = _safe_float(arr[row]) if arr is not None else 0.0
                signals.append(
                    _make_signal(
                        epoch=epoch,
                        pod=pod,
                        horizon=h_str,
                        bps=val_bps,
                        sigma_bps=max(abs(val_bps) * 0.6, 6.0),
                        origin=origin,
                        evidence={"source": "val_calibration", "regime": regime_code},
                        regime=regime_code,
                    )
                )
        if not valid_horizons:
            continue
        res = synthesize_central_layer1(
            epoch,
            signals,
            [PodHealth(pod_name=sig.pod_name, status="OK") for sig in signals],
            market_ctx=ctx,
            meta_bundle=meta_bundle,
        )
        by_h = {str(pack.horizon): pack for pack in (res.get("packs") or [])}
        for h_str in valid_horizons:
            pack = by_h.get(h_str)
            if pack is None:
                continue
            actual_bps = float(dataset.targets[h_str][row])
            actual_price = origin * math.exp(actual_bps / BPS)
            winner = _winning_scenario(pack.scenarios, actual_price)
            if winner in SCENARIO_IDS:
                idx_w = SCENARIO_IDS.index(winner)
                grp = _conflict_group(pack.conflict_state)
                counts[h_str][grp][idx_w] += 1.0

    out: dict[str, dict[str, list[float]]] = {}
    mass = float(META_SCENARIO_PRIOR_MASS)
    for horizon in horizons:
        h_str = str(horizon)
        h_out: dict[str, list[float]] = {}
        for grp, prior in CONFLICT_PRIOR_PROBS.items():
            cnt = counts[h_str][grp]
            shrunk = (cnt + mass * np.asarray(prior, dtype=np.float64)) / (
                float(cnt.sum()) + mass
            )
            p0 = max(float(shrunk[0]), 1e-4)
            p1 = min(max(float(shrunk[1]), 1e-4), p0)
            p2 = min(max(float(shrunk[2]), 1e-4), p1)
            normed = normalize_probabilities([p0, p1, p2])
            h_out[grp] = [round(float(v), 4) for v in normed]
        out[h_str] = h_out
    return out


def _val_conflict_scores(
    predictions: Mapping[str, Mapping[str, np.ndarray]],
    horizon: str,
    val_rows: np.ndarray,
    n_rows: int,
) -> np.ndarray:
    """Real Layer-1 ``conflict_score`` for every val row (train == live)."""

    from core.market_intelligence.pod_orchestrator.central_layer1 import (
        BUBBLE_WEIGHTS,
        EXTERNAL_WEIGHTS,
        detect_conflict,
    )

    rows = np.asarray(val_rows, dtype=np.int64)

    def _force(weights: Mapping[str, float]) -> np.ndarray:
        total = 0.0
        acc = np.zeros(rows.size, dtype=np.float64)
        for pod_name, weight in weights.items():
            values = predictions.get(pod_name, {}).get(horizon)
            if values is None:
                continue
            arr = np.asarray(values, dtype=np.float64)
            if arr.size != int(n_rows):
                continue
            acc += float(weight) * np.nan_to_num(arr[rows], nan=0.0)
            total += float(weight)
        return acc / total if total > 0.0 else acc

    bubble_force = _force(BUBBLE_WEIGHTS)
    external_force = _force(EXTERNAL_WEIGHTS)
    return np.asarray(
        [
            float(detect_conflict(float(bubble), float(external))[1])
            for bubble, external in zip(bubble_force, external_force)
        ],
        dtype=np.float64,
    )


def _val_meta_bundle(
    dataset: Any,
    predictions: Mapping[str, Mapping[str, np.ndarray]],
    *,
    horizons: Sequence[str],
    bundle_path: Path | str | None = None,
) -> dict[str, Any]:
    """Train ``central_meta_v2`` strictly on ``val_rows`` OOS predictions."""

    val_rows = np.asarray(dataset.val_rows, dtype=np.int64)
    base_preds: dict[str, np.ndarray] = {}
    actual: dict[str, np.ndarray] = {}
    night: dict[str, np.ndarray] = {}
    conflict_scores: dict[str, np.ndarray] = {}
    horizon_target_epochs: dict[str, np.ndarray] = {}
    dataset_epochs = np.asarray(dataset.epochs, dtype=np.int64)
    dataset_target_epochs = getattr(dataset, "target_epochs", None) or {}
    for horizon in horizons:
        columns = [
            np.asarray(predictions.get(pod, {}).get(horizon, np.zeros(dataset.n_rows)))
            for pod in META_POD_ORDER
        ]
        matrix = np.column_stack(columns)
        target = np.asarray(
            dataset.targets.get(horizon, np.zeros(dataset.n_rows)), dtype=np.float64
        )
        matured_h = np.asarray(
            (getattr(dataset, "matured", None) or {}).get(
                horizon, np.ones(dataset.n_rows, dtype=bool)
            ),
            dtype=bool,
        )
        base_preds[horizon] = matrix[val_rows]
        # Unmatured labels are 0.0 placeholders, so they must never reach the
        # meta-router's validation MAE / shrinkage / residual bands.
        actual[horizon] = np.where(matured_h, target, np.nan)[val_rows]
        night[horizon] = np.asarray(
            dataset.overnight.get(horizon, np.zeros(dataset.n_rows, dtype=bool)),
            dtype=bool,
        )[val_rows]
        conflict_scores[horizon] = _val_conflict_scores(
            predictions, horizon, val_rows, dataset.n_rows
        )
        if horizon in dataset_target_epochs:
            horizon_target_epochs[horizon] = np.asarray(
                dataset_target_epochs[horizon], dtype=np.int64
            )[val_rows]
    bundle = train_central_meta_v2_bundle(
        base_preds=base_preds,
        regime_probs=np.asarray(dataset.regime_probs, dtype=np.float64)[val_rows],
        regime_codes=np.asarray(dataset.regime_codes, dtype=np.int64)[val_rows],
        vol_scale=np.asarray(dataset.vol_scale, dtype=np.float64)[val_rows],
        crosses_overnight=night,
        actual_ret_bps=actual,
        conflict_score=conflict_scores,
        horizons=list(horizons),
        bundle_path=None,
        origin_epochs=dataset_epochs[val_rows],
        target_epochs=horizon_target_epochs,
    )
    bundle["scenario_priors_by_conflict"] = _fit_val_scenario_priors_by_conflict(
        dataset, predictions, bundle, horizons
    )
    if bundle_path is not None:
        bundle["bundle_path"] = _write_bundle(bundle_path, bundle)
    return bundle



def _regime_signal(
    dataset: Any, row: int, horizon: str, epoch: int
) -> PodSignal:
    code = MARKET_REGIMES[int(dataset.regime_codes[row])]
    probs = np.asarray(dataset.regime_probs[row], dtype=np.float64)
    return PodSignal(
        tick_epoch=int(epoch),
        pod_name="market_regime_pod",
        horizon=str(horizon),
        status="OK",
        direction="FLAT",
        strength=0.0,
        confidence=0.6,
        pred_bps=0.0,
        pred_toman=0.0,
        p10_bps=0.0,
        p50_bps=0.0,
        p90_bps=0.0,
        regime=code,
        source_bar_epoch=int(epoch),
        freshness_sec=0,
        latency_ms=0.0,
        evidence={
            "regime_code": code,
            "regime_fa": MARKET_REGIME_LABELS_FA.get(code, ""),
            "probabilities": {
                name: round(float(probs[position]), 4)
                for position, name in enumerate(MARKET_REGIMES)
            },
            "vol_scale": round(_safe_float(dataset.vol_scale[row]), 4),
            "vol_ratio": round(
                _safe_float(dataset.regime_feats["vol_ratio"][row]), 4
            ),
            "z_trend_4h": round(
                _safe_float(dataset.regime_feats["z_trend_4h"][row]), 4
            ),
            "bubble_z_288": round(
                _safe_float(dataset.regime_feats["bubble_z_288"][row]), 4
            ),
            "contextual_pod": True,
        },
    )


def _bars_asof(series: tuple[np.ndarray, np.ndarray] | None, epoch: int) -> float:
    if series is None:
        return 0.0
    epochs, closes = series
    if epochs.size == 0:
        return 0.0
    position = int(np.searchsorted(epochs, int(epoch), side="right")) - 1
    if position < 0:
        return 0.0
    return float(closes[position])


def _bars_series(bars: AssetBars | None) -> tuple[np.ndarray, np.ndarray] | None:
    if bars is None or bars.n_bars == 0:
        return None
    epochs = np.asarray(bars.bar_epoch, dtype=np.int64)
    closes = np.asarray(bars.close, dtype=np.float64)
    keep = np.isfinite(closes) & (closes > 0.0)
    return epochs[keep], closes[keep]


def _eval_market_ctx(
    dataset: Any,
    row: int,
    *,
    epoch: int,
    origin: float,
    parity: float,
    anchor_bps: float,
    herat_series: tuple[np.ndarray, np.ndarray] | None,
    xau_series: tuple[np.ndarray, np.ndarray] | None,
) -> dict[str, Any]:
    code = MARKET_REGIMES[int(dataset.regime_codes[row])]
    probs = np.asarray(dataset.regime_probs[row], dtype=np.float64)
    low, high = _trailing_range(dataset.epochs, dataset.absh_close, epoch)
    return {
        "origin_abshodeh_toman": origin,
        "origin_parity_toman": parity if parity > 0.0 else origin,
        "origin_herat_toman": _bars_asof(herat_series, epoch),
        "origin_xauusd": _bars_asof(xau_series, epoch),
        "start_bubble_bps": _safe_float(dataset.bubble_bps[row]),
        "anchor_price_toman": origin * math.exp(anchor_bps / BPS)
        if origin > 0.0
        else 0.0,
        "support_price_toman": low,
        "resistance_price_toman": high,
        "market_regime": code,
        "market_regime_fa": MARKET_REGIME_LABELS_FA.get(code, ""),
        "regime_probabilities": {
            name: round(float(probs[position]), 4)
            for position, name in enumerate(MARKET_REGIMES)
        },
        "vol_scale": _safe_float(dataset.vol_scale[row], 1.0),
        "session_fa": "",
    }



def _score_eval_rows(
    dataset: Any,
    *,
    cutoff_epoch: int,
    horizons: Sequence[str],
    price_grid: Mapping[tuple[int, str], Mapping[str, float]],
    actuals: Mapping[tuple[int, str], float],
    herat_index: HeratAsOfIndex,
    predictions: Mapping[str, Mapping[str, np.ndarray]],
    meta_bundle: Mapping[str, Any],
) -> dict[str, Any]:
    """Score every untouched ``eval_rows`` bar for V2, V1 and every ablation."""

    row_index = {int(epoch): position for position, epoch in enumerate(dataset.epochs)}
    herat_series = _bars_series(dataset.bars_by_asset.get("HERAT_PAPER_TOMORROW"))
    xau_series = _bars_series(dataset.bars_by_asset.get("XAUUSD"))
    weights_table = meta_bundle.get("weights_by_regime") or {}
    global_table = meta_bundle.get("global_weights") or {}
    betas_table = meta_bundle.get("residual_betas_by_regime") or {}
    global_betas_table = meta_bundle.get("global_residual_betas") or {}

    v2_rows: list[dict[str, Any]] = []
    v1_rows: list[dict[str, Any]] = []
    pairs: dict[str, list[tuple[float, float]]] = {}
    loo_pairs: dict[str, list[tuple[float, float]]] = {pod: [] for pod in META_POD_ORDER}
    regime_rows: dict[str, list[dict[str, Any]]] = {}
    regime_pairs: dict[str, dict[str, list[tuple[float, float]]]] = {}
    herat_status = {"OK": 0, "STALE": 0, "DEGRADED": 0}
    skipped_pre_cutoff = 0
    skipped_unmatured = 0
    missing_context = 0

    target_epochs_map = getattr(dataset, "target_epochs", None) or {}
    matured_map = getattr(dataset, "matured", None) or {}
    n_ds = int(getattr(dataset, "n_rows", len(dataset.epochs)))
    eval_valid_by_h: dict[str, np.ndarray] = {}
    for raw_h in horizons:
        h_key = str(raw_h)
        t_ep_arr = target_epochs_map.get(h_key)
        if t_ep_arr is not None and np.asarray(t_ep_arr).size == n_ds:
            # Post-cutoff eval rows must be checked against exact elapsed-time
            # maturity (``target_epochs > 0``), NOT ``dataset.matured`` which
            # ANDs in ``snapshot_matured`` (strictly <= cutoff_epoch for fit/val).
            eval_valid_by_h[h_key] = np.asarray(t_ep_arr, dtype=np.int64) > 0
        else:
            eval_valid_by_h[h_key] = np.asarray(
                matured_map.get(h_key, np.ones(n_ds, dtype=bool)), dtype=bool
            )

    for epoch, horizon in sorted(price_grid):
        if int(epoch) <= int(cutoff_epoch):
            skipped_pre_cutoff += 1
            continue
        actual_price = _safe_float(actuals.get((epoch, horizon)))
        if actual_price <= 0.0:
            continue
        row = row_index.get(int(epoch))
        if row is None:
            missing_context += 1
            continue
        valid_eval = eval_valid_by_h.get(str(horizon))
        if valid_eval is not None and not bool(valid_eval[row]):
            # The horizon never actually printed inside the accepted slip, so
            # this cell has no honest realised label to score.
            skipped_unmatured += 1
            continue
        origin = _safe_float(dataset.absh_close[row])
        if origin <= 0.0:
            missing_context += 1
            continue
        parity = _safe_float(dataset.parity_toman[row]) or origin
        actual_bps = _bps_change(actual_price, origin)
        regime_code = MARKET_REGIMES[int(dataset.regime_codes[row])]
        row_predictions = {
            pod: _safe_float(predictions[pod][horizon][row])
            for pod in META_POD_ORDER
            if horizon in predictions.get(pod, {})
        }
        v1_predictions = dict(price_grid.get((int(epoch), horizon)) or {})
        joint_price = _safe_float(v1_predictions.get(JOINT_MODEL))
        joint_bps = _bps_change(joint_price, origin) if joint_price > 0.0 else _safe_float(row_predictions.get("price_anchor_pod"))
        if joint_price > 0.0:
            row_predictions["price_anchor_pod"] = joint_bps
        anchor_bps = _safe_float(row_predictions.get("price_anchor_pod"))
        ctx = _eval_market_ctx(
            dataset,
            row,
            epoch=epoch,
            origin=origin,
            parity=parity,
            anchor_bps=anchor_bps,
            herat_series=herat_series,
            xau_series=xau_series,
        )

        v2_signals: list[PodSignal] = [_regime_signal(dataset, row, horizon, epoch)]
        for pod, value in row_predictions.items():
            v2_signals.append(
                _make_signal(
                    epoch=epoch,
                    pod=pod,
                    horizon=horizon,
                    bps=value,
                    sigma_bps=max(abs(value) * 0.6, 6.0),
                    origin=origin,
                    evidence={"source": "replay_v2_fit_rows", "regime": regime_code},
                    regime=regime_code,
                )
            )
        v2_result = synthesize_central_layer1(
            epoch,
            v2_signals,
            [PodHealth(pod_name=signal.pod_name, status="OK") for signal in v2_signals],
            market_ctx=ctx,
            meta_bundle=meta_bundle,
        )
        v2_pack = next(
            (item for item in v2_result["packs"] if item.horizon == horizon), None
        )
        if v2_pack is None:
            continue


        herat_bps, herat_state, herat_age = herat_index.blend(int(epoch), horizon)
        herat_status[herat_state] = herat_status.get(herat_state, 0) + 1
        v1_bps_by_pod = {
            "bubble_pod": _bps_change(
                _safe_float(v1_predictions.get("bubble_v1_live")), origin
            ),
            "orderflow_rent_pod": _bps_change(
                _safe_float(v1_predictions.get("offer_seq_hybrid")), origin
            ),
            "structure_global_pod": _bps_change(
                _safe_float(v1_predictions.get("ta_only")), origin
            ),
            "price_anchor_pod": _bps_change(
                _safe_float(v1_predictions.get(JOINT_MODEL)), origin
            ),
            "herat_pod": herat_bps,
        }
        v1_signals = [
            _make_signal(
                epoch=epoch,
                pod=pod,
                horizon=horizon,
                bps=value,
                sigma_bps=max(abs(value) * 0.6, 6.0),
                origin=origin,
                evidence={"source": "replay_parquet_v1"},
                status=herat_state if pod == "herat_pod" else "OK",
            )
            for pod, value in v1_bps_by_pod.items()
        ]
        v1_result = synthesize_central_layer1(
            epoch,
            v1_signals,
            [
                PodHealth(pod_name=signal.pod_name, status=signal.status)
                for signal in v1_signals
            ],
            market_ctx=ctx,
            bubble_weights=V1_BUBBLE_WEIGHTS,
            external_weights=V1_EXTERNAL_WEIGHTS,
        )
        v1_pack = next(
            (item for item in v1_result["packs"] if item.horizon == horizon), None
        )

        v2_row = _score_pack(v2_pack, actual_price, origin)
        v2_row["v2_pred_bps"] = round(
            _bps_change(v2_pack.anchor_price_toman, origin), 4
        )
        v2_row["herat_status"] = herat_state
        v2_row["herat_staleness_sec"] = int(herat_age)
        v2_rows.append(v2_row)
        v1_pred_bps = 0.0
        if v1_pack is not None:
            v1_row = _score_pack(v1_pack, actual_price, origin)
            v1_row["v1_pred_bps"] = round(
                _bps_change(v1_pack.anchor_price_toman, origin), 4
            )
            v1_pred_bps = float(v1_row["v1_pred_bps"])
            v1_rows.append(v1_row)
        v2_weights = (weights_table.get(horizon) or {}).get(regime_code) or (
            global_table.get(horizon) or {}
        )
        v2_betas = (betas_table.get(horizon) or {}).get(regime_code) or (
            global_betas_table.get(horizon) or {}
        )
        v2_blend_bps = _weighted_meta_bps(
            row_predictions, v2_weights, residual_betas=v2_betas
        )
        pairs.setdefault("pod_v2_meta_router", []).append((v2_blend_bps, actual_bps))
        if v1_pack is not None:
            pairs.setdefault("pod_v1_baseline", []).append((v1_pred_bps, actual_bps))
        pairs.setdefault(JOINT_MODEL, []).append((joint_bps, actual_bps))
        for pod, value in row_predictions.items():
            pairs.setdefault(pod, []).append((value, actual_bps))
        for pod in META_POD_ORDER:
            loo_pairs[pod].append(
                (
                    _weighted_meta_bps(
                        row_predictions,
                        v2_weights,
                        drop=pod,
                        residual_betas=v2_betas,
                    ),
                    actual_bps,
                )
            )

        regime_rows.setdefault(regime_code, []).append(v2_row)
        bucket = regime_pairs.setdefault(regime_code, {})
        bucket.setdefault("pod_v2_meta_router", []).append((v2_blend_bps, actual_bps))
        if v1_pack is not None:
            bucket.setdefault("pod_v1_baseline", []).append((v1_pred_bps, actual_bps))
        bucket.setdefault(JOINT_MODEL, []).append((joint_bps, actual_bps))

    return {
        "v2_rows": v2_rows,
        "v1_rows": v1_rows,
        "pairs": pairs,
        "loo_pairs": loo_pairs,
        "regime_rows": regime_rows,
        "regime_pairs": regime_pairs,
        "herat_status": herat_status,
        "skipped_pre_cutoff_rows": skipped_pre_cutoff,
        "skipped_unmatured_rows": skipped_unmatured,
        "missing_frozen_context_rows": missing_context,
    }



# ---------------------------------------------------------------------------
# Replay entry point
# ---------------------------------------------------------------------------


def _aggregate_groups(
    rows: Sequence[Mapping[str, Any]], groups: Mapping[str, Sequence[str]]
) -> dict[str, Any]:
    return {
        name: _aggregate_scoreboard(
            [row for row in rows if row.get("conflict_state") in states]
        )
        for name, states in groups.items()
    }


def run_pod_replay_10d(
    *,
    output_dir: Path | str = DEFAULT_POD_OUTPUT_DIR,
    cutoff_epoch: int = REPLAY_CUTOFF_EPOCH,
    horizons: Sequence[str] = REPLAY_HORIZONS,
    ohlcv_db_path: Path | str = DEFAULT_OHLCV_DB,
    bubble_parquet_path: Path | str = DEFAULT_BUBBLE_PARQUET,
    herat_parquet_path: Path | str = DEFAULT_HERAT_PARQUET,
    bubble_snapshot_path: Path | str = DEFAULT_BUBBLE_SNAPSHOT,
    n_jobs: int = 4,
) -> dict[str, Any]:
    """Strict zero-leakage V2 10-day OOS replay with full V1 / pod ablations."""

    started = time.perf_counter()
    out_dir = Path(output_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    json_path = out_dir / "pod_replay_10d_report.json"
    md_path = out_dir / "pod_replay_10d_report.md"
    report: dict[str, Any] = {
        "generated_at_utc": utc_now_iso(),
        "schema_version": "pod_bus_v2",
        "cutoff_epoch": int(cutoff_epoch),
        "horizons": list(horizons),
        "uniform_brier_baseline": round(2.0 / 3.0, 4),
    }

    try:
        dataset = build_pod_dataset_from_snapshot(
            bubble_snapshot_path,
            ohlcv_db_path=ohlcv_db_path,
            cutoff_epoch=int(cutoff_epoch),
            horizons=POD_HORIZONS,
        )
        price_grid, actuals = _load_price_grid(
            bubble_parquet_path,
            ("bubble_v1_live", "offer_seq_hybrid", "ta_only", JOINT_MODEL),
            horizons,
        )
        herat_index = HeratAsOfIndex(herat_parquet_path, horizons)
    except Exception as exc:  # noqa: BLE001 - report the failure, never raise
        report["status"] = "FAILED"
        report["error"] = f"{type(exc).__name__}: {exc}"
        write_json_atomic(json_path, report)
        md_path.write_text(
            "# 10-day V2 pod replay\n\nReplay failed: " + report["error"] + "\n",
            encoding="utf-8",
        )
        return report

    try:
        trained = _train_v2_base_pods(
            dataset,
            n_jobs=int(n_jobs),
            ohlcv_db_path=ohlcv_db_path,
            cutoff_epoch=int(cutoff_epoch),
            out_dir=out_dir,
            herat_index=herat_index,
            horizons=horizons,
        )
    except Exception as exc:  # noqa: BLE001
        report["status"] = "FAILED"
        report["error"] = f"base pod training failed: {type(exc).__name__}: {exc}"
        write_json_atomic(json_path, report)
        md_path.write_text(
            "# 10-day V2 pod replay\n\nReplay failed: " + report["error"] + "\n",
            encoding="utf-8",
        )
        return report

    predictions = trained["predictions"]
    meta_bundle: dict[str, Any] = {}
    meta_error = ""
    try:
        meta_bundle = _val_meta_bundle(
            dataset,
            predictions,
            horizons=horizons,
            bundle_path=out_dir / "central_meta_v2_bundle_replay.pkl",
        )
    except Exception as exc:  # noqa: BLE001 - fall back to anchor-only weights
        meta_error = f"{type(exc).__name__}: {exc}"

    scored = _score_eval_rows(
        dataset,
        cutoff_epoch=int(cutoff_epoch),
        horizons=horizons,
        price_grid=price_grid,
        actuals=actuals,
        herat_index=herat_index,
        predictions=predictions,
        meta_bundle=meta_bundle,
    )

    groups = {
        "ALIGNED": ("ALIGNED_BULL", "ALIGNED_BEAR"),
        "DIVERGENCE": (
            "DIVERGENCE_BUBBLE_UP_DOLLAR_DOWN",
            "DIVERGENCE_BUBBLE_DOWN_DOLLAR_UP",
        ),
        "NEUTRAL": ("NEUTRAL_RANGE",),
    }
    v2_rows = scored["v2_rows"]
    v1_rows = scored["v1_rows"]
    report["status"] = "OK" if v2_rows else "EMPTY"
    report["n_rows"] = len(v2_rows)
    report["n_v1_rows"] = len(v1_rows)
    report["skipped_pre_cutoff_rows"] = scored["skipped_pre_cutoff_rows"]
    report["skipped_unmatured_rows"] = scored["skipped_unmatured_rows"]
    report["missing_frozen_context_rows"] = scored["missing_frozen_context_rows"]
    report["overall"] = _aggregate_scoreboard(v2_rows)
    report["by_horizon"] = {
        horizon: _aggregate_scoreboard(
            [row for row in v2_rows if row["horizon"] == horizon]
        )
        for horizon in horizons
    }
    report["by_conflict_state"] = _aggregate_groups(v2_rows, groups)
    report["conflict_mix"] = {
        state: int(sum(1 for row in v2_rows if row["conflict_state"] == state))
        for state in groups["ALIGNED"] + groups["DIVERGENCE"] + groups["NEUTRAL"]
    }
    overall_brier = report["overall"].get("mean_scenario_brier")
    report["brier_edge_vs_uniform"] = (
        round(float(report["uniform_brier_baseline"]) - float(overall_brier), 4)
        if overall_brier is not None
        else None
    )


    pairs = scored["pairs"]
    models_comparison = {
        model: _model_metrics(values) for model, values in sorted(pairs.items())
    }
    report["models_comparison"] = models_comparison
    v2_block = {
        **models_comparison.get("pod_v2_meta_router", {}),
        "scenario": report["overall"],
        "meta_model_version": "central_meta_v2",
    }
    v1_block = {
        **models_comparison.get("pod_v1_baseline", {}),
        "scenario": _aggregate_scoreboard(v1_rows),
        "meta_model_version": "layer1_v1",
    }
    joint_block = dict(models_comparison.get(JOINT_MODEL, {}))
    delta_mae = None
    if v2_block.get("mae_bps") is not None and v1_block.get("mae_bps") is not None:
        delta_mae = round(
            float(v1_block["mae_bps"]) - float(v2_block["mae_bps"]), 4
        )
    report["v2_vs_v1"] = {
        "pod_v2_meta_router": v2_block,
        "pod_v1_baseline": v1_block,
        JOINT_MODEL: joint_block,
        "delta": {
            "mae_bps_improvement_vs_v1": delta_mae,
            "brier_improvement_vs_v1": _diff(
                (v2_block.get("scenario") or {}).get("mean_scenario_brier"),
                (v1_block.get("scenario") or {}).get("mean_scenario_brier"),
            ),
            "main_hit_rate_improvement_vs_v1": _diff(
                (v1_block.get("scenario") or {}).get("main_hit_rate"),
                (v2_block.get("scenario") or {}).get("main_hit_rate"),
            ),
            "band_coverage_improvement_vs_v1": _diff(
                (v1_block.get("scenario") or {}).get("main_band_coverage"),
                (v2_block.get("scenario") or {}).get("main_band_coverage"),
            ),
        },
    }
    report["per_regime"] = {
        regime: {
            "label_fa": MARKET_REGIME_LABELS_FA.get(regime, ""),
            "scenario": _aggregate_scoreboard(rows),
            "models": {
                model: _model_metrics(values)
                for model, values in (scored["regime_pairs"].get(regime) or {}).items()
            },
        }
        for regime, rows in sorted(scored["regime_rows"].items())
    }
    report["pod_ablations"] = {
        pod: {
            "single_pod": models_comparison.get(pod, _model_metrics([])),
            "leave_one_out": _model_metrics(scored["loo_pairs"].get(pod, [])),
        }
        for pod in META_POD_ORDER
    }
    report["learned_weights_summary"] = {
        "pod_order": list(META_POD_ORDER),
        "weights_by_regime": meta_bundle.get("weights_by_regime") or {},
        "global_weights": meta_bundle.get("global_weights") or {},
        "validation": meta_bundle.get("validation") or {},
        "conformal": meta_bundle.get("conformal") or {},
        "inner_cv": meta_bundle.get("inner_cv") or {},
        "meta_bundle_path": str(meta_bundle.get("bundle_path") or ""),
        "meta_error": meta_error,
    }
    report["anchor_kappa"] = {
        key: round(_safe_float(value), 6)
        for key, value in (trained.get("anchor_kappa") or {}).items()
    }
    report["herat_lookup"] = {
        **scored["herat_status"],
        "max_staleness_sec": HERAT_MAX_STALENESS_SECONDS,
        "exact_match_removed": True,
    }
    report["leakage_guard"] = {
        "fit_rows_max_epoch": int(dataset.epochs[dataset.fit_rows].max())
        if dataset.fit_rows.size
        else 0,
        "val_rows_min_epoch": int(dataset.epochs[dataset.val_rows].min())
        if dataset.val_rows.size
        else 0,
        "val_rows_max_epoch": int(dataset.epochs[dataset.val_rows].max())
        if dataset.val_rows.size
        else 0,
        "eval_rows_min_epoch": int(dataset.epochs[dataset.eval_rows].min())
        if dataset.eval_rows.size
        else int(cutoff_epoch),
        "cutoff_epoch": int(cutoff_epoch),
        "meta_trained_on": "val_rows_only",
        "base_pods_trained_on": "fit_rows_only",
    }
    report["inputs"] = {
        "bubble_parquet": str(bubble_parquet_path),
        "herat_parquet": str(herat_parquet_path),
        "bubble_snapshot": str(bubble_snapshot_path),
        "ohlcv_db": str(ohlcv_db_path),
    }
    report["elapsed_sec"] = round(time.perf_counter() - started, 2)
    write_json_atomic(json_path, report)
    md_path.write_text(render_replay_report_md(report), encoding="utf-8")
    return report


def _diff(baseline: Any, candidate: Any) -> float | None:
    try:
        return round(float(candidate) - float(baseline), 4)
    except (TypeError, ValueError):
        return None



def _fmt(value: Any, digits: int = 3) -> str:
    if value is None:
        return "-"
    try:
        number = float(value)
    except (TypeError, ValueError):
        return str(value)
    if not math.isfinite(number):
        return "-"
    if abs(number) >= 1_000:
        return f"{number:,.0f}"
    return f"{number:.{digits}f}"


def _metric_rows(block: Mapping[str, Any]) -> list[str]:
    return [
        "| rows | " + str(block.get("n")) + " |",
        "| نرخ برخورد سناریوی اصلی | " + _fmt(block.get("main_hit_rate")) + " |",
        "| نرخ برخورد دو سناریوی اول | " + _fmt(block.get("top2_hit_rate")) + " |",
        "| پوشش باند سناریوی اصلی | " + _fmt(block.get("main_band_coverage")) + " |",
        "| بریر میانگین سناریو | " + _fmt(block.get("mean_scenario_brier")) + " |",
        "| خطای مطلق لنگر (تومان) | " + _fmt(block.get("anchor_mae_toman"), 0) + " |",
        "| خطای مطلق صفر (تومان) | " + _fmt(block.get("zero_mae_toman"), 0) + " |",
        "| مهارت لنگر ٪ | " + _fmt(block.get("anchor_skill_pct"), 2) + " |",
        "| دقت جهت | " + _fmt(block.get("direction_accuracy")) + " |",
    ]



def render_replay_report_md(report: Mapping[str, Any]) -> str:
    """Render the V2 replay report in Persian-first markdown."""

    lines: list[str] = [
        "# گزارش ریپلی ۱۰ روزه پاد اورکستریتور V2",
        "",
        f"- وضعیت: {report.get('status')}",
        f"- برش زمانی (cutoff): {report.get('cutoff_epoch')}",
        f"- افق‌ها: {', '.join(report.get('horizons') or [])}",
        f"- تعداد ردیف ارزیابی V2: {report.get('n_rows')}",
        f"- ردیف‌های قبل از برش (حذف‌شده): {report.get('skipped_pre_cutoff_rows')}",
        f"- ردیف‌های نابالغ (حذف‌شده): {report.get('skipped_unmatured_rows')}",
        f"- مبنای بریر یکنواخت: {report.get('uniform_brier_baseline')}",
        f"- برتری بریر نسبت به یکنواخت: {report.get('brier_edge_vs_uniform')}",
        f"- زمان اجرا (ثانیه): {report.get('elapsed_sec')}",
        "",
        "## عملکرد کلی (V2: ۸ پاد + روتر متا)",
        "",
        "| سنجه | مقدار |",
        "| --- | --- |",
        *_metric_rows(report.get("overall") or {}),
        "",
        "## مقایسه V2 با V1 و Joint V2 Meta",
        "",
        "| مدل | n | MAE (bps) | دقت جهت | بریر سناریو | برخورد سناریوی اصلی |",
        "| --- | --- | --- | --- | --- | --- |",
    ]
    for name, block in (report.get("v2_vs_v1") or {}).items():
        if name == "delta":
            continue
        scenario = block.get("scenario") or {}
        lines.append(
            "| "
            + str(name)
            + " | "
            + str(block.get("n"))
            + " | "
            + _fmt(block.get("mae_bps"))
            + " | "
            + _fmt(block.get("direction_accuracy"))
            + " | "
            + _fmt(scenario.get("mean_scenario_brier"))
            + " | "
            + _fmt(scenario.get("main_hit_rate"))
            + " |"
        )
    delta = (report.get("v2_vs_v1") or {}).get("delta") or {}
    lines.extend(
        [
            "",
            f"- بهبود MAE نسبت به V1: {delta.get('mae_bps_improvement_vs_v1')}",
            f"- بهبود بریر نسبت به V1: {delta.get('brier_improvement_vs_v1')}",
            "- بهبود نرخ برخورد اصلی نسبت به V1: "
            f"{delta.get('main_hit_rate_improvement_vs_v1')}",
            "",
            "## به تفکیک افق",
            "",
        ]
    )
    for horizon, block in (report.get("by_horizon") or {}).items():
        lines.extend(
            [
                f"### {horizon}",
                "",
                "| سنجه | مقدار |",
                "| --- | --- |",
                *_metric_rows(block or {}),
                "",
            ]
        )
    lines.extend(["## به تفکیک رژیم بازار", ""])
    for regime, block in (report.get("per_regime") or {}).items():
        lines.extend(
            [
                f"### {regime} - {block.get('label_fa')}",
                "",
                "| سنجه | مقدار |",
                "| --- | --- |",
                *_metric_rows(block.get("scenario") or {}),
                "",
            ]
        )


    lines.extend(
        [
            "## ابلیشن تک‌پاد و حذف‌تک‌پاد",
            "",
            "| پاد | MAE تک‌پاد (bps) | MAE حذف پاد (bps) | دقت جهت تک‌پاد |",
            "| --- | --- | --- | --- |",
        ]
    )
    for pod, block in (report.get("pod_ablations") or {}).items():
        single = block.get("single_pod") or {}
        loo = block.get("leave_one_out") or {}
        lines.append(
            "| "
            + str(pod)
            + " | "
            + _fmt(single.get("mae_bps"))
            + " | "
            + _fmt(loo.get("mae_bps"))
            + " | "
            + _fmt(single.get("direction_accuracy"))
            + " |"
        )
    weights = report.get("learned_weights_summary") or {}
    pod_order = list(weights.get("pod_order") or [])
    lines.extend(["", "## وزن‌های آموخته‌شده روتر متا", ""])
    for horizon, regimes in (weights.get("weights_by_regime") or {}).items():
        lines.extend(
            [
                f"### {horizon}",
                "",
                "| رژیم | " + " | ".join(pod_order) + " |",
                "| --- | " + " | ".join("---" for _ in pod_order) + " |",
            ]
        )
        for regime, values in (regimes or {}).items():
            lines.append(
                "| "
                + str(regime)
                + " | "
                + " | ".join(_fmt((values or {}).get(pod), 3) for pod in pod_order)
                + " |"
            )
        lines.append("")
    lines.extend(["## به تفکیک وضعیت تعارض", ""])
    for name, block in (report.get("by_conflict_state") or {}).items():
        lines.extend(
            [
                f"### {name}",
                "",
                "| سنجه | مقدار |",
                "| --- | --- |",
                *_metric_rows(block or {}),
                "",
            ]
        )
    lines.extend(
        [
            "## ترکیب وضعیت‌های تعارض",
            "",
            *(
                f"- {key}: {value}"
                for key, value in (report.get("conflict_mix") or {}).items()
            ),
            "",
            "## جست‌وجوی هرات (اصلاح علّی as-of)",
            "",
            *(
                f"- {key}: {value}"
                for key, value in (report.get("herat_lookup") or {}).items()
            ),
            "",
            "## نگهبان نشت داده",
            "",
            *(
                f"- {key}: {value}"
                for key, value in (report.get("leakage_guard") or {}).items()
            ),
            "",
        ]
    )
    return "\n".join(lines) + "\n"

