"""Tests for the Phase P2 shadow-only 3-factor structural challenger."""

from __future__ import annotations

from datetime import datetime, timezone
import json
import math
from pathlib import Path
import shutil
import sqlite3
import subprocess
import tempfile
import unittest

from core.market_intelligence.pod_dashboard_html import render_pod_scenarios_page
from core.market_intelligence.pod_dashboard_reader import load_pod_scenarios_payload
from core.market_intelligence.pod_orchestrator import central_p2_shadow as p2

REPO_ROOT = Path(__file__).resolve().parents[1]
ABSHODEH = 100_000_000.0
HERAT = 290_000.0
XAUUSD = 3_700.0
PARITY = XAUUSD * HERAT * p2.MESGHAL_PER_OUNCE_FACTOR


def _utc_epoch(year: int, month: int, day: int, hour: int, minute: int = 0) -> int:
    return int(datetime(year, month, day, hour, minute, tzinfo=timezone.utc).timestamp())


def _pack(horizon: str, minutes: int, tick: int, delta: float) -> dict:
    return {
        "horizon": horizon,
        "minutes": minutes,
        "tick_epoch": tick,
        "target_epoch": tick + minutes * 60,
        "crosses_overnight": False,
        "origin_abshodeh_toman": ABSHODEH,
        "origin_parity_toman": PARITY,
        "origin_herat_toman": HERAT,
        "origin_xauusd": XAUUSD,
        "start_bubble_bps": 10_000.0 * (ABSHODEH / PARITY - 1.0),
        "market_regime": "CALM_RANGE",
        "consensus_direction": "UP",
        "scenarios": [
            {
                "scenario_id": "SCENARIO_A_MAIN",
                "target_price_toman": ABSHODEH + delta,
                "direction": "UP",
                "probability": 0.6,
                "p10_price_toman": ABSHODEH - 200_000.0,
                "p90_price_toman": ABSHODEH + 900_000.0,
            },
            {
                "scenario_id": "SCENARIO_B_ALTERNATIVE",
                "target_price_toman": ABSHODEH,
                "direction": "RANGE",
                "probability": 0.4,
            },
        ],
    }


def _snapshot(tick: int, *, vol_scale: float = 1.0, shock: float = 1.0) -> dict:
    return {
        "schema_version": "pod_bus_v2",
        "tick_epoch": tick,
        "market_snapshot": {
            "origin_abshodeh_toman": ABSHODEH,
            "origin_parity_toman": PARITY,
            "parity_valid": True,
            "origin_herat_toman": HERAT,
            "origin_xauusd": XAUUSD,
            "start_bubble_bps": 10_000.0 * (ABSHODEH / PARITY - 1.0),
            "market_regime": "CALM_RANGE",
            "vol_scale": vol_scale,
            "news_shock_multiplier": shock,
        },
        "packs": [
            _pack("30m", 30, tick, 300_000.0),
            _pack("60m", 60, tick, 600_000.0),
            _pack("240m", 240, tick, 2_400_000.0),
        ],
    }


def _signal(
    pod: str,
    horizon: str,
    *,
    pred_bps: float = 0.0,
    p10_bps: float | None = None,
    p90_bps: float | None = None,
    confidence: float = 0.5,
    status: str = "OK",
    evidence: dict | None = None,
) -> dict:
    return {
        "pod_name": pod,
        "horizon": horizon,
        "status": status,
        "pred_bps": pred_bps,
        "p10_bps": pred_bps if p10_bps is None else p10_bps,
        "p90_bps": pred_bps if p90_bps is None else p90_bps,
        "confidence": confidence,
        "evidence": evidence or {},
    }


def _create_ohlcv(path: Path, bars: list[tuple[str, int, float]]) -> None:
    conn = sqlite3.connect(str(path))
    conn.execute(
        """
        CREATE TABLE rollup_bars (
            timeframe TEXT NOT NULL,
            series_code TEXT NOT NULL,
            bar_epoch INTEGER NOT NULL,
            open REAL, high REAL, low REAL, close REAL,
            tick_count INTEGER,
            PRIMARY KEY (timeframe, series_code, bar_epoch)
        )
        """
    )
    for series_code, bar_epoch, close in bars:
        conn.execute(
            "INSERT INTO rollup_bars VALUES ('5m', ?, ?, ?, ?, ?, ?, 10)",
            (series_code, int(bar_epoch), close, close, close, close),
        )
    conn.commit()
    conn.close()


def _read_outcomes(db_path: Path) -> dict[tuple[int, str], sqlite3.Row]:
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute("SELECT * FROM p2_shadow_outcomes").fetchall()
    finally:
        conn.close()
    return {(int(row["tick_epoch"]), str(row["horizon"])): row for row in rows}


def _read_predictions(db_path: Path) -> dict[tuple[int, str], sqlite3.Row]:
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute("SELECT * FROM p2_shadow_predictions").fetchall()
    finally:
        conn.close()
    return {(int(row["tick_epoch"]), str(row["horizon"])): row for row in rows}
class P2PureStdlibTests(unittest.TestCase):
    """The whole P2 surface must import under the system interpreter."""

    def test_pure_stdlib_import(self) -> None:
        result = subprocess.run(
            [
                "/usr/bin/python3",
                "-c",
                "import core.market_intelligence.pod_orchestrator.central_p2_shadow",
            ],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        for banned in ("numpy", "pandas", "lightgbm", "scipy", "requests", "httpx"):
            self.assertNotIn(banned, result.stderr)


class P2UnmutationTests(unittest.TestCase):
    """The layer-1 payload is strictly read-only."""

    def test_layer1_payload_strictly_unmutated(self) -> None:
        t0 = _utc_epoch(2026, 12, 16, 8, 0)
        snapshot = _snapshot(t0)
        signals = [
            _signal("price_anchor_pod", "60m", pred_bps=8.0),
            _signal("bubble_pod", "60m", pred_bps=4.0),
            _signal("herat_pod", "60m", pred_bps=3.0),
            _signal("structure_global_pod", "60m", pred_bps=5.0),
        ]
        before = json.dumps(snapshot, sort_keys=True)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ohlcv = root / "ohlcv.sqlite3"
            _create_ohlcv(ohlcv, [])
            dash = p2.run_p2_shadow_cycle(
                snapshot,
                signals,
                db_path=root / "p2.sqlite3",
                latest_json_path=root / "p2.json",
                ohlcv_db_path=ohlcv,
                now_epoch=t0,
            )
            self.assertTrue(dash["available"])
            self.assertTrue((root / "p2.json").exists())
        self.assertEqual(before, json.dumps(snapshot, sort_keys=True))
        self.assertEqual(
            before,
            json.dumps(_snapshot(t0), sort_keys=True),
        )


class P2EmpiricalResidualTests(unittest.TestCase):
    """Empirical joint residuals preserve the negative Herat-Bubble link."""

    @staticmethod
    def _bars(tick: int, *, future: bool = False) -> list[tuple[str, int, float]]:
        bars: list[tuple[str, int, float]] = []
        count = 70
        for index in range(count):
            close_epoch = tick - (count - index) * 300
            wave = 0.004 * math.sin(index / 2.5)
            herat = HERAT * math.exp(wave)
            parity = XAUUSD * herat * p2.MESGHAL_PER_OUNCE_FACTOR
            bubble = -0.9 * wave
            abshodeh = parity * (1.0 + bubble)
            bars.append((p2.ABSHODEH_SERIES, close_epoch - 300, abshodeh))
            bars.append((p2.HERAT_SERIES, close_epoch - 300, herat))
            bars.append((p2.XAU_SERIES, close_epoch - 300, XAUUSD))
        if future:
            for offset in (300, 600, 900):
                bars.append((p2.ABSHODEH_SERIES, tick + offset - 300, 1.0))
                bars.append((p2.HERAT_SERIES, tick + offset - 300, 1_000_000.0))
                bars.append((p2.XAU_SERIES, tick + offset - 300, 50_000.0))
        return bars

    def test_empirical_joint_residuals_preserve_negative_herat_bubble_corr(self) -> None:
        tick = _utc_epoch(2026, 12, 16, 12, 0)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            clean = root / "clean.sqlite3"
            noisy = root / "noisy.sqlite3"
            _create_ohlcv(clean, self._bars(tick))
            _create_ohlcv(noisy, self._bars(tick, future=True))
            triples, corr = p2.load_empirical_factor_residuals(
                clean, tick_epoch=tick, horizon="30m"
            )
            noisy_triples, noisy_corr = p2.load_empirical_factor_residuals(
                noisy, tick_epoch=tick, horizon="30m"
            )
        self.assertGreaterEqual(len(triples), p2.P2_MIN_EMPIRICAL_SAMPLES)
        self.assertIsNotNone(corr)
        self.assertLess(float(corr), -0.5)
        self.assertEqual(len(triples), len(noisy_triples))
        self.assertAlmostEqual(float(corr), float(noisy_corr), places=9)
        for triple in triples:
            self.assertEqual(len(triple), 3)
            for value in triple:
                self.assertTrue(math.isfinite(value))


class P2XauClosedTests(unittest.TestCase):
    """A closed global XAU market zeroes the XAU factor and its variance."""

    def test_xau_closed_weekend_zeros_xau_factor_and_variance(self) -> None:
        saturday = _utc_epoch(2026, 12, 19, 8, 0)  # Saturday UTC
        self.assertFalse(p2.is_global_xau_market_open(saturday))
        snapshot = _snapshot(saturday)
        signals = [
            _signal("structure_global_pod", horizon, pred_bps=45.0)
            for horizon in ("30m", "60m", "240m")
        ] + [
            _signal("bubble_pod", horizon, pred_bps=2.0)
            for horizon in ("30m", "60m", "240m")
        ]
        result = p2.synthesize_p2_shadow(snapshot, signals, now_epoch=saturday)
        weekday = _utc_epoch(2026, 12, 16, 8, 0)
        open_result = p2.synthesize_p2_shadow(
            _snapshot(weekday), signals, now_epoch=weekday
        )
        for horizon in ("30m", "60m", "240m"):
            block = result["horizons"][horizon]
            self.assertEqual(block["factor_xau_bps"], 0.0)
            self.assertTrue(block["xau_closed_zeroed"])
            closed_width = block["p90_bps"] - block["p10_bps"]
            open_block = open_result["horizons"][horizon]
            open_width = open_block["p90_bps"] - open_block["p10_bps"]
            self.assertLess(closed_width, open_width)

class P2PathwayTests(unittest.TestCase):
    """Direct-anchor expiry, decision gate and unified-distribution invariants."""

    def test_expired_direct_anchor_falls_back_to_pure_factor(self) -> None:
        t0 = _utc_epoch(2026, 12, 16, 8, 0)
        snapshot = _snapshot(t0)
        signals = [
            _signal(
                "price_anchor_pod",
                "60m",
                pred_bps=25.0,
                evidence={"target_epoch": t0 - 60},
            ),
            _signal("bubble_pod", "60m", pred_bps=4.0),
            _signal("herat_pod", "60m", pred_bps=3.0),
            _signal("structure_global_pod", "60m", pred_bps=5.0),
        ]
        block = p2.synthesize_p2_shadow(snapshot, signals, now_epoch=t0)[
            "horizons"
        ]["60m"]
        self.assertTrue(block["direct_anchor_expired"])
        self.assertFalse(block["direct_valid"])
        self.assertEqual(block["w_direct"], 0.0)
        self.assertEqual(block["w_factor"], 1.0)
        self.assertEqual(block["p50_bps"], block["factor_p50_bps"])

    def test_abstain_vs_call_range_distinction(self) -> None:
        t0 = _utc_epoch(2026, 12, 16, 8, 0)
        quiet_signals = []
        for horizon in ("30m", "60m", "240m"):
            quiet_signals.extend(
                [
                    _signal("bubble_pod", horizon, pred_bps=0.0, confidence=0.3),
                    _signal("herat_pod", horizon, pred_bps=0.0, confidence=0.3),
                    _signal(
                        "structure_global_pod", horizon, pred_bps=0.0, confidence=0.3
                    ),
                    _signal(
                        "offer_microstructure_pod",
                        horizon,
                        pred_bps=0.0,
                        confidence=0.3,
                    ),
                ]
            )
        quiet = p2.synthesize_p2_shadow(
            _snapshot(t0, vol_scale=0.65), quiet_signals, now_epoch=t0
        )
        self.assertEqual(quiet["horizons"]["60m"]["decision_state"], "CALL_RANGE")
        self.assertEqual(quiet["horizons"]["60m"]["abstain_reason"], "")

        closed_epoch = _utc_epoch(2026, 12, 16, 0, 0)
        closed = p2.synthesize_p2_shadow(
            _snapshot(closed_epoch), quiet_signals, now_epoch=closed_epoch
        )
        self.assertEqual(closed["horizons"]["60m"]["decision_state"], "ABSTAIN")
        self.assertEqual(
            closed["horizons"]["60m"]["abstain_reason"], "TEHRAN_MARKET_CLOSED"
        )

        conflict_signals = []
        for horizon in ("30m", "60m", "240m"):
            conflict_signals.extend(
                [
                    _signal(
                        "price_anchor_pod",
                        horizon,
                        pred_bps=120.0,
                        p10_bps=110.0,
                        p90_bps=130.0,
                        confidence=0.8,
                    ),
                    _signal(
                        "bubble_pod",
                        horizon,
                        pred_bps=-120.0,
                        p10_bps=-130.0,
                        p90_bps=-110.0,
                        confidence=0.8,
                    ),
                    _signal("herat_pod", horizon, pred_bps=0.0, confidence=0.3),
                    _signal(
                        "structure_global_pod", horizon, pred_bps=0.0, confidence=0.3
                    ),
                ]
            )
        conflict = p2.synthesize_p2_shadow(
            _snapshot(t0, vol_scale=0.65), conflict_signals, now_epoch=t0
        )
        block = conflict["horizons"]["60m"]
        self.assertEqual(block["decision_state"], "ABSTAIN")
        self.assertEqual(block["abstain_reason"], "PATHWAY_DISAGREEMENT")

        night = _utc_epoch(2026, 12, 16, 17, 0)
        overnight = p2.synthesize_p2_shadow(
            _snapshot(night), quiet_signals, now_epoch=night
        )
        self.assertEqual(
            overnight["horizons"]["240m"]["abstain_reason"], "CROSSES_OVERNIGHT"
        )

    def test_unified_distribution_invariants(self) -> None:
        t0 = _utc_epoch(2026, 12, 16, 8, 0)
        signals = []
        for horizon in ("30m", "60m", "240m"):
            signals.extend(
                [
                    _signal("price_anchor_pod", horizon, pred_bps=12.0),
                    _signal("bubble_pod", horizon, pred_bps=6.0),
                    _signal("herat_pod", horizon, pred_bps=4.0),
                    _signal("structure_global_pod", horizon, pred_bps=7.0),
                ]
            )
        result = p2.synthesize_p2_shadow(_snapshot(t0), signals, now_epoch=t0)
        for horizon, block in result["horizons"].items():
            self.assertLessEqual(block["p10_bps"], block["p50_bps"], horizon)
            self.assertLessEqual(block["p50_bps"], block["p90_bps"], horizon)
            self.assertLessEqual(block["p10_toman"], block["p50_toman"], horizon)
            self.assertLessEqual(block["p50_toman"], block["p90_toman"], horizon)
            total = block["prob_up"] + block["prob_range"] + block["prob_down"]
            self.assertLess(abs(total - 1.0), 1e-6, horizon)
            self.assertGreaterEqual(
                block["p10_toman"], block["target_down_toman"] - 1e12, horizon
            )

class P2ScoringMathTests(unittest.TestCase):
    """Exact proper scoring math (Winkler 80% + multi-class Brier)."""

    def test_exact_winkler_and_event_brier_math(self) -> None:
        self.assertAlmostEqual(
            p2.winkler_interval_score(90.0, 110.0, 100.0), 20.0, places=9
        )
        self.assertAlmostEqual(
            p2.winkler_interval_score(90.0, 110.0, 80.0), 120.0, places=9
        )
        self.assertAlmostEqual(
            p2.winkler_interval_score(90.0, 110.0, 130.0), 220.0, places=9
        )
        self.assertAlmostEqual(
            p2.winkler_interval_score(110.0, 90.0, 100.0), 20.0, places=9
        )
        self.assertAlmostEqual(p2.event_brier_score(1.0, 0.0, 0.0, "UP"), 0.0)
        self.assertAlmostEqual(p2.event_brier_score(0.0, 0.0, 1.0, "UP"), 2.0)
        self.assertAlmostEqual(
            p2.event_brier_score(1.0 / 3.0, 1.0 / 3.0, 1.0 / 3.0, "RANGE"),
            (1.0 / 3.0) ** 2 + (2.0 / 3.0) ** 2 + (1.0 / 3.0) ** 2,
            places=9,
        )
        self.assertEqual(p2.classify_realized_event(10.01, 10.0), "UP")
        self.assertEqual(p2.classify_realized_event(-10.01, 10.0), "DOWN")
        self.assertEqual(p2.classify_realized_event(10.0, 10.0), "RANGE")


class P2SettlementTests(unittest.TestCase):
    """Settlement never matches a bar that closed before its target epoch."""

    def test_strictly_post_target_causal_settlement(self) -> None:
        t0 = _utc_epoch(2026, 12, 16, 8, 0)
        snapshot = _snapshot(t0)
        signals = [
            _signal("price_anchor_pod", horizon, pred_bps=10.0)
            for horizon in ("30m", "60m", "240m")
        ]
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ohlcv = root / "ohlcv.sqlite3"
            bars = []
            for series, value in (
                (p2.ABSHODEH_SERIES, ABSHODEH),
                (p2.HERAT_SERIES, HERAT),
                (p2.XAU_SERIES, XAUUSD),
            ):
                bars.append((series, t0 - 300, value))
            _create_ohlcv(ohlcv, bars)
            db = root / "p2.sqlite3"
            p2.run_p2_shadow_cycle(
                snapshot,
                signals,
                db_path=db,
                latest_json_path=root / "p2.json",
                ohlcv_db_path=ohlcv,
                now_epoch=t0,
            )
            store = p2.P2ShadowStore(db)
            # A bar that closes BEFORE the 30m target must not settle it.
            conn = sqlite3.connect(str(ohlcv))
            for series, value in (
                (p2.ABSHODEH_SERIES, ABSHODEH + 100_000.0),
                (p2.HERAT_SERIES, HERAT),
                (p2.XAU_SERIES, XAUUSD),
            ):
                conn.execute(
                    "INSERT INTO rollup_bars VALUES ('5m', ?, ?, ?, ?, ?, ?, 10)",
                    (series, t0 + 1_800 - 600, value, value, value, value),
                )
            conn.commit()
            conn.close()
            self.assertEqual(
                store.settle_matured_outcomes(ohlcv, now_epoch=t0 + 1_800 + 600), 0
            )
            self.assertEqual(_read_outcomes(db)[(t0, "30m")]["status"], "PENDING")

            # Exactly-on-target bar settles the 30m row with every field filled.
            conn = sqlite3.connect(str(ohlcv))
            for series, value in (
                (p2.ABSHODEH_SERIES, ABSHODEH + 700_000.0),
                (p2.HERAT_SERIES, HERAT),
                (p2.XAU_SERIES, XAUUSD),
            ):
                conn.execute(
                    "INSERT INTO rollup_bars VALUES ('5m', ?, ?, ?, ?, ?, ?, 10)",
                    (series, t0 + 1_800 - 300, value, value, value, value),
                )
            conn.commit()
            conn.close()
            settled = store.settle_matured_outcomes(
                ohlcv, now_epoch=t0 + 1_800 + 600
            )
            self.assertEqual(settled, 1)
            row = _read_outcomes(db)[(t0, "30m")]
            self.assertEqual(row["status"], "SETTLED")
            self.assertEqual(int(row["matched_bar_epoch"]), t0 + 1_800)
            for column in (
                "err_unchanged_toman",
                "err_direct_toman",
                "err_v2_toman",
                "err_p2_factor_toman",
                "err_p2_combined_toman",
                "v2_winkler_80_toman",
                "p2_factor_winkler_80_toman",
                "p2_winkler_80_toman",
                "v2_event_brier",
                "p2_event_brier",
            ):
                self.assertIsNotNone(row[column], column)
            self.assertIn(str(row["actual_event"]), ("UP", "DOWN", "RANGE"))
            self.assertAlmostEqual(
                float(row["actual_ret_bps"]), 10_000.0 * (700_000.0 / ABSHODEH), places=6
            )

    def test_overnight_row_marks_market_closed(self) -> None:
        t0 = _utc_epoch(2026, 12, 16, 17, 0)  # 20:30 Tehran -> 240m crosses
        snapshot = _snapshot(t0)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ohlcv = root / "ohlcv.sqlite3"
            _create_ohlcv(
                ohlcv, [(p2.ABSHODEH_SERIES, t0 - 300, ABSHODEH)]
            )
            db = root / "p2.sqlite3"
            p2.run_p2_shadow_cycle(
                snapshot,
                [_signal("bubble_pod", "240m", pred_bps=5.0)],
                db_path=db,
                latest_json_path=root / "p2.json",
                ohlcv_db_path=ohlcv,
                now_epoch=t0,
            )
            self.assertEqual(
                int(_read_predictions(db)[(t0, "240m")]["crosses_overnight"]), 1
            )
            settled = p2.P2ShadowStore(db).settle_matured_outcomes(
                ohlcv, now_epoch=t0 + 14_400 + 600
            )
            self.assertGreaterEqual(settled, 1)
            row = _read_outcomes(db)[(t0, "240m")]
            self.assertEqual(row["status"], "MARKET_CLOSED")
            self.assertIsNone(row["actual_ret_bps"])

class P2AdaptiveWeightTests(unittest.TestCase):
    """Inverse-MAE pathway weighting (shrunk toward the 0.50 prior)."""

    @staticmethod
    def _seed(db_path: Path, errors: list[tuple[float, float]]) -> None:
        store = p2.P2ShadowStore(db_path)
        store.init_schema()
        conn = sqlite3.connect(str(db_path))
        try:
            for index, (err_direct, err_factor) in enumerate(errors):
                conn.execute(
                    """
                    INSERT OR REPLACE INTO p2_shadow_outcomes (
                        tick_epoch, horizon, target_epoch, status,
                        err_direct_toman, err_p2_factor_toman
                    ) VALUES (?, '60m', ?, 'SETTLED', ?, ?)
                    """,
                    (1_000 + index, 2_000 + index, err_direct, err_factor),
                )
            conn.commit()
        finally:
            conn.close()

    def test_adaptive_inverse_mae_weighting(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            better_direct = root / "direct.sqlite3"
            self._seed(better_direct, [(10_000.0, 100_000.0)] * 40)
            weights = p2.P2ShadowStore(better_direct).compute_adaptive_weights()
            self.assertGreater(weights["60m"], 0.55)

            better_factor = root / "factor.sqlite3"
            self._seed(better_factor, [(100_000.0, 10_000.0)] * 40)
            weights = p2.P2ShadowStore(better_factor).compute_adaptive_weights()
            self.assertLess(weights["60m"], 0.45)

            empty = root / "missing.sqlite3"
            weights = p2.P2ShadowStore(empty).compute_adaptive_weights()
            self.assertEqual(weights["60m"], p2.P2_ADAPTIVE_PRIOR_WEIGHT)


class P2DashboardIntegrationTests(unittest.TestCase):
    """Read-only dashboard plumbing (reader block, panel, JS syntax)."""

    def test_dashboard_reader_and_html_render_and_js_syntax(self) -> None:
        t0 = _utc_epoch(2026, 12, 16, 8, 0)
        snapshot = _snapshot(t0)
        signals = [
            _signal("price_anchor_pod", horizon, pred_bps=9.0)
            for horizon in ("30m", "60m", "240m")
        ]
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pod_dir = root / "pod-orchestrator"
            pod_dir.mkdir()
            ohlcv = root / "ohlcv.sqlite3"
            _create_ohlcv(
                ohlcv, [(p2.ABSHODEH_SERIES, t0 - 300, ABSHODEH)]
            )
            dash = p2.run_p2_shadow_cycle(
                snapshot,
                signals,
                db_path=pod_dir / p2.DEFAULT_P2_SHADOW_DB.name,
                latest_json_path=pod_dir / p2.DEFAULT_P2_SHADOW_LATEST_JSON.name,
                ohlcv_db_path=ohlcv,
                now_epoch=t0,
            )
            self.assertTrue(dash["available"])
            payload = load_pod_scenarios_payload(pod_dir)
            block = payload["p2_shadow"]
            self.assertTrue(block["available"])
            self.assertIn("30m", block["latest_by_horizon"])
            self.assertAlmostEqual(
                float(block["latest_by_horizon"]["60m"]["p50_bps"]),
                float(dash["latest_by_horizon"]["60m"]["p50_bps"]),
                places=6,
            )
            self.assertEqual(block["promotion_gate"]["min_settled_required"], 120)
            page = render_pod_scenarios_page(
                "/estimate/pod-scenarios/data.json",
                payload,
                home_url="/estimate/bubble-shadow",
            )
        self.assertIn("pod-p2-shadow-panel", page)
        self.assertIn("claude_haiku_blind", page)
        self.assertEqual(page.count("</script>"), 1)

        node = shutil.which("node")
        if not node:
            return
        script = page.split("<script>", 1)[1].split("</script>", 1)[0]
        script_path = Path(tempfile.mkdtemp(prefix="p2-shadow-js-")) / "p2.js"
        self.addCleanup(shutil.rmtree, script_path.parent, True)
        script_path.write_text(script, encoding="utf-8")
        result = subprocess.run(
            [node, "--check", str(script_path)],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_audit_regressions_fallback_epoch_ties_and_proper_gate(self) -> None:
        t0 = _utc_epoch(2026, 12, 16, 8, 0)
        no_tick = _snapshot(t0)
        no_tick["tick_epoch"] = 0
        for pack in no_tick["packs"]:
            pack["tick_epoch"] = 0
        syn = p2.synthesize_p2_shadow(
            no_tick,
            [_signal("price_anchor_pod", "60m", pred_bps=0.0)],
            now_epoch=t0,
        )
        self.assertEqual(syn["tick_epoch"], t0)
        self.assertTrue(syn["snapshot"]["tehran_open"])
        self.assertEqual(syn["horizons"]["60m"]["target_epoch"], t0 + 3_600)

        # Proper-score promotion gate must require mean MAE, Winkler, and Brier improvement.
        rows = [{"target_epoch": t0 + i * 86_400} for i in range(6)] * 25
        passing_overall = {
            "mae_p2_combined_toman": 120_000.0,
            "mae_v2_toman": 150_000.0,
            "winkler_p2_toman": 400_000.0,
            "winkler_v2_toman": 500_000.0,
            "brier_p2": 0.31,
            "brier_v2": 0.35,
            "coverage_p2_pct": 80.0,
        }
        gate_pass = p2._promotion_gate(rows, passing_overall)
        self.assertEqual(gate_pass["status"], "PASS")
        worse_winkler = dict(passing_overall, winkler_p2_toman=650_000.0)
        gate_fail = p2._promotion_gate(rows, worse_winkler)
        self.assertEqual(gate_fail["status"], "PENDING")
        self.assertFalse(gate_fail["checks"]["winkler_beats_v2"]["passed"])


