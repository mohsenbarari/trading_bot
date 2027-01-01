"""Pure-stdlib Telegram Bot API publisher for HIGH news & Gemini 4 Neon XAU briefs.

Never touches production Telethon user sessions: sends read-only formatted
Persian alerts exclusively via an independent Telegram Bot token & channel ID
configured via env or `.news_ai.env` (`NEWS_TG_BOT_TOKEN`, `NEWS_TG_CHANNEL_ID`).
Deduplicates strictly via `telegram_sent_epoch` in SQLite.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import html
import json
import os
from pathlib import Path
import re
import sqlite3
import time
from typing import Any, Callable, Mapping
import urllib.error
import urllib.request

from core.market_intelligence.news_intel import (
    CALENDAR_SOURCE,
    DEFAULT_NEWS_DB,
    DEFAULT_NEWS_ENV_PATH,
    DEFAULT_OHLCV_DB,
    DEFAULT_ROLLUP_BAR_SEC,
    EVENT_THEMES,
    OFFICIAL_FAST_TRACK_SOURCES,
    SOURCE_BY_ID,
    _extract_concept_tokens,
    _lookup_closed_rollup_bar,
    _should_merge_clusters,
    _split_gnews_publisher,
    _tokenize_for_dedup,
    compute_theme_sensitivity_table,
    infer_event_theme,
    is_cluster_corroborated,
)
from core.market_intelligence.vip_telegram_publisher import (
    DISPATCH_BLOCKING_STATUSES,
    ensure_telegram_dispatches_schema,
)

TEHRAN_TZ = timezone(timedelta(hours=3, minutes=30))
DEFAULT_HTTP_TIMEOUT_SEC = 12
MAX_HIGH_NEWS_PER_CYCLE = 4
HIGH_NEWS_MAX_AGE_SEC = 4 * 3600
TELEGRAM_DEDUP_LOOKBACK_SEC = 18 * 3600
TELEGRAM_STORY_UPDATE_MIN_GAP_SEC = 3600
XAU_ROUTINE_SEND_INTERVAL_SEC = 4 * 3600
XAU_EVENT_TELEGRAM_COOLDOWN_SEC = 5400

MARKET_CONFIRM_MIN_WAIT_SEC = 15 * 60
MARKET_CONFIRM_MAX_WAIT_SEC = 25 * 60
CORROBORATION_MAX_WAIT_SEC = 2 * 3600

_LEGACY_SOURCE_LABELS_FA: dict[str, str] = {
    "rss_donya": "دنیای اقتصاد",
    "rss_ecoiran": "اکوایران",
    "rss_irna_eco": "ایرنا اقتصادی",
    "rss_irna_pol": "ایرنا سیاسی",
    "rss_isna_eco": "ایسنا اقتصادی",
    "rss_isna_pol": "ایسنا سیاسی",
}
MARKET_CONFIRM_THRESH_BPS: dict[str, float] = {
    "XAUUSD": 25.0,
    "ABSHODEH_PAPER_TOMORROW": 40.0,
    "USDT_IRT": 40.0,
    "HERAT_PAPER_TOMORROW": 40.0,
}

_CONFIRM_SYMBOL_LABEL_FA: dict[str, str] = {
    "XAUUSD": "اونس جهانی",
    "ABSHODEH_PAPER_TOMORROW": "آبشده تهران",
    "USDT_IRT": "تتر",
    "HERAT_PAPER_TOMORROW": "دلار هرات",
}

_FA_DIGITS_MAP = str.maketrans("0123456789", "۰۱۲۳۴۵۶۷۸۹")
_PREVIEW_CHATTER_PATTERNS: tuple[str, ...] = (
    "در آستانه تصمیم",
    "پیش از تصمیم",
    "ahead of",
    "brace for",
    "braces for",
    "in focus",
    "awaits ",
    "await ",
)
_CATEGORY_WHY_FALLBACK_FA = {
    "FED_MACRO": "سیاست پولی، نرخ بهره و تصمیمات بانک‌های مرکزی بزرگ (فدرال رزرو، BoJ، ECB، BoE، PBOC، SNB و BoC) مستقیماً بازده اوراق، دلار و جذابیت اونس جهانی طلا را تغییر می‌دهد.",
    "EQUITY_MARKETS": "شوک‌ها و جابه‌جایی‌های سنگین در بورس‌های بزرگ سهام جهانی (S&P 500، Nasdaq، Nikkei، DAX، FTSE و شاخص‌های چین) اشتهای ریسک و جریان نقدینگی به پناهگاه امن طلا را تغییر می‌دهد.",
    "METALS_EXCHANGE": "تحولات بورس فلزات جهانی (COMEX، LBMA، LME و بورس طلای شانگهای)، جریان ETFها و ذخایر بانک‌های مرکزی مستقیماً عرضه، تقاضا و مومنتوم طلا را جهت‌دهی می‌کند.",
    "ENERGY_COMMODITIES": "نوسانات بورس انرژی، نفت خام (Brent/WTI)، گاز طبیعی و تصمیمات OPEC+/EIA مستقیماً از مسیر انتظارات تورمی و ریسک ژئوپلیتیکی بر نرخ بهره و قیمت طلا اثر می‌گذارد.",
    "GEOPOLITICS": "تشدید یا کاهش تنش‌های ژئوپلیتیکی و ریسک تنگه هرمز مستقیماً تقاضای پناهگاه امن اونس جهانی و انتظارات ریسک دلار تهران/هرات را جابه‌جا می‌کند.",
    "GOLD_FLOW": "جریان نقدینگی ETFها، بانک‌های مرکزی و قراردادهای طلا جهت مومنتوم میان‌مدت اونس جهانی را شکل می‌دهد.",
    "IRAN_FX_POLICY": "تصمیمات ارزی و مداخله بانک مرکزی مستقیماً عرضه ارز، انتظارات تورمی و نرخ دلار هرات/تتر را تحت تاثیر قرار می‌دهد.",
    "IRAN_GOLD_BAZAAR": "تعطیلی یا محدودیت معاملات فیزیکی بازار طلای تهران باعث افت نقدشوندگی، افزایش ریسک حباب و شکاف قیمتی در آبشده می‌شود.",
    "OTHER": "این رویداد می‌تواند نوسان کوتاه‌مدت در بازارهای ارز و طلا ایجاد کند.",
}


def _fa_digits(text: str) -> str:
    return str(text or "").translate(_FA_DIGITS_MAP)


def _format_sources_fa(
    source_ids_json: Any,
    title: str,
    mention_count: int = 1,
    gnews_publisher: str = "",
) -> str:
    try:
        srcs = json.loads(str(source_ids_json or "[]"))
    except json.JSONDecodeError:
        srcs = []
    labels: list[str] = []
    pub_hint = str(gnews_publisher or "").strip()
    if not pub_hint:
        _, pub_hint = _split_gnews_publisher(str(title or ""))
    for sid in srcs:
        sid_str = str(sid or "").strip()
        if not sid_str:
            continue
        if sid_str == CALENDAR_SOURCE.source_id:
            label = CALENDAR_SOURCE.title_fa
        elif sid_str.startswith("rss_gnews_") and pub_hint:
            label = f"خبرگزاری {pub_hint}"
        elif sid_str.startswith("rss_gnews_radar_"):
            label = "رادار تقویم و خبر جهانی"
        elif sid_str in SOURCE_BY_ID:
            label = SOURCE_BY_ID[sid_str].title_fa
        elif sid_str in _LEGACY_SOURCE_LABELS_FA:
            label = _LEGACY_SOURCE_LABELS_FA[sid_str]
        else:
            label = sid_str
        if label not in labels:
            labels.append(label)
    src_txt = "، ".join(labels[:4]) or "منبع خبری"
    if int(mention_count or 1) > 1:
        src_txt = f"{src_txt} ({_fa_digits(str(int(mention_count)))} گزارش هم‌سو)"
    return src_txt


def classify_telegram_delivery_mode(
    row: Mapping[str, Any],
    theme_stats: Mapping[str, Mapping[str, Any]] | None = None,
) -> str:
    """Return `'SEND_IMMEDIATE'`, `'WAIT_CORROBORATION'`, `'WAIT_MARKET_CONFIRM'`, or `'SKIP_LOW_IMPACT'`."""

    rel_str = str(row.get("relevance") or "").upper()
    raw_tg = row.get("telegram_worthy")
    tg_flag_true = "telegram_worthy" in row and raw_tg is not None and int(raw_tg or 0) == 1
    tg_flag_false = "telegram_worthy" in row and raw_tg is not None and int(raw_tg or 0) == 0
    if tg_flag_false:
        return "SKIP_LOW_IMPACT"
    cat_upper = str(row.get("category") or "OTHER").strip().upper()
    global_exchange_medium = (
        rel_str == "MEDIUM"
        and tg_flag_true
        and cat_upper in ("FED_MACRO", "EQUITY_MARKETS", "METALS_EXCHANGE", "ENERGY_COMMODITIES", "GOLD_FLOW", "GEOPOLITICS")
    )
    if rel_str != "HIGH" and not global_exchange_medium:
        return "SKIP_LOW_IMPACT"
    ev_status = str(row.get("event_status") or "").strip().upper()
    if ev_status in ("DENIED", "CANCELLED"):
        return "SKIP_LOW_IMPACT"
    if row.get("canonical_cluster_id") is not None:
        return "SKIP_LOW_IMPACT"
    novelty = str(row.get("novelty") or "NEW_CATALYST").upper()
    if novelty not in ("NEW_CATALYST", "MATERIAL_UPDATE"):
        return "SKIP_LOW_IMPACT"

    is_bazaar = bool(row.get("is_bazaar_policy"))
    imp = float(row.get("impact_magnitude") or 0.0)
    conf = float(row.get("confidence") or 0.0)
    src_json = str(row.get("source_ids_json") or "")
    if not is_bazaar and "macro_calendar_sidecar" not in src_json:
        title_low = str(row.get("canonical_title") or "").lower()
        if any(pat in title_low for pat in _PREVIEW_CHATTER_PATTERNS):
            return "SKIP_LOW_IMPACT"

    if is_bazaar and imp >= 0.55:
        return "SEND_IMMEDIATE"

    raw_theme = str(row.get("event_theme") or "").strip().upper()
    if raw_theme in EVENT_THEMES and raw_theme != "OTHER_THEME":
        theme = raw_theme
    else:
        theme = infer_event_theme(
            str(row.get("canonical_title") or ""),
            str(row.get("canonical_body") or ""),
            str(row.get("category") or "OTHER"),
        )
    esc = str(row.get("escalation_level") or "ROUTINE_IN_REGIME").upper()
    theme_info = (theme_stats or {}).get(theme) or {}
    is_habituated = bool(theme_info.get("is_habituated", False))
    surp = (
        float(row["market_surprise_score"])
        if ("market_surprise_score" in row and row["market_surprise_score"] is not None)
        else imp
    )

    is_global_pillar = cat_upper in (
        "FED_MACRO",
        "EQUITY_MARKETS",
        "METALS_EXCHANGE",
        "ENERGY_COMMODITIES",
        "GOLD_FLOW",
    )
    if esc in ("REGIME_SHIFT", "DE_ESCALATION_SHIFT"):
        min_imp = 0.60 if is_global_pillar else 0.70
        min_conf = 0.62 if is_global_pillar else 0.70
        if not tg_flag_false and imp >= min_imp and conf >= min_conf:
            return "SEND_IMMEDIATE" if is_cluster_corroborated(row) else "WAIT_CORROBORATION"
        return "SKIP_LOW_IMPACT"

    if is_habituated:
        if imp >= 0.65 and conf >= 0.70:
            return "WAIT_MARKET_CONFIRM" if is_cluster_corroborated(row) else "WAIT_CORROBORATION"
        return "SKIP_LOW_IMPACT"

    if is_global_pillar:
        if not tg_flag_false and imp >= 0.60 and conf >= 0.62 and surp >= 0.45:
            return "SEND_IMMEDIATE" if is_cluster_corroborated(row) else "WAIT_CORROBORATION"
    elif not tg_flag_false and imp >= 0.70 and conf >= 0.70 and surp >= 0.60:
        return "SEND_IMMEDIATE" if is_cluster_corroborated(row) else "WAIT_CORROBORATION"
    return "SKIP_LOW_IMPACT"


def is_telegram_worthy_news(row: Mapping[str, Any]) -> bool:
    """Backward-compatible wrapper returning True for immediate Telegram catalysts."""

    return classify_telegram_delivery_mode(row, {}) == "SEND_IMMEDIATE"


def check_live_market_reaction(
    published_epoch: int,
    domain: str,
    *,
    ohlcv_db_path: Path | str = DEFAULT_OHLCV_DB,
    now_epoch: int,
) -> dict[str, Any]:
    """Check strictly causal closed 5m OHLCV price movement after news release."""

    elapsed = max(0, int(now_epoch) - int(published_epoch))
    if elapsed < MARKET_CONFIRM_MIN_WAIT_SEC:
        return {
            "decision": "WAIT",
            "best_symbol": None,
            "best_bps": 0.0,
            "elapsed_sec": elapsed,
        }

    ohlcv_p = Path(ohlcv_db_path)
    if not ohlcv_p.exists():
        return {
            "decision": "WAIT" if elapsed < MARKET_CONFIRM_MAX_WAIT_SEC else "NO_REACTION",
            "best_symbol": None,
            "best_bps": 0.0,
            "elapsed_sec": elapsed,
        }

    try:
        ohlcv_conn = sqlite3.connect(f"file:{ohlcv_p}?mode=ro", uri=True)
    except sqlite3.Error:
        return {
            "decision": "WAIT" if elapsed < MARKET_CONFIRM_MAX_WAIT_SEC else "NO_REACTION",
            "best_symbol": None,
            "best_bps": 0.0,
            "elapsed_sec": elapsed,
        }

    symbols = (
        ("XAUUSD", "ABSHODEH_PAPER_TOMORROW")
        if str(domain or "GLOBAL").upper() == "GLOBAL"
        else ("ABSHODEH_PAPER_TOMORROW", "USDT_IRT", "HERAT_PAPER_TOMORROW", "XAUUSD")
    )
    best_sym: str | None = None
    best_bps = 0.0
    best_ratio = 0.0
    confirmed_sym: str | None = None
    confirmed_bps = 0.0
    try:
        for sym in symbols:
            orig = _lookup_closed_rollup_bar(
                ohlcv_conn,
                series_code=sym,
                as_of_epoch=int(published_epoch),
                min_bar_epoch=int(published_epoch) - 12 * 3600,
            )
            if orig is None:
                continue
            curr = _lookup_closed_rollup_bar(
                ohlcv_conn,
                series_code=sym,
                as_of_epoch=int(now_epoch),
                min_bar_epoch=int(orig[0]) + DEFAULT_ROLLUP_BAR_SEC,
            )
            if curr is None:
                continue
            ret_bps = (float(curr[1]) - float(orig[1])) / float(orig[1]) * 10000.0
            thresh = MARKET_CONFIRM_THRESH_BPS.get(sym, 40.0)
            ratio = abs(ret_bps) / max(1.0, thresh)
            if ratio > best_ratio:
                best_ratio = ratio
                best_sym = sym
                best_bps = round(ret_bps, 1)
            if abs(ret_bps) >= thresh and confirmed_sym is None:
                confirmed_sym = sym
                confirmed_bps = round(ret_bps, 1)
    finally:
        ohlcv_conn.close()

    if confirmed_sym is not None:
        return {
            "decision": "CONFIRMED",
            "best_symbol": confirmed_sym,
            "best_bps": confirmed_bps,
            "elapsed_sec": elapsed,
        }
    if elapsed < MARKET_CONFIRM_MAX_WAIT_SEC:
        return {
            "decision": "WAIT",
            "best_symbol": best_sym,
            "best_bps": best_bps,
            "elapsed_sec": elapsed,
        }
    return {
        "decision": "NO_REACTION",
        "best_symbol": best_sym,
        "best_bps": best_bps,
        "elapsed_sec": elapsed,
    }

_DIR_LABEL_FA = {
    "BULLISH": "📈 صعودی",
    "BEARISH": "📉 نزولی",
    "NEUTRAL": "➖ خنثی",
    "UNCERTAIN": "⚠️ نامطمئن",
}
_CATEGORY_LABEL_FA = {
    "FED_MACRO": "بانک‌های مرکزی و اقتصاد کلان جهانی",
    "EQUITY_MARKETS": "بورس سهام و بازار سرمایه جهانی",
    "METALS_EXCHANGE": "بورس فلزات جهانی (طلا، نقره، مس)",
    "ENERGY_COMMODITIES": "بورس انرژی، نفت و گاز",
    "GEOPOLITICS": "ژئوپلیتیک و تنش منطقه‌ای",
    "GOLD_FLOW": "جریان طلا",
    "IRAN_FX_POLICY": "سیاست ارزی و بانک مرکزی",
    "IRAN_GOLD_BAZAAR": "بازار طلای تهران",
    "OTHER": "سایر",
}
_VERDICT_LABEL_FA = {
    "FRESH_CATALYST": "محرک تازه (پیش‌خور نشده)",
    "PARTIALLY_PRICED_IN": "تا حدی پیش‌خور شده",
    "PRICED_IN_REVERSAL_RISK": "پیش‌خور شده · ریسک برگشت",
    "RANGE_WAIT": "رنج و انتظار",
    "WEEKEND_GAP_RISK": "ریسک گپ آخر هفته",
}


def _to_jalali(gy: int, gm: int, gd: int) -> tuple[int, int, int]:
    g_d_m = [0, 31, 59, 90, 120, 151, 181, 212, 243, 273, 304, 334]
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


def _tehran_jalali_str(epoch: int | float) -> str:
    dt = datetime.fromtimestamp(int(epoch), tz=timezone.utc).astimezone(TEHRAN_TZ)
    jy, jm, jd = _to_jalali(dt.year, dt.month, dt.day)
    return f"{jy:04d}/{jm:02d}/{jd:02d} - {dt.hour:02d}:{dt.minute:02d}"


def load_telegram_news_config(
    env_path: Path | str | None = None,
) -> tuple[str, str]:
    """Read `(bot_token, channel_id)` from env or `.news_ai.env` (never raises)."""

    token = str(os.environ.get("NEWS_TG_BOT_TOKEN") or "").strip()
    channel_id = str(os.environ.get("NEWS_TG_CHANNEL_ID") or "").strip()
    path = Path(env_path) if env_path is not None else DEFAULT_NEWS_ENV_PATH
    if path.exists():
        try:
            for line in path.read_text(encoding="utf-8").splitlines():
                stripped = line.strip()
                if not stripped or stripped.startswith("#") or "=" not in stripped:
                    continue
                k, v = stripped.split("=", 1)
                key = k.strip()
                val = v.strip().strip('"').strip("'")
                if key == "NEWS_TG_BOT_TOKEN" and not token:
                    token = val
                elif key == "NEWS_TG_CHANNEL_ID" and not channel_id:
                    channel_id = val
        except OSError:
            pass
    channel_id = re.sub(r"(?i)^id\s*:\s*", "", channel_id).strip()
    return token, channel_id


def _pct(val: Any, default: float = 0.0) -> int:
    try:
        return int(round(max(0.0, min(1.0, float(val))) * 100))
    except (TypeError, ValueError):
        return int(round(default * 100))


def format_high_news_telegram_html(row: Mapping[str, Any]) -> str:
    """Format one HIGH-impact news catalyst with full explanation & bottom date/source."""

    domain = str(row.get("domain") or "GLOBAL").upper()
    domain_hdr = "🌍 خبر مهم کلان و جهانی" if domain == "GLOBAL" else "🇮🇷 خبر مهم ایران و بازار طلا"
    cat_key = str(row.get("category") or "OTHER")
    cat = _CATEGORY_LABEL_FA.get(cat_key, cat_key)
    pub_str = _fa_digits(_tehran_jalali_str(int(row.get("published_epoch") or time.time())))
    src_txt = _format_sources_fa(
        row.get("source_ids_json"),
        str(row.get("canonical_title") or ""),
        int(row.get("mention_count") or 1),
        str(row.get("gnews_publisher") or ""),
    )
    novelty = str(row.get("novelty") or "").upper()
    novelty_tag = " · 🔄 تحول جدید" if novelty == "MATERIAL_UPDATE" else ""

    clean_canon_title, _ = _split_gnews_publisher(str(row.get("canonical_title") or ""))
    headline_raw = str(row.get("headline_fa") or "").strip() or clean_canon_title
    headline = html.escape(headline_raw[:220])

    detail_raw = str(row.get("news_detail_fa") or "").strip()
    summary_raw = str(row.get("summary_fa") or "").strip()
    if not detail_raw:
        body_raw = str(row.get("canonical_body") or "").strip()
        if body_raw and len(body_raw) > len(clean_canon_title) + 40 and any("\u0600" <= ch <= "\u06ff" for ch in body_raw):
            detail_raw = body_raw[:500]
        else:
            detail_raw = summary_raw or clean_canon_title
    detail_txt = html.escape(detail_raw[:750])

    why_raw = str(row.get("why_important_fa") or "").strip() or _CATEGORY_WHY_FALLBACK_FA.get(
        cat_key, _CATEGORY_WHY_FALLBACK_FA["OTHER"]
    )
    why_txt = html.escape(why_raw[:480])

    analysis_raw = str(row.get("gemini_analysis_fa") or "").strip() or summary_raw or detail_raw
    analysis_txt = html.escape(analysis_raw[:750])

    xau_dir = _DIR_LABEL_FA.get(str(row.get("xau_direction") or "NEUTRAL"), "➖ خنثی")
    fx_dir = _DIR_LABEL_FA.get(str(row.get("iran_fx_direction") or "NEUTRAL"), "➖ خنثی")
    abs_dir = _DIR_LABEL_FA.get(str(row.get("abshodeh_direction") or "NEUTRAL"), "➖ خنثی")

    p_up = _fa_digits(str(_pct(row.get("prob_up"), 0.34)))
    p_rg = _fa_digits(str(_pct(row.get("prob_range"), 0.33)))
    p_dn = _fa_digits(str(_pct(row.get("prob_down"), 0.33)))
    conf = _fa_digits(str(_pct(row.get("confidence"), 0.5)))
    imp = _fa_digits(str(_pct(row.get("impact_magnitude"), 0.5)))
    vol = _fa_digits(str(_pct(row.get("volatility_risk"), 0.5)))
    bazaar_note = html.escape(str(row.get("bazaar_status_note_fa") or "").strip())

    lines = [
        f"<b>{html.escape(domain_hdr)}</b> · <i>{html.escape(cat)}</i>{novelty_tag}",
        "",
        f"📌 <b>{headline}</b>",
        "",
        f"📰 <b>شرح خبر:</b>\n{detail_txt}",
        "",
        f"💡 <b>چرا مهم است؟</b>\n{why_txt}",
        "",
        f"🧠 <b>تحلیل Gemini و چشم‌انداز آینده:</b>\n{analysis_txt}",
        "",
        f"📊 <b>اثر مورد انتظار روی بازارها:</b>",
        f"• اونس جهانی (XAUUSD): {xau_dir}",
        f"• دلار هرات / تتر: {fx_dir}",
        f"• آبشده تهران: {abs_dir}",
        "",
        f"🎯 <b>احتمالات سناریوهای آینده:</b>",
        f"• صعودی: <b>{p_up}٪</b> | رنج: <b>{p_rg}٪</b> | نزولی: <b>{p_dn}٪</b>",
        f"⚡ شدت اثر: <b>{imp}٪</b> · ریسک نوسان: <b>{vol}٪</b> · اطمینان: <b>{conf}٪</b>",
    ]
    if bazaar_note and bazaar_note != "عادی":
        lines.append(f"🚨 <b>وضعیت بازار:</b> {bazaar_note}")
    confirm_status = str(row.get("market_confirm_status") or "")
    confirm_sym = str(row.get("market_confirm_symbol") or "")
    confirm_bps = row.get("market_confirm_bps")
    if confirm_status == "CONFIRMED_BY_MARKET" or confirm_sym:
        sym_fa = _CONFIRM_SYMBOL_LABEL_FA.get(confirm_sym, confirm_sym or "بازار")
        bps_txt = _fa_digits(f"{float(confirm_bps):+.1f}") if confirm_bps is not None else ""
        detail_c = f"{sym_fa} ({bps_txt} bps)" if bps_txt else sym_fa
        lines.append(f"🔥 <b>تأییدشده توسط واکنش واقعی بازار:</b> {html.escape(detail_c)}")
    lines.extend(
        [
            "",
            "──────────────",
            f"🗓 <b>تاریخ و ساعت:</b> {html.escape(pub_str)} تهران",
            f"🗞 <b>منبع:</b> {html.escape(src_txt)}",
        ]
    )
    return "\n".join(lines)[:4000]


def format_xau_neon_telegram_html(row: Mapping[str, Any]) -> str:
    """Format a `gemini-4-neon` institutional XAUUSD brief as Persian HTML."""

    ts_str = _tehran_jalali_str(int(row.get("ts_epoch") or time.time()))
    trigger = str(row.get("trigger_reason") or "")
    mode = str(row.get("anchor_mode") or "SPOT_AND_MACRO")
    mode_fa = "توکن‌های طلای ۲۴/۷ (تعطیلات جهانی)" if mode == "TOKENIZED_WEEKEND" else "اسپات اونس + داده‌های کلان"
    verdict = _VERDICT_LABEL_FA.get(str(row.get("priced_in_verdict") or ""), str(row.get("priced_in_verdict") or ""))

    b60 = _DIR_LABEL_FA.get(str(row.get("bias_60m") or "NEUTRAL"), "➖ خنثی")
    b240 = _DIR_LABEL_FA.get(str(row.get("bias_240m") or "NEUTRAL"), "➖ خنثی")
    b24h = _DIR_LABEL_FA.get(str(row.get("bias_24h") or "NEUTRAL"), "➖ خنثی")

    p_up = _pct(row.get("prob_up"), 0.34)
    p_rg = _pct(row.get("prob_range"), 0.33)
    p_dn = _pct(row.get("prob_down"), 0.33)
    conf = _pct(row.get("confidence"), 0.5)
    vol = _pct(row.get("volatility_risk"), 0.4)

    spot = row.get("spot_xau_usd")
    tok = row.get("tokenized_gold_usd")
    gap = row.get("weekend_gap_bps")
    sup = row.get("key_support_usd")
    res = row.get("key_resistance_usd")
    inv = row.get("invalidation_usd")

    headline = html.escape(str(row.get("headline_fa") or "")[:200])
    reasoning = html.escape(str(row.get("reasoning_fa") or "")[:480])

    px_parts = []
    if spot:
        px_parts.append(f"اونس: ${float(spot):,.2f}")
    if tok:
        px_parts.append(f"PAXG/XAUT: ${float(tok):,.2f}")
    if gap is not None:
        px_parts.append(f"گپ توکن: {float(gap):+.1f} bps")

    lvl_parts = []
    if sup:
        lvl_parts.append(f"حمایت: ${float(sup):,.2f}")
    if res:
        lvl_parts.append(f"مقاومت: ${float(res):,.2f}")
    if inv:
        lvl_parts.append(f"ابطال: ${float(inv):,.2f}")

    lines = [
        f"🥇 <b>تحلیل استراتژیست اونس (Gemini 4 Neon)</b>",
        f"🕒 {ts_str} تهران | حالت: {html.escape(mode_fa)} ({html.escape(trigger)})",
    ]
    if px_parts:
        lines.append("💵 " + " | ".join(px_parts))
    lines.extend(
        [
            "",
            f"<b>{headline}</b>",
            f"🧠 {reasoning}",
            f"📌 <b>وضعیت خبر:</b> {html.escape(verdict)}",
            "",
            f"🧭 <b>جهت افق‌ها:</b> ۱ساعت {b60} | ۴ساعت {b240} | ۲۴ساعت {b24h}",
            f"🎯 <b>احتمالات اونس:</b> صعودی {p_up}٪ | رنج {p_rg}٪ | نزولی {p_dn}٪",
            f"⚡ ریسک نوسان: {vol}٪ · اطمینان: {conf}٪",
        ]
    )
    if lvl_parts:
        lines.append("📐 " + " | ".join(lvl_parts))
    return "\n".join(lines)


def _send_telegram_bot_message(
    bot_token: str,
    channel_id: str,
    html_text: str,
    *,
    timeout_sec: int = DEFAULT_HTTP_TIMEOUT_SEC,
) -> tuple[bool, str]:
    url = f"https://api.telegram.org/bot{bot_token}/sendMessage"
    body = json.dumps(
        {
            "chat_id": channel_id,
            "text": html_text,
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
        },
        ensure_ascii=False,
    ).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=body,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout_sec) as resp:
            parsed = json.loads(resp.read(64_000).decode("utf-8", errors="replace"))
        if bool(parsed.get("ok")):
            msg_id = str(((parsed.get("result") or {}).get("message_id")) or "")
            return True, msg_id
        return False, str(parsed.get("description") or "telegram_not_ok")[:160]
    except urllib.error.HTTPError as exc:
        err = ""
        try:
            err = exc.read(300).decode("utf-8", errors="replace")
        except OSError:
            pass
        return False, f"HTTP_{exc.code}: {err[:140]}"
    except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError) as exc:
        return False, f"{type(exc).__name__}: {str(exc)[:140]}"


def publish_pending_telegram_alerts(
    db_path: Path | str = DEFAULT_NEWS_DB,
    *,
    env_path: Path | str | None = DEFAULT_NEWS_ENV_PATH,
    ohlcv_db_path: Path | str = DEFAULT_OHLCV_DB,
    now_epoch: int | None = None,
    send_fn: Callable[[str, str, str], tuple[bool, str]] | None = None,
) -> dict[str, Any]:
    """Publish unsent HIGH news & key XAU Neon strategist updates to Telegram."""

    token, channel_id = load_telegram_news_config(env_path)
    if not token or not channel_id:
        return {
            "status": "SKIPPED_UNCONFIGURED",
            "sent_news": 0,
            "suppressed_news": 0,
            "waiting_confirm_news": 0,
            "waiting_corroboration_news": 0,
            "confirmed_by_market_news": 0,
            "sent_xau": 0,
            "errors": [],
        }

    path = Path(db_path)
    if not path.exists():
        return {
            "status": "NO_DB",
            "sent_news": 0,
            "suppressed_news": 0,
            "waiting_confirm_news": 0,
            "waiting_corroboration_news": 0,
            "confirmed_by_market_news": 0,
            "sent_xau": 0,
            "errors": [],
        }

    now_ts = int(now_epoch if now_epoch is not None else time.time())
    sender = send_fn or _send_telegram_bot_message
    sent_news = 0
    suppressed_news = 0
    waiting_confirm_news = 0
    waiting_corroboration_news = 0
    confirmed_by_market_news = 0
    sent_xau = 0
    errors: list[str] = []

    conn = sqlite3.connect(str(path), timeout=30.0)
    conn.row_factory = sqlite3.Row
    try:
        ensure_telegram_dispatches_schema(conn)
        # 1. HIGH news clusters not yet sent (two-stage habituation + Layer-3 dedup)
        cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(news_clusters)").fetchall()}
        has_dedup_cols = "canonical_cluster_id" in cols and "novelty" in cols and "story_key" in cols
        has_confirm_cols = "market_confirm_status" in cols and "market_confirm_bps" in cols
        theme_stats = compute_theme_sensitivity_table(conn, as_of_epoch=now_ts)
        if "telegram_sent_epoch" in cols:
            dedup_where = (
                "AND c.canonical_cluster_id IS NULL "
                "AND COALESCE(c.novelty, 'NEW_CATALYST') IN ('NEW_CATALYST', 'MATERIAL_UPDATE')"
                if has_dedup_cols
                else ""
            )
            pending_news = conn.execute(
                f"""
                SELECT c.*, a.*
                FROM news_clusters c
                JOIN news_analyses a ON a.cluster_id = c.cluster_id
                WHERE (a.relevance = 'HIGH' OR a.telegram_worthy = 1)
                  AND c.telegram_sent_epoch IS NULL
                  AND c.published_epoch >= ?
                  {dedup_where}
                ORDER BY c.published_epoch ASC
                LIMIT 20
                """,
                (now_ts - HIGH_NEWS_MAX_AGE_SEC,),
            ).fetchall()

            sent_select_key = ", story_key" if "story_key" in cols else ""
            sent_rows = conn.execute(
                f"""
                SELECT cluster_id, domain, canonical_title, canonical_body,
                       published_epoch, telegram_sent_epoch {sent_select_key}
                FROM news_clusters
                WHERE telegram_sent_epoch IS NOT NULL
                  AND telegram_sent_epoch > 0
                  AND telegram_sent_epoch >= ?
                ORDER BY telegram_sent_epoch DESC
                LIMIT 200
                """,
                (now_ts - TELEGRAM_DEDUP_LOOKBACK_SEC,),
            ).fetchall()

            sent_history: list[dict[str, Any]] = []
            for sr in sent_rows:
                s_title = str(sr["canonical_title"] or "")
                s_body = str(sr["canonical_body"] or "")
                sent_history.append(
                    {
                        "cluster_id": int(sr["cluster_id"]),
                        "domain": str(sr["domain"]),
                        "story_key": str(sr["story_key"] or "") if "story_key" in cols else "",
                        "title": s_title,
                        "published_epoch": int(sr["published_epoch"]),
                        "telegram_sent_epoch": int(sr["telegram_sent_epoch"]),
                        "tokens": _tokenize_for_dedup(f"{s_title} {s_body[:400]}"),
                        "concepts": _extract_concept_tokens(f"{s_title} {s_body[:160]}"),
                    }
                )

            for row in pending_news:
                if sent_news >= MAX_HIGH_NEWS_PER_CYCLE:
                    break
                cid = int(row["cluster_id"])
                dispatch_key = f"news_cluster:{cid}"
                already_disp = conn.execute(
                    "SELECT status, message_id FROM telegram_dispatches "
                    "WHERE dispatch_key = ? AND status IN ("
                    + ",".join("?" for _ in DISPATCH_BLOCKING_STATUSES)
                    + ")",
                    (dispatch_key, *DISPATCH_BLOCKING_STATUSES),
                ).fetchone()
                if already_disp is not None:
                    conn.execute(
                        "UPDATE news_clusters SET telegram_sent_epoch = ?, "
                        "telegram_message_id = ? WHERE cluster_id = ?",
                        (now_ts, str(already_disp["message_id"] or "SHARED_LEDGER"), cid),
                    )
                    suppressed_news += 1
                    continue
                row_dict = dict(row)
                mode = classify_telegram_delivery_mode(row_dict, theme_stats)
                if mode == "SKIP_LOW_IMPACT":
                    conn.execute(
                        """
                        UPDATE news_clusters
                        SET telegram_sent_epoch = ?, telegram_message_id = 'SUPPRESSED_LOW_IMPACT'
                        WHERE cluster_id = ?
                        """,
                        (-now_ts, cid),
                    )
                    suppressed_news += 1
                    continue

                if mode == "WAIT_CORROBORATION":
                    age_sec = max(0, now_ts - int(row["published_epoch"] or now_ts))
                    if age_sec < CORROBORATION_MAX_WAIT_SEC:
                        waiting_corroboration_news += 1
                        continue
                    conn.execute(
                        """
                        UPDATE news_clusters
                        SET telegram_sent_epoch = ?, telegram_message_id = 'SUPPRESSED_UNCORROBORATED'
                        WHERE cluster_id = ?
                        """,
                        (-now_ts, cid),
                    )
                    suppressed_news += 1
                    continue

                if mode == "WAIT_MARKET_CONFIRM":
                    react = check_live_market_reaction(
                        int(row["published_epoch"] or now_ts),
                        str(row["domain"] or "GLOBAL"),
                        ohlcv_db_path=ohlcv_db_path,
                        now_epoch=now_ts,
                    )
                    if react["decision"] == "WAIT":
                        if has_confirm_cols:
                            conn.execute(
                                "UPDATE news_clusters SET market_confirm_status = 'PENDING_CONFIRM' WHERE cluster_id = ?",
                                (cid,),
                            )
                        waiting_confirm_news += 1
                        continue
                    if react["decision"] == "NO_REACTION":
                        if has_confirm_cols:
                            conn.execute(
                                """
                                UPDATE news_clusters
                                SET telegram_sent_epoch = ?,
                                    telegram_message_id = 'SUPPRESSED_NO_REACTION',
                                    market_confirm_status = 'SUPPRESSED_NO_REACTION',
                                    market_confirm_bps = ?
                                WHERE cluster_id = ?
                                """,
                                (-now_ts, react["best_bps"], cid),
                            )
                        else:
                            conn.execute(
                                """
                                UPDATE news_clusters
                                SET telegram_sent_epoch = ?, telegram_message_id = 'SUPPRESSED_NO_REACTION'
                                WHERE cluster_id = ?
                                """,
                                (-now_ts, cid),
                            )
                        suppressed_news += 1
                        continue
                    # CONFIRMED!
                    if has_confirm_cols:
                        conn.execute(
                            """
                            UPDATE news_clusters
                            SET market_confirm_status = 'CONFIRMED_BY_MARKET',
                                market_confirm_bps = ?
                            WHERE cluster_id = ?
                            """,
                            (react["best_bps"], cid),
                        )
                    row_dict["market_confirm_status"] = "CONFIRMED_BY_MARKET"
                    row_dict["market_confirm_symbol"] = react["best_symbol"]
                    row_dict["market_confirm_bps"] = react["best_bps"]

                c_title = str(row["canonical_title"] or "")
                c_body = str(row["canonical_body"] or "")
                c_domain = str(row["domain"] or "GLOBAL")
                c_pub = int(row["published_epoch"] or now_ts)
                c_key = str(row["story_key"] or "") if has_dedup_cols else ""
                c_novelty = str(row["novelty"] or "NEW_CATALYST").upper() if has_dedup_cols else "NEW_CATALYST"
                c_toks = _tokenize_for_dedup(f"{c_title} {c_body[:400]}")
                c_concepts = _extract_concept_tokens(f"{c_title} {c_body[:160]}")

                is_dup = False
                for prev in sent_history:
                    if c_key and prev["story_key"] and c_key == prev["story_key"]:
                        if (
                            c_novelty == "MATERIAL_UPDATE"
                            and (now_ts - int(prev["telegram_sent_epoch"]))
                            >= TELEGRAM_STORY_UPDATE_MIN_GAP_SEC
                        ):
                            continue
                        is_dup = True
                        break
                    if _should_merge_clusters(
                        c_title,
                        c_toks,
                        c_concepts,
                        c_domain,
                        prev["title"],
                        prev["tokens"],
                        prev["concepts"],
                        prev["domain"],
                        c_pub - int(prev["published_epoch"]),
                    ):
                        is_dup = True
                        break

                if is_dup:
                    conn.execute(
                        """
                        UPDATE news_clusters
                        SET telegram_sent_epoch = ?, telegram_message_id = 'SUPPRESSED_DUP'
                        WHERE cluster_id = ?
                        """,
                        (-now_ts, cid),
                    )
                    suppressed_news += 1
                    continue

                msg_html = format_high_news_telegram_html(row_dict)
                ok, info = sender(token, channel_id, msg_html)
                if ok:
                    conn.execute(
                        """
                        UPDATE news_clusters
                        SET telegram_sent_epoch = ?, telegram_message_id = ?
                        WHERE cluster_id = ?
                        """,
                        (now_ts, info, cid),
                    )
                    conn.execute(
                        """
                        INSERT OR REPLACE INTO telegram_dispatches (
                            dispatch_key, post_type, publisher, channel_id, status,
                            message_id, reply_to_message_id, related_event_id,
                            related_cluster_id, content_hash, html_preview, error_text,
                            created_epoch, sent_epoch, meta_json
                        ) VALUES (?, 'HIGH_NEWS', 'news_telegram_publisher', ?, 'SENT',
                                  ?, '', '', ?, '', ?, '', ?, ?, ?)
                        """,
                        (
                            dispatch_key,
                            channel_id,
                            str(info),
                            cid,
                            msg_html[:4000],
                            now_ts,
                            now_ts,
                            json.dumps(
                                {"story_key": c_key, "domain": c_domain},
                                ensure_ascii=False,
                            ),
                        ),
                    )
                    sent_news += 1
                    if row_dict.get("market_confirm_status") == "CONFIRMED_BY_MARKET":
                        confirmed_by_market_news += 1
                    sent_history.insert(
                        0,
                        {
                            "cluster_id": cid,
                            "domain": c_domain,
                            "story_key": c_key,
                            "title": c_title,
                            "published_epoch": c_pub,
                            "telegram_sent_epoch": now_ts,
                            "tokens": c_toks,
                            "concepts": c_concepts,
                        },
                    )
                else:
                    errors.append(f"news_{cid}:{info}")

        # 2. Gemini 4 Neon XAU strategist key updates
        xau_tbl = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='xau_strategist_analyses'"
        ).fetchone()
        if xau_tbl is not None:
            latest_xau = conn.execute(
                """
                SELECT * FROM xau_strategist_analyses
                ORDER BY ts_epoch DESC LIMIT 1
                """,
            ).fetchone()
            if (
                latest_xau is not None
                and latest_xau["telegram_sent_epoch"] is None
                and int(latest_xau["ts_epoch"]) >= (now_ts - HIGH_NEWS_MAX_AGE_SEC)
            ):
                prev_sent = conn.execute(
                    """
                    SELECT ts_epoch, bias_240m, telegram_sent_epoch FROM xau_strategist_analyses
                    WHERE telegram_sent_epoch IS NOT NULL AND telegram_sent_epoch > 0
                    ORDER BY telegram_sent_epoch DESC LIMIT 1
                    """
                ).fetchone()
                trigger = str(latest_xau["trigger_reason"])
                is_event = trigger.startswith("EVENT_DRIVEN") or trigger == "INITIAL"
                flipped = (
                    prev_sent is not None
                    and str(prev_sent["bias_240m"]) != str(latest_xau["bias_240m"])
                )
                elapsed_prev = (
                    now_ts - int(prev_sent["telegram_sent_epoch"])
                    if prev_sent is not None
                    else XAU_ROUTINE_SEND_INTERVAL_SEC
                )
                routine_due = (
                    prev_sent is None
                    or (now_ts - int(prev_sent["ts_epoch"])) >= XAU_ROUTINE_SEND_INTERVAL_SEC
                )
                event_due = is_event and elapsed_prev >= XAU_EVENT_TELEGRAM_COOLDOWN_SEC
                if prev_sent is None or flipped or event_due or routine_due:
                    xau_aid = int(latest_xau["analysis_id"])
                    xau_dkey = f"xau_neon:{xau_aid}"
                    xau_already = conn.execute(
                        "SELECT message_id FROM telegram_dispatches "
                        "WHERE dispatch_key = ? AND status IN ("
                        + ",".join("?" for _ in DISPATCH_BLOCKING_STATUSES)
                        + ")",
                        (xau_dkey, *DISPATCH_BLOCKING_STATUSES),
                    ).fetchone()
                    if xau_already is not None:
                        conn.execute(
                            "UPDATE xau_strategist_analyses "
                            "SET telegram_sent_epoch = ?, telegram_message_id = ? "
                            "WHERE analysis_id = ?",
                            (now_ts, str(xau_already["message_id"] or "SHARED_LEDGER"), xau_aid),
                        )
                    else:
                        xau_html = format_xau_neon_telegram_html(dict(latest_xau))
                        ok, info = sender(token, channel_id, xau_html)
                        if ok:
                            conn.execute(
                                """
                                UPDATE xau_strategist_analyses
                                SET telegram_sent_epoch = ?, telegram_message_id = ?
                                WHERE analysis_id = ?
                                """,
                                (now_ts, info, xau_aid),
                            )
                            conn.execute(
                                """
                                INSERT OR REPLACE INTO telegram_dispatches (
                                    dispatch_key, post_type, publisher, channel_id, status,
                                    message_id, reply_to_message_id, related_event_id,
                                    related_cluster_id, content_hash, html_preview, error_text,
                                    created_epoch, sent_epoch, meta_json
                                ) VALUES (?, 'XAU_NEON_BRIEF', 'news_telegram_publisher', ?, 'SENT',
                                          ?, '', '', NULL, '', ?, '', ?, ?, '{}')
                                """,
                                (xau_dkey, channel_id, str(info), xau_html[:4000], now_ts, now_ts),
                            )
                            sent_xau += 1
                        else:
                            errors.append(f"xau_{latest_xau['analysis_id']}:{info}")
                elif is_event:
                    conn.execute(
                        """
                        UPDATE xau_strategist_analyses
                        SET telegram_sent_epoch = ?, telegram_message_id = 'SUPPRESSED_COOLDOWN'
                        WHERE analysis_id = ?
                        """,
                        (-now_ts, int(latest_xau["analysis_id"])),
                    )
        conn.commit()
    finally:
        conn.close()

    status = "OK" if not errors else ("PARTIAL_ERROR" if (sent_news + sent_xau) > 0 else "ERROR")
    return {
        "status": status,
        "sent_news": sent_news,
        "suppressed_news": suppressed_news,
        "waiting_confirm_news": waiting_confirm_news,
        "waiting_corroboration_news": waiting_corroboration_news,
        "confirmed_by_market_news": confirmed_by_market_news,
        "sent_xau": sent_xau,
        "errors": errors,
    }
