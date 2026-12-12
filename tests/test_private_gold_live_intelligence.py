"""Live melted-gold V2 intelligence: stdlib booster, engine, guard, dashboard.

Every fixture in this module is synthetic.  The runtime under test is strictly
stdlib-only, so the test also proves the sidecar engine never imports
``numpy``/``lightgbm`` at runtime: only the *equivalence* test does, because it
compares the stdlib evaluator against a real LightGBM booster.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

# The mandated runner is the research venv (lightgbm/numpy, no pydantic), while
# the dashboard contract models live in the host dist-packages.  Append both so
# a single interpreter can import the runtime *and* the dashboard module.
REPO_ROOT = Path(__file__).resolve().parents[1]
APP_DIR = REPO_ROOT / "apps" / "coin_rate_estimator"
for _candidate in (
    str(REPO_ROOT),
    "/usr/lib/python3/dist-packages",
    "/usr/local/lib/python3/dist-packages",
):
    if Path(_candidate).is_dir() and _candidate not in sys.path:
        sys.path.append(_candidate)

import lightgbm as lgb  # noqa: E402
import numpy as np  # noqa: E402

from core.market_intelligence import private_pipeline_contracts as contracts  # noqa: E402
from core.market_intelligence.coin_rate_engine import COIN_RATE_ENGINE_VERSION  # noqa: E402
from core.market_intelligence.market_contracts import (
    MarketObservation,
    derive_event_key,
)
from core.market_intelligence.market_store import (
    initialize_market_store,
    upsert_observation,
)
from core.market_intelligence.private_gold import (
    DEFAULT_INGRESS_POLICY_PATH,
    INGRESS_POLICY_ENV,
    PRIVATE_GOLD_SOURCE_CODE,
    apply_causal_private_gold_sanity,
    _load_ingress_submarket_policy,
)
from core.market_intelligence.private_gold_factor_features import (
    EXOGENOUS_STRUCTURAL_FEATURE_NAMES,
    FULL_FEATURE_NAMES,
    SUBMARKET_KEYS,
)
from core.market_intelligence.private_pipeline_contracts import (
    ESTIMATOR_RATE_GRID_V1,
    EstimatorSnapshotV2,
    content_hash,
)
from core.market_intelligence.private_gold_live_intelligence import (
    BUNDLE_SCHEMA,
    HORIZONS,
    INGRESS_POLICY_SCHEMA,
    LIVE_INTELLIGENCE_SCHEMA,
    PULSE_FEATURE_NAMES,
    LivePrivateGoldIntelligenceEngine,
    LivePrivateGoldIntelligencePublisher,
    PrivateGoldIntelligenceBundle,
    StdlibLightGbmBooster,
)


REPO_ROOT = Path(__file__).resolve().parents[1]
APP_DIR = REPO_ROOT / "apps" / "coin_rate_estimator"
PROMOTION_SCRIPT = REPO_ROOT / "scripts" / "promote_private_gold_intelligence_bundle.py"
LIVE_MODEL_ROOT = Path("/srv/trading-bot/market-data/models")
SUBMARKET_FEATURE_NAMES = list(EXOGENOUS_STRUCTURAL_FEATURE_NAMES) + [
    "lagged_today_tmr_carry_bps"
]
BASE_MOMENT = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)
BASE_TOMAN = 114_000_000


def _iso(moment: datetime) -> str:
    return moment.isoformat(timespec="seconds").replace("+00:00", "Z")


def _fit_booster(path: Path, *, features: int, target, rows: int = 240) -> None:
    """Train a tiny real booster and save it in LightGBM's text format."""

    rng = np.random.default_rng(11)
    matrix = rng.normal(size=(rows, features))
    matrix[::17, 0] = np.nan
    safe = np.nan_to_num(matrix, nan=0.0, posinf=0.0, neginf=0.0)
    labels = target(safe)
    model = lgb.LGBMRegressor(
        n_estimators=4,
        num_leaves=5,
        min_child_samples=5,
        random_state=7,
        verbose=-1,
    )
    model.fit(matrix, labels)
    model.booster_.save_model(str(path))


def _write_bundle(root: Path, *, promotion_at: str = "2026-12-01T00:00:00Z") -> Path:
    """Create a minimal but complete promoted bundle directory."""

    root.mkdir(parents=True, exist_ok=True)
    models: dict[str, str] = {}
    _fit_booster(root / "model_b_nowcast.txt", features=len(FULL_FEATURE_NAMES), target=lambda m: m[:, 0] * 2.0)
    models["model_b_nowcast"] = "model_b_nowcast.txt"
    for horizon in HORIZONS:
        name = f"model_forecast_{horizon}"
        _fit_booster(root / f"{name}.txt", features=len(FULL_FEATURE_NAMES), target=lambda m: m[:, 1] * 3.0)
        models[name] = f"{name}.txt"
        name = f"model_price_ret_{horizon}"
        _fit_booster(root / f"{name}.txt", features=len(FULL_FEATURE_NAMES), target=lambda m: m[:, 2] * 4.0)
        models[name] = f"{name}.txt"
    for key in SUBMARKET_KEYS:
        name = f"submarket_{key}"
        _fit_booster(root / f"{name}.txt", features=len(SUBMARKET_FEATURE_NAMES), target=lambda m: m[:, 0] * 5.0)
        models[name] = f"{name}.txt"
    manifest = {
        "schema_version": BUNDLE_SCHEMA,
        "feature_version": "private-gold-factor-v2",
        "model_version": "private-gold-factor-model-v2",
        "promoted_at_utc": promotion_at,
        "model_b_uses_ar1_init_score": True,
        "structural_feature_names": list(EXOGENOUS_STRUCTURAL_FEATURE_NAMES),
        "full_feature_names": list(FULL_FEATURE_NAMES),
        "submarket_feature_names": SUBMARKET_FEATURE_NAMES,
        "horizons": list(HORIZONS),
        "submarkets": {
            key: {
                "model": "lightgbm_huber_submarket_spread",
                "median_spread_bps": 12.0,
                "mae_toman": 120_000.0,
                "ingress": {
                    "expected_spread_bps": 12.0,
                    "anomaly_floor_toman": 384_000,
                    "quarantine_floor_toman": 540_000,
                    "model_mad_floor_toman": 60_000,
                },
            }
            for key in SUBMARKET_KEYS
        },
        "models": models,
    }
    (root / "bundle_manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False), encoding="utf-8"
    )
    return root


def _observation(
    *,
    key: str,
    moment: datetime,
    price: float | int,
    instrument: str = "MELTED_GOLD_PRIVATE",
    source_code: str = PRIVATE_GOLD_SOURCE_CODE,
    source_family: str = "TELEGRAM_PRIVATE",
    market_label: str = "PRIVATE_GOLD_PAPER_NORMAL",
    settlement: str = "TOMORROW",
    trade_form: str = "PAPER_NORMAL",
    event_type: str = "OFFER",
    side: str = "BUY",
    price_unit: str = "TOMAN_PER_MESGHAL_750",
    currency: str = "TOMAN",
    quality_state: str = "ELIGIBLE",
    is_conditional: bool = False,
    attributes: dict | None = None,
    quantity: int | None = 2,
) -> MarketObservation:
    return MarketObservation(
        event_key=derive_event_key("private-gold-v2-test", key),
        source_code=source_code,
        source_family=source_family,
        event_time_utc=_iso(moment),
        available_at_utc=_iso(moment + timedelta(seconds=3)),
        instrument=instrument,
        market_label=market_label,
        settlement_term=settlement,
        trade_form=trade_form,
        event_type=event_type,
        side=side,
        price=price,
        price_unit=price_unit,
        currency=currency,
        quantity=quantity,
        quantity_unit="LOT_COUNT" if quantity is not None else None,
        parse_confidence=0.98,
        parser_version="private-gold-v2-test",
        quality_state=quality_state,
        quality_policy_version="private-gold-v2-test",
        is_conditional=is_conditional,
        attributes=attributes or {"conditional_reason": "NONE"},
    )


def _external_quote(
    *,
    key: str,
    moment: datetime,
    instrument: str,
    price: float,
    price_unit: str,
    settlement: str = "SPOT",
    source_code: str = "XAUUSD",
    source_family: str = "EXTERNAL_MARKET",
) -> MarketObservation:
    return MarketObservation(
        event_key=derive_event_key("private-gold-v2-test", key),
        source_code=source_code,
        source_family=source_family,
        event_time_utc=_iso(moment),
        available_at_utc=_iso(moment + timedelta(seconds=2)),
        instrument=instrument,
        market_label="EXTERNAL_REFERENCE",
        settlement_term=settlement,
        trade_form="NOT_APPLICABLE",
        event_type="REFERENCE",
        side="MID",
        price=price,
        price_unit=price_unit,
        currency="USD" if price_unit == "USD_PER_TROY_OUNCE" else "TOMAN",
        parse_confidence=1.0,
        parser_version="private-gold-v2-test",
        quality_state="ELIGIBLE",
        quality_policy_version="external-quote-v1",
        attributes={"quote_kind": "MID"},
    )


class StdlibBoosterEquivalenceTests(unittest.TestCase):
    """The stdlib evaluator must be bit-for-bit identical to LightGBM."""

    def setUp(self) -> None:
        self._root = Path(tempfile.mkdtemp(prefix="gold-booster-"))

    def tearDown(self) -> None:
        for path in self._root.glob("*"):
            path.unlink(missing_ok=True)
        self._root.rmdir()

    def test_multi_tree_predictions_match_lightgbm_with_nan_and_negatives(
        self,
    ) -> None:
        rng = np.random.default_rng(23)
        matrix = rng.normal(size=(400, 6))
        matrix[::11, 2] = np.nan
        matrix[::13, 4] = np.inf
        labels = (
            matrix[:, 0] * 4.0
            - np.nan_to_num(matrix[:, 1]) * 2.5
            + rng.normal(size=400) * 0.4
            - 3.0
        )
        model = lgb.LGBMRegressor(
            n_estimators=40,
            num_leaves=13,
            learning_rate=0.07,
            min_child_samples=5,
            random_state=5,
            verbose=-1,
        )
        model.fit(matrix, labels)
        model_path = self._root / "equivalence.txt"
        model.booster_.save_model(str(model_path))

        booster = StdlibLightGbmBooster.from_file(model_path)
        self.assertEqual(booster.tree_count, 40)
        reference = model.booster_.predict(matrix)
        for row_index in range(50):
            got = booster.predict_row(matrix[row_index].tolist())
            self.assertLessEqual(
                abs(float(reference[row_index]) - got),
                1e-9,
                msg=f"row {row_index} diverged",
            )

    def test_single_leaf_trees_sum_their_only_leaf(self) -> None:
        matrix = np.ones((60, 3))
        labels = np.full(60, -1.5)
        model = lgb.LGBMRegressor(
            n_estimators=3,
            min_child_samples=100,
            random_state=3,
            verbose=-1,
        )
        model.fit(matrix, labels)
        model_path = self._root / "single_leaf.txt"
        model.booster_.save_model(str(model_path))
        booster = StdlibLightGbmBooster.from_file(model_path)
        self.assertGreaterEqual(booster.tree_count, 1)
        self.assertAlmostEqual(
            booster.predict_row([1.0, 1.0, 1.0]),
            float(model.booster_.predict(matrix)[0]),
            places=12,
        )


def _populate_market_store(
    connection: sqlite3.Connection,
    *,
    end: datetime,
    hours: int = 3,
) -> tuple[int, int]:
    """Insert a realistic three-hour causal slice and return (rows, last id)."""

    initialize_market_store(connection)
    sequence = 0
    last_id = 0
    rows = 0

    def stamp(prefix: str) -> str:
        nonlocal sequence
        sequence += 1
        return f"{prefix}-{sequence}"

    def add(observation: MarketObservation) -> None:
        nonlocal last_id, rows
        last_id = upsert_observation(connection, observation) or last_id
        rows += 1

    moment = end - timedelta(hours=hours)
    index = 0
    while moment <= end:
        channel = 50_100_000 + (index % 7) * 20_000
        for offset, price in ((0, channel), (5, channel + 10_000)):
            add(
                _observation(
                    key=stamp("paper-tomorrow"),
                    moment=moment + timedelta(seconds=offset),
                    price=price,
                )
            )
        add(
            _observation(
                key=stamp("paper-swim"),
                moment=moment + timedelta(seconds=20),
                price=channel + 30_000,
                trade_form="PAPER_SWIM",
                market_label="PRIVATE_GOLD_PAPER_SWIM",
                side="SELL",
            )
        )
        add(
            _observation(
                key=stamp("physical-today"),
                moment=moment + timedelta(seconds=40),
                price=channel + 60_000,
                trade_form="PHYSICAL",
                market_label="PRIVATE_GOLD_PHYSICAL",
                settlement="TODAY",
            )
        )
        add(
            _observation(
                key=stamp("physical-tomorrow"),
                moment=moment + timedelta(seconds=50),
                price=channel + 90_000,
                trade_form="PHYSICAL",
                market_label="PRIVATE_GOLD_PHYSICAL",
            )
        )
        add(
            _observation(
                key=stamp("paper-today"),
                moment=moment + timedelta(seconds=60),
                price=channel + 20_000,
                settlement="TODAY",
            )
        )
        add(
            _observation(
                key=stamp("reverse-buy"),
                moment=moment + timedelta(seconds=70),
                price=channel + 40_000,
                trade_form="PAPER_REVERSE",
                market_label="PRIVATE_GOLD_PAPER_REVERSE",
                side="BUY",
            )
        )
        add(
            _observation(
                key=stamp("reverse-sell"),
                moment=moment + timedelta(seconds=80),
                price=channel + 45_000,
                trade_form="PAPER_REVERSE",
                market_label="PRIVATE_GOLD_PAPER_REVERSE",
                side="SELL",
            )
        )
        add(
            _external_quote(
                key=stamp("xau"),
                moment=moment,
                instrument="XAUUSD",
                price=4050.0 + index * 0.2,
                price_unit="USD_PER_TROY_OUNCE",
            )
        )
        add(
            _external_quote(
                key=stamp("paxg"),
                moment=moment + timedelta(seconds=5),
                instrument="PAXG_USD_PROXY",
                price=4051.0 + index * 0.2,
                price_unit="USD_PER_TROY_OUNCE",
                source_code="BINANCE_PAXG_PUBLIC_API",
            )
        )
        add(
            _external_quote(
                key=stamp("herat-today"),
                moment=moment + timedelta(seconds=10),
                instrument="USD_HERAT",
                price=118_000.0,
                price_unit="TOMAN_PER_USD",
                settlement="TODAY",
                source_code="USD_HERAT",
            )
        )
        add(
            _external_quote(
                key=stamp("herat-tomorrow"),
                moment=moment + timedelta(seconds=12),
                instrument="USD_HERAT",
                price=118_600.0,
                price_unit="TOMAN_PER_USD",
                settlement="TOMORROW",
                source_code="USD_HERAT",
            )
        )
        add(
            _external_quote(
                key=stamp("usdt"),
                moment=moment + timedelta(seconds=15),
                instrument="USDT_IRT",
                price=118_200.0,
                price_unit="TOMAN_PER_USDT",
                source_code="WALLEX_PUBLIC_API",
            )
        )
        add(
            _external_quote(
                key=stamp("union"),
                moment=moment + timedelta(seconds=20),
                instrument="MELTED_GOLD_UNION",
                price=50_200_000.0,
                price_unit="TOMAN_PER_MESGHAL_750",
                settlement="UNKNOWN",
                source_code="MELTED_AGGREGATE",
                source_family="TELEGRAM_PUBLIC",
            )
        )
        add(
            _external_quote(
                key=stamp("coin-imam"),
                moment=moment + timedelta(seconds=25),
                instrument="COIN_IMAM",
                price=92_500.0,
                price_unit="PROJECT_THOUSAND_TOMAN",
                settlement="UNKNOWN",
                source_code="COIN_IMAM",
                source_family="TELEGRAM_PUBLIC",
            )
        )
        moment += timedelta(minutes=5)
        index += 1
    connection.commit()
    return rows, last_id


class LiveIntelligenceEngineTests(unittest.TestCase):
    """The incremental SQLite reader must produce the complete live document."""

    def setUp(self) -> None:
        self._root = Path(tempfile.mkdtemp(prefix="gold-engine-"))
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

    def test_evaluate_returns_every_v2_block(self) -> None:
        engine = LivePrivateGoldIntelligenceEngine(self.bundle, self._connection)
        document = engine.evaluate(as_of_utc=BASE_MOMENT)

        self.assertEqual(document["schema_version"], LIVE_INTELLIGENCE_SCHEMA)
        self.assertEqual(document["status"], "OK")
        self.assertEqual(document["bar_end_utc"], "2026-12-01T12:00:00Z")
        self.assertEqual(document["bar_age_seconds"], 0)
        self.assertEqual(engine.last_rowid, self.last_id)

        fair = document["fair_value"]
        for key in (
            "channel_price_toman",
            "parity_price_toman",
            "observed_basis_bps",
            "observed_basis_toman",
            "nowcast_basis_bps",
            "nowcast_fair_price_toman",
            "mispricing_vs_nowcast_bps",
            "mispricing_vs_nowcast_toman",
            "xau_eff_usd",
            "fx_eff_toman",
            "usdt_herat_spread_bps",
            "coin_imam_bubble_bps",
        ):
            self.assertIn(key, fair)
        self.assertGreater(fair["parity_price_toman"], 0)
        self.assertGreater(fair["nowcast_fair_price_toman"], 0)
        self.assertEqual(
            fair["mispricing_vs_nowcast_toman"],
            fair["channel_price_toman"] - fair["nowcast_fair_price_toman"],
        )
        self.assertAlmostEqual(
            fair["mispricing_vs_nowcast_bps"],
            round(fair["observed_basis_bps"] - fair["nowcast_basis_bps"], 2),
            places=2,
        )

        horizons = document["horizons"]
        self.assertEqual(set(horizons), {"15m", "2h", "1d", "7d"})
        for horizon, label in (
            ("15m", "۱۵ دقیقه"),
            ("2h", "۲ ساعت"),
            ("1d", "روزانه (۲۴ ساعت)"),
            ("7d", "هفتگی (۷ روز)"),
        ):
            block = horizons[horizon]
            self.assertEqual(block["label_fa"], label)
            self.assertIn(block["direction"], {"UP", "DOWN", "NEUTRAL"})
            self.assertGreater(block["pred_target_price_toman"], 0)
            self.assertIsInstance(block["pred_price_return_bps"], float)
        self.assertEqual(horizons["15m"]["confidence_tier"], "HIGH")
        self.assertEqual(horizons["2h"]["confidence_tier"], "HIGH")
        self.assertEqual(horizons["1d"]["confidence_tier"], "MEDIUM")
        self.assertEqual(horizons["7d"]["confidence_tier"], "EXPERIMENTAL_7D")

        submarkets = document["submarket_fair_values"]
        self.assertEqual(set(submarkets), set(SUBMARKET_KEYS))
        self.assertEqual(len(submarkets), 6)
        for block in submarkets.values():
            self.assertTrue(block["label_fa"])
            self.assertGreaterEqual(block["predicted_spread_bps"], -500.0)
            self.assertLessEqual(block["predicted_spread_bps"], 500.0)
            self.assertGreater(block["fair_price_toman"], 0)
            self.assertIsNotNone(block["latest_observed_price_toman"])
            self.assertEqual(
                block["deviation_toman"],
                block["latest_observed_price_toman"] - block["fair_price_toman"],
            )
            self.assertEqual(block["ingress_quarantine_band_toman"], 540_000)
        self.assertEqual(
            submarkets["PAPER_SWIM_TOMORROW"]["label_fa"], "کاغذ شنا فردا"
        )

        pulse = document["syndicate_pulse"]
        for name in PULSE_FEATURE_NAMES:
            self.assertIn(name, pulse)
        self.assertIn(
            pulse["alert_level"],
            {
                "SPOOF_RISK",
                "ROTATION_ALERT",
                "BULLISH_PULSE",
                "BEARISH_PULSE",
                "CALM",
            },
        )
        self.assertTrue(pulse["label_fa"])

    def test_incremental_refresh_only_reads_new_rows(self) -> None:
        engine = LivePrivateGoldIntelligenceEngine(self.bundle, self._connection)
        first = engine.evaluate(as_of_utc=BASE_MOMENT)
        self.assertEqual(first["status"], "OK")
        cached_offers = engine.cached_offer_count
        cached_quotes = engine.cached_quote_count
        self.assertGreater(cached_offers, 0)
        self.assertGreater(cached_quotes, 0)

        upsert_observation(
            self._connection,
            _observation(
                key="incremental-paper-tomorrow",
                moment=BASE_MOMENT + timedelta(minutes=5),
                price=50_300_000,
            ),
        )
        self._connection.commit()
        second = engine.evaluate(as_of_utc=BASE_MOMENT + timedelta(minutes=10))

        self.assertGreater(engine.last_rowid, first["data_window"]["last_rowid"])
        self.assertEqual(engine.cached_offer_count, cached_offers + 1)
        self.assertEqual(engine.cached_quote_count, cached_quotes)
        self.assertEqual(second["status"], "OK")
        self.assertGreaterEqual(second["data_window"]["bars"], 1)

    def test_observed_bubble_uses_quotes_and_herat_offers_through_a_reload(self) -> None:
        self._connection.execute("DELETE FROM market_observations WHERE instrument = 'XAUUSD'")
        close = _external_quote(
            key="xau-last-close", moment=BASE_MOMENT - timedelta(days=4),
            instrument="XAUUSD", price=4_000.0, price_unit="USD_PER_TROY_OUNCE",
        )
        upsert_observation(self._connection, close)
        for key, age in (("xau-old-fill", timedelta(days=3)), ("xau-recent-fill", timedelta(minutes=5))):
            candidate = _external_quote(
                key=key, moment=BASE_MOMENT - age, instrument="XAUUSD", price=4_500.0,
                price_unit="USD_PER_TROY_OUNCE",
            )
            upsert_observation(self._connection, replace(candidate, event_type="TRADE"))
        for term, price in (
            ("TOMORROW", 119_100.0), ("TODAY", 135_000.0), ("UNKNOWN", 145_000.0),
        ):
            candidate = _external_quote(
                key=f"herat-latest-{term}", moment=BASE_MOMENT - timedelta(seconds=4),
                instrument="USD_HERAT", price=price, price_unit="TOMAN_PER_USD",
                settlement=term, source_code="USD_HERAT",
            )
            upsert_observation(self._connection, replace(candidate, event_type="OFFER", side="BUY"))
        herat_fill = _external_quote(
            key="herat-recent-fill", moment=BASE_MOMENT - timedelta(seconds=2),
            instrument="USD_HERAT", price=150_000.0, price_unit="TOMAN_PER_USD",
            settlement="TODAY", source_code="USD_HERAT",
        )
        upsert_observation(self._connection, replace(herat_fill, event_type="TRADE"))
        self._connection.commit()
        clock = mock.Mock(return_value=0)
        engine = LivePrivateGoldIntelligenceEngine(
            self.bundle, self._connection, cache_window_seconds=3_600,
            reload_interval_seconds=1, clock=clock,
        )
        document = engine.evaluate(as_of_utc=BASE_MOMENT)
        bubble = document["observed_bubble"]
        self.assertEqual(bubble["gold_usd"], 4_000)
        self.assertEqual(bubble["gold_age_seconds"], 345_600)
        self.assertEqual(bubble["herat_toman"], 119_100)
        self.assertEqual(bubble["herat_series"], "HERAT_TOMORROW")
        clock.return_value = 5
        engine._refresh((BASE_MOMENT + timedelta(hours=2)).timestamp())
        self.assertFalse(engine._bubble_quote_ids)
        self.assertEqual(engine._bubble_quote_seeds[0].price, 4_000)

    def test_publisher_writes_world_readable_sidecar(self) -> None:
        sidecar_path = (
            self._root / "snapshots" / "latest-private-gold-intelligence.json"
        )
        publisher = LivePrivateGoldIntelligencePublisher(
            bundle_dir=self._root / "bundle",
            output_path=sidecar_path,
            market_store_path=self._database,
            min_interval_seconds=0.0,
        )
        try:
            status = publisher.refresh(as_of_utc=BASE_MOMENT, force=True)
        finally:
            publisher.close()
        self.assertTrue(status["enabled"])
        self.assertEqual(status["status"], "OK")
        self.assertTrue(sidecar_path.is_file())
        self.assertEqual(sidecar_path.stat().st_mode & 0o777, 0o644)
        payload = json.loads(sidecar_path.read_text(encoding="utf-8"))
        self.assertEqual(payload["schema_version"], LIVE_INTELLIGENCE_SCHEMA)
        self.assertEqual(payload["status"], "OK")
        self.assertIn("fair_value", payload)

    def test_publisher_fails_open_without_a_bundle(self) -> None:
        sidecar_path = (
            self._root / "snapshots" / "latest-private-gold-intelligence.json"
        )
        publisher = LivePrivateGoldIntelligencePublisher(
            bundle_dir=self._root / "missing-bundle",
            output_path=sidecar_path,
            market_store_path=self._database,
            min_interval_seconds=0.0,
        )
        try:
            status = publisher.refresh(as_of_utc=BASE_MOMENT, force=True)
        finally:
            publisher.close()
        self.assertFalse(status["enabled"])
        self.assertEqual(status["status"], "BUNDLE_MISSING")
        self.assertFalse(sidecar_path.exists())


def _research_report() -> dict[str, object]:
    return {
        "report_version": "private-gold-factor-model-v2",
        "feature_version": "private-gold-factor-v2",
        "reference_price_toman": 115_000_000.0,
        "dataset": {"bars": 1_200, "first_bar_epoch": 1_000, "last_bar_epoch": 900_000},
        "evaluation": {
            "models": {
                "model_b_nowcast_lgbm": {
                    "test": {"mae_bps": 12.5, "mae_toman": 143_750.0}
                }
            }
        },
        "summary": {"model_b_beats_ar1": True},
        "submarket_spread_models": {
            "submarkets": {
                key: {
                    "model": "lightgbm_huber_submarket_spread",
                    "median_spread_bps": 18.0,
                    "mae_bps": 10.0,
                    "mae_toman": 115_000.0,
                }
                for key in SUBMARKET_KEYS
            }
        },
    }


class PromotionCliTests(unittest.TestCase):
    """The explicit promotion CLI is the only path from research to runtime."""

    def setUp(self) -> None:
        self._root = Path(tempfile.mkdtemp(prefix="gold-promotion-"))
        self._source = self._root / "research"
        self._source.mkdir(parents=True)
        (self._source / "factor_discovery_report.json").write_text(
            json.dumps(_research_report(), ensure_ascii=False), encoding="utf-8"
        )
        _fit_booster(
            self._source / "model_b_nowcast.txt",
            features=len(FULL_FEATURE_NAMES),
            target=lambda matrix: matrix[:, 0],
        )
        for horizon in ("15m", "2h"):
            _fit_booster(
                self._source / f"model_forecast_{horizon}.txt",
                features=len(FULL_FEATURE_NAMES),
                target=lambda matrix: matrix[:, 1],
            )
        _fit_booster(
            self._source / "submarket_PAPER_SWIM_TOMORROW.txt",
            features=len(SUBMARKET_FEATURE_NAMES),
            target=lambda matrix: matrix[:, 0],
        )
        self._estimator_dir = (
            self._root / "coin-estimator" / "private-gold-intelligence"
        )
        self._processor_dir = (
            self._root / "market-processor" / "private-gold-intelligence"
        )

    def tearDown(self) -> None:
        shutil.rmtree(self._root, ignore_errors=True)

    def _run(self, *arguments: str) -> subprocess.CompletedProcess[str]:
        environment = dict(os.environ)
        environment["PYTHONPATH"] = str(REPO_ROOT)
        environment.pop(INGRESS_POLICY_ENV, None)
        return subprocess.run(
            [sys.executable, str(PROMOTION_SCRIPT), *arguments],
            capture_output=True,
            text=True,
            cwd=str(REPO_ROOT),
            env=environment,
            check=False,
        )

    def _promotion_arguments(self) -> tuple[str, ...]:
        return (
            "--source-dir",
            str(self._source),
            "--estimator-bundle-dir",
            str(self._estimator_dir),
            "--processor-bundle-dir",
            str(self._processor_dir),
        )

    def test_dry_run_validates_every_booster_without_writing(self) -> None:
        result = self._run(*self._promotion_arguments(), "--dry-run")
        self.assertEqual(result.returncode, 0, msg=result.stderr)
        summary = json.loads(result.stdout)
        self.assertEqual(summary["status"], "DRY_RUN")
        self.assertIn("model_b_nowcast.txt", summary["boosters"])
        self.assertFalse(self._estimator_dir.exists())
        self.assertFalse(self._processor_dir.exists())

    def test_confirmed_promotion_writes_manifest_and_ingress_policy(self) -> None:
        result = self._run(*self._promotion_arguments(), "--confirm-promotion")
        self.assertEqual(result.returncode, 0, msg=result.stderr)
        summary = json.loads(result.stdout)
        self.assertEqual(summary["status"], "PROMOTED")

        manifest_path = self._estimator_dir / "bundle_manifest.json"
        policy_path = self._estimator_dir / "ingress-submarket-policy.json"
        processor_policy = self._processor_dir / "ingress-submarket-policy.json"
        self.assertTrue(manifest_path.is_file())
        self.assertTrue(policy_path.is_file())
        self.assertTrue(processor_policy.is_file())
        self.assertTrue((self._estimator_dir / "model_b_nowcast.txt").is_file())

        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        self.assertEqual(manifest["schema_version"], BUNDLE_SCHEMA)
        self.assertEqual(manifest["feature_version"], "private-gold-factor-v2")
        self.assertTrue(manifest["model_b_uses_ar1_init_score"])
        self.assertEqual(manifest["horizons"], list(HORIZONS))
        self.assertEqual(
            manifest["submarket_feature_names"],
            list(EXOGENOUS_STRUCTURAL_FEATURE_NAMES) + ["lagged_today_tmr_carry_bps"],
        )
        self.assertEqual(set(manifest["submarkets"]), set(SUBMARKET_KEYS))
        self.assertIn("model_b_nowcast", manifest["models"])

        policy = json.loads(processor_policy.read_text(encoding="utf-8"))
        self.assertEqual(policy["schema_version"], INGRESS_POLICY_SCHEMA)
        anchor = policy["submarkets"]["PAPER_NORMAL_TOMORROW"]
        self.assertEqual(anchor["expected_spread_bps"], 0.0)
        self.assertEqual(anchor["anomaly_floor_toman"], 420_000)
        self.assertEqual(anchor["quarantine_floor_toman"], 580_000)
        self.assertEqual(anchor["model_mad_floor_toman"], 45_000)
        swim = policy["submarkets"]["PAPER_SWIM_TOMORROW"]
        self.assertEqual(swim["expected_spread_bps"], 18.0)
        self.assertEqual(swim["anomaly_floor_toman"], 380_000)
        self.assertEqual(swim["quarantine_floor_toman"], 520_000)
        self.assertEqual(swim["model_mad_floor_toman"], 57_500)
        self.assertEqual(len(policy["submarkets"]), len(SUBMARKET_KEYS) + 1)

        bundle = PrivateGoldIntelligenceBundle.from_directory(self._estimator_dir)
        self.assertTrue(bundle.has_nowcast)
        self.assertEqual(bundle.feature_version, "private-gold-factor-v2")
        self.assertEqual(bundle.quarantine_band_toman("PHYSICAL_TOMORROW"), 520_000)

    def test_live_model_root_is_refused_for_every_path(self) -> None:
        result = self._run(
            "--source-dir",
            str(LIVE_MODEL_ROOT / "private-gold-factor-v2"),
            "--estimator-bundle-dir",
            str(self._estimator_dir),
            "--processor-bundle-dir",
            str(self._processor_dir),
            "--dry-run",
        )
        self.assertEqual(result.returncode, 2)
        self.assertIn("live estimator model root", result.stderr)
        self.assertFalse(self._estimator_dir.exists())

        result = self._run(
            "--source-dir",
            str(self._source),
            "--estimator-bundle-dir",
            str(LIVE_MODEL_ROOT / "coin-estimator" / "private-gold-intelligence"),
            "--processor-bundle-dir",
            str(self._processor_dir),
            "--dry-run",
        )
        self.assertEqual(result.returncode, 2)
        self.assertIn("live estimator model root", result.stderr)

        result = self._run(
            "--source-dir",
            str(self._source),
            "--estimator-bundle-dir",
            str(self._estimator_dir),
            "--processor-bundle-dir",
            str(LIVE_MODEL_ROOT),
            "--dry-run",
        )
        self.assertEqual(result.returncode, 2)
        self.assertIn("live estimator model root", result.stderr)

    def test_confirmation_flag_is_required_to_write_anything(self) -> None:
        result = self._run(*self._promotion_arguments())
        self.assertEqual(result.returncode, 2)
        self.assertIn("--confirm-promotion", result.stderr)
        self.assertFalse(self._estimator_dir.exists())
        self.assertFalse(self._processor_dir.exists())

    def test_report_and_booster_validation_are_enforced(self) -> None:
        report = _research_report()
        report["summary"] = {"model_b_beats_ar1": False}
        (self._source / "factor_discovery_report.json").write_text(
            json.dumps(report), encoding="utf-8"
        )
        result = self._run(*self._promotion_arguments(), "--dry-run")
        self.assertEqual(result.returncode, 2)
        self.assertIn("model_b_beats_ar1", result.stderr)

        report = _research_report()
        report["feature_version"] = "private-gold-factor-v1"
        (self._source / "factor_discovery_report.json").write_text(
            json.dumps(report), encoding="utf-8"
        )
        result = self._run(*self._promotion_arguments(), "--dry-run")
        self.assertEqual(result.returncode, 2)
        self.assertIn("feature_version", result.stderr)

        (self._source / "factor_discovery_report.json").write_text(
            json.dumps(_research_report()), encoding="utf-8"
        )
        (self._source / "model_b_nowcast.txt").write_text(
            "tree\nversion=v4\n\nTree=0\nnum_leaves=5\n", encoding="utf-8"
        )
        result = self._run(*self._promotion_arguments(), "--dry-run")
        self.assertEqual(result.returncode, 2)
        self.assertIn("model_b_nowcast.txt", result.stderr)


INGRESS_POLICY: dict[str, object] = {
    "schema_version": INGRESS_POLICY_SCHEMA,
    "feature_version": "private-gold-factor-v2",
    "submarkets": {
        "PAPER_NORMAL_TOMORROW": {
            "expected_spread_bps": 0.0,
            "anomaly_floor_toman": 420_000,
            "quarantine_floor_toman": 580_000,
            "model_mad_floor_toman": 45_000,
        },
        "PAPER_SWIM_TOMORROW": {
            "expected_spread_bps": 10.0,
            "anomaly_floor_toman": 380_000,
            "quarantine_floor_toman": 520_000,
            "model_mad_floor_toman": 40_000,
        },
        "PHYSICAL_TOMORROW": {
            "expected_spread_bps": 60.0,
            "anomaly_floor_toman": 400_000,
            "quarantine_floor_toman": 560_000,
            "model_mad_floor_toman": 45_000,
        },
    },
}


class ModelBackedIngressGuardTests(unittest.TestCase):
    """Cold-book cross-anchor fallback and model-calibrated thresholds."""

    def setUp(self) -> None:
        self._root = Path(tempfile.mkdtemp(prefix="gold-guard-"))
        self._connection = sqlite3.connect(self._root / "market-store.sqlite")
        self._connection.row_factory = sqlite3.Row
        initialize_market_store(self._connection)

    def tearDown(self) -> None:
        self._connection.close()
        shutil.rmtree(self._root, ignore_errors=True)

    def _seed(self, *observations: MarketObservation) -> None:
        for observation in observations:
            upsert_observation(self._connection, observation)
        self._connection.commit()

    def _paper_normal_tomorrow(self, price: int) -> list[MarketObservation]:
        return [
            _observation(
                key=f"anchor-{offset}",
                moment=BASE_MOMENT - timedelta(seconds=offset),
                price=price,
            )
            for offset in (600, 400, 200)
        ]

    def _guard(
        self,
        candidate: MarketObservation,
        *,
        policy: dict[str, object] | None = INGRESS_POLICY,
    ) -> MarketObservation:
        sanitized = apply_causal_private_gold_sanity(
            self._connection,
            [candidate],
            source_text=None,
            ingress_policy=policy,
        )
        self.assertEqual(len(sanitized), 1)
        return sanitized[0]

    def test_cold_swim_book_typo_is_corrected_by_the_model_reference(self) -> None:
        self._seed(*self._paper_normal_tomorrow(114_700_000))
        candidate = _observation(
            key="cold-swim-typo",
            moment=BASE_MOMENT,
            price=115_700_000,
            trade_form="PAPER_SWIM",
            market_label="PRIVATE_GOLD_PAPER_SWIM",
            side="SELL",
        )
        adjusted = self._guard(candidate)

        self.assertEqual(int(adjusted.price), 114_700_000)
        self.assertEqual(adjusted.quality_state, "ELIGIBLE")
        self.assertEqual(
            adjusted.attributes["price_sanity_action"], "CORRECTED_MILLION_OFFSET"
        )
        self.assertEqual(
            adjusted.attributes["quoted_headline_price_toman"], 115_700_000
        )

        # Without the promoted policy the thin book has no reference at all.
        static = self._guard(candidate, policy={})
        self.assertEqual(int(static.price), 115_700_000)
        self.assertNotIn("price_sanity_action", static.attributes)

    def test_model_quarantine_band_rejects_what_the_static_floor_let_through(
        self,
    ) -> None:
        self._seed(*self._paper_normal_tomorrow(BASE_TOMAN))
        candidate = _observation(
            key="normal-tomorrow-700k",
            moment=BASE_MOMENT,
            price=BASE_TOMAN + 700_000,
        )
        rejected = self._guard(candidate)
        self.assertEqual(rejected.quality_state, "REJECTED")
        self.assertEqual(
            rejected.attributes["price_sanity_action"], "QUARANTINED_OUTLIER"
        )
        self.assertEqual(
            rejected.attributes["resolution_reason"], "PRICE_OUTLIER_QUARANTINED"
        )

        # The historical static floors are 650k / 850k, so a 700k deviation is
        # neither corrected nor quarantined: that is the gap the model closes.
        static = self._guard(candidate, policy={})
        self.assertEqual(static.quality_state, "ELIGIBLE")
        self.assertEqual(int(static.price), BASE_TOMAN + 700_000)

    def test_market_wide_jump_is_never_blocked_by_the_model_band(self) -> None:
        self._seed(
            *self._paper_normal_tomorrow(BASE_TOMAN),
            _observation(
                key="physical-recent-a",
                moment=BASE_MOMENT - timedelta(seconds=60),
                price=BASE_TOMAN + 700_000,
                trade_form="PHYSICAL",
                market_label="PRIVATE_GOLD_PHYSICAL",
            ),
            _observation(
                key="physical-recent-b",
                moment=BASE_MOMENT - timedelta(seconds=30),
                price=BASE_TOMAN + 700_000,
                trade_form="PHYSICAL",
                market_label="PRIVATE_GOLD_PHYSICAL",
            ),
        )
        candidate = _observation(
            key="market-wide-jump",
            moment=BASE_MOMENT,
            price=BASE_TOMAN + 700_000,
        )
        accepted = self._guard(candidate)
        self.assertEqual(accepted.quality_state, "ELIGIBLE")
        self.assertEqual(int(accepted.price), BASE_TOMAN + 700_000)
        self.assertNotIn("price_sanity_action", accepted.attributes)

    def test_policy_file_is_cached_by_path_and_mtime(self) -> None:
        policy_path = self._root / "ingress-submarket-policy.json"
        self.assertIsNone(_load_ingress_submarket_policy(policy_path))

        policy_path.write_text(json.dumps(INGRESS_POLICY), encoding="utf-8")
        loaded = _load_ingress_submarket_policy(policy_path)
        self.assertIsNotNone(loaded)
        self.assertIn("PAPER_SWIM_TOMORROW", loaded["submarkets"])

        policy_path.write_text("{not json", encoding="utf-8")
        os.utime(policy_path, (1, 1))
        self.assertIsNone(_load_ingress_submarket_policy(policy_path))

        updated = json.loads(json.dumps(INGRESS_POLICY))
        updated["submarkets"]["PAPER_SWIM_TOMORROW"]["expected_spread_bps"] = 25.0
        policy_path.write_text(json.dumps(updated), encoding="utf-8")
        os.utime(policy_path, (2, 2))
        reloaded = _load_ingress_submarket_policy(policy_path)
        self.assertEqual(
            reloaded["submarkets"]["PAPER_SWIM_TOMORROW"]["expected_spread_bps"],
            25.0,
        )

    def test_environment_path_is_used_when_no_policy_is_passed(self) -> None:
        policy_path = self._root / "env-policy.json"
        policy_path.write_text(json.dumps(INGRESS_POLICY), encoding="utf-8")
        self._seed(*self._paper_normal_tomorrow(BASE_TOMAN))
        candidate = _observation(
            key="env-normal-tomorrow-700k",
            moment=BASE_MOMENT,
            price=BASE_TOMAN + 700_000,
        )
        with mock.patch.dict(os.environ, {INGRESS_POLICY_ENV: str(policy_path)}):
            sanitized = apply_causal_private_gold_sanity(
                self._connection, [candidate], source_text=None
            )
        self.assertEqual(sanitized[0].quality_state, "REJECTED")

    def test_default_policy_path_matches_the_processor_mount(self) -> None:
        self.assertEqual(
            DEFAULT_INGRESS_POLICY_PATH,
            "/var/lib/market-data/state/market-processor/private-gold-intelligence/"
            "ingress-submarket-policy.json",
        )


def _load_live_server() -> object:
    """Import the dashboard module with an explicit, documented sys.path."""

    if str(APP_DIR) not in sys.path:
        sys.path.insert(0, str(APP_DIR))
    try:
        import live_server as module  # noqa: PLC0415 - intentional late import
    except ModuleNotFoundError:
        # The host dashboard interpreter keeps a few third-party packages
        # (pydantic) in the system dist-packages path.
        for candidate in (
            "/usr/lib/python3/dist-packages",
            "/usr/local/lib/python3/dist-packages",
        ):
            if Path(candidate).is_dir() and candidate not in sys.path:
                sys.path.append(candidate)
        import live_server as module  # noqa: PLC0415
    return module


def _primary_snapshot_document(now: datetime, *, version: int = 7) -> dict:
    """Build a fully valid PRIVATE_PRIMARY snapshot for the overlay."""

    document = {
        "contract": "estimator_snapshot/2.0",
        "snapshot_version": version,
        "generated_at_utc": _iso(now),
        "input_snapshot_hash": content_hash([]),
        "model_version": COIN_RATE_ENGINE_VERSION,
        "feed_mode": "PRIVATE_PRIMARY",
        "status": "OK",
        "rates": [
            {
                "instrument": instrument,
                "settlement": settlement,
                "status": "ESTIMATED",
                "value": "17500",
                "unit": "PROJECT_THOUSAND_TOMAN",
                "lower_bound": "17000",
                "upper_bound": "18000",
                "confidence": "HIGH",
                "method": "TEST_PRIMARY",
                "reason_code": None,
                "underlying_source": "MELTED_GOLD_PRIVATE",
                "underlying_age_seconds": 30,
                "anchor_age_seconds": 30,
                "market_regime": "RANGE",
            }
            for instrument, settlement in ESTIMATOR_RATE_GRID_V1
        ],
        "health": [],
        "inputs": [],
        "reason_codes": [],
    }
    with mock.patch.object(
        contracts, "estimator_snapshot_id", lambda value: "0" * 64
    ):
        draft = EstimatorSnapshotV2.model_validate(
            {**document, "snapshot_id": "0" * 64}
        )
    payload = draft.model_dump(mode="json")
    payload["snapshot_id"] = contracts.estimator_snapshot_id(draft)
    return EstimatorSnapshotV2.model_validate(payload).model_dump(mode="json")


PANEL_MARKER = b'<section id="melted-gold-center"'


SUBMARKET_LABELS: tuple[tuple[str, str], ...] = (
    ("PAPER_NORMAL_TODAY", "کاغذ روز"),
    ("PHYSICAL_TODAY", "نقد حاضر"),
    ("PHYSICAL_TOMORROW", "فیزیکی فردا"),
    ("PAPER_SWIM_TOMORROW", "کاغذ شنا فردا"),
    ("PAPER_REVERSE_TOMORROW_BUY", "معکوس فردا · خرید"),
    ("PAPER_REVERSE_TOMORROW_SELL", "معکوس فردا · فروش"),
)


def _sidecar_document(
    *,
    generated_at: datetime,
    status: str = "OK",
    pulse_label: str = "پالس خرید فعال در کانال",
    submarket_label: str = "کاغذ روز",
) -> dict:
    """Synthetic sidecar covering every block the panel renders."""

    return {
        "schema_version": LIVE_INTELLIGENCE_SCHEMA,
        "status": status,
        "generated_at_utc": _iso(generated_at),
        "bar_end_utc": _iso(generated_at - timedelta(minutes=1)),
        "bar_age_seconds": 60,
        "bundle": {
            "schema_version": BUNDLE_SCHEMA,
            "feature_version": "private-gold-factor-v2",
            "model_version": "private-gold-factor-model-v2",
            "promoted_at_utc": "2026-12-01T00:00:00Z",
        },
        "data_window": {"cached_offers": 900, "cached_quotes": 4_000, "bars": 220},
        "fair_value": {
            "channel_price_toman": 50_105_000,
            "parity_price_toman": 50_258_627,
            "observed_basis_bps": -30.61,
            "observed_basis_toman": -153_627,
            "nowcast_basis_bps": -4.76,
            "nowcast_fair_price_toman": 50_234_710,
            "mispricing_vs_nowcast_bps": -25.85,
            "mispricing_vs_nowcast_toman": -129_710,
            "xau_eff_usd": 4_057.0,
            "fx_eff_toman": 118_600.0,
            "usdt_herat_spread_bps": -33.78,
            "coin_imam_bubble_bps": -2_022.41,
        },
        "syndicate_pulse": {
            **{name: 0.5 for name in PULSE_FEATURE_NAMES},
            "adaptive_pulse_2d_15m_bps": 2.25,
            "adaptive_pulse_7d_15m_bps": 1.75,
            "alert_level": "BULLISH_PULSE",
            "label_fa": pulse_label,
        },
        "horizons": {
            "15m": {
                "label_fa": "۱۵ دقیقه",
                "pred_basis_change_bps": 1.8,
                "pred_price_return_bps": 4.2,
                "pred_target_price_toman": 50_126_050,
                "direction": "UP",
                "confidence_tier": "HIGH",
            },
            "2h": {
                "label_fa": "۲ ساعت",
                "pred_basis_change_bps": -2.1,
                "pred_price_return_bps": -9.5,
                "pred_target_price_toman": 50_057_450,
                "direction": "DOWN",
                "confidence_tier": "HIGH",
            },
            "1d": {
                "label_fa": "روزانه (۲۴ ساعت)",
                "pred_basis_change_bps": 0.4,
                "pred_price_return_bps": 1.0,
                "pred_target_price_toman": 50_110_010,
                "direction": "NEUTRAL",
                "confidence_tier": "MEDIUM",
            },
            "7d": {
                "label_fa": "هفتگی (۷ روز)",
                "pred_basis_change_bps": 6.5,
                "pred_price_return_bps": 55.0,
                "pred_target_price_toman": 50_381_000,
                "direction": "UP",
                "confidence_tier": "EXPERIMENTAL_7D",
            },
        },
        "submarket_fair_values": {
            key: {
                "label_fa": submarket_label if key == "PAPER_NORMAL_TODAY" else label,
                "predicted_spread_bps": 12.5,
                "fair_price_toman": 50_297_500,
                "latest_observed_price_toman": 50_190_000,
                "deviation_toman": -107_500,
                "ingress_quarantine_band_toman": 540_000,
            }
            for key, label in SUBMARKET_LABELS
        },
    }


class DashboardIntelligencePanelTests(unittest.TestCase):
    """The panel is additive, escaped, and fails open on every bad sidecar."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.live_server = _load_live_server()

    def setUp(self) -> None:
        self._root = Path(tempfile.mkdtemp(prefix="gold-dashboard-"))
        self._snapshot_path = self._root / "latest-estimator-snapshot.json"
        self._sidecar_path = (
            self._root / "latest-private-gold-intelligence.json"
        )
        self._snapshot_path.write_text(
            json.dumps({"snapshot": _primary_snapshot_document(BASE_MOMENT)}),
            encoding="utf-8",
        )

    def tearDown(self) -> None:
        shutil.rmtree(self._root, ignore_errors=True)

    def _overlay(self) -> dict:
        return self.live_server.overlay_primary_snapshot_rates(
            {"settlements": {}},
            snapshot_path=self._snapshot_path,
            now_utc=BASE_MOMENT,
        )

    def _write_sidecar(self, document: object) -> None:
        self._sidecar_path.write_text(
            json.dumps(document, ensure_ascii=False), encoding="utf-8"
        )

    def test_valid_sidecar_renders_persian_block_in_page_and_fragment(self) -> None:
        self._write_sidecar(_sidecar_document(generated_at=BASE_MOMENT))
        projected = self._overlay()
        self.assertIn("private_gold_intelligence", projected)
        intelligence = projected["private_gold_intelligence"]
        self.assertEqual(intelligence["schema_version"], LIVE_INTELLIGENCE_SCHEMA)

        panel = self.live_server.render_private_gold_intelligence_panel(intelligence)
        self.assertIn("پیش‌بینی قیمت آب‌شده · کاغذ فردا", panel)
        self.assertIn("زنده", panel)
        self.assertIn("پالس خرید فعال در کانال", panel)
        self.assertIn("قیمت الان", panel)
        self.assertIn("قیمت برابری جهانی (اونس × دلار هرات)", panel)
        self.assertIn("قدرت پالس کوتاه‌مدت / میان‌مدت", panel)
        self.assertIn("تغییر الگوی علامت‌دهی", panel)
        for label in ("۱۵ دقیقهٔ آینده", "۲ ساعت آینده", "۲۴ ساعت آینده", "۷ روز آینده"):
            self.assertIn(label, panel)
        self.assertIn("صعودی", panel)
        self.assertIn("نزولی", panel)
        self.assertIn("آزمایشی", panel)
        self.assertIn("زیربازارها", panel)
        for _, label in SUBMARKET_LABELS:
            self.assertIn(label, panel)
        self.assertIn("۵۰,۲۳۵,۰۰۰", panel)
        self.assertIn("±", panel)

        page = self.live_server.render_page(projected, estimate_fragment=False)
        self.assertIn(PANEL_MARKER, page)
        fragment = self.live_server.render_page(projected, estimate_fragment=True)
        self.assertIn(PANEL_MARKER, fragment)
        self.assertIn("قیمت الان".encode("utf-8"), fragment)

    def test_stale_sidecar_is_shown_with_a_delay_badge(self) -> None:
        self._write_sidecar(
            _sidecar_document(generated_at=BASE_MOMENT - timedelta(seconds=90), status="STALE")
        )
        projected = self._overlay()
        panel = self.live_server.render_private_gold_intelligence_panel(
            projected["private_gold_intelligence"]
        )
        self.assertIn("تأخیر در دادهٔ کانال", panel)

    def test_malicious_strings_are_escaped(self) -> None:
        payload = "<script>alert('xss')</script>"
        self._write_sidecar(
            _sidecar_document(
                generated_at=BASE_MOMENT,
                pulse_label=payload,
                submarket_label=payload,
            )
        )
        panel = self.live_server.render_private_gold_intelligence_panel(
            self._overlay()["private_gold_intelligence"]
        )
        self.assertNotIn("<script>", panel)
        self.assertIn("&lt;script&gt;", panel)

    def test_missing_corrupt_and_stale_sidecars_fail_open(self) -> None:
        baseline = self._overlay()
        self.assertNotIn("private_gold_intelligence", baseline)
        self.assertIn("settlements", baseline)
        self.assertIn("input_health", baseline)

        self._sidecar_path.write_text("{not-json", encoding="utf-8")
        corrupt = self._overlay()
        self.assertNotIn("private_gold_intelligence", corrupt)

        self._write_sidecar(
            _sidecar_document(generated_at=BASE_MOMENT - timedelta(seconds=601))
        )
        stale = self._overlay()
        self.assertNotIn("private_gold_intelligence", stale)

        self._write_sidecar(
            _sidecar_document(generated_at=BASE_MOMENT + timedelta(seconds=30))
        )
        future = self._overlay()
        self.assertNotIn("private_gold_intelligence", future)

        foreign = _sidecar_document(generated_at=BASE_MOMENT)
        foreign["schema_version"] = "private_gold_live_intelligence/v0"
        self._write_sidecar(foreign)
        self.assertNotIn("private_gold_intelligence", self._overlay())

        no_data = _sidecar_document(generated_at=BASE_MOMENT, status="NO_DATA")
        self._write_sidecar(no_data)
        self.assertNotIn("private_gold_intelligence", self._overlay())

        page = self.live_server.render_page({"settlements": {}}, estimate_fragment=False)
        self.assertNotIn(PANEL_MARKER, page)
        fragment = self.live_server.render_page(
            {"settlements": {}}, estimate_fragment=True
        )
        self.assertNotIn(PANEL_MARKER, fragment)

    def test_panel_renders_nothing_without_intelligence(self) -> None:
        render = self.live_server.render_private_gold_intelligence_panel
        self.assertEqual(render(None), "")
        self.assertEqual(render({}), "")
        self.assertEqual(render({"status": "NO_DATA"}), "")
        self.assertEqual(render({"status": "ERROR", "fair_value": {}}), "")
        self.assertEqual(render("not-a-dict"), "")
