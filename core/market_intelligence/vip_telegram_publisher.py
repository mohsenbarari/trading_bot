"""V3.1 Phase 5: Unified VIP Telegram Intelligence Desk.

Pure Python stdlib module (imports cleanly under system ``/usr/bin/python3``
without ``numpy``/``pandas``/``scipy``/``lightgbm``/``requests``/``httpx``).

Single Shared Ownership:
  - Owns the shared ``telegram_dispatches`` ledger inside ``news_intel.sqlite3``
    (also checked/written by ``news_telegram_publisher.py``) so two publishers
    can NEVER collide or send duplicate alerts.
  - Supports ``editMessageText`` retractions & corrections linked to the
    original Telegram ``message_id`` whenever a breaking news cluster is later
    ``DENIED``/``CANCELLED``/``CORRECTED`` or a macro release receives a
    material ``revised_actual``.

Strict Go-Live Safety:
  - Defaults strictly to ``dry_run=True`` unless the owner explicitly sets
    ``VIP_TG_LIVE_ENABLED=1`` in env / ``.news_ai.env`` (or passes
    ``live=True``). Dry-run renders every eligible post into Persian HTML and
    publishes ``vip_telegram_latest.json`` with ZERO Telegram HTTP calls and
    WITHOUT marking blocking ``SENT`` rows in ``telegram_dispatches``.

Six Strict Factual-vs-Analytical Cadences:
  1. End-of-Month Full 6-Economy Macro Calendar (``MONTHLY_CALENDAR``)
  2. Monday Weekly Macro Roadmap (``WEEKLY_ROADMAP``)
  3. Pre-Event Deep Brief with 3 Scenarios (``PRE_EVENT_BRIEF``)
  4. Two-Stage Macro Release Alerts (``RELEASE_STAGE1`` factual flash ->
     threaded ``reply_to_message_id`` ``RELEASE_STAGE2`` 10-25m tape-verified
     follow-up + Master Brain view)
  5. Factually Verified Breaking News (``BREAKING_NEWS``: strictly requires
     ``is_factually_verified=True``, ``event_status='OCCURRED'``, ``L3/L4`` or
     confirmed bazaar closure — NEVER single-source rumors even if tape moved!)
  6. Verified Multi-Desk / Technical Brief (``VERIFIED_TECH_BRIEF``: high desk
     alignment + passed Haiku trap audit + proven positive ``eval_ledger``
     track record) + Honest Weekly Transparency Card (``WEEKLY_TRANSPARENCY``:
     discloses BOTH avoided traps AND missed opportunities / false abstentions).
"""

from __future__ import annotations

import argparse
from datetime import datetime, timedelta, timezone
import hashlib
import html
import json
import math
import os
from pathlib import Path
import re
import sqlite3
import statistics
import time
from typing import Any, Callable, Mapping, Sequence
import urllib.error
import urllib.request

from core.market_intelligence.macro_calendar_engine import (
    DEFAULT_MACRO_CALENDAR_DB,
    DEFAULT_MACRO_CALENDAR_LATEST_JSON,
    MacroCalendarStore,
)
from core.market_intelligence.news_intel import (
    DEFAULT_NEWS_DB,
    DEFAULT_NEWS_ENV_PATH,
    DEFAULT_OHLCV_DB,
    DEFAULT_ROLLUP_BAR_SEC,
    _lookup_closed_rollup_bar,
    classify_action_ladder,
    classify_event_status,
    is_cluster_factually_verified,
)
from core.market_intelligence.v33_brain.contracts import (
    DEFAULT_POD_OUTPUT_DIR,
    TEHRAN_TZ,
    epoch_to_utc_iso,
    utc_now_iso,
)

# V3.3 migration: the legacy ``pod_orchestrator.eval_ledger`` module was
# retired.  The VIP publisher keeps its own canonical series names, dead-bands,
# log-return helper and a default ledger path under the v3.3 data directory
# (which does not exist yet, so ``compute_eval_track_record`` reports
# ``available: False`` without failing any news/macro/market cycle).
ABSHODEH_SERIES = "ABSHODEH_PAPER_TOMORROW"
HERAT_SERIES = "HERAT_PAPER_TOMORROW"
XAU_SERIES = "XAUUSD"
EVAL_DEADBAND_BPS: dict[str, dict[str, float]] = {
    ABSHODEH_SERIES: {"30m": 10.0, "60m": 15.0, "120m": 20.0, "240m": 25.0},
    HERAT_SERIES: {"30m": 10.0, "60m": 15.0, "120m": 20.0, "240m": 25.0},
    XAU_SERIES: {"30m": 8.0, "60m": 12.0, "240m": 25.0},
}
DEFAULT_V3_EVAL_LEDGER_DB = DEFAULT_POD_OUTPUT_DIR / "v33_eval_ledger.sqlite3"


def log_return_bps(origin_price: float, target_price: float) -> float | None:
    """Exact log return in bps, ``None`` when either price is not finite/positive."""

    try:
        origin = float(origin_price)
        target = float(target_price)
    except (TypeError, ValueError):
        return None
    if not (math.isfinite(origin) and math.isfinite(target)):
        return None
    if origin <= 0.0 or target <= 0.0:
        return None
    return 10_000.0 * math.log(target / origin)


VIP_TELEGRAM_SCHEMA_VERSION = "v3_vip_telegram_v1"
DEFAULT_VIP_TELEGRAM_LATEST_JSON = (
    DEFAULT_POD_OUTPUT_DIR / "vip_telegram_latest.json"
)
DEFAULT_MASTER_BRAIN_4A_JSON = (
    DEFAULT_POD_OUTPUT_DIR / "master_brain_4a_latest.json"
)
DEFAULT_MASTER_BRAIN_4B_JSON = (
    DEFAULT_POD_OUTPUT_DIR / "master_brain_4b_latest.json"
)
DEFAULT_DESK_XAU_JSON = DEFAULT_POD_OUTPUT_DIR / "desk_xau_latest.json"
DEFAULT_DESK_HERAT_JSON = DEFAULT_POD_OUTPUT_DIR / "desk_herat_latest.json"
DEFAULT_DESK_BUBBLE_JSON = DEFAULT_POD_OUTPUT_DIR / "desk_bubble_latest.json"

DEFAULT_HTTP_TIMEOUT_SEC = 15
TELEGRAM_MAX_HTML_CHARS = 3950

#: Dispatch statuses that MUST block any re-send of the same ``dispatch_key``.
#: ``ERROR`` is a confirmed non-delivery and intentionally does not block, while
#: ``PENDING_SEND`` / ``AMBIGUOUS_SEND_ERROR`` guard against double-posting a
#: message whose delivery state is unknown. ``RETRACTED`` is an edit of an
#: already-delivered message, so it keeps blocking too.
DISPATCH_BLOCKING_STATUSES: tuple[str, ...] = (
    "SENT",
    "EDITED",
    "RETRACTED",
    "PENDING_SEND",
    "AMBIGUOUS_SEND_ERROR",
)

#: Canonical VIP post types.
VIP_POST_TYPES: tuple[str, ...] = (
    "MONTHLY_CALENDAR",
    "WEEKLY_ROADMAP",
    "PRE_EVENT_BRIEF",
    "RELEASE_STAGE1",
    "RELEASE_STAGE2",
    "BREAKING_NEWS",
    "VERIFIED_TECH_BRIEF",
    "WEEKLY_TRANSPARENCY",
    "RETRACTION_OR_CORRECTION",
)

#: Experimental cadence / quality-gate priors (all auditable, never hidden).
VIP_TELEGRAM_DEFAULT_PRIORS: dict[str, Any] = {
    "pre_event_min_lead_sec": 2 * 3600,
    "pre_event_max_lead_sec": 18 * 3600,
    "stage1_max_age_sec": 15 * 60,
    "stage2_min_wait_sec": 10 * 60,
    "stage2_max_wait_sec": 45 * 60,
    "breaking_max_age_sec": 3 * 3600,
    "breaking_max_per_cycle": 3,
    "tech_brief_max_conflict": 0.25,
    "tech_brief_max_trap_risk": 0.45,
    "tech_brief_min_track_samples": 20,
    "tech_brief_min_track_days": 3,
    "tech_brief_min_balanced_acc": 0.52,
    "tech_brief_slot_hours": 4,
    "transparency_lookback_days": 7,
    "transparency_min_settled": 6,
    "tape_confirm_xau_bps": 15.0,
    "tape_confirm_domestic_bps": 25.0,
    "retraction_lookback_sec": 48 * 3600,
    "experimental_prior": True,
}

_FA_DIGITS = str.maketrans("0123456789", "۰۱۲۳۴۵۶۷۸۹")

_COUNTRY_FLAG_FA: dict[str, str] = {
    "US": "🇺🇸 آمریکا",
    "CN": "🇨🇳 چین",
    "EU": "🇪🇺 اروپا",
    "JP": "🇯🇵 ژاپن",
    "UK": "🇬🇧 بریتانیا",
    "IR": "🇮🇷 ایران",
}

_CHANNEL_FA: dict[str, str] = {
    "XAU": "اونس جهانی",
    "HERAT": "دلار هرات",
    "BUBBLE": "حباب آبشده",
}

_JALALI_MONTHS_FA: tuple[str, ...] = (
    "",
    "فروردین",
    "اردیبهشت",
    "خرداد",
    "تیر",
    "مرداد",
    "شهریور",
    "مهر",
    "آبان",
    "آذر",
    "دی",
    "بهمن",
    "اسفند",
)

_WEEKDAY_FA: tuple[str, ...] = (
    "دوشنبه",
    "سه‌شنبه",
    "چهارشنبه",
    "پنج‌شنبه",
    "جمعه",
    "شنبه",
    "یکشنبه",
)

_TELEGRAM_DISPATCHES_DDL = """
CREATE TABLE IF NOT EXISTS telegram_dispatches (
    dispatch_key TEXT PRIMARY KEY,
    post_type TEXT NOT NULL,
    publisher TEXT NOT NULL,
    channel_id TEXT DEFAULT '',
    status TEXT NOT NULL,
    message_id TEXT DEFAULT '',
    reply_to_message_id TEXT DEFAULT '',
    related_event_id TEXT DEFAULT '',
    related_cluster_id INTEGER,
    content_hash TEXT DEFAULT '',
    html_preview TEXT DEFAULT '',
    error_text TEXT DEFAULT '',
    created_epoch INTEGER NOT NULL,
    sent_epoch INTEGER,
    edited_epoch INTEGER,
    retracted_epoch INTEGER,
    meta_json TEXT DEFAULT '{}'
);

CREATE INDEX IF NOT EXISTS idx_tg_dispatches_type_status
    ON telegram_dispatches(post_type, status, created_epoch DESC);

CREATE INDEX IF NOT EXISTS idx_tg_dispatches_event
    ON telegram_dispatches(related_event_id);

CREATE INDEX IF NOT EXISTS idx_tg_dispatches_cluster
    ON telegram_dispatches(related_cluster_id);
"""


# ---------------------------------------------------------------------------
# Small stdlib formatting, Jalali, IO, and secret-hygiene helpers
# ---------------------------------------------------------------------------


def _f(value: Any, default: float = 0.0) -> float:
    try:
        out = float(value)
    except (TypeError, ValueError):
        return float(default)
    return out if math.isfinite(out) else float(default)


def _opt_float(value: Any) -> float | None:
    if value is None:
        return None
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    return out if math.isfinite(out) else None


def _fa_digits(text: Any) -> str:
    return str(text or "").translate(_FA_DIGITS)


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


def _tehran_dt(epoch: int | float) -> datetime:
    return datetime.fromtimestamp(int(epoch), tz=timezone.utc).astimezone(TEHRAN_TZ)


def format_tehran_jalali(epoch: int | float, *, include_weekday: bool = True) -> str:
    dt = _tehran_dt(epoch)
    jy, jm, jd = _to_jalali(dt.year, dt.month, dt.day)
    month_name = _JALALI_MONTHS_FA[jm] if 1 <= jm <= 12 else str(jm)
    wd = _WEEKDAY_FA[dt.weekday()]
    clock = f"{dt.hour:02d}:{dt.minute:02d}"
    if include_weekday:
        return _fa_digits(f"{wd} {jd} {month_name} {jy} · ساعت {clock} تهران")
    return _fa_digits(f"{jy:04d}/{jm:02d}/{jd:02d} - {clock} تهران")


def _fmt_num(value: Any, unit: str = "") -> str:
    val = _opt_float(value)
    if val is None:
        return "—"
    if abs(val - round(val)) < 1e-6 and abs(val) >= 10:
        num_txt = f"{int(round(val)):,}"
    else:
        num_txt = f"{val:,.2f}".rstrip("0").rstrip(".")
    u = str(unit or "").strip()
    return _fa_digits(f"{num_txt}{u}" if u else num_txt)


def _fmt_toman(value: Any) -> str:
    val = _opt_float(value)
    if val is None or val <= 0:
        return "—"
    return _fa_digits(f"{int(round(val)):,} تومان")


def _fmt_bps(value: Any) -> str:
    val = _opt_float(value)
    if val is None:
        return "—"
    return _fa_digits(f"{val:+.1f} bps")


def _fmt_pct(prob: Any) -> str:
    val = _opt_float(prob)
    if val is None:
        return "—"
    return _fa_digits(f"{int(round(max(0.0, min(1.0, val)) * 100))}٪")


def _content_hash(html_text: str) -> str:
    return hashlib.sha256(str(html_text or "").encode("utf-8")).hexdigest()[:24]


def _scrub_secret(text: Any, secrets: Sequence[str] = ()) -> str:
    cleaned = " ".join(str(text or "").split())[:240]
    for secret in secrets:
        tok = str(secret or "").strip()
        if len(tok) >= 8 and tok in cleaned:
            cleaned = cleaned.replace(tok, "[REDACTED]")
    return cleaned


def _write_json_atomic(path: Path | str, payload: Mapping[str, Any]) -> Path:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(f".{target.name}.{os.getpid()}.tmp")
    with tmp.open("w", encoding="utf-8") as handle:
        json.dump(payload, handle, ensure_ascii=False, sort_keys=True, indent=2)
        handle.write("\n")
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(tmp, target)
    return target


def _load_json_safe(path: Path | str | None) -> dict[str, Any]:
    if path is None:
        return {}
    target = Path(path)
    if not target.exists():
        return {}
    try:
        data = json.loads(target.read_text(encoding="utf-8"))
        return dict(data) if isinstance(data, Mapping) else {}
    except (OSError, ValueError):
        return {}


def _open_readonly_sqlite(path: Path | str | None) -> sqlite3.Connection | None:
    if path is None:
        return None
    target = Path(path)
    if not target.exists():
        return None
    for suffix in ("mode=ro", "immutable=1"):
        try:
            conn = sqlite3.connect(
                f"file:{target}?{suffix}", uri=True, timeout=10.0
            )
            conn.row_factory = sqlite3.Row
            return conn
        except sqlite3.Error:
            continue
    return None


def resolve_vip_telegram_priors(
    priors: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    resolved = dict(VIP_TELEGRAM_DEFAULT_PRIORS)
    for key, value in dict(priors or {}).items():
        resolved[str(key)] = value
    resolved["experimental_prior"] = True
    return resolved


def load_vip_telegram_config(
    env_path: Path | str | None = DEFAULT_NEWS_ENV_PATH,
) -> dict[str, Any]:
    """Read VIP Telegram credentials & explicit owner go-live toggle.

    Checks ``VIP_TG_BOT_TOKEN`` / ``VIP_TG_CHANNEL_ID`` first, falling back to
    ``NEWS_TG_BOT_TOKEN`` / ``NEWS_TG_CHANNEL_ID``. Live sending is strictly
    OFF unless ``VIP_TG_LIVE_ENABLED`` is truthy (``1/true/yes/on``).
    """

    keys = (
        "VIP_TG_BOT_TOKEN",
        "VIP_TG_CHANNEL_ID",
        "VIP_TG_LIVE_ENABLED",
        "NEWS_TG_BOT_TOKEN",
        "NEWS_TG_CHANNEL_ID",
    )
    vals: dict[str, str] = {
        k: str(os.environ.get(k) or "").strip() for k in keys
    }
    path = Path(env_path) if env_path is not None else DEFAULT_NEWS_ENV_PATH
    if path.exists():
        try:
            for line in path.read_text(encoding="utf-8").splitlines():
                stripped = line.strip()
                if not stripped or stripped.startswith("#") or "=" not in stripped:
                    continue
                k, v = stripped.split("=", 1)
                key = k.strip()
                if key in vals and not vals[key]:
                    vals[key] = v.strip().strip('"').strip("'")
        except OSError:
            pass
    bot_token = vals["VIP_TG_BOT_TOKEN"] or vals["NEWS_TG_BOT_TOKEN"]
    channel_id = vals["VIP_TG_CHANNEL_ID"] or vals["NEWS_TG_CHANNEL_ID"]
    channel_id = re.sub(r"(?i)^id\s*:\s*", "", channel_id).strip()
    live_flag = vals["VIP_TG_LIVE_ENABLED"].strip().lower() in (
        "1",
        "true",
        "yes",
        "on",
    )
    return {
        "bot_token": bot_token,
        "channel_id": channel_id,
        "live_enabled": live_flag,
        "configured": bool(bot_token and channel_id),
        "using_vip_override": bool(
            vals["VIP_TG_BOT_TOKEN"] or vals["VIP_TG_CHANNEL_ID"]
        ),
    }


# ---------------------------------------------------------------------------
# Shared Telegram Dispatches Ledger (Single Ownership across both publishers)
# ---------------------------------------------------------------------------


def ensure_telegram_dispatches_schema(conn: sqlite3.Connection) -> None:
    """Create the shared ``telegram_dispatches`` ledger table if absent."""

    conn.executescript(_TELEGRAM_DISPATCHES_DDL)


class TelegramDispatchStore:
    """Shared SQLite dispatch registry (inside ``news_intel.sqlite3``).

    Used by BOTH ``vip_telegram_publisher.py`` and ``news_telegram_publisher.py``
    so duplicate alerts are structurally impossible and retractions/corrections
    can cleanly edit previously delivered messages via ``message_id``.
    """

    def __init__(self, db_path: Path | str = DEFAULT_NEWS_DB) -> None:
        self.db_path = Path(db_path)

    def _connect(self) -> sqlite3.Connection:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self.db_path), timeout=30.0)
        conn.row_factory = sqlite3.Row
        ensure_telegram_dispatches_schema(conn)
        return conn

    def init_schema(self) -> None:
        conn = self._connect()
        try:
            conn.commit()
        finally:
            conn.close()

    def get_dispatch(self, dispatch_key: str) -> dict[str, Any] | None:
        if not self.db_path.exists():
            return None
        conn = _open_readonly_sqlite(self.db_path)
        if conn is None:
            return None
        try:
            row = conn.execute(
                "SELECT * FROM telegram_dispatches WHERE dispatch_key = ?",
                (str(dispatch_key),),
            ).fetchone()
            return None if row is None else dict(row)
        except sqlite3.Error:
            return None
        finally:
            conn.close()

    def is_dispatched(self, dispatch_key: str) -> bool:
        """True if ``dispatch_key`` was already delivered or is in flight.

        ``RETRACTED`` still counts as delivered: a retraction is an *edit* of an
        already-published message, so re-sending the same key would double-post.
        ``ERROR`` (a confirmed non-delivery) intentionally does NOT block, while
        ``PENDING_SEND`` / ``AMBIGUOUS_SEND_ERROR`` prevent any automatic retry
        from double-posting a message whose delivery state is unknown.
        """

        row = self.get_dispatch(dispatch_key)
        if row is None:
            return False
        return str(row.get("status") or "").upper() in DISPATCH_BLOCKING_STATUSES

    def reserve_pending_dispatch(
        self,
        *,
        dispatch_key: str,
        post_type: str,
        publisher: str,
        now_epoch: int,
        channel_id: str = "",
        reply_to_message_id: str = "",
        related_event_id: str = "",
        related_cluster_id: int | None = None,
        html_preview: str = "",
        meta: Mapping[str, Any] | None = None,
    ) -> bool:
        """Atomically reserve ``dispatch_key`` with ``status=PENDING_SEND``.

        ``BEGIN IMMEDIATE`` takes the write lock before reading the blocking
        state, so two concurrent publisher processes can never both send the
        same alert. Returns ``False`` when a blocking row already exists.
        """

        conn = self._connect()
        try:
            conn.isolation_level = None
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT status, created_epoch FROM telegram_dispatches WHERE dispatch_key = ?",
                (str(dispatch_key),),
            ).fetchone()
            created_epoch = int(now_epoch)
            if row is not None:
                status = str(row["status"] or "").upper()
                if status in DISPATCH_BLOCKING_STATUSES:
                    conn.execute("ROLLBACK")
                    return False
                try:
                    created_epoch = int(row["created_epoch"] or now_epoch)
                except (TypeError, ValueError):
                    created_epoch = int(now_epoch)
            conn.execute(
                """
                INSERT OR REPLACE INTO telegram_dispatches (
                    dispatch_key, post_type, publisher, channel_id, status,
                    message_id, reply_to_message_id, related_event_id,
                    related_cluster_id, content_hash, html_preview, error_text,
                    created_epoch, sent_epoch, edited_epoch, retracted_epoch, meta_json
                ) VALUES (?, ?, ?, ?, 'PENDING_SEND', '', ?, ?, ?, ?, ?, '', ?, NULL, NULL, NULL, ?)
                """,
                (
                    str(dispatch_key),
                    str(post_type),
                    str(publisher),
                    str(channel_id or ""),
                    str(reply_to_message_id or ""),
                    str(related_event_id or ""),
                    None if related_cluster_id is None else int(related_cluster_id),
                    _content_hash(html_preview),
                    str(html_preview or "")[:4000],
                    created_epoch,
                    json.dumps(dict(meta or {}), ensure_ascii=False, default=str),
                ),
            )
            conn.execute("COMMIT")
            return True
        except sqlite3.Error:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            return False
        finally:
            conn.close()

    def record_dispatch(
        self,
        *,
        dispatch_key: str,
        post_type: str,
        publisher: str,
        status: str,
        now_epoch: int,
        channel_id: str = "",
        message_id: str = "",
        reply_to_message_id: str = "",
        related_event_id: str = "",
        related_cluster_id: int | None = None,
        html_preview: str = "",
        error_text: str = "",
        meta: Mapping[str, Any] | None = None,
    ) -> None:
        """Upsert one dispatch audit row (never overwrites an existing SENT with DRY_RUN)."""

        existing = self.get_dispatch(dispatch_key)
        if (
            existing is not None
            and str(existing.get("status") or "").upper() in DISPATCH_BLOCKING_STATUSES
            and str(status).upper() in ("DRY_RUN", "SUPPRESSED")
        ):
            return
        conn = self._connect()
        try:
            sent_epoch = int(now_epoch) if str(status).upper() == "SENT" else (
                existing.get("sent_epoch") if existing else None
            )
            conn.execute(
                """
                INSERT OR REPLACE INTO telegram_dispatches (
                    dispatch_key, post_type, publisher, channel_id, status,
                    message_id, reply_to_message_id, related_event_id,
                    related_cluster_id, content_hash, html_preview, error_text,
                    created_epoch, sent_epoch, edited_epoch, retracted_epoch, meta_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    str(dispatch_key),
                    str(post_type),
                    str(publisher),
                    str(channel_id or ""),
                    str(status).upper(),
                    str(message_id or ""),
                    str(reply_to_message_id or ""),
                    str(related_event_id or ""),
                    None if related_cluster_id is None else int(related_cluster_id),
                    _content_hash(html_preview),
                    str(html_preview or "")[:4000],
                    str(error_text or "")[:300],
                    int(existing["created_epoch"]) if existing and existing.get("created_epoch") else int(now_epoch),
                    sent_epoch,
                    existing.get("edited_epoch") if existing else None,
                    existing.get("retracted_epoch") if existing else None,
                    json.dumps(dict(meta or {}), ensure_ascii=False, default=str),
                ),
            )
            conn.commit()
        finally:
            conn.close()

    def mark_edited_or_retracted(
        self,
        *,
        dispatch_key: str,
        status: str,
        now_epoch: int,
        html_preview: str,
        meta_update: Mapping[str, Any] | None = None,
        error_text: str = "",
    ) -> None:
        conn = self._connect()
        try:
            row = conn.execute(
                "SELECT meta_json, edited_epoch, retracted_epoch FROM telegram_dispatches "
                "WHERE dispatch_key = ?",
                (str(dispatch_key),),
            ).fetchone()
            if row is None:
                return
            try:
                meta = dict(json.loads(str(row["meta_json"] or "{}")))
            except ValueError:
                meta = {}
            meta.update(dict(meta_update or {}))
            st = str(status).upper()
            edited_epoch = int(now_epoch) if st == "EDITED" else row["edited_epoch"]
            retracted_epoch = int(now_epoch) if st == "RETRACTED" else row["retracted_epoch"]
            conn.execute(
                """
                UPDATE telegram_dispatches
                SET status = ?, content_hash = ?, html_preview = ?,
                    edited_epoch = ?, retracted_epoch = ?,
                    error_text = ?, meta_json = ?
                WHERE dispatch_key = ?
                """,
                (
                    st,
                    _content_hash(html_preview),
                    str(html_preview or "")[:4000],
                    edited_epoch,
                    retracted_epoch,
                    str(error_text or "")[:300],
                    json.dumps(meta, ensure_ascii=False, default=str),
                    str(dispatch_key),
                ),
            )
            conn.commit()
        finally:
            conn.close()

    def list_recent_dispatches(
        self,
        *,
        post_types: Sequence[str] | None = None,
        statuses: Sequence[str] | None = None,
        since_epoch: int | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        if not self.db_path.exists():
            return []
        conn = _open_readonly_sqlite(self.db_path)
        if conn is None:
            return []
        clauses: list[str] = []
        args: list[Any] = []
        if post_types:
            ph = ",".join("?" for _ in post_types)
            clauses.append(f"post_type IN ({ph})")
            args.extend(str(p) for p in post_types)
        if statuses:
            ph = ",".join("?" for _ in statuses)
            clauses.append(f"status IN ({ph})")
            args.extend(str(s).upper() for s in statuses)
        if since_epoch is not None:
            clauses.append("created_epoch >= ?")
            args.append(int(since_epoch))
        sql = "SELECT * FROM telegram_dispatches"
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY created_epoch DESC LIMIT ?"
        args.append(max(int(limit), 1))
        try:
            return [dict(r) for r in conn.execute(sql, args).fetchall()]
        except sqlite3.Error:
            return []
        finally:
            conn.close()


# ---------------------------------------------------------------------------
# Telegram Bot API Transport (sendMessage + reply_to_message_id + editMessageText)
# ---------------------------------------------------------------------------


def send_telegram_html(
    bot_token: str,
    channel_id: str,
    html_text: str,
    *,
    reply_to_message_id: str | None = None,
    timeout_sec: int = DEFAULT_HTTP_TIMEOUT_SEC,
) -> tuple[bool, str]:
    """Send one HTML message via Telegram Bot API (optionally threaded)."""

    url = f"https://api.telegram.org/bot{bot_token}/sendMessage"
    payload: dict[str, Any] = {
        "chat_id": str(channel_id),
        "text": str(html_text)[:TELEGRAM_MAX_HTML_CHARS],
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
    }
    if reply_to_message_id and str(reply_to_message_id).strip().isdigit():
        payload["reply_to_message_id"] = int(str(reply_to_message_id).strip())
        payload["allow_sending_without_reply"] = True
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=body,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=max(int(timeout_sec), 1)) as resp:
            parsed = json.loads(resp.read(64_000).decode("utf-8", errors="replace"))
        if bool(parsed.get("ok")):
            msg_id = str(((parsed.get("result") or {}).get("message_id")) or "")
            return True, msg_id
        return False, _scrub_secret(
            parsed.get("description") or "telegram_not_ok", (bot_token,)
        )
    except urllib.error.HTTPError as exc:
        detail = ""
        try:
            detail = exc.read(300).decode("utf-8", errors="replace")
        except OSError:
            pass
        return False, _scrub_secret(f"HTTP_{exc.code}: {detail}", (bot_token,))
    except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError) as exc:
        return False, _scrub_secret(
            f"{type(exc).__name__}: {exc}", (bot_token,)
        )


def edit_telegram_html(
    bot_token: str,
    channel_id: str,
    message_id: str,
    html_text: str,
    *,
    timeout_sec: int = DEFAULT_HTTP_TIMEOUT_SEC,
) -> tuple[bool, str]:
    """Edit an already-sent Telegram message (for retractions & revisions)."""

    if not str(message_id or "").strip().isdigit():
        return False, "invalid_message_id"
    url = f"https://api.telegram.org/bot{bot_token}/editMessageText"
    payload = {
        "chat_id": str(channel_id),
        "message_id": int(str(message_id).strip()),
        "text": str(html_text)[:TELEGRAM_MAX_HTML_CHARS],
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
    }
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=body,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=max(int(timeout_sec), 1)) as resp:
            parsed = json.loads(resp.read(64_000).decode("utf-8", errors="replace"))
        if bool(parsed.get("ok")):
            return True, str(message_id)
        return False, _scrub_secret(
            parsed.get("description") or "telegram_edit_not_ok", (bot_token,)
        )
    except urllib.error.HTTPError as exc:
        detail = ""
        try:
            detail = exc.read(300).decode("utf-8", errors="replace")
        except OSError:
            pass
        return False, _scrub_secret(f"HTTP_{exc.code}: {detail}", (bot_token,))
    except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError) as exc:
        return False, _scrub_secret(
            f"{type(exc).__name__}: {exc}", (bot_token,)
        )


def _invoke_send(
    send_fn: Any,
    token: str,
    channel_id: str,
    html_text: str,
    *,
    reply_to_message_id: str | None = None,
) -> tuple[bool, str]:
    try:
        return send_fn(
            token,
            channel_id,
            html_text,
            reply_to_message_id=reply_to_message_id,
        )
    except TypeError:
        return send_fn(token, channel_id, html_text)


# ---------------------------------------------------------------------------
# Strict Calendar / News / Tape / Technical / Transparency Quality Gates
# ---------------------------------------------------------------------------


UNVERIFIED_SCHEDULE_MARKERS: tuple[str, ...] = (
    "estimated",
    "approximate",
    "unverified",
    "heuristic",
    "recurring_watch",
    "synthetic",
)


def _event_has_announced_schedule(event: Mapping[str, Any]) -> bool:
    """Relaxed calendar gate: official source, timezone, epoch and title.

    Used by the monthly/weekly roadmaps, which may legitimately list an
    approximate (``is_exact_time=False``) official release such as the PBOC
    monthly gold reserves as long as it is explicitly labelled ``زمان تقریبی``.
    """

    if not isinstance(event, Mapping):
        return False
    source = str(event.get("source") or "").strip()
    tz_name = str(event.get("timezone") or "").strip()
    epoch = int(_f(event.get("event_epoch"), 0.0))
    title = str(event.get("title_fa") or event.get("title_en") or "").strip()
    if not (source and tz_name and epoch > 0 and title):
        return False
    source_lower = source.lower()
    if any(marker in source_lower for marker in UNVERIFIED_SCHEDULE_MARKERS):
        return False
    return True


def _event_has_verified_schedule(event: Mapping[str, Any]) -> bool:
    """Strict calendar gate for any *actionable* VIP alert.

    Approximate/heuristic/recurring watch schedules are NEVER verified: the
    publisher may only promise an exact release instant when the source says so.
    """

    if not _event_has_announced_schedule(event):
        return False
    if bool(event.get("is_exact_time", False)) is not True:
        return False
    if event.get("schedule_confirmed", True) is False:
        return False
    return True


def _is_end_of_month_window(now_epoch: int) -> tuple[bool, str]:
    """True on the last day of the Gregorian month (18:00-23:59 Tehran)."""

    dt = _tehran_dt(now_epoch)
    tomorrow = dt + timedelta(days=1)
    if tomorrow.month != dt.month and dt.hour >= 18:
        target_ym = f"{tomorrow.year:04d}-{tomorrow.month:02d}"
        return True, target_ym
    return False, f"{dt.year:04d}-{dt.month:02d}"


def _is_monday_roadmap_window(now_epoch: int) -> tuple[bool, str]:
    """True on Mondays 08:00-10:59 Tehran (target 08:30 Tehran)."""

    dt = _tehran_dt(now_epoch)
    iso_year, iso_week, _ = dt.isocalendar()
    week_key = f"{iso_year:04d}-W{iso_week:02d}"
    return bool(dt.weekday() == 0 and 8 <= dt.hour < 11), week_key


def _is_transparency_window(now_epoch: int) -> tuple[bool, str]:
    """True on Fridays 19:00-22:59 Tehran (fallback Sunday 08:00-10:59)."""

    dt = _tehran_dt(now_epoch)
    iso_year, iso_week, _ = dt.isocalendar()
    week_key = f"{iso_year:04d}-W{iso_week:02d}"
    in_window = (dt.weekday() == 4 and 19 <= dt.hour < 23) or (
        dt.weekday() == 6 and 8 <= dt.hour < 11
    )
    return bool(in_window), week_key


def evaluate_breaking_news_vip_gate(row: Mapping[str, Any]) -> tuple[bool, str]:
    """Strict factual gate for VIP breaking news (Plan §10).

    Requires ALL of:
      1. ``is_factually_verified == True`` (``>= 2`` distinct independent
         sources OR Tier-1 official reliability ``>= 0.85`` — NEVER a
         single-source rumor even if the tape moved!).
      2. ``event_status == 'OCCURRED'`` (NEVER ``DENIED``, ``CANCELLED``,
         ``SPECULATION`` or ``CORRECTED``).
      3. ``action_ladder IN ('L3_POLICY_ACTION', 'L4_KINETIC_CLOSURE')`` OR
         verified ``is_bazaar_policy == 1``.
      4. ``relevance == 'HIGH'`` and not a merged duplicate cluster.
    """

    if row.get("canonical_cluster_id") is not None:
        return False, "MERGED_DUPLICATE_CLUSTER"
    if str(row.get("relevance") or "").upper() != "HIGH":
        return False, "NOT_HIGH_RELEVANCE"

    title = str(row.get("canonical_title") or row.get("headline_fa") or "")
    body = str(row.get("canonical_body") or row.get("summary_fa") or "")
    raw_status = str(row.get("event_status") or "").strip().upper()
    event_status = raw_status or classify_event_status(title, body)
    if event_status != "OCCURRED":
        return False, f"EVENT_STATUS_{event_status or 'MISSING'}"

    if "is_factually_verified" in row and row.get("is_factually_verified") is not None:
        factually_verified = bool(int(_f(row.get("is_factually_verified"), 0.0)))
    else:
        factually_verified = is_cluster_factually_verified(
            source_ids=str(row.get("source_ids_json") or "[]"),
            max_reliability=_f(row.get("max_reliability"), 0.0),
            event_status=event_status,
            novelty=str(row.get("novelty") or "NEW_CATALYST"),
        )
    if not factually_verified:
        return False, "UNVERIFIED_SINGLE_SOURCE_RUMOR"

    is_bazaar = bool(int(_f(row.get("is_bazaar_policy"), 0.0)))
    raw_ladder = str(row.get("action_ladder") or "").strip().upper()
    ladder = raw_ladder or classify_action_ladder(
        title,
        body,
        category=str(row.get("category") or "OTHER"),
        is_bazaar_policy=is_bazaar,
        event_status=event_status,
    )
    if ladder not in ("L3_POLICY_ACTION", "L4_KINETIC_CLOSURE") and not is_bazaar:
        return False, f"LADDER_BELOW_L3_{ladder or 'NONE'}"
    return True, "VERIFIED_VIP_BREAKING"


def measure_release_tape_reaction(
    event_epoch: int,
    *,
    channels: Sequence[str],
    ohlcv_db_path: Path | str = DEFAULT_OHLCV_DB,
    now_epoch: int,
    priors: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Strictly causal 5m OHLCV tape reaction between ``event_epoch`` and ``now_epoch``."""

    resolved = resolve_vip_telegram_priors(priors)
    xau_thresh = _f(resolved.get("tape_confirm_xau_bps"), 15.0)
    dom_thresh = _f(resolved.get("tape_confirm_domestic_bps"), 25.0)
    out: dict[str, Any] = {
        "available": False,
        "elapsed_min": round(max(0.0, (int(now_epoch) - int(event_epoch)) / 60.0), 1),
        "moves_bps": {},
        "verdict": "NO_DATA",
        "verdict_fa": "دادهٔ تیک بازار در دسترس نیست",
        "primary_symbol": "",
        "primary_bps": 0.0,
    }
    conn = _open_readonly_sqlite(ohlcv_db_path)
    if conn is None:
        return out
    ch_set = {str(c).upper() for c in (channels or ())}
    symbols: list[str] = []
    if "XAU" in ch_set or not ch_set:
        symbols.append(XAU_SERIES)
    if "HERAT" in ch_set or "BUBBLE" in ch_set or not ch_set:
        for s in (HERAT_SERIES, "USDT_IRT", ABSHODEH_SERIES):
            if s not in symbols:
                symbols.append(s)
    moves: dict[str, float] = {}
    try:
        for sym in symbols:
            orig = _lookup_closed_rollup_bar(
                conn,
                series_code=sym,
                as_of_epoch=int(event_epoch),
                min_bar_epoch=int(event_epoch) - 12 * 3600,
            )
            if orig is None:
                continue
            curr = _lookup_closed_rollup_bar(
                conn,
                series_code=sym,
                as_of_epoch=int(now_epoch),
                min_bar_epoch=int(orig[0]) + DEFAULT_ROLLUP_BAR_SEC,
            )
            if curr is None:
                continue
            ret = log_return_bps(float(orig[1]), float(curr[1]))
            if ret is not None:
                moves[sym] = round(float(ret), 2)
    finally:
        conn.close()

    if not moves:
        return out
    out["available"] = True
    out["moves_bps"] = moves
    primary_sym = XAU_SERIES if XAU_SERIES in moves else max(
        moves, key=lambda s: abs(moves[s])
    )
    primary_bps = float(moves[primary_sym])
    thresh = xau_thresh if primary_sym == XAU_SERIES else dom_thresh
    out["primary_symbol"] = primary_sym
    out["primary_bps"] = primary_bps
    if abs(primary_bps) >= thresh:
        out["verdict"] = "TAPE_CONFIRMED_MOVE"
        out["verdict_fa"] = "واکنش معنادار و تأییدشده روی نمودار"
    else:
        out["verdict"] = "PRICED_IN_OR_MUTED"
        out["verdict_fa"] = "واکنش خنثی / احتمالاً از پیش در قیمت لحاظ شده (پیش‌خور)"
    return out


def compute_eval_track_record(
    eval_ledger_db_path: Path | str | None,
    *,
    as_of_epoch: int,
    lookback_days: int = 7,
    branch_id: str = "brain_final_4b",
    fallback_branch_id: str = "quant_core_4a",
) -> dict[str, Any]:
    """Causal transparency & track-record metrics from ``v3_eval_ledger.sqlite3``.

    Discloses BOTH **avoided traps** AND **missed opportunities (false
    abstentions)** alongside balanced UP/DOWN accuracy, MAE vs ``unchanged_zero_dist``
    and ``v2_main_scenario``, and 80% coverage — zero cherry-picking.
    """

    empty: dict[str, Any] = {
        "available": False,
        "branch_id": str(branch_id),
        "lookback_days": int(lookback_days),
        "settled_samples": 0,
        "distinct_days": 0,
        "mae_bps": None,
        "mae_unchanged_bps": None,
        "mae_v2_bps": None,
        "mae_delta_vs_unchanged": None,
        "coverage_80_pct": None,
        "call_rate": 0.0,
        "range_rate": 0.0,
        "abstain_rate": 0.0,
        "up_calls": 0,
        "up_hits": 0,
        "up_hit_rate": None,
        "down_calls": 0,
        "down_hits": 0,
        "down_hit_rate": None,
        "balanced_directional_acc": None,
        "abstained_total": 0,
        "avoided_traps": 0,
        "missed_opportunities": 0,
        "neutral_abstains": 0,
    }
    conn = _open_readonly_sqlite(eval_ledger_db_path)
    if conn is None:
        return empty
    start_epoch = int(as_of_epoch) - max(int(lookback_days), 1) * 86_400

    def _query_branch(bid: str) -> list[sqlite3.Row]:
        return conn.execute(
            """
            SELECT s.tick_epoch, s.horizon, s.tehran_date, s.native_actual_bps,
                   s.native_err_bps, s.native_winkler_80_bps,
                   s.native_in_band_80, s.native_event_brier,
                   p.decision_state, p.abstain_reason, p.p50_bps, p.p10_bps, p.p90_bps
            FROM eval_branch_scores s
            JOIN eval_branch_predictions p
              ON p.tick_epoch = s.tick_epoch
             AND p.horizon = s.horizon
             AND p.branch_id = s.branch_id
            WHERE s.branch_id = ?
              AND p.available = 1
              AND s.settled_epoch IS NOT NULL
              AND s.settled_epoch <= ?
              AND s.tick_epoch >= ?
            ORDER BY s.tick_epoch ASC
            """,
            (str(bid), int(as_of_epoch), int(start_epoch)),
        ).fetchall()

    try:
        active_branch = str(branch_id)
        rows = _query_branch(active_branch)
        if not rows and fallback_branch_id and fallback_branch_id != active_branch:
            active_branch = str(fallback_branch_id)
            rows = _query_branch(active_branch)
        if not rows:
            return empty

        # Load matched baselines on exact (tick_epoch, horizon) keys
        keys = {(int(r["tick_epoch"]), str(r["horizon"])) for r in rows}
        base_map: dict[str, dict[tuple[int, str], float]] = {
            "unchanged_zero_dist": {},
            "v2_main_scenario": {},
        }
        for ref_bid in base_map:
            ref_rows = conn.execute(
                """
                SELECT s.tick_epoch, s.horizon, s.native_err_bps
                FROM eval_branch_scores s
                JOIN eval_branch_predictions p
                  ON p.tick_epoch = s.tick_epoch
                 AND p.horizon = s.horizon
                 AND p.branch_id = s.branch_id
                WHERE s.branch_id = ?
                  AND p.available = 1
                  AND s.settled_epoch IS NOT NULL
                  AND s.settled_epoch <= ?
                  AND s.tick_epoch >= ?
                """,
                (ref_bid, int(as_of_epoch), int(start_epoch)),
            ).fetchall()
            for rr in ref_rows:
                k = (int(rr["tick_epoch"]), str(rr["horizon"]))
                err = _opt_float(rr["native_err_bps"])
                if k in keys and err is not None:
                    base_map[ref_bid][k] = abs(float(err))
    except sqlite3.Error:
        return empty
    finally:
        conn.close()

    abs_errs: list[float] = []
    covs: list[float] = []
    days: set[str] = set()
    up_calls = up_hits = down_calls = down_hits = range_calls = 0
    abstained = avoided_traps = missed_opps = neutral_abstains = 0
    matched_unch_agent: list[float] = []
    matched_unch_ref: list[float] = []
    matched_v2_ref: list[float] = []

    for r in rows:
        k = (int(r["tick_epoch"]), str(r["horizon"]))
        horizon = str(r["horizon"])
        deadband = _f((EVAL_DEADBAND_BPS.get(ABSHODEH_SERIES) or {}).get(horizon), 15.0)
        actual = _opt_float(r["native_actual_bps"])
        err = _opt_float(r["native_err_bps"])
        p50 = _opt_float(r["p50_bps"])
        decision = str(r["decision_state"] or "ABSTAIN").upper()
        day = str(r["tehran_date"] or "")
        if day:
            days.add(day)
        if err is not None:
            aerr = abs(float(err))
            abs_errs.append(aerr)
            if k in base_map["unchanged_zero_dist"]:
                matched_unch_agent.append(aerr)
                matched_unch_ref.append(base_map["unchanged_zero_dist"][k])
            if k in base_map["v2_main_scenario"]:
                matched_v2_ref.append(base_map["v2_main_scenario"][k])
        cov = _opt_float(r["native_in_band_80"])
        if cov is not None:
            covs.append(float(cov))

        if decision == "CALL_UP":
            up_calls += 1
            if actual is not None and actual > deadband:
                up_hits += 1
        elif decision == "CALL_DOWN":
            down_calls += 1
            if actual is not None and actual < -deadband:
                down_hits += 1
        elif decision == "CALL_RANGE":
            range_calls += 1
        else:
            # Honest abstention audit: avoided traps vs missed opportunities!
            abstained += 1
            if actual is None:
                neutral_abstains += 1
            elif p50 is not None and abs(p50) >= 0.5 * deadband:
                # Had a directional lean but chose to abstain:
                same_sign = (p50 > 0 and actual > deadband) or (
                    p50 < 0 and actual < -deadband
                )
                opposite_sign = (p50 > 0 and actual < -deadband) or (
                    p50 < 0 and actual > deadband
                )
                if opposite_sign:
                    avoided_traps += 1
                elif same_sign:
                    missed_opps += 1
                else:
                    neutral_abstains += 1
            else:
                # Flat/uncertain abstention: huge whip (>2*deadband) = avoided trap
                if abs(actual) >= 2.0 * deadband:
                    avoided_traps += 1
                else:
                    neutral_abstains += 1

    total = len(rows)
    up_acc = (up_hits / up_calls) if up_calls > 0 else None
    dn_acc = (down_hits / down_calls) if down_calls > 0 else None
    if up_acc is not None and dn_acc is not None:
        balanced = 0.5 * (up_acc + dn_acc)
    elif up_acc is not None:
        balanced = up_acc
    elif dn_acc is not None:
        balanced = dn_acc
    else:
        balanced = None

    mae = statistics.fmean(abs_errs) if abs_errs else None
    mae_unch = statistics.fmean(matched_unch_ref) if matched_unch_ref else None
    mae_v2 = statistics.fmean(matched_v2_ref) if matched_v2_ref else None
    mae_delta_unch = (
        round(statistics.fmean(matched_unch_agent) - mae_unch, 3)
        if matched_unch_agent and mae_unch is not None
        else None
    )
    return {
        "available": True,
        "branch_id": active_branch,
        "lookback_days": int(lookback_days),
        "settled_samples": int(total),
        "distinct_days": int(len(days)),
        "mae_bps": None if mae is None else round(mae, 2),
        "mae_unchanged_bps": None if mae_unch is None else round(mae_unch, 2),
        "mae_v2_bps": None if mae_v2 is None else round(mae_v2, 2),
        "mae_delta_vs_unchanged": mae_delta_unch,
        "coverage_80_pct": (
            None if not covs else round(statistics.fmean(covs) * 100.0, 1)
        ),
        "call_rate": round((up_calls + down_calls) / total, 4),
        "range_rate": round(range_calls / total, 4),
        "abstain_rate": round(abstained / total, 4),
        "up_calls": int(up_calls),
        "up_hits": int(up_hits),
        "up_hit_rate": None if up_acc is None else round(up_acc, 4),
        "down_calls": int(down_calls),
        "down_hits": int(down_hits),
        "down_hit_rate": None if dn_acc is None else round(dn_acc, 4),
        "balanced_directional_acc": (
            None if balanced is None else round(balanced, 4)
        ),
        "abstained_total": int(abstained),
        "avoided_traps": int(avoided_traps),
        "missed_opportunities": int(missed_opps),
        "neutral_abstains": int(neutral_abstains),
    }


def evaluate_verified_tech_brief_gate(
    *,
    brain_4a: Mapping[str, Any],
    brain_4b: Mapping[str, Any],
    desk_xau: Mapping[str, Any],
    desk_herat: Mapping[str, Any],
    desk_bubble: Mapping[str, Any],
    track_record: Mapping[str, Any],
    priors: Mapping[str, Any] | None = None,
    now_epoch: int | None = None,
) -> tuple[bool, str, str]:
    """4-part quality gate for VIP Verified Technical & Multi-Desk Brief.

    Returns ``(passed, reason, chosen_horizon)``.
    """

    resolved = resolve_vip_telegram_priors(priors)
    tick_4a = (
        int(_f(brain_4a.get("tick_epoch"), 0.0)) if isinstance(brain_4a, Mapping) else 0
    )
    if now_epoch is not None and int(now_epoch) > 0 and tick_4a > 0:
        age_4a = int(now_epoch) - tick_4a
        if not (0 <= age_4a <= 2700):
            return False, "STALE_MASTER_BRAIN_TICK", ""

    horizons_4a = brain_4a.get("horizons") if isinstance(brain_4a, Mapping) else {}
    horizons_4b = brain_4b.get("horizons") if isinstance(brain_4b, Mapping) else {}
    if not isinstance(horizons_4a, Mapping) or not horizons_4a:
        return False, "NO_MASTER_BRAIN_DATA", ""

    # Prefer 60m then 240m directional call
    chosen_h = ""
    chosen_4a: Mapping[str, Any] = {}
    chosen_4b: Mapping[str, Any] = {}
    chosen_dir = ""
    for h in ("60m", "240m"):
        v4a = horizons_4a.get(h)
        if not isinstance(v4a, Mapping):
            continue
        if str(v4a.get("fusion_mode") or "").upper() != "QUANT_CORE_JOINT_MC":
            continue
        if bool(v4a.get("shield_active")) or bool(v4a.get("bazaar_closure_alert")):
            continue
        v4b = horizons_4b.get(h) if isinstance(horizons_4b, Mapping) else None
        branch = None
        if isinstance(v4b, Mapping):
            b_final = (v4b.get("branches") or {}).get("brain_final_4b")
            if isinstance(b_final, Mapping) and bool(b_final.get("available")):
                branch = b_final
        if branch is None:
            branch = v4a.get("quant_branch")
        if not isinstance(branch, Mapping) or not bool(branch.get("available")):
            continue
        dec = str(branch.get("decision_state") or "").upper()
        if dec in ("CALL_UP", "CALL_DOWN"):
            chosen_h = h
            chosen_4a = v4a
            chosen_4b = v4b if isinstance(v4b, Mapping) else {}
            chosen_dir = dec
            break

    if not chosen_h:
        return False, "NO_ACTIVE_DIRECTIONAL_CALL", ""

    # Gate 1B (mandatory): a real Pass-2 Haiku trap critic must exist for the
    # exact winning horizon. A missing/empty 4B payload is NEVER a clean audit.
    if (
        not isinstance(chosen_4b, Mapping)
        or not chosen_4b
        or "trap_risk_score" not in chosen_4b
    ):
        return False, "MISSING_4B_CRITIC_VERIFICATION", chosen_h
    if tick_4a > 0 and int(_f(chosen_4b.get("tick_epoch"), tick_4a)) != tick_4a:
        return False, "MISMATCHED_4B_TICK_EPOCH", chosen_h
    agents_4b = brain_4b.get("agents") if isinstance(brain_4b, Mapping) else None
    if isinstance(agents_4b, Mapping):
        critic_agent = agents_4b.get("haiku_critic")
        if (
            isinstance(critic_agent, Mapping)
            and str(critic_agent.get("status") or "").upper() != "OK"
        ):
            return False, "HAIKU_CRITIC_NOT_OK", chosen_h
    b_final_chosen = (chosen_4b.get("branches") or {}).get("brain_final_4b")
    if not isinstance(b_final_chosen, Mapping) or not bool(
        b_final_chosen.get("available")
    ):
        return False, "MISSING_4B_FINAL_BRANCH", chosen_h
    if str(b_final_chosen.get("decision_state") or "").upper() != chosen_dir:
        return False, "MISMATCHED_4B_FINAL_DECISION", chosen_h

    # Gate 2: High desk alignment (low conflict)
    max_conflict = _f(resolved.get("tech_brief_max_conflict"), 0.25)
    conflict = _f(chosen_4a.get("desk_conflict_score"), 1.0)
    if conflict > max_conflict:
        return False, f"HIGH_DESK_CONFLICT_{conflict:.2f}", chosen_h

    # Gate 2B: every venue actually OPEN for this horizon MUST carry a
    # tick-aligned desk horizon block; only a truly closed venue is skipped.
    xau_open = (
        str(chosen_4a.get("xau_market_state") or "OPEN").upper()
        != "CLOSED_FULL_HORIZON"
    )
    herat_open = (
        str(chosen_4a.get("herat_market_state") or "OPEN").upper()
        != "CLOSED_FULL_HORIZON"
    )
    tehran_open = (
        str(chosen_4a.get("tehran_market_state") or "OPEN").upper()
        != "CLOSED_FULL_HORIZON"
    )
    for is_open, desk_obj in (
        (xau_open, desk_xau),
        (herat_open, desk_herat),
        (tehran_open, desk_bubble),
    ):
        if not is_open:
            continue
        if not isinstance(desk_obj, Mapping) or not desk_obj:
            return False, "MISSING_OR_STALE_OPEN_DESK", chosen_h
        desk_horizons = desk_obj.get("horizons")
        desk_block = (
            desk_horizons.get(chosen_h)
            if isinstance(desk_horizons, Mapping)
            else None
        )
        if not isinstance(desk_block, Mapping) or not desk_block:
            return False, "MISSING_OR_STALE_OPEN_DESK", chosen_h
        if tick_4a > 0 and desk_obj.get("tick_epoch") is not None:
            if int(_f(desk_obj.get("tick_epoch"), 0)) != tick_4a:
                return False, "MISSING_OR_STALE_OPEN_DESK", chosen_h

    # Check open desks do not strongly oppose chosen_dir
    want_sign = 1.0 if chosen_dir == "CALL_UP" else -1.0
    for desk_obj, branch_key in (
        (desk_xau, "fused_branch"),
        (desk_herat, "fused_branch"),
    ):
        dh = (desk_obj.get("horizons") or {}).get(chosen_h) if isinstance(desk_obj, Mapping) else None
        if not isinstance(dh, Mapping):
            continue
        if str(dh.get("fusion_mode") or "").upper() in ("CLOSED_ZERO", "UNAVAILABLE"):
            continue
        br = dh.get(branch_key)
        p50 = _opt_float(br.get("p50_bps")) if isinstance(br, Mapping) else None
        if p50 is not None and p50 * want_sign < -10.0:
            return False, "OPPOSING_OPEN_DESK", chosen_h

    # Gate 3: Passed Haiku trap audit (mandatory 4B critic verified above)
    max_trap = _f(resolved.get("tech_brief_max_trap_risk"), 0.45)
    trap_risk = _f(chosen_4b.get("trap_risk_score"), 0.0)
    trap_flags = list(chosen_4b.get("trap_flags") or [])
    haiku_abstain = bool((chosen_4b.get("meta") or {}).get("haiku_abstain"))
    if trap_risk >= max_trap or haiku_abstain or len(trap_flags) >= 2:
        return False, f"FAILED_HAIKU_TRAP_AUDIT_{trap_risk:.2f}", chosen_h

    # Gate 4: Proven positive historical track record in eval_ledger
    min_samples = int(_f(resolved.get("tech_brief_min_track_samples"), 20))
    min_days = int(_f(resolved.get("tech_brief_min_track_days"), 3))
    min_acc = _f(resolved.get("tech_brief_min_balanced_acc"), 0.52)
    samples = int(_f(track_record.get("settled_samples"), 0))
    days = int(_f(track_record.get("distinct_days"), 0))
    bal_acc = _opt_float(track_record.get("balanced_directional_acc"))
    mae_delta = _opt_float(track_record.get("mae_delta_vs_unchanged"))
    if samples < min_samples or days < min_days:
        return False, "SUPPRESSED_UNPROVEN_TRACK_RECORD", chosen_h
    if bal_acc is None or bal_acc < min_acc:
        return False, "SUPPRESSED_LOW_HISTORICAL_ACCURACY", chosen_h
    if mae_delta is not None and mae_delta > 0.0:
        return False, "SUPPRESSED_MAE_WORSE_THAN_UNCHANGED", chosen_h

    return True, "PASSED_ALL_VIP_TECH_GATES", chosen_h


# ---------------------------------------------------------------------------
# Persian HTML Formatters (Institutional VIP Grade, Clean & Evidence-Bound)
# ---------------------------------------------------------------------------


def _truncate_clean(text: Any, limit: int) -> str:
    """Truncate cleanly at a word boundary without cutting Persian numbers/words."""

    raw = " ".join(str(text or "").split())
    if len(raw) <= limit:
        return raw
    cut = raw[: max(limit - 1, 1)]
    if " " in cut:
        cut = cut.rsplit(" ", 1)[0]
    return cut.rstrip("،,.;:- ") + "…"


def _event_display_title(ev: Mapping[str, Any], *, max_len: int = 115) -> str:
    """Combine Persian title with concise English sub-label when informative."""

    t_fa = str(ev.get("title_fa") or "").strip()
    t_en = str(ev.get("title_en") or "").strip()
    if t_fa and t_en and t_en.lower() != t_fa.lower():
        if "FOMC" in t_fa or "سخنرانی" in t_fa or "CPI" in t_fa or "NFP" in t_fa or len(t_en) <= 45:
            return _truncate_clean(f"{t_fa} ({t_en[:48]})", max_len)
    return _truncate_clean(t_fa or t_en, max_len)
def _channels_fa(channel_map: Sequence[str] | None) -> str:
    labels = [
        _CHANNEL_FA.get(str(c).upper(), str(c))
        for c in (channel_map or ())
        if str(c).strip()
    ]
    return "، ".join(labels) or "بازار طلا"


def format_monthly_calendar_html(
    events: Sequence[Mapping[str, Any]],
    *,
    target_ym: str,
    now_epoch: int,
) -> str:
    """End-of-Month VIP macro calendar across all 6 priority economies."""

    valid = [e for e in events if _event_has_announced_schedule(e)]
    red = [e for e in valid if str(e.get("importance") or "").upper() == "RED_TIER1"]
    orange = [
        e for e in valid if str(e.get("importance") or "").upper() == "ORANGE_TIER2"
    ]
    selected = red[:24] if len(red) >= 12 else (red + orange[: max(0, 18 - len(red))])
    selected.sort(key=lambda e: int(_f(e.get("event_epoch"), 0.0)))

    lines = [
        f"🗓 <b>نقشه راه تقویم اقتصادی ماه آینده ({_fa_digits(target_ym)})</b>",
        "🌍 پوشش ۶ اقتصاد کلیدی (آمریکا، چین، اروپا، ژاپن، بریتانیا، ایران) + حراج شمش/سکه و غول‌های فناوری",
        "",
    ]
    if not selected:
        lines.append("• رویداد تأییدشده‌ای برای ماه آینده ثبت نشده است.")
    else:
        for ev in selected[:22]:
            flag = _COUNTRY_FLAG_FA.get(str(ev.get("country") or "").upper(), "🌐")
            imp_icon = "🔴" if str(ev.get("importance") or "").upper() == "RED_TIER1" else "🟠"
            title = html.escape(_event_display_title(ev, max_len=110))
            dt_fa = format_tehran_jalali(int(_f(ev.get("event_epoch"))), include_weekday=False)
            exact_note = (
                ""
                if bool(ev.get("is_exact_time")) and ev.get("schedule_confirmed", True) is not False
                else " (زمان تقریبی)"
            )
            ch = _channels_fa(ev.get("channel_map"))
            lines.append(
                f"{imp_icon} <b>{title}</b> ({flag})\n"
                f"   🕒 {html.escape(dt_fa)}{exact_note} | اثر: {html.escape(ch)}"
            )
    lines.extend(
        [
            "",
            "──────────────",
            f"📌 <i>تعداد کل رویدادهای مهم رصدشده: {_fa_digits(str(len(red)))} قرمز · {_fa_digits(str(len(orange)))} نارنجی</i>",
            f"🕒 زمان انتشار: {html.escape(format_tehran_jalali(now_epoch))}",
        ]
    )
    return "\n".join(lines)[:TELEGRAM_MAX_HTML_CHARS]


def format_weekly_roadmap_html(
    events: Sequence[Mapping[str, Any]],
    *,
    week_key: str,
    equity_watch: Mapping[str, Any] | None,
    now_epoch: int,
) -> str:
    """Monday 08:30 Tehran Weekly Macro Roadmap."""

    valid = [e for e in events if _event_has_announced_schedule(e)]
    valid.sort(key=lambda e: int(_f(e.get("event_epoch"), 0.0)))
    red = [e for e in valid if str(e.get("importance") or "").upper() == "RED_TIER1"]
    orange = [
        e for e in valid if str(e.get("importance") or "").upper() == "ORANGE_TIER2"
    ]
    picked = (red + orange[:6])[:18]
    picked.sort(key=lambda e: int(_f(e.get("event_epoch"), 0.0)))

    lines = [
        f"📅 <b>نقشه راه اقتصادی هفته پیشِ رو ({_fa_digits(week_key)})</b>",
        "🎯 رویدادهای اثرگذار بر اونس جهانی، دلار هرات و حباب آبشده",
        "",
    ]
    for ev in picked:
        flag = _COUNTRY_FLAG_FA.get(str(ev.get("country") or "").upper(), "🌐")
        imp_icon = "🔴" if str(ev.get("importance") or "").upper() == "RED_TIER1" else "🟠"
        title = html.escape(_event_display_title(ev, max_len=110))
        dt_fa = format_tehran_jalali(int(_f(ev.get("event_epoch"))), include_weekday=True)
        exact_note = (
            ""
            if bool(ev.get("is_exact_time")) and ev.get("schedule_confirmed", True) is not False
            else " (زمان تقریبی)"
        )
        unit = str(ev.get("unit") or "")
        fc = _fmt_num(ev.get("forecast"), unit)
        pv = _fmt_num(ev.get("previous"), unit)
        ch = _channels_fa(ev.get("channel_map"))
        lines.append(
            f"{imp_icon} <b>{title}</b> ({flag})\n"
            f"   🕒 {html.escape(dt_fa)}{exact_note}\n"
            f"   📊 پیش‌بینی: <b>{fc}</b> | قبلی: {pv} | کانال: {html.escape(ch)}"
        )
    eq = equity_watch if isinstance(equity_watch, Mapping) else {}
    eq_tag = str(eq.get("equity_regime_tag") or "").strip()
    if eq_tag:
        lines.extend(["", f"📈 <b>وضعیت بورس آمریکا و فناوری:</b> <code>{html.escape(eq_tag)}</code>"])
    lines.extend(
        [
            "",
            "──────────────",
            "⚠️ <i>در پنجرهٔ ۳۰ دقیقه قبل تا انتشار آمارهای قرمز، شیلد نوسان به‌طور خودکار فعال می‌شود.</i>",
            f"🕒 {html.escape(format_tehran_jalali(now_epoch))}",
        ]
    )
    return "\n".join(lines)[:TELEGRAM_MAX_HTML_CHARS]


def format_pre_event_brief_html(
    event: Mapping[str, Any], *, now_epoch: int
) -> str:
    """Pre-Event Deep Analysis + 3 Scenarios (Above / Inline / Below Forecast)."""

    flag = _COUNTRY_FLAG_FA.get(str(event.get("country") or "").upper(), "🌐")
    title = html.escape(str(event.get("title_fa") or event.get("title_en") or "")[:140])
    dt_fa = format_tehran_jalali(int(_f(event.get("event_epoch"))), include_weekday=True)
    unit = str(event.get("unit") or "")
    fc = _fmt_num(event.get("forecast"), unit)
    pv = _fmt_num(event.get("previous"), unit)
    ch = _channels_fa(event.get("channel_map"))
    src = html.escape(str(event.get("source") or "تقویم رسمی"))
    scenarios = event.get("pre_event_scenarios")
    if not isinstance(scenarios, Mapping):
        scenarios = {}
    companions = list(event.get("companion_indicators") or [])

    lines = [
        f"⏳ <b>تحلیل پیش‌رویداد مهم (RED TIER-1)</b> · {flag}",
        "",
        f"📌 <b>{title}</b>",
        f"🕒 <b>زمان انتشار:</b> {html.escape(dt_fa)}",
        f"📊 <b>پیش‌بینی اجماع:</b> <b>{fc}</b> | <b>عدد قبلی:</b> {pv}",
        f"🎯 <b>بازارهای هدف:</b> {html.escape(ch)}",
        "",
        "🧭 <b>سه سناریوی شرطی و اثر مورد انتظار:</b>",
    ]
    for keys_tuple, label in (
        (("ABOVE_FORECAST", "above_forecast"), "🔺 بالاتر از پیش‌بینی"),
        (("INLINE", "inline_forecast"), "➖ مطابق پیش‌بینی"),
        (("BELOW_FORECAST", "below_forecast"), "🔻 پایین‌تر از پیش‌بینی"),
    ):
        block = None
        for candidate_key in keys_tuple:
            val = scenarios.get(candidate_key)
            if isinstance(val, Mapping):
                block = val
                break
        if isinstance(block, Mapping):
            desc = html.escape(
                _truncate_clean(
                    block.get("note_fa")
                    or block.get("summary_fa")
                    or block.get("bias_fa")
                    or block.get("xau_bias")
                    or "واکنش متعادل",
                    240,
                )
            )
            xau_bps = _opt_float(block.get("expected_xau_bps") or block.get("expected_bps"))
            bub_bps = _opt_float(block.get("expected_bubble_bps"))
            parts: list[str] = []
            if xau_bps is not None and abs(xau_bps) > 1e-6:
                parts.append(f"اونس {_fmt_bps(xau_bps)}")
            if bub_bps is not None and abs(bub_bps) > 1e-6:
                parts.append(f"حباب {_fmt_bps(bub_bps)}")
            bps_txt = f" ({' · '.join(parts)})" if parts else ""
            lines.append(f"• <b>{label}:</b> {desc}{bps_txt}")
        else:
            lines.append(f"• <b>{label}:</b> وابسته به شدت غافلگیری و واکنش اولیهٔ بازده اوراق")

    if companions:
        comp_titles = [
            str(c.get("title_fa") or c.get("title_en") or c)
            if isinstance(c, Mapping)
            else str(c)
            for c in companions[:4]
        ]
        lines.extend(
            [
                "",
                f"🔗 <b>شاخص‌های هم‌زمان (Companion):</b> {html.escape('، '.join(comp_titles))}",
            ]
        )
    lines.extend(
        [
            "",
            "🛡 <b>شیلد مدیریت ریسک:</b> از ۳۰ دقیقه قبل تا تأیید عدد رسمی، سیگنال جهت‌دار مسدود و دو مرحله‌ای منتشر می‌شود.",
            "──────────────",
            f"🗞 منبع تقویم: {src} · {html.escape(format_tehran_jalali(now_epoch, include_weekday=False))}",
        ]
    )
    return "\n".join(lines)[:TELEGRAM_MAX_HTML_CHARS]


def format_release_stage1_html(
    event: Mapping[str, Any], *, now_epoch: int, is_revision: bool = False
) -> str:
    """Stage 1 (T+1..3m): Pure Factual Data Flash (NO premature narrative!)."""

    flag = _COUNTRY_FLAG_FA.get(str(event.get("country") or "").upper(), "🌐")
    title = html.escape(str(event.get("title_fa") or event.get("title_en") or "")[:140])
    unit = str(event.get("unit") or "")
    initial = event.get("initial_actual")
    revised = event.get("revised_actual")
    actual_val = revised if (is_revision and revised is not None) else initial
    fc = _fmt_num(event.get("forecast"), unit)
    pv = _fmt_num(event.get("previous"), unit)
    act = _fmt_num(actual_val, unit)
    sz = _opt_float(event.get("surprise_z"))
    sz_txt = _fa_digits(f"{sz:+.2f}σ") if sz is not None else "—"
    src = html.escape(str(event.get("source") or "منبع رسمی"))

    header = (
        f"🔄 <b>[اصلاحیه رسمی آمار]</b> · {flag}"
        if is_revision
        else f"⚡ <b>انتشار فوری آمار اقتصادی (مرحله ۱ — داده‌های قطعی)</b> · {flag}"
    )
    lines = [
        header,
        "",
        f"📌 <b>{title}</b>",
        f"📥 <b>عدد منتشرشده:</b> <b>{act}</b>",
    ]
    if is_revision and initial is not None:
        lines.append(f"📎 <b>عدد اولیه قبلی:</b> {_fmt_num(initial, unit)}")
    lines.extend(
        [
            f"🎯 <b>پیش‌بینی اجماع:</b> {fc} | <b>دوره قبل:</b> {pv}",
            f"📐 <b>شاخص غافلگیری (Surprise Z):</b> <b>{sz_txt}</b>",
            "",
            "⏳ <b>در انتظار ارزیابی واکنش بازار (۵ تا ۱۵ دقیقه آینده)</b>",
            "<i>تحلیل تأییدشدهٔ نوار قیمت (Tape) و جمع‌بندی مغز متفکر به‌صورت ریپلای روی همین پیام ارسال خواهد شد.</i>",
            "──────────────",
            f"🗞 منبع: {src} · 🕒 {html.escape(format_tehran_jalali(now_epoch, include_weekday=False))}",
        ]
    )
    return "\n".join(lines)[:TELEGRAM_MAX_HTML_CHARS]


def format_release_stage2_html(
    event: Mapping[str, Any],
    *,
    tape_reaction: Mapping[str, Any],
    brain_4a: Mapping[str, Any] | None,
    brain_4b: Mapping[str, Any] | None,
    now_epoch: int,
) -> str:
    """Stage 2 (T+10..25m): Threaded Tape-Verified Follow-Up + Master Brain View."""

    title = html.escape(str(event.get("title_fa") or event.get("title_en") or "")[:120])
    elapsed = _fa_digits(str(tape_reaction.get("elapsed_min") or "15"))
    verdict_fa = html.escape(str(tape_reaction.get("verdict_fa") or "در حال بررسی"))
    moves = tape_reaction.get("moves_bps") or {}
    sym_labels = {
        XAU_SERIES: "اونس جهانی",
        HERAT_SERIES: "دلار هرات",
        "USDT_IRT": "تتر",
        ABSHODEH_SERIES: "آبشده تهران",
    }

    lines = [
        f"🔎 <b>ارزیابی واکنش واقعی بازار (مرحله ۲ — پس از {elapsed} دقیقه)</b>",
        f"📌 پیرو انتشار: <b>{title}</b>",
        "",
        f"📊 <b>وضعیت نوار قیمت (Tape):</b> <b>{verdict_fa}</b>",
    ]
    if isinstance(moves, Mapping) and moves:
        for sym, bps in moves.items():
            lbl = sym_labels.get(str(sym), str(sym))
            lines.append(f"• {lbl}: <b>{_fmt_bps(bps)}</b>")
    else:
        lines.append("• کندل ۵ دقیقه‌ای جدید پس از انتشار هنوز بسته نشده است.")

    # Attach refreshed Master Brain (prefer 4B if active, else 4A)
    brain_line = _format_brain_compact_fa(brain_4a, brain_4b, horizon="60m")
    if brain_line:
        lines.extend(["", "🧠 <b>چشم‌انداز به‌روزشدهٔ مغز متفکر (افق ۱ ساعته):</b>", brain_line])

    lines.extend(
        [
            "",
            "──────────────",
            f"🕒 {html.escape(format_tehran_jalali(now_epoch, include_weekday=False))}",
        ]
    )
    return "\n".join(lines)[:TELEGRAM_MAX_HTML_CHARS]


def _committee_agents_ok_count(brain_4b: Mapping[str, Any] | None) -> int:
    """Count 4B committee agents whose own block reports ``status == "OK"``."""

    agents = brain_4b.get("agents") if isinstance(brain_4b, Mapping) else None
    if not isinstance(agents, Mapping):
        return 0
    ok = 0
    for block in agents.values():
        if isinstance(block, Mapping) and str(block.get("status") or "").upper() == "OK":
            ok += 1
    return ok


def _committee_label_fa(agents_ok: int) -> str:
    """Honest committee label: never claim an agent that did not actually run."""

    if agents_ok >= 3:
        return "کمیته ۴B (Luna + Haiku + Gemini)"
    if agents_ok == 2:
        return "کمیته ۴B (Luna + Haiku)"
    if agents_ok == 1:
        return "کمیته ۴B (تک‌ایجنت)"
    return "کمیته ۴B"


def _format_brain_compact_fa(
    brain_4a: Mapping[str, Any] | None,
    brain_4b: Mapping[str, Any] | None,
    *,
    horizon: str = "60m",
) -> str:
    h4a = ((brain_4a or {}).get("horizons") or {}).get(horizon) if isinstance(brain_4a, Mapping) else None
    h4b = ((brain_4b or {}).get("horizons") or {}).get(horizon) if isinstance(brain_4b, Mapping) else None
    branch = None
    source_lbl = "هسته کمی 4A"
    if isinstance(h4b, Mapping):
        bf = (h4b.get("branches") or {}).get("brain_final_4b")
        if isinstance(bf, Mapping) and bool(bf.get("available")):
            branch = bf
            source_lbl = _committee_label_fa(_committee_agents_ok_count(brain_4b))
    if branch is None and isinstance(h4a, Mapping):
        qb = h4a.get("quant_branch")
        if isinstance(qb, Mapping) and bool(qb.get("available")):
            branch = qb
    if not isinstance(branch, Mapping):
        return ""
    dec = str(branch.get("decision_state") or "ABSTAIN").upper()
    dec_fa = {
        "CALL_UP": "📈 متمایل به صعود",
        "CALL_DOWN": "📉 متمایل به نزول",
        "CALL_RANGE": "➖ رنج با اطمینان",
        "ABSTAIN": "⏸ دست‌نگه‌دار (Abstain)",
    }.get(dec, dec)
    p10 = _fmt_bps(branch.get("p10_bps"))
    p50 = _fmt_bps(branch.get("p50_bps"))
    p90 = _fmt_bps(branch.get("p90_bps"))
    pu = _fmt_pct(branch.get("prob_up"))
    pr = _fmt_pct(branch.get("prob_range"))
    pd = _fmt_pct(branch.get("prob_down"))
    return (
        f"• تصمیم ({source_lbl}): <b>{dec_fa}</b>\n"
        f"• بازه P10/P50/P90: <b>{p10} / {p50} / {p90}</b>\n"
        f"• احتمالات: صعود {pu} | رنج {pr} | نزول {pd}"
    )


def format_verified_breaking_news_html(
    row: Mapping[str, Any], *, now_epoch: int
) -> str:
    """Factually verified VIP breaking news (L3/L4 OCCURRED, >=2 sources or Tier-1)."""

    title = html.escape(
        str(row.get("headline_fa") or row.get("canonical_title") or "")[:200]
    )
    summary = html.escape(
        str(
            row.get("gemini_analysis_fa")
            or row.get("summary_fa")
            or row.get("news_detail_fa")
            or ""
        )[:700]
    )
    ladder = str(row.get("action_ladder") or "").upper()
    ladder_fa = {
        "L4_KINETIC_CLOSURE": "سطح ۴ (اقدام فیزیکی / تعطیلی رسمی)",
        "L3_POLICY_ACTION": "سطح ۳ (تصمیم رسمی سیاست‌گذاری)",
    }.get(ladder, ladder or "تأیید رسمی")
    mentions = int(_f(row.get("mention_count"), 1))
    pub_ts = int(_f(row.get("published_epoch"), now_epoch))

    lines = [
        "🚨 <b>خبر فوری تأییدشده (VIP — چندمنبعی / رسمی)</b>",
        f"🏷 <i>{html.escape(ladder_fa)} · وضعیت: رخ‌داده (OCCURRED)</i>",
        "",
        f"📌 <b>{title}</b>",
    ]
    if summary:
        lines.extend(["", f"🧠 <b>تحلیل و اثرگذاری:</b>\n{summary}"])
    lines.extend(
        [
            "",
            f"✅ <b>راستی‌آزمایی:</b> تأیید چندمنبعی / خبرگزاری رسمی ({_fa_digits(str(mentions))} گزارش)",
            "──────────────",
            f"🕒 {html.escape(format_tehran_jalali(pub_ts))}",
        ]
    )
    return "\n".join(lines)[:TELEGRAM_MAX_HTML_CHARS]


def format_retraction_edit_html(
    original_html: str, *, reason_fa: str, now_epoch: int
) -> str:
    """Prepend a clear retraction/correction banner to a previously sent HTML post."""

    banner = (
        f"⚠️ <b>[اصلاحیه / تکذیب رسمی — {html.escape(format_tehran_jalali(now_epoch, include_weekday=False))}]</b>\n"
        f"<i>{html.escape(reason_fa)}</i>\n"
        "──────────────\n"
    )
    cleaned = re.sub(r"^⚠️ <b>\[اصلاحیه.*?──────────────\n", "", str(original_html or ""), flags=re.S)
    return (banner + cleaned)[:TELEGRAM_MAX_HTML_CHARS]


def format_verified_tech_brief_html(
    *,
    horizon: str,
    brain_4a: Mapping[str, Any],
    brain_4b: Mapping[str, Any],
    track_record: Mapping[str, Any],
    now_epoch: int,
) -> str:
    """Verified Multi-Desk & Technical Brief (strictly after passing all 4 gates)."""

    h_fa = {"30m": "۳۰ دقیقه‌ای", "60m": "۱ ساعته", "240m": "۴ ساعته"}.get(horizon, horizon)
    v4a = (brain_4a.get("horizons") or {}).get(horizon) or {}
    origin_toman = _fmt_toman(v4a.get("origin_abshodeh_toman") or brain_4a.get("origin_abshodeh_toman"))
    factors = v4a.get("factor_means_bps") or {}
    brain_block = _format_brain_compact_fa(brain_4a, brain_4b, horizon=horizon)
    agents_ok = _committee_agents_ok_count(brain_4b)
    committee_line = (
        f"🧠 <b>{_committee_label_fa(agents_ok)}</b> — "
        f"{_fa_digits(str(agents_ok))} ایجنت/مدل با وضعیت تأییدشده"
        if agents_ok > 0
        else ""
    )
    bal_acc = _fmt_pct(track_record.get("balanced_directional_acc"))
    samples = _fa_digits(str(int(_f(track_record.get("settled_samples"), 0))))

    lines = [
        f"📐 <b>گزارش تحلیلی و تکنیکال تأییدشده (افق {h_fa})</b>",
        "✅ هم‌راستایی کامل میزها · عبور از فیلتر تلهٔ Haiku · سابقهٔ مثبت دفترچهٔ ارزیابی",
        "",
        f"💰 <b>نقطهٔ مبنای آبشده کاغذی فردایی:</b> <b>{origin_toman}</b>",
        brain_block,
    ]
    if committee_line:
        lines.append(committee_line)
    lines.extend(
        [
            "",
            "🧩 <b>تفکیک سهم میزهای سه‌گانه (bps):</b>",
            f"• اونس جهانی: <b>{_fmt_bps(factors.get('xau_bps'))}</b> | "
            f"دلار هرات: <b>{_fmt_bps(factors.get('herat_bps'))}</b> | "
            f"تغییر حباب: <b>{_fmt_bps(factors.get('delta_bubble_bps'))}</b>",
            "",
            f"📊 <b>سابقهٔ اخیر این رژیم:</b> دقت متوازن {bal_acc} روی {samples} نمونهٔ تسویه‌شده",
            "──────────────",
            f"🕒 {html.escape(format_tehran_jalali(now_epoch))}",
        ]
    )
    return "\n".join(lines)[:TELEGRAM_MAX_HTML_CHARS]


def format_weekly_transparency_html(
    track_record: Mapping[str, Any],
    *,
    week_key: str,
    retractions_7d: int,
    now_epoch: int,
) -> str:
    """Honest Weekly Transparency Card (zero cherry-picking: traps + misses!)."""

    tr = track_record
    branch_lbl = (
        "کمیته ۳ ایجنت (4B)"
        if str(tr.get("branch_id") or "") == "brain_final_4b"
        else "هسته کمی (4A)"
    )
    samples = _fa_digits(str(int(_f(tr.get("settled_samples"), 0))))
    days = _fa_digits(str(int(_f(tr.get("distinct_days"), 0))))
    mae = _fmt_bps(tr.get("mae_bps")).replace("+", "")
    mae_unch = _fmt_bps(tr.get("mae_unchanged_bps")).replace("+", "")
    mae_v2 = _fmt_bps(tr.get("mae_v2_bps")).replace("+", "")
    cov = _fa_digits(f"{tr['coverage_80_pct']}٪") if tr.get("coverage_80_pct") is not None else "—"

    lines = [
        f"📋 <b>کارت شفافیت و ارزیابی صادقانهٔ هفتگی ({_fa_digits(week_key)})</b>",
        f"🔬 مدل ارزیابی‌شده: <b>{branch_lbl}</b> ({samples} افق تسویه‌شده در {days} روز معاملاتی)",
        "",
        "🎯 <b>دقت جهت‌دار متوازن (صعودی و نزولی جداگانه):</b>",
        f"• صعودی (CALL_UP): <b>{_fmt_pct(tr.get('up_hit_rate'))}</b> ({_fa_digits(str(tr.get('up_hits', 0)))} از {_fa_digits(str(tr.get('up_calls', 0)))})",
        f"• نزولی (CALL_DOWN): <b>{_fmt_pct(tr.get('down_hit_rate'))}</b> ({_fa_digits(str(tr.get('down_hits', 0)))} از {_fa_digits(str(tr.get('down_calls', 0)))})",
        f"• میانگین متوازن جهت: <b>{_fmt_pct(tr.get('balanced_directional_acc'))}</b>",
        "",
        "📐 <b>دقت عددی و کالیبراسیون بازهٔ ۸۰٪:</b>",
        f"• خطای میانگین (MAE): <b>{mae}</b> (مقابل بازار ثابت: {mae_unch} | نسخه V2: {mae_v2})",
        f"• پوشش واقعی بازه ۸۰٪: <b>{cov}</b>",
        f"• ترکیب تصمیم‌ها: جهت‌دار {_fmt_pct(tr.get('call_rate'))} | رنج {_fmt_pct(tr.get('range_rate'))} | دست‌نگه‌دار {_fmt_pct(tr.get('abstain_rate'))}",
        "",
        "🛡 <b>ممیزی صادقانهٔ دست‌نگه‌دارها (بدون گزینش):</b>",
        f"• ✅ تله‌های پرهیزشده (Avoided Traps): <b>{_fa_digits(str(tr.get('avoided_traps', 0)))}</b> مورد",
        f"• ⚠️ فرصت‌های ازدست‌رفته (False Abstains): <b>{_fa_digits(str(tr.get('missed_opportunities', 0)))}</b> مورد",
        f"• ➖ توقف‌های خنثی (بازار کم‌نوسان): <b>{_fa_digits(str(tr.get('neutral_abstains', 0)))}</b> مورد",
        f"• 🔄 اصلاحیه/تکذیبیه اخبار ۷ روز اخیر: <b>{_fa_digits(str(int(retractions_7d)))}</b> مورد",
        "──────────────",
        f"🕒 {html.escape(format_tehran_jalali(now_epoch))}",
    ]
    return "\n".join(lines)[:TELEGRAM_MAX_HTML_CHARS]


# ---------------------------------------------------------------------------
# Retraction & Correction Processor (linked to original message_id)
# ---------------------------------------------------------------------------


def _process_retractions_and_corrections(
    *,
    store: TelegramDispatchStore,
    news_db_path: Path | str,
    macro_calendar_db_path: Path | str,
    now_ts: int,
    dry_run: bool,
    bot_token: str,
    channel_id: str,
    edit_fn: Callable[[str, str, str, str], tuple[bool, str]],
    priors: Mapping[str, Any],
) -> list[dict[str, Any]]:
    """Detect denied/cancelled news or revised macro actuals and edit original messages."""

    results: list[dict[str, Any]] = []
    lookback = int(_f(priors.get("retraction_lookback_sec"), 48 * 3600))
    recent = store.list_recent_dispatches(
        statuses=("SENT", "EDITED"),
        since_epoch=now_ts - lookback,
        limit=100,
    )
    if not recent:
        return results

    # 1. Check breaking news clusters for DENIED / CANCELLED / CORRECTED transitions
    news_conn = _open_readonly_sqlite(news_db_path)
    cluster_status: dict[int, tuple[str, str]] = {}
    if news_conn is not None:
        try:
            cols = {
                str(r[1])
                for r in news_conn.execute("PRAGMA table_info(news_analyses)").fetchall()
            }
            if "event_status" in cols:
                cids = [
                    int(r["related_cluster_id"])
                    for r in recent
                    if r.get("related_cluster_id") is not None
                ]
                if cids:
                    ph = ",".join("?" for _ in cids)
                    for row in news_conn.execute(
                        f"SELECT cluster_id, event_status, headline_fa "
                        f"FROM news_analyses WHERE cluster_id IN ({ph})",
                        cids,
                    ).fetchall():
                        cluster_status[int(row["cluster_id"])] = (
                            str(row["event_status"] or "").upper(),
                            str(row["headline_fa"] or ""),
                        )
        except sqlite3.Error:
            pass
        finally:
            news_conn.close()

    # 2. Check Stage-1 macro releases for revised_actual
    cal_events: dict[str, dict[str, Any]] = {}
    if Path(macro_calendar_db_path).exists():
        try:
            with MacroCalendarStore(macro_calendar_db_path) as cal_store:
                for r in recent:
                    eid = str(r.get("related_event_id") or "").strip()
                    if eid and str(r.get("post_type") or "") == "RELEASE_STAGE1":
                        ev = cal_store.get_event(eid)
                        if ev is not None:
                            cal_events[eid] = ev
        except (sqlite3.Error, OSError, ValueError):
            pass

    for disp in recent:
        dkey = str(disp["dispatch_key"])
        msg_id = str(disp.get("message_id") or "").strip()
        try:
            meta = dict(json.loads(str(disp.get("meta_json") or "{}")))
        except ValueError:
            meta = {}

        # Case A: Breaking news retracted/corrected
        cid = disp.get("related_cluster_id")
        if cid is not None and int(cid) in cluster_status:
            st, _title = cluster_status[int(cid)]
            if st in ("DENIED", "CANCELLED", "CORRECTED"):
                if str(meta.get("retracted_for_status") or "") == st:
                    continue
                reason_fa = {
                    "DENIED": "این خبر توسط منابع رسمی تکذیب شده است و اثرگذاری قبلی آن فاقد اعتبار است.",
                    "CANCELLED": "رویداد اعلام‌شده لغو گردیده است.",
                    "CORRECTED": "متن یا جزئیات این خبر توسط منبع رسمی اصلاح شده است.",
                }[st]
                new_status = "RETRACTED" if st in ("DENIED", "CANCELLED") else "EDITED"
                edited_html = format_retraction_edit_html(
                    str(disp.get("html_preview") or ""),
                    reason_fa=reason_fa,
                    now_epoch=now_ts,
                )
                item = {
                    "dispatch_key": dkey,
                    "post_type": "RETRACTION_OR_CORRECTION",
                    "target_message_id": msg_id,
                    "new_status": new_status,
                    "reason": st,
                    "html": edited_html,
                }
                if dry_run or not msg_id:
                    item["delivery"] = "DRY_RUN" if dry_run else "SKIPPED_NO_MESSAGE_ID"
                    results.append(item)
                    continue
                ok, info = edit_fn(bot_token, channel_id, msg_id, edited_html)
                item["delivery"] = "EDITED_LIVE" if ok else f"ERROR:{info}"
                if ok:
                    store.mark_edited_or_retracted(
                        dispatch_key=dkey,
                        status=new_status,
                        now_epoch=now_ts,
                        html_preview=edited_html,
                        meta_update={"retracted_for_status": st},
                    )
                results.append(item)
                continue

        # Case B: Macro release revised_actual differs from initial_actual
        eid = str(disp.get("related_event_id") or "").strip()
        if eid and eid in cal_events and str(disp.get("post_type") or "") == "RELEASE_STAGE1":
            ev = cal_events[eid]
            rev = _opt_float(ev.get("revised_actual"))
            init = _opt_float(ev.get("initial_actual"))
            prev_rev = _opt_float(meta.get("revised_actual_published"))
            if (
                rev is not None
                and (init is None or abs(rev - init) > 1e-9)
                and (prev_rev is None or abs(rev - prev_rev) > 1e-9)
            ):
                edited_html = format_release_stage1_html(
                    ev, now_epoch=now_ts, is_revision=True
                )
                item = {
                    "dispatch_key": dkey,
                    "post_type": "RETRACTION_OR_CORRECTION",
                    "target_message_id": msg_id,
                    "new_status": "EDITED",
                    "reason": f"REVISED_ACTUAL:{rev}",
                    "html": edited_html,
                }
                if dry_run or not msg_id:
                    item["delivery"] = "DRY_RUN" if dry_run else "SKIPPED_NO_MESSAGE_ID"
                    results.append(item)
                    continue
                ok, info = edit_fn(bot_token, channel_id, msg_id, edited_html)
                item["delivery"] = "EDITED_LIVE" if ok else f"ERROR:{info}"
                if ok:
                    store.mark_edited_or_retracted(
                        dispatch_key=dkey,
                        status="EDITED",
                        now_epoch=now_ts,
                        html_preview=edited_html,
                        meta_update={"revised_actual_published": rev},
                    )
                results.append(item)
    return results


# ---------------------------------------------------------------------------
# High-Level VIP Telegram Orchestration Cycle
# ---------------------------------------------------------------------------


def run_vip_telegram_cycle(
    *,
    news_db_path: Path | str = DEFAULT_NEWS_DB,
    macro_calendar_db_path: Path | str = DEFAULT_MACRO_CALENDAR_DB,
    macro_calendar_json_path: Path | str = DEFAULT_MACRO_CALENDAR_LATEST_JSON,
    eval_ledger_db_path: Path | str | None = DEFAULT_V3_EVAL_LEDGER_DB,
    ohlcv_db_path: Path | str = DEFAULT_OHLCV_DB,
    master_brain_4a_json_path: Path | str = DEFAULT_MASTER_BRAIN_4A_JSON,
    master_brain_4b_json_path: Path | str = DEFAULT_MASTER_BRAIN_4B_JSON,
    desk_xau_json_path: Path | str = DEFAULT_DESK_XAU_JSON,
    desk_herat_json_path: Path | str = DEFAULT_DESK_HERAT_JSON,
    desk_bubble_json_path: Path | str = DEFAULT_DESK_BUBBLE_JSON,
    latest_json_path: Path | str = DEFAULT_VIP_TELEGRAM_LATEST_JSON,
    env_path: Path | str | None = DEFAULT_NEWS_ENV_PATH,
    now_epoch: int | None = None,
    dry_run: bool | None = None,
    live: bool | None = None,
    force_post_types: Sequence[str] = (),
    priors: Mapping[str, Any] | None = None,
    send_fn: Callable[..., tuple[bool, str]] | None = None,
    edit_fn: Callable[[str, str, str, str], tuple[bool, str]] | None = None,
) -> dict[str, Any]:
    """Evaluate all VIP gates, run retractions, and publish (or dry-run preview).

    Safe by default: ``dry_run`` stays ``True`` unless ``live=True`` OR
    ``VIP_TG_LIVE_ENABLED=1`` in env/``.news_ai.env`` (and ``dry_run is not True``).
    """

    now_ts = int(now_epoch if now_epoch is not None else time.time())
    resolved = resolve_vip_telegram_priors(priors)
    cfg = load_vip_telegram_config(env_path)
    forced = {str(t).strip().upper() for t in (force_post_types or ()) if str(t).strip()}

    if dry_run is True:
        effective_dry_run = True
        mode_reason = "EXPLICIT_DRY_RUN"
    elif live is True:
        effective_dry_run = False
        mode_reason = "EXPLICIT_LIVE_FLAG"
    elif bool(cfg["live_enabled"]):
        effective_dry_run = False
        mode_reason = "ENV_VIP_TG_LIVE_ENABLED"
    else:
        effective_dry_run = True
        mode_reason = "DEFAULT_SAFE_DRY_RUN_TOGGLE_OFF"

    if not effective_dry_run and not cfg["configured"] and send_fn is None:
        effective_dry_run = True
        mode_reason = "UNCONFIGURED_FALLBACK_DRY_RUN"

    store = TelegramDispatchStore(news_db_path)
    if Path(news_db_path).parent.exists() or Path(news_db_path).exists():
        try:
            store.init_schema()
        except (sqlite3.Error, OSError):
            pass

    sender = send_fn or send_telegram_html
    editor = edit_fn or edit_telegram_html
    bot_token = str(cfg["bot_token"] or "")
    channel_id = str(cfg["channel_id"] or "")

    # Load read-only snapshots
    cal_latest = _load_json_safe(macro_calendar_json_path)
    brain_4a = _load_json_safe(master_brain_4a_json_path)
    brain_4b = _load_json_safe(master_brain_4b_json_path)
    desk_xau = _load_json_safe(desk_xau_json_path)
    desk_herat = _load_json_safe(desk_herat_json_path)
    desk_bubble = _load_json_safe(desk_bubble_json_path)

    cal_events: list[dict[str, Any]] = []
    if Path(macro_calendar_db_path).exists():
        try:
            with MacroCalendarStore(macro_calendar_db_path) as cal_store:
                cal_events = cal_store.get_events(
                    start_epoch=now_ts - 2 * 86_400,
                    end_epoch=now_ts + 36 * 86_400,
                )
        except (sqlite3.Error, OSError, ValueError):
            cal_events = []

    candidates: list[dict[str, Any]] = []
    suppressed: list[dict[str, Any]] = []

    # ---- 1. End-of-Month Full Macro Calendar -------------------------------
    in_eom, target_ym = _is_end_of_month_window(now_ts)
    if in_eom or "MONTHLY_CALENDAR" in forced:
        dkey = f"vip_monthly:{target_ym}"
        if not store.is_dispatched(dkey):
            month_events = [
                e for e in cal_events if int(_f(e.get("event_epoch"))) >= now_ts
            ]
            if month_events:
                candidates.append(
                    {
                        "dispatch_key": dkey,
                        "post_type": "MONTHLY_CALENDAR",
                        "html": format_monthly_calendar_html(
                            month_events, target_ym=target_ym, now_epoch=now_ts
                        ),
                        "meta": {"target_ym": target_ym, "event_count": len(month_events)},
                    }
                )
            else:
                suppressed.append({"post_type": "MONTHLY_CALENDAR", "reason": "NO_CALENDAR_EVENTS"})

    # ---- 2. Monday Weekly Roadmap ------------------------------------------
    in_mon, week_key = _is_monday_roadmap_window(now_ts)
    if in_mon or "WEEKLY_ROADMAP" in forced:
        dkey = f"vip_weekly:{week_key}"
        if not store.is_dispatched(dkey):
            week_events = [
                e
                for e in cal_events
                if now_ts <= int(_f(e.get("event_epoch"))) <= now_ts + 7 * 86_400
            ]
            if week_events:
                candidates.append(
                    {
                        "dispatch_key": dkey,
                        "post_type": "WEEKLY_ROADMAP",
                        "html": format_weekly_roadmap_html(
                            week_events,
                            week_key=week_key,
                            equity_watch=cal_latest.get("equity_watch"),
                            now_epoch=now_ts,
                        ),
                        "meta": {"week_key": week_key, "event_count": len(week_events)},
                    }
                )
            else:
                suppressed.append({"post_type": "WEEKLY_ROADMAP", "reason": "NO_WEEK_EVENTS"})

    # ---- 3. Pre-Event Deep Brief (RED_TIER1, T-18h..T-2h) ------------------
    min_lead = int(_f(resolved.get("pre_event_min_lead_sec"), 2 * 3600))
    max_lead = int(_f(resolved.get("pre_event_max_lead_sec"), 18 * 3600))
    for ev in cal_events:
        if str(ev.get("importance") or "").upper() != "RED_TIER1":
            continue
        if not _event_has_verified_schedule(ev):
            continue
        ev_epoch = int(_f(ev.get("event_epoch"), 0.0))
        lead = ev_epoch - now_ts
        if not (
            (min_lead <= lead <= max_lead)
            or ("PRE_EVENT_BRIEF" in forced and 0 < lead <= 7 * 86_400)
        ):
            continue
        eid = str(ev.get("event_id") or "")
        dkey = f"vip_pre_event:{eid}"
        if store.is_dispatched(dkey):
            continue
        candidates.append(
            {
                "dispatch_key": dkey,
                "post_type": "PRE_EVENT_BRIEF",
                "related_event_id": eid,
                "html": format_pre_event_brief_html(ev, now_epoch=now_ts),
                "meta": {"event_id": eid, "lead_sec": lead},
            }
        )
        if "PRE_EVENT_BRIEF" in forced:
            break

    # ---- 4. Two-Stage Macro Release Alerts (Stage 1 -> Threaded Stage 2) ---
    s1_max_age = int(_f(resolved.get("stage1_max_age_sec"), 15 * 60))
    s2_min_wait = int(_f(resolved.get("stage2_min_wait_sec"), 10 * 60))
    s2_max_wait = int(_f(resolved.get("stage2_max_wait_sec"), 45 * 60))
    for ev in cal_events:
        if str(ev.get("importance") or "").upper() != "RED_TIER1":
            continue
        # Strict schedule verification: never alert on approximate/heuristic times.
        if not _event_has_verified_schedule(ev):
            continue
        eid = str(ev.get("event_id") or "")
        if not eid:
            continue
        ev_epoch = int(_f(ev.get("event_epoch"), 0.0))
        if ev_epoch <= 0:
            continue
        initial_actual = _opt_float(ev.get("initial_actual"))
        if initial_actual is None:
            continue
        # Strict causality: never flash before the scheduled release instant,
        # and never before the observation that actually produced the number.
        if now_ts < ev_epoch:
            continue
        actual_ep = int(_f(ev.get("initial_actual_epoch"), 0.0))
        if actual_ep > 0 and actual_ep > now_ts:
            continue
        rel_epoch = max(ev_epoch, actual_ep) if actual_ep > 0 else ev_epoch
        if now_ts < rel_epoch:
            continue
        age = int(now_ts) - rel_epoch
        s1_key = f"vip_release_s1:{eid}"
        s2_key = f"vip_release_s2:{eid}"

        # Stage 1: Factual Data Flash
        if not store.is_dispatched(s1_key) and (
            0 <= age <= s1_max_age or "RELEASE_STAGE1" in forced
        ):
            candidates.append(
                {
                    "dispatch_key": s1_key,
                    "post_type": "RELEASE_STAGE1",
                    "related_event_id": eid,
                    "html": format_release_stage1_html(ev, now_epoch=now_ts),
                    "meta": {
                        "event_id": eid,
                        "initial_actual": initial_actual,
                        "stage": 1,
                        "delayed_feed_observation": bool(age > 180),
                    },
                }
            )
            continue

        # Stage 2: Threaded Tape-Verified Follow-Up (10..45m after release)
        if store.is_dispatched(s2_key):
            continue
        s1_disp = store.get_dispatch(s1_key)
        s1_status = str((s1_disp or {}).get("status") or "").upper()
        s1_msg_id = str((s1_disp or {}).get("message_id") or "").strip()
        if not (
            (s1_disp is not None and s2_min_wait <= age <= s2_max_wait)
            or "RELEASE_STAGE2" in forced
        ):
            continue
        s1_valid = s1_disp is not None and (
            s1_status in ("SENT", "EDITED")
            or (effective_dry_run and s1_status == "DRY_RUN")
        )
        if not s1_valid:
            suppressed.append(
                {
                    "post_type": "RELEASE_STAGE2",
                    "dispatch_key": s2_key,
                    "reason": f"STAGE2_PARENT_NOT_SENT_{s1_status or 'MISSING'}",
                }
            )
            continue
        if not effective_dry_run and not s1_msg_id:
            suppressed.append(
                {
                    "post_type": "RELEASE_STAGE2",
                    "dispatch_key": s2_key,
                    "reason": "STAGE2_MISSING_PARENT_MESSAGE_ID",
                }
            )
            continue
        tape = measure_release_tape_reaction(
            ev_epoch,
            channels=ev.get("channel_map") or (),
            ohlcv_db_path=ohlcv_db_path,
            now_epoch=now_ts,
            priors=resolved,
        )
        tape_verdict = str(tape.get("verdict") or "NO_DATA").upper()
        if tape_verdict in ("NO_DATA", "UNAVAILABLE", ""):
            suppressed.append(
                {
                    "post_type": "RELEASE_STAGE2",
                    "dispatch_key": s2_key,
                    "reason": "STAGE2_NO_TAPE_DATA",
                }
            )
            continue
        candidates.append(
            {
                "dispatch_key": s2_key,
                "post_type": "RELEASE_STAGE2",
                "related_event_id": eid,
                "reply_to_message_id": s1_msg_id,
                "html": format_release_stage2_html(
                    ev,
                    tape_reaction=tape,
                    brain_4a=brain_4a,
                    brain_4b=brain_4b,
                    now_epoch=now_ts,
                ),
                "meta": {
                    "event_id": eid,
                    "stage": 2,
                    "reply_to_message_id": s1_msg_id,
                    "tape_verdict": tape.get("verdict"),
                    "delayed_feed_observation": bool(age > 180),
                },
            }
        )

    # ---- 5. Factually Verified Breaking News -------------------------------
    brk_max_age = int(_f(resolved.get("breaking_max_age_sec"), 3 * 3600))
    brk_limit = int(_f(resolved.get("breaking_max_per_cycle"), 3))
    news_conn = _open_readonly_sqlite(news_db_path)
    if news_conn is not None:
        try:
            a_cols = {
                str(r[1])
                for r in news_conn.execute("PRAGMA table_info(news_analyses)").fetchall()
            }
            c_cols = {
                str(r[1])
                for r in news_conn.execute("PRAGMA table_info(news_clusters)").fetchall()
            }
            if {"cluster_id", "relevance"}.issubset(a_cols) and "published_epoch" in c_cols:
                rows = news_conn.execute(
                    """
                    SELECT c.*, a.*
                    FROM news_clusters c
                    JOIN news_analyses a ON a.cluster_id = c.cluster_id
                    WHERE a.relevance = 'HIGH'
                      AND c.published_epoch >= ?
                    ORDER BY c.published_epoch ASC
                    LIMIT 25
                    """,
                    (now_ts - brk_max_age,),
                ).fetchall()
                recent_story_keys: set[str] = set()
                for disp_row in store.list_recent_dispatches(
                    post_types=("BREAKING_NEWS", "HIGH_NEWS"),
                    statuses=("SENT", "EDITED", "RETRACTED"),
                    since_epoch=now_ts - 18 * 3600,
                    limit=200,
                ):
                    try:
                        dmeta = json.loads(str(disp_row.get("meta_json") or "{}"))
                    except ValueError:
                        dmeta = {}
                    sk = str(dmeta.get("story_key") or "").strip()
                    if sk:
                        recent_story_keys.add(sk)
                added_brk = 0
                for row in rows:
                    if added_brk >= brk_limit:
                        break
                    rd = dict(row)
                    cid = int(rd["cluster_id"])
                    dkey = f"news_cluster:{cid}"
                    if store.is_dispatched(dkey):
                        continue
                    if rd.get("telegram_sent_epoch") and int(rd["telegram_sent_epoch"]) > 0:
                        continue
                    skey = str(rd.get("story_key") or "").strip()
                    if skey and skey in recent_story_keys:
                        suppressed.append(
                            {
                                "post_type": "BREAKING_NEWS",
                                "dispatch_key": dkey,
                                "reason": "DUPLICATE_STORY_KEY_IN_SHARED_LEDGER",
                            }
                        )
                        continue
                    ok_gate, gate_reason = evaluate_breaking_news_vip_gate(rd)
                    if not ok_gate:
                        suppressed.append(
                            {
                                "post_type": "BREAKING_NEWS",
                                "dispatch_key": dkey,
                                "reason": gate_reason,
                            }
                        )
                        continue
                    if skey:
                        recent_story_keys.add(skey)
                    candidates.append(
                        {
                            "dispatch_key": dkey,
                            "post_type": "BREAKING_NEWS",
                            "related_cluster_id": cid,
                            "html": format_verified_breaking_news_html(
                                rd, now_epoch=now_ts
                            ),
                            "meta": {
                                "cluster_id": cid,
                                "story_key": skey,
                                "action_ladder": str(rd.get("action_ladder") or ""),
                                "event_status": str(rd.get("event_status") or ""),
                            },
                        }
                    )
                    added_brk += 1
        except sqlite3.Error:
            pass
        finally:
            news_conn.close()

    # ---- 6. Verified Multi-Desk Technical Brief ----------------------------
    track_30d = compute_eval_track_record(
        eval_ledger_db_path, as_of_epoch=now_ts, lookback_days=30
    )
    dt_tehran = _tehran_dt(now_ts)
    slot_hours = max(int(_f(resolved.get("tech_brief_slot_hours"), 4)), 1)
    slot_idx = dt_tehran.hour // slot_hours
    tech_key = f"vip_tech_brief:{dt_tehran.date().isoformat()}:s{slot_idx}"
    if not store.is_dispatched(tech_key):
        ok_tech, tech_reason, chosen_h = evaluate_verified_tech_brief_gate(
            brain_4a=brain_4a,
            brain_4b=brain_4b,
            desk_xau=desk_xau,
            desk_herat=desk_herat,
            desk_bubble=desk_bubble,
            track_record=track_30d,
            priors=resolved,
            now_epoch=now_ts,
        )
        if ok_tech:
            candidates.append(
                {
                    "dispatch_key": tech_key,
                    "post_type": "VERIFIED_TECH_BRIEF",
                    "html": format_verified_tech_brief_html(
                        horizon=chosen_h,
                        brain_4a=brain_4a,
                        brain_4b=brain_4b,
                        track_record=track_30d,
                        now_epoch=now_ts,
                    ),
                    "meta": {"horizon": chosen_h, "gate_reason": tech_reason},
                }
            )
        else:
            suppressed.append(
                {
                    "post_type": "VERIFIED_TECH_BRIEF",
                    "dispatch_key": tech_key,
                    "reason": tech_reason,
                }
            )

    # ---- 7. Honest Weekly Transparency Card --------------------------------
    in_trans, trans_week = _is_transparency_window(now_ts)
    if in_trans or "WEEKLY_TRANSPARENCY" in forced:
        trans_key = f"vip_transparency:{trans_week}"
        if not store.is_dispatched(trans_key):
            lookback_d = int(_f(resolved.get("transparency_lookback_days"), 7))
            min_settled = int(_f(resolved.get("transparency_min_settled"), 6))
            track_7d = compute_eval_track_record(
                eval_ledger_db_path, as_of_epoch=now_ts, lookback_days=lookback_d
            )
            retractions_7d = len(
                store.list_recent_dispatches(
                    statuses=("RETRACTED", "EDITED"),
                    since_epoch=now_ts - lookback_d * 86_400,
                    limit=100,
                )
            )
            if (
                int(_f(track_7d.get("settled_samples"), 0)) >= min_settled
                or "WEEKLY_TRANSPARENCY" in forced
            ):
                candidates.append(
                    {
                        "dispatch_key": trans_key,
                        "post_type": "WEEKLY_TRANSPARENCY",
                        "html": format_weekly_transparency_html(
                            track_7d,
                            week_key=trans_week,
                            retractions_7d=retractions_7d,
                            now_epoch=now_ts,
                        ),
                        "meta": {
                            "week_key": trans_week,
                            "settled_samples": track_7d.get("settled_samples"),
                            "avoided_traps": track_7d.get("avoided_traps"),
                            "missed_opportunities": track_7d.get("missed_opportunities"),
                        },
                    }
                )
            else:
                suppressed.append(
                    {
                        "post_type": "WEEKLY_TRANSPARENCY",
                        "dispatch_key": trans_key,
                        "reason": "INSUFFICIENT_SETTLED_SAMPLES",
                    }
                )

    # ---- 8. Retractions & Corrections on Previously Sent Messages ----------
    retractions = _process_retractions_and_corrections(
        store=store,
        news_db_path=news_db_path,
        macro_calendar_db_path=macro_calendar_db_path,
        now_ts=now_ts,
        dry_run=effective_dry_run,
        bot_token=bot_token,
        channel_id=channel_id,
        edit_fn=editor,
        priors=resolved,
    )

    # ---- 9. Deliver or Preview Candidates (Zero Duplicate Guarantee) -------
    dispatched: list[dict[str, Any]] = []
    errors: list[str] = []
    sent_count = 0
    dry_run_count = 0

    for cand in candidates:
        dkey = str(cand["dispatch_key"])
        ptype = str(cand["post_type"])
        html_text = str(cand["html"])
        reply_to = str(cand.get("reply_to_message_id") or "")
        ev_id = str(cand.get("related_event_id") or "")
        cid = cand.get("related_cluster_id")
        meta = dict(cand.get("meta") or {})

        if store.is_dispatched(dkey):
            suppressed.append(
                {"post_type": ptype, "dispatch_key": dkey, "reason": "ALREADY_DISPATCHED"}
            )
            continue

        if effective_dry_run:
            dry_run_count += 1
            dispatched.append(
                {
                    "dispatch_key": dkey,
                    "post_type": ptype,
                    "status": "DRY_RUN",
                    "reply_to_message_id": reply_to,
                    "related_event_id": ev_id,
                    "related_cluster_id": cid,
                    "html_chars": len(html_text),
                    "html_preview": html_text,
                    "meta": meta,
                }
            )
            continue

        if not store.reserve_pending_dispatch(
            dispatch_key=dkey,
            post_type=ptype,
            publisher="vip_telegram_publisher",
            now_epoch=now_ts,
            channel_id=channel_id,
            reply_to_message_id=reply_to,
            related_event_id=ev_id,
            related_cluster_id=cid,
            html_preview=html_text,
            meta=meta,
        ):
            suppressed.append(
                {
                    "post_type": ptype,
                    "dispatch_key": dkey,
                    "reason": "ALREADY_DISPATCHED_OR_IN_FLIGHT",
                }
            )
            continue

        ok, info = _invoke_send(
            sender,
            bot_token,
            channel_id,
            html_text,
            reply_to_message_id=reply_to or None,
        )
        if ok:
            sent_count += 1
            store.record_dispatch(
                dispatch_key=dkey,
                post_type=ptype,
                publisher="vip_telegram_publisher",
                status="SENT",
                now_epoch=now_ts,
                channel_id=channel_id,
                message_id=str(info),
                reply_to_message_id=reply_to,
                related_event_id=ev_id,
                related_cluster_id=cid,
                html_preview=html_text,
                meta=meta,
            )
            # Also sync news_clusters.telegram_sent_epoch so legacy publisher never resends!
            if cid is not None and Path(news_db_path).exists():
                try:
                    nconn = sqlite3.connect(str(news_db_path), timeout=30.0)
                    try:
                        nconn.execute(
                            "UPDATE news_clusters SET telegram_sent_epoch = ?, "
                            "telegram_message_id = ? WHERE cluster_id = ?",
                            (now_ts, str(info), int(cid)),
                        )
                        nconn.commit()
                    finally:
                        nconn.close()
                except sqlite3.Error:
                    pass
            dispatched.append(
                {
                    "dispatch_key": dkey,
                    "post_type": ptype,
                    "status": "SENT",
                    "message_id": str(info),
                    "reply_to_message_id": reply_to,
                    "related_event_id": ev_id,
                    "related_cluster_id": cid,
                    "html_chars": len(html_text),
                    "meta": meta,
                }
            )
        else:
            err_clean = _scrub_secret(info, (bot_token,))
            errors.append(f"{dkey}:{err_clean}")
            # A timeout / ambiguous network failure may already have posted the
            # message: record it as AMBIGUOUS_SEND_ERROR so automatic retries can
            # never double-post. A clear API rejection stays a retryable ERROR.
            err_lower = str(info).lower()
            ambiguous = "timeout" in err_lower or "timed out" in err_lower
            fail_status = "AMBIGUOUS_SEND_ERROR" if ambiguous else "ERROR"
            store.record_dispatch(
                dispatch_key=dkey,
                post_type=ptype,
                publisher="vip_telegram_publisher",
                status=fail_status,
                now_epoch=now_ts,
                channel_id=channel_id,
                reply_to_message_id=reply_to,
                related_event_id=ev_id,
                related_cluster_id=cid,
                html_preview=html_text,
                error_text=err_clean,
                meta=meta,
            )
            dispatched.append(
                {
                    "dispatch_key": dkey,
                    "post_type": ptype,
                    "status": fail_status,
                    "error": err_clean,
                    "meta": meta,
                }
            )

    status = "DRY_RUN" if effective_dry_run else (
        "OK" if not errors else ("PARTIAL_ERROR" if sent_count > 0 else "ERROR")
    )
    summary: dict[str, Any] = {
        "schema_version": VIP_TELEGRAM_SCHEMA_VERSION,
        "generated_utc": epoch_to_utc_iso(now_ts) or utc_now_iso(),
        "now_epoch": int(now_ts),
        "tehran_dt_fa": format_tehran_jalali(now_ts),
        "status": status,
        "dry_run": bool(effective_dry_run),
        "mode_reason": mode_reason,
        "live_toggle_env": bool(cfg["live_enabled"]),
        "configured": bool(cfg["configured"]),
        "counts": {
            "candidates": len(candidates),
            "sent": sent_count,
            "dry_run_previews": dry_run_count,
            "suppressed": len(suppressed),
            "retractions_or_corrections": len(retractions),
            "errors": len(errors),
        },
        "dispatched": dispatched,
        "retractions_or_corrections": retractions,
        "suppressed": suppressed,
        "errors": errors,
        "experimental_priors": dict(resolved),
    }
    try:
        _write_json_atomic(latest_json_path, summary)
    except OSError:
        pass
    return summary


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="V3.1 Phase 5 Unified VIP Telegram Intelligence Publisher"
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        default=False,
        help="Render and audit VIP posts without sending to Telegram (zero HTTP calls)",
    )
    parser.add_argument(
        "--live",
        action="store_true",
        default=False,
        help="Explicitly allow live Telegram delivery for this invocation",
    )
    parser.add_argument(
        "--force",
        default="",
        help="Comma-separated VIP post types to force preview/send (e.g. WEEKLY_ROADMAP,WEEKLY_TRANSPARENCY)",
    )
    parser.add_argument("--news-db", default=str(DEFAULT_NEWS_DB))
    parser.add_argument("--macro-calendar-db", default=str(DEFAULT_MACRO_CALENDAR_DB))
    parser.add_argument("--macro-calendar-json", default=str(DEFAULT_MACRO_CALENDAR_LATEST_JSON))
    parser.add_argument("--eval-ledger-db", default=str(DEFAULT_V3_EVAL_LEDGER_DB))
    parser.add_argument("--ohlcv-db", default=str(DEFAULT_OHLCV_DB))
    parser.add_argument("--latest-json", default=str(DEFAULT_VIP_TELEGRAM_LATEST_JSON))
    parser.add_argument("--env-path", default=str(DEFAULT_NEWS_ENV_PATH))
    args = parser.parse_args(argv)

    forced = [p.strip() for p in str(args.force or "").split(",") if p.strip()]
    result = run_vip_telegram_cycle(
        news_db_path=args.news_db,
        macro_calendar_db_path=args.macro_calendar_db,
        macro_calendar_json_path=args.macro_calendar_json,
        eval_ledger_db_path=args.eval_ledger_db,
        ohlcv_db_path=args.ohlcv_db,
        latest_json_path=args.latest_json,
        env_path=args.env_path,
        dry_run=True if args.dry_run else None,
        live=True if args.live else None,
        force_post_types=forced,
    )
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
