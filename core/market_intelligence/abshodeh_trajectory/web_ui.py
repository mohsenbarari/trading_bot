"""Standalone dark-mode Persian RTL real-time continuous trajectory chart UI.

Zero external CDN dependencies so it renders instantaneously on restricted networks.
All legends, toggles, and tooltips stay strictly outside or clamped inside bounds
so plotted curves are never obstructed.
"""

from __future__ import annotations

import html


def render_unauthorized_html() -> bytes:
    page = """<!doctype html>
<html lang="fa" dir="rtl">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="color-scheme" content="dark">
<title>نیاز به ورود — مسیر زنده آبشده</title>
<style>
:root {
  color-scheme: dark;
  --bg: #0b1017;
  --panel: #131b26;
  --border: #263447;
  --text: #e6edf6;
  --muted: #93a4bc;
  --accent: #38bdf8;
}
* { box-sizing: border-box; }
body {
  margin: 0;
  min-block-size: 100vh;
  display: grid;
  place-items: center;
  background: var(--bg);
  color: var(--text);
  font-family: system-ui, -apple-system, "Segoe UI", Tahoma, sans-serif;
  padding: 24px;
}
.card {
  max-inline-size: 460px;
  inline-size: 100%;
  background: var(--panel);
  border: 1px solid var(--border);
  border-radius: 16px;
  padding: 28px;
  text-align: center;
  box-shadow: 0 20px 50px rgba(0, 0, 0, 0.45);
}
h1 { margin: 0 0 10px; font-size: 1.25rem; }
p { margin: 0 0 18px; color: var(--muted); line-height: 1.8; font-size: 0.95rem; }
.hint {
  display: inline-block;
  padding: 8px 14px;
  border-radius: 10px;
  background: rgba(56, 189, 248, 0.12);
  border: 1px solid rgba(56, 189, 248, 0.35);
  color: var(--accent);
  font-size: 0.88rem;
}
</style>
</head>
<body>
  <main class="card">
    <h1>دسترسی نیاز به احراز هویت دارد</h1>
    <p>برای مشاهده نمودار زنده پیش‌بینی مسیر ۱۵ دقیقه‌ای آبشده، ابتدا در داشبورد اصلی اپراتور وارد شوید و سپس این صفحه را دوباره باز کنید.</p>
    <div class="hint">کد وضعیت: 401 — نشست معتبر یافت نشد</div>
  </main>
</body>
</html>
"""
    return page.encode("utf-8")


def render_trajectory_dashboard_html(*, base_path: str = "/trajectory") -> bytes:
    """Return self-contained RTL Persian HTML+CSS+JS real-time SSE trajectory chart."""
    safe_base = html.escape(base_path.rstrip("/"))
    page = f"""<!doctype html>
<html lang="fa" dir="rtl">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta name="color-scheme" content="dark">
<title>مسیر زنده ۱۵ دقیقه‌ای آبشده (۱۵ ثانیه‌ای)</title>
<style>
:root {{
  color-scheme: dark;
  --bg: #080d14;
  --surface: #0f1722;
  --surface-2: #162131;
  --border: #233247;
  --text: #e8eef7;
  --muted: #8ea1bb;
  --up: #10b981;
  --up-soft: rgba(16, 185, 129, 0.16);
  --down: #f43f5e;
  --down-soft: rgba(244, 63, 94, 0.16);
  --flat: #f59e0b;
  --flat-soft: rgba(245, 158, 11, 0.16);
  --actual: #38bdf8;
  --hist-pred: #fbbf24;
  --ghost: #a78bfa;
  --hawkes: #2dd4bf;
  --gru: #fb923c;
  --scrollbar-track: #0d141e;
  --scrollbar-thumb: #334763;
  scrollbar-color: var(--scrollbar-thumb) var(--scrollbar-track);
  accent-color: #38bdf8;
}}
@supports not (scrollbar-color: auto) {{
  .table-wrapper {{ scrollbar-width: auto; }}
  .table-wrapper::-webkit-scrollbar {{ width: 10px; height: 10px; }}
  .table-wrapper::-webkit-scrollbar-thumb {{ background: var(--scrollbar-thumb); border-radius: 6px; }}
  .table-wrapper::-webkit-scrollbar-track {{ background: var(--scrollbar-track); }}
}}
* {{ box-sizing: border-box; }}
html, body {{
  margin: 0;
  padding: 0;
  background: radial-gradient(circle at 80% -10%, rgba(56, 189, 248, 0.08), transparent 40%),
              radial-gradient(circle at 10% 10%, rgba(16, 185, 129, 0.06), transparent 36%),
              var(--bg);
  color: var(--text);
  font-family: system-ui, -apple-system, "Segoe UI", Tahoma, "Vazirmatn", sans-serif;
  font-size: 14px;
  line-height: 1.5;
}}
.app {{
  max-inline-size: 1460px;
  margin-inline: auto;
  padding: 14px 16px 28px;
  display: flex;
  flex-direction: column;
  gap: 12px;
}}
.topbar {{
  background: var(--surface);
  border: 1px solid var(--border);
  border-radius: 14px;
  padding: 12px 16px;
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
}}
.brand {{
  display: flex;
  flex-direction: column;
  gap: 3px;
}}
.brand h1 {{
  margin: 0;
  font-size: 1.12rem;
  font-weight: 700;
  letter-spacing: -0.01em;
}}
.brand .sub {{
  font-size: 0.8rem;
  color: var(--muted);
}}
.status-row {{
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px;
}}
.pill {{
  display: inline-flex;
  align-items: center;
  gap: 6px;
  padding: 5px 10px;
  border-radius: 999px;
  background: var(--surface-2);
  border: 1px solid var(--border);
  font-size: 0.78rem;
  color: var(--text);
  white-space: nowrap;
  font-variant-numeric: tabular-nums;
}}
.dot {{
  inline-size: 8px;
  block-size: 8px;
  border-radius: 50%;
  background: var(--muted);
}}
.dot.live {{ background: var(--up); box-shadow: 0 0 8px var(--up); }}
.dot.warn {{ background: var(--flat); box-shadow: 0 0 8px var(--flat); }}
.dot.err {{ background: var(--down); }}
.countdown-track {{
  inline-size: 100%;
  block-size: 3px;
  background: #172334;
  border-radius: 2px;
  overflow: hidden;
  margin-top: 2px;
}}
.countdown-fill {{
  block-size: 100%;
  inline-size: 0%;
  background: linear-gradient(90deg, var(--actual), var(--up));
  transition: inline-size 0.25s linear;
}}
.banner {{
  display: none;
  padding: 10px 14px;
  border-radius: 10px;
  border: 1px solid rgba(245, 158, 11, 0.45);
  background: rgba(245, 158, 11, 0.12);
  color: #fde68a;
  font-size: 0.86rem;
}}
.banner.show {{ display: block; }}
.kpi-grid {{
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(175px, 1fr));
  gap: 10px;
}}
.kpi {{
  background: var(--surface);
  border: 1px solid var(--border);
  border-radius: 12px;
  padding: 11px 14px;
  display: flex;
  flex-direction: column;
  gap: 4px;
}}
.kpi .label {{ font-size: 0.76rem; color: var(--muted); }}
.kpi .val {{
  font-size: 1.18rem;
  font-weight: 700;
  font-variant-numeric: tabular-nums;
}}
.kpi .delta {{
  font-size: 0.8rem;
  color: var(--muted);
  font-variant-numeric: tabular-nums;
}}
.tier-STRONG_UP, .tier-MODERATE_UP {{ color: var(--up); }}
.tier-STRONG_DOWN, .tier-MODERATE_DOWN {{ color: var(--down); }}
.tier-NEUTRAL {{ color: var(--flat); }}
.chart-card {{
  background: var(--surface);
  border: 1px solid var(--border);
  border-radius: 14px;
  padding: 12px 14px 14px;
  display: flex;
  flex-direction: column;
  gap: 10px;
}}
.toolbar {{
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  padding-bottom: 10px;
  border-bottom: 1px solid var(--border);
}}
.controls {{
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px;
}}
.seg {{
  display: inline-flex;
  background: var(--surface-2);
  border: 1px solid var(--border);
  border-radius: 9px;
  padding: 2px;
  gap: 2px;
}}
.seg button {{
  border: 0;
  background: transparent;
  color: var(--muted);
  font: inherit;
  font-size: 0.78rem;
  padding: 5px 10px;
  border-radius: 7px;
  cursor: pointer;
  white-space: nowrap;
}}
.seg button.active {{
  background: #22354f;
  color: var(--text);
  font-weight: 600;
}}
.chk {{
  display: inline-flex;
  align-items: center;
  gap: 6px;
  font-size: 0.78rem;
  color: var(--text);
  background: var(--surface-2);
  border: 1px solid var(--border);
  padding: 5px 10px;
  border-radius: 9px;
  cursor: pointer;
  user-select: none;
}}
.legend {{
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 10px;
  font-size: 0.77rem;
  color: var(--muted);
}}
.leg-item {{
  display: inline-flex;
  align-items: center;
  gap: 6px;
  white-space: nowrap;
}}
.swatch {{
  inline-size: 14px;
  block-size: 3px;
  border-radius: 2px;
}}
.swatch.band {{
  block-size: 10px;
  background: rgba(16, 185, 129, 0.22);
  border: 1px solid rgba(16, 185, 129, 0.55);
}}
.swatch.dashed {{
  background: repeating-linear-gradient(90deg, var(--ghost) 0 4px, transparent 4px 7px);
}}
.pin-pill {{
  display: none;
  align-items: center;
  gap: 6px;
  padding: 4px 10px;
  border-radius: 999px;
  background: rgba(167, 139, 250, 0.16);
  border: 1px solid rgba(167, 139, 250, 0.5);
  color: #ddd6fe;
  font-size: 0.77rem;
  font-variant-numeric: tabular-nums;
}}
.pin-pill.show {{ display: inline-flex; }}
.pin-pill button {{
  border: 0;
  background: transparent;
  color: #ddd6fe;
  cursor: pointer;
  font-size: 0.9rem;
  line-height: 1;
  padding: 0 2px;
}}
.canvas-wrap {{
  position: relative;
  inline-size: 100%;
  block-size: clamp(320px, 50vh, 490px);
  direction: ltr;
}}
canvas#traj-canvas {{
  display: block;
  inline-size: 100%;
  block-size: 100%;
  cursor: crosshair;
}}
#tooltip {{
  position: fixed;
  pointer-events: none;
  z-index: 50;
  display: none;
  min-inline-size: 215px;
  max-inline-size: 290px;
  background: rgba(10, 16, 25, 0.96);
  border: 1px solid #354b6a;
  border-radius: 10px;
  padding: 9px 11px;
  font-size: 0.78rem;
  color: var(--text);
  box-shadow: 0 12px 30px rgba(0, 0, 0, 0.55);
  direction: rtl;
  font-variant-numeric: tabular-nums;
}}
#tooltip .tt-time {{
  font-weight: 700;
  color: var(--actual);
  border-bottom: 1px solid var(--border);
  padding-bottom: 4px;
  margin-bottom: 5px;
}}
#tooltip .tt-row {{
  display: flex;
  justify-content: space-between;
  gap: 12px;
  margin-top: 2px;
}}
.bottom-grid {{
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(330px, 1fr));
  gap: 12px;
}}
.panel {{
  background: var(--surface);
  border: 1px solid var(--border);
  border-radius: 14px;
  padding: 14px 16px;
  display: flex;
  flex-direction: column;
  gap: 10px;
}}
.panel-head {{
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
}}
.panel h2 {{
  margin: 0;
  font-size: 0.96rem;
  font-weight: 700;
}}
.list {{
  display: flex;
  flex-direction: column;
  gap: 8px;
}}
.pat-row {{
  display: flex;
  flex-direction: column;
  gap: 4px;
  padding: 7px 9px;
  background: var(--surface-2);
  border: 1px solid #1d2c40;
  border-radius: 9px;
}}
.pat-top {{
  display: flex;
  justify-content: space-between;
  align-items: center;
  gap: 8px;
  font-size: 0.82rem;
}}
.pat-nums {{
  color: var(--muted);
  font-size: 0.75rem;
  font-variant-numeric: tabular-nums;
  white-space: nowrap;
}}
.bar-bg {{
  block-size: 6px;
  background: #0d1623;
  border-radius: 999px;
  overflow: hidden;
}}
.bar-fill {{
  block-size: 100%;
  border-radius: 999px;
  background: linear-gradient(90deg, var(--actual), var(--up));
}}
.bar-fill.up {{ background: var(--up); }}
.bar-fill.down {{ background: var(--down); }}
.empty-note {{
  color: var(--muted);
  font-size: 0.84rem;
  padding: 10px 0;
}}
.table-wrapper {{
  overflow: auto;
  max-inline-size: 100%;
  container-type: inline-size;
  border-radius: 10px;
  border: 1px solid var(--border);
}}
table.acc {{
  inline-size: 100%;
  border-collapse: separate;
  border-spacing: 0;
  font-size: 0.82rem;
  font-variant-numeric: tabular-nums;
}}
table.acc caption {{
  caption-side: top;
  text-align: right;
  padding: 8px 10px;
  font-size: 0.78rem;
  color: var(--muted);
  background: var(--surface-2);
  border-bottom: 1px solid var(--border);
}}
table.acc thead th {{
  position: sticky;
  inset-block-start: 0;
  z-index: 1;
  background: #182538;
  color: var(--muted);
  font-weight: 600;
  text-align: right;
  padding: 8px 10px;
  border-bottom: 1px solid var(--border);
  white-space: nowrap;
}}
table.acc tbody th {{
  position: sticky;
  inset-inline-start: 0;
  background: var(--surface);
  font-weight: 700;
  text-align: right;
  padding: 8px 10px;
  border-bottom: 1px solid #1b283a;
  white-space: nowrap;
}}
table.acc tbody td {{
  padding: 8px 10px;
  border-bottom: 1px solid #1b283a;
  white-space: nowrap;
}}
@container (width < 500px) {{
  table.acc, table.acc thead, table.acc tbody, table.acc tr, table.acc th, table.acc td {{
    display: block;
  }}
  table.acc thead {{ display: none; }}
  table.acc tr {{
    margin: 8px;
    border: 1px solid var(--border);
    border-radius: 8px;
    overflow: hidden;
  }}
  table.acc tbody th {{
    position: sticky;
    inset-block-start: 0;
    z-index: 2;
    background: var(--surface-2);
  }}
  table.acc {{
    --label-2: "تعداد";
    --label-3: "دقت جهت";
    --label-4: "دقت قوی";
    --label-5: "خطا (bps)";
    --label-6: "IC";
  }}
  table.acc td:nth-child(2)::before {{ content: var(--label-2) ": "; color: var(--muted); }}
  table.acc td:nth-child(3)::before {{ content: var(--label-3) ": "; color: var(--muted); }}
  table.acc td:nth-child(4)::before {{ content: var(--label-4) ": "; color: var(--muted); }}
  table.acc td:nth-child(5)::before {{ content: var(--label-5) ": "; color: var(--muted); }}
  table.acc td:nth-child(6)::before {{ content: var(--label-6) ": "; color: var(--muted); }}
}}
footer.note {{
  font-size: 0.76rem;
  color: var(--muted);
  text-align: center;
  padding-top: 4px;
}}
</style>
</head>
<body data-base="{safe_base}">
<div class="app">
  <header class="topbar">
    <div class="brand">
      <h1>پیش‌بینی زنده مسیر ۱۵ دقیقه‌ای آبشده — گام ۱۵ ثانیه‌ای</h1>
      <div class="sub">موتور مستقل Hawkes + Kalman + Online GRU (بدون وابستگی به V4، هرات یا اونس)</div>
    </div>
    <div class="status-row">
      <span class="pill"><span id="sse-dot" class="dot"></span><span id="sse-text">در حال اتصال…</span></span>
      <span class="pill" id="mkt-pill">وضعیت بازار: —</span>
      <span class="pill" id="lag-pill">تاخیر آفر: —</span>
      <span class="pill" id="lat-pill">پردازش: —</span>
      <span class="pill" id="ver-pill">مدل: —</span>
    </div>
    <div class="countdown-track" title="زمان تا آپدیت ۱۵ ثانیه‌ای بعدی">
      <div id="cd-fill" class="countdown-fill"></div>
    </div>
  </header>

  <div id="status-banner" class="banner" role="status"></div>

  <section class="kpi-grid">
    <div class="kpi">
      <div class="label">قیمت میانی کاغذ فردا (فعلی)</div>
      <div class="val" id="kpi-mid">—</div>
      <div class="delta" id="kpi-time">—</div>
    </div>
    <div class="kpi">
      <div class="label">وضعیت و جهت سیگنال</div>
      <div class="val" id="kpi-tier">—</div>
      <div class="delta" id="kpi-cov">پوشش ۸۰٪ زنده: —</div>
    </div>
    <div class="kpi">
      <div class="label">پیش‌بینی +۱ دقیقه</div>
      <div class="val" id="kpi-1m">—</div>
      <div class="delta" id="kpi-1m-px">—</div>
    </div>
    <div class="kpi">
      <div class="label">پیش‌بینی +۵ دقیقه</div>
      <div class="val" id="kpi-5m">—</div>
      <div class="delta" id="kpi-5m-px">—</div>
    </div>
    <div class="kpi">
      <div class="label">پیش‌بینی +۱۵ دقیقه</div>
      <div class="val" id="kpi-15m">—</div>
      <div class="delta" id="kpi-15m-px">—</div>
    </div>
  </section>

  <section class="chart-card">
    <div class="toolbar">
      <div class="controls">
        <div class="seg" role="group" aria-label="بازه گذشته">
          <button type="button" data-lb="15">۱۵ دقیقه</button>
          <button type="button" data-lb="30" class="active">۳۰ دقیقه</button>
          <button type="button" data-lb="45">۴۵ دقیقه</button>
        </div>
        <div class="seg" role="group" aria-label="واحد محور">
          <button type="button" data-unit="toman" class="active">تومان</button>
          <button type="button" data-unit="bps">تغییر (bps)</button>
        </div>
        <label class="chk"><input type="checkbox" id="chk-trail" checked>پیش‌بینی قبلی برای هر ساعت</label>
        <div class="seg" role="group" aria-label="افق مقایسه گذشته">
          <button type="button" data-trail="1m">۱د</button>
          <button type="button" data-trail="3m">۳د</button>
          <button type="button" data-trail="5m" class="active">۵د</button>
          <button type="button" data-trail="10m">۱۰د</button>
          <button type="button" data-trail="15m">۱۵د</button>
        </div>
        <label class="chk"><input type="checkbox" id="chk-ghost" checked>مسیر شبح (۵ دقیقه قبل)</label>
        <label class="chk"><input type="checkbox" id="chk-split">تفکیک Hawkes / GRU</label>
        <span id="pin-pill" class="pin-pill"><span id="pin-text"></span><button type="button" id="pin-clear" aria-label="حذف مسیر پین‌شده">×</button></span>
      </div>
      <div class="legend" aria-label="راهنمای نمودار">
        <span class="leg-item"><span class="swatch" style="background:var(--actual)"></span>قیمت واقعی</span>
        <span class="leg-item"><span class="swatch" style="background:var(--hist-pred)"></span>پیش‌بینی قبلی همان ساعت</span>
        <span class="leg-item"><span class="swatch" style="background:var(--up)"></span>مسیر P50</span>
        <span class="leg-item"><span class="swatch band"></span>بازه ۸۰٪ (P10–P90)</span>
        <span class="leg-item"><span class="swatch dashed"></span>شبح / پین‌شده</span>
        <span class="leg-item"><span class="swatch" style="background:var(--hawkes)"></span>Hawkes</span>
        <span class="leg-item"><span class="swatch" style="background:var(--gru)"></span>Online GRU</span>
      </div>
    </div>
    <div class="canvas-wrap">
      <canvas id="traj-canvas"></canvas>
    </div>
  </section>

  <section class="bottom-grid">
    <div class="panel">
      <div class="panel-head">
        <h2>الگوهای فعال لحظه‌ای آبشده</h2>
        <span class="pill" id="flow-summary">برآیند: —</span>
      </div>
      <div id="patterns-list" class="list"><div class="empty-note">در حال دریافت…</div></div>
    </div>

    <div class="panel">
      <div class="panel-head">
        <h2>عوامل اصلی جهت مسیر (Hawkes)</h2>
        <span class="pill">افق ۵ تا ۱۵ دقیقه</span>
      </div>
      <div id="drivers-list" class="list"><div class="empty-note">در حال دریافت…</div></div>
    </div>

    <div class="panel">
      <div class="panel-head">
        <h2 id="acc-panel-title">عملکرد زنده تسویه‌شده</h2>
        <div class="seg" role="group" aria-label="بازه عملکرد">
          <button type="button" data-acc="24" class="active">۲۴ ساعت</button>
          <button type="button" data-acc="168">۷ روز</button>
        </div>
      </div>
      <div tabindex="0" role="region" aria-labelledby="acc-table-caption" class="table-wrapper">
        <table class="acc">
          <caption id="acc-table-caption">تسویه کاملاً علی پس از بسته‌شدن هر گام هدف</caption>
          <thead>
            <tr>
              <th scope="col">افق</th>
              <th scope="col">تعداد</th>
              <th scope="col">دقت جهت</th>
              <th scope="col">دقت قوی</th>
              <th scope="col">MAE (bps)</th>
              <th scope="col">IC</th>
            </tr>
          </thead>
          <tbody id="acc-tbody">
            <tr><td colspan="6" style="color:var(--muted)">در حال انتظار برای تسویه اولین پیش‌بینی‌های زنده…</td></tr>
          </tbody>
        </table>
      </div>
      <div class="sub" style="font-size:0.78rem;color:var(--muted)" id="acc-meta">—</div>
    </div>
  </section>

  <footer class="note">تمامی ساعت‌ها به وقت تهران نمایش داده می‌شوند · به‌روزرسانی خودکار هر ۱۵ ثانیه از طریق SSE · با کلیک روی هر نقطه از نمودار گذشته، مسیر کامل ۱۵ دقیقه‌ای پیش‌بینی‌شده در همان ساعت نمایش داده می‌شود</footer>
</div>

<div id="tooltip" role="tooltip"></div>

<script>
(() => {{
  const state = {{
    data: null,
    lookbackMin: 30,
    unit: 'toman',
    showGhost: true,
    showTrail: true,
    trailLead: '5m',
    pinnedForecast: null,
    showSplit: false,
    accWindow: 24,
    hoverX: null,
    hoverY: null,
    lastTickMs: Date.now(),
    animFrom: null,
    animStartMs: 0,
    animDurMs: 360,
    hitPoints: [],
  }};

  const tehranFmt = new Intl.DateTimeFormat('en-GB', {{
    timeZone: 'Asia/Tehran',
    hour: '2-digit', minute: '2-digit', second: '2-digit', hour12: false,
  }});
  const numFmt = new Intl.NumberFormat('en-US', {{ maximumFractionDigits: 0 }});

  const TIER_FA = {{
    STRONG_UP: 'صعود قوی ▲▲',
    MODERATE_UP: 'صعود ملایم ▲',
    NEUTRAL: 'خنثی •',
    MODERATE_DOWN: 'نزول ملایم ▼',
    STRONG_DOWN: 'نزول قوی ▼▼',
  }};
  const MKT_FA = {{
    OPEN: 'باز',
    CLOSED: 'بسته (خارج از ساعت ۰۹–۲۲)',
    STALE: 'تاخیر در آفر جدید',
  }};

  const el = (id) => document.getElementById(id);
  const canvas = el('traj-canvas');
  const ctx = canvas.getContext('2d');
  const tooltip = el('tooltip');

  function fmtToman(v) {{
    if (v == null || !Number.isFinite(v)) return '—';
    return numFmt.format(Math.round(v)) + ' ت';
  }}
  function fmtBps(v) {{
    if (v == null || !Number.isFinite(v)) return '—';
    return (v >= 0 ? '+' : '') + v.toFixed(1) + ' bps';
  }}
  function fmtTime(ep) {{
    if (!ep) return '—';
    return tehranFmt.format(new Date(ep * 1000));
  }}
  function escHtml(s) {{
    return String(s ?? '').replace(/[&<>"']/g, (c) => (
      {{ '&':'&amp;', '<':'&lt;', '>':'&gt;', '"':'&quot;', "'":'&#39;' }}[c]
    ));
  }}

  function setConn(kind, text) {{
    el('sse-dot').className = 'dot ' + kind;
    el('sse-text').textContent = text;
  }}

  function updateUI(payload) {{
    if (!payload) return;
    if (state.data && state.data.trajectory && payload.trajectory && state.data.trajectory.origin_epoch !== payload.trajectory.origin_epoch) {{
      state.animFrom = {{
        p50_bps: state.data.trajectory.p50_bps.slice(),
        p10_bps: state.data.trajectory.p10_bps.slice(),
        p90_bps: state.data.trajectory.p90_bps.slice(),
      }};
      state.animStartMs = performance.now();
    }}
    state.data = payload;
    state.lastTickMs = Date.now();

    const mkt = payload.market_status || 'CLOSED';
    el('mkt-pill').textContent = 'بازار: ' + (MKT_FA[mkt] || mkt);
    el('lag-pill').textContent = 'تاخیر آفر: ' + (payload.offer_lag_sec != null ? payload.offer_lag_sec.toFixed(1) + ' ث' : '—');
    el('lat-pill').textContent = 'پردازش: ' + (payload.step_latency_ms != null ? payload.step_latency_ms.toFixed(2) + ' ms' : '—');
    const ver = (payload.model_meta && payload.model_meta.model_version) || '—';
    el('ver-pill').textContent = 'مدل: ' + ver.replace('abshodeh_traj_', '');

    const banner = el('status-banner');
    if (mkt === 'CLOSED') {{
      banner.classList.add('show');
      banner.textContent = 'بازار آبشده در حال حاضر خارج از ساعت معاملاتی (۰۹:۰۰ تا ۲۲:۰۰ به وقت تهران) است. آخرین سشن باز و جدول عملکرد تسویه‌شده نمایش داده می‌شود.';
    }} else if (mkt === 'STALE') {{
      banner.classList.add('show');
      banner.textContent = 'در ۵ دقیقه گذشته آفر جدیدی از کاغذ فردا ثبت نشده است؛ صدور مسیر جدید تا رسیدن آفر تازه متوقف است.';
    }} else {{
      banner.classList.remove('show');
      banner.textContent = '';
    }}

    const traj = payload.trajectory;
    if (traj && traj.origin_mid_px) {{
      el('kpi-mid').textContent = fmtToman(traj.origin_mid_px);
      el('kpi-time').textContent = 'ساعت تهران: ' + fmtTime(traj.origin_epoch);
      const tEl = el('kpi-tier');
      tEl.textContent = TIER_FA[traj.signal_tier] || traj.signal_tier || '—';
      tEl.className = 'val tier-' + (traj.signal_tier || 'NEUTRAL');

      const acc = state.accWindow === 168 ? payload.accuracy_7d : payload.accuracy_24h;
      el('kpi-cov').textContent = 'پوشش ۸۰٪ زنده: ' + (acc && acc.mean_path_cov80_pct != null ? acc.mean_path_cov80_pct.toFixed(1) + '٪' : '—');

      const setH = (idx, vId, pId) => {{
        const b = traj.p50_bps[idx];
        const px = traj.p50_price[idx];
        const ve = el(vId);
        ve.textContent = fmtBps(b);
        ve.style.color = b > 0.5 ? 'var(--up)' : (b < -0.5 ? 'var(--down)' : 'var(--flat)');
        const diff = px - traj.origin_mid_px;
        el(pId).textContent = fmtToman(px) + ' (' + (diff >= 0 ? '+' : '') + numFmt.format(Math.round(diff)) + ')';
      }};
      setH(3, 'kpi-1m', 'kpi-1m-px');
      setH(19, 'kpi-5m', 'kpi-5m-px');
      setH(59, 'kpi-15m', 'kpi-15m-px');
    }} else {{
      const hist = payload.history_ticks || [];
      if (hist.length > 0) {{
        const last = hist[hist.length - 1];
        el('kpi-mid').textContent = fmtToman(last.mid_px);
        el('kpi-time').textContent = 'آخرین ثبت: ' + fmtTime(last.tick_epoch);
      }}
    }}

    // Patterns list
    const ap = payload.active_patterns || {{}};
    const nf = ap.net_fast_score;
    el('flow-summary').textContent = 'برآیند سریع: ' + (nf != null ? (nf >= 0 ? '+' : '') + nf.toFixed(2) : '—');
    const plist = el('patterns-list');
    const pats = ap.top_patterns || [];
    if (pats.length === 0) {{
      plist.innerHTML = '<div class="empty-note">در لحظه فعلی الگوی فعالی با شدت بالا ثبت نشده است.</div>';
    }} else {{
      const maxI = Math.max(1, ...pats.map((p) => p.intensity_30s || 0));
      plist.innerHTML = pats.map((p) => {{
        const w = Math.min(100, Math.round((p.intensity_30s / maxI) * 100));
        return `<div class="pat-row">
          <div class="pat-top"><span>${{escHtml(p.label_fa)}}</span><span class="pat-nums">۳۰ث: ${{p.intensity_30s.toFixed(2)}} | ۳د: ${{p.intensity_180s.toFixed(2)}}</span></div>
          <div class="bar-bg"><div class="bar-fill" style="inline-size:${{w}}%"></div></div>
        </div>`;
      }}).join('');
    }}

    // Hawkes drivers list
    const dlist = el('drivers-list');
    const drvs = payload.top_drivers || [];
    if (drvs.length === 0) {{
      dlist.innerHTML = '<div class="empty-note">در انتظار داده جدید…</div>';
    }} else {{
      const maxD = Math.max(0.5, ...drvs.map((d) => Math.abs(d.bps_impact || 0)));
      dlist.innerHTML = drvs.map((d) => {{
        const w = Math.min(100, Math.round((Math.abs(d.bps_impact) / maxD) * 100));
        const up = d.bps_impact >= 0;
        return `<div class="pat-row">
          <div class="pat-top"><span>${{escHtml(d.label_fa)}}</span><span class="pat-nums" style="color:${{up ? 'var(--up)' : 'var(--down)'}}">${{fmtBps(d.bps_impact)}}</span></div>
          <div class="bar-bg"><div class="bar-fill ${{up ? 'up' : 'down'}}" style="inline-size:${{w}}%"></div></div>
        </div>`;
      }}).join('');
    }}

    renderAccuracy();
    requestDraw();
  }}

  function renderAccuracy() {{
    const p = state.data;
    if (!p) return;
    const acc = state.accWindow === 168 ? p.accuracy_7d : p.accuracy_24h;
    const tb = el('acc-tbody');
    if (!acc || !acc.horizons || acc.settled_count === 0) {{
      tb.innerHTML = `<tr><td colspan="6" style="color:var(--muted)">هنوز پیش‌بینی تسویه‌شده‌ای در این بازه نیست (در انتظار تسویه: ${{acc ? acc.pending_count : 0}}).</td></tr>`;
      el('acc-meta').textContent = 'در انتظار تکمیل ۱۵ دقیقه از اولین پیش‌بینی‌های زنده…';
      return;
    }}
    const hFa = {{ '1m': '۱ دقیقه', '3m': '۳ دقیقه', '5m': '۵ دقیقه', '10m': '۱۰ دقیقه', '15m': '۱۵ دقیقه' }};
    tb.innerHTML = acc.horizons.map((h) => `<tr>
      <th scope="row">${{hFa[h.horizon] || escHtml(h.horizon)}}</th>
      <td>${{h.n}}</td>
      <td>${{h.hit_rate_pct != null ? h.hit_rate_pct.toFixed(1) + '٪' : '—'}}</td>
      <td>${{h.strong_hit_pct != null ? h.strong_hit_pct.toFixed(1) + '٪ (' + h.strong_n + ')' : '—'}}</td>
      <td>${{h.mae_bps != null ? h.mae_bps.toFixed(2) : '—'}}</td>
      <td>${{h.ic != null ? (h.ic >= 0 ? '+' : '') + h.ic.toFixed(3) : '—'}}</td>
    </tr>`).join('');
    el('acc-meta').textContent = `تسویه‌شده: ${{acc.settled_count}} | در انتظار: ${{acc.pending_count}} | خطای میانگین مسیر: ${{acc.mean_path_rmse_bps != null ? acc.mean_path_rmse_bps.toFixed(2) + ' bps' : '—'}} | پوشش ۸۰٪: ${{acc.mean_path_cov80_pct != null ? acc.mean_path_cov80_pct.toFixed(1) + '٪' : '—'}}`;
  }}

  let rafPending = false;
  function requestDraw() {{
    if (rafPending) return;
    rafPending = true;
    requestAnimationFrame(() => {{
      rafPending = false;
      drawChart();
    }});
  }}

  function drawChart() {{
    const rect = canvas.getBoundingClientRect();
    if (rect.width < 10 || rect.height < 10) return;
    const dpr = Math.min(2.5, window.devicePixelRatio || 1);
    const W = Math.round(rect.width);
    const H = Math.round(rect.height);
    if (canvas.width !== Math.round(W * dpr) || canvas.height !== Math.round(H * dpr)) {{
      canvas.width = Math.round(W * dpr);
      canvas.height = Math.round(H * dpr);
    }}
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    ctx.clearRect(0, 0, W, H);

    const payload = state.data;
    if (!payload) {{
      ctx.fillStyle = '#8ea1bb';
      ctx.font = '14px system-ui, sans-serif';
      ctx.textAlign = 'center';
      ctx.fillText('در حال دریافت داده زنده…', W / 2, H / 2);
      return;
    }}

    const traj = payload.trajectory;
    const histAll = payload.history_ticks || [];
    const anchorEp = traj ? traj.origin_epoch : (histAll.length ? histAll[histAll.length - 1].tick_epoch : Math.floor(Date.now() / 1000));
    const anchorMid = traj ? traj.origin_mid_px : (histAll.length ? histAll[histAll.length - 1].mid_px : 100_000_000);
    const lbSec = state.lookbackMin * 60;
    const minEp = anchorEp - lbSec;
    const maxEp = anchorEp + 900;

    const hist = histAll.filter((t) => t.tick_epoch >= minEp && t.tick_epoch <= anchorEp);
    const toVal = (px) => state.unit === 'bps' ? Math.log(px / anchorMid) * 10000 : px;

    // Smooth morph interpolation when a new 15s trajectory arrives
    let blendT = 1.0;
    if (state.animFrom) {{
      blendT = Math.min(1.0, (performance.now() - state.animStartMs) / state.animDurMs);
      if (blendT < 1.0) requestDraw();
      else state.animFrom = null;
    }}
    const lerpArr = (a, b) => a && b && a.length === b.length
      ? b.map((v, i) => a[i] + (v - a[i]) * (1 - Math.pow(1 - blendT, 3)))
      : b;

    const p50b = traj ? lerpArr(state.animFrom && state.animFrom.p50_bps, traj.p50_bps) : [];
    const p10b = traj ? lerpArr(state.animFrom && state.animFrom.p10_bps, traj.p10_bps) : [];
    const p90b = traj ? lerpArr(state.animFrom && state.animFrom.p90_bps, traj.p90_bps) : [];

    const toYValFromBps = (b) => state.unit === 'bps' ? b : anchorMid * Math.exp(b / 10000);

    // Compute Y bounds across all visible curves
    let yMin = Infinity, yMax = -Infinity;
    const includeY = (v) => {{ if (Number.isFinite(v)) {{ if (v < yMin) yMin = v; if (v > yMax) yMax = v; }} }};
    hist.forEach((t) => includeY(toVal(t.mid_px)));
    includeY(toVal(anchorMid));
    if (traj) {{
      p10b.forEach((b) => includeY(toYValFromBps(b)));
      p90b.forEach((b) => includeY(toYValFromBps(b)));
      if (state.showSplit) {{
        (traj.hawkes_p50_bps || []).forEach((b) => includeY(toYValFromBps(b)));
        (traj.gru_p50_bps || []).forEach((b) => includeY(toYValFromBps(b)));
      }}
    }}
    const trailRaw = (payload.historical_trails && payload.historical_trails[state.trailLead]) || [];
    const trailVis = state.showTrail
      ? trailRaw.filter((row) => row[0] >= minEp && row[0] <= anchorEp)
      : [];
    const trailMap = new Map();
    trailVis.forEach((row) => {{
      trailMap.set(row[0], {{ originEp: row[1], p50px: row[2], p10px: row[3], p90px: row[4] }});
    }});
    const ghost = state.pinnedForecast || (state.showGhost ? payload.ghost_forecast : null);
    if (state.showTrail) {{
      trailVis.forEach((row) => includeY(toVal(row[2])));
    }}
    if (ghost && ghost.p50_price) {{
      ghost.p50_price.forEach((px, i) => {{
        const ep = ghost.origin_epoch + (i + 1) * 15;
        if (ep >= minEp && ep <= maxEp) includeY(toVal(px));
      }});
    }}
    if (!Number.isFinite(yMin) || !Number.isFinite(yMax)) {{
      yMin = -5; yMax = 5;
    }}
    const span = Math.max(state.unit === 'bps' ? 4 : 40000, yMax - yMin);
    const pad = span * 0.14;
    yMin -= pad;
    yMax += pad;

    const mL = 16, mR = 82, mT = 16, mB = 34;
    const pW = Math.max(10, W - mL - mR);
    const pH = Math.max(10, H - mT - mB);
    const xOf = (ep) => mL + ((ep - minEp) / (maxEp - minEp)) * pW;
    const yOf = (v) => mT + (1 - (v - yMin) / (yMax - yMin)) * pH;

    // Subtle background tint for future zone
    const xNow = xOf(anchorEp);
    ctx.fillStyle = 'rgba(16, 185, 129, 0.035)';
    ctx.fillRect(xNow, mT, Math.max(0, mL + pW - xNow), pH);

    // Horizontal grid + Y labels
    ctx.strokeStyle = 'rgba(148, 163, 184, 0.12)';
    ctx.lineWidth = 1;
    ctx.font = '11px system-ui, sans-serif';
    ctx.fillStyle = '#8ea1bb';
    ctx.textAlign = 'left';
    ctx.textBaseline = 'middle';
    const yTicks = 6;
    for (let i = 0; i <= yTicks; i++) {{
      const v = yMin + (i / yTicks) * (yMax - yMin);
      const y = yOf(v);
      ctx.beginPath();
      ctx.moveTo(mL, y);
      ctx.lineTo(mL + pW, y);
      ctx.stroke();
      const lbl = state.unit === 'bps' ? (v >= 0 ? '+' : '') + v.toFixed(1) : numFmt.format(Math.round(v));
      ctx.fillText(lbl, mL + pW + 8, y);
    }}

    // Zero / anchor horizontal line
    const yAnchor = yOf(toVal(anchorMid));
    ctx.save();
    ctx.setLineDash([3, 4]);
    ctx.strokeStyle = 'rgba(232, 238, 247, 0.22)';
    ctx.beginPath();
    ctx.moveTo(mL, yAnchor);
    ctx.lineTo(mL + pW, yAnchor);
    ctx.stroke();
    ctx.restore();

    // Vertical X ticks
    ctx.textAlign = 'center';
    ctx.textBaseline = 'top';
    const stepEp = state.lookbackMin >= 45 ? 600 : 300;
    const firstTick = Math.ceil(minEp / stepEp) * stepEp;
    for (let ep = firstTick; ep <= maxEp; ep += stepEp) {{
      const x = xOf(ep);
      ctx.strokeStyle = 'rgba(148, 163, 184, 0.08)';
      ctx.beginPath();
      ctx.moveTo(x, mT);
      ctx.lineTo(x, mT + pH);
      ctx.stroke();
      const rel = ep - anchorEp;
      const lbl = rel === 0 ? 'الان' : (rel > 0 ? `+${{Math.round(rel / 60)}}m` : fmtTime(ep).slice(0, 5));
      ctx.fillStyle = rel === 0 ? '#e8eef7' : '#8ea1bb';
      ctx.fillText(lbl, x, mT + pH + 8);
    }}

    // Vertical "Now" divider
    ctx.save();
    ctx.setLineDash([5, 5]);
    ctx.strokeStyle = 'rgba(232, 238, 247, 0.45)';
    ctx.lineWidth = 1.25;
    ctx.beginPath();
    ctx.moveTo(xNow, mT);
    ctx.lineTo(xNow, mT + pH);
    ctx.stroke();
    ctx.restore();
    ctx.fillStyle = '#e8eef7';
    ctx.font = 'bold 11px system-ui, sans-serif';
    ctx.textAlign = 'center';
    ctx.textBaseline = 'bottom';
    ctx.fillText('الان', xNow, mT - 2);

    const hitPoints = [];

    // 1. Uncertainty cone P10-P90
    const endTilt = p50b.length ? p50b[p50b.length - 1] : 0;
    const coneColor = endTilt > 0.5 ? [16, 185, 129] : (endTilt < -0.5 ? [244, 63, 94] : [245, 158, 11]);
    if (traj && p10b.length === 60 && p90b.length === 60) {{
      ctx.beginPath();
      ctx.moveTo(xNow, yAnchor);
      for (let i = 0; i < 60; i++) {{
        ctx.lineTo(xOf(anchorEp + (i + 1) * 15), yOf(toYValFromBps(p90b[i])));
      }}
      for (let i = 59; i >= 0; i--) {{
        ctx.lineTo(xOf(anchorEp + (i + 1) * 15), yOf(toYValFromBps(p10b[i])));
      }}
      ctx.closePath();
      const grad = ctx.createLinearGradient(xNow, 0, mL + pW, 0);
      grad.addColorStop(0, `rgba(${{coneColor.join(',')}}, 0.28)`);
      grad.addColorStop(1, `rgba(${{coneColor.join(',')}}, 0.08)`);
      ctx.fillStyle = grad;
      ctx.fill();

      // Thin P10/P90 outlines
      ctx.strokeStyle = `rgba(${{coneColor.join(',')}}, 0.42)`;
      ctx.lineWidth = 1;
      for (const arr of [p90b, p10b]) {{
        ctx.beginPath();
        ctx.moveTo(xNow, yAnchor);
        for (let i = 0; i < 60; i++) {{
          ctx.lineTo(xOf(anchorEp + (i + 1) * 15), yOf(toYValFromBps(arr[i])));
        }}
        ctx.stroke();
      }}
    }}

    // 2. Historical realized prediction line (what the model predicted for each past timestamp)
    if (state.showTrail && trailVis.length > 0) {{
      // Subtle translucent historical P10-P90 envelope per contiguous segment
      let seg = [];
      const flushSeg = () => {{
        if (seg.length < 2) {{ seg = []; return; }}
        ctx.beginPath();
        seg.forEach((r, i) => {{
          const x = xOf(r[0]), y = yOf(toVal(r[4]));
          if (i === 0) ctx.moveTo(x, y); else ctx.lineTo(x, y);
        }});
        for (let i = seg.length - 1; i >= 0; i--) {{
          ctx.lineTo(xOf(seg[i][0]), yOf(toVal(seg[i][3])));
        }}
        ctx.closePath();
        ctx.fillStyle = 'rgba(251, 191, 36, 0.08)';
        ctx.fill();
        seg = [];
      }};
      for (let i = 0; i < trailVis.length; i++) {{
        if (seg.length && (trailVis[i][0] - seg[seg.length - 1][0]) > 60) flushSeg();
        seg.push(trailVis[i]);
      }}
      flushSeg();

      ctx.save();
      ctx.strokeStyle = '#fbbf24';
      ctx.lineWidth = 2.0;
      ctx.lineJoin = 'round';
      ctx.beginPath();
      for (let i = 0; i < trailVis.length; i++) {{
        const r = trailVis[i];
        const x = xOf(r[0]);
        const y = yOf(toVal(r[2]));
        if (i === 0 || (r[0] - trailVis[i - 1][0]) > 60) ctx.moveTo(x, y);
        else ctx.lineTo(x, y);
      }}
      ctx.stroke();
      ctx.restore();
    }}

    // 3. Ghost / click-pinned full 15m past forecast curve
    const ghostMap = new Map();
    if (ghost && ghost.p50_price && ghost.p50_price.length) {{
      const gStartEp = ghost.origin_epoch;
      if (state.pinnedForecast && gStartEp >= minEp && gStartEp <= maxEp) {{
        const gx = xOf(gStartEp);
        ctx.save();
        ctx.setLineDash([3, 3]);
        ctx.strokeStyle = 'rgba(167, 139, 250, 0.55)';
        ctx.lineWidth = 1.2;
        ctx.beginPath();
        ctx.moveTo(gx, mT);
        ctx.lineTo(gx, mT + pH);
        ctx.stroke();
        ctx.restore();
        ctx.fillStyle = '#ddd6fe';
        ctx.font = 'bold 10px system-ui, sans-serif';
        ctx.textAlign = 'center';
        ctx.textBaseline = 'top';
        ctx.fillText('مبدأ ' + fmtTime(gStartEp).slice(0, 5), gx, mT + 4);
      }}
      if (state.pinnedForecast && ghost.p10_price && ghost.p90_price && ghost.p10_price.length === ghost.p90_price.length) {{
        const gPts = [];
        for (let i = 0; i < ghost.p10_price.length; i++) {{
          const ep = gStartEp + (i + 1) * 15;
          if (ep >= minEp && ep <= maxEp) gPts.push({{ ep, p10: ghost.p10_price[i], p90: ghost.p90_price[i] }});
        }}
        if (gPts.length >= 2) {{
          ctx.beginPath();
          gPts.forEach((pt, i) => {{
            const x = xOf(pt.ep), y = yOf(toVal(pt.p90));
            if (i === 0) ctx.moveTo(x, y); else ctx.lineTo(x, y);
          }});
          for (let i = gPts.length - 1; i >= 0; i--) {{
            ctx.lineTo(xOf(gPts[i].ep), yOf(toVal(gPts[i].p10)));
          }}
          ctx.closePath();
          ctx.fillStyle = 'rgba(167, 139, 250, 0.10)';
          ctx.fill();
        }}
      }}
      ctx.save();
      ctx.setLineDash([6, 5]);
      ctx.strokeStyle = '#a78bfa';
      ctx.lineWidth = state.pinnedForecast ? 2.2 : 1.8;
      ctx.beginPath();
      let started = false;
      if (gStartEp >= minEp) {{
        ctx.moveTo(xOf(gStartEp), yOf(toVal(ghost.origin_mid_px)));
        started = true;
      }}
      for (let i = 0; i < ghost.p50_price.length; i++) {{
        const ep = gStartEp + (i + 1) * 15;
        if (ep < minEp || ep > maxEp) continue;
        const px = ghost.p50_price[i];
        ghostMap.set(ep, px);
        if (!started) {{
          ctx.moveTo(xOf(ep), yOf(toVal(px)));
          started = true;
        }} else {{
          ctx.lineTo(xOf(ep), yOf(toVal(px)));
        }}
      }}
      ctx.stroke();
      ctx.restore();
    }}

    // 3. Optional Hawkes / GRU split lines
    if (traj && state.showSplit) {{
      for (const [arr, col] of [[traj.hawkes_p50_bps, '#2dd4bf'], [traj.gru_p50_bps, '#fb923c']]) {{
        if (!arr || !arr.length) continue;
        ctx.strokeStyle = col;
        ctx.lineWidth = 1.4;
        ctx.beginPath();
        ctx.moveTo(xNow, yAnchor);
        for (let i = 0; i < arr.length; i++) {{
          ctx.lineTo(xOf(anchorEp + (i + 1) * 15), yOf(toYValFromBps(arr[i])));
        }}
        ctx.stroke();
      }}
    }}

    // 4. Actual 15s history line
    if (hist.length > 0) {{
      ctx.strokeStyle = '#38bdf8';
      ctx.lineWidth = 2.2;
      ctx.lineJoin = 'round';
      ctx.beginPath();
      hist.forEach((t, i) => {{
        const x = xOf(t.tick_epoch);
        const y = yOf(toVal(t.mid_px));
        if (i === 0) ctx.moveTo(x, y);
        else ctx.lineTo(x, y);
        hitPoints.push({{
          kind: 'actual', ep: t.tick_epoch, x, y,
          px: t.mid_px, bps: Math.log(t.mid_px / anchorMid) * 10000,
          ghostPx: ghostMap.get(t.tick_epoch) ?? null,
        }});
      }});
      if (traj && hist[hist.length - 1].tick_epoch < anchorEp) {{
        ctx.lineTo(xNow, yAnchor);
      }}
      ctx.stroke();
    }}

    // 5. Continuous future P50 curve
    if (traj && p50b.length === 60) {{
      ctx.save();
      ctx.strokeStyle = `rgb(${{coneColor.join(',')}})`;
      ctx.lineWidth = 2.8;
      ctx.shadowColor = `rgba(${{coneColor.join(',')}}, 0.55)`;
      ctx.shadowBlur = 10;
      ctx.lineJoin = 'round';
      ctx.beginPath();
      ctx.moveTo(xNow, yAnchor);
      for (let i = 0; i < 60; i++) {{
        const ep = anchorEp + (i + 1) * 15;
        const x = xOf(ep);
        const y = yOf(toYValFromBps(p50b[i]));
        ctx.lineTo(x, y);
        hitPoints.push({{
          kind: 'pred', ep, x, y,
          relSec: (i + 1) * 15,
          p50b: p50b[i], p10b: p10b[i], p90b: p90b[i],
          p50px: anchorMid * Math.exp(p50b[i] / 10000),
          p10px: anchorMid * Math.exp(p10b[i] / 10000),
          p90px: anchorMid * Math.exp(p90b[i] / 10000),
          ghostPx: ghostMap.get(ep) ?? null,
        }});
      }}
      ctx.stroke();
      ctx.restore();
    }}

    // Anchor dot
    ctx.fillStyle = '#ffffff';
    ctx.strokeStyle = '#38bdf8';
    ctx.lineWidth = 2.5;
    ctx.beginPath();
    ctx.arc(xNow, yAnchor, 4.5, 0, Math.PI * 2);
    ctx.fill();
    ctx.stroke();

    state.hitPoints = hitPoints;

    // Crosshair + smart clamped tooltip
    if (state.hoverX != null && hitPoints.length > 0 && state.hoverX >= mL && state.hoverX <= mL + pW) {{
      let best = hitPoints[0], bd = Infinity;
      for (const hp of hitPoints) {{
        const d = Math.abs(hp.x - state.hoverX);
        if (d < bd) {{ bd = d; best = hp; }}
      }}
      if (bd <= 28) {{
        ctx.save();
        ctx.setLineDash([3, 3]);
        ctx.strokeStyle = 'rgba(232, 238, 247, 0.35)';
        ctx.lineWidth = 1;
        ctx.beginPath();
        ctx.moveTo(best.x, mT);
        ctx.lineTo(best.x, mT + pH);
        ctx.stroke();
        ctx.restore();

        ctx.fillStyle = best.kind === 'actual' ? '#38bdf8' : `rgb(${{coneColor.join(',')}})`;
        ctx.beginPath();
        ctx.arc(best.x, best.y, 4.5, 0, Math.PI * 2);
        ctx.fill();

        let htmlStr = `<div class="tt-time">${{fmtTime(best.ep)}} ${{best.kind === 'pred' ? '(+' + Math.floor(best.relSec / 60) + ':' + String(best.relSec % 60).padStart(2, '0') + ')' : '(واقعی)'}}</div>`;
        if (best.kind === 'actual') {{
          htmlStr += `<div class="tt-row"><span>قیمت واقعی</span><strong>${{fmtToman(best.px)}}</strong></div>`;
          htmlStr += `<div class="tt-row"><span>نسبت به الان</span><span>${{fmtBps(best.bps)}}</span></div>`;
          const tr = trailMap.get(best.ep);
          if (tr) {{
            const ty = yOf(toVal(tr.p50px));
            ctx.save();
            ctx.setLineDash([2, 3]);
            ctx.strokeStyle = 'rgba(251, 191, 36, 0.7)';
            ctx.lineWidth = 1.2;
            ctx.beginPath();
            ctx.moveTo(best.x, best.y);
            ctx.lineTo(best.x, ty);
            ctx.stroke();
            ctx.restore();
            ctx.fillStyle = '#fbbf24';
            ctx.strokeStyle = '#080d14';
            ctx.lineWidth = 1.5;
            ctx.beginPath();
            ctx.arc(best.x, ty, 4.2, 0, Math.PI * 2);
            ctx.fill();
            ctx.stroke();

            const diffPx = best.px - tr.p50px;
            const diffBps = Math.log(best.px / tr.p50px) * 10000;
            const inCone = best.px >= tr.p10px && best.px <= tr.p90px;
            const leadFa = {{ '1m':'۱د', '3m':'۳د', '5m':'۵د', '10m':'۱۰د', '15m':'۱۵د' }}[state.trailLead] || state.trailLead;
            htmlStr += `<div class="tt-row" style="color:var(--hist-pred);margin-top:4px;border-top:1px solid var(--border);padding-top:4px"><span>پیش‌بینی (${{leadFa}} قبل · ${{fmtTime(tr.originEp).slice(0,5)}})</span><strong>${{fmtToman(tr.p50px)}}</strong></div>`;
            htmlStr += `<div class="tt-row"><span>اختلاف واقعی با پیش‌بینی</span><span style="color:${{diffPx >= 0 ? 'var(--up)' : 'var(--down)'}}">${{(diffPx >= 0 ? '+' : '') + numFmt.format(Math.round(diffPx))}} ت (${{fmtBps(diffBps)}})</span></div>`;
            htmlStr += `<div class="tt-row"><span>بازه قبلی (P10–P90)</span><span>${{numFmt.format(Math.round(tr.p10px))}} تا ${{numFmt.format(Math.round(tr.p90px))}}</span></div>`;
            htmlStr += `<div class="tt-row"><span>وضعیت بازه ۸۰٪</span><span style="color:${{inCone ? 'var(--up)' : 'var(--down)'}}">${{inCone ? '✓ داخل بازه ۸۰٪' : '✗ خارج از بازه'}}</span></div>`;
          }}
        }} else {{
          htmlStr += `<div class="tt-row"><span>میانه (P50)</span><strong>${{fmtToman(best.p50px)}}</strong></div>`;
          htmlStr += `<div class="tt-row"><span>تغییر (P50)</span><span>${{fmtBps(best.p50b)}}</span></div>`;
          htmlStr += `<div class="tt-row"><span>کف P10</span><span>${{fmtToman(best.p10px)}}</span></div>`;
          htmlStr += `<div class="tt-row"><span>سقف P90</span><span>${{fmtToman(best.p90px)}}</span></div>`;
        }}
        if (best.ghostPx != null && ghost) {{
          const gLbl = state.pinnedForecast ? 'مسیر پین‌شده از ' + fmtTime(ghost.origin_epoch).slice(0, 5) : 'شبح ۵د قبل';
          const gDiff = best.kind === 'actual' ? ` (${{(best.px - best.ghostPx >= 0 ? '+' : '') + numFmt.format(Math.round(best.px - best.ghostPx))}} ت)` : '';
          htmlStr += `<div class="tt-row" style="color:var(--ghost)"><span>${{gLbl}}</span><span>${{fmtToman(best.ghostPx)}}${{gDiff}}</span></div>`;
        }}
        tooltip.innerHTML = htmlStr;
        tooltip.style.display = 'block';
        const tw = tooltip.offsetWidth || 230;
        const th = tooltip.offsetHeight || 110;
        const cx = rect.left + best.x;
        const cy = rect.top + best.y;
        let left = cx + 14;
        if (left + tw > window.innerWidth - 10) left = cx - tw - 14;
        left = Math.max(10, left);
        let top = cy - th / 2;
        top = Math.max(10, Math.min(window.innerHeight - th - 10, top));
        tooltip.style.left = left + 'px';
        tooltip.style.top = top + 'px';
        return;
      }}
    }}
    tooltip.style.display = 'none';
  }}

  // Countdown bar
  setInterval(() => {{
    const elapsed = (Date.now() - state.lastTickMs) / 1000;
    const pct = Math.min(100, Math.max(0, (elapsed / 15) * 100));
    el('cd-fill').style.inlineSize = pct + '%';
  }}, 250);

  // Events
  canvas.addEventListener('pointermove', (e) => {{
    const r = canvas.getBoundingClientRect();
    state.hoverX = e.clientX - r.left;
    state.hoverY = e.clientY - r.top;
    requestDraw();
  }});
  canvas.addEventListener('pointerleave', () => {{
    state.hoverX = null;
    state.hoverY = null;
    tooltip.style.display = 'none';
    requestDraw();
  }});
  window.addEventListener('resize', requestDraw);

  document.querySelectorAll('[data-lb]').forEach((btn) => btn.addEventListener('click', () => {{
    document.querySelectorAll('[data-lb]').forEach((b) => b.classList.remove('active'));
    btn.classList.add('active');
    state.lookbackMin = Number(btn.dataset.lb);
    requestDraw();
  }}));
  document.querySelectorAll('[data-unit]').forEach((btn) => btn.addEventListener('click', () => {{
    document.querySelectorAll('[data-unit]').forEach((b) => b.classList.remove('active'));
    btn.classList.add('active');
    state.unit = btn.dataset.unit;
    requestDraw();
  }}));
  document.querySelectorAll('[data-acc]').forEach((btn) => btn.addEventListener('click', () => {{
    document.querySelectorAll('[data-acc]').forEach((b) => b.classList.remove('active'));
    btn.classList.add('active');
    state.accWindow = Number(btn.dataset.acc);
    renderAccuracy();
    if (state.data) {{
      const acc = state.accWindow === 168 ? state.data.accuracy_7d : state.data.accuracy_24h;
      el('kpi-cov').textContent = 'پوشش ۸۰٪ زنده: ' + (acc && acc.mean_path_cov80_pct != null ? acc.mean_path_cov80_pct.toFixed(1) + '٪' : '—');
    }}
  }}));
  el('chk-ghost').addEventListener('change', (e) => {{ state.showGhost = e.target.checked; requestDraw(); }});
  el('chk-trail').addEventListener('change', (e) => {{ state.showTrail = e.target.checked; requestDraw(); }});
  el('chk-split').addEventListener('change', (e) => {{ state.showSplit = e.target.checked; requestDraw(); }});
  document.querySelectorAll('[data-trail]').forEach((btn) => btn.addEventListener('click', () => {{
    document.querySelectorAll('[data-trail]').forEach((b) => b.classList.remove('active'));
    btn.classList.add('active');
    state.trailLead = btn.dataset.trail;
    requestDraw();
  }}));
  el('pin-clear').addEventListener('click', () => {{
    state.pinnedForecast = null;
    el('pin-pill').classList.remove('show');
    requestDraw();
  }});
  canvas.addEventListener('click', async (e) => {{
    if (!state.hitPoints.length) return;
    const r = canvas.getBoundingClientRect();
    const mx = e.clientX - r.left;
    let best = null, bd = Infinity;
    for (const hp of state.hitPoints) {{
      if (hp.kind !== 'actual') continue;
      const d = Math.abs(hp.x - mx);
      if (d < bd) {{ bd = d; best = hp; }}
    }}
    if (!best || bd > 24) return;
    try {{
      const res = await fetch(`./api/forecast?origin_epoch=${{best.ep}}`, {{ credentials: 'same-origin', cache: 'no-store' }});
      if (res.ok) {{
        const fc = await res.json();
        state.pinnedForecast = fc;
        el('pin-text').textContent = 'مسیر پین‌شده از ' + fmtTime(fc.origin_epoch);
        el('pin-pill').classList.add('show');
        requestDraw();
      }} else if (res.status === 404) {{
        el('pin-text').textContent = 'برای ' + fmtTime(best.ep) + ' پیش‌بینی ثبت نشده است';
        el('pin-pill').classList.add('show');
        setTimeout(() => {{
          if (!state.pinnedForecast) el('pin-pill').classList.remove('show');
        }}, 2500);
      }}
    }} catch {{}}
  }});

  async function fetchInitial() {{
    try {{
      const res = await fetch('./api/state', {{ credentials: 'same-origin', cache: 'no-store' }});
      if (res.status === 401) {{ setConn('err', 'نیاز به ورود'); return; }}
      if (!res.ok) throw new Error('HTTP ' + res.status);
      updateUI(await res.json());
    }} catch (err) {{
      setConn('warn', 'خطای دریافت اولیه');
    }}
  }}

  function connectSSE() {{
    const es = new EventSource('./api/stream');
    es.addEventListener('open', () => setConn('live', 'متصل زنده (SSE)'));
    es.addEventListener('snapshot', (ev) => {{
      setConn('live', 'متصل زنده (SSE)');
      try {{ updateUI(JSON.parse(ev.data)); }} catch {{}}
    }});
    es.addEventListener('tick', (ev) => {{
      setConn('live', 'متصل زنده (SSE)');
      try {{ updateUI(JSON.parse(ev.data)); }} catch {{}}
    }});
    es.addEventListener('error', () => {{
      setConn('warn', 'در حال اتصال مجدد…');
    }});
  }}

  fetchInitial();
  connectSSE();
}})();
</script>
</body>
</html>
"""
    return page.encode("utf-8")
