"""Unit tests for the Phase-1 modular pod orchestrator.

Fast, synthetic, and fully isolated from production/shadow stores::

    /srv/trading-bot/market-data/bubble-lab-venv/bin/python \
        -m unittest tests/test_pod_orchestrator.py -v
"""

from __future__ import annotations

import json
import math
from pathlib import Path
import sqlite3
import tempfile
import time
import unittest

import numpy as np

from core.market_intelligence.pod_orchestrator import contracts as pc
from core.market_intelligence.pod_orchestrator import pods as podmod
from core.market_intelligence.pod_orchestrator.bus import (
    ScenarioLedgerStore,
    SignalBusStore,
)
from core.market_intelligence.pod_orchestrator.central_layer1 import (
    synthesize_central_layer1,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
ORCH_DIR = REPO_ROOT / "core" / "market_intelligence" / "pod_orchestrator"
SCRIPT_PATH = REPO_ROOT / "scripts" / "run_pod_orchestrator.py"
FORBIDDEN_TOKEN = "".join(["life", "time", "_", "sec", "onds"])
TICK = 1_796_000_100
ORIGIN_TOMAN = 100_000_000.0


def _signal(
    pod: str,
    horizon: str,
    bps: float,
    *,
    status: str = "OK",
    evidence: dict | None = None,
) -> pc.PodSignal:
    return pc.PodSignal(
        tick_epoch=TICK,
        pod_name=pod,
        horizon=horizon,
        status=status,
        direction=pc.direction_from_bps(bps),
        strength=min(abs(bps) / 25.0, 1.0),
        confidence=0.5,
        pred_bps=bps,
        pred_toman=ORIGIN_TOMAN * np.expm1(bps / 10_000.0),
        p10_bps=bps - 6.0,
        p50_bps=bps,
        p90_bps=bps + 6.0,
        regime="RANGE_COMPRESSED",
        source_bar_epoch=TICK - 300,
        freshness_sec=300,
        latency_ms=1.0,
        evidence=dict(evidence or {}),
    )


def _market_ctx() -> dict:
    return {
        "origin_abshodeh_toman": ORIGIN_TOMAN,
        "origin_parity_toman": ORIGIN_TOMAN,
        "anchor_price_toman": ORIGIN_TOMAN,
        "start_bubble_bps": 0.0,
        "origin_herat_toman": 300_000.0,
        "origin_xauusd": 3_700.0,
        "support_price_toman": ORIGIN_TOMAN * 0.995,
        "resistance_price_toman": ORIGIN_TOMAN * 1.005,
    }


def _healthy(pod: str) -> pc.PodHealth:
    return pc.PodHealth(pod_name=pod, status="OK", last_tick_epoch=TICK, last_ok_epoch=TICK)


def _write_shadow_ledger(path: Path, tick_epoch: int) -> None:
    connection = sqlite3.connect(str(path))
    connection.executescript(
        """
        CREATE TABLE shadow_predictions (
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
            top_active_patterns_json TEXT NOT NULL
        );
        """
    )
    bar_end = int(tick_epoch) - 300
    for horizon, minutes, bps in (("30m", 30, 12.0), ("60m", 60, 18.0), ("240m", 240, 26.0)):
        for model, scale in (
            ("regime_ensemble_v2", 1.0),
            ("lgbm_spreads_plus_patterns", 0.8),
            ("lgbm_quote_spreads", 0.7),
            ("granite_ttm_finetuned", 0.6),
            ("past_state", 0.5),
            ("offer_seq_hybrid", 0.9),
        ):
            connection.execute(
                "INSERT INTO shadow_predictions VALUES "
                "(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    bar_end,
                    horizon,
                    model,
                    "unit-test-bundle",
                    minutes,
                    15.0,
                    "2026-12-09T00:00:00+00:00",
                    bar_end,
                    1,
                    bar_end + minutes * 60,
                    0,
                    -4.0,
                    "NEGATIVE",
                    ORIGIN_TOMAN * 1.0004,
                    ORIGIN_TOMAN,
                    bps * scale,
                    -4.0 + bps * scale,
                    10.0,
                    0.4,
                    0.2,
                    0.25,
                    0.15,
                    0.05,
                    0.02,
                    "POSITIVE" if bps > 0 else "NEGATIVE",
                    "[]",
                ),
            )
    connection.execute(
        "INSERT INTO shadow_predictions VALUES "
        "(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            int(tick_epoch) + 300,
            "60m",
            "regime_ensemble_v2",
            "unit-test-bundle",
            60,
            15.0,
            "2026-12-09T00:00:00+00:00",
            int(tick_epoch) + 300,
            1,
            int(tick_epoch) + 3_900,
            0,
            -4.0,
            "NEGATIVE",
            ORIGIN_TOMAN * 1.0004,
            ORIGIN_TOMAN,
            999.0,
            995.0,
            10.0,
            0.4,
            0.2,
            0.25,
            0.15,
            0.05,
            0.02,
            "POSITIVE",
            "[]",
        ),
    )
    connection.commit()
    connection.close()


def _write_ta_snapshot(path: Path, tick_epoch: int) -> None:
    payload = {
        "bundle_id": "unit-test-ta",
        "generated_at_epoch": int(tick_epoch) - 300,
        "assets": {
            "XAUUSD|15m": {
                "asset": "XAUUSD",
                "timeframe": "15m",
                "timestamp": int(tick_epoch) - 900,
                "latest_close": 3700.0,
                "regime": "RANGE_COMPRESSED",
                "regime_fa": "رنج فشرده",
                "rsi_14": 51.5,
                "last_bos": -1.0,
                "last_choch": 1.0,
                "trend_state": 1,
                "tri_asset_alignment_score": 44.0,
                "support_zones": [
                    {"kind": "SUPPORT", "level": 3690.0, "touches": 2, "strength": 0.9, "distance_atr": 0.4}
                ],
                "resistance_zones": [
                    {"kind": "RESISTANCE", "level": 3710.0, "touches": 3, "strength": 1.2, "distance_atr": 0.3}
                ],
                "forecasts": {
                    "H4": {"ret_p50_bps": 6.0, "ret_p10_bps": -20.0, "ret_p90_bps": 30.0},
                    "H16": {"ret_p50_bps": -9.0, "ret_p10_bps": -40.0, "ret_p90_bps": 26.0},
                },
            },
            "XAUUSD|1h": {"asset": "XAUUSD", "timeframe": "1h", "latest_close": 3700.0, "regime": "BULL_CALM"},
            "ABSHODEH_PAPER_TOMORROW|1h": {
                "asset": "ABSHODEH_PAPER_TOMORROW",
                "timeframe": "1h",
                "latest_close": ORIGIN_TOMAN,
                "support_zones": [{"kind": "SUPPORT", "level": ORIGIN_TOMAN * 0.994, "touches": 3, "distance_atr": 1.0}],
                "resistance_zones": [{"kind": "RESISTANCE", "level": ORIGIN_TOMAN * 1.006, "touches": 2, "distance_atr": 1.1}],
            },
            "HERAT_PAPER_TOMORROW|1h": {"asset": "HERAT_PAPER_TOMORROW", "timeframe": "1h", "latest_close": 300_000.0},
            "HERAT_PAPER_TOMORROW|15m": {
                "asset": "HERAT_PAPER_TOMORROW",
                "timeframe": "15m",
                "timestamp": int(tick_epoch) - 900,
                "latest_close": 300_000.0,
                "regime": "RANGE_COMPRESSED",
                "forecasts": {"H4": {"ret_p50_bps": 4.0}, "H16": {"ret_p50_bps": -6.0}},
            },
        },
        "joint_latest": [
            {
                "horizon": "60m",
                "minutes": 60,
                "origin_epoch": int(tick_epoch) - 300,
                "target_epoch": int(tick_epoch) + 3_600,
                "crosses_overnight": False,
                "origin_abshodeh_toman": ORIGIN_TOMAN,
                "origin_parity_toman": ORIGIN_TOMAN * 1.0002,
                "start_bubble_bps": -2.0,
                "bubble_pred_change_bps": -8.0,
                "bubble_only_pred_toman": ORIGIN_TOMAN * 0.999,
                "joint_pred_toman": ORIGIN_TOMAN * 1.002,
                "joint_pred_ret_bps": 20.0,
                "ta_fx_bps": 3.0,
                "gated_bubble_delta_bps": -4.0,
                "herat_rule_bps": 2.5,
                "herat_ens_bps": 7.5,
                "herat_regime": "RANGE_COMPRESSED",
                "recent_break": False,
                "ta_tf": "15m",
                "ta_h": 4,
                "ta_bar_close_epoch": int(tick_epoch) - 900,
                "confluence_state": "ALIGNED",
                "risk_gate_status": "NORMAL",
                "combination_tag": "60m_intraday_joint_v2_meta",
            },
            {
                "horizon": "240m",
                "minutes": 240,
                "origin_epoch": int(tick_epoch) - 300,
                "target_epoch": int(tick_epoch) + 14_400,
                "crosses_overnight": True,
                "origin_abshodeh_toman": ORIGIN_TOMAN,
                "origin_parity_toman": ORIGIN_TOMAN * 1.0002,
                "start_bubble_bps": -2.0,
                "bubble_pred_change_bps": -14.0,
                "bubble_only_pred_toman": ORIGIN_TOMAN * 0.998,
                "joint_pred_toman": ORIGIN_TOMAN * 0.999,
                "joint_pred_ret_bps": -10.0,
                "ta_fx_bps": -5.0,
                "gated_bubble_delta_bps": -6.0,
                "herat_rule_bps": -3.0,
                "herat_ens_bps": -9.0,
                "herat_regime": "HIGH_VOL_BEAR",
                "recent_break": False,
                "ta_tf": "1h",
                "ta_h": 4,
                "ta_bar_close_epoch": int(tick_epoch) - 3_600,
                "confluence_state": "CONFLICTED",
                "risk_gate_status": "HIGH_VOL_CAUTION",
                "combination_tag": "240m_intraday_joint_v2_meta",
            },
        ],
    }
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")


def _write_offers_parquet(path: Path, tick_epoch: int) -> None:
    import pandas as pd

    rows = []
    for index in range(48):
        occurred = int(tick_epoch) - 300 * (index + 1)
        rows.append(
            {
                "occurred_epoch": occurred,
                "trade_form": "PHYSICAL" if index % 2 else "PAPER_NORMAL",
                "settlement": "TOMORROW",
                "side": "BUY" if index % 3 else "SELL",
                "raw_price_toman": 100_000_000.0 + (index % 5) * 100_000.0,
                "quantity": float(1 + index % 4),
                "is_ml_spot_eligible": True,
                "is_conditional": bool(index % 7 == 0),
                "quality_state": "REJECTED" if index % 16 == 0 else "ELIGIBLE",
            }
        )
    pd.DataFrame(rows).to_parquet(path, index=False)


def _write_ohlcv_db(path: Path, series_closes: dict[str, list[tuple[int, float]]]) -> None:
    connection = sqlite3.connect(str(path))
    connection.executescript(
        """
        CREATE TABLE rollup_bars (
            timeframe TEXT NOT NULL,
            series_code TEXT NOT NULL,
            bar_epoch INTEGER NOT NULL,
            open REAL NOT NULL,
            high REAL NOT NULL,
            low REAL NOT NULL,
            close REAL NOT NULL,
            tick_count INTEGER NOT NULL,
            trade_count INTEGER NOT NULL DEFAULT 0,
            buy_count INTEGER NOT NULL DEFAULT 0,
            sell_count INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY (timeframe, series_code, bar_epoch)
        );
        """
    )
    for series, bars in series_closes.items():
        for bar_epoch, close in bars:
            connection.execute(
                "INSERT INTO rollup_bars VALUES ('5m', ?, ?, ?, ?, ?, ?, 10, 5, 3, 2)",
                (series, int(bar_epoch), float(close), float(close), float(close), float(close)),
            )
    connection.commit()
    connection.close()


def _write_bubble_origin_ledger(
    path: Path,
    tick_epoch: int,
    *,
    pred_change_bps_60m: float,
    abshodeh_price: float,
    parity_price: float,
) -> None:
    """Shadow ledger whose only varying input is the 60m bubble forecast."""

    _write_shadow_ledger(path, tick_epoch)
    connection = sqlite3.connect(str(path))
    try:
        connection.execute(
            "UPDATE shadow_predictions SET abshodeh_price_toman = ?, "
            "parity_price_toman = ?",
            (float(abshodeh_price), float(parity_price)),
        )
        connection.execute(
            "UPDATE shadow_predictions SET pred_change_bps = ?, pred_final_bps = ? "
            "WHERE horizon = '60m' AND model IN (?, ?, ?)",
            (
                float(pred_change_bps_60m),
                float(pred_change_bps_60m),
                "regime_ensemble_v2",
                "lgbm_spreads_plus_patterns",
                "lgbm_quote_spreads",
            ),
        )
        connection.commit()
    finally:
        connection.close()


class _FixedBpsModel:
    """Picklable stand-in for a trained Herat booster."""

    def __init__(self, pred_bps: float) -> None:
        self.pred_bps = float(pred_bps)

    def predict(self, X) -> np.ndarray:
        matrix = np.asarray(X)
        rows = int(matrix.shape[0]) if matrix.ndim else 1
        return np.full(rows, self.pred_bps, dtype=np.float64)


def _herat_bundle(pred_bps: float, band: dict[str, float]) -> dict:
    return {
        "schema_version": "herat_v2_live_bundle_v1",
        "horizons": list(pc.POD_HORIZONS),
        "feature_names": [],
        "models": {horizon: _FixedBpsModel(pred_bps) for horizon in pc.POD_HORIZONS},
        "shrinkage": {
            horizon: {"intraday": 1.0, "overnight": 1.0}
            for horizon in pc.POD_HORIZONS
        },
        "residuals": {
            horizon: dict(band) for horizon in pc.POD_HORIZONS
        },
        "pattern_scales": {},
        "fit_flag_rows": np.arange(0, 40, dtype=np.int64),
        "residual_convention": "actual_minus_pred",
    }


def _write_herat_mtf_db(
    path: Path, tick_epoch: int, *, stale_seconds: int = 7_200
) -> None:
    """Herat 5m + MTF bars whose last close is ``stale_seconds`` before the tick."""

    connection = sqlite3.connect(str(path))
    connection.executescript(
        """
        CREATE TABLE rollup_bars (
            timeframe TEXT NOT NULL,
            series_code TEXT NOT NULL,
            bar_epoch INTEGER NOT NULL,
            open REAL NOT NULL,
            high REAL NOT NULL,
            low REAL NOT NULL,
            close REAL NOT NULL,
            tick_count INTEGER NOT NULL,
            trade_count INTEGER NOT NULL DEFAULT 0,
            buy_count INTEGER NOT NULL DEFAULT 0,
            sell_count INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY (timeframe, series_code, bar_epoch)
        );
        """
    )
    last_close = int(tick_epoch) - int(stale_seconds)
    bases = {
        "HERAT_PAPER_TOMORROW": 300_000.0,
        "HERAT_CASH": 299_000.0,
        "HERAT_PAPER_TODAY": 299_500.0,
        "USDT_IRT": 60_000.0,
        "XAUUSD": 3_700.0,
        "ABSHODEH_PAPER_TOMORROW": ORIGIN_TOMAN,
    }
    for series, base in bases.items():
        for index in range(200):
            close_epoch = last_close - 300 * (199 - index)
            connection.execute(
                "INSERT INTO rollup_bars VALUES ('5m', ?, ?, ?, ?, ?, ?, 10, 5, 3, 2)",
                (series, close_epoch - 300, base, base, base, base),
            )
    for timeframe, step in (("15m", 900), ("1h", 3_600), ("4h", 14_400)):
        for index in range(120):
            close_epoch = last_close - step * (119 - index)
            connection.execute(
                "INSERT INTO rollup_bars VALUES (?, 'HERAT_PAPER_TOMORROW', ?, "
                "300000, 300000, 300000, 300000, 10, 5, 3, 2)",
                (timeframe, close_epoch - step),
            )
    connection.commit()
    connection.close()


class PodFileHygieneTests(unittest.TestCase):
    def test_no_forbidden_lifetime_token(self) -> None:
        targets = sorted(ORCH_DIR.glob("*.py")) + [SCRIPT_PATH]
        self.assertTrue(targets)
        offenders: list[str] = []
        for path in targets:
            text = path.read_text(encoding="utf-8")
            if FORBIDDEN_TOKEN in text:
                offenders.append(str(path))
        self.assertEqual(offenders, [], f"forbidden token found in {offenders}")

    def test_all_phase1_modules_exist(self) -> None:
        for name in (
            "__init__.py",
            "contracts.py",
            "bus.py",
            "pods.py",
            "central_layer1.py",
            "replay_10d.py",
        ):
            self.assertTrue((ORCH_DIR / name).exists(), name)
        self.assertTrue(SCRIPT_PATH.exists())


class FailOpenTests(unittest.TestCase):
    def test_missing_and_corrupt_inputs_still_publish(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            corrupt_parquet = tmp_path / "offers.parquet"
            corrupt_parquet.write_text("this is not a parquet file", encoding="utf-8")
            corrupt_snapshot = tmp_path / "ta_shadow_latest_snapshot.json"
            corrupt_snapshot.write_text("{ not valid json", encoding="utf-8")

            signals, health = podmod.run_all_pods(
                TICK,
                shadow_ledger_path=tmp_path / "missing_shadow.sqlite3",
                offers_parquet_path=corrupt_parquet,
                ta_snapshot_path=corrupt_snapshot,
                ta_ledger_path=tmp_path / "missing_ta.sqlite3",
                ohlcv_db_path=tmp_path / "missing_ohlcv.sqlite3",
                herat_bundle_path=tmp_path / "missing_bundle.pkl",
                regime_bundle_path=tmp_path / "missing_regime.pkl",
                offer_micro_bundle_path=tmp_path / "missing_offer_micro.pkl",
                regime_time_bundle_path=tmp_path / "missing_regime_time.pkl",
                leadlag_bundle_path=tmp_path / "missing_leadlag.pkl",
            )

            self.assertEqual(len(health), 9)
            statuses = {item.pod_name: item.status for item in health}
            for pod in pc.CORE_POD_NAMES:
                self.assertIn(statuses[pod], ("OFFLINE", "DEGRADED"), pod)
            self.assertEqual(statuses["xau_cloud_news_pod"], "RESERVED")
            self.assertEqual(len(signals), 27)

            result = synthesize_central_layer1(TICK, signals, health)
            self.assertEqual(len(result["packs"]), 3)
            for pack in result["packs"]:
                self.assertEqual(pack.scenario(pc.SCENARIO_IDS[0]).direction, "RANGE")
                total = sum(item.probability for item in pack.scenarios)
                self.assertAlmostEqual(total, 1.0, places=6)

            with SignalBusStore(tmp_path / "bus.sqlite3") as bus:
                bus.publish_tick(
                    TICK,
                    signals,
                    health,
                    bus_json_path=tmp_path / "pod_bus_latest.json",
                )
                stored_signals, stored_health = bus.read_tick(TICK)
            self.assertEqual(len(stored_signals), 27)
            self.assertEqual(len(stored_health), 9)
            payload = json.loads((tmp_path / "pod_bus_latest.json").read_text(encoding="utf-8"))
            self.assertEqual(payload["schema_version"], pc.SCHEMA_VERSION)
            self.assertEqual(len(payload["signals"]), 27)


class ConflictDetectorTests(unittest.TestCase):
    def _pack(self, signals: list[pc.PodSignal], horizon: str = "60m") -> pc.HorizonScenarioPack:
        health = [_healthy(name) for name in pc.CORE_POD_NAMES]
        result = synthesize_central_layer1(
            TICK, signals, health, market_ctx=_market_ctx()
        )
        pack = next(item for item in result["packs"] if item.horizon == horizon)
        return pack

    def test_bubble_up_vs_dollar_down_is_divergence(self) -> None:
        signals = [
            _signal("bubble_pod", "60m", 25.0),
            _signal("herat_pod", "60m", -22.0),
        ]
        pack = self._pack(signals)
        self.assertEqual(pack.conflict_state, "DIVERGENCE_BUBBLE_UP_DOLLAR_DOWN")
        self.assertGreater(pack.conflict_score, 0.5)
        self.assertGreater(pack.divergence_gap_toman, 0.0)
        # Empirical ``external_led_v2`` ordering (n=61 settled rows: 47.5%
        # Dollar/XAU, 34.4% Bubble, 18.0% Range).
        main = pack.scenario(pc.SCENARIO_IDS[0])
        alt = pack.scenario(pc.SCENARIO_IDS[1])
        risk = pack.scenario(pc.SCENARIO_IDS[2])
        self.assertIsNotNone(main)
        self.assertIsNotNone(alt)
        self.assertIsNotNone(risk)
        self.assertEqual(main.direction, "DOWN")
        self.assertEqual(alt.direction, "UP")
        self.assertEqual(risk.direction, "RANGE")
        self.assertAlmostEqual(main.target_price_toman, pack.dollar_implied_price_toman, places=2)
        self.assertAlmostEqual(alt.target_price_toman, pack.bubble_only_price_toman, places=2)
        self.assertGreaterEqual(main.probability, alt.probability)
        self.assertGreaterEqual(alt.probability, risk.probability)
        self.assertAlmostEqual(main.probability, 0.45, places=6)
        self.assertAlmostEqual(alt.probability, 0.33, places=6)
        self.assertAlmostEqual(risk.probability, 0.22, places=6)

    def test_bubble_down_vs_dollar_up_is_divergence(self) -> None:
        signals = [
            _signal("bubble_pod", "60m", -25.0),
            _signal("herat_pod", "60m", 22.0),
        ]
        pack = self._pack(signals)
        self.assertEqual(pack.conflict_state, "DIVERGENCE_BUBBLE_DOWN_DOLLAR_UP")
        self.assertGreater(pack.conflict_score, 0.5)

    def test_both_up_is_aligned_bull(self) -> None:
        signals = [
            _signal("bubble_pod", "60m", 20.0),
            _signal("herat_pod", "60m", 20.0),
        ]
        pack = self._pack(signals)
        self.assertEqual(pack.conflict_state, "ALIGNED_BULL")
        self.assertEqual(pack.consensus_direction, "UP")
        self.assertLess(pack.conflict_score, 0.55)
        main = pack.scenario(pc.SCENARIO_IDS[0])
        self.assertEqual(main.direction, "UP")
        self.assertGreater(main.target_price_toman, ORIGIN_TOMAN)

    def test_detect_conflict_is_symmetric_and_bounded(self) -> None:
        for bubble, external in (
            (0.0, 0.0),
            (2.0, 2.0),
            (-9.0, -9.0),
            (30.0, -30.0),
            (-30.0, 30.0),
            (60.0, 1.0),
        ):
            state, score = podmod_central().detect_conflict(bubble, external)
            self.assertIn(state, pc.CONFLICT_STATES)
            self.assertGreaterEqual(score, 0.0)
            self.assertLessEqual(score, 1.0)


def podmod_central():
    from core.market_intelligence.pod_orchestrator import central_layer1

    return central_layer1


class ScenarioValidityTests(unittest.TestCase):
    def _assert_pack_is_valid(self, pack: pc.HorizonScenarioPack) -> None:
        probabilities = [item.probability for item in pack.scenarios]
        self.assertEqual(len(pack.scenarios), 3)
        self.assertAlmostEqual(sum(probabilities), 1.0, places=6)
        self.assertGreaterEqual(probabilities[0], probabilities[1])
        self.assertGreaterEqual(probabilities[1], probabilities[2])
        self.assertEqual(
            [item.scenario_id for item in pack.scenarios], list(pc.SCENARIO_IDS)
        )
        for item in pack.scenarios:
            self.assertLessEqual(item.p10_price_toman, item.target_price_toman)
            self.assertLessEqual(item.target_price_toman, item.p90_price_toman)
            self.assertGreater(item.target_price_toman, 0.0)
            self.assertTrue(item.title_fa)
            self.assertTrue(item.rationale_fa)
        self.assertIn(pack.conflict_state, pc.CONFLICT_STATES)
        self.assertIn(pack.consensus_direction, ("UP", "DOWN", "RANGE"))

    def test_all_three_states_produce_valid_packs(self) -> None:
        scenarios = {
            "ALIGNED_BULL": [
                _signal("bubble_pod", "60m", 22.0),
                _signal("herat_pod", "60m", 18.0),
                _signal("price_anchor_pod", "60m", 5.0, evidence={"joint_pred_toman": ORIGIN_TOMAN * 1.001}),
            ],
            "DIVERGENCE_BUBBLE_UP_DOLLAR_DOWN": [
                _signal("bubble_pod", "60m", 25.0),
                _signal("herat_pod", "60m", -22.0),
            ],
            "NEUTRAL_RANGE": [
                _signal("bubble_pod", "60m", 1.0),
                _signal("herat_pod", "60m", -1.0),
            ],
        }
        for expected_state, signals in scenarios.items():
            health = [_healthy(name) for name in pc.CORE_POD_NAMES]
            result = synthesize_central_layer1(
                TICK, signals, health, market_ctx=_market_ctx()
            )
            self.assertEqual(len(result["packs"]), 3)
            self.assertEqual(result["packs"][1].conflict_state, expected_state)
            for pack in result["packs"]:
                self._assert_pack_is_valid(pack)

    def test_reserved_pod_has_zero_influence(self) -> None:
        base_signals = [
            _signal("bubble_pod", "60m", 18.0),
            _signal("herat_pod", "60m", 12.0),
        ]
        reserved_signals, reserved_health = podmod.build_reserved_xau_cloud_news_pod(TICK)
        for signal in reserved_signals:
            self.assertEqual(signal.status, "RESERVED")
            self.assertEqual(signal.direction, "FLAT")
            self.assertEqual(signal.strength, 0.0)
            self.assertEqual(signal.confidence, 0.0)
            self.assertEqual(signal.pred_bps, 0.0)
            self.assertEqual(signal.pred_toman, 0.0)
        self.assertTrue(reserved_health.optional)
        self.assertEqual(reserved_health.status, "RESERVED")

        health = [_healthy(name) for name in pc.CORE_POD_NAMES]
        without = synthesize_central_layer1(TICK, base_signals, health, market_ctx=_market_ctx())
        with_reserved = synthesize_central_layer1(
            TICK,
            list(base_signals) + list(reserved_signals),
            health + [reserved_health],
            market_ctx=_market_ctx(),
        )
        self.assertEqual(without["horizons"], with_reserved["horizons"])
        self.assertEqual(
            with_reserved["pods_status"]["xau_cloud_news_pod"], "RESERVED"
        )


class PodIntegrationTests(unittest.TestCase):
    def test_pods_read_synthetic_stores_causally(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            ledger = tmp_path / "shadow.sqlite3"
            _write_shadow_ledger(ledger, TICK)

            bubble_signals, bubble_health = podmod.run_bubble_pod(
                TICK, shadow_ledger_path=ledger
            )
            self.assertEqual(bubble_health.status, "OK")
            self.assertEqual(len(bubble_signals), 3)
            for signal in bubble_signals:
                self.assertGreater(signal.pred_bps, 0.0)
                self.assertEqual(signal.source_bar_epoch, TICK - 300)
                self.assertLess(signal.pred_bps, 500.0)
                self.assertIn("arm_preds_bps", signal.evidence)
                self.assertIn("parity_price_toman", signal.evidence)
                self.assertIn("prob_toward_parity", signal.evidence)

            parquet = tmp_path / "offers.parquet"
            _write_offers_parquet(parquet, TICK)
            offer_signals, offer_health = podmod.run_orderflow_rent_pod(
                TICK,
                shadow_ledger_path=ledger,
                offers_parquet_path=parquet,
            )
            self.assertEqual(offer_health.status, "OK")
            evidence = offer_signals[0].evidence
            self.assertIn("buy_sell_ratio_60m", evidence)
            self.assertIn("conditional_share_60m", evidence)
            self.assertIn("round_100k_share", evidence)
            self.assertIn("non_zero_1k_share", evidence)
            self.assertIn("burst_intensity", evidence)
            self.assertIn("session_fa", evidence)
            self.assertGreaterEqual(evidence["offer_count_60m"], 1)

            snapshot = tmp_path / "ta_shadow_latest_snapshot.json"
            _write_ta_snapshot(snapshot, TICK)
            missing = tmp_path / "missing.sqlite3"

            anchor_signals, anchor_health = podmod.run_price_anchor_pod(
                TICK,
                ta_snapshot_path=snapshot,
                ta_ledger_path=missing,
                bubble_signals=bubble_signals,
                ohlcv_db_path=missing,
            )
            self.assertEqual(anchor_health.status, "OK")
            sixty = next(item for item in anchor_signals if item.horizon == "60m")
            self.assertAlmostEqual(sixty.pred_toman, ORIGIN_TOMAN * 1.002, places=0)
            derived_30m = next(item for item in anchor_signals if item.horizon == "30m")
            self.assertTrue(derived_30m.evidence["derived_30m"])

            structure_signals, structure_health = podmod.run_structure_global_pod(
                TICK, ta_snapshot_path=snapshot, ohlcv_db_path=missing
            )
            self.assertIn(structure_health.status, ("OK", "STALE"))
            self.assertEqual(len(structure_signals), 3)
            self.assertIn("xauusd_regime", structure_signals[0].evidence)

            herat_signals, herat_health = podmod.run_herat_pod(
                TICK,
                ohlcv_db_path=missing,
                bundle_path=tmp_path / "missing_bundle.pkl",
                ta_snapshot_path=snapshot,
            )
            self.assertEqual(herat_health.status, "DEGRADED")
            self.assertEqual(len(herat_signals), 3)
            self.assertTrue(all(item.evidence["fallback"] == "ta_shadow_snapshot" for item in herat_signals))
            self.assertIn("ta_v1_rule_bps", herat_signals[0].evidence)


class SettlementTests(unittest.TestCase):
    def _pack(self, tick_epoch: int, target_epoch: int) -> pc.HorizonScenarioPack:
        main = pc.ScenarioItem(
            scenario_id=pc.SCENARIO_IDS[0],
            title_fa="ادامه صعود هم‌سو (سناریوی اصلی)",
            probability=0.5,
            direction="UP",
            target_price_toman=110.0,
            expected_move_toman=10.0,
            expected_move_bps=953.1,
            p10_price_toman=105.0,
            p90_price_toman=115.0,
            trigger_fa="تثبیت بالای مقاومت",
            invalidation_fa="بازگشت زیر حمایت",
            rationale_fa="هم‌سویی حباب و دلار",
            support_pods=["bubble_pod"],
        )
        alt = pc.ScenarioItem(
            scenario_id=pc.SCENARIO_IDS[1],
            title_fa="رنج یا اصلاح جزئی",
            probability=0.3,
            direction="RANGE",
            target_price_toman=100.0,
            p10_price_toman=95.0,
            p90_price_toman=105.0,
            support_pods=[],
        )
        risk = pc.ScenarioItem(
            scenario_id=pc.SCENARIO_IDS[2],
            title_fa="برگشت شارپ زیر حمایت",
            probability=0.2,
            direction="DOWN",
            target_price_toman=90.0,
            p10_price_toman=85.0,
            p90_price_toman=95.0,
            support_pods=[],
        )
        return pc.HorizonScenarioPack(
            horizon="60m",
            minutes=60,
            tick_epoch=tick_epoch,
            target_epoch=target_epoch,
            origin_abshodeh_toman=100.0,
            origin_parity_toman=100.0,
            anchor_price_toman=110.0,
            conflict_state="ALIGNED_BULL",
            conflict_score=0.1,
            consensus_direction="UP",
            scenarios=[main, alt, risk],
        )

    def _bars(self, start: int, end: int, absh_closes: dict[int, float]) -> dict[str, list[tuple[int, float]]]:
        """Bars keyed by *close* epoch; the raw bucket start is close-300s."""

        epochs = list(range(start, end + 1, 300))
        return {
            "ABSHODEH_PAPER_TOMORROW": [
                (e - 300, absh_closes.get(e, 100.0)) for e in epochs
            ],
            "HERAT_PAPER_TOMORROW": [(e - 300, 300_000.0) for e in epochs],
            "XAUUSD": [(e - 300, 3_700.0) for e in epochs],
        }

    def test_settlement_is_never_premature(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            tick = int(time.time()) - 7_200
            tick -= tick % 300
            target = tick + 3_600
            ledger = ScenarioLedgerStore(tmp_path / "scenario_ledger.sqlite3")
            try:
                inserted = ledger.record_tick(tick, [self._pack(tick, target)])
                self.assertEqual(inserted, 1)

                early_db = tmp_path / "ohlcv_early.sqlite3"
                _write_ohlcv_db(
                    early_db, self._bars(target - 3_600, target - 300, {})
                )
                self.assertEqual(
                    ledger.settle_matured_scenarios(early_db, now_epoch=target), 0
                )
                row = ledger.read_forecast(tick, "60m")
                self.assertIsNotNone(row)
                self.assertIsNone(row["matured_at_utc"])
                self.assertIsNone(row["actual_abshodeh_toman"])

                late_db = tmp_path / "ohlcv_late.sqlite3"
                _write_ohlcv_db(
                    late_db,
                    self._bars(
                        target - 3_600,
                        target + 300,
                        {target: 110.0, target + 300: 112.0},
                    ),
                )
                self.assertEqual(
                    ledger.settle_matured_scenarios(late_db, now_epoch=target + 600),
                    1,
                )
                settled = ledger.read_forecast(tick, "60m")
                self.assertIsNotNone(settled)
                self.assertIsNotNone(settled["matured_at_utc"])
                self.assertEqual(settled["matched_bar_epoch"], target)
                self.assertAlmostEqual(settled["actual_abshodeh_toman"], 110.0)
                self.assertAlmostEqual(settled["actual_herat_toman"], 300_000.0)
                self.assertAlmostEqual(settled["actual_xauusd"], 3_700.0)
                self.assertEqual(settled["winning_scenario_id"], pc.SCENARIO_IDS[0])
                self.assertEqual(settled["main_hit"], 1)
                self.assertEqual(settled["top2_hit"], 1)
                self.assertEqual(settled["in_main_band"], 1)
                self.assertAlmostEqual(settled["scenario_brier"], 0.38, places=6)
                self.assertAlmostEqual(settled["anchor_abs_err_toman"], 0.0)
                self.assertAlmostEqual(settled["zero_abs_err_toman"], 10.0)

                board = ledger.compute_scoreboard()
                self.assertEqual(board["overall"]["n"], 1)
                self.assertAlmostEqual(board["overall"]["main_hit_rate"], 1.0)
                self.assertAlmostEqual(board["overall"]["top2_hit_rate"], 1.0)
                self.assertAlmostEqual(board["overall"]["main_band_coverage"], 1.0)
                self.assertEqual(board["by_horizon"]["60m"]["n"], 1)
                self.assertEqual(board["by_conflict_state"]["ALIGNED"]["n"], 1)

                # Re-running settlement must stay idempotent.
                self.assertEqual(
                    ledger.settle_matured_scenarios(late_db, now_epoch=target + 900),
                    0,
                )
            finally:
                ledger.close()


    def test_overnight_closed_market_target_settles_as_market_closed(self) -> None:
        from datetime import datetime, timedelta, timezone

        # Monday 20:00 UTC == Monday 23:30 Tehran -> Abshodeh bazaar is closed.
        target = int(
            datetime(2026, 12, 7, 20, 0, tzinfo=timezone.utc).timestamp()
        )
        self.assertEqual(
            datetime.fromtimestamp(target, tz=timezone.utc).weekday(), 0
        )
        teheran_target = datetime.fromtimestamp(
            target, tz=timezone(timedelta(hours=3, minutes=30))
        )
        self.assertGreaterEqual(teheran_target.hour, 22)

        tick = target - 3600
        pre_close = [(e - 300, 100.0) for e in range(target - 7200, target - 1200, 300)]
        next_session = [(e - 300, 108.0) for e in range(target + 3600, target + 5100, 300)]

        def bars(absh: list[tuple[int, float]]) -> dict[str, list[tuple[int, float]]]:
            epochs = [close + 300 for close, _ in absh]
            return {
                "ABSHODEH_PAPER_TOMORROW": absh,
                "HERAT_PAPER_TOMORROW": [(e - 300, 300_000.0) for e in epochs],
                "XAUUSD": [(e - 300, 3_700.0) for e in epochs],
            }

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            ledger = ScenarioLedgerStore(tmp_path / "scenario_ledger.sqlite3")
            try:
                self.assertEqual(ledger.record_tick(tick, [self._pack(tick, target)]), 1)

                # 1) Before the next session opens (bar feed stops before target):
                #    the row must stay unsettled even though wall-clock time passed.
                early_db = tmp_path / "ohlcv_early.sqlite3"
                _write_ohlcv_db(early_db, bars(pre_close))
                self.assertEqual(
                    ledger.settle_matured_scenarios(early_db, now_epoch=target + 1200), 0
                )
                row = ledger.read_forecast(tick, "60m")
                self.assertIsNotNone(row)
                self.assertIsNone(row["matured_at_utc"])
                self.assertIsNone(row["actual_abshodeh_toman"])
                board_pending = ledger.compute_scoreboard()
                self.assertEqual(board_pending["pending_matured"], 1)

                # 2) Next session is trading past target + tolerance: the gap must be
                #    booked as MARKET_CLOSED instead of a fake realised move.
                late_db = tmp_path / "ohlcv_late.sqlite3"
                _write_ohlcv_db(late_db, bars(pre_close + next_session))
                self.assertEqual(
                    ledger.settle_matured_scenarios(late_db, now_epoch=target + 6000), 1
                )
                settled = ledger.read_forecast(tick, "60m")
                self.assertIsNotNone(settled)
                self.assertIsNotNone(settled["matured_at_utc"])
                self.assertEqual(settled["winning_scenario_id"], "MARKET_CLOSED")
                self.assertIsNone(settled["matched_bar_epoch"])
                self.assertIsNone(settled["actual_abshodeh_toman"])
                self.assertIsNone(settled["main_hit"])
                self.assertIsNone(settled["scenario_brier"])

                # 3) Scoreboard: dropped from pending, counted as closed, never scored.
                board = ledger.compute_scoreboard()
                self.assertEqual(board["pending_matured"], 0)
                self.assertEqual(board["closed_market_skipped"], 1)
                self.assertEqual(board["settled"], 0)
                self.assertEqual(board["overall"]["n"], 0)
                self.assertIsNone(board["overall"]["main_hit_rate"])
                self.assertEqual(board["by_horizon"]["60m"]["n"], 0)
            finally:
                ledger.close()


class NewsFailureIsolationTests(unittest.TestCase):
    """Fix 4: a corrupt/unreadable news DB may never crash the market pods."""

    def _corrupt_db(self, path: Path) -> Path:
        path.write_bytes(b"this is definitely not a sqlite database" * 8)
        return path

    def test_news_snapshots_fail_open_on_corrupt_db(self) -> None:
        from core.market_intelligence.news_intel import build_news_pod_snapshot
        from core.market_intelligence.xau_cloud_strategist import (
            build_xau_cloud_pod_snapshot,
        )

        with tempfile.TemporaryDirectory() as tmp:
            corrupt = self._corrupt_db(Path(tmp) / "news_intel.sqlite3")
            news = build_news_pod_snapshot(corrupt, as_of_epoch=TICK)
            self.assertFalse(news["available"])
            self.assertTrue(news.get("degraded"))
            self.assertIn("error", news)
            self.assertIn("global_macro_news_pod", news)
            self.assertIn("iran_news_pod", news)
            self.assertEqual(news["combined_shock_multiplier"], 1.0)

            xau = build_xau_cloud_pod_snapshot(corrupt, as_of_epoch=TICK)
            self.assertFalse(xau["available"])
            self.assertTrue(xau.get("degraded"))
            self.assertEqual(xau["directional_bias"], 0.0)
            self.assertEqual(xau["shock_band_multiplier"], 1.0)

    def test_run_all_pods_survives_corrupt_news_db(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            corrupt = self._corrupt_db(tmp_path / "news_intel.sqlite3")
            signals, health = podmod.run_all_pods(
                TICK,
                shadow_ledger_path=tmp_path / "missing_shadow.sqlite3",
                offers_parquet_path=tmp_path / "missing.parquet",
                ta_snapshot_path=tmp_path / "missing_snapshot.json",
                ta_ledger_path=tmp_path / "missing_ta.sqlite3",
                ohlcv_db_path=tmp_path / "missing_ohlcv.sqlite3",
                herat_bundle_path=tmp_path / "missing_herat.pkl",
                regime_bundle_path=tmp_path / "missing_regime.pkl",
                offer_micro_bundle_path=tmp_path / "missing_offer_micro.pkl",
                regime_time_bundle_path=tmp_path / "missing_regime_time.pkl",
                leadlag_bundle_path=tmp_path / "missing_leadlag.pkl",
                news_db_path=corrupt,
            )
            statuses = {item.pod_name: item.status for item in health}
            for pod in pc.CORE_POD_NAMES:
                self.assertIn(statuses[pod], ("OFFLINE", "DEGRADED"), pod)
            self.assertIn(
                statuses["global_macro_news_pod"], ("DEGRADED", "OFFLINE", "STALE")
            )
            self.assertIn(statuses["iran_news_pod"], ("DEGRADED", "OFFLINE", "STALE"))
            self.assertIn(
                statuses["xau_cloud_news_pod"], ("DEGRADED", "RESERVED", "OFFLINE")
            )
            self.assertEqual(len(health), 12)
            self.assertEqual(len(signals), 36)
            result = synthesize_central_layer1(TICK, signals, health)
            self.assertEqual(len(result["packs"]), 3)


class TwoPhasePublishTests(unittest.TestCase):
    """Fix 5: Layer-1 numbers publish immediately; GPU narrative lands later."""

    def _module(self):
        import importlib.util

        spec = importlib.util.spec_from_file_location(
            "run_pod_orchestrator_under_test", SCRIPT_PATH
        )
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module

    def _args(self, module, output_dir: Path, tmp_path: Path):
        return module._parse_args(
            [
                "--tick",
                "--enable-gpu-ai",
                "--tick-epoch",
                str(TICK),
                "--output-dir",
                str(output_dir),
                "--shadow-ledger",
                str(tmp_path / "missing_shadow.sqlite3"),
                "--offers-parquet",
                str(tmp_path / "missing.parquet"),
                "--ta-snapshot",
                str(tmp_path / "missing_snapshot.json"),
                "--ta-ledger",
                str(tmp_path / "missing_ta.sqlite3"),
                "--ohlcv-db",
                str(tmp_path / "missing_ohlcv.sqlite3"),
                "--news-db",
                str(tmp_path / "missing_news.sqlite3"),
            ]
        )

    def test_layer1_publishes_before_layer2_failure(self) -> None:
        from unittest import mock

        module = self._module()
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            output_dir = tmp_path / "pod_out"
            output_dir.mkdir()
            args = self._args(module, output_dir, tmp_path)
            observed: dict = {}

            def _exploding_layer2(result, *, gpu_ssh_host, model_id, timeout_sec):
                observed["bus_json"] = (output_dir / "pod_bus_latest.json").exists()
                observed["scoreboard"] = (output_dir / "scoreboard.json").exists()
                observed["scenarios"] = (output_dir / "scenarios_latest.json").exists()
                observed["bus_db"] = (output_dir / "signal_bus.sqlite3").exists()
                with ScenarioLedgerStore(output_dir / "scenario_ledger.sqlite3") as ledger:
                    row = ledger.read_forecast(TICK, "60m")
                    observed["row"] = row
                    observed["runs_before"] = ledger._conn.execute(
                        "SELECT COUNT(*) AS n FROM scenario_runs"
                    ).fetchone()["n"]
                raise RuntimeError("gpu transport exploded")

            with mock.patch.object(
                module, "_try_layer2", side_effect=_exploding_layer2
            ):
                summary = module._run_tick(args, output_dir)

            self.assertTrue(observed["bus_json"])
            self.assertTrue(observed["bus_db"])
            self.assertTrue(observed["scoreboard"])
            self.assertTrue(observed["scenarios"])
            self.assertIsNotNone(observed["row"])
            self.assertEqual(observed["runs_before"], 0)
            self.assertEqual(summary["inserted_rows"], 3)
            self.assertIn("gpu transport exploded", summary["layer2_error"])
            self.assertEqual(summary["narrative_updated_rows"], 0)
            with ScenarioLedgerStore(output_dir / "scenario_ledger.sqlite3") as ledger:
                runs = ledger._conn.execute(
                    "SELECT status, message FROM scenario_runs"
                ).fetchall()
                row = ledger.read_forecast(TICK, "60m")
            self.assertEqual(len(runs), 1)
            self.assertEqual(str(runs[0]["status"]), "DEGRADED")
            self.assertIn("layer2_failed", str(runs[0]["message"]))
            self.assertEqual(row["scenarios_json"], observed["row"]["scenarios_json"])
            self.assertEqual(row["ai_mode"], observed["row"]["ai_mode"])


    def test_layer2_narrative_updates_row_without_touching_numbers(self) -> None:
        from unittest import mock

        module = self._module()
        narrative = {
            "headline_fa": "سرخط تاییدشده",
            "conflict_diagnosis_fa": "تشخیص تاییدشده",
            "horizons": {
                "60m": {
                    "summary_fa": "خلاصه شصت دقیقه",
                    "trader_action_fa": "اقدام معاملاتی",
                    "scenarios": {
                        "SCENARIO_A_MAIN": {
                            "title_fa": "سناریوی اصلی تاییدشده",
                            "rationale_fa": "دلیل تاییدشده شصت دقیقه",
                            "trigger_fa": "تریگر تاییدشده",
                            "invalidation_fa": "باطل‌کننده تاییدشده",
                        }
                    },
                }
            },
        }
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            output_dir = tmp_path / "pod_out"
            output_dir.mkdir()
            args = self._args(module, output_dir, tmp_path)
            observed: dict = {}

            def _verified_layer2(result, *, gpu_ssh_host, model_id, timeout_sec):
                with ScenarioLedgerStore(
                    output_dir / "scenario_ledger.sqlite3"
                ) as ledger:
                    observed["phase1_row"] = ledger.read_forecast(TICK, "60m")
                return {
                    "ai_mode": "GPU_AI_VERIFIED",
                    "ai_verified": True,
                    "ai_model": "Qwen/Qwen3-4B-Instruct-2507",
                    "gpu_latency_ms": 12.5,
                    "peak_vram_mib": 111.0,
                    "rejection_reasons": [],
                    "narrative": narrative,
                }

            with mock.patch.object(module, "_try_layer2", side_effect=_verified_layer2):
                summary = module._run_tick(args, output_dir)

            self.assertEqual(summary["layer2_error"], "")
            self.assertEqual(summary["narrative_updated_rows"], 3)
            self.assertEqual(summary["ai_mode"], "GPU_AI_VERIFIED")
            with ScenarioLedgerStore(output_dir / "scenario_ledger.sqlite3") as ledger:
                row = ledger.read_forecast(TICK, "60m")
                runs = ledger._conn.execute(
                    "SELECT status, ai_mode FROM scenario_runs"
                ).fetchall()
            self.assertEqual(str(row["ai_mode"]), "GPU_AI_VERIFIED")
            self.assertEqual(int(row["ai_verified"]), 1)
            self.assertIn("سرخط تاییدشده", str(row["ai_narrative_json"]))
            self.assertIn("خلاصه شصت دقیقه", str(row["ai_narrative_json"]))
            phase1 = observed["phase1_row"]
            self.assertIn("دلیل تاییدشده شصت دقیقه", str(row["scenarios_json"]))
            self.assertNotIn("دلیل تاییدشده شصت دقیقه", str(phase1["scenarios_json"]))
            # Layer-1 numbers, origins, bands, and settlement state are untouched.
            for column in (
                "origin_abshodeh_toman",
                "origin_parity_toman",
                "start_bubble_bps",
                "anchor_price_toman",
                "main_target_toman",
                "main_p10_toman",
                "main_p90_toman",
                "prob_main",
                "prob_alt",
                "prob_risk",
                "target_epoch",
                "consensus_direction",
                "conflict_state",
                "matured_at_utc",
                "actual_abshodeh_toman",
                "winning_scenario_id",
            ):
                self.assertEqual(row[column], phase1[column], column)
            self.assertEqual(len(runs), 1)
            self.assertEqual(str(runs[0]["ai_mode"]), "GPU_AI_VERIFIED")
            saved = json.loads(
                (output_dir / "scenarios_latest.json").read_text(encoding="utf-8")
            )
            self.assertEqual(saved["headline_fa"], "سرخط تاییدشده")




class LayerOneParityTests(unittest.TestCase):
    """Fix 7: paired bubble origins, derived bubble, status downweighting."""

    def test_market_context_prefers_paired_bubble_origin(self) -> None:
        from core.market_intelligence.pod_orchestrator import (
            central_layer1 as cl_module,
        )

        abshodeh = ORIGIN_TOMAN
        parity = ORIGIN_TOMAN * 0.985
        bubble = _signal(
            "bubble_pod",
            "60m",
            12.0,
            evidence={
                "abshodeh_price_toman": abshodeh,
                "parity_price_toman": parity,
                # Deliberately inconsistent stored bubble must be re-derived.
                "start_bubble_bps": -999.0,
            },
        )
        index = cl_module._signal_index([bubble])
        ctx = cl_module._market_context(index, {})
        self.assertAlmostEqual(ctx["origin_abshodeh_toman"], abshodeh, places=6)
        self.assertAlmostEqual(ctx["origin_parity_toman"], parity, places=6)
        expected = 10_000.0 * math.log(abshodeh / parity)
        self.assertLess(abs(ctx["start_bubble_bps"] - expected), 0.05)

    def test_market_context_ignores_half_paired_bubble_evidence(self) -> None:
        from core.market_intelligence.pod_orchestrator import (
            central_layer1 as cl_module,
        )

        bubble = _signal(
            "bubble_pod",
            "60m",
            5.0,
            evidence={"parity_price_toman": ORIGIN_TOMAN * 0.99},
        )
        anchor = _signal(
            "price_anchor_pod",
            "60m",
            3.0,
            evidence={
                "origin_abshodeh_toman": ORIGIN_TOMAN,
                "origin_parity_toman": ORIGIN_TOMAN * 0.995,
            },
        )
        index = cl_module._signal_index([bubble, anchor])
        ctx = cl_module._market_context(index, {})
        # A single leg is never paired with a leg from another snapshot.
        self.assertAlmostEqual(ctx["origin_abshodeh_toman"], ORIGIN_TOMAN, places=6)
        self.assertAlmostEqual(
            ctx["origin_parity_toman"], ORIGIN_TOMAN * 0.995, places=6
        )
        expected = 10_000.0 * math.log(
            ctx["origin_abshodeh_toman"] / ctx["origin_parity_toman"]
        )
        self.assertLess(abs(ctx["start_bubble_bps"] - expected), 0.05)

    def test_weighted_force_downweights_stale_and_closed_pods(self) -> None:
        from core.market_intelligence.pod_orchestrator import (
            central_layer1 as cl_module,
        )

        self.assertEqual(cl_module._status_force_multiplier("OK"), 1.0)
        self.assertEqual(cl_module._status_force_multiplier("STALE"), 0.35)
        self.assertEqual(cl_module._status_force_multiplier("MARKET_CLOSED"), 0.25)
        self.assertEqual(cl_module._status_force_multiplier("DEGRADED"), 0.50)
        self.assertEqual(cl_module._status_force_multiplier("OFFLINE"), 0.0)
        weights = {"herat_pod": 0.5, "structure_global_pod": 0.5}

        def _force(struct_status: str) -> float:
            index = cl_module._signal_index(
                [
                    _signal("herat_pod", "60m", 30.0),
                    _signal("structure_global_pod", "60m", -30.0, status=struct_status),
                ]
            )
            value, used = cl_module._weighted_force(index, "60m", weights)
            self.assertEqual(len(used), 2)
            return value

        self.assertAlmostEqual(_force("OK"), 0.0, places=9)
        self.assertAlmostEqual(_force("STALE"), 14.444444444444445, places=6)
        self.assertAlmostEqual(_force("MARKET_CLOSED"), 18.0, places=6)
        self.assertAlmostEqual(_force("DEGRADED"), 10.0, places=6)
        # Non-contributive statuses are dropped, not silently renormalised.
        index = cl_module._signal_index(
            [
                _signal("herat_pod", "60m", 30.0),
                _signal("structure_global_pod", "60m", -30.0, status="OFFLINE"),
            ]
        )
        value, used = cl_module._weighted_force(index, "60m", weights)
        self.assertEqual(used, ["herat_pod"])
        self.assertAlmostEqual(value, 30.0, places=9)




class BubbleOriginIntegrityTests(unittest.TestCase):
    """P0-1: the observed Abshodeh origin never moves with a 60m forecast."""

    OBSERVED_ABSHODEH = 111_070_000.0
    OBSERVED_PARITY = 111_316_264.48

    def _synthesize(self, tmp_path: Path, sixty_min_delta: float) -> dict:
        ledger = tmp_path / f"shadow_{sixty_min_delta:+.0f}.sqlite3"
        _write_bubble_origin_ledger(
            ledger,
            TICK,
            pred_change_bps_60m=sixty_min_delta,
            abshodeh_price=self.OBSERVED_ABSHODEH,
            parity_price=self.OBSERVED_PARITY,
        )
        signals, health = podmod.run_bubble_pod(TICK, shadow_ledger_path=ledger)
        self.assertEqual(health.status, "OK")
        sixty = next(item for item in signals if item.horizon == "60m")
        self.assertAlmostEqual(
            sixty.evidence["observed_abshodeh_toman"], self.OBSERVED_ABSHODEH, places=2
        )
        self.assertAlmostEqual(
            sixty.evidence["implied_abshodeh_toman"],
            self.OBSERVED_PARITY
            * math.exp(
                (sixty.evidence["start_bubble_bps"] + sixty_min_delta) / 10_000.0
            ),
            delta=1.0,
        )
        result = synthesize_central_layer1(TICK, signals, [health])
        result["_implied_abshodeh"] = sixty.evidence["implied_abshodeh_toman"]
        return result

    def test_observed_origin_is_identical_across_forecast_variants(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            bullish = self._synthesize(tmp_path, 15.0)
            bearish = self._synthesize(tmp_path, -25.0)

        origins = set()
        parities = set()
        bubbles = set()
        for result in (bullish, bearish):
            for horizon in pc.POD_HORIZONS:
                pack = result["horizons"][horizon]
                origins.add(pack["origin_abshodeh_toman"])
                parities.add(pack["origin_parity_toman"])
                bubbles.add(pack["start_bubble_bps"])

        self.assertEqual(origins, {round(self.OBSERVED_ABSHODEH, 2)})
        self.assertEqual(parities, {round(self.OBSERVED_PARITY, 2)})
        self.assertEqual(len(bubbles), 1)
        expected_bubble = round(
            10_000.0 * math.log(self.OBSERVED_ABSHODEH / self.OBSERVED_PARITY), 3
        )
        self.assertAlmostEqual(next(iter(bubbles)), expected_bubble, places=3)
        # The implied (forecast) price still moves with the 60m delta.
        self.assertNotEqual(
            bullish["_implied_abshodeh"], bearish["_implied_abshodeh"]
        )


class MissingParityIntegrityTests(unittest.TestCase):
    """P0-1: a missing parity is reported, never faked as zero bubble."""

    def test_missing_parity_does_not_fabricate_zero_bubble(self) -> None:
        from core.market_intelligence.pod_orchestrator import central_layer1 as cl

        index = cl._signal_index([], tick_epoch=TICK)
        ctx = cl._market_context(index, {"origin_abshodeh_toman": ORIGIN_TOMAN})
        self.assertEqual(ctx["origin_parity_toman"], 0.0)
        self.assertIs(ctx["parity_valid"], False)
        self.assertNotEqual(ctx["origin_parity_toman"], ctx["origin_abshodeh_toman"])
        self.assertEqual(ctx["start_bubble_bps"], 0.0)

        result = synthesize_central_layer1(
            TICK, [], [], market_ctx={"origin_abshodeh_toman": ORIGIN_TOMAN}
        )
        self.assertIs(result["market_snapshot"]["parity_valid"], False)
        self.assertEqual(result["market_snapshot"]["origin_parity_toman"], 0.0)
        for horizon in pc.POD_HORIZONS:
            self.assertEqual(result["horizons"][horizon]["origin_parity_toman"], 0.0)


class PostTargetSettlementTests(unittest.TestCase):
    """P0-3: only a close at/after the target may settle a forecast."""

    def test_match_close_index_never_returns_a_pre_target_bar(self) -> None:
        from core.market_intelligence.pod_orchestrator.bus import _match_close_index

        target = TICK + 3_600
        epochs = np.asarray([target - 120, target + 180], dtype=np.int64)
        index = _match_close_index(epochs, target, target + 180)
        self.assertIsNotNone(index)
        self.assertEqual(int(epochs[index]), target + 180)

        only_pre = np.asarray([target - 120], dtype=np.int64)
        self.assertIsNone(_match_close_index(only_pre, target, target + 900))

    def test_settlement_uses_earliest_post_target_bar(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            tick = int(time.time()) - 7_200
            tick -= tick % 300
            target = tick + 3_600
            ledger = ScenarioLedgerStore(tmp_path / "scenario_ledger.sqlite3")
            try:
                self.assertEqual(ledger.record_tick(tick, [self._pack(tick, target)]), 1)
                db = tmp_path / "ohlcv.sqlite3"
                _write_ohlcv_db(
                    db,
                    {
                        "ABSHODEH_PAPER_TOMORROW": [
                            (target - 420, 99.0),
                            (target - 120, 111.0),
                        ],
                        "HERAT_PAPER_TOMORROW": [
                            (target - 420, 300_000.0),
                            (target - 120, 300_000.0),
                        ],
                        "XAUUSD": [
                            (target - 420, 3_700.0),
                            (target - 120, 3_700.0),
                        ],
                    },
                )
                self.assertEqual(
                    ledger.settle_matured_scenarios(db, now_epoch=target + 600), 1
                )
                row = ledger.read_forecast(tick, "60m")
                self.assertIsNotNone(row)
                self.assertEqual(row["matched_bar_epoch"], target + 180)
                self.assertAlmostEqual(row["actual_abshodeh_toman"], 111.0)
            finally:
                ledger.close()

    def test_pre_target_only_never_settles_even_after_clock_passes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            tick = int(time.time()) - 7_200
            tick -= tick % 300
            target = tick + 3_600
            ledger = ScenarioLedgerStore(tmp_path / "scenario_ledger.sqlite3")
            try:
                self.assertEqual(ledger.record_tick(tick, [self._pack(tick, target)]), 1)
                db = tmp_path / "ohlcv.sqlite3"
                _write_ohlcv_db(
                    db,
                    {
                        "ABSHODEH_PAPER_TOMORROW": [(target - 420, 99.0)],
                        "HERAT_PAPER_TOMORROW": [(target - 420, 300_000.0)],
                        "XAUUSD": [(target - 420, 3_700.0)],
                    },
                )
                self.assertEqual(
                    ledger.settle_matured_scenarios(db, now_epoch=target + 900), 0
                )
                row = ledger.read_forecast(tick, "60m")
                self.assertIsNotNone(row)
                self.assertIsNone(row["matured_at_utc"])
                self.assertIsNone(row["actual_abshodeh_toman"])
            finally:
                ledger.close()

    def test_settlement_ignores_unclosed_in_progress_5m_bar(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            tick = int(time.time()) - 7_200
            tick -= tick % 300
            target = tick + 3_600
            ledger = ScenarioLedgerStore(tmp_path / "scenario_ledger.sqlite3")
            try:
                self.assertEqual(ledger.record_tick(tick, [self._pack(tick, target)]), 1)
                db = tmp_path / "ohlcv.sqlite3"
                _write_ohlcv_db(
                    db,
                    {
                        "ABSHODEH_PAPER_TOMORROW": [
                            (target - 420, 99.0),
                            (target - 120, 111.0),
                        ],
                        "HERAT_PAPER_TOMORROW": [
                            (target - 420, 300_000.0),
                            (target - 120, 300_000.0),
                        ],
                        "XAUUSD": [
                            (target - 420, 3_700.0),
                            (target - 120, 3_700.0),
                        ],
                    },
                )

                # The bar at target-120 is still in progress at target+2, so the
                # mid-bar price must never settle the forecast.
                self.assertEqual(
                    ledger.settle_matured_scenarios(db, now_epoch=target + 2), 0
                )
                row = ledger.read_forecast(tick, "60m")
                self.assertIsNotNone(row)
                self.assertIsNone(row["matured_at_utc"])

                # Once that same bar closes at target+180 it settles on its
                # finalized close, not the mid-bar price.
                connection = sqlite3.connect(str(db))
                try:
                    connection.execute(
                        "UPDATE rollup_bars SET close = ? "
                        "WHERE timeframe = '5m' "
                        "AND series_code = 'ABSHODEH_PAPER_TOMORROW' "
                        "AND bar_epoch = ?",
                        (115.0, target - 120),
                    )
                    connection.commit()
                finally:
                    connection.close()
                self.assertEqual(
                    ledger.settle_matured_scenarios(db, now_epoch=target + 180), 1
                )
                settled = ledger.read_forecast(tick, "60m")
                self.assertIsNotNone(settled)
                self.assertEqual(settled["matched_bar_epoch"], target + 180)
                self.assertAlmostEqual(settled["actual_abshodeh_toman"], 115.0)
            finally:
                ledger.close()

    def _pack(self, tick_epoch: int, target_epoch: int) -> pc.HorizonScenarioPack:
        return SettlementTests._pack(self, tick_epoch, target_epoch)


class HeratNewsSuppressionTests(unittest.TestCase):
    """P0-6: stale/closed Herat market data ignores iran_news_pod nudges."""

    def _frame(self):
        import pickle
        from datetime import datetime, timezone

        # Monday 08:30 UTC == Monday 12:00 Tehran; Herat is open but the bar is old.
        tick = int(datetime(2026, 12, 7, 8, 30, tzinfo=timezone.utc).timestamp())
        self.assertEqual(datetime.fromtimestamp(tick, tz=timezone.utc).weekday(), 0)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        tmp_path = Path(tmp.name)
        db = tmp_path / "ohlcv.sqlite3"
        _write_herat_mtf_db(db, tick)
        snapshot = tmp_path / "ta_shadow_latest_snapshot.json"
        _write_ta_snapshot(snapshot, tick)
        bundle_path = tmp_path / "herat.pkl"
        with open(bundle_path, "wb") as handle:
            pickle.dump(
                _herat_bundle(6.0, {"p10_bps": -12.0, "p90_bps": 12.0}),
                handle,
                protocol=5,
            )
        news = [
            _signal(
                "iran_news_pod",
                horizon,
                0.0,
                evidence={"high_fx_bias": 0.9, "high_impact_count": 3},
            )
            for horizon in pc.POD_HORIZONS
        ]
        return tick, db, snapshot, bundle_path, news

    def test_stale_herat_never_receives_news_nudge_or_confidence_boost(self) -> None:
        tick, db, snapshot, bundle_path, news = self._frame()
        signals, _health = podmod.run_herat_pod(
            tick,
            ohlcv_db_path=db,
            bundle_path=bundle_path,
            ta_snapshot_path=snapshot,
            iran_news_signals=news,
        )
        self.assertEqual(len(signals), 3)
        sixty = next(item for item in signals if item.horizon == "60m")
        self.assertEqual(sixty.status, "STALE")
        self.assertEqual(sixty.evidence["news_suppressed_reason"], "market_stale")
        self.assertEqual(sixty.evidence["news_nudge_bps"], 0.0)
        self.assertEqual(sixty.evidence["news_alignment"], "NONE")
        self.assertAlmostEqual(
            sixty.pred_bps, sixty.evidence["pure_ta_pred_bps"], places=3
        )
        self.assertAlmostEqual(
            sixty.confidence, sixty.evidence["pure_ta_confidence"], places=4
        )
        self.assertAlmostEqual(
            sixty.p10_bps, sixty.evidence["pure_ta_p10_bps"], places=3
        )
        self.assertAlmostEqual(
            sixty.p90_bps, sixty.evidence["pure_ta_p90_bps"], places=3
        )

def _seed_phase0a1_news_cluster(
    db_path: Path,
    *,
    domain: str,
    title: str,
    body: str,
    category: str,
    event_theme: str,
    direction: str,
    max_reliability: float,
    source_ids: list[str],
    published_epoch: int | None = None,
) -> int:
    ts = int(published_epoch if published_epoch is not None else TICK - 600)
    with sqlite3.connect(str(db_path)) as conn:
        cur = conn.execute(
            """
            INSERT INTO news_clusters (
                domain, canonical_title, canonical_body, tokens_json,
                first_seen_epoch, last_seen_epoch, published_epoch, mention_count,
                source_ids_json, max_reliability, max_relevance, is_bazaar_policy,
                needs_analysis, analyzed_epoch, story_key, novelty,
                canonical_cluster_id
            ) VALUES (?, ?, ?, '[]', ?, ?, ?, 1, ?, ?, 0.8, 0, 0, ?, 'k',
                      'NEW_CATALYST', NULL)
            """,
            (
                domain,
                title,
                body,
                ts,
                ts,
                ts,
                json.dumps(source_ids),
                float(max_reliability),
                ts + 60,
            ),
        )
        cluster_id = int(cur.lastrowid)
        conn.execute(
            """
            INSERT INTO news_analyses (
                cluster_id, analyzed_epoch, model_id, relevance, category, horizon,
                xau_direction, iran_fx_direction, abshodeh_direction,
                impact_magnitude, volatility_risk, confidence,
                bazaar_status_note_fa, summary_fa, raw_response_json,
                event_theme, escalation_level
            ) VALUES (?, ?, 'mock', 'HIGH', ?, 'INTRADAY', ?, ?, ?, 0.90, 0.60, 0.72,
                      '', 's', '{}', ?, 'ROUTINE_IN_REGIME')
            """,
            (
                cluster_id,
                ts + 60,
                category,
                direction,
                direction,
                direction,
                event_theme,
            ),
        )
        conn.commit()
    return cluster_id


class NewsPodPhase0A1EvidenceTests(unittest.TestCase):
    """Phase 0A.1: news pods forward the 5-stage audit surface onto evidence."""

    def test_news_pods_forward_phase0a1_evidence(self) -> None:
        from core.market_intelligence.news_intel import NewsIntelStore

        with tempfile.TemporaryDirectory() as tmp:
            news_db = Path(tmp) / "news_intel.sqlite3"
            store = NewsIntelStore(news_db)
            cid_global = _seed_phase0a1_news_cluster(
                news_db,
                domain="GLOBAL",
                title="US CPI release confirms inflation at 3.2 percent",
                body="BLS published the Tier-1 macro data this morning.",
                category="FED_MACRO",
                event_theme="US_MACRO_DATA",
                direction="BULLISH",
                max_reliability=0.92,
                source_ids=["rss_fed"],
            )
            cid_iran = _seed_phase0a1_news_cluster(
                news_db,
                domain="IRAN",
                title="بانک مرکزی مصوبه نرخ توافقی ارز را ابلاغ کرد",
                body="بخشنامه بانک مرکزی امروز اجرایی شد.",
                category="IRAN_FX_POLICY",
                event_theme="IRAN_CBI_FX_POLICY",
                direction="BULLISH",
                max_reliability=0.88,
                source_ids=["rss_cbi"],
            )
            store.record_run(
                now_epoch=TICK,
                status="OK",
                fetched_count=2,
                kept_count=2,
                new_clusters=2,
                analyzed_count=2,
                settled_count=0,
                source_health=[],
                duration_ms=6,
            )

            global_signals, _ = podmod.run_global_macro_news_pod(
                TICK, news_db_path=news_db
            )
            iran_signals, _ = podmod.run_iran_news_pod(TICK, news_db_path=news_db)
            self.assertTrue(global_signals)
            self.assertTrue(iran_signals)

            required_keys = (
                "effective_score",
                "xau_effective_score",
                "herat_effective_score",
                "dominant_ladder",
                "tape_confirmed_count",
                "priced_in_filtered_count",
                "neutral_moved_count",
                "event_status_counts",
                "top_catalysts",
            )
            legacy_keys = (
                "phase",
                "role",
                "shock_band_multiplier",
                "directional_bias",
                "active_headline_count",
                "max_volatility_risk",
                "bazaar_closure_alert",
                "top_headlines_fa",
                "summary_fa",
            )
            for signals in (global_signals, iran_signals):
                evidence = signals[0].evidence
                for key in legacy_keys + required_keys:
                    self.assertIn(key, evidence)
                self.assertIsInstance(evidence["event_status_counts"], dict)
                self.assertIsInstance(evidence["neutral_moved_count"], int)
                self.assertIsInstance(evidence["top_catalysts"], list)
                self.assertLessEqual(len(evidence["top_catalysts"]), 4)
                for catalyst in evidence["top_catalysts"]:
                    self.assertIn("event_status", catalyst)
                    self.assertIn("is_factually_verified", catalyst)

            global_ids = [
                int(c["cluster_id"]) for c in global_signals[0].evidence["top_catalysts"]
            ]
            iran_ids = [
                int(c["cluster_id"]) for c in iran_signals[0].evidence["top_catalysts"]
            ]
            self.assertIn(cid_global, global_ids)
            self.assertNotIn(cid_iran, global_ids)
            self.assertIn(cid_iran, iran_ids)
            self.assertIn("OCCURRED", global_signals[0].evidence["event_status_counts"])
            self.assertGreater(global_signals[0].evidence["xau_effective_score"], 0.0)
            self.assertGreater(iran_signals[0].evidence["herat_effective_score"], 0.0)
            self.assertIn(
                iran_signals[0].evidence["dominant_ladder"],
                (
                    "L1_RHETORIC",
                    "L2_SIGNAL_TALKS",
                    "L3_POLICY_ACTION",
                    "L4_KINETIC_CLOSURE",
                ),
            )


if __name__ == "__main__":
    unittest.main()
