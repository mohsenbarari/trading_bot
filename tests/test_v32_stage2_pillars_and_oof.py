"""Stage 2 tests for POD V3.2 (offer engines A/B, pillars, OOF combiner).

Every fixture is synthetic and in-memory.  The suite never reads or writes a
live ``/srv`` store, never imports an incumbent module, never calls a network
provider, never trains a model and never touches a feature flag.
"""

from __future__ import annotations

from datetime import datetime
import json
from pathlib import Path
import math
import unittest

from core.market_intelligence.pod_v32 import offer_engines as oe
from core.market_intelligence.pod_v32 import oof_combiner as oc
from core.market_intelligence.pod_v32 import pillars_abshodeh as pa
from core.market_intelligence.pod_v32 import pillars_herat as ph
from core.market_intelligence.pod_v32 import pillars_xau as px
from core.market_intelligence.pod_v32.clock_calendar import TEHRAN_TZ
from core.market_intelligence.pod_v32.contracts import (
    ContractViolation,
    CycleSnapshot,
    DecisionSpec,
    validate_message_for_decision,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
SCHEMA_PATH = (
    REPO_ROOT
    / "docs"
    / "architecture"
    / "POD_V32_REV3_OFFER_SCHEMA_PROPOSAL_20261213.json"
)

ORIGIN = int(datetime(2026, 12, 15, 10, 0, tzinfo=TEHRAN_TZ).timestamp())  # Tue
TARGET = ORIGIN + 3600
DEADLINE = ORIGIN + 300
CUTOFF = ORIGIN - 600
EMBARGO = 86400


def make_cycle(cycle_id: str = "cycle-s2", cutoff: int = CUTOFF) -> CycleSnapshot:
    return CycleSnapshot.build(
        cycle_id,
        {"xau": "rev-x1", "herat": "rev-h1", "bubble": "rev-b1"},
        clock_basis="closed_bar",
        calendar_version="v32-native-1",
        information_cutoff_epoch=cutoff,
    )


def make_decision(
    decision_id: str = "dec-s2", cycle_id: str = "cycle-s2"
) -> DecisionSpec:
    return DecisionSpec(
        decision_id=decision_id,
        cycle_id=cycle_id,
        horizon_minutes=60,
        origin_close_epoch=ORIGIN,
        target_close_epoch=TARGET,
        decision_deadline_epoch=DEADLINE,
    )


def make_events(count: int, *, end_epoch: int = ORIGIN, spacing: int = 2):
    events = []
    for index in range(count):
        epoch = end_epoch - (count - 1 - index) * spacing
        events.append(
            oe.OfferEngineEvent(
                occurred_epoch=epoch,
                effective_known_epoch=epoch,
                source_sequence=index,
                event_id=f"e{index}",
                side="SELL" if index % 3 == 0 else "BUY",
                price_toman=1000.0 + (index % 7),
                quantity=1.0 + (index % 5),
                submarket="TOMMORROW" if index % 2 else "SPOT",
                paper_kind="PAPER_NORMAL",
                gap=float(index % 3) - 1.0,
                gap_previous=float((index - 1) % 3) - 1.0,
                state_current=("OPEN", "LOCK", "CROSS")[index % 3],
                state_previous=("LOCK", "CROSS", "OPEN")[index % 3],
                motion=("ADVANCE", "STATIC", "RETREAT")[index % 3],
                exact_eq=index % 5 == 0,
                availability="BOTH" if index % 2 else "NO_OPPOSING",
                repeat_contact_count_at_level=index % 4,
                distinct_opposing_updates=index % 6,
                causal_age_of_opposing_sec=index % 40,
                inverted_event_share=(index % 10) / 10.0,
                observed_extrema_gap=float(index % 5),
                actual_spread_change=float(index % 3) - 1.0,
            )
        )
    return events


def make_xau_bars(count: int = 60):
    bars = []
    for index in range(count):
        close = 2000.0 + index * 1.5 + math.sin(index)
        bars.append(
            px.XauBar(
                ORIGIN - (count - 1 - index) * 900,
                close - 1.0,
                close + 2.0,
                close - 2.0,
                close,
                900,
            )
        )
    return bars


def make_herat_bars(count: int = 40):
    bars = []
    for index in range(count):
        close = 290000.0 + index * 12.0
        bars.append(
            ph.HeratBar(
                ORIGIN - (count - 1 - index) * 300,
                close - 10.0,
                close + 100.0,
                close - 100.0,
                close,
                300,
            )
        )
    return bars


def make_abshodeh_bars(count: int = 30):
    bars = []
    for index in range(count):
        close = 100000.0 + index * 10.0
        bars.append(
            pa.AbshodehBar(
                ORIGIN - (count - 1 - index) * 900,
                ORIGIN - (count - 1 - index) * 900 + 30,
                close - 5.0,
                close + 5.0,
                close - 5.0,
                close,
                900,
            )
        )
    return bars


def make_training_rows(names, *, base=10.0, epochs=(500000, 600000)):
    return [
        oc.SpecialistTrainingRow(
            epochs[0], epochs[0] + 100, base, 16.0, {name: 6.0 for name in names}
        ),
        oc.SpecialistTrainingRow(
            epochs[1], epochs[1] + 100, base, 4.0, {name: -6.0 for name in names}
        ),
    ]


class V32Stage2PillarsAndOOFTests(unittest.TestCase):
    maxDiff = None

    # -- Schema parity ----------------------------------------------------

    def test_engine_a_matches_proposal_exactly(self):
        proposal = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
        expected = proposal["engine_a"]["ordered_columns"]
        self.assertEqual(len(expected), 158)
        self.assertEqual(list(oe.ENGINE_A_COLUMNS), expected)
        self.assertEqual(len(set(oe.ENGINE_A_COLUMNS)), 158)
        self.assertEqual(oe.ENGINE_A_SHAPE, (158,))
        blocks = proposal["engine_a"]["column_blocks_zero_based_half_open"]
        self.assertEqual(
            {name: tuple(bounds) for name, bounds in oe.ENGINE_A_BLOCK_SLICES.items()},
            {name: tuple(bounds) for name, bounds in blocks.items()},
        )
        self.assertEqual(oe.ENGINE_A_BLOCK_SLICES["base"], (0, 84))
        self.assertEqual(oe.ENGINE_A_BLOCK_SLICES["relational"], (84, 115))
        self.assertEqual(oe.ENGINE_A_BLOCK_SLICES["cross"], (115, 127))
        self.assertEqual(oe.ENGINE_A_BLOCK_SLICES["spread"], (127, 131))
        self.assertEqual(oe.ENGINE_A_BLOCK_SLICES["locks"], (131, 143))
        self.assertEqual(oe.ENGINE_A_BLOCK_SLICES["approach"], (143, 156))
        self.assertEqual(oe.ENGINE_A_BLOCK_SLICES["interactions"], (156, 158))

    def test_offer_feature_manifest_complete(self):
        proposal = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
        self.assertEqual(len(oe.OFFER_FEATURE_MANIFEST), 158)
        for index, entry in enumerate(oe.OFFER_FEATURE_MANIFEST):
            self.assertEqual(entry.index, index)
            self.assertEqual(entry.name, oe.ENGINE_A_COLUMNS[index])
            self.assertIn(entry.block, oe.ENGINE_A_BLOCK_SLICES)
            self.assertTrue(entry.unit)
            self.assertTrue(math.isfinite(entry.missing_fill))
            self.assertEqual(len(entry.clip_bounds), 2)
            self.assertLess(entry.clip_bounds[0], entry.clip_bounds[1])
        diagnostics = set(proposal["events"]["extra_diagnostics"])
        self.assertEqual(diagnostics, set(oe.ENGINE_A_DIAGNOSTIC_NAMES))
        self.assertFalse(diagnostics & set(oe.ENGINE_A_COLUMNS))

    def test_engine_b_schema_matches_proposal(self):
        proposal = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
        engine_b = proposal["engine_b"]
        self.assertEqual(list(oe.ENGINE_B_CHANNELS), engine_b["ordered_channels"])
        self.assertEqual(
            oe.ENGINE_B_RESERVED_ZERO_INDICES,
            tuple(engine_b["reserved_zero_indices"]),
        )
        self.assertEqual(oe.ENGINE_B_RESERVED_ZERO_INDICES, (2, 4, 5))
        self.assertEqual(oe.ENGINE_B_CHANNELS[2], "reserved_zero_02")
        self.assertEqual(oe.ENGINE_B_CHANNELS[4], "reserved_zero_04")
        self.assertEqual(oe.ENGINE_B_CHANNELS[5], "reserved_zero_05")
        self.assertEqual(
            list(oe.MASK_NAMES), engine_b["masks_outside_model_column_count"]
        )
        self.assertEqual(
            list(oe.SKIPPED_BURST_FIELDS), engine_b["separate_skipped_summary"]
        )
        self.assertEqual(oe.ENGINE_B_SHAPE, (128, 26))
        self.assertEqual(oe.ENGINE_B_SUBSLICES["microstructure_flags"], (10, 18))
        self.assertEqual(oe.ENGINE_B_SUBSLICES["relation_state"], (18, 26))

    def test_legacy_18ch_mapping(self):
        self.assertEqual(len(oe.LEGACY_18CH_CHANNELS), 18)
        self.assertEqual(len(oe.LEGACY_18CH_MAPPING), 26)
        for index in range(18):
            name, block = oe.LEGACY_18CH_MAPPING[index]
            self.assertEqual(name, oe.ENGINE_B_CHANNELS[index])
            self.assertEqual(block, "legacy_18ch")
        for index in range(18, 26):
            name, block = oe.LEGACY_18CH_MAPPING[index]
            self.assertEqual(name, oe.ENGINE_B_CHANNELS[index])
            self.assertEqual(block, "extension_18_26")
        matrix = oe.extract_engine_b_features(
            make_events(150), cutoff_epoch=ORIGIN
        ).matrix
        projected = oe.project_legacy_18ch(matrix)
        self.assertEqual(len(projected), 128)
        self.assertEqual(len(projected[0]), 18)

    def test_pure_mode_clean_guard(self):
        oe.assert_pure_mode_clean(oe.ENGINE_A_COLUMNS)
        oe.assert_pure_mode_clean(oe.ENGINE_B_CHANNELS)
        for token in ("ret_par", "ret_bub", "future_label"):
            with self.assertRaises(ValueError):
                oe.assert_pure_mode_clean(("safe_name", token))
        import ast

        tree = ast.parse("payload = {'ret_par': 1.0}")
        with self.assertRaises(ValueError):
            oe.assert_pure_mode_clean(tree)
        oe.assert_pure_mode_clean(ast.parse("payload = {'safe': 1.0}"))

    # -- Engine A / Engine B behaviour -------------------------------------

    def test_engine_a_extraction_shape_and_diagnostics(self):
        events = make_events(120)
        output = oe.extract_engine_a_features(events, cutoff_epoch=ORIGIN)
        self.assertEqual(len(output.values), 158)
        self.assertEqual(output.event_count, 120)
        self.assertTrue(all(math.isfinite(value) for value in output.values))
        self.assertTrue(set(oe.ENGINE_A_DIAGNOSTIC_NAMES) <= set(output.diagnostics))
        self.assertFalse(set(output.diagnostics) & set(oe.ENGINE_A_COLUMNS))
        for block, (start, stop) in oe.ENGINE_A_BLOCK_SLICES.items():
            self.assertEqual(len(output.features.block(block)), stop - start)
        with self.assertRaises(ValueError):
            oe.extract_engine_a_features(
                events,
                cutoff_epoch=ORIGIN,
                extra_diagnostics={"ret_bub": 1.0},
            )
        tolerant = oe.extract_engine_a_features(
            events,
            cutoff_epoch=ORIGIN,
            pure_mode=False,
            extra_diagnostics={"ret_bub": 1.0},
        )
        self.assertIn("ret_bub", tolerant.diagnostics)
        self.assertEqual(len(tolerant.values), 158)
        self.assertNotIn("ret_bub", oe.ENGINE_A_COLUMNS)

    def test_engine_a_respects_cutoff(self):
        events = make_events(100)
        future = oe.OfferEngineEvent(
            occurred_epoch=ORIGIN + 1,
            effective_known_epoch=ORIGIN + 1,
            source_sequence=999,
            event_id="future",
            side="BUY",
            price_toman=1.0,
        )
        baseline = oe.extract_engine_a_features(events, cutoff_epoch=ORIGIN)
        poisoned = oe.extract_engine_a_features(
            list(events) + [future], cutoff_epoch=ORIGIN
        )
        self.assertEqual(baseline.event_count, poisoned.event_count)
        self.assertEqual(baseline.values, poisoned.values)
        self.assertNotEqual(poisoned.last_event_id, "future")

    def test_engine_b_online_before_truncation_and_alignment(self):
        events = make_events(200)
        output = oe.extract_engine_b_features(events, cutoff_epoch=ORIGIN)
        self.assertEqual(output.event_count, 200)
        self.assertEqual(len(output.processed_event_ids), 200)
        self.assertEqual(oe.ENGINE_B_SHAPE, (128, 26))
        self.assertEqual(len(output.matrix), 128)
        self.assertEqual(len(output.matrix[0]), 26)
        self.assertEqual(output.selected_event_ids[-128:], output.processed_event_ids[-128:])
        self.assertEqual(len(output.selected_event_ids), 128)
        self.assertEqual(output.selected_event_ids[0], "e72")
        short = oe.extract_engine_b_features(make_events(100), cutoff_epoch=ORIGIN)
        self.assertEqual(short.selected_event_ids[0], "")
        self.assertEqual(short.selected_event_ids[-1], "e99")
        for name in oe.MASK_NAMES:
            self.assertEqual(len(output.masks[name]), 128)
        selected_count = sum(1 for event_id in output.selected_event_ids if event_id)
        self.assertEqual(selected_count, 128)
        self.assertEqual(
            sum(1 for flag in output.masks["valid_token"] if flag), selected_count
        )
        for row, event_id in zip(output.matrix, output.selected_event_ids):
            if not event_id:
                self.assertEqual(row, (0.0,) * 26)

    # -- Pillars -----------------------------------------------------------

    def _herat_contributions(self, time_mode: str = "scale_only"):
        technical = ph.HeratTechnicalPillar().evaluate(
            cutoff_epoch=ORIGIN, bars=make_herat_bars()
        )
        patterns = ph.HeratPatternsPillar().evaluate(
            cutoff_epoch=ORIGIN,
            flow_events=[
                ph.HeratFlowEvent(ORIGIN - 60, "BUY", 5.0, 290000.0, "f1"),
                ph.HeratFlowEvent(ORIGIN - 30, "BUY", 3.0, 290010.0, "f2"),
            ],
            carry_quotes=[
                ph.HeratCarryQuote(ORIGIN - 60, 290000.0, 290200.0, 291000.0, "c1")
            ],
            usdt_quotes=[
                ph.HeratUsdtQuote(ORIGIN - 200, 50000.0),
                ph.HeratUsdtQuote(ORIGIN - 10, 50050.0),
            ],
        )
        news = ph.HeratNewsPillar().evaluate(
            cutoff_epoch=ORIGIN,
            news_items=[
                ph.HeratNewsItem(
                    "n1",
                    ORIGIN - 120,
                    ORIGIN - 100,
                    18.0,
                    0.8,
                    ("USDT_IMPULSE",),
                )
            ],
            tape_responses=[
                ph.HeratTapeResponse(
                    ORIGIN - 20, "HERAT_DIRECT", 6.0, ("USDT_IMPULSE",)
                ),
                ph.HeratTapeResponse(
                    ORIGIN - 30, "USDT_IRT", 8.0, ("USDT_IMPULSE",)
                ),
            ],
        )
        time_pillar = ph.HeratTimePillar().evaluate(
            origin_epoch=ORIGIN,
            time_mode=time_mode,
            oof_standardized_errors=[1.8, 2.1, 1.2],
            base_sigma_bps=12.0,
            time_of_day_bias_bps=3.0,
        )
        return {
            technical.pillar_id: technical,
            patterns.pillar_id: patterns,
            news.pillar_id: news,
            time_pillar.pillar_id: time_pillar,
        }

    def _abshodeh_contributions(self, time_mode: str = "scale_only"):
        engine_a, engine_b = (
            oe.extract_engine_a_features(make_events(180), cutoff_epoch=ORIGIN),
            oe.extract_engine_b_features(make_events(180), cutoff_epoch=ORIGIN),
        )
        technical = pa.AbshodehTechnicalPillar().evaluate(
            cutoff_epoch=ORIGIN,
            bars=make_abshodeh_bars(),
            levels=[
                pa.SrLevel(
                    "L1",
                    100050.0,
                    touch_count=3,
                    strength=0.8,
                    age_sec=1200,
                    normalized_distance=0.02,
                    rejection_count=2,
                    sr_states=("SUPPORT_HOLD", "RESISTANCE_TEST"),
                )
            ],
        )
        patterns = pa.AbshodehPatternsPillar().evaluate(
            engine_a=engine_a,
            engine_b=engine_b,
            matched_origin_ids=("o1",),
            pattern_delta_bps=2.0,
        )
        news = pa.AbshodehNewsPillar().evaluate(
            cutoff_epoch=ORIGIN,
            news_items=[
                pa.AbshodehNewsItem(
                    "auction",
                    "IR_GOLD_COIN_AUCTION",
                    ORIGIN - 50,
                    ORIGIN - 40,
                    12.0,
                    0.9,
                    ("AUCTION",),
                )
            ],
        )
        time_pillar = pa.AbshodehTimePillar().evaluate(
            origin_epoch=ORIGIN,
            time_mode=time_mode,
            oof_standardized_errors=[2.0, 1.5],
            base_sigma_bps=14.0,
            time_of_day_bias_bps=2.0,
            bubble_regime="RICH",
        )
        return {
            technical.pillar_id: technical,
            patterns.pillar_id: patterns,
            news.pillar_id: news,
            time_pillar.pillar_id: time_pillar,
        }

    def test_pillar_contribution_converts_to_valid_pod_message(self):
        contribution = px.XauTechnicalPillar().evaluate(
            cutoff_epoch=ORIGIN, bars=make_xau_bars()
        )
        cycle = make_cycle()
        decision = make_decision()
        message = contribution.to_pod_message(
            cycle,
            decision,
            source="XAU",
            variant="pillar",
            model_version="pillar-1",
        )
        self.assertFalse(message.predicts_abshodeh_return)
        self.assertEqual(message.target, "xau_ret")
        self.assertEqual(message.output_kind, "RESIDUAL_SHIFT")
        record = validate_message_for_decision(
            message, decision, cycle, consumed_epoch=ORIGIN + 10
        )
        self.assertIn("center", record.consumed_capabilities)

    def test_all_pillars_target_and_no_abshodeh_return(self):
        technical = px.XauTechnicalPillar().evaluate(
            cutoff_epoch=ORIGIN, bars=make_xau_bars()
        )
        news = px.XauNewsPillar().evaluate(
            cutoff_epoch=ORIGIN,
            macro_events=[
                px.XauNewsItem("cpi", "CALENDAR", ORIGIN - 100, ORIGIN - 90, 20.0, 0.8, ("CPI",))
            ],
            news_items=[
                px.XauNewsItem("n1", "NEWS", ORIGIN - 80, ORIGIN - 70, 15.0, 0.5, ("CPI",))
            ],
        )
        expected = {
            technical.pillar_id: "xau_ret",
            news.pillar_id: "xau_ret",
        }
        contributions = [technical, news]
        contributions.extend(self._herat_contributions().values())
        contributions.extend(self._abshodeh_contributions().values())
        expected.update(
            {item.pillar_id: "herat_ret" for item in self._herat_contributions().values()}
        )
        expected.update(
            {
                item.pillar_id: "bubble_delta"
                for item in self._abshodeh_contributions().values()
            }
        )
        self.assertEqual(len(contributions), 10)
        for contribution in contributions:
            self.assertEqual(contribution.target, expected[contribution.pillar_id])
            self.assertFalse(contribution.predicts_abshodeh_return)
            self.assertTrue(math.isfinite(contribution.delta_bps))
            self.assertGreaterEqual(contribution.sigma_bps, 0.0)
            if contribution.is_time_pillar:
                self.assertFalse(contribution.participates_in_directional_vote)
            else:
                self.assertTrue(contribution.participates_in_directional_vote)

    def test_abshodeh_technical_publication_gating_and_missing(self):
        bars = make_abshodeh_bars()
        stale_publish = pa.AbshodehBar(
            ORIGIN - 100,
            ORIGIN + 500,
            100000.0,
            100010.0,
            99990.0,
            100005.0,
            900,
        )
        output = pa.AbshodehTechnicalPillar().evaluate(
            cutoff_epoch=ORIGIN, bars=list(bars) + [stale_publish]
        )
        self.assertEqual(output.meta["missing"], "UNKNOWN")
        self.assertTrue(output.meta["sr_states"] == ())
        for evidence in output.evidence_ids:
            self.assertNotIn(f":{ORIGIN + 500}", evidence)
        with_levels = pa.AbshodehTechnicalPillar().evaluate(
            cutoff_epoch=ORIGIN,
            bars=bars,
            levels=[
                pa.SrLevel(
                    "L1",
                    100000.0,
                    touch_count=2,
                    strength=0.5,
                    sr_states=("SUPPORT_HOLD", "BREAKOUT_CONFIRMED"),
                )
            ],
        )
        self.assertEqual(with_levels.meta["missing"], "NONE")
        self.assertEqual(
            with_levels.meta["sr_states"],
            ("BREAKOUT_CONFIRMED", "SUPPORT_HOLD"),
        )

    def test_abshodeh_change_point_alone_rejected(self):
        with self.assertRaises(ContractViolation) as caught:
            pa.SrLevel(
                "L2",
                100000.0,
                change_point_detected=True,
                structural_break_confirmed=True,
            )
        self.assertEqual(
            caught.exception.code, "STRUCTURAL_BREAK_REQUIRES_CONFIRMATION"
        )
        confirmed = pa.SrLevel(
            "L3",
            100000.0,
            breakout_confirmed=True,
            change_point_detected=True,
            structural_break_confirmed=True,
            sr_states=("STRUCTURAL_BREAK",),
        )
        self.assertTrue(confirmed.structural_break_confirmed)

    def test_abshodeh_technical_rejects_total_target(self):
        with self.assertRaises(ContractViolation):
            px.PillarContribution(
                pillar_id="x",
                target="abshodeh_total",
                delta_bps=1.0,
                sigma_bps=1.0,
            )
        with self.assertRaises(ContractViolation):
            px.PillarContribution(
                pillar_id="x",
                target="bubble_delta",
                delta_bps=1.0,
                sigma_bps=1.0,
                predicts_abshodeh_return=True,
            )

    def test_abshodeh_news_pre_fx_truncation_preserved(self):
        items = [
            pa.AbshodehNewsItem(
                f"fx{i}", "FX", ORIGIN - 100, ORIGIN - 90, 10.0, 0.5, weight=weight
            )
            for i, weight in enumerate((0.1, 0.2, 0.3, 0.4, 0.9), start=1)
        ]
        items.append(
            pa.AbshodehNewsItem(
                "auction",
                "IR_GOLD_COIN_AUCTION",
                ORIGIN - 50,
                ORIGIN - 40,
                12.0,
                0.9,
                ("AUCTION",),
                weight=0.0,
            )
        )
        output = pa.AbshodehNewsPillar().evaluate(
            cutoff_epoch=ORIGIN, news_items=items
        )
        self.assertTrue(output.meta["pre_fx_routed"])
        self.assertIn("IR_GOLD_COIN_AUCTION", output.meta["routed_categories"])
        self.assertEqual(
            set(output.meta["selected_fx_ids"]), {"fx2", "fx3", "fx4", "fx5"}
        )
        self.assertEqual(output.meta["truncated_fx_ids"], ("fx1",))
        self.assertIn("abshodeh_news:auction", output.evidence_ids)
        self.assertNotIn("abshodeh_news:fx1", output.evidence_ids)

    def test_abshodeh_news_single_widening_and_gate(self):
        single = pa.AbshodehNewsPillar().evaluate(
            cutoff_epoch=ORIGIN,
            news_items=[
                pa.AbshodehNewsItem(
                    "dup", "DOMESTIC_BULLION", ORIGIN - 50, ORIGIN - 40, 10.0, 1.0, ("C1",)
                )
            ],
        )
        doubled = pa.AbshodehNewsPillar().evaluate(
            cutoff_epoch=ORIGIN,
            news_items=[
                pa.AbshodehNewsItem(
                    "dup", "DOMESTIC_BULLION", ORIGIN - 50, ORIGIN - 40, 10.0, 1.0, ("C1",)
                ),
                pa.AbshodehNewsItem(
                    "dup_calendar",
                    "DOMESTIC_BULLION",
                    ORIGIN - 50,
                    ORIGIN - 40,
                    10.0,
                    1.0,
                    ("C1",),
                ),
            ],
        )
        self.assertAlmostEqual(single.delta_bps, doubled.delta_bps)
        self.assertGreaterEqual(doubled.sigma_bps, single.sigma_bps)
        self.assertIn("C1", doubled.meta["joined_causes"])
        blocked = pa.AbshodehNewsPillar().evaluate(
            cutoff_epoch=ORIGIN,
            news_items=[
                pa.AbshodehNewsItem(
                    "rumor", "DOMESTIC_BULLION", ORIGIN - 50, ORIGIN - 40, 30.0, 1.0, ("C2",), "RUMOR"
                ),
                pa.AbshodehNewsItem(
                    "denied", "GUILD_UNION", ORIGIN - 40, ORIGIN - 30, 25.0, 1.0, (), denied=True
                ),
            ],
        )
        self.assertEqual(blocked.delta_bps, 0.0)

    def test_time_pillars_cannot_vote(self):
        for contribution in (
            ph.HeratTimePillar().evaluate(origin_epoch=ORIGIN),
            pa.AbshodehTimePillar().evaluate(origin_epoch=ORIGIN),
        ):
            self.assertFalse(contribution.participates_in_directional_vote)
            self.assertTrue(contribution.is_time_pillar)
        with self.assertRaises(ContractViolation) as caught:
            px.PillarContribution(
                pillar_id="time",
                target="herat_ret",
                delta_bps=1.0,
                sigma_bps=1.0,
                is_time_pillar=True,
                participates_in_directional_vote=True,
            )
        self.assertEqual(caught.exception.code, "TIME_PILLAR_CANNOT_VOTE")
        with self.assertRaises(ContractViolation):
            oc.SpecialistSpec(
                name="time_spec",
                is_time=True,
                participates_in_directional_vote=True,
            )

    def test_time_pillar_scale_only_preserves_p50(self):
        herat_none = ph.HeratTimePillar().evaluate(
            origin_epoch=ORIGIN,
            time_mode="none",
            oof_standardized_errors=[1.8, 2.1, 1.2],
            base_sigma_bps=12.0,
            time_of_day_bias_bps=3.0,
        )
        herat_scale = ph.HeratTimePillar().evaluate(
            origin_epoch=ORIGIN,
            time_mode="scale_only",
            oof_standardized_errors=[1.8, 2.1, 1.2],
            base_sigma_bps=12.0,
            time_of_day_bias_bps=3.0,
        )
        self.assertEqual(herat_scale.delta_bps, herat_none.delta_bps)
        self.assertEqual(herat_scale.delta_bps, 0.0)
        self.assertGreater(herat_scale.sigma_bps, herat_none.sigma_bps)
        abshodeh_none = pa.AbshodehTimePillar().evaluate(
            origin_epoch=ORIGIN,
            time_mode="none",
            oof_standardized_errors=[2.0, 1.5],
            base_sigma_bps=14.0,
            time_of_day_bias_bps=2.0,
            bubble_regime="RICH",
        )
        abshodeh_scale = pa.AbshodehTimePillar().evaluate(
            origin_epoch=ORIGIN,
            time_mode="scale_only",
            oof_standardized_errors=[2.0, 1.5],
            base_sigma_bps=14.0,
            time_of_day_bias_bps=2.0,
            bubble_regime="RICH",
        )
        self.assertEqual(abshodeh_scale.delta_bps, abshodeh_none.delta_bps)
        self.assertEqual(abshodeh_scale.delta_bps, 0.0)
        self.assertGreater(abshodeh_scale.sigma_bps, abshodeh_none.sigma_bps)

    def test_time_pillar_center_only_preserves_sigma_and_shock_freezes(self):
        for pillar, kwargs in (
            (ph.HeratTimePillar(), {}),
            (pa.AbshodehTimePillar(), {"bubble_regime": "RICH"}),
        ):
            none = pillar.evaluate(
                origin_epoch=ORIGIN,
                time_mode="none",
                base_sigma_bps=12.0,
                time_of_day_bias_bps=4.0,
                **kwargs,
            )
            center = pillar.evaluate(
                origin_epoch=ORIGIN,
                time_mode="center_only",
                base_sigma_bps=12.0,
                time_of_day_bias_bps=4.0,
                **kwargs,
            )
            self.assertEqual(center.sigma_bps, none.sigma_bps)
            self.assertNotEqual(center.delta_bps, 0.0)
            shocked = pillar.evaluate(
                origin_epoch=ORIGIN,
                time_mode="both",
                oof_standardized_errors=[3.0],
                base_sigma_bps=12.0,
                time_of_day_bias_bps=4.0,
                active_shock=True,
                **kwargs,
            )
            self.assertEqual(shocked.delta_bps, 0.0)
            self.assertGreaterEqual(shocked.sigma_bps, 12.0)

    def test_time_pillar_locked_and_reopen_floors_never_shrink(self):
        for pillar, kwargs in (
            (ph.HeratTimePillar(), {}),
            (pa.AbshodehTimePillar(), {}),
        ):
            contribution = pillar.evaluate(
                origin_epoch=ORIGIN,
                time_mode="scale_only",
                oof_standardized_errors=[0.2],
                base_sigma_bps=10.0,
                locked_floor_sigma_bps=25.0,
                reopen_gap_sigma_bps=31.0,
                shield_sigma_bps=36.0,
                **kwargs,
            )
            self.assertEqual(contribution.sigma_bps, 36.0)
            self.assertGreaterEqual(contribution.sigma_bps, 10.0)

    def test_herat_bundle_branch_removals_and_deletion(self):
        contributions = list(self._herat_contributions().values())
        bundle = ph.evaluate_herat_pillars(
            contributions,
            h0_components={
                "ta": (5.0, 12.0),
                "pattern_usdt": (3.0, 10.0),
                "news": (2.0, 9.0),
            },
        )
        self.assertEqual(len(bundle.contributions), 4)
        self.assertEqual(bundle.time_pillar_votes, 0)
        self.assertEqual(set(bundle.branch_removals), set(ph.HERAT_BRANCH_TO_PILLAR))
        self.assertTrue(
            all(math.isfinite(value) for value in bundle.branch_removals.values())
        )
        removed = ph.evaluate_herat_pillars(
            contributions,
            remove_branches=("ta",),
            deletion_mode=px.DELETE_FAMILY_AND_DESCENDANTS,
        )
        self.assertFalse(removed.contribution("herat_technical").available)
        self.assertEqual(removed.contribution("herat_technical").evidence_ids, ())
        disabled = ph.evaluate_herat_pillars(
            contributions,
            remove_branches=("ta",),
            deletion_mode=px.DISABLE_FINAL_RESIDUAL_ONLY,
        )
        self.assertTrue(disabled.contribution("herat_technical").available)
        self.assertEqual(disabled.contribution("herat_technical").delta_bps, 0.0)
        self.assertTrue(disabled.contribution("herat_technical").evidence_ids)
        with self.assertRaises(ContractViolation):
            ph.evaluate_herat_pillars(contributions, remove_branches=("ta",))

    def test_xau_bundle_and_deletion_semantics(self):
        technical = px.XauTechnicalPillar().evaluate(
            cutoff_epoch=ORIGIN, bars=make_xau_bars()
        )
        news = px.XauNewsPillar().evaluate(
            cutoff_epoch=ORIGIN,
            macro_events=[
                px.XauNewsItem(
                    "cpi", "CALENDAR", ORIGIN - 100, ORIGIN - 90, 20.0, 0.8, ("CPI",)
                )
            ],
            news_items=[
                px.XauNewsItem(
                    "n1", "NEWS", ORIGIN - 80, ORIGIN - 70, 15.0, 0.5, ("CPI",)
                ),
                px.XauNewsItem(
                    "denied", "NEWS", ORIGIN - 60, ORIGIN - 50, 30.0, 1.0, denied=True
                ),
            ],
        )
        self.assertIn("CPI", news.common_cause_ids)
        self.assertEqual(news.meta["denied_count"], 1)
        bundle = px.evaluate_xau_pillars(technical, news)
        self.assertEqual(bundle.desk, "XAU")
        self.assertEqual(bundle.target, "xau_ret")
        self.assertTrue(math.isfinite(bundle.combined_delta_bps))
        deleted = px.evaluate_xau_pillars(
            technical,
            news,
            removals=("xau_technical",),
            deletion_mode=px.DELETE_FAMILY_AND_DESCENDANTS,
        )
        self.assertFalse(deleted.contribution("xau_technical").available)
        self.assertEqual(deleted.contribution("xau_technical").delta_bps, 0.0)
        disabled = px.evaluate_xau_pillars(
            technical,
            news,
            removals=("xau_technical",),
            deletion_mode=px.DISABLE_FINAL_RESIDUAL_ONLY,
        )
        self.assertTrue(disabled.contribution("xau_technical").available)
        self.assertEqual(disabled.contribution("xau_technical").delta_bps, 0.0)
        with self.assertRaises(ContractViolation):
            px.evaluate_xau_pillars(technical, news, removals=("xau_technical",))

    def test_offer_evidence_group_contract(self):
        engine_a = oe.extract_engine_a_features(make_events(180), cutoff_epoch=ORIGIN)
        engine_b = oe.extract_engine_b_features(make_events(180), cutoff_epoch=ORIGIN)
        group = pa.AbshodehPatternsPillar().build_group(
            engine_a=engine_a,
            engine_b=engine_b,
            matched_origin_ids=("o1", "o2"),
            pattern_delta_bps=1.5,
        )
        self.assertEqual(group.group_id, "abshodeh_offer_patterns")
        self.assertEqual(group.target, "bubble_delta")
        self.assertFalse(group.predicts_abshodeh_return)
        self.assertEqual(group.matched_origin_ids, ("o1", "o2"))
        contribution = pa.AbshodehPatternsPillar().evaluate(
            engine_a=engine_a,
            engine_b=engine_b,
            matched_origin_ids=("o1",),
        )
        self.assertEqual(contribution.meta["group_id"], "abshodeh_offer_patterns")
        self.assertEqual(contribution.meta["engine_b_processed_before_truncation"], 180)
        with self.assertRaises(ValueError):
            oe.OfferEvidenceGroup(
                engine_a=engine_a,
                engine_b=engine_b,
                matched_origin_ids=(),
                group_p50_bps=1.0,
                group_sigma_bps=2.0,
                predicts_abshodeh_return=True,
            )

    # -- OOF combiner ------------------------------------------------------

    def _fit_clone(self, names, group: str = "abshodeh_offer_patterns"):
        combiner = oc.DeskOOFCombiner("BUBBLE")
        fit = combiner.fit(
            make_training_rows(names),
            fit_cutoff_epoch=CUTOFF,
            specialists=[oc.SpecialistSpec(name, group=group) for name in names],
        )
        return combiner, fit

    def test_oof_clone_invariance_exact_13(self):
        results = []
        for count in (1, 2, 4):
            names = [f"renamed_{count}_{index}" for index in range(count)]
            combiner, fit = self._fit_clone(names)
            result = combiner.predict(
                fit,
                origin_epoch=ORIGIN,
                baseline_p50_bps=10.0,
                baseline_sigma_bps=12.0,
                specialist_signals={name: 4.5 for name in names},
                cycle=make_cycle(),
                decision=make_decision(),
            )
            self.assertLess(abs(result.p50_bps - 13.0), 1e-9)
            self.assertEqual(result.baseline_used, "B0_zero")
            results.append(result)
        first = results[0]
        for other in results[1:]:
            self.assertEqual(other.p50_bps, first.p50_bps)
            self.assertEqual(other.sigma_bps, first.sigma_bps)
            self.assertEqual(other.confidence, first.confidence)
            self.assertEqual(other.routing, first.routing)
            self.assertEqual(other.directional_vote_count, 1)

    def test_oof_group_weight_cap(self):
        rows = [
            oc.SpecialistTrainingRow(500000, 500100, 0.0, 3.0, {"p": 1.0, "q": 2.0}),
            oc.SpecialistTrainingRow(600000, 600100, 0.0, 3.0, {"p": 1.0, "q": 2.0}),
        ]
        combiner = oc.DeskOOFCombiner("BUBBLE")
        fit = combiner.fit(
            rows,
            fit_cutoff_epoch=ORIGIN + EMBARGO,
            specialists=[
                oc.SpecialistSpec("p", group="abshodeh_offer_patterns"),
                oc.SpecialistSpec("q", group="abshodeh_offer_patterns"),
            ],
            group_weight_caps={"abshodeh_offer_patterns": 0.2},
            total_weight_cap=1.0,
        )
        self.assertLessEqual(math.fsum(fit.weights), 0.2 + 1e-12)
        self.assertTrue(all(weight >= 0.0 for weight in fit.weights))
        self.assertTrue(any(weight > 0.0 for weight in fit.weights))

    def test_oof_zero_authority_preserves_baseline(self):
        combiner, fit = self._fit_clone(["a", "b"])
        result = combiner.predict(
            fit,
            origin_epoch=ORIGIN,
            baseline_p50_bps=10.0,
            baseline_sigma_bps=12.0,
            specialist_signals={"a": 4.5, "b": 4.5},
            authorized={"a": False, "b": False},
            cycle=make_cycle(),
            decision=make_decision(),
        )
        self.assertEqual(result.p50_bps, 10.0)
        self.assertEqual(result.residual_sum_bps, 0.0)
        self.assertEqual(result.c_d_bps, 0.0)
        self.assertEqual(result.authority_count, 0)
        self.assertEqual(result.directional_vote_count, 0)
        self.assertEqual(result.routing, oc.ROUTING_ABSTAIN)
        self.assertFalse(result.message.predicts_abshodeh_return)
        self.assertEqual(result.message.quantiles_bps["P50"], 10.0)

    def test_oof_multi_signal_clone_and_correlated_clone_invariance(self):
        base_rows = [
            oc.SpecialistTrainingRow(500000, 500100, 0.0, 2.0, {"b": 3.0, "z": 4.0}),
            oc.SpecialistTrainingRow(600000, 600100, 0.0, -1.0, {"b": -2.0, "z": 1.0}),
            oc.SpecialistTrainingRow(700000, 700100, 0.0, 3.0, {"b": 5.0, "z": -6.0}),
        ]
        clone_rows = [
            oc.SpecialistTrainingRow(
                500000, 500100, 0.0, 2.0, {"b": 3.0, "z": 4.0, "a": 4.0}
            ),
            oc.SpecialistTrainingRow(
                600000, 600100, 0.0, -1.0, {"b": -2.0, "z": 1.0, "a": 1.0}
            ),
            oc.SpecialistTrainingRow(
                700000, 700100, 0.0, 3.0, {"b": 5.0, "z": -6.0, "a": -6.0}
            ),
        ]
        correlated_rows = [
            oc.SpecialistTrainingRow(
                500000, 500100, 0.0, 2.0, {"b": 3.0, "z": 4.0, "c": 6.0}
            ),
            oc.SpecialistTrainingRow(
                600000, 600100, 0.0, -1.0, {"b": -2.0, "z": 1.0, "c": 1.5}
            ),
            oc.SpecialistTrainingRow(
                700000, 700100, 0.0, 3.0, {"b": 5.0, "z": -6.0, "c": -9.0}
            ),
        ]
        specs = [
            oc.SpecialistSpec("b", group="abshodeh_offer_patterns"),
            oc.SpecialistSpec("z", group="framing_news"),
            oc.SpecialistSpec("a", group="framing_news"),
            oc.SpecialistSpec("c", group="framing_news"),
        ]
        combiner = oc.DeskOOFCombiner("BUBBLE")
        fit_bz = combiner.fit(
            base_rows,
            fit_cutoff_epoch=CUTOFF,
            specialists=[spec for spec in specs if spec.name in ("b", "z")],
        )
        fit_bza = combiner.fit(
            clone_rows,
            fit_cutoff_epoch=CUTOFF,
            specialists=[spec for spec in specs if spec.name in ("b", "z", "a")],
        )
        fit_with_correlated = combiner.fit(
            correlated_rows,
            fit_cutoff_epoch=CUTOFF,
            specialists=[spec for spec in specs if spec.name in ("b", "z", "c")],
        )
        # ``P1-08``: an exact clone joins the cluster and changes nothing.
        self.assertEqual(
            fit_bza.cluster_for("a").cluster_id,
            fit_bza.cluster_for("z").cluster_id,
        )
        # ...and a perfectly correlated affine clone (a=1.5·z) joins too.
        self.assertEqual(
            fit_with_correlated.cluster_for("c").cluster_id,
            fit_with_correlated.cluster_for("z").cluster_id,
        )
        without_clone = combiner.predict(
            fit_bz,
            origin_epoch=ORIGIN,
            baseline_p50_bps=10.0,
            baseline_sigma_bps=12.0,
            specialist_signals={"b": 1.0, "z": 2.0},
            cycle=make_cycle(),
            decision=make_decision(),
        )
        with_clone = combiner.predict(
            fit_bza,
            origin_epoch=ORIGIN,
            baseline_p50_bps=10.0,
            baseline_sigma_bps=12.0,
            specialist_signals={"b": 1.0, "z": 2.0, "a": 2.0},
            cycle=make_cycle(),
            decision=make_decision(),
        )
        same_fit_clone = combiner.predict(
            fit_bza,
            origin_epoch=ORIGIN,
            baseline_p50_bps=10.0,
            baseline_sigma_bps=12.0,
            specialist_signals={"b": 1.0, "z": 2.0},
            cycle=make_cycle(),
            decision=make_decision(),
        )
        for other in (with_clone, same_fit_clone):
            self.assertEqual(other.p50_bps, without_clone.p50_bps)
            self.assertEqual(other.sigma_bps, without_clone.sigma_bps)
            self.assertEqual(other.confidence, without_clone.confidence)
            self.assertEqual(other.routing, without_clone.routing)
        # Distinct zero-variance constants must stay in separate clusters.
        constant_fit = combiner.fit(
            [
                oc.SpecialistTrainingRow(500000, 500100, 0.0, 3.0, {"p": 1.0, "q": 2.0}),
                oc.SpecialistTrainingRow(600000, 600100, 0.0, 3.0, {"p": 1.0, "q": 2.0}),
            ],
            fit_cutoff_epoch=CUTOFF,
            specialists=[
                oc.SpecialistSpec("p", group="g_p"),
                oc.SpecialistSpec("q", group="g_q"),
            ],
        )
        self.assertEqual(len(constant_fit.clusters), 2)

    def test_oof_strict_bool_deny_by_default_unknown_ignored_and_full_baseline_restore(self):
        rows = [
            oc.SpecialistTrainingRow(500000, 500100, 0.0, 4.0, {"solo": 4.0}),
            oc.SpecialistTrainingRow(600000, 600100, 0.0, 2.0, {"solo": 2.0}),
        ]
        combiner = oc.DeskOOFCombiner("BUBBLE")
        fit = combiner.fit(
            rows,
            fit_cutoff_epoch=CUTOFF,
            specialists=[oc.SpecialistSpec("solo", group="solo_group")],
        )
        common = dict(
            origin_epoch=ORIGIN,
            baseline_p50_bps=10.0,
            baseline_sigma_bps=1.0,
            cycle=make_cycle(),
            decision=make_decision(),
        )
        # ``P1-09``: authorization is a real bool, never a truthy string.
        with self.assertRaises(TypeError):
            combiner.predict(
                fit,
                specialist_signals={"solo": 4.0},
                authorized={"solo": "false"},
                **common,
            )
        # An unknown injected name never gains authority, and its value is inert.
        baseline = combiner.predict(fit, specialist_signals={"solo": 4.0}, **common)
        alien = combiner.predict(
            fit,
            specialist_signals={"solo": 4.0, "alien": 999.0},
            **common,
        )
        self.assertEqual(alien.authority_count, 1)
        self.assertEqual(alien.p50_bps, baseline.p50_bps)
        self.assertEqual(alien.sigma_bps, baseline.sigma_bps)
        # Explicit authorization is deny-by-default: an empty map restores the
        # exact baseline median, sigma, scale and routing.
        restored = combiner.predict(
            fit,
            specialist_signals={"solo": 4.0},
            authorized={},
            **common,
        )
        self.assertEqual(restored.p50_bps, 10.0)
        self.assertEqual(restored.sigma_bps, 1.0)
        self.assertEqual(restored.residual_sum_bps, 0.0)
        self.assertEqual(restored.c_d_bps, 0.0)
        self.assertEqual(restored.authority_count, 0)
        self.assertEqual(restored.routing, oc.ROUTING_ABSTAIN)
        self.assertEqual(restored.message.quantiles_bps["P50"], 10.0)
        self.assertEqual(
            restored.message.quantiles_bps["P90"],
            10.0 + 1.2815515655446004 * 1.0,
        )
        disabled = combiner.predict(
            fit,
            specialist_signals={"solo": 4.0},
            removals=("solo",),
            deletion_mode=oc.DISABLE_FINAL_RESIDUAL_ONLY,
            **common,
        )
        self.assertEqual(disabled.p50_bps, 10.0)
        self.assertEqual(disabled.sigma_bps, 1.0)
        self.assertEqual(disabled.authority_count, 0)
        # A fit frozen after the cycle cutoff cannot be evaluated.
        future_fit = combiner.fit(
            rows,
            fit_cutoff_epoch=ORIGIN,
            specialists=[oc.SpecialistSpec("solo", group="solo_group")],
        )
        with self.assertRaises(ContractViolation) as caught:
            combiner.predict(
                future_fit, specialist_signals={"solo": 4.0}, **common
            )
        self.assertEqual(caught.exception.code, "FUTURE_FIT_CUTOFF")
        # Rows whose model arrived after the target (or whose training ended
        # after the target) are not trainable.
        leaky = [
            oc.SpecialistTrainingRow(
                500000,
                500100,
                0.0,
                4.0,
                {"solo": 4.0},
                model_available_epoch=CUTOFF,
            ),
            oc.SpecialistTrainingRow(
                600000,
                600100,
                0.0,
                2.0,
                {"solo": 2.0},
                train_end_epoch=600101,
            ),
        ]
        leaky_fit = combiner.fit(
            leaky,
            fit_cutoff_epoch=CUTOFF,
            specialists=[oc.SpecialistSpec("solo", group="solo_group")],
        )
        self.assertEqual(leaky_fit.training_rows, 0)

    def test_oof_embargo_enforced(self):
        combiner = oc.DeskOOFCombiner("BUBBLE")
        with self.assertRaises(ContractViolation) as caught:
            combiner.fit(
                make_training_rows(["a"]),
                fit_cutoff_epoch=ORIGIN + 86400,
                embargo_seconds=86399,
            )
        self.assertEqual(caught.exception.code, "EMBARGO_TOO_SHORT")
        fit = combiner.fit(
            make_training_rows(["a"]),
            fit_cutoff_epoch=ORIGIN + 86400,
            embargo_seconds=EMBARGO,
        )
        self.assertEqual(fit.embargo_seconds, EMBARGO)

    def test_oof_future_label_mutation_invariance(self):
        rows = make_training_rows(["a"])
        poisoned = rows + [
            oc.SpecialistTrainingRow(
                ORIGIN + EMBARGO - 10,
                ORIGIN + EMBARGO - 5,
                10.0,
                999.0,
                {"a": 99.0},
            ),
            oc.SpecialistTrainingRow(
                600000,
                ORIGIN + EMBARGO - 1,
                10.0,
                999.0,
                {"a": 99.0},
            ),
        ]
        clean = oc.DeskOOFCombiner("BUBBLE").fit(
            rows, fit_cutoff_epoch=ORIGIN + EMBARGO
        )
        mutated = oc.DeskOOFCombiner("BUBBLE").fit(
            poisoned, fit_cutoff_epoch=ORIGIN + EMBARGO
        )
        self.assertEqual(clean.signature(), mutated.signature())
        self.assertEqual(clean.training_rows, mutated.training_rows)

    def test_oof_missing_member_fallback(self):
        combiner, fit = self._fit_clone(["a", "b"])
        full = combiner.predict(
            fit,
            origin_epoch=ORIGIN,
            baseline_p50_bps=10.0,
            baseline_sigma_bps=12.0,
            specialist_signals={"a": 4.5, "b": 4.5},
            cycle=make_cycle(),
            decision=make_decision(),
        )
        missing = combiner.predict(
            fit,
            origin_epoch=ORIGIN,
            baseline_p50_bps=10.0,
            baseline_sigma_bps=12.0,
            specialist_signals={"a": 4.5, "b": None},
            cycle=make_cycle(),
            decision=make_decision(),
        )
        self.assertEqual(missing.p50_bps, full.p50_bps)
        by_name = {row.name: row for row in missing.attribution.specialists}
        self.assertIsNone(by_name["b"].raw_signal)
        self.assertFalse(by_name["b"].available)
        self.assertEqual(by_name["b"].consumed_contribution, 0.0)
        self.assertAlmostEqual(by_name["a"].consumed_contribution, 3.0)

    def test_oof_both_deletion_semantics(self):
        combiner, fit = self._fit_clone(["a", "b"])
        full = combiner.predict(
            fit,
            origin_epoch=ORIGIN,
            baseline_p50_bps=10.0,
            baseline_sigma_bps=12.0,
            specialist_signals={"a": 4.5, "b": 4.5},
            cycle=make_cycle(),
            decision=make_decision(),
        )
        deleted = combiner.predict(
            fit,
            origin_epoch=ORIGIN,
            baseline_p50_bps=10.0,
            baseline_sigma_bps=12.0,
            specialist_signals={"a": 4.5, "b": 4.5},
            removals=("a",),
            deletion_mode=oc.DELETE_FAMILY_AND_DESCENDANTS,
            cycle=make_cycle(),
            decision=make_decision(),
        )
        self.assertEqual(deleted.p50_bps, 10.0)
        self.assertEqual(deleted.residual_sum_bps, 0.0)
        self.assertEqual(deleted.c_d_bps, 0.0)
        self.assertEqual(deleted.authority_count, 0)
        disabled = combiner.predict(
            fit,
            origin_epoch=ORIGIN,
            baseline_p50_bps=10.0,
            baseline_sigma_bps=12.0,
            specialist_signals={"a": 4.5, "b": 4.5},
            removals=("a",),
            deletion_mode=oc.DISABLE_FINAL_RESIDUAL_ONLY,
            cycle=make_cycle(),
            decision=make_decision(),
        )
        self.assertLess(disabled.p50_bps, full.p50_bps)
        self.assertAlmostEqual(disabled.residual_sum_bps, 1.5)
        self.assertGreater(disabled.p50_bps, 10.0)
        rows = {row.name: row for row in full.attribution.specialists}
        for mode in (
            oc.DELETE_FAMILY_AND_DESCENDANTS,
            oc.DISABLE_FINAL_RESIDUAL_ONLY,
        ):
            self.assertIn(mode, rows["a"].counterfactual_deltas)
        self.assertAlmostEqual(
            rows["a"].counterfactual_deltas[oc.DELETE_FAMILY_AND_DESCENDANTS], 3.0
        )
        self.assertAlmostEqual(
            rows["a"].counterfactual_deltas[oc.DISABLE_FINAL_RESIDUAL_ONLY], 1.5
        )
        with self.assertRaises(ContractViolation):
            combiner.predict(
                fit,
                origin_epoch=ORIGIN,
                baseline_p50_bps=10.0,
                baseline_sigma_bps=12.0,
                specialist_signals={"a": 4.5, "b": 4.5},
                removals=("a",),
                cycle=make_cycle(),
                decision=make_decision(),
            )

    def test_oof_time_specialist_is_not_a_directional_vote(self):
        rows = make_training_rows(["clock"])
        combiner = oc.DeskOOFCombiner("BUBBLE")
        fit = combiner.fit(
            rows,
            fit_cutoff_epoch=CUTOFF,
            specialists=[oc.SpecialistSpec("clock", is_time=True, participates_in_directional_vote=False)],
        )
        result = combiner.predict(
            fit,
            origin_epoch=ORIGIN,
            baseline_p50_bps=10.0,
            baseline_sigma_bps=12.0,
            specialist_signals={"clock": 4.5},
            cycle=make_cycle(),
            decision=make_decision(),
        )
        self.assertEqual(result.directional_vote_count, 0)
        self.assertTrue(result.attribution.specialists[0].is_time)
        self.assertFalse(
            result.attribution.specialists[0].participates_in_directional_vote
        )

    def test_engine_b_skipped_burst_only_counts_omitted(self):
        events = make_events(200)
        cutoff = ORIGIN
        output = oe.extract_engine_b_features(events, cutoff_epoch=cutoff)
        window = [
            event for event in events if cutoff - 300 < event.occurred_epoch <= cutoff
        ]
        selected = set(output.selected_event_ids)
        omitted = [event for event in window if event.event_id not in selected]
        summary = output.skipped_burst
        self.assertEqual(summary.skipped_burst_count_5m, len(omitted))
        self.assertFalse(summary.is_empty)
        self.assertAlmostEqual(
            summary.skipped_burst_share_5m, len(omitted) / len(window)
        )
        included_in_window = len(window) - len(omitted)
        self.assertEqual(
            summary.skipped_burst_count_5m + included_in_window, len(window)
        )
        short = oe.extract_engine_b_features(make_events(50), cutoff_epoch=ORIGIN)
        self.assertTrue(short.skipped_burst.is_empty)
        self.assertEqual(short.skipped_burst.skipped_burst_count_5m, 0)

    def test_engine_b_reserved_channels_zero_in_pure_mode(self):
        events = make_events(180)
        for pure_mode in (True, False):
            output = oe.extract_engine_b_features(
                events, cutoff_epoch=ORIGIN, pure_mode=pure_mode
            )
            for row in output.matrix:
                self.assertEqual(row[2], 0.0)
                self.assertEqual(row[4], 0.0)
                self.assertEqual(row[5], 0.0)
        bad_row = list(output.matrix[-1])
        bad_row[2] = 1.0
        with self.assertRaises(ValueError):
            oe.EngineBFeatures(
                matrix=tuple([tuple(bad_row), *output.matrix[1:]]),
                masks=output.masks,
                selected_event_ids=output.selected_event_ids,
                skipped_burst=output.skipped_burst,
            )

    # -- Adversarial break-test regressions --------------------------------

    def test_oof_zero_or_unavailable_cluster_not_counted_as_bear_vote(self):
        rows = [
            oc.SpecialistTrainingRow(
                400000, 400100, 0.0, 0.0, {"bull": 0.0, "missing_spec": 0.0}
            ),
            oc.SpecialistTrainingRow(
                500000, 500100, 0.0, 2.0, {"bull": 4.0, "missing_spec": 0.0}
            ),
            oc.SpecialistTrainingRow(
                600000, 600100, 0.0, 2.0, {"bull": 0.0, "missing_spec": 4.0}
            ),
        ]
        combiner = oc.DeskOOFCombiner("BUBBLE")
        fit = combiner.fit(
            rows,
            fit_cutoff_epoch=CUTOFF,
            specialists=[
                oc.SpecialistSpec("bull", group="g_bull"),
                oc.SpecialistSpec("missing_spec", group="g_miss"),
            ],
        )
        res_missing = combiner.predict(
            fit,
            origin_epoch=ORIGIN,
            baseline_p50_bps=10.0,
            baseline_sigma_bps=12.0,
            specialist_signals={"bull": 2.0},
            cycle=make_cycle(),
            decision=make_decision(),
        )
        self.assertEqual(res_missing.directional_vote_count, 1)
        self.assertEqual(res_missing.routing, oc.ROUTING_RANGE)
        self.assertGreater(res_missing.confidence, 0.70)

        res_zero = combiner.predict(
            fit,
            origin_epoch=ORIGIN,
            baseline_p50_bps=10.0,
            baseline_sigma_bps=12.0,
            specialist_signals={"bull": 0.0, "missing_spec": 0.0},
            cycle=make_cycle(),
            decision=make_decision(),
        )
        self.assertEqual(res_zero.directional_vote_count, 2)
        self.assertEqual(res_zero.routing, oc.ROUTING_ABSTAIN)
        self.assertLess(res_zero.confidence, 0.60)

    def test_oof_time_specialist_not_clustered_with_voting_clone(self):
        rows = [
            oc.SpecialistTrainingRow(
                500000, 500100, 0.0, 4.0, {"voter": 4.0, "timer": 4.0}
            ),
            oc.SpecialistTrainingRow(
                600000, 600100, 0.0, 2.0, {"voter": 2.0, "timer": 2.0}
            ),
        ]
        combiner = oc.DeskOOFCombiner("BUBBLE")
        fit = combiner.fit(
            rows,
            fit_cutoff_epoch=ORIGIN + EMBARGO,
            specialists=[
                oc.SpecialistSpec(
                    "voter",
                    group="g_vote",
                    is_time=False,
                    participates_in_directional_vote=True,
                    evidence_ids=("e1",),
                    common_cause_ids=("c1",),
                ),
                oc.SpecialistSpec(
                    "timer",
                    group="g_time",
                    is_time=True,
                    participates_in_directional_vote=False,
                    evidence_ids=("e1",),
                    common_cause_ids=("c1",),
                ),
            ],
        )
        self.assertEqual(len(fit.clusters), 2)
        self.assertEqual(
            {cluster.member_names for cluster in fit.clusters},
            {("voter",), ("timer",)},
        )

    def test_engine_a_inverted_time_share_ignores_pre_window_sleep(self):
        events = [
            oe.OfferEngineEvent(
                occurred_epoch=ORIGIN - 10300,
                effective_known_epoch=ORIGIN - 10300,
                source_sequence=0,
                event_id="pre_sleep",
                side="SELL",
                price_toman=1000.0,
                quantity=1.0,
            ),
            oe.OfferEngineEvent(
                occurred_epoch=ORIGIN - 200,
                effective_known_epoch=ORIGIN - 200,
                source_sequence=1,
                event_id="inv_start",
                side="BUY",
                price_toman=1002.0,
                quantity=1.0,
            ),
            oe.OfferEngineEvent(
                occurred_epoch=ORIGIN - 190,
                effective_known_epoch=ORIGIN - 190,
                source_sequence=2,
                event_id="inv_end",
                side="SELL",
                price_toman=1005.0,
                quantity=1.0,
            ),
            oe.OfferEngineEvent(
                occurred_epoch=ORIGIN,
                effective_known_epoch=ORIGIN,
                source_sequence=3,
                event_id="tail_buy",
                side="BUY",
                price_toman=1001.0,
                quantity=1.0,
            ),
        ]
        output = oe.extract_engine_a_features(events, cutoff_epoch=ORIGIN)
        idx = oe.ENGINE_A_COLUMNS.index("inverted_time_share_300s")
        self.assertAlmostEqual(output.values[idx], 10.0 / 200.0, places=9)

    def test_abshodeh_news_future_fx_item_cannot_evict_valid_top_fx(self):
        items = [
            pa.AbshodehNewsItem(
                f"fx{idx}", "FX", ORIGIN - 60, ORIGIN - 50, 5.0, 0.8, ()
            )
            for idx in range(1, 5)
        ]
        items.append(
            pa.AbshodehNewsItem(
                "fx_future", "FX", ORIGIN + 60, ORIGIN + 60, 20.0, 1.0, ()
            )
        )
        output = pa.AbshodehNewsPillar().evaluate(
            cutoff_epoch=ORIGIN,
            news_items=items,
            fx_pool_weights={"fx_future": 100.0},
            top_fx=4,
        )
        self.assertEqual(
            set(output.meta["selected_fx_ids"]),
            {"fx1", "fx2", "fx3", "fx4"},
        )
        self.assertNotIn("fx_future", output.meta["selected_fx_ids"])
        self.assertEqual(output.meta["future_filtered_count"], 1)

    def test_trim_common_causes_is_order_invariant_and_keeps_max_magnitude(self):
        weak = px.PillarContribution(
            pillar_id="p_weak",
            target="xau_ret",
            delta_bps=2.0,
            sigma_bps=5.0,
            common_cause_ids=("CPI",),
            evidence_ids=("e_weak",),
        )
        strong = px.PillarContribution(
            pillar_id="p_strong",
            target="xau_ret",
            delta_bps=20.0,
            sigma_bps=5.0,
            common_cause_ids=("CPI",),
            evidence_ids=("e_strong",),
        )
        fwd = px._trim_common_causes([weak, strong])
        rev = px._trim_common_causes([strong, weak])
        self.assertEqual(fwd, rev)
        self.assertEqual(fwd["p_strong"], 20.0)
        self.assertEqual(fwd["p_weak"], 0.0)


    # -- V3.2.1 engineering hardening regressions -------------------------
    def test_ofi_sell_pressure_preserves_negative_sign(self):
        events = []
        for index in range(10):
            events.append(
                oe.OfferEngineEvent(
                    occurred_epoch=ORIGIN - 30 + index * 2,
                    effective_known_epoch=ORIGIN - 30 + index * 2,
                    source_sequence=index,
                    event_id=f"s{index}",
                    side="SELL",
                    price_toman=1000.0 + index,
                    quantity=1.0,
                    availability="BOTH",
                )
            )
        for index in range(2):
            events.append(
                oe.OfferEngineEvent(
                    occurred_epoch=ORIGIN - 10 + index * 2,
                    effective_known_epoch=ORIGIN - 10 + index * 2,
                    source_sequence=10 + index,
                    event_id=f"b{index}",
                    side="BUY",
                    price_toman=1005.0,
                    quantity=1.0,
                    availability="BOTH",
                )
            )
        output = oe.extract_engine_a_features(events, cutoff_epoch=ORIGIN)
        self.assertEqual(output.features.value("ofi_count_60s"), -8.0)
        self.assertLess(output.features.value("ofi_count_300s"), 0.0)
        self.assertEqual(
            oe.OFFER_FEATURE_MANIFEST_BY_NAME["ofi_count_60s"].clip_bounds,
            (-128.0, 128.0),
        )
        self.assertEqual(
            oe.OFFER_FEATURE_MANIFEST_BY_NAME[
                "arrival_rate_16_vs_64"
            ].clip_bounds,
            (-1.0, 3.0),
        )

    def test_missing_opposite_does_not_imply_conditional(self):
        events = [
            oe.OfferEngineEvent(
                occurred_epoch=ORIGIN - 30,
                effective_known_epoch=ORIGIN - 30,
                source_sequence=0,
                event_id="a",
                side="BUY",
                price_toman=1000.0,
                availability="NO_OPPOSING",
            ),
            oe.OfferEngineEvent(
                occurred_epoch=ORIGIN - 20,
                effective_known_epoch=ORIGIN - 20,
                source_sequence=1,
                event_id="b",
                side="SELL",
                price_toman=999.0,
                availability="NEITHER",
            ),
        ]
        output = oe.extract_engine_a_features(events, cutoff_epoch=ORIGIN)
        self.assertEqual(output.features.value("cond_count_300s"), 0.0)
        self.assertEqual(output.features.value("cond_share_300s"), 0.0)
        self.assertEqual(output.features.value("cond_signed_32"), 0.0)
        explicit = events + [
            oe.OfferEngineEvent(
                occurred_epoch=ORIGIN - 10,
                effective_known_epoch=ORIGIN - 10,
                source_sequence=2,
                event_id="c",
                side="BUY",
                price_toman=1001.0,
                availability="NO_OPPOSING",
                conditional=True,
            )
        ]
        marked = oe.extract_engine_a_features(explicit, cutoff_epoch=ORIGIN)
        self.assertEqual(marked.features.value("cond_count_300s"), 1.0)

    def test_engine_a_windows_expire_at_cutoff(self):
        events = [
            oe.OfferEngineEvent(
                occurred_epoch=1000,
                effective_known_epoch=1000,
                source_sequence=0,
                event_id="a",
                side="BUY",
                price_toman=1000.0,
                quantity=1.0,
                availability="BOTH",
            ),
            oe.OfferEngineEvent(
                occurred_epoch=1010,
                effective_known_epoch=1010,
                source_sequence=1,
                event_id="b",
                side="SELL",
                price_toman=1000.0,
                quantity=1.0,
                availability="BOTH",
            ),
            oe.OfferEngineEvent(
                occurred_epoch=1020,
                effective_known_epoch=1020,
                source_sequence=2,
                event_id="c",
                side="BUY",
                price_toman=1002.0,
                quantity=1.0,
                availability="BOTH",
            ),
        ]
        stale = oe.extract_engine_a_features(events, cutoff_epoch=2000)
        for name in (
            "virtual_spread_bps_last",
            "virtual_spread_mean_300s",
            "virtual_spread_z_900s",
            "inverted_time_share_300s",
            "net_spread_compression_bps_300s",
            "spread_collapse_asymmetry_300s",
            "crossed_vs_approach_divergence_300s",
        ):
            self.assertEqual(stale.features.value(name), 0.0, name)
        self.assertEqual(stale.diagnostics["inverted_event_share_300s"], 0.0)
        self.assertEqual(
            stale.diagnostics["valid_reference_time_fraction_300s"], 0.0
        )
        recent = oe.extract_engine_a_features(events, cutoff_epoch=1030)
        self.assertNotEqual(
            recent.features.value("virtual_spread_mean_300s"), 0.0
        )
        self.assertGreater(
            recent.diagnostics["valid_reference_time_fraction_300s"], 0.0
        )
        # Active BOTH state started at t=1020 still covers [cutoff-300, 1020+300] at cutoff=1370.
        partial_tail = oe.extract_engine_a_features(events, cutoff_epoch=1370)
        self.assertAlmostEqual(
            partial_tail.diagnostics["valid_reference_time_fraction_300s"],
            250.0 / 300.0,
            places=6,
        )



    def test_skipped_burst_missing_g0_has_zero_gap_delta(self):
        events = []
        for index in range(140):
            epoch = ORIGIN - (140 - 1 - index) * 2
            events.append(
                oe.OfferEngineEvent(
                    occurred_epoch=epoch,
                    effective_known_epoch=epoch,
                    source_sequence=index,
                    event_id=f"g{index}",
                    side="BUY" if index % 2 else "SELL",
                    price_toman=1000.0 + (index % 5),
                    quantity=1.0,
                    gap=5.0,
                    gap_previous=None,
                )
            )
        missing = oe.extract_engine_b_features(events, cutoff_epoch=ORIGIN)
        self.assertEqual(missing.event_count, 140)
        self.assertEqual(
            missing.skipped_burst.skipped_burst_max_gap_delta, 0.0
        )
        self.assertGreater(missing.skipped_burst.skipped_burst_count_5m, 0)
        with_g0 = []
        for index in range(140):
            epoch = ORIGIN - (140 - 1 - index) * 2
            with_g0.append(
                oe.OfferEngineEvent(
                    occurred_epoch=epoch,
                    effective_known_epoch=epoch,
                    source_sequence=index,
                    event_id=f"g{index}",
                    side="BUY" if index % 2 else "SELL",
                    price_toman=1000.0 + (index % 5),
                    quantity=1.0,
                    gap=5.0,
                    gap_previous=1.0,
                )
            )
        measured = oe.extract_engine_b_features(with_g0, cutoff_epoch=ORIGIN)
        self.assertEqual(
            measured.skipped_burst.skipped_burst_max_gap_delta, 4.0
        )

    def test_patterns_pillar_empty_engines_unavailable_and_cutoff_mismatch_rejected(self):
        pillar = pa.AbshodehPatternsPillar()
        empty_a = oe.extract_engine_a_features([], cutoff_epoch=ORIGIN)
        empty_b = oe.extract_engine_b_features([], cutoff_epoch=ORIGIN)
        contribution = pillar.evaluate(
            engine_a=empty_a,
            engine_b=empty_b,
            matched_origin_ids=(),
            pattern_delta_bps=5.0,
        )
        self.assertFalse(contribution.available)
        self.assertEqual(contribution.validity, px.VALIDITY_UNAVAILABLE)
        self.assertEqual(contribution.delta_bps, 0.0)
        mismatch = oe.extract_engine_b_features([], cutoff_epoch=ORIGIN + 1)
        with self.assertRaises(ContractViolation) as caught:
            pillar.evaluate(
                engine_a=empty_a,
                engine_b=mismatch,
                matched_origin_ids=(),
            )
        self.assertEqual(caught.exception.code, "ENGINE_CUTOFF_MISMATCH")
        engine_a = oe.extract_engine_a_features(make_events(6), cutoff_epoch=ORIGIN)
        engine_b = oe.extract_engine_b_features(make_events(6), cutoff_epoch=ORIGIN)
        group = pillar.build_group(
            engine_a=engine_a,
            engine_b=engine_b,
            matched_origin_ids=("o1",),
            engine_a_delta_bps=7.0,
            engine_b_delta_bps=-2.0,
        )
        self.assertEqual(group.group_p50_bps, 5.0)
        evaluated = pillar.evaluate(
            engine_a=engine_a,
            engine_b=engine_b,
            matched_origin_ids=("o1",),
            engine_a_delta_bps=7.0,
            engine_b_delta_bps=-2.0,
        )
        self.assertEqual(evaluated.delta_bps, 5.0)
        self.assertEqual(
            dict(evaluated.meta["sub_predictors"]),
            {"engine_a_delta_bps": 7.0, "engine_b_delta_bps": -2.0},
        )


    def test_h0_ta_removal_updates_herat_bundle_h0_and_branch_removals(self):
        contributions = list(self._herat_contributions().values())
        h0 = {
            "ta": (5.0, 12.0),
            "pattern_usdt": (3.0, 10.0),
            "news": (2.0, 9.0),
        }
        full = ph.evaluate_herat_pillars(contributions, h0_components=h0)
        removed = ph.evaluate_herat_pillars(
            contributions,
            h0_components=h0,
            remove_branches=("ta",),
            deletion_mode=px.DELETE_FAMILY_AND_DESCENDANTS,
        )
        without_ta_h0 = {
            name: value for name, value in h0.items() if name != "ta"
        }
        no_ta = ph.evaluate_herat_pillars(
            contributions, h0_components=without_ta_h0
        )
        self.assertLess(removed.h0_p50_bps, full.h0_p50_bps)
        self.assertAlmostEqual(
            removed.h0_p50_bps, no_ta.h0_p50_bps, places=12
        )
        self.assertAlmostEqual(
            removed.branch_removals["ta"],
            no_ta.branch_removals["ta"],
            places=12,
        )
        self.assertNotEqual(
            full.branch_removals["ta"], full.combined_p50_bps
        )
        self.assertLess(
            full.branch_removals["ta"], full.combined_p50_bps
        )
        self.assertFalse(
            removed.contribution("herat_technical").available
        )

    def test_delete_family_removes_sigma_and_transitive_descendants(self):
        contributions = [
            px.PillarContribution(
                pillar_id="p1",
                target="bubble_delta",
                delta_bps=10.0,
                sigma_bps=5.0,
                evidence_ids=("e1",),
                downstream_ids=("p2",),
            ),
            px.PillarContribution(
                pillar_id="p2",
                target="bubble_delta",
                delta_bps=8.0,
                sigma_bps=4.0,
                downstream_ids=("p3",),
            ),
            px.PillarContribution(
                pillar_id="p3",
                target="bubble_delta",
                delta_bps=6.0,
                sigma_bps=3.0,
            ),
        ]
        self.assertEqual(
            px._expand_deletion_targets(
                contributions, {"p1"}, px.DELETE_FAMILY_AND_DESCENDANTS
            ),
            {"p1", "p2", "p3"},
        )
        self.assertEqual(
            px._expand_deletion_targets(
                contributions, {"p1"}, px.DISABLE_FINAL_RESIDUAL_ONLY
            ),
            {"p1"},
        )
        deleted = contributions[0].disabled(
            px.DELETE_FAMILY_AND_DESCENDANTS
        )
        disabled = contributions[0].disabled(
            px.DISABLE_FINAL_RESIDUAL_ONLY
        )
        self.assertEqual(deleted.sigma_bps, 0.0)
        self.assertEqual(disabled.sigma_bps, 5.0)
        bundle = pa.evaluate_abshodeh_pillars(
            contributions,
            removals=("p1",),
            deletion_mode=px.DELETE_FAMILY_AND_DESCENDANTS,
        )
        for pillar_id in ("p1", "p2", "p3"):
            self.assertFalse(bundle.contribution(pillar_id).available)
        self.assertEqual(bundle.combined_sigma_bps, 0.0)


    def test_news_common_cause_permutation_invariant_no_double_count_and_denial_cancels(self):
        duplicate, cause_values, causes, joined = px._aggregate_news_causes(
            [(10.0, ("C1",)), (10.0, ("C1",))]
        )
        self.assertEqual(duplicate, 10.0)
        self.assertEqual(joined, ("C1",))
        self.assertEqual(causes, ("C1",))
        self.assertEqual(
            px._aggregate_news_causes(
                [(10.0, ("C1",)), (-10.0, ("C1",))]
            )[0],
            0.0,
        )
        self.assertEqual(
            px._aggregate_news_causes(
                [(-10.0, ("C1",)), (10.0, ("C1",))]
            )[0],
            0.0,
        )
        self.assertEqual(
            px._aggregate_news_causes([(7.0, ("C1", "C2"))])[0], 7.0
        )
        old = px.XauNewsItem(
            "n",
            "NEWS",
            ORIGIN - 100,
            ORIGIN - 90,
            20.0,
            1.0,
            ("C",),
        )
        denied = px.XauNewsItem(
            "n",
            "NEWS",
            ORIGIN - 100,
            ORIGIN - 80,
            20.0,
            1.0,
            ("C",),
            denied=True,
            lifecycle_state="DENIED",
        )
        cancelled = px.XauNewsPillar().evaluate(
            cutoff_epoch=ORIGIN, news_items=[old, denied]
        )
        self.assertEqual(cancelled.delta_bps, 0.0)
        self.assertEqual(cancelled.meta["denied_count"], 1)
        self.assertEqual(cancelled.meta["visible_count"], 0)
        self.assertFalse(cancelled.available)
        positive = px.XauNewsItem(
            "a", "NEWS", ORIGIN - 100, ORIGIN - 90, 10.0, 1.0, ("C1",)
        )
        negative = px.XauNewsItem(
            "b", "NEWS", ORIGIN - 100, ORIGIN - 90, -10.0, 1.0, ("C1",)
        )
        pillar = px.XauNewsPillar()
        forward = pillar.evaluate(
            cutoff_epoch=ORIGIN, news_items=[positive, negative]
        )
        reverse = pillar.evaluate(
            cutoff_epoch=ORIGIN, news_items=[negative, positive]
        )
        self.assertEqual(forward.delta_bps, 0.0)
        self.assertEqual(reverse.delta_bps, 0.0)
        herat_old = ph.HeratNewsItem(
            item_id="h",
            effective_epoch=ORIGIN - 100,
            observed_epoch=ORIGIN - 90,
            direction_bps=20.0,
            confidence=1.0,
        )
        herat_denied = ph.HeratNewsItem(
            item_id="h",
            effective_epoch=ORIGIN - 100,
            observed_epoch=ORIGIN - 80,
            direction_bps=20.0,
            confidence=1.0,
            denied=True,
            lifecycle_state="DENIED",
        )
        herat_output = ph.HeratNewsPillar().evaluate(
            cutoff_epoch=ORIGIN, news_items=[herat_old, herat_denied]
        )
        self.assertEqual(herat_output.delta_bps, 0.0)
        self.assertEqual(herat_output.meta["denied_count"], 1)

    def test_closed_tehran_time_pillar_zero_even_with_rich_regime_and_sr_resample_causality(self):
        closed = int(
            datetime(2026, 12, 18, 15, 0, tzinfo=TEHRAN_TZ).timestamp()
        )
        timeline = pa.AbshodehTimePillar().evaluate(
            origin_epoch=closed,
            time_mode="both",
            time_of_day_bias_bps=5.0,
            bubble_regime="RICH",
        )
        self.assertEqual(timeline.meta["venue_status"], "CLOSED")
        self.assertEqual(timeline.meta["center_bps"], 0.0)
        self.assertEqual(timeline.delta_bps, 0.0)
        bars = make_abshodeh_bars()
        future_level = pa.SrLevel(
            "future-level",
            100000.0,
            formed_epoch=ORIGIN + 500,
            known_epoch=ORIGIN + 500,
        )
        causal_level = pa.SrLevel(
            "causal-level",
            100000.0,
            formed_epoch=ORIGIN - 500,
            known_epoch=ORIGIN - 400,
            sr_states=("SUPPORT_HOLD",),
        )
        technical = pa.AbshodehTechnicalPillar().evaluate(
            cutoff_epoch=ORIGIN,
            bars=bars,
            levels=[future_level, causal_level],
        )
        self.assertEqual(technical.meta["future_levels_filtered"], 1)
        self.assertEqual(technical.meta["missing"], "NONE")
        self.assertIn("abshodeh_level:causal-level", technical.evidence_ids)
        self.assertNotIn("abshodeh_level:future-level", technical.evidence_ids)
        with self.assertRaises(ValueError):
            pa.SrLevel("bad", 100000.0, formed_epoch=-1)

        def make_bar(epoch: int) -> px.XauBar:
            return px.XauBar(epoch, 100.0, 101.0, 99.0, 100.0, 900)

        epochs = [900, 1800, 2700, 3600, 4500, 5400, 6300, 8100, 9000, 9900, 10800]
        resampled = px._resample([make_bar(epoch) for epoch in epochs], 3600)
        self.assertEqual(
            [bar.bar_close_epoch for bar in resampled], [3600, 10800]
        )
        for bar in resampled:
            self.assertEqual(bar.bar_seconds, 3600)
            self.assertEqual(bar.bar_close_epoch % 3600, 0)

    # -- P0-03 / P0-07 regressions ---------------------------------------

    @staticmethod
    def _price_events(side: str, price: float, count: int = 64):
        return [
            oe.OfferEngineEvent(
                occurred_epoch=ORIGIN - (count - 1 - index),
                effective_known_epoch=ORIGIN - (count - 1 - index),
                source_sequence=index,
                event_id=f"p{index}",
                side=side,
                price_toman=price,
                quantity=5.0,
                submarket="TOMORROW",
                paper_kind="PAPER_NORMAL",
                gap=0.0,
                gap_previous=0.0,
                state_current="OPEN",
                state_previous="OPEN",
                motion="ADVANCE",
                availability="BOTH",
            )
            for index in range(count)
        ]

    def test_toman_thousands_digit_roundness_never_collapses_multiples_of_100(self):
        # ``P0-03``: 109,553,000 vs 109,550,000 differ only in the 1,000-Toman /
        # 10,000-Toman digits.  The old ``price % 100`` tail collapsed both to
        # 0; the coded thousand-digit features must keep them distinct.
        rounded = oe.extract_engine_a_features(
            self._price_events("SELL", 109_550_000.0), cutoff_epoch=ORIGIN
        )
        coded = oe.extract_engine_a_features(
            self._price_events("SELL", 109_553_000.0), cutoff_epoch=ORIGIN
        )
        nonround_idx = oe.ENGINE_A_COLUMNS.index("share_nonround_10k_60s")
        coded_idx = oe.ENGINE_A_COLUMNS.index("coded_10k_signed_64")
        self.assertEqual(rounded.values[nonround_idx], 0.0)
        self.assertEqual(coded.values[nonround_idx], 1.0)
        self.assertEqual(rounded.values[coded_idx], 0.0)
        self.assertEqual(coded.values[coded_idx], -1.0)
        self.assertNotEqual(rounded.values, coded.values)

        # Engine B channels 11-14 read the same thousand-digit bucket.
        expectations = {
            ("BUY", 109_553_000.0): (1.0, 0.0, 1.0, 0.0),
            ("BUY", 109_550_000.0): (0.0, 0.0, 0.0, 0.0),
            ("SELL", 109_583_000.0): (1.0, 1.0, 0.0, 0.0),
            ("BUY", 109_555_000.0): (1.0, 0.0, 1.0, 1.0),
        }
        for (side, price), expected in expectations.items():
            output = oe.extract_engine_b_features(
                self._price_events(side, price, count=1), cutoff_epoch=ORIGIN
            )
            row = output.matrix[-1]
            self.assertEqual(
                tuple(round(float(row[index]), 6) for index in range(11, 15)),
                expected,
                msg=f"Engine B ch11-14 drifted for {side} @ {price}",
            )

    def test_event_deadband_bps_is_horizon_specific(self):
        # ``P0-07``: a single 5bps band mislabels 240m moves; the ledger uses
        # 10/15/25bps for 30/60/240m.
        from core.market_intelligence.pod_v32_training import brain_4a_and_eval as brain

        self.assertEqual(
            dict(brain.EVENT_DEADBAND_BPS), {30: 10.0, 60: 15.0, 240: 25.0}
        )
        self.assertEqual(
            [brain.event_deadband_bps(h) for h in (30, 60, 240)],
            [10.0, 15.0, 25.0],
        )

    def test_oof_combiner_clone_invariance_without_blind_lineage_collapse(self):
        import random
        from core.market_intelligence.pod_v32 import oof_combiner as oc

        rng = random.Random(42)
        rows_single = []
        rows_cloned = []
        for idx in range(40):
            base_epoch = CUTOFF - EMBARGO - 1000 - (40 - idx) * 900
            a_val = (idx % 7 - 3) * 4.0
            b_val = ((idx * 3) % 5 - 2) * 3.5 + rng.uniform(-1.0, 1.0)
            target = 0.4 * a_val + 0.6 * b_val
            sigs_single = {"sig_a": a_val, "sig_b": b_val}
            sigs_cloned = {
                "sig_a": a_val,
                "sig_b": b_val,
                **{f"sig_a_clone_{k}": a_val for k in range(6)},
            }
            for lst, sigs in ((rows_single, sigs_single), (rows_cloned, sigs_cloned)):
                lst.append(
                    oc.SpecialistTrainingRow(
                        target_close_epoch=base_epoch,
                        label_available_epoch=base_epoch,
                        baseline_p50_bps=0.0,
                        realized_delta_bps=target,
                        specialist_signals=sigs,
                        fold_id="W1" if idx < 20 else "W2",
                    )
                )
        specs_single = (
            oc.SpecialistSpec(
                name="sig_a",
                group="patterns",
                evidence_ids=("offers", "a"),
                common_cause_ids=("offer_flow",),
            ),
            oc.SpecialistSpec(
                name="sig_b",
                group="patterns",
                evidence_ids=("offers", "b"),
                common_cause_ids=("offer_flow",),
            ),
        )
        specs_cloned = specs_single + tuple(
            oc.SpecialistSpec(
                name=f"sig_a_clone_{k}",
                group="patterns",
                evidence_ids=("offers", "a"),
                common_cause_ids=("offer_flow",),
            )
            for k in range(6)
        )
        comb = oc.DeskOOFCombiner("BUBBLE")
        fit_1x = comb.fit(
            rows_single,
            fit_cutoff_epoch=CUTOFF,
            specialists=specs_single,
            embargo_seconds=EMBARGO,
        )
        fit_7x = comb.fit(
            rows_cloned,
            fit_cutoff_epoch=CUTOFF,
            specialists=specs_cloned,
            embargo_seconds=EMBARGO,
        )
        # Distinct vectors sharing evidence_ids=("offers",) remain separate clusters.
        self.assertEqual(len(fit_1x.clusters), 2)
        self.assertEqual(len(fit_7x.clusters), 2)
        res_1x = comb.predict(
            fit_1x,
            origin_epoch=ORIGIN,
            baseline_p50_bps=0.0,
            baseline_sigma_bps=10.0,
            specialist_signals={"sig_a": 5.0, "sig_b": -3.0},
            cycle=make_cycle(),
            decision=make_decision(),
        )
        res_7x = comb.predict(
            fit_7x,
            origin_epoch=ORIGIN,
            baseline_p50_bps=0.0,
            baseline_sigma_bps=10.0,
            specialist_signals={
                "sig_a": 5.0,
                "sig_b": -3.0,
                **{f"sig_a_clone_{k}": 5.0 for k in range(6)},
            },
            cycle=make_cycle(),
            decision=make_decision(),
        )
        self.assertAlmostEqual(res_1x.p50_bps, res_7x.p50_bps, places=10)

    def test_engine_b_cutoff_age_and_time_weighted_inversion(self):
        # ch1 = log1p(cutoff_epoch - row.epoch) / _LOG_AGE_SCALE -> older rows have larger ch1
        events = [
            oe.OfferEngineEvent(
                occurred_epoch=ORIGIN - offset,
                effective_known_epoch=ORIGIN - offset,
                source_sequence=idx,
                event_id=f"ev-{idx}",
                side="BUY" if idx == 0 else "SELL",
                price_toman=110_050_000.0 if idx == 0 else 110_000_000.0,
                quantity=2.0,
                submarket="TOMORROW",
                paper_kind="PAPER_NORMAL",
                gap=50_000.0,
                gap_previous=0.0,
                state_current="CROSS",
                state_previous="OPEN",
                motion="ADVANCE",
                availability="BOTH",
            )
            for idx, offset in enumerate((840, 120, 2, 0))
        ]
        out = oe.extract_engine_b_features(events, cutoff_epoch=ORIGIN)
        ch1 = [float(out.matrix[-4 + i][1]) for i in range(4)]
        self.assertGreater(ch1[0], ch1[1])
        self.assertGreater(ch1[1], ch1[2])
        self.assertEqual(ch1[3], 0.0)

        # ch25 = causal time-weighted inverted fraction over last <= 300s
        def _inv_frac(inv_duration_sec: int) -> float:
            start = ORIGIN - 300
            ev_list = [
                oe.OfferEngineEvent(
                    occurred_epoch=start,
                    effective_known_epoch=start,
                    source_sequence=1,
                    event_id="b1",
                    side="BUY",
                    price_toman=110_100_000.0,
                    quantity=2.0,
                    submarket="TOMORROW",
                    paper_kind="PAPER_NORMAL",
                    availability="BOTH",
                ),
                oe.OfferEngineEvent(
                    occurred_epoch=ORIGIN - inv_duration_sec,
                    effective_known_epoch=ORIGIN - inv_duration_sec,
                    source_sequence=2,
                    event_id="s1",
                    side="SELL",
                    price_toman=110_000_000.0,
                    quantity=2.0,
                    submarket="TOMORROW",
                    paper_kind="PAPER_NORMAL",
                    availability="BOTH",
                ),
            ]
            res = oe.extract_engine_b_features(ev_list, cutoff_epoch=ORIGIN)
            return float(res.matrix[-1][25])

        f5, f80, f240 = _inv_frac(5), _inv_frac(80), _inv_frac(240)
        self.assertLess(f5, f80)
        self.assertLess(f80, f240)
        self.assertGreater(f240, 0.70)

    def test_oof_combiner_flattens_shared_lineage_keys_across_groups(self):
        rows = [
            oc.SpecialistTrainingRow(
                500000,
                500100,
                0.0,
                5.0,
                {"sig_off_core": 4.0, "sig_off_pat": 1.0},
            ),
            oc.SpecialistTrainingRow(
                600000,
                600100,
                0.0,
                1.0,
                {"sig_off_core": -2.0, "sig_off_pat": 3.0},
            ),
            oc.SpecialistTrainingRow(
                700000,
                700100,
                0.0,
                -3.0,
                {"sig_off_core": 1.0, "sig_off_pat": -4.0},
            ),
        ]
        combiner = oc.DeskOOFCombiner("BUBBLE")
        fit = combiner.fit(
            rows,
            fit_cutoff_epoch=ORIGIN + EMBARGO,
            specialists=[
                oc.SpecialistSpec(
                    "sig_off_core",
                    group="core",
                    evidence_ids=("offers", "core"),
                    common_cause_ids=(),
                ),
                oc.SpecialistSpec(
                    "sig_off_pat",
                    group="patterns",
                    evidence_ids=("offers", "pat"),
                    common_cause_ids=(),
                ),
            ],
            group_weight_caps={"patterns": 0.45},
            total_weight_cap=1.0,
            lam=1.0,
        )
        self.assertEqual(len(fit.clusters), 2)
        self.assertLessEqual(fit.weights[0] + fit.weights[1], 0.45 + 1e-9)
        self.assertGreater(fit.weights[0] + fit.weights[1], 0.30)


if __name__ == "__main__":
    unittest.main()

