"""Pure-stdlib read-only reader for the Phase 2B/2C Bubble Shadow SQLite ledger.

This module intentionally uses ONLY the Python standard library so the operator
web dashboard (`apps/coin_rate_estimator/live_server.py`, running under system
``python3``) can read isolated Shadow timeline data without pulling ML deps or
modifying any production runtime behavior.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import math
import os
from pathlib import Path
import sqlite3
import time
from typing import Any, Mapping, Sequence

DEFAULT_BUBBLE_SHADOW_DIR = Path(
    "/srv/trading-bot/market-data/research-models/bubble-pattern-lab-shadow"
)
DEFAULT_BUBBLE_SHADOW_LEDGER_PATH = DEFAULT_BUBBLE_SHADOW_DIR / "shadow_ledger.sqlite3"
ALLOWED_HORIZONS: tuple[str, ...] = (
    "30m",
    "45m",
    "60m",
    "90m",
    "120m",
    "240m",
    "300m",
)
ALLOWED_MODELS: tuple[str, ...] = (
    "regime_ensemble_v2",
    "lgbm_spreads_plus_patterns",
    "lgbm_quote_spreads",
    "granite_ttm_finetuned",
    "past_state",
)
TEHRAN_TZ = timezone(timedelta(hours=3, minutes=30))

STATE_LABELS_FA: dict[str, str] = {
    "STABLE": "ثابت",
    "MORE_NEGATIVE": "منفی‌تر",
    "MORE_POSITIVE": "مثبت‌تر",
    "TOWARD_PARITY": "به سمت تعادل",
    "ENTER_POSITIVE": "ورود به مثبت",
    "ENTER_NEGATIVE": "ورود به منفی",
    "UNKNOWN": "نامشخص",
}


def _gregorian_to_jalali(gy: int, gm: int, gd: int) -> tuple[int, int, int]:
    """Convert Gregorian date to Jalali (Persian) `(jy, jm, jd)` in pure stdlib."""

    g_d_m = [0, 31, 59, 90, 120, 151, 181, 212, 243, 273, 304, 334]
    if gy > 1600:
        jy = 979
        gy -= 1600
    else:
        jy = 0
        gy -= 621
    gy2 = gy + 1 if gm > 2 else gy
    days = (
        (365 * gy)
        + ((gy2 + 3) // 4)
        - ((gy2 + 99) // 100)
        + ((gy2 + 399) // 400)
        - 80
        + gd
        + g_d_m[gm - 1]
    )
    jy += 33 * (days // 12053)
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
    return int(jy), int(jm), int(jd)


def _format_tehran_ts(epoch: int) -> dict[str, str]:
    dt = datetime.fromtimestamp(int(epoch), TEHRAN_TZ)
    jy, jm, jd = _gregorian_to_jalali(dt.year, dt.month, dt.day)
    time_s = f"{dt.hour:02d}:{dt.minute:02d}"
    date_j = f"{jy:04d}/{jm:02d}/{jd:02d}"
    return {
        "time": time_s,
        "date_jalali": date_j,
        "jalali_dt": f"{date_j} {time_s}",
        "iso_tehran": dt.strftime("%Y-%m-%d %H:%M"),
    }


def _resolve_ledger_path(ledger_path: Path | None) -> Path:
    if ledger_path is not None:
        return Path(ledger_path)
    env_val = os.environ.get("BUBBLE_LAB_SHADOW_LEDGER_PATH", "").strip()
    if env_val:
        return Path(env_val)
    return DEFAULT_BUBBLE_SHADOW_LEDGER_PATH


def _open_readonly_sqlite(path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=2.0)
    try:
        conn.execute("SELECT 1 FROM shadow_predictions LIMIT 1").fetchone()
        return conn
    except sqlite3.OperationalError:
        conn.close()
        imm = sqlite3.connect(f"file:{path}?mode=ro&immutable=1", uri=True, timeout=2.0)
        try:
            imm.execute("SELECT 1 FROM shadow_predictions LIMIT 1").fetchone()
        except Exception:
            imm.close()
            raise
        return imm


def _first_param(query: Mapping[str, Sequence[str]] | None, key: str) -> str:
    if not query or key not in query:
        return ""
    vals = query[key]
    if not vals:
        return ""
    return str(vals[0]).strip()


def _safe_read_json(path: Path | None) -> dict[str, Any]:
    if path is None or not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _parse_int_hours(query: Mapping[str, Sequence[str]] | None) -> int:
    raw = _first_param(query, "hours")
    if not raw:
        return 48
    try:
        val = int(raw)
    except ValueError:
        return 48
    return max(6, min(168, val))


def load_bubble_shadow_tab_pills(
    ledger_path: Path | None = None,
    *,
    now_epoch: int | None = None,
) -> dict[str, Any]:
    """Return compact read-only telemetry for the workspace tab pill."""

    resolved = _resolve_ledger_path(ledger_path)
    if not resolved.exists():
        return {}
    try:
        conn = _open_readonly_sqlite(resolved)
    except (OSError, sqlite3.Error):
        return {}
    try:
        now_ep = int(now_epoch) if now_epoch is not None else int(time.time())
        cutoff_ep = now_ep - 48 * 3600
        row = conn.execute(
            """
            SELECT bar_end_epoch, horizon, parity_price_toman, pred_final_bps, sigma_bps
            FROM shadow_predictions
            WHERE is_pre_maturity = 1 AND model = 'regime_ensemble_v2' AND horizon = '30m'
            ORDER BY bar_end_epoch DESC
            LIMIT 1
            """
        ).fetchone()
        cnt = conn.execute(
            """
            SELECT COUNT(*),
                   SUM(CASE WHEN matured_at_utc IS NOT NULL THEN 1 ELSE 0 END)
            FROM shadow_predictions
            WHERE is_pre_maturity = 1 AND model = 'regime_ensemble_v2' AND horizon = '30m'
              AND (bar_end_epoch >= ? OR target_epoch >= ?)
            """,
            (cutoff_ep, cutoff_ep),
        ).fetchone()
    except sqlite3.Error:
        return {}
    finally:
        conn.close()

    total_48h = int(cnt[0] or 0) if cnt else 0
    matured_48h = int(cnt[1] or 0) if cnt else 0
    if not row:
        return {"available": False, "total_48h": total_48h, "matured_48h": matured_48h}
    bar_ep, horizon, parity, pred_final_bps, _sigma_bps = row
    pred_toman = int(round(float(pred_final_bps) * float(parity) / 10_000.0))
    ts = _format_tehran_ts(int(bar_ep))
    return {
        "available": True,
        "horizon": str(horizon),
        "origin_time": ts["time"],
        "pred_bubble_toman": pred_toman,
        "total_48h": total_48h,
        "matured_48h": matured_48h,
    }


def build_bubble_shadow_timeline_document(
    query: Mapping[str, Sequence[str]] | None = None,
    *,
    ledger_path: Path | None = None,
    meta_path: Path | None = None,
    live_vs_prod_path: Path | None = None,
    now_epoch: int | None = None,
) -> dict[str, Any]:
    """Build the 48-hour (or configurable 6-168h) Bubble Shadow timeline JSON payload."""

    raw_horizon = _first_param(query, "horizon")
    horizon = raw_horizon if raw_horizon in ALLOWED_HORIZONS else "30m"
    raw_model = _first_param(query, "model")
    model = raw_model if raw_model in ALLOWED_MODELS else "regime_ensemble_v2"
    hours = _parse_int_hours(query)

    resolved_ledger = _resolve_ledger_path(ledger_path)
    resolved_meta = meta_path or (resolved_ledger.parent / "shadow_bundle_meta.json")
    resolved_lvp = live_vs_prod_path or (resolved_ledger.parent / "live_vs_prod_report.json")
    now_ep = int(now_epoch) if now_epoch is not None else int(time.time())

    if not resolved_ledger.exists():
        return {
            "available": False,
            "error": "دفتر ثبت مدل Shadow هنوز ایجاد نشده است.",
            "horizon": horizon,
            "model": model,
            "hours": hours,
            "allowed_horizons": list(ALLOWED_HORIZONS),
            "allowed_models": list(ALLOWED_MODELS),
            "points": [],
            "latest_horizons": [],
            "summary": {},
        }

    cutoff_ep = now_ep - hours * 3600
    conn = _open_readonly_sqlite(resolved_ledger)
    try:
        rows = conn.execute(
            """
            SELECT bar_end_epoch, horizon, minutes, model, bundle_id,
                   target_epoch, crosses_overnight, start_bubble_bps,
                   parity_price_toman, abshodeh_price_toman,
                   pred_change_bps, pred_final_bps, sigma_bps,
                   prob_stable, prob_more_negative, prob_more_positive, prob_toward_parity,
                   predicted_state, matured_at_utc, matched_bar_epoch,
                   actual_final_bps, actual_change_bps, actual_state,
                   abs_error_bps, zero_abs_error_bps, dir_hit, brier_score
            FROM shadow_predictions
            WHERE is_pre_maturity = 1
              AND model = ?
              AND horizon = ?
              AND (bar_end_epoch >= ? OR target_epoch >= ?)
            ORDER BY target_epoch ASC, bar_end_epoch ASC
            """,
            (model, horizon, cutoff_ep, cutoff_ep),
        ).fetchall()

        price_rows = conn.execute(
            """
            SELECT DISTINCT bar_end_epoch, abshodeh_price_toman, parity_price_toman, start_bubble_bps
            FROM shadow_predictions
            WHERE bar_end_epoch >= ?
            """,
            (cutoff_ep - 86_400,),
        ).fetchall()
        bar_prices: dict[int, tuple[float, float, float]] = {
            int(ep): (float(absh), float(par), float(sbps))
            for ep, absh, par, sbps in price_rows
        }

        latest_horizon_rows = conn.execute(
            """
            SELECT bar_end_epoch, horizon, minutes, target_epoch, crosses_overnight,
                   start_bubble_bps, parity_price_toman, abshodeh_price_toman,
                   pred_change_bps, pred_final_bps, sigma_bps, predicted_state,
                   prob_toward_parity, prob_more_negative, prob_more_positive, prob_stable
            FROM shadow_predictions
            WHERE is_pre_maturity = 1
              AND model = ?
              AND bar_end_epoch = (
                  SELECT MAX(bar_end_epoch)
                  FROM shadow_predictions
                  WHERE is_pre_maturity = 1 AND model = ?
              )
            ORDER BY minutes ASC
            """,
            (model, model),
        ).fetchall()

        run_row = conn.execute(
            """
            SELECT run_id, finished_at_utc, status, bundle_id, latest_bar_epoch,
                   offers_total, quotes_total, inserted_rows, settled_rows
            FROM shadow_runs
            ORDER BY run_id DESC
            LIMIT 1
            """
        ).fetchone()
    finally:
        conn.close()

    points: list[dict[str, Any]] = []
    matured_errs_toman: list[float] = []
    matured_zero_toman: list[float] = []
    matured_errs_bps: list[float] = []
    matured_zero_bps: list[float] = []
    dir_hits: list[int] = []
    briers: list[float] = []

    for row in rows:
        (
            bar_ep,
            h_str,
            minutes_i,
            _m_str,
            bundle_id,
            target_ep,
            crosses_ov,
            start_bps,
            parity,
            abshodeh,
            pred_chg_bps,
            pred_fin_bps,
            sigma_bps,
            p_st,
            p_mn,
            p_mp,
            p_tp,
            pred_state,
            matured_utc,
            matched_ep,
            act_fin_bps,
            act_chg_bps,
            act_state,
            abs_err_bps,
            zero_err_bps,
            dir_hit,
            brier_val,
        ) = row

        origin_ep_i = int(bar_ep)
        target_ep_i = int(target_ep)
        par_f = float(parity)
        absh_f = float(abshodeh)
        pred_fin_f = float(pred_fin_bps)
        pred_chg_f = float(pred_chg_bps)
        sig_f = float(sigma_bps)

        orig_ts = _format_tehran_ts(origin_ep_i)
        tgt_ts = _format_tehran_ts(target_ep_i)
        orig_bub_toman = int(round(absh_f - par_f))
        pred_bub_toman = int(round(pred_fin_f * par_f / 10_000.0))
        pred_chg_toman = int(round(pred_chg_f * par_f / 10_000.0))
        pred_absh_toman = int(round(par_f * (1.0 + pred_fin_f / 10_000.0)))
        sigma_toman = int(round(sig_f * par_f / 10_000.0))

        is_matured = matured_utc is not None and act_fin_bps is not None
        status = "matured" if is_matured else "pending"

        target_absh_toman: int | None = None
        target_par_toman: int | None = None
        act_bub_toman: int | None = None
        act_fin_out: float | None = None
        act_chg_out: float | None = None
        act_state_out: str | None = None
        act_state_fa: str | None = None
        err_toman: int | None = None
        abs_err_toman: int | None = None
        abs_err_bps_out: float | None = None
        zero_err_bps_out: float | None = None
        dir_hit_out: int | None = int(dir_hit) if dir_hit is not None else None
        brier_out: float | None = (
            round(float(brier_val), 4)
            if brier_val is not None and math.isfinite(float(brier_val))
            else None
        )

        if is_matured:
            act_fin_out = round(float(act_fin_bps), 2)
            act_chg_out = round(float(act_chg_bps), 2) if act_chg_bps is not None else None
            act_state_out = str(act_state or "UNKNOWN")
            act_state_fa = STATE_LABELS_FA.get(act_state_out, act_state_out)
            t_lookup = bar_prices.get(int(matched_ep)) if matched_ep is not None else None
            target_par_f = t_lookup[1] if t_lookup is not None else par_f
            target_par_toman = int(round(target_par_f))
            act_bub_toman = int(round(float(act_fin_bps) * target_par_f / 10_000.0))
            target_absh_toman = (
                int(round(t_lookup[0]))
                if t_lookup is not None
                else int(round(target_par_f + act_bub_toman))
            )
            err_toman = act_bub_toman - pred_bub_toman
            abs_err_toman = abs(err_toman)
            if abs_err_bps is not None and math.isfinite(float(abs_err_bps)):
                abs_err_bps_out = round(float(abs_err_bps), 2)
                matured_errs_bps.append(float(abs_err_bps))
            if zero_err_bps is not None and math.isfinite(float(zero_err_bps)):
                zero_err_bps_out = round(float(zero_err_bps), 2)
                matured_zero_bps.append(float(zero_err_bps))
            matured_errs_toman.append(float(abs_err_toman))
            matured_zero_toman.append(abs(float(act_bub_toman - orig_bub_toman)))
            if dir_hit_out is not None:
                dir_hits.append(dir_hit_out)
            if brier_out is not None:
                briers.append(brier_out)

        pred_state_s = str(pred_state)
        points.append(
            {
                "origin_epoch": origin_ep_i,
                "target_epoch": target_ep_i,
                "matched_bar_epoch": int(matched_ep) if matched_ep is not None else None,
                "horizon": str(h_str),
                "minutes": int(minutes_i),
                "bundle_id": str(bundle_id),
                "crosses_overnight": bool(crosses_ov),
                "status": status,
                "origin_time": orig_ts["time"],
                "origin_jalali": orig_ts["jalali_dt"],
                "target_time": tgt_ts["time"],
                "target_date_jalali": tgt_ts["date_jalali"],
                "target_jalali": tgt_ts["jalali_dt"],
                "origin_abshodeh_toman": int(round(absh_f)),
                "origin_parity_toman": int(round(par_f)),
                "origin_bubble_bps": round(float(start_bps), 2),
                "origin_bubble_toman": orig_bub_toman,
                "pred_change_bps": round(pred_chg_f, 2),
                "pred_final_bps": round(pred_fin_f, 2),
                "pred_bubble_toman": pred_bub_toman,
                "pred_change_toman": pred_chg_toman,
                "pred_abshodeh_toman": pred_absh_toman,
                "sigma_bps": round(sig_f, 2),
                "sigma_toman": sigma_toman,
                "predicted_state": pred_state_s,
                "predicted_state_fa": STATE_LABELS_FA.get(pred_state_s, pred_state_s),
                "prob_toward_parity": round(float(p_tp), 3),
                "prob_more_negative": round(float(p_mn), 3),
                "prob_more_positive": round(float(p_mp), 3),
                "prob_stable": round(float(p_st), 3),
                "target_abshodeh_toman": target_absh_toman,
                "target_parity_toman": target_par_toman,
                "actual_bubble_toman": act_bub_toman,
                "actual_final_bps": act_fin_out,
                "actual_change_bps": act_chg_out,
                "actual_state": act_state_out,
                "actual_state_fa": act_state_fa,
                "error_toman": err_toman,
                "abs_error_toman": abs_err_toman,
                "abs_error_bps": abs_err_bps_out,
                "zero_abs_error_bps": zero_err_bps_out,
                "dir_hit": dir_hit_out,
                "brier_score": brier_out,
            }
        )

    latest_point = max(points, key=lambda p: p["origin_epoch"]) if points else None
    matured_points = [p for p in points if p["status"] == "matured"]
    pending_points = [p for p in points if p["status"] == "pending"]
    latest_matured = (
        max(matured_points, key=lambda p: p["target_epoch"]) if matured_points else None
    )

    mae_bps = (
        round(sum(matured_errs_bps) / len(matured_errs_bps), 2)
        if matured_errs_bps
        else None
    )
    zero_mae_bps = (
        round(sum(matured_zero_bps) / len(matured_zero_bps), 2)
        if matured_zero_bps
        else None
    )
    skill_pct = (
        round(100.0 * (1.0 - (sum(matured_errs_bps) / sum(matured_zero_bps))), 2)
        if matured_errs_bps and sum(matured_zero_bps) > 0.0
        else None
    )
    mae_toman = (
        int(round(sum(matured_errs_toman) / len(matured_errs_toman)))
        if matured_errs_toman
        else None
    )
    zero_mae_toman = (
        int(round(sum(matured_zero_toman) / len(matured_zero_toman)))
        if matured_zero_toman
        else None
    )
    toman_saved = (
        int(zero_mae_toman - mae_toman)
        if mae_toman is not None and zero_mae_toman is not None
        else None
    )
    dir_acc = (
        round(sum(dir_hits) / len(dir_hits), 3) if dir_hits else None
    )
    t_brier = (
        round(sum(briers) / len(briers), 4) if briers else None
    )

    latest_horizons: list[dict[str, Any]] = []
    for lr in latest_horizon_rows:
        (
            l_bar_ep,
            l_h,
            l_min,
            l_tgt_ep,
            l_ov,
            l_start_bps,
            l_par,
            l_absh,
            l_pred_chg,
            l_pred_fin,
            l_sig,
            l_state,
            l_tp,
            l_mn,
            l_mp,
            l_st,
        ) = lr
        l_par_f = float(l_par)
        l_absh_f = float(l_absh)
        l_tgt_ts = _format_tehran_ts(int(l_tgt_ep))
        l_orig_ts = _format_tehran_ts(int(l_bar_ep))
        l_state_s = str(l_state)
        latest_horizons.append(
            {
                "horizon": str(l_h),
                "minutes": int(l_min),
                "origin_epoch": int(l_bar_ep),
                "origin_jalali": l_orig_ts["jalali_dt"],
                "target_epoch": int(l_tgt_ep),
                "target_time": l_tgt_ts["time"],
                "target_jalali": l_tgt_ts["jalali_dt"],
                "crosses_overnight": bool(l_ov),
                "origin_bubble_toman": int(round(l_absh_f - l_par_f)),
                "origin_bubble_bps": round(float(l_start_bps), 2),
                "pred_bubble_toman": int(round(float(l_pred_fin) * l_par_f / 10_000.0)),
                "pred_change_toman": int(round(float(l_pred_chg) * l_par_f / 10_000.0)),
                "pred_final_bps": round(float(l_pred_fin), 2),
                "pred_change_bps": round(float(l_pred_chg), 2),
                "sigma_toman": int(round(float(l_sig) * l_par_f / 10_000.0)),
                "predicted_state": l_state_s,
                "predicted_state_fa": STATE_LABELS_FA.get(l_state_s, l_state_s),
                "prob_toward_parity": round(float(l_tp), 3),
                "prob_more_negative": round(float(l_mn), 3),
                "prob_more_positive": round(float(l_mp), 3),
                "prob_stable": round(float(l_st), 3),
            }
        )

    latest_run: dict[str, Any] = {}
    if run_row:
        r_ep = run_row[4]
        latest_run = {
            "run_id": int(run_row[0]),
            "finished_at_utc": str(run_row[1]),
            "finished_tehran_jalali": _format_tehran_ts(int(datetime.fromisoformat(str(run_row[1]).replace("Z", "+00:00")).timestamp()))["jalali_dt"]
            if run_row[1]
            else "",
            "status": str(run_row[2]),
            "bundle_id": str(run_row[3]),
            "latest_bar_epoch": int(r_ep) if r_ep is not None else None,
            "latest_bar_jalali": _format_tehran_ts(int(r_ep))["jalali_dt"] if r_ep is not None else "",
            "offers_total": int(run_row[5]) if run_row[5] is not None else None,
            "quotes_total": int(run_row[6]) if run_row[6] is not None else None,
            "inserted_rows": int(run_row[7] or 0),
            "settled_rows": int(run_row[8] or 0),
        }

    bundle_meta = _safe_read_json(resolved_meta)
    lvp = _safe_read_json(resolved_lvp)
    promo = lvp.get("promotion_readiness") if isinstance(lvp.get("promotion_readiness"), dict) else {}

    span_hours = (
        round((points[-1]["target_epoch"] - points[0]["origin_epoch"]) / 3600.0, 1)
        if len(points) >= 2
        else 0.0
    )

    return {
        "available": True,
        "generated_at_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "horizon": horizon,
        "model": model,
        "hours": hours,
        "allowed_horizons": list(ALLOWED_HORIZONS),
        "allowed_models": list(ALLOWED_MODELS),
        "points": points,
        "latest_horizons": latest_horizons,
        "latest_run": latest_run,
        "bundle_id": str(bundle_meta.get("bundle_id") or latest_run.get("bundle_id") or ""),
        "promotion_readiness": promo,
        "distinct_tehran_days": int(lvp.get("distinct_tehran_days") or 0),
        "summary": {
            "total_points": len(points),
            "matured_count": len(matured_points),
            "pending_count": len(pending_points),
            "span_hours": span_hours,
            "mae_bps": mae_bps,
            "zero_mae_bps": zero_mae_bps,
            "skill_pct": skill_pct,
            "mae_toman": mae_toman,
            "zero_mae_toman": zero_mae_toman,
            "toman_saved": toman_saved,
            "dir_acc": dir_acc,
            "dir_n": len(dir_hits),
            "transition_brier": t_brier,
            "latest_point": latest_point,
            "latest_matured_point": latest_matured,
            "first_origin_jalali": points[0]["origin_jalali"] if points else "",
            "last_target_jalali": points[-1]["target_jalali"] if points else "",
        },
    }
