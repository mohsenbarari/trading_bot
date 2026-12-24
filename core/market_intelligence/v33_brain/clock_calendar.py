"""Exact Jalali conversion and native Tehran/Herat/XAU calendars (Stage 0).

The Jalali implementation uses the official 33-year arithmetic cycle (not the
deviating Birashk 2820-year cycle), so 1403 is leap while 1404 and 1405 are
common and Nowruz lands on the observed Gregorian boundaries.

All venue logic is pure arithmetic over ``datetime``/``timezone``; no external
calendar package, database or network call is used.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta, timezone
from types import MappingProxyType
from typing import Any
from zoneinfo import ZoneInfo

# ``P2-01``: an IANA timezone correctly applies the historical ``+04:30`` DST
# offset (pre-2023) and the post-abolition ``+03:30`` fixed offset (2023+).
# Never call ``TEHRAN_TZ.utcoffset(None)``: always pass a datetime or rely on a
# ``datetime(..., tzinfo=TEHRAN_TZ)`` instance.
TEHRAN_TZ = ZoneInfo("Asia/Tehran")
NY_TZ = ZoneInfo("America/New_York")
UTC_TZ = timezone.utc
BAR_SECONDS = 300

VENUE_TEHRAN_ABSHODEH = "TEHRAN_ABSHODEH"
VENUE_HERAT_FX = "HERAT_FX"
VENUE_GLOBAL_XAU = "GLOBAL_XAU"

VENUE_ALIASES = {
    "TEHRAN_ABSHODEH": VENUE_TEHRAN_ABSHODEH,
    "TEHRAN": VENUE_TEHRAN_ABSHODEH,
    "ABSHODEH": VENUE_TEHRAN_ABSHODEH,
    "HERAT_FX": VENUE_HERAT_FX,
    "HERAT": VENUE_HERAT_FX,
    "GLOBAL_XAU": VENUE_GLOBAL_XAU,
    "XAU": VENUE_GLOBAL_XAU,
    "XAUUSD": VENUE_GLOBAL_XAU,
}

STATUS_OPEN = "OPEN"
STATUS_CLOSED = "CLOSED"
STATUS_EARLY_CLOSE = "EARLY_CLOSE"
STATUS_REOPEN_TRANSITION = "REOPEN_TRANSITION"
VENUE_STATUSES = (
    STATUS_OPEN,
    STATUS_CLOSED,
    STATUS_EARLY_CLOSE,
    STATUS_REOPEN_TRANSITION,
)


def normalize_venue(venue: str) -> str:
    try:
        return VENUE_ALIASES[venue]
    except KeyError as exc:
        raise ValueError(f"unknown venue {venue!r}") from exc


def _require_int(value: Any, name: str, *, min_value: int | None = None) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"{name} must be an int")
    if min_value is not None and value < min_value:
        raise ValueError(f"{name} must be >= {min_value}")
    return value


# ---------------------------------------------------------------------------
# Exact Gregorian <-> Jalali conversion (official 33-year cycle)
# ---------------------------------------------------------------------------


def gregorian_to_jalali(year: int, month: int, day: int) -> tuple[int, int, int]:
    """Convert a Gregorian calendar date to the official Jalali date."""

    date(year, month, day)  # validates Gregorian input
    g_d_m = (0, 31, 59, 90, 120, 151, 181, 212, 243, 273, 304, 334)
    gy = year
    if gy > 1600:
        jy = 979
        gy -= 1600
    else:
        jy = 0
        gy -= 621
    gy2 = gy + 1 if month > 2 else gy
    days = (
        365 * gy
        + (gy2 + 3) // 4
        - (gy2 + 99) // 100
        + (gy2 + 399) // 400
        - 80
        + day
        + g_d_m[month - 1]
    )
    jy += 33 * (days // 12053)
    days %= 12053
    jy += 4 * (days // 1461)
    days %= 1461
    if days > 365:
        jy += (days - 1) // 365
        days = (days - 1) % 365
    if days < 186:
        jm = 1 + days // 31
        jd = 1 + days % 31
    else:
        jm = 7 + (days - 186) // 30
        jd = 1 + (days - 186) % 30
    return jy, jm, jd


def jalali_to_gregorian(year: int, month: int, day: int) -> tuple[int, int, int]:
    """Convert an official Jalali date to Gregorian, rejecting invalid dates."""

    if not (1 <= month <= 12):
        raise ValueError(f"invalid Jalali month {month}")
    if not (1 <= day <= 31):
        raise ValueError(f"invalid Jalali day {day}")
    jy, jm, jd = year, month, day
    if jy > 979:
        gy = 1600
        jy -= 979
    else:
        gy = 621
    days = (
        365 * jy
        + (jy // 33) * 8
        + (((jy % 33) + 3) // 4)
        + 78
        + jd
        + ((jm - 1) * 31 if jm < 7 else (jm - 7) * 30 + 186)
    )
    gy += 400 * (days // 146097)
    days %= 146097
    if days > 36524:
        days -= 1
        gy += 100 * (days // 36524)
        days %= 36524
        if days >= 365:
            days += 1
    gy += 4 * (days // 1461)
    days %= 1461
    if days > 365:
        gy += (days - 1) // 365
        days = (days - 1) % 365
    gd = days + 1
    leap = (gy % 4 == 0 and gy % 100 != 0) or gy % 400 == 0
    month_lengths = (
        0,
        31,
        29 if leap else 28,
        31,
        30,
        31,
        30,
        31,
        31,
        30,
        31,
        30,
        31,
    )
    gm = 0
    while gm < 13 and gd > month_lengths[gm]:
        gd -= month_lengths[gm]
        gm += 1
    result = (gy, gm, gd)
    if gregorian_to_jalali(*result) != (year, month, day):
        raise ValueError(f"invalid Jalali date {year}-{month:02d}-{day:02d}")
    return result


def jalali_date(year: int, month: int, day: int) -> date:
    return date(*jalali_to_gregorian(year, month, day))


def is_jalali_leap_year(year: int) -> bool:
    if isinstance(year, bool) or not isinstance(year, int):
        raise TypeError("Jalali year must be an int")
    start = jalali_date(year, 1, 1)
    end = jalali_date(year + 1, 1, 1)
    return (end - start).days == 366


def jalali_month_length(year: int, month: int) -> int:
    if not (1 <= month <= 12):
        raise ValueError(f"invalid Jalali month {month}")
    if month <= 6:
        return 31
    if month <= 11:
        return 30
    return 30 if is_jalali_leap_year(year) else 29


def jalali_of_gregorian_date(value: date) -> tuple[int, int, int]:
    return gregorian_to_jalali(value.year, value.month, value.day)


# ---------------------------------------------------------------------------
# One-time bar start -> close conversion
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class BarStart:
    """A bar *start* epoch, explicitly distinct from a closed-bar epoch."""

    start_epoch: int
    venue: str = ""

    def __post_init__(self) -> None:
        _require_int(self.start_epoch, "start_epoch", min_value=0)


@dataclass(frozen=True)
class ClosedBar:
    """A converted 5-minute bar whose ``close_epoch`` is authoritative."""

    start_epoch: int
    close_epoch: int
    venue: str = ""

    def __post_init__(self) -> None:
        _require_int(self.start_epoch, "start_epoch", min_value=0)
        _require_int(self.close_epoch, "close_epoch", min_value=0)
        if self.close_epoch != self.start_epoch + BAR_SECONDS:
            raise ValueError(
                "close_epoch must equal start_epoch + 300; bar conversion is one-time"
            )

    @classmethod
    def from_start(
        cls, bar_start: int | BarStart, *, venue: str = ""
    ) -> "ClosedBar":
        if isinstance(bar_start, ClosedBar):
            raise TypeError(
                "ClosedBar is already converted; bar start -> close is one-time"
            )
        if isinstance(bar_start, BarStart):
            start = bar_start.start_epoch
            venue = bar_start.venue or venue
        else:
            start = bar_start
        return cls(start_epoch=start, close_epoch=bar_start_to_close_epoch(start), venue=venue)


def bar_start_to_close_epoch(bar_start_epoch: int) -> int:
    """Exactly one conversion: ``bar_start_epoch + 300``."""

    if isinstance(bar_start_epoch, (ClosedBar, BarStart)):
        raise TypeError(
            "bar_start_to_close_epoch accepts an int start only; ClosedBar is final"
        )
    _require_int(bar_start_epoch, "bar_start_epoch", min_value=0)
    return bar_start_epoch + BAR_SECONDS


# ---------------------------------------------------------------------------
# Independent native venue calendars
# ---------------------------------------------------------------------------


def _normalize_jalali_dates(
    values: Iterable[tuple[int, int, int]], name: str
) -> frozenset[tuple[int, int, int]]:
    normalized: set[tuple[int, int, int]] = set()
    for item in values:
        if not isinstance(item, tuple) or len(item) != 3:
            raise TypeError(f"{name} entries must be (year, month, day) tuples")
        jy, jm, jd = item
        jalali_to_gregorian(jy, jm, jd)  # validates the Jalali date
        normalized.add((int(jy), int(jm), int(jd)))
    return frozenset(normalized)


def _normalize_early_closes(
    values: Mapping[tuple[int, int, int], Any],
    name: str,
    *,
    open_minutes: int = 0,
) -> Mapping[tuple[int, int, int], int]:
    normalized: dict[tuple[int, int, int], int] = {}
    for key, value in dict(values).items():
        if not isinstance(key, tuple) or len(key) != 3:
            raise TypeError(f"{name} keys must be (year, month, day) tuples")
        jy, jm, jd = key
        jalali_to_gregorian(jy, jm, jd)
        if isinstance(value, tuple) and len(value) == 2:
            hour, minute = value
            if (
                isinstance(hour, bool)
                or not isinstance(hour, int)
                or isinstance(minute, bool)
                or not isinstance(minute, int)
            ):
                raise ValueError(f"{name} (hour, minute) must be integers")
            if not (0 <= hour <= 23) or not (0 <= minute <= 59):
                raise ValueError(f"{name} (hour, minute) out of range")
        elif not isinstance(value, bool) and isinstance(value, int):
            # ``P2-02``: a raw minute count must be strictly inside a day.
            # ``1440`` (and therefore ``(24, 0)``) is explicitly rejected.
            if not (0 < value < 24 * 60):
                raise ValueError(f"{name} close must be strictly inside a day")
            hour, minute = divmod(value, 60)
        else:
            raise TypeError(f"{name} values must be (hour, minute) or minutes")
        minutes = int(hour) * 60 + int(minute)
        if not (open_minutes < minutes < 24 * 60):
            raise ValueError(
                f"{name} close must be after open ({open_minutes}m) and before end of day"
            )
        normalized[(int(jy), int(jm), int(jd))] = minutes
    return MappingProxyType(dict(sorted(normalized.items())))


@dataclass(frozen=True)
class CalendarConfig:
    """Independent holiday/early-close configuration for the three venues."""

    tehran_holidays: frozenset[tuple[int, int, int]] = frozenset()
    herat_holidays: frozenset[tuple[int, int, int]] = frozenset()
    tehran_early_closes: Mapping[tuple[int, int, int], int] = field(
        default_factory=dict
    )
    herat_early_closes: Mapping[tuple[int, int, int], int] = field(
        default_factory=dict
    )
    xau_holidays: frozenset[date] = frozenset()
    calendar_version: str = "v32-native-1"

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "tehran_holidays",
            _normalize_jalali_dates(self.tehran_holidays, "tehran_holidays"),
        )
        object.__setattr__(
            self,
            "herat_holidays",
            _normalize_jalali_dates(self.herat_holidays, "herat_holidays"),
        )
        object.__setattr__(
            self,
            "tehran_early_closes",
            _normalize_early_closes(
                self.tehran_early_closes, "tehran_early_closes", open_minutes=9 * 60
            ),
        )
        object.__setattr__(
            self,
            "herat_early_closes",
            _normalize_early_closes(
                self.herat_early_closes, "herat_early_closes", open_minutes=8 * 60 + 30
            ),
        )
        holidays = set()
        for value in self.xau_holidays:
            if not isinstance(value, date) or isinstance(value, datetime):
                raise TypeError("xau_holidays entries must be date instances")
            holidays.add(value)
        object.__setattr__(self, "xau_holidays", frozenset(holidays))
        if not isinstance(self.calendar_version, str) or not self.calendar_version:
            raise ValueError("calendar_version must be a non-empty string")


DEFAULT_XAU_HOLIDAYS: frozenset[date] = frozenset(
    [
        *(
            date(year, month, day)
            for year in range(2024, 2031)
            for month, day in ((1, 1), (12, 25))
        ),
        # Good Friday full-day global XAU closures (2024-2030).
        date(2024, 3, 29),
        date(2025, 4, 18),
        date(2026, 4, 3),
        date(2027, 3, 26),
        date(2028, 4, 14),
        date(2029, 3, 30),
        date(2030, 4, 19),
    ]
)
DEFAULT_CALENDAR_CONFIG = CalendarConfig(xau_holidays=DEFAULT_XAU_HOLIDAYS)


@dataclass(frozen=True)
class VenueSession:
    """One contiguous open interval ``[start_epoch, end_epoch)``."""

    venue: str
    start_epoch: int
    end_epoch: int
    early_close: bool


def _jalali_key(local_dt: datetime) -> tuple[int, int, int]:
    return gregorian_to_jalali(local_dt.year, local_dt.month, local_dt.day)


def _session_bounds(
    start: datetime, end_minutes: int, early_close: bool, venue: str
) -> VenueSession:
    # ``P2-02``: a session must end strictly inside the day and strictly after open.
    if not (0 <= end_minutes < 24 * 60):
        raise ValueError(f"session end minutes must be within a day, got {end_minutes}")
    end = datetime.combine(
        start.date(),
        time(end_minutes // 60, end_minutes % 60),
        tzinfo=start.tzinfo,
    )
    session = VenueSession(
        venue=venue,
        start_epoch=int(start.timestamp()),
        end_epoch=int(end.timestamp()),
        early_close=early_close,
    )
    if session.end_epoch <= session.start_epoch:
        raise ValueError("session end_epoch must be strictly after start_epoch")
    return session


def _domestic_session(
    local_dt: datetime, config: CalendarConfig, *, tehran: bool
) -> VenueSession | None:
    jalali = _jalali_key(local_dt)
    weekday = local_dt.weekday()  # Monday=0 ... Friday=4
    if tehran:
        if jalali in config.tehran_holidays or weekday == 4:
            return None
        minutes = config.tehran_early_closes.get(jalali, 22 * 60)
        early = jalali in config.tehran_early_closes
        start = datetime.combine(local_dt.date(), time(9, 0), tzinfo=TEHRAN_TZ)
        return _session_bounds(start, minutes, early, VENUE_TEHRAN_ABSHODEH)
    if jalali in config.herat_holidays:
        return None
    if weekday == 4:  # Friday session closes at 13:00
        minutes, early = 13 * 60, True
    elif weekday == 3:  # Thursday early close at 17:30
        minutes, early = 17 * 60 + 30, True
    else:
        minutes, early = 21 * 60, False
    if jalali in config.herat_early_closes:
        minutes = config.herat_early_closes[jalali]
        early = True
    start = datetime.combine(local_dt.date(), time(8, 30), tzinfo=TEHRAN_TZ)
    return _session_bounds(start, minutes, early, VENUE_HERAT_FX)


def _xau_session(epoch: int, config: CalendarConfig) -> VenueSession | None:
    """DST-aware weekly XAU session: Sun 18:00 ET -> Fri 17:00 ET."""

    et_dt = datetime.fromtimestamp(epoch, NY_TZ)
    if et_dt.date() in config.xau_holidays:
        return None
    weekday = et_dt.weekday()
    wall = et_dt.time()
    if weekday == 5:  # Saturday
        return None
    if weekday == 6:  # Sunday before 18:00 ET
        if wall < time(18, 0):
            return None
        start_date = et_dt.date()
    elif weekday == 4 and wall >= time(17, 0):  # Friday after close
        return None
    else:
        days_since_sunday = (weekday + 1) % 7
        start_date = et_dt.date() - timedelta(days=days_since_sunday)
    end_date = start_date + timedelta(days=5)
    # If a weekday/Sunday holiday occurred between the prior Sunday and today,
    # reopen begins at 00:00 ET on the day after the latest such holiday (matching
    # the full-day holiday closure above) so reopen transitions and first-bar guards fire.
    effective_start_date = start_date
    start_wall = time(18, 0)
    probe = et_dt.date() - timedelta(days=1)
    while probe >= start_date:
        if probe in config.xau_holidays:
            effective_start_date = probe + timedelta(days=1)
            start_wall = time(0, 0)
            break
        probe -= timedelta(days=1)
    start = datetime.combine(effective_start_date, start_wall, tzinfo=NY_TZ)
    end = datetime.combine(end_date, time(17, 0), tzinfo=NY_TZ)
    session = VenueSession(
        venue=VENUE_GLOBAL_XAU,
        start_epoch=int(start.timestamp()),
        end_epoch=int(end.timestamp()),
        early_close=False,
    )
    if session.start_epoch <= epoch < session.end_epoch:
        return session
    return None


def session_for_epoch(
    venue: str, epoch: int, config: CalendarConfig | None = None
) -> VenueSession | None:
    venue = normalize_venue(venue)
    _require_int(epoch, "epoch", min_value=0)
    config = config or DEFAULT_CALENDAR_CONFIG
    if venue == VENUE_GLOBAL_XAU:
        return _xau_session(epoch, config)
    local_dt = datetime.fromtimestamp(epoch, TEHRAN_TZ)
    session = _domestic_session(local_dt, config, tehran=venue == VENUE_TEHRAN_ABSHODEH)
    if session is None or not (session.start_epoch <= epoch < session.end_epoch):
        return None
    return session


def is_venue_open_at(
    venue: str, epoch: int, config: CalendarConfig | None = None
) -> bool:
    return session_for_epoch(venue, epoch, config) is not None


@dataclass(frozen=True)
class VenueInstant:
    """Classification of one venue at one exact instant."""

    venue: str
    epoch: int
    status: str
    is_open: bool
    new_trade_available: bool
    session_start_epoch: int | None
    session_close_epoch: int | None
    early_close: bool
    calendar_version: str
    first_completed_bar_available: bool = True


def classify_venue_instant(
    venue: str, epoch: int, config: CalendarConfig | None = None
) -> VenueInstant:
    venue = normalize_venue(venue)
    config = config or DEFAULT_CALENDAR_CONFIG
    session = session_for_epoch(venue, epoch, config)
    if session is None:
        return VenueInstant(
            venue=venue,
            epoch=epoch,
            status=STATUS_CLOSED,
            is_open=False,
            new_trade_available=False,
            session_start_epoch=None,
            session_close_epoch=None,
            early_close=False,
            calendar_version=config.calendar_version,
            first_completed_bar_available=False,
        )
    if epoch < session.start_epoch + BAR_SECONDS:
        status = STATUS_REOPEN_TRANSITION
    elif session.early_close:
        status = STATUS_EARLY_CLOSE
    else:
        status = STATUS_OPEN
    return VenueInstant(
        venue=venue,
        epoch=epoch,
        status=status,
        is_open=True,
        new_trade_available=True,
        session_start_epoch=session.start_epoch,
        session_close_epoch=session.end_epoch,
        early_close=session.early_close,
        calendar_version=config.calendar_version,
        first_completed_bar_available=bool(epoch >= session.start_epoch + BAR_SECONDS),
    )


@dataclass(frozen=True)
class VenueWindow:
    """Classification of a venue across one origin -> target decision window."""

    venue: str
    origin_close_epoch: int
    target_close_epoch: int
    horizon_minutes: int
    origin_status: str
    target_status: str
    status: str
    is_open_at_origin: bool
    is_open_at_target: bool
    open_leg_required: bool
    origin_session_close_epoch: int | None
    target_session_close_epoch: int | None
    calendar_version: str
    origin_first_bar_completed: bool = True
    target_first_bar_completed: bool = True


def classify_venue_window(
    venue: str,
    origin_close_epoch: int,
    horizon_minutes: int,
    config: CalendarConfig | None = None,
) -> VenueWindow:
    """Classify ``OPEN``/``CLOSED``/``EARLY_CLOSE``/``REOPEN_TRANSITION``."""

    venue = normalize_venue(venue)
    config = config or DEFAULT_CALENDAR_CONFIG
    _require_int(origin_close_epoch, "origin_close_epoch", min_value=0)
    _require_int(horizon_minutes, "horizon_minutes")
    if horizon_minutes not in (30, 60, 120, 240):
        raise ValueError("horizon_minutes must be 30, 60, 120 or 240")
    target_close_epoch = origin_close_epoch + 60 * horizon_minutes
    origin = classify_venue_instant(venue, origin_close_epoch, config)
    target = classify_venue_instant(venue, target_close_epoch, config)
    origin_session = session_for_epoch(venue, origin_close_epoch, config)
    target_session = session_for_epoch(venue, target_close_epoch, config)

    if origin.is_open and target.is_open:
        assert origin_session is not None and target_session is not None
        if origin_session.start_epoch != target_session.start_epoch:
            status = STATUS_REOPEN_TRANSITION
        elif target_session.early_close:
            status = STATUS_EARLY_CLOSE
        else:
            status = STATUS_OPEN
        open_leg_required = True
    elif origin.is_open and not target.is_open:
        assert origin_session is not None
        if origin_session.end_epoch == target_close_epoch:
            # A closing bar ending exactly at the close is valid even though no
            # new trade is available at that instant.
            status = (
                STATUS_EARLY_CLOSE if origin_session.early_close else STATUS_OPEN
            )
            open_leg_required = True
        else:
            status = (
                STATUS_EARLY_CLOSE if origin_session.early_close else STATUS_CLOSED
            )
            open_leg_required = False
    elif not origin.is_open and target.is_open:
        status = STATUS_REOPEN_TRANSITION
        open_leg_required = True
    else:
        status = STATUS_CLOSED
        open_leg_required = False

    # ``P2-03``: an exact reopen instant (``09:00`` Tehran / ``08:30`` Herat /
    # ``22:00`` Sunday XAU) has no completed 5-minute candle yet.  We cannot
    # demand an open settlement candle before the first bar closes.
    if target.is_open and not target.first_completed_bar_available:
        status = STATUS_REOPEN_TRANSITION
        open_leg_required = False

    return VenueWindow(
        venue=venue,
        origin_close_epoch=origin_close_epoch,
        target_close_epoch=target_close_epoch,
        horizon_minutes=horizon_minutes,
        origin_status=origin.status,
        target_status=target.status,
        status=status,
        is_open_at_origin=origin.is_open,
        is_open_at_target=target.is_open,
        open_leg_required=open_leg_required,
        origin_session_close_epoch=origin.session_close_epoch,
        target_session_close_epoch=target.session_close_epoch,
        calendar_version=config.calendar_version,
        origin_first_bar_completed=origin.first_completed_bar_available,
        target_first_bar_completed=target.first_completed_bar_available,
    )


@dataclass(frozen=True)
class BoundaryStatus:
    """Separate the last valid closing bar from new-trade availability."""

    venue: str
    close_epoch: int
    is_aligned_bar_close: bool
    is_session_close_boundary: bool
    last_valid_bar_ending_at_close: bool
    new_trade_available: bool
    venue_open_at_instant: bool
    is_session_open_boundary: bool = False
    first_completed_bar_available: bool = False


def boundary_bar_and_trade_status(
    venue: str,
    close_epoch: int,
    has_new_trade: bool,
    config: CalendarConfig | None = None,
) -> BoundaryStatus:
    """At ``22:00:00`` Tehran or ``17:30:00`` Herat Thu a closing bar is valid
    while ``new_trade_available`` is ``False``.

    ``has_new_trade`` is the caller's raw tape signal and is never invented here.
    """

    venue = normalize_venue(venue)
    config = config or DEFAULT_CALENDAR_CONFIG
    _require_int(close_epoch, "close_epoch", min_value=0)
    if not isinstance(has_new_trade, bool):
        raise TypeError("has_new_trade must be a bool")
    aligned = close_epoch % BAR_SECONDS == 0
    bar_start = close_epoch - BAR_SECONDS
    bar_start_session = session_for_epoch(venue, bar_start, config)
    last_valid_bar = bool(
        aligned
        and bar_start_session is not None
        and bar_start_session.end_epoch >= close_epoch
    )
    session = session_for_epoch(venue, close_epoch, config)
    is_boundary = bool(
        bar_start_session is not None and bar_start_session.end_epoch == close_epoch
    )
    # ``P2-03``: an exact session open boundary (e.g. ``09:00`` Tehran) has no
    # completed bar yet; the first completed 5-minute bar only exists once the
    # ``[09:00, 09:05)`` candle closes.
    is_session_open_boundary = bool(
        session is not None and session.start_epoch == close_epoch
    )
    first_completed_bar_available = bool(
        aligned
        and bar_start_session is not None
        and bar_start_session.start_epoch <= bar_start
        and bar_start_session.end_epoch >= close_epoch
    )
    return BoundaryStatus(
        venue=venue,
        close_epoch=close_epoch,
        is_aligned_bar_close=aligned,
        is_session_close_boundary=is_boundary,
        last_valid_bar_ending_at_close=last_valid_bar,
        new_trade_available=bool(has_new_trade and session is not None),
        venue_open_at_instant=session is not None,
        is_session_open_boundary=is_session_open_boundary,
        first_completed_bar_available=first_completed_bar_available,
    )




