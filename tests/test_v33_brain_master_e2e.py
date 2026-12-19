from __future__ import annotations

import copy
import hashlib
import json
import math
import pickle
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

import numpy as np
import pytest

from core.market_intelligence import llm_router
from core.market_intelligence.v33_brain import contracts, db_store, desk_common, live_runner
from core.market_intelligence.v33_brain.live_runner import run_live_cycle
from core.market_intelligence.v33_brain.desk_abshodeh import AbshodehDeskEngine
from core.market_intelligence.v33_brain.desk_herat import HeratDeskEngine
from core.market_intelligence.v33_brain.desk_xau import XauDeskEngine
from core.market_intelligence.v33_brain.master_brain import MasterBrainEngine
from core.market_intelligence.v33_brain.trainer import train_and_save_bundle

UTC = timezone.utc
TEHRAN = contracts.TEHRAN_TZ
HORIZONS = (30, 60, 120, 240)


def _epoch(y: int, mo: int, d: int, h: int, mi: int = 0) -> int:
    return int(datetime(y, mo, d, h, mi, tzinfo=UTC).timestamp())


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
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    event_key BLOB NOT NULL UNIQUE,
    source_code TEXT NOT NULL,
    source_family TEXT NOT NULL,
    event_time_utc TEXT NOT NULL,
    available_at_utc TEXT NOT NULL,
    tehran_datetime TEXT NOT NULL,
    tehran_date TEXT NOT NULL,
    tehran_minute TEXT NOT NULL,
    tehran_weekday INTEGER NOT NULL,
    instrument TEXT NOT NULL,
    market_label TEXT NOT NULL,
    settlement_term TEXT NOT NULL,
    trade_form TEXT NOT NULL,
    event_type TEXT NOT NULL,
    side TEXT NOT NULL,
    price_value TEXT NOT NULL,
    price_num REAL NOT NULL,
    price_unit TEXT NOT NULL,
    currency TEXT NOT NULL,
    quantity_value TEXT,
    quantity_num REAL,
    quantity_unit TEXT,
    parse_confidence REAL NOT NULL,
    parser_version TEXT NOT NULL,
    quality_state TEXT NOT NULL,
    quality_policy_version TEXT NOT NULL,
    is_conditional INTEGER NOT NULL,
    attributes_json TEXT NOT NULL,
    inserted_at_utc TEXT NOT NULL
)
"""

NEWS_DDL = [
    """
    CREATE TABLE news_raw_items (
        raw_id INTEGER PRIMARY KEY AUTOINCREMENT,
        source_id TEXT NOT NULL,
        external_id TEXT NOT NULL,
        domain TEXT NOT NULL,
        title TEXT NOT NULL,
        body TEXT NOT NULL,
        published_epoch INTEGER NOT NULL,
        fetched_epoch INTEGER NOT NULL,
        is_kept INTEGER NOT NULL DEFAULT 1,
        direction_sign REAL NOT NULL DEFAULT 0,
        cluster_id INTEGER,
        UNIQUE(source_id, external_id)
    )
    """,
    """
    CREATE TABLE news_clusters (
        cluster_id INTEGER PRIMARY KEY,
        domain TEXT,
        canonical_title TEXT,
        canonical_body TEXT,
        published_epoch INTEGER NOT NULL,
        first_seen_epoch INTEGER NOT NULL
    )
    """,
    """
    CREATE TABLE news_analyses (
        analysis_id INTEGER PRIMARY KEY AUTOINCREMENT,
        cluster_id INTEGER,
        analyzed_epoch INTEGER NOT NULL
    )
    """,
]

MACRO_DDL = [
    """
    CREATE TABLE macro_calendar_events (
        event_id TEXT PRIMARY KEY,
        event_epoch INTEGER NOT NULL,
        country TEXT,
        title_en TEXT,
        event_category TEXT,
        archetype TEXT,
        importance TEXT,
        initial_actual_epoch INTEGER,
        initial_surprise_z REAL
    )
    """,
    """
    CREATE TABLE us_equity_watch_snapshots (
        snapshot_id INTEGER PRIMARY KEY AUTOINCREMENT,
        ts_epoch INTEGER NOT NULL,
        equity_regime_tag TEXT,
        spx_chg_pct REAL,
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

def _create_schema(path: Path, statements: list[str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path))
    try:
        for sql in statements:
            conn.execute(sql)
        conn.commit()
    finally:
        conn.close()


def _iso(epoch: int) -> str:
    return datetime.fromtimestamp(int(epoch), tz=UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _tehran_date(epoch: int) -> str:
    return datetime.fromtimestamp(int(epoch), tz=TEHRAN).strftime("%Y-%m-%d")


def _sqlite_copy(src: Path, dst: Path) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    s = sqlite3.connect(f"{Path(src).resolve().as_uri()}?mode=ro", uri=True)
    d = sqlite3.connect(str(dst))
    try:
        s.backup(d)
    finally:
        d.close()
        s.close()


def _make_ohlc(ep: np.ndarray, close: np.ndarray, rng: np.random.Generator) -> dict[str, np.ndarray]:
    n = len(close)
    open_ = np.r_[close[0], close[:-1]] * (1.0 + rng.normal(0.0, 2e-5, n))
    span = np.abs(rng.normal(0.0, 8e-5, n))
    high = np.maximum(open_, close) * (1.0 + span)
    low = np.minimum(open_, close) * (1.0 - span)
    return {
        "bar_epoch": ep.astype(np.int64),
        "open": open_.astype(np.float64),
        "high": high.astype(np.float64),
        "low": low.astype(np.float64),
        "close": close.astype(np.float64),
        "tick_count": rng.integers(5, 80, n).astype(np.int64),
    }


def _smooth_spread(n: int, rng: np.random.Generator, scale: float, level: float = 0.0) -> np.ndarray:
    x = np.zeros(n, dtype=np.float64)
    noise = rng.normal(0.0, scale * 0.05, n)
    for i in range(1, n):
        x[i] = 0.995 * x[i - 1] + noise[i]
    return level + x + scale * np.sin(np.arange(n) / 180.0)


def _insert_obs(
    conn: sqlite3.Connection,
    *,
    idx: int,
    source_code: str,
    epoch: int,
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
    attributes: dict | None = None,
) -> None:
    q_value = None if quantity is None else str(quantity)
    q_num = None if quantity is None else float(quantity)
    q_unit = None if quantity is None else "MESGHAL"
    event_key = f"{source_code}-{idx:010d}".encode("utf-8")[:64].ljust(16, b"0")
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
            event_key, source_code, "TEST", _iso(epoch), _iso(epoch),
            datetime.fromtimestamp(epoch, tz=TEHRAN).isoformat(),
            _tehran_date(epoch),
            datetime.fromtimestamp(epoch, tz=TEHRAN).strftime("%Y-%m-%dT%H:%M"),
            0, instrument, market_label, settlement_term, trade_form,
            event_type, side, str(price), float(price), price_unit, currency,
            q_value, q_num, q_unit, 0.95, "test-parser", quality_state,
            "test-policy", 0,
            json.dumps(attributes or {}, separators=(",", ":")), _iso(epoch),
        ),
    )


def _path(base: float, vol_bps: float, n: int, rng: np.random.Generator) -> np.ndarray:
    shocks = rng.normal(0.0, vol_bps, n)
    return base * np.exp(np.cumsum(shocks) / 1e4)


def _make_synthetic_bars() -> dict:
    rng = np.random.default_rng(1214)
    start = _epoch(2026, 12, 5, 0, 0)
    end = _epoch(2026, 12, 9, 12, 0)
    nbars = (end - start) // 60
    ep = (start + 60 * np.arange(nbars)).astype(np.int64)
    idx = np.arange(nbars)

    xau_close = _path(4000.0, 1.2, nbars, rng)
    herat_close = _path(150_000.0, 2.0, nbars, rng)
    usdt_close = herat_close * np.exp(
        (3.0 * np.sin(idx / 240.0) + rng.normal(0.0, 1.2, nbars)) / 1e4
    )
    parity = herat_close * xau_close * contracts.PARITY_FACTOR
    bubble = np.zeros(nbars, dtype=np.float64)
    bnoise = rng.normal(0.0, 6.0, nbars)
    for i in range(1, nbars):
        bubble[i] = 0.997 * bubble[i - 1] + bnoise[i]
    bubble = np.clip(bubble, -350.0, 350.0)
    pn_close = parity * np.exp(bubble / 1e4)
    ph_tom = pn_close * np.exp(_smooth_spread(nbars, rng, 14.0, 18.0) / 1e4)
    swim = pn_close * np.exp(_smooth_spread(nbars, rng, 10.0, -8.0) / 1e4)
    pn_tod = pn_close * np.exp(_smooth_spread(nbars, rng, 9.0, -14.0) / 1e4)
    ph_tod = pn_close * np.exp(_smooth_spread(nbars, rng, 12.0, 6.0) / 1e4)

    closes = {
        "XAUUSD": xau_close,
        "HERAT_PAPER_TOMORROW": herat_close,
        "USDT_IRT": usdt_close,
        "ABSHODEH_PAPER_TOMORROW": pn_close,
        "ABSHODEH_PHYSICAL_TOMORROW": ph_tom,
        "ABSHODEH_SWIM_TOMORROW": swim,
        "ABSHODEH_PAPER_TODAY": pn_tod,
        "ABSHODEH_PHYSICAL_TODAY": ph_tod,
    }
    bars = {code: _make_ohlc(ep, close, rng) for code, close in closes.items()}
    return {
        "start": start,
        "end": end,
        "ep": ep,
        "nbars": nbars,
        "bars": bars,
        "closes": closes,
        "pn_close": pn_close,
        "herat_close": herat_close,
        "xau_close": xau_close,
        "usdt_close": usdt_close,
    }


def _write_ohlcv(path: Path, world: dict) -> None:
    _create_schema(path, [MINUTE_BARS_DDL])
    rng = np.random.default_rng(404)
    conn = sqlite3.connect(str(path))
    try:
        rows = []
        for code, b in world["bars"].items():
            n = len(b["bar_epoch"])
            trade = rng.integers(2, 40, n).astype(np.int64)
            buy = rng.integers(1, 20, n).astype(np.int64)
            sell = rng.integers(1, 20, n).astype(np.int64)
            for i in range(n):
                rows.append((
                    code, int(b["bar_epoch"][i]),
                    float(b["open"][i]), float(b["high"][i]),
                    float(b["low"][i]), float(b["close"][i]),
                    int(b["tick_count"][i]), int(trade[i]),
                    int(buy[i]), int(sell[i]),
                ))
        conn.executemany(
            "INSERT INTO minute_bars VALUES (?,?,?,?,?,?,?,?,?,?)", rows
        )
        conn.commit()
    finally:
        conn.close()


def _write_market_store(path: Path, world: dict) -> None:
    _create_schema(path, [MARKET_OBSERVATIONS_DDL])
    rng = np.random.default_rng(515)
    off_ep = np.arange(
        world["start"] + 120, world["end"], 300, dtype=np.int64
    )
    n = len(off_ep)

    def interp(arr: np.ndarray) -> np.ndarray:
        return np.interp(off_ep, world["ep"], arr)

    pn_at = interp(world["pn_close"])
    xau_at = interp(world["xau_close"])
    herat_at = interp(world["herat_close"])
    usdt_at = interp(world["usdt_close"])
    sub_shift = np.asarray([0.0, -35.0, 18.0, -12.0, -8.0, 25.0])
    tab_shift = np.asarray([12.0, -4.0, -11.0])
    st_by_sub = (
        "TOMORROW", "TODAY", "TOMORROW", "TODAY", "TOMORROW", "TOMORROW"
    )
    tf_by_sub = (
        "PAPER_NORMAL", "PAPER_NORMAL", "PHYSICAL", "PHYSICAL",
        "PAPER_SWIM", "PAPER_REVERSE",
    )
    st_by_tab = ("TOMORROW", "TODAY", "TOMORROW")
    tf_by_tab = ("PAPER_NORMAL", "PAPER_NORMAL", "PHYSICAL")
    conn = sqlite3.connect(str(path))
    try:
        for i in range(n):
            ep = int(off_ep[i])
            sub = i % 6
            pg_price = float(pn_at[i] * math.exp(
                (sub_shift[sub] + rng.normal(0.0, 6.0)) / 1e4
            ))
            _insert_obs(
                conn, idx=i * 5, source_code="PRIVATE_GOLD_CHANNEL", epoch=ep,
                instrument="MELTED_GOLD_PRIVATE",
                market_label=f"PRIVATE_GOLD_{tf_by_sub[sub]}",
                settlement_term=st_by_sub[sub], trade_form=tf_by_sub[sub],
                event_type="OFFER", side="BUY" if i % 2 == 0 else "SELL",
                price=pg_price, price_unit="TOMAN_PER_MESGHAL_750",
                quantity=float(1 + (i % 5)),
                attributes={"delivery_sequence": 1000 + i},
            )
            tab = i % 3
            usd_price = float(herat_at[i] * math.exp(
                (tab_shift[tab] + rng.normal(0.0, 1.0)) / 1e4
            ))
            _insert_obs(
                conn, idx=i * 5 + 1, source_code="USD_HERAT", epoch=ep,
                instrument="USD_HERAT",
                market_label="HERAT_PAPER" if tf_by_tab[tab] == "PAPER_NORMAL"
                else "HERAT_PHYSICAL",
                settlement_term=st_by_tab[tab], trade_form=tf_by_tab[tab],
                event_type="OFFER", side="BUY" if i % 2 == 0 else "SELL",
                price=usd_price, price_unit="TOMAN_PER_USD",
                attributes={"delivery_sequence": 2000 + i},
            )
            w_side = ("MID", "BUY", "SELL")[i % 3]
            w_kind = ("MID", "BID", "ASK")[i % 3]
            wallex_price = float(usdt_at[i] * (1.0 + rng.normal(0.0, 2e-5)))
            _insert_obs(
                conn, idx=i * 5 + 2, source_code="WALLEX_PUBLIC_API", epoch=ep,
                instrument="USDT_IRT", market_label="EXTERNAL_REFERENCE",
                settlement_term="SPOT", trade_form="NOT_APPLICABLE",
                event_type="REFERENCE", side=w_side, price=wallex_price,
                price_unit="TOMAN_PER_USDT",
                attributes={"delivery_sequence": 3000 + i, "quote_kind": w_kind},
            )
            paxg_price = float(xau_at[i] * (1.0 + rng.normal(0.0, 3e-5)))
            _insert_obs(
                conn, idx=i * 5 + 3, source_code="BINANCE_PAXG_PUBLIC_API",
                epoch=ep, instrument="PAXG_USD_PROXY",
                market_label="EXTERNAL_REFERENCE", settlement_term="SPOT",
                trade_form="NOT_APPLICABLE", event_type="REFERENCE",
                side="MID", price=paxg_price,
                price_unit="USD_PER_TROY_OUNCE", currency="USD",
                attributes={"delivery_sequence": 4000 + i, "quote_kind": "MID"},
            )
            xau_price = float(xau_at[i] * (1.0 + rng.normal(0.0, 3e-5)))
            _insert_obs(
                conn, idx=i * 5 + 4, source_code="XAUUSD", epoch=ep,
                instrument="XAUUSD", market_label="EXTERNAL_REFERENCE",
                settlement_term="SPOT", trade_form="NOT_APPLICABLE",
                event_type="REFERENCE", side="MID", price=xau_price,
                price_unit="USD_PER_TROY_OUNCE", currency="USD",
                attributes={"delivery_sequence": 5000 + i, "quote_kind": "MID"},
            )
        conn.commit()
    finally:
        conn.close()


def _write_news_macro(news_path: Path, macro_path: Path, world: dict) -> None:
    start = world["start"]
    end = world["end"]
    _create_schema(news_path, NEWS_DDL)
    conn = sqlite3.connect(str(news_path))
    try:
        items = [
            (1, start + 12 * 3600, "Iran gold coin auction and fx injection طلا سکه", 1.0),
            (2, start + 28 * 3600, "Bank Markazi gold auction coin presale حراج سکه طلا", -1.0),
            (3, start + 52 * 3600, "Gold prices rally on safe haven and weaker dollar", 1.0),
            (4, start + 76 * 3600, "Iran sanction warning and gold market risk تحریم طلا", 1.0),
        ]
        for raw_id, published, title, sign in items:
            conn.execute(
                "INSERT INTO news_raw_items (raw_id, source_id, external_id, domain, "
                "title, body, published_epoch, fetched_epoch, is_kept, direction_sign, "
                "cluster_id) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (
                    raw_id, "src1", f"ext-{raw_id}", "IRAN" if raw_id % 2 else "GLOBAL",
                    title, title, int(published), int(published + 15), 1, float(sign),
                    raw_id,
                ),
            )
            conn.execute(
                "INSERT INTO news_clusters (cluster_id, domain, canonical_title, "
                "canonical_body, published_epoch, first_seen_epoch) VALUES (?,?,?,?,?,?)",
                (raw_id, "IRAN", title, title, int(published), int(published + 12)),
            )
            conn.execute(
                "INSERT INTO news_analyses (cluster_id, analyzed_epoch) VALUES (?,?)",
                (raw_id, int(published + 20)),
            )
        conn.commit()
    finally:
        conn.close()

    _create_schema(macro_path, MACRO_DDL)
    conn = sqlite3.connect(str(macro_path))
    try:
        events = [
            ("ev1", start + 20 * 3600, "Gold auction", "GOLD", "GOLD_AUCTION",
             "RED_TIER1", 1.5),
            ("ev2", start + 44 * 3600, "FOMC speech", "USD_FED", "FED_SPEECH",
             "ORANGE_TIER2", -0.8),
            ("ev3", start + 68 * 3600, "US inflation data", "USD_FED", "CPI_RELEASE",
             "RED_TIER1", 0.9),
        ]
        for event_id, ep, title, cat, arch, imp, z in events:
            if ep + 60 >= end:
                continue
            conn.execute(
                "INSERT INTO macro_calendar_events (event_id, event_epoch, country, "
                "title_en, event_category, archetype, importance, "
                "initial_actual_epoch, initial_surprise_z) VALUES (?,?,?,?,?,?,?,?,?)",
                (
                    event_id, int(ep), "US", title, cat, arch, imp,
                    int(ep + 60), float(z),
                ),
            )
        conn.execute(
            "INSERT INTO us_equity_watch_snapshots (ts_epoch, equity_regime_tag, "
            "spx_chg_pct, payload_json) VALUES (?,?,?,?)",
            (int(start + 30 * 3600), "CALM", 0.1, "{}"),
        )
        conn.execute(
            "INSERT INTO macro_calendar_meta (key, value) VALUES (?,?)",
            ("schema", "test"),
        )
        conn.commit()
    finally:
        conn.close()


def _close_at(ep: np.ndarray, close: np.ndarray, target: int) -> float | None:
    idx = int(np.searchsorted(ep, int(target), side="right")) - 1
    if idx < 0:
        return None
    px = float(close[idx])
    return px if math.isfinite(px) and px > 0 else None


def _session_phase_local(T: int) -> str:
    tp = desk_common.tehran_parts(int(T))
    minute = int(tp["minute_of_day"])
    bounds = (
        ("S1_OPEN_09_1130", 540, 690),
        ("S2_FULL_6TAB_1130_1530", 690, 930),
        ("S3_US_OVERLAP_1530_1830", 930, 1110),
        ("S4_EVE_TOM_USDT_1830_2200", 1110, 1320),
    )
    for name, lo, hi in bounds:
        if lo <= minute < hi:
            return name
    return "OFF_HOURS"


def _seed_master_history(master_db: Path, world: dict, cutoff: int) -> int:
    conn = db_store.open_rw(master_db)
    ep = world["ep"]
    closes = world["closes"]
    inserted = 0
    try:
        origins = [int(cutoff - 16 * 3600 + 1800 * k) for k in range(23)]
        for T in origins:
            abs_px = _close_at(ep, closes["ABSHODEH_PAPER_TOMORROW"], T)
            her_px = _close_at(ep, closes["HERAT_PAPER_TOMORROW"], T)
            xau_px = _close_at(ep, closes["XAUUSD"], T)
            if abs_px is None or her_px is None or xau_px is None:
                continue
            parity = float(xau_px * her_px * contracts.PARITY_FACTOR)
            bubble_toman = float(abs_px - parity)
            bubble_bps = float(10000.0 * math.log(abs_px / parity))
            tp = desk_common.tehran_parts(T)
            xau_closed = int(desk_common.is_xau_weekend_closed(T))
            if xau_closed:
                weekend = "SAT_SUN_XAU_CLOSED"
            elif int(tp["jalali_weekday"]) == 6:
                weekend = "FRI_PHYS_CLOSED"
            else:
                weekend = "WEEKDAY_ALL_OPEN"
            db_store.upsert_master_grid_row(
                conn,
                {
                    "origin_epoch": int(T),
                    "tehran_dt": tp["dt"].strftime("%Y-%m-%d %H:%M:%S"),
                    "tehran_date": str(tp["date"]),
                    "tehran_hour": int(tp["hour"]),
                    "tehran_minute": int(tp["minute"]),
                    "jalali_weekday": int(tp["jalali_weekday"]),
                    "session_phase": _session_phase_local(T),
                    "weekend_regime": weekend,
                    "xau_is_weekend_closed": int(xau_closed),
                    "spot_abshodeh_toman": float(abs_px),
                    "spot_herat_toman": float(her_px),
                    "spot_xau_usd": float(xau_px),
                    "parity_toman": parity,
                    "bubble_toman": bubble_toman,
                    "bubble_level_bps": bubble_bps,
                    "parity_valid": 1,
                    "split_tag": desk_common.split_tag_for_epoch(T),
                    "wf_fold": 0,
                },
            )
            for h in HORIZONS:
                target = int(T + h * 60)
                if target >= int(cutoff):
                    continue
                t_abs = _close_at(ep, closes["ABSHODEH_PAPER_TOMORROW"], target)
                t_her = _close_at(ep, closes["HERAT_PAPER_TOMORROW"], target)
                t_xau = _close_at(ep, closes["XAUUSD"], target)
                if t_abs is None or t_her is None or t_xau is None:
                    continue
                t_parity = float(t_xau * t_her * contracts.PARITY_FACTOR)
                t_bubble_bps = float(10000.0 * math.log(t_abs / t_parity))
                p_ret = float(10000.0 * math.log(t_abs / abs_px))
                d_her = float(10000.0 * math.log(t_her / her_px))
                d_xau = float(10000.0 * math.log(t_xau / xau_px))
                d_bub = float(t_bubble_bps - bubble_bps)
                conn.execute(
                    "INSERT OR REPLACE INTO master_settled_outcomes ("
                    "origin_epoch, horizon_min, target_epoch, origin_price_toman, "
                    "target_price_toman, origin_bubble_bps, target_bubble_bps, "
                    "actual_price_log_bps, actual_price_delta_toman, "
                    "actual_herat_log_bps, actual_xau_log_bps, "
                    "actual_bubble_delta_bps, identity_err_bps, "
                    "is_price_valid, is_bubble_valid, invalid_reason) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        int(T), int(h), target, float(abs_px), float(t_abs),
                        float(bubble_bps), float(t_bubble_bps), float(p_ret),
                        float(t_abs - abs_px), d_her, d_xau, d_bub,
                        float(p_ret - (d_her + d_xau + d_bub)), 1, 1, None,
                    ),
                )
                inserted += 1
        conn.commit()
    finally:
        conn.close()
    return inserted


def _build_base_world(root: Path) -> dict:
    root.mkdir(parents=True, exist_ok=True)
    world = _make_synthetic_bars()
    ohlcv = root / "ohlcv.sqlite3"
    market_store = root / "market-store.sqlite"
    news = root / "news_intel.sqlite3"
    macro = root / "macro_calendar.sqlite3"
    _write_ohlcv(ohlcv, world)
    _write_market_store(market_store, world)
    _write_news_macro(news, macro, world)

    v33 = root / "v33"
    v33_paths = db_store.init_all_v33_dbs(v33)
    cutoff = int(world["end"])
    seeded = _seed_master_history(v33_paths["MASTER"], world, cutoff)
    models = root / "models"
    summary = train_and_save_bundle(
        v33_dir=v33,
        models_dir=models,
        ohlcv_db=ohlcv,
        market_store_db=market_store,
        news_db=news,
        macro_db=macro,
        herat_db=v33_paths["HERAT"],
        xau_db=v33_paths["XAU"],
        abshodeh_db=v33_paths["ABSHODEH"],
        master_db=v33_paths["MASTER"],
        smoke=True,
        max_origins=32,
        cutoff_epoch=cutoff,
    )
    return {
        "root": root,
        "world": world,
        "cutoff": cutoff,
        "T_live": int(cutoff - 2 * 3600),
        "T_weekend": _epoch(2026, 12, 12, 10, 0),
        "v33_dir": v33,
        "v33_paths": v33_paths,
        "models_dir": models,
        "bundle_path": Path(summary["bundle_path"]),
        "meta_path": Path(summary["meta_path"]),
        "train_summary": summary,
        "seeded_outcomes": seeded,
        "ohlcv_db": ohlcv,
        "market_store_db": market_store,
        "news_db": news,
        "macro_db": macro,
    }


@pytest.fixture(scope="module")
def trained_base(tmp_path_factory):
    root = tmp_path_factory.mktemp("v33_e2e_base")
    return _build_base_world(root)


def _clone_env(base: dict, tmp_path: Path) -> dict:
    v33 = tmp_path / "v33"
    v33.mkdir(parents=True, exist_ok=True)
    env: dict = {
        "root": tmp_path,
        "v33_dir": v33,
        "models_dir": base["models_dir"],
        "bundle_path": base["bundle_path"],
    }
    for key, name in (
        ("ohlcv_db", "ohlcv.sqlite3"),
        ("market_store_db", "market-store.sqlite"),
        ("news_db", "news_intel.sqlite3"),
        ("macro_db", "macro_calendar.sqlite3"),
    ):
        dst = tmp_path / name
        _sqlite_copy(Path(base[key]), dst)
        env[key] = dst
    for key in ("HERAT", "XAU", "ABSHODEH", "MASTER"):
        dst = v33 / Path(base["v33_paths"][key]).name
        _sqlite_copy(Path(base["v33_paths"][key]), dst)
        env[f"{key.lower()}_db"] = dst
    return env


def _run_cycle(env: dict, *, origin_epoch: int, use_llm: bool = False, **extra):
    params = dict(
        v33_dir=env["v33_dir"],
        models_dir=env["models_dir"],
        bundle_path=env["bundle_path"],
        latest_json_path=env["root"] / "v33_master_latest.json",
        ohlcv_db=env["ohlcv_db"],
        market_store_db=env["market_store_db"],
        news_db=env["news_db"],
        macro_db=env["macro_db"],
        herat_db=env["herat_db"],
        xau_db=env["xau_db"],
        abshodeh_db=env["abshodeh_db"],
        master_db=env["master_db"],
        origin_epoch=int(origin_epoch),
        use_llm=bool(use_llm),
    )
    params.update(extra)
    return run_live_cycle(**params)


def _walk_keys(obj, banned=("api_key", "apikey", "secret", "password", "authorization")):
    if isinstance(obj, dict):
        for k, v in obj.items():
            low = str(k).lower()
            if low != "secrets_logged":
                assert not any(b in low for b in banned), f"secret-like key in meta: {k}"
            _walk_keys(v, banned)
    elif isinstance(obj, (list, tuple)):
        for v in obj:
            _walk_keys(v, banned)


def test_train_smoke_bundle_and_meta(trained_base):
    summary = trained_base["train_summary"]
    assert summary["ok"] is True
    assert summary["smoke"] is True
    assert summary["engines"] == ["HERAT", "XAU", "ABSHODEH", "MASTER"]
    bundle_path = trained_base["bundle_path"]
    meta_path = trained_base["meta_path"]
    assert bundle_path.exists() and meta_path.exists()
    sha = hashlib.sha256(bundle_path.read_bytes()).hexdigest()
    assert sha == summary["bundle_sha256"]
    assert summary["bundle_bytes"] == bundle_path.stat().st_size

    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    assert meta["schema_version"] == "v33_bundle_meta/v1"
    assert meta["bundle_sha256"] == sha
    assert meta["cutoff_epoch"] == trained_base["cutoff"]
    assert meta["trained_at_utc"]
    assert meta["secrets_logged"] is False
    assert meta["validation"]["finite"] is True
    assert meta["validation"]["horizons"] == list(HORIZONS)
    assert meta["counts"]["master_meta"] is not None
    assert set(meta["desks"]) == {"HERAT", "XAU", "ABSHODEH"}
    _walk_keys(meta)

    bundle = pickle.loads(bundle_path.read_bytes())
    assert bundle["schema_version"] == "v33_bundle_v1"
    assert set(bundle["states"]) == {"HERAT", "XAU", "ABSHODEH", "MASTER"}
    assert bundle["states"]["MASTER"]["directional"]["model_name"] == "MASTER_C4_C8_SELECTIVE"
    model_files = {
        p.name for p in trained_base["models_dir"].iterdir() if p.is_file()
    }
    assert model_files == {"v33_bundle_latest.pkl", "v33_bundle_meta.json"}


def test_live_cycle_writes_all_dbs_and_latest_json(trained_base, tmp_path):
    env = _clone_env(trained_base, tmp_path)
    T = trained_base["T_live"]
    res = _run_cycle(env, origin_epoch=T, use_llm=False)
    assert res["ok"] is True
    assert res["dry_run"] is False
    assert res["origin_epoch"] == T
    assert res["latest_json_path"] is not None
    latest = Path(res["latest_json_path"])
    assert latest.exists()
    snap = json.loads(latest.read_text(encoding="utf-8"))
    assert snap["schema_version"] == "v33_master_latest/v1"
    assert snap["origin_epoch"] == T
    assert snap["origin_tehran"]
    assert snap["generated_at_utc"]
    for key in (
        "abshodeh_spot_toman", "herat_spot_toman", "xau_spot_usd",
        "xau_is_weekend_closed", "current_bubble_toman", "current_bubble_bps",
        "master_horizons", "desks", "scorecard", "llm_usage",
        "settlement_counts",
    ):
        assert key in snap, key
    assert snap["xau_is_weekend_closed"] is False
    assert float(snap["abshodeh_spot_toman"]) > 0
    assert float(snap["herat_spot_toman"]) > 0
    assert float(snap["xau_spot_usd"]) > 0
    assert math.isfinite(float(snap["current_bubble_bps"]))

    horizons = snap["master_horizons"]
    assert set(horizons.keys()) == {"30m", "60m", "120m", "240m"}
    for name, item in horizons.items():
        assert item["direction"] in ("UP", "DOWN", "ABSTAIN"), name
        for field in (
            "pred_log_bps", "pred_return_log_bps", "pred_price_toman",
            "q10_log_bps", "q50_log_bps", "q90_log_bps", "sigma_bps",
            "confidence",
        ):
            assert math.isfinite(float(item[field])), (name, field)
        assert float(item["pred_price_toman"]) > 0.0
        assert 0.0 <= float(item["confidence"]) <= 1.0

    desks = snap["desks"]
    assert set(desks.keys()) == {"HERAT", "XAU", "ABSHODEH"}
    for desk_key, desk in desks.items():
        assert float(desk["spot_price"]) > 0.0, desk_key
        assert desk["desk_head"]["health"] in ("OK", "WEEKEND_CLOSED")
        assert set(desk["pods"].keys()) == {"pod1", "pod2", "pod3", "pod4"}
        for pod_key, pod in desk["pods"].items():
            assert pod["health"] in ("OK", "WEEKEND_CLOSED"), (desk_key, pod_key)
            assert set(pod["horizons"].keys()) == {"30", "60", "120", "240"}
    assert snap["llm_usage"]["secrets_logged"] is False
    assert snap["llm_usage"]["total_calls_this_cycle"] == 0
    assert snap["llm_usage"]["model_id"] == contracts.V33_MASTER_LLM_MODEL_ID

    # Every one of the 4 V3.3 SQLite DBs was initialized + written.
    for key in ("HERAT", "XAU", "ABSHODEH"):
        conn = db_store.open_ro(env[f"{key.lower()}_db"])
        try:
            assert conn.execute(
                "SELECT COUNT(*) FROM decision_grid WHERE origin_epoch = ?", (T,)
            ).fetchone()[0] == 1
            for table in (
                "pod1_tech_signals", "pod2_pattern_signals",
                "pod3_news_signals", "pod4_time_signals",
            ):
                assert conn.execute(
                    f"SELECT COUNT(*) FROM {table} WHERE origin_epoch = ?", (T,)
                ).fetchone()[0] == 4
            brain_count = conn.execute(
                "SELECT COUNT(*) FROM desk_brain_signals WHERE origin_epoch = ?",
                (T,),
            ).fetchone()[0]
            assert brain_count >= 4
            assert str(conn.execute("PRAGMA integrity_check").fetchone()[0]).lower() == "ok"
        finally:
            conn.close()

    conn = db_store.open_ro(env["master_db"])
    try:
        assert conn.execute(
            "SELECT COUNT(*) FROM master_decision_grid WHERE origin_epoch = ?", (T,)
        ).fetchone()[0] == 1
        relay_rows = conn.execute(
            "SELECT desk_key, horizon_min, tier, is_fresh FROM desk_relay_signals "
            "WHERE master_origin_epoch = ?",
            (T,),
        ).fetchall()
        assert len(relay_rows) == 12
        assert {r["desk_key"] for r in relay_rows} == {"HERAT", "XAU", "ABSHODEH"}
        assert {r["tier"] for r in relay_rows} == {"B0_NUMERIC"}
        assert conn.execute(
            "SELECT COUNT(*) FROM master_brain_signals WHERE origin_epoch = ?", (T,)
        ).fetchone()[0] >= 4
        assert conn.execute(
            "SELECT COUNT(*) FROM master_brain_signals WHERE origin_epoch = ? "
            "AND model_name = 'M2_Causal_Cov_Identity'",
            (T,),
        ).fetchone()[0] == 4
        dir_rows = conn.execute(
            "SELECT horizon_min, direction, pred_price_toman, confidence "
            "FROM master_directional_signals WHERE origin_epoch = ?",
            (T,),
        ).fetchall()
        assert len(dir_rows) == 4
        assert {r["horizon_min"] for r in dir_rows} == set(HORIZONS)
        for r in dir_rows:
            assert r["direction"] in ("UP", "DOWN", "ABSTAIN")
            assert float(r["pred_price_toman"]) > 0.0
            assert 0.0 <= float(r["confidence"]) <= 1.0
        assert str(conn.execute("PRAGMA integrity_check").fetchone()[0]).lower() == "ok"
    finally:
        conn.close()


def test_xau_weekend_zero_llm_and_zero_relay(trained_base, tmp_path, monkeypatch):
    env = _clone_env(trained_base, tmp_path)
    T = trained_base["T_weekend"]
    seen: list[str] = []

    def _fake_call(**kwargs):
        content = str(kwargs.get("user_content") or "")
        if '"desk_key":"XAU"' in content:
            raise AssertionError("XAU LLM call must never happen on weekend")
        seen.append(content)
        raise RuntimeError("upstream down")

    monkeypatch.setattr(llm_router, "call_openrouter_json", _fake_call)
    monkeypatch.setattr(
        llm_router, "load_openrouter_api_key", lambda *a, **k: "fake-key"
    )
    res = _run_cycle(env, origin_epoch=T, use_llm=True)
    assert res["xau_is_weekend_closed"] is True
    assert res["snapshot"]["xau_is_weekend_closed"] is True
    assert res["desk_meta"]["XAU"]["llm"]["llm_calls"] == 0
    assert res["desk_meta"]["XAU"]["llm"]["used"] is False
    assert res["desks"]["XAU"]["desk_head"]["llm_calls"] == 0
    assert res["desks"]["XAU"]["desk_head"]["health"] == "WEEKEND_CLOSED"
    for pod in res["desks"]["XAU"]["pods"].values():
        assert pod["health"] == "WEEKEND_CLOSED"
    assert all('"desk_key":"XAU"' not in c for c in seen)
    assert res["llm_usage"]["desk_calls_this_cycle"]["XAU"] == 0

    conn = db_store.open_ro(env["master_db"])
    try:
        rows = conn.execute(
            "SELECT horizon_min, pred_simple_bps, pred_log_bps, is_fresh, "
            "is_weekend_closed, direction, desk_model_name FROM desk_relay_signals "
            "WHERE master_origin_epoch = ? AND desk_key = 'XAU'",
            (T,),
        ).fetchall()
        assert len(rows) == 4
        assert {int(r["horizon_min"]) for r in rows} == set(HORIZONS)
        for r in rows:
            assert float(r["pred_simple_bps"]) == 0.0
            assert float(r["pred_log_bps"]) == 0.0
            assert int(r["is_fresh"]) == 0
            assert int(r["is_weekend_closed"]) == 1
            assert r["direction"] == "WEEKEND_CLOSED"
            assert r["desk_model_name"] == "WEEKEND_CLOSED"
        mg = conn.execute(
            "SELECT xau_is_weekend_closed FROM master_decision_grid "
            "WHERE origin_epoch = ?",
            (T,),
        ).fetchone()
        assert mg is not None and int(mg[0]) == 1
    finally:
        conn.close()

    conn = db_store.open_ro(env["xau_db"])
    try:
        for table in (
            "pod1_tech_signals", "pod2_pattern_signals",
            "pod3_news_signals", "pod4_time_signals", "desk_brain_signals",
        ):
            rows = conn.execute(
                f"SELECT model_name, direction, pred_return_bps, payload_json "
                f"FROM {table} WHERE origin_epoch = ?",
                (T,),
            ).fetchall()
            assert len(rows) == 4, table
            for r in rows:
                assert r["model_name"] == "XAU_WEEKEND_CLOSED"
                assert r["direction"] == "FLAT"
                assert float(r["pred_return_bps"]) == 0.0
                assert json.loads(r["payload_json"])["is_weekend_closed"] == 1
    finally:
        conn.close()


def _append_future_bars(
    ohlcv_path: Path, world: dict, *, n_bars: int = 180
) -> np.ndarray:
    new_ep = (int(world["end"]) + 60 * np.arange(n_bars)).astype(np.int64)
    conn = sqlite3.connect(str(ohlcv_path))
    try:
        for j, code in enumerate(world["bars"].keys()):
            rng = np.random.default_rng(900 + j)
            last_px = float(world["closes"][code][-1])
            shocks = rng.normal(0.0, 1.0, n_bars)
            ext = last_px * np.exp(np.cumsum(shocks) / 1e4)
            b = _make_ohlc(new_ep, ext, rng)
            trade = rng.integers(2, 40, n_bars).astype(np.int64)
            buy = rng.integers(1, 20, n_bars).astype(np.int64)
            sell = rng.integers(1, 20, n_bars).astype(np.int64)
            rows = [
                (
                    code, int(b["bar_epoch"][i]),
                    float(b["open"][i]), float(b["high"][i]),
                    float(b["low"][i]), float(b["close"][i]),
                    int(b["tick_count"][i]), int(trade[i]),
                    int(buy[i]), int(sell[i]),
                )
                for i in range(n_bars)
            ]
            conn.executemany(
                "INSERT OR REPLACE INTO minute_bars VALUES (?,?,?,?,?,?,?,?,?,?)",
                rows,
            )
        conn.commit()
    finally:
        conn.close()
    return new_ep


def test_forward_maturity_settlement_updates_scorecard(trained_base, tmp_path):
    env = _clone_env(trained_base, tmp_path)
    T = trained_base["T_live"]
    res0 = _run_cycle(env, origin_epoch=T, use_llm=False)
    assert res0["ok"] is True
    assert Path(res0["latest_json_path"]).exists()

    conn = db_store.open_ro(env["master_db"])
    try:
        pre_total = int(
            conn.execute("SELECT COUNT(*) FROM master_settled_outcomes").fetchone()[0]
        )
        assert int(
            conn.execute(
                "SELECT COUNT(*) FROM master_settled_outcomes WHERE origin_epoch = ?",
                (T,),
            ).fetchone()[0]
        ) == 0
    finally:
        conn.close()
    assert pre_total == trained_base["seeded_outcomes"]

    _append_future_bars(env["ohlcv_db"], trained_base["world"], n_bars=180)
    settle_res = _run_cycle(
        env, origin_epoch=T, use_llm=False, settle_only=True
    )
    assert settle_res["ok"] is True
    assert settle_res["settle_only"] is True
    counts = settle_res["settlement_counts"]
    for key in ("HERAT", "XAU", "ABSHODEH", "MASTER"):
        assert int(counts[key]) >= 4, (key, counts)
    assert settle_res["latest_closed_bar_epoch"] >= T + 240 * 60

    conn = db_store.open_ro(env["master_db"])
    try:
        rows = conn.execute(
            "SELECT horizon_min, target_epoch, target_price_toman, "
            "is_price_valid, is_bubble_valid FROM master_settled_outcomes "
            "WHERE origin_epoch = ? ORDER BY horizon_min",
            (T,),
        ).fetchall()
        assert [int(r["horizon_min"]) for r in rows] == list(HORIZONS)
        for r in rows:
            assert r["target_epoch"] is not None
            assert float(r["target_price_toman"]) > 0.0
            assert int(r["is_price_valid"]) == 1
            assert int(r["is_bubble_valid"]) == 1
        post_total = int(
            conn.execute("SELECT COUNT(*) FROM master_settled_outcomes").fetchone()[0]
        )
        assert post_total >= pre_total + 4
    finally:
        conn.close()

    scorecard = settle_res["scorecard"]
    assert int(scorecard["n_settled"]) == post_total
    assert int(scorecard["n_dir_eval"]) == 4
    assert 0.0 <= float(scorecard["dir_hit_rate_recent"]) <= 1.0
    assert float(scorecard["mae_bps_recent"]) >= 0.0
    assert math.isfinite(float(scorecard["mae_bps_recent"]))
    for h in HORIZONS:
        assert str(h) in scorecard["by_horizon"]
    assert int(scorecard["by_horizon"]["30"]["n_settled"]) >= 1

    for key in ("HERAT", "XAU", "ABSHODEH"):
        desk_conn = db_store.open_ro(env[f"{key.lower()}_db"])
        try:
            n_rows = int(
                desk_conn.execute(
                    "SELECT COUNT(*) FROM settled_outcomes WHERE origin_epoch = ?",
                    (T,),
                ).fetchone()[0]
            )
            assert n_rows >= 4, (key, n_rows)
        finally:
            desk_conn.close()


def _build_master_test_inputs(base: dict, T: int):
    bundle, states = live_runner._load_bundle(base["bundle_path"])
    live = live_runner.load_live_data(
        T,
        ohlcv_db=base["ohlcv_db"],
        market_store_db=base["market_store_db"],
        news_db=base["news_db"],
        macro_db=base["macro_db"],
        yahoo_cache_dir=base["v33_dir"] / "cache",
    )
    desk_lives = live_runner.prepare_desk_live_data(live, T)
    herat = HeratDeskEngine.from_state(states["HERAT"]).predict_origin(
        T, states["HERAT"], desk_lives["HERAT"], None, use_llm=False
    )
    xau = XauDeskEngine.from_state(states["XAU"]).predict_origin(
        T, states["XAU"], desk_lives["XAU"], None, use_llm=False
    )
    abs_res = AbshodehDeskEngine.from_state(states["ABSHODEH"]).predict_origin(
        T, states["ABSHODEH"], desk_lives["ABSHODEH"], None, use_llm=False
    )
    return states, live, {"HERAT": herat, "XAU": xau, "ABSHODEH": abs_res}


def _mutate_future_desk_and_bars(
    desk_results: dict, live_data: dict, T: int
) -> tuple[dict, dict]:
    fut_results = copy.deepcopy(desk_results)
    fut_origin = int(T + 900)
    for _desk, res in fut_results.items():
        pod_signals = res.get("pod_signals")
        if isinstance(pod_signals, dict):
            for pod_key in ("pod1", "pod2", "pod3", "pod4"):
                rows = pod_signals.get(pod_key)
                if isinstance(rows, list) and rows:
                    extra = copy.deepcopy(rows[0])
                    extra.update(
                        {
                            "origin_epoch": fut_origin,
                            "expires_epoch": fut_origin + 3600,
                            "ttl_sec": 3600,
                            "model_name": "FUTURE_LEAK",
                            "pred_return_bps": 9999.0,
                            "pred_delta_toman": 999999.0,
                            "pred_delta_usd": 9999.0,
                            "sigma_bps": 9999.0,
                            "confidence": 1.0,
                        }
                    )
                    rows.append(extra)

    fut_live = copy.deepcopy(live_data)
    bars_coll = fut_live.get("bars") or {}
    fep = np.asarray([fut_origin + 60 * k for k in range(4)], dtype=np.int64)
    for _code, series in bars_coll.items():
        ep = np.asarray(series.get("bar_epoch", []), dtype=np.int64)
        close = np.asarray(series.get("close", []), dtype=np.float64)
        last_px = float(close[-1]) if close.size else 100.0
        ext_px = np.full(len(fep), last_px * 1.8, dtype=np.float64)
        series["bar_epoch"] = np.r_[ep, fep]
        for field, arr in (
            ("open", ext_px),
            ("high", ext_px * 1.01),
            ("low", ext_px * 0.99),
            ("close", ext_px),
        ):
            base_arr = np.asarray(series.get(field, close), dtype=np.float64)
            series[field] = np.r_[base_arr, arr]
        for field, default in (
            ("tick_count", 999),
            ("trade_count", 999),
            ("buy_count", 0),
            ("sell_count", 0),
        ):
            base_arr = np.asarray(
                series.get(field, np.zeros(len(ep), dtype=np.int64)),
                dtype=np.int64,
            )
            series[field] = np.r_[base_arr, np.full(len(fep), default, dtype=np.int64)]
    return fut_results, fut_live


def test_master_causality_deepseek_rejection_and_fail_open(
    trained_base, monkeypatch
):
    base = trained_base
    T = base["T_live"]
    states, live, desk_results = _build_master_test_inputs(base, T)
    master = MasterBrainEngine.from_state(states["MASTER"])

    ro = db_store.open_ro(base["v33_paths"]["MASTER"])
    try:
        base_res = master.predict_origin(T, desk_results, live, ro, use_llm=False)
    finally:
        ro.close()

    # Mutating future desk results and future bars (> T) must produce 0.0 diff.
    fut_results, fut_live = _mutate_future_desk_and_bars(desk_results, live, T)
    ro = db_store.open_ro(base["v33_paths"]["MASTER"])
    try:
        fut_res = master.predict_origin(T, fut_results, fut_live, ro, use_llm=False)
    finally:
        ro.close()
    assert desk_common.max_nested_diff(base_res["grid_row"], fut_res["grid_row"]) == 0.0
    for key in ("relay_rows", "signal_rows", "directional_rows"):
        assert desk_common.max_nested_diff(base_res[key], fut_res[key]) == 0.0, key
    assert desk_common.max_nested_diff(
        base_res["snapshot"]["master_horizons"],
        fut_res["snapshot"]["master_horizons"],
    ) == 0.0
    assert desk_common.max_nested_diff(
        base_res["snapshot"]["desks"], fut_res["snapshot"]["desks"]
    ) == 0.0
    assert desk_common.max_nested_diff(
        base_res["snapshot"]["scorecard"], fut_res["snapshot"]["scorecard"]
    ) == 0.0

    # DeepSeek must be rejected outright.
    assert contracts.V33_LLM_MODEL_ID == "openai/gpt-6-luna"
    assert "deepseek" not in contracts.V33_LLM_MODEL_ID.lower()
    ro = db_store.open_ro(base["v33_paths"]["MASTER"])
    try:
        with pytest.raises(ValueError):
            master.predict_origin(
                T,
                desk_results,
                live,
                ro,
                use_llm=True,
                api_key="fake-key",
                model_id="deepseek/deepseek-v4.1-flash-1214",
            )

        calls = {"n": 0}

        def _boom(**kwargs):
            calls["n"] += 1
            raise RuntimeError("upstream down")

        monkeypatch.setattr(llm_router, "call_gemini_json", _boom)
        monkeypatch.setattr(llm_router, "call_openrouter_json", _boom)
        monkeypatch.setattr(
            llm_router, "load_openrouter_api_key", lambda *a, **k: "fake-key"
        )
        fail_res = master.predict_origin(
            T, desk_results, live, ro, use_llm=True, api_key="fake-key"
        )
    finally:
        ro.close()

    assert calls["n"] == 2
    assert fail_res["llm"]["used"] is False
    assert "llm_call_exception" in (fail_res["llm"]["error"] or "")
    assert fail_res["snapshot"]["llm_usage"]["combo_b_active"] is False
    assert desk_common.max_nested_diff(
        base_res["signal_rows"], fail_res["signal_rows"]
    ) == 0.0
    assert desk_common.max_nested_diff(
        base_res["directional_rows"], fail_res["directional_rows"]
    ) == 0.0
    for h in ("30m", "60m", "120m", "240m"):
        base_h = base_res["snapshot"]["master_horizons"][h]
        fail_h = fail_res["snapshot"]["master_horizons"][h]
        for field in (
            "pred_log_bps", "pred_return_log_bps", "pred_price_toman",
            "pred_delta_toman", "q10_log_bps", "q50_log_bps", "q90_log_bps",
            "sigma_bps", "confidence", "direction",
        ):
            assert base_h[field] == fail_h[field], (h, field)
        assert desk_common.max_nested_diff(base_h["m2"], fail_h["m2"]) == 0.0
        assert desk_common.max_nested_diff(base_h["c4_c8"], fail_h["c4_c8"]) == 0.0
        assert not bool((fail_h.get("combo_b") or {}).get("active"))


def test_xau_ai_direct_authority_propagates_to_master_brain_and_relays(trained_base, tmp_path, monkeypatch):
    env = _clone_env(trained_base, tmp_path)
    T = int(trained_base["T_live"])
    base_res = _run_cycle(env, origin_epoch=T, use_llm=False)

    def _desk_and_master_llm(**kwargs):
        uc = str(kwargs.get("user_content") or "")
        if '"desk_key":"XAU"' in uc:
            return (
                {
                    "adjustments": {
                        "30": {"adj_bps": 12.0, "veto_neutral": False},
                        "60": {"adj_bps": 18.0, "veto_neutral": False},
                        "120": {"adj_bps": 20.0, "veto_neutral": False},
                        "240": {"adj_bps": 22.0, "veto_neutral": False},
                    },
                    "confidence_mult": 1.2,
                    "reason_fa": "تعدیل مستقیم صعودی میز اونس بر اساس تحلیل هوشمند اخبار.",
                },
                {"prompt_tokens": 400, "candidates_tokens": 90, "billed_cost_usd": 0.0002},
                None,
            )
        raise RuntimeError("only XAU LLM mocked here")

    monkeypatch.setattr(llm_router, "call_openrouter_json", _desk_and_master_llm)
    monkeypatch.setattr(llm_router, "load_openrouter_api_key", lambda *a, **k: "fake-key")

    ai_res = _run_cycle(env, origin_epoch=T, use_llm=True)
    xau_snap = ai_res["snapshot"]["desks"]["XAU"]
    assert xau_snap["desk_head"]["used_llm"] is True
    assert xau_snap["desk_head"]["tier"] == "DESK_HEAD_LIVE"
    assert "هوشمند اخبار" in xau_snap["desk_head"]["reason_fa"]
    assert xau_snap["desk_head"]["verdict"]["60"]["model_name"] == "XAU_DESK_COMBO_B"
    assert float(xau_snap["desk_head"]["verdict"]["60"]["pred_bps"]) != pytest.approx(
        float(base_res["snapshot"]["desks"]["XAU"]["desk_head"]["verdict"]["60"]["pred_bps"])
    )

    conn = db_store.open_ro(env["master_db"])
    try:
        xau_relay = conn.execute(
            "SELECT tier, desk_model_name, pred_simple_bps FROM desk_relay_signals "
            "WHERE master_origin_epoch = ? AND desk_key = 'XAU' AND horizon_min = 60 "
            "AND tier = 'DESK_HEAD_LIVE'",
            (T,),
        ).fetchone()
        assert xau_relay is not None
        assert xau_relay["tier"] == "DESK_HEAD_LIVE"
        assert xau_relay["desk_model_name"] == "XAU_DESK_COMBO_B"
    finally:
        conn.close()













