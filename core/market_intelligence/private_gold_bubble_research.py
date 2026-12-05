"""Out-of-sample factor evidence for changes in the private melted-gold premium."""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass
import math
from time import perf_counter
from typing import Any, Mapping, Sequence

import numpy as np
from sklearn.linear_model import Ridge

from core.market_intelligence.private_gold_factor_features import (
    BPS,
    EXOGENOUS_CALENDAR_FEATURES,
    EXTERNAL_PRICE_BOUNDS,
    INTRADAY_TIME_FEATURES,
    ORDER_FLOW_MICROSTRUCTURE_FEATURES,
    WEEKDAY_CLOSURE_FEATURES,
    CausalBarDataset,
    ExternalQuoteTick,
    forward_target_positions,
    parity_price_toman,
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
# Require direct quotes, with age measured at the provider observation time.
DIRECT_QUOTE_MAX_AGE_SECONDS = {"XAUUSD": 300, "HERAT_TOMORROW": 600}
FEATURE_QUOTE_MAX_AGE_SECONDS = {
    "HERAT_TODAY": 600, "USDT_TOMAN": 600, "PAXG": 600,
}
STRICT_QUOTE_MAX_AGE_SECONDS = {
    series: age // 2 for series, age in DIRECT_QUOTE_MAX_AGE_SECONDS.items()
}
QUOTE_LAGS_MINUTES = (15, 60, 240, 1_440)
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


@dataclass(frozen=True, slots=True)
class DirectReference:
    parity: np.ndarray
    gold_usd: np.ndarray
    herat_toman: np.ndarray


@dataclass(frozen=True, slots=True)
class BubbleLabels:
    change_bps: np.ndarray
    target_positions: np.ndarray
    maturity_epoch: np.ndarray
    candidate_rows: int


def _align_quotes(
    origins: Sequence[int], quotes: Sequence[ExternalQuoteTick], max_ages: Mapping[str, int],
) -> dict[str, np.ndarray]:
    """Keep the freshest event known at each origin, including delayed revisions."""

    reference_quotes = sorted(
        (
            quote for quote in quotes
            if quote.series in max_ages
            and math.isfinite(quote.occurred_epoch)
            and math.isfinite(quote.available_epoch)
            and EXTERNAL_PRICE_BOUNDS[quote.series][0] <= quote.price <= EXTERNAL_PRICE_BOUNDS[quote.series][1]
        ),
        key=lambda quote: (quote.effective_known_epoch, quote.occurred_epoch),
    )
    latest: dict[str, ExternalQuoteTick] = {}
    values = {series: np.full(len(origins), np.nan) for series in max_ages}
    pointer = 0
    for row, origin in enumerate(origins):
        while pointer < len(reference_quotes):
            quote = reference_quotes[pointer]
            if quote.effective_known_epoch > origin:
                break
            pointer += 1
            previous = latest.get(quote.series)
            if previous is None or quote.occurred_epoch >= previous.occurred_epoch:
                latest[quote.series] = quote
        for series, age in max_ages.items():
            quote = latest.get(series)
            if quote is not None and origin - quote.occurred_epoch <= age:
                values[series][row] = quote.price
    return values


def _direct_reference(gold: np.ndarray, herat: np.ndarray) -> DirectReference:
    parity = np.full(len(gold), np.nan)
    valid = np.isfinite(gold) & np.isfinite(herat)
    for row in np.flatnonzero(valid):
        parity[row] = parity_price_toman(gold[row], herat[row])
    return DirectReference(parity, gold, herat)


def _reference_and_market_features(
    origins: np.ndarray,
    quotes: Sequence[ExternalQuoteTick],
    max_ages: Mapping[str, int] = DIRECT_QUOTE_MAX_AGE_SECONDS,
) -> tuple[DirectReference, dict[str, np.ndarray]]:
    grid = np.unique(np.concatenate([origins] + [origins - minutes * 60 for minutes in QUOTE_LAGS_MINUTES]))
    values = _align_quotes(grid, quotes, {**FEATURE_QUOTE_MAX_AGE_SECONDS, **max_ages})
    indexes = np.searchsorted(grid, origins)
    previous = {
        minutes: np.searchsorted(grid, origins - minutes * 60) for minutes in QUOTE_LAGS_MINUTES
    }

    def log_ratio(one: np.ndarray, other: np.ndarray) -> np.ndarray:
        return BPS * (np.log(one) - np.log(other))

    xau = values["XAUUSD"]
    herat = values["HERAT_TOMORROW"]
    tether = values["USDT_TOMAN"]
    features = {
        f"{prefix}_ret_{minutes}m_bps": log_ratio(series[indexes], series[previous[minutes]])
        for prefix, series in (("xau", xau), ("herat", herat))
        for minutes in QUOTE_LAGS_MINUTES
    }
    tether_spread = log_ratio(tether, herat)
    features.update({
        "usdt_ret_15m_bps": log_ratio(tether[indexes], tether[previous[15]]),
        "usdt_ret_60m_bps": log_ratio(tether[indexes], tether[previous[60]]),
        "usdt_herat_spread_bps": tether_spread[indexes],
        "usdt_herat_spread_chg_60m_bps": tether_spread[indexes] - tether_spread[previous[60]],
        "paxg_xau_spread_bps": log_ratio(values["PAXG"][indexes], xau[indexes]),
        "herat_tomorrow_today_carry_bps": log_ratio(herat[indexes], values["HERAT_TODAY"][indexes]),
    })
    return _direct_reference(xau[indexes], herat[indexes]), features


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
    }
    if not splits:
        return report

    families = {family: columns for family, columns in groups.items() if columns}
    full_errors, persistence_errors, control_errors, eval_indices = [], [], [], []
    fold_deltas: dict[str, list[np.ndarray]] = {family: [] for family in families}
    control_deltas: dict[str, list[np.ndarray]] = {family: [] for family in families}
    selected_columns: dict[str, int] = {}
    coefficients: dict[str, list[float]] = {family: [] for family in families}
    feature_gains: dict[str, list[float]] = {family: [] for family in families}
    control_columns = list(groups[CONTROL_FAMILY])
    all_columns = np.arange(matrix.shape[1])
    for fold in splits:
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
            coefficient = float(model.coef_[column])
            coefficients[family].append(coefficient)
            neutral = pred - test[:, column] * coefficient
            feature_gains[family].append(float((np.abs(neutral - test_y) - with_all).mean()))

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
    # Correct simultaneous intervals across the candidate families.
    interval_level = 1.0 - (1.0 - FAMILYWISE_CONFIDENCE) / (2 * len(families))
    for family, differences_by_fold in fold_deltas.items():
        differences = np.concatenate(differences_by_fold)
        increments_by_fold = control_deltas[family]
        increments = np.concatenate(increments_by_fold)
        block_gains = [float(differences[block].mean()) for block in blocks]
        increment_gains = [float(increments[block].mean()) for block in blocks]
        mean = float(np.mean(block_gains)) if block_gains else float(differences.mean())
        increment_mean = float(np.mean(increment_gains)) if blocks else float(increments.mean())
        positive_folds = sum(float(delta.mean()) > 0 for delta in differences_by_fold)
        positive_control_folds = sum(float(delta.mean()) > 0 for delta in increments_by_fold)
        interval = None
        increment_interval = None
        if len(block_gains) >= MIN_EVIDENCE_BLOCKS:
            interval = bootstrap_mean_ci(block_gains, level=interval_level, resamples=6_000)
            increment_interval = bootstrap_mean_ci(
                increment_gains, level=interval_level, resamples=6_000
            )
        supported = (
            interval is not None and interval[0] > 0
            and increment_interval is not None and increment_interval[0] > 0
            and min(positive_folds, positive_control_folds) >= MIN_POSITIVE_FOLDS
        )
        report["families"][family] = {
            "grade": "SUPPORTED" if supported else "INSUFFICIENT_BLOCKS" if interval is None else "UNCERTAIN",
            "heldout_mae_gain_bps": mean,
            "simultaneous_interval_bps": interval,
            "positive_folds": positive_folds,
            "gain_over_bubble_controls_bps": increment_mean,
            "control_comparison_interval_bps": increment_interval,
            "positive_control_comparison_folds": positive_control_folds,
            "example_feature": names[selected_columns[family]],
            "example_feature_effect_bps_per_sd": float(np.median(coefficients[family])),
            "example_feature_direction": _direction(coefficients[family], feature_gains[family]),
        }
    report["ranking"] = sorted(
        families,
        key=lambda family: (
            report["families"][family]["grade"] == "SUPPORTED",
            min(report["families"][family]["heldout_mae_gain_bps"],
                report["families"][family]["gain_over_bubble_controls_bps"]),
        ),
        reverse=True,
    )
    return report


def _evaluate_cohort(
    dataset: CausalBarDataset, quotes: Sequence[ExternalQuoteTick],
    *,
    closed_cutoff: int,
    specs: Sequence[HorizonSpec],
    max_ages: Mapping[str, int],
    folds: int,
    min_train: int,
    min_evaluation: int,
) -> tuple[dict[str, Any], dict[str, Any]]:
    origins = np.asarray(dataset.bar_end_epoch, dtype=np.int64)
    price = np.asarray(dataset.bar_price_toman, dtype=float)
    reference, quote_features = _reference_and_market_features(origins, quotes, max_ages)
    basis = np.full(len(origins), np.nan)
    valid = np.isfinite(reference.parity) & np.isfinite(price) & (price > 0)
    basis[valid] = BPS * np.log(price[valid] / reference.parity[valid])
    matrix, groups, names = _feature_matrix(dataset, basis, quote_features)
    coverage = {
        "closed_price_bars": len(dataset), "fresh_direct_reference_bars": int(valid.sum()),
        "days_with_direct_reference": len({tehran_day_index(t) for t in origins[valid]}),
        "last_direct_reference_epoch": int(origins[valid][-1]) if valid.any() else None,
    }
    results = {}
    for spec in specs:
        labels = label_bubble_changes(dataset.bar_end_epoch, basis, spec, closed_cutoff=closed_cutoff)
        horizon_report = _evaluate_horizon(
            origins, labels, matrix, groups, names, spec, folds=folds,
            min_train=min_train, min_evaluation=min_evaluation,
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


def run_bubble_study(
    replay: MarketReplay,
    *,
    horizons: Sequence[str] | None = None,
    folds: int = 3,
    min_train: int = 120,
    min_evaluation: int = 24,
    controlled: bool = False,
) -> dict[str, Any]:
    """Measure predictive market-factor evidence under two freshness envelopes."""

    started = perf_counter()
    dataset, materialized = replay.bars()
    as_of = dataset.bar_end_epoch[-1] if len(dataset) else None
    cutoff = materialized["closed_bar_cutoff_epoch"]
    closed_cutoff = int(cutoff if cutoff is not None else (as_of or 0))
    settings = {
        "closed_cutoff": closed_cutoff, "specs": resolve_horizons(horizons),
        "folds": folds, "min_train": min_train, "min_evaluation": min_evaluation,
    }
    coverage, results = _evaluate_cohort(
        dataset, replay.external_quotes, max_ages=DIRECT_QUOTE_MAX_AGE_SECONDS, **settings
    )
    strict_coverage, strict_results = _evaluate_cohort(
        dataset, replay.external_quotes, max_ages=STRICT_QUOTE_MAX_AGE_SECONDS, **settings
    )
    for name, result in results.items():
        stricter = strict_results[name]["families"]
        for key, factor in result["families"].items():
            other = stricter.get(key, {})
            factor["robust_to_stricter_freshness"] = (
                factor["grade"] == "SUPPORTED" and other.get("grade") == "SUPPORTED"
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
            "formula": "10000 * log(channel_price_toman / direct_parity_toman)",
            "outcome": "future_minus_origin_log_bubble_bps",
            "parity_inputs": dict(DIRECT_QUOTE_MAX_AGE_SECONDS),
            "availability_clock": "max(source_availability, local_insert, occurrence)",
            "external_feature_lags": "wall_clock_direct_quotes",
        },
        "method": {
            "family_score": "heldout_mae_without_family_minus_full",
            "control_comparison": "heldout_mae_bubble_controls_minus_controls_with_factor",
            "base_comparisons": ["unchanged_bubble", "bubble_state_controls_only"],
            "folds": folds, "min_train_rows": min_train, "min_evaluation_rows": min_evaluation,
            "familywise_confidence": FAMILYWISE_CONFIDENCE, "min_resampling_blocks": MIN_EVIDENCE_BLOCKS,
        },
        "coverage": coverage,
        "horizons": results,
        "freshness_sensitivity": {
            "parity_inputs": dict(STRICT_QUOTE_MAX_AGE_SECONDS),
            "coverage": strict_coverage, "horizons": strict_results,
        },
        "elapsed_seconds": perf_counter() - started,
    }
