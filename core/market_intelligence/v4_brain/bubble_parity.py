"""Deterministic 4-mode Bubble & Parity Engine for V4.0.1 Desk 3.

Strictly separates calendar closure (``WKND_XAU_CLOSED``) from midweek feed outage
(``XAU_STALE_OR_MISSING_WHILE_OPEN`` with ``parity_valid=False``), rejects future
timestamps, smooths the Friday 13:00 Herat open transition against Thursday's anchor,
and exposes both arithmetic ``bubble_bps`` and additive ``log_bubble_bps``.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import time
import math
from typing import Final

from .clock_calendar import tehran_day_epoch, to_tehran_dt, xau_market_state
from .contracts import (
    PARITY_FACTOR,
    is_finite_number,
    is_valid_bubble_bps,
    is_valid_price,
)

HERAT_USDT_BETA: Final[float] = 0.25
MODE_NORMAL: Final[str] = "NORMAL"
MODE_FRI_AM_EST_HERAT: Final[str] = "FRI_AM_EST_HERAT"
MODE_WKND_XAU_CLOSED: Final[str] = "WKND_XAU_CLOSED"
MODE_HERAT_SILENCE_EST: Final[str] = "HERAT_SILENCE_EST"
MODE_HERAT_MISSING: Final[str] = "HERAT_MISSING"
MODE_INVALID_INPUT: Final[str] = "INVALID_INPUT"


@dataclass(frozen=True)
class ParityBubbleResult:
    """Output of the 4-mode parity & bubble calculation."""

    origin_epoch: int
    mode: str
    parity_valid: bool
    abshodeh_price: float | None
    herat_used: float | None
    xau_used: float | None
    implied_mesghal: float | None
    bubble_toman: float | None
    bubble_pct: float | None
    bubble_bps: float | None
    herat_age_sec: float | None
    xau_age_sec: float | None
    usdt_age_sec: float | None
    blend_alpha: float
    paxg_wknd_move_bps: float | None
    reason: str
    log_bubble_bps: float | None = None


def estimate_herat_from_usdt(
    *,
    last_herat: float,
    usdt_now: float | None,
    usdt_at_last_herat: float | None,
    beta: float = HERAT_USDT_BETA,
    max_usdt_log_ret: float = 0.10,
) -> float:
    """Estimate Herat USD from last anchor and clamped USDT/IRT log return."""
    if not is_valid_price("HERAT", last_herat):
        raise ValueError(f"Invalid last_herat: {last_herat!r}")
    if (
        usdt_now is None
        or usdt_at_last_herat is None
        or not is_valid_price("USDT_IRT", usdt_now)
        or not is_valid_price("USDT_IRT", usdt_at_last_herat)
    ):
        return float(last_herat)
    raw_ret = math.log(float(usdt_now) / float(usdt_at_last_herat))
    clamped = max(-max_usdt_log_ret, min(max_usdt_log_ret, raw_ret))
    return float(last_herat) * math.exp(float(beta) * clamped)


def compute_paxg_wknd_move_bps(
    paxg_now: float | None,
    paxg_at_xau_close: float | None,
) -> float | None:
    """Separate weekend sentiment feature — NEVER substituted into parity."""
    if (
        paxg_now is None
        or paxg_at_xau_close is None
        or not is_valid_price("PAXG", paxg_now)
        or not is_valid_price("PAXG", paxg_at_xau_close)
    ):
        return None
    ret = math.log(float(paxg_now) / float(paxg_at_xau_close)) * 10_000.0
    if not math.isfinite(ret) or abs(ret) > 1_500.0:
        return None
    return ret


def compute_bubble_parity(
    *,
    origin_epoch: int,
    abshodeh_price: float | None,
    herat_price: float | None,
    herat_epoch: int | None,
    xau_price: float | None,
    xau_epoch: int | None,
    usdt_now: float | None = None,
    usdt_epoch: int | None = None,
    usdt_at_last_herat: float | None = None,
    frozen_xau_close: float | None = None,
    paxg_now: float | None = None,
    paxg_at_xau_close: float | None = None,
    first_fri_herat_epoch: int | None = None,
    prev_herat_anchor: float | None = None,
    usdt_at_prev_herat: float | None = None,
    max_fresh_age_sec: int = 900,
    silence_est_max_sec: int = 3_600,
    blend_window_sec: int = 300,
    fri_am_max_anchor_age_sec: int = 36 * 3_600,
    beta: float = HERAT_USDT_BETA,
) -> ParityBubbleResult:
    """Compute theoretical mesghal parity and bubble across all 4 deterministic modes."""
    if not is_finite_number(origin_epoch):
        return ParityBubbleResult(
            0, MODE_INVALID_INPUT, False, None, None, None, None, None, None, None,
            None, None, None, 0.0, None, "INVALID_TIMESTAMP", None,
        )
    ts_f = float(origin_epoch)
    ts = int(ts_f)

    # Strictly validate finiteness of ALL observation timestamps BEFORE checking future order
    # (prevents uncaught ValueError/OverflowError when an earlier arg is future and a later arg is NaN/Inf!)
    for ep_opt in (herat_epoch, xau_epoch, usdt_epoch, first_fri_herat_epoch):
        if ep_opt is not None and not is_finite_number(ep_opt):
            return ParityBubbleResult(
                ts, MODE_INVALID_INPUT, False, None, None, None, None, None, None, None,
                None, None, None, 0.0, None, "INVALID_TIMESTAMP", None,
            )
    for ep_opt in (herat_epoch, xau_epoch, usdt_epoch, first_fri_herat_epoch):
        if ep_opt is not None and float(ep_opt) > ts_f:
            return ParityBubbleResult(
                ts, MODE_INVALID_INPUT, False, None, None, None, None, None, None, None,
                None if herat_epoch is None else (ts_f - float(herat_epoch)),
                None if xau_epoch is None else (ts_f - float(xau_epoch)),
                None if usdt_epoch is None else (ts_f - float(usdt_epoch)),
                0.0, None, "FUTURE_TIMESTAMP_REJECTED", None,
            )

    herat_age = None if herat_epoch is None else float(ts - int(herat_epoch))
    xau_age = None if xau_epoch is None else float(ts - int(xau_epoch))
    usdt_age = None if usdt_epoch is None else float(ts - int(usdt_epoch))

    if not is_valid_price("ABSHODEH", abshodeh_price):
        return ParityBubbleResult(
            ts, MODE_INVALID_INPUT, False, None, None, None, None, None, None, None,
            herat_age, xau_age, usdt_age, 0.0, None, "ABSHODEH_INVALID", None,
        )
    ab_f = float(abshodeh_price)  # type: ignore[arg-type]

    dt_teh = to_tehran_dt(ts)
    is_friday = dt_teh.weekday() == 4
    t_local = dt_teh.time()
    fri_noon_ep = tehran_day_epoch(dt_teh.date(), 12, 0, 0) if is_friday else 0
    # Do NOT include <= max_fresh_age_sec here: once Friday Herat has printed, afternoon silence
    # must flow to HERAT_SILENCE_EST (15-60m) and HERAT_MISSING (>60m), never flip back to FRI_AM_EST!
    has_any_fri_herat = (
        is_friday
        and herat_epoch is not None
        and int(herat_epoch) >= fri_noon_ep
        and is_valid_price("HERAT", herat_price)
    )
    is_fri_am = is_friday and (time(9, 0) <= t_local < time(16, 0)) and not has_any_fri_herat

    # Separate calendar closure (CLOSED) from midweek feed silence (HALTED)
    xau_cal_only = xau_market_state(ts)
    xau_calendar_closed = not xau_cal_only.is_open
    paxg_feat = (
        compute_paxg_wknd_move_bps(paxg_now, paxg_at_xau_close)
        if xau_calendar_closed
        else None
    )

    xau_used: float | None = None
    xau_mode_closed = False
    if not xau_calendar_closed:
        if is_valid_price("XAU", xau_price) and xau_age is not None and xau_age <= max_fresh_age_sec:
            xau_used = float(xau_price)  # type: ignore[arg-type]
        else:
            return ParityBubbleResult(
                ts, MODE_INVALID_INPUT, False, ab_f, None, None, None, None, None, None,
                herat_age, xau_age, usdt_age, 0.0, paxg_feat, "XAU_STALE_OR_MISSING_WHILE_OPEN", None,
            )
    else:
        xau_mode_closed = True
        if xau_age is not None and xau_age > 5.0 * 86_400.0:
            return ParityBubbleResult(
                ts, MODE_INVALID_INPUT, False, ab_f, None, None, None, None, None, None,
                herat_age, xau_age, usdt_age, 0.0, paxg_feat, "XAU_WEEKEND_STALE_GT_5D", None,
            )
        if is_valid_price("XAU", frozen_xau_close):
            xau_used = float(frozen_xau_close)  # type: ignore[arg-type]
        elif is_valid_price("XAU", xau_price):
            xau_used = float(xau_price)  # type: ignore[arg-type]

    if xau_used is None:
        return ParityBubbleResult(
            ts, MODE_INVALID_INPUT, False, ab_f, None, None, None, None, None, None,
            herat_age, xau_age, usdt_age, 0.0, paxg_feat, "XAU_MISSING", None,
        )

    # Resolve Herat used & mode (keep Thursday prev_herat_anchor strictly for Friday smooth blend!)
    usdt_fresh = usdt_age is not None and usdt_age <= max_fresh_age_sec
    herat_valid = is_valid_price("HERAT", herat_price)
    herat_fresh = herat_valid and herat_age is not None and herat_age <= max_fresh_age_sec
    est_herat: float | None = None
    if herat_valid:
        est_herat = estimate_herat_from_usdt(
            last_herat=float(herat_price),  # type: ignore[arg-type]
            usdt_now=usdt_now if usdt_fresh else None,
            usdt_at_last_herat=usdt_at_last_herat,
            beta=beta,
        )
    est_prev_anchor: float | None = None
    if is_valid_price("HERAT", prev_herat_anchor):
        est_prev_anchor = estimate_herat_from_usdt(
            last_herat=float(prev_herat_anchor),  # type: ignore[arg-type]
            usdt_now=usdt_now if (usdt_fresh and usdt_at_prev_herat is not None) else None,
            usdt_at_last_herat=usdt_at_prev_herat,
            beta=beta,
        )

    blend_alpha = 1.0
    if is_fri_am:
        if (
            not herat_valid
            or est_herat is None
            or herat_age is None
            or herat_age > float(fri_am_max_anchor_age_sec)
        ):
            return ParityBubbleResult(
                ts, MODE_HERAT_MISSING, False, ab_f, None, xau_used, None, None, None, None,
                herat_age, xau_age, usdt_age, 0.0, paxg_feat, "FRI_AM_NO_THU_HERAT_ANCHOR", None,
            )
        herat_used = est_herat
        mode = MODE_FRI_AM_EST_HERAT
        reason = "FRI_AM_USDT_ESTIMATE_XAU_CLOSED" if xau_mode_closed else "FRI_AM_USDT_ESTIMATE"
        blend_alpha = 0.0
    elif (
        is_friday
        and first_fri_herat_epoch is not None
        and 0 <= (ts - int(first_fri_herat_epoch)) < blend_window_sec
        and herat_fresh
        and est_prev_anchor is not None
    ):
        # Smooth transition from Thursday anchor estimate (with Thursday USDT!) to live Friday Herat print
        blend_alpha = max(0.0, min(1.0, (ts - int(first_fri_herat_epoch)) / float(max(1, blend_window_sec))))
        herat_used = (1.0 - blend_alpha) * est_prev_anchor + blend_alpha * float(herat_price)  # type: ignore[arg-type]
        mode = MODE_WKND_XAU_CLOSED if xau_mode_closed else MODE_NORMAL
        reason = "FRI_OPEN_SMOOTH_BLEND"
    elif herat_fresh:
        herat_used = float(herat_price)  # type: ignore[arg-type]
        mode = MODE_WKND_XAU_CLOSED if xau_mode_closed else MODE_NORMAL
        reason = "XAU_CLOSED_FROZEN_FRI" if xau_mode_closed else "LIVE_FRESH"
    elif (
        herat_valid
        and herat_age is not None
        and max_fresh_age_sec < herat_age <= silence_est_max_sec
        and est_herat is not None
    ):
        herat_used = est_herat
        mode = MODE_WKND_XAU_CLOSED if xau_mode_closed else MODE_HERAT_SILENCE_EST
        reason = "INTRADAY_HERAT_SILENCE_USDT_EST"
        blend_alpha = 0.0
    else:
        return ParityBubbleResult(
            ts, MODE_HERAT_MISSING, False, ab_f, None, xau_used, None, None, None, None,
            herat_age, xau_age, usdt_age, 0.0, paxg_feat, "HERAT_MISSING_GT_60M", None,
        )

    implied = herat_used * xau_used * PARITY_FACTOR
    if not math.isfinite(implied) or implied <= 0.0:
        return ParityBubbleResult(
            ts, MODE_INVALID_INPUT, False, ab_f, herat_used, xau_used, None, None, None, None,
            herat_age, xau_age, usdt_age, blend_alpha, paxg_feat, "IMPLIED_INVALID", None,
        )

    bubble_toman = ab_f - implied
    ratio = ab_f / implied - 1.0
    bubble_pct = ratio * 100.0
    bubble_bps = ratio * 10_000.0
    log_bubble_bps = math.log(ab_f / implied) * 10_000.0
    if not is_valid_bubble_bps(bubble_bps) or not is_valid_bubble_bps(log_bubble_bps):
        return ParityBubbleResult(
            ts, MODE_INVALID_INPUT, False, ab_f, herat_used, xau_used, implied,
            None, None, None,
            herat_age, xau_age, usdt_age, blend_alpha, paxg_feat, "BUBBLE_OUT_OF_BOUNDS", None,
        )

    return ParityBubbleResult(
        origin_epoch=ts,
        mode=mode,
        parity_valid=True,
        abshodeh_price=ab_f,
        herat_used=herat_used,
        xau_used=xau_used,
        implied_mesghal=implied,
        bubble_toman=bubble_toman,
        bubble_pct=bubble_pct,
        bubble_bps=bubble_bps,
        herat_age_sec=herat_age,
        xau_age_sec=xau_age,
        usdt_age_sec=usdt_age,
        blend_alpha=blend_alpha,
        paxg_wknd_move_bps=paxg_feat,
        reason=reason,
        log_bubble_bps=log_bubble_bps,
    )
