"""V2 pod-bus tests: specialists, meta-router, bug fixes, causality, replay.

Fast, synthetic, and fully isolated from production/shadow stores::

    /srv/trading-bot/market-data/bubble-lab-venv/bin/python \
        -m unittest tests/test_pod_orchestrator_v2.py -v
"""

from __future__ import annotations

import dataclasses
import json
from pathlib import Path
import pickle
import sqlite3
import tempfile
from typing import Mapping
import unittest

import numpy as np

from core.market_intelligence.pod_orchestrator import central_meta_v2 as meta
from core.market_intelligence.pod_orchestrator import contracts as pc
from core.market_intelligence.pod_orchestrator import pods as podmod
from core.market_intelligence.pod_orchestrator import replay_10d as replay
from core.market_intelligence.pod_orchestrator import specialists_v2 as sv
from core.market_intelligence.pod_orchestrator.central_layer1 import (
    _consensus_direction,
    synthesize_central_layer1,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
ORCH_DIR = REPO_ROOT / "core" / "market_intelligence" / "pod_orchestrator"
SCRIPT_PATH = REPO_ROOT / "scripts" / "run_pod_orchestrator.py"
FORBIDDEN_TOKEN = "".join(["life", "time", "_", "sec", "onds"])

TICK = 1_796_000_100
ORIGIN_TOMAN = 100_000_000.0
HORIZONS = ("30m", "60m", "240m")


# ---------------------------------------------------------------------------
# Synthetic fixtures
# ---------------------------------------------------------------------------


def _offers_frame(tick: int, n: int = 90, *, after: int = 0, wild: bool = False):
    import pandas as pd

    rows = []
    for index in range(n + after):
        if index < n:
            occurred = int(tick) - 300 * (n - index)
        else:
            occurred = int(tick) + 300 * (index - n + 1)
        price = ORIGIN_TOMAN + (index % 7) * 100_000.0
        if wild and index >= n:
            price = ORIGIN_TOMAN * 1.4
        rows.append(
            {
                "occurred_epoch": float(occurred),
                "available_epoch": float(occurred),
                "persisted_epoch": float(occurred),
                "source_sequence": int(index),
                "trade_form": "PAPER_NORMAL" if index % 3 else "PHYSICAL",
                "settlement": "TOMORROW",
                "side": "BUY" if index % 3 else "SELL",
                "raw_price_toman": float(price),
                "quantity": float(1 + index % 4),
                "is_ml_spot_eligible": bool(index % 3),
                "is_conditional": bool(index % 11 == 0),
                "quality_state": "REJECTED" if index % 29 == 0 else "ELIGIBLE",
            }
        )
    return pd.DataFrame(rows)


def _write_offers(path: Path, tick: int, **kwargs) -> None:
    _offers_frame(tick, **kwargs).to_parquet(path, index=False)


def _shadow_ledger(path: Path, tick: int, arms: dict[str, float]) -> None:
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
    bar_end = int(tick) - 300
    for horizon, minutes in (("30m", 30), ("60m", 60), ("240m", 240)):
        for model, change in arms.items():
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
                    0.0,
                    "NEUTRAL",
                    ORIGIN_TOMAN,
                    ORIGIN_TOMAN,
                    float(change),
                    float(change),
                    10.0,
                    0.4,
                    0.2,
                    0.25,
                    0.15,
                    0.05,
                    0.02,
                    "POSITIVE" if change > 0 else "NEGATIVE",
                    "[]",
                ),
            )
    connection.commit()
    connection.close()


def _ohlcv_db(path: Path, series: dict[str, list[tuple[int, float]]]) -> None:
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
    for code, bars in series.items():
        for bar_epoch, close in bars:
            connection.execute(
                "INSERT INTO rollup_bars VALUES "
                "('5m', ?, ?, ?, ?, ?, ?, 10, 5, 3, 2)",
                (
                    code,
                    int(bar_epoch),
                    float(close),
                    float(close),
                    float(close),
                    float(close),
                ),
            )
    connection.commit()
    connection.close()



def _trend_bars(
    tick: int, n: int = 600, *, start: float = 3_600.0, drift: float = 0.0
) -> list[tuple[int, float]]:
    """Bars keyed by *bucket start* (the reader shifts them by +300s)."""

    out: list[tuple[int, float]] = []
    price = float(start)
    first = int(tick) - 300 * (n + 1)
    for index in range(n):
        price = price * (1.0 + drift)
        out.append((first + 300 * index, price))
    return out


def _ta_snapshot(path: Path, tick: int) -> None:
    payload = {
        "bundle_id": "unit-test-ta",
        "generated_at_epoch": int(tick) - 300,
        "assets": {
            "XAUUSD|15m": {
                "asset": "XAUUSD",
                "timeframe": "15m",
                "timestamp": int(tick) - 900,
                "latest_close": 3_700.0,
                "regime": "RANGE_COMPRESSED",
                "regime_fa": "رنج فشرده",
                "rsi_14": 51.5,
                "last_bos": -1.0,
                "last_choch": 1.0,
                "trend_state": 1,
                "tri_asset_alignment_score": 44.0,
                "support_zones": [],
                "resistance_zones": [],
                "forecasts": {
                    "H4": {"ret_p50_bps": 0.0, "ret_p10_bps": -20.0, "ret_p90_bps": 30.0},
                    "H16": {"ret_p50_bps": 0.0, "ret_p10_bps": -40.0, "ret_p90_bps": 26.0},
                },
            },
            "XAUUSD|1h": {
                "asset": "XAUUSD",
                "timeframe": "1h",
                "latest_close": 3_700.0,
                "regime": "BULL_CALM",
            },
            "HERAT_PAPER_TOMORROW|15m": {
                "asset": "HERAT_PAPER_TOMORROW",
                "timeframe": "15m",
                "timestamp": int(tick) - 900,
                "latest_close": 300_000.0,
                "regime": "RANGE_COMPRESSED",
                "forecasts": {"H4": {"ret_p50_bps": 4.0}, "H16": {"ret_p50_bps": -6.0}},
            },
        },
        "joint_latest": [],
    }
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")


def _synthetic_bars(start_epoch: int, n: int, *, drift: float = 0.0) -> sv.AssetBars:
    epochs = start_epoch + 300 * np.arange(n, dtype=np.int64)
    close = 1e8 * np.exp(np.cumsum(np.full(n, drift) + 1e-4 * np.sin(np.arange(n))))
    return sv.AssetBars(
        asset="SYNTH",
        timeframe="5m",
        bar_epoch=epochs,
        open=close.copy(),
        high=close * 1.0005,
        low=close * 0.9995,
        close=close,
        tick_count=np.full(n, 10.0),
        trade_count=np.full(n, 5.0),
        buy_count=np.full(n, 3.0),
        sell_count=np.full(n, 2.0),
    )


def _signal(pod: str, horizon: str, bps: float, *, evidence: dict | None = None) -> pc.PodSignal:
    return pc.PodSignal(
        tick_epoch=TICK,
        pod_name=pod,
        horizon=horizon,
        status="OK",
        direction=pc.direction_from_bps(bps),
        strength=min(abs(bps) / 25.0, 1.0),
        confidence=0.5,
        pred_bps=bps,
        pred_toman=ORIGIN_TOMAN * np.expm1(bps / 10_000.0),
        p10_bps=bps - 6.0,
        p50_bps=bps,
        p90_bps=bps + 6.0,
        regime="CALM_RANGE",
        source_bar_epoch=TICK - 300,
        freshness_sec=300,
        latency_ms=1.0,
        evidence=dict(evidence or {}),
    )


def _healthy(pod: str) -> pc.PodHealth:
    return pc.PodHealth(
        pod_name=pod, status="OK", last_tick_epoch=TICK, last_ok_epoch=TICK
    )


class _FixedBpsModel:
    """Picklable stand-in for a trained booster: always predicts one bps value."""

    def __init__(self, pred_bps: float) -> None:
        self.pred_bps = float(pred_bps)

    def predict(self, X) -> np.ndarray:
        matrix = np.asarray(X)
        rows = int(matrix.shape[0]) if matrix.ndim else 1
        return np.full(rows, self.pred_bps, dtype=np.float64)


def _mtf_ohlcv_db(path: Path, tick: int) -> None:
    """Synthetic OHLCV store: Herat 5m series plus the 15m/1h/4h MTF frames."""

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

    def _insert(
        timeframe: str, series: str, step: int, n: int, close: float, drift: float
    ) -> None:
        first = int(tick) - step * (n + 1)
        for index in range(n):
            price = close * (1.0 + drift) ** index
            connection.execute(
                "INSERT INTO rollup_bars VALUES (?, ?, ?, ?, ?, ?, ?, 10, 5, 3, 2)",
                (timeframe, series, first + step * index, price, price, price, price),
            )

    for series, close, drift in (
        ("HERAT_PAPER_TOMORROW", 300_000.0, 1e-5),
        ("HERAT_CASH", 299_000.0, 1e-5),
        ("HERAT_PAPER_TODAY", 299_500.0, 1e-5),
        ("HERAT_TRADES", 300_100.0, 1e-5),
        ("USDT_IRT", 60_000.0, 0.0),
        ("XAUUSD", 3_700.0, 1e-5),
        ("ABSHODEH_PAPER_TOMORROW", ORIGIN_TOMAN, 0.0),
    ):
        _insert("5m", series, 300, 600, close, drift)
    for timeframe, step in (("15m", 900), ("1h", 3_600), ("4h", 14_400)):
        _insert(timeframe, "HERAT_PAPER_TOMORROW", step, 400, 300_000.0, 1e-5)
    connection.commit()
    connection.close()


def _herat_bundle(pred_bps: float, band: dict[str, float], *, convention: str | None) -> dict:
    """Minimal Herat V2 bundle (flat model + residual band) for sign tests."""

    bundle: dict = {
        "schema_version": "herat_v2_live_bundle_v1",
        "horizons": list(HORIZONS),
        "feature_names": [],
        "models": {horizon: _FixedBpsModel(pred_bps) for horizon in HORIZONS},
        "shrinkage": {
            horizon: {"intraday": 1.0, "overnight": 1.0} for horizon in HORIZONS
        },
        "residuals": {horizon: dict(band) for horizon in HORIZONS},
        "pattern_scales": {},
        "fit_flag_rows": np.arange(0, 40, dtype=np.int64),
    }
    if convention is not None:
        bundle["residual_convention"] = convention
    return bundle


def _market_ctx(**overrides) -> dict:
    ctx = {
        "origin_abshodeh_toman": ORIGIN_TOMAN,
        "origin_parity_toman": ORIGIN_TOMAN,
        "anchor_price_toman": ORIGIN_TOMAN,
        "start_bubble_bps": 0.0,
        "origin_herat_toman": 300_000.0,
        "origin_xauusd": 3_700.0,
        "support_price_toman": ORIGIN_TOMAN * 0.995,
        "resistance_price_toman": ORIGIN_TOMAN * 1.005,
    }
    ctx.update(overrides)
    return ctx



class V2ContractsTests(unittest.TestCase):
    def test_schema_is_v2(self) -> None:
        self.assertEqual(pc.SCHEMA_VERSION, "pod_bus_v2")

    def test_market_closed_status_and_session_helpers(self) -> None:
        from datetime import datetime, timedelta, timezone

        self.assertIn("MARKET_CLOSED", pc.SIGNAL_STATUSES)
        self.assertEqual(
            pc.SIGNAL_STATUSES,
            ("OK", "MARKET_CLOSED", "STALE", "DEGRADED", "OFFLINE", "RESERVED"),
        )
        # Fixed +03:30 Tehran offset keeps contracts.py pure stdlib.
        self.assertEqual(pc.TEHRAN_TZ.utcoffset(None), timedelta(hours=3, minutes=30))

        def tehran_epoch(day: int, hour: int, minute: int = 0) -> int:
            return int(
                datetime(
                    2026, 12, day, hour, minute, tzinfo=pc.TEHRAN_TZ
                ).timestamp()
            )

        # 2026-12-09 is a Wednesday, 12-10 Thursday, 12-11 Friday, 12-13 Sunday.
        self.assertEqual(datetime(2026, 12, 9).weekday(), 2)

        # Tehran Abshodeh: [09:00, 22:00) and open all seven days.
        self.assertFalse(pc.is_tehran_abshodeh_open(tehran_epoch(9, 8, 59)))
        self.assertTrue(pc.is_tehran_abshodeh_open(tehran_epoch(9, 9, 0)))
        self.assertTrue(pc.is_tehran_abshodeh_open(tehran_epoch(9, 21, 59)))
        self.assertFalse(pc.is_tehran_abshodeh_open(tehran_epoch(9, 22, 0)))
        self.assertFalse(pc.is_tehran_abshodeh_open(tehran_epoch(12, 3, 0)))
        self.assertTrue(pc.is_tehran_abshodeh_open(tehran_epoch(12, 12, 0)))

        # Herat: 08:30-21:00, Thursday from 17:30, Friday from 13:00.
        self.assertFalse(pc.is_herat_market_open(tehran_epoch(9, 8, 29)))
        self.assertTrue(pc.is_herat_market_open(tehran_epoch(9, 8, 30)))
        self.assertTrue(pc.is_herat_market_open(tehran_epoch(9, 20, 59)))
        self.assertFalse(pc.is_herat_market_open(tehran_epoch(9, 21, 0)))
        self.assertTrue(pc.is_herat_market_open(tehran_epoch(10, 17, 29)))
        self.assertFalse(pc.is_herat_market_open(tehran_epoch(10, 17, 30)))
        self.assertTrue(pc.is_herat_market_open(tehran_epoch(11, 12, 59)))
        self.assertFalse(pc.is_herat_market_open(tehran_epoch(11, 13, 0)))

        # Global XAU: closed Fri >= 22:00 UTC through Sun < 22:00 UTC.
        def utc_epoch(day: int, hour: int, minute: int = 0) -> int:
            return int(datetime(2026, 12, day, hour, minute, tzinfo=timezone.utc).timestamp())

        self.assertTrue(pc.is_global_xau_market_open(utc_epoch(11, 21, 59)))
        self.assertFalse(pc.is_global_xau_market_open(utc_epoch(11, 22, 0)))
        self.assertFalse(pc.is_global_xau_market_open(utc_epoch(12, 12, 0)))
        self.assertFalse(pc.is_global_xau_market_open(utc_epoch(13, 21, 59)))
        self.assertTrue(pc.is_global_xau_market_open(utc_epoch(13, 22, 0)))

        # classify_freshness_status: fresh wins, closed venue masks staleness.
        self.assertEqual(
            pc.classify_freshness_status(60, tick_epoch=tehran_epoch(9, 23, 0), market="TEHRAN"),
            "OK",
        )
        self.assertEqual(
            pc.classify_freshness_status(3_600, tick_epoch=tehran_epoch(9, 23, 0), market="TEHRAN"),
            "MARKET_CLOSED",
        )
        self.assertEqual(
            pc.classify_freshness_status(3_600, tick_epoch=tehran_epoch(9, 12, 0), market="TEHRAN"),
            "STALE",
        )
        self.assertEqual(
            pc.classify_freshness_status(3_600, tick_epoch=tehran_epoch(9, 22, 0), market="HERAT"),
            "MARKET_CLOSED",
        )
        self.assertEqual(
            pc.classify_freshness_status(3_600, tick_epoch=tehran_epoch(9, 12, 0), market="HERAT"),
            "STALE",
        )
        self.assertEqual(
            pc.classify_freshness_status(
                3_600, tick_epoch=utc_epoch(12, 12, 0), market="GLOBAL_XAU"
            ),
            "MARKET_CLOSED",
        )
        self.assertEqual(
            pc.classify_freshness_status(
                3_600, tick_epoch=utc_epoch(9, 12, 0), market="GLOBAL_XAU"
            ),
            "STALE",
        )
        self.assertEqual(
            pc.classify_freshness_status(
                3_600,
                tick_epoch=tehran_epoch(9, 23, 0),
                market="UNKNOWN_VENUE",
                stale_after_sec=900,
            ),
            "STALE",
        )

    def test_price_anchor_morning_warmup_grace(self) -> None:
        """Fix 3: a prior-night bar at 09:10 must not read as STALE."""
        from datetime import datetime

        def tehran_epoch(day: int, hour: int, minute: int = 0) -> int:
            return int(
                datetime(2026, 12, day, hour, minute, tzinfo=pc.TEHRAN_TZ).timestamp()
            )

        prior_bar = tehran_epoch(8, 21, 30)
        stale_after = 1_800

        # 09:10 Tehran in both the 60m (1800s) and 240m (4500s) grace windows.
        tick_0910 = tehran_epoch(9, 9, 10)
        self.assertGreater(tick_0910 - prior_bar, stale_after)
        for grace in (1_800, 4_500):
            self.assertEqual(
                pc.classify_freshness_status(
                    tick_0910 - prior_bar,
                    tick_epoch=tick_0910,
                    market="TEHRAN",
                    stale_after_sec=stale_after,
                    source_bar_epoch=prior_bar,
                    warmup_grace_sec=grace,
                ),
                "MARKET_CLOSED",
            )

        # 09:40 Tehran: the 60m grace (1800s) is over, the 240m grace (4500s) not.
        tick_0940 = tehran_epoch(9, 9, 40)
        self.assertEqual(
            pc.classify_freshness_status(
                tick_0940 - prior_bar,
                tick_epoch=tick_0940,
                market="TEHRAN",
                stale_after_sec=stale_after,
                source_bar_epoch=prior_bar,
                warmup_grace_sec=1_800,
            ),
            "STALE",
        )
        self.assertEqual(
            pc.classify_freshness_status(
                tick_0940 - prior_bar,
                tick_epoch=tick_0940,
                market="TEHRAN",
                stale_after_sec=stale_after,
                source_bar_epoch=prior_bar,
                warmup_grace_sec=4_500,
            ),
            "MARKET_CLOSED",
        )

        # 10:20 Tehran: both warm-up windows are over.
        tick_1020 = tehran_epoch(9, 10, 20)
        for grace in (1_800, 4_500):
            self.assertEqual(
                pc.classify_freshness_status(
                    tick_1020 - prior_bar,
                    tick_epoch=tick_1020,
                    market="TEHRAN",
                    stale_after_sec=stale_after,
                    source_bar_epoch=prior_bar,
                    warmup_grace_sec=grace,
                ),
                "STALE",
            )

        # No source bar / no grace keeps the legacy behaviour verbatim, and an
        # intraday bar that never crossed the overnight gap is never graced.
        self.assertEqual(
            pc.classify_freshness_status(
                tick_0910 - prior_bar,
                tick_epoch=tick_0910,
                market="TEHRAN",
                stale_after_sec=stale_after,
                warmup_grace_sec=4_500,
            ),
            "STALE",
        )
        self.assertEqual(
            pc.classify_freshness_status(
                tick_0940 - tehran_epoch(9, 9, 0),
                tick_epoch=tick_0940,
                market="TEHRAN",
                stale_after_sec=stale_after,
                source_bar_epoch=tehran_epoch(9, 9, 0),
                warmup_grace_sec=4_500,
            ),
            "STALE",
        )

    def test_core_pods_are_the_eight_v2_specialists(self) -> None:
        self.assertEqual(
            pc.CORE_POD_NAMES,
            (
                "market_regime_pod",
                "offer_microstructure_pod",
                "regime_time_pod",
                "cross_asset_leadlag_pod",
                "bubble_pod",
                "herat_pod",
                "structure_global_pod",
                "price_anchor_pod",
            ),
        )
        self.assertEqual(pc.RESERVED_POD_NAMES, ("xau_cloud_news_pod",))
        self.assertNotIn("orderflow_rent_pod", pc.CORE_POD_NAMES)

    def test_market_regimes_and_persian_labels(self) -> None:
        self.assertEqual(
            pc.MARKET_REGIMES,
            (
                "TREND_UP_HIGH_VOL",
                "TREND_DOWN_HIGH_VOL",
                "CALM_RANGE",
                "SHOCK_DIVERGENCE",
            ),
        )
        for code, label in (
            ("TREND_UP_HIGH_VOL", "روند صعودی پرنوسان"),
            ("TREND_DOWN_HIGH_VOL", "روند نزولی پرنوسان"),
            ("CALM_RANGE", "بازار آرام و کم‌نوسان"),
            ("SHOCK_DIVERGENCE", "شوک نوسانی یا کشیدگی حباب"),
        ):
            self.assertEqual(pc.MARKET_REGIME_LABELS_FA[code], label)

    def test_pod_metadata_covers_all_nine_pods(self) -> None:
        names = set(pc.CORE_POD_NAMES) | set(pc.RESERVED_POD_NAMES)
        self.assertEqual(set(pc.POD_METADATA_FA), names)
        for pod in names:
            self.assertTrue(pc.POD_METADATA_FA[pod]["label_fa"])
            self.assertTrue(pc.POD_METADATA_FA[pod]["role_fa"])
            self.assertEqual(pc.pod_label_fa(pod), pc.POD_METADATA_FA[pod]["label_fa"])

    def test_v2_bundle_paths(self) -> None:
        for path, name in (
            (pc.DEFAULT_REGIME_BUNDLE, "market_regime_v2_bundle.pkl"),
            (pc.DEFAULT_OFFER_MICRO_BUNDLE, "offer_microstructure_v2_bundle.pkl"),
            (pc.DEFAULT_REGIME_TIME_BUNDLE, "regime_time_v2_bundle.pkl"),
            (pc.DEFAULT_LEADLAG_BUNDLE, "cross_asset_leadlag_v2_bundle.pkl"),
            (pc.DEFAULT_CENTRAL_META_BUNDLE, "central_meta_v2_bundle.pkl"),
        ):
            self.assertEqual(path.parent, pc.DEFAULT_POD_OUTPUT_DIR)
            self.assertEqual(path.name, name)

    def test_pack_optional_v2_fields_are_backward_compatible(self) -> None:
        legacy = {
            "horizon": "60m",
            "minutes": 60,
            "tick_epoch": TICK,
            "target_epoch": TICK + 3_600,
            "scenarios": [],
        }
        pack = pc.HorizonScenarioPack.from_dict(legacy)
        self.assertEqual(pack.market_regime, "CALM_RANGE")
        self.assertEqual(pack.market_regime_fa, "")
        self.assertEqual(pack.meta_model_version, "layer1_v1")
        self.assertEqual(pack.learned_pod_weights, {})
        payload = pack.to_dict()
        self.assertIn("market_regime", payload)
        self.assertIn("learned_pod_weights", payload)
        round_trip = pc.HorizonScenarioPack.from_dict(payload)
        self.assertEqual(
            round_trip.to_dict()["meta_model_version"], "layer1_v1"
        )

    def test_feature_contracts_are_pure_offer_only(self) -> None:
        self.assertEqual(len(sv.PURE_OFFER_BASE_COLUMNS), 84)
        self.assertEqual(sv.PURE_OFFER_BASE_COLUMNS[-1], "spread_phys_tdy_vs_spot_bps")
        self.assertNotIn("bubble_vs_spot_bps", sv.PURE_OFFER_BASE_COLUMNS)
        for forbidden in (
            "tehran_hour",
            "tehran_weekday",
            "jalali_day",
            "jalali_month",
            "crosses_overnight",
            "bubble_z_288",
        ):
            self.assertNotIn(forbidden, sv.PURE_OFFER_BASE_COLUMNS)
            self.assertNotIn(forbidden, sv.OFFER_RELATIONAL_FEATURE_NAMES)

    def test_zero_forbidden_token_everywhere(self) -> None:
        targets = sorted(ORCH_DIR.glob("*.py")) + [SCRIPT_PATH]
        self.assertTrue(targets)
        offenders: list[str] = []
        for path in targets:
            if FORBIDDEN_TOKEN in path.read_text(encoding="utf-8"):
                offenders.append(str(path))
        self.assertEqual(offenders, [], f"forbidden token found in {offenders}")

    def test_phase2_modules_exist(self) -> None:
        for name in (
            "specialists_v2.py",
            "central_meta_v2.py",
            "contracts.py",
            "pods.py",
            "central_layer1.py",
            "replay_10d.py",
        ):
            self.assertTrue((ORCH_DIR / name).exists(), name)



class StrictCausalityTests(unittest.TestCase):
    """Suffix-perturbation tests with ``atol=0, rtol=0`` (exact equality)."""

    def test_regime_features_are_suffix_invariant(self) -> None:
        rng = np.random.default_rng(7)
        n = 420
        close = 1e8 * np.exp(np.cumsum(rng.normal(0, 4e-4, n)))
        bubble = rng.normal(0, 25, n)
        base = sv.compute_regime_features(close, bubble)
        cut = 300
        close_mod = close.copy()
        bubble_mod = bubble.copy()
        close_mod[cut:] *= np.linspace(0.9, 1.1, n - cut)
        bubble_mod[cut:] += 400.0
        perturbed = sv.compute_regime_features(close_mod, bubble_mod)
        for name, values in base.items():
            np.testing.assert_allclose(
                values[:cut], perturbed[name][:cut], atol=0.0, rtol=0.0
            )

    def test_offer_relational_features_are_suffix_invariant(self) -> None:
        rng = np.random.default_rng(11)
        rows, length = 6, 64
        cont = rng.normal(0, 0.4, (rows, length, 14)).astype(np.float32)
        valid = np.ones((rows, length), dtype=bool)
        side = np.tile(np.where(np.arange(length) % 2, 2, 1), (rows, 1))
        qty = np.full((rows, length), 2)
        cond = np.full((rows, length), 1)
        ending = np.tile(np.arange(length) % 10, (rows, 1))
        names, base = sv.extract_offer_relational_features_from_tensor(
            cont, valid, side, qty, cond, ending
        )
        cont_mod = cont.copy()
        cont_mod[:, -20:, :] *= 5.0
        cont_mod[:, -20:, sv.SEQ_CH_REL_PRICE] += 3.0
        side_mod = side.copy()
        side_mod[:, -20:] = 1
        names_mod, perturbed = sv.extract_offer_relational_features_from_tensor(
            cont_mod, valid, side_mod, qty, cond, ending
        )
        self.assertEqual(names, names_mod)
        self.assertEqual(len(names), len(sv.OFFER_RELATIONAL_FEATURE_NAMES))
        # Masking the perturbed suffix must restore bit-identical features.
        query_valid = valid.copy()
        query_valid[:, -20:] = False
        _names_a, left = sv.extract_offer_relational_features_from_tensor(
            cont, query_valid, side, qty, cond, ending
        )
        _names_b, right = sv.extract_offer_relational_features_from_tensor(
            cont_mod, query_valid, side_mod, qty, cond, ending
        )
        np.testing.assert_allclose(left, right, atol=0.0, rtol=0.0)
        self.assertFalse(np.allclose(base, perturbed))

    def test_live_offer_stream_masks_any_later_offer(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            clean = tmp_path / "clean.parquet"
            dirty = tmp_path / "dirty.parquet"
            _write_offers(clean, TICK)
            _write_offers(dirty, TICK, after=6, wild=True)
            query = np.asarray([TICK - 900, TICK - 600], dtype=np.int64)
            stream_clean = sv.build_live_offer_stream_for_tick(clean, TICK)
            stream_dirty = sv.build_live_offer_stream_for_tick(dirty, TICK)
            names_a, matrix_a = sv.build_offer_feature_matrix(stream_clean, query)
            names_b, matrix_b = sv.build_offer_feature_matrix(stream_dirty, query)
            self.assertEqual(names_a, names_b)
            np.testing.assert_allclose(matrix_a, matrix_b, atol=0.0, rtol=0.0)
            late_query = np.asarray([TICK], dtype=np.int64)
            _names_c, late_clean = sv.build_offer_feature_matrix(
                stream_clean, late_query
            )
            _names_d, late_dirty = sv.build_offer_feature_matrix(
                stream_dirty, late_query
            )
            np.testing.assert_allclose(late_clean, late_dirty, atol=0.0, rtol=0.0)


    def test_leadlag_features_are_suffix_invariant(self) -> None:
        start = TICK - 300 * 400
        bars = {
            asset: _synthetic_bars(start, 400, drift=1e-5 * (index + 1))
            for index, asset in enumerate(sv.LEADLAG_ASSETS)
        }
        query = np.asarray([start + 300 * 200], dtype=np.int64)
        names_a, matrix_a = sv.compute_leadlag_features(bars, query)
        perturbed: dict[str, sv.AssetBars] = {}
        for index, asset in enumerate(sv.LEADLAG_ASSETS):
            value = _synthetic_bars(start, 400, drift=1e-5 * (index + 1))
            close = np.asarray(value.close, dtype=np.float64).copy()
            close[260:] *= 1.25
            perturbed[asset] = sv.AssetBars(
                asset=value.asset,
                timeframe=value.timeframe,
                bar_epoch=np.asarray(value.bar_epoch),
                open=np.asarray(value.open),
                high=np.asarray(value.high),
                low=np.asarray(value.low),
                close=close,
                tick_count=np.asarray(value.tick_count),
                trade_count=np.asarray(value.trade_count),
                buy_count=np.asarray(value.buy_count),
                sell_count=np.asarray(value.sell_count),
            )
        names_b, matrix_b = sv.compute_leadlag_features(perturbed, query)
        self.assertEqual(names_a, names_b)
        np.testing.assert_allclose(matrix_a, matrix_b, atol=0.0, rtol=0.0)

    def test_regime_time_training_ignores_post_split_labels(self) -> None:
        n = 420
        epochs = TICK - 300 * (n + 1) + 300 * np.arange(n, dtype=np.int64)
        rng = np.random.default_rng(3)
        probs = np.eye(4)[rng.integers(0, 4, n)] * 0.7 + 0.075
        context = sv.build_calendar_context(epochs, probs)
        target = rng.normal(0, 15, n)
        fit_rows = np.arange(0, 240, dtype=np.int64)
        val_rows = np.arange(240, 300, dtype=np.int64)
        bundle_a = sv.train_regime_time_bundle(
            context, {"60m": target}, fit_rows, val_rows, horizons=("60m",)
        )
        perturbed = target.copy()
        perturbed[300:] += 5_000.0
        bundle_b = sv.train_regime_time_bundle(
            context, {"60m": perturbed}, fit_rows, val_rows, horizons=("60m",)
        )
        for epoch in (int(epochs[100]), int(epochs[250]), int(epochs[400])):
            pred_a = sv.predict_regime_time_bundle(
                bundle_a,
                tick_epoch=epoch,
                regime_code="CALM_RANGE",
                regime_probs=np.asarray([0.1, 0.1, 0.7, 0.1]),
            )
            pred_b = sv.predict_regime_time_bundle(
                bundle_b,
                tick_epoch=epoch,
                regime_code="CALM_RANGE",
                regime_probs=np.asarray([0.1, 0.1, 0.7, 0.1]),
            )
            self.assertAlmostEqual(
                pred_a["60m"]["pred_bps"], pred_b["60m"]["pred_bps"], places=9
            )



class BugFixTests(unittest.TestCase):
    def test_bubble_pod_ignores_unvalidated_diagnostic_arms(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ledger = Path(tmp) / "shadow.sqlite3"
            _shadow_ledger(
                ledger,
                TICK,
                {
                    "regime_ensemble_v2": 10.0,
                    "lgbm_spreads_plus_patterns": 10.0,
                    "lgbm_quote_spreads": 10.0,
                    "granite_ttm_finetuned": 900.0,
                    "past_state": -900.0,
                },
            )
            signals, health = podmod.run_bubble_pod(TICK, shadow_ledger_path=ledger)
            self.assertEqual(health.status, "OK")
            for signal in signals:
                self.assertAlmostEqual(signal.pred_bps, 10.0, places=6)
                evidence = signal.evidence
                self.assertEqual(evidence["fusion_source"], "validated_arms")
                self.assertEqual(
                    set(evidence["diagnostic_arms_bps"]),
                    {"granite_ttm_finetuned", "past_state"},
                )
                for weight in evidence["diagnostic_weights"].values():
                    self.assertEqual(weight, 0.0)
                self.assertAlmostEqual(
                    sum(evidence["validated_weights"].values()), 1.0, places=6
                )
            self.assertEqual(
                podmod.VALIDATED_BUBBLE_WEIGHTS,
                {
                    "regime_ensemble_v2": 0.55,
                    "lgbm_spreads_plus_patterns": 0.30,
                    "lgbm_quote_spreads": 0.15,
                },
            )

    def test_structure_global_pod_does_not_extrapolate_drift(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            snapshot = tmp_path / "ta_shadow_latest_snapshot.json"
            _ta_snapshot(snapshot, TICK)
            db = tmp_path / "ohlcv.sqlite3"
            _ohlcv_db(
                db,
                {
                    "XAUUSD": _trend_bars(TICK, 400, start=3_000.0, drift=4e-4),
                    "USDT_IRT": _trend_bars(TICK, 400, start=60_000.0, drift=4e-4),
                    "ABSHODEH_PAPER_TOMORROW": _trend_bars(
                        TICK, 400, start=ORIGIN_TOMAN
                    ),
                    "HERAT_PAPER_TOMORROW": _trend_bars(TICK, 400, start=300_000.0),
                },
            )
            signals, health = podmod.run_structure_global_pod(
                TICK, ta_snapshot_path=snapshot, ohlcv_db_path=db
            )
            self.assertIn(health.status, ("OK", "STALE"))
            self.assertEqual(len(signals), 3)
            for signal in signals:
                self.assertAlmostEqual(signal.pred_bps, 0.0, places=9)
                self.assertNotIn("global_drift_bps", signal.evidence)
                self.assertIn("parity_drift_bps", signal.evidence)
                self.assertTrue(signal.evidence["cross_asset_drift_moved"])

    def test_legacy_orderflow_pod_has_no_uncalibrated_tilt(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            ledger = tmp_path / "shadow.sqlite3"
            _shadow_ledger(ledger, TICK, {"offer_seq_hybrid": 12.0})
            parquet = tmp_path / "offers.parquet"
            _write_offers(parquet, TICK)
            signals, health = podmod.run_orderflow_rent_pod(
                TICK, shadow_ledger_path=ledger, offers_parquet_path=parquet
            )
            self.assertEqual(health.status, "OK")
            for signal in signals:
                self.assertAlmostEqual(signal.pred_bps, 12.0, places=6)
                self.assertNotIn("live_tilt_bps", signal.evidence)
                self.assertTrue(signal.evidence["legacy_v1_pod"])
                self.assertTrue(signal.evidence["diagnostic_tilt_removed"])

    def test_consensus_direction_incorporates_price_anchor(self) -> None:
        self.assertEqual(_consensus_direction(0.0, 0.0), "RANGE")
        self.assertEqual(_consensus_direction(0.0, 0.0, 40.0), "UP")
        self.assertEqual(_consensus_direction(0.0, 0.0, -40.0), "DOWN")
        self.assertEqual(_consensus_direction(30.0, -30.0, 40.0), "UP")
        self.assertEqual(_consensus_direction(-30.0, 30.0, -40.0), "DOWN")

    def test_anchor_only_pack_reports_anchor_direction(self) -> None:
        signals = [_signal("price_anchor_pod", "60m", 40.0)]
        health = [_healthy("price_anchor_pod")]
        result = synthesize_central_layer1(
            TICK, signals, health, market_ctx=_market_ctx()
        )
        pack = next(item for item in result["packs"] if item.horizon == "60m")
        self.assertEqual(pack.consensus_direction, "UP")


    def test_herat_replay_lookup_is_causal_asof_not_exact(self) -> None:
        import pandas as pd

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "herat.parquet"
            rows = []
            base = TICK - 900
            for horizon in replay.REPLAY_HORIZONS:
                for offset, value in ((0, 4.0), (300, 6.0), (600, 8.0)):
                    rows.append(
                        {
                            "horizon": horizon,
                            "epoch": base + offset,
                            "model": "herat_patterns_plus_ta_v2_lgbm",
                            "pred_bps": value,
                            "pred_price": 300_000.0,
                        }
                    )
            pd.DataFrame(rows).to_parquet(path, index=False)
            index = replay.HeratAsOfIndex(path)
            value, status, staleness = index.lookup(
                TICK, "60m", "herat_patterns_plus_ta_v2_lgbm"
            )
            self.assertEqual(status, "OK")
            self.assertAlmostEqual(value, 8.0)
            self.assertEqual(staleness, TICK - (base + 600))
            # 5m-shifted epochs (the exact-match bug) still resolve causally.
            value2, status2, _ = index.lookup(
                TICK - 450, "60m", "herat_patterns_plus_ta_v2_lgbm"
            )
            self.assertEqual(status2, "OK")
            self.assertAlmostEqual(value2, 6.0)
            stale_value, stale_status, stale_age = index.lookup(
                TICK + 6 * 3_600, "60m", "herat_patterns_plus_ta_v2_lgbm"
            )
            self.assertEqual(stale_status, "STALE")
            self.assertAlmostEqual(stale_value, 8.0)
            self.assertGreater(stale_age, replay.HERAT_MAX_STALENESS_SECONDS)
            _, degraded, _ = index.lookup(base - 600, "60m", "herat_chronos2_gpu")
            self.assertEqual(degraded, "DEGRADED")
            blend, blend_status, _ = index.blend(TICK, "240m")
            self.assertEqual(blend_status, "OK")
            self.assertAlmostEqual(blend, 8.0)



class SpecialistPodTests(unittest.TestCase):
    def test_eb_shrinkage_is_strong_on_small_samples(self) -> None:
        n = 320
        epochs = TICK - 300 * (n + 1) + 300 * np.arange(n, dtype=np.int64)
        probs = np.tile(np.asarray([0.05, 0.05, 0.85, 0.05]), (n, 1))
        context = sv.build_calendar_context(epochs, probs)
        target = np.zeros(n, dtype=np.float64)
        target[np.arange(0, 2, dtype=np.int64)] = 400.0
        small = sv.fit_regime_time_eb_tables(
            context, target, np.arange(0, 40, dtype=np.int64)
        )
        key = next(key for key in small["level2_session"] if key.startswith("CALM_RANGE|"))
        self.assertLess(abs(small["level2_session"][key]["mean"]), 60.0)

        many_target = np.full(n, 400.0)
        many = sv.fit_regime_time_eb_tables(
            context, many_target, np.arange(0, 300, dtype=np.int64)
        )
        cell_many = many["level2_session"][key]
        self.assertGreater(cell_many["mean"], 250.0)
        self.assertGreater(cell_many["count"], small["level2_session"][key]["count"])

    def test_eb_intraday_tables_ignore_overnight_spikes(self) -> None:
        n = 320
        epochs = TICK - 300 * (n + 1) + 300 * np.arange(n, dtype=np.int64)
        probs = np.tile(np.asarray([0.05, 0.05, 0.85, 0.05]), (n, 1))
        context = sv.build_calendar_context(epochs, probs)
        rows = np.arange(0, n, dtype=np.int64)
        night = (np.arange(n) % 5) == 0
        target_base = np.full(n, 2.0, dtype=np.float64)
        target_spike = np.where(night, 1_500.0, 2.0)
        eb_base = sv.fit_regime_time_eb_tables(
            context, target_base, rows, crosses_overnight=night
        )
        eb_spike = sv.fit_regime_time_eb_tables(
            context, target_spike, rows, crosses_overnight=night
        )
        self.assertAlmostEqual(
            eb_base["global_mean"], eb_spike["global_mean"], places=6
        )
        self.assertEqual(eb_base["level1_session"], eb_spike["level1_session"])
        self.assertEqual(eb_base["level1_weekday"], eb_spike["level1_weekday"])
        self.assertGreater(
            eb_spike["level1_overnight"]["overnight"],
            eb_base["level1_overnight"]["overnight"] + 100.0,
        )

    def test_specialists_fail_open_without_bundles(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            cases = (
                ("market_regime_pod", podmod.run_market_regime_pod, {}),
                (
                    "offer_microstructure_pod",
                    podmod.run_offer_microstructure_pod,
                    {"offers_parquet_path": tmp_path / "missing.parquet"},
                ),
                (
                    "regime_time_pod",
                    podmod.run_regime_time_pod,
                    {"regime_signals": []},
                ),
                (
                    "cross_asset_leadlag_pod",
                    podmod.run_cross_asset_leadlag_pod,
                    {"ohlcv_db_path": tmp_path / "missing.sqlite3"},
                ),
            )
            for name, runner, kwargs in cases:
                signals, health = runner(
                    TICK, bundle_path=tmp_path / "missing_bundle.pkl", **kwargs
                )
                self.assertEqual(health.pod_name, name)
                self.assertIn(health.status, ("DEGRADED", "OFFLINE"))
                self.assertEqual(len(signals), 3)
                for signal in signals:
                    self.assertEqual(signal.pod_name, name)
                    self.assertEqual(signal.pred_bps, 0.0)

    def test_market_regime_pod_emits_contextual_state(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            db = tmp_path / "ohlcv.sqlite3"
            _ohlcv_db(
                db,
                {
                    "ABSHODEH_PAPER_TOMORROW": _trend_bars(
                        TICK, 900, start=ORIGIN_TOMAN, drift=1e-4
                    )
                },
            )
            signals, health = podmod.run_market_regime_pod(
                TICK,
                ohlcv_db_path=db,
                shadow_ledger_path=tmp_path / "missing.sqlite3",
                bundle_path=tmp_path / "missing.pkl",
            )
            self.assertEqual(len(signals), 3)
            self.assertIn(health.status, ("OK", "DEGRADED", "STALE"))
            for signal in signals:
                self.assertEqual(signal.pred_bps, 0.0)
                self.assertIn(signal.evidence["regime_code"], pc.MARKET_REGIMES)
                self.assertTrue(signal.evidence["regime_fa"])
                probabilities = signal.evidence["probabilities"]
                self.assertAlmostEqual(sum(probabilities.values()), 1.0, places=3)
                self.assertGreaterEqual(signal.evidence["vol_scale"], 0.0)



def _meta_training_inputs(n: int = 720, seed: int = 5):
    rng = np.random.default_rng(seed)
    regime_codes = rng.integers(0, 4, n)
    probs = np.eye(4)[regime_codes] * 0.7 + 0.075
    actual = rng.normal(0, 18, n)
    base: dict[str, np.ndarray] = {}
    for horizon in ("60m", "240m"):
        preds = rng.normal(0, 12, (n, len(meta.META_POD_ORDER)))
        preds[:, 0] = 0.45 * actual + rng.normal(0, 9, n)
        base[horizon] = preds
    return {
        "base_preds": base,
        "regime_probs": probs,
        "regime_codes": regime_codes,
        "vol_scale": rng.uniform(0.5, 2.0, n),
        "crosses_overnight": {h: np.zeros(n, dtype=bool) for h in base},
        "actual_ret_bps": {h: actual for h in base},
    }


def _meta_pack() -> pc.HorizonScenarioPack:
    main = pc.ScenarioItem(
        scenario_id=pc.SCENARIO_IDS[0],
        title_fa="سناریوی اصلی",
        probability=0.5,
        direction="UP",
        target_price_toman=ORIGIN_TOMAN * 1.002,
        p10_price_toman=ORIGIN_TOMAN * 0.998,
        p90_price_toman=ORIGIN_TOMAN * 1.006,
        trigger_fa="تثبیت بالای مقاومت",
        invalidation_fa="بازگشت زیر حمایت",
        rationale_fa="هم‌سویی حباب و دلار",
        support_pods=["bubble_pod"],
    )
    alt = pc.ScenarioItem(
        scenario_id=pc.SCENARIO_IDS[1],
        title_fa="رنج",
        probability=0.3,
        direction="RANGE",
        target_price_toman=ORIGIN_TOMAN,
        p10_price_toman=ORIGIN_TOMAN * 0.995,
        p90_price_toman=ORIGIN_TOMAN * 1.005,
        trigger_fa="کاهش حجم",
        invalidation_fa="شکست محدوده",
        rationale_fa="بازگشت به میانه",
    )
    risk = pc.ScenarioItem(
        scenario_id=pc.SCENARIO_IDS[2],
        title_fa="ریسک",
        probability=0.2,
        direction="DOWN",
        target_price_toman=ORIGIN_TOMAN * 0.994,
        p10_price_toman=ORIGIN_TOMAN * 0.99,
        p90_price_toman=ORIGIN_TOMAN * 0.998,
        trigger_fa="شکست حمایت",
        invalidation_fa="بازگشت سریع",
        rationale_fa="خبر ناگهانی",
    )
    return pc.HorizonScenarioPack(
        horizon="60m",
        minutes=60,
        tick_epoch=TICK,
        target_epoch=TICK + 3_600,
        origin_abshodeh_toman=ORIGIN_TOMAN,
        origin_parity_toman=ORIGIN_TOMAN,
        anchor_price_toman=ORIGIN_TOMAN * 1.002,
        start_bubble_bps=0.0,
        conflict_state="ALIGNED_BULL",
        conflict_score=0.1,
        consensus_direction="UP",
        scenarios=[main, alt, risk],
    )


def _regime_evidence_signal() -> pc.PodSignal:
    return _signal(
        "market_regime_pod",
        "60m",
        0.0,
        evidence={
            "regime_code": "TREND_UP_HIGH_VOL",
            "regime_fa": pc.MARKET_REGIME_LABELS_FA["TREND_UP_HIGH_VOL"],
            "probabilities": {
                "TREND_UP_HIGH_VOL": 0.6,
                "TREND_DOWN_HIGH_VOL": 0.1,
                "CALM_RANGE": 0.2,
                "SHOCK_DIVERGENCE": 0.1,
            },
            "vol_scale": 1.2,
            "contextual_pod": True,
        },
    )


def _meta_signals(horizons=("30m", "60m", "240m")) -> list[pc.PodSignal]:
    pods = (
        ("price_anchor_pod", 14.0),
        ("bubble_pod", 6.0),
        ("offer_microstructure_pod", 9.0),
        ("regime_time_pod", 3.0),
        ("cross_asset_leadlag_pod", -2.0),
        ("herat_pod", 5.0),
        ("structure_global_pod", 1.0),
    )
    return [_regime_evidence_signal()] + [
        _signal(pod, horizon, bps) for horizon in horizons for pod, bps in pods
    ]


class OfferColumnParityTests(unittest.TestCase):
    def test_live_and_offline_offer_columns_match_exactly(self) -> None:
        from core.market_intelligence.offer_rent_time_v2 import (
            build_causal_offer_sequence_tensor,
        )

        with tempfile.TemporaryDirectory() as tmp:
            parquet = Path(tmp) / "offers.parquet"
            _write_offers(parquet, TICK)
            stream = sv.build_live_offer_stream_for_tick(parquet, TICK)
            query = np.asarray([TICK], dtype=np.int64)
            live_names, live_matrix = sv.build_offer_feature_matrix(stream, query)
            tensor = build_causal_offer_sequence_tensor(
                stream, query, seq_len=sv.SEQ_WINDOW
            )
            offline_names, offline_matrix = (
                sv.extract_offer_relational_features_from_tensor(
                    tensor["cont"],
                    tensor["valid"],
                    tensor["ids"]["side"],
                    tensor["ids"]["quantity"],
                    tensor["ids"]["conditional"],
                    tensor["ids"]["coded_ending"],
                )
            )
            self.assertEqual(
                live_names,
                list(sv.PURE_OFFER_BASE_COLUMNS)
                + list(sv.OFFER_RELATIONAL_FEATURE_NAMES),
            )
            self.assertEqual(
                live_names[len(sv.PURE_OFFER_BASE_COLUMNS) :], offline_names
            )
            self.assertEqual(live_matrix.shape[1], 115)
            self.assertEqual(offline_matrix.shape[1], 31)
            np.testing.assert_allclose(
                live_matrix[:, len(sv.PURE_OFFER_BASE_COLUMNS) :],
                offline_matrix,
                atol=0.0,
                rtol=0.0,
            )



class CentralMetaV2Tests(unittest.TestCase):
    def test_learned_weights_are_convex_per_regime(self) -> None:
        bundle = meta.train_central_meta_v2_bundle(
            **_meta_training_inputs(), horizons=("60m", "240m")
        )
        self.assertEqual(bundle["schema_version"], meta.META_SCHEMA_VERSION)
        self.assertEqual(tuple(bundle["pod_order"]), meta.META_POD_ORDER)
        for horizon in bundle["horizons"]:
            table = bundle["weights_by_regime"][horizon]
            self.assertEqual(set(table), set(pc.MARKET_REGIMES))
            for regime, weights in table.items():
                self.assertEqual(set(weights), set(meta.META_POD_ORDER))
                self.assertAlmostEqual(sum(weights.values()), 1.0, places=5)
                for pod, weight in weights.items():
                    self.assertGreaterEqual(weight, 0.0, f"{horizon}/{regime}/{pod}")
            self.assertIn(horizon, bundle["global_weights"])
            self.assertAlmostEqual(
                sum(bundle["global_weights"][horizon].values()), 1.0, places=5
            )

    def test_conformal_bands_and_validation_blocks(self) -> None:
        bundle = meta.train_central_meta_v2_bundle(
            **_meta_training_inputs(), horizons=("60m",)
        )
        band = bundle["conformal"]["60m"]
        self.assertGreaterEqual(band["global_q80"], meta.META_CONFORMAL_MIN_BPS)
        self.assertLessEqual(band["global_q80"], meta.META_CONFORMAL_MAX_BPS)
        self.assertEqual(set(band["by_regime"]), set(pc.MARKET_REGIMES))
        for value in band["by_regime"].values():
            self.assertGreaterEqual(value, meta.META_CONFORMAL_MIN_BPS)
            self.assertLessEqual(value, meta.META_CONFORMAL_MAX_BPS)
        validation = bundle["validation"]["60m"]
        self.assertGreater(validation["val_n"], 0)
        self.assertIn("improved_over_anchor", validation)
        self.assertIn("direction_brier", validation)
        self.assertIn("direction_margin", validation)

    def test_apply_enriches_pack_and_fails_open_without_bundle(self) -> None:
        bundle = meta.train_central_meta_v2_bundle(
            **_meta_training_inputs(), horizons=("60m",)
        )
        signals = _meta_signals(("60m",))
        packs = [_meta_pack()]
        untouched = meta.apply_central_meta_v2(TICK, signals, packs, None)
        self.assertEqual(len(untouched), 1)
        self.assertEqual(untouched[0].meta_model_version, "layer1_v1")
        self.assertEqual(untouched[0].anchor_price_toman, ORIGIN_TOMAN * 1.002)

        enriched = meta.apply_central_meta_v2(
            TICK, signals, packs, None, meta_bundle=bundle
        )
        pack = enriched[0]
        self.assertEqual(pack.meta_model_version, "central_meta_v2")
        self.assertIn(pack.market_regime, pc.MARKET_REGIMES)
        self.assertTrue(pack.market_regime_fa)
        self.assertGreater(pack.anchor_price_toman, 0.0)
        self.assertAlmostEqual(sum(pack.learned_pod_weights.values()), 1.0, places=4)
        self.assertIn(pack.consensus_direction, ("UP", "DOWN", "RANGE"))
        probabilities = [item.probability for item in pack.scenarios]
        self.assertEqual(len(probabilities), 3)
        self.assertAlmostEqual(sum(probabilities), 1.0, places=6)
        self.assertGreaterEqual(probabilities[0], probabilities[1])
        self.assertGreaterEqual(probabilities[1], probabilities[2])
        for item in pack.scenarios:
            self.assertLessEqual(item.p10_price_toman, item.target_price_toman)
            self.assertLessEqual(item.target_price_toman, item.p90_price_toman)
            self.assertGreater(item.target_price_toman, 0.0)
            self.assertTrue(item.title_fa)
            self.assertTrue(item.rationale_fa)

    def test_synthesize_uses_meta_bundle_and_keeps_v1_defaults(self) -> None:
        bundle = meta.train_central_meta_v2_bundle(
            **_meta_training_inputs(), horizons=("60m", "240m")
        )
        signals = _meta_signals()
        health = [_healthy(pod) for pod in pc.CORE_POD_NAMES]
        plain = synthesize_central_layer1(
            TICK, signals, health, market_ctx=_market_ctx()
        )
        for pack in plain["packs"]:
            self.assertEqual(pack.meta_model_version, "layer1_v1")
            self.assertAlmostEqual(
                sum(item.probability for item in pack.scenarios), 1.0, places=6
            )
        enriched = synthesize_central_layer1(
            TICK,
            signals,
            health,
            market_ctx=_market_ctx(),
            meta_bundle=bundle,
        )
        self.assertTrue(
            all(
                pack.meta_model_version == "central_meta_v2"
                for pack in enriched["packs"]
            )
        )
        prompt = enriched["ai_prompt_payload"]
        self.assertIn("market_regime", prompt)
        self.assertIn("learned_pod_weights", prompt)
        self.assertIn("pod_votes", prompt)
        self.assertEqual(len(prompt["pod_votes"]), len(pc.CORE_POD_NAMES))
        self.assertIn("active_micro_patterns", prompt)

    def test_missing_bundle_keeps_packs_identical(self) -> None:
        bundle = meta.train_central_meta_v2_bundle(
            **_meta_training_inputs(), horizons=("60m",)
        )
        signals = _meta_signals(("60m",))
        packs = [_meta_pack()]
        baseline = [pack.to_dict() for pack in packs]
        for candidate in (None, {}, {"weights_by_regime": {}}):
            result = meta.apply_central_meta_v2(
                TICK, signals, packs, None, meta_bundle=candidate
            )
            self.assertEqual([pack.to_dict() for pack in result], baseline)
        self.assertTrue(bundle["weights_by_regime"])

    def test_convex_residual_weights_stay_inside_pod_hull(self) -> None:
        bundle = meta.train_central_meta_v2_bundle(
            **_meta_training_inputs(), horizons=("60m",)
        )
        for horizon, betas_by_reg in bundle["residual_betas_by_regime"].items():
            for regime, betas in betas_by_reg.items():
                self.assertAlmostEqual(
                    sum(betas.values()), 1.0, places=5, msg=f"{horizon}/{regime}"
                )
        manual_bundle = {
            **bundle,
            "residual_betas_by_regime": {
                "60m": {
                    regime: {
                        "price_anchor_pod": 0.65,
                        "bubble_pod": 0.20,
                        "offer_microstructure_pod": 0.15,
                        "regime_time_pod": 0.0,
                        "cross_asset_leadlag_pod": 0.0,
                        "herat_pod": 0.0,
                        "structure_global_pod": 0.0,
                    }
                    for regime in pc.MARKET_REGIMES
                }
            },
        }
        signals = _meta_signals(("60m",))
        pod_bps_vals = [
            s.pred_bps for s in signals if s.horizon == "60m" and s.pod_name != "market_regime_pod"
        ]
        out = meta.apply_central_meta_v2(
            TICK, signals, [_meta_pack()], None, meta_bundle=manual_bundle
        )[0]
        self.assertAlmostEqual(sum(out.learned_pod_weights.values()), 1.0, places=5)
        out_bps = 10_000.0 * np.log(out.anchor_price_toman / ORIGIN_TOMAN)
        expected_bps = 0.65 * 14.0 + 0.20 * 6.0 + 0.15 * 9.0
        self.assertAlmostEqual(out_bps, expected_bps, places=2)
        self.assertGreaterEqual(out_bps, min(pod_bps_vals) - 1e-6)
        self.assertLessEqual(out_bps, max(pod_bps_vals) + 1e-6)

    def test_preserve_scenario_targets_never_crosses_aligned_geometry(self) -> None:
        bull_pack = _meta_pack()
        bull_targets = meta._preserve_scenario_targets(
            bull_pack,
            base_price=ORIGIN_TOMAN,
            meta_price=ORIGIN_TOMAN * 0.992,
            old_anchor=ORIGIN_TOMAN * 1.002,
        )
        self.assertGreaterEqual(bull_targets[0], bull_targets[1])

        bear_pack = _meta_pack()
        bear_pack.conflict_state = "ALIGNED_BEAR"
        bear_pack.scenarios[0].direction = "DOWN"
        bear_pack.scenarios[0].target_price_toman = ORIGIN_TOMAN * 0.994
        bear_pack.scenarios[1].target_price_toman = ORIGIN_TOMAN
        bear_targets = meta._preserve_scenario_targets(
            bear_pack,
            base_price=ORIGIN_TOMAN,
            meta_price=ORIGIN_TOMAN * 1.008,
            old_anchor=ORIGIN_TOMAN * 0.996,
        )
        self.assertLessEqual(bear_targets[0], bear_targets[1])

    def test_divergence_orders_dollar_bubble_range_in_layer1(self) -> None:
        signals = [
            _signal("bubble_pod", "60m", 25.0),
            _signal("herat_pod", "60m", -22.0),
        ]
        health = [_healthy(pod) for pod in pc.CORE_POD_NAMES]
        packs = synthesize_central_layer1(
            TICK, signals, health, market_ctx=_market_ctx()
        )["packs"]
        pack = next(item for item in packs if item.horizon == "60m")
        self.assertTrue(pack.conflict_state.startswith("DIVERGENCE"))
        main = pack.scenario(pc.SCENARIO_IDS[0])
        alt = pack.scenario(pc.SCENARIO_IDS[1])
        risk = pack.scenario(pc.SCENARIO_IDS[2])
        self.assertEqual(main.direction, "DOWN")
        self.assertEqual(alt.direction, "UP")
        self.assertEqual(risk.direction, "RANGE")
        self.assertGreaterEqual(main.probability, alt.probability)
        self.assertGreaterEqual(alt.probability, risk.probability)
        self.assertIn("دلار", main.title_fa)
        self.assertIn("حباب", alt.title_fa)
        self.assertIn("رنج", risk.title_fa)
        self.assertIn("دلار/اونس", pack.trader_note_fa)

    def test_divergence_legacy_bundle_uses_external_led_priors_and_range_slot(self) -> None:
        bundle = meta.train_central_meta_v2_bundle(
            **_meta_training_inputs(), horizons=("60m",)
        )
        self.assertEqual(bundle["divergence_layout"], meta.DIVERGENCE_LAYOUT_VERSION)
        legacy = {key: value for key, value in bundle.items() if key != "divergence_layout"}
        self.assertNotIn("divergence_layout", legacy)
        # Legacy RANGE-first priors stored inside an older ``.pkl`` bundle.
        legacy["scenario_priors_by_conflict"] = {
            "60m": {
                "DIVERGENCE": [0.70, 0.20, 0.10],
                "ALIGNED": [0.56, 0.28, 0.16],
                "NEUTRAL": [0.46, 0.28, 0.26],
            }
        }
        pack = _meta_pack()
        pack.conflict_state = "DIVERGENCE_BUBBLE_DOWN_DOLLAR_UP"
        pack.scenarios[0].direction = "UP"
        pack.scenarios[0].target_price_toman = ORIGIN_TOMAN * 1.010
        pack.scenarios[1].direction = "DOWN"
        pack.scenarios[1].target_price_toman = ORIGIN_TOMAN * 0.990
        pack.scenarios[2].direction = "RANGE"
        pack.scenarios[2].target_price_toman = ORIGIN_TOMAN
        out = meta.apply_central_meta_v2(
            TICK,
            _meta_signals(("60m",)),
            [pack],
            _market_ctx(),
            meta_bundle=legacy,
        )[0]
        probabilities = [item.probability for item in out.scenarios]
        self.assertAlmostEqual(probabilities[2], 0.22, delta=0.005)
        self.assertAlmostEqual(probabilities[0] + probabilities[1], 0.78, delta=0.005)
        self.assertGreaterEqual(probabilities[0], probabilities[1])
        self.assertGreaterEqual(probabilities[1], probabilities[2])
        # Dollar/XAU directional leg keeps its own target; the RANGE slot takes
        # the meta price instead.
        self.assertAlmostEqual(
            out.scenarios[0].target_price_toman, ORIGIN_TOMAN * 1.010, places=1
        )
        self.assertAlmostEqual(
            out.scenarios[2].target_price_toman, out.anchor_price_toman, places=1
        )
        self.assertNotAlmostEqual(
            out.scenarios[0].target_price_toman, out.anchor_price_toman, places=2
        )

    def test_calibrated_pack_probabilities_uses_conflict_prior(self) -> None:
        pack = _meta_pack()
        pack.conflict_state = "NEUTRAL_RANGE"
        pack.scenarios[0].direction = "RANGE"
        pack.scenarios[1].direction = "UP"
        pack.scenarios[2].direction = "DOWN"
        calibrated = meta._calibrated_pack_probabilities(
            pack,
            {"UP": 0.60, "DOWN": 0.36, "RANGE": 0.04},
            conflict_prior=(0.82, 0.11, 0.07),
        )
        self.assertEqual(len(calibrated), 3)
        self.assertAlmostEqual(sum(calibrated), 1.0, places=6)
        self.assertGreaterEqual(calibrated[0], calibrated[1])
        self.assertGreaterEqual(calibrated[1], calibrated[2])
        self.assertAlmostEqual(calibrated[0], 0.82, places=3)



def _write_replay_artifacts(root: Path) -> dict:
    """Tiny frozen 10-day style artifacts for the end-to-end replay smoke test."""

    import pandas as pd

    rng = np.random.default_rng(23)
    n_rows = 760
    start = TICK - 300 * n_rows
    epochs = start + 300 * np.arange(n_rows, dtype=np.int64)
    fit_rows = np.arange(0, 520, dtype=np.int64)
    val_rows = np.arange(530, 680, dtype=np.int64)
    eval_rows = np.arange(700, 740, dtype=np.int64)
    cutoff = int(epochs[695])

    absh = 1e8 * np.exp(np.cumsum(rng.normal(0, 3e-4, n_rows)))
    parity = absh * np.exp(rng.normal(0, 2e-4, n_rows))
    bubble = (np.log(absh / parity) * 10_000.0).astype(np.float64)
    payload: dict = {
        "bar_end_epoch": epochs,
        "X": rng.normal(0, 0.5, (n_rows, 110)).astype(np.float32),
        "feature_names": np.asarray([f"f{index}" for index in range(110)], dtype="<U30"),
        "bubble_bps": bubble.astype(np.float32),
        "parity_toman": parity,
        "abshodeh_toman": absh,
        "seq_cont": rng.normal(0, 0.3, (n_rows, 64, 14)).astype(np.float16),
        "seq_valid": np.ones((n_rows, 64), dtype=bool),
        "seq_side": np.tile(np.where(np.arange(64) % 2, 2, 1), (n_rows, 1)).astype(
            np.uint8
        ),
        "seq_quantity": np.full((n_rows, 64), 2, dtype=np.uint8),
        "seq_conditional": np.ones((n_rows, 64), dtype=np.uint8),
        "seq_coded_ending": np.tile(np.arange(64) % 10, (n_rows, 1)).astype(np.uint8),
        "fit_rows": fit_rows,
        "val_rows": val_rows,
        "eval_rows": eval_rows,
        "cutoff_epoch": np.asarray([cutoff]),
        "embargo_seconds": np.asarray([86_400]),
    }
    for horizon, steps in (("30m", 6), ("60m", 12), ("240m", 48)):
        future = np.concatenate(
            [absh[steps:], np.full(steps, absh[-1], dtype=np.float64)]
        )
        payload[f"targets_{horizon}"] = (10_000.0 * np.log(future / absh)).astype(
            np.float32
        )
        payload[f"overnight_{horizon}"] = np.zeros(n_rows, dtype=bool)
        payload[f"matured_{horizon}"] = np.ones(n_rows, dtype=bool)
    snapshot_path = root / "gpu_v3_snapshot.npz"
    np.savez(snapshot_path, **payload)

    price_rows = []
    eval_epochs = [int(epochs[index]) for index in eval_rows]
    for epoch in eval_epochs:
        row = int(np.searchsorted(epochs, epoch))
        actual = float(absh[row])
        for horizon in replay.REPLAY_HORIZONS:
            price_rows.append(
                {
                    "mode": "price",
                    "horizon": horizon,
                    "epoch": int(epoch),
                    "model": "actual",
                    "value": actual,
                    "actual": actual,
                }
            )
            for model, scale in (
                ("joint_v2_meta", 1.0004),
                ("bubble_v1_live", 1.0002),
                ("offer_seq_hybrid", 0.9998),
                ("ta_only", 1.0001),
            ):
                price_rows.append(
                    {
                        "mode": "price",
                        "horizon": horizon,
                        "epoch": int(epoch),
                        "model": model,
                        "value": actual * scale,
                        "actual": actual,
                    }
                )
    bubble_path = root / "predictions_v3_gpu_10d.parquet"
    pd.DataFrame(price_rows).to_parquet(bubble_path, index=False)

    herat_rows = []
    for epoch in eval_epochs:
        for horizon in replay.REPLAY_HORIZONS:
            for model, value in (
                ("herat_patterns_plus_ta_v2_lgbm", 2.5),
                ("herat_chronos2_gpu", -1.5),
            ):
                herat_rows.append(
                    {
                        "horizon": horizon,
                        "epoch": int(epoch),
                        "model": model,
                        "pred_bps": value,
                        "pred_price": 300_000.0,
                    }
                )
    herat_path = root / "predictions_herat_ta_v2_10d.parquet"
    pd.DataFrame(herat_rows).to_parquet(herat_path, index=False)
    return {
        "snapshot": snapshot_path,
        "bubble_parquet": bubble_path,
        "herat_parquet": herat_path,
        "cutoff": cutoff,
    }



class Replay10dV2Tests(unittest.TestCase):
    def test_replay_report_contains_every_v2_block(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            artifacts = _write_replay_artifacts(root)
            out_dir = root / "out"
            report = replay.run_pod_replay_10d(
                output_dir=out_dir,
                cutoff_epoch=int(artifacts["cutoff"]),
                ohlcv_db_path=root / "missing.sqlite3",
                bubble_parquet_path=artifacts["bubble_parquet"],
                herat_parquet_path=artifacts["herat_parquet"],
                bubble_snapshot_path=artifacts["snapshot"],
                n_jobs=2,
            )
            self.assertEqual(report["status"], "OK", report.get("error"))
            self.assertGreater(report["n_rows"], 0)
            for key in (
                "overall",
                "by_horizon",
                "by_conflict_state",
                "conflict_mix",
                "v2_vs_v1",
                "models_comparison",
                "per_regime",
                "pod_ablations",
                "learned_weights_summary",
                "herat_lookup",
                "leakage_guard",
            ):
                self.assertIn(key, report)
            self.assertEqual(
                set(report["overall"]), set(replay._aggregate_scoreboard([]))
            )
            self.assertIn("pod_v2_meta_router", report["models_comparison"])
            self.assertIn("pod_v1_baseline", report["models_comparison"])
            self.assertIn("joint_v2_meta", report["models_comparison"])
            self.assertEqual(set(report["pod_ablations"]), set(meta.META_POD_ORDER))
            for pod, block in report["pod_ablations"].items():
                self.assertIn("single_pod", block, pod)
                self.assertIn("leave_one_out", block, pod)
            guard = report["leakage_guard"]
            self.assertEqual(guard["base_pods_trained_on"], "fit_rows_only")
            self.assertEqual(guard["meta_trained_on"], "val_rows_only")
            self.assertLessEqual(
                guard["fit_rows_max_epoch"], guard["val_rows_min_epoch"]
            )
            self.assertLessEqual(guard["val_rows_max_epoch"], guard["cutoff_epoch"])
            json_path = out_dir / "pod_replay_10d_report.json"
            md_path = out_dir / "pod_replay_10d_report.md"
            self.assertTrue(json_path.exists())
            self.assertTrue(md_path.exists())
            payload = json.loads(json_path.read_text(encoding="utf-8"))
            self.assertEqual(payload["schema_version"], "pod_bus_v2")
            self.assertIn(payload["status"], ("OK", "EMPTY"))
            self.assertIn("learned_weights_summary", payload)
            self.assertIn("وزن‌های آموخته‌شده", md_path.read_text(encoding="utf-8"))
            self.assertGreater(report["herat_lookup"]["OK"], 0)

    def test_dual_news_pods_shock_gate_zero_weight_and_sanitized_summary(self) -> None:
        from core.market_intelligence.news_intel import NewsIntelStore, RawNewsCandidate
        from core.market_intelligence.pod_orchestrator.pods import (
            run_global_macro_news_pod,
            run_iran_news_pod,
        )

        with tempfile.TemporaryDirectory() as tmp:
            news_db = Path(tmp) / "news_intel.sqlite3"
            store = NewsIntelStore(news_db)
            c1 = RawNewsCandidate(
                source_id="tg_tahliil_farzad",
                external_id="tahliil_farzad/777",
                domain="IRAN",
                source_type="telegram_desk",
                tier=1,
                reliability=0.84,
                language="fa",
                url="https://t.me/tahliil_farzad/777",
                title="تعطیلی بازار طلای تهران اعلام شد",
                body="اتحادیه طلا بازار تهران را در تاریخ 1405/09/19 تعطیل اعلام کرد.",
                published_epoch=TICK - 120,
            )
            c2 = RawNewsCandidate(
                source_id="rss_fed",
                external_id="fed-777",
                domain="GLOBAL",
                source_type="rss",
                tier=1,
                reliability=0.99,
                language="en",
                url="https://fed.gov/777",
                title="FOMC cuts rates by 50 bps surprising gold markets",
                body="Fed lowered target range and XAUUSD spiked above 2750 dollars.",
                published_epoch=TICK - 90,
            )
            store.ingest_candidates([c1, c2], now_epoch=TICK - 30)
            pending = store.fetch_pending_clusters(now_epoch=TICK)
            analyses = []
            for cl in pending:
                if cl["domain"] == "IRAN":
                    analyses.append(
                        {
                            "cluster_id": cl["cluster_id"],
                            "relevance": "HIGH",
                            "category": "IRAN_GOLD_BAZAAR",
                            "horizon": "INTRADAY",
                            "xau_direction": "NEUTRAL",
                            "iran_fx_direction": "NEUTRAL",
                            "abshodeh_direction": "BULLISH",
                            "impact_magnitude": 0.90,
                            "volatility_risk": 0.92,
                            "confidence": 0.85,
                            "bazaar_status_note_fa": "تعطیلی بازار طلای تهران",
                            "summary_fa": "تعطیلی بازار در سطح 48,500,000 باعث جهش 250 هزار تومانی ریسک شد.",
                        }
                    )
                else:
                    analyses.append(
                        {
                            "cluster_id": cl["cluster_id"],
                            "relevance": "HIGH",
                            "category": "FED_MACRO",
                            "horizon": "IMMEDIATE",
                            "xau_direction": "BULLISH",
                            "iran_fx_direction": "NEUTRAL",
                            "abshodeh_direction": "BULLISH",
                            "impact_magnitude": 0.85,
                            "volatility_risk": 0.80,
                            "confidence": 0.88,
                            "bazaar_status_note_fa": "عادی",
                            "summary_fa": "کاهش 50 واحدی نرخ بهره باعث رشد انس به 2,750 دلار شد.",
                        }
                    )
            store.save_analyses(analyses, now_epoch=TICK - 10)
            store.record_run(
                now_epoch=TICK - 10,
                status="OK",
                fetched_count=2,
                kept_count=2,
                new_clusters=2,
                analyzed_count=2,
                settled_count=0,
                source_health=[],
                duration_ms=25,
            )

            g_sigs, g_health = run_global_macro_news_pod(
                TICK, news_db_path=news_db, origin_abshodeh_toman=50_000_000.0
            )
            i_sigs, i_health = run_iran_news_pod(
                TICK, news_db_path=news_db, origin_abshodeh_toman=50_000_000.0
            )
            self.assertEqual(g_health.status, "OK")
            self.assertEqual(i_health.status, "OK")
            self.assertTrue(g_health.optional)
            self.assertTrue(i_health.optional)
            for s in g_sigs + i_sigs:
                self.assertGreaterEqual(s.pred_bps, -35.0)
                self.assertLessEqual(s.pred_bps, 35.0)

            base_signals = _meta_signals()
            base_health = [_healthy(pod) for pod in pc.CORE_POD_NAMES]
            baseline = synthesize_central_layer1(
                TICK, base_signals, base_health, market_ctx=_market_ctx()
            )
            with_news = synthesize_central_layer1(
                TICK,
                base_signals + g_sigs + i_sigs,
                base_health + [g_health, i_health],
                market_ctx=_market_ctx(),
            )
            # Zero direct price weight: point estimates stay identical, Shock-Gate widens P10..P90!
            for b_pack, n_pack in zip(baseline["packs"], with_news["packs"]):
                self.assertAlmostEqual(
                    b_pack.anchor_price_toman, n_pack.anchor_price_toman, places=4
                )
                self.assertAlmostEqual(
                    b_pack.bubble_only_price_toman, n_pack.bubble_only_price_toman, places=4
                )
                self.assertAlmostEqual(
                    b_pack.dollar_implied_price_toman, n_pack.dollar_implied_price_toman, places=4
                )
                b_main = b_pack.scenario(pc.SCENARIO_IDS[0])
                n_main = n_pack.scenario(pc.SCENARIO_IDS[0])
                self.assertGreater(
                    n_main.p90_price_toman - n_main.p10_price_toman,
                    b_main.p90_price_toman - b_main.p10_price_toman,
                )

            news_ctx = with_news["ai_prompt_payload"]["news_context"]
            for pod in ("global_macro_news_pod", "iran_news_pod"):
                summary_txt = news_ctx[pod]["summary"]
                self.assertNotRegex(summary_txt, r"[\d۰-۹٠-٩]")

    def test_connected_xau_cloud_pod_structure_and_ab_no_news_baseline(self) -> None:
        from core.market_intelligence.news_intel import NewsIntelStore
        from core.market_intelligence.pod_orchestrator.central_layer1 import (
            build_no_news_baseline_signals,
        )
        from core.market_intelligence.pod_orchestrator.pods import (
            run_structure_global_pod,
            run_xau_cloud_news_pod,
        )
        from core.market_intelligence.xau_cloud_strategist import run_xau_strategist_cycle

        with tempfile.TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            news_db = tmp_dir / "news_intel.sqlite3"
            ta_snap = tmp_dir / "ta_snap.json"
            ta_snap.write_text(
                json.dumps(
                    {
                        "generated_at_epoch": TICK - 60,
                        "assets": {
                            "XAUUSD|15m": {
                                "timestamp": TICK - 60,
                                "latest_close": 3780.0,
                                "regime": "TRENDING_UP",
                                "regime_fa": "روند صعودی",
                                "rsi_14": 54.0,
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
            env_f = tmp_dir / "empty.env"
            env_f.write_text("GEMINI_API_KEY=dummy\n", encoding="utf-8")
            NewsIntelStore(news_db)
            run_xau_strategist_cycle(
                db_path=news_db,
                latest_json_path=tmp_dir / "xau.json",
                env_path=env_f,
                ohlcv_db_path=tmp_dir / "missing_ohlcv.sqlite3",
                ta_snapshot_path=ta_snap,
                sidecar_path=tmp_dir / "missing_cal.json",
                now_epoch=TICK - 60,
                tv_fn=lambda: {"status": "OK", "tickers": {"OANDA:XAUUSD": {"close": 3780.0}}, "derived": {}},
                paxg_fn=lambda: {"status": "OK", "mark_price": 3781.0},
                okx_fn=lambda: {"status": "OK", "last": 3782.0},
                cot_fn=lambda db, now_epoch: {"status": "FRESH", "mm_net_pct_oi": 20.0, "report_date": "2026-12-08"},
                call_fn=lambda ctx, *, api_key, thinking_level="medium", timeout_sec=75: (
                    {
                        "bias_60m": "BULLISH",
                        "bias_240m": "BULLISH",
                        "bias_24h": "BULLISH",
                        "expected_move_bps_60m": 30.0,
                        "expected_move_bps_240m": 40.0,
                        "expected_move_bps_24h": 55.0,
                        "prob_up": 0.72,
                        "prob_down": 0.12,
                        "prob_range": 0.16,
                        "confidence": 0.85,
                        "volatility_risk": 0.65,
                        "shock_band_multiplier": 1.15,
                        "priced_in_verdict": "FRESH_CATALYST",
                        "key_support_usd": 3760.0,
                        "key_resistance_usd": 3820.0,
                        "invalidation_usd": 3745.0,
                        "headline_fa": "روند صعودی اونس تایید شد",
                        "reasoning_fa": "فشار بازده اوراق کاهش یافته و ساختار صعودی است.",
                    },
                    {"prompt_tokens": 500, "candidates_tokens": 120, "thoughts_tokens": 90},
                    None,
                ),
            )

            xau_sigs, xau_health = run_xau_cloud_news_pod(
                TICK, news_db_path=news_db, origin_abshodeh_toman=ORIGIN_TOMAN
            )
            self.assertEqual(xau_health.status, "OK")

            struct_sigs, struct_health = run_structure_global_pod(
                TICK,
                ta_snapshot_path=ta_snap,
                ohlcv_db_path=tmp_dir / "missing_ohlcv.sqlite3",
                xau_cloud_signals=xau_sigs,
            )
            self.assertEqual(struct_health.status, "OK")
            s60 = next(s for s in struct_sigs if s.horizon == "60m")
            self.assertAlmostEqual(s60.evidence["pure_ta_pred_bps"], 6.0, places=2)
            self.assertGreater(s60.evidence["cloud_nudge_bps"], 4.0)
            self.assertEqual(s60.evidence["news_alignment"], "ALIGNED")

            bundle = meta.train_central_meta_v2_bundle(
                **_meta_training_inputs(), horizons=("30m", "60m", "240m")
            )
            non_struct = [s for s in _meta_signals() if s.pod_name != "structure_global_pod"]
            all_sigs = non_struct + struct_sigs + xau_sigs
            all_health = [_healthy(p) for p in pc.CORE_POD_NAMES] + [xau_health]

            connected = synthesize_central_layer1(
                TICK, all_sigs, all_health, market_ctx=_market_ctx(), meta_bundle=bundle
            )
            baseline_sigs = build_no_news_baseline_signals(
                TICK, all_sigs, all_health, meta_bundle=bundle, use_meta_v2=True
            )
            self.assertEqual(len(baseline_sigs), 3)
            self.assertEqual(baseline_sigs[0].pod_name, "pod_v2_no_news_baseline")
            conn_60 = connected["horizons"]["60m"]["anchor_price_toman"]
            base_60 = next(s for s in baseline_sigs if s.horizon == "60m").pred_toman
            self.assertGreater(conn_60, base_60)


class AuditStep1QuantileSignTests(unittest.TestCase):
    """Fix 1: residual bands must bracket the point forecast in both conventions."""

    def test_residual_band_convention_and_swap_guard(self) -> None:
        band = {"p10_bps": -3.0, "p90_bps": 5.0}
        self.assertEqual(
            sv._apply_residual_band(
                10.0, band, residual_convention="actual_minus_pred"
            ),
            (7.0, 15.0),
        )
        # Legacy ``.pkl`` bundles stored ``pred - actual`` quantiles.
        self.assertEqual(
            sv._apply_residual_band(10.0, band, residual_convention=None),
            (5.0, 13.0),
        )
        # A stored pair that would invert the band is re-ordered, never emitted.
        self.assertEqual(
            sv._apply_residual_band(
                10.0, {"p10_bps": 6.0, "p90_bps": -2.0}, residual_convention=None
            ),
            (4.0, 12.0),
        )
        self.assertEqual(
            sv._apply_residual_band(
                10.0,
                {"p10_bps": 6.0, "p90_bps": -2.0},
                residual_convention="actual_minus_pred",
            ),
            (8.0, 16.0),
        )
        self.assertEqual(
            sv._apply_residual_band(10.0, None, residual_convention="actual_minus_pred"),
            (10.0, 10.0),
        )

    def test_offer_microstructure_band_sign_convention(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            parquet = Path(tmp) / "offers.parquet"
            _write_offers(parquet, TICK)
            stream = sv.build_live_offer_stream_for_tick(parquet, TICK)
            for convention, expected in (
                ("actual_minus_pred", (7.0, 15.0)),
                (None, (5.0, 13.0)),
            ):
                bundle = {
                    "horizons": ["60m"],
                    "feature_names": [],
                    "models": {"60m": _FixedBpsModel(10.0)},
                    "shrinkage": {"60m": {"intraday": 1.0, "overnight": 1.0}},
                    "bands": {"60m": {"p10_bps": -3.0, "p90_bps": 5.0}},
                    "pattern_thresholds": {},
                }
                if convention is not None:
                    bundle["residual_convention"] = convention
                out = sv.predict_offer_microstructure_bundle(bundle, stream, TICK)["60m"]
                self.assertAlmostEqual(out["pred_bps"], 10.0, places=9)
                self.assertAlmostEqual(out["p10_bps"], expected[0], places=9)
                self.assertAlmostEqual(out["p90_bps"], expected[1], places=9)
                self.assertLessEqual(out["p10_bps"], out["pred_bps"])
                self.assertGreaterEqual(out["p90_bps"], out["pred_bps"])

    def test_cross_asset_leadlag_band_sign_convention(self) -> None:
        start = TICK - 300 * 400
        bars = {
            asset: _synthetic_bars(start, 400, drift=1e-6 * (index + 1))
            for index, asset in enumerate(sv.LEADLAG_ASSETS)
        }
        leadlag_names, _matrix = sv.compute_leadlag_features(
            bars, np.asarray([TICK], dtype=np.int64)
        )
        width = len(leadlag_names)
        linear_model = {
            "mean": np.zeros(width, dtype=np.float64),
            "std": np.ones(width, dtype=np.float64),
            "weights": np.zeros(width + 1, dtype=np.float64),
        }
        for convention, expected in (
            ("actual_minus_pred", (7.0, 15.0)),
            (None, (5.0, 13.0)),
        ):
            bundle = {
                "horizons": ["60m"],
                "feature_names": [],
                "models": {"60m": _FixedBpsModel(10.0)},
                "linear": {"60m": dict(linear_model)},
                "blend": {
                    "60m": {
                        "w_gbm": 1.0,
                        "alpha": 1.0,
                        "w_gbm_intraday": 1.0,
                        "alpha_intraday": 1.0,
                        "w_gbm_overnight": 1.0,
                        "alpha_overnight": 1.0,
                    }
                },
                "bands": {"60m": {"p10_bps": -3.0, "p90_bps": 5.0}},
            }
            if convention is not None:
                bundle["residual_convention"] = convention
            out = sv.predict_cross_asset_leadlag_bundle(bundle, bars, TICK)["60m"]
            self.assertAlmostEqual(out["pred_bps"], 10.0, places=9)
            self.assertAlmostEqual(out["p10_bps"], expected[0], places=9)
            self.assertAlmostEqual(out["p90_bps"], expected[1], places=9)
            self.assertLessEqual(out["p10_bps"], out["pred_bps"])
            self.assertGreaterEqual(out["p90_bps"], out["pred_bps"])

    def test_herat_pod_band_sign_convention(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            db = tmp_path / "ohlcv.sqlite3"
            _mtf_ohlcv_db(db, TICK)
            snapshot = tmp_path / "ta_snapshot.json"
            _ta_snapshot(snapshot, TICK)
            for convention, expected in (
                ("actual_minus_pred", (7.0, 15.0)),
                (None, (5.0, 13.0)),
            ):
                bundle_path = tmp_path / f"herat_{convention or 'legacy'}.pkl"
                with open(bundle_path, "wb") as handle:
                    pickle.dump(
                        _herat_bundle(
                            10.0,
                            {"p10_bps": -3.0, "p90_bps": 5.0},
                            convention=convention,
                        ),
                        handle,
                        protocol=5,
                    )
                signals, health = podmod.run_herat_pod(
                    TICK,
                    ohlcv_db_path=db,
                    bundle_path=bundle_path,
                    ta_snapshot_path=snapshot,
                )
                self.assertNotEqual(health.status, "OFFLINE", health.error_msg)
                s60 = next(item for item in signals if item.horizon == "60m")
                self.assertAlmostEqual(s60.pred_bps, 10.0, places=6)
                self.assertAlmostEqual(s60.p10_bps, expected[0], places=6)
                self.assertAlmostEqual(s60.p90_bps, expected[1], places=6)
                self.assertLessEqual(s60.p10_bps, s60.pred_bps)
                self.assertGreaterEqual(s60.p90_bps, s60.pred_bps)
                for key in (
                    "pure_ta_confidence",
                    "pure_ta_p10_bps",
                    "pure_ta_p90_bps",
                    "pure_ta_direction",
                ):
                    self.assertIn(key, s60.evidence)



class AuditStep1OfferCausalityTests(unittest.TestCase):
    """Fix 2: an offer is only known once ``available``/``persisted`` have landed."""

    def _frame(self, *, late_available: bool, late_persisted: bool):
        import pandas as pd

        rows = []
        for index in range(40):
            occurred = int(TICK) - 300 * (40 - index)
            rows.append(
                {
                    "occurred_epoch": float(occurred),
                    "available_epoch": float(occurred),
                    "persisted_epoch": float(occurred),
                    "source_sequence": int(index),
                    "trade_form": "PAPER_NORMAL",
                    "settlement": "TOMORROW",
                    "side": "BUY" if index % 2 else "SELL",
                    "raw_price_toman": float(ORIGIN_TOMAN + index * 1_000.0),
                    "quantity": 1.0,
                    "is_ml_spot_eligible": True,
                    "is_conditional": False,
                    "quality_state": "ELIGIBLE",
                }
            )
        if late_available:
            rows[-1]["available_epoch"] = float(TICK) + 900.0
        if late_persisted:
            rows[-1]["persisted_epoch"] = float(TICK) + 900.0
        return pd.DataFrame(rows)

    def test_live_offer_stream_excludes_late_available_rows(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            clean = tmp_path / "clean.parquet"
            leaked = tmp_path / "leaked.parquet"
            stale = tmp_path / "stale.parquet"
            self._frame(late_available=False, late_persisted=False).to_parquet(
                clean, index=False
            )
            self._frame(late_available=True, late_persisted=False).to_parquet(
                leaked, index=False
            )
            self._frame(late_available=False, late_persisted=True).to_parquet(
                stale, index=False
            )
            baseline = sv.build_live_offer_stream_for_tick(clean, TICK)
            self.assertEqual(baseline.meta["rows_after_quality_filter"], 40)
            for path in (leaked, stale):
                stream = sv.build_live_offer_stream_for_tick(path, TICK)
                self.assertEqual(stream.meta["rows_after_quality_filter"], 39)
                self.assertLessEqual(int(stream.effective_known_epoch.max()), int(TICK))
                self.assertLessEqual(int(stream.occurred_epoch.max()), int(TICK))
            # Late-available rows must not leak into the earlier feature rows either.
            query = np.asarray([TICK - 900], dtype=np.int64)
            leaky_stream = sv.build_live_offer_stream_for_tick(leaked, TICK)
            truncated = tmp_path / "truncated.parquet"
            self._frame(late_available=False, late_persisted=False).iloc[:-1].to_parquet(
                truncated, index=False
            )
            short_stream = sv.build_live_offer_stream_for_tick(truncated, TICK)
            names_a, matrix_a = sv.build_offer_feature_matrix(leaky_stream, query)
            names_b, matrix_b = sv.build_offer_feature_matrix(short_stream, query)
            self.assertEqual(names_a, names_b)
            np.testing.assert_allclose(matrix_a, matrix_b, atol=0.0, rtol=0.0)


class AuditStep1StructureFallbackTests(unittest.TestCase):
    """Fix 3: ``1h|H4`` is a 240m forecast, so shorter horizons scale it down."""

    def test_structure_global_fallback_scales_h4_forecast_down(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            snapshot = tmp_path / "ta_snapshot_1h.json"
            snapshot.write_text(
                json.dumps(
                    {
                        "bundle_id": "unit-test-ta",
                        "generated_at_epoch": TICK - 300,
                        "assets": {
                            "XAUUSD|15m": {
                                "asset": "XAUUSD",
                                "timeframe": "15m",
                                "timestamp": TICK - 900,
                                "latest_close": 3_700.0,
                                "regime": "RANGE_COMPRESSED",
                                "support_zones": [],
                                "resistance_zones": [],
                                "forecasts": {
                                    "H4": {"ret_p50_bps": 0.0},
                                    "H16": {"ret_p50_bps": 0.0},
                                },
                            },
                            "XAUUSD|1h": {
                                "asset": "XAUUSD",
                                "timeframe": "1h",
                                "latest_close": 3_700.0,
                                "regime": "BULL_CALM",
                                "forecasts": {"H4": {"ret_p50_bps": 40.0}},
                            },
                        },
                    }
                ),
                encoding="utf-8",
            )
            signals, health = podmod.run_structure_global_pod(
                TICK,
                ta_snapshot_path=snapshot,
                ohlcv_db_path=tmp_path / "missing_ohlcv.sqlite3",
            )
            self.assertEqual(health.status, "OK", health.error_msg)
            by_horizon = {item.horizon: item for item in signals}
            expected = {"240m": 40.0, "60m": 10.0, "30m": 5.0}
            for horizon, want in expected.items():
                signal = by_horizon[horizon]
                self.assertAlmostEqual(
                    signal.evidence["xauusd_forecast_bps"], want, places=6
                )
                # No news pod and no zones -> the point forecast is the scaled TA.
                self.assertAlmostEqual(signal.pred_bps, want, places=6)
                self.assertAlmostEqual(
                    signal.p90_bps - signal.pred_bps,
                    signal.pred_bps - signal.p10_bps,
                    places=6,
                )



class AuditStep1NoNewsParityTests(unittest.TestCase):
    """Fix 6: no-news comparators restore the full pure-TA opinion, not just bps."""

    _PURE_META = {
        "pure_ta_pred_bps": 2.0,
        "pure_ta_pred_toman": ORIGIN_TOMAN,
        "pure_ta_confidence": 0.21,
        "pure_ta_p10_bps": -8.0,
        "pure_ta_p90_bps": 12.0,
        "pure_ta_direction": "UP",
    }

    def _tainted(
        self, horizon: str = "60m", *, with_meta: bool = True
    ) -> pc.PodSignal:
        evidence: dict = {"cloud_nudge_bps": 18.0}
        if with_meta:
            evidence.update(self._PURE_META)
        payload = _signal(
            "structure_global_pod", horizon, 20.0, evidence=evidence
        ).to_dict()
        payload.update(
            {
                "p10_bps": -40.0,
                "p90_bps": 60.0,
                "confidence": 0.88,
                "direction": "UP",
            }
        )
        return pc.PodSignal.from_dict(payload)

    def test_structure_global_pure_ta_restores_band_and_confidence(self) -> None:
        from unittest import mock

        tainted = [self._tainted(h) for h in HORIZONS]
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            with mock.patch.object(
                podmod,
                "run_structure_global_pod",
                return_value=(tainted, [_healthy("structure_global_pod")]),
            ):
                signals, _health_items = podmod.run_all_pods(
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
                    news_db_path=tmp_path / "missing_news.sqlite3",
                )
        pure = [item for item in signals if item.pod_name == "structure_global_pure_ta"]
        self.assertEqual(len(pure), len(HORIZONS))
        for item in pure:
            self.assertAlmostEqual(item.pred_bps, 2.0, places=6)
            self.assertAlmostEqual(item.pred_toman, ORIGIN_TOMAN, places=2)
            self.assertAlmostEqual(item.confidence, 0.21, places=6)
            self.assertAlmostEqual(item.p10_bps, -8.0, places=6)
            self.assertAlmostEqual(item.p90_bps, 12.0, places=6)
            self.assertEqual(item.direction, "UP")



    def test_no_news_baseline_restores_pure_ta_opinion(self) -> None:
        from unittest import mock

        from core.market_intelligence.pod_orchestrator import (
            central_layer1 as cl_module,
        )

        tainted = self._tainted()
        news_signal = _signal("iran_news_pod", "60m", 15.0)
        health = [_healthy("structure_global_pod"), _healthy("iran_news_pod")]
        captured: dict = {}

        def _fake_synth(tick_epoch, sigs, health_items, **_kwargs):
            captured["signals"] = list(sigs)
            captured["health"] = list(health_items)
            return {"packs": [_meta_pack()]}

        with mock.patch.object(
            cl_module, "synthesize_central_layer1", side_effect=_fake_synth
        ):
            out = cl_module.build_no_news_baseline_signals(
                TICK, [tainted, news_signal], health
            )
        self.assertEqual(len(out), 1)
        self.assertEqual(str(out[0].pod_name), "pod_v2_no_news_baseline")
        base_signals = captured["signals"]
        self.assertEqual(
            {str(item.pod_name) for item in base_signals}, {"structure_global_pod"}
        )
        restored = base_signals[0]
        self.assertAlmostEqual(restored.pred_bps, 2.0, places=6)
        self.assertAlmostEqual(restored.p50_bps, 2.0, places=6)
        self.assertAlmostEqual(restored.pred_toman, ORIGIN_TOMAN, places=2)
        self.assertAlmostEqual(restored.confidence, 0.21, places=6)
        self.assertAlmostEqual(restored.p10_bps, -8.0, places=6)
        self.assertAlmostEqual(restored.p90_bps, 12.0, places=6)
        self.assertEqual(restored.direction, "UP")
        self.assertEqual(
            {str(item.pod_name) for item in captured["health"]},
            {"structure_global_pod"},
        )

    def test_structure_global_pod_emits_pure_ta_opinion_with_conflicted_news(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            snapshot = tmp_path / "ta_snapshot.json"
            _ta_snapshot(snapshot, TICK)
            no_news_signals, _ = podmod.run_structure_global_pod(
                TICK,
                ta_snapshot_path=snapshot,
                ohlcv_db_path=tmp_path / "missing_ohlcv.sqlite3",
            )
            conflicted_cloud = _signal(
                "xau_cloud_news_pod",
                "60m",
                -25.0,
                evidence={"directional_bias": -0.9},
            )
            tainted_signals, _ = podmod.run_structure_global_pod(
                TICK,
                ta_snapshot_path=snapshot,
                ohlcv_db_path=tmp_path / "missing_ohlcv.sqlite3",
                xau_cloud_signals=[conflicted_cloud],
            )
        ref = next(s for s in no_news_signals if s.horizon == "60m")
        tainted = next(s for s in tainted_signals if s.horizon == "60m")
        self.assertNotAlmostEqual(tainted.pred_bps, ref.pred_bps, places=3)
        self.assertNotAlmostEqual(tainted.confidence, ref.confidence, places=3)
        self.assertAlmostEqual(
            tainted.evidence["pure_ta_pred_bps"], ref.pred_bps, places=3
        )
        self.assertAlmostEqual(
            tainted.evidence["pure_ta_confidence"], ref.confidence, places=4
        )
        self.assertAlmostEqual(
            tainted.evidence["pure_ta_p10_bps"], ref.p10_bps, places=3
        )
        self.assertAlmostEqual(
            tainted.evidence["pure_ta_p90_bps"], ref.p90_bps, places=3
        )
        self.assertEqual(tainted.evidence["pure_ta_direction"], ref.direction)


class AuditStep1OvernightContractTests(unittest.TestCase):
    """Fix 7: one unified Tehran overnight/closed-session definition."""

    def test_crosses_tehran_overnight(self) -> None:
        from datetime import datetime, timedelta, timezone

        tehran_tz = timezone(timedelta(hours=3, minutes=30))

        def tehran(hour: int, minute: int = 0) -> float:
            return datetime(2026, 12, 7, hour, minute, tzinfo=tehran_tz).timestamp()

        midday = tehran(12)
        self.assertFalse(pc.crosses_tehran_overnight(midday, midday + 3_600))
        self.assertFalse(pc.crosses_tehran_overnight(tehran(9), tehran(21, 59)))
        # Calendar-date roll-over always crosses.
        self.assertTrue(pc.crosses_tehran_overnight(tehran(23), tehran(23) + 3_600))
        self.assertTrue(pc.crosses_tehran_overnight(midday, midday + 12 * 3_600))
        # A horizon whose start sits outside the bazaar session also crosses.
        self.assertTrue(pc.crosses_tehran_overnight(tehran(8), tehran(8) + 3_600))
        # Same for an edge that runs past the 22:00 close.
        late = tehran(21, 30)
        self.assertTrue(pc.crosses_tehran_overnight(late, late + 3_600))
        # Invalid timestamps are never treated as overnight.
        self.assertFalse(pc.crosses_tehran_overnight(float("nan"), midday))
        self.assertFalse(pc.crosses_tehran_overnight("not-a-timestamp", midday))
        self.assertFalse(pc.crosses_tehran_overnight(float("inf"), midday))

    def test_pods_and_layer1_share_the_same_helper(self) -> None:
        from datetime import datetime, timedelta, timezone

        moment = datetime(
            2026, 12, 7, 8, 0, tzinfo=timezone(timedelta(hours=3, minutes=30))
        ).timestamp()
        for module in (podmod, sv):
            expected = pc.crosses_tehran_overnight(moment, moment + 3_600)
            self.assertTrue(expected)
            self.assertEqual(module._crosses_overnight(moment, moment + 3_600), expected)




# ---------------------------------------------------------------------------
# Step 2 (Codex audit): HERAT_TRADES hygiene + exact elapsed-time labels
# ---------------------------------------------------------------------------


def _write_pod_snapshot(
    root: Path,
    *,
    n_rows: int = 1_200,
    gap_after: int | None = None,
    gap_seconds: int = 12 * 3_600,
    spacing: int = 300,
    offsets: list[int] | None = None,
    seed: int = 5,
) -> Path:
    """Synthetic ``gpu_v3_snapshot.npz`` with an optional real market closure."""

    root.mkdir(parents=True, exist_ok=True)
    rng = np.random.default_rng(seed)
    total = int(n_rows)
    if offsets is not None:
        epochs = int(TICK) + np.asarray(offsets, dtype=np.int64)
        total = int(epochs.size)
    else:
        values = np.empty(total, dtype=np.int64)
        cursor = int(TICK) - int(spacing) * total
        for index in range(total):
            if gap_after is not None and index == int(gap_after):
                cursor += int(gap_seconds)
            values[index] = cursor
            cursor += int(spacing)
        epochs = values
    absh = 1e8 * np.exp(np.cumsum(rng.normal(0.0, 3e-4, total)))
    parity = absh * np.exp(rng.normal(0.0, 2e-4, total))
    bubble = np.log(absh / parity) * 10_000.0
    payload: dict = {
        "bar_end_epoch": epochs,
        "X": rng.normal(0, 0.5, (total, 110)).astype(np.float32),
        "feature_names": np.asarray(
            [f"f{index}" for index in range(110)], dtype="<U30"
        ),
        "bubble_bps": bubble.astype(np.float64),
        "parity_toman": parity,
        "abshodeh_toman": absh,
        "seq_cont": rng.normal(0, 0.3, (total, 64, 14)).astype(np.float16),
        "seq_valid": np.ones((total, 64), dtype=bool),
        "seq_side": np.tile(np.where(np.arange(64) % 2, 2, 1), (total, 1)).astype(
            np.uint8
        ),
        "seq_quantity": np.full((total, 64), 2, dtype=np.uint8),
        "seq_conditional": np.ones((total, 64), dtype=np.uint8),
        "seq_coded_ending": np.tile(np.arange(64) % 10, (total, 1)).astype(np.uint8),
        "fit_rows": np.arange(0, int(0.55 * total), dtype=np.int64),
        "val_rows": np.arange(int(0.60 * total), int(0.80 * total), dtype=np.int64),
        "eval_rows": np.arange(int(0.80 * total), total, dtype=np.int64),
        "cutoff_epoch": np.asarray([int(epochs[int(0.80 * total) - 1])]),
        "embargo_seconds": np.asarray([86_400]),
    }
    snapshot_path = root / "gpu_v3_snapshot.npz"
    np.savez(snapshot_path, **payload)
    return snapshot_path


class AuditStep2DataHygieneTests(unittest.TestCase):
    """HERAT_TRADES isolation plus exact elapsed-time horizon labelling."""

    def test_herat_trades_is_absent_from_leadlag_inputs(self) -> None:
        self.assertNotIn("HERAT_TRADES", sv.LEADLAG_ASSETS)
        self.assertNotIn("HERAT_TRADES", sv.LEADLAG_SHORT)
        self.assertEqual(
            [name for name in sv.CROSS_ASSET_FEATURE_NAMES if "trades" in name], []
        )

    def test_perturbing_herat_trades_keeps_leadlag_features_bit_identical(self) -> None:
        start = TICK - 300 * 400
        bars = {
            asset: _synthetic_bars(start, 400, drift=1e-5 * (index + 1))
            for index, asset in enumerate(sv.LEADLAG_ASSETS)
        }
        trades = _synthetic_bars(start, 400, drift=5e-3)
        bars_with_trades = dict(bars)
        bars_with_trades["HERAT_TRADES"] = trades
        wild = dict(bars_with_trades)
        wild["HERAT_TRADES"] = sv.AssetBars(
            asset=trades.asset,
            timeframe=trades.timeframe,
            bar_epoch=np.asarray(trades.bar_epoch),
            open=np.asarray(trades.open) * 1.5,
            high=np.asarray(trades.high) * 1.7,
            low=np.asarray(trades.low) * 0.5,
            close=np.asarray(trades.close) * 1.4,
            tick_count=np.asarray(trades.tick_count) * 3.0,
            trade_count=np.asarray(trades.trade_count) + 500.0,
            buy_count=np.asarray(trades.buy_count) + 500.0,
            sell_count=np.asarray(trades.sell_count) + 500.0,
        )
        query = np.asarray([start + 300 * 380], dtype=np.int64)
        names_a, matrix_a = sv.compute_leadlag_features(bars_with_trades, query)
        names_b, matrix_b = sv.compute_leadlag_features(wild, query)
        self.assertEqual(names_a, names_b)
        self.assertEqual(len(names_a), len(sv.CROSS_ASSET_FEATURE_NAMES))
        np.testing.assert_array_equal(matrix_a, matrix_b)

    def test_match_exact_horizon_targets_slip_boundaries(self) -> None:
        empty = sv.match_exact_horizon_targets(np.zeros(0, dtype=np.int64), 1_800)
        self.assertEqual(empty[0].size, 0)
        self.assertEqual(empty[1].size, 0)
        self.assertEqual(empty[2].size, 0)
        self.assertEqual(sv.HORIZON_MATCH_TOLERANCE_SECONDS, 600)
        epochs = np.asarray([0, 1_800, 3_600], dtype=np.int64)
        t_idx, t_ep, matched = sv.match_exact_horizon_targets(epochs, 1_800)
        np.testing.assert_array_equal(t_idx, np.asarray([1, 2, -1], dtype=np.int64))
        np.testing.assert_array_equal(
            t_ep, np.asarray([1_800, 3_600, -1], dtype=np.int64)
        )
        np.testing.assert_array_equal(matched, np.asarray([True, True, False]))
        # 600s of slip is still the same horizon; 601s is a different one.
        _idx, _ep, ok_600 = sv.match_exact_horizon_targets(
            np.asarray([0, 2_400], dtype=np.int64), 1_800
        )
        np.testing.assert_array_equal(ok_600, np.asarray([True, False]))
        idx_601, ep_601, ok_601 = sv.match_exact_horizon_targets(
            np.asarray([0, 2_401], dtype=np.int64), 1_800
        )
        np.testing.assert_array_equal(ok_601, np.asarray([False, False]))
        np.testing.assert_array_equal(idx_601, np.asarray([-1, -1], dtype=np.int64))
        np.testing.assert_array_equal(ep_601, np.asarray([-1, -1], dtype=np.int64))

    def test_closure_gap_splits_matured_from_placeholders(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = _write_pod_snapshot(Path(tmp) / "snap", n_rows=1_200, gap_after=480)
            payload = np.load(path, allow_pickle=True)
            epochs = np.asarray(payload["bar_end_epoch"], dtype=np.int64)
            absh = np.asarray(payload["abshodeh_toman"], dtype=np.float64)
            bubble = np.asarray(payload["bubble_bps"], dtype=np.float64)
            ds = sv.build_pod_dataset_from_snapshot(
                path, cutoff_epoch=int(epochs[995])
            )
        self.assertEqual(ds.meta["target_matching"], "exact_elapsed_time")
        self.assertEqual(ds.meta["target_max_slip_seconds"], 600)
        # A real 12h closure: the bars that would have matured inside it are not
        # labelled at all (no placeholder forward return, no fake target epoch).
        self.assertFalse(bool(np.any(ds.matured["60m"][468:480])))
        np.testing.assert_array_equal(
            ds.target_epochs["60m"][468:480], np.full(12, -1, dtype=np.int64)
        )
        np.testing.assert_array_equal(
            ds.target_indices["60m"][468:480], np.full(12, -1, dtype=np.int64)
        )
        np.testing.assert_array_equal(
            ds.targets["60m"][468:480], np.zeros(12, dtype=np.float64)
        )
        # The last row whose 60m horizon still closes inside the session matches.
        self.assertTrue(bool(ds.matured["60m"][467]))
        self.assertEqual(int(ds.target_epochs["60m"][467]), int(epochs[479]))
        # Normal rows use the exact elapsed price/bubble move, never a row count.
        for row in (50, 200, 500):
            target_epoch = int(epochs[row] + sv.HORIZON_SECONDS["60m"])
            column = int(np.flatnonzero(epochs == target_epoch)[0])
            self.assertTrue(bool(ds.matured["60m"][row]))
            self.assertEqual(int(ds.target_epochs["60m"][row]), target_epoch)
            self.assertEqual(int(ds.target_indices["60m"][row]), column)
            self.assertAlmostEqual(
                float(ds.targets["60m"][row]),
                float(10_000.0 * np.log(absh[column] / absh[row])),
                places=9,
            )
            self.assertAlmostEqual(
                float(ds.bubble_targets["60m"][row]),
                float(bubble[column] - bubble[row]),
                places=9,
            )

    def test_sixty_one_second_slip_is_never_matured(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = _write_pod_snapshot(
                Path(tmp) / "snap",
                offsets=[0, 300, 600, 1_200, 2_401, 2_701, 3_001],
            )
            ds = sv.build_pod_dataset_from_snapshot(path, cutoff_epoch=TICK + 1)
        # Row 0 needs T+1800 and only finds T+2401 (601s slip) -> excluded.
        self.assertFalse(bool(ds.matured["30m"][0]))
        self.assertEqual(int(ds.target_epochs["30m"][0]), -1)
        # Row 2 lands on T+2401 with a 1s slip -> matched.
        self.assertTrue(bool(ds.matured["30m"][2]))
        self.assertEqual(int(ds.target_epochs["30m"][2]), TICK + 2_401)

    def test_unmatured_validation_placeholders_never_move_bundles(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = _write_pod_snapshot(Path(tmp) / "snap", n_rows=1_200, gap_after=480)
            payload = np.load(path, allow_pickle=True)
            epochs = np.asarray(payload["bar_end_epoch"], dtype=np.int64)
            ds = sv.build_pod_dataset_from_snapshot(path, cutoff_epoch=int(epochs[995]))
        horizons = ("30m", "60m", "240m")
        masked: dict[str, np.ndarray] = {}
        for horizon in horizons:
            target = np.asarray(ds.targets[horizon], dtype=np.float64).copy()
            mature = np.asarray(ds.matured[horizon], dtype=bool)
            # ``±9999`` sentinel instead of the 0.0 placeholder.
            target[~mature] = np.where(target[~mature] >= 0.0, 9_999.0, -9_999.0)
            masked[horizon] = target
        self.assertFalse(bool(ds.matured["60m"][468:480].any()))
        self.assertFalse(bool(ds.matured["240m"][468:480].any()))

        clean_offer = sv.train_offer_microstructure_bundle(
            ds.offer_X,
            ds.targets,
            ds.overnight,
            ds.matured,
            ds.fit_rows,
            ds.val_rows,
            horizons=horizons,
            n_jobs=2,
            feature_names=ds.offer_names,
        )
        noisy_offer = sv.train_offer_microstructure_bundle(
            ds.offer_X,
            masked,
            ds.overnight,
            ds.matured,
            ds.fit_rows,
            ds.val_rows,
            horizons=horizons,
            n_jobs=2,
            feature_names=ds.offer_names,
        )
        clean_leadlag = sv.train_cross_asset_leadlag_bundle(
            ds.leadlag_X,
            ds.targets,
            ds.overnight,
            ds.matured,
            ds.fit_rows,
            ds.val_rows,
            horizons=horizons,
            n_jobs=2,
            feature_names=ds.leadlag_names,
        )
        noisy_leadlag = sv.train_cross_asset_leadlag_bundle(
            ds.leadlag_X,
            masked,
            ds.overnight,
            ds.matured,
            ds.fit_rows,
            ds.val_rows,
            horizons=horizons,
            n_jobs=2,
            feature_names=ds.leadlag_names,
        )
        clean_regime = sv.train_regime_time_bundle(
            ds.calendar,
            ds.targets,
            ds.fit_rows,
            ds.val_rows,
            overnight=ds.overnight,
            matured=ds.matured,
            horizons=horizons,
            n_jobs=2,
        )
        noisy_regime = sv.train_regime_time_bundle(
            ds.calendar,
            masked,
            ds.fit_rows,
            ds.val_rows,
            overnight=ds.overnight,
            matured=ds.matured,
            horizons=horizons,
            n_jobs=2,
        )
        for clean, noisy in (
            (clean_offer, noisy_offer),
            (clean_leadlag, noisy_leadlag),
        ):
            self.assertEqual(clean["horizons"], noisy["horizons"])
            self.assertEqual(clean["validation"], noisy["validation"])
            self.assertEqual(clean["bands"], noisy["bands"])
            for key in ("shrinkage", "blend"):
                if key in clean:
                    self.assertEqual(clean[key], noisy[key], key)
        for horizon in clean_offer["horizons"]:
            np.testing.assert_array_equal(
                np.asarray(clean_offer["models"][horizon].predict(ds.offer_X)),
                np.asarray(noisy_offer["models"][horizon].predict(ds.offer_X)),
            )
        for horizon in clean_leadlag["horizons"]:
            np.testing.assert_array_equal(
                np.asarray(clean_leadlag["models"][horizon].predict(ds.leadlag_X)),
                np.asarray(noisy_leadlag["models"][horizon].predict(ds.leadlag_X)),
            )
        self.assertEqual(clean_regime["validation"], noisy_regime["validation"])
        self.assertEqual(clean_regime["blend"], noisy_regime["blend"])
        for horizon in clean_regime["horizons"]:
            np.testing.assert_array_equal(
                np.asarray(clean_regime["models"][horizon].predict(
                    sv.build_regime_time_matrix(
                        ds.calendar,
                        clean_regime["eb_tables"][horizon],
                        horizon,
                        overnight=np.asarray(ds.overnight[horizon], dtype=bool),
                    )
                )),
                np.asarray(noisy_regime["models"][horizon].predict(
                    sv.build_regime_time_matrix(
                        ds.calendar,
                        noisy_regime["eb_tables"][horizon],
                        horizon,
                        overnight=np.asarray(ds.overnight[horizon], dtype=bool),
                    )
                )),
            )

        predictions = {
            pod: {horizon: np.zeros(ds.n_rows, dtype=np.float64) for horizon in horizons}
            for pod in meta.META_POD_ORDER
        }
        clean_meta = replay._val_meta_bundle(ds, predictions, horizons=horizons)
        noisy_meta = replay._val_meta_bundle(
            dataclasses.replace(ds, targets=masked), predictions, horizons=horizons
        )
        self.assertTrue(clean_meta["validation"])
        self.assertEqual(clean_meta["validation"], noisy_meta["validation"])
        self.assertEqual(
            clean_meta["scenario_priors_by_conflict"],
            noisy_meta["scenario_priors_by_conflict"],
        )
        self.assertEqual(clean_meta["global_weights"], noisy_meta["global_weights"])

    def test_score_eval_rows_uses_target_epochs_not_pre_cutoff_snapshot_matured(
        self,
    ) -> None:
        from core.market_intelligence.pod_orchestrator import central_meta_v2 as meta
        from core.market_intelligence.pod_orchestrator import replay_10d as replay

        n = 12
        t0 = 1_795_000_000
        epochs = (t0 + 300 * np.arange(n, dtype=np.int64)).astype(np.int64)
        absh = np.full(n, ORIGIN_TOMAN, dtype=np.float64)
        parity = np.full(n, ORIGIN_TOMAN * 0.995, dtype=np.float64)
        bubble = np.log(absh / parity) * 10_000.0
        # Snapshot freezes pre-cutoff training mask (matured=False for ALL eval rows),
        # while row -3 has a valid exact target_epoch > 0 and row -2 crosses a gap (-1).
        ds = sv.PodDataset(
            epochs=epochs,
            absh_close=absh,
            parity_toman=parity,
            bubble_bps=bubble,
            offer_names=["f0"],
            offer_X=np.zeros((n, 1), dtype=np.float64),
            regime_feats=sv.compute_regime_features(absh, bubble),
            regime_thresholds={},
            regime_probs=np.full(
                (n, len(meta.MARKET_REGIMES)),
                1.0 / len(meta.MARKET_REGIMES),
                dtype=np.float64,
            ),
            regime_codes=np.zeros(n, dtype=np.int64),
            vol_scale=np.ones(n, dtype=np.float64),
            calendar={},
            leadlag_names=[],
            leadlag_X=np.zeros((n, 0), dtype=np.float64),
            targets={"60m": np.zeros(n, dtype=np.float64)},
            overnight={"60m": np.zeros(n, dtype=bool)},
            matured={"60m": np.zeros(n, dtype=bool)},
            target_epochs={
                "60m": np.asarray(
                    [t0 + 3_600] * (n - 2) + [-1, -1], dtype=np.int64
                )
            },
        )
        cutoff = int(epochs[-4])
        scored_epoch = int(epochs[-3])
        skipped_epoch = int(epochs[-2])
        price_grid = {
            (scored_epoch, "60m"): {replay.JOINT_MODEL: ORIGIN_TOMAN},
            (skipped_epoch, "60m"): {replay.JOINT_MODEL: ORIGIN_TOMAN},
        }
        actuals = {
            (scored_epoch, "60m"): ORIGIN_TOMAN * 1.001,
            (skipped_epoch, "60m"): ORIGIN_TOMAN * 1.002,
        }

        class _StubHeratIndex:
            def blend(self, _epoch: int, _horizon: str) -> tuple[float, str, int]:
                return 0.0, "OK", 60

        predictions = {
            pod: {"60m": np.zeros(n, dtype=np.float64)}
            for pod in meta.META_POD_ORDER
        }
        scored = replay._score_eval_rows(
            ds,
            cutoff_epoch=cutoff,
            horizons=("60m",),
            price_grid=price_grid,
            actuals=actuals,
            herat_index=_StubHeratIndex(),  # type: ignore[arg-type]
            predictions=predictions,
            meta_bundle={},
        )
        self.assertEqual(len(scored["v2_rows"]), 1)
        self.assertEqual(int(scored["v2_rows"][0]["tick_epoch"]), scored_epoch)
        self.assertEqual(int(scored["skipped_unmatured_rows"]), 1)


class ExpiredPodSignalTests(unittest.TestCase):
    """P0-2: an expired forecast is dropped before it can steer the centre."""

    def test_expired_price_anchor_is_rejected_everywhere(self) -> None:
        bundle = meta.train_central_meta_v2_bundle(
            **_meta_training_inputs(), horizons=("60m",)
        )
        expired = _signal(
            "price_anchor_pod",
            "60m",
            60.0,
            evidence={"target_epoch": TICK - 480},
        )
        self.assertTrue(pc.is_signal_expired(expired, TICK))
        self.assertFalse(pc.is_signal_expired(expired, TICK - 960))

        age_index = _signal_index_with_expired(expired)
        self.assertNotIn(("price_anchor_pod", "60m"), age_index)
        self.assertNotIn("price_anchor_pod", meta._pod_bps_index([expired], "60m", TICK))

        fresh = [s for s in _meta_signals(("60m",)) if s.pod_name != "price_anchor_pod"]
        health = [_healthy(name) for name in pc.CORE_POD_NAMES]
        baseline = synthesize_central_layer1(
            TICK, fresh, health, market_ctx=_market_ctx(), meta_bundle=bundle
        )
        poisoned = synthesize_central_layer1(
            TICK, fresh + [expired], health, market_ctx=_market_ctx(), meta_bundle=bundle
        )
        base_pack = next(p for p in baseline["packs"] if p.horizon == "60m")
        bad_pack = next(p for p in poisoned["packs"] if p.horizon == "60m")

        self.assertNotIn("price_anchor_pod", bad_pack.learned_pod_weights)
        self.assertEqual(bad_pack.learned_pod_weights, base_pack.learned_pod_weights)
        self.assertEqual(bad_pack.anchor_price_toman, base_pack.anchor_price_toman)
        self.assertLess(bad_pack.anchor_price_toman, ORIGIN_TOMAN * 1.004)

        # A *fresh* anchor at the same +60 bps still moves the central anchor.
        live = _signal(
            "price_anchor_pod",
            "60m",
            60.0,
            evidence={"target_epoch": TICK + 3_600},
        )
        pulled = synthesize_central_layer1(
            TICK, fresh + [live], health, market_ctx=_market_ctx(), meta_bundle=bundle
        )
        pulled_pack = next(p for p in pulled["packs"] if p.horizon == "60m")
        self.assertGreater(
            pulled_pack.anchor_price_toman, bad_pack.anchor_price_toman
        )
        # P0-5: the market snapshot follows the post-meta 60m anchor exactly.
        self.assertAlmostEqual(
            pulled["market_snapshot"]["anchor_price_toman"],
            pulled_pack.anchor_price_toman,
            places=2,
        )
        self.assertAlmostEqual(
            poisoned["market_snapshot"]["anchor_price_toman"],
            bad_pack.anchor_price_toman,
            places=2,
        )


def _signal_index_with_expired(signal: pc.PodSignal) -> dict:
    from core.market_intelligence.pod_orchestrator import central_layer1 as cl

    return cl._signal_index([signal], tick_epoch=TICK)


class ScenarioBubbleDeltaTests(unittest.TestCase):
    """P0-4: each scenario keeps its own Layer-1 bubble delta."""

    def test_apply_preserves_distinct_expected_bubble_delta_bps(self) -> None:
        bundle = meta.train_central_meta_v2_bundle(
            **_meta_training_inputs(), horizons=("60m",)
        )
        pack = _meta_pack()
        deltas = (12.0, 6.0, -9.6)
        for item, value in zip(pack.scenarios, deltas):
            item.expected_bubble_delta_bps = value

        out = meta.apply_central_meta_v2(
            TICK, _meta_signals(("60m",)), [pack], None, meta_bundle=bundle
        )[0]
        preserved = [item.expected_bubble_delta_bps for item in out.scenarios]
        self.assertEqual(preserved, list(deltas))
        self.assertEqual(len(set(preserved)), 3)


class P1TrainLiveParityTests(unittest.TestCase):
    """Phase P1: regime keys, exact timestamp lags, purged CV, clean parity."""

    def test_direction_row_reads_canonical_regime_keys(self) -> None:
        probs = {
            "TREND_UP_HIGH_VOL": 0.1112,
            "TREND_DOWN_HIGH_VOL": 0.3674,
            "CALM_RANGE": 0.0944,
            "SHOCK_DIVERGENCE": 0.4271,
        }
        row = meta._direction_row(
            meta_bps=5.0,
            pod_bps={},
            conflict=0.0,
            vol_scale=1.0,
            night=False,
            regime_probs=probs,
        )
        self.assertEqual(row.shape, (len(meta.META_DIRECTION_FEATURES),))
        np.testing.assert_allclose(
            row[-4:], [0.1112, 0.3674, 0.0944, 0.4271], rtol=0.0, atol=1e-12
        )
        # Legacy short codes still populate the same four columns.
        legacy = {
            "TREND_UP": 0.25,
            "TREND_DOWN": 0.25,
            "CALM_RANGE": 0.25,
            "STRESS_SHOCK": 0.25,
        }
        legacy_row = meta._direction_row(
            meta_bps=5.0,
            pod_bps={},
            conflict=0.0,
            vol_scale=1.0,
            night=False,
            regime_probs=legacy,
        )
        np.testing.assert_allclose(
            legacy_row[-4:], [0.25, 0.25, 0.25, 0.25], rtol=0.0, atol=1e-12
        )

    def _leadlag_bars(self) -> dict:
        start = TICK - 300 * 500
        epochs = start + 300 * np.arange(500, dtype=np.int64)

        def _bars(asset: str, base: float, drift: float, wave: float) -> "sv.AssetBars":
            steps = np.arange(500, dtype=np.float64)
            close = base * np.exp(drift * steps + wave * np.sin(steps / 7.0))
            return sv.AssetBars(
                asset=asset,
                timeframe="5m",
                bar_epoch=epochs,
                open=close.copy(),
                high=close * 1.0005,
                low=close * 0.9995,
                close=close,
                tick_count=np.full(500, 10.0),
                trade_count=np.full(500, 5.0),
                buy_count=np.full(500, 3.0),
                sell_count=np.full(500, 2.0),
            )

        return {
            "ABSHODEH_PAPER_TOMORROW": _bars(
                "ABSHODEH_PAPER_TOMORROW", 1e8, 2e-4, 4e-4
            ),
            "ABSHODEH_PAPER_TODAY": _bars("ABSHODEH_PAPER_TODAY", 1e8, 1e-4, 3e-4),
            "ABSHODEH_PHYSICAL_TOMORROW": _bars(
                "ABSHODEH_PHYSICAL_TOMORROW", 1e8, 3e-4, 5e-4
            ),
            "ABSHODEH_SWIM_TOMORROW": _bars(
                "ABSHODEH_SWIM_TOMORROW", 1e8, 1.5e-4, 6e-4
            ),
            "HERAT_PAPER_TOMORROW": _bars("HERAT_PAPER_TOMORROW", 3e5, 4e-4, 8e-4),
            "HERAT_CASH": _bars("HERAT_CASH", 3e5, 1e-4, 2e-4),
        }

    def test_leadlag_single_row_matches_full_grid(self) -> None:
        bars = self._leadlag_bars()
        grid_epochs = np.asarray(bars["HERAT_PAPER_TOMORROW"].bar_epoch)[100:]
        names, full = sv.compute_leadlag_features(bars, grid_epochs)
        for name in (
            "herat_tom_vs_cash_chg_60m_bps",
            "absh_paper_tom_vs_today_chg_30m_bps",
            "absh_paper_tom_vs_today_chg_60m_bps",
            "absh_physical_tom_vs_paper_tom_chg_30m_bps",
            "absh_physical_tom_vs_paper_tom_chg_60m_bps",
            "absh_swim_tom_vs_paper_tom_chg_30m_bps",
            "absh_swim_tom_vs_paper_tom_chg_60m_bps",
        ):
            column = full[:, names.index(name)]
            self.assertGreater(float(np.max(np.abs(column))), 0.0, name)
        for position in (0, 37, 120, len(grid_epochs) - 1):
            tick = int(grid_epochs[position])
            one_names, one = sv.compute_leadlag_features(
                bars, np.asarray([tick], dtype=np.int64)
            )
            self.assertEqual(one_names, names)
            np.testing.assert_allclose(
                one[0], full[position], rtol=0.0, atol=1e-9, err_msg=str(tick)
            )


    def test_classify_regime_probabilities_agree_with_rule_regime(self) -> None:
        regimes = {
            "vol_ratio": np.asarray([1.0, 1.0, 1.0, 3.0]),
            "bubble_z_288": np.asarray([0.0, 0.0, 0.0, 3.0]),
            "z_trend_4h": np.asarray([2.5, -2.5, 0.2, 0.1]),
            "vol_2h": np.asarray([1.2, 1.2, 1.2, 3.0]),
            "cross_divergence": np.asarray([0.0, 0.0, 0.0, 1.6]),
        }
        thresholds = {
            "vol_shock_q": 1.5,
            "bub_shock_q": 2.0,
            "trend_q": 1.0,
            "median_vol": 1.2,
        }
        out = sv.classify_regime_series(regimes, thresholds)
        expected = [
            "TREND_UP_HIGH_VOL",
            "TREND_DOWN_HIGH_VOL",
            "CALM_RANGE",
            "SHOCK_DIVERGENCE",
        ]
        self.assertEqual([str(code) for code in out["regimes"]], expected)
        probs = np.asarray(out["probs"], dtype=np.float64)
        np.testing.assert_allclose(
            probs.sum(axis=1), np.ones(4), rtol=0.0, atol=1e-12
        )
        argmax = [pc.MARKET_REGIMES[int(np.argmax(row))] for row in probs]
        self.assertEqual(argmax, expected)
        # Random sweep: ``argmax(probs)`` never disagrees with the rule regime.
        rng = np.random.default_rng(11)
        sweep = {
            "vol_ratio": rng.uniform(0.3, 3.0, 400),
            "bubble_z_288": rng.normal(0.0, 2.5, 400),
            "z_trend_4h": rng.normal(0.0, 2.5, 400),
            "vol_2h": rng.uniform(0.5, 9.0, 400),
            "cross_divergence": rng.uniform(0.0, 2.0, 400),
        }
        sweep_out = sv.classify_regime_series(sweep, thresholds)
        sweep_probs = np.asarray(sweep_out["probs"], dtype=np.float64)
        sweep_argmax = np.asarray(
            [pc.MARKET_REGIMES[int(np.argmax(row))] for row in sweep_probs],
            dtype=object,
        )
        np.testing.assert_array_equal(
            sweep_argmax, np.asarray(sweep_out["regimes"], dtype=object)
        )

    def test_latest_regime_state_computes_cross_divergence(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            db = tmp_path / "ohlcv.sqlite3"
            _ohlcv_db(
                db,
                {
                    "ABSHODEH_PAPER_TOMORROW": _trend_bars(
                        TICK, 900, start=ORIGIN_TOMAN, drift=0.0
                    ),
                    "HERAT_PAPER_TOMORROW": _trend_bars(
                        TICK, 900, start=300_000.0, drift=3e-4
                    ),
                    "XAUUSD": _trend_bars(TICK, 900, start=3_700.0, drift=1e-5),
                },
            )
            state = sv.latest_regime_state(
                TICK,
                ohlcv_db_path=db,
                shadow_ledger_path=tmp_path / "missing.sqlite3",
                bundle_path=tmp_path / "missing.pkl",
            )
        self.assertTrue(state["herat_divergence_available"])
        self.assertTrue(state["xau_divergence_available"])
        self.assertGreater(float(state["cross_divergence"]), 0.0)
        self.assertIn(state["regime_code"], pc.MARKET_REGIMES)


    def test_live_herat_clock_prior_is_non_zero_and_causal(self) -> None:
        from unittest import mock

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            db = tmp_path / "ohlcv.sqlite3"
            _mtf_ohlcv_db(db, TICK)
            snapshot = tmp_path / "ta_snapshot.json"
            _ta_snapshot(snapshot, TICK)
            bundle_path = tmp_path / "herat.pkl"
            with open(bundle_path, "wb") as handle:
                pickle.dump(
                    _herat_bundle(
                        10.0, {"p10_bps": -3.0, "p90_bps": 5.0}, convention=None
                    ),
                    handle,
                    protocol=5,
                )
            captured: dict = {}
            real = podmod.compute_herat_domain_features

            def _spy(bars_5m, *, targets=None):
                out = real(bars_5m, targets=targets)
                captured["targets"] = targets
                captured["names"] = list(out[0])
                captured["matrix"] = np.asarray(out[1], dtype=np.float64).copy()
                return out

            with mock.patch.object(
                podmod, "compute_herat_domain_features", side_effect=_spy
            ):
                signals, health = podmod.run_herat_pod(
                    TICK,
                    ohlcv_db_path=db,
                    bundle_path=bundle_path,
                    ta_snapshot_path=snapshot,
                )
            self.assertNotEqual(health.status, "OFFLINE", health.error_msg)
            self.assertEqual(len(signals), 3)
            self.assertIsNotNone(captured.get("targets"))
            names = captured["names"]
            matrix = captured["matrix"]
            for horizon in pc.POD_HORIZONS:
                name = f"herat_clock_prior_{horizon}"
                self.assertIn(name, names)
                column = matrix[:, names.index(name)]
                self.assertGreater(float(np.max(np.abs(column))), 0.0, name)
                self.assertNotEqual(float(column[-1]), 0.0, name)

            # Suffix perturbation: dropping bars after ``TICK - 1h`` must leave
            # every earlier clock-prior row bit-identical.
            full_bars, _mtf = podmod._load_herat_frames(db, TICK)
            short_bars, _mtf_short = podmod._load_herat_frames(db, TICK - 3_600)
            full_targets = podmod.build_herat_targets(
                full_bars["HERAT_PAPER_TOMORROW"], pc.POD_HORIZONS
            )
            short_targets = podmod.build_herat_targets(
                short_bars["HERAT_PAPER_TOMORROW"], pc.POD_HORIZONS
            )
            full_names, full_X, _ = real(full_bars, targets=full_targets)
            short_names, short_X, _ = real(short_bars, targets=short_targets)
            self.assertEqual(full_names, short_names)
            common = int(short_X.shape[0])
            self.assertGreater(common, 100)
            np.testing.assert_allclose(short_X, full_X[:common], rtol=0.0, atol=1e-12)


    def test_inner_splits_purge_label_maturity(self) -> None:
        n = 400
        origin = (TICK + 300 * np.arange(n, dtype=np.int64)).astype(np.int64)
        target = origin + 14_400
        idx = np.arange(n, dtype=np.int64)
        splits = meta._inner_splits(
            idx,
            blocks=3,
            origin_epochs=origin,
            target_epochs=target,
            horizon_seconds=14_400,
        )
        self.assertTrue(splits)
        for train_slice, test_slice in splits:
            val_start = int(np.min(origin[test_slice]))
            self.assertTrue(bool(np.all(target[train_slice] <= val_start)))
            self.assertGreaterEqual(int(train_slice.size), 20)
            self.assertGreaterEqual(int(test_slice.size), 10)
        # Without the maturity inputs the legacy behaviour is bit-identical.
        legacy = meta._inner_splits(idx, blocks=3)
        self.assertEqual(len(legacy), len(splits))
        np.testing.assert_array_equal(legacy[0][1], splits[0][1])

    def test_val_meta_bundle_gets_real_conflict_and_purged_cv(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = _write_pod_snapshot(Path(tmp) / "snap", n_rows=1_200)
            payload = np.load(path, allow_pickle=True)
            epochs = np.asarray(payload["bar_end_epoch"], dtype=np.int64)
            ds = sv.build_pod_dataset_from_snapshot(
                path, cutoff_epoch=int(epochs[995])
            )
        n = int(ds.n_rows)
        steps = np.arange(n, dtype=np.float64)
        swing = np.where(np.arange(n) % 6 < 3, -28.0, 6.0)
        predictions: dict[str, dict[str, np.ndarray]] = {
            pod: {} for pod in meta.META_POD_ORDER
        }
        for horizon in pc.POD_HORIZONS:
            predictions["bubble_pod"][horizon] = 18.0 + 2.0 * np.sin(steps / 9.0)
            predictions["offer_microstructure_pod"][horizon] = 14.0 + np.cos(
                steps / 5.0
            )
            predictions["herat_pod"][horizon] = swing
            predictions["structure_global_pod"][horizon] = 0.9 * swing
            predictions["cross_asset_leadlag_pod"][horizon] = 0.8 * swing
            predictions["regime_time_pod"][horizon] = np.zeros(n)
            predictions["price_anchor_pod"][horizon] = np.zeros(n)
        bundle = replay._val_meta_bundle(ds, predictions, horizons=pc.POD_HORIZONS)
        conflict_index = meta.META_DIRECTION_FEATURES.index("conflict_score")
        checked = 0
        for horizon in pc.POD_HORIZONS:
            model = (bundle.get("direction") or {}).get(horizon)
            if model is None:
                continue
            checked += 1
            self.assertGreater(
                float(model["feature_std"][conflict_index]), 1e-4, horizon
            )
            self.assertIs(
                bundle["inner_cv"][horizon]["purged_inner_splits"], True, horizon
            )
        self.assertGreaterEqual(checked, 1)


    def test_snapshot_dataset_recomputes_canonical_parity_and_bubble(self) -> None:
        from core.market_intelligence.bubble_lab_tape import OUNCE_TO_MESGHAL_705

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            path = _write_pod_snapshot(tmp_path / "snap", n_rows=360)
            payload = np.load(path, allow_pickle=True)
            epochs = np.asarray(payload["bar_end_epoch"], dtype=np.int64)
            absh = np.asarray(payload["abshodeh_toman"], dtype=np.float64)
            stale_parity = np.asarray(payload["parity_toman"], dtype=np.float64)
            # Force a stale ``HERAT_TODAY``-style parity into the snapshot.
            payload_dict = {
                key: np.asarray(value) for key, value in payload.items()
            }
            payload_dict["parity_toman"] = stale_parity * 1.01
            np.savez(path, **payload_dict)
            db = tmp_path / "ohlcv.sqlite3"
            steps = np.arange(epochs.size, dtype=np.float64)
            herat = 300_000.0 * (1.0 + 2e-4 * steps)
            xau = 3_700.0 * (1.0 + 5e-5 * steps)
            _ohlcv_db(
                db,
                {
                    "HERAT_PAPER_TOMORROW": [
                        (int(epoch) - 300, float(price))
                        for epoch, price in zip(epochs, herat)
                    ],
                    "XAUUSD": [
                        (int(epoch) - 300, float(price))
                        for epoch, price in zip(epochs, xau)
                    ],
                },
            )
            cutoff = int(epochs[int(0.8 * epochs.size)])
            clean = sv.build_pod_dataset_from_snapshot(
                path, ohlcv_db_path=db, cutoff_epoch=cutoff
            )
            untouched = sv.build_pod_dataset_from_snapshot(
                path, cutoff_epoch=cutoff
            )
        expected_parity = (xau * herat) / OUNCE_TO_MESGHAL_705
        np.testing.assert_allclose(
            clean.parity_toman, expected_parity, rtol=1e-12, atol=1e-6
        )
        np.testing.assert_allclose(
            clean.bubble_bps,
            10_000.0 * np.log(absh / expected_parity),
            rtol=1e-10,
            atol=1e-6,
        )
        # No OHLCV context -> the synthetic snapshot columns stay untouched.
        np.testing.assert_allclose(
            untouched.parity_toman, stale_parity * 1.01, rtol=1e-12, atol=1e-6
        )
        self.assertGreater(
            float(np.max(np.abs(clean.parity_toman - stale_parity * 1.01))), 0.0
        )


if __name__ == "__main__":
    unittest.main()
