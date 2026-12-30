"""Single Source of Truth calendar, sessions, Jalali dates, and warmup rules for V4.0.

Empirical market hours (locked from 4-month real bars & user confirmation):
- Herat (`USD_HERAT`):
    - Sat-Thu 08:00-22:00 Tehran (`S1_3TAB` 08-12:59, `S2_2TAB` 13-15:59, `S3_TOM_USDT` 16-21:59)
    - Friday 13:00-22:00 Tehran (`S3_FRI_TOM_USDT`); 08:00-12:59 CLOSED
    - Morning warmup: 15m dynamic starting from k-th active print (k=3, configurable 3..5)
      after 07:50 Tehran (Sat-Thu) or 12:50 Tehran (Fri): weight 0.25 during warmup, 1.0 after.
    - NO intraday reopen damping.
- Abshodeh & Abshodeh Price:
    - Sat-Fri 09:00-22:00 Tehran (FRIDAY OPEN)
    - Morning warmup: 09:00-09:02 (w=0.15, suppress_burst=True),
      09:02-09:04 (w=0.50, suppress_burst=False), 09:04+ (w=1.00)
    - Intraday reopen: pause > 120s during 09:04-22:00 -> 30s damping (w=0.50, suppress_burst=True)
- XAU (`XAUUSD`):
    - Sun 18:00 ET -> Fri 17:00 ET, excluding daily maintenance 17:00:00-17:59:59 ET
    - Full-day holidays: Jan 1, Dec 25, Good Friday (exact Easter Computus)
    - Early closes: Dec 24 weekday (13:45 ET), Thanksgiving & US federal holidays (14:30 ET),
      day after Thanksgiving / Black Friday (14:45 ET)
    - DST-aware Europe/London & America/New_York sessions:
      S1_ASIA, S2_LONDON_AM, S3_LDN_NY_OVERLAP, S4_NY_PM
    - NO warmup damping. Feed-silence guard (`xau_is_live_halted`).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
import math
from typing import Any, Final, Sequence
from zoneinfo import ZoneInfo

from .contracts import SENTINEL_BAD_SPOTS, is_finite_number

TEHRAN_TZ: Final[ZoneInfo] = ZoneInfo("Asia/Tehran")
NY_TZ: Final[ZoneInfo] = ZoneInfo("America/New_York")
LONDON_TZ: Final[ZoneInfo] = ZoneInfo("Europe/London")
UTC_TZ: Final[timezone] = timezone.utc

# Jalali weekdays: 0=Shanbeh (Sat) .. 6=Jomeh (Fri)
JALALI_WEEKDAY_NAMES_FA: Final[tuple[str, ...]] = (
    "شنبه",
    "یکشنبه",
    "دوشنبه",
    "سه‌شنبه",
    "چهارشنبه",
    "پنجشنبه",
    "جمعه",
)

# Python datetime.weekday(): Mon=0..Sun=6 -> Jalali: Sat=0, Sun=1, Mon=2, Tue=3, Wed=4, Thu=5, Fri=6
_PY_TO_JALALI_WD: Final[tuple[int, ...]] = (2, 3, 4, 5, 6, 0, 1)


@dataclass(frozen=True)
class WarmupState:
    """Unified market-open / warmup / intraday-reopen state."""

    market: str
    is_open: bool
    session: str
    phase: str  # CLOSED | OPEN | MORNING_WARMUP_HARD | MORNING_WARMUP_SOFT | INTRADAY_REOPEN | HALTED
    warmup_weight: float
    suppress_burst: bool
    reason: str
    anchor_epoch: int | None = None


def gregorian_to_jalali(gy: int, gm: int, gd: int) -> tuple[int, int, int]:
    """Convert Gregorian date to Jalali (Solar Hijri) using the standard 33-yr arithmetic cycle."""
    g_d_m = (0, 31, 59, 90, 120, 151, 181, 212, 243, 273, 304, 334)
    gy2 = gy + 1 if gm > 2 else gy
    days = (
        355666
        + (365 * gy)
        + ((gy2 + 3) // 4)
        - ((gy2 + 99) // 100)
        + ((gy2 + 399) // 400)
        + gd
        + g_d_m[gm - 1]
    )
    jy = -1595 + (33 * (days // 12053))
    days %= 12053
    jy += 4 * (days // 1461)
    days %= 1461
    if days > 365:
        jy += (days - 1) // 365
        days = (days - 1) % 365
    if days < 186:
        jm = 1 + (days // 31)
        jd = 1 + (days % 31)
    else:
        jm = 7 + ((days - 186) // 30)
        jd = 1 + ((days - 186) % 30)
    return jy, jm, jd


def to_tehran_dt(epoch_s: float | int) -> datetime:
    """Convert POSIX seconds to timezone-aware Asia/Tehran datetime."""
    return datetime.fromtimestamp(float(epoch_s), tz=UTC_TZ).astimezone(TEHRAN_TZ)


def tehran_clock_fields(epoch_s: float | int) -> dict[str, int | str]:
    """Return canonical Tehran hour, Jalali weekday (0=Sat..6=Fri), and formatted date."""
    dt = to_tehran_dt(epoch_s)
    jy, jm, jd = gregorian_to_jalali(dt.year, dt.month, dt.day)
    jwd = _PY_TO_JALALI_WD[dt.weekday()]
    return {
        "tehran_hour": dt.hour,
        "tehran_minute": dt.minute,
        "tehran_second": dt.second,
        "jalali_weekday": jwd,
        "jalali_weekday_fa": JALALI_WEEKDAY_NAMES_FA[jwd],
        "jalali_date": f"{jy:04d}-{jm:02d}-{jd:02d}",
        "tehran_dt_iso": dt.isoformat(),
    }


def tehran_day_epoch(day_date: date, hour: int, minute: int = 0, second: int = 0) -> int:
    """Build POSIX epoch seconds for a wall-clock time in Asia/Tehran."""
    return int(
        datetime(
            day_date.year,
            day_date.month,
            day_date.day,
            hour,
            minute,
            second,
            tzinfo=TEHRAN_TZ,
        ).timestamp()
    )


def easter_sunday(year: int) -> date:
    """Anonymous Gregorian algorithm (Computus) for Western Easter Sunday."""
    a = year % 19
    b = year // 100
    c = year % 100
    d = b // 4
    e = b % 4
    f = (b + 8) // 25
    g = (b - f + 1) // 3
    h = (19 * a + b - d - g + 15) % 30
    i = c // 4
    k = c % 4
    l = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * l) // 451
    month = (h + l - 7 * m + 114) // 31
    day = ((h + l - 7 * m + 114) % 31) + 1
    return date(year, month, day)


def good_friday(year: int) -> date:
    return easter_sunday(year) - timedelta(days=2)


def us_thanksgiving(year: int) -> date:
    """4th Thursday of November."""
    nov1 = date(year, 11, 1)
    # weekday(): Mon=0..Thu=3..Sun=6
    offset = (3 - nov1.weekday()) % 7
    return nov1 + timedelta(days=offset + 21)


def xau_full_day_holidays(year: int) -> frozenset[date]:
    """Full-day closures for spot XAUUSD, including observed Mon/Fri closures."""
    holidays: set[date] = {good_friday(year)}
    for mm, dd in ((1, 1), (12, 25)):
        hd = date(year, mm, dd)
        holidays.add(hd)
        if hd.weekday() == 5:  # Saturday -> observed Friday prior
            holidays.add(hd - timedelta(days=1))
        elif hd.weekday() == 6:  # Sunday -> observed Monday after
            holidays.add(hd + timedelta(days=1))
    # Also check Jan 1 of next year if it falls on Saturday (observed Dec 31 of ``year``)
    ny_next = date(year + 1, 1, 1)
    if ny_next.weekday() == 5:
        holidays.add(ny_next - timedelta(days=1))
    return frozenset(holidays)


def is_minute_bar_open(state_fn: Any, bar_open_ep: float | int) -> bool:
    """Canonical check whether a 1-minute bar stamped at ``bar_open_ep`` traded during open hours."""
    if not is_finite_number(bar_open_ep):
        return False
    try:
        return bool(state_fn(int(bar_open_ep)).is_open)
    except (OverflowError, OSError, ValueError):
        return False


def is_desk_target_open(desk_key: str, target_close_ep: float | int) -> bool:
    """Canonical check whether a prediction's ``target_epoch`` (bar-CLOSE epoch) falls in open hours.

    Evaluates the market clock at ``target_close_ep - 60`` (the bar-open epoch of the closing
    1-minute candle ending at ``target_close_ep``).
    """
    if not is_finite_number(target_close_ep):
        return False
    dk = str(desk_key).strip().upper()
    fn = xau_market_state if dk == "XAU" else (herat_market_state if dk == "HERAT" else abshodeh_market_state)
    return is_minute_bar_open(fn, int(target_close_ep) - 60)


def _nth_weekday_of_month(year: int, month: int, weekday: int, n: int) -> date:
    first = date(year, month, 1)
    offset = (weekday - first.weekday()) % 7
    return first + timedelta(days=offset + 7 * (n - 1))


def _last_weekday_of_month(year: int, month: int, weekday: int) -> date:
    nxt = date(year + (1 if month == 12 else 0), 1 if month == 12 else month + 1, 1)
    last = nxt - timedelta(days=1)
    offset = (last.weekday() - weekday) % 7
    return last - timedelta(days=offset)


def xau_early_close_time_et(d: date) -> time | None:
    """Return early close wall-clock ET time if ``d`` is an XAU early-close day."""
    if d.month == 12 and d.day == 24 and d.weekday() < 5:
        return time(13, 45)
    tg = us_thanksgiving(d.year)
    if d == tg:
        return time(14, 30)
    if d == (tg + timedelta(days=1)):
        return time(14, 45)  # Black Friday verified continuous bars through 14:44 ET
    # US federal holiday early closes (+ observed Friday when Jun 19 / Jul 4 fall on Saturday)
    us_early = {
        _nth_weekday_of_month(d.year, 1, 0, 3),   # MLK Day
        _nth_weekday_of_month(d.year, 2, 0, 3),   # Presidents' Day
        _last_weekday_of_month(d.year, 5, 0),     # Memorial Day
        _nth_weekday_of_month(d.year, 9, 0, 1),   # Labor Day
    }
    for mm, dd in ((6, 19), (7, 4)):
        hd = date(d.year, mm, dd)
        if hd.weekday() == 5:
            us_early.add(hd - timedelta(days=1))
        elif hd.weekday() == 6:
            us_early.add(hd + timedelta(days=1))
        else:
            us_early.add(hd)
    if d.weekday() < 5 and d in us_early:
        return time(14, 30)
    return None


def xau_market_state(
    epoch_s: float | int,
    *,
    last_bar_epoch: float | int | None = None,
    max_silence_sec: float = 900.0,
) -> WarmupState:
    """DST-aware XAUUSD market hours, maintenance window, holidays, and sessions.

    XAU has NO morning warmup damping.
    """
    dt_utc = datetime.fromtimestamp(float(epoch_s), tz=UTC_TZ)
    dt_ny = dt_utc.astimezone(NY_TZ)
    dt_ldn = dt_utc.astimezone(LONDON_TZ)
    d_ny = dt_ny.date()
    wd_ny = dt_ny.weekday()  # Mon=0..Fri=4, Sat=5, Sun=6
    t_ny = dt_ny.timetz().replace(tzinfo=None)

    # Full-day holidays (allow Sun-Thu 18:00 ET Asia reopen for the next trading day)
    next_d = d_ny + timedelta(days=1)
    if d_ny in xau_full_day_holidays(d_ny.year):
        if wd_ny in (6, 0, 1, 2, 3) and t_ny >= time(18, 0) and next_d not in xau_full_day_holidays(next_d.year):
            pass  # evening reopen for next trading day
        else:
            return WarmupState("XAU", False, "CLOSED", "CLOSED", 0.0, True, "HOLIDAY_FULL_DAY")

    # Weekend: Friday >= 17:00 ET, all Saturday, Sunday < 18:00 ET
    if wd_ny == 5:
        return WarmupState("XAU", False, "CLOSED", "CLOSED", 0.0, True, "WEEKEND_SATURDAY")
    if wd_ny == 4 and t_ny >= time(17, 0):
        return WarmupState("XAU", False, "CLOSED", "CLOSED", 0.0, True, "WEEKEND_FRI_CLOSE")
    if wd_ny == 6 and t_ny < time(18, 0):
        return WarmupState("XAU", False, "CLOSED", "CLOSED", 0.0, True, "WEEKEND_SUN_PREOPEN")

    # Treat ANY holiday eve >= 18:00 ET (Sun into Mon holiday, Dec 24, Dec 31, Maundy Thu) as CLOSED
    if t_ny >= time(18, 0) and next_d in xau_full_day_holidays(next_d.year):
        return WarmupState("XAU", False, "CLOSED", "CLOSED", 0.0, True, "HOLIDAY_EVE_CLOSED")

    # Daily rollover / maintenance window: 17:00:00 - 17:59:59 ET
    if time(17, 0) <= t_ny < time(18, 0):
        return WarmupState("XAU", False, "CLOSED", "CLOSED", 0.0, True, "DAILY_MAINTENANCE_17_18_ET")

    # Early close days (e.g. Dec 24, Thanksgiving, day after Thanksgiving, US federal holidays)
    early_close = xau_early_close_time_et(d_ny)
    if early_close is not None and early_close <= t_ny < time(18, 0):
        return WarmupState("XAU", False, "CLOSED", "CLOSED", 0.0, True, "EARLY_CLOSE_ET")

    # Feed-silence & future-bar guard (strict age < 0, finite check, bounded 18:00-18:02 ET grace)
    if last_bar_epoch is not None:
        if not is_finite_number(last_bar_epoch):
            return WarmupState(
                "XAU", False, "HALTED", "HALTED", 0.0, True, "INVALID_BAR_EPOCH"
            )
        age = float(epoch_s) - float(last_bar_epoch)
        if age < 0.0:
            return WarmupState(
                "XAU", False, "HALTED", "HALTED", 0.0, True, "FUTURE_BAR_REJECTED"
            )
        in_reopen_grace = (time(18, 0) <= t_ny < time(18, 2)) and (age <= 5.0 * 86_400.0)
        if age > max_silence_sec and not in_reopen_grace:
            return WarmupState(
                "XAU", False, "HALTED", "HALTED", 0.0, True, "FEED_SILENCE_GUARD"
            )

    # DST-aware session classification using real London and New York wall clocks
    ldn_h = dt_ldn.hour
    ny_h = dt_ny.hour
    ldn_open = 8 <= ldn_h < 17
    ny_open = 8 <= ny_h < 17
    if ldn_open and ny_open:
        session = "S3_LDN_NY_OVERLAP"
    elif ldn_open:
        session = "S2_LONDON_AM"
    elif ny_open:
        session = "S4_NY_PM"
    else:
        session = "S1_ASIA"

    return WarmupState("XAU", True, session, "OPEN", 1.0, False, "NORMAL_OPEN")


def xau_is_live_halted(
    epoch_s: float | int,
    last_bar_epoch: float | int | None,
    *,
    max_silence_sec: float = 900.0,
) -> bool:
    """Return True if XAU is closed by calendar OR silent past ``max_silence_sec``."""
    if last_bar_epoch is None:
        return True
    state = xau_market_state(
        epoch_s, last_bar_epoch=last_bar_epoch, max_silence_sec=max_silence_sec
    )
    return not state.is_open


def find_herat_warmup_anchor(
    print_epochs: Sequence[float | int],
    day_date: date,
    *,
    is_friday: bool,
    k_prints: int = 3,
    up_to_epoch: float | int | None = None,
) -> int | None:
    """Find the epoch of the k-th active print after 07:50 (Sat-Thu) or 12:50 (Fri) Tehran.

    When ``up_to_epoch`` is set, strictly excludes prints after ``up_to_epoch`` (sub-second safe!)
    to prevent lookahead into future morning prints.
    """
    k = max(3, min(5, int(k_prints)))
    start_hour, start_min = (12, 50) if is_friday else (7, 50)
    search_start = tehran_day_epoch(day_date, start_hour, start_min, 0)
    search_end_f = float(tehran_day_epoch(day_date, 22, 0, 0))
    if up_to_epoch is not None and is_finite_number(up_to_epoch):
        cap_f = float(up_to_epoch)
        eligible = sorted(
            int(e)
            for e in print_epochs
            if is_finite_number(e) and float(search_start) <= float(e) <= cap_f and float(e) < search_end_f
        )
    else:
        eligible = sorted(
            int(e)
            for e in print_epochs
            if is_finite_number(e) and float(search_start) <= float(e) < search_end_f
        )
    if len(eligible) < k:
        return None
    return eligible[k - 1]


def herat_market_state(
    epoch_s: float | int,
    *,
    recent_print_epochs: Sequence[float | int] | None = None,
    anchor_epoch: int | None = None,
    k_prints: int = 3,
    warmup_minutes: int = 15,
    warmup_weight: float = 0.25,
    apply_friday_warmup: bool = True,
) -> WarmupState:
    """Herat USD market hours, sessions, and dynamic 15m morning warmup (no intraday reopen)."""
    dt = to_tehran_dt(epoch_s)
    jwd = _PY_TO_JALALI_WD[dt.weekday()]
    is_friday = jwd == 6
    t_local = dt.time()
    ts = int(epoch_s)

    if is_friday:
        if t_local < time(13, 0) or t_local >= time(22, 0):
            return WarmupState("HERAT", False, "CLOSED", "CLOSED", 0.0, True, "HERAT_FRI_CLOSED")
        session = "S3_FRI_TOM_USDT"
    else:
        if t_local < time(8, 0) or t_local >= time(22, 0):
            return WarmupState("HERAT", False, "CLOSED", "CLOSED", 0.0, True, "HERAT_OFF_HOURS")
        if dt.hour < 13:
            session = "S1_3TAB"
        elif dt.hour < 16:
            session = "S2_2TAB"
        else:
            session = "S3_TOM_USDT"

    if is_friday and not apply_friday_warmup:
        return WarmupState("HERAT", True, session, "OPEN", 1.0, False, "NORMAL_OPEN")

    resolved_anchor = anchor_epoch
    if resolved_anchor is None and recent_print_epochs is not None:
        resolved_anchor = find_herat_warmup_anchor(
            recent_print_epochs,
            dt.date(),
            is_friday=is_friday,
            k_prints=k_prints,
            up_to_epoch=float(epoch_s),
        )

    open_ep = tehran_day_epoch(dt.date(), 13 if is_friday else 8, 0, 0)
    search_start = tehran_day_epoch(dt.date(), 12 if is_friday else 7, 50, 0)
    explicit_future_anchor = False
    # Validate explicitly passed anchor belongs to today's active search window and is not in the future
    epoch_f = float(epoch_s)
    if resolved_anchor is not None:
        if not is_finite_number(resolved_anchor):
            resolved_anchor = None
        else:
            a_f = float(resolved_anchor)
            try:
                a_date = to_tehran_dt(a_f).date()
            except (OverflowError, OSError, ValueError):
                a_date = None
            if a_date is None:
                resolved_anchor = None
            elif a_f > epoch_f and a_date == dt.date() and a_f >= float(search_start):
                explicit_future_anchor = True
                resolved_anchor = None
            elif a_f < float(search_start) or a_f > epoch_f:
                resolved_anchor = None
            else:
                resolved_anchor = int(a_f)

    # Never flip backward from OPEN -> MORNING_WARMUP_SOFT once >= 60m past nominal open!
    if ts >= open_ep + 3_600:
        return WarmupState(
            "HERAT",
            True,
            session,
            "OPEN",
            1.0,
            False,
            "NORMAL_OPEN",
            anchor_epoch=int(resolved_anchor) if resolved_anchor is not None else None,
        )

    if explicit_future_anchor:
        return WarmupState(
            "HERAT",
            True,
            session,
            "MORNING_WARMUP_SOFT",
            float(warmup_weight),
            False,
            "AWAITING_KTH_PRINT_WARMUP",
            anchor_epoch=open_ep,
        )

    if resolved_anchor is not None:
        elapsed = ts - int(resolved_anchor)
        warmup_sec = max(1, int(warmup_minutes)) * 60
        if elapsed < warmup_sec:
            return WarmupState(
                "HERAT",
                True,
                session,
                "MORNING_WARMUP_SOFT",
                float(warmup_weight),
                False,
                "DYNAMIC_15M_WARMUP",
                anchor_epoch=int(resolved_anchor),
            )
        return WarmupState(
            "HERAT",
            True,
            session,
            "OPEN",
            1.0,
            False,
            "NORMAL_OPEN",
            anchor_epoch=int(resolved_anchor),
        )

    # When print list is provided but < k prints have arrived within 60m of open,
    # stay in MORNING_WARMUP_SOFT so live never flips backward from OPEN -> WARMUP.
    if recent_print_epochs is not None and 0 <= (ts - open_ep) < 3_600:
        return WarmupState(
            "HERAT",
            True,
            session,
            "MORNING_WARMUP_SOFT",
            float(warmup_weight),
            False,
            "AWAITING_KTH_PRINT_WARMUP",
            anchor_epoch=open_ep,
        )

    # Fallback when no print list is available yet: apply warmup for first 15m from nominal open
    if 0 <= (ts - open_ep) < max(1, int(warmup_minutes)) * 60:
        return WarmupState(
            "HERAT",
            True,
            session,
            "MORNING_WARMUP_SOFT",
            float(warmup_weight),
            False,
            "NOMINAL_15M_WARMUP_NO_ANCHOR",
            anchor_epoch=open_ep,
        )
    return WarmupState("HERAT", True, session, "OPEN", 1.0, False, "NORMAL_OPEN")


def abshodeh_market_state(
    epoch_s: float | int,
    *,
    last_print_epoch: float | int | None = None,
    reopen_anchor_epoch: float | int | None = None,
    gap_threshold_sec: float = 120.0,
    reopen_damp_sec: float = 30.0,
) -> WarmupState:
    """Abshodeh & Abshodeh Price hours (Sat-Fri 09:00-22:00 Tehran) + warmup + 30s reopen."""
    dt = to_tehran_dt(epoch_s)
    jwd = _PY_TO_JALALI_WD[dt.weekday()]
    t_local = dt.time()
    ts = int(epoch_s)

    if t_local < time(9, 0) or t_local >= time(22, 0):
        return WarmupState("ABSHODEH", False, "CLOSED", "CLOSED", 0.0, True, "ABSHODEH_OFF_HOURS")

    if jwd == 6 and dt.hour < 13:
        session = "S0_FRI_AM"
    elif dt.hour < 13:
        session = "S1_MORNING"
    elif dt.hour < 16:
        session = "S2_MIDDAY"
    else:
        session = "S3_EVENING"

    # Reject non-finite or future timestamps BEFORE morning warmup early returns!
    # Compare against exact float(epoch_s) so valid sub-second past prints are never falsely rejected.
    epoch_f = float(epoch_s)
    if reopen_anchor_epoch is not None and (
        not is_finite_number(reopen_anchor_epoch) or float(reopen_anchor_epoch) > epoch_f
    ):
        return WarmupState(
            "ABSHODEH", False, session, "HALTED", 0.0, True, "FUTURE_BAR_REJECTED"
        )
    if last_print_epoch is not None and (
        not is_finite_number(last_print_epoch) or float(last_print_epoch) > epoch_f
    ):
        return WarmupState(
            "ABSHODEH", False, session, "HALTED", 0.0, True, "FUTURE_BAR_REJECTED"
        )

    open_ep = tehran_day_epoch(dt.date(), 9, 0, 0)
    elapsed_open = ts - open_ep
    if 0 <= elapsed_open < 120:
        return WarmupState(
            "ABSHODEH",
            True,
            session,
            "MORNING_WARMUP_HARD",
            0.15,
            True,
            "MORNING_0900_0902",
            anchor_epoch=open_ep,
        )
    if 120 <= elapsed_open < 240:
        return WarmupState(
            "ABSHODEH",
            True,
            session,
            "MORNING_WARMUP_SOFT",
            0.50,
            False,
            "MORNING_0902_0904",
            anchor_epoch=open_ep,
        )

    # Intraday reopen damping (30s after a pause > 120s during 09:04-22:00).
    if reopen_anchor_epoch is not None:
        since_reopen = epoch_f - float(reopen_anchor_epoch)
        if 0.0 <= since_reopen < float(reopen_damp_sec):
            return WarmupState(
                "ABSHODEH",
                True,
                session,
                "INTRADAY_REOPEN",
                0.50,
                True,
                "INTRADAY_REOPEN_30S",
                anchor_epoch=int(reopen_anchor_epoch),
            )
    if last_print_epoch is not None:
        gap = epoch_f - float(last_print_epoch)
        if gap > float(gap_threshold_sec):
            return WarmupState(
                "ABSHODEH",
                True,
                session,
                "INTRADAY_REOPEN",
                0.50,
                True,
                "INTRADAY_GAP_DETECTED",
                anchor_epoch=ts,
            )

    return WarmupState("ABSHODEH", True, session, "OPEN", 1.0, False, "NORMAL_OPEN")


def market_state_for_desk(desk_key: str, epoch_s: float | int, **kwargs) -> WarmupState:
    """Dispatch unified market state lookup by desk key."""
    key = str(desk_key).strip().upper()
    if key == "HERAT":
        return herat_market_state(epoch_s, **kwargs)
    if key in {"ABSHODEH", "ABSHODEH_PRICE"}:
        st = abshodeh_market_state(epoch_s, **kwargs)
        return WarmupState(
            key,
            st.is_open,
            st.session,
            st.phase,
            st.warmup_weight,
            st.suppress_burst,
            st.reason,
            st.anchor_epoch,
        )
    if key == "XAU":
        return xau_market_state(epoch_s, **kwargs)
    if key == "NEWS_EVENTS":
        return WarmupState("NEWS_EVENTS", True, "CONTINUOUS_24X7", "OPEN", 1.0, False, "ALWAYS_ON")
    raise ValueError(f"Unsupported desk key for market calendar: {desk_key!r}")


def safe_log_return_bps(
    p_now: float | None,
    p_prev: float | None,
    *,
    max_abs_bps: float = 2_000.0,
    prev_epoch: float | None = None,
    now_epoch: float | None = None,
    max_gap_sec: float | None = None,
) -> float | None:
    """Compute gap-safe log return in bps, returning None on bad inputs or excessive gap."""
    if not is_finite_number(p_now) or not is_finite_number(p_prev):
        return None
    a = float(p_now)  # type: ignore[arg-type]
    b = float(p_prev)  # type: ignore[arg-type]
    if a <= 0.0 or b <= 0.0:
        return None
    if (int(round(a)) in SENTINEL_BAD_SPOTS and abs(a - round(a)) < 1e-6) or (
        int(round(b)) in SENTINEL_BAD_SPOTS and abs(b - round(b)) < 1e-6
    ):
        return None
    if prev_epoch is not None and now_epoch is not None:
        if not is_finite_number(prev_epoch) or not is_finite_number(now_epoch):
            return None
        gap = float(now_epoch) - float(prev_epoch)
        if gap < 0.0:
            return None
        if max_gap_sec is not None and gap > float(max_gap_sec):
            return None
    ret = math.log(a / b) * 10_000.0
    if not math.isfinite(ret) or abs(ret) > float(max_abs_bps):
        return None
    return ret
