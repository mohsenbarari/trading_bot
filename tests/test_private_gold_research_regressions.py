import json
from dataclasses import replace

import pytest

from core.market_intelligence.private_gold_factor_features import empty_bar_dataset
from core.market_intelligence.private_gold_research_combined import PairedPrediction, fit_combined_horizon
from core.market_intelligence.private_gold_research_core import HORIZON_BY_NAME
from core.market_intelligence.private_gold_research_fixtures import synthetic_replay
from core.market_intelligence.private_gold_research_inputs import (
    OfferRecord,
    ResearchInputError,
    causal_clean_offers,
    load_news_releases,
    load_offer_records,
)
from core.market_intelligence.private_gold_research_market import (
    BASELINE_PERSISTENCE,
    MODEL_NAME,
    OofRow,
    _forecast_policy,
    build_market_origins,
)
from core.market_intelligence.private_gold_research_news import build_news_features
from core.market_intelligence.private_gold_research_pipeline import (
    REPORT_FILENAME,
    ResearchConfig,
    build_artifact,
    infer_last_closed_origin,
    run_research,
)
from scripts.private_gold_research import main


def offer(occurred, available, price, *, clean=True):
    return OfferRecord(
        occurred_epoch=occurred,
        available_epoch=available,
        trade_form="PAPER_NORMAL",
        settlement="TOMORROW",
        side="BUY",
        price_toman=price,
        price_is_clean=clean,
        quantity=1,
        scrub_status="CLEAN",
        is_ml_spot_eligible=True,
        deferred_day_tag=None,
        gram_note=None,
    )


def test_late_offers_cannot_enter_earlier_price_cleaning():
    ordinary = [offer(t, t, 80_000_000) for t in range(1000, 1005)]
    late = [offer(t, 1300, 81_000_000) for t in range(1010, 1020)]
    target = offer(1100, 1100, 80_000_000, clean=False)
    first, _ = causal_clean_offers([*ordinary, target])
    replay, _ = causal_clean_offers([*ordinary, *late, target])
    assert next(tick for tick in replay if tick.occurred_epoch == 1100) == first[-1]


def test_earlier_target_does_not_close_the_nearest_bar_window():
    week = 7 * 86400
    tolerance = 43200
    origin = 1_800_000_000
    early = origin + week - tolerance
    timestamps = (origin, early)
    dataset = replace(
        empty_bar_dataset(),
        bar_end_epoch=timestamps,
        bar_price_toman=(80_000_000.0, 81_000_000.0),
        parity_price_toman=(80_000_000.0, 81_000_000.0),
        eligible_offer_count=(2, 2),
        features={name: (0.0, 0.0) for name in empty_bar_dataset().features},
    )
    target = build_market_origins(dataset).labels["7d"]
    assert target.target_epoch[0] == early
    assert target.maturity_epoch[0] == origin + week + tolerance


def test_consensus_can_be_known_before_release_and_actual_arrival(tmp_path):
    source = tmp_path / "news.jsonl"
    base = {
        "release_id": "JOBS_01",
        "event_code": "US_JOBS",
        "topic": "LABOR",
        "scheduled_at_utc": 1_800_000_000,
        "consensus": 20,
    }
    released = {**base, "published_at_utc": 1_800_000_000,
                "available_at_utc": 1_800_000_100, "local_insert_utc": 1_800_000_120,
                "revision": 2, "actual": 40}
    del released["consensus"]
    consensus = {**base, "published_at_utc": 1_799_999_600,
                 "available_at_utc": 1_799_999_601, "revision": 1}
    source.write_text(json.dumps(consensus) + "\n" + json.dumps(released) + "\n")
    rows, _ = load_news_releases(source)
    assert rows[0].consensus == 20 and rows[0].actual is None
    assert rows[1].actual == 40 and rows[1].consensus == 20
    assert rows[1].matured_epoch == 1_800_000_120
    before_release = (1_799_999_900, 1_800_000_010)
    horizon = HORIZON_BY_NAME["15m"]
    known_only = build_news_features(rows[:1], before_release, horizon)
    full_replay = build_news_features(rows, before_release, horizon)
    assert (known_only.matrix == full_replay.matrix).all()
    assert full_replay.last_evidence_epoch == (1_799_999_601,) * 2
    afterward = build_news_features(rows, (1_800_000_150,), horizon)
    assert afterward.last_evidence_epoch == (1_800_000_120,)


def test_offer_eligibility_cannot_be_a_truthy_string(tmp_path):
    source = tmp_path / "offers.jsonl"
    source.write_text(json.dumps({
        "occurred_at_utc": 1_800_000_000,
        "available_at_utc": 1_800_000_001,
        "trade_form": "PAPER_NORMAL",
        "settlement": "TOMORROW",
        "side": "BUY",
        "raw_price_toman": 80_000_000,
        "is_ml_spot_eligible": "false",
    }) + "\n")
    with pytest.raises(ResearchInputError, match="is_ml_spot_eligible"):
        load_offer_records(source)


def test_combiner_cannot_fit_with_earlier_origins_whose_labels_are_still_pending():
    start = 1_800_000_000
    pairs = [
        PairedPrediction(
            origin_index=index,
            origin_epoch=start + 300 * index,
            day_index=1,
            fold_index=index // 40,
            base_price_toman=80_000_000,
            market_bps=5,
            news_bps=15,
            realized_bps=10,
        )
        for index in range(120)
    ]
    blend, weight = fit_combined_horizon("7d", pairs)
    assert weight is None
    assert blend.fit_rows == 0


def test_market_policy_requires_labeled_gains_in_earlier_fold_blocks():
    start = 1_800_000_000
    rows = [
        OofRow(
            origin_index=i, origin_epoch=start + 1800 * i,
            day_index=1 + i // 25, fold_index=i // 25,
            base_price_toman=80_000_000, predicted_bps=20, realized_bps=21,
            target_epoch=start + 1800 * i + 900, maturity_epoch=start + 1800 * i + 1200,
        )
        for i in range(50)
    ]
    assert _forecast_policy(rows, rows[25].origin_epoch)["forecast_model"] == BASELINE_PERSISTENCE
    assert _forecast_policy(rows, rows[-1].maturity_epoch + 1)["forecast_model"] == MODEL_NAME


def test_frozen_models_abstain_when_replayed_before_fit():
    replay, news = synthetic_replay(bars=400)
    run = run_research(replay, news, config=ResearchConfig(
        horizons=("15m",), n_estimators=8, run_evidence=False,
    ))
    earlier = replace(replay, cutoff_epoch=replay.cutoff_epoch - 3600)
    scored = infer_last_closed_origin(build_artifact(run), earlier, news)
    assert scored["origin_epoch"] < scored["fitted_at_origin_epoch"]
    assert scored["lanes"]["market"]["horizons"]["15m"]["status"] == "ABSTAIN_ORIGIN_PRECEDES_FIT"
    assert scored["lanes"]["news"]["horizons"]["15m"]["status"] == "ABSTAIN_ORIGIN_PRECEDES_FIT"
    assert all(row["predicted_price_toman"] is None for row in scored["predictions"])


def test_invalid_news_input_leaves_the_market_artifact_and_report_identical(tmp_path):
    offers = tmp_path / "offers.jsonl"
    quotes = tmp_path / "quotes.jsonl"
    malformed = tmp_path / "rejected.jsonl"
    quotes.write_text("")
    malformed.write_text("{bad-json\n")
    start = 1_800_000_000
    rows = [
        {
            "occurred_at_utc": start + 300 * i + offset,
            "available_at_utc": start + 300 * i + offset + 1,
            "clean_price_toman": 80_000_000 + 1_000 * (i % 7),
            "trade_form": "PAPER_NORMAL",
            "settlement": "TOMORROW",
            "side": "BUY",
        }
        for i in range(150) for offset in (10, 30)
    ]
    offers.write_text("".join(json.dumps(row) + "\n" for row in rows))
    common = [
        "fit", "--offers", str(offers), "--quotes", str(quotes), "--horizons", "15m",
        "--n-estimators", "8", "--no-evidence", "--quiet",
    ]
    ordinary = tmp_path / "ordinary"
    rejected = tmp_path / "rejected"
    assert main([*common, "--output-dir", str(ordinary)]) == 0
    assert main([*common, "--output-dir", str(rejected), "--news", str(malformed)]) == 0
    checked = json.loads((rejected / REPORT_FILENAME).read_text())
    untreated = json.loads((ordinary / REPORT_FILENAME).read_text())
    assert untreated["target"]["market_inputs"] == ["offers", "quotes"]
    assert checked["lanes"]["market"] == untreated["lanes"]["market"]
    assert checked["provenance"]["news"]["status"] == "NEWS_INPUT_REJECTED"
    artifact_name = "private-gold-research-artifact-v1.json"
    assert json.loads((ordinary / artifact_name).read_text())["market"] == json.loads(
        (rejected / artifact_name).read_text()
    )["market"]
