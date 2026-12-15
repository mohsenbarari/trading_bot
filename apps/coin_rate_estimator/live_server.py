#!/usr/bin/env python3
"""Live Telegram collector, one-minute estimator, and read-only web page."""

from __future__ import annotations

import argparse
import asyncio
import glob
import gzip
import hmac
import html
import json
import math
import os
import re
import secrets
import signal
import sqlite3
import sys
import threading
import time
from copy import deepcopy
from datetime import datetime, time as dt_time, timedelta, timezone
from http import HTTPStatus
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Mapping
from urllib.parse import parse_qs, urlencode, urlsplit
from zoneinfo import ZoneInfo
import jdatetime


APP_ROOT = Path(__file__).resolve().parent
REPO_ROOT = APP_ROOT.parents[1]
RUNTIME_ROOT = Path(
    os.environ.get("COIN_RATE_ESTIMATOR_RUNTIME_DIR", APP_ROOT / "runtime")
).expanduser()
COLLECTOR_ROOT = APP_ROOT
COLLECTOR_DEPS = COLLECTOR_ROOT / ".deps"
sys.path.insert(0, str(REPO_ROOT))
sys.path.insert(0, str(APP_ROOT))
sys.path.insert(0, str(COLLECTOR_ROOT))
sys.path.insert(0, str(COLLECTOR_DEPS))

from coin_estimator import (  # noqa: E402
    DEFAULT_CALIBRATION_DB,
    DEFAULT_CONVERSATION_DB,
    DEFAULT_MARKET_DB,
    DEFAULT_MODEL,
    DEFAULT_REGIME_MARKET_DB,
    DEFAULT_REVIEW_DECISIONS_DB,
    COMMODITY_SPECS,
    GROUP_ANCHOR_WINDOW_SECONDS,
    NO_DATA_TOKEN,
    apply_low_date_family_band_separation,
    enforce_cash_tomorrow_term_structure,
    estimate_rates,
    iso_utc,
    live_point_value,
    load_model,
    parse_datetime,
    write_json_atomic,
)
from offer_text_parser import (  # noqa: E402
    SupervisedOfferParser,
    parse_reviewed_offer,
    strip_clock_from_raw_offer,
)
from telegram_price_collector.config import (  # noqa: E402
    DEFAULT_CHANNELS,
    Settings,
    resolve_configured_channel,
    source_code_for_channel,
)
from telegram_price_collector.db import (  # noqa: E402
    connect,
    infer_naghdp_trade_sides,
    initialize,
    replace_price_events,
    upsert_external_observations,
    upsert_raw_post,
)
from core.market_intelligence.input_health import (  # noqa: E402
    InputHealthConfig,
    build_estimator_input_health,
    update_probe_state,
)
from core.market_intelligence.coin_group_feedback import (  # noqa: E402
    AMBIGUOUS_FIELDS as COIN_GROUP_AMBIGUOUS_FIELDS,
    CoinGroupFeedbackError,
    ensure_coin_group_feedback_store,
    load_coin_group_parser_feedback,
    record_coin_group_parser_feedback,
)
from core.market_intelligence.coin_group_calibration_corpus import (  # noqa: E402
    append_coin_group_feedback_revisions,
)
from core.market_intelligence.coin_condition_review import (  # noqa: E402
    ConditionReviewError,
    ConditionReviewService,
)
from condition_review_page import render_condition_review_page  # noqa: E402
from core.market_intelligence.coin_groups import (  # noqa: E402
    COIN_GROUP_PARSER_VERSION,
    CoinGroupMessageInput,
    parse_coin_group_offers,
)
from core.market_intelligence.coin_group_trades import (  # noqa: E402
    COIN_GROUP_TRADE_LINKER_VERSION,
)
from core.market_intelligence.market_contracts import derive_event_key  # noqa: E402
from core.market_intelligence.private_pipeline_contracts import (  # noqa: E402
    EstimatorSnapshotV2,
)
from core.market_intelligence.private_gold_live_intelligence import (  # noqa: E402
    SIDECAR_FILENAME as PRIVATE_GOLD_INTELLIGENCE_SIDECAR_FILENAME,
)
from core.market_intelligence.melted_gold_dashboard_view import (  # noqa: E402
    MELTED_GOLD_VIEW_CSS,
    MELTED_GOLD_VIEW_JS,
    render_melted_gold_forecast_center,
)
from core.market_intelligence.private_gold_research_display import (  # noqa: E402
    BUBBLE_REPORT_FILENAME as PRIVATE_GOLD_BUBBLE_REPORT_FILENAME,
    REPORT_FILENAME as PRIVATE_GOLD_RESEARCH_REPORT_FILENAME,
    load_bubble_display,
    load_research_display,
)
from core.market_intelligence.bubble_shadow_dashboard_reader import (  # noqa: E402
    build_bubble_shadow_timeline_document,
    load_bubble_shadow_tab_pills,
    load_ta_sr_overlay_for_series,
)
from core.market_intelligence.pod_dashboard_reader import (  # noqa: E402
    load_pod_scenarios_payload,
)
from core.market_intelligence.pod_dashboard_html import (  # noqa: E402
    render_pod_scenarios_page,
)
from core.market_intelligence.offer_buckets_live_view import (  # noqa: E402
    load_offer_buckets_live_payload,
    render_offer_buckets_live_page,
)
from core.market_intelligence.herat_gold_chart_engine import (  # noqa: E402
    ABSHODEH_PAPER_TOMORROW as CHART_ABSHODEH_DEFAULT_SERIES,
    CHART_SERIES_SPECS as CHART_SERIES_SPECS,
    HERAT_PAPER_TOMORROW as CHART_HERAT_DEFAULT_SERIES,
    OVERLAY_CODES as CHART_OVERLAY_CODES,
    OVERLAY_NONE as CHART_OVERLAY_NONE,
    PARITY_ABSHODEH as CHART_ABSHODEH_DEFAULT_OVERLAY,
    RANGE_SECONDS as CHART_RANGE_SECONDS,
    TIMEFRAME_SECONDS as CHART_TIMEFRAME_SECONDS,
    USDT_IRT as CHART_HERAT_DEFAULT_OVERLAY,
    XAUUSD as CHART_COMPARE_OUNCE_SERIES,
    iso_utc as chart_iso_utc,
    query_chart_bundle as query_herat_gold_chart_bundle,
    query_chart_data as query_herat_gold_chart_data,
    resolve_calibration_ledger_path,
)
from core.market_intelligence.macro_event_intelligence import (  # noqa: E402
    GOLD_SIGNAL_LABELS_FA as MACRO_GOLD_SIGNAL_LABELS_FA,
    IMPORTANCE_LABELS_FA as MACRO_IMPORTANCE_LABELS_FA,
    MACRO_SIDECAR_FILENAME as MACRO_EVENT_INTELLIGENCE_SIDECAR_FILENAME,
    NET_GOLD_BIAS_LABELS_FA as MACRO_NET_BIAS_LABELS_FA,
    NEWS_IMPACT_LABELS_FA as MACRO_NEWS_IMPACT_LABELS_FA,
)
from telegram_price_collector.external_collectors import (  # noqa: E402
    ExternalSourceError,
    fetch_binance_paxg_live,
    fetch_ime_live,
    fetch_wallex_live,
)
from telegram_price_collector.models import RawPost  # noqa: E402
from telegram_price_collector.parsers import parse_message  # noqa: E402
from online_recalibration import (  # noqa: E402
    COMPARISON_EVALUATION_ROLE,
    LEARNING_EVALUATION_ROLE,
    MAIN_COMPARISON_MODEL_ID,
    MAIN_MODEL_ID,
    apply_snapshot_calibration,
    apply_recent_realized_snapshot_calibration,
    ensure_schema as ensure_online_schema,
    maintain_prediction_ledger,
    reconcile_predictions,
    record_predictions,
    summarize_model_outcomes,
)
from shadow_parallel import run_shadow_parallel  # noqa: E402
from estimate_finalization import finalize_deterministic_book  # noqa: E402
from ml_residual_shadow import (  # noqa: E402
    DEFAULT_ML_ARTIFACT,
    DEFAULT_ML_SHADOW_STATE,
    run_ml_residual_shadow,
)
from shadow_cross_calibration import maybe_run_shadow_cross_calibration  # noqa: E402


TEHRAN = ZoneInfo("Asia/Tehran")
DEFAULT_STATE = RUNTIME_ROOT / "state.json"
_PRIMARY_SNAPSHOT_ENV = "COIN_RATE_ESTIMATOR_PRIMARY_SNAPSHOT"
_PRIMARY_SNAPSHOT_MAX_AGE_SECONDS = 180
_PRIVATE_GOLD_INTELLIGENCE_SCHEMA = "private_gold_live_intelligence/v1"
_PRIVATE_GOLD_INTELLIGENCE_MAX_AGE_SECONDS = 600.0
_PRIVATE_GOLD_INTELLIGENCE_FUTURE_TOLERANCE_SECONDS = 5.0
_MACRO_INTELLIGENCE_SCHEMA = "private_gold_macro_event_intelligence/v1"
_MACRO_INTELLIGENCE_MAX_AGE_SECONDS = 7200.0
_MACRO_INTELLIGENCE_FUTURE_TOLERANCE_SECONDS = 10.0
_PRIMARY_LOW_DATE_ANCHOR_MAX_AGE_SECONDS = 2 * 60 * 60
_PRIMARY_LOW_DATE_INSTRUMENTS = {
    "COIN_BAHAR",
    "COIN_HALF_LOW_DATE",
    "COIN_QUARTER_LOW_DATE",
}
_PRIMARY_RATE_NAMES = {
    "COIN_IMAM": (1, "امام"),
    "COIN_BAHAR": (2, "بهار"),
    "COIN_QUARTER_BAHAR": (3, "ربع بهار"),
    "COIN_HALF_BAHAR": (4, "نیم بهار"),
    "COIN_QUARTER_LOW_DATE": (5, "ربع تاریخ پایین"),
    "COIN_HALF_LOW_DATE": (6, "نیم تاریخ پایین"),
    "COIN_ONE_GRAM": (7, "یک گرمی"),
}
_PRIMARY_MELTED_COMPONENT_BY_SOURCE = {
    "PRIVATE_PHYSICAL_TODAY": "PRIVATE_GOLD_PHYSICAL_TODAY",
    "PUBLIC_PHYSICAL_UNSPECIFIED": "MELTED_PHYSICAL_UNSPECIFIED",
    "PRIVATE_PAPER_TODAY": "PRIVATE_GOLD_PAPER_NORMAL_TODAY",
    "PUBLIC_PAPER_TODAY": "MELTED_PAPER_TODAY",
    "PRIVATE_PAPER_TOMORROW_CASH_BRIDGE": "PRIVATE_GOLD_PAPER_NORMAL_TOMORROW",
    "PUBLIC_PAPER_TOMORROW_CASH_BRIDGE": "MELTED_PAPER_TOMORROW",
    "PUBLIC_PAPER_UNSPECIFIED_CASH_BRIDGE": "MELTED_PAPER_UNSPECIFIED",
    "PRIVATE_PHYSICAL_TOMORROW": "PRIVATE_GOLD_PHYSICAL_TOMORROW",
    "PRIVATE_PAPER_TOMORROW": "PRIVATE_GOLD_PAPER_NORMAL_TOMORROW",
    "PUBLIC_PAPER_TOMORROW": "MELTED_PAPER_TOMORROW",
    "PUBLIC_PAPER_UNSPECIFIED_TOMORROW_BRIDGE": "MELTED_PAPER_UNSPECIFIED",
}
_PRIMARY_MELTED_SOURCE_LABELS = {
    "PRIVATE_PHYSICAL_TODAY": "کانال خصوصی آب‌شده · فیزیکی امروز",
    "PUBLIC_PHYSICAL_UNSPECIFIED": "آب‌شدهٔ تجمیعی · فیزیکی بدون تسویه",
    "PRIVATE_PAPER_TODAY": "کانال خصوصی آب‌شده · کاغذی امروز",
    "PUBLIC_PAPER_TODAY": "جریان آب‌شده · کاغذی امروز",
    "PRIVATE_PAPER_TOMORROW_CASH_BRIDGE": (
        "کانال خصوصی آب‌شده · کاغذی فردایی؛ پل نقدی"
    ),
    "PUBLIC_PAPER_TOMORROW_CASH_BRIDGE": (
        "جریان آب‌شده · کاغذی فردایی؛ پل نقدی"
    ),
    "PUBLIC_PAPER_UNSPECIFIED_CASH_BRIDGE": (
        "آب‌شدهٔ تجمیعی · پل نقدی"
    ),
    "PRIVATE_PHYSICAL_TOMORROW": "کانال خصوصی آب‌شده · فیزیکی فردایی",
    "PRIVATE_PAPER_TOMORROW": "کانال خصوصی آب‌شده · کاغذی فردایی",
    "PUBLIC_PAPER_TOMORROW": "جریان آب‌شده · کاغذی فردایی",
    "PUBLIC_PAPER_UNSPECIFIED_TOMORROW_BRIDGE": (
        "آب‌شدهٔ تجمیعی · پل فردایی"
    ),
}
DEFAULT_SHADOW_MODEL = Path(
    os.environ.get(
        "COIN_RATE_ESTIMATOR_SHADOW_MODEL",
        str(RUNTIME_ROOT / "model.main-candidate.slim.json"),
    )
)
DEFAULT_SHADOW_STATE = Path(
    os.environ.get(
        "COIN_RATE_ESTIMATOR_SHADOW_STATE",
        str(RUNTIME_ROOT / "state.shadow.json"),
    )
)
DEFAULT_RESEARCH_SHADOW_MODEL = Path(
    os.environ.get(
        "COIN_RATE_ESTIMATOR_MORNING_REOPEN_SHADOW_MODEL",
        str(RUNTIME_ROOT / "model.morning-reopen.candidate.json"),
    )
)
DEFAULT_RESEARCH_SHADOW_STATE = Path(
    os.environ.get(
        "COIN_RATE_ESTIMATOR_MORNING_REOPEN_SHADOW_STATE",
        str(RUNTIME_ROOT / "state.morning-reopen.shadow.json"),
    )
)
DEFAULT_ML_SHADOW_MODEL = Path(
    os.environ.get(
        "COIN_RATE_ESTIMATOR_ML_SHADOW_MODEL",
        str(DEFAULT_ML_ARTIFACT),
    )
)
DEFAULT_ML_SHADOW_STATE_PATH = Path(
    os.environ.get(
        "COIN_RATE_ESTIMATOR_ML_SHADOW_STATE",
        str(DEFAULT_ML_SHADOW_STATE),
    )
)
DEFAULT_WRITE_TOKEN_FILE = RUNTIME_ROOT / "manual-entry.token"
DEFAULT_PARSER_CALIBRATION_CORPUS_DB = Path(
    os.environ.get(
        "COIN_PARSER_CALIBRATION_CORPUS_DB",
        str(RUNTIME_ROOT / "parser-calibration-corpus.sqlite3"),
    )
).expanduser()
DEFAULT_GROUP_LIVE_CONTROL = RUNTIME_ROOT / "group-live-input-control.json"
DEFAULT_DASHBOARD_CREDENTIALS_FILE = RUNTIME_ROOT / "dashboard-credentials.json"
DEFAULT_CONDITION_OWNER_PACK = Path(
    os.environ.get(
        "COIN_CONDITION_OWNER_PACK",
        str(RUNTIME_ROOT / "condition-review" / "coin-offer-condition-owner-review.json"),
    )
).expanduser()
DEFAULT_CONDITION_MODEL = Path(
    os.environ.get(
        "COIN_CONDITION_RESEARCH_MODEL",
        str(RUNTIME_ROOT / "condition-review" / "coin-offer-condition-model.joblib"),
    )
).expanduser()
PUBLIC_COLLECTOR_HEALTH_NAME = "public-telegram-health.json"
EXTERNAL_MARKET_HEALTH_NAME = "external-market-health.json"
GROUP_PROJECTION_HEALTH_NAME = "group-event-health.json"
MAX_MANUAL_FORM_BYTES = 16_384
MAX_LOGIN_FORM_BYTES = 8_192
LOGIN_BODY_TIMEOUT_SECONDS = 5.0
PERSIAN_DIGITS = str.maketrans("۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩", "01234567890123456789")


def _env_flag(name: str, default: str = "0") -> bool:
    return os.environ.get(name, default).strip().lower() in {"1", "true", "yes", "on"}


def _env_bounded_int(name: str, default: int, *, minimum: int, maximum: int) -> int:
    try:
        value = int(os.environ.get(name, str(default)).strip())
    except ValueError:
        value = default
    return max(minimum, min(maximum, value))


def shadow_light_mode() -> bool:
    """Keep the 30-second cadence and defer only morning cross-calibration."""

    return _env_flag("COIN_RATE_ESTIMATOR_SHADOW_LIGHT", "0")


def estimate_refresh_seconds() -> int:
    raw = os.environ.get("COIN_RATE_ESTIMATOR_ESTIMATE_REFRESH_SECONDS", "").strip()
    if raw:
        try:
            return max(5, int(raw))
        except ValueError:
            pass
    return 30 if shadow_light_mode() else 5


def input_health_config(
    market_db: Path,
    conversation_db: Path,
) -> InputHealthConfig:
    """Resolve sidecar heartbeat paths without embedding host-specific roots."""

    return InputHealthConfig(
        public_telegram_state=Path(
            os.environ.get(
                "COIN_RATE_ESTIMATOR_PUBLIC_TELEGRAM_HEALTH",
                market_db.parent / PUBLIC_COLLECTOR_HEALTH_NAME,
            )
        ).expanduser(),
        external_market_state=Path(
            os.environ.get(
                "COIN_RATE_ESTIMATOR_EXTERNAL_MARKET_HEALTH",
                market_db.parent / EXTERNAL_MARKET_HEALTH_NAME,
            )
        ).expanduser(),
        group_projection_state=Path(
            os.environ.get(
                "COIN_RATE_ESTIMATOR_GROUP_PROJECTION_HEALTH",
                conversation_db.parent / GROUP_PROJECTION_HEALTH_NAME,
            )
        ).expanduser(),
        public_telegram_max_age_seconds=max(
            30,
            int(os.environ.get("COIN_RATE_ESTIMATOR_PUBLIC_HEARTBEAT_MAX_AGE", "60")),
        ),
        wallex_max_age_seconds=max(
            20,
            int(os.environ.get("COIN_RATE_ESTIMATOR_WALLEX_HEARTBEAT_MAX_AGE", "45")),
        ),
        binance_paxg_max_age_seconds=max(
            20,
            int(os.environ.get("COIN_RATE_ESTIMATOR_PAXG_HEARTBEAT_MAX_AGE", "45")),
        ),
        group_projection_max_age_seconds=max(
            45,
            int(os.environ.get("COIN_RATE_ESTIMATOR_GROUP_HEARTBEAT_MAX_AGE", "90")),
        ),
    )


def load_dashboard_credentials() -> tuple[str, str]:
    """Return (username, password) from env or a mode-0600 runtime file.

    Environment wins when both are set:
    ``COIN_ESTIMATOR_DASHBOARD_USER`` / ``COIN_ESTIMATOR_DASHBOARD_PASSWORD``.
    Otherwise ``COIN_ESTIMATOR_DASHBOARD_CREDENTIALS_FILE`` (default
    ``runtime/dashboard-credentials.json``) must contain
    ``{"username": "...", "password": "..."}``.
    """

    env_user = os.environ.get("COIN_ESTIMATOR_DASHBOARD_USER", "").strip()
    env_password = os.environ.get("COIN_ESTIMATOR_DASHBOARD_PASSWORD", "")
    if env_user and env_password:
        return env_user, env_password

    credentials_path = Path(
        os.environ.get(
            "COIN_ESTIMATOR_DASHBOARD_CREDENTIALS_FILE",
            str(DEFAULT_DASHBOARD_CREDENTIALS_FILE),
        )
    ).expanduser()
    if not credentials_path.is_file():
        raise RuntimeError(
            "Dashboard credentials missing: set COIN_ESTIMATOR_DASHBOARD_USER/"
            "COIN_ESTIMATOR_DASHBOARD_PASSWORD or provide "
            f"{credentials_path}"
        )
    mode = credentials_path.stat().st_mode & 0o777
    if mode & 0o077:
        raise RuntimeError(
            f"Dashboard credentials file permissions must be 600: {credentials_path}"
        )
    payload = json.loads(credentials_path.read_text(encoding="utf-8"))
    if not isinstance(payload, dict):
        raise RuntimeError("Dashboard credentials file must contain a JSON object")
    username = str(payload.get("username") or "").strip()
    password = str(payload.get("password") or "")
    if not username or not password:
        raise RuntimeError("Dashboard credentials file must include username and password")
    return username, password


def ensure_manual_entry_schema(conversation_db: Path) -> None:
    """Create the operator-entry tables without altering imported raw events."""

    conversation_db.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(conversation_db)
    try:
        connection.executescript(
            """
            PRAGMA foreign_keys=ON;
            CREATE TABLE IF NOT EXISTS manual_coin_offers (
                id INTEGER PRIMARY KEY,
                occurred_at_utc TEXT NOT NULL,
                is_live_at_entry INTEGER NOT NULL CHECK (is_live_at_entry IN (0, 1)),
                commodity TEXT NOT NULL,
                settlement TEXT NOT NULL CHECK (settlement IN ('CASH', 'TOMORROW')),
                trade_form TEXT NOT NULL CHECK (trade_form IN ('PHYSICAL', 'PAPER')),
                side TEXT NOT NULL CHECK (side IN ('BUY', 'SELL')),
                price INTEGER NOT NULL CHECK (price > 0),
                quantity INTEGER CHECK (quantity IS NULL OR quantity > 0),
                description TEXT,
                created_at_utc TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS manual_coin_offers_lookup_idx
                ON manual_coin_offers(commodity, settlement, trade_form, occurred_at_utc);
            CREATE TABLE IF NOT EXISTS manual_coin_confirmed_trades (
                id INTEGER PRIMARY KEY,
                offer_id INTEGER NOT NULL REFERENCES manual_coin_offers(id) ON DELETE RESTRICT,
                occurred_at_utc TEXT NOT NULL,
                is_live_at_entry INTEGER NOT NULL CHECK (is_live_at_entry IN (0, 1)),
                price INTEGER NOT NULL CHECK (price > 0),
                quantity INTEGER CHECK (quantity IS NULL OR quantity > 0),
                created_at_utc TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS manual_coin_confirmed_trades_lookup_idx
                ON manual_coin_confirmed_trades(occurred_at_utc, offer_id);
            """
        )
        offer_columns = {
            str(row[1])
            for row in connection.execute(
                "PRAGMA table_info(manual_coin_offers)"
            )
        }
        if "raw_offer_text" not in offer_columns:
            connection.execute(
                "ALTER TABLE manual_coin_offers "
                "ADD COLUMN raw_offer_text TEXT"
            )
        connection.commit()
    finally:
        connection.close()


_CALIBRATION_TABLES = (
    "coin_estimate_predictions",
    "coin_online_residual_state",
)


def _table_columns(connection: sqlite3.Connection, table: str) -> tuple[str, ...]:
    return tuple(
        str(row[1]) for row in connection.execute(f'PRAGMA table_info("{table}")')
    )


def prepare_calibration_store(
    calibration_db: Path,
    conversation_db: Path,
) -> dict[str, Any]:
    """Create the mutable ledger outside the promotion-owned input database.

    Older deployments kept residual state and prediction rows beside the
    imported conversation data.  Copy those two runtime-only tables once into
    the sidecar so enabling the isolation neither loses learning history nor
    keeps rewriting the conversation database on every estimate refresh.
    """

    calibration_db.parent.mkdir(parents=True, exist_ok=True)
    if calibration_db.resolve() == conversation_db.resolve():
        raise ValueError(
            "COIN_RATE_ESTIMATOR_CALIBRATION_DB must differ from COIN_CONVERSATION_DB"
        )

    target = sqlite3.connect(calibration_db)
    target.row_factory = sqlite3.Row
    source: sqlite3.Connection | None = None
    copied: dict[str, int] = {}
    try:
        ensure_online_schema(target)
        source = sqlite3.connect(
            f"file:{conversation_db.resolve()}?mode=ro", uri=True
        )
        source.row_factory = sqlite3.Row
        source_tables = {
            str(row[0])
            for row in source.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )
        }
        for table in _CALIBRATION_TABLES:
            if table not in source_tables:
                copied[table] = 0
                continue
            if int(target.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()[0]):
                copied[table] = 0
                continue
            source_columns = set(_table_columns(source, table))
            columns = tuple(
                column
                for column in _table_columns(target, table)
                if column in source_columns
            )
            if not columns:
                copied[table] = 0
                continue
            quoted_columns = ", ".join(f'"{column}"' for column in columns)
            placeholders = ", ".join("?" for _ in columns)
            rows = source.execute(
                f'SELECT {quoted_columns} FROM "{table}" ORDER BY rowid'
            )
            copied[table] = 0
            batch: list[tuple[Any, ...]] = []
            for row in rows:
                batch.append(tuple(row[column] for column in columns))
                if len(batch) >= 1_000:
                    target.executemany(
                        f'INSERT OR IGNORE INTO "{table}" ({quoted_columns}) '
                        f"VALUES ({placeholders})",
                        batch,
                    )
                    copied[table] += len(batch)
                    batch.clear()
            if batch:
                target.executemany(
                    f'INSERT OR IGNORE INTO "{table}" ({quoted_columns}) '
                    f"VALUES ({placeholders})",
                    batch,
                )
                copied[table] += len(batch)
        target.commit()
    except Exception:
        target.rollback()
        raise
    finally:
        if source is not None:
            source.close()
        target.close()
    return {"status": "READY", "copied_rows": copied}


def open_calibration_connection(calibration_db: Path) -> sqlite3.Connection:
    """Open the isolated mutable calibration store with its schema ready."""

    connection = sqlite3.connect(calibration_db)
    connection.row_factory = sqlite3.Row
    ensure_online_schema(connection)
    return connection


def open_conversation_read_connection(conversation_db: Path) -> sqlite3.Connection:
    """Open group observations read-only so calibration cannot race promotion."""

    connection = sqlite3.connect(
        f"file:{conversation_db.resolve()}?mode=ro", uri=True
    )
    connection.row_factory = sqlite3.Row
    return connection


def read_or_create_write_token(path: Path) -> str:
    """Return a local, 0600 token for the write-only operator form."""

    configured = os.environ.get("COIN_ESTIMATOR_WRITE_TOKEN", "").strip()
    if configured:
        if len(configured) < 24:
            raise RuntimeError("COIN_ESTIMATOR_WRITE_TOKEN must be at least 24 characters")
        return configured
    if path.is_file():
        token = path.read_text(encoding="utf-8").strip()
        if len(token) >= 24:
            return token
        raise RuntimeError(f"Manual-entry token file is invalid: {path}")
    path.parent.mkdir(parents=True, exist_ok=True)
    token = secrets.token_urlsafe(32)
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        os.write(descriptor, (token + "\n").encode("utf-8"))
    finally:
        os.close(descriptor)
    return token


def normalize_integer(value: str, *, field: str, required: bool = True) -> int | None:
    normalized = value.translate(PERSIAN_DIGITS).replace(",", "").replace("٬", "").strip()
    if not normalized:
        if required:
            raise ValueError(f"{field} الزامی است.")
        return None
    if not normalized.isdigit():
        raise ValueError(f"{field} باید فقط عدد صحیح باشد.")
    number = int(normalized)
    if number <= 0 or number > 10_000_000:
        raise ValueError(f"{field} خارج از محدوده مجاز است.")
    return number


def normalize_project_toman_price(
    value: str, *, field: str, required: bool = True
) -> int | None:
    """Accept only project-thousand-toman fields (UI label: تومان)."""

    number = normalize_integer(value, field=field, required=required)
    if number is None:
        return None
    try:
        from core.market_intelligence.price_magnitude_policy import (
            PriceUnitPolicyError,
            assert_project_toman_field,
        )

        return assert_project_toman_field(number, field=field)
    except PriceUnitPolicyError as exc:
        code = str(exc)
        if "full_toman" in code:
            raise ValueError(
                f"{field} نباید به تومان کامل باشد؛ واحد مجاز همان عدد پروژه‌ای "
                "(مثلاً ۱۸۵۰۰۰) است."
            ) from exc
        if "rial" in code:
            raise ValueError(
                f"{field} شبیه ریال است؛ فقط تومان با واحد پروژه‌ای مجاز است."
            ) from exc
        raise ValueError(f"{field} خارج از محدودهٔ مجاز تومان است.") from exc


def parse_tehran_form_datetime(value: str, *, field: str) -> datetime:
    normalized = value.translate(PERSIAN_DIGITS).strip().replace("/", "-")
    if not normalized:
        raise ValueError(f"{field} الزامی است.")
    if re.fullmatch(r"\d{4}-\d{1,2}-\d{1,2}", normalized):
        normalized += "T00:00"
    try:
        parsed = datetime.fromisoformat(normalized)
    except ValueError as exc:
        raise ValueError(f"{field} معتبر نیست.") from exc
    if parsed.tzinfo is not None:
        raise ValueError(f"{field} باید با ساعت تهران وارد شود.")
    return parsed.replace(tzinfo=TEHRAN).astimezone(timezone.utc)


def parse_offer_text(
    text: str,
    *,
    conversation_db: Path | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Parse one editable suggestion using reviewed labels when available."""

    if conversation_db is not None:
        return parse_reviewed_offer(
            text,
            conversation_db=conversation_db,
            now=now,
        )
    return SupervisedOfferParser([]).parse(text, now=now)


def insert_manual_entry(conversation_db: Path, form: dict[str, str]) -> dict[str, Any]:
    """Validate and persist one structured offer and an optional linked trade."""

    now = datetime.now(timezone.utc)
    commodity = form.get("commodity", "")
    if commodity not in COMMODITY_SPECS:
        raise ValueError("کالای انتخاب‌شده معتبر نیست.")
    settlement = form.get("settlement", "")
    if settlement not in {"CASH", "TOMORROW"}:
        raise ValueError("نوع تسویه معتبر نیست.")
    trade_form = form.get("trade_form", "")
    if trade_form not in {"PHYSICAL", "PAPER"}:
        raise ValueError("نوع معامله معتبر نیست.")
    side = form.get("side", "")
    if side not in {"BUY", "SELL"}:
        raise ValueError("سمت آفر معتبر نیست.")
    price = normalize_project_toman_price(form.get("price", ""), field="قیمت آفر")
    quantity = normalize_integer(form.get("quantity", ""), field="تعداد آفر", required=False)
    description = form.get("description", "").strip()
    # The clock embedded by the operator is input metadata, not part of a
    # normal market offer. Persist only the actual offer wording.
    raw_offer_text = strip_clock_from_raw_offer(
        form.get("raw_offer_text", "")
    )
    if len(description) > 2_000 or len(raw_offer_text) > 2_000:
        raise ValueError("توضیحات نباید بیش از ۲۰۰۰ کاراکتر باشد.")
    offer_live = form.get("offer_live") == "1"
    offer_time = now if offer_live else parse_tehran_form_datetime(
        form.get("offer_time", ""), field="زمان آفر"
    )
    if offer_time > now + timedelta(minutes=2):
        raise ValueError("زمان آفر نمی‌تواند بیش از دو دقیقه در آینده باشد.")

    trade_confirmed = form.get("trade_confirmed") == "1"
    trade_time: datetime | None = None
    trade_live = False
    trade_price: int | None = None
    trade_quantity: int | None = None
    if trade_confirmed:
        trade_live = form.get("trade_live") == "1"
        trade_time = now if trade_live else parse_tehran_form_datetime(
            form.get("trade_time", ""), field="زمان معامله"
        )
        if trade_time < offer_time:
            raise ValueError("زمان معامله نمی‌تواند قبل از زمان آفر باشد.")
        if trade_time > now + timedelta(minutes=2):
            raise ValueError("زمان معامله نمی‌تواند بیش از دو دقیقه در آینده باشد.")
        trade_price = normalize_project_toman_price(
            form.get("trade_price", ""), field="قیمت معامله", required=False
        ) or price
        trade_quantity = normalize_integer(
            form.get("trade_quantity", ""), field="تعداد معامله", required=False
        )
        if quantity is not None and trade_quantity is not None and trade_quantity > quantity:
            raise ValueError("تعداد معامله نمی‌تواند از تعداد آفر بیشتر باشد.")

    ensure_manual_entry_schema(conversation_db)
    connection = sqlite3.connect(conversation_db)
    try:
        cursor = connection.execute(
            """
            INSERT INTO manual_coin_offers(
                occurred_at_utc, is_live_at_entry, commodity, settlement, trade_form,
                side, price, quantity, description, raw_offer_text, created_at_utc
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                iso_utc(offer_time), int(offer_live), commodity, settlement,
                trade_form, side, price, quantity, description or None,
                raw_offer_text or None, iso_utc(now),
            ),
        )
        offer_id = int(cursor.lastrowid)
        trade_id = None
        if trade_confirmed and trade_time is not None and trade_price is not None:
            cursor = connection.execute(
                """
                INSERT INTO manual_coin_confirmed_trades(
                    offer_id, occurred_at_utc, is_live_at_entry, price, quantity,
                    created_at_utc
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    offer_id, iso_utc(trade_time), int(trade_live), trade_price,
                    trade_quantity, iso_utc(now),
                ),
            )
            trade_id = int(cursor.lastrowid)
        connection.commit()
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()
    return {
        "offer_id": offer_id,
        "trade_id": trade_id,
        "offer_time_utc": iso_utc(offer_time),
        "trade_time_utc": iso_utc(trade_time) if trade_time else None,
    }


def list_open_manual_offers(conversation_db: Path, *, limit: int = 40) -> list[dict[str, Any]]:
    if not conversation_db.is_file():
        return []
    connection = sqlite3.connect(f"file:{conversation_db.resolve()}?mode=ro", uri=True)
    connection.row_factory = sqlite3.Row
    try:
        tables = {str(row[0]) for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if not {"manual_coin_offers", "manual_coin_confirmed_trades"}.issubset(tables):
            return []
        rows = connection.execute(
            """
            SELECT o.id, o.occurred_at_utc, o.commodity, o.settlement, o.trade_form,
                   o.side, o.price, o.quantity
            FROM manual_coin_offers AS o
            WHERE NOT EXISTS (
              SELECT 1 FROM manual_coin_confirmed_trades AS t WHERE t.offer_id=o.id
            )
            ORDER BY o.occurred_at_utc DESC, o.id DESC
            LIMIT ?
            """,
            (max(1, min(int(limit), 100)),),
        ).fetchall()
        return [dict(row) for row in rows]
    finally:
        connection.close()


def insert_manual_trade_for_open_offer(
    conversation_db: Path, form: dict[str, str]
) -> dict[str, Any]:
    offer_id = normalize_integer(form.get("offer_id", ""), field="آفر انتخاب‌شده")
    now = datetime.now(timezone.utc)
    trade_live = form.get("trade_live") == "1"
    trade_time = now if trade_live else parse_tehran_form_datetime(
        form.get("trade_time", ""), field="زمان معامله"
    )
    if trade_time > now + timedelta(minutes=2):
        raise ValueError("زمان معامله نمی‌تواند بیش از دو دقیقه در آینده باشد.")
    ensure_manual_entry_schema(conversation_db)
    connection = sqlite3.connect(conversation_db)
    connection.row_factory = sqlite3.Row
    try:
        offer = connection.execute(
            """
            SELECT id, occurred_at_utc, price, quantity
            FROM manual_coin_offers WHERE id=?
            """,
            (offer_id,),
        ).fetchone()
        if offer is None:
            raise ValueError("آفر انتخاب‌شده وجود ندارد.")
        existing = connection.execute(
            "SELECT 1 FROM manual_coin_confirmed_trades WHERE offer_id=?",
            (offer_id,),
        ).fetchone()
        if existing is not None:
            raise ValueError("برای این آفر قبلاً معامله ثبت شده است.")
        if trade_time < parse_datetime(str(offer["occurred_at_utc"])):
            raise ValueError("زمان معامله نمی‌تواند قبل از زمان آفر باشد.")
        trade_price = normalize_integer(
            form.get("trade_price", ""), field="قیمت معامله", required=False
        ) or int(offer["price"])
        trade_quantity = normalize_integer(
            form.get("trade_quantity", ""), field="تعداد معامله", required=False
        )
        if (
            offer["quantity"] is not None
            and trade_quantity is not None
            and trade_quantity > int(offer["quantity"])
        ):
            raise ValueError("تعداد معامله نمی‌تواند از تعداد آفر بیشتر باشد.")
        cursor = connection.execute(
            """
            INSERT INTO manual_coin_confirmed_trades(
                offer_id, occurred_at_utc, is_live_at_entry, price, quantity,
                created_at_utc
            ) VALUES (?, ?, ?, ?, ?, ?)
            """,
            (
                offer_id, iso_utc(trade_time), int(trade_live), trade_price,
                trade_quantity, iso_utc(now),
            ),
        )
        connection.commit()
        return {"offer_id": offer_id, "trade_id": int(cursor.lastrowid)}
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()


def manual_entry_counts(conversation_db: Path) -> dict[str, int]:
    if not conversation_db.is_file():
        return {"offers": 0, "confirmed_trades": 0}
    connection = sqlite3.connect(f"file:{conversation_db.resolve()}?mode=ro", uri=True)
    try:
        tables = {str(row[0]) for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if not {"manual_coin_offers", "manual_coin_confirmed_trades"}.issubset(tables):
            return {"offers": 0, "confirmed_trades": 0}
        return {
            "offers": int(connection.execute("SELECT COUNT(*) FROM manual_coin_offers").fetchone()[0]),
            "confirmed_trades": int(connection.execute("SELECT COUNT(*) FROM manual_coin_confirmed_trades").fetchone()[0]),
        }
    finally:
        connection.close()


def _primary_numeric(value: object) -> int | float | None:
    if value is None:
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(number):
        return None
    return int(number) if number.is_integer() else number


def _primary_timestamp(value: object) -> str | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
    rendered = str(value).strip()
    return rendered or None


def _primary_input_payload(
    trace: object | None,
    *,
    snapshot_age_seconds: float,
    source_label: str,
    display_label: str,
) -> dict[str, Any]:
    freshness = str(getattr(trace, "freshness", "MISSING") or "MISSING").upper()
    observed = freshness == "FRESH"
    point = _primary_numeric(getattr(trace, "point_value", None)) if observed else None
    mean = _primary_numeric(getattr(trace, "mean_value", None)) if observed else None
    occurred_at = _primary_timestamp(getattr(trace, "occurred_at_utc", None))
    available_at = _primary_timestamp(getattr(trace, "available_at_utc", None))
    age = _primary_numeric(getattr(trace, "age_seconds", None))
    effective_age = (
        float(age) + max(0.0, snapshot_age_seconds)
        if age is not None
        else None
    )
    selection = str(
        getattr(trace, "selection_method", "PRIVATE_PRIMARY_NO_DATA")
        or "PRIVATE_PRIMARY_NO_DATA"
    )
    return {
        "status": "OBSERVED" if observed else "NO_DATA",
        "primary_freshness": freshness,
        "point_price": point,
        "latest_price": point,
        "average_price": mean,
        "llm_value": point if point is not None else mean,
        "sample_count": int(getattr(trace, "sample_count", 0) or 0),
        "latest_event_utc": occurred_at or available_at,
        "last_event_utc": occurred_at or available_at,
        "anchor_age_seconds": effective_age,
        "selection": selection,
        "price_source": source_label,
        "display_label": display_label,
        "primary_component": str(getattr(trace, "component", "") or ""),
        "source_codes": list(getattr(trace, "source_codes", ()) or ()),
        "fallback": bool(getattr(trace, "fallback", False)),
    }


def _primary_no_data_payload(*, display_label: str, reason: str) -> dict[str, Any]:
    return {
        "status": "NO_DATA",
        "primary_freshness": "MISSING",
        "point_price": None,
        "average_price": None,
        "sample_count": 0,
        "selection": reason,
        "price_source": "PRIVATE_PRIMARY",
        "display_label": display_label,
    }


def _primary_trace_status(payload: dict[str, Any]) -> str:
    if str(payload.get("status") or "").upper() == "OBSERVED":
        return "OBSERVED"
    freshness = str(payload.get("primary_freshness") or "MISSING").upper()
    return "STALE" if freshness == "STALE" else "NO_DATA"


def _primary_model_input_health(
    cash: dict[str, Any],
    tomorrow: dict[str, Any],
    *,
    importance: str,
) -> dict[str, Any]:
    settlement_statuses = {
        "CASH": _primary_trace_status(cash),
        "TOMORROW": _primary_trace_status(tomorrow),
    }
    ages = [
        float(value)
        for payload in (cash, tomorrow)
        if (value := payload.get("anchor_age_seconds")) is not None
    ]
    times = [
        str(value)
        for payload in (cash, tomorrow)
        if (value := payload.get("latest_event_utc"))
    ]
    if "OBSERVED" in settlement_statuses.values():
        status = "AVAILABLE"
    elif "STALE" in settlement_statuses.values():
        status = "STALE"
    else:
        status = "NO_DATA"
    return {
        "status": status,
        "importance": importance,
        "settlements": settlement_statuses,
        "latest_observation_age_seconds": min(ages) if ages else None,
        "latest_observation_utc": max(times) if times else None,
    }


def _primary_collector_health(
    trace: object | None,
    *,
    snapshot_age_seconds: float,
) -> dict[str, Any]:
    freshness = str(getattr(trace, "freshness", "MISSING") or "MISSING").upper()
    age = _primary_numeric(getattr(trace, "age_seconds", None))
    effective_age = (
        float(age) + max(0.0, snapshot_age_seconds)
        if age is not None
        else None
    )
    return {
        "status": {
            "FRESH": "HEALTHY",
            "STALE": "DEGRADED",
            "MISSING": "CRITICAL",
            "REJECTED": "CRITICAL",
        }.get(freshness, "CRITICAL"),
        "heartbeat_age_seconds": effective_age,
        "age_label": "آخرین دادهٔ تحویل‌شده",
        "reason_code": None if freshness == "FRESH" else freshness,
    }


def _project_primary_inputs(
    projected: dict[str, Any],
    *,
    snapshot: EstimatorSnapshotV2,
    snapshot_age_seconds: float,
) -> tuple[dict[str, Any], dict[str, Any]]:
    traces = {
        str(getattr(item, "component", "")): item
        for item in getattr(snapshot, "inputs", ())
    }
    rates = tuple(getattr(snapshot, "rates", ()))

    def representative_underlying(settlement: str) -> str | None:
        for rate in rates:
            if (
                getattr(rate, "settlement", None) == settlement
                and getattr(rate, "status", None) == "ESTIMATED"
                and getattr(rate, "underlying_source", None)
            ):
                return str(rate.underlying_source)
        return None

    def selected_trace(components: tuple[str, ...]) -> object | None:
        candidates = [traces[name] for name in components if name in traces]
        for candidate in candidates:
            if str(getattr(candidate, "freshness", "")).upper() == "FRESH":
                return candidate
        return candidates[0] if candidates else None

    settlement_payloads: dict[str, dict[str, dict[str, Any]]] = {}
    for settlement in ("CASH", "TOMORROW"):
        source = representative_underlying(settlement)
        melted_component = _PRIMARY_MELTED_COMPONENT_BY_SOURCE.get(str(source or ""))
        melted_trace = traces.get(str(melted_component or ""))
        melted = _primary_input_payload(
            melted_trace,
            snapshot_age_seconds=snapshot_age_seconds,
            source_label=_PRIMARY_MELTED_SOURCE_LABELS.get(
                str(source or ""),
                str(source or "PRIVATE_PRIMARY"),
            ),
            # The model can choose a public fallback independently for each
            # settlement. A shared card title must not attribute it to the
            # private channel; retain the exact source on each book below.
            display_label="آب‌شدهٔ انتخاب‌شده",
        )
        if source:
            melted["selection"] = source

        # A channel reference is distinct from whichever public/private form
        # the model selected. Keep the settled normal-paper minute feed
        # source-bound; missing cash data must not borrow a tomorrow quote.
        private_paper = _primary_input_payload(
            traces.get(
                "PRIVATE_GOLD_PAPER_NORMAL_TODAY"
                if settlement == "CASH"
                else "PRIVATE_GOLD_PAPER_NORMAL_TOMORROW"
            ),
            snapshot_age_seconds=snapshot_age_seconds,
            source_label="کانال خصوصی آب‌شده · کاغذی معمول",
            display_label="کانال خصوصی آب‌شده · کاغذی معمول",
        )
        private_paper["display_only"] = True

        herat_components = (
            ("USD_HERAT_CASH", "USD_HERAT_TODAY", "USD_HERAT_TOMORROW")
            if settlement == "CASH"
            else ("USD_HERAT_TOMORROW", "USD_HERAT_TODAY")
        )
        herat = _primary_input_payload(
            selected_trace(herat_components),
            snapshot_age_seconds=snapshot_age_seconds,
            source_label="دلار هرات · مسیر مستقیم PRIVATE_PRIMARY",
            display_label="دلار هرات",
        )
        xau = _primary_input_payload(
            traces.get("XAUUSD"),
            snapshot_age_seconds=snapshot_age_seconds,
            source_label="اونس مستقیم · مسیر PRIVATE_PRIMARY",
            display_label="اونس جهانی مستقیم",
        )
        xau["is_proxy"] = False
        usdt = _primary_input_payload(
            traces.get("USDT_IRT"),
            snapshot_age_seconds=snapshot_age_seconds,
            source_label="بازار عمومی USDT/IRT",
            display_label="تتر / تومان",
        )
        regime = next(
            (
                str(rate.market_regime)
                for rate in rates
                if getattr(rate, "settlement", None) == settlement
            ),
            "UNKNOWN",
        )
        settlement_payloads[settlement] = {
            "melted_gold": melted,
            "private_gold_paper": private_paper,
            "usd": herat,
            "xauusd": xau,
            "usdt": usdt,
            "generic_coin": _primary_no_data_payload(
                display_label="سکه عمومی (غیرگروهی)",
                reason="PRIVATE_PRIMARY_NO_GENERIC_COIN_INPUT",
            ),
            "order_flow": _primary_no_data_payload(
                display_label="جریان سفارش",
                reason="PRIVATE_PRIMARY_NO_ORDER_FLOW_INPUT",
            ),
            "market_regime": {
                "status": "OBSERVED" if regime != "UNKNOWN" else "NO_DATA",
                "regime": regime,
                "direction_score": None,
                "confidence": None,
                "selection": "PRIVATE_PRIMARY_RATE_REGIME_V1",
            },
        }
        book = projected.setdefault("settlements", {}).setdefault(settlement, {})
        book["inputs"] = settlement_payloads[settlement]

    cash = settlement_payloads["CASH"]
    tomorrow = settlement_payloads["TOMORROW"]
    group_traces = (
        traces.get("SOURCE_INPUT_GROUP_1"),
        traces.get("SOURCE_INPUT_GROUP_2"),
    )
    group_fresh = any(
        str(getattr(item, "freshness", "")).upper() == "FRESH"
        for item in group_traces
        if item is not None
    )
    group_ages = [
        float(age) + max(0.0, snapshot_age_seconds)
        for item in group_traces
        if item is not None
        and (age := _primary_numeric(getattr(item, "age_seconds", None))) is not None
    ]
    model_inputs = {
        "melted_gold": _primary_model_input_health(
            cash["melted_gold"], tomorrow["melted_gold"], importance="CRITICAL"
        ),
        "xauusd": _primary_model_input_health(
            cash["xauusd"], tomorrow["xauusd"], importance="CRITICAL"
        ),
        "usd": _primary_model_input_health(
            cash["usd"], tomorrow["usd"], importance="CRITICAL"
        ),
        "usdt": _primary_model_input_health(
            cash["usdt"], tomorrow["usdt"], importance="SUPPORTING"
        ),
        "generic_coin": _primary_model_input_health(
            cash["generic_coin"],
            tomorrow["generic_coin"],
            importance="OPPORTUNISTIC",
        ),
        "coin_groups": {
            "status": "AVAILABLE" if group_fresh else "NO_DATA",
            "importance": "CRITICAL",
            "settlements": {
                "CASH": "AVAILABLE" if group_fresh else "NO_DATA",
                "TOMORROW": "AVAILABLE" if group_fresh else "NO_DATA",
            },
            "latest_observation_age_seconds": min(group_ages) if group_ages else None,
        },
        "order_flow": _primary_model_input_health(
            cash["order_flow"], tomorrow["order_flow"], importance="OPPORTUNISTIC"
        ),
    }
    collectors = {
        "private_gold_primary": _primary_collector_health(
            traces.get("SOURCE_INPUT_MELTED_PRIMARY"),
            snapshot_age_seconds=snapshot_age_seconds,
        ),
        "usd_herat_primary": _primary_collector_health(
            traces.get("SOURCE_INPUT_USD_HERAT"),
            snapshot_age_seconds=snapshot_age_seconds,
        ),
        "xauusd_primary": _primary_collector_health(
            traces.get("SOURCE_INPUT_XAUUSD"),
            snapshot_age_seconds=snapshot_age_seconds,
        ),
    }
    return collectors, model_inputs


def _load_private_gold_intelligence_sidecar(
    path: Path,
    *,
    now_utc: datetime | None = None,
) -> dict[str, Any] | None:
    """Read the companion V2 intelligence sidecar, failing open on anything.

    The panel is pure operator insight: a missing, corrupt, foreign-schema, or
    stale sidecar must never disturb the primary snapshot overlay.
    """

    try:
        document = json.loads(Path(path).read_text(encoding="utf-8"))
        if not isinstance(document, dict):
            return None
        if document.get("schema_version") != _PRIVATE_GOLD_INTELLIGENCE_SCHEMA:
            return None
        status = str(document.get("status") or "").upper()
        if status not in {"OK", "STALE"} and not (
            status == "NO_DATA" and isinstance(document.get("observed_bubble"), dict)
        ):
            return None
        generated = datetime.fromisoformat(
            str(document.get("generated_at_utc") or "").replace("Z", "+00:00")
        )
        if generated.tzinfo is None:
            return None
        observed_at = (now_utc or datetime.now(timezone.utc)).astimezone(timezone.utc)
        age_seconds = (observed_at - generated.astimezone(timezone.utc)).total_seconds()
        if (
            age_seconds < -_PRIVATE_GOLD_INTELLIGENCE_FUTURE_TOLERANCE_SECONDS
            or age_seconds > _PRIVATE_GOLD_INTELLIGENCE_MAX_AGE_SECONDS
        ):
            return None
        return document
    except Exception:  # noqa: BLE001 - the sidecar is strictly additive
        return None


def _load_macro_event_intelligence_sidecar(
    path: Path,
    *,
    now_utc: datetime | None = None,
) -> dict[str, Any] | None:
    """Read the macro/geopolitical sidecar, failing open on anything.

    Calendar and news are advisory context layered on top of the gold model, so
    a missing, corrupt, foreign-schema, or stale document must never disturb the
    primary snapshot overlay.
    """

    try:
        document = json.loads(Path(path).read_text(encoding="utf-8"))
        if not isinstance(document, dict):
            return None
        if document.get("schema_version") != _MACRO_INTELLIGENCE_SCHEMA:
            return None
        generated = datetime.fromisoformat(
            str(document.get("generated_at_utc") or "").replace("Z", "+00:00")
        )
        if generated.tzinfo is None:
            return None
        observed_at = (now_utc or datetime.now(timezone.utc)).astimezone(timezone.utc)
        age_seconds = (observed_at - generated.astimezone(timezone.utc)).total_seconds()
        if (
            age_seconds < -_MACRO_INTELLIGENCE_FUTURE_TOLERANCE_SECONDS
            or age_seconds > _MACRO_INTELLIGENCE_MAX_AGE_SECONDS
        ):
            return None
        return document
    except Exception:  # noqa: BLE001 - the sidecar is strictly additive
        return None


def overlay_primary_snapshot_rates(
    state: dict[str, Any],
    *,
    snapshot_path: Path,
    now_utc: datetime | None = None,
) -> dict[str, Any]:
    """Project the authoritative V2 snapshot onto the legacy operator view.

    The estimator dashboard predates the private pipeline.  During migration
    its own legacy calculation may have no private melted-gold input even while
    the production snapshot is healthy.  This adapter changes display state
    only: it validates the complete signed-contract payload, rejects stale or
    non-primary snapshots, and never writes either estimator store.
    """

    try:
        document = json.loads(snapshot_path.read_text(encoding="utf-8"))
        payload = document.get("snapshot", document)
        snapshot = EstimatorSnapshotV2.model_validate(payload)
        if snapshot.feed_mode != "PRIVATE_PRIMARY" or snapshot.status != "OK":
            return state
        observed_at = (now_utc or datetime.now(timezone.utc)).astimezone(timezone.utc)
        age_seconds = (observed_at - snapshot.generated_at_utc).total_seconds()
        if age_seconds < 0 or age_seconds > _PRIMARY_SNAPSHOT_MAX_AGE_SECONDS:
            return state
    except (OSError, TypeError, ValueError, json.JSONDecodeError):
        return state

    projected = deepcopy(state)
    settlements = projected.setdefault("settlements", {})
    rates_by_settlement: dict[str, list[dict[str, Any]]] = {
        "CASH": [],
        "TOMORROW": [],
    }
    for rate in snapshot.rates:
        identity = _PRIMARY_RATE_NAMES.get(rate.instrument)
        if identity is None or rate.settlement not in rates_by_settlement:
            continue
        commodity_id, commodity_name = identity
        unsafe_stale_low_date_anchor = (
            rate.instrument in _PRIMARY_LOW_DATE_INSTRUMENTS
            and rate.anchor_age_seconds is not None
            and float(rate.anchor_age_seconds)
            > _PRIMARY_LOW_DATE_ANCHOR_MAX_AGE_SECONDS
        )
        estimated = (
            rate.status == "ESTIMATED"
            and rate.value is not None
            and not unsafe_stale_low_date_anchor
        )
        value = int(rate.value) if estimated else None
        lower = int(rate.lower_bound) if estimated and rate.lower_bound is not None else None
        upper = int(rate.upper_bound) if estimated and rate.upper_bound is not None else None
        rates_by_settlement[rate.settlement].append(
            {
                "commodity_id": commodity_id,
                "commodity_name": commodity_name,
                "status": "ESTIMATED" if estimated else "NO_DATA",
                "estimated_project_price": value,
                "estimated_price_toman": value * 1_000 if value is not None else None,
                "tolerance": {
                    "lower_project_price": lower,
                    "upper_project_price": upper,
                    "lower_price_toman": lower * 1_000 if lower is not None else None,
                    "upper_price_toman": upper * 1_000 if upper is not None else None,
                },
                "confidence": str(rate.confidence),
                "method": str(rate.method or rate.reason_code or "PRIVATE_PRIMARY"),
                "reason": str(rate.reason_code or "") or None,
                "market_regime": str(rate.market_regime),
            }
        )
    if any(len(rows) != len(_PRIMARY_RATE_NAMES) for rows in rates_by_settlement.values()):
        return state

    for settlement, rates in rates_by_settlement.items():
        book = settlements.setdefault(settlement, {})
        book["rates"] = rates
        regimes = {str(item.get("market_regime")) for item in rates}
        if len(regimes) == 1:
            book["market_regime"] = regimes.pop()
    collectors, model_inputs = _project_primary_inputs(
        projected,
        snapshot=snapshot,
        snapshot_age_seconds=age_seconds,
    )
    generated_at = snapshot.generated_at_utc.isoformat().replace("+00:00", "Z")
    projected["generated_at_utc"] = generated_at
    projected["window_end_utc"] = generated_at
    projected["service_status"] = "RUNNING"
    projected["input_health"] = {
        "schema_version": 2,
        "status": "HEALTHY",
        "evaluated_at_utc": generated_at,
        "reason_codes": list(snapshot.reason_codes),
        "collectors": collectors,
        "model_inputs": model_inputs,
        "authority": {
            "feed_mode": snapshot.feed_mode,
            "model_version": snapshot.model_version,
            "snapshot_id": snapshot.snapshot_id,
            "snapshot_version": snapshot.snapshot_version,
            "age_seconds": round(age_seconds, 3),
        },
    }
    gold_intelligence = _load_private_gold_intelligence_sidecar(
        snapshot_path.parent / PRIVATE_GOLD_INTELLIGENCE_SIDECAR_FILENAME,
        now_utc=observed_at,
    )
    if gold_intelligence is not None:
        projected["private_gold_intelligence"] = gold_intelligence
    macro_intelligence = _load_macro_event_intelligence_sidecar(
        snapshot_path.parent / MACRO_EVENT_INTELLIGENCE_SIDECAR_FILENAME,
        now_utc=observed_at,
    )
    if macro_intelligence is not None:
        projected["macro_event_intelligence"] = macro_intelligence
    return projected


class StateStore:
    def __init__(self, *, primary_snapshot_path: Path | None = None) -> None:
        self._lock = threading.Lock()
        configured_path = os.environ.get(_PRIMARY_SNAPSHOT_ENV, "").strip()
        self._primary_snapshot_path = primary_snapshot_path or (
            Path(configured_path).expanduser() if configured_path else None
        )
        self._state: dict[str, Any] = {
            "service_status": "STARTING",
            "generated_at_utc": iso_utc(datetime.now(timezone.utc)),
            "settlements": {},
        }

    def set(self, value: dict[str, Any]) -> None:
        with self._lock:
            self._state = value

    def get(self) -> dict[str, Any]:
        with self._lock:
            current = json.loads(json.dumps(self._state, ensure_ascii=False))
        if self._primary_snapshot_path is not None:
            current = overlay_primary_snapshot_rates(
                current,
                snapshot_path=self._primary_snapshot_path,
            )
        research = load_research_display(RUNTIME_ROOT / PRIVATE_GOLD_RESEARCH_REPORT_FILENAME)
        if research is not None:
            current["private_gold_research"] = research
        bubble = load_bubble_display(RUNTIME_ROOT / PRIVATE_GOLD_BUBBLE_REPORT_FILENAME)
        if bubble is not None:
            current["private_gold_bubble_research"] = bubble
        return current


class GroupLiveInputControl:
    """Persist the operator gate for *new* group events only.

    The collector and conversation database are deliberately untouched.  A
    disabled gate supplies a timestamp boundary to the estimator so rows
    received after that moment stay queued in the database and become
    eligible when the gate is re-enabled.  Historical rows before the
    boundary remain usable for anchors and training.

    ``get()`` reloads from disk when the control file's mtime changes so an
    operator (or automation) can flip the gate by editing the JSON without a
    process restart.  In-process ``set_enabled`` remains the authoritative
    path for the authenticated UI.
    """

    def __init__(self, path: Path) -> None:
        self._path = path
        self._lock = threading.Lock()
        self._mtime_ns: int | None = None
        self._snapshot = self._load_and_track()

    @staticmethod
    def _default() -> dict[str, Any]:
        return {
            "schema_version": 1,
            "enabled": True,
            "disabled_since_utc": None,
            "changed_at_utc": None,
            "changed_by": None,
        }

    def _stat_mtime_ns(self) -> int | None:
        try:
            return self._path.stat().st_mtime_ns
        except OSError:
            return None

    def _load(self) -> dict[str, Any]:
        if not self._path.is_file():
            return self._default()
        try:
            value = json.loads(self._path.read_text(encoding="utf-8"))
            if not isinstance(value, dict) or not isinstance(value.get("enabled"), bool):
                return self._default()
            result = self._default()
            result.update(value)
            return result
        except (OSError, ValueError, TypeError):
            return self._default()

    def _load_and_track(self) -> dict[str, Any]:
        self._mtime_ns = self._stat_mtime_ns()
        return self._load()

    def get(self) -> dict[str, Any]:
        with self._lock:
            current_mtime = self._stat_mtime_ns()
            if current_mtime != self._mtime_ns:
                self._snapshot = self._load()
                self._mtime_ns = current_mtime
            return json.loads(json.dumps(self._snapshot, ensure_ascii=False))

    def set_enabled(self, enabled: bool, *, changed_by: str) -> dict[str, Any]:
        now = iso_utc(datetime.now(timezone.utc))
        with self._lock:
            # Pick up any external file edit before applying the UI mutation.
            current_mtime = self._stat_mtime_ns()
            if current_mtime != self._mtime_ns:
                self._snapshot = self._load()
                self._mtime_ns = current_mtime
            current = self._snapshot
            next_state = dict(current)
            next_state["schema_version"] = 1
            next_state["enabled"] = bool(enabled)
            next_state["changed_at_utc"] = now
            next_state["changed_by"] = changed_by
            if enabled:
                # Clearing this boundary replays every persisted event that
                # arrived while disconnected on the next estimate refresh.
                next_state["disabled_since_utc"] = None
            elif bool(current.get("enabled", True)) or not current.get(
                "disabled_since_utc"
            ):
                next_state["disabled_since_utc"] = now
            self._snapshot = next_state
            write_json_atomic(self._path, next_state, mode=0o600)
            self._mtime_ns = self._stat_mtime_ns()
            return json.loads(json.dumps(next_state, ensure_ascii=False))


def fa_number(value: Any, *, decimals: int = 0) -> str:
    if value is None:
        return NO_DATA_TOKEN
    try:
        numeric = float(value)
    except (TypeError, ValueError):
        return html.escape(str(value))
    rendered = f"{numeric:,.{decimals}f}"
    return rendered.translate(str.maketrans("0123456789", "۰۱۲۳۴۵۶۷۸۹"))


def fa_datetime(value: str | None) -> str:
    if not value:
        return NO_DATA_TOKEN
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(TEHRAN)
        j_dt = jdatetime.datetime.fromgregorian(datetime=parsed)
        formatted = j_dt.strftime("%Y/%m/%d %H:%M:%S")
        return formatted.translate(str.maketrans("0123456789", "۰۱۲۳۴۵۶۷۸۹"))
    except Exception:
        return NO_DATA_TOKEN


CONFIDENCE_FA = {
    "MEDIUM": "متوسط",
    "LOW": "کم",
    "VERY_LOW": "بسیار کم",
    "NONE": "بدون اطمینان",
    "HIGH_OBSERVED_TRADE": "بالا؛ معامله مشاهده‌شده",
    "MEDIUM_OBSERVED_BOOK": "متوسط؛ محدوده دفتر آفر",
    "MEDIUM_MORNING_REOPEN": "متوسط؛ رژیم بازگشایی صبح",
    "HIGH_FRESH_GROUP_TRANSFER": "بالا؛ انتقال تازه از گروه",
    "LOW_STALE_GROUP_TRANSFER": "پایین؛ انتقال کهنه از گروه",
}

SETTLEMENT_FA = {"CASH": "نقدی", "TOMORROW": "فردایی"}


def render_rate_rows(rates: list[dict[str, Any]]) -> str:
    rows = []
    for rate in rates:
        status = str(rate.get("status"))
        if status == "ESTIMATED":
            project_price = fa_number(rate.get("estimated_project_price"))
            full_price = fa_number(rate.get("estimated_price_toman"))
            bubble = fa_number(float(rate.get("bubble_ratio") or 0) * 100, decimals=2) + "٪"
            tolerance = rate.get("tolerance") or {}
            price_range = (
                f"{fa_number(tolerance.get('lower_project_price'))} تا "
                f"{fa_number(tolerance.get('upper_project_price'))}"
            )
            pressure = fa_number(
                float(rate.get("market_pressure_score") or 0) * 100,
                decimals=1,
            ) + "٪"
        else:
            project_price = NO_DATA_TOKEN
            full_price = NO_DATA_TOKEN
            bubble = NO_DATA_TOKEN
            price_range = NO_DATA_TOKEN
            pressure = NO_DATA_TOKEN
        confidence = CONFIDENCE_FA.get(str(rate.get("confidence")), str(rate.get("confidence")))
        samples = fa_number(rate.get("training_sample_count", 0))
        method = html.escape(str(rate.get("method") or rate.get("reason") or "—"))
        css = "ok" if status == "ESTIMATED" else "missing"
        rows.append(
            "<tr>"
            f"<td>{html.escape(str(rate['commodity_name']))}</td>"
            f"<td class='{css}'>{project_price}</td>"
            f"<td class='{css}'>{full_price}</td>"
            f"<td class='{css}'>{price_range}</td>"
            f"<td>{bubble}</td>"
            f"<td>{pressure}</td>"
            f"<td>{html.escape(confidence)}</td>"
            f"<td>{samples}</td>"
            f"<td class='method'>{method}</td>"
            "</tr>"
        )
    return "".join(rows)


def render_combined_rate_rows(settlements: dict[str, dict[str, Any]]) -> str:
    """Pivot estimates: commodities are rows, cash/tomorrow are columns."""
    by_commodity: dict[str, dict[str, dict[str, Any]]] = {}
    ordered_names: list[str] = []
    for settlement in ("CASH", "TOMORROW"):
        for rate in settlements.get(settlement, {}).get("rates", []):
            name = str(rate.get("commodity_name") or "—")
            if name not in by_commodity:
                by_commodity[name] = {}
                ordered_names.append(name)
            by_commodity[name][settlement] = rate

    def cell(rate: dict[str, Any] | None) -> str:
        if not rate or str(rate.get("status")) != "ESTIMATED":
            return f"<span class='missing'>{NO_DATA_TOKEN}</span>"
        tolerance = rate.get("tolerance") or {}
        method = str(rate.get("method") or "")
        reopen_badge = (
            "<small style='color:#a5b4fc'>رژیم بازگشایی</small>"
            if "MORNING_REOPEN" in method
            else ""
        )
        return (
            f"<strong>{fa_number(rate.get('estimated_project_price'))}</strong>"
            f"<small>{fa_number(tolerance.get('lower_project_price'))} تا "
            f"{fa_number(tolerance.get('upper_project_price'))}</small>"
            f"{reopen_badge}"
        )

    return "".join(
        "<tr>"
        f"<td><strong>{html.escape(name)}</strong></td>"
        f"<td class='rate-cell cash'>{cell(by_commodity[name].get('CASH'))}</td>"
        f"<td class='rate-cell tomorrow'>{cell(by_commodity[name].get('TOMORROW'))}</td>"
        "</tr>"
        for name in ordered_names
    ) or f"<tr><td colspan='3' class='missing'>{NO_DATA_TOKEN}</td></tr>"


def read_melted_minute_averages(
    market_db: Path, end_value: str | None,
) -> dict[str, dict[str, Any]]:
    """Read paper/physical 30-second means solely for the dashboard."""
    empty = {form: {"average_price": None, "sample_count": 0} for form in ("PAPER", "PHYSICAL")}
    if not end_value or not market_db.exists():
        return empty
    try:
        end = parse_datetime(end_value)
        start = iso_utc(end - timedelta(seconds=30))
        connection = sqlite3.connect(f"file:{market_db.resolve()}?mode=ro", uri=True)
        connection.row_factory = sqlite3.Row
        result: dict[str, dict[str, Any]] = {}
        for form in ("PAPER", "PHYSICAL"):
            row = connection.execute(
                """
                SELECT AVG(price_num) AS average_price, COUNT(*) AS sample_count,
                       MAX(event_time_utc) AS last_event_utc
                FROM price_events
                WHERE instrument='MELTED_GOLD' AND trade_form=?
                  AND event_time_utc > ? AND event_time_utc <= ?
                """,
                (form, start, iso_utc(end)),
            ).fetchone()
            result[form] = {
                "average_price": float(row["average_price"]) if row["average_price"] is not None else None,
                "sample_count": int(row["sample_count"] or 0),
                "last_event_utc": row["last_event_utc"],
            }
        connection.close()
        return result
    except (OSError, sqlite3.Error, ValueError):
        return empty


def read_recent_group_activity(conversation_db: Path) -> dict[str, list[dict[str, Any]]]:
    """Return the compact canonical audit feed, separated by source group.

    Reporting rows deliberately include audit-only detections.  Model-facing
    readers still require the realtime/training quality flags, so a delayed or
    pending fact can be visible to the operator without entering an estimate.
    """
    result = {"group_1_offers": [], "group_2_offers": [], "group_1_trades": [], "group_2_trades": []}
    if not conversation_db.exists():
        return result
    try:
        connection = sqlite3.connect(f"file:{conversation_db.resolve()}?mode=ro", uri=True)
        connection.row_factory = sqlite3.Row
        tables = {
            str(row[0])
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )
        }
        canonical = "canonical_group_projection" in tables
        for group in ("group_1", "group_2"):
            if canonical:
                offer_rows = connection.execute(
                    """
                    SELECT COALESCE(
                               json_extract(m.relevance_json,'$.source_event_time_utc'),
                               m.event_time_utc
                           ) AS event_time_utc,
                           o.commodity,o.side,o.price,o.quantity,o.settlement,
                           COALESCE(q.realtime_eligible,0) AS model_eligible,
                           q.exclusion_reason
                    FROM canonical_group_projection p
                    JOIN offers o ON o.id=p.row_id AND p.event_type='OFFER'
                    JOIN messages m
                      ON m.import_id=o.import_id AND m.message_id=o.message_id
                    LEFT JOIN offer_market_quality q ON q.offer_id=o.id
                    WHERE m.source_html_file=?
                    ORDER BY event_time_utc DESC,o.id DESC LIMIT 10
                    """,
                    (group,),
                ).fetchall()
                trade_rows = connection.execute(
                    """
                    SELECT COALESCE(
                               json_extract(m.relevance_json,'$.source_event_time_utc'),
                               json_extract(t.context_json,'$.source_event_time_utc'),
                               t.event_time_utc
                           ) AS event_time_utc,
                           t.commodity,t.side,t.price,t.quantity,t.settlement,
                           COALESCE(q.realtime_eligible,0) AS model_eligible,
                           q.exclusion_reason
                    FROM canonical_group_projection p
                    JOIN confirmed_trades t
                      ON t.id=p.row_id AND p.event_type='TRADE'
                    JOIN messages m
                      ON m.import_id=t.import_id
                     AND m.message_id=t.confirmation_message_id
                    LEFT JOIN trade_market_quality q ON q.trade_id=t.id
                    WHERE m.source_html_file=?
                    ORDER BY event_time_utc DESC,t.id DESC LIMIT 10
                    """,
                    (group,),
                ).fetchall()
            else:
                offer_rows = connection.execute(
                    """
                    SELECT m.event_time_utc,o.commodity,o.side,o.price,o.quantity,o.settlement,
                           1 AS model_eligible,NULL AS exclusion_reason
                    FROM offers o JOIN messages m
                      ON m.import_id=o.import_id AND m.message_id=o.message_id
                    WHERE m.source_html_file=?
                    ORDER BY m.event_time_utc DESC LIMIT 10
                    """,
                    (group,),
                ).fetchall()
                trade_rows = connection.execute(
                    """
                    SELECT t.event_time_utc,t.commodity,t.side,t.price,t.quantity,t.settlement,
                           1 AS model_eligible,NULL AS exclusion_reason
                    FROM confirmed_trades t JOIN messages m
                      ON m.import_id=t.import_id
                     AND m.message_id=t.confirmation_message_id
                    WHERE m.source_html_file=?
                    ORDER BY t.event_time_utc DESC LIMIT 10
                    """,
                    (group,),
                ).fetchall()
            result[f"{group}_offers"] = [dict(row) for row in offer_rows]
            result[f"{group}_trades"] = [dict(row) for row in trade_rows]
        connection.close()
    except (OSError, sqlite3.Error):
        return result
    return result


def render_live_rows(items: list[dict[str, Any]], *, kind: str) -> str:
    if not items:
        return f"<li class='missing'>{NO_DATA_TOKEN}</li>"
    side = {"BUY": "خرید", "SELL": "فروش"}
    rows = []
    for item in items:
        quantity = f" / {fa_number(item.get('quantity'))} عدد" if item.get("quantity") is not None else ""
        reason = str(item.get("exclusion_reason") or "")
        if bool(item.get("model_eligible")):
            status = "<small class='fact-status model'>ورودی مدل</small>"
        elif reason == "CANONICAL_FACT_ARRIVED_TOO_LATE":
            status = "<small class='fact-status audit'>دیررس؛ فقط گزارش</small>"
        elif reason == "CONDITIONAL_GROUP_FACT":
            status = "<small class='fact-status audit'>شرطی؛ فقط گزارش</small>"
        else:
            status = "<small class='fact-status review'>نیازمند بررسی</small>"
        rows.append(
            "<li>"
            f"<time>{fa_datetime(item.get('event_time_utc'))}</time> "
            f"<strong>{html.escape(str(item.get('commodity') or '—'))}</strong> "
            f"{side.get(str(item.get('side')), '—')} {fa_number(item.get('price'))}{quantity}"
            f" <small>{SETTLEMENT_FA.get(str(item.get('settlement')), '—')}</small>"
            f" {status}"
            "</li>"
        )
    return "".join(rows)


def render_group_activity_fragment(
    conversation_db: Path,
    *,
    input_health: object | None = None,
) -> str:
    activity = read_recent_group_activity(conversation_db)

    def timestamp_with_age(value: object) -> str:
        if not value:
            return "ثبت نشده"
        try:
            observed = parse_datetime(str(value))
        except (TypeError, ValueError):
            return "نامعتبر"
        age_seconds = max(
            0,
            int((datetime.now(timezone.utc) - observed).total_seconds()),
        )
        return (
            f"{fa_datetime(iso_utc(observed))} "
            f"({fa_number(age_seconds // 60)} دقیقه پیش)"
        )

    def runtime_summary() -> str:
        health = input_health if isinstance(input_health, dict) else {}
        collectors = health.get("collectors")
        collectors = collectors if isinstance(collectors, dict) else {}
        projection = collectors.get("coin_group_projection")
        projection = projection if isinstance(projection, dict) else {}
        details = projection.get("details")
        details = details if isinstance(details, dict) else {}
        if not details:
            return ""
        collector_status = str(projection.get("status") or "UNKNOWN").upper()
        collector_text = "سالم" if collector_status == "HEALTHY" else "نیازمند توجه"
        price_outliers = int(details.get("live_book_price_outliers") or 0)
        causal_mismatches = int(details.get("causal_trade_mismatches") or 0)
        cards: list[str] = []
        for group_number in (1, 2):
            prefix = f"group_{group_number}"
            canonical = details.get(f"{prefix}_latest_canonical_event_utc")
            eligible = details.get(f"{prefix}_latest_eligible_event_utc")
            pending = int(details.get(f"{prefix}_pending_review_total") or 0)
            rejected = int(details.get(f"{prefix}_rejected_total") or 0)
            model_active = False
            if eligible:
                try:
                    model_active = (
                        datetime.now(timezone.utc)
                        - parse_datetime(str(eligible))
                    ).total_seconds() <= GROUP_ANCHOR_WINDOW_SECONDS
                except (TypeError, ValueError):
                    model_active = False
            model_text = "ورودی فعال دارد" if model_active else "ورودی فعال ندارد"
            cards.append(
                "<article class='group-runtime-card'>"
                f"<div><strong>گروه {fa_number(group_number)}</strong>"
                f"<span class='activity-freshness {'fresh' if model_active else 'stale'}'>"
                f"مدل {model_text}</span></div>"
                f"<small>وضعیت دریافت: {collector_text}</small>"
                f"<small>جدیدترین رویداد ثبت‌شده: {timestamp_with_age(canonical)}</small>"
                f"<small>جدیدترین ورودی پذیرفته‌شدهٔ canonical: "
                f"{timestamp_with_age(eligible)}</small>"
                f"<small>در انتظار بررسی: {fa_number(pending)} · "
                f"رد/نادیده: {fa_number(rejected)}</small>"
                "</article>"
            )
        return (
            "<div class='group-runtime-summary'>"
            "<h3>وضعیت واقعی دریافت و مصرف مدل</h3>"
            "<p>رویداد ثبت‌شده با داده‌ای که کنترل کیفیت پذیرفته و مدل مصرف می‌کند یکسان نیست.</p>"
            "<p class='group-safety-gates'>گیت‌های ایمنی مدل: "
            f"ناهمخوانی معامله با آفر ریشه {fa_number(causal_mismatches)} · "
            f"پرت قیمتی نسبت به آفرهای زنده {fa_number(price_outliers)}</p>"
            f"<div class='group-runtime-grid'>{''.join(cards)}</div>"
            "</div>"
        )

    def freshness(group: str, kind: str) -> str:
        plural = "offers" if kind == "offer" else "trades"
        kind_fa = "آفر" if kind == "offer" else "معامله"
        rows = list(activity.get(f"{group}_{plural}", []))
        observed: list[datetime] = []
        model_observed: list[datetime] = []
        for row in rows:
            try:
                parsed_time = parse_datetime(str(row.get("event_time_utc") or ""))
                observed.append(parsed_time)
                if bool(row.get("model_eligible")):
                    model_observed.append(parsed_time)
            except (TypeError, ValueError):
                continue
        if not observed:
            return (
                "<small class='activity-freshness stale'>"
                f"هیچ {kind_fa} تشخیص‌داده‌شده‌ای ثبت نشده</small>"
            )
        latest = max(observed)
        age_seconds = max(
            0,
            int((datetime.now(timezone.utc) - latest).total_seconds()),
        )
        latest_model = max(model_observed) if model_observed else None
        model_age = (
            max(0, int((datetime.now(timezone.utc) - latest_model).total_seconds()))
            if latest_model is not None
            else None
        )
        fresh = model_age is not None and model_age <= GROUP_ANCHOR_WINDOW_SECONDS
        if latest_model is None:
            model_status = f"بدون {kind_fa} فعال برای مدل؛ هیچ ردیف مدل‌پذیری در این فهرست نیست"
        elif fresh:
            model_status = (
                f"{kind_fa} فعال برای مدل"
                if latest_model == latest
                else f"{kind_fa} فعال برای مدل · آخرین ورودی مدل: {fa_datetime(iso_utc(latest_model))}"
            )
        else:
            model_status = (
                f"بدون {kind_fa} فعال برای مدل"
                if latest_model == latest
                else f"بدون {kind_fa} فعال برای مدل · آخرین ورودی مدل: {fa_datetime(iso_utc(latest_model))}"
            )
        return (
            f"<small class='activity-freshness {'fresh' if fresh else 'stale'}'>"
            f"آخرین {kind_fa} تشخیص‌داده‌شده: {fa_datetime(iso_utc(latest))} "
            f"({fa_number(age_seconds // 60)} دقیقه پیش) · {model_status}</small>"
        )
    return f"""<section><div class="section-head"><h2>آخرین آفرها و معاملات تشخیص‌داده‌شده</h2><span class="badge">زنده و تفکیک‌شده</span></div>
      <p class="activity-scope-note">این فهرست تشخیص‌های canonical را نشان می‌دهد؛ برچسب هر ردیف مشخص می‌کند داده وارد مدل شده یا فقط برای گزارش/بررسی نگه داشته شده است. پیام‌های غیرآفر و غیرمعامله در این فهرست نیستند.</p>
      {runtime_summary()}
      <div class="group-grid">
        <article class="feed-card"><h3>۱۰ آفر آخر — گروه ۱</h3>{freshness('group_1', 'offer')}<ul>{render_live_rows(activity.get('group_1_offers', []), kind='offer')}</ul></article>
        <article class="feed-card"><h3>۱۰ آفر آخر — گروه ۲</h3>{freshness('group_2', 'offer')}<ul>{render_live_rows(activity.get('group_2_offers', []), kind='offer')}</ul></article>
        <article class="feed-card"><h3>۱۰ معاملهٔ آخر — گروه ۱</h3>{freshness('group_1', 'trade')}<ul>{render_live_rows(activity.get('group_1_trades', []), kind='trade')}</ul></article>
        <article class="feed-card"><h3>۱۰ معاملهٔ آخر — گروه ۲</h3>{freshness('group_2', 'trade')}<ul>{render_live_rows(activity.get('group_2_trades', []), kind='trade')}</ul></article>
      </div>
    </section>"""


def find_analytics_db(conversation_db: Path) -> Path | None:
    if conversation_db.exists():
        try:
            connection = sqlite3.connect(
                f"file:{conversation_db.resolve()}?mode=ro", uri=True
            )
            canonical = connection.execute(
                """
                SELECT 1 FROM sqlite_master
                WHERE type='table' AND name='canonical_group_projection'
                """
            ).fetchone()
            connection.close()
            if canonical is not None:
                return conversation_db
        except sqlite3.Error:
            pass
    analytics_root = Path(
        os.environ.get(
            "COIN_RATE_ESTIMATOR_ANALYTICS_DIR",
            str(RUNTIME_ROOT / "analytics"),
        )
    ).expanduser()
    snapshots = sorted(
        glob.glob(str(analytics_root / "training-snapshots" / "group-training-*.sqlite3"))
    )
    if snapshots:
        return Path(snapshots[-1])
    shadow = analytics_root / "group_training_dataset_shadow.sqlite3"
    if shadow.exists():
        return shadow
    if conversation_db.exists():
        return conversation_db
    return None


def parse_shamsi_to_utc_iso(shamsi_str: str, *, is_end: bool = False) -> str | None:
    if not shamsi_str:
        return None
    cleaned = shamsi_str.replace("/", "-").strip()
    parts = [int(p) for p in cleaned.split("-") if p.isdigit()]
    if len(parts) != 3:
        return None
    try:
        jdate = jdatetime.date(parts[0], parts[1], parts[2])
        gdate = jdate.togregorian()
        time_part = dt_time(23, 59, 59, 999999) if is_end else dt_time(0, 0, 0)
        dt = datetime.combine(gdate, time_part).replace(tzinfo=TEHRAN)
        return dt.astimezone(timezone.utc).isoformat()
    except Exception:
        return None


def calculate_time_bounds(range_type: str, start_shamsi: str | None = None, end_shamsi: str | None = None) -> tuple[str, str, str]:
    tehran_now = datetime.now(TEHRAN)
    if range_type == "7d":
        start_dt = (tehran_now - timedelta(days=7)).replace(hour=0, minute=0, second=0, microsecond=0)
        end_dt = tehran_now
        label = "۷ روز اخیر"
    elif range_type == "30d":
        start_dt = (tehran_now - timedelta(days=30)).replace(hour=0, minute=0, second=0, microsecond=0)
        end_dt = tehran_now
        label = "۳۰ روز اخیر (۱ ماهه)"
    elif range_type == "custom" and (start_shamsi or end_shamsi):
        iso_start = parse_shamsi_to_utc_iso(start_shamsi, is_end=False) if start_shamsi else None
        iso_end = parse_shamsi_to_utc_iso(end_shamsi, is_end=True) if end_shamsi else None
        start_str = iso_start or "1970-01-01T00:00:00+00:00"
        end_str = iso_end or tehran_now.astimezone(timezone.utc).isoformat()
        label = f"بازه شمسی ({start_shamsi or 'ابتدا'} تا {end_shamsi or 'اکنون'})"
        return start_str, end_str, label
    else:
        start_dt = tehran_now.replace(hour=0, minute=0, second=0, microsecond=0)
        end_dt = tehran_now.replace(hour=23, minute=59, second=59, microsecond=999999)
        label = "امروز (روز جاری)"

    start_str = start_dt.astimezone(timezone.utc).isoformat()
    end_str = end_dt.astimezone(timezone.utc).isoformat()
    return start_str, end_str, label


def query_user_analytics(
    conversation_db: Path,
    *,
    range_type: str = "today",
    start_shamsi: str | None = None,
    end_shamsi: str | None = None,
) -> dict[str, Any]:
    db_path = find_analytics_db(conversation_db)
    start_utc, end_utc, label = calculate_time_bounds(range_type, start_shamsi, end_shamsi)

    def empty_group() -> dict[str, Any]:
        return {
            "summary": {
                "total_offer_count": 0,
                "total_offer_qty": 0,
                "total_trade_count": 0,
                "total_trade_qty": 0,
            },
            "top_offer_count": [],
            "top_trade_count": [],
            "top_offer_qty": [],
            "top_trade_qty": [],
        }

    empty_result = {
        "range_type": range_type,
        "range_label": label,
        "start_utc": start_utc,
        "end_utc": end_utc,
        "start_shamsi": start_shamsi or "",
        "end_shamsi": end_shamsi or "",
        "data_source": "NO_DATA",
        "identity_analytics_available": False,
        "groups": {1: empty_group(), 2: empty_group()},
    }
    if not db_path or not db_path.exists():
        return empty_result

    try:
        conn = sqlite3.connect(f"file:{db_path.resolve()}?mode=ro", uri=True)
        conn.row_factory = sqlite3.Row
        tables = [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()]
        if "canonical_group_projection" in tables:
            groups_data: dict[int, dict[str, Any]] = {}
            for group in (1, 2):
                source_file = f"group_{group}"
                offer_row = conn.execute(
                    """
                    SELECT COUNT(*) AS c,
                           SUM(COALESCE(o.quantity,1)) AS q,
                           SUM(CASE WHEN COALESCE(mq.realtime_eligible,0)=1 THEN 1 ELSE 0 END) AS model_c,
                           SUM(CASE WHEN COALESCE(mq.realtime_eligible,0)=0 THEN 1 ELSE 0 END) AS audit_c
                    FROM canonical_group_projection p
                    JOIN offers o ON o.id=p.row_id AND p.event_type='OFFER'
                    JOIN messages m
                      ON m.import_id=o.import_id AND m.message_id=o.message_id
                    LEFT JOIN offer_market_quality mq ON mq.offer_id=o.id
                    WHERE m.source_html_file=?
                      AND COALESCE(
                            json_extract(m.relevance_json,'$.source_event_time_utc'),
                            m.event_time_utc
                          ) >= ?
                      AND COALESCE(
                            json_extract(m.relevance_json,'$.source_event_time_utc'),
                            m.event_time_utc
                          ) <= ?
                    """,
                    (source_file, start_utc, end_utc),
                ).fetchone()
                trade_row = conn.execute(
                    """
                    SELECT COUNT(*) AS c,
                           SUM(COALESCE(t.quantity,1)) AS q,
                           SUM(CASE WHEN COALESCE(mq.realtime_eligible,0)=1 THEN 1 ELSE 0 END) AS model_c,
                           SUM(CASE WHEN COALESCE(mq.realtime_eligible,0)=0 THEN 1 ELSE 0 END) AS audit_c
                    FROM canonical_group_projection p
                    JOIN confirmed_trades t
                      ON t.id=p.row_id AND p.event_type='TRADE'
                    JOIN messages m
                      ON m.import_id=t.import_id
                     AND m.message_id=t.confirmation_message_id
                    LEFT JOIN trade_market_quality mq ON mq.trade_id=t.id
                    WHERE m.source_html_file=?
                      AND COALESCE(
                            json_extract(m.relevance_json,'$.source_event_time_utc'),
                            json_extract(t.context_json,'$.source_event_time_utc'),
                            t.event_time_utc
                          ) >= ?
                      AND COALESCE(
                            json_extract(m.relevance_json,'$.source_event_time_utc'),
                            json_extract(t.context_json,'$.source_event_time_utc'),
                            t.event_time_utc
                          ) <= ?
                    """,
                    (source_file, start_utc, end_utc),
                ).fetchone()
                groups_data[group] = {
                    "summary": {
                        "total_offer_count": int(offer_row["c"] or 0),
                        "total_offer_qty": int(offer_row["q"] or 0),
                        "total_trade_count": int(trade_row["c"] or 0),
                        "total_trade_qty": int(trade_row["q"] or 0),
                        "model_eligible_offer_count": int(offer_row["model_c"] or 0),
                        "audit_only_offer_count": int(offer_row["audit_c"] or 0),
                        "model_eligible_trade_count": int(trade_row["model_c"] or 0),
                        "audit_only_trade_count": int(trade_row["audit_c"] or 0),
                    },
                    "top_offer_count": [],
                    "top_trade_count": [],
                    "top_offer_qty": [],
                    "top_trade_qty": [],
                }
            conn.close()
            return {
                "range_type": range_type,
                "range_label": label,
                "start_utc": start_utc,
                "end_utc": end_utc,
                "start_shamsi": start_shamsi or "",
                "end_shamsi": end_shamsi or "",
                "data_source": "CANONICAL_LIVE_AUDIT",
                "identity_analytics_available": False,
                "groups": groups_data,
            }
        if "offer_training_examples" not in tables or "confirmed_trade_training_examples" not in tables:
            conn.close()
            return empty_result

        groups_data = {}
        for group in (1, 2):
            top_offer_count = [
                dict(r) for r in conn.execute(
                    """
                    SELECT offerer_name AS username, COUNT(*) AS count
                    FROM offer_training_examples
                    WHERE group_number = ? AND occurred_at_utc >= ? AND occurred_at_utc <= ?
                    GROUP BY offerer_name ORDER BY count DESC LIMIT 10
                    """,
                    (group, start_utc, end_utc),
                ).fetchall()
            ]

            top_trade_count = [
                dict(r) for r in conn.execute(
                    """
                    WITH user_trades AS (
                        SELECT offerer_name AS username FROM confirmed_trade_training_examples WHERE group_number = ? AND occurred_at_utc >= ? AND occurred_at_utc <= ?
                        UNION ALL
                        SELECT counterparty_name AS username FROM confirmed_trade_training_examples WHERE group_number = ? AND occurred_at_utc >= ? AND occurred_at_utc <= ? AND counterparty_name IS NOT NULL AND counterparty_name != ''
                    )
                    SELECT username, COUNT(*) AS count FROM user_trades GROUP BY username ORDER BY count DESC LIMIT 10
                    """,
                    (group, start_utc, end_utc, group, start_utc, end_utc),
                ).fetchall()
            ]

            top_offer_qty = [
                dict(r) for r in conn.execute(
                    """
                    SELECT offerer_name AS username, SUM(COALESCE(quantity, 1)) AS total_qty
                    FROM offer_training_examples
                    WHERE group_number = ? AND occurred_at_utc >= ? AND occurred_at_utc <= ?
                    GROUP BY offerer_name ORDER BY total_qty DESC LIMIT 10
                    """,
                    (group, start_utc, end_utc),
                ).fetchall()
            ]

            top_trade_qty = [
                dict(r) for r in conn.execute(
                    """
                    WITH user_trade_qty AS (
                        SELECT offerer_name AS username, COALESCE(quantity, 1) AS qty FROM confirmed_trade_training_examples WHERE group_number = ? AND occurred_at_utc >= ? AND occurred_at_utc <= ?
                        UNION ALL
                        SELECT counterparty_name AS username, COALESCE(quantity, 1) AS qty FROM confirmed_trade_training_examples WHERE group_number = ? AND occurred_at_utc >= ? AND occurred_at_utc <= ? AND counterparty_name IS NOT NULL AND counterparty_name != ''
                    )
                    SELECT username, SUM(qty) AS total_qty FROM user_trade_qty GROUP BY username ORDER BY total_qty DESC LIMIT 10
                    """,
                    (group, start_utc, end_utc, group, start_utc, end_utc),
                ).fetchall()
            ]

            total_offer_row = conn.execute(
                """
                SELECT COUNT(*) AS c, SUM(COALESCE(quantity, 1)) AS q
                FROM offer_training_examples
                WHERE group_number = ? AND occurred_at_utc >= ? AND occurred_at_utc <= ?
                """,
                (group, start_utc, end_utc),
            ).fetchone()

            total_trade_row = conn.execute(
                """
                SELECT COUNT(*) AS c, SUM(COALESCE(quantity, 1)) AS q
                FROM confirmed_trade_training_examples
                WHERE group_number = ? AND occurred_at_utc >= ? AND occurred_at_utc <= ?
                """,
                (group, start_utc, end_utc),
            ).fetchone()

            summary = {
                "total_offer_count": total_offer_row["c"] if total_offer_row else 0,
                "total_offer_qty": total_offer_row["q"] if (total_offer_row and total_offer_row["q"]) else 0,
                "total_trade_count": total_trade_row["c"] if total_trade_row else 0,
                "total_trade_qty": total_trade_row["q"] if (total_trade_row and total_trade_row["q"]) else 0,
            }

            groups_data[group] = {
                "summary": summary,
                "top_offer_count": top_offer_count,
                "top_trade_count": top_trade_count,
                "top_offer_qty": top_offer_qty,
                "top_trade_qty": top_trade_qty,
            }

        conn.close()
        return {
            "range_type": range_type,
            "range_label": label,
            "start_utc": start_utc,
            "end_utc": end_utc,
            "start_shamsi": start_shamsi or "",
            "end_shamsi": end_shamsi or "",
            "data_source": "LEGACY_TRAINING_SNAPSHOT",
            "identity_analytics_available": True,
            "groups": groups_data,
        }
    except Exception:
        return empty_result


_EVENT_AUDIT_MODELS = (
    "MAIN_ONLINE",
    "SHADOW1_PREVIOUS",
    "SHADOW2_MORNING_REOPEN",
    "SHADOW3_ML_RESIDUAL",
)
_EVENT_AUDIT_MODEL_LABELS = {
    "MAIN_ONLINE": "مدل اصلی زنده",
    "SHADOW1_PREVIOUS": "Shadow قبلی",
    "SHADOW2_MORNING_REOPEN": "Shadow بازگشایی",
    "SHADOW3_ML_RESIDUAL": "Shadow یادگیری ماشین",
}
_FEEDBACK_COMMODITY_LABELS = {
    "UNRESOLVED": "نامشخص / نامرتبط",
    "IMAM": "امام",
    "BAHAR": "بهار آزادی",
    "QUARTER_BAHAR": "ربع بهار",
    "HALF_BAHAR": "نیم بهار",
    "QUARTER_LOW_DATE": "ربع تاریخ پایین",
    "HALF_LOW_DATE": "نیم تاریخ پایین",
    "ONE_GRAM": "یک گرمی مرکزی",
}
_FEEDBACK_LABEL_TO_COMMODITY = {
    label: code for code, label in _FEEDBACK_COMMODITY_LABELS.items()
}
_FEEDBACK_SETTLEMENT_LABELS = {
    "CASH": "نقدی",
    "TODAY": "امروزی کاغذی",
    "TOMORROW": "فردایی",
}
_PARSER_FEEDBACK_ERROR_FA = {
    "parser_feedback_event_not_found": "این رویداد دیگر در دفتر canonical موجود نیست.",
    "parser_feedback_ambiguous_fields_invalid": "حداقل یک فیلد مبهم معتبر انتخاب کنید.",
    "parser_feedback_boolean_field_invalid": "وضعیت رویداد یا شرطی‌بودن نامعتبر است.",
    "parser_feedback_numeric_field_invalid": "فی یا تعداد باید عدد معتبر باشد.",
    "parser_feedback_full_toman_price_invalid": "فی کامل باید به تومان و مضرب ۱۰۰۰ باشد.",
    "parser_feedback_commodity_invalid": "برای رویداد معتبر یک کالای مشخص انتخاب کنید.",
    "parser_feedback_side_invalid": "سمت خرید/فروش نامعتبر است.",
    "parser_feedback_settlement_invalid": "نوع تسویه نامعتبر است.",
    "parser_feedback_trade_form_invalid": "نوع بازار نامعتبر است.",
    "parser_feedback_price_outside_commodity_band": "فی خارج از بازهٔ معتبر کالای انتخابی است.",
    "parser_feedback_price_invalid": "فی رویداد نامعتبر است.",
    "parser_feedback_quantity_invalid": "تعداد باید بین ۱ تا ۱۰۰ باشد.",
}


def _parser_feedback_error_message(error: BaseException) -> str:
    return _PARSER_FEEDBACK_ERROR_FA.get(
        str(error), "بازخورد با قرارداد parser سازگار نیست."
    )


def _load_private_group_text_by_event(
    staging_db: Path | None,
    event_ids: set[bytes],
) -> dict[bytes, dict[str, str]]:
    """Resolve current raw text from bounded private staging, without copying it.

    Event keys are reconstructed at this private boundary.  No Telegram message
    identifier, sender identity, or text crosses into Market Store or feedback
    storage; returned text exists only for the authenticated response render.
    """

    if staging_db is None or not event_ids:
        return {}
    try:
        database = staging_db.expanduser().resolve()
        database.relative_to(REPO_ROOT.resolve())
    except ValueError:
        pass
    except (OSError, RuntimeError):
        return {}
    else:
        return {}
    if not database.is_file():
        return {}

    connection: sqlite3.Connection | None = None
    try:
        connection = sqlite3.connect(f"file:{database}?mode=ro", uri=True)
        connection.row_factory = sqlite3.Row
        if connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' "
            "AND name='coin_group_staged_messages'"
        ).fetchone() is None:
            return {}
        now = iso_utc(datetime.now(timezone.utc))
        rows = connection.execute(
            """
            SELECT group_number,message_id,event_time_utc,available_at_utc,
                   message_text,reply_to_message_id
            FROM coin_group_staged_messages
            WHERE available_at_utc<=? AND expires_at_utc>?
            ORDER BY group_number,event_time_utc,message_id
            """,
            (now, now),
        ).fetchall()
    except (OSError, sqlite3.Error, ValueError):
        return {}
    finally:
        if connection is not None:
            connection.close()

    by_message = {
        (int(row["group_number"]), int(row["message_id"])): row for row in rows
    }
    resolved: dict[bytes, dict[str, str]] = {}
    for row in rows:
        group_number = int(row["group_number"])
        message_id = int(row["message_id"])
        raw_text = str(row["message_text"] or "")
        source = CoinGroupMessageInput(
            group_number=group_number,
            source_event_id=message_id,
            published_at_utc=str(row["event_time_utc"]),
            available_at_utc=str(row["available_at_utc"]),
            text=raw_text,
        )
        try:
            offer_count = len(parse_coin_group_offers(source))
        except (TypeError, ValueError):
            offer_count = 0
        for offer_index in range(offer_count):
            event_key = derive_event_key(
                "coin-group-offer-v1", group_number, message_id, offer_index
            )
            if event_key in event_ids:
                resolved[event_key] = {
                    "raw_offer_text": raw_text,
                    "raw_event_text": raw_text,
                }

        reply_id = row["reply_to_message_id"]
        if reply_id is None:
            continue
        root = row
        seen = {message_id}
        while root["reply_to_message_id"] is not None:
            parent_id = int(root["reply_to_message_id"])
            if parent_id in seen:
                break
            parent = by_message.get((group_number, parent_id))
            if parent is None:
                break
            seen.add(parent_id)
            root = parent
        root_message_id = int(root["message_id"])
        if root_message_id == message_id:
            continue
        event_key = derive_event_key(
            "coin-group-trade-v1", group_number, root_message_id, message_id
        )
        if event_key in event_ids:
            resolved[event_key] = {
                "raw_offer_text": str(root["message_text"] or ""),
                "raw_event_text": raw_text,
            }
    return resolved


def query_model_event_audit(
    conversation_db: Path,
    calibration_db: Path,
    *,
    feedback_db: Path = DEFAULT_REVIEW_DECISIONS_DB,
    coin_group_staging_db: Path | None = None,
    range_type: str = "today",
    start_shamsi: str | None = None,
    end_shamsi: str | None = None,
) -> dict[str, Any]:
    """Join every canonical detection to the first model cycle that saw it.

    The join is intentionally one-way: only rows whose quality contract says
    ``realtime_eligible=1`` receive model prices.  Audit-only rows stay visible
    with their exclusion reason, but can never masquerade as model input.
    """

    start_utc, end_utc, label = calculate_time_bounds(
        range_type, start_shamsi, end_shamsi
    )
    empty = {
        "range_label": label,
        "generated_at_utc": iso_utc(datetime.now(timezone.utc)),
        "total_events": 0,
        "model_input_events": 0,
        "audit_only_events": 0,
        "missing_main_prediction_events": 0,
        "events": [],
        "model_labels": dict(_EVENT_AUDIT_MODEL_LABELS),
    }
    if not conversation_db.is_file():
        return empty
    connection: sqlite3.Connection | None = None
    try:
        connection = sqlite3.connect(
            f"file:{conversation_db.resolve()}?mode=ro", uri=True
        )
        connection.row_factory = sqlite3.Row
        tables = {
            str(row[0])
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )
        }
        if "canonical_group_projection" not in tables:
            return empty
        offer_columns = {
            str(row[1]) for row in connection.execute("PRAGMA table_info(offers)")
        }
        trade_columns = {
            str(row[1])
            for row in connection.execute("PRAGMA table_info(confirmed_trades)")
        }
        offer_trade_form = (
            "o.trade_form" if "trade_form" in offer_columns else "'PHYSICAL'"
        )
        trade_trade_form = (
            "t.trade_form" if "trade_form" in trade_columns else "'PHYSICAL'"
        )
        rows = connection.execute(
            f"""
            SELECT lower(hex(p.event_key)) AS event_id,
                   m.source_html_file AS source_group,'OFFER' AS event_type,
                   COALESCE(
                     json_extract(m.relevance_json,'$.source_event_time_utc'),
                     m.event_time_utc
                   ) AS source_event_time_utc,
                   m.event_time_utc AS available_at_utc,
                   o.commodity,o.side,o.price,o.quantity,
                   o.settlement AS model_settlement,
                   COALESCE(
                     json_extract(m.relevance_json,'$.canonical_settlement_term'),
                     o.settlement
                   ) AS canonical_settlement,
                   COALESCE(
                     json_extract(m.relevance_json,'$.canonical_trade_form'),
                     CASE WHEN {offer_trade_form}='PAPER' THEN 'PAPER_NORMAL' ELSE {offer_trade_form} END
                   ) AS trade_form,
                   COALESCE(
                     json_extract(m.relevance_json,'$.canonical_is_conditional'),0
                   ) AS is_conditional,
                   json_extract(
                     m.relevance_json,'$.canonical_resolution_reason'
                   ) AS resolution_reason,
                   COALESCE(q.realtime_eligible,0) AS model_eligible,
                   q.exclusion_reason
            FROM canonical_group_projection p
            JOIN offers o ON o.id=p.row_id AND p.event_type='OFFER'
            JOIN messages m
              ON m.import_id=o.import_id AND m.message_id=o.message_id
            LEFT JOIN offer_market_quality q ON q.offer_id=o.id
            WHERE COALESCE(
                    json_extract(m.relevance_json,'$.source_event_time_utc'),
                    m.event_time_utc
                  ) >= ?
              AND COALESCE(
                    json_extract(m.relevance_json,'$.source_event_time_utc'),
                    m.event_time_utc
                  ) <= ?
            UNION ALL
            SELECT lower(hex(p.event_key)) AS event_id,
                   m.source_html_file AS source_group,'TRADE' AS event_type,
                   COALESCE(
                     json_extract(m.relevance_json,'$.source_event_time_utc'),
                     json_extract(t.context_json,'$.source_event_time_utc'),
                     t.event_time_utc
                   ) AS source_event_time_utc,
                   t.event_time_utc AS available_at_utc,
                   t.commodity,t.side,t.price,t.quantity,
                   t.settlement AS model_settlement,
                   COALESCE(
                     json_extract(m.relevance_json,'$.canonical_settlement_term'),
                     t.settlement
                   ) AS canonical_settlement,
                   COALESCE(
                     json_extract(m.relevance_json,'$.canonical_trade_form'),
                     CASE WHEN {trade_trade_form}='PAPER' THEN 'PAPER_NORMAL' ELSE {trade_trade_form} END
                   ) AS trade_form,
                   COALESCE(
                     json_extract(m.relevance_json,'$.canonical_is_conditional'),0
                   ) AS is_conditional,
                   json_extract(
                     m.relevance_json,'$.canonical_resolution_reason'
                   ) AS resolution_reason,
                   COALESCE(q.realtime_eligible,0) AS model_eligible,
                   q.exclusion_reason
            FROM canonical_group_projection p
            JOIN confirmed_trades t
              ON t.id=p.row_id AND p.event_type='TRADE'
            JOIN messages m
              ON m.import_id=t.import_id
             AND m.message_id=t.confirmation_message_id
            LEFT JOIN trade_market_quality q ON q.trade_id=t.id
            WHERE COALESCE(
                    json_extract(m.relevance_json,'$.source_event_time_utc'),
                    json_extract(t.context_json,'$.source_event_time_utc'),
                    t.event_time_utc
                  ) >= ?
              AND COALESCE(
                    json_extract(m.relevance_json,'$.source_event_time_utc'),
                    json_extract(t.context_json,'$.source_event_time_utc'),
                    t.event_time_utc
                  ) <= ?
            ORDER BY source_event_time_utc DESC,event_type
            """,
            (start_utc, end_utc, start_utc, end_utc),
        ).fetchall()
    except (OSError, sqlite3.Error, ValueError):
        return empty
    finally:
        if connection is not None:
            connection.close()

    calibration: sqlite3.Connection | None = None
    if rows and calibration_db.is_file():
        try:
            calibration = sqlite3.connect(
                f"file:{calibration_db.resolve()}?mode=ro", uri=True
            )
            calibration.row_factory = sqlite3.Row
            calibration.execute(
                "SELECT 1 FROM coin_estimate_predictions LIMIT 1"
            ).fetchone()
        except (OSError, sqlite3.Error):
            if calibration is not None:
                calibration.close()
            calibration = None

    def first_prediction(
        *, commodity: str, settlement: str, model_id: str, available_at: datetime
    ) -> dict[str, Any] | None:
        if calibration is None:
            return None
        try:
            row = calibration.execute(
                """
                SELECT prediction_time_utc,model_version,
                       estimated_price_toman,lower_price_toman,upper_price_toman
                FROM coin_estimate_predictions
                WHERE model_id=? AND commodity=? AND settlement=?
                  AND prediction_time_utc>=?
                ORDER BY prediction_time_utc,id LIMIT 1
                """,
                (model_id, commodity, settlement, iso_utc(available_at)),
            ).fetchone()
        except sqlite3.Error:
            return None
        if row is None:
            return None
        candidate = {
            "prediction_time_utc": str(row["prediction_time_utc"]),
            "estimated_price_toman": int(round(float(row["estimated_price_toman"]))),
            "lower_price_toman": (
                int(round(float(row["lower_price_toman"])))
                if row["lower_price_toman"] is not None
                else None
            ),
            "upper_price_toman": (
                int(round(float(row["upper_price_toman"])))
                if row["upper_price_toman"] is not None
                else None
            ),
            "model_version": str(row["model_version"] or ""),
        }
        delay = (
            parse_datetime(candidate["prediction_time_utc"]) - available_at
        ).total_seconds()
        maximum_delay = 90 if model_id == "MAIN_ONLINE" else 180
        return candidate if 0 <= delay <= maximum_delay else None

    parser_feedback = load_coin_group_parser_feedback(feedback_db)
    private_text = _load_private_group_text_by_event(
        coin_group_staging_db,
        {
            bytes.fromhex(str(row["event_id"]))
            for row in rows
            if re.fullmatch(r"[0-9a-fA-F]{32,128}", str(row["event_id"]))
        },
    )
    events: list[dict[str, Any]] = []
    missing_main = 0
    model_input_count = 0
    for row in rows:
        event_id = str(row["event_id"])
        try:
            review = parser_feedback.get(bytes.fromhex(event_id))
        except ValueError:
            review = None
        raw_text = private_text.get(bytes.fromhex(event_id), {})
        model_eligible = bool(row["model_eligible"])
        model_input_count += int(model_eligible)
        available_at = parse_datetime(str(row["available_at_utc"]))
        commodity = str(row["commodity"] or "نامشخص")
        model_settlement = str(row["model_settlement"] or "")
        canonical_settlement = str(row["canonical_settlement"] or "")
        estimates = {
            model_id: first_prediction(
                commodity=commodity,
                settlement=model_settlement,
                model_id=model_id,
                available_at=available_at,
            )
            for model_id in _EVENT_AUDIT_MODELS
        } if model_eligible else {}
        if model_eligible and estimates.get("MAIN_ONLINE") is None:
            missing_main += 1
        reason = str(row["exclusion_reason"] or "")
        if model_eligible:
            status = "MODEL_INPUT"
        elif reason == "CANONICAL_FACT_ARRIVED_TOO_LATE":
            status = "AUDIT_ONLY_LATE"
        elif reason == "CONDITIONAL_GROUP_FACT":
            status = "AUDIT_ONLY_CONDITIONAL"
        else:
            status = "PENDING_REVIEW"
        events.append(
            {
                "group_number": int(str(row["source_group"]).rsplit("_", 1)[-1]),
                "event_id": event_id,
                "event_type": str(row["event_type"]),
                "source_event_time_utc": str(row["source_event_time_utc"]),
                "available_at_utc": str(row["available_at_utc"]),
                "commodity": commodity,
                "side": str(row["side"]),
                "price_toman": int(row["price"]) * 1_000,
                "quantity": int(row["quantity"]) if row["quantity"] is not None else None,
                "settlement": canonical_settlement,
                "model_settlement": model_settlement,
                "trade_form": str(row["trade_form"] or "UNKNOWN"),
                "is_conditional": bool(row["is_conditional"]),
                "resolution_reason": (
                    str(row["resolution_reason"])
                    if row["resolution_reason"] is not None
                    else None
                ),
                "raw_offer_text": raw_text.get("raw_offer_text"),
                "raw_event_text": raw_text.get("raw_event_text"),
                "status": status,
                "exclusion_reason": reason or None,
                "estimates": estimates,
                "parser_feedback": (
                    {
                        "ambiguous_fields": sorted(review.ambiguous_fields),
                        "event_confirmed": review.event_confirmed,
                        "review_revision": review.review_revision,
                        "reviewed_at_utc": review.reviewed_at_utc,
                        "applied": review.applied_revision >= review.review_revision,
                        "applied_at_utc": review.applied_at_utc,
                        "commodity_code": review.commodity_code,
                        "side": review.side,
                        "price_toman": review.price_project_thousand_toman * 1_000,
                        "quantity": review.quantity,
                        "settlement_term": review.settlement_term,
                        "trade_form": review.trade_form,
                        "is_conditional": review.is_conditional,
                    }
                    if review is not None
                    else None
                ),
            }
        )
    if calibration is not None:
        calibration.close()
    return {
        **empty,
        "total_events": len(events),
        "model_input_events": model_input_count,
        "audit_only_events": len(events) - model_input_count,
        "missing_main_prediction_events": missing_main,
        "events": events,
    }


def _canonical_event_for_feedback(
    conversation_db: Path,
    event_id: str,
) -> dict[str, Any] | None:
    try:
        event_key = bytes.fromhex(str(event_id or "").strip())
    except ValueError:
        return None
    if not 16 <= len(event_key) <= 64 or not conversation_db.is_file():
        return None
    connection = sqlite3.connect(
        f"file:{conversation_db.resolve()}?mode=ro", uri=True
    )
    connection.row_factory = sqlite3.Row
    try:
        offer_columns = {
            str(item[1]) for item in connection.execute("PRAGMA table_info(offers)")
        }
        trade_columns = {
            str(item[1])
            for item in connection.execute("PRAGMA table_info(confirmed_trades)")
        }
        offer_trade_form = (
            "o.trade_form" if "trade_form" in offer_columns else "'PHYSICAL'"
        )
        trade_trade_form = (
            "t.trade_form" if "trade_form" in trade_columns else "'PHYSICAL'"
        )
        row = connection.execute(
            f"""
            SELECT p.event_key,p.event_type,m.source_html_file,
                   COALESCE(
                     json_extract(m.relevance_json,'$.source_event_time_utc'),
                     m.event_time_utc
                   ) AS source_event_time_utc,
                   CASE WHEN p.event_type='OFFER' THEN o.commodity ELSE t.commodity END AS commodity,
                   CASE WHEN p.event_type='OFFER' THEN o.side ELSE t.side END AS side,
                   CASE WHEN p.event_type='OFFER' THEN o.price ELSE t.price END AS price,
                   CASE WHEN p.event_type='OFFER' THEN o.quantity ELSE t.quantity END AS quantity,
                   COALESCE(
                     json_extract(m.relevance_json,'$.canonical_settlement_term'),
                     CASE WHEN p.event_type='OFFER' THEN o.settlement ELSE t.settlement END
                   ) AS settlement,
                   COALESCE(
                     json_extract(m.relevance_json,'$.canonical_trade_form'),
                     CASE
                       WHEN p.event_type='OFFER' AND {offer_trade_form}='PAPER' THEN 'PAPER_NORMAL'
                       WHEN p.event_type='TRADE' AND {trade_trade_form}='PAPER' THEN 'PAPER_NORMAL'
                       WHEN p.event_type='OFFER' THEN {offer_trade_form}
                       ELSE {trade_trade_form}
                     END
                   ) AS trade_form,
                   COALESCE(
                     json_extract(m.relevance_json,'$.canonical_is_conditional'),0
                   ) AS is_conditional
            FROM canonical_group_projection p
            LEFT JOIN offers o ON p.event_type='OFFER' AND o.id=p.row_id
            LEFT JOIN confirmed_trades t ON p.event_type='TRADE' AND t.id=p.row_id
            JOIN messages m ON m.import_id=COALESCE(o.import_id,t.import_id)
             AND m.message_id=COALESCE(o.message_id,t.confirmation_message_id)
            WHERE p.event_key=?
            """,
            (event_key,),
        ).fetchone()
        if row is None:
            return None
        source_group = str(row["source_html_file"] or "")
        try:
            group_number = int(source_group.rsplit("_", 1)[-1])
        except ValueError:
            return None
        return {
            "event_key": bytes(row["event_key"]),
            "event_type": str(row["event_type"]),
            "group_number": group_number,
            "source_event_time_utc": str(row["source_event_time_utc"]),
            "commodity": str(row["commodity"] or "نامشخص"),
            "side": str(row["side"] or ""),
            "price": int(row["price"]),
            "quantity": int(row["quantity"] or 1),
            "settlement": str(row["settlement"] or ""),
            "trade_form": str(row["trade_form"] or ""),
            "is_conditional": bool(row["is_conditional"]),
        }
    except (OSError, sqlite3.Error, TypeError, ValueError):
        return None
    finally:
        connection.close()


def submit_coin_group_parser_feedback(
    conversation_db: Path,
    feedback_db: Path,
    payload: dict[str, Any],
    *,
    reviewer: str,
    calibration_corpus_db: Path | None = None,
) -> dict[str, Any]:
    """Validate a complete operator correction against the canonical event."""

    event = _canonical_event_for_feedback(
        conversation_db, str(payload.get("event_id") or "")
    )
    if event is None:
        raise CoinGroupFeedbackError("parser_feedback_event_not_found")
    fields = payload.get("ambiguous_fields")
    if not isinstance(fields, list):
        raise CoinGroupFeedbackError("parser_feedback_ambiguous_fields_invalid")
    normalized_fields = [str(item).strip() for item in fields]
    if not set(normalized_fields).issubset(COIN_GROUP_AMBIGUOUS_FIELDS):
        raise CoinGroupFeedbackError("parser_feedback_ambiguous_fields_invalid")
    event_confirmed = payload.get("event_confirmed")
    is_conditional = payload.get("is_conditional")
    if not isinstance(event_confirmed, bool) or not isinstance(is_conditional, bool):
        raise CoinGroupFeedbackError("parser_feedback_boolean_field_invalid")
    try:
        full_toman_price = int(payload.get("price_toman"))
        quantity = int(payload.get("quantity"))
    except (TypeError, ValueError) as exc:
        raise CoinGroupFeedbackError("parser_feedback_numeric_field_invalid") from exc
    if full_toman_price <= 0 or full_toman_price % 1_000:
        raise CoinGroupFeedbackError("parser_feedback_full_toman_price_invalid")
    review = record_coin_group_parser_feedback(
        feedback_db,
        event_key=event["event_key"],
        event_type=event["event_type"],
        group_number=event["group_number"],
        source_event_time_utc=event["source_event_time_utc"],
        ambiguous_fields=normalized_fields,
        event_confirmed=event_confirmed,
        commodity_code=str(payload.get("commodity_code") or ""),
        side=str(payload.get("side") or ""),
        price_project_thousand_toman=full_toman_price // 1_000,
        quantity=quantity,
        settlement_term=str(payload.get("settlement_term") or ""),
        trade_form=str(payload.get("trade_form") or ""),
        is_conditional=is_conditional,
        reviewer=reviewer,
    )
    if calibration_corpus_db is not None:
        calibration_corpus_db.parent.mkdir(parents=True, exist_ok=True)
        corpus = sqlite3.connect(calibration_corpus_db)
        corpus.row_factory = sqlite3.Row
        try:
            corpus.execute("PRAGMA busy_timeout=5000")
            corpus.execute("PRAGMA journal_mode=WAL")
            corpus.execute("PRAGMA synchronous=FULL")
            append_coin_group_feedback_revisions(
                corpus,
                (review,),
                parser_version_before=(
                    COIN_GROUP_PARSER_VERSION
                    if review.event_type == "OFFER"
                    else COIN_GROUP_TRADE_LINKER_VERSION
                ),
                appended_at_utc=review.reviewed_at_utc,
            )
            corpus.commit()
        except BaseException:
            corpus.rollback()
            raise
        finally:
            corpus.close()
    return {
        "status": "RECORDED_PENDING_PIPELINE",
        "event_id": review.event_key.hex(),
        "review_revision": review.review_revision,
        "ambiguous_fields": sorted(review.ambiguous_fields),
        "reviewed_at_utc": review.reviewed_at_utc,
        "expected_apply_seconds": 45,
    }


_EVENT_AUDIT_STATUS_FA = {
    "MODEL_INPUT": "ورودی واقعی مدل",
    "AUDIT_ONLY_LATE": "دیررس؛ فقط گزارش",
    "AUDIT_ONLY_CONDITIONAL": "شرطی؛ فقط گزارش",
    "PENDING_REVIEW": "نیازمند بررسی",
}


def _render_event_estimate_cell(prediction: object) -> str:
    if not isinstance(prediction, dict):
        return "<span class='event-no-estimate'>—</span>"
    estimated = fa_number(prediction.get("estimated_price_toman"))
    lower = prediction.get("lower_price_toman")
    upper = prediction.get("upper_price_toman")
    interval = (
        f"<small>بازه {fa_number(lower)} تا {fa_number(upper)}</small>"
        if lower is not None and upper is not None
        else "<small>بازه ثبت نشده</small>"
    )
    cycle_time = fa_datetime(prediction.get("prediction_time_utc"))
    return (
        f"<strong>{estimated} تومان</strong>{interval}"
        f"<time>چرخهٔ مدل: {cycle_time}</time>"
    )


def _render_private_event_text(event: dict[str, Any]) -> str:
    raw_offer = event.get("raw_offer_text")
    if not isinstance(raw_offer, str) or not raw_offer.strip():
        return (
            "<span class='raw-text-unavailable'>متن خام در staging سه‌روزه "
            "موجود نیست.</span>"
        )
    result = (
        "<div class='raw-event-text'><strong>آفر خام کاربر</strong>"
        f"<pre>{html.escape(raw_offer)}</pre>"
    )
    raw_event = event.get("raw_event_text")
    if (
        event.get("event_type") == "TRADE"
        and isinstance(raw_event, str)
        and raw_event.strip()
        and raw_event != raw_offer
    ):
        result += (
            "<strong>پیام خام تأیید معامله</strong>"
            f"<pre>{html.escape(raw_event)}</pre>"
        )
    return result + "</div>"


def render_model_event_audit(audit: dict[str, Any]) -> str:
    """Render canonical detections with ephemeral authenticated review text."""

    model_labels = audit.get("model_labels")
    model_labels = model_labels if isinstance(model_labels, dict) else {}
    events = audit.get("events")
    events = events if isinstance(events, list) else []
    rows: list[str] = []
    for event in events:
        if not isinstance(event, dict):
            continue
        status = str(event.get("status") or "PENDING_REVIEW")
        status_text = _EVENT_AUDIT_STATUS_FA.get(status, status)
        reason = html.escape(str(event.get("exclusion_reason") or ""), quote=True)
        estimates = event.get("estimates")
        estimates = estimates if isinstance(estimates, dict) else {}
        existing_feedback = event.get("parser_feedback")
        existing_feedback = (
            existing_feedback if isinstance(existing_feedback, dict) else None
        )
        reviewed_values = existing_feedback or {}
        commodity_code = str(
            reviewed_values.get("commodity_code")
            or _FEEDBACK_LABEL_TO_COMMODITY.get(
                str(event.get("commodity") or ""), ""
            )
        )
        review_payload = html.escape(
            json.dumps(
                {
                    "event_id": event.get("event_id"),
                    "event_type": event.get("event_type"),
                    "commodity_code": commodity_code,
                    "side": reviewed_values.get("side") or event.get("side"),
                    "price_toman": reviewed_values.get("price_toman")
                    or event.get("price_toman"),
                    "quantity": reviewed_values.get("quantity")
                    or event.get("quantity") or 1,
                    "settlement_term": reviewed_values.get("settlement_term")
                    or event.get("settlement"),
                    "trade_form": reviewed_values.get("trade_form")
                    or event.get("trade_form"),
                    "is_conditional": bool(
                        reviewed_values.get(
                            "is_conditional", event.get("is_conditional")
                        )
                    ),
                    "event_confirmed": reviewed_values.get(
                        "event_confirmed", True
                    ),
                    "feedback": existing_feedback,
                },
                ensure_ascii=False,
                separators=(",", ":"),
            ),
            quote=True,
        )
        if existing_feedback is not None:
            review_state = (
                "اعمال‌شده در parser"
                if existing_feedback.get("applied")
                else "ثبت‌شده؛ منتظر چرخهٔ parser"
            )
            review_summary = (
                f"<small class='feedback-state'>{review_state} · بازبینی "
                f"{fa_number(existing_feedback.get('review_revision'))}</small>"
            )
            review_label = "اصلاح بازخورد"
        else:
            review_summary = ""
            review_label = "بازبینی parser"
        model_cells = "".join(
            f"<td class='estimate-cell'>{_render_event_estimate_cell(estimates.get(model_id))}</td>"
            for model_id in _EVENT_AUDIT_MODELS
        )
        event_type = "آفر" if event.get("event_type") == "OFFER" else "معامله"
        side = "خرید" if event.get("side") == "BUY" else "فروش"
        settlement = _FEEDBACK_SETTLEMENT_LABELS.get(
            str(event.get("settlement")), "نامشخص"
        )
        rows.append(
            "<tr>"
            f"<td class='event-status-cell'><span class='event-status {status.lower()}' title='{reason}'>{status_text}</span>"
            f"{review_summary}<button type='button' class='parser-feedback-btn' data-review='{review_payload}' "
            f"onclick='openParserFeedback(this)'>{review_label}</button></td>"
            f"<td class='raw-text-cell'>{_render_private_event_text(event)}</td>"
            f"<td>گروه {fa_number(event.get('group_number'))}</td>"
            f"<td><strong>{event_type}</strong></td>"
            f"<td><time>{fa_datetime(event.get('source_event_time_utc'))}</time></td>"
            f"<td><time>{fa_datetime(event.get('available_at_utc'))}</time></td>"
            f"<td>{html.escape(str(event.get('commodity') or 'نامشخص'))}</td>"
            f"<td>{side} · {settlement}</td>"
            f"<td class='numeric'><strong>{fa_number(event.get('price_toman'))}</strong> تومان"
            f"<small>{fa_number(event.get('quantity')) if event.get('quantity') is not None else '—'} عدد</small></td>"
            f"{model_cells}"
            "</tr>"
        )

    if not rows:
        rows.append(
            "<tr><td colspan='13' class='missing'>در این بازه هیچ رویداد canonical "
            "تشخیص‌داده‌شده‌ای ثبت نشده است.</td></tr>"
        )
    model_headers = "".join(
        f"<th>{html.escape(str(model_labels.get(model_id) or model_id))}</th>"
        for model_id in _EVENT_AUDIT_MODELS
    )
    return f"""
    <section id='parser-review-ledger' class='event-audit-section'>
      <div class='section-head'>
        <div>
          <h2>بازبینی parser و دفتر کامل رویدادهای مدل</h2>
          <p>هر ردیف یک آفر یا معاملهٔ canonical است. فقط ردیف سبز واقعاً وارد مدل شده؛
          قیمت‌ها از دفتر ثبت پیش‌بینی همان چرخه خوانده شده‌اند و بازبرآورد امروزی نیستند.
          دکمهٔ بازبینی کنار وضعیت هر ردیف، فیلدهای مبهم یا اشتباه را برای کالیبراسیون parser ثبت می‌کند.
          متن خام فقط از staging خصوصی سه‌روزه خوانده می‌شود و در بازخورد یا مدل کپی نمی‌شود.</p>
        </div>
        <span class='badge'>آخرین خواندن: {fa_datetime(audit.get('generated_at_utc'))}</span>
      </div>
      <div class='event-audit-summary'>
        <span>کل رویدادها <strong>{fa_number(audit.get('total_events', 0))}</strong></span>
        <span>ورودی واقعی مدل <strong>{fa_number(audit.get('model_input_events', 0))}</strong></span>
        <span>فقط گزارش/بررسی <strong>{fa_number(audit.get('audit_only_events', 0))}</strong></span>
        <span class='{'warning' if audit.get('missing_main_prediction_events') else ''}'>بدون قیمت ثبت‌شدهٔ مدل اصلی <strong>{fa_number(audit.get('missing_main_prediction_events', 0))}</strong></span>
      </div>
      <div class='table-wrap event-audit-wrap'>
        <table class='event-audit-table'>
          <thead><tr>
            <th>وضعیت / بازبینی parser</th><th>آفر خام کاربر</th><th>گروه</th><th>رویداد</th><th>زمان پیام</th>
            <th>زمان دسترس‌پذیری برای مدل</th><th>کالا</th><th>سمت / تسویه</th>
            <th>فی واقعی رویداد / تعداد</th>{model_headers}
          </tr></thead>
          <tbody>{''.join(rows)}</tbody>
        </table>
      </div>
      <div id='parser-feedback-modal' class='modal-overlay' onclick='closeParserFeedback(event)'>
        <form id='parser-feedback-form' class='modal-card feedback-modal-card' onclick='event.stopPropagation()'>
          <div class='modal-header'>
            <div><h2>بازبینی فیلدهای مبهم parser</h2>
            <small id='parser-feedback-context'>—</small></div>
            <button type='button' class='modal-close-btn' onclick='closeParserFeedback()'>&times;</button>
          </div>
          <div class='modal-body'>
            <input type='hidden' id='feedback-event-id'>
            <p class='feedback-help'>حداقل یک فیلد مبهم را انتخاب کنید و سپس مقدار صحیح کامل رویداد را ثبت کنید. تصحیح همان رویداد در چرخهٔ بعدی اعمال و برای کالیبراسیون موارد بعدی استفاده می‌شود.</p>
            <fieldset class='feedback-fields'><legend>کدام فیلدها مبهم یا اشتباه بوده‌اند؟</legend>
              <label><input type='checkbox' name='ambiguous_field' value='event_validity'> اصل آفر/معامله بودن</label>
              <label><input type='checkbox' name='ambiguous_field' value='commodity'> کالا</label>
              <label><input type='checkbox' name='ambiguous_field' value='side'> خرید/فروش</label>
              <label><input type='checkbox' name='ambiguous_field' value='price'> فی</label>
              <label><input type='checkbox' name='ambiguous_field' value='quantity'> تعداد</label>
              <label><input type='checkbox' name='ambiguous_field' value='settlement'> نقدی/فردایی</label>
              <label><input type='checkbox' name='ambiguous_field' value='trade_form'> نوع فیزیکی/کاغذی</label>
              <label><input type='checkbox' name='ambiguous_field' value='conditional'> شرطی بودن</label>
            </fieldset>
            <div class='feedback-grid'>
              <label class='feedback-toggle'><input id='feedback-event-confirmed' type='checkbox' checked> این رویداد واقعاً آفر/معامله است</label>
              <label>کالا<select id='feedback-commodity' required>
                <option value=''>انتخاب کنید</option>
                {''.join(f"<option value='{code}'>{label}</option>" for code, label in _FEEDBACK_COMMODITY_LABELS.items())}
              </select></label>
              <label>سمت<select id='feedback-side' required><option value='BUY'>خرید</option><option value='SELL'>فروش</option></select></label>
              <label>فی کامل (تومان)<input id='feedback-price' type='number' min='1000' step='1000' required></label>
              <label>تعداد<input id='feedback-quantity' type='number' min='1' max='100' required></label>
              <label>تسویه<select id='feedback-settlement' required><option value='CASH'>نقدی</option><option value='TODAY'>امروزی کاغذی</option><option value='TOMORROW'>فردایی</option></select></label>
              <label>نوع بازار<select id='feedback-trade-form' required><option value='PHYSICAL'>فیزیکی</option><option value='PAPER_NORMAL'>کاغذی عادی</option><option value='PAPER_REVERSE'>کاغذی معکوس</option><option value='PAPER_SWIM'>کاغذی شنا</option></select></label>
              <label class='feedback-toggle'><input id='feedback-conditional' type='checkbox'> آفر/معامله شرطی است</label>
            </div>
            <p id='parser-feedback-result' class='feedback-result' aria-live='polite'></p>
          </div>
          <div class='feedback-actions'><button type='button' class='nav-btn secondary' onclick='closeParserFeedback()'>انصراف</button><button id='parser-feedback-submit' type='submit' class='nav-btn'>ثبت و کالیبره‌کردن parser</button></div>
        </form>
      </div>
    </section>
    """


def query_user_details(
    conversation_db: Path,
    username: str,
    group: int,
    kind: str,
    *,
    range_type: str = "today",
    start_shamsi: str | None = None,
    end_shamsi: str | None = None,
) -> dict[str, Any]:
    db_path = find_analytics_db(conversation_db)
    start_utc, end_utc, label = calculate_time_bounds(range_type, start_shamsi, end_shamsi)

    empty_res = {
        "username": username,
        "group": group,
        "kind": kind,
        "range_label": label,
        "total_items": 0,
        "total_qty": 0,
        "items": [],
    }

    if not db_path or not db_path.exists():
        return empty_res

    try:
        conn = sqlite3.connect(f"file:{db_path.resolve()}?mode=ro", uri=True)
        conn.row_factory = sqlite3.Row
        tables = [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()]

        items = []
        total_qty = 0

        if kind in ("offer", "offer_qty"):
            if "offer_training_examples" not in tables:
                conn.close()
                return empty_res
            rows = conn.execute(
                """
                SELECT occurred_at_utc, commodity, side, price, quantity, settlement, offer_text
                FROM offer_training_examples
                WHERE group_number = ? AND offerer_name = ? AND occurred_at_utc >= ? AND occurred_at_utc <= ?
                ORDER BY occurred_at_utc DESC
                """,
                (group, username, start_utc, end_utc),
            ).fetchall()
            for r in rows:
                d = dict(r)
                q = d.get("quantity") or 1
                total_qty += q
                items.append({
                    "time": fa_datetime(d.get("occurred_at_utc")),
                    "commodity": html.escape(str(d.get("commodity") or "—")),
                    "side": "خرید" if d.get("side") == "BUY" else "فروش",
                    "price": fa_number(d.get("price")),
                    "quantity": fa_number(q),
                    "settlement": SETTLEMENT_FA.get(str(d.get("settlement")), "—"),
                    "text": html.escape(str(d.get("offer_text") or "")),
                })
        else:
            if "confirmed_trade_training_examples" not in tables:
                conn.close()
                return empty_res
            rows = conn.execute(
                """
                SELECT occurred_at_utc, offerer_name, counterparty_name, commodity, side, price, quantity, settlement
                FROM confirmed_trade_training_examples
                WHERE group_number = ? AND (offerer_name = ? OR counterparty_name = ?) AND occurred_at_utc >= ? AND occurred_at_utc <= ?
                ORDER BY occurred_at_utc DESC
                """,
                (group, username, username, start_utc, end_utc),
            ).fetchall()
            for r in rows:
                d = dict(r)
                q = d.get("quantity") or 1
                total_qty += q
                is_offerer = d.get("offerer_name") == username
                counterparty = d.get("counterparty_name") if is_offerer else d.get("offerer_name")
                role = "آفر دهنده" if is_offerer else "پاسخ‌دهنده"
                items.append({
                    "time": fa_datetime(d.get("occurred_at_utc")),
                    "role": role,
                    "counterparty": html.escape(str(counterparty or "—")),
                    "commodity": html.escape(str(d.get("commodity") or "—")),
                    "side": "خرید" if d.get("side") == "BUY" else "فروش",
                    "price": fa_number(d.get("price")),
                    "quantity": fa_number(q),
                    "settlement": SETTLEMENT_FA.get(str(d.get("settlement")), "—"),
                })

        conn.close()
        return {
            "username": username,
            "group": group,
            "kind": kind,
            "range_label": label,
            "total_items": len(items),
            "total_qty": total_qty,
            "items": items,
        }
    except Exception:
        return empty_res


def render_user_details_pdf_page(
    conversation_db: Path,
    username: str,
    group: int,
    kind: str,
    *,
    range_type: str = "today",
    start_shamsi: str | None = None,
    end_shamsi: str | None = None,
) -> bytes:
    data = query_user_details(
        conversation_db,
        username,
        group,
        kind,
        range_type=range_type,
        start_shamsi=start_shamsi,
        end_shamsi=end_shamsi,
    )

    is_trade = kind in ("trade", "trade_qty")
    kind_title = "معاملات تاییدشده" if is_trade else "آفرهای ثبت‌شده"
    now_fa = fa_datetime(time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()))

    rows_html = []
    if not data["items"]:
        rows_html.append("<tr><td colspan='8' style='text-align:center;padding:20px;color:#888'>هیچ داده‌ای در این بازه زمانی یافت نشد.</td></tr>")
    elif is_trade:
        for idx, item in enumerate(data["items"], 1):
            side_color = "#059669" if item["side"] == "خرید" else "#dc2626"
            rows_html.append(
                f"<tr>"
                f"<td style='text-align:center'>{fa_number(idx)}</td>"
                f"<td>{item['time']}</td>"
                f"<td><strong>{item['role']}</strong></td>"
                f"<td><strong style='color:#b45309'>{item['counterparty']}</strong></td>"
                f"<td>{item['commodity']}</td>"
                f"<td style='color:{side_color};font-weight:bold;text-align:center'>{item['side']}</td>"
                f"<td dir='ltr' style='text-align:left;font-weight:bold'>{item['price']}</td>"
                f"<td dir='ltr' style='text-align:left'>{item['quantity']}</td>"
                f"</tr>"
            )
    else:
        for idx, item in enumerate(data["items"], 1):
            side_color = "#059669" if item["side"] == "خرید" else "#dc2626"
            rows_html.append(
                f"<tr>"
                f"<td style='text-align:center'>{fa_number(idx)}</td>"
                f"<td>{item['time']}</td>"
                f"<td>{item['commodity']}</td>"
                f"<td style='color:{side_color};font-weight:bold;text-align:center'>{item['side']}</td>"
                f"<td dir='ltr' style='text-align:left;font-weight:bold'>{item['price']}</td>"
                f"<td dir='ltr' style='text-align:left'>{item['quantity']}</td>"
                f"<td>{item['settlement']}</td>"
                f"<td style='word-break:break-word'>{item['text']}</td>"
                f"</tr>"
            )

    if is_trade:
        colgroup_html = """
          <colgroup>
            <col style="width:5%">
            <col style="width:20%">
            <col style="width:13%">
            <col style="width:24%">
            <col style="width:13%">
            <col style="width:7%">
            <col style="width:11%">
            <col style="width:7%">
          </colgroup>
        """
        table_headers = """
          <tr>
            <th style="text-align:center">#</th>
            <th>زمان ثبت</th>
            <th>نقش کاربر</th>
            <th>طرف مقابل معامله</th>
            <th>کالا</th>
            <th style="text-align:center">سمت</th>
            <th style="text-align:left">قیمت (تومان)</th>
            <th style="text-align:left">تعداد</th>
          </tr>
        """
    else:
        colgroup_html = """
          <colgroup>
            <col style="width:5%">
            <col style="width:20%">
            <col style="width:12%">
            <col style="width:7%">
            <col style="width:12%">
            <col style="width:7%">
            <col style="width:10%">
            <col style="width:27%">
          </colgroup>
        """
        table_headers = """
          <tr>
            <th style="text-align:center">#</th>
            <th>زمان ثبت</th>
            <th>کالا</th>
            <th style="text-align:center">سمت</th>
            <th style="text-align:left">قیمت (تومان)</th>
            <th style="text-align:left">تعداد</th>
            <th>تسویه</th>
            <th>متن آفر</th>
          </tr>
        """

    doc = f"""<!doctype html>
<html lang="fa" dir="rtl">
<head>
<meta charset="utf-8">
<title>گزارش {kind_title} — {html.escape(username)}</title>
<style>
@import url('https://cdn.jsdelivr.net/gh/rastikerdar/vazirmatn@v33.003/Vazirmatn-font-face.css');
@page {{
  size: A4 portrait;
  margin: 8mm 10mm;
}}
body {{
  font-family: Vazirmatn, system-ui, -apple-system, sans-serif;
  color: #0f172a;
  background: #ffffff;
  margin: 0;
  padding: 16px;
  line-height: 1.4;
  -webkit-print-color-adjust: exact;
  print-color-adjust: exact;
}}
.header {{
  display: flex;
  justify-content: space-between;
  align-items: center;
  border-bottom: 2px solid #f59e0b;
  padding-bottom: 10px;
  margin-bottom: 16px;
}}
.header h1 {{
  margin: 0 0 4px;
  font-size: 19px;
  color: #0f172a;
  font-weight: 800;
}}
.header p {{
  margin: 0;
  font-size: 12.5px;
  color: #475569;
}}
.meta-grid {{
  display: grid;
  grid-template-columns: repeat(4, 1fr);
  gap: 10px;
  margin-bottom: 16px;
  background: #f8fafc;
  border: 1px solid #cbd5e1;
  border-radius: 8px;
  padding: 10px 14px;
  font-size: 12px;
}}
.meta-item strong {{
  color: #0f172a;
  display: block;
  font-size: 13.5px;
  margin-top: 2px;
}}
table {{
  width: 100%;
  border-collapse: collapse;
  table-layout: fixed;
  font-size: 11.5px;
  margin-top: 8px;
}}
th, td {{
  padding: 7px 8px;
  border: 1px solid #cbd5e1;
  text-align: right;
  vertical-align: middle;
  word-wrap: break-word;
  overflow-wrap: break-word;
}}
th {{
  background: #0f172a !important;
  color: #ffffff !important;
  font-weight: 700;
  font-size: 11.5px;
  -webkit-print-color-adjust: exact;
  print-color-adjust: exact;
}}
tr:nth-child(even) td {{
  background: #f8fafc;
}}
.footer {{
  margin-top: 24px;
  border-top: 1px solid #cbd5e1;
  padding-top: 10px;
  text-align: center;
  font-size: 11px;
  color: #64748b;
}}
@media print {{
  .no-print {{ display: none !important; }}
  body {{ padding: 0; margin: 0; }}
  @page {{ margin: 8mm 10mm; }}
}}
</style>
</head>
<body>
<div class="no-print" style="margin-bottom:16px;text-align:left">
  <button onclick="window.print()" style="background:#f59e0b;color:#0f172a;border:none;padding:9px 20px;font-family:inherit;font-weight:bold;font-size:13.5px;border-radius:8px;cursor:pointer;box-shadow:0 4px 12px rgba(245,158,11,0.3)">🖨️ چاپ / ذخیره مستقیم به عنوان PDF</button>
</div>

<div class="header">
  <div>
    <h1>گزارش آمار و فعالیت کاربر: {html.escape(username)}</h1>
    <p>نوع گزارش: {kind_title} — گروه معاملاتی {fa_number(group)}</p>
  </div>
  <div style="text-align:left;font-size:11.5px;color:#475569">
    <div>سامانه تحلیل و برآورد بازار سکه</div>
    <div>تاریخ تنظیم: {now_fa}</div>
  </div>
</div>

<div class="meta-grid">
  <div class="meta-item">نام کاربر: <strong>{html.escape(username)}</strong></div>
  <div class="meta-item">گروه معاملاتی: <strong>گروه {fa_number(group)}</strong></div>
  <div class="meta-item">بازه زمانی: <strong>{data['range_label']}</strong></div>
  <div class="meta-item">تعداد / حجم کل: <strong>{fa_number(data['total_items'])} رویداد ({fa_number(data['total_qty'])} کالا)</strong></div>
</div>

<table>
  {colgroup_html}
  <thead>{table_headers}</thead>
  <tbody>{''.join(rows_html)}</tbody>
</table>

<div class="footer">
  این گزارش از سامانه هوشمند قیمت‌گذاری و تحلیل بازار سکه استخراج شده است.
</div>

<script>
window.onload = function() {{
  setTimeout(function() {{
    window.print();
  }}, 400);
}};
</script>
</body>
</html>"""
    return doc.encode("utf-8")


def render_analytics_leaderboard_table(
    title: str,
    subtitle: str,
    items: list[dict[str, Any]],
    val_key: str,
    val_unit: str,
    group: int = 1,
    kind: str = "offer",
) -> str:
    rows = []
    if not items:
        rows.append(f"<tr><td colspan='3' class='missing'>{NO_DATA_TOKEN}</td></tr>")
    else:
        for idx, item in enumerate(items, 1):
            raw_name = str(item.get("username") or item.get("offerer_name") or "—")
            escaped_name = html.escape(raw_name, quote=True)
            val = fa_number(item.get(val_key, 0))
            rows.append(
                f"<tr>"
                f"<td class='rank-col'>#{fa_number(idx)}</td>"
                f"<td><a class='user-link' href='javascript:void(0)' data-username='{escaped_name}' data-group='{group}' data-kind='{kind}' onclick='openUserModal(this.getAttribute(\"data-username\"), this.getAttribute(\"data-group\"), this.getAttribute(\"data-kind\"))'><strong>{escaped_name}</strong></a></td>"
                f"<td class='value-col'><strong>{val}</strong> <small>{val_unit}</small></td>"
                f"</tr>"
            )
    return f"""
    <div class='leaderboard-card'>
      <div class='card-header'>
        <h3>{title}</h3>
        <small>{subtitle}</small>
      </div>
      <div class='table-wrap'>
        <table>
          <thead>
            <tr><th style='width:50px'>رتبه</th><th>نام کاربر</th><th style='text-align:left'>تعداد / مقدار</th></tr>
          </thead>
          <tbody>{''.join(rows)}</tbody>
        </table>
      </div>
    </div>
    """


INPUT_STATUS_FA = {
    "OBSERVED": "مشاهده‌شده",
    "ESTIMATED": "برآورد فعال",
    "EXCLUDED": "داده موجود؛ خارج از قرارداد",
    "NO_DATA": "بدون دادهٔ معتبر",
}

INPUT_FORM_FA = {
    "PHYSICAL": "فیزیکی",
    "PAPER": "کاغذی",
    "PHYSICAL_BRIDGED_BY_PAPER": "فیزیکی با پل تغییرات کاغذی",
}

INPUT_SETTLEMENT_FA = {
    "TODAY": "امروز",
    "TOMORROW": "فردا",
    "UNKNOWN": "نامشخص",
}


def _settlement_inputs(
    settlements: dict[str, dict[str, Any]], settlement: str
) -> dict[str, dict[str, Any]]:
    payload = settlements.get(settlement)
    payload = payload if isinstance(payload, dict) else {}
    inputs = payload.get("inputs")
    return inputs if isinstance(inputs, dict) else {}


def _input_active_value(payload: dict[str, Any]) -> float | None:
    """Mirror the estimator's exact point-then-mean selection contract."""

    if str(payload.get("status") or "").upper() not in {"OBSERVED", "ESTIMATED"}:
        return None
    return live_point_value(payload)


def _input_value_text(key: str, value: object) -> str:
    if value is None:
        return NO_DATA_TOKEN
    rendered = fa_number(value, decimals=2 if key == "xauusd" else 0)
    return f"{rendered} {'دلار' if key == 'xauusd' else 'تومان'}"


def _input_time(payload: dict[str, Any]) -> str | None:
    if payload.get("point_price") is not None:
        return str(
            payload.get("latest_event_utc")
            or payload.get("last_event_utc")
            or ""
        ) or None
    selected = str(
        payload.get("anchor_event_utc")
        or payload.get("latest_event_utc")
        or payload.get("last_event_utc")
        or ""
    ) or None
    if selected:
        return selected
    excluded = payload.get("excluded_observations")
    excluded = excluded if isinstance(excluded, list) else []
    excluded_times = [
        str(item.get("latest_event_utc"))
        for item in excluded
        if isinstance(item, dict) and item.get("latest_event_utc")
    ]
    return max(excluded_times) if excluded_times else None


def _fa_age(seconds: object) -> str | None:
    try:
        value = max(0, int(float(seconds)))
    except (TypeError, ValueError):
        return None
    if value < 120:
        return f"{fa_number(value)} ثانیه"
    if value < 7_200:
        return f"{fa_number(value // 60)} دقیقه"
    if value < 172_800:
        return f"{fa_number(value // 3_600)} ساعت"
    return f"{fa_number(value // 86_400)} روز"


def _input_source_text(key: str, payload: dict[str, Any]) -> str:
    parts: list[str] = []
    if key == "xauusd" and payload.get("is_proxy") is True:
        parts.append("پراکسی تأییدشدهٔ PAXG؛ اونس مستقیم در دسترس نیست")
    elif key == "usdt":
        parts.append("بازار عمومی USDT/IRT")
    elif key == "generic_coin":
        parts.append("نرخ عمومی سکه؛ مستقل از گروه‌های معاملاتی")
        excluded = payload.get("excluded_observations")
        excluded = excluded if isinstance(excluded, list) else []
        if excluded:
            labels = "، ".join(
                str(item.get("market_label") or "سکه")
                for item in excluded
                if isinstance(item, dict)
            )
            parts.append(
                f"{labels} تازه است، اما تسویهٔ صریح ندارد و وارد مدل نشده"
            )
    elif payload.get("price_source"):
        parts.append(str(payload["price_source"]))
    if payload.get("selected_market_label"):
        parts.append(str(payload["selected_market_label"]))
    if payload.get("selected_settlement_term"):
        settlement = str(payload["selected_settlement_term"])
        parts.append(INPUT_SETTLEMENT_FA.get(settlement, settlement))
    if payload.get("selected_trade_form"):
        trade_form = str(payload["selected_trade_form"])
        parts.append(INPUT_FORM_FA.get(trade_form, trade_form))
    if payload.get("market_movement_driver"):
        parts.append(f"محرک: {payload['market_movement_driver']}")
    if not parts and str(payload.get("status") or "").upper() == "NO_DATA":
        parts.append("هیچ مسیر مجازِ هم‌تسویه و هم‌فرم انتخاب نشده است")
    return " · ".join(parts) or "—"


def render_input_cards(settlements: dict[str, dict[str, Any]]) -> str:
    labels = {
        "private_gold_paper": "کانال خصوصی آب‌شده · کاغذی معمول",
        "melted_gold": "طلا آب‌شده",
        "generic_coin": "سکه عمومی (غیرگروهی)",
        "xauusd": "اونس جهانی",
        "usd": "دلار هرات",
        "usdt": "تتر / تومان",
    }
    icons = {
        "private_gold_paper": "◆",
        "melted_gold": "◆",
        "generic_coin": "●",
        "xauusd": "◎",
        "usd": "$",
        "usdt": "₮",
    }
    cards = []
    for key, label in labels.items():
        if key == "private_gold_paper" and not any(
            key in _settlement_inputs(settlements, term)
            for term in ("CASH", "TOMORROW")
        ):
            continue
        cash = _settlement_inputs(settlements, "CASH").get(key)
        cash = cash if isinstance(cash, dict) else {}
        tomorrow = _settlement_inputs(settlements, "TOMORROW").get(key)
        tomorrow = tomorrow if isinstance(tomorrow, dict) else {}
        values = {
            "CASH": _input_active_value(cash),
            "TOMORROW": _input_active_value(tomorrow),
        }
        statuses = {
            str(cash.get("status") or "NO_DATA").upper(),
            str(tomorrow.get("status") or "NO_DATA").upper(),
        }
        estimated = "ESTIMATED" in statuses
        observed = bool(statuses & {"OBSERVED", "ESTIMATED"})
        css = "estimated" if estimated else ("observed" if observed else "no-data")
        label = str(
            cash.get("display_label")
            or tomorrow.get("display_label")
            or label
        )
        source_detail = ""
        if key == "melted_gold":
            label = "آب‌شدهٔ انتخاب‌شده"
            source_detail = (
                "<small class='input-source'>"
                f"نقدی: {html.escape(_input_source_text(key, cash))}<br>"
                f"فردایی: {html.escape(_input_source_text(key, tomorrow))}"
                "</small>"
            )
        elif key == "private_gold_paper":
            missing_details = []
            for term, payload in (("CASH", cash), ("TOMORROW", tomorrow)):
                if values[term] is not None:
                    continue
                if str(payload.get("primary_freshness") or "").upper() == "STALE":
                    reason = "دادهٔ تازه نرسیده"
                    if observed_at := _input_time(payload):
                        reason += "؛ آخرین داده " + fa_datetime(observed_at)
                else:
                    reason = "داده‌ای ثبت نشده"
                missing_details.append(html.escape(SETTLEMENT_FA[term] + ": " + reason))
            if missing_details:
                source_detail = "<small class='input-source'>" + "<br>".join(missing_details) + "</small>"
        if key == "xauusd" and (
            cash.get("is_proxy") is True or tomorrow.get("is_proxy") is True
        ):
            label = "پراکسی اونس جهانی (PAXG)"
        detail = "نقطهٔ زندهٔ مصرف‌شده؛ در نبود آن برآورد/میانگین فعال"
        if key == "private_gold_paper":
            detail = "مرجع کانال · میانگین وزنی دقیقه‌ای · تومان به‌ازای مثقال"
        elif key == "melted_gold":
            detail = "آخرین مشاهدهٔ منبع انتخاب‌شده · تومان به‌ازای مثقال"
        cards.append(
            f"<article class='input-card {css}' data-source='{html.escape(key)}'>"
            f"<div class='input-card-head'><span class='input-icon' aria-hidden='true'>"
            f"{icons[key]}</span><span>{label}</span></div>"
            f"<strong><span class='settlement-value'>نقدی</span> "
            f"{_input_value_text(key, values['CASH'])}<br>"
            f"<span class='settlement-value'>فردایی</span> "
            f"{_input_value_text(key, values['TOMORROW'])}</strong>"
            f"{source_detail}"
            f"<small>{html.escape(detail)}</small></article>"
        )
    return "".join(cards)


def render_model_input_audit(
    settlements: dict[str, dict[str, Any]],
) -> str:
    labels = {
        "melted_gold": "آب‌شدهٔ انتخاب‌شده",
        "usd": "دلار هرات",
        "usdt": "تتر",
        "xauusd": "اونس / پراکسی اونس",
        "generic_coin": "سکهٔ عمومی (غیرگروهی)",
        "order_flow": "جریان سفارش",
        "market_regime": "رژیم بازار",
    }
    tables: list[str] = []
    for settlement, settlement_label in SETTLEMENT_FA.items():
        inputs = _settlement_inputs(settlements, settlement)
        rows: list[str] = []
        for key, label in labels.items():
            payload = inputs.get(key)
            payload = payload if isinstance(payload, dict) else {}
            if key == "xauusd":
                label = (
                    "پراکسی اونس جهانی (PAXG)"
                    if payload.get("is_proxy") is True
                    else "اونس جهانی مستقیم"
                )
            status = str(payload.get("status") or "NO_DATA").upper()
            if key == "generic_coin" and payload.get("excluded_observations"):
                status = "EXCLUDED"
            status_text = INPUT_STATUS_FA.get(status, status)
            active_value = _input_active_value(payload)
            if key == "order_flow":
                score = payload.get("estimator_score")
                active_text = (
                    NO_DATA_TOKEN
                    if score is None
                    else f"{fa_number(float(score) * 100, decimals=1)}٪"
                )
                average_text = "امتیاز اثر در تخمین"
                average_kind = "سیگنال محاسبه‌شدهٔ مدل"
                source_text = "جریان خرید/فروش، جداشده بر پایهٔ تسویه و فرم"
            elif key == "market_regime":
                active_text = html.escape(str(payload.get("regime") or NO_DATA_TOKEN))
                direction = payload.get("direction_score")
                confidence = payload.get("confidence")
                average_text = (
                    f"جهت {fa_number(direction, decimals=3)} · اطمینان "
                    f"{fa_number(confidence, decimals=3)}"
                    if direction is not None or confidence is not None
                    else NO_DATA_TOKEN
                )
                average_kind = "سیگنال محاسبه‌شدهٔ مدل"
                source_text = "رژیم مستقل بازار؛ ورودی سیگنال و دامنهٔ عدم‌قطعیت"
            else:
                active_text = _input_value_text(key, active_value)
                average_text = _input_value_text(key, payload.get("average_price"))
                average_kind = "میانگین بازهٔ مدل"
                source_text = _input_source_text(key, payload)
            selection = str(payload.get("selection") or "—")
            observed_at = _input_time(payload)
            age = _fa_age(payload.get("anchor_age_seconds"))
            time_text = fa_datetime(observed_at) if observed_at else NO_DATA_TOKEN
            if age:
                time_text += f" · سن لنگر {age}"
            if key in {"order_flow", "market_regime"}:
                active_kind = "سیگنال مستقیم مدل"
            else:
                active_kind = (
                    "آخرین رویداد واقعی"
                    if payload.get("point_price") is not None
                    else (
                        "مقدار برآوردی/میانگین فعال"
                        if active_value is not None
                        else "بدون مقدار قابل مصرف"
                    )
                )
            rows.append(
                "<tr>"
                f"<td><strong>{html.escape(label)}</strong></td>"
                f"<td><span class='audit-status audit-{html.escape(status.lower())}'>"
                f"{html.escape(status_text)}</span></td>"
                f"<td><strong class='audit-value'>{active_text}</strong>"
                f"<small>{html.escape(active_kind)}</small></td>"
                f"<td>{average_text}<small>{html.escape(average_kind)}</small></td>"
                f"<td>{html.escape(source_text)}<code dir='ltr'>{html.escape(selection)}</code></td>"
                f"<td>{html.escape(time_text)}</td>"
                "</tr>"
            )
        tables.append(
            "<article class='model-input-book'>"
            f"<h3>دفتر ورودی {html.escape(settlement_label)}</h3>"
            "<div class='table-wrap'><table class='input-audit-table'>"
            "<thead><tr><th>ورودی</th><th>وضعیت</th><th>مقدار واقعاً مصرف‌شده</th>"
            "<th>میانگین/سیگنال</th><th>منبع و مسیر انتخاب</th><th>زمان داده</th></tr></thead>"
            f"<tbody>{''.join(rows)}</tbody></table></div></article>"
        )
    return f"""
    <div class="model-input-audit" role="region" aria-labelledby="model-input-audit-title">
      <div class="section-head">
        <div><span class="section-kicker">اتصال مستقیم به snapshot مدل</span>
        <h3 id="model-input-audit-title">دفتر دقیق ورودی‌های تخمین</h3></div>
        <span class="badge">نقدی و فردایی جدا</span>
      </div>
      <p>مقدار فعال دقیقاً با قرارداد مدل انتخاب می‌شود: آخرین رویداد واقعی؛ و فقط اگر نقطه‌ای وجود نداشته باشد، برآورد یا میانگین معتبر همان ورودی.</p>
      <div class="model-input-books">{''.join(tables)}</div>
    </div>
    """


def _render_group_anchor(anchor: object, *, historical: bool = False) -> str:
    payload = anchor if isinstance(anchor, dict) else {}
    if str(payload.get("status") or "").upper() != "OBSERVED":
        return "<span class='missing'>بدون لنگر واجد شرایط</span>"
    price = payload.get("reference_price_toman")
    observed_at = payload.get("event_time_utc") if historical else payload.get("latest_event_utc")
    age = _fa_age(payload.get("age_seconds"))
    source = str(payload.get("reference_source") or payload.get("selection") or "—")
    counts = (
        f"{fa_number(payload.get('offer_count', 0))} آفر · "
        f"{fa_number(payload.get('trade_count', 0))} معامله"
    )
    return (
        f"<strong class='audit-value'>{fa_number(price)} تومان کامل</strong>"
        f"<small>{html.escape(counts)}</small>"
        f"<small>{html.escape(fa_datetime(str(observed_at)) if observed_at else NO_DATA_TOKEN)}"
        f"{f' · {html.escape(age)} پیش' if age else ''}</small>"
        f"<code dir='ltr'>{html.escape(source)}</code>"
    )


def render_group_model_input_audit(
    settlements: dict[str, dict[str, Any]],
) -> str:
    books: list[str] = []
    for settlement, settlement_label in SETTLEMENT_FA.items():
        payload = settlements.get(settlement)
        payload = payload if isinstance(payload, dict) else {}
        rates = payload.get("rates")
        rates = rates if isinstance(rates, list) else []
        rows: list[str] = []
        for rate in rates:
            if not isinstance(rate, dict):
                continue
            live = rate.get("group_offer_anchor")
            historical = rate.get("historical_group_anchor")
            historical_payload = historical if isinstance(historical, dict) else {}
            anchor_weight = rate.get("anchor_weight")
            if (
                isinstance(live, dict)
                and str(live.get("status") or "").upper() == "OBSERVED"
            ):
                effect = "لنگر زنده مستقیماً در این ردیف فعال است"
            elif str(historical_payload.get("status") or "").upper() == "OBSERVED":
                effect = (
                    "لنگر تاریخی در ترکیب فعال است"
                    + (
                        f" · وزن {fa_number(float(anchor_weight) * 100, decimals=1)}٪"
                        if anchor_weight is not None
                        else ""
                    )
                )
            elif str(rate.get("method") or "").startswith("CURRENT_CASH_ESTIMATE"):
                effect = "از نرخ نقدی مشتق شده؛ اثر گروه را در ردیف نقدی همان کالا ببینید"
            else:
                effect = "اثر مستقیم لنگر گروه در این ردیف ثبت نشده است"
            rows.append(
                "<tr>"
                f"<td><strong>{html.escape(str(rate.get('commodity_name') or '—'))}</strong></td>"
                f"<td>{_render_group_anchor(live)}</td>"
                f"<td>{_render_group_anchor(historical, historical=True)}</td>"
                f"<td>{html.escape(effect)}<code dir='ltr'>"
                f"{html.escape(str(rate.get('method') or '—'))}</code></td>"
                "</tr>"
            )
        books.append(
            "<article class='model-input-book group-input-book'>"
            f"<h3>اثر گروه‌ها بر برآورد {html.escape(settlement_label)}</h3>"
            "<div class='table-wrap'><table class='input-audit-table group-audit-table'>"
            "<thead><tr><th>کالا</th><th>لنگر زندهٔ ۵ دقیقه‌ای</th>"
            "<th>لنگر تاریخی منتخب</th><th>اثر ثبت‌شده در خروجی</th></tr></thead>"
            f"<tbody>{''.join(rows) if rows else '<tr><td colspan=\"4\" class=\"missing\">نرخی در این دفتر ثبت نشده است</td></tr>'}</tbody>"
            "</table></div></article>"
        )
    return f"""
    <div class="model-input-audit group-model-audit" role="region" aria-labelledby="group-model-input-title">
      <div class="section-head">
        <div><span class="section-kicker">آفر و معاملهٔ واجد شرایط</span>
        <h3 id="group-model-input-title">اثر واقعی گروه‌های سکه در هر نرخ</h3></div>
        <span class="badge">زنده، تاریخی یا بدون اثر</span>
      </div>
      <p>heartbeat جمع‌آور با وجود بازار ساکت هم می‌تواند سالم باشد؛ این جدول جداگانه نشان می‌دهد کدام لنگر گروه واقعاً در هر خروجی استفاده شده است.</p>
      <div class="model-input-books">{''.join(books)}</div>
    </div>
    """


def render_input_health_panel(input_health: object) -> str:
    if not isinstance(input_health, dict):
        return ""
    aggregate = str(input_health.get("status") or "UNKNOWN").upper()
    status_fa = {
        "HEALTHY": "سالم",
        "DEGRADED": "نیازمند توجه",
        "CRITICAL": "بحرانی",
        "DISABLED": "غیرفعال",
        "AVAILABLE": "در دسترس",
        "AVAILABLE_PROXY": "در دسترس با منبع جایگزین",
        "PARTIAL": "بخشی از دفتر در دسترس",
        "HISTORICAL_ONLY": "فقط لنگر تاریخی",
        "HISTORICAL": "تاریخی",
        "EXCLUDED": "کنارگذاشته‌شده",
        "EXCLUDED_BY_CONTRACT": "داده موجود؛ خارج از قرارداد",
        "QUIET_OR_NO_DATA": "بازار ساکت / بدون داده",
        "OBSERVED": "مشاهده‌شده",
        "NO_DATA": "بدون داده",
        "MISSING": "دریافت نشده",
        "REJECTED": "ردشده",
        "STALE": "کهنه",
    }
    collector_labels = {
        "public_market_telegram": "تلگرام بازار عمومی",
        "wallex_public_api": "API تتر",
        "binance_paxg_public_api": "پراکسی اونس PAXG",
        "coin_group_projection": "ورود گروه‌ها تا مدل",
        "private_gold_primary": "کانال خصوصی آب‌شده تا مدل",
        "usd_herat_primary": "دلار هرات تا مدل",
        "xauusd_primary": "اونس مستقیم تا مدل",
    }
    input_labels = {
        "melted_gold": "آب‌شده",
        "xauusd": "اونس",
        "usd": "دلار هرات",
        "usdt": "تتر",
        "generic_coin": "سکه عمومی",
        "order_flow": "جریان سفارش",
        "market_regime": "رژیم بازار",
        "coin_groups": "گروه‌های سکه",
    }
    cards: list[str] = []
    collectors = input_health.get("collectors")
    if isinstance(collectors, dict):
        for key, label in collector_labels.items():
            if key not in collectors:
                continue
            payload = collectors.get(key)
            payload = payload if isinstance(payload, dict) else {}
            status = str(payload.get("status") or "UNKNOWN").upper()
            age = payload.get("heartbeat_age_seconds")
            age_label = str(payload.get("age_label") or "heartbeat")
            detail = (
                f"{age_label} دریافت نشده"
                if age is None
                else f"{age_label}: {fa_number(age)} ثانیه پیش"
            )
            if key == "coin_group_projection":
                details = payload.get("details")
                details = details if isinstance(details, dict) else {}
                for group_number in (1, 2):
                    prefix = f"group_{group_number}"
                    canonical_event = details.get(
                        f"{prefix}_latest_canonical_event_utc"
                    )
                    eligible = details.get(
                        f"{prefix}_latest_eligible_event_utc"
                    )
                    pending = details.get(f"{prefix}_pending_review_total")
                    rejected = details.get(f"{prefix}_rejected_total")
                    canonical_event_text = (
                        fa_datetime(str(canonical_event))
                        if canonical_event
                        else "بدون ورودی canonical"
                    )
                    eligible_text = (
                        fa_datetime(str(eligible))
                        if eligible
                        else "بدون ورودی واجدشرایط"
                    )
                    detail += (
                        f" · گروه {fa_number(group_number)}: جدیدترین رویداد canonical گروه "
                        f"{canonical_event_text}؛ آخرین ورودی واجدشرایط canonical {eligible_text}"
                    )
                    if pending is not None or rejected is not None:
                        detail += (
                            f"؛ در انتظار بررسی {fa_number(pending or 0)}"
                            f"؛ رد/نادیده {fa_number(rejected or 0)}"
                        )
                detail += (
                    " · گیت ایمنی: ناهمخوانی معامله با آفر ریشه "
                    f"{fa_number(details.get('causal_trade_mismatches') or 0)}"
                    "؛ پرت قیمتی نسبت به آفرهای زنده "
                    f"{fa_number(details.get('live_book_price_outliers') or 0)}"
                )
            cards.append(
                f"<article class='health-card health-{html.escape(status.lower())}'>"
                f"<span>{html.escape(label)}</span>"
                f"<strong>{html.escape(status_fa.get(status, status))}</strong>"
                f"<small>{html.escape(detail)}</small></article>"
            )
    model_inputs = input_health.get("model_inputs")
    if isinstance(model_inputs, dict):
        for key in (
            "melted_gold",
            "xauusd",
            "usd",
            "usdt",
            "generic_coin",
            "coin_groups",
            "order_flow",
        ):
            payload = model_inputs.get(key)
            payload = payload if isinstance(payload, dict) else {}
            status = str(payload.get("status") or "UNKNOWN").upper()
            settlements = payload.get("settlements")
            settlements = settlements if isinstance(settlements, dict) else {}
            detail = "نقدی: {cash} · فردایی: {tomorrow}".format(
                cash=status_fa.get(
                    str(settlements.get("CASH", "NO_DATA")).upper(),
                    str(settlements.get("CASH", "NO_DATA")),
                ),
                tomorrow=status_fa.get(
                    str(settlements.get("TOMORROW", "NO_DATA")).upper(),
                    str(settlements.get("TOMORROW", "NO_DATA")),
                ),
            )
            age = _fa_age(payload.get("latest_observation_age_seconds"))
            if age:
                age_label = (
                    "جدیدترین لنگر واجدشرایط مدل"
                    if key == "coin_groups"
                    else "آخرین دادهٔ قابل‌مصرف"
                )
                detail += f" · {age_label} {age} پیش"
            cards.append(
                f"<article class='health-card health-{html.escape(status.lower())}'>"
                f"<span>ورودی {html.escape(input_labels.get(key, key))}</span>"
                f"<strong>{html.escape(status_fa.get(status, status))}</strong>"
                f"<small>{html.escape(detail)}</small></article>"
            )
    reason_count = len(input_health.get("reason_codes") or [])
    subtitle = (
        "heartbeat جمع‌آورها و تازگی ورودی‌های واقعی مستقل پایش می‌شوند."
        if aggregate == "HEALTHY"
        else f"{fa_number(reason_count)} علت فعال؛ جزئیات ماشینی در healthz و data.json"
    )
    return f"""
    <section class="input-health-panel health-{html.escape(aggregate.lower())}" aria-label="سلامت ورودی‌های مدل">
      <div class="input-health-head">
        <div><span class="section-kicker">پایش انتها‌به‌انتها</span><h3>سلامت ورودی‌های مدل</h3></div>
        <span class="health-summary">{html.escape(status_fa.get(aggregate, aggregate))}</span>
      </div>
      <p>{html.escape(subtitle)}</p>
      <div class="health-grid">{''.join(cards)}</div>
    </section>
    """


def _gold_intel_mapping(value: object) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _gold_intel_toman(value: object) -> str:
    if value is None:
        return NO_DATA_TOKEN
    try:
        return fa_number(int(round(float(value))))
    except (TypeError, ValueError):
        return NO_DATA_TOKEN


def _gold_intel_signed(value: object, *, decimals: int = 1) -> str:
    """Signed Persian number for driver chips (``+۳.۴`` / ``-۲.۱``)."""

    try:
        numeric = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return NO_DATA_TOKEN
    if not math.isfinite(numeric):
        return NO_DATA_TOKEN
    body = fa_number(abs(numeric), decimals=decimals)
    if numeric > 0:
        return "+" + body
    if numeric < 0:
        return "-" + body
    return body


def render_private_gold_intelligence_panel(intel: object) -> str:
    """Compatibility wrapper: the Stage 6 melted-gold forecast center."""

    return render_melted_gold_forecast_center(intel, None)


MACRO_BIAS_CLASS = {
    "BULLISH_XAU": "up",
    "BEARISH_XAU": "down",
    "TWO_WAY_VOLATILE": "volatile",
    "DOMESTIC_DAMPENER": "domestic",
}
MACRO_SIGNAL_CLASS = {
    "BULLISH_GOLD": "up",
    "BEARISH_GOLD": "down",
    "NEUTRAL": "flat",
}
MACRO_IMPACT_CLASS = {
    "SUPPORTIVE": "up",
    "DAMPENING": "down",
    "VOLATILE": "volatile",
}


def _macro_mapping(value: object) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _macro_text(value: object, default: str = "—") -> str:
    text = str(value if value is not None else "").strip()
    return html.escape(text or default)


def _macro_signed_bps(value: object, *, decimals: int = 1) -> str:
    return _gold_intel_signed(value, decimals=decimals)


def _render_macro_scenario_cells(step1: dict[str, Any]) -> str:
    cells: list[str] = []
    for column in step1.get("scenario_columns") or []:
        column = _macro_mapping(column)
        scenario = _macro_mapping(column.get("scenario"))
        if not column or not scenario:
            continue
        domestic_note = ""
        if scenario.get("domestic_only"):
            domestic_note = (
                "<small class='macro-domestic-effect'>حباب سکه: "
                f"{_macro_signed_bps(scenario.get('expected_coin_bubble_bps'))} bps</small>"
            )
        cells.append(
            "<div class='macro-scenario-cell'>"
            f"<span>{_macro_text(column.get('label_fa'))}</span>"
            f"<strong>{_macro_signed_bps(scenario.get('expected_xau_bps'))}"
            "<small> bps</small></strong>"
            f"<em>{_macro_signed_bps(scenario.get('expected_xau_usd_delta'), decimals=2)}"
            "<small> دلار اونس</small></em>"
            f"<i>{_macro_signed_bps(scenario.get('expected_melted_toman_delta'), decimals=0)}"
            "<small> تومان آبشده</small></i>"
            f"{domestic_note}"
            "</div>"
        )
    return "".join(cells)


def _render_macro_evidence_rows(step2: dict[str, Any]) -> str:
    rows: list[str] = []
    for item in step2.get("evidence_items") or []:
        item = _macro_mapping(item)
        if not item:
            continue
        signal = str(item.get("gold_signal") or "NEUTRAL")
        signal_label = str(
            item.get("signal_label_fa") or MACRO_GOLD_SIGNAL_LABELS_FA.get(signal, "")
        )
        rows.append(
            "<tr>"
            f"<td>{_macro_text(item.get('indicator_fa'))}</td>"
            f"<td class='macro-ltr'>{_macro_text(item.get('actual_text'))}</td>"
            f"<td>{_macro_text(item.get('reference_text'))}</td>"
            "<td><span class='macro-signal-chip macro-signal-"
            f"{MACRO_SIGNAL_CLASS.get(signal, 'flat')}'>{html.escape(signal_label)}"
            "</span></td>"
            f"<td class='macro-note-cell'>{_macro_text(item.get('note_fa'))}</td>"
            "</tr>"
        )
    return "".join(rows)


def _render_macro_spotlight_cards(events: object) -> str:
    if not isinstance(events, list):
        return ""
    cards: list[str] = []
    for event in events[:3]:
        event = _macro_mapping(event)
        if not event:
            continue
        bias = str(event.get("net_gold_bias") or "TWO_WAY_VOLATILE")
        bias_tone = MACRO_BIAS_CLASS.get(bias, "volatile")
        bias_label = str(
            event.get("bias_label_fa") or MACRO_NET_BIAS_LABELS_FA.get(bias, "")
        )
        step1 = _macro_mapping(event.get("step1_historical"))
        step2 = _macro_mapping(event.get("step2_evidence"))
        importance = str(event.get("importance") or "HIGH").upper()
        votes = (
            "<div class='macro-vote-row'>"
            f"<span class='macro-vote-up'>شواهد حامی اونس: "
            f"{fa_number(step2.get('bullish_votes'))}</span>"
            f"<span class='macro-vote-down'>شواهد نزولی: "
            f"{fa_number(step2.get('bearish_votes'))}</span>"
            "</div>"
        )
        companions_html = "".join(
            f"<span>{_macro_text(comp.get('title_fa'))}: "
            f"پیش‌بینی <b>{_macro_text(comp.get('forecast_text'))}</b> · "
            f"قبلی <b>{_macro_text(comp.get('previous_text'))}</b>"
            + (
                f" · واقعی <b>{_macro_text(comp.get('actual_text'))}</b>"
                if str(comp.get("actual_text") or "—") != "—"
                else ""
            )
            + "</span>"
            for comp in (event.get("companion_indicators") or [])[:2]
            if isinstance(comp, dict) and comp.get("title_fa")
        )
        cards.append(
            "<article class='macro-spotlight-card'>"
            "<header class='macro-spotlight-head'>"
            f"<span class='macro-region-badge'>{_macro_text(event.get('region_label_fa'))}"
            f" · {_macro_text(event.get('currency'))}</span>"
            f"<h3>{_macro_text(event.get('title_fa'), 'رویداد حساس پیشِ‌رو')}</h3>"
            "<small>زمان تهران: "
            f"{_macro_text(event.get('fa_datetime'))}"
            f" · {_macro_text(event.get('fa_weekday'), '')}"
            " · اهمیت "
            f"{_macro_text(MACRO_IMPORTANCE_LABELS_FA.get(importance, importance))}"
            "</small>"
            "</header>"
            "<div class='macro-consensus-row'>"
            f"<span>پیش‌بینی: <b>{_macro_text(event.get('forecast_text'))}</b></span>"
            f"<span>قبلی: <b>{_macro_text(event.get('previous_text'))}</b></span>"
            f"<span>واقعی: <b>{_macro_text(event.get('actual_text'))}</b></span>"
            f"{companions_html}"
            f"<span class='macro-bias-badge macro-bias-{bias_tone}'>"
            f"{html.escape(bias_label)}</span>"
            "</div>"
            "<div class='macro-step'>"
            "<h4>گام ۱ — اثر تاریخی بر اونس و آبشده (سنوات گذشته)</h4>"
            f"<p class='macro-summary'>{_macro_text(step1.get('summary_fa'), '')}</p>"
            f"<div class='macro-scenario-grid'>{_render_macro_scenario_cells(step1)}</div>"
            "<small class='macro-polarity-note'>"
            f"{_macro_text(event.get('polarity_note_fa'), '')}</small>"
            "</div>"
            "<div class='macro-step'>"
            "<h4>گام ۲ — پیش‌بینی آمار طبق شواهد منتشرشده و برآیند اثر</h4>"
            f"{votes}"
            "<div class='table-wrap'><table class='macro-evidence-table'>"
            "<thead><tr><th>شاهد</th><th>ثبت‌شده</th><th>مرجع</th>"
            "<th>سیگنال اونس</th><th>توضیح</th></tr></thead>"
            f"<tbody>{_render_macro_evidence_rows(step2)}</tbody></table></div>"
            f"<p class='macro-conclusion'>{_macro_text(step2.get('conclusion_fa'), '')}</p>"
            "</div>"
            "</article>"
        )
    return "".join(cards)


MACRO_EFFECT_TONE = "macro-effect"


def _macro_effect_tone(effect: str) -> str:
    if "نزولی" in effect or "کاهنده" in effect or "فشار" in effect:
        return "down"
    if "حمایت" in effect or "صعودی" in effect:
        return "up"
    return "volatile"


def _render_macro_calendar(calendar: object) -> str:
    block = _macro_mapping(calendar)
    rows = block.get("rows")
    if not isinstance(rows, list) or not rows:
        rows = block.get("events")
    if not isinstance(rows, list) or not rows:
        return ""
    coverage_labels = block.get("region_labels_fa")
    coverage = (
        " · ".join(str(label) for label in coverage_labels)
        if isinstance(coverage_labels, list) and coverage_labels
        else ""
    )
    body: list[str] = []
    for event in rows[:25]:
        event = _macro_mapping(event)
        if not event:
            continue
        importance = str(event.get("importance") or "LOW").upper()
        effect = str(event.get("effect_fa") or "—")
        body.append(
            f"<tr data-cal-country=\"{_macro_text(event.get('country'), '')}\">"
            f"<td class='macro-ltr'>{_macro_text(event.get('fa_datetime'))}</td>"
            f"<td>{_macro_text(event.get('region_label_fa'))}</td>"
            f"<td>{_macro_text(event.get('title_fa'))}</td>"
            "<td>"
            f"<span class='macro-importance macro-importance-"
            f"{importance.lower()}'>{_macro_text(MACRO_IMPORTANCE_LABELS_FA.get(importance, importance))}"
            "</span></td>"
            f"<td class='macro-ltr'>{_macro_text(event.get('previous_text'))}</td>"
            f"<td class='macro-ltr'>{_macro_text(event.get('forecast_text'))}</td>"
            f"<td class='macro-ltr'>{_macro_text(event.get('actual_text'))}</td>"
            f"<td class='{MACRO_EFFECT_TONE} macro-effect-"
            f"{_macro_effect_tone(effect)}'>{_macro_text(effect)}</td>"
            "</tr>"
        )
    if not body:
        return ""
    coverage_html = (
        f"<small class='macro-coverage'>پوشش مناطق: {_macro_text(coverage, '')}</small>"
        if coverage
        else ""
    )
    region_pills = _render_intel_pills(
        MACRO_CALENDAR_FILTERS_FA,
        attribute="data-cal-filter",
        active="ALL",
        label="فیلتر منطقه‌ای تقویم اقتصادی",
    )
    return (
        "<div class='macro-section' data-intel-zone=\"news-calendar\">"
        "<div class='macro-section-head'>"
        "<h3>تقویم رویدادهای مهم اقتصادی جهان و ایران "
        "(آمریکا · اروپا · چین · ژاپن · بریتانیا · سنگاپور · ایران)</h3>"
        f"{coverage_html}"
        "</div>"
        f"{region_pills}"
        "<div class='table-wrap'><table class='macro-calendar-table'>"
        "<thead><tr><th>زمان (تهران)</th><th>منطقه</th><th>رویداد</th><th>اهمیت</th>"
        "<th>قبلی</th><th>پیش‌بینی</th><th>اعلام‌شده</th><th>اثر بر طلا / آبشده</th>"
        "</tr></thead>"
        f"<tbody>{''.join(body)}</tbody></table></div>"
        "<p class='missing macro-filter-empty' data-cal-empty hidden>"
        "رویدادی برای این منطقه در بازه فعلی ثبت نشده است.</p>"
        "</div>"
    )


def _render_macro_news(news: object) -> str:
    block = _macro_mapping(news)
    items = block.get("digest")
    if not isinstance(items, list) or not items:
        items = block.get("items")
    if not isinstance(items, list) or not items:
        return ""
    cards: list[str] = []
    for item in items[:16]:
        item = _macro_mapping(item)
        if not item:
            continue
        impact = str(item.get("impact_code") or "VOLATILE").upper()
        impact_label = str(
            item.get("impact_fa") or MACRO_NEWS_IMPACT_LABELS_FA.get(impact, "")
        )
        category = str(item.get("category_code") or "GEOPOLITICS").upper()
        analysis = str(item.get("analysis_fa") or "").strip()
        analysis_html = (
            "<div class='macro-news-analysis'>"
            f"تحلیل اثر: {_macro_text(analysis, '')}</div>"
            if analysis
            else ""
        )
        cards.append(
            f"<article class='macro-news-card' data-news-category=\"{html.escape(category)}\">"
            "<div class='macro-news-meta'>"
            f"<span class='macro-topic-chip'>{_macro_text(item.get('topic_fa'))}</span>"
            f"<span class='macro-impact-badge macro-impact-"
            f"{MACRO_IMPACT_CLASS.get(impact, 'volatile')}'>{html.escape(impact_label)}"
            "</span>"
            "</div>"
            f"<p>{_macro_text(item.get('title'))}</p>"
            f"{analysis_html}"
            "<small>"
            f"{_macro_text(item.get('source'))} · {_macro_text(item.get('published_fa'))}"
            "</small>"
            "</article>"
        )
    if not cards:
        return ""
    category_pills = _render_intel_pills(
        MACRO_NEWS_FILTERS_FA,
        attribute="data-news-filter",
        active="ALL",
        label="فیلتر دسته‌بندی اخبار تحلیلی",
    )
    return (
        "<div class='macro-section' data-intel-zone=\"news-calendar\">"
        "<div class='macro-section-head'>"
        "<h3>رصد زنده اخبار سیاسی و اقتصادی مؤثر بر طلا و ارز (جهان و ایران)</h3>"
        "<small>منتخب متوازن اخبار بورس‌های آمریکا، چین، جهان، اونس و ایران</small>"
        "</div>"
        f"{category_pills}"
        f"<div class='macro-news-grid'>{''.join(cards)}</div>"
        "<p class='missing macro-filter-empty' data-news-empty hidden>"
        "خبری در این دسته‌بندی در چرخه فعلی ثبت نشده است.</p>"
        "</div>"
    )


def render_macro_event_intelligence_panel(macro_intel: object) -> str:
    """Render the two-step macro/geopolitical panel, or nothing when absent."""

    if not isinstance(macro_intel, dict):
        return ""
    if str(macro_intel.get("status") or "").upper() != "OK":
        return ""
    spotlight_html = _render_macro_spotlight_cards(macro_intel.get("spotlight_events"))
    calendar_html = _render_macro_calendar(macro_intel.get("calendar"))
    news_html = _render_macro_news(macro_intel.get("news"))
    if not (spotlight_html or calendar_html or news_html):
        return ""
    study = _macro_mapping(macro_intel.get("study"))
    generated = _macro_text(macro_intel.get("generated_fa"))
    window = _macro_text(study.get("window_fa"), "")
    candles = study.get("candles_analyzed")
    warning = str(macro_intel.get("fetch_warning") or "").strip()
    warning_html = (
        f"<span class='macro-warning'>{html.escape(warning)}</span>" if warning else ""
    )
    spotlight_section = (
        "<div class='macro-section' data-intel-zone=\"spotlight\">"
        "<div class='macro-section-head'>"
        "<h3>تحلیل ویژه رویدادهای حساس پیشِ‌رو "
        "(دوگانه سنوات گذشته + شواهد پیش‌نگر)</h3>"
        f"<small>{fa_number(len(macro_intel.get('spotlight_events') or []))} رویداد ویژه</small>"
        "</div>"
        f"<div class='macro-spotlight-grid'>{spotlight_html}</div>"
        "</div>"
        if spotlight_html
        else ""
    )
    hub_html = (
        "<div class='macro-intel-hub'>"
        f"{calendar_html}"
        f"{news_html}"
        "</div>"
        if (calendar_html or news_html)
        else ""
    )
    return f"""
      <section class="surface-panel macro-intel-panel" aria-label="هوش رویدادهای کلان" data-intel-zone-scope>
        <div class="section-head">
          <div>
            <span class="section-kicker">رادار رویدادهای کلان</span>
            <h2>هوش رویدادهای کلان، سیاسی و اقتصادی جهان و ایران</h2>
            <small>ساعت تهران: {generated} · پنجره مطالعه: {window} · {fa_number(candles)} کندل ساعتی</small>
          </div>
          <div class="macro-intel-badges">
            <span class="badge badge-live">{_macro_text(macro_intel.get("status_label_fa"), "زنده")}</span>
            {warning_html}
          </div>
        </div>
        {spotlight_section}
        {hub_html}
      </section>
    """


# ---------------------------------------------------------------------------
# Stage 4B: unified workspace tab (melted gold, ounce, global equities, macro)
# ---------------------------------------------------------------------------

COINS_WORKSPACE_TITLE_FA = "تخمین لحظه‌ای سکه و بازار همکار"
COINS_WORKSPACE_META_FA = "نرخ نقدی و فردایی مسکوکات + جریان زنده گروه‌ها"
GOLD_WORKSPACE_TITLE_FA = "اتاق فرمان پیش‌بینی آب‌شده، اونس جهانی و بورس‌های دنیا"
GOLD_WORKSPACE_META_FA = (
    "پیش‌بینی چندافقی آب‌شده، اونس، بورس‌های جهان و رادار رویدادهای کلان"
)

INTEL_ZONE_FILTERS_FA: tuple[tuple[str, str], ...] = (
    ("all", "همه بخش‌ها (نمای یکپارچه)"),
    ("forecast", "پیش‌بینی آب‌شده"),
    ("markets", "اونس و بورس‌های جهان (آمریکا · چین · اروپا · آسیا)"),
    ("spotlight", "تحلیل دوگانه رویدادهای حساس"),
    ("news-calendar", "اخبار تحلیلی بورس/طلا و تقویم اقتصادی"),
)

MACRO_NEWS_FILTERS_FA: tuple[tuple[str, str], ...] = (
    ("ALL", "همه اخبار"),
    ("US_STOCKS", "بورس آمریکا"),
    ("CN_ASIA_STOCKS", "بورس چین و آسیا"),
    ("EU_GLOBAL_STOCKS", "بورس اروپا و جهان"),
    ("OUNCE_MACRO", "اونس و اقتصاد کلان"),
    ("IRAN_MARKET", "طلا و ارز ایران"),
    ("GEOPOLITICS", "سیاسی و ژئوپلیتیک"),
)

MACRO_CALENDAR_FILTERS_FA: tuple[tuple[str, str], ...] = (
    ("ALL", "همه مناطق"),
    ("US", "آمریکا"),
    ("CN", "چین"),
    ("EU_GB", "اروپا و بریتانیا"),
    ("ASIA", "ژاپن و سنگاپور"),
    ("IR", "ایران"),
)

#: ``gold_signal`` -> ``(tone class, Persian short label)`` for the causal cell.
GLOBAL_TRANSMISSION_LABELS_FA: dict[str, tuple[str, str]] = {
    "BULLISH_GOLD": ("up", "حامی اونس"),
    "BEARISH_GOLD": ("down", "فشار بر اونس"),
    "NEUTRAL": ("flat", "خنثی"),
}


def _macro_pct_text(value: object) -> str:
    """Signed Persian percent (``+۱.۲۰%``) or the canonical no-data token."""

    try:
        numeric = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return NO_DATA_TOKEN
    if not math.isfinite(numeric):
        return NO_DATA_TOKEN
    return _gold_intel_signed(numeric, decimals=2) + "%"


def _intel_quote_map(macro_intel: object) -> dict[str, dict[str, Any]]:
    """Flatten ``global_markets['quotes']`` into ``{symbol: quote}``."""

    board = _macro_mapping(_macro_mapping(macro_intel).get("global_markets"))
    quotes = board.get("quotes")
    if not isinstance(quotes, list):
        return {}
    by_symbol: dict[str, dict[str, Any]] = {}
    for quote in quotes:
        if isinstance(quote, dict) and quote.get("symbol"):
            by_symbol[str(quote["symbol"])] = quote
    return by_symbol


def _render_intel_pills(
    filters: tuple[tuple[str, str], ...], *, attribute: str, active: str, label: str
) -> str:
    """One row of interactive filter pills (news categories, calendar regions)."""

    buttons: list[str] = []
    for code, text in filters:
        is_active = code == active
        buttons.append(
            f"<button type='button' class='macro-filter-btn"
            f"{' is-active' if is_active else ''}' role='tab'"
            f" aria-selected=\"{'true' if is_active else 'false'}\""
            f" {attribute}=\"{html.escape(code)}\">{html.escape(text)}</button>"
        )
    return (
        f"<div class='macro-filter-bar' role='tablist' aria-label='{html.escape(label)}'>"
        f"{''.join(buttons)}</div>"
    )


def _render_intel_zone_filter_bar(charts_path: str = "/charts") -> str:
    """Sticky sub-view filter bar for the unified command center."""

    buttons: list[str] = []
    for code, text in INTEL_ZONE_FILTERS_FA:
        is_active = code == "all"
        buttons.append(
            f"<button type='button' class='intel-zone-btn"
            f"{' is-active' if is_active else ''}' role='tab'"
            f" aria-selected=\"{'true' if is_active else 'false'}\""
            f" data-intel-zone-btn=\"{html.escape(code)}\">"
            f"{html.escape(text)}</button>"
        )
    buttons.append(
        "<a class='intel-zone-btn intel-zone-chart-link'"
        " data-workspace-tab=\"charts\""
        f" href=\"{html.escape(charts_path)}\">"
        "نمودار تعاملی آب‌شده و هرات ↗</a>"
    )
    return (
        "<div class='intel-zone-bar' role='tablist'"
        " aria-label='فیلتر بخش‌های اتاق فرمان'>"
        f"{''.join(buttons)}</div>"
    )


def _render_intel_exec_strip(gold_intel: object, macro_intel: object) -> str:
    """Three-card executive strip: ounce, equities, and the next key event."""

    quotes = _intel_quote_map(macro_intel)
    board = _macro_mapping(_macro_mapping(macro_intel).get("global_markets"))
    regime = _macro_mapping(board.get("regime"))
    spotlight = _macro_mapping(macro_intel).get("spotlight_events")
    first_event = (
        _macro_mapping(spotlight[0]) if isinstance(spotlight, list) and spotlight else {}
    )

    xau = quotes.get("OANDA:XAUUSD") or {}
    dxy = quotes.get("TVC:DXY") or {}
    us10y = quotes.get("TVC:US10Y") or {}
    xau_tone = {"UP": "chg-up", "DOWN": "chg-down"}.get(
        str(xau.get("direction") or "").upper(), "chg-flat"
    )
    ounce_card = (
        "<article class='intel-exec-card'>"
        "<span class='intel-exec-kicker'>اونس جهانی و فشار دلار/اوراق</span>"
        f"<strong class='intel-exec-ltr'>{_macro_text(xau.get('price_text'))}"
        " <small>XAU/USD</small></strong>"
        f"<small class='{xau_tone}'>تغییر روزانه: "
        f"{_macro_text(xau.get('change_pct_text'))}</small>"
        f"<em class='intel-exec-note'>DXY {_macro_text(dxy.get('price_text'))}"
        f" · US10Y {_macro_text(us10y.get('price_text'))}</em>"
        "</article>"
    )

    equity_rows = ""
    for symbol, label in (
        ("SP:SPX", "S&amp;P 500"),
        ("SSE:000001", "Shanghai SSE"),
        ("TVC:NI225", "Nikkei 225"),
        ("CBOE:VIX", "VIX"),
    ):
        quote = quotes.get(symbol) or {}
        equity_rows += (
            f"<span class='intel-exec-horizon'><b>{label}</b>"
            f"<i>{_macro_text(quote.get('change_pct_text'))}</i>"
            f"<em>{_macro_text(quote.get('price_text'))}</em></span>"
        )
    equities_card = (
        "<article class='intel-exec-card'>"
        "<span class='intel-exec-kicker'>دماسنج بورس‌های جهان</span>"
        f"<div class='intel-exec-horizons'>{equity_rows}</div>"
        f"<em class='intel-exec-note'>"
        f"{_macro_text(regime.get('regime_label_fa'))}</em>"
        "</article>"
    )

    event_card = (
        "<article class='intel-exec-card'>"
        "<span class='intel-exec-kicker'>رویداد کلیدی پیش‌رو</span>"
        f"<strong class='intel-exec-event'>"
        f"{_macro_text(first_event.get('title_fa'), 'رویداد حساسی در صف نیست')}"
        "</strong>"
        f"<small>زمان تهران: "
        f"{_macro_text(first_event.get('fa_datetime'))}</small>"
        "</article>"
    )

    return (
        "<div class='intel-exec-strip' aria-label='نوار خلاصه یکپارچه فرماندهی'>"
        f"{ounce_card}{equities_card}{event_card}"
        "</div>"
    )


def _render_global_market_rows(items: object) -> str:
    """Compact per-group rows: index, price, daily/weekly change, gold effect."""

    if not isinstance(items, list):
        return ""
    rows: list[str] = []
    for raw in items:
        quote = _macro_mapping(raw)
        if not quote:
            continue
        gold_signal = str(quote.get("gold_signal") or "NEUTRAL").upper()
        tone, label = GLOBAL_TRANSMISSION_LABELS_FA.get(gold_signal, ("flat", "خنثی"))
        direction = str(quote.get("direction") or "FLAT").upper()
        change_tone = {"UP": "chg-up", "DOWN": "chg-down"}.get(direction, "chg-flat")
        rows.append(
            "<tr>"
            "<td>"
            f"<b>{_macro_text(quote.get('name_fa'))}</b>"
            f"<em class='global-short'>"
            f"{_macro_text(quote.get('short_fa'), '')}</em>"
            f"<small class='global-region'>"
            f"{_macro_text(quote.get('region_fa'), '')}</small>"
            "</td>"
            f"<td class='macro-ltr'>{_macro_text(quote.get('price_text'))}</td>"
            f"<td class='macro-ltr {change_tone}'>"
            f"{_macro_text(quote.get('change_pct_text'))}</td>"
            f"<td class='macro-ltr'>{_macro_text(quote.get('perf_week_text'))}</td>"
            f"<td class='global-transmission global-transmission-{tone}'>"
            f"<span>{html.escape(label)}</span>"
            f"<small>{_macro_text(quote.get('gold_transmission_fa'), '')}</small>"
            "</td>"
            "</tr>"
        )
    return "".join(rows)


def render_global_markets_panel(macro_intel: object) -> str:
    """Zone B: the world-equity + ounce terminal, or nothing when absent."""

    if not isinstance(macro_intel, dict):
        return ""
    if str(macro_intel.get("status") or "").upper() != "OK":
        return ""
    board = _macro_mapping(macro_intel.get("global_markets"))
    groups = board.get("groups")
    if not isinstance(groups, list) or not groups:
        return ""
    regime = _macro_mapping(board.get("regime"))
    cards: list[str] = []
    for raw_group in groups:
        group = _macro_mapping(raw_group)
        if not group:
            continue
        rows_html = _render_global_market_rows(group.get("items"))
        body_html = (
            "<div class='table-wrap'><table class='global-movers-table'>"
            "<thead><tr><th>شاخص</th><th>قیمت</th><th>تغییر روزانه</th>"
            "<th>هفتگی</th><th>اثر علّی بر طلا</th></tr></thead>"
            f"<tbody>{rows_html}</tbody></table></div>"
            if rows_html
            else (
                "<p class='missing'>داده‌ای برای این گروه از بازارهای جهانی "
                "دریافت نشده است.</p>"
            )
        )
        try:
            average_value = float(group.get("avg_change_pct_1d"))
        except (TypeError, ValueError):
            average_value = 0.0
        average_tone = "chg-flat"
        if average_value > 0.05:
            average_tone = "chg-up"
        elif average_value < -0.05:
            average_tone = "chg-down"
        cards.append(
            "<article class='global-group-card'>"
            "<div class='global-group-head'>"
            f"<h3>{_macro_text(group.get('label_fa'))}</h3>"
            f"<small>{_macro_text(group.get('regional_summary_fa'), '')}</small>"
            f"<span class='global-group-badge {average_tone}'>میانگین ۱ روزه: "
            f"{_macro_pct_text(group.get('avg_change_pct_1d'))}</span>"
            "</div>"
            f"{body_html}"
            "</article>"
        )
    if not cards:
        return ""
    bullish = regime.get("bullish_gold_count")
    bearish = regime.get("bearish_gold_count")
    quote_count = board.get("quote_count")
    banner = (
        "<div class='global-regime-banner'>"
        "<div class='global-regime-head'>"
        "<span class='section-kicker'>برآیند یکپارچه اونس و بورس‌های جهان</span>"
        "<span class='global-regime-badge'>"
        f"{_macro_text(regime.get('regime_label_fa'), 'بدون داده')}</span>"
        "<span class='global-regime-counts'>"
        "<span class='global-count-up'>محرک‌های حامی اونس: "
        f"{fa_number(bullish or 0)}</span>"
        "<span class='global-count-down'>محرک‌های فشاری بر اونس: "
        f"{fa_number(bearish or 0)}</span>"
        f"<span>نمادهای زنده: {fa_number(quote_count or 0)}</span>"
        "</span>"
        "</div>"
        "<p class='global-regime-summary'>"
        f"{_macro_text(regime.get('executive_summary_fa'), '')}</p>"
        "</div>"
    )
    return f"""
      <section class="surface-panel global-markets-panel" aria-label="ترمینال بورس‌های جهان و اونس">
        <div class="section-head">
          <div>
            <span class="section-kicker">ترمینال بین‌بازاری اونس</span>
            <h2>بورس‌های بزرگ جهان، اونس جهانی و محرک‌های دلار و اوراق</h2>
            <small>آمریکا · چین و هنگ‌کنگ · آسیا · اروپا و بریتانیا · دلار، بازده اوراق و نفت</small>
          </div>
          <span class="badge badge-live">{_macro_text(board.get("status_label_fa"), "زنده")}</span>
        </div>
        {banner}
        <div class="global-markets-grid">{''.join(cards)}</div>
      </section>
    """


def _render_workspace_gold_pills(state: dict[str, Any]) -> str:
    """Live summary pills rendered inside Tab 2's button."""

    intel = _gold_intel_mapping(state.get("private_gold_intelligence"))
    fair = _gold_intel_mapping(intel.get("fair_value"))
    pills: list[str] = []
    channel_price = fair.get("channel_price_toman")
    if channel_price is None:
        channel_price = fair.get("nowcast_fair_price_toman")
    if channel_price is not None:
        pills.append(
            "<span class='workspace-pill'>آب‌شده · کاغذ فردا: "
            f"{_gold_intel_toman(channel_price)} تومان</span>"
        )
    xau = _intel_quote_map(state.get("macro_event_intelligence")).get(
        "OANDA:XAUUSD"
    ) or {}
    if xau.get("price_text"):
        pills.append(
            "<span class='workspace-pill'>"
            f"اونس: {_macro_text(xau.get('price_text'))} XAU/USD</span>"
        )
    if not pills:
        return ""
    return f"<span class='workspace-tab-pills'>{''.join(pills)}</span>"


# ---------------------------------------------------------------------------
# Stage 5B: HTML5 canvas chart studio (melted gold + Herat dollar)
# ---------------------------------------------------------------------------

CHARTS_WORKSPACE_TITLE_FA = "چارت زنده طلای آب‌شده و دلار هرات"
CHARTS_WORKSPACE_META_FA = (
    "کندل‌استیک ۱ دقیقه تا روزانه شمسی · همگام‌سازی آب‌شده، هرات، تتر و اونس"
)
CHARTS_STUDIO_LABEL_FA = "استودیو چارت آب‌شده و دلار هرات"

DEFAULT_HERAT_GOLD_CHART_DB = Path(
    os.environ.get(
        "HERAT_GOLD_CHART_DB_PATH",
        "/srv/trading-bot/production-data/market-pipeline/snapshots/"
        "herat-abshodeh-ohlcv.sqlite3",
    )
)
DEFAULT_PRIVATE_MARKET_STORE_DB = Path(
    os.environ.get(
        "MARKET_PIPELINE_PRIVATE_MARKET_STORE_PATH",
        "/srv/trading-bot/market-data/market-store/market-store.sqlite",
    )
)

CHART_LAYOUT_MODES: tuple[tuple[str, str], ...] = (
    ("dual", "نمای دوتایی هم‌زمان (آب‌شده + هرات)"),
    ("abshodeh", "تک‌چارت تمام‌صفحه آب‌شده"),
    ("herat", "تک‌چارت تمام‌صفحه دلار هرات"),
    ("compare", "مقایسه درصدی هم‌مقیاس (آب‌شده · هرات · اونس)"),
)
CHART_TIMEFRAME_PILLS_FA: tuple[tuple[str, str], ...] = (
    ("1m", "۱ دقیقه"),
    ("5m", "۵ دقیقه"),
    ("15m", "۱۵ دقیقه"),
    ("1h", "۱ ساعت"),
    ("4h", "۴ ساعت"),
    ("1d", "روزانه شمسی"),
)
CHART_RANGE_PILLS_FA: tuple[tuple[str, str], ...] = (
    ("6h", "۶ ساعت"),
    ("1d", "۲۴ ساعت"),
    ("3d", "۳ روز"),
    ("7d", "۱ هفته"),
    ("30d", "۱ ماه"),
    ("90d", "۳ ماه"),
    ("all", "کل تاریخچه"),
)
CHART_STYLE_PILLS_FA: tuple[tuple[str, str], ...] = (
    ("candle", "کندل‌استیک"),
    ("hollow", "کندل توخالی"),
    ("heikin", "هیکین‌آشی"),
    ("area", "خطی / ناحیه‌ای"),
    ("ohlc", "میله‌ای OHLC"),
)
CHART_INDICATOR_PILLS_FA: tuple[tuple[str, str, bool], ...] = (
    ("ema", "EMA 20/50", True),
    ("ema200", "EMA 200", False),
    ("vwap", "VWAP", False),
    ("bb", "بولینگر ۲۰", False),
    ("rsi", "RSI 14", False),
    ("macd", "MACD", False),
    ("volume", "حجم", True),
    ("overlay", "هم‌پوشانی", True),
    ("forecast", "پیش‌بینی مدل", True),
)

CHART_DEFAULT_TIMEFRAME = "5m"
CHART_DEFAULT_RANGE = "3d"
CHART_DEFAULT_STYLE = "candle"
CHART_LAYOUT_CODES: tuple[str, ...] = tuple(code for code, _ in CHART_LAYOUT_MODES)
CHART_TIMEFRAME_CODES: tuple[str, ...] = tuple(
    code for code in CHART_TIMEFRAME_PILLS_FA if code[0] in CHART_TIMEFRAME_SECONDS
)
CHART_RANGE_CODES: tuple[str, ...] = tuple(
    code for code in CHART_RANGE_PILLS_FA if code[0] in CHART_RANGE_SECONDS
)
CHART_STYLE_CODES: tuple[str, ...] = tuple(code for code, _ in CHART_STYLE_PILLS_FA)
CHART_ABSHODEH_SERIES_CODES: tuple[str, ...] = tuple(
    code
    for code, spec in CHART_SERIES_SPECS.items()
    if spec["family"] == "ABSHODEH" and not spec["synthetic"]
)
CHART_HERAT_SERIES_CODES: tuple[str, ...] = tuple(
    code
    for code, spec in CHART_SERIES_SPECS.items()
    if spec["family"] == "HERAT" and not spec["synthetic"]
)

assert CHART_ABSHODEH_DEFAULT_SERIES in CHART_ABSHODEH_SERIES_CODES
assert CHART_HERAT_DEFAULT_SERIES in CHART_HERAT_SERIES_CODES


def _render_workspace_chart_pills(state: dict[str, Any]) -> str:
    """Live summary pills rendered inside Tab 3's button."""

    intel = _gold_intel_mapping(state.get("private_gold_intelligence"))
    fair = _gold_intel_mapping(intel.get("fair_value"))
    settlements = _gold_intel_mapping(state.get("settlements"))
    pills: list[str] = []
    abshodeh_last = fair.get("nowcast_fair_price_toman")
    if abshodeh_last is None:
        for settlement in ("TOMORROW", "CASH"):
            book = _gold_intel_mapping(settlements.get(settlement))
            inputs = _gold_intel_mapping(book.get("inputs"))
            melted = _gold_intel_mapping(inputs.get("melted_gold"))
            if melted.get("latest_price") is not None:
                abshodeh_last = melted.get("latest_price")
                break
    if abshodeh_last is not None:
        pills.append(
            "<span class='workspace-pill'>آب‌شده: "
            f"{_gold_intel_toman(abshodeh_last)} تومان</span>"
        )
    herat_last = None
    for settlement in ("TOMORROW", "CASH"):
        book = _gold_intel_mapping(settlements.get(settlement))
        inputs = _gold_intel_mapping(book.get("inputs"))
        usd = _gold_intel_mapping(inputs.get("usd"))
        if usd.get("latest_price") is not None:
            herat_last = usd.get("latest_price")
            break
    if herat_last is not None:
        pills.append(
            "<span class='workspace-pill'>هرات: "
            f"{_gold_intel_toman(herat_last)} تومان</span>"
        )
    if not pills:
        return ""
    return f"<span class='workspace-tab-pills'>{''.join(pills)}</span>"


BUBBLE_SHADOW_WORKSPACE_TITLE_FA = "تایم‌لاین پیش‌بینی حباب (Shadow)"
BUBBLE_SHADOW_WORKSPACE_META_FA = (
    "مقایسه حباب پیش‌بینی‌شده و حباب واقعی در ۴۸ ساعت گذشته · فقط خواندنی"
)


def _render_workspace_bubble_shadow_pills(
    ledger_path: Path | None = None,
) -> str:
    summary = load_bubble_shadow_tab_pills(ledger_path)
    if not summary or not summary.get("available"):
        return (
            "<span class='workspace-tab-pills'>"
            "<span class='workspace-pill'>آزمایشگاهی · خواندنی</span>"
            "</span>"
        )
    pills = [
        "<span class='workspace-pill'>حباب ۳۰د بعدی: "
        f"{_gold_intel_toman(summary.get('pred_bubble_toman'))} تومان</span>",
        f"<span class='workspace-pill'>۴۸ ساعته: {int(summary.get('matured_48h') or 0)} تسویه</span>",
    ]
    return f"<span class='workspace-tab-pills'>{''.join(pills)}</span>"


def _derive_offer_rent_time_v2_path(bubble_shadow_path: str) -> str:
    """Derive the prefix-preserving /offer-rent-time-v2-10d link from bubble_shadow_path."""

    cleaned = (bubble_shadow_path or "").rstrip("/")
    if cleaned.endswith("/bubble-shadow"):
        prefix = cleaned[: -len("/bubble-shadow")]
        return (prefix or "") + "/offer-rent-time-v2-10d"
    return "/offer-rent-time-v2-10d"


def _derive_offer_rent_time_v3_gpu_path(bubble_shadow_path: str) -> str:
    """Derive the prefix-preserving /offer-rent-time-v3-gpu-10d link from bubble_shadow_path."""

    cleaned = (bubble_shadow_path or "").rstrip("/")
    if cleaned.endswith("/bubble-shadow"):
        prefix = cleaned[: -len("/bubble-shadow")]
        return (prefix or "") + "/offer-rent-time-v3-gpu-10d"
    return "/offer-rent-time-v3-gpu-10d"


def _derive_herat_ta_v2_path(bubble_shadow_path: str) -> str:
    """Derive the prefix-preserving /herat-ta-v2-10d link from bubble_shadow_path."""

    cleaned = (bubble_shadow_path or "").rstrip("/")
    if cleaned.endswith("/bubble-shadow"):
        prefix = cleaned[: -len("/bubble-shadow")]
        return (prefix or "") + "/herat-ta-v2-10d"
    return "/herat-ta-v2-10d"


def _derive_pod_scenarios_path(bubble_shadow_path: str) -> str:
    """Derive the prefix-preserving /pod-scenarios link from bubble_shadow_path."""

    cleaned = (bubble_shadow_path or "").rstrip("/")
    if cleaned.endswith("/bubble-shadow"):
        prefix = cleaned[: -len("/bubble-shadow")]
        return (prefix or "") + "/pod-scenarios"
    return "/pod-scenarios"


def render_bubble_shadow_panel(
    *,
    bubble_shadow_path: str = "/bubble-shadow",
    bubble_shadow_data_path: str = "/bubble-shadow/data.json",
    offer_rent_time_v2_path: str | None = None,
    offer_rent_time_v3_gpu_path: str | None = None,
    herat_ta_v2_path: str | None = None,
    autostart: bool = False,
) -> str:
    """Render the HTML shell for the read-only 48h Bubble Shadow timeline tab."""

    resolved_v2_path = offer_rent_time_v2_path or _derive_offer_rent_time_v2_path(
        bubble_shadow_path
    )
    resolved_v3_gpu_path = (
        offer_rent_time_v3_gpu_path
        or _derive_offer_rent_time_v3_gpu_path(bubble_shadow_path)
    )
    resolved_herat_ta_v2_path = (
        herat_ta_v2_path or _derive_herat_ta_v2_path(bubble_shadow_path)
    )
    resolved_pod_scenarios_path = _derive_pod_scenarios_path(bubble_shadow_path)
    return (
        f'<section id="bubble-shadow-studio" class="bs-shell"'
        f' data-bubble-shadow-path="{html.escape(bubble_shadow_path)}"'
        f' data-bubble-shadow-data-path="{html.escape(bubble_shadow_data_path)}"'
        f' data-bubble-shadow-autostart="{"1" if autostart else "0"}"'
        ' aria-label="تایم‌لاین ۴۸ ساعته پیش‌بینی حباب Shadow">'
        '  <div class="bs-banner surface-panel">'
        '    <div>'
        '      <span class="section-kicker">آزمایشگاه حباب Phase 2C · ۱۰۰٪ خواندنی (بدون اثر بر ربات تولید)</span>'
        '      <h2 id="bs-timeline-heading">تایم‌لاین ۲ روزه (۴۸ ساعت): مقایسه هم‌زمان تمام مدل‌ها در کنار قیمت واقعی</h2>'
        '    </div>'
        '    <div class="bs-banner-meta">'
        '      <span class="bs-badge bs-badge-iso" id="bs-bundle-pill">باندل فعال: در حال بارگذاری...</span>'
        '      <span class="bs-badge" id="bs-promo-pill">وضعیت: پایش زنده</span>'
        '      <span class="bs-badge" id="bs-sync-pill">آخرین تیک: —</span>'
        f'      <a class="bs-btn bs-btn-v2-link" id="bs-v2-10d-link" href="{html.escape(resolved_v2_path)}" target="_blank" rel="noopener">مقایسه ۱۰روزه همه ۲۲ مدل (با RentTime V2) ↗</a>'
        f'      <a class="bs-btn bs-btn-v2-link" id="bs-v3-gpu-10d-link" href="{html.escape(resolved_v3_gpu_path)}" target="_blank" rel="noopener">مقایسه GPU در برابر CPU (۱۰روزه) ↗</a>'
        f'      <a class="bs-btn bs-btn-v2-link" id="bs-herat-ta-v2-10d-link" href="{html.escape(resolved_herat_ta_v2_path)}" target="_blank" rel="noopener">الگوهای هرات + تکنیکال V2 (۱۰روزه) ↗</a>'
        f'      <a class="bs-btn bs-btn-v2-link" id="bs-pod-scenarios-link" href="{html.escape(resolved_pod_scenarios_path)}" target="_blank" rel="noopener">اتاق فرمان پادها و سناریوها ↗</a>'
        '    </div>'
        '  </div>'
        '  <section class="bs-comp-panel surface-panel" id="bs-complementary-panel" hidden>'
        '    <div class="bs-comp-head">'
        '      <div>'
        '        <span class="section-kicker">خروجی نهایی ترکیبی (پیشنهادی)</span>'
        '        <h3>موتور مکمل Shadow · ترکیب حباب با تحلیل تکنیکال هرات و اونس</h3>'
        '        <p class="bs-comp-subtitle">جمع‌بندی نهایی قیمت هدف آب‌شده از هر دو موتور سایه (فقط-خواندنی؛ افق‌های ۶۰ دقیقه و ۴ ساعت)</p>'
        '      </div>'
        '      <span class="bs-badge bs-badge-iso" id="bs-comp-updated">در حال بارگذاری...</span>'
        '    </div>'
        '    <div class="bs-comp-joint-cards" id="bs-comp-joint-cards"></div>'
        '    <div class="bs-comp-scoreboard" id="bs-comp-scoreboard"></div>'
        '  </section>'
        '  <div class="bs-toolbar surface-panel">'
        '    <div class="bs-tool-group">'
        '      <span class="bs-tool-label">افق پیش‌بینی:</span>'
        '      <div class="bs-btn-row" id="bs-horizon-btns">'
        '        <button type="button" class="bs-btn" data-bs-horizon="30m">۳۰ دقیقه</button>'
        '        <button type="button" class="bs-btn" data-bs-horizon="45m">۴۵ دقیقه</button>'
        '        <button type="button" class="bs-btn is-active" data-bs-horizon="60m">۶۰ دقیقه <i class="bs-horizon-joint" title="دارای خروجی ترکیبی"></i></button>'
        '        <button type="button" class="bs-btn" data-bs-horizon="90m">۹۰ دقیقه</button>'
        '        <button type="button" class="bs-btn" data-bs-horizon="120m">۲ ساعت</button>'
        '        <button type="button" class="bs-btn" data-bs-horizon="240m">۴ ساعت <i class="bs-horizon-joint" title="دارای خروجی ترکیبی"></i></button>'
        '        <button type="button" class="bs-btn" data-bs-horizon="300m">۵ ساعت</button>'
        '      </div>'
        '    </div>'
        '    <div class="bs-tool-group">'
        '      <span class="bs-tool-label">بازه تایم‌لاین:</span>'
        '      <div class="bs-btn-row" id="bs-hours-btns">'
        '        <button type="button" class="bs-btn" data-bs-hours="24">۲۴ ساعت</button>'
        '        <button type="button" class="bs-btn is-active" data-bs-hours="48">۴۸ ساعت (۲ روز)</button>'
        '        <button type="button" class="bs-btn" data-bs-hours="168">۷ روز</button>'
        '      </div>'
        '    </div>'
        '    <div class="bs-tool-group bs-tool-right">'
        '      <label class="bs-tool-label" for="bs-model-select">مدل اصلی جدول/کارت:</label>'
        '      <select id="bs-model-select" class="bs-select">'
        '        <option value="regime_ensemble_v2" selected>مدل ترکیبی نهایی (Phase 2C)</option>'
        '        <option value="offer_seq_hybrid">شبکه عصبی توالی آفرها (Offer-Seq)</option>'
        '        <option value="lgbm_spreads_plus_patterns">LightGBM + الگوها</option>'
        '        <option value="lgbm_quote_spreads">LightGBM اسپرد و آفر</option>'
        '        <option value="granite_ttm_finetuned">Granite TTM شبانه</option>'
        '        <option value="past_state">تعادل گذشته (past_state)</option>'
        '      </select>'
        '      <button type="button" class="bs-btn bs-btn-refresh" id="bs-refresh-btn">به‌روزرسانی</button>'
        '    </div>'
        '  </div>'
        '  <div class="bs-kpis" id="bs-kpis">'
        '    <div class="bs-kpi"><span class="bs-kpi-lbl">حباب فعلی بازار</span><strong class="bs-kpi-val" id="bs-kpi-now">—</strong><small class="bs-kpi-sub" id="bs-kpi-now-sub">—</small></div>'
        '    <div class="bs-kpi"><span class="bs-kpi-lbl">حباب پیش‌بینی‌شده (n تومان)</span><strong class="bs-kpi-val" id="bs-kpi-pred">—</strong><small class="bs-kpi-sub" id="bs-kpi-pred-sub">—</small></div>'
        '    <div class="bs-kpi"><span class="bs-kpi-lbl">میانگین خطای ۴۸ ساعته (MAE)</span><strong class="bs-kpi-val" id="bs-kpi-mae">—</strong><small class="bs-kpi-sub" id="bs-kpi-mae-sub">—</small></div>'
        '    <div class="bs-kpi"><span class="bs-kpi-lbl">پوشش و تسویه تایم‌لاین</span><strong class="bs-kpi-val" id="bs-kpi-cov">—</strong><small class="bs-kpi-sub" id="bs-kpi-cov-sub">—</small></div>'
        '  </div>'
        '  <div class="bs-chart-panel surface-panel">'
        '    <div class="bs-chart-head">'
        '      <div class="bs-chart-mode-row">'
        '        <span class="bs-tool-label">نمای نمودار:</span>'
        '        <div class="bs-btn-row" id="bs-chart-mode-btns">'
        '          <button type="button" class="bs-btn is-active" data-bs-chart-mode="joint_price">قیمت آبشده (همه مدل‌ها + واقعی)</button>'
        '          <button type="button" class="bs-btn" data-bs-chart-mode="joint_delta">تغییر مورد انتظار (تومان نسبت به لحظه ثبت)</button>'
        '          <button type="button" class="bs-btn" data-bs-chart-mode="bubble">حباب (پیش‌بینی n در برابر واقعی x)</button>'
        '        </div>'
        '      </div>'
        '      <div class="bs-legend" id="bs-chart-legend">'
        '        <span><i class="bs-dot bs-dot-act"></i>قیمت واقعی آبشده (کلوز کندل ۵د)</span>'
        '      </div>'
        '      <span class="bs-chart-note" id="bs-chart-note">روی نمودار حرکت کنید تا مقدار همه مدل‌ها و قیمت واقعی در هر ساعت مقایسه شود.</span>'
        '    </div>'
        '    <div class="bs-series-controls" id="bs-series-controls">'
        '      <div class="bs-series-toolbar">'
        '        <span class="bs-tool-label">مدل‌های روی نمودار (کلیک = محو / روشن بدون حذف):</span>'
        '        <div class="bs-series-toolbar-actions">'
        '          <div class="bs-btn-row" id="bs-fade-mode-btns">'
        '            <button type="button" class="bs-btn is-active" data-bs-fade-mode="hide">محو کامل (۰٪)</button>'
        '            <button type="button" class="bs-btn" data-bs-fade-mode="ghost">شبح کم‌رنگ (۱۵٪)</button>'
        '          </div>'
        '          <div class="bs-btn-row" id="bs-series-preset-btns">'
        '            <button type="button" class="bs-btn is-active" data-bs-series-preset="all">نمایش همه</button>'
        '            <button type="button" class="bs-btn" data-bs-series-preset="only_primary">فقط مدل اصلی</button>'
        '            <button type="button" class="bs-btn" data-bs-series-preset="only_actual">محو همه (به‌جز واقعی)</button>'
        '          </div>'
        '        </div>'
        '      </div>'
        '      <div class="bs-model-pills" id="bs-model-pills" role="group" aria-label="محو یا نمایش هر مدل روی نمودار"></div>'
        '    </div>'
        '    <div class="bs-hud bs-hud-bar" id="bs-hud"></div>'
        '    <div class="bs-canvas-wrap" id="bs-canvas-wrap">'
        '      <canvas id="bs-timeline-canvas" aria-label="نمودار تایم‌لاین پیش‌بینی ترکیبی و حباب"></canvas>'
        '      <div class="bs-empty" id="bs-empty" hidden>در حال دریافت داده‌های تایم‌لاین...</div>'
        '    </div>'
        '    <div class="bs-upcoming-strip" id="bs-upcoming-strip" hidden></div>'
        '  </div>'
        '  <section class="bs-chart-panel bs-pod-chart-panel surface-panel" id="bs-pod-chart-panel">'
        '    <div class="bs-pod-panel-top">'
        '      <div>'
        '        <span class="section-kicker">معماری مایکروسرویسی پادها (V2) · نمودار مقایسه مجزا</span>'
        '        <h3>نمودار مقایسه مدل‌های پاد و متا-روتر V2 در کنار قیمت واقعی</h3>'
        '      </div>'
        '      <div class="bs-pod-summary-badges" id="bs-pod-summary-badges">'
        '        <span class="bs-badge">در حال بارگذاری داده پادها...</span>'
        '      </div>'
        '    </div>'
        '    <div class="bs-chart-head">'
        '      <div class="bs-chart-mode-row">'
        '        <span class="bs-tool-label">افق پاد:</span>'
        '        <div class="bs-btn-row" id="bs-pod-horizon-btns">'
        '          <button type="button" class="bs-btn" data-bs-pod-horizon="30m">۳۰ دقیقه</button>'
        '          <button type="button" class="bs-btn is-active" data-bs-pod-horizon="60m">۶۰ دقیقه</button>'
        '          <button type="button" class="bs-btn" data-bs-pod-horizon="240m">۴ ساعت</button>'
        '        </div>'
        '        <span class="bs-tool-label" style="margin-inline-start:6px;">نمای نمودار پادها:</span>'
        '        <div class="bs-btn-row" id="bs-pod-mode-btns">'
        '          <button type="button" class="bs-btn is-active" data-bs-pod-mode="price">قیمت آبشده (پادها + متا V2 + واقعی)</button>'
        '          <button type="button" class="bs-btn" data-bs-pod-mode="delta">تغییر مورد انتظار (تومان)</button>'
        '          <button type="button" class="bs-btn" data-bs-pod-mode="spread_vs_meta">اختلاف هر پاد با متا V2 (تشخیص واگرایی)</button>'
        '        </div>'
        '      </div>'
        '      <div class="bs-legend" id="bs-pod-chart-legend">'
        '        <span><i class="bs-dot bs-dot-act"></i>قیمت واقعی آبشده (کلوز کندل ۵د)</span>'
        '      </div>'
        '      <span class="bs-chart-note" id="bs-pod-chart-note">برای تشخیص اختلاف دقیق بین پادها از نمای «اختلاف هر پاد با متا V2» استفاده کنید.</span>'
        '    </div>'
        '    <div class="bs-series-controls" id="bs-pod-series-controls">'
        '      <div class="bs-series-toolbar">'
        '        <span class="bs-tool-label">پادهای روی نمودار (کلیک = محو / روشن):</span>'
        '        <div class="bs-series-toolbar-actions">'
        '          <div class="bs-btn-row" id="bs-pod-fade-mode-btns">'
        '            <button type="button" class="bs-btn is-active" data-bs-pod-fade="hide">محو کامل (۰٪)</button>'
        '            <button type="button" class="bs-btn" data-bs-pod-fade="ghost">شبح کم‌رنگ (۱۵٪)</button>'
        '          </div>'
        '          <div class="bs-btn-row" id="bs-pod-preset-btns">'
        '            <button type="button" class="bs-btn is-active" data-bs-pod-preset="specialists">متا V2 + ۷ پاد تخصصی</button>'
        '            <button type="button" class="bs-btn" data-bs-pod-preset="ab_news">مقایسه با/بدون اخبار</button>'
        '            <button type="button" class="bs-btn" data-bs-pod-preset="paths">مسیر حباب و دلار</button>'
        '            <button type="button" class="bs-btn" data-bs-pod-preset="all">نمایش همه</button>'
        '            <button type="button" class="bs-btn" data-bs-pod-preset="only_meta">فقط متا V2</button>'
        '          </div>'
        '        </div>'
        '      </div>'
        '      <div class="bs-model-pills" id="bs-pod-model-pills" role="group" aria-label="محو یا نمایش هر پاد روی نمودار"></div>'
        '    </div>'
        '    <div class="bs-hud bs-hud-bar" id="bs-pod-hud"></div>'
        '    <div class="bs-canvas-wrap" id="bs-pod-canvas-wrap">'
        '      <canvas id="bs-pod-timeline-canvas" aria-label="نمودار تایم‌لاین مقایسه مدل‌های پاد"></canvas>'
        '      <div class="bs-empty" id="bs-pod-empty" hidden>هنوز داده‌ای از سرویس پادها ثبت نشده است.</div>'
        '    </div>'
        '  </section>'
        '  <section class="bs-chart-panel bs-pod-v3-chart-panel surface-panel" id="bs-pod-v3-chart-panel">'
        '    <div class="bs-pod-panel-top">'
        '      <div>'
        '        <span class="section-kicker">معماری پادها V3.1 (سه میز تخصصی + مغز مرکزی کالیبره‌شده) · نمودار مقایسه مجزا</span>'
        '        <h3>نمودار مقایسه معماری V3.1 (هسته کوانت ۴A، کمیته ۴B و ۳ میز) در کنار قیمت واقعی</h3>'
        '      </div>'
        '      <div class="bs-pod-v3-summary-badges" id="bs-pod-v3-summary-badges">'
        '        <span class="bs-badge">در حال بارگذاری داده V3.1...</span>'
        '      </div>'
        '    </div>'
        '    <div class="bs-chart-head">'
        '      <div class="bs-chart-mode-row">'
        '        <span class="bs-tool-label">افق V3.1:</span>'
        '        <div class="bs-btn-row" id="bs-pod-v3-horizon-btns">'
        '          <button type="button" class="bs-btn" data-bs-pod-v3-horizon="30m">۳۰ دقیقه</button>'
        '          <button type="button" class="bs-btn is-active" data-bs-pod-v3-horizon="60m">۶۰ دقیقه</button>'
        '          <button type="button" class="bs-btn" data-bs-pod-v3-horizon="240m">۴ ساعت</button>'
        '        </div>'
        '        <span class="bs-tool-label" style="margin-inline-start:6px;">نمای نمودار V3.1:</span>'
        '        <div class="bs-btn-row" id="bs-pod-v3-mode-btns">'
        '          <button type="button" class="bs-btn is-active" data-bs-pod-v3-mode="price">قیمت آبشده (V3.1 + باند ۸۰٪ + واقعی)</button>'
        '          <button type="button" class="bs-btn" data-bs-pod-v3-mode="delta">تغییر مورد انتظار (تومان)</button>'
        '          <button type="button" class="bs-btn" data-bs-pod-v3-mode="spread_vs_v3">اختلاف با هسته V3.1 (مقایسه با V2 و میزها)</button>'
        '        </div>'
        '      </div>'
        '      <div class="bs-legend" id="bs-pod-v3-chart-legend">'
        '        <span><i class="bs-dot bs-dot-act"></i>قیمت واقعی آبشده (کلوز کندل ۵د)</span>'
        '      </div>'
        '      <span class="bs-chart-note" id="bs-pod-v3-chart-note">باند بنفش = بازه اطمینان P10..P90 هسته کوانت V3.1 · با کلیدهای پیش‌تنظیم زیر می‌توانید V3.1 را با V2 و P2 مقایسه کنید.</span>'
        '    </div>'
        '    <div class="bs-series-controls" id="bs-pod-v3-series-controls">'
        '      <div class="bs-series-toolbar">'
        '        <span class="bs-tool-label">اجزای روی نمودار V3.1 (کلیک = محو / روشن):</span>'
        '        <div class="bs-series-toolbar-actions">'
        '          <div class="bs-btn-row" id="bs-pod-v3-fade-mode-btns">'
        '            <button type="button" class="bs-btn is-active" data-bs-pod-v3-fade="hide">محو کامل (۰٪)</button>'
        '            <button type="button" class="bs-btn" data-bs-pod-v3-fade="ghost">شبح کم‌رنگ (۱۵٪)</button>'
        '          </div>'
        '          <div class="bs-btn-row" id="bs-pod-v3-preset-btns">'
        '            <button type="button" class="bs-btn is-active" data-bs-pod-v3-preset="core_desks">هسته V3.1 + ۳ میز</button>'
        '            <button type="button" class="bs-btn" data-bs-pod-v3-preset="vs_v2_p2">مقایسه V3.1 با V2 و P2</button>'
        '            <button type="button" class="bs-btn" data-bs-pod-v3-preset="committee_4b">کمیته ۴B (۳ ایجنت)</button>'
        '            <button type="button" class="bs-btn" data-bs-pod-v3-preset="only_v3">فقط هسته V3.1</button>'
        '            <button type="button" class="bs-btn" data-bs-pod-v3-preset="all">نمایش همه</button>'
        '          </div>'
        '        </div>'
        '      </div>'
        '      <div class="bs-model-pills" id="bs-pod-v3-model-pills" role="group" aria-label="محو یا نمایش اجزای V3.1 روی نمودار"></div>'
        '    </div>'
        '    <div class="bs-hud bs-hud-bar" id="bs-pod-v3-hud"></div>'
        '    <div class="bs-canvas-wrap" id="bs-pod-v3-canvas-wrap">'
        '      <canvas id="bs-pod-v3-timeline-canvas" aria-label="نمودار تایم‌لاین معماری پادها V3.1"></canvas>'
        '      <div class="bs-empty" id="bs-pod-v3-empty" hidden>هنوز داده‌ای از معماری V3.1 ثبت نشده است.</div>'
        '    </div>'
        '  </section>'
        '  <section class="bs-chart-panel bs-pod-v32-chart-panel surface-panel" id="bs-pod-v32-chart-panel">'
        '    <div class="bs-pod-panel-top">'
        '      <div>'
        '        <span class="section-kicker">سوک ایزوله Pod V3.2 (شادو رانر مستقل) · نمودار مقایسه مجزا</span>'
        '        <h3>نمودار تایم‌لاین Pod V3.2 در برابر V3.1 و بیس‌لاین‌ها (بدون تماس با چارت‌های ۱ تا ۳)</h3>'
        '      </div>'
        '      <div class="bs-pod-v32-summary-badges" id="bs-pod-v32-summary-badges">'
        '        <span class="bs-badge">در حال بارگذاری داده V3.2...</span>'
        '      </div>'
        '    </div>'
        '    <div class="bs-chart-head">'
        '      <div class="bs-chart-mode-row">'
        '        <span class="bs-tool-label">افق V3.2:</span>'
        '        <div class="bs-btn-row" id="bs-pod-v32-horizon-btns">'
        '          <button type="button" class="bs-btn" data-bs-pod-v32-horizon="30m">۳۰ دقیقه</button>'
        '          <button type="button" class="bs-btn is-active" data-bs-pod-v32-horizon="60m">۶۰ دقیقه</button>'
        '          <button type="button" class="bs-btn" data-bs-pod-v32-horizon="240m">۴ ساعت</button>'
        '        </div>'
        '        <span class="bs-tool-label" style="margin-inline-start:6px;">نمای نمودار V3.2:</span>'
        '        <div class="bs-btn-row" id="bs-pod-v32-mode-btns">'
        '          <button type="button" class="bs-btn is-active" data-bs-pod-v32-mode="price">قیمت آبشده (V3.2 + باند ۸۰٪ + واقعی)</button>'
        '          <button type="button" class="bs-btn" data-bs-pod-v32-mode="delta">تغییر مورد انتظار (تومان)</button>'
        '          <button type="button" class="bs-btn" data-bs-pod-v32-mode="spread_vs_v32">اختلاف با V3.2 (مقایسه با V3.1 و بیس‌لاین‌ها)</button>'
        '        </div>'
        '      </div>'
        '      <div class="bs-legend" id="bs-pod-v32-chart-legend">'
        '        <span><i class="bs-dot bs-dot-act"></i>قیمت واقعی آبشده (کلوز کندل ۵د)</span>'
        '      </div>'
        '      <span class="bs-chart-note" id="bs-pod-v32-chart-note">باند سبزآبی = بازه اطمینان P10..P90 مدل V3.2 · تنها تسویه EXACT وارد متریک می‌شود.</span>'
        '    </div>'
        '    <div class="bs-series-controls" id="bs-pod-v32-series-controls">'
        '      <div class="bs-series-toolbar">'
        '        <span class="bs-tool-label">اجزای روی نمودار V3.2 (کلیک = محو / روشن):</span>'
        '        <div class="bs-series-toolbar-actions">'
        '          <div class="bs-btn-row" id="bs-pod-v32-fade-mode-btns">'
        '            <button type="button" class="bs-btn is-active" data-bs-pod-v32-fade="hide">محو کامل (۰٪)</button>'
        '            <button type="button" class="bs-btn" data-bs-pod-v32-fade="ghost">شبح کم‌رنگ (۱۵٪)</button>'
        '          </div>'
        '          <div class="bs-btn-row" id="bs-pod-v32-preset-btns">'
        '            <button type="button" class="bs-btn is-active" data-bs-pod-v32-preset="v32_vs_baselines">V3.2 + V3.1 + بیس‌لاین‌ها</button>'
        '            <button type="button" class="bs-btn" data-bs-pod-v32-preset="ablations">حذف تدریجی (Ablations)</button>'
        '            <button type="button" class="bs-btn" data-bs-pod-v32-preset="only_v32">فقط V3.2</button>'
        '            <button type="button" class="bs-btn" data-bs-pod-v32-preset="all">نمایش همه</button>'
        '          </div>'
        '        </div>'
        '      </div>'
        '      <div class="bs-model-pills" id="bs-pod-v32-model-pills" role="group" aria-label="محو یا نمایش اجزای V3.2 روی نمودار"></div>'
        '    </div>'
        '    <div class="bs-hud bs-hud-bar" id="bs-pod-v32-hud"></div>'
        '    <div class="bs-canvas-wrap" id="bs-pod-v32-canvas-wrap">'
        '      <canvas id="bs-pod-v32-timeline-canvas" aria-label="نمودار تایم‌لاین سوک Pod V3.2"></canvas>'
        '      <div class="bs-empty" id="bs-pod-v32-empty" hidden>هنوز داده‌ای از سوک Pod V3.2 ثبت نشده است.</div>'
        '    </div>'
        '  </section>'
        '  <div class="bs-grid-two">'
        '    <div class="bs-table-panel surface-panel">'
        '      <div class="bs-table-head">'
        '        <div>'
        '          <span class="section-kicker">جدول ساعتی تایم‌لاین</span>'
        '          <h3>گزارش نقطه به نقطه ۴۸ ساعته (جدیدترین در بالا)</h3>'
        '        </div>'
        '        <div class="bs-btn-row" id="bs-filter-btns">'
        '          <button type="button" class="bs-btn is-active" data-bs-filter="all">همه</button>'
        '          <button type="button" class="bs-btn" data-bs-filter="matured">تسویه‌شده</button>'
        '          <button type="button" class="bs-btn" data-bs-filter="pending">در انتظار</button>'
        '        </div>'
        '      </div>'
        '      <div class="table-wrap bs-scroll-table">'
        '        <table>'
        '          <thead>'
        '            <tr>'
        '              <th>ساعت هدف (تحقق)</th>'
        '              <th>ثبت پیش‌بینی</th>'
        '              <th>قیمت آبشده همان زمان</th>'
        '              <th>حباب پیش‌بینی‌شده (n تومان)</th>'
        '              <th>حباب واقعی همان زمان (x تومان)</th>'
        '              <th>اختلاف (واقعیت − پیش‌بینی)</th>'
        '              <th>وضعیت / جهت</th>'
        '            </tr>'
        '          </thead>'
        '          <tbody id="bs-timeline-tbody"></tbody>'
        '        </table>'
        '      </div>'
        '    </div>'
        '    <div class="bs-horizons-panel surface-panel">'
        '      <div class="bs-table-head">'
        '        <div>'
        '          <span class="section-kicker">چشم‌انداز چندافقی لحظه جاری</span>'
        '          <h3>پیش‌بینی ۷ افق زنده (۳۰ دقیقه تا ۵ ساعت)</h3>'
        '        </div>'
        '      </div>'
        '      <div class="table-wrap">'
        '        <table>'
        '          <thead>'
        '            <tr>'
        '              <th>افق</th>'
        '              <th>ساعت هدف</th>'
        '              <th>حباب پیش‌بینی (n تومان)</th>'
        '              <th>تغییر مورد انتظار</th>'
        '              <th>توالی آفرها (Offer-Seq)</th>'
        '              <th>احتمال جهت</th>'
        '            </tr>'
        '          </thead>'
        '          <tbody id="bs-horizons-tbody"></tbody>'
        '        </table>'
        '      </div>'
        '    </div>'
        '  </div>'
        '  <section class="bs-comp-panel bs-comp-details surface-panel" id="bs-comp-details-panel" hidden>'
        '    <div class="bs-comp-head">'
        '      <div>'
        '        <span class="section-kicker">جزئیات موتور مکمل</span>'
        '        <h3>تحلیل تکنیکال سه‌دارایی و تاریخچه پیش‌بینی‌های ترکیبی</h3>'
        '      </div>'
        '    </div>'
        '    <div class="bs-comp-asset-cards" id="bs-comp-asset-cards"></div>'
        '    <div class="table-wrap bs-scroll-table">'
        '      <table>'
        '        <thead>'
        '          <tr>'
        '            <th>ثبت پیش‌بینی</th>'
        '            <th>افق</th>'
        '            <th>ساعت هدف</th>'
        '            <th>حباب‌تنها (تومان)</th>'
        '            <th>پیش‌بینی ترکیبی (تومان)</th>'
        '            <th>قیمت واقعی (تومان)</th>'
        '            <th>هم‌سویی</th>'
        '            <th>گیت ریسک</th>'
        '            <th>وضعیت / مقایسه خطا</th>'
        '          </tr>'
        '        </thead>'
        '        <tbody id="bs-joint-tbody"></tbody>'
        '      </table>'
        '    </div>'
        '  </section>'
        '</section>'
    )


def _chart_query_value(params: object, name: str, default: str = "") -> str:
    """Read one query-string value defensively from ``parse_qs`` output."""

    if not isinstance(params, dict):
        return default
    values = params.get(name)
    if isinstance(values, (list, tuple)):
        value = values[0] if values else default
    else:
        value = values if values is not None else default
    text = str(value or "").strip()
    return text or default


def normalize_chart_query_params(params: object = None) -> dict[str, str]:
    """Clamp dashboard chart query parameters onto the engine's whitelist."""

    mode = _chart_query_value(params, "mode", "dual").lower()
    if mode not in CHART_LAYOUT_CODES:
        mode = "dual"
    timeframe = _chart_query_value(params, "tf", CHART_DEFAULT_TIMEFRAME).lower()
    if timeframe not in CHART_TIMEFRAME_SECONDS:
        timeframe = CHART_DEFAULT_TIMEFRAME
    range_code = _chart_query_value(params, "range", CHART_DEFAULT_RANGE).lower()
    if range_code not in CHART_RANGE_SECONDS:
        range_code = CHART_DEFAULT_RANGE
    abshodeh_series = _chart_query_value(
        params, "abshodeh_series", CHART_ABSHODEH_DEFAULT_SERIES
    ).upper()
    if abshodeh_series not in CHART_ABSHODEH_SERIES_CODES:
        abshodeh_series = CHART_ABSHODEH_DEFAULT_SERIES
    herat_series = _chart_query_value(
        params, "herat_series", CHART_HERAT_DEFAULT_SERIES
    ).upper()
    if herat_series not in CHART_HERAT_SERIES_CODES:
        herat_series = CHART_HERAT_DEFAULT_SERIES
    abshodeh_overlay = _chart_query_value(
        params, "abshodeh_overlay", CHART_ABSHODEH_DEFAULT_OVERLAY
    ).upper()
    if abshodeh_overlay not in CHART_OVERLAY_CODES:
        abshodeh_overlay = CHART_ABSHODEH_DEFAULT_OVERLAY
    if abshodeh_overlay == abshodeh_series:
        abshodeh_overlay = CHART_OVERLAY_NONE
    herat_overlay = _chart_query_value(
        params, "herat_overlay", CHART_HERAT_DEFAULT_OVERLAY
    ).upper()
    if herat_overlay not in CHART_OVERLAY_CODES:
        herat_overlay = CHART_HERAT_DEFAULT_OVERLAY
    if herat_overlay == herat_series:
        herat_overlay = CHART_OVERLAY_NONE
    return {
        "mode": mode,
        "tf": timeframe,
        "range": range_code,
        "abshodeh_series": abshodeh_series,
        "herat_series": herat_series,
        "abshodeh_overlay": abshodeh_overlay,
        "herat_overlay": herat_overlay,
    }


CHARTS_DATA_CACHE_MAX_ENTRIES = 64
CHARTS_DATA_CACHE_TTL_SECONDS = 8.0
_CHARTS_DATA_CACHE: dict[tuple[Any, ...], tuple[float, dict[str, Any]]] = {}
_CHARTS_DATA_CACHE_LOCK = threading.Lock()


def _charts_file_signature(path: Path | str | None) -> tuple[int, int]:
    """``(mtime_ns, size)`` — changes whenever the store is rewritten.

    A zero-byte ``-wal`` (SQLite creates one when a WAL store is opened
    read-only) carries no data and is reported as ``(0, 0)`` so that merely
    *reading* the store can never invalidate a fresh cache entry.
    """

    if path is None:
        return (0, 0)
    try:
        info = Path(path).stat()
    except OSError:
        return (0, 0)
    size = int(info.st_size)
    if size <= 0:
        return (0, 0)
    return (int(info.st_mtime_ns), size)


def _charts_data_cache_key(
    normalized: dict[str, str],
    chart_db_path: Path | str | None,
    market_store_path: Path | str | None,
    gold_intel: object,
    calibration_ledger_path: Path | str | None = None,
) -> tuple[Any, ...]:
    chart_text = str(chart_db_path or "")
    market_text = str(market_store_path or "")
    ledger_text = str(calibration_ledger_path or "")
    generated_at = None
    status = None
    if isinstance(gold_intel, dict):
        generated_at = gold_intel.get("generated_at_utc")
        status = gold_intel.get("status")
    return (
        tuple(sorted(normalized.items())),
        chart_text,
        _charts_file_signature(chart_db_path),
        _charts_file_signature(f"{chart_text}-wal" if chart_text else None),
        market_text,
        _charts_file_signature(market_store_path),
        _charts_file_signature(f"{market_text}-wal" if market_text else None),
        # Every 5-minute online-calibration write must refresh this cache, so the
        # historical 15-minute forecast track can never lag one ledger cycle.
        ledger_text,
        _charts_file_signature(calibration_ledger_path or None),
        _charts_file_signature(f"{ledger_text}-wal" if ledger_text else None),
        int(time.time() // 5),
        None if generated_at is None else str(generated_at),
        None if status is None else str(status),
    )


def _charts_data_cache_lookup(key: tuple[Any, ...]) -> dict[str, Any] | None:
    moment = time.monotonic()
    with _CHARTS_DATA_CACHE_LOCK:
        entry = _CHARTS_DATA_CACHE.get(key)
        if entry is None:
            return None
        stored_at, payload = entry
        if moment - stored_at > CHARTS_DATA_CACHE_TTL_SECONDS:
            _CHARTS_DATA_CACHE.pop(key, None)
            return None
        return payload


def _charts_data_cache_store(key: tuple[Any, ...], payload: dict[str, Any]) -> None:
    with _CHARTS_DATA_CACHE_LOCK:
        _CHARTS_DATA_CACHE[key] = (time.monotonic(), payload)
        while len(_CHARTS_DATA_CACHE) > CHARTS_DATA_CACHE_MAX_ENTRIES:
            _CHARTS_DATA_CACHE.pop(next(iter(_CHARTS_DATA_CACHE)))


def clear_charts_data_cache() -> None:
    """Drop every cached chart payload (tests and manual refreshes)."""

    with _CHARTS_DATA_CACHE_LOCK:
        _CHARTS_DATA_CACHE.clear()


def build_charts_data_document(
    options: object,
    *,
    gold_intel: object = None,
    chart_db_path: Path | str | None = None,
    market_store_path: Path | str | None = None,
    calibration_ledger_path: Path | str | None = None,
) -> dict[str, Any]:
    """Query the chart engine for every series the Chart Studio plots.

    One bundled engine call shares a single read-only chart-store connection and
    a single hot-store connection across the melted-gold, Herat and ounce
    documents, and the payload is memoized for a few seconds so a rapid pill
    click never pays for the same SQLite scan twice.
    """

    normalized = normalize_chart_query_params(options)
    resolved_chart_db = (
        DEFAULT_HERAT_GOLD_CHART_DB if chart_db_path is None else chart_db_path
    )
    resolved_market_store = (
        DEFAULT_PRIVATE_MARKET_STORE_DB
        if market_store_path is None
        else market_store_path
    )
    resolved_ledger = resolve_calibration_ledger_path(calibration_ledger_path)
    cache_key = _charts_data_cache_key(
        normalized,
        resolved_chart_db,
        resolved_market_store,
        gold_intel,
        resolved_ledger,
    )
    cached = _charts_data_cache_lookup(cache_key)
    if cached is not None:
        return dict(cached)
    requested: list[tuple[str, str, str | None]] = [
        ("abshodeh", normalized["abshodeh_series"], normalized["abshodeh_overlay"]),
        ("herat", normalized["herat_series"], normalized["herat_overlay"]),
    ]
    if normalized["mode"] == "compare":
        requested.append(("xauusd", CHART_COMPARE_OUNCE_SERIES, CHART_OVERLAY_NONE))
    documents = query_herat_gold_chart_bundle(
        requested,
        timeframe=normalized["tf"],
        range_code=normalized["range"],
        chart_db_path=resolved_chart_db,
        market_store_path=resolved_market_store,
        gold_intel=gold_intel,
        calibration_ledger_path=resolved_ledger,
    )
    abshodeh = documents["abshodeh"]
    document: dict[str, Any] = {
        "schema_version": "herat-gold-charts-studio/v1",
        "engine_version": abshodeh.get("schema_version"),
        "generated_at_utc": chart_iso_utc(datetime.now(timezone.utc)),
        "options": normalized,
        "abshodeh": abshodeh,
        "herat": documents["herat"],
        "forecast_points": abshodeh.get("forecast_points") or [],
    }
    if "xauusd" in documents:
        document["xauusd"] = documents["xauusd"]
    # Never memoize a *degraded* payload: a transient chart-store open failure
    # (e.g. the read-only WAL ``-shm`` race) would otherwise pin "history
    # missing" for the whole TTL.  A genuinely absent store file is stable
    # enough to cache.
    chart_db_available = bool(
        (abshodeh.get("diagnostics") or {}).get("chart_db_available")
    )
    if chart_db_available or not Path(resolved_chart_db).is_file():
        _charts_data_cache_store(cache_key, document)
    return document


def _chart_dock_pills(
    attribute: str,
    options: tuple[tuple[str, str], ...],
    active: str,
    aria_label: str,
    *,
    toggle: bool = False,
) -> str:
    """One label-free pill row for the zero-scroll sticky dock."""

    parts: list[str] = []
    for code, text_fa in options:
        is_active = code == active
        parts.append(
            f"<button type='button' class='chart-pill"
            f"{' chart-pill-toggle' if toggle else ''}"
            f"{' is-active' if is_active else ''}' role='button'"
            f" aria-pressed=\"{'true' if is_active else 'false'}\""
            f" data-{attribute}=\"{html.escape(code)}\">{html.escape(text_fa)}</button>"
        )
    return (
        f"<div class='chart-pills' role='group' aria-label='{html.escape(aria_label)}'>"
        f"{''.join(parts)}</div>"
    )


def _chart_series_options_fa(codes: tuple[str, ...], default: str) -> str:
    options: list[str] = []
    for code in codes:
        spec = CHART_SERIES_SPECS[code]
        selected = " selected" if code == default else ""
        options.append(
            f"<option value=\"{html.escape(code)}\"{selected}>"
            f"{html.escape(str(spec['label_fa']))}</option>"
        )
    return "".join(options)


CHART_CARD_OVERLAY_OPTIONS_FA: tuple[tuple[str, str], ...] = (
    ("NONE", "بدون هم‌پوشانی"),
    ("PARITY_ABSHODEH", "برابری اونس×هرات"),
    ("USDT_IRT", "تتر والکس"),
    ("XAUUSD", "اونس جهانی"),
    ("HERAT_PAPER_TOMORROW", "دلار هرات فردایی"),
    ("ABSHODEH_PAPER_TOMORROW", "آبشده کاغذی فردا"),
)


def _chart_overlay_options_fa(default: str) -> str:
    options: list[str] = []
    for code, text_fa in CHART_CARD_OVERLAY_OPTIONS_FA:
        selected = " selected" if code == default else ""
        options.append(
            f"<option value=\"{html.escape(code)}\"{selected}>"
            f"{html.escape(text_fa)}</option>"
        )
    return "".join(options)


def _chart_card_html(
    *,
    kind: str,
    kicker_fa: str,
    title_fa: str,
    select_label_fa: str,
    select_options: str,
    canvas_height: int,
    hidden: bool = False,
    overlay_default: str = "NONE",
) -> str:
    hidden_attr = " hidden" if hidden else ""
    escaped_kind = html.escape(kind)
    return f"""
        <article id="chart-card-{escaped_kind}" class="chart-card"{hidden_attr}
          data-chart-kicker="{html.escape(kicker_fa)}">
          <header class="chart-card-head">
            <h3>{html.escape(title_fa)}</h3>
            <span class="chart-span-badge" id="chart-span-{escaped_kind}"></span>
            <label class="chart-select-wrap" for="chart-select-{escaped_kind}">
              <span>{html.escape(select_label_fa)}</span>
              <select id="chart-select-{escaped_kind}" data-chart-series="{escaped_kind}">
                {select_options}
              </select>
            </label>
            <label class="chart-select-wrap" for="chart-overlay-{escaped_kind}">
              <span>هم‌پوشانی</span>
              <select id="chart-overlay-{escaped_kind}" data-chart-overlay="{escaped_kind}">
                {_chart_overlay_options_fa(overlay_default)}
              </select>
            </label>
            <div class="chart-card-actions">
              <button type="button" class="chart-action" data-chart-clear-hlines="{escaped_kind}">پاک‌سازی خطوط</button>
              <button type="button" class="chart-action" data-chart-png="{escaped_kind}">خروجی PNG</button>
              <button type="button" class="chart-action" data-chart-fullscreen="{escaped_kind}">تمام‌صفحه</button>
            </div>
          </header>
          <div class="chart-kpi" id="chart-kpi-{escaped_kind}">
            <span class="chart-kpi-item"><b>آخرین نرخ</b><em>{html.escape(NO_DATA_TOKEN)}</em></span>
            <span class="chart-kpi-item"><b>تغییر بازه</b><em>{html.escape(NO_DATA_TOKEN)}</em></span>
            <span class="chart-kpi-item"><b>سقف</b><em>{html.escape(NO_DATA_TOKEN)}</em></span>
            <span class="chart-kpi-item"><b>کف</b><em>{html.escape(NO_DATA_TOKEN)}</em></span>
            <span class="chart-kpi-item"><b>حجم آفر</b><em>{html.escape(NO_DATA_TOKEN)}</em></span>
          </div>
          <div class="chart-canvas-wrap">
            <div class="chart-hud" id="chart-hud-{escaped_kind}">
              <span class="chart-hud-empty">برای دیدن OHLCV، نشانگر را روی کندل حرکت دهید</span>
            </div>
            <canvas id="chart-canvas-{escaped_kind}" height="{int(canvas_height)}"
              role="img" aria-label="CHART_LABEL">مرورگر شما از canvas پشتیبانی نمی‌کند.</canvas>
          </div>
        </article>
    """.replace("CHART_LABEL", html.escape(f"{title_fa} · {CHARTS_STUDIO_LABEL_FA}"))


CHART_SCALE_PILLS_FA: tuple[tuple[str, str], ...] = (
    ("linear", "خطی"),
    ("log", "لگاریتمی"),
)
CHART_TOOL_PILLS_FA: tuple[tuple[str, str], ...] = (
    ("pan", "جابه‌جایی"),
    ("ruler", "خط‌کش ٪"),
    ("hline", "خط قیمت"),
)
CHART_PREF_THEMES_FA: tuple[tuple[str, str], ...] = (
    ("classic", "کلاسیک تیره"),
    ("gold_cyan", "طلایی-آبی"),
    ("contrast", "کنتراست بالا"),
)
CHART_PREF_HEIGHTS_FA: tuple[tuple[str, str], ...] = (
    ("420", "استاندارد"),
    ("540", "بلند"),
    ("680", "تحلیلی"),
)
CHART_PREF_TOGGLES_FA: tuple[tuple[str, str], ...] = (
    ("grid", "خطوط شبکه"),
    ("volSplit", "حجم جداگانه"),
    ("syncCrosshair", "کراس‌هیر هم‌زمان"),
    ("lastLine", "خط آخرین قیمت"),
)


def _chart_action_button(
    attribute: str, value: str | None, text_fa: str, *, extra_class: str = ""
) -> str:
    if value is None:
        attr = f' data-{attribute}="1"'
    else:
        attr = f' data-{attribute}="{html.escape(value)}"'
    return (
        f"<button type='button' class='chart-pill chart-action-pill{extra_class}'"
        f"{attr} role='button'>{html.escape(text_fa)}</button>"
    )


def _chart_pro_tools_html() -> str:
    navigation = "".join(
        [
            _chart_action_button("chart-zoom", "in", "بزرگ‌نمایی +"),
            _chart_action_button("chart-zoom", "out", "کوچک‌نمایی −"),
            _chart_action_button("chart-reset-zoom", None, "نمایش کل بازه"),
            _chart_action_button("chart-snap-live", None, "پرش به لحظه"),
            _chart_action_button("chart-pause-live", None, "مکث زنده"),
            _chart_action_button("chart-refresh-now", None, "بروزرسانی"),
        ]
    )
    return (
        _chart_dock_pills("chart-scale", CHART_SCALE_PILLS_FA, "linear", "مقیاس محور")
        + _chart_dock_pills("chart-tool", CHART_TOOL_PILLS_FA, "pan", "ابزار نشانگر")
        + "<div class='chart-pills chart-dock-nav' role='group'"
        + " aria-label='ناوبری و جریان زنده'>"
        + navigation
        + "</div>"
    )


def _chart_style_active_label() -> str:
    for code, text_fa in CHART_STYLE_PILLS_FA:
        if code == CHART_DEFAULT_STYLE:
            return text_fa
    return CHART_STYLE_PILLS_FA[0][1]


def _chart_active_indicator_count() -> str:
    count = sum(1 for _code, _label, active in CHART_INDICATOR_PILLS_FA if active)
    return str(count).translate(str.maketrans("0123456789", "۰۱۲۳۴۵۶۷۸۹"))


def _chart_prefs_drawer_html() -> str:
    themes = "".join(
        f"<button type='button' class='chart-pref-pill"
        f"{' is-active' if code == 'classic' else ''}' data-chart-pref='theme'"
        f" data-chart-pref-value='{html.escape(code)}'>{html.escape(text_fa)}</button>"
        for code, text_fa in CHART_PREF_THEMES_FA
    )
    heights = "".join(
        f"<button type='button' class='chart-pref-pill"
        f"{' is-active' if code == '420' else ''}' data-chart-pref='height'"
        f" data-chart-pref-value='{html.escape(code)}'>{html.escape(text_fa)}</button>"
        for code, text_fa in CHART_PREF_HEIGHTS_FA
    )
    toggles = "".join(
        f"<label class='chart-pref-toggle'><input type='checkbox'"
        f" data-chart-pref='{html.escape(code)}' checked>"
        f"<span>{html.escape(text_fa)}</span></label>"
        for code, text_fa in CHART_PREF_TOGGLES_FA
    )
    return f"""
        <div class="charts-prefs-drawer chart-popover-panel" id="charts-prefs-drawer" hidden>
          <div class="charts-prefs-group">
            <span class="charts-toolbar-label">پالت رنگ</span>
            <div class="chart-pills" role="group" aria-label="پالت رنگ">{themes}</div>
          </div>
          <div class="charts-prefs-group">
            <span class="charts-toolbar-label">ارتفاع چارت</span>
            <div class="chart-pills" role="group" aria-label="ارتفاع چارت">{heights}</div>
          </div>
          <div class="charts-prefs-group">
            <span class="charts-toolbar-label">نمایش</span>
            <div class="chart-prefs-toggles">{toggles}</div>
          </div>
          <div class="charts-prefs-group">
            <button type="button" class="chart-pill chart-action-pill"
              data-chart-prefs-reset="1">بازنشانی تنظیمات</button>
          </div>
        </div>
    """


def render_herat_gold_charts_studio(
    *, charts_path: str = "/charts", charts_data_path: str = "/charts/data.json",
    charts_ta_sr_path: str | None = None,
    autostart: bool = False,
) -> str:
    """Tab 3 body: the dependency-free HTML5 canvas chart studio."""

    data_path = html.escape(charts_data_path)
    ta_sr_path = html.escape(
        charts_ta_sr_path
        or (((charts_path.rstrip("/")) if charts_path not in {"", "/"} else "") + "/ta-sr.json")
    )
    layout_pills = _chart_dock_pills(
        "chart-layout", CHART_LAYOUT_MODES, "dual", "نمای چارت"
    )
    tf_pills = _chart_dock_pills(
        "chart-tf", CHART_TIMEFRAME_PILLS_FA, CHART_DEFAULT_TIMEFRAME, "بازه زمانی"
    )
    range_pills = _chart_dock_pills(
        "chart-range", CHART_RANGE_PILLS_FA, CHART_DEFAULT_RANGE, "پنجره نمایش"
    )
    style_pills = _chart_dock_pills(
        "chart-style", CHART_STYLE_PILLS_FA, CHART_DEFAULT_STYLE, "سبک رسم"
    )
    indicator_pills = "".join(
        f"<button type='button' class='chart-pill chart-pill-toggle"
        f"{' is-active' if active else ''}'"
        f" role='button' aria-pressed=\"{'true' if active else 'false'}\""
        f" data-chart-ind=\"{html.escape(code)}\">{html.escape(text_fa)}</button>"
        for code, text_fa, active in CHART_INDICATOR_PILLS_FA
    )
    reset_button = (
        "<button type='button' class='chart-pill chart-reset-zoom'"
        " data-chart-reset-zoom=\"1\">بازنشانی بزرگ‌نمایی</button>"
    )
    abshodeh_card = _chart_card_html(
        kind="abshodeh",
        kicker_fa="کانال خصوصی طلای آب‌شده",
        title_fa="طلای آب‌شده کانال خصوصی",
        select_label_fa="زیربازار",
        select_options=_chart_series_options_fa(
            CHART_ABSHODEH_SERIES_CODES, CHART_ABSHODEH_DEFAULT_SERIES
        ),
        canvas_height=420,
        overlay_default=CHART_ABSHODEH_DEFAULT_OVERLAY,
    )
    herat_card = _chart_card_html(
        kind="herat",
        kicker_fa="دلار هرات · PRIVATE_PRIMARY",
        title_fa="دلار هرات",
        select_label_fa="زیربازار",
        select_options=_chart_series_options_fa(
            CHART_HERAT_SERIES_CODES, CHART_HERAT_DEFAULT_SERIES
        ),
        canvas_height=420,
        overlay_default=CHART_HERAT_DEFAULT_OVERLAY,
    )
    compare_card = """
        <article id="chart-card-compare" class="chart-card chart-card-compare" hidden>
          <header class="chart-card-head">
            <h3>مقایسه درصدی هم‌مقیاس (٪)</h3>
            <div class="chart-legend" id="chart-legend-compare">
              <span class="chart-legend-item"><i style="background:#f59e0b"></i>آب‌شده</span>
              <span class="chart-legend-item"><i style="background:#06b6d4"></i>دلار هرات</span>
              <span class="chart-legend-item"><i style="background:#10b981"></i>اونس جهانی</span>
            </div>
          </header>
          <div class="chart-canvas-wrap">
            <div class="chart-hud" id="chart-hud-compare">
              <span class="chart-hud-empty">برای دیدن درصد تغییر هر سه بازار، نشانگر را روی نمودار حرکت دهید</span>
            </div>
            <canvas id="chart-canvas-compare" height="440" role="img"
              aria-label="مقایسه درصدی آب‌شده، دلار هرات و اونس">مرورگر شما از canvas پشتیبانی نمی‌کند.</canvas>
          </div>
        </article>
    """
    autostart_attr = "1" if autostart else "0"
    pro_tools = _chart_pro_tools_html()
    prefs_drawer = _chart_prefs_drawer_html()
    return f"""
      <section class="surface-panel charts-studio-panel" id="charts-studio"
        aria-label="{html.escape(CHARTS_STUDIO_LABEL_FA)}"
        data-chart-data-path="{data_path}" data-charts-autostart="{autostart_attr}"
        data-charts-ta-sr-path="{ta_sr_path}">
        <div class="charts-dock" id="charts-dock" role="toolbar"
          aria-label="کنترل‌های چارت">
          <div class="charts-dock-row charts-dock-top">
            <h2 class="charts-dock-title">{html.escape(CHARTS_WORKSPACE_TITLE_FA)}</h2>
            {layout_pills}
            {range_pills}
            {tf_pills}
            <span class="badge badge-live" id="charts-studio-status">
              <span aria-hidden="true">●</span> در انتظار فعال‌سازی تب
            </span>
            <button type="button" class="chart-pill chart-action-pill"
              data-chart-studio-fullscreen="1">تمام‌صفحه استودیو</button>
          </div>
          <div class="charts-dock-row charts-dock-tools">
            <div class="chart-popover-wrap">
              <button type="button" class="chart-pill chart-popover-trigger"
                data-chart-popover-toggle="style" aria-expanded="false">سبک: <span
                  id="chart-style-active-label">{html.escape(_chart_style_active_label())}</span> ▾</button>
              <div class="chart-popover-panel" id="charts-popover-style" hidden>
                {style_pills}
              </div>
            </div>
            <div class="chart-popover-wrap">
              <button type="button" class="chart-pill chart-popover-trigger"
                data-chart-popover-toggle="indicators" aria-expanded="false">اندیکاتورها (<span
                  id="chart-ind-active-count">{_chart_active_indicator_count()}</span>) ▾</button>
              <div class="chart-popover-panel chart-popover-pills"
                id="charts-popover-indicators" hidden>
                <div class="chart-pills chart-pills-toggles" role="group"
                  aria-label="اندیکاتور و لایه‌ها">
                  {indicator_pills}
                  {reset_button}
                  <button type='button' class='chart-pill chart-pill-toggle' role='button'
                    aria-pressed='false' data-chart-ta-sr='1'>سطوح S/R (Shadow)</button>
                </div>
              </div>
            </div>
            {pro_tools}
            <div class="chart-popover-wrap">
              <button type="button"
                class="chart-pill chart-action-pill chart-popover-trigger"
                data-chart-prefs-toggle="1" data-chart-popover-toggle="prefs"
                aria-expanded="false">شخصی‌سازی ▾</button>
              {prefs_drawer}
            </div>
          </div>
          <div class="charts-effective-banner" id="charts-effective-banner"></div>
        </div>
        <div class="charts-stage">
          {abshodeh_card}
          {herat_card}
          {compare_card}
        </div>
        <p class="charts-foot">
          چرخ ماوس = بزرگ‌نمایی · کشیدن = جابه‌جایی افقی · Shift+کشیدن = خط‌کش درصدی ·
          نشانگر = کراس‌هیر هم‌زمان دو چارت.
          دادهٔ نمودار مستقیماً از همان مسیر همین داشبورد خوانده می‌شود
          (<code>{data_path}</code>) و هیچ منبع خارجی بارگذاری نمی‌شود.
        </p>
      </section>
    """


def render_unified_gold_command_center(
    state: dict[str, Any], *, charts_path: str = "/charts"
) -> str:
    """Tab 2 body: gold forecast center, ounce/global equities, and the macro radar."""

    gold_intel = state.get("private_gold_intelligence")
    macro_intel = state.get("macro_event_intelligence")
    center_html = render_melted_gold_forecast_center(
        gold_intel,
        state.get("private_gold_research"),
        charts_path=charts_path,
        bubble_research=state.get("private_gold_bubble_research"),
    )
    markets_html = render_global_markets_panel(macro_intel)
    macro_html = render_macro_event_intelligence_panel(macro_intel)
    if not (center_html or markets_html or macro_html):
        return ""
    forecast_zone = (
        '<div class="intel-zone" data-intel-zone="forecast">' + center_html + "</div>"
        if center_html
        else ""
    )
    markets_body = _render_intel_exec_strip(gold_intel, macro_intel) + markets_html
    markets_zone = (
        '<div class="intel-zone" data-intel-zone="markets">'
        + markets_body
        + "</div>"
        if markets_body
        else ""
    )
    return (
        '<div class="gold-command-center"'
        ' aria-label="اتاق فرمان یکپارچه طلا و بازارهای جهان">'
        f"{_render_intel_zone_filter_bar(charts_path)}"
        f"{forecast_zone}"
        f"{markets_zone}"
        f"{macro_html}"
        "</div>"
    )


def render_manual_effect(state: dict[str, Any]) -> str:
    cards = []
    for settlement, payload in state.get("settlements", {}).items():
        items = []
        for rate in payload.get("rates", []):
            if rate.get("status") != "ESTIMATED":
                continue
            tolerance = rate.get("tolerance") or {}
            items.append(
                "<li>"
                f"<strong>{html.escape(str(rate.get('commodity_name') or '—'))}</strong> "
                f"{fa_number(rate.get('estimated_project_price'))} "
                f"<small>({fa_number(tolerance.get('lower_project_price'))} تا "
                f"{fa_number(tolerance.get('upper_project_price'))})</small></li>"
            )
        if not items:
            items.append(f"<li class='missing'>{NO_DATA_TOKEN}</li>")
        cards.append(
            "<div class='effect-card'>"
            f"<h3>{SETTLEMENT_FA.get(settlement, settlement)}</h3>"
            f"<ul>{''.join(items)}</ul></div>"
        )
    return "".join(cards) or f"<p class='missing'>{NO_DATA_TOKEN}</p>"


def render_manual_entry_panel(
    state: dict[str, Any], *, manual_path: str, write_enabled: bool, flash: str | None,
    open_manual_offers: list[dict[str, Any]],
) -> str:
    commodity_options = "".join(
        f"<option value='{html.escape(name)}'>{html.escape(name)}</option>"
        for name in COMMODITY_SPECS
    )
    flash_html = ""
    if flash == "saved":
        flash_html = "<p class='flash success'>آفر با موفقیت ثبت و نرخ‌ها بروزرسانی شدند.</p>"
    elif flash == "saved_refresh_failed":
        flash_html = "<p class='flash warning'>اطلاعات ثبت شد، اما بروزرسانی لحظه‌ای با خطا مواجه شد.</p>"
    elif flash == "invalid":
        flash_html = "<p class='flash warning'>اطلاعات ورودی معتبر نیست. لطفاً فرم را بررسی کنید.</p>"
    elif flash == "forbidden":
        flash_html = "<p class='flash warning'>کلید دسترسی ثبت معتبر نمی‌باشد.</p>"
    disabled = "" if write_enabled else " disabled"
    open_offer_options = "".join(
        "<option value='{id}'>#{id} — {commodity} / {side} / {price} — {time}</option>".format(
            id=int(offer["id"]),
            commodity=html.escape(str(offer["commodity"])),
            side="خرید" if offer["side"] == "BUY" else "فروش",
            price=fa_number(offer["price"]),
            time=fa_datetime(str(offer["occurred_at_utc"])),
        )
        for offer in open_manual_offers
    )
    confirm_disabled = disabled if open_offer_options else " disabled"
    counts = state.get("manual_entry_counts") or {}
    tehran_now = datetime.now(TEHRAN).strftime("%Y-%m-%dT%H:%M")
    return f"""
    <section id="manual-entry" class="manual-section">
      <div class="section-head">
        <h2>پنل ثبت دستی پیشنهادات</h2>
        <span class="badge">{fa_number(counts.get('offers', 0))} آفر / {fa_number(counts.get('confirmed_trades', 0))} معامله</span>
      </div>
      {flash_html}
      <form class="manual-form" method="post" action="{html.escape(manual_path)}">
        <h3 class="form-title">۱. ثبت آفر جدید</h3>
        <label class="wide">متن آفر
          <textarea id="raw-offer-text" name="raw_offer_text" maxlength="2000" rows="2" placeholder="مثلاً: ۱۵:۳۱ — ۱۰ تا ربع ۵۱۲۰۰ ف"{disabled}></textarea>
        </label>
        <button class="wide secondary" id="parse-offer-text" type="button"{disabled}>استخراج هوشمند متن</button>
        <p id="parse-offer-result" class="manual-help wide"></p>
        <label>کالا<select name="commodity" required{disabled}>{commodity_options}</select></label>
        <label>تسویه<select name="settlement" required{disabled}><option value="CASH">نقدی</option><option value="TOMORROW">فردایی</option></select></label>
        <label>نوع معامله<select name="trade_form" required{disabled}><option value="PHYSICAL">فیزیکی</option><option value="PAPER">کاغذی</option></select></label>
        <label>نوع آفر<select name="side" required{disabled}><option value="" selected>انتخاب کنید...</option><option value="BUY">خرید</option><option value="SELL">فروش</option></select></label>
        <label>قیمت آفر (تومان)<input name="price" inputmode="numeric" required{disabled}></label>
        <label>تعداد (اختیاری)<input name="quantity" inputmode="numeric"{disabled}></label>
        <label class="check wide"><input type="checkbox" name="offer_live" value="1" checked{disabled}> ثبت لایو (زمان حال)</label>
        <label class="wide">زمان ثبت آفر<input name="offer_time" type="datetime-local" value="{tehran_now}"{disabled}></label>
        <label class="wide">توضیحات تکمیلی<textarea name="description" maxlength="2000" rows="1"{disabled}></textarea></label>
        <button class="wide primary-btn" type="submit"{disabled}>ثبت آفر و محاسبه</button>
      </form>
      <form class="manual-form confirm-form" method="post" action="{html.escape(manual_path)}">
        <input type="hidden" name="entry_mode" value="confirm_existing">
        <h3 class="form-title">۲. ثبت معامله برای آفر موجود</h3>
        <label class="wide">انتخاب آفر باز<select name="offer_id" required{confirm_disabled}><option value="">انتخاب آفر...</option>{open_offer_options}</select></label>
        <label class="check wide"><input type="checkbox" name="trade_live" value="1" checked{confirm_disabled}> معامله لایو (زمان حال)</label>
        <label class="wide">زمان ثبت معامله<input name="trade_time" type="datetime-local" value="{tehran_now}"{confirm_disabled}></label>
        <label>قیمت معامله (تومان)<input name="trade_price" inputmode="numeric"{confirm_disabled}></label>
        <label>تعداد معامله<input name="trade_quantity" inputmode="numeric"{confirm_disabled}></label>
        <button class="wide primary-btn" type="submit"{confirm_disabled}>ثبت معامله</button>
      </form>
      <aside class="manual-effect">
        <h3>تأثیر لحظه‌ای بر تخمین</h3>
        <div class="effect-grid">{render_manual_effect(state)}</div>
      </aside>
    </section>
    """


class SessionStore:
    def __init__(self, db_path: Path):
        self._db_path = db_path
        self._lock = threading.Lock()
        self._memory: dict[str, tuple[str, float]] = {}
        self._init_db()

    def _init_db(self) -> None:
        try:
            self._db_path.parent.mkdir(parents=True, exist_ok=True)
            conn = sqlite3.connect(self._db_path)
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS web_sessions (
                    token TEXT PRIMARY KEY,
                    username TEXT NOT NULL,
                    expires_at_utc REAL NOT NULL
                )
                """
            )
            conn.commit()
            now = time.time()
            rows = conn.execute("SELECT token, username, expires_at_utc FROM web_sessions WHERE expires_at_utc > ?", (now,)).fetchall()
            for token, username, expires_at in rows:
                self._memory[token] = (username, expires_at)
            conn.close()
        except Exception:
            pass

    def create_session(self, username: str) -> str:
        token = secrets.token_hex(32)
        expires_at = time.time() + 2_592_000  # 30 days
        with self._lock:
            self._memory[token] = (username, expires_at)
            try:
                conn = sqlite3.connect(self._db_path)
                conn.execute(
                    "INSERT OR REPLACE INTO web_sessions (token, username, expires_at_utc) VALUES (?, ?, ?)",
                    (token, username, expires_at),
                )
                conn.commit()
                conn.close()
            except Exception:
                pass
        return token

    def validate_session(self, token: str | None) -> str | None:
        if not token:
            return None
        with self._lock:
            if token not in self._memory:
                return None
            username, expires_at = self._memory[token]
            if time.time() > expires_at:
                del self._memory[token]
                try:
                    conn = sqlite3.connect(self._db_path)
                    conn.execute("DELETE FROM web_sessions WHERE token = ?", (token,))
                    conn.commit()
                    conn.close()
                except Exception:
                    pass
                return None
            return username

    def revoke_session(self, token: str | None) -> None:
        if not token:
            return
        with self._lock:
            self._memory.pop(token, None)
            try:
                conn = sqlite3.connect(self._db_path)
                conn.execute("DELETE FROM web_sessions WHERE token = ?", (token,))
                conn.commit()
                conn.close()
            except Exception:
                pass


def render_login_page(login_path: str = "/login", error: str | None = None) -> bytes:
    error_html = f"<div class='alert-error'>⚠️ {html.escape(error)}</div>" if error else ""
    document = f"""<!doctype html>
<html lang="fa" dir="rtl">
<head>
<meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>ورود به سامانه تخمین نرخ سکه</title>
<style>
@import url('https://cdn.jsdelivr.net/gh/rastikerdar/vazirmatn@v33.003/Vazirmatn-font-face.css');
:root {{
  --bg-deep: #0b1329;
  --bg-surface: rgba(15, 23, 42, 0.85);
  --bg-card: #141f36;
  --border-line: rgba(255, 255, 255, 0.08);
  --border-gold: rgba(245, 158, 11, 0.35);
  --border-gold-glow: 0 0 15px rgba(245, 158, 11, 0.12);
  --text-main: #f8fafc;
  --text-sub: #94a3b8;
  --accent-gold: #f59e0b;
  --accent-cyan: #06b6d4;
  --accent-indigo: #6366f1;
  --accent-rose: #f43f5e;
}}
* {{ box-sizing: border-box; }}
body {{
  margin: 0;
  background: radial-gradient(circle at 50% 20%, #1e1b4b 0%, #0b1329 80%);
  color: var(--text-main);
  font-family: Vazirmatn, system-ui, -apple-system, sans-serif;
  line-height: 1.5;
  min-height: 100vh;
  display: flex;
  align-items: center;
  justify-content: center;
  padding: 20px;
}}
.login-card {{
  width: 100%;
  max-width: 400px;
  background: var(--bg-surface);
  backdrop-filter: blur(24px);
  border: 1px solid var(--border-gold);
  box-shadow: var(--border-gold-glow);
  border-radius: 20px;
  padding: 32px 28px;
}}
.login-brand {{
  text-align: center;
  margin-bottom: 24px;
}}
.logo-badge {{
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 54px;
  height: 54px;
  border-radius: 16px;
  background: linear-gradient(135deg, rgba(245, 158, 11, 0.25), rgba(99, 102, 241, 0.25));
  border: 1px solid var(--accent-gold);
  font-size: 28px;
  margin-bottom: 12px;
}}
h1 {{
  margin: 0 0 6px;
  font-size: 22px;
  font-weight: 800;
  background: linear-gradient(135deg, #ffffff 40%, var(--accent-gold) 100%);
  -webkit-background-clip: text;
  -webkit-text-fill-color: transparent;
}}
p.subtitle {{
  margin: 0;
  color: var(--text-sub);
  font-size: 13px;
}}
.alert-error {{
  background: rgba(244, 63, 94, 0.15);
  border: 1px solid rgba(244, 63, 94, 0.4);
  color: #fca5a5;
  padding: 10px 14px;
  border-radius: 10px;
  font-size: 13px;
  margin-bottom: 20px;
  text-align: center;
}}
.form-group {{
  margin-bottom: 18px;
}}
label {{
  display: block;
  font-size: 13px;
  font-weight: 700;
  color: var(--text-sub);
  margin-bottom: 6px;
}}
input[type="text"], input[type="password"] {{
  width: 100%;
  padding: 11px 14px;
  border-radius: 10px;
  border: 1px solid var(--border-line);
  background: rgba(15, 23, 42, 0.9);
  color: var(--text-main);
  font-family: inherit;
  font-size: 14px;
  transition: all 0.2s ease;
}}
input[type="text"]:focus, input[type="password"]:focus {{
  outline: none;
  border-color: var(--accent-gold);
  box-shadow: 0 0 10px rgba(245, 158, 11, 0.2);
}}
.submit-btn {{
  width: 100%;
  padding: 12px;
  border-radius: 10px;
  background: linear-gradient(135deg, var(--accent-gold), #d97706);
  color: #0b1329;
  font-weight: 800;
  font-size: 15px;
  border: none;
  cursor: pointer;
  box-shadow: 0 6px 18px rgba(245, 158, 11, 0.25);
  transition: all 0.2s ease;
  margin-top: 6px;
}}
.submit-btn:hover {{
  transform: translateY(-1px);
  box-shadow: 0 8px 24px rgba(245, 158, 11, 0.35);
}}
</style>
</head>
<body>
<div class="login-card">
  <div class="login-brand">
    <div class="logo-badge">🪙</div>
    <h1>ورود به سامانه <span>تخمین نرخ سکه</span></h1>
    <p class="subtitle">جهت دسترسی به اطلاعات بازار، نام کاربری و رمز عبور را وارد کنید</p>
  </div>
  {error_html}
  <form method="post" action="{html.escape(login_path)}">
    <div class="form-group">
      <label>نام کاربری</label>
      <input type="text" name="username" placeholder="نام کاربری خود را وارد کنید" required autofocus autocomplete="username">
    </div>
    <div class="form-group">
      <label>رمز عبور</label>
      <input type="password" name="password" placeholder="••••••••" required autocomplete="current-password">
    </div>
    <button type="submit" class="submit-btn">ورود به سامانه</button>
  </form>
</div>
</body>
</html>"""
    return document.encode("utf-8")


def load_shadow_dashboard_payload(shadow_state_path: Path | None = None) -> dict[str, Any]:
    """Read the isolated parallel-shadow state for the operator dashboard."""

    path = shadow_state_path or DEFAULT_SHADOW_STATE
    if not path.is_file():
        return {
            "enabled": False,
            "status": "MISSING",
            "estimate": {},
            "comparison_vs_live": {},
            "pair_details": [],
            "shadow_model_path": str(path),
        }
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return {
            "enabled": False,
            "status": "UNREADABLE",
            "estimate": {},
            "comparison_vs_live": {},
            "pair_details": [],
            "shadow_model_path": str(path),
        }
    if not isinstance(payload, dict):
        return {
            "enabled": False,
            "status": "INVALID",
            "estimate": {},
            "comparison_vs_live": {},
            "pair_details": [],
            "shadow_model_path": str(path),
        }
    return payload


def render_shadow_compare_rows(pair_details: list[dict[str, Any]]) -> str:
    if not pair_details:
        return f"<tr><td colspan='5' class='missing'>{NO_DATA_TOKEN}</td></tr>"
    rows = []
    for item in pair_details:
        key = str(item.get("key") or "—")
        live = item.get("live") or {}
        shadow = item.get("shadow") or {}
        live_status = str(live.get("status") or "MISSING")
        shadow_status = str(shadow.get("status") or "MISSING")
        live_price = (
            fa_number(live.get("estimated_project_price"))
            if live_status == "ESTIMATED"
            else NO_DATA_TOKEN
        )
        shadow_price = (
            fa_number(shadow.get("estimated_project_price"))
            if shadow_status == "ESTIMATED"
            else NO_DATA_TOKEN
        )
        abs_pct = item.get("abs_pct")
        diff = (
            f"{fa_number(round(float(abs_pct) * 100, 3))}٪"
            if abs_pct is not None
            else "—"
        )
        rows.append(
            "<tr>"
            f"<td><strong>{html.escape(key)}</strong></td>"
            f"<td class='rate-cell'><strong>{live_price}</strong>"
            f"<small>{html.escape(live_status)}</small></td>"
            f"<td class='rate-cell'><strong>{shadow_price}</strong>"
            f"<small>{html.escape(shadow_status)}</small></td>"
            f"<td>{diff}</td>"
            f"<td><small>{html.escape(str(shadow.get('method') or '—'))}</small></td>"
            "</tr>"
        )
    return "".join(rows)


def _estimate_centers(estimate: dict[str, Any] | None) -> dict[str, dict[str, Any]]:
    """Map commodity:settlement → rate payload for side-by-side compare."""

    out: dict[str, dict[str, Any]] = {}
    if not isinstance(estimate, dict):
        return out
    for settlement, body in (estimate.get("settlements") or {}).items():
        if not isinstance(body, dict):
            continue
        for item in body.get("rates") or []:
            if not isinstance(item, dict):
                continue
            name = str(item.get("commodity_name") or "")
            if not name:
                continue
            out[f"{name}:{settlement}"] = item
    return out


def _shadow_estimate_body(payload: dict[str, Any]) -> dict[str, Any]:
    estimate = payload.get("estimate") if isinstance(payload.get("estimate"), dict) else {}
    if not estimate and payload.get("settlements"):
        estimate = payload
    return estimate if isinstance(estimate, dict) else {}


def _price_cell(rate: dict[str, Any] | None, *, tone: str = "") -> str:
    if not rate or str(rate.get("status")) != "ESTIMATED":
        return f"<td class='rate-cell {tone}'><span class='missing'>{NO_DATA_TOKEN}</span></td>"
    price = fa_number(rate.get("estimated_project_price"))
    method = html.escape(str(rate.get("method") or "—"))
    return (
        f"<td class='rate-cell {tone}'><strong>{price}</strong>"
        f"<small title='{method}'>{method[:42]}{'…' if len(method) > 42 else ''}</small></td>"
    )


def _diff_cell(live_rate: dict[str, Any] | None, shadow_rate: dict[str, Any] | None) -> str:
    if (
        not live_rate
        or not shadow_rate
        or str(live_rate.get("status")) != "ESTIMATED"
        or str(shadow_rate.get("status")) != "ESTIMATED"
        or live_rate.get("estimated_project_price") is None
        or shadow_rate.get("estimated_project_price") is None
    ):
        return "<td class='diff-cell'>—</td>"
    live_price = float(live_rate["estimated_project_price"])
    shadow_price = float(shadow_rate["estimated_project_price"])
    if live_price == 0:
        return "<td class='diff-cell'>—</td>"
    signed = (shadow_price - live_price) / abs(live_price)
    cls = "diff-up" if signed > 1e-9 else "diff-down" if signed < -1e-9 else "diff-flat"
    sign = "+" if signed > 0 else ""
    return (
        f"<td class='diff-cell {cls}'>"
        f"{sign}{fa_number(round(signed * 100, 3))}٪"
        f"</td>"
    )


def render_unified_shadow_compare_table(
    live_state: dict[str, Any],
    models: list[tuple[str, dict[str, Any]]],
) -> str:
    """One table: live + all shadows for every commodity/settlement."""

    live_centers = _estimate_centers(live_state if isinstance(live_state, dict) else {})
    model_centers = [
        (label, _estimate_centers(_shadow_estimate_body(payload)))
        for label, payload in models
    ]
    keys: list[str] = []
    seen: set[str] = set()
    for settlement in ("CASH", "TOMORROW"):
        for name in COMMODITY_SPECS:
            key = f"{name}:{settlement}"
            if key in live_centers or any(key in centers for _, centers in model_centers):
                if key not in seen:
                    keys.append(key)
                    seen.add(key)
        # Include any extra names that appear only in estimates.
        for source in [live_centers, *[centers for _, centers in model_centers]]:
            for key in source:
                if key.endswith(f":{settlement}") and key not in seen:
                    keys.append(key)
                    seen.add(key)

    settlement_fa = {"CASH": "نقدی", "TOMORROW": "فردایی"}
    if not keys:
        colspan = 3 + 2 * len(models)
        return f"<tr><td colspan='{colspan}' class='missing'>{NO_DATA_TOKEN}</td></tr>"

    rows: list[str] = []
    for key in keys:
        name, settlement = key.split(":", 1)
        live_rate = live_centers.get(key)
        cells = [
            f"<td><strong>{html.escape(name)}</strong></td>",
            f"<td>{html.escape(settlement_fa.get(settlement, settlement))}</td>",
            _price_cell(live_rate, tone="col-live"),
        ]
        for _, centers in model_centers:
            shadow_rate = centers.get(key)
            cells.append(_price_cell(shadow_rate, tone="col-shadow"))
            cells.append(_diff_cell(live_rate, shadow_rate))
        rows.append("<tr>" + "".join(cells) + "</tr>")
    return "".join(rows)


def _shadow_status_card(
    *,
    title: str,
    payload: dict[str, Any],
    accent: str,
) -> str:
    estimate = _shadow_estimate_body(payload)
    comparison = payload.get("comparison_vs_live") or {}
    mean_pct = comparison.get("mean_abs_pct")
    mean_text = (
        f"{fa_number(round(float(mean_pct) * 100, 3))}٪"
        if mean_pct is not None
        else "—"
    )
    status = html.escape(str(payload.get("status") or "UNKNOWN"))
    window_end = fa_datetime(estimate.get("window_end_utc") or payload.get("generated_at_utc"))
    return f"""
    <article class="input-card model-status-card" style="--model-accent:{accent}">
      <span class="model-label">{html.escape(title)}</span>
      <strong>{status}</strong>
      <small>میانگین اختلاف با اصلی: {mean_text}</small>
      <small>پنجره: {html.escape(window_end)}</small>
    </article>
    """


def _shadow_panel_html(
    *,
    title: str,
    subtitle: str,
    badge: str,
    payload: dict[str, Any],
    accent: str = "rgba(99,102,241,0.45)",
) -> str:
    """Render one clearly titled shadow block for the dual-shadow page."""

    estimate = payload.get("estimate") if isinstance(payload.get("estimate"), dict) else {}
    if not estimate and payload.get("settlements"):
        estimate = payload
    shadow_state = dict(estimate) if isinstance(estimate, dict) else {}
    settlements = shadow_state.get("settlements") or {}
    comparison = payload.get("comparison_vs_live") or {}
    pair_details = list(payload.get("pair_details") or [])
    generated = fa_datetime(
        shadow_state.get("generated_at_utc") or payload.get("generated_at_utc")
    )
    window_end = fa_datetime(shadow_state.get("window_end_utc"))
    model_kind = html.escape(
        str(payload.get("shadow_model_kind") or shadow_state.get("model_kind") or "—")
    )
    status = html.escape(str(payload.get("status") or "UNKNOWN"))
    mean_pct = comparison.get("mean_abs_pct")
    median_pct = comparison.get("median_abs_pct")
    paired = comparison.get("paired_estimated_count")
    mean_text = (
        f"{fa_number(round(float(mean_pct) * 100, 3))}٪" if mean_pct is not None else "—"
    )
    median_text = (
        f"{fa_number(round(float(median_pct) * 100, 3))}٪"
        if median_pct is not None
        else "—"
    )
    model_path = html.escape(str(payload.get("shadow_model_path") or "—"))
    return f"""
    <section class="shadow-panel" style="border-color:{accent}">
      <div class="section-head">
        <div>
          <h2>{html.escape(title)}</h2>
          <p class="shadow-subtitle">{html.escape(subtitle)}</p>
        </div>
        <span class="badge">{html.escape(badge)}</span>
      </div>
      <div class="inputs" style="margin-bottom:12px">
        <div class="input-card observed"><span>وضعیت</span><strong>{status}</strong><small>{model_kind}</small></div>
        <div class="input-card observed"><span>میانگین اختلاف با اصلی</span><strong>{mean_text}</strong><small>جفت: {fa_number(paired or 0)}</small></div>
        <div class="input-card observed"><span>میانهٔ اختلاف</span><strong>{median_text}</strong><small>به‌روزرسانی: {html.escape(generated)}</small></div>
        <div class="input-card observed"><span>پایان پنجره</span><strong style="font-size:13px">{html.escape(window_end)}</strong><small>فقط پایش</small></div>
      </div>
      <div class="table-wrap" style="margin-bottom:12px">
        <table>
          <thead>
            <tr>
              <th>نوع کالا</th>
              <th>نرخ نقدی (تومان)</th>
              <th>نرخ فردایی (تومان)</th>
            </tr>
          </thead>
          <tbody>{render_combined_rate_rows(settlements if isinstance(settlements, dict) else {})}</tbody>
        </table>
      </div>
      <div class="section-head"><h2 style="font-size:14px">مقایسه با مدل اصلی</h2></div>
      <div class="table-wrap">
        <table>
          <thead>
            <tr>
              <th>کالا / تسویه</th>
              <th>مدل اصلی</th>
              <th>{html.escape(title)}</th>
              <th>اختلاف نسبی</th>
              <th>روش سایه</th>
            </tr>
          </thead>
          <tbody>{render_shadow_compare_rows(pair_details)}</tbody>
        </table>
      </div>
      <p class="shadow-path">مسیر مدل: <code>{model_path}</code></p>
    </section>
    """


MODEL_OUTCOME_LABELS = {
    MAIN_COMPARISON_MODEL_ID: "مدل اصلی",
    "SHADOW1_PREVIOUS": "سایه ۱ — مدل قبلی",
    "SHADOW2_MORNING_REOPEN": "سایه ۲ — بازگشایی صبح",
    "SHADOW3_ML_RESIDUAL": "سایه ۳ — یادگیری ماشین",
}


def render_model_outcome_panel(live_state: dict[str, Any]) -> str:
    """Render accuracy against realised trades — the only promotion evidence."""

    learning = (
        live_state.get("online_residual_learning")
        if isinstance(live_state, dict)
        else None
    )
    outcomes = (
        learning.get("model_outcomes") if isinstance(learning, dict) else None
    )
    if not isinstance(outcomes, dict) or not outcomes:
        body = (
            "<tr><td colspan='6'>هنوز هیچ پیش‌بینی‌ای به معاملهٔ واقعی متصل نشده "
            "است. تا انباشت داده، مقایسهٔ معتبر در دسترس نیست.</td></tr>"
        )
        footnote = ""
    else:
        rows = []
        legacy = 0
        for model_id in sorted(outcomes):
            entry = outcomes[model_id]
            if not isinstance(entry, dict):
                continue
            legacy += int(entry.get("capped_only_sample_count") or 0)
            label = MODEL_OUTCOME_LABELS.get(model_id, model_id)
            rows.append(
                "<tr>"
                f"<td>{html.escape(label)}</td>"
                f"<td class='rate-cell'>{fa_number(entry.get('sample_count'))}</td>"
                f"<td class='rate-cell'>{fa_number(round(float(entry.get('mape_percent') or 0.0), 3))}٪</td>"
                f"<td class='rate-cell'>{fa_number(round(float(entry.get('bias_percent') or 0.0), 3))}٪</td>"
                f"<td class='rate-cell'>{fa_number(round(float(entry.get('worst_abs_error_percent') or 0.0), 3))}٪</td>"
                f"<td class='rate-cell'>{fa_number(round(float(entry.get('interval_coverage_percent') or 0.0), 1))}٪</td>"
                "</tr>"
            )
        body = "".join(rows)
        footnote = (
            "<p class='shadow-path'>بخشی از ردیف‌ها پیش از افزودن ستون خطای خام "
            "ارزیابی شده‌اند و خطایشان در سقف ۳٫۵٪ محدود مانده؛ میانگین این "
            "مدل‌ها کمتر از واقعیت است.</p>"
            if legacy
            else ""
        )
    return f"""
    <section class="shadow-panel outcome-panel">
      <div class="section-head">
        <div>
          <h2>دقت واقعی در برابر معاملهٔ انجام‌شده</h2>
          <p class="shadow-subtitle">تنها معیار معتبر برای ارتقای یک سایه</p>
        </div>
        <span class="badge">۷ روز گذشته</span>
      </div>
      <div class="table-wrap">
        <table class="compare-table">
          <thead>
            <tr>
              <th>مدل</th>
              <th>تعداد ارزیابی</th>
              <th>میانگین خطای مطلق</th>
              <th>سوگیری</th>
              <th>بدترین خطا</th>
              <th>پوشش بازه</th>
            </tr>
          </thead>
          <tbody>{body}</tbody>
        </table>
      </div>
      <p class="shadow-path">هر چهار کتاب با همان معاملهٔ واقعی سنجیده می‌شوند.
      سوگیری منفی یعنی مدل به‌طور سیستماتیک پایین‌تر از بازار تخمین زده است.
      پوشش بازه باید نزدیک ۸۰٪ باشد؛ کمتر یعنی بازه‌ها بیش از حد باریک‌اند.</p>
      {footnote}
    </section>
    """


SHADOW_DASHBOARD_POLISH_CSS = """
html {
  color-scheme: dark;
}
body {
  overflow-x: hidden;
  background:
    radial-gradient(circle at 9% 8%, rgba(37, 99, 235, 0.18), transparent 28rem),
    radial-gradient(circle at 92% 4%, rgba(13, 148, 136, 0.13), transparent 26rem),
    linear-gradient(155deg, #07111f 0%, #0a1425 45%, #080f1c 100%);
}
body::before {
  content: "";
  position: fixed;
  inset: 0;
  pointer-events: none;
  opacity: 0.18;
  background-image:
    linear-gradient(rgba(148, 163, 184, 0.055) 1px, transparent 1px),
    linear-gradient(90deg, rgba(148, 163, 184, 0.055) 1px, transparent 1px);
  background-size: 42px 42px;
  mask-image: linear-gradient(to bottom, black, transparent 76%);
}
.wrap {
  position: relative;
  width: min(1580px, calc(100% - 40px));
  margin: 24px auto 48px;
}
.shadow-hero {
  position: relative;
  isolation: isolate;
  overflow: hidden;
  min-height: 142px;
  padding: 24px 26px;
  border: 1px solid rgba(96, 165, 250, 0.2);
  border-radius: 24px;
  background:
    linear-gradient(112deg, rgba(15, 31, 52, 0.98), rgba(12, 24, 43, 0.9)),
    var(--bg-surface);
  box-shadow: 0 24px 70px rgba(0, 0, 0, 0.28), inset 0 1px rgba(255, 255, 255, 0.04);
}
.shadow-hero::after {
  content: "";
  position: absolute;
  z-index: -1;
  width: 360px;
  height: 360px;
  inset: -235px auto auto -70px;
  border-radius: 50%;
  background: radial-gradient(circle, rgba(45, 212, 191, 0.25), transparent 68%);
}
.shadow-brand {
  display: flex;
  align-items: center;
  gap: 16px;
  min-width: 310px;
}
.logo-badge {
  flex: 0 0 auto;
  display: grid;
  place-items: center;
  width: 58px;
  height: 58px;
  border: 1px solid rgba(94, 234, 212, 0.35);
  border-radius: 18px;
  color: #5eead4;
  background: linear-gradient(145deg, rgba(13, 148, 136, 0.22), rgba(37, 99, 235, 0.2));
  box-shadow: 0 16px 34px rgba(8, 145, 178, 0.14);
  font-size: 30px;
}
.eyebrow {
  display: block;
  margin-bottom: 3px;
  color: #5eead4;
  font-size: 11px;
  font-weight: 800;
  letter-spacing: 0.08em;
}
.shadow-hero h1 {
  font-size: clamp(20px, 2vw, 28px);
  line-height: 1.3;
}
.shadow-hero p {
  max-width: 690px;
  line-height: 1.75;
}
.shadow-actions {
  display: flex;
  justify-content: flex-end;
  align-items: center;
  flex-wrap: wrap;
  gap: 8px;
}
.user-label {
  display: inline-flex;
  align-items: center;
  gap: 8px;
  min-height: 36px;
  padding: 7px 11px;
  border: 1px solid rgba(148, 163, 184, 0.14);
  border-radius: 12px;
  color: var(--text-sub);
  background: rgba(7, 17, 31, 0.42);
  font-size: 12px;
}
.user-label strong { color: var(--text-main); }
.user-avatar { color: #5eead4; font-size: 10px; }
.nav-btn {
  min-height: 36px;
  padding: 8px 13px;
  border-radius: 11px;
  background: linear-gradient(135deg, #0f766e, #155e75);
  border-color: rgba(94, 234, 212, 0.22);
  box-shadow: 0 10px 24px rgba(8, 145, 178, 0.14);
  transition: transform 160ms ease, border-color 160ms ease, background 160ms ease;
}
.nav-btn.secondary {
  background: rgba(15, 31, 52, 0.72);
  border-color: rgba(148, 163, 184, 0.16);
}
.nav-btn:hover {
  transform: translateY(-1px);
  border-color: rgba(94, 234, 212, 0.5);
}
.nav-btn:focus-visible {
  outline: 3px solid rgba(45, 212, 191, 0.24);
  outline-offset: 2px;
}
#estimate-content {
  display: grid;
  gap: 18px;
}
.shadow-panel {
  position: relative;
  overflow: hidden;
  margin: 0;
  padding: 22px;
  border: 1px solid rgba(148, 163, 184, 0.13);
  border-radius: 22px;
  background: linear-gradient(155deg, rgba(17, 31, 51, 0.94), rgba(12, 24, 42, 0.94));
  box-shadow: 0 18px 48px rgba(0, 0, 0, 0.22), inset 0 1px rgba(255, 255, 255, 0.035);
}
.comparison-panel { border-top-color: rgba(96, 165, 250, 0.45); }
.outcome-panel { border-top-color: rgba(52, 211, 153, 0.45); }
.section-head {
  align-items: center;
  margin-bottom: 16px;
}
.section-head h2 {
  font-size: 18px;
  line-height: 1.5;
}
.shadow-subtitle {
  margin-top: 4px;
  font-size: 12px;
  line-height: 1.7;
}
.badge {
  flex: 0 0 auto;
  padding: 5px 11px;
  color: #93c5fd;
  border-color: rgba(96, 165, 250, 0.25);
  background: rgba(37, 99, 235, 0.11);
}
.inputs {
  grid-template-columns: repeat(4, minmax(0, 1fr));
  gap: 12px;
  margin-bottom: 18px;
}
.model-status-card {
  position: relative;
  overflow: hidden;
  min-height: 126px;
  padding: 15px 16px 14px;
  border: 1px solid rgba(148, 163, 184, 0.13);
  background: rgba(7, 17, 31, 0.48);
  box-shadow: inset 0 1px rgba(255, 255, 255, 0.025);
}
.model-status-card::before {
  content: "";
  position: absolute;
  inset: 0 0 auto;
  height: 3px;
  background: var(--model-accent);
  box-shadow: 0 0 22px var(--model-accent);
}
.model-status-card .model-label {
  min-height: 34px;
  color: #cbd5e1;
  font-size: 12px;
  font-weight: 750;
  line-height: 1.6;
}
.model-status-card strong {
  margin: 2px 0 4px;
  color: var(--model-accent);
  font-size: 19px;
}
.model-status-card small {
  line-height: 1.65;
  white-space: normal;
}
.table-wrap {
  overflow: auto;
  border-color: rgba(148, 163, 184, 0.12);
  border-radius: 14px;
  background: rgba(6, 14, 26, 0.4);
  scrollbar-color: rgba(94, 234, 212, 0.38) rgba(15, 23, 42, 0.45);
  scrollbar-width: thin;
}
.comparison-panel .compare-table { min-width: 1220px; }
.outcome-panel .compare-table { min-width: 760px; }
th, td {
  padding: 12px 14px;
  border-bottom-color: rgba(148, 163, 184, 0.1);
}
th {
  top: 0;
  color: #aebed2;
  background: rgba(8, 19, 34, 0.98);
  backdrop-filter: blur(12px);
}
tbody tr:nth-child(even) td { background: rgba(148, 163, 184, 0.018); }
tbody tr:hover td { background: rgba(94, 234, 212, 0.035); }
.comparison-panel .compare-table th:nth-child(3),
.comparison-panel .compare-table td:nth-child(3) { background-color: rgba(246, 196, 83, 0.045); }
.comparison-panel .compare-table th:nth-child(4),
.comparison-panel .compare-table td:nth-child(4),
.comparison-panel .compare-table th:nth-child(5),
.comparison-panel .compare-table td:nth-child(5) { background-color: rgba(245, 158, 11, 0.035); }
.comparison-panel .compare-table th:nth-child(6),
.comparison-panel .compare-table td:nth-child(6),
.comparison-panel .compare-table th:nth-child(7),
.comparison-panel .compare-table td:nth-child(7) { background-color: rgba(34, 211, 238, 0.035); }
.comparison-panel .compare-table th:nth-child(8),
.comparison-panel .compare-table td:nth-child(8),
.comparison-panel .compare-table th:nth-child(9),
.comparison-panel .compare-table td:nth-child(9) { background-color: rgba(52, 211, 153, 0.035); }
.rate-cell strong { font-size: 15px; }
.rate-cell small {
  max-width: 160px;
  line-height: 1.45;
}
.diff-cell {
  font-variant-numeric: tabular-nums;
  letter-spacing: 0.01em;
}
.comparison-notes {
  display: grid;
  grid-template-columns: minmax(0, 0.8fr) minmax(0, 1.2fr);
  gap: 10px;
  margin-top: 14px;
}
.comparison-notes .shadow-path,
.outcome-panel > .shadow-path {
  margin: 0;
  padding: 11px 13px;
  border: 1px solid rgba(148, 163, 184, 0.1);
  border-radius: 12px;
  background: rgba(7, 17, 31, 0.38);
  line-height: 1.75;
  word-break: normal;
}
footer {
  margin-top: 22px;
  padding: 16px 4px 0;
  border-top: 1px solid rgba(148, 163, 184, 0.1);
  text-align: center;
}
@media (max-width: 1100px) {
  .shadow-hero { align-items: flex-start; flex-direction: column; }
  .shadow-actions { justify-content: flex-start; }
  .inputs { grid-template-columns: repeat(2, minmax(0, 1fr)); }
}
@media (max-width: 680px) {
  .wrap { width: min(100% - 22px, 1580px); margin-top: 11px; }
  .shadow-hero { min-height: auto; padding: 18px; border-radius: 19px; }
  .shadow-brand { align-items: flex-start; min-width: 0; }
  .logo-badge { width: 46px; height: 46px; border-radius: 14px; font-size: 24px; }
  .shadow-actions { width: 100%; display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); }
  .user-label { grid-column: 1 / -1; }
  .nav-btn { justify-content: center; text-align: center; }
  .shadow-panel { padding: 16px; border-radius: 18px; }
  .section-head { align-items: flex-start; gap: 10px; }
  .inputs { grid-template-columns: 1fr; }
  .model-status-card { min-height: 112px; }
  .comparison-notes { grid-template-columns: 1fr; }
}
@media (prefers-reduced-motion: reduce) {
  *, *::before, *::after { scroll-behavior: auto !important; transition: none !important; }
}
"""


ESTIMATOR_DASHBOARD_POLISH_CSS = """
html {
  color-scheme: dark;
}
body {
  overflow-x: hidden;
  background:
    radial-gradient(circle at 88% 2%, rgba(245, 158, 11, 0.15), transparent 27rem),
    radial-gradient(circle at 4% 18%, rgba(14, 116, 144, 0.16), transparent 30rem),
    linear-gradient(155deg, #07111f 0%, #0a1425 48%, #080f1b 100%);
}
body::before {
  content: "";
  position: fixed;
  inset: 0;
  pointer-events: none;
  opacity: 0.16;
  background-image:
    linear-gradient(rgba(148, 163, 184, 0.05) 1px, transparent 1px),
    linear-gradient(90deg, rgba(148, 163, 184, 0.05) 1px, transparent 1px);
  background-size: 44px 44px;
  mask-image: linear-gradient(to bottom, black, transparent 72%);
}
.wrap {
  position: relative;
  width: min(1480px, calc(100% - 40px));
  margin: 24px auto 48px;
}
.dashboard-hero {
  position: relative;
  isolation: isolate;
  overflow: hidden;
  min-height: 142px;
  padding: 22px 24px;
  border: 1px solid rgba(246, 196, 83, 0.22);
  border-radius: 24px;
  background: linear-gradient(110deg, rgba(17, 31, 51, 0.98), rgba(11, 24, 43, 0.9));
  box-shadow: 0 24px 70px rgba(0, 0, 0, 0.28), inset 0 1px rgba(255, 255, 255, 0.04);
}
.dashboard-hero::after {
  content: "";
  position: absolute;
  z-index: -1;
  width: 390px;
  height: 390px;
  inset: -250px -70px auto auto;
  border-radius: 50%;
  background: radial-gradient(circle, rgba(246, 196, 83, 0.28), transparent 68%);
}
.header-brand { min-width: 315px; gap: 16px; }
.logo-badge {
  flex: 0 0 auto;
  width: 58px;
  height: 58px;
  border-radius: 18px;
  color: #f6c453;
  background: linear-gradient(145deg, rgba(245, 158, 11, 0.23), rgba(14, 116, 144, 0.2));
  border-color: rgba(246, 196, 83, 0.42);
  box-shadow: 0 16px 34px rgba(245, 158, 11, 0.13);
  font-size: 28px;
}
.brand-copy { min-width: 0; }
.brand-kicker,
.section-kicker {
  display: block;
  color: #67e8f9;
  font-size: 11px;
  font-weight: 800;
  letter-spacing: 0.06em;
}
h1 {
  margin: 2px 0 7px;
  font-size: clamp(20px, 2vw, 28px);
  line-height: 1.35;
  background: none;
  color: #f8fafc;
  -webkit-text-fill-color: currentColor;
}
h1 span { color: #f6c453; }
.status-pill {
  gap: 7px;
  padding: 5px 10px;
  background: rgba(16, 185, 129, 0.1);
  border-color: rgba(52, 211, 153, 0.24);
  font-size: 11px;
}
.status-dot { box-shadow: 0 0 12px rgba(52, 211, 153, 0.75); }
.status-pill.warning {
  color: #fda4af;
  border-color: rgba(251, 113, 133, 0.25);
  background: rgba(225, 29, 72, 0.1);
}
.status-pill.warning .status-dot {
  background: #fb7185;
  box-shadow: 0 0 12px rgba(251, 113, 133, 0.7);
}
.meta {
  flex: 1;
  justify-content: flex-end;
  flex-wrap: wrap;
  gap: 12px;
}
#freshness-content { min-width: 270px; }
.meta-time {
  display: grid;
  gap: 2px;
  padding: 9px 12px;
  border: 1px solid rgba(148, 163, 184, 0.13);
  border-radius: 13px;
  color: var(--text-sub);
  background: rgba(7, 17, 31, 0.42);
  text-align: right;
}
.meta-time span { font-size: 10px; color: #67e8f9; }
.meta-time strong { color: #e2e8f0; font-size: 12px; font-weight: 750; }
.meta-time small { color: #7f91a8; font-size: 10px; }
.header-actions {
  display: flex;
  justify-content: flex-end;
  align-items: center;
  flex-wrap: wrap;
  gap: 8px;
}
.user-label {
  display: inline-flex;
  align-items: center;
  gap: 8px;
  min-height: 38px;
  padding: 8px 11px;
  border: 1px solid rgba(148, 163, 184, 0.13);
  border-radius: 12px;
  color: var(--text-sub);
  background: rgba(7, 17, 31, 0.42);
  font-size: 12px;
}
.user-label strong { color: var(--text-main); }
.user-avatar { color: #f6c453; font-size: 10px; }
.nav-btn {
  min-height: 38px;
  padding: 9px 14px;
  border-radius: 11px;
  background: linear-gradient(135deg, #d99622, #b86e12);
  color: #fff8e7;
  border: 1px solid rgba(251, 191, 36, 0.22);
  box-shadow: 0 10px 24px rgba(217, 150, 34, 0.17);
  transition: transform 160ms ease, border-color 160ms ease, box-shadow 160ms ease;
}
.nav-btn.secondary {
  color: #dce8f5;
  background: rgba(15, 31, 52, 0.72);
  border-color: rgba(148, 163, 184, 0.15);
}
.nav-btn:hover {
  transform: translateY(-1px);
  border-color: rgba(246, 196, 83, 0.52);
  box-shadow: 0 12px 28px rgba(217, 150, 34, 0.2);
}
.nav-btn:focus-visible,
button:focus-visible,
input:focus-visible,
select:focus-visible,
textarea:focus-visible {
  outline: 3px solid rgba(103, 232, 249, 0.22);
  outline-offset: 2px;
}
.surface-panel,
section,
.group-control-card {
  border: 1px solid rgba(148, 163, 184, 0.12);
  border-radius: 22px;
  background: linear-gradient(155deg, rgba(17, 31, 51, 0.94), rgba(12, 24, 42, 0.94));
  box-shadow: 0 18px 48px rgba(0, 0, 0, 0.22), inset 0 1px rgba(255, 255, 255, 0.03);
}
.market-pulse {
  padding: 20px;
  border-top-color: rgba(246, 196, 83, 0.42);
}
.market-pulse .section-head { margin-bottom: 15px; }
.section-head { gap: 12px; }
.section-head h2 {
  margin-top: 2px;
  font-size: 18px;
  line-height: 1.45;
}
.badge {
  flex: 0 0 auto;
  padding: 5px 11px;
  color: #67e8f9;
  border-color: rgba(34, 211, 238, 0.22);
  background: rgba(8, 145, 178, 0.1);
}
.badge-live { color: #6ee7b7; border-color: rgba(52, 211, 153, 0.24); background: rgba(16, 185, 129, 0.1); }
.badge-live span { display: inline-block; margin-left: 4px; font-size: 8px; }
.top-ticker { margin: 0; }
.inputs {
  grid-template-columns: repeat(auto-fit, minmax(170px, 1fr));
  gap: 10px;
}
.input-card {
  position: relative;
  overflow: hidden;
  justify-content: space-between;
  min-height: 122px;
  padding: 14px 15px;
  border-color: rgba(148, 163, 184, 0.12);
  border-radius: 16px;
  background: rgba(7, 17, 31, 0.52);
  box-shadow: inset 0 1px rgba(255, 255, 255, 0.025);
}
.input-card::after {
  content: "";
  position: absolute;
  width: 72px;
  height: 72px;
  inset: auto auto -44px -28px;
  border-radius: 50%;
  background: rgba(103, 232, 249, 0.055);
}
.input-card:hover {
  transform: translateY(-1px);
  border-color: rgba(103, 232, 249, 0.26);
}
.input-card-head {
  display: flex;
  align-items: center;
  gap: 8px;
  min-width: 0;
}
.input-icon {
  flex: 0 0 auto;
  display: grid;
  place-items: center;
  width: 28px;
  height: 28px;
  border-radius: 9px;
  color: #f6c453;
  background: rgba(246, 196, 83, 0.1);
  font-size: 13px;
}
.input-card strong {
  margin: 6px 0 3px;
  font-size: clamp(18px, 1.55vw, 23px);
  font-variant-numeric: tabular-nums;
}
.input-card strong .settlement-value {
  color: #93a7be;
  font-size: 10px;
  font-weight: 800;
}
.input-card.observed {
  border-color: rgba(52, 211, 153, 0.19);
  background: linear-gradient(155deg, rgba(16, 185, 129, 0.085), rgba(7, 17, 31, 0.52));
}
.input-card.estimated {
  border-color: rgba(246, 196, 83, 0.23);
  background: linear-gradient(155deg, rgba(245, 158, 11, 0.09), rgba(7, 17, 31, 0.52));
}
.input-card.no-data { border-style: dashed; }
.input-health-panel {
  margin-top: 4px;
  padding: 16px;
  border-radius: 17px;
  background: rgba(5, 14, 27, 0.52);
  box-shadow: none;
}
.input-health-panel.health-healthy { border-color: rgba(52, 211, 153, 0.22); }
.input-health-panel.health-degraded { border-color: rgba(251, 191, 36, 0.3); }
.input-health-panel.health-critical { border-color: rgba(251, 113, 133, 0.38); }
.input-health-head {
  display: flex;
  justify-content: space-between;
  align-items: center;
  gap: 12px;
}
.input-health-head h3 { margin: 2px 0 0; font-size: 15px; }
.input-health-panel > p { margin: 6px 0 12px; color: var(--text-sub); font-size: 11px; }
.health-summary {
  padding: 5px 10px;
  border-radius: 999px;
  color: #6ee7b7;
  background: rgba(16, 185, 129, 0.1);
  border: 1px solid rgba(52, 211, 153, 0.22);
  font-size: 11px;
  font-weight: 800;
}
.health-degraded > .input-health-head .health-summary {
  color: #fde68a; background: rgba(245, 158, 11, 0.1); border-color: rgba(251, 191, 36, 0.24);
}
.health-critical > .input-health-head .health-summary {
  color: #fda4af; background: rgba(225, 29, 72, 0.1); border-color: rgba(251, 113, 133, 0.28);
}
.health-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(145px, 1fr)); gap: 8px; }
.health-card {
  display: grid;
  gap: 3px;
  min-width: 0;
  padding: 10px 11px;
  border: 1px solid rgba(148, 163, 184, 0.1);
  border-radius: 12px;
  background: rgba(15, 29, 48, 0.62);
}
.health-card span, .health-card small { color: var(--text-sub); font-size: 10px; }
.health-card strong { color: #6ee7b7; font-size: 12px; }
.health-card.health-degraded strong,
.health-card.health-available_proxy strong,
.health-card.health-partial strong,
.health-card.health-historical_only strong,
.health-card.health-excluded_by_contract strong,
.health-card.health-quiet_or_no_data strong { color: #fde68a; }
.health-card.health-critical strong,
.health-card.health-no_data strong,
.health-card.health-stale strong { color: #fda4af; }
.model-input-audit {
  margin-top: 12px;
  padding: 16px;
  border: 1px solid rgba(103, 232, 249, 0.17);
  border-radius: 17px;
  background: rgba(5, 14, 27, 0.56);
}
.model-input-audit > p {
  margin: -5px 0 13px;
  color: var(--text-sub);
  font-size: 11px;
  line-height: 1.8;
}
.model-input-audit .section-head h3 {
  margin: 2px 0 0;
  color: #e8f0f9;
  font-size: 15px;
}
.model-input-books {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 12px;
}
.model-input-book {
  min-width: 0;
}
.model-input-book h3 {
  margin: 0 0 8px;
  color: #67e8f9;
  font-size: 13px;
}
.input-audit-table {
  min-width: 880px;
  white-space: normal;
}
.input-audit-table th,
.input-audit-table td {
  vertical-align: top;
  padding: 10px;
  font-size: 10px;
  line-height: 1.65;
}
.input-audit-table td > small,
.input-audit-table td > code {
  display: block;
  margin-top: 3px;
  color: #7f91a8;
  font-size: 9px;
  overflow-wrap: anywhere;
  white-space: normal;
}
.audit-value {
  display: block;
  color: #f4cf74;
  font-size: 12px;
  font-variant-numeric: tabular-nums;
}
.audit-status {
  display: inline-block;
  padding: 3px 7px;
  border: 1px solid rgba(148, 163, 184, 0.16);
  border-radius: 999px;
  color: #aebed2;
  white-space: nowrap;
}
.audit-observed { color: #6ee7b7; border-color: rgba(52, 211, 153, 0.24); }
.audit-estimated { color: #fde68a; border-color: rgba(251, 191, 36, 0.26); }
.audit-excluded { color: #fde68a; border-color: rgba(251, 191, 36, 0.26); }
.audit-no_data { color: #fda4af; border-color: rgba(251, 113, 133, 0.25); }
.group-model-audit { border-color: rgba(246, 196, 83, 0.18); }
.group-audit-table { min-width: 760px; }
.group-control-card {
  position: relative;
  padding: 18px 20px;
  border-radius: 19px;
  box-shadow: 0 14px 36px rgba(0, 0, 0, 0.18);
}
.group-control-copy { gap: 5px; }
.group-control-copy .section-head { margin-bottom: 4px; }
.group-control-copy strong { color: #e5edf6; font-size: 13px; }
.group-control-copy small { line-height: 1.65; }
.dashboard-grid {
  grid-template-columns: minmax(0, 1.15fr) minmax(420px, 0.85fr);
  gap: 18px;
}
.dashboard-grid section { margin-bottom: 0; }
.table-section { padding: 20px; border-top-color: rgba(103, 232, 249, 0.26); }
.table-wrap {
  overflow: auto;
  border-color: rgba(148, 163, 184, 0.11);
  border-radius: 14px;
  background: rgba(6, 14, 26, 0.4);
  scrollbar-color: rgba(246, 196, 83, 0.35) rgba(15, 23, 42, 0.45);
  scrollbar-width: thin;
}
th, td { padding: 13px 14px; border-bottom-color: rgba(148, 163, 184, 0.09); }
th {
  color: #aebed2;
  background: rgba(8, 19, 34, 0.97);
  position: sticky;
  top: 0;
  z-index: 1;
}
tbody tr:nth-child(even) td { background: rgba(148, 163, 184, 0.018); }
tbody tr:hover td { background: rgba(103, 232, 249, 0.035); }
.table-section tbody td:first-child strong { color: #e6edf5; font-size: 14px; }
.rate-cell { min-width: 190px; }
.rate-cell.cash { background: rgba(52, 211, 153, 0.025); }
.rate-cell.tomorrow { background: rgba(96, 165, 250, 0.025); }
.rate-cell strong { color: #f6c453; font-size: 18px; font-variant-numeric: tabular-nums; }
.rate-cell small { margin-top: 3px; color: #7f91a8; }
.side-column section { padding: 20px; }
.group-grid { grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 10px; }
.feed-card {
  min-width: 0;
  padding: 13px;
  border-color: rgba(148, 163, 184, 0.1);
  border-radius: 14px;
  background: rgba(7, 17, 31, 0.48);
}
.feed-card h3 { margin: 0 0 7px; color: #f6c453; line-height: 1.6; }
.feed-card li { line-height: 1.75; border-top-color: rgba(148, 163, 184, 0.08); }
.activity-freshness { line-height: 1.6; }
footer { text-align: center; border-top-color: rgba(148, 163, 184, 0.1); }
@media (max-width: 1180px) {
  .dashboard-hero { align-items: flex-start; flex-direction: column; }
  .meta { width: 100%; justify-content: space-between; }
  .dashboard-grid { grid-template-columns: 1fr; }
  .side-column .group-grid { grid-template-columns: repeat(2, minmax(0, 1fr)); }
  .model-input-books { grid-template-columns: 1fr; }
}
@media (max-width: 760px) {
  .wrap { width: min(100% - 22px, 1480px); margin-top: 11px; }
  .dashboard-hero { min-height: auto; padding: 18px; border-radius: 19px; }
  .header-brand { min-width: 0; align-items: flex-start; }
  .logo-badge { width: 46px; height: 46px; border-radius: 14px; font-size: 22px; }
  .meta, #freshness-content { width: 100%; min-width: 0; }
  .header-actions { width: 100%; display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); }
  .user-label { grid-column: 1 / -1; }
  .nav-btn { justify-content: center; text-align: center; }
  .market-pulse, .table-section, .side-column section { padding: 16px; border-radius: 18px; }
  .inputs { display: flex; overflow-x: auto; scroll-snap-type: x proximity; padding-bottom: 5px; }
  .input-card { flex: 0 0 min(76vw, 235px); min-height: 112px; scroll-snap-align: start; }
  .group-control-card { align-items: stretch; padding: 16px; }
  .group-control-card form, .group-control-card .nav-btn { width: 100%; }
  .side-column .group-grid { grid-template-columns: 1fr; }
  .section-head { align-items: flex-start; }
}
@media (max-width: 460px) {
  .header-actions { grid-template-columns: 1fr; }
  .user-label { grid-column: auto; }
  .section-head { flex-direction: column; }
  .badge { align-self: flex-start; }
}
@media (prefers-reduced-motion: reduce) {
  *, *::before, *::after { scroll-behavior: auto !important; animation: none !important; transition: none !important; }
}
"""


def render_shadow_page(
    live_state: dict[str, Any],
    *,
    home_path: str,
    shadow_path: str,
    shadow_data_path: str,
    shadow_estimate_path: str,
    logout_path: str = "/logout",
    user_session: str | None = None,
    shadow_state_path: Path | None = None,
    research_shadow_state_path: Path | None = None,
    research_shadow_data_path: str | None = None,
    ml_shadow_state_path: Path | None = None,
    ml_shadow_data_path: str | None = None,
    estimate_fragment: bool = False,
) -> bytes:
    """Operator page: one unified table for live + all shadows."""

    previous_payload = load_shadow_dashboard_payload(
        shadow_state_path or DEFAULT_SHADOW_STATE
    )
    research_path = research_shadow_state_path or DEFAULT_RESEARCH_SHADOW_STATE
    research_payload = load_shadow_dashboard_payload(research_path)
    ml_path = ml_shadow_state_path or DEFAULT_ML_SHADOW_STATE_PATH
    ml_payload = load_shadow_dashboard_payload(ml_path)

    model_specs = [
        ("سایه ۱ — مدل قبلی", previous_payload, "rgba(245,158,11,0.45)"),
        ("سایه ۲ — بازگشایی صبح", research_payload, "rgba(6,182,212,0.45)"),
        ("سایه ۳ — یادگیری ماشین", ml_payload, "rgba(16,185,129,0.45)"),
    ]
    live_window = fa_datetime(live_state.get("window_end_utc") if isinstance(live_state, dict) else None)
    live_card = f"""
    <article class="input-card model-status-card live-model-card" style="--model-accent:#f6c453">
      <span class="model-label">مدل اصلی (مرجع)</span>
      <strong>زنده</strong>
      <small>پایهٔ مقایسهٔ جدول</small>
      <small>پنجره: {html.escape(live_window)}</small>
    </article>
    """
    status_cards = live_card + "".join(
        _shadow_status_card(title=title, payload=payload, accent=accent)
        for title, payload, accent in model_specs
    )
    table_rows = render_unified_shadow_compare_table(
        live_state if isinstance(live_state, dict) else {},
        [(title, payload) for title, payload, _ in model_specs],
    )
    header_cols = "".join(
        f"<th>{html.escape(title)}</th><th>اختلاف با اصلی</th>"
        for title, _, _ in model_specs
    )
    panels = f"""
    <section class="shadow-panel comparison-panel">
      <div class="section-head">
        <div>
          <h2>جدول مقایسهٔ یکپارچه</h2>
          <p class="shadow-subtitle">مدل اصلی و هر سه سایه در یک جدول — دادهٔ زندهٔ یکسان</p>
        </div>
        <span class="badge">۴ ستون نرخ</span>
      </div>
      <div class="inputs">{status_cards}</div>
      <div class="table-wrap">
        <table class="compare-table">
          <thead>
            <tr>
              <th>نوع کالا</th>
              <th>تسویه</th>
              <th>مدل اصلی</th>
              {header_cols}
            </tr>
          </thead>
          <tbody>{table_rows}</tbody>
        </table>
      </div>
      <div class="comparison-notes">
        <p class="shadow-path">اختلاف = (سایه − اصلی) ÷ اصلی · علامت مثبت یعنی سایه بالاتر از اصلی است.</p>
        <p class="shadow-path"><strong>این ستون معیار دقت نیست.</strong> فقط واگرایی از کتاب
        اصلیِ کالیبره‌شده را نشان می‌دهد؛ اگر مدل اصلی خطا داشته باشد، سایهٔ دقیق‌تر
        «اختلاف بیشتر» نشان می‌دهد. تنها معیار معتبر برای ارتقا، ارزیابی هر مدل در
        برابر معاملهٔ واقعی است که در جدول زیر می‌آید.</p>
      </div>
    </section>
    {render_model_outcome_panel(live_state if isinstance(live_state, dict) else {})}
    """
    if estimate_fragment:
        return f"""
        <div id="table-fragment">{panels}</div>
        """.encode("utf-8")

    user_badge = (
        f"<span class='user-label'><span class='user-avatar' aria-hidden='true'>◉</span>"
        f"<span>کاربر <strong>{html.escape(user_session or 'bahar')}</strong></span></span>"
    )
    research_link = ""
    if research_shadow_data_path:
        research_link = (
            f"<a class='nav-btn secondary' href='{html.escape(research_shadow_data_path)}'>"
            f"JSON سایه ۲</a> "
        )
    ml_link = ""
    if ml_shadow_data_path:
        ml_link = (
            f"<a class='nav-btn secondary' href='{html.escape(ml_shadow_data_path)}'>"
            f"JSON سایه ۳</a> "
        )
    navigation = (
        f"<nav class='shadow-actions' aria-label='ناوبری مدل‌های سایه'>{user_badge} "
        f"<a class='nav-btn secondary' href='{html.escape(home_path)}'>بازگشت به مدل اصلی</a> "
        f"<a class='nav-btn secondary' href='{html.escape(shadow_data_path)}'>JSON سایه ۱</a> "
        f"{research_link}"
        f"{ml_link}"
        f"<a class='nav-btn secondary' href='{html.escape(logout_path)}'>خروج</a></nav>"
    )
    document = f"""<!doctype html>
<html lang="fa" dir="rtl">
<head>
<meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>پایش مدل‌های سایه</title>
<style>
@import url('https://cdn.jsdelivr.net/gh/rastikerdar/vazirmatn@v33.003/Vazirmatn-font-face.css');
:root {{
  --bg-deep: #0b1329; --bg-surface: rgba(15, 23, 42, 0.85); --bg-card: #141f36;
  --border-line: rgba(255, 255, 255, 0.08); --border-gold: rgba(245, 158, 11, 0.35);
  --text-main: #f8fafc; --text-sub: #94a3b8; --accent-gold: #f59e0b;
  --accent-cyan: #06b6d4; --accent-emerald: #10b981; --accent-rose: #f43f5e;
}}
* {{ box-sizing: border-box; }}
body {{
  margin: 0; background: radial-gradient(circle at 50% -10%, #312e81 0%, #0b1329 70%);
  color: var(--text-main); font-family: Vazirmatn, system-ui, sans-serif; min-height: 100vh;
}}
.wrap {{ width: min(1680px, 98%); margin: 16px auto 40px; }}
header {{
  display:flex; justify-content:space-between; align-items:center; gap:16px; margin-bottom:16px;
  padding:14px 20px; background:var(--bg-surface); border:1px solid rgba(99,102,241,0.45);
  border-radius:16px;
}}
header h1 {{ margin:0; font-size:20px; }}
header p {{ margin:4px 0 0; color:var(--text-sub); font-size:12px; }}
.nav-btn {{
  display:inline-block; padding:8px 12px; border-radius:10px; text-decoration:none;
  background:rgba(99,102,241,0.2); color:var(--text-main); border:1px solid rgba(99,102,241,0.45);
  font-size:12px; font-weight:700;
}}
.nav-btn.secondary {{ background:rgba(148,163,184,0.12); border-color:var(--border-line); }}
.inputs {{ display:grid; grid-template-columns:repeat(auto-fit,minmax(180px,1fr)); gap:10px; margin-bottom:14px; }}
.input-card {{
  background:var(--bg-card); border:1px solid var(--border-line); border-radius:12px; padding:12px;
  display:flex; flex-direction:column; gap:4px;
}}
.input-card span,.input-card small {{ color:var(--text-sub); font-size:11px; }}
.input-card strong {{ font-size:18px; color:var(--accent-gold); direction:ltr; text-align:right; }}
.input-card.no-data strong {{ color:var(--accent-rose); }}
.shadow-panel {{
  background:var(--bg-card); border:1px solid var(--border-line); border-radius:16px;
  padding:16px; margin-bottom:18px;
}}
.section-head {{ display:flex; justify-content:space-between; align-items:flex-start; gap:10px; margin-bottom:10px; }}
.section-head h2 {{ margin:0; font-size:17px; }}
.shadow-subtitle {{ margin:6px 0 0; color:var(--text-sub); font-size:12px; }}
.badge {{
  display:inline-block; padding:3px 10px; border-radius:99px; background:rgba(99,102,241,0.15);
  border:1px solid rgba(99,102,241,0.4); color:#a5b4fc; font-size:11px; font-weight:600;
}}
.table-wrap {{ overflow-x:auto; border-radius:12px; border:1px solid var(--border-line); }}
table {{ width:100%; border-collapse:collapse; white-space:nowrap; }}
th, td {{ padding:10px 12px; border-bottom:1px solid var(--border-line); text-align:right; font-size:12px; }}
th {{ color:var(--text-sub); background:rgba(15,23,42,0.95); position:sticky; top:0; z-index:1; }}
.compare-table th:nth-child(3), .compare-table td.col-live strong {{ color:var(--accent-gold); }}
.compare-table th:nth-child(4), .compare-table th:nth-child(5) {{ color:#fbbf24; }}
.compare-table th:nth-child(6), .compare-table th:nth-child(7) {{ color:#22d3ee; }}
.compare-table th:nth-child(8), .compare-table th:nth-child(9) {{ color:#34d399; }}
.rate-cell strong {{ display:block; font-size:15px; color:var(--accent-gold); direction:ltr; text-align:right; }}
.rate-cell small {{ display:block; color:var(--text-sub); font-size:10px; margin-top:2px; max-width:180px; overflow:hidden; text-overflow:ellipsis; }}
.diff-cell {{ direction:ltr; text-align:right; font-weight:700; }}
.diff-up {{ color:var(--accent-rose); }}
.diff-down {{ color:var(--accent-emerald); }}
.diff-flat {{ color:var(--text-sub); }}
.missing {{ color:var(--accent-rose); }}
.shadow-path {{ margin:12px 0 0; color:var(--text-sub); font-size:11px; word-break:break-all; }}
footer {{ margin-top:18px; color:var(--text-sub); font-size:12px; }}
{SHADOW_DASHBOARD_POLISH_CSS}
</style>
</head>
<body>
<main class="wrap">
  <header class="shadow-hero">
    <div class="shadow-brand">
      <div class="logo-badge" aria-hidden="true">◌</div>
      <div>
      <span class="eyebrow">آزمایشگاه مدل</span>
      <h1>پایش مدل‌های سایه</h1>
      <p>جدول یکپارچهٔ مقایسه — مدل اصلی و سه سایه روی دادهٔ زندهٔ یکسان</p>
      <p>سایه ۱ = مدل قبلی · سایه ۲ = بازگشایی صبح · سایه ۳ = یادگیری ماشین</p>
      </div>
    </div>
    {navigation}
  </header>
  <div id="estimate-content">{panels}</div>
  <footer>مدل اصلی همچنان تنها منبع نرخ نمایشی کاربر است.</footer>
</main>
<script>
async function refreshShadowView() {{
  try {{
    const response = await fetch({json.dumps(shadow_estimate_path)}, {{cache: "no-store"}});
    if (!response.ok) return;
    const htmlText = await response.text();
    const doc = new DOMParser().parseFromString(htmlText, "text/html");
    const newTable = doc.getElementById("table-fragment");
    if (newTable && document.getElementById("estimate-content")) {{
      document.getElementById("estimate-content").innerHTML = newTable.innerHTML;
    }}
  }} catch (_) {{}}
}}
window.setInterval(refreshShadowView, 15000);
</script>
</body>
</html>"""
    return document.encode("utf-8")


HERAT_GOLD_CHARTS_CSS = """/* Stage 9 - Pro HTML5 canvas chart studio, no external assets */
.charts-studio-panel { display: grid; gap: 4px; padding: 6px 10px; min-width: 0; }
.charts-dock {
  position: sticky;
  top: 4px;
  z-index: 30;
  display: grid;
  gap: 3px;
  padding: 4px 8px;
  border-radius: 14px;
  background: rgba(9, 16, 33, 0.95);
  border: 1px solid var(--border-line);
  backdrop-filter: blur(14px);
  min-width: 0;
}
.charts-dock-row {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 4px 6px;
  min-width: 0;
}
.charts-dock-top { gap: 4px 6px; }
.charts-dock-tools { gap: 4px; }
.charts-dock .chart-pills { gap: 4px; }
.charts-dock .chart-pill { padding: 2px 7px; font-size: 10.5px; line-height: 1.4; }
.charts-dock #charts-studio-status { padding: 2px 8px; font-size: 10px; white-space: nowrap; }
.charts-dock-title {
  margin: 0;
  font-size: 13px;
  font-weight: 800;
  line-height: 1.4;
  color: var(--accent-gold);
  white-space: nowrap;
}
.chart-popover-wrap { position: relative; display: inline-flex; min-width: 0; }
.chart-popover-trigger.is-active {
  color: #e0f2fe;
  border-color: var(--accent-cyan);
  background: rgba(6, 182, 212, 0.16);
}
.chart-popover-panel {
  position: absolute;
  top: calc(100% + 6px);
  inset-inline-start: 0;
  z-index: 45;
  display: grid;
  grid-template-columns: minmax(0, 1fr);
  align-items: start;
  align-content: start;
  justify-items: start;
  gap: 8px;
  width: max-content;
  max-width: min(560px, calc(100vw - 24px));
  padding: 10px 12px;
  border-radius: 14px;
  background: rgba(8, 15, 30, 0.98);
  border: 1px solid rgba(6, 182, 212, 0.32);
  box-shadow: 0 18px 48px rgba(2, 6, 23, 0.75);
  min-width: 0;
}
.chart-popover-pills { width: min(520px, calc(100vw - 24px)); }
.charts-toolbar-group { display: grid; gap: 6px; min-width: 0; }
.charts-toolbar-label { font-size: 10px; color: var(--text-sub); }
.chart-pills { display: flex; flex-wrap: wrap; gap: 6px; min-width: 0; }
.chart-pill {
  cursor: pointer;
  font: inherit;
  font-size: 11px;
  padding: 5px 11px;
  border-radius: 999px;
  color: var(--text-main);
  background: rgba(15, 23, 42, 0.9);
  border: 1px solid var(--border-line);
  transition: border-color 0.2s ease, background 0.2s ease, color 0.2s ease;
}
.chart-pill:hover { border-color: var(--accent-gold); }
.chart-pill.is-active {
  color: #0b1426;
  background: linear-gradient(135deg, #fbbf24, #f59e0b);
  border-color: #f59e0b;
  font-weight: 800;
}
.chart-pill.is-effective {
  color: #e0f2fe;
  background: rgba(6, 182, 212, 0.18);
  border-color: var(--accent-cyan);
  border-style: dashed;
  box-shadow: 0 0 0 1px rgba(6, 182, 212, 0.32);
}
.chart-pill-toggle.is-active {
  color: #e0f2fe;
  background: rgba(6, 182, 212, 0.22);
  border-color: var(--accent-cyan);
  font-weight: 700;
}
.chart-action-pill { border-style: dashed; }
.chart-reset-zoom { border-style: dashed; }
.charts-prefs-drawer {
  position: absolute;
  top: calc(100% + 6px);
  inset-inline-start: auto;
  inset-inline-end: 0;
  z-index: 45;
  width: min(540px, calc(100vw - 24px));
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(150px, 1fr));
  align-items: start;
  align-content: start;
  justify-items: start;
  gap: 8px 12px;
  padding: 10px 12px;
  border-radius: 14px;
  background: rgba(8, 15, 30, 0.98);
  border: 1px solid rgba(251, 191, 36, 0.32);
  box-shadow: 0 18px 48px rgba(2, 6, 23, 0.75);
  min-width: 0;
}
.charts-prefs-group { display: grid; gap: 6px; align-content: start; justify-items: start; min-width: 0; }
.chart-pref-pill {
  cursor: pointer;
  font: inherit;
  font-size: 11px;
  padding: 4px 10px;
  border-radius: 999px;
  color: var(--text-main);
  background: rgba(11, 19, 41, 0.9);
  border: 1px solid var(--border-line);
}
.chart-pref-pill.is-active {
  color: #0b1426;
  font-weight: 800;
  background: linear-gradient(135deg, #22d3ee, #06b6d4);
  border-color: #22d3ee;
}
.chart-prefs-toggles { display: grid; gap: 4px; }
.chart-pref-toggle {
  display: flex;
  align-items: center;
  gap: 6px;
  font-size: 11px;
  color: var(--text-sub);
}
.charts-effective-banner {
  font-size: 10.5px;
  line-height: 1.5;
  padding: 2px 10px;
  border-radius: 8px;
  color: var(--text-sub);
  background: rgba(6, 182, 212, 0.08);
  border: 1px solid rgba(6, 182, 212, 0.24);
  min-height: 0;
  overflow-wrap: anywhere;
}
.charts-effective-banner:empty { display: none; }
.charts-effective-banner[data-state="archive"] {
  color: #fcd34d;
  background: rgba(245, 158, 11, 0.1);
  border-color: rgba(245, 158, 11, 0.3);
}
.charts-stage {
  display: grid;
  grid-template-columns: minmax(0, 1fr);
  gap: 14px;
  min-width: 0;
}
.charts-stage.is-compare { grid-template-columns: minmax(0, 1fr); }
.chart-card {
  display: grid;
  gap: 4px;
  padding: 6px 9px;
  border-radius: 18px;
  background: linear-gradient(160deg, rgba(15, 23, 42, 0.94), rgba(11, 20, 38, 0.96));
  border: 1px solid var(--border-line);
  min-width: 0;
}
.chart-card:fullscreen {
  padding: 18px;
  border-radius: 0;
  background: #07101f;
  align-content: start;
}
.chart-card-compare { border-color: rgba(16, 185, 129, 0.35); }
.chart-card > header.chart-card-head {
  margin: 0;
  padding: 0;
  background: none;
  border: none;
  box-shadow: none;
  backdrop-filter: none;
  border-radius: 0;
}
.chart-card-head {
  display: flex;
  flex-wrap: wrap;
  gap: 5px 6px;
  align-items: center;
  justify-content: flex-start;
  padding: 0;
  min-width: 0;
}
.chart-card-head h3 {
  margin: 0;
  font-size: 13px;
  font-weight: 800;
  white-space: nowrap;
}
.chart-card-actions { display: flex; flex-wrap: wrap; gap: 4px; margin-inline-start: auto; }
.chart-action {
  cursor: pointer;
  font: inherit;
  font-size: 10px;
  padding: 2px 7px;
  border-radius: 8px;
  color: var(--text-sub);
  background: rgba(11, 19, 41, 0.9);
  border: 1px solid var(--border-line);
}
.chart-action:hover { color: var(--text-main); border-color: var(--accent-cyan); }
.chart-span-badge {
  font-size: 10px;
  padding: 2px 8px;
  border-radius: 999px;
  color: var(--accent-cyan);
  border: 1px solid rgba(6, 182, 212, 0.35);
  background: rgba(6, 182, 212, 0.1);
  white-space: nowrap;
}
.chart-span-badge:empty { display: none; }
.chart-select-wrap {
  display: flex;
  align-items: center;
  gap: 4px;
  font-size: 10px;
  color: var(--text-sub);
  min-width: 0;
}
.chart-select-wrap select {
  font: inherit;
  font-size: 10.5px;
  padding: 3px 6px;
  border-radius: 8px;
  color: var(--text-main);
  background: #141f36;
  border: 1px solid var(--border-line);
  max-width: 140px;
}
.chart-kpi { display: flex; flex-wrap: wrap; gap: 4px; }
.chart-kpi-item {
  display: inline-flex;
  align-items: baseline;
  gap: 5px;
  padding: 2px 7px;
  border-radius: 7px;
  background: rgba(20, 31, 54, 0.72);
  border: 1px solid var(--border-line);
}
.chart-kpi-item b { font-size: 9px; font-weight: 600; color: var(--text-sub); }
.chart-kpi-item em {
  font-style: normal;
  font-size: 11px;
  font-weight: 800;
  color: var(--accent-gold);
}
.chart-kpi-item.is-up em { color: #6ee7b7; }
.chart-kpi-item.is-down em { color: #fca5a5; }
.chart-hud {
  position: absolute;
  top: 4px;
  inset-inline-start: 8px;
  max-width: calc(100% - 94px);
  pointer-events: none;
  z-index: 4;
  display: flex;
  flex-wrap: wrap;
  gap: 1px 6px;
  min-height: 0;
  padding: 1px 6px;
  border-radius: 6px;
  background: rgba(7, 15, 31, 0.72);
  font-size: 10px;
  line-height: 1.35;
  color: var(--text-sub);
}
.chart-hud-item b { color: var(--accent-cyan); font-weight: 700; margin-inline-end: 4px; }
.chart-hud-empty { font-size: 10px; opacity: 0.8; }
.chart-canvas-wrap {
  position: relative;
  width: 100%;
  max-width: 100%;
  border-radius: 14px;
  overflow: hidden;
  background: #0b1426;
  border: 1px solid rgba(148, 163, 184, 0.14);
}
.chart-canvas-wrap canvas {
  display: block;
  width: 100%;
  max-width: 100%;
  height: 420px;
  touch-action: none;
  cursor: crosshair;
}
#chart-canvas-compare { height: 440px; }
.chart-legend { display: flex; flex-wrap: wrap; gap: 10px; font-size: 10px; color: var(--text-sub); }
.chart-legend-item { display: flex; align-items: center; gap: 4px; }
.chart-legend-item i { width: 9px; height: 9px; border-radius: 2px; display: inline-block; }
.chart-status-detail { font-size: 10px; color: var(--text-sub); }
.charts-foot { margin: 0; font-size: 10px; color: var(--text-sub); line-height: 1.7; }
#charts-studio:fullscreen {
  padding: 12px;
  overflow: auto;
  background: #07101f;
  border-radius: 0;
}
#charts-studio:fullscreen .chart-canvas-wrap canvas {
  height: calc(100vh - 205px) !important;
}
#charts-studio:fullscreen #chart-canvas-compare {
  height: calc(100vh - 185px) !important;
}
#charts-studio:fullscreen .charts-dock { top: 0; }
@media (min-width: 1180px) {
  .charts-stage { grid-template-columns: repeat(2, minmax(0, 1fr)); }
  .charts-stage.is-compare { grid-template-columns: minmax(0, 1fr); }
  .chart-card-compare { grid-column: 1 / -1; }
}
@media (max-width: 720px) {
  .charts-dock,
  .charts-prefs-drawer { padding: 6px 8px; gap: 6px; }
  .charts-dock { position: static; }
  .chart-card { padding: 8px; border-radius: 14px; }
  .chart-card-head { align-items: flex-start; }
  .chart-select-wrap select { width: 100%; max-width: 100%; }
  .chart-canvas-wrap canvas { height: 320px; }
  #chart-canvas-compare { height: 340px; }
}
@media (min-width: 1000px) {
  body.workspace-charts-active .wrap { width: min(1560px, 98%); margin: 4px auto 10px; }
  body.workspace-charts-active .dashboard-hero {
    min-height: 0;
    padding: 5px 14px;
    margin-bottom: 5px;
    border-radius: 12px;
    gap: 8px;
  }
  body.workspace-charts-active .dashboard-hero .brand-kicker,
  body.workspace-charts-active .dashboard-hero .meta-time small { display: none; }
  body.workspace-charts-active .dashboard-hero .header-brand {
    min-width: 0;
    gap: 10px;
  }
  body.workspace-charts-active .dashboard-hero .logo-badge {
    width: 32px;
    height: 32px;
    border-radius: 9px;
    font-size: 16px;
  }
  body.workspace-charts-active .dashboard-hero h1 { font-size: 15px; margin: 0; line-height: 1.25; }
  body.workspace-charts-active .dashboard-hero .status-pill {
    padding: 2px 8px;
    font-size: 10px;
    margin-inline-start: 6px;
  }
  body.workspace-charts-active .dashboard-hero .brand-copy {
    display: flex;
    align-items: center;
    gap: 8px;
    flex-wrap: wrap;
  }
  body.workspace-charts-active .dashboard-hero #freshness-content { min-width: 0; }
  body.workspace-charts-active .dashboard-hero .meta { gap: 8px; }
  body.workspace-charts-active .dashboard-hero .meta-time {
    display: flex;
    align-items: center;
    gap: 6px;
    padding: 4px 10px;
    border-radius: 9px;
  }
  body.workspace-charts-active .dashboard-hero .nav-btn,
  body.workspace-charts-active .dashboard-hero .user-label {
    min-height: 28px;
    padding: 4px 10px;
    font-size: 11px;
    border-radius: 9px;
  }
  body.workspace-charts-active .workspace-tabs { margin: 0 0 5px; gap: 8px; }
  body.workspace-charts-active .workspace-tab {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 8px;
    padding: 4px 12px;
    border-radius: 10px;
    min-height: 0;
  }
  body.workspace-charts-active .workspace-tab-kicker,
  body.workspace-charts-active .workspace-tab small { display: none; }
  body.workspace-charts-active .workspace-tab strong {
    font-size: 12px;
    white-space: nowrap;
    overflow: hidden;
    text-overflow: ellipsis;
  }
  body.workspace-charts-active .workspace-tab > span { flex-shrink: 0; white-space: nowrap; }
  body.workspace-charts-active .workspace-tab > span * { white-space: nowrap; font-size: 10px; padding: 2px 7px; }
  body.workspace-charts-active .charts-dock-title { display: none; }
}
"""


WORKSPACE_TABS_CSS = """
/* Stage 4B - unified workspace tabs, executive strip, and filter pills */
[hidden] { display: none !important; }
.workspace-tabs {
  display: grid;
  grid-template-columns: repeat(4, minmax(0, 1fr));
  gap: 10px;
  margin: 0 0 16px;
}
.workspace-tab {
  display: grid;
  gap: 4px;
  padding: 14px 16px;
  border-radius: 16px;
  text-decoration: none;
  color: var(--text-main);
  background: linear-gradient(135deg, rgba(15, 23, 42, 0.92), rgba(30, 41, 59, 0.7));
  border: 1px solid var(--border-line);
  transition: transform 0.2s ease, border-color 0.2s ease, box-shadow 0.2s ease;
}
.workspace-tab:hover { transform: translateY(-2px); border-color: var(--accent-gold); }
.workspace-tab.is-active {
  border-color: var(--accent-gold);
  background: linear-gradient(135deg, rgba(245, 158, 11, 0.18), rgba(6, 182, 212, 0.12));
  box-shadow: 0 10px 26px rgba(245, 158, 11, 0.18);
}
.workspace-tab-kicker { font-size: 10px; color: var(--text-sub); }
.workspace-tab strong { font-size: 15px; font-weight: 800; line-height: 1.7; }
.workspace-tab small { font-size: 11px; color: var(--text-sub); line-height: 1.7; }
.workspace-tab-pills { display: flex; flex-wrap: wrap; gap: 6px; margin-top: 4px; }
.workspace-pill {
  padding: 2px 9px;
  border-radius: 999px;
  font-size: 10px;
  color: var(--accent-gold);
  border: 1px solid var(--border-gold);
  background: rgba(245, 158, 11, 0.1);
}
.workspace-panel { width: 100%; }
.workspace-panel-wide { margin-top: 4px; }
.gold-command-center { display: grid; gap: 14px; grid-template-columns: minmax(0, 1fr); }
.intel-zone { display: grid; gap: 12px; grid-template-columns: minmax(0, 1fr); }
.intel-zone-bar {
  position: sticky;
  top: 8px;
  z-index: 20;
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
  padding: 8px;
  border-radius: 14px;
  background: rgba(11, 19, 41, 0.94);
  backdrop-filter: blur(14px);
  border: 1px solid var(--border-gold);
  box-shadow: var(--border-gold-glow);
}
.intel-zone-btn {
  cursor: pointer;
  padding: 6px 12px;
  border-radius: 999px;
  font-size: 11px;
  font-family: inherit;
  color: var(--text-sub);
  background: rgba(148, 163, 184, 0.08);
  border: 1px solid var(--border-line);
  transition: all 0.15s ease;
}
.intel-zone-btn:hover { color: var(--text-main); border-color: var(--accent-cyan); }
.intel-zone-btn.is-active {
  color: #0b1329;
  font-weight: 700;
  background: linear-gradient(135deg, var(--accent-gold), #fbbf24);
  border-color: transparent;
}
.intel-exec-strip {
  display: grid;
  grid-template-columns: repeat(3, minmax(0, 1fr));
  gap: 10px;
}
.intel-exec-card {
  display: grid;
  gap: 4px;
  align-content: start;
  padding: 12px;
  border-radius: 14px;
  background: linear-gradient(160deg, rgba(15, 23, 42, 0.95), rgba(6, 182, 212, 0.07));
  border: 1px solid var(--border-line);
  min-width: 0;
}
.intel-exec-gold { border-color: var(--border-gold); }
.intel-exec-kicker { font-size: 10px; color: var(--text-sub); }
.intel-exec-card strong { font-size: 16px; font-weight: 800; color: var(--accent-gold); }
.intel-exec-card strong small { font-size: 10px; color: var(--text-sub); font-weight: 500; }
.intel-exec-card > small { font-size: 10px; color: var(--text-sub); line-height: 1.7; }
.intel-exec-ltr { direction: ltr; text-align: right; }
.intel-exec-note { font-style: normal; font-size: 10px; color: var(--text-sub); }
.intel-exec-calibration {
  font-style: normal;
  font-size: 10px;
  padding: 2px 8px;
  border-radius: 999px;
  justify-self: start;
  border: 1px solid var(--border-line);
}
.intel-exec-ok { color: #6ee7b7; border-color: rgba(16, 185, 129, 0.35); }
.intel-exec-warn { color: #fcd34d; border-color: rgba(245, 158, 11, 0.35); }
.intel-exec-horizons { display: grid; gap: 3px; }
.intel-exec-horizon {
  display: grid;
  grid-template-columns: 1fr auto auto;
  gap: 6px;
  align-items: center;
  font-size: 10px;
  color: var(--text-sub);
}
.intel-exec-horizon b { font-weight: 600; color: var(--text-main); }
.intel-exec-horizon i { font-style: normal; font-size: 10px; }
.intel-exec-horizon em { font-style: normal; direction: ltr; color: var(--accent-cyan); }
.intel-exec-dir-up { color: #6ee7b7; }
.intel-exec-dir-down { color: #fca5a5; }
.intel-exec-dir-flat { color: var(--text-sub); }
.intel-exec-event { font-size: 12px !important; line-height: 1.7; }
"""


INTEL_TERMINAL_CSS = """
/* Stage 4B - global market terminal, macro hub, and responsive stacks */
.global-markets-panel { border: 1px solid var(--border-gold); box-shadow: var(--border-gold-glow); }
.global-regime-banner {
  display: grid;
  gap: 8px;
  padding: 12px 14px;
  margin-top: 12px;
  border-radius: 14px;
  border: 1px solid rgba(6, 182, 212, 0.32);
  background: linear-gradient(135deg, rgba(6, 182, 212, 0.12), rgba(245, 158, 11, 0.08));
}
.global-regime-head { display: flex; flex-wrap: wrap; align-items: center; gap: 8px; }
.global-regime-badge {
  padding: 3px 10px;
  border-radius: 999px;
  font-size: 11px;
  color: var(--accent-cyan);
  border: 1px solid rgba(6, 182, 212, 0.4);
  background: rgba(6, 182, 212, 0.12);
}
.global-regime-counts { display: flex; flex-wrap: wrap; gap: 10px; font-size: 11px; }
.global-count-up { color: #6ee7b7; }
.global-count-down { color: #fca5a5; }
.global-regime-summary { margin: 0; font-size: 12px; line-height: 1.9; color: var(--text-main); }
.global-markets-grid {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 12px;
  margin-top: 12px;
}
.global-group-card {
  display: grid;
  gap: 8px;
  padding: 12px;
  border-radius: 14px;
  background: var(--bg-card);
  border: 1px solid var(--border-line);
  min-width: 0;
}
.global-group-head { display: grid; gap: 4px; }
.global-group-head h3 { margin: 0; font-size: 13px; color: var(--accent-gold); }
.global-group-head small { font-size: 10px; color: var(--text-sub); line-height: 1.8; }
.global-group-badge {
  justify-self: start;
  padding: 2px 9px;
  border-radius: 999px;
  font-size: 10px;
  border: 1px solid var(--border-line);
}
.global-movers-table th,
.global-movers-table td { font-size: 11px; }
.global-movers-table td b { display: block; font-weight: 600; }
.global-region { display: block; font-size: 9px; color: var(--text-sub); }
.global-short {
  display: block;
  font-style: normal;
  direction: ltr;
  text-align: right;
  font-size: 9px;
  color: var(--accent-cyan);
  opacity: 0.9;
}
.chg-up { color: #6ee7b7; }
.chg-down { color: #fca5a5; }
.chg-flat { color: var(--text-sub); }
.global-transmission { min-width: 170px; white-space: normal; }
.global-transmission span {
  display: inline-block;
  padding: 1px 7px;
  border-radius: 999px;
  font-size: 9px;
  border: 1px solid var(--border-line);
  margin-bottom: 3px;
}
.global-transmission small { display: block; font-size: 10px; color: var(--text-sub); line-height: 1.7; }
.global-transmission-up span { color: #6ee7b7; border-color: rgba(16, 185, 129, 0.35); background: rgba(16, 185, 129, 0.12); }
.global-transmission-down span { color: #fca5a5; border-color: rgba(244, 63, 94, 0.35); background: rgba(244, 63, 94, 0.12); }
.global-transmission-flat span { color: var(--text-sub); }
.macro-intel-hub { display: grid; gap: 14px; margin-top: 16px; grid-template-columns: minmax(0, 1fr); }
.macro-intel-hub .macro-section { margin-top: 0; }
.macro-filter-bar { display: flex; flex-wrap: wrap; gap: 6px; margin-bottom: 8px; }
.macro-filter-btn {
  cursor: pointer;
  padding: 4px 10px;
  border-radius: 999px;
  font-size: 10px;
  font-family: inherit;
  color: var(--text-sub);
  background: rgba(148, 163, 184, 0.08);
  border: 1px solid var(--border-line);
  transition: all 0.15s ease;
}
.macro-filter-btn:hover { color: var(--text-main); border-color: var(--accent-cyan); }
.macro-filter-btn.is-active {
  color: #0b1329;
  font-weight: 700;
  background: linear-gradient(135deg, var(--accent-cyan), #22d3ee);
  border-color: transparent;
}
.macro-news-analysis {
  font-size: 11px;
  line-height: 1.8;
  color: var(--accent-cyan);
  border-inline-start: 2px solid rgba(6, 182, 212, 0.4);
  padding-inline-start: 8px;
}
.macro-spotlight-grid { grid-template-columns: repeat(auto-fit, minmax(440px, 1fr)); }
@media (min-width: 1200px) {
  .macro-intel-hub { grid-template-columns: 1.05fr 1.15fr; align-items: start; }
}
@media (max-width: 1200px) {
  .intel-exec-strip { grid-template-columns: repeat(2, minmax(0, 1fr)); }
}
@media (max-width: 1120px) {
  .workspace-tabs { grid-template-columns: repeat(2, minmax(0, 1fr)); }
}
@media (max-width: 1000px) {
  .global-markets-grid { grid-template-columns: 1fr; }
  .macro-spotlight-grid { grid-template-columns: 1fr; }
}
@media (max-width: 720px) {
  .workspace-tabs { grid-template-columns: 1fr; }
  .intel-exec-strip { grid-template-columns: 1fr; }
  .intel-zone-bar { position: static; }
}
"""

BUBBLE_SHADOW_CSS = """
.bs-shell { display: grid; gap: 14px; }
.bs-banner, .bs-toolbar, .bs-chart-panel, .bs-table-panel, .bs-horizons-panel {
  padding: 14px 18px;
  border-radius: 16px;
  background: var(--bg-surface);
  border: 1px solid var(--border-line);
}
.bs-banner {
  display: flex;
  flex-wrap: wrap;
  justify-content: space-between;
  align-items: center;
  gap: 12px;
  border-color: var(--border-gold);
}
.bs-banner h2 { margin: 4px 0 0; font-size: 17px; font-weight: 800; }
.bs-banner-meta { display: flex; flex-wrap: wrap; gap: 8px; }
.bs-badge {
  padding: 4px 10px;
  border-radius: 999px;
  font-size: 11px;
  border: 1px solid var(--border-line);
  background: rgba(15, 23, 42, 0.7);
  color: var(--text-sub);
}
.bs-badge-iso {
  border-color: rgba(6, 182, 212, 0.45);
  background: rgba(6, 182, 212, 0.12);
  color: var(--accent-cyan);
}
.bs-toolbar {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
}
.bs-tool-group { display: flex; flex-wrap: wrap; align-items: center; gap: 8px; }
.bs-tool-label { font-size: 12px; color: var(--text-sub); font-weight: 600; }
.bs-btn-row { display: flex; flex-wrap: wrap; gap: 6px; }
.bs-btn {
  padding: 5px 11px;
  border-radius: 10px;
  border: 1px solid var(--border-line);
  background: rgba(15, 23, 42, 0.8);
  color: var(--text-main);
  font-family: inherit;
  font-size: 12px;
  cursor: pointer;
  transition: border-color 0.15s ease, background 0.15s ease;
}
.bs-btn:hover { border-color: var(--accent-gold); }
.bs-btn.is-active {
  border-color: var(--accent-gold);
  background: rgba(245, 158, 11, 0.18);
  color: #fde68a;
  font-weight: 700;
}
.bs-btn-refresh {
  border-color: rgba(6, 182, 212, 0.45);
  background: rgba(6, 182, 212, 0.14);
  color: #a5f3fc;
}
.bs-btn-v2-link {
  text-decoration: none;
  border-color: rgba(16, 185, 129, 0.48);
  background: rgba(16, 185, 129, 0.14);
  color: #6ee7b7;
  font-weight: 700;
  display: inline-flex;
  align-items: center;
  gap: 6px;
}
.bs-btn-v2-link:hover {
  border-color: #34d399;
  background: rgba(16, 185, 129, 0.24);
  color: #d1fae5;
}
.bs-series-controls {
  display: grid;
  gap: 8px;
  margin-bottom: 10px;
  padding: 10px 12px;
  border-radius: 12px;
  background: rgba(11, 19, 41, 0.62);
  border: 1px solid rgba(148, 163, 184, 0.18);
}
.bs-series-toolbar {
  display: flex;
  flex-wrap: wrap;
  justify-content: space-between;
  align-items: center;
  gap: 8px 12px;
}
.bs-series-toolbar-actions {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px;
}
.bs-model-pills {
  display: flex;
  flex-wrap: wrap;
  gap: 7px;
  align-items: center;
}
.bs-model-pill {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  padding: 5px 10px;
  border-radius: 999px;
  border: 1px solid rgba(148, 163, 184, 0.34);
  background: rgba(15, 23, 42, 0.86);
  color: var(--text-main);
  font-family: inherit;
  font-size: 11px;
  cursor: pointer;
  transition: opacity 0.15s ease, border-color 0.15s ease, background 0.15s ease;
}
.bs-model-pill:hover {
  border-color: var(--accent-gold);
}
.bs-model-pill.is-primary {
  border-color: rgba(245, 158, 11, 0.65);
  background: rgba(245, 158, 11, 0.13);
}
.bs-model-pill.is-faded {
  opacity: 0.42;
  border-style: dashed;
  text-decoration: line-through;
}
.bs-model-pill-actual {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  padding: 5px 10px;
  border-radius: 999px;
  border: 1px solid rgba(34, 211, 238, 0.55);
  background: rgba(6, 182, 212, 0.14);
  color: #a5f3fc;
  font-size: 11px;
  font-weight: 700;
}
.bs-pill-dot {
  display: inline-block;
  width: 9px;
  height: 9px;
  border-radius: 999px;
  flex-shrink: 0;
}
.bs-pill-primary-tag {
  padding: 1px 6px;
  border-radius: 999px;
  font-size: 10px;
  background: rgba(245, 158, 11, 0.22);
  color: #fde68a;
  font-weight: 700;
}
.bs-pill-stat {
  color: var(--text-sub);
  font-size: 10px;
  direction: ltr;
}
.bs-select {
  padding: 5px 10px;
  border-radius: 10px;
  border: 1px solid var(--border-line);
  background: #0f172a;
  color: var(--text-main);
  font-family: inherit;
  font-size: 12px;
}
.bs-kpis {
  display: grid;
  grid-template-columns: repeat(4, minmax(0, 1fr));
  gap: 12px;
}
.bs-kpi {
  padding: 13px 16px;
  border-radius: 14px;
  background: linear-gradient(135deg, rgba(15, 23, 42, 0.92), rgba(20, 31, 54, 0.85));
  border: 1px solid var(--border-line);
  display: grid;
  gap: 4px;
}
.bs-kpi-lbl { font-size: 11px; color: var(--text-sub); }
.bs-kpi-val { font-size: 19px; font-weight: 800; color: var(--text-main); direction: ltr; text-align: right; }
.bs-kpi-sub { font-size: 11px; color: var(--text-sub); line-height: 1.6; }
.bs-chart-head {
  display: flex;
  flex-wrap: wrap;
  justify-content: space-between;
  align-items: center;
  gap: 10px;
  margin-bottom: 10px;
}
.bs-legend { display: flex; flex-wrap: wrap; gap: 14px; font-size: 12px; color: var(--text-main); }
.bs-legend span { display: inline-flex; align-items: center; gap: 6px; }
.bs-dot { display: inline-block; width: 11px; height: 11px; border-radius: 99px; }
.bs-dot-joint { background: #10b981; box-shadow: 0 0 8px rgba(16, 185, 129, 0.55); }
.bs-dot-pred { background: #f59e0b; border: 2px dashed #fde68a; }
.bs-dot-act { background: #06b6d4; }
.bs-dot-band { background: rgba(245, 158, 11, 0.25); border: 1px solid rgba(245, 158, 11, 0.6); }
.bs-chart-mode-row { display: flex; flex-wrap: wrap; align-items: center; gap: 8px; }
.bs-horizon-joint { display: inline-block; width: 7px; height: 7px; border-radius: 99px; background: #10b981; margin-inline-start: 4px; vertical-align: middle; }
.bs-chart-note { font-size: 11px; color: var(--text-sub); }
.bs-canvas-wrap {
  position: relative;
  width: 100%;
  height: 410px;
  border-radius: 12px;
  background: rgba(11, 19, 41, 0.65);
  border: 1px solid rgba(255, 255, 255, 0.06);
  overflow: hidden;
}
#bs-timeline-canvas, #bs-pod-timeline-canvas, #bs-pod-v3-timeline-canvas, #bs-pod-v32-timeline-canvas { width: 100%; height: 100%; display: block; cursor: crosshair; }
.bs-pod-chart-panel {
  border-color: rgba(56, 189, 248, 0.34);
  background: linear-gradient(180deg, rgba(14, 116, 144, 0.08), rgba(15, 23, 42, 0.92));
}
.bs-pod-v3-chart-panel {
  border-color: rgba(168, 85, 247, 0.42);
  background: linear-gradient(180deg, rgba(109, 40, 217, 0.10), rgba(15, 23, 42, 0.94));
}
.bs-pod-v32-chart-panel {
  border-color: rgba(20, 184, 166, 0.46);
  background: linear-gradient(180deg, rgba(13, 148, 136, 0.12), rgba(15, 23, 42, 0.95));
}
.bs-dot-v3 { background: #a855f7; box-shadow: 0 0 8px rgba(168, 85, 247, 0.55); }
.bs-dot-v3-band { background: rgba(168, 85, 247, 0.25); border: 1px solid rgba(192, 132, 252, 0.7); }
.bs-dot-v32 { background: #14b8a6; box-shadow: 0 0 8px rgba(20, 184, 166, 0.6); }
.bs-dot-v32-band { background: rgba(20, 184, 166, 0.22); border: 1px solid rgba(45, 212, 191, 0.7); }
.bs-pod-panel-top {
  display: flex;
  flex-wrap: wrap;
  justify-content: space-between;
  align-items: center;
  gap: 10px;
  margin-bottom: 10px;
}
.bs-pod-panel-top h3 { margin: 2px 0 0; font-size: 16px; font-weight: 800; color: #f8fafc; }
.bs-pod-summary-badges, .bs-pod-v3-summary-badges, .bs-pod-v32-summary-badges { display: flex; flex-wrap: wrap; gap: 6px; align-items: center; }
.bs-hud {
  position: static;
  width: 100%;
  min-height: 44px;
  margin-bottom: 10px;
  padding: 9px 13px;
  border-radius: 10px;
  background: rgba(15, 23, 42, 0.88);
  border: 1px solid rgba(251, 191, 36, 0.35);
  font-size: 12px;
  line-height: 1.6;
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 6px 14px;
}
.bs-hud-badge {
  display: inline-block;
  padding: 2px 8px;
  border-radius: 99px;
  font-size: 11px;
  font-weight: 700;
  background: rgba(16, 185, 129, 0.14);
  color: #34d399;
  border: 1px solid rgba(16, 185, 129, 0.35);
}
.bs-hud-chip { color: var(--text-sub); }
.bs-hud-chip strong { direction: ltr; }
.bs-dot-actual-bar { background: rgba(6, 182, 212, 0.35); border: 1px solid #06b6d4; border-radius: 3px; }
.bs-upcoming-strip {
  margin-top: 10px;
  padding-top: 10px;
  border-top: 1px solid rgba(148, 163, 184, 0.16);
  display: grid;
  gap: 8px;
}
.bs-upcoming-head {
  display: flex;
  flex-wrap: wrap;
  justify-content: space-between;
  align-items: center;
  gap: 6px;
  font-size: 12px;
  color: var(--text-sub);
}
.bs-upcoming-row {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(158px, 1fr));
  gap: 8px;
}
.bs-upcoming-pill {
  text-align: right;
  padding: 8px 10px;
  border-radius: 10px;
  background: rgba(15, 23, 42, 0.72);
  border: 1px solid var(--border-line);
  color: var(--text-main);
  font-family: inherit;
  cursor: pointer;
  display: grid;
  gap: 3px;
  transition: border-color 0.15s ease, background 0.15s ease;
}
.bs-upcoming-pill:hover, .bs-upcoming-pill.is-hover {
  border-color: rgba(16, 185, 129, 0.55);
  background: rgba(16, 185, 129, 0.08);
}
.bs-upcoming-pill-top { display: flex; justify-content: space-between; align-items: center; font-size: 11px; color: var(--text-sub); }
.bs-upcoming-pill-price { font-size: 13px; font-weight: 800; color: #34d399; direction: ltr; text-align: right; }
.bs-upcoming-pill-sub { font-size: 11px; color: var(--text-sub); display: flex; justify-content: space-between; gap: 6px; }
.bs-empty {
  position: absolute;
  inset: 0;
  display: flex;
  align-items: center;
  justify-content: center;
  color: var(--text-sub);
  font-size: 13px;
  padding: 20px;
  text-align: center;
}
.bs-grid-two {
  display: grid;
  grid-template-columns: minmax(0, 1.65fr) minmax(0, 1fr);
  gap: 14px;
  align-items: start;
}
.bs-table-head {
  display: flex;
  flex-wrap: wrap;
  justify-content: space-between;
  align-items: center;
  gap: 10px;
  margin-bottom: 10px;
}
.bs-table-head h3 { margin: 2px 0 0; font-size: 15px; font-weight: 700; }
.bs-scroll-table { max-height: 460px; overflow-y: auto; }
.bs-pos { color: #34d399; font-weight: 700; }
.bs-neg { color: #fb7185; font-weight: 700; }
.bs-amber { color: #fbbf24; font-weight: 700; }
.bs-cyan { color: #22d3ee; font-weight: 700; }
.bs-emerald { color: #34d399; font-weight: 700; }
.bs-pill-matured {
  display: inline-block; padding: 2px 8px; border-radius: 99px; font-size: 11px;
  background: rgba(16, 185, 129, 0.14); color: #34d399; border: 1px solid rgba(16, 185, 129, 0.3);
}
.bs-pill-pending {
  display: inline-block; padding: 2px 8px; border-radius: 99px; font-size: 11px;
  background: rgba(245, 158, 11, 0.14); color: #fbbf24; border: 1px solid rgba(245, 158, 11, 0.35);
}
.bs-comp-panel { padding: 14px 18px; border-radius: 16px; background: linear-gradient(135deg, rgba(16, 185, 129, 0.08), rgba(15, 23, 42, 0.92)); border: 1px solid rgba(16, 185, 129, 0.35); display: grid; gap: 12px; }
.bs-comp-panel.bs-comp-details { background: var(--bg-surface); border-color: var(--border-line); }
.bs-comp-head { display: flex; flex-wrap: wrap; justify-content: space-between; align-items: center; gap: 10px; }
.bs-comp-head h3 { margin: 2px 0 0; font-size: 15px; font-weight: 700; }
.bs-comp-subtitle { margin: 4px 0 0; font-size: 12px; color: var(--text-sub); }
.bs-comp-joint-cards, .bs-comp-asset-cards { display: grid; grid-template-columns: repeat(auto-fit, minmax(260px, 1fr)); gap: 12px; }
.bs-comp-card { padding: 12px 14px; border-radius: 14px; background: rgba(15, 23, 42, 0.78); border: 1px solid var(--border-line); display: grid; gap: 7px; }
.bs-comp-hero-card { border-color: rgba(16, 185, 129, 0.3); }
.bs-comp-card h4 { margin: 0; font-size: 13px; font-weight: 800; color: #f8fafc; display: flex; justify-content: space-between; align-items: center; gap: 8px; }
.bs-comp-hero-top { display: flex; flex-wrap: wrap; justify-content: space-between; align-items: baseline; gap: 8px; padding: 8px 10px; border-radius: 10px; background: rgba(16, 185, 129, 0.09); border: 1px solid rgba(16, 185, 129, 0.24); }
.bs-comp-hero-price { font-size: 20px; font-weight: 800; color: #34d399; direction: ltr; }
.bs-comp-delta-pill { display: inline-block; padding: 2px 9px; border-radius: 99px; font-size: 11px; font-weight: 700; direction: ltr; }
.bs-comp-delta-up { background: rgba(16, 185, 129, 0.16); color: #34d399; border: 1px solid rgba(16, 185, 129, 0.35); }
.bs-comp-delta-dn { background: rgba(244, 63, 94, 0.16); color: #fb7185; border: 1px solid rgba(244, 63, 94, 0.35); }
.bs-comp-delta-flat { background: rgba(148, 163, 184, 0.14); color: #cbd5e1; border: 1px solid rgba(148, 163, 184, 0.3); }
.bs-comp-focus-btn { margin-top: 2px; justify-self: start; border-color: rgba(16, 185, 129, 0.45); color: #6ee7b7; background: rgba(16, 185, 129, 0.1); }
.bs-comp-focus-btn:hover { background: rgba(16, 185, 129, 0.2); }
.bs-comp-row { display: flex; justify-content: space-between; gap: 8px; font-size: 12px; color: var(--text-sub); }
.bs-comp-row strong { color: var(--text-main); direction: ltr; }
.bs-comp-badge { display: inline-block; padding: 2px 8px; border-radius: 99px; font-size: 11px; border: 1px solid var(--border-line); }
.bs-comp-badge-aligned, .bs-comp-badge-high_conf { background: rgba(34, 197, 94, 0.14); color: #22c55e; border-color: rgba(34, 197, 94, 0.4); }
.bs-comp-badge-conflicted, .bs-comp-badge-high_vol_caution { background: rgba(244, 63, 94, 0.14); color: #f43f5e; border-color: rgba(244, 63, 94, 0.4); }
.bs-comp-badge-neutral, .bs-comp-badge-normal { background: rgba(56, 189, 248, 0.12); color: #38bdf8; border-color: rgba(56, 189, 248, 0.35); }
.bs-comp-badge-caution { background: rgba(251, 191, 36, 0.14); color: #fbbf24; border-color: rgba(251, 191, 36, 0.4); }
.bs-comp-scoreboard { display: grid; grid-template-columns: repeat(auto-fit, minmax(220px, 1fr)); gap: 10px; }
.bs-comp-score { padding: 10px 12px; border-radius: 12px; background: rgba(11, 19, 41, 0.6); border: 1px solid rgba(255, 255, 255, 0.06); font-size: 12px; display: grid; gap: 4px; }
.bs-comp-waiting { color: var(--text-sub); font-size: 12px; padding: 6px 2px; }

@media (max-width: 1120px) {
  .bs-kpis { grid-template-columns: repeat(2, minmax(0, 1fr)); }
  .bs-grid-two { grid-template-columns: 1fr; }
}
@media (max-width: 640px) {
  .bs-kpis { grid-template-columns: 1fr; }
  .bs-canvas-wrap { height: 310px; }
}
"""


GOLD_COMMAND_CENTER_JS = """
/* Stage 4B - workspace tabs, sub-zone filters, and zero-latency routing. */
window.__goldIntelUiState = window.__goldIntelUiState || { zone: "all", news: "ALL", cal: "ALL" };

function goldIntelUiState() {
  if (!window.__goldIntelUiState) {
    window.__goldIntelUiState = { zone: "all", news: "ALL", cal: "ALL" };
  }
  return window.__goldIntelUiState;
}

function goldIntelMarkPills(selector, attribute, value) {
  document.querySelectorAll(selector).forEach(function (item) {
    const active = item.getAttribute(attribute) === value;
    item.classList.toggle("is-active", active);
    item.setAttribute("aria-selected", active ? "true" : "false");
  });
}

function applyIntelZone(zone) {
  const blocks = Array.from(document.querySelectorAll("[data-intel-zone]"));
  let next = zone || "all";
  const hasZone = blocks.some(function (block) {
    return block.getAttribute("data-intel-zone") === next;
  });
  if (next !== "all" && !hasZone) next = "all";
  goldIntelUiState().zone = next;
  blocks.forEach(function (block) {
    block.hidden = next !== "all" && block.getAttribute("data-intel-zone") !== next;
  });
  document.querySelectorAll("[data-intel-zone-scope]").forEach(function (panel) {
    const zones = panel.querySelectorAll("[data-intel-zone]");
    if (!zones.length) return;
    let visible = false;
    zones.forEach(function (block) { if (!block.hidden) visible = true; });
    panel.hidden = !visible;
  });
  goldIntelMarkPills("[data-intel-zone-btn]", "data-intel-zone-btn", next);
}

function applyNewsFilter(code) {
  const next = code || "ALL";
  goldIntelUiState().news = next;
  let visibleCount = 0;
  document.querySelectorAll("[data-news-category]").forEach(function (card) {
    const hide = next !== "ALL" && card.getAttribute("data-news-category") !== next;
    card.hidden = hide;
    if (!hide) visibleCount += 1;
  });
  document.querySelectorAll("[data-news-empty]").forEach(function (empty) {
    empty.hidden = visibleCount > 0;
  });
  goldIntelMarkPills("[data-news-filter]", "data-news-filter", next);
}

const GOLD_CAL_COUNTRY_GROUPS = {
  US: ["US", "CA"],
  CN: ["CN"],
  EU_GB: ["EU", "DE", "GB", "CH"],
  ASIA: ["JP", "SG", "AU"],
  IR: ["IR"]
};

function applyCalFilter(code) {
  const next = code || "ALL";
  goldIntelUiState().cal = next;
  const allowed = GOLD_CAL_COUNTRY_GROUPS[next];
  let visibleCount = 0;
  document.querySelectorAll("tr[data-cal-country]").forEach(function (row) {
    const country = row.getAttribute("data-cal-country") || "";
    const hide = next !== "ALL" && !(allowed && allowed.indexOf(country) !== -1);
    row.hidden = hide;
    if (!hide) visibleCount += 1;
  });
  document.querySelectorAll("[data-cal-empty]").forEach(function (empty) {
    empty.hidden = visibleCount > 0;
  });
  goldIntelMarkPills("[data-cal-filter]", "data-cal-filter", next);
}

function applyIntelUiState() {
  const state = goldIntelUiState();
  applyIntelZone(state.zone);
  applyNewsFilter(state.news);
  applyCalFilter(state.cal);
  if (typeof window.mgRestoreUi === "function") window.mgRestoreUi();
}

function activateWorkspaceTab(name, href) {
  const target = name || "coins";
  document.querySelectorAll("[data-workspace-tab]").forEach(function (tab) {
    const active = tab.getAttribute("data-workspace-tab") === target;
    tab.classList.toggle("is-active", active);
    tab.setAttribute("aria-selected", active ? "true" : "false");
  });
  document.querySelectorAll("[data-workspace-panel]").forEach(function (panel) {
    panel.hidden = panel.getAttribute("data-workspace-panel") !== target;
  });
  document.body.classList.toggle("workspace-charts-active", target === "charts");
  if (href && window.history && typeof window.history.replaceState === "function") {
    window.history.replaceState(null, "", href);
  }
}

document.addEventListener("click", function (event) {
  if (!(event.target instanceof Element)) return;
  const node = event.target.closest(
    "[data-workspace-tab], [data-intel-zone-btn], [data-news-filter], [data-cal-filter]"
  );
  if (!node) return;
  event.preventDefault();
  if (node.hasAttribute("data-workspace-tab")) {
    activateWorkspaceTab(node.getAttribute("data-workspace-tab"), node.getAttribute("href"));
    return;
  }
  if (node.hasAttribute("data-intel-zone-btn")) {
    applyIntelZone(node.getAttribute("data-intel-zone-btn"));
    return;
  }
  if (node.hasAttribute("data-news-filter")) {
    applyNewsFilter(node.getAttribute("data-news-filter"));
    return;
  }
  applyCalFilter(node.getAttribute("data-cal-filter"));
});

if (window.location.hash === "#gold-intel") {
  activateWorkspaceTab("gold-intel", "");
}
if (window.location.hash === "#charts") {
  activateWorkspaceTab("charts", "");
}
if (window.location.hash === "#bubble-shadow") {
  activateWorkspaceTab("bubble-shadow", "");
}
applyIntelUiState();
"""

BUBBLE_SHADOW_JS = r"""/* Read-only 48h Bubble Shadow Timeline studio. */
(function () {
  "use strict";

  if (window.__bubbleShadowBooted) return;
  window.__bubbleShadowBooted = true;

  var FA_DIGITS = ["۰", "۱", "۲", "۳", "۴", "۵", "۶", "۷", "۸", "۹"];
  var SERIES_ORDER = [
    "joint_ta",
    "regime_ensemble_v2",
    "offer_seq_hybrid",
    "lgbm_spreads_plus_patterns",
    "lgbm_quote_spreads",
    "granite_ttm_finetuned",
    "past_state"
  ];
  var SERIES_META = {
    joint_ta: { color: "#10b981", dash: [], width: 2.8, label: "ترکیبی نهایی (حباب + TA)" },
    regime_ensemble_v2: { color: "#f59e0b", dash: [6, 3], width: 2.3, label: "مدل حباب نهایی (Phase 2C)" },
    offer_seq_hybrid: { color: "#a855f7", dash: [], width: 2.2, label: "توالی آفرها (Offer-Seq)" },
    lgbm_spreads_plus_patterns: { color: "#3b82f6", dash: [4, 3], width: 1.9, label: "LightGBM + الگوها" },
    lgbm_quote_spreads: { color: "#f43f5e", dash: [2, 3], width: 1.9, label: "LightGBM اسپرد و آفر" },
    granite_ttm_finetuned: { color: "#84cc16", dash: [7, 3], width: 1.9, label: "Granite TTM شبانه" },
    past_state: { color: "#94a3b8", dash: [2, 4], width: 1.7, label: "تعادل گذشته (past_state)" }
  };
  var state = {
    horizon: "60m",
    hours: 48,
    model: "regime_ensemble_v2",
    chartMode: "joint_price",
    filter: "all",
    doc: null,
    coords: [],
    seriesList: [],
    hoverIdx: -1,
    fadedModels: {},
    fadeMode: "hide",
    booted: false,
    timerId: null
  };
  var POD_SERIES_ORDER = [
    "pod_v2_meta",
    "pod_v2_no_news_baseline",
    "pod_main_scenario",
    "pod_bubble_path",
    "pod_dollar_path",
    "price_anchor_pod",
    "bubble_pod",
    "offer_microstructure_pod",
    "regime_time_pod",
    "cross_asset_leadlag_pod",
    "herat_pod",
    "structure_global_pod",
    "structure_global_pure_ta",
    "xau_cloud_news_pod",
    "global_macro_news_pod",
    "iran_news_pod"
  ];
  var POD_SERIES_META = {
    pod_v2_meta: { color: "#10b981", dash: [], width: 2.9, label: "متا-روتر نهایی V2" },
    pod_v2_no_news_baseline: { color: "#e2e8f0", dash: [6, 4], width: 2.4, label: "متا V2 (بدون اخبار/کلاد)" },
    pod_main_scenario: { color: "#34d399", dash: [5, 3], width: 2.1, label: "هدف سناریوی اصلی" },
    pod_bubble_path: { color: "#f59e0b", dash: [6, 3], width: 2.2, label: "مسیر حباب داخلی" },
    pod_dollar_path: { color: "#38bdf8", dash: [4, 3], width: 2.2, label: "مسیر دلار/اونس" },
    price_anchor_pod: { color: "#fbbf24", dash: [2, 3], width: 2.0, label: "پاد لنگر قیمت" },
    bubble_pod: { color: "#f43f5e", dash: [], width: 1.9, label: "پاد حباب" },
    offer_microstructure_pod: { color: "#a855f7", dash: [], width: 2.1, label: "پاد ریزساختار آفر" },
    regime_time_pod: { color: "#ec4899", dash: [3, 3], width: 1.8, label: "پاد رژیم و زمان" },
    cross_asset_leadlag_pod: { color: "#60a5fa", dash: [], width: 2.1, label: "پاد هم‌بستگی دارایی‌ها" },
    herat_pod: { color: "#84cc16", dash: [5, 3], width: 1.9, label: "پاد هرات + تکنیکال" },
    structure_global_pod: { color: "#94a3b8", dash: [2, 4], width: 1.8, label: "پاد ساختار و اونس" },
    structure_global_pure_ta: { color: "#64748b", dash: [2, 2], width: 1.7, label: "پاد ساختار (تکنیکال خالص)" },
    xau_cloud_news_pod: { color: "#eab308", dash: [], width: 2.2, label: "استراتژیست اونس (Gemini 4 Neon)" },
    global_macro_news_pod: { color: "#06b6d4", dash: [4, 2], width: 1.8, label: "پاد اخبار جهانی (فاز ۴)" },
    iran_news_pod: { color: "#f97316", dash: [4, 2], width: 1.8, label: "پاد اخبار ایران (فاز ۴)" }
  };
  var POD_SPECIALIST_IDS = {
    pod_v2_meta: true,
    price_anchor_pod: true,
    bubble_pod: true,
    offer_microstructure_pod: true,
    regime_time_pod: true,
    cross_asset_leadlag_pod: true,
    herat_pod: true,
    structure_global_pod: true,
    xau_cloud_news_pod: true,
    global_macro_news_pod: true,
    iran_news_pod: true
  };
  var POD_AB_NEWS_IDS = {
    pod_v2_meta: true,
    pod_v2_no_news_baseline: true,
    xau_cloud_news_pod: true,
    structure_global_pod: true,
    structure_global_pure_ta: true
  };
  var POD_PATH_IDS = {
    pod_v2_meta: true,
    pod_main_scenario: true,
    pod_bubble_path: true,
    pod_dollar_path: true
  };
  var podState = {
    horizon: "60m",
    mode: "price",
    fadeMode: "hide",
    faded: {
      pod_main_scenario: true,
      pod_bubble_path: true,
      pod_dollar_path: true
    },
    coords: [],
    seriesList: [],
    hoverIdx: -1
  };
  var POD_V3_SERIES_ORDER = [
    "quant_core_4a",
    "brain_final_4b",
    "brain_plus_haiku",
    "brain_plus_luna",
    "brain_no_gemini_escalated",
    "xau_desk_fused",
    "herat_desk_fused",
    "bubble_with_offer_session",
    "v2_main_scenario",
    "p2_shadow",
    "unchanged_zero_dist"
  ];
  var POD_V3_SERIES_META = {
    quant_core_4a: { color: "#a855f7", dash: [], width: 3.0, label: "هسته کوانت V3.1 (۴A)" },
    brain_final_4b: { color: "#f59e0b", dash: [], width: 2.5, label: "مغز نهایی کمیته ۴B" },
    brain_plus_haiku: { color: "#fb7185", dash: [4, 3], width: 1.9, label: "۴A + کلاد هایکو" },
    brain_plus_luna: { color: "#38bdf8", dash: [4, 3], width: 1.9, label: "۴A + جی‌پی‌تی لونا" },
    brain_no_gemini_escalated: { color: "#cbd5e1", dash: [3, 3], width: 1.8, label: "۴B بدون جمنای" },
    xau_desk_fused: { color: "#eab308", dash: [5, 3], width: 1.9, label: "میز اونس V3 (اثر آبشده)" },
    herat_desk_fused: { color: "#84cc16", dash: [5, 3], width: 1.9, label: "میز هرات V3 (اثر آبشده)" },
    bubble_with_offer_session: { color: "#f43f5e", dash: [], width: 2.0, label: "میز حباب V3 (اثر آبشده)" },
    v2_main_scenario: { color: "#10b981", dash: [6, 3], width: 2.1, label: "سناریوی اصلی V2 (مقایسه)" },
    p2_shadow: { color: "#60a5fa", dash: [5, 3], width: 1.9, label: "موتور سایه P2 (مقایسه)" },
    unchanged_zero_dist: { color: "#94a3b8", dash: [2, 4], width: 1.6, label: "بی‌تغییر (مبنای صفر)" }
  };
  var POD_V3_CORE_DESKS_IDS = {
    quant_core_4a: true,
    brain_final_4b: true,
    xau_desk_fused: true,
    herat_desk_fused: true,
    bubble_with_offer_session: true
  };
  var POD_V3_VS_V2_P2_IDS = {
    quant_core_4a: true,
    brain_final_4b: true,
    v2_main_scenario: true,
    p2_shadow: true,
    unchanged_zero_dist: true
  };
  var POD_V3_COMMITTEE_IDS = {
    quant_core_4a: true,
    brain_final_4b: true,
    brain_plus_haiku: true,
    brain_plus_luna: true,
    brain_no_gemini_escalated: true
  };
  var podV3State = {
    horizon: "60m",
    mode: "price",
    fadeMode: "hide",
    faded: {
      brain_plus_haiku: true,
      brain_plus_luna: true,
      brain_no_gemini_escalated: true,
      v2_main_scenario: true,
      p2_shadow: true,
      unchanged_zero_dist: true
    },
    coords: [],
    seriesList: [],
    hoverIdx: -1
  };
  var POD_V32_SERIES_ORDER = [
    "V3.2",
    "V3.1",
    "B0_zero",
    "B0_mr",
    "H0",
    "X0",
    "Unchanged"
  ];
  var POD_V32_SERIES_META = {
    "V3.2": { color: "#14b8a6", dash: [], width: 3.1, label: "Pod V3.2 (سایه آزمایشی)" },
    "V3.1": { color: "#a855f7", dash: [6, 3], width: 2.2, label: "Pod V3.1 (مبنا)" },
    "B0_zero": { color: "#f59e0b", dash: [4, 3], width: 1.9, label: "B0_zero (حباب بدون تغییر)" },
    "B0_mr": { color: "#38bdf8", dash: [4, 3], width: 1.9, label: "B0_mr (بازگشت به میانگین)" },
    "H0": { color: "#84cc16", dash: [5, 3], width: 1.8, label: "H0 (اونس + حباب، بدون هرات)" },
    "X0": { color: "#eab308", dash: [5, 3], width: 1.8, label: "X0 (هرات + حباب، بدون اونس)" },
    "Unchanged": { color: "#94a3b8", dash: [2, 4], width: 1.7, label: "بی‌تغییر (بیس‌لاین صفر)" }
  };
  var POD_V32_VS_BASELINES_IDS = {
    "V3.2": true,
    "V3.1": true,
    "B0_zero": true,
    "Unchanged": true
  };
  var POD_V32_ABLATIONS_IDS = {
    "V3.2": true,
    "B0_zero": true,
    "B0_mr": true,
    "H0": true,
    "X0": true
  };
  var podV32State = {
    horizon: "60m",
    mode: "price",
    fadeMode: "hide",
    faded: {
      B0_mr: true,
      H0: true,
      X0: true
    },
    coords: [],
    seriesList: [],
    hoverIdx: -1
  };


  function toFa(val) {
    return String(val).replace(/\d/g, function (d) { return FA_DIGITS[Number(d)]; });
  }

  function fmtToman(n, withSign) {
    if (n === null || n === undefined || isNaN(Number(n))) return "—";
    var num = Math.round(Number(n));
    var sign = num < 0 ? "−" : (withSign && num > 0 ? "+" : "");
    var absStr = Math.abs(num).toLocaleString("en-US");
    return sign + toFa(absStr);
  }

  function fmtBps(v, withSign) {
    if (v === null || v === undefined || isNaN(Number(v))) return "—";
    var num = Number(v);
    var sign = num < 0 ? "−" : (withSign && num > 0 ? "+" : "");
    return sign + toFa(Math.abs(num).toFixed(1));
  }

  function fmtPct(v) {
    if (v === null || v === undefined || isNaN(Number(v))) return "—";
    return toFa(Math.round(Number(v) * 100)) + "٪";
  }

  function esc(str) {
    return String(str == null ? "" : str)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  function panelVisible() {
    var panel = document.getElementById("workspace-panel-bubble-shadow");
    return Boolean(panel && !panel.hidden);
  }

  function isChampionModel() {
    return (state.model || "regime_ensemble_v2") === "regime_ensemble_v2";
  }

  function modelLabelFa(code) {
    if (code === "offer_seq_hybrid") return "شبکه عصبی توالی آفرها (Offer-Seq)";
    if (code === "lgbm_spreads_plus_patterns") return "LightGBM + الگوها";
    if (code === "lgbm_quote_spreads") return "LightGBM اسپرد و آفر";
    if (code === "granite_ttm_finetuned") return "Granite TTM شبانه";
    if (code === "past_state") return "تعادل گذشته (past_state)";
    return "مدل ترکیبی نهایی (Phase 2C)";
  }

  function seriesMetaFor(code) {
    if (SERIES_META[code]) return SERIES_META[code];
    return { color: "#e2e8f0", dash: [3, 3], width: 1.7, label: modelLabelFa(code) };
  }

  function isModelFaded(code) {
    return Boolean(state.fadedModels && state.fadedModels[code]);
  }

  function isPrimarySeries(code) {
    if (code === state.model) return true;
    return state.chartMode !== "bubble" && isChampionModel() && code === "joint_ta";
  }

  function getAvailableSeries(doc, mode) {
    var effMode = mode || state.chartMode;
    if (!doc) return [];
    var out = [];
    var mm = (doc.multi_model_series && typeof doc.multi_model_series === "object") ? doc.multi_model_series : null;
    var ms = (doc.multi_model_summary && typeof doc.multi_model_summary === "object") ? doc.multi_model_summary : {};
    var comp = doc.complementary_ta;
    var byH = (comp && comp.available && comp.joint_series_by_horizon) ? comp.joint_series_by_horizon : null;
    var jointPts = (effMode !== "bubble" && byH && Array.isArray(byH[state.horizon])) ? byH[state.horizon] : [];

    var map = {};
    if (jointPts.length) {
      map.joint_ta = jointPts;
    }
    if (mm) {
      var mmKeys = Object.keys(mm);
      for (var i = 0; i < mmKeys.length; i++) {
        var k = mmKeys[i];
        if (Array.isArray(mm[k]) && mm[k].length) map[k] = mm[k];
      }
    }
    if (!Object.keys(map).length && Array.isArray(doc.points) && doc.points.length) {
      map[state.model] = doc.points;
    }

    var ordered = [];
    for (var s = 0; s < SERIES_ORDER.length; s++) {
      var sid = SERIES_ORDER[s];
      if (map[sid]) ordered.push(sid);
    }
    var extraKeys = Object.keys(map);
    for (var e = 0; e < extraKeys.length; e++) {
      if (ordered.indexOf(extraKeys[e]) === -1) ordered.push(extraKeys[e]);
    }
    for (var o = 0; o < ordered.length; o++) {
      var id = ordered[o];
      out.push({
        id: id,
        meta: seriesMetaFor(id),
        pts: map[id],
        summary: ms[id] || null
      });
    }
    return out;
  }

  function getSeriesVal(seriesId, pt, mode) {
    if (!pt) return null;
    var raw = null;
    if (mode === "joint_price") {
      raw = (seriesId === "joint_ta") ? pt.joint_pred_toman : pt.pred_abshodeh_toman;
    } else if (mode === "joint_delta") {
      if (seriesId === "joint_ta") {
        raw = (pt.joint_change_toman !== null && pt.joint_change_toman !== undefined)
          ? pt.joint_change_toman
          : ((pt.joint_pred_toman !== undefined && pt.origin_abshodeh_toman !== undefined)
            ? (Number(pt.joint_pred_toman) - Number(pt.origin_abshodeh_toman))
            : null);
      } else {
        raw = pt.pred_change_toman;
      }
    } else {
      if (seriesId === "joint_ta") return null;
      raw = pt.pred_bubble_toman;
    }
    if (raw === null || raw === undefined) return null;
    var num = Number(raw);
    return isFinite(num) ? num : null;
  }

  function buildUnifiedTimeline(seriesList, mode) {
    if (!seriesList || !seriesList.length) return [];
    var byEpoch = {};
    var epochs = [];
    for (var s = 0; s < seriesList.length; s++) {
      var ser = seriesList[s];
      for (var i = 0; i < ser.pts.length; i++) {
        var pt = ser.pts[i];
        var ep = Number(pt.target_epoch);
        if (!isFinite(ep)) continue;
        var slot = byEpoch[ep];
        if (!slot) {
          slot = {
            target_epoch: ep,
            target_time: pt.target_time || "",
            target_date_jalali: pt.target_date_jalali || "",
            target_jalali: pt.target_jalali || "",
            origin_time: pt.origin_time || "",
            origin_jalali: pt.origin_jalali || "",
            crosses_overnight: Boolean(pt.crosses_overnight),
            status: pt.status || "pending",
            actual_abshodeh_toman: null,
            actual_bubble_toman: null,
            actual_delta_toman: null,
            origin_abshodeh_toman: null,
            origin_bubble_toman: null,
            byModel: {},
            primaryPt: null
          };
          byEpoch[ep] = slot;
          epochs.push(ep);
        }
        slot.byModel[ser.id] = pt;
        if (!slot.target_time && pt.target_time) slot.target_time = pt.target_time;
        if (!slot.target_date_jalali && pt.target_date_jalali) slot.target_date_jalali = pt.target_date_jalali;
        if (!slot.target_jalali && pt.target_jalali) slot.target_jalali = pt.target_jalali;
        if (!slot.origin_time && pt.origin_time) slot.origin_time = pt.origin_time;
        if (!slot.origin_jalali && pt.origin_jalali) slot.origin_jalali = pt.origin_jalali;

        var preferSlot = (ser.id === state.model) || (!slot.primaryPt);
        if (preferSlot && pt.origin_abshodeh_toman !== null && pt.origin_abshodeh_toman !== undefined) {
          slot.origin_abshodeh_toman = Number(pt.origin_abshodeh_toman);
        }
        if (preferSlot && pt.origin_bubble_toman !== null && pt.origin_bubble_toman !== undefined) {
          slot.origin_bubble_toman = Number(pt.origin_bubble_toman);
        }
        if (pt.status === "matured") slot.status = "matured";
        else if (pt.status === "closed" && slot.status !== "matured") slot.status = "closed";
        var actAbs = (ser.id === "joint_ta") ? pt.actual_abshodeh_toman : pt.target_abshodeh_toman;
        if (actAbs !== null && actAbs !== undefined && isFinite(Number(actAbs))) {
          if (slot.actual_abshodeh_toman === null || ser.id === state.model || ser.id === "joint_ta") {
            slot.actual_abshodeh_toman = Number(actAbs);
          }
        }
        if (pt.actual_bubble_toman !== null && pt.actual_bubble_toman !== undefined && isFinite(Number(pt.actual_bubble_toman))) {
          if (slot.actual_bubble_toman === null || ser.id === state.model) {
            slot.actual_bubble_toman = Number(pt.actual_bubble_toman);
          }
        }
      }
    }
    epochs.sort(function (a, b) { return a - b; });
    var slots = [];
    for (var k = 0; k < epochs.length; k++) {
      var sl = byEpoch[epochs[k]];
      sl.primaryPt = sl.byModel[state.model] || sl.byModel.joint_ta || null;
      if (!sl.primaryPt) {
        var bKeys = Object.keys(sl.byModel);
        if (bKeys.length) sl.primaryPt = sl.byModel[bKeys[0]];
      }
      if (mode === "joint_delta") {
        var refPt = sl.byModel.joint_ta || sl.byModel[state.model] || sl.primaryPt;
        if (sl.actual_abshodeh_toman !== null && refPt && refPt.origin_abshodeh_toman !== undefined && refPt.origin_abshodeh_toman !== null) {
          sl.actual_delta_toman = sl.actual_abshodeh_toman - Number(refPt.origin_abshodeh_toman);
        } else if (sl.actual_bubble_toman !== null && refPt && refPt.origin_bubble_toman !== undefined && refPt.origin_bubble_toman !== null) {
          sl.actual_delta_toman = sl.actual_bubble_toman - Number(refPt.origin_bubble_toman);
        }
      }
      slots.push(sl);
    }
    return slots;
  }

  function renderModelPills() {
    var host = document.getElementById("bs-model-pills");
    if (!host) return;
    var list = getAvailableSeries(state.doc, state.chartMode);
    var actualTitle = state.chartMode === "bubble"
      ? "حباب واقعی بازار (مبنا)"
      : (state.chartMode === "joint_delta" ? "تغییر واقعی بازار (مبنا)" : "قیمت واقعی آبشده (مبنا)");
    var htmlParts = [
      "<span class='bs-model-pill-actual'><i class='bs-pill-dot' style='background:#22d3ee'></i>" + esc(actualTitle) + "</span>"
    ];
    for (var i = 0; i < list.length; i++) {
      var ser = list[i];
      var faded = isModelFaded(ser.id);
      var primary = isPrimarySeries(ser.id);
      var sum = ser.summary;
      var statTxt = "";
      if (sum) {
        var maeVal = (state.chartMode === "bubble") ? sum.mae_toman : (sum.price_mae_toman !== null && sum.price_mae_toman !== undefined ? sum.price_mae_toman : sum.mae_toman);
        if (maeVal !== null && maeVal !== undefined) {
          statTxt = "MAE " + fmtToman(maeVal, false) + " ت";
        } else if (sum.total_points) {
          statTxt = toFa(sum.total_points) + " نقطه";
        }
      }
      var cls = "bs-model-pill" + (primary ? " is-primary" : "") + (faded ? " is-faded" : "");
      htmlParts.push(
        "<button type='button' class='" + cls + "' data-bs-toggle-model='" + esc(ser.id) + "' aria-pressed='" + (faded ? "false" : "true") + "' title='کلیک برای محو یا نمایش روی نمودار (بدون حذف)'>"
        + "<i class='bs-pill-dot' style='background:" + esc(ser.meta.color) + "'></i>"
        + "<span>" + esc(ser.meta.label) + "</span>"
        + (primary ? "<span class='bs-pill-primary-tag'>اصلی</span>" : "")
        + (statTxt ? ("<span class='bs-pill-stat'>" + esc(statTxt) + "</span>") : "")
        + "</button>"
      );
    }
    host.innerHTML = htmlParts.join("");

    var fadeBtns = document.getElementById("bs-fade-mode-btns");
    if (fadeBtns) {
      fadeBtns.querySelectorAll("[data-bs-fade-mode]").forEach(function (b) {
        b.classList.toggle("is-active", b.getAttribute("data-bs-fade-mode") === state.fadeMode);
      });
    }
    var presetBtns = document.getElementById("bs-series-preset-btns");
    if (presetBtns) {
      var visibleIds = [];
      for (var j = 0; j < list.length; j++) {
        if (!isModelFaded(list[j].id)) visibleIds.push(list[j].id);
      }
      var activePreset = "";
      if (list.length && visibleIds.length === list.length) activePreset = "all";
      else if (list.length && visibleIds.length === 0) activePreset = "only_actual";
      else if (list.length && visibleIds.length === 1 && visibleIds[0] === state.model) activePreset = "only_primary";
      presetBtns.querySelectorAll("[data-bs-series-preset]").forEach(function (b) {
        b.classList.toggle("is-active", b.getAttribute("data-bs-series-preset") === activePreset);
      });
    }
  }

  function renderChartLegend() {
    var host = document.getElementById("bs-chart-legend");
    if (!host) return;
    var list = getAvailableSeries(state.doc, state.chartMode);
    var visCnt = 0;
    for (var i = 0; i < list.length; i++) {
      if (!isModelFaded(list[i].id)) visCnt += 1;
    }
    if (state.chartMode === "joint_price") {
      host.innerHTML = ""
        + "<span><i class='bs-dot bs-dot-act'></i>قیمت واقعی آبشده (کلوز کندل ۵د)</span>"
        + "<span><i class='bs-dot bs-dot-joint'></i>مدل‌های فعال روی نمودار: " + toFa(visCnt) + " از " + toFa(list.length) + "</span>";
    } else if (state.chartMode === "joint_delta") {
      host.innerHTML = ""
        + "<span><i class='bs-dot bs-dot-actual-bar'></i>جهت تغییر واقعی بازار</span>"
        + "<span><i class='bs-dot bs-dot-joint'></i>مدل‌های فعال روی نمودار: " + toFa(visCnt) + " از " + toFa(list.length) + "</span>";
    } else {
      host.innerHTML = ""
        + "<span><i class='bs-dot bs-dot-act'></i>حباب محاسبه‌شده واقعی (x تومان)</span>"
        + "<span><i class='bs-dot bs-dot-band'></i>بازه اطمینان ±۱σ آینده (مدل اصلی)</span>"
        + "<span><i class='bs-dot bs-dot-pred'></i>مدل‌های فعال: " + toFa(visCnt) + " از " + toFa(list.length) + "</span>";
    }
  }

  function syncChartModeButtons() {
    var btns = document.getElementById("bs-chart-mode-btns");
    if (btns) {
      btns.querySelectorAll("[data-bs-chart-mode]").forEach(function (b) {
        b.classList.toggle("is-active", b.getAttribute("data-bs-chart-mode") === state.chartMode);
      });
    }
    renderChartLegend();
  }

  function syncHorizonButtons(horizon) {
    var hBtns = document.getElementById("bs-horizon-btns");
    if (!hBtns) return;
    hBtns.querySelectorAll("[data-bs-horizon]").forEach(function (b) {
      b.classList.toggle("is-active", b.getAttribute("data-bs-horizon") === horizon);
    });
  }

  var GAP_THRESHOLD_SEC = 1800;
  var GAP_CAP_SEC = 1800;

  function makeCompressedTimeScale(items, padLeft, plotW) {
    var epochs = [];
    var cum = [];
    var gapBefore = [];
    var gapIndices = [];
    var n = items ? items.length : 0;
    var total = 0;
    for (var i = 0; i < n; i++) {
      var ep = Number(items[i].target_epoch);
      if (!isFinite(ep)) ep = (i > 0) ? epochs[i - 1] : 0;
      epochs.push(ep);
      if (i === 0) {
        cum.push(0);
        gapBefore.push(false);
        continue;
      }
      var dt = Math.max(0, ep - epochs[i - 1]);
      var isGap = dt > GAP_THRESHOLD_SEC;
      var effDt = isGap ? GAP_CAP_SEC : dt;
      total += effDt;
      cum.push(total);
      gapBefore.push(isGap);
      if (isGap) gapIndices.push(i);
    }
    var totalSpan = total;

    function xOf(epoch) {
      if (n === 0) return padLeft;
      if (n === 1 || totalSpan <= 0) return padLeft + plotW * 0.5;
      var t = Number(epoch);
      if (!isFinite(t)) t = epochs[0];
      if (t <= epochs[0]) return padLeft;
      if (t >= epochs[n - 1]) return padLeft + plotW;
      var j = 0;
      for (var k = 1; k < n; k++) {
        if (epochs[k] >= t) { j = k - 1; break; }
      }
      var lo = epochs[j];
      var hi = epochs[j + 1];
      var frac = (hi > lo) ? ((t - lo) / (hi - lo)) : 0;
      var cVal = cum[j] + frac * (cum[j + 1] - cum[j]);
      return padLeft + (cVal / totalSpan) * plotW;
    }

    return {
      xOf: xOf,
      isGapBefore: function (idx) { return Boolean(gapBefore[idx]); },
      gapIndices: gapIndices
    };
  }

  function drawChartAxes(ctx, pad, plotW, plotH, minY, maxY, xOf, items, formatY, timeScale) {
    ctx.font = "11px Vazirmatn, system-ui, sans-serif";
    ctx.textBaseline = "middle";
    ctx.textAlign = "left";
    var steps = 5;
    for (var s = 0; s <= steps; s++) {
      var frac = s / steps;
      var val = maxY - frac * (maxY - minY);
      var yy = pad.top + frac * plotH;
      ctx.strokeStyle = "rgba(148, 163, 184, 0.14)";
      ctx.lineWidth = 1;
      ctx.beginPath();
      ctx.moveTo(pad.left, yy);
      ctx.lineTo(pad.left + plotW, yy);
      ctx.stroke();
      ctx.fillStyle = "#94a3b8";
      ctx.fillText(formatY(val), pad.left + plotW + 8, yy);
    }

    var lastDate = "";
    var lastLabelX = -999;
    ctx.textAlign = "center";
    ctx.textBaseline = "top";
    for (var j = 0; j < items.length; j++) {
      var pt = items[j];
      var xx = xOf(Number(pt.target_epoch));
      var dJalali = String(pt.target_date_jalali || "");
      var tStr = String(pt.target_time || "");
      var gapBefore = Boolean(timeScale && timeScale.isGapBefore(j));
      if (gapBefore) {
        ctx.save();
        ctx.setLineDash([2, 4]);
        ctx.strokeStyle = "rgba(148, 163, 184, 0.28)";
        ctx.lineWidth = 1;
        ctx.beginPath();
        ctx.moveTo(xx, pad.top);
        ctx.lineTo(xx, pad.top + plotH);
        ctx.stroke();
        ctx.restore();
      }
      if (lastDate && dJalali && dJalali !== lastDate) {
        ctx.save();
        ctx.setLineDash([3, 4]);
        ctx.strokeStyle = "rgba(245, 158, 11, 0.32)";
        ctx.beginPath();
        ctx.moveTo(xx, pad.top);
        ctx.lineTo(xx, pad.top + plotH);
        ctx.stroke();
        ctx.restore();
      }
      var fresh = (dJalali && dJalali !== lastDate) || gapBefore;
      if (xx - lastLabelX >= 68 || (fresh && xx - lastLabelX >= 48)) {
        var lbl = toFa(tStr);
        if (fresh && dJalali) lbl = lbl + " · " + toFa(dJalali.slice(5));
        ctx.fillStyle = fresh ? "#fbbf24" : "#94a3b8";
        ctx.fillText(lbl, Math.max(pad.left + 26, Math.min(pad.left + plotW - 26, xx)), pad.top + plotH + 8);
        lastLabelX = xx;
      }
      if (dJalali) lastDate = dJalali;
    }
  }

  function getDocNowEpoch() {
    var ep = Number(state.doc && state.doc.now_epoch);
    if (isFinite(ep) && ep > 0) return ep;
    var tape = (state.doc && state.doc.actual_price_tape) || [];
    if (tape.length) {
      var tailEp = Number(tape[tape.length - 1].epoch);
      if (isFinite(tailEp) && tailEp > 0) return tailEp;
    }
    return Math.floor(Date.now() / 1000);
  }

  function getActualTapeInRange(minEp, maxEp) {
    var raw = (state.doc && state.doc.actual_price_tape) || [];
    var out = [];
    for (var i = 0; i < raw.length; i++) {
      var p = raw[i];
      if (!p) continue;
      var ep = Number(p.epoch);
      var px = Number(p.price_toman);
      if (!isFinite(ep) || !isFinite(px) || px <= 0) continue;
      if (minEp !== null && minEp !== undefined && ep < minEp) continue;
      if (maxEp !== null && maxEp !== undefined && ep > maxEp) continue;
      out.push({
        epoch: ep,
        price_toman: px,
        time: p.time || "",
        date_jalali: p.date_jalali || "",
        jalali_dt: p.jalali_dt || "",
        is_live: Boolean(p.is_live)
      });
    }
    return out;
  }

  function lookupTapePriceForPastSlot(targetEp, nowEp) {
    var t = Number(targetEp);
    if (!isFinite(t) || t > nowEp) return null;
    var raw = (state.doc && state.doc.actual_price_tape) || [];
    var bestPost = null;
    var bestPre = null;
    for (var i = 0; i < raw.length; i++) {
      var p = raw[i];
      if (!p) continue;
      var ep = Number(p.epoch);
      var px = Number(p.price_toman);
      if (!isFinite(ep) || !isFinite(px) || px <= 0) continue;
      if (!p.is_live && ep >= t && ep <= t + 600) {
        if (!bestPost || ep < bestPost.epoch) bestPost = { epoch: ep, price_toman: px, time: p.time || "", is_live: false };
      } else if (ep <= t && (t - ep) <= 300) {
        if (!bestPre || ep > bestPre.epoch) bestPre = { epoch: ep, price_toman: px, time: p.time || "", is_live: Boolean(p.is_live) };
      }
    }
    if (bestPost) return bestPost;
    if (bestPre) return bestPre;
    var live = state.doc && state.doc.live_abshodeh;
    if (live && isFinite(Number(live.epoch)) && isFinite(Number(live.price_toman)) && Number(live.price_toman) > 0 && Math.abs(nowEp - t) <= 300) {
      return { epoch: Number(live.epoch), price_toman: Number(live.price_toman), time: live.time || "", is_live: Boolean(live.is_live) };
    }
    return null;
  }

  function buildScaleItemsWithTape(slots, tapePts) {
    var seen = {};
    var items = [];
    for (var i = 0; i < (slots ? slots.length : 0); i++) {
      var sl = slots[i];
      var ep = Number(sl.target_epoch);
      if (!isFinite(ep) || seen[ep]) continue;
      seen[ep] = true;
      items.push({ target_epoch: ep, target_time: sl.target_time || "", target_date_jalali: sl.target_date_jalali || "" });
    }
    for (var j = 0; j < (tapePts ? tapePts.length : 0); j++) {
      var tp = tapePts[j];
      var tep = Number(tp.epoch);
      if (!isFinite(tep) || seen[tep]) continue;
      seen[tep] = true;
      items.push({ target_epoch: tep, target_time: tp.time || "", target_date_jalali: tp.date_jalali || "" });
    }
    items.sort(function (a, b) { return a.target_epoch - b.target_epoch; });
    return items;
  }

  function isSlotGapBefore(list, idx, getEpFn) {
    if (idx <= 0 || !list || idx >= list.length) return false;
    var cur = Number(getEpFn(list[idx]));
    var prev = Number(getEpFn(list[idx - 1]));
    return isFinite(cur) && isFinite(prev) && (cur - prev) > GAP_THRESHOLD_SEC;
  }

  function buildLivePriceBadgeHtml() {
    var live = state.doc && state.doc.live_abshodeh;
    if (!live || !isFinite(Number(live.price_toman)) || Number(live.price_toman) <= 0) return "";
    var lbl = live.is_live ? "قیمت لحظه‌ای آبشده" : "آخرین کلوز ۵د";
    var timeTxt = live.time ? (" (" + toFa(live.time) + ")") : "";
    return "<span class='bs-badge' style='border-color:rgba(34,211,238,0.45);color:#22d3ee'>" + lbl + ": " + fmtToman(live.price_toman, false) + " ت" + timeTxt + "</span>";
  }

  function appendHudActualOrLiveChips(chips, sl, mode, actVal, nowEp, isHover) {
    if (actVal !== null && actVal !== undefined && isFinite(actVal)) {
      var actLbl = (mode === "spread_vs_meta" || mode === "spread_vs_v3" || mode === "spread_vs_v32") ? "واقعی − مبنا" : "واقعی";
      chips.push("<span class='bs-hud-chip'><i class='bs-pill-dot' style='background:#22d3ee'></i> " + actLbl + ": <strong class='bs-cyan'>" + fmtToman(actVal, mode !== "price") + " ت</strong></span>");
    } else if (mode === "price" && sl.target_epoch <= nowEp) {
      var tMatch = lookupTapePriceForPastSlot(sl.target_epoch, nowEp);
      if (tMatch) {
        var tLbl = tMatch.is_live ? "لحظه‌ای (" + toFa(tMatch.time) + ")" : "واقعی (کندل ۵د)";
        chips.push("<span class='bs-hud-chip'><i class='bs-pill-dot' style='background:#22d3ee'></i> " + tLbl + ": <strong class='bs-cyan'>" + fmtToman(tMatch.price_toman, false) + " ت</strong></span>");
      } else if (sl.origin_abshodeh_toman) {
        chips.push("<span class='bs-hud-chip bs-amber'>مبنای ثبت: " + fmtToman(sl.origin_abshodeh_toman, false) + " ت</span>");
      }
    } else if (sl.origin_abshodeh_toman) {
      chips.push("<span class='bs-hud-chip bs-amber'>مبنای ثبت: " + fmtToman(sl.origin_abshodeh_toman, false) + " ت (در انتظار تا " + toFa(sl.target_time || "—") + ")</span>");
    }
    if (!isHover && mode === "price") {
      var live = state.doc && state.doc.live_abshodeh;
      if (live && isFinite(Number(live.price_toman)) && Number(live.price_toman) > 0) {
        var liveLbl = live.is_live ? ("لحظه‌ای" + (live.time ? " " + toFa(live.time) : "")) : ("کلوز ۵د" + (live.time ? " " + toFa(live.time) : ""));
        chips.push("<span class='bs-hud-chip'><i class='bs-pill-dot' style='background:#22d3ee'></i> " + liveLbl + ": <strong class='bs-cyan'>" + fmtToman(live.price_toman, false) + " ت</strong></span>");
      }
    }
  }

  function drawLiveTipDot(ctx, x, y, isLive) {
    if (isLive) {
      ctx.save();
      ctx.fillStyle = "rgba(34, 211, 238, 0.28)";
      ctx.beginPath();
      ctx.arc(x, y, 7.5, 0, Math.PI * 2);
      ctx.fill();
      ctx.fillStyle = "#22d3ee";
      ctx.beginPath();
      ctx.arc(x, y, 4.5, 0, Math.PI * 2);
      ctx.fill();
      ctx.fillStyle = "#f8fafc";
      ctx.beginPath();
      ctx.arc(x, y, 1.8, 0, Math.PI * 2);
      ctx.fill();
      ctx.restore();
    } else {
      ctx.save();
      ctx.fillStyle = "#22d3ee";
      ctx.beginPath();
      ctx.arc(x, y, 4.2, 0, Math.PI * 2);
      ctx.fill();
      ctx.restore();
    }
  }

  function drawActualTapeOverlay(ctx, pad, plotW, plotH, tapePts, xOf, yOf, maxPlotEpoch, avoidTagY) {
    if (!tapePts || !tapePts.length) return;
    ctx.save();
    ctx.strokeStyle = "#06b6d4";
    ctx.lineWidth = 2.6;
    ctx.beginPath();
    var aStart = false;
    for (var i = 0; i < tapePts.length; i++) {
      var px = Number(tapePts[i].price_toman);
      var ep = Number(tapePts[i].epoch);
      if (!isFinite(px) || !isFinite(ep)) { aStart = false; continue; }
      var x = xOf(ep);
      var y = yOf(px);
      if (!aStart || isSlotGapBefore(tapePts, i, function (item) { return item.epoch; })) {
        ctx.moveTo(x, y);
        aStart = true;
      } else {
        ctx.lineTo(x, y);
      }
    }
    ctx.stroke();

    var closedR = tapePts.length > 90 ? 1.8 : 2.5;
    for (var j = 0; j < tapePts.length - 1; j++) {
      ctx.fillStyle = "#22d3ee";
      ctx.beginPath();
      ctx.arc(xOf(tapePts[j].epoch), yOf(tapePts[j].price_toman), closedR, 0, Math.PI * 2);
      ctx.fill();
    }
    var last = tapePts[tapePts.length - 1];
    var lx = xOf(last.epoch);
    var ly = yOf(last.price_toman);
    if (isFinite(maxPlotEpoch) && last.epoch < maxPlotEpoch - 60) {
      ctx.save();
      ctx.setLineDash([3, 3]);
      ctx.strokeStyle = "rgba(34, 211, 238, 0.35)";
      ctx.lineWidth = 1;
      ctx.beginPath();
      ctx.moveTo(lx, pad.top);
      ctx.lineTo(lx, pad.top + plotH);
      ctx.stroke();
      ctx.restore();
    }
    drawLiveTipDot(ctx, lx, ly, Boolean(last.is_live));

    var yy = Math.max(pad.top + 9, Math.min(pad.top + plotH - 9, ly));
    if (avoidTagY !== null && avoidTagY !== undefined && isFinite(avoidTagY) && Math.abs(yy - avoidTagY) < 20) {
      var upTry = yy - 20;
      var dnTry = yy + 20;
      if (ly <= avoidTagY && upTry >= pad.top + 9) yy = upTry;
      else if (dnTry <= pad.top + plotH - 9) yy = dnTry;
      else if (upTry >= pad.top + 9) yy = upTry;
    }
    var boxX = pad.left + plotW + 3;
    var boxW = Math.max(66, pad.right - 6);
    ctx.fillStyle = "#22d3ee";
    ctx.fillRect(boxX, yy - 9, boxW, 18);
    ctx.fillStyle = "#06111f";
    ctx.font = "bold 10px Vazirmatn, system-ui, sans-serif";
    ctx.textAlign = "left";
    ctx.textBaseline = "middle";
    ctx.fillText(fmtToman(last.price_toman, false) + " ت", boxX + 4, yy);
    ctx.restore();
  }

  function drawFallbackSlotActualLine(ctx, coords, yOf, hoverIdx) {
    ctx.save();
    ctx.strokeStyle = "#06b6d4";
    ctx.lineWidth = 2.7;
    ctx.beginPath();
    var aStart = false;
    for (var ai = 0; ai < coords.length; ai++) {
      var aRaw = coords[ai].slot.actual_abshodeh_toman;
      if (aRaw === null || aRaw === undefined || !isFinite(aRaw)) { aStart = false; continue; }
      var aY = yOf(aRaw);
      if (!aStart || isSlotGapBefore(coords, ai, function (c) { return c.slot.target_epoch; })) { ctx.moveTo(coords[ai].x, aY); aStart = true; }
      else ctx.lineTo(coords[ai].x, aY);
    }
    ctx.stroke();
    for (var ad = 0; ad < coords.length; ad++) {
      var adRaw = coords[ad].slot.actual_abshodeh_toman;
      if (adRaw === null || adRaw === undefined || !isFinite(adRaw)) continue;
      ctx.fillStyle = "#22d3ee";
      ctx.beginPath();
      ctx.arc(coords[ad].x, yOf(adRaw), ad === hoverIdx ? 5.8 : 3.5, 0, Math.PI * 2);
      ctx.fill();
    }
    ctx.restore();
  }

  function drawFutureZoneAndTag(ctx, pad, plotW, plotH, coords, yKey, tagText, tagColor, nowEpoch, xOfFn) {
    if (!coords || !coords.length) return null;
    var xStart = -1;
    if (nowEpoch && typeof xOfFn === "function") {
      var lastCoord = coords[coords.length - 1];
      var lastEp = Number(lastCoord && lastCoord.pt && lastCoord.pt.target_epoch);
      if (isFinite(lastEp) && lastEp > nowEpoch) {
        xStart = Math.max(pad.left, Math.min(pad.left + plotW - 8, xOfFn(nowEpoch)));
      }
    } else {
      var lastMatured = -1;
      for (var m = coords.length - 1; m >= 0; m--) {
        if (coords[m].pt && coords[m].pt.status === "matured") {
          lastMatured = m;
          break;
        }
      }
      var firstPending = -1;
      for (var i = lastMatured + 1; i < coords.length; i++) {
        if (coords[i].pt && coords[i].pt.status === "pending") {
          firstPending = i;
          break;
        }
      }
      if (firstPending >= 0) xStart = Math.max(pad.left, coords[firstPending].x - 4);
    }
    if (xStart >= 0) {
      var zoneW = Math.max(8, (pad.left + plotW) - xStart);
      ctx.save();
      ctx.fillStyle = "rgba(16, 185, 129, 0.06)";
      ctx.fillRect(xStart, pad.top, zoneW, plotH);
      ctx.setLineDash([4, 4]);
      ctx.strokeStyle = "rgba(16, 185, 129, 0.55)";
      ctx.lineWidth = 1.2;
      ctx.beginPath();
      ctx.moveTo(xStart, pad.top);
      ctx.lineTo(xStart, pad.top + plotH);
      ctx.stroke();
      ctx.font = "10px Vazirmatn, system-ui, sans-serif";
      ctx.textAlign = "left";
      ctx.textBaseline = "top";
      ctx.fillStyle = "#34d399";
      ctx.fillText("پیشِ رو ←", Math.min(pad.left + plotW - 56, xStart + 6), pad.top + 3);
      ctx.restore();
    }
    var drawnY = null;
    var last = coords[coords.length - 1];
    var yVal = last ? last[yKey] : null;
    if (yVal !== null && yVal !== undefined && isFinite(yVal) && tagText) {
      var yy = Math.max(pad.top + 9, Math.min(pad.top + plotH - 9, yVal));
      drawnY = yy;
      var boxX = pad.left + plotW + 3;
      var boxW = Math.max(66, pad.right - 6);
      ctx.save();
      ctx.fillStyle = tagColor || "#10b981";
      ctx.fillRect(boxX, yy - 9, boxW, 18);
      ctx.fillStyle = "#06111f";
      ctx.font = "bold 10px Vazirmatn, system-ui, sans-serif";
      ctx.textAlign = "left";
      ctx.textBaseline = "middle";
      ctx.fillText(tagText, boxX + 4, yy);
      ctx.restore();
    }
    return drawnY;
  }

  function drawUnifiedSeriesChart(ctx, width, height, emptyEl, mode) {
    var noteEl = document.getElementById("bs-chart-note");
    var seriesList = getAvailableSeries(state.doc, mode);
    state.seriesList = seriesList;
    renderModelPills();
    renderChartLegend();

    var slots = buildUnifiedTimeline(seriesList, mode);
    var pad = { left: 16, right: 104, top: 24, bottom: 38 };
    var plotW = Math.max(80, width - pad.left - pad.right);
    var plotH = Math.max(80, height - pad.top - pad.bottom);

    if (!slots.length) {
      state.coords = [];
      if (emptyEl) {
        emptyEl.textContent = (state.doc && state.doc.error) ? state.doc.error : "هنوز داده‌ای برای این افق در بازه انتخابی ثبت نشده است.";
        emptyEl.hidden = false;
      }
      return false;
    }
    if (emptyEl) emptyEl.hidden = true;

    var maturedCnt = 0;
    for (var mc = 0; mc < slots.length; mc++) {
      var actCheck = (mode === "bubble") ? slots[mc].actual_bubble_toman : slots[mc].actual_abshodeh_toman;
      if (actCheck !== null && actCheck !== undefined) maturedCnt += 1;
    }

    if (noteEl) {
      var visCount = 0;
      for (var vc = 0; vc < seriesList.length; vc++) {
        if (!isModelFaded(seriesList[vc].id)) visCount += 1;
      }
      if (mode === "joint_price") {
        noteEl.textContent = "مقایسه هم‌زمان " + toFa(visCount) + " مدل فعال با قیمت واقعی آبشده (خط فیروزه‌ای) · روی نام هر مدل کلیک کنید تا فقط محو شود و حذف نشود.";
      } else if (mode === "joint_delta") {
        noteEl.textContent = "تغییر مورد انتظار " + toFa(visCount) + " مدل فعال حول صفر در برابر جهت تغییر واقعی بازار (ستون‌ها).";
      } else if (maturedCnt === 0) {
        noteEl.textContent = "مقایسه هم‌زمان " + toFa(visCount) + " مدل حباب روی تایم‌لاین؛ اولین تسویه واقعی پس از رسیدن زمان هدف ثبت می‌شود.";
      } else {
        noteEl.textContent = "مقایسه هم‌زمان " + toFa(visCount) + " مدل حباب در برابر حباب واقعی بازار (خط فیروزه‌ای).";
      }
    }

    var yVals = (mode === "joint_delta") ? [0] : [];
    for (var yi = 0; yi < slots.length; yi++) {
      var slY = slots[yi];
      if (mode === "joint_price" && slY.actual_abshodeh_toman !== null) {
        yVals.push(slY.actual_abshodeh_toman);
      } else if (mode === "bubble" && slY.actual_bubble_toman !== null) {
        yVals.push(slY.actual_bubble_toman);
      }
      for (var si = 0; si < seriesList.length; si++) {
        var sItem = seriesList[si];
        if (isModelFaded(sItem.id)) continue;
        var ptS = slY.byModel[sItem.id];
        if (!ptS) continue;
        var vS = getSeriesVal(sItem.id, ptS, mode);
        if (vS !== null) yVals.push(vS);
        if (mode === "bubble" && sItem.id === state.model && maturedCnt > 0 && ptS.status === "pending" && ptS.sigma_toman) {
          yVals.push(vS + Number(ptS.sigma_toman));
          yVals.push(vS - Number(ptS.sigma_toman));
        }
      }
    }
    var liveJoint = (mode === "joint_price" && state.doc && state.doc.live_abshodeh && state.doc.live_abshodeh.is_live) ? state.doc.live_abshodeh : null;
    if (liveJoint && isFinite(Number(liveJoint.price_toman)) && Number(liveJoint.price_toman) > 0) {
      yVals.push(Number(liveJoint.price_toman));
    }
    if (yVals.length === 0 || (mode === "joint_delta" && yVals.length === 1)) {
      for (var fi = 0; fi < slots.length; fi++) {
        var slF = slots[fi];
        for (var sf = 0; sf < seriesList.length; sf++) {
          var vF = getSeriesVal(seriesList[sf].id, slF.byModel[seriesList[sf].id], mode);
          if (vF !== null) yVals.push(vF);
        }
      }
    }
    if (!yVals.length) yVals.push(0);

    var minY = Math.min.apply(null, yVals);
    var maxY = Math.max.apply(null, yVals);
    if (mode === "bubble") {
      if (minY > 0 && minY < 400000) minY = 0;
      if (maxY < 0 && maxY > -400000) maxY = 0;
    }
    var spanY = Math.max(mode === "joint_delta" ? 80000 : 150000, maxY - minY);
    var padFrac = mode === "joint_delta" ? 0.18 : 0.14;
    minY -= spanY * padFrac;
    maxY += spanY * padFrac;

    var ts = makeCompressedTimeScale(slots, pad.left, plotW);
    function xOf(t) { return ts.xOf(t); }
    function yOf(v) { return pad.top + (1 - (v - minY) / (maxY - minY)) * plotH; }

    drawChartAxes(ctx, pad, plotW, plotH, minY, maxY, xOf, slots, function (val) {
      return fmtToman(val, mode !== "joint_price") + " ت";
    }, ts);

    if (mode !== "joint_price" && minY <= 0 && maxY >= 0) {
      var yZero = yOf(0);
      ctx.save();
      ctx.setLineDash([4, 4]);
      ctx.strokeStyle = "rgba(226, 232, 240, 0.42)";
      ctx.lineWidth = 1.2;
      ctx.beginPath();
      ctx.moveTo(pad.left, yZero);
      ctx.lineTo(pad.left + plotW, yZero);
      ctx.stroke();
      ctx.restore();
    }

    var coords = [];
    for (var ci = 0; ci < slots.length; ci++) {
      var slC = slots[ci];
      coords.push({
        kind: "unified_" + mode,
        mode: mode,
        x: xOf(slC.target_epoch),
        slot: slC,
        pt: slC.primaryPt || { target_epoch: slC.target_epoch, status: slC.status }
      });
    }
    state.coords = coords;

    if (mode === "joint_delta") {
      var yZeroD = yOf(0);
      var barW = Math.max(3, Math.min(9, Math.floor(plotW / Math.max(12, coords.length * 1.8))));
      for (var ri = 0; ri < coords.length; ri++) {
        var cr = coords[ri];
        var aChg = cr.slot.actual_delta_toman;
        if (aChg === null || aChg === undefined || !isFinite(aChg)) continue;
        var clamped = Math.max(minY, Math.min(maxY, aChg));
        var yActD = yOf(clamped);
        ctx.fillStyle = aChg >= 0 ? "rgba(6, 182, 212, 0.22)" : "rgba(244, 63, 94, 0.22)";
        ctx.fillRect(cr.x - barW * 0.5, Math.min(yZeroD, yActD), barW, Math.max(2, Math.abs(yActD - yZeroD)));
        if (clamped !== aChg) {
          ctx.fillStyle = aChg >= 0 ? "#22d3ee" : "#fb7185";
          ctx.fillRect(cr.x - barW * 0.5, aChg >= 0 ? pad.top : (pad.top + plotH - 2), barW, 2);
        }
      }
    }

    if (mode === "bubble" && !isModelFaded(state.model)) {
      var pendingGroups = [];
      var grpBuf = [];
      for (var kp = 0; kp < coords.length; kp++) {
        var ptB = coords[kp].slot.byModel[state.model];
        var hasBand = Boolean(ptB && ptB.status === "pending" && ptB.sigma_toman);
        if (!hasBand) {
          if (grpBuf.length) { pendingGroups.push(grpBuf); grpBuf = []; }
          continue;
        }
        if (grpBuf.length && ts.isGapBefore(kp)) {
          pendingGroups.push(grpBuf);
          grpBuf = [];
        }
        grpBuf.push({ x: coords[kp].x, pt: ptB });
      }
      if (grpBuf.length) pendingGroups.push(grpBuf);
      if (pendingGroups.length) {
        ctx.save();
        ctx.fillStyle = "rgba(245, 158, 11, 0.14)";
        var yClamp = function (v) { return Math.max(pad.top, Math.min(pad.top + plotH, yOf(v))); };
        for (var pgi = 0; pgi < pendingGroups.length; pgi++) {
          var grp = pendingGroups[pgi];
          ctx.beginPath();
          for (var gm = 0; gm < grp.length; gm++) {
            var yHi = yClamp(Number(grp[gm].pt.pred_bubble_toman) + Number(grp[gm].pt.sigma_toman));
            if (gm === 0) ctx.moveTo(grp[gm].x - (grp.length === 1 ? 10 : 0), yHi);
            else ctx.lineTo(grp[gm].x, yHi);
          }
          if (grp.length === 1) {
            var g0 = grp[0];
            ctx.lineTo(g0.x + 10, yClamp(Number(g0.pt.pred_bubble_toman) + Number(g0.pt.sigma_toman)));
            ctx.lineTo(g0.x + 10, yClamp(Number(g0.pt.pred_bubble_toman) - Number(g0.pt.sigma_toman)));
            ctx.lineTo(g0.x - 10, yClamp(Number(g0.pt.pred_bubble_toman) - Number(g0.pt.sigma_toman)));
          } else {
            for (var gm2 = grp.length - 1; gm2 >= 0; gm2--) {
              ctx.lineTo(grp[gm2].x, yClamp(Number(grp[gm2].pt.pred_bubble_toman) - Number(grp[gm2].pt.sigma_toman)));
            }
          }
          ctx.closePath();
          ctx.fill();
        }
        ctx.restore();
      }
    }

    var ghostSeries = [];
    var regularSeries = [];
    var primarySeries = [];
    for (var pi = 0; pi < seriesList.length; pi++) {
      var ps = seriesList[pi];
      if (isModelFaded(ps.id)) {
        if (state.fadeMode === "ghost") ghostSeries.push(ps);
      } else if (isPrimarySeries(ps.id)) {
        primarySeries.push(ps);
      } else {
        regularSeries.push(ps);
      }
    }
    var orderedPasses = ghostSeries.concat(regularSeries, primarySeries);

    function drawOneSeries(ser, isGhost) {
      ctx.save();
      ctx.globalAlpha = isGhost ? 0.15 : (isPrimarySeries(ser.id) ? 1.0 : 0.92);
      ctx.strokeStyle = ser.meta.color;
      ctx.lineWidth = isGhost ? 1.2 : ser.meta.width;
      if (ser.meta.dash && ser.meta.dash.length) ctx.setLineDash(ser.meta.dash);
      ctx.beginPath();
      var started = false;
      for (var i = 0; i < coords.length; i++) {
        var pt = coords[i].slot.byModel[ser.id];
        var val = getSeriesVal(ser.id, pt, mode);
        if (val === null) {
          started = false;
          continue;
        }
        var yy = yOf(val);
        if (!started || ts.isGapBefore(i)) {
          ctx.moveTo(coords[i].x, yy);
          started = true;
        } else {
          ctx.lineTo(coords[i].x, yy);
        }
      }
      ctx.stroke();

      if (!isGhost) {
        var rBase = isPrimarySeries(ser.id) ? 3.5 : 2.5;
        ctx.setLineDash([]);
        for (var d = 0; d < coords.length; d++) {
          var dPt = coords[d].slot.byModel[ser.id];
          var dVal = getSeriesVal(ser.id, dPt, mode);
          if (dVal === null) continue;
          ctx.fillStyle = ser.meta.color;
          ctx.beginPath();
          ctx.arc(coords[d].x, yOf(dVal), d === state.hoverIdx ? (rBase + 2.2) : rBase, 0, Math.PI * 2);
          ctx.fill();
        }
      }
      ctx.restore();
    }

    for (var op = 0; op < orderedPasses.length; op++) {
      drawOneSeries(orderedPasses[op], isModelFaded(orderedPasses[op].id));
    }

    if (mode !== "joint_delta") {
      ctx.save();
      ctx.strokeStyle = "#06b6d4";
      ctx.lineWidth = 2.7;
      ctx.beginPath();
      var actStarted = false;
      var lastActX = null;
      var lastActY = null;
      var lastActEp = null;
      for (var ai = 0; ai < coords.length; ai++) {
        var aRaw = (mode === "bubble") ? coords[ai].slot.actual_bubble_toman : coords[ai].slot.actual_abshodeh_toman;
        if (aRaw === null || aRaw === undefined || !isFinite(aRaw)) {
          actStarted = false;
          continue;
        }
        var aY = yOf(aRaw);
        lastActX = coords[ai].x;
        lastActY = aY;
        lastActEp = Number(coords[ai].slot.target_epoch);
        if (!actStarted || ts.isGapBefore(ai)) {
          ctx.moveTo(coords[ai].x, aY);
          actStarted = true;
        } else {
          ctx.lineTo(coords[ai].x, aY);
        }
      }
      if (liveJoint && isFinite(Number(liveJoint.epoch)) && isFinite(Number(liveJoint.price_toman)) && Number(liveJoint.price_toman) > 0) {
        var ljEp = Number(liveJoint.epoch);
        var ljX = xOf(ljEp);
        var ljY = yOf(Number(liveJoint.price_toman));
        if (lastActX !== null && (!isFinite(lastActEp) || (ljEp >= lastActEp && (ljEp - lastActEp) <= GAP_THRESHOLD_SEC))) {
          if (!actStarted) ctx.moveTo(lastActX, lastActY);
          ctx.lineTo(ljX, ljY);
        }
      }
      ctx.stroke();
      for (var ad = 0; ad < coords.length; ad++) {
        var adRaw = (mode === "bubble") ? coords[ad].slot.actual_bubble_toman : coords[ad].slot.actual_abshodeh_toman;
        if (adRaw === null || adRaw === undefined || !isFinite(adRaw)) continue;
        ctx.fillStyle = "#22d3ee";
        ctx.beginPath();
        ctx.arc(coords[ad].x, yOf(adRaw), ad === state.hoverIdx ? 5.8 : 3.5, 0, Math.PI * 2);
        ctx.fill();
      }
      if (liveJoint && isFinite(Number(liveJoint.epoch)) && isFinite(Number(liveJoint.price_toman)) && Number(liveJoint.price_toman) > 0) {
        drawLiveTipDot(ctx, xOf(Number(liveJoint.epoch)), yOf(Number(liveJoint.price_toman)), true);
      }
      ctx.restore();
    }

    var tagSeries = null;
    if (primarySeries.length) tagSeries = primarySeries[primarySeries.length - 1];
    else if (regularSeries.length) tagSeries = regularSeries[regularSeries.length - 1];
    var tagY = null;
    var tagTxt = "";
    var tagClr = "#10b981";
    if (tagSeries) {
      for (var ti = coords.length - 1; ti >= 0; ti--) {
        var tVal = getSeriesVal(tagSeries.id, coords[ti].slot.byModel[tagSeries.id], mode);
        if (tVal !== null) {
          tagY = yOf(tVal);
          tagTxt = fmtToman(tVal, mode !== "joint_price") + " ت";
          tagClr = tagSeries.meta.color;
          break;
        }
      }
    }
    var taggedCoords = coords.map(function (c) {
      var vTop = tagSeries ? getSeriesVal(tagSeries.id, c.slot.byModel[tagSeries.id], mode) : null;
      return {
        x: c.x,
        pt: c.pt,
        yTag: vTop !== null ? yOf(vTop) : tagY
      };
    });
    drawFutureZoneAndTag(ctx, pad, plotW, plotH, taggedCoords, "yTag", tagTxt, tagClr, getDocNowEpoch(), xOf);
    return true;
  }

  function drawJointPriceChart(ctx, width, height, emptyEl) {
    return drawUnifiedSeriesChart(ctx, width, height, emptyEl, "joint_price");
  }

  function drawJointDeltaChart(ctx, width, height, emptyEl) {
    return drawUnifiedSeriesChart(ctx, width, height, emptyEl, "joint_delta");
  }

  function drawChart() {
    var canvas = document.getElementById("bs-timeline-canvas");
    var wrap = document.getElementById("bs-canvas-wrap");
    var emptyEl = document.getElementById("bs-empty");
    if (!canvas || !wrap) return;

    var rect = wrap.getBoundingClientRect();
    var width = Math.max(320, Math.floor(rect.width || 800));
    var height = Math.max(260, Math.floor(rect.height || 380));
    var dpr = window.devicePixelRatio || 1;
    canvas.width = Math.floor(width * dpr);
    canvas.height = Math.floor(height * dpr);

    var ctx = canvas.getContext("2d");
    if (!ctx) return;
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    ctx.clearRect(0, 0, width, height);

    var pad = { left: 16, right: 104, top: 24, bottom: 38 };
    var plotH = Math.max(80, height - pad.top - pad.bottom);
    var ok = false;
    if (state.chartMode === "joint_delta") {
      ok = drawJointDeltaChart(ctx, width, height, emptyEl);
    } else if (state.chartMode === "bubble") {
      ok = drawUnifiedSeriesChart(ctx, width, height, emptyEl, "bubble");
    } else {
      ok = drawJointPriceChart(ctx, width, height, emptyEl);
    }
    if (ok && state.hoverIdx >= 0 && state.hoverIdx < state.coords.length) {
      var ch = state.coords[state.hoverIdx];
      ctx.save();
      ctx.strokeStyle = "rgba(248, 250, 252, 0.35)";
      ctx.setLineDash([3, 3]);
      ctx.lineWidth = 1;
      ctx.beginPath();
      ctx.moveTo(ch.x, pad.top);
      ctx.lineTo(ch.x, pad.top + plotH);
      ctx.stroke();
      ctx.restore();
    }
    renderHud(state.hoverIdx);
  }

  function podSeriesMetaFor(code) {
    if (POD_SERIES_META[code]) return POD_SERIES_META[code];
    return { color: "#e2e8f0", dash: [3, 3], width: 1.7, label: code };
  }

  function isPodFaded(code) {
    return Boolean(podState.faded && podState.faded[code]);
  }

  function getPodHorizonBlock() {
    var pm = state.doc && state.doc.pod_models;
    if (!pm || !pm.available || !pm.horizons) return null;
    if (pm.horizons[podState.horizon]) return pm.horizons[podState.horizon];
    var keys = Object.keys(pm.horizons);
    if (keys.length) {
      podState.horizon = keys[0];
      return pm.horizons[keys[0]];
    }
    return null;
  }

  function getAvailablePodSeries(hBlock) {
    if (!hBlock || !hBlock.series) return [];
    var serMap = hBlock.series;
    var sumMap = hBlock.summary || {};
    var out = [];
    var seen = {};
    for (var i = 0; i < POD_SERIES_ORDER.length; i++) {
      var sid = POD_SERIES_ORDER[i];
      if (Array.isArray(serMap[sid]) && serMap[sid].length) {
        seen[sid] = true;
        out.push({ id: sid, meta: podSeriesMetaFor(sid), pts: serMap[sid], summary: sumMap[sid] || null });
      }
    }
    var extras = Object.keys(serMap);
    for (var j = 0; j < extras.length; j++) {
      var ek = extras[j];
      if (!seen[ek] && Array.isArray(serMap[ek]) && serMap[ek].length) {
        out.push({ id: ek, meta: podSeriesMetaFor(ek), pts: serMap[ek], summary: sumMap[ek] || null });
      }
    }
    return out;
  }

  function getPodSeriesVal(serId, pt, mode) {
    if (!pt) return null;
    var raw = null;
    if (mode === "price") raw = pt.pred_abshodeh_toman;
    else if (mode === "delta") raw = pt.pred_change_toman;
    else raw = pt.diff_vs_meta_toman;
    if (raw === null || raw === undefined) return null;
    var num = Number(raw);
    return isFinite(num) ? num : null;
  }

  function buildPodTimeline(seriesList) {
    if (!seriesList || !seriesList.length) return [];
    var byKey = {};
    var keys = [];
    for (var s = 0; s < seriesList.length; s++) {
      var ser = seriesList[s];
      for (var i = 0; i < ser.pts.length; i++) {
        var pt = ser.pts[i];
        var tEp = Number(pt.target_epoch);
        var oEp = Number(pt.origin_epoch);
        if (!isFinite(tEp)) continue;
        var slotKey = String(tEp) + "|" + String(oEp);
        var slot = byKey[slotKey];
        if (!slot) {
          slot = {
            target_epoch: tEp,
            origin_epoch: oEp,
            target_time: pt.target_time || "",
            target_date_jalali: pt.target_date_jalali || "",
            target_jalali: pt.target_jalali || "",
            origin_jalali: pt.origin_jalali || "",
            crosses_overnight: Boolean(pt.crosses_overnight),
            status: pt.status || "pending",
            origin_abshodeh_toman: Number(pt.origin_abshodeh_toman),
            actual_abshodeh_toman: null,
            meta_abshodeh_toman: null,
            actual_delta_toman: null,
            actual_vs_meta_toman: null,
            byPod: {},
            metaPt: null
          };
          byKey[slotKey] = slot;
          keys.push(slotKey);
        }
        slot.byPod[ser.id] = pt;
        if (ser.id === "pod_v2_meta") {
          slot.metaPt = pt;
          if (isFinite(Number(pt.pred_abshodeh_toman))) slot.meta_abshodeh_toman = Number(pt.pred_abshodeh_toman);
        }
        if (pt.status === "matured") slot.status = "matured";
        else if (pt.status === "closed" && slot.status !== "matured") slot.status = "closed";
        if (pt.actual_abshodeh_toman !== null && pt.actual_abshodeh_toman !== undefined && isFinite(Number(pt.actual_abshodeh_toman))) {
          slot.actual_abshodeh_toman = Number(pt.actual_abshodeh_toman);
        }
      }
    }
    var slots = keys.map(function (k) { return byKey[k]; });
    slots.sort(function (a, b) {
      return (a.target_epoch !== b.target_epoch) ? (a.target_epoch - b.target_epoch) : (a.origin_epoch - b.origin_epoch);
    });
    for (var u = 0; u < slots.length; u++) {
      var sl = slots[u];
      if (sl.actual_abshodeh_toman !== null) {
        if (isFinite(sl.origin_abshodeh_toman)) sl.actual_delta_toman = sl.actual_abshodeh_toman - sl.origin_abshodeh_toman;
        if (sl.meta_abshodeh_toman !== null && isFinite(sl.meta_abshodeh_toman)) sl.actual_vs_meta_toman = sl.actual_abshodeh_toman - sl.meta_abshodeh_toman;
      }
    }
    return slots;
  }

  function renderPodSummaryBadges(hBlock) {
    var host = document.getElementById("bs-pod-summary-badges");
    if (!host) return;
    if (!hBlock || !hBlock.scoreboard) {
      host.innerHTML = "<span class='bs-badge'>داده پادها هنوز ثبت نشده است</span>";
      return;
    }
    var sb = hBlock.scoreboard;
    var badges = [];
    var liveBadge = buildLivePriceBadgeHtml();
    if (liveBadge) badges.push(liveBadge);
    if (sb.latest_conflict_fa) badges.push("<span class='bs-badge bs-badge-iso'>وضعیت تعارض: " + esc(sb.latest_conflict_fa) + "</span>");
    badges.push("<span class='bs-badge'>تیک‌های ثبت‌شده (" + esc(podState.horizon) + "): " + toFa(sb.total_ticks || 0) + " (" + toFa(sb.matured_count || 0) + " تسویه)</span>");
    if (sb.meta_mae_toman !== null && sb.meta_mae_toman !== undefined) {
      var skTxt = (sb.meta_skill_pct !== null && sb.meta_skill_pct !== undefined) ? (" · مهارت " + fmtBps(sb.meta_skill_pct, true) + "٪") : "";
      badges.push("<span class='bs-badge'>MAE متا V2: " + fmtToman(sb.meta_mae_toman, false) + " ت" + skTxt + "</span>");
    }
    if (sb.mean_brier !== null && sb.mean_brier !== undefined) {
      badges.push("<span class='bs-badge'>بریر سناریو: " + toFa(Number(sb.mean_brier).toFixed(3)) + "</span>");
    }
    if (sb.latest_tick_jalali) badges.push("<span class='bs-badge'>آخرین تیک پادها: " + toFa(sb.latest_tick_jalali) + "</span>");
    host.innerHTML = badges.join("");
  }

  function renderPodLegend(seriesList) {
    var host = document.getElementById("bs-pod-chart-legend");
    if (!host) return;
    var list = seriesList || [];
    var visCnt = 0;
    for (var i = 0; i < list.length; i++) {
      if (!isPodFaded(list[i].id)) visCnt += 1;
    }
    if (podState.mode === "price") {
      host.innerHTML = ""
        + "<span><i class='bs-dot bs-dot-act'></i>قیمت واقعی آبشده (کلوز کندل ۵د + لحظه‌ای)</span>"
        + "<span><i class='bs-dot bs-dot-band'></i>باند P10..P90 متا V2 (آینده)</span>"
        + "<span><i class='bs-dot bs-dot-joint'></i>پادهای فعال: " + toFa(visCnt) + " از " + toFa(list.length) + "</span>";
    } else if (podState.mode === "delta") {
      host.innerHTML = ""
        + "<span><i class='bs-dot bs-dot-actual-bar'></i>تغییر واقعی بازار (ستون)</span>"
        + "<span><i class='bs-dot bs-dot-joint'></i>پادهای فعال: " + toFa(visCnt) + " از " + toFa(list.length) + "</span>";
    } else {
      host.innerHTML = ""
        + "<span><i class='bs-dot bs-dot-actual-bar'></i>اختلاف قیمت واقعی با متا V2 (ستون)</span>"
        + "<span><i class='bs-dot bs-dot-joint'></i>خط صفر = متا-روتر V2 · پادهای فعال: " + toFa(visCnt) + " از " + toFa(list.length) + "</span>";
    }
  }

  function renderPodPills(seriesList) {
    var host = document.getElementById("bs-pod-model-pills");
    if (!host) return;
    var list = seriesList || [];
    var actualTitle = podState.mode === "spread_vs_meta"
      ? "انحراف واقعی از متا (مبنا)"
      : (podState.mode === "delta" ? "تغییر واقعی بازار (مبنا)" : "قیمت واقعی آبشده (مبنا)");
    var parts = [
      "<span class='bs-model-pill-actual'><i class='bs-pill-dot' style='background:#22d3ee'></i>" + esc(actualTitle) + "</span>"
    ];
    for (var i = 0; i < list.length; i++) {
      var ser = list[i];
      var faded = isPodFaded(ser.id);
      var isPrimary = ser.id === "pod_v2_meta";
      var sum = ser.summary;
      var statTxt = "";
      if (sum) {
        if (podState.mode === "spread_vs_meta" && sum.latest_diff_vs_meta_toman !== null && sum.latest_diff_vs_meta_toman !== undefined) {
          statTxt = fmtToman(sum.latest_diff_vs_meta_toman, true) + " ت";
        } else if (sum.price_mae_toman !== null && sum.price_mae_toman !== undefined) {
          statTxt = "MAE " + fmtToman(sum.price_mae_toman, false) + " ت";
        } else if (sum.latest_pred_bps !== null && sum.latest_pred_bps !== undefined) {
          statTxt = fmtBps(sum.latest_pred_bps, true) + " bps";
        }
      }
      var cls = "bs-model-pill" + (isPrimary ? " is-primary" : "") + (faded ? " is-faded" : "");
      parts.push(
        "<button type='button' class='" + cls + "' data-bs-toggle-pod='" + esc(ser.id) + "' aria-pressed='" + (faded ? "false" : "true") + "' title='کلیک برای محو یا نمایش روی نمودار پادها'>"
        + "<i class='bs-pill-dot' style='background:" + esc(ser.meta.color) + "'></i>"
        + "<span>" + esc(ser.meta.label) + "</span>"
        + (isPrimary ? "<span class='bs-pill-primary-tag'>نهایی</span>" : "")
        + (statTxt ? ("<span class='bs-pill-stat'>" + esc(statTxt) + "</span>") : "")
        + "</button>"
      );
    }
    host.innerHTML = parts.join("");

    var fBtns = document.getElementById("bs-pod-fade-mode-btns");
    if (fBtns) {
      fBtns.querySelectorAll("[data-bs-pod-fade]").forEach(function (b) {
        b.classList.toggle("is-active", b.getAttribute("data-bs-pod-fade") === podState.fadeMode);
      });
    }
    var pBtns = document.getElementById("bs-pod-preset-btns");
    if (pBtns) {
      var visSet = {};
      var visCount = 0;
      for (var k = 0; k < list.length; k++) {
        if (!isPodFaded(list[k].id)) { visSet[list[k].id] = true; visCount += 1; }
      }
      var matchSpec = list.length > 0;
      var matchAbNews = list.length > 0;
      var matchPaths = list.length > 0;
      for (var m = 0; m < list.length; m++) {
        var pid = list[m].id;
        if (Boolean(POD_SPECIALIST_IDS[pid]) !== Boolean(visSet[pid])) matchSpec = false;
        if (Boolean(POD_AB_NEWS_IDS[pid]) !== Boolean(visSet[pid])) matchAbNews = false;
        if (Boolean(POD_PATH_IDS[pid]) !== Boolean(visSet[pid])) matchPaths = false;
      }
      var activePreset = "";
      if (list.length && visCount === list.length) activePreset = "all";
      else if (visCount === 1 && visSet.pod_v2_meta) activePreset = "only_meta";
      else if (matchAbNews) activePreset = "ab_news";
      else if (matchSpec) activePreset = "specialists";
      else if (matchPaths) activePreset = "paths";
      pBtns.querySelectorAll("[data-bs-pod-preset]").forEach(function (b) {
        b.classList.toggle("is-active", b.getAttribute("data-bs-pod-preset") === activePreset);
      });
    }
  }

  function syncPodControlButtons() {
    var hBtns = document.getElementById("bs-pod-horizon-btns");
    if (hBtns) {
      hBtns.querySelectorAll("[data-bs-pod-horizon]").forEach(function (b) {
        b.classList.toggle("is-active", b.getAttribute("data-bs-pod-horizon") === podState.horizon);
      });
    }
    var mBtns = document.getElementById("bs-pod-mode-btns");
    if (mBtns) {
      mBtns.querySelectorAll("[data-bs-pod-mode]").forEach(function (b) {
        b.classList.toggle("is-active", b.getAttribute("data-bs-pod-mode") === podState.mode);
      });
    }
  }

  function renderPodHud(idx) {
    var hud = document.getElementById("bs-pod-hud");
    if (!hud) return;
    if (!podState.coords.length) {
      hud.innerHTML = "<span class='bs-hud-chip'>با ثبت نقاط سرویس پادها (هر ۱۵ دقیقه)، مقایسه پادهای تخصصی و متا-روتر V2 اینجا نمایش داده می‌شود.</span>";
      return;
    }
    var isHover = idx >= 0 && idx < podState.coords.length;
    var item = podState.coords[isHover ? idx : (podState.coords.length - 1)];
    var sl = item.slot;
    var mode = podState.mode;
    var list = podState.seriesList || [];
    var prefixTxt = isHover ? "نقطه انتخابی" : (sl.status === "pending" ? "آخرین تیک پیشِ رو" : "آخرین تیک پادها");
    var mPt = sl.metaPt;
    var cTag = (mPt && mPt.conflict_fa) ? (" · " + mPt.conflict_fa + (mPt.prob_main ? (" (" + fmtPct(mPt.prob_main) + ")") : "")) : "";
    var chips = [
      "<span class='bs-hud-badge'>" + prefixTxt + " · " + toFa(sl.target_jalali || "") + (sl.crosses_overnight ? " (شبانه)" : "") + esc(cTag) + "</span>"
    ];
    var actVal = (mode === "price") ? sl.actual_abshodeh_toman : ((mode === "delta") ? sl.actual_delta_toman : sl.actual_vs_meta_toman);
    appendHudActualOrLiveChips(chips, sl, mode, actVal, getDocNowEpoch(), isHover);
    var shown = 0;
    for (var i = 0; i < list.length; i++) {
      var ser = list[i];
      if (isPodFaded(ser.id)) continue;
      var pt = sl.byPod[ser.id];
      var val = getPodSeriesVal(ser.id, pt, mode);
      if (val === null) continue;
      shown += 1;
      var bpsTxt = (pt && pt.pred_bps !== null && pt.pred_bps !== undefined) ? (" (" + fmtBps(pt.pred_bps, true) + " bps)") : "";
      chips.push(
        "<span class='bs-hud-chip'><i class='bs-pill-dot' style='background:" + esc(ser.meta.color) + "'></i> "
        + esc(ser.meta.label) + ": <strong>" + fmtToman(val, mode !== "price") + " ت</strong>"
        + "<small style='color:#94a3b8'>" + bpsTxt + "</small></span>"
      );
    }
    if (!shown) chips.push("<span class='bs-hud-chip'>همه پادها محو هستند — یکی از قرص‌های بالا را کلیک کنید.</span>");
    hud.innerHTML = chips.join("");
  }

  function drawPodChart() {
    var canvas = document.getElementById("bs-pod-timeline-canvas");
    var wrap = document.getElementById("bs-pod-canvas-wrap");
    var emptyEl = document.getElementById("bs-pod-empty");
    var noteEl = document.getElementById("bs-pod-chart-note");
    if (!canvas || !wrap) return;

    var hBlock = getPodHorizonBlock();
    var seriesList = getAvailablePodSeries(hBlock);
    podState.seriesList = seriesList;
    syncPodControlButtons();
    renderPodSummaryBadges(hBlock);
    renderPodPills(seriesList);
    renderPodLegend(seriesList);

    var rect = wrap.getBoundingClientRect();
    var width = Math.max(320, Math.floor(rect.width || 800));
    var height = Math.max(260, Math.floor(rect.height || 380));
    var dpr = window.devicePixelRatio || 1;
    canvas.width = Math.floor(width * dpr);
    canvas.height = Math.floor(height * dpr);
    var ctx = canvas.getContext("2d");
    if (!ctx) return;
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    ctx.clearRect(0, 0, width, height);

    var slots = buildPodTimeline(seriesList);
    if (!slots.length) {
      podState.coords = [];
      if (emptyEl) {
        emptyEl.textContent = "هنوز داده‌ای در آرشیو پادها برای این افق ثبت نشده است (تیک بعدی سرویس هر ۱۵ دقیقه ثبت می‌شود).";
        emptyEl.hidden = false;
      }
      renderPodHud(-1);
      return;
    }
    if (emptyEl) emptyEl.hidden = true;

    var mode = podState.mode;
    if (noteEl) {
      var visCount = 0;
      for (var vc = 0; vc < seriesList.length; vc++) {
        if (!isPodFaded(seriesList[vc].id)) visCount += 1;
      }
      if (mode === "spread_vs_meta") {
        noteEl.textContent = "اختلاف هر پاد با خروجی نهایی متا-روتر V2 (تومان) · بزرگ‌نماییِ مستقیم واگرایی و هم‌گرایی " + toFa(visCount) + " پاد فعال.";
      } else if (mode === "delta") {
        noteEl.textContent = "تغییر مورد انتظار هر پاد از لحظه ثبت تیک (حول صفر) در برابر تغییر واقعی بازار.";
      } else {
        noteEl.textContent = "مقایسه هم‌زمان قیمت هدف " + toFa(visCount) + " پاد فعال و متا-روتر V2 با قیمت واقعی آبشده (فیروزه‌ای).";
      }
    }

    var pad = { left: 16, right: 104, top: 24, bottom: 38 };
    var plotW = Math.max(80, width - pad.left - pad.right);
    var plotH = Math.max(80, height - pad.top - pad.bottom);

    var lastMaturedSlotIdx = -1;
    for (var lm = slots.length - 1; lm >= 0; lm--) {
      if (slots[lm].status === "matured") {
        lastMaturedSlotIdx = lm;
        break;
      }
    }

    var nowEp = getDocNowEpoch();
    var liveObj = state.doc && state.doc.live_abshodeh;
    var liveEp = (liveObj && isFinite(Number(liveObj.epoch))) ? Number(liveObj.epoch) : nowEp;
    var tapePts = (mode === "price")
      ? getActualTapeInRange(Math.min(Number(slots[0].target_epoch), liveEp - 7200), Math.max(liveEp, nowEp))
      : [];

    var yVals = (mode === "price") ? [] : [0];
    for (var yi = 0; yi < slots.length; yi++) {
      var slY = slots[yi];
      if (mode === "price" && slY.actual_abshodeh_toman !== null) yVals.push(slY.actual_abshodeh_toman);
      if (mode === "delta" && slY.actual_delta_toman !== null) yVals.push(slY.actual_delta_toman);
      for (var si = 0; si < seriesList.length; si++) {
        var sItem = seriesList[si];
        if (isPodFaded(sItem.id)) continue;
        var vS = getPodSeriesVal(sItem.id, slY.byPod[sItem.id], mode);
        if (vS !== null) yVals.push(vS);
      }
      if (mode === "price" && yi > lastMaturedSlotIdx && !isPodFaded("pod_v2_meta") && slY.metaPt && slY.metaPt.status === "pending" && slY.metaPt.p10_toman && slY.metaPt.p90_toman) {
        yVals.push(Number(slY.metaPt.p10_toman));
        yVals.push(Number(slY.metaPt.p90_toman));
      }
    }
    for (var tiTape = 0; tiTape < tapePts.length; tiTape++) {
      yVals.push(tapePts[tiTape].price_toman);
    }
    if (!yVals.length) yVals.push(0);

    var minY = Math.min.apply(null, yVals);
    var maxY = Math.max.apply(null, yVals);
    var minSpan = (mode === "spread_vs_meta") ? 20000 : ((mode === "delta") ? 60000 : 140000);
    var spanY = Math.max(minSpan, maxY - minY);
    var padFrac = (mode === "price") ? 0.14 : 0.18;
    minY -= spanY * padFrac;
    maxY += spanY * padFrac;

    var scaleItems = buildScaleItemsWithTape(slots, tapePts);
    var ts = makeCompressedTimeScale(scaleItems, pad.left, plotW);
    function xOf(t) { return ts.xOf(t); }
    function yOf(v) { return pad.top + (1 - (v - minY) / (maxY - minY)) * plotH; }

    drawChartAxes(ctx, pad, plotW, plotH, minY, maxY, xOf, scaleItems, function (val) {
      return fmtToman(val, mode !== "price") + " ت";
    }, ts);

    if (mode !== "price" && minY <= 0 && maxY >= 0) {
      var yZero = yOf(0);
      ctx.save();
      ctx.setLineDash([4, 4]);
      ctx.strokeStyle = "rgba(226, 232, 240, 0.45)";
      ctx.lineWidth = 1.2;
      ctx.beginPath();
      ctx.moveTo(pad.left, yZero);
      ctx.lineTo(pad.left + plotW, yZero);
      ctx.stroke();
      ctx.restore();
    }

    var coords = [];
    for (var ci = 0; ci < slots.length; ci++) {
      coords.push({
        x: xOf(slots[ci].target_epoch),
        slot: slots[ci],
        pt: { target_epoch: slots[ci].target_epoch, status: slots[ci].status }
      });
    }
    podState.coords = coords;

    if (mode === "delta" || mode === "spread_vs_meta") {
      var yZeroB = yOf(0);
      var barW = Math.max(3, Math.min(9, Math.floor(plotW / Math.max(12, coords.length * 1.8))));
      for (var bi = 0; bi < coords.length; bi++) {
        var bVal = (mode === "delta") ? coords[bi].slot.actual_delta_toman : coords[bi].slot.actual_vs_meta_toman;
        if (bVal === null || bVal === undefined || !isFinite(bVal)) continue;
        var clamped = Math.max(minY, Math.min(maxY, bVal));
        var yActB = yOf(clamped);
        ctx.fillStyle = bVal >= 0 ? "rgba(6, 182, 212, 0.24)" : "rgba(244, 63, 94, 0.24)";
        ctx.fillRect(coords[bi].x - barW * 0.5, Math.min(yZeroB, yActB), barW, Math.max(2, Math.abs(yActB - yZeroB)));
        if (clamped !== bVal) {
          ctx.fillStyle = bVal >= 0 ? "#22d3ee" : "#fb7185";
          ctx.fillRect(coords[bi].x - barW * 0.5, bVal >= 0 ? pad.top : (pad.top + plotH - 2), barW, 2);
        }
      }
    }

    if (mode === "price" && !isPodFaded("pod_v2_meta")) {
      var bandGroups = [];
      var grpBuf = [];
      for (var bp = 0; bp < coords.length; bp++) {
        var mPtB = coords[bp].slot.metaPt;
        var hasBand = Boolean(bp > lastMaturedSlotIdx && mPtB && mPtB.status === "pending" && mPtB.p10_toman && mPtB.p90_toman);
        if (!hasBand) {
          if (grpBuf.length) { bandGroups.push(grpBuf); grpBuf = []; }
          continue;
        }
        if (grpBuf.length && isSlotGapBefore(coords, bp, function (c) { return c.slot.target_epoch; })) { bandGroups.push(grpBuf); grpBuf = []; }
        grpBuf.push({ x: coords[bp].x, lo: Number(mPtB.p10_toman), hi: Number(mPtB.p90_toman) });
      }
      if (grpBuf.length) bandGroups.push(grpBuf);
      if (bandGroups.length) {
        ctx.save();
        ctx.fillStyle = "rgba(16, 185, 129, 0.13)";
        var yClampB = function (v) { return Math.max(pad.top, Math.min(pad.top + plotH, yOf(v))); };
        for (var bgi = 0; bgi < bandGroups.length; bgi++) {
          var bg = bandGroups[bgi];
          ctx.beginPath();
          for (var g1 = 0; g1 < bg.length; g1++) {
            if (g1 === 0) ctx.moveTo(bg[g1].x - (bg.length === 1 ? 10 : 0), yClampB(bg[g1].hi));
            else ctx.lineTo(bg[g1].x, yClampB(bg[g1].hi));
          }
          if (bg.length === 1) {
            ctx.lineTo(bg[0].x + 10, yClampB(bg[0].hi));
            ctx.lineTo(bg[0].x + 10, yClampB(bg[0].lo));
            ctx.lineTo(bg[0].x - 10, yClampB(bg[0].lo));
          } else {
            for (var g2 = bg.length - 1; g2 >= 0; g2--) ctx.lineTo(bg[g2].x, yClampB(bg[g2].lo));
          }
          ctx.closePath();
          ctx.fill();
        }
        ctx.restore();
      }
    }

    var ghostPasses = [];
    var regularPasses = [];
    var primaryPasses = [];
    for (var pi = 0; pi < seriesList.length; pi++) {
      var ps = seriesList[pi];
      if (isPodFaded(ps.id)) {
        if (podState.fadeMode === "ghost") ghostPasses.push(ps);
      } else if (ps.id === "pod_v2_meta") {
        primaryPasses.push(ps);
      } else {
        regularPasses.push(ps);
      }
    }
    var orderedPasses = ghostPasses.concat(regularPasses, primaryPasses);
    for (var op = 0; op < orderedPasses.length; op++) {
      var ser = orderedPasses[op];
      var isGhost = isPodFaded(ser.id);
      ctx.save();
      ctx.globalAlpha = isGhost ? 0.15 : (ser.id === "pod_v2_meta" ? 1.0 : 0.90);
      ctx.strokeStyle = ser.meta.color;
      ctx.lineWidth = isGhost ? 1.2 : ser.meta.width;
      if (ser.meta.dash && ser.meta.dash.length) ctx.setLineDash(ser.meta.dash);
      ctx.beginPath();
      var started = false;
      for (var ii = 0; ii < coords.length; ii++) {
        var val = getPodSeriesVal(ser.id, coords[ii].slot.byPod[ser.id], mode);
        if (val === null) { started = false; continue; }
        var yy = yOf(val);
        if (!started || isSlotGapBefore(coords, ii, function (c) { return c.slot.target_epoch; })) { ctx.moveTo(coords[ii].x, yy); started = true; }
        else ctx.lineTo(coords[ii].x, yy);
      }
      ctx.stroke();
      if (!isGhost) {
        var rBase = ser.id === "pod_v2_meta" ? 3.6 : 2.5;
        ctx.setLineDash([]);
        for (var di = 0; di < coords.length; di++) {
          var dVal = getPodSeriesVal(ser.id, coords[di].slot.byPod[ser.id], mode);
          if (dVal === null) continue;
          ctx.fillStyle = ser.meta.color;
          ctx.beginPath();
          ctx.arc(coords[di].x, yOf(dVal), di === podState.hoverIdx ? (rBase + 2.2) : rBase, 0, Math.PI * 2);
          ctx.fill();
        }
      }
      ctx.restore();
    }

    var tagSer = primaryPasses.length ? primaryPasses[0] : (regularPasses.length ? regularPasses[regularPasses.length - 1] : null);
    var tagY = null;
    var tagTxt = "";
    var tagClr = "#10b981";
    if (tagSer) {
      for (var ti = coords.length - 1; ti >= 0; ti--) {
        var tv = getPodSeriesVal(tagSer.id, coords[ti].slot.byPod[tagSer.id], mode);
        if (tv !== null) {
          tagY = yOf(tv);
          tagTxt = fmtToman(tv, mode !== "price") + " ت";
          tagClr = tagSer.meta.color;
          break;
        }
      }
    }
    var taggedCoords = coords.map(function (c) {
      var vt = tagSer ? getPodSeriesVal(tagSer.id, c.slot.byPod[tagSer.id], mode) : null;
      return { x: c.x, pt: c.pt, yTag: vt !== null ? yOf(vt) : tagY };
    });
    var drawnForecastTagY = drawFutureZoneAndTag(ctx, pad, plotW, plotH, taggedCoords, "yTag", tagTxt, tagClr, nowEp, xOf);
    if (mode === "price") {
      if (tapePts.length) {
        drawActualTapeOverlay(ctx, pad, plotW, plotH, tapePts, xOf, yOf, Number(coords[coords.length - 1].slot.target_epoch), drawnForecastTagY);
      } else {
        drawFallbackSlotActualLine(ctx, coords, yOf, podState.hoverIdx);
      }
    }

    if (podState.hoverIdx >= 0 && podState.hoverIdx < coords.length) {
      var pch = coords[podState.hoverIdx];
      ctx.save();
      ctx.strokeStyle = "rgba(248, 250, 252, 0.35)";
      ctx.setLineDash([3, 3]);
      ctx.lineWidth = 1;
      ctx.beginPath();
      ctx.moveTo(pch.x, pad.top);
      ctx.lineTo(pch.x, pad.top + plotH);
      ctx.stroke();
      ctx.restore();
    }
    renderPodHud(podState.hoverIdx);
  }

  function renderPodChartPanel() {
    podState.hoverIdx = -1;
    drawPodChart();
  }

  function podV3SeriesMetaFor(code) {
    if (POD_V3_SERIES_META[code]) return POD_V3_SERIES_META[code];
    return { color: "#e2e8f0", dash: [3, 3], width: 1.7, label: code };
  }

  function isPodV3Faded(code) {
    return Boolean(podV3State.faded && podV3State.faded[code]);
  }

  function getPodV3HorizonBlock() {
    var pv3 = state.doc && state.doc.pod_v3_models;
    if (!pv3 || !pv3.available || !pv3.horizons) return null;
    if (pv3.horizons[podV3State.horizon]) return pv3.horizons[podV3State.horizon];
    var keys = Object.keys(pv3.horizons);
    if (keys.length) {
      podV3State.horizon = keys[0];
      return pv3.horizons[keys[0]];
    }
    return null;
  }

  function getAvailablePodV3Series(hBlock) {
    if (!hBlock || !hBlock.series) return [];
    var serMap = hBlock.series;
    var sumMap = hBlock.summary || {};
    var out = [];
    var seen = {};
    for (var i = 0; i < POD_V3_SERIES_ORDER.length; i++) {
      var sid = POD_V3_SERIES_ORDER[i];
      if (Array.isArray(serMap[sid]) && serMap[sid].length) {
        seen[sid] = true;
        out.push({ id: sid, meta: podV3SeriesMetaFor(sid), pts: serMap[sid], summary: sumMap[sid] || null });
      }
    }
    var extras = Object.keys(serMap);
    for (var j = 0; j < extras.length; j++) {
      var ek = extras[j];
      if (!seen[ek] && Array.isArray(serMap[ek]) && serMap[ek].length) {
        out.push({ id: ek, meta: podV3SeriesMetaFor(ek), pts: serMap[ek], summary: sumMap[ek] || null });
      }
    }
    return out;
  }

  function getPodV3SeriesVal(pt, mode) {
    if (!pt) return null;
    var raw = null;
    if (mode === "price") raw = pt.pred_abshodeh_toman;
    else if (mode === "delta") raw = pt.pred_change_toman;
    else raw = pt.diff_vs_v3_toman;
    if (raw === null || raw === undefined) return null;
    var num = Number(raw);
    return isFinite(num) ? num : null;
  }

  function buildPodV3Timeline(seriesList) {
    if (!seriesList || !seriesList.length) return [];
    var byKey = {};
    var keys = [];
    for (var s = 0; s < seriesList.length; s++) {
      var ser = seriesList[s];
      for (var i = 0; i < ser.pts.length; i++) {
        var pt = ser.pts[i];
        var tEp = Number(pt.target_epoch);
        var oEp = Number(pt.origin_epoch);
        if (!isFinite(tEp)) continue;
        var slotKey = String(tEp) + "|" + String(oEp);
        var slot = byKey[slotKey];
        if (!slot) {
          slot = {
            target_epoch: tEp,
            origin_epoch: oEp,
            target_time: pt.target_time || "",
            target_date_jalali: pt.target_date_jalali || "",
            target_jalali: pt.target_jalali || "",
            origin_jalali: pt.origin_jalali || "",
            crosses_overnight: Boolean(pt.crosses_overnight),
            status: pt.status || "pending",
            origin_abshodeh_toman: Number(pt.origin_abshodeh_toman),
            actual_abshodeh_toman: null,
            v3_abshodeh_toman: null,
            actual_delta_toman: null,
            actual_vs_v3_toman: null,
            byBranch: {},
            v3Pt: null
          };
          byKey[slotKey] = slot;
          keys.push(slotKey);
        }
        slot.byBranch[ser.id] = pt;
        if (ser.id === "quant_core_4a") {
          slot.v3Pt = pt;
          if (isFinite(Number(pt.pred_abshodeh_toman))) slot.v3_abshodeh_toman = Number(pt.pred_abshodeh_toman);
        }
        if (pt.status === "matured") slot.status = "matured";
        else if (pt.status === "closed" && slot.status !== "matured") slot.status = "closed";
        if (pt.actual_abshodeh_toman !== null && pt.actual_abshodeh_toman !== undefined && isFinite(Number(pt.actual_abshodeh_toman))) {
          slot.actual_abshodeh_toman = Number(pt.actual_abshodeh_toman);
        }
      }
    }
    var slots = keys.map(function (k) { return byKey[k]; });
    slots.sort(function (a, b) {
      return (a.target_epoch !== b.target_epoch) ? (a.target_epoch - b.target_epoch) : (a.origin_epoch - b.origin_epoch);
    });
    for (var u = 0; u < slots.length; u++) {
      var sl = slots[u];
      if (sl.actual_abshodeh_toman !== null) {
        if (isFinite(sl.origin_abshodeh_toman)) sl.actual_delta_toman = sl.actual_abshodeh_toman - sl.origin_abshodeh_toman;
        if (sl.v3_abshodeh_toman !== null && isFinite(sl.v3_abshodeh_toman)) sl.actual_vs_v3_toman = sl.actual_abshodeh_toman - sl.v3_abshodeh_toman;
      }
    }
    return slots;
  }

  function renderPodV3SummaryBadges(hBlock) {
    var host = document.getElementById("bs-pod-v3-summary-badges");
    if (!host) return;
    if (!hBlock || !hBlock.scoreboard) {
      host.innerHTML = "<span class='bs-badge'>داده V3.1 هنوز ثبت نشده است</span>";
      return;
    }
    var sb = hBlock.scoreboard;
    var badges = [];
    var liveV3Badge = buildLivePriceBadgeHtml();
    if (liveV3Badge) badges.push(liveV3Badge);
    if (sb.latest_decision_fa) {
      var decCls = sb.latest_decision_state === "CALL_UP" ? "bs-badge-up"
        : (sb.latest_decision_state === "CALL_DOWN" ? "bs-badge-down" : "bs-badge-iso");
      var dTxt = "تصمیم V3.1 (" + esc(podV3State.horizon) + "): " + esc(sb.latest_decision_fa);
      if (sb.latest_abstain_reason) dTxt += " · " + esc(sb.latest_abstain_reason);
      badges.push("<span class='bs-badge " + decCls + "'>" + dTxt + "</span>");
    }
    badges.push("<span class='bs-badge'>تیک‌های V3.1: " + toFa(sb.total_ticks || 0) + " (" + toFa(sb.matured_count || 0) + " تسویه / " + toFa(sb.pending_count || 0) + " پیشِ رو)</span>");
    if (sb.v3_mae_toman !== null && sb.v3_mae_toman !== undefined) {
      var skTxt = (sb.v3_skill_pct !== null && sb.v3_skill_pct !== undefined) ? (" · مهارت " + fmtBps(sb.v3_skill_pct, true) + "٪") : "";
      var bpsTxt = (sb.v3_mae_bps !== null && sb.v3_mae_bps !== undefined) ? (" (" + toFa(Number(sb.v3_mae_bps).toFixed(1)) + " bps)") : "";
      badges.push("<span class='bs-badge'>MAE V3.1: " + fmtToman(sb.v3_mae_toman, false) + " ت" + bpsTxt + skTxt + "</span>");
    }
    if (sb.v3_winkler_80_bps !== null && sb.v3_winkler_80_bps !== undefined) {
      var covTxt = (sb.v3_coverage_80 !== null && sb.v3_coverage_80 !== undefined) ? (" · پوشش " + fmtPct(sb.v3_coverage_80)) : "";
      badges.push("<span class='bs-badge'>Winkler ۸۰٪: " + toFa(Number(sb.v3_winkler_80_bps).toFixed(1)) + covTxt + "</span>");
    }
    if (sb.v3_mean_brier !== null && sb.v3_mean_brier !== undefined) {
      badges.push("<span class='bs-badge'>Brier: " + toFa(Number(sb.v3_mean_brier).toFixed(3)) + "</span>");
    }
    if (sb.latest_tick_jalali) badges.push("<span class='bs-badge'>آخرین تیک V3.1: " + toFa(sb.latest_tick_jalali) + "</span>");
    host.innerHTML = badges.join("");
  }

  function renderPodV3Legend(seriesList) {
    var host = document.getElementById("bs-pod-v3-chart-legend");
    if (!host) return;
    var list = seriesList || [];
    var visCnt = 0;
    for (var i = 0; i < list.length; i++) {
      if (!isPodV3Faded(list[i].id)) visCnt += 1;
    }
    if (podV3State.mode === "price") {
      host.innerHTML = ""
        + "<span><i class='bs-dot bs-dot-act'></i>قیمت واقعی آبشده (کلوز کندل ۵د + لحظه‌ای)</span>"
        + "<span><i class='bs-dot bs-dot-v3-band'></i>باند P10..P90 هسته V3.1</span>"
        + "<span><i class='bs-dot bs-dot-v3'></i>شاخه‌های فعال: " + toFa(visCnt) + " از " + toFa(list.length) + "</span>";
    } else if (podV3State.mode === "delta") {
      host.innerHTML = ""
        + "<span><i class='bs-dot bs-dot-actual-bar'></i>تغییر واقعی بازار (ستون)</span>"
        + "<span><i class='bs-dot bs-dot-v3'></i>شاخه‌های فعال: " + toFa(visCnt) + " از " + toFa(list.length) + "</span>";
    } else {
      host.innerHTML = ""
        + "<span><i class='bs-dot bs-dot-actual-bar'></i>اختلاف واقعی با هسته V3.1 (ستون)</span>"
        + "<span><i class='bs-dot bs-dot-v3'></i>خط صفر = هسته V3.1 (۴A) · شاخه‌های فعال: " + toFa(visCnt) + " از " + toFa(list.length) + "</span>";
    }
  }

  function renderPodV3Pills(seriesList) {
    var host = document.getElementById("bs-pod-v3-model-pills");
    if (!host) return;
    var list = seriesList || [];
    var actualTitle = podV3State.mode === "spread_vs_v3"
      ? "انحراف واقعی از V3.1 (مبنا)"
      : (podV3State.mode === "delta" ? "تغییر واقعی بازار (مبنا)" : "قیمت واقعی آبشده (مبنا)");
    var parts = [
      "<span class='bs-model-pill-actual'><i class='bs-pill-dot' style='background:#22d3ee'></i>" + esc(actualTitle) + "</span>"
    ];
    for (var i = 0; i < list.length; i++) {
      var ser = list[i];
      var faded = isPodV3Faded(ser.id);
      var isPrimary = ser.id === "quant_core_4a";
      var sum = ser.summary;
      var statTxt = "";
      if (sum) {
        if (sum.is_factor_component) {
          // Component desks (XAU / Herat / Bubble) are bps factors, not Abshodeh
          // price models: never show a fake Abshodeh Toman MAE for them.
          if (podV3State.mode === "spread_vs_v3" && sum.latest_diff_vs_v3_toman !== null && sum.latest_diff_vs_v3_toman !== undefined) {
            statTxt = fmtToman(sum.latest_diff_vs_v3_toman, true) + " ت";
          } else if (sum.mae_bps !== null && sum.mae_bps !== undefined) {
            statTxt = "MAE بومی " + fmtBps(sum.mae_bps, false) + " bps";
          } else if (sum.latest_pred_bps !== null && sum.latest_pred_bps !== undefined) {
            statTxt = "سهم " + fmtBps(sum.latest_pred_bps, true) + " bps";
          }
        } else if (podV3State.mode === "spread_vs_v3" && sum.latest_diff_vs_v3_toman !== null && sum.latest_diff_vs_v3_toman !== undefined) {
          statTxt = fmtToman(sum.latest_diff_vs_v3_toman, true) + " ت";
        } else if (sum.price_mae_toman !== null && sum.price_mae_toman !== undefined) {
          statTxt = "MAE " + fmtToman(sum.price_mae_toman, false) + " ت";
        } else if (sum.latest_pred_bps !== null && sum.latest_pred_bps !== undefined) {
          statTxt = fmtBps(sum.latest_pred_bps, true) + " bps";
        }
      }
      var cls = "bs-model-pill" + (isPrimary ? " is-primary" : "") + (faded ? " is-faded" : "");
      parts.push(
        "<button type='button' class='" + cls + "' data-bs-toggle-pod-v3='" + esc(ser.id) + "' aria-pressed='" + (faded ? "false" : "true") + "' title='کلیک برای محو یا نمایش روی نمودار V3.1'>"
        + "<i class='bs-pill-dot' style='background:" + esc(ser.meta.color) + "'></i>"
        + "<span>" + esc(ser.meta.label) + "</span>"
        + (isPrimary ? "<span class='bs-pill-primary-tag'>V3.1</span>" : "")
        + (statTxt ? ("<span class='bs-pill-stat'>" + esc(statTxt) + "</span>") : "")
        + "</button>"
      );
    }
    host.innerHTML = parts.join("");

    var fBtns = document.getElementById("bs-pod-v3-fade-mode-btns");
    if (fBtns) {
      fBtns.querySelectorAll("[data-bs-pod-v3-fade]").forEach(function (b) {
        b.classList.toggle("is-active", b.getAttribute("data-bs-pod-v3-fade") === podV3State.fadeMode);
      });
    }
    var pBtns = document.getElementById("bs-pod-v3-preset-btns");
    if (pBtns) {
      var visSet = {};
      var visCount = 0;
      for (var k = 0; k < list.length; k++) {
        if (!isPodV3Faded(list[k].id)) { visSet[list[k].id] = true; visCount += 1; }
      }
      var matchCore = list.length > 0;
      var matchVs = list.length > 0;
      var matchComm = list.length > 0;
      for (var m = 0; m < list.length; m++) {
        var pid = list[m].id;
        if (Boolean(POD_V3_CORE_DESKS_IDS[pid]) !== Boolean(visSet[pid])) matchCore = false;
        if (Boolean(POD_V3_VS_V2_P2_IDS[pid]) !== Boolean(visSet[pid])) matchVs = false;
        if (Boolean(POD_V3_COMMITTEE_IDS[pid]) !== Boolean(visSet[pid])) matchComm = false;
      }
      var activePreset = "";
      if (list.length && visCount === list.length) activePreset = "all";
      else if (visCount === 1 && visSet.quant_core_4a) activePreset = "only_v3";
      else if (matchComm) activePreset = "committee_4b";
      else if (matchVs) activePreset = "vs_v2_p2";
      else if (matchCore) activePreset = "core_desks";
      pBtns.querySelectorAll("[data-bs-pod-v3-preset]").forEach(function (b) {
        b.classList.toggle("is-active", b.getAttribute("data-bs-pod-v3-preset") === activePreset);
      });
    }
  }

  function syncPodV3ControlButtons() {
    var hBtns = document.getElementById("bs-pod-v3-horizon-btns");
    if (hBtns) {
      hBtns.querySelectorAll("[data-bs-pod-v3-horizon]").forEach(function (b) {
        b.classList.toggle("is-active", b.getAttribute("data-bs-pod-v3-horizon") === podV3State.horizon);
      });
    }
    var mBtns = document.getElementById("bs-pod-v3-mode-btns");
    if (mBtns) {
      mBtns.querySelectorAll("[data-bs-pod-v3-mode]").forEach(function (b) {
        b.classList.toggle("is-active", b.getAttribute("data-bs-pod-v3-mode") === podV3State.mode);
      });
    }
  }

  function renderPodV3Hud(idx) {
    var hud = document.getElementById("bs-pod-v3-hud");
    if (!hud) return;
    if (!podV3State.coords.length) {
      hud.innerHTML = "<span class='bs-hud-chip'>با ثبت تیک‌های جدید دفتر ارزیابی V3.1 (هر ۱۵ دقیقه)، مقایسه هسته ۴A، کمیته ۴B و ۳ میز در برابر V2 و P2 اینجا نمایش داده می‌شود.</span>";
      return;
    }
    var isHover = idx >= 0 && idx < podV3State.coords.length;
    var item = podV3State.coords[isHover ? idx : (podV3State.coords.length - 1)];
    var sl = item.slot;
    var mode = podV3State.mode;
    var list = podV3State.seriesList || [];
    var prefixTxt = isHover ? "نقطه انتخابی" : (sl.status === "pending" ? "آخرین تیک پیشِ رو" : "آخرین تیک V3.1");
    var v3Pt = sl.v3Pt;
    var dTag = "";
    if (v3Pt && v3Pt.decision_fa) {
      dTag = " · " + v3Pt.decision_fa;
      if (v3Pt.prob_up !== null && v3Pt.prob_up !== undefined) {
        dTag += " (↑" + fmtPct(v3Pt.prob_up) + " / ↔" + fmtPct(v3Pt.prob_range) + " / ↓" + fmtPct(v3Pt.prob_down) + ")";
      }
    }
    var chips = [
      "<span class='bs-hud-badge'>" + prefixTxt + " · " + toFa(sl.target_jalali || "") + (sl.crosses_overnight ? " (شبانه)" : "") + esc(dTag) + "</span>"
    ];
    var actVal = (mode === "price") ? sl.actual_abshodeh_toman : ((mode === "delta") ? sl.actual_delta_toman : sl.actual_vs_v3_toman);
    appendHudActualOrLiveChips(chips, sl, mode, actVal, getDocNowEpoch(), isHover);
    if (v3Pt && v3Pt.p10_toman && v3Pt.p90_toman && mode === "price") {
      chips.push("<span class='bs-hud-chip'>باند ۸۰٪ V3.1: <strong>" + fmtToman(v3Pt.p10_toman, false) + " تا " + fmtToman(v3Pt.p90_toman, false) + " ت</strong></span>");
    }
    if (v3Pt && (v3Pt.factor_xau_bps !== null || v3Pt.factor_herat_bps !== null || v3Pt.factor_delta_bubble_bps !== null)) {
      chips.push(
        "<span class='bs-hud-chip'>تفکیک عامل: اونس <strong>" + fmtBps(v3Pt.factor_xau_bps, true)
        + "</strong> · هرات <strong>" + fmtBps(v3Pt.factor_herat_bps, true)
        + "</strong> · Δحباب <strong>" + fmtBps(v3Pt.factor_delta_bubble_bps, true) + "</strong> bps</span>"
      );
    }
    var shown = 0;
    for (var i = 0; i < list.length; i++) {
      var ser = list[i];
      if (isPodV3Faded(ser.id)) continue;
      var pt = sl.byBranch[ser.id];
      var val = getPodV3SeriesVal(pt, mode);
      if (val === null) continue;
      shown += 1;
      var bpsTxt = (pt && pt.pred_bps !== null && pt.pred_bps !== undefined) ? (" (" + fmtBps(pt.pred_bps, true) + " bps)") : "";
      chips.push(
        "<span class='bs-hud-chip'><i class='bs-pill-dot' style='background:" + esc(ser.meta.color) + "'></i> "
        + esc(ser.meta.label) + ": <strong>" + fmtToman(val, mode !== "price") + " ت</strong>"
        + "<small style='color:#94a3b8'>" + bpsTxt + "</small></span>"
      );
    }
    if (!shown) chips.push("<span class='bs-hud-chip'>همه شاخه‌ها محو هستند — یکی از قرص‌های بالا را کلیک کنید.</span>");
    hud.innerHTML = chips.join("");
  }

  function drawPodV3Chart() {
    var canvas = document.getElementById("bs-pod-v3-timeline-canvas");
    var wrap = document.getElementById("bs-pod-v3-canvas-wrap");
    var emptyEl = document.getElementById("bs-pod-v3-empty");
    var noteEl = document.getElementById("bs-pod-v3-chart-note");
    if (!canvas || !wrap) return;

    var hBlock = getPodV3HorizonBlock();
    var seriesList = getAvailablePodV3Series(hBlock);
    podV3State.seriesList = seriesList;
    syncPodV3ControlButtons();
    renderPodV3SummaryBadges(hBlock);
    renderPodV3Pills(seriesList);
    renderPodV3Legend(seriesList);

    var rect = wrap.getBoundingClientRect();
    var width = Math.max(320, Math.floor(rect.width || 800));
    var height = Math.max(260, Math.floor(rect.height || 380));
    var dpr = window.devicePixelRatio || 1;
    canvas.width = Math.floor(width * dpr);
    canvas.height = Math.floor(height * dpr);
    var ctx = canvas.getContext("2d");
    if (!ctx) return;
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    ctx.clearRect(0, 0, width, height);

    var slots = buildPodV3Timeline(seriesList);
    if (!slots.length) {
      podV3State.coords = [];
      if (emptyEl) {
        emptyEl.textContent = "هنوز داده‌ای در دفتر ارزیابی V3.1 برای این افق ثبت نشده است (تیک بعدی سرویس هر ۱۵ دقیقه ثبت می‌شود).";
        emptyEl.hidden = false;
      }
      renderPodV3Hud(-1);
      return;
    }
    if (emptyEl) emptyEl.hidden = true;

    var mode = podV3State.mode;
    if (noteEl) {
      var visCount = 0;
      for (var vc = 0; vc < seriesList.length; vc++) {
        if (!isPodV3Faded(seriesList[vc].id)) visCount += 1;
      }
      if (mode === "spread_vs_v3") {
        noteEl.textContent = "اختلاف هر مدل/میز با هسته کوانت V3.1 (تومان) · مقایسه مستقیم V3.1 در برابر V2، P2 و ۳ میز روی تیک‌های یکسان.";
      } else if (mode === "delta") {
        noteEl.textContent = "تغییر مورد انتظار V3.1 و شاخه‌ها از لحظه ثبت تیک (حول صفر) در برابر تغییر واقعی بازار.";
      } else {
        noteEl.textContent = "مسیر قیمتی " + toFa(visCount) + " شاخه فعال V3.1 + باند P10..P90 هسته ۴A در برابر قیمت واقعی آبشده (فیروزه‌ای).";
      }
    }

    var pad = { left: 16, right: 104, top: 24, bottom: 38 };
    var plotW = Math.max(80, width - pad.left - pad.right);
    var plotH = Math.max(80, height - pad.top - pad.bottom);

    var nowEp = getDocNowEpoch();
    var liveObj = state.doc && state.doc.live_abshodeh;
    var liveEp = (liveObj && isFinite(Number(liveObj.epoch))) ? Number(liveObj.epoch) : nowEp;
    var tapePts = (mode === "price")
      ? getActualTapeInRange(Math.min(Number(slots[0].target_epoch), liveEp - 7200), Math.max(liveEp, nowEp))
      : [];

    var yVals = (mode === "price") ? [] : [0];
    for (var yi = 0; yi < slots.length; yi++) {
      var slY = slots[yi];
      if (mode === "price" && slY.actual_abshodeh_toman !== null) yVals.push(slY.actual_abshodeh_toman);
      if (mode === "delta" && slY.actual_delta_toman !== null) yVals.push(slY.actual_delta_toman);
      for (var si = 0; si < seriesList.length; si++) {
        var sItem = seriesList[si];
        if (isPodV3Faded(sItem.id)) continue;
        var vS = getPodV3SeriesVal(slY.byBranch[sItem.id], mode);
        if (vS !== null) yVals.push(vS);
      }
      if (mode === "price" && !isPodV3Faded("quant_core_4a") && slY.v3Pt && slY.v3Pt.p10_toman && slY.v3Pt.p90_toman) {
        yVals.push(Number(slY.v3Pt.p10_toman));
        yVals.push(Number(slY.v3Pt.p90_toman));
      }
    }
    for (var tiTape = 0; tiTape < tapePts.length; tiTape++) {
      yVals.push(tapePts[tiTape].price_toman);
    }
    if (!yVals.length) yVals.push(0);

    var minY = Math.min.apply(null, yVals);
    var maxY = Math.max.apply(null, yVals);
    var minSpan = (mode === "spread_vs_v3") ? 20000 : ((mode === "delta") ? 60000 : 140000);
    var spanY = Math.max(minSpan, maxY - minY);
    var padFrac = (mode === "price") ? 0.14 : 0.18;
    minY -= spanY * padFrac;
    maxY += spanY * padFrac;

    var scaleItems = buildScaleItemsWithTape(slots, tapePts);
    var ts = makeCompressedTimeScale(scaleItems, pad.left, plotW);
    function xOf(t) { return ts.xOf(t); }
    function yOf(v) { return pad.top + (1 - (v - minY) / (maxY - minY)) * plotH; }

    drawChartAxes(ctx, pad, plotW, plotH, minY, maxY, xOf, scaleItems, function (val) {
      return fmtToman(val, mode !== "price") + " ت";
    }, ts);

    if (mode !== "price" && minY <= 0 && maxY >= 0) {
      var yZero = yOf(0);
      ctx.save();
      ctx.setLineDash([4, 4]);
      ctx.strokeStyle = "rgba(226, 232, 240, 0.45)";
      ctx.lineWidth = 1.2;
      ctx.beginPath();
      ctx.moveTo(pad.left, yZero);
      ctx.lineTo(pad.left + plotW, yZero);
      ctx.stroke();
      ctx.restore();
    }

    var coords = [];
    for (var ci = 0; ci < slots.length; ci++) {
      coords.push({
        x: xOf(slots[ci].target_epoch),
        slot: slots[ci],
        pt: { target_epoch: slots[ci].target_epoch, status: slots[ci].status }
      });
    }
    podV3State.coords = coords;

    if (mode === "delta" || mode === "spread_vs_v3") {
      var yZeroB = yOf(0);
      var barW = Math.max(3, Math.min(9, Math.floor(plotW / Math.max(12, coords.length * 1.8))));
      for (var bi = 0; bi < coords.length; bi++) {
        var bVal = (mode === "delta") ? coords[bi].slot.actual_delta_toman : coords[bi].slot.actual_vs_v3_toman;
        if (bVal === null || bVal === undefined || !isFinite(bVal)) continue;
        var clamped = Math.max(minY, Math.min(maxY, bVal));
        var yActB = yOf(clamped);
        ctx.fillStyle = bVal >= 0 ? "rgba(6, 182, 212, 0.24)" : "rgba(244, 63, 94, 0.24)";
        ctx.fillRect(coords[bi].x - barW * 0.5, Math.min(yZeroB, yActB), barW, Math.max(2, Math.abs(yActB - yZeroB)));
        if (clamped !== bVal) {
          ctx.fillStyle = bVal >= 0 ? "#22d3ee" : "#fb7185";
          ctx.fillRect(coords[bi].x - barW * 0.5, bVal >= 0 ? pad.top : (pad.top + plotH - 2), barW, 2);
        }
      }
    }

    if (mode === "price" && !isPodV3Faded("quant_core_4a")) {
      var bandGroups = [];
      var grpBuf = [];
      for (var bp = 0; bp < coords.length; bp++) {
        var v3PtB = coords[bp].slot.v3Pt;
        var hasBand = Boolean(v3PtB && v3PtB.p10_toman && v3PtB.p90_toman);
        if (!hasBand) {
          if (grpBuf.length) { bandGroups.push(grpBuf); grpBuf = []; }
          continue;
        }
        if (grpBuf.length && isSlotGapBefore(coords, bp, function (c) { return c.slot.target_epoch; })) { bandGroups.push(grpBuf); grpBuf = []; }
        grpBuf.push({ x: coords[bp].x, lo: Number(v3PtB.p10_toman), hi: Number(v3PtB.p90_toman) });
      }
      if (grpBuf.length) bandGroups.push(grpBuf);
      if (bandGroups.length) {
        ctx.save();
        var yClampB = function (v) { return Math.max(pad.top, Math.min(pad.top + plotH, yOf(v))); };
        for (var bgi = 0; bgi < bandGroups.length; bgi++) {
          var bg = bandGroups[bgi];
          ctx.fillStyle = "rgba(168, 85, 247, 0.13)";
          ctx.beginPath();
          for (var g1 = 0; g1 < bg.length; g1++) {
            if (g1 === 0) ctx.moveTo(bg[g1].x - (bg.length === 1 ? 10 : 0), yClampB(bg[g1].hi));
            else ctx.lineTo(bg[g1].x, yClampB(bg[g1].hi));
          }
          if (bg.length === 1) {
            ctx.lineTo(bg[0].x + 10, yClampB(bg[0].hi));
            ctx.lineTo(bg[0].x + 10, yClampB(bg[0].lo));
            ctx.lineTo(bg[0].x - 10, yClampB(bg[0].lo));
          } else {
            for (var g2 = bg.length - 1; g2 >= 0; g2--) ctx.lineTo(bg[g2].x, yClampB(bg[g2].lo));
          }
          ctx.closePath();
          ctx.fill();

          if (bg.length > 1) {
            ctx.setLineDash([3, 3]);
            ctx.strokeStyle = "rgba(192, 132, 252, 0.42)";
            ctx.lineWidth = 1;
            ctx.beginPath();
            for (var gh = 0; gh < bg.length; gh++) {
              if (gh === 0) ctx.moveTo(bg[gh].x, yClampB(bg[gh].hi));
              else ctx.lineTo(bg[gh].x, yClampB(bg[gh].hi));
            }
            ctx.stroke();
            ctx.beginPath();
            for (var gl = 0; gl < bg.length; gl++) {
              if (gl === 0) ctx.moveTo(bg[gl].x, yClampB(bg[gl].lo));
              else ctx.lineTo(bg[gl].x, yClampB(bg[gl].lo));
            }
            ctx.stroke();
            ctx.setLineDash([]);
          }
        }
        ctx.restore();
      }
    }

    var ghostPasses = [];
    var regularPasses = [];
    var primaryPasses = [];
    for (var pi = 0; pi < seriesList.length; pi++) {
      var ps = seriesList[pi];
      if (isPodV3Faded(ps.id)) {
        if (podV3State.fadeMode === "ghost") ghostPasses.push(ps);
      } else if (ps.id === "quant_core_4a" || ps.id === "brain_final_4b") {
        primaryPasses.push(ps);
      } else {
        regularPasses.push(ps);
      }
    }
    var orderedPasses = ghostPasses.concat(regularPasses, primaryPasses);
    for (var op = 0; op < orderedPasses.length; op++) {
      var ser = orderedPasses[op];
      var isGhost = isPodV3Faded(ser.id);
      var isCore = ser.id === "quant_core_4a";
      var is4b = ser.id === "brain_final_4b";
      ctx.save();
      ctx.globalAlpha = isGhost ? 0.15 : ((isCore || is4b) ? 1.0 : 0.88);
      ctx.strokeStyle = ser.meta.color;
      ctx.lineWidth = isGhost ? 1.2 : ser.meta.width;
      if (ser.meta.dash && ser.meta.dash.length) ctx.setLineDash(ser.meta.dash);
      ctx.beginPath();
      var started = false;
      for (var ii = 0; ii < coords.length; ii++) {
        var val = getPodV3SeriesVal(coords[ii].slot.byBranch[ser.id], mode);
        if (val === null) { started = false; continue; }
        var yy = yOf(val);
        if (!started || isSlotGapBefore(coords, ii, function (c) { return c.slot.target_epoch; })) { ctx.moveTo(coords[ii].x, yy); started = true; }
        else ctx.lineTo(coords[ii].x, yy);
      }
      ctx.stroke();
      if (!isGhost) {
        var rBase = is4b ? 4.2 : (isCore ? 3.6 : 2.5);
        ctx.setLineDash([]);
        for (var di = 0; di < coords.length; di++) {
          var dVal = getPodV3SeriesVal(coords[di].slot.byBranch[ser.id], mode);
          if (dVal === null) continue;
          ctx.fillStyle = ser.meta.color;
          ctx.beginPath();
          ctx.arc(coords[di].x, yOf(dVal), di === podV3State.hoverIdx ? (rBase + 2.2) : rBase, 0, Math.PI * 2);
          ctx.fill();
          if (is4b) {
            ctx.strokeStyle = "#0b1329";
            ctx.lineWidth = 1.4;
            ctx.stroke();
          }
        }
      }
      ctx.restore();
    }

    var tagSer = null;
    for (var tp = 0; tp < primaryPasses.length; tp++) {
      if (primaryPasses[tp].id === "quant_core_4a") { tagSer = primaryPasses[tp]; break; }
    }
    if (!tagSer) {
      tagSer = primaryPasses.length ? primaryPasses[0] : (regularPasses.length ? regularPasses[regularPasses.length - 1] : null);
    }
    var tagY = null;
    var tagTxt = "";
    var tagClr = "#a855f7";
    if (tagSer) {
      for (var ti = coords.length - 1; ti >= 0; ti--) {
        var tv = getPodV3SeriesVal(coords[ti].slot.byBranch[tagSer.id], mode);
        if (tv !== null) {
          tagY = yOf(tv);
          tagTxt = fmtToman(tv, mode !== "price") + " ت";
          tagClr = tagSer.meta.color;
          break;
        }
      }
    }
    var taggedCoords = coords.map(function (c) {
      var vt = tagSer ? getPodV3SeriesVal(c.slot.byBranch[tagSer.id], mode) : null;
      return { x: c.x, pt: c.pt, yTag: vt !== null ? yOf(vt) : tagY };
    });
    var drawnForecastV3TagY = drawFutureZoneAndTag(ctx, pad, plotW, plotH, taggedCoords, "yTag", tagTxt, tagClr, nowEp, xOf);
    if (mode === "price") {
      if (tapePts.length) {
        drawActualTapeOverlay(ctx, pad, plotW, plotH, tapePts, xOf, yOf, Number(coords[coords.length - 1].slot.target_epoch), drawnForecastV3TagY);
      } else {
        drawFallbackSlotActualLine(ctx, coords, yOf, podV3State.hoverIdx);
      }
    }

    if (podV3State.hoverIdx >= 0 && podV3State.hoverIdx < coords.length) {
      var pch = coords[podV3State.hoverIdx];
      ctx.save();
      ctx.strokeStyle = "rgba(248, 250, 252, 0.35)";
      ctx.setLineDash([3, 3]);
      ctx.lineWidth = 1;
      ctx.beginPath();
      ctx.moveTo(pch.x, pad.top);
      ctx.lineTo(pch.x, pad.top + plotH);
      ctx.stroke();
      ctx.restore();
    }
    renderPodV3Hud(podV3State.hoverIdx);
  }

  function renderPodV3ChartPanel() {
    podV3State.hoverIdx = -1;
    drawPodV3Chart();
  }

  function podV32SeriesMetaFor(code) {
    if (POD_V32_SERIES_META[code]) return POD_V32_SERIES_META[code];
    return { color: "#e2e8f0", dash: [3, 3], width: 1.7, label: code };
  }

  function isPodV32Faded(code) {
    return Boolean(podV32State.faded && podV32State.faded[code]);
  }

  function getPodV32Block() {
    return state.doc && state.doc.pod_v32_models;
  }

  function getPodV32HorizonBlock() {
    var pv32 = getPodV32Block();
    if (!pv32 || !pv32.available || !pv32.horizons) return null;
    if (pv32.horizons[podV32State.horizon]) return pv32.horizons[podV32State.horizon];
    var keys = Object.keys(pv32.horizons);
    if (keys.length) {
      podV32State.horizon = keys[0];
      return pv32.horizons[keys[0]];
    }
    return null;
  }

  function getAvailablePodV32Series(hBlock) {
    if (!hBlock || !hBlock.series) return [];
    var serMap = hBlock.series;
    var sumMap = hBlock.summary || {};
    var out = [];
    var seen = {};
    for (var i = 0; i < POD_V32_SERIES_ORDER.length; i++) {
      var sid = POD_V32_SERIES_ORDER[i];
      if (Array.isArray(serMap[sid]) && serMap[sid].length) {
        seen[sid] = true;
        out.push({ id: sid, meta: podV32SeriesMetaFor(sid), pts: serMap[sid], summary: sumMap[sid] || null });
      }
    }
    var extras = Object.keys(serMap);
    for (var j = 0; j < extras.length; j++) {
      var ek = extras[j];
      if (!seen[ek] && Array.isArray(serMap[ek]) && serMap[ek].length) {
        out.push({ id: ek, meta: podV32SeriesMetaFor(ek), pts: serMap[ek], summary: sumMap[ek] || null });
      }
    }
    return out;
  }

  function getPodV32SeriesVal(pt, mode) {
    if (!pt) return null;
    var raw = null;
    if (mode === "price") raw = pt.pred_abshodeh_toman;
    else if (mode === "delta") raw = pt.pred_change_toman;
    else raw = pt.diff_vs_v32_toman;
    if (raw === null || raw === undefined) return null;
    var num = Number(raw);
    return isFinite(num) ? num : null;
  }

  function buildPodV32Timeline(seriesList) {
    if (!seriesList || !seriesList.length) return [];
    var byKey = {};
    var keys = [];
    for (var s = 0; s < seriesList.length; s++) {
      var ser = seriesList[s];
      for (var i = 0; i < ser.pts.length; i++) {
        var pt = ser.pts[i];
        var tEp = Number(pt.target_epoch);
        var oEp = Number(pt.origin_epoch);
        if (!isFinite(tEp)) continue;
        var slotKey = String(tEp) + "|" + String(oEp);
        var slot = byKey[slotKey];
        if (!slot) {
          slot = {
            target_epoch: tEp,
            origin_epoch: oEp,
            target_time: pt.target_time || "",
            target_date_jalali: pt.target_date_jalali || "",
            target_jalali: pt.target_jalali || "",
            origin_jalali: pt.origin_jalali || "",
            status: pt.status || "pending",
            settlement_status: pt.settlement_status || "",
            origin_abshodeh_toman: Number(pt.origin_abshodeh_toman),
            actual_abshodeh_toman: null,
            v32_abshodeh_toman: null,
            actual_delta_toman: null,
            actual_vs_v32_toman: null,
            byBranch: {},
            v32Pt: null
          };
          byKey[slotKey] = slot;
          keys.push(slotKey);
        }
        slot.byBranch[ser.id] = pt;
        if (ser.id === "V3.2") {
          slot.v32Pt = pt;
          if (isFinite(Number(pt.pred_abshodeh_toman))) slot.v32_abshodeh_toman = Number(pt.pred_abshodeh_toman);
          slot.settlement_status = pt.settlement_status || slot.settlement_status;
        }
        if (pt.status === "matured") slot.status = "matured";
        else if (pt.status === "excluded" && slot.status !== "matured") slot.status = "excluded";
        if (pt.actual_abshodeh_toman !== null && pt.actual_abshodeh_toman !== undefined && isFinite(Number(pt.actual_abshodeh_toman))) {
          slot.actual_abshodeh_toman = Number(pt.actual_abshodeh_toman);
        }
      }
    }
    var slots = keys.map(function (k) { return byKey[k]; });
    slots.sort(function (a, b) {
      return (a.target_epoch !== b.target_epoch) ? (a.target_epoch - b.target_epoch) : (a.origin_epoch - b.origin_epoch);
    });
    for (var u = 0; u < slots.length; u++) {
      var sl = slots[u];
      if (sl.actual_abshodeh_toman !== null) {
        if (isFinite(sl.origin_abshodeh_toman)) sl.actual_delta_toman = sl.actual_abshodeh_toman - sl.origin_abshodeh_toman;
        if (sl.v32_abshodeh_toman !== null && isFinite(sl.v32_abshodeh_toman)) sl.actual_vs_v32_toman = sl.actual_abshodeh_toman - sl.v32_abshodeh_toman;
      }
    }
    return slots;
  }


  function renderPodV32SummaryBadges(hBlock) {
    var host = document.getElementById("bs-pod-v32-summary-badges");
    if (!host) return;
    var block = getPodV32Block() || {};
    var soak = block.soak_status || {};
    var badges = [];
    var liveBadge = buildLivePriceBadgeHtml();
    if (liveBadge) badges.push(liveBadge);
    var targetSessions = Number(soak.target_soak_sessions);
    if (!isFinite(targetSessions) || targetSessions <= 0) targetSessions = 40;
    var settledSessions = Number(soak.min_independent_sessions_settled || 0);
    badges.push("<span class='bs-badge'>سوک V3.2: " + toFa(settledSessions) + "/" + toFa(targetSessions) + " نشست مستقل</span>");
    var across = soak.independent_sessions_settled || {};
    var acrossTxt = [];
    ["30", "60", "240"].forEach(function (h) {
      if (across[h] !== undefined && across[h] !== null) {
        acrossTxt.push(esc(h) + "د: " + toFa(across[h]));
      }
    });
    if (acrossTxt.length) badges.push("<span class='bs-badge'>نشست‌ها · " + acrossTxt.join(" · ") + "</span>");
    var pairedMap = soak.fully_paired_prospective_sessions_by_horizon || {};
    var pairedTxt = [];
    ["30", "60", "240"].forEach(function (h) {
      if (pairedMap[h] !== undefined && pairedMap[h] !== null) {
        pairedTxt.push(esc(h) + "د: " + toFa(pairedMap[h]));
      }
    });
    if (pairedTxt.length) badges.push("<span class='bs-badge'>جفت‌شده با V3.1 · " + pairedTxt.join(" · ") + "</span>");
    if (soak.mixed_bundle_hashes) {
      badges.push("<span class='bs-badge bs-badge-iso'>هشدار: سوک شامل چند نسخه مدل است</span>");
    }
    var marketStatus = soak.last_market_status || "";
    if (marketStatus) {
      var mcls = (marketStatus === "OPEN") ? "bs-badge-up" : "bs-badge-iso";
      badges.push("<span class='bs-badge " + mcls + "'>وضعیت بازار: " + esc(marketStatus) + "</span>");
    }
    if (soak.ttm_enabled) badges.push("<span class='bs-badge'>TTM روشن</span>");
    else badges.push("<span class='bs-badge bs-badge-iso'>TTM خاموش (OFF)</span>");
    if (soak.p50_ms !== null && soak.p50_ms !== undefined) {
      var latTxt = "p50 " + toFa(Number(soak.p50_ms).toFixed(0)) + "ms";
      if (soak.p95_ms !== null && soak.p95_ms !== undefined) latTxt += " · p95 " + toFa(Number(soak.p95_ms).toFixed(0)) + "ms";
      if (soak.p99_ms !== null && soak.p99_ms !== undefined) latTxt += " · p99 " + toFa(Number(soak.p99_ms).toFixed(0)) + "ms";
      badges.push("<span class='bs-badge'>تأخیر استنتاج: " + latTxt + "</span>");
    }
    if (soak.ready_for_release_gate) badges.push("<span class='bs-badge bs-badge-up'>آماده گیت انتشار</span>");
    if (soak.generated_jalali) badges.push("<span class='bs-badge'>آخرین به‌روزرسانی سوک: " + toFa(soak.generated_jalali) + "</span>");

    if (hBlock && hBlock.scoreboard) {
      var sb = hBlock.scoreboard;
      badges.push("<span class='bs-badge'>تیک‌های V3.2: " + toFa(sb.total_points || 0) + " (" + toFa(sb.exact_count || 0) + " EXACT / " + toFa(sb.pending_count || 0) + " پیشِ رو / " + toFa(sb.excluded_count || 0) + " حذف‌شده)</span>");
      if (sb.latest_calibration_stage) badges.push("<span class='bs-badge'>کالیبراسیون: " + esc(sb.latest_calibration_stage) + "</span>");
      if (sb.v32_mae_toman !== null && sb.v32_mae_toman !== undefined) {
        var skTxt = (sb.v32_skill_vs_unchanged_pct !== null && sb.v32_skill_vs_unchanged_pct !== undefined) ? (" · مهارت نسبت به بی‌تغییر " + fmtBps(sb.v32_skill_vs_unchanged_pct, true) + "٪") : "";
        var bpsTxt = (sb.v32_mae_bps !== null && sb.v32_mae_bps !== undefined) ? (" (" + toFa(Number(sb.v32_mae_bps).toFixed(1)) + " bps)") : "";
        badges.push("<span class='bs-badge'>MAE EXACT V3.2: " + fmtToman(sb.v32_mae_toman, false) + " ت" + bpsTxt + skTxt + "</span>");
      }
      if (sb.v32_winkler_80_bps !== null && sb.v32_winkler_80_bps !== undefined) {
        var covTxt = (sb.v32_coverage_80 !== null && sb.v32_coverage_80 !== undefined) ? (" · پوشش " + fmtPct(sb.v32_coverage_80)) : "";
        badges.push("<span class='bs-badge'>Winkler ۸۰٪: " + toFa(Number(sb.v32_winkler_80_bps).toFixed(1)) + covTxt + "</span>");
      }
      if (sb.v32_energy_score_bps !== null && sb.v32_energy_score_bps !== undefined) {
        badges.push("<span class='bs-badge'>Energy: " + toFa(Number(sb.v32_energy_score_bps).toFixed(1)) + " bps</span>");
      }
      if (sb.v32_brier_3class !== null && sb.v32_brier_3class !== undefined) {
        badges.push("<span class='bs-badge'>Brier: " + toFa(Number(sb.v32_brier_3class).toFixed(3)) + "</span>");
      }
      if (sb.latest_origin_jalali) badges.push("<span class='bs-badge'>آخرین تیک V3.2: " + toFa(sb.latest_origin_jalali) + "</span>");
    } else if (!block.available) {
      badges.push("<span class='bs-badge bs-badge-iso'>دفتر سوک V3.2 هنوز ایجاد نشده است</span>");
    } else if (!block.has_points) {
      badges.push("<span class='bs-badge bs-badge-iso'>در انتظار نخستین چرخه OPEN سوک V3.2</span>");
    }
    host.innerHTML = badges.join("");
  }

  function renderPodV32Legend(seriesList) {
    var host = document.getElementById("bs-pod-v32-chart-legend");
    if (!host) return;
    var list = seriesList || [];
    var visCnt = 0;
    for (var i = 0; i < list.length; i++) {
      if (!isPodV32Faded(list[i].id)) visCnt += 1;
    }
    if (podV32State.mode === "price") {
      host.innerHTML = ""
        + "<span><i class='bs-dot bs-dot-act'></i>قیمت واقعی آبشده (کلوز کندل ۵د + لحظه‌ای)</span>"
        + "<span><i class='bs-dot bs-dot-v32-band'></i>باند P10..P90 مدل V3.2</span>"
        + "<span><i class='bs-dot bs-dot-v32'></i>سری‌های فعال: " + toFa(visCnt) + " از " + toFa(list.length) + "</span>";
    } else if (podV32State.mode === "delta") {
      host.innerHTML = ""
        + "<span><i class='bs-dot bs-dot-actual-bar'></i>تغییر واقعی بازار (ستون)</span>"
        + "<span><i class='bs-dot bs-dot-v32'></i>سری‌های فعال: " + toFa(visCnt) + " از " + toFa(list.length) + "</span>";
    } else {
      host.innerHTML = ""
        + "<span><i class='bs-dot bs-dot-actual-bar'></i>اختلاف واقعی با V3.2 (ستون)</span>"
        + "<span><i class='bs-dot bs-dot-v32'></i>خط صفر = V3.2 · سری‌های فعال: " + toFa(visCnt) + " از " + toFa(list.length) + "</span>";
    }
  }


  function renderPodV32Pills(seriesList) {
    var host = document.getElementById("bs-pod-v32-model-pills");
    if (!host) return;
    var list = seriesList || [];
    var actualTitle = podV32State.mode === "spread_vs_v32"
      ? "انحراف واقعی از V3.2 (مبنا)"
      : (podV32State.mode === "delta" ? "تغییر واقعی بازار (مبنا)" : "قیمت واقعی آبشده (مبنا)");
    var parts = [
      "<span class='bs-model-pill-actual'><i class='bs-pill-dot' style='background:#22d3ee'></i>" + esc(actualTitle) + "</span>"
    ];
    for (var i = 0; i < list.length; i++) {
      var ser = list[i];
      var faded = isPodV32Faded(ser.id);
      var isPrimary = ser.id === "V3.2";
      var sum = ser.summary;
      var statTxt = "";
      if (sum) {
        if (podV32State.mode === "spread_vs_v32" && sum.latest_diff_vs_v32_toman !== null && sum.latest_diff_vs_v32_toman !== undefined) {
          statTxt = fmtToman(sum.latest_diff_vs_v32_toman, true) + " ت";
        } else if (sum.price_mae_toman !== null && sum.price_mae_toman !== undefined) {
          statTxt = "MAE " + fmtToman(sum.price_mae_toman, false) + " ت";
        } else if (sum.latest_pred_bps !== null && sum.latest_pred_bps !== undefined) {
          statTxt = fmtBps(sum.latest_pred_bps, true) + " bps";
        }
      }
      var cls = "bs-model-pill" + (isPrimary ? " is-primary" : "") + (faded ? " is-faded" : "");
      parts.push(
        "<button type='button' class='" + cls + "' data-bs-toggle-pod-v32='" + esc(ser.id) + "' aria-pressed='" + (faded ? "false" : "true") + "' title='کلیک برای محو یا نمایش روی نمودار V3.2'>"
        + "<i class='bs-pill-dot' style='background:" + esc(ser.meta.color) + "'></i>"
        + "<span>" + esc(ser.meta.label) + "</span>"
        + (isPrimary ? "<span class='bs-pill-primary-tag'>V3.2</span>" : "")
        + (statTxt ? ("<span class='bs-pill-stat'>" + esc(statTxt) + "</span>") : "")
        + "</button>"
      );
    }
    host.innerHTML = parts.join("");

    var fBtns = document.getElementById("bs-pod-v32-fade-mode-btns");
    if (fBtns) {
      fBtns.querySelectorAll("[data-bs-pod-v32-fade]").forEach(function (b) {
        b.classList.toggle("is-active", b.getAttribute("data-bs-pod-v32-fade") === podV32State.fadeMode);
      });
    }
    var pBtns = document.getElementById("bs-pod-v32-preset-btns");
    if (pBtns) {
      var visSet = {};
      var visCount = 0;
      for (var k = 0; k < list.length; k++) {
        if (!isPodV32Faded(list[k].id)) { visSet[list[k].id] = true; visCount += 1; }
      }
      var matchBase = list.length > 0;
      var matchAbl = list.length > 0;
      for (var m = 0; m < list.length; m++) {
        var pid = list[m].id;
        if (Boolean(POD_V32_VS_BASELINES_IDS[pid]) !== Boolean(visSet[pid])) matchBase = false;
        if (Boolean(POD_V32_ABLATIONS_IDS[pid]) !== Boolean(visSet[pid])) matchAbl = false;
      }
      var activePreset = "";
      if (list.length && visCount === list.length) activePreset = "all";
      else if (visCount === 1 && visSet["V3.2"]) activePreset = "only_v32";
      else if (matchAbl) activePreset = "ablations";
      else if (matchBase) activePreset = "v32_vs_baselines";
      pBtns.querySelectorAll("[data-bs-pod-v32-preset]").forEach(function (b) {
        b.classList.toggle("is-active", b.getAttribute("data-bs-pod-v32-preset") === activePreset);
      });
    }
  }

  function syncPodV32ControlButtons() {
    var hBtns = document.getElementById("bs-pod-v32-horizon-btns");
    if (hBtns) {
      hBtns.querySelectorAll("[data-bs-pod-v32-horizon]").forEach(function (b) {
        b.classList.toggle("is-active", b.getAttribute("data-bs-pod-v32-horizon") === podV32State.horizon);
      });
    }
    var mBtns = document.getElementById("bs-pod-v32-mode-btns");
    if (mBtns) {
      mBtns.querySelectorAll("[data-bs-pod-v32-mode]").forEach(function (b) {
        b.classList.toggle("is-active", b.getAttribute("data-bs-pod-v32-mode") === podV32State.mode);
      });
    }
  }


  function renderPodV32Hud(idx) {
    var hud = document.getElementById("bs-pod-v32-hud");
    if (!hud) return;
    if (!podV32State.coords.length) {
      var block = getPodV32Block() || {};
      var soak = block.soak_status || {};
      if (block.available === false) {
        hud.innerHTML = "<span class='bs-hud-chip'>دفتر سوک ایزوله V3.2 هنوز ایجاد نشده است؛ پس از شروع شادو رانر، مقایسه V3.2 با V3.1 و بیس‌لاین‌ها اینجا نمایش داده می‌شود.</span>";
      } else {
        var targetSessions = Number(soak.target_soak_sessions || 40);
        var settledSessions = Number(soak.min_independent_sessions_settled || 0);
        hud.innerHTML = "<span class='bs-hud-chip'>در حال گرم‌کردن سوک V3.2 (پیش از نخستین چرخه تسویه‌شده): "
          + toFa(settledSessions) + "/" + toFa(targetSessions) + " نشست · TTM " + (soak.ttm_enabled ? "روشن" : "خاموش")
          + (soak.last_market_status ? " · بازار " + esc(soak.last_market_status) : "") + "</span>";
      }
      return;
    }
    var isHover = idx >= 0 && idx < podV32State.coords.length;
    var item = podV32State.coords[isHover ? idx : (podV32State.coords.length - 1)];
    var sl = item.slot;
    var mode = podV32State.mode;
    var list = podV32State.seriesList || [];
    var prefixTxt = isHover ? "نقطه انتخابی" : (sl.status === "pending" ? "آخرین تیک پیشِ رو" : "آخرین تیک V3.2");
    var v32Pt = sl.v32Pt;
    var settleTxt = sl.settlement_status ? (" · تسویه " + esc(sl.settlement_status)) : "";
    var chips = [
      "<span class='bs-hud-badge'>" + prefixTxt + " · " + toFa(sl.target_jalali || "") + settleTxt + "</span>"
    ];
    var actVal = (mode === "price") ? sl.actual_abshodeh_toman : ((mode === "delta") ? sl.actual_delta_toman : sl.actual_vs_v32_toman);
    appendHudActualOrLiveChips(chips, sl, mode, actVal, getDocNowEpoch(), isHover);
    if (v32Pt && v32Pt.p10_toman && v32Pt.p90_toman && mode === "price") {
      chips.push("<span class='bs-hud-chip'>باند ۸۰٪ V3.2: <strong>" + fmtToman(v32Pt.p10_toman, false) + " تا " + fmtToman(v32Pt.p90_toman, false) + " ت</strong></span>");
    }
    var hasFactor = v32Pt && (
      (v32Pt.xau_p50_bps !== null && v32Pt.xau_p50_bps !== undefined)
      || (v32Pt.herat_p50_bps !== null && v32Pt.herat_p50_bps !== undefined)
      || (v32Pt.bubble_p50_bps !== null && v32Pt.bubble_p50_bps !== undefined)
    );
    if (hasFactor) {
      chips.push(
        "<span class='bs-hud-chip'>تفکیک عامل V3.2: اونس <strong>" + fmtBps(v32Pt.xau_p50_bps, true)
        + "</strong> · هرات <strong>" + fmtBps(v32Pt.herat_p50_bps, true)
        + "</strong> · حباب <strong>" + fmtBps(v32Pt.bubble_p50_bps, true) + "</strong> bps</span>"
      );
    }
    if (v32Pt) {
      var metaBits = [];
      if (v32Pt.calibration_stage) metaBits.push("کالیبراسیون: " + esc(v32Pt.calibration_stage));
      if (v32Pt.incremental_inference_ms !== null && v32Pt.incremental_inference_ms !== undefined) metaBits.push("استنتاج: " + toFa(Number(v32Pt.incremental_inference_ms).toFixed(1)) + "ms");
      if (v32Pt.offer_count_window !== null && v32Pt.offer_count_window !== undefined) metaBits.push("پیشنهادها: " + toFa(v32Pt.offer_count_window));
      if (v32Pt.venue_regime) metaBits.push("رژیم: " + esc(v32Pt.venue_regime));
      if (metaBits.length) chips.push("<span class='bs-hud-chip'>" + metaBits.join(" · ") + "</span>");
    }
    var shown = 0;
    for (var i = 0; i < list.length; i++) {
      var ser = list[i];
      if (isPodV32Faded(ser.id)) continue;
      var pt = sl.byBranch[ser.id];
      var val = getPodV32SeriesVal(pt, mode);
      if (val === null) continue;
      shown += 1;
      var bpsTxt = (pt && pt.pred_bps !== null && pt.pred_bps !== undefined) ? (" (" + fmtBps(pt.pred_bps, true) + " bps)") : "";
      chips.push(
        "<span class='bs-hud-chip'><i class='bs-pill-dot' style='background:" + esc(ser.meta.color) + "'></i> "
        + esc(ser.meta.label) + ": <strong>" + fmtToman(val, mode !== "price") + " ت</strong>"
        + "<small style='color:#94a3b8'>" + bpsTxt + "</small></span>"
      );
    }
    if (!shown) chips.push("<span class='bs-hud-chip'>همه سری‌ها محو هستند — یکی از قرص‌های بالا را کلیک کنید.</span>");
    hud.innerHTML = chips.join("");
  }


  function drawPodV32Chart() {
    var canvas = document.getElementById("bs-pod-v32-timeline-canvas");
    var wrap = document.getElementById("bs-pod-v32-canvas-wrap");
    var emptyEl = document.getElementById("bs-pod-v32-empty");
    var noteEl = document.getElementById("bs-pod-v32-chart-note");
    if (!canvas || !wrap) return;

    var hBlock = getPodV32HorizonBlock();
    var seriesList = getAvailablePodV32Series(hBlock);
    podV32State.seriesList = seriesList;
    syncPodV32ControlButtons();
    renderPodV32SummaryBadges(hBlock);
    renderPodV32Pills(seriesList);
    renderPodV32Legend(seriesList);

    var rect = wrap.getBoundingClientRect();
    var width = Math.max(320, Math.floor(rect.width || 800));
    var height = Math.max(260, Math.floor(rect.height || 380));
    var dpr = window.devicePixelRatio || 1;
    canvas.width = Math.floor(width * dpr);
    canvas.height = Math.floor(height * dpr);
    var ctx = canvas.getContext("2d");
    if (!ctx) return;
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    ctx.clearRect(0, 0, width, height);

    var slots = buildPodV32Timeline(seriesList);
    if (!slots.length) {
      podV32State.coords = [];
      if (emptyEl) {
        var block = getPodV32Block() || {};
        var soak = block.soak_status || {};
        if (block.available === false) {
          emptyEl.textContent = "دفتر سوک ایزوله V3.2 هنوز ایجاد نشده است (پس از شروع شادو رانر، تیک‌ها اینجا نمایش داده می‌شوند).";
        } else {
          var targetSessions = Number(soak.target_soak_sessions || 40);
          var settledSessions = Number(soak.min_independent_sessions_settled || 0);
          var waitHint = (soak.last_market_status === "MARKET_CLOSED")
            ? "بازار تهران اکنون بسته است؛ با بازگشایی بازار (۰۹:۱۵ تهران / اولین تایمر ۰۹:۲۲) نخستین چرخه روی نمودار ثبت می‌شود."
            : "نخستین چرخه باز (OPEN) سوک به‌زودی روی این افق ثبت می‌شود.";
          emptyEl.textContent = "در حال گرم‌کردن سوک V3.2: " + toFa(settledSessions) + "/" + toFa(targetSessions)
            + " نشست مستقل · TTM " + (soak.ttm_enabled ? "روشن" : "خاموش")
            + " · " + waitHint;
        }
        emptyEl.hidden = false;
      }
      renderPodV32Hud(-1);
      return;
    }
    if (emptyEl) emptyEl.hidden = true;

    var mode = podV32State.mode;
    if (noteEl) {
      var visCount = 0;
      for (var vc = 0; vc < seriesList.length; vc++) {
        if (!isPodV32Faded(seriesList[vc].id)) visCount += 1;
      }
      if (mode === "spread_vs_v32") {
        noteEl.textContent = "اختلاف هر مدل/بیس‌لاین با V3.2 (تومان) · مقایسه مستقیم V3.2 در برابر V3.1 و بیس‌لاین‌ها روی تیک‌های یکسان.";
      } else if (mode === "delta") {
        noteEl.textContent = "تغییر مورد انتظار V3.2 و سری‌های مقایسه از لحظه ثبت تیک (حول صفر) در برابر تغییر واقعی بازار.";
      } else {
        noteEl.textContent = "مسیر قیمتی " + toFa(visCount) + " سری فعال V3.2 + باند سبزآبی P10..P90 در برابر قیمت واقعی آبشده (فیروزه‌ای).";
      }
    }

    var pad = { left: 16, right: 104, top: 24, bottom: 38 };
    var plotW = Math.max(80, width - pad.left - pad.right);
    var plotH = Math.max(80, height - pad.top - pad.bottom);

    var nowEp = getDocNowEpoch();
    var liveObj = state.doc && state.doc.live_abshodeh;
    var liveEp = (liveObj && isFinite(Number(liveObj.epoch))) ? Number(liveObj.epoch) : nowEp;
    var tapePts = (mode === "price")
      ? getActualTapeInRange(Math.min(Number(slots[0].target_epoch), liveEp - 7200), Math.max(liveEp, nowEp))
      : [];

    var yVals = (mode === "price") ? [] : [0];
    for (var yi = 0; yi < slots.length; yi++) {
      var slY = slots[yi];
      if (mode === "price" && slY.actual_abshodeh_toman !== null) yVals.push(slY.actual_abshodeh_toman);
      if (mode === "delta" && slY.actual_delta_toman !== null) yVals.push(slY.actual_delta_toman);
      for (var si = 0; si < seriesList.length; si++) {
        var sItem = seriesList[si];
        if (isPodV32Faded(sItem.id)) continue;
        var vS = getPodV32SeriesVal(slY.byBranch[sItem.id], mode);
        if (vS !== null) yVals.push(vS);
      }
      if (mode === "price" && !isPodV32Faded("V3.2") && slY.v32Pt && slY.v32Pt.p10_toman && slY.v32Pt.p90_toman) {
        yVals.push(Number(slY.v32Pt.p10_toman));
        yVals.push(Number(slY.v32Pt.p90_toman));
      }
    }
    for (var tiTape = 0; tiTape < tapePts.length; tiTape++) {
      yVals.push(tapePts[tiTape].price_toman);
    }
    if (!yVals.length) yVals.push(0);

    var minY = Math.min.apply(null, yVals);
    var maxY = Math.max.apply(null, yVals);
    var minSpan = (mode === "spread_vs_v32") ? 20000 : ((mode === "delta") ? 60000 : 140000);
    var spanY = Math.max(minSpan, maxY - minY);
    var padFrac = (mode === "price") ? 0.14 : 0.18;
    minY -= spanY * padFrac;
    maxY += spanY * padFrac;

    var scaleItems = buildScaleItemsWithTape(slots, tapePts);
    var ts = makeCompressedTimeScale(scaleItems, pad.left, plotW);
    function xOf(t) { return ts.xOf(t); }
    function yOf(v) { return pad.top + (1 - (v - minY) / (maxY - minY)) * plotH; }

    drawChartAxes(ctx, pad, plotW, plotH, minY, maxY, xOf, scaleItems, function (val) {
      return fmtToman(val, mode !== "price") + " ت";
    }, ts);

    if (mode !== "price" && minY <= 0 && maxY >= 0) {
      var yZero = yOf(0);
      ctx.save();
      ctx.setLineDash([4, 4]);
      ctx.strokeStyle = "rgba(226, 232, 240, 0.45)";
      ctx.lineWidth = 1.2;
      ctx.beginPath();
      ctx.moveTo(pad.left, yZero);
      ctx.lineTo(pad.left + plotW, yZero);
      ctx.stroke();
      ctx.restore();
    }

    var coords = [];
    for (var ci = 0; ci < slots.length; ci++) {
      coords.push({
        x: xOf(slots[ci].target_epoch),
        slot: slots[ci],
        pt: { target_epoch: slots[ci].target_epoch, status: slots[ci].status }
      });
    }
    podV32State.coords = coords;


    if (mode === "delta" || mode === "spread_vs_v32") {
      var yZeroB = yOf(0);
      var barW = Math.max(3, Math.min(9, Math.floor(plotW / Math.max(12, coords.length * 1.8))));
      for (var bi = 0; bi < coords.length; bi++) {
        var bVal = (mode === "delta") ? coords[bi].slot.actual_delta_toman : coords[bi].slot.actual_vs_v32_toman;
        if (bVal === null || bVal === undefined || !isFinite(bVal)) continue;
        var clamped = Math.max(minY, Math.min(maxY, bVal));
        var yActB = yOf(clamped);
        ctx.fillStyle = bVal >= 0 ? "rgba(20, 184, 166, 0.24)" : "rgba(244, 63, 94, 0.24)";
        ctx.fillRect(coords[bi].x - barW * 0.5, Math.min(yZeroB, yActB), barW, Math.max(2, Math.abs(yActB - yZeroB)));
        if (clamped !== bVal) {
          ctx.fillStyle = bVal >= 0 ? "#2dd4bf" : "#fb7185";
          ctx.fillRect(coords[bi].x - barW * 0.5, bVal >= 0 ? pad.top : (pad.top + plotH - 2), barW, 2);
        }
      }
    }

    if (mode === "price" && !isPodV32Faded("V3.2")) {
      var bandGroups = [];
      var grpBuf = [];
      for (var bp = 0; bp < coords.length; bp++) {
        var v32PtB = coords[bp].slot.v32Pt;
        var hasBand = Boolean(v32PtB && v32PtB.p10_toman && v32PtB.p90_toman);
        if (!hasBand) {
          if (grpBuf.length) { bandGroups.push(grpBuf); grpBuf = []; }
          continue;
        }
        if (grpBuf.length && isSlotGapBefore(coords, bp, function (c) { return c.slot.target_epoch; })) { bandGroups.push(grpBuf); grpBuf = []; }
        grpBuf.push({ x: coords[bp].x, lo: Number(v32PtB.p10_toman), hi: Number(v32PtB.p90_toman) });
      }
      if (grpBuf.length) bandGroups.push(grpBuf);
      if (bandGroups.length) {
        ctx.save();
        var yClampB = function (v) { return Math.max(pad.top, Math.min(pad.top + plotH, yOf(v))); };
        for (var bgi = 0; bgi < bandGroups.length; bgi++) {
          var bg = bandGroups[bgi];
          ctx.fillStyle = "rgba(20, 184, 166, 0.15)";
          ctx.beginPath();
          for (var g1 = 0; g1 < bg.length; g1++) {
            if (g1 === 0) ctx.moveTo(bg[g1].x - (bg.length === 1 ? 10 : 0), yClampB(bg[g1].hi));
            else ctx.lineTo(bg[g1].x, yClampB(bg[g1].hi));
          }
          if (bg.length === 1) {
            ctx.lineTo(bg[0].x + 10, yClampB(bg[0].hi));
            ctx.lineTo(bg[0].x + 10, yClampB(bg[0].lo));
            ctx.lineTo(bg[0].x - 10, yClampB(bg[0].lo));
          } else {
            for (var g2 = bg.length - 1; g2 >= 0; g2--) ctx.lineTo(bg[g2].x, yClampB(bg[g2].lo));
          }
          ctx.closePath();
          ctx.fill();

          if (bg.length > 1) {
            ctx.setLineDash([3, 3]);
            ctx.strokeStyle = "rgba(45, 212, 191, 0.42)";
            ctx.lineWidth = 1;
            ctx.beginPath();
            for (var gh = 0; gh < bg.length; gh++) {
              if (gh === 0) ctx.moveTo(bg[gh].x, yClampB(bg[gh].hi));
              else ctx.lineTo(bg[gh].x, yClampB(bg[gh].hi));
            }
            ctx.stroke();
            ctx.beginPath();
            for (var gl = 0; gl < bg.length; gl++) {
              if (gl === 0) ctx.moveTo(bg[gl].x, yClampB(bg[gl].lo));
              else ctx.lineTo(bg[gl].x, yClampB(bg[gl].lo));
            }
            ctx.stroke();
            ctx.setLineDash([]);
          }
        }
        ctx.restore();
      }
    }


    var ghostPasses = [];
    var regularPasses = [];
    var primaryPasses = [];
    for (var pi = 0; pi < seriesList.length; pi++) {
      var ps = seriesList[pi];
      if (isPodV32Faded(ps.id)) {
        if (podV32State.fadeMode === "ghost") ghostPasses.push(ps);
      } else if (ps.id === "V3.2" || ps.id === "V3.1") {
        primaryPasses.push(ps);
      } else {
        regularPasses.push(ps);
      }
    }
    var orderedPasses = ghostPasses.concat(regularPasses, primaryPasses);
    for (var op = 0; op < orderedPasses.length; op++) {
      var ser = orderedPasses[op];
      var isGhost = isPodV32Faded(ser.id);
      var isCore = ser.id === "V3.2";
      var isV31 = ser.id === "V3.1";
      ctx.save();
      ctx.globalAlpha = isGhost ? 0.15 : ((isCore || isV31) ? 1.0 : 0.88);
      ctx.strokeStyle = ser.meta.color;
      ctx.lineWidth = isGhost ? 1.2 : ser.meta.width;
      if (ser.meta.dash && ser.meta.dash.length) ctx.setLineDash(ser.meta.dash);
      ctx.beginPath();
      var started = false;
      for (var ii = 0; ii < coords.length; ii++) {
        var val = getPodV32SeriesVal(coords[ii].slot.byBranch[ser.id], mode);
        if (val === null) { started = false; continue; }
        var yy = yOf(val);
        if (!started || isSlotGapBefore(coords, ii, function (c) { return c.slot.target_epoch; })) { ctx.moveTo(coords[ii].x, yy); started = true; }
        else ctx.lineTo(coords[ii].x, yy);
      }
      ctx.stroke();
      if (!isGhost) {
        var rBase = isCore ? 4.2 : (isV31 ? 3.4 : 2.5);
        ctx.setLineDash([]);
        for (var di = 0; di < coords.length; di++) {
          var dVal = getPodV32SeriesVal(coords[di].slot.byBranch[ser.id], mode);
          if (dVal === null) continue;
          ctx.fillStyle = ser.meta.color;
          ctx.beginPath();
          ctx.arc(coords[di].x, yOf(dVal), di === podV32State.hoverIdx ? (rBase + 2.2) : rBase, 0, Math.PI * 2);
          ctx.fill();
          if (isCore) {
            ctx.strokeStyle = "#0b1329";
            ctx.lineWidth = 1.4;
            ctx.stroke();
          }
        }
      }
      ctx.restore();
    }

    var tagSer = null;
    for (var tp = 0; tp < primaryPasses.length; tp++) {
      if (primaryPasses[tp].id === "V3.2") { tagSer = primaryPasses[tp]; break; }
    }
    if (!tagSer) {
      tagSer = primaryPasses.length ? primaryPasses[0] : (regularPasses.length ? regularPasses[regularPasses.length - 1] : null);
    }
    var tagY = null;
    var tagTxt = "";
    var tagClr = "#14b8a6";
    if (tagSer) {
      for (var ti = coords.length - 1; ti >= 0; ti--) {
        var tv = getPodV32SeriesVal(coords[ti].slot.byBranch[tagSer.id], mode);
        if (tv !== null) {
          tagY = yOf(tv);
          tagTxt = fmtToman(tv, mode !== "price") + " ت";
          tagClr = tagSer.meta.color;
          break;
        }
      }
    }
    var taggedCoords = coords.map(function (c) {
      var vt = tagSer ? getPodV32SeriesVal(c.slot.byBranch[tagSer.id], mode) : null;
      return { x: c.x, pt: c.pt, yTag: vt !== null ? yOf(vt) : tagY };
    });
    var drawnForecastV32TagY = drawFutureZoneAndTag(ctx, pad, plotW, plotH, taggedCoords, "yTag", tagTxt, tagClr, nowEp, xOf);
    if (mode === "price") {
      if (tapePts.length) {
        drawActualTapeOverlay(ctx, pad, plotW, plotH, tapePts, xOf, yOf, Number(coords[coords.length - 1].slot.target_epoch), drawnForecastV32TagY);
      } else {
        drawFallbackSlotActualLine(ctx, coords, yOf, podV32State.hoverIdx);
      }
    }

    if (podV32State.hoverIdx >= 0 && podV32State.hoverIdx < coords.length) {
      var pch = coords[podV32State.hoverIdx];
      ctx.save();
      ctx.strokeStyle = "rgba(248, 250, 252, 0.35)";
      ctx.setLineDash([3, 3]);
      ctx.lineWidth = 1;
      ctx.beginPath();
      ctx.moveTo(pch.x, pad.top);
      ctx.lineTo(pch.x, pad.top + plotH);
      ctx.stroke();
      ctx.restore();
    }
    renderPodV32Hud(podV32State.hoverIdx);
  }

  function renderPodV32ChartPanel() {
    podV32State.hoverIdx = -1;
    drawPodV32Chart();
  }


  function renderHud(idx) {
    var hud = document.getElementById("bs-hud");
    if (!hud) return;
    hud.hidden = false;
    if (!state.coords.length) {
      hud.innerHTML = "<span class='bs-hud-chip'>با بارگذاری نقاط تایم‌لاین، مشخصات آخرین نقطه پیشِ رو و مقایسه مدل‌ها در این نوار نمایش داده می‌شود.</span>";
      return;
    }
    var isHover = idx >= 0 && idx < state.coords.length;
    var effIdx = isHover ? idx : (state.coords.length - 1);
    var item = state.coords[effIdx];
    var sl = item.slot;
    var mode = item.mode || state.chartMode;
    var list = state.seriesList || getAvailableSeries(state.doc, mode);
    var prefixTxt = isHover ? "نقطه انتخابی" : (sl.status === "pending" ? "آخرین نقطه پیشِ رو" : "آخرین نقطه");
    var chips = [
      "<span class='bs-hud-badge'>" + prefixTxt + " · " + toFa(sl.target_jalali || "") + (sl.crosses_overnight ? " (شبانه)" : "") + "</span>"
    ];

    var actVal = (mode === "bubble")
      ? sl.actual_bubble_toman
      : ((mode === "joint_delta") ? sl.actual_delta_toman : sl.actual_abshodeh_toman);
    if (actVal !== null && actVal !== undefined && isFinite(actVal)) {
      chips.push(
        "<span class='bs-hud-chip'><i class='bs-pill-dot' style='background:#22d3ee'></i> واقعی: <strong class='bs-cyan'>" + fmtToman(actVal, mode !== "joint_price") + " ت</strong></span>"
      );
    } else {
      chips.push("<span class='bs-hud-chip bs-amber'>در انتظار تحقق تا ساعت " + toFa(sl.target_time || "—") + "</span>");
    }

    var drawnChips = 0;
    for (var s = 0; s < list.length; s++) {
      var ser = list[s];
      if (isModelFaded(ser.id)) continue;
      var pt = sl.byModel[ser.id];
      var val = getSeriesVal(ser.id, pt, mode);
      if (val === null) continue;
      drawnChips += 1;
      chips.push(
        "<span class='bs-hud-chip'><i class='bs-pill-dot' style='background:" + esc(ser.meta.color) + "'></i> "
        + esc(ser.meta.label) + ": <strong style='color:" + esc(ser.meta.color) + "'>" + fmtToman(val, mode !== "joint_price") + " ت</strong></span>"
      );
    }
    if (drawnChips === 0) {
      chips.push("<span class='bs-hud-chip'>همه مدل‌ها محو هستند — روی نام یک مدل یا «نمایش همه» کلیک کنید.</span>");
    }
    hud.innerHTML = chips.join("");
  }

  function compBadgeClass(kind, value) {
    var key = String(value || "").toLowerCase();
    if (kind === "confluence") {
      if (key === "aligned") return "bs-comp-badge bs-comp-badge-aligned";
      if (key === "conflicted") return "bs-comp-badge bs-comp-badge-conflicted";
      return "bs-comp-badge bs-comp-badge-neutral";
    }
    if (key === "high_confidence") return "bs-comp-badge bs-comp-badge-high_conf";
    if (key === "conflict_caution" || key === "high_vol_caution") {
      return "bs-comp-badge bs-comp-badge-conflicted";
    }
    if (key === "overnight_caution") return "bs-comp-badge bs-comp-badge-caution";
    return "bs-comp-badge bs-comp-badge-normal";
  }

  function nearestZone(zones, close, wantSupport) {
    if (!zones || !zones.length) return null;
    var best = null;
    for (var i = 0; i < zones.length; i++) {
      var level = Number(zones[i].level);
      if (!isFinite(level)) continue;
      if (wantSupport) {
        if (close !== null && isFinite(close) && level > close) continue;
        if (best === null || level > Number(best.level)) best = zones[i];
      } else {
        if (close !== null && isFinite(close) && level < close) continue;
        if (best === null || level < Number(best.level)) best = zones[i];
      }
    }
    return best || zones[0];
  }

  function assetLabelFa(asset) {
    if (asset === "XAUUSD") return "اونس جهانی";
    if (asset === "HERAT_PAPER_TOMORROW") return "دلار هرات";
    if (asset === "ABSHODEH_PAPER_TOMORROW") return "طلای آب‌شده";
    return asset || "—";
  }

  function renderComplementary(doc) {
    var panel = document.getElementById("bs-complementary-panel");
    var detailsPanel = document.getElementById("bs-comp-details-panel");
    if (!panel) return;
    var comp = doc && doc.complementary_ta;
    if (!isChampionModel() || !comp || !comp.available) {
      panel.hidden = true;
      if (detailsPanel) detailsPanel.hidden = true;
      return;
    }
    panel.hidden = false;
    if (detailsPanel) detailsPanel.hidden = false;
    var updated = document.getElementById("bs-comp-updated");
    if (updated) {
      updated.textContent = comp.generated_at_jalali
        ? ("به‌روزرسانی: " + toFa(comp.generated_at_jalali))
        : ("باندل: " + (comp.bundle_id || "—"));
    }

    var jointHost = document.getElementById("bs-comp-joint-cards");
    if (jointHost) {
      var latest = comp.joint_latest || [];
      if (!latest.length) {
        jointHost.innerHTML = "<div class='bs-comp-waiting'>هنوز پیش‌بینی ترکیبی حباب و تکنیکال ثبت نشده است.</div>";
      } else {
        jointHost.innerHTML = latest.map(function (item) {
          var chg = item.joint_change_toman;
          if ((chg === null || chg === undefined) && item.joint_pred_toman !== undefined && item.origin_abshodeh_toman !== undefined) {
            chg = Number(item.joint_pred_toman) - Number(item.origin_abshodeh_toman);
          }
          var chgCls = (chg === null || chg === undefined) ? "bs-comp-delta-flat" : (chg > 0 ? "bs-comp-delta-up" : (chg < 0 ? "bs-comp-delta-dn" : "bs-comp-delta-flat"));
          var arrow = (chg === null || chg === undefined) ? "" : (chg > 0 ? "▲ " : (chg < 0 ? "▼ " : ""));
          var chgTxt = (chg === null || chg === undefined) ? "—" : (arrow + fmtToman(chg, true) + " ت");
          var taAdj = item.ta_adjustment_toman;
          if ((taAdj === null || taAdj === undefined) && item.joint_pred_toman !== undefined && item.bubble_only_pred_toman !== undefined) {
            taAdj = Number(item.joint_pred_toman) - Number(item.bubble_only_pred_toman);
          }
          var tgtTime = item.target_time ? ("تا ساعت " + toFa(item.target_time)) : (item.target_jalali ? ("تا " + toFa(item.target_jalali)) : "");
          return "<div class='bs-comp-card bs-comp-hero-card'>"
            + "<h4><span>هدف " + toFa(item.minutes) + " دقیقه (" + esc(item.horizon) + ")"
            + (item.crosses_overnight ? " <small style='color:#fbbf24'>(شبانه)</small>" : "") + "</span>"
            + (tgtTime ? ("<small style='color:#94a3b8'>" + esc(tgtTime) + "</small>") : "") + "</h4>"
            + "<div class='bs-comp-hero-top'>"
            + "<strong class='bs-comp-hero-price'>" + fmtToman(item.joint_pred_toman, false) + " ت</strong>"
            + "<span class='bs-comp-delta-pill " + chgCls + "'>" + chgTxt + "</span>"
            + "</div>"
            + (item.origin_abshodeh_toman !== undefined && item.origin_abshodeh_toman !== null
              ? ("<div class='bs-comp-row'><span>قیمت مبنای آبشده</span><strong>" + fmtToman(item.origin_abshodeh_toman, false) + " ت</strong></div>")
              : "")
            + "<div class='bs-comp-row'><span>پیش‌بینی حباب‌تنها</span><strong>" + fmtToman(item.bubble_only_pred_toman, false) + " ت</strong></div>"
            + "<div class='bs-comp-row'><span>تعدیل تکنیکال هرات</span><strong>" + (taAdj !== null && taAdj !== undefined ? (fmtToman(taAdj, true) + " ت · ") : "") + fmtBps(item.herat_rule_bps, true) + " bps</strong></div>"
            + "<div class='bs-comp-row'><span>رژیم هرات</span><strong>" + esc(item.herat_regime_fa) + "</strong></div>"
            + "<div class='bs-comp-row'><span>هم‌سویی و گیت</span><span><span class='" + compBadgeClass("confluence", item.confluence_state) + "'>" + esc(item.confluence_fa) + "</span> <span class='" + compBadgeClass("risk", item.risk_gate_status) + "'>" + esc(item.risk_gate_fa) + "</span></span></div>"
            + "<button type='button' class='bs-btn bs-comp-focus-btn' data-bs-focus-joint='" + esc(item.horizon) + "'>نمایش روی نمودار ↓</button>"
            + "</div>";
        }).join("");
      }
    }

    var assetHost = document.getElementById("bs-comp-asset-cards");
    if (assetHost) {
      var assets = comp.assets || {};
      var keys = Object.keys(assets).filter(function (key) { return key.indexOf("|1h") !== -1; });
      if (!keys.length) keys = Object.keys(assets);
      if (!keys.length) {
        assetHost.innerHTML = "<div class='bs-comp-waiting'>داده تکنیکال سه‌دارایی هنوز آماده نیست.</div>";
      } else {
        assetHost.innerHTML = keys.map(function (key) {
          var entry = assets[key] || {};
          var close = entry.latest_close;
          var support = nearestZone(entry.support_zones, close, true);
          var resistance = nearestZone(entry.resistance_zones, close, false);
          var isUsd = entry.asset === "XAUUSD";
          var fmtZone = function (zone) {
            if (!zone) return "—";
            return isUsd ? ("$" + toFa(Number(zone.level).toFixed(2))) : (fmtToman(zone.level, false) + " ت");
          };
          return "<div class='bs-comp-card'>"
            + "<h4>" + esc(assetLabelFa(entry.asset)) + " <small style='color:#94a3b8'>(" + esc(entry.timeframe || "") + ")</small></h4>"
            + "<div class='bs-comp-row'><span>رژیم HMM</span><strong>" + esc(entry.regime_fa || entry.regime || "—") + "</strong></div>"
            + "<div class='bs-comp-row'><span>نزدیک‌ترین حمایت</span><strong>" + fmtZone(support) + "</strong></div>"
            + "<div class='bs-comp-row'><span>نزدیک‌ترین مقاومت</span><strong>" + fmtZone(resistance) + "</strong></div>"
            + "<div class='bs-comp-row'><span>RSI ۱۴</span><strong>" + (entry.rsi_14 === null || entry.rsi_14 === undefined ? "—" : toFa(Number(entry.rsi_14).toFixed(1))) + "</strong></div>"
            + "</div>";
        }).join("");
      }
    }

    var scoreHost = document.getElementById("bs-comp-scoreboard");
    if (scoreHost) {
      var sb = comp.joint_scoreboard || {};
      var horizons = sb.horizons || {};
      var cards = [];
      ["60m", "240m"].forEach(function (horizon) {
        var payload = horizons[horizon] || {};
        var overall = payload.all || {};
        cards.push("<div class='bs-comp-score'>"
          + "<strong>" + esc(horizon) + " · کارنامه ۴۸ ساعته (" + toFa(overall.n || 0) + " تسویه)</strong>"
          + "<span class='bs-emerald'>خطای میانگین ترکیبی: " + (overall.joint_mae_toman === null || overall.joint_mae_toman === undefined ? "—" : fmtToman(overall.joint_mae_toman, false) + " ت") + "</span>"
          + "<span>خطای حباب‌تنها: " + (overall.bubble_mae_toman === null || overall.bubble_mae_toman === undefined ? "—" : fmtToman(overall.bubble_mae_toman, false) + " ت") + "</span>"
          + "<span>مهارت ترکیبی / حباب: " + (overall.joint_skill_pct === null || overall.joint_skill_pct === undefined ? "—" : fmtBps(overall.joint_skill_pct, true) + "٪") + " / " + (overall.bubble_skill_pct === null || overall.bubble_skill_pct === undefined ? "—" : fmtBps(overall.bubble_skill_pct, true) + "٪") + "</span>"
          + "<span>دقت جهت ترکیبی / حباب: " + (overall.joint_dir_acc === null || overall.joint_dir_acc === undefined ? "—" : fmtPct(overall.joint_dir_acc)) + " / " + (overall.bubble_dir_acc === null || overall.bubble_dir_acc === undefined ? "—" : fmtPct(overall.bubble_dir_acc)) + "</span>"
          + "</div>");
      });
      scoreHost.innerHTML = cards.join("");
    }

    var jointBody = document.getElementById("bs-joint-tbody");
    if (jointBody) {
      var points = comp.joint_points || [];
      if (!points.length) {
        jointBody.innerHTML = "<tr><td colspan='9' style='text-align:center;color:#94a3b8;'>ردیفی برای پیش‌بینی ترکیبی ثبت نشده است.</td></tr>";
      } else {
        jointBody.innerHTML = points.map(function (point) {
          var actCell = (point.actual_abshodeh_toman !== null && point.actual_abshodeh_toman !== undefined)
            ? ("<span class='bs-cyan'>" + fmtToman(point.actual_abshodeh_toman, false) + " ت</span>")
            : "<span style='color:#94a3b8'>—</span>";
          var status = point.status === "matured"
            ? ("<span class='bs-pill-matured'>تسویه‌شده" + (point.joint_dir_hit === 1 ? " · جهت درست" : "") + "</span> <small style='color:#94a3b8'>ترکیبی: " + (point.joint_err_toman === null ? "—" : fmtToman(point.joint_err_toman, true) + " ت") + " | حباب: " + (point.bubble_err_toman === null ? "—" : fmtToman(point.bubble_err_toman, true) + " ت") + "</small>")
            : "<span class='bs-pill-pending'>در انتظار تحقق</span>";
          return "<tr>"
            + "<td>" + toFa(point.origin_jalali) + "</td>"
            + "<td>" + esc(point.horizon) + "</td>"
            + "<td>" + toFa(point.target_jalali) + (point.crosses_overnight ? " <small style='color:#fbbf24'>(شبانه)</small>" : "") + "</td>"
            + "<td class='bs-amber'>" + fmtToman(point.bubble_only_pred_toman, false) + " ت</td>"
            + "<td class='bs-emerald'>" + fmtToman(point.joint_pred_toman, false) + " ت</td>"
            + "<td>" + actCell + "</td>"
            + "<td><span class='" + compBadgeClass("confluence", point.confluence_state) + "'>" + esc(point.confluence_fa) + "</span></td>"
            + "<td><span class='" + compBadgeClass("risk", point.risk_gate_status) + "'>" + esc(point.risk_gate_fa) + "</span></td>"
            + "<td>" + status + "</td>"
            + "</tr>";
        }).join("");
      }
    }
  }


  function renderUpcomingStrip(doc) {
    var host = document.getElementById("bs-upcoming-strip");
    if (!host) return;
    var comp = doc && doc.complementary_ta;
    var byH = (comp && comp.available && comp.joint_series_by_horizon) ? comp.joint_series_by_horizon : null;
    var isJoint = isChampionModel() && Boolean(byH && Array.isArray(byH[state.horizon]) && byH[state.horizon].length);
    var src = isJoint ? byH[state.horizon] : ((doc && doc.points) ? doc.points : []);
    var pending = src.filter(function (p) { return p && p.status === "pending"; });
    if (!pending.length) {
      host.hidden = true;
      host.innerHTML = "";
      return;
    }
    var picks = [];
    if (pending.length <= 6) {
      picks = pending.slice();
    } else {
      var seenIdx = {};
      for (var s = 0; s < 6; s++) {
        var pos = Math.round((s * (pending.length - 1)) / 5);
        if (!seenIdx[pos]) {
          seenIdx[pos] = true;
          picks.push(pending[pos]);
        }
      }
    }
    host.hidden = false;
    host.innerHTML = ""
      + "<div class='bs-upcoming-head'>"
      + "<span><strong>پیش‌بینی‌های پیشِ رو در بازه‌های مشخص</strong> (" + esc(state.horizon) + (isJoint ? " · ترکیبی + حباب" : (" · " + esc(modelLabelFa(state.model)))) + ")</span>"
      + "<span>روی هر کارت کلیک یا هاور کنید تا روی نمودار علامت بخورد</span>"
      + "</div>"
      + "<div class='bs-upcoming-row'>"
      + picks.map(function (item) {
        var tgtTime = item.target_time ? toFa(item.target_time) : toFa(item.target_jalali || "—");
        var price = isJoint ? item.joint_pred_toman : item.pred_abshodeh_toman;
        var chg = isJoint
          ? ((item.joint_change_toman !== null && item.joint_change_toman !== undefined) ? Number(item.joint_change_toman) : (Number(item.joint_pred_toman) - Number(item.origin_abshodeh_toman)))
          : Number(item.pred_change_toman);
        var bChg = isJoint
          ? ((item.bubble_change_toman !== null && item.bubble_change_toman !== undefined) ? Number(item.bubble_change_toman) : (Number(item.bubble_only_pred_toman) - Number(item.origin_abshodeh_toman)))
          : null;
        var chgCls = chg > 0 ? "bs-pos" : (chg < 0 ? "bs-neg" : "bs-amber");
        var arrow = chg > 0 ? "▲ " : (chg < 0 ? "▼ " : "");
        return "<button type='button' class='bs-upcoming-pill' data-bs-upcoming-epoch='" + esc(item.target_epoch) + "'>"
          + "<span class='bs-upcoming-pill-top'><span>ساعت " + tgtTime + (item.crosses_overnight ? " <small style='color:#fbbf24'>(شبانه)</small>" : "") + "</span>"
          + (isJoint && item.confluence_fa ? ("<small>" + esc(item.confluence_fa.split(" ")[0]) + "</small>") : "") + "</span>"
          + "<strong class='bs-upcoming-pill-price'>" + fmtToman(price, false) + " ت</strong>"
          + "<span class='bs-upcoming-pill-sub'><span class='" + chgCls + "'>" + arrow + fmtToman(chg, true) + " ت</span>"
          + (bChg !== null ? ("<span>حباب: " + fmtToman(bChg, true) + " ت</span>") : "") + "</span>"
          + "</button>";
      }).join("")
      + "</div>";
  }

  function renderTablesAndKpis() {
    var doc = state.doc;
    if (!doc) return;
    var headingEl = document.getElementById("bs-timeline-heading");
    if (headingEl) {
      var hoursNow = Number(doc.hours || state.hours || 48);
      if (hoursNow === 24) {
        headingEl.textContent = "تایم‌لاین ۲۴ ساعته: حباب پیش‌بینی‌شده در برابر حباب واقعی همان زمان";
      } else if (hoursNow === 168) {
        headingEl.textContent = "تایم‌لاین ۷ روزه: حباب پیش‌بینی‌شده در برابر حباب واقعی همان زمان";
      } else {
        headingEl.textContent = "تایم‌لاین ۲ روزه (۴۸ ساعت): حباب پیش‌بینی‌شده در برابر حباب واقعی همان زمان";
      }
    }
    renderChartLegend();
    renderModelPills();
    renderComplementary(doc);
    renderUpcomingStrip(doc);
    var sum = doc.summary || {};
    var bundlePill = document.getElementById("bs-bundle-pill");
    var promoPill = document.getElementById("bs-promo-pill");
    var syncPill = document.getElementById("bs-sync-pill");
    if (bundlePill) bundlePill.textContent = "باندل فعال: " + (doc.bundle_id || "—");
    var promoStatus = (doc.promotion_readiness && doc.promotion_readiness.status) || "COLLECTING";
    if (promoPill) {
      promoPill.textContent = promoStatus === "PASS"
        ? "ارزیابی زنده: تاییدشده (PASS)"
        : ("جمع‌آوری کارنامه زنده: " + toFa(doc.distinct_tehran_days || 0) + "/۷ روز");
    }
    var lr = doc.latest_run || {};
    if (syncPill) {
      syncPill.textContent = lr.finished_tehran_jalali
        ? ("آخرین تیک: " + toFa(lr.finished_tehran_jalali))
        : "آخرین تیک: —";
    }

    var latestPt = sum.latest_point || null;
    var kNow = document.getElementById("bs-kpi-now");
    var kNowSub = document.getElementById("bs-kpi-now-sub");
    if (kNow && kNowSub) {
      if (latestPt) {
        kNow.textContent = fmtToman(latestPt.origin_bubble_toman, true) + " ت";
        kNowSub.textContent = fmtBps(latestPt.origin_bubble_bps, true) + " bps · آبشده: " + fmtToman(latestPt.origin_abshodeh_toman, false) + " ت (" + toFa(latestPt.origin_time) + ")";
      } else {
        kNow.textContent = "—";
        kNowSub.textContent = "داده ثبت نشده است";
      }
    }

    var kPred = document.getElementById("bs-kpi-pred");
    var kPredSub = document.getElementById("bs-kpi-pred-sub");
    if (kPred && kPredSub) {
      if (latestPt) {
        kPred.textContent = fmtToman(latestPt.pred_bubble_toman, true) + " ت";
        kPredSub.textContent = "برای ساعت " + toFa(latestPt.target_time) + " · تغییر: " + fmtToman(latestPt.pred_change_toman, true) + " ت (±" + fmtToman(latestPt.sigma_toman, false) + " ت)";
      } else {
        kPred.textContent = "—";
        kPredSub.textContent = "—";
      }
    }

    var kMae = document.getElementById("bs-kpi-mae");
    var kMaeSub = document.getElementById("bs-kpi-mae-sub");
    if (kMae && kMaeSub) {
      if (sum.mae_toman !== null && sum.mae_toman !== undefined) {
        kMae.textContent = fmtToman(sum.mae_toman, false) + " ت";
        var skStr = (sum.skill_pct !== null && sum.skill_pct !== undefined) ? ((sum.skill_pct >= 0 ? "+" : "−") + toFa(Math.abs(sum.skill_pct).toFixed(1)) + "٪") : "—";
        var dirStr = (sum.dir_acc !== null && sum.dir_acc !== undefined) ? fmtPct(sum.dir_acc) : "—";
        kMaeSub.textContent = "مهارت: " + skStr + " · دقت جهت: " + dirStr + " (در " + toFa(sum.matured_count) + " نقطه)";
      } else {
        kMae.textContent = "در انتظار تسویه";
        kMaeSub.textContent = "به محض رسیدن زمان هدف اولین خطا محاسبه می‌شود.";
      }
    }

    var kCov = document.getElementById("bs-kpi-cov");
    var kCovSub = document.getElementById("bs-kpi-cov-sub");
    if (kCov && kCovSub) {
      kCov.textContent = toFa(sum.matured_count || 0) + " تسویه / " + toFa(sum.pending_count || 0) + " در انتظار";
      kCovSub.textContent = sum.first_origin_jalali
        ? ("پوشش فعلی: " + toFa(sum.span_hours || 0) + " ساعت از " + toFa(doc.hours) + " ساعت (پنجره غلتان تا ۲ روز)")
        : "پنجره تایم‌لاین ۴۸ ساعته آماده ثبت داده‌هاست.";
    }

    var tbody = document.getElementById("bs-timeline-tbody");
    if (tbody) {
      var pts = (doc.points || []).slice().reverse().filter(function (p) {
        return state.filter === "all" || p.status === state.filter;
      });
      if (!pts.length) {
        tbody.innerHTML = "<tr><td colspan='7' style='text-align:center;color:#94a3b8;'>ردیفی برای نمایش در این فیلتر وجود ندارد.</td></tr>";
      } else {
        var rowsHtml = [];
        for (var i = 0; i < pts.length; i++) {
          var p = pts[i];
          var abCell = p.target_abshodeh_toman !== null
            ? (fmtToman(p.target_abshodeh_toman, false) + " ت")
            : ("<span style='color:#94a3b8'>ثبت: " + fmtToman(p.origin_abshodeh_toman, false) + " ت</span>");
          var predCell = "<span class='bs-amber'>" + fmtToman(p.pred_bubble_toman, true) + " ت</span> <small style='color:#94a3b8'>(" + fmtBps(p.pred_final_bps, true) + " bps)</small>";
          var actCell = p.actual_bubble_toman !== null
            ? ("<span class='bs-cyan'>" + fmtToman(p.actual_bubble_toman, true) + " ت</span> <small style='color:#94a3b8'>(" + fmtBps(p.actual_final_bps, true) + " bps)</small>")
            : "<span style='color:#94a3b8'>در انتظار تحقق</span>";
          var errCell = p.error_toman !== null
            ? ("<span class='" + (Math.abs(p.error_toman) <= p.sigma_toman ? "bs-pos" : "bs-neg") + "'>" + fmtToman(p.error_toman, true) + " ت</span>")
            : "—";
          var stCell = p.status === "matured"
            ? ("<span class='bs-pill-matured'>" + (p.dir_hit === 1 ? "جهت درست · " : "") + esc(p.actual_state_fa || "تسویه‌شده") + "</span>")
            : ("<span class='bs-pill-pending'>در انتظار · " + esc(p.predicted_state_fa) + "</span>");
          rowsHtml.push(
            "<tr>"
            + "<td>" + toFa(p.target_jalali) + (p.crosses_overnight ? " <small style='color:#fbbf24'>(شبانه)</small>" : "") + "</td>"
            + "<td>" + toFa(p.origin_jalali) + "</td>"
            + "<td>" + abCell + "</td>"
            + "<td>" + predCell + "</td>"
            + "<td>" + actCell + "</td>"
            + "<td>" + errCell + "</td>"
            + "<td>" + stCell + "</td>"
            + "</tr>"
          );
        }
        tbody.innerHTML = rowsHtml.join("");
      }
    }

    var hbody = document.getElementById("bs-horizons-tbody");
    if (hbody) {
      var lhs = doc.latest_horizons || [];
      if (!lhs.length) {
        hbody.innerHTML = "<tr><td colspan='6' style='text-align:center;color:#94a3b8;'>—</td></tr>";
      } else {
        var hRows = [];
        for (var q = 0; q < lhs.length; q++) {
          var lh = lhs[q];
          var chCls = lh.pred_change_toman >= 0 ? "bs-pos" : "bs-neg";
          var hasOff = lh.offer_seq_pred_bubble_toman !== null && lh.offer_seq_pred_bubble_toman !== undefined;
          var offCls = (hasOff && lh.offer_seq_pred_change_toman >= 0) ? "bs-pos" : "bs-neg";
          var offCell = hasOff
            ? ("<span class='bs-amber'>" + fmtToman(lh.offer_seq_pred_bubble_toman, true) + " ت</span> <small class='" + offCls + "'>(" + fmtToman(lh.offer_seq_pred_change_toman, true) + " ت)</small>")
            : "<span style='color:#94a3b8'>—</span>";
          hRows.push(
            "<tr>"
            + "<td><strong>" + toFa(lh.minutes) + " دقیقه</strong>" + (lh.crosses_overnight ? " <small style='color:#fbbf24'>(شبانه)</small>" : "") + "</td>"
            + "<td>" + toFa(lh.target_time) + "</td>"
            + "<td class='bs-amber'>" + fmtToman(lh.pred_bubble_toman, true) + " ت</td>"
            + "<td class='" + chCls + "'>" + fmtToman(lh.pred_change_toman, true) + " ت</td>"
            + "<td>" + offCell + "</td>"
            + "<td>" + esc(lh.predicted_state_fa) + " (" + fmtPct(lh.prob_toward_parity) + ")</td>"
            + "</tr>"
          );
        }
        hbody.innerHTML = hRows.join("");
      }
    }
  }

  async function loadTimeline() {
    var studio = document.getElementById("bubble-shadow-studio");
    if (!studio) return;
    var base = studio.getAttribute("data-bubble-shadow-data-path") || "/bubble-shadow/data.json";
    var url = base
      + "?horizon=" + encodeURIComponent(state.horizon)
      + "&hours=" + encodeURIComponent(String(state.hours))
      + "&model=" + encodeURIComponent(state.model);
    try {
      var res = await fetch(url, { cache: "no-store" });
      if (!res.ok) return;
      state.doc = await res.json();
      state.hoverIdx = -1;
      renderTablesAndKpis();
      drawChart();
      renderPodChartPanel();
      renderPodV3ChartPanel();
      renderPodV32ChartPanel();
    } catch (_) {}
  }

  function bindControls() {
    var mBtns = document.getElementById("bs-chart-mode-btns");
    if (mBtns) {
      mBtns.addEventListener("click", function (ev) {
        var btn = ev.target.closest("[data-bs-chart-mode]");
        if (!btn) return;
        state.chartMode = btn.getAttribute("data-bs-chart-mode") || "joint_price";
        state.hoverIdx = -1;
        renderHud(-1);
        syncChartModeButtons();
        drawChart();
      });
    }
    var jCards = document.getElementById("bs-comp-joint-cards");
    if (jCards) {
      jCards.addEventListener("click", function (ev) {
        var btn = ev.target.closest("[data-bs-focus-joint]");
        if (!btn) return;
        var targetH = btn.getAttribute("data-bs-focus-joint") || "60m";
        state.horizon = targetH;
        state.chartMode = "joint_price";
        state.fadedModels.joint_ta = false;
        state.hoverIdx = -1;
        renderHud(-1);
        syncHorizonButtons(targetH);
        syncChartModeButtons();
        loadTimeline();
        var wrap = document.getElementById("bs-canvas-wrap");
        if (wrap && typeof wrap.scrollIntoView === "function") {
          wrap.scrollIntoView({ behavior: "smooth", block: "center" });
        }
      });
    }
    var hBtns = document.getElementById("bs-horizon-btns");
    if (hBtns) {
      hBtns.addEventListener("click", function (ev) {
        var btn = ev.target.closest("[data-bs-horizon]");
        if (!btn) return;
        state.horizon = btn.getAttribute("data-bs-horizon") || "60m";
        if (state.horizon === "30m" || state.horizon === "60m" || state.horizon === "240m") {
          podState.horizon = state.horizon;
          podV3State.horizon = state.horizon;
          podV32State.horizon = state.horizon;
        }
        syncHorizonButtons(state.horizon);
        loadTimeline();
      });
    }
    var hrBtns = document.getElementById("bs-hours-btns");
    if (hrBtns) {
      hrBtns.addEventListener("click", function (ev) {
        var btn = ev.target.closest("[data-bs-hours]");
        if (!btn) return;
        state.hours = Number(btn.getAttribute("data-bs-hours") || 48);
        hrBtns.querySelectorAll("[data-bs-hours]").forEach(function (b) {
          b.classList.toggle("is-active", b === btn);
        });
        loadTimeline();
      });
    }
    var fBtns = document.getElementById("bs-filter-btns");
    if (fBtns) {
      fBtns.addEventListener("click", function (ev) {
        var btn = ev.target.closest("[data-bs-filter]");
        if (!btn) return;
        state.filter = btn.getAttribute("data-bs-filter") || "all";
        fBtns.querySelectorAll("[data-bs-filter]").forEach(function (b) {
          b.classList.toggle("is-active", b === btn);
        });
        renderTablesAndKpis();
      });
    }
    var mSel = document.getElementById("bs-model-select");
    if (mSel) {
      mSel.addEventListener("change", function () {
        state.model = mSel.value || "regime_ensemble_v2";
        state.fadedModels[state.model] = false;
        syncChartModeButtons();
        loadTimeline();
      });
    }
    var pillsHost = document.getElementById("bs-model-pills");
    if (pillsHost) {
      pillsHost.addEventListener("click", function (ev) {
        var btn = ev.target.closest("[data-bs-toggle-model]");
        if (!btn) return;
        var mId = btn.getAttribute("data-bs-toggle-model");
        if (!mId) return;
        state.fadedModels[mId] = !isModelFaded(mId);
        renderModelPills();
        drawChart();
      });
    }
    var fadeBtns = document.getElementById("bs-fade-mode-btns");
    if (fadeBtns) {
      fadeBtns.addEventListener("click", function (ev) {
        var btn = ev.target.closest("[data-bs-fade-mode]");
        if (!btn) return;
        state.fadeMode = btn.getAttribute("data-bs-fade-mode") || "hide";
        renderModelPills();
        drawChart();
      });
    }
    var presetBtns = document.getElementById("bs-series-preset-btns");
    if (presetBtns) {
      presetBtns.addEventListener("click", function (ev) {
        var btn = ev.target.closest("[data-bs-series-preset]");
        if (!btn) return;
        var preset = btn.getAttribute("data-bs-series-preset") || "all";
        var list = getAvailableSeries(state.doc, state.chartMode);
        for (var pi = 0; pi < list.length; pi++) {
          var sid = list[pi].id;
          if (preset === "all") {
            state.fadedModels[sid] = false;
          } else if (preset === "only_primary") {
            state.fadedModels[sid] = (sid !== state.model);
          } else if (preset === "only_actual") {
            state.fadedModels[sid] = true;
          }
        }
        renderModelPills();
        drawChart();
      });
    }
    var rBtn = document.getElementById("bs-refresh-btn");
    if (rBtn) rBtn.addEventListener("click", loadTimeline);

    var canvas = document.getElementById("bs-timeline-canvas");
    if (canvas) {
      canvas.addEventListener("mousemove", function (ev) {
        if (!state.coords.length) return;
        var rect = canvas.getBoundingClientRect();
        var mx = ev.clientX - rect.left;
        var best = -1;
        var bestDist = Infinity;
        for (var i = 0; i < state.coords.length; i++) {
          var dist = Math.abs(state.coords[i].x - mx);
          if (dist < bestDist) {
            bestDist = dist;
            best = i;
          }
        }
        if (best !== state.hoverIdx) {
          state.hoverIdx = best;
          drawChart();
          renderHud(best);
        }
      });
      canvas.addEventListener("mouseleave", function () {
        state.hoverIdx = -1;
        drawChart();
      });
    }
    var upStrip = document.getElementById("bs-upcoming-strip");
    if (upStrip) {
      var focusUpcomingEpoch = function (ev) {
        var card = ev.target.closest("[data-bs-upcoming-epoch]");
        if (!card || !state.coords.length) return;
        var tgtEp = Number(card.getAttribute("data-bs-upcoming-epoch"));
        var found = -1;
        for (var ui = 0; ui < state.coords.length; ui++) {
          if (Number(state.coords[ui].pt.target_epoch) === tgtEp) {
            found = ui;
            break;
          }
        }
        if (found >= 0 && found !== state.hoverIdx) {
          state.hoverIdx = found;
          upStrip.querySelectorAll("[data-bs-upcoming-epoch]").forEach(function (node) {
            node.classList.toggle("is-hover", node === card);
          });
          drawChart();
        }
      };
      upStrip.addEventListener("mouseover", focusUpcomingEpoch);
      upStrip.addEventListener("click", focusUpcomingEpoch);
      upStrip.addEventListener("mouseleave", function () {
        state.hoverIdx = -1;
        upStrip.querySelectorAll("[data-bs-upcoming-epoch]").forEach(function (node) {
          node.classList.remove("is-hover");
        });
        drawChart();
      });
    }
    window.addEventListener("resize", function () {
      if (state.booted && panelVisible()) {
        drawChart();
        drawPodChart();
        drawPodV3Chart();
        drawPodV32Chart();
      }
    });

    var podHBtns = document.getElementById("bs-pod-horizon-btns");
    if (podHBtns) {
      podHBtns.addEventListener("click", function (ev) {
        var btn = ev.target.closest("[data-bs-pod-horizon]");
        if (!btn) return;
        podState.horizon = btn.getAttribute("data-bs-pod-horizon") || "60m";
        podState.hoverIdx = -1;
        drawPodChart();
      });
    }
    var podMBtns = document.getElementById("bs-pod-mode-btns");
    if (podMBtns) {
      podMBtns.addEventListener("click", function (ev) {
        var btn = ev.target.closest("[data-bs-pod-mode]");
        if (!btn) return;
        podState.mode = btn.getAttribute("data-bs-pod-mode") || "price";
        podState.hoverIdx = -1;
        drawPodChart();
      });
    }
    var podPills = document.getElementById("bs-pod-model-pills");
    if (podPills) {
      podPills.addEventListener("click", function (ev) {
        var btn = ev.target.closest("[data-bs-toggle-pod]");
        if (!btn) return;
        var pid = btn.getAttribute("data-bs-toggle-pod");
        if (!pid) return;
        podState.faded[pid] = !isPodFaded(pid);
        drawPodChart();
      });
    }
    var podFBtns = document.getElementById("bs-pod-fade-mode-btns");
    if (podFBtns) {
      podFBtns.addEventListener("click", function (ev) {
        var btn = ev.target.closest("[data-bs-pod-fade]");
        if (!btn) return;
        podState.fadeMode = btn.getAttribute("data-bs-pod-fade") || "hide";
        drawPodChart();
      });
    }
    var podPresets = document.getElementById("bs-pod-preset-btns");
    if (podPresets) {
      podPresets.addEventListener("click", function (ev) {
        var btn = ev.target.closest("[data-bs-pod-preset]");
        if (!btn) return;
        var preset = btn.getAttribute("data-bs-pod-preset") || "specialists";
        var list = podState.seriesList || getAvailablePodSeries(getPodHorizonBlock());
        for (var i = 0; i < list.length; i++) {
          var sid = list[i].id;
          if (preset === "all") podState.faded[sid] = false;
          else if (preset === "only_meta") podState.faded[sid] = (sid !== "pod_v2_meta");
          else if (preset === "ab_news") podState.faded[sid] = !POD_AB_NEWS_IDS[sid];
          else if (preset === "paths") podState.faded[sid] = !POD_PATH_IDS[sid];
          else podState.faded[sid] = !POD_SPECIALIST_IDS[sid];
        }
        drawPodChart();
      });
    }
    var podCanvas = document.getElementById("bs-pod-timeline-canvas");
    if (podCanvas) {
      podCanvas.addEventListener("mousemove", function (ev) {
        if (!podState.coords.length) return;
        var rect = podCanvas.getBoundingClientRect();
        var mx = ev.clientX - rect.left;
        var best = -1;
        var bestDist = Infinity;
        for (var i = 0; i < podState.coords.length; i++) {
          var dist = Math.abs(podState.coords[i].x - mx);
          if (dist < bestDist) { bestDist = dist; best = i; }
        }
        if (best !== podState.hoverIdx) {
          podState.hoverIdx = best;
          drawPodChart();
        }
      });
      podCanvas.addEventListener("mouseleave", function () {
        podState.hoverIdx = -1;
        drawPodChart();
      });
    }

    var podV3HBtns = document.getElementById("bs-pod-v3-horizon-btns");
    if (podV3HBtns) {
      podV3HBtns.addEventListener("click", function (ev) {
        var btn = ev.target.closest("[data-bs-pod-v3-horizon]");
        if (!btn) return;
        podV3State.horizon = btn.getAttribute("data-bs-pod-v3-horizon") || "60m";
        podV3State.hoverIdx = -1;
        drawPodV3Chart();
      });
    }
    var podV3MBtns = document.getElementById("bs-pod-v3-mode-btns");
    if (podV3MBtns) {
      podV3MBtns.addEventListener("click", function (ev) {
        var btn = ev.target.closest("[data-bs-pod-v3-mode]");
        if (!btn) return;
        podV3State.mode = btn.getAttribute("data-bs-pod-v3-mode") || "price";
        podV3State.hoverIdx = -1;
        drawPodV3Chart();
      });
    }
    var podV3Pills = document.getElementById("bs-pod-v3-model-pills");
    if (podV3Pills) {
      podV3Pills.addEventListener("click", function (ev) {
        var btn = ev.target.closest("[data-bs-toggle-pod-v3]");
        if (!btn) return;
        var pid = btn.getAttribute("data-bs-toggle-pod-v3");
        if (!pid) return;
        podV3State.faded[pid] = !isPodV3Faded(pid);
        drawPodV3Chart();
      });
    }
    var podV3FBtns = document.getElementById("bs-pod-v3-fade-mode-btns");
    if (podV3FBtns) {
      podV3FBtns.addEventListener("click", function (ev) {
        var btn = ev.target.closest("[data-bs-pod-v3-fade]");
        if (!btn) return;
        podV3State.fadeMode = btn.getAttribute("data-bs-pod-v3-fade") || "hide";
        drawPodV3Chart();
      });
    }
    var podV3Presets = document.getElementById("bs-pod-v3-preset-btns");
    if (podV3Presets) {
      podV3Presets.addEventListener("click", function (ev) {
        var btn = ev.target.closest("[data-bs-pod-v3-preset]");
        if (!btn) return;
        var preset = btn.getAttribute("data-bs-pod-v3-preset") || "core_desks";
        var list = podV3State.seriesList || getAvailablePodV3Series(getPodV3HorizonBlock());
        for (var i = 0; i < list.length; i++) {
          var sid = list[i].id;
          if (preset === "all") podV3State.faded[sid] = false;
          else if (preset === "only_v3") podV3State.faded[sid] = (sid !== "quant_core_4a");
          else if (preset === "vs_v2_p2") podV3State.faded[sid] = !POD_V3_VS_V2_P2_IDS[sid];
          else if (preset === "committee_4b") podV3State.faded[sid] = !POD_V3_COMMITTEE_IDS[sid];
          else podV3State.faded[sid] = !POD_V3_CORE_DESKS_IDS[sid];
        }
        drawPodV3Chart();
      });
    }
    var podV3Canvas = document.getElementById("bs-pod-v3-timeline-canvas");
    if (podV3Canvas) {
      podV3Canvas.addEventListener("mousemove", function (ev) {
        if (!podV3State.coords.length) return;
        var rect = podV3Canvas.getBoundingClientRect();
        var mx = ev.clientX - rect.left;
        var best = -1;
        var bestDist = Infinity;
        for (var i = 0; i < podV3State.coords.length; i++) {
          var dist = Math.abs(podV3State.coords[i].x - mx);
          if (dist < bestDist) { bestDist = dist; best = i; }
        }
        if (best !== podV3State.hoverIdx) {
          podV3State.hoverIdx = best;
          drawPodV3Chart();
        }
      });
      podV3Canvas.addEventListener("mouseleave", function () {
        podV3State.hoverIdx = -1;
        drawPodV3Chart();
      });
    }

    var podV32HBtns = document.getElementById("bs-pod-v32-horizon-btns");
    if (podV32HBtns) {
      podV32HBtns.addEventListener("click", function (ev) {
        var btn = ev.target.closest("[data-bs-pod-v32-horizon]");
        if (!btn) return;
        podV32State.horizon = btn.getAttribute("data-bs-pod-v32-horizon") || "60m";
        podV32State.hoverIdx = -1;
        drawPodV32Chart();
      });
    }
    var podV32MBtns = document.getElementById("bs-pod-v32-mode-btns");
    if (podV32MBtns) {
      podV32MBtns.addEventListener("click", function (ev) {
        var btn = ev.target.closest("[data-bs-pod-v32-mode]");
        if (!btn) return;
        podV32State.mode = btn.getAttribute("data-bs-pod-v32-mode") || "price";
        podV32State.hoverIdx = -1;
        drawPodV32Chart();
      });
    }
    var podV32Pills = document.getElementById("bs-pod-v32-model-pills");
    if (podV32Pills) {
      podV32Pills.addEventListener("click", function (ev) {
        var btn = ev.target.closest("[data-bs-toggle-pod-v32]");
        if (!btn) return;
        var pid = btn.getAttribute("data-bs-toggle-pod-v32");
        if (!pid) return;
        podV32State.faded[pid] = !isPodV32Faded(pid);
        drawPodV32Chart();
      });
    }
    var podV32FBtns = document.getElementById("bs-pod-v32-fade-mode-btns");
    if (podV32FBtns) {
      podV32FBtns.addEventListener("click", function (ev) {
        var btn = ev.target.closest("[data-bs-pod-v32-fade]");
        if (!btn) return;
        podV32State.fadeMode = btn.getAttribute("data-bs-pod-v32-fade") || "hide";
        drawPodV32Chart();
      });
    }
    var podV32Presets = document.getElementById("bs-pod-v32-preset-btns");
    if (podV32Presets) {
      podV32Presets.addEventListener("click", function (ev) {
        var btn = ev.target.closest("[data-bs-pod-v32-preset]");
        if (!btn) return;
        var preset = btn.getAttribute("data-bs-pod-v32-preset") || "v32_vs_baselines";
        var list = podV32State.seriesList || getAvailablePodV32Series(getPodV32HorizonBlock());
        for (var i = 0; i < list.length; i++) {
          var sid = list[i].id;
          if (preset === "all") podV32State.faded[sid] = false;
          else if (preset === "only_v32") podV32State.faded[sid] = (sid !== "V3.2");
          else if (preset === "ablations") podV32State.faded[sid] = !POD_V32_ABLATIONS_IDS[sid];
          else podV32State.faded[sid] = !POD_V32_VS_BASELINES_IDS[sid];
        }
        drawPodV32Chart();
      });
    }
    var podV32Canvas = document.getElementById("bs-pod-v32-timeline-canvas");
    if (podV32Canvas) {
      podV32Canvas.addEventListener("mousemove", function (ev) {
        if (!podV32State.coords.length) return;
        var rect = podV32Canvas.getBoundingClientRect();
        var mx = ev.clientX - rect.left;
        var best = -1;
        var bestDist = Infinity;
        for (var i = 0; i < podV32State.coords.length; i++) {
          var dist = Math.abs(podV32State.coords[i].x - mx);
          if (dist < bestDist) { bestDist = dist; best = i; }
        }
        if (best !== podV32State.hoverIdx) {
          podV32State.hoverIdx = best;
          drawPodV32Chart();
        }
      });
      podV32Canvas.addEventListener("mouseleave", function () {
        podV32State.hoverIdx = -1;
        drawPodV32Chart();
      });
    }
  }

  function boot() {
    if (!state.booted) {
      state.booted = true;
      syncHorizonButtons(state.horizon);
      syncChartModeButtons();
      bindControls();
    }
    loadTimeline();
    if (!state.timerId) {
      state.timerId = window.setInterval(function () {
        if (panelVisible()) loadTimeline();
      }, 30000);
    }
  }

  function maybeBoot() {
    var studio = document.getElementById("bubble-shadow-studio");
    if (!studio) return;
    var autostart = studio.getAttribute("data-bubble-shadow-autostart") === "1";
    if (autostart || window.location.hash === "#bubble-shadow" || panelVisible()) boot();
  }

  document.addEventListener("click", function (event) {
    if (!(event.target instanceof Element)) return;
    var tab = event.target.closest("[data-workspace-tab=\"bubble-shadow\"]");
    if (!tab) return;
    var panel = document.getElementById("workspace-panel-bubble-shadow");
    if (panel) panel.hidden = false;
    boot();
  });

  window.addEventListener("hashchange", maybeBoot);
  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", maybeBoot);
  } else {
    maybeBoot();
  }
})();
"""


HERAT_GOLD_CHARTS_JS = r"""/* Stage 9 - dependency-free HTML5 canvas chart studio, Pro workspace. */
(function () {
  "use strict";

  if (window.__heratGoldChartsBooted) return;
  window.__heratGoldChartsBooted = true;

  var POLL_MS = 15000;
  var MIN_BARS = 15;
  var CLIENT_CACHE_MS = 12000;
  var PREFS_KEY = "herat_gold_charts_prefs_v2";
  var HLINES_KEY = "herat_gold_charts_hlines_v1";
  var FA_DIGITS = ["۰", "۱", "۲", "۳", "۴", "۵", "۶", "۷", "۸", "۹"];

  var THEMES = {
    classic: {
      bg: "#0b1426", grid: "rgba(148, 163, 184, 0.14)",
      gridSoft: "rgba(148, 163, 184, 0.08)", axis: "#94a3b8",
      up: "#10b981", down: "#f43f5e", ema20: "#38bdf8", ema50: "#fbbf24",
      ema200: "#c084fc", sma20: "#f472b6", vwap: "#22d3ee",
      bb: "rgba(56, 189, 248, 0.85)", rsi: "#a78bfa", macd: "#38bdf8",
      signal: "#fbbf24", forecast: "#f472b6", crosshair: "rgba(226, 232, 240, 0.55)",
      gold: "#fbbf24", panel: "rgba(15, 23, 42, 0.82)"
    },
    gold_cyan: {
      bg: "#0a1220", grid: "rgba(250, 204, 21, 0.12)",
      gridSoft: "rgba(34, 211, 238, 0.08)", axis: "#cbd5e1",
      up: "#22d3ee", down: "#fb7185", ema20: "#facc15", ema50: "#22d3ee",
      ema200: "#a78bfa", sma20: "#fb7185", vwap: "#34d399",
      bb: "rgba(250, 204, 21, 0.8)", rsi: "#facc15", macd: "#22d3ee",
      signal: "#fb7185", forecast: "#e879f9", crosshair: "rgba(250, 250, 250, 0.6)",
      gold: "#facc15", panel: "rgba(10, 18, 32, 0.86)"
    },
    contrast: {
      bg: "#05070d", grid: "rgba(255, 255, 255, 0.2)",
      gridSoft: "rgba(255, 255, 255, 0.12)", axis: "#f8fafc",
      up: "#00e676", down: "#ff1744", ema20: "#00b0ff", ema50: "#ffea00",
      ema200: "#e040fb", sma20: "#ff9100", vwap: "#00e5ff",
      bb: "rgba(0, 176, 255, 0.9)", rsi: "#ffea00", macd: "#00b0ff",
      signal: "#ff9100", forecast: "#e040fb", crosshair: "rgba(255, 255, 255, 0.7)",
      gold: "#ffea00", panel: "rgba(5, 7, 13, 0.9)"
    }
  };

  var OVERLAY_COLORS = {
    abshodeh: "#a78bfa", herat: "#22d3ee",
    compare: { abshodeh: "#f59e0b", herat: "#06b6d4", xauusd: "#10b981" }
  };

  var state = {
    started: false,
    loading: false,
    timer: null,
    paused: false,
    layout: "dual",
    tf: "5m",
    range: "3d",
    style: "candle",
    scale: "linear",
    tool: "pan",
    ind: {
      ema: true, ema200: false, vwap: false, bb: false,
      rsi: false, macd: false, volume: true, overlay: true, forecast: true
    },
    series: { abshodeh: "ABSHODEH_PAPER_TOMORROW", herat: "HERAT_PAPER_TOMORROW" },
    overlay: { abshodeh: "PARITY_ABSHODEH", herat: "USDT_IRT" },
    data: { abshodeh: null, herat: null, xauusd: null, forecast_points: [] },
    views: {},
    hlines: {},
    prefs: {
      theme: "classic", height: 420,
      grid: true, volSplit: false, syncCrosshair: true, lastLine: true
    },
    hoverTime: null,
    hoverKind: null,
    drag: null,
    ruler: null,
    requestSeq: 0,
    controller: null,
    clientCache: {},
    taSrEnabled: false,
    taSrCache: {},
    rafPending: false
  };
  window.__heratGoldChartsState = state;

  function theme() {
    return THEMES[state.prefs.theme] || THEMES.classic;
  }

  function clamp(value, minimum, maximum) {
    if (!isFinite(value)) return minimum;
    if (value < minimum) return minimum;
    if (value > maximum) return maximum;
    return value;
  }

  function faDigits(text) {
    return String(text).replace(/[0-9]/g, function (digit) {
      return FA_DIGITS[Number(digit)];
    });
  }

  function escapeHtml(value) {
    return String(value === null || value === undefined ? "" : value)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  function formatNumber(value, decimals) {
    if (value === null || value === undefined || !isFinite(Number(value))) return "—";
    var digits = decimals === undefined ? 2 : decimals;
    var parts = Number(value).toFixed(digits).split(".");
    parts[0] = parts[0].replace(/\B(?=(\d{3})+(?!\d))/g, ",");
    return faDigits(parts.join("."));
  }

  function unitOf(model) {
    return (model && model.doc && model.doc.series && model.doc.series.unit) || "";
  }

  function formatFullPrice(value, unit) {
    if (value === null || value === undefined || !isFinite(Number(value))) return "—";
    if (unit === "USD_PER_TROY_OUNCE") return formatNumber(value, 2);
    return formatNumber(value, 0);
  }

  function formatAxisPrice(value, unit) {
    if (value === null || value === undefined || !isFinite(Number(value))) return "—";
    var number = Number(value);
    if (unit === "USD_PER_TROY_OUNCE") return formatNumber(number, 2);
    if (Math.abs(number) >= 1000000000) {
      return formatNumber(number / 1000000000, 2) + " میلیارد";
    }
    if (Math.abs(number) >= 1000000) return formatNumber(number / 1000000, 2) + " م";
    return formatNumber(number, 0);
  }

  function saveJson(key, value) {
    try {
      window.localStorage.setItem(key, JSON.stringify(value));
    } catch (_error) {
      /* private-mode storage is best effort */
    }
  }

  function loadJson(key) {
    try {
      var raw = window.localStorage.getItem(key);
      if (!raw) return null;
      var parsed = JSON.parse(raw);
      return parsed && typeof parsed === "object" ? parsed : null;
    } catch (_error) {
      return null;
    }
  }

  function niceTicks(minimum, maximum, targetCount) {
    if (!isFinite(minimum) || !isFinite(maximum)) return [];
    if (minimum === maximum) return [minimum];
    var span = maximum - minimum;
    var rawStep = span / Math.max(2, targetCount);
    var magnitude = Math.pow(10, Math.floor(Math.log(rawStep) / Math.LN10));
    var error = rawStep / magnitude;
    var step = magnitude;
    if (error >= 7.5) step = magnitude * 10;
    else if (error >= 3.5) step = magnitude * 5;
    else if (error >= 1.5) step = magnitude * 2;
    var ticks = [];
    var start = Math.ceil(minimum / step) * step;
    for (var value = start; value <= maximum + step * 0.5; value += step) {
      ticks.push(Math.round(value * 1000000) / 1000000);
    }
    return ticks;
  }

  function prepareCanvas(canvas) {
    var rect = canvas.getBoundingClientRect();
    var cssWidth = Math.max(320, Math.round(rect.width || canvas.clientWidth || 640));
    var cssHeight = Math.max(
      220,
      Math.round(rect.height || canvas.clientHeight || state.prefs.height || 420)
    );
    var ratio = window.devicePixelRatio || 1;
    var pixelWidth = Math.round(cssWidth * ratio);
    var pixelHeight = Math.round(cssHeight * ratio);
    if (canvas.width !== pixelWidth || canvas.height !== pixelHeight) {
      canvas.width = pixelWidth;
      canvas.height = pixelHeight;
    }
    var ctx = canvas.getContext("2d");
    ctx.setTransform(ratio, 0, 0, ratio, 0, 0);
    return { ctx: ctx, width: cssWidth, height: cssHeight };
  }

  function geometry(width, height) {
    var padLeft = 10;
    var padRight = 74;
    var padTop = 12;
    var padBottom = 26;
    var x0 = padLeft;
    var x1 = Math.max(x0 + 40, width - padRight);
    var y0 = padTop;
    var y1 = Math.max(y0 + 60, height - padBottom);
    return { x0: x0, x1: x1, y0: y0, y1: y1, plotW: x1 - x0, plotH: y1 - y0 };
  }

  function panesFor(width, height) {
    var geo = geometry(width, height);
    var names = ["price"];
    if (state.ind.rsi) names.push("rsi");
    if (state.ind.macd) names.push("macd");
    var gap = 10;
    var total = geo.y1 - geo.y0;
    var subHeight = names.length > 1 ? total * 0.17 : 0;
    var priceHeight = total - subHeight * (names.length - 1) - gap * (names.length - 1);
    var panes = [];
    var top = geo.y0;
    for (var index = 0; index < names.length; index += 1) {
      var paneHeight = index === 0 ? priceHeight : subHeight;
      panes.push({ name: names[index], top: top, bottom: top + paneHeight });
      top += paneHeight + gap;
    }
    return { geo: geo, panes: panes };
  }

  function paneOf(layout, name) {
    for (var index = 0; index < layout.panes.length; index += 1) {
      if (layout.panes[index].name === name) return layout.panes[index];
    }
    return layout.panes[0];
  }

  function drawMessage(ctx, width, height, text) {
    ctx.fillStyle = "#64748b";
    ctx.font = "12px system-ui, sans-serif";
    ctx.textAlign = "center";
    ctx.textBaseline = "middle";
    ctx.fillText(text, width / 2, height / 2);
  }

  function roundRect(ctx, x, y, width, height, radius) {
    var r = Math.min(radius, height / 2, width / 2);
    ctx.beginPath();
    ctx.moveTo(x + r, y);
    ctx.lineTo(x + width - r, y);
    ctx.quadraticCurveTo(x + width, y, x + width, y + r);
    ctx.lineTo(x + width, y + height - r);
    ctx.quadraticCurveTo(x + width, y + height, x + width - r, y + height);
    ctx.lineTo(x + r, y + height);
    ctx.quadraticCurveTo(x, y + height, x, y + height - r);
    ctx.lineTo(x, y + r);
    ctx.quadraticCurveTo(x, y, x + r, y);
    ctx.closePath();
  }

  function chartDoc(kind) {
    return state.data[kind] || null;
  }

  function modelFor(kind) {
    if (kind === "compare") return compareModel();
    var doc = chartDoc(kind);
    if (!doc || !Array.isArray(doc.bars) || !doc.bars.length) return null;
    var code = (doc.series && doc.series.code) || kind;
    return {
      kind: kind,
      doc: doc,
      bars: doc.bars,
      ema20: doc.ema20 || [],
      ema50: doc.ema50 || [],
      ema200: doc.ema200 || [],
      sma20: doc.sma20 || [],
      vwap: doc.vwap || [],
      rsi: doc.rsi14 || [],
      macd: doc.macd || { line: [], signal: [], hist: [] },
      bbUpper: doc.bb_upper || [],
      bbLower: doc.bb_lower || [],
      overlay: doc.overlay || [],
      overlayLabel: doc.overlay_label_fa || "",
      forecast: kind === "abshodeh"
        ? doc.forecast_points || state.data.forecast_points || []
        : [],
      forecast15mHistory: kind === "abshodeh"
        ? doc.forecast_15m_history || []
        : [],
      hlines: state.hlines[code] || []
    };
  }

  function compareModel() {
    var keys = ["abshodeh", "herat", "xauusd"];
    var docs = {};
    var seen = {};
    var any = false;
    keys.forEach(function (key) {
      var doc = chartDoc(key);
      docs[key] = doc;
      if (doc && Array.isArray(doc.bars)) {
        doc.bars.forEach(function (bar) {
          seen[bar.t] = true;
          any = true;
        });
      }
    });
    if (!any) return null;
    var times = Object.keys(seen).map(Number).sort(function (a, b) {
      return a - b;
    });
    var lines = {};
    keys.forEach(function (key) {
      var doc = docs[key];
      var byTime = {};
      if (doc && Array.isArray(doc.bars)) {
        doc.bars.forEach(function (bar) {
          byTime[bar.t] = bar;
        });
      }
      lines[key] = times.map(function (moment) {
        return byTime[moment] || null;
      });
    });
    return { kind: "compare", times: times, lines: lines, docs: docs };
  }

  function barCount(model) {
    return model.kind === "compare" ? model.times.length : model.bars.length;
  }

  function timesOf(model) {
    if (model.kind === "compare") return model.times;
    return model.bars.map(function (bar) {
      return bar.t;
    });
  }

  function resetView(kind) {
    var model = modelFor(kind);
    var count = model ? barCount(model) : 0;
    state.views[kind] = {
      start: 0,
      end: Math.max(0, count - 1),
      count: count,
      window: Math.max(1, count),
      fullRange: true,
      pinned: true
    };
  }

  function ensureView(kind, count) {
    var view = state.views[kind];
    if (!view || typeof view.start !== "number" || typeof view.end !== "number") {
      var fresh = state.views[kind] = {
        start: 0,
        end: Math.max(0, count - 1),
        count: count,
        window: Math.max(1, count),
        fullRange: true,
        pinned: true
      };
      return fresh;
    }
    if (view.fullRange) {
      view.start = 0;
      view.end = Math.max(0, count - 1);
      view.count = count;
      view.window = Math.max(1, count);
      return view;
    }
    if (view.pinned) {
      var span = Math.max(MIN_BARS, Math.min(count, view.window || count));
      view.end = Math.max(0, count - 1);
      view.start = Math.max(0, view.end - span + 1);
      view.window = view.end - view.start + 1;
      view.count = count;
      return view;
    }
    view.count = count;
    view.start = clamp(view.start, 0, Math.max(0, count - 1));
    view.end = clamp(view.end, view.start, Math.max(0, count - 1));
    view.window = view.end - view.start + 1;
    return view;
  }

  function barSpacingSeconds(model) {
    if (!model || !model.bars || !model.bars.length) return 300;
    var lastBar = model.bars[model.bars.length - 1];
    var previousBar = model.bars[model.bars.length - 2] || lastBar;
    var spacing = Number(lastBar.t) - Number(previousBar.t);
    return isFinite(spacing) && spacing > 0 ? spacing : 300;
  }

  function rightReserveFor(geo, model, view) {
    if (!model || model.kind === "compare" || !view || !view.pinned) return 0;
    var points = visibleForecastFor(model, view);
    if (!points.length) return 0;
    return Math.min(64, Math.round(geo.plotW * 0.12));
  }

  function visibleForecastFor(model, view) {
    if (!state.ind.forecast || !model || model.kind === "compare") return [];
    if (!model.forecast || !model.forecast.length) return [];
    if (!model.bars || !model.bars.length) return [];
    if (view.end < model.bars.length - 1) return [];
    var lastBar = model.bars[model.bars.length - 1];
    var maxHorizonSec = barSpacingSeconds(model) * 40;
    return model.forecast.filter(function (item) {
      if (!item || !isFinite(item.price) || !isFinite(item.t)) return false;
      var delta = Number(item.t) - Number(lastBar.t);
      return delta >= -60 && delta <= maxHorizonSec;
    });
  }

  function xScale(geo, view, rightReserve) {
    var span = Math.max(1, view.end - view.start + 1);
    var effectiveW = Math.max(40, geo.plotW - (rightReserve || 0));
    var step = effectiveW / span;
    return {
      step: step,
      effectiveW: effectiveW,
      x: function (index) {
        return geo.x0 + (index - view.start + 0.5) * step;
      }
    };
  }

  function nearestIndex(times, moment) {
    if (!times.length || moment === null || moment === undefined) return null;
    var low = 0;
    var high = times.length - 1;
    while (low < high) {
      var mid = (low + high) >> 1;
      if (times[mid] < moment) low = mid + 1;
      else high = mid;
    }
    if (low > 0 && Math.abs(times[low - 1] - moment) <= Math.abs(times[low] - moment)) {
      return low - 1;
    }
    return low;
  }

  function dateAndTime(bar) {
    var parts = String((bar && bar.fa_dt) || "").split(" - ");
    return {
      date: parts[0] || "",
      time: (bar && bar.fa_time) || parts[1] || ""
    };
  }

  function timeLabel(bar, spanSeconds) {
    if (!bar) return "";
    var parts = dateAndTime(bar);
    if (spanSeconds <= 36 * 3600) return parts.time;
    if (spanSeconds <= 45 * 86400) {
      return parts.date.slice(5) + " " + parts.time;
    }
    return parts.date;
  }

  function spanSecondsOf(view, times) {
    if (!times.length) return 0;
    var first = times[clamp(view.start, 0, times.length - 1)];
    var last = times[clamp(view.end, 0, times.length - 1)];
    return Math.max(0, Number(last) - Number(first));
  }

  function makeYScale(yMin, yMax, top, bottom, logarithmic) {
    var useLog = !!(logarithmic && yMin > 0 && yMax > 0 && yMax > yMin);
    var lo = 0;
    var hi = 1;
    if (useLog) {
      lo = Math.log(yMin) / Math.LN10;
      hi = Math.log(yMax) / Math.LN10;
      if (!(hi - lo > 1e-9)) useLog = false;
    }
    function y(value) {
      var number = Number(value);
      if (!isFinite(number)) return bottom;
      if (useLog) {
        var level = Math.log(Math.max(number, 1e-9)) / Math.LN10;
        return bottom - ((level - lo) / (hi - lo)) * (bottom - top);
      }
      return bottom - ((number - yMin) / (yMax - yMin)) * (bottom - top);
    }
    y.logarithmic = useLog;
    y.yMin = yMin;
    y.yMax = yMax;
    y.top = top;
    y.bottom = bottom;
    return y;
  }

  function priceFromY(scale, yValue) {
    if (!scale) return null;
    var top = scale.top;
    var bottom = scale.bottom;
    var ratio = (bottom - Number(yValue)) / Math.max(1, bottom - top);
    if (scale.logarithmic) {
      var lo = Math.log(scale.yMin) / Math.LN10;
      var hi = Math.log(scale.yMax) / Math.LN10;
      return Math.pow(10, lo + ratio * (hi - lo));
    }
    return scale.yMin + ratio * (scale.yMax - scale.yMin);
  }

  function scaleTicks(yMin, yMax, count, logarithmic) {
    if (logarithmic && yMin > 0 && yMax > 0) {
      var ticks = [];
      var lo = Math.log(yMin) / Math.LN10;
      var hi = Math.log(yMax) / Math.LN10;
      for (var power = Math.floor(lo) - 1; power <= Math.ceil(hi) + 1; power += 1) {
        [1, 2, 5].forEach(function (multiple) {
          var value = multiple * Math.pow(10, power);
          if (value >= yMin && value <= yMax) ticks.push(value);
        });
      }
      if (ticks.length >= 2) return ticks;
    }
    return niceTicks(yMin, yMax, count);
  }

  function formatDurationFa(seconds) {
    var total = Math.abs(Number(seconds) || 0);
    if (total < 60) return formatNumber(total, 0) + " ثانیه";
    if (total < 3600) return formatNumber(total / 60, 1) + " دقیقه";
    if (total < 86400) return formatNumber(total / 3600, 1) + " ساعت";
    return formatNumber(total / 86400, 1) + " روز";
  }

  function scheduleRender() {
    if (state.rafPending) return;
    state.rafPending = true;
    window.requestAnimationFrame(function () {
      state.rafPending = false;
      renderAll();
    });
  }

  function renderAll() {
    ["abshodeh", "herat", "compare"].forEach(renderChart);
  }

  function renderChart(kind) {
    var card = document.getElementById("chart-card-" + kind);
    if (card && card.hidden) return;
    var canvas = document.getElementById("chart-canvas-" + kind);
    if (!canvas) return;
    var prepared = prepareCanvas(canvas);
    var ctx = prepared.ctx;
    var colors = theme();
    ctx.save();
    ctx.fillStyle = colors.bg;
    ctx.fillRect(0, 0, prepared.width, prepared.height);
    var model = modelFor(kind);
    if (!model) {
      drawMessage(ctx, prepared.width, prepared.height, "داده‌ای برای این بازه زمانی موجود نیست");
      ctx.restore();
      return;
    }
    if (kind === "compare") drawCompareChart(ctx, prepared.width, prepared.height, model);
    else drawOhlcChart(ctx, prepared.width, prepared.height, model);
    ctx.restore();
  }

  function drawHorizontalGrid(ctx, geo, pane, ticks, y, formatter) {
    var colors = theme();
    ctx.font = "11px system-ui, sans-serif";
    ctx.textAlign = "left";
    ctx.textBaseline = "middle";
    ticks.forEach(function (value) {
      var position = y(value);
      if (position < pane.top - 1 || position > pane.bottom + 1) return;
      if (state.prefs.grid) {
        ctx.strokeStyle = colors.grid;
        ctx.beginPath();
        ctx.moveTo(geo.x0, position);
        ctx.lineTo(geo.x1, position);
        ctx.stroke();
      }
      ctx.fillStyle = colors.axis;
      ctx.fillText(formatter(value), geo.x1 + 6, position);
    });
  }

  function drawTimeGrid(ctx, geo, scale, view, times, bars, gridded) {
    var colors = theme();
    var span = Math.max(1, view.end - view.start + 1);
    var stride = Math.max(1, Math.round(span / 6));
    var spanSeconds = spanSecondsOf(view, times);
    ctx.font = "10px system-ui, sans-serif";
    ctx.textAlign = "center";
    ctx.textBaseline = "top";
    for (var index = view.start; index <= view.end; index += stride) {
      var bar = bars ? bars[index] : null;
      var position = scale.x(index);
      if (gridded && state.prefs.grid) {
        ctx.strokeStyle = colors.gridSoft;
        ctx.beginPath();
        ctx.moveTo(position, geo.y0);
        ctx.lineTo(position, geo.y1);
        ctx.stroke();
      }
      var label = timeLabel(bar, spanSeconds);
      if (!label) continue;
      ctx.fillStyle = colors.axis;
      ctx.textAlign = index === view.start ? "left" : "center";
      ctx.fillText(label, position, geo.y1 + 8);
    }
    ctx.textAlign = "center";
  }

  function heikinBars(bars) {
    var output = [];
    var previousOpen = null;
    var previousClose = null;
    for (var index = 0; index < bars.length; index += 1) {
      var bar = bars[index];
      var open = Number(bar.o);
      var high = Number(bar.h);
      var low = Number(bar.l);
      var close = Number(bar.c);
      if (!isFinite(open) || !isFinite(close)) continue;
      var haClose = (open + high + low + close) / 4;
      var haOpen = previousOpen === null ? (open + close) / 2 : (previousOpen + previousClose) / 2;
      var haHigh = Math.max(high, haOpen, haClose);
      var haLow = Math.min(low, haOpen, haClose);
      output.push({
        t: bar.t, o: haOpen, h: haHigh, l: haLow, c: haClose,
        v: bar.v, fa_dt: bar.fa_dt, fa_time: bar.fa_time
      });
      previousOpen = haOpen;
      previousClose = haClose;
    }
    return output;
  }

  function displayBars(model) {
    if (state.style === "heikin") return heikinBars(model.bars);
    return model.bars;
  }

  function drawCandles(ctx, scale, view, bars, y) {
    var colors = theme();
    var hollow = state.style === "hollow";
    var bodyWidth = Math.max(1.2, scale.step * 0.66);
    for (var index = view.start; index <= view.end; index += 1) {
      var bar = bars[index];
      if (!bar) continue;
      var open = Number(bar.o);
      var close = Number(bar.c);
      if (!isFinite(open) || !isFinite(close)) continue;
      var isUp = close >= open;
      var color = isUp ? colors.up : colors.down;
      var position = scale.x(index);
      ctx.strokeStyle = color;
      ctx.lineWidth = 1;
      ctx.beginPath();
      ctx.moveTo(position, y(bar.h));
      ctx.lineTo(position, y(bar.l));
      ctx.stroke();
      var bodyTop = y(Math.max(open, close));
      var bodyBottom = y(Math.min(open, close));
      var height = Math.max(1, bodyBottom - bodyTop);
      if (hollow && isUp) {
        ctx.strokeStyle = color;
        ctx.lineWidth = 1.2;
        ctx.strokeRect(position - bodyWidth / 2, bodyTop, bodyWidth, height);
        continue;
      }
      ctx.fillStyle = color;
      ctx.fillRect(position - bodyWidth / 2, bodyTop, bodyWidth, height);
    }
  }

  function drawOhlcBars(ctx, scale, view, bars, y) {
    var colors = theme();
    var tickWidth = Math.max(1.5, scale.step * 0.32);
    ctx.lineWidth = 1.2;
    for (var index = view.start; index <= view.end; index += 1) {
      var bar = bars[index];
      if (!bar) continue;
      var open = Number(bar.o);
      var close = Number(bar.c);
      if (!isFinite(open) || !isFinite(close)) continue;
      ctx.strokeStyle = close >= open ? colors.up : colors.down;
      var position = scale.x(index);
      ctx.beginPath();
      ctx.moveTo(position, y(bar.h));
      ctx.lineTo(position, y(bar.l));
      ctx.moveTo(position - tickWidth, y(open));
      ctx.lineTo(position, y(open));
      ctx.moveTo(position, y(close));
      ctx.lineTo(position + tickWidth, y(close));
      ctx.stroke();
    }
  }

  function drawAreaCurve(ctx, pane, scale, view, bars, y) {
    var colors = theme();
    var bottom = pane.bottom - 4;
    var gradient = ctx.createLinearGradient(0, pane.top, 0, bottom);
    gradient.addColorStop(0, "rgba(16, 185, 129, 0.42)");
    gradient.addColorStop(1, "rgba(16, 185, 129, 0.02)");
    ctx.beginPath();
    var started = false;
    for (var index = view.start; index <= view.end; index += 1) {
      var bar = bars[index];
      if (!bar) continue;
      var position = scale.x(index);
      if (!started) {
        ctx.moveTo(position, y(bar.c));
        started = true;
      } else {
        ctx.lineTo(position, y(bar.c));
      }
    }
    if (!started) return;
    ctx.lineTo(scale.x(view.end), bottom);
    ctx.lineTo(scale.x(view.start), bottom);
    ctx.closePath();
    ctx.fillStyle = gradient;
    ctx.fill();
    drawLineSeries(ctx, scale, view, bars.map(function (item) {
      return item ? item.c : null;
    }), y, colors.up, 1.6, []);
  }

  function drawVolume(ctx, pane, scale, view, bars) {
    var maximum = 0;
    for (var index = view.start; index <= view.end; index += 1) {
      var bar = bars[index];
      if (!bar) continue;
      maximum = Math.max(maximum, Number(bar.v) || 0);
    }
    if (maximum <= 0) return;
    var splitRatio = state.prefs.volSplit ? 0.3 : 0.18;
    var top = pane.bottom - (pane.bottom - pane.top) * splitRatio;
    var width = Math.max(1, scale.step * 0.62);
    for (var index2 = view.start; index2 <= view.end; index2 += 1) {
      var bar2 = bars[index2];
      if (!bar2) continue;
      var position = scale.x(index2);
      var magnitude = (Number(bar2.v) || 0) / maximum;
      var barTop = pane.bottom - Math.max(1, magnitude * (pane.bottom - top - 4));
      ctx.fillStyle = Number(bar2.c) >= Number(bar2.o)
        ? "rgba(16, 185, 129, 0.34)"
        : "rgba(244, 63, 94, 0.34)";
      ctx.fillRect(position - width / 2, barTop, width, pane.bottom - barTop);
    }
  }

  function drawLineSeries(ctx, scale, view, values, y, color, lineWidth, dash) {
    ctx.save();
    ctx.strokeStyle = color;
    ctx.lineWidth = lineWidth || 1.4;
    ctx.setLineDash(dash || []);
    ctx.beginPath();
    var started = false;
    for (var index = view.start; index <= view.end; index += 1) {
      var value = values[index];
      if (value === null || value === undefined || !isFinite(value)) {
        started = false;
        continue;
      }
      var position = scale.x(index);
      if (!started) {
        ctx.moveTo(position, y(value));
        started = true;
      } else {
        ctx.lineTo(position, y(value));
      }
    }
    ctx.stroke();
    ctx.restore();
  }

  function drawOverlaySeries(ctx, scale, view, points, y, color) {
    ctx.save();
    ctx.strokeStyle = color;
    ctx.lineWidth = 1.3;
    ctx.setLineDash([6, 4]);
    ctx.beginPath();
    var started = false;
    for (var index = view.start; index <= view.end; index += 1) {
      var point = points[index];
      if (!point || point.value === null || point.value === undefined || !isFinite(point.value)) {
        started = false;
        continue;
      }
      var position = scale.x(index);
      if (!started) {
        ctx.moveTo(position, y(point.value));
        started = true;
      } else {
        ctx.lineTo(position, y(point.value));
      }
    }
    ctx.stroke();
    ctx.restore();
  }

  function drawForecast15mHistory(ctx, geo, pane, scale, view, model, y) {
    if (!state.ind.forecast || !model.forecast15mHistory || !model.forecast15mHistory.length) {
      return { count: 0 };
    }
    var colors = theme();
    var n = 0;
    var sumAbsErr = 0;
    var hits = 0;
    var points = [];
    for (var index = view.start; index <= view.end; index += 1) {
      var entry = model.forecast15mHistory[index];
      var bar = model.bars[index];
      if (!entry || !bar || !isFinite(entry.pred_price) || !isFinite(bar.c)) continue;
      var errAbs = Math.abs(Number(bar.c) - Number(entry.pred_price));
      var baseP = Number(entry.base_price);
      var predDelta = isFinite(baseP) && baseP > 0 ? Number(entry.pred_price) - baseP : 0;
      var actualDelta = isFinite(baseP) && baseP > 0 ? Number(bar.c) - baseP : 0;
      var hit =
        (predDelta > 0 && actualDelta > 0) ||
        (predDelta < 0 && actualDelta < 0) ||
        (Math.abs(predDelta) < 1000 && Math.abs(actualDelta) < 1000);
      n += 1;
      sumAbsErr += errAbs;
      if (hit) hits += 1;
      points.push({
        index: index,
        pred: Number(entry.pred_price),
        close: Number(bar.c),
        hit: hit
      });
    }
    if (n === 0) return { count: 0 };
    ctx.save();
    if (scale.step >= 3.5) {
      points.forEach(function (point) {
        ctx.strokeStyle = point.hit
          ? "rgba(16, 185, 129, 0.58)"
          : "rgba(244, 63, 94, 0.65)";
        ctx.lineWidth = 1.2;
        ctx.beginPath();
        ctx.moveTo(scale.x(point.index), y(point.pred));
        ctx.lineTo(scale.x(point.index), y(point.close));
        ctx.stroke();
      });
    }
    ctx.strokeStyle = colors.forecast;
    ctx.lineWidth = 1.6;
    ctx.setLineDash([4, 3]);
    ctx.beginPath();
    var started = false;
    points.forEach(function (point, offset) {
      if (offset > 0 && point.index - points[offset - 1].index > 12) started = false;
      if (!started) {
        ctx.moveTo(scale.x(point.index), y(point.pred));
        started = true;
      } else {
        ctx.lineTo(scale.x(point.index), y(point.pred));
      }
    });
    ctx.stroke();
    ctx.setLineDash([]);
    if (scale.step >= 3) {
      var radius = scale.step >= 8 ? 2.8 : 1.9;
      points.forEach(function (point) {
        ctx.fillStyle = colors.forecast;
        ctx.strokeStyle = colors.bg;
        ctx.lineWidth = 0.8;
        ctx.beginPath();
        ctx.arc(scale.x(point.index), y(point.pred), radius, 0, Math.PI * 2);
        ctx.fill();
        ctx.stroke();
      });
    }
    ctx.restore();
    return { count: n, mae: sumAbsErr / n, hitPct: (hits / n) * 100 };
  }

  function drawForecast(ctx, geo, scale, view, model, y) {
    var points = visibleForecastFor(model, view);
    if (!points.length) return;
    var colors = theme();
    var lastBar = model.bars[model.bars.length - 1];
    var anchorIndex = nearestIndex(timesOf(model), Number(lastBar.t));
    var anchorX = scale.x(anchorIndex === null ? model.bars.length - 1 : anchorIndex);
    var spacing = Math.max(1, scale.step);
    ctx.save();
    ctx.strokeStyle = colors.forecast;
    ctx.setLineDash([5, 4]);
    ctx.lineWidth = 1.4;
    ctx.beginPath();
    ctx.moveTo(anchorX, y(lastBar.c));
    points.forEach(function (point, offset) {
      ctx.lineTo(anchorX + spacing * (offset + 1), y(point.price));
    });
    ctx.stroke();
    ctx.setLineDash([]);
    points.forEach(function (point, offset) {
      var position = anchorX + spacing * (offset + 1);
      ctx.fillStyle = colors.forecast;
      ctx.beginPath();
      ctx.arc(position, y(point.price), 2.6, 0, Math.PI * 2);
      ctx.fill();
      if (offset === points.length - 1) {
        ctx.font = "9px system-ui, sans-serif";
        ctx.textAlign = "center";
        ctx.textBaseline = "bottom";
        ctx.fillText(point.label_fa || "", position, y(point.price) - 4);
      }
    });
    ctx.restore();
  }

  function drawHlines(ctx, geo, pane, model, y) {
    var lines = model.hlines || [];
    if (!lines.length) return;
    var colors = theme();
    lines.forEach(function (line) {
      var position = y(line.price);
      if (!isFinite(position) || position < pane.top || position > pane.bottom) return;
      ctx.save();
      ctx.strokeStyle = colors.gold;
      ctx.setLineDash([7, 4]);
      ctx.lineWidth = 1.2;
      ctx.beginPath();
      ctx.moveTo(geo.x0, position);
      ctx.lineTo(geo.x1, position);
      ctx.stroke();
      ctx.setLineDash([]);
      var text = formatAxisPrice(line.price, unitOf(model));
      ctx.font = "bold 10px system-ui, sans-serif";
      var width = ctx.measureText(text).width + 12;
      ctx.fillStyle = colors.gold;
      roundRect(ctx, geo.x1 + 1, position - 8, Math.min(72, width), 16, 4);
      ctx.fill();
      ctx.fillStyle = "#0b1426";
      ctx.textAlign = "center";
      ctx.textBaseline = "middle";
      ctx.fillText(text, geo.x1 + 1 + Math.min(72, width) / 2, position);
      ctx.restore();
    });
  }

  function taSrUrl(seriesCode) {
    var studio = document.getElementById("charts-studio");
    var base = (studio && studio.getAttribute("data-charts-ta-sr-path")) || "charts/ta-sr.json";
    return base + (base.indexOf("?") === -1 ? "?" : "&")
      + "series=" + encodeURIComponent(seriesCode);
  }

  function ensureTaSr(seriesCode) {
    if (!state.taSrEnabled || !seriesCode) return;
    var cached = state.taSrCache[seriesCode];
    var now = Date.now();
    if (cached && now - cached.ts < 30000) return;
    state.taSrCache[seriesCode] = { ts: now, payload: cached ? cached.payload : null };
    fetch(taSrUrl(seriesCode), { cache: "no-store" })
      .then(function (response) {
        if (!response.ok) throw new Error("ta-sr unavailable");
        return response.json();
      })
      .then(function (payload) {
        state.taSrCache[seriesCode] = { ts: Date.now(), payload: payload };
        scheduleRender();
      })
      .catch(function () {
        state.taSrCache[seriesCode] = { ts: Date.now(), payload: null };
      });
  }

  function drawTaSrZones(ctx, geo, pane, model, y) {
    if (!state.taSrEnabled) return;
    var kind = model.kind;
    var seriesCode = state.series[kind];
    if (!seriesCode) return;
    ensureTaSr(seriesCode);
    var cached = state.taSrCache[seriesCode];
    var payload = cached ? cached.payload : null;
    if (!payload || !payload.available) return;
    var unit = unitOf(model);
    function drawZones(zones, color, labelFa) {
      (zones || []).forEach(function (zone) {
        var position = y(Number(zone.level));
        if (!isFinite(position) || position < pane.top || position > pane.bottom) return;
        ctx.save();
        ctx.setLineDash([5, 4]);
        ctx.strokeStyle = color;
        ctx.lineWidth = 1.1;
        ctx.beginPath();
        ctx.moveTo(geo.x0, position);
        ctx.lineTo(geo.x1, position);
        ctx.stroke();
        ctx.setLineDash([]);
        var text = labelFa + " " + formatAxisPrice(zone.level, unit);
        ctx.font = "bold 9px system-ui, sans-serif";
        var width = Math.min(88, ctx.measureText(text).width + 10);
        ctx.fillStyle = color;
        roundRect(ctx, geo.x1 + 1, position - 7, width, 14, 4);
        ctx.fill();
        ctx.fillStyle = "#0b1426";
        ctx.textAlign = "center";
        ctx.textBaseline = "middle";
        ctx.fillText(text, geo.x1 + 1 + width / 2, position);
        ctx.restore();
      });
    }
    drawZones(payload.support_zones, "#22c55e", "حمایت");
    drawZones(payload.resistance_zones, "#f43f5e", "مقاومت");
    if (payload.regime_fa) {
      ctx.save();
      ctx.font = "10px system-ui, sans-serif";
      ctx.textAlign = "right";
      ctx.textBaseline = "top";
      ctx.fillStyle = "rgba(148, 163, 184, 0.9)";
      ctx.fillText("رژیم: " + payload.regime_fa, geo.x1 - 4, pane.top + 2);
      ctx.restore();
    }
  }


  function drawRsiPane(ctx, geo, pane, scale, view, values) {
    var colors = theme();
    ctx.save();
    ctx.lineWidth = 1;
    [30, 70].forEach(function (level) {
      var position = pane.bottom - (level / 100) * (pane.bottom - pane.top);
      ctx.setLineDash([4, 4]);
      ctx.strokeStyle = level === 70 ? "rgba(244, 63, 94, 0.5)" : "rgba(16, 185, 129, 0.5)";
      ctx.beginPath();
      ctx.moveTo(geo.x0, position);
      ctx.lineTo(geo.x1, position);
      ctx.stroke();
      ctx.setLineDash([]);
      ctx.fillStyle = colors.axis;
      ctx.font = "9px system-ui, sans-serif";
      ctx.textAlign = "left";
      ctx.textBaseline = "middle";
      ctx.fillText(faDigits(String(level)), geo.x1 + 6, position);
    });
    function y(value) {
      return pane.bottom - (Number(value) / 100) * (pane.bottom - pane.top);
    }
    drawLineSeries(ctx, scale, view, values, y, colors.rsi, 1.4, []);
    var latest = null;
    for (var index = view.end; index >= view.start; index -= 1) {
      if (values[index] !== null && values[index] !== undefined && isFinite(values[index])) {
        latest = values[index];
        break;
      }
    }
    ctx.fillStyle = colors.rsi;
    ctx.font = "bold 9px system-ui, sans-serif";
    ctx.textAlign = "left";
    ctx.textBaseline = "top";
    ctx.fillText(
      "RSI 14 " + (latest === null ? "" : formatNumber(latest, 1)),
      geo.x0 + 2,
      pane.top + 1
    );
    ctx.restore();
  }

  function drawMacdPane(ctx, geo, pane, scale, view, macd) {
    var colors = theme();
    var line = macd.line || [];
    var signal = macd.signal || [];
    var hist = macd.hist || [];
    var lowest = 0;
    var highest = 0;
    for (var index = view.start; index <= view.end; index += 1) {
      [line[index], signal[index], hist[index]].forEach(function (value) {
        if (value === null || value === undefined || !isFinite(value)) return;
        lowest = Math.min(lowest, Number(value));
        highest = Math.max(highest, Number(value));
      });
    }
    if (lowest === highest) {
      lowest -= 1;
      highest += 1;
    }
    var padding = (highest - lowest) * 0.1;
    var yMin = lowest - padding;
    var yMax = highest + padding;
    function y(value) {
      return pane.bottom - ((Number(value) - yMin) / (yMax - yMin)) * (pane.bottom - pane.top);
    }
    var zero = y(0);
    ctx.save();
    ctx.strokeStyle = colors.gridSoft;
    ctx.beginPath();
    ctx.moveTo(geo.x0, zero);
    ctx.lineTo(geo.x1, zero);
    ctx.stroke();
    var width = Math.max(1, scale.step * 0.55);
    for (var index2 = view.start; index2 <= view.end; index2 += 1) {
      var value = hist[index2];
      if (value === null || value === undefined || !isFinite(value)) continue;
      var position = scale.x(index2);
      var top = Math.min(zero, y(value));
      var height = Math.max(1, Math.abs(zero - y(value)));
      ctx.fillStyle = Number(value) >= 0 ? "rgba(16, 185, 129, 0.5)" : "rgba(244, 63, 94, 0.5)";
      ctx.fillRect(position - width / 2, top, width, height);
    }
    drawLineSeries(ctx, scale, view, line, y, colors.macd, 1.3, []);
    drawLineSeries(ctx, scale, view, signal, y, colors.signal, 1.2, [4, 3]);
    var latest = null;
    for (var index3 = view.end; index3 >= view.start; index3 -= 1) {
      if (line[index3] !== null && line[index3] !== undefined && isFinite(line[index3])) {
        latest = line[index3];
        break;
      }
    }
    ctx.fillStyle = colors.macd;
    ctx.font = "bold 9px system-ui, sans-serif";
    ctx.textAlign = "left";
    ctx.textBaseline = "top";
    ctx.fillText(
      "MACD " + (latest === null ? "" : formatNumber(latest, 2)),
      geo.x0 + 2,
      pane.top + 1
    );
    ctx.restore();
  }

  function drawCrosshair(ctx, geo, layout, scale, view, times) {
    if (state.hoverTime === null || state.hoverTime === undefined) return null;
    var index = nearestIndex(times, state.hoverTime);
    if (index === null || index < view.start || index > view.end) return null;
    var position = scale.x(index);
    ctx.save();
    ctx.strokeStyle = theme().crosshair;
    ctx.setLineDash([3, 3]);
    ctx.lineWidth = 1;
    ctx.beginPath();
    ctx.moveTo(position, layout.panes[0].top);
    ctx.lineTo(position, layout.panes[layout.panes.length - 1].bottom);
    ctx.stroke();
    ctx.restore();
    return index;
  }

  function drawRuler(ctx, geo, pane, y) {
    var ruler = state.ruler;
    if (!ruler) return;
    if (!isFinite(ruler.price1) || !isFinite(ruler.price2)) return;
    var y1 = y(ruler.price1);
    var y2 = y(ruler.price2);
    if (!isFinite(y1) || !isFinite(y2)) return;
    var left = Math.min(ruler.x1, ruler.x2);
    var right = Math.max(ruler.x1, ruler.x2);
    ctx.save();
    ctx.fillStyle = "rgba(251, 191, 36, 0.12)";
    ctx.fillRect(left, Math.min(y1, y2), Math.max(2, right - left), Math.abs(y2 - y1));
    ctx.strokeStyle = theme().gold;
    ctx.setLineDash([4, 3]);
    ctx.lineWidth = 1.2;
    ctx.strokeRect(left, Math.min(y1, y2), Math.max(2, right - left), Math.abs(y2 - y1));
    ctx.setLineDash([]);
    var delta = Number(ruler.price2) - Number(ruler.price1);
    var percent = ruler.price1 ? (delta / Number(ruler.price1)) * 100 : 0;
    var seconds =
      isFinite(ruler.t1) && isFinite(ruler.t2)
        ? Math.abs(Number(ruler.t2) - Number(ruler.t1))
        : 0;
    var label =
      (delta >= 0 ? "+" : "") + formatNumber(delta, 2) +
      " · " + (percent >= 0 ? "+" : "") + formatNumber(percent, 2) + "٪" +
      " · " + formatDurationFa(seconds);
    ctx.font = "bold 10px system-ui, sans-serif";
    var width = Math.min(geo.plotW - 10, ctx.measureText(label).width + 16);
    var boxX = clamp(left, geo.x0 + 2, geo.x1 - width - 2);
    var boxY = clamp(Math.min(y1, y2) - 24, pane.top + 2, pane.bottom - 20);
    ctx.fillStyle = theme().panel;
    ctx.strokeStyle = "rgba(148, 163, 184, 0.35)";
    roundRect(ctx, boxX, boxY, width, 18, 5);
    ctx.fill();
    ctx.stroke();
    ctx.fillStyle = theme().gold;
    ctx.textAlign = "left";
    ctx.textBaseline = "middle";
    ctx.fillText(label, boxX + 8, boxY + 9);
    ctx.restore();
  }

  function drawLastPrice(ctx, geo, model, y, lastBar) {
    var colors = theme();
    var lastY = y(lastBar.c);
    if (state.prefs.lastLine) {
      ctx.save();
      ctx.setLineDash([4, 4]);
      ctx.strokeStyle = "rgba(251, 191, 36, 0.8)";
      ctx.lineWidth = 1;
      ctx.beginPath();
      ctx.moveTo(geo.x0, lastY);
      ctx.lineTo(geo.x1, lastY);
      ctx.stroke();
      ctx.restore();
    }
    var priceText = formatAxisPrice(lastBar.c, unitOf(model));
    ctx.font = "bold 11px system-ui, sans-serif";
    var pillWidth = Math.min(78, ctx.measureText(priceText).width + 14);
    ctx.fillStyle = Number(lastBar.c) >= Number(lastBar.o) ? colors.up : colors.down;
    roundRect(ctx, geo.x1 + 2, lastY - 9, pillWidth, 18, 5);
    ctx.fill();
    ctx.fillStyle = "#04121f";
    ctx.textAlign = "center";
    ctx.textBaseline = "middle";
    ctx.fillText(priceText, geo.x1 + 2 + pillWidth / 2, lastY);
  }

  function priceRangeFor(model, view, bars) {
    var lowest = Infinity;
    var highest = -Infinity;
    var overlayLow = Infinity;
    var overlayHigh = -Infinity;
    var lastOverlayValue = null;
    var series = [
      model.ema20, model.ema50, model.bbUpper, model.bbLower,
      model.ema200, model.vwap
    ];
    var active = [
      state.ind.ema, state.ind.ema, state.ind.bb, state.ind.bb,
      state.ind.ema200, state.ind.vwap
    ];
    for (var index = view.start; index <= view.end; index += 1) {
      var bar = bars[index];
      if (!bar) continue;
      lowest = Math.min(lowest, Number(bar.l));
      highest = Math.max(highest, Number(bar.h));
      for (var slot = 0; slot < series.length; slot += 1) {
        if (!active[slot]) continue;
        var value = series[slot][index];
        if (value === null || value === undefined || !isFinite(value)) continue;
        lowest = Math.min(lowest, Number(value));
        highest = Math.max(highest, Number(value));
      }
      if (state.ind.overlay) {
        var point = model.overlay[index];
        if (point && point.value !== null && point.value !== undefined && isFinite(point.value)) {
          overlayLow = Math.min(overlayLow, Number(point.value));
          overlayHigh = Math.max(overlayHigh, Number(point.value));
          lastOverlayValue = Number(point.value);
        }
      }
    }
    visibleForecastFor(model, view).forEach(function (item) {
      lowest = Math.min(lowest, Number(item.price));
      highest = Math.max(highest, Number(item.price));
    });
    if (state.ind.forecast && Array.isArray(model.forecast15mHistory)) {
      for (var hist15Index = view.start; hist15Index <= view.end; hist15Index += 1) {
        var hist15Point = model.forecast15mHistory[hist15Index];
        if (!hist15Point || !isFinite(hist15Point.pred_price)) continue;
        lowest = Math.min(lowest, Number(hist15Point.pred_price));
        highest = Math.max(highest, Number(hist15Point.pred_price));
      }
    }
    (model.hlines || []).forEach(function (line) {
      if (!isFinite(line.price)) return;
      lowest = Math.min(lowest, Number(line.price));
      highest = Math.max(highest, Number(line.price));
    });
    return {
      lowest: lowest,
      highest: highest,
      overlayLow: overlayLow,
      overlayHigh: overlayHigh,
      lastOverlayValue: lastOverlayValue
    };
  }

  function settleRange(range) {
    var lowest = range.lowest;
    var highest = range.highest;
    var candleSpan = Math.max(1, highest - lowest);
    var hasOverlay = state.ind.overlay && isFinite(range.overlayLow) && isFinite(range.overlayHigh);
    var overlayDetached = false;
    if (hasOverlay) {
      if (
        range.overlayLow >= lowest - candleSpan * 0.6 &&
        range.overlayHigh <= highest + candleSpan * 0.6
      ) {
        lowest = Math.min(lowest, range.overlayLow);
        highest = Math.max(highest, range.overlayHigh);
      } else {
        overlayDetached = true;
      }
    }
    if (!isFinite(lowest) || !isFinite(highest)) return null;
    if (lowest === highest) {
      lowest -= 1;
      highest += 1;
    }
    var padding = (highest - lowest) * 0.06;
    return {
      yMin: lowest - padding,
      yMax: highest + padding,
      hasOverlay: hasOverlay,
      overlayDetached: overlayDetached,
      overlayLow: range.overlayLow,
      overlayHigh: range.overlayHigh,
      lastOverlayValue: range.lastOverlayValue
    };
  }

  function drawOhlcChart(ctx, width, height, model) {
    var colors = theme();
    var layout = panesFor(width, height);
    var geo = layout.geo;
    var pane = paneOf(layout, "price");
    var count = model.bars.length;
    var view = ensureView(model.kind, count);
    var bars = displayBars(model);
    var reserve = rightReserveFor(geo, model, view);
    var scale = xScale(geo, view, reserve);
    var range = settleRange(priceRangeFor(model, view, bars));
    if (!range) {
      drawMessage(ctx, width, height, "داده‌ای برای این بازه زمانی موجود نیست");
      return;
    }
    var volSpace = state.ind.volume ? (pane.bottom - pane.top) * 0.18 + 8 : 6;
    var priceBottom = pane.bottom - volSpace;
    var y = makeYScale(range.yMin, range.yMax, pane.top, priceBottom, state.scale === "log");
    var yOverlay = y;
    if (range.overlayDetached && isFinite(range.overlayLow) && isFinite(range.overlayHigh)) {
      var ovSpan = range.overlayHigh === range.overlayLow ? 2 : range.overlayHigh - range.overlayLow;
      var ovMin = (range.overlayHigh === range.overlayLow ? range.overlayLow - 1 : range.overlayLow) - ovSpan * 0.12;
      var ovMax = (range.overlayHigh === range.overlayLow ? range.overlayHigh + 1 : range.overlayHigh) + ovSpan * 0.12;
      var ovTop = pane.top + 20;
      var ovBottom = Math.max(ovTop + 24, priceBottom - 10);
      yOverlay = makeYScale(ovMin, ovMax, ovTop, ovBottom, state.scale === "log");
    }
    var unit = unitOf(model);
    drawHorizontalGrid(
      ctx, geo, pane, scaleTicks(range.yMin, range.yMax, 7, y.logarithmic), y,
      function (value) {
        return formatAxisPrice(value, unit);
      }
    );
    drawTimeGrid(ctx, geo, scale, view, timesOf(model), bars, true);
    if (state.ind.bb) {
      ctx.save();
      ctx.beginPath();
      var bbStarted = false;
      for (var bbUpperIdx = view.start; bbUpperIdx <= view.end; bbUpperIdx += 1) {
        var bbU = model.bbUpper[bbUpperIdx];
        if (bbU === null || bbU === undefined || !isFinite(bbU)) {
          bbStarted = false;
          continue;
        }
        if (!bbStarted) {
          ctx.moveTo(scale.x(bbUpperIdx), y(bbU));
          bbStarted = true;
        } else {
          ctx.lineTo(scale.x(bbUpperIdx), y(bbU));
        }
      }
      for (var bbLowerIdx = view.end; bbLowerIdx >= view.start; bbLowerIdx -= 1) {
        var bbL = model.bbLower[bbLowerIdx];
        if (bbL === null || bbL === undefined || !isFinite(bbL)) continue;
        ctx.lineTo(scale.x(bbLowerIdx), y(bbL));
      }
      ctx.closePath();
      ctx.fillStyle = "rgba(56, 189, 248, 0.10)";
      ctx.fill();
      ctx.restore();
      drawLineSeries(ctx, scale, view, model.bbUpper, y, colors.bb, 1, [3, 3]);
      drawLineSeries(ctx, scale, view, model.bbLower, y, colors.bb, 1, [3, 3]);
    }
    if (state.style === "area") {
      drawAreaCurve(ctx, pane, scale, view, bars, y);
    } else if (state.style === "ohlc") {
      drawOhlcBars(ctx, scale, view, bars, y);
    } else {
      drawCandles(ctx, scale, view, bars, y);
    }
    if (state.ind.ema) {
      drawLineSeries(ctx, scale, view, model.ema20, y, colors.ema20, 1.3, []);
      drawLineSeries(ctx, scale, view, model.ema50, y, colors.ema50, 1.3, []);
    }
    if (state.ind.ema200) {
      drawLineSeries(ctx, scale, view, model.ema200, y, colors.ema200, 1.4, [6, 3]);
    }
    if (state.ind.vwap) {
      drawLineSeries(ctx, scale, view, model.vwap, y, colors.vwap, 1.4, [2, 3]);
    }
    if (state.ind.overlay) {
      drawOverlaySeries(ctx, scale, view, model.overlay, yOverlay, OVERLAY_COLORS[model.kind] || colors.gold);
    }
    if (state.ind.volume) drawVolume(ctx, pane, scale, view, bars);
    var histStats = drawForecast15mHistory(ctx, geo, pane, scale, view, model, y);
    drawForecast(ctx, geo, scale, view, model, y);
    drawHlines(ctx, geo, pane, model, y);
    drawTaSrZones(ctx, geo, pane, model, y);
    drawLastPrice(ctx, geo, model, y, model.bars[view.end] || model.bars[count - 1]);
    var layoutForCrosshair = layout;
    if (state.ind.rsi) {
      drawRsiPane(ctx, geo, paneOf(layout, "rsi"), scale, view, model.rsi);
    }
    if (state.ind.macd) {
      drawMacdPane(ctx, geo, paneOf(layout, "macd"), scale, view, model.macd);
    }
    if (state.prefs.syncCrosshair || state.hoverKind === model.kind) {
      drawCrosshair(ctx, geo, layoutForCrosshair, scale, view, timesOf(model));
    }
    drawRuler(ctx, geo, pane, y);
    if (range.hasOverlay && range.lastOverlayValue !== null) {
      var liveBar = model.bars[view.end] || model.bars[count - 1];
      if (liveBar) {
        var spread = Number(liveBar.c) - range.lastOverlayValue;
        var badgeLabel =
          (model.overlayLabel || "هم‌پوشانی") +
          ": " + formatFullPrice(range.lastOverlayValue, unit) +
          " · اختلاف: " + (spread >= 0 ? "+" : "") + formatFullPrice(spread, unit) +
          (range.overlayDetached ? " · محور مستقل" : "");
        ctx.save();
        ctx.font = "10px system-ui, sans-serif";
        var badgeW = Math.min(geo.plotW - 12, ctx.measureText(badgeLabel).width + 14);
        ctx.fillStyle = colors.panel;
        ctx.strokeStyle = "rgba(148, 163, 184, 0.25)";
        ctx.lineWidth = 1;
        // ``geo.y0 + 34`` keeps this canvas badge clear even when the hovered
        // HTML ``#chart-hud-{kind}`` bar wraps onto a second line.
        roundRect(ctx, geo.x0 + 4, geo.y0 + 34, badgeW, 18, 5);
        ctx.fill();
        ctx.stroke();
        ctx.fillStyle = OVERLAY_COLORS[model.kind] || colors.gold;
        ctx.textAlign = "left";
        ctx.textBaseline = "middle";
        ctx.fillText(badgeLabel, geo.x0 + 11, geo.y0 + 43);
        ctx.restore();
      }
    }
    if (histStats && histStats.count > 0) {
      var histLabel =
        "پیش‌بینی ۱۵د قبل · میانگین خطا: " + formatNumber(histStats.mae, 0) +
        " ت · دقت جهت: " + formatNumber(histStats.hitPct, 0) + "٪ (" +
        formatNumber(histStats.count, 0) + ")";
      var histTop =
        range.hasOverlay && range.lastOverlayValue !== null
          ? geo.y0 + 56
          : geo.y0 + 34;
      ctx.save();
      ctx.font = "10px system-ui, sans-serif";
      var histWidth = Math.min(geo.plotW - 12, ctx.measureText(histLabel).width + 14);
      ctx.fillStyle = colors.panel;
      ctx.strokeStyle = "rgba(148, 163, 184, 0.25)";
      ctx.lineWidth = 1;
      roundRect(ctx, geo.x0 + 4, histTop, histWidth, 18, 5);
      ctx.fill();
      ctx.stroke();
      ctx.fillStyle = colors.forecast;
      ctx.textAlign = "left";
      ctx.textBaseline = "middle";
      ctx.fillText(histLabel, geo.x0 + 11, histTop + 9);
      ctx.restore();
    }
    if (state.hoverTime !== null && state.hoverKind === model.kind) {
      var hoverIndex = nearestIndex(timesOf(model), state.hoverTime);
      var hoverBar = hoverIndex === null ? null : model.bars[hoverIndex];
      if (hoverBar) {
        ctx.save();
        ctx.strokeStyle = "rgba(226, 232, 240, 0.22)";
        ctx.setLineDash([2, 3]);
        ctx.beginPath();
        ctx.moveTo(geo.x0, y(hoverBar.c));
        ctx.lineTo(geo.x1, y(hoverBar.c));
        ctx.stroke();
        ctx.restore();
        ctx.fillStyle = "#e2e8f0";
        ctx.font = "bold 10px system-ui, sans-serif";
        ctx.textAlign = "left";
        ctx.textBaseline = "bottom";
        ctx.fillText(formatFullPrice(hoverBar.c, unit), geo.x0 + 4, y(hoverBar.c) - 3);
      }
    }
  }

  function drawCompareChart(ctx, width, height, model) {
    var colors = theme();
    var geo = geometry(width, height);
    var pane = { name: "price", top: geo.y0, bottom: geo.y1 };
    var count = model.times.length;
    var view = ensureView("compare", count);
    var scale = xScale(geo, view);
    var keys = ["abshodeh", "herat", "xauusd"];
    var percent = {};
    var lowest = Infinity;
    var highest = -Infinity;
    keys.forEach(function (key) {
      var line = model.lines[key];
      var baseline = null;
      for (var index = view.start; index <= view.end; index += 1) {
        var candidate = line[index];
        if (candidate && isFinite(candidate.c) && Number(candidate.c) !== 0) {
          baseline = Number(candidate.c);
          break;
        }
      }
      percent[key] = line.map(function (item) {
        if (!item || !isFinite(item.c) || !baseline) return null;
        return ((Number(item.c) - baseline) / baseline) * 100;
      });
      for (var index2 = view.start; index2 <= view.end; index2 += 1) {
        var value = percent[key][index2];
        if (value === null || value === undefined || !isFinite(value)) continue;
        lowest = Math.min(lowest, value);
        highest = Math.max(highest, value);
      }
    });
    if (!isFinite(lowest) || !isFinite(highest)) {
      drawMessage(ctx, width, height, "داده‌ای برای مقایسه موجود نیست");
      return;
    }
    lowest = Math.min(lowest, 0);
    highest = Math.max(highest, 0);
    if (lowest === highest) {
      lowest -= 1;
      highest += 1;
    }
    var padding = Math.max(0.15, (highest - lowest) * 0.12);
    var yMin = lowest - padding;
    var yMax = highest + padding;
    var y = makeYScale(yMin, yMax, pane.top, pane.bottom, false);
    drawHorizontalGrid(ctx, geo, pane, niceTicks(yMin, yMax, 7), y, function (value) {
      var sign = Number(value) > 0 ? "+" : "";
      return sign + formatNumber(value, 2) + "٪";
    });
    drawTimeGrid(ctx, geo, scale, view, model.times, null, false);
    ctx.save();
    ctx.strokeStyle = "rgba(226, 232, 240, 0.35)";
    ctx.lineWidth = 1;
    ctx.setLineDash([2, 4]);
    ctx.beginPath();
    ctx.moveTo(geo.x0, y(0));
    ctx.lineTo(geo.x1, y(0));
    ctx.stroke();
    ctx.restore();
    keys.forEach(function (key) {
      drawLineSeries(ctx, scale, view, percent[key], y, OVERLAY_COLORS.compare[key], 1.8, []);
    });
    keys.forEach(function (key) {
      var line = percent[key];
      var lastIndex = null;
      for (var index = view.end; index >= view.start; index -= 1) {
        if (line[index] !== null && line[index] !== undefined && isFinite(line[index])) {
          lastIndex = index;
          break;
        }
      }
      if (lastIndex === null) return;
      ctx.save();
      ctx.fillStyle = OVERLAY_COLORS.compare[key];
      ctx.beginPath();
      ctx.arc(scale.x(lastIndex), y(line[lastIndex]), 3, 0, Math.PI * 2);
      ctx.fill();
      ctx.restore();
    });
    if (state.hoverTime !== null && state.hoverTime !== undefined) {
      var hoverIndex = nearestIndex(model.times, state.hoverTime);
      if (hoverIndex !== null && hoverIndex >= view.start && hoverIndex <= view.end) {
        var position = scale.x(hoverIndex);
        ctx.save();
        ctx.strokeStyle = colors.crosshair;
        ctx.setLineDash([3, 3]);
        ctx.lineWidth = 1;
        ctx.beginPath();
        ctx.moveTo(position, geo.y0);
        ctx.lineTo(position, geo.y1);
        ctx.stroke();
        ctx.restore();
        keys.forEach(function (key) {
          var value = percent[key][hoverIndex];
          if (value === null || value === undefined || !isFinite(value)) return;
          ctx.save();
          ctx.fillStyle = OVERLAY_COLORS.compare[key];
          ctx.beginPath();
          ctx.arc(position, y(value), 4, 0, Math.PI * 2);
          ctx.fill();
          ctx.restore();
        });
      }
    }
  }

  function hudItem(label, value) {
    return (
      "<span class='chart-hud-item'><b>" +
      escapeHtml(label) +
      "</b>" +
      escapeHtml(value) +
      "</span>"
    );
  }

  function hudEmpty(kind) {
    if (kind === "compare") {
      return "<span class='chart-hud-empty'>برای دیدن درصد تغییر هر سه بازار، نشانگر را روی نمودار حرکت دهید</span>";
    }
    return "<span class='chart-hud-empty'>برای دیدن OHLCV، نشانگر را روی کندل حرکت دهید</span>";
  }

  function updateHud(kind, model, index) {
    var hud = document.getElementById("chart-hud-" + kind);
    if (!hud) return;
    var bar = index === null || index === undefined ? null : model.bars[index];
    if (!bar) {
      hud.innerHTML = hudEmpty(kind);
      return;
    }
    var unit = unitOf(model);
    var items = [
      hudItem("تاریخ شمسی", bar.fa_dt || ""),
      hudItem("باز", formatFullPrice(bar.o, unit)),
      hudItem("سقف", formatFullPrice(bar.h, unit)),
      hudItem("کف", formatFullPrice(bar.l, unit)),
      hudItem("بسته", formatFullPrice(bar.c, unit)),
      hudItem("حجم", formatNumber(bar.v, 0))
    ];
    if (state.ind.rsi && model.rsi[index] !== null && model.rsi[index] !== undefined) {
      items.push(hudItem("RSI 14", formatNumber(model.rsi[index], 1)));
    }
    if (state.ind.macd && model.macd && model.macd.line) {
      var macdValue = model.macd.line[index];
      if (macdValue !== null && macdValue !== undefined) {
        items.push(hudItem("MACD", formatNumber(macdValue, 2)));
      }
    }
    if (
      state.ind.forecast && model.forecast15mHistory &&
      index !== null && index !== undefined && model.forecast15mHistory[index]
    ) {
      var f15 = model.forecast15mHistory[index];
      var diff15 = Number(bar.c) - Number(f15.pred_price);
      var diff15Pct = Number(f15.pred_price) ? (diff15 / Number(f15.pred_price)) * 100 : 0;
      items.push(
        hudItem(
          "پیش‌بینی ۱۵د (" + (f15.origin_fa_time || "") + ")",
          formatFullPrice(f15.pred_price, unit)
        )
      );
      items.push(
        hudItem(
          "خطای مدل",
          (diff15 >= 0 ? "+" : "") + formatFullPrice(diff15, unit) +
            " (" + (diff15Pct >= 0 ? "+" : "") + formatNumber(diff15Pct, 2) + "٪)"
        )
      );
    }
    hud.innerHTML = items.join("");
  }

  function updateCompareHud(model) {
    var hud = document.getElementById("chart-hud-compare");
    if (!hud) return;
    if (state.hoverTime === null || state.hoverTime === undefined) {
      hud.innerHTML = hudEmpty("compare");
      return;
    }
    var index = nearestIndex(model.times, state.hoverTime);
    if (index === null) {
      hud.innerHTML = hudEmpty("compare");
      return;
    }
    var items = [];
    ["abshodeh", "herat", "xauusd"].forEach(function (key) {
      var bar = model.lines[key][index];
      if (!bar) return;
      var label = key === "abshodeh" ? "آب‌شده" : key === "herat" ? "هرات" : "اونس";
      items.push(hudItem(label, formatFullPrice(bar.c, "")));
    });
    hud.innerHTML = items.length ? items.join("") : hudEmpty("compare");
  }

  function updateHoverState() {
    ["abshodeh", "herat"].forEach(function (kind) {
      var model = modelFor(kind);
      if (!model) {
        var hud = document.getElementById("chart-hud-" + kind);
        if (hud && state.hoverTime === null) hud.innerHTML = hudEmpty(kind);
        return;
      }
      var index =
        state.hoverTime === null || state.hoverTime === undefined
          ? null
          : nearestIndex(timesOf(model), state.hoverTime);
      updateHud(kind, model, index);
    });
    var compare = modelFor("compare");
    if (compare) updateCompareHud(compare);
  }

  function kpiItem(label, value, tone) {
    return (
      "<span class='chart-kpi-item" +
      (tone || "") +
      "'><b>" + escapeHtml(label) + "</b><em>" + escapeHtml(value) + "</em></span>"
    );
  }

  function updateKpis() {
    ["abshodeh", "herat"].forEach(function (kind) {
      var target = document.getElementById("chart-kpi-" + kind);
      if (!target) return;
      var doc = chartDoc(kind);
      var summary = (doc && doc.summary) || {};
      var unit = (doc && doc.series && doc.series.unit) || "";
      var change = summary.change_pct;
      var tone = change === null || change === undefined
        ? ""
        : Number(change) >= 0 ? " is-up" : " is-down";
      var changeText = change === null || change === undefined
        ? "—"
        : (Number(change) >= 0 ? "+" : "") + formatNumber(change, 2) + "٪";
      target.innerHTML = [
        kpiItem("آخرین نرخ", formatFullPrice(summary.last_price, unit)),
        kpiItem("تغییر بازه", changeText, tone),
        kpiItem("سقف", formatFullPrice(summary.high_price, unit)),
        kpiItem("کف", formatFullPrice(summary.low_price, unit)),
        kpiItem("حجم آفر", formatNumber(summary.total_ticks, 0))
      ].join("");
    });
    updateSpanBadges();
    renderEffectiveBanner();
  }

  function updateSpanBadges() {
    ["abshodeh", "herat"].forEach(function (kind) {
      var node = document.getElementById("chart-span-" + kind);
      if (!node) return;
      var doc = chartDoc(kind);
      var span = (doc && doc.window) || {};
      if (!doc || !span.start_utc) {
        node.textContent = "";
        return;
      }
      var days = Number(span.archive_days || 0);
      node.textContent =
        formatNumber(days, 1) + " روز" + (span.is_full_archive ? " · کل تاریخچه" : "");
    });
  }

  function renderEffectiveBanner() {
    var banner = document.getElementById("charts-effective-banner");
    if (!banner) return;
    var doc = chartDoc("abshodeh") || chartDoc("herat");
    if (!doc) {
      banner.textContent = "";
      banner.removeAttribute("data-state");
      markEffectiveTimeframe(null, null);
      return;
    }
    var span = doc.window || {};
    var summary = doc.summary || {};
    var parts = [];
    if (summary.first_fa_dt && summary.last_fa_dt) {
      parts.push("از " + summary.first_fa_dt + " تا " + summary.last_fa_dt);
    }
    var days = Number(span.archive_days || 0);
    if (days > 0) parts.push(formatNumber(days, 1) + " روز دادهٔ واقعی");
    if (doc.effective_timeframe && doc.effective_timeframe !== doc.requested_timeframe) {
      parts.push(
        "تایم‌فریم مؤثر به " + faDigits(String(doc.effective_timeframe)) +
        " ارتقا یافت تا حجم داده سبک بماند"
      );
    }
    banner.textContent = parts.join(" · ");
    banner.setAttribute("data-state", span.is_full_archive ? "archive" : "range");
    markEffectiveTimeframe(doc.effective_timeframe, doc.requested_timeframe);
  }

  function setStatus(mode, detail) {
    var node = document.getElementById("charts-studio-status");
    if (!node) return;
    var labels = {
      idle: "در انتظار فعال‌سازی تب",
      loading: "در حال بارگذاری نمودار…",
      live: "جریان زنده نمودار",
      paused: "جریان زنده متوقف شد",
      error: "خطای بارگذاری نمودار"
    };
    var text = labels[mode] || labels.live;
    var suffix = detail
      ? " · <span class='chart-status-detail'>" + escapeHtml(detail) + "</span>"
      : "";
    node.innerHTML = "<span aria-hidden=\"true\">●</span> " + escapeHtml(text) + suffix;
  }

  function dataUrl() {
    var studio = document.getElementById("charts-studio");
    var base = (studio && studio.getAttribute("data-chart-data-path")) || "charts/data.json";
    var overlayVisible = state.ind.overlay;
    var params = [
      "mode=" + encodeURIComponent(state.layout),
      "tf=" + encodeURIComponent(state.tf),
      "range=" + encodeURIComponent(state.range),
      "abshodeh_series=" + encodeURIComponent(state.series.abshodeh),
      "herat_series=" + encodeURIComponent(state.series.herat),
      "abshodeh_overlay=" + encodeURIComponent(
        overlayVisible ? state.overlay.abshodeh : "NONE"
      ),
      "herat_overlay=" + encodeURIComponent(
        overlayVisible ? state.overlay.herat : "NONE"
      )
    ];
    return base + (base.indexOf("?") === -1 ? "?" : "&") + params.join("&");
  }

  function applyPayload(payload) {
    state.data.abshodeh = payload.abshodeh || null;
    state.data.herat = payload.herat || null;
    state.data.xauusd = payload.xauusd || null;
    state.data.forecast_points = payload.forecast_points || [];
    setStatus(state.paused ? "paused" : "live", payload.generated_at_utc || "");
    updateKpis();
    updateHoverState();
    scheduleRender();
  }

  function loadCharts(force) {
    var immediate = force === true;
    if (state.loading && !immediate) return;
    var url = dataUrl();
    var cached = state.clientCache[url];
    var now = Date.now();
    var fresh = !!(cached && now - cached.at < CLIENT_CACHE_MS);
    if (fresh) {
      applyPayload(cached.payload);
      if (!immediate) return;
      if (now - cached.at < 2000) return;
    }
    state.requestSeq += 1;
    var sequence = state.requestSeq;
    if (state.controller && state.controller.abort) {
      try {
        state.controller.abort();
      } catch (_error) {
        /* an already aborted request is harmless */
      }
    }
    var controller =
      typeof window.AbortController === "function" ? new window.AbortController() : null;
    state.controller = controller;
    state.loading = true;
    setStatus("loading");
    var options = { cache: "no-store", credentials: "same-origin" };
    if (controller) options.signal = controller.signal;
    window
      .fetch(url, options)
      .then(function (response) {
        if (!response.ok) throw new Error("HTTP " + response.status);
        return response.json();
      })
      .then(function (payload) {
        if (sequence !== state.requestSeq) return;
        state.clientCache[url] = { at: Date.now(), payload: payload };
        var keys = Object.keys(state.clientCache);
        if (keys.length > 24) delete state.clientCache[keys[0]];
        applyPayload(payload);
      })
      .catch(function (error) {
        if (sequence !== state.requestSeq) return;
        if (error && error.name === "AbortError") return;
        setStatus("error", error && error.message ? error.message : "");
      })
      .then(function () {
        if (sequence === state.requestSeq) state.loading = false;
      });
  }

  function panelVisible() {
    var panel = document.getElementById("workspace-panel-charts");
    return !panel || !panel.hidden;
  }

  function startPolling() {
    if (state.timer) return;
    state.timer = window.setInterval(function () {
      if (!panelVisible() || state.paused) return;
      loadCharts(false);
    }, POLL_MS);
  }

  function markPills(selector, attribute, value) {
    document.querySelectorAll(selector).forEach(function (node) {
      var active = node.getAttribute(attribute) === value;
      node.classList.toggle("is-active", active);
      node.setAttribute("aria-pressed", active ? "true" : "false");
    });
  }

  var POPOVERS = {
    style: { panel: "charts-popover-style", trigger: "[data-chart-popover-toggle=\"style\"]" },
    indicators: {
      panel: "charts-popover-indicators",
      trigger: "[data-chart-popover-toggle=\"indicators\"]"
    },
    prefs: { panel: "charts-prefs-drawer", trigger: "[data-chart-prefs-toggle]" }
  };

  function setPopover(name, open) {
    var config = POPOVERS[name];
    if (!config) return;
    var panel = document.getElementById(config.panel);
    if (!panel) return;
    panel.hidden = !open;
    document.querySelectorAll(config.trigger).forEach(function (node) {
      node.classList.toggle("is-active", !!open);
      node.setAttribute("aria-expanded", open ? "true" : "false");
    });
  }

  function closeAllPopovers(exceptName) {
    Object.keys(POPOVERS).forEach(function (name) {
      if (name === exceptName) return;
      setPopover(name, false);
    });
  }

  function togglePopover(name) {
    var config = POPOVERS[name];
    if (!config) return;
    var panel = document.getElementById(config.panel);
    if (!panel) return;
    var willOpen = panel.hidden;
    closeAllPopovers(name);
    setPopover(name, willOpen);
  }

  function refreshStyleLabel() {
    var node = document.getElementById("chart-style-active-label");
    if (!node) return;
    var pill = document.querySelector(
      "#charts-popover-style [data-chart-style='" + state.style + "']"
    );
    node.textContent = pill ? String(pill.textContent || "").trim() : "کندل‌استیک";
  }

  function refreshIndicatorCount() {
    var node = document.getElementById("chart-ind-active-count");
    if (!node) return;
    var active = 0;
    Object.keys(state.ind).forEach(function (key) {
      if (state.ind[key]) active += 1;
    });
    node.textContent = formatNumber(active, 0);
  }

  function markEffectiveTimeframe(effectiveTf, requestedTf) {
    document.querySelectorAll("[data-chart-tf]").forEach(function (node) {
      var active =
        !!effectiveTf &&
        effectiveTf !== requestedTf &&
        node.getAttribute("data-chart-tf") === effectiveTf;
      node.classList.toggle("is-effective", active);
    });
  }

  function applyLayout() {
    var cards = {
      abshodeh: document.getElementById("chart-card-abshodeh"),
      herat: document.getElementById("chart-card-herat"),
      compare: document.getElementById("chart-card-compare")
    };
    var visible = {
      dual: ["abshodeh", "herat"],
      abshodeh: ["abshodeh"],
      herat: ["herat"],
      compare: ["compare"]
    };
    var shown = visible[state.layout] || visible.dual;
    Object.keys(cards).forEach(function (kind) {
      if (!cards[kind]) return;
      cards[kind].hidden = shown.indexOf(kind) === -1;
    });
    var stage = document.querySelector("#charts-studio .charts-stage");
    if (stage) stage.classList.toggle("is-compare", state.layout === "compare");
    markPills("[data-chart-layout]", "data-chart-layout", state.layout);
  }

  function chartMetrics(kind, canvas) {
    var model = modelFor(kind);
    if (!model || kind === "compare") return null;
    var width = canvas.clientWidth || 0;
    var height = canvas.clientHeight || state.prefs.height;
    var layout = panesFor(width, height);
    var view = ensureView(kind, barCount(model));
    var bars = displayBars(model);
    var reserve = rightReserveFor(layout.geo, model, view);
    var scale = xScale(layout.geo, view, reserve);
    var pane = paneOf(layout, "price");
    var volSpace = state.ind.volume ? (pane.bottom - pane.top) * 0.18 + 8 : 6;
    var priceBottom = pane.bottom - volSpace;
    var range = settleRange(priceRangeFor(model, view, bars));
    if (!range) return null;
    return {
      model: model,
      layout: layout,
      view: view,
      bars: bars,
      scale: scale,
      pane: pane,
      y: makeYScale(range.yMin, range.yMax, pane.top, priceBottom, state.scale === "log")
    };
  }

  function indexFromX(metrics, x) {
    var offset = Math.floor((Number(x) - metrics.layout.geo.x0) / Math.max(0.5, metrics.scale.step));
    return clamp(metrics.view.start + offset, metrics.view.start, metrics.view.end);
  }

  function localPoint(canvas, event) {
    var rect = canvas.getBoundingClientRect();
    return { x: event.clientX - rect.left, y: event.clientY - rect.top };
  }

  function clampView(view, count) {
    var span = Math.max(MIN_BARS, Math.min(count, view.end - view.start + 1));
    view.start = clamp(view.start, 0, Math.max(0, count - span));
    view.end = view.start + span - 1;
    view.window = span;
    view.fullRange = view.start === 0 && view.end >= count - 1;
    return view;
  }

  function zoomView(kind, factor) {
    var model = modelFor(kind);
    if (!model) return;
    var count = barCount(model);
    var view = ensureView(kind, count);
    var span = Math.max(MIN_BARS, Math.round((view.end - view.start + 1) * factor));
    span = Math.min(count, span);
    var center = Math.round((view.start + view.end) / 2);
    view.start = clamp(center - Math.floor(span / 2), 0, Math.max(0, count - span));
    view.end = view.start + span - 1;
    view.pinned = view.end >= count - 1;
    view.fullRange = view.start === 0 && view.end >= count - 1;
    view.window = view.end - view.start + 1;
    scheduleRender();
  }

  function zoomAll(direction) {
    var factor = direction === "in" ? 0.72 : 1.45;
    ["abshodeh", "herat"].forEach(function (kind) {
      zoomView(kind, factor);
    });
  }

  function pinnedToLive() {
    ["abshodeh", "herat"].forEach(function (kind) {
      var model = modelFor(kind);
      if (!model) return;
      var view = ensureView(kind, barCount(model));
      view.start = 0;
      view.end = Math.max(0, barCount(model) - 1);
      view.window = view.end - view.start + 1;
      view.fullRange = true;
      view.pinned = true;
    });
    scheduleRender();
  }

  function addHline(kind, price) {
    var model = modelFor(kind);
    if (!model || !isFinite(price)) return;
    var code = (model.doc && model.doc.series && model.doc.series.code) || kind;
    var lines = state.hlines[code] || [];
    lines.push({ price: Number(price), created_at: Date.now() });
    state.hlines[code] = lines.slice(-12);
    saveJson(HLINES_KEY, state.hlines);
    scheduleRender();
  }

  function clearHlines(kind) {
    var model = modelFor(kind);
    var code = (model && model.doc && model.doc.series && model.doc.series.code) || kind;
    state.hlines[code] = [];
    saveJson(HLINES_KEY, state.hlines);
    scheduleRender();
  }

  function bindCanvas(kind) {
    var canvas = document.getElementById("chart-canvas-" + kind);
    if (!canvas || canvas.getAttribute("data-chart-bound") === "1") return;
    canvas.setAttribute("data-chart-bound", "1");

    canvas.addEventListener("pointerdown", function (event) {
      var metrics = chartMetrics(kind, canvas);
      if (!metrics) return;
      var point = localPoint(canvas, event);
      var rulerMode = state.tool === "ruler" || event.shiftKey;
      if (state.tool === "hline" && !event.shiftKey) {
        addHline(kind, priceFromY(metrics.y, point.y));
        return;
      }
      if (rulerMode) {
        var times = timesOf(metrics.model);
        state.ruler = {
          kind: kind,
          x1: point.x,
          x2: point.x,
          price1: priceFromY(metrics.y, point.y),
          price2: priceFromY(metrics.y, point.y),
          t1: times[indexFromX(metrics, point.x)],
          t2: times[indexFromX(metrics, point.x)]
        };
      } else {
        state.drag = {
          kind: kind,
          x: event.clientX,
          start: metrics.view.start,
          end: metrics.view.end
        };
      }
      if (canvas.setPointerCapture) {
        try {
          canvas.setPointerCapture(event.pointerId);
        } catch (_error) {
          /* pointer capture is best effort */
        }
      }
    });

    canvas.addEventListener("pointermove", function (event) {
      var metrics = chartMetrics(kind, canvas);
      if (!metrics) return;
      var count = barCount(metrics.model);
      if (state.ruler && state.ruler.kind === kind) {
        var rulerPoint = localPoint(canvas, event);
        state.ruler.x2 = rulerPoint.x;
        state.ruler.price2 = priceFromY(metrics.y, rulerPoint.y);
        var rulerTimes = timesOf(metrics.model);
        state.ruler.t2 = rulerTimes[indexFromX(metrics, rulerPoint.x)];
        scheduleRender();
        return;
      }
      if (state.drag && state.drag.kind === kind) {
        var geo = metrics.layout.geo;
        var span = Math.max(1, state.drag.end - state.drag.start + 1);
        var step = geo.plotW / span;
        var shift = Math.round((state.drag.x - event.clientX) / Math.max(1, step));
        var start = clamp(state.drag.start + shift, 0, Math.max(0, count - span));
        metrics.view.start = start;
        metrics.view.end = start + span - 1;
        metrics.view.window = span;
        metrics.view.pinned = metrics.view.end >= count - 1;
        metrics.view.fullRange = metrics.view.start === 0 && metrics.view.end >= count - 1;
        scheduleRender();
        return;
      }
      var point = localPoint(canvas, event);
      var times = timesOf(metrics.model);
      var index = indexFromX(metrics, point.x);
      state.hoverTime = times[index];
      state.hoverKind = kind;
      updateHoverState();
      scheduleRender();
    });

    function finishDrag() {
      state.drag = null;
      state.ruler = null;
      scheduleRender();
    }

    canvas.addEventListener("pointerup", finishDrag);
    canvas.addEventListener("pointercancel", finishDrag);
    canvas.addEventListener("pointerleave", function () {
      state.drag = null;
      state.ruler = null;
      state.hoverTime = null;
      state.hoverKind = null;
      updateHoverState();
      scheduleRender();
    });
    canvas.addEventListener("dblclick", function () {
      resetView(kind);
      scheduleRender();
    });
    canvas.addEventListener(
      "wheel",
      function (event) {
        var metrics = chartMetrics(kind, canvas);
        if (!metrics) return;
        event.preventDefault();
        zoomView(kind, event.deltaY < 0 ? 0.85 : 1.18);
      },
      { passive: false }
    );
    canvas.addEventListener("touchstart", function (event) {
      if (event.touches.length !== 2) return;
      state.drag = {
        kind: kind,
        pinch: true,
        distance: Math.abs(event.touches[0].clientX - event.touches[1].clientX)
      };
    });
    canvas.addEventListener("touchmove", function (event) {
      if (event.touches.length !== 2 || !state.drag || !state.drag.pinch) return;
      event.preventDefault();
      var distance = Math.abs(event.touches[0].clientX - event.touches[1].clientX);
      var previous = state.drag.distance || distance;
      if (distance > previous * 1.1) zoomView(kind, 0.85);
      else if (distance < previous * 0.9) zoomView(kind, 1.18);
      state.drag.distance = distance;
    });
  }

  function applyPrefs() {
    document.querySelectorAll("#charts-studio .chart-canvas-wrap canvas").forEach(function (canvas) {
      canvas.style.height = state.prefs.height + "px";
    });
    var drawer = document.getElementById("charts-prefs-drawer");
    if (drawer) {
      drawer.querySelectorAll("[data-chart-pref-value]").forEach(function (node) {
        var key = node.getAttribute("data-chart-pref");
        var value = node.getAttribute("data-chart-pref-value");
        node.classList.toggle("is-active", String(state.prefs[key]) === value);
      });
      drawer.querySelectorAll("input[data-chart-pref]").forEach(function (node) {
        node.checked = !!state.prefs[node.getAttribute("data-chart-pref")];
      });
    }
    var studio = document.getElementById("charts-studio");
    if (studio) studio.setAttribute("data-chart-theme", state.prefs.theme);
    scheduleRender();
  }

  function loadPrefs() {
    var stored = loadJson(PREFS_KEY);
    if (stored) {
      Object.keys(state.prefs).forEach(function (key) {
        if (stored[key] === undefined) return;
        if (key === "height") {
          state.prefs.height = clamp(Number(stored.height) || 420, 260, 900);
        } else if (key === "theme") {
          state.prefs.theme = THEMES[stored.theme] ? stored.theme : "classic";
        } else {
          state.prefs[key] = !!stored[key];
        }
      });
    }
    var savedHlines = loadJson(HLINES_KEY);
    if (savedHlines) {
      Object.keys(savedHlines).forEach(function (code) {
        if (Array.isArray(savedHlines[code])) state.hlines[code] = savedHlines[code];
      });
    }
  }

  function savePrefs() {
    saveJson(PREFS_KEY, state.prefs);
  }

  function downloadPng(kind) {
    var canvas = document.getElementById("chart-canvas-" + kind);
    if (!canvas || !canvas.toDataURL) return;
    try {
      var link = document.createElement("a");
      link.download = "herat-gold-" + kind + ".png";
      link.href = canvas.toDataURL("image/png");
      link.click();
    } catch (_error) {
      /* a tainted canvas simply cannot be exported */
    }
  }

  function toggleFullscreen(kind) {
    var card = document.getElementById("chart-card-" + kind);
    if (!card) return;
    if (document.fullscreenElement && document.exitFullscreen) {
      document.exitFullscreen();
      return;
    }
    if (card.requestFullscreen) card.requestFullscreen();
  }

  function toggleStudioFullscreen() {
    var studio = document.getElementById("charts-studio");
    if (!studio) return;
    if (document.fullscreenElement) {
      if (document.exitFullscreen) document.exitFullscreen();
      return;
    }
    if (studio.requestFullscreen) studio.requestFullscreen();
  }

  function selectLayout(value) {
    if (!value || value === state.layout) return;
    state.layout = value;
    state.views = {};
    applyLayout();
    loadCharts(true);
  }

  function selectTimeframe(value) {
    if (!value || value === state.tf) return;
    state.tf = value;
    state.views = {};
    markPills("[data-chart-tf]", "data-chart-tf", value);
    loadCharts(true);
  }

  function selectRange(value) {
    if (!value || value === state.range) return;
    state.range = value;
    state.views = {};
    markPills("[data-chart-range]", "data-chart-range", value);
    loadCharts(true);
  }

  function setPaused(paused) {
    state.paused = paused;
    setStatus(paused ? "paused" : "live");
    markPills("[data-chart-pause-live]", "data-chart-pause-live", paused ? "1" : "0");
  }

  function bindControls() {
    var studio = document.getElementById("charts-studio");
    if (!studio) return;
    studio.querySelectorAll("[data-chart-layout]").forEach(function (node) {
      node.addEventListener("click", function () {
        selectLayout(node.getAttribute("data-chart-layout"));
      });
    });
    studio.querySelectorAll("[data-chart-tf]").forEach(function (node) {
      node.addEventListener("click", function () {
        selectTimeframe(node.getAttribute("data-chart-tf"));
      });
    });
    studio.querySelectorAll("[data-chart-range]").forEach(function (node) {
      node.addEventListener("click", function () {
        selectRange(node.getAttribute("data-chart-range"));
      });
    });
    studio.querySelectorAll("[data-chart-style]").forEach(function (node) {
      node.addEventListener("click", function () {
        var value = node.getAttribute("data-chart-style");
        if (!value || value === state.style) return;
        state.style = value;
        markPills("[data-chart-style]", "data-chart-style", value);
        refreshStyleLabel();
        setPopover("style", false);
        scheduleRender();
      });
    });
    studio.querySelectorAll("[data-chart-ind]").forEach(function (node) {
      node.addEventListener("click", function () {
        var key = node.getAttribute("data-chart-ind");
        if (!key || !(key in state.ind)) return;
        state.ind[key] = !state.ind[key];
        node.classList.toggle("is-active", state.ind[key]);
        node.setAttribute("aria-pressed", state.ind[key] ? "true" : "false");
        refreshIndicatorCount();
        // ``#charts-popover-indicators`` deliberately stays open so several
        // indicators can be toggled in one visit; outside click/Escape closes.
        if (key === "overlay") loadCharts(true);
        else scheduleRender();
      });
    });
    studio.querySelectorAll("[data-chart-ta-sr]").forEach(function (node) {
      node.addEventListener("click", function () {
        state.taSrEnabled = !state.taSrEnabled;
        node.classList.toggle("is-active", state.taSrEnabled);
        node.setAttribute("aria-pressed", state.taSrEnabled ? "true" : "false");
        if (state.taSrEnabled) {
          ensureTaSr(state.series.abshodeh);
          ensureTaSr(state.series.herat);
        }
        scheduleRender();
      });
    });
    studio.querySelectorAll("[data-chart-scale]").forEach(function (node) {
      node.addEventListener("click", function () {
        var value = node.getAttribute("data-chart-scale");
        if (!value || value === state.scale) return;
        state.scale = value;
        markPills("[data-chart-scale]", "data-chart-scale", value);
        scheduleRender();
      });
    });
    studio.querySelectorAll("[data-chart-tool]").forEach(function (node) {
      node.addEventListener("click", function () {
        var value = node.getAttribute("data-chart-tool");
        if (!value || value === state.tool) return;
        state.tool = value;
        markPills("[data-chart-tool]", "data-chart-tool", value);
      });
    });
    studio.querySelectorAll("[data-chart-zoom]").forEach(function (node) {
      node.addEventListener("click", function () {
        zoomAll(node.getAttribute("data-chart-zoom"));
      });
    });
    studio.querySelectorAll("[data-chart-reset-zoom]").forEach(function (node) {
      node.addEventListener("click", function () {
        state.views = {};
        pinnedToLive();
      });
    });
    studio.querySelectorAll("[data-chart-snap-live]").forEach(function (node) {
      node.addEventListener("click", function () {
        state.views = {};
        pinnedToLive();
      });
    });
    studio.querySelectorAll("[data-chart-pause-live]").forEach(function (node) {
      node.addEventListener("click", function () {
        setPaused(!state.paused);
      });
    });
    studio.querySelectorAll("[data-chart-refresh-now]").forEach(function (node) {
      node.addEventListener("click", function () {
        loadCharts(true);
      });
    });
    // ``#charts-prefs-drawer`` is opened by the shared popover coordinator
    // (the trigger carries ``data-chart-popover-toggle="prefs"``), so it must
    // NOT also register a second click handler here — two handlers on the same
    // button would toggle the drawer open and immediately closed again.
    studio.querySelectorAll("[data-chart-series]").forEach(function (node) {
      node.addEventListener("change", function () {
        var key = node.getAttribute("data-chart-series");
        if (key !== "abshodeh" && key !== "herat") return;
        var value = node.value;
        if (!value || value === state.series[key]) return;
        state.series[key] = value;
        state.views = {};
        loadCharts(true);
      });
    });
    studio.querySelectorAll("[data-chart-overlay]").forEach(function (node) {
      node.addEventListener("change", function () {
        var key = node.getAttribute("data-chart-overlay");
        if (key !== "abshodeh" && key !== "herat") return;
        state.overlay[key] = node.value || "NONE";
        loadCharts(true);
      });
    });
    studio.querySelectorAll("[data-chart-clear-hlines]").forEach(function (node) {
      node.addEventListener("click", function () {
        clearHlines(node.getAttribute("data-chart-clear-hlines"));
      });
    });
    studio.querySelectorAll("[data-chart-png]").forEach(function (node) {
      node.addEventListener("click", function () {
        downloadPng(node.getAttribute("data-chart-png"));
      });
    });
    studio.querySelectorAll("[data-chart-fullscreen]").forEach(function (node) {
      node.addEventListener("click", function () {
        toggleFullscreen(node.getAttribute("data-chart-fullscreen"));
      });
    });
    studio.querySelectorAll("[data-chart-studio-fullscreen]").forEach(function (node) {
      node.addEventListener("click", function () {
        toggleStudioFullscreen();
      });
    });
    studio.querySelectorAll("[data-chart-popover-toggle]").forEach(function (node) {
      node.addEventListener("click", function (event) {
        event.preventDefault();
        togglePopover(node.getAttribute("data-chart-popover-toggle"));
      });
    });
  }

  function bindPrefs() {
    var drawer = document.getElementById("charts-prefs-drawer");
    if (!drawer) return;
    drawer.querySelectorAll("[data-chart-pref-value]").forEach(function (node) {
      node.addEventListener("click", function () {
        var key = node.getAttribute("data-chart-pref");
        var value = node.getAttribute("data-chart-pref-value");
        if (!key || value === null) return;
        if (key === "height") {
          state.prefs.height = clamp(Number(value) || 420, 260, 900);
        } else if (key === "theme") {
          state.prefs.theme = THEMES[value] ? value : "classic";
        }
        savePrefs();
        applyPrefs();
      });
    });
    drawer.querySelectorAll("input[data-chart-pref]").forEach(function (node) {
      node.addEventListener("change", function () {
        var key = node.getAttribute("data-chart-pref");
        if (!key || !(key in state.prefs)) return;
        state.prefs[key] = !!node.checked;
        savePrefs();
        applyPrefs();
      });
    });
    drawer.querySelectorAll("[data-chart-prefs-reset]").forEach(function (node) {
      node.addEventListener("click", function () {
        state.prefs = {
          theme: "classic", height: 420,
          grid: true, volSplit: false, syncCrosshair: true, lastLine: true
        };
        savePrefs();
        applyPrefs();
      });
    });
  }

  var bound = false;

  function boot() {
    if (!bound) {
      bound = true;
      loadPrefs();
      bindControls();
      bindPrefs();
      ["abshodeh", "herat", "compare"].forEach(bindCanvas);
      applyPrefs();
      refreshStyleLabel();
      refreshIndicatorCount();
      document.addEventListener("click", function (event) {
        if (!(event.target instanceof Element)) return;
        if (event.target.closest(".chart-popover-wrap")) return;
        closeAllPopovers(null);
      });
      document.addEventListener("keydown", function (event) {
        if (event.key === "Escape") closeAllPopovers(null);
      });
      document.addEventListener("fullscreenchange", function () {
        applyPrefs();
        scheduleRender();
      });
      if (window.ResizeObserver) {
        var observer = new ResizeObserver(function () {
          scheduleRender();
        });
        var stage = document.querySelector("#charts-studio .charts-stage");
        if (stage) observer.observe(stage);
      }
      window.addEventListener("resize", function () {
        scheduleRender();
      });
    }
    if (!state.started) {
      state.started = true;
      startPolling();
    }
    applyLayout();
    loadCharts(true);
  }

  function maybeBoot() {
    var studio = document.getElementById("charts-studio");
    if (!studio) return;
    var autostart = studio.getAttribute("data-charts-autostart") === "1";
    if (autostart || window.location.hash === "#charts" || panelVisible()) boot();
  }

  document.addEventListener("click", function (event) {
    if (!(event.target instanceof Element)) return;
    var tab = event.target.closest("[data-workspace-tab=\"charts\"]");
    if (!tab) return;
    var panel = document.getElementById("workspace-panel-charts");
    if (panel) panel.hidden = false;
    boot();
  });

  window.addEventListener("hashchange", maybeBoot);

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", maybeBoot);
  } else {
    maybeBoot();
  }
})();
"""


def render_page(
    state: dict[str, Any], *, manual_path: str = "/manual-entry", analytics_path: str = "/analytics",
    logout_path: str = "/logout", user_session: str | None = None,
    estimate_path: str = "/estimates.html", activity_path: str = "/activity.html", write_enabled: bool = False,
    flash: str | None = None, open_manual_offers: list[dict[str, Any]] | None = None,
    estimate_fragment: bool = False, page: str = "home",
    market_db: Path | None = None, conversation_db: Path | None = None,
    group_live_control_path: str = "/group-live-control",
    group_live_control: dict[str, Any] | None = None,
    shadow_path: str = "/shadow",
    condition_review_path: str = "/condition-review",
    home_path: str = "/",
    gold_intel_path: str = "/gold-intelligence",
    charts_path: str = "/charts",
    charts_data_path: str = "/charts/data.json",
    bubble_shadow_path: str = "/bubble-shadow",
    bubble_shadow_data_path: str = "/bubble-shadow/data.json",
    offer_rent_time_v2_path: str | None = None,
    offer_rent_time_v3_gpu_path: str | None = None,
    herat_ta_v2_path: str | None = None,
) -> bytes:
    generated = fa_datetime(state.get("generated_at_utc"))
    window_start = fa_datetime(state.get("window_start_utc"))
    window_end = fa_datetime(state.get("window_end_utc"))
    raw_service_status = str(state.get("service_status", "RUNNING"))
    service_status = html.escape(raw_service_status)
    service_status_class = (
        "healthy" if raw_service_status.upper() in {"RUNNING", "READY", "OK"} else "warning"
    )
    settlements = state.get("settlements", {})
    ticker_cards = (
        f"<div class='inputs'>{render_input_cards(settlements)}</div>"
        f"{render_input_health_panel(state.get('input_health'))}"
        f"{render_model_input_audit(settlements)}"
        f"{render_group_model_input_audit(settlements)}"
    )
    table_section = f"""
      <section class="table-section surface-panel">
        <div class='section-head'>
          <div>
            <span class="section-kicker">خروجی مدل اصلی</span>
            <h2>لیست نرخ سکه و مسکوکات</h2>
          </div>
          <span class='badge'>برآورد نقدی و فردایی</span>
        </div>
        <div class='table-wrap'>
          <table>
            <thead>
              <tr>
                <th>نوع کالا</th>
                <th>نرخ نقدی (تومان)</th>
                <th>نرخ فردایی (تومان)</th>
              </tr>
            </thead>
            <tbody>{render_combined_rate_rows(settlements)}</tbody>
          </table>
        </div>
      </section>
    """
    unified_gold_intel_html = render_unified_gold_command_center(
        state, charts_path=charts_path
    )
    freshness_section = f"""
      <div class="meta-time">
        <span>آخرین بروزرسانی</span>
        <strong>{generated}</strong>
        <small>بازهٔ داده: {window_start} تا {window_end}</small>
      </div>
    """
    if estimate_fragment:
        return f"""
        <div id="freshness-fragment">{freshness_section}</div>
        <div id="ticker-fragment">
          <div class="top-ticker">
            {ticker_cards}
          </div>
        </div>
        <div id="table-fragment">
          {table_section}
        </div>
        <div id="gold-tab-pills-fragment">{_render_workspace_gold_pills(state)}</div>
        <div id="chart-tab-pills-fragment">{_render_workspace_chart_pills(state)}</div>
        <div id="bubble-shadow-tab-pills-fragment">{_render_workspace_bubble_shadow_pills()}</div>
        <div id="gold-intel-fragment">{unified_gold_intel_html}</div>
        """.encode("utf-8")

    manual_panel_html = render_manual_entry_panel(
        state,
        manual_path=manual_path,
        write_enabled=write_enabled,
        flash=flash,
        open_manual_offers=open_manual_offers or [],
    )

    control = group_live_control or {
        "enabled": True,
        "disabled_since_utc": None,
        "changed_at_utc": None,
    }
    group_live_enabled = bool(control.get("enabled", True))
    control_action = "disconnect" if group_live_enabled else "connect"
    control_title = (
        "رویدادهای زندهٔ گروه‌های سکه به مدل متصل هستند"
        if group_live_enabled
        else "رویدادهای زندهٔ گروه‌های سکه از مدل قطع هستند"
    )
    control_detail = (
        "آفرها و معاملات گروه همچنان در سمت راست صفحه نمایش داده می‌شوند."
        if group_live_enabled
        else "رویدادها همچنان ذخیره و نمایش داده می‌شوند؛ با اتصال مجدد همهٔ رویدادهای صف‌شده وارد تخمین می‌شوند."
    )
    control_time = control.get("changed_at_utc")
    group_control_html = f"""
    <section class="group-control-card">
      <div class="group-control-copy">
        <div class="section-head">
          <h2>کنترل ورودی گروه‌های سکه</h2>
          <span class="badge {'group-connected' if group_live_enabled else 'group-disconnected'}">
            {'متصل' if group_live_enabled else 'قطع'}
          </span>
        </div>
        <strong>{html.escape(control_title)}</strong>
        <small>{html.escape(control_detail)}</small>
        <small>داده‌های تاریخی گروه‌ها و آموزش مدل در هر دو حالت فعال باقی می‌مانند.</small>
        {f"<small>آخرین تغییر: {html.escape(fa_datetime(str(control_time)))}</small>" if control_time else ""}
      </div>
      <form method="post" action="{html.escape(group_live_control_path)}">
        <input type="hidden" name="action" value="{control_action}">
        <button class="nav-btn {'secondary' if group_live_enabled else ''}" type="submit">
          {'قطع اتصال رویدادهای زنده' if group_live_enabled else 'اتصال و اعمال رویدادهای صف‌شده'}
        </button>
      </form>
    </section>
    """

    user_badge = (
        f"<span class='user-label'><span class='user-avatar' aria-hidden='true'>◉</span>"
        f"<span>کاربر <strong>{html.escape(user_session or 'bahar')}</strong></span></span>"
    )
    logout_btn = f"<a class='nav-btn secondary' href='{html.escape(logout_path)}'>خروج</a>"

    if page == "manual":
        navigation = (
            f"<nav class='header-actions' aria-label='ناوبری داشبورد'>{user_badge} "
            f"<a class='nav-btn secondary' href='{html.escape('/' + manual_path.strip('/').rsplit('/', 1)[0])}'>"
            f"بازگشت به داشبورد</a> {logout_btn}</nav>"
        )
        page_content = manual_panel_html
        refresh_script = ""
    else:
        navigation = (
            f"<nav class='header-actions' aria-label='ناوبری داشبورد'>{user_badge} "
            f"<a class='nav-btn secondary' href='{html.escape(shadow_path)}'>مدل‌های سایه</a> "
            f"<a class='nav-btn secondary' href='{html.escape(condition_review_path)}'>بازبینی شروط</a> "
            f"<a class='nav-btn secondary' href='{html.escape(analytics_path + '#parser-review-ledger')}'>بازبینی parser</a> "
            f"<a class='nav-btn' href='{html.escape(manual_path)}'>ثبت دستی آفر</a> "
            f"{logout_btn}</nav>"
        )
        workspace_page = (
            "charts"
            if page == "charts"
            else "bubble-shadow"
            if page == "bubble_shadow"
            else "gold-intelligence"
            if page == "gold_intelligence"
            else "home"
        )
        coins_active = workspace_page == "home"
        gold_active = workspace_page == "gold-intelligence"
        charts_active = workspace_page == "charts"
        bubble_shadow_active = workspace_page == "bubble-shadow"
        coins_hidden = "" if coins_active else " hidden"
        gold_hidden = "" if gold_active else " hidden"
        charts_hidden = "" if charts_active else " hidden"
        bubble_shadow_hidden = "" if bubble_shadow_active else " hidden"
        coins_tab_html = (
            f"<a class='workspace-tab{' is-active' if coins_active else ''}' role='tab'"
            f" aria-selected=\"{'true' if coins_active else 'false'}\""
            f" data-workspace-tab=\"coins\" href=\"{html.escape(home_path)}\">"
            "<span class='workspace-tab-kicker'>تب ۱ · تخمین بازار سکه</span>"
            f"<strong>{html.escape(COINS_WORKSPACE_TITLE_FA)}</strong>"
            f"<small>{html.escape(COINS_WORKSPACE_META_FA)}</small>"
            "</a>"
        )
        gold_tab_html = (
            f"<a class='workspace-tab{' is-active' if gold_active else ''}' role='tab'"
            f" aria-selected=\"{'true' if gold_active else 'false'}\""
            f" data-workspace-tab=\"gold-intel\" href=\"{html.escape(gold_intel_path)}\">"
            "<span class='workspace-tab-kicker'>تب ۲ · هوش طلا و بازارهای جهان</span>"
            f"<strong>{html.escape(GOLD_WORKSPACE_TITLE_FA)}</strong>"
            f"<small>{html.escape(GOLD_WORKSPACE_META_FA)}</small>"
            f"<span id='workspace-gold-pills'>{_render_workspace_gold_pills(state)}</span>"
            "</a>"
        )
        charts_tab_html = (
            f"<a class='workspace-tab{' is-active' if charts_active else ''}' role='tab'"
            f" aria-selected=\"{'true' if charts_active else 'false'}\""
            f" data-workspace-tab=\"charts\" href=\"{html.escape(charts_path)}\">"
            "<span class='workspace-tab-kicker'>تب ۳ · نمودار کندل‌استیک و تکنیکال</span>"
            f"<strong>{html.escape(CHARTS_WORKSPACE_TITLE_FA)}</strong>"
            f"<small>{html.escape(CHARTS_WORKSPACE_META_FA)}</small>"
            f"<span id='workspace-chart-pills'>{_render_workspace_chart_pills(state)}</span>"
            "</a>"
        )
        bubble_shadow_tab_html = (
            f"<a class='workspace-tab{' is-active' if bubble_shadow_active else ''}' role='tab'"
            f" aria-selected=\"{'true' if bubble_shadow_active else 'false'}\""
            f" data-workspace-tab=\"bubble-shadow\" href=\"{html.escape(bubble_shadow_path)}\">"
            "<span class='workspace-tab-kicker'>تب ۴ · آزمایشگاه حباب Shadow (خواندنی)</span>"
            f"<strong>{html.escape(BUBBLE_SHADOW_WORKSPACE_TITLE_FA)}</strong>"
            f"<small>{html.escape(BUBBLE_SHADOW_WORKSPACE_META_FA)}</small>"
            f"<span id='workspace-bubble-shadow-pills'>{_render_workspace_bubble_shadow_pills()}</span>"
            "</a>"
        )
        charts_studio_html = render_herat_gold_charts_studio(
            charts_path=charts_path,
            charts_data_path=charts_data_path,
            autostart=charts_active,
        )
        bubble_shadow_panel_html = render_bubble_shadow_panel(
            bubble_shadow_path=bubble_shadow_path,
            bubble_shadow_data_path=bubble_shadow_data_path,
            offer_rent_time_v2_path=offer_rent_time_v2_path,
            offer_rent_time_v3_gpu_path=offer_rent_time_v3_gpu_path,
            herat_ta_v2_path=herat_ta_v2_path,
            autostart=bubble_shadow_active,
        )
        activity_html = (
            render_group_activity_fragment(
                conversation_db, input_health=state.get("input_health")
            )
            if conversation_db
            else ""
        )
        page_content = f"""
        <nav class="workspace-tabs" role="tablist" aria-label="تب‌های اصلی داشبورد">
          {coins_tab_html}
          {gold_tab_html}
          {charts_tab_html}
          {bubble_shadow_tab_html}
        </nav>
        <section id="workspace-panel-coins" class="workspace-panel" data-workspace-panel="coins"{coins_hidden}>
          <section class="market-pulse surface-panel" aria-labelledby="market-pulse-title">
            <div class="section-head">
              <div>
                <span class="section-kicker">ورودی‌های زنده</span>
                <h2 id="market-pulse-title">نبض بازار</h2>
              </div>
              <span class="badge badge-live"><span aria-hidden="true">●</span> جریان داده</span>
            </div>
            <div id="ticker-content">
              <div class="top-ticker">{ticker_cards}</div>
            </div>
          </section>
          {group_control_html}
          <div class="dashboard-grid">
            <div class="main-column">
              <div id="estimate-content">{table_section}</div>
            </div>
            <div class="side-column">
              <div id="activity-content">{activity_html}</div>
            </div>
          </div>
        </section>
        <section id="workspace-panel-gold-intel" class="workspace-panel workspace-panel-wide" data-workspace-panel="gold-intel"{gold_hidden}>
          <div id="gold-intel-content">{unified_gold_intel_html}</div>
        </section>
        <section id="workspace-panel-charts" class="workspace-panel workspace-panel-wide" data-workspace-panel="charts"{charts_hidden}>
          <div id="charts-content">{charts_studio_html}</div>
        </section>
        <section id="workspace-panel-bubble-shadow" class="workspace-panel workspace-panel-wide" data-workspace-panel="bubble-shadow"{bubble_shadow_hidden}>
          <div id="bubble-shadow-content">{bubble_shadow_panel_html}</div>
        </section>"""
        refresh_script = "window.setInterval(refreshEstimateView, 15000); window.setInterval(refreshActivityView, 15000);"

    document = f"""<!doctype html>
<html lang="fa" dir="rtl">
<head>
<meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>سامانه تخمین و تحلیل نرخ سکه</title>
<style>
:root {{
  --bg-deep: #0b1329;
  --bg-surface: rgba(15, 23, 42, 0.85);
  --bg-card: #141f36;
  --border-line: rgba(255, 255, 255, 0.08);
  --border-gold: rgba(245, 158, 11, 0.35);
  --border-gold-glow: 0 0 15px rgba(245, 158, 11, 0.12);
  --text-main: #f8fafc;
  --text-sub: #94a3b8;
  --accent-gold: #f59e0b;
  --accent-cyan: #06b6d4;
  --accent-emerald: #10b981;
  --accent-rose: #f43f5e;
  --accent-indigo: #6366f1;
}}
* {{ box-sizing: border-box; }}
body {{
  margin: 0;
  background: radial-gradient(circle at 50% -10%, #1e1b4b 0%, #0b1329 70%);
  color: var(--text-main);
  font-family: Vazirmatn, system-ui, -apple-system, sans-serif;
  line-height: 1.5;
  min-height: 100vh;
}}
.wrap {{
  width: min(1440px, 96%);
  margin: 16px auto 40px;
}}
header {{
  display: flex;
  justify-content: space-between;
  align-items: center;
  gap: 16px;
  margin-bottom: 16px;
  padding: 14px 20px;
  background: var(--bg-surface);
  backdrop-filter: blur(20px);
  border: 1px solid var(--border-gold);
  box-shadow: var(--border-gold-glow);
  border-radius: 16px;
}}
.header-brand {{
  display: flex;
  align-items: center;
  gap: 12px;
}}
.logo-badge {{
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 40px;
  height: 40px;
  border-radius: 12px;
  background: linear-gradient(135deg, rgba(245, 158, 11, 0.25), rgba(99, 102, 241, 0.25));
  border: 1px solid var(--accent-gold);
  font-size: 20px;
}}
h1 {{
  margin: 0;
  font-size: 20px;
  font-weight: 800;
  background: linear-gradient(135deg, #ffffff 40%, var(--accent-gold) 100%);
  -webkit-background-clip: text;
  -webkit-text-fill-color: transparent;
}}
.status-pill {{
  display: inline-flex;
  align-items: center;
  gap: 6px;
  padding: 3px 10px;
  border-radius: 99px;
  background: rgba(16, 185, 129, 0.12);
  border: 1px solid rgba(16, 185, 129, 0.3);
  color: var(--accent-emerald);
  font-size: 12px;
  font-weight: 600;
}}
.status-dot {{
  width: 7px;
  height: 7px;
  border-radius: 50%;
  background: var(--accent-emerald);
  box-shadow: 0 0 8px var(--accent-emerald);
  animation: pulse 2s infinite;
}}
@keyframes pulse {{
  0% {{ opacity: 0.6; transform: scale(0.95); }}
  50% {{ opacity: 1; transform: scale(1.15); }}
  100% {{ opacity: 0.6; transform: scale(0.95); }}
}}
.meta {{
  display: flex;
  align-items: center;
  gap: 16px;
}}
.meta-time {{
  color: var(--text-sub);
  font-size: 12px;
  line-height: 1.4;
  text-align: left;
}}
.nav-btn {{
  display: inline-flex;
  align-items: center;
  gap: 6px;
  padding: 8px 16px;
  border-radius: 10px;
  background: linear-gradient(135deg, var(--accent-indigo), #4f46e5);
  color: #ffffff;
  font-weight: 700;
  font-size: 13px;
  text-decoration: none;
  box-shadow: 0 6px 18px rgba(99, 102, 241, 0.3);
  transition: all 0.2s ease;
  border: none;
  cursor: pointer;
}}
.nav-btn:hover {{
  transform: translateY(-2px);
  box-shadow: 0 10px 22px rgba(99, 102, 241, 0.4);
}}
.nav-btn.secondary {{
  background: rgba(255, 255, 255, 0.08);
  border: 1px solid var(--border-line);
  color: var(--text-main);
  box-shadow: none;
}}

/* Top full-width horizontal ticker strip */
.top-ticker {{
  margin-bottom: 16px;
}}
.inputs {{
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(180px, 1fr));
  gap: 12px;
}}
.input-card {{
  display: flex;
  flex-direction: column;
  padding: 12px 14px;
  border-radius: 12px;
  background: var(--bg-card);
  border: 1px solid var(--border-gold);
  box-shadow: var(--border-gold-glow);
  transition: all 0.2s ease;
  min-width: 0;
}}
.input-card:hover {{
  transform: translateY(-2px);
  border-color: var(--accent-gold);
}}
.input-card span {{
  color: var(--text-sub);
  font-size: 12px;
  font-weight: 600;
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}}
.input-card strong {{
  font-size: 19px;
  font-weight: 800;
  margin: 3px 0;
  color: var(--text-main);
  direction: ltr;
  text-align: right;
}}
.input-card small {{
  color: var(--text-sub);
  font-size: 11px;
  opacity: 0.85;
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}}
.input-card.observed {{
  border-color: rgba(16, 185, 129, 0.4);
  background: linear-gradient(180deg, rgba(16, 185, 129, 0.08) 0%, var(--bg-card) 100%);
}}
.input-card.observed strong {{
  color: var(--accent-emerald);
}}
.input-card.estimated {{
  border-color: var(--border-gold);
  background: linear-gradient(180deg, rgba(245, 158, 11, 0.08) 0%, var(--bg-card) 100%);
}}
.input-card.estimated strong {{
  color: var(--accent-gold);
}}
.input-card.no-data strong, .missing {{
  color: var(--accent-rose);
}}
.group-control-card {{
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 18px;
  background: var(--bg-surface);
  border: 1px solid var(--border-line);
  border-radius: 16px;
  padding: 16px 18px;
  margin-bottom: 16px;
  box-shadow: 0 12px 30px rgba(0, 0, 0, 0.20);
}}
.group-control-copy {{
  display: flex;
  flex-direction: column;
  gap: 3px;
}}
.group-control-copy .section-head {{ margin-bottom: 3px; }}
.group-control-copy strong {{ font-size: 13px; }}
.group-control-copy small {{ color: var(--text-sub); font-size: 11px; }}
.group-connected {{
  color: var(--accent-emerald);
  border-color: rgba(16, 185, 129, 0.35);
  background: rgba(16, 185, 129, 0.12);
}}
.group-disconnected {{
  color: var(--accent-rose);
  border-color: rgba(244, 63, 94, 0.35);
  background: rgba(244, 63, 94, 0.12);
}}

/* 2-Column Split Dashboard Layout */
.dashboard-grid {{
  display: grid;
  grid-template-columns: minmax(0, 1.75fr) minmax(320px, 1.25fr);
  gap: 16px;
  align-items: start;
}}
section {{
  background: var(--bg-surface);
  backdrop-filter: blur(16px);
  border: 1px solid var(--border-line);
  border-radius: 16px;
  padding: 18px;
  margin-bottom: 16px;
  box-shadow: 0 12px 30px rgba(0, 0, 0, 0.25);
}}
.section-head {{
  display: flex;
  align-items: center;
  justify-content: space-between;
  margin-bottom: 14px;
}}
h2 {{
  margin: 0;
  font-size: 16px;
  font-weight: 800;
  color: var(--text-main);
  display: flex;
  align-items: center;
  gap: 8px;
}}
.badge {{
  display: inline-block;
  padding: 3px 10px;
  border-radius: 99px;
  background: rgba(6, 182, 212, 0.12);
  border: 1px solid rgba(6, 182, 212, 0.3);
  color: var(--accent-cyan);
  font-size: 11px;
  font-weight: 600;
}}
.table-wrap {{
  overflow-x: auto;
  border-radius: 12px;
  border: 1px solid var(--border-line);
}}
table {{
  width: 100%;
  border-collapse: collapse;
  white-space: nowrap;
}}
th {{
  background: rgba(15, 23, 42, 0.95);
  padding: 12px 14px;
  color: var(--text-sub);
  font-size: 12px;
  font-weight: 700;
  text-align: right;
  border-bottom: 1px solid var(--border-line);
}}
td {{
  padding: 12px 14px;
  border-bottom: 1px solid var(--border-line);
  font-size: 13.5px;
}}
tr:last-child td {{
  border-bottom: none;
}}
tr:hover td {{
  background: rgba(255, 255, 255, 0.03);
}}
.rate-cell {{
  min-width: 180px;
}}
.rate-cell strong {{
  display: block;
  font-size: 17px;
  font-weight: 800;
  color: var(--accent-gold);
  direction: ltr;
  text-align: right;
}}
.rate-cell small {{
  display: block;
  color: var(--text-sub);
  font-size: 11px;
  margin-top: 1px;
  direction: ltr;
  text-align: right;
}}

/* Manual Form & Activity Layout */
.manual-section {{
  display: flex;
  flex-direction: column;
  gap: 14px;
}}
.manual-form {{
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  gap: 12px;
  padding: 16px;
  border-radius: 14px;
  background: var(--bg-card);
  border: 1px solid var(--border-gold);
}}
.form-title {{
  margin: 0;
  grid-column: 1 / -1;
  font-size: 14px;
  font-weight: 800;
  color: var(--accent-gold);
  border-bottom: 1px solid var(--border-line);
  padding-bottom: 6px;
}}
.manual-form label {{
  display: flex;
  flex-direction: column;
  gap: 4px;
  color: var(--text-sub);
  font-size: 12px;
  font-weight: 600;
}}
.manual-form input, .manual-form select, .manual-form textarea {{
  width: 100%;
  padding: 8px 10px;
  border-radius: 8px;
  border: 1px solid var(--border-line);
  background: rgba(15, 23, 42, 0.85);
  color: var(--text-main);
  font-family: inherit;
  font-size: 13px;
  transition: all 0.2s ease;
}}
.manual-form input:focus, .manual-form select:focus, .manual-form textarea:focus {{
  outline: none;
  border-color: var(--accent-indigo);
  box-shadow: 0 0 0 2px rgba(99, 102, 241, 0.25);
}}
.manual-form textarea {{
  resize: vertical;
}}
.manual-form .check {{
  flex-direction: row;
  align-items: center;
  gap: 6px;
  color: var(--text-main);
}}
.manual-form .check input {{
  width: auto;
}}
.manual-form .wide {{
  grid-column: 1 / -1;
}}
button {{
  padding: 10px 16px;
  border-radius: 8px;
  background: linear-gradient(135deg, var(--accent-indigo), #4f46e5);
  color: #ffffff;
  font-weight: 700;
  font-family: inherit;
  font-size: 13px;
  border: none;
  cursor: pointer;
  transition: all 0.2s ease;
}}
button:hover {{
  opacity: 0.92;
  transform: translateY(-1px);
}}
button.secondary {{
  background: rgba(255, 255, 255, 0.08);
  border: 1px solid var(--border-line);
  color: var(--accent-cyan);
}}
button:disabled, input:disabled, select:disabled, textarea:disabled {{
  opacity: 0.5;
  cursor: not-allowed;
  transform: none !important;
}}
.manual-help {{
  margin: 0;
  color: var(--text-sub);
  font-size: 11px;
  line-height: 1.5;
}}
.manual-effect {{
  border: 1px solid var(--border-line);
  border-radius: 14px;
  padding: 14px;
  background: var(--bg-card);
}}
.manual-effect h3 {{
  margin: 0 0 6px;
  color: var(--accent-cyan);
  font-size: 14px;
}}
.effect-grid {{
  display: flex;
  flex-direction: column;
  gap: 10px;
  margin-top: 10px;
}}
.effect-card {{
  border-top: 1px solid var(--border-line);
  padding-top: 8px;
}}
.effect-card h3 {{
  font-size: 13px;
  color: var(--accent-gold);
}}
.effect-card ul {{
  padding: 0;
  margin: 0;
  list-style: none;
}}
.effect-card li {{
  padding: 4px 0;
  font-size: 12px;
}}
.effect-card small {{
  color: var(--text-sub);
}}
.flash {{
  padding: 10px 14px;
  border-radius: 10px;
  font-size: 13px;
  font-weight: 600;
  margin-bottom: 12px;
}}
.flash.success {{
  background: rgba(16, 185, 129, 0.15);
  border: 1px solid rgba(16, 185, 129, 0.3);
  color: #6ee7b7;
}}
.flash.warning {{
  background: rgba(244, 63, 94, 0.15);
  border: 1px solid rgba(244, 63, 94, 0.3);
  color: #fda4af;
}}
.group-grid {{
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(220px, 1fr));
  gap: 12px;
}}
.feed-card {{
  background: var(--bg-card);
  border: 1px solid var(--border-line);
  border-radius: 12px;
  padding: 14px;
}}
.feed-card h3 {{
  font-size: 13px;
  color: var(--accent-gold);
  margin-bottom: 8px;
}}
.feed-card ul {{
  list-style: none;
  margin: 0;
  padding: 0;
}}
.feed-card li {{
  padding: 6px 0;
  border-top: 1px solid var(--border-line);
  font-size: 12px;
}}
.feed-card time, .feed-card small {{
  color: var(--text-sub);
  font-size: 11px;
}}
.activity-freshness {{
  display: block;
  margin: -3px 0 6px;
  font-size: 11px;
}}
.activity-freshness.fresh {{ color: var(--accent-emerald); }}
.activity-freshness.stale {{ color: var(--accent-rose); }}
.fact-status {{
  display: inline-flex;
  margin-inline-start: 4px;
  padding: 1px 6px;
  border-radius: 999px;
  border: 1px solid currentColor;
  font-size: 10px !important;
}}
.fact-status.model {{ color: var(--accent-emerald) !important; }}
.fact-status.audit {{ color: var(--accent-gold) !important; }}
.fact-status.review {{ color: var(--accent-rose) !important; }}
.activity-scope-note {{
  margin: -3px 0 12px;
  color: var(--text-sub);
  font-size: 11px;
  line-height: 1.75;
}}
.group-runtime-summary {{
  margin: 0 0 14px;
  padding: 12px;
  border: 1px solid var(--line);
  border-radius: 14px;
  background: color-mix(in srgb, var(--surface-strong) 84%, transparent);
}}
.group-runtime-summary h3 {{ margin: 0 0 4px; font-size: 13px; }}
.group-runtime-summary > p {{ margin: 0 0 10px; color: var(--text-sub); font-size: 11px; line-height: 1.7; }}
.group-runtime-grid {{ display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 8px; }}
.group-runtime-card {{ display: grid; gap: 5px; padding: 10px; border-radius: 11px; background: var(--surface); }}
.group-runtime-card > div {{ display: flex; justify-content: space-between; gap: 8px; align-items: center; }}
.group-runtime-card small {{ color: var(--text-sub); line-height: 1.65; }}
@media (max-width: 680px) {{ .group-runtime-grid {{ grid-template-columns: 1fr; }} }}
footer {{
  color: var(--text-sub);
  font-size: 12px;
  padding: 16px 4px 0;
  border-top: 1px solid var(--border-line);
  margin-top: 24px;
  line-height: 1.6;
}}
footer code {{
  background: rgba(255, 255, 255, 0.08);
  padding: 2px 6px;
  border-radius: 4px;
  color: var(--accent-gold);
  font-family: monospace;
}}

@media (max-width: 1024px) {{
  .dashboard-grid {{
    grid-template-columns: 1fr;
  }}
  .group-control-card {{
    align-items: flex-start;
    flex-direction: column;
  }}
}}
@media (max-width: 850px) {{
  header {{
    flex-direction: column;
    align-items: flex-start;
  }}
  .meta {{
    width: 100%;
    justify-content: space-between;
  }}
}}
.gold-intel-panel {{
  margin-top: 18px;
  border: 1px solid var(--border-gold);
  box-shadow: var(--border-gold-glow);
}}
.gold-intel-panel h3 {{
  margin: 16px 0 8px;
  font-size: 14px;
  color: var(--text-sub);
  font-weight: 600;
}}
.gold-intel-badges {{
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
  align-items: center;
  justify-content: flex-end;
}}
.gold-pulse-badge {{
  display: inline-flex;
  align-items: center;
  padding: 4px 10px;
  border-radius: 999px;
  border: 1px solid var(--border-line);
  font-size: 11px;
  color: var(--text-sub);
  background: rgba(148, 163, 184, 0.08);
}}
.gold-pulse-badge.gold-pulse-spoof_risk,
.gold-pulse-badge.gold-pulse-rotation_alert {{
  color: #fca5a5;
  border-color: rgba(244, 63, 94, 0.35);
  background: rgba(244, 63, 94, 0.12);
}}
.gold-pulse-badge.gold-pulse-bullish_pulse {{
  color: #6ee7b7;
  border-color: rgba(16, 185, 129, 0.32);
  background: rgba(16, 185, 129, 0.12);
}}
.gold-pulse-badge.gold-pulse-bearish_pulse {{
  color: #fcd34d;
  border-color: rgba(245, 158, 11, 0.32);
  background: rgba(245, 158, 11, 0.12);
}}
.gold-intel-grid {{
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(220px, 1fr));
  gap: 10px;
}}
.gold-intel-card {{
  display: grid;
  gap: 4px;
  padding: 12px;
  border-radius: 12px;
  background: var(--bg-card);
  border: 1px solid var(--border-line);
}}
.gold-intel-card span {{
  font-size: 11px;
  color: var(--text-sub);
}}
.gold-intel-card strong {{
  font-size: 17px;
  color: var(--accent-gold);
}}
.gold-intel-card small {{
  font-size: 11px;
  color: var(--text-sub);
  line-height: 1.6;
}}
.research-forecast-table td small {{
  display: block;
  margin-top: 3px;
  color: var(--text-sub);
}}
.research-factor-card h4, .research-factor-card p {{
  margin: 0;
}}
.research-factor-card ul {{
  display: grid;
  gap: 5px;
  padding-inline-start: 18px;
  margin: 4px 0 0;
  font-size: 12px;
}}
.research-factor-card b {{
  white-space: nowrap;
}}
.research-help {{
  color: var(--text-sub);
  font-size: 12px;
  margin: 0 0 10px;
}}
.gold-horizon-grid {{
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(230px, 1fr));
  gap: 10px;
}}
.gold-horizon-card {{
  display: grid;
  gap: 4px;
  padding: 10px 12px;
  border-radius: 12px;
  background: rgba(15, 23, 42, 0.55);
  border: 1px solid var(--border-line);
  text-align: center;
}}
.gold-horizon-card span {{
  font-size: 11px;
  color: var(--text-sub);
}}
.gold-horizon-card strong {{
  font-size: 13px;
}}
.gold-horizon-card em {{
  font-style: normal;
  font-size: 15px;
  color: var(--accent-cyan);
}}
.gold-horizon-card small {{
  font-size: 11px;
  color: var(--text-sub);
}}
.gold-experimental {{
  margin-inline-start: 6px;
  padding: 1px 6px;
  border-radius: 999px;
  border: 1px solid rgba(245, 158, 11, 0.3);
  color: var(--accent-gold);
  font-size: 9px;
}}
.gold-submarket-table td,
.gold-submarket-table th {{
  font-size: 12px;
  white-space: nowrap;
}}
.gold-driver-list {{
  margin-top: 8px;
  display: grid;
  gap: 6px;
  border-top: 1px dashed var(--border-line);
  padding-top: 8px;
  text-align: right;
}}
.gold-driver-head {{
  font-size: 10px;
  color: var(--text-sub);
  opacity: 0.9;
}}
.gold-driver-grid {{
  display: grid;
  gap: 4px;
}}
.gold-driver-chip {{
  display: grid;
  grid-template-columns: 1fr auto;
  gap: 2px 8px;
  padding: 4px 8px;
  border-radius: 8px;
  background: rgba(148, 163, 184, 0.08);
  border: 1px solid var(--border-line);
  font-size: 10px;
  line-height: 1.5;
}}
.gold-driver-chip b {{
  font-weight: 600;
  color: var(--text-main);
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}}
.gold-driver-chip em,
.gold-driver-chip i {{
  font-style: normal;
  direction: ltr;
  font-size: 10px;
}}
.gold-driver-chip small {{
  font-size: 9px;
  opacity: 0.8;
}}
.gold-driver-chip i {{
  grid-column: 1 / -1;
  color: var(--text-sub);
}}
.gold-driver-up em {{
  color: #6ee7b7;
}}
.gold-driver-down em {{
  color: #fca5a5;
}}
.gold-driver-flat em {{
  color: var(--text-sub);
}}
.gold-calibration-bar {{
  margin: 14px 0 4px;
  padding: 10px 12px;
  border-radius: 12px;
  border: 1px solid var(--border-line);
  background: rgba(15, 23, 42, 0.5);
  display: grid;
  gap: 8px;
}}
.gold-calibration-ok {{
  border-color: rgba(16, 185, 129, 0.35);
}}
.gold-calibration-warn {{
  border-color: rgba(245, 158, 11, 0.35);
}}
.gold-calibration-title {{
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
  align-items: center;
}}
.gold-calibration-title strong {{
  font-size: 12px;
  color: var(--accent-gold);
}}
.gold-calibration-grid {{
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(160px, 1fr));
  gap: 6px;
}}
.gold-calibration-chip {{
  display: grid;
  gap: 2px;
  padding: 6px 8px;
  border-radius: 8px;
  background: rgba(148, 163, 184, 0.08);
  border: 1px solid var(--border-line);
}}
.gold-calibration-chip b {{
  font-size: 11px;
  color: var(--text-main);
}}
.gold-calibration-chip small {{
  font-size: 10px;
  color: var(--text-sub);
}}
.gold-horizon-card .gold-driver-list {{
  text-align: right;
}}
.macro-intel-panel {{
  margin-top: 18px;
  border: 1px solid var(--border-gold);
  box-shadow: var(--border-gold-glow);
}}
.macro-intel-badges {{
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
  align-items: center;
  justify-content: flex-end;
}}
.macro-warning {{
  font-size: 10px;
  color: #fcd34d;
  border: 1px solid rgba(245, 158, 11, 0.35);
  background: rgba(245, 158, 11, 0.12);
  padding: 3px 8px;
  border-radius: 999px;
}}
.macro-section {{
  margin-top: 16px;
}}
.macro-section-head {{
  display: flex;
  flex-direction: column;
  gap: 4px;
  margin-bottom: 8px;
}}
.macro-section-head h3 {{
  margin: 0;
  font-size: 13px;
  color: var(--text-sub);
  font-weight: 600;
}}
.macro-section-head small {{
  font-size: 11px;
  color: var(--text-sub);
  opacity: 0.85;
}}
.macro-spotlight-grid {{
  display: grid;
  gap: 12px;
}}
.macro-spotlight-card {{
  border: 1px solid var(--border-line);
  border-radius: 14px;
  background: var(--bg-card);
  padding: 12px;
  display: grid;
  gap: 10px;
}}
.macro-spotlight-head {{
  display: grid;
  gap: 4px;
}}
.macro-spotlight-head h3 {{
  margin: 0;
  font-size: 15px;
  color: var(--text-main);
}}
.macro-spotlight-head small {{
  font-size: 11px;
  color: var(--text-sub);
}}
.macro-region-badge {{
  display: inline-flex;
  width: fit-content;
  padding: 2px 8px;
  border-radius: 999px;
  font-size: 10px;
  color: var(--accent-gold);
  border: 1px solid var(--border-gold);
  background: rgba(245, 158, 11, 0.08);
}}
.macro-consensus-row {{
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
  font-size: 11px;
  color: var(--text-sub);
  align-items: center;
}}
.macro-consensus-row b {{
  color: var(--text-main);
  direction: ltr;
}}
.macro-bias-badge {{
  margin-inline-start: auto;
  padding: 2px 10px;
  border-radius: 999px;
  font-size: 10px;
  border: 1px solid var(--border-line);
}}
.macro-bias-up {{
  color: #6ee7b7;
  border-color: rgba(16, 185, 129, 0.35);
  background: rgba(16, 185, 129, 0.12);
}}
.macro-bias-down {{
  color: #fca5a5;
  border-color: rgba(244, 63, 94, 0.35);
  background: rgba(244, 63, 94, 0.12);
}}
.macro-bias-volatile {{
  color: #fcd34d;
  border-color: rgba(245, 158, 11, 0.35);
  background: rgba(245, 158, 11, 0.12);
}}
.macro-bias-domestic {{
  color: #93c5fd;
  border-color: rgba(59, 130, 246, 0.35);
  background: rgba(59, 130, 246, 0.12);
}}
.macro-step {{
  display: grid;
  gap: 8px;
  padding: 10px;
  border-radius: 12px;
  background: rgba(15, 23, 42, 0.5);
  border: 1px solid var(--border-line);
}}
.macro-step h4 {{
  margin: 0;
  font-size: 12px;
  color: var(--accent-cyan);
}}
.macro-summary {{
  margin: 0;
  font-size: 12px;
  line-height: 1.8;
  color: var(--text-main);
}}
.macro-scenario-grid {{
  display: grid;
  grid-template-columns: repeat(3, minmax(0, 1fr));
  gap: 6px;
}}
.macro-scenario-cell {{
  display: grid;
  gap: 2px;
  padding: 8px;
  border-radius: 10px;
  background: rgba(148, 163, 184, 0.08);
  border: 1px solid var(--border-line);
}}
.macro-scenario-cell span {{
  font-size: 10px;
  color: var(--text-sub);
}}
.macro-scenario-cell strong {{
  font-size: 12px;
  color: var(--accent-gold);
  direction: ltr;
}}
.macro-scenario-cell em,
.macro-scenario-cell i {{
  font-style: normal;
  font-size: 11px;
  direction: ltr;
  color: var(--text-main);
}}
.macro-scenario-cell i {{
  color: var(--accent-cyan);
}}
.macro-scenario-cell small {{
  font-size: 9px;
  color: var(--text-sub);
  margin-inline-start: 3px;
}}
.macro-domestic-effect {{
  font-size: 10px;
  color: #93c5fd;
  direction: rtl;
}}
.macro-polarity-note {{
  font-size: 10px;
  color: var(--text-sub);
  line-height: 1.7;
}}
.macro-vote-row {{
  display: flex;
  gap: 10px;
  font-size: 11px;
}}
.macro-vote-up {{
  color: #6ee7b7;
}}
.macro-vote-down {{
  color: #fca5a5;
}}
.macro-conclusion {{
  margin: 0;
  font-size: 12px;
  line-height: 1.8;
  color: var(--text-main);
}}
.macro-evidence-table th,
.macro-evidence-table td {{
  font-size: 11px;
}}
.macro-note-cell {{
  min-width: 200px;
  white-space: normal;
}}
.macro-ltr {{
  direction: ltr;
  text-align: right;
  white-space: nowrap;
}}
.macro-signal-chip {{
  display: inline-flex;
  padding: 1px 8px;
  border-radius: 999px;
  font-size: 10px;
  border: 1px solid var(--border-line);
}}
.macro-signal-up {{
  color: #6ee7b7;
  border-color: rgba(16, 185, 129, 0.35);
}}
.macro-signal-down {{
  color: #fca5a5;
  border-color: rgba(244, 63, 94, 0.35);
}}
.macro-signal-flat {{
  color: var(--text-sub);
}}
.macro-calendar-table td,
.macro-calendar-table th {{
  font-size: 11px;
  white-space: nowrap;
}}
.macro-importance {{
  display: inline-flex;
  padding: 1px 8px;
  border-radius: 999px;
  font-size: 10px;
  border: 1px solid var(--border-line);
}}
.macro-importance-high {{
  color: #fca5a5;
  border-color: rgba(244, 63, 94, 0.35);
}}
.macro-importance-medium {{
  color: #fcd34d;
  border-color: rgba(245, 158, 11, 0.35);
}}
.macro-importance-low {{
  color: var(--text-sub);
}}
.macro-effect-up {{
  color: #6ee7b7;
}}
.macro-effect-down {{
  color: #fca5a5;
}}
.macro-effect-volatile {{
  color: #fcd34d;
}}
.macro-news-grid {{
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(280px, 1fr));
  gap: 10px;
}}
.macro-news-card {{
  display: grid;
  gap: 6px;
  padding: 10px;
  border-radius: 12px;
  background: var(--bg-card);
  border: 1px solid var(--border-line);
}}
.macro-news-card p {{
  margin: 0;
  font-size: 12px;
  line-height: 1.8;
  color: var(--text-main);
}}
.macro-news-card small {{
  font-size: 10px;
  color: var(--text-sub);
}}
.macro-news-meta {{
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
  align-items: center;
}}
.macro-topic-chip {{
  padding: 1px 8px;
  border-radius: 999px;
  font-size: 10px;
  color: var(--accent-cyan);
  border: 1px solid rgba(34, 211, 238, 0.3);
  background: rgba(34, 211, 238, 0.08);
}}
.macro-impact-badge {{
  padding: 1px 8px;
  border-radius: 999px;
  font-size: 10px;
  border: 1px solid var(--border-line);
}}
.macro-impact-up {{
  color: #6ee7b7;
  border-color: rgba(16, 185, 129, 0.35);
}}
.macro-impact-down {{
  color: #fca5a5;
  border-color: rgba(244, 63, 94, 0.35);
}}
.macro-impact-volatile {{
  color: #fcd34d;
  border-color: rgba(245, 158, 11, 0.35);
}}
@media (max-width: 720px) {{
  .macro-scenario-grid {{
    grid-template-columns: 1fr;
  }}
}}
{WORKSPACE_TABS_CSS}
{HERAT_GOLD_CHARTS_CSS}
{BUBBLE_SHADOW_CSS}
{INTEL_TERMINAL_CSS}
{MELTED_GOLD_VIEW_CSS}
{ESTIMATOR_DASHBOARD_POLISH_CSS}
</style>
</head>
<body{' class="workspace-charts-active"' if page == "charts" else ''}>
<main class="wrap">
  <header class="dashboard-hero">
    <div class="header-brand">
      <div class="logo-badge" aria-hidden="true">◈</div>
      <div class="brand-copy">
        <span class="brand-kicker">مرکز پایش بازار</span>
        <h1>سامانه <span>تخمین نرخ سکه</span></h1>
        <div class="status-pill {service_status_class}">
          <span class="status-dot"></span>
          وضعیت سرویس: {service_status}
        </div>
      </div>
    </div>
    <div class="meta">
      <div id="freshness-content">{freshness_section}</div>
      {navigation}
    </div>
  </header>
  {page_content}
  <footer>
    این سامانه یک ابزار تحلیل و برآورد هوشمند است و توصیه خرید یا فروش نیست.
    مقدار <code>{NO_DATA_TOKEN}</code> نشان‌دهنده عدم وجود داده واقعی در دقیقه جاری است.
  </footer>
</main>
<script>
async function refreshEstimateView() {{
  try {{
    const response = await fetch({json.dumps(estimate_path)}, {{cache: "no-store"}});
    if (!response.ok) return;
    const html = await response.text();
    const parser = new DOMParser();
    const doc = parser.parseFromString(html, "text/html");
    const newTicker = doc.getElementById("ticker-fragment");
    const newTable = doc.getElementById("table-fragment");
    const newGoldPills = doc.getElementById("gold-tab-pills-fragment");
    const newGoldIntel = doc.getElementById("gold-intel-fragment");
    const newFreshness = doc.getElementById("freshness-fragment");
    if (newFreshness && document.getElementById("freshness-content")) {{
      document.getElementById("freshness-content").innerHTML = newFreshness.innerHTML;
    }}
    if (newTicker && document.getElementById("ticker-content")) {{
      document.getElementById("ticker-content").innerHTML = newTicker.innerHTML;
    }}
    if (newTable && document.getElementById("estimate-content")) {{
      document.getElementById("estimate-content").innerHTML = newTable.innerHTML;
    }}
    if (newGoldPills && document.getElementById("workspace-gold-pills")) {{
      document.getElementById("workspace-gold-pills").innerHTML = newGoldPills.innerHTML;
    }}
    const newChartPills = doc.getElementById("chart-tab-pills-fragment");
    if (newChartPills && document.getElementById("workspace-chart-pills")) {{
      document.getElementById("workspace-chart-pills").innerHTML = newChartPills.innerHTML;
    }}
    const newBubbleShadowPills = doc.getElementById("bubble-shadow-tab-pills-fragment");
    if (newBubbleShadowPills && document.getElementById("workspace-bubble-shadow-pills")) {{
      document.getElementById("workspace-bubble-shadow-pills").innerHTML = newBubbleShadowPills.innerHTML;
    }}
    if (newGoldIntel && document.getElementById("gold-intel-content")) {{
      document.getElementById("gold-intel-content").innerHTML = newGoldIntel.innerHTML;
      applyIntelUiState();
    }}
  }} catch (_) {{}}
}}
async function refreshActivityView() {{
  try {{
    const response = await fetch({json.dumps(activity_path)}, {{cache: "no-store"}});
    if (response.ok) document.getElementById("activity-content").innerHTML = await response.text();
  }} catch (_) {{}}
}}
{GOLD_COMMAND_CENTER_JS}
{MELTED_GOLD_VIEW_JS}
{HERAT_GOLD_CHARTS_JS}
{BUBBLE_SHADOW_JS}
{refresh_script}
document.getElementById("parse-offer-text")?.addEventListener("click", async () => {{
  const raw = document.getElementById("raw-offer-text");
  if (!raw?.value.trim()) return;
  try {{
    const response = await fetch({json.dumps(manual_path + "/parse-text")}, {{
      method: "POST", headers: {{"Content-Type": "text/plain; charset=utf-8"}}, body: raw.value
    }});
    if (!response.ok) return;
    const suggested = await response.json();
    const form = raw.closest("form");
    for (const name of ["commodity", "settlement", "trade_form", "side", "price", "quantity"]) {{
      if (suggested[name] !== null && suggested[name] !== undefined && suggested[name] !== "") {{
        const field = form.elements.namedItem(name);
        if (field) field.value = suggested[name];
      }}
    }}
    if (suggested.time_detected && suggested.offer_time) {{
      const liveField = form.elements.namedItem("offer_live");
      const timeField = form.elements.namedItem("offer_time");
      if (liveField) liveField.checked = false;
      if (timeField) timeField.value = suggested.offer_time;
    }}
    const result = document.getElementById("parse-offer-result");
    if (result) {{
      const warningText = (suggested.warnings || []).map((item) => ({{
        DATE_ADVANCED_FROM_SEQUENCE_ROLLOVER: "تاریخ به‌دلیل عبور توالی به روز بعد منتقل شد",
        NON_MONOTONIC_CLOCK_KEPT_ON_PREVIOUS_DATE: "ساعت از آفر قبلی عقب‌تر بود؛ همان تاریخ قبلی حفظ شد",
        MULTIPLE_PLAUSIBLE_PRICES: "بیش از یک عدد شبیه قیمت بود؛ قیمت پیشنهادی را بررسی کنید",
        SIDE_REQUIRES_REVIEW: "سمت خرید/فروش از متن قطعی نبود",
        FIRST_CLOCK_DATE_INFERRED_AS_PREVIOUS_DAY: "به‌دلیل نبود آفر قبلی، تاریخ روز قبل در نظر گرفته شد"
      }}[item] || item)).join("؛ ");
      const timeText = suggested.time_detected
        ? `زمان پیشنهادی تهران: ${{suggested.offer_time}}`
        : "ساعتی در متن پیدا نشد";
      result.textContent = `${{timeText}}` + (warningText ? ` — توجه: ${{warningText}}` : "");
      result.classList.toggle("missing", Boolean((suggested.warnings || []).length));
    }}
  }} catch (_) {{}}
}});
document.querySelectorAll(".manual-form").forEach((form) => {{
  form.addEventListener("submit", () => {{
    const button = form.querySelector('button[type="submit"]');
    if (button) {{
      button.disabled = true;
      button.textContent = "در حال ثبت…";
    }}
  }});
}});
</script>
</body>
</html>"""
    return document.encode("utf-8")


def render_analytics_page(
    conversation_db: Path,
    *,
    calibration_db: Path = DEFAULT_CALIBRATION_DB,
    feedback_db: Path = DEFAULT_REVIEW_DECISIONS_DB,
    coin_group_staging_db: Path | None = None,
    analytics_path: str = "/analytics",
    home_path: str = "/",
    logout_path: str = "/logout",
    user_session: str | None = None,
    range_type: str = "today",
    start_shamsi: str | None = None,
    end_shamsi: str | None = None,
) -> bytes:
    data = query_user_analytics(
        conversation_db,
        range_type=range_type,
        start_shamsi=start_shamsi,
        end_shamsi=end_shamsi,
    )
    event_audit = query_model_event_audit(
        conversation_db,
        calibration_db,
        feedback_db=feedback_db,
        coin_group_staging_db=coin_group_staging_db,
        range_type=range_type,
        start_shamsi=start_shamsi,
        end_shamsi=end_shamsi,
    )
    event_audit_html = render_model_event_audit(event_audit)

    def btn_active(r: str) -> str:
        return "active-filter" if data["range_type"] == r else ""

    groups_html = []
    for grp in (1, 2):
        gdata = data["groups"].get(grp, {})
        summary = gdata.get("summary", {})

        off_c = fa_number(summary.get("total_offer_count", 0))
        off_q = fa_number(summary.get("total_offer_qty", 0))
        trd_c = fa_number(summary.get("total_trade_count", 0))
        trd_q = fa_number(summary.get("total_trade_qty", 0))
        model_off_c = fa_number(summary.get("model_eligible_offer_count", 0))
        audit_off_c = fa_number(summary.get("audit_only_offer_count", 0))
        model_trd_c = fa_number(summary.get("model_eligible_trade_count", 0))
        audit_trd_c = fa_number(summary.get("audit_only_trade_count", 0))
        canonical_live = data.get("data_source") == "CANONICAL_LIVE_AUDIT"
        offer_breakdown = (
            f"<small>{model_off_c} ورودی مدل · {audit_off_c} فقط گزارش/بررسی</small>"
            if canonical_live
            else ""
        )
        trade_breakdown = (
            f"<small>{model_trd_c} ورودی مدل · {audit_trd_c} فقط گزارش/بررسی</small>"
            if canonical_live
            else ""
        )

        summary_cards_html = f"""
        <div class='group-summary-grid'>
          <div class='summary-card'>
            <div class='stat-icon'>📨</div>
            <div class='stat-info'>
              <span>آفرهای تشخیص‌داده‌شده</span>
              <strong>{off_c} <small>آفر</small></strong>
              {offer_breakdown}
            </div>
          </div>
          <div class='summary-card'>
            <div class='stat-icon'>🤝</div>
            <div class='stat-info'>
              <span>معاملات تشخیص‌داده‌شده</span>
              <strong>{trd_c} <small>معامله</small></strong>
              {trade_breakdown}
            </div>
          </div>
          <div class='summary-card'>
            <div class='stat-icon'>📦</div>
            <div class='stat-info'>
              <span>حجم کالای آفرشده</span>
              <strong>{off_q} <small>عدد کالا</small></strong>
            </div>
          </div>
          <div class='summary-card'>
            <div class='stat-icon'>🏷️</div>
            <div class='stat-info'>
              <span>حجم کالای معامله‌شده</span>
              <strong>{trd_q} <small>عدد کالا</small></strong>
            </div>
          </div>
        </div>
        """

        t1 = render_analytics_leaderboard_table("۱۰ کاربر بیشترین آفر دهنده", "بر اساس تعداد آفر ثبت‌شده", gdata.get("top_offer_count", []), "count", "آفر", grp, "offer")
        t2 = render_analytics_leaderboard_table("۱۰ کاربر بیشترین معامله کننده", "شامل خریدار و فروشنده / آفر و درخواست", gdata.get("top_trade_count", []), "count", "معامله", grp, "trade")
        t3 = render_analytics_leaderboard_table("۱۰ کاربر بیشترین حجم آفر", "مجموع تعداد کالای پیشنهادشده", gdata.get("top_offer_qty", []), "total_qty", "عدد کالا", grp, "offer_qty")
        t4 = render_analytics_leaderboard_table("۱۰ کاربر بیشترین حجم معامله", "مجموع تعداد کالای معامله‌شده", gdata.get("top_trade_qty", []), "total_qty", "عدد کالا", grp, "trade_qty")

        leaderboards = (
            f"<div class='leaderboards-grid'>{t1}{t2}{t3}{t4}</div>"
            if data.get("identity_analytics_available")
            else (
                "<p class='identity-notice'>رتبه‌بندی هویتی در مسیر canonical "
                "ذخیره نمی‌شود؛ این بخش فقط آمار اقتصادی زنده و بدون هویت را نمایش می‌دهد.</p>"
            )
        )
        groups_html.append(
            f"""
            <section class='group-analytics-section'>
              <div class='section-head'>
                <h2>تحلیل و خلاصه آمار — گروه {fa_number(grp)}</h2>
                <span class='badge'>گروه {fa_number(grp)} معاملاتی</span>
              </div>
              {summary_cards_html}
              {leaderboards}
            </section>
            """
        )

    user_badge = f"<span class='user-label' style='font-size:13px;color:var(--text-sub);margin-left:6px'>👤 <strong>{html.escape(user_session or 'bahar')}</strong></span>"
    logout_btn = f"<a class='nav-btn secondary' href='{html.escape(logout_path)}'>خروج</a>"
    navigation = f"{user_badge} <a class='nav-btn secondary' href='{html.escape(home_path)}'>بازگشت به داشبورد اصلی</a> {logout_btn}"
    source_notice = (
        "<p class='source-notice'>منبع این آمار، projection زندهٔ canonical است؛ "
        "داده‌های دیررس و نیازمند بررسی نمایش داده می‌شوند اما وارد مدل تخمین نمی‌شوند.</p>"
        if data.get("data_source") == "CANONICAL_LIVE_AUDIT"
        else ""
    )

    document = f"""<!doctype html>
<html lang="fa" dir="rtl">
<head>
<meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>بازبینی parser و آمار و تحلیل گروه‌های معاملاتی</title>
<style>
@import url('https://cdn.jsdelivr.net/gh/rastikerdar/vazirmatn@v33.003/Vazirmatn-font-face.css');
:root {{
  --bg-deep: #0b1329;
  --bg-surface: rgba(15, 23, 42, 0.85);
  --bg-card: #141f36;
  --border-line: rgba(255, 255, 255, 0.08);
  --border-gold: rgba(245, 158, 11, 0.35);
  --border-gold-glow: 0 0 15px rgba(245, 158, 11, 0.12);
  --text-main: #f8fafc;
  --text-sub: #94a3b8;
  --accent-gold: #f59e0b;
  --accent-cyan: #06b6d4;
  --accent-emerald: #10b981;
  --accent-indigo: #6366f1;
  --accent-rose: #f43f5e;
}}
* {{ box-sizing: border-box; }}
body {{
  margin: 0;
  background: radial-gradient(circle at 50% -10%, #1e1b4b 0%, #0b1329 70%);
  color: var(--text-main);
  font-family: Vazirmatn, system-ui, -apple-system, sans-serif;
  line-height: 1.5;
  min-height: 100vh;
}}
.wrap {{
  width: min(1440px, 96%);
  margin: 16px auto 40px;
}}
header {{
  display: flex;
  justify-content: space-between;
  align-items: center;
  gap: 16px;
  margin-bottom: 16px;
  padding: 14px 20px;
  background: var(--bg-surface);
  backdrop-filter: blur(20px);
  border: 1px solid var(--border-gold);
  box-shadow: var(--border-gold-glow);
  border-radius: 16px;
}}
.header-brand {{
  display: flex;
  align-items: center;
  gap: 12px;
}}
.logo-badge {{
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 40px;
  height: 40px;
  border-radius: 12px;
  background: linear-gradient(135deg, rgba(245, 158, 11, 0.25), rgba(99, 102, 241, 0.25));
  border: 1px solid var(--accent-gold);
  font-size: 20px;
}}
h1 {{
  margin: 0;
  font-size: 20px;
  font-weight: 800;
  background: linear-gradient(135deg, #ffffff 40%, var(--accent-gold) 100%);
  -webkit-background-clip: text;
  -webkit-text-fill-color: transparent;
}}
.nav-btn {{
  display: inline-flex;
  align-items: center;
  gap: 6px;
  padding: 8px 16px;
  border-radius: 10px;
  background: linear-gradient(135deg, var(--accent-indigo), #4f46e5);
  color: #ffffff;
  font-weight: 700;
  font-size: 13px;
  text-decoration: none;
  box-shadow: 0 6px 18px rgba(99, 102, 241, 0.3);
  transition: all 0.2s ease;
  border: none;
  cursor: pointer;
}}
.nav-btn.secondary {{
  background: rgba(255, 255, 255, 0.08);
  border: 1px solid var(--border-line);
  color: var(--text-main);
  box-shadow: none;
}}
.filter-bar {{
  background: var(--bg-surface);
  backdrop-filter: blur(16px);
  border: 1px solid var(--border-gold);
  border-radius: 16px;
  padding: 16px 20px;
  margin-bottom: 20px;
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 16px;
}}
.filter-presets {{
  display: flex;
  align-items: center;
  gap: 10px;
}}
.filter-btn {{
  padding: 8px 16px;
  border-radius: 10px;
  background: rgba(255, 255, 255, 0.06);
  border: 1px solid var(--border-line);
  color: var(--text-sub);
  font-weight: 600;
  font-size: 13px;
  text-decoration: none;
  transition: all 0.2s ease;
}}
.filter-btn.active-filter, .filter-btn:hover {{
  background: var(--accent-gold);
  color: #0b1329;
  border-color: var(--accent-gold);
  font-weight: 800;
}}
.shamsi-form {{
  display: flex;
  align-items: center;
  gap: 10px;
}}
.shamsi-form label {{
  display: flex;
  align-items: center;
  gap: 6px;
  font-size: 13px;
  color: var(--text-sub);
}}
.shamsi-form input {{
  padding: 7px 12px;
  border-radius: 8px;
  border: 1px solid var(--border-line);
  background: rgba(15, 23, 42, 0.85);
  color: var(--text-main);
  font-family: inherit;
  font-size: 13px;
  width: 110px;
  text-align: center;
}}
.shamsi-form button {{
  padding: 7px 14px;
  border-radius: 8px;
  background: var(--accent-cyan);
  color: #0b1329;
  font-weight: 700;
  font-size: 13px;
  border: none;
  cursor: pointer;
}}
.group-analytics-section {{
  background: var(--bg-surface);
  backdrop-filter: blur(16px);
  border: 1px solid var(--border-line);
  border-radius: 18px;
  padding: 20px;
  margin-bottom: 24px;
}}
.section-head {{
  display: flex;
  align-items: center;
  justify-content: space-between;
  margin-bottom: 16px;
}}
.group-summary-grid {{
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(200px, 1fr));
  gap: 14px;
  margin-bottom: 20px;
}}
.summary-card {{
  background: var(--bg-card);
  border: 1px solid var(--border-gold);
  box-shadow: var(--border-gold-glow);
  border-radius: 14px;
  padding: 14px 16px;
  display: flex;
  align-items: center;
  gap: 14px;
  transition: transform 0.2s ease, box-shadow 0.2s ease;
}}
.summary-card:hover {{
  transform: translateY(-2px);
  box-shadow: 0 0 20px rgba(245, 158, 11, 0.25);
}}
.stat-icon {{
  width: 44px;
  height: 44px;
  border-radius: 12px;
  background: linear-gradient(135deg, rgba(245, 158, 11, 0.2), rgba(6, 182, 212, 0.2));
  border: 1px solid var(--border-gold);
  display: flex;
  align-items: center;
  justify-content: center;
  font-size: 22px;
  flex-shrink: 0;
}}
.stat-info {{
  display: flex;
  flex-direction: column;
}}
.stat-info span {{
  font-size: 12px;
  color: var(--text-sub);
  font-weight: 600;
}}
.stat-info strong {{
  font-size: 19px;
  font-weight: 800;
  color: var(--accent-gold);
  line-height: 1.2;
}}
.stat-info strong small {{
  font-size: 11.5px;
  color: var(--accent-cyan);
  font-weight: 600;
}}
h2 {{
  margin: 0;
  font-size: 18px;
  font-weight: 800;
  color: var(--text-main);
}}
.badge {{
  padding: 3px 10px;
  border-radius: 99px;
  background: rgba(6, 182, 212, 0.12);
  border: 1px solid rgba(6, 182, 212, 0.3);
  color: var(--accent-cyan);
  font-size: 11.5px;
  font-weight: 600;
}}
.leaderboards-grid {{
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(300px, 1fr));
  gap: 16px;
}}
.leaderboard-card {{
  background: var(--bg-card);
  border: 1px solid var(--border-gold);
  box-shadow: var(--border-gold-glow);
  border-radius: 14px;
  padding: 14px;
}}
.card-header {{
  margin-bottom: 10px;
}}
.card-header h3 {{
  margin: 0 0 2px;
  font-size: 14px;
  font-weight: 800;
  color: var(--accent-gold);
}}
.card-header small {{
  color: var(--text-sub);
  font-size: 11px;
}}
.table-wrap {{
  overflow-x: auto;
  border-radius: 10px;
  border: 1px solid var(--border-line);
}}
table {{
  width: 100%;
  border-collapse: collapse;
  white-space: nowrap;
}}
th {{
  background: rgba(15, 23, 42, 0.95);
  padding: 9px 12px;
  color: var(--text-sub);
  font-size: 11.5px;
  font-weight: 700;
  text-align: right;
  border-bottom: 1px solid var(--border-line);
}}
td {{
  padding: 9px 12px;
  border-bottom: 1px solid var(--border-line);
  font-size: 12.5px;
}}
.rank-col {{
  color: var(--accent-cyan);
  font-weight: 700;
}}
.value-col {{
  text-align: left;
  direction: ltr;
}}
.value-col strong {{
  color: var(--accent-gold);
}}
.missing {{
  color: var(--accent-rose);
  text-align: center;
  padding: 12px;
}}

.user-link {{
  color: var(--text-main);
  text-decoration: underline;
  text-decoration-color: var(--border-gold);
  text-underline-offset: 3px;
  cursor: pointer;
  transition: all 0.2s ease;
}}
.user-link:hover {{
  color: var(--accent-gold);
  text-decoration-color: var(--accent-gold);
}}
.modal-overlay {{
  display: none;
  position: fixed;
  top: 0; left: 0; right: 0; bottom: 0;
  background: rgba(11, 19, 41, 0.85);
  backdrop-filter: blur(12px);
  z-index: 1000;
  align-items: center;
  justify-content: center;
  padding: 20px;
}}
.modal-overlay.active {{
  display: flex;
}}
.modal-card {{
  width: 100%;
  max-width: 950px;
  max-height: 85vh;
  background: #141f36;
  border: 1px solid var(--border-gold);
  box-shadow: 0 0 30px rgba(245, 158, 11, 0.2);
  border-radius: 20px;
  display: flex;
  flex-direction: column;
  overflow: hidden;
}}
.modal-header {{
  padding: 16px 24px;
  background: rgba(15, 23, 42, 0.95);
  border-bottom: 1px solid var(--border-line);
  display: flex;
  align-items: center;
  justify-content: space-between;
}}
.modal-header h2 {{
  margin: 0 0 2px;
  font-size: 17px;
  color: var(--accent-gold);
}}
.modal-close-btn {{
  background: none;
  border: none;
  color: var(--text-sub);
  font-size: 24px;
  cursor: pointer;
  padding: 0 6px;
  line-height: 1;
}}
.modal-close-btn:hover {{
  color: var(--accent-rose);
}}
.modal-body {{
  padding: 20px;
  overflow-y: auto;
}}
.modal-badge-bar {{
  display: flex;
  gap: 12px;
  margin-bottom: 14px;
}}
.modal-badge {{
  background: rgba(255, 255, 255, 0.06);
  border: 1px solid var(--border-line);
  padding: 6px 12px;
  border-radius: 8px;
  font-size: 12.5px;
}}
.modal-badge strong {{
  color: var(--accent-cyan);
}}
.source-notice, .identity-notice {{
  margin: 0 0 16px;
  padding: 11px 14px;
  border: 1px solid var(--border-gold);
  border-radius: 12px;
  color: var(--text-sub);
  background: rgba(245, 158, 11, 0.07);
  font-size: 12px;
  line-height: 1.8;
}}
.stat-info > small {{ color: var(--text-sub); font-size: 10px; }}
.event-audit-section {{
  background: var(--bg-surface);
  border: 1px solid var(--border-gold);
  border-radius: 18px;
  padding: 20px;
  margin-bottom: 24px;
}}
.event-audit-section .section-head {{ gap: 16px; align-items: flex-start; }}
.event-audit-section .section-head p {{
  margin: 6px 0 0;
  color: var(--text-sub);
  font-size: 12px;
  line-height: 1.9;
}}
.event-audit-summary {{
  display: flex;
  flex-wrap: wrap;
  gap: 10px;
  margin: 14px 0;
}}
.event-audit-summary span {{
  padding: 7px 11px;
  border: 1px solid var(--border-line);
  border-radius: 9px;
  background: var(--bg-card);
  color: var(--text-sub);
  font-size: 11.5px;
}}
.event-audit-summary strong {{ color: var(--accent-gold); margin-right: 4px; }}
.event-audit-summary .warning {{ border-color: var(--accent-rose); }}
.event-audit-wrap {{ max-height: 68vh; overflow: auto; }}
.event-audit-table {{ min-width: 2480px; }}
.event-audit-table thead {{ position: sticky; top: 0; z-index: 2; }}
.event-audit-table td {{ vertical-align: top; white-space: normal; min-width: 105px; }}
.event-audit-table td:nth-child(5),
.event-audit-table td:nth-child(6) {{ min-width: 165px; }}
.event-audit-table th:first-child,
.event-audit-table td:first-child {{
  position: sticky;
  right: 0;
  min-width: 185px;
  background: #141f36;
  border-left: 1px solid var(--border-line);
  z-index: 1;
}}
.event-audit-table th:first-child {{ background: #0f172a; z-index: 3; }}
.event-status-cell {{ min-width: 185px !important; }}
.raw-text-cell {{ min-width: 320px !important; max-width: 420px; }}
.raw-event-text strong {{ display: block; color: var(--accent-gold); font-size: 10.5px; }}
.raw-event-text strong:not(:first-child) {{ margin-top: 9px; color: var(--accent-cyan); }}
.raw-event-text pre {{
  margin: 5px 0 0;
  padding: 8px 10px;
  max-height: 150px;
  overflow: auto;
  border: 1px solid var(--border-line);
  border-radius: 8px;
  background: #0f172a;
  color: var(--text-main);
  font: inherit;
  font-size: 11.5px;
  line-height: 1.8;
  text-align: right;
  direction: rtl;
  white-space: pre-wrap;
  overflow-wrap: anywhere;
}}
.raw-text-unavailable {{ color: var(--text-sub); font-size: 10.5px; line-height: 1.8; }}
.event-status {{
  display: inline-block;
  padding: 4px 8px;
  border-radius: 99px;
  font-size: 10.5px;
  font-weight: 800;
  white-space: nowrap;
}}
.event-status.model_input {{
  color: #6ee7b7;
  background: rgba(16,185,129,.13);
  border: 1px solid rgba(16,185,129,.35);
}}
.event-status.audit_only_late,
.event-status.audit_only_conditional {{
  color: #fcd34d;
  background: rgba(245,158,11,.12);
  border: 1px solid rgba(245,158,11,.32);
}}
.event-status.pending_review {{
  color: #fda4af;
  background: rgba(244,63,94,.12);
  border: 1px solid rgba(244,63,94,.32);
}}
.numeric {{ direction: rtl; }}
.numeric small, .estimate-cell small, .estimate-cell time {{
  display: block;
  margin-top: 4px;
  color: var(--text-sub);
  font-size: 10px;
  direction: rtl;
}}
.estimate-cell {{ min-width: 190px !important; direction: rtl; }}
.estimate-cell strong {{ color: var(--accent-cyan); }}
.event-no-estimate {{ color: var(--text-sub); }}
.parser-feedback-btn {{
  display: block;
  width: 100%;
  margin-top: 6px;
  padding: 7px 9px;
  border-radius: 8px;
  border: 1px solid rgba(6,182,212,.35);
  background: rgba(6,182,212,.12);
  color: var(--accent-cyan);
  font-family: inherit;
  font-size: 10.5px;
  font-weight: 800;
  cursor: pointer;
}}
.feedback-state {{ display: block; color: #6ee7b7; line-height: 1.7; }}
.feedback-modal-card {{ max-width: 780px; }}
.feedback-help {{
  margin: 0 0 14px;
  color: var(--text-sub);
  font-size: 12px;
  line-height: 1.9;
}}
.feedback-fields {{
  border: 1px solid var(--border-line);
  border-radius: 12px;
  padding: 12px;
  margin: 0 0 14px;
  display: grid;
  grid-template-columns: repeat(auto-fit,minmax(150px,1fr));
  gap: 8px;
}}
.feedback-fields legend {{ color: var(--accent-gold); padding: 0 7px; font-size: 12px; }}
.feedback-fields label, .feedback-toggle {{ color: var(--text-main); font-size: 11.5px; }}
.feedback-grid {{
  display: grid;
  grid-template-columns: repeat(2,minmax(0,1fr));
  gap: 12px;
}}
.feedback-grid label {{ color: var(--text-sub); font-size: 11.5px; }}
.feedback-grid input[type='number'], .feedback-grid select {{
  width: 100%;
  margin-top: 5px;
  padding: 9px 10px;
  border: 1px solid var(--border-line);
  border-radius: 8px;
  color: var(--text-main);
  background: #0f172a;
  font-family: inherit;
}}
.feedback-toggle {{ display: flex; align-items: center; gap: 7px; }}
.feedback-result {{ min-height: 24px; color: var(--accent-cyan); font-size: 12px; }}
.feedback-result.error {{ color: var(--accent-rose); }}
.feedback-actions {{
  display: flex;
  justify-content: flex-end;
  gap: 10px;
  padding: 14px 20px;
  border-top: 1px solid var(--border-line);
}}
@media (max-width: 720px) {{ .feedback-grid {{ grid-template-columns: 1fr; }} }}
</style>
</head>
<body>
<main class="wrap">
  <header>
    <div class="header-brand">
      <div class="logo-badge">📊</div>
      <div>
        <h1>بازبینی parser و <span>آمار و تحلیل گروه‌های معاملاتی</span></h1>
        <small style="color:var(--text-sub)">بازه‌ فعلی: <strong>{data['range_label']}</strong></small>
      </div>
    </div>
    {navigation}
  </header>

  <div class="filter-bar">
    <div class="filter-presets">
      <span style="font-size:13px;font-weight:700;color:var(--text-sub)">فیلتر سریع:</span>
      <a class="filter-btn {btn_active('today')}" href="{analytics_path}?range_type=today">امروز (روز جاری)</a>
      <a class="filter-btn {btn_active('7d')}" href="{analytics_path}?range_type=7d">۷ روز اخیر</a>
      <a class="filter-btn {btn_active('30d')}" href="{analytics_path}?range_type=30d">۳۰ روز اخیر (۱ ماهه)</a>
    </div>
    <form class="shamsi-form" method="get" action="{analytics_path}">
      <input type="hidden" name="range_type" value="custom">
      <label>از تاریخ (شمسی): <input name="start_shamsi" placeholder="1405/05/10" value="{html.escape(data['start_shamsi'])}"></label>
      <label>تا تاریخ (شمسی): <input name="end_shamsi" placeholder="1405/05/12" value="{html.escape(data['end_shamsi'])}"></label>
      <button type="submit">اعمال فیلتر شمسی</button>
    </form>
  </div>

  {source_notice}
  {event_audit_html}
  {''.join(groups_html)}
</main>

<div id="detail-modal" class="modal-overlay" onclick="closeUserModal(event)">
  <div class="modal-card" onclick="event.stopPropagation()">
    <div class="modal-header">
      <div>
        <h2 id="modal-title">جزییات فعالیت کاربر</h2>
        <small id="modal-subtitle" style="color:var(--text-sub)"></small>
      </div>
      <button class="modal-close-btn" onclick="closeUserModal()">&times;</button>
    </div>
    <div id="modal-body" class="modal-body">
      <div style="text-align:center;padding:30px;color:var(--text-sub)">در حال دریافت داده‌ها…</div>
    </div>
  </div>
</div>

<script>
document.addEventListener("click", function(e) {{
  const target = e.target.closest(".user-link");
  if (target) {{
    e.preventDefault();
    const username = target.getAttribute("data-username");
    const group = target.getAttribute("data-group");
    const kind = target.getAttribute("data-kind");
    if (username) {{
      openUserModal(username, group, kind);
    }}
  }}
}});

async function openUserModal(username, group, kind) {{
  const modal = document.getElementById("detail-modal");
  const title = document.getElementById("modal-title");
  const subtitle = document.getElementById("modal-subtitle");
  const body = document.getElementById("modal-body");

  const isTrade = kind === "trade" || kind === "trade_qty";
  const kindTitle = isTrade ? "معاملات تاییدشده" : "آفرهای ثبت‌شده";
  title.textContent = `ریز جزییات ${{kindTitle}} — ${{username}}`;
  subtitle.textContent = `گروه ${{group}} | در حال بارگذاری…`;
  body.innerHTML = '<div style="text-align:center;padding:30px;color:var(--text-sub)">در حال دریافت داده‌ها…</div>';
  modal.classList.add("active");

  const urlParams = new URLSearchParams(window.location.search);
  urlParams.set("username", username);
  urlParams.set("group", group);
  urlParams.set("kind", kind);

  try {{
    const res = await fetch("{analytics_path}/user-details.json?" + urlParams.toString());
    if (!res.ok) throw new Error();
    const data = await res.json();

    subtitle.textContent = `گروه ${{data.group}} | ${{data.range_label}}`;

    if (!data.items || data.items.length === 0) {{
      body.innerHTML = '<div style="text-align:center;padding:30px;color:var(--accent-rose)">هیچ رکوردی در این بازه زمانی یافت نشد.</div>';
      return;
    }}

    let rows = "";
    if (isTrade) {{
      rows = data.items.map(item => `
        <tr>
          <td>${{item.time}}</td>
          <td><span class="badge" style="background:rgba(99,102,241,0.15);color:var(--accent-indigo);border-color:rgba(99,102,241,0.3)">${{item.role}}</span></td>
          <td><strong style="color:var(--accent-gold)">${{item.counterparty}}</strong></td>
          <td>${{item.commodity}}</td>
          <td><span style="color:${{item.side === 'خرید' ? 'var(--accent-emerald)' : 'var(--accent-rose)'}}">${{item.side}}</span></td>
          <td dir="ltr" style="text-align:left"><strong>${{item.price}}</strong> تومان</td>
          <td dir="ltr" style="text-align:left">${{item.quantity}} عدد</td>
          <td><small>${{item.settlement}}</small></td>
        </tr>
      `).join("");

      body.innerHTML = `
        <div class="modal-badge-bar" style="justify-content:space-between;align-items:center">
          <div style="display:flex;gap:12px">
            <div class="modal-badge">تعداد کل معاملات: <strong>${{data.total_items}}</strong></div>
            <div class="modal-badge">مجموع حجم کالا: <strong>${{data.total_qty}} عدد</strong></div>
          </div>
          <a href="{analytics_path}/user-details/pdf?${{urlParams.toString()}}" target="_blank" class="nav-btn secondary" style="font-size:12.5px;padding:6px 14px">📄 دریافت گزارش PDF</a>
        </div>
        <div class="table-wrap">
          <table>
            <thead>
              <tr><th>زمان ثبت</th><th>نقش کاربر</th><th>طرف مقابل معامله</th><th>کالا</th><th>سمت</th><th style="text-align:left">قیمت</th><th style="text-align:left">تعداد</th><th>تسویه</th></tr>
            </thead>
            <tbody>${{rows}}</tbody>
          </table>
        </div>
      `;
    }} else {{
      rows = data.items.map(item => `
        <tr>
          <td>${{item.time}}</td>
          <td>${{item.commodity}}</td>
          <td><span style="color:${{item.side === 'خرید' ? 'var(--accent-emerald)' : 'var(--accent-rose)'}}">${{item.side}}</span></td>
          <td dir="ltr" style="text-align:left"><strong>${{item.price}}</strong> تومان</td>
          <td dir="ltr" style="text-align:left">${{item.quantity}} عدد</td>
          <td><small>${{item.settlement}}</small></td>
          <td style="max-width:260px;overflow:hidden;text-overflow:ellipsis" title="${{item.text}}">${{item.text}}</td>
        </tr>
      `).join("");

      body.innerHTML = `
        <div class="modal-badge-bar" style="justify-content:space-between;align-items:center">
          <div style="display:flex;gap:12px">
            <div class="modal-badge">تعداد کل آفرها: <strong>${{data.total_items}}</strong></div>
            <div class="modal-badge">مجموع حجم کالا: <strong>${{data.total_qty}} عدد</strong></div>
          </div>
          <a href="{analytics_path}/user-details/pdf?${{urlParams.toString()}}" target="_blank" class="nav-btn secondary" style="font-size:12.5px;padding:6px 14px">📄 دریافت گزارش PDF</a>
        </div>
        <div class="table-wrap">
          <table>
            <thead>
              <tr><th>زمان ثبت</th><th>کالا</th><th>سمت</th><th style="text-align:left">قیمت</th><th style="text-align:left">تعداد</th><th>تسویه</th><th>متن آفر</th></tr>
            </thead>
            <tbody>${{rows}}</tbody>
          </table>
        </div>
      `;
    }}
  }} catch (e) {{
    body.innerHTML = '<div style="text-align:center;padding:30px;color:var(--accent-rose)">خطا در دریافت اطلاعات.</div>';
  }}
}}

function closeUserModal(e) {{
  if (e && e.target !== e.currentTarget && !e.target.classList.contains('modal-close-btn')) return;
  document.getElementById("detail-modal").classList.remove("active");
}}
document.addEventListener("keydown", (e) => {{
  if (e.key === "Escape") {{ closeUserModal(); closeParserFeedback(); }}
}});

function openParserFeedback(button) {{
  const data = JSON.parse(button.getAttribute("data-review") || "{{}}");
  const modal = document.getElementById("parser-feedback-modal");
  const form = document.getElementById("parser-feedback-form");
  form.reset();
  document.getElementById("feedback-event-id").value = data.event_id || "";
  document.getElementById("feedback-event-confirmed").checked = data.feedback
    ? Boolean(data.feedback.event_confirmed) : true;
  document.getElementById("feedback-commodity").value = data.commodity_code || "";
  document.getElementById("feedback-side").value = data.side || "SELL";
  document.getElementById("feedback-price").value = data.price_toman || "";
  document.getElementById("feedback-quantity").value = data.quantity || 1;
  document.getElementById("feedback-settlement").value = data.settlement_term || "TOMORROW";
  document.getElementById("feedback-trade-form").value = data.trade_form || "PHYSICAL";
  document.getElementById("feedback-conditional").checked = Boolean(data.is_conditional);
  const selected = new Set((data.feedback && data.feedback.ambiguous_fields) || []);
  if (!selected.size && !data.commodity_code) selected.add("commodity");
  document.querySelectorAll("input[name='ambiguous_field']").forEach((input) => {{
    input.checked = selected.has(input.value);
  }});
  document.getElementById("parser-feedback-context").textContent =
    `${{data.event_type === "TRADE" ? "معامله" : "آفر"}} · شناسهٔ امن ${{String(data.event_id || "").slice(0, 12)}}`;
  const result = document.getElementById("parser-feedback-result");
  result.textContent = "";
  result.classList.remove("error");
  modal.classList.add("active");
}}

function closeParserFeedback(e) {{
  if (e && e.target !== e.currentTarget && !e.target.classList.contains("modal-close-btn")) return;
  const modal = document.getElementById("parser-feedback-modal");
  if (modal) modal.classList.remove("active");
}}

const feedbackEventConfirmed = document.getElementById("feedback-event-confirmed");
feedbackEventConfirmed.addEventListener("change", (event) => {{
  const commodity = document.getElementById("feedback-commodity");
  if (event.target.checked) {{
    if (commodity.value === "UNRESOLVED") commodity.value = "";
    return;
  }}
  const validity = document.querySelector(
    "input[name='ambiguous_field'][value='event_validity']"
  );
  if (validity) validity.checked = true;
  if (!commodity.value) commodity.value = "UNRESOLVED";
}});
document.getElementById("feedback-commodity").addEventListener("change", (event) => {{
  if (event.target.value !== "UNRESOLVED") return;
  feedbackEventConfirmed.checked = false;
  feedbackEventConfirmed.dispatchEvent(new Event("change"));
}});

document.getElementById("parser-feedback-form").addEventListener("submit", async (event) => {{
  event.preventDefault();
  const result = document.getElementById("parser-feedback-result");
  const button = document.getElementById("parser-feedback-submit");
  const ambiguousFields = Array.from(
    document.querySelectorAll("input[name='ambiguous_field']:checked")
  ).map((input) => input.value);
  if (!ambiguousFields.length) {{
    result.textContent = "حداقل یک فیلد مبهم را انتخاب کنید.";
    result.classList.add("error");
    return;
  }}
  const payload = {{
    event_id: document.getElementById("feedback-event-id").value,
    ambiguous_fields: ambiguousFields,
    event_confirmed: document.getElementById("feedback-event-confirmed").checked,
    commodity_code: document.getElementById("feedback-commodity").value,
    side: document.getElementById("feedback-side").value,
    price_toman: Number(document.getElementById("feedback-price").value),
    quantity: Number(document.getElementById("feedback-quantity").value),
    settlement_term: document.getElementById("feedback-settlement").value,
    trade_form: document.getElementById("feedback-trade-form").value,
    is_conditional: document.getElementById("feedback-conditional").checked,
  }};
  button.disabled = true;
  result.classList.remove("error");
  result.textContent = "در حال ثبت بازخورد و افزایش نسخهٔ کالیبراسیون…";
  try {{
    const response = await fetch("{analytics_path}/parser-feedback.json", {{
      method: "POST",
      headers: {{"Content-Type": "application/json"}},
      body: JSON.stringify(payload),
    }});
    const body = await response.json();
    if (!response.ok) throw new Error(body.error || "ثبت بازخورد ناموفق بود");
    result.textContent = `بازخورد نسخهٔ ${{body.review_revision}} ثبت شد؛ حداکثر تا ${{body.expected_apply_seconds}} ثانیه در چرخهٔ parser اعمال می‌شود.`;
    setTimeout(() => window.location.reload(), 1800);
  }} catch (error) {{
    result.textContent = error.message || "ثبت بازخورد ناموفق بود.";
    result.classList.add("error");
    button.disabled = false;
  }}
}});
</script>
</body>
</html>"""
    return document.encode("utf-8")


def health_response(state: dict[str, Any]) -> tuple[HTTPStatus, dict[str, Any]]:
    input_health = state.get("input_health")
    input_health = input_health if isinstance(input_health, dict) else {}
    aggregate = str(input_health.get("status") or "").upper()
    service_status = str(state.get("service_status", "UNKNOWN")).upper()
    if not aggregate:
        aggregate = "HEALTHY" if service_status in {"RUNNING", "READY", "OK"} else "CRITICAL"
    collectors = input_health.get("collectors")
    collectors = collectors if isinstance(collectors, dict) else {}
    model_inputs = input_health.get("model_inputs")
    model_inputs = model_inputs if isinstance(model_inputs, dict) else {}
    payload = {
        "status": aggregate,
        "service_status": service_status,
        "generated_at_utc": state.get("generated_at_utc"),
        "evaluated_at_utc": input_health.get("evaluated_at_utc"),
        "reason_codes": list(input_health.get("reason_codes") or []),
        "collectors": {
            str(name): {
                "status": value.get("status"),
                "heartbeat_age_seconds": value.get("heartbeat_age_seconds"),
                "max_age_seconds": value.get("max_age_seconds"),
                "reason_code": value.get("reason_code"),
            }
            for name, value in collectors.items()
            if isinstance(value, dict)
        },
        "model_inputs": {
            str(name): {
                "status": value.get("status"),
                "importance": value.get("importance"),
                "settlements": value.get("settlements"),
            }
            for name, value in model_inputs.items()
            if isinstance(value, dict)
        },
    }
    status = HTTPStatus.SERVICE_UNAVAILABLE if aggregate == "CRITICAL" else HTTPStatus.OK
    return status, payload


DEFAULT_OFFER_RENT_TIME_CHART_PATH = Path(
    "/srv/trading-bot/market-data/research-models/bubble-pattern-lab/"
    "offer-rent-time-10d/offer_rent_time_10d_chart.html"
)


def load_offer_rent_time_chart(
    chart_path: Path | None = None,
) -> tuple[int, bytes]:
    """Read the generated offline offer-rent-time dashboard (read-only).

    Returns ``(status_code, body)`` so the authenticated GET route can serve the
    pre-generated self-contained HTML chart, or a clean ``503`` note when the
    offline research run has not produced it yet.
    """

    path = Path(chart_path) if chart_path is not None else DEFAULT_OFFER_RENT_TIME_CHART_PATH
    try:
        body = path.read_bytes()
    except OSError:
        note = (
            "<!DOCTYPE html><html lang=\"fa\" dir=\"rtl\"><head><meta charset=\"utf-8\">"
            "<title>نمودار رانت و زمان تهران</title></head>"
            "<body style=\"background:#070b14;color:#e8eefc;font-family:Tahoma,sans-serif;"
            "padding:32px;line-height:2\">"
            "<h2>نمودار ۱۰ روزهٔ رانت و زمان تهران هنوز تولید نشده است</h2>"
            "<p>این صفحه فقط نمودار آفلاین پژوهش را سرو می‌کند. برای ساخت آن اسکریپت "
            "<code>scripts/run_offer_rent_time_10d.py</code> را اجرا کنید.</p>"
            f"<p style=\"color:#8d9ab8\">مسیر مورد انتظار: {html.escape(str(path))}</p>"
            "</body></html>"
        )
        return int(HTTPStatus.SERVICE_UNAVAILABLE), note.encode("utf-8")
    return int(HTTPStatus.OK), body


DEFAULT_OFFER_RENT_TIME_V2_CHART_PATH = Path(
    "/srv/trading-bot/market-data/research-models/bubble-pattern-lab/"
    "offer-rent-time-v2-10d/offer_rent_time_v2_10d_chart.html"
)


def load_offer_rent_time_v2_chart(
    chart_path: Path | None = None,
) -> tuple[int, bytes]:
    """Read the generated offline RentTime V2 dashboard (read-only).

    Returns ``(status_code, body)`` so the authenticated GET route can serve the
    pre-generated self-contained HTML chart, or a clean ``503`` note when the
    offline research run has not produced it yet.
    """

    path = (
        Path(chart_path)
        if chart_path is not None
        else DEFAULT_OFFER_RENT_TIME_V2_CHART_PATH
    )
    try:
        body = path.read_bytes()
    except OSError:
        note = (
            "<!DOCTYPE html><html lang=\"fa\" dir=\"rtl\"><head><meta charset=\"utf-8\">"
            "<title>نمودار رانت و زمان تهران V2</title></head>"
            "<body style=\"background:#070b14;color:#e8eefc;font-family:Tahoma,sans-serif;"
            "padding:32px;line-height:2\">"
            "<h2>نمودار ۱۰ روزهٔ رانت‌وزمان V2 هنوز تولید نشده است</h2>"
            "<p>این صفحه فقط نمودار آفلاین پژوهش را سرو می‌کند. برای ساخت آن اسکریپت "
            "<code>scripts/run_offer_rent_time_v2_10d.py</code> را اجرا کنید.</p>"
            f"<p style=\"color:#8d9ab8\">مسیر مورد انتظار: {html.escape(str(path))}</p>"
            "</body></html>"
        )
        return int(HTTPStatus.SERVICE_UNAVAILABLE), note.encode("utf-8")
    return int(HTTPStatus.OK), body


DEFAULT_OFFER_RENT_TIME_V3_GPU_CHART_PATH = Path(
    "/srv/trading-bot/market-data/research-models/bubble-pattern-lab/"
    "offer-rent-time-v3-gpu-10d/offer_rent_time_v3_gpu_10d_chart.html"
)


def load_offer_rent_time_v3_gpu_chart(
    chart_path: Path | None = None,
) -> tuple[int, bytes]:
    """Read the generated offline RentTime V3 GPU-vs-CPU dashboard (read-only).

    Returns ``(status_code, body)`` so the authenticated GET route can serve the
    pre-generated self-contained HTML chart, or a clean ``503`` note when the
    offline research run has not produced it yet.
    """

    path = (
        Path(chart_path)
        if chart_path is not None
        else DEFAULT_OFFER_RENT_TIME_V3_GPU_CHART_PATH
    )
    try:
        body = path.read_bytes()
    except OSError:
        note = (
            "<!DOCTYPE html><html lang=\"fa\" dir=\"rtl\"><head><meta charset=\"utf-8\">"
            "<title>نمودار مقایسه GPU در برابر CPU (RentTime V3)</title></head>"
            "<body style=\"background:#070b14;color:#e8eefc;font-family:Tahoma,sans-serif;"
            "padding:32px;line-height:2\">"
            "<h2>نمودار ۱۰ روزهٔ مقایسه GPU در برابر CPU هنوز تولید نشده است</h2>"
            "<p>این صفحه فقط نمودار آفلاین پژوهش را سرو می‌کند. برای ساخت آن اسکریپت "
            "<code>scripts/run_offer_rent_time_v3_gpu_10d.py</code> را اجرا کنید.</p>"
            f"<p style=\"color:#8d9ab8\">مسیر مورد انتظار: {html.escape(str(path))}</p>"
            "</body></html>"
        )
        return int(HTTPStatus.SERVICE_UNAVAILABLE), note.encode("utf-8")
    return int(HTTPStatus.OK), body


DEFAULT_HERAT_TA_V2_CHART_PATH = Path(
    "/srv/trading-bot/market-data/research-models/herat-pattern-ta-v2-10d/"
    "herat_ta_v2_10d_chart.html"
)


def load_herat_ta_v2_chart(
    chart_path: Path | None = None,
) -> tuple[int, bytes]:
    """Read the generated offline Herat Pattern + TA V2 dashboard (read-only)."""

    path = Path(chart_path) if chart_path is not None else DEFAULT_HERAT_TA_V2_CHART_PATH
    try:
        body = path.read_bytes()
    except OSError:
        note = (
            "<!DOCTYPE html><html lang=\"fa\" dir=\"rtl\"><head><meta charset=\"utf-8\">"
            "<title>الگوهای صعود/نزول دلار هرات + تکنیکال V2</title></head>"
            "<body style=\"background:#070b14;color:#e8eefc;font-family:Tahoma,sans-serif;"
            "padding:32px;line-height:2\">"
            "<h2>نمودار ۱۰ روزهٔ الگوهای هرات و تکنیکال V2 هنوز تولید نشده است</h2>"
            "<p>این صفحه فقط نمودار آفلاین پژوهش را سرو می‌کند. برای ساخت آن اسکریپت "
            "<code>scripts/run_herat_pattern_ta_v2_10d.py</code> را اجرا کنید.</p>"
            f"<p style=\"color:#8d9ab8\">مسیر مورد انتظار: {html.escape(str(path))}</p>"
            "</body></html>"
        )
        return int(HTTPStatus.SERVICE_UNAVAILABLE), note.encode("utf-8")
    return int(HTTPStatus.OK), body


def handler_factory(
    route: str,
    state_store: StateStore,
    *,
    market_db: Path,
    conversation_db: Path,
    calibration_db: Path,
    feedback_db: Path,
    calibration_corpus_db: Path,
    coin_group_staging_db: Path | None,
    write_token: str | None,
    refresh_estimate,
    group_live_control: GroupLiveInputControl,
):
    normalized = "/" + route.strip("/")
    data_path = normalized + "/data.json"
    health_path = normalized + "/healthz"
    manual_path = normalized + "/manual-entry"
    analytics_path = normalized + "/analytics"
    parser_feedback_path = analytics_path + "/parser-feedback.json"
    condition_review_path = normalized + "/condition-review"
    condition_review_data_path = condition_review_path + ".json"
    condition_review_decision_path = condition_review_path + "/decision.json"
    login_path = normalized + "/login"
    logout_path = normalized + "/logout"
    estimate_path = normalized + "/estimates.html"
    activity_path = normalized + "/activity.html"
    shadow_path = normalized + "/shadow"
    shadow_data_path = shadow_path + "/data.json"
    shadow_estimate_path = shadow_path + "/estimates.html"
    research_shadow_data_path = shadow_path + "/morning-reopen/data.json"
    ml_shadow_data_path = shadow_path + "/ml-residual/data.json"
    group_live_control_path = normalized + "/group-live-control"
    gold_intel_path = ("" if normalized == "/" else normalized) + "/gold-intelligence"
    charts_path = ("" if normalized == "/" else normalized) + "/charts"
    charts_data_path = charts_path + "/data.json"
    charts_ta_sr_path = charts_path + "/ta-sr.json"
    bubble_shadow_path = ("" if normalized == "/" else normalized) + "/bubble-shadow"
    bubble_shadow_data_path = bubble_shadow_path + "/data.json"
    offer_rent_time_path = ("" if normalized == "/" else normalized) + "/offer-rent-time-10d"
    offer_rent_time_v2_path = (
        "" if normalized == "/" else normalized
    ) + "/offer-rent-time-v2-10d"
    offer_rent_time_v3_gpu_path = (
        "" if normalized == "/" else normalized
    ) + "/offer-rent-time-v3-gpu-10d"
    herat_ta_v2_path = ("" if normalized == "/" else normalized) + "/herat-ta-v2-10d"
    pod_scenarios_path = ("" if normalized == "/" else normalized) + "/pod-scenarios"
    pod_scenarios_data_path = pod_scenarios_path + "/data.json"
    offer_buckets_live_path = (
        "" if normalized == "/" else normalized
    ) + "/offer-buckets-live"
    offer_buckets_live_data_path = offer_buckets_live_path + "/data.json"
    parse_offer_path = manual_path + "/parse-text"
    session_store = SessionStore(RUNTIME_ROOT / "web_sessions.sqlite3")
    condition_review_service = ConditionReviewService(
        conversation_db=conversation_db,
        staging_db=coin_group_staging_db,
        review_db=feedback_db,
        owner_pack_path=DEFAULT_CONDITION_OWNER_PACK,
        model_path=DEFAULT_CONDITION_MODEL,
        live_recent_days=_env_bounded_int(
            "COIN_CONDITION_LIVE_REVIEW_DAYS", 3, minimum=1, maximum=30
        ),
        live_sample_limit=_env_bounded_int(
            "COIN_CONDITION_LIVE_REVIEW_LIMIT", 1_000, minimum=100, maximum=5_000
        ),
    )

    class Handler(BaseHTTPRequestHandler):
        server_version = "CoinEstimator/1"

        def _headers(
            self,
            status: HTTPStatus,
            content_type: str,
            length: int,
            *,
            extra_headers: Mapping[str, str] | None = None,
        ) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(length))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header(
                "Content-Security-Policy",
                "default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; connect-src 'self'; form-action 'self'; base-uri 'none'; frame-ancestors 'none'",
            )
            for name, value in (extra_headers or {}).items():
                self.send_header(str(name), str(value))
            self.end_headers()

        def _redirect(self, target: str) -> None:
            self.send_response(HTTPStatus.SEE_OTHER)
            self.send_header("Location", target)
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Frame-Options", "DENY")
            self.end_headers()

        def _redirect_with_cookie(self, target: str, cookie_str: str) -> None:
            self.send_response(HTTPStatus.SEE_OTHER)
            self.send_header("Location", target)
            self.send_header("Set-Cookie", cookie_str)
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Frame-Options", "DENY")
            self.end_headers()

        def _get_session_token(self) -> str | None:
            cookie_header = self.headers.get("Cookie", "")
            if not cookie_header:
                return None
            try:
                cookie = SimpleCookie(cookie_header)
                if "coin_session_token" in cookie:
                    return cookie["coin_session_token"].value
            except Exception:
                pass
            return None

        def _same_origin_request(self) -> bool:
            expected_host = self.headers.get("Host", "")
            candidates = (
                self.headers.get("Origin"),
                self.headers.get("Referer"),
            )
            present = False
            for candidate in candidates:
                if not candidate:
                    continue
                present = True
                parsed_candidate = urlsplit(candidate)
                if parsed_candidate.netloc != expected_host:
                    return False
                if parsed_candidate.scheme not in {"http", "https"}:
                    return False
            return present

        def _read_login_body(self) -> bytes:
            """Validate framing before reading; bound size and total read time."""
            lengths = self.headers.get_all("Content-Length", [])
            if self.headers.get_all("Transfer-Encoding", []) or len(lengths) > 1:
                raise ValueError("unsupported_login_body_framing")
            value = lengths[0].strip() if lengths else "0"
            if not re.fullmatch(r"[0-9]+", value):
                raise ValueError("invalid_login_content_length")
            value = value.lstrip("0") or "0"
            if len(value) > 4 or int(value) > MAX_LOGIN_FORM_BYTES:
                raise OverflowError("login_body_too_large")
            length = int(value)
            if not length:
                return b""
            previous_timeout = self.connection.gettimeout()
            deadline = time.monotonic() + LOGIN_BODY_TIMEOUT_SECONDS
            body = bytearray()
            try:
                while len(body) < length:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise TimeoutError("login_body_deadline")
                    timeout = remaining if previous_timeout is None else min(previous_timeout, remaining)
                    self.connection.settimeout(timeout)
                    # BaseHTTPRequestHandler's buffered socket reader supports
                    # read1: one bounded socket read, then recheck the deadline.
                    chunk = self.rfile.read1(length - len(body))
                    if not chunk:
                        raise ValueError("incomplete_login_body")
                    body.extend(chunk)
                return bytes(body)
            finally:
                self.connection.settimeout(previous_timeout)

        def do_GET(self) -> None:  # noqa: N802
            path = urlsplit(self.path).path.rstrip("/") or "/"
            state = state_store.get()

            if path == health_path:
                health_status, health_payload = health_response(state)
                body = json.dumps(health_payload, ensure_ascii=False).encode("utf-8")
                self._headers(health_status, "application/json; charset=utf-8", len(body))
                self.wfile.write(body)
                return

            if path == login_path:
                token = self._get_session_token()
                if session_store.validate_session(token):
                    self._redirect(normalized)
                    return
                body = render_login_page(login_path=login_path)
                self._headers(HTTPStatus.OK, "text/html; charset=utf-8", len(body))
                self.wfile.write(body)
                return

            if path == logout_path:
                token = self._get_session_token()
                session_store.revoke_session(token)
                self._redirect_with_cookie(login_path, "coin_session_token=; Path=/; Max-Age=0; HttpOnly; SameSite=Lax")
                return

            # Authentication Check
            token = self._get_session_token()
            user_session = session_store.validate_session(token)
            if not user_session:
                if path.endswith(".json"):
                    body = b'{"error":"unauthorized"}'
                    self._headers(HTTPStatus.UNAUTHORIZED, "application/json; charset=utf-8", len(body))
                    self.wfile.write(body)
                else:
                    self._redirect(login_path)
                return

            if path == normalized:
                body = render_page(
                    state,
                    manual_path=manual_path,
                    analytics_path=analytics_path,
                    logout_path=logout_path,
                    user_session=user_session,
                    estimate_path=estimate_path,
                    activity_path=activity_path,
                    write_enabled=write_token is not None,
                    market_db=market_db,
                    conversation_db=conversation_db,
                    group_live_control_path=group_live_control_path,
                    group_live_control=group_live_control.get(),
                    shadow_path=shadow_path,
                    condition_review_path=condition_review_path,
                    home_path=normalized,
                    gold_intel_path=gold_intel_path,
                    charts_path=charts_path,
                    charts_data_path=charts_data_path,
                    bubble_shadow_path=bubble_shadow_path,
                    bubble_shadow_data_path=bubble_shadow_data_path,
                    offer_rent_time_v2_path=offer_rent_time_v2_path,
                    offer_rent_time_v3_gpu_path=offer_rent_time_v3_gpu_path,
                    herat_ta_v2_path=herat_ta_v2_path,
                )
                self._headers(HTTPStatus.OK, "text/html; charset=utf-8", len(body))
                self.wfile.write(body)
                return
            if path == gold_intel_path:
                body = render_page(
                    state,
                    manual_path=manual_path,
                    analytics_path=analytics_path,
                    logout_path=logout_path,
                    user_session=user_session,
                    estimate_path=estimate_path,
                    activity_path=activity_path,
                    write_enabled=write_token is not None,
                    page="gold_intelligence",
                    market_db=market_db,
                    conversation_db=conversation_db,
                    group_live_control_path=group_live_control_path,
                    group_live_control=group_live_control.get(),
                    shadow_path=shadow_path,
                    condition_review_path=condition_review_path,
                    home_path=normalized,
                    gold_intel_path=gold_intel_path,
                    charts_path=charts_path,
                    charts_data_path=charts_data_path,
                    bubble_shadow_path=bubble_shadow_path,
                    bubble_shadow_data_path=bubble_shadow_data_path,
                    offer_rent_time_v2_path=offer_rent_time_v2_path,
                    offer_rent_time_v3_gpu_path=offer_rent_time_v3_gpu_path,
                    herat_ta_v2_path=herat_ta_v2_path,
                )
                self._headers(HTTPStatus.OK, "text/html; charset=utf-8", len(body))
                self.wfile.write(body)
                return
            if path == charts_path:
                body = render_page(
                    state,
                    manual_path=manual_path,
                    analytics_path=analytics_path,
                    logout_path=logout_path,
                    user_session=user_session,
                    estimate_path=estimate_path,
                    activity_path=activity_path,
                    write_enabled=write_token is not None,
                    page="charts",
                    market_db=market_db,
                    conversation_db=conversation_db,
                    group_live_control_path=group_live_control_path,
                    group_live_control=group_live_control.get(),
                    shadow_path=shadow_path,
                    condition_review_path=condition_review_path,
                    home_path=normalized,
                    gold_intel_path=gold_intel_path,
                    charts_path=charts_path,
                    charts_data_path=charts_data_path,
                    bubble_shadow_path=bubble_shadow_path,
                    bubble_shadow_data_path=bubble_shadow_data_path,
                    offer_rent_time_v2_path=offer_rent_time_v2_path,
                    offer_rent_time_v3_gpu_path=offer_rent_time_v3_gpu_path,
                    herat_ta_v2_path=herat_ta_v2_path,
                )
                self._headers(HTTPStatus.OK, "text/html; charset=utf-8", len(body))
                self.wfile.write(body)
                return
            if path == bubble_shadow_path:
                body = render_page(
                    state,
                    manual_path=manual_path,
                    analytics_path=analytics_path,
                    logout_path=logout_path,
                    user_session=user_session,
                    estimate_path=estimate_path,
                    activity_path=activity_path,
                    write_enabled=write_token is not None,
                    page="bubble_shadow",
                    market_db=market_db,
                    conversation_db=conversation_db,
                    group_live_control_path=group_live_control_path,
                    group_live_control=group_live_control.get(),
                    shadow_path=shadow_path,
                    condition_review_path=condition_review_path,
                    home_path=normalized,
                    gold_intel_path=gold_intel_path,
                    charts_path=charts_path,
                    charts_data_path=charts_data_path,
                    bubble_shadow_path=bubble_shadow_path,
                    bubble_shadow_data_path=bubble_shadow_data_path,
                    offer_rent_time_v2_path=offer_rent_time_v2_path,
                    offer_rent_time_v3_gpu_path=offer_rent_time_v3_gpu_path,
                    herat_ta_v2_path=herat_ta_v2_path,
                )
                self._headers(HTTPStatus.OK, "text/html; charset=utf-8", len(body))
                self.wfile.write(body)
                return
            if path == bubble_shadow_data_path:
                query = parse_qs(urlsplit(self.path).query)
                try:
                    payload = build_bubble_shadow_timeline_document(query)
                    body = json.dumps(
                        payload, ensure_ascii=False, separators=(",", ":")
                    ).encode("utf-8")
                    status = HTTPStatus.OK
                except (OSError, sqlite3.Error, ValueError):
                    body = json.dumps(
                        {"available": False, "error": "دادهٔ تایم‌لاین Shadow در دسترس نیست."},
                        ensure_ascii=False,
                    ).encode("utf-8")
                    status = HTTPStatus.SERVICE_UNAVAILABLE
                extra_headers: dict[str, str] = {"Vary": "Accept-Encoding"}
                accepts_gzip = "gzip" in str(
                    self.headers.get("Accept-Encoding") or ""
                ).lower()
                if status == HTTPStatus.OK and accepts_gzip and len(body) >= 512:
                    body = gzip.compress(body, compresslevel=5)
                    extra_headers["Content-Encoding"] = "gzip"
                self._headers(
                    status,
                    "application/json; charset=utf-8",
                    len(body),
                    extra_headers=extra_headers,
                )
                self.wfile.write(body)
                return
            if path == pod_scenarios_data_path:
                try:
                    payload = load_pod_scenarios_payload()
                    body = json.dumps(
                        payload, ensure_ascii=False, separators=(",", ":")
                    ).encode("utf-8")
                    status = HTTPStatus.OK
                except (OSError, sqlite3.Error, ValueError):
                    body = json.dumps(
                        {
                            "available": False,
                            "reason_fa": "دادهٔ اتاق فرمان پادها در دسترس نیست.",
                        },
                        ensure_ascii=False,
                    ).encode("utf-8")
                    status = HTTPStatus.SERVICE_UNAVAILABLE
                self._headers(
                    status,
                    "application/json; charset=utf-8",
                    len(body),
                    extra_headers={"Cache-Control": "no-store"},
                )
                self.wfile.write(body)
                return
            if path == pod_scenarios_path:
                try:
                    payload = load_pod_scenarios_payload()
                except (OSError, sqlite3.Error, ValueError):
                    payload = {
                        "available": False,
                        "reason_fa": "دادهٔ اتاق فرمان پادها در دسترس نیست.",
                    }
                body = render_pod_scenarios_page(
                    pod_scenarios_data_path,
                    payload,
                    home_url=bubble_shadow_path,
                ).encode("utf-8")
                self._headers(
                    HTTPStatus.OK,
                    "text/html; charset=utf-8",
                    len(body),
                    extra_headers={"Cache-Control": "no-store"},
                )
                self.wfile.write(body)
                return
            if path == offer_buckets_live_data_path:
                query = parse_qs(urlsplit(self.path).query)
                try:
                    win_min = int(query.get("window_min", ["15"])[0])
                except (TypeError, ValueError):
                    win_min = 15
                try:
                    lim = int(query.get("limit", ["150"])[0])
                except (TypeError, ValueError):
                    lim = 150
                bkt = query.get("bucket", ["ALL"])[0]
                sd = query.get("side", ["ALL"])[0]
                try:
                    payload = load_offer_buckets_live_payload(
                        window_minutes=win_min,
                        bucket=bkt,
                        side=sd,
                        limit=lim,
                    )
                    body = json.dumps(
                        payload, ensure_ascii=False, separators=(",", ":")
                    ).encode("utf-8")
                    status = HTTPStatus.OK
                except (OSError, sqlite3.Error, ValueError):
                    body = json.dumps(
                        {
                            "available": False,
                            "reason_fa": "دادهٔ سبدهای آفر در دسترس نیست.",
                        },
                        ensure_ascii=False,
                    ).encode("utf-8")
                    status = HTTPStatus.SERVICE_UNAVAILABLE
                self._headers(
                    status,
                    "application/json; charset=utf-8",
                    len(body),
                    extra_headers={"Cache-Control": "no-store"},
                )
                self.wfile.write(body)
                return
            if path == offer_buckets_live_path:
                query = parse_qs(urlsplit(self.path).query)
                try:
                    win_min = int(query.get("window_min", ["15"])[0])
                except (TypeError, ValueError):
                    win_min = 15
                try:
                    lim = int(query.get("limit", ["150"])[0])
                except (TypeError, ValueError):
                    lim = 150
                bkt = query.get("bucket", ["ALL"])[0]
                sd = query.get("side", ["ALL"])[0]
                try:
                    payload = load_offer_buckets_live_payload(
                        window_minutes=win_min,
                        bucket=bkt,
                        side=sd,
                        limit=lim,
                    )
                except (OSError, sqlite3.Error, ValueError):
                    payload = {
                        "available": False,
                        "reason_fa": "دادهٔ سبدهای آفر در دسترس نیست.",
                    }
                body = render_offer_buckets_live_page(
                    offer_buckets_live_data_path,
                    payload,
                    home_url=pod_scenarios_path,
                ).encode("utf-8")
                self._headers(
                    HTTPStatus.OK,
                    "text/html; charset=utf-8",
                    len(body),
                    extra_headers={"Cache-Control": "no-store"},
                )
                self.wfile.write(body)
                return
            if path == charts_data_path:
                query = parse_qs(urlsplit(self.path).query)
                try:
                    payload = build_charts_data_document(
                        query,
                        gold_intel=state.get("private_gold_intelligence"),
                    )
                    body = json.dumps(
                        payload, ensure_ascii=False, separators=(",", ":")
                    ).encode("utf-8")
                    status = HTTPStatus.OK
                except (OSError, sqlite3.Error, ValueError):
                    body = json.dumps(
                        {"error": "دادهٔ نمودار در دسترس نیست."},
                        ensure_ascii=False,
                    ).encode("utf-8")
                    status = HTTPStatus.SERVICE_UNAVAILABLE
                # The ``all`` document is ~271 KB raw (~70 KB gzipped) and nginx
                # does not run ``gzip_proxied any`` for this upstream, so the
                # dashboard compresses the payload itself.
                extra_headers: dict[str, str] = {"Vary": "Accept-Encoding"}
                accepts_gzip = "gzip" in str(
                    self.headers.get("Accept-Encoding") or ""
                ).lower()
                if status == HTTPStatus.OK and accepts_gzip and len(body) >= 512:
                    body = gzip.compress(body, compresslevel=5)
                    extra_headers["Content-Encoding"] = "gzip"
                self._headers(
                    status,
                    "application/json; charset=utf-8",
                    len(body),
                    extra_headers=extra_headers,
                )
                self.wfile.write(body)
                return
            if path == offer_rent_time_path:
                # Read-only view of the offline 10-day coded-rent + Tehran-time
                # dashboard produced by scripts/run_offer_rent_time_10d.py.
                status, body = load_offer_rent_time_chart()
                self._headers(
                    status,
                    "text/html; charset=utf-8",
                    len(body),
                    extra_headers={"Cache-Control": "no-store"},
                )
                self.wfile.write(body)
                return
            if path == offer_rent_time_v2_path:
                # Read-only view of the offline 10-day RentTime V2 dashboard
                # produced by scripts/run_offer_rent_time_v2_10d.py.
                status, body = load_offer_rent_time_v2_chart()
                self._headers(
                    status,
                    "text/html; charset=utf-8",
                    len(body),
                    extra_headers={"Cache-Control": "no-store"},
                )
                self.wfile.write(body)
                return
            if path == offer_rent_time_v3_gpu_path:
                # Read-only view of the offline 10-day RentTime V3 GPU-vs-CPU dashboard
                # produced by scripts/run_offer_rent_time_v3_gpu_10d.py.
                status, body = load_offer_rent_time_v3_gpu_chart()
                self._headers(
                    status,
                    "text/html; charset=utf-8",
                    len(body),
                    extra_headers={"Cache-Control": "no-store"},
                )
                self.wfile.write(body)
                return
            if path == herat_ta_v2_path:
                # Read-only view of the offline 10-day Herat Pattern + TA V2 dashboard
                # produced by scripts/run_herat_pattern_ta_v2_10d.py.
                status, body = load_herat_ta_v2_chart()
                self._headers(
                    status,
                    "text/html; charset=utf-8",
                    len(body),
                    extra_headers={"Cache-Control": "no-store"},
                )
                self.wfile.write(body)
                return
            if path == charts_ta_sr_path:
                query = parse_qs(urlsplit(self.path).query)
                series = query.get("series", ["ABSHODEH_PAPER_TOMORROW"])[0]
                try:
                    payload = load_ta_sr_overlay_for_series(series)
                    status = HTTPStatus.OK
                except (OSError, sqlite3.Error, ValueError):
                    payload = {
                        "available": False,
                        "series_code": series,
                        "support_zones": [],
                        "resistance_zones": [],
                    }
                    status = HTTPStatus.SERVICE_UNAVAILABLE
                body = json.dumps(
                    payload, ensure_ascii=False, separators=(",", ":")
                ).encode("utf-8")
                self._headers(
                    status,
                    "application/json; charset=utf-8",
                    len(body),
                    extra_headers={"Cache-Control": "no-store"},
                )
                self.wfile.write(body)
                return
            if path == condition_review_path:
                body = render_condition_review_page(
                    home_path=normalized,
                    data_path=condition_review_data_path,
                    decision_path=condition_review_decision_path,
                    logout_path=logout_path,
                    user_session=user_session,
                )
                self._headers(HTTPStatus.OK, "text/html; charset=utf-8", len(body))
                self.wfile.write(body)
                return
            if path == condition_review_data_path:
                query = parse_qs(urlsplit(self.path).query)
                try:
                    data = condition_review_service.list_queue(
                        queue=query.get("queue", ["SEALED"])[0],
                        status=query.get("status", ["ALL"])[0],
                        group=query.get("group", ["ALL"])[0],
                        offset=query.get("offset", [0])[0],
                        limit=query.get("limit", [20])[0],
                    )
                    body = json.dumps(data, ensure_ascii=False).encode("utf-8")
                    status = HTTPStatus.OK
                except (
                    ConditionReviewError,
                    OSError,
                    sqlite3.Error,
                    json.JSONDecodeError,
                ):
                    body = json.dumps(
                        {"error": "صف بازبینی در دسترس نیست."},
                        ensure_ascii=False,
                    ).encode("utf-8")
                    status = HTTPStatus.SERVICE_UNAVAILABLE
                self._headers(status, "application/json; charset=utf-8", len(body))
                self.wfile.write(body)
                return
            if path == shadow_path:
                body = render_shadow_page(
                    state,
                    home_path=normalized,
                    shadow_path=shadow_path,
                    shadow_data_path=shadow_data_path,
                    shadow_estimate_path=shadow_estimate_path,
                    logout_path=logout_path,
                    user_session=user_session,
                    shadow_state_path=DEFAULT_SHADOW_STATE,
                    research_shadow_state_path=DEFAULT_RESEARCH_SHADOW_STATE,
                    research_shadow_data_path=research_shadow_data_path,
                    ml_shadow_state_path=DEFAULT_ML_SHADOW_STATE_PATH,
                    ml_shadow_data_path=ml_shadow_data_path,
                )
                self._headers(HTTPStatus.OK, "text/html; charset=utf-8", len(body))
                self.wfile.write(body)
                return
            if path == shadow_estimate_path:
                body = render_shadow_page(
                    state,
                    home_path=normalized,
                    shadow_path=shadow_path,
                    shadow_data_path=shadow_data_path,
                    shadow_estimate_path=shadow_estimate_path,
                    logout_path=logout_path,
                    user_session=user_session,
                    shadow_state_path=DEFAULT_SHADOW_STATE,
                    research_shadow_state_path=DEFAULT_RESEARCH_SHADOW_STATE,
                    ml_shadow_state_path=DEFAULT_ML_SHADOW_STATE_PATH,
                    estimate_fragment=True,
                )
                self._headers(HTTPStatus.OK, "text/html; charset=utf-8", len(body))
                self.wfile.write(body)
                return
            if path == shadow_data_path:
                body = json.dumps(
                    load_shadow_dashboard_payload(DEFAULT_SHADOW_STATE),
                    ensure_ascii=False,
                    indent=2,
                ).encode("utf-8")
                self._headers(HTTPStatus.OK, "application/json; charset=utf-8", len(body))
                self.wfile.write(body)
                return
            if path == research_shadow_data_path:
                body = json.dumps(
                    load_shadow_dashboard_payload(DEFAULT_RESEARCH_SHADOW_STATE),
                    ensure_ascii=False,
                    indent=2,
                ).encode("utf-8")
                self._headers(HTTPStatus.OK, "application/json; charset=utf-8", len(body))
                self.wfile.write(body)
                return
            if path == ml_shadow_data_path:
                body = json.dumps(
                    load_shadow_dashboard_payload(DEFAULT_ML_SHADOW_STATE_PATH),
                    ensure_ascii=False,
                    indent=2,
                ).encode("utf-8")
                self._headers(HTTPStatus.OK, "application/json; charset=utf-8", len(body))
                self.wfile.write(body)
                return
            if path == analytics_path:
                query = parse_qs(urlsplit(self.path).query)
                range_type = query.get("range_type", ["today"])[0]
                start_shamsi = query.get("start_shamsi", [None])[0]
                end_shamsi = query.get("end_shamsi", [None])[0]
                body = render_analytics_page(
                    conversation_db,
                    calibration_db=calibration_db,
                    feedback_db=feedback_db,
                    coin_group_staging_db=coin_group_staging_db,
                    analytics_path=analytics_path,
                    home_path=normalized,
                    logout_path=logout_path,
                    user_session=user_session,
                    range_type=range_type,
                    start_shamsi=start_shamsi,
                    end_shamsi=end_shamsi,
                )
                self._headers(HTTPStatus.OK, "text/html; charset=utf-8", len(body))
                self.wfile.write(body)
                return
            if path == analytics_path + ".json":
                query = parse_qs(urlsplit(self.path).query)
                range_type = query.get("range_type", ["today"])[0]
                start_shamsi = query.get("start_shamsi", [None])[0]
                end_shamsi = query.get("end_shamsi", [None])[0]
                data = query_user_analytics(
                    conversation_db,
                    range_type=range_type,
                    start_shamsi=start_shamsi,
                    end_shamsi=end_shamsi,
                )
                data["model_event_audit"] = query_model_event_audit(
                    conversation_db,
                    calibration_db,
                    feedback_db=feedback_db,
                    range_type=range_type,
                    start_shamsi=start_shamsi,
                    end_shamsi=end_shamsi,
                )
                body = json.dumps(data, ensure_ascii=False, indent=2).encode("utf-8")
                self._headers(HTTPStatus.OK, "application/json; charset=utf-8", len(body))
                self.wfile.write(body)
                return
            if path == analytics_path + "/user-details.json":
                query = parse_qs(urlsplit(self.path).query)
                username = query.get("username", [""])[0]
                try:
                    group = int(query.get("group", [1])[0])
                except ValueError:
                    group = 1
                kind = query.get("kind", ["offer"])[0]
                range_type = query.get("range_type", ["today"])[0]
                start_shamsi = query.get("start_shamsi", [None])[0]
                end_shamsi = query.get("end_shamsi", [None])[0]
                data = query_user_details(
                    conversation_db,
                    username,
                    group,
                    kind,
                    range_type=range_type,
                    start_shamsi=start_shamsi,
                    end_shamsi=end_shamsi,
                )
                body = json.dumps(data, ensure_ascii=False, indent=2).encode("utf-8")
                self._headers(HTTPStatus.OK, "application/json; charset=utf-8", len(body))
                self.wfile.write(body)
                return
            if path == analytics_path + "/user-details/pdf":
                query = parse_qs(urlsplit(self.path).query)
                username = query.get("username", [""])[0]
                try:
                    group = int(query.get("group", [1])[0])
                except ValueError:
                    group = 1
                kind = query.get("kind", ["offer"])[0]
                range_type = query.get("range_type", ["today"])[0]
                start_shamsi = query.get("start_shamsi", [None])[0]
                end_shamsi = query.get("end_shamsi", [None])[0]
                body = render_user_details_pdf_page(
                    conversation_db,
                    username,
                    group,
                    kind,
                    range_type=range_type,
                    start_shamsi=start_shamsi,
                    end_shamsi=end_shamsi,
                )
                self._headers(HTTPStatus.OK, "text/html; charset=utf-8", len(body))
                self.wfile.write(body)
                return
            if path == manual_path:
                query = parse_qs(urlsplit(self.path).query)
                flash = query.get("entry", [None])[0]
                body = render_page(
                    state,
                    manual_path=manual_path,
                    analytics_path=analytics_path,
                    logout_path=logout_path,
                    user_session=user_session,
                    estimate_path=estimate_path,
                    activity_path=activity_path,
                    write_enabled=write_token is not None,
                    flash=flash,
                    open_manual_offers=list_open_manual_offers(conversation_db),
                    page="manual",
                    market_db=market_db,
                    conversation_db=conversation_db,
                    group_live_control_path=group_live_control_path,
                    group_live_control=group_live_control.get(),
                    shadow_path=shadow_path,
                    condition_review_path=condition_review_path,
                )
                self._headers(HTTPStatus.OK, "text/html; charset=utf-8", len(body))
                self.wfile.write(body)
                return
            if path == estimate_path:
                body = render_page(
                    state,
                    estimate_fragment=True,
                    market_db=market_db,
                    conversation_db=conversation_db,
                )
                self._headers(HTTPStatus.OK, "text/html; charset=utf-8", len(body))
                self.wfile.write(body)
                return
            if path == activity_path:
                body = render_group_activity_fragment(
                    conversation_db,
                    input_health=state.get("input_health"),
                ).encode("utf-8")
                self._headers(HTTPStatus.OK, "text/html; charset=utf-8", len(body))
                self.wfile.write(body)
                return
            if path == data_path:
                body = json.dumps(state, ensure_ascii=False, indent=2).encode("utf-8")
                self._headers(HTTPStatus.OK, "application/json; charset=utf-8", len(body))
                self.wfile.write(body)
                return
            if normalized != "/" and path in (
                "/gold-intelligence",
                "/charts",
                "/bubble-shadow",
                "/offer-rent-time-10d",
                "/offer-rent-time-v2-10d",
                "/offer-rent-time-v3-gpu-10d",
                "/herat-ta-v2-10d",
                "/pod-scenarios",
                "/offer-buckets-live",
            ):
                # Short tab links without the private dashboard prefix (already
                # authenticated above) land on the real prefixed tab.
                self._redirect(normalized + path)
                return
            body = b"Not found"
            self._headers(HTTPStatus.NOT_FOUND, "text/plain; charset=utf-8", len(body))
            self.wfile.write(body)

        def do_POST(self) -> None:  # noqa: N802
            path = urlsplit(self.path).path.rstrip("/") or "/"
            if path == login_path:
                try:
                    payload = self._read_login_body().decode("utf-8", errors="replace")
                except (ValueError, OverflowError, OSError) as exc:
                    status = (
                        HTTPStatus.REQUEST_TIMEOUT if isinstance(exc, TimeoutError)
                        else HTTPStatus.REQUEST_ENTITY_TOO_LARGE if isinstance(exc, OverflowError)
                        else HTTPStatus.BAD_REQUEST
                    )
                    self.close_connection = True
                    body = b"Invalid login request body"
                    self._headers(status, "text/plain; charset=utf-8", len(body))
                    self.wfile.write(body)
                    return
                parsed = parse_qs(payload, keep_blank_values=True)
                u_val = parsed.get("username", [""])[-1].strip()
                p_val = parsed.get("password", [""])[-1].strip()
                try:
                    expected_user, expected_password = load_dashboard_credentials()
                except (OSError, ValueError, RuntimeError) as exc:
                    body = render_login_page(
                        login_path=login_path,
                        error="پیکربندی ورود ناقص است؛ با اپراتور تماس بگیرید",
                    )
                    self._headers(HTTPStatus.UNAUTHORIZED, "text/html; charset=utf-8", len(body))
                    self.wfile.write(body)
                    print(
                        json.dumps(
                            {
                                "event": "dashboard_credentials_error",
                                "error": f"{type(exc).__name__}: {exc}"[:500],
                            },
                            ensure_ascii=False,
                        ),
                        flush=True,
                    )
                    return

                user_ok = hmac.compare_digest(u_val, expected_user)
                pass_ok = hmac.compare_digest(p_val, expected_password)
                if user_ok and pass_ok:
                    new_token = session_store.create_session(expected_user)
                    cookie_str = f"coin_session_token={new_token}; Path=/; Max-Age=2592000; HttpOnly; SameSite=Lax"
                    self._redirect_with_cookie(normalized, cookie_str)
                    return
                else:
                    body = render_login_page(login_path=login_path, error="نام کاربری یا رمز عبور اشتباه است")
                    self._headers(HTTPStatus.UNAUTHORIZED, "text/html; charset=utf-8", len(body))
                    self.wfile.write(body)
                    return

            token = self._get_session_token()
            user_session = session_store.validate_session(token)
            if not user_session:
                if path.endswith(".json") or path == parse_offer_path:
                    body = b'{"error":"unauthorized"}'
                    self._headers(HTTPStatus.UNAUTHORIZED, "application/json; charset=utf-8", len(body))
                    self.wfile.write(body)
                else:
                    self._redirect(login_path)
                return
            if path == parser_feedback_path:
                origin = self.headers.get("Origin")
                referer = self.headers.get("Referer")
                expected_host = self.headers.get("Host", "")
                for candidate in (origin, referer):
                    if not candidate:
                        continue
                    parsed_candidate = urlsplit(candidate)
                    if parsed_candidate.netloc and parsed_candidate.netloc != expected_host:
                        body = b'{"error":"cross_origin_forbidden"}'
                        self._headers(
                            HTTPStatus.FORBIDDEN,
                            "application/json; charset=utf-8",
                            len(body),
                        )
                        self.wfile.write(body)
                        return
                try:
                    content_length = int(self.headers.get("Content-Length", "0"))
                except ValueError:
                    content_length = 0
                if content_length <= 0 or content_length > 4_096:
                    body = b'{"error":"invalid_parser_feedback_request"}'
                    self._headers(
                        HTTPStatus.BAD_REQUEST,
                        "application/json; charset=utf-8",
                        len(body),
                    )
                    self.wfile.write(body)
                    return
                try:
                    payload = json.loads(
                        self.rfile.read(content_length).decode(
                            "utf-8", errors="strict"
                        )
                    )
                    if not isinstance(payload, dict):
                        raise CoinGroupFeedbackError(
                            "parser_feedback_payload_invalid"
                        )
                    result = submit_coin_group_parser_feedback(
                        conversation_db,
                        feedback_db,
                        payload,
                        reviewer=user_session,
                        calibration_corpus_db=calibration_corpus_db,
                    )
                except (
                    CoinGroupFeedbackError,
                    UnicodeDecodeError,
                    json.JSONDecodeError,
                    OSError,
                    sqlite3.Error,
                ) as exc:
                    body = json.dumps(
                        {"error": _parser_feedback_error_message(exc)},
                        ensure_ascii=False,
                    ).encode("utf-8")
                    self._headers(
                        HTTPStatus.BAD_REQUEST,
                        "application/json; charset=utf-8",
                        len(body),
                    )
                    self.wfile.write(body)
                    return
                body = json.dumps(result, ensure_ascii=False).encode("utf-8")
                self._headers(
                    HTTPStatus.OK,
                    "application/json; charset=utf-8",
                    len(body),
                )
                self.wfile.write(body)
                print(
                    json.dumps(
                        {
                            "event": "coin_group_parser_feedback_recorded",
                            "review_revision": result["review_revision"],
                            "ambiguous_field_count": len(
                                result["ambiguous_fields"]
                            ),
                        },
                        ensure_ascii=False,
                    ),
                    flush=True,
                )
                return
            if path == group_live_control_path:
                # The endpoint is authenticated and rejects cross-origin
                # browser submissions when the browser supplies Origin or
                # Referer.  This keeps the operator switch from becoming a
                # CSRF-able state mutation while preserving simple clients
                # that do not send either header.
                origin = self.headers.get("Origin")
                referer = self.headers.get("Referer")
                expected_host = self.headers.get("Host", "")
                for candidate in (origin, referer):
                    if not candidate:
                        continue
                    parsed_candidate = urlsplit(candidate)
                    if parsed_candidate.netloc and parsed_candidate.netloc != expected_host:
                        body = b'{"error":"cross_origin_forbidden"}'
                        self._headers(
                            HTTPStatus.FORBIDDEN,
                            "application/json; charset=utf-8",
                            len(body),
                        )
                        self.wfile.write(body)
                        return
                try:
                    content_length = int(self.headers.get("Content-Length", "0"))
                except ValueError:
                    content_length = 0
                if content_length <= 0 or content_length > 1_024:
                    body = b'{"error":"invalid_control_request"}'
                    self._headers(
                        HTTPStatus.BAD_REQUEST,
                        "application/json; charset=utf-8",
                        len(body),
                    )
                    self.wfile.write(body)
                    return
                payload = self.rfile.read(content_length).decode(
                    "utf-8", errors="replace"
                )
                action = parse_qs(payload, keep_blank_values=True).get(
                    "action", [""]
                )[-1].strip().lower()
                if action not in {"connect", "disconnect"}:
                    body = b'{"error":"invalid_control_action"}'
                    self._headers(
                        HTTPStatus.BAD_REQUEST,
                        "application/json; charset=utf-8",
                        len(body),
                    )
                    self.wfile.write(body)
                    return
                group_live_control.set_enabled(
                    action == "connect", changed_by=user_session
                )
                try:
                    refresh_estimate()
                except Exception as exc:
                    print(
                        json.dumps(
                            {
                                "event": "group_live_control_refresh_failed",
                                "action": action,
                                "error": f"{type(exc).__name__}: {exc}"[:500],
                            },
                            ensure_ascii=False,
                        ),
                        flush=True,
                    )
                self._redirect(normalized)
                return
            if path == parse_offer_path:
                try:
                    content_length = int(self.headers.get("Content-Length", "0"))
                except ValueError:
                    content_length = 0
                if content_length <= 0 or content_length > 2_000:
                    body = b'{"error":"invalid_text"}'
                    self._headers(
                        HTTPStatus.BAD_REQUEST,
                        "application/json; charset=utf-8",
                        len(body),
                    )
                    self.wfile.write(body)
                    return
                text = self.rfile.read(content_length).decode(
                    "utf-8", errors="replace"
                )
                body = json.dumps(
                    parse_offer_text(
                        text,
                        conversation_db=conversation_db,
                    ),
                    ensure_ascii=False,
                ).encode("utf-8")
                self._headers(
                    HTTPStatus.OK,
                    "application/json; charset=utf-8",
                    len(body),
                )
                self.wfile.write(body)
                return
            if path == condition_review_decision_path:
                if not self._same_origin_request():
                    body = json.dumps(
                        {"error": "درخواست خارج از صفحهٔ تخمین پذیرفته نیست."},
                        ensure_ascii=False,
                    ).encode("utf-8")
                    self._headers(
                        HTTPStatus.FORBIDDEN,
                        "application/json; charset=utf-8",
                        len(body),
                    )
                    self.wfile.write(body)
                    return
                try:
                    content_length = int(self.headers.get("Content-Length", "0"))
                except ValueError:
                    content_length = 0
                if content_length <= 0 or content_length > 8_192:
                    body = json.dumps(
                        {"error": "اندازهٔ درخواست بازبینی نامعتبر است."},
                        ensure_ascii=False,
                    ).encode("utf-8")
                    self._headers(
                        HTTPStatus.BAD_REQUEST,
                        "application/json; charset=utf-8",
                        len(body),
                    )
                    self.wfile.write(body)
                    return
                try:
                    payload = json.loads(
                        self.rfile.read(content_length).decode("utf-8", errors="strict")
                    )
                    if not isinstance(payload, dict):
                        raise ConditionReviewError("condition_review_payload_invalid")
                    result = condition_review_service.record(
                        payload, reviewer=user_session
                    )
                    body = json.dumps(result, ensure_ascii=False).encode("utf-8")
                    status = HTTPStatus.OK
                except ConditionReviewError as exc:
                    messages = {
                        "condition_review_revision_conflict": "این نمونه در صفحهٔ دیگری اصلاح شده؛ صفحه را تازه کنید.",
                        "condition_review_family_required": "برای آفر شرط‌دار حداقل یک خانواده انتخاب کنید.",
                        "condition_review_family_not_allowed": "برای آفر بدون شرط یا مبهم، خانواده انتخاب نکنید.",
                        "condition_review_span_required": "عبارت شرط یا معنای اختصار آن را وارد کنید.",
                        "condition_review_span_not_allowed": "برای آفر بدون شرط یا مبهم، قطعهٔ شرط را خالی بگذارید.",
                        "condition_review_alias_family_mismatch": "خانوادهٔ مرتبط با هر عبارت شرط را انتخاب کنید.",
                        "condition_review_span_not_in_offer": "عبارت شرط یا اختصار شناخته‌شدهٔ آن در متن آفر پیدا نشد.",
                        "condition_review_deadline_invalid": "مهلت را به‌شکل 14:00، AMBIGUOUS یا خالی وارد کنید.",
                        "condition_review_sample_not_found": "این نمونه دیگر در منبع خصوصی در دسترس نیست.",
                    }
                    body = json.dumps(
                        {
                            "error": messages.get(
                                str(exc), "مقادیر بازبینی معتبر نیستند."
                            )
                        },
                        ensure_ascii=False,
                    ).encode("utf-8")
                    status = (
                        HTTPStatus.CONFLICT
                        if str(exc) == "condition_review_revision_conflict"
                        else HTTPStatus.BAD_REQUEST
                    )
                except (UnicodeDecodeError, json.JSONDecodeError, OSError, sqlite3.Error):
                    body = json.dumps(
                        {"error": "ثبت بازبینی انجام نشد؛ دوباره تلاش کنید."},
                        ensure_ascii=False,
                    ).encode("utf-8")
                    status = HTTPStatus.BAD_REQUEST
                self._headers(status, "application/json; charset=utf-8", len(body))
                self.wfile.write(body)
                return
            if path != manual_path:
                body = b"Not found"
                self._headers(HTTPStatus.NOT_FOUND, "text/plain; charset=utf-8", len(body))
                self.wfile.write(body)
                return
            if write_token is None:
                body = b"Manual entry is disabled"
                self._headers(HTTPStatus.SERVICE_UNAVAILABLE, "text/plain; charset=utf-8", len(body))
                self.wfile.write(body)
                return
            try:
                content_length = int(self.headers.get("Content-Length", "0"))
            except ValueError:
                content_length = 0
            if content_length <= 0 or content_length > MAX_MANUAL_FORM_BYTES:
                self._redirect(manual_path + "?" + urlencode({"entry": "invalid"}))
                return
            payload = self.rfile.read(content_length).decode("utf-8", errors="replace")
            parsed = parse_qs(payload, keep_blank_values=True)
            form = {key: values[-1] for key, values in parsed.items()}
            try:
                if form.pop("entry_mode", "offer") == "confirm_existing":
                    insert_manual_trade_for_open_offer(conversation_db, form)
                else:
                    insert_manual_entry(conversation_db, form)
            except (ValueError, sqlite3.Error):
                self._redirect(manual_path + "?" + urlencode({"entry": "invalid"}))
                return
            try:
                refresh_estimate()
                status = "saved"
            except Exception:
                status = "saved_refresh_failed"
            self._redirect(manual_path + "?" + urlencode({"entry": status}))

        def log_message(self, message_format: str, *args: object) -> None:
            print(
                json.dumps(
                    {
                        "event": "http_access",
                        "remote": self.address_string(),
                        "message": message_format % args,
                    },
                    ensure_ascii=False,
                ),
                flush=True,
            )

    return Handler


def start_web_server(
    host: str,
    port: int,
    route: str,
    state: StateStore,
    *,
    market_db: Path,
    conversation_db: Path,
    calibration_db: Path,
    feedback_db: Path,
    calibration_corpus_db: Path,
    coin_group_staging_db: Path | None,
    write_token: str | None,
    refresh_estimate,
    group_live_control: GroupLiveInputControl,
) -> ThreadingHTTPServer:
    server = ThreadingHTTPServer(
        (host, port),
        handler_factory(
            route,
            state,
            market_db=market_db,
            conversation_db=conversation_db,
            calibration_db=calibration_db,
            feedback_db=feedback_db,
            calibration_corpus_db=calibration_corpus_db,
            coin_group_staging_db=coin_group_staging_db,
            write_token=write_token,
            refresh_estimate=refresh_estimate,
            group_live_control=group_live_control,
        ),
    )
    thread = threading.Thread(target=server.serve_forever, name="web", daemon=True)
    thread.start()
    return server


def raw_post_from_message(message: object) -> RawPost | None:
    published = getattr(message, "date", None)
    if published is None:
        return None
    if published.tzinfo is None:
        published = published.replace(tzinfo=timezone.utc)
    published_at = iso_utc(published)
    message_id = int(getattr(message, "id"))
    raw_text = getattr(message, "message", None) or ""
    return RawPost(
        message_id=message_id,
        published_at_utc=published_at,
        raw_text=raw_text,
    )


def persist_message(
    connection,
    source_code: str,
    username: str,
    message: object,
    *,
    commit: bool = True,
    infer_trade_sides: bool = True,
) -> int:
    post = raw_post_from_message(message)
    if post is None:
        return 0
    is_forwarded = getattr(message, "fwd_from", None) is not None
    events = [] if is_forwarded else parse_message(username, post.raw_text)
    if not events:
        return 0
    max_attempts = 4
    for attempt in range(max_attempts):
        try:
            raw_post_id = upsert_raw_post(
                connection,
                source_code=source_code,
                post=post,
            )
            event_count = replace_price_events(
                connection,
                raw_post_id=raw_post_id,
                event_time_utc=post.published_at_utc,
                events=events,
            )
            if infer_trade_sides and source_code == "MELTED_FLOW":
                infer_naghdp_trade_sides(connection, raw_post_id=raw_post_id)
            if commit:
                connection.commit()
            return event_count
        except sqlite3.OperationalError as exc:
            connection.rollback()
            retryable = "locked" in str(exc).lower() or "busy" in str(exc).lower()
            if not retryable or attempt == max_attempts - 1:
                raise
            time.sleep(0.2 * (attempt + 1))
        except Exception:
            connection.rollback()
            raise
    raise RuntimeError("unreachable persistence retry state")


def refresh_estimate(
    model: dict[str, Any],
    market_db: Path,
    conversation_db: Path,
    state_path: Path,
    state: StateStore,
    *,
    calibration_db: Path | None = None,
    regime_market_db: Path | None = None,
    end: datetime | None = None,
    group_live_control: GroupLiveInputControl | None = None,
    shadow_model_path: Path | None = None,
    shadow_state_path: Path | None = None,
    research_shadow_model_path: Path | None = None,
    research_shadow_state_path: Path | None = None,
    ml_shadow_model_path: Path | None = None,
    ml_shadow_state_path: Path | None = None,
    health_config: InputHealthConfig | None = None,
) -> dict[str, Any]:
    effective_end = (end or datetime.now(timezone.utc)).astimezone(timezone.utc).replace(microsecond=0)
    effective_calibration_db = calibration_db or DEFAULT_CALIBRATION_DB
    if effective_calibration_db.resolve() == conversation_db.resolve():
        raise ValueError(
            "calibration_db must differ from the promotion-owned conversation_db"
        )
    control = group_live_control.get() if group_live_control else {
        "enabled": True,
        "disabled_since_utc": None,
        "changed_at_utc": None,
        "changed_by": None,
    }
    enabled = bool(control.get("enabled", True))
    disabled_since = None
    if not enabled and control.get("disabled_since_utc"):
        try:
            disabled_since = parse_datetime(str(control["disabled_since_utc"]))
        except (TypeError, ValueError):
            disabled_since = effective_end
    reconnect_at = None
    if enabled and control.get("changed_at_utc"):
        try:
            reconnect_at = parse_datetime(str(control["changed_at_utc"]))
        except (TypeError, ValueError):
            reconnect_at = None
    # Reconcile first so observations that arrived while the group gate was
    # disconnected can calibrate this very estimate after reconnection.
    calibration_connection = open_calibration_connection(effective_calibration_db)
    observation_connection = open_conversation_read_connection(conversation_db)
    try:
        reconciliation = (
            reconcile_predictions(
                calibration_connection,
                now=effective_end,
                live_group_enabled=True,
                reconnect_at=reconnect_at,
                observation_connection=observation_connection,
            )
            if enabled
            else {
                "evaluated": 0,
                "residuals": [],
                "reconnect_bridged": 0,
                "status": "DEFERRED_GROUP_INPUT_DISCONNECTED",
            }
        )
        outcome_metrics = summarize_model_outcomes(
            calibration_connection,
            as_of=effective_end,
        )
        calibration_connection.commit()
    except Exception:
        calibration_connection.rollback()
        calibration_connection.close()
        raise
    finally:
        observation_connection.close()
    calibration_connection.close()
    previous_state = state.get()
    previous_settlements = previous_state.get("settlements")
    previous_settlements = (
        previous_settlements if isinstance(previous_settlements, dict) else {}
    )
    previous_market_regimes = {
        settlement: body.get("market_regime")
        for settlement, body in previous_settlements.items()
        if isinstance(body, dict) and isinstance(body.get("market_regime"), dict)
    }
    estimate = estimate_rates(
        model,
        market_db,
        effective_end,
        conversation_db,
        regime_market_db=regime_market_db,
        previous_market_regimes=previous_market_regimes,
        live_group_events_enabled=enabled,
        group_live_events_before=disabled_since,
    )
    # ML residual is trained for the structural (pre-online-residual) book.
    # Keep an immutable branch so serving does not mix its baseline with the
    # main model's learned online calibration.
    ml_structural_estimate = deepcopy(estimate)
    finalization = {"term_structure_fixes": [], "low_date_rows": 0, "band_widened": 0}
    calibration_connection = open_calibration_connection(effective_calibration_db)
    try:
        online_metadata = apply_snapshot_calibration(
            calibration_connection,
            settlements=estimate.get("settlements", {}),
        )
        recent_realized_metadata = apply_recent_realized_snapshot_calibration(
            calibration_connection,
            settlements=estimate.get("settlements", {}),
            as_of=effective_end,
        )
        finalization = finalize_deterministic_book(estimate)
        calibration_connection.commit()
    except Exception:
        calibration_connection.rollback()
        calibration_connection.close()
        raise
    calibration_connection.close()
    control["last_applied_at_utc"] = iso_utc(datetime.now(timezone.utc))
    estimate["live_group_input_control"] = control
    estimate["service_status"] = "RUNNING"
    estimate["manual_entry_counts"] = manual_entry_counts(conversation_db)
    light = shadow_light_mode()
    shadow_meta = run_shadow_parallel(
        live_estimate=estimate,
        market_db=market_db,
        regime_market_db=regime_market_db,
        conversation_db=conversation_db,
        end=effective_end,
        shadow_model_path=shadow_model_path,
        shadow_state_path=shadow_state_path or DEFAULT_SHADOW_STATE,
        live_group_events_enabled=enabled,
        group_live_events_before=disabled_since,
        finalize_book=finalize_deterministic_book,
    )
    research_meta = run_shadow_parallel(
        live_estimate=estimate,
        market_db=market_db,
        regime_market_db=regime_market_db,
        conversation_db=conversation_db,
        end=effective_end,
        shadow_model_path=research_shadow_model_path
        if research_shadow_model_path is not None
        else DEFAULT_RESEARCH_SHADOW_MODEL,
        shadow_state_path=research_shadow_state_path or DEFAULT_RESEARCH_SHADOW_STATE,
        live_group_events_enabled=enabled,
        group_live_events_before=disabled_since,
        finalize_book=finalize_deterministic_book,
    )
    ml_meta = run_ml_residual_shadow(
        live_estimate=ml_structural_estimate,
        end=effective_end,
        artifact_path=ml_shadow_model_path
        if ml_shadow_model_path is not None
        else DEFAULT_ML_SHADOW_MODEL,
        shadow_state_path=ml_shadow_state_path or DEFAULT_ML_SHADOW_STATE_PATH,
        comparison_estimate=estimate,
        finalize_book=finalize_deterministic_book,
    )
    estimate["shadow_parallel"] = {
        "enabled": shadow_meta.get("enabled"),
        "status": shadow_meta.get("status"),
        "shadow_model_path": shadow_meta.get("shadow_model_path"),
        "shadow_model_kind": shadow_meta.get("shadow_model_kind"),
        "comparison_vs_live": shadow_meta.get("comparison_vs_live"),
        "authoritative_override": False,
        "state_path": str(shadow_state_path or DEFAULT_SHADOW_STATE),
        "label": "سایه ۱ — مدل قبلی زنده",
        "shared_live_window_end_utc": estimate.get("window_end_utc"),
        "light_mode": light,
    }
    estimate["research_shadow_parallel"] = {
        "enabled": research_meta.get("enabled"),
        "status": research_meta.get("status"),
        "shadow_model_path": research_meta.get("shadow_model_path"),
        "shadow_model_kind": research_meta.get("shadow_model_kind"),
        "comparison_vs_live": research_meta.get("comparison_vs_live"),
        "authoritative_override": False,
        "state_path": str(research_shadow_state_path or DEFAULT_RESEARCH_SHADOW_STATE),
        "label": "سایه ۲ — کاندید بازگشایی صبح",
        "shared_live_window_end_utc": estimate.get("window_end_utc"),
        "light_mode": light,
    }
    estimate["ml_shadow_parallel"] = {
        "enabled": ml_meta.get("enabled"),
        "status": ml_meta.get("status"),
        "shadow_model_path": ml_meta.get("shadow_model_path"),
        "shadow_model_kind": ml_meta.get("shadow_model_kind"),
        "comparison_vs_live": ml_meta.get("comparison_vs_live"),
        "authoritative_override": False,
        "state_path": str(ml_shadow_state_path or DEFAULT_ML_SHADOW_STATE_PATH),
        "label": "سایه ۳ — مدل یادگیری ماشین",
        "shared_live_window_end_utc": estimate.get("window_end_utc"),
        "light_mode": light,
    }
    # Main book learns from shadows vs morning truth (bounded; not a model swap).
    # Cross-calibration is research-only unless an operator explicitly opts
    # in; a shadow must never promote itself through a default environment.
    cross_apply = (not light) and _env_flag("COIN_RATE_ESTIMATOR_SHADOW_CROSS_CAL_APPLY", "0")
    if light:
        estimate["shadow_cross_calibration"] = {
            "status": "LIGHT_MODE_SKIPPED",
            "applied_count": 0,
        }
    else:
        estimate["shadow_cross_calibration"] = maybe_run_shadow_cross_calibration(
            live_estimate=estimate,
            conversation_db=conversation_db,
            end=effective_end,
            shadow_state_paths={
                "سایه۱-قبلی": shadow_state_path or DEFAULT_SHADOW_STATE,
                "سایه۲-بازگشایی": research_shadow_state_path or DEFAULT_RESEARCH_SHADOW_STATE,
                "سایه۳-ML": ml_shadow_state_path or DEFAULT_ML_SHADOW_STATE_PATH,
            },
            apply=cross_apply,
        )
    if (not light) and estimate["shadow_cross_calibration"].get("applied_count"):
        finalization = finalize_deterministic_book(estimate)
    # MAIN_ONLINE keeps its 30-second learning cadence.  Accuracy is a separate
    # cohort: the same final main book plus all three challengers are recorded
    # only when all four exist, at one exact timestamp.  This prevents a later
    # trade from scoring a 30-second main forecast against a two-minute shadow
    # forecast and calling that a fair comparison.
    comparison_books = (
        (MAIN_COMPARISON_MODEL_ID, str(model.get("model_kind") or "MAIN"), estimate),
        ("SHADOW1_PREVIOUS", str(shadow_meta.get("shadow_model_kind") or "UNKNOWN"), shadow_meta.get("estimate")),
        ("SHADOW2_MORNING_REOPEN", str(research_meta.get("shadow_model_kind") or "UNKNOWN"), research_meta.get("estimate")),
        ("SHADOW3_ML_RESIDUAL", str(ml_meta.get("shadow_version") or "UNKNOWN"), ml_meta.get("estimate")),
    )
    comparison_ready = all(isinstance(book, dict) for _, _, book in comparison_books)
    comparison_commodities: dict[str, set[str]] = {}
    if comparison_ready:
        settlement_sets = [
            set((book.get("settlements") or {}).keys())
            for _, _, book in comparison_books
            if isinstance(book, dict)
        ]
        shared_settlements = set.intersection(*settlement_sets) if settlement_sets else set()
        for settlement in shared_settlements:
            book_commodities: list[set[str]] = []
            for _, _, book in comparison_books:
                payload = (book.get("settlements") or {}).get(settlement, {})
                names: set[str] = set()
                for rate in payload.get("rates", []) if isinstance(payload, dict) else []:
                    if not isinstance(rate, dict):
                        continue
                    try:
                        value = float(rate.get("estimated_price_toman"))
                    except (TypeError, ValueError):
                        continue
                    name = str(rate.get("commodity_name") or "")
                    if name and math.isfinite(value) and value > 0:
                        names.add(name)
                book_commodities.append(names)
            comparison_commodities[str(settlement)] = (
                set.intersection(*book_commodities) if book_commodities else set()
            )
    prediction_books = [
        (
            MAIN_MODEL_ID,
            str(model.get("model_kind") or "MAIN"),
            estimate,
            LEARNING_EVALUATION_ROLE,
            None,
        )
    ]
    if comparison_ready:
        prediction_books.extend(
            (
                model_id,
                model_version,
                book,
                COMPARISON_EVALUATION_ROLE,
                effective_end,
            )
            for model_id, model_version, book in comparison_books
        )
    calibration_connection = open_calibration_connection(effective_calibration_db)
    try:
        ensure_online_schema(calibration_connection)
        predictions_recorded = 0
        predictions_by_model: dict[str, int] = {}
        for model_id, model_version, book, evaluation_role, comparison_cohort in prediction_books:
            if not isinstance(book, dict):
                continue
            count = 0
            for settlement, payload in (book.get("settlements") or {}).items():
                if not isinstance(payload, dict):
                    continue
                rates = list(payload.get("rates", []))
                if evaluation_role == COMPARISON_EVALUATION_ROLE:
                    shared = comparison_commodities.get(str(settlement), set())
                    rates = [
                        rate
                        for rate in rates
                        if isinstance(rate, dict)
                        and str(rate.get("commodity_name") or "") in shared
                    ]
                count += record_predictions(
                    calibration_connection,
                    prediction_time=effective_end,
                    settlement=str(settlement),
                    rates=rates,
                    group_live_enabled=enabled,
                    model_id=model_id,
                    model_version=model_version,
                    evaluation_role=evaluation_role,
                    comparison_cohort=comparison_cohort,
                )
            predictions_by_model[model_id] = count
            predictions_recorded += count
        # One learning book plus four comparison books write where one used to.
        # Bounding the ledger cannot wait
        # for an operator to remember a CLI, so maintenance runs here — but at
        # most hourly, so the refresh path stays free.
        ledger_maintenance = maintain_prediction_ledger(
            calibration_connection, as_of=effective_end
        )
        calibration_connection.commit()
    except Exception:
        calibration_connection.rollback()
        calibration_connection.close()
        raise
    calibration_connection.close()
    estimate["online_residual_learning"] = {
        "mode": "BOUNDED_ONLINE_RESIDUAL_CALIBRATION",
        "reconciliation": reconciliation,
        # Accuracy against later realised trades.  This is the only promotion
        # evidence; the per-shadow ``comparison_vs_live`` block is divergence
        # from the main book, not a quality score.
        "model_outcomes": outcome_metrics,
        "calibration": online_metadata,
        "recent_realized_calibration": recent_realized_metadata,
        "predictions_recorded": predictions_recorded,
        "predictions_by_model": predictions_by_model,
        "comparison_cohort_ready": comparison_ready,
        "ledger_maintenance": ledger_maintenance,
        "automatic_model_weight_promotion": False,
        "deterministic_finalization": finalization,
    }
    if health_config is not None:
        health = build_estimator_input_health(
            estimate,
            as_of=effective_end,
            config=health_config,
        )
        estimate["input_health"] = health
        estimate["service_status"] = {
            "HEALTHY": "RUNNING",
            "DEGRADED": "DEGRADED",
            "CRITICAL": "INPUT_CRITICAL",
        }.get(str(health.get("status") or "CRITICAL"), "INPUT_CRITICAL")
    state.set(estimate)
    write_json_atomic(state_path, estimate, mode=0o644)
    return estimate


async def estimation_loop(
    model: dict[str, Any],
    market_db: Path,
    conversation_db: Path,
    calibration_db: Path,
    state_path: Path,
    state: StateStore,
    group_live_control: GroupLiveInputControl,
    *,
    regime_market_db: Path | None = None,
    health_config: InputHealthConfig | None = None,
    shadow_model_path: Path | None = None,
    shadow_state_path: Path | None = None,
    research_shadow_model_path: Path | None = None,
    research_shadow_state_path: Path | None = None,
    ml_shadow_model_path: Path | None = None,
    ml_shadow_state_path: Path | None = None,
) -> None:
    last_run: datetime | None = None
    refresh_seconds = estimate_refresh_seconds()
    while True:
        now = datetime.now(timezone.utc).replace(microsecond=0)
        if last_run is None or (now - last_run).total_seconds() >= refresh_seconds:
            end = now
            try:
                estimate = refresh_estimate(
                    model,
                    market_db,
                    conversation_db,
                    state_path,
                    state,
                    calibration_db=calibration_db,
                    regime_market_db=regime_market_db,
                    end=end,
                    group_live_control=group_live_control,
                    shadow_model_path=shadow_model_path,
                    shadow_state_path=shadow_state_path,
                    research_shadow_model_path=research_shadow_model_path,
                    research_shadow_state_path=research_shadow_state_path,
                    ml_shadow_model_path=ml_shadow_model_path,
                    ml_shadow_state_path=ml_shadow_state_path,
                    health_config=health_config,
                )
                print(
                    json.dumps(
                        {
                            "event": "estimate_complete",
                            "window_end_utc": estimate["window_end_utc"],
                            "settlements": list(estimate["settlements"]),
                            "input_health_status": (
                                estimate.get("input_health") or {}
                            ).get("status"),
                            "input_health_reason_codes": (
                                estimate.get("input_health") or {}
                            ).get("reason_codes", []),
                        },
                        ensure_ascii=False,
                    ),
                    flush=True,
                )
                last_run = end
            except Exception as exc:
                failed = state.get()
                failed["service_status"] = "ESTIMATION_ERROR"
                failed["last_error"] = f"{type(exc).__name__}: {exc}"[:500]
                failed["generated_at_utc"] = iso_utc(datetime.now(timezone.utc))
                state.set(failed)
                print(
                    json.dumps(
                        {"event": "estimate_failed", "error": failed["last_error"]},
                        ensure_ascii=False,
                    ),
                    flush=True,
                )
        await asyncio.sleep(1)


def _channel_backfill_cutoff(
    connection: sqlite3.Connection,
    source_code: str,
    *,
    now_utc: datetime,
    backfill_minutes: int,
    max_gap_minutes: int = 360,
) -> datetime:
    default_cutoff = now_utc - timedelta(minutes=backfill_minutes)
    max_gap_cutoff = now_utc - timedelta(minutes=max(backfill_minutes, max_gap_minutes))
    row = connection.execute(
        "SELECT MAX(published_at_utc) AS latest_utc FROM raw_posts WHERE source_code = ?",
        (source_code,),
    ).fetchone()
    latest_raw = row["latest_utc"] if row is not None else None
    if not latest_raw:
        return default_cutoff
    try:
        latest_utc = datetime.fromisoformat(str(latest_raw).replace("Z", "+00:00"))
    except ValueError:
        return default_cutoff
    if latest_utc.tzinfo is None:
        latest_utc = latest_utc.replace(tzinfo=timezone.utc)
    else:
        latest_utc = latest_utc.astimezone(timezone.utc)
    gap_cutoff = latest_utc - timedelta(minutes=2)
    return max(max_gap_cutoff, min(default_cutoff, gap_cutoff))


async def _public_collector_heartbeat(
    client: object,
    health_path: Path,
    *,
    channel_count: int,
    configured_channel_count: int | None = None,
    unavailable_channel_count: int = 0,
) -> None:
    while True:
        connected = bool(client.is_connected())  # type: ignore[attr-defined]
        details: dict[str, object] = {
            "connected": connected,
            "channel_count": channel_count,
            "unavailable_channel_count": unavailable_channel_count,
        }
        if configured_channel_count is not None:
            details["configured_channel_count"] = configured_channel_count
        update_probe_state(
            health_path,
            source="PUBLIC_MARKET_TELEGRAM",
            status="HEALTHY" if connected else "FAILED",
            successful=connected,
            error_code=None if connected else "TELEGRAM_DISCONNECTED",
            details=details,
        )
        if not connected:
            raise RuntimeError("public_market_telegram_disconnected")
        await asyncio.sleep(15)


async def live_collection_loop(
    market_db: Path,
    backfill_minutes: int,
    channels: tuple[str, ...],
    *,
    health_state_path: Path | None = None,
) -> None:
    health_path = health_state_path or market_db.parent / PUBLIC_COLLECTOR_HEALTH_NAME
    update_probe_state(
        health_path,
        source="PUBLIC_MARKET_TELEGRAM",
        status="STARTING",
        successful=None,
        details={"configured_channel_count": len(channels)},
    )
    connection = None
    client = None
    try:
        try:
            from telethon import TelegramClient, events
        except ImportError as exc:
            raise RuntimeError("Telethon is unavailable in collector .deps") from exc

        settings = Settings.with_interactive_credentials()
        connection = connect(market_db)
        initialize(connection)
        client = TelegramClient(
            str(settings.session_path),
            settings.api_id,
            settings.api_hash,
            flood_sleep_threshold=60,
            sequential_updates=True,
        )
        await client.connect()
        if not await client.is_user_authorized():
            if not settings.phone:
                raise RuntimeError(
                    "Telegram session is not authorised and TELEGRAM_PHONE is not configured"
                )
            await client.start(phone=settings.phone)
        entities = []
        channel_by_peer: dict[int, tuple[str, str, str]] = {}
        unavailable_channels: dict[str, str] = {}
        for requested in channels:
            try:
                entity, source_code, username, title = await resolve_configured_channel(
                    client, requested
                )
                peer_id = int(getattr(entity, "id"))
            except (asyncio.CancelledError, KeyboardInterrupt):
                raise
            except Exception as exc:  # noqa: BLE001
                unavailable_channels[requested] = type(exc).__name__
                print(
                    json.dumps(
                        {
                            "event": "channel_resolution_degraded",
                            "channel": f"@{requested.lstrip('@')}",
                            "error_type": type(exc).__name__,
                        },
                        ensure_ascii=False,
                    ),
                    flush=True,
                )
                continue
            channel_by_peer[peer_id] = (source_code, username, title)
            entities.append(entity)

        if not entities:
            raise RuntimeError("no_public_telegram_channels_resolved")

        now_utc = datetime.now(timezone.utc)
        for entity in entities:
            peer_id = int(getattr(entity, "id"))
            source_code, username, title = channel_by_peer[peer_id]
            cutoff = _channel_backfill_cutoff(
                connection,
                source_code,
                now_utc=now_utc,
                backfill_minutes=backfill_minutes,
            )
            messages = 0
            price_events = 0
            backfill_messages = []
            try:
                async for message in client.iter_messages(entity):
                    published = getattr(message, "date", None)
                    if published is None:
                        continue
                    if published.tzinfo is None:
                        published = published.replace(tzinfo=timezone.utc)
                    if published < cutoff:
                        break
                    backfill_messages.append(message)
                for message in reversed(backfill_messages):
                    price_events += persist_message(
                        connection,
                        source_code,
                        username,
                        message,
                        commit=False,
                        infer_trade_sides=False,
                    )
                    messages += 1
                    if messages % 250 == 0:
                        connection.commit()
                side_links = (
                    infer_naghdp_trade_sides(connection, since_utc=iso_utc(cutoff))
                    if source_code == "MELTED_FLOW"
                    else {"examined": 0, "matched": 0, "unresolved": 0}
                )
                connection.commit()
            except (asyncio.CancelledError, KeyboardInterrupt):
                raise
            except Exception as exc:  # noqa: BLE001
                connection.rollback()
                unavailable_channels[username] = type(exc).__name__
                print(
                    json.dumps(
                        {
                            "event": "live_backfill_degraded",
                            "channel": f"@{username}",
                            "error_type": type(exc).__name__,
                            "cutoff_utc": iso_utc(cutoff),
                        },
                        ensure_ascii=False,
                    ),
                    flush=True,
                )
                continue
            print(
                json.dumps(
                    {
                        "event": "live_backfill_complete",
                        "channel": f"@{username}",
                        "title": title,
                        "messages": messages,
                        "price_events": price_events,
                        "trade_side_links": side_links,
                        "cutoff_utc": iso_utc(cutoff),
                    },
                    ensure_ascii=False,
                ),
                flush=True,
            )

        @client.on(events.NewMessage(chats=entities))
        async def handle_new_message(event) -> None:
            message = event.message
            peer = getattr(message, "peer_id", None)
            peer_id = getattr(peer, "channel_id", None)
            metadata = channel_by_peer.get(int(peer_id)) if peer_id is not None else None
            if metadata is None:
                return
            source_code, username, title = metadata
            count = persist_message(connection, source_code, username, message)
            published = getattr(message, "date", None)
            print(
                json.dumps(
                    {
                        "event": "live_message",
                        "channel": f"@{username}",
                        "title": title,
                        "message_id": int(message.id),
                        "source_datetime_utc": iso_utc(published),
                        "price_events": count,
                    },
                    ensure_ascii=False,
                ),
                flush=True,
            )

        print(
            json.dumps(
                {
                    "event": "telegram_live_ready",
                    "channels": [f"@{item[1]}" for item in channel_by_peer.values()],
                },
                ensure_ascii=False,
            ),
            flush=True,
        )
        update_probe_state(
            health_path,
            source="PUBLIC_MARKET_TELEGRAM",
            status="HEALTHY",
            successful=True,
            details={
                "connected": True,
                "channel_count": len(entities),
                "configured_channel_count": len(channels),
                "unavailable_channel_count": len(unavailable_channels),
            },
        )
        heartbeat_task = asyncio.create_task(
            _public_collector_heartbeat(
                client,
                health_path,
                channel_count=len(entities),
                configured_channel_count=len(channels),
                unavailable_channel_count=len(unavailable_channels),
            )
        )
        disconnect_task = asyncio.create_task(client.run_until_disconnected())
        try:
            done, pending = await asyncio.wait(
                {disconnect_task, heartbeat_task},
                return_when=asyncio.FIRST_COMPLETED,
            )
            for finished in done:
                finished.result()
        finally:
            for task in (disconnect_task, heartbeat_task):
                if not task.done():
                    task.cancel()
            await asyncio.gather(
                disconnect_task, heartbeat_task, return_exceptions=True
            )
    except asyncio.CancelledError:
        update_probe_state(
            health_path,
            source="PUBLIC_MARKET_TELEGRAM",
            status="STOPPED",
            successful=None,
            error_code="COLLECTOR_CANCELLED",
        )
        raise
    except BaseException as exc:
        update_probe_state(
            health_path,
            source="PUBLIC_MARKET_TELEGRAM",
            status="FAILED",
            successful=False,
            error_code=f"TELEGRAM_{type(exc).__name__.upper()}",
        )
        raise
    finally:
        if client is not None:
            await client.disconnect()
        if connection is not None:
            connection.close()


async def external_collection_loop(
    market_db: Path,
    *,
    wallex_interval: int,
    ime_interval: int,
    ime_timeout: float,
    health_state_path: Path | None = None,
) -> None:
    if wallex_interval <= 0 or ime_interval < 0:
        raise ValueError(
            "Wallex interval must be positive and IME interval non-negative"
        )
    connection = connect(market_db)
    initialize(connection)
    health_path = health_state_path or market_db.parent / EXTERNAL_MARKET_HEALTH_NAME
    last_ime_attempt: datetime | None = None
    if ime_interval == 0:
        update_probe_state(
            health_path,
            source="IME_REALTIME_BOARD",
            status="DISABLED",
            successful=True,
            details={"configured_interval_seconds": 0},
        )
    try:
        while True:
            cycle_started = datetime.now(timezone.utc)
            try:
                wallex_rows = await asyncio.to_thread(fetch_wallex_live)
                if not wallex_rows:
                    raise ExternalSourceError("wallex_empty_snapshot")
                upsert_external_observations(connection, wallex_rows)
                update_probe_state(
                    health_path,
                    source="WALLEX_PUBLIC_API",
                    status="HEALTHY",
                    successful=True,
                    details={
                        "observation_count": len(wallex_rows),
                        "configured_interval_seconds": wallex_interval,
                    },
                )
                print(
                    json.dumps(
                        {
                            "event": "external_live",
                            "source": "WALLEX_PUBLIC_API",
                            "observations": len(wallex_rows),
                            "observed_at_utc": wallex_rows[0].observed_at_utc,
                        },
                        ensure_ascii=False,
                    ),
                    flush=True,
                )
            except Exception as exc:
                connection.rollback()
                update_probe_state(
                    health_path,
                    source="WALLEX_PUBLIC_API",
                    status="FAILED",
                    successful=False,
                    error_code=f"WALLEX_{type(exc).__name__.upper()}",
                    details={"configured_interval_seconds": wallex_interval},
                )
                print(
                    json.dumps(
                        {
                            "event": "external_live_failed",
                            "source": "WALLEX_PUBLIC_API",
                            "error": f"{type(exc).__name__}: {exc}"[:500],
                        },
                        ensure_ascii=False,
                    ),
                    flush=True,
                )

            try:
                paxg_rows = await asyncio.to_thread(fetch_binance_paxg_live)
                if not paxg_rows:
                    raise ExternalSourceError("binance_paxg_empty_snapshot")
                upsert_external_observations(connection, paxg_rows)
                update_probe_state(
                    health_path,
                    source="BINANCE_PAXG_PUBLIC_API",
                    status="HEALTHY",
                    successful=True,
                    details={
                        "observation_count": len(paxg_rows),
                        "configured_interval_seconds": wallex_interval,
                        "corroborating_books": 2,
                    },
                )
                print(
                    json.dumps(
                        {
                            "event": "external_live",
                            "source": "BINANCE_PAXG_PUBLIC_API",
                            "observations": len(paxg_rows),
                            "observed_at_utc": paxg_rows[0].observed_at_utc,
                        },
                        ensure_ascii=False,
                    ),
                    flush=True,
                )
            except Exception as exc:
                connection.rollback()
                update_probe_state(
                    health_path,
                    source="BINANCE_PAXG_PUBLIC_API",
                    status="FAILED",
                    successful=False,
                    error_code=f"BINANCE_PAXG_{type(exc).__name__.upper()}",
                    details={
                        "configured_interval_seconds": wallex_interval,
                        "corroborating_books": 2,
                    },
                )
                print(
                    json.dumps(
                        {
                            "event": "external_live_failed",
                            "source": "BINANCE_PAXG_PUBLIC_API",
                            "error": f"{type(exc).__name__}: {exc}"[:500],
                        },
                        ensure_ascii=False,
                    ),
                    flush=True,
                )

            should_poll_ime = ime_interval > 0 and (
                last_ime_attempt is None
                or (cycle_started - last_ime_attempt).total_seconds() >= ime_interval
            )
            if should_poll_ime:
                last_ime_attempt = cycle_started
                try:
                    ime_rows = await fetch_ime_live(timeout=ime_timeout)
                    if not ime_rows:
                        raise ExternalSourceError("ime_empty_snapshot")
                    upsert_external_observations(connection, ime_rows)
                    update_probe_state(
                        health_path,
                        source="IME_REALTIME_BOARD",
                        status="HEALTHY",
                        successful=True,
                        details={
                            "observation_count": len(ime_rows),
                            "configured_interval_seconds": ime_interval,
                        },
                    )
                    print(
                        json.dumps(
                            {
                                "event": "external_live",
                                "source": "IME_REALTIME_BOARD",
                                "observations": len(ime_rows),
                                "observed_at_utc": ime_rows[0].observed_at_utc,
                            },
                            ensure_ascii=False,
                        ),
                        flush=True,
                    )
                except (ExternalSourceError, OSError, TimeoutError, sqlite3.DatabaseError) as exc:
                    connection.rollback()
                    update_probe_state(
                        health_path,
                        source="IME_REALTIME_BOARD",
                        status="FAILED",
                        successful=False,
                        error_code=f"IME_{type(exc).__name__.upper()}",
                        details={"configured_interval_seconds": ime_interval},
                    )
                    print(
                        json.dumps(
                            {
                                "event": "external_live_failed",
                                "source": "IME_REALTIME_BOARD",
                                "error": f"{type(exc).__name__}: {exc}"[:500],
                            },
                            ensure_ascii=False,
                        ),
                        flush=True,
                    )
            elapsed = (datetime.now(timezone.utc) - cycle_started).total_seconds()
            await asyncio.sleep(max(1.0, wallex_interval - elapsed))
    finally:
        connection.close()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--path", required=True)
    parser.add_argument("--model", type=Path, default=DEFAULT_MODEL)
    parser.add_argument(
        "--shadow-model",
        type=Path,
        default=DEFAULT_SHADOW_MODEL,
        help="Optional parallel shadow model; never overrides live output.",
    )
    parser.add_argument(
        "--shadow-state",
        type=Path,
        default=DEFAULT_SHADOW_STATE,
        help="Isolated JSON state for the parallel shadow estimate.",
    )
    parser.add_argument(
        "--research-shadow-model",
        type=Path,
        default=DEFAULT_RESEARCH_SHADOW_MODEL,
        help="Second shadow: morning-reopen research candidate; never overrides live.",
    )
    parser.add_argument(
        "--research-shadow-state",
        type=Path,
        default=DEFAULT_RESEARCH_SHADOW_STATE,
        help="Isolated JSON state for the morning-reopen research shadow.",
    )
    parser.add_argument(
        "--ml-shadow-model",
        type=Path,
        default=DEFAULT_ML_SHADOW_MODEL,
        help="Sklearn residual ML artifact (.joblib); never overrides live.",
    )
    parser.add_argument(
        "--ml-shadow-state",
        type=Path,
        default=DEFAULT_ML_SHADOW_STATE_PATH,
        help="Isolated JSON state for the ML residual shadow.",
    )
    parser.add_argument("--market-db", type=Path, default=DEFAULT_MARKET_DB)
    parser.add_argument(
        "--regime-market-db",
        type=Path,
        default=DEFAULT_REGIME_MARKET_DB,
        help="Canonical Market Store used by the private-melted-led regime classifier.",
    )
    parser.add_argument(
        "--conversation-db", type=Path, default=DEFAULT_CONVERSATION_DB
    )
    parser.add_argument(
        "--calibration-db", type=Path, default=DEFAULT_CALIBRATION_DB,
        help="Mutable prediction ledger kept outside the promoted conversation input.",
    )
    parser.add_argument(
        "--parser-feedback-db",
        type=Path,
        default=DEFAULT_REVIEW_DECISIONS_DB,
        help="Privacy-safe operator corrections used by the coin-group parser.",
    )
    parser.add_argument(
        "--parser-calibration-corpus-db",
        type=Path,
        default=DEFAULT_PARSER_CALIBRATION_CORPUS_DB,
        help="Append-only privacy-safe history of parser review revisions.",
    )
    parser.add_argument(
        "--coin-group-staging-db",
        type=Path,
        default=None,
        help=(
            "Optional external three-day private staging database used only "
            "to render authenticated parser review text."
        ),
    )
    parser.add_argument("--state", type=Path, default=DEFAULT_STATE)
    parser.add_argument(
        "--group-live-control",
        type=Path,
        default=DEFAULT_GROUP_LIVE_CONTROL,
        help="Persistent operator switch for new live coin-group events",
    )
    parser.add_argument(
        "--manual-entry-token-file", type=Path, default=DEFAULT_WRITE_TOKEN_FILE
    )
    parser.add_argument("--disable-manual-entry", action="store_true")
    parser.add_argument("--backfill-minutes", type=int, default=5)
    parser.add_argument("--no-telegram", action="store_true")
    parser.add_argument("--no-external", action="store_true")
    parser.add_argument("--wallex-interval", type=int, default=10)
    parser.add_argument("--ime-interval", type=int, default=60)
    parser.add_argument("--ime-timeout", type=float, default=8.0)
    parser.add_argument("--channel", action="append")
    return parser


async def async_main(
    args: argparse.Namespace,
    state: StateStore,
    model: dict[str, Any],
    group_live_control: GroupLiveInputControl,
    health_config: InputHealthConfig,
) -> None:
    tasks = [
        asyncio.create_task(
            estimation_loop(
                model,
                args.market_db,
                args.conversation_db,
                args.calibration_db,
                args.state,
                state,
                group_live_control,
                regime_market_db=args.regime_market_db,
                health_config=health_config,
                shadow_model_path=args.shadow_model,
                shadow_state_path=args.shadow_state,
                research_shadow_model_path=args.research_shadow_model,
                research_shadow_state_path=args.research_shadow_state,
                ml_shadow_model_path=args.ml_shadow_model,
                ml_shadow_state_path=args.ml_shadow_state,
            ),
            name="estimator",
        )
    ]
    if not args.no_telegram:
        tasks.append(
            asyncio.create_task(
                live_collection_loop(
                    args.market_db,
                    args.backfill_minutes,
                    tuple(args.channel or DEFAULT_CHANNELS),
                    health_state_path=health_config.public_telegram_state,
                ),
                name="telegram",
            )
        )
    if not args.no_external:
        tasks.append(
            asyncio.create_task(
                external_collection_loop(
                    args.market_db,
                    wallex_interval=args.wallex_interval,
                    ime_interval=args.ime_interval,
                    ime_timeout=args.ime_timeout,
                    health_state_path=health_config.external_market_state,
                ),
                name="external-markets",
            )
        )
    await asyncio.gather(*tasks)


def main() -> int:
    args = build_parser().parse_args()
    ensure_manual_entry_schema(args.conversation_db)
    prepare_calibration_store(args.calibration_db, args.conversation_db)
    ensure_coin_group_feedback_store(args.parser_feedback_db)
    model = load_model(args.model)
    state = StateStore()
    group_live_control = GroupLiveInputControl(args.group_live_control)
    health_config = input_health_config(args.market_db, args.conversation_db)
    route = "/" + args.path.strip("/")
    write_token = (
        None
        if args.disable_manual_entry
        else read_or_create_write_token(args.manual_entry_token_file)
    )

    def refresh_from_web() -> None:
        refresh_estimate(
            model,
            args.market_db,
            args.conversation_db,
            args.state,
            state,
            calibration_db=args.calibration_db,
            regime_market_db=args.regime_market_db,
            group_live_control=group_live_control,
            shadow_model_path=args.shadow_model,
            shadow_state_path=args.shadow_state,
            research_shadow_model_path=args.research_shadow_model,
            research_shadow_state_path=args.research_shadow_state,
            ml_shadow_model_path=args.ml_shadow_model,
            ml_shadow_state_path=args.ml_shadow_state,
            health_config=health_config,
        )

    server = start_web_server(
        args.host,
        args.port,
        route,
        state,
        market_db=args.market_db,
        conversation_db=args.conversation_db,
        calibration_db=args.calibration_db,
        feedback_db=args.parser_feedback_db,
        calibration_corpus_db=args.parser_calibration_corpus_db,
        coin_group_staging_db=args.coin_group_staging_db,
        write_token=write_token,
        refresh_estimate=refresh_from_web,
        group_live_control=group_live_control,
    )
    print(
        json.dumps(
            {
                "event": "web_ready",
                "listen": f"{args.host}:{args.port}",
                "path": route,
                "data_path": route + "/data.json",
                "manual_entry_path": route + "/manual-entry",
                "manual_entry_enabled": write_token is not None,
                "manual_entry_token_file": (
                    str(args.manual_entry_token_file) if write_token is not None else None
                ),
                "group_live_control_file": str(args.group_live_control),
            },
            ensure_ascii=False,
        ),
        flush=True,
    )
    try:
        asyncio.run(async_main(args, state, model, group_live_control, health_config))
    except KeyboardInterrupt:
        return 130
    finally:
        server.shutdown()
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
