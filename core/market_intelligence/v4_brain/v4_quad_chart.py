"""V4.0.1 Full-Screen 4-Panel Chart Builder & Accessible HTML Renderer.

Fixes from external audit:
- Shared synchronized X-axis across all 4 panels + synced vertical crosshair.
- Single-point forecasts rendered clearly with ``origin -> target`` connector + error bar + dot.
- Polylines break cleanly across market-closure gaps (> 3600s).
- Deduplicates predictions by ``origin_epoch`` (latest row id) so dual model IDs never zig-zag.
- Computes 7-day Bubble actuals directly from ``v4_ohlcv_1m.sqlite3`` via ``compute_bubble_parity``.
- Reads newest 40 Desk 5 shock markers from ``news_v4_desk.sqlite3`` (fallback legacy DB) and shows title.
- ``pad.l = 96`` (no clipped 9-digit Toman labels), ``hourCycle: "h23"``, bounded hover ``nearest()``,
  loop-based min/max, ``allow_nan=False``, and ``rect.width <= 0`` guard.
"""

from __future__ import annotations

import html
import json
import math
from pathlib import Path
import sqlite3
from typing import Any
import urllib.parse

from .bubble_parity import compute_bubble_parity
from .clock_calendar import tehran_clock_fields
from .contracts import (
    DEFAULT_NEWS_V33_DB,
    DESK_DB_FILENAMES,
    ENGINE_VERSION,
    V4_DATA_DIR,
    V4_OHLCV_DB,
)


def _ro_conn(path: Path) -> sqlite3.Connection | None:
    if not path.exists():
        return None
    q_p = urllib.parse.quote(str(path.resolve()), safe="/:")
    con = sqlite3.connect(f"file:{q_p}?mode=ro", uri=True, timeout=15.0)
    con.row_factory = sqlite3.Row
    return con


def _fmt_jalali_label(ep: int) -> str:
    clk = tehran_clock_fields(ep)
    return f"{clk['jalali_date']} {int(clk['tehran_hour']):02d}:{int(clk['tehran_minute']):02d}"


def _read_actual_series(
    ocon: sqlite3.Connection | None,
    series_code: str,
    since_ep: int,
    step_sec: int = 900,
    max_ep: int | None = None,
) -> list[dict[str, Any]]:
    if ocon is None:
        return []
    if max_ep is not None and max_ep > 0:
        rows = ocon.execute(
            """
            SELECT bar_epoch, close FROM minute_bars
            WHERE series_code = ? AND close > 0 AND bar_epoch >= ? AND bar_epoch <= ?
            ORDER BY bar_epoch ASC
            """,
            (series_code, max(0, int(since_ep) - 60), int(max_ep) - 60),
        ).fetchall()
    else:
        rows = ocon.execute(
            """
            SELECT bar_epoch, close FROM minute_bars
            WHERE series_code = ? AND close > 0 AND bar_epoch >= ?
            ORDER BY bar_epoch ASC
            """,
            (series_code, max(0, int(since_ep) - 60)),
        ).fetchall()
    out: list[dict[str, Any]] = []
    last_b = -1
    for r in rows:
        ep = int(r[0]) + 60  # closed-bar stamp
        b = (ep // step_sec) * step_sec
        v = float(r[1])
        if not math.isfinite(v):
            continue
        if b == last_b:
            out[-1] = {"ep": ep, "lbl": _fmt_jalali_label(ep), "v": round(v, 2)}
        else:
            last_b = b
            out.append({"ep": ep, "lbl": _fmt_jalali_label(ep), "v": round(v, 2)})
    return out


def _compute_bubble_actual_series(
    ocon: sqlite3.Connection | None,
    since_ep: int,
    step_sec: int = 900,
    max_ep: int | None = None,
) -> list[dict[str, Any]]:
    """Compute continuous closed-bar log_bubble_bps directly from OHLCV (fills full 7-day window!)."""
    if ocon is None:
        return []
    import bisect

    def _load(sc: str, look_back: int = 0) -> tuple[list[int], list[float]]:
        if max_ep is not None and max_ep > 0:
            rows = ocon.execute(
                "SELECT bar_epoch, close FROM minute_bars WHERE series_code = ? AND close > 0 AND bar_epoch >= ? AND bar_epoch <= ? ORDER BY bar_epoch ASC",
                (sc, max(0, int(since_ep) - 60 - look_back), int(max_ep) - 60),
            ).fetchall()
        else:
            rows = ocon.execute(
                "SELECT bar_epoch, close FROM minute_bars WHERE series_code = ? AND close > 0 AND bar_epoch >= ? ORDER BY bar_epoch ASC",
                (sc, max(0, int(since_ep) - 60 - look_back)),
            ).fetchall()
        eps = [int(r[0]) + 60 for r in rows]
        vals = [float(r[1]) for r in rows]
        return eps, vals

    ab_e, ab_v = _load("ABSHODEH_PAPER_TOMORROW")
    if not ab_e:
        return []
    hr_e, hr_v = _load("HERAT_PAPER_TOMORROW", look_back=36 * 3_600)
    x_e, x_v = _load("XAUUSD", look_back=5 * 86_400)
    u_e, u_v = _load("USDT_IRT", look_back=36 * 3_600)

    def _lk(es: list[int], vs: list[float], t: int) -> tuple[int | None, float | None]:
        if not es:
            return None, None
        i = bisect.bisect_right(es, t) - 1
        if i < 0:
            return None, None
        return es[i], vs[i]

    # Keep the LAST bar in each 15m bucket (matches _read_actual_series alignment!)
    out: list[dict[str, Any]] = []
    last_b = -1
    for i_ab in range(len(ab_e)):
        ep = ab_e[i_ab]
        b = (ep // step_sec) * step_sec
        h_ep, h_px = _lk(hr_e, hr_v, ep)
        x_ep, x_px = _lk(x_e, x_v, ep)
        u_ep, u_px = _lk(u_e, u_v, ep)
        _, u_hr = _lk(u_e, u_v, h_ep) if h_ep is not None else (None, None)
        res = compute_bubble_parity(
            origin_epoch=ep,
            abshodeh_price=ab_v[i_ab],
            herat_price=h_px, herat_epoch=h_ep,
            xau_price=x_px, xau_epoch=x_ep,
            usdt_now=u_px, usdt_epoch=u_ep, usdt_at_last_herat=u_hr,
            frozen_xau_close=x_px,
        )
        if res.parity_valid and res.log_bubble_bps is not None and math.isfinite(res.log_bubble_bps):
            pt = {"ep": ep, "lbl": _fmt_jalali_label(ep), "v": round(res.log_bubble_bps, 2)}
            if b == last_b:
                out[-1] = pt
            else:
                last_b = b
                out.append(pt)
    return out


def _read_desk_predictions(
    db_path: Path,
    horizon_min: int,
    since_ep: int,
    *,
    is_bubble: bool = False,
    max_ep: int | None = None,
) -> list[dict[str, Any]]:
    con = _ro_conn(db_path)
    if con is None:
        return []
    cap_ep = int(max_ep) if (max_ep is not None and int(max_ep) > 0) else 2_147_483_647
    try:
        rows = con.execute(
            """
            SELECT id, origin_epoch, target_epoch, origin_value, pred_value,
                   pred_return_bps, q10_bps, q90_bps, pred_prob, pred_direction
            FROM desk_head_ledger
            WHERE horizon_min = ? AND origin_epoch >= ? AND origin_epoch <= ?
            ORDER BY origin_epoch ASC, id ASC
            """,
            (int(horizon_min), int(since_ep), cap_ep),
        ).fetchall()
        dedup: dict[int, dict[str, Any]] = {}
        for r in rows:
            ov = float(r["origin_value"]) if r["origin_value"] is not None else None
            pv = float(r["pred_value"]) if r["pred_value"] is not None else None
            if ov is None or pv is None or not (math.isfinite(ov) and math.isfinite(pv)):
                continue
            q10 = float(r["q10_bps"]) if r["q10_bps"] is not None else 0.0
            q90 = float(r["q90_bps"]) if r["q90_bps"] is not None else 0.0
            ret_f = float(r["pred_return_bps"]) if r["pred_return_bps"] is not None else 0.0
            prob_f = float(r["pred_prob"]) if r["pred_prob"] is not None else 0.5
            if not (math.isfinite(q10) and math.isfinite(q90) and math.isfinite(ret_f) and math.isfinite(prob_f)):
                continue
            if is_bubble:
                lo_v = max(-2400.0, min(2400.0, ov + q10))
                hi_v = max(-2400.0, min(2400.0, ov + q90))
            else:
                lo_v = ov * math.exp(q10 / 10_000.0)
                hi_v = ov * math.exp(q90 / 10_000.0)
            oep = int(r["origin_epoch"])
            dedup[oep] = {
                "ep": int(r["target_epoch"]),
                "origin_ep": oep,
                "lbl": _fmt_jalali_label(int(r["target_epoch"])),
                "origin": round(ov, 2),
                "pred": round(pv, 2),
                "lo": round(lo_v, 2),
                "hi": round(hi_v, 2),
                "ret_bps": round(ret_f, 2),
                "prob": round(prob_f, 3),
                "dir": str(r["pred_direction"]),
            }
        return [dedup[k] for k in sorted(dedup)]
    finally:
        con.close()


def _read_master_predictions(
    db_path: Path,
    horizon_min: int,
    since_ep: int,
    *,
    max_ep: int | None = None,
) -> list[dict[str, Any]]:
    con = _ro_conn(db_path)
    if con is None:
        return []
    cap_ep = int(max_ep) if (max_ep is not None and int(max_ep) > 0) else 2_147_483_647
    try:
        rows = con.execute(
            """
            SELECT id, origin_epoch, target_epoch, origin_price, pred_price,
                   pred_return_bps, q10_bps, q90_bps, pred_prob, pred_direction
            FROM master_signals_ledger
            WHERE horizon_min = ? AND origin_epoch >= ? AND origin_epoch <= ?
            ORDER BY origin_epoch ASC, id ASC
            """,
            (int(horizon_min), int(since_ep), cap_ep),
        ).fetchall()
        dedup: dict[int, dict[str, Any]] = {}
        for r in rows:
            if r["origin_price"] is None or r["pred_price"] is None:
                continue
            op = float(r["origin_price"])
            pp = float(r["pred_price"])
            if not (math.isfinite(op) and math.isfinite(pp)):
                continue
            q10 = float(r["q10_bps"]) if r["q10_bps"] is not None else 0.0
            q90 = float(r["q90_bps"]) if r["q90_bps"] is not None else 0.0
            ret_f = float(r["pred_return_bps"]) if r["pred_return_bps"] is not None else 0.0
            prob_f = float(r["pred_prob"]) if r["pred_prob"] is not None else 0.5
            if not (math.isfinite(q10) and math.isfinite(q90) and math.isfinite(ret_f) and math.isfinite(prob_f)):
                continue
            oep = int(r["origin_epoch"])
            dedup[oep] = {
                "ep": int(r["target_epoch"]),
                "origin_ep": oep,
                "lbl": _fmt_jalali_label(int(r["target_epoch"])),
                "origin": round(op, 0),
                "pred": round(pp, 0),
                "lo": round(op * math.exp(q10 / 10_000.0), 0),
                "hi": round(op * math.exp(q90 / 10_000.0), 0),
                "ret_bps": round(ret_f, 2),
                "prob": round(prob_f, 3),
                "dir": str(r["pred_direction"]),
            }
        return [dedup[k] for k in sorted(dedup)]
    finally:
        con.close()


def _read_news_shock_markers(
    data_dir: Path,
    news_db: Path,
    since_ep: int,
    *,
    max_ep: int | None = None,
) -> list[dict[str, Any]]:
    """Single-source-of-truth shock markers: NEVER leaks unfiltered non-Iran legacy DB rows!"""
    from .desk_news import _IRAN_GEO_ANCHOR_RE, _NON_IRAN_GEO_RE, normalize_news_text

    cap_ep = int(max_ep) if (max_ep is not None and int(max_ep) > 0) else 2_147_483_647
    v4_ndb = data_dir / DESK_DB_FILENAMES["NEWS_EVENTS"]
    con = _ro_conn(v4_ndb)
    if con is not None:
        try:
            n_eval = int(
                con.execute(
                    "SELECT COUNT(*) FROM desk_head_ledger WHERE horizon_min = 60 AND origin_epoch >= ? AND origin_epoch <= ?",
                    (int(since_ep), cap_ep),
                ).fetchone()[0]
            )
            if n_eval > 0:
                rows = con.execute(
                    """
                    SELECT MAX(origin_epoch) AS ep, reasoning_fa
                    FROM desk_head_ledger
                    WHERE horizon_min = 60 AND origin_epoch >= ? AND origin_epoch <= ? AND pred_prob >= 0.70 AND reasoning_fa != ''
                    GROUP BY origin_epoch / 3600
                    ORDER BY ep DESC
                    LIMIT 40
                    """,
                    (int(since_ep), cap_ep),
                ).fetchall()
                markers: list[dict[str, Any]] = []
                for r in reversed(rows):
                    ep_m = int(r[0])
                    markers.append({"ep": ep_m, "lbl": _fmt_jalali_label(ep_m), "title": str(r[1])[:90]})
                return markers
        except sqlite3.Error:
            pass
        finally:
            con.close()

    lcon = _ro_conn(news_db)
    if lcon is None:
        return []
    try:
        a_cols = {r[1] for r in lcon.execute("PRAGMA table_info(news_analyses)").fetchall()}
        an_clause = "AND COALESCE(a.analyzed_epoch, 0) <= ?" if "analyzed_epoch" in a_cols else ""
        q_params: tuple[int, ...] = (int(since_ep), cap_ep, cap_ep) if an_clause else (int(since_ep), cap_ep)
        rows = lcon.execute(
            f"""
            SELECT c.published_epoch, COALESCE(a.headline_fa, c.canonical_title) AS title,
                   UPPER(COALESCE(a.event_theme, '')) AS theme
            FROM news_clusters c
            JOIN news_analyses a ON a.cluster_id = c.cluster_id
            WHERE UPPER(a.relevance) = 'HIGH'
              AND UPPER(COALESCE(a.escalation_level, '')) = 'REGIME_SHIFT'
              AND UPPER(COALESCE(a.event_status, '')) IN ('OCCURRED', '')
              AND (
                    UPPER(COALESCE(a.action_ladder, '')) = 'L4_KINETIC_CLOSURE'
                    OR UPPER(COALESCE(a.event_theme, '')) IN (
                        'DIRECT_MILITARY_ESCALATION',
                        'HORMUZ_MARITIME_INCIDENTS',
                        'IRAN_CBI_FX_POLICY',
                        'FED_RATE_POLICY'
                    )
                  )
              AND c.published_epoch >= ?
              AND c.published_epoch <= ?
              {an_clause}
            ORDER BY c.published_epoch DESC
            LIMIT 40
            """,
            q_params,
        ).fetchall()
        filtered: list[dict[str, Any]] = []
        for r in reversed(rows):
            title_s = str(r[1] or "")
            theme_s = str(r[2] or "")
            norm_t = normalize_news_text(title_s)
            if theme_s != "FED_RATE_POLICY" and _NON_IRAN_GEO_RE.search(norm_t) and not _IRAN_GEO_ANCHOR_RE.search(norm_t):
                continue
            filtered.append({"ep": int(r[0]), "lbl": _fmt_jalali_label(int(r[0])), "title": title_s[:90]})
        return filtered
    except sqlite3.Error:
        return []
    finally:
        lcon.close()


def build_v4_quad_chart_json(
    *,
    data_dir: Path | str = V4_DATA_DIR,
    ohlcv_db: Path | str = V4_OHLCV_DB,
    news_db: Path | str = DEFAULT_NEWS_V33_DB,
    horizon_min: int = 60,
    range_days: int = 3,
) -> dict[str, Any]:
    """Build compact pure-stdlib JSON payload for the 4-panel V4.0.1 chart."""
    root = Path(data_dir)
    ocon = _ro_conn(Path(ohlcv_db))
    try:
        max_ep = 0
        if ocon is not None:
            row = ocon.execute(
                "SELECT MAX(bar_epoch) FROM minute_bars WHERE series_code = 'ABSHODEH_PAPER_TOMORROW' AND close > 0"
            ).fetchone()
            if row is None or row[0] is None:
                row = ocon.execute("SELECT MAX(bar_epoch) FROM minute_bars WHERE close > 0").fetchone()
            max_ep = (int(row[0]) + 60) if (row and row[0] is not None) else 0
        since_ep = max(0, max_ep - int(range_days) * 86_400) if max_ep > 0 else 0

        herat_act = _read_actual_series(ocon, "HERAT_PAPER_TOMORROW", since_ep, max_ep=max_ep)
        xau_act = _read_actual_series(ocon, "XAUUSD", since_ep, max_ep=max_ep)
        ab_act = _read_actual_series(ocon, "ABSHODEH_PAPER_TOMORROW", since_ep, max_ep=max_ep)
        bb_act = _compute_bubble_actual_series(ocon, since_ep, max_ep=max_ep)

        hr_pred = _read_desk_predictions(root / DESK_DB_FILENAMES["HERAT"], horizon_min, since_ep, max_ep=max_ep)
        xau_pred = _read_desk_predictions(root / DESK_DB_FILENAMES["XAU"], horizon_min, since_ep, max_ep=max_ep)
        bb_pred = _read_desk_predictions(root / DESK_DB_FILENAMES["ABSHODEH"], horizon_min, since_ep, is_bubble=True, max_ep=max_ep)
        ap_pred = _read_desk_predictions(root / DESK_DB_FILENAMES["ABSHODEH_PRICE"], horizon_min, since_ep, max_ep=max_ep)
        master_pred = _read_master_predictions(root / "master_v4_brain.sqlite3", horizon_min, since_ep, max_ep=max_ep)
        news_markers = _read_news_shock_markers(root, Path(news_db), since_ep, max_ep=max_ep)

        return {
            "schema_version": "v4_quad_chart_1",
            "engine_version": ENGINE_VERSION,
            "horizon_min": int(horizon_min),
            "range_days": int(range_days),
            "as_of_epoch": max_ep,
            "as_of_jalali": _fmt_jalali_label(max_ep) if max_ep > 0 else "",
            "panels": {
                "HERAT": {"title": "دلار هرات (تومان)", "unit": "تومان", "actual": herat_act, "pred": hr_pred},
                "XAU": {"title": "اونس جهانی (USD)", "unit": "دلار", "actual": xau_act, "pred": xau_pred},
                "ABSHODEH": {"title": "حباب آبشده (log bps)", "unit": "bps", "actual": bb_act, "pred": bb_pred},
                "MASTER": {"title": "قیمت آبشده و مغز مرکزی (تومان)", "unit": "تومان", "actual": ab_act, "pred": master_pred, "desk4_pred": ap_pred},
            },
            "news_shock_markers": news_markers,
        }
    finally:
        if ocon is not None:
            ocon.close()


def render_v4_quad_chart_html(payload: dict[str, Any]) -> str:
    """Render a self-contained, full-screen, accessible Persian RTL 4-panel V4.0.3 chart."""
    data_json = (
        json.dumps(payload, ensure_ascii=False, allow_nan=False)
        .replace("&", "\\u0026")
        .replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace("\u2028", "\\u2028")
        .replace("\u2029", "\\u2029")
    )
    as_of = html.escape(str(payload.get("as_of_jalali") or ""))
    h_min = int(payload.get("horizon_min", 60))
    return f"""<!DOCTYPE html>
<html lang="fa" dir="rtl">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>نمودار چهارگانه موتور V{html.escape(ENGINE_VERSION)}</title>
<style>
  :root {{
    color-scheme: dark;
    --bg: #0b1120;
    --card: #111827;
    --border: #1e293b;
    --text: #e2e8f0;
    --muted: #94a3b8;
    --accent: #38bdf8;
  }}
  * {{ box-sizing: border-box; }}
  body {{ margin: 0; font-family: system-ui, -apple-system, sans-serif; background: var(--bg); color: var(--text); }}
  header {{
    display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 12px;
    padding: 12px 18px; border-bottom: 1px solid var(--border); background: #0f172a;
  }}
  h1 {{ margin: 0; font-size: 16px; font-weight: 700; }}
  .meta {{ font-size: 12px; color: var(--muted); }}
  .controls {{ display: flex; flex-wrap: wrap; align-items: center; gap: 16px; font-size: 12px; }}
  .controls label {{ display: inline-flex; align-items: center; gap: 6px; cursor: pointer; }}
  input[type="checkbox"] {{ accent-color: var(--accent); width: 16px; height: 16px; }}
  input[type="checkbox"]:focus-visible {{ outline: 2px solid #f59e0b; outline-offset: 2px; }}
  main {{ display: grid; grid-template-columns: 1fr; gap: 10px; padding: 10px 14px 18px; }}
  .panel {{ background: var(--card); border: 1px solid var(--border); border-radius: 10px; padding: 8px 10px; }}
  .panel-head {{ display: flex; flex-wrap: wrap; justify-content: space-between; align-items: center; gap: 8px; margin-bottom: 6px; }}
  .panel-head h2 {{ margin: 0; font-size: 13px; font-weight: 600; }}
  .legend {{ display: flex; flex-wrap: wrap; gap: 12px; font-size: 11px; color: var(--muted); }}
  .dot {{ display: inline-block; width: 9px; height: 9px; border-radius: 50%; margin-left: 4px; vertical-align: middle; }}
  .canvas-wrap {{ position: relative; width: 100%; height: 185px; }}
  canvas {{ width: 100%; height: 100%; display: block; }}
  .readout {{ margin-top: 4px; font-size: 11.5px; color: #cbd5e1; min-height: 18px; white-space: normal; overflow-wrap: anywhere; }}
</style>
</head>
<body>
<header>
  <div>
    <h1>نمودار چهارگانه موتور V{html.escape(ENGINE_VERSION)} — افق {h_min} دقیقه</h1>
    <div class="meta">آخرین کندل بسته (تهران / شمسی): {as_of}</div>
  </div>
  <div class="controls" role="group" aria-label="تنظیمات نمایش">
    <label><input id="toggle-desk4" type="checkbox" switch checked>نمایش میز ۴ مستقل</label>
    <label><input id="toggle-shocks" type="checkbox" switch checked>نمایش شوک‌های خبری L4</label>
  </div>
</header>
<main>
  <section class="panel" aria-labelledby="t-herat">
    <div class="panel-head">
      <h2 id="t-herat">۱. دلار هرات (تومان)</h2>
      <div class="legend"><span><i class="dot" style="background:#38bdf8"></i>واقعی</span><span><i class="dot" style="background:#f59e0b"></i>پیش‌بینی میز ۱</span></div>
    </div>
    <div class="canvas-wrap"><canvas id="c-HERAT" role="img" aria-label="نمودار دلار هرات"></canvas></div>
    <div class="readout" id="r-HERAT" aria-live="polite">آمادهٔ نمایش جزئیات لحظه‌ای.</div>
  </section>

  <section class="panel" aria-labelledby="t-xau">
    <div class="panel-head">
      <h2 id="t-xau">۲. اونس جهانی (USD)</h2>
      <div class="legend"><span><i class="dot" style="background:#38bdf8"></i>واقعی</span><span><i class="dot" style="background:#f59e0b"></i>پیش‌بینی میز ۲</span></div>
    </div>
    <div class="canvas-wrap"><canvas id="c-XAU" role="img" aria-label="نمودار اونس جهانی"></canvas></div>
    <div class="readout" id="r-XAU" aria-live="polite">آمادهٔ نمایش جزئیات لحظه‌ای.</div>
  </section>

  <section class="panel" aria-labelledby="t-abshodeh">
    <div class="panel-head">
      <h2 id="t-abshodeh">۳. حباب آبشده (log bps)</h2>
      <div class="legend"><span><i class="dot" style="background:#38bdf8"></i>حباب واقعی</span><span><i class="dot" style="background:#f59e0b"></i>پیش‌بینی میز ۳</span></div>
    </div>
    <div class="canvas-wrap"><canvas id="c-ABSHODEH" role="img" aria-label="نمودار حباب آبشده"></canvas></div>
    <div class="readout" id="r-ABSHODEH" aria-live="polite">آمادهٔ نمایش جزئیات لحظه‌ای.</div>
  </section>

  <section class="panel" aria-labelledby="t-master">
    <div class="panel-head">
      <h2 id="t-master">۴. قیمت آبشده و مغز مرکزی V{html.escape(ENGINE_VERSION)}</h2>
      <div class="legend">
        <span><i class="dot" style="background:#38bdf8"></i>قیمت واقعی</span>
        <span><i class="dot" style="background:#f59e0b"></i>مغز مرکزی (Structural Blend)</span>
        <span><i class="dot" style="background:#a78bfa"></i>میز ۴ مستقل (قیمت آبشده)</span>
        <span><i class="dot" style="background:#f43f5e"></i>شوک خبری L4</span>
      </div>
    </div>
    <div class="canvas-wrap"><canvas id="c-MASTER" role="img" aria-label="نمودار مغز مرکزی"></canvas></div>
    <div class="readout" id="r-MASTER" aria-live="polite">آمادهٔ نمایش جزئیات لحظه‌ای.</div>
  </section>
</main>
<script>
const V4_DATA = {data_json};
const PANEL_KEYS = ["HERAT", "XAU", "ABSHODEH", "MASTER"];
const state = {{ showDesk4: true, showShocks: true, hoverEp: null }};
const GAP_BREAK_SEC = 3600;
const fmtFa = (() => {{
  try {{
    return new Intl.DateTimeFormat("fa-IR-u-ca-persian", {{
      timeZone: "Asia/Tehran", year: "numeric", month: "2-digit", day: "2-digit",
      hour: "2-digit", minute: "2-digit", hourCycle: "h23"
    }});
  }} catch {{ return null; }}
}})();
function formatJalali(ep, fallback) {{
  if (fmtFa && Number.isFinite(ep)) {{
    try {{ return fmtFa.format(new Date(ep * 1000)); }} catch {{}}
  }}
  return fallback || "";
}}
function numFmt(v) {{
  return Number.isFinite(v) ? v.toLocaleString("en-US", {{ maximumFractionDigits: 2 }}) : "—";
}}
function arrMin(arr) {{
  let m = Infinity;
  for (let i = 0; i < arr.length; i++) if (Number.isFinite(arr[i]) && arr[i] < m) m = arr[i];
  return m;
}}
function arrMax(arr) {{
  let m = -Infinity;
  for (let i = 0; i < arr.length; i++) if (Number.isFinite(arr[i]) && arr[i] > m) m = arr[i];
  return m;
}}
function computeGlobalX() {{
  let mn = Infinity, mx = -Infinity;
  for (const k of PANEL_KEYS) {{
    const p = V4_DATA.panels[k] || {{}};
    for (const a of (p.actual || [])) {{ if (Number.isFinite(a.ep)) {{ if (a.ep < mn) mn = a.ep; if (a.ep > mx) mx = a.ep; }} }}
    for (const pr of (p.pred || [])) {{
      if (Number.isFinite(pr.origin_ep) && pr.origin_ep < mn) mn = pr.origin_ep;
      if (Number.isFinite(pr.ep)) {{ if (pr.ep < mn) mn = pr.ep; if (pr.ep > mx) mx = pr.ep; }}
    }}
    if (k === "MASTER" && state.showDesk4) {{
      for (const d of (p.desk4_pred || [])) {{
        if (Number.isFinite(d.origin_ep) && d.origin_ep < mn) mn = d.origin_ep;
        if (Number.isFinite(d.ep)) {{ if (d.ep < mn) mn = d.ep; if (d.ep > mx) mx = d.ep; }}
      }}
    }}
  }}
  if (!Number.isFinite(mn) || !Number.isFinite(mx)) return [0, 3600];
  return [mn, Math.max(mx, mn + 60)];
}}
function drawSegmentedLine(ctx, arr, getX, getY, color, width, dash) {{
  if (!arr.length) return;
  ctx.strokeStyle = color; ctx.lineWidth = width; ctx.setLineDash(dash || []);
  ctx.beginPath();
  let prevEp = null;
  for (let i = 0; i < arr.length; i++) {{
    const pt = arr[i];
    if (prevEp === null || (pt.ep - prevEp) > GAP_BREAK_SEC) {{
      ctx.moveTo(getX(pt), getY(pt));
    }} else {{
      ctx.lineTo(getX(pt), getY(pt));
    }}
    prevEp = pt.ep;
  }}
  ctx.stroke(); ctx.setLineDash([]);
}}
function nearestBounded(arr, targetEp, maxDistSec) {{
  let best = null, bestD = maxDistSec;
  for (let i = 0; i < arr.length; i++) {{
    const d = Math.abs(arr[i].ep - targetEp);
    if (d <= bestD) {{ bestD = d; best = arr[i]; }}
  }}
  return best;
}}
function drawPanel(key, xMin, xMax, forceResize) {{
  const p = (V4_DATA.panels && V4_DATA.panels[key]) || {{}};
  const canvas = document.getElementById("c-" + key);
  const readout = document.getElementById("r-" + key);
  const rect = canvas.getBoundingClientRect();
  if (rect.width <= 120 || rect.height <= 40) return;
  const dpr = window.devicePixelRatio || 1;
  const wantW = Math.floor(rect.width * dpr);
  const wantH = Math.floor(rect.height * dpr);
  if (forceResize || canvas.width !== wantW || canvas.height !== wantH) {{
    canvas.width = wantW;
    canvas.height = wantH;
  }}
  const ctx = canvas.getContext("2d");
  ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
  // Explicit LTR canvas direction prevents RTL empty-state clipping & BiDi minus-sign flipping!
  if ("direction" in ctx) ctx.direction = "ltr";
  const W = rect.width, H = rect.height;
  const pad = {{ l: 96, r: 16, t: 10, b: 24 }};
  const pw = W - pad.l - pad.r, ph = H - pad.t - pad.b;

  const act = p.actual || [];
  const pred = p.pred || [];
  const d4 = (key === "MASTER" && state.showDesk4) ? (p.desk4_pred || []) : [];
  const vals = [];
  for (const x of act) if (Number.isFinite(x.v)) vals.push(x.v);
  for (const x of pred) for (const v of [x.origin, x.lo, x.hi, x.pred]) if (Number.isFinite(v)) vals.push(v);
  for (const x of d4) for (const v of [x.origin, x.pred]) if (Number.isFinite(v)) vals.push(v);
  ctx.clearRect(0, 0, W, H);
  if (!vals.length) {{
    ctx.fillStyle = "#94a3b8"; ctx.font = "13px system-ui"; ctx.textAlign = "left";
    ctx.fillText("داده‌ای برای این بازه موجود نیست", pad.l + 10, pad.t + ph / 2);
    return;
  }}
  let yMin = arrMin(vals), yMax = arrMax(vals);
  if (!Number.isFinite(yMin) || !Number.isFinite(yMax)) return;
  if (yMax <= yMin) yMax = yMin + 1;
  const yPad = (yMax - yMin) * 0.08;
  yMin -= yPad; yMax += yPad;
  const sx = ep => pad.l + ((ep - xMin) / (xMax - xMin)) * pw;
  const sy = v => pad.t + ph - ((v - yMin) / (yMax - yMin)) * ph;

  ctx.lineWidth = 1;
  ctx.setLineDash([]);
  ctx.strokeStyle = "rgba(148,163,184,0.14)"; ctx.fillStyle = "#94a3b8"; ctx.font = "11px system-ui";
  for (let i = 0; i <= 4; i++) {{
    const yv = yMin + ((yMax - yMin) * i) / 4;
    const yy = sy(yv);
    ctx.beginPath(); ctx.moveTo(pad.l, yy); ctx.lineTo(W - pad.r, yy); ctx.stroke();
    ctx.textAlign = "right"; ctx.fillText(numFmt(yv), pad.l - 8, yy + 4);
  }}
  ctx.textAlign = "left"; ctx.fillText(formatJalali(xMin, act[0] ? act[0].lbl : ""), pad.l, H - 6);
  ctx.textAlign = "right"; ctx.fillText(formatJalali(xMax, act.length ? act[act.length-1].lbl : ""), W - pad.r, H - 6);

  if (key === "MASTER" && state.showShocks) {{
    ctx.strokeStyle = "rgba(244,63,94,0.6)"; ctx.setLineDash([4, 4]);
    for (const mk of (V4_DATA.news_shock_markers || [])) {{
      if (mk.ep < xMin || mk.ep > xMax) continue;
      const xx = sx(mk.ep);
      ctx.beginPath(); ctx.moveTo(xx, pad.t); ctx.lineTo(xx, pad.t + ph); ctx.stroke();
    }}
    ctx.setLineDash([]);
  }}

  // 80% conformal band (breaks across gaps; renders error bar for single point!)
  if (pred.length > 1) {{
    let segStart = 0;
    for (let i = 1; i <= pred.length; i++) {{
      if (i === pred.length || (pred[i].ep - pred[i-1].ep) > GAP_BREAK_SEC) {{
        if (i - segStart > 1) {{
          ctx.fillStyle = "rgba(245,158,11,0.18)"; ctx.beginPath();
          for (let j = segStart; j < i; j++) j === segStart ? ctx.moveTo(sx(pred[j].ep), sy(pred[j].hi)) : ctx.lineTo(sx(pred[j].ep), sy(pred[j].hi));
          for (let j = i - 1; j >= segStart; j--) ctx.lineTo(sx(pred[j].ep), sy(pred[j].lo));
          ctx.closePath(); ctx.fill();
        }}
        segStart = i;
      }}
    }}
  }}

  // Actual line (broken cleanly at gaps > 3600s) + dots for isolated single points
  drawSegmentedLine(ctx, act, pt => sx(pt.ep), pt => sy(pt.v), "#38bdf8", 1.8, null);
  for (let i = 0; i < act.length; i++) {{
    const prevGap = i === 0 || (act[i].ep - act[i-1].ep) > GAP_BREAK_SEC;
    const nextGap = i === act.length - 1 || (act[i+1].ep - act[i].ep) > GAP_BREAK_SEC;
    if (prevGap && nextGap) {{
      ctx.fillStyle = "#38bdf8"; ctx.beginPath(); ctx.arc(sx(act[i].ep), sy(act[i].v), 2.5, 0, Math.PI * 2); ctx.fill();
    }}
  }}

  // Desk 4 independent overlay (with visible dot + connector on 1-point forecasts!)
  drawSegmentedLine(ctx, d4, pt => sx(pt.ep), pt => sy(pt.pred), "#a78bfa", 1.5, [5, 3]);
  for (const pt of d4) {{
    const xT = sx(pt.ep), yT = sy(pt.pred);
    if (d4.length <= 12 && Number.isFinite(pt.origin_ep) && Number.isFinite(pt.origin)) {{
      ctx.strokeStyle = "rgba(167,139,250,0.55)"; ctx.setLineDash([3, 3]);
      ctx.beginPath(); ctx.moveTo(sx(pt.origin_ep), sy(pt.origin)); ctx.lineTo(xT, yT); ctx.stroke();
      ctx.setLineDash([]);
    }}
    ctx.fillStyle = "#a78bfa"; ctx.beginPath(); ctx.arc(xT, yT, 3.0, 0, Math.PI * 2); ctx.fill();
  }}

  // Predictions: line segments + single-point origin->target connectors & error bars
  drawSegmentedLine(ctx, pred, pt => sx(pt.ep), pt => sy(pt.pred), "#f59e0b", 2.0, null);
  for (const pt of pred) {{
    const xT = sx(pt.ep), yT = sy(pt.pred), xO = sx(pt.origin_ep), yO = sy(pt.origin);
    ctx.strokeStyle = "rgba(245,158,11,0.55)"; ctx.lineWidth = 1.2;
    ctx.beginPath(); ctx.moveTo(xT, sy(pt.lo)); ctx.lineTo(xT, sy(pt.hi)); ctx.stroke();
    if (pred.length <= 12) {{
      ctx.setLineDash([3, 3]);
      ctx.beginPath(); ctx.moveTo(xO, yO); ctx.lineTo(xT, yT); ctx.stroke();
      ctx.setLineDash([]);
    }}
    ctx.fillStyle = "#f59e0b"; ctx.beginPath(); ctx.arc(xT, yT, 3.0, 0, Math.PI * 2); ctx.fill();
  }}

  // Synchronized vertical crosshair + readout
  if (state.hoverEp !== null && state.hoverEp >= xMin && state.hoverEp <= xMax) {{
    const hx = sx(state.hoverEp);
    ctx.strokeStyle = "rgba(226,232,240,0.45)"; ctx.lineWidth = 1; ctx.setLineDash([2, 2]);
    ctx.beginPath(); ctx.moveTo(hx, pad.t); ctx.lineTo(hx, pad.t + ph); ctx.stroke();
    ctx.setLineDash([]);
    const maxSnap = Math.max(1800, (xMax - xMin) * 0.03);
    const a = nearestBounded(act, state.hoverEp, maxSnap);
    const pr = nearestBounded(pred, state.hoverEp, maxSnap);
    const parts = [formatJalali(Math.round(state.hoverEp), a ? a.lbl : "")];
    if (a) parts.push("واقعی: " + numFmt(a.v) + " " + p.unit);
    if (pr) parts.push("پیش‌بینی: " + numFmt(pr.pred) + " (" + pr.ret_bps + " bps | احتمال صعود " + Math.round(pr.prob * 100) + "%) | باند: [" + numFmt(pr.lo) + " ، " + numFmt(pr.hi) + "]");
    if (key === "MASTER" && state.showShocks) {{
      const mk = nearestBounded(V4_DATA.news_shock_markers || [], state.hoverEp, 3600);
      if (mk && mk.title) parts.push("شوک: " + mk.title);
    }}
    readout.textContent = parts.join("  ·  ");
    if (key === "MASTER" && d4.length) {{
      const d4pt = nearestBounded(d4, state.hoverEp, maxSnap);
      if (d4pt && readout.textContent) readout.textContent += "  ·  میز۴: " + numFmt(d4pt.pred);
    }}
  }}
}}
function bindCanvasEvents() {{
  for (const key of PANEL_KEYS) {{
    const canvas = document.getElementById("c-" + key);
    canvas.addEventListener("pointermove", ev => {{
      const br = canvas.getBoundingClientRect();
      const padL = 96, padR = 16;
      if (br.width <= padL + padR) return;
      const mx = ev.clientX - br.left;
      if (mx < padL || mx > br.width - padR) return;
      const [xMin, xMax] = computeGlobalX();
      state.hoverEp = xMin + ((mx - padL) / (br.width - padL - padR)) * (xMax - xMin);
      renderAll(false);
    }});
    canvas.addEventListener("pointerleave", () => {{
      state.hoverEp = null;
      for (const rk of PANEL_KEYS) {{
        const ro = document.getElementById("r-" + rk);
        if (ro) ro.textContent = "";
      }}
      renderAll(false);
    }});
  }}
}}
function renderAll(forceResize) {{
  const [xMin, xMax] = computeGlobalX();
  for (const k of PANEL_KEYS) drawPanel(k, xMin, xMax, !!forceResize);
}}
document.getElementById("toggle-desk4").addEventListener("change", e => {{ state.showDesk4 = !!e.target.checked; renderAll(false); }});
document.getElementById("toggle-shocks").addEventListener("change", e => {{ state.showShocks = !!e.target.checked; renderAll(false); }});
window.addEventListener("resize", () => renderAll(true));
bindCanvasEvents();
renderAll(true);
</script>
</body>
</html>"""
