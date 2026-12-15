"""Institutional Macro + Technical XAUUSD Strategist (`models/gemini-4-neon`).

Pure Python stdlib module (runs identically in system `/usr/bin/python3` and venvs)
powering the Phase-4B `xau_cloud_news_pod`:
1. Free multi-source global data collectors:
   - TradingView global scanner (4-TF XAUUSD technicals + DXY, US10Y, US02Y,
     VIX, SPX, COMEX GC1!, GLD ETF, SILVER, plus 24/7 PAXGUSDT / XAUTUSDT).
   - Binance Futures (`PAXGUSDT` markPrice + perp funding rate).
   - OKX Spot (`XAUT-USDT` bid/ask/24h volume).
   - CFTC Disaggregated Gold COT API (Managed Money positioning, cached 12h).
   - Local TA shadow snapshot (`XAUUSD|15m` / `1h` BOS/CHoCH/zones/regime),
     macro economic calendar sidecar, and recent `news_intel.sqlite3` clusters.
2. Weekend-aware 24/7 tracking via gold-pegged tokens (`PAXG` + `XAUT`) and
   tokenized-vs-close weekend gap computation.
3. Event-driven + scheduled `models/gemini-4-neon` reasoning (`medium` on routine
   runs, `high` on HIGH news/calendar releases, hard daily cap 22 calls/day,
   routine runs deferred once the Gemini free-credit daily budget is spent).
4. Point-in-Time causal market impact tracking (`60m` / `4h` / `24h`) and pod
   snapshot builder (`build_xau_cloud_pod_snapshot`).
5. `deepseek/deepseek-v4.1-flash-1214` (`reasoning_effort="none"`, backed up
   fail-open by `anthropic/claude-haiku-5.5`) second-opinion auditor stored
   beside the Neon verdict with its own causal outcome ledger and agreement
   dampening.
"""

from __future__ import annotations

from datetime import datetime, timezone
import json
import math
import os
from pathlib import Path
import sqlite3
import time
from typing import Any, Mapping, Sequence
import urllib.error
import urllib.request

from core.market_intelligence.llm_router import (
    DEFAULT_GEMINI_DAILY_BUDGET_USD,
    OPENROUTER_CLAUDE_HAIKU_MODEL_ID,
    OPENROUTER_DEEPSEEK_MODEL_ID,
    call_openrouter_json,
    get_gemini_daily_spend_usd,
    load_openrouter_api_key,
)
from core.market_intelligence.news_intel import (
    DEFAULT_MACRO_SIDECAR,
    DEFAULT_NEWS_DB,
    DEFAULT_NEWS_ENV_PATH,
    DEFAULT_OHLCV_DB,
    DEFAULT_POD_OUTPUT_DIR,
    DEFAULT_ROLLUP_BAR_SEC,
    EVENT_THEMES,
    NewsIntelStore,
    POD_HORIZONS,
    USER_AGENT,
    compute_theme_sensitivity_table,
    infer_event_theme,
    load_gemini_api_key,
)

DEFAULT_TA_SHADOW_SNAPSHOT = Path(
    "/srv/trading-bot/market-data/research-models/ta-lab-shadow/ta_shadow_latest_snapshot.json"
)
DEFAULT_XAU_LATEST_JSON = DEFAULT_POD_OUTPUT_DIR / "xau_strategist_latest.json"

XAU_NEON_MODEL_ID = "models/gemini-4-neon"
XAU_NEON_ENDPOINT = (
    f"https://generativelanguage.googleapis.com/v1beta/{XAU_NEON_MODEL_ID}:generateContent"
)
XAU_NEON_DAILY_CAP = 22
XAU_NEON_HOURLY_CAP = 6
XAU_WEEKDAY_INTERVAL_SEC = 5400
XAU_WEEKEND_INTERVAL_SEC = 10800
XAU_EVENT_COOLDOWN_SEC = 2700
XAU_FRESHNESS_SEC = 4 * 3600
XAU_COT_CACHE_SEC = 12 * 3600
XAU_HTTP_TIMEOUT_SEC = 9
XAU_NEON_TIMEOUT_SEC = 75

XAU_OUTCOME_HORIZONS: tuple[tuple[int, str], ...] = (
    (3600, "60m"),
    (14400, "4h"),
    (86400, "24h"),
)
XAU_OUTCOME_SYMBOLS: tuple[str, ...] = (
    "XAUUSD",
    "ABSHODEH_PAPER_TOMORROW",
)
XAU_OUTCOME_NO_EFFECT_BPS: dict[str, float] = {
    "XAUUSD": 12.0,
    "ABSHODEH_PAPER_TOMORROW": 25.0,
}
#: Horizon-aware dead-bands (live n=42: a flat 12 bps band produced 0/16
#: NEUTRAL hits on 4h XAUUSD and 0/11 on 24h). ``XAU_OUTCOME_NO_EFFECT_BPS``
#: stays as the per-symbol fallback when a horizon label is unknown.
XAU_OUTCOME_NO_EFFECT_BPS_BY_HORIZON: dict[str, dict[str, float]] = {
    "XAUUSD": {"60m": 12.0, "4h": 25.0, "24h": 45.0},
    "ABSHODEH_PAPER_TOMORROW": {"60m": 25.0, "4h": 45.0, "24h": 80.0},
}

# Phase-4F Priority-2 calibration: shrink emitted move magnitudes per verdict and
# halve the news shock band every 90 minutes of staleness.
XAU_VERDICT_MOVE_SCALE: dict[str, float] = {
    "FRESH_CATALYST": 0.72,
    "WEEKEND_GAP_RISK": 0.65,
    "PARTIALLY_PRICED_IN": 0.50,
    "PRICED_IN_REVERSAL_RISK": 0.40,
    "RANGE_WAIT": 0.30,
}
XAU_SHOCK_HALF_LIFE_SEC = 5400.0

# Prompt-side compaction keys (token optimisation, zero analytical loss).
TV_PROMPT_DXY_TICKER = "TVC:DXY"
TV_PROMPT_XAU_TICKER = "OANDA:XAUUSD"
TV_PROMPT_DXY_KEYS: tuple[str, ...] = (
    "close",
    "chg_1d_pct",
    "chg_1h_pct",
    "chg_4h_pct",
    "rsi_1h",
    "rsi_4h",
    "rsi_1d",
    "rec_1h",
    "rec_4h",
    "ema50_1h",
    "ema200_1h",
    "adx_1h",
)
TV_PROMPT_COMPACT_KEYS: tuple[str, ...] = (
    "close",
    "chg_1d_pct",
    "chg_1h_pct",
    "chg_4h_pct",
    "rsi_1h",
    "rec_1h",
)
TV_PROMPT_MACRO_TICKERS: tuple[str, ...] = (
    "TVC:US10Y",
    "TVC:US02Y",
    "TVC:VIX",
    "SP:SPX",
    "COMEX:GC1!",
    "AMEX:GLD",
    "TVC:SILVER",
)
TV_PROMPT_REDUNDANT_TOKEN_TICKERS: tuple[str, ...] = (
    "BINANCE:PAXGUSDT",
    "OKX:XAUTUSDT",
    "BYBIT:XAUTUSDT",
    "BITFINEX:XAUTUSD",
)
TV_DERIVED_KEYS: tuple[str, ...] = (
    "comex_basis_usd",
    "gold_silver_ratio",
    "yield_curve_2s10s",
    "tokenized_gold_composite",
    "tokenized_vs_spot_gap_bps",
)

TV_SCAN_URL = "https://scanner.tradingview.com/global/scan"
TV_TICKERS: tuple[str, ...] = (
    "OANDA:XAUUSD",
    "TVC:DXY",
    "TVC:US10Y",
    "TVC:US02Y",
    "TVC:VIX",
    "SP:SPX",
    "COMEX:GC1!",
    "AMEX:GLD",
    "TVC:SILVER",
    "BINANCE:PAXGUSDT",
    "OKX:XAUTUSDT",
    "BYBIT:XAUTUSDT",
    "BITFINEX:XAUTUSD",
)
TV_COLUMNS: tuple[str, ...] = (
    "close",
    "change",
    "change|60",
    "change|240",
    "RSI|15",
    "RSI|60",
    "RSI|240",
    "RSI",
    "Recommend.All|15",
    "Recommend.All|60",
    "Recommend.All|240",
    "Recommend.All",
    "ADX|60",
    "ATR|60",
    "EMA20|60",
    "EMA50|60",
    "EMA200|60",
    "EMA50|240",
    "EMA200|240",
    "MACD.macd|60",
    "MACD.signal|60",
    "Pivot.M.Classic.S1",
    "Pivot.M.Classic.Middle",
    "Pivot.M.Classic.R1",
)

BINANCE_PAXG_PERP_URL = "https://fapi.binance.com/fapi/v1/premiumIndex?symbol=PAXGUSDT"
OKX_XAUT_SPOT_URL = "https://www.okx.com/api/v5/market/ticker?instId=XAUT-USDT"
CFTC_GOLD_COT_URL = (
    "https://publicreporting.cftc.gov/resource/72hh-3qpy.json"
    "?cftc_contract_market_code=088691"
    "&$order=report_date_as_yyyy_mm_dd%20DESC&$limit=2"
)


def _utc_iso(epoch: int | float) -> str:
    return datetime.fromtimestamp(int(epoch), tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _clip(value: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, float(value)))


def _safe_float(value: Any, default: float = 0.0) -> float:
    try:
        v = float(value)
        return v if math.isfinite(v) else default
    except (TypeError, ValueError):
        return default


def _opt_round(value: Any, digits: int = 2) -> float | None:
    try:
        v = float(value)
        return round(v, digits) if math.isfinite(v) else None
    except (TypeError, ValueError):
        return None


def is_global_xau_weekend(epoch: int | float) -> bool:
    """True when global COMEX/OTC spot gold is closed (Fri 22:00 - Sun 22:00 UTC)."""

    dt = datetime.fromtimestamp(int(epoch), tz=timezone.utc)
    wd = dt.weekday()  # Mon=0 .. Sun=6
    if wd == 4 and dt.hour >= 22:
        return True
    if wd == 5:
        return True
    if wd == 6 and dt.hour < 22:
        return True
    return False


def _compact_tv_for_prompt(tv_data: Mapping[str, Any]) -> dict[str, Any]:
    """Compress the TradingView payload to the tokens the Neon strategist needs.

    * ``OANDA:XAUUSD`` keeps ALL of its multi-timeframe indicator keys.
    * ``TVC:DXY`` keeps its medium/macro subset.
    * Other macro drivers keep a compact 6-field subset (``None`` dropped).
    * Redundant 24/7 tokenized tickers are dropped because
      ``derived.tokenized_gold_composite`` / ``derived.tokenized_vs_spot_gap_bps``,
      ``binance_paxg_perp`` and ``okx_xaut_spot`` already carry them.
    """

    if not isinstance(tv_data, Mapping):
        return {}

    out: dict[str, Any] = {}
    if "status" in tv_data:
        out["status"] = tv_data.get("status")

    derived = tv_data.get("derived")
    if isinstance(derived, Mapping):
        out["derived"] = {key: derived.get(key) for key in TV_DERIVED_KEYS}

    tickers_in = tv_data.get("tickers")
    tickers_out: dict[str, dict[str, Any]] = {}
    if isinstance(tickers_in, Mapping):
        for symbol, payload in tickers_in.items():
            sym = str(symbol)
            if sym in TV_PROMPT_REDUNDANT_TOKEN_TICKERS:
                continue
            if not isinstance(payload, Mapping):
                continue
            if sym == TV_PROMPT_XAU_TICKER:
                tickers_out[sym] = dict(payload)
                continue
            if sym == TV_PROMPT_DXY_TICKER:
                keys = TV_PROMPT_DXY_KEYS
            else:
                keys = TV_PROMPT_COMPACT_KEYS
            tickers_out[sym] = {
                key: payload[key] for key in keys if payload.get(key) is not None
            }
    out["tickers"] = tickers_out
    return out


def _calibrate_shock_multiplier(
    raw_mult: float,
    *,
    trigger_reason: str,
    priced_in_verdict: str,
    volatility_risk: float,
    xau_chg_1h_pct: float | None = None,
    weekend_gap_bps: float | None = None,
    vix: float | None = None,
) -> float:
    """Discretize + dampen the model's raw shock multiplier deterministically.

    A ``1.30`` band is reserved for genuinely breaking events (Tier-1 news,
    ``|chg_1h| >= 0.9%``, ``|weekend gap| >= 45bps`` or ``VIX >= 28``); routine
    or already priced-in context collapses back to ``1.0``/``1.15``.
    """

    base = 1.30 if raw_mult >= 1.22 else (1.15 if raw_mult >= 1.08 else 1.0)
    is_event = str(trigger_reason).startswith("EVENT_DRIVEN_")
    verdict = str(priced_in_verdict or "RANGE_WAIT").upper()
    chg1h = abs(_safe_float(xau_chg_1h_pct, 0.0))
    wkgap = abs(_safe_float(weekend_gap_bps, 0.0))
    vix_val = _safe_float(vix, 0.0)

    if verdict == "RANGE_WAIT" and not is_event:
        return 1.0
    if base >= 1.29 and not (
        is_event or chg1h >= 0.9 or wkgap >= 45.0 or vix_val >= 28.0
    ):
        base = 1.15
    if (
        base > 1.0
        and not is_event
        and verdict != "FRESH_CATALYST"
        and volatility_risk < 0.78
        and chg1h < 0.5
        and wkgap < 35.0
    ):
        base = 1.0
    return round(base, 2)


def init_xau_strategist_schema(db_path: Path | str = DEFAULT_NEWS_DB) -> None:
    """Ensure Phase-4B Neon XAU strategist tables exist in `news_intel.sqlite3`."""

    NewsIntelStore(db_path)  # Ensures base WAL database & core tables exist
    conn = sqlite3.connect(str(db_path), timeout=30.0)
    try:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS xau_strategist_analyses (
                analysis_id INTEGER PRIMARY KEY AUTOINCREMENT,
                ts_epoch INTEGER NOT NULL,
                trigger_reason TEXT NOT NULL,
                model_id TEXT NOT NULL,
                thinking_level TEXT NOT NULL,
                anchor_mode TEXT NOT NULL,
                spot_xau_usd REAL,
                tokenized_gold_usd REAL,
                weekend_gap_bps REAL,
                bias_60m TEXT NOT NULL,
                bias_240m TEXT NOT NULL,
                bias_24h TEXT NOT NULL,
                expected_move_bps_60m REAL NOT NULL,
                expected_move_bps_240m REAL NOT NULL,
                expected_move_bps_24h REAL NOT NULL,
                prob_up REAL NOT NULL,
                prob_down REAL NOT NULL,
                prob_range REAL NOT NULL,
                confidence REAL NOT NULL,
                volatility_risk REAL NOT NULL,
                shock_band_multiplier REAL NOT NULL,
                priced_in_verdict TEXT NOT NULL,
                key_support_usd REAL,
                key_resistance_usd REAL,
                invalidation_usd REAL,
                headline_fa TEXT NOT NULL,
                reasoning_fa TEXT NOT NULL,
                context_json TEXT NOT NULL,
                raw_response_json TEXT NOT NULL,
                telegram_sent_epoch INTEGER,
                telegram_message_id TEXT
            );

            CREATE INDEX IF NOT EXISTS idx_xau_strat_ts
                ON xau_strategist_analyses(ts_epoch DESC);

            CREATE TABLE IF NOT EXISTS xau_strategist_outcomes (
                outcome_id INTEGER PRIMARY KEY AUTOINCREMENT,
                analysis_id INTEGER NOT NULL,
                symbol TEXT NOT NULL,
                horizon_sec INTEGER NOT NULL,
                horizon_label TEXT NOT NULL,
                origin_epoch INTEGER NOT NULL,
                origin_bar_epoch INTEGER,
                origin_price REAL,
                target_epoch INTEGER NOT NULL,
                target_bar_epoch INTEGER,
                target_price REAL,
                return_bps REAL,
                actual_outcome TEXT NOT NULL DEFAULT 'PENDING',
                predicted_bias TEXT NOT NULL,
                ai_hit INTEGER,
                settled_epoch INTEGER,
                UNIQUE(analysis_id, symbol, horizon_sec)
            );

            CREATE INDEX IF NOT EXISTS idx_xau_outcomes_pending
                ON xau_strategist_outcomes(actual_outcome, target_epoch);

            CREATE TABLE IF NOT EXISTS xau_cot_cache (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                fetched_epoch INTEGER NOT NULL,
                report_date TEXT NOT NULL,
                open_interest REAL,
                mm_long REAL,
                mm_short REAL,
                mm_net REAL,
                mm_net_pct_oi REAL,
                raw_json TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS xau_second_opinions (
                opinion_id INTEGER PRIMARY KEY AUTOINCREMENT,
                analysis_id INTEGER NOT NULL,
                ts_epoch INTEGER NOT NULL,
                model_id TEXT NOT NULL,
                second_bias_60m TEXT NOT NULL,
                second_bias_240m TEXT NOT NULL,
                second_expected_move_bps_60m REAL,
                second_expected_move_bps_240m REAL,
                agreement_state TEXT NOT NULL,
                second_confidence REAL,
                conflict_note_fa TEXT,
                key_risk_fa TEXT,
                latency_ms INTEGER,
                raw_response_json TEXT
            );

            CREATE INDEX IF NOT EXISTS idx_xau_second_opinions_analysis
                ON xau_second_opinions(analysis_id);

            CREATE TABLE IF NOT EXISTS xau_second_opinion_outcomes (
                outcome_id INTEGER PRIMARY KEY AUTOINCREMENT,
                opinion_id INTEGER NOT NULL,
                analysis_id INTEGER NOT NULL,
                symbol TEXT NOT NULL,
                horizon_sec INTEGER NOT NULL,
                horizon_label TEXT NOT NULL,
                origin_epoch INTEGER NOT NULL,
                origin_bar_epoch INTEGER,
                origin_price REAL,
                target_epoch INTEGER NOT NULL,
                target_bar_epoch INTEGER,
                target_price REAL,
                return_bps REAL,
                actual_outcome TEXT NOT NULL,
                predicted_bias TEXT NOT NULL,
                agreement_state TEXT NOT NULL,
                ai_hit INTEGER,
                settled_epoch INTEGER,
                UNIQUE(opinion_id, symbol, horizon_sec)
            );

            CREATE INDEX IF NOT EXISTS idx_xau_second_outcomes_pending
                ON xau_second_opinion_outcomes(actual_outcome, target_epoch);
            """
        )
        conn.commit()
    finally:
        conn.close()


def fetch_tradingview_xau_macro(
    *, timeout_sec: int = XAU_HTTP_TIMEOUT_SEC
) -> dict[str, Any]:
    """Fetch 4-TF XAUUSD technicals, macro drivers, and 24/7 gold tokens from TradingView."""

    body = json.dumps(
        {"symbols": {"tickers": list(TV_TICKERS)}, "columns": list(TV_COLUMNS)}
    ).encode("utf-8")
    req = urllib.request.Request(
        TV_SCAN_URL,
        data=body,
        headers={
            "User-Agent": USER_AGENT,
            "Content-Type": "application/json",
            "Accept": "application/json",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout_sec) as resp:
            payload = json.loads(resp.read(1_000_000).decode("utf-8", errors="replace"))
    except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError) as exc:
        return {"status": "ERROR", "error": f"{type(exc).__name__}: {str(exc)[:120]}"}

    tickers: dict[str, dict[str, Any]] = {}
    for row in payload.get("data") or []:
        if not isinstance(row, dict):
            continue
        sym = str(row.get("s") or "")
        vals = row.get("d") or []
        if not sym or not isinstance(vals, list):
            continue
        col_map = {
            TV_COLUMNS[idx]: vals[idx]
            for idx in range(min(len(TV_COLUMNS), len(vals)))
        }
        tickers[sym] = {
            "close": _opt_round(col_map.get("close"), 3),
            "chg_1d_pct": _opt_round(col_map.get("change"), 3),
            "chg_1h_pct": _opt_round(col_map.get("change|60"), 3),
            "chg_4h_pct": _opt_round(col_map.get("change|240"), 3),
            "rsi_15m": _opt_round(col_map.get("RSI|15"), 1),
            "rsi_1h": _opt_round(col_map.get("RSI|60"), 1),
            "rsi_4h": _opt_round(col_map.get("RSI|240"), 1),
            "rsi_1d": _opt_round(col_map.get("RSI"), 1),
            "rec_15m": _opt_round(col_map.get("Recommend.All|15"), 2),
            "rec_1h": _opt_round(col_map.get("Recommend.All|60"), 2),
            "rec_4h": _opt_round(col_map.get("Recommend.All|240"), 2),
            "rec_1d": _opt_round(col_map.get("Recommend.All"), 2),
            "adx_1h": _opt_round(col_map.get("ADX|60"), 1),
            "atr_1h": _opt_round(col_map.get("ATR|60"), 2),
            "ema20_1h": _opt_round(col_map.get("EMA20|60"), 2),
            "ema50_1h": _opt_round(col_map.get("EMA50|60"), 2),
            "ema200_1h": _opt_round(col_map.get("EMA200|60"), 2),
            "ema50_4h": _opt_round(col_map.get("EMA50|240"), 2),
            "ema200_4h": _opt_round(col_map.get("EMA200|240"), 2),
            "macd_1h": _opt_round(col_map.get("MACD.macd|60"), 2),
            "macd_sig_1h": _opt_round(col_map.get("MACD.signal|60"), 2),
            "pivot_s1": _opt_round(col_map.get("Pivot.M.Classic.S1"), 2),
            "pivot_mid": _opt_round(col_map.get("Pivot.M.Classic.Middle"), 2),
            "pivot_r1": _opt_round(col_map.get("Pivot.M.Classic.R1"), 2),
        }

    xau_close = _safe_float((tickers.get("OANDA:XAUUSD") or {}).get("close"), 0.0)
    gc_close = _safe_float((tickers.get("COMEX:GC1!") or {}).get("close"), 0.0)
    silver_close = _safe_float((tickers.get("TVC:SILVER") or {}).get("close"), 0.0)
    us10y = _safe_float((tickers.get("TVC:US10Y") or {}).get("close"), 0.0)
    us02y = _safe_float((tickers.get("TVC:US02Y") or {}).get("close"), 0.0)

    token_prices = [
        _safe_float((tickers.get(tk) or {}).get("close"), 0.0)
        for tk in ("BINANCE:PAXGUSDT", "OKX:XAUTUSDT", "BYBIT:XAUTUSDT", "BITFINEX:XAUTUSD")
    ]
    valid_tokens = sorted(p for p in token_prices if p > 500.0)
    tokenized_gold = (
        round(valid_tokens[len(valid_tokens) // 2], 2) if valid_tokens else None
    )
    weekend_gap_bps = (
        round((tokenized_gold - xau_close) / xau_close * 10000.0, 1)
        if tokenized_gold and xau_close > 500.0
        else None
    )
    return {
        "status": "OK" if tickers else "EMPTY",
        "tickers": tickers,
        "derived": {
            "comex_basis_usd": (
                round(gc_close - xau_close, 2) if gc_close > 0 and xau_close > 0 else None
            ),
            "gold_silver_ratio": (
                round(xau_close / silver_close, 2)
                if xau_close > 0 and silver_close > 0
                else None
            ),
            "yield_curve_2s10s": (
                round(us10y - us02y, 3) if us10y > 0 and us02y > 0 else None
            ),
            "tokenized_gold_composite": tokenized_gold,
            "tokenized_vs_spot_gap_bps": weekend_gap_bps,
        },
    }


def fetch_binance_paxg_perp(*, timeout_sec: int = XAU_HTTP_TIMEOUT_SEC) -> dict[str, Any]:
    """Fetch 24/7 PAXGUSDT perpetual mark price & funding rate from Binance."""

    req = urllib.request.Request(
        BINANCE_PAXG_PERP_URL, headers={"User-Agent": USER_AGENT}, method="GET"
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout_sec) as resp:
            d = json.loads(resp.read(64_000).decode("utf-8", errors="replace"))
        return {
            "status": "OK",
            "mark_price": _opt_round(d.get("markPrice"), 2),
            "index_price": _opt_round(d.get("indexPrice"), 2),
            "funding_rate_8h_bps": (
                round(_safe_float(d.get("lastFundingRate")) * 10000.0, 2)
                if d.get("lastFundingRate") is not None
                else None
            ),
        }
    except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError) as exc:
        return {"status": "ERROR", "error": f"{type(exc).__name__}: {str(exc)[:100]}"}


def fetch_okx_xaut_spot(*, timeout_sec: int = XAU_HTTP_TIMEOUT_SEC) -> dict[str, Any]:
    """Fetch 24/7 XAUT-USDT spot ticker from OKX."""

    req = urllib.request.Request(
        OKX_XAUT_SPOT_URL, headers={"User-Agent": USER_AGENT}, method="GET"
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout_sec) as resp:
            j = json.loads(resp.read(64_000).decode("utf-8", errors="replace"))
        rows = j.get("data") or []
        d = rows[0] if rows and isinstance(rows[0], dict) else {}
        return {
            "status": "OK" if d else "EMPTY",
            "last": _opt_round(d.get("last"), 2),
            "bid": _opt_round(d.get("bidPx"), 2),
            "ask": _opt_round(d.get("askPx"), 2),
            "vol_usd_24h": _opt_round(d.get("volCcy24h"), 0),
        }
    except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError) as exc:
        return {"status": "ERROR", "error": f"{type(exc).__name__}: {str(exc)[:100]}"}


def fetch_cftc_gold_cot_cached(
    db_path: Path | str = DEFAULT_NEWS_DB,
    *,
    now_epoch: int,
    timeout_sec: int = XAU_HTTP_TIMEOUT_SEC,
) -> dict[str, Any]:
    """Read or refresh CFTC Gold Disaggregated Managed Money COT (12h cache)."""

    init_xau_strategist_schema(db_path)
    conn = sqlite3.connect(str(db_path), timeout=30.0)
    conn.row_factory = sqlite3.Row
    try:
        cached = conn.execute("SELECT * FROM xau_cot_cache WHERE id = 1").fetchone()
        if cached is not None and (now_epoch - int(cached["fetched_epoch"])) < XAU_COT_CACHE_SEC:
            return {
                "status": "CACHED",
                "report_date": str(cached["report_date"]),
                "open_interest": cached["open_interest"],
                "mm_long": cached["mm_long"],
                "mm_short": cached["mm_short"],
                "mm_net": cached["mm_net"],
                "mm_net_pct_oi": cached["mm_net_pct_oi"],
            }
    finally:
        conn.close()

    req = urllib.request.Request(
        CFTC_GOLD_COT_URL, headers={"User-Agent": USER_AGENT}, method="GET"
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout_sec) as resp:
            rows = json.loads(resp.read(256_000).decode("utf-8", errors="replace"))
        if not isinstance(rows, list) or not rows:
            raise ValueError("empty COT response")
        c0 = rows[0]
        oi = _safe_float(c0.get("open_interest_all"), 0.0)
        mm_long = _safe_float(c0.get("m_money_positions_long_all"), 0.0)
        mm_short = _safe_float(c0.get("m_money_positions_short_all"), 0.0)
        mm_net = mm_long - mm_short
        mm_pct = round(100.0 * mm_net / oi, 2) if oi > 0.0 else 0.0
        report_date = str(c0.get("report_date_as_yyyy_mm_dd") or "")[:10]

        conn = sqlite3.connect(str(db_path), timeout=30.0)
        try:
            conn.execute(
                """
                INSERT OR REPLACE INTO xau_cot_cache (
                    id, fetched_epoch, report_date, open_interest,
                    mm_long, mm_short, mm_net, mm_net_pct_oi, raw_json
                ) VALUES (1, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    now_epoch,
                    report_date,
                    oi,
                    mm_long,
                    mm_short,
                    mm_net,
                    mm_pct,
                    json.dumps(c0, ensure_ascii=False),
                ),
            )
            conn.commit()
        finally:
            conn.close()
        return {
            "status": "FRESH",
            "report_date": report_date,
            "open_interest": oi,
            "mm_long": mm_long,
            "mm_short": mm_short,
            "mm_net": mm_net,
            "mm_net_pct_oi": mm_pct,
        }
    except (
        urllib.error.URLError,
        TimeoutError,
        OSError,
        json.JSONDecodeError,
        ValueError,
    ) as exc:
        if cached is not None:
            return {
                "status": "STALE_CACHE",
                "report_date": str(cached["report_date"]),
                "open_interest": cached["open_interest"],
                "mm_long": cached["mm_long"],
                "mm_short": cached["mm_short"],
                "mm_net": cached["mm_net"],
                "mm_net_pct_oi": cached["mm_net_pct_oi"],
            }
        return {"status": "ERROR", "error": f"{type(exc).__name__}: {str(exc)[:100]}"}


def load_local_xau_ta_and_calendar(
    *,
    ta_snapshot_path: Path | str = DEFAULT_TA_SHADOW_SNAPSHOT,
    sidecar_path: Path | str = DEFAULT_MACRO_SIDECAR,
    news_db_path: Path | str = DEFAULT_NEWS_DB,
    now_epoch: int,
) -> dict[str, Any]:
    """Gather local XAUUSD structural S/R, macro calendar, and top global news."""

    local_ta: dict[str, Any] = {}
    ta_p = Path(ta_snapshot_path)
    if ta_p.exists():
        try:
            snap = json.loads(ta_p.read_text(encoding="utf-8"))
            assets = snap.get("assets") or {}
            for key in ("XAUUSD|15m", "XAUUSD|1h"):
                block = assets.get(key)
                if not isinstance(block, dict):
                    continue
                local_ta[key] = {
                    "close": _opt_round(block.get("latest_close"), 2),
                    "regime": block.get("regime"),
                    "rsi_14": _opt_round(block.get("rsi_14"), 1),
                    "trend_state": block.get("trend_state"),
                    "last_bos": block.get("last_bos"),
                    "last_choch": block.get("last_choch"),
                    "nearest_supports": [
                        _opt_round(z.get("level"), 2)
                        for z in (block.get("support_zones") or [])[:3]
                        if isinstance(z, dict)
                    ],
                    "nearest_resistances": [
                        _opt_round(z.get("level"), 2)
                        for z in (block.get("resistance_zones") or [])[:3]
                        if isinstance(z, dict)
                    ],
                }
        except (OSError, json.JSONDecodeError):
            pass

    calendar_events: list[dict[str, Any]] = []
    cal_p = Path(sidecar_path)
    if cal_p.exists():
        try:
            cal = json.loads(cal_p.read_text(encoding="utf-8"))
            seen_ids: set[str] = set()
            for bucket in (
                cal.get("spotlight_events") or [],
                (cal.get("calendar") or {}).get("events") or [],
            ):
                if not isinstance(bucket, list):
                    continue
                for ev in bucket:
                    if not isinstance(ev, dict):
                        continue
                    eid = str(ev.get("event_id") or "")
                    imp = str(ev.get("importance") or "").upper()
                    ep = int(_safe_float(ev.get("event_epoch"), 0))
                    if not eid or eid in seen_ids or imp != "HIGH" or ep <= 0:
                        continue
                    if -4 * 3600 <= (ep - now_epoch) <= 12 * 3600:
                        seen_ids.add(eid)
                        calendar_events.append(
                            {
                                "event_id": eid,
                                "country": ev.get("country"),
                                "title": ev.get("title_en") or ev.get("title_fa"),
                                "mins_from_now": round((ep - now_epoch) / 60.0, 1),
                                "actual": ev.get("actual"),
                                "forecast": ev.get("forecast"),
                                "previous": ev.get("previous"),
                            }
                        )
        except (OSError, json.JSONDecodeError):
            pass

    recent_news: list[dict[str, Any]] = []
    habituated_themes: list[dict[str, Any]] = []
    prev_verdict: dict[str, Any] | None = None
    db_p = Path(news_db_path)
    if db_p.exists():
        try:
            conn = sqlite3.connect(f"file:{db_p}?mode=ro", uri=True)
            conn.row_factory = sqlite3.Row
            theme_stats = compute_theme_sensitivity_table(conn, as_of_epoch=now_epoch)
            habituated_themes = [
                {
                    "theme": row["event_theme"],
                    "no_effect_rate": row["no_effect_rate"],
                    "sensitivity": row["market_sensitivity"],
                }
                for row in theme_stats.values()
                if row["is_habituated"]
            ]
            cluster_cols = {
                str(r[1])
                for r in conn.execute("PRAGMA table_info(news_clusters)").fetchall()
            }
            dedup_sql = (
                " AND c.canonical_cluster_id IS NULL "
                "AND COALESCE(c.novelty, 'NEW_CATALYST') NOT IN ('DUPLICATE_REHASH', 'PRICE_RECAP_ONLY')"
                if ("canonical_cluster_id" in cluster_cols and "novelty" in cluster_cols)
                else ""
            )
            rows = conn.execute(
                f"""
                SELECT c.domain, c.published_epoch, c.canonical_title,
                       a.relevance, a.category, a.xau_direction,
                       a.impact_magnitude, a.volatility_risk, a.summary_fa
                FROM news_clusters c
                JOIN news_analyses a ON a.cluster_id = c.cluster_id
                WHERE (
                        (a.relevance = 'HIGH' AND c.published_epoch >= ?)
                        OR (a.relevance = 'MEDIUM' AND c.published_epoch >= ?)
                      )
                  AND (c.domain = 'GLOBAL' OR a.category IN ('GEOPOLITICS', 'FED_MACRO'))
                  {dedup_sql}
                ORDER BY CASE WHEN a.relevance = 'HIGH' THEN 0 ELSE 1 END,
                         a.impact_magnitude DESC, c.published_epoch DESC
                LIMIT 5
                """,
                (now_epoch - 12 * 3600, now_epoch - 6 * 3600),
            ).fetchall()
            for r in rows:
                title_s = str(r["canonical_title"] or "")
                news_item: dict[str, Any] = {
                    "age_min": round(max(0, now_epoch - int(r["published_epoch"])) / 60.0, 1),
                    "relevance": str(r["relevance"]),
                    "category": str(r["category"]),
                    "xau_dir": str(r["xau_direction"]),
                    "imp": round(float(r["impact_magnitude"]), 2),
                    "title": title_s[:120],
                }
                # `summary_fa` is redundant for long self-describing headlines.
                if len(title_s) < 35:
                    news_item["summary_fa"] = str(r["summary_fa"])[:180]
                recent_news.append(news_item)
            prev_row = conn.execute(
                """
                SELECT ts_epoch, bias_240m, priced_in_verdict, spot_xau_usd, reasoning_fa
                FROM xau_strategist_analyses
                ORDER BY ts_epoch DESC
                LIMIT 1
                """
            ).fetchone()
            if prev_row is not None:
                prev_verdict = {
                    "age_min": round(max(0, now_epoch - int(prev_row["ts_epoch"])) / 60.0, 1),
                    "bias_240m": str(prev_row["bias_240m"]),
                    "priced_in_verdict": str(prev_row["priced_in_verdict"]),
                    "spot_xau_usd": _opt_round(prev_row["spot_xau_usd"], 2),
                    "reasoning_fa": str(prev_row["reasoning_fa"])[:110],
                }
            conn.close()
        except sqlite3.Error:
            pass

    return {
        "local_ta": local_ta,
        "calendar_events": calendar_events[:6],
        "recent_global_news": recent_news,
        "habituated_themes": habituated_themes,
        "previous_analysis": prev_verdict,
    }


def should_run_xau_strategist(
    db_path: Path | str = DEFAULT_NEWS_DB,
    *,
    now_epoch: int,
    sidecar_path: Path | str = DEFAULT_MACRO_SIDECAR,
    force: bool = False,
    daily_cap: int = XAU_NEON_DAILY_CAP,
    daily_budget_usd: float = DEFAULT_GEMINI_DAILY_BUDGET_USD,
) -> tuple[bool, str, str]:
    """Decide whether to call `gemini-4-neon` now and with what thinkingLevel.

    Routine scheduled runs are deferred once today's estimated Gemini spend
    reaches the free-credit soft budget; event-driven triggers keep running up
    to the hard ``daily_cap`` so a real shock is never skipped.
    """

    init_xau_strategist_schema(db_path)
    store = NewsIntelStore(db_path)
    budget = store.get_budget_status(now_epoch=now_epoch, model_id=XAU_NEON_MODEL_ID)
    if budget["calls_today"] >= daily_cap:
        return False, "DAILY_CAP_REACHED", "medium"
    if budget["calls_last_hour"] >= XAU_NEON_HOURLY_CAP:
        return False, "HOURLY_CAP_REACHED", "medium"
    if force:
        return True, "FORCED", "medium"

    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        last_row = conn.execute(
            "SELECT ts_epoch FROM xau_strategist_analyses ORDER BY ts_epoch DESC LIMIT 1"
        ).fetchone()
        if last_row is None:
            return True, "INITIAL", "medium"
        last_ts = int(last_row["ts_epoch"])
        elapsed = max(0, now_epoch - last_ts)

        # Event-driven HIGH global/geopolitical news check (filtered by regime habituation)
        if elapsed >= XAU_EVENT_COOLDOWN_SEC:
            cluster_cols = {
                str(r[1])
                for r in conn.execute("PRAGMA table_info(news_clusters)").fetchall()
            }
            an_cols = {
                str(r[1])
                for r in conn.execute("PRAGMA table_info(news_analyses)").fetchall()
            }
            has_dedup = (
                "canonical_cluster_id" in cluster_cols
                and "novelty" in cluster_cols
                and "story_key" in cluster_cols
            )
            has_confirm = "market_confirm_status" in cluster_cols
            has_theme = "event_theme" in an_cols and "escalation_level" in an_cols
            theme_stats = compute_theme_sensitivity_table(conn, as_of_epoch=now_epoch)
            habituated_set = {
                th for th, info in theme_stats.items() if info.get("is_habituated")
            }

            sel_confirm = ", c.market_confirm_status" if has_confirm else ""
            sel_theme = (
                ", a.event_theme, a.escalation_level, a.market_surprise_score"
                if has_theme
                else ""
            )
            if has_dedup:
                conf_clause = (
                    "OR (COALESCE(c.market_confirm_status, '') = 'CONFIRMED_BY_MARKET' "
                    "AND ABS(COALESCE(c.telegram_sent_epoch, 0)) > ?)"
                    if has_confirm
                    else ""
                )
                params: list[Any] = [last_ts]
                if has_confirm:
                    params.append(last_ts)
                params.extend([now_epoch - 3 * 3600, last_ts, last_ts - 18 * 3600])
                candidates_high = conn.execute(
                    f"""
                    SELECT c.cluster_id, c.canonical_title, a.category, a.impact_magnitude
                           {sel_confirm} {sel_theme}
                    FROM news_clusters c
                    JOIN news_analyses a ON a.cluster_id = c.cluster_id
                    WHERE (a.analyzed_epoch > ? {conf_clause})
                      AND a.relevance = 'HIGH'
                      AND c.published_epoch >= ?
                      AND (c.domain = 'GLOBAL' OR a.category IN ('GEOPOLITICS', 'FED_MACRO'))
                      AND c.canonical_cluster_id IS NULL
                      AND COALESCE(c.novelty, 'NEW_CATALYST') IN ('NEW_CATALYST', 'MATERIAL_UPDATE')
                      AND (
                          COALESCE(c.novelty, 'NEW_CATALYST') = 'MATERIAL_UPDATE'
                          OR COALESCE(c.story_key, '') = ''
                          OR NOT EXISTS (
                              SELECT 1 FROM news_clusters p
                              JOIN news_analyses pa ON pa.cluster_id = p.cluster_id
                              WHERE p.story_key = c.story_key
                                AND p.cluster_id != c.cluster_id
                                AND pa.analyzed_epoch <= ?
                                AND p.published_epoch >= ?
                          )
                      )
                    """,
                    params,
                ).fetchall()
            else:
                candidates_high = conn.execute(
                    f"""
                    SELECT c.cluster_id, c.canonical_title, a.category, a.impact_magnitude
                           {sel_confirm} {sel_theme}
                    FROM news_clusters c
                    JOIN news_analyses a ON a.cluster_id = c.cluster_id
                    WHERE a.analyzed_epoch > ?
                      AND a.relevance = 'HIGH'
                      AND (c.domain = 'GLOBAL' OR a.category IN ('GEOPOLITICS', 'FED_MACRO'))
                    """,
                    (last_ts,),
                ).fetchall()

            triggered = False
            for r in candidates_high:
                rk = set(r.keys())
                m_conf = str(r["market_confirm_status"] or "") if "market_confirm_status" in rk else ""
                if m_conf == "CONFIRMED_BY_MARKET":
                    triggered = True
                    break
                esc = str(r["escalation_level"] or "") if "escalation_level" in rk else ""
                if esc in ("REGIME_SHIFT", "DE_ESCALATION_SHIFT"):
                    triggered = True
                    break
                th = str(r["event_theme"] or "") if "event_theme" in rk else ""
                if th not in EVENT_THEMES or th == "OTHER_THEME":
                    th = infer_event_theme(str(r["canonical_title"] or ""), "", str(r["category"] or "OTHER"))
                surp = (
                    float(r["market_surprise_score"])
                    if ("market_surprise_score" in rk and r["market_surprise_score"] is not None)
                    else float(r["impact_magnitude"] or 0.0)
                )
                if th not in habituated_set and surp >= 0.65:
                    triggered = True
                    break
            if triggered:
                return True, "EVENT_DRIVEN_HIGH_NEWS", "high"
    finally:
        conn.close()

    # Check high-impact macro release window in sidecar
    if elapsed >= XAU_EVENT_COOLDOWN_SEC and Path(sidecar_path).exists():
        try:
            cal = json.loads(Path(sidecar_path).read_text(encoding="utf-8"))
            for ev in cal.get("spotlight_events") or []:
                if not isinstance(ev, dict):
                    continue
                ep = int(_safe_float(ev.get("event_epoch"), 0))
                if last_ts < ep <= now_epoch and (now_epoch - ep) <= 1800:
                    return True, "EVENT_DRIVEN_CALENDAR", "high"
        except (OSError, json.JSONDecodeError):
            pass

    interval = (
        XAU_WEEKEND_INTERVAL_SEC
        if is_global_xau_weekend(now_epoch)
        else XAU_WEEKDAY_INTERVAL_SEC
    )
    if elapsed >= interval:
        reason = "SCHEDULED_WEEKEND_3H" if is_global_xau_weekend(now_epoch) else "SCHEDULED_1H"
        if not force:
            budget = get_gemini_daily_spend_usd(
                db_path, daily_budget_usd=daily_budget_usd
            )
            if not bool(budget.get("budget_available")):
                return False, "GEMINI_DAILY_BUDGET_REACHED", "low"
        return True, reason, "low"
    return False, "COOLDOWN", "medium"


def _xau_neon_response_schema() -> dict[str, Any]:
    return {
        "type": "OBJECT",
        "properties": {
            "bias_60m": {"type": "STRING", "enum": ["BULLISH", "BEARISH", "NEUTRAL"]},
            "bias_240m": {"type": "STRING", "enum": ["BULLISH", "BEARISH", "NEUTRAL"]},
            "bias_24h": {"type": "STRING", "enum": ["BULLISH", "BEARISH", "NEUTRAL"]},
            "expected_move_bps_60m": {"type": "NUMBER"},
            "expected_move_bps_240m": {"type": "NUMBER"},
            "expected_move_bps_24h": {"type": "NUMBER"},
            "prob_up": {"type": "NUMBER"},
            "prob_down": {"type": "NUMBER"},
            "prob_range": {"type": "NUMBER"},
            "confidence": {"type": "NUMBER"},
            "volatility_risk": {"type": "NUMBER"},
            "shock_band_multiplier": {"type": "NUMBER"},
            "priced_in_verdict": {
                "type": "STRING",
                "enum": [
                    "FRESH_CATALYST",
                    "PARTIALLY_PRICED_IN",
                    "PRICED_IN_REVERSAL_RISK",
                    "RANGE_WAIT",
                    "WEEKEND_GAP_RISK",
                ],
            },
            "key_support_usd": {"type": "NUMBER"},
            "key_resistance_usd": {"type": "NUMBER"},
            "invalidation_usd": {"type": "NUMBER"},
            "headline_fa": {"type": "STRING"},
            "reasoning_fa": {"type": "STRING"},
        },
        "required": [
            "bias_60m",
            "bias_240m",
            "bias_24h",
            "expected_move_bps_60m",
            "expected_move_bps_240m",
            "expected_move_bps_24h",
            "prob_up",
            "prob_down",
            "prob_range",
            "confidence",
            "volatility_risk",
            "shock_band_multiplier",
            "priced_in_verdict",
            "key_support_usd",
            "key_resistance_usd",
            "invalidation_usd",
            "headline_fa",
            "reasoning_fa",
        ],
    }


def _call_gemini_neon(
    context_payload: Mapping[str, Any],
    *,
    api_key: str,
    thinking_level: str = "medium",
    timeout_sec: int = XAU_NEON_TIMEOUT_SEC,
) -> tuple[dict[str, Any] | None, dict[str, int], str | None]:
    """Call `models/gemini-4-neon` with full macro+technical XAU context."""

    if not api_key:
        return None, {}, "missing_api_key"

    system_prompt = (
        "You are an institutional XAUUSD (Gold) macro + multi-timeframe technical strategist.\n"
        "Synthesize ALL provided quantitative evidence together:\n"
        "1) XAUUSD multi-timeframe technicals (15m/1h/4h/1d RSI, ADX, EMA20/50/200, MACD, pivots, local BOS/CHoCH & S/R).\n"
        "2) Macro rates & dollar regime (DXY, US10Y & US02Y yields, 2s10s curve, VIX, SPX, Silver ratio, COMEX GC1! futures basis, GLD ETF).\n"
        "3) Positioning & 24/7 tokenized gold (CFTC Managed Money COT net%OI; PAXGUSDT Binance funding; OKX/Bybit/Bitfinex XAUTUSDT and weekend gap bps).\n"
        "4) Active global/geopolitical news & economic calendar prints (check whether news is ALREADY priced in or facing key S/R exhaustion!).\n"
        "Rules:\n"
        "- Think carefully like a macro PM: bullish headlines into overbought resistance + rising US10Y/DXY can mean PRICED_IN_REVERSAL_RISK.\n"
        "- Keep expected_move_bps conservative and mean-reverting in magnitude: within [-25, +25] for 60m, [-35, +35] for 240m, [-75, +75] for 24h.\n"
        "- If the market is consolidating, the verdict is priced in, or the previous directional move already played out, prefer NEUTRAL bias with |expected_move_bps| <= 8; NEVER extrapolate the same directional move repetitively without a fresh catalyst.\n"
        "- Ensure prob_up + prob_down + prob_range == 1.0.\n"
        "- shock_band_multiplier must be one of 1.0, 1.15, or 1.30. Reserve 1.30 STRICTLY for breaking Tier-1 events (FOMC/CPI/NFP shocks, kinetic escalation), |chg_1h| >= 0.9%, or VIX >= 28; use 1.15 only for elevated volatility or a FRESH_CATALYST; use 1.0 for routine tape and RANGE_WAIT.\n"
        "- Pick key_support_usd, key_resistance_usd, invalidation_usd grounded strictly in the provided technical/pivot levels.\n"
        "- Write headline_fa (1 short sentence <= 15 words) and reasoning_fa (2 concise Persian sentences covering macro driver + technical level)."
    )
    user_payload = json.dumps(context_payload, ensure_ascii=False)
    body = json.dumps(
        {
            "systemInstruction": {"parts": [{"text": system_prompt}]},
            "contents": [{"role": "user", "parts": [{"text": user_payload}]}],
            "generationConfig": {
                "responseMimeType": "application/json",
                "responseSchema": _xau_neon_response_schema(),
                "maxOutputTokens": 8192,
                "thinkingConfig": {"thinkingLevel": str(thinking_level or "medium")},
            },
        },
        ensure_ascii=False,
    ).encode("utf-8")

    req = urllib.request.Request(
        XAU_NEON_ENDPOINT,
        data=body,
        headers={
            "Content-Type": "application/json",
            "x-goog-api-key": api_key,
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout_sec) as resp:
            parsed_resp = json.loads(resp.read(2_000_000).decode("utf-8", errors="replace"))
    except urllib.error.HTTPError as exc:
        err_body = ""
        try:
            err_body = exc.read(400).decode("utf-8", errors="replace")
        except OSError:
            pass
        return None, {}, f"HTTP_{exc.code}: {err_body[:200]}"
    except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError) as exc:
        return None, {}, f"{type(exc).__name__}: {str(exc)[:180]}"

    usage_meta = parsed_resp.get("usageMetadata") or {}
    tokens = {
        "prompt_tokens": int(usage_meta.get("promptTokenCount") or 0),
        "candidates_tokens": int(usage_meta.get("candidatesTokenCount") or 0),
        "thoughts_tokens": int(usage_meta.get("thoughtsTokenCount") or 0),
    }
    candidates = parsed_resp.get("candidates") or []
    if not candidates:
        return None, tokens, "empty_candidates"
    parts = (candidates[0].get("content") or {}).get("parts") or []
    text_out = "".join(
        str(p.get("text")) for p in parts if isinstance(p, dict) and p.get("text")
    )
    if not text_out.strip():
        return None, tokens, "empty_text"
    try:
        decoded = json.loads(text_out)
    except json.JSONDecodeError as exc:
        return None, tokens, f"json_decode_error: {str(exc)[:120]}"
    if not isinstance(decoded, dict):
        return None, tokens, "not_json_object"
    return decoded, tokens, None


XAU_SECOND_OPINION_HORIZONS: tuple[tuple[int, str], ...] = (
    (3600, "60m"),
    (14400, "4h"),
)
XAU_SECOND_OPINION_SYMBOL = "XAUUSD"
XAU_SECOND_OPINION_TIMEOUT_SEC = 45
XAU_SECOND_OPINION_MODEL_ID = OPENROUTER_DEEPSEEK_MODEL_ID
XAU_SECOND_OPINION_REASONING_EFFORT = "none"
XAU_SECOND_OPINION_FALLBACK_MODEL_ID = OPENROUTER_CLAUDE_HAIKU_MODEL_ID
XAU_AGREEMENT_STATES: tuple[str, ...] = ("AGREE", "PARTIAL", "CONFLICT")
XAU_BIAS_STATES: tuple[str, ...] = ("BULLISH", "BEARISH", "NEUTRAL")
XAU_SECOND_OPINION_CONFLICT_CONF_FACTOR = 0.80
XAU_SECOND_OPINION_CONFLICT_MOVE_FACTOR = 0.75
XAU_SECOND_OPINION_PARTIAL_CONF_FACTOR = 0.90
XAU_SECOND_OPINION_PARTIAL_MOVE_FACTOR = 0.90


def _normalize_bias(value: Any) -> str:
    """Model bias string -> one of ``BULLISH``/``BEARISH``/``NEUTRAL``."""

    bias = str(value or "").strip().upper()
    return bias if bias in XAU_BIAS_STATES else "NEUTRAL"


def _derive_agreement_state(second_bias_240m: str, neon_bias_240m: str) -> str:
    """Deterministic fallback agreement when the model omits a valid label."""

    second = _normalize_bias(second_bias_240m)
    neon = _normalize_bias(neon_bias_240m)
    if second == neon:
        return "AGREE"
    if {second, neon} == {"BULLISH", "BEARISH"}:
        return "CONFLICT"
    return "PARTIAL"


def _default_xau_second_opinion_reasoning_effort(model_id: str) -> str:
    """Use non-reasoning mode for DeepSeek (fast/zero thinking overflow), else ``low``."""

    if "deepseek" in str(model_id or "").strip().lower():
        return XAU_SECOND_OPINION_REASONING_EFFORT
    return "low"


def _call_xau_second_opinion(
    context_payload: Mapping[str, Any],
    neon_verdict: Mapping[str, Any],
    *,
    api_key: str,
    model_id: str = XAU_SECOND_OPINION_MODEL_ID,
    timeout_sec: int = XAU_SECOND_OPINION_TIMEOUT_SEC,
    reasoning_effort: str | None = None,
) -> tuple[dict[str, Any] | None, dict[str, Any], str | None]:
    """Independent OpenRouter second-opinion audit of one Neon XAU verdict.

    Defaults to ``deepseek/deepseek-v4.1-flash-1214`` with
    ``reasoning_effort="none"``. The auditor never overwrites Neon numbers; it
    only returns its own bias, expected move, confidence and agreement label so
    the pod can dampen a genuinely conflicting verdict. Fully fail-open.
    """

    if not api_key:
        return None, {}, "missing_api_key"

    system_prompt = (
        "You are an independent second-opinion auditor for XAUUSD (Gold).\n"
        "A primary strategist model already produced the verdict in `neon_verdict`.\n"
        "Audit it against the SAME quantitative evidence: multi-timeframe technicals,\n"
        "macro rates/dollar, positioning/tokenized gold, news and calendar.\n"
        "Rules:\n"
        "- Do NOT copy the primary verdict blindly; judge whether the evidence supports it.\n"
        "- Use only numbers already present in the payload; never invent prices or levels.\n"
        "- second_expected_move_bps_60m within [-40, 40], second_expected_move_bps_240m within [-60, 60].\n"
        "- agreement_state is AGREE when your 240m bias equals the primary 240m bias,\n"
        "  CONFLICT when they are opposite (BULLISH vs BEARISH), else PARTIAL.\n"
        "- conflict_note_fa: one concise Persian sentence naming the conflicting drivers\n"
        "  (or why you agree). key_risk_fa: one concise Persian sentence with the top risk.\n"
        'Return exactly one JSON object: {"second_bias_60m": "BULLISH|BEARISH|NEUTRAL",\n'
        '"second_bias_240m": "BULLISH|BEARISH|NEUTRAL", "second_expected_move_bps_60m": 0.0,\n'
        '"second_expected_move_bps_240m": 0.0, "second_confidence": 0.0,\n'
        '"agreement_state": "AGREE|PARTIAL|CONFLICT", "conflict_note_fa": "", "key_risk_fa": ""}.\n'
        "No markdown, no commentary outside the JSON."
    )
    auditor_payload = {
        "as_of_utc": context_payload.get("as_of_utc"),
        "trigger_reason": context_payload.get("trigger_reason"),
        "is_global_xau_weekend": context_payload.get("is_global_xau_weekend"),
        "spot_xau_usd": context_payload.get("spot_xau_usd"),
        "tokenized_gold_usd": context_payload.get("tokenized_gold_usd"),
        "weekend_gap_bps": context_payload.get("weekend_gap_bps"),
        "tradingview_macro_and_technicals": context_payload.get(
            "tradingview_macro_and_technicals"
        ),
        "binance_paxg_perp": context_payload.get("binance_paxg_perp"),
        "okx_xaut_spot": context_payload.get("okx_xaut_spot"),
        "cftc_managed_money_cot": context_payload.get("cftc_managed_money_cot"),
        "local_ta": context_payload.get("local_ta"),
        "calendar_events": context_payload.get("calendar_events"),
        "recent_global_news": context_payload.get("recent_global_news"),
        "previous_analysis": context_payload.get("previous_analysis"),
        "neon_verdict": {
            "bias_60m": _normalize_bias(neon_verdict.get("bias_60m")),
            "bias_240m": _normalize_bias(neon_verdict.get("bias_240m")),
            "bias_24h": _normalize_bias(neon_verdict.get("bias_24h")),
            "expected_move_bps_60m": neon_verdict.get("expected_move_bps_60m"),
            "expected_move_bps_240m": neon_verdict.get("expected_move_bps_240m"),
            "confidence": neon_verdict.get("confidence"),
            "volatility_risk": neon_verdict.get("volatility_risk"),
            "priced_in_verdict": neon_verdict.get("priced_in_verdict"),
            "headline_fa": neon_verdict.get("headline_fa"),
            "reasoning_fa": neon_verdict.get("reasoning_fa"),
        },
    }

    resolved_model = str(model_id or XAU_SECOND_OPINION_MODEL_ID)
    effective_effort = (
        str(reasoning_effort).strip().lower()
        if reasoning_effort is not None
        else _default_xau_second_opinion_reasoning_effort(resolved_model)
    )
    decoded, tokens, err = call_openrouter_json(
        system_prompt=system_prompt,
        user_content=json.dumps(auditor_payload, ensure_ascii=False),
        api_key=api_key,
        model_id=resolved_model,
        temperature=0.10,
        max_tokens=2048,
        timeout_sec=max(int(timeout_sec or XAU_SECOND_OPINION_TIMEOUT_SEC), 20),
        reasoning_effort=effective_effort,
    )
    if err is not None:
        return None, tokens, err
    if not isinstance(decoded, Mapping):
        return None, tokens, "invalid_json_payload"

    bias_60m = _normalize_bias(decoded.get("second_bias_60m"))
    bias_240m = _normalize_bias(decoded.get("second_bias_240m"))
    agreement = str(decoded.get("agreement_state") or "").strip().upper()
    if agreement not in XAU_AGREEMENT_STATES:
        agreement = _derive_agreement_state(
            bias_240m, _normalize_bias(neon_verdict.get("bias_240m"))
        )

    verdict: dict[str, Any] = {
        "model_id": resolved_model,
        "second_bias_60m": bias_60m,
        "second_bias_240m": bias_240m,
        "second_expected_move_bps_60m": round(
            _clip(
                _safe_float(decoded.get("second_expected_move_bps_60m"), 0.0),
                -40.0,
                40.0,
            ),
            2,
        ),
        "second_expected_move_bps_240m": round(
            _clip(
                _safe_float(decoded.get("second_expected_move_bps_240m"), 0.0),
                -60.0,
                60.0,
            ),
            2,
        ),
        "agreement_state": agreement,
        "second_confidence": round(
            _clip(_safe_float(decoded.get("second_confidence"), 0.5), 0.0, 1.0), 3
        ),
        "conflict_note_fa": str(decoded.get("conflict_note_fa") or "")[:400],
        "key_risk_fa": str(decoded.get("key_risk_fa") or "")[:400],
    }
    return verdict, tokens, None


def _settle_outcome_table(
    conn: sqlite3.Connection,
    ohlcv_conn: sqlite3.Connection,
    *,
    table: str,
    id_column: str,
    now_ts: int,
) -> int:
    """Causally settle one PENDING outcome table against closed 5m OHLCV bars.

    ``table``/``id_column`` are internal literals only (never user input).
    """

    from core.market_intelligence.news_intel import (
        _classify_market_outcome,
        _compute_ai_hit,
        _lookup_closed_rollup_bar,
    )

    try:
        pending = conn.execute(
            f"""
            SELECT {id_column} AS row_id, symbol, horizon_label, origin_epoch,
                   target_epoch, origin_bar_epoch, origin_price, predicted_bias
            FROM {table}
            WHERE actual_outcome = 'PENDING' AND target_epoch <= ?
            ORDER BY target_epoch ASC
            LIMIT 300
            """,
            (now_ts - DEFAULT_ROLLUP_BAR_SEC,),
        ).fetchall()
    except sqlite3.Error:
        return 0

    settled = 0
    for row in pending:
        oid = int(row["row_id"])
        sym = str(row["symbol"])
        orig_ep = int(row["origin_epoch"])
        tgt_ep = int(row["target_epoch"])

        orig_bar_ep = row["origin_bar_epoch"]
        orig_px = row["origin_price"]
        if orig_bar_ep is None or orig_px is None:
            orig = _lookup_closed_rollup_bar(
                ohlcv_conn,
                series_code=sym,
                as_of_epoch=orig_ep,
                min_bar_epoch=orig_ep - 36 * 3600,
            )
            if orig is None:
                if now_ts - tgt_ep > 3 * 86400:
                    conn.execute(
                        f"UPDATE {table} SET actual_outcome='NO_DATA', settled_epoch=? "
                        f"WHERE {id_column}=?",
                        (now_ts, oid),
                    )
                    settled += 1
                continue
            orig_bar_ep, orig_px = orig
            conn.execute(
                f"UPDATE {table} SET origin_bar_epoch=?, origin_price=? "
                f"WHERE {id_column}=?",
                (orig_bar_ep, orig_px, oid),
            )

        cutoff = min(now_ts, tgt_ep)
        tgt = _lookup_closed_rollup_bar(
            ohlcv_conn,
            series_code=sym,
            as_of_epoch=cutoff,
            min_bar_epoch=int(orig_bar_ep) + DEFAULT_ROLLUP_BAR_SEC,
        )
        if tgt is None:
            if now_ts - tgt_ep > 3 * 86400:
                conn.execute(
                    f"UPDATE {table} SET actual_outcome='NO_DATA', settled_epoch=? "
                    f"WHERE {id_column}=?",
                    (now_ts, oid),
                )
                settled += 1
            continue

        tgt_bar_ep, tgt_px = tgt
        ret_bps = (tgt_px - float(orig_px)) / float(orig_px) * 10000.0
        horizon_label = str(row["horizon_label"] or "")
        band_bps = XAU_OUTCOME_NO_EFFECT_BPS_BY_HORIZON.get(sym, {}).get(
            horizon_label, XAU_OUTCOME_NO_EFFECT_BPS.get(sym, 20.0)
        )
        outcome = _classify_market_outcome(ret_bps, band_bps)
        hit = _compute_ai_hit(str(row["predicted_bias"]), outcome)
        conn.execute(
            f"""
            UPDATE {table}
            SET target_bar_epoch=?, target_price=?, return_bps=?,
                actual_outcome=?, ai_hit=?, settled_epoch=?
            WHERE {id_column}=?
            """,
            (tgt_bar_ep, tgt_px, round(ret_bps, 2), outcome, hit, now_ts, oid),
        )
        settled += 1
    return settled


def _record_xau_second_opinion(
    db_path: Path | str,
    *,
    analysis_id: int,
    now_ts: int,
    verdict: Mapping[str, Any],
    latency_ms: int,
) -> int:
    """Persist one Second-Opinion Auditor verdict and enqueue its 60m/4h rows."""

    pred_by_h = {
        "60m": str(verdict.get("second_bias_60m") or "NEUTRAL"),
        "4h": str(verdict.get("second_bias_240m") or "NEUTRAL"),
    }
    agreement = str(verdict.get("agreement_state") or "PARTIAL")
    conn = sqlite3.connect(str(db_path), timeout=30.0)
    try:
        cur = conn.execute(
            """
            INSERT INTO xau_second_opinions (
                analysis_id, ts_epoch, model_id, second_bias_60m, second_bias_240m,
                second_expected_move_bps_60m, second_expected_move_bps_240m,
                agreement_state, second_confidence, conflict_note_fa, key_risk_fa,
                latency_ms, raw_response_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                int(analysis_id),
                int(now_ts),
                str(verdict.get("model_id") or XAU_SECOND_OPINION_MODEL_ID),
                pred_by_h["60m"],
                pred_by_h["4h"],
                verdict.get("second_expected_move_bps_60m"),
                verdict.get("second_expected_move_bps_240m"),
                agreement,
                verdict.get("second_confidence"),
                str(verdict.get("conflict_note_fa") or "")[:400],
                str(verdict.get("key_risk_fa") or "")[:400],
                int(latency_ms),
                json.dumps(dict(verdict), ensure_ascii=False),
            ),
        )
        opinion_id = int(cur.lastrowid)
        for h_sec, h_lbl in XAU_SECOND_OPINION_HORIZONS:
            conn.execute(
                """
                INSERT OR IGNORE INTO xau_second_opinion_outcomes (
                    opinion_id, analysis_id, symbol, horizon_sec, horizon_label,
                    origin_epoch, target_epoch, actual_outcome, predicted_bias,
                    agreement_state
                ) VALUES (?, ?, ?, ?, ?, ?, ?, 'PENDING', ?, ?)
                """,
                (
                    opinion_id,
                    int(analysis_id),
                    XAU_SECOND_OPINION_SYMBOL,
                    h_sec,
                    h_lbl,
                    int(now_ts),
                    int(now_ts) + h_sec,
                    pred_by_h.get(h_lbl, "NEUTRAL"),
                    agreement,
                ),
            )
        conn.commit()
        return opinion_id
    finally:
        conn.close()


def settle_xau_strategist_outcomes(
    db_path: Path | str = DEFAULT_NEWS_DB,
    *,
    ohlcv_db_path: Path | str = DEFAULT_OHLCV_DB,
    now_epoch: int | None = None,
) -> int:
    """Causally settle pending +60m/+4h/+24h XAU strategist predictions vs OHLCV.

    The Second-Opinion Auditor ledger (`xau_second_opinion_outcomes`) settles in
    the same pass with the exact same closed-bar lookup.
    """

    now_ts = int(now_epoch if now_epoch is not None else time.time())
    ohlcv_p = Path(ohlcv_db_path)
    if not Path(db_path).exists() or not ohlcv_p.exists():
        return 0
    try:
        ohlcv_conn = sqlite3.connect(f"file:{ohlcv_p}?mode=ro", uri=True)
    except sqlite3.Error:
        return 0

    settled = 0
    try:
        conn = sqlite3.connect(str(db_path), timeout=30.0)
        conn.row_factory = sqlite3.Row
        try:
            settled += _settle_outcome_table(
                conn,
                ohlcv_conn,
                table="xau_strategist_outcomes",
                id_column="outcome_id",
                now_ts=now_ts,
            )
            settled += _settle_outcome_table(
                conn,
                ohlcv_conn,
                table="xau_second_opinion_outcomes",
                id_column="outcome_id",
                now_ts=now_ts,
            )
            conn.commit()
        finally:
            conn.close()
    finally:
        ohlcv_conn.close()
    return settled


def run_xau_strategist_cycle(
    *,
    db_path: Path | str = DEFAULT_NEWS_DB,
    latest_json_path: Path | str = DEFAULT_XAU_LATEST_JSON,
    env_path: Path | str = DEFAULT_NEWS_ENV_PATH,
    ohlcv_db_path: Path | str = DEFAULT_OHLCV_DB,
    ta_snapshot_path: Path | str = DEFAULT_TA_SHADOW_SNAPSHOT,
    sidecar_path: Path | str = DEFAULT_MACRO_SIDECAR,
    now_epoch: int | None = None,
    force: bool = False,
    daily_cap: int = XAU_NEON_DAILY_CAP,
    openrouter_api_key: str | None = None,
    tv_fn=fetch_tradingview_xau_macro,
    paxg_fn=fetch_binance_paxg_perp,
    okx_fn=fetch_okx_xaut_spot,
    cot_fn=fetch_cftc_gold_cot_cached,
    call_fn=_call_gemini_neon,
    second_opinion_fn: Any = _call_xau_second_opinion,
) -> dict[str, Any]:
    """Run XAU strategist check, call `gemini-4-neon` if due, and settle outcomes.

    ``second_opinion_fn`` audits the fresh Neon verdict (defaulting to
    ``deepseek/deepseek-v4.1-flash-1214`` with ``reasoning_effort="none"`` and
    failing open to ``anthropic/claude-haiku-5.5``) when an OpenRouter key is
    available; that step never blocks or rewrites the Neon numbers.
    """

    now_ts = int(now_epoch if now_epoch is not None else time.time())
    init_xau_strategist_schema(db_path)
    store = NewsIntelStore(db_path)

    due, trigger_reason, thinking_level = should_run_xau_strategist(
        db_path,
        now_epoch=now_ts,
        sidecar_path=sidecar_path,
        force=force,
        daily_cap=daily_cap,
    )

    analyzed = 0
    call_status = f"SKIPPED:{trigger_reason}"
    second_opinion_status = "SKIPPED"
    if due:
        api_key = load_gemini_api_key(env_path)
        tv_data = tv_fn()
        paxg_data = paxg_fn()
        okx_data = okx_fn()
        cot_data = cot_fn(db_path, now_epoch=now_ts)
        local_ctx = load_local_xau_ta_and_calendar(
            ta_snapshot_path=ta_snapshot_path,
            sidecar_path=sidecar_path,
            news_db_path=db_path,
            now_epoch=now_ts,
        )
        weekend = is_global_xau_weekend(now_ts)
        tickers = tv_data.get("tickers") or {}
        derived = tv_data.get("derived") or {}
        spot_xau = (tickers.get("OANDA:XAUUSD") or {}).get("close") or (
            (local_ctx.get("local_ta") or {}).get("XAUUSD|15m") or {}
        ).get("close")
        tok_gold = (
            derived.get("tokenized_gold_composite")
            or okx_data.get("last")
            or paxg_data.get("mark_price")
        )
        wk_gap_bps = derived.get("tokenized_vs_spot_gap_bps")
        if wk_gap_bps is None and tok_gold and spot_xau:
            wk_gap_bps = round((float(tok_gold) - float(spot_xau)) / float(spot_xau) * 10000.0, 1)
        anchor_mode = "TOKENIZED_WEEKEND" if weekend else "SPOT_AND_MACRO"

        # Priority-2 calibration: only pay for extra reasoning on a routine run when
        # the tape itself is moving (weekend gap or >=35bps spot move since last verdict).
        if (
            trigger_reason.startswith("SCHEDULED_")
            and thinking_level == "low"
        ):
            prev_px = (local_ctx.get("previous_analysis") or {}).get("spot_xau_usd")
            big_gap = abs(_safe_float(wk_gap_bps, 0.0)) >= 35.0
            spot_moved = False
            try:
                if prev_px and float(prev_px) > 0.0 and spot_xau:
                    spot_moved = (
                        abs(float(spot_xau) - float(prev_px)) / float(prev_px) * 10000.0
                        >= 35.0
                    )
            except (TypeError, ValueError):
                spot_moved = False
            if big_gap or spot_moved:
                thinking_level = "medium"

        context_payload = {
            "as_of_utc": _utc_iso(now_ts),
            "trigger_reason": trigger_reason,
            "is_global_xau_weekend": weekend,
            "anchor_mode": anchor_mode,
            "spot_xau_usd": spot_xau,
            "tokenized_gold_usd": tok_gold,
            "weekend_gap_bps": wk_gap_bps,
            "tradingview_macro_and_technicals": _compact_tv_for_prompt(tv_data),
            "binance_paxg_perp": paxg_data,
            "okx_xaut_spot": okx_data,
            "cftc_managed_money_cot": cot_data,
            **local_ctx,
        }

        t0 = time.monotonic()
        decoded, tokens, err = call_fn(
            context_payload, api_key=api_key, thinking_level=thinking_level
        )
        latency_ms = int((time.monotonic() - t0) * 1000)
        if err is not None or decoded is None:
            store.record_api_usage(
                now_epoch=now_ts,
                cluster_count=1,
                prompt_tokens=int(tokens.get("prompt_tokens", 0)),
                candidates_tokens=int(tokens.get("candidates_tokens", 0)),
                thoughts_tokens=int(tokens.get("thoughts_tokens", 0)),
                latency_ms=latency_ms,
                status="ERROR",
                error_text=err or "empty_output",
                model_id=XAU_NEON_MODEL_ID,
            )
            call_status = f"ERROR:{(err or 'empty')[:80]}"
        else:
            store.record_api_usage(
                now_epoch=now_ts,
                cluster_count=1,
                prompt_tokens=int(tokens.get("prompt_tokens", 0)),
                candidates_tokens=int(tokens.get("candidates_tokens", 0)),
                thoughts_tokens=int(tokens.get("thoughts_tokens", 0)),
                latency_ms=latency_ms,
                status="OK",
                model_id=XAU_NEON_MODEL_ID,
            )

            p_up = _clip(_safe_float(decoded.get("prob_up"), 0.33), 0.0, 1.0)
            p_dn = _clip(_safe_float(decoded.get("prob_down"), 0.33), 0.0, 1.0)
            p_rg = _clip(_safe_float(decoded.get("prob_range"), 0.34), 0.0, 1.0)
            p_sum = max(0.05, p_up + p_dn + p_rg)
            p_up, p_dn, p_rg = round(p_up / p_sum, 3), round(p_dn / p_sum, 3), round(p_rg / p_sum, 3)

            raw_mult = _safe_float(decoded.get("shock_band_multiplier"), 1.0)
            verdict_code = str(decoded.get("priced_in_verdict") or "RANGE_WAIT")[:40]
            shock_mult = _calibrate_shock_multiplier(
                raw_mult,
                trigger_reason=trigger_reason,
                priced_in_verdict=verdict_code,
                volatility_risk=_clip(
                    _safe_float(decoded.get("volatility_risk"), 0.3), 0.0, 1.0
                ),
                xau_chg_1h_pct=(tickers.get("OANDA:XAUUSD") or {}).get("chg_1h_pct"),
                weekend_gap_bps=wk_gap_bps,
                vix=(tickers.get("TVC:VIX") or {}).get("close"),
            )
            mv60 = round(_clip(_safe_float(decoded.get("expected_move_bps_60m"), 0.0), -35.0, 35.0), 2)
            mv240 = round(_clip(_safe_float(decoded.get("expected_move_bps_240m"), 0.0), -40.0, 40.0), 2)
            mv24h = round(_clip(_safe_float(decoded.get("expected_move_bps_24h"), 0.0), -80.0, 80.0), 2)
            b60 = str(decoded.get("bias_60m") or "NEUTRAL").upper()
            b240 = str(decoded.get("bias_240m") or "NEUTRAL").upper()
            b24h = str(decoded.get("bias_24h") or "NEUTRAL").upper()

            conn = sqlite3.connect(str(db_path), timeout=30.0)
            try:
                cur = conn.execute(
                    """
                    INSERT INTO xau_strategist_analyses (
                        ts_epoch, trigger_reason, model_id, thinking_level, anchor_mode,
                        spot_xau_usd, tokenized_gold_usd, weekend_gap_bps,
                        bias_60m, bias_240m, bias_24h,
                        expected_move_bps_60m, expected_move_bps_240m, expected_move_bps_24h,
                        prob_up, prob_down, prob_range,
                        confidence, volatility_risk, shock_band_multiplier,
                        priced_in_verdict, key_support_usd, key_resistance_usd, invalidation_usd,
                        headline_fa, reasoning_fa, context_json, raw_response_json
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        now_ts,
                        trigger_reason,
                        XAU_NEON_MODEL_ID,
                        thinking_level,
                        anchor_mode,
                        spot_xau,
                        tok_gold,
                        wk_gap_bps,
                        b60,
                        b240,
                        b24h,
                        mv60,
                        mv240,
                        mv24h,
                        p_up,
                        p_dn,
                        p_rg,
                        round(_clip(_safe_float(decoded.get("confidence"), 0.5), 0.0, 1.0), 3),
                        round(_clip(_safe_float(decoded.get("volatility_risk"), 0.3), 0.0, 1.0), 3),
                        shock_mult,
                        verdict_code,
                        _opt_round(decoded.get("key_support_usd"), 2),
                        _opt_round(decoded.get("key_resistance_usd"), 2),
                        _opt_round(decoded.get("invalidation_usd"), 2),
                        str(decoded.get("headline_fa") or "")[:180],
                        str(decoded.get("reasoning_fa") or "")[:480],
                        json.dumps(context_payload, ensure_ascii=False),
                        json.dumps(decoded, ensure_ascii=False),
                    ),
                )
                analysis_id = int(cur.lastrowid)
                pred_by_h = {"60m": b60, "4h": b240, "24h": b24h}
                for sym in XAU_OUTCOME_SYMBOLS:
                    for h_sec, h_lbl in XAU_OUTCOME_HORIZONS:
                        conn.execute(
                            """
                            INSERT OR IGNORE INTO xau_strategist_outcomes (
                                analysis_id, symbol, horizon_sec, horizon_label,
                                origin_epoch, target_epoch, actual_outcome, predicted_bias
                            ) VALUES (?, ?, ?, ?, ?, ?, 'PENDING', ?)
                            """,
                            (
                                analysis_id,
                                sym,
                                h_sec,
                                h_lbl,
                                now_ts,
                                now_ts + h_sec,
                                pred_by_h.get(h_lbl, "NEUTRAL"),
                            ),
                        )
                conn.commit()
            finally:
                conn.close()
            analyzed = 1
            call_status = "OK"
            second_opinion_status = "SKIPPED_NO_OPENROUTER_KEY"
            second_key = str(openrouter_api_key or load_openrouter_api_key(env_path) or "")
            if second_key:
                second_opinion_status = "ERROR:unknown"
                try:
                    t1 = time.monotonic()
                    second_verdict, second_tokens, second_err = second_opinion_fn(
                        context_payload, decoded, api_key=second_key
                    )
                    second_latency_ms = int((time.monotonic() - t1) * 1000)
                except Exception as exc:  # noqa: BLE001 - auditor is always fail-open
                    second_verdict, second_tokens, second_err = (
                        None,
                        {},
                        f"{type(exc).__name__}: {str(exc)[:160]}",
                    )
                    second_latency_ms = 0
                store.record_api_usage(
                    now_epoch=now_ts,
                    cluster_count=1,
                    prompt_tokens=int(second_tokens.get("prompt_tokens", 0)),
                    candidates_tokens=int(second_tokens.get("candidates_tokens", 0)),
                    thoughts_tokens=int(second_tokens.get("thoughts_tokens", 0)),
                    latency_ms=second_latency_ms,
                    status="ERROR" if (second_err or second_verdict is None) else "OK",
                    error_text=str(second_err or "empty_output")[:200],
                    model_id=str(
                        (second_verdict or {}).get("model_id")
                        or XAU_SECOND_OPINION_MODEL_ID
                    ),
                )
                if (
                    second_verdict is None
                    and second_opinion_fn is _call_xau_second_opinion
                    and XAU_SECOND_OPINION_FALLBACK_MODEL_ID
                    != XAU_SECOND_OPINION_MODEL_ID
                ):
                    try:
                        t_fb = time.monotonic()
                        fb_verdict, fb_tokens, fb_err = _call_xau_second_opinion(
                            context_payload,
                            decoded,
                            api_key=second_key,
                            model_id=XAU_SECOND_OPINION_FALLBACK_MODEL_ID,
                            reasoning_effort="low",
                        )
                        fb_latency_ms = int((time.monotonic() - t_fb) * 1000)
                    except Exception as exc:  # noqa: BLE001 - auditor is always fail-open
                        fb_verdict, fb_tokens, fb_err = (
                            None,
                            {},
                            f"{type(exc).__name__}: {str(exc)[:160]}",
                        )
                        fb_latency_ms = 0
                    store.record_api_usage(
                        now_epoch=now_ts,
                        cluster_count=1,
                        prompt_tokens=int(fb_tokens.get("prompt_tokens", 0)),
                        candidates_tokens=int(fb_tokens.get("candidates_tokens", 0)),
                        thoughts_tokens=int(fb_tokens.get("thoughts_tokens", 0)),
                        latency_ms=fb_latency_ms,
                        status="ERROR" if (fb_err or fb_verdict is None) else "OK",
                        error_text=str(fb_err or "empty_output")[:200],
                        model_id=str(
                            (fb_verdict or {}).get("model_id")
                            or XAU_SECOND_OPINION_FALLBACK_MODEL_ID
                        ),
                    )
                    if fb_verdict is not None:
                        second_verdict = fb_verdict
                        second_latency_ms = fb_latency_ms
                        second_err = None
                if second_verdict is not None:
                    try:
                        _record_xau_second_opinion(
                            db_path,
                            analysis_id=analysis_id,
                            now_ts=now_ts,
                            verdict=second_verdict,
                            latency_ms=second_latency_ms,
                        )
                        second_opinion_status = (
                            f"OK:{second_verdict.get('agreement_state')}"
                        )
                    except (sqlite3.Error, ValueError, TypeError) as exc:
                        second_opinion_status = f"ERROR:{type(exc).__name__}"
                else:
                    second_opinion_status = f"ERROR:{str(second_err or 'empty')[:80]}"

    settled = settle_xau_strategist_outcomes(
        db_path, ohlcv_db_path=ohlcv_db_path, now_epoch=now_ts
    )
    dash = build_xau_strategist_dashboard_summary(db_path, as_of_epoch=now_ts)
    dash["last_cycle"] = {
        "due": due,
        "trigger_reason": trigger_reason,
        "thinking_level": thinking_level,
        "status": call_status,
        "second_opinion": second_opinion_status,
        "analyzed": analyzed,
        "settled": settled,
    }
    target = Path(latest_json_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_suffix(".tmp")
    tmp.write_text(json.dumps(dash, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, target)
    return dash


def build_xau_cloud_pod_snapshot(
    db_path: Path | str = DEFAULT_NEWS_DB,
    *,
    as_of_epoch: int,
    freshness_limit_sec: int = XAU_FRESHNESS_SEC,
) -> dict[str, Any]:
    """Point-in-Time causal snapshot for `xau_cloud_news_pod` (`models/gemini-4-neon`)."""

    path = Path(db_path)
    as_of_ts = int(as_of_epoch)
    empty = {
        "available": False,
        "status": "RESERVED",
        "stale": True,
        "freshness_sec": None,
        "last_run_epoch": None,
        "shock_band_multiplier": 1.0,
        "directional_bias": 0.0,
        "horizon_bps": {h: 0.0 for h in POD_HORIZONS},
        "confidence": 0.0,
        "prob_up": 0.33,
        "prob_down": 0.33,
        "prob_range": 0.34,
        "priced_in_verdict": "RANGE_WAIT",
        "anchor_mode": "SPOT_AND_MACRO",
        "headline_fa": "",
        "reasoning_fa": "استراتژیست اونس هنوز اجرا نشده است.",
        "second_opinion": None,
    }
    if not path.exists():
        return empty
    try:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        conn.row_factory = sqlite3.Row
    except sqlite3.Error:
        return empty

    try:
        tbl = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='xau_strategist_analyses'"
        ).fetchone()
        if tbl is None:
            return empty
        row = conn.execute(
            """
            SELECT * FROM xau_strategist_analyses
            WHERE ts_epoch <= ?
            ORDER BY ts_epoch DESC
            LIMIT 1
            """,
            (as_of_ts,),
        ).fetchone()
        second_row = None
        if row is not None:
            try:
                second_row = conn.execute(
                    """
                    SELECT * FROM xau_second_opinions
                    WHERE analysis_id = ? AND ts_epoch <= ?
                    ORDER BY ts_epoch DESC, opinion_id DESC
                    LIMIT 1
                    """,
                    (int(row["analysis_id"]), as_of_ts),
                ).fetchone()
            except sqlite3.Error:
                second_row = None
    except (sqlite3.Error, OSError, ValueError):
        # Corrupt/locked strategist DB: degrade to the reserved (zero-weight)
        # snapshot instead of raising into the pod orchestrator.
        return dict(empty, degraded=True)
    finally:
        conn.close()

    if row is None:
        return empty

    ts_ep = int(row["ts_epoch"])
    freshness = max(0, as_of_ts - ts_ep)
    stale = freshness > freshness_limit_sec
    status = "STALE" if stale else "OK"

    # Priority-2: verdict-aware shrink of emitted move magnitudes, plus the
    # horizon dampening proven by live 4h/24h outcomes (4h XAUUSD directional
    # accuracy 42.3% vs 81.8% on 24h).
    verdict = str(row["priced_in_verdict"] or "RANGE_WAIT")
    v_scale = XAU_VERDICT_MOVE_SCALE.get(verdict, 0.50)
    mv60 = _clip(
        _safe_float(row["expected_move_bps_60m"], 0.0) * v_scale * 0.70, -18.0, 18.0
    )
    mv240 = _clip(
        _safe_float(row["expected_move_bps_240m"], 0.0) * v_scale * 0.55, -22.0, 22.0
    )
    mv30 = round(_clip(0.50 * mv60, -12.0, 12.0), 2)
    # Time decay gently toward 0 near expiry window
    decay = math.exp(-math.log(2.0) * freshness / (4 * 3600.0))
    bias_240 = str(row["bias_240m"])
    bias_24h = str(row["bias_24h"])
    bias_240_val = 1.0 if bias_240 == "BULLISH" else (-1.0 if bias_240 == "BEARISH" else 0.0)
    bias_24h_val = 1.0 if bias_24h == "BULLISH" else (-1.0 if bias_24h == "BEARISH" else 0.0)
    # The weaker 4h read is blended toward the stronger 24h macro horizon.
    bias_val = 0.40 * bias_240_val + 0.60 * bias_24h_val
    conf = _clip(_safe_float(row["confidence"], 0.5) * (0.65 + 0.35 * decay), 0.0, 1.0)

    # Priority-2: verdict cap + 90m half-life decay for the news shock band.
    raw_shock = _clip(_safe_float(row["shock_band_multiplier"], 1.0), 1.0, 1.30)
    if not str(row["trigger_reason"]).startswith("EVENT_DRIVEN_"):
        if verdict == "RANGE_WAIT":
            raw_shock = 1.0
        elif verdict in ("PARTIALLY_PRICED_IN", "PRICED_IN_REVERSAL_RISK"):
            raw_shock = min(raw_shock, 1.10)
    shock_decay = math.exp(-math.log(2.0) * freshness / XAU_SHOCK_HALF_LIFE_SEC)
    emitted_shock = (
        round(1.0 + (raw_shock - 1.0) * shock_decay, 3) if not stale else 1.0
    )

    # Second-Opinion Auditor: a genuine CONFLICT damps (never rewrites) the pod.
    second_opinion: dict[str, Any] | None = None
    if second_row is not None:
        second_opinion = {
            "opinion_id": int(second_row["opinion_id"]),
            "analysis_id": int(second_row["analysis_id"]),
            "ts_epoch": int(second_row["ts_epoch"]),
            "model_id": str(second_row["model_id"]),
            "second_bias_60m": str(second_row["second_bias_60m"]),
            "second_bias_240m": str(second_row["second_bias_240m"]),
            "second_expected_move_bps_60m": second_row["second_expected_move_bps_60m"],
            "second_expected_move_bps_240m": second_row["second_expected_move_bps_240m"],
            "second_confidence": second_row["second_confidence"],
            "agreement_state": str(second_row["agreement_state"]),
            "conflict_note_fa": str(second_row["conflict_note_fa"] or ""),
            "key_risk_fa": str(second_row["key_risk_fa"] or ""),
            "latency_ms": second_row["latency_ms"],
        }
    second_conflict = bool(
        second_opinion and second_opinion["agreement_state"] == "CONFLICT"
    )
    second_partial = bool(
        second_opinion and second_opinion["agreement_state"] == "PARTIAL"
    )
    conf_factor = XAU_SECOND_OPINION_CONFLICT_CONF_FACTOR if second_conflict else 1.0
    move_factor = XAU_SECOND_OPINION_CONFLICT_MOVE_FACTOR if second_conflict else 1.0
    if second_partial:
        conf_factor = XAU_SECOND_OPINION_PARTIAL_CONF_FACTOR
        move_factor = XAU_SECOND_OPINION_PARTIAL_MOVE_FACTOR

    return {
        "available": True,
        "status": status,
        "stale": bool(stale),
        "freshness_sec": freshness,
        "last_run_epoch": ts_ep,
        "trigger_reason": str(row["trigger_reason"]),
        "thinking_level": str(row["thinking_level"]),
        "anchor_mode": str(row["anchor_mode"]),
        "spot_xau_usd": row["spot_xau_usd"],
        "tokenized_gold_usd": row["tokenized_gold_usd"],
        "weekend_gap_bps": row["weekend_gap_bps"],
        "shock_band_multiplier": emitted_shock,
        "directional_bias": round(bias_val * conf, 4) if not stale else 0.0,
        "bias_60m": str(row["bias_60m"]),
        "bias_240m": bias_240,
        "bias_24h": str(row["bias_24h"]),
        "horizon_bps": {
            "30m": round(mv30 * decay * move_factor, 2) if not stale else 0.0,
            "60m": round(mv60 * decay * move_factor, 2) if not stale else 0.0,
            "240m": round(mv240 * decay * move_factor, 2) if not stale else 0.0,
        },
        "confidence": round(conf * conf_factor, 3) if not stale else 0.0,
        "second_opinion": second_opinion,
        "volatility_risk": round(_safe_float(row["volatility_risk"], 0.0), 3),
        "prob_up": round(_safe_float(row["prob_up"], 0.33), 3),
        "prob_down": round(_safe_float(row["prob_down"], 0.33), 3),
        "prob_range": round(_safe_float(row["prob_range"], 0.34), 3),
        "priced_in_verdict": str(row["priced_in_verdict"]),
        "key_support_usd": row["key_support_usd"],
        "key_resistance_usd": row["key_resistance_usd"],
        "invalidation_usd": row["invalidation_usd"],
        "headline_fa": str(row["headline_fa"]),
        "reasoning_fa": str(row["reasoning_fa"]),
    }


def build_xau_strategist_dashboard_summary(
    db_path: Path | str = DEFAULT_NEWS_DB,
    *,
    as_of_epoch: int | None = None,
) -> dict[str, Any]:
    """Build rich dashboard block + free market context + scorecard for UI."""

    now_ts = int(as_of_epoch if as_of_epoch is not None else time.time())
    snap = build_xau_cloud_pod_snapshot(db_path, as_of_epoch=now_ts)
    path = Path(db_path)
    if not path.exists():
        return {
            "available": False,
            "snapshot": snap,
            "second_opinion": snap.get("second_opinion"),
            "second_opinion_scorecard": [],
        }

    try:
        conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        conn.row_factory = sqlite3.Row
    except sqlite3.Error:
        return {
            "available": False,
            "snapshot": snap,
            "second_opinion": snap.get("second_opinion"),
            "second_opinion_scorecard": [],
        }

    try:
        tbl = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='xau_strategist_analyses'"
        ).fetchone()
        if tbl is None:
            return {
                "available": False,
                "snapshot": snap,
                "second_opinion": snap.get("second_opinion"),
                "second_opinion_scorecard": [],
            }

        utc_date = datetime.fromtimestamp(now_ts, tz=timezone.utc).strftime("%Y-%m-%d")
        budget_row = conn.execute(
            """
            SELECT COUNT(*) AS calls_today,
                   COALESCE(SUM(prompt_tokens), 0) AS prompt_tokens,
                   COALESCE(SUM(candidates_tokens), 0) AS candidates_tokens,
                   COALESCE(SUM(thoughts_tokens), 0) AS thoughts_tokens
            FROM news_api_usage
            WHERE utc_date = ? AND model_id = ?
            """,
            (utc_date, XAU_NEON_MODEL_ID),
        ).fetchone()

        latest_full = conn.execute(
            "SELECT * FROM xau_strategist_analyses ORDER BY ts_epoch DESC LIMIT 1"
        ).fetchone()
        macro_drivers: dict[str, Any] = {}
        if latest_full is not None:
            try:
                ctx = json.loads(str(latest_full["context_json"]))
                tv_t = ((ctx.get("tradingview_macro_and_technicals") or {}).get("tickers")) or {}
                der = ((ctx.get("tradingview_macro_and_technicals") or {}).get("derived")) or {}
                paxg = ctx.get("binance_paxg_perp") or {}
                cot = ctx.get("cftc_managed_money_cot") or {}
                macro_drivers = {
                    "dxy": (tv_t.get("TVC:DXY") or {}).get("close"),
                    "dxy_chg_1d": (tv_t.get("TVC:DXY") or {}).get("chg_1d_pct"),
                    "us10y": (tv_t.get("TVC:US10Y") or {}).get("close"),
                    "us02y": (tv_t.get("TVC:US02Y") or {}).get("close"),
                    "vix": (tv_t.get("TVC:VIX") or {}).get("close"),
                    "comex_basis_usd": der.get("comex_basis_usd"),
                    "gold_silver_ratio": der.get("gold_silver_ratio"),
                    "paxg_funding_8h_bps": paxg.get("funding_rate_8h_bps"),
                    "cot_mm_net_pct_oi": cot.get("mm_net_pct_oi"),
                    "cot_report_date": cot.get("report_date"),
                }
            except json.JSONDecodeError:
                macro_drivers = {}

        score_rows = conn.execute(
            """
            SELECT symbol, horizon_label,
                   COUNT(*) AS total,
                   SUM(CASE WHEN actual_outcome IN ('INCREASE', 'DECREASE', 'NO_EFFECT') THEN 1 ELSE 0 END) AS settled,
                   SUM(CASE WHEN ai_hit = 1 THEN 1 ELSE 0 END) AS hits,
                   SUM(CASE WHEN ai_hit IN (0, 1) THEN 1 ELSE 0 END) AS graded,
                   AVG(CASE WHEN return_bps IS NOT NULL THEN return_bps END) AS avg_bps
            FROM xau_strategist_outcomes
            GROUP BY symbol, horizon_label, horizon_sec
            ORDER BY symbol ASC, horizon_sec ASC
            """
        ).fetchall()
        scorecard = [
            {
                "symbol": str(r["symbol"]),
                "horizon_label": str(r["horizon_label"]),
                "total": int(r["total"] or 0),
                "settled": int(r["settled"] or 0),
                "hits": int(r["hits"] or 0),
                "graded": int(r["graded"] or 0),
                "hit_pct": (
                    round(100.0 * int(r["hits"]) / int(r["graded"]), 1)
                    if int(r["graded"] or 0) > 0
                    else None
                ),
                "avg_bps": round(float(r["avg_bps"]), 1) if r["avg_bps"] is not None else None,
            }
            for r in score_rows
        ]

        second_rows: list[sqlite3.Row] = []
        try:
            second_rows = conn.execute(
                """
                SELECT agreement_state, horizon_label,
                       COUNT(*) AS total,
                       SUM(CASE WHEN actual_outcome IN ('INCREASE', 'DECREASE', 'NO_EFFECT') THEN 1 ELSE 0 END) AS settled,
                       SUM(CASE WHEN ai_hit = 1 THEN 1 ELSE 0 END) AS hits,
                       SUM(CASE WHEN ai_hit IN (0, 1) THEN 1 ELSE 0 END) AS graded,
                       AVG(CASE WHEN return_bps IS NOT NULL THEN return_bps END) AS avg_bps
                FROM xau_second_opinion_outcomes
                GROUP BY agreement_state, horizon_label, horizon_sec
                ORDER BY agreement_state ASC, horizon_sec ASC
                """
            ).fetchall()
        except sqlite3.Error:
            second_rows = []
        second_opinion_scorecard = [
            {
                "agreement_state": str(r["agreement_state"]),
                "horizon_label": str(r["horizon_label"]),
                "total": int(r["total"] or 0),
                "settled": int(r["settled"] or 0),
                "hits": int(r["hits"] or 0),
                "graded": int(r["graded"] or 0),
                "hit_pct": (
                    round(100.0 * int(r["hits"]) / int(r["graded"]), 1)
                    if int(r["graded"] or 0) > 0
                    else None
                ),
                "avg_bps": (
                    round(float(r["avg_bps"]), 1) if r["avg_bps"] is not None else None
                ),
            }
            for r in second_rows
        ]
    finally:
        conn.close()

    return {
        "available": bool(snap.get("available")),
        "model_id": XAU_NEON_MODEL_ID,
        "daily_cap": XAU_NEON_DAILY_CAP,
        "calls_today": int(budget_row["calls_today"] or 0),
        "last_run_utc": (
            _utc_iso(int(snap["last_run_epoch"])) if snap.get("last_run_epoch") else None
        ),
        "snapshot": snap,
        "macro_drivers": macro_drivers,
        "scorecard": scorecard,
        "second_opinion": snap.get("second_opinion"),
        "second_opinion_scorecard": second_opinion_scorecard,
    }
