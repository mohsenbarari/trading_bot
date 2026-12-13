"""Tests for the V3.1 unified parallel evaluation ledger (``Phase 0A.2``)."""

from __future__ import annotations

import copy
from datetime import datetime, timedelta, timezone
import importlib.util
import json
import math
from pathlib import Path
import sqlite3
import tempfile
import unittest

from core.market_intelligence.pod_orchestrator import eval_ledger as el

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPT_PATH = REPO_ROOT / "scripts" / "run_pod_orchestrator.py"
TEHRAN = timezone(timedelta(hours=3, minutes=30))
HAVE_NUMPY = importlib.util.find_spec("numpy") is not None

ABSHODEH = 110_000_000.0
HERAT = 290_000.0
XAUUSD = 3_700.0
PARITY = XAUUSD * HERAT * el.MESGHAL_PER_OUNCE_FACTOR


def _utc(year: int, month: int, day: int, hour: int, minute: int = 0) -> int:
    return int(datetime(year, month, day, hour, minute, tzinfo=timezone.utc).timestamp())


def _tehran(year: int, month: int, day: int, hour: int, minute: int = 0) -> int:
    return int(
        datetime(year, month, day, hour, minute, tzinfo=TEHRAN).timestamp()
    )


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


def _bar_at_close(series: str, close_epoch: int, close: float) -> tuple[str, int, float]:
    return (series, int(close_epoch) - el.EVAL_BAR_SHIFT_5M_SEC, float(close))


def _signal(
    pod: str,
    horizon: str,
    *,
    pred_bps: float,
    p10_bps: float,
    p90_bps: float,
    target_epoch: int,
    status: str = "OK",
    evidence: dict | None = None,
    confidence: float = 0.6,
) -> dict:
    payload = dict(evidence or {})
    payload.setdefault("target_epoch", int(target_epoch))
    return {
        "pod_name": pod,
        "horizon": horizon,
        "status": status,
        "pred_bps": pred_bps,
        "p10_bps": p10_bps,
        "p90_bps": p90_bps,
        "confidence": confidence,
        "evidence": payload,
    }


def _clock(
    *,
    tick: int,
    horizon: str,
    origin: int,
    target: int,
    tehran_state: str,
    herat_state: str,
    xau_state: str,
    crosses: bool,
    cluster: str | None = None,
) -> el.CanonicalHorizonClock:
    tehran_date = datetime.fromtimestamp(origin, tz=TEHRAN).date().isoformat()
    return el.CanonicalHorizonClock(
        tick_epoch=int(tick),
        horizon=str(horizon),
        origin_bar_epoch=int(origin),
        target_epoch=int(target),
        tehran_date=tehran_date,
        event_cluster_key=str(cluster or tehran_date),
        xau_state=xau_state,
        herat_state=herat_state,
        tehran_state=tehran_state,
        crosses_overnight=bool(crosses),
    )


def _branch(
    branch_id: str,
    horizon: str,
    *,
    p10: float = -20.0,
    p50: float = 10.0,
    p90: float = 40.0,
    decision: str = "CALL_UP",
) -> el.BranchPrediction:
    spec = el.EVAL_BRANCH_SPECS[branch_id]
    native = spec["native_asset"]
    implied = (p10, p50, p90) if native == el.ABSHODEH_SERIES else (None, None, None)
    return el.BranchPrediction(
        branch_id=branch_id,
        horizon=horizon,
        desk_group=spec["desk_group"],
        native_asset=native,
        p10_bps=p10,
        p50_bps=p50,
        p90_bps=p90,
        prob_up=0.5,
        prob_range=0.3,
        prob_down=0.2,
        confidence=0.5,
        decision_state=decision,
        implied_abshodeh_p10_bps=implied[0],
        implied_abshodeh_p50_bps=implied[1],
        implied_abshodeh_p90_bps=implied[2],
    )


class MathParityTests(unittest.TestCase):
    """Exact log-return parity identity + proper scores."""

    def test_log_return_parity_identity(self) -> None:
        a0, x0, h0 = ABSHODEH, XAUUSD, HERAT
        a1 = a0 * 1.0123
        x1 = x0 * 1.004
        h1 = h0 * 0.998
        r_a = el.log_return_bps(a0, a1)
        r_x = el.log_return_bps(x0, x1)
        r_h = el.log_return_bps(h0, h1)
        b0 = el.log_bubble_bps(a0, x0, h0)
        b1 = el.log_bubble_bps(a1, x1, h1)
        self.assertIsNotNone(r_a)
        self.assertAlmostEqual(r_a, r_x + r_h + (b1 - b0), delta=1e-9)
        self.assertAlmostEqual(
            el.MESGHAL_PER_OUNCE_FACTOR,
            (4.6083 * 0.705) / 31.1034768,
            places=18,
        )
        self.assertIsNone(el.log_return_bps(0.0, a1))
        self.assertIsNone(el.log_return_bps(a0, float("nan")))
        self.assertIsNone(el.log_bubble_bps(a0, 0.0, h0))

    def test_simple_to_log_winkler_and_brier(self) -> None:
        self.assertAlmostEqual(
            el.simple_to_log_bps(100.0), 10_000.0 * math.log(1.01), places=12
        )
        self.assertEqual(el.simple_to_log_bps(-20_000.0), -20_000.0)
        self.assertAlmostEqual(el.simple_to_log_bps(0.0), 0.0, places=12)
        self.assertAlmostEqual(el.winkler_80_score(-10.0, 10.0, 5.0), 20.0)
        self.assertAlmostEqual(el.winkler_80_score(-10.0, 10.0, 30.0), 220.0)
        self.assertAlmostEqual(el.winkler_80_score(10.0, -10.0, -30.0), 220.0)
        self.assertAlmostEqual(
            el.event_brier_score(0.6, 0.3, 0.1, "UP"), 0.26, places=12
        )
        self.assertAlmostEqual(el.event_brier_score(0.2, 0.6, 0.2, "RANGE"), 0.24)

    def test_gaussian_event_probs_sum_to_one(self) -> None:
        up, rng, down = el.gaussian_event_probs(-22.0, 0.0, 22.0, 15.0)
        self.assertAlmostEqual(up + rng + down, 1.0, places=9)
        self.assertGreater(rng, up)
        wide_up, wide_rng, wide_down = el.gaussian_event_probs(
            40.0, 45.0, 60.0, 15.0
        )
        self.assertAlmostEqual(wide_up + wide_rng + wide_down, 1.0, places=9)
        self.assertGreater(wide_up, wide_down)


class CanonicalClockTests(unittest.TestCase):
    """Canonical shared clock and the 3-venue market-state classifier."""

    def test_regular_weekday_all_open(self) -> None:
        start = _tehran(2026, 12, 16, 10, 0)  # Wednesday
        end = start + 240 * 60
        for venue in ("TEHRAN", "HERAT", "XAU"):
            self.assertEqual(
                el.classify_horizon_market_state(start, end, venue), "OPEN"
            )

    def test_saturday_tehran_open_xau_closed(self) -> None:
        start = _tehran(2026, 12, 19, 14, 0)  # Saturday
        end = start + 240 * 60
        self.assertEqual(
            el.classify_horizon_market_state(start, end, "TEHRAN"), "OPEN"
        )
        self.assertEqual(
            el.classify_horizon_market_state(start, end, "HERAT"), "OPEN"
        )
        self.assertEqual(
            el.classify_horizon_market_state(start, end, "XAU"),
            "CLOSED_FULL_HORIZON",
        )

    def test_sunday_xau_reopens_mid_horizon(self) -> None:
        start = _utc(2026, 12, 20, 21, 0)  # Sunday 21:00 UTC
        end = start + 240 * 60
        self.assertEqual(
            el.classify_horizon_market_state(start, end, "XAU"),
            "REOPENS_MID_HORIZON",
        )

    def test_friday_xau_closes_mid_horizon(self) -> None:
        start = _utc(2026, 12, 18, 21, 0)  # Friday 21:00 UTC
        end = start + 240 * 60
        self.assertEqual(
            el.classify_horizon_market_state(start, end, "XAU"),
            "CLOSES_MID_HORIZON",
        )

    def test_tehran_overnight_clock(self) -> None:
        start = _tehran(2026, 12, 16, 21, 0)
        end = start + 240 * 60
        self.assertEqual(
            el.classify_horizon_market_state(start, end, "TEHRAN"),
            "CLOSES_MID_HORIZON",
        )
        clocks = el.resolve_canonical_clocks(
            end, None, horizons=("240m",), event_cluster_key="macro-1"
        )
        clock = clocks["240m"]
        self.assertTrue(clock.crosses_overnight)
        self.assertEqual(clock.cluster_key(), "macro-1")
        self.assertEqual(clock.origin_bar_epoch, (end // 300) * 300)
        self.assertEqual(
            clock.target_epoch, clock.origin_bar_epoch + 14_400
        )

    def test_resolve_uses_latest_closed_bar_and_falls_back(self) -> None:
        base = _utc(2026, 12, 16, 6, 30)
        tick = base + 137
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ohlcv = root / "ohlcv.sqlite3"
            _create_ohlcv(
                ohlcv,
                [_bar_at_close(el.ABSHODEH_SERIES, base - 300, ABSHODEH)],
            )
            clocks = el.resolve_canonical_clocks(tick, ohlcv, horizons=("60m",))
            self.assertEqual(clocks["60m"].origin_bar_epoch, base - 300)
            self.assertEqual(clocks["60m"].target_epoch, base - 300 + 3_600)
        fallback = el.resolve_canonical_clocks(tick, None, horizons=("60m",))
        self.assertEqual(fallback["60m"].origin_bar_epoch, (tick // 300) * 300)


class UnchangedZeroDistTests(unittest.TestCase):
    """Empirical, zero-centred ``unchanged_zero_dist`` baseline."""

    def _bars(self) -> list[tuple[str, int, float]]:
        start = _tehran(2026, 12, 16, 10, 0)
        bars = []
        for index in range(64):
            close = ABSHODEH + 300_000.0 * ((index % 5) - 2 + 0.3)
            bars.append(
                _bar_at_close(el.ABSHODEH_SERIES, start + index * 300, close)
            )
        return bars

    def test_empirical_zero_centered_and_strictly_causal(self) -> None:
        bars = self._bars()
        origin = bars[-1][1] + el.EVAL_BAR_SHIFT_5M_SEC
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ohlcv = root / "ohlcv.sqlite3"
            _create_ohlcv(ohlcv, bars)
            branch = el.build_unchanged_zero_dist_branch(
                ohlcv, origin_bar_epoch=origin, horizon="30m"
            )
            self.assertEqual(branch.meta["source"], "empirical")
            self.assertGreaterEqual(
                int(branch.meta["empirical_n"]), el.EVAL_MIN_EMPIRICAL_SAMPLES
            )
            self.assertEqual(branch.p50_bps, 0.0)
            self.assertLess(branch.p10_bps, 0.0)
            self.assertGreater(branch.p90_bps, 0.0)
            self.assertAlmostEqual(
                branch.prob_up + branch.prob_range + branch.prob_down,
                1.0,
                places=9,
            )
            self.assertEqual(branch.native_asset, el.ABSHODEH_SERIES)
            self.assertEqual(branch.implied_abshodeh_p50_bps, 0.0)
            # Future bars must never change a strictly causal lookback.
            _create_ohlcv(
                ohlcv,
                [
                    _bar_at_close(
                        el.ABSHODEH_SERIES, origin + 300, ABSHODEH * 5.0
                    )
                ],
            )
            again = el.build_unchanged_zero_dist_branch(
                ohlcv, origin_bar_epoch=origin, horizon="30m"
            )
            self.assertEqual(again.p10_bps, branch.p10_bps)
            self.assertEqual(again.p90_bps, branch.p90_bps)
            self.assertEqual(
                again.meta["empirical_n"], branch.meta["empirical_n"]
            )

    def test_gaussian_fallback_when_sparse(self) -> None:
        start = _tehran(2026, 12, 16, 10, 0)
        bars = [
            _bar_at_close(el.ABSHODEH_SERIES, start + index * 300, ABSHODEH)
            for index in range(6)
        ]
        origin = bars[-1][1] + el.EVAL_BAR_SHIFT_5M_SEC
        with tempfile.TemporaryDirectory() as tmp:
            ohlcv = Path(tmp) / "ohlcv.sqlite3"
            _create_ohlcv(ohlcv, bars)
            branch = el.build_unchanged_zero_dist_branch(
                ohlcv, origin_bar_epoch=origin, horizon="60m"
            )
        self.assertEqual(branch.meta["source"], "gaussian_fallback")
        self.assertEqual(branch.p50_bps, 0.0)
        self.assertAlmostEqual(branch.p10_bps, -1.28155 * 32.0, places=6)
        self.assertAlmostEqual(branch.p90_bps, 1.28155 * 32.0, places=6)
        self.assertAlmostEqual(
            branch.prob_up + branch.prob_range + branch.prob_down, 1.0, places=9
        )


class SettlementTests(unittest.TestCase):
    """Strictly post-target per-asset causal settlement."""

    def test_pre_target_never_settles_post_target_does(self) -> None:
        tick = _tehran(2026, 12, 16, 10, 0)  # Wednesday 10:00
        target = tick + 3_600
        clock = _clock(
            tick=tick,
            horizon="60m",
            origin=tick,
            target=target,
            tehran_state=el.classify_horizon_market_state(tick, target, "TEHRAN"),
            herat_state=el.classify_horizon_market_state(tick, target, "HERAT"),
            xau_state=el.classify_horizon_market_state(tick, target, "XAU"),
            crosses=False,
        )
        self.assertEqual(clock.tehran_state, "OPEN")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ohlcv = root / "ohlcv.sqlite3"
            db = root / "eval.sqlite3"
            _create_ohlcv(
                ohlcv,
                [
                    _bar_at_close(
                        el.ABSHODEH_SERIES, target - 60, ABSHODEH * 1.002
                    )
                ],
            )
            store = el.EvalLedgerStore(db)
            store.init_schema()
            store.record_tick_predictions(
                tick_epoch=tick,
                clocks={"60m": clock},
                branches=[
                    el.build_unchanged_zero_dist_branch(
                        ohlcv, origin_bar_epoch=tick, horizon="60m"
                    ),
                    _branch("v2_anchor", "60m", p50=20.0),
                ],
                origin={
                    "origin_abshodeh_toman": ABSHODEH,
                    "origin_herat_toman": HERAT,
                    "origin_xauusd": XAUUSD,
                },
            )
            first = store.settle_matured_outcomes(ohlcv, now_epoch=target + 200)
            self.assertEqual(first["outcomes_updated"], 0)
            row = self._fetch_outcome(db, tick, "60m")
            self.assertEqual(row["status"], "PENDING")
            self.assertEqual(row["abshodeh_status"], "PENDING")

            _create_ohlcv(
                ohlcv,
                [
                    _bar_at_close(
                        el.ABSHODEH_SERIES, target + 120, ABSHODEH * 1.004
                    )
                ],
            )
            second = store.settle_matured_outcomes(ohlcv, now_epoch=target + 300)
            self.assertGreaterEqual(second["outcomes_updated"], 1)
            row = self._fetch_outcome(db, tick, "60m")
            self.assertEqual(row["abshodeh_status"], "SETTLED")
            self.assertEqual(row["matched_abshodeh_bar_epoch"], target + 120)
            expected = el.log_return_bps(ABSHODEH, ABSHODEH * 1.004)
            self.assertAlmostEqual(
                float(row["actual_abshodeh_log_bps"]), expected, places=9
            )
            score = self._score(db, tick, "60m", "v2_anchor")
            self.assertIsNotNone(score)
            self.assertAlmostEqual(
                float(score["native_err_bps"]), abs(20.0 - expected), places=6
            )
            self.assertEqual(score["native_actual_event"], row["abshodeh_event"])

    def test_weekday_overnight_tehran_closed_but_xau_settles(self) -> None:
        tick = _tehran(2026, 12, 16, 20, 30)  # Wednesday 20:30
        target = tick + 14_400
        clock = _clock(
            tick=tick,
            horizon="240m",
            origin=tick,
            target=target,
            tehran_state=el.classify_horizon_market_state(tick, target, "TEHRAN"),
            herat_state=el.classify_horizon_market_state(tick, target, "HERAT"),
            xau_state=el.classify_horizon_market_state(tick, target, "XAU"),
            crosses=bool(el.crosses_tehran_overnight(tick, target)),
        )
        self.assertTrue(clock.crosses_overnight)
        self.assertEqual(clock.xau_state, "OPEN")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ohlcv = root / "ohlcv.sqlite3"
            db = root / "eval.sqlite3"
            _create_ohlcv(
                ohlcv,
                [_bar_at_close(el.XAU_SERIES, target + 120, XAUUSD * 1.003)],
            )
            store = el.EvalLedgerStore(db)
            store.init_schema()
            store.record_tick_predictions(
                tick_epoch=tick,
                clocks={"240m": clock},
                branches=[
                    el.build_unchanged_zero_dist_branch(
                        ohlcv, origin_bar_epoch=tick, horizon="240m"
                    ),
                    _branch("xau_pure_ta", "240m", p50=10.0),
                    _branch("herat_pure_ta", "240m", p50=10.0),
                    _branch("bubble_base", "240m", p50=5.0),
                ],
                origin={
                    "origin_abshodeh_toman": ABSHODEH,
                    "origin_herat_toman": HERAT,
                    "origin_xauusd": XAUUSD,
                },
            )
            store.settle_matured_outcomes(ohlcv, now_epoch=target + 300)
            row = self._fetch_outcome(db, tick, "240m")
            self.assertEqual(row["abshodeh_status"], "MARKET_CLOSED")
            self.assertEqual(row["herat_status"], "MARKET_CLOSED")
            self.assertEqual(row["bubble_status"], "MARKET_CLOSED")
            self.assertEqual(row["xau_status"], "SETTLED")
            self.assertEqual(row["status"], "SETTLED")
            self.assertIsNotNone(self._score(db, tick, "240m", "xau_pure_ta"))
            self.assertIsNone(
                self._score(db, tick, "240m", "unchanged_zero_dist")
            )
            self.assertIsNone(self._score(db, tick, "240m", "herat_pure_ta"))
            self.assertIsNone(self._score(db, tick, "240m", "bubble_base"))

    def test_saturday_tehran_open_bubble_settles_with_carried_xau(self) -> None:
        tick = _tehran(2026, 12, 19, 14, 0)  # Saturday 14:00
        target = tick + 14_400
        clock = _clock(
            tick=tick,
            horizon="240m",
            origin=tick,
            target=target,
            tehran_state=el.classify_horizon_market_state(tick, target, "TEHRAN"),
            herat_state=el.classify_horizon_market_state(tick, target, "HERAT"),
            xau_state=el.classify_horizon_market_state(tick, target, "XAU"),
            crosses=bool(el.crosses_tehran_overnight(tick, target)),
        )
        self.assertEqual(clock.xau_state, "CLOSED_FULL_HORIZON")
        self.assertFalse(clock.crosses_overnight)
        actual_absh = ABSHODEH * 1.002
        actual_herat = HERAT * 1.001
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ohlcv = root / "ohlcv.sqlite3"
            db = root / "eval.sqlite3"
            _create_ohlcv(
                ohlcv,
                [
                    _bar_at_close(el.ABSHODEH_SERIES, target + 120, actual_absh),
                    _bar_at_close(el.HERAT_SERIES, target + 120, actual_herat),
                ],
            )
            store = el.EvalLedgerStore(db)
            store.init_schema()
            store.record_tick_predictions(
                tick_epoch=tick,
                clocks={"240m": clock},
                branches=[
                    el.build_unchanged_zero_dist_branch(
                        ohlcv, origin_bar_epoch=tick, horizon="240m"
                    ),
                    _branch("herat_pure_ta", "240m", p50=10.0),
                    _branch("bubble_base", "240m", p50=5.0),
                ],
                origin={
                    "origin_abshodeh_toman": ABSHODEH,
                    "origin_herat_toman": HERAT,
                    "origin_xauusd": XAUUSD,
                },
            )
            store.settle_matured_outcomes(ohlcv, now_epoch=target + 300)
            row = self._fetch_outcome(db, tick, "240m")
            self.assertEqual(row["abshodeh_status"], "SETTLED")
            self.assertEqual(row["herat_status"], "SETTLED")
            self.assertEqual(row["xau_status"], "MARKET_CLOSED")
            self.assertEqual(row["bubble_status"], "SETTLED")
            level = el.log_bubble_bps(actual_absh, XAUUSD, actual_herat)
            origin_level = el.log_bubble_bps(ABSHODEH, XAUUSD, HERAT)
            self.assertIsNotNone(level)
            self.assertAlmostEqual(
                float(row["actual_log_bubble_bps"]), level, places=9
            )
            self.assertAlmostEqual(
                float(row["actual_delta_log_bubble_bps"]),
                level - origin_level,
                places=9,
            )
            self.assertIsNotNone(self._score(db, tick, "240m", "bubble_base"))
            self.assertIsNotNone(self._score(db, tick, "240m", "herat_pure_ta"))

    @staticmethod
    def _fetch_outcome(db: Path, tick: int, horizon: str) -> sqlite3.Row:
        conn = sqlite3.connect(str(db))
        conn.row_factory = sqlite3.Row
        try:
            row = conn.execute(
                "SELECT * FROM eval_outcomes WHERE tick_epoch = ? AND horizon = ?",
                (int(tick), str(horizon)),
            ).fetchone()
        finally:
            conn.close()
        assert row is not None
        return row

    @staticmethod
    def _score(
        db: Path, tick: int, horizon: str, branch_id: str
    ) -> sqlite3.Row | None:
        conn = sqlite3.connect(str(db))
        conn.row_factory = sqlite3.Row
        try:
            return conn.execute(
                "SELECT * FROM eval_branch_scores WHERE tick_epoch = ? "
                "AND horizon = ? AND branch_id = ?",
                (int(tick), str(horizon), str(branch_id)),
            ).fetchone()
        finally:
            conn.close()


def _seed_score(
    conn: sqlite3.Connection,
    *,
    tick: int,
    branch_id: str,
    cluster: str,
    horizon: str = "60m",
    err: float | None = None,
    winkler: float | None = None,
    in_band: int | None = None,
    brier: float | None = None,
    event: str = "UP",
    decision: str = "CALL_UP",
    hit: int | None = 1,
    abstained: int = 0,
    absh_err: float | None = None,
    delta: float | None = None,
    settled: int | None = None,
    native_asset: str = el.ABSHODEH_SERIES,
) -> None:
    conn.execute(
        """
        INSERT OR REPLACE INTO eval_branch_scores (
            tick_epoch, horizon, branch_id, desk_group, native_asset,
            tehran_date, event_cluster_key, settled_epoch, native_actual_bps,
            native_err_bps, native_winkler_80_bps, native_in_band_80,
            native_event_brier, native_actual_event, decision_state,
            called_hit, abstained, abshodeh_err_bps,
            abshodeh_err_delta_vs_unchanged_bps
        ) VALUES (?, ?, ?, 'BRAIN', ?, ?, ?, ?, 0.0, ?, ?, ?, ?, ?, ?, ?, ?,
                  ?, ?)
        """,
        (
            int(tick),
            str(horizon),
            str(branch_id),
            str(native_asset),
            str(cluster),
            str(cluster),
            int(settled if settled is not None else tick),
            err,
            winkler,
            in_band,
            brier,
            str(event),
            str(decision),
            hit,
            int(abstained),
            absh_err,
            delta,
        ),
    )


def _seed_prediction(
    conn: sqlite3.Connection,
    *,
    tick: int,
    branch_id: str,
    prob_up: float,
    prob_range: float,
    prob_down: float,
    horizon: str = "60m",
) -> None:
    conn.execute(
        """
        INSERT OR REPLACE INTO eval_branch_predictions (
            tick_epoch, horizon, branch_id, desk_group, native_asset,
            available, decision_state, prob_up, prob_range, prob_down
        ) VALUES (?, ?, ?, 'BRAIN', ?, 1, 'CALL_UP', ?, ?, ?)
        """,
        (
            int(tick),
            str(horizon),
            str(branch_id),
            el.ABSHODEH_SERIES,
            prob_up,
            prob_range,
            prob_down,
        ),
    )


class BootstrapAndScoreboardTests(unittest.TestCase):
    """Day/event-clustered bootstrap, balanced accuracy and matched comparisons."""

    def test_block_bootstrap_deterministic_and_cluster_aware(self) -> None:
        clusters = {
            "2026-12-14": [1.0, 2.0],
            "2026-12-15": [2.0, 3.0],
            "2026-12-16": [3.0, 4.0],
        }
        first = el.block_bootstrap_ci(clusters, n_boot=300)
        again = el.block_bootstrap_ci(clusters, n_boot=300)
        self.assertEqual(first, again)
        self.assertIsNotNone(first[0])
        self.assertLessEqual(first[0], first[1])
        # One day of 20 overlapping ticks is *one* independent observation only.
        self.assertEqual(
            el.block_bootstrap_ci({"2026-12-16": [5.0] * 20}, n_boot=300),
            (None, None),
        )
        self.assertEqual(el.block_bootstrap_ci({}, n_boot=300), (None, None))
        skewed = {"d1": [0.0] * 20, "d2": [100.0]}
        low, high = el.block_bootstrap_ci(skewed, n_boot=400)
        self.assertIsNotNone(low)
        self.assertLess(low, 60.0)

    def test_all_bearish_sample_has_no_balanced_accuracy(self) -> None:
        as_of = _utc(2026, 12, 25, 12, 0)
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "eval.sqlite3"
            store = el.EvalLedgerStore(db)
            store.init_schema()
            conn = sqlite3.connect(str(db))
            for index in range(5):
                tick = as_of - index * 86_400
                _seed_score(
                    conn,
                    tick=tick,
                    branch_id="v2_anchor",
                    cluster=f"day-{index}",
                    err=5.0,
                    event="DOWN",
                    decision="CALL_DOWN",
                    hit=1,
                    absh_err=5.0,
                    delta=-1.0,
                )
                _seed_prediction(
                    conn,
                    tick=tick,
                    branch_id="v2_anchor",
                    prob_up=0.1,
                    prob_range=0.2,
                    prob_down=0.7,
                )
            conn.commit()
            conn.close()
            scoreboard = store.compute_scoreboard(as_of_epoch=as_of, n_boot=100)
        metrics = scoreboard["by_branch"]["v2_anchor"]
        self.assertEqual(metrics["up_calls"], 0)
        self.assertEqual(metrics["down_calls"], 5)
        self.assertIsNone(metrics["up_hit_rate"])
        self.assertEqual(metrics["down_hit_rate"], 1.0)
        self.assertIsNone(metrics["balanced_dir_accuracy"])
        self.assertEqual(metrics["raw_dir_hit_rate"], 1.0)
        self.assertIsNone(metrics["coverage_80"])
        self.assertEqual(metrics["mae_ci95"], (5.0, 5.0))

    def test_mixed_directional_accuracy_and_reliability_bins(self) -> None:
        as_of = _utc(2026, 12, 25, 12, 0)
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "eval.sqlite3"
            store = el.EvalLedgerStore(db)
            store.init_schema()
            conn = sqlite3.connect(str(db))
            rows = (
                ("CALL_UP", 1, "UP"),
                ("CALL_UP", 0, "RANGE"),
                ("CALL_DOWN", 1, "DOWN"),
                ("CALL_DOWN", 0, "UP"),
                ("CALL_DOWN", 1, "DOWN"),
            )
            for index, (decision, hit, event) in enumerate(rows):
                tick = as_of - index * 86_400
                _seed_score(
                    conn,
                    tick=tick,
                    branch_id="v2_main_scenario",
                    cluster=f"day-{index}",
                    err=10.0,
                    winkler=25.0,
                    in_band=1,
                    brier=0.2,
                    event=event,
                    decision=decision,
                    hit=hit,
                    absh_err=10.0,
                    delta=-2.0,
                )
                _seed_prediction(
                    conn,
                    tick=tick,
                    branch_id="v2_main_scenario",
                    prob_up=0.7,
                    prob_range=0.2,
                    prob_down=0.1,
                )
            conn.commit()
            conn.close()
            scoreboard = store.compute_scoreboard(as_of_epoch=as_of, n_boot=100)
        metrics = scoreboard["by_branch"]["v2_main_scenario"]
        self.assertEqual(metrics["up_calls"], 2)
        self.assertEqual(metrics["down_calls"], 3)
        self.assertEqual(metrics["up_hit_rate"], 0.5)
        self.assertEqual(metrics["down_hit_rate"], 0.6667)
        self.assertAlmostEqual(
            metrics["balanced_dir_accuracy"], 0.5 * (0.5 + 0.6667), places=4
        )
        self.assertEqual(len(metrics["reliability_bins"]), 5)
        self.assertGreaterEqual(metrics["ece"], 0.0)
        self.assertLessEqual(metrics["ece"], 1.0)
        self.assertEqual(metrics["coverage_80"], 1.0)
        self.assertEqual(metrics["winkler_80_bps"], 25.0)
        self.assertEqual(metrics["n_clusters"], 5)

    def test_compare_matched_significance_and_unmatched_exclusion(self) -> None:
        as_of = _utc(2026, 12, 25, 12, 0)
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "eval.sqlite3"
            store = el.EvalLedgerStore(db)
            store.init_schema()
            conn = sqlite3.connect(str(db))
            for index in range(6):
                tick = as_of - index * 86_400
                cluster = f"day-{index}"
                _seed_score(
                    conn, tick=tick, branch_id="branch_a", cluster=cluster, err=1.0
                )
                _seed_score(
                    conn, tick=tick, branch_id="branch_b", cluster=cluster, err=10.0
                )
            # Branch A alone on an extra day must be excluded from the join.
            _seed_score(
                conn,
                tick=as_of - 10 * 86_400,
                branch_id="branch_a",
                cluster="lonely",
                err=1.0,
            )
            for index in range(20):
                tick = as_of - index * 60
                _seed_score(
                    conn,
                    tick=tick,
                    branch_id="same_a",
                    cluster="one-day",
                    err=1.0,
                )
                _seed_score(
                    conn,
                    tick=tick,
                    branch_id="same_b",
                    cluster="one-day",
                    err=5.0,
                )
            conn.commit()
            conn.close()
            comparison = store.compare_branches_matched(
                "branch_a", "branch_b", as_of_epoch=as_of, n_boot=200
            )
            same_day = store.compare_branches_matched(
                "same_a", "same_b", as_of_epoch=as_of, n_boot=200
            )
            missing = store.compare_branches_matched(
                "branch_a", "not-a-branch", as_of_epoch=as_of
            )
        self.assertEqual(comparison["n_matched"], 6)
        self.assertEqual(comparison["n_clusters"], 6)
        self.assertAlmostEqual(comparison["delta_mae_bps"], -9.0)
        self.assertLess(comparison["delta_mae_ci95"][1], 0.0)
        self.assertTrue(comparison["significant_mae_improvement"])
        self.assertEqual(same_day["n_clusters"], 1)
        self.assertEqual(same_day["delta_mae_ci95"], (None, None))
        self.assertFalse(same_day["significant_mae_improvement"])
        self.assertEqual(missing["n_matched"], 0)


def _snapshot(tick: int) -> dict:
    packs = []
    for horizon, minutes in (("30m", 30), ("60m", 60), ("240m", 240)):
        packs.append(
            {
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
                "scenarios": [
                    {
                        "scenario_id": "SCENARIO_A_MAIN",
                        "probability": 0.6,
                        "direction": "UP",
                        "target_price_toman": ABSHODEH * 1.001,
                        "p10_price_toman": ABSHODEH * 0.999,
                        "p90_price_toman": ABSHODEH * 1.002,
                        "expected_bubble_delta_bps": 4.0,
                    },
                    {
                        "scenario_id": "SCENARIO_B_ALTERNATIVE",
                        "probability": 0.25,
                        "direction": "RANGE",
                        "target_price_toman": ABSHODEH,
                    },
                    {
                        "scenario_id": "SCENARIO_C_RISK",
                        "probability": 0.15,
                        "direction": "DOWN",
                        "target_price_toman": ABSHODEH * 0.998,
                    },
                ],
            }
        )
    return {
        "schema_version": "pod_bus_v2",
        "tick_epoch": tick,
        "market_snapshot": {
            "tick_epoch": tick,
            "origin_abshodeh_toman": ABSHODEH,
            "origin_parity_toman": PARITY,
            "parity_valid": True,
            "origin_herat_toman": HERAT,
            "origin_xauusd": XAUUSD,
            "start_bubble_bps": 10_000.0 * (ABSHODEH / PARITY - 1.0),
            "market_regime": "CALM_RANGE",
        },
        "packs": packs,
    }


def _live_signals(tick: int) -> list[dict]:
    signals: list[dict] = []
    for horizon in ("30m", "60m", "240m"):
        target = tick + el.HORIZON_SECONDS[horizon]
        signals.extend(
            [
                _signal(
                    "price_anchor_pod",
                    horizon,
                    pred_bps=12.0,
                    p10_bps=2.0,
                    p90_bps=22.0,
                    target_epoch=target,
                ),
                _signal(
                    "structure_global_pod",
                    horizon,
                    pred_bps=8.0,
                    p10_bps=1.0,
                    p90_bps=15.0,
                    target_epoch=target,
                    evidence={
                        "pure_ta_pred_bps": 8.0,
                        "pure_ta_p10_bps": 1.0,
                        "pure_ta_p90_bps": 15.0,
                        "pure_ta_confidence": 0.5,
                    },
                ),
                _signal(
                    "herat_pod",
                    horizon,
                    pred_bps=9.0,
                    p10_bps=0.0,
                    p90_bps=18.0,
                    target_epoch=target,
                    evidence={
                        "pure_ta_pred_bps": 9.0,
                        "pure_ta_p10_bps": 0.0,
                        "pure_ta_p90_bps": 18.0,
                        "pure_ta_confidence": 0.6,
                    },
                ),
                _signal(
                    "bubble_pod",
                    horizon,
                    pred_bps=-5.0,
                    p10_bps=-15.0,
                    p90_bps=5.0,
                    target_epoch=target,
                ),
                _signal(
                    "global_macro_news_pod",
                    horizon,
                    pred_bps=3.0,
                    p10_bps=-5.0,
                    p90_bps=11.0,
                    target_epoch=target,
                    evidence={
                        "effective_score": 0.2,
                        "dominant_ladder": "L2_SIGNAL_TALKS",
                    },
                ),
                _signal(
                    "iran_news_pod",
                    horizon,
                    pred_bps=2.0,
                    p10_bps=-4.0,
                    p90_bps=8.0,
                    target_epoch=target,
                    evidence={
                        "effective_score": 0.1,
                        "dominant_ladder": "L1_RHETORIC",
                    },
                ),
                _signal(
                    "pod_v2_no_news_baseline",
                    horizon,
                    pred_bps=7.0,
                    p10_bps=1.0,
                    p90_bps=13.0,
                    target_epoch=target,
                ),
            ]
        )
    return signals


def _p2_synthesis(tick: int) -> dict:
    return {
        "latest_by_horizon": {
            horizon: {
                "tick_epoch": tick,
                "p10_bps": -6.0,
                "p50_bps": 4.0,
                "p90_bps": 14.0,
                "prob_up": 0.45,
                "prob_range": 0.4,
                "prob_down": 0.15,
                "decision_state": "CALL_RANGE",
            }
            for horizon in ("30m", "60m", "240m")
        }
    }


class CycleIntegrationTests(unittest.TestCase):
    """End-to-end ``run_eval_ledger_cycle`` and read-only safety."""

    def test_run_cycle_is_read_only_and_records_every_baseline(self) -> None:
        tick = _tehran(2026, 12, 16, 10, 0)
        snapshot = _snapshot(tick)
        signals = _live_signals(tick)
        p2_synthesis = _p2_synthesis(tick)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ohlcv = root / "ohlcv.sqlite3"
            _create_ohlcv(
                ohlcv,
                [
                    _bar_at_close(el.ABSHODEH_SERIES, tick, ABSHODEH),
                    _bar_at_close(el.HERAT_SERIES, tick, HERAT),
                    _bar_at_close(el.XAU_SERIES, tick, XAUUSD),
                ],
            )
            before = copy.deepcopy(snapshot)
            signals_before = copy.deepcopy(signals)
            db = root / el.DEFAULT_V3_EVAL_LEDGER_DB.name
            latest = root / el.DEFAULT_V3_EVAL_LATEST_JSON.name
            summary = el.run_eval_ledger_cycle(
                snapshot,
                signals,
                db_path=db,
                latest_json_path=latest,
                ohlcv_db_path=ohlcv,
                p2_synthesis=p2_synthesis,
                now_epoch=tick,
            )
            self.assertEqual(
                json.dumps(snapshot, sort_keys=True, default=str),
                json.dumps(before, sort_keys=True, default=str),
            )
            self.assertEqual(signals, signals_before)
            for forbidden in (
                "scenario_ledger.sqlite3",
                "signal_bus.sqlite3",
                "scenarios_latest.json",
                "p2_shadow_ledger.sqlite3",
            ):
                self.assertFalse((root / forbidden).exists(), forbidden)
            self.assertTrue(db.exists())
            self.assertTrue(latest.exists())
            self.assertEqual(
                list(
                    root.glob(
                        f".{el.DEFAULT_V3_EVAL_LATEST_JSON.name}.tmp-*"
                    )
                ),
                [],
            )
            self.assertEqual(summary["schema_version"], el.EVAL_LEDGER_SCHEMA_VERSION)
            self.assertEqual(summary["last_cycle"]["status"], "OK")
            self.assertEqual(summary["last_cycle"]["recorded"], 30)
            self.assertEqual(summary["last_cycle"]["branches_available"], 30)
            self.assertEqual(summary["counts"]["ticks"], 3)
            payload = json.loads(latest.read_text(encoding="utf-8"))
            self.assertEqual(payload["schema_version"], el.EVAL_LEDGER_SCHEMA_VERSION)
            self.assertEqual(payload["last_cycle"]["recorded"], 30)
            self.assertTrue(payload["available"])
            conn = sqlite3.connect(str(db))
            conn.row_factory = sqlite3.Row
            try:
                ids = {
                    str(row["branch_id"])
                    for row in conn.execute(
                        "SELECT branch_id FROM eval_branch_predictions "
                        "WHERE horizon = '60m'"
                    ).fetchall()
                }
                tick_row = conn.execute(
                    "SELECT * FROM eval_ticks WHERE tick_epoch = ? "
                    "AND horizon = '60m'",
                    (tick,),
                ).fetchone()
            finally:
                conn.close()
        self.assertEqual(
            ids,
            {
                "unchanged_zero_dist",
                "v2_anchor",
                "v2_main_scenario",
                "v2_no_news_baseline",
                "p2_shadow",
                "xau_pure_ta",
                "xau_news_only",
                "herat_pure_ta",
                "herat_news_only",
                "bubble_base",
            },
        )
        self.assertIsNotNone(tick_row)
        self.assertEqual(int(tick_row["origin_bar_epoch"]), tick)
        self.assertEqual(int(tick_row["target_epoch"]), tick + 3_600)
        self.assertAlmostEqual(float(tick_row["origin_abshodeh_toman"]), ABSHODEH)
        self.assertIsNotNone(tick_row["origin_log_bubble_bps"])

    def test_expired_anchor_stub_and_extra_branch_override(self) -> None:
        tick = _tehran(2026, 12, 16, 10, 0)
        clocks = el.resolve_canonical_clocks(tick, None, horizons=("60m",))
        signals = [
            {
                "pod_name": "price_anchor_pod",
                "horizon": "60m",
                "status": "OK",
                "pred_bps": 10.0,
                "p10_bps": 0.0,
                "p90_bps": 20.0,
                "confidence": 0.5,
                "evidence": {"target_epoch": tick},
            },
            {
                "pod_name": "bubble_pod",
                "horizon": "60m",
                "status": "STALE",
                "pred_bps": 1.0,
                "p10_bps": 0.0,
                "p90_bps": 2.0,
                "confidence": 0.2,
                "evidence": {},
            },
        ]
        extra = el.BranchPrediction(
            branch_id="quant_core_4a",
            horizon="60m",
            desk_group="BRAIN",
            native_asset=el.ABSHODEH_SERIES,
            p10_bps=-5.0,
            p50_bps=2.0,
            p90_bps=9.0,
            prob_up=0.5,
            prob_range=0.3,
            prob_down=0.2,
            decision_state="CALL_UP",
        )
        branches = el.extract_baseline_branches_from_tick(
            {}, signals, clocks=clocks, extra_branches=[extra]
        )
        by_id = {(branch.branch_id, branch.horizon): branch for branch in branches}
        self.assertFalse(by_id[("v2_anchor", "60m")].available)
        self.assertEqual(
            by_id[("v2_anchor", "60m")].abstain_reason,
            "SIGNAL_UNAVAILABLE_OR_EXPIRED",
        )
        self.assertFalse(by_id[("bubble_base", "60m")].available)
        self.assertTrue(by_id[("quant_core_4a", "60m")].available)
        override = el.BranchPrediction(
            branch_id="bubble_base",
            horizon="60m",
            desk_group="BUBBLE",
            native_asset=el.LOG_BUBBLE_ASSET,
            p10_bps=-1.0,
            p50_bps=1.0,
            p90_bps=3.0,
            decision_state="CALL_RANGE",
        )
        overridden = el.extract_baseline_branches_from_tick(
            {}, signals, clocks=clocks, extra_branches=[override]
        )
        by_override = {
            (branch.branch_id, branch.horizon): branch for branch in overridden
        }
        self.assertTrue(by_override[("bubble_base", "60m")].available)
        self.assertEqual(by_override[("bubble_base", "60m")].p50_bps, 1.0)


@unittest.skipUnless(HAVE_NUMPY, "orchestrator script imports numpy pods")
class OrchestratorWiringTests(unittest.TestCase):
    """``--skip-eval-ledger`` parsing and fail-open wiring in the orchestrator."""

    def _module(self):
        spec = importlib.util.spec_from_file_location(
            "run_pod_orchestrator_eval_under_test", SCRIPT_PATH
        )
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module

    def test_skip_flag_parsing(self) -> None:
        module = self._module()
        args = module._parse_args(["--tick", "--skip-eval-ledger"])
        self.assertTrue(args.skip_eval_ledger)
        self.assertFalse(module._parse_args(["--tick"]).skip_eval_ledger)
        self.assertEqual(
            str(module.DEFAULT_V3_EVAL_LEDGER_DB.name),
            "v3_eval_ledger.sqlite3",
        )

    def test_fail_open_tick_and_settle_wiring(self) -> None:
        from unittest import mock

        module = self._module()
        tick = _tehran(2026, 12, 16, 10, 0)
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
            with mock.patch.object(
                module,
                "run_eval_ledger_cycle",
                side_effect=RuntimeError("eval boom"),
            ):
                summary = module._run_tick(args, output_dir)
            self.assertEqual(summary["eval_ledger"]["status"], "ERROR")
            self.assertIn("eval boom", summary["eval_ledger"]["error"])
            self.assertTrue((output_dir / "scenarios_latest.json").exists())
            self.assertFalse(
                (output_dir / module.DEFAULT_V3_EVAL_LATEST_JSON.name).exists()
            )

            store = module.EvalLedgerStore(
                output_dir / module.DEFAULT_V3_EVAL_LEDGER_DB.name
            )
            store.init_schema()
            settle_args = module._parse_args(["--settle-only", *common])
            result = module._run_settle(settle_args, output_dir)
            self.assertIn("eval_ledger_settled", result)
            self.assertEqual(
                result["eval_ledger_settled"]["outcomes_updated"], 0
            )
            self.assertTrue(
                (output_dir / module.DEFAULT_V3_EVAL_LATEST_JSON.name).exists()
            )


class GeminiAuditRegressionTests(unittest.TestCase):
    """Regressions for the 5 subtle edge cases caught during Phase 0A.2 audit."""

    def test_overnight_tick_does_not_snap_to_stale_tehran_close_and_uses_live_xau(
        self,
    ) -> None:
        # Wednesday 23:04:30 Tehran: Tehran closed at 22:00 (3,870s ago), XAU live!
        close_22 = _tehran(2026, 12, 16, 22, 0)
        tick_23 = _tehran(2026, 12, 16, 23, 4) + 30
        expected_origin = (tick_23 // 300) * 300  # 23:00 Tehran
        with tempfile.TemporaryDirectory() as tmp:
            ohlcv = Path(tmp) / "ohlcv.sqlite3"
            _create_ohlcv(
                ohlcv,
                [
                    _bar_at_close(el.ABSHODEH_SERIES, close_22, ABSHODEH),
                    _bar_at_close(el.XAU_SERIES, close_22, 3_700.0),
                    _bar_at_close(el.XAU_SERIES, expected_origin, 3_745.0),
                ],
            )
            clocks = el.resolve_canonical_clocks(tick_23, ohlcv, horizons=("30m",))
            clock = clocks["30m"]
            # Must NOT snap back to stale 22:00 close (which would put target=22:30 in the past!)
            self.assertEqual(clock.origin_bar_epoch, expected_origin)
            self.assertGreater(clock.target_epoch, tick_23)
            snap = _snapshot(tick_23)
            snap["market_snapshot"]["origin_xauusd"] = 3_700.0  # stale 22:00 close
            origin = el._extract_origin(snap, clocks, ohlcv)
            self.assertAlmostEqual(origin["origin_xauusd"], 3_745.0, places=4)

    def test_call_range_abstain_rates_sum_to_one_and_as_of_upper_bound_enforced(
        self,
    ) -> None:
        t0 = _utc(2026, 12, 20, 12, 0)
        t_future = t0 + 86_400
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "eval.sqlite3"
            store = el.EvalLedgerStore(db)
            store.init_schema()
            conn = sqlite3.connect(str(db))
            # 4 rows settled at <= t0: 1 UP, 1 DOWN, 1 RANGE, 1 ABSTAIN
            specs = (
                (t0 - 300, "d1", "CALL_UP", 1, 0, "UP"),
                (t0 - 200, "d2", "CALL_DOWN", 1, 0, "DOWN"),
                (t0 - 100, "d3", "CALL_RANGE", 1, 0, "RANGE"),
                (t0 - 50, "d4", "ABSTAIN", None, 1, "RANGE"),
            )
            for tick, cluster, dec, hit, abst, ev in specs:
                _seed_score(
                    conn,
                    tick=tick,
                    branch_id="v2_main_scenario",
                    cluster=cluster,
                    err=5.0,
                    event=ev,
                    decision=dec,
                    hit=hit,
                    abstained=abst,
                    settled=tick,
                )
                _seed_score(
                    conn,
                    tick=tick,
                    branch_id="unchanged_zero_dist",
                    cluster=cluster,
                    err=10.0,
                    event=ev,
                    decision="CALL_RANGE",
                    hit=1 if ev == "RANGE" else 0,
                    abstained=0,
                    settled=tick,
                )
                # Slightly unnormalized probabilities to verify reliability normalization
                _seed_prediction(
                    conn,
                    tick=tick,
                    branch_id="v2_main_scenario",
                    prob_up=0.55,
                    prob_range=0.33,
                    prob_down=0.22,
                )
            # Future row settled AFTER t0 MUST NOT appear in scoreboard(as_of_epoch=t0)
            _seed_score(
                conn,
                tick=t_future,
                branch_id="v2_main_scenario",
                cluster="d_future",
                err=999.0,
                event="UP",
                decision="CALL_UP",
                hit=0,
                abstained=0,
                settled=t_future,
            )
            _seed_score(
                conn,
                tick=t_future,
                branch_id="unchanged_zero_dist",
                cluster="d_future",
                err=1.0,
                event="UP",
                decision="CALL_RANGE",
                hit=0,
                abstained=0,
                settled=t_future,
            )
            conn.commit()
            conn.close()

            sb = store.compute_scoreboard(as_of_epoch=t0, n_boot=100)
            m = sb["by_branch"]["v2_main_scenario"]
            self.assertEqual(m["n_settled"], 4)
            self.assertAlmostEqual(m["mae_bps"], 5.0, places=4)
            self.assertAlmostEqual(m["call_rate"], 0.5, places=4)
            self.assertAlmostEqual(m["range_rate"], 0.25, places=4)
            self.assertAlmostEqual(m["abstain_rate"], 0.25, places=4)
            self.assertAlmostEqual(
                m["call_rate"] + m["range_rate"] + m["abstain_rate"],
                1.0,
                places=6,
            )
            for b in m["reliability_bins"]:
                self.assertIn("abs_cal_gap", b)

            comp = store.compare_branches_matched(
                "v2_main_scenario", "unchanged_zero_dist", as_of_epoch=t0, n_boot=100
            )
            self.assertEqual(comp["n_matched"], 4)
            self.assertAlmostEqual(comp["delta_mae_bps"], -5.0, places=4)

    def test_multipass_settlement_preserves_original_settled_epoch(self) -> None:
        tick = _tehran(2026, 12, 16, 10, 0)
        target = tick + 3_600
        clock = _clock(
            tick=tick,
            horizon="60m",
            origin=tick,
            target=target,
            tehran_state="OPEN",
            herat_state="OPEN",
            xau_state="OPEN",
            crosses=False,
        )
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ohlcv = root / "ohlcv.sqlite3"
            db = root / "eval.sqlite3"
            # Pass 1: only Abshodeh bar arrived
            _create_ohlcv(
                ohlcv,
                [_bar_at_close(el.ABSHODEH_SERIES, target + 60, ABSHODEH * 1.002)],
            )
            store = el.EvalLedgerStore(db)
            store.init_schema()
            store.record_tick_predictions(
                tick_epoch=tick,
                clocks={"60m": clock},
                branches=[
                    _branch("v2_anchor", "60m", p50=15.0),
                    _branch("xau_pure_ta", "60m", p50=10.0),
                ],
                origin={
                    "origin_abshodeh_toman": ABSHODEH,
                    "origin_herat_toman": HERAT,
                    "origin_xauusd": XAUUSD,
                },
            )
            t_pass1 = target + 360
            r1 = store.settle_matured_outcomes(ohlcv, now_epoch=t_pass1)
            self.assertEqual(r1["branch_scores_written"], 1)

            # Pass 2: XAU bar arrives later -> must score ONLY xau_pure_ta
            # and keep v2_anchor's original settled_epoch == t_pass1!
            _create_ohlcv(
                ohlcv,
                [_bar_at_close(el.XAU_SERIES, target + 120, XAUUSD * 1.003)],
            )
            t_pass2 = target + 600
            r2 = store.settle_matured_outcomes(ohlcv, now_epoch=t_pass2)
            self.assertEqual(r2["branch_scores_written"], 1)

            conn = sqlite3.connect(str(db))
            conn.row_factory = sqlite3.Row
            rows = {
                str(r["branch_id"]): int(r["settled_epoch"])
                for r in conn.execute(
                    "SELECT branch_id, settled_epoch FROM eval_branch_scores"
                ).fetchall()
            }
            conn.close()
            self.assertEqual(rows["v2_anchor"], t_pass1)
            self.assertEqual(rows["xau_pure_ta"], t_pass2)


def _origin_payload(
    absh: float,
    herat: float,
    xau: float,
    *,
    parity: float | None = None,
) -> dict:
    return {
        "market_snapshot": {
            "origin_abshodeh_toman": absh,
            "origin_herat_toman": herat,
            "origin_xauusd": xau,
            "origin_parity_toman": parity,
        }
    }


class Workstream1LedgerIntegrityTests(unittest.TestCase):
    """Audit remediation: settled immutability, synced bubble, origin physics."""

    @staticmethod
    def _score(db: Path, tick: int, branch_id: str) -> sqlite3.Row | None:
        conn = sqlite3.connect(str(db))
        conn.row_factory = sqlite3.Row
        try:
            return conn.execute(
                "SELECT * FROM eval_branch_scores WHERE tick_epoch = ? "
                "AND horizon = '60m' AND branch_id = ?",
                (int(tick), str(branch_id)),
            ).fetchone()
        finally:
            conn.close()

    @staticmethod
    def _prediction(db: Path, tick: int, branch_id: str) -> sqlite3.Row:
        conn = sqlite3.connect(str(db))
        conn.row_factory = sqlite3.Row
        try:
            row = conn.execute(
                "SELECT * FROM eval_branch_predictions WHERE tick_epoch = ? "
                "AND horizon = '60m' AND branch_id = ?",
                (int(tick), str(branch_id)),
            ).fetchone()
        finally:
            conn.close()
        assert row is not None
        return row

    def test_settled_score_consistent(self) -> None:
        tick = _tehran(2026, 12, 16, 10, 0)  # Wednesday 10:00
        target = tick + 3_600
        clock = _clock(
            tick=tick,
            horizon="60m",
            origin=tick,
            target=target,
            tehran_state="OPEN",
            herat_state="OPEN",
            xau_state="OPEN",
            crosses=False,
        )
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ohlcv = root / "ohlcv.sqlite3"
            db = root / "eval.sqlite3"
            _create_ohlcv(
                ohlcv,
                [
                    _bar_at_close(
                        el.ABSHODEH_SERIES, target + 120, ABSHODEH * 1.004
                    )
                ],
            )
            store = el.EvalLedgerStore(db)
            store.init_schema()
            store.record_tick_predictions(
                tick_epoch=tick,
                clocks={"60m": clock},
                branches=[_branch("v2_anchor", "60m", p50=20.0)],
                origin={
                    "origin_abshodeh_toman": ABSHODEH,
                    "origin_herat_toman": HERAT,
                    "origin_xauusd": XAUUSD,
                },
            )
            store.settle_matured_outcomes(ohlcv, now_epoch=target + 300)
            actual = el.log_return_bps(ABSHODEH, ABSHODEH * 1.004)
            assert actual is not None
            score_before = self._score(db, tick, "v2_anchor")
            assert score_before is not None
            self.assertAlmostEqual(
                float(score_before["native_err_bps"]),
                abs(20.0 - actual),
                places=6,
            )
            # Re-record the same tick with a different prediction AND a
            # different origin: settled rows must stay frozen.
            store.record_tick_predictions(
                tick_epoch=tick,
                clocks={"60m": clock},
                branches=[_branch("v2_anchor", "60m", p50=999.0)],
                origin={
                    "origin_abshodeh_toman": ABSHODEH * 1.5,
                    "origin_herat_toman": HERAT,
                    "origin_xauusd": XAUUSD,
                },
            )
            prediction = self._prediction(db, tick, "v2_anchor")
            self.assertAlmostEqual(float(prediction["p50_bps"]), 20.0, places=6)
            score_after = self._score(db, tick, "v2_anchor")
            assert score_after is not None
            self.assertAlmostEqual(
                float(score_after["native_err_bps"]),
                abs(float(prediction["p50_bps"]) - actual),
                places=6,
            )
            conn = sqlite3.connect(str(db))
            conn.row_factory = sqlite3.Row
            try:
                tick_row = conn.execute(
                    "SELECT origin_abshodeh_toman FROM eval_ticks "
                    "WHERE tick_epoch = ? AND horizon = '60m'",
                    (tick,),
                ).fetchone()
            finally:
                conn.close()
            assert tick_row is not None
            self.assertAlmostEqual(
                float(tick_row["origin_abshodeh_toman"]), ABSHODEH, places=4
            )

    def test_bubble_same_instant(self) -> None:
        tick = _tehran(2026, 12, 16, 10, 0)  # Wednesday 10:00
        target = tick + 3_600
        clock = _clock(
            tick=tick,
            horizon="60m",
            origin=tick,
            target=target,
            tehran_state="OPEN",
            herat_state="OPEN",
            xau_state="OPEN",
            crosses=False,
        )
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ohlcv = root / "ohlcv.sqlite3"
            db = root / "eval.sqlite3"
            _create_ohlcv(
                ohlcv,
                [
                    _bar_at_close(
                        el.ABSHODEH_SERIES, target + 120, ABSHODEH * 1.002
                    ),
                    _bar_at_close(el.XAU_SERIES, target + 120, XAUUSD * 1.001),
                    # Herat's first closed bar after target is 10 minutes later.
                    _bar_at_close(el.HERAT_SERIES, target + 600, HERAT * 1.003),
                ],
            )
            store = el.EvalLedgerStore(db)
            store.init_schema()
            store.record_tick_predictions(
                tick_epoch=tick,
                clocks={"60m": clock},
                branches=[
                    _branch("quant_core_4a", "60m", p50=15.0),
                    _branch("v2_anchor", "60m", p50=15.0),
                    _branch("bubble_base", "60m", p50=5.0),
                ],
                origin={
                    "origin_abshodeh_toman": ABSHODEH,
                    "origin_herat_toman": HERAT,
                    "origin_xauusd": XAUUSD,
                },
            )
            store.settle_matured_outcomes(ohlcv, now_epoch=target + 1_200)
            conn = sqlite3.connect(str(db))
            conn.row_factory = sqlite3.Row
            try:
                row = conn.execute(
                    "SELECT * FROM eval_outcomes WHERE tick_epoch = ? "
                    "AND horizon = '60m'",
                    (tick,),
                ).fetchone()
            finally:
                conn.close()
            assert row is not None
            self.assertEqual(row["abshodeh_status"], "SETTLED")
            self.assertEqual(row["herat_status"], "SETTLED")
            self.assertEqual(row["xau_status"], "SETTLED")
            self.assertEqual(int(row["matched_abshodeh_bar_epoch"]), target + 120)
            self.assertEqual(int(row["matched_herat_bar_epoch"]), target + 600)
            # Asynchronous leg timestamps can never form a synchronous bubble.
            self.assertEqual(row["bubble_status"], "NO_DATA")
            self.assertNotEqual(row["bubble_status"], "SETTLED")
            # The row still finalises cleanly (no infinite PENDING retries).
            self.assertEqual(row["status"], "SETTLED")
            self.assertIsNotNone(self._score(db, tick, "quant_core_4a"))
            self.assertIsNotNone(self._score(db, tick, "v2_anchor"))
            self.assertIsNone(self._score(db, tick, "bubble_base"))
            conn = sqlite3.connect(str(db))
            try:
                broken = conn.execute(
                    "SELECT COUNT(*) FROM eval_outcomes "
                    "WHERE bubble_status = 'SETTLED' AND ("
                    "matched_herat_bar_epoch != matched_abshodeh_bar_epoch OR "
                    "coalesce(matched_xau_bar_epoch, matched_abshodeh_bar_epoch) "
                    "!= matched_abshodeh_bar_epoch)"
                ).fetchone()[0]
                pending = conn.execute(
                    "SELECT COUNT(*) FROM eval_outcomes WHERE status = 'PENDING'"
                ).fetchone()[0]
            finally:
                conn.close()
            self.assertEqual(int(broken), 0)
            self.assertEqual(int(pending), 0)
            # A later pass must not resurrect PENDING or rewrite the row.
            result = store.settle_matured_outcomes(ohlcv, now_epoch=target + 3_000)
            self.assertEqual(result["outcomes_updated"], 0)

    def test_closed_bar_first_origin_and_consistent_parity(self) -> None:
        tick = _tehran(2026, 12, 16, 10, 0)  # Wednesday 10:00 (all venues open)
        clocks = {
            "60m": _clock(
                tick=tick,
                horizon="60m",
                origin=tick,
                target=tick + 3_600,
                tehran_state="OPEN",
                herat_state="OPEN",
                xau_state="OPEN",
                crosses=False,
            )
        }
        db_absh = ABSHODEH * 1.01
        db_herat = HERAT * 1.02
        db_xau = XAUUSD * 1.03
        with tempfile.TemporaryDirectory() as tmp:
            ohlcv = Path(tmp) / "ohlcv.sqlite3"
            _create_ohlcv(
                ohlcv,
                [
                    _bar_at_close(el.ABSHODEH_SERIES, tick, db_absh),
                    _bar_at_close(el.HERAT_SERIES, tick, db_herat),
                    _bar_at_close(el.XAU_SERIES, tick, db_xau),
                ],
            )
            payload = _origin_payload(ABSHODEH, HERAT, XAUUSD, parity=1.0)
            origin = el.resolve_canonical_origin_snapshot(payload, clocks, ohlcv)
        self.assertAlmostEqual(origin["origin_abshodeh_toman"], db_absh, places=4)
        self.assertAlmostEqual(origin["origin_herat_toman"], db_herat, places=4)
        self.assertAlmostEqual(origin["origin_xauusd"], db_xau, places=6)
        expected_parity = db_xau * db_herat * el.MESGHAL_PER_OUNCE_FACTOR
        self.assertAlmostEqual(
            origin["origin_parity_toman"], expected_parity, places=4
        )
        self.assertGreater(abs(origin["origin_parity_toman"] - 1.0), 1.0)
        self.assertIsNotNone(origin["origin_log_bubble_bps"])

        # No DB at all: payload fallback, but parity is still recomputed.
        fallback = el.resolve_canonical_origin_snapshot(
            _origin_payload(ABSHODEH, HERAT, XAUUSD, parity=123.0),
            clocks,
            None,
        )
        self.assertAlmostEqual(
            fallback["origin_parity_toman"],
            XAUUSD * HERAT * el.MESGHAL_PER_OUNCE_FACTOR,
            places=4,
        )
        self.assertAlmostEqual(fallback["origin_abshodeh_toman"], ABSHODEH, places=4)

    def test_stale_herat_bar_never_reused_while_open(self) -> None:
        # 09:00 Tehran: Herat is open but last printed at 22:00 last night.
        origin_bar = _tehran(2026, 12, 16, 9, 0)
        last_night = _tehran(2026, 12, 15, 22, 0)
        clocks = {
            "60m": _clock(
                tick=origin_bar + 240,
                horizon="60m",
                origin=origin_bar,
                target=origin_bar + 3_840,
                tehran_state="OPEN",
                herat_state="OPEN",
                xau_state="OPEN",
                crosses=False,
            )
        }
        stale_herat = HERAT * 0.9
        with tempfile.TemporaryDirectory() as tmp:
            ohlcv = Path(tmp) / "ohlcv.sqlite3"
            _create_ohlcv(
                ohlcv,
                [
                    _bar_at_close(el.ABSHODEH_SERIES, origin_bar, ABSHODEH),
                    _bar_at_close(el.HERAT_SERIES, last_night, stale_herat),
                    _bar_at_close(el.XAU_SERIES, origin_bar, XAUUSD),
                ],
            )
            payload = _origin_payload(
                ABSHODEH,
                stale_herat,
                XAUUSD,
                parity=XAUUSD * stale_herat * el.MESGHAL_PER_OUNCE_FACTOR,
            )
            origin = el.resolve_canonical_origin_snapshot(payload, clocks, ohlcv)
        self.assertAlmostEqual(origin["origin_abshodeh_toman"], ABSHODEH, places=4)
        self.assertAlmostEqual(origin["origin_xauusd"], XAUUSD, places=6)
        # Stale Herat (and therefore parity/bubble) must NOT be reused.
        self.assertEqual(origin["origin_herat_toman"], 0.0)
        self.assertEqual(origin["origin_parity_toman"], 0.0)
        self.assertIsNone(origin["origin_log_bubble_bps"])

    def test_settle_matured_outcomes_settles_at_exact_target_close_epoch(self) -> None:
        tick = _tehran(2026, 12, 16, 10, 0)
        target = tick + 3600  # close epoch of a 5m bar (10:55 -> 11:00)
        clock = _clock(
            tick=tick,
            horizon="60m",
            origin=tick,
            target=target,
            tehran_state="OPEN",
            herat_state="OPEN",
            xau_state="OPEN",
            crosses=False,
        )
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "eval.sqlite3"
            ohlcv = Path(tmp) / "ohlcv.sqlite3"
            # One closed bar closing exactly at target, plus one STILL-OPEN bar
            # starting at target (closing at target + 300 > now_epoch=target).
            _create_ohlcv(
                ohlcv,
                [
                    _bar_at_close(el.ABSHODEH_SERIES, target, ABSHODEH * 1.003),
                    _bar_at_close(el.ABSHODEH_SERIES, target + 300, ABSHODEH * 1.050),
                ],
            )
            store = el.EvalLedgerStore(db)
            store.init_schema()
            store.record_tick_predictions(
                tick_epoch=tick,
                clocks={"60m": clock},
                branches=[_branch("v2_anchor", "60m", p50=15.0)],
                origin={
                    "origin_abshodeh_toman": ABSHODEH,
                    "origin_herat_toman": HERAT,
                    "origin_xauusd": XAUUSD,
                },
            )
            res = store.settle_matured_outcomes(ohlcv, now_epoch=target)
            self.assertGreaterEqual(res["outcomes_updated"], 1)
            conn = sqlite3.connect(str(db))
            conn.row_factory = sqlite3.Row
            try:
                row = conn.execute(
                    "SELECT * FROM eval_outcomes WHERE tick_epoch = ? AND horizon = '60m'",
                    (tick,),
                ).fetchone()
            finally:
                conn.close()
            assert row is not None
            self.assertEqual(row["abshodeh_status"], "SETTLED")
            self.assertEqual(row["matched_abshodeh_bar_epoch"], target)
            self.assertAlmostEqual(
                float(row["actual_abshodeh_toman"]), ABSHODEH * 1.003, places=4
            )
