"""Fail-open specialist pods for the modular pod architecture (Phase 1).

Every pod is a pure function of causal inputs: it reads read-only external
stores, computes its own opinion, and returns ``(signals, health)``.  A pod
NEVER raises: any missing/corrupt database, parquet, snapshot, or bundle
degrades that pod into ``OFFLINE``/``DEGRADED`` while the rest of the bus
keeps publishing.
"""

from __future__ import annotations

from dataclasses import replace as _dc_replace
from datetime import datetime
import json
import math
from pathlib import Path
import pickle
import sqlite3
import time
from typing import Any, Mapping, Sequence

import numpy as np

from core.market_intelligence.bubble_lab_calendar import TEHRAN_TZ
from core.market_intelligence.news_intel import (
    DEFAULT_NEWS_DB as _DEFAULT_NEWS_DB,
    build_news_pod_snapshot,
)
from core.market_intelligence.xau_cloud_strategist import (
    build_xau_cloud_pod_snapshot,
)
from core.market_intelligence.bubble_ta_finetune_v2 import fit_lightgbm_l1
from core.market_intelligence.herat_pattern_ta_v2 import (
    HERAT_SERIES,
    HERAT_TIMEFRAME_SECONDS,
    PATTERN_CATALOG,
    build_herat_targets,
    compute_herat_domain_features,
    compute_pattern_flags,
    compute_upgraded_ta_v2_features,
    shift_bars_to_close_epoch,
)
from core.market_intelligence.offer_rent_time_v2 import _fit_shrinkage
from core.market_intelligence.pod_orchestrator.bus import (
    open_readonly_sqlite,
    write_json_atomic,
)
from core.market_intelligence.pod_orchestrator.contracts import (
    DEFAULT_BUBBLE_OFFERS_PARQUET,
    DEFAULT_BUBBLE_SHADOW_LEDGER,
    DEFAULT_CENTRAL_META_BUNDLE,
    DEFAULT_HERAT_BUNDLE,
    DEFAULT_LEADLAG_BUNDLE,
    DEFAULT_OFFER_MICRO_BUNDLE,
    DEFAULT_OHLCV_DB,
    DEFAULT_REGIME_BUNDLE,
    DEFAULT_REGIME_TIME_BUNDLE,
    DEFAULT_TA_SHADOW_LEDGER,
    DEFAULT_TA_SHADOW_SNAPSHOT,
    HORIZON_MINUTES,
    HORIZON_SECONDS,
    POD_HORIZONS,
    PodHealth,
    PodSignal,
    classify_freshness_status,
    crosses_tehran_overnight,
    direction_from_bps,
    pod_label_fa,
    pod_role_fa,
    utc_now_iso,
)
from core.market_intelligence.pod_orchestrator.specialists_v2 import (
    RESIDUAL_CONVENTION_ACTUAL_MINUS_PRED,
    _apply_residual_band,
    _asof_values,
    build_pod_dataset_from_snapshot,
    run_cross_asset_leadlag_pod,
    run_market_regime_pod,
    run_offer_microstructure_pod,
    run_regime_time_pod,
    train_cross_asset_leadlag_bundle,
    train_market_regime_bundle,
    train_offer_microstructure_bundle,
    train_regime_time_bundle,
)
from core.market_intelligence.ta_lab_data import AssetBars, load_asset_bars

BPS = 10_000.0
STALE_AFTER_SECONDS = 1_800
#: ``XAUUSD|1h`` publishes a ``H4`` forecast, i.e. it already spans 240 minutes.
#: Shorter horizons therefore scale it *down* instead of multiplying it up.
STRUCTURE_1H_FALLBACK_SCALE: dict[str, float] = {
    "30m": 0.125,
    "60m": 0.25,
    "240m": 1.0,
}
HERAT_TAIL_DAYS = 45
MTF_TIMEFRAMES: tuple[str, ...] = ("15m", "1h", "4h")
HERAT_PATTERNS = PATTERN_CATALOG
BUBBLE_ARMS: tuple[str, ...] = (
    "regime_ensemble_v2",
    "lgbm_spreads_plus_patterns",
    "lgbm_quote_spreads",
    "granite_ttm_finetuned",
    "past_state",
)
#: Only these bubble arms were validated in the frozen 10-day studies; anything
#: else is kept as a *diagnostic* arm with exactly zero weight.
VALIDATED_BUBBLE_WEIGHTS: dict[str, float] = {
    "regime_ensemble_v2": 0.55,
    "lgbm_spreads_plus_patterns": 0.30,
    "lgbm_quote_spreads": 0.15,
}
DIAGNOSTIC_BUBBLE_ARMS: tuple[str, ...] = (
    "granite_ttm_finetuned",
    "past_state",
)
PRIMARY_BUBBLE_ARM = "regime_ensemble_v2"
OFFERFLOW_MODEL = "offer_seq_hybrid"
OFFER_PARQUET_COLUMNS: tuple[str, ...] = (
    "occurred_epoch",
    "trade_form",
    "settlement",
    "side",
    "raw_price_toman",
    "quantity",
    "is_ml_spot_eligible",
    "is_conditional",
    "quality_state",
)


# ---------------------------------------------------------------------------
# Shared helpers
# ---------------------------------------------------------------------------


def _elapsed_ms(started: float) -> float:
    return round((time.perf_counter() - started) * 1000.0, 3)


def _safe_float(value: Any, default: float = 0.0) -> float:
    try:
        out = float(value)
    except (TypeError, ValueError):
        return default
    return out if math.isfinite(out) else default


def _clip(value: float, low: float, high: float) -> float:
    return float(min(max(value, low), high))


def _health(
    pod_name: str,
    tick_epoch: int,
    status: str,
    *,
    freshness_sec: int = 0,
    latency_ms: float = 0.0,
    error_msg: str = "",
    optional: bool = False,
) -> PodHealth:
    last_ok = int(tick_epoch) if status == "OK" else None
    return PodHealth(
        pod_name=str(pod_name),
        label_fa=pod_label_fa(pod_name),
        role_fa=pod_role_fa(pod_name),
        status=str(status),
        optional=bool(optional),
        last_tick_epoch=int(tick_epoch),
        last_ok_epoch=last_ok,
        freshness_sec=int(max(freshness_sec, 0)),
        latency_ms=float(latency_ms),
        error_msg=str(error_msg)[:240],
    )


def _signal(
    tick_epoch: int,
    pod_name: str,
    horizon: str,
    *,
    status: str,
    pred_bps: float,
    pred_toman: float,
    p10_bps: float,
    p90_bps: float,
    regime: str,
    source_bar_epoch: int,
    freshness_sec: int,
    latency_ms: float,
    evidence: Mapping[str, Any],
    strength: float | None = None,
    confidence: float | None = None,
) -> PodSignal:
    bps = _safe_float(pred_bps)
    low = min(_safe_float(p10_bps), bps)
    high = max(_safe_float(p90_bps), bps)
    if strength is None:
        strength = _clip(abs(bps) / 25.0, 0.0, 1.0)
    if confidence is None:
        confidence = _clip(0.25 + abs(bps) / 80.0, 0.0, 1.0)
    return PodSignal(
        tick_epoch=int(tick_epoch),
        pod_name=str(pod_name),
        horizon=str(horizon),
        status=str(status),
        direction=direction_from_bps(bps),
        strength=float(strength),
        confidence=float(confidence),
        pred_bps=bps,
        pred_toman=_safe_float(pred_toman),
        p10_bps=low,
        p50_bps=bps,
        p90_bps=high,
        regime=str(regime),
        source_bar_epoch=int(source_bar_epoch),
        freshness_sec=int(max(freshness_sec, 0)),
        latency_ms=float(latency_ms),
        evidence=dict(evidence),
    )


def _flat_pack(
    tick_epoch: int,
    pod_name: str,
    horizons: Sequence[str],
    *,
    status: str,
    error_msg: str = "",
    latency_ms: float = 0.0,
    optional: bool = False,
) -> tuple[list[PodSignal], PodHealth]:
    """Uniform ``(signals, health)`` payload for any degraded/offline pod."""

    signals = [
        _signal(
            tick_epoch,
            pod_name,
            horizon,
            status=status,
            pred_bps=0.0,
            pred_toman=0.0,
            p10_bps=0.0,
            p90_bps=0.0,
            regime="UNKNOWN",
            source_bar_epoch=0,
            freshness_sec=0,
            latency_ms=latency_ms,
            evidence={"note_fa": "داده کافی برای این پاد در دسترس نیست"},
            strength=0.0,
            confidence=0.0,
        )
        for horizon in horizons
    ]
    return signals, _health(
        pod_name,
        tick_epoch,
        status,
        latency_ms=latency_ms,
        error_msg=error_msg,
        optional=optional,
    )


def load_json_snapshot(path: Path | str | None) -> dict[str, Any]:
    """Read a JSON snapshot defensively (empty dict on any failure)."""

    if path is None:
        return {}
    try:
        with open(Path(path), "r", encoding="utf-8") as handle:
            payload = json.load(handle)
    except (OSError, ValueError):
        return {}
    return payload if isinstance(payload, dict) else {}


def _session_label_fa(hour: float) -> str:
    if 9.0 <= hour < 11.0:
        return "آغاز بازار"
    if 11.0 <= hour < 14.0:
        return "میان‌روز"
    if 14.0 <= hour < 18.0:
        return "عصر"
    return "پشت‌خطی"


def _tehran_parts(epoch: int) -> tuple[datetime, float, str]:
    moment = datetime.fromtimestamp(int(epoch), tz=TEHRAN_TZ)
    hour = moment.hour + moment.minute / 60.0
    return moment, hour, _session_label_fa(hour)


def _crosses_overnight(tick_epoch: int, target_epoch: int) -> bool:
    return bool(crosses_tehran_overnight(tick_epoch, target_epoch))


def _truncate_bars(
    bars: AssetBars,
    max_close_epoch: int,
    min_close_epoch: int | None = None,
) -> AssetBars:
    """Strict causal truncation on already-close-shifted bar epochs."""

    epochs = np.asarray(bars.bar_epoch, dtype=np.int64)
    if epochs.size == 0:
        return bars
    keep = epochs <= int(max_close_epoch)
    if min_close_epoch is not None:
        keep &= epochs >= int(min_close_epoch)
    if bool(keep.all()):
        return bars
    return AssetBars(
        asset=bars.asset,
        timeframe=bars.timeframe,
        bar_epoch=epochs[keep],
        open=np.asarray(bars.open)[keep],
        high=np.asarray(bars.high)[keep],
        low=np.asarray(bars.low)[keep],
        close=np.asarray(bars.close)[keep],
        tick_count=np.asarray(bars.tick_count)[keep],
        trade_count=np.asarray(bars.trade_count)[keep],
        buy_count=np.asarray(bars.buy_count)[keep],
        sell_count=np.asarray(bars.sell_count)[keep],
    )



# ---------------------------------------------------------------------------
# Pod 1: bubble / parity
# ---------------------------------------------------------------------------


def _read_bubble_rows(
    shadow_ledger_path: Path | str, tick_epoch: int
) -> tuple[int, dict[str, dict[str, dict[str, Any]]]]:
    """Latest bubble shadow rows at or before the tick, grouped by horizon."""

    connection = open_readonly_sqlite(
        shadow_ledger_path, probe_sql="SELECT 1 FROM shadow_predictions LIMIT 1"
    )
    try:
        row = connection.execute(
            "SELECT MAX(bar_end_epoch) AS bar_end FROM shadow_predictions "
            "WHERE bar_end_epoch <= ?",
            (int(tick_epoch),),
        ).fetchone()
        latest = None if row is None else row["bar_end"]
        if latest is None:
            return 0, {}
        rows = connection.execute(
            "SELECT * FROM shadow_predictions WHERE bar_end_epoch = ?",
            (int(latest),),
        ).fetchall()
    finally:
        connection.close()

    grouped: dict[str, dict[str, dict[str, Any]]] = {}
    for item in rows:
        record = dict(item)
        horizon = str(record.get("horizon"))
        if horizon not in POD_HORIZONS:
            continue
        grouped.setdefault(horizon, {})[str(record.get("model"))] = record
    return int(latest), grouped


def run_bubble_pod(
    tick_epoch: int,
    *,
    shadow_ledger_path: Path | str = DEFAULT_BUBBLE_SHADOW_LEDGER,
) -> tuple[list[PodSignal], PodHealth]:
    """Bubble/parity pod: reads the live bubble shadow arms read-only."""

    started = time.perf_counter()
    tick = int(tick_epoch)
    try:
        latest, grouped = _read_bubble_rows(shadow_ledger_path, tick)
    except (FileNotFoundError, sqlite3.Error) as exc:
        return _flat_pack(
            tick,
            "bubble_pod",
            POD_HORIZONS,
            status="OFFLINE",
            error_msg=f"{type(exc).__name__}: {exc}",
            latency_ms=_elapsed_ms(started),
        )
    if latest <= 0 or not grouped:
        return _flat_pack(
            tick,
            "bubble_pod",
            POD_HORIZONS,
            status="OFFLINE",
            error_msg="no bubble shadow rows at or before tick",
            latency_ms=_elapsed_ms(started),
        )

    freshness = max(tick - latest, 0)
    missing_horizons: list[str] = []
    signals: list[PodSignal] = []
    latency = _elapsed_ms(started)

    for horizon in POD_HORIZONS:
        arms = grouped.get(horizon, {})
        if not arms:
            missing_horizons.append(horizon)
            signals.append(
                _signal(
                    tick,
                    "bubble_pod",
                    horizon,
                    status="DEGRADED",
                    pred_bps=0.0,
                    pred_toman=0.0,
                    p10_bps=0.0,
                    p90_bps=0.0,
                    regime="UNKNOWN",
                    source_bar_epoch=latest,
                    freshness_sec=freshness,
                    latency_ms=latency,
                    evidence={"note_fa": "افق حباب در دفتر سایه موجود نیست"},
                    strength=0.0,
                    confidence=0.0,
                )
            )
            continue

        arm_preds = {
            model: _safe_float(
                arms[model].get("pred_change_bps")
                if arms[model].get("pred_change_bps") is not None
                else _safe_float(arms[model].get("pred_final_bps"))
                - _safe_float(arms[model].get("start_bubble_bps"))
            )
            for model in BUBBLE_ARMS
            if model in arms
        }
        validated = {
            model: arm_preds[model]
            for model in VALIDATED_BUBBLE_WEIGHTS
            if model in arm_preds
        }
        diagnostic = {
            model: arm_preds[model]
            for model in DIAGNOSTIC_BUBBLE_ARMS
            if model in arm_preds
        }
        primary = arms.get(PRIMARY_BUBBLE_ARM)
        if validated:
            weights = {
                model: VALIDATED_BUBBLE_WEIGHTS[model] for model in validated
            }
            total_weight = float(sum(weights.values()))
            delta_bps = (
                float(
                    sum(weights[model] * validated[model] for model in validated)
                )
                / total_weight
                if total_weight > 0.0
                else float(np.mean(list(validated.values())))
            )
            fusion_source = "validated_arms"
        else:
            missing_horizons.append(horizon)
            delta_bps = float(np.mean(list(arm_preds.values()))) if arm_preds else 0.0
            fusion_source = "fallback_all_arms"

        reference = primary or next(iter(arms.values()))
        parity = _safe_float(reference.get("parity_price_toman"))
        start_bubble = _safe_float(reference.get("start_bubble_bps"))
        final_bps = start_bubble + delta_bps
        sigma = max(_safe_float(reference.get("sigma_bps"), 18.0), 8.0)
        p10 = delta_bps - 1.2816 * sigma
        p90 = delta_bps + 1.2816 * sigma
        bubble_delta_toman = parity * (
            math.expm1(final_bps / BPS) - math.expm1(start_bubble / BPS)
        )
        # The *observed* closed-bar Abshodeh is today's origin for every horizon
        # and must never move with the 60m forecast; the bubble model's predicted
        # price is published separately as ``implied_abshodeh_toman``.
        observed_abshodeh = _safe_float(reference.get("abshodeh_price_toman"))
        if observed_abshodeh <= 0.0 and parity > 0.0:
            observed_abshodeh = parity * math.exp(start_bubble / BPS)
        implied_abshodeh = (
            parity * math.exp(final_bps / BPS) if parity > 0.0 else 0.0
        )

        direction = direction_from_bps(delta_bps)
        voting_arms = validated if validated else arm_preds
        agreeing = [
            value
            for value in voting_arms.values()
            if direction == "FLAT" or direction_from_bps(value) == direction
        ]
        agreement = float(len(agreeing)) / len(voting_arms) if voting_arms else 0.0
        prob_positive = _safe_float(reference.get("prob_more_positive"))
        prob_negative = _safe_float(reference.get("prob_more_negative"))
        prob_parity = _safe_float(reference.get("prob_toward_parity"))
        confidence = _clip(
            0.45 * agreement + 0.55 * max(prob_positive, prob_negative), 0.0, 1.0
        )

        status = classify_freshness_status(
            freshness,
            tick_epoch=tick,
            market="TEHRAN",
            stale_after_sec=STALE_AFTER_SECONDS,
        )
        if primary is None:
            status = "DEGRADED"
        signals.append(
            _signal(
                tick,
                "bubble_pod",
                horizon,
                status=status,
                pred_bps=delta_bps,
                pred_toman=bubble_delta_toman,
                p10_bps=p10,
                p90_bps=p90,
                regime=str(reference.get("predicted_state") or "STABLE"),
                source_bar_epoch=latest,
                freshness_sec=freshness,
                latency_ms=latency,
                evidence={
                    "arm_preds_bps": {k: round(v, 3) for k, v in arm_preds.items()},
                    "validated_arms_bps": {
                        k: round(v, 3) for k, v in validated.items()
                    },
                    "diagnostic_arms_bps": {
                        k: round(v, 3) for k, v in diagnostic.items()
                    },
                    "validated_weights": {
                        k: VALIDATED_BUBBLE_WEIGHTS[k] for k in validated
                    },
                    "diagnostic_weights": {
                        k: 0.0 for k in diagnostic
                    },
                    "fusion_source": fusion_source,
                    "agreement_ratio": round(agreement, 4),
                    "start_bubble_bps": round(start_bubble, 3),
                    "pred_change_bps": round(delta_bps, 3),
                    "pred_final_bps": round(final_bps, 3),
                    "predicted_state": str(reference.get("predicted_state") or "STABLE"),
                    "prob_more_positive": round(prob_positive, 6),
                    "prob_more_negative": round(prob_negative, 6),
                    "prob_toward_parity": round(prob_parity, 6),
                    "crosses_overnight": bool(reference.get("crosses_overnight")),
                    "abshodeh_price_toman": round(observed_abshodeh, 2),
                    "observed_abshodeh_toman": round(observed_abshodeh, 2),
                    "implied_abshodeh_toman": round(implied_abshodeh, 2),
                    "parity_price_toman": round(parity, 2),
                    "bubble_delta_toman": round(bubble_delta_toman, 2),
                    "sigma_bps": round(sigma, 3),
                    "start_zone": str(reference.get("start_zone") or ""),
                    "target_epoch": int(_safe_float(reference.get("target_epoch"))),
                    "bundle_id": str(reference.get("bundle_id") or ""),
                    "models_available": sorted(arms),
                },
                strength=_clip(abs(delta_bps) / 20.0, 0.0, 1.0),
                confidence=confidence,
            )
        )

    status = "OK"
    if freshness > STALE_AFTER_SECONDS:
        status = classify_freshness_status(
            freshness,
            tick_epoch=tick,
            market="TEHRAN",
            stale_after_sec=STALE_AFTER_SECONDS,
        )
    if missing_horizons:
        status = "DEGRADED"
    return signals, _health(
        "bubble_pod",
        tick,
        status,
        freshness_sec=freshness,
        latency_ms=latency,
        error_msg=(
            f"missing horizons: {', '.join(missing_horizons)}"
            if missing_horizons
            else ""
        ),
    )


# ---------------------------------------------------------------------------
# Pod 2: orderflow / coded rent
# ---------------------------------------------------------------------------


def _load_offer_tail(
    offers_parquet_path: Path | str, tick_epoch: int, window_seconds: int = 14_400
) -> dict[str, Any]:
    """Causal offer tail (last 4h) with strict quality filtering."""

    import pandas as pd

    frame = pd.read_parquet(
        Path(offers_parquet_path), columns=list(OFFER_PARQUET_COLUMNS)
    )
    if frame.empty:
        return {"error": "offers.parquet is empty"}
    occurred = frame["occurred_epoch"].astype("float64")
    keep = (occurred <= float(tick_epoch)) & (
        occurred > float(tick_epoch) - float(window_seconds)
    )
    frame = frame.loc[keep]
    frame = frame[frame["quality_state"].astype(str) != "REJECTED"]
    if frame.empty:
        return {"error": "no offers inside the recent window"}

    occurred = frame["occurred_epoch"].astype("float64")
    quantity = frame["quantity"].astype("float64").fillna(0.0).clip(lower=0.0)
    price = frame["raw_price_toman"].astype("float64").fillna(0.0)
    side = frame["side"].astype(str).str.upper()
    buy_mask = side == "BUY"
    sell_mask = side == "SELL"

    def _window(seconds: int) -> "pd.Series":
        return occurred > float(tick_epoch) - float(seconds)

    last_30 = _window(1_800)
    last_60 = _window(3_600)
    last_5 = _window(300)
    buy_60 = float(quantity[buy_mask & last_60].sum())
    sell_60 = float(quantity[sell_mask & last_60].sum())
    total_60 = buy_60 + sell_60
    imbalance_60 = (buy_60 - sell_60) / total_60 if total_60 > 0.0 else 0.0
    burst_window = max((float(tick_epoch) - float(occurred.min())) / 300.0, 1.0)
    baseline = float(len(frame)) / burst_window
    _, _hour, session_fa = _tehran_parts(tick_epoch)
    return {
        "session_fa": session_fa,
        "offers_total": int(len(frame)),
        "offer_count_30m": int(last_30.sum()),
        "offer_count_60m": int(last_60.sum()),
        "offer_count_5m": int(last_5.sum()),
        "buy_qty_60m": round(buy_60, 3),
        "sell_qty_60m": round(sell_60, 3),
        "buy_sell_ratio_60m": round(buy_60 / sell_60, 4) if sell_60 > 0 else 1.0,
        "imbalance_60m": round(imbalance_60, 4),
        "conditional_share_60m": round(
            float(frame.loc[last_60, "is_conditional"].astype(bool).mean())
            if int(last_60.sum())
            else 0.0,
            4,
        ),
        "ml_eligible_share_60m": round(
            float(frame.loc[last_60, "is_ml_spot_eligible"].astype(bool).mean())
            if int(last_60.sum())
            else 0.0,
            4,
        ),
        "round_100k_share": round(float((price % 100_000 == 0).mean()), 4),
        "non_zero_1k_share": round(float((price % 1_000 != 0).mean()), 4),
        "burst_intensity": round(float(last_5.sum()) / baseline, 4) if baseline > 0 else 0.0,
        "last_offer_price_toman": round(float(price[occurred.idxmax()]), 2),
        "last_offer_epoch": int(occurred.max()),
    }


def run_orderflow_rent_pod(
    tick_epoch: int,
    *,
    shadow_ledger_path: Path | str = DEFAULT_BUBBLE_SHADOW_LEDGER,
    offers_parquet_path: Path | str = DEFAULT_BUBBLE_OFFERS_PARQUET,
) -> tuple[list[PodSignal], PodHealth]:
    """LEGACY V1 orderflow pod (kept only for backward import compatibility).

    ``run_all_pods`` no longer runs this pod: V2 replaces it with the two
    orthogonal specialists ``offer_microstructure_pod`` (pure offer-to-offer
    relational dynamics) and ``regime_time_pod`` (regime x Tehran calendar).

    The old uncalibrated ``imbalance_60m * 30 bps`` tilt has been removed, so the
    published ``pred_bps`` is exactly the causally read ``offer_seq_hybrid``
    shadow arm.  Live offer-tail statistics stay in ``evidence`` as diagnostics
    only, with zero contribution to the point forecast.
    """

    started = time.perf_counter()
    tick = int(tick_epoch)
    _, _, session_fa = _tehran_parts(tick)

    shadow_rows: dict[str, dict[str, Any]] = {}
    shadow_latest = 0
    shadow_error = ""
    try:
        latest, grouped = _read_bubble_rows(shadow_ledger_path, tick)
        shadow_latest = int(latest)
        for horizon, arms in grouped.items():
            if OFFERFLOW_MODEL in arms:
                shadow_rows[horizon] = arms[OFFERFLOW_MODEL]
    except (FileNotFoundError, sqlite3.Error) as exc:
        shadow_error = f"{type(exc).__name__}: {exc}"

    offers: dict[str, Any] = {}
    offers_error = ""
    try:
        offers = _load_offer_tail(offers_parquet_path, tick)
        offers_error = str(offers.get("error") or "")
    except Exception as exc:  # parquet engines raise many error types
        offers_error = f"{type(exc).__name__}: {exc}"

    latency = _elapsed_ms(started)
    if not shadow_rows and not offers:
        return _flat_pack(
            tick,
            "orderflow_rent_pod",
            POD_HORIZONS,
            status="OFFLINE",
            error_msg=f"shadow[{shadow_error}] offers[{offers_error}]",
            latency_ms=latency,
        )

    imbalance = _safe_float(offers.get("imbalance_60m"))
    freshness = max(tick - shadow_latest, 0) if shadow_latest else 0

    signals: list[PodSignal] = []
    for horizon in POD_HORIZONS:
        row = shadow_rows.get(horizon)
        if row is not None:
            shadow_bps = (
                _safe_float(row.get("pred_change_bps"))
                if row.get("pred_change_bps") is not None
                else _safe_float(row.get("pred_final_bps"))
                - _safe_float(row.get("start_bubble_bps"))
            )
        else:
            shadow_bps = 0.0
        abshodeh_price = _safe_float(row.get("abshodeh_price_toman")) if row else 0.0
        parity = _safe_float(row.get("parity_price_toman")) if row else 0.0
        sigma = max(_safe_float(row.get("sigma_bps"), 18.0) if row else 18.0, 8.0)
        final_bps = shadow_bps
        if row is not None and offers:
            status = classify_freshness_status(
                freshness,
                tick_epoch=tick,
                market="TEHRAN",
                stale_after_sec=STALE_AFTER_SECONDS,
            )
        else:
            status = "DEGRADED"
        pred_toman = (
            abshodeh_price * math.expm1(final_bps / BPS) if abshodeh_price > 0 else 0.0
        )
        signals.append(
            _signal(
                tick,
                "orderflow_rent_pod",
                horizon,
                status=status,
                pred_bps=final_bps,
                pred_toman=pred_toman,
                p10_bps=final_bps - 1.2816 * sigma,
                p90_bps=final_bps + 1.2816 * sigma,
                regime=str(offers.get("session_fa") or session_fa),
                source_bar_epoch=shadow_latest or int(offers.get("last_offer_epoch", 0)),
                freshness_sec=freshness,
                latency_ms=latency,
                evidence={
                    "legacy_v1_pod": True,
                    "note_fa": (
                        "این پاد بازنشسته شد؛ در V2 جای آن را پاد ریزساختار آفر "
                        "و پاد رژیم-زمان گرفتند"
                    ),
                    "offer_seq_bps": round(shadow_bps, 3),
                    "fusion_weights": {"offer_seq": 1.0},
                    "diagnostic_tilt_removed": True,
                    "buy_sell_ratio_60m": offers.get("buy_sell_ratio_60m", 1.0),
                    "imbalance_60m": imbalance,
                    "conditional_share_60m": offers.get("conditional_share_60m", 0.0),
                    "ml_eligible_share_60m": offers.get("ml_eligible_share_60m", 0.0),
                    "round_100k_share": offers.get("round_100k_share", 0.0),
                    "non_zero_1k_share": offers.get("non_zero_1k_share", 0.0),
                    "burst_intensity": offers.get("burst_intensity", 0.0),
                    "offer_count_30m": offers.get("offer_count_30m", 0),
                    "offer_count_60m": offers.get("offer_count_60m", 0),
                    "offers_total_4h": offers.get("offers_total", 0),
                    "session_fa": str(offers.get("session_fa") or session_fa),
                    "last_offer_price_toman": offers.get("last_offer_price_toman", 0.0),
                    "abshodeh_price_toman": round(abshodeh_price, 2),
                    "parity_price_toman": round(parity, 2),
                    "crosses_overnight": bool(row.get("crosses_overnight")) if row else False,
                    "target_epoch": int(_safe_float(row.get("target_epoch"))) if row else 0,
                },
                strength=_clip(abs(final_bps) / 20.0, 0.0, 1.0),
            )
        )

    status = "OK"
    if not offers or not shadow_rows:
        status = "DEGRADED"
    elif freshness > STALE_AFTER_SECONDS:
        status = classify_freshness_status(
            freshness,
            tick_epoch=tick,
            market="TEHRAN",
            stale_after_sec=STALE_AFTER_SECONDS,
        )
    return signals, _health(
        "orderflow_rent_pod",
        tick,
        status,
        freshness_sec=freshness,
        latency_ms=latency,
        error_msg="; ".join(part for part in (shadow_error, offers_error) if part),
    )


# ---------------------------------------------------------------------------
# Pod 3: Herat dollar (patterns + TA V2) - shared plumbing
# ---------------------------------------------------------------------------

HERAT_PATTERN_TITLES_FA: dict[str, str] = {
    spec.code: spec.title_fa for spec in HERAT_PATTERNS
}
HERAT_PATTERN_SIDES: dict[str, str] = {
    spec.code: spec.expected_side for spec in HERAT_PATTERNS
}


def _load_herat_frames(
    ohlcv_db_path: Path | str,
    tick_epoch: int,
    *,
    tail_days: int = HERAT_TAIL_DAYS,
    full_history: bool = False,
) -> tuple[dict[str, AssetBars], dict[str, AssetBars]]:
    """Load close-shifted 5m + MTF Herat frames, strictly truncated."""

    tick = int(tick_epoch)
    floor = None if full_history else tick - int(tail_days) * 86_400
    bars_5m: dict[str, AssetBars] = {}
    for series in HERAT_SERIES:
        bars = shift_bars_to_close_epoch(
            load_asset_bars(ohlcv_db_path, "5m", series), 300
        )
        bars_5m[series] = _truncate_bars(bars, tick, floor)
    mtf_herat: dict[str, AssetBars] = {}
    for timeframe in MTF_TIMEFRAMES:
        bars = shift_bars_to_close_epoch(
            load_asset_bars(ohlcv_db_path, timeframe, "HERAT_PAPER_TOMORROW"),
            HERAT_TIMEFRAME_SECONDS[timeframe],
        )
        mtf_floor = None if floor is None else floor - 7 * 86_400
        mtf_herat[timeframe] = _truncate_bars(bars, tick, mtf_floor)
    return bars_5m, mtf_herat


def _pattern_columns(
    flags: Mapping[str, np.ndarray],
    horizons: Sequence[str],
    scales: Mapping[str, float],
) -> tuple[list[str], np.ndarray]:
    """Pattern summary block shared by training and live inference."""

    size = len(next(iter(flags.values()))) if flags else 0
    bull = np.zeros(size, dtype=np.float64)
    bear = np.zeros(size, dtype=np.float64)
    for spec in HERAT_PATTERNS:
        mask = flags.get(spec.code)
        if mask is None:
            continue
        mask_f = np.asarray(mask, dtype=np.float64)
        if spec.expected_side == "UP":
            bull += mask_f
        elif spec.expected_side == "DOWN":
            bear += mask_f
    net = bull - bear
    names: list[str] = ["pat_bull_count", "pat_bear_count", "pat_net_count"]
    columns: list[np.ndarray] = [bull, bear, net]
    for horizon in horizons:
        names.append(f"pat_score_{horizon}")
        columns.append(net * float(scales.get(horizon, 0.0)))
    for spec in HERAT_PATTERNS:
        if spec.code in flags:
            names.append(f"pat_flag_{spec.code}")
            columns.append(np.asarray(flags[spec.code], dtype=np.float64))
    matrix = (
        np.column_stack(columns) if columns and size else np.zeros((size, 0))
    )
    return names, matrix


def _fit_pattern_scales(
    net_count: np.ndarray,
    targets: Mapping[str, Any],
    fit_rows: np.ndarray,
    horizons: Sequence[str],
) -> dict[str, float]:
    """Causal one-parameter pattern scale per horizon (fit rows only)."""

    scales: dict[str, float] = {}
    rows = np.asarray(fit_rows, dtype=np.int64)
    for horizon in horizons:
        target = targets.get(horizon)
        if target is None:
            scales[horizon] = 0.0
            continue
        y = np.asarray(target.target_bps, dtype=np.float64)
        usable = rows[np.isfinite(y[rows])] if rows.size else np.zeros(0, dtype=np.int64)
        if usable.size < 40:
            scales[horizon] = 0.0
            continue
        x = np.asarray(net_count[usable], dtype=np.float64)
        denom = float(np.sum(x * x))
        beta = float(np.sum(x * y[usable]) / denom) if denom > 0.0 else 0.0
        scales[horizon] = float(np.clip(beta, -2.5, 2.5))
    return scales


def train_herat_v2_live_bundle(
    ohlcv_db_path: Path | str = DEFAULT_OHLCV_DB,
    bundle_path: Path | str | None = None,
    *,
    n_jobs: int = 4,
) -> dict[str, Any]:
    """Train the live Herat V2 bundle (patterns + TA V2 -> LightGBM L1)."""

    target_path = Path(bundle_path) if bundle_path else DEFAULT_HERAT_BUNDLE
    target_path.parent.mkdir(parents=True, exist_ok=True)
    started = time.perf_counter()

    bars_5m, mtf_herat = _load_herat_frames(
        ohlcv_db_path, int(time.time()), full_history=True
    )
    tom = bars_5m["HERAT_PAPER_TOMORROW"]
    if tom.n_bars < 500:
        raise RuntimeError(
            f"not enough HERAT_PAPER_TOMORROW bars for training: {tom.n_bars}"
        )
    epochs = np.asarray(tom.bar_epoch, dtype=np.int64)
    latest_epoch = int(epochs[-1])
    targets = build_herat_targets(tom, POD_HORIZONS)

    maturity = np.full(epochs.size, -1, dtype=np.int64)
    for horizon in POD_HORIZONS:
        maturity = np.maximum(
            maturity, np.asarray(targets[horizon].maturity_epoch, dtype=np.int64)
        )
    usable = np.flatnonzero((maturity > 0) & (maturity <= latest_epoch))
    if usable.size < 300:
        raise RuntimeError(f"not enough matured rows for training: {usable.size}")

    split_pos = int(0.82 * usable.size)
    split_pos = min(max(split_pos, 50), usable.size - 20)
    val_start_epoch = int(epochs[usable[split_pos]])
    embargo = val_start_epoch - 86_400
    fit_rows = usable[maturity[usable] <= embargo]
    if fit_rows.size < 200:
        fit_rows = usable[:split_pos]
    val_rows = usable[split_pos:]

    dom_names, dom_X, _dom_meta = compute_herat_domain_features(
        bars_5m, targets=targets
    )
    ta_names, ta_X = compute_upgraded_ta_v2_features(
        tom, mtf_herat, fit_rows=fit_rows
    )
    base_names = dom_names + ta_names
    base_X = (
        np.hstack([dom_X, ta_X])
        if tom.n_bars > 0
        else np.zeros((0, 0), dtype=np.float64)
    )
    flags = compute_pattern_flags(base_names, base_X, fit_rows)

    size = base_X.shape[0]
    bull = np.zeros(size, dtype=np.float64)
    bear = np.zeros(size, dtype=np.float64)
    for spec in HERAT_PATTERNS:
        mask = flags.get(spec.code)
        if mask is None:
            continue
        mask_f = np.asarray(mask, dtype=np.float64)
        if spec.expected_side == "UP":
            bull += mask_f
        elif spec.expected_side == "DOWN":
            bear += mask_f
    scales = _fit_pattern_scales(bull - bear, targets, fit_rows, POD_HORIZONS)
    pat_names, pat_X = _pattern_columns(flags, POD_HORIZONS, scales)
    feature_names = base_names + pat_names
    X_all = np.hstack([base_X, pat_X])

    models: dict[str, Any] = {}
    shrinkage: dict[str, dict[str, float]] = {}
    residuals: dict[str, dict[str, float]] = {}
    validation: dict[str, dict[str, float]] = {}
    for index, horizon in enumerate(POD_HORIZONS):
        target = targets[horizon]
        y = np.asarray(target.target_bps, dtype=np.float64)
        overnight = np.asarray(target.crosses_overnight, dtype=bool)
        ok_fit = fit_rows[np.isfinite(y[fit_rows])]
        ok_val = val_rows[np.isfinite(y[val_rows])]
        if ok_fit.size < 100 or ok_val.size < 20:
            continue
        model = fit_lightgbm_l1(
            X_all[ok_fit],
            y[ok_fit],
            X_val=X_all[ok_val],
            y_val=y[ok_val],
            num_leaves=7,
            max_depth=3,
            learning_rate=0.02,
            n_estimators=350,
            min_child_samples=60,
            colsample_bytree=0.5,
            reg_alpha=5.0,
            reg_lambda=25.0,
            n_jobs=int(n_jobs),
            seed=int(index),
        )
        raw = np.asarray(model.predict(X_all), dtype=np.float64)
        a_in = float(_fit_shrinkage(raw, y, ok_val[~overnight[ok_val]]))
        a_ov = float(_fit_shrinkage(raw, y, ok_val[overnight[ok_val]]))
        scaled = np.where(overnight, a_ov, a_in) * raw
        residual = y[ok_val] - scaled[ok_val]
        p10 = float(np.percentile(residual, 10)) if residual.size else 0.0
        p90 = float(np.percentile(residual, 90)) if residual.size else 0.0
        models[horizon] = model
        shrinkage[horizon] = {"intraday": a_in, "overnight": a_ov}
        residuals[horizon] = {
            "p10_bps": p10,
            "p90_bps": p90,
            "sigma_bps": float(np.std(residual)) if residual.size else 0.0,
        }
        mae = float(np.mean(np.abs(scaled[ok_val] - y[ok_val]))) if ok_val.size else 0.0
        zero_mae = float(np.mean(np.abs(y[ok_val]))) if ok_val.size else 0.0
        validation[horizon] = {
            "val_n": int(ok_val.size),
            "val_mae_bps": round(mae, 4),
            "val_zero_mae_bps": round(zero_mae, 4),
            "val_skill_pct": round(100.0 * (1.0 - mae / zero_mae), 3)
            if zero_mae > 0
            else 0.0,
        }

    if not models:
        raise RuntimeError("no Herat horizon model could be trained")

    bundle: dict[str, Any] = {
        "schema_version": "herat_v2_live_bundle_v1",
        "created_at_utc": utc_now_iso(),
        "latest_bar_epoch": latest_epoch,
        "n_bars": int(tom.n_bars),
        "fit_rows": int(fit_rows.size),
        "val_rows": int(val_rows.size),
        "horizons": list(POD_HORIZONS),
        "feature_names": feature_names,
        "models": models,
        "shrinkage": shrinkage,
        "residuals": residuals,
        "residual_convention": RESIDUAL_CONVENTION_ACTUAL_MINUS_PRED,
        "pattern_scales": scales,
        "validation": validation,
        "fit_flag_rows": np.asarray(fit_rows, dtype=np.int64),
        "train_seconds": round(time.perf_counter() - started, 2),
    }
    with open(target_path, "wb") as handle:
        handle.write(pickle.dumps(bundle, protocol=5))
    meta_path = target_path.with_name(f"{target_path.stem}_meta.json")
    write_json_atomic(
        meta_path,
        {
            "schema_version": bundle["schema_version"],
            "created_at_utc": bundle["created_at_utc"],
            "bundle_path": str(target_path),
            "latest_bar_epoch": latest_epoch,
            "n_bars": bundle["n_bars"],
            "fit_rows": bundle["fit_rows"],
            "val_rows": bundle["val_rows"],
            "horizons": bundle["horizons"],
            "n_features": len(feature_names),
            "pattern_scales": scales,
            "shrinkage": shrinkage,
            "residuals": residuals,
            "validation": validation,
            "train_seconds": bundle["train_seconds"],
        },
    )
    return {
        "bundle_path": str(target_path),
        "meta_path": str(meta_path),
        "horizons": list(models),
        "n_features": len(feature_names),
        "n_bars": bundle["n_bars"],
        "fit_rows": bundle["fit_rows"],
        "val_rows": bundle["val_rows"],
        "validation": validation,
        "pattern_scales": scales,
        "train_seconds": bundle["train_seconds"],
    }


def _align_features(
    required_names: Sequence[str], names: Sequence[str], matrix: np.ndarray
) -> np.ndarray:
    """Align a freshly computed matrix onto the bundle's feature order."""

    index = {name: position for position, name in enumerate(names)}
    out = np.zeros((matrix.shape[0], len(required_names)), dtype=np.float64)
    for column, name in enumerate(required_names):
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


def _pattern_calibration_rows(bundle: Mapping[str, Any], n_rows: int) -> np.ndarray:
    """Causal rows used to calibrate live pattern thresholds."""

    raw_rows = bundle.get("fit_flag_rows")
    if raw_rows is None:
        raw_rows = []
    rows = np.asarray(raw_rows, dtype=np.int64).reshape(-1)
    rows = rows[(rows >= 0) & (rows < int(n_rows))]
    if rows.size >= 20:
        return rows
    return np.arange(max(0, int(n_rows) - 500), int(n_rows), dtype=np.int64)


def _feature_value(
    names: Sequence[str], matrix: np.ndarray, name: str, row: int, default: float = 0.0
) -> float:
    index = {value: position for position, value in enumerate(names)}.get(name)
    if index is None or matrix.shape[0] == 0:
        return default
    return _safe_float(matrix[int(row), index], default)


def _snapshot_joint_entries(snapshot: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
    joint = snapshot.get("joint_latest") or []
    if isinstance(joint, dict):
        joint = [joint]
    entries: dict[str, dict[str, Any]] = {}
    for item in joint:
        if isinstance(item, dict) and item.get("horizon") in POD_HORIZONS:
            entries[str(item["horizon"])] = item
    return entries


def _herat_snapshot_fallback(
    tick_epoch: int,
    snapshot: Mapping[str, Any],
    *,
    status: str,
    error_msg: str,
    latency_ms: float,
    snapshot_path: Path | str,
    extra_evidence: Mapping[str, Any] | None = None,
) -> tuple[list[PodSignal], PodHealth]:
    """Fail open to the TA-shadow snapshot Herat forecasts."""

    tick = int(tick_epoch)
    joint = _snapshot_joint_entries(snapshot)
    assets = snapshot.get("assets") or {}
    asset15 = assets.get("HERAT_PAPER_TOMORROW|15m") or {}
    herat_close = _safe_float(asset15.get("latest_close"))
    source_epoch = int(_safe_float(asset15.get("timestamp"))) or 0
    forecasts = asset15.get("forecasts") or {}
    if not joint and not forecasts:
        return _flat_pack(
            tick,
            "herat_pod",
            POD_HORIZONS,
            status="OFFLINE",
            error_msg=error_msg or f"no Herat fallback in {snapshot_path}",
            latency_ms=latency_ms,
        )

    signals: list[PodSignal] = []
    for horizon in POD_HORIZONS:
        entry = joint.get(horizon)
        if entry is not None:
            bps = _safe_float(entry.get("herat_ens_bps"))
            rule_bps = _safe_float(entry.get("herat_rule_bps"))
            regime = str(entry.get("herat_regime") or "UNKNOWN")
            breakthrough = bool(entry.get("recent_break"))
            origin_epoch = int(_safe_float(entry.get("origin_epoch"))) or source_epoch
            target_epoch = int(_safe_float(entry.get("target_epoch")))
            herat_price = herat_close
        else:
            key = "H16" if horizon == "240m" else "H4"
            forecast = forecasts.get(key) or {}
            scale = 0.55 if horizon == "30m" else 1.0
            bps = scale * _safe_float(forecast.get("ret_p50_bps"))
            rule_bps = 0.6 * bps
            regime = str(asset15.get("regime") or "UNKNOWN")
            breakthrough = False
            origin_epoch = source_epoch
            target_epoch = tick + HORIZON_SECONDS[horizon]
            herat_price = herat_close
        sigma = max(abs(bps) * 0.6, 6.0)
        signals.append(
            _signal(
                tick,
                "herat_pod",
                horizon,
                status="DEGRADED",
                pred_bps=bps,
                pred_toman=herat_price * math.expm1(bps / BPS),
                p10_bps=bps - 1.2816 * sigma,
                p90_bps=bps + 1.2816 * sigma,
                regime=regime,
                source_bar_epoch=origin_epoch,
                freshness_sec=max(tick - origin_epoch, 0) if origin_epoch else 0,
                latency_ms=latency_ms,
                evidence={
                    "source": str(snapshot_path),
                    "fallback": "ta_shadow_snapshot",
                    "ta_v1_rule_bps": round(rule_bps, 3),
                    "herat_price_toman": round(herat_price, 2),
                    "recent_break": breakthrough,
                    "target_epoch": target_epoch,
                    **dict(extra_evidence or {}),
                },
            )
        )
    return signals, _health(
        "herat_pod",
        tick,
        status,
        freshness_sec=max(tick - source_epoch, 0) if source_epoch else 0,
        latency_ms=latency_ms,
        error_msg=error_msg,
    )


def _herat_market_evidence(
    names: Sequence[str],
    matrix: np.ndarray,
    row: int,
    bars_5m: Mapping[str, AssetBars],
    tick_epoch: int,
    snapshot: Mapping[str, Any],
    joint_entry: Mapping[str, Any] | None,
    active_patterns: Sequence[Mapping[str, Any]],
) -> dict[str, Any]:
    """Compact live Herat market picture (all values causal)."""

    tick = int(tick_epoch)
    tom = bars_5m.get("HERAT_PAPER_TOMORROW")
    today = bars_5m.get("HERAT_PAPER_TODAY")
    usdt = bars_5m.get("USDT_IRT")
    tom_close = float(tom.close[-1]) if tom is not None and tom.n_bars else 0.0
    today_age = (
        int(max(tick - int(np.asarray(today.bar_epoch)[-1]), 0))
        if today is not None and today.n_bars
        else 0
    )
    usdt_close = float(usdt.close[-1]) if usdt is not None and usdt.n_bars else 0.0
    entry = joint_entry or {}
    return {
        "herat_price_toman": round(tom_close, 2),
        "herat_today_price_toman": round(
            float(today.close[-1]), 2
        ) if today is not None and today.n_bars else 0.0,
        "herat_cash_price_toman": round(
            float(bars_5m["HERAT_CASH"].close[-1]), 2
        ) if bars_5m.get("HERAT_CASH") is not None and bars_5m["HERAT_CASH"].n_bars else 0.0,
        "tom_minus_cash_bps": round(
            _feature_value(names, matrix, "herat_tom_minus_cash_bps", row), 3
        ),
        "tom_minus_today_bps": round(
            _feature_value(names, matrix, "herat_tom_minus_today_bps", row), 3
        ),
        "today_age_sec": today_age,
        "all3_log_buy_sell_1h": round(
            _feature_value(names, matrix, "herat_all3_log_bs_1h", row), 3
        ),
        "tom_cvd_1h_z": round(
            _feature_value(names, matrix, "tom_cvd_1h_z", row), 3
        ),
        "cash_bs_imb_1h": round(
            _feature_value(names, matrix, "cash_bs_imb_1h", row), 3
        ),
        "usdt_irt_close": round(usdt_close, 2),
        "usdt_lead_diff_1h": round(
            _feature_value(names, matrix, "usdt_lead_diff_1h", row), 3
        ),
        "usdt_overnight_gap_bps": round(
            _feature_value(names, matrix, "usdt_overnight_gap_bps", row), 3
        ),
        "usdt_ret_1h_bps": round(
            _feature_value(names, matrix, "usdt_ret_1h_bps", row), 3
        ),
        "mtf_trend_confluence": round(
            _feature_value(names, matrix, "mtf_trend_confluence", row), 3
        ),
        "ta_v1_rule_bps": round(_safe_float(entry.get("herat_rule_bps")), 3),
        "ta_v1_ens_bps": round(_safe_float(entry.get("herat_ens_bps")), 3),
        "ta_v1_regime": str(entry.get("herat_regime") or ""),
        "recent_break": bool(entry.get("recent_break")) if entry else False,
        "active_patterns": [dict(item) for item in active_patterns],
        "snapshot_bundle_id": str(snapshot.get("bundle_id") or ""),
    }


def run_herat_pod(
    tick_epoch: int,
    *,
    ohlcv_db_path: Path | str = DEFAULT_OHLCV_DB,
    bundle_path: Path | str | None = None,
    ta_snapshot_path: Path | str = DEFAULT_TA_SHADOW_SNAPSHOT,
    iran_news_signals: Sequence[PodSignal] | None = None,
) -> tuple[list[PodSignal], PodHealth]:
    """Herat dollar pod: patterns + TA V2 LightGBM with snapshot fallback."""

    started = time.perf_counter()
    tick = int(tick_epoch)
    snapshot = load_json_snapshot(ta_snapshot_path)
    joint = _snapshot_joint_entries(snapshot)
    bundle_file = Path(bundle_path) if bundle_path else DEFAULT_HERAT_BUNDLE

    bundle: dict[str, Any] | None = None
    bundle_error = ""
    if bundle_file.exists():
        try:
            with open(bundle_file, "rb") as handle:
                loaded = pickle.load(handle)
            if isinstance(loaded, dict) and loaded.get("models"):
                bundle = loaded
            else:
                bundle_error = "bundle payload is not a Herat V2 bundle"
        except Exception as exc:
            bundle_error = f"bundle unreadable: {type(exc).__name__}: {exc}"
    else:
        bundle_error = f"bundle missing: {bundle_file}"

    if bundle is None:
        return _herat_snapshot_fallback(
            tick,
            snapshot,
            status="DEGRADED" if (joint or snapshot.get("assets")) else "OFFLINE",
            error_msg=bundle_error,
            latency_ms=_elapsed_ms(started),
            snapshot_path=ta_snapshot_path,
        )

    try:
        bars_5m, mtf_herat = _load_herat_frames(ohlcv_db_path, tick)
        tom = bars_5m["HERAT_PAPER_TOMORROW"]
        if tom.n_bars < 144:
            return _herat_snapshot_fallback(
                tick,
                snapshot,
                status="DEGRADED",
                error_msg=f"insufficient Herat 5m bars: {tom.n_bars}",
                latency_ms=_elapsed_ms(started),
                snapshot_path=ta_snapshot_path,
            )
        live_targets = build_herat_targets(tom, POD_HORIZONS)
        dom_names, dom_X, _meta = compute_herat_domain_features(
            bars_5m, targets=live_targets
        )
        ta_names, ta_X = compute_upgraded_ta_v2_features(tom, mtf_herat)
        base_names = dom_names + ta_names
        base_X = np.hstack([dom_X, ta_X])
        fit_rows = _pattern_calibration_rows(bundle, base_X.shape[0])
        flags = compute_pattern_flags(base_names, base_X, fit_rows)
        pat_names, pat_X = _pattern_columns(
            flags, POD_HORIZONS, bundle.get("pattern_scales") or {}
        )
        names = base_names + pat_names
        matrix = np.hstack([base_X, pat_X])
        aligned = _align_features(bundle["feature_names"], names, matrix)
        last_row = int(aligned.shape[0] - 1)

        last_epoch = int(np.asarray(tom.bar_epoch, dtype=np.int64)[-1])
        freshness = max(tick - last_epoch, 0)
        active_patterns = [
            {"code": code, "title_fa": HERAT_PATTERN_TITLES_FA.get(code, code)}
            for code, mask in flags.items()
            if np.asarray(mask, dtype=bool).size and bool(mask[last_row])
        ]
        evidence = _herat_market_evidence(
            names,
            matrix,
            last_row,
            bars_5m,
            tick,
            snapshot,
            joint.get("60m"),
            active_patterns,
        )
        evidence["bundle_path"] = str(bundle_file)
        evidence["n_features"] = len(bundle["feature_names"])

        news_by_h = {
            str(s.horizon): s
            for s in (iran_news_signals or [])
            if str(s.pod_name) == "iran_news_pod" and str(s.status) == "OK"
        }
        latency = _elapsed_ms(started)
        signals: list[PodSignal] = []
        missing: list[str] = []
        for horizon in POD_HORIZONS:
            model = bundle["models"].get(horizon)
            if model is None:
                missing.append(horizon)
                continue
            target_epoch = tick + HORIZON_SECONDS[horizon]
            overnight = _crosses_overnight(tick, target_epoch)
            raw = float(np.asarray(model.predict(aligned[last_row : last_row + 1]))[0])
            shrink = (bundle.get("shrinkage") or {}).get(horizon) or {}
            alpha = _safe_float(
                shrink.get("overnight" if overnight else "intraday"), 1.0
            )
            pure_ta_bps = float(alpha * raw)
            pure_ta_toman = evidence["herat_price_toman"] * math.expm1(pure_ta_bps / BPS)
            pred_bps = pure_ta_bps
            band = (bundle.get("residuals") or {}).get(horizon) or {}
            residual_convention = bundle.get("residual_convention")
            res_p10 = _safe_float(band.get("p10_bps"))
            res_p90 = _safe_float(band.get("p90_bps"))
            conf = _clip(
                0.45 + abs(pure_ta_bps) / 90.0 + (0.1 if active_patterns else 0.0),
                0.0,
                1.0,
            )
            # Pure-TA reference kept aside *before* any news adjustment so the
            # no-news comparator can be rebuilt from an identical snapshot.
            pure_ta_confidence = conf
            pure_ta_direction = direction_from_bps(pure_ta_bps)
            pure_ta_p10_bps, pure_ta_p90_bps = _apply_residual_band(
                pure_ta_bps, band, residual_convention=residual_convention
            )
            band_scale = 1.0
            herat_status = classify_freshness_status(
                freshness,
                tick_epoch=tick,
                market="HERAT",
                stale_after_sec=STALE_AFTER_SECONDS,
            )
            news_suppressed_reason = ""

            ns = news_by_h.get(horizon)
            news_align = "NONE"
            high_fx_bias = 0.0
            news_nudge_bps = 0.0
            if ns is not None and herat_status != "OK":
                # News may never nudge or boost a stale/closed Herat snapshot:
                # the market data itself is not tradable, so the pure-TA
                # reference stays exactly as computed above.
                news_suppressed_reason = f"market_{herat_status.lower()}"
            elif ns is not None:
                nev = ns.evidence or {}
                high_fx_bias = _safe_float(nev.get("high_fx_bias"), 0.0)
                high_cnt = int(nev.get("high_impact_count") or 0)
                if high_cnt >= 1 and abs(high_fx_bias) >= 0.25:
                    if abs(pure_ta_bps) >= 1.5:
                        news_align = (
                            "ALIGNED" if (pure_ta_bps * high_fx_bias) > 0.0 else "CONFLICTED"
                        )
                    if news_align == "ALIGNED":
                        conf = _clip(conf + 0.10, 0.0, 1.0)
                    elif news_align == "CONFLICTED":
                        conf = _clip(conf * 0.75, 0.1, 1.0)
                        band_scale = 1.25
                    if abs(high_fx_bias) >= 0.45:
                        max_nudge = 4.0 if horizon == "30m" else 8.0
                        news_nudge_bps = round(
                            _clip(high_fx_bias * 8.0, -max_nudge, max_nudge), 3
                        )
                        pred_bps = pure_ta_bps + news_nudge_bps

            p10, p90 = _apply_residual_band(
                pred_bps,
                {
                    "p10_bps": res_p10 * band_scale,
                    "p90_bps": res_p90 * band_scale,
                },
                residual_convention=residual_convention,
            )
            signals.append(
                _signal(
                    tick,
                    "herat_pod",
                    horizon,
                    status=herat_status,
                    pred_bps=pred_bps,
                    pred_toman=evidence["herat_price_toman"]
                    * math.expm1(pred_bps / BPS),
                    p10_bps=p10,
                    p90_bps=p90,
                    regime=str(
                        joint.get("60m", {}).get("herat_regime") or "UNKNOWN"
                    ),
                    source_bar_epoch=last_epoch,
                    freshness_sec=freshness,
                    latency_ms=latency,
                    evidence={
                        **evidence,
                        "shrinkage_alpha": round(alpha, 4),
                        "crosses_overnight": overnight,
                        "target_epoch": target_epoch,
                        "p10_residual_bps": round(_safe_float(band.get("p10_bps")), 3),
                        "p90_residual_bps": round(_safe_float(band.get("p90_bps")), 3),
                        "pure_ta_pred_bps": round(pure_ta_bps, 3),
                        "pure_ta_pred_toman": round(pure_ta_toman, 2),
                        "pure_ta_confidence": round(pure_ta_confidence, 4),
                        "pure_ta_p10_bps": round(pure_ta_p10_bps, 3),
                        "pure_ta_p90_bps": round(pure_ta_p90_bps, 3),
                        "pure_ta_direction": pure_ta_direction,
                        "news_nudge_bps": news_nudge_bps,
                        "news_alignment": news_align,
                        "news_suppressed_reason": news_suppressed_reason,
                        "iran_high_fx_bias": round(high_fx_bias, 3),
                    },
                    strength=_clip(abs(pred_bps) / 30.0, 0.0, 1.0),
                    confidence=conf,
                )
            )
        if not signals:
            return _herat_snapshot_fallback(
                tick,
                snapshot,
                status="DEGRADED",
                error_msg="bundle has no usable horizon model",
                latency_ms=latency,
                snapshot_path=ta_snapshot_path,
            )
        status = classify_freshness_status(
            freshness,
            tick_epoch=tick,
            market="HERAT",
            stale_after_sec=STALE_AFTER_SECONDS,
        )
        if missing:
            status = "DEGRADED"
        return signals, _health(
            "herat_pod",
            tick,
            status,
            freshness_sec=freshness,
            latency_ms=latency,
            error_msg=(f"missing horizons: {', '.join(missing)}" if missing else ""),
        )
    except Exception as exc:
        return _herat_snapshot_fallback(
            tick,
            snapshot,
            status="DEGRADED" if (joint or snapshot.get("assets")) else "OFFLINE",
            error_msg=f"{type(exc).__name__}: {exc}",
            latency_ms=_elapsed_ms(started),
            snapshot_path=ta_snapshot_path,
        )


# ---------------------------------------------------------------------------
# Pod 4: structure / global (XAUUSD + parity + S/R structure)
# ---------------------------------------------------------------------------


def _session_levels(
    bars: AssetBars | None, tick_epoch: int
) -> dict[str, float]:
    """PDH/PDL and Tehran-session VWAP distance for one asset (causal)."""

    if bars is None or bars.n_bars == 0:
        return {}
    epochs = np.asarray(bars.bar_epoch, dtype=np.int64)
    close = np.asarray(bars.close, dtype=np.float64)
    high = np.asarray(bars.high, dtype=np.float64)
    low = np.asarray(bars.low, dtype=np.float64)
    ticks = np.asarray(bars.tick_count, dtype=np.float64)
    days = np.asarray(
        [datetime.fromtimestamp(int(value), tz=TEHRAN_TZ).date() for value in epochs]
    )
    today = datetime.fromtimestamp(int(tick_epoch), tz=TEHRAN_TZ).date()
    today_mask = days == today
    prior_mask = days < today
    price = float(close[-1])
    out: dict[str, float] = {"close": round(price, 4)}
    if bool(today_mask.any()):
        weights = np.where(ticks[today_mask] > 0, ticks[today_mask], 1.0)
        vwap = float(np.sum(close[today_mask] * weights) / np.sum(weights))
        out["session_vwap"] = round(vwap, 4)
        out["dist_session_vwap_bps"] = round(BPS * math.log(price / vwap), 3) if vwap > 0 else 0.0
    if bool(prior_mask.any()):
        prior_days = days[prior_mask]
        last_prior = max(prior_days)
        block = prior_mask & (days == last_prior)
        pdh = float(np.max(high[block]))
        pdl = float(np.min(low[block]))
        out["pdh"] = round(pdh, 4)
        out["pdl"] = round(pdl, 4)
        out["dist_pdh_bps"] = round(BPS * math.log(price / pdh), 3) if pdh > 0 else 0.0
        out["dist_pdl_bps"] = round(BPS * math.log(price / pdl), 3) if pdl > 0 else 0.0
    return out


def _zone_pressure_bps(
    asset_snapshot: Mapping[str, Any], price: float
) -> tuple[float, dict[str, Any]]:
    """Small mean-reverting push away from the closest S/R wall."""

    supports = [
        z for z in (asset_snapshot.get("support_zones") or []) if isinstance(z, dict)
    ]
    resistances = [
        z
        for z in (asset_snapshot.get("resistance_zones") or [])
        if isinstance(z, dict)
    ]
    pressure = 0.0
    detail: dict[str, Any] = {"nearest_support": None, "nearest_resistance": None}
    if supports:
        nearest_support = min(
            supports,
            key=lambda z: abs(_safe_float(z.get("distance_atr"), 99.0)),
        )
        distance = abs(_safe_float(nearest_support.get("distance_atr"), 99.0))
        detail["nearest_support"] = {
            "level": round(_safe_float(nearest_support.get("level")), 4),
            "touches": int(_safe_float(nearest_support.get("touches"))),
            "strength": round(_safe_float(nearest_support.get("strength")), 4),
            "distance_atr": round(distance, 4),
        }
        if distance <= 0.5:
            pressure += 3.0
    if resistances:
        nearest_resistance = min(
            resistances,
            key=lambda z: abs(_safe_float(z.get("distance_atr"), 99.0)),
        )
        distance = abs(_safe_float(nearest_resistance.get("distance_atr"), 99.0))
        detail["nearest_resistance"] = {
            "level": round(_safe_float(nearest_resistance.get("level")), 4),
            "touches": int(_safe_float(nearest_resistance.get("touches"))),
            "strength": round(_safe_float(nearest_resistance.get("strength")), 4),
            "distance_atr": round(distance, 4),
        }
        if distance <= 0.5:
            pressure -= 3.0
    detail["price"] = round(float(price), 4)
    return pressure, detail


def _momentum_bps(bars: AssetBars | None, minutes: int) -> float:
    """Realised same-length momentum in bps (causal, clipped)."""

    if bars is None or bars.n_bars < 2:
        return 0.0
    close = np.asarray(bars.close, dtype=np.float64)
    steps = max(int(round(minutes / 5.0)), 1)
    if close.size <= steps:
        steps = close.size - 1
    start = float(close[-1 - steps])
    end = float(close[-1])
    if start <= 0.0 or end <= 0.0:
        return 0.0
    return _clip(BPS * math.log(end / start), -80.0, 80.0)


def run_structure_global_pod(
    tick_epoch: int,
    *,
    ta_snapshot_path: Path | str = DEFAULT_TA_SHADOW_SNAPSHOT,
    ohlcv_db_path: Path | str = DEFAULT_OHLCV_DB,
    xau_cloud_signals: Sequence[PodSignal] | None = None,
    global_news_signals: Sequence[PodSignal] | None = None,
) -> tuple[list[PodSignal], PodHealth]:
    """Global structure pod: XAUUSD regime/forecast + parity + S/R levels."""

    started = time.perf_counter()
    tick = int(tick_epoch)
    snapshot = load_json_snapshot(ta_snapshot_path)
    assets = snapshot.get("assets") or {}
    errors: list[str] = []

    bars: dict[str, AssetBars] = {}
    try:
        for asset in (
            "XAUUSD",
            "USDT_IRT",
            "ABSHODEH_PAPER_TOMORROW",
            "HERAT_PAPER_TOMORROW",
        ):
            raw_bars = shift_bars_to_close_epoch(
                load_asset_bars(ohlcv_db_path, "5m", asset), 300
            )
            bars[asset] = _truncate_bars(raw_bars, tick, tick - 10 * 86_400)
    except Exception as exc:
        errors.append(f"{type(exc).__name__}: {exc}")

    xau_asset = assets.get("XAUUSD|15m") or {}
    xau_asset_1h = assets.get("XAUUSD|1h") or {}
    absh_asset = assets.get("ABSHODEH_PAPER_TOMORROW|1h") or {}
    herat_asset = assets.get("HERAT_PAPER_TOMORROW|1h") or {}

    absh_close = float(
        bars["ABSHODEH_PAPER_TOMORROW"].close[-1]
    ) if bars.get("ABSHODEH_PAPER_TOMORROW") is not None and bars["ABSHODEH_PAPER_TOMORROW"].n_bars else 0.0
    herat_close = float(
        bars["HERAT_PAPER_TOMORROW"].close[-1]
    ) if bars.get("HERAT_PAPER_TOMORROW") is not None and bars["HERAT_PAPER_TOMORROW"].n_bars else 0.0
    xau_close = float(
        bars["XAUUSD"].close[-1]
    ) if bars.get("XAUUSD") is not None and bars["XAUUSD"].n_bars else _safe_float(xau_asset.get("latest_close"))
    usdt_close = float(
        bars["USDT_IRT"].close[-1]
    ) if bars.get("USDT_IRT") is not None and bars["USDT_IRT"].n_bars else 0.0

    if not assets and not bars:
        return _flat_pack(
            tick,
            "structure_global_pod",
            POD_HORIZONS,
            status="OFFLINE",
            error_msg="; ".join(errors) or "no TA snapshot and no OHLCV bars",
            latency_ms=_elapsed_ms(started),
        )

    forecasts = xau_asset.get("forecasts") or {}
    forecast_h4 = forecasts.get("H4") or {}
    forecast_h16 = forecasts.get("H16") or {}
    forecast_1h = (xau_asset_1h.get("forecasts") or {}).get("H4") or {}
    source_epoch = int(_safe_float(xau_asset.get("timestamp"))) or int(
        _safe_float(snapshot.get("generated_at_epoch"))
    )
    regime = str(xau_asset.get("regime") or "UNKNOWN")
    regime_1h = str(xau_asset_1h.get("regime") or regime)
    fresh = max(tick - source_epoch, 0) if source_epoch else 0

    zone_pressure, zone_detail = _zone_pressure_bps(xau_asset, xau_close)
    absh_levels = _session_levels(bars.get("ABSHODEH_PAPER_TOMORROW"), tick)
    herat_levels = _session_levels(bars.get("HERAT_PAPER_TOMORROW"), tick)
    latency = _elapsed_ms(started)

    cloud_by_h = {
        str(s.horizon): s
        for s in (xau_cloud_signals or [])
        if str(s.pod_name) == "xau_cloud_news_pod" and str(s.status) == "OK"
    }
    gnews_by_h = {
        str(s.horizon): s
        for s in (global_news_signals or [])
        if str(s.pod_name) == "global_macro_news_pod" and str(s.status) == "OK"
    }

    signals: list[PodSignal] = []
    for horizon in POD_HORIZONS:
        minutes = HORIZON_MINUTES[horizon]
        if horizon == "240m":
            xau_fc = _safe_float(forecast_h16.get("ret_p50_bps"))
        elif horizon == "60m":
            xau_fc = _safe_float(forecast_h4.get("ret_p50_bps"))
        else:
            xau_fc = 0.5 * _safe_float(forecast_h4.get("ret_p50_bps"))
        if abs(xau_fc) < 1e-9 and forecast_1h:
            # ``1h|H4`` is already a 4-hour (240m) forecast, so shorter horizons
            # take a *fraction* of it -- never a multiple.
            xau_fc = _safe_float(forecast_1h.get("ret_p50_bps")) * (
                STRUCTURE_1H_FALLBACK_SCALE.get(horizon, 0.25)
            )
        parity_drift = _momentum_bps(bars.get("XAUUSD"), minutes)
        usdt_drift = _momentum_bps(bars.get("USDT_IRT"), minutes)
        pure_ta_bps = xau_fc + 0.45 * zone_pressure
        pure_ta_toman = (
            absh_close * math.expm1(pure_ta_bps / BPS) if absh_close > 0 else 0.0
        )
        sigma = max(0.6 * abs(xau_fc) + 0.45 * abs(zone_pressure), 8.0)
        conf = _clip(0.35 + abs(pure_ta_bps) / 65.0, 0.15, 0.85)
        pure_ta_conf = conf
        pure_ta_p10_bps = pure_ta_bps - 1.2816 * sigma
        pure_ta_p90_bps = pure_ta_bps + 1.2816 * sigma
        pure_ta_direction = direction_from_bps(pure_ta_bps)

        csig = cloud_by_h.get(horizon)
        gsig = gnews_by_h.get(horizon)
        cloud_nudge_bps = 0.0
        breaking_news_nudge_bps = 0.0
        xau_cloud_bias = 0.0
        ext_bias = 0.0
        global_news_effective_score = 0.0
        global_news_dominant_ladder = "NONE"
        fresh_breaking_since_cloud = False
        if csig is not None:
            xau_cloud_bias = _safe_float(
                (csig.evidence or {}).get("directional_bias"), 0.0
            )
            ext_bias = xau_cloud_bias
            cap = 10.0 if horizon == "30m" else (16.0 if horizon == "60m" else 24.0)
            cloud_nudge_bps = round(
                _clip(0.35 * _safe_float(csig.pred_bps) * _safe_float(csig.confidence), -cap, cap),
                3,
            )
        # The global macro/news pod is ALWAYS inspected. A fresh breaking
        # catalyst must never be dropped just because the 90m cloud strategist
        # already exists (this replaces the legacy `elif gsig is not None:`
        # blind spot that silently ignored kinetic/policy news).
        if gsig is not None:
            g_evidence = gsig.evidence or {}
            global_news_effective_score = _safe_float(
                g_evidence.get("xau_effective_score"),
                _safe_float(g_evidence.get("effective_score"), 0.0),
            )
            global_news_dominant_ladder = str(
                g_evidence.get("dominant_ladder") or "NONE"
            )
            high_xau = _safe_float(g_evidence.get("high_xau_bias"), 0.0)
            high_cnt = int(g_evidence.get("high_impact_count") or 0)
            strong_ladder = global_news_dominant_ladder in (
                "L3_POLICY_ACTION",
                "L4_KINETIC_CLOSURE",
            )
            phase0a1_active = abs(global_news_effective_score) >= 0.15
            legacy_active = high_cnt >= 1 and abs(high_xau) >= 0.45
            if phase0a1_active or legacy_active:
                breaking_cap = (
                    4.0 if horizon == "30m" else (8.0 if horizon == "60m" else 12.0)
                )
                if phase0a1_active:
                    magnitude = _clip(
                        global_news_effective_score
                        * (12.0 if strong_ladder else 8.0),
                        -breaking_cap,
                        breaking_cap,
                    )
                else:
                    magnitude = _clip(high_xau * 8.0, -breaking_cap, breaking_cap)
                catalyst_epoch = 0
                for item in list(g_evidence.get("top_catalysts") or []):
                    if not isinstance(item, dict):
                        continue
                    if str(item.get("event_status") or "") in ("DENIED", "CANCELLED"):
                        continue
                    if str(item.get("tape_status") or "") in (
                        "TAPE_PRICED_IN_FLAT",
                        "TAPE_REVERSED",
                    ):
                        continue
                    if abs(_safe_float(item.get("effective_score"), 0.0)) <= 0.0:
                        continue
                    try:
                        age_min = float(item.get("age_min"))
                    except (TypeError, ValueError):
                        continue
                    if not math.isfinite(age_min) or age_min < 0.0:
                        continue
                    candidate = int(gsig.tick_epoch) - int(age_min * 60.0)
                    if candidate > catalyst_epoch:
                        catalyst_epoch = candidate
                cloud_source_epoch = (
                    int(csig.source_bar_epoch) if csig is not None else 0
                )
                fresh_breaking_since_cloud = bool(
                    csig is None
                    or cloud_source_epoch <= 0
                    or (
                        catalyst_epoch > 0
                        and catalyst_epoch > cloud_source_epoch
                    )
                )
                breaking_news_nudge_bps = round(
                    magnitude
                    if fresh_breaking_since_cloud
                    else 0.25 * magnitude,
                    3,
                )
                if csig is not None:
                    total_cap = (
                        12.0 if horizon == "30m" else (20.0 if horizon == "60m" else 28.0)
                    )
                    total_nudge = cloud_nudge_bps + breaking_news_nudge_bps
                    if abs(total_nudge) > total_cap and abs(total_nudge) > 0.0:
                        scale = total_cap / abs(total_nudge)
                        cloud_nudge_bps = round(cloud_nudge_bps * scale, 3)
                        breaking_news_nudge_bps = round(
                            breaking_news_nudge_bps * scale, 3
                        )
                    if fresh_breaking_since_cloud:
                        ext_bias = (
                            global_news_effective_score
                            if phase0a1_active
                            else high_xau
                        )
                else:
                    ext_bias = (
                        global_news_effective_score
                        if phase0a1_active
                        else high_xau
                    )
            elif csig is None and high_cnt >= 1 and abs(high_xau) >= 0.25:
                ext_bias = high_xau

        news_align = "NONE"
        if abs(ext_bias) >= 0.15:
            if abs(pure_ta_bps) >= 1.5:
                news_align = (
                    "ALIGNED" if (pure_ta_bps * ext_bias) > 0.0 else "CONFLICTED"
                )
            elif csig is not None or gsig is not None:
                news_align = "ALIGNED"
            if news_align == "ALIGNED":
                conf = _clip(conf + 0.12, 0.0, 0.95)
            elif news_align == "CONFLICTED":
                conf = _clip(conf * 0.75, 0.10, 0.95)
                sigma *= 1.25

        final_bps = pure_ta_bps + cloud_nudge_bps + breaking_news_nudge_bps
        status = classify_freshness_status(
            fresh,
            tick_epoch=tick,
            market="GLOBAL_XAU",
            stale_after_sec=STALE_AFTER_SECONDS,
        )
        if not assets and csig is None:
            status = "DEGRADED"
        signals.append(
            _signal(
                tick,
                "structure_global_pod",
                horizon,
                status=status,
                pred_bps=final_bps,
                pred_toman=absh_close * math.expm1(final_bps / BPS) if absh_close > 0 else 0.0,
                p10_bps=final_bps - 1.2816 * sigma,
                p90_bps=final_bps + 1.2816 * sigma,
                regime=regime,
                source_bar_epoch=source_epoch,
                freshness_sec=fresh,
                latency_ms=latency,
                evidence={
                    "xauusd_close": round(xau_close, 3),
                    "xauusd_forecast_bps": round(xau_fc, 3),
                    "xauusd_h4_p50_bps": round(_safe_float(forecast_h4.get("ret_p50_bps")), 3),
                    "xauusd_h16_p50_bps": round(_safe_float(forecast_h16.get("ret_p50_bps")), 3),
                    "xauusd_regime": regime,
                    "xauusd_regime_1h": regime_1h,
                    "xauusd_regime_fa": str(xau_asset.get("regime_fa") or ""),
                    "xauusd_rsi_14": round(_safe_float(xau_asset.get("rsi_14")), 3),
                    "xauusd_last_bos": _safe_float(xau_asset.get("last_bos")),
                    "xauusd_last_choch": _safe_float(xau_asset.get("last_choch")),
                    "xauusd_trend_state": int(_safe_float(xau_asset.get("trend_state"))),
                    "tri_asset_alignment": round(
                        _safe_float(xau_asset.get("tri_asset_alignment_score")), 3
                    ),
                    "zones": zone_detail,
                    "abshodeh_close_toman": round(absh_close, 2),
                    "herat_close_toman": round(herat_close, 2),
                    "usdt_irt_close": round(usdt_close, 2),
                    "usdt_drift_bps": round(usdt_drift, 3),
                    "session_fa": _tehran_parts(tick)[2],
                    "parity_drift_bps": round(parity_drift, 3),
                    "cross_asset_drift_moved": True,
                    "note_fa": (
                        "کشش درفت بین‌بازاری از این پاد حذف شد و به پاد "
                        "هم‌سویی بین‌بازاری (آموزش‌دیده و علّی) منتقل شد"
                    ),
                    "abshodeh_levels": absh_levels,
                    "herat_levels": herat_levels,
                    "abshodeh_support": (absh_asset.get("support_zones") or [])[:2],
                    "abshodeh_resistance": (absh_asset.get("resistance_zones") or [])[:2],
                    "herat_support": (herat_asset.get("support_zones") or [])[:2],
                    "herat_resistance": (herat_asset.get("resistance_zones") or [])[:2],
                    "crosses_overnight": _crosses_overnight(
                        tick, tick + HORIZON_SECONDS[horizon]
                    ),
                    "target_epoch": tick + HORIZON_SECONDS[horizon],
                    "pure_ta_pred_bps": round(pure_ta_bps, 3),
                    "pure_ta_pred_toman": round(pure_ta_toman, 2),
                    "pure_ta_confidence": round(pure_ta_conf, 4),
                    "pure_ta_p10_bps": round(pure_ta_p10_bps, 3),
                    "pure_ta_p90_bps": round(pure_ta_p90_bps, 3),
                    "pure_ta_direction": pure_ta_direction,
                    "cloud_nudge_bps": cloud_nudge_bps,
                    "breaking_news_nudge_bps": breaking_news_nudge_bps,
                    "fresh_breaking_since_cloud": bool(fresh_breaking_since_cloud),
                    "global_news_effective_score": round(
                        global_news_effective_score, 4
                    ),
                    "global_news_dominant_ladder": global_news_dominant_ladder,
                    "news_alignment": news_align,
                    "xau_cloud_bias": round(xau_cloud_bias, 3),
                },
                strength=_clip(abs(final_bps) / 30.0, 0.0, 1.0),
                confidence=conf,
            )
        )

    status = "OK"
    if not assets and not cloud_by_h:
        status = "DEGRADED"
    elif fresh > STALE_AFTER_SECONDS and not cloud_by_h:
        status = classify_freshness_status(
            fresh,
            tick_epoch=tick,
            market="GLOBAL_XAU",
            stale_after_sec=STALE_AFTER_SECONDS,
        )
    return signals, _health(
        "structure_global_pod",
        tick,
        status,
        freshness_sec=fresh,
        latency_ms=latency,
        error_msg="; ".join(errors),
    )


# ---------------------------------------------------------------------------
# Pod 5: price anchor (Joint V2 Meta)
# ---------------------------------------------------------------------------


def _read_joint_from_ledger(
    ta_ledger_path: Path | str, tick_epoch: int
) -> dict[str, dict[str, Any]]:
    """Fallback: latest Joint rows strictly at or before the tick."""

    connection = open_readonly_sqlite(
        ta_ledger_path, probe_sql="SELECT 1 FROM joint_shadow_predictions LIMIT 1"
    )
    try:
        rows = connection.execute(
            "SELECT * FROM joint_shadow_predictions WHERE origin_epoch <= ? "
            "ORDER BY origin_epoch DESC LIMIT 80",
            (int(tick_epoch),),
        ).fetchall()
    finally:
        connection.close()
    entries: dict[str, dict[str, Any]] = {}
    for item in rows:
        record = dict(item)
        horizon = str(record.get("horizon"))
        if horizon in POD_HORIZONS and horizon not in entries:
            entries[horizon] = record
    return entries


def _latest_close_price(bars: AssetBars | None) -> float:
    if bars is None or bars.n_bars == 0:
        return 0.0
    return _safe_float(np.asarray(bars.close, dtype=np.float64)[-1])


def run_price_anchor_pod(
    tick_epoch: int,
    *,
    ta_snapshot_path: Path | str = DEFAULT_TA_SHADOW_SNAPSHOT,
    ta_ledger_path: Path | str = DEFAULT_TA_SHADOW_LEDGER,
    bubble_signals: Sequence[PodSignal] = (),
    ohlcv_db_path: Path | str = DEFAULT_OHLCV_DB,
) -> tuple[list[PodSignal], PodHealth]:
    """Price-anchor pod: Joint V2 Meta point forecasts for Abshodeh Toman."""

    started = time.perf_counter()
    tick = int(tick_epoch)
    snapshot = load_json_snapshot(ta_snapshot_path)
    entries = {
        horizon: entry
        for horizon, entry in _snapshot_joint_entries(snapshot).items()
        if int(_safe_float(entry.get("origin_epoch"))) <= tick
    }
    source = "ta_shadow_snapshot" if entries else ""
    error_msg = ""
    if not entries:
        try:
            entries = _read_joint_from_ledger(ta_ledger_path, tick)
            source = "ta_shadow_ledger" if entries else ""
        except (FileNotFoundError, sqlite3.Error) as exc:
            error_msg = f"{type(exc).__name__}: {exc}"

    origin = _safe_float(
        entries.get("60m", {}).get("origin_abshodeh_toman")
    ) or _safe_float(entries.get("240m", {}).get("origin_abshodeh_toman"))
    parity = _safe_float(entries.get("60m", {}).get("origin_parity_toman")) or _safe_float(
        entries.get("240m", {}).get("origin_parity_toman")
    )
    if origin <= 0.0:
        try:
            bars = _truncate_bars(
                shift_bars_to_close_epoch(
                    load_asset_bars(ohlcv_db_path, "5m", "ABSHODEH_PAPER_TOMORROW"), 300
                ),
                tick,
                tick - 2 * 86_400,
            )
            origin = _latest_close_price(bars)
        except Exception as exc:
            error_msg = error_msg or f"{type(exc).__name__}: {exc}"

    if origin <= 0.0 and not entries:
        return _flat_pack(
            tick,
            "price_anchor_pod",
            POD_HORIZONS,
            status="OFFLINE",
            error_msg=error_msg or "no Joint V2 Meta rows and no Abshodeh close",
            latency_ms=_elapsed_ms(started),
        )

    ta_fx_60 = _safe_float(entries.get("60m", {}).get("ta_fx_bps"))
    bubble_30 = next(
        (
            _safe_float(signal.pred_bps)
            for signal in bubble_signals
            if str(signal.horizon) == "30m"
        ),
        0.0,
    )
    latency = _elapsed_ms(started)
    signals: list[PodSignal] = []
    for horizon in POD_HORIZONS:
        entry = entries.get(horizon)
        derived = False
        if entry is not None:
            pred_bps = _safe_float(entry.get("joint_pred_ret_bps"))
            pred_toman = _safe_float(entry.get("joint_pred_toman"))
            origin_epoch = int(_safe_float(entry.get("origin_epoch")))
            target_epoch = int(_safe_float(entry.get("target_epoch")))
            if pred_toman <= 0.0 and origin > 0.0:
                pred_toman = origin * math.exp(pred_bps / BPS)
            status = "OK"
        elif horizon == "30m" and origin > 0.0 and "60m" in entries:
            derived = True
            pred_bps = 0.5 * ta_fx_60 + 0.20 * bubble_30
            pred_toman = origin * math.exp(pred_bps / BPS)
            origin_epoch = int(
                _safe_float(entries.get("60m", {}).get("origin_epoch"))
            )
            target_epoch = tick + HORIZON_SECONDS["30m"]
            status = "OK"
        else:
            continue
        freshness = max(tick - origin_epoch, 0) if origin_epoch else 0
        base_60_target = int(_safe_float(entries.get("60m", {}).get("target_epoch")))
        derived_source_expired = bool(
            derived and base_60_target > 0 and base_60_target <= tick
        )
        expired = bool(
            (target_epoch > 0 and target_epoch <= tick) or derived_source_expired
        )
        if expired and status == "OK":
            # A forecast whose target already passed is stale by definition: it
            # must never outvote fresh specialists or drag the central anchor.
            status = "STALE"
        if status == "OK" and freshness > STALE_AFTER_SECONDS:
            status = classify_freshness_status(
                freshness,
                tick_epoch=tick,
                market="TEHRAN",
                stale_after_sec=STALE_AFTER_SECONDS,
                source_bar_epoch=origin_epoch,
                warmup_grace_sec=(4500 if horizon == "240m" else 1800),
            )
        base_entry = entry or entries.get("60m", {})
        sigma = max(abs(_safe_float(base_entry.get("ta_fx_bps"))) * 0.8 + 8.0, 8.0)
        signals.append(
            _signal(
                tick,
                "price_anchor_pod",
                horizon,
                status=status,
                pred_bps=pred_bps,
                pred_toman=pred_toman,
                p10_bps=pred_bps - 1.2816 * sigma,
                p90_bps=pred_bps + 1.2816 * sigma,
                regime=str(base_entry.get("herat_regime") or "UNKNOWN"),
                source_bar_epoch=origin_epoch,
                freshness_sec=freshness,
                latency_ms=latency,
                evidence={
                    "source": source,
                    "derived_30m": derived,
                    "origin_abshodeh_toman": round(origin, 2),
                    "origin_parity_toman": round(parity, 2),
                    "start_bubble_bps": round(_safe_float(base_entry.get("start_bubble_bps")), 3),
                    "joint_pred_toman": round(pred_toman, 2),
                    "joint_pred_ret_bps": round(pred_bps, 3),
                    "ta_fx_bps": round(_safe_float(base_entry.get("ta_fx_bps")), 3),
                    "gated_bubble_delta_bps": round(
                        _safe_float(base_entry.get("gated_bubble_delta_bps")), 3
                    ),
                    "bubble_pred_change_bps": round(
                        _safe_float(base_entry.get("bubble_pred_change_bps")), 3
                    ),
                    "herat_rule_bps": round(_safe_float(base_entry.get("herat_rule_bps")), 3),
                    "herat_ens_bps": round(_safe_float(base_entry.get("herat_ens_bps")), 3),
                    "confluence_state": str(base_entry.get("confluence_state") or ""),
                    "risk_gate_status": str(base_entry.get("risk_gate_status") or ""),
                    "combination_tag": str(base_entry.get("combination_tag") or ""),
                    "ta_tf": str(base_entry.get("ta_tf") or ""),
                    "ta_h": int(_safe_float(base_entry.get("ta_h"))),
                    "ta_bar_close_epoch": int(
                        _safe_float(base_entry.get("ta_bar_close_epoch"))
                    ),
                    "target_epoch": target_epoch,
                    "expired": expired,
                    "crosses_overnight": bool(base_entry.get("crosses_overnight")),
                },
                strength=_clip(abs(pred_bps) / 25.0, 0.0, 1.0),
            )
        )

    if not signals:
        return _flat_pack(
            tick,
            "price_anchor_pod",
            POD_HORIZONS,
            status="DEGRADED",
            error_msg=error_msg or "Joint V2 Meta has no 60m/240m anchor",
            latency_ms=latency,
        )
    status = "OK"
    if any(signal.status == "DEGRADED" for signal in signals):
        status = "DEGRADED"
    elif any(signal.status == "STALE" for signal in signals):
        status = "STALE"
    elif any(signal.status == "MARKET_CLOSED" for signal in signals):
        status = "MARKET_CLOSED"
    return signals, _health(
        "price_anchor_pod",
        tick,
        status,
        freshness_sec=max(signal.freshness_sec for signal in signals),
        latency_ms=latency,
        error_msg=error_msg,
    )


# ---------------------------------------------------------------------------
# Pod 6: reserved global-news / ounce-cloud pod (Phase 4 placeholder)
# ---------------------------------------------------------------------------

RESERVED_PHASE4_NOTE_FA = (
    "رزرو برای فاز ۴: اسکرپر لحظه‌ای اخبار جهانی (بورس‌های بزرگ، فدرال رزرو "
    "و بانک‌های مرکزی) + تحلیل کلاد اونس"
)


def build_reserved_xau_cloud_news_pod(
    tick_epoch: int,
) -> tuple[list[PodSignal], PodHealth]:
    """Reserved Phase-4 pod: zero influence by construction."""

    tick = int(tick_epoch)
    evidence = {"phase": 4, "note_fa": RESERVED_PHASE4_NOTE_FA}
    signals = [
        _signal(
            tick,
            "xau_cloud_news_pod",
            horizon,
            status="RESERVED",
            pred_bps=0.0,
            pred_toman=0.0,
            p10_bps=0.0,
            p90_bps=0.0,
            regime="RESERVED",
            source_bar_epoch=0,
            freshness_sec=0,
            latency_ms=0.0,
            evidence=evidence,
            strength=0.0,
            confidence=0.0,
        )
        for horizon in POD_HORIZONS
    ]
    return signals, _health(
        "xau_cloud_news_pod", tick, "RESERVED", optional=True
    )


def _run_news_domain_pod(
    pod_name: str,
    domain_key: str,
    tick_epoch: int,
    *,
    news_db_path: Path | str = _DEFAULT_NEWS_DB,
    origin_abshodeh_toman: float = 0.0,
    regime: str = "CALM_RANGE",
    snapshot: Mapping[str, Any] | None = None,
) -> tuple[list[PodSignal], PodHealth]:
    """Shared Phase-4 news specialist pod builder (zero price weight on Central)."""

    started = time.perf_counter()
    tick = int(tick_epoch)
    snap = (
        dict(snapshot)
        if snapshot is not None
        else build_news_pod_snapshot(news_db_path, as_of_epoch=tick)
    )
    pack = dict(snap.get(domain_key) or {})
    avail = bool(snap.get("available"))
    stale = bool(pack.get("stale", True))
    degraded = bool(snap.get("degraded"))
    status = (
        "OK"
        if (avail and not stale)
        else ("STALE" if avail else ("DEGRADED" if degraded else "OFFLINE"))
    )
    shock_mult = _clip(_safe_float(pack.get("shock_band_multiplier"), 1.0), 1.0, 1.35)
    bias = _clip(_safe_float(pack.get("directional_bias"), 0.0), -1.0, 1.0)
    conf = _clip(_safe_float(pack.get("confidence"), 0.45), 0.0, 1.0)
    horizon_map = dict(pack.get("horizon_bps") or {})
    freshness = pack.get("freshness_sec")
    freshness_sec = int(freshness) if freshness is not None else 0
    src_epoch = int(snap.get("last_run_epoch") or 0)
    origin = _safe_float(origin_abshodeh_toman, 0.0)
    base_half_band = {"30m": 22.0, "60m": 32.0, "240m": 48.0}
    evidence = {
        "phase": 4,
        "role": "news_advisory_shadow",
        "shock_band_multiplier": shock_mult,
        "directional_bias": bias,
        "active_headline_count": int(pack.get("active_headline_count") or 0),
        "max_volatility_risk": _safe_float(pack.get("max_volatility_risk"), 0.0),
        "bazaar_closure_alert": bool(pack.get("bazaar_closure_alert")),
        "top_headlines_fa": list(pack.get("top_headlines_fa") or [])[:3],
        "summary_fa": str(pack.get("summary_fa") or ""),
        "high_impact_count": int(pack.get("high_impact_count") or 0),
        "high_top_title_fa": str(pack.get("high_top_title_fa") or ""),
        "high_xau_bias": _safe_float(pack.get("high_xau_bias"), 0.0),
        "high_fx_bias": _safe_float(pack.get("high_fx_bias"), 0.0),
        "high_abshodeh_bias": _safe_float(pack.get("high_abshodeh_bias"), 0.0),
        # Phase 0A.1 5-stage audit surface (purely additive; legacy keys untouched).
        "effective_score": _safe_float(pack.get("effective_score"), 0.0),
        "xau_effective_score": _safe_float(pack.get("xau_effective_score"), 0.0),
        "herat_effective_score": _safe_float(pack.get("herat_effective_score"), 0.0),
        "dominant_ladder": str(pack.get("dominant_ladder") or "NONE"),
        "tape_confirmed_count": int(pack.get("tape_confirmed_count") or 0),
        "priced_in_filtered_count": int(pack.get("priced_in_filtered_count") or 0),
        "neutral_moved_count": int(pack.get("neutral_moved_count") or 0),
        "event_status_counts": dict(pack.get("event_status_counts") or {}),
        "top_catalysts": list(pack.get("top_catalysts") or [])[:4],
    }
    latency = _elapsed_ms(started)
    signals = []
    for horizon in POD_HORIZONS:
        pred_bps = (
            _clip(_safe_float(horizon_map.get(horizon), 0.0), -35.0, 35.0)
            if status == "OK"
            else 0.0
        )
        pred_toman = (
            round(origin * math.exp(pred_bps / BPS), 2) if origin > 0.0 else 0.0
        )
        half_w = base_half_band.get(horizon, 32.0) * shock_mult
        signals.append(
            _signal(
                tick,
                pod_name,
                horizon,
                status=status,
                pred_bps=pred_bps,
                pred_toman=pred_toman,
                p10_bps=pred_bps - half_w,
                p90_bps=pred_bps + half_w,
                regime=str(regime),
                source_bar_epoch=src_epoch,
                freshness_sec=freshness_sec,
                latency_ms=latency,
                evidence=evidence,
                strength=_clip(abs(bias), 0.0, 1.0),
                confidence=conf if status == "OK" else 0.0,
            )
        )
    return signals, _health(
        pod_name,
        tick,
        status,
        freshness_sec=freshness_sec,
        latency_ms=latency,
        optional=True,
    )


def run_global_macro_news_pod(
    tick_epoch: int,
    *,
    news_db_path: Path | str = _DEFAULT_NEWS_DB,
    origin_abshodeh_toman: float = 0.0,
    regime: str = "CALM_RANGE",
    snapshot: Mapping[str, Any] | None = None,
) -> tuple[list[PodSignal], PodHealth]:
    """Run the Global Macro & XAU News Pod (advisory, zero price weight)."""

    return _run_news_domain_pod(
        "global_macro_news_pod",
        "global_macro_news_pod",
        tick_epoch,
        news_db_path=news_db_path,
        origin_abshodeh_toman=origin_abshodeh_toman,
        regime=regime,
        snapshot=snapshot,
    )


def run_iran_news_pod(
    tick_epoch: int,
    *,
    news_db_path: Path | str = _DEFAULT_NEWS_DB,
    origin_abshodeh_toman: float = 0.0,
    regime: str = "CALM_RANGE",
    snapshot: Mapping[str, Any] | None = None,
) -> tuple[list[PodSignal], PodHealth]:
    """Run the Iran FX Policy & Bazaar News Pod (advisory, zero price weight)."""

    return _run_news_domain_pod(
        "iran_news_pod",
        "iran_news_pod",
        tick_epoch,
        news_db_path=news_db_path,
        origin_abshodeh_toman=origin_abshodeh_toman,
        regime=regime,
        snapshot=snapshot,
    )


def run_xau_cloud_news_pod(
    tick_epoch: int,
    *,
    news_db_path: Path | str = _DEFAULT_NEWS_DB,
    origin_abshodeh_toman: float = 0.0,
    regime: str = "CALM_RANGE",
    snapshot: Mapping[str, Any] | None = None,
) -> tuple[list[PodSignal], PodHealth]:
    """Run live `xau_cloud_news_pod` backed by `models/gemini-4-neon` strategist."""

    started = time.perf_counter()
    tick = int(tick_epoch)
    snap = (
        dict(snapshot)
        if snapshot is not None
        else build_xau_cloud_pod_snapshot(news_db_path, as_of_epoch=tick)
    )
    if not snap.get("available"):
        return build_reserved_xau_cloud_news_pod(tick)

    status = str(snap.get("status") or "STALE")
    shock_mult = _clip(_safe_float(snap.get("shock_band_multiplier"), 1.0), 1.0, 1.35)
    bias = _clip(_safe_float(snap.get("directional_bias"), 0.0), -1.0, 1.0)
    conf = _clip(_safe_float(snap.get("confidence"), 0.5), 0.0, 1.0)
    horizon_map = dict(snap.get("horizon_bps") or {})
    freshness = snap.get("freshness_sec")
    freshness_sec = int(freshness) if freshness is not None else 0
    src_epoch = int(snap.get("last_run_epoch") or 0)
    origin = _safe_float(origin_abshodeh_toman, 0.0)
    base_half_band = {"30m": 22.0, "60m": 32.0, "240m": 48.0}
    evidence = {
        "phase": 4,
        "role": "xau_neon_strategist",
        "model_id": "models/gemini-4-neon",
        "shock_band_multiplier": shock_mult,
        "directional_bias": bias,
        "anchor_mode": str(snap.get("anchor_mode") or "SPOT_AND_MACRO"),
        "spot_xau_usd": snap.get("spot_xau_usd"),
        "tokenized_gold_usd": snap.get("tokenized_gold_usd"),
        "weekend_gap_bps": snap.get("weekend_gap_bps"),
        "prob_up": snap.get("prob_up"),
        "prob_down": snap.get("prob_down"),
        "prob_range": snap.get("prob_range"),
        "priced_in_verdict": snap.get("priced_in_verdict"),
        "key_support_usd": snap.get("key_support_usd"),
        "key_resistance_usd": snap.get("key_resistance_usd"),
        "invalidation_usd": snap.get("invalidation_usd"),
        "headline_fa": snap.get("headline_fa"),
        "reasoning_fa": snap.get("reasoning_fa"),
        "summary_fa": snap.get("headline_fa") or snap.get("reasoning_fa") or "",
        # Second-Opinion Auditor verdict (never double-dampens `pred_bps`; the
        # strategist already applied its own conflict dampening upstream).
        "second_opinion": snap.get("second_opinion"),
    }
    latency = _elapsed_ms(started)
    signals = []
    for horizon in POD_HORIZONS:
        pred_bps = (
            _clip(_safe_float(horizon_map.get(horizon), 0.0), -45.0, 45.0)
            if status == "OK"
            else 0.0
        )
        pred_toman = (
            round(origin * math.exp(pred_bps / BPS), 2) if origin > 0.0 else 0.0
        )
        half_w = base_half_band.get(horizon, 32.0) * shock_mult
        signals.append(
            _signal(
                tick,
                "xau_cloud_news_pod",
                horizon,
                status=status,
                pred_bps=pred_bps,
                pred_toman=pred_toman,
                p10_bps=pred_bps - half_w,
                p90_bps=pred_bps + half_w,
                regime=str(regime),
                source_bar_epoch=src_epoch,
                freshness_sec=freshness_sec,
                latency_ms=latency,
                evidence=evidence,
                strength=_clip(abs(bias), 0.0, 1.0),
                confidence=conf if status == "OK" else 0.0,
            )
        )
    return signals, _health(
        "xau_cloud_news_pod",
        tick,
        status,
        freshness_sec=freshness_sec,
        latency_ms=latency,
        optional=True,
    )


# ---------------------------------------------------------------------------
# Orchestration entry point
# ---------------------------------------------------------------------------


def run_all_pods(
    tick_epoch: int,
    *,
    shadow_ledger_path: Path | str = DEFAULT_BUBBLE_SHADOW_LEDGER,
    offers_parquet_path: Path | str = DEFAULT_BUBBLE_OFFERS_PARQUET,
    ta_snapshot_path: Path | str = DEFAULT_TA_SHADOW_SNAPSHOT,
    ta_ledger_path: Path | str = DEFAULT_TA_SHADOW_LEDGER,
    ohlcv_db_path: Path | str = DEFAULT_OHLCV_DB,
    herat_bundle_path: Path | str | None = None,
    regime_bundle_path: Path | str | None = None,
    offer_micro_bundle_path: Path | str | None = None,
    regime_time_bundle_path: Path | str | None = None,
    leadlag_bundle_path: Path | str | None = None,
    news_db_path: Path | str | None = None,
) -> tuple[list[PodSignal], list[PodHealth]]:
    """Run the **8 V2 core pods** plus the reserved Phase-4 pod, never raising.

    Pod order is causal and dependency-aware: the contextual ``market_regime_pod``
    runs first so ``regime_time_pod`` can gate on the fresh regime, and
    ``price_anchor_pod`` runs last so it can read the bubble context.
    """

    tick = int(tick_epoch)
    signals: list[PodSignal] = []
    health: list[PodHealth] = []

    def _run(name: str, runner: Any) -> list[PodSignal]:
        try:
            pod_signals, pod_health = runner()
        except Exception as exc:  # noqa: BLE001 - a pod must never break the bus
            pod_signals, pod_health = _flat_pack(
                tick,
                name,
                POD_HORIZONS,
                status="OFFLINE",
                error_msg=f"{type(exc).__name__}: {exc}",
            )
        signals.extend(pod_signals)
        health.append(pod_health)
        return list(pod_signals)

    regime_signals = _run(
        "market_regime_pod",
        lambda: run_market_regime_pod(
            tick,
            ohlcv_db_path=ohlcv_db_path,
            shadow_ledger_path=shadow_ledger_path,
            bundle_path=regime_bundle_path,
        ),
    )
    bubble_signals = _run(
        "bubble_pod",
        lambda: run_bubble_pod(tick, shadow_ledger_path=shadow_ledger_path),
    )
    _run(
        "offer_microstructure_pod",
        lambda: run_offer_microstructure_pod(
            tick,
            offers_parquet_path=offers_parquet_path,
            bundle_path=offer_micro_bundle_path,
        ),
    )
    _run(
        "regime_time_pod",
        lambda: run_regime_time_pod(
            tick,
            regime_signals=regime_signals,
            bundle_path=regime_time_bundle_path,
        ),
    )
    _run(
        "cross_asset_leadlag_pod",
        lambda: run_cross_asset_leadlag_pod(
            tick,
            ohlcv_db_path=ohlcv_db_path,
            bundle_path=leadlag_bundle_path,
        ),
    )
    if news_db_path is None:
        _run(
            "herat_pod",
            lambda: run_herat_pod(
                tick,
                ohlcv_db_path=ohlcv_db_path,
                bundle_path=herat_bundle_path,
                ta_snapshot_path=ta_snapshot_path,
            ),
        )
        _run(
            "structure_global_pod",
            lambda: run_structure_global_pod(
                tick, ta_snapshot_path=ta_snapshot_path, ohlcv_db_path=ohlcv_db_path
            ),
        )
        _run(
            "price_anchor_pod",
            lambda: run_price_anchor_pod(
                tick,
                ta_snapshot_path=ta_snapshot_path,
                ta_ledger_path=ta_ledger_path,
                bubble_signals=bubble_signals,
                ohlcv_db_path=ohlcv_db_path,
            ),
        )
        _run("xau_cloud_news_pod", lambda: build_reserved_xau_cloud_news_pod(tick))
        return signals, health

    regime_label = next(
        (
            str(s.regime)
            for s in regime_signals
            if str(s.status) == "OK" and str(s.regime)
        ),
        "CALM_RANGE",
    )

    def _fail_open_snapshot(builder: Any) -> dict[str, Any]:
        """News snapshots must never raise: a bad DB degrades the news pods only."""

        try:
            snapshot = builder()
        except Exception as exc:  # noqa: BLE001 - news DB is never load-bearing
            return {
                "available": False,
                "degraded": True,
                "error": f"{type(exc).__name__}: {exc}",
            }
        return dict(snapshot or {})

    shared_snap = _fail_open_snapshot(
        lambda: build_news_pod_snapshot(news_db_path, as_of_epoch=tick)
    )
    xau_cloud_snap = _fail_open_snapshot(
        lambda: build_xau_cloud_pod_snapshot(news_db_path, as_of_epoch=tick)
    )
    global_news_signals = _run(
        "global_macro_news_pod",
        lambda: run_global_macro_news_pod(
            tick,
            news_db_path=news_db_path,
            origin_abshodeh_toman=0.0,
            regime=regime_label,
            snapshot=shared_snap,
        ),
    )
    iran_news_signals = _run(
        "iran_news_pod",
        lambda: run_iran_news_pod(
            tick,
            news_db_path=news_db_path,
            origin_abshodeh_toman=0.0,
            regime=regime_label,
            snapshot=shared_snap,
        ),
    )
    xau_cloud_signals = _run(
        "xau_cloud_news_pod",
        lambda: run_xau_cloud_news_pod(
            tick,
            news_db_path=news_db_path,
            origin_abshodeh_toman=0.0,
            regime=regime_label,
            snapshot=xau_cloud_snap,
        ),
    )
    _run(
        "herat_pod",
        lambda: run_herat_pod(
            tick,
            ohlcv_db_path=ohlcv_db_path,
            bundle_path=herat_bundle_path,
            ta_snapshot_path=ta_snapshot_path,
            iran_news_signals=iran_news_signals,
        ),
    )
    struct_signals = _run(
        "structure_global_pod",
        lambda: run_structure_global_pod(
            tick,
            ta_snapshot_path=ta_snapshot_path,
            ohlcv_db_path=ohlcv_db_path,
            xau_cloud_signals=xau_cloud_signals,
            global_news_signals=global_news_signals,
        ),
    )
    def _pure_ta_signal(signal: PodSignal) -> PodSignal:
        """Structure-pod signal rebuilt from its pure-TA (pre-news) metadata."""

        evidence = dict(signal.evidence or {})
        pure_bps = _safe_float(evidence.get("pure_ta_pred_bps"), signal.pred_bps)
        pure_toman = _safe_float(evidence.get("pure_ta_pred_toman"), signal.pred_toman)
        pure_conf = _safe_float(evidence.get("pure_ta_confidence"), signal.confidence)
        pure_p10 = _safe_float(evidence.get("pure_ta_p10_bps"), signal.p10_bps)
        pure_p90 = _safe_float(evidence.get("pure_ta_p90_bps"), signal.p90_bps)
        pure_direction = str(
            evidence.get("pure_ta_direction") or direction_from_bps(pure_bps)
        )
        return _dc_replace(
            signal,
            pod_name="structure_global_pure_ta",
            pred_bps=pure_bps,
            p50_bps=pure_bps,
            pred_toman=pure_toman,
            p10_bps=min(pure_p10, pure_bps),
            p90_bps=max(pure_p90, pure_bps),
            confidence=pure_conf,
            direction=pure_direction,
        )

    pure_ta_signals = [_pure_ta_signal(signals_item) for signals_item in struct_signals]
    if pure_ta_signals:
        signals.extend(pure_ta_signals)
        health.append(
            _health(
                "structure_global_pure_ta",
                tick,
                str(struct_signals[0].status),
                freshness_sec=int(struct_signals[0].freshness_sec),
                latency_ms=0.0,
                optional=True,
            )
        )
    anchor_signals = _run(
        "price_anchor_pod",
        lambda: run_price_anchor_pod(
            tick,
            ta_snapshot_path=ta_snapshot_path,
            ta_ledger_path=ta_ledger_path,
            bubble_signals=bubble_signals,
            ohlcv_db_path=ohlcv_db_path,
        ),
    )
    origin_toman = next(
        (
            _safe_float((s.evidence or {}).get("origin_abshodeh_toman") or (s.evidence or {}).get("abshodeh_close_toman"), 0.0)
            for s in anchor_signals + struct_signals
            if _safe_float((s.evidence or {}).get("origin_abshodeh_toman") or (s.evidence or {}).get("abshodeh_close_toman"), 0.0) > 0.0
        ),
        0.0,
    )
    if origin_toman > 0.0:
        for idx, s in enumerate(signals):
            if (
                str(s.pod_name)
                in ("global_macro_news_pod", "iran_news_pod", "xau_cloud_news_pod")
                and _safe_float(s.pred_toman, 0.0) <= 0.0
            ):
                signals[idx] = _dc_replace(
                    s,
                    pred_toman=round(origin_toman * math.exp(_safe_float(s.pred_bps) / BPS), 2),
                )
    return signals, health


# ---------------------------------------------------------------------------
# V2 bundle training (live CLI path)
# ---------------------------------------------------------------------------


def train_all_v2_live_bundles(
    output_dir: Path | str | None = None,
    *,
    ohlcv_db_path: Path | str = DEFAULT_OHLCV_DB,
    snapshot_path: Path | str | None = None,
    offers_parquet_path: Path | str | None = None,
    quotes_parquet_path: Path | str | None = None,
    shadow_ledger_path: Path | str = DEFAULT_BUBBLE_SHADOW_LEDGER,
    n_jobs: int = 4,
    cutoff_epoch: int | None = None,
    horizons: Sequence[str] = POD_HORIZONS,
) -> dict[str, Any]:
    """Train every V2 bundle in one chronological, leak-free pass.

    ``cutoff_epoch is None`` is the live ``--train-bundles`` path: an 80/20
    chronological split with a one-day embargo over ``gpu_v3_snapshot.npz``
    (+ OHLCV context) is used.  Passing an explicit ``cutoff_epoch`` reproduces
    the frozen pre-cutoff training used by the 10-day replay.
    """

    started = time.perf_counter()
    out_dir = Path(output_dir) if output_dir is not None else DEFAULT_REGIME_BUNDLE.parent
    out_dir.mkdir(parents=True, exist_ok=True)
    snapshot = (
        Path(snapshot_path)
        if snapshot_path is not None
        else Path(
            "/srv/trading-bot/market-data/research-models/bubble-pattern-lab/"
            "offer-rent-time-v3-gpu-10d/snapshot/gpu_v3_snapshot.npz"
        )
    )
    _ = (offers_parquet_path, quotes_parquet_path, shadow_ledger_path)
    dataset = build_pod_dataset_from_snapshot(
        snapshot,
        ohlcv_db_path=ohlcv_db_path,
        cutoff_epoch=cutoff_epoch,
        horizons=horizons,
    )
    summary: dict[str, Any] = {
        "snapshot_path": str(snapshot),
        "n_rows": dataset.n_rows,
        "n_fit_rows": int(dataset.fit_rows.size),
        "n_val_rows": int(dataset.val_rows.size),
        "cutoff_epoch": int(cutoff_epoch) if cutoff_epoch is not None else 0,
        "bundles": {},
        "errors": {},
    }

    regime_path = out_dir / DEFAULT_REGIME_BUNDLE.name
    try:
        herat_close: np.ndarray | None = None
        xau_close: np.ndarray | None = None
        for asset in ("HERAT_PAPER_TOMORROW", "XAUUSD"):
            bars = dataset.bars_by_asset.get(asset)
            if bars is None or bars.n_bars == 0:
                continue
            values, _age = _asof_values(
                np.asarray(bars.bar_epoch, dtype=np.int64),
                np.asarray(bars.close, dtype=np.float64),
                np.asarray(dataset.epochs, dtype=np.int64),
            )
            if asset == "HERAT_PAPER_TOMORROW":
                herat_close = values
            else:
                xau_close = values
        bundle = train_market_regime_bundle(
            dataset.absh_close,
            dataset.bubble_bps,
            dataset.fit_rows,
            herat_close=herat_close,
            xau_close=xau_close,
            bundle_path=regime_path,
            extra_meta={"n_rows": dataset.n_rows},
        )
        summary["bundles"]["market_regime"] = {
            "bundle_path": str(regime_path),
            "thresholds": bundle["thresholds"],
        }
    except Exception as exc:  # noqa: BLE001 - fail-open per bundle
        summary["errors"]["market_regime"] = f"{type(exc).__name__}: {exc}"

    offer_path = out_dir / DEFAULT_OFFER_MICRO_BUNDLE.name
    try:
        bundle = train_offer_microstructure_bundle(
            dataset.offer_X,
            dataset.targets,
            dataset.overnight,
            dataset.matured,
            dataset.fit_rows,
            dataset.val_rows,
            horizons=horizons,
            n_jobs=int(n_jobs),
            bundle_path=offer_path,
            feature_names=dataset.offer_names,
        )
        summary["bundles"]["offer_microstructure"] = {
            "bundle_path": str(offer_path),
            "horizons": bundle["horizons"],
            "n_features": bundle["n_features"],
            "validation": bundle["validation"],
        }
    except Exception as exc:  # noqa: BLE001
        summary["errors"]["offer_microstructure"] = f"{type(exc).__name__}: {exc}"

    regime_time_path = out_dir / DEFAULT_REGIME_TIME_BUNDLE.name
    try:
        bundle = train_regime_time_bundle(
            dataset.calendar,
            dataset.targets,
            dataset.fit_rows,
            dataset.val_rows,
            overnight=dataset.overnight,
            matured=dataset.matured,
            horizons=horizons,
            n_jobs=int(n_jobs),
            bundle_path=regime_time_path,
        )
        summary["bundles"]["regime_time"] = {
            "bundle_path": str(regime_time_path),
            "horizons": bundle["horizons"],
            "validation": bundle["validation"],
        }
    except Exception as exc:  # noqa: BLE001
        summary["errors"]["regime_time"] = f"{type(exc).__name__}: {exc}"

    leadlag_path = out_dir / DEFAULT_LEADLAG_BUNDLE.name
    try:
        bundle = train_cross_asset_leadlag_bundle(
            dataset.leadlag_X,
            dataset.targets,
            dataset.overnight,
            dataset.matured,
            dataset.fit_rows,
            dataset.val_rows,
            horizons=horizons,
            n_jobs=int(n_jobs),
            bundle_path=leadlag_path,
            feature_names=dataset.leadlag_names,
        )
        summary["bundles"]["cross_asset_leadlag"] = {
            "bundle_path": str(leadlag_path),
            "horizons": bundle["horizons"],
            "n_features": bundle["n_features"],
            "validation": bundle["validation"],
        }
    except Exception as exc:  # noqa: BLE001
        summary["errors"]["cross_asset_leadlag"] = f"{type(exc).__name__}: {exc}"

    meta_path = out_dir / DEFAULT_CENTRAL_META_BUNDLE.name
    try:
        from core.market_intelligence.pod_orchestrator.replay_10d import (
            _train_v2_base_pods,
            _val_meta_bundle,
        )

        trained = _train_v2_base_pods(
            dataset,
            n_jobs=int(n_jobs),
            ohlcv_db_path=ohlcv_db_path,
            cutoff_epoch=cutoff_epoch,
            out_dir=out_dir,
            horizons=horizons,
        )
        meta_bundle = _val_meta_bundle(
            dataset,
            trained["predictions"],
            horizons=horizons,
            bundle_path=meta_path,
        )
        summary["bundles"]["central_meta_v2"] = {
            "bundle_path": str(meta_path),
            "horizons": meta_bundle.get("horizons"),
            "validation": meta_bundle.get("validation"),
        }
    except Exception as exc:  # noqa: BLE001
        summary["errors"]["central_meta_v2"] = f"{type(exc).__name__}: {exc}"

    summary["elapsed_sec"] = round(time.perf_counter() - started, 2)
    write_json_atomic(out_dir / "v2_bundles_training_summary.json", summary)
    return summary

