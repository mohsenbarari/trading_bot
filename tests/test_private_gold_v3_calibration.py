"""Stage 2A: exact attribution, online self-calibration, weekly promotion gates.

Every fixture here is synthetic.  The *runtime* modules under test are strictly
stdlib-only, so this file is the only place that imports ``lightgbm``/``numpy``
(to prove the stdlib evaluator and its additive decomposition match the real
booster).
"""

from __future__ import annotations

from datetime import datetime, timezone
import json
import math
from pathlib import Path
import shutil
import sqlite3
import sys
import tempfile
import unittest

REPO_ROOT = Path(__file__).resolve().parents[1]
for _candidate in (
    str(REPO_ROOT),
    "/usr/lib/python3/dist-packages",
    "/usr/local/lib/python3/dist-packages",
):
    if Path(_candidate).is_dir() and _candidate not in sys.path:
        sys.path.append(_candidate)

import lightgbm as lgb  # noqa: E402
import numpy as np  # noqa: E402

from core.market_intelligence.private_gold_factor_features import (  # noqa: E402
    FULL_FEATURE_NAMES,
    CausalBarDataset,
)
from core.market_intelligence.private_gold_live_intelligence import (  # noqa: E402
    BUNDLE_SCHEMA,
    FEATURE_LABELS_FA,
    LivePrivateGoldIntelligenceEngine,
    LivePrivateGoldIntelligencePublisher,
    PrivateGoldIntelligenceBundle,
    StdlibLightGbmBooster,
    top_feature_drivers,
)
from core.market_intelligence.private_gold_online_calibration import (  # noqa: E402
    CALIBRATION_HORIZONS,
    LEDGER_TABLE,
    MAX_BIAS_CLAMP_BPS,
    MIN_CALIBRATION_SAMPLES,
    PrivateGoldOnlineCalibrator,
)
from scripts.promote_private_gold_intelligence_bundle import (  # noqa: E402
    PromotionRefused,
)
from scripts.recalibrate_private_gold_weekly import (  # noqa: E402
    CHALLENGER_PREFIX,
    STATUS_PROMOTED,
    STATUS_REJECTED,
    evaluate_challenger_gate,
    run_weekly_recalibration,
)
from tests.test_private_gold_live_intelligence import (  # noqa: E402
    BASE_MOMENT,
    _populate_market_store,
    _write_bundle,
)


BAR_SECONDS = 300
BASE_EPOCH = 1_800_000_000
BASE_PRICE_TOMAN = 114_000_000.0
BAR_STEP_BPS = 12.0  # every 5m bar, so a 15m return is 36 bps
FIFTEEN_MINUTE_DRIFT_BPS = 18.0

MINIMAL_BOOSTER_TEXT = """tree
version=v4
num_class=1
num_tree_per_iteration=1
max_feature_idx=0
feature_names=feature_0

Tree=0
num_leaves=1
leaf_value=0.5
"""


def _synthetic_dataset(bars: int = 30) -> CausalBarDataset:
    """A monotone, drift-free price path with a wobbling channel basis."""

    epochs = [BASE_EPOCH + index * BAR_SECONDS for index in range(bars)]
    prices = [
        BASE_PRICE_TOMAN * math.exp(BAR_STEP_BPS * index / 10_000.0)
        for index in range(bars)
    ]
    basis = [40.0 + float(index % 3) for index in range(bars)]
    return CausalBarDataset(
        bar_seconds=BAR_SECONDS,
        bar_end_epoch=tuple(epochs),
        bar_price_toman=tuple(prices),
        parity_price_toman=tuple(price * 0.9 for price in prices),
        xau_eff_usd=tuple(4_000.0 + index for index in range(bars)),
        fx_eff_toman=tuple(118_000.0 for _ in range(bars)),
        target_basis_bps=tuple(basis),
        target_basis_toman=tuple(
            price * value / 10_000.0 for price, value in zip(prices, basis)
        ),
        target_fwd_basis_change_15m_bps=tuple(0.0 for _ in range(bars)),
        eligible_offer_count=tuple(6 for _ in range(bars)),
        features={},
    )


def _slice_dataset(dataset: CausalBarDataset, end: int) -> CausalBarDataset:
    """Bars ``0..end`` inclusive, preserving every column."""

    limit = end + 1
    return CausalBarDataset(
        bar_seconds=dataset.bar_seconds,
        bar_end_epoch=dataset.bar_end_epoch[:limit],
        bar_price_toman=dataset.bar_price_toman[:limit],
        parity_price_toman=dataset.parity_price_toman[:limit],
        xau_eff_usd=dataset.xau_eff_usd[:limit],
        fx_eff_toman=dataset.fx_eff_toman[:limit],
        target_basis_bps=dataset.target_basis_bps[:limit],
        target_basis_toman=dataset.target_basis_toman[:limit],
        target_fwd_basis_change_15m_bps=dataset.target_fwd_basis_change_15m_bps[:limit],
        eligible_offer_count=dataset.eligible_offer_count[:limit],
        features={},
    )


def _fit_booster(
    path: Path,
    *,
    features: int,
    rows: int = 240,
    n_estimators: int = 6,
    num_leaves: int = 9,
    seed: int = 11,
) -> None:
    """Train a real multi-tree booster and save LightGBM's text format."""

    rng = np.random.default_rng(seed)
    matrix = rng.normal(size=(rows, features))
    matrix[::17, 0] = np.nan
    matrix[::23, 2] = np.nan
    safe = np.nan_to_num(matrix, nan=0.0, posinf=0.0, neginf=0.0)
    labels = 2.0 * safe[:, 0] - 1.5 * safe[:, 1] + 0.4 * safe[:, 2]
    model = lgb.LGBMRegressor(
        n_estimators=n_estimators,
        num_leaves=num_leaves,
        min_child_samples=4,
        random_state=seed,
        verbose=-1,
    )
    model.fit(matrix, labels)
    model.booster_.save_model(str(path))


def _research_report(
    *,
    mae_bps: float,
    ar1_mae_bps: float = 60.0,
    beats_ar1: bool = True,
    feature_version: str = "private-gold-factor-v2",
    ic_spearman: float = 0.21,
) -> dict:
    """A minimal report that satisfies the promotion validator."""

    return {
        "report_version": "private-gold-factor-model-v2",
        "feature_version": feature_version,
        "reference_price_toman": BASE_PRICE_TOMAN,
        "dataset": {"bars": 1_500, "first_bar_epoch": 1, "last_bar_epoch": 2},
        "evaluation": {
            "models": {
                "model_b_nowcast_lgbm": {"test": {"mae_bps": mae_bps}},
                "baseline_ar1_lag5m": {"test": {"mae_bps": ar1_mae_bps}},
            }
        },
        "model_c_forecast_15m": {"ic_spearman": ic_spearman, "mae_bps": 90.0},
        "submarket_spread_models": {
            "submarkets": {
                "PAPER_NORMAL_TODAY": {
                    "model": "lightgbm_huber_submarket_spread",
                    "mae_bps": 12.0,
                    "mae_toman": 120_000.0,
                    "median_spread_bps": 10.0,
                }
            }
        },
        "summary": {
            "model_b_beats_ar1": beats_ar1,
            "top_family": "MICRO_PULSE_AND_IGNITION",
        },
    }


def _challenger_trainer(payload: dict):
    """A trainer stub that writes a valid Challenger research directory."""

    def trainer(staging_dir: Path) -> dict:
        staging_dir.mkdir(parents=True, exist_ok=True)
        (staging_dir / "factor_discovery_report.json").write_text(
            json.dumps(payload, ensure_ascii=False), encoding="utf-8"
        )
        (staging_dir / "model_b_nowcast.txt").write_text(
            MINIMAL_BOOSTER_TEXT, encoding="utf-8"
        )
        return dict(payload)

    return trainer


class ExactAttributionTests(unittest.TestCase):
    """The telescoping contribution walk must be exactly additive."""

    def setUp(self) -> None:
        self._root = Path(
            tempfile.mkdtemp(prefix=".gold-attribution-", dir=str(REPO_ROOT))
        )

    def tearDown(self) -> None:
        shutil.rmtree(self._root, ignore_errors=True)

    def test_multi_tree_contributions_sum_to_prediction_across_40_rows(self) -> None:
        model_path = self._root / "model.txt"
        _fit_booster(model_path, features=6)
        booster = StdlibLightGbmBooster.from_file(model_path)
        self.assertGreater(booster.tree_count, 1)

        rng = np.random.default_rng(97)
        rows = rng.normal(size=(40, 6))
        rows[::7, 1] = np.nan
        rows[::11, 3] = np.nan

        reference = lgb.Booster(model_file=str(model_path)).predict(rows)
        for index, row in enumerate(rows):
            features = [float(value) for value in row]
            prediction, base, contribs = booster.predict_with_contributions(
                features, 6
            )
            self.assertEqual(len(contribs), 6)
            self.assertLess(abs((base + math.fsum(contribs)) - prediction), 1e-9)
            self.assertAlmostEqual(prediction, float(reference[index]), places=9)
            self.assertAlmostEqual(
                prediction, booster.predict_row(features), places=12
            )

    def test_single_leaf_tree_reports_leaf_as_base_without_contributions(self) -> None:
        model_path = self._root / "leaf.txt"
        model_path.write_text(MINIMAL_BOOSTER_TEXT, encoding="utf-8")
        booster = StdlibLightGbmBooster.from_file(model_path)
        prediction, base, contribs = booster.predict_with_contributions([0.0], 1)
        self.assertAlmostEqual(prediction, 0.5)
        self.assertAlmostEqual(base, 0.5)
        self.assertEqual(contribs, [0.0])

    def test_every_full_feature_has_a_persian_operator_label(self) -> None:
        self.assertEqual(len(FULL_FEATURE_NAMES), 117)
        self.assertLessEqual(set(FULL_FEATURE_NAMES), set(FEATURE_LABELS_FA))
        for name in FULL_FEATURE_NAMES:
            label = FEATURE_LABELS_FA[name]
            self.assertTrue(label.strip())
            self.assertNotIn("_", label)

    def test_harmonic_sin_cos_pairs_merge_into_one_driver(self) -> None:
        names = (
            "jalali_dom_sin",
            "jalali_dom_cos",
            "tehran_tod_sin1",
            "tehran_tod_cos1",
            "xau_ret_60m_bps",
            "unexplained_channel_ignition_15m_bps",
        )
        contribs = (3.0, 2.0, -1.0, -1.0, -9.5, 0.01)
        drivers = top_feature_drivers(names, contribs, BASE_PRICE_TOMAN)

        labels = [driver["label_fa"] for driver in drivers]
        self.assertEqual(labels.count("چرخه هارمونیک روز ماه شمسی"), 1)
        self.assertEqual(labels.count("چرخه ساعتی شبانه‌روز تهران"), 1)
        # The 0.01 bps ignition contributes below the display threshold.
        self.assertNotIn("جهش خاموش کانال بدون حرکت اونس/هرات", labels)
        self.assertEqual(len(drivers), 3)

        harmonic = next(
            driver
            for driver in drivers
            if driver["label_fa"] == "چرخه هارمونیک روز ماه شمسی"
        )
        self.assertEqual(
            harmonic["features"], ["jalali_dom_sin", "jalali_dom_cos"]
        )
        self.assertAlmostEqual(harmonic["impact_bps"], 5.0)
        self.assertEqual(harmonic["direction"], "UP")
        self.assertEqual(
            harmonic["impact_toman"],
            int(round(BASE_PRICE_TOMAN * 5.0 / 10_000.0)),
        )
        self.assertEqual(harmonic["family"], "CALENDAR_JALALI")

        # Strongest absolute impact first, direction preserved.
        self.assertEqual(drivers[0]["label_fa"], "بازده ۱ساعته اونس جهانی")
        self.assertEqual(drivers[0]["impact_bps"], -9.5)
        self.assertEqual(drivers[0]["direction"], "DOWN")

    def test_driver_list_is_capped_at_the_requested_limit(self) -> None:
        names = tuple(FULL_FEATURE_NAMES[27:37])
        contribs = tuple(1.0 + index for index in range(10))
        drivers = top_feature_drivers(names, contribs, BASE_PRICE_TOMAN, limit=4)
        self.assertEqual(len(drivers), 4)
        self.assertAlmostEqual(drivers[0]["impact_bps"], 10.0)
        impacts = [abs(driver["impact_bps"]) for driver in drivers]
        self.assertEqual(impacts, sorted(impacts, reverse=True))

    def test_horizon_attribution_falls_back_to_the_basis_model(self) -> None:
        bundle_dir = self._root / "bundle"
        bundle_dir.mkdir(parents=True, exist_ok=True)
        models = {}
        for horizon in ("15m", "2h", "1d", "7d"):
            name = f"model_forecast_{horizon}"
            (bundle_dir / f"{name}.txt").write_text(
                MINIMAL_BOOSTER_TEXT, encoding="utf-8"
            )
            models[name] = f"{name}.txt"
        manifest = {
            "schema_version": BUNDLE_SCHEMA,
            "feature_version": "private-gold-factor-v2",
            "model_version": "private-gold-factor-model-v2",
            "model_b_uses_ar1_init_score": True,
            "full_feature_names": ["feature_0"],
            "horizons": ["15m", "2h", "1d", "7d"],
            "models": models,
        }
        (bundle_dir / "bundle_manifest.json").write_text(
            json.dumps(manifest), encoding="utf-8"
        )
        bundle = PrivateGoldIntelligenceBundle.from_directory(bundle_dir)
        source, prediction, contribs = bundle.horizon_price_return_contributions(
            "2h", {"feature_0": 1.0}
        )
        self.assertEqual(source, "model_forecast_2h")
        self.assertAlmostEqual(prediction, 0.5)
        self.assertEqual(contribs, [0.0])
        self.assertAlmostEqual(bundle.horizon_price_return_bps("2h", {}), 0.5)
        self.assertFalse(bundle.has_nowcast)
        self.assertEqual(bundle.nowcast_innovation_contributions({}), (0.0, 0.0, [0.0]))


class OnlineCalibrationTests(unittest.TestCase):
    """The ledger must reconcile causally and correct a systematic drift."""

    def setUp(self) -> None:
        self._root = Path(
            tempfile.mkdtemp(prefix=".gold-calibration-", dir=str(REPO_ROOT))
        )
        self._ledger_path = self._root / "private-gold-calibration.sqlite3"
        self._calibrator = PrivateGoldOnlineCalibrator(self._ledger_path)
        self._dataset = _synthetic_dataset(bars=30)

    def tearDown(self) -> None:
        self._calibrator.close()
        shutil.rmtree(self._root, ignore_errors=True)

    def _ledger_rows(self) -> list[sqlite3.Row]:
        connection = sqlite3.connect(self._ledger_path)
        connection.row_factory = sqlite3.Row
        try:
            return connection.execute(
                f"SELECT * FROM {LEDGER_TABLE} ORDER BY bar_end_epoch, horizon"
            ).fetchall()
        finally:
            connection.close()

    def test_ledger_uses_wal_and_the_documented_primary_key(self) -> None:
        connection = sqlite3.connect(self._ledger_path)
        try:
            mode = connection.execute("PRAGMA journal_mode").fetchone()[0]
            columns = {
                row[1]: row[2]
                for row in connection.execute(
                    f"PRAGMA table_info({LEDGER_TABLE})"
                ).fetchall()
            }
            indexes = [
                row[0]
                for row in connection.execute(
                    "SELECT name FROM sqlite_master WHERE type='index' "
                    f"AND tbl_name='{LEDGER_TABLE}'"
                ).fetchall()
            ]
        finally:
            connection.close()
        self.assertEqual(str(mode).lower(), "wal")
        for column in (
            "bar_end_epoch",
            "horizon",
            "recorded_at_epoch",
            "base_price_toman",
            "parity_price_toman",
            "observed_basis_bps",
            "raw_pred_bps",
            "raw_pred_basis_change_bps",
            "applied_bias_bps",
            "calibrated_pred_bps",
            "realized_bps",
            "residual_bps",
            "reconciled_at_epoch",
        ):
            self.assertIn(column, columns)
        self.assertEqual(columns["applied_bias_bps"], "REAL")
        self.assertTrue(any("maturity" in str(name) for name in indexes))

    def test_zero_lookahead_reconciliation_and_drift_correction(self) -> None:
        statuses: list[str] = []
        final_result: dict = {}
        realized_15m_bps = 3.0 * BAR_STEP_BPS
        maturity_by_horizon = {
            "nowcast": 300,
            "15m": 900,
            "2h": 7_200,
            "1d": 86_400,
            "7d": 604_800,
        }
        for index in range(len(self._dataset)):
            window = _slice_dataset(self._dataset, index)
            current_epoch = int(window.bar_end_epoch[-1])
            result = self._calibrator.reconcile_and_calibrate(
                window,
                nowcast_basis_bps=25.0,
                price_return_bps={
                    "15m": realized_15m_bps - FIFTEEN_MINUTE_DRIFT_BPS,
                    "2h": 24.0 * BAR_STEP_BPS - 10.0,
                    "1d": 60.0,
                    "7d": 90.0,
                },
                basis_change_bps={"15m": 1.5, "2h": 4.0, "1d": 8.0, "7d": 12.0},
                now=float(current_epoch + 1.0),
            )
            statuses.append(str(result["calibration"]["status"]))
            final_result = result
            for row in self._ledger_rows():
                if row["reconciled_at_epoch"] is None:
                    continue
                maturity = maturity_by_horizon[str(row["horizon"])]
                self.assertLessEqual(
                    int(row["bar_end_epoch"]) + maturity, current_epoch
                )
                self.assertIsNotNone(row["realized_bps"])
                self.assertAlmostEqual(
                    float(row["residual_bps"]),
                    float(row["realized_bps"]) - float(row["raw_pred_bps"]),
                    places=9,
                )

        summary = final_result["calibration"]["horizons"]
        bars = len(self._dataset)
        self.assertEqual(summary["15m"]["matured_samples"], bars - 3)
        self.assertEqual(summary["15m"]["pending_samples"], 3)
        self.assertEqual(summary["2h"]["matured_samples"], bars - 24)
        self.assertEqual(summary["nowcast"]["matured_samples"], bars - 1)
        self.assertEqual(summary["7d"]["matured_samples"], 0)
        self.assertEqual(summary["7d"]["pending_samples"], bars)

        # Warm-up is honest, then the status leaves it once samples mature.
        self.assertEqual(statuses[0], "WARMING_UP")
        self.assertIn("WARMING_UP", statuses[:5])
        self.assertNotEqual(statuses[-1], "WARMING_UP")
        self.assertEqual(statuses[-1], "DRIFT_CORRECTING")
        self.assertEqual(
            final_result["calibration"]["label_fa"],
            "در حال اصلاح انحراف لحظه‌ای بازار",
        )

        bias_15m = float(final_result["applied_bias_bps"]["15m"])
        self.assertGreater(bias_15m, 0.0)
        self.assertLessEqual(bias_15m, MAX_BIAS_CLAMP_BPS["15m"])
        self.assertAlmostEqual(
            bias_15m, summary["15m"]["applied_bias_bps"], places=2
        )

        # The correction must reduce the live 15m error against the +18 bps drift.
        raw_mae = summary["15m"]["live_raw_mae_bps"]
        calibrated_mae = summary["15m"]["live_mae_bps"]
        self.assertIsNotNone(raw_mae)
        self.assertIsNotNone(calibrated_mae)
        self.assertAlmostEqual(raw_mae, FIFTEEN_MINUTE_DRIFT_BPS, places=1)
        self.assertLess(calibrated_mae, raw_mae)
        self.assertEqual(summary["15m"]["live_directional_accuracy"], 1.0)
        self.assertGreater(
            float(final_result["calibrated_price_return_bps"]["15m"]), 18.0
        )
        self.assertEqual(
            final_result["raw_price_return_bps"]["15m"],
            realized_15m_bps - FIFTEEN_MINUTE_DRIFT_BPS,
        )

    def test_no_correction_before_the_minimum_sample_count(self) -> None:
        window = _slice_dataset(self._dataset, 4)
        result = self._calibrator.reconcile_and_calibrate(
            window,
            nowcast_basis_bps=30.0,
            price_return_bps={"15m": 20.0, "2h": 40.0, "1d": 60.0, "7d": 90.0},
            basis_change_bps={"15m": 1.0},
            now=float(window.bar_end_epoch[-1]),
        )
        self.assertEqual(result["calibration"]["status"], "WARMING_UP")
        self.assertEqual(result["applied_bias_bps"]["15m"], 0.0)
        self.assertEqual(result["calibrated_price_return_bps"]["15m"], 20.0)
        self.assertLess(
            result["calibration"]["horizons"]["15m"]["matured_samples"],
            MIN_CALIBRATION_SAMPLES["15m"],
        )

    def test_re_recording_a_matured_bar_keeps_its_residual(self) -> None:
        for index in range(4):
            self._calibrator.reconcile_and_calibrate(
                _slice_dataset(self._dataset, index),
                nowcast_basis_bps=25.0,
                price_return_bps={"15m": 20.0},
                now=float(self._dataset.bar_end_epoch[index] + 1.0),
            )
        matured = [
            row
            for row in self._ledger_rows()
            if row["horizon"] == "15m" and row["reconciled_at_epoch"] is not None
        ]
        self.assertEqual(len(matured), 1)
        residual = float(matured[0]["residual_bps"])

        # A stalled feed re-publishes the same, already matured bar: the matured
        # residual must survive the upsert instead of being cleared.
        self._calibrator.reconcile_and_calibrate(
            _slice_dataset(self._dataset, 0),
            nowcast_basis_bps=27.0,
            price_return_bps={"15m": 21.0},
            now=float(self._dataset.bar_end_epoch[3] + 2.0),
        )
        rows = [
            row
            for row in self._ledger_rows()
            if row["bar_end_epoch"] == int(self._dataset.bar_end_epoch[0])
            and row["horizon"] == "15m"
        ]
        self.assertEqual(len(rows), 1)
        self.assertIsNotNone(rows[0]["reconciled_at_epoch"])
        self.assertAlmostEqual(float(rows[0]["residual_bps"]), residual, places=9)
        self.assertEqual(float(rows[0]["raw_pred_bps"]), 21.0)

    def test_empty_dataset_is_a_noop(self) -> None:
        empty = CausalBarDataset(
            bar_seconds=BAR_SECONDS,
            bar_end_epoch=(),
            bar_price_toman=(),
            parity_price_toman=(),
            xau_eff_usd=(),
            fx_eff_toman=(),
            target_basis_bps=(),
            target_basis_toman=(),
            target_fwd_basis_change_15m_bps=(),
            eligible_offer_count=(),
            features={},
        )
        result = self._calibrator.reconcile_and_calibrate(empty, nowcast_basis_bps=20.0)
        self.assertEqual(result["calibration"]["status"], "WARMING_UP")
        self.assertEqual(self._ledger_rows(), [])
        self.assertEqual(set(result["applied_bias_bps"]), set(CALIBRATION_HORIZONS))


class ChampionChallengerGateTests(unittest.TestCase):
    """A degraded challenge must never replace the promoted Champion."""

    def setUp(self) -> None:
        self._root = Path(
            tempfile.mkdtemp(prefix=".gold-weekly-", dir=str(REPO_ROOT))
        )
        self._staging_root = self._root / "research"
        self._estimator_dir = self._root / "estimator" / "private-gold-intelligence"
        self._processor_dir = self._root / "processor" / "private-gold-intelligence"
        self._receipt_path = self._root / "research" / "weekly-receipt.json"
        self._champion_manifest = self._estimator_dir / "bundle_manifest.json"

    def tearDown(self) -> None:
        shutil.rmtree(self._root, ignore_errors=True)

    def _run(
        self,
        payload: dict,
        *,
        moment: datetime,
        skip_scrub: bool = True,
        keep: int = 3,
    ) -> dict:
        return run_weekly_recalibration(
            staging_root=self._staging_root,
            estimator_bundle_dir=self._estimator_dir,
            processor_bundle_dir=self._processor_dir,
            receipt_path=self._receipt_path,
            keep_challengers=keep,
            skip_scrub=skip_scrub,
            challenger_trainer=_challenger_trainer(payload),
            now=moment,
        )

    def test_gate_accepts_improvement_and_rejects_every_regression(self) -> None:
        champion = {
            "research": {"model_b_test_mae_bps": 20.0, "model_c_ic_spearman": 0.2}
        }
        better = evaluate_challenger_gate(_research_report(mae_bps=18.0), champion)
        self.assertEqual(better["status"], STATUS_PROMOTED)
        self.assertEqual(better["reasons"], [])
        self.assertEqual(better["champion_b_mae_bps"], 20.0)
        self.assertAlmostEqual(better["mae_regression_limit_bps"], 21.0)
        self.assertAlmostEqual(better["challenger_model_c_ic_spearman"], 0.21)

        # Within the 5% tolerance: still promotable.
        self.assertEqual(
            evaluate_challenger_gate(_research_report(mae_bps=20.9), champion)[
                "status"
            ],
            STATUS_PROMOTED,
        )

        degraded = evaluate_challenger_gate(_research_report(mae_bps=21.5), champion)
        self.assertEqual(degraded["status"], STATUS_REJECTED)
        self.assertTrue(
            any("exceeds the champion" in reason for reason in degraded["reasons"])
        )

        # Fails the hard requirement even though the MAE is better than Champion.
        no_edge = evaluate_challenger_gate(
            _research_report(mae_bps=10.0, beats_ar1=False), champion
        )
        self.assertEqual(no_edge["status"], STATUS_REJECTED)
        self.assertIn("summary.model_b_beats_ar1 must be true", no_edge["reasons"])

        wrong_version = evaluate_challenger_gate(
            _research_report(mae_bps=10.0, feature_version="private-gold-factor-v1"),
            champion,
        )
        self.assertEqual(wrong_version["status"], STATUS_REJECTED)

        worse_than_ar1 = evaluate_challenger_gate(
            _research_report(mae_bps=70.0, ar1_mae_bps=60.0), None
        )
        self.assertEqual(worse_than_ar1["status"], STATUS_REJECTED)
        self.assertIn(
            "challenger Model B MAE is worse than the AR(1) baseline",
            worse_than_ar1["reasons"],
        )

        # Without any Champion the relative gate is simply skipped.
        first_promotion = evaluate_challenger_gate(
            _research_report(mae_bps=30.0), None
        )
        self.assertEqual(first_promotion["status"], STATUS_PROMOTED)
        self.assertIsNone(first_promotion["champion_b_mae_bps"])

        # The Champion may also be supplied as a raw research report.
        report_champion = evaluate_challenger_gate(
            _research_report(mae_bps=19.0), _research_report(mae_bps=20.0)
        )
        self.assertEqual(report_champion["status"], STATUS_PROMOTED)
        self.assertEqual(report_champion["champion_b_mae_bps"], 20.0)

    def test_first_week_promotes_and_publishes_champion_metrics(self) -> None:
        summary = self._run(
            _research_report(mae_bps=20.0),
            moment=datetime(2026, 12, 1, 3, 0, tzinfo=timezone.utc),
        )
        self.assertEqual(summary["status"], STATUS_PROMOTED)
        self.assertEqual(summary["scrub"]["status"], "SKIPPED")
        self.assertEqual(summary["gate"]["status"], STATUS_PROMOTED)
        self.assertIsNone(summary["gate"]["champion_b_mae_bps"])
        self.assertTrue(self._champion_manifest.is_file())

        manifest = json.loads(self._champion_manifest.read_text(encoding="utf-8"))
        self.assertEqual(manifest["research"]["model_b_test_mae_bps"], 20.0)
        self.assertEqual(manifest["research"]["model_c_ic_spearman"], 0.21)
        self.assertIn("model_b_nowcast", manifest["models"])
        self.assertTrue(
            (self._processor_dir / "ingress-submarket-policy.json").is_file()
        )

        receipt = json.loads(self._receipt_path.read_text(encoding="utf-8"))
        self.assertEqual(receipt["status"], STATUS_PROMOTED)
        self.assertEqual(receipt["gate"]["challenger_b_mae_bps"], 20.0)
        self.assertTrue(Path(summary["staging_dir"]).is_dir())

    def test_rejected_challenger_leaves_the_champion_untouched(self) -> None:
        self._run(
            _research_report(mae_bps=20.0),
            moment=datetime(2026, 12, 1, 3, 0, tzinfo=timezone.utc),
        )
        champion_bytes = self._champion_manifest.read_bytes()
        policy_path = self._processor_dir / "ingress-submarket-policy.json"
        policy_bytes = policy_path.read_bytes()

        degraded = self._run(
            _research_report(mae_bps=25.0),
            moment=datetime(2026, 12, 8, 3, 0, tzinfo=timezone.utc),
        )
        self.assertEqual(degraded["status"], STATUS_REJECTED)
        self.assertEqual(degraded["gate"]["champion_b_mae_bps"], 20.0)
        self.assertEqual(self._champion_manifest.read_bytes(), champion_bytes)
        self.assertEqual(policy_path.read_bytes(), policy_bytes)
        receipt = json.loads(self._receipt_path.read_text(encoding="utf-8"))
        self.assertEqual(receipt["status"], STATUS_REJECTED)
        self.assertIsNone(receipt["promotion"])

        no_edge = self._run(
            _research_report(mae_bps=15.0, beats_ar1=False),
            moment=datetime(2026, 12, 15, 3, 0, tzinfo=timezone.utc),
        )
        self.assertEqual(no_edge["status"], STATUS_REJECTED)
        self.assertEqual(self._champion_manifest.read_bytes(), champion_bytes)

    def test_better_challenger_replaces_the_champion_and_prunes_old_staging(
        self,
    ) -> None:
        for offset in range(5):
            self._run(
                _research_report(mae_bps=20.0 - offset),
                moment=datetime(2026, 12, 1 + offset, 3, 0, tzinfo=timezone.utc),
                keep=3,
            )
        retained = sorted(
            path.name
            for path in self._staging_root.glob(f"{CHALLENGER_PREFIX}*")
            if path.is_dir()
        )
        self.assertEqual(len(retained), 3)
        self.assertIn("private-gold-challenger-20261205T030000Z", retained)

        manifest = json.loads(self._champion_manifest.read_text(encoding="utf-8"))
        self.assertEqual(manifest["research"]["model_b_test_mae_bps"], 16.0)

    def test_dry_run_never_promotes_or_writes_a_receipt(self) -> None:
        summary = run_weekly_recalibration(
            staging_root=self._staging_root,
            estimator_bundle_dir=self._estimator_dir,
            processor_bundle_dir=self._processor_dir,
            receipt_path=self._receipt_path,
            skip_scrub=True,
            dry_run=True,
            challenger_trainer=_challenger_trainer(_research_report(mae_bps=19.0)),
            now=datetime(2026, 12, 1, 3, 0, tzinfo=timezone.utc),
        )
        self.assertEqual(summary["status"], "DRY_RUN")
        self.assertFalse(self._champion_manifest.exists())
        self.assertFalse(self._receipt_path.exists())

    def test_live_model_root_is_refused_for_staging_and_receipt(self) -> None:
        live_root = "/srv/trading-bot/market-data/models"
        with self.assertRaises(PromotionRefused):
            self._run_into(live_root, self._receipt_path)
        with self.assertRaises(PromotionRefused):
            self._run_into(self._staging_root, f"{live_root}/receipt.json")
        self.assertFalse(self._champion_manifest.exists())

    def _run_into(self, staging_root: str | Path, receipt_path: str | Path) -> dict:
        return run_weekly_recalibration(
            staging_root=staging_root,
            estimator_bundle_dir=self._estimator_dir,
            processor_bundle_dir=self._processor_dir,
            receipt_path=receipt_path,
            skip_scrub=True,
            challenger_trainer=_challenger_trainer(_research_report(mae_bps=19.0)),
            now=datetime(2026, 12, 1, 3, 0, tzinfo=timezone.utc),
        )


class LiveDocumentAttributionTests(unittest.TestCase):
    """The published sidecar must explain every number in Persian."""

    def setUp(self) -> None:
        self._root = Path(
            tempfile.mkdtemp(prefix=".gold-live-attribution-", dir=str(REPO_ROOT))
        )
        self._database = self._root / "market-store.sqlite"
        self._connection = sqlite3.connect(self._database)
        self._connection.row_factory = sqlite3.Row
        self.rows, self.last_id = _populate_market_store(
            self._connection, end=BASE_MOMENT
        )
        self.bundle = PrivateGoldIntelligenceBundle.from_directory(
            _write_bundle(self._root / "bundle")
        )

    def tearDown(self) -> None:
        self._connection.close()
        shutil.rmtree(self._root, ignore_errors=True)

    def test_every_block_carries_drivers_and_the_calibration_ledger(self) -> None:
        ledger = self._root / "ledger" / "private-gold-calibration.sqlite3"
        calibrator = PrivateGoldOnlineCalibrator(ledger)
        try:
            engine = LivePrivateGoldIntelligenceEngine(
                self.bundle, self._connection, calibrator=calibrator
            )
            document = engine.evaluate(as_of_utc=BASE_MOMENT)
        finally:
            calibrator.close()

        fair = document["fair_value"]
        self.assertIn("top_drivers", fair)
        self.assertLessEqual(len(fair["top_drivers"]), 4)
        self.assertIn("calibration_bias_bps", fair)
        self.assertIn("raw_nowcast_basis_bps", fair)
        for driver in fair["top_drivers"]:
            self.assertEqual(
                set(driver),
                {
                    "label_fa",
                    "features",
                    "family",
                    "family_label_fa",
                    "impact_bps",
                    "impact_toman",
                    "direction",
                },
            )
            self.assertIn(driver["direction"], {"UP", "DOWN"})
            self.assertGreaterEqual(abs(driver["impact_bps"]), 0.05)
            self.assertIsInstance(driver["impact_toman"], int)

        for horizon in ("15m", "2h", "1d", "7d"):
            block = document["horizons"][horizon]
            self.assertEqual(
                block["attribution_model"], f"model_price_ret_{horizon}"
            )
            self.assertIn("top_drivers", block)
            self.assertLessEqual(len(block["top_drivers"]), 4)
            self.assertIn("raw_pred_price_return_bps", block)
            self.assertIn("calibration_bias_bps", block)
            self.assertAlmostEqual(
                block["pred_price_return_bps"],
                block["raw_pred_price_return_bps"]
                + block["calibration_bias_bps"],
                places=2,
            )
            labels = [driver["label_fa"] for driver in block["top_drivers"]]
            self.assertEqual(len(labels), len(set(labels)))

        calibration = document["calibration"]
        self.assertEqual(calibration["status"], "WARMING_UP")
        self.assertEqual(
            calibration["label_fa"],
            "در حال انباشت نمونه برای کالیبراسیون آنلاین",
        )
        self.assertEqual(set(calibration["horizons"]), set(CALIBRATION_HORIZONS))
        self.assertEqual(calibration["recorded_rows"], 5)

        connection = sqlite3.connect(ledger)
        try:
            recorded = connection.execute(
                f"SELECT COUNT(*) FROM {LEDGER_TABLE}"
            ).fetchone()[0]
        finally:
            connection.close()
        self.assertEqual(int(recorded), 5)

    def test_calibration_block_is_disabled_without_a_ledger(self) -> None:
        engine = LivePrivateGoldIntelligenceEngine(self.bundle, self._connection)
        document = engine.evaluate(as_of_utc=BASE_MOMENT)
        self.assertEqual(document["calibration"]["status"], "DISABLED")
        self.assertIn("top_drivers", document["fair_value"])
        self.assertIn("top_drivers", document["horizons"]["15m"])

    def test_publisher_wires_the_calibration_ledger_into_the_sidecar(self) -> None:
        sidecar = self._root / "sidecar" / "latest-private-gold-intelligence.json"
        ledger = self._root / "ledger" / "private-gold-calibration.sqlite3"
        publisher = LivePrivateGoldIntelligencePublisher(
            bundle_dir=self._root / "bundle",
            output_path=sidecar,
            market_store_path=self._database,
            min_interval_seconds=0.0,
            calibration_ledger_path=ledger,
        )
        try:
            status = publisher.refresh(as_of_utc=BASE_MOMENT, force=True)
        finally:
            publisher.close()
        self.assertEqual(status["status"], "OK")
        payload = json.loads(sidecar.read_text(encoding="utf-8"))
        self.assertEqual(payload["calibration"]["status"], "WARMING_UP")
        self.assertTrue(ledger.is_file())

        # A read-only caller (no ledger path) still publishes happily.
        plain = self._root / "sidecar" / "plain.json"
        fallback = LivePrivateGoldIntelligencePublisher(
            bundle_dir=self._root / "bundle",
            output_path=plain,
            market_store_path=self._database,
            min_interval_seconds=0.0,
        )
        try:
            fallback.refresh(as_of_utc=BASE_MOMENT, force=True)
        finally:
            fallback.close()
        plain_payload = json.loads(plain.read_text(encoding="utf-8"))
        self.assertEqual(plain_payload["calibration"]["status"], "DISABLED")


if __name__ == "__main__":  # pragma: no cover - manual execution
    unittest.main()
