"""Option B: zero-leakage **multi-fold 20-day** evaluation of the V2 pod bus.

Two complementary suites are produced from the full 104.2-day historical
database (``gpu_v3_snapshot.npz`` + ``herat-abshodeh-ohlcv.sqlite3``):

``walk_forward_20d``
    Primary **causal decision benchmark**.  Three expanding, strictly causal
    20+ day folds over the last ~64 days of history
    (``[t0+40d, t0+60d)``, ``[t0+60d, t0+80d)``, ``[t0+80d, t_end+1)``) with a
    one-day embargo and a four-hour horizon maturity guard.

``block_cv_20d``
    Supplementary 104-day **stress test**: five contiguous ~20.8-day blocks with
    bilateral ``±2d`` purge + label-maturity purge.  Blocks 1-4 cannot be
    strictly causal by construction, and the report labels them as such.

Every fold re-fits the regime thresholds, the seven base pods and the learned
``central_meta_v2`` router on data that strictly precedes the fold's evaluation
window, then scores ``pod_v2_meta_router`` / ``pod_v1_baseline`` /
``joint_v2_meta`` / the seven single pods / seven leave-one-out ablations
against the realised Abshodeh price.
"""

from __future__ import annotations

from datetime import datetime
import math
from pathlib import Path
import time
from typing import Any, Mapping, Sequence

import numpy as np

from core.market_intelligence.bubble_lab_calendar import TEHRAN_TZ
from core.market_intelligence.bubble_ta_finetune_v2 import (
    build_causal_oof_ta_signals,
    fit_lightgbm_l1,
)
from core.market_intelligence.pod_orchestrator.bus import (
    _aggregate_scoreboard,
    write_json_atomic,
)
from core.market_intelligence.pod_orchestrator.central_layer1 import (
    V1_BUBBLE_WEIGHTS,
    V1_EXTERNAL_WEIGHTS,
    synthesize_central_layer1,
)
from core.market_intelligence.pod_orchestrator.central_meta_v2 import META_POD_ORDER
from core.market_intelligence.pod_orchestrator.contracts import (
    DEFAULT_OHLCV_DB,
    DEFAULT_POD_OUTPUT_DIR,
    MARKET_REGIME_LABELS_FA,
    MARKET_REGIMES,
    POD_HORIZONS,
    PodHealth,
    PodSignal,
    utc_now_iso,
)
from core.market_intelligence.pod_orchestrator.replay_10d import (
    BPS,
    BUBBLE_AUX_FEATURES,
    DEFAULT_BUBBLE_SNAPSHOT,
    HERAT_AUX_FEATURES,
    HORIZONS_MINUTES,
    JOINT_MODEL,
    REPLAY_HORIZONS,
    V1_PODS,
    XAU_AUX_FEATURES,
    _bars_series,
    _bps_change,
    _column_subset,
    _eval_market_ctx,
    _fit_aux_pod,
    _fit_joint_v2_meta_oof_and_eval,
    _fit_parity_anchor,
    _horizon_bubble_target,
    _leadlag_predictions,
    _make_signal,
    _model_metrics,
    _offer_predictions,
    _regime_signal,
    _regime_time_predictions,
    _safe_float,
    _score_pack,
    _stationary_snapshot_matrix,
    _val_meta_bundle,
    _weighted_meta_bps,
)
from core.market_intelligence.pod_orchestrator.specialists_v2 import (
    PodDataset,
    build_calendar_context,
    build_pod_dataset_from_snapshot,
    classify_regime_series,
    fit_regime_thresholds,
    train_cross_asset_leadlag_bundle,
    train_offer_microstructure_bundle,
    train_regime_time_bundle,
)

DAY = 86_400
EMBARGO = 86_400
DEFAULT_HORIZON_GUARD_SEC = 4 * 3_600
DEFAULT_PURGE_SEC = 2 * 86_400
DEFAULT_N_BLOCKS = 5
DEFAULT_SEED = 7
WALK_FORWARD_SUITE = "walk_forward_20d"
BLOCK_CV_SUITE = "block_cv_20d"
MULTIFOLD_SUITES: tuple[str, ...] = (WALK_FORWARD_SUITE, BLOCK_CV_SUITE)
MULTIFOLD_JSON_NAME = "pod_replay_multifold_report.json"
MULTIFOLD_MD_NAME = "pod_replay_multifold_report.md"
MULTIFOLD_SCHEMA_VERSION = "pod_bus_v2_multifold"
TA_CACHE_KEYS: tuple[str, ...] = ("herat_rule", "herat_ens", "her_lgb", "xau_lgb")
DEFAULT_HORIZON_STEPS: dict[str, int] = {"60m": 12, "240m": 48}



# ---------------------------------------------------------------------------
# Small shared helpers
# ---------------------------------------------------------------------------


def _as_rows(values: Any) -> np.ndarray:
    """``int64`` row indices, always flat, ascending and unique."""

    rows = np.asarray([] if values is None else values, dtype=np.int64).reshape(-1)
    rows = rows[rows >= 0]
    return np.unique(rows).astype(np.int64)


def _matured_mask(dataset: Any, horizon: str) -> np.ndarray:
    """Matured mask for ``horizon`` (all-``True`` when the snapshot omits it)."""

    n = int(dataset.n_rows)
    mask = (dataset.matured or {}).get(horizon)
    if mask is None:
        return np.ones(n, dtype=bool)
    array = np.asarray(mask, dtype=bool).reshape(-1)
    if array.size != n:
        return np.ones(n, dtype=bool)
    return array


def _matured_any(
    dataset: Any, horizons: Sequence[str] = REPLAY_HORIZONS
) -> np.ndarray:
    """Rows where at least one evaluated horizon label is matured."""

    mask = np.zeros(int(dataset.n_rows), dtype=bool)
    for horizon in horizons:
        mask |= _matured_mask(dataset, horizon)
    return mask


def _split_fit_rows(
    epochs: np.ndarray,
    fit_rows: np.ndarray,
    *,
    embargo_sec: int,
) -> tuple[np.ndarray, np.ndarray]:
    """Chronological 70/30 fit split with a strict pre-``fit_es`` embargo gap."""

    rows = _as_rows(fit_rows)
    if rows.size < 4:
        return rows, np.zeros(0, dtype=np.int64)
    split_at = int(min(max(int(round(0.70 * rows.size)), 1), rows.size - 1))
    fit_es = rows[split_at:]
    es_start = int(epochs[int(fit_es[0])])
    gap = max(int(embargo_sec), 0)
    embargoed = rows[epochs[rows] < (es_start - gap)]
    if embargoed.size >= 2:
        fit_tr = embargoed
    else:  # pragma: no cover - tiny/degenerate fixture guard
        fit_tr = rows[epochs[rows] < es_start]
    if fit_tr.size == 0:
        fit_tr = fit_es[:1]
    return (
        np.ascontiguousarray(fit_tr, dtype=np.int64),
        np.ascontiguousarray(fit_es, dtype=np.int64),
    )


def _iso_day(epoch: int) -> str:
    return datetime.fromtimestamp(int(epoch), tz=TEHRAN_TZ).strftime("%Y-%m-%d")


# ---------------------------------------------------------------------------
# A. Fold datasets
# ---------------------------------------------------------------------------


def _make_fold_dataset(
    base_dataset: PodDataset,
    *,
    fit_rows: np.ndarray,
    val_rows: np.ndarray,
    eval_rows: np.ndarray,
    cutoff_epoch: int,
) -> PodDataset:
    """Re-fit regime thresholds on ``fit_rows`` and rebuild the fold context.

    Only ``fit_rows`` ever reach :func:`fit_regime_thresholds`, so perturbing any
    ``val_rows`` / ``eval_rows`` feature can never move the learned regime
    boundaries or the derived probabilities.
    """

    fit = _as_rows(fit_rows)
    val = _as_rows(val_rows)
    evals = _as_rows(eval_rows)
    thresholds = fit_regime_thresholds(base_dataset.regime_feats, fit)
    classified = classify_regime_series(base_dataset.regime_feats, thresholds)
    calendar = build_calendar_context(
        base_dataset.epochs, np.asarray(classified["probs"], dtype=np.float64)
    )
    return PodDataset(
        epochs=base_dataset.epochs,
        absh_close=base_dataset.absh_close,
        parity_toman=base_dataset.parity_toman,
        bubble_bps=base_dataset.bubble_bps,
        offer_names=list(base_dataset.offer_names),
        offer_X=base_dataset.offer_X,
        regime_feats=base_dataset.regime_feats,
        regime_thresholds=thresholds,
        regime_probs=np.asarray(classified["probs"], dtype=np.float64),
        regime_codes=np.asarray(classified["regime_codes"], dtype=np.int64),
        vol_scale=np.asarray(classified["vol_scale"], dtype=np.float64),
        calendar=calendar,
        leadlag_names=list(base_dataset.leadlag_names),
        leadlag_X=base_dataset.leadlag_X,
        targets=base_dataset.targets,
        overnight=base_dataset.overnight,
        matured=base_dataset.matured,
        target_indices=base_dataset.target_indices,
        target_epochs=base_dataset.target_epochs,
        bubble_targets=base_dataset.bubble_targets,
        fit_rows=fit,
        val_rows=val,
        eval_rows=evals,
        bars_by_asset=base_dataset.bars_by_asset,
        meta={
            **dict(base_dataset.meta or {}),
            "cutoff_epoch": int(cutoff_epoch),
            "n_fit_rows": int(fit.size),
            "n_val_rows": int(val.size),
            "n_eval_rows": int(evals.size),
        },
    )


# ---------------------------------------------------------------------------
# B. Exact leak-free split builders
# ---------------------------------------------------------------------------


def build_walk_forward_splits(
    dataset: PodDataset,
    *,
    horizon_guard_sec: int = DEFAULT_HORIZON_GUARD_SEC,
) -> list[dict[str, Any]]:
    """Three expanding strictly-causal 20-day walk-forward folds."""

    epochs = np.asarray(dataset.epochs, dtype=np.int64).reshape(-1)
    if epochs.size == 0:
        return []
    absh = np.asarray(dataset.absh_close, dtype=np.float64)
    t0 = int(epochs[0])
    t_end = int(epochs[-1])
    span = t_end - t0
    tiny = span < 30 * DAY
    fit_embargo = (
        EMBARGO if not tiny else max(1, int(round(EMBARGO * max(span, 1) / (30 * DAY))))
    )
    matured_any = _matured_any(dataset)
    matured_60 = _matured_mask(dataset, "60m")
    windows = (
        ("wf_fold_1", t0 + 40 * DAY, t0 + 60 * DAY),
        ("wf_fold_2", t0 + 60 * DAY, t0 + 80 * DAY),
        ("wf_fold_3", t0 + 80 * DAY, t_end + 1),
    )
    splits: list[dict[str, Any]] = []
    for fold_id, raw_start, raw_end in windows:
        test_start = int(raw_start)
        test_end = int(raw_end)
        eval_rows = np.flatnonzero(
            (epochs >= test_start)
            & (epochs < test_end)
            & (absh > 0.0)
            & matured_any
        ).astype(np.int64)
        val_end = int(test_start - EMBARGO)
        if tiny:
            val_start = int(t0 + 0.50 * (val_end - t0))
        else:
            val_start = int(max(t0 + 25 * DAY, val_end - 14 * DAY))
        val_start = max(val_start, t0)
        val_rows = np.flatnonzero(
            (epochs >= val_start)
            & (epochs <= (val_end - int(horizon_guard_sec)))
            & matured_60
        ).astype(np.int64)
        fit_rows = np.flatnonzero(
            (epochs <= (val_start - EMBARGO - int(horizon_guard_sec))) & matured_60
        ).astype(np.int64)
        fit_tr, fit_es = _split_fit_rows(epochs, fit_rows, embargo_sec=fit_embargo)
        splits.append(
            {
                "fold_id": fold_id,
                "suite": WALK_FORWARD_SUITE,
                "test_start": test_start,
                "test_end": test_end,
                "cutoff_epoch": test_start,
                "val_start": int(val_start),
                "val_end": val_end,
                "horizon_guard_sec": int(horizon_guard_sec),
                "embargo_sec": EMBARGO,
                "fit_embargo_sec": int(fit_embargo),
                "purge_sec": 0,
                "tiny_fixture": bool(tiny),
                "fit_rows": fit_rows,
                "fit_tr": fit_tr,
                "fit_es": fit_es,
                "val_rows": val_rows,
                "eval_rows": eval_rows,
            }
        )
    return splits


def build_purged_block_cv_splits(
    dataset: PodDataset,
    *,
    n_blocks: int = DEFAULT_N_BLOCKS,
    purge_sec: int = DEFAULT_PURGE_SEC,
    horizon_guard_sec: int = DEFAULT_HORIZON_GUARD_SEC,
) -> list[dict[str, Any]]:
    """Five contiguous ~20.8-day blocks with bilateral purge + label maturity.

    This suite is an explicit **stress test**: every scored block still trains
    only on bars that are purged of the block (bilateral ``±2d``) and of the
    forward ``horizon_guard_sec`` label window, but early blocks deliberately use
    later history for training, so the report labels it as non-causal.
    """

    epochs = np.asarray(dataset.epochs, dtype=np.int64).reshape(-1)
    if epochs.size == 0 or int(n_blocks) <= 0:
        return []
    absh = np.asarray(dataset.absh_close, dtype=np.float64)
    t0 = int(epochs[0])
    t_end = int(epochs[-1])
    span = (t_end + 1) - t0
    if span <= 0:
        return []
    tiny = span < 30 * DAY
    fit_embargo = (
        EMBARGO if not tiny else max(1, int(round(EMBARGO * max(span, 1) / (30 * DAY))))
    )
    purge = max(int(purge_sec), 0)
    guard = max(int(horizon_guard_sec), 0)
    splits: list[dict[str, Any]] = []
    for index in range(int(n_blocks)):
        test_start = int(t0 + round(index * span / int(n_blocks)))
        test_end = int(t0 + round((index + 1) * span / int(n_blocks)))
        if test_end <= test_start:
            continue
        eval_rows = np.flatnonzero(
            (epochs >= test_start) & (epochs < test_end) & (absh > 0.0)
        ).astype(np.int64)
        non_test = (epochs < (test_start - purge - guard)) | (
            epochs > (test_end + purge)
        )
        pool = np.flatnonzero(non_test).astype(np.int64)
        if pool.size < 8:
            continue
        val_len = int(min(max(int(round(0.20 * pool.size)), 20), 2000))
        val_len = int(min(val_len, pool.size))
        val_rows = pool[pool.size - val_len :]
        val_first_epoch = int(epochs[int(val_rows[0])])
        fit_pool = pool[(epochs[pool] + guard) <= (val_first_epoch - EMBARGO)]
        if fit_pool.size < 4:
            fit_pool = pool[epochs[pool] < val_first_epoch]
        fit_tr, fit_es = _split_fit_rows(epochs, fit_pool, embargo_sec=fit_embargo)
        splits.append(
            {
                "fold_id": f"bcv_fold_{index + 1}",
                "suite": BLOCK_CV_SUITE,
                "test_start": test_start,
                "test_end": test_end,
                "cutoff_epoch": test_start,
                "val_start": val_first_epoch,
                "val_end": int(epochs[int(val_rows[-1])]),
                "horizon_guard_sec": guard,
                "embargo_sec": EMBARGO,
                "fit_embargo_sec": int(fit_embargo),
                "purge_sec": purge,
                "tiny_fixture": bool(tiny),
                "fit_rows": np.ascontiguousarray(fit_pool, dtype=np.int64),
                "fit_tr": fit_tr,
                "fit_es": fit_es,
                "val_rows": np.ascontiguousarray(val_rows, dtype=np.int64),
                "eval_rows": eval_rows,
            }
        )
    return splits



# ---------------------------------------------------------------------------
# C. Fast per-fold leak-free TA signals (with cache)
# ---------------------------------------------------------------------------


def _align_ta_series(
    bars: Any,
    values: np.ndarray,
    bar_epochs: np.ndarray,
    *,
    tf_sec: int,
    max_stale: int,
) -> np.ndarray:
    """As-of align one TA series (indexed by TA bars) onto ``bar_epochs``."""

    close_ep = np.asarray(bars.bar_epoch, dtype=np.int64) + int(tf_sec)
    series = np.nan_to_num(
        np.asarray(values, dtype=np.float64).reshape(-1),
        nan=0.0,
        posinf=0.0,
        neginf=0.0,
    )
    target = np.asarray(bar_epochs, dtype=np.int64)
    if close_ep.size == 0 or series.size != close_ep.size:
        return np.zeros(target.size, dtype=np.float64)
    pos = np.searchsorted(close_ep, target, side="right") - 1
    valid = pos >= 0
    safe = np.where(valid, pos, 0)
    fresh = valid & ((target - close_ep[safe]) <= int(max_stale))
    return np.where(fresh, series[safe], 0.0).astype(np.float64)


def load_ta_environment(
    ohlcv_db_path: Path | str,
) -> tuple[dict[str, dict[str, Any]], dict[tuple[str, str], dict[str, Any]]]:
    """Load ``bars_by_tf`` and pre-compute ``ta_bases`` ONCE for the whole run."""

    from core.market_intelligence.ta_lab_data import ALL_ASSETS, load_asset_bars
    from core.market_intelligence.ta_lab_shadow import (
        JOINT_HORIZON_PAIRS,
        assemble_asset_base,
    )

    timeframes = sorted({spec[0] for spec in JOINT_HORIZON_PAIRS.values()})
    bars_by_tf: dict[str, dict[str, Any]] = {}
    for timeframe in timeframes:
        bars_by_tf[timeframe] = {
            asset: load_asset_bars(ohlcv_db_path, timeframe, asset)
            for asset in ALL_ASSETS
        }
    ta_bases: dict[tuple[str, str], dict[str, Any]] = {}
    for timeframe in timeframes:
        for asset in ALL_ASSETS:
            bars = bars_by_tf[timeframe].get(asset)
            if bars is None or bars.n_bars == 0:
                continue
            ta_bases[(asset, timeframe)] = assemble_asset_base(
                asset, timeframe, bars, bars_by_tf[timeframe]
            )
    return bars_by_tf, ta_bases


def _ta_cache_path(
    out_dir: Path | str | None,
    *,
    fold_id: str,
    test_start: int,
    test_end: int,
    n_rows: int,
) -> Path | None:
    if out_dir is None:
        return None
    return Path(out_dir) / (
        f"multifold_ta_cache_{fold_id}_{int(test_start)}_{int(test_end)}_{int(n_rows)}.npz"
    )


def _load_ta_cache(
    path: Path | None, *, horizons: Sequence[str], n_rows: int
) -> dict[str, dict[str, np.ndarray]] | None:
    if path is None or not path.exists():
        return None
    try:
        cached = np.load(path, allow_pickle=False)
        signals: dict[str, dict[str, np.ndarray]] = {}
        for horizon in horizons:
            block: dict[str, np.ndarray] = {}
            for key in TA_CACHE_KEYS:
                name = f"{horizon}__{key}"
                if name not in cached:
                    return None
                array = np.asarray(cached[name], dtype=np.float64).reshape(-1)
                if array.size != int(n_rows):
                    return None
                block[key] = array
            signals[str(horizon)] = block
        return signals
    except Exception:  # noqa: BLE001 - recompute on any corrupt cache
        return None


def _save_ta_cache(
    path: Path | None, signals: Mapping[str, Mapping[str, np.ndarray]]
) -> None:
    if path is None or not signals:
        return
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        arrays = {
            f"{horizon}__{key}": np.asarray(values[key], dtype=np.float64)
            for horizon, values in signals.items()
            for key in TA_CACHE_KEYS
            if key in values
        }
        np.savez_compressed(path, **arrays)
    except Exception:  # noqa: BLE001 - cache writes are never fatal
        pass



def build_walk_forward_ta_signals(
    *,
    epochs: np.ndarray,
    fold_id: str,
    fit_rows: np.ndarray,
    val_rows: np.ndarray,
    test_start: int,
    bars_by_tf: Mapping[str, Mapping[str, Any]],
    ta_bases: Mapping[tuple[str, str], dict[str, Any]],
    n_jobs: int,
    seed: int = DEFAULT_SEED,
    horizons: Sequence[str] = REPLAY_HORIZONS,
) -> tuple[dict[str, dict[str, np.ndarray]], dict[str, Any]]:
    """Causal OOF TA signals + frozen Herat entry, strictly ``< test_start``."""

    from core.market_intelligence.offer_rent_time_v2 import HALF_LIFE_DAYS
    from core.market_intelligence.ta_lab_ai import REGIME_ENSEMBLE, TA_RULE
    from core.market_intelligence.ta_lab_data import TIMEFRAME_SECONDS
    from core.market_intelligence.ta_lab_shadow import (
        JOINT_HORIZON_PAIRS,
        _train_entry,
        predict_from_frozen_entry,
        with_horizon_analogs,
    )

    bar_epochs = np.asarray(epochs, dtype=np.int64)
    n = int(bar_epochs.size)
    signals: dict[str, dict[str, np.ndarray]] = {}
    notes: dict[str, Any] = {}
    fit = _as_rows(fit_rows)
    val = _as_rows(val_rows)
    if fit.size:
        probe = int(min(max(int(0.35 * fit.size), 0), fit.size - 1))
        train_mid_epoch = int(bar_epochs[int(fit[probe])])
    else:
        train_mid_epoch = int(test_start - 30 * DAY)
    val_start_epoch = int(bar_epochs[int(val[0])]) if val.size else int(test_start)

    for horizon in horizons:
        pair = JOINT_HORIZON_PAIRS.get(str(horizon))
        if pair is None:
            continue
        ta_tf, ta_h = pair
        bars_map = bars_by_tf.get(ta_tf)
        if bars_map is None:
            notes[f"walk_forward:{horizon}"] = "missing TA timeframe"
            continue
        bars = bars_map.get("HERAT_PAPER_TOMORROW")
        base = ta_bases.get(("HERAT_PAPER_TOMORROW", ta_tf))
        if bars is None or base is None or bars.n_bars == 0:
            notes[f"walk_forward:{horizon}"] = "missing HERAT bars/base"
            continue
        tf_sec = int(TIMEFRAME_SECONDS[ta_tf])
        max_stale = 7_200 if ta_tf == "15m" else 14_400
        try:
            oof = build_causal_oof_ta_signals(
                bars_by_tf,  # type: ignore[arg-type]
                ta_bases,  # type: ignore[arg-type]
                ta_tf,
                ta_h,
                bar_epochs,
                train_mid_epoch=int(train_mid_epoch),
                val_start_epoch=int(val_start_epoch),
                cutoff_epoch=int(test_start),
                half_life_days=float(HALF_LIFE_DAYS),
                seed=int(seed),
                n_jobs=int(n_jobs),
            )
            her_lgb = np.asarray(oof["HERAT_PAPER_TOMORROW"]["lgb"], dtype=np.float64)
            xau_lgb = np.asarray(oof["XAUUSD"]["lgb"], dtype=np.float64)
            herat_rule_oof = np.asarray(
                oof["HERAT_PAPER_TOMORROW"]["rule_zi"], dtype=np.float64
            )
        except Exception as exc:  # noqa: BLE001 - TA is optional, never fatal
            notes[f"walk_forward:{horizon}"] = f"oof {type(exc).__name__}: {exc}"
            her_lgb = np.zeros(n, dtype=np.float64)
            xau_lgb = np.zeros(n, dtype=np.float64)
            herat_rule_oof = np.zeros(n, dtype=np.float64)

        herat_rule = np.zeros(n, dtype=np.float64)
        herat_ens = np.zeros(n, dtype=np.float64)
        try:
            entry = _train_entry(
                "HERAT_PAPER_TOMORROW",
                ta_tf,
                ta_h,
                bars,
                bars_map,  # type: ignore[arg-type]
                fold_id,
                cutoff_epoch=int(test_start),
                n_jobs=int(n_jobs),
                seed=int(seed),
                base=base,
            )
            if entry is not None:
                names, matrix, _latest = with_horizon_analogs(base, bars, ta_h)
                preds, _regimes, _ = predict_from_frozen_entry(
                    entry,
                    names,
                    matrix,
                    base["regime_matrix"],
                    np.arange(bars.n_bars, dtype=np.int64),
                )
                herat_rule = _align_ta_series(
                    bars,
                    preds[TA_RULE][1],
                    bar_epochs,
                    tf_sec=tf_sec,
                    max_stale=max_stale,
                )
                herat_ens = _align_ta_series(
                    bars,
                    preds[REGIME_ENSEMBLE][1],
                    bar_epochs,
                    tf_sec=tf_sec,
                    max_stale=max_stale,
                )
        except Exception as exc:  # noqa: BLE001 - fall back to the OOF rule arm
            notes[f"walk_forward_entry:{horizon}"] = f"{type(exc).__name__}: {exc}"

        if not np.any(herat_rule):
            herat_rule = herat_rule_oof
        if not np.any(herat_ens):
            herat_ens = 0.5 * (np.asarray(herat_rule, dtype=np.float64) + her_lgb)
        signals[str(horizon)] = {
            "herat_rule": np.nan_to_num(herat_rule, nan=0.0),
            "herat_ens": np.nan_to_num(herat_ens, nan=0.0),
            "her_lgb": np.nan_to_num(her_lgb, nan=0.0),
            "xau_lgb": np.nan_to_num(xau_lgb, nan=0.0),
        }
    return signals, notes



def _fit_purged_block_ta_signals(
    bars_by_tf: Mapping[str, Mapping[str, Any]],
    ta_bases: Mapping[tuple[str, str], dict[str, Any]],
    ta_tf: str,
    ta_h: int,
    bar_epochs: np.ndarray,
    *,
    test_start: int,
    test_end: int,
    val_start_epoch: int,
    purge_sec: int = DEFAULT_PURGE_SEC,
    half_life_days: float = 30.0,
    seed: int = DEFAULT_SEED,
    n_jobs: int = 4,
) -> dict[str, dict[str, np.ndarray]]:
    """Fit Herat/XAU TA models on a **purged** block-CV pool.

    The TA training pool is restricted twice:

    * the forward label window may not touch the purged test block
      (``close_ep + ta_h * tf_sec <= test_start - purge_sec`` or the bar is
      strictly after ``test_end + purge_sec``);
    * every kept bar closes at or before ``val_start_epoch - EMBARGO`` so the
      block's validation tail stays strictly after the training pool.

    Inside that pool the TA bars are split 80/20 chronologically with a
    ``max(4, ta_h + 4)`` bar embargo gap, then a causal regime HMM, a rule ridge
    and a recency-weighted LightGBM L1 are fitted and aligned onto
    ``bar_epochs``.
    """

    from core.market_intelligence.ta_lab_ai import forward_return_bps
    from core.market_intelligence.ta_lab_data import TIMEFRAME_SECONDS
    from core.market_intelligence.ta_lab_shadow import with_horizon_analogs

    tf_sec = int(TIMEFRAME_SECONDS[ta_tf])
    target = np.asarray(bar_epochs, dtype=np.int64)
    horizon = int(ta_h)
    max_stale = 7_200 if ta_tf == "15m" else 14_400
    out: dict[str, dict[str, np.ndarray]] = {}
    zeros = np.zeros(target.size, dtype=np.float64)

    for asset in ("HERAT_PAPER_TOMORROW", "XAUUSD"):
        bars_map = bars_by_tf.get(ta_tf)
        base = ta_bases.get((asset, ta_tf))
        bars = None if bars_map is None else bars_map.get(asset)
        if bars is None or base is None or bars.n_bars == 0:
            out[asset] = {"rule": zeros.copy(), "lgb": zeros.copy()}
            continue
        close_ep = np.asarray(bars.bar_epoch, dtype=np.int64) + tf_sec
        y = np.asarray(forward_return_bps(bars.close, horizon), dtype=np.float64)
        names, matrix, _latest = with_horizon_analogs(base, bars, horizon)
        horizon_sec = horizon * tf_sec
        before_gap = (close_ep + horizon_sec) <= (int(test_start) - int(purge_sec))
        after_gap = np.asarray(bars.bar_epoch, dtype=np.int64) >= (
            int(test_end) + int(purge_sec)
        )
        allowed = np.isfinite(y) & (before_gap | after_gap)
        before_val = close_ep <= int(val_start_epoch - EMBARGO)
        pool = np.flatnonzero(allowed & before_val).astype(np.int64)
        if pool.size < 60:
            out[asset] = {"rule": zeros.copy(), "lgb": zeros.copy()}
            continue
        gap_bars = int(max(4, horizon + 4))
        split_at = int(min(max(int(round(0.80 * pool.size)), gap_bars + 10), pool.size))
        tr_idx = pool[: max(split_at - gap_bars, 1)]
        es_idx = pool[split_at:]
        tr_idx = tr_idx[np.isfinite(y[tr_idx])]
        es_idx = es_idx[np.isfinite(y[es_idx])]
        if tr_idx.size < 50:
            out[asset] = {"rule": zeros.copy(), "lgb": zeros.copy()}
            continue
        out[asset] = _fit_block_ta_asset(
            bars=bars,
            base=base,
            names=names,
            matrix=matrix,
            y=y,
            tr_idx=tr_idx,
            es_idx=es_idx,
            target=target,
            tf_sec=tf_sec,
            max_stale=max_stale,
            half_life_days=half_life_days,
            seed=seed,
            n_jobs=n_jobs,
        )
    return out


def _fit_block_ta_asset(
    *,
    bars: Any,
    base: Mapping[str, Any],
    names: Sequence[str],
    matrix: np.ndarray,
    y: np.ndarray,
    tr_idx: np.ndarray,
    es_idx: np.ndarray,
    target: np.ndarray,
    tf_sec: int,
    max_stale: int,
    half_life_days: float,
    seed: int,
    n_jobs: int,
) -> dict[str, np.ndarray]:
    """Fit the rule ridge + regime-HMM LGBM arms for one purged block/asset."""

    from sklearn.linear_model import RidgeCV

    from core.market_intelligence.ta_lab_ai import (
        NON_STATIONARY_ML_EXCLUDE,
        RULE_INPUTS,
        CausalRegimeHMM,
    )

    zeros = np.zeros(int(np.asarray(target).size), dtype=np.float64)
    name_list = list(names)
    regime_matrix = np.asarray(base["regime_matrix"], dtype=np.float64)
    hmm_default = np.tile(np.array([0.0, 1.0, 0.0]), (regime_matrix.shape[0], 1))
    try:
        hmm = CausalRegimeHMM(seed=int(seed)).fit(regime_matrix[tr_idx])
        hmm_proba = np.asarray(hmm.filter_proba(regime_matrix), dtype=np.float64)
        if hmm_proba.shape[0] != regime_matrix.shape[0]:
            hmm_proba = hmm_default
    except Exception:  # noqa: BLE001 - keep a neutral regime column block
        hmm_proba = hmm_default

    rule_pred = zeros
    rule_col_names = [name for name in RULE_INPUTS if name in name_list]
    if rule_col_names:
        rule_cols = [name_list.index(name) for name in rule_col_names]
        raw_rule = np.nan_to_num(
            np.asarray(matrix[:, rule_cols], dtype=np.float64),
            nan=0.0,
            posinf=0.0,
            neginf=0.0,
        )
        mean = raw_rule[tr_idx].mean(axis=0)
        std = raw_rule[tr_idx].std(axis=0)
        std = np.where(std < 1e-9, 1.0, std)
        design = (raw_rule - mean) / std
        try:
            ridge = RidgeCV(alphas=(1.0, 10.0, 100.0, 500.0), fit_intercept=False)
            centered = np.asarray(y, dtype=np.float64)[tr_idx] - float(
                np.median(y[tr_idx])
            )
            ridge.fit(design[tr_idx], centered)
            rule_pred = np.nan_to_num(
                np.asarray(ridge.predict(design), dtype=np.float64),
                nan=0.0,
                posinf=0.0,
                neginf=0.0,
            )
        except Exception:  # noqa: BLE001 - a flat rule arm still scores
            rule_pred = zeros

    ml_cols = [
        index
        for index, name in enumerate(name_list)
        if name not in NON_STATIONARY_ML_EXCLUDE
    ]
    ml_matrix = np.nan_to_num(
        np.column_stack([np.asarray(matrix, dtype=np.float64)[:, ml_cols], hmm_proba]),
        nan=0.0,
        posinf=0.0,
        neginf=0.0,
    )
    sample_weight = None
    tr_epochs = np.asarray(bars.bar_epoch, dtype=np.int64)[tr_idx].astype(np.float64)
    if tr_epochs.size:
        age_days = np.maximum(0.0, (float(tr_epochs[-1]) - tr_epochs) / DAY)
        sample_weight = np.power(0.5, age_days / max(float(half_life_days), 1e-6))
    lgb_pred = zeros
    try:
        model = fit_lightgbm_l1(
            ml_matrix[tr_idx],
            np.asarray(y, dtype=np.float64)[tr_idx],
            X_val=ml_matrix[es_idx] if es_idx.size >= 20 else None,
            y_val=np.asarray(y, dtype=np.float64)[es_idx] if es_idx.size >= 20 else None,
            sample_weight=sample_weight,
            seed=int(seed),
            n_jobs=int(n_jobs),
        )
        lgb_pred = np.nan_to_num(
            np.asarray(model.predict(ml_matrix), dtype=np.float64),
            nan=0.0,
            posinf=0.0,
            neginf=0.0,
        )
    except Exception:  # noqa: BLE001 - LGBM is optional, the rule arm survives
        lgb_pred = zeros

    return {
        "rule": _align_ta_series(
            bars, rule_pred, target, tf_sec=tf_sec, max_stale=max_stale
        ),
        "lgb": _align_ta_series(
            bars, lgb_pred, target, tf_sec=tf_sec, max_stale=max_stale
        ),
    }



def build_block_cv_ta_signals(
    *,
    epochs: np.ndarray,
    fold_id: str,
    test_start: int,
    test_end: int,
    val_start: int,
    purge_sec: int,
    bars_by_tf: Mapping[str, Mapping[str, Any]],
    ta_bases: Mapping[tuple[str, str], dict[str, Any]],
    n_jobs: int,
    seed: int = DEFAULT_SEED,
    horizons: Sequence[str] = REPLAY_HORIZONS,
) -> tuple[dict[str, dict[str, np.ndarray]], dict[str, Any]]:
    """Purged per-block TA signals (Herat rule/ens + Herat/XAU LGBM)."""

    from core.market_intelligence.offer_rent_time_v2 import HALF_LIFE_DAYS
    from core.market_intelligence.ta_lab_shadow import JOINT_HORIZON_PAIRS

    bar_epochs = np.asarray(epochs, dtype=np.int64)
    signals: dict[str, dict[str, np.ndarray]] = {}
    notes: dict[str, Any] = {"fold_id": str(fold_id)}
    for horizon in horizons:
        pair = JOINT_HORIZON_PAIRS.get(str(horizon))
        if pair is None:
            continue
        ta_tf, ta_h = pair
        try:
            fitted = _fit_purged_block_ta_signals(
                bars_by_tf,
                ta_bases,
                ta_tf,
                ta_h,
                bar_epochs,
                test_start=int(test_start),
                test_end=int(test_end),
                val_start_epoch=int(val_start),
                purge_sec=int(purge_sec),
                half_life_days=float(HALF_LIFE_DAYS),
                seed=int(seed),
                n_jobs=int(n_jobs),
            )
        except Exception as exc:  # noqa: BLE001 - TA is optional, never fatal
            notes[f"block_cv:{horizon}"] = f"{type(exc).__name__}: {exc}"
            continue
        herat = fitted.get("HERAT_PAPER_TOMORROW") or {}
        xau = fitted.get("XAUUSD") or {}
        herat_rule = np.asarray(
            herat.get("rule", np.zeros(bar_epochs.size)), dtype=np.float64
        )
        her_lgb = np.asarray(
            herat.get("lgb", np.zeros(bar_epochs.size)), dtype=np.float64
        )
        xau_lgb = np.asarray(
            xau.get("lgb", np.zeros(bar_epochs.size)), dtype=np.float64
        )
        signals[str(horizon)] = {
            "herat_rule": np.nan_to_num(herat_rule, nan=0.0),
            "herat_ens": np.nan_to_num(0.5 * herat_rule + 0.5 * her_lgb, nan=0.0),
            "her_lgb": np.nan_to_num(her_lgb, nan=0.0),
            "xau_lgb": np.nan_to_num(xau_lgb, nan=0.0),
        }
    return signals, notes


def fold_ta_signals(
    split: Mapping[str, Any],
    dataset: PodDataset,
    *,
    bars_by_tf: Mapping[str, Mapping[str, Any]],
    ta_bases: Mapping[tuple[str, str], dict[str, Any]],
    n_jobs: int,
    seed: int = DEFAULT_SEED,
    out_dir: Path | str | None = None,
    horizons: Sequence[str] = REPLAY_HORIZONS,
) -> tuple[dict[str, dict[str, np.ndarray]], dict[str, Any]]:
    """Per-fold TA signals, memoised in ``multifold_ta_cache_*`` ``.npz`` files."""

    epochs = np.asarray(dataset.epochs, dtype=np.int64)
    cache_path = _ta_cache_path(
        out_dir,
        fold_id=str(split["fold_id"]),
        test_start=int(split["test_start"]),
        test_end=int(split["test_end"]),
        n_rows=int(dataset.n_rows),
    )
    cached = _load_ta_cache(cache_path, horizons=horizons, n_rows=int(dataset.n_rows))
    if cached is not None:
        return cached, {"cache": "hit", "fold_id": str(split["fold_id"])}

    if str(split.get("suite")) == BLOCK_CV_SUITE:
        signals, notes = build_block_cv_ta_signals(
            epochs=epochs,
            fold_id=str(split["fold_id"]),
            test_start=int(split["test_start"]),
            test_end=int(split["test_end"]),
            val_start=int(split.get("val_start", split["test_start"])),
            purge_sec=int(split.get("purge_sec", DEFAULT_PURGE_SEC)),
            bars_by_tf=bars_by_tf,
            ta_bases=ta_bases,
            n_jobs=int(n_jobs),
            seed=int(seed),
            horizons=horizons,
        )
    else:
        signals, notes = build_walk_forward_ta_signals(
            epochs=epochs,
            fold_id=str(split["fold_id"]),
            fit_rows=np.asarray(split.get("fit_rows", np.zeros(0, dtype=np.int64))),
            val_rows=np.asarray(split.get("val_rows", np.zeros(0, dtype=np.int64))),
            test_start=int(split["test_start"]),
            bars_by_tf=bars_by_tf,
            ta_bases=ta_bases,
            n_jobs=int(n_jobs),
            seed=int(seed),
            horizons=horizons,
        )
    _save_ta_cache(cache_path, signals)
    notes["cache"] = "miss"
    notes["fold_id"] = str(split["fold_id"])
    return signals, notes



# ---------------------------------------------------------------------------
# D. Per-fold pod training (strictly on fit_tr / fit_es)
# ---------------------------------------------------------------------------


def _empty_pod_predictions(
    n_rows: int, horizons: Sequence[str]
) -> dict[str, dict[str, np.ndarray]]:
    return {
        pod: {str(h): np.zeros(int(n_rows), dtype=np.float64) for h in horizons}
        for pod in META_POD_ORDER
    }


def _bubble_pod_predictions(
    fold_ds: PodDataset,
    stat_X: np.ndarray,
    *,
    fit_tr: np.ndarray,
    fit_es: np.ndarray,
    horizon: str,
    n_jobs: int,
    seed: int = 11,
) -> tuple[np.ndarray, Any, float]:
    """Stationary-feature L1 LGBM bubble arm + ``fit_es`` shrinkage."""

    n = int(fold_ds.n_rows)
    b_target = _horizon_bubble_target(fold_ds, horizon)
    matured_h = _matured_mask(fold_ds, horizon)
    tr_rows = fit_tr[matured_h[fit_tr]]
    va_rows = fit_es[matured_h[fit_es]]
    if tr_rows.size < 30:
        return np.zeros(n, dtype=np.float64), None, 0.0
    model = fit_lightgbm_l1(
        stat_X[tr_rows],
        b_target[tr_rows],
        X_val=stat_X[va_rows] if va_rows.size >= 20 else None,
        y_val=b_target[va_rows] if va_rows.size >= 20 else None,
        seed=int(seed),
        n_jobs=int(n_jobs),
    )
    b_raw = np.nan_to_num(
        np.asarray(model.predict(stat_X), dtype=np.float64), nan=0.0
    )
    y_ret = np.nan_to_num(
        np.asarray(fold_ds.targets.get(horizon, np.zeros(n)), dtype=np.float64),
        nan=0.0,
    )
    if va_rows.size >= 20:
        best_alpha = 0.0
        best_mae = float(np.mean(np.abs(y_ret[va_rows])))
        for candidate in np.linspace(0.0, 1.0, 21):
            cand_mae = float(
                np.mean(np.abs(float(candidate) * b_raw[va_rows] - y_ret[va_rows]))
            )
            if cand_mae < best_mae - 1e-9:
                best_mae = cand_mae
                best_alpha = float(candidate)
    else:  # pragma: no cover - tiny fold guard
        best_alpha = 0.2
    return best_alpha * b_raw, model, round(best_alpha, 4)



def _train_fold_pods(
    fold_ds: PodDataset,
    *,
    fit_tr: np.ndarray,
    fit_es: np.ndarray,
    stat_X: np.ndarray | None,
    ta_signals: Mapping[str, Mapping[str, np.ndarray]],
    use_real_pipeline: bool,
    n_jobs: int,
    horizons: Sequence[str] = REPLAY_HORIZONS,
) -> dict[str, Any]:
    """Train all seven base pods for one fold on ``(fit_tr, fit_es)`` only."""

    target_horizons = [str(h) for h in horizons]
    predictions = _empty_pod_predictions(int(fold_ds.n_rows), target_horizons)
    bundles: dict[str, Any] = {}
    tr = _as_rows(fit_tr)
    es = _as_rows(fit_es)
    if tr.size == 0:
        tr = _as_rows(fold_ds.fit_rows)
    if es.size == 0:
        es = _as_rows(fold_ds.val_rows)

    offer_bundle = train_offer_microstructure_bundle(
        fold_ds.offer_X,
        fold_ds.targets,
        fold_ds.overnight,
        fold_ds.matured,
        tr,
        es,
        horizons=POD_HORIZONS,
        n_jobs=int(n_jobs),
        feature_names=fold_ds.offer_names,
    )
    bundles["offer_microstructure_pod"] = offer_bundle
    for horizon, values in _offer_predictions(
        offer_bundle, fold_ds.offer_X, fold_ds.overnight, target_horizons
    ).items():
        predictions["offer_microstructure_pod"][str(horizon)] = values

    regime_time_bundle = train_regime_time_bundle(
        fold_ds.calendar,
        fold_ds.targets,
        tr,
        es,
        overnight=fold_ds.overnight,
        matured=fold_ds.matured,
        horizons=POD_HORIZONS,
        n_jobs=int(n_jobs),
    )
    bundles["regime_time_pod"] = regime_time_bundle
    for horizon, values in _regime_time_predictions(
        fold_ds, regime_time_bundle, target_horizons
    ).items():
        predictions["regime_time_pod"][str(horizon)] = values

    leadlag_bundle = train_cross_asset_leadlag_bundle(
        fold_ds.leadlag_X,
        fold_ds.targets,
        fold_ds.overnight,
        fold_ds.matured,
        tr,
        es,
        horizons=POD_HORIZONS,
        n_jobs=int(n_jobs),
        feature_names=fold_ds.leadlag_names,
    )
    bundles["cross_asset_leadlag_pod"] = leadlag_bundle
    for horizon, values in _leadlag_predictions(
        leadlag_bundle,
        fold_ds.leadlag_X,
        target_horizons,
        overnight=fold_ds.overnight,
    ).items():
        predictions["cross_asset_leadlag_pod"][str(horizon)] = values

    use_ta = bool(use_real_pipeline and ta_signals)
    if use_ta and stat_X is None:
        # Mirror ``replay_10d``: fall back to the causal bubble aux block so the
        # TA-backed Herat / structure / joint-anchor arms stay available.
        stat_X = np.column_stack(
            [
                _column_subset(
                    fold_ds.leadlag_names,
                    fold_ds.leadlag_X,
                    BUBBLE_AUX_FEATURES,
                ),
                np.asarray(fold_ds.bubble_bps, dtype=np.float64),
            ]
        )
    if use_ta and stat_X is not None:
        return _train_fold_ta_pods(
            fold_ds,
            predictions=predictions,
            bundles=bundles,
            stat_X=stat_X,
            ta_signals=ta_signals,
            fit_tr=tr,
            fit_es=es,
            target_horizons=target_horizons,
            n_jobs=int(n_jobs),
        )
    return _train_fold_aux_pods(
        fold_ds,
        predictions=predictions,
        bundles=bundles,
        fit_rows=tr,
        val_rows=es,
        target_horizons=target_horizons,
        n_jobs=int(n_jobs),
    )



def _train_fold_ta_pods(
    fold_ds: PodDataset,
    *,
    predictions: dict[str, dict[str, np.ndarray]],
    bundles: dict[str, Any],
    stat_X: np.ndarray,
    ta_signals: Mapping[str, Mapping[str, np.ndarray]],
    fit_tr: np.ndarray,
    fit_es: np.ndarray,
    target_horizons: Sequence[str],
    n_jobs: int,
) -> dict[str, Any]:
    """Real-OHLCV branch: stationary bubble + TA herat/structure + joint anchor."""

    anchor_weights: dict[str, Any] = {}
    bubble_shrinkage: dict[str, float] = {}
    bubble_models: dict[str, Any] = {}
    for horizon in target_horizons:
        if horizon not in ta_signals:
            continue
        b_pred, bubble_model, alpha = _bubble_pod_predictions(
            fold_ds,
            stat_X,
            fit_tr=fit_tr,
            fit_es=fit_es,
            horizon=horizon,
            n_jobs=int(n_jobs),
        )
        predictions["bubble_pod"][horizon] = b_pred
        bubble_models[horizon] = bubble_model
        bubble_shrinkage[horizon] = alpha
        ta_h = ta_signals[horizon]
        predictions["structure_global_pod"][horizon] = np.nan_to_num(
            np.asarray(
                ta_h.get("xau_lgb", np.zeros(fold_ds.n_rows)), dtype=np.float64
            ),
            nan=0.0,
        )
        predictions["herat_pod"][horizon] = 0.5 * np.nan_to_num(
            np.asarray(
                ta_h.get("her_lgb", np.zeros(fold_ds.n_rows)), dtype=np.float64
            ),
            nan=0.0,
        ) + 0.5 * np.nan_to_num(
            np.asarray(
                ta_h.get("herat_ens", np.zeros(fold_ds.n_rows)), dtype=np.float64
            ),
            nan=0.0,
        )
        anchor_pred, joint_weights = _fit_joint_v2_meta_oof_and_eval(
            dataset=fold_ds,
            horizon=horizon,
            bubble_delta=b_pred,
            ta=ta_h,
            fit_rows=fit_es,
            val_rows=np.asarray(fold_ds.val_rows, dtype=np.int64),
        )
        predictions["price_anchor_pod"][horizon] = anchor_pred
        joint_weights.pop("ta_fx_bps", None)
        anchor_weights[horizon] = joint_weights
    bundles["bubble_pod"] = {
        "models": bubble_models,
        "shrinkage": bubble_shrinkage,
        "source": "stationary_bubble_lgb",
    }
    bundles["herat_pod"] = {"source": "fold_ta_her_lgb_ens"}
    bundles["structure_global_pod"] = {"source": "fold_ta_xau_lgb"}
    bundles["price_anchor_pod"] = {"joint_v2_meta_weights": anchor_weights}
    return {"predictions": predictions, "bundles": bundles, "mode": "ta_pipeline"}


def _train_fold_aux_pods(
    fold_ds: PodDataset,
    *,
    predictions: dict[str, dict[str, np.ndarray]],
    bundles: dict[str, Any],
    fit_rows: np.ndarray,
    val_rows: np.ndarray,
    target_horizons: Sequence[str],
    n_jobs: int,
) -> dict[str, Any]:
    """Synthetic / missing-OHLCV fallback: causal aux pods + parity anchor."""

    bubble_matrix = np.column_stack(
        [
            _column_subset(
                fold_ds.leadlag_names, fold_ds.leadlag_X, BUBBLE_AUX_FEATURES
            ),
            fold_ds.bubble_bps,
        ]
    )
    herat_matrix = _column_subset(
        fold_ds.leadlag_names, fold_ds.leadlag_X, HERAT_AUX_FEATURES
    )
    xau_matrix = _column_subset(
        fold_ds.leadlag_names, fold_ds.leadlag_X, XAU_AUX_FEATURES
    )
    for pod_name, matrix, seed in (
        ("bubble_pod", bubble_matrix, 11),
        ("herat_pod", herat_matrix, 21),
        ("structure_global_pod", xau_matrix, 31),
    ):
        result = _fit_aux_pod(
            matrix,
            fold_ds.targets,
            fold_ds.overnight,
            fold_ds.matured,
            fit_rows,
            val_rows,
            horizons=POD_HORIZONS,
            n_jobs=int(n_jobs),
            seed=seed,
        )
        bundles[pod_name] = result
        for horizon, values in (result.get("predictions") or {}).items():
            if str(horizon) in predictions[pod_name]:
                predictions[pod_name][str(horizon)] = values

    anchor_kappa = _fit_parity_anchor(
        fold_ds.bubble_bps, fold_ds.targets, fit_rows
    )
    bundles["price_anchor_pod"] = {"kappa": anchor_kappa}
    for horizon in target_horizons:
        predictions["price_anchor_pod"][horizon] = (
            -_safe_float(anchor_kappa.get(horizon)) * np.asarray(
                fold_ds.bubble_bps, dtype=np.float64
            )
        )
    return {
        "predictions": predictions,
        "bundles": bundles,
        "mode": "aux_fallback",
        "anchor_kappa": anchor_kappa,
    }



# ---------------------------------------------------------------------------
# D.4 Apples-to-apples scoring of every evaluated bar
# ---------------------------------------------------------------------------


def _score_fold_rows(
    fold_ds: PodDataset,
    *,
    fold: Mapping[str, Any],
    predictions: Mapping[str, Mapping[str, np.ndarray]],
    meta_bundle: Mapping[str, Any],
    horizons: Sequence[str] = REPLAY_HORIZONS,
) -> list[dict[str, Any]]:
    """Score V2 / V1 / joint / single pods / LOO on one fold's ``eval_rows``."""

    epochs = np.asarray(fold_ds.epochs, dtype=np.int64)
    weights_table = meta_bundle.get("weights_by_regime") or {}
    global_table = meta_bundle.get("global_weights") or {}
    betas_table = meta_bundle.get("residual_betas_by_regime") or {}
    global_betas_table = meta_bundle.get("global_residual_betas") or {}
    herat_series = _bars_series(fold_ds.bars_by_asset.get("HERAT_PAPER_TOMORROW"))
    xau_series = _bars_series(fold_ds.bars_by_asset.get("XAUUSD"))
    fold_id = str(fold["fold_id"])
    suite = str(fold.get("suite") or WALK_FORWARD_SUITE)
    records: list[dict[str, Any]] = []

    for raw_row in _as_rows(fold_ds.eval_rows):
        row = int(raw_row)
        origin = _safe_float(fold_ds.absh_close[row])
        if origin <= 0.0:
            continue
        epoch = int(epochs[row])
        regime_code = MARKET_REGIMES[int(fold_ds.regime_codes[row])]
        parity = _safe_float(fold_ds.parity_toman[row]) or origin
        for raw_horizon in horizons:
            horizon = str(raw_horizon)
            if horizon not in predictions.get("price_anchor_pod", {}):
                continue
            if not _matured_mask(fold_ds, horizon)[row]:
                continue
            target = np.asarray(
                fold_ds.targets.get(horizon, np.zeros(fold_ds.n_rows)),
                dtype=np.float64,
            )
            actual_bps = _safe_float(target[row], float("nan"))
            if not math.isfinite(actual_bps):
                continue
            actual_price = origin * math.exp(actual_bps / BPS)
            if not math.isfinite(actual_price) or actual_price <= 0.0:
                continue
            row_predictions = {
                pod: _safe_float(
                    np.asarray(
                        predictions.get(pod, {}).get(
                            horizon, np.zeros(fold_ds.n_rows)
                        )
                    )[row]
                )
                for pod in META_POD_ORDER
            }
            anchor_bps = _safe_float(row_predictions.get("price_anchor_pod"))
            ctx = _eval_market_ctx(
                fold_ds,
                row,
                epoch=epoch,
                origin=origin,
                parity=parity,
                anchor_bps=anchor_bps,
                herat_series=herat_series,
                xau_series=xau_series,
            )
            record = _score_fold_cell(
                fold_ds,
                row=row,
                epoch=epoch,
                horizon=horizon,
                origin=origin,
                actual_bps=float(actual_bps),
                actual_price=float(actual_price),
                regime_code=regime_code,
                row_predictions=row_predictions,
                ctx=ctx,
                meta_bundle=meta_bundle,
                weights_table=weights_table,
                global_table=global_table,
                betas_table=betas_table,
                global_betas_table=global_betas_table,
            )
            if record is None:
                continue
            record["suite"] = suite
            record["fold_id"] = fold_id
            records.append(record)
    return records



def _score_fold_cell(
    fold_ds: PodDataset,
    *,
    row: int,
    epoch: int,
    horizon: str,
    origin: float,
    actual_bps: float,
    actual_price: float,
    regime_code: str,
    row_predictions: Mapping[str, float],
    ctx: Mapping[str, Any],
    meta_bundle: Mapping[str, Any],
    weights_table: Mapping[str, Any],
    global_table: Mapping[str, Any],
    betas_table: Mapping[str, Any],
    global_betas_table: Mapping[str, Any],
) -> dict[str, Any] | None:
    """Score one ``(row, horizon)`` cell for V2, V1, joint and every ablation."""

    v2_signals: list[PodSignal] = [_regime_signal(fold_ds, row, horizon, epoch)]
    for pod, value in row_predictions.items():
        v2_signals.append(
            _make_signal(
                epoch=epoch,
                pod=pod,
                horizon=horizon,
                bps=value,
                sigma_bps=max(abs(value) * 0.6, 6.0),
                origin=origin,
                evidence={"source": "multifold_fold_fit", "regime": regime_code},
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
        return None

    anchor_bps = _safe_float(row_predictions.get("price_anchor_pod"))
    v1_source = {
        "bubble_pod": _safe_float(row_predictions.get("bubble_pod")),
        "orderflow_rent_pod": _safe_float(
            row_predictions.get("offer_microstructure_pod")
        ),
        "herat_pod": _safe_float(row_predictions.get("herat_pod")),
        "structure_global_pod": _safe_float(
            row_predictions.get("structure_global_pod")
        ),
        "price_anchor_pod": anchor_bps,
    }
    v1_bps_by_pod = {pod: v1_source[pod] for pod in V1_PODS}
    v1_signals = [
        _make_signal(
            epoch=epoch,
            pod=pod,
            horizon=horizon,
            bps=value,
            sigma_bps=max(abs(value) * 0.6, 6.0),
            origin=origin,
            evidence={"source": "multifold_v1_baseline"},
            regime=regime_code,
        )
        for pod, value in v1_bps_by_pod.items()
    ]
    v1_result = synthesize_central_layer1(
        epoch,
        v1_signals,
        [PodHealth(pod_name=signal.pod_name, status="OK") for signal in v1_signals],
        market_ctx=ctx,
        bubble_weights=V1_BUBBLE_WEIGHTS,
        external_weights=V1_EXTERNAL_WEIGHTS,
    )
    v1_pack = next(
        (item for item in v1_result["packs"] if item.horizon == horizon), None
    )
    v2_scored = _score_pack(v2_pack, actual_price, origin)
    v1_scored = (
        _score_pack(v1_pack, actual_price, origin) if v1_pack is not None else None
    )
    v2_bps = _bps_change(v2_pack.anchor_price_toman, origin)
    v1_bps = (
        _bps_change(v1_pack.anchor_price_toman, origin)
        if v1_pack is not None
        else v2_bps
    )
    v2_weights = (weights_table.get(horizon) or {}).get(regime_code) or (
        global_table.get(horizon) or {}
    )
    v2_betas = (betas_table.get(horizon) or {}).get(regime_code) or (
        global_betas_table.get(horizon) or {}
    )
    v2_blend_bps = _weighted_meta_bps(
        row_predictions, v2_weights, residual_betas=v2_betas
    )
    loo_bps = {
        pod: _weighted_meta_bps(
            row_predictions,
            v2_weights,
            drop=pod,
            residual_betas=v2_betas,
        )
        for pod in META_POD_ORDER
    }
    night = np.asarray(
        fold_ds.overnight.get(horizon, np.zeros(fold_ds.n_rows, dtype=bool)),
        dtype=bool,
    )
    return {
        "epoch": int(epoch),
        "horizon": str(horizon),
        "crosses_overnight": bool(night[row]),
        "market_regime": str(regime_code),
        "actual_bps": float(actual_bps),
        "actual_price_toman": float(actual_price),
        "origin_price_toman": float(origin),
        "preds": {
            "pod_v2_meta_router": float(v2_blend_bps),
            "pod_v1_baseline": float(v1_bps),
            JOINT_MODEL: float(anchor_bps),
            **{pod: float(value) for pod, value in row_predictions.items()},
        },
        "scenario": {
            "v2": v2_scored,
            "v1": v1_scored,
            "v2_pack_bps": float(v2_bps),
        },
        "loo": {pod: float(value) for pod, value in loo_bps.items()},
    }



# ---------------------------------------------------------------------------
# E. Non-overlapping selection, bootstrap CI and multi-fold report
# ---------------------------------------------------------------------------


def non_overlapping_indices(
    rows: Sequence[Mapping[str, Any]],
    *,
    horizon_steps: Mapping[str, int] = DEFAULT_HORIZON_STEPS,
) -> list[int]:
    """Greedy epoch-stride selection that removes overlapping horizon labels."""

    groups: dict[tuple[str, str], list[int]] = {}
    for index, row in enumerate(rows):
        horizon = str(row.get("horizon"))
        if horizon not in horizon_steps:
            continue
        key = (str(row.get("fold_id")), horizon)
        groups.setdefault(key, []).append(index)
    picked: list[int] = []
    for key in sorted(groups):
        order = sorted(groups[key], key=lambda i: (int(rows[i]["epoch"]), i))
        stride_sec = int(HORIZONS_MINUTES.get(key[1], 60) * 60)
        previous: int | None = None
        for index in order:
            epoch = int(rows[index]["epoch"])
            if previous is None or epoch >= previous + stride_sec:
                picked.append(index)
                previous = epoch
    return sorted(picked)


def paired_block_bootstrap(
    diffs_by_horizon: Mapping[str, np.ndarray],
    *,
    block_lengths: Mapping[str, int] = DEFAULT_HORIZON_STEPS,
    n_boot: int = 2000,
    seed: int = 42,
) -> dict[str, Any]:
    """Paired moving-block bootstrap of ``mean(baseline - V2)`` per horizon.

    Positive ``diff`` means V2 improved (lower MAE / lower Brier).  Blocks of
    ``L`` contiguous predictions are resampled with replacement inside each
    horizon, so the horizon balance and the intraday serial correlation are both
    preserved.
    """

    prepared: list[tuple[np.ndarray, int]] = []
    pooled: list[np.ndarray] = []
    for horizon, values in diffs_by_horizon.items():
        array = np.asarray(values, dtype=np.float64).reshape(-1)
        array = array[np.isfinite(array)]
        if array.size == 0:
            continue
        length = int(max(int(block_lengths.get(str(horizon), 12)), 1))
        prepared.append((array, length))
        pooled.append(array)
    total = int(sum(item.size for item in pooled))
    if total == 0 or not prepared:
        return {
            "n": 0,
            "n_boot": int(n_boot),
            "mean_diff": None,
            "ci95_low": None,
            "ci95_high": None,
            "p_value_one_sided": None,
            "significant_95": False,
        }
    mean_diff = float(np.mean(np.concatenate(pooled)))
    rng = np.random.default_rng(int(seed))
    boot = np.zeros(int(n_boot), dtype=np.float64)
    block_cache: list[tuple[int, list[np.ndarray]]] = []
    for array, length in prepared:
        splits = [
            array[start : start + length]
            for start in range(0, array.size, length)
            if array[start : start + length].size
        ]
        block_cache.append((int(array.size), splits))
    for replicate in range(int(n_boot)):
        pooled_sum = 0.0
        pooled_count = 0
        for size, splits in block_cache:
            picks = rng.integers(0, len(splits), size=len(splits))
            sample = np.concatenate([splits[int(pick)] for pick in picks])[:size]
            pooled_sum += float(np.sum(sample))
            pooled_count += int(sample.size)
        boot[replicate] = pooled_sum / max(pooled_count, 1)
    ci_low, ci_high = np.percentile(boot, [2.5, 97.5])
    return {
        "n": total,
        "n_boot": int(n_boot),
        "mean_diff": round(mean_diff, 6),
        "ci95_low": round(float(ci_low), 6),
        "ci95_high": round(float(ci_high), 6),
        "p_value_one_sided": round(float(np.mean(boot <= 0.0)), 6),
        "significant_95": bool(ci_low > 0.0),
    }



def _pairs(records: Sequence[Mapping[str, Any]], name: str) -> list[tuple[float, float]]:
    return [
        (float(record["preds"].get(name, 0.0)), float(record["actual_bps"]))
        for record in records
    ]


def _loo_pairs(
    records: Sequence[Mapping[str, Any]], pod: str
) -> list[tuple[float, float]]:
    return [
        (float(record.get("loo", {}).get(pod, 0.0)), float(record["actual_bps"]))
        for record in records
    ]


def _model_block(records: Sequence[Mapping[str, Any]], name: str) -> dict[str, Any]:
    return _model_metrics(_pairs(records, name))


def _scenario_rows(
    records: Sequence[Mapping[str, Any]], which: str
) -> list[Mapping[str, Any]]:
    rows: list[Mapping[str, Any]] = []
    for record in records:
        scored = (record.get("scenario") or {}).get(which)
        if scored:
            rows.append(scored)
    return rows


def _scenario_block(
    records: Sequence[Mapping[str, Any]], which: str
) -> dict[str, Any]:
    return _aggregate_scoreboard(_scenario_rows(records, which))


def _models_block(records: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    block = {
        name: _model_block(records, name)
        for name in ("pod_v2_meta_router", "pod_v1_baseline", JOINT_MODEL)
    }
    for pod in META_POD_ORDER:
        block[pod] = _model_block(records, pod)
    return block


def _absh_asof(epochs: np.ndarray, absh: np.ndarray, epoch: int) -> float:
    position = int(np.searchsorted(epochs, int(epoch), side="right")) - 1
    if position < 0 or position >= absh.size:
        return 0.0
    return float(absh[position])


def _dominant_regime(records: Sequence[Mapping[str, Any]]) -> str:
    counts: dict[str, int] = {}
    for record in records:
        code = str(record.get("market_regime"))
        counts[code] = counts.get(code, 0) + 1
    if not counts:
        return MARKET_REGIMES[2]
    return max(counts.items(), key=lambda item: item[1])[0]


def _fold_summary(
    split: Mapping[str, Any],
    records: Sequence[Mapping[str, Any]],
    *,
    epochs: np.ndarray,
    absh: np.ndarray,
) -> dict[str, Any]:
    """Per-fold comparison of V2 vs V1 vs the frozen ``joint_v2_meta`` anchor."""

    v2 = _model_block(records, "pod_v2_meta_router")
    v1 = _model_block(records, "pod_v1_baseline")
    joint = _model_block(records, JOINT_MODEL)
    v2_scenario = _scenario_block(records, "v2")
    v1_scenario = _scenario_block(records, "v1")
    start_price = _absh_asof(epochs, absh, int(split["test_start"]))
    end_price = _absh_asof(epochs, absh, int(split["test_end"]) - 1)
    change_pct = (
        round(100.0 * (end_price / start_price - 1.0), 4) if start_price > 0.0 else None
    )
    v2_mae = v2.get("mae_bps")
    joint_mae = joint.get("mae_bps")
    v2_brier = v2_scenario.get("mean_scenario_brier")
    v1_brier = v1_scenario.get("mean_scenario_brier")
    return {
        "fold_id": str(split["fold_id"]),
        "date_start": _iso_day(int(split["test_start"])),
        "date_end": _iso_day(int(split["test_end"]) - 1),
        "test_start": int(split["test_start"]),
        "test_end": int(split["test_end"]),
        "absh_start_toman": round(start_price, 2),
        "absh_end_toman": round(end_price, 2),
        "price_change_pct": change_pct,
        "dominant_regime": _dominant_regime(records),
        "n_eval": int(len(records)),
        "v2": {**v2, "scenario": v2_scenario},
        "v1": {**v1, "scenario": v1_scenario},
        JOINT_MODEL: joint,
        "delta_v2_vs_joint_bps": (
            round(float(joint_mae) - float(v2_mae), 4)
            if v2_mae is not None and joint_mae is not None
            else None
        ),
        "delta_v2_vs_v1_brier": (
            round(float(v1_brier) - float(v2_brier), 6)
            if v2_brier is not None and v1_brier is not None
            else None
        ),
    }



def _horizon_diffs(
    records: Sequence[Mapping[str, Any]], kind: str
) -> dict[str, np.ndarray]:
    """Per-horizon ``baseline_error - v2_error`` arrays (positive = V2 better)."""

    buckets: dict[str, list[float]] = {}
    for record in records:
        horizon = str(record["horizon"])
        actual = float(record["actual_bps"])
        preds = record.get("preds") or {}
        v2_pred = float(preds.get("pod_v2_meta_router", 0.0))
        if kind == "v2_vs_joint_mae_bps":
            rival = abs(float(preds.get(JOINT_MODEL, 0.0)) - actual)
        elif kind == "v2_vs_v1_mae_bps":
            rival = abs(float(preds.get("pod_v1_baseline", 0.0)) - actual)
        elif kind == "v2_vs_v1_brier":
            v2_scored = (record.get("scenario") or {}).get("v2") or {}
            v1_scored = (record.get("scenario") or {}).get("v1") or {}
            if not v1_scored or not v2_scored:
                continue
            buckets.setdefault(horizon, []).append(
                float(v1_scored.get("scenario_brier", 0.0))
                - float(v2_scored.get("scenario_brier", 0.0))
            )
            continue
        else:  # pragma: no cover - defensive
            continue
        buckets.setdefault(horizon, []).append(rival - abs(v2_pred - actual))
    return {
        horizon: np.asarray(values, dtype=np.float64)
        for horizon, values in buckets.items()
    }


def _stability(folds: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    v2_skill = [
        fold["v2"].get("skill_vs_zero_pct")
        for fold in folds
        if fold["v2"].get("skill_vs_zero_pct") is not None
    ]
    joint_skill = [
        (fold.get(JOINT_MODEL) or {}).get("skill_vs_zero_pct")
        for fold in folds
        if (fold.get(JOINT_MODEL) or {}).get("skill_vs_zero_pct") is not None
    ]
    v2_mae = [
        fold["v2"].get("mae_bps")
        for fold in folds
        if fold["v2"].get("mae_bps") is not None
    ]
    joint_mae = [
        (fold.get(JOINT_MODEL) or {}).get("mae_bps")
        for fold in folds
        if (fold.get(JOINT_MODEL) or {}).get("mae_bps") is not None
    ]
    return {
        "n_folds": int(len(folds)),
        "v2_beats_joint_mae_folds": int(
            sum(
                1
                for fold in folds
                if fold.get("delta_v2_vs_joint_bps") is not None
                and float(fold["delta_v2_vs_joint_bps"]) > 0.0
            )
        ),
        "v2_beats_v1_brier_folds": int(
            sum(
                1
                for fold in folds
                if fold.get("delta_v2_vs_v1_brier") is not None
                and float(fold["delta_v2_vs_v1_brier"]) > 0.0
            )
        ),
        "worst_fold_v2_skill_pct": round(float(min(v2_skill)), 4) if v2_skill else None,
        "worst_fold_joint_skill_pct": (
            round(float(min(joint_skill)), 4) if joint_skill else None
        ),
        "mean_fold_v2_mae_bps": round(float(np.mean(v2_mae)), 4) if v2_mae else None,
        "mean_fold_joint_mae_bps": (
            round(float(np.mean(joint_mae)), 4) if joint_mae else None
        ),
    }



def _aggregate_suite(
    suite: str,
    fold_results: Sequence[Mapping[str, Any]],
    records: Sequence[Mapping[str, Any]],
    *,
    horizons: Sequence[str] = REPLAY_HORIZONS,
    n_boot: int = 2000,
    seed: int = 42,
) -> dict[str, Any]:
    """Full pooled / per-horizon / per-session / ablation suite report block."""

    folds = [dict(item) for item in fold_results]
    intraday = [r for r in records if not r.get("crosses_overnight")]
    overnight = [r for r in records if r.get("crosses_overnight")]
    per_regime: dict[str, Any] = {}
    for regime in sorted({str(r.get("market_regime")) for r in records}):
        subset = [r for r in records if str(r.get("market_regime")) == regime]
        per_regime[regime] = {
            "label_fa": MARKET_REGIME_LABELS_FA.get(regime, ""),
            "n": int(len(subset)),
            "models": _models_block(subset),
            "scenario": {"v2": _scenario_block(subset, "v2")},
        }
    non_overlapping_records = [
        records[index] for index in non_overlapping_indices(records)
    ]
    ablations = {
        pod: {
            "single_pod": _model_block(records, pod),
            "leave_one_out": _model_metrics(_loo_pairs(records, pod)),
        }
        for pod in META_POD_ORDER
    }
    by_horizon: dict[str, Any] = {}
    for horizon in horizons:
        subset = [r for r in records if str(r.get("horizon")) == str(horizon)]
        by_horizon[str(horizon)] = {
            "n": int(len(subset)),
            "models": _models_block(subset),
            "scenario": {"v2": _scenario_block(subset, "v2")},
        }
    return {
        "suite": str(suite),
        "causal": bool(suite == WALK_FORWARD_SUITE),
        "n_scored_rows": int(len(records)),
        "n_folds": int(len(folds)),
        "horizons": [str(h) for h in horizons],
        "folds": folds,
        "stability": _stability(folds),
        "pooled_overall": {
            "n": int(len(records)),
            "models": _models_block(records),
            "scenario": {
                "v2": _scenario_block(records, "v2"),
                "v1": _scenario_block(records, "v1"),
            },
        },
        "pooled_by_horizon": by_horizon,
        "pooled_by_session": {
            "intraday": {
                "n": int(len(intraday)),
                "models": _models_block(intraday),
                "scenario": {"v2": _scenario_block(intraday, "v2")},
            },
            "overnight": {
                "n": int(len(overnight)),
                "models": _models_block(overnight),
                "scenario": {"v2": _scenario_block(overnight, "v2")},
            },
        },
        "per_regime": per_regime,
        "pod_ablations": ablations,
        "non_overlapping": {
            "n_predictions": int(len(non_overlapping_records)),
            "V2": _model_block(non_overlapping_records, "pod_v2_meta_router"),
            "V1": _model_block(non_overlapping_records, "pod_v1_baseline"),
            "joint_v2_meta": _model_block(non_overlapping_records, JOINT_MODEL),
        },
        "bootstrap_95": {
            "v2_vs_joint_mae_bps": paired_block_bootstrap(
                _horizon_diffs(records, "v2_vs_joint_mae_bps"),
                n_boot=int(n_boot),
                seed=int(seed),
            ),
            "v2_vs_v1_mae_bps": paired_block_bootstrap(
                _horizon_diffs(records, "v2_vs_v1_mae_bps"),
                n_boot=int(n_boot),
                seed=int(seed),
            ),
            "v2_vs_v1_brier": paired_block_bootstrap(
                _horizon_diffs(records, "v2_vs_v1_brier"),
                n_boot=int(n_boot),
                seed=int(seed),
            ),
        },
    }



def _resolve_suites(suite: str) -> tuple[str, ...]:
    key = str(suite or "both").strip().lower().replace("_", "-")
    if key in ("", "both", "all"):
        return MULTIFOLD_SUITES
    if key in ("walk-forward", "walkforward"):
        return (WALK_FORWARD_SUITE,)
    if key in ("block-cv", "blockcv"):
        return (BLOCK_CV_SUITE,)
    raise ValueError(f"unknown multi-fold suite: {suite!r}")


def _run_fold(
    base_dataset: PodDataset,
    split: Mapping[str, Any],
    *,
    stat_X: np.ndarray | None,
    bars_by_tf: Mapping[str, Mapping[str, Any]],
    ta_bases: Mapping[tuple[str, str], dict[str, Any]],
    use_real_pipeline: bool,
    n_jobs: int,
    out_dir: Path,
    horizons: Sequence[str],
    seed: int,
) -> dict[str, Any]:
    """Build, train, meta-fit and score one fold end to end."""

    fold_ds = _make_fold_dataset(
        base_dataset,
        fit_rows=np.asarray(split["fit_rows"], dtype=np.int64),
        val_rows=np.asarray(split["val_rows"], dtype=np.int64),
        eval_rows=np.asarray(split["eval_rows"], dtype=np.int64),
        cutoff_epoch=int(split["cutoff_epoch"]),
    )
    ta_signals: dict[str, dict[str, np.ndarray]] = {}
    ta_notes: dict[str, Any] = {}
    if use_real_pipeline:
        ta_signals, ta_notes = fold_ta_signals(
            split,
            base_dataset,
            bars_by_tf=bars_by_tf,
            ta_bases=ta_bases,
            n_jobs=int(n_jobs),
            seed=int(seed),
            out_dir=out_dir,
            horizons=horizons,
        )
    trained = _train_fold_pods(
        fold_ds,
        fit_tr=np.asarray(split["fit_tr"], dtype=np.int64),
        fit_es=np.asarray(split["fit_es"], dtype=np.int64),
        stat_X=stat_X,
        ta_signals=ta_signals,
        use_real_pipeline=use_real_pipeline,
        n_jobs=int(n_jobs),
        horizons=horizons,
    )
    predictions = trained["predictions"]
    meta_bundle: dict[str, Any] = {}
    meta_error = ""
    try:
        meta_bundle = _val_meta_bundle(
            fold_ds, predictions, horizons=horizons, bundle_path=None
        )
    except Exception as exc:  # noqa: BLE001 - anchor-only weights still score
        meta_error = f"{type(exc).__name__}: {exc}"
    records = _score_fold_rows(
        fold_ds,
        fold=split,
        predictions=predictions,
        meta_bundle=meta_bundle,
        horizons=horizons,
    )
    summary = _fold_summary(
        split, records, epochs=fold_ds.epochs, absh=fold_ds.absh_close
    )
    summary["pods_mode"] = str(trained.get("mode") or "")
    summary["meta_error"] = meta_error
    summary["ta_cache"] = str(ta_notes.get("cache") or "")
    summary["n_val_rows"] = int(np.asarray(split["val_rows"]).size)
    summary["n_fit_rows"] = int(np.asarray(split["fit_rows"]).size)
    summary["leakage_guard"] = {
        "fit_tr_max_epoch": int(fold_ds.epochs[split["fit_tr"]].max())
        if np.asarray(split["fit_tr"]).size
        else 0,
        "fit_es_min_epoch": int(fold_ds.epochs[split["fit_es"]].min())
        if np.asarray(split["fit_es"]).size
        else 0,
        "fit_es_max_epoch": int(fold_ds.epochs[split["fit_es"]].max())
        if np.asarray(split["fit_es"]).size
        else 0,
        "val_min_epoch": int(fold_ds.epochs[split["val_rows"]].min())
        if np.asarray(split["val_rows"]).size
        else 0,
        "val_max_epoch": int(fold_ds.epochs[split["val_rows"]].max())
        if np.asarray(split["val_rows"]).size
        else 0,
        "eval_min_epoch": int(fold_ds.epochs[split["eval_rows"]].min())
        if np.asarray(split["eval_rows"]).size
        else 0,
        "test_start": int(split["test_start"]),
        "test_end": int(split["test_end"]),
        "embargo_sec": int(split.get("embargo_sec", EMBARGO)),
        "purge_sec": int(split.get("purge_sec", 0)),
        "horizon_guard_sec": int(split.get("horizon_guard_sec", 0)),
    }
    return {
        "fold_id": str(split["fold_id"]),
        "records": records,
        "summary": summary,
        "ta_notes": ta_notes,
    }



# ---------------------------------------------------------------------------
# Replay entry point
# ---------------------------------------------------------------------------


def run_pod_replay_multifold(
    *,
    output_dir: Path | str = DEFAULT_POD_OUTPUT_DIR,
    snapshot_path: Path | str = DEFAULT_BUBBLE_SNAPSHOT,
    ohlcv_db_path: Path | str = DEFAULT_OHLCV_DB,
    suite: str = "both",
    horizons: Sequence[str] = REPLAY_HORIZONS,
    n_jobs: int = 4,
    n_blocks: int = DEFAULT_N_BLOCKS,
    n_boot: int = 2000,
    seed: int = DEFAULT_SEED,
) -> dict[str, Any]:
    """Run the Option B multi-fold 20-day suite (walk-forward + block CV)."""

    started = time.perf_counter()
    out_dir = Path(output_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    json_path = out_dir / MULTIFOLD_JSON_NAME
    md_path = out_dir / MULTIFOLD_MD_NAME
    report: dict[str, Any] = {
        "generated_at_utc": utc_now_iso(),
        "schema_version": MULTIFOLD_SCHEMA_VERSION,
        "suite": str(suite),
        "horizons": [str(h) for h in horizons],
        "outputs": [str(json_path), str(md_path)],
    }

    try:
        suites = _resolve_suites(suite)
    except ValueError as exc:
        report["status"] = "FAILED"
        report["error"] = str(exc)
        write_json_atomic(json_path, report)
        md_path.write_text(
            "# گزارش مولتی‌فولد ۲۰ روزه پاد V2\n\nخطا: " + str(exc) + "\n",
            encoding="utf-8",
        )
        return report

    try:
        base_dataset = build_pod_dataset_from_snapshot(
            snapshot_path,
            ohlcv_db_path=ohlcv_db_path,
            cutoff_epoch=None,
            horizons=POD_HORIZONS,
        )
        stat_X = _stationary_snapshot_matrix(base_dataset)
    except Exception as exc:  # noqa: BLE001 - report the failure, never raise
        report["status"] = "FAILED"
        report["error"] = f"{type(exc).__name__}: {exc}"
        write_json_atomic(json_path, report)
        md_path.write_text(
            "# گزارش مولتی‌فولد ۲۰ روزه پاد V2\n\nخطا: " + report["error"] + "\n",
            encoding="utf-8",
        )
        return report

    use_real_pipeline = bool(
        ohlcv_db_path is not None
        and Path(ohlcv_db_path).exists()
        and int(base_dataset.n_rows) >= 1000
    )
    bars_by_tf: dict[str, dict[str, Any]] = {}
    ta_bases: dict[tuple[str, str], dict[str, Any]] = {}
    ta_error = ""
    if use_real_pipeline:
        try:
            bars_by_tf, ta_bases = load_ta_environment(ohlcv_db_path)
        except Exception as exc:  # noqa: BLE001 - fall back to the aux pods
            use_real_pipeline = False
            ta_error = f"{type(exc).__name__}: {exc}"
            bars_by_tf, ta_bases = {}, {}

    epochs = np.asarray(base_dataset.epochs, dtype=np.int64)
    report["environment"] = {
        "snapshot": str(snapshot_path),
        "ohlcv_db": str(ohlcv_db_path),
        "n_rows": int(base_dataset.n_rows),
        "first_epoch": int(epochs[0]) if epochs.size else 0,
        "last_epoch": int(epochs[-1]) if epochs.size else 0,
        "span_days": (
            round((int(epochs[-1]) - int(epochs[0])) / DAY, 2) if epochs.size else 0.0
        ),
        "real_ohlcv_pipeline": bool(use_real_pipeline),
        "stationary_snapshot_matrix": bool(stat_X is not None),
        "ta_error": ta_error,
        "n_jobs": int(n_jobs),
        "n_boot": int(n_boot),
    }


    for name in suites:
        if name == WALK_FORWARD_SUITE:
            splits = build_walk_forward_splits(base_dataset)
        else:
            splits = build_purged_block_cv_splits(
                base_dataset, n_blocks=int(n_blocks)
            )
        suite_records: list[dict[str, Any]] = []
        fold_results: list[dict[str, Any]] = []
        skipped: list[dict[str, Any]] = []
        for split in splits:
            if np.asarray(split["eval_rows"]).size == 0:
                skipped.append(
                    {"fold_id": split["fold_id"], "reason": "empty eval_rows"}
                )
                continue
            if np.asarray(split["fit_tr"]).size == 0:
                skipped.append(
                    {"fold_id": split["fold_id"], "reason": "empty fit_rows"}
                )
                continue
            try:
                result = _run_fold(
                    base_dataset,
                    split,
                    stat_X=stat_X,
                    bars_by_tf=bars_by_tf,
                    ta_bases=ta_bases,
                    use_real_pipeline=use_real_pipeline,
                    n_jobs=int(n_jobs),
                    out_dir=out_dir,
                    horizons=horizons,
                    seed=int(seed),
                )
            except Exception as exc:  # noqa: BLE001 - a bad fold never kills the suite
                skipped.append(
                    {
                        "fold_id": split["fold_id"],
                        "reason": f"{type(exc).__name__}: {exc}",
                    }
                )
                continue
            if not result["records"]:
                skipped.append(
                    {"fold_id": split["fold_id"], "reason": "no matured eval rows"}
                )
                continue
            suite_records.extend(result["records"])
            fold_results.append(result["summary"])
        block = _aggregate_suite(
            name,
            fold_results,
            suite_records,
            horizons=horizons,
            n_boot=int(n_boot),
            seed=int(seed),
        )
        block["skipped_folds"] = skipped
        block["causal_note_fa"] = (
            "برش‌های آزمون کاملاً علّی هستند؛ هر فولد فقط روی داده‌های پیش از "
            "پنجره آزمون (امبارگو یک‌روزه + گارد بلوغ ۴ ساعته) آموزش دیده است."
            if name == WALK_FORWARD_SUITE
            else "این مجموعه یک استرس‌تست است؛ بلوک‌های ۱ تا ۴ عمداً از تاریخ "
            "بعدی برای آموزش استفاده می‌کنند و بنابراین غیرعلّی هستند."
        )
        report[name] = block

    total = sum(
        int(report.get(name, {}).get("n_scored_rows") or 0) for name in suites
    )
    report["status"] = "OK" if total > 0 else "EMPTY"
    report["elapsed_sec"] = round(time.perf_counter() - started, 2)
    write_json_atomic(json_path, report)
    md_path.write_text(render_multifold_report_md(report), encoding="utf-8")
    return report



# ---------------------------------------------------------------------------
# Persian Markdown report
# ---------------------------------------------------------------------------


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


def _suite_title_fa(suite: str) -> str:
    if suite == WALK_FORWARD_SUITE:
        return "## ۱) آزمون علّی اصلی: `walk_forward_20d` (۳ فولد ۲۰ روزه)"
    return "## ۲) استرس‌تست مکمل: `block_cv_20d` (۵ بلوک ۲۰.۸ روزه، غیرعلّی)"


def _render_models_table(models: Mapping[str, Any], *, pod_order: Sequence[str]) -> list[str]:
    lines = [
        "| مدل | n | MAE (bps) | RMSE (bps) | سوگیری (bps) | دقت جهت | مهارت نسبت به صفر ٪ |",
        "| --- | --- | --- | --- | --- | --- | --- |",
    ]
    for name in ("pod_v2_meta_router", "pod_v1_baseline", JOINT_MODEL, *pod_order):
        block = models.get(name) or {}
        if not block:
            continue
        lines.append(
            "| "
            + str(name)
            + " | "
            + str(block.get("n"))
            + " | "
            + _fmt(block.get("mae_bps"))
            + " | "
            + _fmt(block.get("rmse_bps"))
            + " | "
            + _fmt(block.get("bias_bps"))
            + " | "
            + _fmt(block.get("direction_accuracy"))
            + " | "
            + _fmt(block.get("skill_vs_zero_pct"), 2)
            + " |"
        )
    return lines


def _render_scenario_table(scenario: Mapping[str, Any]) -> list[str]:
    return [
        "| سنجه سناریو | مقدار |",
        "| --- | --- |",
        "| نرخ برخورد سناریوی اصلی | " + _fmt(scenario.get("main_hit_rate")) + " |",
        "| نرخ برخورد دو سناریوی اول | " + _fmt(scenario.get("top2_hit_rate")) + " |",
        "| پوشش باند سناریوی اصلی | " + _fmt(scenario.get("main_band_coverage")) + " |",
        "| بریر میانگین سناریو | " + _fmt(scenario.get("mean_scenario_brier")) + " |",
        "| خطای مطلق لنگر (تومان) | " + _fmt(scenario.get("anchor_mae_toman"), 0) + " |",
        "| مهارت لنگر ٪ | " + _fmt(scenario.get("anchor_skill_pct"), 2) + " |",
    ]


def _render_folds_table(folds: Sequence[Mapping[str, Any]]) -> list[str]:
    lines = [
        "| فولد | بازه (تهران) | تغییر قیمت ٪ | رژیم غالب | n | MAE V2 | MAE Joint | Δ V2-Joint | بریر V1 | بریر V2 | Δ بریر V2-V1 |",
        "| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |",
    ]
    for fold in folds:
        v2 = fold.get("v2") or {}
        v1 = fold.get("v1") or {}
        joint = fold.get(JOINT_MODEL) or {}
        lines.append(
            "| "
            + str(fold.get("fold_id"))
            + " | "
            + str(fold.get("date_start"))
            + " → "
            + str(fold.get("date_end"))
            + " | "
            + _fmt(fold.get("price_change_pct"), 2)
            + " | "
            + str(fold.get("dominant_regime"))
            + " | "
            + str(fold.get("n_eval"))
            + " | "
            + _fmt(v2.get("mae_bps"))
            + " | "
            + _fmt(joint.get("mae_bps"))
            + " | "
            + _fmt(fold.get("delta_v2_vs_joint_bps"))
            + " | "
            + _fmt((v1.get("scenario") or {}).get("mean_scenario_brier"))
            + " | "
            + _fmt((v2.get("scenario") or {}).get("mean_scenario_brier"))
            + " | "
            + _fmt(fold.get("delta_v2_vs_v1_brier"))
            + " |"
        )
    return lines


def _render_bootstrap_table(bootstrap: Mapping[str, Any]) -> list[str]:
    lines = [
        "| مقایسه | n | میانگین تفاوت | CI95 پایین | CI95 بالا | p یک‌طرفه | معنی‌دار ۹۵٪ |",
        "| --- | --- | --- | --- | --- | --- | --- |",
    ]
    for key, block in (bootstrap or {}).items():
        entry = block or {}
        lines.append(
            "| "
            + str(key)
            + " | "
            + str(entry.get("n"))
            + " | "
            + _fmt(entry.get("mean_diff"))
            + " | "
            + _fmt(entry.get("ci95_low"))
            + " | "
            + _fmt(entry.get("ci95_high"))
            + " | "
            + _fmt(entry.get("p_value_one_sided"))
            + " | "
            + ("بله" if entry.get("significant_95") else "خیر")
            + " |"
        )
    return lines



def _render_suite_block(
    suite: str, block: Mapping[str, Any], *, pod_order: Sequence[str]
) -> list[str]:
    lines: list[str] = [
        "",
        _suite_title_fa(suite),
        "",
        f"- ردیف‌های ارزیابی‌شده: {block.get('n_scored_rows')}",
        f"- تعداد فولدهای موفق: {block.get('n_folds')}",
        f"- علّی (causal): {'بله' if block.get('causal') else 'خیر (استرس‌تست)'}",
        f"- یادداشت: {block.get('causal_note_fa')}",
        "",
        "### خلاصه فولدها",
        "",
        *_render_folds_table(block.get("folds") or []),
        "",
        "### پایداری بین فولدها",
        "",
    ]
    stability = block.get("stability") or {}
    lines.extend(
        [
            f"- فولدهای برنده V2 نسبت به Joint (MAE): {stability.get('v2_beats_joint_mae_folds')} از {stability.get('n_folds')}",
            f"- فولدهای برنده V2 نسبت به V1 (بریر): {stability.get('v2_beats_v1_brier_folds')} از {stability.get('n_folds')}",
            f"- بدترین مهارت V2 در یک فولد ٪: {_fmt(stability.get('worst_fold_v2_skill_pct'), 3)}",
            f"- بدترین مهارت Joint در یک فولد ٪: {_fmt(stability.get('worst_fold_joint_skill_pct'), 3)}",
            f"- میانگین MAE فولدها V2 (bps): {_fmt(stability.get('mean_fold_v2_mae_bps'))}",
            f"- میانگین MAE فولدها Joint (bps): {_fmt(stability.get('mean_fold_joint_mae_bps'))}",
            "",
            "### تجمیع کل (pooled)",
            "",
            *_render_models_table(
                ((block.get("pooled_overall") or {}).get("models") or {}),
                pod_order=pod_order,
            ),
            "",
            "#### سناریوی V2 (کل)",
            "",
            *_render_scenario_table(
                (((block.get("pooled_overall") or {}).get("scenario") or {}).get("v2"))
                or {}
            ),
            "",
            "#### سناریوی V1 (کل)",
            "",
            *_render_scenario_table(
                (((block.get("pooled_overall") or {}).get("scenario") or {}).get("v1"))
                or {}
            ),
            "",
            "### به تفکیک افق",
            "",
        ]
    )
    for horizon, item in (block.get("pooled_by_horizon") or {}).items():
        lines.extend(
            [
                f"#### {horizon} (n={item.get('n')})",
                "",
                *_render_models_table(item.get("models") or {}, pod_order=pod_order),
                "",
            ]
        )
    lines.extend(["### به تفکیک سشن (داخل‌روز / شبانه)", ""])
    for session, item in (block.get("pooled_by_session") or {}).items():
        lines.extend(
            [
                f"#### {session} (n={item.get('n')})",
                "",
                *_render_models_table(item.get("models") or {}, pod_order=pod_order),
                "",
            ]
        )
    lines.extend(["### به تفکیک رژیم بازار", ""])
    for regime, item in (block.get("per_regime") or {}).items():
        lines.extend(
            [
                f"#### {regime} - {item.get('label_fa')} (n={item.get('n')})",
                "",
                *_render_models_table(item.get("models") or {}, pod_order=pod_order),
                "",
            ]
        )
    lines.extend(
        [
            "### ابلیشن تک‌پاد و حذف‌تک‌پاد",
            "",
            "| پاد | MAE تک‌پاد (bps) | MAE حذف‌پاد (bps) | دقت جهت تک‌پاد |",
            "| --- | --- | --- | --- |",
        ]
    )
    for pod, item in (block.get("pod_ablations") or {}).items():
        single = item.get("single_pod") or {}
        loo = item.get("leave_one_out") or {}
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
    non_overlap = block.get("non_overlapping") or {}
    lines.extend(
        [
            "",
            "### پیش‌بینی‌های غیرهم‌پوشان",
            "",
            f"- تعداد پیش‌بینی غیرهم‌پوشان: {non_overlap.get('n_predictions')}",
            "",
            "| مدل | n | MAE (bps) | دقت جهت |",
            "| --- | --- | --- | --- |",
        ]
    )
    for key in ("V2", "V1", "joint_v2_meta"):
        item = non_overlap.get(key) or {}
        lines.append(
            "| "
            + key
            + " | "
            + str(item.get("n"))
            + " | "
            + _fmt(item.get("mae_bps"))
            + " | "
            + _fmt(item.get("direction_accuracy"))
            + " |"
        )
    lines.extend(
        [
            "",
            "### بازه اطمینان بوت‌استرپ بلوکی زوجی (۹۵٪)",
            "",
            "مقدار مثبت تفاوت یعنی V2 بهتر بوده است (MAE/بریر کمتر).",
            "",
            *_render_bootstrap_table(block.get("bootstrap_95") or {}),
        ]
    )
    skipped = block.get("skipped_folds") or []
    if skipped:
        lines.extend(["", "### فولدهای ردشده", ""])
        for item in skipped:
            lines.append(f"- {item.get('fold_id')}: {item.get('reason')}")
    lines.append("")
    return lines



def render_multifold_report_md(report: Mapping[str, Any]) -> str:
    """Render the Option B multi-fold report in Persian-first markdown."""

    environment = report.get("environment") or {}
    pod_order = list(META_POD_ORDER)
    lines: list[str] = [
        "# گزارش ارزیابی مولتی‌فولد ۲۰ روزه پاد اورکستریتور V2 (گزینه B)",
        "",
        f"- وضعیت: {report.get('status')}",
        f"- نسخه شِما: {report.get('schema_version')}",
        f"- مجموعه‌های اجراشده: {report.get('suite')}",
        f"- افق‌ها: {', '.join(report.get('horizons') or [])}",
        f"- تعداد ردیف‌های پایه: {environment.get('n_rows')}",
        f"- بازه زمانی (روز): {environment.get('span_days')}",
        f"- اولین مهر زمانی: {environment.get('first_epoch')}",
        f"- آخرین مهر زمانی: {environment.get('last_epoch')}",
        f"- خط لوله واقعی OHLCV: {'بله' if environment.get('real_ohlcv_pipeline') else 'خیر (فال‌بک سنتزی)'}",
        f"- ماتریس سکون حباب موجود: {'بله' if environment.get('stationary_snapshot_matrix') else 'خیر'}",
        f"- خطای TA: {environment.get('ta_error') or 'ندارد'}",
        f"- زمان اجرا (ثانیه): {report.get('elapsed_sec')}",
        f"- زمان تولید: {report.get('generated_at_utc')}",
        "",
        "## روش‌شناسی",
        "",
        "- **`walk_forward_20d` به‌عنوان مرجع تصمیم‌گیری علّی**: سه فولد گسترشیابنده "
        "۲۰ روزه روی ۶۴ روز آخر داده با امبارگو یک‌روزه، گارد بلوغ افق ۴ ساعته و "
        "بازآموزی کامل آستانه‌های رژیم، هفت پاد پایه و روتر متا در هر فولد.",
        "- **`block_cv_20d` به‌عنوان استرس‌تست مکمل**: پنج بلوک پیوسته ۲۰.۸ روزه روی "
        "کل تاریخ ۱۰۴ روزه با پاک‌سازی دوطرفه ±۲ روز و پاک‌سازی بلوغ برچسب؛ بلوک‌های "
        "اولیه ذاتاً غیرعلّی‌اند و در همین گزارش صریحاً برچسب خورده‌اند.",
        "- مقایسه‌ها شامل V2 (`pod_v2_meta_router`)، V1 (`pod_v1_baseline`)، "
        "`joint_v2_meta` و هر هفت پاد پایه به‌همراه هفت ابلیشن حذف‌تک‌پاد است.",
        "",
    ]
    if report.get("error"):
        lines.extend([f"- خطا: {report.get('error')}", ""])
    for suite in MULTIFOLD_SUITES:
        block = report.get(suite)
        if not block:
            continue
        lines.extend(_render_suite_block(suite, block, pod_order=pod_order))
    lines.extend(
        [
            "## قیدهای رعایت‌شده",
            "",
            "- هیچ تغییری در سرویس‌های زنده systemd، فایل `.env`، باندل‌های تولیدی "
            "`.pkl`، `pod_dashboard_*`، `replay_10d.py`، `central_meta_v2.py` یا "
            "مسیر `/root/trading-bot/wt-m3-unification` انجام نشده است.",
            "- فلگ‌های CLI `--replay-multifold` و `--multifold-suite` صرفاً افزودنی "
            "هستند و رفتار پیش‌فرض را تغییر نمی‌دهند.",
            "",
        ]
    )
    return "\n".join(lines) + "\n"


