"""Deterministic, point-in-time coin ranges from canonical Market Store facts.

This is a conservative structural engine, not an LLM.  It estimates low-date
coins from melted gold and transfers a same-commodity coin anchor through the
observed underlying move.  All inputs retain source/form/settlement boundaries;
no USDT→Herat substitution or hidden Rial/Toman conversion is permitted.
"""

from __future__ import annotations

from dataclasses import dataclass, asdict
from datetime import datetime, time, timedelta, timezone
import math
import sqlite3
from statistics import median
from typing import Any, Iterable
from zoneinfo import ZoneInfo

from .market_contracts import normalize_utc
from .market_regime import detect_canonical_market_regime, product_market_regime
from .price_magnitude_policy import RIAL_PER_TOMAN, TRUE_IRT_MESGHAL_FLOOR
from .private_gold import filter_comparable_private_gold_physical_rows


COIN_RATE_ENGINE_VERSION = "coin-rate-engine-v9"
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
_MAX_ANCHOR_AGE_SECONDS = 7 * 86_400
_MAX_LOW_DATE_ANCHOR_AGE_SECONDS = 2 * 60 * 60
# A confirmed trade is stronger than an offer only while both describe the
# same recent market neighbourhood.  Without this bound, any trade in the
# seven-day retention window masks a much newer offer and transfers an obsolete
# premium into today's book.
_TRADE_PREFERENCE_MAX_LAG_SECONDS = 5 * 60
_HERAT_CORRECTION_WEIGHT = {"CASH": 0.35, "TOMORROW": 0.60}
_CLUSTER_CONSENSUS_WINDOW_SECONDS = 30 * 60
_CLUSTER_EXTENDED_WINDOW_SECONDS = 2 * 60 * 60
_OFFER_OUTLIER_MAX_DEVIATION = 0.025
_EXTENDED_OFFER_OUTLIER_MAX_DEVIATION = 0.035
_TRADE_OUTLIER_MAX_DEVIATION = 0.045
_ACTIVE_BOOK_HALF_LIFE_SECONDS = 150.0
_RECENT_TRADE_HALF_LIFE_SECONDS = 120.0
_ONE_SIDED_HALF_SPREAD_REL = 0.0007
_CROSS_COIN_BETA: dict[str, float] = {
    "BAHAR": 0.50,
    "HALF_BAHAR": 0.45,
    "QUARTER_BAHAR": 0.35,
}
_CROSS_COIN_MAX_REL_ADJUSTMENT = 0.015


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

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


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
    conditional_clause = "" if include_comparable_conditional else "AND is_conditional = 0"
    rows = list(
        connection.execute(
            f"""
            SELECT id, event_time_utc, available_at_utc, price_num, event_type,
                   side, quantity_num, source_code, is_conditional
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
        if include_comparable_conditional
        else rows
    )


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
    else:
        policies = (
            ("MELTED_GOLD_PRIVATE", ("TOMORROW",), ("PHYSICAL",), "PRIVATE_PHYSICAL_TOMORROW", False, 900),
            ("MELTED_GOLD_PRIVATE", ("TOMORROW",), ("PAPER_NORMAL",), "PRIVATE_PAPER_TOMORROW", True, 180),
            ("MELTED_GOLD_FLOW", ("TOMORROW",), ("PAPER_NORMAL",), "PUBLIC_PAPER_TOMORROW", True, 180),
            ("MELTED_GOLD_AGGREGATE", ("UNKNOWN",), ("PAPER_NORMAL",), "PUBLIC_PAPER_UNSPECIFIED_TOMORROW_BRIDGE", True, 180),
        )

    # The private channel's closed normal-paper minute is already weighted by
    # verified trade/offer evidence. A single physical bid must not override
    # it just because that bid was the newest message. Keep genuine physical
    # trades authoritative while this minute reference is fresh; otherwise
    # use the minute itself, without mixing it with its constituent raw rows.
    paper_policies = [p for p in policies if p[0] == "MELTED_GOLD_PRIVATE" and p[2] == ("PAPER_NORMAL",)]
    for instrument, terms, forms, label, fallback, maximum_age in paper_policies:
        minute_rows = _rows(
            connection, as_of=as_of, instrument=instrument,
            settlement_terms=terms, trade_forms=forms,
            price_unit="TOMAN_PER_MESGHAL_750", event_types=("QUOTE",),
            source_codes=("PRIVATE_GOLD_PAPER_MINUTE",),
            earliest_event_utc=as_of - timedelta(seconds=maximum_age + 3600),
            knowledge_as_of=knowledge_as_of,
        )
        paper = _robust_project_point(
            minute_rows[:1], as_of=as_of, source_kind=label,
            fallback=fallback, maximum_age=maximum_age,
        )
        if paper.value_project is None:
            continue
        physical_policy = policies[0]
        physical_trades = _rows(
            connection, as_of=as_of, instrument=physical_policy[0],
            settlement_terms=physical_policy[1], trade_forms=physical_policy[2],
            price_unit="TOMAN_PER_MESGHAL_750",
            source_codes=("PRIVATE_GOLD_CHANNEL",),
            earliest_event_utc=as_of - timedelta(seconds=_TRADE_PREFERENCE_MAX_LAG_SECONDS + 3600),
            include_comparable_conditional=True, knowledge_as_of=knowledge_as_of,
        )
        physical = _robust_project_point(
            [row for row in physical_trades if row["event_type"] == "TRADE"],
            as_of=as_of, source_kind=physical_policy[3],
            fallback=False, maximum_age=_TRADE_PREFERENCE_MAX_LAG_SECONDS,
        )
        return physical if physical.value_project is not None else paper

    # UNKNOWN settlement from the aggregate physical feed remains observable,
    # but cannot establish a cash basis. Only explicit settled books or the
    # labelled paper bridges above can drive coin estimates.
    for instrument, terms, forms, label, fallback, maximum_age in policies:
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
    rows = _rows(
        connection,
        as_of=as_of,
        instrument="COIN_" + code,
        settlement_terms=(settlement,),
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


class _EngineQueryCache:
    """Per-evaluation point-in-time memoizer avoiding repeated SQLite queries."""

    def __init__(self, connection: sqlite3.Connection, as_of: datetime) -> None:
        self.connection = connection
        self.as_of = as_of
        self._melted: dict[tuple[int, str, int], MeltedPoint] = {}
        self._herat: dict[tuple[int, str, int], HeratPoint] = {}

    def close(self) -> None:
        return

    def melted(
        self,
        *,
        target: datetime,
        settlement: str,
        knowledge_as_of: datetime | None = None,
    ) -> MeltedPoint:
        eff_knowledge = knowledge_as_of or target
        age = (self.as_of - target).total_seconds()
        bucket = int(target.timestamp()) if age < 60 else (int(target.timestamp()) // 30) * 30
        key = (bucket, settlement, int(eff_knowledge.timestamp()))
        cached = self._melted.get(key)
        if cached is not None:
            return cached
        val = _melted_point(
            self.connection,
            as_of=target,
            settlement=settlement,
            knowledge_as_of=knowledge_as_of,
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


def _filter_consensus_outliers(
    candidates: list[_ImpliedAnchorCandidate],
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
            if abs(c.implied_price - center) / center <= _OFFER_OUTLIER_MAX_DEVIATION
        )
        filtered = [
            c
            for c in candidates
            if (
                (newest_dt - c.anchor_time).total_seconds() > _CLUSTER_CONSENSUS_WINDOW_SECONDS
                or (
                    c.event_type == "TRADE"
                    and (
                        inliers_30m < 3
                        or abs(c.implied_price - center) / center <= _TRADE_OUTLIER_MAX_DEVIATION
                    )
                )
                or (
                    c.event_type != "TRADE"
                    and abs(c.implied_price - center) / center <= _OFFER_OUTLIER_MAX_DEVIATION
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
            or abs(c.implied_price - center_2h) / center_2h <= _EXTENDED_OFFER_OUTLIER_MAX_DEVIATION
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
        w = decay * size_factor
        num += w * item.implied_price
        den += w
    return (num / den if den > 0 else items[0].implied_price), den


def _synthesize_anchor_book(
    candidates: list[_ImpliedAnchorCandidate],
) -> tuple[float, _ImpliedAnchorCandidate] | None:
    accepted = _filter_consensus_outliers(candidates)
    if not accepted:
        return None
    newest_time = max(c.anchor_time for c in accepted)
    preference_floor = newest_time - timedelta(seconds=_TRADE_PREFERENCE_MAX_LAG_SECONDS)
    recent = [c for c in accepted if c.anchor_time >= preference_floor]
    if not recent:
        primary = max(accepted, key=lambda c: c.anchor_time)
        return primary.implied_price, primary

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
                half_life_seconds=_ACTIVE_BOOK_HALF_LIFE_SECONDS,
            )
            ask_v, ws = _weighted_implied(
                post_sells,
                reference_time=newest_time,
                half_life_seconds=_ACTIVE_BOOK_HALF_LIFE_SECONDS,
            )
            imb = max(0.30, min(0.70, wb / (wb + ws))) if (wb + ws) > 0 else 0.5
            micro = imb * ask_v + (1.0 - imb) * bid_v if bid_v <= ask_v else 0.5 * (bid_v + ask_v)
            return 0.80 * trade_est + 0.20 * micro, primary
        return trade_est, primary

    primary = recent_offers[0]
    buys = [c for c in recent_offers if c.side == "BUY"]
    sells = [c for c in recent_offers if c.side == "SELL"]
    if buys and sells:
        bid_est, wb = _weighted_implied(
            buys,
            reference_time=newest_time,
            half_life_seconds=_ACTIVE_BOOK_HALF_LIFE_SECONDS,
        )
        ask_est, ws = _weighted_implied(
            sells,
            reference_time=newest_time,
            half_life_seconds=_ACTIVE_BOOK_HALF_LIFE_SECONDS,
        )
        if bid_est <= ask_est and (ask_est - bid_est) / ask_est <= 0.025:
            imb = max(0.30, min(0.70, wb / (wb + ws))) if (wb + ws) > 0 else 0.5
            return imb * ask_est + (1.0 - imb) * bid_est, primary
        return 0.5 * (bid_est + ask_est), primary

    if buys and not sells and all(c.source_code in {"GROUP_1", "GROUP_2"} for c in buys):
        bid_est, _ = _weighted_implied(
            buys,
            reference_time=newest_time,
            half_life_seconds=_ACTIVE_BOOK_HALF_LIFE_SECONDS,
        )
        return bid_est * (1.0 + _ONE_SIDED_HALF_SPREAD_REL), primary

    if sells and not buys and all(c.source_code in {"GROUP_1", "GROUP_2"} for c in sells):
        ask_est, _ = _weighted_implied(
            sells,
            reference_time=newest_time,
            half_life_seconds=_ACTIVE_BOOK_HALF_LIFE_SECONDS,
        )
        return ask_est * (1.0 - _ONE_SIDED_HALF_SPREAD_REL), primary

    avg_est, _ = _weighted_implied(
        recent_offers,
        reference_time=newest_time,
        half_life_seconds=_ACTIVE_BOOK_HALF_LIFE_SECONDS,
    )
    return avg_est, primary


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
) -> tuple[float, float]:
    base = 0.005 if anchor_age is not None else (0.006 if structural_only else 0.011)
    source_extra = min(0.004, point.spread_relative + (0.002 if point.fallback else 0.0))
    # A held closing quote is deliberately less precise than a live quote.
    # Widen both sides while the hard product guard independently remains
    # fail-open because it evaluates the effective underlying age.
    after_close_extra = (
        0.004
        if point.source_kind and point.source_kind.endswith(_AFTER_CLOSE_HOLD_SUFFIX)
        else 0.0
    )
    age_extra = min(0.006, max(0.0, (anchor_age or 0.0) - 300.0) / 86_400.0 * 0.001)
    directional = 0.003 if regime in {"UP", "DOWN"} else 0.005 if regime == "VOLATILE" else 0.0
    herat_extra = 0.0
    if herat_basis_relative is not None:
        herat_extra = min(0.003, abs(herat_basis_relative) * 0.25 + (0.001 if herat_fallback else 0.0))
    lower = min(0.022, base + source_extra + age_extra + herat_extra + after_close_extra + (directional if regime == "DOWN" else 0.0))
    upper = min(0.022, base + source_extra + age_extra + herat_extra + after_close_extra + (directional if regime == "UP" else 0.0))
    if regime == "VOLATILE":
        lower = upper = min(0.024, base + source_extra + age_extra + herat_extra + after_close_extra + directional)
    return lower, upper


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
    rows = _rows(
        cache.connection,
        as_of=target_time,
        instrument="COIN_IMAM",
        settlement_terms=(settlement,),
        trade_forms=("PHYSICAL",),
        price_unit="PROJECT_THOUSAND_TOMAN",
        event_types=("TRADE", "OFFER"),
        earliest_event_utc=target_time - timedelta(seconds=900),
        knowledge_as_of=knowledge_as_of,
    )
    if not rows:
        return None
    sample_prices: list[float] = []
    anchor_dt: datetime | None = None
    for row in rows[:8]:
        dt = _utc(str(row["event_time_utc"]), name="coin_anchor_event_time_utc")
        if (target_time - dt).total_seconds() < 0 or (target_time - dt).total_seconds() > 900:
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


def build_coin_rate_estimates(connection: sqlite3.Connection, *, as_of_utc: datetime | str) -> list[CoinRateEstimate]:
    """Build ranges from facts known at ``as_of``; no write or network side effect."""

    as_of = _utc(as_of_utc, name="coin_rate_as_of_utc")
    cache = _EngineQueryCache(connection, as_of)
    output: list[CoinRateEstimate] = []
    evaluation_order = ("IMAM", *(c for c in COIN_SPECS if c != "IMAM"))

    try:
        for settlement in _SETTLEMENTS:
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
            imam_live_rel_premium: float | None = None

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
                    )
                    continue

                intrinsic = current.value_project * coefficient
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
                for row, anchor_time in _coin_anchor_rows(
                    connection,
                    as_of=as_of,
                    code=code,
                    settlement=settlement,
                    earliest_event_utc=as_of - timedelta(seconds=max_lookback),
                    limit=32,
                ):
                    candidate_anchor_age = max(0.0, (as_of - anchor_time).total_seconds())
                    if low_date and candidate_anchor_age > _MAX_LOW_DATE_ANCHOR_AGE_SECONDS:
                        continue
                    if (
                        first_compatible_time is not None
                        and abs((first_compatible_time - anchor_time).total_seconds())
                        > _CLUSTER_EXTENDED_WINDOW_SECONDS
                    ):
                        break
                    if not candidates and incompatible_checked >= 4:
                        break
                    anchor_melted = cache.melted(
                        target=anchor_time,
                        settlement=settlement,
                        knowledge_as_of=as_of,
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

                    anchor_price = float(row["price_num"])
                    old_intrinsic = anchor_melted.value_project * coefficient
                    raw_residual = anchor_price - old_intrinsic
                    if low_date:
                        residual = raw_residual * (0.5 ** (candidate_anchor_age / (7 * 86_400)))
                        cand_method = "LOW_DATE_INTRINSIC_PLUS_DECAYED_SAME_SETTLEMENT_ANCHOR"
                    else:
                        scale_ratio = current.value_project / anchor_melted.value_project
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
                            melted_change = current.value_project / anchor_melted.value_project - 1.0
                            herat_change = current_herat.value_toman / anchor_herat.value_toman - 1.0
                            cand_herat_basis = herat_change - melted_change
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
                        )
                    )
                    if len(candidates) >= 9:
                        break

                synthesized = _synthesize_anchor_book(candidates)
                if synthesized is not None:
                    estimate, primary = synthesized
                    anchor_age = primary.anchor_age
                    method = primary.method
                    herat_source = primary.herat_source
                    herat_basis_relative = primary.herat_basis_relative
                    herat_fallback = primary.herat_fallback

                    if code == "IMAM" and anchor_age <= 180.0 and intrinsic > 0:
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

                if estimate is None and code == "IMAM" and settlement == "CASH":
                    ime = _ime_imam_point(connection, as_of=as_of)
                    if ime is not None:
                        estimate = ime
                        method = "IME_IMAM_DIRECT_CASH_REFERENCE"
                if estimate is None and low_date:
                    estimate = intrinsic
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
                    )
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
                )
                center = _round_project(estimate)
                lower = min(center, _round_project(estimate * (1.0 - negative)))
                upper = max(center, _round_project(estimate * (1.0 + positive)))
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
                )

            for code in COIN_SPECS:
                output.append(settlement_results[code])
    finally:
        cache.close()
    return output
