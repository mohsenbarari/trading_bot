"""Self-contained interactive HTML chart & Persian report for Herat Pattern + TA V2."""

from __future__ import annotations

import html
import json
from pathlib import Path
from typing import Any, Mapping

import pyarrow as pa
import pyarrow.parquet as pq

from core.market_intelligence.offer_rent_time_v2 import _jsonable
from core.market_intelligence.offer_rent_time_v2_chart import validate_embedded_scripts


def _fmt_int(val: Any) -> str:
    if val is None:
        return "—"
    try:
        return f"{int(round(float(val))):,}"
    except (TypeError, ValueError):
        return "—"


def _fmt_float(val: Any, digits: int = 2) -> str:
    if val is None:
        return "—"
    try:
        return f"{float(val):,.{digits}f}"
    except (TypeError, ValueError):
        return "—"


def render_herat_ta_v2_report_md(result: Mapping[str, Any]) -> str:
    """Render full Persian benchmark report (Herat Patterns, Models, Joint V4)."""

    fc = result.get("feature_counts") or {}
    splits = result.get("splits") or {}
    lines: list[str] = [
        "# آزمایشگاه الگوهای صعود/نزول دلار هرات + تکنیکال V2 · بنچمارک ۱۰ روزه",
        "",
        f"- cutoff_epoch: `{result.get('cutoff_epoch')}` (آخرین بار `{result.get('last_bar_epoch')}` · embargo `{result.get('embargo_seconds')}` ثانیه)",
        f"- ویژگی‌ها: جمع `{fc.get('total')}` (دامنهٔ هرات `{fc.get('herat_domain')}`, تکنیکال V2 `{fc.get('ta_v2')}`, رجیستری الگو `{fc.get('patterns')}`)",
        f"- تقسیم کاملاً علی: `fit={splits.get('n_fit')}`, `val={splits.get('n_val')}`, `eval={splits.get('n_eval')}` بار ۵دقیقه‌ای",
        f"- زمان اجرا: `{(result.get('timing_seconds') or {}).get('eval_total')}s`",
        "",
        "## اجرای مدل‌های GPU (RTX 3050 Ti)",
        "",
        "| مدل GPU | وضعیت | زمان (ثانیه) | بیشینه VRAM (MiB) | توضیح |",
        "| --- | --- | ---: | ---: | --- |",
    ]
    for m_id, info in (result.get("gpu_models") or {}).items():
        if not isinstance(info, Mapping):
            continue
        lines.append(
            f"| `{m_id}` | {info.get('status')} | {info.get('elapsed_sec', '—')} | "
            f"{info.get('peak_vram_mib', '—')} | {info.get('mode', '')} |"
        )

    lines.extend([
        "",
        "## رتبه‌بندی پیش‌بینی دلار هرات (بهترین → بدترین)",
        "",
        "| گروه | # | مدل | دسته | MAE (bps) | MAE (تومان) | Skill % | Dir % | n |",
        "| --- | ---: | --- | --- | ---: | ---: | ---: | ---: | ---: |",
    ])
    for grp, rows in (result.get("leaderboards") or {}).items():
        for r in rows:
            lines.append(
                f"| {grp} | {r.get('rank')} | {r.get('label_fa')} (`{r.get('model')}`) | {r.get('kind')} | "
                f"{_fmt_float(r.get('mae_bps'), 2)} | {_fmt_int(r.get('mae_toman'))} | "
                f"{_fmt_float(r.get('skill_pct'), 2)} | {_fmt_float(r.get('dir_pct'), 1)} | {_fmt_int(r.get('n'))} |"
            )

    lines.extend([
        "",
        "## الگوهای کشف‌شدهٔ صعود/نزول هرات (فقط براساس دادهٔ پیش از Cutoff و راستی‌آزمایی OOS)",
        "",
        "| الگو | دسته | جهت موردانتظار | افق | Train n | Train Mean (bps) | Train Dir % | t-stat | OOS n | OOS Mean (bps) | OOS Dir % | پایدار OOS؟ |",
        "| --- | --- | --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | --- |",
    ])
    for p in (result.get("pattern_discovery") or []):
        if int(p.get("train_n") or 0) < 15:
            continue
        held_str = "بله" if p.get("held_direction_oos") else "خیر"
        lines.append(
            f"| {p.get('title_fa')} (`{p.get('code')}`) | {p.get('category')} | {p.get('expected_side')} | {p.get('horizon')} | "
            f"{_fmt_int(p.get('train_n'))} | {_fmt_float(p.get('train_mean_bps'), 2)} | {_fmt_float(p.get('train_dir_pct'), 1)} | "
            f"{_fmt_float(p.get('train_tstat'), 2)} | {_fmt_int(p.get('oos_n'))} | {_fmt_float(p.get('oos_mean_bps'), 2)} | "
            f"{_fmt_float(p.get('oos_dir_pct'), 1)} | {held_str} |"
        )

    jv4 = result.get("joint_v4_abshodeh") or {}
    grp_lb = jv4.get("group_leaderboards") or (
        {"all (60m+240m)": jv4["leaderboard"]} if jv4.get("leaderboard") else {}
    )
    if jv4.get("available") and grp_lb:
        lines.extend([
            "",
            "## اثر جایگزینی مستقیم مدل جدید هرات داخل موتور اصلی آب‌شده (`Joint V4` در برابر `Joint V2 Meta`)",
            "",
            "| گروه | # | مدل آب‌شده | MAE (تومان) | P95 خطا (تومان) | Skill % | Dir % | n |",
            "| --- | ---: | --- | ---: | ---: | ---: | ---: | ---: |",
        ])
        for grp, rows_g in grp_lb.items():
            for r in rows_g:
                lines.append(
                    f"| {grp} | {r.get('rank')} | {r.get('label_fa', r.get('model'))} (`{r.get('model')}`) | "
                    f"{_fmt_int(r.get('mae_toman'))} | {_fmt_int(r.get('p95_err_toman'))} | "
                    f"{_fmt_float(r.get('skill_pct'), 2)} | {_fmt_float(r.get('dir_pct'), 1)} | {_fmt_int(r.get('n'))} |"
                )
        if jv4.get("weights"):
            lines.extend(["", "### وزن‌های یادگرفته‌شدهٔ متای آب‌شده (فقط روی Validation پیش از Cutoff)", ""])
            for hk, wdict in (jv4.get("weights") or {}).items():
                for wname, wvals in (wdict or {}).items():
                    lines.append(f"- `{hk}` · {wname}: `{wvals}`")

    lines.extend([
        "",
        "---",
        "تمام آماره‌ها، آستانه‌های الگو، درخت‌ها، وزن‌های شبکه و ترکیب‌کننده‌ها پیش از Cutoff برازش شده‌اند و هیچ دیتایی از آینده نشت نکرده است.",
    ])
    return "\n".join(lines) + "\n"


def render_herat_ta_v2_html(result: Mapping[str, Any]) -> str:
    """Self-contained Persian interactive HTML dashboard for Herat + TA V2 + Joint V4."""

    payload_json = json.dumps(_jsonable(result), ensure_ascii=False, separators=(",", ":"))
    jv4 = result.get("joint_v4_abshodeh") or {}
    jv4_lb = jv4.get("leaderboard") or []
    jv4_banner = ""
    if jv4_lb:
        best_r = jv4_lb[0]
        jv4_banner = (
            f"قهرمان آب‌شده (60m+240m): {html.escape(str(best_r.get('model')))} · "
            f"MAE { _fmt_int(best_r.get('mae_toman')) } T ({_fmt_float(best_r.get('skill_pct'), 2)}%)"
        )

    return f"""<!DOCTYPE html>
<html lang="fa" dir="rtl">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>الگوهای صعود/نزول دلار هرات + تکنیکال V2 · بنچمارک ۱۰ روزه</title>
<style>
  :root {{ --bg:#070b14; --panel:#0f172a; --border:#1e293b; --text:#e2e8f0; --muted:#94a3b8; --accent:#22d3ee; }}
  * {{ box-sizing:border-box; }}
  body {{ margin:0; padding:18px; background:var(--bg); color:var(--text); font-family:Tahoma,Vazirmatn,sans-serif; font-size:13px; }}
  .wrap {{ max-width:1520px; margin:0 auto; display:flex; flex-direction:column; gap:14px; }}
  .card {{ background:var(--panel); border:1px solid var(--border); border-radius:12px; padding:14px 16px; }}
  .head {{ display:flex; justify-content:space-between; align-items:center; flex-wrap:wrap; gap:10px; }}
  h1 {{ margin:0; font-size:18px; color:#f8fafc; }}
  .sub {{ color:var(--muted); font-size:12px; margin-top:4px; }}
  .controls {{ display:flex; gap:10px; flex-wrap:wrap; align-items:center; }}
  .btn-group {{ display:flex; gap:6px; flex-wrap:wrap; align-items:center; }}
  .btn {{ background:#1e293b; color:#cbd5e1; border:1px solid #334155; border-radius:8px; padding:6px 11px; cursor:pointer; font-size:12px; }}
  .btn.active {{ background:#0e7490; color:#fff; border-color:#22d3ee; }}
  .pills {{ display:flex; gap:8px; flex-wrap:wrap; margin-top:8px; }}
  .pill {{ display:inline-flex; align-items:center; gap:6px; padding:5px 10px; border-radius:999px; border:1px solid #334155; background:#0b1220; cursor:pointer; font-size:12px; user-select:none; transition:opacity .15s; }}
  .pill.faded {{ opacity:0.35; }}
  .dot {{ width:10px; height:10px; border-radius:50%; display:inline-block; }}
  canvas {{ width:100%; height:440px; display:block; background:#060a12; border-radius:10px; border:1px solid var(--border); }}
  .hud {{ font-size:12px; color:#cbd5e1; min-height:22px; margin-top:6px; display:flex; flex-wrap:wrap; gap:12px; }}
  .tabs {{ display:flex; gap:8px; flex-wrap:wrap; margin-bottom:8px; }}
  table {{ width:100%; border-collapse:collapse; font-size:12px; }}
  th, td {{ padding:7px 8px; border-bottom:1px solid var(--border); text-align:right; }}
  th {{ color:#94a3b8; font-weight:600; background:#0b1220; position:sticky; top:0; }}
  .pos {{ color:#34d399; font-weight:600; }}
  .neg {{ color:#fb7185; font-weight:600; }}
  .tbl-wrap {{ max-height:420px; overflow:auto; }}
</style>
</head>
<body>
<div class="wrap">
  <div class="card head">
    <div>
      <h1>آزمایشگاه الگوهای صعود/نزول دلار هرات + تکنیکال V2 · ۱۰ روز OOS</h1>
      <div class="sub">مقایسه هم‌زمان V1 فعلی، الگوهای ساختاری/تتر/جریان هرات، تکنیکال V2 و مدل‌های GPU (Chronos-2 + ConvTransformer) {(' · ' + jv4_banner) if jv4_banner else ''}</div>
    </div>
    <div class="controls">
      <div class="btn-group" id="h-btns">
        <button class="btn" data-h="30m">۳۰ دقیقه</button>
        <button class="btn active" data-h="60m">۶۰ دقیقه</button>
        <button class="btn" data-h="240m">۴ ساعت</button>
        <button class="btn" data-h="12h">۱۲ ساعت</button>
      </div>
      <div class="btn-group" id="m-btns">
        <button class="btn active" data-m="price">قیمت هرات (تومان)</button>
        <button class="btn" data-m="bps">تغییر هرات (bps)</button>
      </div>
      <div class="btn-group" id="fade-btns">
        <button class="btn active" data-fade="hide">محو کامل</button>
        <button class="btn" data-fade="ghost">شبح ۱۲٪</button>
      </div>
      <div class="btn-group" id="preset-btns">
        <button class="btn active" data-preset="all">همه مدل‌ها</button>
        <button class="btn" data-preset="core">برترین‌ها + V1</button>
        <button class="btn" data-preset="gpu">GPU در برابر V1</button>
        <button class="btn" data-preset="actual">فقط واقعی</button>
      </div>
    </div>
  </div>

  <div class="card">
    <canvas id="cv"></canvas>
    <div class="hud" id="hud">نشانگر را روی نمودار حرکت دهید…</div>
    <div class="pills" id="pills"></div>
  </div>

  <div class="card">
    <div class="head" style="margin-bottom:8px;">
      <h2 style="margin:0;font-size:15px;">جدول رتبه‌بندی مدل‌های دلار هرات (بهترین → بدترین)</h2>
      <div class="tabs" id="grp-tabs"></div>
    </div>
    <div class="tbl-wrap"><table id="lb-tbl"></table></div>
  </div>

  <div class="card">
    <div class="head" style="margin-bottom:8px;">
      <h2 style="margin:0;font-size:15px;">الگوهای کشف‌شدهٔ صعود و نزول هرات (Train پیش از Cutoff ← OOS ۱۰روزه)</h2>
      <div class="tabs" id="pat-tabs">
        <button class="btn active" data-ph="all">همه افق‌ها</button>
        <button class="btn" data-ph="30m">30m</button>
        <button class="btn" data-ph="60m">60m</button>
        <button class="btn" data-ph="240m">240m</button>
        <button class="btn" data-ph="12h">12h</button>
      </div>
    </div>
    <div class="tbl-wrap"><table id="pat-tbl"></table></div>
  </div>

  <div class="card" id="jv4-card" style="display:none;">
    <h2 style="margin:0 0 8px 0;font-size:15px;">اثر پایین‌دستی روی قیمت نهایی آب‌شده (Joint V4 در برابر Joint V2 Meta)</h2>
    <div class="tbl-wrap"><table id="jv4-tbl"></table></div>
  </div>
</div>

<script id="herat-data" type="application/json">{payload_json}</script>
<script>
(function() {{
  const DATA = JSON.parse(document.getElementById("herat-data").textContent || "{{}}");
  const cs = DATA.chart_series || {{}};
  const meta = cs.model_meta || {{}};
  const modelIds = Object.keys(meta);
  const state = {{
    horizon: "60m",
    mode: "price",
    fadeMode: "hide",
    faded: new Set(),
    group: Object.keys(DATA.leaderboards || {{}})[0] || "60m",
    patHorizon: "all",
    hoverIdx: -1
  }};

  function drawChart() {{
    const canvas = document.getElementById("cv");
    const dpr = window.devicePixelRatio || 1;
    const rect = canvas.getBoundingClientRect();
    canvas.width = Math.max(300, Math.floor(rect.width * dpr));
    canvas.height = Math.max(260, Math.floor(rect.height * dpr));
    const ctx = canvas.getContext("2d");
    ctx.scale(dpr, dpr);
    const W = rect.width, H = rect.height;
    ctx.clearRect(0, 0, W, H);

    const hBlock = (cs.horizons || {{}})[state.horizon] || {{}};
    const act = state.mode === "price" ? (hBlock.actual_price || []) : (hBlock.actual_bps || []);
    const modDict = state.mode === "price" ? (hBlock.models_price || {{}}) : (hBlock.models_bps || {{}});
    const epochs = cs.epochs || [];
    const n = epochs.length;
    if (!n) return;

    const seriesList = [{{ id: "actual", label: "واقعی هرات", color: "#f8fafc", arr: act, width: 2.2 }}];
    for (const m of modelIds) {{
      if (modDict[m]) seriesList.push({{ id: m, label: (meta[m] || {{}}).label_fa || m, color: (meta[m] || {{}}).color || "#94a3b8", arr: modDict[m], width: 1.7 }});
    }}

    let mn = Infinity, mx = -Infinity;
    for (const s of seriesList) {{
      if (state.faded.has(s.id) && state.fadeMode === "hide") continue;
      for (const v of s.arr) {{
        if (v !== null && Number.isFinite(v)) {{
          if (v < mn) mn = v;
          if (v > mx) mx = v;
        }}
      }}
    }}
    if (!Number.isFinite(mn) || mn === mx) {{ mn = 0; mx = 1; }}
    const padY = (mx - mn) * 0.08;
    mn -= padY; mx += padY;

    const padL = 72, padR = 16, padT = 18, padB = 28;
    const plotW = W - padL - padR, plotH = H - padT - padB;
    const xAt = (i) => padL + (i / Math.max(n - 1, 1)) * plotW;
    const yAt = (v) => padT + (1 - (v - mn) / Math.max(mx - mn, 1e-9)) * plotH;

    ctx.strokeStyle = "#1e293b";
    ctx.fillStyle = "#94a3b8";
    ctx.font = "11px Tahoma, sans-serif";
    for (let g = 0; g <= 5; g++) {{
      const val = mn + (g / 5) * (mx - mn);
      const y = yAt(val);
      ctx.beginPath(); ctx.moveTo(padL, y); ctx.lineTo(W - padR, y); ctx.stroke();
      ctx.fillText(state.mode === "price" ? Math.round(val).toLocaleString("en-US") : val.toFixed(1), 6, y + 4);
    }}

    for (const s of seriesList) {{
      const isFaded = state.faded.has(s.id);
      if (isFaded && state.fadeMode === "hide") continue;
      ctx.save();
      ctx.globalAlpha = isFaded ? 0.12 : 0.92;
      ctx.strokeStyle = s.color;
      ctx.lineWidth = s.width;
      ctx.beginPath();
      let started = false;
      for (let i = 0; i < n; i++) {{
        const v = s.arr[i];
        if (v === null || !Number.isFinite(v)) {{ started = false; continue; }}
        const x = xAt(i), y = yAt(v);
        if (!started) {{ ctx.moveTo(x, y); started = true; }} else ctx.lineTo(x, y);
      }}
      ctx.stroke();
      ctx.restore();
    }}

    if (state.hoverIdx >= 0 && state.hoverIdx < n) {{
      const x = xAt(state.hoverIdx);
      ctx.strokeStyle = "rgba(148,163,184,0.45)";
      ctx.beginPath(); ctx.moveTo(x, padT); ctx.lineTo(x, padT + plotH); ctx.stroke();
      const dt = new Date(epochs[state.hoverIdx] * 1000).toLocaleString("fa-IR", {{ timeZone: "Asia/Tehran" }});
      const parts = [`<b>${{dt}}</b>`];
      for (const s of seriesList) {{
        if (state.faded.has(s.id) && state.fadeMode === "hide") continue;
        const v = s.arr[state.hoverIdx];
        if (v !== null && Number.isFinite(v)) {{
          const txt = state.mode === "price" ? Math.round(v).toLocaleString("en-US") : v.toFixed(1) + " bps";
          parts.push(`<span style="color:${{s.color}}">${{s.label}}: ${{txt}}</span>`);
        }}
      }}
      document.getElementById("hud").innerHTML = parts.join(" · ");
    }}
  }}

  function renderPills() {{
    const box = document.getElementById("pills");
    const items = [{{ id: "actual", label: "واقعی هرات", color: "#f8fafc" }}].concat(
      modelIds.map(m => ({{ id: m, label: (meta[m] || {{}}).label_fa || m, color: (meta[m] || {{}}).color || "#94a3b8" }}))
    );
    box.innerHTML = items.map(it =>
      `<span class="pill ${{state.faded.has(it.id) ? 'faded' : ''}}" data-id="${{it.id}}"><span class="dot" style="background:${{it.color}}"></span>${{it.label}}</span>`
    ).join("");
    box.querySelectorAll(".pill").forEach(el => {{
      el.onclick = () => {{
        const id = el.dataset.id;
        if (state.faded.has(id)) state.faded.delete(id); else state.faded.add(id);
        renderPills(); drawChart();
      }};
    }});
  }}

  function renderLeaderboard() {{
    const tabs = document.getElementById("grp-tabs");
    const grps = Object.keys(DATA.leaderboards || {{}});
    tabs.innerHTML = grps.map(g => `<button class="btn ${{state.group === g ? 'active' : ''}}" data-g="${{g}}">${{g}}</button>`).join("");
    tabs.querySelectorAll("button").forEach(b => {{ b.onclick = () => {{ state.group = b.dataset.g; renderLeaderboard(); }}; }});

    const rows = (DATA.leaderboards || {{}})[state.group] || [];
    const tbl = document.getElementById("lb-tbl");
    tbl.innerHTML = "<thead><tr><th>#</th><th>مدل</th><th>دسته</th><th>MAE (bps)</th><th>MAE (تومان)</th><th>Skill %</th><th>Dir %</th><th>n</th></tr></thead><tbody>" +
      rows.map(r => {{
        const cls = Number(r.skill_pct) > 0 ? "pos" : (Number(r.skill_pct) < 0 ? "neg" : "");
        return `<tr><td>${{r.rank}}</td><td>${{r.label_fa}} (<code>${{r.model}}</code>)</td><td>${{r.kind}}</td>` +
          `<td>${{Number(r.mae_bps).toFixed(2)}}</td><td>${{Math.round(r.mae_toman).toLocaleString("en-US")}}</td>` +
          `<td class="${{cls}}">${{Number(r.skill_pct).toFixed(2)}}%</td><td>${{Number(r.dir_pct).toFixed(1)}}%</td><td>${{r.n}}</td></tr>`;
      }}).join("") + "</tbody>";
  }}

  function renderPatterns() {{
    const rows = (DATA.pattern_discovery || []).filter(r => Number(r.train_n) >= 15 && (state.patHorizon === "all" || r.horizon === state.patHorizon));
    const tbl = document.getElementById("pat-tbl");
    tbl.innerHTML = "<thead><tr><th>الگو</th><th>دسته</th><th>جهت</th><th>افق</th><th>Train n</th><th>Train bps</th><th>Train Dir%</th><th>t-stat</th><th>OOS n</th><th>OOS bps</th><th>OOS Dir%</th><th>پایداری OOS</th></tr></thead><tbody>" +
      rows.map(p => {{
        const c1 = Number(p.train_mean_bps) >= 0 ? "pos" : "neg";
        const c2 = Number(p.oos_mean_bps) >= 0 ? "pos" : "neg";
        return `<tr><td>${{p.title_fa}}</td><td>${{p.category}}</td><td>${{p.expected_side}}</td><td>${{p.horizon}}</td>` +
          `<td>${{p.train_n}}</td><td class="${{c1}}">${{Number(p.train_mean_bps).toFixed(2)}}</td><td>${{Number(p.train_dir_pct).toFixed(1)}}%</td><td>${{Number(p.train_tstat).toFixed(2)}}</td>` +
          `<td>${{p.oos_n}}</td><td class="${{c2}}">${{Number(p.oos_mean_bps).toFixed(2)}}</td><td>${{Number(p.oos_dir_pct).toFixed(1)}}%</td>` +
          `<td class="${{p.held_direction_oos ? 'pos' : 'neg'}}">${{p.held_direction_oos ? 'پایدار ✓' : 'ناپایدار'}}</td></tr>`;
      }}).join("") + "</tbody>";
  }}

  function renderJointV4() {{
    const jv4 = DATA.joint_v4_abshodeh || {{}};
    if (!jv4.available || !(jv4.leaderboard || []).length) return;
    document.getElementById("jv4-card").style.display = "block";
    document.getElementById("jv4-tbl").innerHTML =
      "<thead><tr><th>#</th><th>مدل آب‌شده</th><th>MAE (تومان)</th><th>P95 خطا (تومان)</th><th>Skill %</th><th>Dir %</th><th>n</th></tr></thead><tbody>" +
      jv4.leaderboard.map(r => {{
        const cls = Number(r.skill_pct) > 0 ? "pos" : "neg";
        return `<tr><td>${{r.rank}}</td><td>${{r.label_fa}} (<code>${{r.model}}</code>)</td>` +
          `<td>${{Math.round(r.mae_toman).toLocaleString("en-US")}}</td><td>${{Math.round(r.p95_err_toman).toLocaleString("en-US")}}</td>` +
          `<td class="${{cls}}">${{Number(r.skill_pct).toFixed(2)}}%</td><td>${{Number(r.dir_pct).toFixed(1)}}%</td><td>${{r.n}}</td></tr>`;
      }}).join("") + "</tbody>";
  }}

  document.querySelectorAll("#h-btns .btn").forEach(b => b.onclick = () => {{
    document.querySelectorAll("#h-btns .btn").forEach(x => x.classList.remove("active"));
    b.classList.add("active"); state.horizon = b.dataset.h; drawChart();
  }});
  document.querySelectorAll("#m-btns .btn").forEach(b => b.onclick = () => {{
    document.querySelectorAll("#m-btns .btn").forEach(x => x.classList.remove("active"));
    b.classList.add("active"); state.mode = b.dataset.m; drawChart();
  }});
  document.querySelectorAll("#fade-btns .btn").forEach(b => b.onclick = () => {{
    document.querySelectorAll("#fade-btns .btn").forEach(x => x.classList.remove("active"));
    b.classList.add("active"); state.fadeMode = b.dataset.fade; drawChart();
  }});
  document.querySelectorAll("#preset-btns .btn").forEach(b => b.onclick = () => {{
    document.querySelectorAll("#preset-btns .btn").forEach(x => x.classList.remove("active"));
    b.classList.add("active");
    const p = b.dataset.preset;
    state.faded.clear();
    if (p === "actual") modelIds.forEach(m => state.faded.add(m));
    else if (p === "core") modelIds.filter(m => !["herat_v2_super_ensemble", "herat_patterns_plus_ta_v2_linear", "herat_patterns_only", "ta_v2_only", "ta_v1_baseline"].includes(m)).forEach(m => state.faded.add(m));
    else if (p === "gpu") modelIds.filter(m => !["herat_conv_transformer_gpu", "herat_chronos2_gpu", "herat_v2_super_ensemble", "ta_v1_baseline"].includes(m)).forEach(m => state.faded.add(m));
    renderPills(); drawChart();
  }});
  document.querySelectorAll("#pat-tabs .btn").forEach(b => b.onclick = () => {{
    document.querySelectorAll("#pat-tabs .btn").forEach(x => x.classList.remove("active"));
    b.classList.add("active"); state.patHorizon = b.dataset.ph; renderPatterns();
  }});

  const cv = document.getElementById("cv");
  cv.onmousemove = (e) => {{
    const rect = cv.getBoundingClientRect();
    const epochs = cs.epochs || [];
    if (!epochs.length) return;
    const rel = Math.max(0, Math.min(1, (e.clientX - rect.left - 72) / Math.max(rect.width - 88, 1)));
    state.hoverIdx = Math.round(rel * (epochs.length - 1));
    drawChart();
  }};
  cv.onmouseleave = () => {{ state.hoverIdx = -1; drawChart(); }};
  window.addEventListener("resize", drawChart);

  renderPills(); renderLeaderboard(); renderPatterns(); renderJointV4(); drawChart();
}})();
</script>
</body>
</html>
"""


def write_herat_ta_v2_outputs(
    result: Mapping[str, Any],
    output_dir: str | Path,
) -> dict[str, Path]:
    """Write HTML chart, Markdown report, JSON results, and Parquet predictions."""

    out = Path(output_dir)
    out.mkdir(parents=True, exist_ok=True)
    html_text = render_herat_ta_v2_html(result)
    ok_js, msg_js = validate_embedded_scripts(html_text)
    if not ok_js:
        raise RuntimeError(f"Generated HTML failed JS validation: {msg_js}")

    chart_path = out / "herat_ta_v2_10d_chart.html"
    report_path = out / "herat_ta_v2_10d_report.md"
    json_path = out / "herat_ta_v2_10d_results.json"
    pq_path = out / "predictions_herat_ta_v2_10d.parquet"

    chart_path.write_text(html_text, encoding="utf-8")
    report_path.write_text(render_herat_ta_v2_report_md(result), encoding="utf-8")
    json_path.write_text(
        json.dumps(_jsonable(result), indent=2, ensure_ascii=False), encoding="utf-8"
    )

    cs = result.get("chart_series") or {}
    epochs = cs.get("epochs") or []
    rows_h: list[str] = []
    rows_ep: list[int] = []
    rows_m: list[str] = []
    rows_bps: list[float] = []
    rows_px: list[float] = []
    for h, hb in (cs.get("horizons") or {}).items():
        for m, vals in (hb.get("models_bps") or {}).items():
            px_vals = (hb.get("models_price") or {}).get(m) or []
            for idx, ep in enumerate(epochs):
                rows_h.append(str(h))
                rows_ep.append(int(ep))
                rows_m.append(str(m))
                rows_bps.append(float(vals[idx]) if idx < len(vals) else 0.0)
                rows_px.append(float(px_vals[idx]) if idx < len(px_vals) else 0.0)

    tbl = pa.table(
        {
            "horizon": pa.array(rows_h, type=pa.string()),
            "epoch": pa.array(rows_ep, type=pa.int64()),
            "model": pa.array(rows_m, type=pa.string()),
            "pred_bps": pa.array(rows_bps, type=pa.float64()),
            "pred_price": pa.array(rows_px, type=pa.float64()),
        }
    )
    pq.write_table(tbl, pq_path)
    return {
        "chart": chart_path,
        "report": report_path,
        "results": json_path,
        "parquet": pq_path,
    }
