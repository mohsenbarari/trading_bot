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
import sqlite3
import time
from typing import Any, Callable, Mapping
import urllib.error
import urllib.request

from core.market_intelligence.news_intel import DEFAULT_NEWS_DB, DEFAULT_NEWS_ENV_PATH

TEHRAN_TZ = timezone(timedelta(hours=3, minutes=30))
DEFAULT_HTTP_TIMEOUT_SEC = 12
MAX_HIGH_NEWS_PER_CYCLE = 4
HIGH_NEWS_MAX_AGE_SEC = 6 * 3600
XAU_ROUTINE_SEND_INTERVAL_SEC = 4 * 3600

_DIR_LABEL_FA = {
    "BULLISH": "📈 صعودی",
    "BEARISH": "📉 نزولی",
    "NEUTRAL": "➖ خنثی",
    "UNCERTAIN": "⚠️ نامطمئن",
}
_CATEGORY_LABEL_FA = {
    "FED_MACRO": "فدرال رزرو و ماکرو",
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
    return token, channel_id


def _pct(val: Any, default: float = 0.0) -> int:
    try:
        return int(round(max(0.0, min(1.0, float(val))) * 100))
    except (TypeError, ValueError):
        return int(round(default * 100))


def format_high_news_telegram_html(row: Mapping[str, Any]) -> str:
    """Format one HIGH-relevance news cluster + Gemini analysis as Persian HTML."""

    domain = str(row.get("domain") or "GLOBAL").upper()
    domain_hdr = "🌍 خبر مهم کلان و جهانی" if domain == "GLOBAL" else "🇮🇷 خبر مهم ایران و بازار طلا"
    cat = _CATEGORY_LABEL_FA.get(str(row.get("category") or ""), str(row.get("category") or ""))
    pub_str = _tehran_jalali_str(int(row.get("published_epoch") or time.time()))
    try:
        srcs = json.loads(str(row.get("source_ids_json") or "[]"))
    except json.JSONDecodeError:
        srcs = []
    src_txt = ", ".join(str(s) for s in srcs[:3]) or "منبع خبری"

    title = html.escape(str(row.get("canonical_title") or "")[:200])
    summary = html.escape(str(row.get("summary_fa") or "")[:360])
    xau_dir = _DIR_LABEL_FA.get(str(row.get("xau_direction") or "NEUTRAL"), "➖ خنثی")
    fx_dir = _DIR_LABEL_FA.get(str(row.get("iran_fx_direction") or "NEUTRAL"), "➖ خنثی")
    abs_dir = _DIR_LABEL_FA.get(str(row.get("abshodeh_direction") or "NEUTRAL"), "➖ خنثی")

    p_up = _pct(row.get("prob_up"), 0.34)
    p_rg = _pct(row.get("prob_range"), 0.33)
    p_dn = _pct(row.get("prob_down"), 0.33)
    conf = _pct(row.get("confidence"), 0.5)
    imp = _pct(row.get("impact_magnitude"), 0.5)
    vol = _pct(row.get("volatility_risk"), 0.5)
    bazaar_note = html.escape(str(row.get("bazaar_status_note_fa") or "").strip())

    lines = [
        f"<b>{html.escape(domain_hdr)}</b> · <i>{html.escape(cat)}</i>",
        f"🕒 {pub_str} تهران | منبع: <code>{html.escape(src_txt)}</code>",
        "",
        f"<b>{title}</b>",
        f"🧠 تحلیل Gemini: {summary}",
        "",
        f"📊 <b>اثر مورد انتظار روی بازارها:</b>",
        f"• اونس جهانی (XAUUSD): {xau_dir}",
        f"• دلار هرات / تتر: {fx_dir}",
        f"• آبشده تهران: {abs_dir}",
        "",
        f"🎯 <b>احتمالات:</b> صعودی {p_up}٪ | رنج {p_rg}٪ | نزولی {p_dn}٪",
        f"⚡ شدت اثر: {imp}٪ · ریسک نوسان: {vol}٪ · اطمینان: {conf}٪",
    ]
    if bazaar_note and bazaar_note != "عادی":
        lines.append(f"🚨 <b>وضعیت بازار:</b> {bazaar_note}")
    return "\n".join(lines)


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
    now_epoch: int | None = None,
    send_fn: Callable[[str, str, str], tuple[bool, str]] | None = None,
) -> dict[str, Any]:
    """Publish unsent HIGH news & key XAU Neon strategist updates to Telegram."""

    token, channel_id = load_telegram_news_config(env_path)
    if not token or not channel_id:
        return {
            "status": "SKIPPED_UNCONFIGURED",
            "sent_news": 0,
            "sent_xau": 0,
            "errors": [],
        }

    path = Path(db_path)
    if not path.exists():
        return {"status": "NO_DB", "sent_news": 0, "sent_xau": 0, "errors": []}

    now_ts = int(now_epoch if now_epoch is not None else time.time())
    sender = send_fn or _send_telegram_bot_message
    sent_news = 0
    sent_xau = 0
    errors: list[str] = []

    conn = sqlite3.connect(str(path), timeout=30.0)
    conn.row_factory = sqlite3.Row
    try:
        # 1. HIGH news clusters not yet sent
        cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(news_clusters)").fetchall()}
        if "telegram_sent_epoch" in cols:
            pending_news = conn.execute(
                """
                SELECT c.*, a.*
                FROM news_clusters c
                JOIN news_analyses a ON a.cluster_id = c.cluster_id
                WHERE a.relevance = 'HIGH'
                  AND c.telegram_sent_epoch IS NULL
                  AND c.published_epoch >= ?
                ORDER BY c.published_epoch ASC
                LIMIT ?
                """,
                (now_ts - HIGH_NEWS_MAX_AGE_SEC, MAX_HIGH_NEWS_PER_CYCLE),
            ).fetchall()
            for row in pending_news:
                msg_html = format_high_news_telegram_html(dict(row))
                ok, info = sender(token, channel_id, msg_html)
                if ok:
                    conn.execute(
                        """
                        UPDATE news_clusters
                        SET telegram_sent_epoch = ?, telegram_message_id = ?
                        WHERE cluster_id = ?
                        """,
                        (now_ts, info, int(row["cluster_id"])),
                    )
                    sent_news += 1
                else:
                    errors.append(f"news_{row['cluster_id']}:{info}")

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
                    SELECT ts_epoch, bias_240m FROM xau_strategist_analyses
                    WHERE telegram_sent_epoch IS NOT NULL
                    ORDER BY telegram_sent_epoch DESC LIMIT 1
                    """
                ).fetchone()
                trigger = str(latest_xau["trigger_reason"])
                is_event = trigger.startswith("EVENT_DRIVEN") or trigger == "INITIAL"
                flipped = (
                    prev_sent is not None
                    and str(prev_sent["bias_240m"]) != str(latest_xau["bias_240m"])
                )
                routine_due = (
                    prev_sent is None
                    or (now_ts - int(prev_sent["ts_epoch"])) >= XAU_ROUTINE_SEND_INTERVAL_SEC
                )
                if is_event or flipped or routine_due:
                    xau_html = format_xau_neon_telegram_html(dict(latest_xau))
                    ok, info = sender(token, channel_id, xau_html)
                    if ok:
                        conn.execute(
                            """
                            UPDATE xau_strategist_analyses
                            SET telegram_sent_epoch = ?, telegram_message_id = ?
                            WHERE analysis_id = ?
                            """,
                            (now_ts, info, int(latest_xau["analysis_id"])),
                        )
                        sent_xau += 1
                    else:
                        errors.append(f"xau_{latest_xau['analysis_id']}:{info}")
        conn.commit()
    finally:
        conn.close()

    status = "OK" if not errors else ("PARTIAL_ERROR" if (sent_news + sent_xau) > 0 else "ERROR")
    return {
        "status": status,
        "sent_news": sent_news,
        "sent_xau": sent_xau,
        "errors": errors,
    }
