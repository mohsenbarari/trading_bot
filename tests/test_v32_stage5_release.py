"""Stage 5 holdout-release evidence tests (pure stdlib, no incumbent imports)."""

from __future__ import annotations

import ast
import hashlib
import json
import math
import os
from pathlib import Path
import random
import sqlite3
import subprocess
import sys
import tempfile
import unittest

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from core.market_intelligence.pod_v32 import stage5_release as release  # noqa: E402

MODULE_PATH = (
    REPO_ROOT
    / "core"
    / "market_intelligence"
    / "pod_v32"
    / "stage5_release.py"
)
HOLDOUT_START = 1797000000
TRAINING_CUTOFF = HOLDOUT_START - 86400
BASE_TOMAN = 112000000.0
REGIME = "TEHRAN_OPEN|HERAT_OPEN|XAU_OPEN"


def _quantiles(center: float, half: float) -> dict[str, float]:
    return {
        "P10": center - half,
        "P25": center - half * 0.5,
        "P50": center,
        "P75": center + half * 0.5,
        "P90": center + half,
    }


def _probs(realized_class: str = "UP") -> dict[str, float]:
    mapping = {"UP": 0.0, "RANGE": 0.0, "DOWN": 0.0}
    mapping[realized_class] = 0.8
    for label in mapping:
        if label != realized_class:
            mapping[label] = 0.1
    return mapping


def make_anchor(
    anchor_id: str = "a1",
    *,
    horizon: int = 60,
    session: str = "sess-000",
    cluster: str = "",
    origin: int = HOLDOUT_START + 60,
    realized_return_bps: float = 0.0,
    realized_class: str = "UP",
    inside: bool = True,
    active: bool = True,
    pred_error: float = 500.0,
    raw_error: float = 0.0,
    energy: float = 0.01,
    regime: str = REGIME,
    scheduled: bool = True,
) -> release.HoldoutAnchorRecord:
    realized_toman = BASE_TOMAN + realized_return_bps * 1000.0
    if inside:
        policy_quantiles = _quantiles(0.0, 100.0)
        raw_quantiles = _quantiles(0.0, 500.0)
    else:
        policy_quantiles = _quantiles(realized_return_bps + 200.0, 50.0)
        raw_quantiles = _quantiles(realized_return_bps + 800.0, 50.0)
    return release.HoldoutAnchorRecord(
        anchor_id=anchor_id,
        origin_epoch=origin,
        horizon_minutes=horizon,
        tehran_session_id=session,
        event_cluster_id=cluster,
        venue_regime=regime,
        is_scheduled=scheduled,
        realized_abshodeh_toman=realized_toman,
        realized_return_bps=realized_return_bps,
        realized_class=realized_class,
        raw_pred_toman=realized_toman + raw_error,
        raw_quantiles_bps=raw_quantiles,
        raw_probs=_probs(realized_class),
        raw_energy_score_bps=energy,
        policy_active_call=active,
        policy_pred_toman=realized_toman + pred_error,
        policy_quantiles_bps=policy_quantiles,
        policy_probs=_probs(realized_class),
        policy_energy_score_bps=energy,
    )


def comparator_variant(
    anchor: release.HoldoutAnchorRecord,
    *,
    pred_error: float = 20500.0,
    energy: float = 2.0,
) -> release.HoldoutAnchorRecord:
    realized = anchor.realized_abshodeh_toman
    return release.HoldoutAnchorRecord(
        anchor_id=anchor.anchor_id,
        origin_epoch=anchor.origin_epoch,
        horizon_minutes=anchor.horizon_minutes,
        tehran_session_id=anchor.tehran_session_id,
        event_cluster_id=anchor.event_cluster_id,
        venue_regime=anchor.venue_regime,
        is_scheduled=anchor.is_scheduled,
        realized_abshodeh_toman=realized,
        realized_return_bps=anchor.realized_return_bps,
        realized_class=anchor.realized_class,
        raw_pred_toman=realized + pred_error,
        raw_quantiles_bps=_quantiles(0.0, 400.0),
        raw_probs={"UP": 0.2, "RANGE": 0.4, "DOWN": 0.4},
        raw_energy_score_bps=energy,
        policy_active_call=anchor.policy_active_call,
        policy_pred_toman=realized + pred_error,
        policy_quantiles_bps=_quantiles(0.0, 400.0),
        policy_probs={"UP": 0.2, "RANGE": 0.4, "DOWN": 0.4},
        policy_energy_score_bps=energy,
    )

def build_anchors(
    *,
    horizons=(30, 60, 240),
    sessions: int = 40,
    per_session: int = 2,
    abstain_every: int = 5,
    outside_every: int = 5,
    pred_error: float = 500.0,
    energy: float = 0.01,
    cluster_prefix: str = "cluster",
    regime: str = REGIME,
    realized_return_bps: float = 0.0,
) -> list[release.HoldoutAnchorRecord]:
    anchors: list[release.HoldoutAnchorRecord] = []
    for horizon in horizons:
        for sess in range(sessions):
            for index in range(per_session):
                ordinal = sess * per_session + index
                anchors.append(
                    make_anchor(
                        anchor_id=f"anchor-{horizon}-{sess:03d}-{index}",
                        horizon=horizon,
                        session=f"sess-{sess:03d}",
                        cluster=f"{cluster_prefix}-{horizon}-{sess:03d}-{index}",
                        # ``P0-01``: each session must land on its own distinct
                        # Tehran calendar date, never 40 names inside 63 minutes.
                        origin=HOLDOUT_START + sess * 86400 + 60,
                        realized_return_bps=realized_return_bps,
                        active=(ordinal % abstain_every != 0),
                        inside=(ordinal % outside_every != 0),
                        pred_error=pred_error,
                        energy=energy,
                        regime=regime,
                        scheduled=(ordinal % 2 == 0),
                    )
                )
    return anchors


def comparators_for(
    anchors,
    *,
    names=release.REQUIRED_COMPARATOR_NAMES,
    pred_error: float = 20500.0,
    energy: float = 2.0,
):
    return {
        name: tuple(
            comparator_variant(anchor, pred_error=pred_error, energy=energy)
            for anchor in anchors
        )
        for name in names
    }


def holdout_metadata(
    *,
    training_cutoff: int = TRAINING_CUTOFF,
    holdout_start: int = HOLDOUT_START,
    used_train_origin_ids=("train-origin-1",),
    used_train_session_ids=("train-session-1",),
    used_train_cluster_ids=("train-cluster-1",),
    used_selection_origin_ids=("select-origin-1",),
    used_selection_session_ids=("select-session-1",),
    used_selection_cluster_ids=("select-cluster-1",),
    used_calibration_origin_ids=("calib-origin-1",),
    used_calibration_session_ids=("calib-session-1",),
    used_calibration_cluster_ids=("calib-cluster-1",),
) -> release.HoldoutAuditMetadata:
    return release.HoldoutAuditMetadata(
        training_cutoff_epoch=training_cutoff,
        holdout_start_epoch=holdout_start,
        used_train_origin_ids=frozenset(used_train_origin_ids),
        used_train_session_ids=frozenset(used_train_session_ids),
        used_train_cluster_ids=frozenset(used_train_cluster_ids),
        used_selection_origin_ids=frozenset(used_selection_origin_ids),
        used_selection_session_ids=frozenset(used_selection_session_ids),
        used_selection_cluster_ids=frozenset(used_selection_cluster_ids),
        used_calibration_origin_ids=frozenset(used_calibration_origin_ids),
        used_calibration_session_ids=frozenset(used_calibration_session_ids),
        used_calibration_cluster_ids=frozenset(used_calibration_cluster_ids),
    )


def operational_snapshot(
    samples=(10.0, 20.0, 30.0, 40.0, 50.0, 60.0, 70.0, 80.0),
    *,
    scope: str = release.LATENCY_SCOPE_INCREMENTAL_BUS,
    readiness: float = 5.0,
    rss: float = 200.0,
    backlog: int = 0,
    breaches: int = 0,
    p50=None,
    p95=None,
    p99=None,
):
    samples = tuple(float(value) for value in samples)
    return release.OperationalMetricsSnapshot(
        latency_scope=scope,
        latency_samples_ms=samples,
        p50_ms=(
            release.compute_percentile(samples, 0.50) if p50 is None else p50
        ),
        p95_ms=(
            release.compute_percentile(samples, 0.95) if p95 is None else p95
        ),
        p99_ms=(
            release.compute_percentile(samples, 0.99) if p99 is None else p99
        ),
        full_readiness_sec=readiness,
        peak_rss_mb=rss,
        backlog_count=backlog,
        deadline_breach_count=breaches,
    )


def valid_bundle(**overrides) -> release.LiveEvidenceBundle:
    anchors = build_anchors()
    kwargs = dict(
        bundle_id="bundle-live-valid",
        bundle_kind=release.BUNDLE_KIND_LIVE_SOAK,
        is_live_shadow_soak=True,
        owner_promotion_authorized=True,
        live_shadow_soak_sessions=40,
        holdout_metadata=holdout_metadata(),
        candidate_anchors=tuple(anchors),
        comparator_anchors_by_name=comparators_for(anchors),
        operational_snapshot=operational_snapshot(),
        rollback_route_a_passed=True,
        rollback_route_b_passed=True,
        n_bootstrap=400,
        bundle_origin=release.BUNDLE_ORIGIN_SHADOW_LEDGER,
        git_commit_sha="a" * 40,
        ledger_digest_sha256="b" * 64,
    )
    kwargs.update(overrides)
    return release.LiveEvidenceBundle(**kwargs)


def owner_approval_for(
    bundle: release.LiveEvidenceBundle,
    *,
    bundle_sha256: str = "c" * 64,
    authorized: bool = True,
    **overrides,
) -> release.OwnerPromotionApproval:
    values = dict(
        bundle_id=bundle.bundle_id,
        bundle_sha256=bundle_sha256,
        git_commit_sha=bundle.git_commit_sha,
        approved_by="owner",
        approved_epoch=HOLDOUT_START + 40 * 86400,
        authorized=authorized,
    )
    values.update(overrides)
    return release.OwnerPromotionApproval(**values)

class V32Stage5ReleaseEvidenceTests(unittest.TestCase):
    """Pre-registered metric, holdout, bootstrap, operational and gate evidence."""

    def test_abshodeh_mae_toman_exact_formula(self):
        records = [
            make_anchor("a1", pred_error=300.0, raw_error=100.0),
            make_anchor("a2", pred_error=700.0, raw_error=500.0),
        ]
        self.assertAlmostEqual(
            release.compute_abshodeh_mae_toman(records, use_policy=True), 500.0
        )
        self.assertAlmostEqual(
            release.compute_abshodeh_mae_toman(records, use_policy=False), 300.0
        )
        with self.assertRaises(ValueError):
            release.compute_abshodeh_mae_toman([], use_policy=True)

    def test_winkler_80_inside_equals_width(self):
        self.assertAlmostEqual(release.compute_winkler_80_bps(0.0, -10.0, 20.0), 30.0)
        self.assertAlmostEqual(release.compute_winkler_80_bps(-10.0, -10.0, 20.0), 30.0)
        self.assertAlmostEqual(release.compute_winkler_80_bps(20.0, -10.0, 20.0), 30.0)

    def test_winkler_80_below_and_above_exact_penalties(self):
        # y below P10: width + 10 * (P10 - y)
        self.assertAlmostEqual(
            release.compute_winkler_80_bps(-30.0, -10.0, 20.0), 30.0 + 10.0 * 20.0
        )
        # y above P90: width + 10 * (y - P90)
        self.assertAlmostEqual(
            release.compute_winkler_80_bps(40.0, -10.0, 20.0), 30.0 + 10.0 * 20.0
        )

    def test_brier_3class_exact(self):
        probs = {"UP": 0.8, "RANGE": 0.1, "DOWN": 0.1}
        self.assertAlmostEqual(release.compute_brier_3class(probs, "UP"), 0.06)
        self.assertAlmostEqual(release.compute_brier_3class(probs, "DOWN"), 1.46)

    def test_ece_perfect_calibration_and_confidence_one_edge(self):
        perfect = [({"UP": 1.0, "RANGE": 0.0, "DOWN": 0.0}, "UP")] * 4
        self.assertAlmostEqual(release.compute_ece_3class(perfect), 0.0)
        wrong_confident = [({"UP": 1.0, "RANGE": 0.0, "DOWN": 0.0}, "DOWN")]
        self.assertAlmostEqual(release.compute_ece_3class(wrong_confident), 1.0)
        mixed = [
            ({"UP": 0.7, "RANGE": 0.2, "DOWN": 0.1}, "UP"),
            ({"UP": 0.7, "RANGE": 0.2, "DOWN": 0.1}, "RANGE"),
        ]
        self.assertAlmostEqual(release.compute_ece_3class(mixed), 0.2)

    def test_energy_score_finite_non_negative_validation(self):
        with self.assertRaises(ValueError):
            make_anchor("neg", energy=-1.0)
        with self.assertRaises(ValueError):
            make_anchor("nan", energy=float("nan"))
        bundle = release.compute_horizon_metrics(
            [make_anchor("a", energy=2.0), make_anchor("b", energy=4.0)],
            use_policy=True,
        )
        self.assertAlmostEqual(bundle.energy_score_bps, 3.0)

    def test_holdout_anchor_rejects_invalid_probabilities(self):
        anchor = make_anchor("prob")
        payload = anchor.to_dict()
        payload["policy_probs"] = {"UP": 0.5, "RANGE": 0.5, "DOWN": 0.5}
        with self.assertRaises(release.ContractViolation) as raised:
            release.HoldoutAnchorRecord.from_dict(payload)
        self.assertEqual(raised.exception.code, "INVALID_PROBABILITIES")
        payload["policy_probs"] = {"UP": 0.5, "RANGE": 0.5}
        with self.assertRaises(release.ContractViolation):
            release.HoldoutAnchorRecord.from_dict(payload)
        payload["policy_probs"] = {"UP": 1.2, "RANGE": -0.2, "DOWN": 0.0}
        with self.assertRaises(release.ContractViolation):
            release.HoldoutAnchorRecord.from_dict(payload)

    def test_holdout_anchor_rejects_invalid_quantiles(self):
        anchor = make_anchor("quant")
        payload = anchor.to_dict()
        payload["raw_quantiles_bps"] = {"P10": 5.0, "P90": -5.0}
        with self.assertRaises(release.ContractViolation):
            release.HoldoutAnchorRecord.from_dict(payload)
        payload["raw_quantiles_bps"] = {
            "P10": 10.0,
            "P25": 0.0,
            "P50": 1.0,
            "P75": 2.0,
            "P90": 3.0,
        }
        with self.assertRaises(release.ContractViolation) as raised:
            release.HoldoutAnchorRecord.from_dict(payload)
        self.assertEqual(raised.exception.code, "QUANTILE_ORDER")

    def test_holdout_anchor_rejects_bad_class_and_types(self):
        with self.assertRaises(release.ContractViolation) as raised:
            make_anchor("bad-class", realized_class="SIDEWAYS")
        self.assertEqual(raised.exception.code, "INVALID_OUTCOME_CLASS")
        with self.assertRaises(TypeError):
            make_anchor("bad-bool", active=1)
        with self.assertRaises(ValueError):
            make_anchor("bad-horizon", horizon=45)

    def test_holdout_anchor_round_trip(self):
        anchor = make_anchor("round-trip", realized_return_bps=12.5)
        restored = release.HoldoutAnchorRecord.from_dict(
            json.loads(json.dumps(anchor.to_dict()))
        )
        self.assertEqual(restored, anchor)
        self.assertEqual(dict(restored.raw_probs), dict(anchor.raw_probs))

    def test_three_view_disclosure_separates_views(self):
        records = [
            make_anchor("good-1", active=True, pred_error=200.0, inside=True),
            make_anchor("good-2", active=True, pred_error=200.0, inside=True),
            make_anchor(
                "bad-fallback",
                active=False,
                pred_error=900000.0,
                inside=False,
                raw_error=900000.0,
            ),
            make_anchor(
                "raw-bad",
                active=True,
                pred_error=200.0,
                raw_error=400000.0,
                inside=True,
            ),
        ]
        disclosure = release.build_three_view_disclosure(records, 60)
        self.assertEqual(disclosure.total_anchor_count, 4)
        self.assertEqual(disclosure.active_anchor_count, 3)
        self.assertAlmostEqual(disclosure.abstention_rate, 0.25)
        self.assertEqual(disclosure.active_call_coverage.anchor_count, 3)
        self.assertLess(
            disclosure.active_call_coverage.abshodeh_mae_toman,
            disclosure.deployed_policy_with_fallback.abshodeh_mae_toman,
        )
        self.assertGreater(
            disclosure.raw_unmasked_forecast.abshodeh_mae_toman,
            disclosure.deployed_policy_with_fallback.abshodeh_mae_toman,
        )
        self.assertAlmostEqual(
            disclosure.raw_unmasked_forecast.coverage_80,
            disclosure.deployed_policy_with_fallback.coverage_80,
        )

    def test_three_view_zero_active_calls_is_none(self):
        records = [
            make_anchor("idle-1", active=False, pred_error=400.0),
            make_anchor("idle-2", active=False, pred_error=600.0),
        ]
        disclosure = release.build_three_view_disclosure(records, 60)
        self.assertIsNone(disclosure.active_call_coverage)
        self.assertEqual(disclosure.active_anchor_count, 0)
        self.assertAlmostEqual(disclosure.abstention_rate, 1.0)
        self.assertEqual(
            disclosure.deployed_policy_with_fallback.anchor_count, 2
        )

    def test_three_view_empty_horizon_rejected(self):
        with self.assertRaises(release.ContractViolation) as raised:
            release.build_three_view_disclosure([make_anchor("h", horizon=30)], 60)
        self.assertEqual(raised.exception.code, "EMPTY_HORIZON_RECORDS")
        with self.assertRaises(ValueError):
            release.compute_horizon_metrics([], use_policy=True)

    def test_anti_cherry_picking_active_subset_cannot_hide_abstention(self):
        records = []
        for index in range(40):
            active = index < 10
            records.append(
                make_anchor(
                    f"cherry-{index:02d}",
                    horizon=60,
                    session=f"sess-{index:03d}",
                    active=active,
                    inside=active,
                    pred_error=100.0 if active else 500000.0,
                )
            )
        disclosure = release.build_three_view_disclosure(records, 60)
        self.assertAlmostEqual(disclosure.abstention_rate, 0.75)
        self.assertLess(
            disclosure.active_call_coverage.abshodeh_mae_toman, 1000.0
        )
        self.assertGreater(
            disclosure.deployed_policy_with_fallback.abshodeh_mae_toman, 100000.0
        )
        bundle = valid_bundle(
            candidate_anchors=tuple(records),
            comparator_anchors_by_name={
                name: tuple(records) for name in release.REQUIRED_COMPARATOR_NAMES
            },
        )
        verdict = release.evaluate_release_gate(bundle)
        self.assertFalse(verdict.passed)
        self.assertIn("ABSTENTION_RATE_EXCEEDED:60", verdict.violations)
        self.assertIn("COVERAGE_80_OUT_OF_BOUNDS:60", verdict.violations)

    def test_horizon_metrics_includes_winkler_width_brier_ece(self):
        bundle = release.compute_horizon_metrics(
            [make_anchor("m1"), make_anchor("m2", inside=False)],
            use_policy=True,
        )
        self.assertAlmostEqual(bundle.coverage_80, 0.5)
        self.assertGreater(bundle.width_80_bps, 0.0)
        self.assertGreater(bundle.winkler_80_bps, bundle.width_80_bps)
        self.assertGreater(bundle.brier_3class, 0.0)
        self.assertGreaterEqual(bundle.ece, 0.0)
        self.assertAlmostEqual(bundle.abstention_rate, 0.0)
        self.assertEqual(bundle.anchor_count, 2)

    def test_holdout_embargo_24h_violation(self):
        anchors = build_anchors(horizons=(60,), sessions=40, per_session=1)
        metadata = holdout_metadata(training_cutoff=HOLDOUT_START - 86399)
        with self.assertRaises(release.ContractViolation) as raised:
            release.validate_holdout_integrity(anchors, metadata)
        self.assertEqual(raised.exception.code, "HOLDOUT_EMBARGO_VIOLATION")
        summary = release.validate_holdout_integrity(
            anchors, holdout_metadata()
        )
        self.assertEqual(summary.embargo_gap_seconds, 86400)

    def test_holdout_pre_embargo_anchor_rejected(self):
        anchors = build_anchors(horizons=(60,), sessions=40, per_session=1)
        early = make_anchor(
            "early-anchor", horizon=60, origin=HOLDOUT_START - 1
        )
        with self.assertRaises(release.ContractViolation) as raised:
            release.validate_holdout_integrity(
                [*anchors, early], holdout_metadata()
            )
        self.assertEqual(raised.exception.code, "HOLDOUT_PRE_EMBARGO_ANCHOR")

    def test_holdout_contamination_origin_id(self):
        anchors = build_anchors(horizons=(60,), sessions=40, per_session=1)
        with self.assertRaises(release.ContractViolation) as raised:
            release.validate_holdout_integrity(
                anchors,
                holdout_metadata(used_selection_origin_ids=(anchors[0].anchor_id,)),
            )
        self.assertEqual(raised.exception.code, "HOLDOUT_CONTAMINATION")

    def test_holdout_contamination_session_id(self):
        anchors = build_anchors(horizons=(60,), sessions=40, per_session=1)
        with self.assertRaises(release.ContractViolation) as raised:
            release.validate_holdout_integrity(
                anchors,
                holdout_metadata(used_train_session_ids=("sess-000",)),
            )
        self.assertEqual(raised.exception.code, "HOLDOUT_CONTAMINATION")

    def test_holdout_contamination_cluster_across_splits(self):
        anchors = build_anchors(horizons=(60,), sessions=40, per_session=1)
        for kwargs in (
            {"used_train_cluster_ids": (anchors[0].event_cluster_id,)},
            {"used_selection_cluster_ids": (anchors[1].event_cluster_id,)},
            {"used_calibration_cluster_ids": (anchors[2].event_cluster_id,)},
        ):
            with self.assertRaises(release.ContractViolation) as raised:
                release.validate_holdout_integrity(anchors, holdout_metadata(**kwargs))
            self.assertEqual(raised.exception.code, "HOLDOUT_CONTAMINATION")
        empty_cluster = make_anchor(
            "no-cluster", horizon=60, origin=HOLDOUT_START + 60, cluster=""
        )
        release.validate_holdout_integrity(
            [empty_cluster], holdout_metadata()
        )

    def test_holdout_integrity_summary_counts_sessions_and_slices(self):
        anchors = build_anchors(horizons=(60,), sessions=40, per_session=2)
        summary = release.validate_holdout_integrity(anchors, holdout_metadata())
        self.assertEqual(summary.independent_session_count, 40)
        self.assertEqual(summary.total_anchor_count, 80)
        self.assertEqual(
            summary.scheduled_anchor_count + summary.conditional_anchor_count, 80
        )
        self.assertGreater(summary.scheduled_anchor_count, 0)
        self.assertGreater(summary.conditional_anchor_count, 0)
        self.assertGreaterEqual(
            summary.earliest_origin_epoch, HOLDOUT_START
        )
        self.assertLessEqual(summary.earliest_origin_epoch, summary.latest_origin_epoch)

    def test_holdout_and_live_soak_thresholds_are_separate(self):
        self.assertEqual(release.MIN_HOLDOUT_INDEPENDENT_SESSIONS, 40)
        self.assertEqual(release.MIN_LIVE_SHADOW_SOAK_SESSIONS, 40)
        self.assertEqual(release.MIN_HOLDOUT_EMBARGO_SEC, 86400)
        anchors = build_anchors(horizons=(60,), sessions=40, per_session=1)
        bundle = valid_bundle(
            candidate_anchors=tuple(anchors),
            comparator_anchors_by_name=comparators_for(anchors),
            live_shadow_soak_sessions=39,
        )
        verdict = release.evaluate_release_gate(bundle)
        self.assertIn("INSUFFICIENT_LIVE_SOAK_SESSIONS", verdict.violations)
        self.assertNotIn("INSUFFICIENT_HOLDOUT_SESSIONS", verdict.violations)

    def test_regime_slice_support_40_and_120(self):
        stage1 = build_anchors(
            horizons=(60,),
            sessions=40,
            per_session=1,
            regime="TEHRAN_OPEN|HERAT_CLOSED|XAU_OPEN",
            cluster_prefix="stage1",
        )
        stage2 = build_anchors(
            horizons=(240,),
            sessions=120,
            per_session=1,
            regime="TEHRAN_OPEN|HERAT_OPEN|XAU_OPEN",
            cluster_prefix="stage2",
        )
        slices = release.evaluate_regime_slice_support(stage1 + stage2)
        by_regime = {(item.horizon_minutes, item.venue_regime): item for item in slices}
        first = by_regime[(60, "TEHRAN_OPEN|HERAT_CLOSED|XAU_OPEN")]
        second = by_regime[(240, "TEHRAN_OPEN|HERAT_OPEN|XAU_OPEN")]
        self.assertTrue(first.meets_stage1_40)
        self.assertFalse(first.meets_stage2_120)
        self.assertTrue(second.meets_stage1_40)
        self.assertTrue(second.meets_stage2_120)
        self.assertEqual(second.session_count, 120)
        self.assertEqual(first.anchor_count, 40)

    def test_duplicate_bars_in_one_session_do_not_inflate_slices(self):
        anchors = [
            make_anchor(f"dup-{index}", horizon=60, session="same-session")
            for index in range(50)
        ]
        slices = release.evaluate_regime_slice_support(anchors)
        self.assertEqual(len(slices), 1)
        self.assertEqual(slices[0].session_count, 1)
        self.assertEqual(slices[0].anchor_count, 50)
        self.assertFalse(slices[0].meets_stage1_40)
        self.assertFalse(slices[0].meets_stage2_120)

    def test_bootstrap_rejects_unpaired_anchor_sets(self):
        candidate = [make_anchor("a"), make_anchor("b")]
        comparator = [make_anchor("a"), make_anchor("c")]
        with self.assertRaises(release.ContractViolation) as raised:
            release.blocked_paired_bootstrap_ci(
                candidate,
                comparator,
                metric_name="abshodeh_mae_toman",
                comparator_name="B0_zero",
            )
        self.assertEqual(raised.exception.code, "UNPAIRED_HOLDOUT_COMPARISON")
        mismatched = [make_anchor("a", horizon=30), make_anchor("b")]
        with self.assertRaises(release.ContractViolation):
            release.blocked_paired_bootstrap_ci(
                candidate,
                mismatched,
                metric_name="abshodeh_mae_toman",
                comparator_name="B0_zero",
            )
        with self.assertRaises(ValueError):
            release.blocked_paired_bootstrap_ci(
                candidate,
                candidate,
                metric_name="not_a_metric",
                comparator_name="B0_zero",
            )
        with self.assertRaises(ValueError):
            release.blocked_paired_bootstrap_ci(
                candidate,
                candidate,
                metric_name="abshodeh_mae_toman",
                comparator_name="B0_zero",
                n_bootstrap=10,
            )

    def test_bootstrap_rejects_insufficient_blocks(self):
        candidate = [
            make_anchor("a", session="same-session"),
            make_anchor("b", session="same-session"),
        ]
        with self.assertRaises(release.ContractViolation) as raised:
            release.blocked_paired_bootstrap_ci(
                candidate,
                candidate,
                metric_name="abshodeh_mae_toman",
                comparator_name="H0",
            )
        self.assertEqual(raised.exception.code, "INSUFFICIENT_BOOTSTRAP_BLOCKS")
        # Distinct clusters inside one shared session merge into ONE block.
        clustered = [
            make_anchor("c1", session="same-session", cluster="event-1"),
            make_anchor("c2", session="same-session", cluster="event-2"),
        ]
        with self.assertRaises(release.ContractViolation) as merged:
            release.blocked_paired_bootstrap_ci(
                clustered,
                clustered,
                metric_name="abshodeh_mae_toman",
                comparator_name="H0",
            )
        self.assertEqual(merged.exception.code, "INSUFFICIENT_BOOTSTRAP_BLOCKS")
        # Two independent sessions with distinct clusters stay two blocks.
        independent = [
            make_anchor("d1", session="sess-a", cluster="event-a"),
            make_anchor("d2", session="sess-b", cluster="event-b"),
        ]
        result = release.blocked_paired_bootstrap_ci(
            independent,
            independent,
            metric_name="abshodeh_mae_toman",
            comparator_name="H0",
        )
        self.assertEqual(result.block_count, 2)

    def test_bootstrap_block_union_find_merges_session_and_cluster_graph(self):
        # s1 links A-B (session), c2 links B-C (cluster), s2 links C-D (session).
        anchors = [
            make_anchor("A", session="s1", cluster="c1"),
            make_anchor("B", session="s1", cluster="c2"),
            make_anchor("C", session="s2", cluster="c2"),
            make_anchor("D", session="s2", cluster="c3"),
        ]
        with self.assertRaises(release.ContractViolation) as merged:
            release.blocked_paired_bootstrap_ci(
                anchors,
                anchors,
                metric_name="abshodeh_mae_toman",
                comparator_name="H0",
            )
        self.assertEqual(merged.exception.code, "INSUFFICIENT_BOOTSTRAP_BLOCKS")
        # Removing the cross-session cluster edge yields two independent blocks.
        split = [
            make_anchor("A", session="s1", cluster="c1"),
            make_anchor("B", session="s1", cluster="c9"),
            make_anchor("C", session="s2", cluster="c2"),
            make_anchor("D", session="s2", cluster="c3"),
        ]
        result = release.blocked_paired_bootstrap_ci(
            split,
            split,
            metric_name="abshodeh_mae_toman",
            comparator_name="H0",
        )
        self.assertEqual(result.block_count, 2)
        self.assertAlmostEqual(result.equal_block_point_delta, 0.0)

    def test_bootstrap_block_resampling_honest_vs_naive_bars(self):
        candidate = []
        comparator = []
        for session in range(20):
            good = session < 12
            for index in range(10):
                anchor = make_anchor(
                    f"blk-{session:02d}-{index}",
                    horizon=60,
                    session=f"sess-{session:03d}",
                    cluster="",
                    pred_error=1.0 if good else 200.0,
                )
                candidate.append(anchor)
                comparator.append(
                    comparator_variant(anchor, pred_error=100.0, energy=0.0)
                )
        result = release.blocked_paired_bootstrap_ci(
            candidate,
            comparator,
            metric_name="abshodeh_mae_toman",
            comparator_name="B0_mr",
            n_bootstrap=400,
        )
        self.assertEqual(result.block_count, 20)
        self.assertEqual(result.anchor_count, 200)
        self.assertLess(result.point_delta, 0.0)
        self.assertGreaterEqual(result.ci_upper, 0.0)
        self.assertFalse(result.significant_improvement)
        # Naive i.i.d. bar bootstrap over 200 anchors falsely declares a win.
        deltas = [
            (left.policy_pred_toman - left.realized_abshodeh_toman)
            - (right.policy_pred_toman - right.realized_abshodeh_toman)
            for left, right in zip(candidate, comparator)
        ]
        rng = random.Random(20240101)
        naive = []
        for _ in range(400):
            draws = [deltas[rng.randrange(len(deltas))] for _ in deltas]
            naive.append(math.fsum(draws) / len(draws))
        naive.sort()
        naive_upper = naive[int(math.ceil(0.975 * len(naive))) - 1]
        self.assertLess(naive_upper, 0.0)

    def test_bootstrap_runs_all_five_required_comparators(self):
        self.assertEqual(
            release.REQUIRED_COMPARATOR_NAMES,
            ("B0_zero", "B0_mr", "H0", "X0", "V3.1"),
        )
        anchors = build_anchors(horizons=(60,), sessions=40, per_session=1)
        comparators = comparators_for(anchors)
        for name in release.REQUIRED_COMPARATOR_NAMES:
            result = release.blocked_paired_bootstrap_ci(
                anchors,
                comparators[name],
                metric_name="abshodeh_mae_toman",
                comparator_name=name,
                n_bootstrap=80,
            )
            self.assertEqual(result.comparator_name, name)
            self.assertEqual(result.block_count, 40)
            self.assertTrue(result.significant_improvement)
            self.assertLess(result.ci_upper, 0.0)

    def test_bootstrap_deterministic_seed_is_repeatable(self):
        anchors = build_anchors(horizons=(60,), sessions=40, per_session=1)
        comparators = comparators_for(anchors)
        first = release.blocked_paired_bootstrap_ci(
            anchors,
            comparators["X0"],
            metric_name="energy_score_bps",
            comparator_name="X0",
            n_bootstrap=120,
        )
        second = release.blocked_paired_bootstrap_ci(
            anchors,
            comparators["X0"],
            metric_name="energy_score_bps",
            comparator_name="X0",
            n_bootstrap=120,
        )
        self.assertEqual(first.seed_hex, second.seed_hex)
        self.assertEqual(first.ci_lower, second.ci_lower)
        self.assertEqual(first.ci_upper, second.ci_upper)
        self.assertLess(first.point_delta, 0.0)
        self.assertTrue(first.significant_improvement)

    def test_compute_percentile_nearest_rank(self):
        values = [5.0, 1.0, 4.0, 2.0, 3.0]
        self.assertEqual(release.compute_percentile(values, 0.50), 3.0)
        self.assertEqual(release.compute_percentile(values, 1.0), 5.0)
        self.assertEqual(release.compute_percentile(values, 0.20), 1.0)
        with self.assertRaises(ValueError):
            release.compute_percentile([], 0.5)
        with self.assertRaises(ValueError):
            release.compute_percentile(values, 0.0)
        with self.assertRaises(ValueError):
            release.compute_percentile([float("nan")], 0.5)

    def test_operational_scope_mismatch_rejected(self):
        snapshot = operational_snapshot(
            samples=(883.0,), scope="FULL_PIPELINE_BUS_TOTAL"
        )
        verdict = release.OperationalBoundsEvaluator().evaluate(snapshot)
        self.assertFalse(verdict.ok)
        self.assertIn("AMBIGUOUS_LATENCY_SCOPE", verdict.violations)
        self.assertIn("INCREMENTAL_BUS_P99_EXCEEDED", verdict.violations)

    def test_operational_summary_sample_mismatch_rejected(self):
        snapshot = operational_snapshot(
            samples=(10.0, 20.0, 30.0, 40.0), p50=999.0
        )
        verdict = release.OperationalBoundsEvaluator().evaluate(snapshot)
        self.assertFalse(verdict.ok)
        self.assertIn("LATENCY_SUMMARY_SAMPLE_MISMATCH", verdict.violations)
        clean = operational_snapshot()
        self.assertTrue(release.OperationalBoundsEvaluator().evaluate(clean).ok)

    def test_operational_p99_250ms_rejects_legacy_883ms(self):
        legacy = [883.0] * 99 + [10.0]
        snapshot = operational_snapshot(samples=legacy)
        verdict = release.OperationalBoundsEvaluator().evaluate(snapshot)
        self.assertFalse(verdict.ok)
        self.assertIn("INCREMENTAL_BUS_P99_EXCEEDED", verdict.violations)
        self.assertGreater(
            verdict.actual_p99_ms, release.TARGET_INCREMENTAL_BUS_P99_MS
        )
        self.assertEqual(release.LEGACY_FULL_BUS_REFERENCE_MS, 883.0)

    def test_operational_readiness_rss_backlog_bounds(self):
        evaluator = release.OperationalBoundsEvaluator()
        cases = (
            (operational_snapshot(readiness=61.0), "FULL_READINESS_EXCEEDED"),
            (operational_snapshot(rss=513.0), "RSS_BOUND_EXCEEDED"),
            (operational_snapshot(backlog=1), "BACKLOG_EXCEEDED"),
        )
        for snapshot, code in cases:
            verdict = evaluator.evaluate(snapshot)
            self.assertFalse(verdict.ok)
            self.assertIn(code, verdict.violations)

    def test_operational_deadline_breach_rejected(self):
        snapshot = operational_snapshot(breaches=2)
        verdict = release.OperationalBoundsEvaluator().evaluate(snapshot)
        self.assertFalse(verdict.ok)
        self.assertIn("DEADLINE_BREACH_DETECTED", verdict.violations)

    def test_in_memory_latency_benchmark_is_real(self):
        snapshot, verdict = release.run_in_memory_v32_latency_benchmark(
            iterations=5, num_paths=32
        )
        self.assertEqual(len(snapshot.latency_samples_ms), 5)
        self.assertTrue(all(value > 0.0 for value in snapshot.latency_samples_ms))
        self.assertTrue(snapshot.baseline_samples_ms)
        self.assertTrue(snapshot.candidate_samples_ms)
        self.assertGreater(snapshot.cold_start_sec, 0.0)
        self.assertEqual(snapshot.burst_backlog_peak, 2)
        self.assertEqual(snapshot.backlog_count, 0)
        self.assertEqual(snapshot.deadline_breach_count, 0)
        self.assertLess(snapshot.p99_ms, 250.0)
        self.assertEqual(snapshot.latency_scope, release.LATENCY_SCOPE_INCREMENTAL_BUS)
        self.assertGreater(snapshot.peak_rss_mb, 0.0)
        self.assertLess(snapshot.peak_rss_mb, release.DEFAULT_MAX_RSS_MB)
        self.assertGreater(snapshot.p99_ms, 0.0)
        self.assertTrue(verdict.ok, verdict.violations)
        self.assertEqual(verdict.violations, ())
        strict_snapshot, strict_verdict = release.run_in_memory_v32_latency_benchmark(
            iterations=5, num_paths=16, cycle_deadline_ms=0.0001
        )
        self.assertFalse(strict_verdict.ok)
        self.assertGreater(strict_snapshot.deadline_breach_count, 0)
        self.assertIn("DEADLINE_BREACH_DETECTED", strict_verdict.violations)

    def test_route_a_specialists_collapse_to_baseline_bit_for_bit(self):
        result = release.run_rollback_route_a_disable_specialists()
        self.assertTrue(result.ok(), result.violations)
        self.assertEqual(result.max_abs_diff, 0.0)
        self.assertEqual(result.residual_sum_bps, 0.0)
        self.assertEqual(result.c_d_bps, 0.0)
        self.assertEqual(result.rolled_back_digest, result.canonical_baseline_digest)
        self.assertFalse(result.committee_exposure_applied)
        self.assertTrue(result.committee_parity)
        self.assertGreater(result.specialist_active_diff_bps, 0.0)
        self.assertGreater(result.committee_effect_bps, 0.0)
        self.assertEqual(result.violations, ())
        self.assertEqual(result.writes_outside_sandbox, ())

    def test_route_a_idempotency_and_interruption_recovery(self):
        first = release.run_rollback_route_a_disable_specialists()
        second = release.run_rollback_route_a_disable_specialists()
        self.assertEqual(first.rolled_back_digest, second.rolled_back_digest)
        self.assertTrue(first.idempotent)
        self.assertTrue(first.interruption_recovered)
        no_interrupt = release.run_rollback_route_a_disable_specialists(
            simulate_interruption=False
        )
        self.assertTrue(no_interrupt.interruption_recovered)
        self.assertTrue(no_interrupt.ok(), no_interrupt.violations)

    def test_route_a_specialist_leak_fault_fails_closed(self):
        result = release.run_rollback_route_a_disable_specialists(
            inject_fault="specialist_leak"
        )
        self.assertFalse(result.ok())
        self.assertGreater(result.max_abs_diff, 0.0)
        self.assertIn("ROLLBACK_SPECIALIST_LEAK", result.violations)
        self.assertIn("ROLLED_BACK_DIGEST_DIVERGENCE", result.violations)
        with self.assertRaises(ValueError):
            release.run_rollback_route_a_disable_specialists(inject_fault="other")

    def test_route_b_full_incumbent_fallback_parity(self):
        result = release.run_rollback_route_b_full_incumbent_fallback()
        self.assertTrue(result.ok(), result.violations)
        self.assertTrue(result.bypass_ok)
        self.assertTrue(result.prompt_parity)
        self.assertTrue(result.feedback_parity)
        self.assertTrue(result.store_unchanged)
        self.assertTrue(result.idempotent)
        self.assertTrue(result.interruption_recovered)
        self.assertEqual(result.writes_outside_sandbox, ())
        self.assertEqual(
            result.incumbent_store_sha256_before,
            result.incumbent_store_sha256_after,
        )
        self.assertTrue(result.incumbent_store_sha256_before)
        self.assertEqual(
            set(result.mode_digests),
            {"incumbent", "v32_bypass"},
        )
        for mode in ("incumbent", "v32_bypass"):
            self.assertIn("prompts", result.mode_digests[mode])
            self.assertIn("feedback", result.mode_digests[mode])

    def test_route_b_fault_injections_fail_closed(self):
        incumbent_write = release.run_rollback_route_b_full_incumbent_fallback(
            inject_fault="incumbent_write"
        )
        self.assertFalse(incumbent_write.ok())
        self.assertFalse(incumbent_write.store_unchanged)
        self.assertIn("INCUMBENT_STORE_MUTATED", incumbent_write.violations)
        divergence = release.run_rollback_route_b_full_incumbent_fallback(
            inject_fault="prompt_divergence"
        )
        self.assertFalse(divergence.ok())
        self.assertFalse(divergence.prompt_parity)
        self.assertIn("PROMPT_DIGEST_DIVERGENCE", divergence.violations)
        with self.assertRaises(ValueError):
            release.run_rollback_route_b_full_incumbent_fallback(
                inject_fault="other"
            )

    def test_route_b_uses_external_template_without_mutation(self):
        with tempfile.TemporaryDirectory() as tmp:
            fixture = Path(tmp)
            external = fixture / "incumbent.db"
            release._create_incumbent_store(external)
            digest_before = release._sha256_file(external)
            result = release.run_rollback_route_b_full_incumbent_fallback(fixture)
            self.assertTrue(result.ok(), result.violations)
            self.assertEqual(release._sha256_file(external), digest_before)
            self.assertEqual(result.writes_outside_sandbox, ())

    def test_dual_rollback_runner_runs_both_drills(self):
        report = release.DualRollbackDrillRunner().run_both_drills()
        self.assertTrue(report.ok())
        self.assertTrue(report.route_a.ok())
        self.assertTrue(report.route_b.ok())

    @classmethod
    def setUpClass(cls):
        cls.shared_anchors = tuple(build_anchors())
        cls.shared_comparators = comparators_for(cls.shared_anchors)
        cls.shared_bundle = valid_bundle(
            candidate_anchors=cls.shared_anchors,
            comparator_anchors_by_name=cls.shared_comparators,
        )

    def test_release_gate_valid_live_bundle_promotion_eligible(self):
        verdict = release.evaluate_release_gate(
            self.shared_bundle,
            owner_approval=owner_approval_for(self.shared_bundle),
        )
        self.assertTrue(verdict.passed, verdict.violations)
        self.assertEqual(verdict.status, "PROMOTION_ELIGIBLE")
        self.assertEqual(verdict.violations, ())
        self.assertEqual(set(verdict.summary["horizons"]), {"30", "60", "240"})
        self.assertTrue(verdict.summary["rollback"]["live_drill_ok"])
        self.assertTrue(verdict.summary["operational"]["ok"])
        self.assertEqual(
            verdict.summary["integrity"]["independent_session_count"], 40
        )
        self.assertEqual(verdict.summary["integrity"]["calendar_date_count"], 40)
        for horizon in ("30", "60", "240"):
            entry = verdict.summary["horizons"][horizon]
            for view in ("raw", "policy", "active"):
                self.assertIn(view, entry)
                self.assertIn("abshodeh_mae_toman", entry[view])
            comparators = entry["comparators"]
            self.assertEqual(
                set(comparators), set(release.REQUIRED_COMPARATOR_NAMES)
            )
            self.assertTrue(comparators["V3.1"]["mae"]["significant_improvement"])
        self.assertTrue(verdict.summary["slices"]["regime"])

    def test_release_gate_synthetic_bundle_blocked(self):
        bundle = valid_bundle(
            bundle_kind=release.BUNDLE_KIND_SYNTHETIC,
            is_live_shadow_soak=False,
        )
        verdict = release.evaluate_release_gate(bundle)
        self.assertFalse(verdict.passed)
        self.assertEqual(verdict.status, "RELEASE_BLOCKED")
        self.assertIn("SYNTHETIC_EVIDENCE_FORBIDDEN_FOR_RELEASE", verdict.violations)
        synthetic_only = valid_bundle(is_live_shadow_soak=False)
        self.assertIn(
            "SYNTHETIC_EVIDENCE_FORBIDDEN_FOR_RELEASE",
            release.evaluate_release_gate(synthetic_only).violations,
        )

    def test_release_gate_rejects_truthy_boolean_spoofing(self):
        payload = self.shared_bundle.to_dict()
        for field, spoof in (
            ("is_live_shadow_soak", "true"),
            ("owner_promotion_authorized", 1),
            ("rollback_route_a_passed", "true"),
            ("rollback_route_b_passed", 1),
        ):
            broken = dict(payload)
            broken[field] = spoof
            with self.assertRaises(release.ContractViolation) as raised:
                release.LiveEvidenceBundle.from_dict(broken)
            self.assertEqual(raised.exception.code, "INVALID_BOOLEAN_FLAG")
        restored = release.LiveEvidenceBundle.from_dict(
            json.loads(json.dumps(payload))
        )
        self.assertTrue(
            release.evaluate_release_gate(
                restored, owner_approval=owner_approval_for(restored)
            ).passed
        )

    def test_release_gate_requires_owner_authorization(self):
        payload = self.shared_bundle.to_dict()
        payload["owner_promotion_authorized"] = False
        bundle = release.LiveEvidenceBundle.from_dict(payload)
        verdict = release.evaluate_release_gate(bundle)
        self.assertFalse(verdict.passed)
        self.assertIn("OWNER_PROMOTION_NOT_AUTHORIZED", verdict.violations)

    def test_release_gate_live_soak_not_substituted_by_holdout(self):
        anchors = build_anchors(horizons=(60,), sessions=60, per_session=1)
        comparators = comparators_for(anchors)
        bundle = valid_bundle(
            candidate_anchors=tuple(anchors),
            comparator_anchors_by_name=comparators,
            live_shadow_soak_sessions=0,
        )
        verdict = release.evaluate_release_gate(bundle)
        self.assertIn("INSUFFICIENT_LIVE_SOAK_SESSIONS", verdict.violations)
        integrity = release.validate_holdout_integrity(anchors, holdout_metadata())
        self.assertEqual(integrity.independent_session_count, 60)
        self.assertNotIn("INSUFFICIENT_HOLDOUT_SESSIONS", verdict.violations)

    def test_release_gate_missing_horizon_blocked(self):
        anchors = build_anchors(horizons=(30, 60), sessions=40, per_session=1)
        comparators = comparators_for(anchors)
        bundle = valid_bundle(
            candidate_anchors=tuple(anchors),
            comparator_anchors_by_name=comparators,
        )
        verdict = release.evaluate_release_gate(bundle)
        self.assertFalse(verdict.passed)
        self.assertIn("MISSING_HORIZON_RECORDS:240", verdict.violations)

    def test_release_gate_missing_comparator_blocked(self):
        comparators = dict(self.shared_comparators)
        comparators["X0"] = ()
        bundle = valid_bundle(
            candidate_anchors=self.shared_anchors,
            comparator_anchors_by_name=comparators,
        )
        verdict = release.evaluate_release_gate(bundle)
        self.assertFalse(verdict.passed)
        self.assertIn("MISSING_COMPARATOR:30:X0", verdict.violations)

    def test_release_gate_mae_and_energy_not_beaten_blocked(self):
        equal = {name: self.shared_anchors for name in release.REQUIRED_COMPARATOR_NAMES}
        bundle = valid_bundle(
            candidate_anchors=self.shared_anchors,
            comparator_anchors_by_name=equal,
        )
        verdict = release.evaluate_release_gate(bundle)
        self.assertFalse(verdict.passed)
        self.assertIn("MAE_TOMAN_NOT_BEATEN:60:B0_zero", verdict.violations)
        self.assertIn("ENERGY_SCORE_NOT_BEATEN:60:B0_zero", verdict.violations)

    def test_release_gate_from_path_fails_closed(self):
        missing = release.evaluate_release_gate_from_path(
            Path("/nonexistent/v32-evidence.json")
        )
        self.assertFalse(missing.passed)
        self.assertEqual(missing.status, "RELEASE_BLOCKED")
        self.assertEqual(missing.violations, ("EVIDENCE_BUNDLE_NOT_FOUND",))
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bad_json = root / "bad.json"
            bad_json.write_text("{not json", encoding="utf-8")
            verdict = release.evaluate_release_gate_from_path(bad_json)
            self.assertFalse(verdict.passed)
            self.assertEqual(verdict.violations, ("INVALID_EVIDENCE_BUNDLE",))
            missing_key = root / "missing-key.json"
            payload = self.shared_bundle.to_dict()
            payload["comparator_anchors_by_name"].pop("V3.1")
            missing_key.write_text(json.dumps(payload), encoding="utf-8")
            verdict = release.evaluate_release_gate_from_path(missing_key)
            self.assertFalse(verdict.passed)
            self.assertEqual(verdict.violations, ("MISSING_COMPARATOR_KEYS",))
            spoofed = root / "spoofed.json"
            payload = self.shared_bundle.to_dict()
            payload["is_live_shadow_soak"] = "true"
            spoofed.write_text(json.dumps(payload), encoding="utf-8")
            verdict = release.evaluate_release_gate_from_path(spoofed)
            self.assertFalse(verdict.passed)
            self.assertEqual(verdict.violations, ("INVALID_BOOLEAN_FLAG",))
            valid = root / "valid.json"
            valid_payload = self.shared_bundle.to_dict()
            valid.write_text(json.dumps(valid_payload), encoding="utf-8")
            bundle_sha256 = hashlib.sha256(valid.read_bytes()).hexdigest()
            approval = root / "owner_approval.json"
            approval.write_text(
                json.dumps(
                    owner_approval_for(
                        self.shared_bundle, bundle_sha256=bundle_sha256
                    ).to_dict()
                ),
                encoding="utf-8",
            )
            verdict = release.evaluate_release_gate_from_path(valid)
            self.assertFalse(verdict.passed)
            self.assertIn("OWNER_PROMOTION_NOT_AUTHORIZED", verdict.violations)
            verdict = release.evaluate_release_gate_from_path(
                valid, owner_approval_path=approval
            )
            self.assertTrue(verdict.passed, verdict.violations)
            self.assertEqual(verdict.status, "PROMOTION_ELIGIBLE")
            # A symlink (e.g. /dev/stdin-style alias) is never a regular bundle.
            alias = root / "alias.json"
            alias.symlink_to(valid)
            verdict = release.evaluate_release_gate_from_path(alias)
            self.assertFalse(verdict.passed)
            self.assertEqual(verdict.violations, ("NON_REGULAR_EVIDENCE_BUNDLE",))
            # The detached approval must match the exact bundle bytes.
            wrong_approval = root / "wrong_owner_approval.json"
            wrong_approval.write_text(
                json.dumps(
                    owner_approval_for(
                        self.shared_bundle, bundle_sha256="e" * 64
                    ).to_dict()
                ),
                encoding="utf-8",
            )
            verdict = release.evaluate_release_gate_from_path(
                valid, owner_approval_path=wrong_approval
            )
            self.assertFalse(verdict.passed)
            self.assertIn("OWNER_PROMOTION_NOT_AUTHORIZED", verdict.violations)

    def test_stage5_module_is_pure_stdlib_with_no_incumbent_imports(self):
        source = MODULE_PATH.read_text(encoding="utf-8")
        tree = ast.parse(source)
        forbidden = {
            "numpy",
            "pandas",
            "scipy",
            "lightgbm",
            "requests",
            "httpx",
            "pod_orchestrator",
            "scripts",
            "apps",
            "frontend",
        }
        top_level: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    top_level.add(alias.name.split(".")[0])
            elif isinstance(node, ast.ImportFrom):
                if node.level:
                    module = (node.module or "").split(".")[0]
                    self.assertIn(module, {"contracts", "baselines", "oof_combiner", "offer_engines", "sim_4a", "arb_4b", "isolation", "clock_calendar", "offline_pipeline"})
                    continue
                top_level.add((node.module or "").split(".")[0])
        self.assertFalse(top_level & forbidden, sorted(top_level & forbidden))
        stdlib = set(sys.stdlib_module_names)
        self.assertTrue(top_level <= stdlib, sorted(top_level - stdlib))
        self.assertNotIn("git commit", source)
        self.assertNotIn("subprocess", source)

    def test_duplicate_anchor_id_rejected_fail_closed(self):
        anchors = build_anchors(horizons=(60,), sessions=40, per_session=1)
        duplicated = [*anchors, anchors[0]]
        with self.assertRaises(release.ContractViolation) as raised:
            release.validate_holdout_integrity(duplicated, holdout_metadata())
        self.assertEqual(raised.exception.code, "DUPLICATE_HOLDOUT_ANCHOR_ID")

    def test_bootstrap_rejects_mismatched_ground_truth_on_paired_anchor(self):
        cand = [make_anchor("a1", session="s1"), make_anchor("a2", session="s2")]
        comp = [
            make_anchor("a1", session="s1", realized_return_bps=5.0),
            make_anchor("a2", session="s2"),
        ]
        with self.assertRaises(release.ContractViolation) as raised:
            release.blocked_paired_bootstrap_ci(
                cand,
                comp,
                metric_name="abshodeh_mae_toman",
                comparator_name="V3.1",
            )
        self.assertEqual(raised.exception.code, "UNPAIRED_HOLDOUT_COMPARISON")

    def test_operational_rejects_negative_readiness_or_rss(self):
        with self.assertRaises(ValueError):
            operational_snapshot(readiness=-0.1)
        with self.assertRaises(ValueError):
            operational_snapshot(rss=-1.0)

    def test_route_a_leak_uses_real_combiner_residual_not_mock(self):
        result = release.run_rollback_route_a_disable_specialists(
            inject_fault="specialist_leak"
        )
        self.assertFalse(result.ok())
        self.assertGreater(abs(result.residual_sum_bps), 0.0)
        self.assertGreater(abs(result.c_d_bps), 0.0)
        self.assertIn("RESIDUAL_NOT_ZERO", result.violations)
        self.assertIn("C_D_NOT_ZERO", result.violations)
        self.assertIn("BASELINE_DIGEST_MISMATCH", result.violations)

    def test_route_b_feedback_divergence_fault_fails_closed(self):
        result = release.run_rollback_route_b_full_incumbent_fallback(
            inject_fault="feedback_divergence"
        )
        self.assertFalse(result.ok())
        self.assertFalse(result.feedback_parity)
        self.assertIn("FEEDBACK_DIGEST_DIVERGENCE", result.violations)
        self.assertFalse(result.interruption_recovered)

    def test_holdout_sessions_must_span_distinct_calendar_dates(self):
        anchors = [
            make_anchor(
                f"cram-{index}",
                horizon=60,
                session=f"sess-{index:03d}",
                origin=HOLDOUT_START + 60 + index * 60,
            )
            for index in range(40)
        ]
        with self.assertRaises(release.ContractViolation) as raised:
            release.validate_holdout_integrity(anchors, holdout_metadata())
        self.assertEqual(raised.exception.code, "SESSION_CALENDAR_MISMATCH")
        spread = build_anchors(horizons=(60,), sessions=40, per_session=1)
        summary = release.validate_holdout_integrity(spread, holdout_metadata())
        self.assertEqual(summary.calendar_date_count, 40)

    def test_holdout_metadata_from_dict_requires_present_json_lists(self):
        payload = holdout_metadata().to_dict()
        for key in (
            "used_train_origin_ids",
            "used_selection_session_ids",
            "used_calibration_cluster_ids",
        ):
            omitted = dict(payload)
            omitted.pop(key)
            with self.assertRaises(release.ContractViolation) as raised:
                release.HoldoutAuditMetadata.from_dict(omitted)
            self.assertEqual(raised.exception.code, "INVALID_EVIDENCE_BUNDLE")
            for poisoned in ("train-origin-1", {"a": 1}, b"train-origin-1"):
                broken = dict(payload)
                broken[key] = poisoned
                with self.assertRaises(release.ContractViolation) as raised:
                    release.HoldoutAuditMetadata.from_dict(broken)
                self.assertEqual(raised.exception.code, "INVALID_EVIDENCE_BUNDLE")
        restored = release.HoldoutAuditMetadata.from_dict(
            json.loads(json.dumps(payload))
        )
        self.assertEqual(restored, holdout_metadata())

    def test_release_gate_preregistered_policy_cannot_be_relaxed(self):
        for overrides in (
            {"max_abstention_rate": 0.95},
            {"min_abshodeh_mae_improvement_toman": 1.0},
            {"min_energy_improvement_bps": 0.0001},
            {"n_bootstrap": 100},
        ):
            bundle = valid_bundle(**overrides)
            verdict = release.evaluate_release_gate(
                bundle, owner_approval=owner_approval_for(bundle)
            )
            self.assertFalse(verdict.passed)
            self.assertIn(
                "PREREGISTERED_POLICY_OVERRIDE_FORBIDDEN", verdict.violations
            )

    def test_release_gate_requires_matching_detached_owner_approval(self):
        bundle = valid_bundle()
        base = owner_approval_for(bundle)
        self.assertTrue(
            release.evaluate_release_gate(bundle, owner_approval=base).passed
        )
        for approval in (
            None,
            owner_approval_for(bundle, authorized=False),
            owner_approval_for(bundle, bundle_id="other-bundle"),
            owner_approval_for(bundle, git_commit_sha="b" * 40),
            owner_approval_for(bundle, bundle_sha256="f" * 64),
        ):
            verdict = release.evaluate_release_gate(
                bundle, owner_approval=approval, bundle_sha256="c" * 64
            )
            self.assertFalse(verdict.passed)
            self.assertIn("OWNER_PROMOTION_NOT_AUTHORIZED", verdict.violations)
        with self.assertRaises(TypeError):
            owner_approval_for(bundle, authorized=1)

    def test_release_gate_rejects_zero_active_calls_and_calendar_cram(self):
        idle = build_anchors(
            horizons=(60,), sessions=40, per_session=1, abstain_every=1
        )
        bundle = valid_bundle(
            candidate_anchors=tuple(idle),
            comparator_anchors_by_name=comparators_for(idle),
        )
        verdict = release.evaluate_release_gate(
            bundle, owner_approval=owner_approval_for(bundle)
        )
        self.assertIn("ZERO_ACTIVE_CALLS_FORBIDDEN:60", verdict.violations)
        self.assertIn("ACTIVE_CALL_RATE_TOO_LOW:60", verdict.violations)
        crammed = [
            make_anchor(
                f"cram2-{index}",
                horizon=60,
                session=f"sess-{index:03d}",
                origin=HOLDOUT_START + 60 + index * 60,
            )
            for index in range(40)
        ]
        bundle = valid_bundle(
            candidate_anchors=tuple(crammed),
            comparator_anchors_by_name=comparators_for(crammed),
        )
        verdict = release.evaluate_release_gate(
            bundle, owner_approval=owner_approval_for(bundle)
        )
        self.assertIn("SESSION_CALENDAR_MISMATCH", verdict.violations)
        self.assertIn("INSUFFICIENT_HORIZON_SESSIONS:60", verdict.violations)

    def test_release_gate_rejects_missing_provenance(self):
        fixture_origin = valid_bundle(
            bundle_origin=release.BUNDLE_ORIGIN_TEST_FIXTURE
        )
        verdict = release.evaluate_release_gate(
            fixture_origin, owner_approval=owner_approval_for(fixture_origin)
        )
        self.assertIn("SYNTHETIC_EVIDENCE_FORBIDDEN_FOR_RELEASE", verdict.violations)
        unverified = valid_bundle(git_commit_sha="", ledger_digest_sha256="")
        verdict = release.evaluate_release_gate(
            unverified,
            owner_approval=owner_approval_for(
                unverified, git_commit_sha="a" * 40
            ),
        )
        self.assertIn("UNVERIFIED_BUNDLE_PROVENANCE", verdict.violations)

    def test_operational_rejects_short_latency_zero_rss_and_equal_p99(self):
        evaluator = release.OperationalBoundsEvaluator()
        short = operational_snapshot(samples=(10.0, 20.0, 30.0, 40.0))
        self.assertIn(
            "INSUFFICIENT_LATENCY_SAMPLES", evaluator.evaluate(short).violations
        )
        zero_rss = operational_snapshot(rss=0.0)
        self.assertIn(
            "INVALID_RSS_MEASUREMENT", evaluator.evaluate(zero_rss).violations
        )
        boundary = operational_snapshot(samples=(250.0,) * 5)
        verdict = evaluator.evaluate(boundary)
        self.assertIn("INCREMENTAL_BUS_P99_EXCEEDED", verdict.violations)

    def test_release_gate_horizon_summary_exposes_all_three_views(self):
        bundle = valid_bundle()
        verdict = release.evaluate_release_gate(
            bundle, owner_approval=owner_approval_for(bundle)
        )
        for horizon in ("30", "60", "240"):
            entry = verdict.summary["horizons"][horizon]
            for view in ("raw", "policy", "active"):
                self.assertIsNotNone(entry[view])
                for key in (
                    "abshodeh_mae_toman",
                    "energy_score_bps",
                    "coverage_80",
                    "width_80_bps",
                    "winkler_80_bps",
                    "brier_3class",
                    "ece",
                    "abstention_rate",
                    "anchor_count",
                ):
                    self.assertIn(key, entry[view])
            self.assertGreaterEqual(entry["calendar_date_count"], 40)
            self.assertGreaterEqual(entry["active_call_rate"], 0.40)

    def test_release_gate_from_path_rejects_non_regular_and_bad_utf8(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fifo = root / "bundle.fifo"
            if hasattr(os, "mkfifo"):
                os.mkfifo(fifo)
                verdict = release.evaluate_release_gate_from_path(fifo)
                self.assertFalse(verdict.passed)
                self.assertEqual(
                    verdict.violations, ("NON_REGULAR_EVIDENCE_BUNDLE",)
                )
            device_alias = root / "stdin-alias.json"
            device_alias.symlink_to("/dev/stdin")
            verdict = release.evaluate_release_gate_from_path(device_alias)
            self.assertFalse(verdict.passed)
            self.assertEqual(verdict.violations, ("NON_REGULAR_EVIDENCE_BUNDLE",))
            bad_utf8 = root / "bad-utf8.json"
            bad_utf8.write_bytes(b"\xff\xfe{not utf8}")
            verdict = release.evaluate_release_gate_from_path(bad_utf8)
            self.assertFalse(verdict.passed)
            self.assertEqual(verdict.violations, ("INVALID_EVIDENCE_BUNDLE",))
            missing_approval = release.evaluate_release_gate_from_path(
                bad_utf8, owner_approval_path=root / "missing-approval.json"
            )
            self.assertEqual(missing_approval.violations, ("INVALID_EVIDENCE_BUNDLE",))

    def test_release_gate_raw_forecast_outlier_is_blocked(self):
        anchors = build_anchors()
        poisoned = tuple(
            release.HoldoutAnchorRecord(
                **{
                    **anchor.to_dict(),
                    "raw_quantiles_bps": dict(anchor.raw_quantiles_bps),
                    "raw_probs": dict(anchor.raw_probs),
                    "raw_pred_toman": 1e12,
                }
            )
            for anchor in anchors
        )
        bundle = valid_bundle(candidate_anchors=poisoned)
        verdict = release.evaluate_release_gate(
            bundle, owner_approval=owner_approval_for(bundle)
        )
        self.assertIn("RAW_FORECAST_OUTLIER:30", verdict.violations)

    def test_release_gate_rejects_raw_energy_outlier(self):
        anchors = build_anchors()
        poisoned = tuple(
            release.HoldoutAnchorRecord(
                **{
                    **anchor.to_dict(),
                    "raw_quantiles_bps": dict(anchor.raw_quantiles_bps),
                    "raw_probs": dict(anchor.raw_probs),
                    "raw_energy_score_bps": 1e9,
                }
            )
            for anchor in anchors
        )
        bundle = valid_bundle(candidate_anchors=poisoned)
        verdict = release.evaluate_release_gate(
            bundle, owner_approval=owner_approval_for(bundle)
        )
        self.assertFalse(verdict.passed)
        self.assertIn("RAW_FORECAST_OUTLIER:30", verdict.violations)

HARNESS_PATH = REPO_ROOT / "tests" / "v32_acceptance_harness.py"


def _harness_env() -> dict[str, str]:
    env = dict(os.environ)
    env.setdefault("APP_ENV_FILE", "config/unit-test.env.example")
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    existing = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = str(REPO_ROOT) + (
        os.pathsep + existing if existing else ""
    )
    return env


class V32Stage5HarnessProfileTests(unittest.TestCase):
    """CLI-level fail-closed profile checks (subprocesses of the harness)."""

    @staticmethod
    def _build_matching_ledger(
        path: Path, bundle: release.LiveEvidenceBundle
    ) -> str:
        from core.market_intelligence.pod_v32_training.shadow_runner import (
            ShadowLedgerStore,
        )

        store = ShadowLedgerStore(path)
        all_anchors = [("V3.2", anchor) for anchor in bundle.candidate_anchors]
        for comp_name in release.REQUIRED_COMPARATOR_NAMES:
            for anchor in bundle.comparator_anchors_by_name[comp_name]:
                all_anchors.append((comp_name, anchor))

        seen_origins: set[int] = set()
        seen_outcomes: set[tuple[int, int]] = set()
        for model_name, anchor in all_anchors:
            origin = int(anchor.origin_epoch)
            horizon = int(anchor.horizon_minutes)
            target = origin + horizon * 60
            if origin not in seen_origins:
                seen_origins.add(origin)
                store._conn.execute(
                    "INSERT INTO shadow_cycles VALUES (" + ",".join(["?"] * 23) + ")",
                    (
                        origin,
                        origin,
                        str(anchor.tehran_session_id),
                        "OPEN",
                        "PROSPECTIVE",
                        str(bundle.bundle_id),
                        "a" * 64,
                        str(bundle.git_commit_sha),
                        float(anchor.realized_abshodeh_toman),
                        float(anchor.realized_abshodeh_toman),
                        4400.0,
                        float(anchor.realized_abshodeh_toman),
                        10.0,
                        1,
                        "CALM_RANGE",
                        12,
                        8.0,
                        22.0,
                        210.0,
                        0.0,
                        0.0,
                        0,
                        "{}",
                    ),
                )
            if (origin, horizon) not in seen_outcomes:
                seen_outcomes.add((origin, horizon))
                r_a = float(anchor.realized_return_bps)
                store._conn.execute(
                    "INSERT INTO shadow_outcomes (origin_close_epoch, horizon_minutes, "
                    "target_close_epoch, tehran_session_id, status, settled_wall_epoch, "
                    "actual_abshodeh_toman, realized_r_a_bps, realized_r_x_bps, "
                    "realized_r_h_bps, realized_delta_b_bps, realized_class) "
                    "VALUES (?, ?, ?, ?, 'EXACT', ?, ?, ?, ?, 0.0, 0.0, ?)",
                    (
                        origin,
                        horizon,
                        target,
                        str(anchor.tehran_session_id),
                        target,
                        float(anchor.realized_abshodeh_toman),
                        r_a,
                        r_a,
                        str(anchor.realized_class),
                    ),
                )
            rq = anchor.raw_quantiles_bps
            pq = anchor.policy_quantiles_bps
            rp = anchor.raw_probs
            pp = anchor.policy_probs
            store._conn.execute(
                "INSERT INTO shadow_predictions VALUES (?, ?, ?, ?, ?, ?, ?, "
                "?, ?, ?, ?, ?, 12.0, ?, ?, ?, ?, "
                "?, ?, ?, ?, ?, 12.0, ?, ?, ?, ?, "
                "'stage1', 0.0, 0.0, 0.0, '[]', '{}')",
                (
                    origin,
                    horizon,
                    model_name,
                    target,
                    str(anchor.tehran_session_id),
                    str(anchor.venue_regime),
                    1 if anchor.policy_active_call else 0,
                    float(rq["P10"]),
                    float(rq["P25"]),
                    float(rq["P50"]),
                    float(rq["P75"]),
                    float(rq["P90"]),
                    float(anchor.raw_pred_toman),
                    float(rp["UP"]),
                    float(rp["RANGE"]),
                    float(rp["DOWN"]),
                    float(pq["P10"]),
                    float(pq["P25"]),
                    float(pq["P50"]),
                    float(pq["P75"]),
                    float(pq["P90"]),
                    float(anchor.policy_pred_toman),
                    float(pp["UP"]),
                    float(pp["RANGE"]),
                    float(pp["DOWN"]),
                ),
            )
            store._conn.execute(
                "INSERT INTO shadow_scores (origin_close_epoch, horizon_minutes, "
                "model_name, tehran_session_id, settled_wall_epoch, "
                "abs_err_toman_raw, abs_err_toman_policy, energy_score_raw_bps, "
                "energy_score_policy_bps, winkler_80_raw_bps, winkler_80_policy_bps, "
                "in_band_80_raw, in_band_80_policy, brier_3class_raw, brier_3class_policy) "
                "VALUES (?, ?, ?, ?, ?, 0.0, 0.0, ?, ?, 0.0, 0.0, 1, 1, 0.1, 0.1)",
                (
                    origin,
                    horizon,
                    model_name,
                    str(anchor.tehran_session_id),
                    target,
                    float(anchor.raw_energy_score_bps),
                    float(anchor.policy_energy_score_bps),
                ),
            )
        store._conn.commit()
        store.close()
        connection = sqlite3.connect(str(path))
        try:
            connection.row_factory = sqlite3.Row
            preds = [
                dict(row) for row in connection.execute(release.LEDGER_PREDICTIONS_QUERY)
            ]
            outs = [dict(row) for row in connection.execute(release.LEDGER_OUTCOMES_QUERY)]
            scs = [dict(row) for row in connection.execute(release.LEDGER_SCORES_QUERY)]
        finally:
            connection.close()
        return release.canonical_ledger_digest(preds, outs, scs)

    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory()
        root = Path(cls._tmp.name)
        anchors = build_anchors(per_session=1, realized_return_bps=40.0)
        base_bundle = valid_bundle(
            candidate_anchors=tuple(anchors),
            comparator_anchors_by_name=comparators_for(anchors),
        )
        cls.ledger_path = root / "valid_ledger.sqlite3"
        digest = cls._build_matching_ledger(cls.ledger_path, base_bundle)
        bundle = valid_bundle(
            candidate_anchors=tuple(anchors),
            comparator_anchors_by_name=comparators_for(anchors),
            ledger_digest_sha256=digest,
        )
        cls.valid_path = root / "valid_live_bundle.json"
        cls.valid_path.write_text(json.dumps(bundle.to_dict()), encoding="utf-8")
        cls.bundle_sha256 = hashlib.sha256(cls.valid_path.read_bytes()).hexdigest()
        cls.owner_approval_path = root / "owner_approval.json"
        cls.owner_approval_path.write_text(
            json.dumps(
                owner_approval_for(
                    bundle, bundle_sha256=cls.bundle_sha256
                ).to_dict()
            ),
            encoding="utf-8",
        )
        cls.synthetic_path = root / "synthetic_bundle.json"
        cls.synthetic_path.write_text(
            json.dumps(
                valid_bundle(
                    bundle_kind=release.BUNDLE_KIND_SYNTHETIC,
                    is_live_shadow_soak=False,
                ).to_dict()
            ),
            encoding="utf-8",
        )
        cls.missing_path = root / "does_not_exist.json"

    @classmethod
    def tearDownClass(cls):
        cls._tmp.cleanup()

    def run_harness(self, *args) -> subprocess.CompletedProcess:
        return subprocess.run(
            [sys.executable, str(HARNESS_PATH), *args],
            cwd=str(REPO_ROOT),
            env=_harness_env(),
            capture_output=True,
            text=True,
            timeout=900,
        )

    def test_full_profile_without_evidence_bundle_exits_one(self):
        process = self.run_harness("--profile", "full")
        self.assertEqual(process.returncode, 1, process.stdout + process.stderr)
        self.assertIn("OUTSTANDING", process.stdout)
        self.assertIn("live_shadow_soak_40_sessions_evidence", process.stdout)
        self.assertIn("RELEASE PROFILE BLOCKED", process.stdout)

    def test_full_profile_valid_live_bundle_exits_zero(self):
        process = self.run_harness(
            "--profile",
            "full",
            "--evidence-bundle",
            str(self.valid_path),
            "--owner-approval",
            str(self.owner_approval_path),
            "--ledger-path",
            str(self.ledger_path),
        )
        self.assertEqual(process.returncode, 0, process.stdout + process.stderr)
        self.assertIn("RELEASE PROFILE PASSED", process.stdout)

    def test_full_profile_without_ledger_path_exits_one(self):
        process = self.run_harness(
            "--profile",
            "full",
            "--evidence-bundle",
            str(self.valid_path),
            "--owner-approval",
            str(self.owner_approval_path),
        )
        self.assertEqual(process.returncode, 1, process.stdout + process.stderr)
        self.assertIn("RELEASE PROFILE BLOCKED", process.stdout)
        self.assertIn("shadow_ledger_integrity", process.stdout)

    def test_full_profile_without_owner_approval_exits_one(self):
        process = self.run_harness(
            "--profile", "full", "--evidence-bundle", str(self.valid_path)
        )
        self.assertEqual(process.returncode, 1, process.stdout + process.stderr)
        self.assertIn("RELEASE PROFILE BLOCKED", process.stdout)
        self.assertIn("detached_owner_promotion_approval", process.stdout)

    def test_full_profile_synthetic_bundle_exits_one(self):
        process = self.run_harness(
            "--profile",
            "full",
            "--evidence-bundle",
            str(self.synthetic_path),
            "--owner-approval",
            str(self.owner_approval_path),
            "--ledger-path",
            str(self.ledger_path),
        )
        self.assertEqual(process.returncode, 1, process.stdout + process.stderr)
        self.assertIn("RELEASE PROFILE BLOCKED", process.stdout)
        self.assertIn(
            "SYNTHETIC_EVIDENCE_FORBIDDEN_FOR_RELEASE", process.stdout
        )

    def test_full_profile_nonexistent_bundle_exits_one(self):
        process = self.run_harness(
            "--profile",
            "full",
            "--evidence-bundle",
            str(self.missing_path),
            "--owner-approval",
            str(self.owner_approval_path),
            "--ledger-path",
            str(self.ledger_path),
        )
        self.assertEqual(process.returncode, 1, process.stdout + process.stderr)
        self.assertIn("EVIDENCE_BUNDLE_NOT_FOUND", process.stdout)
        self.assertIn("RELEASE PROFILE BLOCKED", process.stdout)


class V32Stage5LedgerDigestTests(unittest.TestCase):
    """``P0-11`` read-only ledger digest + release-gate integration."""

    @staticmethod
    def _ledger_anchors(sessions: int = 2) -> list[release.HoldoutAnchorRecord]:
        anchors = []
        for horizon in (30, 60, 240):
            for session in range(sessions):
                anchors.append(
                    make_anchor(
                        anchor_id=f"ledger-{horizon}-{session:03d}",
                        horizon=horizon,
                        session=f"sess-{session:03d}",
                        cluster=f"ledger-cluster-{horizon}-{session:03d}",
                        origin=HOLDOUT_START + session * 86400 + 60,
                        realized_return_bps=40.0,
                        realized_class="UP",
                    )
                )
        return anchors

    def _bundle(self, anchors, **overrides) -> release.LiveEvidenceBundle:
        return valid_bundle(
            candidate_anchors=tuple(anchors),
            comparator_anchors_by_name=comparators_for(anchors),
            **overrides,
        )

    @staticmethod
    def _write_ledger(
        path: Path,
        anchors,
        *,
        run_modes: dict[int, str] | None = None,
        bundle_hashes: dict[int, str] | None = None,
        recorded_wall: dict[int, int] | None = None,
        actual_shift: dict[int, float] | None = None,
        energy_override: tuple[int, int, str, float] | None = None,
        pred_toman_shift: tuple[int, int, str, float] | None = None,
        prob_up_override: tuple[int, int, str, float] | None = None,
        active_override: tuple[int, int, str, int] | None = None,
        drop_comparator: str | None = None,
    ) -> Path:
        from core.market_intelligence.pod_v32_training.shadow_runner import (
            ShadowLedgerStore,
        )

        run_modes = run_modes or {}
        bundle_hashes = bundle_hashes or {}
        recorded_wall = recorded_wall or {}
        actual_shift = actual_shift or {}
        comparators = comparators_for(anchors)
        rows_to_insert: list[tuple[str, release.HoldoutAnchorRecord]] = [
            ("V3.2", anchor) for anchor in anchors
        ]
        for comp_name in release.REQUIRED_COMPARATOR_NAMES:
            if comp_name == drop_comparator:
                continue
            for comp_anchor in comparators[comp_name]:
                rows_to_insert.append((comp_name, comp_anchor))

        store = ShadowLedgerStore(path)
        seen_origins: set[int] = set()
        seen_outcomes: set[tuple[int, int]] = set()
        for model_name, anchor in rows_to_insert:
            origin = int(anchor.origin_epoch)
            horizon = int(anchor.horizon_minutes)
            target = origin + horizon * 60
            if origin not in seen_origins:
                seen_origins.add(origin)
                store._conn.execute(
                    "INSERT INTO shadow_cycles VALUES (" + ",".join(["?"] * 23) + ")",
                    (
                        origin,
                        recorded_wall.get(origin, origin),
                        str(anchor.tehran_session_id),
                        "OPEN",
                        run_modes.get(origin, "PROSPECTIVE"),
                        "bundle-live-valid",
                        bundle_hashes.get(origin, "a" * 64),
                        "a" * 40,
                        float(anchor.realized_abshodeh_toman),
                        float(anchor.realized_abshodeh_toman),
                        4400.0,
                        float(anchor.realized_abshodeh_toman),
                        10.0,
                        1,
                        "CALM_RANGE",
                        12,
                        8.0,
                        22.0,
                        210.0,
                        0.0,
                        0.0,
                        0,
                        "{}",
                    ),
                )
            if (origin, horizon) not in seen_outcomes:
                seen_outcomes.add((origin, horizon))
                r_a = float(anchor.realized_return_bps)
                store._conn.execute(
                    "INSERT INTO shadow_outcomes (origin_close_epoch, horizon_minutes, "
                    "target_close_epoch, tehran_session_id, status, settled_wall_epoch, "
                    "actual_abshodeh_toman, realized_r_a_bps, realized_r_x_bps, "
                    "realized_r_h_bps, realized_delta_b_bps, realized_class) "
                    "VALUES (?, ?, ?, ?, 'EXACT', ?, ?, ?, ?, 0.0, 0.0, ?)",
                    (
                        origin,
                        horizon,
                        target,
                        str(anchor.tehran_session_id),
                        target,
                        float(anchor.realized_abshodeh_toman)
                        + float(actual_shift.get(origin, 0.0)),
                        r_a,
                        r_a,
                        str(anchor.realized_class),
                    ),
                )
            rq = anchor.raw_quantiles_bps
            pq = anchor.policy_quantiles_bps
            rp = dict(anchor.raw_probs)
            pp = anchor.policy_probs
            raw_pred_toman = float(anchor.raw_pred_toman)
            active_flag = 1 if anchor.policy_active_call else 0
            raw_energy = float(anchor.raw_energy_score_bps)
            if (
                pred_toman_shift is not None
                and pred_toman_shift[:3] == (origin, horizon, model_name)
            ):
                raw_pred_toman += float(pred_toman_shift[3])
            if (
                prob_up_override is not None
                and prob_up_override[:3] == (origin, horizon, model_name)
            ):
                rp["UP"] = float(prob_up_override[3])
            if (
                active_override is not None
                and active_override[:3] == (origin, horizon, model_name)
            ):
                active_flag = int(active_override[3])
            if (
                energy_override is not None
                and energy_override[:3] == (origin, horizon, model_name)
            ):
                raw_energy = float(energy_override[3])

            store._conn.execute(
                "INSERT INTO shadow_predictions VALUES (?, ?, ?, ?, ?, ?, ?, "
                "?, ?, ?, ?, ?, 12.0, ?, ?, ?, ?, "
                "?, ?, ?, ?, ?, 12.0, ?, ?, ?, ?, "
                "'stage1', 0.0, 0.0, 0.0, '[]', '{}')",
                (
                    origin,
                    horizon,
                    model_name,
                    target,
                    str(anchor.tehran_session_id),
                    str(anchor.venue_regime),
                    active_flag,
                    float(rq["P10"]),
                    float(rq["P25"]),
                    float(rq["P50"]),
                    float(rq["P75"]),
                    float(rq["P90"]),
                    raw_pred_toman,
                    float(rp["UP"]),
                    float(rp["RANGE"]),
                    float(rp["DOWN"]),
                    float(pq["P10"]),
                    float(pq["P25"]),
                    float(pq["P50"]),
                    float(pq["P75"]),
                    float(pq["P90"]),
                    float(anchor.policy_pred_toman),
                    float(pp["UP"]),
                    float(pp["RANGE"]),
                    float(pp["DOWN"]),
                ),
            )
            store._conn.execute(
                "INSERT INTO shadow_scores (origin_close_epoch, horizon_minutes, "
                "model_name, tehran_session_id, settled_wall_epoch, "
                "abs_err_toman_raw, abs_err_toman_policy, energy_score_raw_bps, "
                "energy_score_policy_bps, winkler_80_raw_bps, winkler_80_policy_bps, "
                "in_band_80_raw, in_band_80_policy, brier_3class_raw, brier_3class_policy) "
                "VALUES (?, ?, ?, ?, ?, 0.0, 0.0, ?, ?, 0.0, 0.0, 1, 1, 0.1, 0.1)",
                (
                    origin,
                    horizon,
                    model_name,
                    str(anchor.tehran_session_id),
                    target,
                    raw_energy,
                    float(anchor.policy_energy_score_bps),
                ),
            )
        store._conn.commit()
        store.close()
        return path

    @staticmethod
    def _expected_digest(path: Path) -> str:
        connection = sqlite3.connect(str(path))
        try:
            connection.row_factory = sqlite3.Row
            predictions = [
                dict(row) for row in connection.execute(release.LEDGER_PREDICTIONS_QUERY)
            ]
            outcomes = [
                dict(row) for row in connection.execute(release.LEDGER_OUTCOMES_QUERY)
            ]
            scores = [
                dict(row) for row in connection.execute(release.LEDGER_SCORES_QUERY)
            ]
        finally:
            connection.close()
        return release.canonical_ledger_digest(predictions, outcomes, scores)

    def test_verify_ledger_digest_clean_and_mismatch(self) -> None:
        anchors = self._ledger_anchors()
        bundle = self._bundle(anchors)
        with tempfile.TemporaryDirectory() as directory:
            ledger = self._write_ledger(Path(directory) / "ledger.sqlite3", anchors)
            digest = self._expected_digest(ledger)
            self.assertEqual(
                release.verify_ledger_digest(
                    ledger, expected_digest=digest, bundle=bundle
                ),
                (),
            )
            self.assertEqual(
                release.verify_ledger_digest(
                    ledger, expected_digest="0" * 64, bundle=bundle
                ),
                (release.LEDGER_VIOLATION_DIGEST_MISMATCH,),
            )
            self.assertEqual(
                release.verify_ledger_digest(Path(directory) / "missing.sqlite3"),
                (release.LEDGER_VIOLATION_NOT_FOUND,),
            )

    def test_verify_ledger_digest_detects_non_prospective_anchors(self) -> None:
        anchors = self._ledger_anchors()
        bundle = self._bundle(anchors)
        replay_origin = int(anchors[0].origin_epoch)
        late_origin = int(anchors[0].origin_epoch) + 86400
        with tempfile.TemporaryDirectory() as directory:
            replay = self._write_ledger(
                Path(directory) / "replay.sqlite3",
                anchors,
                run_modes={replay_origin: "REPLAY"},
            )
            # A replayed historical cycle can never anchor live-soak evidence.
            self.assertEqual(
                release.verify_ledger_digest(replay, bundle=bundle),
                (release.LEDGER_VIOLATION_NON_PROSPECTIVE,),
            )
            late = self._write_ledger(
                Path(directory) / "late.sqlite3",
                anchors,
                recorded_wall={
                    late_origin: late_origin + 240 * 60 + 60,
                },
            )
            # A prospective cycle recorded at/after its target is a backfill.
            self.assertEqual(
                release.verify_ledger_digest(late, bundle=bundle),
                (release.LEDGER_VIOLATION_NON_PROSPECTIVE,),
            )

    def test_verify_ledger_digest_detects_mixed_hashes_and_anchor_mismatch(self) -> None:
        anchors = self._ledger_anchors()
        bundle = self._bundle(anchors)
        first_origin = int(anchors[0].origin_epoch)
        second_origin = first_origin + 86400
        with tempfile.TemporaryDirectory() as directory:
            mixed = self._write_ledger(
                Path(directory) / "mixed.sqlite3",
                anchors,
                bundle_hashes={second_origin: "b" * 64},
            )
            self.assertEqual(
                release.verify_ledger_digest(mixed, bundle=bundle),
                (release.LEDGER_VIOLATION_MIXED_BUNDLE_HASH,),
            )
            shifted = self._write_ledger(
                Path(directory) / "shifted.sqlite3",
                anchors,
                actual_shift={first_origin: 5.0},
            )
            self.assertEqual(
                release.verify_ledger_digest(shifted, bundle=bundle),
                (release.LEDGER_VIOLATION_ANCHOR_MISMATCH,),
            )

    def test_release_gate_surfaces_ledger_violations(self) -> None:
        anchors = self._ledger_anchors(sessions=3)
        origins = sorted({int(anchor.origin_epoch) for anchor in anchors})
        replay_origin, shifted_origin, other_hash_origin = origins
        # The default bundle digest is ``"b" * 64``, which cannot match the
        # recomputed ledger digest, so the gate must report the mismatch.
        bundle = self._bundle(anchors)
        with tempfile.TemporaryDirectory() as directory:
            ledger = self._write_ledger(
                Path(directory) / "gate_ledger.sqlite3",
                anchors,
                run_modes={replay_origin: "REPLAY"},
                bundle_hashes={
                    shifted_origin: "b" * 64,
                    other_hash_origin: "c" * 64,
                },
                actual_shift={shifted_origin: 5.0},
            )
            verdict = release.evaluate_release_gate(
                bundle,
                owner_approval=owner_approval_for(bundle),
                ledger_path=ledger,
            )
            ledger_summary = verdict.summary["ledger"]
            self.assertTrue(ledger_summary["verified"])
            self.assertEqual(ledger_summary["ledger_path"], str(ledger))
            for code in (
                release.LEDGER_VIOLATION_DIGEST_MISMATCH,
                release.LEDGER_VIOLATION_NON_PROSPECTIVE,
                release.LEDGER_VIOLATION_MIXED_BUNDLE_HASH,
                release.LEDGER_VIOLATION_ANCHOR_MISMATCH,
            ):
                self.assertIn(code, ledger_summary["violations"])
                self.assertIn(code, verdict.violations)
            self.assertFalse(verdict.passed)

    def test_release_gate_can_record_ledger_without_failing_on_it(self) -> None:
        anchors = self._ledger_anchors()
        bundle = self._bundle(anchors)
        with tempfile.TemporaryDirectory() as directory:
            ledger = self._write_ledger(Path(directory) / "ledger.sqlite3", anchors)
            verdict = release.evaluate_release_gate(
                bundle,
                owner_approval=owner_approval_for(bundle),
                ledger_path=ledger,
                verify_ledger=False,
            )
            self.assertFalse(verdict.summary["ledger"]["verified"])
            self.assertNotIn(
                release.LEDGER_VIOLATION_DIGEST_MISMATCH, verdict.violations
            )

    def test_verify_ledger_detects_score_pred_prob_active_and_comparator_tampering(self) -> None:
        anchors = self._ledger_anchors()
        origin = int(anchors[0].origin_epoch)
        horizon = int(anchors[0].horizon_minutes)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            clean = self._write_ledger(root / "clean.sqlite3", anchors)
            clean_digest = self._expected_digest(clean)
            bundle = self._bundle(anchors, ledger_digest_sha256=clean_digest)

            energy_tamper = self._write_ledger(
                root / "energy_tamper.sqlite3",
                anchors,
                energy_override=(origin, horizon, "V3.2", 999.0),
            )
            self.assertEqual(
                set(
                    release.verify_ledger_digest(
                        energy_tamper, expected_digest=clean_digest, bundle=bundle
                    )
                ),
                {
                    release.LEDGER_VIOLATION_DIGEST_MISMATCH,
                    release.LEDGER_VIOLATION_PREDICTION_MISMATCH,
                },
            )

            toman_tamper = self._write_ledger(
                root / "toman_tamper.sqlite3",
                anchors,
                pred_toman_shift=(origin, horizon, "B0_zero", 10_000_000.0),
            )
            self.assertIn(
                release.LEDGER_VIOLATION_PREDICTION_MISMATCH,
                release.verify_ledger_digest(
                    toman_tamper, expected_digest=clean_digest, bundle=bundle
                ),
            )

            prob_tamper = self._write_ledger(
                root / "prob_tamper.sqlite3",
                anchors,
                prob_up_override=(origin, horizon, "V3.2", 0.01),
            )
            self.assertIn(
                release.LEDGER_VIOLATION_PREDICTION_MISMATCH,
                release.verify_ledger_digest(prob_tamper, bundle=bundle),
            )

            active_tamper = self._write_ledger(
                root / "active_tamper.sqlite3",
                anchors,
                active_override=(origin, horizon, "V3.2", 0),
            )
            self.assertIn(
                release.LEDGER_VIOLATION_PREDICTION_MISMATCH,
                release.verify_ledger_digest(active_tamper, bundle=bundle),
            )

            missing_comp = self._write_ledger(
                root / "missing_comp.sqlite3",
                anchors,
                drop_comparator="X0",
            )
            self.assertIn(
                release.LEDGER_VIOLATION_MISSING_COMPARATOR,
                release.verify_ledger_digest(missing_comp, bundle=bundle),
            )

            pre_origin = self._write_ledger(
                root / "pre_origin.sqlite3",
                anchors,
                recorded_wall={origin: origin - 10},
            )
            self.assertIn(
                release.LEDGER_VIOLATION_NON_PROSPECTIVE,
                release.verify_ledger_digest(pre_origin, bundle=bundle),
            )

            verdict_missing = release.evaluate_release_gate(
                bundle,
                owner_approval=owner_approval_for(bundle),
                ledger_path=None,
                require_ledger=True,
            )
            self.assertIn(release.LEDGER_VIOLATION_REQUIRED, verdict_missing.violations)

            verdict_enforced = release.evaluate_release_gate(
                bundle,
                owner_approval=owner_approval_for(bundle),
                ledger_path=energy_tamper,
                verify_ledger=False,
                require_ledger=True,
            )
            self.assertTrue(verdict_enforced.summary["ledger"]["verified"])
            self.assertIn(
                release.LEDGER_VIOLATION_PREDICTION_MISMATCH,
                verdict_enforced.violations,
            )


if __name__ == "__main__":
    unittest.main()











