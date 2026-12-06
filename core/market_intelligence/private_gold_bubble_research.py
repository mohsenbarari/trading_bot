"""Out-of-sample factor evidence for changes in the private melted-gold premium."""

from __future__ import annotations

from collections import Counter, deque
from dataclasses import dataclass
import math
from time import perf_counter
from typing import Any, Mapping, Sequence

import numpy as np
from sklearn.linear_model import Ridge

from core.market_intelligence.private_gold_bubble_discovery import discover_patterns
from core.market_intelligence.private_gold_bubble_features import (
    QUOTE_PAIRS,
    BookSeed,
    MarketCandidates,
    add_quote_event_candidates,
    build_market_candidates,
    quote_feature_label,
)
from core.market_intelligence.private_gold_bubble_reference import BUBBLE_REFERENCE_POLICY, latest_quotes_at
from core.market_intelligence.private_gold_factor_features import (
    BPS,
    EXOGENOUS_CALENDAR_FEATURES,
    INTRADAY_TIME_FEATURES,
    ORDER_FLOW_MICROSTRUCTURE_FEATURES,
    WEEKDAY_CLOSURE_FEATURES,
    CausalBarDataset,
    ExternalQuoteTick,
    OUNCE_TO_MESGHAL_705,
    forward_target_positions,
)
from core.market_intelligence.private_gold_bubble_transitions import (
    BUBBLE_BAND_BPS,
    brier_rows,
    factor_quartiles,
    forecast_transitions,
    historical_origin_scenario,
    matched_factor_conditions,
    observed_by_start,
    transition_classes,
)
from core.market_intelligence.private_gold_research_core import (
    HorizonSpec,
    bootstrap_mean_ci,
    day_blocks,
    expanding_folds,
    nonoverlapping_label_windows,
    resolve_horizons,
    tehran_day_index,
)
from core.market_intelligence.private_gold_research_inputs import MarketReplay


BUBBLE_REPORT_FILENAME = "private-gold-bubble-research-v1.json"
BUBBLE_REPORT_SCHEMA = "private-gold-bubble-research-v1"
OBSERVED_QUOTE_SERIES = (
    "XAUUSD", "HERAT_TODAY", "HERAT_TOMORROW", "HERAT_UNSPECIFIED", "USDT_TOMAN", "PAXG", "GOLD_UNION",
    "GOLD_AGGREGATE", "COIN_IMAM_TOMAN",
)
FRESH_COMPARISON_SECONDS = {"XAUUSD": 300, "HERAT_SELECTED": 600}
QUOTE_LAGS_MINUTES = (5, 15, 30, 60, 120, 240, 1_440)
CONTROL_COLUMNS = ("bubble_level_bps", "bubble_vs_recent_center_bps")
CONTROL_FAMILY = "BUBBLE_REVERSION"
FACTOR_GROUPS = {
    "HERAT_DYNAMICS": (
        "herat_ret_15m_bps", "herat_ret_60m_bps", "herat_ret_240m_bps",
        "herat_ret_1440m_bps", "herat_tomorrow_today_carry_bps",
    ),
    "XAU_DYNAMICS": ("xau_ret_15m_bps", "xau_ret_60m_bps", "xau_ret_240m_bps", "xau_ret_1440m_bps"),
    "TETHER_PAXG": (
        "usdt_herat_spread_bps", "usdt_herat_spread_chg_60m_bps",
        "usdt_ret_15m_bps", "usdt_ret_60m_bps", "paxg_xau_spread_bps",
    ),
    "ORDER_FLOW": ORDER_FLOW_MICROSTRUCTURE_FEATURES,
    "SETTLEMENT": (
        "deferred_offer_share_60m", "conditional_offer_share_60m", "physical_share_60m",
        "reverse_share_60m", "swim_share_60m", "today_settlement_share_60m",
        "reverse_bid_ask_spread_60m_bps", "swim_minus_normal_spread_60m_bps",
        "physical_tmr_minus_normal_60m_bps", "normal_tmr_minus_today_60m_bps",
    ),
    "LOCAL_CROSS_MARKET": ("coin_imam_bubble_bps", "union_to_parity_bps"),
    "CHANNEL_PATTERNS": (
        "lot2_share_15m", "lot3_share_15m", "lot3_buy_minus_sell_15m",
        "odd_10k_ending_share_15m", "rare_5k_ending_count_15m",
        "high_digit_80_90k_sell_count_15m", "mid_digit_30_60k_buy_count_15m",
        "whale_physical_today_buy_lot3_60m", "reverse_buy_lot23_count_15m",
        "swim_sell_lot23_count_15m", "contrarian_normal_sell_lot3_15m",
        "rapid_burst_lt2s_share_15m", "identical_motif_streak_max_15m",
        "crossed_book_count_15m",
    ),
    "CALENDAR_SESSION": EXOGENOUS_CALENDAR_FEATURES + INTRADAY_TIME_FEATURES + WEEKDAY_CLOSURE_FEATURES,
}
MIN_EVIDENCE_BLOCKS = 6
MIN_POSITIVE_FOLDS = 2
FAMILYWISE_CONFIDENCE = 0.95
RIDGE_PENALTY_PER_ROW = 0.02
MIN_CALIBRATION_ROWS = 40
MIN_PROBABILITY_FIT_ROWS = 60


@dataclass(frozen=True, slots=True)
class ReferenceSeries:
    parity: np.ndarray
    gold_usd: np.ndarray
    herat_toman: np.ndarray
    gold_age: np.ndarray
    herat_age: np.ndarray
    herat_today: np.ndarray


@dataclass(frozen=True, slots=True)
class BubbleLabels:
    change_bps: np.ndarray
    target_positions: np.ndarray
    maturity_epoch: np.ndarray
    candidate_rows: int


def _reference_and_market_features(
    origins: np.ndarray,
    quotes: Sequence[ExternalQuoteTick],
) -> tuple[ReferenceSeries, dict[str, np.ndarray]]:
    grid = np.unique(np.concatenate([origins] + [origins - minutes * 60 for minutes in QUOTE_LAGS_MINUTES]))
    values = {series: np.full(grid.size, np.nan) for series in OBSERVED_QUOTE_SERIES}
    ages = {series: np.full(grid.size, np.nan) for series in OBSERVED_QUOTE_SERIES}
    for row, (epoch, latest) in enumerate(latest_quotes_at(grid, quotes, OBSERVED_QUOTE_SERIES)):
        for series, quote in latest.items():
            values[series][row] = quote.price
            ages[series][row] = epoch - quote.occurred_epoch
    indexes = np.searchsorted(grid, origins)
    previous = {
        minutes: np.searchsorted(grid, origins - minutes * 60) for minutes in QUOTE_LAGS_MINUTES
    }

    def log_ratio(one: np.ndarray, other: np.ndarray) -> np.ndarray:
        return BPS * (np.log(one) - np.log(other))

    xau = values["XAUUSD"]
    tomorrow, today = values["HERAT_TOMORROW"], values["HERAT_TODAY"]
    use_today = np.isfinite(today) & (~np.isfinite(tomorrow) | (today > tomorrow))
    selected = np.fmax(tomorrow, today)
    selected_age = np.where(use_today, ages["HERAT_TODAY"], ages["HERAT_TOMORROW"])
    parity = xau * selected / OUNCE_TO_MESGHAL_705
    reference = ReferenceSeries(
        parity[indexes], xau[indexes], selected[indexes], ages["XAUUSD"][indexes],
        selected_age[indexes], use_today[indexes],
    )
    series_by_prefix = {
        "xau": xau, "herat": tomorrow, "herat_today": today, "herat_selected": selected,
        "herat_unspecified": values["HERAT_UNSPECIFIED"],
        "usdt": values["USDT_TOMAN"], "paxg": values["PAXG"],
        "union": values["GOLD_UNION"], "aggregate": values["GOLD_AGGREGATE"],
        "coin_imam": values["COIN_IMAM_TOMAN"],
    }
    features = {
        f"{prefix}_ret_{minutes}m_bps": log_ratio(series[indexes], series[previous[minutes]])
        for prefix, series in series_by_prefix.items()
        for minutes in QUOTE_LAGS_MINUTES
    }
    for left, right in QUOTE_PAIRS:
        spread = log_ratio(series_by_prefix[left], series_by_prefix[right])
        prefix = f"{left}_{right}_spread"
        features[f"{prefix}_bps"] = spread[indexes]
        for minutes in QUOTE_LAGS_MINUTES:
            features[f"{prefix}_chg_{minutes}m_bps"] = spread[indexes] - spread[previous[minutes]]
    features.update({
        "herat_tomorrow_today_carry_bps": features["herat_herat_today_spread_bps"],
        "herat_reference_is_today": np.where(np.isfinite(reference.herat_toman), reference.herat_today, np.nan),
        "herat_selected_age_s": reference.herat_age,
        "union_to_parity_bps": log_ratio(values["GOLD_UNION"][indexes], reference.parity),
    })
    features.update({f"{series.lower()}_age_s": age[indexes] for series, age in ages.items()})
    return reference, features


def label_bubble_changes(
    origins: Sequence[int], basis: np.ndarray, spec: HorizonSpec, *, closed_cutoff: int
) -> BubbleLabels:
    """Use the nearest price bar and require a comparable premium at both ends."""

    epochs = np.asarray(origins, dtype=np.int64)
    targets = np.asarray(
        forward_target_positions(origins, spec.seconds, spec.tolerance_seconds), dtype=np.int64
    )
    maturity = epochs + spec.maturity_seconds
    changes = np.full(len(epochs), np.nan)
    rows = np.flatnonzero(
        (targets > np.arange(len(epochs))) & (maturity <= closed_cutoff)
    )
    valid = rows[np.isfinite(basis[rows]) & np.isfinite(basis[targets[rows]])]
    changes[valid] = basis[targets[valid]] - basis[valid]
    return BubbleLabels(changes, targets, maturity, int(rows.size))


def _causal_center(origins: Sequence[int], basis: np.ndarray) -> np.ndarray:
    center = np.full(len(origins), np.nan)
    previous: deque[tuple[int, float]] = deque()
    for row, origin in enumerate(origins):
        while previous and previous[0][0] < origin - 86_400:
            previous.popleft()
        if previous:
            center[row] = float(np.median([value for _, value in previous]))
        if np.isfinite(basis[row]):
            previous.append((origin, float(basis[row])))
    return center


def _feature_matrix(
    dataset: CausalBarDataset, basis: np.ndarray, quote_features: Mapping[str, np.ndarray],
) -> tuple[np.ndarray, dict[str, tuple[int, ...]], tuple[str, ...]]:
    names = list(CONTROL_COLUMNS)
    center = _causal_center(dataset.bar_end_epoch, basis)
    columns = [basis, basis - center]
    groups = {CONTROL_FAMILY: tuple(range(len(columns)))}
    for family, members in FACTOR_GROUPS.items():
        present = [name for name in members if name in quote_features or name in dataset.features]
        groups[family] = tuple(range(len(columns), len(columns) + len(present)))
        names.extend(present)
        columns.extend(
            quote_features[name] if name in quote_features else np.asarray(dataset.feature(name), dtype=float)
            for name in present
        )
    return np.column_stack(columns), groups, tuple(names)


def _prepare_fold(
    fit: np.ndarray, test: np.ndarray
) -> tuple[np.ndarray, np.ndarray]:
    # Median imputation, scaling and winsorization are fitted on the past only.
    finite_fit = np.where(np.isfinite(fit), fit, np.nan)
    finite_test = np.where(np.isfinite(test), test, np.nan)
    medians = np.zeros(finite_fit.shape[1])
    enabled = np.any(np.isfinite(finite_fit), axis=0)
    medians[enabled] = np.nanmedian(finite_fit[:, enabled], axis=0)
    fit_values = np.where(np.isfinite(finite_fit), finite_fit, medians)
    test_values = np.where(np.isfinite(finite_test), finite_test, medians)
    lower, upper = np.quantile(fit_values, (0.01, 0.99), axis=0)
    # Retain low-frequency binary/count features outside a degenerate range.
    distinct = upper > lower
    fit_values[:, distinct] = np.clip(fit_values[:, distinct], lower[distinct], upper[distinct])
    test_values[:, distinct] = np.clip(test_values[:, distinct], lower[distinct], upper[distinct])
    center = fit_values.mean(axis=0)
    scale = fit_values.std(axis=0)
    variable = scale > 1e-12
    safe_scale = np.where(variable, scale, 1.0)
    standardized_fit = (fit_values - center) / safe_scale
    standardized_test = (test_values - center) / safe_scale
    standardized_test[:, ~variable] = 0.0
    return standardized_fit, standardized_test


def _evidence_blocks(
    origins: np.ndarray, maturities: np.ndarray, spec: HorizonSpec
) -> tuple[int, tuple[np.ndarray, ...]]:
    days_per_block = max(1, math.ceil(2 * spec.maturity_seconds / 86_400))
    origin_groups = np.asarray([tehran_day_index(t) // days_per_block for t in origins])
    maturity_groups = np.asarray([tehran_day_index(t) // days_per_block for t in maturities])
    rows = np.flatnonzero(origin_groups == maturity_groups)
    blocks = day_blocks(origin_groups[rows])
    return days_per_block, tuple(rows[np.asarray(group)] for group in blocks)


def _direction(
    coefficients: Sequence[float], holdout_gains: Sequence[float]
) -> str:
    if len(coefficients) < MIN_POSITIVE_FOLDS or sum(value > 0 for value in holdout_gains) < MIN_POSITIVE_FOLDS:
        return "UNCERTAIN"
    if all(value > 0 for value in coefficients):
        return "INCREASE"
    if all(value < 0 for value in coefficients):
        return "DECREASE"
    return "UNCERTAIN"


def _factor_evidence(
    losses_without: Sequence[np.ndarray], gains_with: Sequence[np.ndarray],
    blocks: Sequence[np.ndarray], interval_level: float,
) -> dict[str, Any]:
    differences, increments = np.concatenate(losses_without), np.concatenate(gains_with)
    block_gains = [float(differences[block].mean()) for block in blocks]
    increment_gains = [float(increments[block].mean()) for block in blocks]
    positive_folds = sum(float(delta.mean()) > 0 for delta in losses_without)
    positive_control_folds = sum(float(delta.mean()) > 0 for delta in gains_with)
    interval = None
    increment_interval = None
    if len(blocks) >= MIN_EVIDENCE_BLOCKS:
        interval = bootstrap_mean_ci(block_gains, level=interval_level, resamples=6_000)
        increment_interval = bootstrap_mean_ci(
            increment_gains, level=interval_level, resamples=6_000
        )
    supported = (
        interval is not None and interval[0] > 0
        and increment_interval is not None and increment_interval[0] > 0
        and min(positive_folds, positive_control_folds) >= MIN_POSITIVE_FOLDS
    )
    return {
        "grade": "SUPPORTED" if supported else "INSUFFICIENT_BLOCKS" if interval is None else "UNCERTAIN",
        "drop_gain": float(np.mean(block_gains)) if blocks else float(differences.mean()),
        "addition_gain": float(np.mean(increment_gains)) if blocks else float(increments.mean()),
        "simultaneous_interval": interval,
        "control_comparison_interval": increment_interval,
        "positive_folds": positive_folds,
        "positive_control_comparison_folds": positive_control_folds,
    }


def _transition_fold(
    origins: np.ndarray, maturity: np.ndarray, target: np.ndarray, matrix: np.ndarray,
    train_rows: np.ndarray, eval_rows: np.ndarray, families: dict[str, tuple[int, ...]],
) -> dict[str, Any] | None:
    """Fit on an earlier slice, calibrate on a later slice, and score the outer holdout."""

    n_calibration = max(MIN_CALIBRATION_ROWS, train_rows.size // 4)
    if n_calibration >= train_rows.size:
        return None
    calibration = train_rows[-n_calibration:]
    proper_train = train_rows[maturity[train_rows] < origins[calibration[0]]]
    if proper_train.size < MIN_PROBABILITY_FIT_ROWS:
        return None
    output_rows = np.concatenate((calibration, eval_rows))
    fit, predict = _prepare_fold(matrix[proper_train], matrix[output_rows])
    fit_y = target[proper_train]
    low, high = np.quantile(fit_y, (0.01, 0.99))
    if low < high:
        fit_y = np.clip(fit_y, low, high)
    alpha = max(1.0, RIDGE_PENALTY_PER_ROW * proper_train.size)
    basis = matrix[:, 0]
    initial = basis[eval_rows]
    changes = target[eval_rows]
    actual = transition_classes(initial, changes)
    all_columns = np.arange(matrix.shape[1])
    controls = list(families[CONTROL_FAMILY])

    def estimate(columns: Sequence[int]):
        if len(columns):
            estimate_y = Ridge(alpha=alpha).fit(fit[:, columns], fit_y).predict(predict[:, columns])
        else:
            estimate_y = np.full(output_rows.size, float(fit_y.mean()))
        return forecast_transitions(
            initial, estimate_y[n_calibration:], basis[calibration],
            target[calibration] - estimate_y[:n_calibration],
        )

    full = estimate(all_columns)
    full_loss = brier_rows(full.probabilities, actual)
    control_loss = brier_rows(estimate(controls).probabilities, actual)
    historical = forecast_transitions(
        initial, np.zeros(initial.size), basis[train_rows], target[train_rows]
    )
    historical_loss = brier_rows(historical.probabilities, actual)
    stable_loss = np.where(actual == transition_classes(initial, np.zeros(initial.size)), 0.0, 2.0)
    final = initial + changes
    positive = final > 0
    dropped, added = {}, {}
    for family, columns in families.items():
        without = estimate(np.setdiff1d(all_columns, columns))
        dropped[family] = brier_rows(without.probabilities, actual) - full_loss
        if family == CONTROL_FAMILY:
            added[family] = historical_loss - control_loss
        else:
            with_factor = estimate(controls + list(columns))
            added[family] = control_loss - brier_rows(with_factor.probabilities, actual)
    return {
        "dropped": dropped, "added": added,
        "scores": {
            "full_brier": float(full_loss.mean()),
            "bubble_controls_brier": float(control_loss.mean()),
            "past_state_frequencies_brier": float(historical_loss.mean()),
            "unchanged_bubble_brier": float(stable_loss.mean()),
            "full_positive_sign_brier": float(np.mean(np.square(full.positive_probability - positive))),
            "past_state_positive_sign_brier": float(
                np.mean(np.square(historical.positive_probability - positive))
            ),
            "full_negative_sign_brier": float(
                np.mean(np.square(full.negative_probability - (final < 0)))
            ),
            "past_state_negative_sign_brier": float(
                np.mean(np.square(historical.negative_probability - (final < 0)))
            ),
            "full_median_mae_bps": float(np.mean(np.abs(full.median_change_bps - changes))),
            "full_interval_80_coverage": float(np.mean(
                (changes >= full.lower_change_bps) & (changes <= full.upper_change_bps)
            )),
            "past_state_interval_80_coverage": float(np.mean(
                (changes >= historical.lower_change_bps) & (changes <= historical.upper_change_bps)
            )),
            "past_state_median_mae_bps": float(np.mean(
                np.abs(historical.median_change_bps - changes)
            )),
            "full_state_specific_calibration_share": float(np.mean(full.state_specific)),
        },
        "calibration": {
            "fit_rows": int(proper_train.size), "residual_rows": int(calibration.size),
            "latest_fit_maturity_epoch": int(maturity[proper_train].max()),
            "first_residual_origin_epoch": int(origins[calibration[0]]),
            "latest_residual_maturity_epoch": int(maturity[calibration].max()),
            "first_holdout_origin_epoch": int(origins[eval_rows[0]]),
        },
    }


def _evaluate_horizon(
    origins: np.ndarray,
    labels: BubbleLabels,
    matrix: np.ndarray,
    groups: dict[str, tuple[int, ...]],
    names: tuple[str, ...],
    spec: HorizonSpec,
    *,
    folds: int,
    min_train: int,
    min_evaluation: int,
) -> dict[str, Any]:
    target = labels.change_bps
    splits = expanding_folds(
        origins, labels.maturity_epoch, target, min_fit_rows=min_train,
        min_eval_rows=min_evaluation, max_folds=folds,
    )
    report: dict[str, Any] = {
        "status": "INSUFFICIENT_COVERAGE", "nominal_seconds": spec.seconds,
        "tolerance_seconds": spec.tolerance_seconds, "candidate_price_pairs": labels.candidate_rows,
        "comparable_bubble_pairs": int(np.isfinite(target).sum()),
        "holdout_rows": 0, "nonoverlapping_label_windows": 0,
        "resampling_blocks": 0, "folds": [], "families": {}, "ranking": [],
        "transitions": {"status": "INSUFFICIENT_HOLDOUT", "observed_by_start": {}},
    }
    if not splits:
        report["transitions"]["latest_replay_scenario"] = historical_origin_scenario(
            origins, labels.maturity_epoch, matrix[:, 0], target, evidence_blocks=0
        )
        return report

    families = {family: columns for family, columns in groups.items() if columns}
    full_errors, persistence_errors, control_errors, eval_indices = [], [], [], []
    fold_deltas: dict[str, list[np.ndarray]] = {family: [] for family in families}
    control_deltas: dict[str, list[np.ndarray]] = {family: [] for family in families}
    quartiles: dict[str, list[np.ndarray]] = {family: [] for family in families}
    transition_drops: dict[str, list[np.ndarray]] = {family: [] for family in families}
    transition_additions: dict[str, list[np.ndarray]] = {family: [] for family in families}
    scored_transition_rows = []
    transition_folds = []
    fold_ids = []
    selected_columns: dict[str, int] = {}
    coefficients: dict[str, list[float]] = {family: [] for family in families}
    feature_gains: dict[str, list[float]] = {family: [] for family in families}
    control_columns = list(groups[CONTROL_FAMILY])
    all_columns = np.arange(matrix.shape[1])
    for fold_id, fold in enumerate(splits):
        train_rows = np.asarray(fold.fit_rows)
        eval_rows = np.asarray(fold.eval_rows)
        fit, test = _prepare_fold(matrix[train_rows], matrix[eval_rows])
        fit_y, test_y = target[train_rows], target[eval_rows]
        low, high = np.quantile(fit_y, (0.01, 0.99))
        fit_y = np.clip(fit_y, low, high) if low < high else fit_y
        alpha = max(1.0, RIDGE_PENALTY_PER_ROW * len(train_rows))
        model = Ridge(alpha=alpha).fit(fit, fit_y)
        pred = model.predict(test)
        with_all = np.abs(pred - test_y)
        unchanged = np.abs(test_y)
        control = Ridge(alpha=alpha).fit(fit[:, control_columns], fit_y)
        only_bubble = np.abs(control.predict(test[:, control_columns]) - test_y)
        full_errors.append(with_all)
        persistence_errors.append(unchanged)
        control_errors.append(only_bubble)
        eval_indices.extend(eval_rows.tolist())
        fold_ids.extend([fold_id] * eval_rows.size)
        report["folds"].append({
            **fold.boundaries(origins),
            "latest_fit_label_maturity_epoch": int(labels.maturity_epoch[train_rows].max()),
            "full_mae_bps": float(with_all.mean()),
            "persistence_mae_bps": float(unchanged.mean()),
            "bubble_control_mae_bps": float(only_bubble.mean()),
        })
        for family, columns in families.items():
            remaining = np.setdiff1d(all_columns, columns)
            if len(remaining):
                reduced = Ridge(alpha=alpha).fit(fit[:, remaining], fit_y)
                without = np.abs(reduced.predict(test[:, remaining]) - test_y)
            else:
                without = np.abs(float(fit_y.mean()) - test_y)
            fold_deltas[family].append(without - with_all)
            if family == CONTROL_FAMILY:
                increment = unchanged - only_bubble
            else:
                with_factor = control_columns + list(columns)
                factor_model = Ridge(alpha=alpha).fit(fit[:, with_factor], fit_y)
                error = np.abs(factor_model.predict(test[:, with_factor]) - test_y)
                increment = only_bubble - error
            control_deltas[family].append(increment)
            # Lock the example feature on the first training slice alone.
            if family not in selected_columns:
                selected_columns[family] = max(columns, key=lambda col: abs(model.coef_[col]))
            column = selected_columns[family]
            quartiles[family].append(factor_quartiles(matrix[train_rows, column], matrix[eval_rows, column]))
            coefficient = float(model.coef_[column])
            coefficients[family].append(coefficient)
            neutral = pred - test[:, column] * coefficient
            feature_gains[family].append(float((np.abs(neutral - test_y) - with_all).mean()))
        transition = _transition_fold(
            origins, labels.maturity_epoch, target, matrix, train_rows, eval_rows, families
        )
        if transition is not None:
            scored_transition_rows.append(eval_rows)
            transition_folds.append({
                "holdout_rows": int(eval_rows.size), **transition["scores"],
                "calibration": transition["calibration"],
            })
            for family in families:
                transition_drops[family].append(transition["dropped"][family])
                transition_additions[family].append(transition["added"][family])

    evaluated = np.asarray(eval_indices, dtype=np.int64)
    oof_origins, maturities = origins[evaluated], labels.maturity_epoch[evaluated]
    days_per_block, blocks = _evidence_blocks(oof_origins, maturities, spec)
    full = float(np.concatenate(full_errors).mean())
    persistence = float(np.concatenate(persistence_errors).mean())
    bubble_control = float(np.concatenate(control_errors).mean())
    report.update({
        "status": "EVIDENCE_ESTIMATED" if len(blocks) >= MIN_EVIDENCE_BLOCKS else "INSUFFICIENT_BLOCKS",
        "holdout_rows": int(len(evaluated)),
        "nonoverlapping_label_windows": nonoverlapping_label_windows(list(zip(oof_origins, maturities))),
        "resampling_blocks": len(blocks), "days_per_resampling_block": days_per_block,
        "metrics": {"full_mae_bps": full, "persistence_mae_bps": persistence,
                    "bubble_control_mae_bps": bubble_control},
    })
    initial = matrix[evaluated, 0]
    realized = target[evaluated]
    transitions = report["transitions"]
    transitions["observed_by_start"] = observed_by_start(initial, realized, oof_origins, maturities)
    transition_blocks = ()
    if transition_folds:
        scored = np.concatenate(scored_transition_rows)
        _, transition_blocks = _evidence_blocks(origins[scored], labels.maturity_epoch[scored], spec)
        metrics = {
            key: float(np.average([fold[key] for fold in transition_folds],
                                  weights=[fold["holdout_rows"] for fold in transition_folds]))
            for key in transition_folds[0] if key not in {"holdout_rows", "calibration"}
        }
        transitions.update({
            "status": "EVIDENCE_ESTIMATED" if len(transition_blocks) >= MIN_EVIDENCE_BLOCKS
            else "INSUFFICIENT_BLOCKS",
            "scored_rows": int(scored.size), "resampling_blocks": len(transition_blocks),
            "folds": transition_folds, "metrics": metrics,
        })
    transitions["latest_replay_scenario"] = historical_origin_scenario(
        origins, labels.maturity_epoch, matrix[:, 0], target, evidence_blocks=len(transition_blocks)
    )
    # Correct simultaneous intervals across the candidate families.
    interval_level = 1.0 - (1.0 - FAMILYWISE_CONFIDENCE) / (2 * len(families))
    for family, differences_by_fold in fold_deltas.items():
        continuous = _factor_evidence(differences_by_fold, control_deltas[family], blocks, interval_level)
        report["families"][family] = {
            "heldout_mae_gain_bps": continuous.pop("drop_gain"),
            "gain_over_bubble_controls_bps": continuous.pop("addition_gain"),
            "simultaneous_interval_bps": continuous.pop("simultaneous_interval"),
            "control_comparison_interval_bps": continuous.pop("control_comparison_interval"),
            **continuous,
            "example_feature": names[selected_columns[family]],
            "example_feature_effect_bps_per_sd": float(np.median(coefficients[family])),
            "example_feature_direction": _direction(coefficients[family], feature_gains[family]),
            "conditions": matched_factor_conditions(
                initial, realized, np.concatenate(quartiles[family]), np.asarray(fold_ids),
                oof_origins, maturities,
            ),
        }
        if transition_drops[family]:
            report["families"][family]["transition_evidence"] = _factor_evidence(
                transition_drops[family], transition_additions[family], transition_blocks, interval_level
            )
    report["ranking"] = sorted(
        families,
        key=lambda family: (
            report["families"][family]["grade"] == "SUPPORTED",
            min(report["families"][family]["heldout_mae_gain_bps"],
                report["families"][family]["gain_over_bubble_controls_bps"]),
        ),
        reverse=True,
    )
    transitions["ranking"] = sorted(
        (family for family in families if "transition_evidence" in report["families"][family]),
        key=lambda family: min(
            report["families"][family]["transition_evidence"]["addition_gain"],
            report["families"][family]["transition_evidence"]["drop_gain"],
        ),
        reverse=True,
    )
    return report


def _evaluate_cohort(
    dataset: CausalBarDataset, reference: ReferenceSeries, quote_features: Mapping[str, np.ndarray],
    *,
    closed_cutoff: int,
    specs: Sequence[HorizonSpec],
    fresh_only: bool,
    folds: int,
    min_train: int,
    min_evaluation: int,
    market_candidates: MarketCandidates | None = None,
    discovery_threads: int = 4,
    forward_start: int | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    origins = np.asarray(dataset.bar_end_epoch, dtype=np.int64)
    price = np.asarray(dataset.bar_price_toman, dtype=float)
    basis = np.full(len(origins), np.nan)
    valid = np.isfinite(reference.parity) & np.isfinite(price) & (price > 0)
    fresh = (
        (reference.gold_age <= FRESH_COMPARISON_SECONDS["XAUUSD"])
        & (reference.herat_age <= FRESH_COMPARISON_SECONDS["HERAT_SELECTED"])
    )
    if fresh_only:
        valid &= fresh
    basis[valid] = BPS * np.log(price[valid] / reference.parity[valid])
    matrix, groups, names = _feature_matrix(dataset, basis, quote_features)
    control_labels = {
        "bubble_level_bps": "سطح حباب آغاز (bp)",
        "bubble_vs_recent_center_bps": "فاصلهٔ حباب از میانهٔ اخیر (bp)",
    }
    if market_candidates is not None:
        discovery_names = (*CONTROL_COLUMNS, *market_candidates.columns)
        discovery_labels = {**control_labels, **market_candidates.labels}
        discovery_matrix = np.column_stack((
            matrix[:, :len(CONTROL_COLUMNS)].astype(np.float32), *market_candidates.columns.values(),
        ))
        regimes = {
            "xau_last_over_5m": reference.gold_age > 300,
            "xau_fresh": reference.gold_age <= 300,
            "higher_herat_today": reference.herat_today,
            "herat_tomorrow": ~reference.herat_today,
            "herat_last_over_20m": reference.herat_age > 1_200,
            "herat_recent": reference.herat_age <= 1_200,
        }
    weekend = (origins // 86_400 + 3) % 7 >= 5
    coverage = {
        "closed_price_bars": len(dataset), "observed_reference_bars": int(valid.sum()),
        "fresh_direct_reference_bars": int((valid & fresh).sum()),
        "carried_reference_bars": int((valid & ~fresh).sum()),
        "herat_today_selected_bars": int((valid & reference.herat_today).sum()),
        "herat_selected_over_20m_bars": int((valid & (reference.herat_age > 1_200)).sum()),
        "utc_weekend_reference_bars": int((valid & weekend).sum()),
        "days_with_direct_reference": len({tehran_day_index(t) for t in origins[valid]}),
        "last_direct_reference_epoch": int(origins[valid][-1]) if valid.any() else None,
    }
    if valid.any():
        last = np.flatnonzero(valid)[-1]
        coverage["latest_reference"] = {
            "origin_epoch": int(origins[last]), "gold_usd": float(reference.gold_usd[last]),
            "herat_toman": float(reference.herat_toman[last]),
            "herat_series": "HERAT_TODAY" if reference.herat_today[last] else "HERAT_TOMORROW",
            "gold_age_seconds": float(reference.gold_age[last]),
            "herat_age_seconds": float(reference.herat_age[last]),
            "parity_toman": float(reference.parity[last]), "bubble_bps": float(basis[last]),
        }
    results = {}
    for spec in specs:
        labels = label_bubble_changes(dataset.bar_end_epoch, basis, spec, closed_cutoff=closed_cutoff)
        horizon_report = _evaluate_horizon(
            origins, labels, matrix, groups, names, spec, folds=folds,
            min_train=min_train, min_evaluation=min_evaluation,
        )
        if market_candidates is not None:
            horizon_report["discovery"] = discover_patterns(
                origins, labels.maturity_epoch, labels.change_bps, discovery_matrix, discovery_names,
                discovery_labels, spec, folds=folds, min_train=min_train, min_evaluation=min_evaluation,
                horizon_count=len(specs), threads=discovery_threads,
                regimes=regimes, forward_start=forward_start,
            )
        matched = np.flatnonzero(np.isfinite(labels.change_bps))
        if matched.size:
            later = labels.target_positions[matched]
            changes = {
                "bubble": labels.change_bps[matched],
                "channel": BPS * np.log(price[later] / price[matched]),
                "direct_parity": BPS * np.log(reference.parity[later] / reference.parity[matched]),
            }
            start_idx, end_idx = matched[-1], later[-1]
            horizon_report["matched_observed_changes"] = {
                "first_origin_epoch": int(origins[matched[0]]),
                "last_target_epoch": int(origins[later[-1]]),
                "median_abs_change_bps": {
                    component: float(np.median(np.abs(values)))
                    for component, values in changes.items()
                },
                "last_realized_window": {
                    "origin_epoch": int(origins[start_idx]),
                    "target_epoch": int(origins[end_idx]),
                    "channel_movement_bps": float(changes["channel"][-1]),
                    "ounce_parity_effect_bps": -BPS * math.log(
                        reference.gold_usd[end_idx] / reference.gold_usd[start_idx]
                    ),
                    "herat_parity_effect_bps": -BPS * math.log(
                        reference.herat_toman[end_idx] / reference.herat_toman[start_idx]
                    ),
                    "bubble_movement_bps": float(changes["bubble"][-1]),
                    "bubble_movement_toman": float(
                        (price[end_idx] - reference.parity[end_idx])
                        - (price[start_idx] - reference.parity[start_idx])
                    ),
                },
            }
        results[spec.name] = horizon_report
    return coverage, results


def prepare_bubble_market_inputs(
    replay: MarketReplay,
    *,
    book_seeds: Sequence[BookSeed] = (),
) -> tuple[CausalBarDataset, ReferenceSeries, dict[str, np.ndarray], MarketCandidates, int]:
    """Build the same closed-bar market inputs for every bubble forecast."""
    from core.market_intelligence.private_gold_live_intelligence import FEATURE_LABELS_FA

    dataset, materialized = replay.bars(use_observed_bubble_reference=True)
    origins = np.asarray(dataset.bar_end_epoch, dtype=np.int64)
    reference, quote_features = _reference_and_market_features(origins, replay.external_quotes)
    market_candidates = build_market_candidates(
        origins, replay.offers, replay.bar_seconds, book_seeds=book_seeds
    )
    add_quote_event_candidates(market_candidates, origins, replay.external_quotes, replay.bar_seconds)
    for name, values in quote_features.items():
        market_candidates.add(name, quote_feature_label(name), values)
    for name in (*EXOGENOUS_CALENDAR_FEATURES, *INTRADAY_TIME_FEATURES, *WEEKDAY_CLOSURE_FEATURES):
        if name in dataset.features and name not in market_candidates.columns:
            market_candidates.add(name, FEATURE_LABELS_FA.get(name, name), np.asarray(dataset.features[name]))
    as_of = dataset.bar_end_epoch[-1] if len(dataset) else None
    cutoff = materialized["closed_bar_cutoff_epoch"]
    closed_cutoff = int(cutoff if cutoff is not None else (as_of or 0))
    return dataset, reference, quote_features, market_candidates, closed_cutoff


def run_bubble_study(
    replay: MarketReplay,
    *,
    horizons: Sequence[str] | None = None,
    folds: int = 3,
    min_train: int = 120,
    min_evaluation: int = 24,
    controlled: bool = False,
    discovery_threads: int = 4,
    forward_start: int | None = None,
) -> dict[str, Any]:
    """Measure predictive factors for the observed-reference bubble."""

    started = perf_counter()
    dataset, reference, quote_features, market_candidates, closed_cutoff = prepare_bubble_market_inputs(replay)
    as_of = dataset.bar_end_epoch[-1] if len(dataset) else None
    settings = {
        "closed_cutoff": closed_cutoff, "specs": resolve_horizons(horizons),
        "folds": folds, "min_train": min_train, "min_evaluation": min_evaluation,
    }
    coverage, results = _evaluate_cohort(
        dataset, reference, quote_features, fresh_only=False, market_candidates=market_candidates,
        discovery_threads=discovery_threads, forward_start=forward_start, **settings,
    )
    strict_coverage, strict_results = _evaluate_cohort(
        dataset, reference, quote_features, fresh_only=True, **settings
    )
    for name, result in results.items():
        stricter = strict_results[name]["families"]
        for key, factor in result["families"].items():
            other = stricter.get(key, {})
            factor["robust_to_stricter_freshness"] = (
                factor["grade"] == "SUPPORTED" and other.get("grade") == "SUPPORTED"
            )
            transition = factor.get("transition_evidence")
            if transition is not None:
                transition["robust_to_stricter_freshness"] = (
                    transition["grade"] == "SUPPORTED"
                    and other.get("transition_evidence", {}).get("grade") == "SUPPORTED"
                )
            factor["example_direction_repeated"] = (
                factor["example_feature_direction"] != "UNCERTAIN"
                and factor["example_feature"] == other.get("example_feature")
                and factor["example_feature_direction"] == other.get("example_feature_direction")
            )
    return {
        "schema_version": BUBBLE_REPORT_SCHEMA, "controlled_inputs": bool(controlled),
        "data_cutoff_epoch": closed_cutoff, "as_of_epoch": as_of,
        "target": {
            "instrument": "PRIVATE_MELTED_GOLD", "reference_market": "PAPER_NORMAL_TOMORROW",
            "market_inputs": ["offers", "quotes"],
            "formula": "10000 * log(channel_price_toman / observed_parity_toman)",
            "outcome": "future_minus_origin_log_bubble_bps",
            "reference_policy": BUBBLE_REFERENCE_POLICY,
            "parity_inputs": {"gold": "last_XAUUSD", "dollar": "max(last_HERAT_TODAY,last_HERAT_TOMORROW)"},
            "availability_clock": "max(source_availability, local_insert, occurrence)",
            "external_feature_lags": "wall_clock_direct_quotes",
        },
        "method": {
            "family_score": "heldout_mae_without_family_minus_full",
            "control_comparison": "heldout_mae_bubble_controls_minus_controls_with_factor",
            "base_comparisons": ["unchanged_bubble", "bubble_state_controls_only"],
            "transition_neutral_band_bps": BUBBLE_BAND_BPS,
            "transition_score": "multiclass_brier_with_chronological_residual_calibration",
            "distribution_score": "transition_brier_exact_sign_brier_and_central_80pct_interval_score",
            "condition_matching": "same_start_zone_fold_and_25bps_bubble_level_band",
            "folds": folds, "min_train_rows": min_train, "min_evaluation_rows": min_evaluation,
            "familywise_confidence": FAMILYWISE_CONFIDENCE, "min_resampling_blocks": MIN_EVIDENCE_BLOCKS,
        },
        "coverage": coverage,
        "discovery": {
            "learner": "lightgbm_residual_with_frozen_tree_conditions",
            "candidate_columns": len(market_candidates.columns) + len(CONTROL_COLUMNS),
            "candidate_fields": [*CONTROL_COLUMNS, *market_candidates.columns],
            "offer_rows_in_replay": len(replay.offers), **market_candidates.coverage,
            "quote_rows_in_replay_by_series": dict(Counter(quote.series for quote in replay.external_quotes)),
            "threads": discovery_threads,
        },
        "horizons": results,
        "freshness_sensitivity": {
            "max_selected_quote_age_seconds": dict(FRESH_COMPARISON_SECONDS),
            "coverage": strict_coverage, "horizons": strict_results,
        },
        "elapsed_seconds": perf_counter() - started,
    }
