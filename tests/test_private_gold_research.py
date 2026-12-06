"""Behavioural acceptance tests for the private-gold research paths.

Every test executes: no network, no database, no secret, no live write.  The
suite proves the contract that matters most:

1. the market lane is data/code-isolated from news (identical result when the
   news input is absent, changed, duplicated, delayed or deleted);
2. a release that becomes available after a cutoff cannot change an earlier
   forecast, and a later revision never rewrites an earlier origin;
3. targets are scored at the actual nearest-bar end, so a tolerance that
   crosses a fold boundary is purged and an open candle is never used;
4. the combined calibration uses past, matched, parent out-of-fold predictions
   and compares only on the paired support;
5. missing news is a typed state with an explicitly named market fallback, never
   a zero alpha;
6. factor evidence is measured at the independent-unit (day) level, and a family
   with too few days records its limit instead of a claim;
7. the CLI runs end to end on controlled data and writes a versioned report.
"""

from __future__ import annotations

import contextlib
from datetime import datetime, timezone
import importlib.util
import io
import json
import math
from pathlib import Path
import shutil
import tempfile
import unittest

import numpy as np

from core.market_intelligence.private_gold_research_combined import (
    MIN_PAIRED_ROWS,
    STATUS_ABSTAIN,
    STATUS_COMBINED_ACTIVE,
    STATUS_MARKET_FALLBACK,
    PairedPrediction,
    fit_combined_horizon,
    join_parent_oof,
)
from core.market_intelligence.private_gold_research_core import (
    MAX_ABS_FORECAST_BPS,
    RESEARCH_HORIZONS,
    expanding_folds,
    permute_day_blocks,
)
from core.market_intelligence.private_gold_factor_features import (
    DAY_OF_YEAR_FEATURES,
)
from core.market_intelligence.private_gold_research_fixtures import (
    synthetic_news_without_signal,
    synthetic_replay,
)
from core.market_intelligence.private_gold_research_inputs import (
    ResearchInputError,
    load_market_replay,
    load_news_releases,
    load_offer_records,
)
from core.market_intelligence.private_gold_research_market import (
    build_market_origins,
)
from core.market_intelligence.private_gold_research_news import (
    NEWS_FEATURE_NAMES,
    STATUS_EVIDENCE_UNAVAILABLE,
    STATUS_MODEL_NOT_VALIDATED,
    STATUS_NO_NEWS,
    STATUS_OK as NEWS_OK,
    build_news_features,
    run_news_lane,
)
from core.market_intelligence.private_gold_research_pipeline import (
    ARTIFACT_FILENAME,
    REPORT_FILENAME,
    ResearchConfig,
    build_artifact,
    infer_last_closed_origin,
    load_artifact,
    run_research,
    write_artifact,
    write_report,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPT_PATH = REPO_ROOT / "scripts" / "private_gold_research.py"
FAST_CONFIG = ResearchConfig(
    horizons=("15m", "2h"),
    n_estimators=25,
    folds=3,
    min_fit_rows=80,
    min_eval_rows=10,
    evidence_permutations=1,
    run_evidence=False,
)


def load_cli_module():
    spec = importlib.util.spec_from_file_location(
        "private_gold_research_cli", SCRIPT_PATH
    )
    if spec is None or spec.loader is None:  # pragma: no cover - defensive
        raise AssertionError("CLI module could not be loaded")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _news_release(**overrides):
    payload = {
        "release_id": "R00001",
        "event_code": "CPI_YOY",
        "topic": "INFLATION",
        "scheduled_at_utc": "2026-06-01T12:00:00Z",
        "published_at_utc": "2026-06-01T12:00:00Z",
        "available_at_utc": "2026-06-01T12:00:30Z",
        "revision": 1,
        "consensus": 0.2,
        "actual": 0.4,
        "surprise_z": 1.5,
        "sign": 1,
        "confidence": 0.8,
        "unit": "Z",
    }
    payload.update(overrides)
    return payload


def _write_jsonl(path: Path, records, header=None) -> Path:
    lines = []
    if header is not None:
        lines.append(json.dumps({"record_type": "HEADER", **header}))
    lines.extend(json.dumps(record) for record in records)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def _market_offer(**overrides):
    occurred = overrides.pop("occurred_epoch", 1_780_000_000)
    available = overrides.pop("available_epoch", occurred + 20)
    payload = {
        "occurred_at_utc": datetime.fromtimestamp(
            float(occurred), tz=timezone.utc
        ).isoformat(),
        "available_at_utc": datetime.fromtimestamp(
            float(available), tz=timezone.utc
        ).isoformat(),
        "trade_form": "PAPER_NORMAL",
        "settlement": "TOMORROW",
        "side": "BUY",
        "raw_price_toman": 115_000_000,
        "quantity": 5.0,
    }
    payload.update(overrides)
    return payload


def _external_quote(**overrides):
    payload = {
        "occurred_at_utc": "2026-06-01T12:00:00Z",
        "available_at_utc": "2026-06-01T12:00:00Z",
        "series": "XAUUSD",
        "price": 3_400.0,
    }
    payload.update(overrides)
    return payload


class ResearchTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.tempdir = Path(tempfile.mkdtemp(prefix="private-gold-research-"))

    def tearDown(self) -> None:
        shutil.rmtree(self.tempdir, ignore_errors=True)

    # -- helpers ------------------------------------------------------------

    def research_run(self, releases, *, bars: int = 400, config=None):
        replay, fixture_releases = synthetic_replay(bars=bars)
        feed = fixture_releases if releases is None else releases
        return run_research(
            replay,
            feed,
            config=config or FAST_CONFIG,
            news_provenance={"file": "test_feed", "records": len(feed)},
            synthetic=True,
        )


class MarketIsolationTests(ResearchTestCase):
    """Acceptance 1: the market lane cannot see the news input."""

    def test_market_result_identical_when_news_changes(self) -> None:
        _, fixture_releases = synthetic_replay(bars=400)
        baseline = self.research_run(fixture_releases)

        def clone(record, **changes):
            payload = {
                "release_id": record.release_id,
                "event_code": record.event_code,
                "topic": record.topic,
                "scheduled_epoch": record.scheduled_epoch,
                "published_epoch": record.published_epoch,
                "available_epoch": record.available_epoch,
                "revision": record.revision,
                "consensus": record.consensus,
                "actual": record.actual,
                "surprise_z": record.surprise_z,
                "sign": record.sign,
                "confidence": record.confidence,
                "unit": record.unit,
            }
            payload.update(changes)
            return type(record)(**payload)

        variants = {
            "absent": [],
            "modified": [
                clone(record, surprise_z=-2.5, sign=-1, confidence=0.2)
                for record in fixture_releases
            ],
            "duplicated": list(fixture_releases) + list(fixture_releases),
            "delayed": [
                clone(
                    record, available_epoch=record.available_epoch + 86_400
                )
                for record in fixture_releases
            ],
        }
        baseline_market = baseline.report["lanes"]["market"]
        for name, feed in variants.items():
            with self.subTest(variant=name):
                other = self.research_run(feed)
                other_market = other.report["lanes"]["market"]
                self.assertEqual(
                    json.dumps(other_market, sort_keys=True),
                    json.dumps(baseline_market, sort_keys=True),
                    "market lane result changed with the news feed",
                )
                self.assertEqual(other.market.latest, baseline.market.latest)

    def test_market_module_never_imports_the_news_lane(self) -> None:
        source = (
            REPO_ROOT
            / "core"
            / "market_intelligence"
            / "private_gold_research_market.py"
        ).read_text(encoding="utf-8")
        self.assertNotIn("private_gold_research_news", source)
        self.assertNotIn("NewsRelease", source)

    def test_market_lane_is_evaluated_without_any_news_record(self) -> None:
        run = self.research_run([], bars=400)
        market = run.report["lanes"]["market"]
        self.assertEqual(market["isolation"]["news_inputs_accepted"], 0)
        self.assertTrue(
            any(
                block.get("status") == "OK"
                for block in market["horizons"].values()
            )
        )
        self.assertEqual(run.report["lanes"]["news"]["status"], STATUS_NO_NEWS)


class NewsPointInTimeTests(ResearchTestCase):
    """Acceptance 2: later availability cannot move an earlier forecast."""

    def test_release_after_cutoff_cannot_change_earlier_forecast(self) -> None:
        replay, releases = synthetic_replay(bars=500)
        from core.market_intelligence.private_gold_research_inputs import (
            MarketReplay,
        )

        cutoff = int(replay.cutoff_epoch) - 300 * 200
        truncated = MarketReplay(
            offers=replay.offers,
            external_quotes=replay.external_quotes,
            bar_seconds=replay.bar_seconds,
            cutoff_epoch=cutoff,
            provenance=replay.provenance,
        )
        dataset, _ = truncated.bars()
        origins = build_market_origins(dataset)
        spec = RESEARCH_HORIZONS[0]
        early = [record for record in releases if record.available_epoch <= cutoff]
        late = [record for record in releases if record.available_epoch > cutoff]
        self.assertTrue(late, "fixture must contain a release after the cutoff")
        feature_full = build_news_features(releases, origins.origins, spec)
        feature_early = build_news_features(early, origins.origins, spec)
        np.testing.assert_array_equal(feature_full.matrix, feature_early.matrix)
        result_full = run_news_lane(origins, releases, horizons=[spec.name])
        result_early = run_news_lane(origins, early, horizons=[spec.name])
        self.assertEqual(result_full.latest, result_early.latest)
        self.assertEqual(
            result_full.report["horizons"][spec.name].get("metrics"),
            result_early.report["horizons"][spec.name].get("metrics"),
        )

    def test_later_revision_never_rewrites_an_earlier_origin(self) -> None:
        from core.market_intelligence.private_gold_research_inputs import (
            NewsRelease,
        )

        replay, releases = synthetic_replay(bars=300)
        dataset, _ = replay.bars()
        origins = build_market_origins(dataset)
        spec = RESEARCH_HORIZONS[0]
        cutoff = origins.origins[150]
        early = [record for record in releases if record.available_epoch <= cutoff]
        self.assertTrue(early)
        revised = None
        for record in early:
            if record.available_epoch <= cutoff - 3_600:
                revised = record
        self.assertIsNotNone(revised, "fixture needs an old release")
        base_matrix = build_news_features(early, origins.origins, spec).matrix
        late_revision = NewsRelease(
            release_id=revised.release_id,
            event_code=revised.event_code,
            topic=revised.topic,
            scheduled_epoch=revised.scheduled_epoch,
            published_epoch=revised.published_epoch,
            available_epoch=cutoff + 3_600,
            revision=2,
            consensus=revised.consensus,
            actual=revised.actual + 5.0,
            surprise_z=5.0,
            sign=-1,
            confidence=0.1,
            unit=revised.unit,
        )
        with_late_revision = build_news_features(
            list(early) + [late_revision], origins.origins, spec
        ).matrix
        early_rows = [
            index
            for index, origin in enumerate(origins.origins)
            if origin <= cutoff
        ]
        np.testing.assert_array_equal(
            base_matrix[early_rows], with_late_revision[early_rows]
        )
        self.assertTrue(
            any(
                not np.array_equal(base_matrix[index], with_late_revision[index])
                for index in range(len(origins.origins))
                if index not in early_rows
            ),
            "the revision must only appear once it has actually arrived",
        )
        landed_revision = NewsRelease(
            release_id=revised.release_id,
            event_code=revised.event_code,
            topic=revised.topic,
            scheduled_epoch=revised.scheduled_epoch,
            published_epoch=revised.published_epoch,
            available_epoch=revised.available_epoch + 60,
            revision=2,
            consensus=revised.consensus,
            actual=revised.actual + 5.0,
            surprise_z=5.0,
            sign=-1,
            confidence=0.1,
            unit=revised.unit,
        )
        landed = build_news_features(
            [landed_revision]
            + [
                record
                for record in early
                if record.release_id != revised.release_id
            ],
            origins.origins,
            spec,
        ).matrix
        self.assertFalse(
            np.array_equal(base_matrix, landed),
            "a revision available before the origin must change the feature row",
        )

    def test_scheduled_release_consensus_is_known_before_the_actual(self) -> None:
        from core.market_intelligence.private_gold_research_inputs import (
            NewsRelease,
        )

        origin = 1_780_000_800
        pending = NewsRelease(
            release_id="R00002",
            event_code="CPI_YOY",
            topic="INFLATION",
            scheduled_epoch=origin + 600,
            published_epoch=origin - 120,
            available_epoch=origin - 60,
            revision=1,
            consensus=-1.0,
            actual=None,
            surprise_z=None,
            sign=-1,
            confidence=0.5,
            unit="Z",
        )
        spec = RESEARCH_HORIZONS[0]
        matrix = build_news_features([pending], [origin], spec).matrix
        row = dict(zip(NEWS_FEATURE_NAMES, matrix[0]))
        self.assertGreater(row["news_pending_count_log1p"], 0.0)
        self.assertEqual(row["news_pending_assessed_direction"], -0.5)
        self.assertEqual(row["news_matured_surprise_z"], 0.0)
        self.assertEqual(row["news_recent_evidence"], 1.0)


class TemporalBoundaryTests(ResearchTestCase):
    """Acceptance 3: real target-bar end, nearest-bar maturity, closed candles."""

    def test_tolerance_beyond_fold_boundary_is_purged(self) -> None:
        epochs = tuple(range(0, 3_600, 300))
        # Worst case of the nearest-bar tolerance: the outcome bar sits at the
        # far edge of the +-300s window, so maturity = origin + 900 + 300.
        maturity = tuple(epoch + 1_200 for epoch in epochs)
        labels = tuple(1.0 for _ in epochs)
        folds = expanding_folds(
            epochs,
            maturity,
            labels,
            min_fit_rows=3,
            min_eval_rows=1,
            max_folds=2,
            eval_share=0.5,
        )
        self.assertEqual(len(folds), 2)
        first = folds[0]
        self.assertEqual(first.eval_start_epoch, 2_100)
        self.assertIn(2, first.fit_rows)
        self.assertNotIn(
            3,
            first.fit_rows,
            "a nominal origin+horizon purge would have leaked this label",
        )
        for fold in folds:
            for row in fold.fit_rows:
                self.assertLess(maturity[row], fold.eval_start_epoch)
        self.assertEqual(first.eval_rows, (7, 8, 9))

    def test_open_candle_is_excluded_and_label_bounds_use_the_real_bar(self) -> None:
        replay, _ = synthetic_replay(bars=200)
        last_bar_end = int(replay.cutoff_epoch)
        clipped = type(replay)(
            offers=replay.offers,
            external_quotes=replay.external_quotes,
            bar_seconds=replay.bar_seconds,
            cutoff_epoch=last_bar_end - 1,
            provenance=replay.provenance,
        )
        dataset, materialised = clipped.bars()
        self.assertEqual(materialised["dropped_open_bars"], 1)
        self.assertLessEqual(max(dataset.bar_end_epoch), last_bar_end - 1)
        origins = build_market_origins(dataset)
        for spec in RESEARCH_HORIZONS:
            target = origins.horizon(spec.name)
            self.assertEqual(len(target.values_bps), len(origins))
            for row, maturity in enumerate(target.maturity_epoch):
                target_epoch = target.target_epoch[row]
                if maturity < 0:
                    self.assertTrue(math.isnan(target.values_bps[row]))
                    continue
                self.assertEqual(
                    maturity, origins.origins[row] + spec.maturity_seconds
                )
                self.assertGreaterEqual(
                    target_epoch, origins.origins[row] + spec.seconds - spec.tolerance_seconds
                )
                self.assertLessEqual(
                    target_epoch, origins.origins[row] + spec.seconds + spec.tolerance_seconds
                )

    def test_unmatured_horizon_reports_insufficient_coverage(self) -> None:
        config = ResearchConfig(
            horizons=("15m", "7d"),
            n_estimators=25,
            folds=3,
            min_fit_rows=80,
            min_eval_rows=10,
            run_evidence=False,
        )
        run = self.research_run(None, bars=200, config=config)
        block = run.report["lanes"]["market"]["horizons"]["7d"]
        self.assertEqual(block["status"], "INSUFFICIENT_COVERAGE")
        self.assertIsNone(block["latest"]["predicted_price_toman"])
        self.assertEqual(block["finite_label_rows"], 0)


def _paired(rows):
    return [
        PairedPrediction(
            origin_index=index,
            origin_epoch=1_780_000_000 + index * 300 + fold * 86_400,
            day_index=20_260_601 + fold,
            fold_index=fold,
            base_price_toman=100_000_000.0,
            market_bps=market,
            news_bps=news,
            realized_bps=realized,
        )
        for index, (fold, market, news, realized) in enumerate(rows)
    ]


class CombinedLaneTests(ResearchTestCase):
    """Acceptance 4: past, matched OOF calibration and paired evidence."""

    def test_blend_is_fitted_on_past_blocks_only(self) -> None:
        rows = []
        for index in range(30):
            rows.append((0, 10.0, -10.0, 0.0))
        for index in range(30):
            rows.append((1, 4.0, -50.0, 4.0))
        for index in range(30):
            rows.append((2, 4.0, -50.0, 4.0))
        blend, weight = fit_combined_horizon("15m", _paired(rows))
        self.assertAlmostEqual(float(weight), 0.5, places=6)
        self.assertEqual(blend.fit_blocks, 1)
        self.assertEqual(blend.audit["fit_rows"], 30)
        self.assertEqual(blend.audit["evaluated_rows"], 60)
        self.assertFalse(blend.evaluation["incremental_skill"])
        self.assertEqual(blend.status, STATUS_MARKET_FALLBACK)
        self.assertEqual(len(blend.evaluation["blocks"]), 2)
        self.assertEqual(blend.evaluation["split"]["fit_blocks"], 1)

    def test_incremental_skill_needs_more_than_one_positive_block(self) -> None:
        rows = []
        for fold in range(3):
            for _ in range(30):
                rows.append((fold, 8.0, -8.0, 0.0))
        blend, weight = fit_combined_horizon("2h", _paired(rows))
        self.assertAlmostEqual(float(weight), 0.5, places=6)
        self.assertTrue(blend.evaluation["incremental_skill"])
        self.assertEqual(blend.status, STATUS_COMBINED_ACTIVE)
        self.assertGreaterEqual(blend.evaluation["positive_blocks"], 2)
        for block in blend.evaluation["blocks"]:
            self.assertGreater(block["delta_vs_stronger_parent_bps"], 0.0)
            self.assertEqual(block["stronger_parent"], "market")

    def test_join_requires_identical_origin_horizon_and_base(self) -> None:
        market = [
            {
                "origin_index": 0,
                "origin_epoch": 100,
                "day_index": 1,
                "fold_index": 0,
                "base_price_toman": 100.0,
                "predicted_bps": 1.0,
                "realized_bps": 2.0,
            },
            {
                "origin_index": 1,
                "origin_epoch": 400,
                "day_index": 1,
                "fold_index": 0,
                "base_price_toman": 101.0,
                "predicted_bps": 1.0,
                "realized_bps": 2.0,
            },
            {
                "origin_index": 2,
                "origin_epoch": 700,
                "day_index": 1,
                "fold_index": 0,
                "base_price_toman": 102.0,
                "predicted_bps": 1.0,
                "realized_bps": 2.0,
            },
        ]
        news = [
            {
                **market[0],
                "base_price_toman": 999.0,  # base mismatch
            },
            market[2],
        ]
        paired, audit = join_parent_oof(market, news)
        self.assertEqual(audit["base_mismatch"], 1)
        self.assertEqual(audit["origin_missing_in_news"], 1)
        self.assertEqual(audit["paired_rows"], 1)
        self.assertEqual(paired[0].origin_index, 2)

    def test_insufficient_paired_support_abstains(self) -> None:
        rows = [(0, 1.0, -1.0, 0.0)] * (MIN_PAIRED_ROWS - 1)
        blend, weight = fit_combined_horizon("24h", _paired(rows))
        self.assertEqual(blend.status, STATUS_ABSTAIN)
        self.assertIsNone(weight)

    def test_combined_lane_preserves_both_parent_outputs(self) -> None:
        run = self.research_run(None, bars=400)
        combined = run.report["lanes"]["combined"]
        for horizon, block in combined["horizons"].items():
            self.assertIn("parents", block)
            self.assertIn("market", block["parents"])
            self.assertIn("news", block["parents"])
            self.assertIn("audit", block)
            audit = combined["coverage_audit"][horizon]
            self.assertIn("market_oof_rows", audit)
            self.assertIn("news_oof_rows", audit)
            self.assertEqual(
                audit["paired_rows"] <= min(audit["market_oof_rows"], audit["news_oof_rows"]),
                True,
            )


class FallbackStateTests(ResearchTestCase):
    """Acceptance 5: missing evidence is typed, never a zero news alpha."""

    def test_silent_news_does_not_issue_a_news_number(self) -> None:
        replay, releases = synthetic_replay(bars=400)
        silent = synthetic_news_without_signal(releases)
        run = run_research(
            replay,
            silent,
            config=FAST_CONFIG,
            news_provenance={"file": "silent_feed", "records": len(silent)},
            synthetic=True,
        )
        for horizon in ("15m", "2h"):
            block = run.report["lanes"]["news"]["horizons"][horizon]
            self.assertFalse(block["validated"])
            self.assertIn(
                block["latest"]["status"],
                (STATUS_MODEL_NOT_VALIDATED, STATUS_EVIDENCE_UNAVAILABLE),
            )
            self.assertIsNone(block["latest"]["predicted_return_bps"])
            self.assertIsNone(block["latest"]["predicted_price_toman"])
            combined = run.report["lanes"]["combined"]["horizons"][horizon]
            self.assertEqual(combined["latest"]["status"], STATUS_MARKET_FALLBACK)
            self.assertEqual(
                combined["latest"]["predicted_price_toman"],
                run.market.latest[horizon]["predicted_price_toman"],
            )
            self.assertTrue(combined["latest"]["fallback_reason"])

    def test_no_news_input_falls_back_to_the_market_price(self) -> None:
        run = self.research_run([], bars=400)
        for horizon in ("15m", "2h"):
            news_block = run.report["lanes"]["news"]["horizons"][horizon]
            self.assertEqual(news_block["latest"]["status"], STATUS_NO_NEWS)
            self.assertIsNone(news_block["latest"]["predicted_price_toman"])
            combined = run.report["lanes"]["combined"]["horizons"][horizon]
            self.assertEqual(combined["latest"]["status"], STATUS_MARKET_FALLBACK)
            self.assertEqual(
                combined["latest"]["predicted_price_toman"],
                run.market.latest[horizon]["predicted_price_toman"],
            )
            self.assertEqual(
                combined["latest"]["fallback_reason"],
                "news_unavailable_for_combined_signal",
            )

    def test_empty_replay_abstains_without_a_number(self) -> None:
        from core.market_intelligence.private_gold_research_inputs import (
            MarketReplay,
        )

        empty = MarketReplay(
            offers=(),
            external_quotes=(),
            bar_seconds=300,
            cutoff_epoch=None,
            provenance={"contract_version": "test-empty"},
        )
        run = run_research(empty, [], config=FAST_CONFIG, synthetic=True)
        market = run.report["lanes"]["market"]
        self.assertEqual(market["status"], "INSUFFICIENT_COVERAGE")
        self.assertEqual(market["coverage"]["origins"], 0)
        for block in market["horizons"].values():
            self.assertIsNone(block["latest"]["predicted_price_toman"])
            self.assertEqual(block["latest"]["status"], "INSUFFICIENT_COVERAGE")
        self.assertEqual(run.report["lanes"]["combined"]["status"], STATUS_ABSTAIN)


class FactorEvidenceTests(ResearchTestCase):
    """Acceptance 6: temporal dependence and recorded evidence limits."""

    def test_day_block_permutation_keeps_within_day_dependence(self) -> None:
        from core.market_intelligence.private_gold_research_core import day_blocks

        days = [1, 1, 1, 2, 2, 2, 3, 3, 3]
        blocks = day_blocks(days)
        matrix = np.zeros((len(days), 2), dtype=np.float64)
        for position, day in enumerate(days):
            matrix[position, 0] = float(day)
        rng = np.random.default_rng(11)
        permuted = permute_day_blocks(matrix, [0], blocks, rng)
        for rows in blocks:
            values = permuted[list(rows), 0]
            self.assertEqual(len(set(values.tolist())), 1)
        self.assertEqual(sorted(set(permuted[:, 0].tolist())), [1.0, 2.0, 3.0])

    def test_evidence_status_and_day_level_uncertainty(self) -> None:
        short_config = ResearchConfig(
            horizons=("15m",),
            n_estimators=20,
            folds=3,
            min_fit_rows=80,
            min_eval_rows=10,
            run_evidence=True,
            evidence_permutations=1,
        )
        short = self.research_run(None, bars=400, config=short_config)
        short_block = short.report["lanes"]["market"]["evidence"]["15m"]
        self.assertEqual(short_block["status"], "INSUFFICIENT_COVERAGE")
        self.assertLess(short_block["eval_days"], 4)
        self.assertEqual(short_block["families"], {})

        long_config = ResearchConfig(
            horizons=("15m",),
            n_estimators=25,
            folds=3,
            min_fit_rows=150,
            min_eval_rows=20,
            run_evidence=True,
            evidence_permutations=1,
        )
        long_run = self.research_run(None, bars=1_800, config=long_config)
        block = long_run.report["lanes"]["market"]["evidence"]["15m"]
        self.assertEqual(block["status"], "OK")
        self.assertEqual(block["independent_unit"], "tehran_day")
        family = next(iter(block["families"].values()))
        self.assertEqual(
            family["measured_effect"]["evidence"], "paired_day_block_ablation"
        )
        self.assertEqual(len(family["measured_effect"]["ci95_bps"]), 2)
        self.assertIn("relative_importance_bps", family)
        self.assertEqual(family["scope"], "unproven_candidate_family")
        association = block["discovery_association"]
        self.assertTrue(association)
        self.assertTrue(
            all(
                item["scope"] == "discovery_association_only"
                for item in association.values()
            )
        )


class InputContractTests(ResearchTestCase):
    """Malformed, non-finite and untrusted data is rejected, not zeroed."""

    def offers_path(self, name: str, records, header=None) -> Path:
        return _write_jsonl(self.tempdir / name, records, header=header)

    def test_nonfinite_and_negative_prices_are_rejected(self) -> None:
        bad = _market_offer(raw_price_toman=float("nan"))
        with self.assertRaises(ResearchInputError):
            load_offer_records(self.offers_path("nan.jsonl", [bad]))
        with self.assertRaises(ResearchInputError):
            load_offer_records(
                self.offers_path("neg.jsonl", [_market_offer(raw_price_toman=-1)])
            )

    def test_availability_before_occurrence_is_rejected(self) -> None:
        bad = _market_offer(occurred_epoch=1_780_000_000, available_epoch=1_779_999_000)
        with self.assertRaises(ResearchInputError):
            load_offer_records(self.offers_path("early.jsonl", [bad]))

    def test_untrusted_availability_and_unknown_keys_are_rejected(self) -> None:
        bad = _market_offer(availability_trust="GUESSED")
        with self.assertRaises(ResearchInputError):
            load_offer_records(self.offers_path("trust.jsonl", [bad]))
        bad = _market_offer(color="gold")
        with self.assertRaises(ResearchInputError):
            load_offer_records(self.offers_path("keys.jsonl", [bad]))

    def test_price_unit_and_instrument_contract_is_enforced(self) -> None:
        path = self.offers_path(
            "unit.jsonl",
            [_market_offer()],
            header={"price_unit": "TOMAN_PER_COIN", "instrument": "MELTED_GOLD"},
        )
        with self.assertRaises(ResearchInputError):
            load_offer_records(path)
        path = self.offers_path(
            "bar.jsonl", [_market_offer()], header={"bar_seconds": 60}
        )
        with self.assertRaises(ResearchInputError):
            load_offer_records(path)

    def test_quote_outside_trusted_bounds_is_rejected(self) -> None:
        from core.market_intelligence.private_gold_research_inputs import (
            load_quote_records,
        )

        path = self.tempdir / "quotes.jsonl"
        _write_jsonl(path, [_external_quote(price=1.0)])
        with self.assertRaises(ResearchInputError):
            load_quote_records(path)

    def test_market_replay_excludes_records_marked_as_trades(self) -> None:
        offers = self.tempdir / "offers.jsonl"
        quotes = self.tempdir / "quotes.jsonl"
        offer = _market_offer(record_type="OFFER")
        quote = _external_quote(record_type="OFFER", series="HERAT_TOMORROW", price=120_000)
        _write_jsonl(offers, [offer])
        _write_jsonl(quotes, [quote])
        replay = load_market_replay(offers, quotes)
        self.assertEqual(len(replay.offers), 1)
        self.assertEqual(len(replay.external_quotes), 1)
        for path, record in ((offers, offer), (quotes, quote)):
            with self.subTest(path=path.name):
                _write_jsonl(path, [{**record, "record_type": "TRADE"}])
                with self.assertRaisesRegex(ResearchInputError, "record_type unsupported"):
                    load_market_replay(offers, quotes)
                _write_jsonl(path, [record])

    def test_news_contract_rejects_time_and_revision_errors(self) -> None:
        path = self.tempdir / "news_time.jsonl"
        _write_jsonl(
            path,
            [
                _news_release(
                    published_at_utc="2026-06-01T11:00:00Z",
                    available_at_utc="2026-06-01T11:30:00Z",
                )
            ],
        )
        with self.assertRaises(ResearchInputError):
            load_news_releases(path)

        naive = self.tempdir / "news_naive.jsonl"
        _write_jsonl(naive, [_news_release(available_at_utc="2026-06-01T12:00:30")])
        with self.assertRaises(ResearchInputError):
            load_news_releases(naive)

        duplicate = self.tempdir / "news_dup.jsonl"
        _write_jsonl(duplicate, [_news_release(), _news_release()])
        with self.assertRaises(ResearchInputError):
            load_news_releases(duplicate)

        out_of_order = self.tempdir / "news_order.jsonl"
        _write_jsonl(
            out_of_order,
            [
                _news_release(revision=2),
                _news_release(
                    revision=1, available_at_utc="2026-06-01T12:05:00Z"
                ),
            ],
        )
        with self.assertRaises(ResearchInputError):
            load_news_releases(out_of_order)

    def test_revisions_are_loaded_in_arrival_order(self) -> None:
        path = self.tempdir / "news_revisions.jsonl"
        _write_jsonl(
            path,
            [
                _news_release(revision=1),
                _news_release(
                    revision=2,
                    available_at_utc="2026-06-01T12:10:00Z",
                    surprise_z=2.0,
                ),
            ],
        )
        records, provenance = load_news_releases(path)
        self.assertEqual([record.revision for record in records], [1, 2])
        self.assertEqual(provenance["revisions"], 1)
        self.assertEqual(provenance["releases"], 1)


class ContractConsistencyTests(ResearchTestCase):
    """Gram-note policy and short-coverage calendar exclusion stay consistent."""

    def test_gram_note_is_disabled_in_both_paths_or_kept_by_provenance(self) -> None:
        records = [
            _market_offer(gram_note=130),
            _market_offer(gram_note=200, occurred_epoch=1_780_000_300),
        ]
        path = _write_jsonl(self.tempdir / "gram.jsonl", records)
        replay = load_market_replay(
            path, self._quote_path(), gram_note_policy="DISABLED"
        )
        self.assertTrue(all(tick.gram_weight_note is None for tick in replay.offers))
        self.assertEqual(
            replay.provenance["causal_cleaning"]["gram_note_dropped"], 2
        )
        proven = _write_jsonl(
            self.tempdir / "gram_proven.jsonl",
            records,
            header={
                "instrument": "MELTED_GOLD",
                "price_unit": "TOMAN_PER_MESGHAL_750",
                "gram_note_capture": "PROVEN",
            },
        )
        replay = load_market_replay(
            proven, self._quote_path(), gram_note_policy="PROVEN"
        )
        self.assertEqual(
            [tick.gram_weight_note for tick in replay.offers], [130, 200]
        )
        with self.assertRaises(ResearchInputError):
            load_market_replay(
                path, self._quote_path(), gram_note_policy="PROVEN"
            )

    def test_causal_price_cleaning_has_no_future_reference(self) -> None:
        baseline = [
            _market_offer(raw_price_toman=115_000_000),
            _market_offer(raw_price_toman=115_100_000, occurred_epoch=1_780_000_300),
        ]
        future = list(baseline) + [
            _market_offer(
                raw_price_toman=9_000_000_000,
                occurred_epoch=1_780_000_600,
            )
        ]
        first = load_market_replay(
            _write_jsonl(self.tempdir / "a.jsonl", baseline), self._quote_path()
        )
        second = load_market_replay(
            _write_jsonl(self.tempdir / "b.jsonl", future), self._quote_path()
        )
        self.assertEqual(
            [tick.clean_price_toman for tick in first.offers],
            [tick.clean_price_toman for tick in second.offers][:2],
        )

    def test_day_of_year_features_are_excluded_on_short_coverage(self) -> None:
        replay, releases = synthetic_replay(bars=400)
        dataset, _ = replay.bars()
        origins = build_market_origins(dataset)
        self.assertLess(origins.span_days, 365.0)
        for name in DAY_OF_YEAR_FEATURES:
            self.assertIn(name, origins.excluded_features)
            self.assertNotIn(name, origins.feature_names)
        run = run_research(
            replay, releases, config=FAST_CONFIG, synthetic=True
        )
        market = run.report["lanes"]["market"]
        self.assertEqual(market["features"]["excluded"], list(DAY_OF_YEAR_FEATURES))
        artifact = build_artifact(run, config=FAST_CONFIG)
        self.assertEqual(
            artifact["market"]["excluded_features"], list(DAY_OF_YEAR_FEATURES)
        )
        infer = infer_last_closed_origin(artifact, replay, releases)
        market_row = next(
            row for row in infer["predictions"] if row["lane"] == "market"
        )
        self.assertNotEqual(market_row["status"], "ABSTAIN_FEATURE_CONTRACT_MISMATCH")

    def _quote_path(self) -> Path:
        base = 1_780_000_000
        quotes = []
        for index in range(4):
            epoch = base + index * 300
            quotes.append(
                _external_quote(
                    occurred_at_utc=datetime.fromtimestamp(
                        epoch, tz=timezone.utc
                    ).isoformat(),
                    available_at_utc=datetime.fromtimestamp(
                        epoch, tz=timezone.utc
                    ).isoformat(),
                    series="XAUUSD",
                    price=3_400.0,
                )
            )
            quotes.append(
                _external_quote(
                    occurred_at_utc=datetime.fromtimestamp(
                        epoch, tz=timezone.utc
                    ).isoformat(),
                    available_at_utc=datetime.fromtimestamp(
                        epoch, tz=timezone.utc
                    ).isoformat(),
                    series="HERAT_TOMORROW",
                    price=350_000.0,
                )
            )
        return _write_jsonl(self.tempdir / "quotes_ok.jsonl", quotes)


class CliBehaviourTests(ResearchTestCase):
    """Acceptance 7: a normal CLI invocation writes versioned research output."""

    def test_fit_then_infer_on_controlled_data(self) -> None:
        cli = load_cli_module()
        output_dir = self.tempdir / "research"
        stdout = io.StringIO()
        with contextlib.redirect_stdout(stdout):
            exit_code = cli.main(
                [
                    "fit",
                    "--synthetic",
                    "--synthetic-bars",
                    "500",
                    "--horizons",
                    "15m",
                    "2h",
                    "--min-fit-rows",
                    "100",
                    "--min-eval-rows",
                    "12",
                    "--no-evidence",
                    "--output-dir",
                    str(output_dir),
                ]
            )
        self.assertEqual(exit_code, 0)
        summary = json.loads(stdout.getvalue())
        self.assertEqual(summary["schema_version"], "private-gold-research-report-v1")
        self.assertEqual(
            summary["real_world_acceptance"], "PENDING_CONTROLLED_OR_SYNTHETIC_INPUTS"
        )
        report_path = output_dir / REPORT_FILENAME
        artifact_path = output_dir / ARTIFACT_FILENAME
        ledger_path = output_dir / summary["outputs"]["held_out_forecasts"]
        self.assertTrue(report_path.is_file())
        self.assertTrue(artifact_path.is_file())
        oof = [json.loads(line) for line in ledger_path.read_text(encoding="utf-8").splitlines()]
        self.assertTrue(oof)
        self.assertTrue(all(row["origin_epoch"] < row["target_epoch"] <= row["maturity_epoch"] for row in oof))
        report = json.loads(report_path.read_text(encoding="utf-8"))
        for lane in ("market", "news", "combined"):
            self.assertIn(lane, report["lanes"])
        self.assertEqual(report["safety"]["writes_live_state"], False)
        self.assertGreater(
            report["lanes"]["market"]["coverage"]["median_offers_per_origin"], 0.0
        )
        self.assertTrue(report["predictions"])
        market_origin = report["lanes"]["market"]["horizons"]["15m"]["latest"][
            "origin_epoch"
        ]

        infer_path = output_dir / "infer.json"
        stdout = io.StringIO()
        with contextlib.redirect_stdout(stdout):
            exit_code = cli.main(
                [
                    "infer",
                    "--artifact",
                    str(artifact_path),
                    "--synthetic",
                    "--synthetic-bars",
                    "500",
                    "--horizons",
                    "15m",
                    "2h",
                    "--output",
                    str(infer_path),
                ]
            )
        self.assertEqual(exit_code, 0)
        infer = json.loads(infer_path.read_text(encoding="utf-8"))
        self.assertEqual(infer["schema_version"], "private-gold-research-infer-v1")
        self.assertEqual(infer["origin_epoch"], market_origin)
        self.assertEqual(len(infer["predictions"]), 6)
        market_rows = [
            row for row in infer["predictions"] if row["lane"] == "market"
        ]
        for row in market_rows:
            self.assertEqual(row["status"], "OK")
            self.assertGreater(row["base_price_toman"], 0.0)
            self.assertGreater(row["predicted_price_toman"], 0.0)
            self.assertLess(
                abs(row["predicted_return_bps"]),
                MAX_ABS_FORECAST_BPS[row["horizon"]] + 1e-9,
            )
            latest = report["lanes"]["market"]["horizons"][row["horizon"]]["latest"]
            self.assertEqual(row["predicted_price_toman"], latest["predicted_price_toman"])

    def test_live_paths_are_refused(self) -> None:
        cli = load_cli_module()
        with self.assertRaises(cli.OutputPathRejected):
            cli.guard_output_path(self.tempdir / "live-research")
        with self.assertRaises(cli.OutputPathRejected):
            cli.guard_output_path(Path("/srv/trading-bot/market-data/models/x"))
        exit_code = cli.main(
            [
                "fit",
                "--synthetic",
                "--synthetic-bars",
                "60",
                "--horizons",
                "15m",
                "--output-dir",
                str(self.tempdir / "live-out"),
            ]
        )
        self.assertEqual(exit_code, 2)

    def test_report_round_trip_is_strict_json(self) -> None:
        run = self.research_run(None, bars=300)
        report_path = write_report(run.report, self.tempdir / "strict")
        text = report_path.read_text(encoding="utf-8")
        self.assertNotIn("NaN", text)
        json.loads(text)
        artifact = build_artifact(run, config=FAST_CONFIG)
        artifact_path = write_artifact(artifact, self.tempdir / "strict")
        loaded = load_artifact(artifact_path)
        self.assertEqual(loaded["artifact_version"], artifact["artifact_version"])
        self.assertIn("15m", loaded["market"]["horizons"])


if __name__ == "__main__":
    unittest.main()
