"""Tests for the V3.2 Phase 1 XAU Global Desk (``desk_xau.py``)."""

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
from core.market_intelligence.pod_orchestrator import desk_xau as dx
from core.market_intelligence.pod_orchestrator import eval_ledger as el

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPT_PATH = REPO_ROOT / "scripts" / "run_pod_orchestrator.py"
HAVE_NUMPY = importlib.util.find_spec("numpy") is not None
HORIZON_SECONDS = {"30m": 1_800, "60m": 3_600, "240m": 14_400}
XAUUSD = 3_700.0


def _utc(year: int, month: int, day: int, hour: int, minute: int = 0) -> int:
    return int(datetime(year, month, day, hour, minute, tzinfo=timezone.utc).timestamp())


def _clocks(tick: int, *, origin: int | None = None) -> dict[str, dict[str, object]]:
    """Clock dicts with an empty ``xau_state`` so the desk classifies itself."""

    start = int(tick if origin is None else origin)
    return {
        horizon: {
            "tick_epoch": int(tick),
            "horizon": horizon,
            "origin_bar_epoch": start,
            "target_epoch": start + seconds,
            "tehran_date": "",
            "xau_state": "",
        }
        for horizon, seconds in HORIZON_SECONDS.items()
    }


def _signal(
    pod: str,
    horizon: str,
    tick: int,
    *,
    pred_bps: float,
    p10_bps: float,
    p90_bps: float,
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


def _ta_signals(tick: int, *, pred: float = 25.0, half: float = 20.0) -> list[dict]:
    return [
        _signal(
            "structure_global_pure_ta",
            horizon,
            tick,
            pred_bps=pred,
            p10_bps=pred - half,
            p90_bps=pred + half,
            confidence=0.62,
            source_bar_epoch=tick - 300,
        )
        for horizon in ("30m", "60m", "240m")
    ]


def _cloud_signals(
    tick: int,
    *,
    pred: float,
    half: float = 20.0,
    confidence: float = 0.6,
    source_bar_epoch: int | None = None,
    weekend_gap_bps: float | None = 12.0,
    second_opinion: dict | None = None,
) -> list[dict]:
    source = int(tick - 5_400 if source_bar_epoch is None else source_bar_epoch)
    return [
        _signal(
            "xau_cloud_news_pod",
            horizon,
            tick,
            pred_bps=pred,
            p10_bps=pred - half,
            p90_bps=pred + half,
            confidence=confidence,
            source_bar_epoch=source,
            evidence={
                "directional_bias": -1.0 if pred < 0 else 1.0,
                "weekend_gap_bps": weekend_gap_bps,
                "second_opinion": second_opinion,
                "priced_in_verdict": "FRESH_CATALYST",
            },
        )
        for horizon in ("30m", "60m", "240m")
    ]


def _global_signals(
    tick: int,
    *,
    effective: float,
    ladder: str = "L4_KINETIC_CLOSURE",
    age_min: float = 10.0,
    tape_bps: float = 22.0,
    tape_status: str = "TAPE_CONFIRMED",
    event_status: str = "OCCURRED",
    tape_confirmed: int = 1,
    priced_in: int = 0,
    shock: float = 1.0,
) -> list[dict]:
    return [
        _signal(
            "global_macro_news_pod",
            horizon,
            tick,
            pred_bps=effective * 20.0,
            p10_bps=effective * 20.0 - 25.0,
            p90_bps=effective * 20.0 + 25.0,
            confidence=0.6,
            source_bar_epoch=tick - 600,
            evidence={
                "xau_effective_score": float(effective),
                "effective_score": float(effective),
                "dominant_ladder": ladder,
                "tape_confirmed_count": int(tape_confirmed),
                "priced_in_filtered_count": int(priced_in),
                "neutral_moved_count": 0,
                "event_status_counts": {event_status: 1},
                "shock_band_multiplier": float(shock),
                "top_catalysts": [
                    {
                        "title": "Kinetic closure confirmed",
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
        for horizon in ("30m", "60m", "240m")
    ]


def _create_ohlcv(path: Path, bars: list[tuple[str, int, float]]) -> None:
    conn = sqlite3.connect(str(path))
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS rollup_bars (
            timeframe TEXT NOT NULL,
            series_code TEXT NOT NULL,
            bar_epoch INTEGER NOT NULL,
            open REAL, high REAL, low REAL, close REAL,
            tick_count INTEGER,
            PRIMARY KEY (timeframe, series_code, bar_epoch)
        )
        """
    )
    conn.executemany(
        "INSERT OR REPLACE INTO rollup_bars "
        "(timeframe, series_code, bar_epoch, close) VALUES ('5m', ?, ?, ?)",
        bars,
    )
    conn.commit()
    conn.close()


def _xau_bar(close_epoch: int, close: float) -> tuple[str, int, float]:
    return (el.XAU_SERIES, int(close_epoch) - 300, float(close))


class PureStdlibImportTests(unittest.TestCase):
    """The desk must import under the system interpreter with no numpy."""

    def test_desk_xau_imports_pure_stdlib(self) -> None:
        completed = subprocess.run(
            [
                "/usr/bin/python3",
                "-c",
                "import core.market_intelligence.pod_orchestrator.desk_xau;"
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
            / "desk_xau.py"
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
        ):
            self.assertNotIn(forbidden, source)


class MarketClockTests(unittest.TestCase):
    """The exact 3-state global XAU clock gate (closed / reopen / close)."""

    def test_closed_full_horizon_zeroes_fused_and_abstains(self) -> None:
        tick = _utc(2026, 12, 19, 12, 0)  # Saturday: XAU shut all weekend
        self.assertEqual(
            datetime.fromtimestamp(tick, tz=timezone.utc).weekday(), 5
        )
        signals = _ta_signals(tick) + _cloud_signals(tick, pred=12.0)
        synthesis = dx.synthesize_xau_desk(
            signals, tick_epoch=tick, clocks=_clocks(tick)
        )
        for horizon, verdict in synthesis.horizons.items():
            self.assertEqual(verdict.xau_market_state, "CLOSED_FULL_HORIZON")
            self.assertEqual(verdict.fusion_mode, "CLOSED_ZERO")
            self.assertEqual(verdict.status, "MARKET_CLOSED")
            fused = verdict.fused_branch
            self.assertTrue(fused.available)
            self.assertEqual(fused.p10_bps, 0.0)
            self.assertEqual(fused.p50_bps, 0.0)
            self.assertEqual(fused.p90_bps, 0.0)
            self.assertEqual(fused.prob_range, 1.0)
            self.assertEqual(fused.prob_up, 0.0)
            self.assertEqual(fused.prob_down, 0.0)
            self.assertEqual(fused.decision_state, "ABSTAIN")
            self.assertEqual(fused.abstain_reason, "XAU_CLOSED_FULL_HORIZON")
            self.assertEqual(
                verdict.ta_branch.decision_state, "ABSTAIN"
            )
            self.assertEqual(
                verdict.ta_branch.abstain_reason, "XAU_CLOSED_FULL_HORIZON"
            )
            self.assertEqual(verdict.active_horizon_fraction, 0.0)

    def test_reopens_mid_horizon_keeps_non_zero_variance(self) -> None:
        tick = _utc(2026, 12, 20, 21, 0)  # Sunday 21:00 UTC -> reopen at 22:00
        self.assertEqual(
            datetime.fromtimestamp(tick, tz=timezone.utc).weekday(), 6
        )
        signals = _ta_signals(tick) + _cloud_signals(
            tick, pred=8.0, weekend_gap_bps=40.0
        )
        synthesis = dx.synthesize_xau_desk(
            signals, tick_epoch=tick, clocks=_clocks(tick)
        )
        verdict = synthesis.horizons["240m"]
        self.assertEqual(verdict.xau_market_state, "REOPENS_MID_HORIZON")
        self.assertEqual(verdict.fusion_mode, "REOPEN_GAP_GUARD")
        fused = verdict.fused_branch
        self.assertTrue(fused.available)
        self.assertGreater(fused.p90_bps - fused.p10_bps, 0.0)
        self.assertEqual(fused.decision_state, "ABSTAIN")
        self.assertEqual(
            fused.abstain_reason, "XAU_REOPENS_MID_HORIZON_GAP_RISK"
        )
        reopen_sigma = float(fused.meta["reopen_sigma_bps"])
        self.assertGreaterEqual(reopen_sigma, 25.0)
        # Fallback prior (no OHLCV DB) must be the configured 240m sigma.
        self.assertEqual(reopen_sigma, 58.0)

    def test_reopens_mid_horizon_uses_empirical_weekend_gaps(self) -> None:
        tick = _utc(2026, 12, 20, 21, 0)
        with tempfile.TemporaryDirectory() as tmp:
            ohlcv = Path(tmp) / "ohlcv.sqlite3"
            bars: list[tuple[str, int, float]] = []
            # Ten Friday-close -> Sunday-reopen weekends of ~+200 bps each.
            base_friday = _utc(2026, 10, 2, 21, 55)
            for week in range(10):
                friday = base_friday + week * 7 * 86_400
                sunday = _utc(2026, 10, 4, 22, 0) + week * 7 * 86_400
                bars.append(_xau_bar(friday, XAUUSD))
                bars.append(_xau_bar(sunday, XAUUSD * 1.02))
                bars.append(_xau_bar(sunday + 4 * 3_600, XAUUSD * 1.02))
            _create_ohlcv(ohlcv, bars)
            sigma, gaps = dx.load_empirical_xau_reopen_sigma_bps(
                ohlcv, origin_bar_epoch=tick, horizon="240m"
            )
        self.assertGreaterEqual(gaps, 4)
        self.assertGreater(sigma, 100.0)

    def test_closes_mid_horizon_scales_mean_and_band(self) -> None:
        friday = _utc(2026, 12, 18, 21, 0)  # closes at 22:00 -> 60m/240m partial
        tuesday = _utc(2026, 12, 15, 10, 0)
        signals = _ta_signals(friday) + _global_signals(friday, effective=0.65)
        closed = dx.synthesize_xau_desk(
            signals, tick_epoch=friday, clocks=_clocks(friday)
        )
        open_signals = _ta_signals(tuesday) + _global_signals(
            tuesday, effective=0.65
        )
        opened = dx.synthesize_xau_desk(
            open_signals, tick_epoch=tuesday, clocks=_clocks(tuesday)
        )
        verdict = closed.horizons["240m"]
        self.assertEqual(verdict.xau_market_state, "CLOSES_MID_HORIZON")
        self.assertGreater(verdict.active_horizon_fraction, 0.0)
        self.assertLess(verdict.active_horizon_fraction, 1.0)
        ref = opened.horizons["240m"]
        self.assertEqual(ref.xau_market_state, "OPEN")
        fused = verdict.fused_branch
        self.assertTrue(fused.available)
        self.assertGreater(fused.p50_bps, 0.0)
        self.assertLess(fused.p50_bps, ref.fused_branch.p50_bps)
        self.assertLess(
            fused.p90_bps - fused.p10_bps,
            ref.fused_branch.p90_bps - ref.fused_branch.p10_bps,
        )


class BreakingNewsBlindSpotTests(unittest.TestCase):
    """Permanent elimination of the ``pods.py:1796`` ``elif`` blind spot."""

    def test_desk_reads_global_news_even_when_cloud_strategist_exists(self) -> None:
        tick = _utc(2026, 12, 15, 10, 0)  # Tuesday, market open
        signals = (
            _ta_signals(tick, pred=5.0)
            + _cloud_signals(tick, pred=-10.0, source_bar_epoch=tick - 5_400)
            + _global_signals(tick, effective=0.65, age_min=5.0)
        )
        synthesis = dx.synthesize_xau_desk(
            signals, tick_epoch=tick, clocks=_clocks(tick)
        )
        verdict = synthesis.horizons["60m"]
        self.assertTrue(verdict.fresh_breaking_since_strategist)
        self.assertEqual(verdict.news_branch.meta["news_source"], "BOTH")
        self.assertEqual(verdict.news_branch.meta["rt_weight"], 0.85)
        self.assertGreater(verdict.news_branch.p50_bps, 0.0)
        self.assertGreater(verdict.news_branch.meta["rt_bps"], 0.0)
        self.assertLess(verdict.news_branch.meta["cloud_pred_bps"], 0.0)

    def test_stale_catalyst_keeps_cloud_strategist_leading(self) -> None:
        tick = _utc(2026, 12, 15, 10, 0)
        signals = (
            _ta_signals(tick, pred=5.0)
            + _cloud_signals(tick, pred=18.0, source_bar_epoch=tick - 600)
            + _global_signals(tick, effective=0.65, age_min=120.0, tape_bps=4.0)
        )
        synthesis = dx.synthesize_xau_desk(
            signals, tick_epoch=tick, clocks=_clocks(tick)
        )
        verdict = synthesis.horizons["60m"]
        self.assertFalse(verdict.fresh_breaking_since_strategist)
        self.assertEqual(verdict.news_branch.meta["rt_weight"], 0.25)

    @unittest.skipUnless(HAVE_NUMPY, "pods.py imports numpy")
    def test_structure_pod_forwards_breaking_news_nudge(self) -> None:
        from core.market_intelligence.pod_orchestrator import pods as podmod

        tick = _utc(2026, 12, 15, 10, 0)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            snapshot = root / "ta_snapshot.json"
            snapshot.write_text(
                json.dumps(
                    {
                        "generated_at_epoch": tick - 60,
                        "assets": {
                            "XAUUSD|15m": {
                                "timestamp": tick - 60,
                                "latest_close": 3780.0,
                                "regime": "TRENDING_UP",
                                "rsi_14": 55.0,
                                "forecasts": {
                                    "H4": {"ret_p50_bps": 6.0},
                                    "H16": {"ret_p50_bps": 10.0},
                                },
                                "support_zones": [],
                                "resistance_zones": [],
                            },
                            "ABSHODEH_PAPER_TOMORROW|1h": {
                                "support_zones": [],
                                "resistance_zones": [],
                            },
                            "HERAT_PAPER_TOMORROW|1h": {
                                "support_zones": [],
                                "resistance_zones": [],
                            },
                        },
                    }
                ),
                encoding="utf-8",
            )
            cloud = [
                podmod.PodSignal(
                    tick_epoch=tick,
                    pod_name="xau_cloud_news_pod",
                    horizon=horizon,
                    status="OK",
                    pred_bps=-10.0,
                    p10_bps=-30.0,
                    p90_bps=10.0,
                    confidence=0.6,
                    source_bar_epoch=tick - 5_400,
                    evidence={"directional_bias": -1.0},
                )
                for horizon in ("30m", "60m", "240m")
            ]
            breaking = [
                podmod.PodSignal(
                    tick_epoch=tick,
                    pod_name="global_macro_news_pod",
                    horizon=horizon,
                    status="OK",
                    pred_bps=13.0,
                    p10_bps=-12.0,
                    p90_bps=38.0,
                    confidence=0.6,
                    source_bar_epoch=tick - 300,
                    evidence={
                        "xau_effective_score": 0.65,
                        "effective_score": 0.65,
                        "dominant_ladder": "L4_KINETIC_CLOSURE",
                        "high_impact_count": 1,
                        "high_xau_bias": 0.65,
                        "top_catalysts": [
                            {
                                "title": "Kinetic closure",
                                "tape_status": "TAPE_CONFIRMED",
                                "tape_bps": 22.0,
                                "effective_score": 0.65,
                                "age_min": 5.0,
                                "event_status": "OCCURRED",
                            }
                        ],
                    },
                )
                for horizon in ("30m", "60m", "240m")
            ]
            signals, _health = podmod.run_structure_global_pod(
                tick,
                ta_snapshot_path=snapshot,
                ohlcv_db_path=root / "missing_ohlcv.sqlite3",
                xau_cloud_signals=cloud,
                global_news_signals=breaking,
            )
        sixty = next(item for item in signals if item.horizon == "60m")
        self.assertGreater(sixty.evidence["breaking_news_nudge_bps"], 0.0)
        self.assertTrue(sixty.evidence["fresh_breaking_since_cloud"])
        self.assertAlmostEqual(
            sixty.evidence["global_news_effective_score"], 0.65, places=4
        )
        self.assertEqual(
            sixty.evidence["global_news_dominant_ladder"], "L4_KINETIC_CLOSURE"
        )
        # Legacy keys stay intact and the cloud nudge is still negative/bounded.
        self.assertLess(sixty.evidence["cloud_nudge_bps"], 0.0)
        self.assertAlmostEqual(
            sixty.pred_bps,
            sixty.evidence["pure_ta_pred_bps"]
            + sixty.evidence["cloud_nudge_bps"]
            + sixty.evidence["breaking_news_nudge_bps"],
            places=3,
        )


class AntiDoubleCountingTests(unittest.TestCase):
    """Remaining-move discipline: never stack TA + news on the same tape."""

    def test_overlap_is_trimmed_below_both_naive_combinations(self) -> None:
        tick = _utc(2026, 12, 15, 10, 0)
        with tempfile.TemporaryDirectory() as tmp:
            ohlcv = Path(tmp) / "ohlcv.sqlite3"
            _create_ohlcv(
                ohlcv,
                [
                    _xau_bar(tick - 900, XAUUSD),
                    _xau_bar(tick, XAUUSD * math.exp(18.0 / 10_000.0)),
                ],
            )
            signals = (
                _ta_signals(tick, pred=25.0, half=20.0)
                + _global_signals(
                    tick, effective=0.65, age_min=10.0, tape_bps=22.0
                )
            )
            synthesis = dx.synthesize_xau_desk(
                signals,
                tick_epoch=tick,
                clocks=_clocks(tick),
                ohlcv_db_path=ohlcv,
            )
        verdict = synthesis.horizons["60m"]
        self.assertTrue(verdict.overlap_detected)
        self.assertGreaterEqual(verdict.already_realized_bps, 10.0)
        self.assertLess(verdict.remaining_move_factor, 1.0)
        fused = verdict.fused_branch
        self.assertEqual(fused.meta["fusion_mode"], "FUSED_OVERLAP_TRIMMED")
        na_sum = abs(verdict.ta_branch.p50_bps) + abs(verdict.news_branch.p50_bps)
        self.assertLess(abs(fused.p50_bps), na_sum)
        self.assertLess(
            abs(fused.p50_bps), max(abs(verdict.ta_branch.p50_bps), abs(verdict.news_branch.p50_bps))
        )
        # Variance is never shrunk on a trimmed overlap.
        self.assertGreaterEqual(
            fused.p90_bps - fused.p10_bps,
            (verdict.ta_branch.p90_bps - verdict.ta_branch.p10_bps) - 0.01,
        )


class ConditionalConflictTests(unittest.TestCase):
    """Conditional conflict rules (noise-filtered TA vs. shock override)."""

    def test_l1_rhetoric_opposing_ta_loses(self) -> None:
        tick = _utc(2026, 12, 15, 10, 0)
        signals = (
            _ta_signals(tick, pred=25.0)
            + _global_signals(
                tick,
                effective=-0.60,
                ladder="L1_RHETORIC",
                event_status="SPECULATION",
                tape_status="TAPE_PRICED_IN_FLAT",
                tape_confirmed=0,
                priced_in=1,
                tape_bps=0.0,
            )
        )
        synthesis = dx.synthesize_xau_desk(
            signals, tick_epoch=tick, clocks=_clocks(tick)
        )
        fused = synthesis.horizons["60m"].fused_branch
        self.assertEqual(
            fused.meta["fusion_mode"], "FUSED_TA_DOMINANT_NOISE_FILTERED"
        )
        self.assertGreater(fused.p50_bps, 0.0)

    def test_l4_occurred_tape_confirmed_shock_overrides(self) -> None:
        tick = _utc(2026, 12, 15, 10, 0)
        signals = (
            _ta_signals(tick, pred=25.0)
            + _global_signals(
                tick,
                effective=-0.70,
                ladder="L4_KINETIC_CLOSURE",
                event_status="OCCURRED",
                tape_status="TAPE_CONFIRMED",
                tape_confirmed=1,
                priced_in=0,
                age_min=45.0,
            )
        )
        synthesis = dx.synthesize_xau_desk(
            signals, tick_epoch=tick, clocks=_clocks(tick)
        )
        verdict = synthesis.horizons["60m"]
        fused = verdict.fused_branch
        self.assertEqual(fused.meta["fusion_mode"], "FUSED_SHOCK_OVERRIDE")
        self.assertLess(fused.p50_bps, 0.0)
        ta_width = verdict.ta_branch.p90_bps - verdict.ta_branch.p10_bps
        self.assertGreater(fused.p90_bps - fused.p10_bps, ta_width)

    def test_second_opinion_conflict_widens_without_double_damping_pred(self) -> None:
        tick = _utc(2026, 12, 15, 10, 0)
        agree = dx.synthesize_xau_desk(
            _cloud_signals(
                tick, pred=12.0, second_opinion={"agreement_state": "AGREE"}
            ),
            tick_epoch=tick,
            clocks=_clocks(tick),
        ).horizons["60m"].news_branch
        conflict = dx.synthesize_xau_desk(
            _cloud_signals(
                tick, pred=12.0, second_opinion={"agreement_state": "CONFLICT"}
            ),
            tick_epoch=tick,
            clocks=_clocks(tick),
        ).horizons["60m"].news_branch
        self.assertEqual(conflict.meta["second_opinion_verdict"], "CONFLICT")
        # `pred_bps` is never double-damped (the strategist already did that).
        self.assertAlmostEqual(agree.p50_bps, conflict.p50_bps, places=3)
        self.assertGreater(
            conflict.p90_bps - conflict.p10_bps,
            agree.p90_bps - agree.p10_bps,
        )
        self.assertLess(conflict.confidence, agree.confidence)


def _write_macro_calendar(path: Path, events: list[dict], observed_epoch: int) -> None:
    store = MacroCalendarStore(path)
    store.init_schema()
    store.upsert_events(events, observed_epoch)
    store.close()


class ShieldIntegrationTests(unittest.TestCase):
    """Phase 0B pre-event shield on the ``XAU`` channel only."""

    def test_us_cpi_t_minus_15m_abstains_and_widens(self) -> None:
        tick = _utc(2026, 12, 15, 10, 0)
        cpi_epoch = tick + 900
        signals = _ta_signals(tick) + _global_signals(tick, effective=0.65)
        baseline = dx.synthesize_xau_desk(
            signals, tick_epoch=tick, clocks=_clocks(tick)
        )
        with tempfile.TemporaryDirectory() as tmp:
            cal_db = Path(tmp) / "macro_calendar.sqlite3"
            _write_macro_calendar(
                cal_db,
                [
                    build_calendar_event(
                        country="US",
                        title_en="CPI y/y",
                        event_epoch=cpi_epoch,
                        importance="High",
                        forecast=3.2,
                        previous=3.1,
                    )
                ],
                tick - 600,
            )
            shielded = dx.synthesize_xau_desk(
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
        self.assertEqual(len(verdict.conditional_scenarios), 3)
        self.assertEqual(
            [item["scenario"] for item in verdict.conditional_scenarios],
            ["ABOVE_FORECAST", "INLINE", "BELOW_FORECAST"],
        )
        base_fused = baseline.horizons["60m"].fused_branch
        base_width = base_fused.p90_bps - base_fused.p10_bps
        shield_width = fused.p90_bps - fused.p10_bps
        self.assertAlmostEqual(shield_width / base_width, 1.35, places=2)
        self.assertEqual(fused.meta["fusion_mode"], "SHIELD_ABSTAIN")
        self.assertTrue(shielded.active_event_cluster_key)

    def test_iran_gold_coin_auction_never_blocks_xau(self) -> None:
        tick = _utc(2026, 12, 15, 10, 0)
        auction_epoch = tick + 900
        signals = _ta_signals(tick) + _global_signals(tick, effective=0.65)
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
            self.assertIn("BUBBLE", event["channel_map"])
            self.assertNotIn("XAU", event["channel_map"])
            _write_macro_calendar(cal_db, [event], tick - 600)
            synthesis = dx.synthesize_xau_desk(
                signals,
                tick_epoch=tick,
                clocks=_clocks(tick),
                macro_calendar_db_path=cal_db,
            )
        for horizon, verdict in synthesis.horizons.items():
            self.assertEqual(verdict.shield_mode, "CLEAR", horizon)
            self.assertNotEqual(
                verdict.fused_branch.meta["fusion_mode"], "SHIELD_ABSTAIN"
            )
            self.assertEqual(verdict.conditional_scenarios, [])


class EndToEndLedgerTests(unittest.TestCase):
    """Desk branches log + settle on the shared canonical clock."""

    def test_three_branches_log_and_settle_from_extra_branches(self) -> None:
        tick = _utc(2026, 12, 15, 10, 0)  # 10:00 UTC is a 5m bucket boundary
        self.assertEqual(tick % 300, 0)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ohlcv = root / "ohlcv.sqlite3"
            _create_ohlcv(
                ohlcv,
                [_xau_bar(tick - 300, XAUUSD), _xau_bar(tick, XAUUSD)],
            )
            signals = _ta_signals(tick) + _global_signals(tick, effective=0.65)
            latest = root / dx.DEFAULT_DESK_XAU_LATEST_JSON.name
            synthesis, branches = dx.run_xau_desk_cycle(
                signals,
                tick_epoch=tick,
                ohlcv_db_path=ohlcv,
                macro_calendar_db_path=None,
                macro_calendar_latest_path=None,
                latest_json_path=latest,
            )
            self.assertEqual(len(branches), 9)
            self.assertTrue(latest.exists())
            payload = json.loads(latest.read_text(encoding="utf-8"))
            self.assertEqual(payload["schema_version"], dx.DESK_XAU_SCHEMA_VERSION)
            self.assertEqual(sorted(payload["horizons"]), ["240m", "30m", "60m"])
            self.assertEqual(
                list(
                    root.glob(f".{dx.DEFAULT_DESK_XAU_LATEST_JSON.name}.tmp-*")
                ),
                [],
            )
            self.assertEqual(
                {branch.branch_id for branch in branches},
                {"xau_pure_ta", "xau_news_only", "xau_desk_fused"},
            )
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
            self.assertEqual(synthesis.tick_epoch, tick)
            conn = sqlite3.connect(str(db))
            conn.row_factory = sqlite3.Row
            try:
                rows = conn.execute(
                    "SELECT branch_id, horizon, tick_epoch "
                    "FROM eval_branch_predictions "
                    "WHERE branch_id IN ('xau_pure_ta','xau_news_only','xau_desk_fused')"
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
            finally:
                conn.close()
        self.assertEqual(len(rows), 9)
        self.assertEqual(sorted(tick_rows), ["240m", "30m", "60m"])
        for row in rows:
            self.assertEqual(int(row["tick_epoch"]), tick)
            horizon = str(row["horizon"])
            origin, target = tick_rows[horizon]
            self.assertEqual(origin, tick)
            self.assertEqual(target, origin + HORIZON_SECONDS[horizon])

    def test_extra_branches_settle_on_post_target_xau_bars(self) -> None:
        tick = _utc(2026, 12, 15, 10, 0)
        target = tick + 3_600
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ohlcv = root / "ohlcv.sqlite3"
            _create_ohlcv(
                ohlcv,
                [
                    _xau_bar(tick - 300, XAUUSD),
                    _xau_bar(tick, XAUUSD),
                    _xau_bar(target, XAUUSD * 1.003),
                ],
            )
            signals = _ta_signals(tick) + _global_signals(tick, effective=0.65)
            _synthesis, branches = dx.run_xau_desk_cycle(
                signals,
                tick_epoch=tick,
                ohlcv_db_path=ohlcv,
                macro_calendar_db_path=None,
                macro_calendar_latest_path=None,
                latest_json_path=root / "desk.json",
            )
            db = root / "eval.sqlite3"
            el.run_eval_ledger_cycle(
                {},
                signals,
                db_path=db,
                latest_json_path=root / "eval_latest.json",
                ohlcv_db_path=ohlcv,
                extra_branches=branches,
                now_epoch=tick,
            )
            settled = el.EvalLedgerStore(db).settle_matured_outcomes(
                ohlcv, now_epoch=target + 900
            )
            conn = sqlite3.connect(str(db))
            conn.row_factory = sqlite3.Row
            try:
                scored = {
                    str(row["branch_id"])
                    for row in conn.execute(
                        "SELECT branch_id FROM eval_branch_scores "
                        "WHERE horizon = '60m'"
                    ).fetchall()
                }
            finally:
                conn.close()
        self.assertGreaterEqual(int(settled["branch_scores_written"]), 3)
        self.assertTrue(
            {"xau_pure_ta", "xau_news_only", "xau_desk_fused"}.issubset(scored)
        )


@unittest.skipUnless(HAVE_NUMPY, "orchestrator script imports numpy pods")
class OrchestratorDeskWiringTests(unittest.TestCase):
    """``--skip-desk-xau`` parsing and fail-open wiring."""

    def _module(self):
        spec = importlib.util.spec_from_file_location(
            "run_pod_orchestrator_desk_under_test", SCRIPT_PATH
        )
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module

    def test_skip_flag_parsing_and_default(self) -> None:
        module = self._module()
        args = module._parse_args(["--tick", "--skip-desk-xau"])
        self.assertTrue(args.skip_desk_xau)
        self.assertFalse(module._parse_args(["--tick"]).skip_desk_xau)
        self.assertEqual(
            str(module.DEFAULT_DESK_XAU_LATEST_JSON.name), "desk_xau_latest.json"
        )

    def test_desk_runs_before_ledger_and_publishes_summary(self) -> None:
        module = self._module()
        tick = _utc(2026, 12, 15, 10, 0)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            output_dir = root / "pod_out"
            output_dir.mkdir()
            common = [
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
            ]
            args = module._parse_args(
                ["--tick", "--skip-shadow-bubble", "--skip-p2-shadow", *common]
            )
            summary = module._run_tick(args, output_dir)
            self.assertEqual(summary["desk_xau"]["status"], "OK")
            self.assertEqual(
                sorted(summary["desk_xau"]["horizons"]),
                ["240m", "30m", "60m"],
            )
            self.assertEqual(summary["desk_xau"]["branches"], 9)
            self.assertTrue(summary["desk_xau"]["non_binding"])
            desk_json = output_dir / module.DEFAULT_DESK_XAU_LATEST_JSON.name
            self.assertTrue(desk_json.exists())
            self.assertIn(str(desk_json), summary["outputs"])
            payload = json.loads(desk_json.read_text(encoding="utf-8"))
            self.assertEqual(
                payload["schema_version"], dx.DESK_XAU_SCHEMA_VERSION
            )
            self.assertEqual(payload["branch_ids"][0], "xau_pure_ta")

    def test_desk_fail_open_when_cycle_raises(self) -> None:
        from unittest import mock

        module = self._module()
        tick = _utc(2026, 12, 15, 10, 0)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            output_dir = root / "pod_out"
            output_dir.mkdir()
            args = module._parse_args(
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
                ]
            )
            with mock.patch.object(
                module,
                "run_xau_desk_cycle",
                side_effect=RuntimeError("desk boom"),
            ):
                summary = module._run_tick(args, output_dir)
            self.assertEqual(summary["desk_xau"]["status"], "ERROR")
            self.assertIn("desk boom", summary["desk_xau"]["error"])
            self.assertTrue((output_dir / "scenarios_latest.json").exists())


class AuditRegressionTests(unittest.TestCase):
    """Edge-case regressions caught during Gemini Phase 1 line-by-line audit."""

    def test_custom_reopen_fallback_prior_is_respected_and_outage_guarded(self) -> None:
        tick = _utc(2026, 12, 20, 21, 0)
        synthesis = dx.synthesize_xau_desk(
            _ta_signals(tick) + _cloud_signals(tick, pred=5.0, weekend_gap_bps=10.0),
            tick_epoch=tick,
            clocks=_clocks(tick),
            priors={"reopen_fallback_sigma_bps": {"240m": 77.0}},
        )
        verdict = synthesis.horizons["240m"]
        self.assertEqual(float(verdict.fused_branch.meta["reopen_sigma_bps"]), 77.0)

        # Weekend reopen followed by a 5-day data outage must fall back to the
        # reopen bar itself rather than measuring a 5-day price jump.
        with tempfile.TemporaryDirectory() as tmp:
            ohlcv = Path(tmp) / "ohlcv.sqlite3"
            bars: list[tuple[str, int, float]] = []
            base_friday = _utc(2026, 10, 2, 21, 55)
            for week in range(6):
                friday = base_friday + week * 7 * 86_400
                sunday = _utc(2026, 10, 4, 22, 0) + week * 7 * 86_400
                bars.append(_xau_bar(friday, XAUUSD))
                bars.append(_xau_bar(sunday, XAUUSD * 1.005))  # +50 bps reopen
                # Next bar is 5 days later at +400 bps (must NOT be selected!)
                bars.append(_xau_bar(sunday + 4 * 86_400, XAUUSD * 1.04))
            _create_ohlcv(ohlcv, bars)
            sigma, gaps = dx.load_empirical_xau_reopen_sigma_bps(
                ohlcv, origin_bar_epoch=tick, horizon="240m"
            )
        self.assertGreaterEqual(gaps, 4)
        self.assertLess(sigma, 80.0)

    def test_priced_in_flat_catalyst_does_not_override_cloud_strategist(self) -> None:
        tick = _utc(2026, 12, 15, 10, 0)
        signals = (
            _ta_signals(tick, pred=5.0)
            + _cloud_signals(tick, pred=-14.0, source_bar_epoch=tick - 5_400)
            + _global_signals(
                tick,
                effective=0.20,
                ladder="L2_SIGNAL_TALKS",
                age_min=5.0,
                tape_status="TAPE_PRICED_IN_FLAT",
                tape_bps=1.0,
                tape_confirmed=0,
                priced_in=1,
            )
        )
        verdict = dx.synthesize_xau_desk(
            signals, tick_epoch=tick, clocks=_clocks(tick)
        ).horizons["60m"]
        self.assertFalse(verdict.fresh_breaking_since_strategist)
        self.assertEqual(verdict.news_branch.meta["rt_weight"], 0.25)

    def test_overlap_without_ohlcv_db_still_trims_using_catalyst_tape_bps(self) -> None:
        tick = _utc(2026, 12, 15, 10, 0)
        signals = _ta_signals(tick, pred=25.0, half=20.0) + _global_signals(
            tick, effective=0.65, age_min=10.0, tape_bps=22.0
        )
        verdict = dx.synthesize_xau_desk(
            signals, tick_epoch=tick, clocks=_clocks(tick), ohlcv_db_path=None
        ).horizons["60m"]
        self.assertTrue(verdict.overlap_detected)
        self.assertEqual(verdict.fusion_mode, "FUSED_OVERLAP_TRIMMED")
        self.assertGreater(float(verdict.fused_branch.meta["consumed_fraction"]), 0.5)
        self.assertLess(verdict.remaining_move_factor, 0.70)

    def test_unrelated_denied_rumor_does_not_downgrade_occurred_l2_conflict(self) -> None:
        tick = _utc(2026, 12, 15, 10, 0)
        global_sigs = _global_signals(
            tick,
            effective=-0.55,
            ladder="L2_SIGNAL_TALKS",
            event_status="OCCURRED",
            tape_status="TAPE_CONFIRMED",
            tape_confirmed=1,
            age_min=45.0,
        )
        for item in global_sigs:
            item["evidence"]["event_status_counts"] = {"OCCURRED": 1, "DENIED": 1}
        verdict = dx.synthesize_xau_desk(
            _ta_signals(tick, pred=25.0) + global_sigs,
            tick_epoch=tick,
            clocks=_clocks(tick),
        ).horizons["60m"]
        self.assertEqual(verdict.fusion_mode, "FUSED_CONFLICT_SHRUNK")

    def test_quiet_news_day_preserves_sharp_ta_band(self) -> None:
        tick = _utc(2026, 12, 15, 10, 0)
        signals = _ta_signals(tick, pred=22.0, half=14.0) + _global_signals(
            tick,
            effective=0.0,
            ladder="NONE",
            tape_confirmed=0,
            tape_bps=0.0,
        )
        verdict = dx.synthesize_xau_desk(
            signals, tick_epoch=tick, clocks=_clocks(tick)
        ).horizons["60m"]
        ta_width = verdict.ta_branch.p90_bps - verdict.ta_branch.p10_bps
        fused_width = verdict.fused_branch.p90_bps - verdict.fused_branch.p10_bps
        self.assertAlmostEqual(fused_width, ta_width, delta=0.5)

    def test_missing_cloud_band_uses_cloud_shock_base_half(self) -> None:
        tick = _utc(2026, 12, 15, 10, 0)
        cloud_sig = {
            "pod_name": "xau_cloud_news_pod",
            "horizon": "60m",
            "status": "OK",
            "pred_bps": 10.0,
            "p10_bps": None,
            "p90_bps": None,
            "confidence": 0.6,
            "source_bar_epoch": tick - 600,
            "evidence": {
                "target_epoch": tick + 3_600,
                "shock_band_multiplier": 1.25,
            },
        }
        verdict = dx.synthesize_xau_desk(
            [cloud_sig], tick_epoch=tick, clocks=_clocks(tick)
        ).horizons["60m"]
        # 60m base_half = 30.0, shock_c = 1.25 -> half = 37.5 -> width = 75.0
        self.assertAlmostEqual(
            verdict.news_branch.p90_bps - verdict.news_branch.p10_bps,
            75.0,
            delta=0.5,
        )
