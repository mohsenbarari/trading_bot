"""Self-contained Asia/Tehran market calendar helpers (zero V4 imports)."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import math
from zoneinfo import ZoneInfo

TEHRAN_TZ = ZoneInfo("Asia/Tehran")
_OPEN_MINUTE = 9 * 60     # 09:00 Tehran
_CLOSE_MINUTE = 22 * 60   # 22:00 Tehran


@dataclass(frozen=True, slots=True)
class TehranClockInfo:
    is_open: bool
    is_morning_warmup: bool
    jalali_weekday: int   # 0=Sat, 1=Sun, 2=Mon, 3=Tue, 4=Wed, 5=Thu, 6=Fri
    tehran_hour: int
    tehran_minute: int
    minute_of_day: int
    sin_day: float
    cos_day: float
    sin_week: float
    cos_week: float


def tehran_clock_info(epoch_sec: int | float) -> TehranClockInfo:
    """Return Tehran trading session status & cyclical clock features at ``epoch_sec``."""
    dt = datetime.fromtimestamp(float(epoch_sec), tz=timezone.utc).astimezone(TEHRAN_TZ)
    # Python weekday(): Mon=0..Fri=4, Sat=5, Sun=6 -> Jalali: Sat=0, Sun=1..Fri=6
    jal_wd = (dt.weekday() + 2) % 7
    mod = dt.hour * 60 + dt.minute
    is_open = _OPEN_MINUTE <= mod < _CLOSE_MINUTE
    # Suppress first 2 minutes after 09:00 morning open (09:00:00 - 09:01:59)
    is_warmup = is_open and (mod < _OPEN_MINUTE + 2)
    day_frac = (mod * 60.0 + dt.second) / 86_400.0
    week_frac = (jal_wd + day_frac) / 7.0
    return TehranClockInfo(
        is_open=is_open,
        is_morning_warmup=is_warmup,
        jalali_weekday=jal_wd,
        tehran_hour=dt.hour,
        tehran_minute=dt.minute,
        minute_of_day=mod,
        sin_day=math.sin(2.0 * math.pi * day_frac),
        cos_day=math.cos(2.0 * math.pi * day_frac),
        sin_week=math.sin(2.0 * math.pi * week_frac),
        cos_week=math.cos(2.0 * math.pi * week_frac),
    )


def session_block_label(tehran_hour: int) -> str:
    if tehran_hour < 11:
        return "09-11"
    if tehran_hour < 14:
        return "11-14"
    if tehran_hour < 17:
        return "14-17"
    if tehran_hour < 20:
        return "17-20"
    return "20-22"


JALALI_WEEKDAY_FA: tuple[str, ...] = (
    "شنبه",
    "یکشنبه",
    "دوشنبه",
    "سه‌شنبه",
    "چهارشنبه",
    "پنج‌شنبه",
    "جمعه",
)
