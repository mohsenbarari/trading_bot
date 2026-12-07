"""Causal pattern discovery, statistical validation, and the SQLite pattern registry.

Every mining family in this module is fitted on one fold's ``train_idx`` only:

1. atomic feature/event-flag quantile patterns,
2. gapped intra-bar / cross-candle offer sequences (``PrefixSpan``-style support
   pruning over a compact token vocabulary),
3. ``STUMPY`` matrix-profile motifs plus a streaming motif monitor,
4. bounded level-2 composites (``AND`` / ``FOLLOWED_BY`` / ``WITHOUT`` /
   regime-conditioned).

Validation is a five-stage pipeline (control baseline -> train stats -> causal
OOS activation -> pooled non-overlapping tests with Benjamini-Hochberg FDR ->
``river`` ADWIN lifecycle), persisted in ``pattern_registry.sqlite3``.

Note: ``numba`` (and therefore ``stumpy``) in this interpreter needs a few
removed NumPy aliases to import; :func:`ensure_numpy_aliases` installs them
idempotently before any optional import.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
import itertools
import json
import math
import sqlite3
from pathlib import Path
from typing import Any, Iterable, Sequence

import numpy as np

from core.market_intelligence.bubble_lab_calendar import (
    BAR_SECONDS,
    BPS,
    HorizonLabels,
    nonoverlapping_indices,
    purged_expanding_walk_forward_folds,
)
from core.market_intelligence.bubble_lab_tape import (
    FLAG_BURST,
    FLAG_CROSSED,
    FLAG_HIGH8090_SELL,
    FLAG_MID3060_BUY,
    FLAG_ODD_DIGIT,
    MICRO_TOKEN_DEFS,
    EventTape,
    LabBarDataset,
)

PATTERN_FEATURE_NAMES: tuple[str, ...] = (
    "pat_active_bull_score",
    "pat_active_bear_score",
    "pat_active_net_lift_bps",
    "pat_active_count",
    "pat_seq_lift_bps",
    "pat_composite_lift_bps",
    "pat_stumpy_lift_bps",
)

ATOMIC_FEATURES: tuple[str, ...] = (
    "intrabar_slope_bps",
    "intrabar_v_up_ratio",
    "intrabar_v_dn_ratio",
    "intrabar_silent_ignition_15m_bps",
    "intrabar_crossed_count",
    "intrabar_odd_digit_share_15m",
    "intrabar_ofi_qty_15m",
    "union_to_parity_bps",
    "paxg_xau_spread_bps",
    "usdt_herat_spread_bps",
    "herat_tomorrow_today_carry_bps",
    "xau_down_shock_60m_bps",
    "xau_up_shock_60m_bps",
    "submarket_physical_tmr_spread_bps",
    "submarket_swim_spread_bps",
)
FLAG_SURGE_DEFS: tuple[tuple[str, str], ...] = (
    ("burst_lt2s", "BURST_LT2S"),
    ("crossed_book", "CROSSED_BOOK"),
    ("odd_digit_10k", "ODD_DIGIT_10K"),
    ("high_digit_80_90k_sell", "HIGH_DIGIT_80_90K_SELL"),
    ("mid_digit_30_60k_buy", "MID_DIGIT_30_60K_BUY"),
    ("pn_tmr_sell_l23", "PN_TMR_SELL_L23"),
    ("phys_tdy_buy", "PHYS_TDY_BUY"),
    ("phys_tdy_sell_l23", "PHYS_TDY_SELL_L23"),
)
LEVELS: tuple[str, ...] = ("ATOMIC", "SEQUENCE", "MOTIF", "COMPOSITE")
LIFECYCLE_STATES: tuple[str, ...] = ("ACTIVE", "DECAYING", "CANDIDATE", "RETIRED")
SHRINK_SUPPORT = 20.0
MAX_LIFT_BPS = 60.0

_NUMPY_ALIASES: dict[str, str] = {
    "trapz": "trapezoid",
    "in1d": "isin",
    "row_stack": "vstack",
    "product": "prod",
    "cumproduct": "cumprod",
    "sometrue": "any",
    "alltrue": "all",
    "round_": "round",
    "float_": "float64",
    "complex_": "complex128",
    "NaN": "nan",
    "Inf": "inf",
    "PINF": "inf",
    "NINF": "inf",
    "bool8": "bool_",
    "int0": "intp",
    "uint0": "uintp",
    "msort": "sort",
}


def ensure_numpy_aliases() -> None:
    """Re-install long-removed NumPy aliases that ``numba`` still imports."""

    for alias, target in _NUMPY_ALIASES.items():
        if hasattr(np, alias):
            continue
        try:
            value = getattr(np, target)
        except AttributeError:  # pragma: no cover - defensive
            continue
        setattr(np, alias, value)


def import_stumpy() -> Any | None:
    """Import ``stumpy`` (with the NumPy alias shim) or return ``None``."""

    ensure_numpy_aliases()
    try:  # pragma: no cover - optional dependency
        import stumpy as _stumpy

        return _stumpy
    except Exception:  # pragma: no cover - numba/env mismatch
        return None


@dataclass
class MinedPattern:
    """One causal pattern candidate: activation mask plus training statistics."""

    pattern_id: str
    level: str
    family: str
    name: str
    horizon: str
    mask: np.ndarray
    rule: dict[str, Any] = field(default_factory=dict)
    regime_filter: str = ""
    description_fa: str = ""
    train_support: int = 0
    train_weeks: int = 0
    train_excess_mean_bps: float = 0.0
    train_t_stat: float = 0.0
    direction: int = 0
    shrunk_lift_bps: float = 0.0
    fold_index: int = -1

    def fingerprint(self) -> str:
        return json.dumps(self.rule, sort_keys=True, ensure_ascii=False)

    def selectable(
        self, *, min_support: int, min_weeks: int, min_t_stat: float
    ) -> bool:
        return (
            self.train_support >= int(min_support)
            and self.train_weeks >= int(min_weeks)
            and abs(self.train_t_stat) >= float(min_t_stat)
            and self.direction != 0
        )


@dataclass
class PatternDiscoveryResult:
    """Everything the model layer needs from one discovery pass."""

    feature_names: tuple[str, ...]
    fold_features: dict[str, dict[int, np.ndarray]]
    patterns: dict[str, list[MinedPattern]]
    validation_rows: list[dict[str, Any]]
    live_states: list[dict[str, Any]]
    registry_path: str
    fold_counts: dict[str, int]
    backends: dict[str, str]

    def features(self, horizon: str, fold_index: int, n_rows: int | None = None) -> np.ndarray:
        matrix = self.fold_features.get(horizon, {}).get(fold_index)
        if matrix is None:
            return np.zeros((int(n_rows or 0), len(self.feature_names)), dtype=np.float32)
        return matrix


def iso_weeks(bar_epochs: np.ndarray) -> np.ndarray:
    """ISO week ordinals for the given bar epochs (UTC week buckets)."""

    epochs = np.asarray(bar_epochs, dtype=np.int64)
    return np.asarray(
        [
            int(datetime.fromtimestamp(int(epoch), tz=timezone.utc).isocalendar()[1])
            + 100 * int(datetime.fromtimestamp(int(epoch), tz=timezone.utc).isocalendar()[0])
            for epoch in epochs.tolist()
        ],
        dtype=np.int64,
    )


def pattern_statistics(
    mask: np.ndarray,
    train_idx: np.ndarray,
    excess: np.ndarray,
    weeks: np.ndarray,
) -> tuple[int, int, float, float]:
    """``(support, distinct_weeks, mean_excess, t_stat)`` on one train slice."""

    rows = train_idx[mask[train_idx]]
    if rows.size:
        values = excess[rows]
        finite = np.isfinite(values)
        rows = rows[finite]
        values = values[finite]
    if rows.size == 0:
        return 0, 0, 0.0, 0.0
    support = int(rows.size)
    distinct_weeks = int(np.unique(weeks[rows]).size)
    mean = float(values.mean())
    if values.size > 2:
        sd = float(values.std(ddof=1))
        t_stat = mean / (sd / math.sqrt(values.size)) if sd > 0 else 0.0
    else:
        t_stat = 0.0
    return support, distinct_weeks, mean, float(t_stat)


def shrunk_lift(mean_excess: float, support: int) -> float:
    """Empirical-Bayes style shrinkage of one train lift, clipped and bounded."""

    if support <= 0 or not math.isfinite(mean_excess):
        return 0.0
    value = float(mean_excess) * (support / (support + SHRINK_SUPPORT))
    return float(np.clip(value, -MAX_LIFT_BPS, MAX_LIFT_BPS))


def benjamini_hochberg(p_values: Sequence[float]) -> np.ndarray:
    """Benjamini-Hochberg q-values (NaN-safe, monotone, clipped to ``[0, 1]``)."""

    values = np.asarray(list(p_values), dtype=np.float64)
    q = np.full(values.shape, np.nan)
    finite = np.isfinite(values)
    if not np.any(finite):
        return q
    p = values[finite]
    order = np.argsort(p)
    ranked = p[order]
    m = ranked.size
    scaled = ranked * m / (np.arange(m) + 1.0)
    monotone = np.minimum.accumulate(scaled[::-1])[::-1]
    adjusted = np.clip(monotone, 0.0, 1.0)
    out = np.empty(m, dtype=np.float64)
    out[order] = adjusted
    q[finite] = out
    return q


def t_test_p_value(values: np.ndarray) -> float:
    """Two-sided one-sample t-test p-value (pure NumPy, ``1.0`` when degenerate)."""

    data = np.asarray(values, dtype=np.float64)
    data = data[np.isfinite(data)]
    if data.size < 3:
        return 1.0
    sd = float(data.std(ddof=1))
    if sd <= 0.0:
        return 1.0 if abs(float(data.mean())) == 0.0 else 0.0
    statistic = float(data.mean()) / (sd / math.sqrt(data.size))
    try:
        from scipy import stats as scipy_stats  # local import: optional dependency

        return float(2.0 * scipy_stats.t.sf(abs(statistic), data.size - 1))
    except Exception:  # pragma: no cover - scipy is present in the lab venv
        return float(math.erfc(abs(statistic) / math.sqrt(2.0)))


def adwin_drift(hits: Sequence[float], *, delta: float = 0.05) -> tuple[bool, float]:
    """Run ``river.drift.ADWIN`` over a chronological 0/1 hit sequence."""

    values = [float(value) for value in hits if math.isfinite(float(value))]
    if len(values) < 10:
        return False, float(np.mean(values)) if values else 0.0
    try:
        from river.drift import ADWIN

        detector = ADWIN(delta=delta)
        detected = False
        for value in values:
            detector.update(value)
            if detector.drift_detected:
                detected = True
    except Exception:  # pragma: no cover - optional dependency
        return False, float(np.mean(values))
    return bool(detected), float(np.mean(values[-50:]) if values else 0.0)



REGISTRY_SCHEMA: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS pattern_definitions (
        pattern_id TEXT PRIMARY KEY,
        level TEXT,
        name TEXT,
        description_fa TEXT,
        rule_json TEXT,
        regime_filter TEXT,
        horizon TEXT,
        lifecycle_state TEXT,
        first_fold_discovered INTEGER,
        folds_validated INTEGER,
        created_at_utc TEXT
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS pattern_lineage (
        child_pattern_id TEXT,
        parent_pattern_id TEXT,
        relation_type TEXT,
        min_gap_s INTEGER,
        max_gap_s INTEGER,
        role TEXT,
        PRIMARY KEY (child_pattern_id, parent_pattern_id, relation_type, role)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS pattern_occurrences (
        occurrence_id INTEGER PRIMARY KEY AUTOINCREMENT,
        pattern_id TEXT,
        horizon TEXT,
        bar_epoch INTEGER,
        fold_index INTEGER,
        split TEXT,
        start_bubble_bps REAL,
        realized_change_bps REAL,
        control_expected_bps REAL,
        excess_change_bps REAL,
        crosses_overnight INTEGER
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS pattern_validation_stats (
        pattern_id TEXT,
        horizon TEXT,
        fold_index INTEGER,
        train_n INTEGER,
        oos_n INTEGER,
        oos_nonov_n INTEGER,
        train_excess_mean_bps REAL,
        oos_excess_mean_bps REAL,
        oos_nonov_excess_mean_bps REAL,
        oos_hit_rate REAL,
        p_value REAL,
        q_value_fdr REAL,
        adwin_drift_detected INTEGER,
        PRIMARY KEY (pattern_id, horizon, fold_index)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS pattern_live_states (
        pattern_id TEXT,
        horizon TEXT,
        updated_epoch INTEGER,
        partial_progress REAL,
        trigger_state TEXT,
        last_trigger_epoch INTEGER,
        rolling_ewma_hit_rate REAL,
        lifecycle_state TEXT,
        PRIMARY KEY (pattern_id, horizon)
    )
    """,
)
REGISTRY_INDEXES: tuple[str, ...] = (
    "CREATE INDEX IF NOT EXISTS idx_occurrences_pattern "
    "ON pattern_occurrences (pattern_id, horizon, bar_epoch)",
    "CREATE INDEX IF NOT EXISTS idx_occurrences_fold "
    "ON pattern_occurrences (horizon, fold_index)",
)
REGISTRY_TABLES: tuple[str, ...] = (
    "pattern_definitions",
    "pattern_lineage",
    "pattern_occurrences",
    "pattern_validation_stats",
    "pattern_live_states",
)



class PatternRegistry:
    """Thin SQLite writer/reader for the five registry tables."""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._connection: sqlite3.Connection | None = None

    def connect(self) -> sqlite3.Connection:
        """Open (and schema-initialise) the registry connection."""

        if self._connection is None:
            connection = sqlite3.connect(str(self.path))
            connection.execute("PRAGMA journal_mode=WAL")
            connection.execute("PRAGMA synchronous=NORMAL")
            for statement in REGISTRY_SCHEMA:
                connection.execute(statement)
            for statement in REGISTRY_INDEXES:
                connection.execute(statement)
            connection.commit()
            self._connection = connection
        return self._connection

    def close(self) -> None:
        if self._connection is not None:
            self._connection.commit()
            self._connection.close()
            self._connection = None

    def __enter__(self) -> "PatternRegistry":
        self.connect()
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def write_definition(
        self,
        pattern: MinedPattern,
        *,
        lifecycle_state: str,
        first_fold_discovered: int,
        folds_validated: int,
    ) -> None:
        connection = self.connect()
        connection.execute(
            "INSERT INTO pattern_definitions VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(pattern_id) DO UPDATE SET "
            "lifecycle_state=excluded.lifecycle_state, "
            "folds_validated=excluded.folds_validated",
            (
                pattern.pattern_id,
                pattern.level,
                pattern.name,
                pattern.description_fa,
                pattern.fingerprint(),
                pattern.regime_filter,
                pattern.horizon,
                lifecycle_state,
                int(first_fold_discovered),
                int(folds_validated),
                datetime.now(tz=timezone.utc).isoformat(timespec="seconds"),
            ),
        )

    def write_lineage(
        self,
        child_pattern_id: str,
        parent_pattern_id: str,
        relation_type: str,
        min_gap_s: int,
        max_gap_s: int,
        role: str,
    ) -> None:
        connection = self.connect()
        connection.execute(
            "INSERT OR IGNORE INTO pattern_lineage VALUES (?, ?, ?, ?, ?, ?)",
            (
                child_pattern_id,
                parent_pattern_id,
                relation_type,
                int(min_gap_s),
                int(max_gap_s),
                role,
            ),
        )

    def write_occurrences(self, rows: Iterable[Sequence[Any]]) -> int:
        payload = list(rows)
        if not payload:
            return 0
        connection = self.connect()
        connection.executemany(
            "INSERT INTO pattern_occurrences (pattern_id, horizon, bar_epoch, "
            "fold_index, split, start_bubble_bps, realized_change_bps, "
            "control_expected_bps, excess_change_bps, crosses_overnight) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            payload,
        )
        return len(payload)


    def write_validation(self, row: dict[str, Any]) -> None:
        connection = self.connect()
        connection.execute(
            "INSERT INTO pattern_validation_stats VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(pattern_id, horizon, fold_index) DO UPDATE SET "
            "oos_nonov_n=excluded.oos_nonov_n, oos_hit_rate=excluded.oos_hit_rate, "
            "p_value=excluded.p_value, q_value_fdr=excluded.q_value_fdr, "
            "adwin_drift_detected=excluded.adwin_drift_detected",
            (
                row["pattern_id"],
                row["horizon"],
                int(row["fold_index"]),
                int(row["train_n"]),
                int(row["oos_n"]),
                int(row["oos_nonov_n"]),
                float(row["train_excess_mean_bps"]),
                float(row["oos_excess_mean_bps"]),
                float(row["oos_nonov_excess_mean_bps"]),
                float(row["oos_hit_rate"]),
                float(row["p_value"]),
                float(row["q_value_fdr"]),
                int(row["adwin_drift_detected"]),
            ),
        )

    def write_live_state(self, row: dict[str, Any]) -> None:
        connection = self.connect()
        connection.execute(
            "INSERT INTO pattern_live_states VALUES (?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(pattern_id, horizon) DO UPDATE SET "
            "updated_epoch=excluded.updated_epoch, "
            "rolling_ewma_hit_rate=excluded.rolling_ewma_hit_rate, "
            "lifecycle_state=excluded.lifecycle_state, "
            "trigger_state=excluded.trigger_state, "
            "last_trigger_epoch=excluded.last_trigger_epoch",
            (
                row["pattern_id"],
                row["horizon"],
                int(row["updated_epoch"]),
                float(row["partial_progress"]),
                row["trigger_state"],
                int(row["last_trigger_epoch"]),
                float(row["rolling_ewma_hit_rate"]),
                row["lifecycle_state"],
            ),
        )

    def commit(self) -> None:
        if self._connection is not None:
            self._connection.commit()

    def table_counts(self) -> dict[str, int]:
        connection = self.connect()
        return {
            table: int(
                connection.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
            )
            for table in REGISTRY_TABLES
        }

    def fetch_definitions(
        self, lifecycle_state: str | None = None
    ) -> list[dict[str, Any]]:
        connection = self.connect()
        sql = "SELECT * FROM pattern_definitions"
        params: tuple[Any, ...] = ()
        if lifecycle_state is not None:
            sql += " WHERE lifecycle_state = ?"
            params = (lifecycle_state,)
        cursor = connection.execute(sql, params)
        columns = [description[0] for description in cursor.description]
        return [dict(zip(columns, row)) for row in cursor.fetchall()]

    def fetch_validation(self, horizon: str | None = None) -> list[dict[str, Any]]:
        connection = self.connect()
        sql = "SELECT * FROM pattern_validation_stats"
        params: tuple[Any, ...] = ()
        if horizon is not None:
            sql += " WHERE horizon = ?"
            params = (horizon,)
        cursor = connection.execute(sql, params)
        columns = [description[0] for description in cursor.description]
        return [dict(zip(columns, row)) for row in cursor.fetchall()]



@dataclass
class BarEventAggregates:
    """Per-bar event-flag surges and token counts from the lagged offer window."""

    flags: dict[str, np.ndarray]
    tokens: np.ndarray

    def token(self, name: str) -> np.ndarray:
        return self.tokens[:, MICRO_TOKEN_DEFS.index(name)]


def bar_event_aggregates(
    tape: EventTape, dataset: LabBarDataset
) -> BarEventAggregates:
    """Count flag surges and primary tokens inside each ``(t-600, t-300]`` window."""

    n = dataset.n_bars
    flags = {name: np.zeros(n, dtype=np.float64) for name, _ in FLAG_SURGE_DEFS}
    tokens = np.zeros((n, len(MICRO_TOKEN_DEFS)), dtype=np.float32)
    known_order = tape.known_order
    flag_values = tape.event_flags[known_order]
    codes = tape.event_code[known_order].astype(np.int64)
    eligible = tape.is_ml_spot_eligible[known_order]
    flag_bits = {
        "burst_lt2s": FLAG_BURST,
        "crossed_book": FLAG_CROSSED,
        "odd_digit_10k": FLAG_ODD_DIGIT,
        "high_digit_80_90k_sell": FLAG_HIGH8090_SELL,
        "mid_digit_30_60k_buy": FLAG_MID3060_BUY,
    }
    token_names = {
        "pn_tmr_sell_l23": "PN_TMR_SELL_L23",
        "phys_tdy_buy": "PHYS_TDY_BUY",
        "phys_tdy_sell_l23": "PHYS_TDY_SELL_L23",
    }
    for row in range(n):
        lo, hi = dataset.bar_offer_slices[row]
        if hi <= lo:
            continue
        window = np.arange(lo, hi)
        window = window[eligible[window]]
        if window.size == 0:
            continue
        window_flags = flag_values[window]
        for name, bit in flag_bits.items():
            flags[name][row] = float(np.count_nonzero(window_flags & bit))
        window_codes = codes[window]
        counts = np.bincount(window_codes, minlength=len(MICRO_TOKEN_DEFS))
        tokens[row, : counts.size] = counts.astype(np.float32)
        for name, token in token_names.items():
            flags[name][row] = float(counts[MICRO_TOKEN_DEFS.index(token)])
    return BarEventAggregates(flags=flags, tokens=tokens)


def mine_atomic_events(
    dataset: LabBarDataset,
    train_idx: np.ndarray,
    horizon: str,
    *,
    quantiles: tuple[float, float] = (0.85, 0.15),
    aggregates: BarEventAggregates | None = None,
    flag_quantile: float = 0.90,
) -> list[MinedPattern]:
    """Train-quantile atomic feature extremes plus discrete event-flag surges."""

    train_idx = np.asarray(train_idx, dtype=np.int64)
    high_q, low_q = quantiles
    patterns: list[MinedPattern] = []
    for name in ATOMIC_FEATURES:
        values = dataset.column(name).astype(np.float64)
        train_values = values[train_idx]
        train_values = train_values[np.isfinite(train_values)]
        if train_values.size < 8:
            continue
        upper = float(np.quantile(train_values, high_q))
        lower = float(np.quantile(train_values, low_q))
        if np.isfinite(upper):
            mask = values >= upper
            patterns.append(
                MinedPattern(
                    pattern_id=f"atomic:{horizon}:{name}:HIGH_Q{int(high_q * 100)}",
                    level="ATOMIC",
                    family="atomic",
                    name=f"{name} >= {upper:.3f}",
                    horizon=horizon,
                    mask=mask,
                    rule={
                        "kind": "feature_threshold",
                        "feature": name,
                        "op": ">=",
                        "threshold": upper,
                        "quantile": high_q,
                    },
                    description_fa=f"اوج {name} بالاتر از صدک {int(high_q * 100)} آموزش",
                )
            )
        if np.isfinite(lower):
            mask = values <= lower
            patterns.append(
                MinedPattern(
                    pattern_id=f"atomic:{horizon}:{name}:LOW_Q{int(low_q * 100)}",
                    level="ATOMIC",
                    family="atomic",
                    name=f"{name} <= {lower:.3f}",
                    horizon=horizon,
                    mask=mask,
                    rule={
                        "kind": "feature_threshold",
                        "feature": name,
                        "op": "<=",
                        "threshold": lower,
                        "quantile": low_q,
                    },
                    description_fa=f"کف {name} پایین‌تر از صدک {int(low_q * 100)} آموزش",
                )
            )
    if aggregates is None:
        return patterns
    for name, _token in FLAG_SURGE_DEFS:
        counts = aggregates.flags[name]
        train_counts = counts[train_idx]
        if train_counts.size < 8:
            continue
        threshold = float(np.quantile(train_counts, flag_quantile))
        threshold = float(max(math.floor(threshold), 1.0))
        mask = counts >= threshold
        patterns.append(
            MinedPattern(
                pattern_id=f"atomic:{horizon}:flag:{name}:>={int(threshold)}",
                level="ATOMIC",
                family="atomic",
                name=f"{name} >= {int(threshold)}",
                horizon=horizon,
                mask=mask,
                rule={
                    "kind": "event_surge",
                    "event": name,
                    "threshold": threshold,
                    "quantile": flag_quantile,
                },
                description_fa=f"جهش رویداد {name} دست‌کم {int(threshold)} در کندل قبلی",
            )
        )
    return patterns



@dataclass
class TokenStreams:
    """Per-token chronological event streams mapped to their informing bar."""

    tokens: tuple[str, ...]
    occurred: tuple[np.ndarray, ...]
    inform: tuple[np.ndarray, ...]
    train_counts: np.ndarray
    inform_counts: np.ndarray | None = None

    def top_tokens(self, limit: int) -> list[int]:
        order = np.argsort(-self.train_counts)
        return [int(code) for code in order[:limit] if self.train_counts[code] > 0]

    def for_train(self, train_idx: np.ndarray) -> "TokenStreams":
        """Same streams with the token frequency range restricted to ``train_idx``."""

        if self.inform_counts is None:
            return self
        counts = self.inform_counts[np.asarray(train_idx, dtype=np.int64)].sum(axis=0)
        return TokenStreams(
            tokens=self.tokens,
            occurred=self.occurred,
            inform=self.inform,
            train_counts=counts.astype(np.int64),
            inform_counts=self.inform_counts,
        )


def build_token_streams(
    tape: EventTape, dataset: LabBarDataset, train_idx: np.ndarray
) -> TokenStreams:
    """Map every eligible offer token to the first bar allowed to use it."""

    n = dataset.n_bars
    window_start = dataset.bar_end_epoch - dataset.bar_seconds
    inform = np.searchsorted(window_start, tape.effective_known_epoch, side="left")
    keep = (inform < n) & tape.is_ml_spot_eligible
    occurred_all = tape.occurred_epoch[keep]
    codes_all = tape.event_code[keep].astype(np.int64)
    inform_all = inform[keep]
    occurred: list[np.ndarray] = []
    informs: list[np.ndarray] = []
    counts = np.zeros(len(MICRO_TOKEN_DEFS), dtype=np.int64)
    inform_counts = np.zeros((n, len(MICRO_TOKEN_DEFS)), dtype=np.int64)
    train_idx = np.asarray(train_idx, dtype=np.int64)
    for code in range(len(MICRO_TOKEN_DEFS)):
        selector = codes_all == code
        if not np.any(selector):
            occurred.append(np.empty(0, dtype=np.float64))
            informs.append(np.empty(0, dtype=np.int64))
            continue
        order = np.argsort(occurred_all[selector], kind="stable")
        occurred.append(np.ascontiguousarray(occurred_all[selector][order]))
        informs.append(np.ascontiguousarray(inform_all[selector][order]))
        bar_counts = np.bincount(inform_all[selector], minlength=n)
        inform_counts[:, code] = bar_counts
        counts[code] = int(bar_counts[train_idx].sum())
    return TokenStreams(
        tokens=MICRO_TOKEN_DEFS,
        occurred=tuple(occurred),
        inform=tuple(informs),
        train_counts=counts,
        inform_counts=inform_counts,
    )


def _mask_from_bars(n_bars: int, bars: np.ndarray) -> np.ndarray:
    mask = np.zeros(n_bars, dtype=bool)
    if bars.size:
        mask[np.unique(bars.astype(np.int64))] = True
    return mask


def _pair_match(
    left_occurred: np.ndarray,
    right_occurred: np.ndarray,
    min_gap_s: float,
    max_gap_s: float,
) -> np.ndarray:
    """Boolean selector over ``right_occurred`` with a ``left`` event in the gap."""

    if left_occurred.size == 0 or right_occurred.size == 0:
        return np.zeros(right_occurred.shape, dtype=bool)
    lower = np.searchsorted(left_occurred, right_occurred - max_gap_s, side="left")
    upper = np.searchsorted(left_occurred, right_occurred - min_gap_s, side="right")
    return upper > lower



def mine_gapped_sequences(
    tape: EventTape,
    dataset: LabBarDataset,
    train_idx: np.ndarray,
    horizon: str,
    *,
    min_support: int = 30,
    min_weeks: int = 3,
    top_tokens: int = 16,
    max_triples: int = 40,
    intra_bar_gap: tuple[int, int] = (1, 300),
    cross_bar_gap: tuple[int, int] = (301, 1_800),
    streams: TokenStreams | None = None,
    weeks: np.ndarray | None = None,
) -> list[MinedPattern]:
    """Gapped ``E1 -> gap -> E2`` and greedy ``E1 -> E2 -> E3`` offer sequences.

    Support pruning is ``PrefixSpan``-style: a 3-step extension is only formed
    from a 2-step prefix that already clears ``min_support`` in ``>= min_weeks``
    distinct ISO weeks of the training bars.
    """

    train_idx = np.asarray(train_idx, dtype=np.int64)
    if streams is None:
        streams = build_token_streams(tape, dataset, train_idx)
    if weeks is None:
        weeks = iso_weeks(dataset.bar_end_epoch)
    n_bars = dataset.n_bars
    candidates = streams.top_tokens(top_tokens)
    patterns: list[MinedPattern] = []
    pair_payload: list[tuple[int, int, np.ndarray, tuple[int, int]]] = []

    for token_left, token_right in itertools.permutations(candidates, 2):
        left_occurred = streams.occurred[token_left]
        right_occurred = streams.occurred[token_right]
        right_inform = streams.inform[token_right]
        for gap in (intra_bar_gap, cross_bar_gap):
            matched = _pair_match(left_occurred, right_occurred, gap[0], gap[1])
            if not np.any(matched):
                continue
            bars = right_inform[matched]
            mask = _mask_from_bars(n_bars, bars)
            support = int(mask[train_idx].sum())
            if support < min_support:
                continue
            distinct_weeks = int(np.unique(weeks[train_idx[mask[train_idx]]]).size)
            if distinct_weeks < min_weeks:
                continue
            patterns.append(
                MinedPattern(
                    pattern_id=(
                        f"seq2:{horizon}:{MICRO_TOKEN_DEFS[token_left]}>"
                        f"{MICRO_TOKEN_DEFS[token_right]}:{gap[0]}-{gap[1]}"
                    ),
                    level="SEQUENCE",
                    family="sequence",
                    name=(
                        f"{MICRO_TOKEN_DEFS[token_left]} ->[{gap[0]}..{gap[1]}s]-> "
                        f"{MICRO_TOKEN_DEFS[token_right]}"
                    ),
                    horizon=horizon,
                    mask=mask,
                    rule={
                        "kind": "gapped_pair",
                        "first": MICRO_TOKEN_DEFS[token_left],
                        "second": MICRO_TOKEN_DEFS[token_right],
                        "min_gap_s": int(gap[0]),
                        "max_gap_s": int(gap[1]),
                    },
                    description_fa=(
                        f"توالی {MICRO_TOKEN_DEFS[token_left]} سپس "
                        f"{MICRO_TOKEN_DEFS[token_right]} با فاصله "
                        f"{gap[0]} تا {gap[1]} ثانیه"
                    ),
                )
            )
            pair_payload.append((token_left, token_right, right_occurred[matched], gap))

    if not pair_payload:
        return patterns
    pair_payload.sort(key=lambda item: -int(item[2].size))
    triples = 0
    for token_left, token_middle, pair_end_occurred, gap in pair_payload[:12]:
        for token_third in candidates[:8]:
            if token_third in (token_left, token_middle):
                continue
            matched = _pair_match(
                pair_end_occurred,
                streams.occurred[token_third],
                cross_bar_gap[0],
                cross_bar_gap[1],
            )
            if not np.any(matched):
                continue
            mask = _mask_from_bars(n_bars, streams.inform[token_third][matched])
            support = int(mask[train_idx].sum())
            if support < min_support:
                continue
            distinct_weeks = int(np.unique(weeks[train_idx[mask[train_idx]]]).size)
            if distinct_weeks < min_weeks:
                continue
            patterns.append(
                MinedPattern(
                    pattern_id=(
                        f"seq3:{horizon}:{MICRO_TOKEN_DEFS[token_left]}>"
                        f"{MICRO_TOKEN_DEFS[token_middle]}>"
                        f"{MICRO_TOKEN_DEFS[token_third]}:{gap[0]}-{gap[1]}"
                    ),
                    level="SEQUENCE",
                    family="sequence",
                    name=(
                        f"{MICRO_TOKEN_DEFS[token_left]} -> "
                        f"{MICRO_TOKEN_DEFS[token_middle]} -> "
                        f"{MICRO_TOKEN_DEFS[token_third]}"
                    ),
                    horizon=horizon,
                    mask=mask,
                    rule={
                        "kind": "gapped_triple",
                        "first": MICRO_TOKEN_DEFS[token_left],
                        "second": MICRO_TOKEN_DEFS[token_middle],
                        "third": MICRO_TOKEN_DEFS[token_third],
                        "min_gap_s": int(gap[0]),
                        "max_gap_s": int(gap[1]),
                        "second_gap_s": [int(cross_bar_gap[0]), int(cross_bar_gap[1])],
                    },
                    description_fa="توالی سه‌مرحله‌ای ریزساختار با فاصله چند کندلی",
                )
            )
            triples += 1
            if triples >= max_triples:
                break
        if triples >= max_triples:
            break
    return patterns



def znorm_windows(values: np.ndarray, m: int) -> np.ndarray:
    """Per-window z-normalized sliding windows ``(C, n_windows, m)``."""

    values = np.atleast_2d(np.asarray(values, dtype=np.float64))
    m = int(m)
    if values.shape[1] < m:
        return np.zeros((values.shape[0], 0, m), dtype=np.float64)
    windows = np.lib.stride_tricks.sliding_window_view(values, m, axis=-1)
    windows = np.ascontiguousarray(windows)
    mean = windows.mean(axis=-1, keepdims=True)
    scale = windows.std(axis=-1, keepdims=True)
    scale = np.where(scale < 1e-9, 1.0, scale)
    return (windows - mean) / scale


def matrix_profile(
    values: np.ndarray, m: int, *, backend: str = "auto"
) -> dict[str, Any]:
    """Z-normalized matrix profile (``STUMPY`` when healthy, NumPy otherwise)."""

    data = np.atleast_2d(np.asarray(values, dtype=np.float64))
    m = int(m)
    n_windows = max(data.shape[1] - m + 1, 0)
    result: dict[str, Any] = {
        "profile": np.full(n_windows, np.inf),
        "index": np.zeros(n_windows, dtype=np.int64),
        "backend": "numpy",
    }
    if n_windows <= 1:
        return result
    if backend in ("auto", "stumpy"):
        stumpy = import_stumpy()
        if stumpy is not None:
            try:
                profiles: list[np.ndarray] = []
                indices: list[np.ndarray] = []
                for channel in data:
                    tree = stumpy.stump(channel, m=m)
                    profiles.append(np.asarray(tree[:, 0], dtype=np.float64))
                    indices.append(np.asarray(tree[:, 1], dtype=np.int64))
                stack = np.vstack(profiles)
                if np.all(np.isfinite(stack)):
                    best = np.argmin(stack, axis=0)
                    index_stack = np.vstack(indices)
                    return {
                        "profile": stack[best, np.arange(n_windows)],
                        "index": index_stack[best, np.arange(n_windows)],
                        "backend": "stumpy",
                    }
            except Exception:  # pragma: no cover - numba/env mismatch fallback
                pass
    windows = znorm_windows(data, m)
    n_channels = windows.shape[0]
    profile = np.full(n_windows, np.inf)
    index = np.zeros(n_windows, dtype=np.int64)
    block = 256
    for start in range(0, n_windows, block):
        stop = min(start + block, n_windows)
        dots = np.zeros((stop - start, n_windows), dtype=np.float64)
        for channel in range(n_channels):
            dots += windows[channel, start:stop] @ windows[channel].T
        distances = np.sqrt(np.maximum(2.0 * m - 2.0 * dots, 0.0))
        rows = np.arange(start, stop)
        distances[np.abs(rows[:, None] - np.arange(n_windows)[None, :]) < m] = np.inf
        best = np.argmin(distances, axis=1)
        profile[rows] = distances[np.arange(stop - start), best]
        index[rows] = best.astype(np.int64)
    return {"profile": profile, "index": index, "backend": "numpy"}


def _window_distances(data: np.ndarray, centroid: np.ndarray) -> np.ndarray:
    """Distance from every z-normalized window to one motif centroid."""

    m = centroid.shape[1]
    windows = znorm_windows(data, m)
    if windows.shape[1] == 0:
        return np.empty(0)
    diff = windows - centroid[:, None, :]
    return np.sqrt(np.mean(np.sum(diff * diff, axis=-1), axis=0))



def mine_stumpy_motifs(
    dataset: LabBarDataset,
    train_idx: np.ndarray,
    horizon: str,
    *,
    m: int = 12,
    max_motifs: int = 12,
    radius_quantile: float = 0.15,
    backend: str = "auto",
    max_points: int = 6_000,
) -> list[MinedPattern]:
    """Matrix-profile motifs fitted on contiguous train bars only."""

    train_idx = np.asarray(train_idx, dtype=np.int64)
    if train_idx.size < m + 8:
        return []
    bubble = dataset.bubble_bps.astype(np.float64)
    delta_bubble = np.zeros_like(bubble)
    delta_bubble[1:] = np.diff(bubble)
    channels = np.vstack(
        [
            delta_bubble,
            dataset.column("union_to_parity_bps").astype(np.float64),
            dataset.column("intrabar_ofi_qty_15m").astype(np.float64),
        ]
    )
    train_values = channels[:, train_idx]
    mean = train_values.mean(axis=1, keepdims=True)
    scale = train_values.std(axis=1, keepdims=True)
    scale = np.where(scale < 1e-9, 1.0, scale)
    standardized = (channels - mean) / scale
    segment_rows = train_idx[-max_points:]
    segment = standardized[:, segment_rows]
    profile = matrix_profile(segment, m, backend=backend)
    values = profile["profile"]
    if values.size == 0 or not np.any(np.isfinite(values)):
        return []
    anchors: list[int] = []
    for candidate in np.argsort(values).tolist():
        if not math.isfinite(float(values[candidate])):
            continue
        if all(abs(candidate - anchor) > m for anchor in anchors):
            anchors.append(int(candidate))
        if len(anchors) >= max_motifs:
            break
    if not anchors:
        return []
    windows = znorm_windows(segment, m)
    position_of_train = {
        int(row): position for position, row in enumerate(segment_rows.tolist())
    }
    search_positions = np.asarray(
        [position_of_train.get(int(row), -1) for row in train_idx.tolist()],
        dtype=np.int64,
    )
    seen: set[tuple[float, ...]] = set()
    patterns: list[MinedPattern] = []
    for rank, start in enumerate(anchors):
        centroid = windows[:, start, :]
        key = tuple(np.round(centroid.ravel(), 5).tolist())
        if key in seen:
            continue
        seen.add(key)
        distances = _window_distances(standardized, centroid)
        if distances.size == 0:
            continue
        available = search_positions >= (m - 1)
        if not np.any(available):
            continue
        train_positions = np.clip(
            search_positions - m + 1, 0, distances.size - 1
        )
        train_distances = distances[train_positions[available]]
        train_distances = train_distances[np.isfinite(train_distances)]
        if train_distances.size == 0:
            continue
        radius = float(np.quantile(train_distances, radius_quantile))
        mask = np.zeros(dataset.n_bars, dtype=bool)
        active = np.flatnonzero(distances <= radius)
        mask[np.minimum(active + m - 1, dataset.n_bars - 1)] = True
        anchor_epoch = int(dataset.bar_end_epoch[int(segment_rows[start])])
        patterns.append(
            MinedPattern(
                pattern_id=f"motif:{horizon}:m{m}:{anchor_epoch}",
                level="MOTIF",
                family="motif",
                name=f"motif#{rank + 1} @{anchor_epoch}",
                horizon=horizon,
                mask=mask,
                rule={
                    "kind": "matrix_profile_motif",
                    "window": int(m),
                    "anchor_epoch": anchor_epoch,
                    "anchor_index": int(start),
                    "radius": radius,
                    "radius_quantile": float(radius_quantile),
                    "profile_backend": profile["backend"],
                    "channels": [
                        "delta_bubble_bps",
                        "union_to_parity_bps",
                        "intrabar_ofi_qty_15m",
                    ],
                    "centroid": np.round(centroid, 5).tolist(),
                },
                description_fa=(
                    "الگوی ماتریس‌پروفایل روی تغییر حباب، اختلاف اتحادیه و "
                    "جریان سفارش"
                ),
            )
        )
    return patterns



class StreamingMotifMonitor:
    """Streaming motif / discord monitor (``stumpy.stumpi`` with NumPy fallback)."""

    def __init__(
        self,
        m: int = 12,
        *,
        backend: str = "auto",
        maxlen: int = 512,
        egress: bool = True,
    ) -> None:
        self.m = int(m)
        self.backend = backend
        self.maxlen = int(maxlen)
        self.egress = bool(egress)
        self._buffer: list[float] = []
        self._stumpy = None
        self._stumpy_ready = False
        self.updates = 0
        self.last_motif_index = -1
        self.last_distance = float("inf")
        self.last_backend = "numpy"

    def update(self, value: float) -> dict[str, Any]:
        """Consume one new observation and report the nearest motif distance."""

        self.updates += 1
        self._buffer.append(float(value))
        if len(self._buffer) > self.maxlen:
            del self._buffer[0 : len(self._buffer) - self.maxlen]
        if self.backend in ("auto", "stumpy") and self._stumpy is None:
            stumpy = import_stumpy()
            if stumpy is not None:
                try:
                    self._stumpy = stumpy.stumpi(
                        np.asarray(self._buffer, dtype=np.float64),
                        m=self.m,
                        egress=self.egress,
                    )
                    self._stumpy_ready = True
                except Exception:  # pragma: no cover - optional dependency
                    self._stumpy = None
        if self._stumpy is not None and self._stumpy_ready:
            try:
                self._stumpy.update(float(value))
                profile = np.asarray(self._stumpy.P_, dtype=np.float64)
                if np.any(np.isfinite(profile)):
                    index = int(np.nanargmin(profile))
                    self.last_motif_index = index
                    self.last_distance = float(profile[index])
                    self.last_backend = "stumpy"
                    return {
                        "motif_index": self.last_motif_index,
                        "distance": self.last_distance,
                        "backend": self.last_backend,
                    }
            except Exception:  # pragma: no cover - optional dependency
                self._stumpy_ready = False
        self.last_backend = "numpy"
        windows = znorm_windows(
            np.asarray(self._buffer, dtype=np.float64)[None, :], self.m
        )
        if windows.shape[1] < 2:
            return {"motif_index": -1, "distance": float("inf"), "backend": "numpy"}
        newest = windows[0, -1]
        diff = windows[0, :-1] - newest
        distances = np.sqrt(np.mean(diff * diff, axis=-1))
        index = int(np.argmin(distances))
        self.last_motif_index = index
        self.last_distance = float(distances[index])
        return {
            "motif_index": self.last_motif_index,
            "distance": self.last_distance,
            "backend": self.last_backend,
        }

    def discord(self) -> int:
        """Index of the least-matched recent window (largest distance)."""

        windows = znorm_windows(
            np.asarray(self._buffer, dtype=np.float64)[None, :], self.m
        )
        if windows.shape[1] < 2:
            return -1
        newest = windows[0, -1]
        diff = windows[0, :-1] - newest
        distances = np.sqrt(np.mean(diff * diff, axis=-1))
        return int(np.argmax(distances))


def lagged_activation(
    mask: np.ndarray,
    bar_epochs: np.ndarray,
    min_gap_s: int,
    max_gap_s: int,
) -> np.ndarray:
    """True where ``mask`` fired ``min_gap_s..max_gap_s`` seconds before the bar."""

    mask = np.asarray(mask, dtype=bool)
    prefix = np.concatenate([[0], np.cumsum(mask.astype(np.int64))])
    upper = np.searchsorted(bar_epochs, bar_epochs - int(min_gap_s), side="right")
    lower = np.searchsorted(bar_epochs, bar_epochs - int(max_gap_s), side="left")
    return (prefix[upper] - prefix[lower]) > 0



def mine_composite_patterns(
    dataset: LabBarDataset,
    horizon: str,
    level1: Sequence[MinedPattern],
    *,
    max_level1: int = 30,
    max_candidates: int = 400,
    min_gap_s: int = 300,
    max_gap_s: int = 1_800,
) -> list[MinedPattern]:
    """Bounded level-2 composites from the strongest train-scoring level-1 rules."""

    top = list(level1)[: int(max_level1)]
    if not top:
        return []
    bar_epochs = dataset.bar_end_epoch
    bubble = dataset.bubble_bps.astype(np.float64)
    weekend = dataset.crosses_xau_weekend
    composites: list[MinedPattern] = []
    seen: set[str] = set()

    def add(pattern: MinedPattern) -> None:
        if pattern.pattern_id in seen or len(composites) >= max_candidates:
            return
        seen.add(pattern.pattern_id)
        composites.append(pattern)

    for first, second in itertools.combinations(top[:14], 2):
        add(
            MinedPattern(
                pattern_id=f"comp:{horizon}:AND:{first.pattern_id}|{second.pattern_id}",
                level="COMPOSITE",
                family="composite",
                name=f"AND({first.name}, {second.name})",
                horizon=horizon,
                mask=first.mask & second.mask,
                rule={
                    "kind": "and",
                    "parents": [
                        {"pattern_id": first.pattern_id, "role": "trigger"},
                        {"pattern_id": second.pattern_id, "role": "trigger"},
                    ],
                },
                regime_filter="",
                description_fa="هم‌زمانی دو الگوی سطح‌یک در یک کندل",
            )
        )
    for first, second in itertools.product(top[:12], repeat=2):
        if first.pattern_id == second.pattern_id:
            continue
        lagged = lagged_activation(first.mask, bar_epochs, min_gap_s, max_gap_s)
        add(
            MinedPattern(
                pattern_id=(
                    f"comp:{horizon}:FOLLOWED_BY:{first.pattern_id}>{second.pattern_id}"
                ),
                level="COMPOSITE",
                family="composite",
                name=f"FOLLOWED_BY({first.name} -> {second.name})",
                horizon=horizon,
                mask=lagged & second.mask,
                rule={
                    "kind": "followed_by",
                    "min_gap_s": int(min_gap_s),
                    "max_gap_s": int(max_gap_s),
                    "parents": [
                        {"pattern_id": first.pattern_id, "role": "precondition"},
                        {"pattern_id": second.pattern_id, "role": "trigger"},
                    ],
                },
                description_fa="الگوی دوم پس از الگوی اول در بازه چند کندلی",
            )
        )
    for first, second in itertools.product(top[:12], repeat=2):
        if first.pattern_id == second.pattern_id:
            continue
        add(
            MinedPattern(
                pattern_id=(
                    f"comp:{horizon}:WITHOUT:{first.pattern_id}!{second.pattern_id}"
                ),
                level="COMPOSITE",
                family="composite",
                name=f"WITHOUT({first.name}, {second.name})",
                horizon=horizon,
                mask=first.mask & ~second.mask,
                rule={
                    "kind": "without",
                    "parents": [
                        {"pattern_id": first.pattern_id, "role": "trigger"},
                        {"pattern_id": second.pattern_id, "role": "veto"},
                    ],
                },
                description_fa="الگوی جریان بدون همراهی شوک ماکرو",
            )
        )
    regimes: tuple[tuple[str, np.ndarray], ...] = (
        ("bubble_lt_-25", bubble < -25.0),
        ("bubble_gt_+25", bubble > 25.0),
        ("xau_weekend_closed", weekend.astype(bool)),
    )
    for first in top[:10]:
        for regime_name, regime_mask in regimes:
            add(
                MinedPattern(
                    pattern_id=f"comp:{horizon}:{first.pattern_id}|{regime_name}",
                    level="COMPOSITE",
                    family="composite",
                    name=f"{first.name} | {regime_name}",
                    horizon=horizon,
                    mask=first.mask & regime_mask,
                    rule={
                        "kind": "regime_conditioned",
                        "regime": regime_name,
                        "parents": [{"pattern_id": first.pattern_id, "role": "trigger"}],
                    },
                    regime_filter=regime_name,
                    description_fa=f"الگوی سطح‌یک در رژیم {regime_name}",
                )
            )
    return composites



def fit_control_baseline(
    dataset: LabBarDataset, labels: HorizonLabels, train_idx: np.ndarray
) -> np.ndarray:
    """Train-only Ridge control prediction on every bar (mean fallback)."""

    target = np.asarray(labels.target_change_bps, dtype=np.float64)
    train_idx = np.asarray(train_idx, dtype=np.int64)
    rows = train_idx[np.isfinite(target[train_idx])]
    if rows.size < 12:
        fallback = float(np.mean(target[rows])) if rows.size else 0.0
        return np.full(target.shape, fallback, dtype=np.float64)
    design = np.column_stack(
        [
            dataset.column("bubble_level_bps").astype(np.float64),
            dataset.column("bubble_vs_recent_center_bps").astype(np.float64),
            np.asarray(labels.crosses_overnight, dtype=np.float64),
        ]
    )
    try:
        from sklearn.linear_model import Ridge

        model = Ridge(alpha=1.0)
        model.fit(design[rows], target[rows])
        return model.predict(design)
    except Exception:  # pragma: no cover - sklearn is present in the lab venv
        return np.full(target.shape, float(np.mean(target[rows])), dtype=np.float64)


def _evaluate_pattern_oos(
    pattern: MinedPattern,
    *,
    dataset: LabBarDataset,
    labels: HorizonLabels,
    excess: np.ndarray,
    eval_idx: np.ndarray,
) -> dict[str, Any]:
    """Strictly causal OOS metrics (all and non-overlapping) for one pattern."""

    mask = pattern.mask
    rows = eval_idx[mask[eval_idx]]
    rows = rows[np.isfinite(excess[rows])]
    if rows.size == 0:
        return {
            "oos_n": 0,
            "oos_excess_mean_bps": 0.0,
            "oos_nonov_n": 0,
            "oos_nonov_excess_mean_bps": 0.0,
            "oos_hit_rate": 0.0,
            "p_value": 1.0,
            "nonov_rows": np.empty(0, dtype=np.int64),
        }
    nonov = nonoverlapping_indices(
        dataset.bar_end_epoch, labels.target_epoch, rows
    )
    values = excess[nonov]
    hits = (np.sign(values) == pattern.direction).astype(np.float64)
    return {
        "oos_n": int(rows.size),
        "oos_excess_mean_bps": float(np.mean(excess[rows])),
        "oos_nonov_n": int(nonov.size),
        "oos_nonov_excess_mean_bps": float(np.mean(values)) if values.size else 0.0,
        "oos_hit_rate": float(np.mean(hits)) if hits.size else 0.0,
        "p_value": float(t_test_p_value(values)),
        "nonov_rows": nonov,
    }



def score_candidates(
    candidates: Sequence[MinedPattern],
    excess: np.ndarray,
    train_idx: np.ndarray,
    weeks: np.ndarray,
) -> list[MinedPattern]:
    """Fill each candidate's train support / weeks / lift / t-stat in place."""

    for pattern in candidates:
        support, distinct_weeks, mean, t_stat = pattern_statistics(
            pattern.mask, train_idx, excess, weeks
        )
        pattern.train_support = support
        pattern.train_weeks = distinct_weeks
        pattern.train_excess_mean_bps = mean
        pattern.train_t_stat = t_stat
        pattern.direction = 0 if abs(mean) < 1e-12 else int(np.sign(mean))
        pattern.shrunk_lift_bps = shrunk_lift(mean, support)
    return list(candidates)


def fold_pattern_features(
    dataset: LabBarDataset, selected: Sequence[MinedPattern]
) -> np.ndarray:
    """Seven strictly causal per-bar pattern columns for one fold."""

    n = dataset.n_bars
    bull = np.zeros(n, dtype=np.float64)
    bear = np.zeros(n, dtype=np.float64)
    net = np.zeros(n, dtype=np.float64)
    count = np.zeros(n, dtype=np.float64)
    seq = np.zeros(n, dtype=np.float64)
    composite = np.zeros(n, dtype=np.float64)
    motif = np.zeros(n, dtype=np.float64)
    for pattern in selected:
        lift = float(pattern.shrunk_lift_bps)
        if lift == 0.0:
            continue
        mask = pattern.mask
        if lift > 0:
            bull[mask] += lift
        else:
            bear[mask] += -lift
        net[mask] += lift
        count[mask] += 1.0
        if pattern.family == "sequence":
            seq[mask] += lift
        elif pattern.family == "composite":
            composite[mask] += lift
        elif pattern.family == "motif":
            motif[mask] += lift
    matrix = np.column_stack([bull, bear, net, count, seq, composite, motif])
    return matrix.astype(np.float32)


def serialize_pattern_specs(
    patterns: Sequence[MinedPattern],
    selected_ids: set[str],
) -> list[dict[str, Any]]:
    """Export topologically ordered frozen pattern rules + parents for replay."""

    by_id: dict[str, MinedPattern] = {}
    for pattern in patterns:
        by_id.setdefault(pattern.pattern_id, pattern)
    needed: dict[str, bool] = {pid: True for pid in selected_ids if pid in by_id}
    queue = list(needed.keys())
    while queue:
        pid = queue.pop(0)
        parent_entries = by_id[pid].rule.get("parents", [])
        for parent in parent_entries:
            parent_id = str(parent.get("pattern_id", ""))
            if parent_id and parent_id in by_id and parent_id not in needed:
                needed[parent_id] = False
                queue.append(parent_id)

    def _order_key(pid: str) -> tuple[int, str]:
        lvl = by_id[pid].level
        return (1 if lvl == "COMPOSITE" else 0, pid)

    specs: list[dict[str, Any]] = []
    for pid in sorted(needed, key=_order_key):
        pattern = by_id[pid]
        specs.append(
            {
                "pattern_id": pattern.pattern_id,
                "level": pattern.level,
                "family": pattern.family,
                "name": pattern.name,
                "horizon": pattern.horizon,
                "rule": dict(pattern.rule),
                "regime_filter": pattern.regime_filter,
                "description_fa": pattern.description_fa,
                "shrunk_lift_bps": float(pattern.shrunk_lift_bps),
                "selected": bool(needed[pid]),
            }
        )
    return specs


def replay_frozen_pattern_objects(
    dataset: LabBarDataset,
    tape: EventTape,
    frozen_specs: Sequence[dict[str, Any]],
) -> tuple[list[MinedPattern], list[str]]:
    """Replay frozen pattern rules and return active ``MinedPattern`` objects."""

    n = dataset.n_bars
    if not frozen_specs or n == 0:
        return [], []

    needs_aggregates = any(
        spec.get("rule", {}).get("kind") == "event_surge" for spec in frozen_specs
    )
    needs_streams = any(
        spec.get("rule", {}).get("kind") in ("gapped_pair", "gapped_triple")
        for spec in frozen_specs
    )
    needs_motif = any(
        spec.get("rule", {}).get("kind") == "matrix_profile_motif"
        for spec in frozen_specs
    )
    aggregates = bar_event_aggregates(tape, dataset) if needs_aggregates else None
    streams = (
        build_token_streams(tape, dataset, np.arange(n, dtype=np.int64))
        if needs_streams
        else None
    )
    token_index = {token: idx for idx, token in enumerate(MICRO_TOKEN_DEFS)}
    motif_channels: np.ndarray | None = None
    if needs_motif:
        bubble_raw = dataset.bubble_bps.astype(np.float64)
        delta_bubble = np.zeros_like(bubble_raw)
        if n > 1:
            delta_bubble[1:] = np.diff(bubble_raw)
        motif_channels = np.vstack(
            [
                delta_bubble,
                dataset.column("union_to_parity_bps").astype(np.float64),
                dataset.column("intrabar_ofi_qty_15m").astype(np.float64),
            ]
        )

    bar_epochs = dataset.bar_end_epoch
    bubble = dataset.bubble_bps.astype(np.float64)
    weekend = dataset.crosses_xau_weekend.astype(bool)
    regimes: dict[str, np.ndarray] = {
        "bubble_lt_-25": bubble < -25.0,
        "bubble_gt_+25": bubble > 25.0,
        "xau_weekend_closed": weekend,
    }
    masks: dict[str, np.ndarray] = {}
    selected_patterns: list[MinedPattern] = []
    triggered_last: list[str] = []

    ordered = sorted(
        frozen_specs,
        key=lambda item: (1 if item.get("level") == "COMPOSITE" else 0),
    )
    for spec in ordered:
        pid = str(spec["pattern_id"])
        rule = spec.get("rule", {})
        kind = str(rule.get("kind", ""))
        mask = np.zeros(n, dtype=bool)
        if kind == "feature_threshold":
            values = dataset.column(str(rule["feature"])).astype(np.float64)
            threshold = float(rule["threshold"])
            if rule.get("op") == ">=":
                mask = values >= threshold
            else:
                mask = values <= threshold
        elif kind == "event_surge" and aggregates is not None:
            event_name = str(rule["event"])
            if event_name in aggregates.flags:
                mask = aggregates.flags[event_name] >= float(rule["threshold"])
        elif kind == "gapped_pair" and streams is not None:
            first_code = token_index.get(str(rule["first"]), -1)
            second_code = token_index.get(str(rule["second"]), -1)
            if first_code >= 0 and second_code >= 0:
                matched = _pair_match(
                    streams.occurred[first_code],
                    streams.occurred[second_code],
                    float(rule["min_gap_s"]),
                    float(rule["max_gap_s"]),
                )
                if np.any(matched):
                    mask = _mask_from_bars(n, streams.inform[second_code][matched])
        elif kind == "gapped_triple" and streams is not None:
            c1 = token_index.get(str(rule["first"]), -1)
            c2 = token_index.get(str(rule["second"]), -1)
            c3 = token_index.get(str(rule["third"]), -1)
            if c1 >= 0 and c2 >= 0 and c3 >= 0:
                m12 = _pair_match(
                    streams.occurred[c1],
                    streams.occurred[c2],
                    float(rule["min_gap_s"]),
                    float(rule["max_gap_s"]),
                )
                if np.any(m12):
                    gap2 = rule.get("second_gap_s", [301, 1_800])
                    m23 = _pair_match(
                        streams.occurred[c2][m12],
                        streams.occurred[c3],
                        float(gap2[0]),
                        float(gap2[1]),
                    )
                    if np.any(m23):
                        mask = _mask_from_bars(n, streams.inform[c3][m23])
        elif kind == "matrix_profile_motif" and motif_channels is not None:
            centroid = np.asarray(rule.get("centroid", []), dtype=np.float64)
            m_win = int(rule.get("window", 12))
            radius = float(rule.get("radius", 0.0))
            if centroid.ndim == 2 and centroid.shape[1] == m_win and n >= m_win:
                distances = _window_distances(motif_channels, centroid)
                if distances.size:
                    active = np.flatnonzero(distances <= radius)
                    if active.size:
                        mask[np.minimum(active + m_win - 1, n - 1)] = True
        elif kind == "and":
            parents = rule.get("parents", [])
            if len(parents) == 2:
                p1 = masks.get(str(parents[0].get("pattern_id", "")))
                p2 = masks.get(str(parents[1].get("pattern_id", "")))
                if p1 is not None and p2 is not None:
                    mask = p1 & p2
        elif kind == "followed_by":
            parents = rule.get("parents", [])
            if len(parents) == 2:
                p1 = masks.get(str(parents[0].get("pattern_id", "")))
                p2 = masks.get(str(parents[1].get("pattern_id", "")))
                if p1 is not None and p2 is not None:
                    lagged = lagged_activation(
                        p1,
                        bar_epochs,
                        int(rule.get("min_gap_s", 300)),
                        int(rule.get("max_gap_s", 1_800)),
                    )
                    mask = lagged & p2
        elif kind == "without":
            parents = rule.get("parents", [])
            if len(parents) == 2:
                p1 = masks.get(str(parents[0].get("pattern_id", "")))
                p2 = masks.get(str(parents[1].get("pattern_id", "")))
                if p1 is not None and p2 is not None:
                    mask = p1 & ~p2
        elif kind == "regime_conditioned":
            parents = rule.get("parents", [])
            reg_name = str(rule.get("regime", ""))
            reg_mask = regimes.get(reg_name)
            if parents and reg_mask is not None:
                p1 = masks.get(str(parents[0].get("pattern_id", "")))
                if p1 is not None:
                    mask = p1 & reg_mask
        masks[pid] = mask
        if bool(spec.get("selected", False)):
            lift = float(spec.get("shrunk_lift_bps", 0.0))
            if lift != 0.0:
                selected_patterns.append(
                    MinedPattern(
                        pattern_id=pid,
                        level=str(spec.get("level", "ATOMIC")),
                        family=str(spec.get("family", "atomic")),
                        name=str(spec.get("name", pid)),
                        horizon=str(spec.get("horizon", "")),
                        mask=mask,
                        rule=dict(rule),
                        regime_filter=str(spec.get("regime_filter", "")),
                        description_fa=str(spec.get("description_fa", "")),
                        shrunk_lift_bps=lift,
                    )
                )
            if n > 0 and bool(mask[-1]):
                triggered_last.append(pid)

    return selected_patterns, triggered_last


def evaluate_frozen_patterns(
    dataset: LabBarDataset,
    tape: EventTape,
    frozen_specs: Sequence[dict[str, Any]],
) -> tuple[np.ndarray, list[str]]:
    """Replay frozen pattern rules on ``(dataset, tape)`` with exact training parity."""

    selected_patterns, triggered_last = replay_frozen_pattern_objects(
        dataset, tape, frozen_specs
    )
    matrix = fold_pattern_features(dataset, selected_patterns)
    return matrix, triggered_last


def _pooled_lifecycle(
    p_value: float,
    q_value: float,
    pooled_nonov_n: int,
    consistency: int,
    n_folds: int,
    drift: bool,
    enough_folds: bool,
    fdr_threshold: float,
    min_nonov: int,
) -> str:
    passed = bool(q_value <= fdr_threshold)
    enough = pooled_nonov_n >= int(min_nonov)
    consistent = consistency >= max(1, min(2, n_folds)) if enough_folds else False
    if passed and enough and consistent and not drift:
        return "ACTIVE"
    if drift and (passed or consistency >= 1):
        return "DECAYING"
    return "CANDIDATE"



def run_pattern_discovery_pipeline(
    dataset: LabBarDataset,
    tape: EventTape,
    labels_by_horizon: dict[str, HorizonLabels],
    *,
    horizons: Sequence[str] | None = None,
    n_folds: int = 3,
    embargo_seconds: int = 86_400,
    registry_path: str | Path = "pattern_registry.sqlite3",
    min_support: int = 30,
    min_weeks: int = 3,
    min_t_stat: float = 2.0,
    fdr_threshold: float = 0.05,
    min_nonov: int = 15,
    stumpy_backend: str = "auto",
    motif_window: int = 12,
    max_motifs: int = 12,
    max_level1: int = 30,
    max_candidates: int = 400,
    max_occurrences_per_pattern: int = 120,
    write_registry: bool = True,
) -> PatternDiscoveryResult:
    """Five-stage discovery + validation for every horizon and fold.

    Stage 1 fits the fold's control baseline; stage 2 screens candidates on the
    fold's train bars only; stage 3 activates them causally on ``eval_idx``;
    stage 4 pools non-overlapping OOS occurrences and applies Benjamini-Hochberg
    FDR across all tested patterns of the horizon; stage 5 runs ``river`` ADWIN
    over the chronological hit sequence and persists the registry.
    """

    horizon_names = list(horizons or labels_by_horizon.keys())
    bar_epochs = dataset.bar_end_epoch
    weeks = iso_weeks(bar_epochs)
    aggregates = bar_event_aggregates(tape, dataset)
    streams_all = build_token_streams(
        tape, dataset, np.arange(dataset.n_bars, dtype=np.int64)
    )
    result = PatternDiscoveryResult(
        feature_names=PATTERN_FEATURE_NAMES,
        fold_features={},
        patterns={},
        validation_rows=[],
        live_states=[],
        registry_path=str(registry_path),
        fold_counts={},
        backends={},
    )
    registry = PatternRegistry(registry_path) if write_registry else None
    if registry is not None:
        registry.connect()


    for horizon in horizon_names:
        labels = labels_by_horizon[horizon]
        target = np.asarray(labels.target_change_bps, dtype=np.float64)
        folds = purged_expanding_walk_forward_folds(
            bar_epochs,
            labels.maturity_epoch,
            n_folds=n_folds,
            embargo_seconds=embargo_seconds,
        )
        result.fold_counts[horizon] = len(folds)
        result.fold_features[horizon] = {}
        result.patterns[horizon] = []
        if not folds:
            continue
        pooled: dict[str, dict[str, Any]] = {}
        fold_records: list[dict[str, Any]] = []
        origin_patterns: dict[str, MinedPattern] = {}
        lineage: dict[str, list[dict[str, Any]]] = {}
        carried_motifs: dict[str, MinedPattern] = {}
        for fold in folds:
            control = fit_control_baseline(dataset, labels, fold.train_idx)
            excess = target - control
            candidates = mine_atomic_events(
                dataset, fold.train_idx, horizon, aggregates=aggregates
            )
            candidates += mine_gapped_sequences(
                tape,
                dataset,
                fold.train_idx,
                horizon,
                min_support=min_support,
                min_weeks=min_weeks,
                streams=streams_all.for_train(fold.train_idx),
                weeks=weeks,
            )
            motifs = mine_stumpy_motifs(
                dataset,
                fold.train_idx,
                horizon,
                m=motif_window,
                max_motifs=max_motifs,
                backend=stumpy_backend,
            )
            existing_motif_ids = {pattern.pattern_id for pattern in motifs}
            for prior_id, prior in carried_motifs.items():
                if prior_id not in existing_motif_ids:
                    motifs.append(
                        MinedPattern(
                            pattern_id=prior.pattern_id,
                            level=prior.level,
                            family=prior.family,
                            name=prior.name,
                            horizon=prior.horizon,
                            mask=prior.mask,
                            rule=dict(prior.rule),
                            regime_filter=prior.regime_filter,
                            description_fa=prior.description_fa,
                        )
                    )
            for pattern in motifs:
                carried_motifs.setdefault(pattern.pattern_id, pattern)
            candidates += motifs
            score_candidates(candidates, excess, fold.train_idx, weeks)
            level1 = [
                pattern
                for pattern in candidates
                if pattern.selectable(
                    min_support=min_support,
                    min_weeks=min_weeks,
                    min_t_stat=min_t_stat,
                )
            ]
            level1.sort(key=lambda pattern: -abs(pattern.train_t_stat))
            composites = mine_composite_patterns(
                dataset,
                horizon,
                level1,
                max_level1=max_level1,
                max_candidates=max_candidates,
            )
            score_candidates(composites, excess, fold.train_idx, weeks)
            candidates += composites
            if motifs:
                result.backends.setdefault(
                    horizon, str(motifs[0].rule.get("profile_backend", "numpy"))
                )
            for pattern in candidates:
                pattern.fold_index = fold.fold_index
            selected = [
                pattern
                for pattern in candidates
                if pattern.selectable(
                    min_support=min_support,
                    min_weeks=min_weeks,
                    min_t_stat=min_t_stat,
                )
            ]
            result.fold_features[horizon][fold.fold_index] = fold_pattern_features(
                dataset, selected
            )
            result.patterns[horizon].extend(candidates)
            occurrence_rows: list[tuple[Any, ...]] = []

            for pattern in candidates:
                origin_patterns.setdefault(pattern.pattern_id, pattern)
                parents = pattern.rule.get("parents")
                if parents:
                    lineage.setdefault(pattern.pattern_id, list(parents))
                if pattern.train_support <= 0:
                    continue
                stats = _evaluate_pattern_oos(
                    pattern,
                    dataset=dataset,
                    labels=labels,
                    excess=excess,
                    eval_idx=fold.eval_idx,
                )
                fold_records.append(
                    {
                        "pattern_id": pattern.pattern_id,
                        "horizon": horizon,
                        "fold_index": fold.fold_index,
                        "train_n": int(pattern.train_support),
                        "oos_n": int(stats["oos_n"]),
                        "oos_nonov_n": int(stats["oos_nonov_n"]),
                        "train_excess_mean_bps": float(
                            pattern.train_excess_mean_bps
                        ),
                        "oos_excess_mean_bps": float(stats["oos_excess_mean_bps"]),
                        "oos_nonov_excess_mean_bps": float(
                            stats["oos_nonov_excess_mean_bps"]
                        ),
                        "oos_hit_rate": float(stats["oos_hit_rate"]),
                        "p_value": float(stats["p_value"]),
                        "q_value_fdr": float("nan"),
                        "adwin_drift_detected": 0,
                    }
                )
                selected_now = pattern.selectable(
                    min_support=min_support,
                    min_weeks=min_weeks,
                    min_t_stat=min_t_stat,
                )
                bucket = pooled.setdefault(
                    pattern.pattern_id,
                    {
                        "values": [],
                        "hits": [],
                        "epochs": [],
                        "folds": [],
                        "nonov": 0,
                        "direction": pattern.direction,
                        "train_ok": False,
                    },
                )
                nonov_rows = stats["nonov_rows"]
                if nonov_rows.size:
                    values = excess[nonov_rows]
                    bucket["values"].append(values)
                    bucket["hits"].append(
                        (np.sign(values) == pattern.direction).astype(np.float64)
                    )
                    bucket["epochs"].append(bar_epochs[nonov_rows])
                    bucket["nonov"] += int(nonov_rows.size)
                bucket["folds"].append(
                    {
                        "fold_index": fold.fold_index,
                        "nonov_n": int(stats["oos_nonov_n"]),
                        "nonov_mean": float(stats["oos_nonov_excess_mean_bps"]),
                        "train_t": float(pattern.train_t_stat),
                        "selected": bool(selected_now),
                    }
                )
                bucket["train_ok"] = bool(bucket["train_ok"] or selected_now)
                if selected_now and nonov_rows.size >= 5 and registry is not None:
                    for row in nonov_rows[:max_occurrences_per_pattern].tolist():
                        occurrence_rows.append(
                            (
                                pattern.pattern_id,
                                horizon,
                                int(bar_epochs[row]),
                                int(fold.fold_index),
                                "eval",
                                float(dataset.bubble_bps[row]),
                                float(target[row]),
                                float(control[row]),
                                float(excess[row]),
                                int(bool(labels.crosses_overnight[row])),
                            )
                        )
            if registry is not None:
                registry.write_occurrences(occurrence_rows)
                registry.commit()

        pattern_ids = list(pooled)
        pooled_p: list[float] = []
        for pattern_id in pattern_ids:
            bucket = pooled[pattern_id]
            values = (
                np.concatenate(bucket["values"])
                if bucket["values"]
                else np.empty(0, dtype=np.float64)
            )
            pooled_p.append(t_test_p_value(values))
        q_values = benjamini_hochberg(pooled_p)
        q_by_pattern = dict(zip(pattern_ids, q_values))
        for record in fold_records:
            record["q_value_fdr"] = float(
                q_by_pattern.get(record["pattern_id"], float("nan"))
            )
            if registry is not None:
                registry.write_validation(record)
            result.validation_rows.append(record)

        for position, pattern_id in enumerate(pattern_ids):
            bucket = pooled[pattern_id]
            pattern = origin_patterns[pattern_id]
            values = (
                np.concatenate(bucket["values"])
                if bucket["values"]
                else np.empty(0, dtype=np.float64)
            )
            hits = (
                np.concatenate(bucket["hits"])
                if bucket["hits"]
                else np.empty(0, dtype=np.float64)
            )
            epochs = (
                np.concatenate(bucket["epochs"])
                if bucket["epochs"]
                else np.empty(0, dtype=np.int64)
            )
            if epochs.size:
                order = np.argsort(epochs)
                hits = hits[order]
                epochs = epochs[order]
            drift, ewma = adwin_drift(hits)
            consistency = 0
            folds_validated = 0
            for fold_stat in bucket["folds"]:
                if fold_stat["nonov_n"] < 3:
                    continue
                if np.sign(fold_stat["nonov_mean"]) == pattern.direction:
                    consistency += 1
                    if fold_stat["selected"]:
                        folds_validated += 1
            state = _pooled_lifecycle(
                p_value=float(pooled_p[position]),
                q_value=float(q_by_pattern[pattern_id]),
                pooled_nonov_n=int(bucket["nonov"]),
                consistency=consistency,
                n_folds=len(folds),
                drift=drift,
                enough_folds=len(folds) >= 2,
                fdr_threshold=fdr_threshold,
                min_nonov=min_nonov,
            )
            live_row = {
                "pattern_id": pattern_id,
                "horizon": horizon,
                "updated_epoch": int(bar_epochs[-1]),
                "partial_progress": float(
                    np.mean(pattern.mask[-12:].astype(np.float64))
                ),
                "trigger_state": "TRIGGERED" if bool(pattern.mask[-1]) else "IDLE",
                "last_trigger_epoch": int(bar_epochs[np.flatnonzero(pattern.mask)[-1]])
                if np.any(pattern.mask)
                else -1,
                "rolling_ewma_hit_rate": float(ewma),
                "lifecycle_state": state,
            }
            result.live_states.append(live_row)
            if registry is None:
                continue
            registry.write_definition(
                pattern,
                lifecycle_state=state,
                first_fold_discovered=int(pattern.fold_index),
                folds_validated=int(folds_validated),
            )
            registry.write_live_state(live_row)
            for parent in lineage.get(pattern_id, []):
                registry.write_lineage(
                    pattern_id,
                    str(parent.get("pattern_id")),
                    str(pattern.rule.get("kind", "composite")),
                    int(pattern.rule.get("min_gap_s", 0)),
                    int(pattern.rule.get("max_gap_s", 0)),
                    str(parent.get("role", "trigger")),
                )
        if registry is not None:
            registry.commit()

    if registry is not None:
        registry.commit()
        registry.close()
    return result

