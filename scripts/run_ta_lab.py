"""TA lab CLI: read-only multi-asset OHLCV -> causal features -> CPU AI benchmark.

Usage (isolated lab interpreter only)::

    HF_HOME=/srv/trading-bot/market-data/research-models/bubble-pattern-lab/hf-cache \
    TRANSFORMERS_OFFLINE=1 \
    /srv/trading-bot/market-data/bubble-lab-venv/bin/python \
        scripts/run_ta_lab.py --timeframes 1h --out-dir /tmp/ta-lab-smoke

The script never writes to the production snapshot: it only reads
``rollup_bars`` in strict ``mode=ro`` and writes three artifacts atomically
inside ``--out-dir``.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path
from typing import Any, Sequence

import numpy as np

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from core.market_intelligence import ta_lab_ai as ai  # noqa: E402
from core.market_intelligence import ta_lab_data as data  # noqa: E402
from core.market_intelligence import ta_lab_indicators as ind  # noqa: E402

DEFAULT_OUT_DIR = "/srv/trading-bot/market-data/research-models/ta-lab"
N_FOLDS = 3


def _parse_csv(value: str) -> tuple[str, ...]:
    return tuple(part.strip() for part in str(value).split(",") if part.strip())


def _json_default(value: Any) -> Any:
    if isinstance(value, np.generic):
        return value.item()
    if isinstance(value, np.ndarray):
        return value.tolist()
    raise TypeError(f"Object of type {type(value).__name__} is not JSON serialisable")


def _atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(text, encoding="utf-8")
    os.replace(temporary, path)


def _atomic_write_json(path: Path, payload: Any) -> None:
    _atomic_write_text(
        path,
        json.dumps(
            payload, indent=2, ensure_ascii=False, default=_json_default
        )
        + "\n",
    )


def _zone_to_dict(zone: ind.SRZone) -> dict[str, Any]:
    return {
        "kind": zone.kind,
        "level": float(zone.level),
        "touches": int(zone.touches),
        "strength": float(zone.strength),
        "last_touch_epoch": int(zone.last_touch_epoch),
        "distance_atr": float(zone.distance_atr),
    }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Isolated read-only multi-asset TA & CPU AI lab.",
    )
    parser.add_argument(
        "--db-path",
        default=str(data.DEFAULT_OHLCV_DB),
        help="Read-only OHLCV snapshot SQLite path.",
    )
    parser.add_argument(
        "--out-dir",
        default=DEFAULT_OUT_DIR,
        help="Directory for benchmark/snapshot/report artifacts.",
    )
    parser.add_argument(
        "--timeframes", default="15m,1h,4h", help="Comma separated timeframes."
    )
    parser.add_argument(
        "--assets",
        default="XAUUSD,HERAT_PAPER_TOMORROW,ABSHODEH_PAPER_TOMORROW",
        help="Comma separated target assets (companions load automatically).",
    )
    parser.add_argument(
        "--run-ttm",
        action="store_true",
        default=False,
        help="Enable the optional Granite TTM-r2 benchmark leg.",
    )
    parser.add_argument(
        "--n-jobs",
        type=int,
        default=8,
        help="LightGBM worker threads.",
    )
    parser.add_argument(
        "--seed", type=int, default=0, help="Deterministic model seed."
    )
    parser.add_argument(
        "--quiet",
        action="store_true",
        default=False,
        help="Suppress the human summary on stdout.",
    )
    return parser


def _log(quiet: bool, message: str) -> None:
    if not quiet:
        print(message, flush=True)
BREAK_FEATURE_NAMES: tuple[str, str] = (
    "ruptures_bars_since_break",
    "ruptures_recent_break",
)


def _assemble_features(
    asset: str, timeframe: str, bars: data.AssetBars, bars_by_asset: dict[str, data.AssetBars]
) -> dict[str, Any]:
    feature_names, ta_matrix = ind.compute_ta_features(bars)
    structure_names, structure_matrix, structure_meta = ind.compute_causal_structure(bars)
    tri_names, tri_matrix, tri_meta = ai.build_tri_asset_features(
        asset, bars, bars_by_asset, timeframe=timeframe
    )
    ret_1 = ta_matrix[:, feature_names.index("ret_1_bps")]
    realized_vol = ta_matrix[:, feature_names.index("realized_vol_12_bps")]
    atr_pct = ta_matrix[:, feature_names.index("atr_pct_bps")]
    break_features = ai.causal_ruptures_break_features(ret_1, realized_vol)
    base_names = (
        list(feature_names)
        + list(structure_names)
        + list(tri_names)
        + list(BREAK_FEATURE_NAMES)
    )
    base_matrix = np.column_stack(
        [ta_matrix, structure_matrix, tri_matrix, break_features]
    ).astype(np.float64)
    regime_indices = [base_names.index(name) for name in ai.REGIME_FEATURE_NAMES]
    horizons = ai.HORIZONS_BY_TIMEFRAME.get(timeframe, (4,))
    primary_h = int(horizons[0]) if horizons else 4
    bundle: dict[str, Any] = {
        "base_names": base_names,
        "base_matrix": base_matrix,
        "regime_matrix": base_matrix[:, regime_indices],
        "atr_pct_bps": atr_pct,
        "break_features": break_features,
        "structure_meta": structure_meta,
        "tri_meta": tri_meta,
        "ta_names": feature_names,
        "ta_matrix": ta_matrix,
        "horizon_cache": {},
    }
    names, matrix, latest_analogs = _with_horizon_analogs(bundle, bars, primary_h)
    bundle["names"] = names
    bundle["matrix"] = matrix
    bundle["latest_analogs"] = latest_analogs
    return bundle


def _with_horizon_analogs(
    bundle: dict[str, Any], bars: data.AssetBars, horizon_bars: int
) -> tuple[list[str], np.ndarray, list[dict[str, Any]]]:
    horizon = int(horizon_bars)
    cache = bundle["horizon_cache"]
    if horizon not in cache:
        analog_names, analog_matrix, latest_analogs = ai.causal_stumpy_analog_features(
            bars.close, horizon_bars=horizon
        )
        names = list(bundle["base_names"]) + list(analog_names)
        matrix = np.column_stack([bundle["base_matrix"], analog_matrix]).astype(np.float64)
        cache[horizon] = (names, matrix, latest_analogs)
    return cache[horizon]


def _build_snapshot_entry(
    asset: str,
    timeframe: str,
    bars: data.AssetBars,
    bundle: dict[str, Any],
    *,
    seed: int,
    n_jobs: int,
    run_ttm: bool,
) -> dict[str, Any]:
    names = bundle["names"]
    matrix = bundle["matrix"]
    regime_matrix = bundle["regime_matrix"]
    structure_meta = bundle["structure_meta"]
    tri_meta = bundle["tri_meta"]

    hmm = ai.CausalRegimeHMM(seed=seed).fit(regime_matrix)
    probabilities = hmm.filter_proba(regime_matrix)
    latest_regime = int(np.argmax(probabilities[-1]))

    ta_names = bundle["ta_names"]
    ta_matrix = bundle["ta_matrix"]
    rsi_value = float(ta_matrix[-1, ta_names.index("rsi_14")])
    bull_div = float(matrix[-1, names.index("rsi_bull_div")])
    bear_div = float(matrix[-1, names.index("rsi_bear_div")])

    horizons = ai.HORIZONS_BY_TIMEFRAME.get(timeframe, (4,))
    forecasts: dict[str, Any] = {}
    analogs_by_horizon: dict[str, list[dict[str, Any]]] = {}
    for horizon in horizons:
        h_names, h_matrix, h_analogs = _with_horizon_analogs(bundle, bars, horizon)
        key = f"H{horizon}"
        analogs_by_horizon[key] = h_analogs
        forecast = ai.forecast_latest(
            h_names,
            h_matrix,
            bars.close,
            regime_matrix,
            horizon_bars=horizon,
            seed=seed,
            n_jobs=n_jobs,
            run_ttm=run_ttm,
        )
        if forecast is None:
            forecasts[key] = None
            continue
        ensemble = forecast["models"].get(ai.REGIME_ENSEMBLE, {})
        forecasts[key] = {
            "horizon_bars": horizon,
            "horizon_hours": float(horizon)
            * float(data.TIMEFRAME_SECONDS.get(timeframe, 3600))
            / 3600.0,
            "regime": forecast["regime"],
            "ret_bps": ensemble.get("ret_bps"),
            "target_price": ensemble.get("target_price"),
            "models": forecast["models"],
        }

    return {
        "asset": asset,
        "timeframe": timeframe,
        "timestamp": int(bars.bar_epoch[-1]),
        "latest_close": float(bars.close[-1]),
        "n_bars": int(bars.n_bars),
        "regime": {
            "name": ai.REGIME_NAMES[latest_regime],
            "index": latest_regime,
            "probabilities": {
                ai.REGIME_NAMES[index]: float(value)
                for index, value in enumerate(probabilities[-1])
            },
        },
        "bars_since_ruptures_break": float(bundle["break_features"][-1, 0]),
        "recent_ruptures_break": bool(bundle["break_features"][-1, 1] > 0.0),
        "support_zones": [_zone_to_dict(zone) for zone in structure_meta["support_zones"]],
        "resistance_zones": [
            _zone_to_dict(zone) for zone in structure_meta["resistance_zones"]
        ],
        "last_bos": float(structure_meta["last_bos"]),
        "last_choch": float(structure_meta["last_choch"]),
        "trend_state": int(structure_meta["trend_state"]),
        "latest_swing_high": structure_meta["latest_swing_high"],
        "latest_swing_low": structure_meta["latest_swing_low"],
        "rsi_14": rsi_value,
        "rsi_bull_div": bull_div,
        "rsi_bear_div": bear_div,
        "latest_analogs": bundle["latest_analogs"],
        "latest_analogs_by_horizon": analogs_by_horizon,
        "tri_asset_alignment_score": float(tri_meta["alignment_score"]),
        "bubble_bps": tri_meta["bubble_bps"],
        "parity_toman": tri_meta["parity_toman"],
        "directions": tri_meta["directions"],
        "forecasts": forecasts,
    }
def _format_number(value: Any, digits: int = 2) -> str:
    if value is None:
        return "n/a"
    try:
        return f"{float(value):.{digits}f}"
    except (TypeError, ValueError):
        return "n/a"


def _render_report(
    benchmark: dict[str, Any], snapshot: dict[str, Any]
) -> str:
    lines: list[str] = [
        "# Multi-Asset Technical Analysis & CPU AI Lab",
        "",
        f"Generated (epoch): `{benchmark['generated_at_epoch']}`",
        "",
        f"Database: `{benchmark['db_path']}` (read-only)",
        "",
        "## Benchmark Performance",
        "",
        "| Asset | TF | H bars | Model | n | MAE bps | Zero MAE bps | Skill % | Dir acc | Dir n | P10-P90 cov | Pinball |",
        "| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |",
    ]
    for key in sorted(benchmark["results"]):
        result = benchmark["results"][key]
        asset, timeframe, _ = key.split("|")
        for model in sorted(result["models"]):
            metrics = result["models"][model]
            lines.append(
                "| {asset} | {tf} | {h} | {model} | {n} | {mae} | {zero} | {skill} | "
                "{dir_acc} | {dir_n} | {coverage} | {pinball} |".format(
                    asset=asset,
                    tf=timeframe,
                    h=result["horizon_bars"],
                    model=model,
                    n=metrics["n"],
                    mae=_format_number(metrics["mae_bps"]),
                    zero=_format_number(metrics["zero_mae_bps"]),
                    skill=_format_number(metrics["skill_pct"]),
                    dir_acc=_format_number(metrics["dir_acc"], 3),
                    dir_n=metrics["dir_n"],
                    coverage=_format_number(metrics["p10_p90_coverage"], 3),
                    pinball=_format_number(metrics["avg_pinball_loss"]),
                )
            )
    if not benchmark["results"]:
        lines.append("| _none_ | - | - | - | 0 | - | - | - | - | 0 | - | - |")

    lines.extend(
        [
            "",
            "## Latest Multi-Asset S/R, Regime & Forecast",
            "",
            "| Asset | TF | Close | Regime | Trend | Support | Resistance | Bubble bps | Alignment | Next H P50 (bps / price) |",
            "| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |",
        ]
    )
    for key in sorted(snapshot["assets"]):
        entry = snapshot["assets"][key]
        if entry.get("status") == "INSUFFICIENT_DATA":
            lines.append(
                f"| {entry['asset']} | {entry['timeframe']} | - | INSUFFICIENT_DATA | - | - | - | - | - | - |"
            )
            continue
        supports = entry["support_zones"]
        resistances = entry["resistance_zones"]
        support_text = _format_number(supports[0]["level"], 2) if supports else "n/a"
        resistance_text = (
            _format_number(resistances[0]["level"], 2) if resistances else "n/a"
        )
        forecast_text = "n/a"
        for horizon_key in sorted(entry["forecasts"]):
            forecast = entry["forecasts"][horizon_key]
            if not forecast or not forecast.get("ret_bps"):
                continue
            forecast_text = "{} / {}".format(
                _format_number(forecast["ret_bps"]["p50"]),
                _format_number(forecast["target_price"]["p50"], 2),
            )
            break
        lines.append(
            "| {asset} | {tf} | {close} | {regime} | {trend} | {support} | {resistance} | "
            "{bubble} | {alignment} | {forecast} |".format(
                asset=entry["asset"],
                tf=entry["timeframe"],
                close=_format_number(entry["latest_close"]),
                regime=entry["regime"]["name"],
                trend=entry["trend_state"],
                support=support_text,
                resistance=resistance_text,
                bubble=_format_number(entry["bubble_bps"]),
                alignment=_format_number(entry["tri_asset_alignment_score"]),
                forecast=forecast_text,
            )
        )
    if not snapshot["assets"]:
        lines.append("| _none_ | - | - | - | - | - | - | - | - | - |")

    if benchmark["errors"]:
        lines.extend(["", "## Warnings", ""])
        lines.extend(f"- {error}" for error in benchmark["errors"])
    lines.append("")
    return "\n".join(lines)
def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    timeframes = _parse_csv(args.timeframes)
    target_assets = _parse_csv(args.assets)
    out_dir = Path(args.out_dir)
    started = time.time()

    benchmark: dict[str, Any] = {
        "generated_at_epoch": int(started),
        "db_path": str(args.db_path),
        "timeframes": list(timeframes),
        "assets": list(target_assets),
        "run_ttm": bool(args.run_ttm),
        "n_folds": N_FOLDS,
        "results": {},
        "errors": [],
    }
    snapshot: dict[str, Any] = {
        "generated_at_epoch": int(started),
        "db_path": str(args.db_path),
        "assets": {},
    }

    bars_by_timeframe: dict[str, dict[str, data.AssetBars]] = {}
    for timeframe in timeframes:
        bars_by_timeframe[timeframe] = {
            asset: data.load_asset_bars(args.db_path, timeframe, asset)
            for asset in data.ALL_ASSETS
        }

    for timeframe in timeframes:
        bars_by_asset = bars_by_timeframe[timeframe]
        for asset in target_assets:
            bars = bars_by_asset.get(asset)
            if bars is None or bars.n_bars < 120:
                snapshot["assets"][f"{asset}|{timeframe}"] = {
                    "asset": asset,
                    "timeframe": timeframe,
                    "status": "INSUFFICIENT_DATA",
                    "n_bars": 0 if bars is None else int(bars.n_bars),
                }
                benchmark["errors"].append(
                    f"{asset}|{timeframe}: insufficient bars "
                    f"({0 if bars is None else bars.n_bars})"
                )
                continue
            _log(args.quiet, f"[ta-lab] {asset} {timeframe}: {bars.n_bars} bars")
            try:
                bundle = _assemble_features(asset, timeframe, bars, bars_by_asset)
                for horizon in ai.HORIZONS_BY_TIMEFRAME.get(timeframe, (4,)):
                    h_names, h_matrix, _ = _with_horizon_analogs(bundle, bars, horizon)
                    result = ai.run_purged_quantile_benchmark(
                        h_names,
                        h_matrix,
                        bars.close,
                        bundle["regime_matrix"],
                        timeframe=timeframe,
                        horizon_bars=horizon,
                        n_folds=N_FOLDS,
                        seed=args.seed,
                        n_jobs=args.n_jobs,
                        run_ttm=args.run_ttm,
                        atr_pct_bps=bundle["atr_pct_bps"],
                    )
                    benchmark["results"][
                        f"{asset}|{timeframe}|H{horizon}"
                    ] = result
                snapshot["assets"][f"{asset}|{timeframe}"] = _build_snapshot_entry(
                    asset,
                    timeframe,
                    bars,
                    bundle,
                    seed=args.seed,
                    n_jobs=args.n_jobs,
                    run_ttm=args.run_ttm,
                )
            except Exception as exc:  # pragma: no cover - defensive CLI guard
                benchmark["errors"].append(
                    f"{asset}|{timeframe}: {type(exc).__name__}: {exc}"
                )

    benchmark["elapsed_seconds"] = float(time.time() - started)
    snapshot["elapsed_seconds"] = float(time.time() - started)

    _atomic_write_json(out_dir / "ta_lab_benchmark.json", benchmark)
    _atomic_write_json(out_dir / "ta_lab_latest_snapshot.json", snapshot)
    _atomic_write_text(
        out_dir / "ta_lab_report.md", _render_report(benchmark, snapshot)
    )

    _log(
        args.quiet,
        "[ta-lab] wrote {} results for {} assets in {:.1f}s -> {}".format(
            len(benchmark["results"]),
            len(snapshot["assets"]),
            benchmark["elapsed_seconds"],
            out_dir,
        ),
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())



