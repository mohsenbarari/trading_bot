"""Deterministic, point-in-time coin ranges from canonical Market Store facts.

This is a conservative structural engine, not an LLM.  It estimates low-date
coins from melted gold and transfers a same-commodity coin anchor through the
observed underlying move.  All inputs retain source/form/settlement boundaries;
no USDT→Herat substitution or hidden Rial/Toman conversion is permitted.
"""

from __future__ import annotations

from dataclasses import dataclass, asdict, replace
from datetime import datetime, time, timedelta, timezone
import json
import math
import sqlite3
from statistics import median
from typing import Any, Iterable, Mapping
from zoneinfo import ZoneInfo

from .market_contracts import normalize_utc
from .market_regime import detect_canonical_market_regime, product_market_regime
from .price_magnitude_policy import RIAL_PER_TOMAN, TRUE_IRT_MESGHAL_FLOOR
from .private_gold import filter_comparable_private_gold_physical_rows


COIN_RATE_ENGINE_VERSION = "coin-rate-engine-v10"
SUPPORTED_COIN_RATE_ENGINE_VERSIONS = frozenset(
    {"coin-rate-engine-v8", "coin-rate-engine-v9", COIN_RATE_ENGINE_VERSION}
)
PROJECT_TOMAN_PER_UNIT = 1_000.0  # 1 project unit = 1,000 toman
_MESGHAL_TOMAN_MIN = 30_000_000.0
_MESGHAL_TOMAN_MAX = 200_000_000.0
_TEHRAN = ZoneInfo("Asia/Tehran")
_AFTER_CLOSE_HOLD_START_LOCAL = time(22, 0)
_AFTER_CLOSE_HOLD_END_LOCAL = time(23, 0)
_AFTER_CLOSE_HOLD_SUFFIX = "_AFTER_CLOSE_HOLD"


def _canonical_mesghal_toman(price_num: float) -> float | None:
    """Normalize mesghal toman; convert residual true-rial leftovers once."""

    if price_num <= 0 or not math.isfinite(price_num):
        return None
    value = float(price_num)
    if value >= float(TRUE_IRT_MESGHAL_FLOOR):
        # Residual rows still stored as rial under the old contract.
        value /= float(RIAL_PER_TOMAN)
    if not _MESGHAL_TOMAN_MIN <= value <= _MESGHAL_TOMAN_MAX:
        return None
    return value


COIN_SPECS: dict[str, tuple[float, bool]] = {
    "IMAM": (2.253, False),
    "BAHAR": (2.253, True),
    "HALF_BAHAR": (2.253 / 2.0, False),
    "QUARTER_BAHAR": (2.253 / 4.0, False),
    "HALF_LOW_DATE": (2.253 / 2.0, True),
    "QUARTER_LOW_DATE": (2.253 / 4.0, True),
    "ONE_GRAM": (2.253 / 8.130, False),
}
_SETTLEMENTS = ("CASH", "TOMORROW")
EXTENDED_SETTLEMENTS = ("CASH", "TOMORROW", "DAY_AFTER_TOMORROW")
_MAX_ANCHOR_AGE_SECONDS = 7 * 86_400
_MAX_LOW_DATE_ANCHOR_AGE_SECONDS = 2 * 60 * 60
_PRIVATE_PAPER_MINUTE_MAX_AGE_SECONDS = 300
# A confirmed trade is stronger than an offer only while both describe the
# same recent market neighbourhood.  Without this bound, any trade in the
# seven-day retention window masks a much newer offer and transfers an obsolete
# premium into today's book.
_TRADE_PREFERENCE_MAX_LAG_SECONDS = 5 * 60
_HERAT_CORRECTION_WEIGHT = {"CASH": 0.12, "TOMORROW": 0.12, "DAY_AFTER_TOMORROW": 0.12}
_HERAT_BASIS_MAX_ABS = 0.015
_CLUSTER_CONSENSUS_WINDOW_SECONDS = 30 * 60
_CLUSTER_EXTENDED_WINDOW_SECONDS = 2 * 60 * 60
_OFFER_OUTLIER_MAX_DEVIATION = 0.025
_EXTENDED_OFFER_OUTLIER_MAX_DEVIATION = 0.035
_TRADE_OUTLIER_MAX_DEVIATION = 0.045
_TIGHT_OFFER_CONSENSUS_WINDOW_SECONDS = 5 * 60
_TIGHT_OFFER_CONSENSUS_MIN_INLIERS = 5
_TIGHT_OFFER_CONSENSUS_INLIER_REL = 0.012
_TIGHT_OFFER_CONSENSUS_TRADE_MAX_DEVIATION = 0.025
_ACTIVE_BOOK_HALF_LIFE_SECONDS = 150.0
_RECENT_TRADE_HALF_LIFE_SECONDS = 120.0
_ONE_SIDED_HALF_SPREAD_REL = 0.0007
_ONE_SIDED_HALF_SPREAD_REL_BY_BOOK: dict[tuple[str, str], float] = {
    ("IMAM", "TOMORROW"): 0.0005,
    ("IMAM", "DAY_AFTER_TOMORROW"): 0.0012,
    ("IMAM", "CASH"): 0.0007,
    ("BAHAR", "TOMORROW"): 0.0007,
    ("BAHAR", "DAY_AFTER_TOMORROW"): 0.0012,
    ("BAHAR", "CASH"): 0.0009,
    ("HALF_BAHAR", "TOMORROW"): 0.0007,
    ("HALF_BAHAR", "DAY_AFTER_TOMORROW"): 0.0012,
    ("HALF_BAHAR", "CASH"): 0.0009,
    ("QUARTER_BAHAR", "TOMORROW"): 0.0008,
    ("QUARTER_BAHAR", "DAY_AFTER_TOMORROW"): 0.0014,
    ("QUARTER_BAHAR", "CASH"): 0.0010,
    ("HALF_LOW_DATE", "TOMORROW"): 0.0007,
    ("HALF_LOW_DATE", "DAY_AFTER_TOMORROW"): 0.0012,
    ("HALF_LOW_DATE", "CASH"): 0.0009,
    ("QUARTER_LOW_DATE", "TOMORROW"): 0.0007,
    ("QUARTER_LOW_DATE", "DAY_AFTER_TOMORROW"): 0.0012,
    ("QUARTER_LOW_DATE", "CASH"): 0.0009,
    ("ONE_GRAM", "TOMORROW"): 0.0140,
    ("ONE_GRAM", "DAY_AFTER_TOMORROW"): 0.0160,
    ("ONE_GRAM", "CASH"): 0.0160,
}
_CROSS_COIN_BETA: dict[str, float] = {
    "BAHAR": 0.20,
    "HALF_BAHAR": 0.45,
    "QUARTER_BAHAR": 0.50,
    "ONE_GRAM": 0.65,
}
_CROSS_COIN_MAX_REL_ADJUSTMENT = 0.015
_COIN_BASE_TOLERANCE: dict[str, float] = {
    "IMAM": 0.0026,
    "BAHAR": 0.0038,
    "HALF_BAHAR": 0.0044,
    "QUARTER_BAHAR": 0.0058,
    "HALF_LOW_DATE": 0.0060,
    "QUARTER_LOW_DATE": 0.0075,
    "ONE_GRAM": 0.0350,
}
_LOW_SEVERITY_MAX_SCORE = 30
_LOW_SEVERITY_WEIGHT_SCALE = 0.50
_CROSS_SETTLEMENT_MIN_STALE_SECONDS = 900.0
_SAME_DENOMINATION_NON_OVERLAP_PAIRS: tuple[tuple[str, str], ...] = (
    ("IMAM", "BAHAR"),
    ("HALF_BAHAR", "HALF_LOW_DATE"),
    ("QUARTER_BAHAR", "QUARTER_LOW_DATE"),
)


@dataclass(frozen=True, slots=True)
class MeltedPoint:
    value_project: float | None
    age_seconds: float | None
    spread_relative: float
    source_kind: str | None
    fallback: bool


@dataclass(frozen=True, slots=True)
class HeratPoint:
    """A source-separated Herat point used only as an anchor bridge."""

    value_toman: float | None
    age_seconds: float | None
    spread_relative: float
    source_kind: str | None
    fallback: bool


@dataclass(frozen=True, slots=True)
class CoinRateEstimate:
    commodity_code: str
    settlement_term: str
    status: str
    estimated_project_price: int | None
    lower_project_price: int | None
    upper_project_price: int | None
    confidence: str
    method: str
    underlying_source: str | None
    # Age of the newest underlying melted-gold observation at the instant the
    # estimate was built.  Snapshot freshness alone is not sufficient: a
    # freshly rebuilt artifact can still be based on an old market input.
    underlying_age_seconds: float | None
    anchor_age_seconds: float | None
    market_regime: str
    reason: str | None = None
    herat_source: str | None = None
    herat_basis_relative: float | None = None
    news_ctx_applied: bool = False
    news_ctx_flags: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        payload = asdict(self)
        payload["news_ctx_flags"] = list(self.news_ctx_flags)
        return payload


def _utc(value: datetime | str, *, name: str) -> datetime:
    normalized = normalize_utc(value, field_name=name)
    return datetime.fromisoformat(normalized.replace("Z", "+00:00"))


def _iso(value: datetime) -> str:
    return value.astimezone(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _after_close_hold_applies(
    *,
    as_of: datetime,
    latest_at: datetime,
    normal_maximum_age: int,
) -> bool:
    """Carry only a quote that was still fresh at the 22:00 Tehran close.

    This is a narrow, temporary continuity rule for the product's new
    22:00-23:00 session.  It does not manufacture a market observation, does
    not cross a Tehran calendar day, and becomes unavailable at 23:00 sharp.
    """

    as_of_local = as_of.astimezone(_TEHRAN)
    if not (
        _AFTER_CLOSE_HOLD_START_LOCAL
        <= as_of_local.timetz().replace(tzinfo=None)
        < _AFTER_CLOSE_HOLD_END_LOCAL
    ):
        return False
    latest_local = latest_at.astimezone(_TEHRAN)
    if latest_local.date() != as_of_local.date():
        return False
    close_local = datetime.combine(
        as_of_local.date(),
        _AFTER_CLOSE_HOLD_START_LOCAL,
        tzinfo=_TEHRAN,
    )
    age_at_close = (close_local - latest_local).total_seconds()
    return 0.0 <= age_at_close <= float(normal_maximum_age)


def _after_close_source(source_kind: str, *, held: bool) -> str:
    return source_kind + _AFTER_CLOSE_HOLD_SUFFIX if held else source_kind


def _source_without_after_close_hold(source_kind: str | None) -> str | None:
    if source_kind and source_kind.endswith(_AFTER_CLOSE_HOLD_SUFFIX):
        return source_kind[: -len(_AFTER_CLOSE_HOLD_SUFFIX)]
    return source_kind


def _rows(
    connection: sqlite3.Connection,
    *,
    as_of: datetime,
    instrument: str,
    settlement_terms: Iterable[str],
    trade_forms: Iterable[str],
    price_unit: str,
    event_types: Iterable[str] = ("OFFER", "TRADE", "QUOTE", "REFERENCE"),
    source_codes: Iterable[str] | None = None,
    earliest_event_utc: datetime | None = None,
    include_comparable_conditional: bool = False,
    conditional_only: bool = False,
    knowledge_as_of: datetime | None = None,
    limit: int = 250,
) -> list[sqlite3.Row]:
    settlements = tuple(settlement_terms)
    forms = tuple(trade_forms)
    kinds = tuple(event_types)
    sources = tuple(source_codes or ())
    source_clause = (
        f"AND source_code IN ({','.join('?' for _ in sources)})" if sources else ""
    )
    earliest_clause = "AND event_time_utc >= ?" if earliest_event_utc else ""
    if conditional_only:
        conditional_clause = "AND is_conditional = 1"
    elif include_comparable_conditional:
        conditional_clause = ""
    else:
        conditional_clause = "AND is_conditional = 0"
    rows = list(
        connection.execute(
            f"""
            SELECT id, event_time_utc, available_at_utc, price_num, event_type,
                   side, quantity_num, source_code, is_conditional, attributes_json
            FROM market_observations
            WHERE instrument = ?
              AND settlement_term IN ({','.join('?' for _ in settlements)})
              AND trade_form IN ({','.join('?' for _ in forms)})
              AND event_type IN ({','.join('?' for _ in kinds)})
              {source_clause}
              AND quality_state = 'ELIGIBLE'
              {conditional_clause}
              AND price_unit = ?
              AND event_time_utc <= ?
              AND available_at_utc <= ?
              AND (CASE WHEN instr(inserted_at_utc, '.')=0
                        THEN replace(inserted_at_utc, 'Z', '.000000Z')
                        ELSE inserted_at_utc END) <= ?
              {earliest_clause}
            ORDER BY event_time_utc DESC, id DESC
            LIMIT ?
            """,
            (
                instrument,
                *settlements,
                *forms,
                *kinds,
                *sources,
                price_unit,
                _iso(as_of),
                _iso(as_of),
                _iso(knowledge_as_of or as_of).replace("Z", ".000000Z"),
                *((_iso(earliest_event_utc),) if earliest_event_utc else ()),
                limit,
            ),
        ).fetchall()
    )
    return (
        filter_comparable_private_gold_physical_rows(rows)
        if include_comparable_conditional and not conditional_only
        else rows
    )


def _is_low_severity_conditional_row(row: sqlite3.Row) -> bool:
    """Return True only when explicit condition severity metadata is <= 30."""

    if not bool(row["is_conditional"]):
        return True
    try:
        raw_attributes = row["attributes_json"]
    except (IndexError, KeyError):
        raw_attributes = None
    if not raw_attributes:
        return False
    try:
        attrs = json.loads(str(raw_attributes))
    except (TypeError, ValueError):
        return False
    if not isinstance(attrs, dict):
        return False
    reasons_raw = attrs.get("quality_reason_codes") or ()
    reasons = {str(item).upper() for item in reasons_raw} if isinstance(reasons_raw, (list, tuple)) else set()
    if "CONDITION_SEVERITY_MEDIUM" in reasons or "CONDITION_SEVERITY_HIGH" in reasons:
        return False
    score_raw = attrs.get("condition_severity_score")
    if isinstance(score_raw, (int, float)) and not isinstance(score_raw, bool):
        return 0 < int(score_raw) <= _LOW_SEVERITY_MAX_SCORE
    return "CONDITION_SEVERITY_LOW" in reasons


def _robust_project_point(rows: list[sqlite3.Row], *, as_of: datetime, source_kind: str, fallback: bool, maximum_age: int) -> MeltedPoint:
    if not rows:
        return MeltedPoint(None, None, 0.0, None, fallback)
    latest_at = _utc(str(rows[0]["event_time_utc"]), name="rate_event_time_utc")
    age = max(0.0, (as_of - latest_at).total_seconds())
    held_after_close = age > maximum_age and _after_close_hold_applies(
        as_of=as_of,
        latest_at=latest_at,
        normal_maximum_age=maximum_age,
    )
    effective_source = _after_close_source(source_kind, held=held_after_close)
    if age > maximum_age and not held_after_close:
        return MeltedPoint(None, age, 0.0, source_kind, fallback)
    window: list[float] = []
    for row in rows:
        if (_utc(str(row["event_time_utc"]), name="rate_event_time_utc") - latest_at).total_seconds() < -60:
            continue
        canonical = _canonical_mesghal_toman(float(row["price_num"]))
        if canonical is None:
            continue
        window.append(canonical / PROJECT_TOMAN_PER_UNIT)
    if not window:
        return MeltedPoint(None, age, 0.0, effective_source, fallback)
    center = float(median(window))
    accepted = [value for value in window if abs(value - center) / center <= 0.025]
    if not accepted:
        return MeltedPoint(None, age, 0.0, effective_source, fallback)
    spread = (max(accepted) - min(accepted)) / center if len(accepted) > 1 else 0.0
    return MeltedPoint(float(median(accepted)), age, spread, effective_source, fallback)


def _melted_point(
    connection: sqlite3.Connection,
    *,
    as_of: datetime,
    settlement: str,
    knowledge_as_of: datetime | None = None,
    preferred_source_kind: str | None = None,
) -> MeltedPoint:
    if settlement == "CASH":
        policies = (
            ("MELTED_GOLD_PRIVATE", ("TODAY",), ("PHYSICAL",), "PRIVATE_PHYSICAL_TODAY", False, 900),
            ("MELTED_GOLD_PRIVATE", ("TODAY",), ("PAPER_NORMAL",), "PRIVATE_PAPER_TODAY", True, 180),
            ("MELTED_GOLD_FLOW", ("TODAY",), ("PAPER_NORMAL",), "PUBLIC_PAPER_TODAY", True, 180),
            # After bank hours the cash book can go quiet while the tomorrow
            # paper market remains active.  Treat the latter as an explicit,
            # low-confidence *cash bridge*, not as a physical quote.  A
            # same-settlement cash coin anchor carries the cash/paper basis;
            # this preserves a useful range instead of abstaining until the
            # next physical offer arrives.
            ("MELTED_GOLD_PRIVATE", ("TOMORROW",), ("PAPER_NORMAL",), "PRIVATE_PAPER_TOMORROW_CASH_BRIDGE", True, 180),
            ("MELTED_GOLD_FLOW", ("TOMORROW",), ("PAPER_NORMAL",), "PUBLIC_PAPER_TOMORROW_CASH_BRIDGE", True, 180),
            # The aggregate public feed can remain live after the explicitly
            # settled flow/private books go quiet.  Its unqualified paper
            # quote is useful for preview and commodity confirmation, but it
            # must never become hard price authority.  Keep it last and mark
            # it as a fallback so every derived rate is LOW_PAPER_FALLBACK.
            ("MELTED_GOLD_AGGREGATE", ("UNKNOWN",), ("PAPER_NORMAL",), "PUBLIC_PAPER_UNSPECIFIED_CASH_BRIDGE", True, 180),
        )
    elif settlement == "DAY_AFTER_TOMORROW":
        preferred_base_dat = _source_without_after_close_hold(preferred_source_kind)
        if preferred_base_dat in (None, "PRIVATE_PHYSICAL_DAY_AFTER_TOMORROW", "PUBLIC_PHYSICAL_DAY_AFTER_TOMORROW"):
            private_dat_trades = _rows(
                connection,
                as_of=as_of,
                instrument="MELTED_GOLD_PRIVATE",
                settlement_terms=("DAY_AFTER_TOMORROW",),
                trade_forms=("PHYSICAL",),
                price_unit="TOMAN_PER_MESGHAL_750",
                event_types=("TRADE",),
                source_codes=("PRIVATE_GOLD_CHANNEL",),
                earliest_event_utc=as_of - timedelta(seconds=_TRADE_PREFERENCE_MAX_LAG_SECONDS + 3600),
                include_comparable_conditional=False,
                knowledge_as_of=knowledge_as_of,
                limit=16,
            )
            native_trade_pt = _robust_project_point(
                private_dat_trades,
                as_of=as_of,
                source_kind="PRIVATE_PHYSICAL_DAY_AFTER_TOMORROW",
                fallback=False,
                maximum_age=_TRADE_PREFERENCE_MAX_LAG_SECONDS,
            )
            if native_trade_pt.value_project is not None:
                return native_trade_pt
            private_dat_offers = _rows(
                connection,
                as_of=as_of,
                instrument="MELTED_GOLD_PRIVATE",
                settlement_terms=("DAY_AFTER_TOMORROW",),
                trade_forms=("PHYSICAL",),
                price_unit="TOMAN_PER_MESGHAL_750",
                earliest_event_utc=as_of - timedelta(seconds=900 + 3660),
                include_comparable_conditional=True,
                knowledge_as_of=knowledge_as_of,
                limit=80,
            )
            native_offer_pt = _robust_project_point(
                private_dat_offers,
                as_of=as_of,
                source_kind="PRIVATE_PHYSICAL_DAY_AFTER_TOMORROW",
                fallback=False,
                maximum_age=900,
            )
            if native_offer_pt.value_project is not None:
                return native_offer_pt
            public_dat_rows = _rows(
                connection,
                as_of=as_of,
                instrument="MELTED_GOLD_FLOW",
                settlement_terms=("DAY_AFTER_TOMORROW",),
                trade_forms=("PHYSICAL",),
                price_unit="TOMAN_PER_MESGHAL_750",
                source_codes=("MELTED_FLOW",),
                earliest_event_utc=as_of - timedelta(seconds=900 + 3660),
                include_comparable_conditional=False,
                knowledge_as_of=knowledge_as_of,
                limit=80,
            )
            public_dat_pt = _robust_project_point(
                public_dat_rows,
                as_of=as_of,
                source_kind="PUBLIC_PHYSICAL_DAY_AFTER_TOMORROW",
                fallback=False,
                maximum_age=900,
            )
            if public_dat_pt.value_project is not None:
                return public_dat_pt
        policies = (
            ("MELTED_GOLD_PRIVATE", ("TOMORROW",), ("PHYSICAL",), "PRIVATE_PHYSICAL_TOMORROW_DAY_AFTER_BRIDGE", True, 900),
            ("MELTED_GOLD_PRIVATE", ("TOMORROW",), ("PAPER_NORMAL",), "PRIVATE_PAPER_TOMORROW_DAY_AFTER_BRIDGE", True, 180),
            ("MELTED_GOLD_FLOW", ("TOMORROW",), ("PAPER_NORMAL",), "PUBLIC_PAPER_TOMORROW_DAY_AFTER_BRIDGE", True, 180),
            ("MELTED_GOLD_AGGREGATE", ("UNKNOWN",), ("PAPER_NORMAL",), "PUBLIC_PAPER_UNSPECIFIED_DAY_AFTER_BRIDGE", True, 180),
        )
    else:
        policies = (
            ("MELTED_GOLD_PRIVATE", ("TOMORROW",), ("PHYSICAL",), "PRIVATE_PHYSICAL_TOMORROW", False, 900),
            ("MELTED_GOLD_PRIVATE", ("TOMORROW",), ("PAPER_NORMAL",), "PRIVATE_PAPER_TOMORROW", True, 180),
            ("MELTED_GOLD_FLOW", ("TOMORROW",), ("PAPER_NORMAL",), "PUBLIC_PAPER_TOMORROW", True, 180),
            ("MELTED_GOLD_AGGREGATE", ("UNKNOWN",), ("PAPER_NORMAL",), "PUBLIC_PAPER_UNSPECIFIED_TOMORROW_BRIDGE", True, 180),
        )

    preferred_base = _source_without_after_close_hold(preferred_source_kind)
    ordered_policies = policies
    if preferred_base is not None:
        matched = [p for p in policies if p[3] == preferred_base]
        if matched:
            ordered_policies = tuple(matched) + tuple(p for p in policies if p[3] != preferred_base)

    # The private channel's closed normal-paper minute is already weighted by
    # verified trade/offer evidence. A single physical bid must not override
    # it just because that bid was the newest message. Keep genuine physical
    # trades authoritative while this minute reference is fresh; otherwise
    # use the minute itself, without mixing it with its constituent raw rows.
    paper_policies = [p for p in ordered_policies if p[0] == "MELTED_GOLD_PRIVATE" and p[2] == ("PAPER_NORMAL",)]
    for instrument, terms, forms, label, fallback, _maximum_age in paper_policies:
        minute_rows = _rows(
            connection, as_of=as_of, instrument=instrument,
            settlement_terms=terms, trade_forms=forms,
            price_unit="TOMAN_PER_MESGHAL_750", event_types=("QUOTE",),
            source_codes=("PRIVATE_GOLD_PAPER_MINUTE",),
            earliest_event_utc=as_of - timedelta(seconds=_PRIVATE_PAPER_MINUTE_MAX_AGE_SECONDS + 3660),
            knowledge_as_of=knowledge_as_of,
            limit=5,
        )
        paper_is_fallback = fallback and label not in {
            "PRIVATE_PAPER_TOMORROW",
            "PRIVATE_PAPER_TODAY",
        }
        paper = _robust_project_point(
            minute_rows[:1], as_of=as_of, source_kind=label,
            fallback=paper_is_fallback, maximum_age=_PRIVATE_PAPER_MINUTE_MAX_AGE_SECONDS,
        )
        if paper.value_project is None:
            continue
        if paper.source_kind and paper.source_kind.endswith(_AFTER_CLOSE_HOLD_SUFFIX):
            paper = MeltedPoint(
                paper.value_project,
                paper.age_seconds,
                paper.spread_relative,
                paper.source_kind,
                True,
            )
        if preferred_base is None or preferred_base == policies[0][3]:
            physical_policy = policies[0]
            physical_trades = _rows(
                connection, as_of=as_of, instrument=physical_policy[0],
                settlement_terms=physical_policy[1], trade_forms=physical_policy[2],
                price_unit="TOMAN_PER_MESGHAL_750",
                event_types=("TRADE",),
                source_codes=("PRIVATE_GOLD_CHANNEL",),
                earliest_event_utc=as_of - timedelta(seconds=_TRADE_PREFERENCE_MAX_LAG_SECONDS + 3600),
                include_comparable_conditional=False,
                knowledge_as_of=knowledge_as_of,
                limit=16,
            )
            physical = _robust_project_point(
                physical_trades,
                as_of=as_of, source_kind=physical_policy[3],
                fallback=False, maximum_age=_TRADE_PREFERENCE_MAX_LAG_SECONDS,
            )
            if physical.value_project is not None:
                return physical
        return paper

    # When no PRIVATE_GOLD_PAPER_MINUTE is available, prefer PRIVATE PAPER_NORMAL
    # raw offers ahead of thin/noisy PHYSICAL offers unless the caller matched
    # the primary PHYSICAL source family.
    fallback_policies = ordered_policies
    if preferred_base is None:
        fallback_policies = tuple(
            [p for p in ordered_policies if p[0] == "MELTED_GOLD_PRIVATE" and p[2] == ("PAPER_NORMAL",)]
            + [p for p in ordered_policies if not (p[0] == "MELTED_GOLD_PRIVATE" and p[2] == ("PAPER_NORMAL",))]
        )

    # UNKNOWN settlement from the aggregate physical feed remains observable,
    # but cannot establish a cash basis. Only explicit settled books or the
    # labelled paper bridges above can drive coin estimates.
    for instrument, terms, forms, label, fallback, maximum_age in fallback_policies:
        point = _robust_project_point(
            _rows(
                connection,
                as_of=as_of,
                instrument=instrument,
                settlement_terms=terms,
                trade_forms=forms,
                price_unit="TOMAN_PER_MESGHAL_750",
                earliest_event_utc=as_of - timedelta(seconds=maximum_age + 3660),
                include_comparable_conditional=(
                    instrument == "MELTED_GOLD_PRIVATE" and "PHYSICAL" in forms
                ),
                knowledge_as_of=knowledge_as_of,
                limit=80,
            ),
            as_of=as_of,
            source_kind=label,
            fallback=fallback,
            maximum_age=maximum_age,
        )
        if point.value_project is not None:
            return point
    return MeltedPoint(None, None, 0.0, None, False)


def _robust_herat_point(
    rows: list[sqlite3.Row],
    *,
    as_of: datetime,
    source_kind: str,
    fallback: bool,
    maximum_age: int,
) -> HeratPoint:
    if not rows:
        return HeratPoint(None, None, 0.0, None, fallback)
    latest_at = _utc(str(rows[0]["event_time_utc"]), name="herat_event_time_utc")
    age = max(0.0, (as_of - latest_at).total_seconds())
    held_after_close = age > maximum_age and _after_close_hold_applies(
        as_of=as_of,
        latest_at=latest_at,
        normal_maximum_age=maximum_age,
    )
    effective_source = _after_close_source(source_kind, held=held_after_close)
    if age > maximum_age and not held_after_close:
        return HeratPoint(None, age, 0.0, source_kind, fallback)
    window = [
        float(row["price_num"])
        for row in rows
        if (_utc(str(row["event_time_utc"]), name="herat_event_time_utc") - latest_at).total_seconds() >= -60
        and float(row["price_num"]) > 0
    ]
    if not window:
        return HeratPoint(None, age, 0.0, effective_source, fallback)
    center = float(median(window))
    accepted = [value for value in window if abs(value - center) / center <= 0.025]
    if not accepted:
        return HeratPoint(None, age, 0.0, effective_source, fallback)
    spread = (max(accepted) - min(accepted)) / center if len(accepted) > 1 else 0.0
    return HeratPoint(float(median(accepted)), age, spread, effective_source, fallback)


def _herat_point(
    connection: sqlite3.Connection,
    *,
    as_of: datetime,
    settlement: str,
    knowledge_as_of: datetime | None = None,
) -> HeratPoint:
    """Read a Herat driver without substituting USDT or mixing market forms.

    The cash coin book prefers explicit physical Herat.  The tomorrow book
    prefers paper-tomorrow.  A paper fallback remains visible in the method
    label and is used only as a *relative anchor bridge*, never as a cash
    dollar quote or a standalone coin price.
    """

    if settlement == "CASH":
        policies = (
            (("UNKNOWN",), ("PHYSICAL",), "HERAT_PHYSICAL_CASH", False, 900),
            (("TODAY",), ("PAPER_NORMAL",), "HERAT_PAPER_TODAY_CASH_BRIDGE", True, 300),
            (("TOMORROW",), ("PAPER_NORMAL",), "HERAT_PAPER_TOMORROW_CASH_BRIDGE", True, 300),
        )
    else:
        policies = (
            (("TOMORROW",), ("PAPER_NORMAL",), "HERAT_PAPER_TOMORROW", False, 300),
            (("TODAY",), ("PAPER_NORMAL",), "HERAT_PAPER_TODAY_TOMORROW_BRIDGE", True, 300),
        )
    for terms, forms, label, fallback, maximum_age in policies:
        point = _robust_herat_point(
            _rows(
                connection,
                as_of=as_of,
                instrument="USD_HERAT",
                settlement_terms=terms,
                trade_forms=forms,
                price_unit="TOMAN_PER_USD",
                earliest_event_utc=as_of - timedelta(seconds=maximum_age + 3660),
                knowledge_as_of=knowledge_as_of,
            ),
            as_of=as_of,
            source_kind=label,
            fallback=fallback,
            maximum_age=maximum_age,
        )
        if point.value_toman is not None:
            return point
    return HeratPoint(None, None, 0.0, None, False)


def _coin_anchor_rows(
    connection: sqlite3.Connection,
    *,
    as_of: datetime,
    code: str,
    settlement: str,
    earliest_event_utc: datetime | None = None,
    knowledge_as_of: datetime | None = None,
    limit: int = 250,
) -> list[tuple[sqlite3.Row, datetime]]:
    if settlement == "CASH":
        target_settlements = ("CASH", "TODAY")
    elif settlement == "DAY_AFTER_TOMORROW":
        target_settlements = ("DAY_AFTER_TOMORROW",)
    else:
        target_settlements = ("TOMORROW",)
    rows = _rows(
        connection,
        as_of=as_of,
        instrument="COIN_" + code,
        settlement_terms=target_settlements,
        trade_forms=("PHYSICAL",),
        price_unit="PROJECT_THOUSAND_TOMAN",
        event_types=("TRADE", "OFFER"),
        earliest_event_utc=earliest_event_utc,
        knowledge_as_of=knowledge_as_of,
        limit=limit,
    )
    fresh_rows: list[tuple[sqlite3.Row, datetime]] = []
    for item in rows:
        event_time = _utc(
            str(item["event_time_utc"]),
            name="coin_anchor_event_time_utc",
        )
        age_seconds = (as_of - event_time).total_seconds()
        # ``_rows`` already enforces this causal boundary in SQL.  Keep the
        # parsed-timestamp check as a second, explicit guard instead of hiding
        # a future timestamp behind ``max(0, ...)``.
        if age_seconds < 0:
            continue
        if age_seconds <= _MAX_ANCHOR_AGE_SECONDS:
            fresh_rows.append((item, event_time))

    # When no fresh unconditional anchor exists within 5 minutes, admit only
    # explicitly tagged low-severity conditional offers/trades (severity <= 30)
    # at down-weighted authority so medium/high bank/early-payment distortions
    # never shift normal price estimates.
    has_recent_unconditional = bool(
        fresh_rows and (as_of - fresh_rows[0][1]).total_seconds() <= _TRADE_PREFERENCE_MAX_LAG_SECONDS
    )
    if not has_recent_unconditional:
        cond_rows = _rows(
            connection,
            as_of=as_of,
            instrument="COIN_" + code,
            settlement_terms=target_settlements,
            trade_forms=("PHYSICAL",),
            price_unit="PROJECT_THOUSAND_TOMAN",
            event_types=("TRADE", "OFFER"),
            earliest_event_utc=earliest_event_utc,
            conditional_only=True,
            knowledge_as_of=knowledge_as_of,
            limit=min(limit, 24),
        )
        for item in cond_rows:
            if not _is_low_severity_conditional_row(item):
                continue
            event_time = _utc(
                str(item["event_time_utc"]),
                name="coin_anchor_event_time_utc",
            )
            age_seconds = (as_of - event_time).total_seconds()
            if 0 <= age_seconds <= _MAX_ANCHOR_AGE_SECONDS:
                fresh_rows.append((item, event_time))
        fresh_rows.sort(key=lambda pair: (pair[1], int(pair[0]["id"])), reverse=True)

    # ``_rows`` is already ordered by economic event time, then id.  A
    # confirmed trade wins over an offer only when it is no more than five
    # minutes behind the newest eligible observation.  Older trades remain
    # usable as recency-ordered fallbacks, but can never mask a current offer.
    # This preserves trade authority without reviving a days-old market state.
    if fresh_rows:
        newest_event_time = fresh_rows[0][1]
        trade_preference_floor = newest_event_time - timedelta(
            seconds=_TRADE_PREFERENCE_MAX_LAG_SECONDS
        )
        recent = [item for item in fresh_rows if item[1] >= trade_preference_floor]
        older = [item for item in fresh_rows if item[1] < trade_preference_floor]
        ordered = (
            [item for item in recent if str(item[0]["event_type"]) == "TRADE"]
            + [item for item in recent if str(item[0]["event_type"]) != "TRADE"]
            + older
        )
    else:
        ordered = []
    return [
        (row, event_time)
        for row, event_time in ordered
        if float(row["price_num"]) > 0
    ]


def _coin_anchors(
    connection: sqlite3.Connection,
    *,
    as_of: datetime,
    code: str,
    settlement: str,
) -> list[tuple[float, datetime]]:
    return [
        (float(row["price_num"]), event_time)
        for row, event_time in _coin_anchor_rows(
            connection, as_of=as_of, code=code, settlement=settlement
        )
    ]


def _coin_anchor(
    connection: sqlite3.Connection,
    *,
    as_of: datetime,
    code: str,
    settlement: str,
) -> tuple[float, datetime] | None:
    anchors = _coin_anchors(
        connection, as_of=as_of, code=code, settlement=settlement
    )
    return anchors[0] if anchors else None


def _ime_imam_point(connection: sqlite3.Connection, *, as_of: datetime) -> float | None:
    rows = _rows(
        connection,
        as_of=as_of,
        instrument="IME_GOLD_COIN_IMAM",
        settlement_terms=("SPOT",),
        trade_forms=("NOT_APPLICABLE",),
        price_unit="TOMAN_PER_COIN",
        event_types=("QUOTE", "REFERENCE"),
        earliest_event_utc=as_of - timedelta(seconds=3660),
    )
    if not rows:
        return None
    event_time = _utc(str(rows[0]["event_time_utc"]), name="ime_imam_event_time_utc")
    if (as_of - event_time).total_seconds() > 3600:
        return None
    value = float(rows[0]["price_num"]) / PROJECT_TOMAN_PER_UNIT
    return value if value > 0 else None


@dataclass(frozen=True, slots=True)
class _ImpliedAnchorCandidate:
    anchor_price: float
    anchor_time: datetime
    anchor_age: float
    event_type: str
    side: str
    quantity: float
    source_code: str
    implied_price: float
    method: str
    herat_source: str | None
    herat_basis_relative: float | None
    herat_fallback: bool
    weight_scale: float = 1.0


class _EngineQueryCache:
    """Per-evaluation point-in-time memoizer avoiding repeated SQLite queries."""

    def __init__(self, connection: sqlite3.Connection, as_of: datetime) -> None:
        self.connection = connection
        self.as_of = as_of
        self._melted: dict[tuple[int, str, int, str | None], MeltedPoint] = {}
        self._herat: dict[tuple[int, str, int], HeratPoint] = {}

    def close(self) -> None:
        return

    def melted(
        self,
        *,
        target: datetime,
        settlement: str,
        knowledge_as_of: datetime | None = None,
        preferred_source_kind: str | None = None,
    ) -> MeltedPoint:
        eff_knowledge = knowledge_as_of or target
        age = (self.as_of - target).total_seconds()
        bucket = int(target.timestamp()) if age < 60 else (int(target.timestamp()) // 30) * 30
        pref_base = _source_without_after_close_hold(preferred_source_kind)
        key = (bucket, settlement, int(eff_knowledge.timestamp()), pref_base)
        cached = self._melted.get(key)
        if cached is not None:
            return cached
        val = _melted_point(
            self.connection,
            as_of=target,
            settlement=settlement,
            knowledge_as_of=knowledge_as_of,
            preferred_source_kind=preferred_source_kind,
        )
        self._melted[key] = val
        return val

    def herat(
        self,
        *,
        target: datetime,
        settlement: str,
        knowledge_as_of: datetime | None = None,
    ) -> HeratPoint:
        eff_knowledge = knowledge_as_of or target
        age = (self.as_of - target).total_seconds()
        bucket = int(target.timestamp()) if age < 60 else (int(target.timestamp()) // 30) * 30
        key = (bucket, settlement, int(eff_knowledge.timestamp()))
        cached = self._herat.get(key)
        if cached is not None:
            return cached
        val = _herat_point(
            self.connection,
            as_of=target,
            settlement=settlement,
            knowledge_as_of=knowledge_as_of,
        )
        self._herat[key] = val
        return val


def _is_trade_outlier_against_tight_5m_offers(
    candidate: _ImpliedAnchorCandidate,
    all_candidates: list[_ImpliedAnchorCandidate],
) -> bool:
    """Reject a lone trade diverging >2.5% from >=5 tight causal 5m offers."""
    if candidate.event_type != "TRADE":
        return False
    offers_5m = [
        o.implied_price
        for o in all_candidates
        if o.event_type != "TRADE"
        and 0.0
        <= (candidate.anchor_time - o.anchor_time).total_seconds()
        <= _TIGHT_OFFER_CONSENSUS_WINDOW_SECONDS
    ]
    if len(offers_5m) < _TIGHT_OFFER_CONSENSUS_MIN_INLIERS:
        return False
    med_5m = float(median(offers_5m))
    if med_5m <= 0:
        return False
    inliers = sum(
        1
        for p in offers_5m
        if abs(p - med_5m) / med_5m <= _TIGHT_OFFER_CONSENSUS_INLIER_REL
    )
    return (
        inliers >= _TIGHT_OFFER_CONSENSUS_MIN_INLIERS
        and abs(candidate.implied_price - med_5m) / med_5m
        > _TIGHT_OFFER_CONSENSUS_TRADE_MAX_DEVIATION
    )


def _filter_consensus_outliers(
    candidates: list[_ImpliedAnchorCandidate],
    *,
    offer_max_deviation: float = _OFFER_OUTLIER_MAX_DEVIATION,
    extended_offer_max_deviation: float = _EXTENDED_OFFER_OUTLIER_MAX_DEVIATION,
    trade_max_deviation: float = _TRADE_OUTLIER_MAX_DEVIATION,
) -> list[_ImpliedAnchorCandidate]:
    if len(candidates) < 2:
        return candidates
    newest_dt = max(c.anchor_time for c in candidates)
    cluster_30m = [
        c
        for c in candidates
        if (newest_dt - c.anchor_time).total_seconds() <= _CLUSTER_CONSENSUS_WINDOW_SECONDS
    ]
    if len(cluster_30m) >= 3:
        center = float(median([c.implied_price for c in cluster_30m]))
        inliers_30m = sum(
            1
            for c in cluster_30m
            if abs(c.implied_price - center) / center <= offer_max_deviation
        )
        enforce_tight_5m = trade_max_deviation <= _TRADE_OUTLIER_MAX_DEVIATION
        filtered = [
            c
            for c in candidates
            if (
                (newest_dt - c.anchor_time).total_seconds() > _CLUSTER_CONSENSUS_WINDOW_SECONDS
                or (
                    c.event_type == "TRADE"
                    and (
                        inliers_30m < 3
                        or abs(c.implied_price - center) / center <= trade_max_deviation
                    )
                    and not (
                        enforce_tight_5m
                        and _is_trade_outlier_against_tight_5m_offers(c, cluster_30m)
                    )
                )
                or (
                    c.event_type != "TRADE"
                    and abs(c.implied_price - center) / center <= offer_max_deviation
                )
            )
        ]
        if filtered:
            return filtered

    cluster_2h = [
        c
        for c in candidates
        if (newest_dt - c.anchor_time).total_seconds() <= _CLUSTER_EXTENDED_WINDOW_SECONDS
    ]
    if len(cluster_2h) >= 3:
        center_2h = float(median([c.implied_price for c in cluster_2h]))
        filtered_2h = [
            c
            for c in candidates
            if c.event_type == "TRADE"
            or abs(c.implied_price - center_2h) / center_2h <= extended_offer_max_deviation
        ]
        if filtered_2h:
            return filtered_2h
    return candidates


def _weighted_implied(
    items: list[_ImpliedAnchorCandidate],
    *,
    reference_time: datetime,
    half_life_seconds: float,
) -> tuple[float, float]:
    num = 0.0
    den = 0.0
    for item in items:
        lag = max(0.0, (reference_time - item.anchor_time).total_seconds())
        decay = math.exp(-lag / half_life_seconds)
        size_factor = 1.0 + 0.12 * min(3.5, math.log1p(max(0.0, item.quantity)))
        w = decay * size_factor * item.weight_scale
        num += w * item.implied_price
        den += w
    return (num / den if den > 0 else items[0].implied_price), den


def _synthesize_anchor_book(
    candidates: list[_ImpliedAnchorCandidate],
    *,
    code: str = "IMAM",
    settlement: str = "TOMORROW",
    offer_max_deviation: float = _OFFER_OUTLIER_MAX_DEVIATION,
    extended_offer_max_deviation: float = _EXTENDED_OFFER_OUTLIER_MAX_DEVIATION,
    trade_max_deviation: float = _TRADE_OUTLIER_MAX_DEVIATION,
    half_life_scale: float = 1.0,
) -> tuple[float, _ImpliedAnchorCandidate] | None:
    half_sp = _ONE_SIDED_HALF_SPREAD_REL_BY_BOOK.get(
        (code, settlement),
        _ONE_SIDED_HALF_SPREAD_REL,
    )
    eff_book_hl = max(30.0, _ACTIVE_BOOK_HALF_LIFE_SECONDS * float(half_life_scale))
    accepted = _filter_consensus_outliers(
        candidates,
        offer_max_deviation=offer_max_deviation,
        extended_offer_max_deviation=extended_offer_max_deviation,
        trade_max_deviation=trade_max_deviation,
    )
    if not accepted:
        return None
    if code == "ONE_GRAM" and len(accepted) >= 4:
        med_all = float(median([c.implied_price for c in accepted]))
        filtered_one_gram = [
            c
            for c in accepted
            if c.event_type == "TRADE" or abs(c.implied_price - med_all) / med_all <= 0.08
        ]
        if filtered_one_gram:
            accepted = filtered_one_gram

    def _side_adjusted(item: _ImpliedAnchorCandidate) -> float:
        if item.event_type != "TRADE" and item.source_code in {"GROUP_1", "GROUP_2"}:
            if item.side == "BUY":
                return item.implied_price * (1.0 + half_sp)
            if item.side == "SELL":
                return item.implied_price * (1.0 - half_sp)
        return item.implied_price

    newest_time = max(c.anchor_time for c in accepted)
    preference_floor = newest_time - timedelta(seconds=_TRADE_PREFERENCE_MAX_LAG_SECONDS)
    recent = [c for c in accepted if c.anchor_time >= preference_floor]
    if not recent:
        primary = max(accepted, key=lambda c: c.anchor_time)
        est = _side_adjusted(primary)
        if code == "ONE_GRAM" and len(accepted) >= 3:
            med_adj = float(median([_side_adjusted(c) for c in accepted]))
            est = 0.45 * est + 0.55 * med_adj
        return est, primary

    recent_trades = sorted(
        [c for c in recent if c.event_type == "TRADE"],
        key=lambda c: c.anchor_time,
        reverse=True,
    )
    recent_offers = sorted(
        [c for c in recent if c.event_type != "TRADE"],
        key=lambda c: c.anchor_time,
        reverse=True,
    )
    if recent_trades:
        primary = recent_trades[0]
        burst_trades = [
            c
            for c in recent_trades
            if (primary.anchor_time - c.anchor_time).total_seconds() <= 60.0
            and abs(c.implied_price - primary.implied_price) / primary.implied_price <= 0.010
        ]
        trade_est, _ = _weighted_implied(
            burst_trades,
            reference_time=primary.anchor_time,
            half_life_seconds=45.0,
        )
        post_buys = [
            c
            for c in recent_offers
            if c.anchor_time > primary.anchor_time
            and c.side == "BUY"
            and abs(c.implied_price - trade_est) / trade_est <= 0.012
        ]
        post_sells = [
            c
            for c in recent_offers
            if c.anchor_time > primary.anchor_time
            and c.side == "SELL"
            and abs(c.implied_price - trade_est) / trade_est <= 0.012
        ]
        if post_buys and post_sells:
            bid_v, wb = _weighted_implied(
                post_buys,
                reference_time=newest_time,
                half_life_seconds=eff_book_hl,
            )
            ask_v, ws = _weighted_implied(
                post_sells,
                reference_time=newest_time,
                half_life_seconds=eff_book_hl,
            )
            imb = max(0.30, min(0.70, wb / (wb + ws))) if (wb + ws) > 0 else 0.5
            micro = imb * ask_v + (1.0 - imb) * bid_v if bid_v <= ask_v else 0.5 * (bid_v + ask_v)
            return 0.75 * trade_est + 0.25 * micro, primary
        if post_buys:
            bid_v, _ = _weighted_implied(
                post_buys,
                reference_time=newest_time,
                half_life_seconds=eff_book_hl,
            )
            if bid_v > trade_est:
                return 0.45 * trade_est + 0.55 * (bid_v * (1.0 + 0.5 * half_sp)), primary
        if post_sells:
            ask_v, _ = _weighted_implied(
                post_sells,
                reference_time=newest_time,
                half_life_seconds=eff_book_hl,
            )
            if ask_v < trade_est:
                return 0.45 * trade_est + 0.55 * (ask_v * (1.0 - 0.5 * half_sp)), primary
        return trade_est, primary

    primary = recent_offers[0]
    buys = [c for c in recent_offers if c.side == "BUY"]
    sells = [c for c in recent_offers if c.side == "SELL"]
    if buys and sells:
        bid_est, wb = _weighted_implied(
            buys,
            reference_time=newest_time,
            half_life_seconds=eff_book_hl,
        )
        ask_est, ws = _weighted_implied(
            sells,
            reference_time=newest_time,
            half_life_seconds=eff_book_hl,
        )
        if bid_est <= ask_est and (ask_est - bid_est) / ask_est <= 0.025:
            imb = max(0.30, min(0.70, wb / (wb + ws))) if (wb + ws) > 0 else 0.5
            return imb * ask_est + (1.0 - imb) * bid_est, primary
        return 0.5 * (bid_est + ask_est), primary

    if settlement == "DAY_AFTER_TOMORROW" and ((buys and not sells) or (sells and not buys)):
        # In thin DAY_AFTER_TOMORROW books, a single new BUY bid often arrives
        # minutes after an active SELL offer. Bracket against opposite-side
        # offers in the accepted cluster before treating the book as one-sided.
        bracket_window = 3600.0
        opp_side = "SELL" if buys else "BUY"
        opp_offers = [
            c
            for c in accepted
            if c.event_type != "TRADE"
            and c.side == opp_side
            and 0.0 <= (newest_time - c.anchor_time).total_seconds() <= bracket_window
        ]
        if opp_offers:
            pair_buys = buys if buys else opp_offers
            pair_sells = opp_offers if buys else sells
            bid_est, _ = _weighted_implied(
                pair_buys,
                reference_time=newest_time,
                half_life_seconds=900.0,
            )
            ask_est, _ = _weighted_implied(
                pair_sells,
                reference_time=newest_time,
                half_life_seconds=900.0,
            )
            if bid_est <= ask_est and (ask_est - bid_est) / ask_est <= 0.025:
                return 0.5 * (bid_est + ask_est), primary

    if buys and not sells and all(c.source_code in {"GROUP_1", "GROUP_2"} for c in buys):
        bid_est, _ = _weighted_implied(
            buys,
            reference_time=newest_time,
            half_life_seconds=eff_book_hl,
        )
        est = bid_est * (1.0 + half_sp)
    elif sells and not buys and all(c.source_code in {"GROUP_1", "GROUP_2"} for c in sells):
        ask_est, _ = _weighted_implied(
            sells,
            reference_time=newest_time,
            half_life_seconds=eff_book_hl,
        )
        est = ask_est * (1.0 - half_sp)
    else:
        est, _ = _weighted_implied(
            recent_offers,
            reference_time=newest_time,
            half_life_seconds=eff_book_hl,
        )
    if code == "ONE_GRAM" and len(accepted) >= 3:
        med_adj = float(median([_side_adjusted(c) for c in accepted]))
        est = 0.50 * est + 0.50 * med_adj
    return est, primary


def _round_project(value: float) -> int:
    return max(1, int(round(value / 50.0) * 50))


def _tolerance(
    *,
    point: MeltedPoint,
    anchor_age: float | None,
    regime: str,
    structural_only: bool,
    herat_basis_relative: float | None = None,
    herat_fallback: bool = False,
    commodity_code: str | None = None,
    settlement_term: str | None = None,
    news_extra_tolerance: float = 0.0,
    news_cap_extra: float = 0.0,
    news_stale_anchor_age_mult: float = 1.0,
    cross_settlement_min_stale_seconds: float = _CROSS_SETTLEMENT_MIN_STALE_SECONDS,
) -> tuple[float, float]:
    coin_base = _COIN_BASE_TOLERANCE.get(commodity_code or "", 0.005)
    if anchor_age is not None:
        base = coin_base
    elif structural_only:
        base = max(0.005, coin_base)
    else:
        base = max(0.010, coin_base)
    source_extra = min(0.004, point.spread_relative + (0.002 if point.fallback else 0.0))
    # A held closing quote is deliberately less precise than a live quote.
    # Widen both sides while the hard product guard independently remains
    # fail-open because it evaluates the effective underlying age.
    after_close_extra = (
        0.004
        if point.source_kind and point.source_kind.endswith(_AFTER_CLOSE_HOLD_SUFFIX)
        else 0.0
    )
    stale_mult = max(1.0, float(news_stale_anchor_age_mult))
    raw_age_extra = max(0.0, (anchor_age or 0.0) - 300.0) / 43_200.0 * 0.003 * stale_mult
    age_extra = min(0.008, raw_age_extra)
    cash_stale_extra = (
        0.0020
        if settlement_term in {"CASH", "DAY_AFTER_TOMORROW"}
        and (anchor_age is None or anchor_age > cross_settlement_min_stale_seconds)
        else 0.0
    )
    directional = 0.0018 if regime in {"UP", "DOWN"} else 0.0028 if regime == "VOLATILE" else 0.0
    herat_extra = 0.0
    if herat_basis_relative is not None:
        herat_extra = min(0.0015, abs(herat_basis_relative) * 0.12 + (0.0004 if herat_fallback else 0.0))
    normal_cap = (0.055 if commodity_code == "ONE_GRAM" else 0.022) + news_cap_extra
    volatile_cap = (0.060 if commodity_code == "ONE_GRAM" else 0.024) + news_cap_extra
    lower = min(
        normal_cap,
        base + source_extra + age_extra + cash_stale_extra + herat_extra + after_close_extra + news_extra_tolerance + (directional if regime == "DOWN" else 0.0),
    )
    upper = min(
        normal_cap,
        base + source_extra + age_extra + cash_stale_extra + herat_extra + after_close_extra + news_extra_tolerance + (directional if regime == "UP" else 0.0),
    )
    if regime == "VOLATILE":
        lower = upper = min(
            volatile_cap,
            base + source_extra + age_extra + cash_stale_extra + herat_extra + after_close_extra + news_extra_tolerance + directional,
        )
    return lower, upper


def _causal_melted_carry_rel(
    connection: sqlite3.Connection,
    *,
    as_of: datetime,
    knowledge_as_of: datetime | None = None,
) -> float | None:
    """Return causal median TOMORROW/TODAY spread for private normal-paper melted."""

    earliest = as_of - timedelta(hours=168)
    as_of_iso = _iso(as_of)
    known_iso = _iso(knowledge_as_of or as_of).replace("Z", ".000000Z")
    earliest_iso = _iso(earliest)
    # Query sparser TODAY bars first so high-volume TOMORROW traffic over weekends
    # does not truncate recent TODAY/TOMORROW pairs out of a single LIMIT window.
    today_rows = connection.execute(
        """
        SELECT substr(event_time_utc, 1, 16) AS minute_key, event_time_utc, price_num
        FROM market_observations
        WHERE instrument = 'MELTED_GOLD_PRIVATE'
          AND source_code = 'PRIVATE_GOLD_PAPER_MINUTE'
          AND trade_form = 'PAPER_NORMAL'
          AND settlement_term = 'TODAY'
          AND quality_state = 'ELIGIBLE'
          AND is_conditional = 0
          AND price_unit = 'TOMAN_PER_MESGHAL_750'
          AND event_time_utc <= ?
          AND available_at_utc <= ?
          AND (CASE WHEN instr(inserted_at_utc, '.')=0
                    THEN replace(inserted_at_utc, 'Z', '.000000Z')
                    ELSE inserted_at_utc END) <= ?
          AND event_time_utc >= ?
        ORDER BY event_time_utc DESC
        LIMIT 400
        """,
        (as_of_iso, as_of_iso, known_iso, earliest_iso),
    ).fetchall()
    today_by_minute: dict[str, float] = {}
    parsed_times: list[datetime] = []
    for row in today_rows:
        canonical = _canonical_mesghal_toman(float(row["price_num"]))
        if canonical is None:
            continue
        today_by_minute[str(row["minute_key"])] = canonical
        parsed_times.append(_utc(str(row["event_time_utc"]), name="carry_today_ts"))
    if len(today_by_minute) < 5 or not parsed_times:
        return None
    span_start = min(parsed_times) - timedelta(minutes=2)
    span_end = min(as_of, max(parsed_times) + timedelta(minutes=2))
    tomorrow_rows = connection.execute(
        """
        SELECT substr(event_time_utc, 1, 16) AS minute_key, price_num
        FROM market_observations
        WHERE instrument = 'MELTED_GOLD_PRIVATE'
          AND source_code = 'PRIVATE_GOLD_PAPER_MINUTE'
          AND trade_form = 'PAPER_NORMAL'
          AND settlement_term = 'TOMORROW'
          AND quality_state = 'ELIGIBLE'
          AND is_conditional = 0
          AND price_unit = 'TOMAN_PER_MESGHAL_750'
          AND event_time_utc <= ?
          AND available_at_utc <= ?
          AND (CASE WHEN instr(inserted_at_utc, '.')=0
                    THEN replace(inserted_at_utc, 'Z', '.000000Z')
                    ELSE inserted_at_utc END) <= ?
          AND event_time_utc >= ?
        """,
        (_iso(span_end), as_of_iso, known_iso, _iso(span_start)),
    ).fetchall()
    tomorrow_by_minute: dict[str, float] = {}
    for row in tomorrow_rows:
        canonical = _canonical_mesghal_toman(float(row["price_num"]))
        if canonical is not None:
            tomorrow_by_minute[str(row["minute_key"])] = canonical
    spreads = [
        tomorrow_by_minute[mk] / today_val - 1.0
        for mk, today_val in today_by_minute.items()
        if mk in tomorrow_by_minute and today_val > 0
    ]
    if len(spreads) < 5:
        return None
    return max(0.0, min(0.015, float(median(spreads))))


def _paired_coin_tomorrow_spreads(
    connection: sqlite3.Connection,
    *,
    instrument: str,
    sparse_terms: tuple[str, ...],
    as_of: datetime,
    knowledge_as_of: datetime | None = None,
    hours: int = 168,
) -> list[float]:
    """Pair sparser coin settlement rows against TOMORROW without LIMIT drowning."""

    as_of_iso = _iso(as_of)
    known_iso = _iso(knowledge_as_of or as_of).replace("Z", ".000000Z")
    earliest_iso = _iso(as_of - timedelta(hours=hours))
    placeholders = ",".join("?" for _ in sparse_terms)
    sparse_rows = connection.execute(
        f"""
        SELECT event_time_utc, substr(event_time_utc, 1, 15) AS bucket_10m, price_num
        FROM market_observations
        WHERE instrument = ?
          AND settlement_term IN ({placeholders})
          AND trade_form = 'PHYSICAL'
          AND event_type IN ('TRADE', 'OFFER')
          AND quality_state = 'ELIGIBLE'
          AND is_conditional = 0
          AND price_unit = 'PROJECT_THOUSAND_TOMAN'
          AND event_time_utc <= ?
          AND available_at_utc <= ?
          AND (CASE WHEN instr(inserted_at_utc, '.')=0
                    THEN replace(inserted_at_utc, 'Z', '.000000Z')
                    ELSE inserted_at_utc END) <= ?
          AND event_time_utc >= ?
        ORDER BY event_time_utc DESC
        LIMIT 300
        """,
        (instrument, *sparse_terms, as_of_iso, as_of_iso, known_iso, earliest_iso),
    ).fetchall()
    grouped: dict[str, dict[str, list[float]]] = {}
    sparse_times: list[datetime] = []
    for row in sparse_rows:
        px = float(row["price_num"])
        if px <= 0:
            continue
        grouped.setdefault(str(row["bucket_10m"]), {"SPARSE": [], "TOMORROW": []})["SPARSE"].append(px)
        sparse_times.append(_utc(str(row["event_time_utc"]), name="carry_coin_ts"))
    if not sparse_times:
        return []
    span_start = min(sparse_times) - timedelta(minutes=10)
    span_end = min(as_of, max(sparse_times) + timedelta(minutes=10))
    tom_rows = connection.execute(
        """
        SELECT substr(event_time_utc, 1, 15) AS bucket_10m, price_num
        FROM market_observations
        WHERE instrument = ?
          AND settlement_term = 'TOMORROW'
          AND trade_form = 'PHYSICAL'
          AND event_type IN ('TRADE', 'OFFER')
          AND quality_state = 'ELIGIBLE'
          AND is_conditional = 0
          AND price_unit = 'PROJECT_THOUSAND_TOMAN'
          AND event_time_utc <= ?
          AND available_at_utc <= ?
          AND (CASE WHEN instr(inserted_at_utc, '.')=0
                    THEN replace(inserted_at_utc, 'Z', '.000000Z')
                    ELSE inserted_at_utc END) <= ?
          AND event_time_utc >= ?
        """,
        (instrument, _iso(span_end), as_of_iso, known_iso, _iso(span_start)),
    ).fetchall()
    for row in tom_rows:
        px = float(row["price_num"])
        bucket = grouped.get(str(row["bucket_10m"]))
        if px > 0 and bucket is not None:
            bucket["TOMORROW"].append(px)
    return [
        (float(median(pair["SPARSE"])) / float(median(pair["TOMORROW"])) - 1.0)
        if "DAY_AFTER_TOMORROW" in sparse_terms
        else (float(median(pair["TOMORROW"])) / float(median(pair["SPARSE"])) - 1.0)
        for pair in grouped.values()
        if pair["SPARSE"] and pair["TOMORROW"]
    ]


def _causal_coin_carry_rel(
    connection: sqlite3.Connection,
    *,
    as_of: datetime,
    code: str,
    knowledge_as_of: datetime | None = None,
) -> float | None:
    """Return causal median TOMORROW/CASH coin carry spread with IMAM shrinkage."""

    imam_spreads = _paired_coin_tomorrow_spreads(
        connection,
        instrument="COIN_IMAM",
        sparse_terms=("CASH", "TODAY"),
        as_of=as_of,
        knowledge_as_of=knowledge_as_of,
    )
    if len(imam_spreads) < 3:
        return None
    base_carry = max(0.0, min(0.025, float(median(imam_spreads))))
    if code == "IMAM":
        return base_carry
    coin_spreads = _paired_coin_tomorrow_spreads(
        connection,
        instrument="COIN_" + code,
        sparse_terms=("CASH", "TODAY"),
        as_of=as_of,
        knowledge_as_of=knowledge_as_of,
    )
    if len(coin_spreads) < 3:
        return base_carry
    coin_carry = max(0.0, min(0.025, float(median(coin_spreads))))
    weight = min(0.75, len(coin_spreads) / (len(coin_spreads) + 4.0))
    return weight * coin_carry + (1.0 - weight) * base_carry


def _causal_melted_day_after_carry_rel(
    connection: sqlite3.Connection,
    *,
    as_of: datetime,
    fallback_carry: float | None = None,
    knowledge_as_of: datetime | None = None,
) -> float | None:
    """Return causal median DAY_AFTER_TOMORROW/TOMORROW melted carry spread."""

    earliest = as_of - timedelta(hours=168)
    as_of_iso = _iso(as_of)
    known_iso = _iso(knowledge_as_of or as_of).replace("Z", ".000000Z")
    earliest_iso = _iso(earliest)
    dat_rows = connection.execute(
        """
        SELECT event_time_utc, substr(event_time_utc, 1, 15) AS bucket_10m, price_num
        FROM market_observations
        WHERE instrument = 'MELTED_GOLD_PRIVATE'
          AND settlement_term = 'DAY_AFTER_TOMORROW'
          AND trade_form = 'PHYSICAL'
          AND quality_state = 'ELIGIBLE'
          AND is_conditional = 0
          AND price_unit = 'TOMAN_PER_MESGHAL_750'
          AND event_time_utc <= ?
          AND available_at_utc <= ?
          AND (CASE WHEN instr(inserted_at_utc, '.')=0
                    THEN replace(inserted_at_utc, 'Z', '.000000Z')
                    ELSE inserted_at_utc END) <= ?
          AND event_time_utc >= ?
        ORDER BY event_time_utc DESC
        LIMIT 400
        """,
        (as_of_iso, as_of_iso, known_iso, earliest_iso),
    ).fetchall()
    grouped: dict[str, dict[str, list[float]]] = {}
    dat_times: list[datetime] = []
    for row in dat_rows:
        canonical = _canonical_mesghal_toman(float(row["price_num"]))
        if canonical is None:
            continue
        grouped.setdefault(str(row["bucket_10m"]), {}).setdefault(
            "PHYSICAL:DAY_AFTER_TOMORROW", []
        ).append(canonical)
        dat_times.append(_utc(str(row["event_time_utc"]), name="carry_dat_ts"))
    if dat_times:
        span_start = min(dat_times) - timedelta(minutes=10)
        span_end = min(as_of, max(dat_times) + timedelta(minutes=10))
        tom_rows = connection.execute(
            """
            SELECT trade_form, substr(event_time_utc, 1, 15) AS bucket_10m, price_num
            FROM market_observations
            WHERE instrument = 'MELTED_GOLD_PRIVATE'
              AND settlement_term = 'TOMORROW'
              AND trade_form IN ('PHYSICAL', 'PAPER_NORMAL')
              AND quality_state = 'ELIGIBLE'
              AND is_conditional = 0
              AND price_unit = 'TOMAN_PER_MESGHAL_750'
              AND event_time_utc <= ?
              AND available_at_utc <= ?
              AND (CASE WHEN instr(inserted_at_utc, '.')=0
                        THEN replace(inserted_at_utc, 'Z', '.000000Z')
                        ELSE inserted_at_utc END) <= ?
              AND event_time_utc >= ?
            """,
            (_iso(span_end), as_of_iso, known_iso, _iso(span_start)),
        ).fetchall()
        for row in tom_rows:
            canonical = _canonical_mesghal_toman(float(row["price_num"]))
            bucket = grouped.get(str(row["bucket_10m"]))
            if canonical is not None and bucket is not None:
                bucket.setdefault(f"{row['trade_form']}:TOMORROW", []).append(canonical)
    phys_spreads: list[float] = []
    paper_spreads: list[float] = []
    for bucket in grouped.values():
        dat_vals = bucket.get("PHYSICAL:DAY_AFTER_TOMORROW")
        if not dat_vals:
            continue
        dat_mid = float(median(dat_vals))
        tom_phys = bucket.get("PHYSICAL:TOMORROW")
        if tom_phys:
            tom_mid = float(median(tom_phys))
            if tom_mid > 0:
                phys_spreads.append(dat_mid / tom_mid - 1.0)
        tom_paper = bucket.get("PAPER_NORMAL:TOMORROW")
        if tom_paper:
            paper_mid = float(median(tom_paper))
            if paper_mid > 0:
                paper_spreads.append(dat_mid / paper_mid - 1.0)
    if len(phys_spreads) >= 3:
        return max(0.0, min(0.015, float(median(phys_spreads))))
    if len(paper_spreads) >= 3:
        return max(0.0, min(0.015, float(median(paper_spreads))))
    if fallback_carry is not None:
        return max(0.0, min(0.015, 0.50 * float(fallback_carry)))
    return None


def _causal_coin_day_after_carry_rel(
    connection: sqlite3.Connection,
    *,
    as_of: datetime,
    code: str,
    melted_dat_carry: float | None,
    cash_tom_carry: float | None,
    knowledge_as_of: datetime | None = None,
) -> float | None:
    """Return causal median DAY_AFTER_TOMORROW/TOMORROW coin carry spread."""

    imam_spreads = _paired_coin_tomorrow_spreads(
        connection,
        instrument="COIN_IMAM",
        sparse_terms=("DAY_AFTER_TOMORROW",),
        as_of=as_of,
        knowledge_as_of=knowledge_as_of,
    )
    if len(imam_spreads) >= 3:
        base_carry = max(0.0, min(0.025, float(median(imam_spreads))))
    elif melted_dat_carry is not None:
        base_carry = max(0.0, min(0.025, float(melted_dat_carry)))
    elif cash_tom_carry is not None:
        base_carry = max(0.0, min(0.025, 0.5 * float(cash_tom_carry)))
    else:
        return None
    if code == "IMAM":
        return base_carry
    coin_spreads = _paired_coin_tomorrow_spreads(
        connection,
        instrument="COIN_" + code,
        sparse_terms=("DAY_AFTER_TOMORROW",),
        as_of=as_of,
        knowledge_as_of=knowledge_as_of,
    )
    if len(coin_spreads) < 3:
        return base_carry
    coin_carry = max(0.0, min(0.025, float(median(coin_spreads))))
    weight = min(0.75, len(coin_spreads) / (len(coin_spreads) + 4.0))
    return weight * coin_carry + (1.0 - weight) * base_carry


def _imam_relative_premium_at(
    cache: _EngineQueryCache,
    *,
    target_time: datetime,
    settlement: str,
    knowledge_as_of: datetime,
    current_melted: MeltedPoint,
) -> float | None:
    """Return IMAM's observed relative premium near ``target_time`` if fresh."""

    imam_coeff = COIN_SPECS["IMAM"][0]
    if settlement == "CASH":
        target_settlements = ("CASH", "TODAY")
    elif settlement == "DAY_AFTER_TOMORROW":
        target_settlements = ("DAY_AFTER_TOMORROW",)
    else:
        target_settlements = ("TOMORROW",)
    rows = _rows(
        cache.connection,
        as_of=target_time,
        instrument="COIN_IMAM",
        settlement_terms=target_settlements,
        trade_forms=("PHYSICAL",),
        price_unit="PROJECT_THOUSAND_TOMAN",
        event_types=("TRADE", "OFFER"),
        earliest_event_utc=target_time - timedelta(seconds=1200),
        knowledge_as_of=knowledge_as_of,
        limit=12,
    )
    if not rows:
        return None
    sample_prices: list[float] = []
    anchor_dt: datetime | None = None
    for row in rows[:8]:
        dt = _utc(str(row["event_time_utc"]), name="coin_anchor_event_time_utc")
        if (target_time - dt).total_seconds() < 0 or (target_time - dt).total_seconds() > 1200:
            continue
        px = float(row["price_num"])
        if px <= 0:
            continue
        if anchor_dt is None:
            anchor_dt = dt
        sample_prices.append(px)
    if not sample_prices or anchor_dt is None:
        return None
    melted_then = cache.melted(
        target=anchor_dt,
        settlement=settlement,
        knowledge_as_of=knowledge_as_of,
        preferred_source_kind=current_melted.source_kind,
    )
    if melted_then.value_project is None:
        return None
    if (
        not current_melted.fallback
        and not melted_then.fallback
        and _source_without_after_close_hold(current_melted.source_kind)
        != _source_without_after_close_hold(melted_then.source_kind)
    ):
        return None
    imam_mid = float(median(sample_prices))
    imam_intrinsic_then = melted_then.value_project * imam_coeff
    if imam_intrinsic_then <= 0:
        return None
    return imam_mid / imam_intrinsic_then - 1.0


def _is_native_day_after_source(source_kind: str | None) -> bool:
    base = _source_without_after_close_hold(source_kind)
    return bool(base and "DAY_AFTER_TOMORROW" in base and "BRIDGE" not in base)


def _strict_ctx_bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value) and math.isfinite(float(value))
    if isinstance(value, str):
        return value.strip().lower() in ("true", "1", "yes")
    return False


def load_estimator_news_context(
    path: Path | str | None,
    *,
    as_of: datetime | str,
    max_age_sec: int = 3_600,
) -> dict[str, Any] | None:
    """Strictly fail-open loader for optional V4.0.1 Desk 5 news context snapshot.

    Rejects missing files, malformed JSON, ``NaN``/``Infinity``, future timestamps
    (``age < 0``), missing/wrong ``schema_version``, and expired snapshots.
    """
    if path is None:
        return None
    try:
        from pathlib import Path as _Path

        target = _Path(path)
        if not target.exists():
            return None
        payload = json.loads(
            target.read_text(encoding="utf-8"),
            parse_constant=lambda _tok: (_ for _ in ()).throw(ValueError("non_finite_json")),
        )
        if not isinstance(payload, dict):
            return None
        if str(payload.get("schema_version") or "") != "v4_estimator_news_ctx_1":
            return None
        as_of_dt = _utc(as_of, name="news_ctx_as_of")
        as_of_ts = as_of_dt.timestamp()
        ctx_ts = payload.get("as_of_epoch")
        if isinstance(ctx_ts, bool) or not isinstance(ctx_ts, (int, float)) or not math.isfinite(float(ctx_ts)):
            return None
        age = as_of_ts - float(ctx_ts)
        if age < 0.0 or age > float(max_age_sec):
            return None
        expires_ts = payload.get("expires_epoch")
        if (
            isinstance(expires_ts, bool)
            or not isinstance(expires_ts, (int, float))
            or not math.isfinite(float(expires_ts))
            or float(expires_ts) <= float(ctx_ts)
            or as_of_ts > float(expires_ts)
        ):
            return None
        sev_raw = payload.get("shock_severity")
        if sev_raw is not None:
            if isinstance(sev_raw, bool) or not isinstance(sev_raw, (int, float)) or not math.isfinite(float(sev_raw)):
                return None
            if not (0.0 <= float(sev_raw) <= 1.0):
                return None
        return payload
    except Exception:
        return None


def build_coin_rate_estimates(
    connection: sqlite3.Connection,
    *,
    as_of_utc: datetime | str,
    settlements: Iterable[str] = _SETTLEMENTS,
    news_context: Mapping[str, Any] | None = None,
) -> list[CoinRateEstimate]:
    """Build ranges from facts known at ``as_of``; no write or network side effect.

    When ``news_context`` is ``None``, behavior is bit-for-bit identical to v10.
    """

    requested_settlements = tuple(str(item).strip().upper() for item in settlements)
    if not requested_settlements or any(
        item not in EXTENDED_SETTLEMENTS for item in requested_settlements
    ):
        raise ValueError("coin_rate_settlement_invalid")

    # Optional fail-open news-context adjustments (zero impact when None)
    news_ctx_applied = False
    news_l4_shock = False
    news_keshik = False
    news_settlement_shifted = False
    news_cbi_coin_auction = False
    news_cbi_gold_bar_auction = False
    news_active_macro = False
    news_offer_max_dev = _OFFER_OUTLIER_MAX_DEVIATION
    news_ext_offer_max_dev = _EXTENDED_OFFER_OUTLIER_MAX_DEVIATION
    news_trade_max_dev = _TRADE_OUTLIER_MAX_DEVIATION
    news_half_life_scale = 1.0
    news_low_date_half_life_sec = 7 * 86_400
    news_extra_tol = 0.0
    news_cap_extra = 0.0
    news_stale_anchor_age_mult = 1.0
    news_cross_settlement_stale_sec = _CROSS_SETTLEMENT_MIN_STALE_SECONDS
    if isinstance(news_context, Mapping):
        try:
            as_of_ts_ctx = _utc(as_of_utc, name="news_ctx_direct_as_of").timestamp()
            ctx_ok = str(news_context.get("schema_version") or "") == "v4_estimator_news_ctx_1"
            ctx_ep = news_context.get("as_of_epoch")
            exp_ep = news_context.get("expires_epoch")
            if (
                ctx_ep is None
                or isinstance(ctx_ep, bool)
                or not isinstance(ctx_ep, (int, float))
                or not math.isfinite(float(ctx_ep))
            ):
                ctx_ok = False
            else:
                age_ctx = as_of_ts_ctx - float(ctx_ep)
                if age_ctx < 0.0 or age_ctx > 3_600.0:
                    ctx_ok = False
            if (
                exp_ep is None
                or isinstance(exp_ep, bool)
                or not isinstance(exp_ep, (int, float))
                or not math.isfinite(float(exp_ep))
            ):
                ctx_ok = False
            elif ctx_ok and (float(exp_ep) <= float(ctx_ep) or as_of_ts_ctx > float(exp_ep)):
                ctx_ok = False
            sev = 0.0
            sev_raw = news_context.get("shock_severity")
            if sev_raw is not None:
                if (
                    isinstance(sev_raw, bool)
                    or not isinstance(sev_raw, (int, float))
                    or not math.isfinite(float(sev_raw))
                    or not (0.0 <= float(sev_raw) <= 1.0)
                ):
                    ctx_ok = False
                else:
                    sev = float(sev_raw)
            if ctx_ok:
                news_ctx_applied = True
                news_l4_shock = _strict_ctx_bool(news_context.get("l4_breaking_shock")) or sev >= 0.70
                news_keshik = _strict_ctx_bool(news_context.get("keshik_banks_active"))
                news_settlement_shifted = (
                    str(news_context.get("tehran_settlement_regime") or "").upper() == "SETTLEMENT_SHIFTED"
                )
                news_cbi_coin_auction = _strict_ctx_bool(news_context.get("cbi_coin_auction_flag"))
                news_cbi_gold_bar_auction = _strict_ctx_bool(news_context.get("cbi_gold_bar_auction_flag"))
                news_active_macro = _strict_ctx_bool(news_context.get("active_macro_release"))
        except Exception:
            news_ctx_applied = False
            news_l4_shock = False
            news_keshik = False
            news_settlement_shifted = False
            news_cbi_coin_auction = False
            news_cbi_gold_bar_auction = False
            news_active_macro = False

    active_flags_list: list[str] = []
    tol_terms: list[float] = []
    if news_l4_shock:
        active_flags_list.append("L4_BREAKING_SHOCK")
        news_offer_max_dev = max(news_offer_max_dev, 0.045)
        news_ext_offer_max_dev = max(news_ext_offer_max_dev, 0.060)
        news_trade_max_dev = max(news_trade_max_dev, 0.075)
        news_half_life_scale = min(news_half_life_scale, 0.50)
        tol_terms.append(0.0035)
        news_cap_extra = max(news_cap_extra, 0.0045)
    if news_active_macro:
        active_flags_list.append("ACTIVE_MACRO_RELEASE")
        news_offer_max_dev = max(news_offer_max_dev, 0.035)
        news_half_life_scale = min(news_half_life_scale, 0.65)
        tol_terms.append(0.0020)
        news_cap_extra = max(news_cap_extra, 0.0020)
    if news_settlement_shifted:
        active_flags_list.append("SETTLEMENT_SHIFTED")
        news_half_life_scale = min(news_half_life_scale, 0.60)
        news_low_date_half_life_sec = min(news_low_date_half_life_sec, int(7 * 86_400 * 0.50))
        news_stale_anchor_age_mult = max(news_stale_anchor_age_mult, 1.75)
        news_cross_settlement_stale_sec = min(news_cross_settlement_stale_sec, 600.0)
        tol_terms.append(0.0020)
        news_cap_extra = max(news_cap_extra, 0.0020)
    if news_keshik:
        active_flags_list.append("KESHIK_BANKS_ACTIVE")
        news_half_life_scale = min(news_half_life_scale, 0.75)
        news_low_date_half_life_sec = min(news_low_date_half_life_sec, int(7 * 86_400 * 0.70))
        news_stale_anchor_age_mult = max(news_stale_anchor_age_mult, 1.25)
        tol_terms.append(0.0010)
        news_cap_extra = max(news_cap_extra, 0.0015)
    if news_cbi_coin_auction:
        active_flags_list.append("CBI_COIN_AUCTION")
        news_low_date_half_life_sec = min(news_low_date_half_life_sec, int(7 * 86_400 * 0.50))
        news_half_life_scale = min(news_half_life_scale, 0.65)
        tol_terms.append(0.0015)
        news_cap_extra = max(news_cap_extra, 0.0015)
    if news_cbi_gold_bar_auction:
        active_flags_list.append("CBI_GOLD_BAR_AUCTION")
        news_half_life_scale = min(news_half_life_scale, 0.75)
        tol_terms.append(0.0010)
        news_cap_extra = max(news_cap_extra, 0.0010)
    if tol_terms:
        max_term = max(tol_terms)
        news_extra_tol = min(0.0045, max_term + 0.35 * (sum(tol_terms) - max_term))
    active_news_flags: tuple[str, ...] = tuple(active_flags_list)

    as_of = _utc(as_of_utc, name="coin_rate_as_of_utc")
    cache = _EngineQueryCache(connection, as_of)
    output: list[CoinRateEstimate] = []
    evaluation_order = ("IMAM", *(c for c in COIN_SPECS if c != "IMAM"))
    melted_carry = _causal_melted_carry_rel(connection, as_of=as_of)
    melted_dat_carry = (
        _causal_melted_day_after_carry_rel(
            connection,
            as_of=as_of,
            fallback_carry=melted_carry,
        )
        if "DAY_AFTER_TOMORROW" in requested_settlements
        else None
    )
    cash_tom_imam_carry = (
        _causal_coin_carry_rel(connection, as_of=as_of, code="IMAM")
        if "DAY_AFTER_TOMORROW" in requested_settlements
        else None
    )
    all_settlement_results: dict[str, dict[str, CoinRateEstimate]] = {}
    all_raw_estimates: dict[str, dict[str, tuple[float | None, float | None]]] = {}

    eval_settlements: list[str] = ["TOMORROW"]
    if "CASH" in requested_settlements:
        eval_settlements.append("CASH")
    if "DAY_AFTER_TOMORROW" in requested_settlements:
        eval_settlements.append("DAY_AFTER_TOMORROW")

    try:
        # Evaluate TOMORROW before CASH and DAY_AFTER_TOMORROW so stale/missing
        # cells can bridge cleanly via causal carry, while preserving output order.
        for settlement in eval_settlements:
            regime_payload = product_market_regime(
                detect_canonical_market_regime(connection, as_of, settlement)
            )
            regime = (
                str(regime_payload.get("label") or "UNKNOWN")
                if regime_payload.get("status") == "OBSERVED"
                else "UNKNOWN"
            )
            current = cache.melted(target=as_of, settlement=settlement)
            current_herat = (
                cache.herat(target=as_of, settlement=settlement)
                if current.value_project is not None
                else HeratPoint(None, None, 0.0, None, False)
            )
            settlement_results: dict[str, CoinRateEstimate] = {}
            base_bounds: dict[str, tuple[int, int]] = {}
            imam_live_rel_premium: float | None = None
            raw_estimates: dict[str, tuple[float | None, float | None]] = {}

            for code in evaluation_order:
                coefficient, low_date = COIN_SPECS[code]
                if current.value_project is None:
                    settlement_results[code] = CoinRateEstimate(
                        code,
                        settlement,
                        "NO_DATA",
                        None,
                        None,
                        None,
                        "NONE",
                        "ABSTAIN_NO_FRESH_MELTED",
                        None,
                        None,
                        None,
                        regime,
                        "NO_FRESH_MELTED",
                        news_ctx_applied=news_ctx_applied,
                        news_ctx_flags=active_news_flags,
                    )
                    raw_estimates[code] = (None, None)
                    continue

                intrinsic = current.value_project * coefficient
                if (
                    low_date
                    and settlement == "CASH"
                    and melted_carry is not None
                    and current.source_kind is not None
                    and "TOMORROW_CASH_BRIDGE" in current.source_kind
                ):
                    effective_low_intrinsic = intrinsic * (1.0 - melted_carry)
                elif (
                    low_date
                    and settlement == "DAY_AFTER_TOMORROW"
                    and melted_dat_carry is not None
                    and current.source_kind is not None
                    and "DAY_AFTER_BRIDGE" in current.source_kind
                ):
                    effective_low_intrinsic = intrinsic * (1.0 + melted_dat_carry)
                else:
                    effective_low_intrinsic = intrinsic
                estimate: float | None = None
                method = ""
                anchor_age: float | None = None
                structural_only = False
                herat_source: str | None = None
                herat_basis_relative: float | None = None
                herat_fallback = False

                candidates: list[_ImpliedAnchorCandidate] = []
                first_compatible_time: datetime | None = None
                incompatible_checked = 0

                max_lookback = (
                    _MAX_LOW_DATE_ANCHOR_AGE_SECONDS if low_date else _MAX_ANCHOR_AGE_SECONDS
                )
                cluster_window = (
                    _MAX_ANCHOR_AGE_SECONDS if code == "ONE_GRAM" else _CLUSTER_EXTENDED_WINDOW_SECONDS
                )
                cur_is_tomorrow = bool(
                    current.source_kind and "TOMORROW" in current.source_kind
                )
                cur_is_dat = _is_native_day_after_source(current.source_kind)
                for row, anchor_time in _coin_anchor_rows(
                    connection,
                    as_of=as_of,
                    code=code,
                    settlement=settlement,
                    earliest_event_utc=as_of - timedelta(seconds=max_lookback),
                    limit=64,
                ):
                    candidate_anchor_age = max(0.0, (as_of - anchor_time).total_seconds())
                    if low_date and candidate_anchor_age > _MAX_LOW_DATE_ANCHOR_AGE_SECONDS:
                        continue
                    if (
                        first_compatible_time is not None
                        and abs((first_compatible_time - anchor_time).total_seconds())
                        > cluster_window
                    ):
                        break
                    if not candidates and incompatible_checked >= 8:
                        break
                    anchor_melted = cache.melted(
                        target=anchor_time,
                        settlement=settlement,
                        knowledge_as_of=as_of,
                        preferred_source_kind=current.source_kind,
                    )
                    if anchor_melted.value_project is None:
                        incompatible_checked += 1
                        continue
                    if (
                        not current.fallback
                        and not anchor_melted.fallback
                        and _source_without_after_close_hold(current.source_kind)
                        != _source_without_after_close_hold(anchor_melted.source_kind)
                    ):
                        incompatible_checked += 1
                        continue

                    effective_anchor_melted = anchor_melted.value_project
                    if settlement == "DAY_AFTER_TOMORROW":
                        am_is_dat = _is_native_day_after_source(anchor_melted.source_kind)
                        if cur_is_dat != am_is_dat and melted_dat_carry is not None:
                            basis_factor = (
                                (1.0 - melted_dat_carry)
                                if (cur_is_dat and not am_is_dat)
                                else (1.0 + melted_dat_carry)
                            )
                            if basis_factor > 0:
                                effective_anchor_melted = anchor_melted.value_project / basis_factor
                    else:
                        am_is_tomorrow = bool(
                            anchor_melted.source_kind and "TOMORROW" in anchor_melted.source_kind
                        )
                        if cur_is_tomorrow != am_is_tomorrow and melted_carry is not None:
                            basis_factor = (
                                (1.0 - melted_carry)
                                if (cur_is_tomorrow and not am_is_tomorrow)
                                else (1.0 + melted_carry)
                            )
                            if basis_factor > 0:
                                effective_anchor_melted = anchor_melted.value_project / basis_factor

                    anchor_price = float(row["price_num"])
                    old_intrinsic = effective_anchor_melted * coefficient
                    raw_residual = anchor_price - old_intrinsic
                    if low_date:
                        residual = raw_residual * (0.5 ** (candidate_anchor_age / news_low_date_half_life_sec))
                        cand_method = "LOW_DATE_INTRINSIC_PLUS_DECAYED_SAME_SETTLEMENT_ANCHOR"
                    else:
                        scale_ratio = current.value_project / effective_anchor_melted
                        residual = 0.65 * raw_residual + 0.35 * raw_residual * scale_ratio
                        cand_method = "SAME_SETTLEMENT_COIN_ANCHOR_TRANSFER"

                    cand_est = intrinsic + residual
                    cand_herat_src: str | None = None
                    cand_herat_basis: float | None = None
                    cand_herat_fb = False

                    if current_herat.value_toman is not None:
                        anchor_herat = cache.herat(
                            target=anchor_time,
                            settlement=settlement,
                            knowledge_as_of=as_of,
                        )
                        if (
                            anchor_herat.value_toman is not None
                            and _source_without_after_close_hold(current_herat.source_kind)
                            == _source_without_after_close_hold(anchor_herat.source_kind)
                        ):
                            melted_change = current.value_project / effective_anchor_melted - 1.0
                            herat_change = current_herat.value_toman / anchor_herat.value_toman - 1.0
                            raw_basis = herat_change - melted_change
                            cand_herat_basis = max(-_HERAT_BASIS_MAX_ABS, min(_HERAT_BASIS_MAX_ABS, raw_basis))
                            cand_est += (
                                old_intrinsic
                                * _HERAT_CORRECTION_WEIGHT[settlement]
                                * cand_herat_basis
                            )
                            cand_herat_src = current_herat.source_kind
                            cand_herat_fb = current_herat.fallback or anchor_herat.fallback
                            cand_method += "_WITH_HERAT_BASIS_BRIDGE"

                    if first_compatible_time is None:
                        first_compatible_time = anchor_time
                    qty_raw = row["quantity_num"]
                    w_scale = _LOW_SEVERITY_WEIGHT_SCALE if bool(row["is_conditional"]) else 1.0
                    candidates.append(
                        _ImpliedAnchorCandidate(
                            anchor_price=anchor_price,
                            anchor_time=anchor_time,
                            anchor_age=candidate_anchor_age,
                            event_type=str(row["event_type"]),
                            side=str(row["side"] or "MID").upper(),
                            quantity=float(qty_raw) if qty_raw is not None and float(qty_raw) > 0 else 1.0,
                            source_code=str(row["source_code"] or ""),
                            implied_price=cand_est,
                            method=cand_method,
                            herat_source=cand_herat_src,
                            herat_basis_relative=cand_herat_basis,
                            herat_fallback=cand_herat_fb,
                            weight_scale=w_scale,
                        )
                    )
                    if len(candidates) >= 24:
                        break

                synthesized = _synthesize_anchor_book(
                    candidates,
                    code=code,
                    settlement=settlement,
                    offer_max_deviation=news_offer_max_dev,
                    extended_offer_max_deviation=news_ext_offer_max_dev,
                    trade_max_deviation=news_trade_max_dev,
                    half_life_scale=news_half_life_scale,
                )
                if synthesized is not None:
                    estimate, primary = synthesized
                    anchor_age = primary.anchor_age
                    method = primary.method
                    herat_source = primary.herat_source
                    herat_basis_relative = primary.herat_basis_relative
                    herat_fallback = primary.herat_fallback

                    if code == "IMAM" and anchor_age <= 900.0 and intrinsic > 0:
                        imam_live_rel_premium = estimate / intrinsic - 1.0
                    elif (
                        code in _CROSS_COIN_BETA
                        and anchor_age > _TRADE_PREFERENCE_MAX_LAG_SECONDS
                        and imam_live_rel_premium is not None
                    ):
                        imam_then_prem = _imam_relative_premium_at(
                            cache,
                            target_time=primary.anchor_time,
                            settlement=settlement,
                            knowledge_as_of=as_of,
                            current_melted=current,
                        )
                        if imam_then_prem is not None:
                            delta_prem = imam_live_rel_premium - imam_then_prem
                            gain = min(1.0, (anchor_age - 300.0) / 1800.0)
                            rel_adj = max(
                                -_CROSS_COIN_MAX_REL_ADJUSTMENT,
                                min(
                                    _CROSS_COIN_MAX_REL_ADJUSTMENT,
                                    gain * _CROSS_COIN_BETA[code] * delta_prem,
                                ),
                            )
                            estimate += intrinsic * rel_adj

                if settlement in {"CASH", "DAY_AFTER_TOMORROW"}:
                    tom_est, tom_age = all_raw_estimates.get("TOMORROW", {}).get(code, (None, None))
                    if tom_est is not None and (
                        tom_age is None or tom_age < (anchor_age if anchor_age is not None else 1e9)
                    ):
                        if settlement == "CASH":
                            coin_carry = _causal_coin_carry_rel(connection, as_of=as_of, code=code)
                            xset_est = (
                                tom_est * (1.0 - coin_carry)
                                if coin_carry is not None
                                else None
                            )
                            xset_method = "CROSS_SETTLEMENT_TOMORROW_TO_CASH_CARRY_BRIDGE"
                        else:
                            coin_carry = _causal_coin_day_after_carry_rel(
                                connection,
                                as_of=as_of,
                                code=code,
                                melted_dat_carry=melted_dat_carry,
                                cash_tom_carry=cash_tom_imam_carry,
                            )
                            xset_est = (
                                tom_est * (1.0 + coin_carry)
                                if coin_carry is not None
                                else None
                            )
                            xset_method = "CROSS_SETTLEMENT_TOMORROW_TO_DAY_AFTER_CARRY_BRIDGE"
                        if xset_est is not None:
                            if estimate is None and not low_date:
                                estimate = xset_est
                                anchor_age = tom_age
                                method = xset_method
                            elif estimate is None and low_date:
                                if tom_age is not None and tom_age <= _MAX_LOW_DATE_ANCHOR_AGE_SECONDS:
                                    estimate = (
                                        xset_est
                                        if settlement == "DAY_AFTER_TOMORROW"
                                        else 0.50 * effective_low_intrinsic + 0.50 * xset_est
                                    )
                                    method = "LOW_DATE_CARRY_BRIDGED_INTRINSIC"
                                    structural_only = True
                                else:
                                    estimate = effective_low_intrinsic
                                    method = "LOW_DATE_MELTED_INTRINSIC"
                                    structural_only = True
                            elif (
                                estimate is not None
                                and anchor_age is not None
                            ):
                                w_cross: float | None = None
                                if anchor_age > news_cross_settlement_stale_sec:
                                    excess = anchor_age - news_cross_settlement_stale_sec
                                    w_cross = min(0.65, (excess / (excess + 3600.0)) * 0.70)
                                    if tom_age is not None and tom_age > 3600.0:
                                        w_cross *= 0.4
                                    if code == "ONE_GRAM" and anchor_age > 3600.0:
                                        w_cross = max(w_cross, 0.65)
                                if settlement == "DAY_AFTER_TOMORROW" and estimate < tom_est:
                                    confirmed_backwardation = any(
                                        c.anchor_age <= 1800.0
                                        and (
                                            (c.event_type == "TRADE" and c.implied_price < tom_est)
                                            or (c.event_type != "TRADE" and c.side == "SELL" and c.implied_price < tom_est)
                                        )
                                        for c in candidates
                                    )
                                    if not confirmed_backwardation:
                                        w_inv = (
                                            0.85
                                            if anchor_age > news_cross_settlement_stale_sec
                                            else 0.70
                                        )
                                        if tom_age is not None and tom_age > 3600.0:
                                            w_inv *= 0.6
                                        w_cross = max(w_cross or 0.0, w_inv)
                                elif (
                                    settlement == "CASH"
                                    and estimate > tom_est
                                    and anchor_age > news_cross_settlement_stale_sec
                                ):
                                    confirmed_cash_premium = any(
                                        c.anchor_age <= 1800.0
                                        and (
                                            (c.event_type == "TRADE" and c.implied_price > tom_est)
                                            or (c.event_type != "TRADE" and c.side == "BUY" and c.implied_price > tom_est)
                                        )
                                        for c in candidates
                                    )
                                    if not confirmed_cash_premium:
                                        w_inv = 0.85
                                        if tom_age is not None and tom_age > 3600.0:
                                            w_inv *= 0.5
                                        w_cross = max(w_cross or 0.0, w_inv)
                                if w_cross is not None:
                                    estimate = (1.0 - w_cross) * estimate + w_cross * xset_est

                if estimate is None and code == "IMAM" and settlement == "CASH":
                    ime = _ime_imam_point(connection, as_of=as_of)
                    if ime is not None:
                        estimate = ime
                        method = "IME_IMAM_DIRECT_CASH_REFERENCE"
                if estimate is None and low_date:
                    estimate = effective_low_intrinsic
                    method = "LOW_DATE_MELTED_INTRINSIC"
                    structural_only = True
                if estimate is None:
                    settlement_results[code] = CoinRateEstimate(
                        code,
                        settlement,
                        "NO_DATA",
                        None,
                        None,
                        None,
                        "NONE",
                        "ABSTAIN_NO_SAFE_SAME_COMMODITY_ANCHOR",
                        current.source_kind,
                        current.age_seconds,
                        None,
                        regime,
                        "NO_SAFE_SAME_COMMODITY_ANCHOR",
                        news_ctx_applied=news_ctx_applied,
                        news_ctx_flags=active_news_flags,
                    )
                    raw_estimates[code] = (None, None)
                    continue
                if current.source_kind and current.source_kind.endswith(_AFTER_CLOSE_HOLD_SUFFIX):
                    method += _AFTER_CLOSE_HOLD_SUFFIX
                negative, positive = _tolerance(
                    point=current,
                    anchor_age=anchor_age,
                    regime=regime,
                    structural_only=structural_only,
                    herat_basis_relative=herat_basis_relative,
                    herat_fallback=herat_fallback,
                    commodity_code=code,
                    settlement_term=settlement,
                    news_extra_tolerance=news_extra_tol,
                    news_cap_extra=news_cap_extra,
                    news_stale_anchor_age_mult=news_stale_anchor_age_mult,
                    cross_settlement_min_stale_seconds=news_cross_settlement_stale_sec,
                )
                center = _round_project(estimate)
                lower = min(center, _round_project(estimate * (1.0 - negative)))
                upper = max(center, _round_project(estimate * (1.0 + positive)))
                if news_ctx_applied:
                    b_neg, b_pos = _tolerance(
                        point=current,
                        anchor_age=anchor_age,
                        regime=regime,
                        structural_only=structural_only,
                        herat_basis_relative=herat_basis_relative,
                        herat_fallback=herat_fallback,
                        commodity_code=code,
                        settlement_term=settlement,
                        news_extra_tolerance=0.0,
                        news_cap_extra=0.0,
                        news_stale_anchor_age_mult=1.0,
                        cross_settlement_min_stale_seconds=_CROSS_SETTLEMENT_MIN_STALE_SECONDS,
                    )
                    base_bounds[code] = (
                        min(center, _round_project(estimate * (1.0 - b_neg))),
                        max(center, _round_project(estimate * (1.0 + b_pos))),
                    )
                confidence = (
                    "HIGH"
                    if anchor_age is not None
                    and anchor_age <= _TRADE_PREFERENCE_MAX_LAG_SECONDS
                    and not current.fallback
                    else "MEDIUM" if not current.fallback else "LOW_PAPER_FALLBACK"
                )
                settlement_results[code] = CoinRateEstimate(
                    code,
                    settlement,
                    "ESTIMATED",
                    center,
                    lower,
                    upper,
                    confidence,
                    method,
                    current.source_kind,
                    current.age_seconds,
                    anchor_age,
                    regime,
                    herat_source=herat_source,
                    herat_basis_relative=herat_basis_relative,
                    news_ctx_applied=news_ctx_applied,
                    news_ctx_flags=active_news_flags,
                )
                raw_estimates[code] = (estimate, anchor_age)

            # Pairwise same-denomination non-overlap clamp (ONLY when news_context widened bounds)
            if news_ctx_applied and (
                news_extra_tol > 0.0
                or news_cap_extra > 0.0
                or news_stale_anchor_age_mult > 1.0
            ):
                for hi_code, lo_code in _SAME_DENOMINATION_NON_OVERLAP_PAIRS:
                    hi = settlement_results.get(hi_code)
                    lo = settlement_results.get(lo_code)
                    if (
                        hi is None
                        or lo is None
                        or hi.status != "ESTIMATED"
                        or lo.status != "ESTIMATED"
                        or hi.estimated_project_price is None
                        or lo.estimated_project_price is None
                        or hi.lower_project_price is None
                        or lo.upper_project_price is None
                        or hi_code not in base_bounds
                        or lo_code not in base_bounds
                        or hi.estimated_project_price <= lo.estimated_project_price
                    ):
                        continue
                    base_hi_lo, _ = base_bounds[hi_code]
                    _, base_lo_hi = base_bounds[lo_code]
                    base_gap = base_hi_lo - base_lo_hi
                    if base_gap > 0:
                        min_gap = min(200, base_gap)
                        if hi.lower_project_price - lo.upper_project_price < min_gap:
                            extra_room = max(0, base_gap - min_gap)
                            want_hi = max(0, base_hi_lo - hi.lower_project_price)
                            want_lo = max(0, lo.upper_project_price - base_lo_hi)
                            if want_hi + want_lo > extra_room and (want_hi + want_lo) > 0:
                                allow_hi = min(want_hi, int((extra_room * (want_hi / (want_hi + want_lo))) // 50) * 50)
                                allow_lo = min(want_lo, int((extra_room - allow_hi) // 50) * 50)
                                new_hi_lower = min(hi.estimated_project_price, base_hi_lo - allow_hi)
                                new_lo_upper = max(lo.estimated_project_price, base_lo_hi + allow_lo)
                                if new_hi_lower - new_lo_upper < min_gap:
                                    new_hi_lower, new_lo_upper = base_hi_lo, base_lo_hi
                                settlement_results[hi_code] = replace(hi, lower_project_price=new_hi_lower)
                                settlement_results[lo_code] = replace(lo, upper_project_price=new_lo_upper)
                    else:
                        new_hi_lower = min(hi.estimated_project_price, max(hi.lower_project_price, base_hi_lo))
                        new_lo_upper = max(lo.estimated_project_price, min(lo.upper_project_price, base_lo_hi))
                        if new_hi_lower != hi.lower_project_price:
                            settlement_results[hi_code] = replace(hi, lower_project_price=new_hi_lower)
                        if new_lo_upper != lo.upper_project_price:
                            settlement_results[lo_code] = replace(lo, upper_project_price=new_lo_upper)

            all_settlement_results[settlement] = settlement_results
            all_raw_estimates[settlement] = raw_estimates

        for settlement in requested_settlements:
            settlement_results = all_settlement_results[settlement]
            for code in COIN_SPECS:
                output.append(settlement_results[code])
    finally:
        cache.close()
    return output
