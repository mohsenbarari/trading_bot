from __future__ import annotations

import hashlib
import json
import math
import sqlite3
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import numpy as np
import pytest

from core.market_intelligence.v33_brain import contracts, db_store, live_feeds

REPO_ROOT = Path(__file__).resolve().parents[1]
UTC = timezone.utc
TEHRAN = timezone(timedelta(hours=3, minutes=30))

MINUTE_BARS_DDL = """
CREATE TABLE minute_bars (
    series_code TEXT NOT NULL,
    bar_epoch INTEGER NOT NULL,
    open REAL NOT NULL,
    high REAL NOT NULL,
    low REAL NOT NULL,
    close REAL NOT NULL,
    tick_count INTEGER NOT NULL,
    trade_count INTEGER NOT NULL DEFAULT 0,
    buy_count INTEGER NOT NULL DEFAULT 0,
    sell_count INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (series_code, bar_epoch)
)
"""

MARKET_OBSERVATIONS_DDL = """
CREATE TABLE market_observations (
    id INTEGER PRIMARY KEY,
    event_key BLOB NOT NULL UNIQUE CHECK(length(event_key) BETWEEN 16 AND 64),
    source_code TEXT NOT NULL,
    source_family TEXT NOT NULL,
    event_time_utc TEXT NOT NULL,
    available_at_utc TEXT NOT NULL,
    tehran_datetime TEXT NOT NULL,
    tehran_date TEXT NOT NULL,
    tehran_minute TEXT NOT NULL,
    tehran_weekday INTEGER NOT NULL CHECK(tehran_weekday BETWEEN 0 AND 6),
    instrument TEXT NOT NULL,
    market_label TEXT NOT NULL,
    settlement_term TEXT NOT NULL,
    trade_form TEXT NOT NULL,
    event_type TEXT NOT NULL,
    side TEXT NOT NULL,
    price_value TEXT NOT NULL,
    price_num REAL NOT NULL CHECK(price_num > 0),
    price_unit TEXT NOT NULL,
    currency TEXT NOT NULL,
    quantity_value TEXT,
    quantity_num REAL,
    quantity_unit TEXT,
    parse_confidence REAL NOT NULL
        CHECK(parse_confidence >= 0 AND parse_confidence <= 1),
    parser_version TEXT NOT NULL,
    quality_state TEXT NOT NULL,
    quality_policy_version TEXT NOT NULL,
    is_conditional INTEGER NOT NULL CHECK(is_conditional IN (0, 1)),
    attributes_json TEXT NOT NULL,
    inserted_at_utc TEXT NOT NULL,
    CHECK(
        (quantity_value IS NULL AND quantity_num IS NULL AND quantity_unit IS NULL)
        OR (quantity_value IS NOT NULL AND quantity_num > 0 AND quantity_unit IS NOT NULL)
    )
)
"""


def _sha256(path: Path) -> str:
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def _iso(epoch: int) -> str:
    return datetime.fromtimestamp(int(epoch), tz=UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _tehran_date(epoch: int) -> str:
    return datetime.fromtimestamp(int(epoch), tz=TEHRAN).strftime("%Y-%m-%d")


def _epoch(y: int, mo: int, d: int, h: int, mi: int = 0) -> int:
    return int(datetime(y, mo, d, h, mi, tzinfo=UTC).timestamp())


def _create_schema(path: Path, statements: list[str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path))
    try:
        for sql in statements:
            conn.execute(sql)
        conn.commit()
    finally:
        conn.close()


def _insert_observation(
    conn: sqlite3.Connection,
    *,
    source_code: str,
    event_epoch: int,
    available_epoch: int,
    instrument: str,
    market_label: str,
    settlement_term: str,
    trade_form: str,
    event_type: str,
    side: str,
    price: float,
    price_unit: str,
    currency: str = "TOMAN",
    quantity: float | None = None,
    quality_state: str = "ELIGIBLE",
    is_conditional: int = 0,
    attributes: dict | None = None,
    source_family: str = "TEST",
) -> None:
    seq = conn.execute("SELECT COALESCE(MAX(id), 0) + 1 FROM market_observations").fetchone()[0]
    event_key = hashlib.sha256(f"event-{seq}-{source_code}".encode()).digest()
    attrs = attributes if attributes is not None else {"delivery_sequence": seq}
    q_value = str(quantity) if quantity is not None else None
    q_unit = "MESGHAL" if quantity is not None else None
    conn.execute(
        """
        INSERT INTO market_observations (
            event_key, source_code, source_family, event_time_utc,
            available_at_utc, tehran_datetime, tehran_date, tehran_minute,
            tehran_weekday, instrument, market_label, settlement_term,
            trade_form, event_type, side, price_value, price_num, price_unit,
            currency, quantity_value, quantity_num, quantity_unit,
            parse_confidence, parser_version, quality_state,
            quality_policy_version, is_conditional, attributes_json,
            inserted_at_utc
        ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
        """,
        (
            event_key,
            source_code,
            source_family,
            _iso(event_epoch),
            _iso(available_epoch),
            datetime.fromtimestamp(event_epoch, tz=TEHRAN).isoformat(),
            _tehran_date(event_epoch),
            datetime.fromtimestamp(event_epoch, tz=TEHRAN).strftime("%Y-%m-%dT%H:%M"),
            0,
            instrument,
            market_label,
            settlement_term,
            trade_form,
            event_type,
            side,
            str(price),
            float(price),
            price_unit,
            currency,
            q_value,
            float(quantity) if quantity is not None else None,
            q_unit,
            0.95,
            "test-parser",
            quality_state,
            "test-policy",
            int(is_conditional),
            json.dumps(attrs, separators=(",", ":")),
            _iso(available_epoch),
        ),
    )
NEWS_DDL = [
    """
    CREATE TABLE news_raw_items (
        raw_id INTEGER PRIMARY KEY AUTOINCREMENT,
        source_id TEXT NOT NULL,
        external_id TEXT NOT NULL,
        domain TEXT NOT NULL,
        source_type TEXT NOT NULL,
        tier INTEGER NOT NULL,
        reliability REAL NOT NULL,
        language TEXT NOT NULL,
        url TEXT NOT NULL,
        title TEXT NOT NULL,
        body TEXT NOT NULL,
        published_epoch INTEGER NOT NULL,
        fetched_epoch INTEGER NOT NULL,
        relevance_score REAL NOT NULL,
        is_bazaar_policy INTEGER NOT NULL DEFAULT 0,
        filter_status TEXT NOT NULL,
        filter_reason TEXT NOT NULL,
        cluster_id INTEGER,
        raw_meta_json TEXT NOT NULL,
        UNIQUE(source_id, external_id)
    )
    """,
    """
    CREATE TABLE news_clusters (
        cluster_id INTEGER PRIMARY KEY AUTOINCREMENT,
        domain TEXT NOT NULL,
        canonical_title TEXT NOT NULL,
        canonical_body TEXT NOT NULL,
        tokens_json TEXT NOT NULL,
        first_seen_epoch INTEGER NOT NULL,
        last_seen_epoch INTEGER NOT NULL,
        published_epoch INTEGER NOT NULL,
        mention_count INTEGER NOT NULL DEFAULT 1,
        source_ids_json TEXT NOT NULL,
        max_reliability REAL NOT NULL,
        max_relevance REAL NOT NULL,
        is_bazaar_policy INTEGER NOT NULL DEFAULT 0,
        needs_analysis INTEGER NOT NULL DEFAULT 1,
        analyzed_epoch INTEGER,
        telegram_sent_epoch INTEGER,
        telegram_message_id TEXT,
        story_key TEXT,
        novelty TEXT,
        canonical_cluster_id INTEGER,
        market_confirm_status TEXT,
        market_confirm_bps REAL
    )
    """,
    """
    CREATE TABLE news_analyses (
        analysis_id INTEGER PRIMARY KEY AUTOINCREMENT,
        cluster_id INTEGER NOT NULL UNIQUE,
        analyzed_epoch INTEGER NOT NULL,
        model_id TEXT NOT NULL,
        relevance TEXT NOT NULL,
        category TEXT NOT NULL,
        horizon TEXT NOT NULL,
        xau_direction TEXT NOT NULL,
        iran_fx_direction TEXT NOT NULL,
        abshodeh_direction TEXT NOT NULL,
        impact_magnitude REAL NOT NULL,
        volatility_risk REAL NOT NULL,
        confidence REAL NOT NULL,
        bazaar_status_note_fa TEXT NOT NULL,
        summary_fa TEXT NOT NULL,
        raw_response_json TEXT NOT NULL,
        prob_up REAL,
        prob_down REAL,
        prob_range REAL,
        headline_fa TEXT,
        news_detail_fa TEXT,
        why_important_fa TEXT,
        gemini_analysis_fa TEXT,
        telegram_worthy INTEGER DEFAULT 0,
        event_theme TEXT,
        escalation_level TEXT,
        market_surprise_score REAL,
        effective_impact REAL,
        action_ladder TEXT,
        xau_effective_score REAL,
        herat_effective_score REAL,
        event_status TEXT
    )
    """,
]

MACRO_DDL = [
    """
    CREATE TABLE macro_calendar_events (
        event_id TEXT PRIMARY KEY,
        country TEXT NOT NULL DEFAULT '',
        raw_country TEXT NOT NULL DEFAULT '',
        source TEXT NOT NULL DEFAULT '',
        timezone TEXT NOT NULL DEFAULT '',
        is_exact_time INTEGER NOT NULL DEFAULT 0,
        event_epoch INTEGER NOT NULL DEFAULT 0,
        event_time_utc TEXT NOT NULL DEFAULT '',
        tehran_dt_fa TEXT NOT NULL DEFAULT '',
        schedule_revision_history_json TEXT NOT NULL DEFAULT '[]',
        title_en TEXT NOT NULL DEFAULT '',
        title_fa TEXT NOT NULL DEFAULT '',
        archetype TEXT NOT NULL DEFAULT '',
        event_category TEXT NOT NULL DEFAULT '',
        importance TEXT NOT NULL DEFAULT '',
        previous REAL,
        forecast REAL,
        forecast_updated_epoch INTEGER NOT NULL DEFAULT 0,
        initial_actual REAL,
        initial_actual_epoch INTEGER,
        revised_actual REAL,
        revised_actual_epoch INTEGER,
        unit TEXT NOT NULL DEFAULT '',
        surprise_abs REAL,
        surprise_z REAL,
        initial_surprise_z REAL,
        companion_indicators_json TEXT NOT NULL DEFAULT '[]',
        channel_map_json TEXT NOT NULL DEFAULT '[]',
        pre_event_scenarios_json TEXT NOT NULL DEFAULT '{}',
        updated_epoch INTEGER NOT NULL DEFAULT 0
    )
    """,
    """
    CREATE TABLE us_equity_watch_snapshots (
        snapshot_id INTEGER PRIMARY KEY AUTOINCREMENT,
        ts_epoch INTEGER NOT NULL,
        equity_regime_tag TEXT NOT NULL DEFAULT '',
        spx_chg_pct REAL,
        ndx_chg_pct REAL,
        vix_price REAL,
        us10y_price REAL,
        dxy_price REAL,
        xau_chg_pct REAL,
        payload_json TEXT NOT NULL DEFAULT '{}'
    )
    """,
    """
    CREATE TABLE macro_calendar_meta (
        key TEXT PRIMARY KEY,
        value TEXT NOT NULL DEFAULT ''
    )
    """,
]

# ---------------------------------------------------------------------------
# Shared row builders
# ---------------------------------------------------------------------------
def _herat_grid_row(origin: int, spot: float = 100.0) -> dict:
    return {
        "origin_epoch": origin,
        "tehran_dt": datetime.fromtimestamp(origin, tz=TEHRAN).strftime("%Y-%m-%d %H:%M:%S"),
        "tehran_date": _tehran_date(origin),
        "tehran_hour": datetime.fromtimestamp(origin, tz=TEHRAN).hour,
        "jalali_weekday": 0,
        "session_phase": "S1_MORNING_3TAB",
        "spot_price_toman": spot,
        "last_bar_epoch": origin,
        "split_tag": "MAIN",
        "wf_fold": 1,
    }


def _xau_grid_row(origin: int, spot: float = 4000.0) -> dict:
    dt_utc = datetime.fromtimestamp(origin, tz=UTC)
    return {
        "origin_epoch": origin,
        "utc_dt": dt_utc.strftime("%Y-%m-%d %H:%M:%S"),
        "utc_date": dt_utc.strftime("%Y-%m-%d"),
        "utc_hour": dt_utc.hour,
        "utc_minute": dt_utc.minute,
        "utc_weekday": dt_utc.weekday(),
        "session_phase": "S2_LONDON_AM_07_12UTC",
        "clock_regime": "STANDARD_SESSION",
        "spot_price_usd": spot,
        "last_bar_epoch": origin,
        "bar_lag_sec": 0,
        "paxg_usd": None,
        "paxg_basis_bps": None,
        "dxy_level": None,
        "us10y_level": None,
        "vix_level": None,
        "spx_level": None,
        "silver_usd": None,
        "gold_silver_ratio": None,
        "comex_gc_usd": None,
        "comex_basis_bps": None,
        "split_tag": "MAIN",
        "wf_fold": 1,
    }


def _abshodeh_grid_row(
    origin: int,
    *,
    price: float = 100_000_000.0,
    herat: float = 292_000.0,
    xau: float = 4000.0,
) -> dict:
    parity = xau * herat * contracts.PARITY_FACTOR
    bubble = price - parity
    bubble_bps = 10000.0 * math.log(price / parity)
    dt_teh = datetime.fromtimestamp(origin, tz=TEHRAN)
    return {
        "origin_epoch": origin,
        "tehran_dt": dt_teh.strftime("%Y-%m-%d %H:%M:%S"),
        "tehran_date": dt_teh.strftime("%Y-%m-%d"),
        "tehran_hour": dt_teh.hour,
        "tehran_minute": dt_teh.minute,
        "jalali_weekday": 0,
        "session_phase": "S2_FULL_6TAB_1130_1530",
        "weekend_regime": "WEEKDAY_ALL_OPEN",
        "spot_price_toman": price,
        "last_bar_epoch": origin,
        "herat_toman": herat,
        "xau_usd": xau,
        "usdt_toman": 301_447.5,
        "parity_toman": parity,
        "bubble_toman": bubble,
        "bubble_level_bps": bubble_bps,
        "herat_lag_sec": 0,
        "xau_lag_sec": 0,
        "usdt_lag_sec": 0,
        "xau_is_weekend_closed": 0,
        "parity_valid": 1,
        "split_tag": "MAIN",
        "wf_fold": 1,
    }


def _master_grid_row(origin: int) -> dict:
    base = _abshodeh_grid_row(origin)
    return {
        "origin_epoch": origin,
        "tehran_dt": base["tehran_dt"],
        "tehran_date": base["tehran_date"],
        "tehran_hour": base["tehran_hour"],
        "tehran_minute": base["tehran_minute"],
        "jalali_weekday": base["jalali_weekday"],
        "session_phase": base["session_phase"],
        "weekend_regime": base["weekend_regime"],
        "xau_is_weekend_closed": base["xau_is_weekend_closed"],
        "spot_abshodeh_toman": base["spot_price_toman"],
        "spot_herat_toman": base["herat_toman"],
        "spot_xau_usd": base["xau_usd"],
        "parity_toman": base["parity_toman"],
        "bubble_toman": base["bubble_toman"],
        "bubble_level_bps": base["bubble_level_bps"],
        "parity_valid": base["parity_valid"],
        "split_tag": base["split_tag"],
        "wf_fold": base["wf_fold"],
    }

def _herat_signal_row(
    origin: int,
    horizon: int,
    model_name: str,
    *,
    expires_epoch: int,
    direction: str = "UP",
    pred_return_bps: float = 5.0,
) -> dict:
    return {
        "origin_epoch": origin,
        "split_tag": "MAIN",
        "spot_price_toman": 100.0,
        "horizon_min": horizon,
        "ttl_sec": expires_epoch - origin,
        "expires_epoch": expires_epoch,
        "model_name": model_name,
        "direction": direction,
        "pred_return_bps": pred_return_bps,
        "pred_delta_toman": 0.5,
        "q10_bps": None,
        "q50_bps": None,
        "q90_bps": None,
        "sigma_bps": None,
        "confidence": 0.5,
        "regime_tag": None,
        "payload_json": None,
    }


def _xau_signal_row(origin: int, horizon: int, model_name: str) -> dict:
    return {
        "origin_epoch": origin,
        "split_tag": "MAIN",
        "spot_price_usd": 4000.0,
        "horizon_min": horizon,
        "ttl_sec": 900,
        "expires_epoch": origin + 900,
        "model_name": model_name,
        "direction": "UP",
        "pred_return_bps": 5.0,
        "pred_delta_usd": 2.0,
        "q10_bps": None,
        "q50_bps": None,
        "q90_bps": None,
        "sigma_bps": None,
        "confidence": 0.5,
        "regime_tag": None,
        "payload_json": None,
    }


# ---------------------------------------------------------------------------
# 1. Pure-stdlib import contract
# ---------------------------------------------------------------------------
def test_contracts_and_db_store_are_pure_stdlib():
    script = (
        "import sys\n"
        f"sys.path.insert(0, {str(REPO_ROOT)!r})\n"
        "import core.market_intelligence.v33_brain as pkg\n"
        "import core.market_intelligence.v33_brain.contracts as c\n"
        "import core.market_intelligence.v33_brain.db_store as d\n"
        "for mod in ('numpy', 'torch', 'lightgbm'):\n"
        "    assert mod not in sys.modules, mod + ' was imported'\n"
        "for legacy in ('pod_orchestrator', 'pod_v32', 'bubble_lab', 'ta_lab', "
        "'melted_relationships'):\n"
        "    assert not any(legacy in name for name in sys.modules), legacy\n"
        "assert c.DESK_KEYS == ('HERAT', 'XAU', 'ABSHODEH')\n"
        "assert c.TTL_BY_HORIZON_SEC == {30: 900, 60: 1800, 120: 2700, 240: 3600}\n"
        "assert c.FLAT_DEADBAND_BPS == 15.0\n"
        "assert c.V33_LLM_MODEL_ID == 'openai/gpt-6-luna'\n"
        "assert c.V33_FORBIDDEN_LLM_SUBSTRINGS == ('deepseek',)\n"
        "assert c.DEFAULT_HERAT_DESK_DB.name == 'herat_v33_desk.sqlite3'\n"
        "assert c.DEFAULT_XAU_DESK_DB.name == 'xau_v33_desk.sqlite3'\n"
        "assert c.DEFAULT_ABSHODEH_DESK_DB.name == 'abshodeh_v33_desk.sqlite3'\n"
        "assert c.DEFAULT_MASTER_BRAIN_DB.name == 'master_v33_brain.sqlite3'\n"
        "assert c.DEFAULT_V33_LATEST_JSON.name == 'v33_master_latest.json'\n"
        "assert c.DEFAULT_MARKET_STORE_DB.as_posix().endswith('market-store.sqlite')\n"
        "assert pkg.DESK_KEYS == c.DESK_KEYS\n"
    )
    proc = subprocess.run(
        [sys.executable, "-B", "-c", script],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr

# ---------------------------------------------------------------------------
# 2. Schema creation + idempotent upserts across all four DBs
# ---------------------------------------------------------------------------
def test_schema_creation_and_desk_upserts(tmp_path):
    paths = db_store.init_all_v33_dbs(tmp_path)
    assert set(paths) == {"HERAT", "XAU", "ABSHODEH", "MASTER"}
    assert paths["HERAT"].name == "herat_v33_desk.sqlite3"
    assert paths["XAU"].name == "xau_v33_desk.sqlite3"
    assert paths["ABSHODEH"].name == "abshodeh_v33_desk.sqlite3"
    assert paths["MASTER"].name == "master_v33_brain.sqlite3"

    expected_tables = {
        "HERAT": {
            "decision_grid", "settled_outcomes", "pod3_live_scrape_log",
            "pod3_official_fx_snapshots", "pod1_tech_signals",
            "pod2_pattern_signals", "pod3_news_signals", "pod4_time_signals",
            "desk_brain_signals",
        },
        "XAU": {
            "decision_grid", "settled_outcomes", "pod3_live_scrape_log",
            "pod3_global_macro_snapshots", "pod1_tech_signals",
            "pod2_pattern_signals", "pod3_news_signals", "pod4_time_signals",
            "desk_brain_signals",
        },
        "ABSHODEH": {
            "decision_grid", "settled_outcomes", "pod3_live_scrape_log",
            "pod3_official_fx_snapshots", "pod1_tech_signals",
            "pod2_pattern_signals", "pod3_news_signals", "pod4_time_signals",
            "desk_brain_signals",
        },
        "MASTER": {
            "master_decision_grid", "master_settled_outcomes",
            "desk_relay_signals", "master_brain_signals",
            "master_directional_signals", "v33_runtime_meta",
        },
    }
    expected_indexes = {
        "HERAT": {
            "idx_decision_grid_tehran_date", "idx_decision_grid_split_fold",
            "idx_settled_outcomes_valid",
            "idx_pod1_tech_signals_model_horizon_origin",
            "idx_pod3_official_fx_snapshots_scraped",
        },
        "XAU": {
            "idx_decision_grid_utc_date", "idx_decision_grid_session",
            "idx_pod3_global_macro_snapshots_scraped",
            "idx_pod4_time_signals_origin",
        },
        "ABSHODEH": {
            "idx_decision_grid_session", "idx_settled_outcomes_valid",
            "idx_desk_brain_signals_model_horizon_origin",
        },
        "MASTER": {
            "idx_master_decision_grid_date",
            "idx_master_settled_outcomes_valid",
            "idx_desk_relay_signals_split",
            "idx_master_brain_signals_model_horizon_origin",
            "idx_master_directional_signals_origin",
        },
    }
    for key, path in paths.items():
        conn = db_store.open_ro(path)
        try:
            tables = set(db_store._list_tables(conn))
            assert expected_tables[key] <= tables
            indexes = {
                r[0]
                for r in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='index' "
                    "AND name NOT LIKE 'sqlite_%'"
                ).fetchall()
            }
            assert expected_indexes[key] <= indexes
            assert str(conn.execute("PRAGMA integrity_check").fetchone()[0]).lower() == "ok"
            assert str(conn.execute("PRAGMA journal_mode").fetchone()[0]).lower() == "wal"
        finally:
            conn.close()

    paths_again = db_store.init_all_v33_dbs(tmp_path)
    assert paths_again == paths

    origin = _epoch(2026, 12, 7, 10, 0)

    # --- HERAT grid + signal upserts -------------------------------------
    conn = db_store.open_rw(paths["HERAT"])
    try:
        hrow = _herat_grid_row(origin, 100.0)
        assert db_store.upsert_desk_grid_row(conn, "HERAT", hrow) == 1
        db_store.upsert_desk_grid_row(conn, "HERAT", dict(hrow, spot_price_toman=101.25))
        rows = conn.execute("SELECT * FROM decision_grid").fetchall()
        assert len(rows) == 1
        assert rows[0]["spot_price_toman"] == pytest.approx(101.25)

        sig = _herat_signal_row(origin, 30, "m_herat", expires_epoch=origin + 900)
        assert db_store.upsert_desk_signal(conn, "HERAT", "pod1_tech_signals", [sig]) == 1
        sig2 = dict(sig, direction="DOWN", pred_return_bps=-12.5, confidence=0.75)
        db_store.upsert_desk_signal(conn, "HERAT", "pod1_tech_signals", [sig2])
        assert conn.execute("SELECT COUNT(*) FROM pod1_tech_signals").fetchone()[0] == 1
        srow = conn.execute("SELECT * FROM pod1_tech_signals").fetchone()
        assert srow["direction"] == "DOWN"
        assert srow["pred_return_bps"] == pytest.approx(-12.5)
        assert srow["confidence"] == pytest.approx(0.75)

        with pytest.raises(ValueError):
            db_store.upsert_desk_signal(conn, "HERAT", "not_a_table", [sig])
        with pytest.raises(ValueError):
            db_store.upsert_desk_signal(
                conn, "HERAT", "pod1_tech_signals", [dict(sig, confidence=float("nan"))]
            )
        with pytest.raises(ValueError):
            db_store.upsert_desk_grid_row(conn, "BOGUS", hrow)
    finally:
        conn.close()

    # --- XAU grid + signal upserts ---------------------------------------
    conn = db_store.open_rw(paths["XAU"])
    try:
        xrow = _xau_grid_row(origin, 4000.0)
        db_store.upsert_desk_grid_row(conn, "XAU", xrow)
        db_store.upsert_desk_grid_row(conn, "XAU", dict(xrow, spot_price_usd=4002.5))
        xrows = conn.execute("SELECT * FROM decision_grid").fetchall()
        assert len(xrows) == 1
        assert xrows[0]["spot_price_usd"] == pytest.approx(4002.5)
        xsig = _xau_signal_row(origin, 30, "m_xau")
        db_store.upsert_desk_signal(conn, "XAU", "pod2_pattern_signals", [xsig])
        db_store.upsert_desk_signal(
            conn, "XAU", "pod2_pattern_signals", [dict(xsig, pred_delta_usd=3.5)]
        )
        assert conn.execute("SELECT COUNT(*) FROM pod2_pattern_signals").fetchone()[0] == 1
        assert conn.execute(
            "SELECT pred_delta_usd FROM pod2_pattern_signals"
        ).fetchone()[0] == pytest.approx(3.5)
    finally:
        conn.close()

    # --- ABSHODEH grid + signal upserts ----------------------------------
    conn = db_store.open_rw(paths["ABSHODEH"])
    try:
        arow = _abshodeh_grid_row(origin)
        db_store.upsert_desk_grid_row(conn, "ABSHODEH", arow)
        db_store.upsert_desk_grid_row(
            conn, "ABSHODEH", dict(arow, spot_price_toman=100_500_000.0)
        )
        arows = conn.execute("SELECT * FROM decision_grid").fetchall()
        assert len(arows) == 1
        assert arows[0]["spot_price_toman"] == pytest.approx(100_500_000.0)
        asig = _herat_signal_row(origin, 60, "m_abs", expires_epoch=origin + 1800)
        db_store.upsert_desk_signal(conn, "ABSHODEH", "pod4_time_signals", [asig])
        db_store.upsert_desk_signal(
            conn, "ABSHODEH", "pod4_time_signals", [dict(asig, direction="DOWN")]
        )
        assert conn.execute("SELECT COUNT(*) FROM pod4_time_signals").fetchone()[0] == 1
        assert conn.execute(
            "SELECT direction FROM pod4_time_signals"
        ).fetchone()[0] == "DOWN"
    finally:
        conn.close()

def test_master_grid_and_relay_upserts(tmp_path):
    paths = db_store.init_all_v33_dbs(tmp_path)
    origin = _epoch(2026, 12, 7, 10, 0)
    conn = db_store.open_rw(paths["MASTER"])
    try:
        mrow = _master_grid_row(origin)
        assert db_store.upsert_master_grid_row(conn, mrow) == 1
        db_store.upsert_master_grid_row(conn, mrow)
        assert conn.execute("SELECT COUNT(*) FROM master_decision_grid").fetchone()[0] == 1

        relay = {
            "master_origin_epoch": origin,
            "split_tag": "MAIN",
            "horizon_min": 30,
            "desk_key": "HERAT",
            "tier": "DESK_HEAD_LIVE",
            "desk_model_name": "herat_head",
            "desk_origin_epoch": origin,
            "desk_expires_epoch": origin + 900,
            "ttl_sec": 900,
            "age_sec": 0,
            "remaining_frac": 1.0,
            "is_fresh": 1,
            "is_weekend_closed": 0,
            "pred_simple_bps": 5.0,
            "pred_log_bps": 5.0,
            "q10_log_bps": None,
            "q50_log_bps": None,
            "q90_log_bps": None,
            "sigma_bps": None,
            "confidence": 0.5,
            "direction": "UP",
            "news_active": 0,
            "macro_active": 0,
            "payload_json": None,
        }
        assert db_store.upsert_desk_relay(conn, [relay]) == 1
        db_store.upsert_desk_relay(conn, [dict(relay, confidence=0.8)])
        assert conn.execute("SELECT COUNT(*) FROM desk_relay_signals").fetchone()[0] == 1
        assert conn.execute(
            "SELECT confidence FROM desk_relay_signals"
        ).fetchone()[0] == pytest.approx(0.8)
        with pytest.raises(ValueError):
            db_store.upsert_desk_relay(conn, [dict(relay, desk_key="BAD")])
        with pytest.raises(ValueError):
            db_store.upsert_desk_relay(conn, [dict(relay, tier="BAD")])
    finally:
        conn.close()


def test_master_signals_and_runtime_meta_upserts(tmp_path):
    paths = db_store.init_all_v33_dbs(tmp_path)
    origin = _epoch(2026, 12, 7, 10, 0)
    conn = db_store.open_rw(paths["MASTER"])
    try:
        master_sig = {
            "origin_epoch": origin,
            "split_tag": "MAIN",
            "spot_abshodeh_toman": 100_000_000.0,
            "horizon_min": 30,
            "ttl_sec": 900,
            "expires_epoch": origin + 900,
            "model_name": "master_m",
            "direction": "UP",
            "pred_return_log_bps": 5.0,
            "pred_price_toman": 100_050_000.0,
            "pred_delta_toman": 50_000.0,
            "q10_log_bps": None,
            "q50_log_bps": None,
            "q90_log_bps": None,
            "p10_toman": None,
            "p50_toman": None,
            "p90_toman": None,
            "sigma_bps": None,
            "prob_up": 0.4,
            "prob_range": 0.3,
            "prob_down": 0.3,
            "confidence": 0.6,
            "weekend_regime": "WEEKDAY_ALL_OPEN",
            "xau_is_weekend_closed": 0,
            "herat_contrib_bps": None,
            "xau_contrib_bps": None,
            "bubble_contrib_bps": None,
            "reconcile_contrib_bps": None,
            "payload_json": None,
        }
        assert db_store.upsert_master_signal(conn, [master_sig]) == 1
        db_store.upsert_master_signal(conn, [dict(master_sig, direction="DOWN")])
        assert conn.execute("SELECT COUNT(*) FROM master_brain_signals").fetchone()[0] == 1
        assert conn.execute(
            "SELECT direction FROM master_brain_signals"
        ).fetchone()[0] == "DOWN"

        directional = {
            "origin_epoch": origin,
            "split_tag": "MAIN",
            "spot_abshodeh_toman": 100_000_000.0,
            "horizon_min": 30,
            "ttl_sec": 900,
            "expires_epoch": origin + 900,
            "model_name": "directional_m",
            "direction": "UP",
            "pred_return_log_bps": 3.5,
            "pred_price_toman": 100_035_000.0,
            "pred_delta_toman": 35_000.0,
            "prob_up": 0.55,
            "prob_range": 0.25,
            "prob_down": 0.20,
            "q10_log_bps": -20.0,
            "q50_log_bps": 3.5,
            "q90_log_bps": 27.0,
            "sigma_bps": 18.0,
            "confidence": 0.65,
            "weekend_regime": "WEEKDAY_ALL_OPEN",
            "xau_is_weekend_closed": 0,
            "payload_json": None,
        }
        assert db_store.upsert_master_directional_signal(conn, [directional]) == 1
        db_store.upsert_master_directional_signal(
            conn, [dict(directional, prob_up=0.6)]
        )
        assert conn.execute(
            "SELECT COUNT(*) FROM master_directional_signals"
        ).fetchone()[0] == 1
        assert conn.execute(
            "SELECT prob_up FROM master_directional_signals"
        ).fetchone()[0] == pytest.approx(0.6)

        conn.execute(
            "INSERT OR REPLACE INTO v33_runtime_meta (key, value, updated_epoch) "
            "VALUES ('schema', 'v1', 123)"
        )
        conn.commit()
        meta = conn.execute(
            "SELECT key, value, updated_epoch FROM v33_runtime_meta"
        ).fetchall()
        assert len(meta) == 1 and meta[0]["value"] == "v1"
    finally:
        conn.close()

def _insert_row(conn: sqlite3.Connection, table: str, row: dict) -> None:
    columns = ", ".join(row.keys())
    marks = ", ".join(["?"] * len(row))
    conn.execute(
        f"INSERT INTO {table} ({columns}) VALUES ({marks})",
        tuple(row.values()),
    )


def test_bootstrap_production_dbs_from_labs_roundtrip(tmp_path):
    lab_dir = tmp_path / "labs"
    prod_dir = tmp_path / "prod"
    lab_dir.mkdir()
    origin = _epoch(2026, 12, 7, 10, 0)

    herat_lab = lab_dir / "herat_lab.sqlite3"
    _create_schema(herat_lab, [
        db_store._HERAT_DECISION_GRID_SQL,
        db_store._HERAT_SETTLED_OUTCOMES_SQL,
        db_store._POD3_LIVE_SCRAPE_LOG_FA_SQL,
        db_store._signal_table_sql(
            "pod1_tech_signals", "spot_price_toman", "pred_delta_toman"
        ),
    ])
    conn = sqlite3.connect(str(herat_lab))
    _insert_row(conn, "decision_grid", _herat_grid_row(origin, 100.0))
    _insert_row(
        conn, "pod1_tech_signals",
        _herat_signal_row(origin, 30, "lab_herat", expires_epoch=origin + 900),
    )
    conn.commit()
    conn.close()

    xau_lab = lab_dir / "xau_lab.sqlite3"
    _create_schema(xau_lab, [
        db_store._XAU_DECISION_GRID_SQL,
        db_store._XAU_SETTLED_OUTCOMES_SQL,
    ])
    conn = sqlite3.connect(str(xau_lab))
    _insert_row(conn, "decision_grid", _xau_grid_row(origin, 4000.0))
    conn.commit()
    conn.close()

    abshodeh_lab = lab_dir / "abshodeh_lab.sqlite3"
    _create_schema(abshodeh_lab, [db_store._ABSHODEH_DECISION_GRID_SQL])
    conn = sqlite3.connect(str(abshodeh_lab))
    _insert_row(conn, "decision_grid", _abshodeh_grid_row(origin))
    conn.commit()
    conn.close()

    master_lab = lab_dir / "master_lab.sqlite3"
    _create_schema(master_lab, [
        db_store._MASTER_DECISION_GRID_SQL,
        db_store._MASTER_BRAIN_SIGNALS_SQL,
    ])
    conn = sqlite3.connect(str(master_lab))
    _insert_row(conn, "master_decision_grid", _master_grid_row(origin))
    conn.commit()
    conn.close()

    lab_paths = {
        "herat": herat_lab,
        "XAU": xau_lab,
        "abshodeh": abshodeh_lab,
        "master": master_lab,
    }
    prod_paths = {
        "HERAT": prod_dir / "herat_v33_desk.sqlite3",
        "XAU": prod_dir / "xau_v33_desk.sqlite3",
        "ABSHODEH": prod_dir / "abshodeh_v33_desk.sqlite3",
        "MASTER": prod_dir / "master_v33_brain.sqlite3",
    }
    before_hashes = {key: _sha256(path) for key, path in lab_paths.items()}
    before_lab_files = sorted(p.name for p in lab_dir.iterdir())

    report = db_store.bootstrap_production_dbs_from_labs(
        lab_paths, prod_paths=prod_paths, overwrite=False
    )
    assert set(report) == {"HERAT", "XAU", "ABSHODEH", "MASTER"}
    for key, dest in prod_paths.items():
        assert dest.exists()
        assert report[key]["status"] == "copied"
        assert report[key]["copied"] is True
        assert report[key]["integrity"].lower() == "ok"
    assert "master_directional_signals" in report["MASTER"]["tables_added"]
    assert "v33_runtime_meta" in report["MASTER"]["tables_added"]
    assert "pod2_pattern_signals" in report["HERAT"]["tables_added"]

    conn = db_store.open_ro(prod_paths["HERAT"])
    try:
        assert conn.execute("SELECT spot_price_toman FROM decision_grid").fetchone()[0] == pytest.approx(100.0)
        assert conn.execute("SELECT model_name FROM pod1_tech_signals").fetchone()[0] == "lab_herat"
        assert "settled_outcomes" in set(db_store._list_tables(conn))
    finally:
        conn.close()
    conn = db_store.open_ro(prod_paths["XAU"])
    try:
        assert conn.execute("SELECT spot_price_usd FROM decision_grid").fetchone()[0] == pytest.approx(4000.0)
    finally:
        conn.close()
    conn = db_store.open_ro(prod_paths["ABSHODEH"])
    try:
        assert conn.execute("SELECT spot_price_toman FROM decision_grid").fetchone()[0] == pytest.approx(100_000_000.0)
    finally:
        conn.close()
    conn = db_store.open_ro(prod_paths["MASTER"])
    try:
        tables = set(db_store._list_tables(conn))
        assert {"master_directional_signals", "v33_runtime_meta"} <= tables
        assert conn.execute("SELECT spot_abshodeh_toman FROM master_decision_grid").fetchone()[0] == pytest.approx(100_000_000.0)
    finally:
        conn.close()

    # Lab files are never mutated and no sidecar files are created.
    assert {key: _sha256(path) for key, path in lab_paths.items()} == before_hashes
    assert sorted(p.name for p in lab_dir.iterdir()) == before_lab_files

    # overwrite=False preserves production-only rows.
    conn = db_store.open_rw(prod_paths["MASTER"])
    try:
        conn.execute(
            "INSERT INTO v33_runtime_meta (key, value, updated_epoch) "
            "VALUES ('sentinel', 'keep', 1)"
        )
        conn.commit()
    finally:
        conn.close()
    report2 = db_store.bootstrap_production_dbs_from_labs(
        lab_paths, prod_paths=prod_paths, overwrite=False
    )
    assert report2["MASTER"]["copied"] is False
    assert report2["MASTER"]["status"] == "exists_skipped"
    conn = db_store.open_ro(prod_paths["MASTER"])
    try:
        assert conn.execute(
            "SELECT value FROM v33_runtime_meta WHERE key='sentinel'"
        ).fetchone()[0] == "keep"
    finally:
        conn.close()

    # overwrite=True restores the lab snapshot and re-adds additive tables.
    report3 = db_store.bootstrap_production_dbs_from_labs(
        lab_paths, prod_paths=prod_paths, overwrite=True
    )
    assert report3["MASTER"]["copied"] is True
    conn = db_store.open_ro(prod_paths["MASTER"])
    try:
        assert "master_directional_signals" in set(db_store._list_tables(conn))
        assert conn.execute(
            "SELECT COUNT(*) FROM v33_runtime_meta WHERE key='sentinel'"
        ).fetchone()[0] == 0
    finally:
        conn.close()
    assert {key: _sha256(path) for key, path in lab_paths.items()} == before_hashes

# ---------------------------------------------------------------------------
# 3. Causal TTL lookup & strict signed settlement
# ---------------------------------------------------------------------------
def test_causal_ttl_lookup_strict_boundaries(tmp_path):
    path = db_store.init_herat_desk_db(tmp_path / "herat.sqlite3")
    conn = db_store.open_rw(path)
    try:
        db_store.upsert_desk_signal(conn, "HERAT", "pod1_tech_signals", [
            _herat_signal_row(1000, 30, "m1", expires_epoch=1900, pred_return_bps=1.0),
            _herat_signal_row(1500, 30, "m1", expires_epoch=2400, pred_return_bps=2.0),
            _herat_signal_row(1000, 30, "m2", expires_epoch=5000, pred_return_bps=3.0),
            _herat_signal_row(1000, 60, "m3", expires_epoch=5000, pred_return_bps=4.0),
            _herat_signal_row(1000, 30, "m_only", expires_epoch=1900, pred_return_bps=5.0),
        ])

        assert db_store.load_latest_valid_signals(conn, "pod1_tech_signals", 999, 30) == []

        rows = db_store.load_latest_valid_signals(conn, "pod1_tech_signals", 1400, 30)
        models = {r["model_name"]: r for r in rows}
        assert set(models) == {"m1", "m2", "m_only"}
        assert models["m1"]["origin_epoch"] == 1000
        assert "m1" in models
        assert "m3" not in models

        rows = db_store.load_latest_valid_signals(conn, "pod1_tech_signals", 1600, 30)
        models = {r["model_name"]: r for r in rows}
        assert models["m1"]["origin_epoch"] == 1500
        assert models["m1"]["pred_return_bps"] == pytest.approx(2.0)

        rows = db_store.load_latest_valid_signals(conn, "pod1_tech_signals", 1900, 30)
        models = {r["model_name"]: r for r in rows}
        assert "m_only" not in models  # expires_epoch == T is expired (strict >)
        assert set(models) == {"m1", "m2"}
        assert models["m1"]["origin_epoch"] == 1500

        rows = db_store.load_latest_valid_signals(conn, "pod1_tech_signals", 2400, 30)
        models = {r["model_name"]: r for r in rows}
        assert set(models) == {"m2"}

        rows = db_store.load_latest_valid_signals(
            conn, "pod1_tech_signals", 1500, 30, model_name="m2"
        )
        assert len(rows) == 1 and rows[0]["model_name"] == "m2"
        rows = db_store.load_latest_valid_signals(
            conn, "pod1_tech_signals", 1000, 30, model_name="m_only"
        )
        assert len(rows) == 1 and rows[0]["expires_epoch"] == 1900

        with pytest.raises(ValueError):
            db_store.load_latest_valid_signals(conn, "not_a_table", 1000, 30)
        with pytest.raises(ValueError):
            db_store.load_latest_valid_signals(conn, "sqlite_master", 1000, 30)
    finally:
        conn.close()


def test_strict_signed_herat_settlement_no_premature(tmp_path):
    paths = db_store.init_all_v33_dbs(tmp_path)
    origin = _epoch(2026, 12, 7, 10, 0)
    future_origin = origin + 3600
    conn = db_store.open_rw(paths["HERAT"])
    try:
        db_store.upsert_desk_grid_row(conn, "HERAT", _herat_grid_row(origin, 100.0))
        db_store.upsert_desk_grid_row(
            conn, "HERAT", _herat_grid_row(future_origin, 105.0)
        )
        epochs = [origin + 60, origin + 1800, origin + 3600]
        prices = [101.0, 110.0, 111.0]

        # latest closed bar == origin + 1800: only the 30m target matures.
        assert db_store.settle_matured_desk_outcomes(
            conn, "HERAT", origin + 1800, epochs, prices
        ) == 1
        rows = conn.execute(
            "SELECT * FROM settled_outcomes ORDER BY origin_epoch, horizon_min"
        ).fetchall()
        assert [(r["origin_epoch"], r["horizon_min"]) for r in rows] == [(origin, 30)]
        r30 = rows[0]
        assert r30["target_epoch"] == origin + 1800
        assert r30["target_price_toman"] == pytest.approx(110.0)
        assert r30["actual_delta_toman"] == pytest.approx(10.0)
        assert r30["actual_return_bps"] == pytest.approx(1000.0)
        assert r30["is_valid"] == 1
        assert r30["invalid_reason"] is None

        # Idempotent replay settles zero additional rows.
        assert db_store.settle_matured_desk_outcomes(
            conn, "HERAT", origin + 1800, epochs, prices
        ) == 0

        # Advance latest closed bar to origin + 3600: only 60m matures; the
        # future grid origin's 30m target (origin + 5400) stays unsettled.
        assert db_store.settle_matured_desk_outcomes(
            conn, "HERAT", origin + 3600, epochs, prices
        ) == 1
        rows = conn.execute(
            "SELECT origin_epoch, horizon_min, target_epoch, actual_return_bps, is_valid "
            "FROM settled_outcomes ORDER BY origin_epoch, horizon_min"
        ).fetchall()
        assert [(r["origin_epoch"], r["horizon_min"]) for r in rows] == [
            (origin, 30), (origin, 60)
        ]
        assert rows[1]["target_epoch"] == origin + 3600
        assert rows[1]["actual_return_bps"] == pytest.approx(1100.0)
        assert rows[1]["is_valid"] == 1
        assert conn.execute(
            "SELECT COUNT(*) FROM settled_outcomes WHERE origin_epoch = ?",
            (future_origin,),
        ).fetchone()[0] == 0
        # 120m/240m horizons remain unsettled.
        assert conn.execute(
            "SELECT COUNT(*) FROM settled_outcomes WHERE horizon_min IN (120, 240)"
        ).fetchone()[0] == 0
    finally:
        conn.close()

def test_settle_xau_desk_strict_boundaries(tmp_path):
    path = db_store.init_xau_desk_db(tmp_path / "xau.sqlite3")
    conn = db_store.open_rw(path)
    try:
        origin = _epoch(2026, 12, 7, 10, 0)  # Monday, XAU open
        db_store.upsert_desk_grid_row(conn, "XAU", _xau_grid_row(origin, 4000.0))
        epochs = [origin + 60, origin + 1800]
        prices = [4001.0, 4010.0]

        assert db_store.settle_matured_desk_outcomes(
            conn, "XAU", origin + 1800, epochs, prices
        ) == 1
        rows = conn.execute("SELECT * FROM settled_outcomes").fetchall()
        assert len(rows) == 1
        row = rows[0]
        assert row["horizon_min"] == 30
        assert row["target_epoch"] == origin + 1800
        assert row["origin_price_usd"] == pytest.approx(4000.0)
        assert row["target_price_usd"] == pytest.approx(4010.0)
        assert row["actual_return_bps"] == pytest.approx(25.0)
        assert row["actual_delta_usd"] == pytest.approx(10.0)
        assert row["is_valid"] == 1
        assert row["invalid_reason"] is None
        assert conn.execute(
            "SELECT COUNT(*) FROM settled_outcomes WHERE horizon_min = 60"
        ).fetchone()[0] == 0
        assert db_store.settle_matured_desk_outcomes(
            conn, "XAU", origin + 1800, epochs, prices
        ) == 0

    finally:
        conn.close()

    # Weekend closure produces an invalid row and never settles early.
    weekend_path = db_store.init_xau_desk_db(tmp_path / "xau_weekend.sqlite3")
    conn = db_store.open_rw(weekend_path)
    try:
        saturday = _epoch(2026, 12, 12, 10, 0)
        sat_epochs = [saturday + 60, saturday + 1800]
        sat_prices = [4001.0, 4010.0]
        db_store.upsert_desk_grid_row(conn, "XAU", _xau_grid_row(saturday, 4000.0))
        assert db_store.settle_matured_desk_outcomes(
            conn, "XAU", saturday + 1800, sat_epochs, sat_prices
        ) == 1
        wk = conn.execute(
            "SELECT * FROM settled_outcomes WHERE origin_epoch = ?", (saturday,)
        ).fetchone()
        assert wk["horizon_min"] == 30
        assert wk["is_valid"] == 0
        assert wk["invalid_reason"] == "WEEKEND_GAP"
        assert wk["target_price_usd"] is None
        assert conn.execute(
            "SELECT COUNT(*) FROM settled_outcomes WHERE origin_epoch = ? AND horizon_min = 60",
            (saturday,),
        ).fetchone()[0] == 0
    finally:
        conn.close()

def test_settle_abshodeh_and_master_outcomes(tmp_path):
    paths = db_store.init_all_v33_dbs(tmp_path)
    origin = _epoch(2026, 12, 7, 10, 0)
    abs_epochs = [origin + 60, origin + 1800]
    abs_prices = [100_500_000.0, 101_000_000.0]
    her_epochs = [origin + 60, origin + 1800]
    her_prices = [292_000.0, 292_500.0]
    xau_epochs = [origin + 60, origin + 1800]
    xau_prices = [4000.0, 4010.0]

    conn = db_store.open_rw(paths["ABSHODEH"])
    try:
        db_store.upsert_desk_grid_row(conn, "ABSHODEH", _abshodeh_grid_row(origin))
        secondary = {
            "herat": {"close_epochs": her_epochs, "close_prices": her_prices},
            "xau": (xau_epochs, xau_prices),
        }
        assert db_store.settle_matured_desk_outcomes(
            conn, "ABSHODEH", origin + 1800, abs_epochs, abs_prices,
            secondary_close_prices=secondary,
        ) == 1
        rows = conn.execute("SELECT * FROM settled_outcomes").fetchall()
        assert len(rows) == 1
        row = rows[0]
        assert row["horizon_min"] == 30
        assert row["target_epoch"] == origin + 1800
        assert row["target_price_toman"] == pytest.approx(101_000_000.0)
        assert row["is_price_valid"] == 1
        assert row["is_bubble_valid"] == 1
        assert row["is_valid"] == 1
        assert row["bubble_invalid_reason"] is None
        assert row["price_invalid_reason"] is None
        assert row["actual_price_return_bps"] == pytest.approx(
            10000.0 * math.log(101.0 / 100.0)
        )
        assert row["actual_xau_return_bps"] == pytest.approx(
            10000.0 * math.log(4010.0 / 4000.0)
        )
        assert row["actual_herat_return_bps"] == pytest.approx(
            10000.0 * math.log(292_500.0 / 292_000.0)
        )
        assert abs(row["identity_err_bps"]) < 1e-6
        assert conn.execute(
            "SELECT COUNT(*) FROM settled_outcomes WHERE horizon_min = 60"
        ).fetchone()[0] == 0
        assert db_store.settle_matured_desk_outcomes(
            conn, "ABSHODEH", origin + 1800, abs_epochs, abs_prices,
            secondary_close_prices=secondary,
        ) == 0
    finally:
        conn.close()

    future_origin = origin + 3600
    conn = db_store.open_rw(paths["MASTER"])
    try:
        db_store.upsert_master_grid_row(conn, _master_grid_row(origin))
        db_store.upsert_master_grid_row(conn, _master_grid_row(future_origin))
        abshodeh_bars = (abs_epochs, abs_prices)
        herat_bars = {"close_epochs": her_epochs, "close_prices": her_prices}
        xau_bars = {int(e): p for e, p in zip(xau_epochs, xau_prices)}
        assert db_store.settle_matured_master_outcomes(
            conn, origin + 1800, abshodeh_bars, herat_bars, xau_bars
        ) == 1
        rows = conn.execute(
            "SELECT * FROM master_settled_outcomes ORDER BY origin_epoch, horizon_min"
        ).fetchall()
        assert len(rows) == 1
        mrow = rows[0]
        assert mrow["origin_epoch"] == origin
        assert mrow["horizon_min"] == 30
        assert mrow["target_epoch"] == origin + 1800
        assert mrow["target_price_toman"] == pytest.approx(101_000_000.0)
        assert mrow["is_price_valid"] == 1
        assert mrow["is_bubble_valid"] == 1
        assert mrow["actual_price_log_bps"] == pytest.approx(
            10000.0 * math.log(101.0 / 100.0)
        )
        assert abs(mrow["identity_err_bps"]) < 1e-6
        assert mrow["invalid_reason"] is None
        # Future origin target (origin + 5400) exceeds latest closed bar.
        assert conn.execute(
            "SELECT COUNT(*) FROM master_settled_outcomes WHERE origin_epoch = ?",
            (future_origin,),
        ).fetchone()[0] == 0
        assert db_store.settle_matured_master_outcomes(
            conn, origin + 1800, abshodeh_bars, herat_bars, xau_bars
        ) == 0
    finally:
        conn.close()

# ---------------------------------------------------------------------------
# 4. Live feed read-only loaders on temp fixtures
# ---------------------------------------------------------------------------
def test_live_feeds_ohlcv_read_only_loaders(tmp_path):
    db = tmp_path / "ohlcv.sqlite3"
    _create_schema(db, [MINUTE_BARS_DDL])
    conn = sqlite3.connect(str(db))
    try:
        conn.executemany(
            "INSERT INTO minute_bars VALUES (?,?,?,?,?,?,?,?,?,?)",
            [
                ("HERAT_PAPER_TOMORROW", 1000, 10.0, 11.0, 9.0, 10.5, 5, 4, 3, 1),
                ("HERAT_PAPER_TOMORROW", 1060, 10.5, 12.0, 10.0, 11.5, 6, 5, 4, 1),
                ("HERAT_PAPER_TOMORROW", 1120, 11.5, 13.0, 11.0, 12.5, 7, 6, 5, 1),
                ("HERAT_PAPER_TOMORROW", 1180, 12.5, 14.0, 12.0, 13.5, 8, 7, 6, 1),
                ("XAUUSD", 1000, 4000.0, 4005.0, 3995.0, 4002.0, 3, 2, 1, 1),
            ],
        )
        conn.commit()
    finally:
        conn.close()
    before = _sha256(db)

    result = live_feeds.load_ohlcv_bars(
        ["HERAT_PAPER_TOMORROW", "XAUUSD", "MISSING"],
        1000,
        until_epoch=1180,
        ohlcv_db=db,
    )
    herat = result["HERAT_PAPER_TOMORROW"]
    assert herat["bar_epoch"].tolist() == [1000, 1060, 1120]
    assert herat["open"].tolist() == pytest.approx([10.0, 10.5, 11.5])
    assert herat["high"].tolist() == pytest.approx([11.0, 12.0, 13.0])
    assert herat["low"].tolist() == pytest.approx([9.0, 10.0, 11.0])
    assert herat["close"].tolist() == pytest.approx([10.5, 11.5, 12.5])
    assert herat["tick_count"].tolist() == [5, 6, 7]
    assert herat["trade_count"].tolist() == [4, 5, 6]
    assert herat["buy_count"].tolist() == [3, 4, 5]
    assert herat["sell_count"].tolist() == [1, 1, 1]
    assert herat["bar_epoch"].dtype == np.int64
    assert herat["close"].dtype == np.float64
    assert herat["tick_count"].dtype == np.int64

    xau = result["XAUUSD"]
    assert xau["bar_epoch"].tolist() == [1000]
    assert xau["close"].tolist() == pytest.approx([4002.0])
    missing = result["MISSING"]
    for field in (
        "bar_epoch", "open", "high", "low", "close",
        "tick_count", "trade_count", "buy_count", "sell_count",
    ):
        assert missing[field].shape == (0,)

    all_bars = live_feeds.load_ohlcv_bars("HERAT_PAPER_TOMORROW", 1000, ohlcv_db=db)
    assert all_bars["HERAT_PAPER_TOMORROW"]["bar_epoch"].tolist() == [
        1000, 1060, 1120, 1180
    ]
    # Completed-bar filter excludes the bar whose close falls after until_epoch.
    assert 1180 not in herat["bar_epoch"].tolist()
    assert _sha256(db) == before

def _make_market_store_fixture(tmp_path):
    db = tmp_path / "market-store.sqlite"
    _create_schema(db, [MARKET_OBSERVATIONS_DDL])
    E = _epoch(2026, 12, 7, 10, 0)
    conn = sqlite3.connect(str(db))
    try:
        # PRIVATE_GOLD_CHANNEL offers.
        _insert_observation(
            conn, source_code="PRIVATE_GOLD_CHANNEL", event_epoch=E,
            available_epoch=E, instrument="MELTED_GOLD_PRIVATE",
            market_label="PRIVATE_GOLD_PAPER_NORMAL",
            settlement_term="TOMORROW", trade_form="PAPER_NORMAL",
            event_type="OFFER", side="BUY", price=113_830_000.0,
            price_unit="TOMAN_PER_MESGHAL_750", quantity=2.0,
            attributes={"delivery_sequence": 2394483},
        )
        _insert_observation(
            conn, source_code="PRIVATE_GOLD_CHANNEL", event_epoch=E + 5,
            available_epoch=E + 5, instrument="MELTED_GOLD_PRIVATE",
            market_label="PRIVATE_GOLD_PHYSICAL",
            settlement_term="TODAY", trade_form="PHYSICAL",
            event_type="OFFER", side="SELL", price=112_000_000.0,
            price_unit="TOMAN_PER_MESGHAL_750", quantity=1.0,
            attributes={"delivery_sequence": 2394484},
        )
        _insert_observation(
            conn, source_code="PRIVATE_GOLD_CHANNEL", event_epoch=E + 10,
            available_epoch=E + 10, instrument="MELTED_GOLD_PRIVATE",
            market_label="PRIVATE_GOLD_PAPER_SWIM",
            settlement_term="TOMORROW", trade_form="PAPER_SWIM",
            event_type="OFFER", side="BUY", price=113_900_000.0,
            price_unit="TOMAN_PER_MESGHAL_750", quantity=1.5,
            attributes={"delivery_sequence": 2394485},
        )
        _insert_observation(
            conn, source_code="PRIVATE_GOLD_CHANNEL", event_epoch=E + 15,
            available_epoch=E + 15, instrument="MELTED_GOLD_PRIVATE",
            market_label="PRIVATE_GOLD_PAPER_NORMAL",
            settlement_term="TOMORROW", trade_form="PAPER_NORMAL",
            event_type="OFFER", side="BUY", price=113_800_000.0,
            price_unit="TOMAN_PER_MESGHAL_750", quantity=1.0,
            is_conditional=1, attributes={"delivery_sequence": 2394486},
        )
        _insert_observation(
            conn, source_code="PRIVATE_GOLD_CHANNEL", event_epoch=E + 20,
            available_epoch=E + 20, instrument="MELTED_GOLD_PRIVATE",
            market_label="PRIVATE_GOLD_PAPER_NORMAL",
            settlement_term="TOMORROW", trade_form="PAPER_NORMAL",
            event_type="OFFER", side="BUY", price=113_800_000.0,
            price_unit="TOMAN_PER_MESGHAL_750", quantity=1.0,
            quality_state="REJECTED", attributes={"delivery_sequence": 2394487},
        )
        _insert_observation(
            conn, source_code="PRIVATE_GOLD_CHANNEL", event_epoch=E + 25,
            available_epoch=E + 25, instrument="MELTED_GOLD_PRIVATE",
            market_label="PRIVATE_GOLD_PAPER_NORMAL",
            settlement_term="TOMORROW", trade_form="PAPER_NORMAL",
            event_type="OFFER", side="BUY", price=1_000_000.0,
            price_unit="TOMAN_PER_MESGHAL_750", quantity=1.0,
            attributes={"delivery_sequence": 2394488},
        )
        _insert_observation(
            conn, source_code="PRIVATE_GOLD_CHANNEL", event_epoch=E + 300,
            available_epoch=E + 300, instrument="MELTED_GOLD_PRIVATE",
            market_label="PRIVATE_GOLD_PAPER_NORMAL",
            settlement_term="TOMORROW", trade_form="PAPER_NORMAL",
            event_type="OFFER", side="BUY", price=113_800_000.0,
            price_unit="TOMAN_PER_MESGHAL_750", quantity=1.0,
            attributes={"delivery_sequence": 2394489},
        )
        # USD_HERAT (3 tabs): three prior same-book references then a clipped
        # 92000 quote that must reconstruct to 292000.
        usd_rows = [
            (E + 100, "TOMORROW", "PAPER_NORMAL", "SELL", 292_000.0, 101),
            (E + 110, "TOMORROW", "PAPER_NORMAL", "BUY", 292_000.0, 102),
            (E + 120, "TOMORROW", "PAPER_NORMAL", "SELL", 292_000.0, 103),
            (E + 130, "TOMORROW", "PAPER_NORMAL", "BUY", 92_000.0, 104),
            (E + 140, "UNKNOWN", "PHYSICAL", "BUY", 291_500.0, 105),
            (E + 300, "TOMORROW", "PAPER_NORMAL", "SELL", 292_000.0, 106),
        ]
        for ep, st, tf, side, price, seq in usd_rows:
            _insert_observation(
                conn, source_code="USD_HERAT", event_epoch=ep,
                available_epoch=ep, instrument="USD_HERAT",
                market_label=(
                    "HERAT_PAPER" if tf == "PAPER_NORMAL" else "HERAT_PHYSICAL"
                ),
                settlement_term=st, trade_form=tf, event_type="OFFER",
                side=side, price=price, price_unit="TOMAN_PER_USD",
                attributes={"delivery_sequence": seq},
            )

        # WALLEX_PUBLIC_API USDT/IRT references.
        wallex_rows = [
            (E, "MID", 301_447.5, 201, "MID"),
            (E + 5, "BUY", 301_445.0, 202, "BID"),
            (E + 10, "SELL", 301_450.0, 203, "ASK"),
            (E + 300, "MID", 301_500.0, 204, "MID"),
        ]
        for ep, side, price, seq, qkind in wallex_rows:
            _insert_observation(
                conn, source_code="WALLEX_PUBLIC_API", event_epoch=ep,
                available_epoch=ep, instrument="USDT_IRT",
                market_label="EXTERNAL_REFERENCE", settlement_term="SPOT",
                trade_form="NOT_APPLICABLE", event_type="REFERENCE",
                side=side, price=price, price_unit="TOMAN_PER_USDT",
                attributes={"delivery_sequence": seq, "quote_kind": qkind},
            )

        # BINANCE_PAXG_PUBLIC_API USD proxy reference.
        _insert_observation(
            conn, source_code="BINANCE_PAXG_PUBLIC_API", event_epoch=E + 20,
            available_epoch=E + 20, instrument="PAXG_USD_PROXY",
            market_label="EXTERNAL_REFERENCE", settlement_term="SPOT",
            trade_form="NOT_APPLICABLE", event_type="REFERENCE",
            side="MID", price=3746.5, price_unit="USD_PER_TROY_OUNCE",
            currency="USD",
            attributes={"delivery_sequence": 301, "quote_kind": "MID"},
        )
        conn.commit()
    finally:
        conn.close()
    return db, E, _sha256(db)

def test_live_feeds_market_store_private_and_references(tmp_path):
    db, E, before = _make_market_store_fixture(tmp_path)

    priv = live_feeds.load_recent_offers(
        live_feeds.PRIVATE_GOLD_SOURCE, E, E + 200,
        market_store_db=db, limit=1000,
    )
    assert priv["source_code"] == "PRIVATE_GOLD_CHANNEL"
    assert priv["epoch_s"].tolist() == [E, E + 5, E + 10]
    assert priv["seq"].tolist() == [2394483, 2394484, 2394485]
    assert priv["submarket_id"].tolist() == [0, 3, 4]
    assert priv["side"].tolist() == [1, -1, 1]
    assert priv["price_toman"].tolist() == pytest.approx([
        113_830_000.0, 112_000_000.0, 113_900_000.0
    ])
    assert priv["qty"].tolist() == pytest.approx([2.0, 1.0, 1.5])
    assert priv["submarket_id"].dtype == np.int8
    assert priv["side"].dtype == np.int8
    # conditional / rejected / out-of-bounds / after-until rows excluded
    assert len(priv["epoch_s"]) == 3

    wallex = live_feeds.load_recent_offers(
        live_feeds.WALLEX_SOURCE, E, E + 200,
        market_store_db=db, limit=1000,
    )
    assert wallex["epoch_s"].tolist() == [E, E + 5, E + 10]
    assert wallex["seq"].tolist() == [201, 202, 203]
    assert wallex["side"].tolist() == [0, 1, -1]
    assert wallex["price_toman"].tolist() == pytest.approx([
        301_447.5, 301_445.0, 301_450.0
    ])
    assert wallex["quote_kind"].tolist() == ["MID", "BID", "ASK"]

    limited = live_feeds.load_recent_offers(
        live_feeds.WALLEX_SOURCE, E, E + 200,
        market_store_db=db, limit=1,
    )
    assert limited["epoch_s"].tolist() == [E + 10]
    assert limited["side"].tolist() == [-1]

    paxg = live_feeds.load_recent_offers(
        live_feeds.BINANCE_PAXG_SOURCE, E, E + 200,
        market_store_db=db, limit=1000,
    )
    assert paxg["epoch_s"].tolist() == [E + 20]
    assert paxg["seq"].tolist() == [301]
    assert paxg["side"].tolist() == [0]
    assert paxg["price_usd"].tolist() == pytest.approx([3746.5])
    assert paxg["quote_kind"].tolist() == ["MID"]

    # Strictly read-only: source file contents never changed.
    assert _sha256(db) == before


def test_live_feeds_market_store_usd_herat_normalization(tmp_path):
    db, E, before = _make_market_store_fixture(tmp_path)
    out = live_feeds.load_recent_offers(
        live_feeds.USD_HERAT_SOURCE, E + 100, E + 200,
        market_store_db=db, limit=1000,
    )
    assert out["epoch_s"].tolist() == [E + 100, E + 110, E + 120, E + 130, E + 140]
    assert out["seq"].tolist() == [101, 102, 103, 104, 105]
    assert out["tab_id"].tolist() == [0, 0, 0, 0, 2]
    assert out["side"].tolist() == [-1, 1, -1, 1, 1]
    assert out["raw_price_toman"].tolist() == pytest.approx([
        292_000.0, 292_000.0, 292_000.0, 92_000.0, 291_500.0
    ])
    # 92000 is reconstructed causally from the three strictly prior same-book
    # quotes (292000), while literal in-range prices remain unchanged.
    assert out["price_toman"].tolist() == pytest.approx([
        292_000.0, 292_000.0, 292_000.0, 292_000.0, 291_500.0
    ])
    assert out["price_adjusted"].tolist() == [0, 0, 0, 1, 0]
    assert out["settlement_term"].tolist() == [
        "TOMORROW", "TOMORROW", "TOMORROW", "TOMORROW", "UNKNOWN"
    ]
    assert out["trade_form"].tolist() == [
        "PAPER_NORMAL", "PAPER_NORMAL", "PAPER_NORMAL", "PAPER_NORMAL",
        "PHYSICAL",
    ]
    assert out["event_type"].tolist() == ["OFFER"] * 5
    assert _sha256(db) == before

def test_live_feeds_news_and_macro_read_only(tmp_path):
    E = _epoch(2026, 12, 7, 10, 0)
    news_db = tmp_path / "news_intel.sqlite3"
    _create_schema(news_db, NEWS_DDL)
    conn = sqlite3.connect(str(news_db))
    try:
        def add_raw(external_id: str, published: int, fetched: int, title: str):
            conn.execute(
                "INSERT INTO news_raw_items ("
                "source_id, external_id, domain, source_type, tier, reliability, "
                "language, url, title, body, published_epoch, fetched_epoch, "
                "relevance_score, is_bazaar_policy, filter_status, filter_reason, "
                "cluster_id, raw_meta_json) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    "src1", external_id, "IRAN", "rss", 2, 0.85, "fa",
                    "https://example.test/" + external_id, title, "body",
                    published, fetched, 0.5, 0, "KEPT", "", None, "{}",
                ),
            )

        add_raw("ext1", E + 10, E + 15, "A")
        add_raw("ext2", E + 5, E + 15, "B")
        add_raw("ext3", E + 500, E + 505, "C")
        # Published in-window but fetched only after until_epoch -> not causal yet.
        add_raw("ext4", E + 50, E + 500, "D")

        def add_cluster(cluster_id: int, published: int, first_seen: int):
            conn.execute(
                "INSERT INTO news_clusters ("
                "cluster_id, domain, canonical_title, canonical_body, tokens_json, "
                "first_seen_epoch, last_seen_epoch, published_epoch, mention_count, "
                "source_ids_json, max_reliability, max_relevance, is_bazaar_policy, "
                "needs_analysis, analyzed_epoch) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    cluster_id, "IRAN", f"title-{cluster_id}", "body", "[]",
                    first_seen, first_seen, published, 1, "[]", 0.85, 0.5, 0, 1,
                    None,
                ),
            )

        add_cluster(1, E + 10, E + 12)
        add_cluster(2, E + 500, E + 501)

        def add_analysis(analysis_id: int, cluster_id: int, analyzed: int):
            conn.execute(
                "INSERT INTO news_analyses ("
                "analysis_id, cluster_id, analyzed_epoch, model_id, relevance, "
                "category, horizon, xau_direction, iran_fx_direction, "
                "abshodeh_direction, impact_magnitude, volatility_risk, confidence, "
                "bazaar_status_note_fa, summary_fa, raw_response_json) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    analysis_id, cluster_id, analyzed, "openai/gpt-6-luna",
                    "MARKET_MOVING", "MACRO", "INTRADAY", "BULLISH", "NEUTRAL",
                    "BULLISH", 0.4, 0.3, 0.7, "", "summary", "{}",
                ),
            )

        add_analysis(1, 1, E + 20)
        add_analysis(2, 2, E + 500)
        conn.commit()
    finally:
        conn.close()
    before = _sha256(news_db)

    window = live_feeds.load_recent_news(E, E + 100, news_db=news_db)
    assert [r["external_id"] for r in window["raw_items"]] == ["ext2", "ext1"]
    assert [r["cluster_id"] for r in window["clusters"]] == [1]
    assert [r["analysis_id"] for r in window["analyses"]] == [1]

    later = live_feeds.load_recent_news(E + 400, None, news_db=news_db)
    assert [r["external_id"] for r in later["raw_items"]] == ["ext3"]
    assert [r["cluster_id"] for r in later["clusters"]] == [2]
    assert [r["analysis_id"] for r in later["analyses"]] == [2]
    assert _sha256(news_db) == before

    macro_db = tmp_path / "macro_calendar.sqlite3"
    _create_schema(macro_db, MACRO_DDL)
    conn = sqlite3.connect(str(macro_db))
    try:
        conn.executemany(
            "INSERT INTO macro_calendar_events (event_id, event_epoch, title_en) "
            "VALUES (?,?,?)",
            [("ev1", E, "one"), ("ev2", E + 200, "two"), ("ev3", E + 1000, "three")],
        )
        conn.executemany(
            "INSERT INTO us_equity_watch_snapshots (ts_epoch, equity_regime_tag, payload_json) "
            "VALUES (?,?,?)",
            [(E + 10, "CALM", "{}"), (E + 600, "RISK_OFF", "{}")],
        )
        conn.executemany(
            "INSERT INTO macro_calendar_meta (key, value) VALUES (?,?)",
            [("k1", "v1"), ("k2", "v2")],
        )
        conn.commit()
    finally:
        conn.close()
    before_macro = _sha256(macro_db)

    macro = live_feeds.load_recent_macro(E, E + 500, macro_db=macro_db)
    assert [e["event_id"] for e in macro["events"]] == ["ev1", "ev2"]
    assert [w["ts_epoch"] for w in macro["us_equity_watch"]] == [E + 10]
    assert macro["meta"] == {"k1": "v1", "k2": "v2"}

    macro_all = live_feeds.load_recent_macro(E, None, macro_db=macro_db)
    assert [e["event_id"] for e in macro_all["events"]] == ["ev1", "ev2", "ev3"]
    assert [w["ts_epoch"] for w in macro_all["us_equity_watch"]] == [E + 10, E + 600]
    assert _sha256(macro_db) == before_macro

def _yahoo_store_arrays():
    open_epoch = np.asarray([1000, 4600, 8200], dtype=np.int64)
    store = {}
    for i, key in enumerate(live_feeds.YAHOO_KEYS):
        base = 100.0 + i
        store[key] = {
            "open_epoch": open_epoch.copy(),
            "avail_epoch": open_epoch + 3600,
            "open": np.asarray([base, base + 1.0, base + 2.0], dtype=np.float64),
            "high": np.asarray([base + 2, base + 3, base + 4], dtype=np.float64),
            "low": np.asarray([base - 1, base, base + 1], dtype=np.float64),
            "close": np.asarray([base + 0.5, base + 1.5, base + 2.5], dtype=np.float64),
            "volume": np.asarray([10.0, 20.0, 30.0], dtype=np.float64),
        }
    return store


def _write_yahoo_cache(path: Path, store: dict) -> None:
    payload = {}
    for key, arrs in store.items():
        for field in live_feeds._YAHOO_FIELDS:
            payload[f"{key}_{field}"] = arrs[field]
    np.savez_compressed(path, **payload)


def test_live_feeds_yahoo_cache_fail_open(tmp_path, monkeypatch):
    cache_dir = tmp_path / "cache"
    cache_dir.mkdir()
    store = _yahoo_store_arrays()
    target = cache_dir / live_feeds.YAHOO_CACHE_FILENAME
    _write_yahoo_cache(target, store)

    loaded = live_feeds.load_cached_yahoo_intermarket(
        cache_dir=cache_dir, refresh=False
    )
    assert set(loaded) == set(live_feeds.YAHOO_KEYS)
    assert loaded["DXY"]["close"].tolist() == pytest.approx(
        store["DXY"]["close"].tolist()
    )
    assert loaded["DXY"]["open_epoch"].dtype == np.int64

    # Missing cache copies cleanly from a valid seed path.
    seed = tmp_path / "seed.npz"
    _write_yahoo_cache(seed, store)
    monkeypatch.setattr(live_feeds, "SEED_YAHOO_CACHE_PATHS", (seed,))
    copy_dir = tmp_path / "copy_cache"
    copied = live_feeds.load_cached_yahoo_intermarket(
        cache_dir=copy_dir, refresh=False
    )
    assert set(copied) == set(live_feeds.YAHOO_KEYS)
    assert (copy_dir / live_feeds.YAHOO_CACHE_FILENAME).exists()

    # Missing cache with no seed fails open to {}.
    monkeypatch.setattr(live_feeds, "SEED_YAHOO_CACHE_PATHS", ())
    assert live_feeds.load_cached_yahoo_intermarket(
        cache_dir=tmp_path / "empty", refresh=False
    ) == {}

    # Corrupt cache fails open without raising.
    corrupt_dir = tmp_path / "corrupt"
    corrupt_dir.mkdir()
    (corrupt_dir / live_feeds.YAHOO_CACHE_FILENAME).write_bytes(b"not an npz")
    assert live_feeds.load_cached_yahoo_intermarket(
        cache_dir=corrupt_dir, refresh=False
    ) == {}

    # Refresh attempts offline fall back to the valid cache or {}.
    def _offline(_sym: str):
        raise RuntimeError("offline")

    monkeypatch.setattr(live_feeds, "_fetch_yahoo_symbol", _offline)
    fallback = live_feeds.load_cached_yahoo_intermarket(
        cache_dir=cache_dir, refresh=True
    )
    assert set(fallback) == set(live_feeds.YAHOO_KEYS)
    assert live_feeds.load_cached_yahoo_intermarket(
        cache_dir=tmp_path / "offline", refresh=True
    ) == {}


def test_load_recent_macro_upcoming_masks_future_actuals(tmp_path):
    macro_db = tmp_path / "macro.sqlite3"
    E = 1_780_000_000
    conn = sqlite3.connect(str(macro_db))
    conn.execute(
        "CREATE TABLE macro_calendar_events("
        "event_id TEXT PRIMARY KEY, country TEXT, title_en TEXT, importance TEXT, "
        "event_epoch INTEGER, initial_actual REAL, initial_actual_epoch INTEGER, "
        "revised_actual REAL, revised_actual_epoch INTEGER, "
        "surprise_abs REAL, surprise_z REAL, initial_surprise_z REAL, "
        "forecast REAL, previous REAL)"
    )
    conn.execute(
        "INSERT INTO macro_calendar_events VALUES "
        "('past', 'US', 'US CPI', 'RED_TIER1', ?, 3.1, ?, 3.2, ?, 0.2, 2.0, 1.5, 2.9, 2.8)",
        (E - 600, E - 500, E + 1200),
    )
    conn.execute(
        "INSERT INTO macro_calendar_events VALUES "
        "('upcoming', 'JP', 'BOJ Policy Rate', 'RED_TIER1', ?, 1.75, ?, 1.75, ?, 0.25, 3.0, 3.0, 1.5, 1.25)",
        (E + 7200, E + 7210, E + 7220),
    )
    conn.commit()
    conn.close()

    # Default include_upcoming_sec=0 excludes future event & strips future revision.
    m0 = live_feeds.load_recent_macro(E - 3600, until_epoch=E, macro_db=macro_db)
    assert [e["event_id"] for e in m0["events"]] == ["past"]
    assert m0["events"][0]["revised_actual"] is None
    assert m0["events"][0]["surprise_z"] == pytest.approx(1.5)

    # include_upcoming_sec=72*3600 exposes schedule metadata while masking ALL future actuals.
    m1 = live_feeds.load_recent_macro(
        E - 3600, until_epoch=E, macro_db=macro_db, include_upcoming_sec=72 * 3600
    )
    assert [e["event_id"] for e in m1["events"]] == ["past", "upcoming"]
    up = m1["events"][1]
    assert up["forecast"] == pytest.approx(1.5)
    assert up["previous"] == pytest.approx(1.25)
    for col in (
        "initial_actual",
        "initial_actual_epoch",
        "revised_actual",
        "revised_actual_epoch",
        "surprise_abs",
        "surprise_z",
        "initial_surprise_z",
    ):
        assert up[col] is None


