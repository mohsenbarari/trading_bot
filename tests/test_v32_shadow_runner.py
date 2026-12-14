"""Adversarial unit tests for the isolated Pod V3.2 live shadow soak runner.

Everything runs against temporary SQLite copies / synthetic series inside
``tempfile.TemporaryDirectory()``; no live archive is ever written.
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import math
import random
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from zoneinfo import ZoneInfo

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.market_intelligence.pod_v32.clock_calendar import classify_venue_instant
from core.market_intelligence.pod_v32.stage5_release import (
    LiveEvidenceBundle,
    REQUIRED_COMPARATOR_NAMES,
    evaluate_release_gate_from_path,
)
from core.market_intelligence.pod_v32_training.brain_4a_and_eval import (
    run_dev_pipeline,
)
from core.market_intelligence.pod_v32_training.dataset_builder import (
    FEATURE_BLOCKS,
    SERIES_CODES,
    AnchorRow,
    TrainingDataset,
    assign_fold_ids,
    build_chronological_splits,
)
from core.market_intelligence.pod_v32_training.offer_features_fast import (
    OFFER_COLUMNS,
)
from core.market_intelligence.pod_v32_training.shadow_runner import (
    DEFAULT_MACRO_DB,
    DEFAULT_NEWS_DB,
    DEFAULT_OHLCV_DB,
    ShadowLedgerStore,
    run_shadow_tick,
    settle_matured_outcomes,
    validate_shadow_dir,
)

TEHRAN = ZoneInfo("Asia/Tehran")
BASE_EPOCH = 1787203800  # 2026-08-20 09:00 Tehran (Thursday)
LIVE_DATE = BASE_EPOCH + 70 * 86400  # 2026-10-29 09:00 Tehran (Thursday)
LIVE_ORIGIN = LIVE_DATE + 3600  # 10:00 Tehran, open Tehran/XAU
FRIDAY_ORIGIN = LIVE_DATE + 86400 + 3 * 3600  # 2026-10-30 12:00 Tehran (closed)
GRID_START = LIVE_DATE - 33 * 86400
GRID_END = LIVE_DATE + 8 * 86400


# ---------------------------------------------------------------------------
# Synthetic fixtures
# ---------------------------------------------------------------------------
def _base_price(code: str) -> float:
    return {
        "ABSHODEH_PAPER_TOMORROW": 110_000_000.0,
        "ABSHODEH_PHYSICAL_TOMORROW": 111_000_000.0,
        "ABSHODEH_SWIM_TOMORROW": 109_500_000.0,
        "ABSHODEH_PAPER_TODAY": 109_800_000.0,
        "HERAT_PAPER_TOMORROW": 110_200_000.0,
        "HERAT_CASH": 110_100_000.0,
        "HERAT_PAPER_TODAY": 110_050_000.0,
        "HERAT_TRADES": 110_150_000.0,
        "XAUUSD": 4400.0,
        "USDT_IRT": 1_120_000.0,
    }[code]


def _build_ohlcv_db(path: Path, start_epoch: int, end_epoch: int) -> Path:
    rng = np.random.default_rng(20261029)
    connection = sqlite3.connect(str(path))
    connection.execute(
        "CREATE TABLE rollup_bars ("
        "bar_epoch INTEGER, timeframe TEXT, series_code TEXT, close REAL, "
        "high REAL, low REAL, buy_count INTEGER, sell_count INTEGER)"
    )
    bar = (int(start_epoch) // 300) * 300
    count = max(1, (int(end_epoch) - bar) // 300)
    epochs = bar + 300 * np.arange(count, dtype=np.int64)
    payload = []
    for code in SERIES_CODES:
        base = _base_price(code)
        steps = rng.normal(0.0, base * 3e-6, size=count)
        closes = base + np.cumsum(steps)
        highs = closes * (1.0 + 2e-4)
        lows = closes * (1.0 - 2e-4)
        buys = rng.integers(1, 50, size=count)
        sells = rng.integers(1, 50, size=count)
        payload.extend(
            (
                int(epochs[index]),
                "5m",
                code,
                float(closes[index]),
                float(highs[index]),
                float(lows[index]),
                int(buys[index]),
                int(sells[index]),
            )
            for index in range(count)
        )
    connection.executemany(
        "INSERT INTO rollup_bars VALUES (?, ?, ?, ?, ?, ?, ?, ?)", payload
    )
    connection.commit()
    connection.close()
    return path


def _build_offers_parquet(path: Path, anchors: list[int]) -> Path:
    import pandas as pd

    records: list[dict[str, object]] = []

    def add(occurred: int, available: int, side: str, price: float) -> None:
        records.append(
            {
                "occurred_epoch": int(occurred),
                "available_epoch": int(available),
                "persisted_epoch": int(available),
                "source_sequence": len(records),
                "trade_form": "PAPER_NORMAL",
                "settlement": "TOMORROW",
                "side": side,
                "raw_price_toman": float(price),
                "quantity": 2.0,
                "is_ml_spot_eligible": True,
                "is_conditional": False,
                "quality_state": "ELIGIBLE",
            }
        )

    for anchor in anchors:
        for index in range(50):
            occurred = int(anchor) - 1700 + index * 30
            add(
                occurred,
                occurred + 5,
                "BUY" if index % 2 == 0 else "SELL",
                110_000_000.0 + 1_000.0 * (index % 9),
            )
        # Future-known offers exist in the archive but must never leak.
        for index in range(5):
            occurred = int(anchor) + 600 + index * 60
            add(occurred, occurred + 5, "BUY", 111_000_000.0)
    frame = pd.DataFrame(records, columns=list(OFFER_COLUMNS))
    frame["is_ml_spot_eligible"] = frame["is_ml_spot_eligible"].astype(bool)
    frame["is_conditional"] = frame["is_conditional"].astype(bool)
    frame.to_parquet(path, index=False)
    return path


def _build_v31_ledger(path: Path, tick_epoch: int) -> Path:
    connection = sqlite3.connect(str(path))
    connection.execute("CREATE TABLE eval_ticks (tick_epoch INTEGER PRIMARY KEY)")
    connection.execute(
        "CREATE TABLE eval_branch_predictions ("
        "tick_epoch INTEGER, branch_id TEXT, horizon TEXT, p10_bps REAL, "
        "p50_bps REAL, p90_bps REAL, prob_up REAL, prob_range REAL, "
        "prob_down REAL, decision_state TEXT, abstain_reason TEXT)"
    )
    connection.execute("INSERT INTO eval_ticks VALUES (?)", (int(tick_epoch),))
    rows = {
        "30m": (-18.0, -2.0, 12.0),
        "60m": (-30.0, -4.0, 21.0),
        "240m": (-70.0, -8.0, 55.0),
    }
    for horizon, (p10, p50, p90) in rows.items():
        state = "ABSTAIN" if horizon == "240m" else "ACTIVE"
        reason = "TEST_ABSTAIN" if horizon == "240m" else ""
        connection.execute(
            "INSERT INTO eval_branch_predictions VALUES "
            "(?, 'quant_core_4a', ?, ?, ?, ?, 0.3, 0.5, 0.2, ?, ?)",
            (int(tick_epoch), horizon, p10, p50, p90, state, reason),
        )
    connection.commit()
    connection.close()
    return path


def _empty_sqlite(path: Path) -> Path:
    sqlite3.connect(str(path)).close()
    return path

def _synthetic_dataset(sessions: int, horizon: int) -> TrainingDataset:
    rng = np.random.default_rng(7 + horizon)
    rows: list[AnchorRow] = []
    names = {
        block: rng.normal(size=len(keys)).astype(np.float32)
        for block, keys in FEATURE_BLOCKS.items()
    }
    for index in range(sessions):
        origin = BASE_EPOCH + index * 86400
        session_id = (
            __import__("datetime").datetime.fromtimestamp(origin, TEHRAN).date().isoformat()
        )
        features = {block: values.copy() for block, values in names.items()}
        features["time_context"] = np.array(
            [9.0, 30.0, float(index % 6), 0.0, 1.0, 0.0, 1.0], dtype=np.float32
        )
        delta = float(rng.normal() * 30.0)
        rx = float(rng.normal() * 20.0)
        rh = float(rng.normal() * 20.0)
        target = origin + 60 * horizon
        rows.append(
            AnchorRow(
                anchor_id=f"{origin}-{horizon}",
                origin_close_epoch=origin,
                target_close_epoch=target,
                horizon_minutes=horizon,
                tehran_session_id=session_id,
                label_available_epoch=target,
                origin_abshodeh_toman=110_000_000.0,
                origin_herat_toman=110_000_000.0,
                origin_xau_usd=4400.0,
                origin_parity_toman=110_000_000.0,
                origin_bubble_bps=10.0,
                target_abshodeh_toman=110_000_000.0,
                target_bubble_bps=10.0 + delta,
                r_a_bps=rx + rh + delta,
                r_x_bps=rx,
                r_h_bps=rh,
                delta_b_bps=delta,
                is_xau_open_origin=True,
                is_xau_open_target=True,
                bubble_regime_bin="NEUTRAL",
                features=features,
            )
        )
    dataset = TrainingDataset(
        rows=tuple(rows),
        sessions=tuple(sorted({row.tehran_session_id for row in rows})),
        feature_names=FEATURE_BLOCKS,
    )
    return assign_fold_ids(dataset, build_chronological_splits(dataset))


def _synthetic_offer(dataset: TrainingDataset):
    from core.market_intelligence.pod_v32_training.offer_features_fast import (
        OfferFeatureTensors,
    )

    rng = np.random.default_rng(11)
    anchors = np.asarray(dataset.anchors(), dtype=np.int64)
    count = len(anchors)
    engine_b = rng.normal(size=(count, 128, 26)).astype(np.float32)
    engine_b[:, :, [2, 4, 5]] = 0.0
    masks = np.zeros((count, 128, 4), dtype=np.float32)
    masks[:, :, 0] = 1.0
    return OfferFeatureTensors(
        anchor_epochs=anchors,
        engine_a=rng.normal(size=(count, 158)).astype(np.float32),
        engine_b=engine_b,
        masks=masks,
        skipped=rng.normal(size=(count, 6)).astype(np.float32),
    )


def _freeze_safe(obj: object) -> object:
    from collections.abc import Mapping as _Mapping
    from dataclasses import fields as _fields, is_dataclass as _is_dataclass

    if isinstance(obj, _Mapping):
        return {key: _freeze_safe(value) for key, value in obj.items()}
    if isinstance(obj, tuple):
        return tuple(_freeze_safe(value) for value in obj)
    if isinstance(obj, list):
        return [_freeze_safe(value) for value in obj]
    if _is_dataclass(obj) and not isinstance(obj, type):
        return {
            field.name: _freeze_safe(getattr(obj, field.name)) for field in _fields(obj)
        }
    return obj

_MODULE_TMP = tempfile.TemporaryDirectory(prefix="v32_shadow_tests_")
_BUNDLE_CACHE: dict[str, Path] = {}


def _staging_bundle_dir() -> Path:
    if "dir" in _BUNDLE_CACHE:
        return _BUNDLE_CACHE["dir"]
    import pickle

    import torch

    base_30 = _synthetic_dataset(55, horizon=30)
    base_60 = _synthetic_dataset(55, horizon=60)
    base_240 = _synthetic_dataset(55, horizon=240)
    rows = sorted(
        list(base_30.rows) + list(base_60.rows) + list(base_240.rows),
        key=lambda row: (row.origin_close_epoch, row.horizon_minutes),
    )
    combined = TrainingDataset(
        rows=tuple(rows),
        sessions=base_60.sessions,
        feature_names=FEATURE_BLOCKS,
    )
    dataset = assign_fold_ids(combined, build_chronological_splits(combined))
    offer = _synthetic_offer(dataset)
    artifacts = run_dev_pipeline(
        dataset,
        offer,
        horizons=(30, 60, 240),
        workers=1,
        seq_threads=1,
        grid=None,
        n_paths=16,
    )
    directory = Path(_MODULE_TMP.name) / "staging_bundle"
    directory.mkdir(parents=True, exist_ok=True)
    payload: dict[str, object] = {"horizons": {}, "ttm": {}, "splits": {}}
    torch_payload: dict[str, object] = {"horizons": {}}
    for horizon in (30, 60, 240):
        bundle = artifacts["horizons"][horizon]
        final = bundle["final_bundle"]
        payload["horizons"][str(horizon)] = {
            "lambda": bundle["lambda"],
            "desk_lambdas": bundle.get("desk_lambdas", {}),
            "combiners": {
                desk: _freeze_safe(fit) for desk, fit in bundle["combiners"].items()
            },
            "combiner_signature": bundle["combiner_fit"].signature(),
            "calibration_fit": _freeze_safe(bundle["calibration_fit"]),
            "calibration_floor_sigma_bps": bundle.get(
                "calibration_floor_sigma_bps", 10.0
            ),
            "curve": _freeze_safe(bundle["curve"]),
            "time_pillar": bundle["time_pillar"],
            "selected_time_variant": bundle.get("selected_time_variant", "none"),
            "dev_ra_empirical_sigma_bps": bundle.get(
                "dev_ra_empirical_sigma_bps", 35.0
            ),
            "final_bundle": {
                "horizon_minutes": final.horizon_minutes,
                "fit_cutoff_epoch": final.fit_cutoff_epoch,
                "b0_fit": _freeze_safe(final.b0_fit),
                "xau_model": final.xau_model,
                "herat_tech_model": final.herat_tech_model,
                "herat_pattern_model": final.herat_pattern_model,
                "abs_model": final.abs_model,
                "engine_a_model": final.engine_a_model,
                "news_xau_model": final.news_xau_model,
                "news_herat_model": final.news_herat_model,
                "news_abs_model": final.news_abs_model,
                "time_pillar": final.time_pillar,
            },
        }
        if final.seq_head is not None:
            torch_payload["horizons"][str(horizon)] = {
                "train_rows": final.seq_head.train_rows,
                "state_dict": {
                    key: value.detach().cpu()
                    for key, value in final.seq_head.model.state_dict().items()
                },
            }
    payload["ttm"] = {
        "train_rows": artifacts["ttm"].train_rows,
        "model": artifacts["ttm"].model,
    }
    plan = dataset.splits
    splits = {
        "sessions": len(plan.sessions),
        "warmup_sessions": list(plan.warmup_sessions),
        "dev_sessions": list(plan.dev_sessions),
        "embargo_sessions": list(plan.embargo_sessions),
        "holdout_sessions": list(plan.holdout_sessions),
        "training_cutoff_epoch": int(plan.training_cutoff_epoch),
        "holdout_start_epoch": int(plan.holdout_start_epoch),
    }
    payload["splits"] = splits
    with open(directory / "models.pkl", "wb") as handle:
        pickle.dump(payload, handle)
    torch.save(torch_payload, directory / "engine_b_weights.pt")
    (directory / "manifest.json").write_text(
        json.dumps(
            {
                "bundle_id": "pod-v32-shadow-test-bundle",
                "created_epoch": BASE_EPOCH,
                "git_commit_sha": "deadbeefdeadbeefdeadbeefdeadbeefdeadbeef",
                "ttm_enabled": False,
                "splits": splits,
                "horizons": [30, 60, 240],
            },
            indent=2,
            sort_keys=True,
        ),
        encoding="utf-8",
    )
    _BUNDLE_CACHE["dir"] = directory
    return directory


def _prepare_paths(root: Path) -> dict[str, Path]:
    root.mkdir(parents=True, exist_ok=True)
    return {
        "root": root,
        "grid": _build_ohlcv_db(root / "herat-abshodeh-ohlcv.sqlite3", GRID_START, GRID_END),
        "offers": _build_offers_parquet(
            root / "offers_tail.parquet", [LIVE_ORIGIN, FRIDAY_ORIGIN]
        ),
        "v31": _build_v31_ledger(root / "v3_eval_ledger.sqlite3", LIVE_ORIGIN),
        "news": _empty_sqlite(root / "news_intel.sqlite3"),
        "macro": _empty_sqlite(root / "macro_calendar.sqlite3"),
    }


def _series(code: str, epochs: list[int], closes: list[float]):
    from core.market_intelligence.pod_v32_training.dataset_builder import OhlcvSeries

    array = np.asarray(epochs, dtype=np.int64)
    values = np.asarray(closes, dtype=np.float64)
    return OhlcvSeries(
        code=code,
        close_epochs=array,
        close=values,
        high=values * 1.0005,
        low=values * 0.9995,
        buy_count=np.ones(len(values), dtype=np.int64),
        sell_count=np.ones(len(values), dtype=np.int64),
    )


def _seed_cycle(
    store: ShadowLedgerStore,
    *,
    origin: int,
    target: int,
    origin_xau: float = 4400.0,
) -> None:
    from core.market_intelligence.pod_v32_training.shadow_runner import (
        _assemble_prediction,
    )

    quantiles = {"P10": -20.0, "P25": -8.0, "P50": 2.0, "P75": 12.0, "P90": 24.0}
    samples = [
        -22.0, -16.0, -11.0, -6.0, -2.0, 0.5, 2.0, 4.0,
        7.0, 10.0, 13.0, 16.0, 19.0, 22.0, 25.0, 28.0,
    ]
    prediction = _assemble_prediction(
        origin=origin,
        horizon=int((target - origin) // 60),
        model_name="V3.2",
        target=target,
        tehran_session_id="2026-10-29",
        venue_regime="XAU_OPEN",
        raw_quantiles=quantiles,
        raw_sigma_bps=18.0,
        policy_quantiles=quantiles,
        policy_sigma_bps=18.0,
        calibration_stage="test",
        centers={"xau": 0.0, "herat": 0.0, "bubble": 0.0},
        samples=samples,
        origin_abshodeh_toman=110_000_000.0,
    )
    cycle = {
        "origin_close_epoch": int(origin),
        "recorded_wall_epoch": int(origin),
        "tehran_session_id": "2026-10-29",
        "market_status": "OPEN",
        "bundle_id": "test-bundle",
        "bundle_sha256": "0" * 64,
        "git_commit_sha": "deadbeef",
        "origin_abshodeh_toman": 110_000_000.0,
        "origin_herat_toman": 110_000_000.0,
        "origin_xau_usd": float(origin_xau),
        "origin_parity_toman": 110_000_000.0,
        "origin_bubble_bps": 0.0,
        "is_xau_open_origin": 1,
        "bubble_regime_bin": "NEUTRAL",
        "offer_count_window": 10,
        "incremental_inference_ms": 5.0,
        "total_tick_ms": 6.0,
        "rss_mb": 100.0,
        "max_identity_err": 0.0,
        "max_recon_err": 0.0,
        "ttm_enabled": 0,
        "notes_json": "[]",
    }
    outcome = {
        "origin_close_epoch": int(origin),
        "horizon_minutes": int((target - origin) // 60),
        "target_close_epoch": int(target),
        "tehran_session_id": "2026-10-29",
        "status": "PENDING",
        "settled_wall_epoch": None,
        "matched_abshodeh_close_epoch": None,
        "matched_herat_close_epoch": None,
        "matched_xau_close_epoch": None,
        "signed_lag_sec": None,
        "actual_abshodeh_toman": None,
        "actual_herat_toman": None,
        "actual_xau_usd": None,
        "actual_bubble_bps": None,
        "realized_r_a_bps": None,
        "realized_r_x_bps": None,
        "realized_r_h_bps": None,
        "realized_delta_b_bps": None,
        "realized_class": None,
    }
    assert store.record_cycle(cycle, [prediction], [outcome])


def _settle_grid(
    abshodeh_epochs: list[int],
    abshodeh_closes: list[float],
    herat_epochs: list[int],
    herat_closes: list[float],
    xau_epochs: list[int],
    xau_closes: list[float],
):
    from core.market_intelligence.pod_v32_training.dataset_builder import OhlcvGrid

    return OhlcvGrid(
        series={
            "ABSHODEH_PAPER_TOMORROW": _series(
                "ABSHODEH_PAPER_TOMORROW", abshodeh_epochs, abshodeh_closes
            ),
            "HERAT_PAPER_TOMORROW": _series(
                "HERAT_PAPER_TOMORROW", herat_epochs, herat_closes
            ),
            "XAUUSD": _series("XAUUSD", xau_epochs, xau_closes),
        }
    )

# ---------------------------------------------------------------------------
# 1) Fail-closed path guards
# ---------------------------------------------------------------------------
class PathGuardTests(unittest.TestCase):
    def test_validator_refuses_live_paths_and_incumbent_filenames(self) -> None:
        refused = (
            "/srv/trading-bot/market-data/research-models/pod-orchestrator/run",
            "/srv/trading-bot/production-data/market-pipeline/snapshots/run",
            "/srv/trading-bot/market-data/research-models/pod-v32-staging/active_shadow_bundle",
            "/srv/trading-bot/market-data/research-models/bubble-pattern-lab-shadow/run",
            "/tmp/combined_offers.parquet",
            "/tmp/offers.parquet",
        )
        for path in refused:
            with self.assertRaises(ValueError):
                validate_shadow_dir(path)
        with tempfile.TemporaryDirectory() as directory:
            allowed = Path(directory) / "shadow"
            self.assertEqual(validate_shadow_dir(allowed), allowed.resolve())

    def test_cli_refuses_invalid_shadow_and_output_with_exit_2(self) -> None:
        script = ROOT / "scripts" / "run_pod_v32_shadow.py"
        bad_shadow = subprocess.run(
            [
                sys.executable,
                str(script),
                "--shadow-dir",
                "/srv/trading-bot/market-data/research-models/pod-orchestrator/run",
                "--status",
            ],
            capture_output=True,
            text=True,
        )
        self.assertEqual(bad_shadow.returncode, 2, bad_shadow.stderr)
        with tempfile.TemporaryDirectory() as directory:
            bad_output = subprocess.run(
                [
                    sys.executable,
                    str(script),
                    "--shadow-dir",
                    directory,
                    "--export-live-evidence",
                    "/srv/trading-bot/production-data/out.json",
                ],
                capture_output=True,
                text=True,
            )
        self.assertEqual(bad_output.returncode, 2, bad_output.stderr)


# ---------------------------------------------------------------------------
# 2) Closed market heartbeat still settles matured PENDING rows
# ---------------------------------------------------------------------------
class ClosedMarketTests(unittest.TestCase):
    def test_closed_tehran_skips_prediction_rows_and_settles_pending(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            paths = _prepare_paths(root)
            shadow = root / "shadow_closed"
            first = run_shadow_tick(
                bundle_dir=_staging_bundle_dir(),
                shadow_dir=shadow,
                ohlcv_db=paths["grid"],
                news_db=paths["news"],
                macro_db=paths["macro"],
                offers_tail=paths["offers"],
                v31_ledger_db=paths["v31"],
                now_epoch=LIVE_ORIGIN,
                origin_epoch=LIVE_ORIGIN,
            )
            self.assertEqual(first["market_status"], "OPEN")
            closed = run_shadow_tick(
                bundle_dir=_staging_bundle_dir(),
                shadow_dir=shadow,
                ohlcv_db=paths["grid"],
                news_db=paths["news"],
                macro_db=paths["macro"],
                offers_tail=paths["offers"],
                v31_ledger_db=paths["v31"],
                now_epoch=FRIDAY_ORIGIN + 3 * 3600,
                origin_epoch=FRIDAY_ORIGIN,
            )
            self.assertEqual(closed["market_status"], "MARKET_CLOSED")
            self.assertEqual(closed["settlement"]["settled_exact"], 3)
            store = ShadowLedgerStore(shadow / "v32_shadow_ledger.sqlite3")
            try:
                self.assertEqual(store.count_row("shadow_cycles"), 1)
                self.assertEqual(store.count_row("shadow_predictions"), 21)
                statuses = {row["status"] for row in store.fetch_outcomes()}
                self.assertEqual(statuses, {"EXACT"})
                self.assertEqual(store.count_row("shadow_scores"), 21)
            finally:
                store.close()
            status = json.loads(
                (shadow / "v32_shadow_soak_status.json").read_text(encoding="utf-8")
            )
            self.assertEqual(status["last_market_status"], "MARKET_CLOSED")

# ---------------------------------------------------------------------------
# 3) Open tick creates V3.2 + four controls + Unchanged + paired V3.1
# ---------------------------------------------------------------------------
class OpenTickTests(unittest.TestCase):
    def test_open_tick_records_all_models_and_is_idempotent(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            paths = _prepare_paths(root)
            shadow = root / "shadow_open"
            kwargs = dict(
                bundle_dir=_staging_bundle_dir(),
                shadow_dir=shadow,
                ohlcv_db=paths["grid"],
                news_db=paths["news"],
                macro_db=paths["macro"],
                offers_tail=paths["offers"],
                v31_ledger_db=paths["v31"],
                now_epoch=LIVE_ORIGIN,
                origin_epoch=LIVE_ORIGIN,
            )
            result = run_shadow_tick(**kwargs)
            self.assertEqual(result["market_status"], "OPEN")
            self.assertLess(result["max_identity_err"], 1e-8)
            self.assertLess(result["max_recon_err"], 1e-8)
            expected_models = {
                "V3.2",
                "B0_zero",
                "B0_mr",
                "H0",
                "X0",
                "V3.1",
                "Unchanged",
            }
            for horizon in (30, 60, 240):
                self.assertEqual(set(result["predictions"][horizon]), expected_models)
                self.assertGreater(
                    float(result["predictions"][horizon]["V3.2"]["raw_pred_toman"]),
                    0.0,
                )
                self.assertEqual(
                    result["predictions"][horizon]["V3.1"]["policy_active_call"],
                    horizon != 240,
                )
            self.assertTrue((shadow / "v32_shadow_latest.json").exists())
            self.assertTrue((shadow / "v32_shadow_soak_status.json").exists())
            latest = json.loads(
                (shadow / "v32_shadow_latest.json").read_text(encoding="utf-8")
            )
            self.assertEqual(latest["market_status"], "OPEN")
            self.assertIn("60", latest["predictions_by_horizon"])
            store = ShadowLedgerStore(shadow / "v32_shadow_ledger.sqlite3")
            try:
                counts_before = (
                    store.count_row("shadow_cycles"),
                    store.count_row("shadow_predictions"),
                    store.count_row("shadow_outcomes"),
                    store.count_row("shadow_scores"),
                )
            finally:
                store.close()
            self.assertEqual(counts_before, (1, 21, 3, 0))
            repeat = run_shadow_tick(**kwargs)
            self.assertEqual(repeat["market_status"], "ALREADY_RECORDED")
            store = ShadowLedgerStore(shadow / "v32_shadow_ledger.sqlite3")
            try:
                counts_after = (
                    store.count_row("shadow_cycles"),
                    store.count_row("shadow_predictions"),
                    store.count_row("shadow_outcomes"),
                    store.count_row("shadow_scores"),
                )
            finally:
                store.close()
            self.assertEqual(counts_after, counts_before)

# ---------------------------------------------------------------------------
# 4) Signed-lag settlement law
# ---------------------------------------------------------------------------
class SignedLagTests(unittest.TestCase):
    ORIGIN = LIVE_ORIGIN
    TARGET = LIVE_ORIGIN + 1800

    def _grid_pairs(self, ab, her, xau):
        return _settle_grid(
            [epoch for epoch, _ in ab],
            [close for _, close in ab],
            [epoch for epoch, _ in her],
            [close for _, close in her],
            [epoch for epoch, _ in xau],
            [close for _, close in xau],
        )

    def _run_settle(self, ab, her, xau, now):
        with tempfile.TemporaryDirectory() as directory:
            store = ShadowLedgerStore(Path(directory) / "ledger.sqlite3")
            try:
                _seed_cycle(store, origin=self.ORIGIN, target=self.TARGET)
                counts = settle_matured_outcomes(
                    store, self._grid_pairs(ab, her, xau), now_epoch=now
                )
                outcomes = store.fetch_outcomes()
                score_count = store.count_row("shadow_scores")
            finally:
                store.close()
        return counts, outcomes[0], score_count

    def test_pending_never_uses_pre_target_bars(self) -> None:
        ab = [(self.TARGET - 1200, 110_000_000.0), (self.TARGET - 300, 110_100_000.0)]
        her = [(self.TARGET - 300, 110_000_000.0)]
        xau = [(self.ORIGIN, 4400.0), (self.TARGET, 4410.0)]
        counts, outcome, score_count = self._run_settle(ab, her, xau, self.TARGET)
        self.assertEqual(outcome["status"], "PENDING")
        self.assertIsNone(outcome["signed_lag_sec"])
        self.assertEqual(score_count, 0)
        self.assertEqual(counts["still_pending"], 1)

    def test_exact_zero_lag_and_scores(self) -> None:
        ab = [
            (self.TARGET - 300, 110_000_000.0),
            (self.TARGET, 110_400_000.0),
            (self.TARGET + 300, 110_600_000.0),
        ]
        her = [
            (self.TARGET - 300, 110_000_000.0),
            (self.TARGET, 110_200_000.0),
        ]
        xau = [
            (self.ORIGIN, 4400.0),
            (self.TARGET - 300, 4405.0),
            (self.TARGET, 4410.0),
        ]
        counts, outcome, score_count = self._run_settle(ab, her, xau, self.TARGET)
        self.assertEqual(outcome["status"], "EXACT")
        self.assertEqual(outcome["signed_lag_sec"], 0)
        self.assertEqual(outcome["matched_abshodeh_close_epoch"], self.TARGET)
        self.assertAlmostEqual(
            outcome["realized_r_a_bps"],
            outcome["realized_r_x_bps"]
            + outcome["realized_r_h_bps"]
            + outcome["realized_delta_b_bps"],
            places=8,
        )
        self.assertIn(outcome["realized_class"], {"UP", "RANGE", "DOWN"})
        self.assertEqual(score_count, 1)
        self.assertEqual(counts["settled_exact"], 1)

    def test_late_excluded_signed_lag_records_no_scores(self) -> None:
        ab = [(self.TARGET - 300, 110_000_000.0), (self.TARGET + 300, 110_400_000.0)]
        her = [(self.TARGET, 110_200_000.0)]
        xau = [(self.ORIGIN, 4400.0), (self.TARGET, 4410.0)]
        counts, outcome, score_count = self._run_settle(
            ab, her, xau, self.TARGET + 300
        )
        self.assertEqual(outcome["status"], "LATE_EXCLUDED")
        self.assertEqual(outcome["signed_lag_sec"], 300)
        self.assertEqual(score_count, 0)
        self.assertEqual(counts["settled_late_excluded"], 1)

    def test_missing_when_first_bar_exceeds_tolerance(self) -> None:
        ab = [(self.TARGET - 300, 110_000_000.0), (self.TARGET + 900, 110_400_000.0)]
        her = [(self.TARGET, 110_200_000.0)]
        xau = [(self.ORIGIN, 4400.0), (self.TARGET, 4410.0)]
        counts, outcome, score_count = self._run_settle(
            ab, her, xau, self.TARGET + 700
        )
        self.assertEqual(outcome["status"], "MISSING")
        self.assertIsNone(outcome["signed_lag_sec"])
        self.assertEqual(score_count, 0)
        self.assertEqual(counts["settled_missing"], 1)

    def test_exact_abshodeh_with_delayed_herat_stays_pending_then_settles_exact(self) -> None:
        ab = [(self.TARGET - 300, 110_000_000.0), (self.TARGET, 110_400_000.0), (self.TARGET + 300, 110_500_000.0)]
        her_incomplete = [(self.TARGET - 300, 110_000_000.0)]
        her_complete = [(self.TARGET - 300, 110_000_000.0), (self.TARGET, 110_200_000.0)]
        xau = [(self.ORIGIN, 4400.0), (self.TARGET, 4410.0)]
        with tempfile.TemporaryDirectory() as directory:
            store = ShadowLedgerStore(Path(directory) / "ledger.sqlite3")
            try:
                _seed_cycle(store, origin=self.ORIGIN, target=self.TARGET)
                c1 = settle_matured_outcomes(
                    store,
                    self._grid_pairs(ab, her_incomplete, xau),
                    now_epoch=self.TARGET + 300,
                )
                self.assertEqual(store.fetch_outcomes()[0]["status"], "PENDING")
                self.assertEqual(c1["still_pending"], 1)
                c2 = settle_matured_outcomes(
                    store,
                    self._grid_pairs(ab, her_complete, xau),
                    now_epoch=self.TARGET + 400,
                )
                self.assertEqual(store.fetch_outcomes()[0]["status"], "EXACT")
                self.assertEqual(c2["settled_exact"], 1)
            finally:
                store.close()

    def test_resettling_settled_rows_never_mutates(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            store = ShadowLedgerStore(Path(directory) / "ledger.sqlite3")
            try:
                _seed_cycle(store, origin=self.ORIGIN, target=self.TARGET)
                ab = [
                    (self.TARGET - 300, 110_000_000.0),
                    (self.TARGET, 110_400_000.0),
                ]
                her = [
                    (self.TARGET - 300, 110_000_000.0),
                    (self.TARGET, 110_200_000.0),
                ]
                xau = [(self.ORIGIN, 4400.0), (self.TARGET, 4410.0)]
                settle_matured_outcomes(
                    store, self._grid_pairs(ab, her, xau), now_epoch=self.TARGET
                )
                outcome_before = store.fetch_outcomes()[0]
                scores_before = store.fetch_scores("EXACT")
                self.assertEqual(outcome_before["status"], "EXACT")
                self.assertTrue(scores_before)
                mutated_ab = [
                    (self.TARGET - 300, 110_000_000.0),
                    (self.TARGET, 111_900_000.0),
                ]
                settle_matured_outcomes(
                    store,
                    self._grid_pairs(mutated_ab, her, xau),
                    now_epoch=self.TARGET + 900,
                )
                outcome_after = store.fetch_outcomes()[0]
                scores_after = store.fetch_scores("EXACT")
                self.assertEqual(outcome_after, outcome_before)
                self.assertEqual(scores_after, scores_before)
            finally:
                store.close()

# ---------------------------------------------------------------------------
# 5) Causality break-test: zero future leakage
# ---------------------------------------------------------------------------
class CausalityBreakTests(unittest.TestCase):
    def test_future_bars_and_offers_never_move_v32(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            paths = _prepare_paths(root)
            kwargs = dict(
                bundle_dir=_staging_bundle_dir(),
                shadow_dir=root / "shadow_causal",
                ohlcv_db=paths["grid"],
                news_db=paths["news"],
                macro_db=paths["macro"],
                offers_tail=paths["offers"],
                v31_ledger_db=paths["v31"],
                now_epoch=LIVE_ORIGIN,
                origin_epoch=LIVE_ORIGIN,
                dry_run=True,
            )
            before = run_shadow_tick(**kwargs)
            connection = sqlite3.connect(str(paths["grid"]))
            connection.execute(
                "UPDATE rollup_bars SET close = close + 50000.0, "
                "high = high + 50000.0, low = low + 50000.0 WHERE bar_epoch >= ?",
                (LIVE_ORIGIN,),
            )
            connection.commit()
            connection.close()
            import pandas as pd

            frame = pd.read_parquet(paths["offers"])
            extra = frame.iloc[:40].copy()
            extra["occurred_epoch"] = LIVE_ORIGIN + 60 + np.arange(len(extra)) * 30
            extra["available_epoch"] = extra["occurred_epoch"] + 5
            extra["persisted_epoch"] = extra["available_epoch"]
            extra["source_sequence"] = 90000 + np.arange(len(extra))
            extra["raw_price_toman"] = 9.9e11
            pd.concat([frame, extra], ignore_index=True).to_parquet(
                paths["offers"], index=False
            )
            after = run_shadow_tick(**kwargs)
            for horizon in (30, 60, 240):
                for model in ("V3.2",):
                    left = before["predictions"][horizon][model]
                    right = after["predictions"][horizon][model]
                    for key in ("raw_quantiles_bps", "policy_quantiles_bps"):
                        for quantile in left[key]:
                            self.assertEqual(
                                float(left[key][quantile]),
                                float(right[key][quantile]),
                                f"{model}/{horizon}/{key}/{quantile} leaked",
                            )
                    for key in (
                        "raw_sigma_bps",
                        "policy_sigma_bps",
                        "raw_pred_toman",
                        "policy_pred_toman",
                    ):
                        self.assertEqual(float(left[key]), float(right[key]))
                self.assertEqual(
                    before["desk_centers"][horizon], after["desk_centers"][horizon]
                )


# ---------------------------------------------------------------------------
# 6) Dry run never writes and never mutates a source archive
# ---------------------------------------------------------------------------
class DryRunReadOnlyTests(unittest.TestCase):
    @staticmethod
    def _sha256(path: Path) -> str:
        digest = hashlib.sha256()
        with open(path, "rb") as handle:
            for chunk in iter(lambda: handle.read(1 << 20), b""):
                digest.update(chunk)
        return digest.hexdigest()

    def test_dry_run_creates_nothing_and_keeps_sources_identical(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            paths = _prepare_paths(root)
            shadow = root / "shadow_dry"
            guarded = [paths["grid"], paths["news"], paths["macro"], paths["v31"]]
            before = {str(path): self._sha256(path) for path in guarded}
            result = run_shadow_tick(
                bundle_dir=_staging_bundle_dir(),
                shadow_dir=shadow,
                ohlcv_db=paths["grid"],
                news_db=paths["news"],
                macro_db=paths["macro"],
                offers_tail=paths["offers"],
                v31_ledger_db=paths["v31"],
                now_epoch=LIVE_ORIGIN,
                origin_epoch=LIVE_ORIGIN,
                dry_run=True,
            )
            self.assertEqual(result["market_status"], "OPEN")
            self.assertFalse(shadow.exists())
            after = {str(path): self._sha256(path) for path in guarded}
            self.assertEqual(before, after)

# ---------------------------------------------------------------------------
# 7) Evidence export is a valid LiveEvidenceBundle and fails closed
# ---------------------------------------------------------------------------
class ExportEvidenceTests(unittest.TestCase):
    def test_export_valid_bundle_and_blocked_release_gate(self) -> None:
        from core.market_intelligence.pod_v32_training.shadow_runner import (
            export_live_evidence_bundle,
        )

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            paths = _prepare_paths(root)
            shadow = root / "shadow_export"
            common = dict(
                bundle_dir=_staging_bundle_dir(),
                shadow_dir=shadow,
                ohlcv_db=paths["grid"],
                news_db=paths["news"],
                macro_db=paths["macro"],
                offers_tail=paths["offers"],
                v31_ledger_db=paths["v31"],
            )
            run_shadow_tick(
                **common, now_epoch=LIVE_ORIGIN, origin_epoch=LIVE_ORIGIN
            )
            pending_export = root / "pending_evidence.json"
            with self.assertRaises(ValueError):
                export_live_evidence_bundle(
                    shadow, _staging_bundle_dir(), pending_export
                )
            self.assertFalse(pending_export.exists())
            settled = run_shadow_tick(
                **common,
                now_epoch=LIVE_ORIGIN + 6 * 3600,
                settle_only=True,
            )
            self.assertEqual(settled["settlement"]["settled_exact"], 3)
            output = root / "live_evidence.json"
            summary = export_live_evidence_bundle(
                shadow, _staging_bundle_dir(), output
            )
            self.assertTrue(output.exists())
            payload = json.loads(output.read_text(encoding="utf-8"))
            reloaded = LiveEvidenceBundle.from_dict(payload)
            self.assertTrue(reloaded.is_live_shadow_soak)
            self.assertFalse(reloaded.owner_promotion_authorized)
            self.assertEqual(
                set(reloaded.comparator_anchors_by_name),
                set(REQUIRED_COMPARATOR_NAMES),
            )
            self.assertEqual(len(reloaded.candidate_anchors), 3)
            self.assertEqual(
                sorted({anchor.horizon_minutes for anchor in reloaded.candidate_anchors}),
                [30, 60, 240],
            )
            self.assertEqual(
                summary["live_shadow_soak_sessions"],
                reloaded.live_shadow_soak_sessions,
            )
            verdict = evaluate_release_gate_from_path(output)
            self.assertEqual(verdict.status, "RELEASE_BLOCKED")
            self.assertFalse(verdict.passed)
            self.assertIn("INSUFFICIENT_LIVE_SOAK_SESSIONS", verdict.violations)
            self.assertIn("OWNER_PROMOTION_NOT_AUTHORIZED", verdict.violations)


class ProspectiveIntegrityRegressionTests(unittest.TestCase):
    """``P0-08``/``P0-09``/``P0-10`` regressions."""

    ORIGIN = 1796825000

    @staticmethod
    def _build_v31_production_ledger(
        path: Path,
        *,
        origin: int,
        origin_px: float,
        target_shift: int = 0,
    ) -> Path:
        connection = sqlite3.connect(str(path))
        connection.execute(
            "CREATE TABLE eval_ticks (tick_epoch INTEGER NOT NULL, "
            "origin_bar_epoch INTEGER NOT NULL, horizon TEXT NOT NULL, "
            "target_epoch INTEGER NOT NULL, origin_abshodeh_toman REAL NOT NULL)"
        )
        connection.execute(
            "CREATE TABLE eval_branch_predictions (tick_epoch INTEGER, "
            "branch_id TEXT, horizon TEXT, p10_bps REAL, p50_bps REAL, "
            "p90_bps REAL, prob_up REAL, prob_range REAL, prob_down REAL, "
            "decision_state TEXT, abstain_reason TEXT)"
        )
        levels = {
            "30m": (-20.0, 3.0, 26.0),
            "60m": (-35.0, 7.0, 50.0),
            "240m": (-80.0, 12.0, 110.0),
        }
        probs = {
            "30m": (0.61, 0.27, 0.12),
            "60m": (0.52, 0.33, 0.15),
            "240m": (0.44, 0.31, 0.25),
        }
        tick_epoch = int(origin) + 272
        for horizon, label_minutes in (("30m", 30), ("60m", 60), ("240m", 240)):
            connection.execute(
                "INSERT INTO eval_ticks VALUES (?, ?, ?, ?, ?)",
                (
                    tick_epoch,
                    int(origin),
                    horizon,
                    int(origin) + label_minutes * 60 + int(target_shift),
                    float(origin_px),
                ),
            )
            p10, p50, p90 = levels[horizon]
            up, mid, down = probs[horizon]
            connection.execute(
                "INSERT INTO eval_branch_predictions VALUES "
                "(?, 'quant_core_4a', ?, ?, ?, ?, ?, ?, ?, 'ACTIVE', '')",
                (tick_epoch, horizon, p10, p50, p90, up, mid, down),
            )
        connection.commit()
        connection.close()
        return path

    def test_v31_live_match_requires_production_schema_identity(self) -> None:
        from core.market_intelligence.pod_v32_training.shadow_runner import (
            _load_v31_live_match,
        )

        origin_px = 110_000_000.0
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            ledger = self._build_v31_production_ledger(
                root / "v31_full.sqlite3", origin=self.ORIGIN, origin_px=origin_px
            )
            # ``P0-08``: tick_epoch == origin_bar_epoch + 272 still pairs by the
            # authoritative origin bar, not by the tick clock.
            matches = _load_v31_live_match(
                ledger, self.ORIGIN, origin_abshodeh_toman=origin_px
            )
            self.assertEqual(sorted(matches), [30, 60, 240])
            self.assertEqual(matches[30]["prob_up"], 0.61)
            self.assertEqual(matches[30]["prob_range"], 0.27)
            self.assertEqual(matches[30]["prob_down"], 0.12)
            self.assertEqual(matches[60]["p50_bps"], 7.0)
            self.assertEqual(matches[240]["p50_bps"], 12.0)

            wrong_px = self._build_v31_production_ledger(
                root / "v31_wrong_px.sqlite3",
                origin=self.ORIGIN,
                origin_px=origin_px + 50_000.0,
            )
            self.assertEqual(
                _load_v31_live_match(
                    wrong_px, self.ORIGIN, origin_abshodeh_toman=origin_px
                ),
                {},
            )
            wrong_target = self._build_v31_production_ledger(
                root / "v31_wrong_target.sqlite3",
                origin=self.ORIGIN,
                origin_px=origin_px,
                target_shift=60,
            )
            self.assertEqual(
                _load_v31_live_match(
                    wrong_target, self.ORIGIN, origin_abshodeh_toman=origin_px
                ),
                {},
            )

    def test_classify_run_mode_rejects_future_and_stale_origins(self) -> None:
        from core.market_intelligence.pod_v32_training.shadow_runner import (
            classify_run_mode,
        )

        origin = self.ORIGIN
        self.assertEqual(classify_run_mode(origin, origin), "PROSPECTIVE")
        self.assertEqual(classify_run_mode(origin, origin + 1799), "PROSPECTIVE")
        self.assertEqual(classify_run_mode(origin, origin + 1800), "REPLAY")
        self.assertEqual(classify_run_mode(origin, origin - 1), "REPLAY")
        # ``P0-09``: a forged future origin must never look prospective.
        self.assertEqual(classify_run_mode(origin + 3600, origin), "REPLAY")

    @staticmethod
    def _soak_store(root: Path, *, mixed: bool):
        from core.market_intelligence.pod_v32_training.shadow_runner import (
            COMPARATOR_MODEL_NAMES,
            ShadowLedgerStore,
        )

        store = ShadowLedgerStore(root / "v32_shadow_ledger.sqlite3")
        models = ("V3.2", *COMPARATOR_MODEL_NAMES)
        cycles = (
            (ProspectiveIntegrityRegressionTests.ORIGIN, "S-A", "PROSPECTIVE", "sha-a"),
            (ProspectiveIntegrityRegressionTests.ORIGIN + 86400, "S-B", "PROSPECTIVE", "sha-b" if mixed else "sha-a"),
            # Replayed history must never inflate prospective readiness.
            (ProspectiveIntegrityRegressionTests.ORIGIN + 2 * 86400, "S-REPLAY", "REPLAY", "sha-a"),
        )
        for origin, session, run_mode, bundle_sha in cycles:
            store._conn.execute(
                "INSERT INTO shadow_cycles VALUES (" + ",".join(["?"] * 23) + ")",
                (
                    origin,
                    origin,
                    session,
                    "OPEN",
                    run_mode,
                    "bundle-v32",
                    bundle_sha,
                    "git-sha",
                    110_000_000.0,
                    110_000_000.0,
                    4400.0,
                    110_000_000.0,
                    10.0,
                    1,
                    "CALM_RANGE",
                    12,
                    8.0,
                    22.0,
                    210.0,
                    0.0,
                    0.0,
                    0,
                    "{}",
                ),
            )
            for horizon in (30, 60, 240):
                target = origin + horizon * 60
                store._conn.execute(
                    "INSERT INTO shadow_outcomes (origin_close_epoch, horizon_minutes, "
                    "target_close_epoch, tehran_session_id, status, settled_wall_epoch, "
                    "actual_abshodeh_toman, realized_r_a_bps, realized_r_x_bps, "
                    "realized_r_h_bps, realized_delta_b_bps, realized_class) "
                    "VALUES (?, ?, ?, ?, 'EXACT', ?, ?, ?, ?, ?, ?, 'UP')",
                    (origin, horizon, target, session, target, 110_000_000.0, 20.0, 10.0, 5.0, 5.0),
                )
                for model in models:
                    store._conn.execute(
                        "INSERT INTO shadow_predictions VALUES (?, ?, ?, ?, ?, 'XAU_OPEN', 1, "
                        "-25.0, -8.0, 0.0, 6.0, 20.0, 12.0, 110_000_000.0, "
                        "0.55, 0.30, 0.15, -25.0, -8.0, 0.0, 6.0, 20.0, 12.0, "
                        "110_000_000.0, 0.55, 0.30, 0.15, 'stage1', 0.0, 0.0, 0.0, "
                        "'[]', '{}')",
                        (origin, horizon, model, target, session),
                    )
                    store._conn.execute(
                        "INSERT INTO shadow_scores VALUES (?, ?, ?, ?, ?, 100.0, 100.0, "
                        "40.0, 40.0, 25.0, 25.0, 1, 1, 0.1, 0.1)",
                        (origin, horizon, model, session, target),
                    )
        store._conn.commit()
        return store

    def test_build_soak_status_ignores_replay_and_blocks_mixed_hashes(self) -> None:
        from core.market_intelligence.pod_v32_training.shadow_runner import (
            build_soak_status,
        )

        with tempfile.TemporaryDirectory() as directory:
            unmixed = self._soak_store(Path(directory) / "unmixed", mixed=False)
            try:
                status = build_soak_status(unmixed, target_sessions=2)
            finally:
                unmixed.close()
            self.assertEqual(status["prospective_cycle_count"], 2)
            self.assertEqual(status["replay_cycle_count"], 1)
            self.assertEqual(
                status["independent_sessions_settled"], {"30": 2, "60": 2, "240": 2}
            )
            self.assertEqual(status["min_independent_sessions_settled"], 2)
            self.assertEqual(
                status["fully_paired_prospective_sessions_by_horizon"],
                {"30": 2, "60": 2, "240": 2},
            )
            self.assertEqual(status["fully_paired_prospective_anchor_count"], 6)
            self.assertFalse(status["mixed_bundle_hashes"])
            self.assertTrue(status["ready_for_release_gate"])

            mixed = self._soak_store(Path(directory) / "mixed", mixed=True)
            try:
                mixed_status = build_soak_status(mixed, target_sessions=2)
            finally:
                mixed.close()
            self.assertEqual(mixed_status["prospective_bundle_hashes"], ["sha-a", "sha-b"])
            self.assertTrue(mixed_status["mixed_bundle_hashes"])
            self.assertFalse(mixed_status["ready_for_release_gate"])
            # Replay cycles can never change the prospective session counts.
            self.assertEqual(mixed_status["min_independent_sessions_settled"], 2)

    def test_v325_prospective_spoof_per_horizon_soak_scores_v31_and_attribution(self) -> None:
        from core.market_intelligence.pod_v32_training.shadow_runner import (
            COMPARATOR_MODEL_NAMES,
            ShadowLedgerStore,
            _load_v31_live_match,
            build_soak_status,
            normalize_run_mode,
        )

        origin = self.ORIGIN
        with self.assertRaises(ValueError):
            normalize_run_mode("PROSPECTIVE", origin_close_epoch=origin, now_epoch=origin + 3600)

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            # Per-horizon soak at recorded_wall = origin + 1900 excludes 30m (1800)
            # while counting 60m (3600) and 240m (14400); missing V3.2 score blocks ready.
            store = ShadowLedgerStore(root / "horizon_soak.sqlite3")
            models = ("V3.2", *COMPARATOR_MODEL_NAMES)
            store._conn.execute(
                "INSERT INTO shadow_cycles VALUES (" + ",".join(["?"] * 23) + ")",
                (
                    origin,
                    origin + 1900,
                    "S-H",
                    "OPEN",
                    "PROSPECTIVE",
                    "bundle-v32",
                    "sha-h",
                    "git-sha",
                    110_000_000.0,
                    110_000_000.0,
                    4400.0,
                    110_000_000.0,
                    10.0,
                    1,
                    "CALM_RANGE",
                    12,
                    8.0,
                    22.0,
                    210.0,
                    0.0,
                    0.0,
                    0,
                    "{}",
                ),
            )
            for horizon in (30, 60, 240):
                target = origin + horizon * 60
                store._conn.execute(
                    "INSERT INTO shadow_outcomes (origin_close_epoch, horizon_minutes, "
                    "target_close_epoch, tehran_session_id, status, settled_wall_epoch, "
                    "actual_abshodeh_toman, realized_r_a_bps, realized_r_x_bps, "
                    "realized_r_h_bps, realized_delta_b_bps, realized_class) "
                    "VALUES (?, ?, ?, 'S-H', 'EXACT', ?, 110000000.0, 20.0, 10.0, 5.0, 5.0, 'UP')",
                    (origin, horizon, target, target),
                )
                for model in models:
                    store._conn.execute(
                        "INSERT INTO shadow_predictions VALUES (?, ?, ?, ?, 'S-H', 'XAU_OPEN', 1, "
                        "-25.0, -8.0, 0.0, 6.0, 20.0, 12.0, 110_000_000.0, "
                        "0.55, 0.30, 0.15, -25.0, -8.0, 0.0, 6.0, 20.0, 12.0, "
                        "110_000_000.0, 0.55, 0.30, 0.15, 'stage1', 0.0, 0.0, 0.0, "
                        "'[]', '{}')",
                        (origin, horizon, model, target),
                    )
                    if model == "V3.2" and horizon == 240:
                        continue
                    store._conn.execute(
                        "INSERT INTO shadow_scores VALUES (?, ?, ?, 'S-H', ?, 100.0, 100.0, "
                        "40.0, 40.0, 25.0, 25.0, 1, 1, 0.1, 0.1)",
                        (origin, horizon, model, target),
                    )
            store._conn.commit()
            try:
                st = build_soak_status(store, target_sessions=1)
            finally:
                store.close()
            self.assertNotIn("30", st["independent_sessions_settled"])
            self.assertEqual(st["independent_sessions_settled"].get("60"), 1)
            self.assertNotIn("240", st["independent_sessions_settled"])
            self.assertFalse(st["ready_for_release_gate"])
            self.assertTrue(st["pod_memory_diagnostics"]["advisory_only"])

            # Strict V3.1 schema: reject available=0, empty decision_state, future tick_epoch
            v31_path = root / "v31_strict.sqlite3"
            conn = sqlite3.connect(str(v31_path))
            conn.execute(
                "CREATE TABLE eval_ticks (tick_epoch INTEGER NOT NULL, "
                "origin_bar_epoch INTEGER NOT NULL, horizon TEXT NOT NULL, "
                "target_epoch INTEGER NOT NULL, origin_abshodeh_toman REAL NOT NULL)"
            )
            conn.execute(
                "CREATE TABLE eval_branch_predictions (tick_epoch INTEGER, "
                "branch_id TEXT, horizon TEXT, p10_bps REAL, p50_bps REAL, "
                "p90_bps REAL, prob_up REAL, prob_range REAL, prob_down REAL, "
                "decision_state TEXT, abstain_reason TEXT, available INTEGER)"
            )
            tick_ep = origin + 100
            for h_lbl, mins, avail, dstate in (
                ("30m", 30, 0, "ACTIVE"),
                ("60m", 60, 1, ""),
                ("240m", 240, 1, "ACTIVE"),
            ):
                conn.execute(
                    "INSERT INTO eval_ticks VALUES (?, ?, ?, ?, ?)",
                    (tick_ep, origin, h_lbl, origin + mins * 60, 110_000_000.0),
                )
                conn.execute(
                    "INSERT INTO eval_branch_predictions VALUES "
                    "(?, 'quant_core_4a', ?, -20.0, 0.0, 20.0, 0.3, 0.4, 0.3, ?, '', ?)",
                    (tick_ep, h_lbl, dstate, avail),
                )
            conn.commit()
            conn.close()
            # max_wall_epoch before tick_ep rejects even 240m; after tick_ep allows only 240m
            self.assertEqual(
                _load_v31_live_match(
                    v31_path, origin, origin_abshodeh_toman=110_000_000.0, max_wall_epoch=origin + 50
                ),
                {},
            )
            matched = _load_v31_live_match(
                v31_path, origin, origin_abshodeh_toman=110_000_000.0, max_wall_epoch=origin + 200
            )
            self.assertEqual(sorted(matched), [240])

            # run_shadow_tick writes attribution_toman into meta_json and v32_shadow_latest.json
            paths = _prepare_paths(root)
            shadow_attr = root / "shadow_attr"
            res = run_shadow_tick(
                bundle_dir=_staging_bundle_dir(),
                shadow_dir=shadow_attr,
                ohlcv_db=paths["grid"],
                news_db=paths["news"],
                macro_db=paths["macro"],
                offers_tail=paths["offers"],
                v31_ledger_db=paths["v31"],
                now_epoch=LIVE_ORIGIN,
                origin_epoch=LIVE_ORIGIN,
            )
            self.assertIn("attribution_toman_by_horizon", res)
            latest_doc = json.loads((shadow_attr / "v32_shadow_latest.json").read_text(encoding="utf-8"))
            self.assertIn("attribution_toman_by_horizon", latest_doc)
            check_store = ShadowLedgerStore(shadow_attr / "v32_shadow_ledger.sqlite3")
            try:
                v32_preds = [
                    p
                    for p in check_store.fetch_predictions(LIVE_ORIGIN, 60)
                    if p["model_name"] == "V3.2"
                ]
            finally:
                check_store.close()
            self.assertEqual(len(v32_preds), 1)
            meta = json.loads(v32_preds[0]["meta_json"])
            self.assertIn("attribution_toman", meta)
            self.assertEqual(
                set(meta["attribution_toman"]),
                {"xau_toman", "herat_toman", "bubble_toman", "offers_toman"},
            )


if __name__ == "__main__":
    unittest.main()
