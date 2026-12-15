"""Pure-stdlib HTML renderer for the read-only Phase 3 ``/pod-scenarios`` page.

Only the Python standard library is imported (``html``/``json``/``typing``)
because the operator dashboard runs under system ``python3``. All JavaScript is
classic (non-module) inline script that passes ``node --check`` cleanly, and no
external CDN/font assets are referenced.
"""

from __future__ import annotations

import html
import json
from typing import Any, Mapping

POD_SCENARIOS_CSS = """
:root {
  --pod-bg: #070b14;
  --pod-card: #0f172a;
  --pod-card-2: #111c33;
  --pod-line: rgba(148, 163, 184, 0.22);
  --pod-text: #e2e8f0;
  --pod-muted: #94a3b8;
  --pod-emerald: #34d399;
  --pod-amber: #fbbf24;
  --pod-rose: #fb7185;
  --pod-sky: #38bdf8;
}
* { box-sizing: border-box; }
body {
  margin: 0;
  padding: 0;
  background: var(--pod-bg);
  color: var(--pod-text);
  font-family: Vazirmatn, "Vazir", Tahoma, "Segoe UI", sans-serif;
  font-size: 14px;
  line-height: 1.7;
}
a { color: var(--pod-sky); text-decoration: none; }
a:hover { text-decoration: underline; }
.pod-shell { max-width: 1480px; margin: 0 auto; padding: 18px 16px 40px; }
.pod-header {
  display: flex;
  flex-wrap: wrap;
  gap: 14px;
  justify-content: space-between;
  align-items: flex-start;
  background: linear-gradient(135deg, #0f172a, #0b1324 60%, #0f172a);
  border: 1px solid var(--pod-line);
  border-radius: 18px;
  padding: 18px 20px;
  margin-bottom: 16px;
}
.pod-kicker { color: var(--pod-muted); font-size: 12px; letter-spacing: 0.2px; }
.pod-header h1 { margin: 6px 0 4px; font-size: 22px; line-height: 1.5; }
.pod-sub { margin: 0; color: var(--pod-muted); font-size: 13px; }
.pod-header-meta {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
  align-items: center;
  justify-content: flex-end;
  max-width: 560px;
}
.pod-pill {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  border-radius: 999px;
  border: 1px solid var(--pod-line);
  background: rgba(15, 23, 42, 0.72);
  color: var(--pod-text);
  padding: 5px 12px;
  font-size: 12px;
  white-space: nowrap;
}
.pod-pill-muted { color: var(--pod-muted); }
.pod-pill[hidden] { display: none; }
.pod-pill-regime {
  border-color: rgba(56, 189, 248, 0.45);
  background: rgba(56, 189, 248, 0.12);
  color: #bae6fd;
}
.pod-pill-meta-v2 {
  border-color: rgba(52, 211, 153, 0.45);
  background: rgba(16, 185, 129, 0.14);
  color: #a7f3d0;
  direction: ltr;
}
.pod-pill-gpu {
  border-color: rgba(52, 211, 153, 0.5);
  background: rgba(16, 185, 129, 0.16);
  color: #a7f3d0;
}
.pod-pill-cpu {
  border-color: rgba(251, 191, 36, 0.45);
  background: rgba(251, 191, 36, 0.12);
  color: #fde68a;
}
.pod-refresh {
  cursor: pointer;
  border-radius: 999px;
  border: 1px solid rgba(56, 189, 248, 0.45);
  background: rgba(56, 189, 248, 0.14);
  color: #bae6fd;
  padding: 6px 16px;
  font-family: inherit;
  font-size: 12px;
}
.pod-refresh:disabled { opacity: 0.6; cursor: progress; }
.pod-back {
  border-radius: 999px;
  border: 1px solid var(--pod-line);
  padding: 6px 14px;
  font-size: 12px;
}
.pod-section-title {
  display: flex;
  align-items: center;
  gap: 10px;
  margin: 26px 0 12px;
  font-size: 16px;
}
.pod-section-title::before {
  content: "";
  width: 6px;
  height: 18px;
  border-radius: 4px;
  background: linear-gradient(180deg, var(--pod-sky), var(--pod-emerald));
}
.pod-card {
  background: var(--pod-card);
  border: 1px solid var(--pod-line);
  border-radius: 16px;
  padding: 16px;
}
.pod-loading { color: var(--pod-muted); text-align: center; }
.pod-market-strip {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(190px, 1fr));
  gap: 10px;
  margin-bottom: 14px;
}
.pod-market-cell {
  background: var(--pod-card);
  border: 1px solid var(--pod-line);
  border-radius: 14px;
  padding: 12px 14px;
}
.pod-market-label { color: var(--pod-muted); font-size: 12px; }
.pod-market-value { font-size: 17px; font-weight: 700; margin-top: 2px; direction: ltr; text-align: right; }
.pod-alert {
  border-radius: 16px;
  padding: 14px 18px;
  margin-bottom: 6px;
  border: 1px solid var(--pod-line);
  background: var(--pod-card);
}
.pod-alert.is-warning {
  border-color: rgba(251, 113, 133, 0.55);
  background: linear-gradient(135deg, rgba(251, 113, 133, 0.16), rgba(15, 23, 42, 0.9));
}
.pod-alert.is-calm {
  border-color: rgba(52, 211, 153, 0.45);
  background: linear-gradient(135deg, rgba(16, 185, 129, 0.14), rgba(15, 23, 42, 0.9));
}
.pod-alert-head { display: flex; flex-wrap: wrap; gap: 10px; align-items: center; }
.pod-alert-title { font-size: 15px; font-weight: 700; }
.pod-alert-state { font-size: 11px; color: var(--pod-muted); direction: ltr; }
.pod-alert-body { margin: 8px 0 0; color: var(--pod-text); font-size: 13px; }
.pod-alert-body + .pod-alert-body { margin-top: 6px; color: var(--pod-muted); }
.pod-pod-grid {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(285px, 1fr));
  gap: 12px;
}
.pod-pod-card { display: flex; flex-direction: column; gap: 8px; }
.pod-pod-card.is-reserved {
  border-style: dashed;
  border-color: rgba(148, 163, 184, 0.35);
  opacity: 0.72;
}
.pod-pod-head { display: flex; justify-content: space-between; gap: 8px; align-items: flex-start; }
.pod-pod-title { font-size: 15px; font-weight: 700; }
.pod-pod-role { color: var(--pod-muted); font-size: 12px; min-height: 18px; }
.pod-status {
  border-radius: 999px;
  padding: 3px 10px;
  font-size: 11px;
  border: 1px solid var(--pod-line);
  white-space: nowrap;
}
.pod-status-ok { color: #a7f3d0; border-color: rgba(52, 211, 153, 0.45); background: rgba(16, 185, 129, 0.14); }
.pod-status-stale { color: #fde68a; border-color: rgba(251, 191, 36, 0.4); background: rgba(251, 191, 36, 0.12); }
.pod-status-closed { color: #cbd5e1; border-color: rgba(148, 163, 184, 0.35); background: rgba(148, 163, 184, 0.16); }
.pod-status-reserved { color: #cbd5f5; border-color: rgba(148, 163, 184, 0.4); background: rgba(148, 163, 184, 0.12); }
.pod-status-error { color: #fecdd3; border-color: rgba(251, 113, 133, 0.5); background: rgba(251, 113, 133, 0.16); }
.pod-reserved-badge {
  align-self: flex-start;
  font-size: 11px;
  border-radius: 999px;
  padding: 2px 10px;
  border: 1px dashed rgba(148, 163, 184, 0.5);
  color: var(--pod-muted);
}
.pod-card-badges { display: flex; flex-wrap: wrap; gap: 6px; }
.pod-weight-pill {
  font-size: 11px;
  border-radius: 999px;
  padding: 2px 10px;
  border: 1px solid rgba(52, 211, 153, 0.45);
  background: rgba(16, 185, 129, 0.14);
  color: #a7f3d0;
}
.pod-group-pill {
  font-size: 11px;
  border-radius: 999px;
  padding: 2px 10px;
  border: 1px solid var(--pod-line);
  background: rgba(148, 163, 184, 0.12);
  color: var(--pod-muted);
}
.pod-micro-pill {
  font-size: 11px;
  border-radius: 999px;
  padding: 2px 10px;
  border: 1px solid rgba(56, 189, 248, 0.4);
  background: rgba(56, 189, 248, 0.12);
  color: #bae6fd;
}
.pod-dir-row { display: flex; flex-wrap: wrap; gap: 8px; align-items: center; }
.pod-dir {
  border-radius: 10px;
  padding: 3px 10px;
  font-size: 12px;
  font-weight: 700;
  border: 1px solid var(--pod-line);
}
.pod-dir-up { color: #a7f3d0; border-color: rgba(52, 211, 153, 0.45); background: rgba(16, 185, 129, 0.14); }
.pod-dir-down { color: #fecdd3; border-color: rgba(251, 113, 133, 0.5); background: rgba(251, 113, 133, 0.16); }
.pod-dir-flat { color: #cbd5f5; border-color: rgba(148, 163, 184, 0.4); background: rgba(148, 163, 184, 0.12); }
.pod-move { font-size: 12px; color: var(--pod-muted); direction: ltr; }
.pod-bar { height: 7px; border-radius: 999px; background: rgba(148, 163, 184, 0.18); overflow: hidden; }
.pod-bar > span { display: block; height: 100%; border-radius: 999px; background: linear-gradient(90deg, var(--pod-sky), var(--pod-emerald)); }
.pod-bar-note { display: flex; justify-content: space-between; font-size: 11px; color: var(--pod-muted); }
.pod-bullets { margin: 0; padding-inline-start: 18px; color: var(--pod-muted); font-size: 12px; }
.pod-bullets li { margin-bottom: 2px; }
.pod-bullets li::marker { color: var(--pod-sky); }
.pod-horizon-tabs { display: flex; flex-wrap: wrap; gap: 8px; margin-bottom: 10px; }
.pod-tab {
  cursor: pointer;
  border-radius: 999px;
  border: 1px solid var(--pod-line);
  background: var(--pod-card);
  color: var(--pod-text);
  padding: 6px 18px;
  font-family: inherit;
  font-size: 13px;
}
.pod-tab.is-active {
  border-color: rgba(56, 189, 248, 0.6);
  background: rgba(56, 189, 248, 0.16);
  color: #bae6fd;
}
.pod-horizon-meta { color: var(--pod-muted); font-size: 12px; margin-bottom: 12px; }
.pod-scenario-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(320px, 1fr)); gap: 12px; }
.pod-scenario { display: flex; flex-direction: column; gap: 8px; }
.pod-scenario-head { display: flex; justify-content: space-between; align-items: center; gap: 8px; }
.pod-role {
  border-radius: 999px;
  padding: 3px 12px;
  font-size: 11px;
  border: 1px solid var(--pod-line);
  color: var(--pod-muted);
}
.pod-role-main { color: #bae6fd; border-color: rgba(56, 189, 248, 0.5); background: rgba(56, 189, 248, 0.14); }
.pod-role-alt { color: #fde68a; border-color: rgba(251, 191, 36, 0.4); background: rgba(251, 191, 36, 0.12); }
.pod-role-risk { color: #fecdd3; border-color: rgba(251, 113, 133, 0.5); background: rgba(251, 113, 133, 0.16); }
.pod-scenario-title { font-size: 15px; font-weight: 700; }
.pod-prob-row { display: flex; justify-content: space-between; align-items: baseline; font-size: 12px; color: var(--pod-muted); }
.pod-prob-value { font-size: 15px; font-weight: 700; color: var(--pod-text); }
.pod-target { font-size: 18px; font-weight: 700; direction: ltr; text-align: right; }
.pod-delta { font-size: 12px; color: var(--pod-muted); direction: ltr; text-align: right; }
.pod-range { position: relative; height: 26px; margin-top: 4px; }
.pod-range-track {
  position: absolute; inset-inline: 0; top: 10px; height: 6px;
  border-radius: 999px; background: rgba(148, 163, 184, 0.2);
}
.pod-range-marker {
  position: absolute; top: 4px; width: 3px; height: 18px; border-radius: 2px;
  background: var(--pod-text); transform: translateX(-50%);
}
.pod-range-marker.is-target { background: var(--pod-emerald); }
.pod-range-labels { display: flex; justify-content: space-between; font-size: 11px; color: var(--pod-muted); direction: ltr; }
.pod-kv { display: grid; grid-template-columns: 108px 1fr; gap: 4px 8px; font-size: 12px; }
.pod-kv dt { color: var(--pod-muted); }
.pod-kv dd { margin: 0; }
.pod-trap { color: #fda4af; font-size: 12px; }
.pod-score-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(420px, 1fr)); gap: 12px; }
.pod-panel { background: var(--pod-card); border: 1px solid var(--pod-line); border-radius: 16px; padding: 16px; }
.pod-panel h2 { margin: 0 0 4px; font-size: 15px; }
.pod-panel-sub { margin: 0 0 12px; color: var(--pod-muted); font-size: 12px; }
.pod-metric-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(120px, 1fr)); gap: 8px; margin-bottom: 12px; }
.pod-metric { border: 1px solid var(--pod-line); border-radius: 12px; padding: 8px 10px; background: var(--pod-card-2); }
.pod-metric-label { color: var(--pod-muted); font-size: 11px; }
.pod-metric-value { font-size: 15px; font-weight: 700; direction: ltr; text-align: right; }
.pod-table-wrap { overflow-x: auto; }
.pod-table { width: 100%; border-collapse: collapse; font-size: 12px; }
.pod-table th, .pod-table td { padding: 6px 8px; border-bottom: 1px solid var(--pod-line); text-align: right; white-space: nowrap; }
.pod-table th { color: var(--pod-muted); font-weight: 600; }
.pod-table td.is-num { direction: ltr; text-align: right; }
.pod-hit-yes { color: #a7f3d0; }
.pod-hit-no { color: #fecdd3; }
.pod-hit-none { color: var(--pod-muted); }
.pod-empty { color: var(--pod-muted); font-size: 12px; padding: 10px 0; }
.pod-v2-block {
  margin-top: 12px;
  border: 1px solid rgba(56, 189, 248, 0.28);
  border-radius: 14px;
  background: rgba(56, 189, 248, 0.05);
  padding: 10px 12px;
}
.pod-v2-block h3 { margin: 0 0 8px; font-size: 13px; color: #bae6fd; }
.pod-v2-note { margin: 0 0 8px; font-size: 11px; color: var(--pod-muted); }
.pod-v2-delta { margin: 8px 0 0; font-size: 11px; color: var(--pod-muted); }
.pod-delta-good { color: #a7f3d0; }
.pod-delta-bad { color: #fecdd3; }
.pod-news-toolbar { display: flex; flex-wrap: wrap; gap: 6px; align-items: center; margin-bottom: 10px; }
.pod-news-pill {
  cursor: pointer;
  border-radius: 999px;
  border: 1px solid var(--pod-line);
  background: var(--pod-card-2);
  color: var(--pod-muted);
  padding: 4px 12px;
  font-family: inherit;
  font-size: 11px;
}
.pod-news-pill.is-active {
  border-color: rgba(56, 189, 248, 0.65);
  background: rgba(56, 189, 248, 0.16);
  color: #bae6fd;
}
.pod-news-sep { width: 1px; height: 18px; background: var(--pod-line); margin: 0 2px; }
.pod-rel-badge {
  display: inline-block;
  border-radius: 999px;
  padding: 1px 8px;
  font-size: 10px;
  font-weight: 700;
  border: 1px solid var(--pod-line);
  margin-inline-end: 4px;
}
.pod-rel-high { color: #fecdd3; border-color: rgba(251, 113, 133, 0.55); background: rgba(251, 113, 133, 0.16); }
.pod-rel-medium { color: #fde68a; border-color: rgba(251, 191, 36, 0.45); background: rgba(251, 191, 36, 0.14); }
.pod-rel-low { color: #bae6fd; border-color: rgba(56, 189, 248, 0.45); background: rgba(56, 189, 248, 0.12); }
.pod-rel-noise { color: #94a3b8; border-color: rgba(148, 163, 184, 0.35); background: rgba(148, 163, 184, 0.10); }
.pod-tg-badge {
  display: inline-block;
  border-radius: 999px;
  padding: 1px 7px;
  font-size: 10px;
  color: #a7f3d0;
  border: 1px solid rgba(52, 211, 153, 0.45);
  background: rgba(16, 185, 129, 0.14);
  margin-inline-end: 4px;
}
.pod-dup-badge {
  display: inline-block;
  border-radius: 999px;
  padding: 1px 7px;
  font-size: 10px;
  color: #cbd5e1;
  border: 1px solid rgba(148, 163, 184, 0.35);
  background: rgba(148, 163, 184, 0.10);
  margin-inline-end: 4px;
}
.pod-conf-badge {
  display: inline-block;
  border-radius: 999px;
  padding: 1px 7px;
  font-size: 10px;
  color: #fde68a;
  border: 1px solid rgba(245, 158, 11, 0.55);
  background: rgba(245, 158, 11, 0.16);
  margin-inline-end: 4px;
}
.pod-wait-badge {
  display: inline-block;
  border-radius: 999px;
  padding: 1px 7px;
  font-size: 10px;
  color: #bae6fd;
  border: 1px solid rgba(56, 189, 248, 0.45);
  background: rgba(56, 189, 248, 0.12);
  margin-inline-end: 4px;
}
.pod-shift-badge {
  display: inline-block;
  border-radius: 999px;
  padding: 1px 7px;
  font-size: 10px;
  color: #f5d0fe;
  border: 1px solid rgba(217, 70, 239, 0.45);
  background: rgba(217, 70, 239, 0.14);
  margin-inline-end: 4px;
}
.pod-theme-strip {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
  margin-bottom: 12px;
}
.pod-theme-chip {
  border-radius: 10px;
  border: 1px solid var(--pod-line);
  background: var(--pod-card-2);
  padding: 6px 10px;
  font-size: 11px;
}
.pod-theme-chip.is-habituated {
  border-color: rgba(251, 191, 36, 0.42);
  background: rgba(251, 191, 36, 0.08);
}
.pod-theme-chip.is-sensitive {
  border-color: rgba(52, 211, 153, 0.42);
  background: rgba(16, 185, 129, 0.08);
}
.pod-unavailable { border: 1px dashed rgba(251, 191, 36, 0.45); background: rgba(251, 191, 36, 0.08); border-radius: 16px; padding: 18px; }
.pod-unavailable h2 { margin: 0 0 6px; font-size: 16px; }
.pod-unavailable p { margin: 0 0 10px; color: var(--pod-muted); font-size: 13px; }
.pod-footer { margin-top: 26px; color: var(--pod-muted); font-size: 11px; text-align: center; }
@media (max-width: 720px) {
  .pod-header { flex-direction: column; }
  .pod-header-meta { justify-content: flex-start; }
  .pod-score-grid { grid-template-columns: 1fr; }
}
"""

POD_SCENARIOS_JS = r"""
(function () {
  "use strict";

  var MISSING = "—";
  var HORIZON_LABELS = { "30m": "۳۰ دقیقه", "60m": "۱ ساعت", "240m": "۴ ساعت" };
  var DIRECTION_LABELS = { UP: "صعودی", DOWN: "نزولی", FLAT: "خنثی", RANGE: "رنج" };
  var DIRECTION_ARROWS = { UP: "▲", DOWN: "▼", FLAT: "◆", RANGE: "≈" };
  var SHADOW_ROLE_LABELS = { claude_haiku: "Claude Haiku 5.5", gpt_luna: "GPT-6 Luna", deepseek_v41_flash: "DeepSeek V4.1 Flash (1214)", claude_haiku_blind: "Claude Haiku 5.5 (کور / مستقل)", deepseek_v41_flash_blind: "DeepSeek V4.1 Flash 1214 (کور / مستقل)" };
  function secondOpinionModelLabel(modelId) {
    var raw = String(modelId || "").trim();
    var m = raw.toLowerCase();
    if (!m) { return "Claude Haiku 5.5"; }
    if (m.indexOf("deepseek-v4.1-flash-1214") !== -1) { return "DeepSeek V4.1 Flash (1214)"; }
    if (m.indexOf("deepseek") !== -1) { return "DeepSeek V4.1 Flash"; }
    if (m.indexOf("gpt-6-luna") !== -1) { return "GPT-6 Luna"; }
    if (m.indexOf("claude-haiku") !== -1) { return "Claude Haiku 5.5"; }
    return raw;
  }
  var SHADOW_HORIZON_LABELS = [["60m", "۶۰ دقیقه"], ["240m", "۲۴۰ دقیقه"]];
  var SHADOW_AGREEMENT_LABELS = { AGREE: "هم‌سو", PARTIAL: "نیمه‌هم‌سو", CONFLICT: "متعارض" };
  var ROLE_LABELS = { main: "اصلی", alt: "جایگزین", risk: "ریسک/ابطال" };
  var STATUS_CLASS = {
    OK: "pod-status-ok",
    MARKET_CLOSED: "pod-status-closed",
    STALE: "pod-status-stale",
    RESERVED: "pod-status-reserved",
    ERROR: "pod-status-error",
    DISABLED: "pod-status-error",
    UNKNOWN: "pod-status-reserved"
  };
  var CONFLICT_GROUP_LABELS = {
    ALIGNED: "هم‌سو (ALIGNED)",
    DIVERGENCE: "واگرایی (DIVERGENCE)",
    NEUTRAL: "خنثی (NEUTRAL)"
  };
  var POD_LABELS = {
    market_regime_pod: "پاد رژیم بازار",
    offer_microstructure_pod: "پاد ریزساختار آفر",
    regime_time_pod: "پاد رژیم و زمان تهران",
    cross_asset_leadlag_pod: "پاد هم‌سویی بین‌بازاری",
    bubble_pod: "پاد حباب",
    orderflow_rent_pod: "پاد جریان آفر و رانت",
    herat_pod: "پاد دلار هرات",
    structure_global_pod: "پاد ساختار و بازار جهانی",
    price_anchor_pod: "پاد لنگر قیمت آبشده",
    xau_cloud_news_pod: "استراتژیست اونس (Gemini 4 Neon)",
    global_macro_news_pod: "پاد اخبار جهانی و اونس (فاز ۴)",
    iran_news_pod: "پاد اخبار و بازار طلای ایران (فاز ۴)"
  };
  var MODEL_LABELS = {
    pod_v2_meta_router: "روتر متای V2",
    pod_v1_baseline: "پایه V1 (لایه یک)",
    joint_v2_meta: "Joint V2 Meta",
    bubble_v1_live: "حباب V1 زنده",
    offer_seq_hybrid: "آفر سکونسیال هیبرید",
    ta_only: "تکنیکال تنها"
  };
  var REGIME_LABELS = {
    TREND_UP_HIGH_VOL: "روند صعودی پرنوسان",
    TREND_DOWN_HIGH_VOL: "روند نزولی پرنوسان",
    CALM_RANGE: "بازار آرام و کم‌نوسان",
    SHOCK_DIVERGENCE: "شوک نوسانی یا کشیدگی حباب"
  };

  var root = document.getElementById("pod-scenarios-root");
  var DATA_URL = root ? (root.getAttribute("data-pod-data-url") || "") : "";
  var backLink = document.getElementById("pod-back-link");
  var BACK_URL = backLink ? (backLink.getAttribute("href") || "./bubble-shadow") : "./bubble-shadow";
  var INITIAL_DATA = __INITIAL_DATA__;

  var state = {
    payload: INITIAL_DATA,
    horizon: "",
    newsFilter: { relevance: "NON_NOISE", domain: "ALL", telegramOnly: false }
  };

  function esc(value) {
    return String(value === null || value === undefined ? "" : value)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  function isNumber(value) {
    return value !== null && value !== undefined && value !== "" && isFinite(Number(value));
  }

  function faNumber(value, digits) {
    var number = Number(value);
    if (!isFinite(number)) { return MISSING; }
    var places = typeof digits === "number" ? digits : 0;
    return number.toLocaleString("fa-IR", {
      minimumFractionDigits: places,
      maximumFractionDigits: places
    });
  }

  function faSigned(value, digits, unit) {
    var number = Number(value);
    if (!isFinite(number)) { return MISSING; }
    var places = typeof digits === "number" ? digits : 1;
    var prefix = number > 0 ? "+" : "";
    return prefix + faNumber(number, places) + (unit ? " " + unit : "");
  }

  function faPct(ratio, digits) {
    var number = Number(ratio);
    if (!isFinite(number)) { return MISSING; }
    return faNumber(number * 100, typeof digits === "number" ? digits : 1) + "٪";
  }

  function toman(value) {
    var number = Number(value);
    if (!isFinite(number)) { return MISSING; }
    return faNumber(number, 0) + " تومان";
  }

  function directionClass(direction) {
    if (direction === "UP") { return "pod-dir-up"; }
    if (direction === "DOWN") { return "pod-dir-down"; }
    return "pod-dir-flat";
  }

  function directionLabel(direction) {
    return DIRECTION_LABELS[direction] || DIRECTION_LABELS.FLAT;
  }

  function directionArrow(direction) {
    return DIRECTION_ARROWS[direction] || DIRECTION_ARROWS.FLAT;
  }

  function hitBadge(value) {
    if (value === null || value === undefined) {
      return '<span class="pod-hit-none">—</span>';
    }
    if (Number(value) === 1) {
      return '<span class="pod-hit-yes">✓</span>';
    }
    return '<span class="pod-hit-no">✗</span>';
  }

  function renderHeader(payload) {
    if (!payload) { return; }
    var modeRaw = String(payload.ai_mode_raw || "").toUpperCase();
    var gpu = payload.ai_mode === "GPU_AI_VERIFIED";
    var cloud = modeRaw.indexOf("CLOUD_") === 0;
    var badge = document.getElementById("pod-ai-badge");
    var generated = document.getElementById("pod-generated-pill");
    var aiMeta = document.getElementById("pod-ai-meta-pill");
    var regimePill = document.getElementById("pod-regime-pill");
    var metaPill = document.getElementById("pod-meta-pill");
    var deepseekPill = document.getElementById("pod-deepseek-pill");
    var gptLunaPill = document.getElementById("pod-gpt-luna-pill");
    var claudeHaikuPill = document.getElementById("pod-claude-haiku-pill");
    var backend = String(payload.ai_backend || "");
    if (deepseekPill) {
      deepseekPill.hidden = backend !== "cloud_deepseek";
      deepseekPill.textContent = "DeepSeek V4.1 Flash ۲۴/۷";
    }
    if (gptLunaPill) {
      gptLunaPill.hidden = backend !== "cloud_gpt_luna";
      gptLunaPill.textContent = "GPT-6 Luna ۲۴/۷";
    }
    if (claudeHaikuPill) {
      claudeHaikuPill.hidden = backend !== "cloud_claude_haiku";
      claudeHaikuPill.textContent = "Claude Haiku 5.5 ۲۴/۷";
    }
    if (badge) {
      var aiLabel = "حالت پایدار CPU ۲۴/۷";
      if (modeRaw === "CLOUD_DEEPSEEK_VERIFIED") {
        aiLabel = "هوش مصنوعی کلود تاییدشده (DeepSeek)";
      } else if (modeRaw === "CLOUD_GPT_LUNA_VERIFIED") {
        aiLabel = "هوش مصنوعی کلود تاییدشده (GPT-6 Luna)";
      } else if (modeRaw === "CLOUD_CLAUDE_HAIKU_VERIFIED") {
        aiLabel = "هوش مصنوعی کلود تاییدشده (Claude Haiku)";
      } else if (modeRaw === "CLOUD_GEMINI_VERIFIED") {
        aiLabel = "هوش مصنوعی کلود تاییدشده (Gemini)";
      } else if (modeRaw === "CLOUD_AI_VERIFIED") {
        aiLabel = "هوش مصنوعی کلود تاییدشده ۲۴/۷";
      } else if (gpu) {
        aiLabel = "هوش مصنوعی GPU تاییدشده (RTX 3050 Ti)";
      }
      badge.className = "pod-pill " + ((gpu || cloud) ? "pod-pill-gpu" : "pod-pill-cpu");
      badge.textContent = aiLabel;
    }
    if (generated) {
      generated.textContent = "آخرین تیک: " + (payload.generated_jalali || MISSING);
    }
    if (aiMeta) {
      var parts = ["مدل: " + (payload.ai_model || "CPU")];
      if (gpu || cloud || isNumber(payload.gpu_latency_ms)) {
        parts.push((gpu ? "تاخیر GPU: " : "تاخیر AI: ") + faNumber(payload.gpu_latency_ms, 0) + "ms");
      }
      if (isNumber(payload.peak_vram_mib) && Number(payload.peak_vram_mib) > 0) {
        parts.push("VRAM: " + faNumber(payload.peak_vram_mib, 0) + "MiB");
      }
      aiMeta.textContent = parts.join(" · ");
    }
    if (regimePill) {
      var regimeFa = payload.market_regime_fa || REGIME_LABELS[payload.market_regime] || "";
      if (regimeFa) {
        regimePill.hidden = false;
        regimePill.textContent = "پاد رژیم: " + regimeFa;
      } else {
        regimePill.hidden = true;
        regimePill.textContent = "";
      }
    }
    if (metaPill) {
      var metaVersion = payload.meta_model_version || "";
      if (metaVersion) {
        var isMetaV2 = metaVersion === "central_meta_v2";
        metaPill.hidden = false;
        metaPill.className = "pod-pill " + (isMetaV2 ? "pod-pill-meta-v2" : "pod-pill-muted");
        metaPill.textContent = "نسخه متا: " + metaVersion;
      } else {
        metaPill.hidden = true;
        metaPill.textContent = "";
      }
    }
  }

  function renderUnavailable(payload) {
    var reason = payload && payload.reason_fa
      ? payload.reason_fa
      : "دادهٔ زندهٔ اتاق فرمان پادها در دسترس نیست.";
    var podDir = payload && payload.pod_dir ? String(payload.pod_dir) : "";
    var html = '<section class="pod-unavailable">';
    html += "<h2>اتاق فرمان پادها در دسترس نیست</h2>";
    html += "<p>" + esc(reason) + "</p>";
    if (podDir) {
      html += '<p>مسیر داده: <span dir="ltr">' + esc(podDir) + "</span></p>";
    }
    html += '<a href="' + esc(BACK_URL) + '" id="pod-unavailable-back">بازگشت به تب ۴ حباب ↗</a>';
    html += "</section>";
    return html;
  }

  function renderMarketStrip(payload) {
    var market = payload.market_snapshot || {};
    var bubble = toman(market.bubble_toman) + " / " + faSigned(market.bubble_bps, 1, "bps");
    var cells = [
      ["آبشده فردایی", toman(market.abshodeh_toman)],
      ["پریتی", toman(market.parity_toman)],
      ["حباب فعلی (تومان / bps)", bubble],
      ["دلار هرات", toman(market.herat_toman)],
      ["اونس جهانی (XAUUSD)", faNumber(market.xauusd, 1) + " دلار"]
    ];
    var html = '<section class="pod-market-strip">';
    for (var i = 0; i < cells.length; i += 1) {
      html += '<div class="pod-market-cell">';
      html += '<div class="pod-market-label">' + esc(cells[i][0]) + "</div>";
      html += '<div class="pod-market-value">' + esc(cells[i][1]) + "</div>";
      html += "</div>";
    }
    html += "</section>";
    return html;
  }

  function renderAlert(payload, block) {
    block = block || {};
    var stateKey = block.conflict_state || "NEUTRAL_RANGE";
    var isDivergence = block.conflict_is_divergence === true || stateKey.indexOf("DIVERGENCE") === 0;
    var title = isDivergence
      ? "هشدار حلقه واگرایی (جنگ حباب و دلار)"
      : (stateKey.indexOf("ALIGNED") === 0 ? "هم‌سویی کامل" : "رنج خنثی بدون فشار ساختاری");
    var label = block.conflict_label_fa || stateKey;
    var html = '<section class="pod-alert ' + (isDivergence ? "is-warning" : "is-calm") + '">';
    html += '<div class="pod-alert-head">';
    html += '<span class="pod-alert-title">' + esc(title) + "</span>";
    html += '<span class="pod-pill pod-pill-muted">' + esc(label) + "</span>";
    html += '<span class="pod-alert-state">' + esc(stateKey) + "</span>";
    if (isNumber(block.divergence_gap_toman)) {
      html += '<span class="pod-pill pod-pill-muted">شکاف واگرایی: ' + esc(toman(block.divergence_gap_toman)) + "</span>";
    }
    html += "</div>";
    if (payload.headline_fa) {
      html += '<p class="pod-alert-body">' + esc(payload.headline_fa) + "</p>";
    }
    if (payload.conflict_diagnosis_fa) {
      html += '<p class="pod-alert-body">' + esc(payload.conflict_diagnosis_fa) + "</p>";
    }
    html += "</section>";
    return html;
  }

  function renderBullets(bullets) {
    if (!bullets || !bullets.length) { return ""; }
    var html = '<ul class="pod-bullets">';
    for (var i = 0; i < bullets.length; i += 1) {
      html += "<li>" + esc(bullets[i]) + "</li>";
    }
    html += "</ul>";
    return html;
  }

  function renderPodCard(pod, horizon) {
    var horizons = pod.horizons || {};
    var signal = horizons[horizon] || null;
    if (!signal) {
      var keys = Object.keys(horizons);
      signal = keys.length ? horizons[keys[0]] : null;
    }
    var reserved = pod.reserved === true;
    var status = pod.status || "UNKNOWN";
    var statusClass = STATUS_CLASS[status] || STATUS_CLASS.UNKNOWN;
    var html = '<article class="pod-card pod-pod-card' + (reserved ? " is-reserved" : "") + '"';
    html += ' data-pod-name="' + esc(pod.pod_name) + '">';
    html += '<div class="pod-pod-head"><div>';
    html += '<div class="pod-pod-title">' + esc(pod.title_fa || pod.pod_name) + "</div>";
    var roleText = pod.role_fa || "";
    if (pod.label_fa && pod.label_fa !== pod.title_fa) {
      roleText = pod.label_fa + (roleText ? " · " + roleText : "");
    }
    html += '<div class="pod-pod-role">' + esc(roleText) + "</div>";

    html += "</div>";
    html += '<span class="pod-status ' + statusClass + '">' + esc(pod.status_fa || status) + "</span>";
    html += "</div>";
    if (reserved) {
      html += '<span class="pod-reserved-badge">رزرو فاز ۴</span>';
    }
    var badges = "";
    var learnedWeight = Number(pod.learned_weight);
    if (isNumber(pod.learned_weight) && learnedWeight > 0) {
      badges += '<span class="pod-weight-pill">وزن متا: ' + faNumber(learnedWeight * 100, 1) + "٪</span>";
    }
    if (pod.group_fa) {
      badges += '<span class="pod-group-pill">' + esc(pod.group_fa) + "</span>";
    }
    var microPatterns = pod.active_micro_patterns;
    if (microPatterns && microPatterns.length) {
      for (var m = 0; m < microPatterns.length && m < 3; m += 1) {
        badges += '<span class="pod-micro-pill">' + esc(microPatterns[m]) + "</span>";
      }
    }
    if (badges) {
      html += '<div class="pod-card-badges">' + badges + "</div>";
    }
    if (signal) {
      var direction = signal.direction || "FLAT";
      html += '<div class="pod-dir-row">';
      html += '<span class="pod-dir ' + directionClass(direction) + '">';
      html += directionArrow(direction) + " " + esc(directionLabel(direction)) + "</span>";
      html += '<span class="pod-move">' + esc(faSigned(signal.pred_bps, 1, "bps"));
      html += " · " + esc(toman(signal.pred_toman)) + "</span>";
      html += "</div>";
      var confidence = isNumber(signal.confidence)
        ? Math.max(0, Math.min(100, Math.round(Number(signal.confidence) * 100)))
        : 0;
      html += "<div>";
      html += '<div class="pod-bar"><span style="width:' + confidence + '%"></span></div>';
      html += '<div class="pod-bar-note"><span>اطمینان</span><span>';
      html += faNumber(confidence, 0) + "٪</span></div></div>";
      html += '<div class="pod-move">تازگی داده: ' + esc(pod.freshness_fa || MISSING);
      if (isNumber(signal.freshness_sec)) {
        html += " (" + faNumber(signal.freshness_sec, 0) + " ثانیه)";
      }
      html += "</div>";
      html += renderBullets(signal.evidence_bullets);
    } else if (pod.evidence_bullets && pod.evidence_bullets.length) {
      html += renderBullets(pod.evidence_bullets);
    } else {
      html += '<div class="pod-empty">سیگنالی برای این پاد در تیک جاری ثبت نشده است.</div>';
    }
    html += "</article>";
    return html;
  }

  function podGridTitle(count) {
    if (count >= 9) {
      return "پادهای تخصصی (۸ پاد فعال + ۱ پاد رزرو فاز ۴)";
    }
    return "پادهای تخصصی (۵ پاد فعال + ۱ پاد رزرو فاز ۴)";
  }

  function renderPods(payload, horizon) {
    var pods = payload.pods || [];
    var html = '<h2 class="pod-section-title">' + esc(podGridTitle(pods.length)) + "</h2>";
    html += '<div class="pod-pod-grid">';
    for (var i = 0; i < pods.length; i += 1) {
      html += renderPodCard(pods[i], horizon);
    }
    html += "</div>";
    return html;
  }

  function renderHorizonTabs(payload, horizon) {
    var horizons = payload.horizons || {};
    var order = payload.horizon_order || [];
    var keys = order.length ? order : Object.keys(horizons);
    var html = '<div class="pod-horizon-tabs" id="pod-horizon-tabs">';
    for (var i = 0; i < keys.length; i += 1) {
      var key = keys[i];
      if (!horizons[key]) { continue; }
      html += '<button type="button" class="pod-tab';
      html += (key === horizon ? " is-active" : "") + '"';
      html += ' data-horizon="' + esc(key) + '">';
      html += esc(HORIZON_LABELS[key] || key) + "</button>";
    }
    html += "</div>";
    return html;
  }

  function renderRangeBar(scenario) {
    var p10 = Number(scenario.p10_price_toman);
    var p90 = Number(scenario.p90_price_toman);
    var target = Number(scenario.target_price_toman);
    if (!isFinite(p10) || !isFinite(p90) || !isFinite(target) || p90 <= p10) {
      return '<div class="pod-empty">باند P10–P90 برای این سناریو ثبت نشده است.</div>';
    }
    var position = Math.max(0, Math.min(100, ((target - p10) / (p90 - p10)) * 100));
    var html = '<div class="pod-range">';
    html += '<div class="pod-range-track"></div>';
    html += '<div class="pod-range-marker is-target" style="left:' + position.toFixed(1) + '%"></div>';
    html += "</div>";
    html += '<div class="pod-range-labels"><span>P10: ' + esc(toman(p10)) + "</span>";
    html += "<span>P90: " + esc(toman(p90)) + "</span></div>";
    return html;
  }

  function renderScenarioCard(scenario) {
    var role = scenario.role || "main";
    var probability = isNumber(scenario.probability)
      ? Math.max(0, Math.min(100, Math.round(Number(scenario.probability) * 100)))
      : 0;
    var html = '<article class="pod-card pod-scenario" data-scenario-role="' + esc(role) + '">';
    html += '<div class="pod-scenario-head">';
    html += '<span class="pod-role pod-role-' + esc(role) + '">';
    html += esc(ROLE_LABELS[role] || scenario.role_label_fa || role) + "</span>";
    html += '<span class="pod-dir ' + directionClass(scenario.direction) + '">';
    html += directionArrow(scenario.direction) + " ";
    html += esc(directionLabel(scenario.direction)) + "</span>";
    html += "</div>";
    html += '<div class="pod-scenario-title">' + esc(scenario.title_fa || MISSING) + "</div>";
    html += '<div class="pod-prob-row"><span>احتمال وقوع</span>';
    html += '<span class="pod-prob-value">' + esc(faPct(scenario.probability, 1)) + "</span></div>";
    html += '<div class="pod-bar"><span style="width:' + probability + '%"></span></div>';
    html += '<div class="pod-target">' + esc(toman(scenario.target_price_toman)) + "</div>";
    html += '<div class="pod-delta">دلتا: ' + esc(faSigned(scenario.expected_move_toman, 0, "تومان"));
    html += " · " + esc(faSigned(scenario.expected_move_bps, 1, "bps")) + "</div>";
    html += renderRangeBar(scenario);
    html += '<dl class="pod-kv">';
    html += "<dt>شرط فعال‌سازی</dt><dd>" + esc(scenario.trigger_fa || MISSING) + "</dd>";
    html += "<dt>حد ابطال</dt><dd>" + esc(scenario.invalidation_fa || MISSING) + "</dd>";
    html += "<dt>تحلیل و سناریو</dt><dd>" + esc(scenario.rationale_fa || MISSING) + "</dd>";
    html += "<dt>پیشنهاد معامله‌گر</dt><dd>" + esc(scenario.trader_action_fa || MISSING) + "</dd>";
    html += "</dl>";
    html += '<div class="pod-trap">هشدار تله بازار: ' + esc(scenario.trap_warning_fa || "-") + "</div>";
    html += "</article>";
    return html;
  }

  function renderScenarioSection(payload, horizons, horizon) {
    var block = horizons[horizon] || {};
    var meta = [];
    if (block.target_jalali) { meta.push("هدف افق: " + block.target_jalali); }
    if (block.conflict_label_fa) { meta.push("وضعیت تعارض: " + block.conflict_label_fa); }
    if (isNumber(block.divergence_gap_toman)) {
      meta.push("شکاف واگرایی: " + toman(block.divergence_gap_toman));
    }
    if (block.consensus_direction_fa) {
      meta.push("اجماع جهت: " + block.consensus_direction_fa);
    }
    var html = '<h2 class="pod-section-title">سناریوهای مرکزی آبشده فردایی</h2>';
    html += renderHorizonTabs(payload, horizon);
    html += '<div class="pod-horizon-meta">' + esc(meta.join(" · ")) + "</div>";
    var scenarios = block.scenarios || [];
    if (!scenarios.length) {
      html += '<div class="pod-card pod-empty">برای این افق سناریوی ثبت‌شده‌ای وجود ندارد.</div>';
    } else {
      html += '<div class="pod-scenario-grid">';
      for (var i = 0; i < scenarios.length; i += 1) {
        html += renderScenarioCard(scenarios[i]);
      }
      html += "</div>";
    }
    if (block.trader_note_fa) {
      html += '<p class="pod-horizon-meta">یادداشت معامله‌گر: ' + esc(block.trader_note_fa) + "</p>";
    }
    return html;
  }

  function pctValue(value, digits) {
    var number = Number(value);
    if (!isFinite(number)) { return MISSING; }
    return faNumber(number, typeof digits === "number" ? digits : 1) + "٪";
  }

  function renderMetricGrid(items) {
    var html = '<div class="pod-metric-grid">';
    for (var i = 0; i < items.length; i += 1) {
      html += '<div class="pod-metric">';
      html += '<div class="pod-metric-label">' + esc(items[i][0]) + "</div>";
      html += '<div class="pod-metric-value">' + esc(items[i][1]) + "</div>";
      html += "</div>";
    }
    html += "</div>";
    return html;
  }

  function podLabel(name) {
    return POD_LABELS[name] || name || MISSING;
  }

  function modelLabel(name) {
    return MODEL_LABELS[name] || name || MISSING;
  }

  function deltaCell(value, digits) {
    if (!isNumber(value)) { return '<span class="pod-hit-none">—</span>'; }
    var number = Number(value);
    var cls = number > 0 ? "pod-delta-good" : (number < 0 ? "pod-delta-bad" : "");
    return '<span class="' + cls + '">' + esc(faSigned(number, typeof digits === "number" ? digits : 2, "")) + "</span>";
  }

  function renderV2VsV1(block) {
    if (!block || (!block.pod_v2_meta_router && !block.pod_v1_baseline && !block.joint_v2_meta)) {
      return "";
    }
    var rows = ["pod_v2_meta_router", "pod_v1_baseline", "joint_v2_meta"];
    var html = '<div class="pod-v2-block">';
    html += "<h3>مقایسه V2 در برابر V1 و Joint V2 Meta</h3>";
    html += '<div class="pod-table-wrap"><table class="pod-table"><thead><tr>';
    html += "<th>مدل</th><th>MAE bps</th><th>Skill %</th><th>Brier</th>";
    html += "<th>Main Hit %</th><th>DirAcc %</th>";
    html += "</tr></thead><tbody>";
    for (var i = 0; i < rows.length; i += 1) {
      var row = block[rows[i]];
      if (!row) { continue; }
      var scenario = row.scenario || {};
      html += "<tr><td>" + esc(modelLabel(rows[i])) + "</td>";
      html += '<td class="is-num">' + faNumber(row.mae_bps, 2) + "</td>";
      html += '<td class="is-num">' + pctValue(row.skill_vs_zero_pct, 1) + "</td>";
      html += '<td class="is-num">' + faNumber(scenario.mean_scenario_brier, 3) + "</td>";
      html += '<td class="is-num">' + faPct(scenario.main_hit_rate, 1) + "</td>";
      html += '<td class="is-num">' + faPct(row.direction_accuracy, 1) + "</td></tr>";
    }
    html += "</tbody></table></div>";
    var delta = block.delta || {};
    var deltaParts = [];
    if (isNumber(delta.mae_bps_improvement_vs_v1)) {
      deltaParts.push("بهبود MAE نسبت به V1: " + faSigned(delta.mae_bps_improvement_vs_v1, 2, "bps"));
    }
    if (isNumber(delta.brier_improvement_vs_v1)) {
      deltaParts.push("بهبود Brier: " + faSigned(delta.brier_improvement_vs_v1, 4, ""));
    }
    if (isNumber(delta.main_hit_rate_improvement_vs_v1)) {
      deltaParts.push("بهبود برخورد اصلی: " + faPct(delta.main_hit_rate_improvement_vs_v1, 1));
    }
    if (isNumber(delta.band_coverage_improvement_vs_v1)) {
      deltaParts.push("بهبود پوشش باند: " + faPct(delta.band_coverage_improvement_vs_v1, 1));
    }
    if (deltaParts.length) {
      html += '<p class="pod-v2-delta">' + esc(deltaParts.join(" · ")) + "</p>";
    }
    html += "</div>";
    return html;
  }

  function renderPerRegime(block) {
    if (!block) { return ""; }
    var keys = Object.keys(block);
    if (!keys.length) { return ""; }
    var html = '<div class="pod-v2-block">';
    html += "<h3>عملکرد به تفکیک رژیم بازار</h3>";
    html += '<div class="pod-table-wrap"><table class="pod-table"><thead><tr>';
    html += "<th>رژیم بازار</th><th>تعداد</th><th>Main Hit</th><th>Top-2 Hit</th>";
    html += "<th>MAE (تومان)</th><th>Skill %</th><th>DirAcc</th>";
    html += "</tr></thead><tbody>";
    for (var i = 0; i < keys.length; i += 1) {
      var entry = block[keys[i]] || {};
      var scenario = entry.scenario || {};
      var label = entry.label_fa || REGIME_LABELS[entry.regime_code] || keys[i];
      html += "<tr><td>" + esc(label) + "</td>";
      html += '<td class="is-num">' + faNumber(scenario.n, 0) + "</td>";
      html += '<td class="is-num">' + faPct(scenario.main_hit_rate, 1) + "</td>";
      html += '<td class="is-num">' + faPct(scenario.top2_hit_rate, 1) + "</td>";
      html += '<td class="is-num">' + faNumber(scenario.anchor_mae_toman, 0) + "</td>";
      html += '<td class="is-num">' + pctValue(scenario.anchor_skill_pct, 1) + "</td>";
      html += '<td class="is-num">' + faPct(scenario.direction_accuracy, 1) + "</td></tr>";
    }
    html += "</tbody></table></div></div>";
    return html;
  }

  function renderPodAblations(block) {
    if (!block) { return ""; }
    var keys = Object.keys(block);
    if (!keys.length) { return ""; }
    var html = '<div class="pod-v2-block">';
    html += "<h3>ابلیشن تک‌پاد و حذف‌تک‌پاد</h3>";
    html += '<p class="pod-v2-note">ΔMAE مثبت یعنی حذف آن پاد خطای روتر متا را بیشتر می‌کند.</p>';
    html += '<div class="pod-table-wrap"><table class="pod-table"><thead><tr>';
    html += "<th>پاد</th><th>تعداد</th><th>MAE تک‌پاد</th><th>MAE حذف‌تک‌پاد</th>";
    html += "<th>ΔMAE</th><th>DirAcc</th>";
    html += "</tr></thead><tbody>";
    for (var i = 0; i < keys.length; i += 1) {
      var entry = block[keys[i]] || {};
      var single = entry.single_pod || {};
      var loo = entry.leave_one_out || {};
      html += "<tr><td>" + esc(podLabel(keys[i])) + "</td>";
      html += '<td class="is-num">' + faNumber(single.n, 0) + "</td>";
      html += '<td class="is-num">' + faNumber(single.mae_bps, 2) + "</td>";
      html += '<td class="is-num">' + faNumber(loo.mae_bps, 2) + "</td>";
      html += '<td class="is-num">' + deltaCell(entry.loo_delta_mae_bps, 2) + "</td>";
      html += '<td class="is-num">' + faPct(loo.direction_accuracy, 1) + "</td></tr>";
    }
    html += "</tbody></table></div></div>";
    return html;
  }

  function renderLearnedWeights(summary) {
    if (!summary) { return ""; }
    var weights = summary.global_weights || {};
    var podOrder = summary.pod_order || [];
    var keys = podOrder.length ? podOrder : Object.keys(weights);
    var rows = [];
    for (var i = 0; i < keys.length; i += 1) {
      var value = Number(weights[keys[i]]);
      if (!isFinite(value)) { continue; }
      rows.push([keys[i], value]);
    }
    if (!rows.length) { return ""; }
    rows.sort(function (left, right) { return right[1] - left[1]; });
    var html = '<div class="pod-v2-block">';
    html += "<h3>وزن‌های یادگرفته‌شده روتر متا</h3>";
    html += '<div class="pod-table-wrap"><table class="pod-table"><thead><tr>';
    html += "<th>پاد</th><th>وزن متا</th><th>سهم</th>";
    html += "</tr></thead><tbody>";
    for (var j = 0; j < rows.length; j += 1) {
      html += "<tr><td>" + esc(podLabel(rows[j][0])) + "</td>";
      html += '<td class="is-num">' + faNumber(rows[j][1], 4) + "</td>";
      html += '<td class="is-num">' + faPct(rows[j][1], 1) + "</td></tr>";
    }
    html += "</tbody></table></div></div>";
    return html;
  }

  function renderReplayPanel(replay) {
    var html = '<div class="pod-panel">';
    html += "<h2>۱۰ روز گذشته (آفلاین بدون نشت)</h2>";
    if (!replay || replay.available !== true) {
      html += '<p class="pod-panel-sub">رپلی ۱۰ روزهٔ آفلاین در دسترس نیست.</p>';
      html += '<div class="pod-empty">';
      html += esc((replay && replay.reason_fa) || "گزارش رپلی تولید نشده است.");
      html += "</div></div>";
      return html;
    }
    var overall = replay.overall || {};
    var horizons = replay.horizons || [];
    html += '<p class="pod-panel-sub">';
    html += faNumber(replay.n_rows, 0) + " پیش‌بینی روی " + faNumber(horizons.length, 0) + " افق";
    html += " · تولید " + esc(replay.generated_jalali || MISSING);
    html += "</p>";
    html += renderMetricGrid([
      ["برخورد اصلی", faPct(overall.main_hit_rate, 1)],
      ["برخورد دو-اول", faPct(overall.top2_hit_rate, 1)],
      ["پوشش باند", faPct(overall.main_band_coverage, 1)],
      ["میانگین Brier", faNumber(overall.mean_scenario_brier, 3)],
      ["MAE لنگر (تومان)", faNumber(overall.anchor_mae_toman, 0)],
      ["مهارت لنگر", pctValue(overall.anchor_skill_pct, 1)],
      ["دقت جهت", faPct(overall.direction_accuracy, 1)]
    ]);
    var conflict = replay.by_conflict_state || {};
    var groups = ["ALIGNED", "DIVERGENCE", "NEUTRAL"];
    html += '<div class="pod-table-wrap"><table class="pod-table"><thead><tr>';
    html += "<th>وضعیت</th><th>تعداد</th><th>MAE لنگر</th><th>مهارت</th>";
    html += "<th>دقت جهت</th><th>دو-اول</th>";
    html += "</tr></thead><tbody>";
    for (var i = 0; i < groups.length; i += 1) {
      var group = groups[i];
      var block = conflict[group] || {};
      html += "<tr><td>" + esc(CONFLICT_GROUP_LABELS[group] || group) + "</td>";
      html += '<td class="is-num">' + faNumber(block.n, 0) + "</td>";
      html += '<td class="is-num">' + faNumber(block.anchor_mae_toman, 0) + "</td>";
      html += '<td class="is-num">' + pctValue(block.anchor_skill_pct, 1) + "</td>";
      html += '<td class="is-num">' + faPct(block.direction_accuracy, 1) + "</td>";
      html += '<td class="is-num">' + faPct(block.top2_hit_rate, 1) + "</td></tr>";
    }
    html += "</tbody></table></div>";
    var byHorizon = replay.by_horizon || {};
    var keys = Object.keys(byHorizon);
    if (keys.length) {
      html += '<div class="pod-table-wrap" style="margin-top:10px"><table class="pod-table"><thead><tr>';
      html += "<th>افق</th><th>تعداد</th><th>اصلی</th><th>دو-اول</th><th>MAE</th><th>مهارت</th>";
      html += "</tr></thead><tbody>";
      for (var j = 0; j < keys.length; j += 1) {
        var horizon = keys[j];
        var stats = byHorizon[horizon] || {};
        html += "<tr><td>" + esc(HORIZON_LABELS[horizon] || horizon) + "</td>";
        html += '<td class="is-num">' + faNumber(stats.n, 0) + "</td>";
        html += '<td class="is-num">' + faPct(stats.main_hit_rate, 1) + "</td>";
        html += '<td class="is-num">' + faPct(stats.top2_hit_rate, 1) + "</td>";
        html += '<td class="is-num">' + faNumber(stats.anchor_mae_toman, 0) + "</td>";
        html += '<td class="is-num">' + pctValue(stats.anchor_skill_pct, 1) + "</td></tr>";
      }
      html += "</tbody></table></div>";
    }
    html += renderV2VsV1(replay.v2_vs_v1);
    html += renderPerRegime(replay.per_regime);
    html += renderPodAblations(replay.pod_ablations);
    html += renderLearnedWeights(replay.learned_weights_summary);
    html += "</div>";
    return html;
  }

  function renderLedgerPanel(ledger) {
    var html = '<div class="pod-panel">';
    html += "<h2>عملکرد زنده دفترچه سناریوها (Scenario Ledger)</h2>";
    if (!ledger || ledger.available !== true) {
      html += '<p class="pod-panel-sub">دفترچهٔ سناریوهای زنده در دسترس نیست.</p>';
      html += '<div class="pod-empty">';
      html += esc((ledger && ledger.reason_fa) || "دفترچهٔ سناریوها خوانده نشد.");
      html += "</div></div>";
      return html;
    }
    html += '<p class="pod-panel-sub">';
    html += "تسویه‌شده: " + faNumber(ledger.settled_rows, 0) + " از ";
    html += faNumber(ledger.total_rows, 0) + " ردیف";
    html += " · پنجره " + faNumber(ledger.lookback_hours, 0) + " ساعته";
    html += "</p>";
    var groups = ledger.aligned_vs_divergence || {};
    var aligned = groups.ALIGNED || {};
    var divergence = groups.DIVERGENCE || {};
    html += renderMetricGrid([
      ["برخورد اصلی", faPct(ledger.main_hit_rate, 1)],
      ["برخورد دو-اول", faPct(ledger.top2_hit_rate, 1)],
      ["پوشش باند", faPct(ledger.band_coverage, 1)],
      ["میانگین Brier", faNumber(ledger.mean_brier, 3)],
      ["MAE لنگر (تومان)", faNumber(ledger.anchor_mae_toman, 0)],
      ["مهارت لنگر", pctValue(ledger.anchor_skill_pct, 1)],
      ["دقت جهت", faPct(ledger.direction_accuracy, 1)],
      ["MAE هم‌سو / واگرایی", faNumber(aligned.anchor_mae_toman, 0) + " / " + faNumber(divergence.anchor_mae_toman, 0)]
    ]);
    var rows = ledger.recent_history || [];
    html += '<div class="pod-table-wrap"><table class="pod-table" id="pod-history-table"><thead><tr>';
    html += "<th>زمان (تهران)</th><th>افق</th><th>تعارض</th><th>هدف اصلی</th><th>واقعی</th>";
    html += "<th>اصلی</th><th>دو-اول</th><th>باند</th>";
    html += "</tr></thead><tbody>";
    if (!rows.length) {
      html += '<tr><td colspan="8" class="pod-empty">هنوز پیش‌بینی تسویه‌شده‌ای ثبت نشده است.</td></tr>';
    }
    for (var i = 0; i < rows.length; i += 1) {
      var row = rows[i];
      html += "<tr>";
      html += "<td>" + esc(row.tick_jalali || MISSING) + "</td>";
      html += "<td>" + esc(HORIZON_LABELS[row.horizon] || row.horizon || MISSING) + "</td>";
      html += "<td>" + esc(row.conflict_label_fa || row.conflict_state || MISSING) + "</td>";
      html += '<td class="is-num">' + faNumber(row.main_target_toman, 0) + "</td>";
      html += '<td class="is-num">' + faNumber(row.actual_abshodeh_toman, 0) + "</td>";
      html += "<td>" + hitBadge(row.main_hit) + "</td>";
      html += "<td>" + hitBadge(row.top2_hit) + "</td>";
      html += "<td>" + hitBadge(row.in_main_band) + "</td>";
      html += "</tr>";
    }
    html += "</tbody></table></div>";
    html += "</div>";
    return html;
  }

  function renderNewsOutcomeBadge(imp) {
    if (!imp) { return '<span class="pod-hit-none">—</span>'; }
    var out = String(imp.outcome || "PENDING");
    var bps = isNumber(imp.return_bps) ? (" " + faSigned(imp.return_bps, 1, "bps")) : "";
    if (out === "INCREASE") { return '<span class="pod-hit-yes">افزایش' + esc(bps) + "</span>"; }
    if (out === "DECREASE") { return '<span class="pod-hit-no">کاهش' + esc(bps) + "</span>"; }
    if (out === "NO_EFFECT") { return '<span class="pod-hit-none">بی‌اثر' + esc(bps) + "</span>"; }
    return '<span class="pod-hit-none">در انتظار</span>';
  }

  function filterNewsItems(feed) {
    var flt = state.newsFilter || { relevance: "NON_NOISE", domain: "ALL", telegramOnly: false };
    var out = [];
    for (var i = 0; i < feed.length; i += 1) {
      var item = feed[i];
      var rel = String(item.relevance || "LOW").toUpperCase();
      if (flt.relevance === "NON_NOISE") {
        if (rel === "NOISE") { continue; }
      } else if (flt.relevance && flt.relevance !== "ALL") {
        if (rel !== flt.relevance) { continue; }
      }
      if (flt.domain && flt.domain !== "ALL" && String(item.domain || "") !== flt.domain) {
        continue;
      }
      if (flt.telegramOnly && !item.telegram_sent) {
        continue;
      }
      out.push(item);
    }
    return out;
  }

  function renderNewsFeedSection(news) {
    var feed = news && news.recent_feed ? news.recent_feed : [];
    var flt = state.newsFilter || { relevance: "NON_NOISE", domain: "ALL", telegramOnly: false };
    var filtered = filterNewsItems(feed);

    var relPills = [
      ["NON_NOISE", "همه معتبر"],
      ["HIGH", "🔴 مهم (HIGH)"],
      ["MEDIUM", "🟡 متوسط (MEDIUM)"],
      ["LOW", "🔵 کم‌اثر (LOW)"],
      ["NOISE", "⚪ نویز (NOISE)"]
    ];
    var domPills = [
      ["ALL", "همه"],
      ["GLOBAL", "🌍 جهانی"],
      ["IRAN", "🇮🇷 ایران"]
    ];

    var html = '<div class="pod-news-toolbar" id="pod-news-filter-bar">';
    for (var r = 0; r < relPills.length; r += 1) {
      var rKey = relPills[r][0];
      html += '<button type="button" class="pod-news-pill' + (flt.relevance === rKey ? " is-active" : "") + '" data-news-rel="' + esc(rKey) + '">' + esc(relPills[r][1]) + "</button>";
    }
    html += '<span class="pod-news-sep"></span>';
    for (var d = 0; d < domPills.length; d += 1) {
      var dKey = domPills[d][0];
      html += '<button type="button" class="pod-news-pill' + (flt.domain === dKey ? " is-active" : "") + '" data-news-dom="' + esc(dKey) + '">' + esc(domPills[d][1]) + "</button>";
    }
    html += '<span class="pod-news-sep"></span>';
    html += '<button type="button" class="pod-news-pill' + (flt.telegramOnly ? " is-active" : "") + '" data-news-tg="1">📨 فقط ارسال‌شده به تلگرام</button>';
    html += '<span class="pod-panel-sub" style="margin:0;margin-inline-start:auto">نمایش ' + faNumber(filtered.length, 0) + " از " + faNumber(feed.length, 0) + " خبر یکتا</span>";
    html += "</div>";

    html += '<div class="pod-table-wrap"><table class="pod-table"><thead><tr>';
    html += "<th>حوزه / سطح</th><th>عنوان و تحلیل Gemini 4</th><th>جهت پیش‌بینی</th><th>شدت / ریسک</th><th>اثر ۳۰دقیقه</th><th>اثر ۶۰دقیقه</th>";
    html += "</tr></thead><tbody>";
    if (!filtered.length) {
      html += '<tr><td colspan="6" class="pod-empty">خبری با فیلتر انتخاب‌شده یافت نشد.</td></tr>';
    }
    var relClass = { HIGH: "pod-rel-high", MEDIUM: "pod-rel-medium", LOW: "pod-rel-low", NOISE: "pod-rel-noise" };
    for (var f = 0; f < filtered.length; f += 1) {
      var item = filtered[f];
      var predDir = item.domain === "GLOBAL" ? item.xau_direction : item.abshodeh_direction;
      var rel = String(item.relevance || "LOW").toUpperCase();
      var mergedDups = Number(item.merged_duplicates || 0);
      var srcList = item.sources || [];
      var novelty = String(item.novelty || "NEW_CATALYST").toUpperCase();
      var badges = '<span class="pod-rel-badge ' + (relClass[rel] || "pod-rel-low") + '">' + esc(rel) + "</span>";
      if (novelty === "MATERIAL_UPDATE") {
        badges += '<span class="pod-dup-badge">🔄 تحول جدید</span>';
      } else if (novelty === "NEW_CATALYST") {
        badges += '<span class="pod-dup-badge">تازه</span>';
      }
      if (item.telegram_sent) {
        badges += '<span class="pod-tg-badge">📨 تلگرام</span>';
      }
      var escLvl = String(item.escalation_level || "").toUpperCase();
      if (escLvl === "REGIME_SHIFT") {
        badges += '<span class="pod-shift-badge">⚡ تغییر سطح</span>';
      } else if (escLvl === "DE_ESCALATION_SHIFT") {
        badges += '<span class="pod-shift-badge">🕊 تغییر کاهشی</span>';
      }
      var mcStatus = String(item.market_confirm_status || "");
      if (mcStatus === "CONFIRMED_BY_MARKET") {
        var mcBps = isNumber(item.market_confirm_bps) ? (" (" + faSigned(item.market_confirm_bps, 1, "bps") + ")") : "";
        badges += '<span class="pod-conf-badge">🔥 تأیید بازار' + esc(mcBps) + "</span>";
      } else if (mcStatus === "PENDING_CONFIRM") {
        badges += '<span class="pod-wait-badge">⏳ انتظار تأیید قیمت</span>';
      } else if (mcStatus === "SUPPRESSED_NO_REACTION") {
        badges += '<span class="pod-dup-badge">🔕 بی‌واکنش در بازار</span>';
      }
      if (mergedDups > 0) {
        badges += '<span class="pod-dup-badge">+' + faNumber(mergedDups, 0) + " تکراری ادغام‌شده</span>";
      } else if (srcList.length > 1) {
        badges += '<span class="pod-dup-badge">' + faNumber(srcList.length, 0) + " منبع</span>";
      }

      var themeNote = item.event_theme_fa ? ("<br><span style=\"font-size:10px;color:#94a3b8\">" + esc(item.event_theme_fa) + "</span>") : "";
      html += "<tr>";
      html += "<td>" + esc(item.domain === "GLOBAL" ? "جهانی" : "ایران") + '<br><span style="font-size:10px;color:var(--pod-muted)">' + esc(item.category || "") + "</span>" + themeNote + "</td>";
      html += '<td style="white-space:normal;min-width:260px;max-width:460px"><div style="margin-bottom:3px">' + badges + '</div><div style="font-weight:600">' + esc(item.title || "") + '</div><div style="font-size:11px;color:var(--pod-muted)">' + esc(item.summary_fa || "") + "</div></td>";
      html += "<td>" + esc(predDir || "NEUTRAL") + (item.bazaar_status_note_fa ? ('<br><span style="font-size:10px;color:#fbbf24">' + esc(item.bazaar_status_note_fa) + "</span>") : "") + "</td>";
      html += '<td class="is-num">' + faPct(item.impact_magnitude || 0, 0) + " / " + faPct(item.volatility_risk || 0, 0) + "</td>";
      html += "<td>" + renderNewsOutcomeBadge(item.impact_30m) + "</td>";
      html += "<td>" + renderNewsOutcomeBadge(item.impact_60m) + "</td>";
      html += "</tr>";
    }
    html += "</tbody></table></div>";
    return html;
  }

  function renderNewsIntelPanel(news) {
    if (!news || news.available !== true) { return ""; }
    var counts = news.counts || {};
    var budget = news.budget || {};
    var gPod = news.global_macro_news_pod || {};
    var iPod = news.iran_news_pod || {};
    var html = '<h2 class="pod-section-title">رادار اخبار زنده و کارنامه اثرگذاری بازار (Gemini 4 Hydrogen)</h2>';
    html += '<section class="pod-panel" id="pod-news-intel-panel">';
    html += '<p class="pod-panel-sub">پایش پیوسته کانال‌های تلگرام و منابع خبری معتبر + ضدتکرار سه‌لایه + ثبت تاریخی اثر افزایش/کاهش/بی‌اثری روی طلا و دلار</p>';
    var uniqueLabel = counts.high_unique !== undefined
      ? (faNumber(counts.high_unique || 0, 0) + " / " + faNumber(counts.medium_unique || 0, 0) + " / " + faNumber(counts.low_unique || 0, 0))
      : faNumber(counts.analysis_total || 0, 0);
    html += renderMetricGrid([
      ["کل خبر خام / مرتبط", faNumber(counts.raw_total || 0, 0) + " / " + faNumber(counts.raw_kept || 0, 0)],
      ["اخبار یکتا (مهم / متوسط / کم)", uniqueLabel],
      ["تکراری حذف/ادغام‌شده", faNumber(counts.duplicates_merged || 0, 0)],
      ["ارسال‌شده به تلگرام", faNumber(counts.telegram_sent_count || 0, 0)],
      ["مصرف API امروز", faNumber(budget.calls_today || 0, 0) + " / " + faNumber(budget.daily_cap || 45, 0)],
      ["ضریب شوک فعال", faNumber(news.combined_shock_multiplier || 1.0, 2) + "×"],
      ["بازار طلای تهران", iPod.bazaar_closure_alert ? "هشدار تعطیلی/محدودیت" : "عادی"],
      ["آخرین رصد (UTC)", news.last_run_utc || MISSING]
    ]);
    html += '<div class="pod-score-grid" style="margin-bottom:12px">';
    var pairs = [
      ["پاد اخبار جهانی و اونس (XAUUSD / ماکرو)", gPod],
      ["پاد اخبار ایران و بازار تهران (دلار / آبشده)", iPod]
    ];
    for (var k = 0; k < pairs.length; k += 1) {
      var pTitle = pairs[k][0];
      var pData = pairs[k][1] || {};
      html += '<div class="pod-metric" style="padding:10px 12px">';
      html += '<div style="font-weight:700;margin-bottom:4px">' + esc(pTitle) + "</div>";
      html += '<div class="pod-panel-sub" style="margin-bottom:4px">'
        + "وضعیت: " + esc(pData.status || MISSING)
        + " · ضریب شوک: " + faNumber(pData.shock_band_multiplier || 1.0, 2) + "×"
        + " · سوگیری: " + faSigned(pData.directional_bias || 0, 2)
        + " · اخبار فعال: " + faNumber(pData.active_headline_count || 0, 0)
        + "</div>";
      html += '<div style="font-size:12px">' + esc(pData.summary_fa || MISSING) + "</div>";
      html += "</div>";
    }
    html += "</div>";

    var xauStrat = news.xau_strategist || {};
    var xSnap = xauStrat.snapshot || {};
    var xDrv = xauStrat.macro_drivers || {};
    if (xauStrat && xauStrat.available === true) {
      var modeFa = xSnap.anchor_mode === "TOKENIZED_WEEKEND" ? "توکن طلای ۲۴/۷ (PAXG/XAUT)" : "اسپات اونس + داده‌های کلان";
      html += '<div class="pod-metric" id="pod-xau-neon-panel" style="padding:12px 14px;margin-bottom:12px;border-color:rgba(234,179,8,0.45)">';
      html += '<div style="display:flex;justify-content:space-between;flex-wrap:wrap;gap:6px;margin-bottom:6px">';
      html += '<span style="font-weight:700;color:#fde047">🥇 استراتژیست کلان و تکنیکال اونس (Gemini 4 Neon) · ' + esc(modeFa) + "</span>";
      html += '<span class="pod-panel-sub" style="margin:0">'
        + "مصرف امروز Neon: " + faNumber(xauStrat.calls_today || 0, 0) + "/" + faNumber(xauStrat.daily_cap || 36, 0)
        + " · آخرین تحلیل: " + esc(xauStrat.last_run_utc || MISSING) + "</span></div>";
      html += '<div class="pod-panel-sub" style="margin-bottom:6px">'
        + "اونس: $" + faNumber(xSnap.spot_xau_usd, 2)
        + " | PAXG/XAUT: $" + faNumber(xSnap.tokenized_gold_usd, 2)
        + " (گپ " + faSigned(xSnap.weekend_gap_bps, 1, "bps") + ")"
        + " | DXY: " + faNumber(xDrv.dxy, 2)
        + " | US10Y: " + faNumber(xDrv.us10y, 2) + "٪"
        + " | VIX: " + faNumber(xDrv.vix, 1)
        + " | COT Net: " + faSigned(xDrv.cot_mm_net_pct_oi, 1, "٪OI")
        + "</div>";
      html += '<div style="font-weight:600;margin-bottom:4px">' + esc(xSnap.headline_fa || MISSING) + "</div>";
      html += '<div style="font-size:12px;margin-bottom:6px">' + esc(xSnap.reasoning_fa || MISSING) + "</div>";
      html += '<div class="pod-panel-sub" style="margin:0">'
        + "احتمالات اونس: صعود " + faPct(xSnap.prob_up || 0, 0) + " · رنج " + faPct(xSnap.prob_range || 0, 0) + " · نزول " + faPct(xSnap.prob_down || 0, 0)
        + " | وضعیت: " + esc(xSnap.priced_in_verdict || MISSING)
        + " | حمایت: $" + faNumber(xSnap.key_support_usd, 1)
        + " / مقاومت: $" + faNumber(xSnap.key_resistance_usd, 1)
        + " / ابطال: $" + faNumber(xSnap.invalidation_usd, 1)
        + "</div>";
      var second = xauStrat.second_opinion || xSnap.second_opinion || null;
      if (second) {
        var agree = String(second.agreement_state || "PARTIAL").toUpperCase();
        var agreeClass = agree === "AGREE" ? "pod-hit-yes" : (agree === "CONFLICT" ? "pod-hit-no" : "pod-hit-none");
        html += '<div class="pod-panel-sub" style="margin-top:6px">'
          + "داور مستقل ثانویه (" + esc(secondOpinionModelLabel(second.model_id)) + "): " + '<span class="' + agreeClass + '">' + esc(agree) + "</span>"
          + " · سوگیری ۶۰د: " + esc(second.second_bias_60m || MISSING)
          + " · سوگیری ۲۴۰د: " + esc(second.second_bias_240m || MISSING)
          + " · اطمینان: " + faPct(second.second_confidence, 0)
          + "</div>";
        if (second.conflict_note_fa) {
          html += '<div class="pod-panel-sub" style="margin-top:4px;color:#fbbf24">'
            + "یادداشت تعارض: " + esc(second.conflict_note_fa) + "</div>";
        }
      }
      html += "</div>";
    }

    var scorecard = news.scorecard || [];
    if (scorecard.length) {
      html += '<div class="pod-table-wrap" style="margin-bottom:12px"><table class="pod-table"><thead><tr>';
      html += "<th>نماد</th><th>افق</th><th>تسویه‌شده</th><th>افزایش</th><th>کاهش</th><th>بی‌اثر</th><th>میانگین |bps|</th><th>دقت جهت AI</th>";
      html += "</tr></thead><tbody>";
      for (var s = 0; s < scorecard.length; s += 1) {
        var sr = scorecard[s];
        html += "<tr>";
        html += "<td>" + esc(sr.symbol) + "</td>";
        html += "<td>" + esc(sr.horizon_label) + "</td>";
        html += '<td class="is-num">' + faNumber(sr.settled || 0, 0) + " / " + faNumber(sr.total || 0, 0) + "</td>";
        html += '<td class="is-num pod-hit-yes">' + faNumber(sr.increase || 0, 0) + "</td>";
        html += '<td class="is-num pod-hit-no">' + faNumber(sr.decrease || 0, 0) + "</td>";
        html += '<td class="is-num">' + faNumber(sr.no_effect || 0, 0) + "</td>";
        html += '<td class="is-num">' + (sr.avg_abs_bps !== null && sr.avg_abs_bps !== undefined ? faNumber(sr.avg_abs_bps, 1) : MISSING) + "</td>";
        html += '<td class="is-num">' + (sr.ai_hit_pct !== null && sr.ai_hit_pct !== undefined ? (faNumber(sr.ai_hit_pct, 1) + "٪ (" + faNumber(sr.ai_hits || 0, 0) + "/" + faNumber(sr.ai_graded || 0, 0) + ")") : MISSING) + "</td>";
        html += "</tr>";
      }
      html += "</tbody></table></div>";
    }

    var themeSens = news.theme_sensitivity || [];
    if (themeSens.length) {
      html += '<div style="margin-bottom:6px;font-size:12px;font-weight:700;color:#cbd5e1">حساسیت تجربی بازار به موضوعات خبری (Headline Fatigue / Bayesian ۳۰روزه):</div>';
      html += '<div class="pod-theme-strip" id="pod-news-theme-strip">';
      var shownThemes = 0;
      for (var t = 0; t < themeSens.length && shownThemes < 10; t += 1) {
        var th = themeSens[t];
        if (!th || (Number(th.n_settled || 0) === 0 && !th.is_habituated)) { continue; }
        shownThemes += 1;
        var chipCls = th.is_habituated ? "is-habituated" : "is-sensitive";
        var stateTxt = th.is_habituated ? "اشباع‌شده (فیلتر انتظار قیمت)" : "حساس و اثرگذار";
        html += '<div class="pod-theme-chip ' + chipCls + '">';
        html += '<div style="font-weight:700">' + esc(th.label_fa || th.event_theme || "") + "</div>";
        html += '<div style="font-size:10px;color:var(--pod-muted)">'
          + "حساسیت: " + faPct(th.market_sensitivity || 0, 0)
          + " · بی‌اثر: " + faPct(th.no_effect_rate || 0, 0)
          + (Number(th.n_settled || 0) > 0 ? (" · نمونه: " + faNumber(th.n_settled, 0)) : "")
          + " · " + esc(stateTxt)
          + "</div></div>";
      }
      html += "</div>";
    }

    html += '<div id="pod-news-feed-section">' + renderNewsFeedSection(news) + "</div>";
    html += "</section>";
    return html;
  }

  function renderShadowScorecard(rows) {
    if (!rows || !rows.length) { return ""; }
    var html = '<div class="pod-table-wrap" style="margin-bottom:12px"><table class="pod-table"><thead><tr>';
    html += "<th>چلنجر</th><th>افق</th><th>ثبت / تسویه</th><th>بستهٔ بازار</th>"
      + "<th>دقت جهت حباب</th><th>دقت جهت هرات</th><th>دقت جهت آبشده</th>"
      + "<th>میانگین خطای آبشده</th><th>میانگین خطای لایه ۱</th><th>بهتر از لایه ۱</th></tr></thead><tbody>";
    for (var i = 0; i < rows.length; i += 1) {
      var row = rows[i] || {};
      html += "<tr>";
      html += "<td>" + esc(SHADOW_ROLE_LABELS[row.role] || row.role || MISSING) + "</td>";
      html += "<td>" + esc(row.horizon_label || MISSING) + "</td>";
      html += '<td class="is-num">' + esc(faNumber(row.total, 0) + " / " + faNumber(row.settled, 0)) + "</td>";
      html += '<td class="is-num">' + esc(faNumber(row.closed_skipped, 0)) + "</td>";
      html += '<td class="is-num">' + esc(row.bubble_dir_hit_pct !== null && row.bubble_dir_hit_pct !== undefined ? faNumber(row.bubble_dir_hit_pct, 1) + "٪" : MISSING) + "</td>";
      html += '<td class="is-num">' + esc(row.herat_dir_hit_pct !== null && row.herat_dir_hit_pct !== undefined ? faNumber(row.herat_dir_hit_pct, 1) + "٪" : MISSING) + "</td>";
      html += '<td class="is-num">' + esc(row.abshodeh_dir_hit_pct !== null && row.abshodeh_dir_hit_pct !== undefined ? faNumber(row.abshodeh_dir_hit_pct, 1) + "٪" : MISSING) + "</td>";
      html += '<td class="is-num">' + esc(faNumber(row.mean_abshodeh_err_toman, 0)) + "</td>";
      html += '<td class="is-num">' + esc(faNumber(row.mean_layer1_err_toman, 0)) + "</td>";
      html += '<td class="is-num">' + esc(row.beat_layer1_pct !== null && row.beat_layer1_pct !== undefined ? faNumber(row.beat_layer1_pct, 1) + "٪" : MISSING) + "</td>";
      html += "</tr>";
    }
    html += "</tbody></table></div>";
    return html;
  }

  function renderShadowBudgetGauge(payload) {
    var news = payload.news_intel || {};
    var hybrid = news.hybrid_ai || {};
    var budget = hybrid.gemini_budget || news.budget || null;
    if (!budget) { return ""; }
    var daily = Number(budget.daily_budget_usd);
    var spend = Number(budget.spend_today_usd !== undefined ? budget.spend_today_usd : budget.spend_usd);
    var pct = (isFinite(daily) && daily > 0 && isFinite(spend)) ? Math.max(0, Math.min(1, spend / daily)) : null;
    var exhausted = budget.budget_available === false;
    var html = '<div class="pod-metric" style="padding:8px 12px;margin-bottom:12px">';
    html += '<div style="font-weight:700;margin-bottom:4px">گیج بودجهٔ اعتبار رایگان Gemini 4</div>';
    html += '<div style="height:8px;border-radius:6px;background:rgba(148,163,184,0.25);overflow:hidden;margin-bottom:4px">';
    html += '<div style="height:8px;width:' + (pct === null ? 0 : Math.round(pct * 100)) + "%;background:" + (exhausted ? "#ef4444" : "#22c55e") + '"></div></div>';
    html += '<div class="pod-panel-sub" style="margin:0">'
      + "مصرف امروز: " + esc("$" + faNumber(spend, 4)) + " از " + esc("$" + faNumber(daily, 2))
      + " · باقی‌مانده: " + esc("$" + faNumber(budget.remaining_usd, 4))
      + " · برآورد ماهانه: " + esc("$" + faNumber(budget.monthly_est_usd, 2))
      + " · وضعیت: " + esc(exhausted ? "سقف مصرف شده" : "در دسترس")
      + "</div></div>";
    return html;
  }

  function renderShadowBubblePanel(payload) {
    var shadow = payload.shadow_bubble_herat || {};
    if (!shadow || shadow.available !== true) { return ""; }
    var latest = shadow.latest_by_role || {};
    var cycle = shadow.last_cycle || {};
    var mkt = cycle.market || {};
    var html = '<h2 class="pod-section-title">⚖️ رقابت سایهٔ حباب و هرات (Claude Haiku vs GPT-6 Luna vs DeepSeek V4.1 Flash vs لایه ۱)</h2>';
    html += '<section class="pod-panel" id="pod-shadow-bubble-panel">';
    html += '<p class="pod-panel-sub">حالت چلنجر غیرالزام‌آور: هیچ عددی از لایه ۱ بازنویسی نمی‌شود؛ فقط پیش‌بینی موازی ۶۰ و ۲۴۰ دقیقه‌ای حباب، دلار هرات و آبشده با اعتبارسنجی دقیق پاریتی ثبت و بعداً روی کندل بستهٔ ۵ دقیقه تسویه می‌شود.</p>';
    html += renderMetricGrid([
      ["آبشده مرجع", toman(mkt.abshodeh_toman)],
      ["هرات مرجع", toman(mkt.herat_toman)],
      ["اونس مرجع", faNumber(mkt.xauusd, 2) + " دلار"],
      ["حباب مرجع", faSigned(mkt.bubble_bps, 1, "bps")],
      ["مبنای لایه ۱ (۶۰د / ۲۴۰د)", faSigned(mkt.layer1_abshodeh_delta_60m, 0, "تومان") + " / " + faSigned(mkt.layer1_abshodeh_delta_240m, 0, "تومان")],
      ["دور بعدی", cycle.due ? "اجرا شد" : (cycle.trigger_reason || MISSING)],
      ["تسویه‌شده در این دور", faNumber(cycle.settled, 0)],
      ["آخرین اجرا (UTC)", shadow.last_run_utc || MISSING]
    ]);
    html += renderShadowBudgetGauge(payload);
    html += '<div class="pod-score-grid" style="margin-bottom:12px">';
    html += renderShadowChallengerCard("claude_haiku", latest.claude_haiku);
    html += renderShadowChallengerCard("gpt_luna", latest.gpt_luna);
    html += renderShadowChallengerCard("deepseek_v41_flash", latest.deepseek_v41_flash);
    if (latest.claude_haiku_blind) {
      html += renderShadowChallengerCard("claude_haiku_blind", latest.claude_haiku_blind);
    }
    if (latest.deepseek_v41_flash_blind) {
      html += renderShadowChallengerCard("deepseek_v41_flash_blind", latest.deepseek_v41_flash_blind);
    }
    html += "</div>";
    html += renderShadowScorecard(shadow.scorecard || []);
    html += '<p class="pod-panel-sub" style="margin:0">مبنا: لایه ۱ (سناریوی اصلی) — ستون «بهتر از لایه ۱» سهم تسویه‌هایی است که خطای آبشدهٔ چلنجر کمتر از خطای مبنا بوده است.</p>';
    html += "</section>";
    return html;
  }
  var P2_DECISION_LABELS = {
    CALL_UP: "صعودی", CALL_DOWN: "نزولی", CALL_RANGE: "رنج قطعی", ABSTAIN: "خودداری"
  };

  function p2DecisionBadge(state, reason) {
    var cls = "pod-status-reserved";
    if (state === "CALL_UP") { cls = "pod-status-ok"; }
    else if (state === "CALL_DOWN") { cls = "pod-status-error"; }
    else if (state === "CALL_RANGE") { cls = "pod-status-stale"; }
    var label = P2_DECISION_LABELS[state] || state || MISSING;
    if (reason) { label += " · " + reason; }
    return '<span class="pod-pill ' + cls + '">' + esc(label) + "</span>";
  }

  function p2PctOrMissing(value) {
    if (value === null || value === undefined || !isFinite(Number(value))) {
      return MISSING;
    }
    return faPct(Number(value) / 100, 1);
  }

  function p2RatioOrMissing(value, digits) {
    if (value === null || value === undefined || !isFinite(Number(value))) {
      return MISSING;
    }
    return faPct(Number(value), digits);
  }

  function p2TomanOrMissing(value) {
    if (value === null || value === undefined || !isFinite(Number(value))) {
      return MISSING;
    }
    return toman(value);
  }

  function p2SignedOrMissing(value, digits) {
    if (value === null || value === undefined || !isFinite(Number(value))) {
      return MISSING;
    }
    return faSigned(value, digits, "bps");
  }

  function p2NumOrMissing(value, digits) {
    if (value === null || value === undefined || !isFinite(Number(value))) {
      return MISSING;
    }
    return faNumber(value, digits);
  }

  function renderP2HorizonTable(latest) {
    var horizons = ["30m", "60m", "240m"];
    var html = '<div class="pod-table-wrap" style="margin-bottom:12px">';
    html += '<table class="pod-table"><thead><tr>'
      + "<th>افق</th><th>P50 (تومان / bps)</th><th>P10–P90</th>"
      + "<th>P(صعود / رنج / نزول)</th><th>تصمیم</th>"
      + "<th>تفکیک عامل‌ها (اونس / هرات / حباب / ریزساختار)</th>"
      + "<th>وزن مسیرها (لنگر / ساختاری)</th></tr></thead><tbody>";
    for (var i = 0; i < horizons.length; i += 1) {
      var key = horizons[i];
      var row = latest[key] || {};
      html += "<tr>";
      html += "<td>" + esc(HORIZON_LABELS[key] || key) + "</td>";
      html += '<td class="is-num">' + esc(p2TomanOrMissing(row.p50_toman)) + "<br>"
        + esc(p2SignedOrMissing(row.p50_bps, 1)) + "</td>";
      html += '<td class="is-num">' + esc(p2TomanOrMissing(row.p10_toman) + " – " + p2TomanOrMissing(row.p90_toman)) + "</td>";
      html += '<td class="is-num">' + esc(
        p2RatioOrMissing(row.prob_up, 0) + " / " + p2RatioOrMissing(row.prob_range, 0)
        + " / " + p2RatioOrMissing(row.prob_down, 0)
      ) + "</td>";
      html += "<td>" + p2DecisionBadge(row.decision_state, row.abstain_reason) + "</td>";
      html += '<td class="is-num">' + esc(
        p2SignedOrMissing(row.factor_xau_bps, 1) + " / "
        + p2SignedOrMissing(row.factor_herat_bps, 1) + " / "
        + p2SignedOrMissing(row.factor_bubble_bps, 1) + " / "
        + p2SignedOrMissing(row.factor_micro_bps, 1)
      ) + "</td>";
      html += '<td class="is-num">' + esc(
        p2RatioOrMissing(row.w_direct, 0) + " / " + p2RatioOrMissing(row.w_factor, 0)
      ) + "</td>";
      html += "</tr>";
    }
    html += "</tbody></table></div>";
    return html;
  }



  function renderP2Scoreboard(scorecard) {
    var horizons = ["overall", "30m", "60m", "240m"];
    var byHorizon = scorecard.by_horizon || {};
    var html = '<div class="pod-table-wrap" style="margin-bottom:12px">';
    html += '<table class="pod-table"><thead><tr>'
      + "<th>افق</th><th>MAE بی‌تغییر</th><th>MAE لنگر مستقیم</th>"
      + "<th>MAE مرکزی V2</th><th>MAE ساختاری P2</th><th>MAE ترکیبی P2</th>"
      + "<th>Winkler 80% (V2 / P2)</th><th>پوشش 80% (V2 / P2)</th>"
      + "<th>Event Brier (V2 / P2)</th><th>نرخ خودداری</th><th>برد مقابل V2</th>"
      + "</tr></thead><tbody>";
    for (var i = 0; i < horizons.length; i += 1) {
      var key = horizons[i];
      var row = key === "overall" ? (scorecard.overall || {}) : (byHorizon[key] || {});
      html += "<tr>";
      html += "<td>" + esc(key === "overall" ? "کل" : (HORIZON_LABELS[key] || key)) + "</td>";
      html += '<td class="is-num">' + esc(p2NumOrMissing(row.mae_unchanged_toman, 0)) + "</td>";
      html += '<td class="is-num">' + esc(p2NumOrMissing(row.mae_direct_toman, 0)) + "</td>";
      html += '<td class="is-num">' + esc(p2NumOrMissing(row.mae_v2_toman, 0)) + "</td>";
      html += '<td class="is-num">' + esc(p2NumOrMissing(row.mae_p2_factor_toman, 0)) + "</td>";
      html += '<td class="is-num">' + esc(p2NumOrMissing(row.mae_p2_combined_toman, 0)) + "</td>";
      html += '<td class="is-num">' + esc(
        p2NumOrMissing(row.winkler_v2_toman, 0) + " / " + p2NumOrMissing(row.winkler_p2_toman, 0)
      ) + "</td>";
      html += '<td class="is-num">' + esc(
        p2PctOrMissing(row.coverage_v2_pct) + " / " + p2PctOrMissing(row.coverage_p2_pct)
      ) + "</td>";
      html += '<td class="is-num">' + esc(
        p2NumOrMissing(row.brier_v2, 3) + " / " + p2NumOrMissing(row.brier_p2, 3)
      ) + "</td>";
      html += '<td class="is-num">' + esc(p2PctOrMissing(row.abstain_rate_pct)) + "</td>";
      html += '<td class="is-num">' + esc(p2PctOrMissing(row.beat_v2_mae_pct)) + "</td>";
      html += "</tr>";
    }
    html += "</tbody></table></div>";
    return html;
  }

  function renderP2ShadowPanel(payload) {
    var p2 = payload.p2_shadow || {};
    if (!p2 || p2.available !== true) { return ""; }
    var latest = p2.latest_by_horizon || {};
    var scorecard = p2.scorecard || {};
    var gate = p2.promotion_gate || {};
    var sample = latest["60m"] || latest["30m"] || {};
    var corr = sample.empirical_corr_hb;
    var xauState = (sample.xau_open === 1 || sample.xau_open === true)
      ? "باز"
      : ((sample.xau_open === 0 || sample.xau_open === false) ? "بسته (ضریب صفر)" : MISSING);
    var gateLabel = gate.status || MISSING;
    if (gate.summary_fa) { gateLabel += " — " + gate.summary_fa; }
    var html = '<h2 class="pod-section-title">🧪 موتور سایهٔ ساختاری P2 (توزیع یکپارچهٔ ۳-عاملی vs V2)</h2>';
    html += '<section class="pod-panel" id="pod-p2-shadow-panel">';
    html += '<p class="pod-panel-sub">حالت سایه و فقط‌خواندنی: توزیع مرکب مسیر «لنگر مستقیم» و مسیر «۳-عاملی ساختاری» (اونس + هرات + حباب + ریزساختار) کنار V2 ثبت می‌شود؛ هیچ عدد، باند یا بستهٔ V2 بازنویسی نمی‌شود.</p>';
    html += renderMetricGrid([
      ["تسویه‌شده", faNumber(gate.settled_total, 0)],
      ["روزهای متمایز", faNumber(gate.distinct_days, 0)],
      ["دروازهٔ ارتقا", gateLabel],
      ["همبستگی تجربی هرات–حباب", (corr === null || corr === undefined) ? MISSING : faNumber(corr, 3)],
      ["وضعیت بازار اونس", xauState],
      ["آخرین اجرا (UTC)", p2.last_run_utc || MISSING]
    ]);
    html += renderP2HorizonTable(latest);
    html += renderP2Scoreboard(scorecard);
    html += '<p class="pod-panel-sub" style="margin:0">کارنامهٔ علمی: MAE بر پایهٔ بار بستهٔ ۵ دقیقهٔ هم‌زمان یا بعد از هدف، Winkler 80% برای باندهای V2 و P2، و Event Brier سه‌کلاسه (صعود / رنج / نزول).</p>';
    html += "</section>";
    return html;
  }


  function renderWeeklyPostMortemPanel(pm) {
    if (!pm || pm.available !== true) { return ""; }
    var html = '<section class="pod-panel" id="pod-weekly-postmortem-panel" style="margin-top:12px">';
    html += '<div style="display:flex;justify-content:space-between;flex-wrap:wrap;gap:6px;margin-bottom:6px">';
    html += '<span style="font-weight:700">🧾 پست‌مورتم هفتگی (Gemini 4 Hydrogen)</span>';
    html += '<span class="pod-panel-sub" style="margin:0">آخرین گزارش: ' + esc(pm.last_run_utc || MISSING) + " · وضعیت: " + esc(pm.status || MISSING) + "</span></div>";
    html += '<div style="font-weight:600;margin-bottom:4px">' + esc(pm.headline_fa || MISSING) + "</div>";
    var patterns = pm.top_failure_patterns || [];
    if (patterns.length) {
      html += '<div class="pod-theme-strip">';
      for (var i = 0; i < patterns.length; i += 1) {
        html += '<div class="pod-theme-chip is-sensitive">' + esc(patterns[i]) + "</div>";
      }
      html += "</div>";
    }
    if (pm.bubble_herat_challenger_verdict_fa) {
      html += '<div class="pod-panel-sub" style="margin:6px 0 0">داوری چلنجرهای سایه: ' + esc(pm.bubble_herat_challenger_verdict_fa) + "</div>";
    }
    if (pm.xau_strategist_diagnosis_fa) {
      html += '<div class="pod-panel-sub" style="margin:2px 0 0">تشخیص استراتژیست اونس: ' + esc(pm.xau_strategist_diagnosis_fa) + "</div>";
    }
    var actions = pm.calibration_actions || [];
    if (actions.length) {
      html += '<div class="pod-panel-sub" style="margin-top:6px">اقدامات کالیبراسیون پیشنهادی:</div><ul style="margin:0;padding-inline-start:18px;font-size:12px">';
      for (var a = 0; a < actions.length; a += 1) {
        html += "<li>" + esc(actions[a]) + "</li>";
      }
      html += "</ul>";
    }
    html += "</section>";
    return html;
  }

  function renderScorePanels(payload) {
    var html = '<h2 class="pod-section-title">کارنامه و تاریخچه</h2>';
    html += '<section class="pod-score-grid">';
    html += renderReplayPanel(payload.replay || {});
    html += renderLedgerPanel(payload.ledger || {});
    html += "</section>";
    return html;
  }

  function shadowDirCell(direction, delta, unit) {
    var dir = String(direction || "FLAT").toUpperCase();
    var digits = unit === "bps" ? 1 : 0;
    return '<span class="' + directionClass(dir) + '">'
      + esc(directionArrow(dir) + " " + directionLabel(dir)) + "</span>"
      + '<br><span style="font-size:11px">' + esc(faSigned(delta, digits, unit)) + "</span>";
  }

  function renderShadowChallengerCard(role, block) {
    var name = SHADOW_ROLE_LABELS[role] || role;
    block = block || {};
    var html = '<div class="pod-metric" style="padding:10px 12px">';
    html += '<div style="display:flex;justify-content:space-between;gap:6px;font-weight:700;margin-bottom:4px">';
    html += "<span>" + esc(name) + "</span>";
    html += '<span class="pod-pill pod-pill-muted">' + esc(block.model_id || role) + "</span></div>";
    if (!block.pred_id) {
      html += '<div class="pod-panel-sub" style="margin:0">هنوز پیش‌بینی تأییدشده‌ای ثبت نشده است.</div>';
      html += "</div>";
      return html;
    }
    html += '<div class="pod-panel-sub" style="margin-bottom:4px">'
      + "وضعیت: " + esc(block.status || MISSING)
      + " · رژیم: " + esc(block.market_regime || MISSING)
      + " · زمان: " + esc(block.ts_utc || MISSING)
      + " · هزینه: " + esc("$" + faNumber(block.est_cost_usd, 4))
      + "</div>";
    html += '<div class="pod-table-wrap"><table class="pod-table"><thead><tr>'
      + "<th>افق</th><th>حباب (bps)</th><th>دلار هرات (تومان)</th>"
      + "<th>تغییر آبشده</th><th>اطمینان</th><th>خطای پاریتی</th></tr></thead><tbody>";
    for (var i = 0; i < SHADOW_HORIZON_LABELS.length; i += 1) {
      var key = SHADOW_HORIZON_LABELS[i][0];
      var title = SHADOW_HORIZON_LABELS[i][1];
      html += "<tr>";
      html += "<td>" + esc(title) + "</td>";
      html += "<td>" + shadowDirCell(block["bubble_dir_" + key], block["bubble_delta_bps_" + key], "bps") + "</td>";
      html += "<td>" + shadowDirCell(block["herat_dir_" + key], block["herat_delta_toman_" + key], "تومان") + "</td>";
      html += '<td class="is-num">' + esc(faSigned(block["final_abshodeh_delta_toman_" + key], 0, "تومان")) + "</td>";
      html += '<td class="is-num">' + esc(faPct(block["confidence_" + key], 0)) + "</td>";
      html += '<td class="is-num">' + esc(faNumber(block["parity_mismatch_bps_" + key], 2)) + "</td>";
      html += "</tr>";
    }
    html += "</tbody></table></div>";
    if (block.key_drivers_fa) {
      html += '<div class="pod-panel-sub" style="margin:4px 0 0">محرک‌ها: ' + esc(block.key_drivers_fa) + "</div>";
    }
    if (block.invalidation_fa) {
      html += '<div class="pod-panel-sub" style="margin:2px 0 0">ابطال: ' + esc(block.invalidation_fa) + "</div>";
    }
    if (block.analysis_fa) {
      html += '<div style="font-size:12px;margin-top:4px">' + esc(block.analysis_fa) + "</div>";
    }
    html += "</div>";
    return html;
  }

  function pickHorizon(payload) {
    var horizons = payload.horizons || {};
    if (state.horizon && horizons[state.horizon]) { return state.horizon; }
    if (payload.active_horizon && horizons[payload.active_horizon]) {
      return payload.active_horizon;
    }
    var keys = Object.keys(horizons);
    return keys.length ? keys[0] : "";
  }

  function renderBody(payload) {
    var body = document.getElementById("pod-body");
    if (!body) { return; }
    if (!payload || payload.available !== true) {
      body.innerHTML = renderUnavailable(payload);
      return;
    }
    var horizon = pickHorizon(payload);
    state.horizon = horizon;
    var horizons = payload.horizons || {};
    body.innerHTML =
      renderMarketStrip(payload) +
      renderAlert(payload, horizons[horizon] || {}) +
      renderPods(payload, horizon) +
      renderScenarioSection(payload, horizons, horizon) +
      renderScorePanels(payload) +
      renderNewsIntelPanel(payload.news_intel || {}) +
      renderShadowBubblePanel(payload) +
      renderP2ShadowPanel(payload) +
      renderWeeklyPostMortemPanel(payload.weekly_post_mortem || {});
  }

  function setRefreshState(busy) {
    var button = document.getElementById("pod-refresh-btn");
    if (!button) { return; }
    button.disabled = busy;
    button.textContent = busy ? "در حال به‌روزرسانی…" : "به‌روزرسانی";
  }

  function applyPayload(payload) {
    state.payload = payload;
    renderHeader(payload);
    renderBody(payload);
  }

  function refresh() {
    if (!DATA_URL) { return; }
    setRefreshState(true);
    fetch(DATA_URL, { cache: "no-store" })
      .then(function (response) {
        if (!response.ok) { throw new Error("HTTP " + response.status); }
        return response.json();
      })
      .then(function (payload) {
        applyPayload(payload);
        setRefreshState(false);
      })
      .catch(function (error) {
        var message = error && error.message ? error.message : String(error);
        var body = document.getElementById("pod-body");
        if (body) {
          body.innerHTML = renderUnavailable({
            reason_fa: "خطا در دریافت دادهٔ زنده: " + message,
            pod_dir: state.payload ? state.payload.pod_dir : ""
          });
        }
        setRefreshState(false);
      });
  }

  function bindEvents() {
    var refreshButton = document.getElementById("pod-refresh-btn");
    if (refreshButton) {
      refreshButton.addEventListener("click", refresh);
    }
    var body = document.getElementById("pod-body");
    if (body) {
      body.addEventListener("click", function (event) {
        var target = event.target;
        if (!target || !target.closest) { return; }
        var btn = target.closest("[data-horizon], [data-news-rel], [data-news-dom], [data-news-tg]");
        if (!btn) { return; }
        var horizon = btn.getAttribute("data-horizon");
        if (horizon) {
          state.horizon = horizon;
          renderBody(state.payload);
          return;
        }
        var relVal = btn.getAttribute("data-news-rel");
        if (relVal) {
          state.newsFilter.relevance = relVal;
          var sec = document.getElementById("pod-news-feed-section");
          if (sec && state.payload) { sec.innerHTML = renderNewsFeedSection(state.payload.news_intel || {}); }
          return;
        }
        var domVal = btn.getAttribute("data-news-dom");
        if (domVal) {
          state.newsFilter.domain = domVal;
          var secDom = document.getElementById("pod-news-feed-section");
          if (secDom && state.payload) { secDom.innerHTML = renderNewsFeedSection(state.payload.news_intel || {}); }
          return;
        }
        if (btn.getAttribute("data-news-tg")) {
          state.newsFilter.telegramOnly = !state.newsFilter.telegramOnly;
          var secTg = document.getElementById("pod-news-feed-section");
          if (secTg && state.payload) { secTg.innerHTML = renderNewsFeedSection(state.payload.news_intel || {}); }
        }
      });
    }
  }

  bindEvents();
  renderHeader(state.payload);
  renderBody(state.payload);
})();
"""

PAGE_TITLE_FA = "اتاق فرمان پادهای تخصصی و سناریوهای مرکزی"


def _embed_json(payload: Mapping[str, Any]) -> str:
    """Embed the initial payload inside a classic ``<script>`` block safely."""

    return json.dumps(
        payload, ensure_ascii=False, separators=(",", ":")
    ).replace("</", "<\\/")


def render_pod_scenarios_page(
    data_url: str,
    initial_payload: dict[str, Any],
    *,
    home_url: str = "./bubble-shadow",
) -> str:
    """Render the full read-only ``/pod-scenarios`` HTML document (pure stdlib)."""

    payload: Mapping[str, Any] = (
        initial_payload if isinstance(initial_payload, Mapping) else {}
    )
    script = POD_SCENARIOS_JS.replace("__INITIAL_DATA__", _embed_json(payload))
    safe_data_url = html.escape(str(data_url or ""))
    safe_home_url = html.escape(str(home_url or "./bubble-shadow"))
    return (
        "<!DOCTYPE html>\n"
        '<html lang="fa" dir="rtl">\n'
        "<head>\n"
        '<meta charset="utf-8" />\n'
        '<meta name="viewport" content="width=device-width, initial-scale=1" />\n'
        f"<title>{PAGE_TITLE_FA}</title>\n"
        "<style>" + POD_SCENARIOS_CSS + "</style>\n"
        "</head>\n"
        "<body>\n"
        '<div class="pod-shell" id="pod-scenarios-root"'
        f' data-pod-data-url="{safe_data_url}">\n'
        '  <header class="pod-header">\n'
        "    <div>\n"
        '      <span class="pod-kicker">فاز ۳ · معماری پادهای ماژولار · فقط خواندنی '
        "(بدون اثر بر ربات تولید)</span>\n"
        f"      <h1>{PAGE_TITLE_FA}</h1>\n"
        '      <p class="pod-sub">پادهای تخصصی، روتر متای V2 و دفترچه سناریوهای آبشده '
        "فردایی · خواندن بدون تغییر هیچ‌یک از مسیرهای تولید</p>\n"
        "    </div>\n"
        '    <div class="pod-header-meta">\n'
        '      <span class="pod-pill pod-pill-cpu" id="pod-ai-badge">'
        "حالت پایدار CPU ۲۴/۷</span>\n"
        '      <span class="pod-pill pod-pill-gpu" id="pod-deepseek-pill" hidden>'
        "DeepSeek V4.1 Flash ۲۴/۷</span>\n"
        '      <span class="pod-pill pod-pill-gpu" id="pod-gpt-luna-pill" hidden>'
        "GPT-6 Luna ۲۴/۷</span>\n"
        '      <span class="pod-pill pod-pill-gpu" id="pod-claude-haiku-pill" hidden>'
        "Claude Haiku 5.5 ۲۴/۷</span>\n"
        '      <span class="pod-pill pod-pill-regime" id="pod-regime-pill" hidden></span>\n'
        '      <span class="pod-pill pod-pill-muted" id="pod-meta-pill" hidden></span>\n'
        '      <span class="pod-pill pod-pill-muted" id="pod-generated-pill">'
        "آخرین تیک: —</span>\n"
        '      <span class="pod-pill pod-pill-muted" id="pod-ai-meta-pill">'
        "مدل: CPU</span>\n"
        '      <button type="button" class="pod-refresh" id="pod-refresh-btn">'
        "به‌روزرسانی</button>\n"
        f'      <a class="pod-back" id="pod-back-link" href="{safe_home_url}">'
        "بازگشت به تب ۴ حباب ↗</a>\n"
        "    </div>\n"
        "  </header>\n"
        '  <main id="pod-body">\n'
        '    <section class="pod-card pod-loading">'
        "در حال بارگذاری اتاق فرمان پادها…</section>\n"
        "  </main>\n"
        '  <noscript><p class="pod-empty">برای نمایش زندهٔ اتاق فرمان پادها، '
        "جاوااسکریپت را فعال کنید.</p></noscript>\n"
        '  <footer class="pod-footer">اتاق فرمان پادهای تخصصی · '
        "داده‌ها فقط از فایل‌های JSON/SQLite تولیدشده در مسیر research-models خوانده "
        "می‌شوند و هیچ نوشتنی انجام نمی‌شود.</footer>\n"
        "</div>\n"
        "<script>" + script + "</script>\n"
        "</body>\n"
        "</html>\n"
    )
