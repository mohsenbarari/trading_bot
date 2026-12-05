import json

import numpy as np

from core.market_intelligence.melted_gold_dashboard_view import render_melted_gold_forecast_center
from core.market_intelligence.private_gold_bubble_research import (
    BUBBLE_REPORT_SCHEMA,
    BubbleLabels,
    _evaluate_horizon,
    _reference_and_market_features,
    label_bubble_changes,
)
from core.market_intelligence.private_gold_factor_features import ExternalQuoteTick, parity_price_toman
from core.market_intelligence.private_gold_research_core import HORIZON_BY_NAME
from core.market_intelligence.private_gold_research_display import load_bubble_display


START = 1_800_000_000


def test_direct_anchor_respects_arrival_age_and_the_tomorrow_market():
    quotes = [
        ExternalQuoteTick(START - 120, START - 110, "XAUUSD", 2_000),
        ExternalQuoteTick(START - 170, START + 10, "XAUUSD", 2_100),
        ExternalQuoteTick(START + 30, START + 50, "XAUUSD", 2_020),
        ExternalQuoteTick(START - 100, START - 90, "HERAT_TOMORROW", 150_000),
        ExternalQuoteTick(START + 59, START + 59, "HERAT_TODAY", 140_000),
        ExternalQuoteTick(START + 610, START + 610, "PAXG", 2_100),
        ExternalQuoteTick(START + 610, START + 611, "USDT_TOMAN", 150_000),
    ]
    times = np.asarray([START, START + 25, START + 40, START + 60, START + 620])
    direct, _ = _reference_and_market_features(times, quotes)
    assert direct.gold_usd[:4].tolist() == [2_000, 2_000, 2_000, 2_020]
    np.testing.assert_array_equal(direct.herat_toman[:4], [150_000] * 4)
    assert direct.parity[3] == parity_price_toman(2_020, 150_000)
    assert np.isnan(direct.parity[-1])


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


def test_dashboard_projects_bubble_evidence_separately_and_rejects_simulation(tmp_path):
    p = tmp_path / "bubble.json"
    report = {
        "schema_version": BUBBLE_REPORT_SCHEMA,
        "controlled_inputs": False,
        "target": {
            "outcome": "future_minus_origin_log_bubble_bps",
            "reference_market": "PAPER_NORMAL_TOMORROW",
        },
        "coverage": {"fresh_direct_reference_bars": 100, "closed_price_bars": 160,
                     "last_direct_reference_epoch": START},
        "horizons": {"15m": {
            "holdout_rows": 99, "nonoverlapping_label_windows": 22,
            "ranking": ["HERAT_DYNAMICS"], "families": {"HERAT_DYNAMICS": {
                "heldout_mae_gain_bps": 1.2, "gain_over_bubble_controls_bps": 1.8,
                "grade": "SUPPORTED", "example_feature": "herat_ret_15m_bps",
                "example_feature_direction": "INCREASE",
                "example_direction_repeated": True, "robust_to_stricter_freshness": False,
            }},
        }},
    }
    p.write_text(json.dumps(report), encoding="utf-8")
    display = load_bubble_display(p)
    rendered = render_melted_gold_forecast_center(None, None, bubble_research=display)
    assert 'id="mg-bubble"' in rendered
    assert "حرکت دلار هرات" in rendered and "جهت برآوردی افزایش حباب" in rendered
    assert "شواهد در آزمون اصلی" in rendered and "شواهد پایدار در آزمون" not in rendered
    report["controlled_inputs"] = True
    p.write_text(json.dumps(report), encoding="utf-8")
    assert load_bubble_display(p) is None
