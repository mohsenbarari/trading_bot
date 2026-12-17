"""Temporary live 10-bucket Layer-2 offer viewer (pure Python stdlib).

Reads ``PRIVATE_GOLD_CHANNEL`` melted-gold observations strictly read-only from
``market.sqlite3`` over a bounded indexed window, classifies every row through
``v33_brain.offer_intake.OfferIntake`` (plus upstream quality gates), tracks live
3x3 buyer-vs-seller relations on ``PRIMARY`` offers with
``v33_brain.offer_relations.OfferRelationTracker``, and renders a self-contained
plain-Persian RTL live HTML dashboard.
"""

from __future__ import annotations

from collections import OrderedDict
from datetime import datetime, timezone
import html
import json
from pathlib import Path
import sqlite3
import subprocess
import threading
import time
from typing import Any, Mapping, Sequence
from zoneinfo import ZoneInfo

from core.market_intelligence.v33_brain.offer_intake import (
    DISPOSITIONS,
    OfferIntake,
    QuoteDelivery,
)
from core.market_intelligence.v33_brain.offer_relations import (
    OfferRelationQuote,
    OfferRelationTracker,
)

DEFAULT_PRIVATE_GOLD_MARKET_DB = Path(
    "/srv/trading-bot/production-data/coin-intelligence/private-gold-live/market/market.sqlite3"
)
DEFAULT_RESEARCH_KEY_PATH = Path(
    "/srv/trading-bot/secure/market-data/research-archive.key"
)
DEFAULT_MARKET_DB_CONTAINER = "market-private-pipeline-primary-market-database-1"
_RAW_TEXT_CACHE_MAX = 2500
_HEX_CHARS = frozenset("0123456789abcdef")
_RAW_TEXT_LOCK = threading.Lock()
_RAW_TEXT_CACHE: OrderedDict[str, str] = OrderedDict()
_RESEARCH_KEYS: dict[str, Any] = {}
TEHRAN_TZ = ZoneInfo("Asia/Tehran")
ALLOWED_WINDOWS_MIN: tuple[int, ...] = (5, 15, 60)
MAX_QUERY_ROWS = 8000

BUCKET_META: dict[str, dict[str, str]] = {
    "PRIMARY": {
        "title_fa": "۱. آفر اصلی (فردایی کاغذی)",
        "short_fa": "آفر اصلی",
        "desc_fa": "تنها جریان واردشده به خط اصلی تحلیل فردایی",
        "tone": "ok",
    },
    "SECONDARY": {
        "title_fa": "۲. بازارهای فرعی (فیزیکی، نقدی، سوئیم، ریورس)",
        "short_fa": "بازار فرعی",
        "desc_fa": "جدا از فردایی؛ فقط به‌عنوان نشانه کمکی و تایید فیزیکی",
        "tone": "info",
    },
    "CONDITIONAL": {
        "title_fa": "۳. آفرهای شرطی",
        "short_fa": "شرطی",
        "desc_fa": "آفرهای مشروط؛ جدا از جریان عادی رصد می‌شوند",
        "tone": "warn",
    },
    "EXECUTION": {
        "title_fa": "۴. معامله انجام‌شده",
        "short_fa": "معامله‌شده",
        "desc_fa": "پیام‌های انجام معامله (جدا از آفر تازه)",
        "tone": "muted",
    },
    "BALANCE": {
        "title_fa": "۵. پیام‌های مانده",
        "short_fa": "مانده",
        "desc_fa": "اعلام باقیمانده سفارش‌ها",
        "tone": "muted",
    },
    "DUPLICATE": {
        "title_fa": "۶. تکراری / نسخه قدیمی",
        "short_fa": "تکراری",
        "desc_fa": "ارسال مجدد یا ویرایش کهنه برای جلوگیری از دوباره‌شماری",
        "tone": "warn",
    },
    "INVALID": {
        "title_fa": "۷. نامعتبر (قیمت یا حجم خراب)",
        "short_fa": "نامعتبر",
        "desc_fa": "قیمت یا تعداد صفر، منفی یا نامعتبر",
        "tone": "err",
    },
    "REJECTED": {
        "title_fa": "۸. ردشده",
        "short_fa": "ردشده",
        "desc_fa": "خارج از قالب آفر، سمت نامشخص یا رد کنترل کیفیت",
        "tone": "err",
    },
    "QUARANTINE": {
        "title_fa": "۹. قرنطینه (متناقض یا قیمت پرت)",
        "short_fa": "قرنطینه",
        "desc_fa": "دو پیام متضاد یا نرخ پرتِ قرنطینه‌شده",
        "tone": "err",
    },
    "PENDING": {
        "title_fa": "۱۰. در انتظار (بعد از لحظه تصمیم)",
        "short_fa": "در انتظار",
        "desc_fa": "پیام‌هایی که هنوز زمان دسترسی‌شان نرسیده",
        "tone": "muted",
    },
}

_MARKET_KIND_LABELS: dict[tuple[str, str], str] = {
    ("PAPER_NORMAL", "TOMORROW"): "فردایی کاغذی",
    ("PAPER_NORMAL", "TODAY"): "نقدی کاغذی",
    ("PAPER_NORMAL", "CASH"): "نقد کاغذی",
    ("PHYSICAL", "TOMORROW"): "فیزیکی فردایی",
    ("PHYSICAL", "TODAY"): "فیزیکی نقدی",
    ("PHYSICAL", "CASH"): "فیزیکی نقد",
    ("PAPER_REVERSE", "TOMORROW"): "ریورس فردایی",
    ("PAPER_REVERSE", "TODAY"): "ریورس نقدی",
    ("PAPER_SWIM", "TOMORROW"): "سوئیم فردایی",
    ("PAPER_SWIM", "TODAY"): "سوئیم نقدی",
}

_STATE_LABELS_FA: dict[str, str] = {
    "OPEN": "باز (فروش بالاتر از خرید)",
    "LOCK": "قفل / برابر",
    "CROSS": "تقاطع (خرید بالاتر از فروش)",
}

_MOTION_LABELS_FA: dict[str, str] = {
    "ADVANCE": "پیشروی",
    "STATIC": "ثابت",
    "RETREAT": "عقب‌نشینی",
}

_DRIVER_LABELS_FA: dict[str, str] = {
    "BID_LED": "شروع با خریدار",
    "ASK_LED": "شروع با فروشنده",
    "BALANCED": "متعادل",
    "UNKNOWN": "نامشخص",
}

_REASON_CODE_LABELS_FA: dict[str, str] = {
    "PRICE_OUTLIER_QUARANTINED": "قرنطینه: قیمت پرت نسبت به نرخ بازار",
    "CONDITIONAL_MARKET_FACT": "آفر مشروط در بازار",
}


def _parse_utc_epoch(raw: Any) -> int | None:
    if raw is None:
        return None
    text = str(raw).strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return int(dt.timestamp())


def _format_tehran_clock(epoch: int | None) -> tuple[str, str]:
    if epoch is None or epoch <= 0:
        return "—", "—"
    dt = datetime.fromtimestamp(int(epoch), tz=TEHRAN_TZ)
    return dt.strftime("%H:%M:%S"), dt.strftime("%Y-%m-%d %H:%M:%S")


def _market_kind_label(trade_form: str, settlement_term: str, is_cond: bool) -> str:
    key = (str(trade_form or "").upper(), str(settlement_term or "").upper())
    base = _MARKET_KIND_LABELS.get(key)
    if not base:
        form_txt = key[0] or "سایر"
        settle_txt = key[1] or "نامشخص"
        base = f"{form_txt} / {settle_txt}"
    return f"{base} (شرطی)" if is_cond else base


def _relation_description_fa(event: Any) -> str:
    if event is None or getattr(event, "invalid_price", False):
        return "وضعیت نامعتبر"
    state_curr = getattr(event, "state_current", None)
    motion = getattr(event, "motion", None)
    driver = getattr(event, "inferred_driver", "UNKNOWN")
    if state_curr is None:
        return "در انتظار سمت مقابل (خرید/فروش کامل نشده)"
    s_txt = _STATE_LABELS_FA.get(str(state_curr), str(state_curr))
    m_txt = _MOTION_LABELS_FA.get(str(motion), "")
    d_txt = _DRIVER_LABELS_FA.get(str(driver), "")
    gap = getattr(event, "gap_depth", None)
    parts = [s_txt]
    if m_txt:
        parts.append(m_txt)
    core = " + ".join(parts)
    if d_txt and d_txt != "نامشخص":
        core += f" ({d_txt})"
    if gap is not None:
        gap_int = int(round(abs(float(gap))))
        if gap > 1.0:
            core += f" · برتری خرید +{gap_int:,} ت"
        elif gap < -1.0:
            core += f" · فاصله {gap_int:,} ت"
    return core


def _safe_int_param(value: Any, default: int, *, minimum: int, maximum: int) -> int:
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return default
    return max(minimum, min(maximum, parsed))


def _lookup_raw_telegram_texts(
    fact_ids: Sequence[str],
    *,
    key_path: Path = DEFAULT_RESEARCH_KEY_PATH,
    container_name: str = DEFAULT_MARKET_DB_CONTAINER,
) -> dict[str, str]:
    """Fail-open batch lookup & in-memory decryption of raw Telegram offer text."""

    valid_ids: list[str] = []
    seen: set[str] = set()
    for raw_id in fact_ids:
        fid = str(raw_id or "").strip().lower()
        if len(fid) == 64 and all(ch in _HEX_CHARS for ch in fid) and fid not in seen:
            seen.add(fid)
            valid_ids.append(fid)

    if not valid_ids:
        return {}

    resolved: dict[str, str] = {}
    missing: list[str] = []
    with _RAW_TEXT_LOCK:
        for fid in valid_ids:
            cached = _RAW_TEXT_CACHE.get(fid)
            if cached is not None:
                _RAW_TEXT_CACHE.move_to_end(fid)
                resolved[fid] = cached
            else:
                missing.append(fid)

    if not missing or not Path(key_path).is_file():
        return resolved

    try:
        from core.market_intelligence.research_archive import (
            ResearchArchiveError,
            ResearchArchiveKey,
        )

        vals_sql = ",".join(f"decode('{fid}','hex')" for fid in missing)
        sql = (
            "SELECT encode(r.fact_id,'hex'), r.raw_role, m.encryption_key_id, encode(m.ciphertext,'hex') "
            "FROM market_data.research_fact_raw_messages r "
            "JOIN market_data.research_raw_messages m "
            "  ON m.raw_message_key = r.raw_message_key AND m.plaintext_hash = r.plaintext_hash "
            f"WHERE r.fact_id IN ({vals_sql}) "
            "ORDER BY CASE WHEN r.raw_role = 'OFFER_TEXT' THEN 0 ELSE 1 END, r.fact_revision DESC"
        )
        proc = subprocess.run(
            [
                "docker",
                "exec",
                "-i",
                container_name,
                "sh",
                "-c",
                'psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" -At -F "\t" -v ON_ERROR_STOP=1',
            ],
            input=sql,
            capture_output=True,
            text=True,
            timeout=8,
            check=False,
        )
        if proc.returncode != 0:
            return resolved

        fresh: dict[str, str] = {}
        for line in proc.stdout.splitlines():
            parts = line.split("\t")
            if len(parts) != 4:
                continue
            fid, _role, key_id, hex_env = parts
            if fid in fresh:
                continue
            with _RAW_TEXT_LOCK:
                key_obj = _RESEARCH_KEYS.get(key_id)
            if key_obj is None:
                key_obj = ResearchArchiveKey.from_file(Path(key_path), key_id=key_id)
                with _RAW_TEXT_LOCK:
                    _RESEARCH_KEYS[key_id] = key_obj
            plaintext = key_obj.open(bytes.fromhex(hex_env), purpose="RAW_TEXT")
            fresh[fid] = plaintext

        if fresh:
            with _RAW_TEXT_LOCK:
                for fid, txt in fresh.items():
                    _RAW_TEXT_CACHE[fid] = txt
                    _RAW_TEXT_CACHE.move_to_end(fid)
                while len(_RAW_TEXT_CACHE) > _RAW_TEXT_CACHE_MAX:
                    _RAW_TEXT_CACHE.popitem(last=False)
            resolved.update(fresh)
    except (
        OSError,
        subprocess.SubprocessError,
        ValueError,
        ImportError,
        ResearchArchiveError,
    ):
        return resolved

    return resolved


def _normalize_window_minutes(value: Any) -> int:
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return 15
    if parsed in ALLOWED_WINDOWS_MIN:
        return parsed
    return 15


def _empty_payload(
    *,
    reason_fa: str,
    window_minutes: int,
    bucket: str,
    side: str,
    limit: int,
    now_epoch: int,
) -> dict[str, Any]:
    tehran_time, tehran_dt = _format_tehran_clock(now_epoch)
    return {
        "available": False,
        "reason_fa": reason_fa,
        "generated_epoch": now_epoch,
        "generated_tehran_time": tehran_time,
        "generated_tehran_dt": tehran_dt,
        "window_minutes": window_minutes,
        "bucket_filter": bucket,
        "side_filter": side,
        "limit": limit,
        "total_received": 0,
        "accounting_ok": True,
        "query_ms": 0.0,
        "latest_offer_epoch": None,
        "latest_offer_tehran_time": "—",
        "latest_offer_age_sec": None,
        "truncated_by_row_cap": False,
        "buckets": [
            {
                "key": key,
                "title_fa": BUCKET_META[key]["title_fa"],
                "short_fa": BUCKET_META[key]["short_fa"],
                "desc_fa": BUCKET_META[key]["desc_fa"],
                "tone": BUCKET_META[key]["tone"],
                "count": 0,
                "pct": 0.0,
            }
            for key in DISPOSITIONS
        ],
        "relation_summary": {
            "primary_count": 0,
            "latest_buy_toman": None,
            "latest_sell_toman": None,
            "spread_toman": None,
            "state_code": None,
            "state_fa": "در انتظار داده",
            "motion_code": None,
            "motion_fa": "—",
            "driver_code": None,
            "driver_fa": "—",
            "window_high_buy_toman": None,
            "window_low_sell_toman": None,
            "inverted_pct": 0.0,
            "grid_counts": {},
        },
        "items": [],
        "filtered_count": 0,
        "raw_text_matched": 0,
    }


def load_offer_buckets_live_payload(
    db_path: Path | str = DEFAULT_PRIVATE_GOLD_MARKET_DB,
    *,
    window_minutes: int = 15,
    bucket: str = "ALL",
    side: str = "ALL",
    limit: int = 150,
    now_epoch: int | None = None,
    raw_text_loader: Any = None,
) -> dict[str, Any]:
    """Read live channel offers strictly read-only and classify into 10 buckets."""

    started = time.perf_counter()
    effective_now = int(time.time()) if now_epoch is None else int(now_epoch)
    win_min = _normalize_window_minutes(window_minutes)
    bucket_norm = str(bucket or "ALL").strip().upper()
    if bucket_norm != "ALL" and bucket_norm not in DISPOSITIONS:
        bucket_norm = "ALL"
    side_norm = str(side or "ALL").strip().upper()
    if side_norm not in ("ALL", "BUY", "SELL"):
        side_norm = "ALL"
    limit_norm = _safe_int_param(limit, 150, minimum=20, maximum=500)

    path = Path(db_path)
    if not path.is_file():
        return _empty_payload(
            reason_fa="پایگاه داده زنده آفرها یافت نشد.",
            window_minutes=win_min,
            bucket=bucket_norm,
            side=side_norm,
            limit=limit_norm,
            now_epoch=effective_now,
        )

    cutoff_utc = datetime.fromtimestamp(
        max(0, effective_now - win_min * 60), tz=timezone.utc
    ).strftime("%Y-%m-%dT%H:%M:%SZ")

    try:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=5.0)
        conn.row_factory = sqlite3.Row
    except sqlite3.Error as exc:
        return _empty_payload(
            reason_fa=f"خطا در اتصال فقط‌خواندنی به پایگاه داده ({type(exc).__name__}).",
            window_minutes=win_min,
            bucket=bucket_norm,
            side=side_norm,
            limit=limit_norm,
            now_epoch=effective_now,
        )

    try:
        rows = conn.execute(
            """
            SELECT id, source_code, event_time_utc, available_at_utc, tehran_datetime,
                   instrument, settlement_term, trade_form, event_type, side,
                   price_num, quantity_num, quality_state, is_conditional, attributes_json
            FROM market_observations
            WHERE source_code = 'PRIVATE_GOLD_CHANNEL'
              AND available_at_utc >= ?
            ORDER BY available_at_utc ASC, id ASC
            LIMIT ?
            """,
            (cutoff_utc, MAX_QUERY_ROWS),
        ).fetchall()
    except sqlite3.Error as exc:
        return _empty_payload(
            reason_fa=f"خطا در خواندن جدول آفرها ({type(exc).__name__}).",
            window_minutes=win_min,
            bucket=bucket_norm,
            side=side_norm,
            limit=limit_norm,
            now_epoch=effective_now,
        )
    finally:
        conn.close()

    truncated_cap = len(rows) >= MAX_QUERY_ROWS
    intake = OfferIntake()
    upstream_counts: dict[str, int] = {key: 0 for key in DISPOSITIONS}
    classified_rows: list[dict[str, Any]] = []
    latest_offer_epoch: int | None = None

    for raw in rows:
        if str(raw["instrument"] or "").upper() != "MELTED_GOLD_PRIVATE":
            continue

        row_id = int(raw["id"])
        attrs: dict[str, Any] = {}
        raw_attrs = raw["attributes_json"]
        if raw_attrs:
            try:
                parsed_attrs = json.loads(raw_attrs)
                if isinstance(parsed_attrs, Mapping):
                    attrs = dict(parsed_attrs)
            except (ValueError, TypeError):
                attrs = {}

        occ_ep = _parse_utc_epoch(raw["event_time_utc"]) or _parse_utc_epoch(
            raw["available_at_utc"]
        )
        avail_ep = _parse_utc_epoch(raw["available_at_utc"]) or occ_ep or 0
        occ_ep = occ_ep or avail_ep
        eff_known_ep = max(occ_ep, avail_ep)
        if latest_offer_epoch is None or occ_ep > latest_offer_epoch:
            latest_offer_epoch = occ_ep

        trade_form = str(raw["trade_form"] or "OTHER").upper()
        settlement = str(raw["settlement_term"] or "OTHER").upper()
        event_type_raw = str(raw["event_type"] or "").upper()
        side_raw = str(raw["side"] or "").upper()
        price_val = raw["price_num"]
        qty_val = raw["quantity_num"]
        quality_state = str(raw["quality_state"] or "ELIGIBLE").upper()
        is_cond = bool(raw["is_conditional"])
        delivery_seq = attrs.get("delivery_sequence")
        try:
            source_seq = int(delivery_seq) if delivery_seq is not None else row_id
        except (TypeError, ValueError):
            source_seq = row_id
        try:
            revision_seq = max(1, int(attrs.get("fact_revision") or 1))
        except (TypeError, ValueError):
            revision_seq = 1
        event_id = str(attrs.get("transfer_fact_id") or f"obs-{row_id}")
        delivery_id = str(delivery_seq if delivery_seq is not None else row_id)
        reason_codes = [
            str(c) for c in (attrs.get("quality_reason_codes") or []) if c
        ]

        tehran_clock, tehran_full = _format_tehran_clock(occ_ep)
        market_fa = _market_kind_label(trade_form, settlement, is_cond)

        if quality_state != "ELIGIBLE":
            if any("QUARANTIN" in code.upper() for code in reason_codes):
                resolved_bucket = "QUARANTINE"
                reason_fa = "قرنطینه: قیمت پرت نسبت به نرخ بازار"
            else:
                resolved_bucket = "REJECTED"
                reason_fa = (
                    _REASON_CODE_LABELS_FA.get(reason_codes[0], f"رد کنترل کیفیت ({reason_codes[0]})")
                    if reason_codes
                    else "ردشده در کنترل کیفیت ورودی"
                )
            upstream_counts[resolved_bucket] += 1
            classified_rows.append(
                {
                    "row_id": row_id,
                    "event_id": event_id,
                    "source_sequence": source_seq,
                    "occurred_epoch": occ_ep,
                    "effective_known_epoch": eff_known_ep,
                    "tehran_time": tehran_clock,
                    "tehran_dt": tehran_full,
                    "bucket": resolved_bucket,
                    "bucket_short_fa": BUCKET_META[resolved_bucket]["short_fa"],
                    "bucket_tone": BUCKET_META[resolved_bucket]["tone"],
                    "side": side_raw,
                    "side_fa": "خرید" if side_raw == "BUY" else ("فروش" if side_raw == "SELL" else "نامشخص"),
                    "market_fa": market_fa,
                    "price_toman": float(price_val) if price_val is not None else None,
                    "quantity": float(qty_val) if qty_val is not None else None,
                    "reason_fa": reason_fa,
                    "corroborated_physical": False,
                    "state_code": None,
                    "motion_code": None,
                }
            )
            continue

        msg_type = (
            "QUOTE"
            if event_type_raw in ("OFFER", "QUOTE")
            else ("EXECUTION" if event_type_raw == "TRADE" else event_type_raw)
        )
        try:
            delivery = QuoteDelivery(
                source="PRIVATE_GOLD_CHANNEL",
                event_id=event_id,
                revision_seq=revision_seq,
                delivery_id=delivery_id,
                occurred_epoch=occ_ep,
                effective_known_epoch=eff_known_ep,
                source_sequence=source_seq,
                message_type=msg_type,
                side=side_raw,
                price_toman=float(price_val) if price_val is not None else None,
                quantity=float(qty_val) if qty_val is not None else None,
                market_class=settlement or "OTHER",
                paper_kind=trade_form or "OTHER",
                conditional=is_cond,
            )
            outcome = intake.ingest(delivery)
            economic_key = delivery.economic_key
            is_future_pending = eff_known_ep > effective_now
            classified_rows.append(
                {
                    "row_id": row_id,
                    "event_id": event_id,
                    "economic_key": economic_key,
                    "source_sequence": source_seq,
                    "occurred_epoch": occ_ep,
                    "effective_known_epoch": eff_known_ep,
                    "tehran_time": tehran_clock,
                    "tehran_dt": tehran_full,
                    "_outcome": outcome,
                    "_pending": is_future_pending,
                    "_raw_reason": (
                        _REASON_CODE_LABELS_FA.get(reason_codes[0], "")
                        if reason_codes
                        else ""
                    ),
                    "side": side_raw,
                    "side_fa": "خرید" if side_raw == "BUY" else ("فروش" if side_raw == "SELL" else "نامشخص"),
                    "market_fa": market_fa,
                    "price_toman": float(price_val) if price_val is not None else None,
                    "quantity": float(qty_val) if qty_val is not None else None,
                    "corroborated_physical": False,
                    "state_code": None,
                    "motion_code": None,
                }
            )
        except (TypeError, ValueError):
            upstream_counts["INVALID"] += 1
            classified_rows.append(
                {
                    "row_id": row_id,
                    "event_id": event_id,
                    "source_sequence": source_seq,
                    "occurred_epoch": occ_ep,
                    "effective_known_epoch": eff_known_ep,
                    "tehran_time": tehran_clock,
                    "tehran_dt": tehran_full,
                    "bucket": "INVALID",
                    "bucket_short_fa": BUCKET_META["INVALID"]["short_fa"],
                    "bucket_tone": BUCKET_META["INVALID"]["tone"],
                    "side": side_raw,
                    "side_fa": "خرید" if side_raw == "BUY" else ("فروش" if side_raw == "SELL" else "نامشخص"),
                    "market_fa": market_fa,
                    "price_toman": float(price_val) if price_val is not None else None,
                    "quantity": float(qty_val) if qty_val is not None else None,
                    "reason_fa": "داده نامعتبر در زمان یا مقدار آفر",
                    "corroborated_physical": False,
                    "state_code": None,
                    "motion_code": None,
                }
            )

    snap = intake.as_of(effective_now)
    corroborated_ids = {
        app.event_id: bool(app.corroborated_physical_move)
        for app in snap.applications
    }

    # Resolve exact per-row bucket from OfferIntake's causal snapshot.
    quarantined_check = getattr(intake, "_quarantined_as_of", None)
    for item in classified_rows:
        outcome = item.pop("_outcome", None)
        is_pending = bool(item.pop("_pending", False))
        raw_reason = str(item.pop("_raw_reason", ""))
        econ_key = item.pop("economic_key", None)
        if outcome is None:
            continue
        if is_pending:
            resolved_bucket = "PENDING"
            reason_fa = "هنوز زمان دسترسی این پیام نرسیده است"
        elif outcome.transport_disposition is not None:
            resolved_bucket = str(outcome.transport_disposition)
            if resolved_bucket == "SECONDARY":
                reason_fa = f"بازار فرعی ({item['market_fa']}) — جدا از فردایی"
            elif resolved_bucket == "CONDITIONAL":
                reason_fa = "آفر شرطی — جدا از جریان عادی"
            elif resolved_bucket == "DUPLICATE":
                reason_fa = "ارسال تکراری یا ویرایش قدیمی"
            elif resolved_bucket == "QUARANTINE":
                reason_fa = "تضاد اطلاعاتی بین پیام‌های هم‌شناسه"
            else:
                reason_fa = raw_reason or BUCKET_META[resolved_bucket]["desc_fa"]
        else:
            is_q = bool(
                callable(quarantined_check)
                and econ_key is not None
                and quarantined_check(econ_key, effective_now)
            )
            if is_q:
                resolved_bucket = "QUARANTINE"
                reason_fa = "قرنطینه به‌دلیل تضاد بین پیام‌ها"
            else:
                resolved_bucket = "PRIMARY"
                corr = corroborated_ids.get(item["event_id"], False)
                item["corroborated_physical"] = corr
                reason_fa = (
                    "فردایی اصلی · هم‌زمان با تایید فیزیکی"
                    if corr
                    else "فردایی کاغذی اصلی"
                )
        item["bucket"] = resolved_bucket
        item["bucket_short_fa"] = BUCKET_META[resolved_bucket]["short_fa"]
        item["bucket_tone"] = BUCKET_META[resolved_bucket]["tone"]
        item["reason_fa"] = reason_fa

    # Run real 3x3 OfferRelationTracker chronologically across PRIMARY rows.
    primary_chron = sorted(
        (item for item in classified_rows if item.get("bucket") == "PRIMARY"),
        key=lambda item: (
            item["occurred_epoch"],
            item["effective_known_epoch"],
            item["source_sequence"],
            item["event_id"],
        ),
    )
    tracker = OfferRelationTracker()
    grid_counts: dict[str, int] = {}
    last_transition = None
    for item in primary_chron:
        if item["price_toman"] is None or item["side"] not in ("BUY", "SELL"):
            continue
        tr = tracker.process(
            OfferRelationQuote(
                occurred_epoch=item["occurred_epoch"],
                side=item["side"],
                price_toman=float(item["price_toman"]),
                effective_known_epoch=item["effective_known_epoch"],
                source_sequence=item["source_sequence"],
                event_id=item["event_id"],
                quantity=float(item["quantity"] or 1.0),
                submarket="TOMORROW",
                paper_kind="PAPER_NORMAL",
                conditional=False,
            )
        )
        last_transition = tr
        item["state_code"] = tr.state_current
        item["motion_code"] = tr.motion
        rel_txt = _relation_description_fa(tr)
        if item.get("corroborated_physical"):
            rel_txt += " · تایید فیزیکی"
        item["reason_fa"] = rel_txt
        if tr.state_current and tr.motion:
            cell_key = f"{tr.state_current}_{tr.motion}"
            grid_counts[cell_key] = grid_counts.get(cell_key, 0) + 1

    latest_buy_pt = tracker._latest.get(1)
    latest_sell_pt = tracker._latest.get(-1)
    latest_buy = float(latest_buy_pt.price_toman) if latest_buy_pt is not None else None
    latest_sell = float(latest_sell_pt.price_toman) if latest_sell_pt is not None else None
    spread_toman = (
        round(latest_sell - latest_buy, 1)
        if latest_buy is not None and latest_sell is not None
        else None
    )
    high_buy = float(tracker._book[1][0].price_toman) if tracker._book.get(1) else None
    low_sell = float(tracker._book[-1][0].price_toman) if tracker._book.get(-1) else None

    total_counts = {
        key: upstream_counts[key] + int(snap.disposition_counts.get(key, 0))
        for key in DISPOSITIONS
    }
    total_received = len(classified_rows)
    accounting_ok = sum(total_counts.values()) == total_received

    buckets_summary = [
        {
            "key": key,
            "title_fa": BUCKET_META[key]["title_fa"],
            "short_fa": BUCKET_META[key]["short_fa"],
            "desc_fa": BUCKET_META[key]["desc_fa"],
            "tone": BUCKET_META[key]["tone"],
            "count": int(total_counts[key]),
            "pct": round((total_counts[key] / total_received) * 100.0, 1)
            if total_received > 0
            else 0.0,
        }
        for key in DISPOSITIONS
    ]

    filtered = [
        item
        for item in reversed(classified_rows)
        if (bucket_norm == "ALL" or item["bucket"] == bucket_norm)
        and (side_norm == "ALL" or item["side"] == side_norm)
    ]
    sliced_items = filtered[:limit_norm]
    loader = (
        raw_text_loader
        if raw_text_loader is not None
        else (
            _lookup_raw_telegram_texts
            if path == DEFAULT_PRIVATE_GOLD_MARKET_DB
            else None
        )
    )
    raw_texts: dict[str, str] = {}
    if callable(loader) and sliced_items:
        try:
            raw_texts = dict(
                loader([str(it.get("event_id") or "") for it in sliced_items]) or {}
            )
        except Exception:  # noqa: BLE001 - raw text enrichment is always fail-open
            raw_texts = {}

    visible_items = [
        {
            "tehran_time": it["tehran_time"],
            "tehran_dt": it["tehran_dt"],
            "bucket": it["bucket"],
            "bucket_short_fa": it["bucket_short_fa"],
            "bucket_tone": it["bucket_tone"],
            "side": it["side"],
            "side_fa": it["side_fa"],
            "market_fa": it["market_fa"],
            "price_toman": it["price_toman"],
            "quantity": it["quantity"],
            "raw_text": raw_texts.get(str(it["event_id"]).lower(), "")
            or raw_texts.get(str(it["event_id"]), ""),
            "reason_fa": it["reason_fa"],
            "state_code": it["state_code"],
            "motion_code": it["motion_code"],
        }
        for it in sliced_items
    ]
    raw_matched = sum(1 for it in visible_items if it["raw_text"])

    tehran_now_time, tehran_now_dt = _format_tehran_clock(effective_now)
    latest_off_time, _ = _format_tehran_clock(latest_offer_epoch)
    latest_age = (
        max(0, effective_now - latest_offer_epoch)
        if latest_offer_epoch is not None
        else None
    )
    inv_pct = (
        round(float(last_transition.inverted_event_share) * 100.0, 1)
        if last_transition is not None
        else 0.0
    )

    query_ms = round((time.perf_counter() - started) * 1000.0, 2)
    return {
        "available": True,
        "reason_fa": "",
        "generated_epoch": effective_now,
        "generated_tehran_time": tehran_now_time,
        "generated_tehran_dt": tehran_now_dt,
        "window_minutes": win_min,
        "bucket_filter": bucket_norm,
        "side_filter": side_norm,
        "limit": limit_norm,
        "total_received": total_received,
        "accounting_ok": accounting_ok,
        "query_ms": query_ms,
        "latest_offer_epoch": latest_offer_epoch,
        "latest_offer_tehran_time": latest_off_time,
        "latest_offer_age_sec": latest_age,
        "truncated_by_row_cap": truncated_cap,
        "buckets": buckets_summary,
        "relation_summary": {
            "primary_count": len(primary_chron),
            "latest_buy_toman": latest_buy,
            "latest_sell_toman": latest_sell,
            "spread_toman": spread_toman,
            "state_code": last_transition.state_current if last_transition else None,
            "state_fa": (
                _STATE_LABELS_FA.get(str(last_transition.state_current), "—")
                if last_transition and last_transition.state_current
                else "در انتظار سمت مقابل"
            ),
            "motion_code": last_transition.motion if last_transition else None,
            "motion_fa": (
                _MOTION_LABELS_FA.get(str(last_transition.motion), "—")
                if last_transition and last_transition.motion
                else "—"
            ),
            "driver_code": last_transition.inferred_driver if last_transition else None,
            "driver_fa": (
                _DRIVER_LABELS_FA.get(str(last_transition.inferred_driver), "—")
                if last_transition
                else "—"
            ),
            "window_high_buy_toman": high_buy,
            "window_low_sell_toman": low_sell,
            "inverted_pct": inv_pct,
            "grid_counts": grid_counts,
        },
        "items": visible_items,
        "filtered_count": len(filtered),
        "raw_text_matched": raw_matched,
    }


_CSS = r"""
:root {
  --bg: #0b1120;
  --card: #111a2e;
  --sub: #0f172a;
  --line: #23304a;
  --text: #e2e8f0;
  --muted: #94a3b8;
  --accent: #38bdf8;
  --ok: #34d399;
  --info: #60a5fa;
  --warn: #fbbf24;
  --err: #f87171;
}
* { box-sizing: border-box; }
body {
  margin: 0;
  background: var(--bg);
  color: var(--text);
  font-family: Tahoma, "Vazirmatn", system-ui, -apple-system, sans-serif;
  line-height: 1.55;
  font-size: 13px;
}
.wrap {
  max-width: 1340px;
  margin: 0 auto;
  padding: 16px;
}
.card {
  background: var(--card);
  border: 1px solid var(--line);
  border-radius: 14px;
  padding: 14px 16px;
  margin-bottom: 14px;
}
.hdr {
  display: flex;
  flex-wrap: wrap;
  justify-content: space-between;
  align-items: flex-start;
  gap: 12px;
}
.title {
  margin: 0 0 4px;
  font-size: 18px;
  font-weight: 700;
}
.sub {
  margin: 0;
  color: var(--muted);
  font-size: 12px;
}
.controls {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
  align-items: center;
}
.btn-group {
  display: inline-flex;
  background: var(--sub);
  border: 1px solid var(--line);
  border-radius: 10px;
  overflow: hidden;
}
.btn {
  background: transparent;
  color: var(--muted);
  border: 0;
  padding: 6px 11px;
  cursor: pointer;
  font-size: 12px;
  font-family: inherit;
}
.btn:hover { color: var(--text); }
.btn.is-active {
  background: var(--accent);
  color: #082f49;
  font-weight: 700;
}
.btn-pill {
  background: var(--sub);
  color: var(--text);
  border: 1px solid var(--line);
  border-radius: 10px;
  padding: 6px 12px;
  cursor: pointer;
  font-size: 12px;
  font-family: inherit;
  text-decoration: none;
}
.btn-pill:hover { border-color: var(--accent); }
.btn-pill.is-paused {
  border-color: var(--warn);
  color: var(--warn);
}
.stats-bar {
  display: flex;
  flex-wrap: wrap;
  gap: 10px 18px;
  align-items: center;
  font-size: 12px;
  color: var(--muted);
}
.stats-bar strong { color: var(--text); }
.dot-live {
  display: inline-block;
  width: 9px;
  height: 9px;
  border-radius: 50%;
  background: var(--ok);
  margin-inline-end: 6px;
}
.dot-live.paused { background: var(--warn); }
.buckets-grid {
  display: grid;
  grid-template-columns: repeat(5, minmax(0, 1fr));
  gap: 10px;
}
@media (max-width: 1100px) {
  .buckets-grid { grid-template-columns: repeat(2, minmax(0, 1fr)); }
}
@media (max-width: 560px) {
  .buckets-grid { grid-template-columns: 1fr; }
}
.bucket-card {
  text-align: right;
  background: var(--sub);
  border: 1px solid var(--line);
  border-radius: 12px;
  padding: 10px 12px;
  cursor: pointer;
  font-family: inherit;
  color: var(--text);
  transition: border-color 0.12s ease, transform 0.12s ease;
}
.bucket-card:hover {
  border-color: var(--accent);
  transform: translateY(-1px);
}
.bucket-card.is-selected {
  border-color: var(--accent);
  box-shadow: 0 0 0 2px rgba(56, 189, 248, 0.25);
}
.b-top {
  display: flex;
  justify-content: space-between;
  align-items: baseline;
  gap: 6px;
  margin-bottom: 4px;
}
.b-title {
  font-size: 12px;
  font-weight: 700;
}
.b-count {
  font-size: 16px;
  font-weight: 700;
}
.b-desc {
  font-size: 11px;
  color: var(--muted);
  margin-bottom: 6px;
}
.b-bar-bg {
  width: 100%;
  height: 5px;
  border-radius: 999px;
  background: #172338;
  overflow: hidden;
}
.b-bar-fill {
  height: 100%;
  border-radius: 999px;
}
.tone-ok { color: var(--ok); }
.tone-info { color: var(--info); }
.tone-warn { color: var(--warn); }
.tone-err { color: var(--err); }
.tone-muted { color: var(--muted); }
.fill-ok { background: var(--ok); }
.fill-info { background: var(--info); }
.fill-warn { background: var(--warn); }
.fill-err { background: var(--err); }
.fill-muted { background: #64748b; }
.badge {
  display: inline-block;
  border-radius: 999px;
  padding: 2px 8px;
  font-size: 11px;
  font-weight: 700;
  border: 1px solid transparent;
}
.badge-ok { background: rgba(52, 211, 153, 0.14); color: var(--ok); border-color: rgba(52, 211, 153, 0.35); }
.badge-info { background: rgba(96, 165, 250, 0.14); color: var(--info); border-color: rgba(96, 165, 250, 0.35); }
.badge-warn { background: rgba(251, 191, 36, 0.14); color: var(--warn); border-color: rgba(251, 191, 36, 0.35); }
.badge-err { background: rgba(248, 113, 113, 0.14); color: var(--err); border-color: rgba(248, 113, 113, 0.35); }
.badge-muted { background: rgba(148, 163, 184, 0.14); color: var(--muted); border-color: rgba(148, 163, 184, 0.35); }
.rel-grid {
  display: grid;
  grid-template-columns: repeat(6, minmax(0, 1fr));
  gap: 8px;
}
@media (max-width: 980px) {
  .rel-grid { grid-template-columns: repeat(3, minmax(0, 1fr)); }
}
@media (max-width: 560px) {
  .rel-grid { grid-template-columns: repeat(2, minmax(0, 1fr)); }
}
.rel-box {
  background: var(--sub);
  border: 1px solid var(--line);
  border-radius: 10px;
  padding: 8px 10px;
}
.rel-lbl { font-size: 11px; color: var(--muted); }
.rel-val { font-size: 13px; font-weight: 700; margin-top: 2px; }
.table-wrap {
  overflow-x: auto;
  border-radius: 10px;
  border: 1px solid var(--line);
}
table {
  width: 100%;
  border-collapse: collapse;
  font-size: 12px;
  min-width: 720px;
}
thead th {
  text-align: right;
  background: var(--sub);
  color: var(--muted);
  padding: 9px 10px;
  border-bottom: 1px solid var(--line);
  white-space: nowrap;
}
tbody td {
  padding: 8px 10px;
  border-bottom: 1px solid rgba(35, 48, 74, 0.65);
  vertical-align: middle;
}
tbody tr:hover { background: rgba(56, 189, 248, 0.05); }
.side-buy { color: var(--ok); font-weight: 700; }
.side-sell { color: var(--err); font-weight: 700; }
.num { font-variant-numeric: tabular-nums; white-space: nowrap; }
.raw-msg {
  max-width: 340px;
  min-width: 180px;
  white-space: pre-wrap;
  word-break: break-word;
  color: #f8fafc;
  font-size: 12px;
  line-height: 1.5;
}
.grid-pills {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
  margin-top: 8px;
}
.grid-chip {
  background: var(--sub);
  border: 1px solid var(--line);
  border-radius: 8px;
  padding: 3px 8px;
  font-size: 11px;
  color: var(--muted);
}
.grid-chip strong { color: var(--text); }
"""

_JS = r"""
(function () {
  "use strict";

  var root = document.getElementById("buckets-root");
  var dataUrl = root ? (root.getAttribute("data-url") || "./offer-buckets-live/data.json") : "./offer-buckets-live/data.json";
  var state = {
    payload: __INITIAL_DATA__,
    windowMin: (__INITIAL_DATA__ && __INITIAL_DATA__.window_minutes) || 15,
    bucket: (__INITIAL_DATA__ && __INITIAL_DATA__.bucket_filter) || "ALL",
    side: (__INITIAL_DATA__ && __INITIAL_DATA__.side_filter) || "ALL",
    limit: (__INITIAL_DATA__ && __INITIAL_DATA__.limit) || 150,
    paused: false
  };

  function esc(val) {
    return String(val === null || val === undefined ? "" : val)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  function fmtNum(val) {
    if (val === null || val === undefined || isNaN(Number(val))) { return "—"; }
    return Number(val).toLocaleString("en-US");
  }

  var CELL_LABELS = {
    OPEN_ADVANCE: "باز + پیشروی",
    OPEN_STATIC: "باز + ثابت",
    OPEN_RETREAT: "باز + عقب‌نشینی",
    LOCK_ADVANCE: "قفل + پیشروی",
    LOCK_STATIC: "قفل + ثابت",
    LOCK_RETREAT: "قفل + عقب‌نشینی",
    CROSS_ADVANCE: "تقاطع + پیشروی",
    CROSS_STATIC: "تقاطع + ثابت",
    CROSS_RETREAT: "تقاطع + عقب‌نشینی"
  };

  function render() {
    var p = state.payload || {};
    var dot = document.getElementById("live-dot");
    if (dot) { dot.className = "dot-live" + (state.paused ? " paused" : ""); }
    var statusTxt = document.getElementById("live-status-text");
    if (statusTxt) {
      statusTxt.textContent = state.paused ? "مکث‌شده" : "زنده (هر ۵ ثانیه)";
    }

    var statsEl = document.getElementById("stats-bar");
    if (statsEl) {
      var accTxt = p.accounting_ok
        ? '<span class="tone-ok">تراز کامل ۱۰ سبد (تطابق ۱۰۰٪)</span>'
        : '<span class="tone-err">عدم تطابق شمارش</span>';
      var ageTxt = (p.latest_offer_age_sec !== null && p.latest_offer_age_sec !== undefined)
        ? (" (" + fmtNum(p.latest_offer_age_sec) + " ثانیه پیش)")
        : "";
      statsEl.innerHTML =
        '<span>به‌روزرسانی: <strong>' + esc(p.generated_tehran_time || "—") + '</strong></span>' +
        '<span>آخرین آفر: <strong>' + esc(p.latest_offer_tehran_time || "—") + '</strong>' + esc(ageTxt) + '</span>' +
        '<span>کل پیام‌های این بازه: <strong>' + fmtNum(p.total_received || 0) + '</strong></span>' +
        '<span>' + accTxt + '</span>' +
        '<span>سرعت پردازش: <strong>' + fmtNum(p.query_ms || 0) + ' هزارم ثانیه</strong></span>';
    }

    var bucketsEl = document.getElementById("buckets-grid");
    if (bucketsEl) {
      var list = p.buckets || [];
      var html = "";
      for (var i = 0; i < list.length; i += 1) {
        var b = list[i];
        var sel = state.bucket === b.key ? " is-selected" : "";
        var tone = esc(b.tone || "muted");
        var pct = Math.max(0, Math.min(100, Number(b.pct || 0)));
        html +=
          '<button type="button" class="bucket-card' + sel + '" data-bucket="' + esc(b.key) + '">' +
            '<div class="b-top">' +
              '<span class="b-title">' + esc(b.title_fa) + '</span>' +
              '<span class="b-count tone-' + tone + ' num">' + fmtNum(b.count) + '</span>' +
            '</div>' +
            '<div class="b-desc">' + esc(b.desc_fa) + ' · ' + esc(pct) + '٪</div>' +
            '<div class="b-bar-bg"><div class="b-bar-fill fill-' + tone + '" style="width:' + pct + '%"></div></div>' +
          '</button>';
      }
      bucketsEl.innerHTML = html;
    }

    var allBtn = document.getElementById("btn-bucket-all");
    if (allBtn) {
      allBtn.classList.toggle("is-active", state.bucket === "ALL");
    }

    var rel = p.relation_summary || {};
    var relEl = document.getElementById("relation-summary");
    if (relEl) {
      var spreadTxt = rel.spread_toman !== null && rel.spread_toman !== undefined
        ? (fmtNum(rel.spread_toman) + " تومان")
        : "—";
      var spreadClass = Number(rel.spread_toman || 0) < 0 ? "tone-err" : (Number(rel.spread_toman || 0) === 0 ? "tone-warn" : "tone-ok");
      relEl.innerHTML =
        '<div class="rel-box"><div class="rel-lbl">آخرین خرید اصلی</div><div class="rel-val tone-ok num">' + fmtNum(rel.latest_buy_toman) + '</div></div>' +
        '<div class="rel-box"><div class="rel-lbl">آخرین فروش اصلی</div><div class="rel-val tone-err num">' + fmtNum(rel.latest_sell_toman) + '</div></div>' +
        '<div class="rel-box"><div class="rel-lbl">فاصله فروش و خرید</div><div class="rel-val ' + spreadClass + ' num">' + esc(spreadTxt) + '</div></div>' +
        '<div class="rel-box"><div class="rel-lbl">وضعیت جدول ۳×۳</div><div class="rel-val">' + esc(rel.state_fa || "—") + ' · ' + esc(rel.motion_fa || "—") + '</div></div>' +
        '<div class="rel-box"><div class="rel-lbl">سمت آغازگر</div><div class="rel-val">' + esc(rel.driver_fa || "—") + '</div></div>' +
        '<div class="rel-box"><div class="rel-lbl">سقف خرید / کف فروش (۵د اخیر)</div><div class="rel-val num">' + fmtNum(rel.window_high_buy_toman) + ' / ' + fmtNum(rel.window_low_sell_toman) + '</div></div>';
    }

    var gridEl = document.getElementById("relation-grid-pills");
    if (gridEl) {
      var gc = rel.grid_counts || {};
      var keys = Object.keys(gc);
      if (!keys.length) {
        gridEl.innerHTML = '<span class="grid-chip">هنوز انتقال ۳×۳ در این بازه ثبت نشده</span>';
      } else {
        keys.sort(function (a, b) { return (gc[b] || 0) - (gc[a] || 0); });
        var chips = "";
        for (var k = 0; k < keys.length; k += 1) {
          var code = keys[k];
          chips += '<span class="grid-chip">' + esc(CELL_LABELS[code] || code) + ': <strong>' + fmtNum(gc[code]) + '</strong></span>';
        }
        gridEl.innerHTML = chips;
      }
    }

    var tbody = document.getElementById("offers-tbody");
    var countInfo = document.getElementById("table-count-info");
    var items = p.items || [];
    if (countInfo) {
      countInfo.textContent = "نمایش " + fmtNum(items.length) + " از " + fmtNum(p.filtered_count || 0) + " پیام منطبق (جدیدترین بالا)";
    }
    if (tbody) {
      if (!p.available) {
        tbody.innerHTML = '<tr><td colspan="8" class="tone-err">' + esc(p.reason_fa || "داده در دسترس نیست") + '</td></tr>';
      } else if (!items.length) {
        tbody.innerHTML = '<tr><td colspan="8" class="tone-muted">در حال حاضر پیامی با این فیلتر در بازه انتخاب‌شده وجود ندارد.</td></tr>';
      } else {
        var rowsHtml = "";
        for (var r = 0; r < items.length; r += 1) {
          var it = items[r];
          var sideCls = it.side === "BUY" ? "side-buy" : (it.side === "SELL" ? "side-sell" : "tone-muted");
          var toneBadge = "badge-" + esc(it.bucket_tone || "muted");
          var rawCell = it.raw_text ? esc(it.raw_text) : '<span class="tone-muted">—</span>';
          rowsHtml +=
            "<tr>" +
              '<td class="num">' + esc(it.tehran_time) + "</td>" +
              '<td><span class="badge ' + toneBadge + '">' + esc(it.bucket_short_fa) + "</span></td>" +
              '<td class="' + sideCls + '">' + esc(it.side_fa) + "</td>" +
              "<td>" + esc(it.market_fa) + "</td>" +
              '<td class="num">' + fmtNum(it.price_toman) + "</td>" +
              '<td class="num">' + fmtNum(it.quantity) + "</td>" +
              '<td class="raw-msg">' + rawCell + "</td>" +
              "<td>" + esc(it.reason_fa) + "</td>" +
            "</tr>";
        }
        tbody.innerHTML = rowsHtml;
      }
    }

    var wBtns = document.querySelectorAll("[data-window]");
    for (var w = 0; w < wBtns.length; w += 1) {
      wBtns[w].classList.toggle("is-active", Number(wBtns[w].getAttribute("data-window")) === Number(state.windowMin));
    }
    var sBtns = document.querySelectorAll("[data-side]");
    for (var s = 0; s < sBtns.length; s += 1) {
      sBtns[s].classList.toggle("is-active", sBtns[s].getAttribute("data-side") === state.side);
    }
    var lBtns = document.querySelectorAll("[data-limit]");
    for (var l = 0; l < lBtns.length; l += 1) {
      lBtns[l].classList.toggle("is-active", Number(lBtns[l].getAttribute("data-limit")) === Number(state.limit));
    }
    var pauseBtn = document.getElementById("btn-pause");
    if (pauseBtn) {
      pauseBtn.textContent = state.paused ? "ادامه زنده" : "توقف موقت";
      pauseBtn.classList.toggle("is-paused", state.paused);
    }
  }

  var inFlight = false;
  function fetchLive() {
    if (inFlight) { return; }
    inFlight = true;
    var url =
      dataUrl +
      "?window_min=" + encodeURIComponent(state.windowMin) +
      "&bucket=" + encodeURIComponent(state.bucket) +
      "&side=" + encodeURIComponent(state.side) +
      "&limit=" + encodeURIComponent(state.limit);
    fetch(url, { cache: "no-store", credentials: "same-origin" })
      .then(function (resp) {
        if (!resp.ok) { throw new Error("HTTP " + resp.status); }
        return resp.json();
      })
      .then(function (data) {
        state.payload = data;
        render();
      })
      .catch(function () {
        // Keep previous visible frame if a transient refresh hiccups.
      })
      .finally(function () {
        inFlight = false;
      });
  }

  document.addEventListener("click", function (ev) {
    var t = ev.target;
    if (!t || !t.closest) { return; }
    var bCard = t.closest("[data-bucket]");
    if (bCard) {
      var clicked = bCard.getAttribute("data-bucket");
      state.bucket = (state.bucket === clicked && clicked !== "ALL") ? "ALL" : clicked;
      fetchLive();
      return;
    }
    var wBtn = t.closest("[data-window]");
    if (wBtn) {
      state.windowMin = Number(wBtn.getAttribute("data-window")) || 15;
      fetchLive();
      return;
    }
    var sBtn = t.closest("[data-side]");
    if (sBtn) {
      state.side = sBtn.getAttribute("data-side") || "ALL";
      fetchLive();
      return;
    }
    var lBtn = t.closest("[data-limit]");
    if (lBtn) {
      state.limit = Number(lBtn.getAttribute("data-limit")) || 150;
      fetchLive();
      return;
    }
    var pBtn = t.closest("#btn-pause");
    if (pBtn) {
      state.paused = !state.paused;
      render();
      return;
    }
    var rBtn = t.closest("#btn-refresh");
    if (rBtn) {
      fetchLive();
    }
  });

  render();
  setInterval(function () {
    if (!state.paused) {
      fetchLive();
    }
  }, 5000);
})();
"""


def _embed_json(payload: Mapping[str, Any]) -> str:
    return json.dumps(
        payload, ensure_ascii=False, separators=(",", ":")
    ).replace("</", "<\\/")


def render_offer_buckets_live_page(
    data_url: str,
    initial_payload: Mapping[str, Any],
    *,
    home_url: str = "./pod-scenarios",
) -> str:
    """Render the temporary live 10-bucket Layer-2 offer inspector page."""

    safe_data_url = html.escape(str(data_url or "./offer-buckets-live/data.json"))
    safe_home_url = html.escape(str(home_url or "./pod-scenarios"))
    script = _JS.replace("__INITIAL_DATA__", _embed_json(initial_payload))
    return (
        "<!DOCTYPE html>\n"
        '<html lang="fa" dir="rtl">\n'
        "<head>\n"
        '<meta charset="utf-8" />\n'
        '<meta name="viewport" content="width=device-width, initial-scale=1" />\n'
        "<title>نمایش زنده سبدهای ۱۰گانه آفرهای آبشده (صفحه موقت)</title>\n"
        "<style>" + _CSS + "</style>\n"
        "</head>\n"
        "<body>\n"
        '<div class="wrap" id="buckets-root" data-url="' + safe_data_url + '">\n'
        '  <div class="card hdr">\n'
        "    <div>\n"
        '      <h1 class="title">نمایش زنده سبدهای ۱۰گانه آفرهای آبشده (صفحه موقت)</h1>\n'
        '      <p class="sub">مشاهده لحظه‌ای و فقط‌خواندنیِ آفرهای کانال طلا، دسته‌بندی‌شده با همان غربالگر ۱۰گانه و ردیاب ۳×۳ معماری لایه ۲</p>\n'
        "    </div>\n"
        '    <div class="controls">\n'
        '      <span class="btn-pill"><span class="dot-live" id="live-dot"></span><span id="live-status-text">زنده (هر ۵ ثانیه)</span></span>\n'
        '      <div class="btn-group" role="group" aria-label="بازه زمانی">'
        '<button type="button" class="btn" data-window="5">۵ دقیقه</button>'
        '<button type="button" class="btn is-active" data-window="15">۱۵ دقیقه</button>'
        '<button type="button" class="btn" data-window="60">۱ ساعت</button>'
        "</div>\n"
        '      <div class="btn-group" role="group" aria-label="سمت">'
        '<button type="button" class="btn is-active" data-side="ALL">همه سمت‌ها</button>'
        '<button type="button" class="btn" data-side="BUY">خرید</button>'
        '<button type="button" class="btn" data-side="SELL">فروش</button>'
        "</div>\n"
        '      <button type="button" class="btn-pill" id="btn-pause">توقف موقت</button>\n'
        '      <button type="button" class="btn-pill" id="btn-refresh">به‌روزرسانی</button>\n'
        f'      <a class="btn-pill" href="{safe_home_url}">بازگشت ↗</a>\n'
        "    </div>\n"
        "  </div>\n"
        '  <div class="card">\n'
        '    <div class="stats-bar" id="stats-bar"></div>\n'
        '    <p class="sub" style="margin-top:6px">نکته شفافیت: پیام‌های «معامله انجام‌شده» و «پیام‌های مانده» در خط کانال فعلی از مبدا به‌صورت رویداد جدا ذخیره نمی‌شوند؛ به همین دلیل عدد این دو سبد معمولاً ۰ است.</p>\n'
        "  </div>\n"
        '  <div class="card">\n'
        '    <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;margin-bottom:10px;flex-wrap:wrap">\n'
        '      <strong>۱۰ سبد غربالگری لایه ۲ (برای فیلتر جدول، روی هر سبد کلیک کنید)</strong>\n'
        '      <button type="button" class="btn-pill is-active" id="btn-bucket-all" data-bucket="ALL">نمایش همه سبدها</button>\n'
        "    </div>\n"
        '    <div class="buckets-grid" id="buckets-grid"></div>\n'
        "  </div>\n"
        '  <div class="card">\n'
        '    <div style="margin-bottom:8px"><strong>وضعیت لحظه‌ای خرید در برابر فروش روی سبد اصلی (جدول ۳×۳)</strong></div>\n'
        '    <div class="rel-grid" id="relation-summary"></div>\n'
        '    <div class="grid-pills" id="relation-grid-pills"></div>\n'
        "  </div>\n"
        '  <div class="card">\n'
        '    <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;margin-bottom:10px;flex-wrap:wrap">\n'
        '      <strong id="table-count-info">جدول لحظه‌ای آفرها</strong>\n'
        '      <div class="btn-group" role="group" aria-label="تعداد ردیف">'
        '<button type="button" class="btn" data-limit="50">۵۰ ردیف</button>'
        '<button type="button" class="btn is-active" data-limit="150">۱۵۰ ردیف</button>'
        '<button type="button" class="btn" data-limit="300">۳۰۰ ردیف</button>'
        "</div>\n"
        "    </div>\n"
        '    <div class="table-wrap">\n'
        "      <table>\n"
        "        <thead><tr>"
        "<th>ساعت تهران</th>"
        "<th>سبد</th>"
        "<th>سمت</th>"
        "<th>نوع بازار</th>"
        "<th>قیمت (تومان)</th>"
        "<th>تعداد</th>"
        "<th>پیام خام تلگرام</th>"
        "<th>وضعیت ۳×۳ / دلیل دسته‌بندی</th>"
        "</tr></thead>\n"
        '        <tbody id="offers-tbody"></tbody>\n'
        "      </table>\n"
        "    </div>\n"
        "  </div>\n"
        "</div>\n"
        "<script>" + script + "</script>\n"
        "</body>\n"
        "</html>\n"
    )
