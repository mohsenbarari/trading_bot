"""Offline 10-day offer-rent-time dashboard, markdown report and JSON summary.

The module renders a completely self-contained dark-theme HTML dashboard (one
unified multi-series canvas chart plus the discovered coded-rent fingerprints and
Tehran-time effect tables), a structured markdown report, the JSON summary and
the per-timestamp prediction parquet.  Nothing here touches the live runtime: the
dashboard only reads the in-memory result dictionary produced by
:func:`core.market_intelligence.offer_rent_time_models.fit_parallel_three_arms`.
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

from core.market_intelligence.offer_rent_time_stream import WEEKDAY_NAMES_FA

CHART_FILENAME = "offer_rent_time_10d_chart.html"
REPORT_FILENAME = "offer_rent_time_10d_report.md"
RESULTS_FILENAME = "offer_rent_time_10d_results.json"
PREDICTIONS_FILENAME = "predictions_10d.parquet"
DEFAULT_OUTPUT_DIR = Path(
    "/srv/trading-bot/market-data/research-models/bubble-pattern-lab/offer-rent-time-10d"
)
ARM_ORDER: tuple[str, ...] = ("Actual", "ML", "Neural", "LLM", "Consensus")
MODEL_ARMS: tuple[str, ...] = ("ML", "Neural", "LLM", "Consensus")
ARM_LABELS: dict[str, str] = {
    "Actual": "واقعی / قیمت زنده",
    "ML": "ML — LightGBM",
    "Neural": "Neural — Offer-Seq Transformer",
    "LLM": "LLM — SmolLM2-135M LoRA",
    "Consensus": "اجماع سه‌مسیره (Consensus)",
}
ARM_COLORS: dict[str, str] = {
    "Actual": "#f5f7ff",
    "ML": "#43d9ad",
    "Neural": "#7aa2ff",
    "LLM": "#ffb86b",
    "Consensus": "#ff6b9a",
}
WEEKDAY_LABELS_FA: dict[int, str] = dict(enumerate(WEEKDAY_NAMES_FA))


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
        text = f"{number:,.0f}"
    else:
        text = f"{number:,.{digits}f}"
    return text + suffix


def _chart_payload(result: Mapping[str, Any]) -> dict[str, Any]:
    """Compact JSON payload embedded into the offline dashboard."""

    keep_metrics = (
        "n",
        "n_price",
        "n_eval_all",
        "mae_bps",
        "mae_bps_all",
        "mae_toman",
        "rmse_bps",
        "r2_bps",
        "dir_acc",
        "bias_bps",
    )
    return {
        "study": result.get("study", "offer-rent-time-10d"),
        "generated_at_epoch": result.get("generated_at_epoch"),
        "cutoff_epoch": result.get("cutoff_epoch"),
        "last_grid_epoch": result.get("last_grid_epoch"),
        "cutoff_days": result.get("cutoff_days"),
        "embargo_seconds": result.get("embargo_seconds"),
        "horizons": result.get("horizons", []),
        "horizon_minutes": result.get("horizon_minutes", {}),
        "llm_backend": result.get("llm_backend"),
        "consensus_weights": result.get("consensus_weights", {}),
        "timing_seconds": {
            key: _round(value, 2)
            for key, value in (result.get("timing_seconds") or {}).items()
        },
        "metrics": {
            horizon: {
                arm: {
                    key: _round(value, 4)
                    for key, value in (block.get(arm) or {}).items()
                    if key in keep_metrics
                }
                for arm in MODEL_ARMS
                if block.get(arm)
            }
            for horizon, block in (result.get("metrics") or {}).items()
        },
        "series": result.get("series", {}),
        "fingerprints": result.get("coded_rent_fingerprints", []),
        "tehran": result.get("tehran_time_effects", {}),
        "weekday_labels": list(WEEKDAY_NAMES_FA),
        "arm_labels": ARM_LABELS,
        "arm_colors": ARM_COLORS,
        "dataset": result.get("dataset", {}),
        "mining": {
            key: value
            for key, value in (result.get("mining") or {}).items()
            if key in ("train_rows", "signatures_total", "min_support", "horizons")
        },
        "arm_failures": result.get("arm_failures", {}),
    }


def _render_kpi_table(result: Mapping[str, Any]) -> str:
    horizons = list(result.get("horizons") or [])
    minutes = result.get("horizon_minutes") or {}
    metrics = result.get("metrics") or {}
    head = "".join(
        f'<th>{horizon}<span class="sub">{int(minutes.get(horizon, 0))}m</span></th>'
        for horizon in horizons
    )
    rows: list[str] = []
    for arm in MODEL_ARMS:
        cells: list[str] = []
        for horizon in horizons:
            block = (metrics.get(horizon) or {}).get(arm) or {}
            cells.append(
                "<td>"
                f"<b>{_fmt(block.get('mae_bps'), 2)}</b> bps"
                f'<span class="muted"> · {_fmt(block.get("mae_toman"), 0)} T</span>'
                f'<br><span class="muted">Dir {_fmt((block.get("dir_acc") or 0) * 100, 1)}%'
                f' · R² {_fmt(block.get("r2_bps"), 2)}'
                f' · n {_fmt(block.get("n"), 0)}</span>'
                "</td>"
            )
        rows.append(
            f'<tr><th class="row-head" style="color:{ARM_COLORS[arm]}">{ARM_LABELS[arm]}</th>'
            + "".join(cells)
            + "</tr>"
        )
    return (
        '<table class="kpi"><thead><tr><th>مدل / افق</th>'
        + head
        + "</tr></thead><tbody>"
        + "".join(rows)
        + "</tbody></table>"
    )


def _render_fingerprint_table(result: Mapping[str, Any]) -> str:
    entries = list(result.get("coded_rent_fingerprints") or [])
    if not entries:
        return (
            '<p class="muted">هیچ اثر رانت کدنویسی‌شده‌ای با پشتوانهٔ کافی در '
            "فولد پیش از Cutoff یافت نشد.</p>"
        )
    rows = []
    for entry in entries:
        sign = entry.get("sign")
        direction = "صعودی" if sign == "UP" else "نزولی" if sign == "DOWN" else "خنثی"
        hit_oos = entry.get("hit_rate_oos")
        rows.append(
            "<tr>"
            f"<td><code>{entry.get('mod')}</code> = {_fmt(entry.get('value'), 0)}</td>"
            f"<td>{entry.get('horizon') or '—'}</td>"
            f'<td class="{"up" if sign == "UP" else "down"}">{direction}</td>'
            f"<td>{_fmt(entry.get('mean_bps_train'), 2)}</td>"
            f"<td>{_fmt((entry.get('hit_rate_train') or 0) * 100, 1)}%</td>"
            f"<td>{_fmt(entry.get('support_train'), 0)}</td>"
            f"<td>{_fmt(entry.get('mean_bps_oos'), 2)}</td>"
            f"<td>{_fmt(hit_oos * 100, 1) + '%' if hit_oos is not None else '—'}</td>"
            f"<td>{_fmt(entry.get('support_oos'), 0)}</td>"
            f"<td>{_fmt(entry.get('shift_toman_oos'), 0)}</td>"
            "</tr>"
        )
    return (
        '<table class="grid"><thead><tr>'
        "<th>امضای رانت</th><th>افق</th><th>جهت</th>"
        "<th>میانگین bps (Train)</th><th>Hit (Train)</th><th>پشتوانه</th>"
        "<th>میانگین bps (OOS)</th><th>Hit (OOS)</th><th>پشتوانهٔ OOS</th>"
        "<th>شیفت تومان (OOS)</th>"
        "</tr></thead><tbody>" + "".join(rows) + "</tbody></table>"
    )


def _bar_cell(value: Any, scale: float) -> str:
    if value is None or scale <= 0.0:
        return '<span class="muted">—</span>'
    number = float(value)
    width = max(min(abs(number) / scale, 1.0) * 100.0, 1.0)
    color = "#43d9ad" if number >= 0 else "#ff6b9a"
    return (
        f'<span class="bar-wrap"><span class="bar" style="width:{width:.1f}%;'
        f'background:{color}"></span></span>'
    )


def _render_tehran_effects(result: Mapping[str, Any]) -> str:
    effects = result.get("tehran_time_effects") or {}
    if not effects:
        return '<p class="muted">اثر زمانی تهران در دسترس نیست.</p>'
    horizon = effects.get("horizon", "")
    blocks: list[str] = []
    titles = {
        "tehran_hour": ("اثر ساعت تهران", "ساعت"),
        "tehran_weekday": ("اثر روز هفته", "روز"),
        "jalali_day": ("اثر روز ماه جلالی", "روز ماه"),
    }
    for family, (title, key_label) in titles.items():
        rows_raw = effects.get(family) or []
        if not rows_raw:
            continue
        absolute = [
            abs(float(row["mean_bps_train"]))
            for row in rows_raw
            if row.get("mean_bps_train") is not None
        ]
        scale = max(absolute) if absolute else 0.0
        body = []
        for row in rows_raw:
            key = row.get("key")
            label = (
                WEEKDAY_LABELS_FA.get(int(key), str(key))
                if family == "tehran_weekday"
                else f"{int(key):02d}"
            )
            body.append(
                "<tr>"
                f"<td>{label}</td>"
                f"<td>{_fmt(row.get('mean_bps_train'), 2)}</td>"
                f"<td>{_bar_cell(row.get('mean_bps_train'), scale)}</td>"
                f"<td>{_fmt(row.get('n_train'), 0)}</td>"
                f"<td>{_fmt(row.get('mean_bps_oos'), 2)}</td>"
                f"<td>{_bar_cell(row.get('mean_bps_oos'), scale)}</td>"
                f"<td>{_fmt(row.get('n_oos'), 0)}</td>"
                "</tr>"
            )
        blocks.append(
            '<div class="effect-card">'
            f'<h4>{title} <span class="muted">({horizon})</span></h4>'
            '<table class="grid compact"><thead><tr>'
            f"<th>{key_label}</th><th>میانگین bps (Train)</th><th></th><th>n</th>"
            "<th>میانگین bps (OOS)</th><th></th><th>n</th>"
            "</tr></thead><tbody>" + "".join(body) + "</tbody></table></div>"
        )
    return '<div class="effects">' + "".join(blocks) + "</div>"


_CHART_STYLE = """
:root {
  color-scheme: dark;
  --bg: #070b14;
  --panel: #0d1424;
  --panel-2: #111c31;
  --line: #1e2b47;
  --text: #e8eefc;
  --muted: #8d9ab8;
  --accent: #43d9ad;
}
* { box-sizing: border-box; }
body {
  margin: 0;
  padding: 18px 20px 40px;
  background: radial-gradient(circle at 12% -10%, #16233d 0%, var(--bg) 55%);
  color: var(--text);
  font-family: "Vazirmatn", "Segoe UI", Tahoma, system-ui, sans-serif;
  direction: rtl;
}
header.top { display: flex; flex-wrap: wrap; gap: 12px; align-items: baseline; justify-content: space-between; }
header.top h1 { font-size: 20px; margin: 0 0 4px; }
header.top .meta { color: var(--muted); font-size: 12px; line-height: 1.7; }
h2 { font-size: 15px; margin: 26px 0 10px; }
h3 { font-size: 13px; margin: 0 0 10px; color: var(--muted); }
h4 { font-size: 12px; margin: 0 0 8px; }
.panel { background: linear-gradient(180deg, var(--panel) 0%, #0a1120 100%); border: 1px solid var(--line); border-radius: 14px; padding: 14px; }
.toolbar { display: flex; flex-wrap: wrap; gap: 8px; align-items: center; margin-bottom: 10px; }
button {
  background: var(--panel-2); color: var(--text); border: 1px solid var(--line);
  border-radius: 9px; padding: 6px 12px; font-size: 12px; cursor: pointer; font-family: inherit;
}
button:hover { border-color: #2f4a75; }
button.active { background: #14324a; border-color: var(--accent); color: #d8fff2; }
button.series { display: inline-flex; align-items: center; gap: 6px; }
button.series.off { opacity: .38; }
button.series i { width: 10px; height: 10px; border-radius: 3px; display: inline-block; }
.chart-wrap { position: relative; width: 100%; height: 460px; }
canvas#main-chart { width: 100%; height: 100%; display: block; cursor: crosshair; }
.tooltip {
  position: absolute; pointer-events: none; z-index: 5; min-width: 236px; max-width: 320px;
  background: rgba(9, 15, 28, .96); border: 1px solid #2b4066;
  border-radius: 10px; padding: 9px 11px; font-size: 11.5px; line-height: 1.75;
  color: var(--text); box-shadow: 0 10px 28px rgba(0, 0, 0, .55); display: none; direction: rtl;
}
.tooltip b { font-size: 12px; }
.tooltip .row { display: flex; justify-content: space-between; gap: 12px; }
.tooltip .row span:last-child { color: var(--muted); }
.tooltip .rent { margin-top: 6px; padding-top: 6px; border-top: 1px dashed #26385a; color: #ffd479; }
.zoom-row { display: flex; flex-wrap: wrap; gap: 10px; align-items: center; margin-top: 10px; font-size: 12px; color: var(--muted); }
.zoom-row input[type=range] { flex: 1 1 180px; accent-color: var(--accent); }
table { width: 100%; border-collapse: collapse; font-size: 12px; }
th, td { border-bottom: 1px solid var(--line); padding: 7px 8px; text-align: center; vertical-align: middle; }
thead th { color: var(--muted); font-weight: 500; font-size: 11.5px; }
tbody th.row-head { text-align: right; font-size: 12px; }
table.kpi td { line-height: 1.6; }
.sub { display: block; font-size: 10.5px; color: var(--muted); }
.muted { color: var(--muted); }
.up { color: #43d9ad; }
.down { color: #ff6b9a; }
.effects { display: grid; grid-template-columns: repeat(auto-fit, minmax(320px, 1fr)); gap: 14px; }
.effect-card { background: var(--panel-2); border: 1px solid var(--line); border-radius: 12px; padding: 12px; }
table.compact th, table.compact td { padding: 4px 6px; font-size: 11px; }
.bar-wrap { display: block; width: 100%; height: 7px; background: #16233a; border-radius: 4px; overflow: hidden; }
.bar { display: block; height: 100%; border-radius: 4px; }
.footnote { color: var(--muted); font-size: 11.5px; margin-top: 12px; line-height: 1.9; }
code { background: #16233a; border-radius: 5px; padding: 1px 5px; font-size: 11px; }
"""

_CHART_BODY = """
<header class="top">
  <div>
    <h1>رانت کدشدهٔ آفرها + زمان تهران · نمودار یکپارچهٔ ۱۰ روز خارج از نمونه</h1>
    <div class="meta">@@META@@</div>
  </div>
  <div class="meta">@@SPLIT@@</div>
</header>

<h2>نمودار یکپارچهٔ چندسری (قیمت تومان / حباب bps)</h2>
<section class="panel">
  <div class="toolbar">
    <span class="muted">افق:</span>@@HORIZON_BUTTONS@@
    <span class="muted" style="margin-inline-start:10px">محور:</span>@@MODE_BUTTONS@@
  </div>
  <div class="toolbar" id="series-toggles">@@SERIES_BUTTONS@@</div>
  <div class="chart-wrap">
    <canvas id="main-chart"></canvas>
    <div class="tooltip" id="chart-tooltip"></div>
  </div>
  <div class="zoom-row">
    <span>بزرگ‌نمایی</span>
    <input type="range" id="zoom-start" min="0" max="1000" value="0" />
    <input type="range" id="zoom-end" min="0" max="1000" value="1000" />
    <button id="zoom-reset">کل ۱۰ روز</button>
    <button id="zoom-last-day">۲۴ ساعت آخر</button>
  </div>
</section>

<h2>مقایسهٔ KPI چهار خروجی (ML / Neural / LLM / Consensus)</h2>
<section class="panel">@@KPI@@</section>

<h2>جدول اثر انگشت‌های رانت کدشده (کشف‌شده در فولد Train پیش از Cutoff)</h2>
<section class="panel">@@FINGERPRINTS@@</section>

<h2>اثرهای زمانی تهران (Train پیش از Cutoff در برابر ۱۰ روز OOS)</h2>
<section class="panel">@@TEHRAN@@</section>

<p class="footnote">
  محور افقی، زمان معاملاتی فشردهٔ تهران است (هر کندل یک دقیقهٔ معاملاتی؛ شکاف شبانه حذف شده و مرز روزها با خط عمودی مشخص می‌شود).
  همهٔ آماره‌های رانت، ویژگی‌ها، اسکیلرها، درخت‌های LightGBM، وزن‌های Neural، آداپترهای LoRA و وزن‌های اجماع فقط روی فولد پیش از
  <code>cutoff</code> برازش شده و سپس به‌صورت منجمد روی پنجرهٔ ۱۰ روزه اعمال شده‌اند.
</p>
"""

_CHART_JS = r"""
(function () {
  "use strict";
  var DATA = JSON.parse(document.getElementById("rent-time-data").textContent);
  var ARMS = ["Actual", "ML", "Neural", "LLM", "Consensus"];
  var PRED_COL = { ML: 10, Neural: 11, LLM: 12, Consensus: 13 };
  var state = {
    horizon: (DATA.horizons && DATA.horizons.indexOf("H60") >= 0) ? "H60" : (DATA.horizons || [])[0],
    mode: "price",
    visible: { Actual: true, ML: true, Neural: true, LLM: true, Consensus: true },
    start: 0,
    end: 1,
    hover: -1
  };
  var canvas = document.getElementById("main-chart");
  var ctx = canvas.getContext("2d");
  var tooltip = document.getElementById("chart-tooltip");
  var geometry = { left: 72, right: 16, top: 18, bottom: 30, width: 0, height: 0 };

  function points() {
    var block = (DATA.series || {})[state.horizon];
    return block && block.points ? block.points : [];
  }
  function legend() {
    var block = (DATA.series || {})[state.horizon] || {};
    return {
      dates: block.dates || [],
      times: block.times || [],
      rents: block.rents || []
    };
  }
  function bubbleOf(point, arm) {
    var spot = point[7];
    if (arm === "Actual") { return point[6] + spot; }
    return spot + point[PRED_COL[arm]];
  }
  function priceOf(point, arm) {
    var parity = point[8];
    if (arm === "Actual") { return point[9]; }
    return parity * Math.exp(bubbleOf(point, arm) / 10000);
  }
  function deltaBps(point, arm) {
    if (arm === "Actual") { return point[6]; }
    return point[PRED_COL[arm]];
  }
  function fmt(value, digits) {
    if (value === null || value === undefined || !isFinite(value)) { return "—"; }
    var abs = Math.abs(value);
    var d = digits === undefined ? 2 : digits;
    if (abs >= 1000000) { return Math.round(value).toLocaleString("en-US"); }
    return value.toFixed(d);
  }
  function fmtSigned(value, digits) {
    if (value === null || value === undefined || !isFinite(value)) { return "—"; }
    var d = digits === undefined ? 2 : digits;
    return (value > 0 ? "+" : "") + fmt(value, d);
  }
  function trimDigits(value) {
    var abs = Math.abs(value);
    if (abs >= 1000) { return 0; }
    if (abs >= 10) { return 1; }
    return 2;
  }
  function indexRange() {
    var n = points().length;
    var start = Math.max(0, Math.floor(state.start * (n - 1)));
    var end = Math.min(n - 1, Math.ceil(state.end * (n - 1)));
    if (end - start < 4) { end = Math.min(n - 1, start + 4); }
    return { start: start, end: end, n: n };
  }
  function resize() {
    var rect = canvas.getBoundingClientRect();
    var ratio = window.devicePixelRatio || 1;
    canvas.width = Math.max(320, Math.round(rect.width * ratio));
    canvas.height = Math.max(220, Math.round(rect.height * ratio));
    ctx.setTransform(ratio, 0, 0, ratio, 0, 0);
    geometry.width = rect.width;
    geometry.height = rect.height;
  }
  function windowBounds() {
    var range = indexRange();
    var rows = points();
    var lo = Infinity, hi = -Infinity;
    for (var i = range.start; i <= range.end; i += 1) {
      var point = rows[i];
      if (!point) { continue; }
      for (var a = 0; a < ARMS.length; a += 1) {
        var arm = ARMS[a];
        if (!state.visible[arm]) { continue; }
        var value = state.mode === "price" ? priceOf(point, arm) : bubbleOf(point, arm);
        if (!isFinite(value)) { continue; }
        if (value < lo) { lo = value; }
        if (value > hi) { hi = value; }
      }
    }
    if (!isFinite(lo) || !isFinite(hi)) { lo = 0; hi = 1; }
    if (hi - lo < 1e-9) { hi = lo + 1; }
    var pad = (hi - lo) * 0.08;
    return { lo: lo - pad, hi: hi + pad };
  }
  function xOf(index, range) {
    var plot = geometry.width - geometry.left - geometry.right;
    var span = Math.max(range.end - range.start, 1);
    return geometry.left + plot * ((index - range.start) / span);
  }
  function yOf(value, bounds) {
    var plot = geometry.height - geometry.top - geometry.bottom;
    var frac = (value - bounds.lo) / (bounds.hi - bounds.lo);
    return geometry.top + plot * (1 - frac);
  }
  function indexAtX(clientX) {
    var rect = canvas.getBoundingClientRect();
    var x = clientX - rect.left;
    var range = indexRange();
    var plot = geometry.width - geometry.left - geometry.right;
    var frac = (x - geometry.left) / Math.max(plot, 1);
    var index = range.start + Math.round(frac * Math.max(range.end - range.start, 1));
    return Math.max(range.start, Math.min(range.end, index));
  }

  function drawAxes(bounds, range) {
    var plotW = geometry.width - geometry.left - geometry.right;
    var plotH = geometry.height - geometry.top - geometry.bottom;
    ctx.strokeStyle = "#17233a";
    ctx.lineWidth = 1;
    ctx.font = "11px system-ui";
    for (var g = 0; g <= 4; g += 1) {
      var value = bounds.lo + (bounds.hi - bounds.lo) * (g / 4);
      var y = yOf(value, bounds);
      ctx.beginPath();
      ctx.moveTo(geometry.left, y);
      ctx.lineTo(geometry.left + plotW, y);
      ctx.stroke();
      ctx.fillStyle = "#8d9ab8";
      ctx.textAlign = "right";
      ctx.fillText(fmt(value, trimDigits(value)), geometry.left - 8, y + 4);
    }
    var rows = points();
    var meta = legend();
    var lastDate = -1;
    ctx.textAlign = "left";
    ctx.font = "10.5px system-ui";
    for (var i = range.start; i <= range.end; i += 1) {
      var point = rows[i];
      if (!point) { continue; }
      if (point[1] !== lastDate) {
        lastDate = point[1];
        var x = xOf(i, range);
        ctx.strokeStyle = "#1d2c46";
        ctx.beginPath();
        ctx.moveTo(x, geometry.top);
        ctx.lineTo(x, geometry.top + plotH);
        ctx.stroke();
        ctx.fillStyle = "#6f7f9e";
        ctx.fillText(meta.dates[point[1]] || "", x + 4, geometry.height - 8);
      }
    }
  }

  function drawSeries(bounds, range) {
    var rows = points();
    for (var a = 0; a < ARMS.length; a += 1) {
      var arm = ARMS[a];
      if (!state.visible[arm]) { continue; }
      ctx.strokeStyle = (DATA.arm_colors || {})[arm] || "#ffffff";
      ctx.lineWidth = arm === "Actual" ? 1.8 : 1.2;
      ctx.globalAlpha = arm === "Actual" ? 1.0 : 0.9;
      ctx.beginPath();
      var started = false;
      for (var i = range.start; i <= range.end; i += 1) {
        var point = rows[i];
        if (!point) { continue; }
        var value = state.mode === "price" ? priceOf(point, arm) : bubbleOf(point, arm);
        if (!isFinite(value)) { started = false; continue; }
        var x = xOf(i, range);
        var y = yOf(value, bounds);
        if (!started) { ctx.moveTo(x, y); started = true; } else { ctx.lineTo(x, y); }
      }
      ctx.stroke();
      ctx.globalAlpha = 1.0;
    }
  }

  function drawCrosshair(bounds, range) {
    var rows = points();
    var point = rows[state.hover];
    if (!point) { return; }
    var x = xOf(state.hover, range);
    ctx.strokeStyle = "#6c8bc0";
    ctx.setLineDash([3, 3]);
    ctx.beginPath();
    ctx.moveTo(x, geometry.top);
    ctx.lineTo(x, geometry.height - geometry.bottom);
    ctx.stroke();
    ctx.setLineDash([]);
    for (var a = 0; a < ARMS.length; a += 1) {
      var arm = ARMS[a];
      if (!state.visible[arm]) { continue; }
      var value = state.mode === "price" ? priceOf(point, arm) : bubbleOf(point, arm);
      if (!isFinite(value)) { continue; }
      ctx.fillStyle = (DATA.arm_colors || {})[arm] || "#ffffff";
      ctx.beginPath();
      ctx.arc(x, yOf(value, bounds), 2.6, 0, Math.PI * 2);
      ctx.fill();
    }
  }

  function updateTooltip(index) {
    var rows = points();
    var point = rows[index];
    if (!point) { tooltip.style.display = "none"; return; }
    var meta = legend();
    var weekdayLabels = DATA.weekday_labels || [];
    var colors = DATA.arm_colors || {};
    var labels = DATA.arm_labels || {};
    var html = [];
    html.push(
      '<div class="row"><b>' + (meta.dates[point[1]] || "") + "</b><span>" +
      (meta.times[point[2]] || "") + "</span></div>"
    );
    html.push(
      '<div class="row"><span>روز هفته</span><span>' +
      (weekdayLabels[point[3]] || "") + " · ساعت " + point[4] + "</span></div>"
    );
    for (var a = 0; a < ARMS.length; a += 1) {
      var arm = ARMS[a];
      html.push(
        '<div class="row"><span style="color:' + (colors[arm] || "#ffffff") + '">' +
        (labels[arm] || arm) + "</span><span>" + fmt(priceOf(point, arm), 0) +
        " T · " + fmtSigned(deltaBps(point, arm), 2) + " bps</span></div>"
      );
    }
    html.push(
      '<div class="rent">رانت کدشدهٔ فعال: ' + (meta.rents[point[14]] || "—") +
      "<br>حباب لحظه: " + fmtSigned(point[7], 2) + " bps · پریتی " +
      fmt(point[8], 0) + "</div>"
    );
    tooltip.innerHTML = html.join("");
    tooltip.style.display = "block";
    var rect = canvas.getBoundingClientRect();
    var x = xOf(index, indexRange());
    var left = x + 16;
    if (left + 290 > rect.width) { left = Math.max(8, x - 296); }
    tooltip.style.left = left + "px";
    tooltip.style.top = "18px";
  }

  function draw() {
    resize();
    var rows = points();
    ctx.clearRect(0, 0, geometry.width, geometry.height);
    if (!rows.length) {
      ctx.fillStyle = "#8d9ab8";
      ctx.font = "13px system-ui";
      ctx.textAlign = "center";
      ctx.fillText("داده‌ای برای این افق در دسترس نیست", geometry.width / 2, geometry.height / 2);
      return;
    }
    var range = indexRange();
    var bounds = windowBounds();
    drawAxes(bounds, range);
    drawSeries(bounds, range);
    if (state.hover >= range.start && state.hover <= range.end) {
      drawCrosshair(bounds, range);
    }
  }

  function setZoom(start, end) {
    var lo = Math.max(0, Math.min(1, start));
    var hi = Math.max(0, Math.min(1, end));
    if (hi - lo < 0.01) { hi = Math.min(1, lo + 0.01); }
    state.start = lo;
    state.end = hi;
    document.getElementById("zoom-start").value = String(Math.round(lo * 1000));
    document.getElementById("zoom-end").value = String(Math.round(hi * 1000));
    draw();
  }

  function bind() {
    var horizonButtons = document.querySelectorAll("[data-horizon]");
    for (var i = 0; i < horizonButtons.length; i += 1) {
      horizonButtons[i].addEventListener("click", function (event) {
        state.horizon = event.currentTarget.getAttribute("data-horizon");
        state.hover = -1;
        tooltip.style.display = "none";
        var group = document.querySelectorAll("[data-horizon]");
        for (var k = 0; k < group.length; k += 1) {
          group[k].className =
            group[k].getAttribute("data-horizon") === state.horizon ? "active" : "";
        }
        setZoom(0, 1);
      });
    }
    var modeButtons = document.querySelectorAll("[data-mode]");
    for (var m = 0; m < modeButtons.length; m += 1) {
      modeButtons[m].addEventListener("click", function (event) {
        state.mode = event.currentTarget.getAttribute("data-mode");
        var group = document.querySelectorAll("[data-mode]");
        for (var k = 0; k < group.length; k += 1) {
          group[k].className =
            group[k].getAttribute("data-mode") === state.mode ? "active" : "";
        }
        draw();
      });
    }
    var seriesButtons = document.querySelectorAll("[data-arm]");
    for (var s = 0; s < seriesButtons.length; s += 1) {
      seriesButtons[s].addEventListener("click", function (event) {
        var arm = event.currentTarget.getAttribute("data-arm");
        state.visible[arm] = !state.visible[arm];
        event.currentTarget.className = "series" + (state.visible[arm] ? "" : " off");
        draw();
      });
    }
    document.getElementById("zoom-start").addEventListener("input", function (event) {
      setZoom(Number(event.target.value) / 1000, state.end);
    });
    document.getElementById("zoom-end").addEventListener("input", function (event) {
      setZoom(state.start, Number(event.target.value) / 1000);
    });
    document.getElementById("zoom-reset").addEventListener("click", function () {
      setZoom(0, 1);
    });
    document.getElementById("zoom-last-day").addEventListener("click", function () {
      var rows = points();
      if (!rows.length) { return; }
      var target = rows[rows.length - 1][0] - 86400;
      var index = 0;
      for (var i = 0; i < rows.length; i += 1) {
        if (rows[i][0] >= target) { index = i; break; }
      }
      setZoom(index / Math.max(rows.length - 1, 1), 1);
    });
    canvas.addEventListener("mousemove", function (event) {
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

  bind();
  draw();
})();
"""


def _render_horizon_buttons(result: Mapping[str, Any]) -> str:
    horizons = list(result.get("horizons") or [])
    minutes = result.get("horizon_minutes") or {}
    default = "H60" if "H60" in horizons else (horizons[0] if horizons else "")
    out = []
    for horizon in horizons:
        active = " active" if horizon == default else ""
        out.append(
            f'<button data-horizon="{horizon}" class="{active.strip()}" '
            f'title="{int(minutes.get(horizon, 0))} دقیقهٔ معاملاتی">'
            f"{horizon} · {int(minutes.get(horizon, 0))}m</button>"
        )
    return "".join(out)


def _render_mode_buttons() -> str:
    return (
        '<button data-mode="price" class="active">قیمت (تومان)</button>'
        '<button data-mode="bubble">حباب (bps)</button>'
    )


def _render_series_buttons() -> str:
    out = []
    for arm in ARM_ORDER:
        out.append(
            f'<button class="series" data-arm="{arm}">'
            f'<i style="background:{ARM_COLORS[arm]}"></i>{ARM_LABELS[arm]}</button>'
        )
    return "".join(out)


def render_offer_rent_time_chart_html(result: Mapping[str, Any]) -> str:
    """Render the fully self-contained offline dashboard HTML."""

    payload = _chart_payload(result)
    data_json = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).replace(
        "</", "<\\/"
    )
    dataset = result.get("dataset") or {}
    split = dataset.get("split") or {}
    cutoff = result.get("cutoff_epoch")
    meta = (
        f"cutoff = {cutoff} · پنجرهٔ آزمون {int(result.get('cutoff_days') or 0)} روز · "
        f"embargo = {int(result.get('embargo_seconds') or 0)}s · "
        f"LLM backend = {result.get('llm_backend')} · "
        f"ویژگی‌ها = {int(result.get('feature_count') or 0)} · "
        f"seq_len = {int(dataset.get('sequence_len') or 0)}"
    )
    split_text = (
        f"Train (fit/val) = {int(split.get('fit_rows') or 0)} / "
        f"{int(split.get('val_rows') or 0)} دقیقه · OOS = {int(split.get('eval_rows') or 0)} دقیقه"
    )
    html = f"""<!DOCTYPE html>
<html lang="fa" dir="rtl">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1" />
<title>رانت و زمان تهران · نمودار یکپارچهٔ ۱۰ روز</title>
<style>{_CHART_STYLE}</style>
</head>
<body>
{_CHART_BODY.replace("@@META@@", meta).replace("@@SPLIT@@", split_text).replace("@@HORIZON_BUTTONS@@", _render_horizon_buttons(result)).replace("@@MODE_BUTTONS@@", _render_mode_buttons()).replace("@@SERIES_BUTTONS@@", _render_series_buttons()).replace("@@KPI@@", _render_kpi_table(result)).replace("@@FINGERPRINTS@@", _render_fingerprint_table(result)).replace("@@TEHRAN@@", _render_tehran_effects(result))}
<script id="rent-time-data" type="application/json">{data_json}</script>
<script>
{_CHART_JS}
</script>
</body>
</html>
"""
    return html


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
    directory = Path(tempfile.mkdtemp(prefix="rent-time-js-"))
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


def render_offer_rent_time_report_md(result: Mapping[str, Any]) -> str:
    """Structured markdown report of the frozen 10-day study."""

    lines: list[str] = []
    lines.append("# رانت کدشدهٔ آفرها + زمان تهران · بنچمارک ۱۰ روزهٔ خارج از نمونه\n")
    lines.append(
        f"- cutoff_epoch: `{result.get('cutoff_epoch')}` "
        f"(آخرین گرید `{result.get('last_grid_epoch')}`, پنجرهٔ آزمون "
        f"`{result.get('cutoff_days')}` روز)"
    )
    lines.append(f"- embargo: `{result.get('embargo_seconds')}` ثانیه")
    lines.append(
        "- افق‌ها: "
        + ", ".join(
            f"{key} ({int(minutes)}m)"
            for key, minutes in (result.get("horizon_minutes") or {}).items()
        )
    )
    lines.append(f"- LLM backend: `{result.get('llm_backend')}`")
    dataset = result.get("dataset") or {}
    lines.append(
        f"- ویژگی‌های برازش‌شده: `{result.get('feature_count')}` · "
        f"seq_len `{dataset.get('sequence_len')}` · rows `{dataset.get('rows')}`"
    )
    split = dataset.get("split") or {}
    lines.append(
        f"- split: fit `{split.get('fit_rows')}` / val `{split.get('val_rows')}` / "
        f"OOS `{split.get('eval_rows')}` دقیقه"
    )
    timings = result.get("timing_seconds") or {}
    lines.append(
        "- زمان اجرا (ثانیه): "
        + ", ".join(f"{key} `{value}`" for key, value in timings.items())
    )

    lines.append("\n## وزن‌های اجماع (برازش‌شده فقط روی Validation پیش از Cutoff)\n")
    lines.append("| افق | ML | Neural | LLM |")
    lines.append("| --- | --- | --- | --- |")
    for horizon, row in (result.get("consensus_weights") or {}).items():
        values = list(row) + [0.0] * max(0, 3 - len(row))
        lines.append(
            f"| {horizon} | {values[0]:.2f} | {values[1]:.2f} | {values[2]:.2f} |"
        )

    lines.append("\n## KPI روی پنجرهٔ ۱۰ روزهٔ OOS (زیرمجموعهٔ بدون هم‌پوشانی)\n")
    lines.append("| افق | مدل | MAE bps | MAE Toman | DirAcc | R² | n |")
    lines.append("| --- | --- | --- | --- | --- | --- | --- |")
    for horizon, block in (result.get("metrics") or {}).items():
        for arm in MODEL_ARMS:
            row = (block or {}).get(arm) or {}
            lines.append(
                f"| {horizon} | {arm} | {_fmt(row.get('mae_bps'), 3)} | "
                f"{_fmt(row.get('mae_toman'), 0)} | "
                f"{_fmt((row.get('dir_acc') or 0) * 100, 2)}% | "
                f"{_fmt(row.get('r2_bps'), 3)} | {_fmt(row.get('n'), 0)} |"
            )

    lines.append("\n## اثر انگشت‌های رانت کدشده (Train پیش از Cutoff ↔ OOS)\n")
    lines.append(
        "| امضا | افق | جهت | میانگین bps (Train) | Hit (Train) | پشتوانه | "
        "میانگین bps (OOS) | Hit (OOS) | پشتوانهٔ OOS | شیفت تومان (OOS) |"
    )
    lines.append("| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |")
    for entry in result.get("coded_rent_fingerprints") or []:
        hit_oos = entry.get("hit_rate_oos")
        lines.append(
            f"| `{entry.get('mod')} = {entry.get('value')}` | {entry.get('horizon')} | "
            f"{entry.get('sign')} | {_fmt(entry.get('mean_bps_train'), 3)} | "
            f"{_fmt((entry.get('hit_rate_train') or 0) * 100, 2)}% | "
            f"{_fmt(entry.get('support_train'), 0)} | "
            f"{_fmt(entry.get('mean_bps_oos'), 3)} | "
            f"{_fmt(hit_oos * 100, 2) + '%' if hit_oos is not None else '—'} | "
            f"{_fmt(entry.get('support_oos'), 0)} | "
            f"{_fmt(entry.get('shift_toman_oos'), 0)} |"
        )

    effects = result.get("tehran_time_effects") or {}
    if effects:
        horizon = effects.get("horizon", "")
        lines.append(f"\n## اثرهای زمانی تهران ({horizon}) · Train ↔ OOS\n")
        for family, title in (
            ("tehran_hour", "ساعت تهران"),
            ("tehran_weekday", "روز هفته"),
            ("jalali_day", "روز ماه جلالی"),
        ):
            rows = effects.get(family) or []
            if not rows:
                continue
            lines.append(f"### {title}\n")
            lines.append("| کلید | میانگین bps (Train) | n | میانگین bps (OOS) | n |")
            lines.append("| --- | --- | --- | --- | --- |")
            for row in rows:
                key = row.get("key")
                label = (
                    WEEKDAY_LABELS_FA.get(int(key), str(key))
                    if family == "tehran_weekday"
                    else f"{int(key):02d}"
                )
                lines.append(
                    f"| {label} | {_fmt(row.get('mean_bps_train'), 3)} | "
                    f"{_fmt(row.get('n_train'), 0)} | "
                    f"{_fmt(row.get('mean_bps_oos'), 3)} | "
                    f"{_fmt(row.get('n_oos'), 0)} |"
                )
            lines.append("")

    failures = result.get("arm_failures") or {}
    if failures:
        lines.append("## خطاهای مسیرها\n")
        for arm, message in failures.items():
            lines.append(f"- `{arm}`: {message}")
    lines.append(
        "\n---\n"
        "همهٔ آماره‌ها، آستانه‌های کوانتایل، درخت‌ها و وزن‌ها فقط روی دادهٔ پیش از Cutoff "
        "برازش شده‌اند؛ پنجرهٔ ۱۰ روزهٔ انتهایی هیچ نقشی در برازش نداشته است.\n"
    )
    return "\n".join(lines) + "\n"


PREDICTION_COLUMNS: tuple[str, ...] = (
    "horizon",
    "epoch",
    "jalali_date",
    "tehran_time",
    "weekday",
    "hour",
    "jalali_day",
    "actual_delta_bps",
    "spot_bubble_bps",
    "parity_toman",
    "actual_price_toman",
    "pred_ml_bps",
    "pred_neural_bps",
    "pred_llm_bps",
    "pred_consensus_bps",
    "rent_signature",
)


def write_predictions_parquet(path: str | Path, result: Mapping[str, Any]) -> Path:
    """Flatten the per-timestamp predictions into one long parquet table."""

    import polars as pl

    columns: dict[str, list[Any]] = {name: [] for name in PREDICTION_COLUMNS}
    for horizon, block in (result.get("series") or {}).items():
        dates = block.get("dates") or []
        times = block.get("times") or []
        rents = block.get("rents") or []
        for point in block.get("points") or []:
            columns["horizon"].append(horizon)
            columns["epoch"].append(int(point[0]))
            columns["jalali_date"].append(
                dates[int(point[1])] if int(point[1]) < len(dates) else ""
            )
            columns["tehran_time"].append(
                times[int(point[2])] if int(point[2]) < len(times) else ""
            )
            columns["weekday"].append(int(point[3]))
            columns["hour"].append(int(point[4]))
            columns["jalali_day"].append(int(point[5]))
            columns["actual_delta_bps"].append(float(point[6]))
            columns["spot_bubble_bps"].append(float(point[7]))
            columns["parity_toman"].append(float(point[8]))
            columns["actual_price_toman"].append(float(point[9]))
            columns["pred_ml_bps"].append(float(point[10]))
            columns["pred_neural_bps"].append(float(point[11]))
            columns["pred_llm_bps"].append(float(point[12]))
            columns["pred_consensus_bps"].append(float(point[13]))
            columns["rent_signature"].append(
                rents[int(point[14])] if int(point[14]) < len(rents) else ""
            )
    frame = pl.DataFrame(columns)
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    frame.write_parquet(target)
    return target


def write_offer_rent_time_outputs(
    output_dir: str | Path,
    result: Mapping[str, Any],
    *,
    write_parquet: bool = True,
) -> dict[str, Path]:
    """Write the HTML dashboard, markdown report, JSON summary and predictions."""

    directory = Path(output_dir)
    directory.mkdir(parents=True, exist_ok=True)
    html_path = directory / CHART_FILENAME
    html_path.write_text(render_offer_rent_time_chart_html(result), encoding="utf-8")
    report_path = directory / REPORT_FILENAME
    report_path.write_text(render_offer_rent_time_report_md(result), encoding="utf-8")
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
        written["predictions"] = write_predictions_parquet(
            directory / PREDICTIONS_FILENAME, result
        )
    return written
