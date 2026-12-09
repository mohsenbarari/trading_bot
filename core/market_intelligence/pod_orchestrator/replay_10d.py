"""Strict zero-lookahead 10-day frozen OOS replay of Layer 1.

Inputs are research artifacts (read-only) produced by the frozen 10-day runs:

* ``predictions_v3_gpu_10d.parquet`` - RentTime V3 price/bubble predictions
* ``predictions_herat_ta_v2_10d.parquet`` - Herat V2 + TA V2 predictions
* ``gpu_v3_snapshot.npz`` - frozen parity / bubble / Abshodeh bar context
* ``herat-abshodeh-ohlcv.sqlite3`` - strictly close-shifted closed bars

For every frozen bar only data at or before that bar-close epoch is used, the
exact production ``synthesize_central_layer1`` is executed, and its scenarios
are scored against the realised Abshodeh price.
"""

from __future__ import annotations

from datetime import datetime
import json
import math
from pathlib import Path
import time
from typing import Any, Mapping, Sequence

import numpy as np

from core.market_intelligence.bubble_lab_calendar import TEHRAN_TZ
from core.market_intelligence.herat_pattern_ta_v2 import (
    HERAT_TIMEFRAME_SECONDS,
    shift_bars_to_close_epoch,
)
from core.market_intelligence.pod_orchestrator.bus import (
    _aggregate_scoreboard,
    _winning_scenario,
    write_json_atomic,
)
from core.market_intelligence.pod_orchestrator.central_layer1 import (
    synthesize_central_layer1,
)
from core.market_intelligence.pod_orchestrator.contracts import (
    DEFAULT_OHLCV_DB,
    DEFAULT_POD_OUTPUT_DIR,
    POD_HORIZONS,
    SCENARIO_IDS,
    HorizonScenarioPack,
    PodHealth,
    PodSignal,
    direction_from_bps,
    utc_now_iso,
)
from core.market_intelligence.ta_lab_data import AssetBars, load_asset_bars

BPS = 10_000.0
REPLAY_CUTOFF_EPOCH = 1795874400
REPLAY_HORIZONS: tuple[str, ...] = ("60m", "240m")
HORIZONS_MINUTES: dict[str, int] = {"30m": 30, "60m": 60, "240m": 240}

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

BUBBLE_PRICE_MODELS: tuple[str, ...] = (
    "joint_v2_meta",
    "bubble_v1_live",
    "offer_seq_hybrid",
    "ta_only",
)
HERAT_PRICE_MODELS: tuple[str, ...] = (
    "herat_patterns_plus_ta_v2_lgbm",
    "herat_chronos2_gpu",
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


def _load_frozen_context(
    snapshot_path: Path | str,
) -> dict[str, np.ndarray]:
    payload = np.load(Path(snapshot_path), allow_pickle=True)
    epochs = np.asarray(payload["bar_end_epoch"], dtype=np.int64)
    order = np.argsort(epochs, kind="stable")
    return {
        "epoch": epochs[order],
        "abshodeh_toman": np.asarray(
            payload["abshodeh_toman"], dtype=np.float64
        )[order],
        "parity_toman": np.asarray(payload["parity_toman"], dtype=np.float64)[order],
        "bubble_bps": np.asarray(payload["bubble_bps"], dtype=np.float64)[order],
    }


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
        value = _safe_float(row.value)
        actual = _safe_float(row.actual)
        if str(row.model) == "actual":
            if actual > 0.0:
                actuals[key] = actual
            continue
        grid.setdefault(key, {})[str(row.model)] = value
        if actual > 0.0 and key not in actuals:
            actuals[key] = actual
    return grid, actuals


def _load_herat_grid(
    parquet_path: Path | str,
    models: Sequence[str],
    horizons: Sequence[str],
) -> dict[tuple[int, str], dict[str, float]]:
    import pandas as pd

    frame = pd.read_parquet(Path(parquet_path))
    frame = frame[
        frame["horizon"].isin(list(horizons))
        & frame["model"].isin(list(models))
    ]
    grid: dict[tuple[int, str], dict[str, float]] = {}
    for row in frame.itertuples(index=False):
        key = (int(row.epoch), str(row.horizon))
        grid.setdefault(key, {})[str(row.model)] = _safe_float(row.pred_bps)
    return grid


def _load_close_map(
    bars: AssetBars | None,
) -> tuple[np.ndarray, np.ndarray]:
    if bars is None or bars.n_bars == 0:
        return np.zeros(0, dtype=np.int64), np.zeros(0, dtype=np.float64)
    epochs = np.asarray(bars.bar_epoch, dtype=np.int64)
    close = np.asarray(bars.close, dtype=np.float64)
    valid = np.isfinite(close) & (close > 0.0)
    return epochs[valid], close[valid]


def _load_replay_bars(
    ohlcv_db_path: Path | str,
) -> dict[str, tuple[np.ndarray, np.ndarray]]:
    """Closed (close-shifted) bars used as strictly causal context."""

    out: dict[str, tuple[np.ndarray, np.ndarray]] = {}
    for asset in (
        "ABSHODEH_PAPER_TOMORROW",
        "HERAT_PAPER_TOMORROW",
        "XAUUSD",
        "USDT_IRT",
    ):
        bars = shift_bars_to_close_epoch(load_asset_bars(ohlcv_db_path, "5m", asset), 300)
        out[asset] = _load_close_map(bars)
    for timeframe in ("15m", "1h"):
        bars = shift_bars_to_close_epoch(
            load_asset_bars(ohlcv_db_path, timeframe, "XAUUSD"),
            HERAT_TIMEFRAME_SECONDS[timeframe],
        )
        out[f"XAUUSD|{timeframe}"] = _load_close_map(bars)
    return out


def _asof(series: tuple[np.ndarray, np.ndarray], epoch: int) -> float:
    epochs, closes = series
    if epochs.size == 0:
        return 0.0
    position = int(np.searchsorted(epochs, int(epoch), side="right")) - 1
    if position < 0:
        return 0.0
    return float(closes[position])


def _xauusd_regime(
    series: tuple[np.ndarray, np.ndarray], epoch: int
) -> str:
    """Causal 3-state XAUUSD regime proxy from closed 1h bars."""

    epochs, closes = series
    if epochs.size < 26:
        return "RANGE_COMPRESSED"
    position = int(np.searchsorted(epochs, int(epoch), side="right"))
    if position < 26:
        return "RANGE_COMPRESSED"
    window = np.asarray(closes[max(0, position - 200) : position], dtype=np.float64)
    if window.size < 26:
        return "RANGE_COMPRESSED"
    returns = np.diff(np.log(np.maximum(window, 1e-9)))
    drift = float(np.sum(returns[-24:])) if returns.size >= 24 else 0.0
    vol = float(np.std(returns[-48:])) if returns.size >= 8 else 0.0
    reference = float(np.median(np.abs(returns))) if returns.size else 0.0
    if reference > 0.0 and vol > 2.2 * reference:
        return "HIGH_VOL_BEAR" if drift < 0.0 else "BULL_CALM"
    if drift > 0.0015:
        return "BULL_CALM"
    if drift < -0.0015:
        return "HIGH_VOL_BEAR"
    return "RANGE_COMPRESSED"


def _window_range(
    series: tuple[np.ndarray, np.ndarray], epoch: int, bars: int = 288
) -> tuple[float, float]:
    epochs, closes = series
    if epochs.size == 0:
        return 0.0, 0.0
    position = int(np.searchsorted(epochs, int(epoch), side="right"))
    if position <= 0:
        return 0.0, 0.0
    window = np.asarray(closes[max(0, position - int(bars)) : position], dtype=np.float64)
    if window.size == 0:
        return 0.0, 0.0
    return float(np.min(window)), float(np.max(window))


def _build_replay_signals(
    *,
    epoch: int,
    horizon: str,
    price_predictions: Mapping[str, float],
    herat_bps: float,
    abshodeh_origin: float,
    parity: float,
    start_bubble_bps: float,
    bar_series: Mapping[str, tuple[np.ndarray, np.ndarray]],
    regime: str,
) -> tuple[list[PodSignal], list[PodHealth], dict[str, Any]]:
    """Synthetic-but-causal pod signals for one frozen historical bar."""

    origin = abshodeh_origin or _asof(bar_series["ABSHODEH_PAPER_TOMORROW"], epoch)
    herat_close = _asof(bar_series["HERAT_PAPER_TOMORROW"], epoch)
    xau_close = _asof(bar_series["XAUUSD"], epoch)
    joint_price = _safe_float(price_predictions.get("joint_v2_meta"))
    bubble_price = _safe_float(price_predictions.get("bubble_v1_live"))
    offer_price = _safe_float(price_predictions.get("offer_seq_hybrid"))
    ta_price = _safe_float(price_predictions.get("ta_only"))
    crosses = _crosses_overnight_epoch(epoch, horizon)

    def _mk(
        pod: str,
        bps: float,
        bps_sigma: float,
        evidence: Mapping[str, Any],
        pred_toman: float,
    ) -> PodSignal:
        return PodSignal(
            tick_epoch=int(epoch),
            pod_name=pod,
            horizon=horizon,
            status="OK",
            direction=direction_from_bps(bps),
            strength=_clip(abs(bps) / 30.0, 0.0, 1.0),
            confidence=_clip(0.35 + abs(bps) / 80.0, 0.0, 1.0),
            pred_bps=float(bps),
            pred_toman=float(pred_toman),
            p10_bps=float(bps - 1.2816 * bps_sigma),
            p50_bps=float(bps),
            p90_bps=float(bps + 1.2816 * bps_sigma),
            regime=str(evidence.get("regime") or regime),
            source_bar_epoch=int(epoch),
            freshness_sec=0,
            latency_ms=0.0,
            evidence=dict(evidence),
        )

    signals: list[PodSignal] = []
    health: list[PodHealth] = []
    if bubble_price > 0.0 and origin > 0.0:
        bubble_bps = _bps_change(bubble_price, origin)
        signals.append(
            _mk(
                "bubble_pod",
                bubble_bps,
                8.0,
                {
                    "abshodeh_price_toman": round(bubble_price, 2),
                    "parity_price_toman": round(parity, 2),
                    "start_bubble_bps": round(start_bubble_bps, 3),
                    "arm_preds_bps": {"bubble_v1_live": round(bubble_bps, 3)},
                    "agreement_ratio": 1.0,
                    "predicted_state": direction_from_bps(bubble_bps),
                    "prob_more_positive": 0.0,
                    "prob_more_negative": 0.0,
                    "prob_toward_parity": 0.0,
                    "crosses_overnight": crosses,
                    "source": "replay_parquet",
                },
                bubble_price - origin,
            )
        )
        health.append(PodHealth(pod_name="bubble_pod", status="OK"))
    if offer_price > 0.0 and origin > 0.0:
        offer_bps = _bps_change(offer_price, origin)
        signals.append(
            _mk(
                "orderflow_rent_pod",
                offer_bps,
                9.0,
                {
                    "offer_seq_bps": round(offer_bps, 3),
                    "live_tilt_bps": 0.0,
                    "abshodeh_price_toman": round(offer_price, 2),
                    "parity_price_toman": round(parity, 2),
                    "crosses_overnight": crosses,
                    "source": "replay_parquet",
                },
                offer_price - origin,
            )
        )
        health.append(PodHealth(pod_name="orderflow_rent_pod", status="OK"))
    if herat_close > 0.0:
        signals.append(
            _mk(
                "herat_pod",
                herat_bps,
                max(abs(herat_bps) * 0.6, 6.0),
                {
                    "herat_price_toman": round(herat_close, 2),
                    "ta_v1_rule_bps": round(0.6 * herat_bps, 3),
                    "active_patterns": [],
                    "source": "replay_parquet",
                },
                herat_close * math.expm1(herat_bps / BPS),
            )
        )
        health.append(PodHealth(pod_name="herat_pod", status="OK"))
    if ta_price > 0.0 and origin > 0.0:
        ta_bps = _bps_change(ta_price, origin)
        signals.append(
            _mk(
                "structure_global_pod",
                ta_bps,
                10.0,
                {
                    "xauusd_close": round(xau_close, 3),
                    "xauusd_regime": regime,
                    "abshodeh_close_toman": round(origin, 2),
                    "crosses_overnight": crosses,
                    "source": "replay_parquet",
                },
                ta_price - origin,
            )
        )
        health.append(PodHealth(pod_name="structure_global_pod", status="OK"))
    if joint_price > 0.0 and origin > 0.0:
        joint_bps = _bps_change(joint_price, origin)
        signals.append(
            _mk(
                "price_anchor_pod",
                joint_bps,
                8.0,
                {
                    "joint_pred_toman": round(joint_price, 2),
                    "joint_pred_ret_bps": round(joint_bps, 3),
                    "origin_abshodeh_toman": round(origin, 2),
                    "origin_parity_toman": round(parity, 2),
                    "start_bubble_bps": round(start_bubble_bps, 3),
                    "crosses_overnight": crosses,
                    "source": "replay_parquet",
                },
                joint_price,
            )
        )
        health.append(PodHealth(pod_name="price_anchor_pod", status="OK"))

    support, resistance = _window_range(
        bar_series["ABSHODEH_PAPER_TOMORROW"], epoch
    )
    market_ctx = {
        "origin_abshodeh_toman": origin,
        "origin_parity_toman": parity,
        "origin_herat_toman": herat_close,
        "origin_xauusd": xau_close,
        "start_bubble_bps": start_bubble_bps,
        "anchor_price_toman": joint_price or origin,
        "support_price_toman": support,
        "resistance_price_toman": resistance,
        "session_fa": "",
    }
    return signals, health, market_ctx


def _crosses_overnight_epoch(epoch: int, horizon: str) -> bool:
    target = int(epoch) + int(HORIZONS_MINUTES.get(horizon, 60)) * 60
    start = datetime.fromtimestamp(int(epoch), tz=TEHRAN_TZ).date()
    end = datetime.fromtimestamp(target, tz=TEHRAN_TZ).date()
    return bool(start != end)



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


def run_pod_replay_10d(
    *,
    output_dir: Path | str = DEFAULT_POD_OUTPUT_DIR,
    cutoff_epoch: int = REPLAY_CUTOFF_EPOCH,
    horizons: Sequence[str] = REPLAY_HORIZONS,
    ohlcv_db_path: Path | str = DEFAULT_OHLCV_DB,
    bubble_parquet_path: Path | str = DEFAULT_BUBBLE_PARQUET,
    herat_parquet_path: Path | str = DEFAULT_HERAT_PARQUET,
    bubble_snapshot_path: Path | str = DEFAULT_BUBBLE_SNAPSHOT,
) -> dict[str, Any]:
    """Frozen 10-day OOS replay of the Layer-1 synthesizer."""

    started = time.perf_counter()
    out_dir = Path(output_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    report: dict[str, Any] = {
        "generated_at_utc": utc_now_iso(),
        "cutoff_epoch": int(cutoff_epoch),
        "horizons": list(horizons),
        "uniform_brier_baseline": round(2.0 / 3.0, 4),
    }
    json_path = out_dir / "pod_replay_10d_report.json"
    md_path = out_dir / "pod_replay_10d_report.md"

    try:
        frozen = _load_frozen_context(bubble_snapshot_path)
        price_grid, actuals = _load_price_grid(
            bubble_parquet_path, BUBBLE_PRICE_MODELS, horizons
        )
        herat_grid = _load_herat_grid(
            herat_parquet_path, HERAT_PRICE_MODELS, horizons
        )
        bar_series = _load_replay_bars(ohlcv_db_path)
    except Exception as exc:
        report["status"] = "FAILED"
        report["error"] = f"{type(exc).__name__}: {exc}"
        write_json_atomic(json_path, report)
        md_path.write_text(
            "# 10-day pod replay\n\nReplay failed: " + report["error"] + "\n",
            encoding="utf-8",
        )
        return report

    frozen_index = {int(epoch): position for position, epoch in enumerate(frozen["epoch"])}
    rows: list[dict[str, Any]] = []
    missing_context = 0
    skipped_pre_cutoff = 0
    for (epoch, horizon), predictions in sorted(price_grid.items()):
        if epoch <= int(cutoff_epoch):
            skipped_pre_cutoff += 1
            continue
        actual = _safe_float(actuals.get((epoch, horizon)))
        if actual <= 0.0:
            continue
        position = frozen_index.get(epoch)
        origin = 0.0
        parity = 0.0
        start_bubble = 0.0
        if position is not None:
            origin = _safe_float(frozen["abshodeh_toman"][position])
            parity = _safe_float(frozen["parity_toman"][position])
            start_bubble = _safe_float(frozen["bubble_bps"][position])
        if origin <= 0.0:
            origin = _asof(bar_series["ABSHODEH_PAPER_TOMORROW"], epoch)
            missing_context += 1
        if parity <= 0.0:
            parity = origin
        herat_row = herat_grid.get((epoch, horizon)) or {}
        lgbm_bps = _safe_float(herat_row.get("herat_patterns_plus_ta_v2_lgbm"))
        chronos_bps = _safe_float(herat_row.get("herat_chronos2_gpu"))
        if lgbm_bps or chronos_bps:
            herat_bps = 0.7 * lgbm_bps + 0.3 * chronos_bps if chronos_bps else lgbm_bps
        else:
            herat_bps = 0.0
        regime = _xauusd_regime(bar_series["XAUUSD|1h"], epoch)
        signals, health, market_ctx = _build_replay_signals(
            epoch=epoch,
            horizon=horizon,
            price_predictions=predictions,
            herat_bps=herat_bps,
            abshodeh_origin=origin,
            parity=parity,
            start_bubble_bps=start_bubble,
            bar_series=bar_series,
            regime=regime,
        )
        if not signals:
            continue
        result = synthesize_central_layer1(
            epoch, signals, health, market_ctx=market_ctx
        )
        pack = next(
            (item for item in result["packs"] if item.horizon == horizon), None
        )
        if pack is None:
            continue
        rows.append(_score_pack(pack, actual, origin))

    groups: dict[str, tuple[str, ...]] = {
        "ALIGNED": ("ALIGNED_BULL", "ALIGNED_BEAR"),
        "DIVERGENCE": (
            "DIVERGENCE_BUBBLE_UP_DOLLAR_DOWN",
            "DIVERGENCE_BUBBLE_DOWN_DOLLAR_UP",
        ),
        "NEUTRAL": ("NEUTRAL_RANGE",),
    }
    report["status"] = "OK" if rows else "EMPTY"
    report["n_rows"] = len(rows)
    report["skipped_pre_cutoff_rows"] = skipped_pre_cutoff
    report["missing_frozen_context_rows"] = missing_context
    report["overall"] = _aggregate_scoreboard(rows)
    report["by_horizon"] = {
        horizon: _aggregate_scoreboard(
            [row for row in rows if row["horizon"] == horizon]
        )
        for horizon in horizons
    }
    report["by_conflict_state"] = {
        name: _aggregate_scoreboard(
            [row for row in rows if row["conflict_state"] in states]
        )
        for name, states in groups.items()
    }
    report["conflict_mix"] = {
        state: int(sum(1 for row in rows if row["conflict_state"] == state))
        for state in sum((list(states) for states in groups.values()), [])
    }
    overall_brier = report["overall"].get("mean_scenario_brier")
    report["brier_edge_vs_uniform"] = (
        round(float(report["uniform_brier_baseline"]) - float(overall_brier), 4)
        if overall_brier is not None
        else None
    )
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
        "| Main Hit Rate | " + _fmt(block.get("main_hit_rate")) + " |",
        "| Top-2 Hit Rate | " + _fmt(block.get("top2_hit_rate")) + " |",
        "| Main Band Coverage | " + _fmt(block.get("main_band_coverage")) + " |",
        "| Mean Scenario Brier | " + _fmt(block.get("mean_scenario_brier")) + " |",
        "| Anchor MAE (Toman) | " + _fmt(block.get("anchor_mae_toman"), 0) + " |",
        "| Zero MAE (Toman) | " + _fmt(block.get("zero_mae_toman"), 0) + " |",
        "| Anchor Skill % | " + _fmt(block.get("anchor_skill_pct"), 2) + " |",
        "| Directional Accuracy | " + _fmt(block.get("direction_accuracy")) + " |",
    ]


def render_replay_report_md(report: Mapping[str, Any]) -> str:
    """Render the replay report in Persian-first markdown."""

    lines: list[str] = [
        "# گزارش ریپلی ۱۰ روزه پاد اورکستریتور (فاز ۱)",
        "",
        f"- وضعیت: {report.get('status')}",
        f"- برش زمانی (cutoff): {report.get('cutoff_epoch')}",
        f"- افق‌ها: {', '.join(report.get('horizons') or [])}",
        f"- تعداد ردیف ارزیابی: {report.get('n_rows')}",
        f"- ردیف‌های قبل از برش (حذف‌شده): {report.get('skipped_pre_cutoff_rows')}",
        f"- مبنای بریر یکنواخت: {report.get('uniform_brier_baseline')}",
        f"- برتری بریر نسبت به یکنواخت: {report.get('brier_edge_vs_uniform')}",
        f"- زمان اجرا (ثانیه): {report.get('elapsed_sec')}",
        "",
        "## عملکرد کلی",
        "",
        "| سنجه | مقدار |",
        "| --- | --- |",
        *_metric_rows(report.get("overall") or {}),
        "",
        "## به تفکیک افق",
        "",
    ]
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
            *(f"- {key}: {value}" for key, value in (report.get("conflict_mix") or {}).items()),
            "",
        ]
    )
    return "\n".join(lines) + "\n"
