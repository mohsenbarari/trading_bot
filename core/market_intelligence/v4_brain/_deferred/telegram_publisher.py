"""Unified V4.0.1 Telegram publisher — strictly ``dry_run=True`` by default.

Covers all 5 required post types with HTML escaping, 4,096-char limit enforcement,
persistent SQLite ``telegram_dispatches`` deduplication, and fail-open Bot API transport:
1. ``HIGH_NEWS``
2. ``MONTHLY_CALENDAR``
3. ``WEEKLY_ROADMAP``
4. ``PRE_EVENT_SCENARIO``
5. ``WEEKLY_TRANSPARENCY``
"""

from __future__ import annotations

from dataclasses import dataclass
import html
import json
import math
from pathlib import Path
import sqlite3
import time
from typing import Any, Callable, Final, Mapping, Sequence
import urllib.error
import urllib.request

from .contracts import ENGINE_VERSION, desk_db_path

POST_TYPES: Final[tuple[str, ...]] = (
    "HIGH_NEWS",
    "MONTHLY_CALENDAR",
    "WEEKLY_ROADMAP",
    "PRE_EVENT_SCENARIO",
    "WEEKLY_TRANSPARENCY",
)

TELEGRAM_MAX_CHARS: Final[int] = 4096

# Separate table name prevents column collision with V3.3 news_intel.sqlite3:telegram_dispatches
DISPATCH_LEDGER_SQL = """
CREATE TABLE IF NOT EXISTS v4_telegram_dispatches (
    dispatch_key TEXT PRIMARY KEY,
    post_type TEXT NOT NULL,
    ts_epoch INTEGER NOT NULL,
    status TEXT NOT NULL,
    detail TEXT NOT NULL DEFAULT '',
    attempts INTEGER NOT NULL DEFAULT 0
);
"""
PENDING_LEASE_SEC: Final[int] = 300
MAX_RETRY_ATTEMPTS: Final[int] = 3


@dataclass(frozen=True)
class DispatchPreview:
    post_type: str
    mode: str  # DRY_RUN | LIVE_SENT | SKIPPED_DUP | ERROR | PERM_ERROR
    html_text: str
    dispatch_key: str
    sent_ok: bool
    detail: str = ""


def _esc(val: Any) -> str:
    return html.escape("" if val is None else str(val), quote=True)


def _u16_len(text: str) -> int:
    """Return Telegram Bot API UTF-16 code-unit length (astral emoji = 2 units)."""
    return len(text.encode("utf-16-le")) // 2


def _trim_u16_plain(text: str, max_units: int, *, suffix: str = "…") -> str:
    if max_units <= 0:
        return ""
    if _u16_len(text) <= max_units:
        return text
    suf_u = _u16_len(suffix)
    cap = max(0, max_units - suf_u)
    lo, hi = 0, len(text)
    best = ""
    while lo <= hi:
        mid = (lo + hi) // 2
        cand = text[:mid].rstrip()
        if _u16_len(cand) <= cap:
            best = cand
            lo = mid + 1
        else:
            hi = mid - 1
    return (best + suffix) if best else (text[:1] if _u16_len(text[:1]) <= max_units else "")


def format_v4_post_html(post_type: str, payload: Mapping[str, Any]) -> str:
    """Format an HTML-escaped, UTF-16 length-capped Persian message WITHOUT splitting HTML tags/entities."""
    pt = str(post_type).strip().upper()
    if pt not in POST_TYPES:
        raise ValueError(f"Unsupported post_type: {post_type!r}; expected one of {POST_TYPES}")
    footer = f"\n<code>v{_esc(ENGINE_VERSION)} · {_esc(pt)}</code>"
    raw_title = str(payload.get("title_fa") or pt)[:200]
    raw_body = str(payload.get("body_fa") or "")
    raw_ai = str(payload.get("ai_note_fa") or "")[:400]
    raw_items = payload.get("items") or []
    item_list: list[str] = []
    if isinstance(raw_items, str):
        item_list = [raw_items]
    elif isinstance(raw_items, Sequence) and not isinstance(raw_items, (bytes, bytearray)):
        item_list = [str(it) for it in raw_items[:20]]

    def _render(title_s: str, body_s: str, items_s: list[str], ai_s: str) -> str:
        parts = [f"<b>{_esc(title_s)}</b>"]
        if body_s:
            parts.append(_esc(body_s))
        for it in items_s:
            parts.append(f"• {_esc(it)}")
        if ai_s:
            parts.append(f"\n<i>تحلیل:</i> {_esc(ai_s)}")
        return "\n".join(parts) + footer

    rendered = _render(raw_title, raw_body, item_list, raw_ai)
    if _u16_len(rendered) <= TELEGRAM_MAX_CHARS:
        return rendered
    # First truncate oversized individual items so one huge item never pops shorter later items.
    items_used = list(item_list)
    if items_used and _u16_len(_render(raw_title, "", items_used, raw_ai)) > TELEGRAM_MAX_CHARS:
        base_no_items = _u16_len(_render(raw_title, "", [], raw_ai))
        avail = max(0, TELEGRAM_MAX_CHARS - base_no_items)
        per_item_cap = max(40, (avail // len(items_used)) - 4)
        for idx_i, it_txt in enumerate(items_used):
            if _u16_len(_esc(it_txt)) + 3 > per_item_cap:
                lo_i, hi_i = 0, len(it_txt)
                best_i = ""
                while lo_i <= hi_i:
                    mid_i = (lo_i + hi_i) // 2
                    cand_i = (it_txt[:mid_i].rstrip() + "…") if mid_i < len(it_txt) else it_txt
                    if _u16_len(f"• {_esc(cand_i)}") + 1 <= per_item_cap:
                        best_i = cand_i
                        lo_i = mid_i + 1
                    else:
                        hi_i = mid_i - 1
                items_used[idx_i] = best_i
    while items_used and _u16_len(_render(raw_title, "", items_used, raw_ai)) > TELEGRAM_MAX_CHARS:
        items_used.pop()
    base_len = _u16_len(_render(raw_title, "", items_used, raw_ai))
    if base_len > TELEGRAM_MAX_CHARS:
        best = _render(_trim_u16_plain(raw_title, 120, suffix=""), "", [], _trim_u16_plain(raw_ai, 120, suffix=""))
        return best if _u16_len(best) <= TELEGRAM_MAX_CHARS else _render(_trim_u16_plain(raw_title, 60, suffix=""), "", [], "")
    lo, hi = 0, len(raw_body)
    best = _render(raw_title, "", items_used, raw_ai)
    while lo <= hi:
        mid = (lo + hi) // 2
        if mid == 0:
            cand_b = ""
        elif mid < len(raw_body):
            cand_b = raw_body[:mid].rstrip() + "…"
        else:
            cand_b = raw_body
        cand = _render(raw_title, cand_b, items_used, raw_ai)
        if _u16_len(cand) <= TELEGRAM_MAX_CHARS:
            best = cand
            lo = mid + 1
        else:
            hi = mid - 1
    return best


def _as_item_list(val: Any) -> list[Any]:
    if val is None:
        return []
    if isinstance(val, (str, bytes)):
        return [str(val)]
    if isinstance(val, Sequence):
        return list(val)
    return [str(val)]


def build_post_payload(post_type: str, source: Mapping[str, Any]) -> dict[str, Any]:
    """Structured payload builder for all 5 V4 Telegram cadences."""
    pt = str(post_type).strip().upper()
    if pt == "HIGH_NEWS":
        return {
            "title_fa": f"خبر فوری: {source.get('headline_fa') or source.get('title') or 'رویداد مهم'}",
            "body_fa": str(source.get("summary_fa") or source.get("body") or ""),
            "ai_note_fa": str(source.get("ai_note_fa") or ""),
        }
    if pt == "MONTHLY_CALENDAR":
        return {
            "title_fa": f"تقویم اقتصادی ماه {source.get('month_label') or ''}".strip(),
            "body_fa": str(source.get("body_fa") or "مهم‌ترین رویدادهای اقتصادهای اثرگذار:"),
            "items": _as_item_list(source.get("events")),
            "ai_note_fa": str(source.get("ai_note_fa") or ""),
        }
    if pt == "WEEKLY_ROADMAP":
        return {
            "title_fa": "نقشه راه اقتصادی هفته",
            "body_fa": str(source.get("body_fa") or "رویدادهای کلیدی پیش‌رو در این هفته:"),
            "items": _as_item_list(source.get("events")),
            "ai_note_fa": str(source.get("ai_note_fa") or ""),
        }
    if pt == "PRE_EVENT_SCENARIO":
        return {
            "title_fa": f"سناریوهای پیش از رویداد: {source.get('event_title') or ''}".strip(),
            "body_fa": str(source.get("body_fa") or ""),
            "items": _as_item_list(source.get("scenarios")),
            "ai_note_fa": str(source.get("ai_note_fa") or ""),
        }
    if pt == "WEEKLY_TRANSPARENCY":
        return {
            "title_fa": "گزارش شفافیت هفتگی موتور V4",
            "body_fa": str(source.get("body_fa") or ""),
            "items": _as_item_list(source.get("metrics")),
            "ai_note_fa": str(source.get("ai_note_fa") or ""),
        }
    raise ValueError(f"Unsupported post_type: {post_type!r}")


def _send_telegram_bot_api(html_text: str, *, bot_token: str, chat_id: str, timeout_sec: int = 15) -> tuple[bool, str]:
    tok = str(bot_token or "").strip()
    cid = str(chat_id or "").strip()
    if not tok or not cid:
        return False, "http_400:missing_credentials"
    url = f"https://api.telegram.org/bot{tok}/sendMessage"
    body = json.dumps(
        {
            "chat_id": cid,
            "text": html_text,
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
        }
    ).encode("utf-8")
    req = urllib.request.Request(url, data=body, headers={"Content-Type": "application/json"}, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout_sec) as resp:
            data = json.loads(resp.read(1_000_000).decode("utf-8"))
            if data.get("ok"):
                msg_id = (data.get("result") or {}).get("message_id")
                return True, f"msg_id={msg_id}"
            return False, f"tg_error:{data.get('error_code')}:{str(data.get('description') or '')[:120]}"
    except urllib.error.HTTPError as exc:
        try:
            err_raw = exc.read(4_096).decode("utf-8", errors="ignore")
            err_body = err_raw[:200]
        except Exception:
            err_raw = ""
            err_body = ""
        finally:
            try:
                exc.close()
            except Exception:
                pass
        if exc.code == 429 and err_raw:
            try:
                parsed_err = json.loads(err_raw)
                ra = (parsed_err.get("parameters") or {}).get("retry_after")
                if ra is not None and not isinstance(ra, bool):
                    ra_f = float(ra)
                    if math.isfinite(ra_f) and ra_f > 0.0:
                        return False, f"http_429:retry_after={int(math.ceil(ra_f))}:{err_body[:140]}"
            except Exception:
                pass
        return False, f"http_{exc.code}:{err_body}"
    except Exception as exc:
        return False, f"http_err:{type(exc).__name__}"


def _open_dispatch_db(db_path: Path | str | None) -> sqlite3.Connection | None:
    if db_path is None:
        return None
    p = Path(db_path)
    p.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(str(p), timeout=15.0, isolation_level=None)
    con.execute("PRAGMA busy_timeout=15000")
    con.execute("PRAGMA journal_mode=WAL")
    con.executescript(DISPATCH_LEDGER_SQL)
    cols = {r[1] for r in con.execute("PRAGMA table_info(v4_telegram_dispatches)").fetchall()}
    if "attempts" not in cols:
        con.execute("ALTER TABLE v4_telegram_dispatches ADD COLUMN attempts INTEGER NOT NULL DEFAULT 0")
    return con


def publish_v4_bundle(
    items: Sequence[tuple[str, str, Mapping[str, Any]]],
    *,
    live: bool = False,
    dry_run: bool = True,
    send_fn: Callable[[str], tuple[bool, str]] | None = None,
    ledger_db_path: Path | str | None = None,
) -> dict[str, Any]:
    """Process a bundle of ``(post_type, dispatch_key, payload)`` safely with atomic dedup.

    ``dry_run`` always wins over ``live`` so no accidental live send can occur.
    """
    effective_dry_run = bool(dry_run) or (not bool(live))
    previews: list[dict[str, Any]] = []
    counts = {"dry_run": 0, "live_sent": 0, "skipped_dup": 0, "error": 0}
    # Never create/mutate SQLite DB in dry-run mode!
    dcon = None if effective_dry_run else _open_dispatch_db(
        ledger_db_path if ledger_db_path is not None else desk_db_path("NEWS_EVENTS")
    )

    try:
        for post_type, dispatch_key, payload in items:
            dkey = str(dispatch_key)
            html_msg = format_v4_post_html(post_type, payload)

            if effective_dry_run:
                p = DispatchPreview(
                    post_type=str(post_type).upper(),
                    mode="DRY_RUN",
                    html_text=html_msg,
                    dispatch_key=dkey,
                    sent_ok=True,
                    detail="safe_dry_run",
                )
                counts["dry_run"] += 1
            elif send_fn is None:
                p = DispatchPreview(
                    post_type=str(post_type).upper(),
                    mode="ERROR",
                    html_text=html_msg,
                    dispatch_key=dkey,
                    sent_ok=False,
                    detail="missing_send_fn",
                )
                counts["error"] += 1
            else:
                # Atomic BEGIN IMMEDIATE claim with stale PENDING_SEND lease TTL & retry cap
                claimed = True
                claim_mode = "SKIPPED_DUP"
                claim_ok = True
                claim_reason = "already_sent_or_pending"
                now_ts = int(time.time())
                if dcon is not None:
                    dcon.execute("BEGIN IMMEDIATE")
                    try:
                        cur = dcon.execute(
                            "INSERT OR IGNORE INTO v4_telegram_dispatches (dispatch_key, post_type, ts_epoch, status, detail, attempts) VALUES (?, ?, ?, 'PENDING_SEND', '', 1)",
                            (dkey, str(post_type).upper(), now_ts),
                        )
                        if (cur.rowcount or 0) == 0:
                            row = dcon.execute(
                                "SELECT status, ts_epoch, attempts FROM v4_telegram_dispatches WHERE dispatch_key = ?", (dkey,)
                            ).fetchone()
                            st_prev = str(row[0]) if row else ""
                            ts_prev = int(row[1] or 0) if row else 0
                            att_prev = int(row[2] or 0) if row else 0
                            is_stale_pending = (st_prev == "PENDING_SEND" and (now_ts - ts_prev) > PENDING_LEASE_SEC)
                            if st_prev == "LIVE_SENT":
                                claimed = False
                            elif st_prev == "PENDING_SEND" and not is_stale_pending:
                                claimed = False
                            elif st_prev == "PERM_ERROR" or att_prev >= MAX_RETRY_ATTEMPTS:
                                claimed = False
                                claim_mode = "PERM_ERROR"
                                claim_ok = False
                                claim_reason = "max_retries_or_perm_error"
                            else:
                                dcon.execute(
                                    "UPDATE v4_telegram_dispatches SET status = 'PENDING_SEND', ts_epoch = ?, attempts = attempts + 1 WHERE dispatch_key = ? AND status NOT IN ('LIVE_SENT', 'PERM_ERROR')",
                                    (now_ts, dkey),
                                )
                        dcon.execute("COMMIT")
                    except Exception:
                        if dcon.in_transaction:
                            dcon.execute("ROLLBACK")
                        raise

                if not claimed:
                    p = DispatchPreview(str(post_type).upper(), claim_mode, html_msg, dkey, claim_ok, claim_reason)
                    counts["error" if claim_mode == "PERM_ERROR" else "skipped_dup"] += 1
                else:
                    try:
                        ok, msg = send_fn(html_msg)
                    except Exception as exc:
                        ok, msg = False, f"send_exc:{type(exc).__name__}"
                    msg_s = str(msg)
                    is_perm_err = (not ok) and (
                        msg_s.startswith("http_400:")
                        or msg_s.startswith("http_401:")
                        or msg_s.startswith("http_403:")
                        or msg_s.startswith("http_404:")
                    )
                    final_status = "LIVE_SENT" if ok else ("PERM_ERROR" if is_perm_err else "ERROR")
                    p = DispatchPreview(
                        post_type=str(post_type).upper(),
                        mode=final_status,
                        html_text=html_msg,
                        dispatch_key=dkey,
                        sent_ok=bool(ok),
                        detail=msg_s,
                    )
                    counts["live_sent" if ok else "error"] += 1
                    if dcon is not None:
                        try:
                            dcon.execute(
                                "UPDATE v4_telegram_dispatches SET status = ?, detail = ?, ts_epoch = ? WHERE dispatch_key = ? AND status != 'LIVE_SENT'",
                                (final_status, p.detail, int(time.time()), dkey),
                            )
                        except sqlite3.Error:
                            pass

            previews.append(
                {
                    "post_type": p.post_type,
                    "mode": p.mode,
                    "dispatch_key": p.dispatch_key,
                    "sent_ok": p.sent_ok,
                    "detail": p.detail,
                    "html_preview": p.html_text,
                }
            )
    finally:
        if dcon is not None:
            dcon.close()

    return {
        "engine_version": ENGINE_VERSION,
        "effective_dry_run": effective_dry_run,
        "covered_post_types": list(POST_TYPES),
        "counts": counts,
        "previews": previews,
    }
