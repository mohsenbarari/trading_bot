"""Offline 10-day RentTime V2 dashboard, markdown report, JSON and predictions.

The module renders one fully self-contained dark-theme Persian HTML dashboard
(one unified high-DPI canvas chart with a permanently clickable model legend
strip, fade-without-delete controls, visibility presets, the promotion-gate
banner and both sorted leaderboards), plus the markdown report, the JSON summary
and the per-timestamp prediction parquet.

Nothing here touches the live runtime: the dashboard only reads the in-memory
result dictionary produced by
:func:`core.market_intelligence.offer_rent_time_v2.run_rent_time_v2_10d_benchmark`.
"""

from __future__ import annotations

import json
import math
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
from typing import Any, Mapping

from core.market_intelligence.offer_rent_time_v2 import MODEL_KINDS, MODEL_LABELS_FA

CHART_FILENAME = "offer_rent_time_v2_10d_chart.html"
REPORT_FILENAME = "offer_rent_time_v2_10d_report.md"
RESULTS_FILENAME = "offer_rent_time_v2_10d_results.json"
PREDICTIONS_FILENAME = "predictions_v2_10d.parquet"
DEFAULT_OUTPUT_DIR = Path(
    "/srv/trading-bot/market-data/research-models/bubble-pattern-lab/"
    "offer-rent-time-v2-10d"
)

SERIES_COLORS: dict[str, str] = {
    "actual": "#f5f7ff",
    "rent_time_consensus_v2": "#ff6b9a",
    "rent_time_neural_v2": "#7aa2ff",
    "rent_time_ml_v2": "#43d9ad",
    "blend_bubble_v2_rent_cons": "#ffd479",
    "blend_bubble_v2_rent_neural": "#9d7bff",
    "bubble_v2": "#4fd1c5",
    "bubble_v1_live": "#8d9ab8",
    "offer_seq_hybrid": "#ff9f7a",
    "offer_seq_pure": "#c084fc",
    "stationary_lgbm": "#22d3ee",
    "rent_consensus_ta": "#ff4d6d",
    "rent_neural_ta": "#5b8def",
    "rent_ml_ta": "#2dd4bf",
    "bubble_v2_ta": "#38bdf8",
    "offer_seq_hybrid_ta": "#f97316",
    "bubble_v1_live_ta": "#64748b",
    "joint_v1": "#fbbf24",
    "joint_v2_meta": "#a78bfa",
    "ta_only": "#94a3b8",
    "val_l1_oof_ta": "#fb7185",
    "blend_bubble_v2_rent_cons_ta": "#f59e0b",
    "blend_bubble_v2_rent_neural_ta": "#c026d3",
}
PRESETS: tuple[str, ...] = ("top", "all", "combined", "single", "v2", "actual")
FADE_MODES: tuple[str, ...] = ("hide", "ghost")


def _round(value: Any, digits: int = 3) -> Any:
    if value is None:
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(number):
        return None
    return round(number, digits)


def _fmt(value: Any, digits: int = 2, suffix: str = "") -> str:
    if value is None:
        return "—"
    try:
        number = float(value)
    except (TypeError, ValueError):
        return "—"
    if not math.isfinite(number):
        return "—"
    if abs(number) >= 1_000_000:
        return f"{number:,.0f}{suffix}"
    return f"{number:,.{digits}f}{suffix}"


def _chart_payload(result: Mapping[str, Any]) -> dict[str, Any]:
    """Compact JSON payload embedded into the offline dashboard."""

    series = result.get("chart_series") or {}
    return {
        "study": result.get("study", "offer-rent-time-v2-10d"),
        "generated_at_utc": result.get("generated_at_utc"),
        "cutoff_epoch": result.get("cutoff_epoch"),
        "last_bar_epoch": result.get("last_bar_epoch"),
        "test_days": result.get("test_days"),
        "embargo_seconds": result.get("embargo_seconds"),
        "horizons": result.get("horizons", []),
        "horizon_minutes": result.get("horizon_minutes", {}),
        "price_horizons": result.get("price_horizons", []),
        "feature_count": result.get("feature_count"),
        "sequence_len": result.get("sequence_len"),
        "splits": result.get("splits", {}),
        "timing_seconds": {
            key: _round(value, 2)
            for key, value in (result.get("timing_seconds") or {}).items()
        },
        "promotion_gate": result.get("promotion_gate", {}),
        "bubble_leaderboards": result.get("bubble_leaderboards", {}),
        "price_leaderboards": result.get("price_leaderboards", {}),
        "chart_series": series,
        "model_labels": result.get("model_labels", MODEL_LABELS_FA),
        "model_kinds": result.get("model_kinds", MODEL_KINDS),
        "series_colors": {**SERIES_COLORS, **dict(result.get("series_colors") or {})},
        "coded_rent": result.get("coded_rent", {}),
        "rent_time": {
            "consensus_weights": (result.get("rent_time") or {}).get(
                "consensus_weights", {}
            ),
            "ml_alphas": (result.get("rent_time") or {}).get("ml_alphas", {}),
            "neural_alphas": (result.get("rent_time") or {}).get("neural_alphas", {}),
            "arm_failures": (result.get("rent_time") or {}).get("arm_failures", {}),
        },
        "baseline_notes": result.get("baseline_notes", {}),
    }



def _render_gate_banner(result: Mapping[str, Any]) -> str:
    gate = result.get("promotion_gate") or {}
    labels = result.get("model_labels") or MODEL_LABELS_FA
    verdict = str(gate.get("verdict") or "HOLD")
    css = {
        "PASS_PROMOTE_CANDIDATE": "pass",
        "RESEARCH_COMPLEMENTARY_ONLY": "complementary",
    }.get(verdict, "hold")
    flags = (
        ("positive", "سینگل حباب مثبت", gate.get("single_mode_bubble_positive")),
        (
            "beat",
            "قیمت ترکیبی بهتر از حباب V2 + تکنیکال",
            gate.get("combined_price_beats_bubble_v2_ta"),
        ),
        ("fast", "زمان اجرا زیر ۳۶۰ ثانیه", gate.get("fast_cpu_runtime")),
    )
    chips = "".join(
        f'<span class="chip {"ok" if value else "no"}">'
        f'{"✔" if value else "✘"} {label}</span>'
        for _key, label, value in flags
    )
    return (
        f'<div class="gate {css}" id="v2-promotion-gate" data-verdict="{verdict}">'
        f'<div class="gate-head"><b>دروازهٔ ارتقا:</b> <code>{verdict}</code></div>'
        f'<div class="gate-chips">{chips}</div>'
        '<div class="gate-meta muted">بهترین مدل ترکیبی: '
        f'{labels.get(str(gate.get("best_combined_model")), "—")} · '
        f'MAE {_fmt(gate.get("best_combined_mae_toman"), 0)} تومان · '
        f'حباب V2 + تکنیکال: {_fmt(gate.get("bubble_v2_ta_mae_toman"), 0)} تومان · '
        f'زمان RentTime V2: {_fmt(gate.get("rent_time_seconds"), 1)} ثانیه</div>'
        "</div>"
    )


def _render_leaderboard_table(
    rows: Any,
    *,
    title: str,
    value_key: str,
    value_label: str,
    colors: Mapping[str, str] | None = None,
    labels: Mapping[str, str] | None = None,
    kinds: Mapping[str, str] | None = None,
) -> str:
    entries = list(rows or [])
    if not entries:
        return f'<h4>{title}</h4><p class="muted">ردیفی برای این گروه محاسبه نشد.</p>'
    c_map = colors or SERIES_COLORS
    l_map = labels or MODEL_LABELS_FA
    k_map = kinds or MODEL_KINDS
    body: list[str] = []
    for row in entries:
        model = str(row.get("model") or "")
        color = c_map.get(model, "#8d9ab8")
        label = l_map.get(model, model)
        kind = k_map.get(model, "single")
        digits = 0 if value_key.endswith("toman") else 3
        body.append(
            "<tr>"
            f'<td class="rank">{row.get("rank", "")}</td>'
            f'<td class="name"><i style="background:{color}"></i>{label}'
            f'<span class="muted"> · <code>{model}</code></span></td>'
            f'<td>{"ترکیبی" if kind == "combined" else "سینگل"}</td>'
            f"<td>{_fmt(row.get(value_key), digits)}</td>"
            f'<td>{_fmt(row.get("skill_pct"), 2)}%</td>'
            f'<td>{_fmt((row.get("dir_acc") or 0) * 100, 1)}%</td>'
            f'<td>{_fmt(row.get("n"), 0)}</td>'
            "</tr>"
        )
    return (
        f"<h4>{title}</h4>"
        '<table class="grid"><thead><tr>'
        "<th>#</th><th>مدل</th><th>نوع</th>"
        f"<th>{value_label}</th><th>Skill % (OOS)</th><th>Dir %</th><th>n</th>"
        "</tr></thead><tbody>" + "".join(body) + "</tbody></table>"
    )


def _render_leaderboards(result: Mapping[str, Any]) -> str:
    price = result.get("price_leaderboards") or {}
    bubble = result.get("bubble_leaderboards") or {}
    colors = {**SERIES_COLORS, **dict(result.get("series_colors") or {})}
    labels = result.get("model_labels") or MODEL_LABELS_FA
    kinds = result.get("model_kinds") or MODEL_KINDS
    price_blocks = [
        _render_leaderboard_table(
            rows,
            title=f"قیمت نهایی · {group}",
            value_key="mae_toman",
            value_label="MAE (تومان)",
            colors=colors,
            labels=labels,
            kinds=kinds,
        )
        for group, rows in price.items()
    ]
    bubble_blocks = [
        _render_leaderboard_table(
            rows,
            title=f"حباب خالص · {group}",
            value_key="mae_bps",
            value_label="MAE (bps)",
            colors=colors,
            labels=labels,
            kinds=kinds,
        )
        for group, rows in bubble.items()
    ]
    return (
        '<div class="boards"><div class="board-col">'
        "<h3>جدول قیمت نهایی — ترکیبی + سینگل (بهترین → بدترین)</h3>"
        + "".join(price_blocks)
        + '</div><div class="board-col">'
        "<h3>جدول حباب خالص — فقط سینگل (بهترین → بدترین)</h3>"
        + "".join(bubble_blocks)
        + "</div></div>"
    )


def _render_series_pills(result: Mapping[str, Any]) -> str:
    """Every model pill stays in the DOM permanently (fading never deletes one)."""

    series = result.get("chart_series") or {}
    meta = series.get("model_meta") or {}
    colors = {**SERIES_COLORS, **dict(result.get("series_colors") or {})}
    labels = result.get("model_labels") or MODEL_LABELS_FA
    kinds = result.get("model_kinds") or MODEL_KINDS
    order = [model for model in colors if model in meta]
    order += [model for model in meta if model not in order]
    pills: list[str] = []
    for model in order:
        entry = meta.get(model) or {}
        label = entry.get("label_fa") or labels.get(model, model)
        kind = entry.get("kind") or kinds.get(model, "single")
        skill = entry.get("skill_pct")
        color = colors.get(model, "#8d9ab8")
        badge = (
            "ترکیبی"
            if kind == "combined"
            else ("سینگل" if kind == "single" else "واقعی")
        )
        skill_text = "—" if skill is None else f"{float(skill):+.2f}%"
        pills.append(
            f'<button type="button" class="pill" data-model="{model}" '
            f'data-kind="{kind}" data-skill="{skill_text}" title="{model}">'
            f'<i style="background:{color}"></i>'
            f'<span class="pill-label">{label}</span>'
            f'<span class="badge">{badge}</span>'
            f'<span class="skill">{skill_text}</span>'
            "</button>"
        )
    return "".join(pills)



_V2_STYLE = """
:root {
  color-scheme: dark;
  --bg: #070b14;
  --panel: #0d1424;
  --panel-2: #111c31;
  --line: #1e2b47;
  --text: #e8eefc;
  --muted: #8d9ab8;
  --accent: #43d9ad;
  --warn: #ffd479;
  --bad: #ff6b9a;
}
* { box-sizing: border-box; }
body {
  margin: 0; padding: 18px 20px 44px;
  background: radial-gradient(circle at 12% -10%, #16233d 0%, var(--bg) 55%);
  color: var(--text);
  font-family: "Vazirmatn", "Segoe UI", Tahoma, system-ui, sans-serif;
  direction: rtl;
}
header.top { display: flex; flex-wrap: wrap; gap: 12px; align-items: baseline; justify-content: space-between; }
header.top h1 { font-size: 20px; margin: 0 0 4px; }
header.top .meta { color: var(--muted); font-size: 12px; line-height: 1.8; }
h2 { font-size: 15px; margin: 24px 0 10px; }
h3 { font-size: 13px; margin: 0 0 10px; color: var(--muted); }
h4 { font-size: 12.5px; margin: 16px 0 8px; }
.panel { background: linear-gradient(180deg, var(--panel) 0%, #0a1120 100%); border: 1px solid var(--line); border-radius: 14px; padding: 14px; }
.toolbar { display: flex; flex-wrap: wrap; gap: 8px; align-items: center; margin-bottom: 10px; }
button {
  background: var(--panel-2); color: var(--text); border: 1px solid var(--line);
  border-radius: 9px; padding: 6px 12px; font-size: 12px; cursor: pointer; font-family: inherit;
}
button:hover { border-color: #2f4a75; }
button.active { background: #14324a; border-color: var(--accent); color: #d8fff2; }
.pill-strip { display: flex; flex-wrap: wrap; gap: 7px; margin-bottom: 8px; }
button.pill {
  display: inline-flex; align-items: center; gap: 6px;
  border-radius: 999px; padding: 5px 11px; font-size: 11.5px;
  transition: opacity .15s ease, filter .15s ease;
}
button.pill i { width: 10px; height: 10px; border-radius: 50%; display: inline-block; }
button.pill .badge { font-size: 10px; color: #0b1120; background: #8ea3c9; border-radius: 6px; padding: 0 5px; }
button.pill .skill { font-size: 10.5px; color: var(--muted); }
button.pill.faded { opacity: .38; filter: grayscale(.7); border-style: dashed; }
button.pill.faded .badge { background: #46536e; color: #cbd5e1; }
.chart-wrap { position: relative; width: 100%; height: 470px; }
canvas#v2-chart { width: 100%; height: 100%; display: block; cursor: crosshair; }
.tooltip {
  position: absolute; pointer-events: none; z-index: 5; min-width: 250px; max-width: 340px;
  background: rgba(9, 15, 28, .97); border: 1px solid #2b4066; border-radius: 10px;
  padding: 9px 11px; font-size: 11.5px; line-height: 1.75; color: var(--text);
  box-shadow: 0 10px 28px rgba(0, 0, 0, .55); display: none; direction: rtl;
}
.tooltip .row { display: flex; justify-content: space-between; gap: 12px; }
.tooltip .row span:last-child { color: var(--muted); }
.tooltip .foot { margin-top: 6px; padding-top: 6px; border-top: 1px dashed #26385a; color: var(--warn); }
.zoom-row { display: flex; flex-wrap: wrap; gap: 10px; align-items: center; margin-top: 10px; font-size: 12px; color: var(--muted); }
.zoom-row input[type=range] { flex: 1 1 190px; accent-color: var(--accent); }
.gate { border-radius: 14px; padding: 13px 16px; margin: 14px 0 6px; border: 1px solid var(--line); }
.gate.pass { background: linear-gradient(90deg, rgba(67, 217, 173, .18), rgba(13, 20, 36, .9)); border-color: #2f7f68; }
.gate.complementary { background: linear-gradient(90deg, rgba(255, 212, 121, .16), rgba(13, 20, 36, .9)); border-color: #7d6a2f; }
.gate.hold { background: linear-gradient(90deg, rgba(255, 107, 154, .14), rgba(13, 20, 36, .9)); border-color: #7d2f43; }
.gate-head { font-size: 13.5px; margin-bottom: 7px; }
.gate-chips { display: flex; flex-wrap: wrap; gap: 8px; margin-bottom: 6px; }
.chip { font-size: 11.5px; border-radius: 999px; padding: 3px 10px; border: 1px solid var(--line); }
.chip.ok { color: #b8ffe9; background: rgba(67, 217, 173, .16); border-color: #2f7f68; }
.chip.no { color: #ffd0dc; background: rgba(255, 107, 154, .14); border-color: #7d2f43; }
.gate-meta { font-size: 11.5px; line-height: 1.8; }
.boards { display: grid; grid-template-columns: repeat(auto-fit, minmax(430px, 1fr)); gap: 16px; }
.board-col { background: var(--panel); border: 1px solid var(--line); border-radius: 14px; padding: 12px; }
table { width: 100%; border-collapse: collapse; font-size: 12px; }
th, td { border-bottom: 1px solid var(--line); padding: 6px 7px; text-align: center; vertical-align: middle; }
thead th { color: var(--muted); font-weight: 500; font-size: 11.5px; }
table.grid td.name { text-align: right; }
table.grid td.name i { width: 9px; height: 9px; border-radius: 50%; display: inline-block; margin-inline-end: 6px; }
table.grid td.rank { color: var(--muted); }
.muted { color: var(--muted); }
.footnote { color: var(--muted); font-size: 11.5px; margin-top: 14px; line-height: 1.95; }
code { background: #16233a; border-radius: 5px; padding: 1px 5px; font-size: 11px; }
"""

_V2_BODY = """
<header class="top">
  <div>
    <h1>رانت کدشدهٔ آفرها + زمان تهران · نسخهٔ V2 · نمودار یکپارچهٔ همهٔ مدل‌ها (۱۰ روز OOS)</h1>
    <div class="meta">@@META@@</div>
  </div>
  <div class="meta">@@SPLIT@@</div>
</header>

@@GATE@@

<h2>نمودار یکپارچهٔ همهٔ مدل‌ها</h2>
<section class="panel">
  <div class="toolbar">
    <span class="muted">افق:</span>@@HORIZON_BUTTONS@@
    <span class="muted" style="margin-inline-start:10px">محور:</span>@@MODE_BUTTONS@@
  </div>
  <div class="toolbar">
    <span class="muted">نوع محو کردن:</span>@@FADE_BUTTONS@@
    <span class="muted" style="margin-inline-start:10px">نمایش:</span>@@PRESET_BUTTONS@@
  </div>
  <div class="pill-strip" id="v2-series-pills">@@PILLS@@</div>
  <div class="chart-wrap">
    <canvas id="v2-chart"></canvas>
    <div class="tooltip" id="v2-tooltip"></div>
  </div>
  <div class="zoom-row">
    <span>بزرگ‌نمایی</span>
    <input type="range" id="v2-zoom-start" min="0" max="1000" value="0" />
    <input type="range" id="v2-zoom-end" min="0" max="1000" value="1000" />
    <button id="v2-zoom-reset">کل ۱۰ روز</button>
    <button id="v2-zoom-last-day">۲۴ ساعت آخر</button>
    <span class="muted" id="v2-visible-count"></span>
  </div>
  <p class="footnote">
    هر قرص در راهنمای مدل‌ها همیشه باقی می‌ماند؛ کلیک روی آن مدل را بین «فعال» و «محو» جابه‌جا می‌کند
    (قابلیت محو، نه حذف). حالت «محو کم‌رنگ / شبح» مدل‌های محو را با شفافیت ۱۲٪ و خط نازک پشت مدل‌های
    فعال نگه می‌دارد تا شکل منحنی‌ها قابل مقایسه بماند. محور عمودی فقط از «واقعی» + مدل‌های فعال مقیاس می‌شود.
  </p>
</section>

<h2>دروازهٔ ارتقا و جدول‌های مرتب‌شده (بهترین → بدترین)</h2>
<section class="panel">@@BOARDS@@</section>

<p class="footnote">
  محور افقی، زمان معاملاتی فشردهٔ تهران است (هر کندل یک بار ۵ دقیقه‌ای؛ شکاف شبانه حذف و مرز روزها با خط عمودی جلالی مشخص می‌شود).
  آستانهٔ «پایان نادر» فقط از فراوانی آفرهای پیش از <code>cutoff</code> و بدون هیچ دسترسی به هدف تعیین شده؛ همهٔ درخت‌های LightGBM،
  وزن‌های شبکهٔ عصبی، اسکیلرها، ضریب‌های انقباض و وزن‌های اجماع نیز فقط روی فولد پیش از <code>cutoff</code> برازش شده‌اند.
</p>
"""

_V2_JS = r"""
(function () {
  "use strict";
  var DATA = JSON.parse(document.getElementById("v2-data").textContent);
  var SERIES = DATA.chart_series || {};
  var LABELS = DATA.model_labels || {};
  var KINDS = DATA.model_kinds || {};
  var COLORS = DATA.series_colors || {};
  var META = SERIES.model_meta || {};
  var BUBBLE_H = SERIES.bubble_horizons || [];
  var PRICE_H = SERIES.price_horizons || [];
  var MODELS = Object.keys(META).filter(function (id) { return id !== "actual"; });
  // ``fadedModels[id] === true`` means the pill stays in the legend but the
  // curve is faded (hidden cleanly in "hide" mode, 12% ghost in "ghost" mode).
  var fadedModels = {};
  var state = {
    mode: PRICE_H.length ? "price" : "bubble",
    horizon: PRICE_H.length
      ? (PRICE_H.indexOf("60m") >= 0 ? "60m" : PRICE_H[0])
      : (BUBBLE_H[0] || ""),
    fade: "hide",
    faded: fadedModels,
    hover: -1,
    start: 0,
    end: 1
  };
  var canvas = document.getElementById("v2-chart");
  var ctx = canvas.getContext("2d");
  var tooltip = document.getElementById("v2-tooltip");
  var geometry = { left: 78, right: 18, top: 16, bottom: 44, width: 0, height: 0 };

  function block() {
    var group = state.mode === "price" ? (SERIES.price || {}) : (SERIES.bubble || {});
    return group[state.horizon] || {};
  }
  function rows() { var current = block(); return current.models || {}; }
  function actualRow() { var current = block(); return current.actual || []; }
  function epochs() { return SERIES.epochs || []; }
  function length() { return epochs().length; }
  function labelOf(id) { return LABELS[id] || id; }
  function colorOf(id) { return COLORS[id] || "#8d9ab8"; }
  function isActive(id) { return !state.faded[id]; }
  function valueAt(id, i) {
    var series = rows()[id];
    if (!series) { return null; }
    var value = series[i];
    return (value === null || value === undefined || !isFinite(value)) ? null : Number(value);
  }
  function actualAt(i) {
    var value = actualRow()[i];
    return (value === null || value === undefined || !isFinite(value)) ? null : Number(value);
  }
  function fmt(value, digits) {
    if (value === null || value === undefined || !isFinite(value)) { return "—"; }
    var d = digits === undefined ? 2 : digits;
    if (Math.abs(value) >= 1000000) { return Math.round(value).toLocaleString("en-US"); }
    return Number(value).toFixed(d);
  }
  function fmtSigned(value, digits) {
    if (value === null || value === undefined || !isFinite(value)) { return "—"; }
    var d = digits === undefined ? 2 : digits;
    return (value > 0 ? "+" : "") + Number(value).toFixed(d);
  }
  function trimDigits(value) {
    var abs = Math.abs(value);
    if (abs >= 1000) { return 0; }
    if (abs >= 10) { return 1; }
    return 2;
  }
  function indexRange() {
    var n = length();
    if (n <= 1) { return { start: 0, end: Math.max(n - 1, 0), n: n }; }
    var start = Math.max(0, Math.floor(state.start * (n - 1)));
    var end = Math.min(n - 1, Math.ceil(state.end * (n - 1)));
    if (end - start < 4) { end = Math.min(n - 1, start + 4); }
    return { start: start, end: end, n: n };
  }
  function skillOf(id) {
    var entry = META[id] || {};
    if (state.mode === "price" && entry.price_skill_pct !== null && entry.price_skill_pct !== undefined) {
      return entry.price_skill_pct;
    }
    if (state.mode === "bubble" && entry.bubble_skill_pct !== null && entry.bubble_skill_pct !== undefined) {
      return entry.bubble_skill_pct;
    }
    return entry.skill_pct;
  }
  function hasSeriesInMode(id) {
    var series = rows()[id];
    return !!(series && series.length);
  }
  function rankedModels() {
    return MODELS.slice().sort(function (a, b) {
      var aOk = hasSeriesInMode(a);
      var bOk = hasSeriesInMode(b);
      if (aOk !== bOk) { return aOk ? -1 : 1; }
      var sa = skillOf(a);
      var sb = skillOf(b);
      if (sa === null || sa === undefined) { sa = -999; }
      if (sb === null || sb === undefined) { sb = -999; }
      return sb - sa;
    });
  }
  function defaultFaded() {
    var ranked = rankedModels();
    var keep = {};
    for (var i = 0; i < Math.min(5, ranked.length); i += 1) { keep[ranked[i]] = true; }
    MODELS.forEach(function (id) { state.faded[id] = !keep[id]; });
  }
  function applyPreset(name) {
    if (name === "top") { defaultFaded(); }
    else {
      MODELS.forEach(function (id) {
        var kind = KINDS[id] || "single";
        if (name === "all") { state.faded[id] = false; }
        else if (name === "actual") { state.faded[id] = true; }
        else if (name === "combined") { state.faded[id] = kind !== "combined"; }
        else if (name === "single") { state.faded[id] = kind !== "single"; }
        else if (name === "v2") { state.faded[id] = !isV2Model(id); }
        else if (name === "gpu") { state.faded[id] = !isGpuModel(id); }
      });
    }
    syncPills();
    draw();
  }
  function isGpuModel(id) {
    return id.indexOf("_gpu") >= 0 || id.indexOf("joint_v3_gpu") === 0 || id.indexOf("rent_gpu_") === 0;
  }
  function isV2Model(id) {
    return id.indexOf("rent_time_") === 0 || id.indexOf("rent_consensus") === 0 ||
      id.indexOf("rent_neural") === 0 || id.indexOf("rent_ml") === 0 ||
      id.indexOf("blend_bubble_v2_rent") === 0;
  }
  function syncPills() {
    var pills = document.querySelectorAll("#v2-series-pills [data-model]");
    for (var i = 0; i < pills.length; i += 1) {
      var id = pills[i].getAttribute("data-model");
      var available = hasSeriesInMode(id);
      if (state.faded[id] || !available) { pills[i].classList.add("faded"); }
      else { pills[i].classList.remove("faded"); }
      var skillEl = pills[i].querySelector(".skill");
      if (skillEl) {
        var sk = available ? skillOf(id) : null;
        skillEl.textContent = (sk === null || sk === undefined) ? "—" : ((sk > 0 ? "+" : "") + Number(sk).toFixed(2) + "%");
      }
    }
    var counter = document.getElementById("v2-visible-count");
    if (counter) {
      var active = MODELS.filter(function (id) { return isActive(id) && hasSeriesInMode(id); }).length;
      counter.textContent = "مدل‌های فعال: " + active + " از " + MODELS.length;
    }
  }
  function resize() {
    var rect = canvas.getBoundingClientRect();
    var ratio = window.devicePixelRatio || 1;
    canvas.width = Math.max(360, Math.round(rect.width * ratio));
    canvas.height = Math.max(240, Math.round(rect.height * ratio));
    ctx.setTransform(ratio, 0, 0, ratio, 0, 0);
    geometry.width = rect.width;
    geometry.height = rect.height;
  }
  function bounds() {
    var range = indexRange();
    var lo = Infinity, hi = -Infinity;
    for (var i = range.start; i <= range.end; i += 1) {
      var actual = actualAt(i);
      if (actual !== null) {
        if (actual < lo) { lo = actual; }
        if (actual > hi) { hi = actual; }
      }
      for (var m = 0; m < MODELS.length; m += 1) {
        if (!isActive(MODELS[m])) { continue; }
        var value = valueAt(MODELS[m], i);
        if (value === null) { continue; }
        if (value < lo) { lo = value; }
        if (value > hi) { hi = value; }
      }
    }
    if (!isFinite(lo) || !isFinite(hi)) { lo = 0; hi = 1; }
    if (hi - lo < 1e-9) { hi = lo + Math.max(Math.abs(lo) * 0.001, 1); }
    var pad = (hi - lo) * 0.09;
    return { lo: lo - pad, hi: hi + pad };
  }
  function xOf(index, range) {
    var plot = geometry.width - geometry.left - geometry.right;
    var span = Math.max(range.end - range.start, 1);
    return geometry.left + plot * ((index - range.start) / span);
  }
  function yOf(value, limits) {
    var plot = geometry.height - geometry.top - geometry.bottom;
    var frac = (value - limits.lo) / (limits.hi - limits.lo);
    return geometry.top + plot * (1 - frac);
  }
  function indexAtX(clientX) {
    var rect = canvas.getBoundingClientRect();
    var range = indexRange();
    var plot = geometry.width - geometry.left - geometry.right;
    var frac = (clientX - rect.left - geometry.left) / Math.max(plot, 1);
    var index = range.start + Math.round(frac * Math.max(range.end - range.start, 1));
    return Math.max(range.start, Math.min(range.end, index));
  }

  function drawAxes(limits, range) {
    var plotW = geometry.width - geometry.left - geometry.right;
    var plotH = geometry.height - geometry.top - geometry.bottom;
    ctx.strokeStyle = "#17233a";
    ctx.lineWidth = 1;
    ctx.font = "11px system-ui";
    for (var g = 0; g <= 4; g += 1) {
      var value = limits.lo + (limits.hi - limits.lo) * (g / 4);
      var y = yOf(value, limits);
      ctx.beginPath();
      ctx.moveTo(geometry.left, y);
      ctx.lineTo(geometry.left + plotW, y);
      ctx.stroke();
      ctx.fillStyle = "#8d9ab8";
      ctx.textAlign = "right";
      ctx.fillText(fmt(value, trimDigits(value)), geometry.left - 8, y + 4);
    }
    var dates = SERIES.jalali_dates || [];
    var lastDate = "";
    ctx.textAlign = "left";
    ctx.font = "10.5px system-ui";
    for (var i = range.start; i <= range.end; i += 1) {
      var label = dates[i];
      if (label && label !== lastDate) {
        lastDate = label;
        var x = xOf(i, range);
        ctx.strokeStyle = "#1d2c46";
        ctx.beginPath();
        ctx.moveTo(x, geometry.top);
        ctx.lineTo(x, geometry.top + plotH);
        ctx.stroke();
        ctx.fillStyle = "#6f7f9e";
        ctx.fillText(label, x + 4, geometry.height - 10);
      }
    }
  }

  function drawOne(id, limits, range, alpha, width) {
    var series = rows()[id];
    if (!series) { return; }
    ctx.strokeStyle = colorOf(id);
    ctx.lineWidth = width;
    ctx.globalAlpha = alpha;
    ctx.beginPath();
    var started = false;
    for (var i = range.start; i <= range.end; i += 1) {
      var value = valueAt(id, i);
      if (value === null) { started = false; continue; }
      var x = xOf(i, range);
      var y = yOf(value, limits);
      if (!started) { ctx.moveTo(x, y); started = true; }
      else { ctx.lineTo(x, y); }
    }
    ctx.stroke();
    ctx.globalAlpha = 1.0;
  }

  function drawSeries(limits, range) {
    // 1) ghost layer: faded models stay faintly visible at 12% (compare shapes)
    if (state.fade === "ghost") {
      MODELS.forEach(function (id) {
        if (isActive(id)) { return; }
        drawOne(id, limits, range, 0.12, 0.8);
      });
    }
    // 2) active models
    MODELS.forEach(function (id) {
      if (!isActive(id)) { return; }
      drawOne(id, limits, range, 0.92, 1.25);
    });
    // 3) the realised / live price always on top
    var actual = actualRow();
    ctx.strokeStyle = colorOf("actual");
    ctx.lineWidth = 2.0;
    ctx.globalAlpha = 1.0;
    ctx.beginPath();
    var started = false;
    for (var i = range.start; i <= range.end; i += 1) {
      var value = actualAt(i);
      if (value === null) { started = false; continue; }
      var x = xOf(i, range);
      var y = yOf(value, limits);
      if (!started) { ctx.moveTo(x, y); started = true; }
      else { ctx.lineTo(x, y); }
    }
    ctx.stroke();
  }

  function drawCrosshair(limits, range) {
    var x = xOf(state.hover, range);
    ctx.strokeStyle = "#6c8bc0";
    ctx.setLineDash([3, 3]);
    ctx.beginPath();
    ctx.moveTo(x, geometry.top);
    ctx.lineTo(x, geometry.height - geometry.bottom);
    ctx.stroke();
    ctx.setLineDash([]);
    var marks = [];
    var actual = actualAt(state.hover);
    if (actual !== null) { marks.push({ id: "actual", value: actual }); }
    MODELS.forEach(function (id) {
      if (!isActive(id)) { return; }
      var value = valueAt(id, state.hover);
      if (value !== null) { marks.push({ id: id, value: value }); }
    });
    marks.forEach(function (mark) {
      ctx.fillStyle = colorOf(mark.id);
      ctx.beginPath();
      ctx.arc(x, yOf(mark.value, limits), 2.6, 0, Math.PI * 2);
      ctx.fill();
    });
  }
  function updateTooltip(index) {
    var dates = SERIES.jalali_dates || [];
    var times = SERIES.times || [];
    var weekdayLabels = SERIES.weekday_labels || [];
    var weekdays = SERIES.weekdays || [];
    var hours = SERIES.hours || [];
    var unit = state.mode === "price" ? " تومان" : " bps";
    var digits = state.mode === "price" ? 0 : 2;
    var html = [];
    html.push(
      '<div class="row"><b>' + (dates[index] || "") + "</b><span>" +
      (times[index] || "") + "</span></div>"
    );
    html.push(
      '<div class="row"><span>روز هفته</span><span>' +
      (weekdayLabels[weekdays[index]] || "") + " · ساعت " + hours[index] + "</span></div>"
    );
    var actual = actualAt(index);
    if (actual !== null) {
      html.push(
        '<div class="row"><span style="color:' + colorOf("actual") + '">واقعی</span><span>' +
        fmt(actual, digits) + unit + "</span></div>"
      );
    }
    var entries = [];
    MODELS.forEach(function (id) {
      if (!isActive(id)) { return; }
      var value = valueAt(id, index);
      if (value !== null) { entries.push({ id: id, value: value }); }
    });
    entries.sort(function (a, b) { return Math.abs(a.value - (actual || 0)) - Math.abs(b.value - (actual || 0)); });
    entries.forEach(function (entry) {
      html.push(
        '<div class="row"><span style="color:' + colorOf(entry.id) + '">' +
        labelOf(entry.id) + "</span><span>" + fmt(entry.value, digits) + unit + "</span></div>"
      );
    });
    html.push(
      '<div class="foot">افق ' + state.horizon + " · " +
      (state.mode === "price" ? "قیمت نهایی آبشده" : "تغییر حباب") +
      " · محو: " + (state.fade === "ghost" ? "شبح ۱۲٪" : "کامل (۰٪)") + "</div>"
    );
    tooltip.innerHTML = html.join("");
    tooltip.style.display = "block";
    var rect = canvas.getBoundingClientRect();
    var x = xOf(index, indexRange());
    var left = x + 16;
    if (left + 300 > rect.width) { left = Math.max(8, x - 306); }
    tooltip.style.left = left + "px";
    tooltip.style.top = "16px";
  }

  function draw() {
    resize();
    var total = length();
    ctx.clearRect(0, 0, geometry.width, geometry.height);
    if (!total) {
      ctx.fillStyle = "#8d9ab8";
      ctx.font = "13px system-ui";
      ctx.textAlign = "center";
      ctx.fillText("داده‌ای برای این افق در دسترس نیست", geometry.width / 2, geometry.height / 2);
      return;
    }
    var range = indexRange();
    var limits = bounds();
    drawAxes(limits, range);
    drawSeries(limits, range);
    if (state.hover >= range.start && state.hover <= range.end) {
      drawCrosshair(limits, range);
    }
  }

  function setZoom(start, end) {
    var lo = Math.max(0, Math.min(1, start));
    var hi = Math.max(0, Math.min(1, end));
    if (hi - lo < 0.01) { hi = Math.min(1, lo + 0.01); }
    state.start = lo;
    state.end = hi;
    document.getElementById("v2-zoom-start").value = String(Math.round(lo * 1000));
    document.getElementById("v2-zoom-end").value = String(Math.round(hi * 1000));
    draw();
  }

  function setHorizon(horizon) {
    state.horizon = horizon;
    state.hover = -1;
    tooltip.style.display = "none";
    var buttons = document.querySelectorAll("[data-horizon]");
    for (var i = 0; i < buttons.length; i += 1) {
      var match = buttons[i].getAttribute("data-horizon") === horizon;
      buttons[i].className = match ? "active" : "";
    }
    setZoom(0, 1);
  }

  function setMode(mode) {
    state.mode = mode;
    var list = mode === "price" ? PRICE_H : BUBBLE_H;
    var buttons = document.querySelectorAll("[data-mode]");
    for (var i = 0; i < buttons.length; i += 1) {
      var match = buttons[i].getAttribute("data-mode") === mode;
      buttons[i].className = match ? "active" : "";
    }
    var horizonButtons = document.querySelectorAll("[data-horizon]");
    for (var k = 0; k < horizonButtons.length; k += 1) {
      var key = horizonButtons[k].getAttribute("data-horizon");
      var inMode = list.indexOf(key) >= 0;
      horizonButtons[k].style.display = inMode ? "" : "none";
    }
    var next = list.indexOf(state.horizon) >= 0 ? state.horizon : list[0];
    if (next) { setHorizon(next); }
    else { syncPills(); draw(); }
    syncPills();
  }

  function bind() {
    var pills = document.querySelectorAll("#v2-series-pills [data-model]");
    for (var i = 0; i < pills.length; i += 1) {
      pills[i].addEventListener("click", function (event) {
        var id = event.currentTarget.getAttribute("data-model");
        state.faded[id] = !state.faded[id];
        syncPills();
        draw();
      });
    }
    var presets = document.querySelectorAll("[data-preset]");
    for (var p = 0; p < presets.length; p += 1) {
      presets[p].addEventListener("click", function (event) {
        var name = event.currentTarget.getAttribute("data-preset");
        var group = document.querySelectorAll("[data-preset]");
        for (var k = 0; k < group.length; k += 1) {
          group[k].className = group[k].getAttribute("data-preset") === name ? "active" : "";
        }
        applyPreset(name);
      });
    }
    var fades = document.querySelectorAll("[data-fade]");
    for (var f = 0; f < fades.length; f += 1) {
      fades[f].addEventListener("click", function (event) {
        state.fade = event.currentTarget.getAttribute("data-fade");
        var group = document.querySelectorAll("[data-fade]");
        for (var k = 0; k < group.length; k += 1) {
          group[k].className = group[k].getAttribute("data-fade") === state.fade ? "active" : "";
        }
        draw();
      });
    }
    var horizons = document.querySelectorAll("[data-horizon]");
    for (var h = 0; h < horizons.length; h += 1) {
      horizons[h].addEventListener("click", function (event) {
        setHorizon(event.currentTarget.getAttribute("data-horizon"));
      });
    }
    var modes = document.querySelectorAll("[data-mode]");
    for (var m = 0; m < modes.length; m += 1) {
      modes[m].addEventListener("click", function (event) {
        setMode(event.currentTarget.getAttribute("data-mode"));
      });
    }
    document.getElementById("v2-zoom-start").addEventListener("input", function (event) {
      setZoom(Number(event.target.value) / 1000, state.end);
    });
    document.getElementById("v2-zoom-end").addEventListener("input", function (event) {
      setZoom(state.start, Number(event.target.value) / 1000);
    });
    document.getElementById("v2-zoom-reset").addEventListener("click", function () {
      setZoom(0, 1);
    });
    document.getElementById("v2-zoom-last-day").addEventListener("click", function () {
      var stamps = epochs();
      if (!stamps.length) { return; }
      var target = stamps[stamps.length - 1] - 86400;
      var index = 0;
      for (var i = 0; i < stamps.length; i += 1) {
        if (stamps[i] >= target) { index = i; break; }
      }
      setZoom(index / Math.max(stamps.length - 1, 1), 1);
    });
    canvas.addEventListener("mousemove", function (event) {
      if (dragging) { return; }
      var index = indexAtX(event.clientX);
      state.hover = index;
      updateTooltip(index);
      draw();
    });
    canvas.addEventListener("mouseleave", function () {
      state.hover = -1;
      tooltip.style.display = "none";
      draw();
    });
    var dragging = false;
    var dragStartX = 0;
    var dragStart = { start: 0, end: 1 };
    canvas.addEventListener("mousedown", function (event) {
      dragging = true;
      dragStartX = event.clientX;
      dragStart = { start: state.start, end: state.end };
    });
    window.addEventListener("mouseup", function () { dragging = false; });
    canvas.addEventListener("mousemove", function (event) {
      if (!dragging) { return; }
      var rect = canvas.getBoundingClientRect();
      var shift = (dragStartX - event.clientX) / Math.max(rect.width, 1);
      var span = dragStart.end - dragStart.start;
      var start = Math.min(Math.max(0, dragStart.start + shift * span), 1 - span);
      setZoom(start, start + span);
    });
    window.addEventListener("resize", draw);
  }

  defaultFaded();
  syncPills();
  bind();
  if (state.mode === "price" && PRICE_H.length) { setMode("price"); }
  else if (BUBBLE_H.length) { setMode("bubble"); }
  draw();
})();
"""


def _render_horizon_buttons(result: Mapping[str, Any]) -> str:
    series = result.get("chart_series") or {}
    bubble = list(series.get("bubble_horizons") or result.get("horizons") or [])
    price = list(series.get("price_horizons") or result.get("price_horizons") or [])
    minutes = result.get("horizon_minutes") or {}
    default = "H@@".replace("@@", "")
    del default
    out: list[str] = []
    seen: set[str] = set()
    for horizon in list(dict.fromkeys(price + bubble)):
        if horizon in seen:
            continue
        seen.add(horizon)
        active = "active" if horizon in price and horizon == (
            "60m" if "60m" in price else (price[0] if price else "")
        ) else ""
        out.append(
            f'<button data-horizon="{horizon}" class="{active}" '
            f'title="{int(minutes.get(horizon, 0))} دقیقهٔ معاملاتی">'
            f"{horizon}</button>"
        )
    return "".join(out)


def _render_mode_buttons(result: Mapping[str, Any]) -> str:
    series = result.get("chart_series") or {}
    price = list(series.get("price_horizons") or result.get("price_horizons") or [])
    bubble = list(series.get("bubble_horizons") or result.get("horizons") or [])
    price_class = "active" if price else ""
    bubble_class = "" if price else "active"
    return (
        f'<button data-mode="price" class="{price_class}">'
        "قیمت نهایی آبشده (تومان)</button>"
        f'<button data-mode="bubble" class="{bubble_class}">'
        "تغییر حباب (bps)</button>"
        if bubble
        else ""
    )


def _render_fade_buttons() -> str:
    return (
        '<button data-fade="hide" class="active">محو کامل (۰٪)</button>'
        '<button data-fade="ghost">محو کم‌رنگ / شبح (۱۲٪)</button>'
    )


PRESET_LABELS_FA: dict[str, str] = {
    "top": "برترین‌ها (پیش‌فرض)",
    "all": "نمایش همه",
    "combined": "فقط ترکیبی (+TA)",
    "single": "فقط سینگل",
    "v2": "فقط مدل‌های جدید V2",
    "actual": "فقط قیمت واقعی",
}


def _render_preset_buttons(result: Mapping[str, Any] | None = None) -> str:
    series = (result or {}).get("chart_series") or {}
    meta = series.get("model_meta") or {}
    has_gpu = any(
        "_gpu" in str(m) or str(m).startswith(("joint_v3_gpu", "rent_gpu_"))
        for m in meta
    )
    items = list(PRESETS) + (["gpu"] if has_gpu else [])
    labels = {**PRESET_LABELS_FA, "gpu": "فقط مدل‌های GPU"}
    return "".join(
        f'<button data-preset="{name}" class="active">'
        f"{labels[name]}</button>"
        if name == "top"
        else f'<button data-preset="{name}">{labels[name]}</button>'
        for name in items
    )


def render_offer_rent_time_v2_chart_html(result: Mapping[str, Any]) -> str:
    """Render the fully self-contained offline V2 dashboard HTML."""

    payload = _chart_payload(result)
    data_json = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).replace(
        "</", "<\\/"
    )
    splits = result.get("splits") or {}
    timing = result.get("timing_seconds") or {}
    meta = (
        f"cutoff = {result.get('cutoff_epoch')} · پنجرهٔ آزمون "
        f"{int(result.get('test_days') or 0)} روز · embargo = "
        f"{int(result.get('embargo_seconds') or 0)}s · ویژگی‌ها = "
        f"{int(result.get('feature_count') or 0)} · seq_len = "
        f"{int(result.get('sequence_len') or 0)} · زمان کل = "
        f"{_fmt(timing.get('total'), 1)}s"
    )
    split_text = (
        f"Train (fit/val) = {int(splits.get('n_fit') or 0)} / "
        f"{int(splits.get('n_val') or 0)} بار · OOS = "
        f"{len(payload.get('chart_series', {}).get('epochs') or [])} بار"
    )
    body = (
        _V2_BODY.replace("@@META@@", meta)
        .replace("@@SPLIT@@", split_text)
        .replace("@@GATE@@", _render_gate_banner(result))
        .replace("@@HORIZON_BUTTONS@@", _render_horizon_buttons(result))
        .replace("@@MODE_BUTTONS@@", _render_mode_buttons(result))
        .replace("@@FADE_BUTTONS@@", _render_fade_buttons())
        .replace("@@PRESET_BUTTONS@@", _render_preset_buttons(result))
        .replace("@@PILLS@@", _render_series_pills(result))
        .replace("@@BOARDS@@", _render_leaderboards(result))
    )
    return (
        "<!DOCTYPE html>\n"
        '<html lang="fa" dir="rtl">\n'
        "<head>\n"
        '<meta charset="utf-8" />\n'
        '<meta name="viewport" content="width=device-width, initial-scale=1" />\n'
        "<title>رانت و زمان تهران V2 · نمودار یکپارچهٔ همهٔ مدل‌ها (۱۰ روز)</title>\n"
        f"<style>{_V2_STYLE}</style>\n"
        "</head>\n"
        "<body>\n"
        f"{body}\n"
        f'<script id="v2-data" type="application/json">{data_json}</script>\n'
        "<script>\n"
        f"{_V2_JS}\n"
        "</script>\n"
        "</body>\n"
        "</html>\n"
    )




def extract_script_blocks(html: str) -> list[str]:
    """Return every executable ``<script>`` body (JSON payload blocks excluded)."""

    blocks: list[str] = []
    for match in re.finditer(
        r"<script(?P<attrs>[^>]*)>(?P<body>.*?)</script>", html, re.S
    ):
        attrs = match.group("attrs") or ""
        if "application/json" in attrs:
            continue
        blocks.append(match.group("body"))
    return blocks


def validate_embedded_scripts(
    html: str, *, node: str | None = None
) -> tuple[bool, str]:
    """Run ``node --check`` on every embedded script block (skipped if absent)."""

    executable = node or shutil.which("node")
    if not executable:
        return True, "node not available; skipped"
    blocks = extract_script_blocks(html)
    if not blocks:
        return False, "no executable script block found"
    directory = Path(tempfile.mkdtemp(prefix="rent-time-v2-js-"))
    try:
        for index, body in enumerate(blocks):
            path = directory / f"block-{index}.js"
            path.write_text(body, encoding="utf-8")
            result = subprocess.run(
                [executable, "--check", str(path)],
                capture_output=True,
                text=True,
                check=False,
            )
            if result.returncode != 0:
                return False, f"node --check failed on block {index}: {result.stderr}"
    finally:
        shutil.rmtree(directory, ignore_errors=True)
    return True, "ok"



def render_offer_rent_time_v2_report_md(result: Mapping[str, Any]) -> str:
    """Structured markdown report of the frozen 10-day V2 study."""

    gate = result.get("promotion_gate") or {}
    lines: list[str] = [
        "# رانت کدشدهٔ آفرها + زمان تهران · نسخهٔ V2 · بنچمارک ۱۰ روزهٔ خارج از نمونه",
        "",
        f"- cutoff_epoch: `{result.get('cutoff_epoch')}` "
        f"(آخرین بار `{result.get('last_bar_epoch')}` · پنجرهٔ آزمون "
        f"`{result.get('test_days')}` روز)",
        f"- embargo: `{result.get('embargo_seconds')}` ثانیه · "
        f"bars `{result.get('n_bars')}` · ویژگی‌ها `{result.get('feature_count')}` · "
        f"seq_len `{result.get('sequence_len')}`",
        "- افق‌ها: "
        + ", ".join(
            f"{key} ({int(minutes)}m)"
            for key, minutes in (result.get("horizon_minutes") or {}).items()
        ),
        f"- افق‌های قیمت: `{', '.join(result.get('price_horizons') or [])}`",
        "- زمان اجرا (ثانیه): "
        + ", ".join(
            f"{key} `{_fmt(value, 2)}`"
            for key, value in (result.get("timing_seconds") or {}).items()
        ),
        "",
        "## دروازهٔ ارتقا (Promotion Gate)",
        "",
        f"- verdict: **`{gate.get('verdict')}`**",
        f"- single_mode_bubble_positive: `{gate.get('single_mode_bubble_positive')}`",
        "- combined_price_beats_bubble_v2_ta: "
        f"`{gate.get('combined_price_beats_bubble_v2_ta')}`",
        f"- fast_cpu_runtime: `{gate.get('fast_cpu_runtime')}` "
        f"(`{_fmt(gate.get('rent_time_seconds'), 1)}s` < "
        f"`{_fmt(gate.get('runtime_budget_seconds'), 0)}s`)",
        f"- بهترین مدل ترکیبی: `{gate.get('best_combined_model')}` · "
        f"MAE `{_fmt(gate.get('best_combined_mae_toman'), 0)}` تومان · "
        f"حباب V2 + تکنیکال `{_fmt(gate.get('bubble_v2_ta_mae_toman'), 0)}` تومان",
        "",
        "## جدول قیمت نهایی (ترکیبی + سینگل) · بهترین → بدترین",
        "",
        "| گروه | # | مدل | نوع | MAE (تومان) | Skill % | Dir % | n |",
        "| --- | --- | --- | --- | --- | --- | --- | --- |",
    ]
    labels_map = result.get("model_labels") or MODEL_LABELS_FA
    kinds_map = result.get("model_kinds") or MODEL_KINDS
    for group, rows in (result.get("price_leaderboards") or {}).items():
        for row in rows or []:
            model = str(row.get("model"))
            lines.append(
                f"| {group} | {row.get('rank')} | "
                f"{labels_map.get(model, model)} (`{model}`) | "
                f"{kinds_map.get(model, 'single')} | "
                f"{_fmt(row.get('mae_toman'), 0)} | {_fmt(row.get('skill_pct'), 2)} | "
                f"{_fmt((row.get('dir_acc') or 0) * 100, 1)} | "
                f"{_fmt(row.get('n'), 0)} |"
            )
    lines.extend(
        [
            "",
            "## جدول حباب خالص (فقط سینگل) · بهترین → بدترین",
            "",
            "| گروه | # | مدل | MAE (bps) | Skill % | Dir % | n |",
            "| --- | --- | --- | --- | --- | --- | --- |",
        ]
    )
    for group, rows in (result.get("bubble_leaderboards") or {}).items():
        for row in rows or []:
            model = str(row.get("model"))
            lines.append(
                f"| {group} | {row.get('rank')} | "
                f"{labels_map.get(model, model)} (`{model}`) | "
                f"{_fmt(row.get('mae_bps'), 3)} | {_fmt(row.get('skill_pct'), 2)} | "
                f"{_fmt((row.get('dir_acc') or 0) * 100, 1)} | "
                f"{_fmt(row.get('n'), 0)} |"
            )

    rent = result.get("rent_time") or {}
    lines.extend(
        [
            "",
            "## وزن‌های اجماع RentTime V2 (فقط روی Validation پیش از Cutoff)",
            "",
            "| افق | intraday [ML, Neural] | overnight [ML, Neural] |",
            "| --- | --- | --- |",
        ]
    )
    for horizon, entry in (rent.get("consensus_weights") or {}).items():
        lines.append(
            f"| {horizon} | {entry.get('intraday')} | {entry.get('overnight')} |"
        )
    lines.extend(["", "## انقباض اعتبارسنجی (alpha)", ""])
    lines.append("| مدل | افق | intraday | overnight |")
    lines.append("| --- | --- | --- | --- |")
    for label, block in (
        ("ML V2", rent.get("ml_alphas")),
        ("Neural V2", rent.get("neural_alphas")),
    ):
        for horizon, entry in (block or {}).items():
            lines.append(
                f"| {label} | {horizon} | {entry.get('intraday')} | "
                f"{entry.get('overnight')} |"
            )
    notes = result.get("baseline_notes") or {}
    if notes:
        lines.extend(["", "## یادداشت‌های بیس‌لاین / خطاها", ""])
        for name, note in notes.items():
            lines.append(f"- `{name}`: {note}")
    coded = result.get("coded_rent") or {}
    lines.extend(
        [
            "",
            "## ویژگی‌های کدشدهٔ رانت",
            "",
            "- آستانهٔ پایان نادر (فقط فراوانی پیش از Cutoff): "
            f"`{coded.get('rare_ending_threshold')}` روی "
            f"`{coded.get('rare_ending_values')}` مقدار",
            f"- وزن پیشین تهران: `{coded.get('prior_weight')}` · "
            f"نیمه‌عمر: `{coded.get('half_life_days')}` روز",
            "",
            "---",
            "همهٔ آماره‌ها، آستانه‌ها، درخت‌ها و وزن‌ها فقط روی دادهٔ پیش از Cutoff "
            "برازش شده‌اند؛ پنجرهٔ ۱۰ روزهٔ انتهایی هیچ نقشی در برازش نداشته است.",
        ]
    )
    return "\n".join(lines) + "\n"


PREDICTION_COLUMNS_V2: tuple[str, ...] = (
    "mode",
    "horizon",
    "epoch",
    "jalali_date",
    "tehran_time",
    "weekday",
    "hour",
    "model",
    "kind",
    "value",
    "actual",
)


def write_predictions_v2_parquet(path: str | Path, result: Mapping[str, Any]) -> Path:
    """Flatten every OOS prediction (price and bubble, every model) to parquet."""

    import polars as pl

    series = result.get("chart_series") or {}
    columns: dict[str, list[Any]] = {name: [] for name in PREDICTION_COLUMNS_V2}
    epochs = list(series.get("epochs") or [])
    dates = list(series.get("jalali_dates") or [])
    times = list(series.get("times") or [])
    weekdays = list(series.get("weekdays") or [])
    hours = list(series.get("hours") or [])
    meta = series.get("model_meta") or {}
    for mode in ("price", "bubble"):
        for horizon, block in (series.get(mode) or {}).items():
            actual = list(block.get("actual") or [])
            for model, values in (block.get("models") or {}).items():
                kind = (meta.get(model) or {}).get("kind", MODEL_KINDS.get(model, ""))
                for index, value in enumerate(values):
                    if index >= len(epochs):
                        break
                    columns["mode"].append(mode)
                    columns["horizon"].append(horizon)
                    columns["epoch"].append(int(epochs[index]))
                    columns["jalali_date"].append(
                        dates[index] if index < len(dates) else ""
                    )
                    columns["tehran_time"].append(
                        times[index] if index < len(times) else ""
                    )
                    columns["weekday"].append(
                        int(weekdays[index]) if index < len(weekdays) else -1
                    )
                    columns["hour"].append(
                        int(hours[index]) if index < len(hours) else -1
                    )
                    columns["model"].append(model)
                    columns["kind"].append(kind)
                    columns["value"].append(None if value is None else float(value))
                    columns["actual"].append(
                        None
                        if index >= len(actual) or actual[index] is None
                        else float(actual[index])
                    )
    frame = pl.DataFrame(
        columns, schema_overrides={"value": pl.Float64, "actual": pl.Float64}
    )
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    frame.write_parquet(target)
    return target


def write_offer_rent_time_v2_outputs(
    output_dir: str | Path,
    result: Mapping[str, Any],
    *,
    write_parquet: bool = True,
) -> dict[str, Path]:
    """Write the HTML dashboard, markdown report, JSON summary and predictions."""

    directory = Path(output_dir)
    directory.mkdir(parents=True, exist_ok=True)
    html_path = directory / CHART_FILENAME
    html_path.write_text(render_offer_rent_time_v2_chart_html(result), encoding="utf-8")
    report_path = directory / REPORT_FILENAME
    report_path.write_text(render_offer_rent_time_v2_report_md(result), encoding="utf-8")
    json_path = directory / RESULTS_FILENAME
    json_path.write_text(
        json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    written: dict[str, Path] = {
        "chart": html_path,
        "report": report_path,
        "results": json_path,
    }
    if write_parquet:
        written["predictions"] = write_predictions_v2_parquet(
            directory / PREDICTIONS_FILENAME, result
        )
    return written

