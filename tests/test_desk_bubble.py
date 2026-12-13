"""Tests for the V3.3 Phase 3 Bubble & Microstructure Desk (``desk_bubble.py``)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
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
from core.market_intelligence.pod_orchestrator import desk_bubble as dbz
from core.market_intelligence.pod_orchestrator import eval_ledger as el

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPT_PATH = REPO_ROOT / "scripts" / "run_pod_orchestrator.py"
HAVE_NUMPY = importlib.util.find_spec("numpy") is not None
HORIZON_SECONDS = {"30m": 1_800, "60m": 3_600, "240m": 14_400}
TEHRAN_TZ = timezone(timedelta(hours=3, minutes=30))
HERAT_TOMAN = 92_000.0
XAU_USD = 2_650.0
MESGHAL_F = el.MESGHAL_PER_OUNCE_FACTOR
PARITY_TOMAN = XAU_USD * HERAT_TOMAN * MESGHAL_F


def _utc(year: int, month: int, day: int, hour: int, minute: int = 0) -> int:
    return int(
        datetime(year, month, day, hour, minute, tzinfo=timezone.utc).timestamp()
    )


def _tehran(year: int, month: int, day: int, hour: int, minute: int = 0) -> int:
    return int(
        datetime(year, month, day, hour, minute, tzinfo=TEHRAN_TZ).timestamp()
    )


def _clocks(tick: int, *, origin: int | None = None) -> dict[str, dict[str, object]]:
    """Clock dicts with an empty ``tehran_state`` so the desk classifies itself."""

    start = int(tick if origin is None else origin)
    return {
        horizon: {
            "tick_epoch": int(tick),
            "horizon": horizon,
            "origin_bar_epoch": start,
            "target_epoch": start + seconds,
            "tehran_date": "",
            "tehran_state": "",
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
        "evidence": payload,
    }


def _bubble_pod_signals(
    tick: int,
    *,
    pred_bps: float = 10.0,
    p10_bps: float = -15.0,
    p90_bps: float = 35.0,
    start_bubble_bps: float = 120.0,
    sigma_bps: float = 20.0,
    bundle_id: str = "shadow-20261212T115311Z",
    horizons: tuple[str, ...] = ("30m", "60m", "240m"),
) -> list[dict]:
    return [
        _signal(
            "bubble_pod",
            horizon,
            tick,
            pred_bps=pred_bps,
            p10_bps=p10_bps,
            p90_bps=p90_bps,
            confidence=0.6,
            evidence={
                "start_bubble_bps": float(start_bubble_bps),
                "sigma_bps": float(sigma_bps),
                "agreement_ratio": 0.8,
                "bundle_id": bundle_id,
                "fusion_source": "validated_arms",
            },
        )
        for horizon in horizons
    ]


def _regime_signals(
    tick: int,
    *,
    bubble_z_288: float = 0.0,
    session_block: str | None = None,
    horizons: tuple[str, ...] = ("30m", "60m", "240m"),
) -> list[dict]:
    out: list[dict] = []
    for horizon in horizons:
        out.append(
            _signal(
                "market_regime_pod",
                horizon,
                tick,
                evidence={"bubble_z_288": float(bubble_z_288)},
            )
        )
        if session_block is not None:
            out.append(
                _signal(
                    "regime_time_pod",
                    horizon,
                    tick,
                    pred_bps=0.0,
                    evidence={
                        "session_block": str(session_block),
                        "eb_60m_bps": 0.0,
                        "gbm_bps": 0.0,
                    },
                )
            )
    return out


def _iran_news_signals(
    tick: int,
    *,
    bazaar_closure: bool = False,
    event_status: str = "OCCURRED",
    tape_confirmed: int = 1,
    horizons: tuple[str, ...] = ("30m", "60m", "240m"),
) -> list[dict]:
    return [
        _signal(
            "iran_news_pod",
            horizon,
            tick,
            pred_bps=10.0,
            evidence={
                "bazaar_closure_alert": bool(bazaar_closure),
                "event_status_counts": {event_status: 1},
                "tape_confirmed_count": int(tape_confirmed),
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


class _StepParityWalker:
    """Deterministic 30m parity walk with ``absh = base * parity ** expo``.

    Because ``log(absh / parity) = (expo - 1) * log(parity) + const``, every
    window satisfies ``Delta B = (expo - 1) * r_parity`` exactly, so a causal
    OLS must recover ``expo - 1`` for every horizon and window phase.
    """

    def __init__(self, *, expo: float = 0.45, seed: int = 12_345) -> None:
        self.expo = float(expo)
        self.seed = int(seed)
        self.level = 0.0
        self.step = 0.0

    def _next_step(self) -> float:
        self.seed = (1_103_515_245 * self.seed + 12_345) % (2**31)
        return -90.0 + float(self.seed % 180)

    def bars(
        self,
        *,
        start_tehran_day: datetime,
        days: int,
        xau_until_day: int | None = None,
        overnight_jump_bps: float = 0.0,
        buy: float = 12.0,
        sell: float = 8.0,
    ) -> list[tuple[str, int, float, float, float]]:
        rows: list[tuple[str, int, float, float, float]] = []
        for day in range(days):
            day_open = start_tehran_day + timedelta(days=day)
            if overnight_jump_bps and day > 0:
                self.level += overnight_jump_bps
            for index in range(143):  # 09:05 .. 20:55 Tehran, 5m cadence
                if index % 6 == 0:
                    self.step = self._next_step()
                    self.level += self.step
                close_epoch = int(day_open.timestamp()) + index * 300
                parity = PARITY_TOMAN * math.exp(self.level / 10_000.0)
                absh = PARITY_TOMAN * math.exp(self.expo * self.level / 10_000.0)
                rows.append((el.ABSHODEH_SERIES, close_epoch, absh, buy, sell))
                rows.append((el.HERAT_SERIES, close_epoch, HERAT_TOMAN, 10, 10))
                if xau_until_day is None or day < xau_until_day:
                    rows.append(
                        (
                            el.XAU_SERIES,
                            close_epoch,
                            parity / HERAT_TOMAN / MESGHAL_F,
                            10,
                            10,
                        )
                    )
        return rows



def _target_bar_rows(
    tick: int,
    *,
    horizons: tuple[str, ...] = ("30m", "60m", "240m"),
    start_level_bps: float = 100.0,
    end_level_bps: float = 140.0,
) -> list[tuple[str, int, float, float, float]]:
    """Closed origin bars at ``tick`` plus post-target bubble-compressed bars."""

    def triple(level_bps: float) -> tuple[float, float, float]:
        xau = XAU_USD * math.exp(level_bps / 10_000.0)
        absh = PARITY_TOMAN * math.exp(0.45 * level_bps / 10_000.0)
        return absh, HERAT_TOMAN, xau

    rows: list[tuple[str, int, float, float, float]] = []
    for level in (start_level_bps * 0.99, start_level_bps):
        absh, herat, xau = triple(level)
        rows.append((el.ABSHODEH_SERIES, tick - 300, absh, 10, 10))
        rows.append((el.HERAT_SERIES, tick - 300, herat, 10, 10))
        rows.append((el.XAU_SERIES, tick - 300, xau, 10, 10))
        rows.append((el.ABSHODEH_SERIES, tick, absh, 10, 10))
        rows.append((el.HERAT_SERIES, tick, herat, 10, 10))
        rows.append((el.XAU_SERIES, tick, xau, 10, 10))
    absh, herat, xau = triple(end_level_bps)
    for horizon in horizons:
        target = tick + HORIZON_SECONDS[horizon]
        rows.append((el.ABSHODEH_SERIES, target, absh, 10, 10))
        rows.append((el.HERAT_SERIES, target, herat, 10, 10))
        rows.append((el.XAU_SERIES, target, xau, 10, 10))
    return rows


def _write_macro_calendar(path: Path, events: list[dict], observed_epoch: int) -> None:
    store = MacroCalendarStore(path)
    store.init_schema()
    store.upsert_events(events, observed_epoch)
    store.close()



class PureStdlibImportTests(unittest.TestCase):
    """The desk must import under the system interpreter with no numpy."""

    def test_desk_bubble_imports_pure_stdlib(self) -> None:
        completed = subprocess.run(
            [
                "/usr/bin/python3",
                "-c",
                "import core.market_intelligence.pod_orchestrator.desk_bubble;"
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
        import re

        source = (
            REPO_ROOT
            / "core"
            / "market_intelligence"
            / "pod_orchestrator"
            / "desk_bubble.py"
        ).read_text(encoding="utf-8")
        # Drop docstrings/comments so only executable source is audited.
        code = re.sub(r'""".*?"""', "", source, flags=re.S)
        code = "\n".join(
            line for line in code.splitlines() if not line.strip().startswith("#")
        )
        for forbidden in (
            "numpy",
            "pandas",
            "scipy",
            "lightgbm",
            "pyarrow",
            "requests",
            "httpx",
            "pod_orchestrator.bus",
            "from .bus",
            "specialists_v2",
            "HERAT_TRADES",
            "offer_microstructure_pod",
        ):
            self.assertNotIn(forbidden, code)


class TargetPurityTests(unittest.TestCase):
    """Abshodeh-native pod ``pred_bps`` must never leak into the Delta B target."""

    def _abshodeh_pods(self, tick: int, sign: float) -> list[dict]:
        out: list[dict] = []
        for horizon in ("30m", "60m", "240m"):
            out.append(
                _signal(
                    "offer_microstructure_pod",
                    horizon,
                    tick,
                    pred_bps=80.0 * sign,
                    p10_bps=-90.0 * sign,
                    p90_bps=90.0 * sign,
                    evidence={"raw_bps": 80.0 * sign},
                )
            )
            out.append(
                _signal(
                    "regime_time_pod",
                    horizon,
                    tick,
                    pred_bps=80.0 * sign,
                    p10_bps=-90.0 * sign,
                    p90_bps=90.0 * sign,
                    evidence={
                        "session_block": "midday_11_15",
                        "eb_60m_bps": 80.0 * sign,
                        "gbm_bps": 80.0 * sign,
                    },
                )
            )
        return out

    def test_flipping_abshodeh_pods_keeps_all_five_branches_bit_identical(
        self,
    ) -> None:
        tick = _utc(2026, 12, 15, 10, 0)
        base = _bubble_pod_signals(tick) + _regime_signals(
            tick, bubble_z_288=0.4, session_block="midday_11_15"
        )
        with tempfile.TemporaryDirectory() as tmp:
            ohlcv = Path(tmp) / "ohlcv.sqlite3"
            walker = _StepParityWalker()
            _create_ohlcv(
                ohlcv,
                walker.bars(
                    start_tehran_day=datetime(2026, 12, 2, 9, 5, tzinfo=TEHRAN_TZ),
                    days=12,
                )
                + _target_bar_rows(tick),
            )
            positive = dbz.synthesize_bubble_desk(
                base + self._abshodeh_pods(tick, 1.0),
                tick_epoch=tick,
                clocks=_clocks(tick),
                ohlcv_db_path=ohlcv,
            )
            negative = dbz.synthesize_bubble_desk(
                base + self._abshodeh_pods(tick, -1.0),
                tick_epoch=tick,
                clocks=_clocks(tick),
                ohlcv_db_path=ohlcv,
            )
        self.assertEqual(len(positive.all_branch_predictions()), 15)
        for horizon in ("30m", "60m", "240m"):
            first = positive.horizons[horizon]
            second = negative.horizons[horizon]
            pairs = (
                (first.base_branch, second.base_branch),
                (first.offer_session_branch, second.offer_session_branch),
                (first.cond_herat_up_branch, second.cond_herat_up_branch),
                (first.cond_herat_flat_branch, second.cond_herat_flat_branch),
                (first.cond_herat_down_branch, second.cond_herat_down_branch),
            )
            for branch_a, branch_b in pairs:
                self.assertEqual(branch_a.branch_id, branch_b.branch_id)
                self.assertEqual(branch_a.p10_bps, branch_b.p10_bps)
                self.assertEqual(branch_a.p50_bps, branch_b.p50_bps)
                self.assertEqual(branch_a.p90_bps, branch_b.p90_bps)
                self.assertEqual(branch_a.prob_up, branch_b.prob_up)
                self.assertEqual(branch_a.prob_range, branch_b.prob_range)
                self.assertEqual(branch_a.prob_down, branch_b.prob_down)
            self.assertEqual(
                first.conditional_response_curve,
                second.conditional_response_curve,
            )



class OfferSessionIntegrationTests(unittest.TestCase):
    """Delta B-native Abshodeh offer/book features + causal session prior."""

    def _recent_offer_db(
        self,
        root: Path,
        tick: int,
        *,
        buy: float,
        sell: float,
        physical_ratio: float,
    ) -> Path:
        ohlcv = root / f"offer_{int(buy)}_{int(sell)}.sqlite3"
        rows: list[tuple[str, int, float, float, float]] = []
        for index in range(24):
            epoch = tick - 300 * (24 - index)
            absh = PARITY_TOMAN
            rows.append((el.ABSHODEH_SERIES, epoch, absh, buy, sell))
            rows.append((el.HERAT_SERIES, epoch, HERAT_TOMAN, 10, 10))
            rows.append((el.XAU_SERIES, epoch, XAU_USD, 10, 10))
            rows.append(
                (
                    dbz.PHYSICAL_TOMORROW_SERIES,
                    epoch,
                    absh * physical_ratio,
                    5,
                    5,
                )
            )
            rows.append((dbz.SWIM_TOMORROW_SERIES, epoch, absh * 1.001, 5, 5))
        _create_ohlcv(ohlcv, rows)
        return ohlcv

    def test_offer_features_shift_within_bounded_cap(self) -> None:
        tick = _utc(2026, 12, 15, 10, 0)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            buy_heavy = self._recent_offer_db(
                root, tick, buy=40.0, sell=2.0, physical_ratio=0.99
            )
            sell_heavy = self._recent_offer_db(
                root, tick, buy=2.0, sell=40.0, physical_ratio=1.01
            )
            first = dbz.synthesize_bubble_desk(
                _bubble_pod_signals(tick),
                tick_epoch=tick,
                clocks=_clocks(tick),
                ohlcv_db_path=buy_heavy,
            ).horizons["60m"]
            second = dbz.synthesize_bubble_desk(
                _bubble_pod_signals(tick),
                tick_epoch=tick,
                clocks=_clocks(tick),
                ohlcv_db_path=sell_heavy,
            ).horizons["60m"]
        cap = dbz.BUBBLE_DESK_DEFAULT_PRIORS["offer_adj_cap_bps"]["60m"]
        for verdict in (first, second):
            branch = verdict.offer_session_branch
            self.assertTrue(branch.available)
            self.assertTrue(branch.meta["offer_features_available"])
            self.assertLessEqual(abs(branch.meta["offer_adj_bps"]), cap + 1e-9)
            self.assertAlmostEqual(
                branch.p50_bps - verdict.base_branch.p50_bps,
                branch.meta["offer_adj_bps"]
                + branch.meta["session_adj_bps"]
                + branch.meta["auction_adj_bps"],
                places=2,
            )
        self.assertGreater(first.offer_session_branch.meta["offer_adj_bps"], 0.0)
        self.assertLess(second.offer_session_branch.meta["offer_adj_bps"], 0.0)
        self.assertNotEqual(
            first.offer_session_branch.p50_bps,
            second.offer_session_branch.p50_bps,
        )

    def test_herat_trades_series_never_changes_the_offer_branch(self) -> None:
        tick = _utc(2026, 12, 15, 10, 0)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            rows: list[tuple[str, int, float, float, float]] = []
            for index in range(24):
                epoch = tick - 300 * (24 - index)
                rows.append((el.ABSHODEH_SERIES, epoch, PARITY_TOMAN, 18, 6))
                rows.append((el.HERAT_SERIES, epoch, HERAT_TOMAN, 10, 10))
                rows.append((el.XAU_SERIES, epoch, XAU_USD, 10, 10))
            plain = root / "plain.sqlite3"
            _create_ohlcv(plain, rows)
            noisy = root / "noisy.sqlite3"
            _create_ohlcv(
                noisy,
                rows
                + [
                    ("HERAT_TRADES", tick - 300, 1.0, 9_999.0, 0.0),
                    ("HERAT_TRADES", tick, 99.0, 0.0, 9_999.0),
                ],
            )
            first = dbz.synthesize_bubble_desk(
                _bubble_pod_signals(tick),
                tick_epoch=tick,
                clocks=_clocks(tick),
                ohlcv_db_path=plain,
            ).horizons["60m"]
            second = dbz.synthesize_bubble_desk(
                _bubble_pod_signals(tick),
                tick_epoch=tick,
                clocks=_clocks(tick),
                ohlcv_db_path=noisy,
            ).horizons["60m"]
        self.assertEqual(
            first.offer_session_branch.p50_bps,
            second.offer_session_branch.p50_bps,
        )
        self.assertEqual(
            first.offer_session_branch.p10_bps,
            second.offer_session_branch.p10_bps,
        )
        self.assertEqual(
            first.offer_session_branch.p90_bps,
            second.offer_session_branch.p90_bps,
        )


    def test_causal_session_delta_b_prior_is_empirical_bayes_shrunk(self) -> None:
        tick = _utc(2026, 12, 15, 10, 0)
        with tempfile.TemporaryDirectory() as tmp:
            ohlcv = Path(tmp) / "ohlcv.sqlite3"
            # Every 30m bucket lifts parity by exactly +100 bps while Abshodeh
            # moves only +45 bps, so every window's Delta B is exactly -55 bps.
            rows: list[tuple[str, int, float, float, float]] = []
            level = 0.0
            for day in range(14):
                day_open = datetime(
                    2026, 12, 1, 9, 5, tzinfo=TEHRAN_TZ
                ) + timedelta(days=day)
                for index in range(143):
                    if index % 6 == 0:
                        level += 100.0
                    epoch = int(day_open.timestamp()) + index * 300
                    parity = PARITY_TOMAN * math.exp(level / 10_000.0)
                    absh = PARITY_TOMAN * math.exp(0.45 * level / 10_000.0)
                    rows.append((el.ABSHODEH_SERIES, epoch, absh, 10, 10))
                    rows.append((el.HERAT_SERIES, epoch, HERAT_TOMAN, 10, 10))
                    rows.append(
                        (
                            el.XAU_SERIES,
                            epoch,
                            parity / HERAT_TOMAN / MESGHAL_F,
                            10,
                            10,
                        )
                    )
            _create_ohlcv(ohlcv, rows)
            capped = dbz.load_empirical_bubble_absorption(
                ohlcv,
                origin_bar_epoch=tick,
                horizon="30m",
                session_block="midday_11_15",
            )
            unclamped = dbz.load_empirical_bubble_absorption(
                ohlcv,
                origin_bar_epoch=tick,
                horizon="30m",
                session_block="midday_11_15",
                priors={"session_adj_cap_bps": {"30m": 60.0}},
            )
            all_windows = dbz.load_empirical_bubble_absorption(
                ohlcv,
                origin_bar_epoch=tick,
                horizon="30m",
                session_block="no_such_block",
            )
        self.assertGreaterEqual(capped["session_n"], 24)
        # Default cap clamps the shrunk -55 bps prior at exactly -4.0 bps.
        self.assertEqual(capped["session_delta_b_mean_bps"], -4.0)
        self.assertGreater(capped["session_shrinkage"], 0.0)
        self.assertLess(capped["session_shrinkage"], 1.0)
        n_session = unclamped["session_n"]
        expected = -55.0 * (n_session / (n_session + 40.0))
        self.assertAlmostEqual(
            unclamped["session_delta_b_mean_bps"], expected, places=2
        )
        self.assertEqual(all_windows["session_n"], 0)
        self.assertEqual(all_windows["session_delta_b_mean_bps"], 0.0)

    def test_overnight_tehran_jump_is_skipped_by_the_absorption_fit(self) -> None:
        tick = _utc(2026, 12, 15, 10, 0)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            calm = root / "calm.sqlite3"
            jumped = root / "jumped.sqlite3"
            _create_ohlcv(
                calm,
                _StepParityWalker().bars(
                    start_tehran_day=datetime(2026, 12, 1, 9, 5, tzinfo=TEHRAN_TZ),
                    days=14,
                ),
            )
            _create_ohlcv(
                jumped,
                _StepParityWalker().bars(
                    start_tehran_day=datetime(2026, 12, 1, 9, 5, tzinfo=TEHRAN_TZ),
                    days=14,
                    overnight_jump_bps=600.0,
                ),
            )
            first = dbz.load_empirical_bubble_absorption(
                calm, origin_bar_epoch=tick, horizon="60m", session_block="x"
            )
            second = dbz.load_empirical_bubble_absorption(
                jumped, origin_bar_epoch=tick, horizon="60m", session_block="x"
            )
        self.assertAlmostEqual(first["empirical_beta"], -0.55, delta=0.06)
        self.assertAlmostEqual(second["empirical_beta"], -0.55, delta=0.06)
        self.assertEqual(first["n_samples"], second["n_samples"])



class ConditionalAbsorptionPhysicsTests(unittest.TestCase):
    """State-dependent conditional absorption ``E[Delta B | r_parity]``."""

    def test_ols_recovers_negative_absorption_and_carries_saturday_xau(self) -> None:
        tick = _utc(2026, 12, 15, 10, 0)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            full = root / "full.sqlite3"
            carried = root / "carried.sqlite3"
            _create_ohlcv(
                full,
                _StepParityWalker().bars(
                    start_tehran_day=datetime(2026, 12, 1, 9, 5, tzinfo=TEHRAN_TZ),
                    days=14,
                ),
            )
            # XAUUSD prints only for the first 7 days (Friday close); the
            # Saturday/Sunday Tehran bars must carry that last print forward.
            _create_ohlcv(
                carried,
                _StepParityWalker().bars(
                    start_tehran_day=datetime(2026, 12, 1, 9, 5, tzinfo=TEHRAN_TZ),
                    days=14,
                    xau_until_day=7,
                ),
            )
            first = dbz.load_empirical_bubble_absorption(
                full, origin_bar_epoch=tick, horizon="60m", session_block="x"
            )
            second = dbz.load_empirical_bubble_absorption(
                carried, origin_bar_epoch=tick, horizon="60m", session_block="x"
            )
        self.assertGreaterEqual(first["n_samples"], 100)
        self.assertGreaterEqual(second["n_samples"], 100)
        self.assertLess(first["empirical_beta"], -0.3)
        self.assertGreaterEqual(first["empirical_beta"], -0.85)
        self.assertAlmostEqual(first["empirical_beta"], -0.55, delta=0.06)
        self.assertAlmostEqual(second["empirical_beta"], -0.55, delta=0.06)
        self.assertGreater(first["empirical_parity_sigma_bps"], 0.0)
        self.assertGreater(first["empirical_bubble_sigma_bps"], 0.0)
        self.assertGreater(first["empirical_resid_sigma_bps"], 0.0)

    def test_conditional_order_up_lt_flat_lt_down(self) -> None:
        tick = _utc(2026, 12, 15, 10, 0)
        synthesis = dbz.synthesize_bubble_desk(
            _bubble_pod_signals(tick) + _regime_signals(tick, bubble_z_288=0.0),
            tick_epoch=tick,
            clocks=_clocks(tick),
        )
        for horizon, verdict in synthesis.horizons.items():
            self.assertLess(
                verdict.cond_herat_up_branch.p50_bps,
                verdict.cond_herat_flat_branch.p50_bps,
                horizon,
            )
            self.assertLess(
                verdict.cond_herat_flat_branch.p50_bps,
                verdict.cond_herat_down_branch.p50_bps,
                horizon,
            )
            curve = verdict.conditional_response_curve
            self.assertLess(curve["beta_up"], 0.0)
            self.assertLess(curve["beta_down"], 0.0)
            self.assertGreaterEqual(curve["scenario_shock_bps"], 15.0)
            # No Abshodeh offer tape here -> the fused verdict is base-only.
            self.assertEqual(
                verdict.offer_session_branch.meta["fusion_mode"],
                "BUBBLE_BASE_ONLY",
            )

    def test_expected_parity_from_upstream_desks_anchors_the_flat_mean(self) -> None:
        from types import SimpleNamespace

        tick = _utc(2026, 12, 15, 10, 0)

        def _synth(state_attr: str, p50: float, state: str = "OPEN"):
            verdict = SimpleNamespace(
                fused_branch=SimpleNamespace(p50_bps=p50),
                **{state_attr: state},
            )
            return SimpleNamespace(
                horizons={h: verdict for h in ("30m", "60m", "240m")}
            )

        anchored = dbz.synthesize_bubble_desk(
            _bubble_pod_signals(tick) + _regime_signals(tick, bubble_z_288=0.0),
            tick_epoch=tick,
            clocks=_clocks(tick),
            xau_synthesis=_synth("xau_market_state", 25.0),
            herat_synthesis=_synth("herat_market_state", 25.0),
        ).horizons["60m"]
        curve = anchored.conditional_response_curve
        self.assertEqual(curve["expected_parity_bps"], 50.0)
        uncond = anchored.offer_session_branch.meta["uncond_p50_bps"]
        self.assertAlmostEqual(
            anchored.cond_herat_flat_branch.p50_bps,
            round(uncond - curve["beta_up"] * 50.0, 3),
            places=2,
        )
        self.assertGreater(
            anchored.cond_herat_flat_branch.p50_bps, uncond
        )
        closed = dbz.synthesize_bubble_desk(
            _bubble_pod_signals(tick) + _regime_signals(tick, bubble_z_288=0.0),
            tick_epoch=tick,
            clocks=_clocks(tick),
            xau_synthesis=_synth(
                "xau_market_state", 25.0, state="CLOSED_FULL_HORIZON"
            ),
            herat_synthesis=_synth("herat_market_state", -18.0),
        ).horizons["60m"]
        self.assertEqual(
            closed.conditional_response_curve["expected_parity_bps"], -18.0
        )

    def test_predict_conditional_delta_bubble_compresses_a_parity_rally(self) -> None:
        tick = _utc(2026, 12, 15, 10, 0)
        verdict = dbz.synthesize_bubble_desk(
            _bubble_pod_signals(tick) + _regime_signals(tick, bubble_z_288=1.2),
            tick_epoch=tick,
            clocks=_clocks(tick),
        ).horizons["60m"]
        expected, sigma = dbz.predict_conditional_delta_bubble(verdict, 50.0)
        curve = verdict.conditional_response_curve
        self.assertAlmostEqual(
            expected,
            round(curve["flat_p50_bps"] + curve["beta_up"] * 50.0, 3),
            places=3,
        )
        self.assertLess(expected, curve["flat_p50_bps"])
        self.assertEqual(sigma, round(curve["cond_resid_sigma_bps"], 3))
        # A dip uses beta_down (floor rebound): the delta lands above the flat.
        down_expected, down_sigma = dbz.predict_conditional_delta_bubble(
            curve, -50.0
        )
        self.assertEqual(down_sigma, sigma)
        self.assertGreater(down_expected, curve["flat_p50_bps"])


    def test_bubble_base_falls_back_to_causal_mean_reversion(self) -> None:
        tick = _utc(2026, 12, 15, 10, 0)
        rows: list[tuple[str, int, float, float, float]] = []
        for index in range(30):
            epoch = tick - 300 * (30 - index)
            rows.append(
                (
                    el.ABSHODEH_SERIES,
                    epoch,
                    PARITY_TOMAN * math.exp(0.01),
                    10,
                    10,
                )
            )
            rows.append((el.HERAT_SERIES, epoch, HERAT_TOMAN, 10, 10))
            rows.append((el.XAU_SERIES, epoch, XAU_USD, 10, 10))
        with tempfile.TemporaryDirectory() as tmp:
            ohlcv = Path(tmp) / "ohlcv.sqlite3"
            _create_ohlcv(ohlcv, rows)
            fallback = dbz.synthesize_bubble_desk(
                _regime_signals(tick),
                tick_epoch=tick,
                clocks=_clocks(tick),
                ohlcv_db_path=ohlcv,
            ).horizons["60m"]
            missing = dbz.synthesize_bubble_desk(
                _regime_signals(tick),
                tick_epoch=tick,
                clocks=_clocks(tick),
                ohlcv_db_path=Path(tmp) / "absent.sqlite3",
            ).horizons["60m"]
        base = fallback.base_branch
        self.assertTrue(base.available)
        self.assertEqual(base.meta["source"], "EMPIRICAL_FALLBACK")
        self.assertEqual(base.meta["start_bubble_bps"], 100.0)
        self.assertEqual(base.p50_bps, -15.0)
        self.assertGreater(base.p90_bps - base.p10_bps, 0.0)
        self.assertEqual(
            fallback.fusion_mode, "EMPIRICAL_FALLBACK"
        )
        self.assertFalse(missing.base_branch.available)
        self.assertEqual(
            missing.base_branch.abstain_reason, "BUBBLE_SIGNAL_UNAVAILABLE"
        )
        self.assertEqual(missing.fusion_mode, "UNAVAILABLE")
        self.assertEqual(missing.status, "DEGRADED")
        self.assertFalse(missing.offer_session_branch.available)
        self.assertEqual(
            missing.offer_session_branch.abstain_reason, "BUBBLE_DESK_UNAVAILABLE"
        )

    def test_z_asymmetry_and_offer_direction_modulates_the_betas(self) -> None:
        tick = _utc(2026, 12, 15, 10, 0)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            sell_db = root / "sell.sqlite3"
            buy_db = root / "buy.sqlite3"
            shared: list[tuple[str, int, float, float, float]] = []
            for index in range(24):
                epoch = tick - 300 * (24 - index)
                shared.append((el.HERAT_SERIES, epoch, HERAT_TOMAN, 10, 10))
                shared.append((el.XAU_SERIES, epoch, XAU_USD, 10, 10))
            _create_ohlcv(
                sell_db,
                shared
                + [
                    (el.ABSHODEH_SERIES, tick - 300 * (24 - i), PARITY_TOMAN, 1, 60)
                    for i in range(24)
                ],
            )
            _create_ohlcv(
                buy_db,
                shared
                + [
                    (el.ABSHODEH_SERIES, tick - 300 * (24 - i), PARITY_TOMAN, 60, 1)
                    for i in range(24)
                ],
            )
            high_z_sell = dbz.synthesize_bubble_desk(
                _bubble_pod_signals(tick)
                + _regime_signals(tick, bubble_z_288=2.0),
                tick_epoch=tick,
                clocks=_clocks(tick),
                ohlcv_db_path=sell_db,
            ).horizons["60m"]
            low_z_buy = dbz.synthesize_bubble_desk(
                _bubble_pod_signals(tick)
                + _regime_signals(tick, bubble_z_288=-2.0),
                tick_epoch=tick,
                clocks=_clocks(tick),
                ohlcv_db_path=buy_db,
            ).horizons["60m"]
        high_curve = high_z_sell.conditional_response_curve
        low_curve = low_z_buy.conditional_response_curve
        # High bubble + heavy sell offers compress a rally harder.
        self.assertLess(high_curve["beta_up"], low_curve["beta_up"])
        # Deep negative bubble + heavy buy offers hold the floor harder.
        self.assertLess(low_curve["beta_down"], high_curve["beta_down"])
        self.assertGreaterEqual(high_curve["beta_up"], -0.85)
        self.assertLessEqual(low_curve["beta_down"], -0.05)



class AuctionAndBazaarShieldTests(unittest.TestCase):
    """Iran bullion/coin auction + denial-guarded bazaar closure (BUBBLE)."""

    def test_iran_gold_coin_auction_t_minus_15m_abstains(self) -> None:
        tick = _utc(2026, 12, 15, 10, 0)
        signals = _bubble_pod_signals(tick) + _regime_signals(
            tick, bubble_z_288=0.2
        )
        baseline = dbz.synthesize_bubble_desk(
            signals, tick_epoch=tick, clocks=_clocks(tick)
        )
        with tempfile.TemporaryDirectory() as tmp:
            cal_db = Path(tmp) / "macro_calendar.sqlite3"
            event = build_calendar_event(
                country="IR",
                title_en=(
                    "Iran Center for Gold & Currency Exchange bullion/coin auction"
                ),
                event_epoch=tick + 900,
                importance="RED_TIER1",
                archetype="IR_GOLD_COIN_AUCTION",
                is_exact_time=True,
                schedule_confirmed=True,
            )
            self.assertIn("BUBBLE", event["channel_map"])
            _write_macro_calendar(cal_db, [event], tick - 600)
            shielded = dbz.synthesize_bubble_desk(
                signals,
                tick_epoch=tick,
                clocks=_clocks(tick),
                macro_calendar_db_path=cal_db,
            )
        verdict = shielded.horizons["60m"]
        fused = verdict.offer_session_branch
        self.assertTrue(verdict.iran_auction_active)
        self.assertEqual(verdict.shield_mode, "ACTIVE_ABSTAIN_SHIELD")
        self.assertEqual(verdict.fusion_mode, "SHIELD_ABSTAIN")
        self.assertEqual(fused.meta["fusion_mode"], "SHIELD_ABSTAIN")
        self.assertEqual(fused.decision_state, "ABSTAIN")
        self.assertEqual(fused.abstain_reason, "PRE_EVENT_VOLATILITY_SHIELD")
        self.assertEqual(verdict.bubble_decision_regime, "BUBBLE_ABSTAIN")
        self.assertEqual(len(verdict.conditional_scenarios), 3)
        self.assertTrue(shielded.active_event_cluster_key)
        compressed = dbz.BUBBLE_DESK_DEFAULT_PRIORS["auction_compression_bps"][
            "60m"
        ]
        self.assertEqual(fused.meta["auction_adj_bps"], compressed)
        base_verdict = baseline.horizons["60m"]
        self.assertAlmostEqual(
            fused.meta["uncond_p50_bps"]
            - base_verdict.offer_session_branch.meta["uncond_p50_bps"],
            compressed,
            places=3,
        )
        base_width = (
            base_verdict.offer_session_branch.p90_bps
            - base_verdict.offer_session_branch.p10_bps
        )
        shield_width = fused.p90_bps - fused.p10_bps
        # The 1.35x widening is applied exactly ONCE on the fused band.
        self.assertAlmostEqual(shield_width / base_width, 1.35, places=2)

    def test_bazaar_closure_occurred_abstains_and_widens_once(self) -> None:
        tick = _utc(2026, 12, 15, 10, 0)
        pod = _bubble_pod_signals(tick)
        baseline = dbz.synthesize_bubble_desk(
            pod + _regime_signals(tick, bubble_z_288=0.1),
            tick_epoch=tick,
            clocks=_clocks(tick),
        )
        closure = dbz.synthesize_bubble_desk(
            pod
            + _regime_signals(tick, bubble_z_288=0.1)
            + _iran_news_signals(tick, bazaar_closure=True),
            tick_epoch=tick,
            clocks=_clocks(tick),
        )
        verdict = closure.horizons["60m"]
        self.assertTrue(verdict.bazaar_closure_alert)
        self.assertEqual(verdict.fusion_mode, "BAZAAR_CLOSURE_ABSTAIN")
        self.assertEqual(verdict.bubble_decision_regime, "BUBBLE_STALE_OR_CLOSED")
        self.assertEqual(
            verdict.offer_session_branch.abstain_reason, "BAZAAR_CLOSURE_ALERT"
        )
        base_width = (
            baseline.horizons["60m"].offer_session_branch.p90_bps
            - baseline.horizons["60m"].offer_session_branch.p10_bps
        )
        closure_width = (
            verdict.offer_session_branch.p90_bps
            - verdict.offer_session_branch.p10_bps
        )
        self.assertAlmostEqual(closure_width / base_width, 1.35, places=2)

    def test_denied_only_bazaar_closure_is_suppressed(self) -> None:
        tick = _utc(2026, 12, 15, 10, 0)
        verdict = dbz.synthesize_bubble_desk(
            _bubble_pod_signals(tick)
            + _regime_signals(tick, bubble_z_288=0.1)
            + _iran_news_signals(
                tick,
                bazaar_closure=True,
                event_status="DENIED",
                tape_confirmed=0,
            ),
            tick_epoch=tick,
            clocks=_clocks(tick),
        ).horizons["60m"]
        self.assertFalse(verdict.bazaar_closure_alert)
        self.assertNotEqual(verdict.fusion_mode, "BAZAAR_CLOSURE_ABSTAIN")


    def test_bazaar_closure_with_shield_never_double_widens(self) -> None:
        tick = _utc(2026, 12, 15, 10, 0)
        pod = _bubble_pod_signals(tick)
        baseline = dbz.synthesize_bubble_desk(
            pod + _regime_signals(tick, bubble_z_288=0.1),
            tick_epoch=tick,
            clocks=_clocks(tick),
        )
        with tempfile.TemporaryDirectory() as tmp:
            cal_db = Path(tmp) / "macro_calendar.sqlite3"
            event = build_calendar_event(
                country="IR",
                title_en=(
                    "Iran Center for Gold & Currency Exchange bullion/coin auction"
                ),
                event_epoch=tick + 900,
                importance="RED_TIER1",
                archetype="IR_GOLD_COIN_AUCTION",
                is_exact_time=True,
                schedule_confirmed=True,
            )
            _write_macro_calendar(cal_db, [event], tick - 600)
            both = dbz.synthesize_bubble_desk(
                pod
                + _regime_signals(tick, bubble_z_288=0.1)
                + _iran_news_signals(tick, bazaar_closure=True),
                tick_epoch=tick,
                clocks=_clocks(tick),
                macro_calendar_db_path=cal_db,
            )
        verdict = both.horizons["60m"]
        self.assertEqual(verdict.fusion_mode, "BAZAAR_CLOSURE_ABSTAIN")
        self.assertEqual(verdict.bubble_decision_regime, "BUBBLE_STALE_OR_CLOSED")
        base_width = (
            baseline.horizons["60m"].offer_session_branch.p90_bps
            - baseline.horizons["60m"].offer_session_branch.p10_bps
        )
        width = (
            verdict.offer_session_branch.p90_bps
            - verdict.offer_session_branch.p10_bps
        )
        # max(shield 1.35, bazaar 1.35) = 1.35, never 1.35 * 1.35.
        self.assertAlmostEqual(width / base_width, 1.35, places=2)
        self.assertAlmostEqual(
            float(verdict.offer_session_branch.meta["gate_widen"]), 1.35, places=3
        )

    def test_unconfirmed_recurring_auction_never_activates(self) -> None:
        tick = _utc(2026, 12, 15, 10, 0)
        signals = _bubble_pod_signals(tick) + _regime_signals(
            tick, bubble_z_288=0.2
        )
        baseline = dbz.synthesize_bubble_desk(
            signals, tick_epoch=tick, clocks=_clocks(tick)
        )
        with tempfile.TemporaryDirectory() as tmp:
            cal_db = Path(tmp) / "macro_calendar.sqlite3"
            # A legacy row that still claims RED_TIER1 + BUBBLE channel, but is
            # an unconfirmed recurring placeholder with is_exact_time=False.
            event = build_calendar_event(
                country="IR",
                title_en=(
                    "Iran Center for Gold & Currency Exchange bullion/coin auction"
                ),
                event_epoch=tick + 900,
                importance="RED_TIER1",
                archetype="IR_GOLD_COIN_AUCTION",
                source="recurring_watch_ir_auction",
                is_exact_time=False,
                schedule_confirmed=False,
            )
            self.assertIn("BUBBLE", event["channel_map"])
            _write_macro_calendar(cal_db, [event], tick - 600)
            shielded = dbz.synthesize_bubble_desk(
                signals,
                tick_epoch=tick,
                clocks=_clocks(tick),
                macro_calendar_db_path=cal_db,
            )
        verdict = shielded.horizons["60m"]
        fused = verdict.offer_session_branch
        base_verdict = baseline.horizons["60m"]
        self.assertFalse(verdict.iran_auction_active)
        self.assertEqual(verdict.shield_mode, "CLEAR")
        self.assertEqual(verdict.fusion_mode, base_verdict.fusion_mode)
        self.assertNotEqual(verdict.fusion_mode, "SHIELD_ABSTAIN")
        self.assertNotEqual(fused.decision_state, "ABSTAIN")
        self.assertEqual(float(fused.meta["auction_adj_bps"]), 0.0)
        self.assertAlmostEqual(
            fused.p50_bps,
            base_verdict.offer_session_branch.p50_bps,
            places=6,
        )

    def test_us_cpi_only_shields_bubble_when_mapped_to_the_channel(self) -> None:
        tick = _utc(2026, 12, 15, 10, 0)
        signals = _bubble_pod_signals(tick)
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
            self.assertNotIn("BUBBLE", cpi["channel_map"])
            _write_macro_calendar(plain_db, [cpi], tick - 600)
            plain = dbz.synthesize_bubble_desk(
                signals,
                tick_epoch=tick,
                clocks=_clocks(tick),
                macro_calendar_db_path=plain_db,
            )
            mapped_db = root / "mapped.sqlite3"
            mapped = dict(cpi)
            mapped["channel_map"] = ["BUBBLE", "XAU"]
            _write_macro_calendar(mapped_db, [mapped], tick - 600)
            mapped_syn = dbz.synthesize_bubble_desk(
                signals,
                tick_epoch=tick,
                clocks=_clocks(tick),
                macro_calendar_db_path=mapped_db,
            )
        for verdict in plain.horizons.values():
            self.assertEqual(verdict.shield_mode, "CLEAR")
            self.assertNotEqual(verdict.fusion_mode, "SHIELD_ABSTAIN")
            self.assertEqual(verdict.conditional_scenarios, [])
        self.assertEqual(
            mapped_syn.horizons["60m"].shield_mode, "ACTIVE_ABSTAIN_SHIELD"
        )
        self.assertEqual(
            mapped_syn.horizons["60m"].fusion_mode, "SHIELD_ABSTAIN"
        )



class TehranMarketClockTests(unittest.TestCase):
    """The exact 4-state Tehran Abshodeh clock gate."""

    def test_closed_full_horizon_zeroes_all_fused_branches(self) -> None:
        tick = _utc(2026, 12, 15, 20, 0)  # 23:30 Tehran: bazaar shut
        synthesis = dbz.synthesize_bubble_desk(
            _bubble_pod_signals(tick) + _regime_signals(tick),
            tick_epoch=tick,
            clocks=_clocks(tick),
        )
        for horizon, verdict in synthesis.horizons.items():
            self.assertEqual(verdict.tehran_market_state, "CLOSED_FULL_HORIZON")
            self.assertEqual(verdict.fusion_mode, "CLOSED_ZERO", horizon)
            self.assertEqual(verdict.status, "MARKET_CLOSED")
            self.assertEqual(
                verdict.bubble_decision_regime, "BUBBLE_STALE_OR_CLOSED"
            )
            self.assertEqual(verdict.active_horizon_fraction, 0.0)
            for branch in (
                verdict.offer_session_branch,
                verdict.cond_herat_up_branch,
                verdict.cond_herat_flat_branch,
                verdict.cond_herat_down_branch,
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
                    branch.abstain_reason, "TEHRAN_CLOSED_FULL_HORIZON"
                )
            # bubble_base keeps its diagnostic band but abstains.
            base = verdict.base_branch
            self.assertTrue(base.available)
            self.assertEqual(base.decision_state, "ABSTAIN")
            self.assertEqual(base.abstain_reason, "TEHRAN_CLOSED_FULL_HORIZON")
            self.assertGreater(base.p90_bps - base.p10_bps, 0.0)

    def test_reopens_mid_horizon_keeps_non_zero_variance(self) -> None:
        tick = _utc(2026, 12, 15, 4, 0)  # 07:30 Tehran -> opens 09:00
        signals = _bubble_pod_signals(tick) + _regime_signals(tick)
        synthesis = dbz.synthesize_bubble_desk(
            signals, tick_epoch=tick, clocks=_clocks(tick)
        )
        verdict = synthesis.horizons["240m"]
        self.assertEqual(verdict.tehran_market_state, "REOPENS_MID_HORIZON")
        self.assertEqual(verdict.fusion_mode, "REOPEN_GAP_GUARD")
        fused = verdict.offer_session_branch
        self.assertTrue(fused.available)
        self.assertGreater(fused.p90_bps - fused.p10_bps, 0.0)
        self.assertEqual(fused.decision_state, "ABSTAIN")
        self.assertEqual(
            fused.abstain_reason, "TEHRAN_REOPENS_MID_HORIZON_GAP_RISK"
        )
        self.assertEqual(verdict.bubble_decision_regime, "BUBBLE_ABSTAIN")
        self.assertEqual(
            float(fused.meta["reopen_sigma_bps"]),
            dbz.BUBBLE_DESK_DEFAULT_PRIORS["reopen_fallback_sigma_bps"]["240m"],
        )
        custom = dbz.synthesize_bubble_desk(
            signals,
            tick_epoch=tick,
            clocks=_clocks(tick),
            priors={"reopen_fallback_sigma_bps": {"240m": 77.0}},
        ).horizons["240m"]
        self.assertEqual(
            float(custom.offer_session_branch.meta["reopen_sigma_bps"]), 77.0
        )
        # The forecast horizons that stay entirely closed stay CLOSED_ZERO.
        self.assertEqual(
            synthesis.horizons["30m"].tehran_market_state, "CLOSED_FULL_HORIZON"
        )


    def test_empirical_reopen_sigma_uses_only_overnight_closures(self) -> None:
        bars: list[tuple[str, int, float, float, float]] = []
        pre_close = _tehran(2026, 10, 5, 21, 30)  # Abshodeh shuts at 22:00
        for week in range(6):
            pre = pre_close + week * 7 * 86_400
            reopen = _tehran(2026, 10, 6, 9, 5) + week * 7 * 86_400
            bars.append((el.ABSHODEH_SERIES, pre, PARITY_TOMAN, 10, 10))
            bars.append((el.HERAT_SERIES, pre, HERAT_TOMAN, 10, 10))
            bars.append((el.XAU_SERIES, pre, XAU_USD, 10, 10))
            jumped = PARITY_TOMAN * math.exp(150.0 / 10_000.0)
            bars.append((el.ABSHODEH_SERIES, reopen, jumped, 10, 10))
            bars.append((el.HERAT_SERIES, reopen, HERAT_TOMAN, 10, 10))
            bars.append((el.XAU_SERIES, reopen, XAU_USD, 10, 10))
            bars.append((el.ABSHODEH_SERIES, reopen + 4 * 3_600, jumped, 10, 10))
            bars.append((el.HERAT_SERIES, reopen + 4 * 3_600, HERAT_TOMAN, 10, 10))
            bars.append((el.XAU_SERIES, reopen + 4 * 3_600, XAU_USD, 10, 10))
        origin = pre_close + 5 * 7 * 86_400 + 4 * 3_600
        with tempfile.TemporaryDirectory() as tmp:
            ohlcv = Path(tmp) / "ohlcv.sqlite3"
            _create_ohlcv(ohlcv, bars)
            sigma, gaps = dbz.load_empirical_bubble_reopen_sigma_bps(
                ohlcv, origin_bar_epoch=origin, horizon="240m"
            )
        self.assertGreaterEqual(gaps, 4)
        self.assertGreater(sigma, 100.0)

    def test_mid_day_outage_is_not_an_overnight_gap(self) -> None:
        bars: list[tuple[str, int, float, float, float]] = []
        for week in range(6):
            morning = _tehran(2026, 10, 5, 9, 30) + week * 7 * 86_400
            afternoon = morning + 5 * 3_600
            bars.append((el.ABSHODEH_SERIES, morning, PARITY_TOMAN, 10, 10))
            bars.append((el.HERAT_SERIES, morning, HERAT_TOMAN, 10, 10))
            bars.append((el.XAU_SERIES, morning, XAU_USD, 10, 10))
            shifted = PARITY_TOMAN * math.exp(300.0 / 10_000.0)
            bars.append((el.ABSHODEH_SERIES, afternoon, shifted, 10, 10))
            bars.append((el.HERAT_SERIES, afternoon, HERAT_TOMAN, 10, 10))
            bars.append((el.XAU_SERIES, afternoon, XAU_USD, 10, 10))
        origin = _tehran(2026, 11, 16, 15, 30)
        with tempfile.TemporaryDirectory() as tmp:
            ohlcv = Path(tmp) / "ohlcv.sqlite3"
            _create_ohlcv(ohlcv, bars)
            sigma, gaps = dbz.load_empirical_bubble_reopen_sigma_bps(
                ohlcv, origin_bar_epoch=origin, horizon="240m"
            )
        self.assertEqual(gaps, 0)
        self.assertEqual(
            sigma,
            dbz.BUBBLE_DESK_DEFAULT_PRIORS["reopen_fallback_sigma_bps"]["240m"],
        )

    def test_closes_mid_horizon_scales_mean_and_band(self) -> None:
        closing = _utc(2026, 12, 15, 17, 0)  # 20:30 Tehran, shuts at 22:00
        open_tick = _utc(2026, 12, 15, 10, 0)
        closed = dbz.synthesize_bubble_desk(
            _bubble_pod_signals(closing) + _regime_signals(closing),
            tick_epoch=closing,
            clocks=_clocks(closing),
        ).horizons["240m"]
        opened = dbz.synthesize_bubble_desk(
            _bubble_pod_signals(open_tick) + _regime_signals(open_tick),
            tick_epoch=open_tick,
            clocks=_clocks(open_tick),
        ).horizons["240m"]
        self.assertEqual(closed.tehran_market_state, "CLOSES_MID_HORIZON")
        self.assertGreater(closed.active_horizon_fraction, 0.0)
        self.assertLess(closed.active_horizon_fraction, 1.0)
        self.assertEqual(opened.tehran_market_state, "OPEN")
        self.assertGreater(closed.offer_session_branch.p50_bps, 0.0)
        self.assertLess(
            closed.offer_session_branch.p50_bps,
            opened.offer_session_branch.p50_bps,
        )
        self.assertLess(
            closed.offer_session_branch.p90_bps
            - closed.offer_session_branch.p10_bps,
            opened.offer_session_branch.p90_bps
            - opened.offer_session_branch.p10_bps,
        )



class EndToEndLedgerTests(unittest.TestCase):
    """All 15 bubble branches log + settle on the shared canonical clock."""

    def test_all_fifteen_branches_publish_log_and_settle(self) -> None:
        tick = _utc(2026, 12, 15, 10, 0)  # 13:30 Tehran, 5m bucket boundary
        self.assertEqual(tick % 300, 0)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ohlcv = root / "ohlcv.sqlite3"
            _create_ohlcv(
                ohlcv,
                _StepParityWalker().bars(
                    start_tehran_day=datetime(2026, 12, 1, 9, 5, tzinfo=TEHRAN_TZ),
                    days=14,
                )
                + _target_bar_rows(tick),
            )
            signals = _bubble_pod_signals(tick) + _regime_signals(
                tick, bubble_z_288=0.8
            )
            clocks = el.resolve_canonical_clocks(tick, ohlcv)
            latest = root / dbz.DEFAULT_DESK_BUBBLE_LATEST_JSON.name
            synthesis, branches = dbz.run_bubble_desk_cycle(
                signals,
                tick_epoch=tick,
                clocks=clocks,
                ohlcv_db_path=ohlcv,
                macro_calendar_db_path=None,
                latest_json_path=latest,
            )
            self.assertEqual(len(branches), 15)
            self.assertTrue(latest.exists())
            self.assertEqual(list(root.glob(f".{latest.name}.tmp-*")), [])
            payload = json.loads(latest.read_text(encoding="utf-8"))
            self.assertEqual(payload["schema_version"], dbz.DESK_BUBBLE_SCHEMA_VERSION)
            self.assertEqual(payload["branch_ids"], list(dbz.BUBBLE_DESK_BRANCH_IDS))
            self.assertEqual(sorted(payload["horizons"]), ["240m", "30m", "60m"])
            self.assertEqual(
                {branch.branch_id for branch in branches},
                set(dbz.BUBBLE_DESK_BRANCH_IDS),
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
                clocks=clocks,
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
                    "SELECT branch_id, horizon, tick_epoch, native_asset "
                    "FROM eval_branch_predictions WHERE branch_id LIKE 'bubble%'"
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
                        "WHERE horizon IN ('30m', '60m')"
                    ).fetchall()
                }
                outcome = conn.execute(
                    "SELECT bubble_status, actual_delta_log_bubble_bps, bubble_event "
                    "FROM eval_outcomes WHERE tick_epoch = ? AND horizon = '30m'",
                    (tick,),
                ).fetchone()
            finally:
                conn.close()
        self.assertEqual(len(rows), 15)
        self.assertEqual(sorted(tick_rows), ["240m", "30m", "60m"])
        for row in rows:
            self.assertEqual(int(row["tick_epoch"]), tick)
            self.assertEqual(str(row["native_asset"]), el.LOG_BUBBLE_ASSET)
            horizon = str(row["horizon"])
            origin, target = tick_rows[horizon]
            self.assertEqual(origin, tick)
            self.assertEqual(target, origin + HORIZON_SECONDS[horizon])
        self.assertGreaterEqual(int(settled["branch_scores_written"]), 5)
        self.assertTrue(set(dbz.BUBBLE_DESK_BRANCH_IDS).issubset(scored))
        self.assertEqual(str(outcome["bubble_status"]), "SETTLED")
        self.assertAlmostEqual(
            float(outcome["actual_delta_log_bubble_bps"]), -22.0, delta=2.0
        )
        self.assertEqual(str(outcome["bubble_event"]), "DOWN")



class EvalLedgerComparisonTests(unittest.TestCase):
    """The bubble ablation counterfactual is registered by default."""

    def test_bubble_ablation_is_in_default_matched_comparisons(self) -> None:
        self.assertIn(
            ("bubble_with_offer_session", "bubble_base"),
            set(el.DEFAULT_MATCHED_COMPARISONS),
        )
        for branch_id in dbz.BUBBLE_DESK_BRANCH_IDS:
            self.assertIn(branch_id, el.EVAL_BRANCH_SPECS)
            self.assertEqual(
                el.EVAL_BRANCH_SPECS[branch_id]["desk_group"], "BUBBLE"
            )
            self.assertEqual(
                el.EVAL_BRANCH_SPECS[branch_id]["native_asset"],
                el.LOG_BUBBLE_ASSET,
            )
        self.assertEqual(
            dbz.BUBBLE_DESK_BRANCH_IDS,
            (
                "bubble_base",
                "bubble_with_offer_session",
                "bubble_cond_herat_up",
                "bubble_cond_herat_flat",
                "bubble_cond_herat_down",
            ),
        )

    def test_desk_branch_deadbands_are_the_bubble_native_bands(self) -> None:
        for horizon in ("30m", "60m", "240m"):
            self.assertEqual(
                dbz._deadband_for(horizon),
                el.EVAL_DEADBAND_BPS[el.LOG_BUBBLE_ASSET][horizon],
            )
        self.assertEqual(dbz._deadband_for("30m"), 6.0)
        self.assertEqual(dbz._deadband_for("60m"), 10.0)
        self.assertEqual(dbz._deadband_for("240m"), 18.0)


@unittest.skipUnless(HAVE_NUMPY, "orchestrator script imports numpy pods")
class OrchestratorDeskWiringTests(unittest.TestCase):
    """``--skip-desk-bubble`` parsing, publication and fail-open wiring."""

    def _module(self):
        spec = importlib.util.spec_from_file_location(
            "run_pod_orchestrator_bubble_desk_under_test", SCRIPT_PATH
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
        args = module._parse_args(["--tick", "--skip-desk-bubble"])
        self.assertTrue(args.skip_desk_bubble)
        self.assertFalse(args.skip_desk_xau)
        self.assertFalse(args.skip_desk_herat)
        self.assertFalse(module._parse_args(["--tick"]).skip_desk_bubble)
        self.assertEqual(
            str(module.DEFAULT_DESK_BUBBLE_LATEST_JSON.name),
            "desk_bubble_latest.json",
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
            self.assertEqual(summary["desk_bubble"]["status"], "OK")
            self.assertEqual(
                sorted(summary["desk_bubble"]["horizons"]),
                ["240m", "30m", "60m"],
            )
            self.assertEqual(summary["desk_bubble"]["branches"], 15)
            self.assertTrue(summary["desk_bubble"]["non_binding"])
            self.assertEqual(summary["desk_bubble"]["error"], "")
            self.assertIn("decision_regimes", summary["desk_bubble"])
            desk_json = output_dir / module.DEFAULT_DESK_BUBBLE_LATEST_JSON.name
            self.assertTrue(desk_json.exists())
            self.assertIn(str(desk_json), summary["outputs"])
            payload = json.loads(desk_json.read_text(encoding="utf-8"))
            self.assertEqual(
                payload["schema_version"], dbz.DESK_BUBBLE_SCHEMA_VERSION
            )
            self.assertEqual(payload["branch_ids"], list(dbz.BUBBLE_DESK_BRANCH_IDS))
            self.assertEqual(sorted(payload["horizons"]), ["240m", "30m", "60m"])
            # All three desks feed the same ledger on the shared clock.
            self.assertEqual(summary["eval_ledger"]["status"], "OK")
            self.assertGreaterEqual(summary["eval_ledger"]["branches_total"], 25)

    def test_desk_bubble_skipped_when_flag_set(self) -> None:
        module = self._module()
        tick = _utc(2026, 12, 15, 10, 0)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            output_dir = root / "pod_out"
            output_dir.mkdir()
            args = self._args(module, root, output_dir, tick, ["--skip-desk-bubble"])
            summary = module._run_tick(args, output_dir)
            self.assertEqual(summary["desk_bubble"]["status"], "SKIPPED")
            self.assertFalse(
                (output_dir / module.DEFAULT_DESK_BUBBLE_LATEST_JSON.name).exists()
            )

    def test_desk_bubble_fail_open_when_cycle_raises(self) -> None:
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
                "run_bubble_desk_cycle",
                side_effect=RuntimeError("bubble desk boom"),
            ):
                summary = module._run_tick(args, output_dir)
            self.assertEqual(summary["desk_bubble"]["status"], "ERROR")
            self.assertIn("bubble desk boom", summary["desk_bubble"]["error"])
            self.assertTrue((output_dir / "scenarios_latest.json").exists())
            self.assertEqual(summary["eval_ledger"]["status"], "OK")


class AuditRegressionTests(unittest.TestCase):
    """Edge-case regressions caught during Gemini Phase 3 line-by-line audit."""

    def test_closed_full_horizon_curve_emits_strict_zero_response_and_sigma(
        self,
    ) -> None:
        tick = _utc(2026, 12, 15, 20, 0)  # 23:30 Tehran (closed all horizon)
        verdict = dbz.synthesize_bubble_desk(
            _bubble_pod_signals(tick) + _regime_signals(tick),
            tick_epoch=tick,
            clocks=_clocks(tick),
        ).horizons["60m"]
        expected, sigma = dbz.predict_conditional_delta_bubble(verdict, 45.0)
        self.assertEqual(expected, 0.0)
        self.assertEqual(sigma, 0.0)
        self.assertEqual(
            verdict.meta["target_purity_audit"],
            "DELTA_B_NATIVE_NO_ABSHODEH_POD_PRED",
        )

    def test_closes_mid_horizon_curve_matches_scaled_flat_branch_and_sigma(
        self,
    ) -> None:
        closing = _utc(2026, 12, 15, 17, 0)  # 20:30 Tehran -> closes 22:00
        verdict = dbz.synthesize_bubble_desk(
            _bubble_pod_signals(closing) + _regime_signals(closing),
            tick_epoch=closing,
            clocks=_clocks(closing),
        ).horizons["240m"]
        expected_flat, curve_sigma = dbz.predict_conditional_delta_bubble(
            verdict, 0.0
        )
        self.assertAlmostEqual(
            expected_flat, verdict.cond_herat_flat_branch.p50_bps, places=3
        )
        self.assertAlmostEqual(
            curve_sigma,
            float(verdict.cond_herat_flat_branch.meta["sigma_bps"]),
            places=2,
        )

    def test_announced_bazaar_closure_not_suppressed_by_unrelated_denial(
        self,
    ) -> None:
        tick = _utc(2026, 12, 15, 10, 0)
        mixed_news = [
            _signal(
                "iran_news_pod",
                horizon,
                tick,
                evidence={
                    "bazaar_closure_alert": True,
                    "event_status_counts": {"ANNOUNCED": 1, "DENIED": 1},
                    "tape_confirmed_count": 0,
                },
            )
            for horizon in ("30m", "60m", "240m")
        ]
        verdict = dbz.synthesize_bubble_desk(
            _bubble_pod_signals(tick) + mixed_news,
            tick_epoch=tick,
            clocks=_clocks(tick),
        ).horizons["60m"]
        self.assertTrue(verdict.bazaar_closure_alert)
        self.assertEqual(verdict.fusion_mode, "BAZAAR_CLOSURE_ABSTAIN")

    def test_reopen_respects_bazaar_closure_and_true_expected_parity(self) -> None:
        from types import SimpleNamespace

        tick = _utc(2026, 12, 15, 4, 0)  # 07:30 Tehran -> REOPENS_MID_HORIZON 240m
        xau_synth = SimpleNamespace(
            horizons={
                h: SimpleNamespace(
                    xau_market_state="OPEN",
                    fused_branch=SimpleNamespace(available=True, p50_bps=12.5),
                )
                for h in ("30m", "60m", "240m")
            }
        )
        verdict = dbz.synthesize_bubble_desk(
            _bubble_pod_signals(tick) + _iran_news_signals(tick, bazaar_closure=True),
            tick_epoch=tick,
            clocks=_clocks(tick),
            xau_synthesis=xau_synth,
            priors={"reopen_call_z_threshold": 0.01},
        ).horizons["240m"]
        self.assertEqual(verdict.fusion_mode, "BAZAAR_CLOSURE_ABSTAIN")
        self.assertEqual(verdict.offer_session_branch.decision_state, "ABSTAIN")
        self.assertEqual(
            verdict.conditional_response_curve["expected_parity_bps"], 12.5
        )

    def test_extreme_rally_preserves_strict_up_lt_flat_lt_down_ordering(
        self,
    ) -> None:
        from types import SimpleNamespace

        tick = _utc(2026, 12, 15, 10, 0)
        xau_synth = SimpleNamespace(
            horizons={
                h: SimpleNamespace(
                    xau_market_state="OPEN",
                    fused_branch=SimpleNamespace(available=True, p50_bps=80.0),
                )
                for h in ("30m", "60m", "240m")
            }
        )
        verdict = dbz.synthesize_bubble_desk(
            _bubble_pod_signals(tick, pred_bps=35.0)
            + _regime_signals(tick, bubble_z_288=0.5),
            tick_epoch=tick,
            clocks=_clocks(tick),
            xau_synthesis=xau_synth,
        ).horizons["60m"]
        self.assertLess(
            verdict.cond_herat_up_branch.p50_bps,
            verdict.cond_herat_flat_branch.p50_bps,
        )
        self.assertLess(
            verdict.cond_herat_flat_branch.p50_bps,
            verdict.cond_herat_down_branch.p50_bps,
        )


if __name__ == "__main__":
    unittest.main()

