import json
from pathlib import Path
import shutil
import tempfile
import unittest

import lightgbm as lgb
import numpy as np

from core.market_intelligence.melted_gold_dashboard_view import render_melted_gold_forecast_center
from core.market_intelligence.private_gold_bubble_direct import (
    _constrain_probabilities,
    _feasible_joint,
    _joint_from_forecast,
    evaluate_direct_transitions,
    joint_outcomes,
)
from core.market_intelligence.private_gold_bubble_discovery import discover_patterns
from core.market_intelligence.private_gold_bubble_features import (  # noqa: F401
    MarketCandidates,
    add_quote_event_candidates,
    build_market_candidates,
    extract_book_seeds,
)
from core.market_intelligence.private_gold_bubble_reference import (
    BubbleReference,
    bubble_reference_at,
    latest_observed_bubble,
)
from core.market_intelligence.private_gold_bubble_research import (
    BUBBLE_REPORT_SCHEMA,
    BubbleLabels,
    _evaluate_horizon,
    _reference_and_market_features,
    label_bubble_changes,
)
from core.market_intelligence.private_gold_bubble_transitions import (
    TRANSITIONS,
    distribution_losses,
    forecast_transitions,
    historical_origin_scenario,
    matched_factor_conditions,
    transition_classes,
)
from core.market_intelligence.private_gold_factor_features import (
    ExternalQuoteTick,
    ScrubbedOfferTick,
    parity_price_toman,
)
from core.market_intelligence.private_gold_research_core import HORIZON_BY_NAME
from core.market_intelligence.private_gold_research_display import (
    inspect_display_report_status,
    load_bubble_display,
)
from core.market_intelligence.private_gold_research_inputs import MarketReplay, load_quote_records


START = 1_800_000_000


def test_transition_distinguishes_crossing_widening_compression_and_noise():
    initial = np.asarray([-30, -30, -30, -30, 30, 30, 30, 30, 0, 0, 0])
    change = np.asarray([45, -15, 15, 10, -45, 15, -15, -10, 11, -11, 10])
    result = [TRANSITIONS[i] for i in transition_classes(initial, change)]
    assert result == [
        "ENTER_POSITIVE", "MORE_NEGATIVE", "TOWARD_PARITY", "STABLE",
        "ENTER_NEGATIVE", "MORE_POSITIVE", "TOWARD_PARITY", "STABLE",
        "ENTER_POSITIVE", "ENTER_NEGATIVE", "STABLE",
    ]


def test_probabilities_are_consistent_with_one_distribution_at_the_boundaries():
    samples = np.tile(np.asarray([-50, -40, -30, -20, -10, 0, 10, 20, 30, 40, 50]), 31)
    initial = np.asarray([-30, 0, 30])
    level = np.asarray([-2, 0, 4])
    forecast = forecast_transitions(initial, level, np.zeros(samples.size), samples)
    np.testing.assert_allclose(forecast.probabilities.sum(axis=1), 1.0)
    for row, start in enumerate(initial):
        changes = samples + level[row]
        classes = transition_classes(np.full(samples.size, start), changes)
        empirical = np.bincount(classes, minlength=len(TRANSITIONS)) / samples.size
        np.testing.assert_allclose(forecast.probabilities[row], empirical, atol=1 / samples.size)
        assert abs(forecast.positive_probability[row] - np.mean(start + changes > 0)) < 1 / samples.size
        assert abs(forecast.negative_probability[row] - np.mean(start + changes < 0)) < 1 / samples.size
    assert np.all(forecast.lower_change_bps <= forecast.median_change_bps)
    assert np.all(forecast.median_change_bps <= forecast.upper_change_bps)


def test_joint_direction_keeps_exact_zero_and_a_coherent_transition_law():
    basis = np.repeat([-30.0, -10.0, 0.0, 10.0, 30.0], 5)
    target = np.tile([-50, -10, 0, 10, 50], 5)
    target[::5] = -basis[::5]
    allowed = _feasible_joint(basis)
    assert allowed.reshape(len(basis), -1)[np.arange(basis.size), joint_outcomes(basis, target)].all()
    historical = forecast_transitions(basis, np.zeros(basis.size), basis, target)
    joint = _joint_from_forecast(basis, historical)
    assert not np.any(joint[~allowed])
    np.testing.assert_allclose(joint.sum(axis=2), historical.probabilities)
    np.testing.assert_allclose(joint.sum(axis=1)[:, 0], historical.negative_probability)
    np.testing.assert_allclose(joint.sum(axis=1)[:, 2], historical.positive_probability)
    impossible = np.asarray([2])  # entering positive is impossible when already positive
    result = _constrain_probabilities(np.ones((1, 1)), impossible, basis[-1:], joint[-1:])
    np.testing.assert_allclose(result, joint[-1:])


def test_direct_transition_forecast_learns_a_planted_sign_change_with_two_classes():
    rng = np.random.default_rng(59)
    origins = np.asarray([START + 86_400 * day + 300 * row for day in range(50) for row in range(24)])
    basis = np.full(origins.size, -35.0)
    signal = rng.normal(size=origins.size)
    target = np.where(signal > 0, 65.0, -25.0)
    matrix = np.column_stack((basis, np.zeros(basis.size), signal, rng.normal(size=basis.size)))
    spec = HORIZON_BY_NAME["15m"]
    result = evaluate_direct_transitions(
        origins, origins + spec.maturity_seconds, target, basis, matrix, spec,
        threads=1, horizon_count=1, forward_start=int(origins[-40]),
    )
    assert all(fold["training_classes"] == 2 for fold in result["folds"])
    assert all(fold["latest_fit_maturity_epoch"] < fold["first_calibration_epoch"] for fold in result["folds"])
    assert all(fold["latest_calibration_maturity_epoch"] < fold["first_holdout_epoch"] for fold in result["folds"])
    assert result["comparisons"]["direct_calibrated_vs_past_state"]["sign"]["supported"]
    assert result["scores"]["direct_calibrated"]["sign"] < result["scores"]["past_state"]["sign"] / 2
    assert result["forward"]["rows"] == 40


def test_asymmetric_scales_preserve_coherence_between_intervals_and_transition_probabilities():
    residuals = np.tile(np.asarray([-5.0, -2.0, 0.0, 2.0, 5.0]), 40)
    start = np.asarray([-20.0, 0.0, 20.0])
    center = np.asarray([0.0, 2.0, -2.0])
    left, right = np.asarray([10.0, 4.0, 2.0]), np.asarray([2.0, 4.0, 10.0])
    prediction = forecast_transitions(start, center, np.zeros(residuals.size), residuals, scales=(left, right))
    for row in range(start.size):
        samples = center[row] + residuals * np.where(residuals < 0, left[row], right[row])
        labels = transition_classes(np.full(samples.size, start[row]), samples)
        empirical = np.bincount(labels, minlength=len(TRANSITIONS)) / samples.size
        np.testing.assert_allclose(prediction.probabilities[row], empirical, atol=1 / samples.size)
        np.testing.assert_allclose(
            [prediction.lower_change_bps[row], prediction.median_change_bps[row], prediction.upper_change_bps[row]],
            np.quantile(samples, [0.1, 0.5, 0.9]),
        )
    losses = distribution_losses(prediction, start, center)
    np.testing.assert_array_equal(losses[:, 2], prediction.upper_change_bps - prediction.lower_change_bps)


def test_latest_state_scenario_cannot_see_its_unmatured_history():
    origins = START + 1_800 * np.arange(90)
    maturities = origins + 3_600
    basis = np.full(origins.size, 37.0)
    change = np.sin(np.arange(origins.size) / 3) * 40
    initial = historical_origin_scenario(origins, maturities, basis, change, evidence_blocks=8)
    change[maturities >= origins[-1]] = 900
    after_edit = historical_origin_scenario(origins, maturities, basis, change, evidence_blocks=8)
    assert initial == after_edit
    assert initial["status"] == "HISTORICAL_STATE_BASELINE"
    assert initial["latest_training_maturity_epoch"] < initial["origin_epoch"]
    weekly = historical_origin_scenario(origins, maturities, basis, change, evidence_blocks=2)
    assert weekly["status"] == "LIMITED_HISTORY"
    assert "transition_probabilities" not in weekly


def test_factor_quarters_compare_only_within_the_same_bubble_level_band():
    origins = START + 3_600 * np.arange(80)
    maturity = origins + 1_200
    levels = np.repeat([-20, -80], 40)
    change = np.tile([-20, 20], 40)
    folds = np.zeros(80, dtype=int)
    unmatched = np.repeat([-1, 1], 40)
    assert matched_factor_conditions(levels, change, unmatched, folds, origins, maturity) == {}
    both = matched_factor_conditions(levels, change, np.tile([-1, 1], 40), folds, origins, maturity)
    negative = both["NEGATIVE"]
    assert negative["high"]["mean_start_bps"] == negative["low"]["mean_start_bps"]
    assert negative["high"]["mean_change_bps"] == 20
    assert negative["low"]["transition_rates"]["MORE_NEGATIVE"] == 1


def test_observed_anchor_carries_last_close_and_pins_herat_tomorrow():
    quotes = [
        ExternalQuoteTick(START - 120, START - 110, "XAUUSD", 2_000),
        ExternalQuoteTick(START - 170, START + 10, "XAUUSD", 2_100),
        ExternalQuoteTick(START + 30, START + 50, "XAUUSD", 2_020),
        ExternalQuoteTick(START - 100, START - 90, "HERAT_TOMORROW", 150_000),
        ExternalQuoteTick(START + 59, START + 59, "HERAT_TODAY", 160_000),
        ExternalQuoteTick(START + 610, START + 610, "PAXG", 2_100),
        ExternalQuoteTick(START + 610, START + 611, "USDT_TOMAN", 150_000),
        ExternalQuoteTick(START + 620, START + 620, "HERAT_UNSPECIFIED", 170_000),
        ExternalQuoteTick(START + 1_290, START + 1_310, "HERAT_TODAY", 140_000),
    ]
    times = np.asarray([START, START + 25, START + 40, START + 60, START + 1_300, START + 172_800])
    reference, features = _reference_and_market_features(times, quotes)
    np.testing.assert_array_equal(reference.gold_usd, [2_000, 2_000, 2_000, 2_020, 2_020, 2_020])
    np.testing.assert_array_equal(reference.herat_toman, [150_000] * 6)
    assert not reference.herat_today.any()
    assert reference.herat_age[-1] > 1_200
    assert reference.parity[-1] == parity_price_toman(2_020, 150_000)
    assert features["herat_unspecified_age_s"][-1] == 172_180
    for row, origin in enumerate(times):
        assert bubble_reference_at(origin, reversed(quotes)).parity_toman == reference.parity[row]


def test_bubble_reference_never_falls_back_to_herat_today_or_unspecified():
    quotes = (
        ExternalQuoteTick(START - 120, START - 110, "XAUUSD", 2_000),
        ExternalQuoteTick(START - 100, START - 90, "HERAT_TODAY", 160_000),
        ExternalQuoteTick(START - 95, START - 85, "HERAT_UNSPECIFIED", 170_000),
    )
    latest = {"XAUUSD": quotes[0], "HERAT_TODAY": quotes[1], "HERAT_UNSPECIFIED": quotes[2]}
    reference = BubbleReference.from_quotes(latest)
    assert reference.herat is None
    assert reference.parity_toman == 0.0
    assert bubble_reference_at(START, quotes).parity_toman == 0.0
    offers = tuple(
        ScrubbedOfferTick(
            START + offset, START + offset, "PAPER_NORMAL", "TOMORROW", side, price,
            quantity=3, is_ml_spot_eligible=True,
        )
        for offset, side, price in ((5, "BUY", 34_000_000), (15, "SELL", 34_100_000))
    )
    assert latest_observed_bubble(START + 450, offers, quotes) is None


def _offer(offset, *, available=None, trade_form="PAPER_NORMAL", side="BUY", price=34_000_000):
    return ScrubbedOfferTick(
        START + offset, START + (offset if available is None else available), trade_form, "TOMORROW",
        side, price, quantity=3, is_ml_spot_eligible=True,
    )


def test_observed_bubble_uses_a_closed_bar_even_after_legacy_reference_expiry():
    quotes = (
        ExternalQuoteTick(START - 345_600, START - 345_595, "XAUUSD", 2_000),
        ExternalQuoteTick(START - 345_600, START - 345_590, "HERAT_TOMORROW", 150_000),
        ExternalQuoteTick(START - 345_600, START - 345_580, "HERAT_TODAY", 155_000),
        ExternalQuoteTick(START + 390, START + 390, "XAUUSD", 2_200),
    )
    offers = (_offer(5), _offer(15, side="SELL"), _offer(70, available=305, price=40_000_000), _offer(330))
    replay = MarketReplay(offers, quotes, 300, START + 450, {})
    assert len(replay.bars()[0]) == 0
    dataset, _ = replay.bars(use_observed_bubble_reference=True)
    live = latest_observed_bubble(START + 450, offers, quotes)
    assert dataset.bar_end_epoch == (START + 300,)
    assert live is not None
    assert live["channel_price_toman"] == dataset.bar_price_toman[0] == 34_000_000
    assert live["parity_toman"] == dataset.parity_price_toman[0] == parity_price_toman(2_000, 150_000)
    assert live["herat_series"] == "HERAT_TOMORROW"
    assert live["gold_age_seconds"] > 259_200
    rendered = render_melted_gold_forecast_center({"status": "NO_DATA", "observed_bubble": live}, None)
    assert 'id="mg-observed-bubble"' in rendered and "ارزش برابری · با هرات فردا" in rendered


def test_unknown_herat_settlement_is_preserved_as_a_separate_input(tmp_path):
    quotes = tmp_path / "quotes.jsonl"
    row = {
        "occurred_at_utc": START, "available_at_utc": START + 1, "series": "HERAT_TOMORROW",
        "settlement_term": "UNKNOWN", "price": 160_000,
    }
    quotes.write_text(json.dumps(row) + "\n", encoding="utf-8")
    values, provenance = load_quote_records(quotes)
    assert values[0].series == "HERAT_UNSPECIFIED"
    assert provenance["series"] == ["HERAT_UNSPECIFIED"]


def test_record_level_book_sequences_and_price_gaps_respect_arrival_time():
    offers = (
        _offer(10), _offer(20, trade_form="PHYSICAL", side="SELL", price=35_000_000),
        _offer(100, available=310, price=36_000_000), _offer(345, side="SELL", price=37_000_000),
    )
    origins = np.asarray([START + 300, START + 600])
    baseline = build_market_candidates(origins[:1], offers[:2], 300)
    complete = build_market_candidates(origins, offers, 300)
    for key, values in baseline.columns.items():
        np.testing.assert_equal(complete.columns[key][0], values[0])
    assert complete.coverage["book_spreads"] > 1
    gap = "paper_normal__tomorrow__buy__vs__physical__tomorrow__sell__spread"
    assert complete.columns[gap][0] < 0 < complete.columns[gap][1]
    sequence = "paper_normal__tomorrow__buy__then__physical__tomorrow__sell_15m"
    assert complete.columns[sequence][0] == 1


def test_quote_event_statistics_use_receipts_without_rewinding_the_quote_series():
    quotes = (
        ExternalQuoteTick(START + 10, START + 10, "XAUUSD", 2_000),
        ExternalQuoteTick(START + 20, START + 20, "XAUUSD", 2_005),
        ExternalQuoteTick(START + 15, START + 310, "XAUUSD", 1_900),
        ExternalQuoteTick(START + 330, START + 330, "XAUUSD", 2_006),
    )
    origins = np.asarray([START + 300, START + 600])
    output = MarketCandidates()
    add_quote_event_candidates(output, origins, quotes, 300)
    np.testing.assert_array_equal(output.columns["xauusd__quote_receipts_5m"], [2, 2])
    np.testing.assert_allclose(
        output.columns["xauusd__quote_rms_change_5m"], 10_000 * np.log([2_005 / 2_000, 2_006 / 2_005]),
        rtol=1e-6,
    )


def test_nonlinear_discovery_validates_a_planted_cross_market_condition():
    rng = np.random.default_rng(42)
    origins = np.asarray([
        START + 86_400 * day + 300 * row for day in range(75) for row in range(28)
    ])
    n = len(origins)
    matrix = rng.normal(size=(n, 6)).astype(np.float32)
    matrix[:, 0] *= 35
    target = -0.02 * matrix[:, 0] + 45 * ((matrix[:, 2] > 0) & (matrix[:, 3] < 0)) + rng.normal(size=n)
    spec = HORIZON_BY_NAME["15m"]
    names = ("bubble", "center", "fx_spread", "paper_book_gap", "noise1", "noise2")
    report = discover_patterns(
        origins, origins + spec.maturity_seconds, target, matrix, names, {name: name for name in names},
        spec, folds=3, min_train=120, min_evaluation=24, horizon_count=1, threads=1,
    )
    assert report["comparisons"]["mae_against_bubble_controls"]["supported"]
    assert report["rule_discovery_latest_label_maturity_epoch"] < report["folds"][0]["first_holdout_epoch"]
    assert all(fold["latest_calibration_maturity_epoch"] < fold["first_holdout_epoch"] for fold in report["folds"])
    assert any(
        {"fx_spread", "paper_book_gap"} <= {term["feature"] for term in rule["conditions"]}
        and (rule["amount"]["supported"] or rule["transition"]["supported"])
        for rule in report["rules"] if "amount" in rule
    )


def test_distribution_search_detects_risk_condition_with_symmetric_bubble_changes():
    rng = np.random.default_rng(108)
    origins = np.asarray([START + 86_400 * day + 300 * row for day in range(65) for row in range(32)])
    n = len(origins)
    values = rng.normal(size=(n, 5)).astype(np.float32)
    values[:, 0] *= 32
    wider = values[:, 2] > 0
    target = np.where(wider, 45, 4) * rng.choice([-1.0, 1.0], size=n)
    target += rng.normal(0, 0.6, size=n)
    spec = HORIZON_BY_NAME["15m"]
    names = ("basis", "center", "tiny_flow_signature", "noise1", "noise2")
    study = discover_patterns(
        origins, origins + spec.maturity_seconds, target, values, names, {name: name for name in names},
        spec, folds=3, min_train=120, min_evaluation=24, horizon_count=1, threads=1,
        regimes={"larger_moves": wider}, forward_start=int(origins[-120]),
    )
    result = study["distribution"]
    assert result["comparisons"]["past_state"]["interval"]["supported"]
    assert result["scores"]["conditional_shape"]["interval"] < result["scores"]["past_state"]["interval"]
    assert result["regimes"]["larger_moves"]["observed_median_absolute_change_bps"] > 40
    assert result["forward"]["rows"] == 120
    assert any(
        rule.get("interval", {}).get("supported") and
        any(term["feature"] == "tiny_flow_signature" for term in rule["conditions"])
        for rule in result["rules"]
    )


def test_bubble_label_is_the_ratio_change_and_waits_for_the_window():
    origins = (START, START + 900, START + 1_200)
    spec = HORIZON_BY_NAME["15m"]
    prices = np.asarray([105.0, 115.5, 120.0])
    parity = np.asarray([100.0, 110.0, 110.0])
    basis = 10_000 * np.log(prices / parity)
    pending = label_bubble_changes(origins, basis, spec, closed_cutoff=origins[1])
    assert np.isnan(pending.change_bps[0])

    outcome = label_bubble_changes(origins, basis, spec, closed_cutoff=origins[-1])
    assert outcome.target_positions[0] == 1
    assert abs(outcome.change_bps[0]) < 1e-10

    basis[1] = np.nan
    stale = label_bubble_changes(origins, basis, spec, closed_cutoff=origins[-1])
    assert np.isnan(stale.change_bps[0])


def test_planted_factor_survives_both_out_of_sample_comparisons():
    rng = np.random.default_rng(59)
    origins = np.asarray([
        START + 86_400 * day + 300 * row for day in range(50) for row in range(24)
    ])
    n = len(origins)
    matrix = rng.normal(size=(n, 4))
    target = -2 * matrix[:, 0] + 15 * matrix[:, 2] + rng.normal(size=n)
    spec = HORIZON_BY_NAME["15m"]
    labels = BubbleLabels(target, np.arange(n) + 3, origins + spec.maturity_seconds, n)
    report = _evaluate_horizon(
        origins, labels, matrix,
        {"BUBBLE_REVERSION": (0, 1), "ORDER_FLOW": (2,), "CHANNEL_PATTERNS": (3,)},
        ("bubble", "center", "planted_bid_imbalance", "unrelated_pattern"),
        spec, folds=3, min_train=120, min_evaluation=24,
    )
    assert report["ranking"][0] == "ORDER_FLOW"
    result = report["families"]["ORDER_FLOW"]
    assert result["grade"] == "SUPPORTED"
    assert result["simultaneous_interval_bps"][0] > 0
    assert result["control_comparison_interval_bps"][0] > 0
    assert result["example_feature_direction"] == "INCREASE"
    assert report["families"]["CHANNEL_PATTERNS"]["grade"] != "SUPPORTED"
    assert all(f["latest_fit_label_maturity_epoch"] < f["eval_start_epoch"] for f in report["folds"])
    direction = report["transitions"]
    assert direction["scored_rows"] > 0
    for fold in direction["folds"]:
        cal = fold["calibration"]
        assert cal["latest_fit_maturity_epoch"] < cal["first_residual_origin_epoch"]
        assert cal["latest_residual_maturity_epoch"] < cal["first_holdout_origin_epoch"]


def test_dashboard_projects_market_evidence_and_ignores_legacy_execution_fields(tmp_path):
    p = tmp_path / "bubble.json"
    report = {
        "schema_version": BUBBLE_REPORT_SCHEMA,
        "controlled_inputs": False,
        "target": {
            "outcome": "future_minus_origin_log_bubble_bps",
            "reference_market": "PAPER_NORMAL_TOMORROW",
            "market_inputs": ["offers", "quotes"],
        },
        "coverage": {
            "fresh_direct_reference_bars": 100, "closed_price_bars": 160, "last_direct_reference_epoch": START,
            "confirmed_execution_feed": {
                "first_contemporaneous_epoch": START - 86_400, "last_contemporaneous_epoch": START,
                "contemporaneous_executions": 130,
            },
        },
        "method": {"transition_neutral_band_bps": 10},
        "horizons": {"15m": {
            "holdout_rows": 99, "nonoverlapping_label_windows": 22,
            "discovery": {"tested_rules": 6, "distribution": {
                "tested_rules": 3, "nonoverlapping_windows": 22, "forward": {"windows": 5},
                "scores": {
                    "conditional_shape": {"transition": 0.6, "sign": 0.1, "interval": 42.0},
                    "past_state": {"transition": 0.65, "sign": 0.11, "interval": 50.0},
                },
                "comparisons": {"past_state": {"interval": {"supported": True}}},
                "rules": [{
                    "conditions": [{"label_fa": "تغییر تتر (bp)", "operator": ">", "threshold": 17}],
                    "holdout_rows": 25, "nonoverlapping_windows": 13,
                    "observed_median_change_bps": 5, "observed_median_absolute_change_bps": 12,
                    "observed_final_positive_share": 0.63, "interval": {"supported": True},
                }],
            }},
            "execution_evidence": {"tested_rules": 1, "nonoverlapping_windows": 10},
            "transitions": {
                "observed_by_start": {"NEGATIVE": {
                    "rows": 40, "nonoverlapping_windows": 10, "median_change_bps": -12,
                    "change_p10_bps": -30, "change_p90_bps": 10,
                    "final_positive_share": 0.1, "final_negative_share": 0.9,
                    "transition_rates": {"MORE_NEGATIVE": 0.6, "STABLE": 0.4},
                }},
                "latest_replay_scenario": {
                    "status": "HISTORICAL_STATE_BASELINE", "origin_epoch": START,
                    "start_bps": -17, "start_zone": "NEGATIVE", "median_change_bps": 2,
                    "change_p10_bps": -20, "change_p90_bps": 30,
                    "past_state_nonoverlapping_windows": 18,
                    "final_positive_probability": 0.25, "final_negative_probability": 0.75,
                    "transition_probabilities": {"MORE_NEGATIVE": 0.2, "STABLE": 0.8},
                },
            },
            "ranking": ["HERAT_DYNAMICS"], "families": {"HERAT_DYNAMICS": {
                "heldout_mae_gain_bps": 1.2, "gain_over_bubble_controls_bps": 1.8,
                "grade": "SUPPORTED", "example_feature": "herat_ret_15m_bps",
                "example_feature_direction": "INCREASE",
                "example_direction_repeated": True, "robust_to_stricter_freshness": False,
                "conditions": {"POSITIVE": {
                    "nonoverlapping_windows": 20,
                    "low": {"mean_change_bps": -12, "transition_rates": {"MORE_POSITIVE": 0.24}},
                    "high": {"mean_change_bps": 12, "transition_rates": {"MORE_POSITIVE": 0.42}},
                }},
            }},
        }},
    }
    p.write_text(json.dumps(report), encoding="utf-8")
    display = load_bubble_display(p)
    assert display is not None
    assert "execution_window" not in display
    assert "execution_evidence" not in display["horizons"]["15m"]
    rendered = render_melted_gold_forecast_center(None, None, bubble_research=display)
    assert 'id="mg-bubble"' in rendered
    assert "حرکت دلار هرات" in rendered and "جهت برآوردی افزایش حباب" in rendered
    assert "چه‌وقت حباب تغییر سمت می‌دهد؟" in rendered
    assert "منفی‌تر ۶۰.۰٪" in rendered and "مثبت ۱۰.۰٪" in rendered
    assert "برآورد از سابقهٔ وضعیت مشابه" in rendered and "مثبت ۲۵.۰٪" in rendered
    assert "مثبت‌تر در چارک بالا ۴۲.۰٪ و در چارک پایین ۲۴.۰٪" in rendered
    assert "شواهد در آزمون اصلی" in rendered and "شواهد پایدار در آزمون" not in rendered
    assert "علامت و دامنهٔ تغییر" in rendered and "شواهد پهنای تغییر" in rendered
    assert "آفرهای کاغذ فردا و مظنه‌های مرجع اونس و هرات" in rendered
    assert "۵ پنجره در نمونهٔ تازه‌تر" in rendered
    assert "اجرای ثبت‌شده" not in rendered
    assert "(bp)" not in rendered
    report["controlled_inputs"] = True
    p.write_text(json.dumps(report), encoding="utf-8")
    assert load_bubble_display(p) is None
    report["controlled_inputs"] = False
    del report["target"]["market_inputs"]
    p.write_text(json.dumps(report), encoding="utf-8")
    assert load_bubble_display(p) is None


REPO_ROOT = Path(__file__).resolve().parents[1]
DAY_SECONDS = 86_400
STEP_SECONDS = 300
TAIL_DAY = 9


def _cold_start_offers() -> list[ScrubbedOfferTick]:
    """Twelve days of flow plus two thin books a tail cache would lose."""

    offers = [
        ScrubbedOfferTick(
            START + day * DAY_SECONDS + minute * 60,
            START + day * DAY_SECONDS + minute * 60,
            "PAPER_NORMAL", "TOMORROW", "BUY",
            34_000_000 + (minute // 60) * 1_000, quantity=3, is_ml_spot_eligible=True,
        )
        for day in range(12)
        for minute in range(0, 1_440, 10)
    ]
    offers.append(ScrubbedOfferTick(
        START + DAY_SECONDS + 7_200, START + DAY_SECONDS + 7_200,
        "PAPER_SWIM", "TODAY", "SELL", 35_000_000, quantity=2, is_ml_spot_eligible=True,
    ))
    # Late arrival inside the tail window whose occurrence is older than the newest mark.
    offers.append(ScrubbedOfferTick(
        START + DAY_SECONDS + 3_600, START + TAIL_DAY * DAY_SECONDS + 2_400,
        "PAPER_SWIM", "TODAY", "SELL", 20_000_000, quantity=2, is_ml_spot_eligible=True,
    ))
    # A book that never posts inside the tail window at all.
    offers.append(ScrubbedOfferTick(
        START + 2 * DAY_SECONDS, START + 2 * DAY_SECONDS,
        "PAPER_REVERSE", "TOMORROW", "SELL", 36_500_000, quantity=1,
        is_ml_spot_eligible=True,
    ))
    return offers


def _window_end(offer: ScrubbedOfferTick) -> int:
    import math

    return max(
        (int(offer.occurred_epoch) // STEP_SECONDS + 1) * STEP_SECONDS,
        math.ceil(offer.effective_known_epoch / STEP_SECONDS) * STEP_SECONDS,
    )


class MeltedGoldColdStartTests(unittest.TestCase):
    """Workstream B: a thin-book seed restores full-history tail marks."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.folder = Path(tempfile.mkdtemp(prefix="v7-", dir=str(REPO_ROOT)))
        cls.addClassCleanup(shutil.rmtree, cls.folder, True)
        cls.offers = _cold_start_offers()
        cls.all_origins = np.arange(
            START + DAY_SECONDS, START + 12 * DAY_SECONDS, STEP_SECONDS, dtype=np.int64
        )
        cls.tail_origins = cls.all_origins[cls.all_origins >= START + TAIL_DAY * DAY_SECONDS]
        cls.full = build_market_candidates(cls.all_origins, cls.offers, STEP_SECONDS)
        cls.tail_start = int(cls.tail_origins[0]) - DAY_SECONDS
        cls.tail_offers = [
            offer for offer in cls.offers
            if cls.tail_start <= _window_end(offer) <= int(cls.all_origins[-1])
        ]
        cls.seeds = extract_book_seeds(cls.offers, before_epoch=cls.tail_start)
        cls.seeded = build_market_candidates(
            cls.tail_origins, cls.tail_offers, STEP_SECONDS, book_seeds=cls.seeds,
        )
        cls.offset = int(np.searchsorted(cls.all_origins, cls.tail_origins[0]))

    def test_extract_book_seeds_keeps_the_newest_known_mark_per_book(self) -> None:
        seeds = {
            (seed.trade_form, seed.settlement, seed.side): seed for seed in self.seeds
        }
        self.assertIn(("PAPER_NORMAL", "TOMORROW", "BUY"), seeds)
        self.assertIn(("PAPER_SWIM", "TODAY", "SELL"), seeds)
        self.assertIn(("PAPER_REVERSE", "TOMORROW", "SELL"), seeds)
        swim = seeds[("PAPER_SWIM", "TODAY", "SELL")]
        self.assertEqual(swim.clean_price_toman, 35_000_000)
        self.assertEqual(swim.occurred_epoch, START + DAY_SECONDS + 7_200)
        self.assertNotIn(("PAPER_NORMAL", "TOMORROW", "ALL"), seeds)
        for seed in self.seeds:
            self.assertLessEqual(seed.effective_known_epoch, self.tail_start)
        self.assertEqual(extract_book_seeds(self.offers, before_epoch=START - 1), ())
        ineligible = [
            ScrubbedOfferTick(
                START, START, "PAPER_SWIM", "TODAY", "SELL", None, quantity=1,
                is_ml_spot_eligible=True,
            ),
            ScrubbedOfferTick(
                START, START, "PAPER_SWIM", "TODAY", "SELL", 1_000, quantity=1,
                is_ml_spot_eligible=False,
            ),
        ]
        self.assertEqual(extract_book_seeds(ineligible, before_epoch=self.tail_start), ())

    def test_thin_book_marks_carry_into_the_tail_with_the_seed(self) -> None:
        thin = "paper_swim__today__sell__age_s"
        reverse = "paper_reverse__tomorrow__sell__age_s"
        unseeded = build_market_candidates(self.tail_origins, self.tail_offers, STEP_SECONDS)
        self.assertIn(thin, self.seeded.columns)
        self.assertIn(reverse, self.seeded.columns)
        self.assertNotIn(reverse, unseeded.columns)
        self.assertEqual(self.seeded.columns[thin][-1], self.full.columns[thin][-1])
        self.assertEqual(self.seeded.columns[reverse][-1], self.full.columns[reverse][-1])
        self.assertGreater(self.seeded.columns[reverse][-1], 9 * DAY_SECONDS)
        # The out-of-order older arrival must never replace the carried newer mark.
        self.assertGreater(unseeded.columns[thin][-1], self.seeded.columns[thin][-1])

    def test_every_shared_column_matches_the_full_history_slice(self) -> None:
        shared = sorted(set(self.full.columns) & set(self.seeded.columns))
        self.assertGreater(len(shared), 200)
        for key in shared:
            np.testing.assert_allclose(
                self.full.columns[key][self.offset:], self.seeded.columns[key],
                atol=1e-5, rtol=1e-6, equal_nan=True, err_msg=key,
            )

    def test_thin_book_flow_and_digits_stay_quiet_in_the_tail(self) -> None:
        prefix = "paper_reverse__tomorrow__sell__"
        for minutes in (5, 15, 60, 240):
            np.testing.assert_array_equal(
                self.seeded.columns[f"{prefix}arrivals_{minutes}m"], 0.0
            )
        self.assertTrue(
            np.isnan(self.seeded.columns[f"{prefix}digit_10000_3_15m"]).all()
        )

    def test_seeded_tail_matches_the_full_history_classifier(self) -> None:
        shared = sorted(set(self.full.columns) & set(self.seeded.columns))
        full_matrix = np.column_stack(
            [self.full.columns[name][self.offset:] for name in shared]
        )
        seeded_matrix = np.column_stack([self.seeded.columns[name] for name in shared])
        target = (np.arange(full_matrix.shape[0]) // 7) % 3
        model = lgb.LGBMClassifier(
            objective="multiclass", num_class=3, n_estimators=12, n_jobs=1,
            random_state=5, deterministic=True, force_col_wise=True, verbosity=-1,
        ).fit(full_matrix, target)
        difference = np.abs(
            model.predict_proba(full_matrix) - model.predict_proba(seeded_matrix)
        )
        self.assertLess(float(np.max(difference)), 1e-12)


def _bubble_report_document() -> dict:
    return {
        "schema_version": BUBBLE_REPORT_SCHEMA,
        "controlled_inputs": False,
        "target": {
            "outcome": "future_minus_origin_log_bubble_bps",
            "reference_market": "PAPER_NORMAL_TOMORROW",
            "market_inputs": ["offers", "quotes"],
        },
        "coverage": {
            "fresh_direct_reference_bars": 100,
            "closed_price_bars": 160,
            "last_direct_reference_epoch": START,
        },
        "method": {"transition_neutral_band_bps": 10},
        "horizons": {
            "15m": {
                "holdout_rows": 20,
                "nonoverlapping_label_windows": 5,
                "families": {},
                "ranking": [],
            }
        },
    }


def test_legacy_and_tomorrow_only_bubble_reports_both_load_as_observed(tmp_path):
    from core.market_intelligence.private_gold_bubble_reference import (
        BUBBLE_REFERENCE_POLICY,
        LEGACY_BUBBLE_REFERENCE_POLICIES,
    )

    document = _bubble_report_document()
    document["coverage"]["observed_reference_bars"] = 140
    path = Path(tmp_path) / "bubble.json"
    document["target"]["reference_policy"] = BUBBLE_REFERENCE_POLICY
    path.write_text(json.dumps(document), encoding="utf-8")
    fresh = load_bubble_display(path)
    assert fresh is not None
    assert fresh["observed_policy"] is True
    assert fresh["reference_policy"] == BUBBLE_REFERENCE_POLICY
    assert fresh["direct_bars"] == 140

    legacy_policy = next(iter(LEGACY_BUBBLE_REFERENCE_POLICIES))
    document["target"]["reference_policy"] = legacy_policy
    path.write_text(json.dumps(document), encoding="utf-8")
    legacy = load_bubble_display(path)
    assert legacy is not None
    assert legacy["observed_policy"] is True
    assert legacy["reference_policy"] == legacy_policy
    assert legacy["direct_bars"] == 140


class MeltedGoldDashboardOrderTests(unittest.TestCase):
    """Workstream A wiring: live first, one numbered research study at the end."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.folder = Path(tempfile.mkdtemp(prefix="v7-", dir=str(REPO_ROOT)))
        cls.addClassCleanup(shutil.rmtree, cls.folder, True)

    def _display(self) -> dict:
        path = self.folder / "bubble.json"
        path.write_text(json.dumps(_bubble_report_document()), encoding="utf-8")
        display = load_bubble_display(path)
        self.assertIsNotNone(display)
        return display

    def test_research_section_follows_every_live_section(self) -> None:
        rendered = render_melted_gold_forecast_center(
            {"status": "NO_DATA"}, None, bubble_research=self._display()
        )
        self.assertLess(rendered.index("پیش‌بینی زندهٔ آب‌شده در این لحظه"),
                        rendered.index('id="mg-bubble"'))
        self.assertNotIn('id="mg-now"', rendered)
        nav = rendered[rendered.index('<nav class="mg-nav"') : rendered.index("</nav>")]
        self.assertEqual(nav.count("data-mg-jump="), 1)
        self.assertIn('<b>۱</b>پژوهش حباب', nav)

    def test_display_status_reports_ok_missing_and_rejected(self) -> None:
        path = self.folder / "status.json"
        path.write_text(json.dumps(_bubble_report_document()), encoding="utf-8")
        healthy = inspect_display_report_status(path, kind="bubble")
        self.assertEqual(healthy["status"], "OK")
        self.assertEqual(healthy["schema_version"], BUBBLE_REPORT_SCHEMA)
        self.assertEqual(healthy["market_inputs"], ["offers", "quotes"])
        self.assertIsNone(healthy["reason"])
        self.assertNotIn(str(self.folder), json.dumps(healthy))

        missing = inspect_display_report_status(self.folder / "absent.json", kind="bubble")
        self.assertEqual(missing["status"], "MISSING")

        path.write_text("{not json", encoding="utf-8")
        self.assertEqual(
            inspect_display_report_status(path, kind="bubble")["status"], "INVALID_JSON"
        )

        document = _bubble_report_document()
        document["controlled_inputs"] = True
        path.write_text(json.dumps(document), encoding="utf-8")
        rejected = inspect_display_report_status(path, kind="bubble")
        self.assertEqual(rejected["status"], "REJECTED")
        self.assertEqual(rejected["reason"], "synthetic_controlled_data")

        document = _bubble_report_document()
        del document["target"]["market_inputs"]
        path.write_text(json.dumps(document), encoding="utf-8")
        rejected = inspect_display_report_status(path, kind="bubble")
        self.assertEqual(rejected["reason"], "missing_or_mismatched_market_inputs")

        document = _bubble_report_document()
        document["schema_version"] = "private-gold-research-report-v1"
        path.write_text(json.dumps(document), encoding="utf-8")
        self.assertEqual(
            inspect_display_report_status(path, kind="bubble")["reason"], "schema_mismatch"
        )
        self.assertEqual(
            inspect_display_report_status(path, kind="research")["reason"],
            "synthetic_controlled_data",
        )

        path.write_text(json.dumps(_bubble_report_document()), encoding="utf-8")
        with self.assertRaises(ValueError):
            inspect_display_report_status(path, kind="other")
