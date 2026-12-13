"""Stage 1 foundation tests for POD V3.2 (baselines, ledger, intake, relations).

Every fixture is synthetic and temporary.  The suite never reads or writes a
live ``/srv`` store, never imports an incumbent module and never touches the
network, a model or a feature flag.
"""

from __future__ import annotations

from dataclasses import FrozenInstanceError
from datetime import datetime, timedelta, timezone
import hashlib
import json
import math
from pathlib import Path
import sqlite3
import tempfile
import unittest

from core.market_intelligence.pod_v32 import baselines as bl
from core.market_intelligence.pod_v32 import offer_engines as oe
from core.market_intelligence.pod_v32 import offer_intake as oi
from core.market_intelligence.pod_v32 import offer_relations as orel
from core.market_intelligence.pod_v32 import pattern_migration as pm
from core.market_intelligence.pod_v32.clock_calendar import TEHRAN_TZ, UTC_TZ
from core.market_intelligence.pod_v32.contracts import (
    ContractViolation,
    CycleSnapshot,
    DecisionSpec,
    PodMessage,
    compute_official_parity_toman,
)
from core.market_intelligence.pod_v32.incumbent_disposition import (
    ALLOWED_DISPOSITIONS,
    INCUMBENT_TERM_DISPOSITION,
    DispositionAuditError,
    export_disposition_csv,
    export_disposition_rows,
    validate_disposition_completeness,
)
from core.market_intelligence.pod_v32.ledger import (
    CandidateOutcomeLedger,
    LedgerConflict,
    LedgerRejection,
)
from core.market_intelligence.pod_v32.settlement import ClosedBarCandidate
from core.market_intelligence.pod_v32.settlement import evaluate_settlement

ORIGIN = int(datetime(2026, 12, 15, 10, 0, tzinfo=TEHRAN_TZ).timestamp())  # Tue
TARGET = ORIGIN + 3600
DEADLINE = ORIGIN + 300
CUTOFF = ORIGIN - 600
XAUUSD = 3700.0
HERAT_TOMAN = 290000.0
PARITY = compute_official_parity_toman(XAUUSD, HERAT_TOMAN)

INCUMBENT_TERMS = (
    "beta0",
    "z_gain",
    "offer_gain",
    "auction_shift",
    "base_p50",
    "log_bs",
    "cvd_z",
    "pm_phys",
    "pm_swim",
    "offer_adj",
    "session_adj",
    "auction_adj",
    "exp_parity_bounded",
    "cond_sigma",
    "gate_widen",
)


def make_cycle(
    cycle_id: str = "c1", cutoff: int = CUTOFF, origin: int = ORIGIN
) -> CycleSnapshot:
    return CycleSnapshot.build(
        cycle_id,
        {"xau": "rev-x1", "herat": "rev-h1", "bubble": "rev-b1"},
        clock_basis="closed_bar",
        calendar_version="v32-native-1",
        information_cutoff_epoch=cutoff,
        source_inputs={"origin": origin},
    )


def make_decision(
    decision_id: str = "d1",
    cycle_id: str = "c1",
    origin: int = ORIGIN,
    horizon: int = 60,
) -> DecisionSpec:
    return DecisionSpec(
        decision_id=decision_id,
        cycle_id=cycle_id,
        horizon_minutes=horizon,
        origin_close_epoch=origin,
        target_close_epoch=origin + 60 * horizon,
        decision_deadline_epoch=origin + 300,
    )


def settlement_candidates(
    decision: DecisionSpec, delta_seconds: int, *, revision: int = 0
) -> list[ClosedBarCandidate]:
    return [
        ClosedBarCandidate(
            venue=venue,
            bar_close_epoch=decision.target_close_epoch
            + delta_seconds,
            price=100.0 + index,
            available_epoch=decision.target_close_epoch
            + delta_seconds
            + 10,
            revision=revision,
        )
        for index, venue in enumerate(("ABSHODEH", "HERAT", "XAU"))
    ]


class V32Stage1FoundationTests(unittest.TestCase):
    """All Stage 1 modules through synthetic, disposable fixtures only."""

    maxDiff = None

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="v32-stage1-")
        self.addCleanup(self._tmp.cleanup)
        self.tmp_path = Path(self._tmp.name)

    # -- shared assertions -------------------------------------------------
    def assert_valid_message(
        self, output: bl.BaselineOutput, *, target: str, decision: DecisionSpec
    ) -> PodMessage:
        self.assertIsInstance(output, bl.BaselineOutput)
        message = output.message
        self.assertIsInstance(message, PodMessage)
        self.assertFalse(message.predicts_abshodeh_return)
        self.assertEqual(message.target, target)
        quantiles = message.quantiles_bps
        self.assertEqual(
            set(quantiles), {"P10", "P25", "P50", "P75", "P90"}
        )
        ordered = [quantiles[key] for key in ("P10", "P25", "P50", "P75", "P90")]
        self.assertEqual(ordered, sorted(ordered))
        for value in ordered:
            self.assertTrue(math.isfinite(value))
        self.assertEqual(len(message.authority_key.as_tuple()), 10)
        self.assertEqual(
            message.capabilities.effective_permissions,
            frozenset({"center", "scale"}),
        )
        self.assertLessEqual(
            message.emitted_epoch, message.first_readable_epoch
        )
        self.assertLessEqual(
            message.first_readable_epoch, message.expiry_epoch
        )
        self.assertEqual(message.emitted_epoch, decision.origin_close_epoch)
        self.assertEqual(message.expiry_epoch, decision.decision_deadline_epoch)
        self.assertLessEqual(
            message.first_readable_epoch, decision.decision_deadline_epoch
        )
        self.assertLess(decision.decision_deadline_epoch, decision.target_close_epoch)
        return message

    # -- 1. incumbent disposition -----------------------------------------
    def test_incumbent_disposition_covers_all_fifteen_terms(self):
        self.assertEqual(
            tuple(entry.term_name for entry in INCUMBENT_TERM_DISPOSITION),
            INCUMBENT_TERMS,
        )
        self.assertEqual(len(INCUMBENT_TERM_DISPOSITION), 15)
        for entry in INCUMBENT_TERM_DISPOSITION:
            self.assertIn(entry.disposition, ALLOWED_DISPOSITIONS)
            self.assertTrue(entry.source_location)
            self.assertTrue(entry.target_owner)
            self.assertTrue(entry.rationale)
        self.assertEqual(
            validate_disposition_completeness(INCUMBENT_TERMS),
            INCUMBENT_TERMS,
        )

    def test_incumbent_disposition_export_and_fail_closed(self):
        rows = export_disposition_rows()
        self.assertEqual(len(rows), 15)
        self.assertEqual(rows[0]["term_name"], "beta0")
        csv_text = export_disposition_csv()
        self.assertTrue(csv_text.startswith("term_name,source_location,"))
        self.assertEqual(csv_text.count("\n"), 16)
        with self.assertRaises(DispositionAuditError) as missing:
            validate_disposition_completeness(INCUMBENT_TERMS + ("ghost",))
        self.assertEqual(missing.exception.code, "MISSING_TERM_DISPOSITION")
        with self.assertRaises(DispositionAuditError) as duplicate:
            validate_disposition_completeness(("beta0", "beta0"))
        self.assertEqual(duplicate.exception.code, "DUPLICATE_EXPECTED_TERM")

    # -- 2. baseline contract validity ------------------------------------
    def test_all_baselines_emit_valid_stage0_messages(self):
        cycle = make_cycle()
        decision = make_decision()
        x0 = bl.XauBaselineX0().predict(
            cycle,
            decision,
            [bl.XauReturnBar(CUTOFF - 300, 8.0), bl.XauReturnBar(CUTOFF, -4.0)],
        )
        self.assert_valid_message(x0, target="xau_ret", decision=decision)
        h0 = bl.HeratBaselineH0().predict(
            cycle,
            decision,
            {
                "ta": bl.HeratComponent(4.0, 2.0),
                "news": bl.HeratComponent(-1.0, 1.5),
            },
        )
        self.assert_valid_message(h0, target="herat_ret", decision=decision)
        rows = [
            bl.SettledBubbleRow(ORIGIN - 10000, ORIGIN - 9000, 5.0, 12.0),
            bl.SettledBubbleRow(ORIGIN - 5000, ORIGIN - 4000, -3.0, 12.0),
        ]
        b0 = bl.BubbleBaselineZero().predict(cycle, decision, rows)
        self.assert_valid_message(b0, target="bubble_delta", decision=decision)
        mr_records = [
            bl.BubbleMrRecord(
                ORIGIN - 120000, ORIGIN - 110000, -8.0, 20.0, "session-a"
            ),
            bl.BubbleMrRecord(
                ORIGIN - 100000, ORIGIN - 95000, -4.0, 10.0, "session-b"
            ),
        ]
        model = bl.BubbleBaselineMeanReversion()
        fit = model.fit(mr_records, fit_cutoff_epoch=CUTOFF)
        b0mr = model.predict(
            fit, cycle, decision, origin_bubble_bps=20.0
        )
        self.assert_valid_message(
            b0mr, target="bubble_delta", decision=decision
        )


    # -- 3. X0 causal EWMA and native schedule status ----------------------
    def test_x0_ignores_future_bars_and_matches_manual_ewma(self):
        cycle = make_cycle()
        decision = make_decision()
        prior = [
            bl.XauReturnBar(CUTOFF - 600, 6.0),
            bl.XauReturnBar(CUTOFF - 300, -3.0),
            bl.XauReturnBar(CUTOFF, 4.0),
        ]
        poisoned = prior + [
            bl.XauReturnBar(CUTOFF + 300, 900.0),
            bl.XauReturnBar(CUTOFF + 600, -800.0),
        ]
        model = bl.XauBaselineX0(ewma_lambda=0.9)
        clean = model.predict(cycle, decision, prior)
        dirty = model.predict(cycle, decision, poisoned)
        self.assertEqual(clean.signature(), dirty.signature())
        variance = 6.0 ** 2
        for value in (-3.0, 4.0):
            variance = 0.9 * variance + 0.1 * value ** 2
        expected = max(math.sqrt(variance), 1.0)
        self.assertAlmostEqual(
            clean.message.quantiles_bps["P90"],
            1.2815515655446004 * expected,
            places=12,
        )
        self.assertEqual(clean.telemetry["bars_used"], 3)
        self.assertEqual(clean.telemetry["last_used_epoch"], CUTOFF)

    def test_x0_full_closure_emits_closed_zero(self):
        origin = int(
            datetime(2026, 12, 19, 12, 0, tzinfo=TEHRAN_TZ).timestamp()
        )  # Saturday
        cycle = make_cycle("c-sat", origin=origin)
        decision = make_decision("d-sat", "c-sat", origin=origin)
        output = bl.XauBaselineX0().predict(
            cycle, decision, [bl.XauReturnBar(origin - 600, 50.0)]
        )
        self.assertEqual(output.telemetry["status"], "CLOSED_ZERO")
        self.assertEqual(output.telemetry["venue_status"], "CLOSED")
        for value in output.message.quantiles_bps.values():
            self.assertEqual(value, 0.0)

    def test_x0_reopen_transition_uses_deterministic_fallback_sigma(self):
        session_start = int(
            datetime(2026, 12, 13, 22, 0, tzinfo=UTC_TZ).timestamp()
        )  # Sunday XAU open
        origin = session_start + 60
        cycle = make_cycle("c-reopen", cutoff=origin - 600, origin=origin)
        decision = make_decision("d-reopen", "c-reopen", origin=origin)
        output = bl.XauBaselineX0(reopen_sigma_bps=12.0).predict(
            cycle, decision, [bl.XauReturnBar(origin - 900, 40.0)]
        )
        self.assertTrue(output.telemetry["reopen_fallback"])
        self.assertEqual(output.telemetry["sigma_bps"], 12.0)
        self.assertAlmostEqual(
            output.message.quantiles_bps["P90"],
            1.2815515655446004 * 12.0,
            places=12,
        )

    # -- 4. H0 schedule vs fusion and internal exclusions ------------------
    def test_h0_separates_venue_schedule_state_from_fusion_mode(self):
        cycle = make_cycle()
        decision = make_decision()
        model = bl.HeratBaselineH0()
        components = {
            "ta": bl.HeratComponent(5.0, 3.0, True, True),
            "pattern_usdt": bl.HeratComponent(4.0, 2.0, True, True),
            "news": bl.HeratComponent(1.0, 1.0),
        }
        full = model.predict(cycle, decision, components)
        self.assertEqual(full.telemetry["venue_status"], "OPEN")
        self.assertEqual(full.telemetry["fusion_mode"], bl.FUSION_SHARED_USDT_TRIMMED)
        self.assertAlmostEqual(
            sum(full.telemetry["structural_weights"].values()), 1.0, places=12
        )
        trimmed = model.predict(
            cycle,
            decision,
            components,
            exclude_components=frozenset({"news"}),
        )
        self.assertEqual(trimmed.telemetry["consumed_components"], ("ta", "pattern_usdt"))
        self.assertEqual(trimmed.telemetry["excluded_components"], ("news",))
        self.assertAlmostEqual(
            math.fsum(trimmed.telemetry["structural_weights"].values()),
            1.0,
            places=12,
        )
        single = model.predict(
            cycle,
            decision,
            components,
            exclude_components=frozenset({"news", "pattern_usdt"}),
        )
        self.assertEqual(single.telemetry["fusion_mode"], bl.FUSION_SINGLE_BRANCH)
        self.assertEqual(single.telemetry["structural_weights"], {"ta": 1.0})
        unavailable = model.predict(
            cycle,
            decision,
            components,
            exclude_components=frozenset(bl.HERAT_COMPONENTS),
        )
        self.assertEqual(unavailable.telemetry["fusion_mode"], bl.FUSION_UNAVAILABLE)
        self.assertEqual(unavailable.telemetry["consumed_components"], ())
        for value in unavailable.message.quantiles_bps.values():
            self.assertEqual(value, 0.0)

    def test_h0_closed_schedule_emits_closed_zero(self):
        origin = int(
            datetime(2026, 12, 18, 15, 0, tzinfo=TEHRAN_TZ).timestamp()
        )  # Friday
        cycle = make_cycle("c-fri", origin=origin)
        decision = make_decision("d-fri", "c-fri", origin=origin)
        output = bl.HeratBaselineH0().predict(
            cycle,
            decision,
            {"ta": bl.HeratComponent(5.0, 3.0)},
        )
        self.assertEqual(output.telemetry["venue_status"], "CLOSED")
        self.assertEqual(output.telemetry["fusion_mode"], bl.FUSION_CLOSED_ZERO)
        self.assertEqual(
            output.telemetry["venue_status"] != output.telemetry["fusion_mode"],
            True,
        )
        for value in output.message.quantiles_bps.values():
            self.assertEqual(value, 0.0)


    # -- 5. B0_zero causal scale ------------------------------------------
    def test_b0_zero_uses_only_settled_rows_and_applies_floor(self):
        cycle = make_cycle()
        decision = make_decision()
        model = bl.BubbleBaselineZero(min_sigma_bps=4.0)
        rows = [
            bl.SettledBubbleRow(ORIGIN - 1000, ORIGIN - 900, 10.0),
            bl.SettledBubbleRow(ORIGIN - 800, ORIGIN - 700, -6.0),
            bl.SettledBubbleRow(CUTOFF + 1, CUTOFF + 2, 5000.0),
            bl.SettledBubbleRow(ORIGIN - 1000, CUTOFF + 10, 5000.0),
        ]
        sigma, used = model.fit_scale(rows, CUTOFF)
        self.assertEqual(used, 2)
        expected = math.sqrt((10.0 ** 2 + 6.0 ** 2) / 2.0)
        self.assertAlmostEqual(sigma, expected, places=12)
        output = model.predict(cycle, decision, rows)
        self.assertEqual(output.message.quantiles_bps["P50"], 0.0)
        self.assertAlmostEqual(
            output.message.quantiles_bps["P90"],
            1.2815515655446004 * expected,
            places=12,
        )
        floor_sigma, floor_used = model.fit_scale(
            [bl.SettledBubbleRow(CUTOFF + 1, CUTOFF + 2, 1.0)], CUTOFF
        )
        self.assertEqual((floor_sigma, floor_used), (4.0, 0))

    # -- 6. B0_mr causal fit and future-label mutation invariance ---------
    def test_b0_mr_future_label_mutation_is_bit_identical(self):
        cycle = make_cycle()
        decision = make_decision()
        records = [
            bl.BubbleMrRecord(
                ORIGIN - 120000, ORIGIN - 110000, -10.0, 10.0, "session-a"
            ),
            bl.BubbleMrRecord(
                ORIGIN - 100000, ORIGIN - 95000, -20.0, 20.0, "session-b"
            ),
        ]
        model = bl.BubbleBaselineMeanReversion()
        fit_before = model.fit(records, fit_cutoff_epoch=CUTOFF)
        message_before = model.predict(
            fit_before, cycle, decision, origin_bubble_bps=25.0
        )
        poisoned = records + [
            bl.BubbleMrRecord(
                CUTOFF + 1, CUTOFF + 2, 9999.0, -500.0, "future-session"
            ),
            bl.BubbleMrRecord(
                CUTOFF - 100, CUTOFF + 50, 8888.0, 900.0, "late-label"
            ),
        ]
        fit_after = model.fit(poisoned, fit_cutoff_epoch=CUTOFF)
        message_after = model.predict(
            fit_after, cycle, decision, origin_bubble_bps=25.0
        )
        self.assertEqual(fit_before, fit_after)
        self.assertEqual(fit_before.signature(), fit_after.signature())
        self.assertEqual(message_before.signature(), message_after.signature())
        self.assertEqual(fit_before.n_rows, 2)
        self.assertTrue(fit_before.uses_session_identity)

    def test_b0_mr_equation_clip_and_nonnegative_k(self):
        cycle = make_cycle()
        decision = make_decision()
        model = bl.BubbleBaselineMeanReversion(cap_bps=45.0)
        records = [
            bl.BubbleMrRecord(
                ORIGIN - 120000, ORIGIN - 110000, -10.0, 10.0
            ),
            bl.BubbleMrRecord(
                ORIGIN - 100000, ORIGIN - 95000, -20.0, 20.0
            ),
        ]
        fit = model.fit(records, fit_cutoff_epoch=CUTOFF)
        self.assertEqual(fit.eq_center_bps, 15.0)
        self.assertAlmostEqual(fit.k, 1.0, places=12)
        self.assertGreaterEqual(fit.k, 0.0)
        output = model.predict(fit, cycle, decision, origin_bubble_bps=25.0)
        self.assertAlmostEqual(output.message.quantiles_bps["P50"], -10.0, places=12)
        clipped = model.predict(fit, cycle, decision, origin_bubble_bps=1000.0)
        self.assertEqual(clipped.message.quantiles_bps["P50"], -45.0)
        # Negative covariance must clamp to k = 0, never a positive feedback loop.
        anti = [
            bl.BubbleMrRecord(ORIGIN - 120000, ORIGIN - 110000, 10.0, 10.0),
            bl.BubbleMrRecord(ORIGIN - 100000, ORIGIN - 95000, 20.0, 20.0),
        ]
        anti_fit = model.fit(anti, fit_cutoff_epoch=CUTOFF)
        self.assertEqual(anti_fit.k, 0.0)
        self.assertEqual(
            model.predict(
                anti_fit, cycle, decision, origin_bubble_bps=100.0
            ).message.quantiles_bps["P50"],
            0.0,
        )

    def test_b0_mr_embargo_excludes_recent_labels(self):
        cycle = make_cycle()
        decision = make_decision()
        records = [
            bl.BubbleMrRecord(ORIGIN - 100000, ORIGIN - 99000, -5.0, 10.0),
            bl.BubbleMrRecord(CUTOFF - 100, CUTOFF - 50, -99.0, 20.0),
        ]
        model = bl.BubbleBaselineMeanReversion()
        fit = model.fit(
            records, fit_cutoff_epoch=CUTOFF, embargo_seconds=86400
        )
        self.assertEqual(fit.n_rows, 1)
        self.assertEqual(fit.k, 0.0)
        self.assertEqual(fit.sigma_bps, 4.0)

    def test_b0_mr_default_24h_embargo_requires_origin_and_blocks_future_fit(self):
        cycle = make_cycle()
        decision = make_decision()
        model = bl.BubbleBaselineMeanReversion()
        # ``P1-10``: a 3-tuple / origin-less mapping cannot fit mean reversion.
        with self.assertRaisesRegex(ValueError, "origin_bubble_bps is required"):
            model.fit(
                [(ORIGIN - 120000, ORIGIN - 110000, -8.0)],
                fit_cutoff_epoch=CUTOFF,
            )
        with self.assertRaisesRegex(ValueError, "origin_bubble_bps is required"):
            model.fit(
                [
                    {
                        "target_close_epoch": ORIGIN - 120000,
                        "label_available_epoch": ORIGIN - 110000,
                        "realized_delta_bps": -8.0,
                    }
                ],
                fit_cutoff_epoch=CUTOFF,
            )
        # The default embargo is 24h, so a fresh in-window label is purged.
        recent = [
            bl.BubbleMrRecord(ORIGIN - 2000, ORIGIN - 1000, -10.0, 10.0)
        ]
        purged = model.fit(recent, fit_cutoff_epoch=CUTOFF)
        self.assertEqual(purged.embargo_seconds, 86400)
        self.assertEqual(purged.n_rows, 0)
        causal = [
            bl.BubbleMrRecord(
                ORIGIN - 120000, ORIGIN - 110000, -10.0, 10.0, "session-a"
            ),
            bl.BubbleMrRecord(
                ORIGIN - 100000, ORIGIN - 95000, -20.0, 20.0, "session-b"
            ),
        ]
        fit = model.fit(causal, fit_cutoff_epoch=CUTOFF)
        self.assertEqual(fit.eq_center_bps, 15.0)
        self.assertEqual(fit.n_rows, 2)
        output = model.predict(fit, cycle, decision, origin_bubble_bps=25.0)
        self.assertAlmostEqual(output.message.quantiles_bps["P50"], -10.0, places=12)
        # A fit frozen after the cycle cutoff is a future leak at predict time.
        future_fit = model.fit(causal, fit_cutoff_epoch=ORIGIN)
        self.assertGreater(future_fit.fit_cutoff_epoch, cycle.information_cutoff_epoch)
        with self.assertRaises(ContractViolation) as caught:
            model.predict(future_fit, cycle, decision, origin_bubble_bps=25.0)
        self.assertEqual(caught.exception.code, "FUTURE_FIT_CUTOFF")


    # -- 7. CandidateOutcomeLedger ----------------------------------------
    def _new_ledger(self) -> CandidateOutcomeLedger:
        ledger = CandidateOutcomeLedger(self.tmp_path / "ledger.db")
        self.addCleanup(ledger.close)
        return ledger

    def _record_decision(
        self,
        ledger: CandidateOutcomeLedger,
        decision_id: str,
        *,
        origin: int = ORIGIN,
        session: str = "session-a",
        cluster: str = "cluster-a",
    ) -> DecisionSpec:
        cycle = make_cycle(
            "c-" + decision_id, cutoff=origin - 600, origin=origin
        )
        ledger.record_cycle(cycle, origin - 600)
        decision = make_decision(
            decision_id, "c-" + decision_id, origin=origin
        )
        ledger.record_decision(
            decision,
            origin_abshodeh_toman=100_000_000.0,
            origin_herat_toman=HERAT_TOMAN,
            origin_xauusd=XAUUSD,
            origin_parity_toman=PARITY,
            origin_bubble_bps=10000.0 * math.log(100_000_000.0 / PARITY),
            tehran_session_id=session,
            event_cluster_id=cluster,
        )
        return decision

    def test_ledger_refuses_production_path_without_override(self):
        with self.assertRaises(LedgerRejection) as refused:
            CandidateOutcomeLedger(
                Path("/srv/trading-bot/v32-stage1-forbidden.db")
            )
        self.assertEqual(refused.exception.code, "REFUSED_PRODUCTION_PATH")

    def test_ledger_allow_production_path_forbidden_and_shadow_root(self):
        with self.assertRaises(LedgerRejection) as flagged:
            CandidateOutcomeLedger(
                Path("/srv/trading-bot/v32_candidate_prod.db"),
                allow_production_path=True,
            )
        self.assertEqual(flagged.exception.code, "ALLOW_PRODUCTION_PATH_FORBIDDEN")
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(LedgerRejection) as outside:
                CandidateOutcomeLedger(
                    Path("/srv/trading-bot/v32_candidate_prod.db"),
                    isolated_shadow_root=tmp,
                )
            self.assertEqual(outside.exception.code, "REFUSED_PRODUCTION_PATH")
        with self.assertRaises(LedgerRejection) as incumbent:
            CandidateOutcomeLedger(Path("/srv/trading-bot/v3_eval_ledger.sqlite3"))
        self.assertEqual(incumbent.exception.code, "REFUSED_INCUMBENT_STORE_NAME")

    def test_ledger_cycle_and_decision_immutability(self):
        ledger = self._new_ledger()
        decision = self._record_decision(ledger, "d-immutable")
        cycle = make_cycle(
            "c-d-immutable", cutoff=decision.origin_close_epoch - 600
        )
        with self.assertRaises(LedgerConflict):
            ledger.record_cycle(cycle, decision.origin_close_epoch - 900)
        with self.assertRaises(LedgerRejection) as future_raw:
            ledger.record_cycle(cycle, decision.origin_close_epoch - 500)
        self.assertEqual(future_raw.exception.code, "FUTURE_RAW_LEAK")
        other = make_decision("d-other", "missing-cycle")
        with self.assertRaises(LedgerRejection) as unknown:
            ledger.record_decision(
                other,
                origin_abshodeh_toman=1.0,
                origin_herat_toman=1.0,
                origin_xauusd=1.0,
                origin_parity_toman=1.0,
                origin_bubble_bps=0.0,
                tehran_session_id="s",
                event_cluster_id="e",
            )
        self.assertEqual(unknown.exception.code, "UNKNOWN_CYCLE")
        bad = make_decision("d-bad-parity", "c-d-bad-parity")
        ledger.record_cycle(
            make_cycle(
                "c-d-bad-parity",
                cutoff=bad.origin_close_epoch - 600,
                origin=bad.origin_close_epoch,
            ),
            bad.origin_close_epoch - 600,
        )
        with self.assertRaises(LedgerRejection) as parity:
            ledger.record_decision(
                bad,
                origin_abshodeh_toman=1.0,
                origin_herat_toman=HERAT_TOMAN,
                origin_xauusd=XAUUSD,
                origin_parity_toman=PARITY + 1234.0,
                origin_bubble_bps=0.0,
                tehran_session_id="s",
                event_cluster_id="e",
            )
        self.assertEqual(parity.exception.code, "PARITY_MISMATCH")

    def test_ledger_rejects_non_causal_decision_bubble_and_origin(self):
        ledger = self._new_ledger()
        cycle = make_cycle("c-noncausal", cutoff=ORIGIN + 100, origin=ORIGIN)
        ledger.record_cycle(cycle, ORIGIN + 100)
        decision = make_decision("d-noncausal", "c-noncausal")
        with self.assertRaises(LedgerRejection) as non_causal:
            ledger.record_decision(
                decision,
                origin_abshodeh_toman=100_000_000.0,
                origin_herat_toman=HERAT_TOMAN,
                origin_xauusd=XAUUSD,
                origin_parity_toman=PARITY,
                origin_bubble_bps=10000.0 * math.log(100_000_000.0 / PARITY),
                tehran_session_id="s",
                event_cluster_id="e",
            )
        self.assertEqual(non_causal.exception.code, "NON_CAUSAL_DECISION")
        bubble_cycle = make_cycle("c-bubble", cutoff=ORIGIN - 600, origin=ORIGIN)
        ledger.record_cycle(bubble_cycle, ORIGIN - 600)
        bubble_decision = make_decision("d-bubble", "c-bubble")
        with self.assertRaises(LedgerRejection) as bubble:
            ledger.record_decision(
                bubble_decision,
                origin_abshodeh_toman=100_000_000.0,
                origin_herat_toman=HERAT_TOMAN,
                origin_xauusd=XAUUSD,
                origin_parity_toman=PARITY,
                origin_bubble_bps=0.0,
                tehran_session_id="s",
                event_cluster_id="e",
            )
        self.assertEqual(bubble.exception.code, "BUBBLE_MISMATCH")
        with self.assertRaises(LedgerRejection) as zero_origin:
            ledger.record_decision(
                make_decision("d-zero", "c-bubble"),
                origin_abshodeh_toman=0.0,
                origin_herat_toman=HERAT_TOMAN,
                origin_xauusd=XAUUSD,
                origin_parity_toman=PARITY,
                origin_bubble_bps=0.0,
                tehran_session_id="s",
                event_cluster_id="e",
            )
        self.assertEqual(zero_origin.exception.code, "INVALID_ORIGIN_PRICE")

    def test_ledger_prediction_rejects_non_causal_cycle_and_chain(self):
        ledger = self._new_ledger()
        decision = self._record_decision(ledger, "d-causal")

        def _message(
            *,
            artifact_id: str,
            cycle_id: str,
            emitted_epoch: int,
            first_readable_epoch: int,
        ) -> PodMessage:
            target = "xau_ret"
            return PodMessage(
                artifact_id=artifact_id,
                cycle_id=cycle_id,
                decision_id=decision.decision_id,
                authority_key=bl.AuthorityKey(
                    source="XAU",
                    variant="x0",
                    model_version="x0",
                    feature_version="stage1",
                    output_kind="FULL_DISTRIBUTION",
                    target=target,
                    horizon=str(decision.horizon_minutes),
                    three_venue_state="x",
                    availability_mask="111",
                    policy_version="p",
                ),
                emitted_epoch=emitted_epoch,
                first_readable_epoch=first_readable_epoch,
                expiry_epoch=decision.decision_deadline_epoch,
                model_available=True,
                units="bps",
                validity="VALID",
                support=3,
                output_kind="FULL_DISTRIBUTION",
                target=target,
                predicts_abshodeh_return=False,
                capabilities=bl._capabilities(),
                quantiles_bps={
                    "P10": -10.0,
                    "P25": -5.0,
                    "P50": 0.0,
                    "P75": 5.0,
                    "P90": 10.0,
                },
            )

        with self.assertRaises(LedgerRejection) as wrong_cycle:
            ledger.record_prediction(
                _message(
                    artifact_id="art-cycle",
                    cycle_id="some-other-cycle",
                    emitted_epoch=decision.origin_close_epoch,
                    first_readable_epoch=decision.origin_close_epoch,
                )
            )
        self.assertEqual(wrong_cycle.exception.code, "CYCLE_MISMATCH")
        with self.assertRaises(LedgerRejection) as non_causal:
            ledger.record_prediction(
                _message(
                    artifact_id="art-chain",
                    cycle_id=decision.cycle_id,
                    emitted_epoch=decision.origin_close_epoch - 100,
                    first_readable_epoch=decision.origin_close_epoch - 100,
                )
            )
        self.assertEqual(non_causal.exception.code, "NON_CAUSAL_PREDICTION")
        valid = _message(
            artifact_id="art-valid",
            cycle_id=decision.cycle_id,
            emitted_epoch=decision.origin_close_epoch,
            first_readable_epoch=decision.origin_close_epoch,
        )
        ledger.record_prediction(valid)
        with self.assertRaises(LedgerConflict):
            ledger.record_prediction(valid)

    def test_ledger_missing_settlement_is_repairable(self):
        ledger = self._new_ledger()
        decision = self._record_decision(ledger, "d-missing")
        missing = ledger.record_settlement(decision.decision_id, candidates=())
        self.assertEqual(missing.settlement_status, "MISSING")
        repaired = ledger.record_settlement(
            decision.decision_id, candidates=settlement_candidates(decision, 0)
        )
        self.assertEqual(repaired.settlement_status, "EXACT")
        again = ledger.record_settlement(
            decision.decision_id, candidates=settlement_candidates(decision, 300)
        )
        self.assertEqual(again.settlement_status, "EXACT")


    def test_ledger_settlement_early_delayed_and_unsynchronized(self):
        ledger = self._new_ledger()
        early = self._record_decision(ledger, "d-early")
        with self.assertRaises(LedgerRejection) as rejected:
            ledger.record_settlement(
                early.decision_id, candidates=settlement_candidates(early, -300)
            )
        self.assertEqual(rejected.exception.code, "EARLY_SETTLEMENT_REJECTED")
        delayed = self._record_decision(ledger, "d-delayed")
        record = ledger.record_settlement(
            delayed.decision_id, candidates=settlement_candidates(delayed, 300)
        )
        self.assertEqual(record.settlement_status, "TOLERATED_DELAYED")
        self.assertFalse(record.exact_eligible)
        late = self._record_decision(ledger, "d-late")
        record_late = ledger.record_settlement(
            late.decision_id, candidates=settlement_candidates(late, 600)
        )
        self.assertEqual(record_late.settlement_status, "TOLERATED_DELAYED")
        self.assertFalse(record_late.exact_eligible)
        unsync = self._record_decision(ledger, "d-unsync")
        mixed = [
            candidate
            for candidate in settlement_candidates(unsync, 0)
            if candidate.venue != "XAU"
        ] + [
            ClosedBarCandidate(
                "XAU",
                unsync.target_close_epoch + 300,
                2400.0,
                unsync.target_close_epoch + 310,
            )
        ]
        with self.assertRaises(LedgerRejection) as unsynchronized:
            ledger.record_settlement(unsync.decision_id, candidates=mixed)
        self.assertEqual(unsynchronized.exception.code, "UNSYNCHRONIZED_LEGS")

    def test_ledger_first_settlement_is_immutable_and_revisions_append(self):
        ledger = self._new_ledger()
        decision = self._record_decision(ledger, "d-frozen")
        first = ledger.record_settlement(
            decision.decision_id, candidates=settlement_candidates(decision, 0)
        )
        self.assertEqual(first.settlement_status, "EXACT")
        late = settlement_candidates(decision, 300, revision=1)
        again = ledger.record_settlement(decision.decision_id, candidates=late)
        self.assertEqual(again.settlement_status, "EXACT")
        self.assertEqual(
            again.common_matched_close_epoch, first.common_matched_close_epoch
        )
        revisions = ledger.settlement_revisions(decision.decision_id)
        self.assertEqual(len(revisions), 3)
        self.assertTrue(all(row["revision"] == 1 for row in revisions))
        ledger.record_settlement(decision.decision_id, candidates=late)
        self.assertEqual(
            len(ledger.settlement_revisions(decision.decision_id)), 3
        )

    def test_ledger_prediction_and_consumption_append_only(self):
        ledger = self._new_ledger()
        decision = self._record_decision(ledger, "d-predict")
        cycle = make_cycle(
            "c-d-predict",
            cutoff=decision.origin_close_epoch - 600,
            origin=decision.origin_close_epoch,
        )
        output = bl.XauBaselineX0().predict(
            cycle,
            decision,
            [bl.XauReturnBar(decision.origin_close_epoch - 900, 9.0)],
        )
        ledger.record_prediction(output.message)
        with self.assertRaises(LedgerConflict):
            ledger.record_prediction(output.message)
        from core.market_intelligence.pod_v32.contracts import (
            validate_message_for_decision,
        )
        consumption = validate_message_for_decision(
            output.message,
            decision,
            cycle,
            consumed_epoch=decision.origin_close_epoch + 100,
        )
        ledger.record_consumption(consumption)
        connection = sqlite3.connect(str(ledger.db_path))
        try:
            self.assertEqual(
                connection.execute(
                    "SELECT COUNT(*) FROM predictions"
                ).fetchone()[0],
                1,
            )
            self.assertEqual(
                connection.execute(
                    "SELECT COUNT(*) FROM consumptions"
                ).fetchone()[0],
                1,
            )
        finally:
            connection.close()


    def test_ledger_causal_queries_and_support_counts(self):
        ledger = self._new_ledger()
        exact = self._record_decision(
            ledger, "d-exact", session="session-a", cluster="cluster-a"
        )
        delayed = self._record_decision(
            ledger, "d-delay", session="session-b", cluster="cluster-b"
        )
        ledger.record_settlement(
            exact.decision_id, candidates=settlement_candidates(exact, 0)
        )
        ledger.record_settlement(
            delayed.decision_id, candidates=settlement_candidates(delayed, 300)
        )
        horizon = exact.horizon_minutes
        exact_only = ledger.query_causally_settled(
            delayed.target_close_epoch + 1000,
            exact_only=True,
            horizon_minutes=horizon,
        )
        self.assertEqual([row.decision_id for row in exact_only], ["d-exact"])
        inclusive = ledger.query_causally_settled(
            delayed.target_close_epoch + 1000, exact_only=False
        )
        self.assertEqual(
            {row.decision_id for row in inclusive}, {"d-exact", "d-delay"}
        )
        self.assertTrue(
            all(row.exact_eligible is False for row in inclusive if row.decision_id == "d-delay")
        )
        self.assertEqual(
            ledger.query_causally_settled(exact.target_close_epoch - 1),
            (),
        )
        counts = ledger.count_independent_support(inclusive)
        self.assertEqual(counts.bar_rows, 2)
        self.assertEqual(counts.independent_sessions, 2)
        self.assertEqual(counts.event_clusters, 2)
        self.assertEqual(
            ledger.count_independent_support(
                [
                    {
                        "tehran_session_id": "session-a",
                        "event_cluster_id": "",
                    },
                    {"tehran_session_id": "", "event_cluster_id": "cluster-a"},
                ]
            ),
            type(counts)(bar_rows=2, independent_sessions=1, event_clusters=1),
        )

    def test_ledger_purged_training_rows_enforces_24h_embargo(self):
        ledger = self._new_ledger()
        decision = self._record_decision(ledger, "d-purge")
        ledger.record_settlement(
            decision.decision_id, candidates=settlement_candidates(decision, 0)
        )
        with self.assertRaises(ValueError):
            ledger.query_purged_training_rows(
                decision.target_close_epoch + 1000, embargo_seconds=3600
            )
        boundary_inclusive = (
            decision.target_close_epoch + 86400 + 10
        )
        self.assertEqual(
            [
                row.decision_id
                for row in ledger.query_purged_training_rows(boundary_inclusive)
            ],
            ["d-purge"],
        )
        self.assertEqual(
            ledger.query_purged_training_rows(
                decision.target_close_epoch + 86400
            ),
            (),
        )
        self.assertEqual(
            ledger.query_purged_training_rows(
                boundary_inclusive, horizon_minutes=30
            ),
            (),
        )


    # -- 8. offer intake ---------------------------------------------------
    def _quote(self, event_id: str, **overrides) -> oi.QuoteDelivery:
        base = dict(
            source="S",
            event_id=event_id,
            revision_seq=1,
            delivery_id="del-" + event_id,
            occurred_epoch=1000,
            effective_known_epoch=1000,
            side="BUY",
            price_toman=100.0,
            quantity=5.0,
        )
        base.update(overrides)
        return oi.QuoteDelivery(**base)

    def test_offer_intake_partitions_every_delivery_into_ten_dispositions(self):
        intake = oi.OfferIntake()
        intake.ingest(self._quote("p"))
        intake.ingest(self._quote("p", delivery_id="del-p-retry"))
        intake.ingest(self._quote("sec", market_class="PHYSICAL"))
        intake.ingest(self._quote("cond", conditional=True))
        intake.ingest(self._quote("inv", price_toman=0.0))
        intake.ingest(self._quote("rej", side="HOLD"))
        intake.ingest(self._quote("bal", message_type="BALANCE"))
        intake.ingest(self._quote("exe", message_type="EXECUTION"))
        intake.ingest(self._quote("quar"))
        intake.ingest(self._quote("quar", delivery_id="del-quar-2", price_toman=101.0))
        intake.ingest(
            self._quote(
                "pend", occurred_epoch=5000, effective_known_epoch=5000
            )
        )
        counts = intake.reconcile_counts(2000)
        self.assertEqual(set(counts), set(oi.DISPOSITIONS))
        self.assertEqual(counts["PRIMARY"], 1)
        self.assertEqual(counts["DUPLICATE"], 1)
        self.assertEqual(counts["SECONDARY"], 1)
        self.assertEqual(counts["CONDITIONAL"], 1)
        self.assertEqual(counts["INVALID"], 1)
        self.assertEqual(counts["REJECTED"], 1)
        self.assertEqual(counts["BALANCE"], 1)
        self.assertEqual(counts["EXECUTION"], 1)
        self.assertEqual(counts["QUARANTINE"], 2)
        self.assertEqual(counts["PENDING"], 1)
        self.assertEqual(intake.total_received, sum(counts.values()))
        snapshot = intake.as_of(2000)
        self.assertEqual([offer.event_id for offer in snapshot.offers], ["p"])
        self.assertEqual(
            sum(snapshot.disposition_counts.values()), snapshot.total_received
        )
        with self.assertRaises(oi.IntakeAccountingError):
            oi.validate_disposition_accounting(
                10, {name: 0 for name in oi.DISPOSITIONS}
            )
        with self.assertRaises(oi.IntakeAccountingError):
            oi.validate_disposition_accounting(
                1, {"PRIMARY": 1, "NOT_A_DISPOSITION": 0}
            )

    def test_offer_intake_physical_corroboration_never_pollutes_primary(self):
        intake = oi.OfferIntake(
            corroboration_threshold_bps=25.0,
            corroboration_window_seconds=300,
        )
        intake.ingest(
            self._quote(
                "phys-a",
                market_class="PHYSICAL",
                price_toman=100.0,
                occurred_epoch=900,
                effective_known_epoch=900,
            )
        )
        intake.ingest(
            self._quote(
                "phys-b",
                market_class="PHYSICAL",
                price_toman=110.0,
                occurred_epoch=1000,
                effective_known_epoch=1000,
            )
        )
        intake.ingest(
            self._quote("p1", price_toman=100.0, occurred_epoch=1000)
        )
        intake.ingest(
            self._quote(
                "p2",
                price_toman=105.0,
                occurred_epoch=1100,
                effective_known_epoch=1100,
            )
        )
        snapshot = intake.as_of(2000)
        self.assertEqual(
            [offer.event_id for offer in snapshot.offers], ["p1", "p2"]
        )
        self.assertFalse(snapshot.offers[0].corroborated_physical_move)
        self.assertTrue(snapshot.offers[1].corroborated_physical_move)
        self.assertAlmostEqual(
            snapshot.offers[1].primary_move_bps, 500.0, places=9
        )
        self.assertEqual(snapshot.disposition_counts["SECONDARY"], 2)
        self.assertEqual(snapshot.disposition_counts["PRIMARY"], 2)

        # Quarantined physical delivery must never trigger corroboration.
        bad_intake = oi.OfferIntake(
            corroboration_threshold_bps=25.0,
            corroboration_window_seconds=300,
        )
        bad_intake.ingest(
            self._quote("phys-q1", market_class="PHYSICAL", price_toman=100.0, occurred_epoch=900)
        )
        bad_intake.ingest(
            self._quote("phys-q2", market_class="PHYSICAL", price_toman=110.0, occurred_epoch=1000)
        )
        bad_intake.ingest(
            self._quote(
                "phys-q2",
                delivery_id="del-phys-q2-conflict",
                market_class="PHYSICAL",
                price_toman=90.0,
                occurred_epoch=1000,
            )
        )
        bad_intake.ingest(self._quote("p1", price_toman=100.0, occurred_epoch=1000, effective_known_epoch=1000))
        bad_intake.ingest(self._quote("p2", price_toman=105.0, occurred_epoch=1100, effective_known_epoch=1100))
        bad_snap = bad_intake.as_of(2000)
        self.assertFalse(bad_snap.offers[1].corroborated_physical_move)

    def test_offer_intake_duplicate_and_conflict_are_isolated(self):
        intake = oi.OfferIntake()
        primary = intake.ingest(self._quote("dup"))
        self.assertTrue(primary.primary_candidate)
        duplicate = intake.ingest(
            self._quote("dup", delivery_id="del-dup-retry")
        )
        self.assertTrue(duplicate.duplicate)
        self.assertFalse(duplicate.primary_candidate)
        conflict = intake.ingest(
            self._quote("dup", delivery_id="del-dup-conflict", price_toman=99.0)
        )
        self.assertTrue(conflict.quarantined)
        self.assertEqual(conflict.transport_disposition, "QUARANTINE")
        counts = intake.reconcile_counts(2000)
        self.assertEqual(counts["QUARANTINE"], 2)
        self.assertEqual(counts["DUPLICATE"], 1)
        self.assertEqual(counts["PRIMARY"], 0)
        self.assertEqual(intake.as_of(2000).offers, ())


    def test_offer_intake_out_of_order_late_arrival_keeps_prior_snapshot(self):
        intake = oi.OfferIntake()
        intake.ingest(
            self._quote(
                "late",
                occurred_epoch=1000,
                effective_known_epoch=3000,
            )
        )
        before = intake.as_of(2500)
        self.assertEqual(before.offers, ())
        intake.ingest(
            self._quote(
                "early",
                occurred_epoch=2000,
                effective_known_epoch=2000,
            )
        )
        after = intake.as_of(2500)
        self.assertEqual([offer.event_id for offer in after.offers], ["early"])
        self.assertEqual(before.offers, ())
        full = intake.as_of(3500)
        self.assertEqual(
            [offer.event_id for offer in full.offers], ["late", "early"]
        )
        self.assertEqual(
            [offer.insertion_cursor for offer in full.offers], [1, 2]
        )
        self.assertEqual(full.checkpoint_cursor, 2)

    def test_offer_intake_revision_replay_is_immutable(self):
        intake = oi.OfferIntake()
        intake.ingest(
            self._quote("r", price_toman=100.0, occurred_epoch=100)
        )
        first = intake.as_of(1000)
        self.assertEqual(
            [(offer.revision_seq, offer.price_toman) for offer in first.offers],
            [(1, 100.0)],
        )
        intake.ingest(
            self._quote(
                "r",
                revision_seq=2,
                delivery_id="del-r2",
                price_toman=120.0,
                occurred_epoch=200,
                effective_known_epoch=200,
            )
        )
        second = intake.as_of(1000)
        self.assertEqual(
            [(offer.revision_seq, offer.price_toman) for offer in second.offers],
            [(2, 120.0)],
        )
        self.assertEqual(
            [(offer.revision_seq, offer.price_toman) for offer in first.offers],
            [(1, 100.0)],
        )
        self.assertEqual(
            sorted(
                (offer.source, offer.event_id, offer.revision_seq)
                for offer in second.offers
            ),
            [("S", "r", 2)],
        )

    def test_offer_intake_retry_timing_is_not_a_conflict(self):
        intake = oi.OfferIntake()
        intake.ingest(
            self._quote(
                "same-rev", occurred_epoch=100, effective_known_epoch=100
            )
        )
        outcome = intake.ingest(
            self._quote(
                "same-rev",
                delivery_id="del-same-rev-late-transport",
                occurred_epoch=100,
                effective_known_epoch=120,
                source_sequence=7,
            )
        )
        self.assertFalse(outcome.quarantined)
        self.assertTrue(outcome.duplicate)
        self.assertEqual(intake.reconcile_counts(2000)["QUARANTINE"], 0)
        self.assertEqual(
            [offer.revision_seq for offer in intake.as_of(2000).offers], [1]
        )

    def test_offer_intake_late_conflict_never_rewrites_earlier_snapshot(self):
        intake = oi.OfferIntake()
        intake.ingest(
            self._quote(
                "econ", price_toman=100.0, occurred_epoch=100, effective_known_epoch=100
            )
        )
        snapshot = intake.as_of(102)
        self.assertEqual([offer.event_id for offer in snapshot.offers], ["econ"])
        self.assertEqual(snapshot.disposition_counts["PRIMARY"], 1)
        intake.ingest(
            self._quote(
                "econ",
                delivery_id="del-econ-conflict",
                price_toman=101.0,
                occurred_epoch=100,
                effective_known_epoch=120,
            )
        )
        # The conflict is only knowable at t=120; t=102 must stay PRIMARY.
        self.assertEqual([offer.event_id for offer in intake.as_of(102).offers], ["econ"])
        self.assertEqual(intake.reconcile_counts(102)["PRIMARY"], 1)
        self.assertEqual(intake.as_of(120).offers, ())
        after = intake.as_of(130)
        self.assertEqual(after.offers, ())
        self.assertEqual(after.disposition_counts["QUARANTINE"], 2)
        self.assertEqual(
            sum(after.disposition_counts.values()), after.total_received
        )

    def test_offer_intake_latest_non_primary_revision_supersedes(self):
        intake = oi.OfferIntake()
        intake.ingest(self._quote("rev", price_toman=100.0, occurred_epoch=100))
        self.assertEqual(
            [(offer.revision_seq, offer.price_toman) for offer in intake.as_of(1000).offers],
            [(1, 100.0)],
        )
        intake.ingest(
            self._quote(
                "rev",
                revision_seq=2,
                delivery_id="del-rev-2",
                price_toman=120.0,
                occurred_epoch=200,
                effective_known_epoch=200,
                conditional=True,
            )
        )
        # rev=2 is CONDITIONAL, so rev=1 must be dropped rather than left active.
        self.assertEqual(intake.as_of(1000).offers, ())
        self.assertEqual(intake.as_of(1000).disposition_counts["CONDITIONAL"], 1)

    def test_offer_intake_out_of_order_future_conflict_stays_pending_before_known(self):
        intake = oi.OfferIntake()
        intake.ingest(
            self._quote(
                "ooo",
                delivery_id="del-first-future",
                price_toman=100.0,
                occurred_epoch=100,
                effective_known_epoch=120,
            )
        )
        intake.ingest(
            self._quote(
                "ooo",
                delivery_id="del-second-earlier",
                price_toman=999.0,
                occurred_epoch=100,
                effective_known_epoch=101,
            )
        )
        counts_110 = intake.reconcile_counts(110)
        self.assertEqual(counts_110["PENDING"], 1)
        self.assertEqual(counts_110["QUARANTINE"], 1)
        self.assertEqual(sum(counts_110.values()), 2)
        counts_125 = intake.reconcile_counts(125)
        self.assertEqual(counts_125["QUARANTINE"], 2)
        self.assertEqual(intake.as_of(125).offers, ())

    def _engine_event(
        self, event_id: str, occurred: int, known: int, price: float
    ) -> oe.OfferEngineEvent:
        return oe.OfferEngineEvent(
            occurred_epoch=occurred,
            effective_known_epoch=known,
            source_sequence=hash(event_id) % 997,
            event_id=event_id,
            side="BUY",
            price_toman=price,
            quantity=1.0,
        )

    def test_offer_engines_ignore_future_known_offers(self):
        cutoff = 1000
        events = [
            self._engine_event("known", 900, 900, 100.0),
            self._engine_event("future-known", 900, 2000, 101.0),
            self._engine_event("future-occurred", 1100, 1100, 102.0),
        ]
        engine_a = oe.extract_engine_a_features(events, cutoff_epoch=cutoff)
        engine_b = oe.extract_engine_b_features(events, cutoff_epoch=cutoff)
        self.assertEqual(engine_a.event_count, 1)
        self.assertEqual(engine_a.last_event_id, "known")
        self.assertEqual(engine_b.event_count, 1)

    def test_settlement_future_revision_cannot_change_earlier_snapshot(self):
        candidates = [
            ClosedBarCandidate("ABSHODEH", TARGET, 100.0, TARGET),
            ClosedBarCandidate("ABSHODEH", TARGET, 101.0, TARGET + 900, revision=1),
        ]
        unpinned = evaluate_settlement(
            origin_close_epoch=ORIGIN,
            horizon_minutes=60,
            target_close_epoch=TARGET,
            candidates=candidates,
            open_venues=("ABSHODEH",),
        )
        self.assertEqual(unpinned.settlement_status, "REVISED")
        pinned = evaluate_settlement(
            origin_close_epoch=ORIGIN,
            horizon_minutes=60,
            target_close_epoch=TARGET,
            candidates=candidates,
            open_venues=("ABSHODEH",),
            now_epoch=TARGET + 300,
        )
        self.assertEqual(pinned.settlement_status, "EXACT")
        self.assertFalse(pinned.leg("ABSHODEH").revision)


    # -- 9. dual-reference offer relations --------------------------------
    def _events(self, sequence, *, config=None):
        tracker = orel.OfferRelationTracker(config)
        quotes = [
            orel.OfferRelationQuote(
                occurred_epoch=epoch,
                side=side,
                price_toman=price,
                effective_known_epoch=epoch,
                source_sequence=index,
                event_id=f"e{index}",
            )
            for index, (epoch, side, price) in enumerate(sequence)
        ]
        return tracker, tracker.process_batch(quotes)

    def test_offer_relations_grid_is_complete_121_over_9_pairs(self):
        grid = orel.evaluate_transition_grid(-5, 5, 1.0)
        self.assertEqual(grid.total, 121)
        self.assertEqual(len(grid.pairs), 9)
        self.assertEqual(grid.missing_pairs, ())
        self.assertEqual(grid.unclassified, 0)
        self.assertEqual(
            set(grid.motion_bins), {"ADVANCE", "STATIC", "RETREAT"}
        )
        state_pairs = {
            f"{previous}->{current}"
            for previous in orel.GAP_STATES
            for current in orel.GAP_STATES
        }
        self.assertEqual(set(grid.pairs), state_pairs)
        self.assertEqual(orel.classify_gap_state(-2.0), "OPEN")
        self.assertEqual(orel.classify_gap_state(-1.0), "LOCK")
        self.assertEqual(orel.classify_gap_state(0.0), "LOCK")
        self.assertEqual(orel.classify_gap_state(2.0), "CROSS")
        self.assertEqual(orel.classify_gap_motion(2.0), "ADVANCE")
        self.assertEqual(orel.classify_gap_motion(-2.0), "RETREAT")
        self.assertEqual(orel.classify_gap_motion(1.0), "STATIC")

    def test_offer_relations_four_user_patterns(self):
        _, cross = self._events([(0, "SELL", 100.0), (10, "BUY", 102.0)])
        self.assertEqual(cross[-1].state_current, "CROSS")
        self.assertEqual(cross[-1].trigger_side, "BUY")
        _, lock = self._events(
            [(0, "SELL", 100.0), (10, "BUY", 100.0)]
        )
        self.assertEqual(lock[-1].state_current, "LOCK")
        self.assertTrue(lock[-1].exact_eq)
        _, sell_buy = self._events(
            [
                (0, "SELL", 100.0),
                (10, "BUY", 95.0),
                (20, "BUY", 100.0),
            ]
        )
        self.assertEqual(sell_buy[-1].state_pair, "OPEN->LOCK")
        self.assertEqual(sell_buy[-1].motion, "ADVANCE")
        self.assertEqual(sell_buy[-1].trigger_side, "BUY")
        _, buy_sell = self._events(
            [
                (0, "BUY", 98.0),
                (10, "SELL", 100.0),
                (20, "SELL", 98.0),
            ]
        )
        self.assertEqual(buy_sell[-1].state_pair, "OPEN->LOCK")
        self.assertEqual(buy_sell[-1].motion, "ADVANCE")
        self.assertEqual(buy_sell[-1].trigger_side, "SELL")
        for event in sell_buy + buy_sell:
            self.assertIn(event.trigger_side, ("BUY", "SELL"))
            self.assertIn(event.inferred_driver, orel.INFERRED_DRIVERS)

    def test_offer_relations_own_side_updates_and_expiry_before_reference(self):
        _, events = self._events(
            [
                (0, "BUY", 100.0),
                (10, "BUY", 101.0),
                (20, "SELL", 102.0),
                (30, "SELL", 101.0),
            ]
        )
        self.assertEqual(events[1].reference_availability, "NO_OPPOSITE")
        self.assertIsNone(events[1].state_current)
        self.assertEqual(events[2].reference_availability, "NO_PRIOR_SAME")
        self.assertIsNone(events[2].state_previous)
        self.assertEqual(events[2].state_current, "LOCK")
        self.assertEqual(events[3].reference_availability, "BOTH")
        self.assertEqual(events[3].state_pair, "LOCK->LOCK")
        _, expired = self._events(
            [
                (0, "SELL", 100.0),
                (100, "BUY", 95.0),
                (400, "BUY", 96.0),
            ]
        )
        self.assertEqual(expired[1].reference_availability, "NO_PRIOR_SAME")
        self.assertEqual(expired[2].reference_availability, "NO_OPPOSITE")
        self.assertIsNone(expired[2].state_current)
        self.assertIsNone(expired[2].gap_depth)
        self.assertIsNone(expired[2].causal_age_of_opposing_sec)
        _, hard_expired = self._events(
            [(0, "SELL", 100.0), (301, "BUY", 95.0)]
        )
        self.assertEqual(hard_expired[-1].reference_availability, "NEITHER")
        self.assertIsNone(hard_expired[-1].extrema_pair)


    def test_offer_relations_codex_divergence_retreat_not_masked_by_extrema(self):
        _, events = self._events(
            [(0, "SELL", 110.0), (10, "BUY", 109.0), (20, "BUY", 105.0)]
        )
        final = events[-1]
        self.assertEqual(final.reference_availability, "BOTH")
        self.assertEqual(final.state_pair, "LOCK->OPEN")
        self.assertEqual(final.motion, "RETREAT")
        self.assertEqual(final.extrema_pair, "LOCK->LOCK")
        self.assertEqual(final.extrema_motion, "STATIC")
        self.assertEqual(final.gap_depth, -5.0)
        self.assertEqual(final.observed_extrema_gap, -1.0)
        self.assertNotEqual(final.state_pair, final.extrema_pair)
        self.assertNotEqual(final.motion, final.extrema_motion)

    def test_offer_relations_diagnostics_are_separate_fields(self):
        _, events = self._events(
            [
                (0, "BUY", 100.0),
                (10, "SELL", 99.0),
                (20, "BUY", 100.0),
            ]
        )
        first, second, third = events
        self.assertIsNone(first.actual_spread_change)
        self.assertEqual(second.actual_spread_change, None)
        self.assertGreater(second.inverted_event_share, 0.0)
        self.assertEqual(third.inverted_event_share, 1.0)
        self.assertIsInstance(third.inverted_elapsed_sec, int)
        self.assertEqual(second.causal_age_of_opposing_sec, 10)
        self.assertEqual(third.causal_age_of_opposing_sec, 10)
        self.assertEqual(third.repeat_contact_count_at_level, 1)
        self.assertEqual(third.distinct_opposing_updates, 1)
        self.assertEqual(third.actual_spread_change, 0.0)
        self.assertEqual(second.trigger_side, "SELL")
        self.assertIn(second.inferred_driver, orel.INFERRED_DRIVERS)
        # Expired opposite side stops phantom inverted duration growth.
        _, expired_inv = self._events(
            [(0, "BUY", 100.0), (10, "SELL", 99.0), (5000, "BUY", 95.0)]
        )
        self.assertLessEqual(expired_inv[-1].inverted_elapsed_sec, 300)

    def test_offer_relations_reset_on_explicit_session_and_invalid_price(self):
        tracker, _ = self._events([(0, "SELL", 100.0), (10, "BUY", 99.0)])
        tracker.begin_session("session-a")
        tracker.begin_session("session-b")
        self.assertIsNone(tracker._latest[1])
        self.assertIsNone(tracker._latest[-1])
        invalid = tracker.process(
            orel.OfferRelationQuote(
                occurred_epoch=20,
                side="BUY",
                price_toman=float("nan"),
                effective_known_epoch=20,
            )
        )
        self.assertTrue(invalid.invalid_price)
        self.assertEqual(invalid.reference_availability, "NEITHER")
        self.assertEqual(invalid.inferred_driver, "UNKNOWN")
        self.assertIsNone(tracker._latest[1])


    # -- 10. read-only pattern migration ----------------------------------
    def _make_registry(self, name: str, rows, *, extra: bool = False) -> Path:
        path = self.tmp_path / name
        connection = sqlite3.connect(str(path))
        try:
            columns = (
                "pattern_id TEXT PRIMARY KEY, horizon TEXT, "
                "rule_json TEXT, lifecycle_state TEXT"
            )
            if extra:
                columns += (
                    ", rule_hash TEXT, parent_lineage TEXT, "
                    "availability_date TEXT, level TEXT"
                )
            connection.execute(f"CREATE TABLE pattern_definitions ({columns})")
            names = ["pattern_id", "horizon", "rule_json", "lifecycle_state"]
            if extra:
                names += [
                    "rule_hash",
                    "parent_lineage",
                    "availability_date",
                    "level",
                ]
            placeholders = ", ".join("?" for _ in names)
            for row in rows:
                connection.execute(
                    f"INSERT INTO pattern_definitions ({', '.join(names)}) "
                    f"VALUES ({placeholders})",
                    tuple(row.get(name) for name in names),
                )
            connection.commit()
        finally:
            connection.close()
        return path

    def test_pattern_migration_reconciles_two_read_only_registries(self):
        rule = '{"feature":"x","kind":"feature_threshold"}'
        lab = self._make_registry(
            "lab.sqlite3",
            [
                {
                    "pattern_id": "atomic:60m:shared",
                    "horizon": "60m",
                    "rule_json": rule,
                    "lifecycle_state": "ACTIVE",
                },
                {
                    "pattern_id": "atomic:60m:lab_only",
                    "horizon": "60m",
                    "rule_json": rule,
                    "lifecycle_state": "DECAYING",
                },
                {
                    "pattern_id": "seq:60m:alias",
                    "horizon": "60m",
                    "rule_json": '{"steps":[1,2]}',
                    "lifecycle_state": "CANDIDATE",
                },
                {
                    "pattern_id": "motif:240m:new",
                    "horizon": "240m",
                    "rule_json": '{"motif":"a"}',
                    "lifecycle_state": "NEWLY_MINED",
                },
            ],
        )
        final = self._make_registry(
            "final.sqlite3",
            [
                {
                    "pattern_id": "atomic:60m:shared",
                    "horizon": "60m",
                    "rule_json": rule,
                    "lifecycle_state": "ACTIVE",
                    "level": "ATOMIC",
                },
                {
                    "pattern_id": "atomic:60m:final_only",
                    "horizon": "60m",
                    "rule_json": rule,
                    "lifecycle_state": "ACTIVE",
                    "level": "ATOMIC",
                },
                {
                    "pattern_id": "seq:60m:alias",
                    "horizon": "60m",
                    "rule_json": '{"steps":[2,3]}',
                    "lifecycle_state": "CANDIDATE",
                    "level": "SEQUENCE",
                },
            ],
            extra=True,
        )
        before = hashlib.sha256(lab.read_bytes()).hexdigest()
        report = pm.reconcile_pattern_registries({"lab": lab, "final": final})
        after = hashlib.sha256(lab.read_bytes()).hexdigest()
        self.assertEqual(before, after)
        self.assertFalse(Path(str(lab) + "-wal").exists())
        self.assertEqual(report.orphan_count, 0)
        self.assertEqual(report.union_total, 6)
        self.assertEqual(report.by_horizon["all"], 6)
        self.assertEqual(report.by_horizon["60m"], 5)
        self.assertEqual(report.by_horizon["240m"], 1)
        self.assertEqual(report.by_horizon["30m"], 0)
        self.assertEqual(report.core_horizon_union_total, 6)
        self.assertEqual(report.shared_common, 1)
        lab_unique_60 = [
            key for key in report.unique_per_source["lab"] if key.horizon == "60m"
        ]
        final_unique_60 = [
            key
            for key in report.unique_per_source["final"]
            if key.horizon == "60m"
        ]
        self.assertTrue(lab_unique_60)
        self.assertTrue(final_unique_60)
        self.assertFalse(set(lab_unique_60) & set(final_unique_60))
        self.assertEqual(report.active_extras_count, 1)
        self.assertEqual(report.newly_mined_count, 1)
        self.assertTrue(
            all(entry.numerical_authority is False for entry in report.entries)
        )
        aliases = [
            entry
            for entry in report.entries
            if entry.key.pattern_id == "seq:60m:alias"
        ]
        self.assertEqual(len(aliases), 2)
        self.assertTrue(
            all(
                entry.disposition == "MERGED_ALIAS"
                and entry.rule_family == "gapped-sequence"
                for entry in aliases
            )
        )
        families = {entry.rule_family for entry in report.entries}
        self.assertTrue(families <= set(pm.RULE_FAMILIES))
        self.assertIn("motif", families)


    def test_pattern_migration_forbids_numerical_authority_and_missing_table(self):
        key = pm.PatternMigrationKey("p", "hash", "60m")
        with self.assertRaises(pm.NumericalAuthorityForbidden):
            pm.MigratedPatternEntry(
                key=key,
                sources=("lab",),
                lifecycle_states=("ACTIVE",),
                disposition="ACTIVE_MAPPED",
                rule_family="atomic",
                numerical_authority=True,
            )
        entry = pm.MigratedPatternEntry(
            key=key,
            sources=("lab",),
            lifecycle_states=("ACTIVE",),
            disposition="ACTIVE_MAPPED",
            rule_family="atomic",
        )
        self.assertFalse(entry.numerical_authority)
        with self.assertRaises(FrozenInstanceError):
            entry.numerical_authority = True  # type: ignore[misc]
        empty = self.tmp_path / "empty.sqlite3"
        connection = sqlite3.connect(str(empty))
        try:
            connection.execute("CREATE TABLE unrelated (id INTEGER)")
            connection.commit()
        finally:
            connection.close()
        with self.assertRaises(pm.PatternMigrationError) as missing:
            pm.reconcile_pattern_registries({"empty": empty})
        self.assertEqual(missing.exception.code, "MISSING_TABLE")
        with self.assertRaises(FileNotFoundError):
            pm.reconcile_pattern_registries(
                {"absent": self.tmp_path / "absent.sqlite3"}
            )

    # -- V3.2.1 engineering hardening regressions -------------------------
    def test_relation_to_engine_preserves_ids_and_masks(self):
        tracker = orel.OfferRelationTracker()
        first = tracker.process(
            orel.OfferRelationQuote(
                occurred_epoch=100,
                side="SELL",
                price_toman=1000.0,
                effective_known_epoch=95,
                source_sequence=1,
                event_id="sell-1",
                quantity=3.0,
                submarket="PHYS_TMR",
                paper_kind="PAPER_ODD",
                conditional=True,
            )
        )
        self.assertEqual(first.event_id, "sell-1")
        self.assertEqual(first.effective_known_epoch, 95)
        self.assertEqual(first.source_sequence, 1)
        self.assertEqual(first.quantity, 3.0)
        self.assertEqual(first.submarket, "PHYS_TMR")
        self.assertEqual(first.paper_kind, "PAPER_ODD")
        self.assertTrue(first.conditional)
        second = tracker.process(
            orel.OfferRelationQuote(
                occurred_epoch=110,
                side="BUY",
                price_toman=1002.0,
                effective_known_epoch=108,
                source_sequence=2,
                event_id="buy-2",
                quantity=4.0,
                submarket="PHYS_TMR",
                paper_kind="PAPER_ODD",
                conditional=True,
            )
        )
        self.assertEqual(second.opposite_event_id, "sell-1")
        self.assertIsNone(second.prior_same_event_id)
        third = tracker.process(
            orel.OfferRelationQuote(
                occurred_epoch=120,
                side="BUY",
                price_toman=1001.0,
                effective_known_epoch=118,
                source_sequence=3,
                event_id="buy-3",
                quantity=5.0,
                submarket="PHYS_TMR",
                paper_kind="PAPER_ODD",
                conditional=True,
            )
        )
        self.assertEqual(third.opposite_event_id, "sell-1")
        self.assertEqual(third.prior_same_event_id, "buy-2")
        self.assertIsNotNone(third.gap_previous)
        engine_event = oe._coerce_engine_event(third)
        self.assertEqual(engine_event.event_id, "buy-3")
        self.assertEqual(engine_event.effective_known_epoch, 118)
        self.assertEqual(engine_event.source_sequence, 3)
        self.assertEqual(engine_event.quantity, 5.0)
        self.assertEqual(engine_event.submarket, "PHYS_TMR")
        self.assertEqual(engine_event.paper_kind, "PAPER_ODD")
        self.assertTrue(engine_event.conditional)
        self.assertEqual(engine_event.side, "BUY")
        self.assertIsNotNone(engine_event.gap)
        self.assertIsNotNone(engine_event.gap_previous)
        # Mapping aliases are lossless and never overwrite numeric knowledge.
        mapped = oe._coerce_engine_event(
            {
                "occurred_epoch": 200,
                "reference_availability": "NO_OPPOSING",
                "gap_depth": -3.0,
                "trigger_side": "SELL",
                "effective_known_epoch": 190,
                "conditional": True,
            }
        )
        self.assertEqual(mapped.availability, "NO_OPPOSING")
        self.assertEqual(mapped.gap, -3.0)
        self.assertEqual(mapped.side, "SELL")
        self.assertEqual(mapped.effective_known_epoch, 190)
        self.assertTrue(mapped.conditional)
        invalid = tracker.process(
            orel.OfferRelationQuote(
                occurred_epoch=210,
                side="BUY",
                price_toman=-1.0,
                effective_known_epoch=215,
                source_sequence=9,
                event_id="bad-1",
                conditional=True,
            )
        )
        self.assertTrue(invalid.invalid_price)
        self.assertEqual(invalid.event_id, "bad-1")
        self.assertEqual(invalid.effective_known_epoch, 215)
        self.assertEqual(invalid.source_sequence, 9)
        self.assertTrue(invalid.conditional)



    def test_pattern_migration_reads_real_lineage_table_and_retired_disposition(self):
        rule = '{"feature":"x","kind":"feature_threshold"}'
        lab = self._make_registry(
            "lineage_lab.sqlite3",
            [
                {
                    "pattern_id": "atomic:60m:lineaged",
                    "horizon": "60m",
                    "rule_json": rule,
                    "lifecycle_state": "ACTIVE",
                },
                {
                    "pattern_id": "atomic:60m:dead",
                    "horizon": "60m",
                    "rule_json": rule,
                    "lifecycle_state": "RETIRED",
                },
            ],
        )
        final = self._make_registry(
            "lineage_final.sqlite3",
            [
                {
                    "pattern_id": "atomic:60m:dead",
                    "horizon": "60m",
                    "rule_json": rule,
                    "lifecycle_state": "RETIRED",
                }
            ],
        )
        connection = sqlite3.connect(str(lab))
        try:
            connection.execute(
                "CREATE TABLE pattern_lineage ("
                "child_pattern_id TEXT, parent_pattern_id TEXT, relation_type TEXT, role TEXT)"
            )
            connection.execute(
                "INSERT INTO pattern_lineage VALUES "
                "('atomic:60m:lineaged', 'atomic:60m:parent', 'MOTIF_STEP', NULL)"
            )
            connection.commit()
        finally:
            connection.close()
        report = pm.reconcile_pattern_registries({"lab": lab, "final": final})
        lineaged = [
            entry
            for entry in report.entries
            if entry.key.pattern_id == "atomic:60m:lineaged"
        ]
        self.assertEqual(len(lineaged), 1)
        self.assertEqual(
            lineaged[0].key.parent_lineage, "MOTIF_STEP:atomic:60m:parent"
        )
        self.assertEqual(report.shared_common, 1)
        dead = [
            entry
            for entry in report.entries
            if entry.key.pattern_id == "atomic:60m:dead"
        ]
        self.assertEqual(len(dead), 1)
        self.assertEqual(dead[0].sources, ("final", "lab"))
        self.assertEqual(
            dead[0].disposition, pm.DISPOSITION_RETIRED_WITH_AUDIT_TRAIL
        )
        self.assertEqual(report.economic_union_total, 2)

    def test_h0_pattern_usdt_news_overlap(self):
        cycle = make_cycle()
        decision = make_decision()
        model = bl.HeratBaselineH0()
        components = {
            "pattern_usdt": bl.HeratComponent(4.0, 2.0, True, True),
            "news": bl.HeratComponent(1.0, 1.0, True, True),
        }
        pattern_news = model.predict(
            cycle,
            decision,
            components,
            exclude_components=frozenset({"ta"}),
        )
        self.assertEqual(
            pattern_news.telemetry["fusion_mode"], bl.FUSION_SHARED_USDT_TRIMMED
        )
        self.assertEqual(
            pattern_news.telemetry["shared_usdt_branches"],
            ("pattern_usdt", "news"),
        )
        single = model.predict(
            cycle,
            decision,
            components,
            exclude_components=frozenset({"ta", "news"}),
        )
        self.assertEqual(single.telemetry["fusion_mode"], bl.FUSION_SINGLE_BRANCH)
        self.assertEqual(single.telemetry["shared_usdt_branches"], ("pattern_usdt",))
        ta_news = model.predict(
            cycle,
            decision,
            {
                "ta": bl.HeratComponent(5.0, 3.0, True, True),
                "news": bl.HeratComponent(1.0, 1.0, True, True),
            },
            exclude_components=frozenset({"pattern_usdt"}),
        )
        self.assertEqual(ta_news.telemetry["fusion_mode"], bl.FUSION_SHARED_USDT_TRIMMED)


if __name__ == "__main__":
    unittest.main()

