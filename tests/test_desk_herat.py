"""Tests for the V3.2 Phase 2 Herat FX Desk (``desk_herat.py``)."""

from __future__ import annotations

from datetime import datetime, timezone
import importlib.util
import json
import math
from pathlib import Path
import sqlite3
import subprocess
import tempfile
import unittest

from core.market_intelligence.macro_calendar_engine import (
    MacroCalendarStore,
    build_calendar_event,
)
from core.market_intelligence.pod_orchestrator import desk_herat as dh
from core.market_intelligence.pod_orchestrator import eval_ledger as el

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPT_PATH = REPO_ROOT / "scripts" / "run_pod_orchestrator.py"
HAVE_NUMPY = importlib.util.find_spec("numpy") is not None
HORIZON_SECONDS = {"30m": 1_800, "60m": 3_600, "240m": 14_400}
HERAT_TOMAN = 92_000.0


def _utc(year: int, month: int, day: int, hour: int, minute: int = 0) -> int:
    return int(datetime(year, month, day, hour, minute, tzinfo=timezone.utc).timestamp())


def _clocks(tick: int, *, origin: int | None = None) -> dict[str, dict[str, object]]:
    """Clock dicts with an empty ``herat_state`` so the desk classifies itself."""

    start = int(tick if origin is None else origin)
    return {
        horizon: {
            "tick_epoch": int(tick),
            "horizon": horizon,
            "origin_bar_epoch": start,
            "target_epoch": start + seconds,
            "tehran_date": "",
            "herat_state": "",
        }
        for horizon, seconds in HORIZON_SECONDS.items()
    }


def _signal(
    pod: str,
    horizon: str,
    tick: int,
    *,
    pred_bps: float = 0.0,
    p10_bps: float = -12.0,
    p90_bps: float = 12.0,
    confidence: float = 0.6,
    evidence: dict | None = None,
    status: str = "OK",
    source_bar_epoch: int = 0,
) -> dict:
    payload = dict(evidence or {})
    payload.setdefault("target_epoch", int(tick) + HORIZON_SECONDS[horizon])
    return {
        "pod_name": pod,
        "horizon": horizon,
        "status": status,
        "pred_bps": float(pred_bps),
        "p10_bps": float(p10_bps),
        "p90_bps": float(p90_bps),
        "confidence": float(confidence),
        "source_bar_epoch": int(source_bar_epoch),
        "evidence": payload,
    }
def _herat_pod_signals(
    tick: int,
    *,
    ta_v1_ens_bps: float = 18.0,
    patterns: list[dict] | None = None,
    tom_minus_cash_bps: float = 0.0,
    tom_minus_today_bps: float = 0.0,
    today_age_sec: int = 600,
    all3: float = 0.0,
    tom_cvd_z: float = 0.0,
    cash_bs: float = 0.0,
    usdt_lead: float = 0.0,
    usdt_ret: float = 0.0,
    usdt_gap: float = 0.0,
    horizons: tuple[str, ...] = ("30m", "60m", "240m"),
) -> list[dict]:
    return [
        _signal(
            "herat_pod",
            horizon,
            tick,
            evidence={
                "ta_v1_ens_bps": float(ta_v1_ens_bps),
                "ta_v1_rule_bps": 0.6 * float(ta_v1_ens_bps),
                "active_patterns": [dict(item) for item in (patterns or [])],
                "tom_minus_cash_bps": float(tom_minus_cash_bps),
                "tom_minus_today_bps": float(tom_minus_today_bps),
                "today_age_sec": int(today_age_sec),
                "all3_log_buy_sell_1h": float(all3),
                "tom_cvd_1h_z": float(tom_cvd_z),
                "cash_bs_imb_1h": float(cash_bs),
                "usdt_lead_diff_1h": float(usdt_lead),
                "usdt_ret_1h_bps": float(usdt_ret),
                "usdt_overnight_gap_bps": float(usdt_gap),
            },
            source_bar_epoch=tick - 300,
        )
        for horizon in horizons
    ]


def _iran_news_signals(
    tick: int,
    *,
    effective: float = 0.5,
    ladder: str = "L3_POLICY_ACTION",
    age_min: float = 10.0,
    tape_bps: float = 22.0,
    tape_status: str = "TAPE_CONFIRMED",
    event_status: str = "OCCURRED",
    tape_confirmed: int = 1,
    priced_in: int = 0,
    shock: float = 1.0,
    bazaar_closure: bool = False,
    extra_status: dict | None = None,
    horizons: tuple[str, ...] = ("30m", "60m", "240m"),
) -> list[dict]:
    status_counts = {event_status: 1}
    for key, value in dict(extra_status or {}).items():
        status_counts[key] = value
    return [
        _signal(
            "iran_news_pod",
            horizon,
            tick,
            pred_bps=effective * 20.0,
            confidence=0.6,
            source_bar_epoch=tick - 600,
            evidence={
                "herat_effective_score": float(effective),
                "effective_score": float(effective),
                "dominant_ladder": ladder,
                "tape_confirmed_count": int(tape_confirmed),
                "priced_in_filtered_count": int(priced_in),
                "neutral_moved_count": 0,
                "event_status_counts": status_counts,
                "shock_band_multiplier": float(shock),
                "bazaar_closure_alert": bool(bazaar_closure),
                "top_catalysts": [
                    {
                        "title": "Herat FX headline",
                        "action_ladder": ladder,
                        "tape_status": tape_status,
                        "tape_bps": float(tape_bps),
                        "effective_score": float(effective),
                        "age_min": float(age_min),
                        "event_status": event_status,
                    }
                ],
            },
        )
        for horizon in horizons
    ]


def _create_ohlcv(
    path: Path,
    bars: list[tuple[str, int, float, float, float]],
) -> None:
    """``(series_code, close_epoch, close, buy_count, sell_count)`` rows."""

    conn = sqlite3.connect(str(path))
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS rollup_bars (
            timeframe TEXT NOT NULL,
            series_code TEXT NOT NULL,
            bar_epoch INTEGER NOT NULL,
            open REAL, high REAL, low REAL, close REAL,
            tick_count INTEGER,
            buy_count INTEGER DEFAULT 0,
            sell_count INTEGER DEFAULT 0,
            PRIMARY KEY (timeframe, series_code, bar_epoch)
        )
        """
    )
    conn.executemany(
        "INSERT OR REPLACE INTO rollup_bars "
        "(timeframe, series_code, bar_epoch, open, high, low, close, "
        "buy_count, sell_count) VALUES ('5m', ?, ?, ?, ?, ?, ?, ?, ?)",
        [
            (
                series,
                int(close_epoch) - 300,
                float(close),
                float(close),
                float(close),
                float(close),
                float(buy),
                float(sell),
            )
            for series, close_epoch, close, buy, sell in bars
        ],
    )
    conn.commit()
    conn.close()


def _herat_bar(close_epoch: int, close: float) -> tuple[str, int, float, float, float]:
    return (el.HERAT_SERIES, int(close_epoch), float(close), 10.0, 10.0)


def _usdt_bar(close_epoch: int, close: float) -> tuple[str, int, float, float, float]:
    return ("USDT_IRT", int(close_epoch), float(close), 10.0, 10.0)


def _write_macro_calendar(path: Path, events: list[dict], observed_epoch: int) -> None:
    store = MacroCalendarStore(path)
    store.init_schema()
    store.upsert_events(events, observed_epoch)
    store.close()
class PureStdlibImportTests(unittest.TestCase):
    """The desk must import under the system interpreter with no numpy."""

    def test_desk_herat_imports_pure_stdlib(self) -> None:
        completed = subprocess.run(
            [
                "/usr/bin/python3",
                "-c",
                "import core.market_intelligence.pod_orchestrator.desk_herat;"
                " print('STDLIB_OK')",
            ],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertIn("STDLIB_OK", completed.stdout)

    def test_no_forbidden_imports_in_module_source(self) -> None:
        source = (
            REPO_ROOT
            / "core"
            / "market_intelligence"
            / "pod_orchestrator"
            / "desk_herat.py"
        ).read_text(encoding="utf-8")
        for forbidden in (
            "import numpy",
            "import pandas",
            "import scipy",
            "import lightgbm",
            "import requests",
            "import httpx",
            "pod_orchestrator.bus",
            "from .bus",
            "herat_pattern_ta_v2",
            "HERAT_TRADES",
        ):
            self.assertNotIn(forbidden, source)


class BranchOrthogonalityTests(unittest.TestCase):
    """The three branches must be genuinely orthogonal (no leakage)."""

    def test_pure_ta_ignores_patterns_usdt_and_news(self) -> None:
        tick = _utc(2026, 12, 15, 10, 0)
        baseline = (
            _herat_pod_signals(tick, ta_v1_ens_bps=18.0)
            + _iran_news_signals(tick, effective=0.5)
        )
        flipped = (
            _herat_pod_signals(
                tick,
                ta_v1_ens_bps=18.0,
                patterns=[
                    {"code": "bear_all3_sell_dominance"},
                    {"code": "bull_usdt_lead_up"},
                ],
                tom_minus_cash_bps=-40.0,
                tom_minus_today_bps=-25.0,
                all3=-0.9,
                tom_cvd_z=-1.4,
                cash_bs=-0.5,
                usdt_lead=-20.0,
                usdt_ret=-25.0,
                usdt_gap=-30.0,
            )
            + _iran_news_signals(
                tick, effective=-0.7, ladder="L4_KINETIC_CLOSURE", tape_bps=-25.0
            )
        )
        first = dh.synthesize_herat_desk(
            baseline, tick_epoch=tick, clocks=_clocks(tick)
        ).horizons["60m"].ta_branch
        second = dh.synthesize_herat_desk(
            flipped, tick_epoch=tick, clocks=_clocks(tick)
        ).horizons["60m"].ta_branch
        self.assertTrue(first.available and second.available)
        self.assertEqual(first.p50_bps, second.p50_bps)
        self.assertEqual(first.p10_bps, second.p10_bps)
        self.assertEqual(first.p90_bps, second.p90_bps)
        self.assertEqual(first.meta["source_kind"], "HERAT_POD_TA_V1_FALLBACK")
        self.assertEqual(
            first.meta["orthogonality_audit"],
            "PURE_OHLCV_NO_PATTERNS_NO_USDT_NO_NEWS",
        )
    def test_pure_ta_prefers_snapshot_then_closed_ohlcv(self) -> None:
        tick = _utc(2026, 12, 15, 10, 0)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            snapshot = root / "ta_snapshot.json"
            snapshot.write_text(
                json.dumps(
                    {
                        "generated_at_epoch": tick - 120,
                        "assets": {
                            "HERAT_PAPER_TOMORROW|15m": {
                                "timestamp": tick - 120,
                                "latest_close": HERAT_TOMAN,
                                "regime": "TRENDING_UP",
                                "forecasts": {
                                    "H4": {"ret_p50_bps": 12.0},
                                    "H16": {"ret_p50_bps": 22.0},
                                },
                                "support_zones": [],
                                "resistance_zones": [],
                            }
                        },
                    }
                ),
                encoding="utf-8",
            )
            fresh = dh.synthesize_herat_desk(
                _herat_pod_signals(tick, ta_v1_ens_bps=-40.0),
                tick_epoch=tick,
                clocks=_clocks(tick),
                ta_snapshot_path=snapshot,
            ).horizons["60m"].ta_branch
            self.assertEqual(fresh.meta["source_kind"], "TA_SNAPSHOT")
            self.assertGreater(fresh.p50_bps, 0.0)
            self.assertAlmostEqual(fresh.meta["raw_p50_bps"], 12.0, places=3)

            # Stale snapshot + closed OHLCV bars -> OHLCV_DIRECT (never the pod).
            stale = root / "stale_snapshot.json"
            payload = json.loads(snapshot.read_text(encoding="utf-8"))
            payload["assets"]["HERAT_PAPER_TOMORROW|15m"]["timestamp"] = tick - 7_200
            payload["generated_at_epoch"] = tick - 7_200
            stale.write_text(json.dumps(payload), encoding="utf-8")
            ohlcv = root / "ohlcv.sqlite3"
            bars = [
                _herat_bar(
                    tick - 300 * (40 - index),
                    HERAT_TOMAN * (1.0 + 0.0002 * index),
                )
                for index in range(40)
            ]
            _create_ohlcv(ohlcv, bars)
            ohlcv_branch = dh.synthesize_herat_desk(
                _herat_pod_signals(
                    tick,
                    ta_v1_ens_bps=99.0,
                    patterns=[{"code": "bull_usdt_lead_up"}],
                    usdt_ret=40.0,
                )
                + _iran_news_signals(tick, effective=0.9),
                tick_epoch=tick,
                clocks=_clocks(tick),
                ta_snapshot_path=stale,
                ohlcv_db_path=ohlcv,
            ).horizons["60m"].ta_branch
            self.assertEqual(ohlcv_branch.meta["source_kind"], "OHLCV_DIRECT")
            self.assertGreater(ohlcv_branch.p50_bps, 0.0)
            self.assertAlmostEqual(
                ohlcv_branch.p50_bps,
                el.simple_to_log_bps(
                    ohlcv_branch.meta["raw_p50_bps"]
                    * dh._prior_map(
                        dh.HERAT_DESK_DEFAULT_PRIORS, "ta_shrinkage"
                    )["60m"]
                ),
                places=3,
            )
    def test_pattern_branch_excludes_pure_ta_pattern_codes(self) -> None:
        tick = _utc(2026, 12, 15, 10, 0)
        ta_only_patterns = dh.synthesize_herat_desk(
            _herat_pod_signals(
                tick,
                patterns=[
                    {"code": "bull_mtf_confluence"},
                    {"code": "bull_pdl_sweep_or_squeeze"},
                ],
            ),
            tick_epoch=tick,
            clocks=_clocks(tick),
        ).horizons["60m"].pattern_usdt_branch
        self.assertTrue(ta_only_patterns.available)
        self.assertEqual(ta_only_patterns.p50_bps, 0.0)
        self.assertEqual(
            sorted(ta_only_patterns.meta["excluded_ta_patterns"]),
            ["bull_mtf_confluence", "bull_pdl_sweep_or_squeeze"],
        )
        self.assertEqual(ta_only_patterns.meta["active_behavioral_patterns"], [])

        behavioural = dh.synthesize_herat_desk(
            _herat_pod_signals(
                tick,
                patterns=[
                    {"code": "bull_tom_cash_premium"},
                    {"code": "bull_all3_buy_dominance"},
                ],
            ),
            tick_epoch=tick,
            clocks=_clocks(tick),
        ).horizons["60m"].pattern_usdt_branch
        self.assertGreater(behavioural.p50_bps, 0.0)
        self.assertEqual(
            behavioural.meta["active_behavioral_patterns"],
            ["bull_tom_cash_premium", "bull_all3_buy_dominance"],
        )
        self.assertEqual(
            behavioural.meta["orthogonality_audit"],
            "PATTERNS_SPREADS_ORDERFLOW_USDT_ONLY",
        )

    def test_pattern_branch_ignores_stale_today_spread(self) -> None:
        tick = _utc(2026, 12, 15, 10, 0)
        fresh = dh.synthesize_herat_desk(
            _herat_pod_signals(
                tick,
                patterns=[{"code": "bull_tom_today_premium"}],
                tom_minus_today_bps=120.0,
                today_age_sec=600,
            ),
            tick_epoch=tick,
            clocks=_clocks(tick),
        ).horizons["60m"].pattern_usdt_branch
        stale = dh.synthesize_herat_desk(
            _herat_pod_signals(
                tick,
                patterns=[{"code": "bull_tom_today_premium"}],
                tom_minus_today_bps=120.0,
                today_age_sec=dh.HERAT_DESK_DEFAULT_PRIORS["today_max_age_sec"] + 60,
            ),
            tick_epoch=tick,
            clocks=_clocks(tick),
        ).horizons["60m"].pattern_usdt_branch
        self.assertTrue(fresh.meta["today_included"])
        self.assertFalse(stale.meta["today_included"])
        self.assertGreater(fresh.p50_bps, stale.p50_bps)
        # ``clip(0.12 * 120, -5, 5) = 5`` bps is the only spread difference.
        self.assertAlmostEqual(
            fresh.meta["combined_bps"] - stale.meta["combined_bps"], 5.0, places=6
        )
        self.assertAlmostEqual(
            fresh.p50_bps - stale.p50_bps,
            el.simple_to_log_bps(5.0),
            delta=0.01,
        )

    def test_pattern_branch_never_moves_when_news_flips(self) -> None:
        tick = _utc(2026, 12, 15, 10, 0)
        pod = _herat_pod_signals(
            tick,
            patterns=[{"code": "bull_tom_cash_premium"}],
            tom_minus_cash_bps=30.0,
            all3=0.5,
            tom_cvd_z=0.9,
            usdt_lead=8.0,
        )
        bullish_news = dh.synthesize_herat_desk(
            pod + _iran_news_signals(tick, effective=0.7),
            tick_epoch=tick,
            clocks=_clocks(tick),
        ).horizons["60m"].pattern_usdt_branch
        bearish_news = dh.synthesize_herat_desk(
            pod + _iran_news_signals(tick, effective=-0.7, ladder="L4_KINETIC_CLOSURE"),
            tick_epoch=tick,
            clocks=_clocks(tick),
        ).horizons["60m"].pattern_usdt_branch
        self.assertEqual(bullish_news.p50_bps, bearish_news.p50_bps)
        self.assertEqual(bullish_news.p10_bps, bearish_news.p10_bps)
        self.assertEqual(bullish_news.p90_bps, bearish_news.p90_bps)

    def test_news_branch_reacts_only_to_iran_news(self) -> None:
        tick = _utc(2026, 12, 15, 10, 0)
        pod = _herat_pod_signals(
            tick,
            ta_v1_ens_bps=-30.0,
            patterns=[{"code": "bear_all3_sell_dominance"}],
            usdt_lead=-15.0,
        )
        up = dh.synthesize_herat_desk(
            pod + _iran_news_signals(tick, effective=0.6),
            tick_epoch=tick,
            clocks=_clocks(tick),
        ).horizons["60m"].news_branch
        down = dh.synthesize_herat_desk(
            pod + _iran_news_signals(tick, effective=-0.6),
            tick_epoch=tick,
            clocks=_clocks(tick),
        ).horizons["60m"].news_branch
        self.assertGreater(up.p50_bps, 0.0)
        self.assertLess(down.p50_bps, 0.0)
        self.assertAlmostEqual(up.p10_bps, -down.p90_bps, delta=0.1)

    def test_missing_news_pod_marks_branch_unavailable(self) -> None:
        tick = _utc(2026, 12, 15, 10, 0)
        verdict = dh.synthesize_herat_desk(
            _herat_pod_signals(tick), tick_epoch=tick, clocks=_clocks(tick)
        ).horizons["60m"]
        self.assertFalse(verdict.news_branch.available)
        self.assertEqual(verdict.news_branch.abstain_reason, "NEWS_SIGNAL_UNAVAILABLE")
class SharedSourceAttributionTests(unittest.TestCase):
    """``USDT_IMPULSE`` / ``ME_KINETIC_SHARED`` attribution + anti-double-count."""

    def test_usdt_impulse_trims_without_shrinking_sigma(self) -> None:
        tick = _utc(2026, 12, 15, 10, 0)
        usdt_base = 42_000.0
        with tempfile.TemporaryDirectory() as tmp:
            ohlcv = Path(tmp) / "ohlcv.sqlite3"
            moved = usdt_base * math.exp(22.0 / 10_000.0)
            _create_ohlcv(
                ohlcv,
                [
                    _usdt_bar(tick - 1_200, usdt_base),
                    _usdt_bar(tick - 900, usdt_base),
                    _usdt_bar(tick - 300, usdt_base * 1.0005),
                    _usdt_bar(tick, moved),
                ],
            )
            signals = _herat_pod_signals(
                tick,
                patterns=[{"code": "bull_tom_cash_premium"}],
                tom_minus_cash_bps=12.0,
                usdt_lead=15.0,
                usdt_ret=20.0,
            ) + _iran_news_signals(
                tick, effective=0.5, age_min=10.0, tape_bps=22.0
            )
            verdict = dh.synthesize_herat_desk(
                signals,
                tick_epoch=tick,
                clocks=_clocks(tick),
                ohlcv_db_path=ohlcv,
            ).horizons["60m"]
        self.assertGreaterEqual(verdict.already_realized_usdt_bps, 20.0)
        self.assertTrue(verdict.usdt_overlap_detected)
        self.assertIn("USDT_IMPULSE", verdict.shared_drivers)
        self.assertEqual(verdict.fusion_mode, "FUSED_SHARED_USDT_TRIMMED")
        fused = verdict.fused_branch
        self.assertEqual(fused.meta["fusion_mode"], "FUSED_SHARED_USDT_TRIMMED")
        self.assertGreater(fused.meta["already_realized_usdt_bps"], 20.0)
        self.assertLess(fused.meta["remaining_move_factor"], 1.0)
        # No stacking of pattern + news, and the sigma is never shrunk.
        naive = abs(verdict.pattern_usdt_branch.p50_bps) + abs(
            verdict.news_branch.p50_bps
        )
        self.assertLess(abs(fused.p50_bps), naive)
        pattern_width = (
            verdict.pattern_usdt_branch.p90_bps
            - verdict.pattern_usdt_branch.p10_bps
        )
        news_width = verdict.news_branch.p90_bps - verdict.news_branch.p10_bps
        header = verdict.ta_branch.p90_bps - verdict.ta_branch.p10_bps
        self.assertGreaterEqual(
            (fused.p90_bps - fused.p10_bps) + 0.01,
            max(pattern_width, news_width, header),
        )

    def test_me_kinetic_shared_driver_from_both_news_pods(self) -> None:
        tick = _utc(2026, 12, 15, 10, 0)
        global_signals = [
            _signal(
                "global_macro_news_pod",
                horizon,
                tick,
                evidence={
                    "xau_effective_score": 0.5,
                    "effective_score": 0.5,
                    "dominant_ladder": "L4_KINETIC_CLOSURE",
                    "tape_confirmed_count": 1,
                    "event_status_counts": {"OCCURRED": 1},
                },
                source_bar_epoch=tick - 600,
            )
            for horizon in ("30m", "60m", "240m")
        ]
        signals = (
            _herat_pod_signals(tick, ta_v1_ens_bps=8.0)
            + _iran_news_signals(tick, effective=0.30, ladder="L4_KINETIC_CLOSURE")
            + global_signals
        )
        verdict = dh.synthesize_herat_desk(
            signals, tick_epoch=tick, clocks=_clocks(tick)
        ).horizons["60m"]
        self.assertIn("ME_KINETIC_SHARED", verdict.shared_drivers)
        self.assertNotIn("USDT_IMPULSE", verdict.shared_drivers)

    def test_stale_catalyst_does_not_trigger_usdt_overlap(self) -> None:
        tick = _utc(2026, 12, 15, 10, 0)
        signals = _herat_pod_signals(
            tick,
            patterns=[{"code": "bull_tom_cash_premium"}],
            usdt_lead=15.0,
            usdt_ret=20.0,
        ) + _iran_news_signals(tick, effective=0.5, age_min=120.0)
        verdict = dh.synthesize_herat_desk(
            signals, tick_epoch=tick, clocks=_clocks(tick)
        ).horizons["60m"]
        self.assertFalse(verdict.usdt_overlap_detected)
        self.assertNotIn("USDT_IMPULSE", verdict.shared_drivers)
class HeratMarketClockTests(unittest.TestCase):
    """The exact 4-state Herat market clock gate (closed / reopen / close)."""

    def test_closed_full_horizon_zeroes_all_branches(self) -> None:
        tick = _utc(2026, 12, 15, 19, 30)  # 23:00 Tehran: Herat shut
        signals = _herat_pod_signals(tick) + _iran_news_signals(tick)
        synthesis = dh.synthesize_herat_desk(
            signals, tick_epoch=tick, clocks=_clocks(tick)
        )
        for horizon, verdict in synthesis.horizons.items():
            self.assertEqual(verdict.herat_market_state, "CLOSED_FULL_HORIZON")
            self.assertEqual(verdict.fusion_mode, "CLOSED_ZERO", horizon)
            self.assertEqual(verdict.status, "MARKET_CLOSED")
            self.assertEqual(verdict.herat_decision_regime, "HERAT_STALE_OR_CLOSED")
            self.assertEqual(verdict.active_horizon_fraction, 0.0)
            for branch in (
                verdict.fused_branch,
                verdict.minus_ta_branch,
                verdict.minus_pattern_branch,
                verdict.minus_news_branch,
            ):
                self.assertTrue(branch.available)
                self.assertEqual(branch.meta["fusion_mode"], "CLOSED_ZERO")
                self.assertEqual(branch.p10_bps, 0.0)
                self.assertEqual(branch.p50_bps, 0.0)
                self.assertEqual(branch.p90_bps, 0.0)
                self.assertEqual(branch.prob_range, 1.0)
                self.assertEqual(branch.prob_up, 0.0)
                self.assertEqual(branch.prob_down, 0.0)
                self.assertEqual(branch.decision_state, "ABSTAIN")
                self.assertEqual(
                    branch.abstain_reason, "HERAT_CLOSED_FULL_HORIZON"
                )
            for branch in (
                verdict.ta_branch,
                verdict.pattern_usdt_branch,
                verdict.news_branch,
            ):
                self.assertEqual(branch.decision_state, "ABSTAIN")
                self.assertEqual(
                    branch.abstain_reason, "HERAT_CLOSED_FULL_HORIZON"
                )

    def test_thursday_evening_and_friday_afternoon_are_closed(self) -> None:
        thursday_evening = _utc(2026, 12, 17, 15, 30)  # 19:00 Tehran Thursday
        friday_afternoon = _utc(2026, 12, 18, 11, 30)  # 15:00 Tehran Friday
        for tick in (thursday_evening, friday_afternoon):
            synthesis = dh.synthesize_herat_desk(
                _herat_pod_signals(tick) + _iran_news_signals(tick),
                tick_epoch=tick,
                clocks=_clocks(tick),
            )
            for verdict in synthesis.horizons.values():
                self.assertEqual(
                    verdict.herat_market_state, "CLOSED_FULL_HORIZON"
                )
                self.assertEqual(verdict.fusion_mode, "CLOSED_ZERO")

    def test_reopens_mid_horizon_keeps_non_zero_variance(self) -> None:
        tick = _utc(2026, 12, 15, 4, 0)  # 07:30 Tehran -> opens at 08:30
        signals = _herat_pod_signals(tick) + _iran_news_signals(tick)
        synthesis = dh.synthesize_herat_desk(
            signals, tick_epoch=tick, clocks=_clocks(tick)
        )
        verdict = synthesis.horizons["240m"]
        self.assertEqual(verdict.herat_market_state, "REOPENS_MID_HORIZON")
        self.assertEqual(verdict.fusion_mode, "REOPEN_GAP_GUARD")
        fused = verdict.fused_branch
        self.assertTrue(fused.available)
        self.assertGreater(fused.p90_bps - fused.p10_bps, 0.0)
        self.assertEqual(fused.decision_state, "ABSTAIN")
        self.assertEqual(
            fused.abstain_reason, "HERAT_REOPENS_MID_HORIZON_GAP_RISK"
        )
        self.assertEqual(verdict.herat_decision_regime, "HERAT_ABSTAIN")
        self.assertEqual(float(fused.meta["reopen_sigma_bps"]), 65.0)

        custom = dh.synthesize_herat_desk(
            signals,
            tick_epoch=tick,
            clocks=_clocks(tick),
            priors={"reopen_fallback_sigma_bps": {"240m": 77.0}},
        ).horizons["240m"]
        self.assertEqual(
            float(custom.fused_branch.meta["reopen_sigma_bps"]), 77.0
        )
    def test_empirical_reopen_sigma_uses_only_overnight_closures(self) -> None:
        pre_close = _utc(2026, 10, 5, 17, 25)  # 20:55 Tehran Monday
        bars: list[tuple[str, int, float, float, float]] = []
        for week in range(6):
            pre = pre_close + week * 7 * 86_400
            reopen = pre + 11 * 3_600 + 40 * 60  # 08:35 Tehran next day
            bars.append(_herat_bar(pre, HERAT_TOMAN))
            bars.append(_herat_bar(reopen, HERAT_TOMAN * 1.02))
            bars.append(_herat_bar(reopen + 4 * 3_600, HERAT_TOMAN * 1.02))
        origin = pre_close + 5 * 7 * 86_400 + 4 * 3_600
        with tempfile.TemporaryDirectory() as tmp:
            ohlcv = Path(tmp) / "ohlcv.sqlite3"
            _create_ohlcv(ohlcv, bars)
            sigma, gaps = dh.load_empirical_herat_reopen_sigma_bps(
                ohlcv, origin_bar_epoch=origin, horizon="240m"
            )
        self.assertGreaterEqual(gaps, 4)
        self.assertGreater(sigma, 100.0)

    def test_mid_day_outage_is_not_an_overnight_gap(self) -> None:
        bars: list[tuple[str, int, float, float, float]] = []
        for week in range(6):
            morning = _utc(2026, 10, 5, 6, 0) + week * 7 * 86_400  # 09:30 Tehran
            afternoon = morning + 5 * 3_600
            bars.append(_herat_bar(morning, HERAT_TOMAN))
            bars.append(_herat_bar(afternoon, HERAT_TOMAN * 1.03))
        origin = _utc(2026, 11, 16, 12, 0)
        with tempfile.TemporaryDirectory() as tmp:
            ohlcv = Path(tmp) / "ohlcv.sqlite3"
            _create_ohlcv(ohlcv, bars)
            sigma, gaps = dh.load_empirical_herat_reopen_sigma_bps(
                ohlcv, origin_bar_epoch=origin, horizon="240m"
            )
        self.assertEqual(gaps, 0)
        self.assertEqual(sigma, 65.0)

    def test_closes_mid_horizon_scales_mean_and_band(self) -> None:
        closing = _utc(2026, 12, 15, 16, 0)  # 19:30 Tehran, shuts at 21:00
        open_tick = _utc(2026, 12, 15, 10, 0)
        signals = (
            _herat_pod_signals(
                closing,
                ta_v1_ens_bps=20.0,
                patterns=[{"code": "bull_tom_cash_premium"}],
                tom_minus_cash_bps=20.0,
            )
            + _iran_news_signals(closing, effective=0.4)
        )
        open_signals = (
            _herat_pod_signals(
                open_tick,
                ta_v1_ens_bps=20.0,
                patterns=[{"code": "bull_tom_cash_premium"}],
                tom_minus_cash_bps=20.0,
            )
            + _iran_news_signals(open_tick, effective=0.4)
        )
        closed = dh.synthesize_herat_desk(
            signals, tick_epoch=closing, clocks=_clocks(closing)
        ).horizons["240m"]
        opened = dh.synthesize_herat_desk(
            open_signals, tick_epoch=open_tick, clocks=_clocks(open_tick)
        ).horizons["240m"]
        self.assertEqual(closed.herat_market_state, "CLOSES_MID_HORIZON")
        self.assertGreater(closed.active_horizon_fraction, 0.0)
        self.assertLess(closed.active_horizon_fraction, 1.0)
        self.assertEqual(opened.herat_market_state, "OPEN")
        self.assertGreater(closed.fused_branch.p50_bps, 0.0)
        self.assertLess(
            closed.fused_branch.p50_bps, opened.fused_branch.p50_bps
        )
        self.assertLess(
            closed.fused_branch.p90_bps - closed.fused_branch.p10_bps,
            opened.fused_branch.p90_bps - opened.fused_branch.p10_bps,
        )
class InternalDecisionGateTests(unittest.TestCase):
    """``HERAT_FLAT_CONVICTION`` vs ``HERAT_ABSTAIN`` vs ``DIRECTIONAL_CALL``."""

    def test_calm_aligned_branches_emit_flat_conviction(self) -> None:
        tick = _utc(2026, 12, 15, 10, 0)
        with tempfile.TemporaryDirectory() as tmp:
            ohlcv = Path(tmp) / "ohlcv.sqlite3"
            bars: list[tuple[str, int, float, float, float]] = []
            for index in range(40):
                close = HERAT_TOMAN * (1.0 + (0.00002 if index % 2 else -0.00002))
                bars.append(_herat_bar(tick - 300 * (40 - index), close))
            _create_ohlcv(ohlcv, bars)
            verdict = dh.synthesize_herat_desk(
                _herat_pod_signals(tick, ta_v1_ens_bps=0.0),
                tick_epoch=tick,
                clocks=_clocks(tick),
                ohlcv_db_path=ohlcv,
                ta_snapshot_path=None,
            ).horizons["60m"]
        fused = verdict.fused_branch
        self.assertEqual(fused.decision_state, "CALL_RANGE")
        self.assertEqual(verdict.herat_decision_regime, "HERAT_FLAT_CONVICTION")
        self.assertEqual(fused.abstain_reason, "")
        self.assertGreaterEqual(fused.prob_range, 0.52)
        self.assertLessEqual(verdict.conflict_score, 0.35)

    def test_opposing_branches_never_fake_flat_conviction(self) -> None:
        tick = _utc(2026, 12, 15, 10, 0)
        bear_patterns = [
            {"code": code}
            for code, polarity in dh.BEHAVIORAL_PATTERN_POLARITY.items()
            if polarity < 0
        ]
        verdict = dh.synthesize_herat_desk(
            _herat_pod_signals(
                tick,
                ta_v1_ens_bps=30.0,
                patterns=bear_patterns,
                tom_minus_cash_bps=-60.0,
                today_age_sec=99_999,
                all3=-1.0,
                tom_cvd_z=-2.0,
                cash_bs=-0.5,
                usdt_lead=-20.0,
                usdt_ret=-20.0,
                usdt_gap=-20.0,
            ),
            tick_epoch=tick,
            clocks=_clocks(tick),
        ).horizons["60m"]
        fused = verdict.fused_branch
        self.assertEqual(fused.meta["fusion_mode"], "FUSED_CONFLICT_SHRUNK")
        self.assertGreaterEqual(verdict.conflict_score, 0.45)
        self.assertEqual(fused.decision_state, "ABSTAIN")
        self.assertEqual(fused.abstain_reason, "HIGH_INTER_BRANCH_CONFLICT")
        self.assertEqual(verdict.herat_decision_regime, "HERAT_ABSTAIN")
        # The conflict shrink damps the fused magnitude below the louder branch.
        self.assertLess(
            abs(fused.p50_bps), abs(verdict.ta_branch.p50_bps)
        )

    def test_directional_call_when_all_branches_align(self) -> None:
        tick = _utc(2026, 12, 15, 10, 0)
        verdict = dh.synthesize_herat_desk(
            _herat_pod_signals(
                tick,
                ta_v1_ens_bps=24.0,
                patterns=[{"code": "bull_tom_cash_premium"}],
                tom_minus_cash_bps=20.0,
                all3=0.6,
                tom_cvd_z=1.0,
                usdt_lead=10.0,
            )
            + _iran_news_signals(tick, effective=0.5),
            tick_epoch=tick,
            clocks=_clocks(tick),
        ).horizons["240m"]
        self.assertEqual(
            verdict.fused_branch.decision_state, "CALL_UP"
        )
        self.assertEqual(verdict.herat_decision_regime, "HERAT_DIRECTIONAL_CALL")
        self.assertEqual(verdict.fusion_mode, "FUSED_3WAY_ALIGNED")

    def test_bazaar_closure_alert_abstains_and_widens(self) -> None:
        tick = _utc(2026, 12, 15, 10, 0)
        pod = _herat_pod_signals(
            tick,
            ta_v1_ens_bps=18.0,
            patterns=[{"code": "bull_tom_cash_premium"}],
            tom_minus_cash_bps=18.0,
        )
        baseline = dh.synthesize_herat_desk(
            pod + _iran_news_signals(tick, effective=0.4),
            tick_epoch=tick,
            clocks=_clocks(tick),
        ).horizons["60m"]
        closure = dh.synthesize_herat_desk(
            pod + _iran_news_signals(tick, effective=0.4, bazaar_closure=True),
            tick_epoch=tick,
            clocks=_clocks(tick),
        ).horizons["60m"]
        self.assertTrue(closure.bazaar_closure_alert)
        self.assertEqual(closure.fusion_mode, "BAZAAR_CLOSURE_ABSTAIN")
        self.assertEqual(closure.fused_branch.decision_state, "ABSTAIN")
        self.assertEqual(closure.fused_branch.abstain_reason, "BAZAAR_CLOSURE_ALERT")
        self.assertEqual(closure.herat_decision_regime, "HERAT_STALE_OR_CLOSED")
        base_width = (
            baseline.fused_branch.p90_bps - baseline.fused_branch.p10_bps
        )
        closure_width = (
            closure.fused_branch.p90_bps - closure.fused_branch.p10_bps
        )
        self.assertAlmostEqual(closure_width / base_width, 1.35, places=2)
class ShieldIntegrationTests(unittest.TestCase):
    """Phase 0B pre-event shield on the ``HERAT`` channel only."""

    def test_iran_gold_coin_auction_t_minus_15m_abstains(self) -> None:
        tick = _utc(2026, 12, 15, 10, 0)
        auction_epoch = tick + 900
        signals = (
            _herat_pod_signals(tick, ta_v1_ens_bps=18.0)
            + _iran_news_signals(tick, effective=0.5)
        )
        baseline = dh.synthesize_herat_desk(
            signals, tick_epoch=tick, clocks=_clocks(tick)
        )
        with tempfile.TemporaryDirectory() as tmp:
            cal_db = Path(tmp) / "macro_calendar.sqlite3"
            event = build_calendar_event(
                country="IR",
                title_en=(
                    "Iran Center for Gold & Currency Exchange bullion/coin auction"
                ),
                event_epoch=auction_epoch,
                importance="RED_TIER1",
                archetype="IR_GOLD_COIN_AUCTION",
            )
            self.assertIn("HERAT", event["channel_map"])
            self.assertNotIn("XAU", event["channel_map"])
            _write_macro_calendar(cal_db, [event], tick - 600)
            shielded = dh.synthesize_herat_desk(
                signals,
                tick_epoch=tick,
                clocks=_clocks(tick),
                macro_calendar_db_path=cal_db,
            )
        verdict = shielded.horizons["60m"]
        fused = verdict.fused_branch
        self.assertEqual(verdict.shield_mode, "ACTIVE_ABSTAIN_SHIELD")
        self.assertEqual(fused.meta["fusion_mode"], "SHIELD_ABSTAIN")
        self.assertEqual(fused.decision_state, "ABSTAIN")
        self.assertEqual(fused.abstain_reason, "PRE_EVENT_VOLATILITY_SHIELD")
        self.assertEqual(verdict.herat_decision_regime, "HERAT_ABSTAIN")
        self.assertEqual(len(verdict.conditional_scenarios), 3)
        self.assertTrue(shielded.active_event_cluster_key)
        base_width = (
            baseline.horizons["60m"].fused_branch.p90_bps
            - baseline.horizons["60m"].fused_branch.p10_bps
        )
        shield_width = fused.p90_bps - fused.p10_bps
        # The 1.35x widening is applied exactly ONCE on the fused band.
        self.assertAlmostEqual(shield_width / base_width, 1.35, places=2)
        news_width = verdict.news_branch.p90_bps - verdict.news_branch.p10_bps
        base_news_width = (
            baseline.horizons["60m"].news_branch.p90_bps
            - baseline.horizons["60m"].news_branch.p10_bps
        )
        self.assertAlmostEqual(news_width / base_news_width, 1.35, places=2)

    def test_us_cpi_only_shields_herat_when_mapped_to_the_channel(self) -> None:
        tick = _utc(2026, 12, 15, 10, 0)
        signals = (
            _herat_pod_signals(tick, ta_v1_ens_bps=18.0)
            + _iran_news_signals(tick, effective=0.4)
        )
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            plain_db = root / "plain.sqlite3"
            cpi = build_calendar_event(
                country="US",
                title_en="CPI y/y",
                event_epoch=tick + 900,
                importance="High",
                forecast=3.2,
                previous=3.1,
            )
            self.assertNotIn("HERAT", cpi["channel_map"])
            _write_macro_calendar(plain_db, [cpi], tick - 600)
            plain = dh.synthesize_herat_desk(
                signals,
                tick_epoch=tick,
                clocks=_clocks(tick),
                macro_calendar_db_path=plain_db,
            )

            mapped_db = root / "mapped.sqlite3"
            mapped = dict(cpi)
            mapped["channel_map"] = ["HERAT", "XAU"]
            _write_macro_calendar(mapped_db, [mapped], tick - 600)
            mapped_syn = dh.synthesize_herat_desk(
                signals,
                tick_epoch=tick,
                clocks=_clocks(tick),
                macro_calendar_db_path=mapped_db,
            )
        for verdict in plain.horizons.values():
            self.assertEqual(verdict.shield_mode, "CLEAR")
            self.assertNotEqual(
                verdict.fused_branch.meta["fusion_mode"], "SHIELD_ABSTAIN"
            )
            self.assertEqual(verdict.conditional_scenarios, [])
        self.assertEqual(
            mapped_syn.horizons["60m"].shield_mode, "ACTIVE_ABSTAIN_SHIELD"
        )
        self.assertEqual(
            mapped_syn.horizons["60m"].fused_branch.meta["fusion_mode"],
            "SHIELD_ABSTAIN",
        )
class DbFallbackTests(unittest.TestCase):
    """Branch-2 causal OHLCV fallback (used when ``herat_pod`` is absent)."""

    def test_spreads_and_flow_fallback_without_herat_pod(self) -> None:
        tick = _utc(2026, 12, 15, 10, 0)
        with tempfile.TemporaryDirectory() as tmp:
            ohlcv = Path(tmp) / "ohlcv.sqlite3"
            bars: list[tuple[str, int, float, float, float]] = []
            for index in range(24):
                close_epoch = tick - 300 * (24 - index)
                bars.append(_herat_bar(close_epoch, HERAT_TOMAN))
                bars.append(
                    (dh.HERAT_CASH_SERIES, close_epoch, HERAT_TOMAN - 200.0, 4.0, 16.0)
                )
                bars.append(
                    (dh.HERAT_TODAY_SERIES, close_epoch, HERAT_TOMAN - 100.0, 6.0, 12.0)
                )
                bars.append((dh.USDT_SERIES, close_epoch, 42_000.0, 10.0, 10.0))
            _create_ohlcv(ohlcv, bars)
            verdict = dh.synthesize_herat_desk(
                _iran_news_signals(tick, effective=0.2),
                tick_epoch=tick,
                clocks=_clocks(tick),
                ohlcv_db_path=ohlcv,
                ta_snapshot_path=None,
            ).horizons["60m"]
        branch = verdict.pattern_usdt_branch
        self.assertTrue(branch.available)
        self.assertEqual(branch.meta["source_kind"], "OHLCV_DB_FALLBACK")
        self.assertGreater(branch.meta["tom_minus_cash_bps"], 0.0)
        self.assertGreater(branch.meta["tom_minus_today_bps"], 0.0)
        self.assertTrue(branch.meta["today_included"])
        self.assertGreater(branch.p50_bps, 0.0)

    def test_visual_only_trades_series_never_changes_branch_two(self) -> None:
        tick = _utc(2026, 12, 15, 10, 0)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            base_bars: list[tuple[str, int, float, float, float]] = []
            for index in range(24):
                close_epoch = tick - 300 * (24 - index)
                base_bars.append(_herat_bar(close_epoch, HERAT_TOMAN))
                base_bars.append(
                    (dh.HERAT_CASH_SERIES, close_epoch, HERAT_TOMAN - 150.0, 4.0, 12.0)
                )
                base_bars.append((dh.USDT_SERIES, close_epoch, 42_000.0, 10.0, 10.0))
            plain = root / "plain.sqlite3"
            _create_ohlcv(plain, base_bars)
            noisy = root / "noisy.sqlite3"
            _create_ohlcv(
                noisy,
                base_bars
                + [
                    ("HERAT_TRADES", tick - 300, 1.0, 9_999.0, 0.0),
                    ("HERAT_TRADES", tick, 99.0, 0.0, 9_999.0),
                ],
            )
            first = dh.synthesize_herat_desk(
                _iran_news_signals(tick, effective=0.2),
                tick_epoch=tick,
                clocks=_clocks(tick),
                ohlcv_db_path=plain,
                ta_snapshot_path=None,
            ).horizons["60m"].pattern_usdt_branch
            second = dh.synthesize_herat_desk(
                _iran_news_signals(tick, effective=0.2),
                tick_epoch=tick,
                clocks=_clocks(tick),
                ohlcv_db_path=noisy,
                ta_snapshot_path=None,
            ).horizons["60m"].pattern_usdt_branch
        self.assertEqual(first.p50_bps, second.p50_bps)
        self.assertEqual(first.p10_bps, second.p10_bps)
        self.assertEqual(first.p90_bps, second.p90_bps)
class EndToEndLedgerTests(unittest.TestCase):
    """All 7 Herat branches log + settle on the shared canonical clock."""

    def test_all_seven_branches_publish_log_and_settle(self) -> None:
        tick = _utc(2026, 12, 15, 10, 0)  # 10:00 UTC is a 5m bucket boundary
        self.assertEqual(tick % 300, 0)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ohlcv = root / "ohlcv.sqlite3"
            bars: list[tuple[str, int, float, float, float]] = [
                _herat_bar(tick - 300, HERAT_TOMAN),
                _herat_bar(tick, HERAT_TOMAN),
            ]
            for seconds in (1_800, 3_600, 14_400):
                bars.append(_herat_bar(tick + seconds, HERAT_TOMAN * 1.003))
            _create_ohlcv(ohlcv, bars)
            signals = _herat_pod_signals(
                tick,
                patterns=[{"code": "bull_tom_cash_premium"}],
                tom_minus_cash_bps=20.0,
                all3=0.5,
                tom_cvd_z=0.9,
            ) + _iran_news_signals(tick, effective=0.4)
            latest = root / dh.DEFAULT_DESK_HERAT_LATEST_JSON.name
            synthesis, branches = dh.run_herat_desk_cycle(
                signals,
                tick_epoch=tick,
                ohlcv_db_path=ohlcv,
                ta_snapshot_path=None,
                macro_calendar_db_path=None,
                latest_json_path=latest,
            )
            self.assertEqual(len(branches), 21)
            self.assertTrue(latest.exists())
            payload = json.loads(latest.read_text(encoding="utf-8"))
            self.assertEqual(
                payload["schema_version"], dh.DESK_HERAT_SCHEMA_VERSION
            )
            self.assertEqual(sorted(payload["horizons"]), ["240m", "30m", "60m"])
            self.assertEqual(list(root.glob(f".{latest.name}.tmp-*")), [])
            self.assertEqual(
                {branch.branch_id for branch in branches},
                set(dh.HERAT_DESK_BRANCH_IDS),
            )
            self.assertEqual(synthesis.tick_epoch, tick)
            db = root / el.DEFAULT_V3_EVAL_LEDGER_DB.name
            summary = el.run_eval_ledger_cycle(
                {},
                signals,
                db_path=db,
                latest_json_path=root / "eval_latest.json",
                ohlcv_db_path=ohlcv,
                extra_branches=branches,
                now_epoch=tick,
            )
            self.assertEqual(summary["last_cycle"]["status"], "OK")
            settled = el.EvalLedgerStore(db).settle_matured_outcomes(
                ohlcv, now_epoch=tick + 3_600 + 900
            )
            conn = sqlite3.connect(str(db))
            conn.row_factory = sqlite3.Row
            try:
                rows = conn.execute(
                    "SELECT branch_id, horizon, tick_epoch "
                    "FROM eval_branch_predictions WHERE branch_id LIKE 'herat%'"
                ).fetchall()
                tick_rows = {
                    str(row["horizon"]): (
                        int(row["origin_bar_epoch"]),
                        int(row["target_epoch"]),
                    )
                    for row in conn.execute(
                        "SELECT horizon, origin_bar_epoch, target_epoch "
                        "FROM eval_ticks WHERE tick_epoch = ?",
                        (tick,),
                    ).fetchall()
                }
                scored = {
                    str(row["branch_id"])
                    for row in conn.execute(
                        "SELECT branch_id FROM eval_branch_scores "
                        "WHERE horizon = '60m'"
                    ).fetchall()
                }
            finally:
                conn.close()
        self.assertEqual(len(rows), 21)
        self.assertEqual(sorted(tick_rows), ["240m", "30m", "60m"])
        for row in rows:
            self.assertEqual(int(row["tick_epoch"]), tick)
            horizon = str(row["horizon"])
            origin, target = tick_rows[horizon]
            self.assertEqual(origin, tick)
            self.assertEqual(target, origin + HORIZON_SECONDS[horizon])
        self.assertGreaterEqual(int(settled["branch_scores_written"]), 7)
        self.assertTrue(set(dh.HERAT_DESK_BRANCH_IDS).issubset(scored))

    def test_ablations_share_the_exact_same_fusion_math(self) -> None:
        tick = _utc(2026, 12, 15, 10, 0)
        signals = _herat_pod_signals(
            tick,
            ta_v1_ens_bps=20.0,
            patterns=[{"code": "bull_tom_cash_premium"}],
            tom_minus_cash_bps=20.0,
            all3=0.5,
            tom_cvd_z=0.9,
        ) + _iran_news_signals(tick, effective=0.4)
        synthesis = dh.synthesize_herat_desk(
            signals, tick_epoch=tick, clocks=_clocks(tick)
        )
        for verdict in synthesis.horizons.values():
            self.assertEqual(
                verdict.minus_ta_branch.meta["branch_subset"],
                ["news", "pattern_usdt"],
            )
            self.assertEqual(
                verdict.minus_pattern_branch.meta["branch_subset"],
                ["news", "ta"],
            )
            self.assertEqual(
                verdict.minus_news_branch.meta["branch_subset"],
                ["pattern_usdt", "ta"],
            )
            self.assertEqual(
                verdict.fused_branch.meta["branch_subset"],
                ["news", "pattern_usdt", "ta"],
            )
            self.assertEqual(
                verdict.minus_news_branch.meta["fusion_mode"],
                "FUSED_2WAY_ALIGNED",
            )
@unittest.skipUnless(HAVE_NUMPY, "orchestrator script imports numpy pods")
class OrchestratorDeskWiringTests(unittest.TestCase):
    """``--skip-desk-herat`` parsing, publication and fail-open wiring."""

    def _module(self):
        spec = importlib.util.spec_from_file_location(
            "run_pod_orchestrator_herat_desk_under_test", SCRIPT_PATH
        )
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module

    def _args(self, module, root: Path, output_dir: Path, tick: int, extra: list[str]):
        return module._parse_args(
            [
                "--tick",
                "--skip-shadow-bubble",
                "--skip-p2-shadow",
                "--tick-epoch",
                str(tick),
                "--output-dir",
                str(output_dir),
                "--shadow-ledger",
                str(root / "missing_shadow.sqlite3"),
                "--offers-parquet",
                str(root / "missing.parquet"),
                "--ta-snapshot",
                str(root / "missing_snapshot.json"),
                "--ta-ledger",
                str(root / "missing_ta.sqlite3"),
                "--ohlcv-db",
                str(root / "missing_ohlcv.sqlite3"),
                "--news-db",
                str(root / "missing_news.sqlite3"),
                *extra,
            ]
        )

    def test_skip_flag_parsing_and_default(self) -> None:
        module = self._module()
        args = module._parse_args(["--tick", "--skip-desk-herat"])
        self.assertTrue(args.skip_desk_herat)
        self.assertFalse(args.skip_desk_xau)
        self.assertFalse(module._parse_args(["--tick"]).skip_desk_herat)
        self.assertEqual(
            str(module.DEFAULT_DESK_HERAT_LATEST_JSON.name),
            "desk_herat_latest.json",
        )
    def test_desk_runs_before_ledger_and_publishes_summary(self) -> None:
        module = self._module()
        tick = _utc(2026, 12, 15, 10, 0)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            output_dir = root / "pod_out"
            output_dir.mkdir()
            args = self._args(module, root, output_dir, tick, [])
            summary = module._run_tick(args, output_dir)
            self.assertEqual(summary["desk_herat"]["status"], "OK")
            self.assertEqual(
                sorted(summary["desk_herat"]["horizons"]),
                ["240m", "30m", "60m"],
            )
            self.assertEqual(summary["desk_herat"]["branches"], 21)
            self.assertTrue(summary["desk_herat"]["non_binding"])
            self.assertEqual(summary["desk_herat"]["error"], "")
            desk_json = output_dir / module.DEFAULT_DESK_HERAT_LATEST_JSON.name
            self.assertTrue(desk_json.exists())
            self.assertIn(str(desk_json), summary["outputs"])
            self.assertIn(
                str(output_dir / module.DEFAULT_DESK_XAU_LATEST_JSON.name),
                summary["outputs"],
            )
            payload = json.loads(desk_json.read_text(encoding="utf-8"))
            self.assertEqual(
                payload["schema_version"], dh.DESK_HERAT_SCHEMA_VERSION
            )
            self.assertEqual(
                payload["branch_ids"], list(dh.HERAT_DESK_BRANCH_IDS)
            )
            self.assertEqual(sorted(payload["horizons"]), ["240m", "30m", "60m"])
            # Both desks feed the same ledger on the shared canonical clock.
            self.assertEqual(summary["eval_ledger"]["status"], "OK")

    def test_desk_herat_skipped_when_flag_set(self) -> None:
        module = self._module()
        tick = _utc(2026, 12, 15, 10, 0)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            output_dir = root / "pod_out"
            output_dir.mkdir()
            args = self._args(module, root, output_dir, tick, ["--skip-desk-herat"])
            summary = module._run_tick(args, output_dir)
            self.assertEqual(summary["desk_herat"]["status"], "SKIPPED")
            self.assertFalse(
                (output_dir / module.DEFAULT_DESK_HERAT_LATEST_JSON.name).exists()
            )

    def test_desk_herat_fail_open_when_cycle_raises(self) -> None:
        from unittest import mock

        module = self._module()
        tick = _utc(2026, 12, 15, 10, 0)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            output_dir = root / "pod_out"
            output_dir.mkdir()
            args = self._args(module, root, output_dir, tick, [])
            with mock.patch.object(
                module,
                "run_herat_desk_cycle",
                side_effect=RuntimeError("herat desk boom"),
            ):
                summary = module._run_tick(args, output_dir)
            self.assertEqual(summary["desk_herat"]["status"], "ERROR")
            self.assertIn("herat desk boom", summary["desk_herat"]["error"])
            self.assertTrue((output_dir / "scenarios_latest.json").exists())
            self.assertEqual(summary["eval_ledger"]["status"], "OK")


class EvalLedgerComparisonTests(unittest.TestCase):
    """The Herat ablation counterfactuals are registered by default."""

    def test_herat_ablations_are_in_default_matched_comparisons(self) -> None:
        comparisons = set(el.DEFAULT_MATCHED_COMPARISONS)
        for pair in (
            ("herat_desk_fused", "herat_pattern_usdt"),
            ("herat_desk_fused", "herat_news_only"),
            ("herat_desk_fused", "herat_minus_ta"),
            ("herat_desk_fused", "herat_minus_pattern"),
            ("herat_desk_fused", "herat_minus_news"),
        ):
            self.assertIn(pair, comparisons)
        for branch_id in dh.HERAT_DESK_BRANCH_IDS:
            self.assertIn(branch_id, el.EVAL_BRANCH_SPECS)
            self.assertEqual(el.EVAL_BRANCH_SPECS[branch_id]["desk_group"], "HERAT")
            self.assertEqual(
                el.EVAL_BRANCH_SPECS[branch_id]["native_asset"],
                "HERAT_PAPER_TOMORROW",
            )


class AuditRegressionTests(unittest.TestCase):
    """Edge-case regressions caught during Gemini Phase 2 line-by-line audit."""

    def test_pure_ta_band_preserves_80pct_z80_width_without_shrinkage_compression(
        self,
    ) -> None:
        tick = _utc(2026, 12, 15, 10, 0)
        with tempfile.TemporaryDirectory() as tmp:
            snapshot = Path(tmp) / "ta_snapshot.json"
            snapshot.write_text(
                json.dumps(
                    {
                        "generated_at_epoch": tick - 60,
                        "assets": {
                            "HERAT_PAPER_TOMORROW|15m": {
                                "timestamp": tick - 60,
                                "latest_close": HERAT_TOMAN,
                                "forecasts": {
                                    "H4": {
                                        "ret_p10_bps": -40.0,
                                        "ret_p50_bps": 10.0,
                                        "ret_p90_bps": 60.0,
                                    }
                                },
                            }
                        },
                    }
                ),
                encoding="utf-8",
            )
            ta60 = dh.synthesize_herat_desk(
                [],
                tick_epoch=tick,
                clocks=_clocks(tick),
                ta_snapshot_path=snapshot,
            ).horizons["60m"].ta_branch
        # Original 60m P90-P10 width is 100 bps; must stay ~100 bps (not 66 bps).
        self.assertAlmostEqual(ta60.p90_bps - ta60.p10_bps, 100.0, delta=0.5)

    def test_usdt_overlap_without_ohlcv_db_still_trims_via_catalyst_tape_bps(
        self,
    ) -> None:
        tick = _utc(2026, 12, 15, 10, 0)
        signals = _herat_pod_signals(
            tick,
            patterns=[{"code": "bull_usdt_lead_up"}],
            usdt_lead=15.0,
            usdt_ret=20.0,
        ) + _iran_news_signals(tick, effective=0.5, age_min=10.0, tape_bps=24.0)
        verdict = dh.synthesize_herat_desk(
            signals, tick_epoch=tick, clocks=_clocks(tick), ohlcv_db_path=None
        ).horizons["60m"]
        self.assertTrue(verdict.usdt_overlap_detected)
        self.assertEqual(verdict.fusion_mode, "FUSED_SHARED_USDT_TRIMMED")
        self.assertGreater(float(verdict.fused_branch.meta["consumed_fraction"]), 0.5)
        self.assertLess(verdict.remaining_move_factor, 0.70)
        self.assertGreaterEqual(verdict.already_realized_usdt_bps, 20.0)

    def test_shield_plus_bazaar_closure_widens_once_and_minus_news_stays_pure(
        self,
    ) -> None:
        tick = _utc(2026, 12, 15, 10, 0)
        signals = _herat_pod_signals(
            tick, ta_v1_ens_bps=18.0, tom_minus_cash_bps=16.0
        ) + _iran_news_signals(tick, effective=0.4, bazaar_closure=True)
        baseline = dh.synthesize_herat_desk(
            _herat_pod_signals(tick, ta_v1_ens_bps=18.0, tom_minus_cash_bps=16.0)
            + _iran_news_signals(tick, effective=0.4, bazaar_closure=False),
            tick_epoch=tick,
            clocks=_clocks(tick),
        ).horizons["60m"]
        with tempfile.TemporaryDirectory() as tmp:
            cal_db = Path(tmp) / "macro_calendar.sqlite3"
            event = build_calendar_event(
                country="IR",
                title_en="Iran Center for Gold & Currency Exchange bullion/coin auction",
                event_epoch=tick + 900,
                importance="RED_TIER1",
                archetype="IR_GOLD_COIN_AUCTION",
            )
            _write_macro_calendar(cal_db, [event], tick - 600)
            both = dh.synthesize_herat_desk(
                signals,
                tick_epoch=tick,
                clocks=_clocks(tick),
                macro_calendar_db_path=cal_db,
            ).horizons["60m"]
        # Both shield (1.35) and bazaar closure (1.35) use max=1.35, NOT 1.35*1.35!
        base_width = baseline.fused_branch.p90_bps - baseline.fused_branch.p10_bps
        both_width = both.fused_branch.p90_bps - both.fused_branch.p10_bps
        self.assertAlmostEqual(both_width / base_width, 1.35, places=2)
        # Leave-news-out ablation must NOT inherit bazaar_closure_alert from news!
        self.assertFalse(both.minus_news_branch.meta["bazaar_closure_alert"])
        self.assertNotEqual(
            both.minus_news_branch.meta["fusion_mode"], "BAZAAR_CLOSURE_ABSTAIN"
        )

    def test_denied_only_bazaar_closure_is_suppressed_and_stale_global_ignored(
        self,
    ) -> None:
        tick = _utc(2026, 12, 15, 10, 0)
        denied_news = _iran_news_signals(
            tick,
            effective=0.0,
            ladder="L1_RHETORIC",
            event_status="DENIED",
            tape_confirmed=0,
            bazaar_closure=True,
        )
        stale_global = [
            _signal(
                "global_macro_news_pod",
                horizon,
                tick,
                status="STALE",
                evidence={
                    "xau_effective_score": 0.80,
                    "dominant_ladder": "L4_KINETIC_CLOSURE",
                },
            )
            for horizon in ("30m", "60m", "240m")
        ]
        verdict = dh.synthesize_herat_desk(
            _herat_pod_signals(tick, ta_v1_ens_bps=15.0) + denied_news + stale_global,
            tick_epoch=tick,
            clocks=_clocks(tick),
        ).horizons["60m"]
        self.assertFalse(verdict.bazaar_closure_alert)
        self.assertNotEqual(verdict.fusion_mode, "BAZAAR_CLOSURE_ABSTAIN")
        self.assertNotIn("ME_KINETIC_SHARED", verdict.shared_drivers)

    def test_db_fallback_computes_real_overnight_usdt_gap_while_herat_slept(
        self,
    ) -> None:
        pre_close = _utc(2026, 12, 14, 17, 25)  # 20:55 Tehran
        reopen_tick = _utc(2026, 12, 15, 4, 0)  # 07:30 Tehran (Herat still closed)
        with tempfile.TemporaryDirectory() as tmp:
            ohlcv = Path(tmp) / "ohlcv.sqlite3"
            usdt_start = 42_000.0
            usdt_end = usdt_start * math.exp(35.0 / 10_000.0)
            _create_ohlcv(
                ohlcv,
                [
                    _herat_bar(pre_close - 300, HERAT_TOMAN),
                    _herat_bar(pre_close, HERAT_TOMAN),
                    _usdt_bar(pre_close, usdt_start),
                    _usdt_bar(reopen_tick - 300, usdt_end * 0.999),
                    _usdt_bar(reopen_tick, usdt_end),
                ],
            )
            spreads = dh.load_herat_orderflow_spreads_from_db(
                ohlcv, origin_bar_epoch=reopen_tick
            )
        self.assertTrue(spreads["available"])
        self.assertAlmostEqual(spreads["usdt_overnight_gap_bps"], 35.0, delta=0.5)

    def test_overnight_herat_jump_does_not_inflate_5m_realized_sigma(self) -> None:
        pre_close = _utc(2026, 12, 14, 17, 25)
        reopen = _utc(2026, 12, 15, 5, 5)
        bars: list[dict[str, float]] = []
        # 20 calm 5m bars (+1/-1 bps), one +300 bps overnight jump, 20 calm bars.
        for i in range(20):
            close = HERAT_TOMAN * (1.0 + (0.0001 if i % 2 else -0.0001))
            bars.append({"close_epoch": float(pre_close - 300 * (20 - i)), "close": close})
        jumped = HERAT_TOMAN * 1.03
        for i in range(20):
            close = jumped * (1.0 + (0.0001 if i % 2 else -0.0001))
            bars.append({"close_epoch": float(reopen + 300 * i), "close": close})
        sigma = dh._realized_sigma_bps(bars, horizon="240m", fallback=48.0)
        # Calm 2 bps 5m bars * sqrt(48) ≈ 14 bps, NOT ~350 bps from the overnight jump!
        self.assertLess(sigma, 30.0)

    def test_carry_baseline_neutralizes_constant_tom_minus_cash_premium(
        self,
    ) -> None:
        tick = _utc(2026, 12, 15, 10, 0)
        cash_price = HERAT_TOMAN * math.exp(-50.0 / 10_000.0)
        today_price = HERAT_TOMAN * math.exp(-20.0 / 10_000.0)
        with tempfile.TemporaryDirectory() as tmp:
            ohlcv = Path(tmp) / "ohlcv.sqlite3"
            bars: list[tuple[str, int, float, float, float]] = []
            for idx in range(60):
                close_epoch = tick - 300 * (60 - idx)
                bars.append(_herat_bar(close_epoch, HERAT_TOMAN))
                bars.append((dh.HERAT_CASH_SERIES, close_epoch, cash_price, 10.0, 10.0))
                bars.append((dh.HERAT_TODAY_SERIES, close_epoch, today_price, 10.0, 10.0))
                bars.append((dh.USDT_SERIES, close_epoch, 42_000.0, 10.0, 10.0))
            _create_ohlcv(ohlcv, bars)
            # Case A: OHLCV DB fallback
            fallback_syn = dh.synthesize_herat_desk(
                _iran_news_signals(tick, effective=0.0),
                tick_epoch=tick,
                clocks=_clocks(tick),
                ohlcv_db_path=ohlcv,
                ta_snapshot_path=None,
            ).horizons["60m"].pattern_usdt_branch
            # Case B: HERAT_POD signals carrying raw +50/+20 bps spreads
            pod_syn = dh.synthesize_herat_desk(
                _herat_pod_signals(
                    tick,
                    ta_v1_ens_bps=0.0,
                    tom_minus_cash_bps=50.0,
                    tom_minus_today_bps=20.0,
                ),
                tick_epoch=tick,
                clocks=_clocks(tick),
                ohlcv_db_path=ohlcv,
                ta_snapshot_path=None,
            ).horizons["60m"].pattern_usdt_branch

        for branch in (fallback_syn, pod_syn):
            self.assertAlmostEqual(
                branch.meta["carry_baseline_tom_cash_bps"], 50.0, delta=0.5
            )
            self.assertAlmostEqual(
                branch.meta["carry_baseline_tom_today_bps"], 20.0, delta=0.5
            )
            self.assertAlmostEqual(
                branch.meta["tom_minus_cash_excess_bps"], 0.0, delta=0.5
            )
            self.assertAlmostEqual(
                branch.meta["tom_minus_today_excess_bps"], 0.0, delta=0.5
            )
            self.assertAlmostEqual(branch.meta["spread_bps"], 0.0, delta=0.2)

    def test_quiet_ta_is_retained_and_prior_weights_limit_auxiliary_drift(
        self,
    ) -> None:
        tick = _utc(2026, 12, 15, 10, 0)
        # Quiet TA (+0.5 bps) + Pattern/USDT (+10.0 bps via behavioral patterns)
        verdict = dh.synthesize_herat_desk(
            _herat_pod_signals(
                tick,
                ta_v1_ens_bps=0.5,
                patterns=[
                    {"code": "bull_all3_buy_dominance"},
                    {"code": "bull_poshtkhati_momentum"},
                ],
            ),
            tick_epoch=tick,
            clocks=_clocks(tick),
            ta_snapshot_path=None,
        ).horizons["60m"]
        self.assertGreater(abs(verdict.pattern_usdt_branch.p50_bps), 8.0)
        self.assertLess(abs(verdict.ta_branch.p50_bps), 2.0)
        # Quiet TA must NOT be dropped: branch_prior_weights keeps fused p50 < 4 bps.
        self.assertLess(abs(verdict.fused_branch.p50_bps), 4.0)


if __name__ == "__main__":
    unittest.main()
