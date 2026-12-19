"""Append-only inference-audit contract tests, isolated from runtime routes."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
import unittest

from sqlalchemy import create_engine
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from core.market_intelligence.coin_catalog import CatalogCoinCommodityCandidate, CatalogCoinCommodityInference
from core.market_intelligence.coin_inference_audit import (
    CoinInferenceAuditCommand,
    CoinInferenceAuditConflictError,
    append_coin_inference_audit,
)
from models.coin_intelligence_inference_audit import CoinIntelligenceInferenceAudit


class _Result:
    def __init__(self, row):
        self.row = row

    def scalar_one_or_none(self):
        return self.row


class _DB:
    def __init__(self, existing=None):
        self.existing = existing
        self.added = []
        self.flushes = 0

    async def execute(self, _statement):
        return _Result(self.existing)

    def add(self, row):
        self.added.append(row)

    async def flush(self):
        self.flushes += 1


def auto() -> CatalogCoinCommodityInference:
    return CatalogCoinCommodityInference(
        status="AUTO_SELECT",
        settlement_term="TOMORROW",
        candidates=(
            CatalogCoinCommodityCandidate(
                commodity_id=71,
                commodity_code="IMAM",
                commodity_name="امام",
                center_project_price=186_900,
                lower_project_price=185_500,
                upper_project_price=188_300,
                confidence="HIGH",
                distance_to_center_relative=0.000535,
            ),
        ),
        snapshot_generated_at_utc="2026-08-04T10:00:00Z",
        snapshot_receipt="b" * 64,
        reason=None,
    )


def command(decision=None, *, price=186_800) -> CoinInferenceAuditCommand:
    return CoinInferenceAuditCommand(
        decision_key="a" * 64,
        source_surface="WEBAPP",
        submitted_project_price=price,
        decision=decision or auto(),
    )


class CoinInferenceAuditTests(unittest.IsolatedAsyncioTestCase):
    async def test_auto_select_records_only_minimal_economic_audit_fields(self) -> None:
        db = _DB()
        result = await append_coin_inference_audit(db, command())
        self.assertIs(result, db.added[0])
        self.assertEqual((result.decision_status, result.selected_commodity_id, result.selected_commodity_name), ("AUTO_SELECT", 71, "امام"))
        self.assertEqual((result.inference_version, result.catalog_resolution_version, db.flushes), ("coin-inference-v4", "coin-catalog-resolution-v2", 1))
        self.assertEqual(result.candidate_scope, "ALL")
        self.assertEqual((result.dominant_underlying_source, result.market_regime), (None, "UNKNOWN"))
        self.assertFalse(any(token in name for name in result.__table__.columns.keys() for token in ("raw", "text", "user", "telegram", "message", "note")))

    async def test_exact_idempotent_replay_returns_existing_row_without_write(self) -> None:
        source = auto()
        existing = SimpleNamespace(
            source_surface="WEBAPP", decision_status="AUTO_SELECT", reason_code=None,
            settlement_term="TOMORROW", candidate_scope="ALL", submitted_project_price=186_800, candidate_count=1,
            selected_commodity_id=71, selected_commodity_code="IMAM", selected_commodity_name="امام",
            inference_version="coin-inference-v4", catalog_resolution_version="coin-catalog-resolution-v2",
            snapshot_receipt="b" * 64, snapshot_generated_at_utc=datetime(2026, 8, 4, 10, 0, tzinfo=timezone.utc),
            dominant_underlying_source=None, market_regime="UNKNOWN",
        )
        db = _DB(existing)
        result = await append_coin_inference_audit(db, command(source))
        self.assertIs(result, existing)
        self.assertEqual((db.added, db.flushes), ([], 0))

    async def test_idempotency_key_cannot_be_reused_for_another_price(self) -> None:
        existing = SimpleNamespace(
            source_surface="WEBAPP", decision_status="AUTO_SELECT", reason_code=None,
            settlement_term="TOMORROW", candidate_scope="ALL", submitted_project_price=186_800, candidate_count=1,
            selected_commodity_id=71, selected_commodity_code="IMAM", selected_commodity_name="امام",
            inference_version="coin-inference-v4", catalog_resolution_version="coin-catalog-resolution-v2",
            snapshot_receipt="b" * 64, snapshot_generated_at_utc=datetime(2026, 8, 4, 10, 0, tzinfo=timezone.utc),
            dominant_underlying_source=None, market_regime="UNKNOWN",
        )
        with self.assertRaises(CoinInferenceAuditConflictError):
            await append_coin_inference_audit(_DB(existing), command(price=186_900))

    async def test_confirm_and_abstain_have_no_hidden_selected_commodity(self) -> None:
        confirm = CatalogCoinCommodityInference(
            status="CONFIRM", settlement_term="CASH", candidates=auto().candidates,
            snapshot_generated_at_utc="2026-08-04T10:00:00Z", snapshot_receipt="b" * 64,
            reason="MULTIPLE_OR_LOW_CONFIDENCE_CANDIDATES",
        )
        abstain = CatalogCoinCommodityInference(
            status="ABSTAIN", settlement_term="CASH", candidates=(), snapshot_generated_at_utc=None,
            snapshot_receipt=None, reason="PRICE_OUTSIDE_PUBLISHED_RANGES",
        )
        confirm_db, abstain_db = _DB(), _DB()
        confirm_row = await append_coin_inference_audit(confirm_db, command(confirm, price=180_900))
        abstain_row = await append_coin_inference_audit(abstain_db, CoinInferenceAuditCommand("c" * 64, "TELEGRAM_BOT", 180_900, abstain))
        self.assertIsNone(confirm_row.selected_commodity_id)
        self.assertIsNone(abstain_row.selected_commodity_id)

    async def test_audit_refuses_noncanonical_or_private_reason_data(self) -> None:
        invalid_candidate = CatalogCoinCommodityInference(
            status="AUTO_SELECT", settlement_term="CASH", candidates=(
                CatalogCoinCommodityCandidate(
                    commodity_id=71, commodity_code="IMAM", commodity_name="not canonical",
                    center_project_price=186_900, lower_project_price=185_500,
                    upper_project_price=188_300, confidence="HIGH", distance_to_center_relative=0.0,
                ),
            ), snapshot_generated_at_utc="2026-08-04T10:00:00Z", snapshot_receipt="b" * 64, reason=None,
        )
        private_reason = CatalogCoinCommodityInference(
            status="ABSTAIN", settlement_term="CASH", candidates=(),
            snapshot_generated_at_utc=None, snapshot_receipt=None, reason="raw user text",
        )
        with self.assertRaisesRegex(ValueError, "catalog_candidate"):
            await append_coin_inference_audit(_DB(), command(invalid_candidate, price=186_800))
        with self.assertRaisesRegex(ValueError, "reason_invalid"):
            await append_coin_inference_audit(
                _DB(), CoinInferenceAuditCommand("d" * 64, "INTERNAL", 186_800, private_reason)
            )

    async def test_audit_requires_safe_frozen_market_context(self) -> None:
        with self.assertRaisesRegex(ValueError, "underlying_source_invalid"):
            await append_coin_inference_audit(
                _DB(),
                CoinInferenceAuditCommand(
                    "e" * 64, "WEBAPP", 186_800, auto(),
                    dominant_underlying_source="private physical today",
                ),
            )
        with self.assertRaisesRegex(ValueError, "market_regime_invalid"):
            await append_coin_inference_audit(
                _DB(),
                CoinInferenceAuditCommand(
                    "f" * 64, "WEBAPP", 186_800, auto(), market_regime="SHOCK"
                ),
            )


    async def test_audit_accepts_day_after_tomorrow_settlement_term(self) -> None:
        decision = CatalogCoinCommodityInference(
            status="AUTO_SELECT",
            settlement_term="DAY_AFTER_TOMORROW",
            candidates=auto().candidates,
            snapshot_generated_at_utc="2026-08-04T10:00:00Z",
            snapshot_receipt="b" * 64,
            reason=None,
        )
        db = _DB()
        result = await append_coin_inference_audit(db, command(decision))
        self.assertEqual(result.settlement_term, "DAY_AFTER_TOMORROW")


class CoinInferenceAuditStorageTests(unittest.TestCase):
    def test_postgresql_identifiers_fit_the_database_limit(self) -> None:
        """Keep model-level schema names valid for PostgreSQL migrations."""
        identifier_names = [
            item.name
            for item in CoinIntelligenceInferenceAudit.__table__.constraints
            | CoinIntelligenceInferenceAudit.__table__.indexes
            if item.name
        ]
        self.assertTrue(identifier_names)
        self.assertTrue(
            all(len(name) <= 63 for name in identifier_names),
            msg=f"PostgreSQL identifier limit exceeded: {identifier_names}",
        )

    def test_table_rejects_an_auto_decision_without_a_selected_commodity(self) -> None:
        engine = create_engine("sqlite:///:memory:")
        CoinIntelligenceInferenceAudit.__table__.create(engine)
        session = Session(engine)
        try:
            session.add(
                CoinIntelligenceInferenceAudit(
                    decision_key="e" * 64,
                    source_surface="WEBAPP",
                    decision_status="AUTO_SELECT",
                    settlement_term="CASH",
                    candidate_scope="ALL",
                    submitted_project_price=186_800,
                    candidate_count=1,
                    inference_version="coin-inference-v3",
                    catalog_resolution_version="coin-catalog-resolution-v1",
                    snapshot_receipt="b" * 64,
                    snapshot_generated_at_utc=datetime(2026, 8, 4, 10, 0, tzinfo=timezone.utc),
                )
            )
            with self.assertRaises(IntegrityError):
                session.commit()
        finally:
            session.rollback()
            session.close()
            engine.dispose()

    def test_table_accepts_pack_only_confirmation_evidence(self) -> None:
        engine = create_engine("sqlite:///:memory:")
        CoinIntelligenceInferenceAudit.__table__.create(engine)
        session = Session(engine)
        try:
            session.add(
                CoinIntelligenceInferenceAudit(
                    decision_key="f" * 64,
                    source_surface="TELEGRAM_BOT",
                    decision_status="CONFIRM",
                    reason_code="NEAREST_CENTER_FALLBACK_REQUIRES_CONFIRMATION",
                    settlement_term="CASH",
                    candidate_scope="PACK_ONLY",
                    submitted_project_price=105_000,
                    candidate_count=1,
                    inference_version="coin-inference-v4",
                    catalog_resolution_version="coin-catalog-resolution-v2",
                    snapshot_receipt="c" * 64,
                    snapshot_generated_at_utc=datetime(
                        2026, 8, 22, 8, 0, tzinfo=timezone.utc
                    ),
                )
            )
            session.commit()
            self.assertEqual(
                session.query(CoinIntelligenceInferenceAudit).one().candidate_scope,
                "PACK_ONLY",
            )
        finally:
            session.rollback()
            session.close()
            engine.dispose()

    def test_table_accepts_day_after_tomorrow_settlement_term(self) -> None:
        engine = create_engine("sqlite:///:memory:")
        CoinIntelligenceInferenceAudit.__table__.create(engine)
        session = Session(engine)
        try:
            session.add(
                CoinIntelligenceInferenceAudit(
                    decision_key="9" * 64,
                    source_surface="WEBAPP",
                    decision_status="CONFIRM",
                    settlement_term="DAY_AFTER_TOMORROW",
                    candidate_scope="ALL",
                    submitted_project_price=190_000,
                    candidate_count=1,
                    inference_version="coin-inference-v4",
                    catalog_resolution_version="coin-catalog-resolution-v2",
                    snapshot_receipt="d" * 64,
                    snapshot_generated_at_utc=datetime(
                        2026, 12, 19, 8, 0, tzinfo=timezone.utc
                    ),
                )
            )
            session.commit()
            self.assertEqual(
                session.query(CoinIntelligenceInferenceAudit).one().settlement_term,
                "DAY_AFTER_TOMORROW",
            )
        finally:
            session.rollback()
            session.close()
            engine.dispose()

    def test_day_after_tomorrow_migration_widens_settlement_evidence_safely(self) -> None:
        migration = (
            Path(__file__).resolve().parents[1]
            / "migrations/versions/f2a3b4c5d6e7_add_day_after_tomorrow_settlement_type.py"
        ).read_text(encoding="utf-8")
        self.assertIn('revision: str = "f2a3b4c5d6e7"', migration)
        self.assertIn(
            'down_revision: Union[str, Sequence[str], None] = "e1f4a5b6c7d8"',
            migration,
        )
        self.assertIn("autocommit_block()", migration)
        self.assertIn(
            "ALTER TYPE settlementtype ADD VALUE IF NOT EXISTS", migration
        )
        self.assertIn("'DAY_AFTER_TOMORROW'", migration)
        self.assertIn("sa.String(length=32)", migration)
        self.assertIn(
            "settlement_term IN ('CASH', 'TOMORROW', 'DAY_AFTER_TOMORROW')",
            migration,
        )
        self.assertNotIn("DELETE FROM", migration.upper())

    def test_pack_scope_migration_replaces_only_the_scope_constraint(self) -> None:
        migration = (
            Path(__file__).resolve().parents[1]
            / "migrations/versions/ff5a6b7c8d9e_allow_pack_only_inference_scope.py"
        ).read_text(encoding="utf-8")
        self.assertIn('revision: str = "ff5a6b7c8d9e"', migration)
        self.assertIn(
            'down_revision: Union[str, Sequence[str], None] = "fe4f5a6b7c8d"',
            migration,
        )
        self.assertEqual(migration.count("op.drop_constraint("), 2)
        self.assertEqual(migration.count("op.create_check_constraint("), 2)
        self.assertIn(
            "candidate_scope IN ('ALL', 'LOW_DATE_ONLY', 'PACK_ONLY')",
            migration,
        )
        self.assertNotIn("DELETE FROM", migration.upper())

    def test_market_context_migration_is_additive_and_downgrade_fails_closed(self) -> None:
        migration = (
            Path(__file__).resolve().parents[1]
            / "migrations/versions/e5a1c4d7b2f9_add_coin_inference_audit_market_context.py"
        ).read_text(encoding="utf-8")
        self.assertIn('down_revision: Union[str, Sequence[str], None] = "d4e8a2b6c1f0"', migration)
        self.assertIn('op.add_column(\n        "coin_intelligence_inference_audits"', migration)
        self.assertIn("ck_coin_infer_audit_market_regime", migration)
        self.assertIn("must be archived before downgrade", migration)


if __name__ == "__main__":
    unittest.main()
