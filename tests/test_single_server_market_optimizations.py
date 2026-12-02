"""Unit tests for single-server market pipeline and coin-rate engine optimizations."""

from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal
import json
from pathlib import Path
import tempfile
import unittest

from core.market_intelligence.coin_rate_engine import build_coin_rate_estimates
from core.market_intelligence.estimator_snapshot_runtime import (
    _apply_co_located_snapshot_sink,
    publish_estimator_snapshot,
)
from core.market_intelligence.market_contracts import (
    MarketObservation,
    derive_event_key,
)
from core.market_intelligence.market_fact_adapter import (
    initialize_adapter_store,
    prune_hot_market_store_observations,
    run_postgres_adapter_cycle,
)
from core.market_intelligence.market_store import (
    connect_market_store,
    initialize_market_store,
    upsert_observation,
)
from core.market_intelligence.private_pipeline_contracts import (
    MarketFactV1,
    content_hash,
)
from core.market_intelligence.private_pipeline_foundation import throttled_health_write


class _FakePgCursor:
    def __init__(self, state: dict) -> None:
        self._state = state
        self._rows: list = []

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def execute(self, sql: str, params=None) -> None:
        q = " ".join(sql.split())
        if "FROM market_data.stream_sequences" in q:
            self._rows = [(s,) for s in sorted(self._state["streams"])]
        elif "FROM market_data.market_fact_outbox" in q and q.startswith("SELECT"):
            sid, prev_seq, lim = params
            items = [
                r
                for r in self._state["outbox"]
                if r["stream_id"] == sid and r["delivery_sequence"] > prev_seq
            ]
            items.sort(key=lambda r: r["delivery_sequence"])
            self._rows = [
                (
                    r["stream_id"],
                    r["delivery_sequence"],
                    r["fact_id_hex"],
                    r["fact_revision"],
                    r["envelope"],
                    r["created_at_utc"],
                    r["compacted_at"],
                )
                for r in items[:lim]
            ]
        elif "INSERT INTO market_data.market_fact_delivery_checkpoints" in q:
            sid, high_seq = params
            self._state["checkpoints"][sid] = max(
                self._state["checkpoints"].get(sid, 0), int(high_seq)
            )
            self._rows = []
        elif q.startswith("UPDATE market_data.market_fact_outbox"):
            sid, prev_seq, high_seq = params
            for r in self._state["outbox"]:
                if (
                    r["stream_id"] == sid
                    and int(prev_seq) < r["delivery_sequence"] <= int(high_seq)
                ):
                    r["envelope"] = {}
                    r["compacted_at"] = "2026-12-02T12:00:00Z"
            self._rows = []

    def fetchall(self):
        return list(self._rows)


class _FakePgConn:
    def __init__(self, state: dict) -> None:
        self.state = state
        self.closed = 0

    def cursor(self):
        return _FakePgCursor(self.state)

    def rollback(self) -> None:
        return

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


class SingleServerMarketOptimizationsTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tempdir = tempfile.TemporaryDirectory()
        self.root = Path(self.tempdir.name)
        self.connection = connect_market_store(self.root / "market.sqlite3")
        initialize_market_store(self.connection)

    def tearDown(self) -> None:
        self.connection.close()
        self.tempdir.cleanup()

    def _add_obs(
        self,
        key: str,
        *,
        instrument: str,
        price: int,
        unit: str,
        at: str,
        settlement: str,
        form: str,
        event_type: str = "OFFER",
        side: str = "MID",
        qty: int | None = None,
        source_code: str = "GROUP_2",
    ) -> None:
        ek = derive_event_key("opt-test", key)
        upsert_observation(
            self.connection,
            MarketObservation(
                event_key=ek,
                source_code=source_code,
                source_family="GROUP" if source_code.startswith("GROUP_") else "TELEGRAM_PRIVATE",
                event_time_utc=at,
                available_at_utc=at,
                instrument=instrument,
                market_label="TEST_LABEL",
                settlement_term=settlement,
                trade_form=form,
                event_type=event_type,
                side=side,
                price=Decimal(price),
                price_unit=unit,
                quantity=Decimal(qty) if qty is not None else None,
                quantity_unit="COIN" if qty is not None else None,
                is_conditional=False,
            ),
        )
        self.connection.execute(
            "UPDATE market_observations SET inserted_at_utc=? WHERE event_key=?",
            (at, ek),
        )
        self.connection.commit()

    def test_consensus_filter_rejects_fat_finger_offer_outlier(self) -> None:
        """Reproduces real Quarter-Bahar 86,000 fat-finger quote vs 76,000 book."""
        for m_idx, m_ts in enumerate(
            (
                "2026-11-29T10:08:00Z",
                "2026-11-29T10:11:00Z",
                "2026-11-29T10:13:00Z",
                "2026-11-29T10:15:30Z",
            )
        ):
            self._add_obs(
                f"melted-{m_idx}",
                instrument="MELTED_GOLD_PRIVATE",
                price=113_000_000,
                unit="TOMAN_PER_MESGHAL_750",
                at=m_ts,
                settlement="TOMORROW",
                form="PAPER_NORMAL",
                event_type="QUOTE",
                source_code="PRIVATE_GOLD_PAPER_MINUTE",
            )
        for idx, (ts, side, px, qty) in enumerate(
            [
                ("2026-11-29T10:08:35Z", "SELL", 76_500, 2),
                ("2026-11-29T10:10:41Z", "BUY", 76_000, 30),
                ("2026-11-29T10:12:27Z", "BUY", 76_000, 10),
                ("2026-11-29T10:13:16Z", "BUY", 76_200, 10),
                ("2026-11-29T10:15:25Z", "BUY", 86_000, 20),  # fat-finger outlier!
            ]
        ):
            self._add_obs(
                f"q-{idx}",
                instrument="COIN_QUARTER_BAHAR",
                price=px,
                unit="PROJECT_THOUSAND_TOMAN",
                at=ts,
                settlement="TOMORROW",
                form="PHYSICAL",
                event_type="OFFER",
                side=side,
                qty=qty,
            )

        rates = build_coin_rate_estimates(
            self.connection, as_of_utc="2026-11-29T10:16:00Z"
        )
        quarter = next(
            r
            for r in rates
            if r.commodity_code == "QUARTER_BAHAR" and r.settlement_term == "TOMORROW"
        )
        self.assertEqual(quarter.status, "ESTIMATED")
        assert quarter.estimated_project_price is not None
        # Must stay right in the [76,000 .. 76,550] book, NOT jump to 86,000!
        self.assertGreaterEqual(quarter.estimated_project_price, 76_000)
        self.assertLessEqual(quarter.estimated_project_price, 76_550)

    def test_bid_ask_imbalance_microprice_leans_toward_heavy_bid_pressure(self) -> None:
        self._add_obs(
            "melted",
            instrument="MELTED_GOLD_PRIVATE",
            price=113_000_000,
            unit="TOMAN_PER_MESGHAL_750",
            at="2026-11-29T10:15:00Z",
            settlement="TOMORROW",
            form="PAPER_NORMAL",
            event_type="QUOTE",
            source_code="PRIVATE_GOLD_PAPER_MINUTE",
        )
        for i in range(4):
            self._add_obs(
                f"buy-{i}",
                instrument="COIN_IMAM",
                price=260_000,
                unit="PROJECT_THOUSAND_TOMAN",
                at=f"2026-11-29T10:15:{10+i:02d}Z",
                settlement="TOMORROW",
                form="PHYSICAL",
                event_type="OFFER",
                side="BUY",
                qty=50,
            )
        self._add_obs(
            "sell-thin",
            instrument="COIN_IMAM",
            price=260_600,
            unit="PROJECT_THOUSAND_TOMAN",
            at="2026-11-29T10:15:20Z",
            settlement="TOMORROW",
            form="PHYSICAL",
            event_type="OFFER",
            side="SELL",
            qty=1,
        )
        rates = build_coin_rate_estimates(
            self.connection, as_of_utc="2026-11-29T10:15:30Z"
        )
        imam = next(
            r
            for r in rates
            if r.commodity_code == "IMAM" and r.settlement_term == "TOMORROW"
        )
        assert imam.estimated_project_price is not None
        # Midpoint is 260,300; heavy buy book pushes microprice >= 260,350 (< 260,600)
        self.assertGreaterEqual(imam.estimated_project_price, 260_350)
        self.assertLess(imam.estimated_project_price, 260_600)

    def test_throttled_health_write_skips_unchanged_status_within_interval(self) -> None:
        hp = self.root / "health.json"
        throttled_health_write(hp, {"status": "live-ready", "seq": 1}, min_interval_seconds=60.0)
        first = json.loads(hp.read_text())
        self.assertEqual(first["seq"], 1)
        # Same status within 60s -> skipped (no disk fsync)
        throttled_health_write(hp, {"status": "live-ready", "seq": 2}, min_interval_seconds=60.0)
        second = json.loads(hp.read_text())
        self.assertEqual(second["seq"], 1)
        # Status transition -> written immediately!
        throttled_health_write(hp, {"status": "live-degraded", "seq": 3}, min_interval_seconds=60.0)
        third = json.loads(hp.read_text())
        self.assertEqual(third["seq"], 3)

    def test_direct_postgres_adapter_cycle_applies_and_compacts_outbox(self) -> None:
        initialize_adapter_store(self.connection)
        ek = derive_event_key("pg-direct", "1").hex()
        payload = {
            "kind": "EXTERNAL_QUOTE",
            "instrument": "USDT_IRT",
            "quote_kind": "MID",
            "price_value": "70500",
            "price_unit": "TOMAN_PER_USDT",
            "currency": "TOMAN",
        }
        fact_base = {
            "contract": "market_fact/1.0",
            "schema_version": "1.0",
            "fact_id": "a" * 64,
            "event_key": ek,
            "origin_event_key": ek,
            "source_code": "WALLEX_PUBLIC_API",
            "stream_id": "market.fact.wallex-usdt",
            "source_sequence": 1,
            "occurred_at_utc": "2026-12-02T12:00:00Z",
            "available_at_utc": "2026-12-02T12:00:01Z",
            "persisted_at_utc": "2026-12-02T12:00:02Z",
            "parser_version": "external-market-v1",
            "fact_revision": 1,
            "quality_state": "ELIGIBLE",
            "quality_reason_codes": [],
            "payload_hash": content_hash(payload),
            "payload": payload,
        }
        validated = MarketFactV1.model_validate(fact_base)
        fake_pg = _FakePgConn(
            {
                "streams": ["market.fact.wallex-usdt"],
                "checkpoints": {},
                "outbox": [
                    {
                        "stream_id": "market.fact.wallex-usdt",
                        "delivery_sequence": 1,
                        "fact_id_hex": validated.fact_id,
                        "fact_revision": 1,
                        "envelope": validated.model_dump(mode="json"),
                        "created_at_utc": datetime(2026, 12, 2, 12, 0, 2, tzinfo=timezone.utc),
                        "compacted_at": None,
                    }
                ],
            }
        )
        report = run_postgres_adapter_cycle(fake_pg, self.connection)
        self.assertEqual((report.selected, report.applied), (1, 1))
        self.assertEqual(fake_pg.state["checkpoints"]["market.fact.wallex-usdt"], 1)
        self.assertEqual(fake_pg.state["outbox"][0]["envelope"], {})

        # Old non-group observation pruning preserves GROUP_1/GROUP_2 forever
        self._add_obs(
            "old-group",
            instrument="COIN_IMAM",
            price=250_000,
            unit="PROJECT_THOUSAND_TOMAN",
            at="2026-09-01T10:00:00Z",
            settlement="TOMORROW",
            form="PHYSICAL",
            source_code="GROUP_1",
        )
        self._add_obs(
            "old-tick",
            instrument="MELTED_GOLD_PRIVATE",
            price=100_000_000,
            unit="TOMAN_PER_MESGHAL_750",
            at="2026-09-01T10:00:00Z",
            settlement="TOMORROW",
            form="PAPER_NORMAL",
            event_type="QUOTE",
            source_code="PRIVATE_GOLD_PAPER_MINUTE",
        )
        pruned = prune_hot_market_store_observations(self.connection, retention_days=10)
        self.assertEqual(pruned, 1)
        rem_sources = {
            r[0]
            for r in self.connection.execute(
                "SELECT source_code FROM market_observations"
            ).fetchall()
        }
        self.assertIn("GROUP_1", rem_sources)
        self.assertNotIn("PRIVATE_GOLD_PAPER_MINUTE", rem_sources)

    def test_co_located_snapshot_sink_publishes_acknowledged_view_and_ledger(self) -> None:
        self._add_obs(
            "melted",
            instrument="MELTED_GOLD_PRIVATE",
            price=113_000_000,
            unit="TOMAN_PER_MESGHAL_750",
            at=datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z"),
            settlement="TOMORROW",
            form="PAPER_NORMAL",
            event_type="QUOTE",
            source_code="PRIVATE_GOLD_PAPER_MINUTE",
        )
        snap_dir = self.root / "snapshots"
        web_dir = self.root / "web-snapshots"
        cal_dir = self.root / "calibration"
        state_dir = self.root / "state"
        snap_dir.mkdir(parents=True, exist_ok=True)
        state_dir.mkdir(parents=True, exist_ok=True)
        snap_path = snap_dir / "latest-estimator-snapshot.json"
        publish_estimator_snapshot(
            market_store_path=self.root / "market.sqlite3",
            state_path=state_dir / "estimator-state.sqlite3",
            output_path=snap_path,
            feed_mode="PRIVATE_PRIMARY",
        )
        import os
        old_web = os.environ.get("MARKET_PIPELINE_WEB_SNAPSHOT_ROOT")
        old_cal = os.environ.get("MARKET_PIPELINE_CALIBRATION_ROOT")
        os.environ["MARKET_PIPELINE_WEB_SNAPSHOT_ROOT"] = str(web_dir)
        os.environ["MARKET_PIPELINE_CALIBRATION_ROOT"] = str(cal_dir)
        try:
            res = _apply_co_located_snapshot_sink(
                snapshot_path=snap_path,
                state_directory=state_dir,
                feed_mode="PRIVATE_PRIMARY",
                run_compaction=True,
            )
        finally:
            if old_web is None:
                os.environ.pop("MARKET_PIPELINE_WEB_SNAPSHOT_ROOT", None)
            else:
                os.environ["MARKET_PIPELINE_WEB_SNAPSHOT_ROOT"] = old_web
            if old_cal is None:
                os.environ.pop("MARKET_PIPELINE_CALIBRATION_ROOT", None)
            else:
                os.environ["MARKET_PIPELINE_CALIBRATION_ROOT"] = old_cal
        self.assertEqual(res.status, "ACKNOWLEDGED")
        self.assertTrue((snap_dir / "latest-private-primary.json").is_file())
        self.assertTrue((web_dir / "latest-private-primary.json").is_file())
        self.assertTrue((cal_dir / "prediction-ledger.sqlite3").is_file())


if __name__ == "__main__":
    unittest.main()
