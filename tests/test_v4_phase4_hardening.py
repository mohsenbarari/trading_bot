"""Paired anti-pendulum tests for Phase 4 hardening."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import hashlib
import sqlite3
import subprocess
import sys
import unittest

from core.market_intelligence.coin_rate_engine import (
    _TRADE_OUTLIER_MAX_DEVIATION,
    _ImpliedAnchorCandidate,
    _filter_consensus_outliers,
)
from core.market_intelligence.market_input_materializer import (
    initialize_input_ledger,
    prune_unreferenced_input_snapshots,
    record_inference_use,
)
from core.market_intelligence.market_store import initialize_market_store
from core.market_intelligence.private_coin_processor import (
    _prune_exported_shadow_observations,
)


def _hash(tag: str) -> bytes:
    return hashlib.sha256(tag.encode("utf-8")).digest()


def _candidate(
    price: float,
    minutes_ago: float,
    *,
    event_type: str = "OFFER",
    side: str = "BUY",
    source_code: str = "GROUP_2",
) -> _ImpliedAnchorCandidate:
    base = datetime(2026, 12, 28, 9, 32, 0, tzinfo=timezone.utc)
    return _ImpliedAnchorCandidate(
        anchor_price=price,
        anchor_time=base - timedelta(minutes=minutes_ago),
        anchor_age=minutes_ago * 60.0,
        event_type=event_type,
        side=side,
        quantity=10.0,
        source_code=source_code,
        implied_price=price,
        method="TEST",
        herat_source=None,
        herat_basis_relative=0.0,
        herat_fallback=False,
        weight_scale=1.0,
    )


class Phase4HardeningTests(unittest.TestCase):
    def test_prune_unreferenced_input_snapshots_preserves_recent_and_referenced(self) -> None:
        conn = sqlite3.connect(":memory:")
        try:
            initialize_input_ledger(conn)
            old_unreferenced = _hash("old-unreferenced")
            old_referenced = _hash("old-referenced")
            recent_unreferenced = _hash("recent-unreferenced")
            rows = [
                (old_unreferenced, "2026-12-20T00:00:00Z", "2026-12-20T00:00:00Z"),
                (old_referenced, "2026-12-20T01:00:00Z", "2026-12-20T01:00:00Z"),
                (recent_unreferenced, "2026-12-30T00:00:00Z", "2026-12-30T00:00:00Z"),
            ]
            for digest, win_end, created in rows:
                conn.execute(
                    "INSERT INTO input_snapshots VALUES(?,?,?,?,?)",
                    (digest, win_end, created, "test-v1", "{}"),
                )
                conn.execute(
                    """
                    INSERT INTO input_snapshot_components(
                      input_snapshot_hash,feature_role,source_event_key,consumed_value,
                      consumed_unit,window_start_utc,window_end_utc,sample_count,
                      selection_method,provenance_json
                    ) VALUES(?,?,?,?,?,?,?,?,?,?)
                    """,
                    (
                        digest,
                        "USD_POINT",
                        None,
                        "100000",
                        "TOMAN",
                        win_end,
                        win_end,
                        1,
                        "TEST",
                        "{}",
                    ),
                )
            record_inference_use(
                conn,
                inference_id=_hash("inf-1"),
                input_snapshot_hash=old_referenced,
                model_version="v1",
                settlement="TOMORROW",
                inferred_at_utc="2026-12-20T01:00:05Z",
            )
            deleted = prune_unreferenced_input_snapshots(
                conn,
                as_of_utc="2026-12-31T00:00:00Z",
                retention_days=3,
                batch_size=100,
            )
            self.assertEqual(deleted, 1)
            remaining = {
                bytes(r[0])
                for r in conn.execute(
                    "SELECT input_snapshot_hash FROM input_snapshots"
                ).fetchall()
            }
            self.assertEqual(remaining, {old_referenced, recent_unreferenced})
            remaining_components = {
                bytes(r[0])
                for r in conn.execute(
                    "SELECT input_snapshot_hash FROM input_snapshot_components"
                ).fetchall()
            }
            self.assertEqual(remaining_components, {old_referenced, recent_unreferenced})
        finally:
            conn.close()

    def test_prune_exported_shadow_observations_only_deletes_old_exported_external(self) -> None:
        conn = sqlite3.connect(":memory:")
        try:
            initialize_market_store(conn)
            conn.execute(
                """
                CREATE TABLE market_fact_export_ledger(
                  event_key BLOB PRIMARY KEY,
                  observation_inserted_at_utc TEXT NOT NULL,
                  status TEXT NOT NULL
                )
                """
            )
            # Without ledger table on another connection, helper returns 0 safely.
            empty_conn = sqlite3.connect(":memory:")
            try:
                self.assertEqual(
                    _prune_exported_shadow_observations(
                        empty_conn,
                        as_of_utc="2026-12-31T00:00:00Z",
                    ),
                    0,
                )
            finally:
                empty_conn.close()

            def _insert(tag: str, source: str, event_time: str, inserted: str, status: str | None) -> bytes:
                ek = _hash(tag)
                conn.execute(
                    """
                    INSERT INTO market_observations(
                      event_key,source_code,source_family,event_time_utc,available_at_utc,
                      tehran_datetime,tehran_date,tehran_minute,tehran_weekday,
                      instrument,market_label,settlement_term,trade_form,event_type,side,
                      price_value,price_num,price_unit,currency,quantity_value,quantity_num,
                      quantity_unit,parse_confidence,parser_version,quality_state,
                      quality_policy_version,is_conditional,attributes_json,inserted_at_utc
                    ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                    """,
                    (
                        ek,
                        source,
                        "EXTERNAL_MARKET" if source == "XAUUSD" else "COIN_GROUP",
                        event_time,
                        event_time,
                        event_time,
                        event_time[:10],
                        event_time[11:16],
                        1,
                        "XAUUSD" if source == "XAUUSD" else "COIN_IMAM",
                        "LBL",
                        "TOMORROW",
                        "PAPER_NORMAL",
                        "QUOTE" if source == "XAUUSD" else "OFFER",
                        "MID",
                        "3500",
                        3500.0,
                        "USD",
                        "USD",
                        None,
                        None,
                        None,
                        1.0,
                        "v1",
                        "ELIGIBLE",
                        "p1",
                        0,
                        "{}",
                        inserted,
                    ),
                )
                if status is not None:
                    conn.execute(
                        "INSERT INTO market_fact_export_ledger VALUES(?,?,?)",
                        (ek, inserted, status),
                    )
                return ek

            ek_del = _insert("old-ext-ok", "XAUUSD", "2026-12-10T00:00:00Z", "2026-12-10T00:00:01Z", "SUCCESS")
            ek_keep_grp1 = _insert("old-g1-ok", "GROUP_1", "2026-12-10T00:00:00Z", "2026-12-10T00:00:01Z", "SUCCESS")
            ek_keep_grp2 = _insert("old-g2-ok", "GROUP_2", "2026-12-10T00:00:00Z", "2026-12-10T00:00:01Z", "SUCCESS")
            ek_keep_pg = _insert("old-pg-ok", "PRIVATE_GOLD_CHANNEL", "2026-12-10T00:00:00Z", "2026-12-10T00:00:01Z", "SUCCESS")
            ek_keep_recent = _insert("new-ext-ok", "XAUUSD", "2026-12-25T00:00:00Z", "2026-12-25T00:00:01Z", "SUCCESS")
            ek_keep_unexp = _insert("old-ext-none", "XAUUSD", "2026-12-10T00:00:00Z", "2026-12-10T00:00:01Z", None)
            ek_keep_rej = _insert("old-ext-rej", "XAUUSD", "2026-12-10T00:00:00Z", "2026-12-10T00:00:01Z", "REJECTED")
            ek_keep_stale_ts = _insert("old-ext-mismatch", "XAUUSD", "2026-12-10T00:00:00Z", "2026-12-10T00:00:02Z", "SUCCESS")
            conn.execute(
                "UPDATE market_fact_export_ledger SET observation_inserted_at_utc='2026-12-10T00:00:01Z' WHERE event_key=?",
                (ek_keep_stale_ts,),
            )

            deleted = _prune_exported_shadow_observations(
                conn,
                as_of_utc="2026-12-31T00:00:00Z",
                retention_days=14,
                batch_size=100,
            )
            self.assertEqual(deleted, 1)
            remaining = {
                bytes(r[0])
                for r in conn.execute("SELECT event_key FROM market_observations").fetchall()
            }
            self.assertNotIn(ek_del, remaining)
            self.assertEqual(
                remaining,
                {
                    ek_keep_grp1,
                    ek_keep_grp2,
                    ek_keep_pg,
                    ek_keep_recent,
                    ek_keep_unexp,
                    ek_keep_rej,
                    ek_keep_stale_ts,
                },
            )
        finally:
            conn.close()

    def test_tight_5m_offer_consensus_rejects_outlier_trade_and_respects_guards(self) -> None:
        outlier_trade = _candidate(240_550.0, 0.5, event_type="TRADE", side="UNKNOWN")
        tight_offers = [
            _candidate(248_300.0, 1.0),
            _candidate(248_400.0, 1.5),
            _candidate(248_250.0, 2.0),
            _candidate(248_350.0, 2.5),
            _candidate(248_500.0, 3.0),
        ]
        # 1) >=5 tight causal 5m offers reject -3.14% outlier trade
        filtered = _filter_consensus_outliers([*tight_offers, outlier_trade])
        self.assertNotIn(outlier_trade, filtered)
        self.assertEqual(len(filtered), 5)

        # 2) <5 tight causal 5m offers keeps the same -3.14% trade
        sparse_offers = tight_offers[:4]
        kept_sparse = _filter_consensus_outliers([*sparse_offers, outlier_trade])
        self.assertIn(outlier_trade, kept_sparse)

        # 3) News-shock widening disables the tight 5m cap
        kept_shock = _filter_consensus_outliers(
            [*tight_offers, outlier_trade],
            trade_max_deviation=_TRADE_OUTLIER_MAX_DEVIATION + 0.02,
        )
        self.assertIn(outlier_trade, kept_shock)

    def test_project_outbox_imports_cleanly_standalone(self) -> None:
        try:
            import sqlalchemy  # noqa: F401
        except ModuleNotFoundError:
            self.skipTest("sqlalchemy not installed in this environment")
        proc = subprocess.run(
            [
                sys.executable,
                "-c",
                "import core.market_intelligence.project_outbox as m; assert hasattr(m, '_offer_payload')",
            ],
            capture_output=True,
            text=True,
            timeout=15,
        )
        self.assertEqual(proc.returncode, 0, msg=proc.stderr or proc.stdout)


if __name__ == "__main__":
    unittest.main()
