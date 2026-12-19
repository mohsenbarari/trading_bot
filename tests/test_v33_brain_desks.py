from __future__ import annotations

import copy
import math
import pickle
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

import numpy as np
import pytest

from core.market_intelligence import llm_router
from core.market_intelligence.v33_brain import contracts, db_store, desk_common
from core.market_intelligence.v33_brain.desk_abshodeh import AbshodehDeskEngine
from core.market_intelligence.v33_brain.desk_herat import HeratDeskEngine
from core.market_intelligence.v33_brain.desk_xau import XauDeskEngine

UTC = timezone.utc
HORIZONS = (30, 60, 120, 240)


def _epoch(y: int, mo: int, d: int, h: int, mi: int = 0) -> int:
    return int(datetime(y, mo, d, h, mi, tzinfo=UTC).timestamp())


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


def _make_synthetic_fixture() -> dict:
    rng = np.random.default_rng(1214)
    start = _epoch(2026, 12, 6, 0, 0)  # Sunday 00:00 UTC
    nbars = 40 * 60
    ep = (start + 60 * np.arange(nbars)).astype(np.int64)

    def _path(base: float, vol_bps: float) -> np.ndarray:
        shocks = rng.normal(0.0, vol_bps, nbars)
        return base * np.exp(np.cumsum(shocks) / 1e4)

    xau_close = _path(2000.0, 1.4)
    herat_close = _path(150_000.0, 2.0)
    usdt_close = herat_close * np.exp((3.0 * np.sin(np.arange(nbars) / 240.0)
                                       + rng.normal(0.0, 1.2, nbars)) / 1e4)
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
    bars = {
        "XAUUSD": _make_ohlc(ep, xau_close, rng),
        "HERAT_PAPER_TOMORROW": _make_ohlc(ep, herat_close, rng),
        "USDT_IRT": _make_ohlc(ep, usdt_close, rng),
        "ABSHODEH_PAPER_TOMORROW": _make_ohlc(ep, pn_close, rng),
        "ABSHODEH_PHYSICAL_TOMORROW": _make_ohlc(ep, ph_tom, rng),
        "ABSHODEH_SWIM_TOMORROW": _make_ohlc(ep, swim, rng),
        "ABSHODEH_PAPER_TODAY": _make_ohlc(ep, pn_tod, rng),
        "ABSHODEH_PHYSICAL_TODAY": _make_ohlc(ep, ph_tod, rng),
    }
    origins = np.asarray([start + 24 * 3600 + 900 * k for k in range(48)], dtype=np.int64)
    off_ep = (start + 120 + 120 * np.arange(1150)).astype(np.int64)

    def _interp(close: np.ndarray) -> np.ndarray:
        return np.interp(off_ep, ep, close)

    n_off = len(off_ep)
    pn_at = _interp(pn_close)
    xau_at = _interp(xau_close)
    herat_at = _interp(herat_close)
    usdt_at = _interp(usdt_close)
    sub = rng.integers(0, 6, n_off).astype(np.int8)
    side = np.where(rng.random(n_off) > 0.5, 1, -1).astype(np.int8)
    sub_shift = np.asarray([0.0, -35.0, 18.0, -12.0, -8.0, 25.0])[sub]
    pg_price = pn_at * np.exp((sub_shift + rng.normal(0.0, 6.0, n_off)) / 1e4)
    private_offers = {
        "epoch_s": off_ep, "available_epoch_s": off_ep.copy(),
        "seq": np.arange(1, n_off + 1, dtype=np.int64),
        "submarket_id": sub, "side": side,
        "price_toman": pg_price, "price": pg_price,
        "qty": np.maximum(1.0, rng.lognormal(2.0, 0.6, n_off)),
    }
    tab = np.arange(n_off, dtype=np.int8) % 3
    usd_side = np.where(np.arange(n_off) % 2 == 0, 1, -1).astype(np.int8)
    tab_shift = np.asarray([12.0, -4.0, -11.0])[tab]
    usd_price = herat_at * np.exp((tab_shift + rng.normal(0.0, 1.0, n_off)) / 1e4)
    usd_herat = {
        "epoch_s": off_ep, "available_epoch_s": off_ep.copy(),
        "seq": np.arange(1, n_off + 1, dtype=np.int64),
        "tab_id": tab, "submarket_id": tab, "side": usd_side,
        "price_toman": usd_price, "price": usd_price,
        "qty": np.ones(n_off, dtype=np.float64),
    }
    wallex_price = usdt_at * (1.0 + rng.normal(0.0, 2e-5, n_off))
    wallex = {
        "epoch_s": off_ep, "available_epoch_s": off_ep.copy(),
        "seq": np.arange(1, n_off + 1, dtype=np.int64),
        "side": usd_side, "price_toman": wallex_price, "price": wallex_price,
        "qty": np.ones(n_off, dtype=np.float64),
    }
    paxg_price = xau_at * (1.0 + rng.normal(0.0, 3e-5, n_off))
    paxg = {
        "epoch_s": off_ep, "available_epoch_s": off_ep.copy(),
        "seq": np.arange(1, n_off + 1, dtype=np.int64),
        "side": side, "price_usd": paxg_price, "price": paxg_price,
        "qty": np.ones(n_off, dtype=np.float64),
    }
    offers = {
        "PRIVATE_GOLD_CHANNEL": private_offers,
        "USD_HERAT": usd_herat,
        "WALLEX_PUBLIC_API": wallex,
        "BINANCE_PAXG_PUBLIC_API": paxg,
    }
    news = [
        {"raw_id": 1, "published_epoch": start + 22 * 3600, "is_kept": 1,
         "title": "Iran gold coin auction and fx injection طلا سکه عرضه ارز",
         "body": "Gold market supply policy and sanctions risk", "direction_sign": 1.0,
         "cluster_id": 1},
        {"raw_id": 2, "published_epoch": start + 25 * 3600, "is_kept": 1,
         "title": "Bank Markazi gold auction coin presale حراج سکه طلا",
         "body": "Iran gold coin supply increase", "direction_sign": -1.0,
         "cluster_id": 2},
        {"raw_id": 3, "published_epoch": start + 28 * 3600, "is_kept": 1,
         "title": "Gold prices rally on safe haven and weaker dollar",
         "body": "Bullion gold xau market commentary", "direction_sign": 1.0,
         "cluster_id": 3},
        {"raw_id": 4, "published_epoch": start + 30 * 3600, "is_kept": 1,
         "title": "Iran sanction warning and gold market risk تحریم طلا",
         "body": "Geopolitical risk supports gold", "direction_sign": 1.0,
         "cluster_id": 3},
    ]
    macro = [
        {"event_id": "ev1", "event_epoch": start + 21 * 3600, "importance": "RED_TIER1",
         "event_category": "GOLD", "archetype": "GOLD_AUCTION", "title_en": "Gold auction",
         "initial_actual_epoch": start + 21 * 3600 + 60, "initial_surprise_z": 1.5},
        {"event_id": "ev2", "event_epoch": start + 27 * 3600, "importance": "ORANGE_TIER2",
         "event_category": "USD_FED", "archetype": "FED_SPEECH", "title_en": "FOMC speech",
         "initial_actual_epoch": start + 27 * 3600 + 60, "initial_surprise_z": -0.8},
    ]
    T_test = int(start + 30 * 3600)  # Monday 06:00 UTC (XAU open)
    live = {"bars": bars, "offers": offers, "news": news, "macro": macro}
    return {
        "bars": bars, "offers": offers, "news": news, "macro": macro,
        "origins": origins, "T": T_test, "start": start, "live": live,
        "T_weekend": _epoch(2026, 12, 12, 10, 0),
    }


def _mutate_future_live(live: dict, T: int) -> dict:
    """Mutate bars & offers strictly after T (append an extreme future offer)."""
    out = copy.deepcopy(live)
    for code, series in out["bars"].items():
        ep = np.asarray(series["bar_epoch"], dtype=np.int64)
        m = ep > int(T)
        if np.any(m):
            for k in ("open", "high", "low", "close"):
                arr = np.asarray(series[k], dtype=np.float64).copy()
                arr[m] = arr[m] * 1.45
                series[k] = arr
            tc = np.asarray(series["tick_count"], dtype=np.int64).copy()
            tc[m] = tc[m] + 333
            series["tick_count"] = tc
    for code, stream in out["offers"].items():
        ep = np.asarray(stream["epoch_s"], dtype=np.int64)
        m = ep > int(T)
        if np.any(m):
            for k in ("price_toman", "price_usd", "price"):
                if k in stream:
                    arr = np.asarray(stream[k], dtype=np.float64).copy()
                    arr[m] = arr[m] * 1.37
                    stream[k] = arr
            sd = np.asarray(stream["side"], dtype=np.int8).copy()
            sd[m] = -sd[m]
            stream["side"] = sd
            if np.any(sd[m] == 0):
                sd[m] = 1
        if "price_toman" in stream or "price_usd" in stream or "price" in stream:
            n = len(ep)
            seq = int(np.max(np.asarray(stream.get("seq", np.arange(n))))) + 1
            ext_ep = np.asarray([int(T) + 60], dtype=np.int64)
            stream["epoch_s"] = np.r_[ep, ext_ep]
            stream["available_epoch_s"] = np.r_[
                np.asarray(stream.get("available_epoch_s", ep), dtype=np.int64), ext_ep]
            stream["seq"] = np.r_[np.asarray(stream.get("seq", np.arange(n)), dtype=np.int64),
                                  np.asarray([seq], dtype=np.int64)]
            if "side" in stream:
                stream["side"] = np.r_[np.asarray(stream["side"], dtype=np.int8),
                                       np.asarray([1], dtype=np.int8)]
            if "submarket_id" in stream:
                stream["submarket_id"] = np.r_[np.asarray(stream["submarket_id"], dtype=np.int8),
                                               np.asarray([0], dtype=np.int8)]
            if "tab_id" in stream:
                stream["tab_id"] = np.r_[np.asarray(stream["tab_id"], dtype=np.int8),
                                         np.asarray([0], dtype=np.int8)]
            for k in ("price_toman", "price_usd", "price"):
                if k in stream:
                    arr = np.asarray(stream[k], dtype=np.float64)
                    stream[k] = np.r_[arr, np.asarray([float(arr[-1]) * 1.9])]
            if "qty" in stream:
                arr = np.asarray(stream["qty"], dtype=np.float64)
                stream["qty"] = np.r_[arr, np.asarray([float(arr[-1]) * 3.0])]
    return out


@pytest.fixture(scope="module")
def world():
    data = _make_synthetic_fixture()
    herat = HeratDeskEngine()
    xau = XauDeskEngine()
    abs_eng = AbshodehDeskEngine()
    fit_kwargs = dict(
        bars=data["bars"], offers=data["offers"], news=data["news"],
        macro=data["macro"], origins=data["origins"], outcomes=None,
    )
    herat_state = herat.fit(**fit_kwargs)
    xau_state = xau.fit(**fit_kwargs, load_intermarket=False)
    abs_state = abs_eng.fit(**fit_kwargs)
    return {
        "data": data,
        "engines": {"herat": herat, "xau": xau, "abshodeh": abs_eng},
        "states": {"HERAT": herat_state, "XAU": xau_state, "ABSHODEH": abs_state},
    }


def _assert_prediction_valid(result: dict, desk_key: str) -> None:
    assert result["desk_key"] == desk_key
    assert result["is_weekend_closed"] == 0
    assert set(result["predictions"].keys()) == {str(h) for h in HORIZONS}
    spot = float(result["spot_price"])
    assert math.isfinite(spot)
    for h in HORIZONS:
        p = result["predictions"][str(h)]
        vals = [p["pred_return_bps"], p["q10_bps"], p["q50_bps"], p["q90_bps"],
                p["sigma_bps"], p["confidence"], p["p_up"], p["p_down"], p["p_flat"]]
        assert all(math.isfinite(float(v)) for v in vals)
        assert float(p["q10_bps"]) <= float(p["q50_bps"]) + 1e-9
        assert float(p["q50_bps"]) <= float(p["q90_bps"]) + 1e-9
        assert p["direction"] in ("UP", "DOWN", "FLAT")
        assert 0.0 <= float(p["confidence"]) <= 1.0
        ps = float(p["p_up"]) + float(p["p_down"]) + float(p["p_flat"])
        assert ps == pytest.approx(1.0, abs=1e-5)
        assert float(p["sigma_bps"]) > 0.0
    for table_name in ("pod1_tech_signals", "pod2_pattern_signals",
                       "pod3_news_signals", "pod4_time_signals", "desk_brain_signals"):
        rows = result["tables"][table_name]
        assert len(rows) == len(HORIZONS)
        price_col = "spot_price_usd" if desk_key == "XAU" else "spot_price_toman"
        delta_col = "pred_delta_usd" if desk_key == "XAU" else "pred_delta_toman"
        for row in rows:
            assert row["origin_epoch"] == result["origin_epoch"]
            assert row["direction"] in ("UP", "DOWN", "FLAT")
            assert math.isfinite(float(row["pred_return_bps"]))
            assert math.isfinite(float(row["q10_bps"]))
            assert math.isfinite(float(row["q90_bps"]))
            assert price_col in row and delta_col in row
            assert row["payload_json"]


def test_fit_predict_roundtrip_and_db_rows(world, tmp_path):
    data = world["data"]
    T = data["T"]
    paths = db_store.init_all_v33_dbs(tmp_path)
    for key, eng_key in (("HERAT", "herat"), ("XAU", "xau"), ("ABSHODEH", "abshodeh")):
        eng = world["engines"][eng_key]
        state = world["states"][key]
        assert state["desk_key"] == key
        assert state["horizons"] == list(HORIZONS)
        result = eng.predict_origin(T, state, data["live"], use_llm=False)
        _assert_prediction_valid(result, key)
        conn = db_store.open_rw(paths[key])
        try:
            for table_name in ("pod1_tech_signals", "pod2_pattern_signals",
                               "pod3_news_signals", "pod4_time_signals",
                               "desk_brain_signals"):
                rows = result["tables"][table_name]
                n = db_store.upsert_desk_signal(conn, key, table_name, rows)
                assert n == len(HORIZONS)
                cnt = conn.execute(f"SELECT COUNT(*) FROM {table_name}").fetchone()[0]
                assert cnt == len(HORIZONS)
            assert str(conn.execute("PRAGMA integrity_check").fetchone()[0]).lower() == "ok"
        finally:
            conn.close()


def test_xau_weekend_invariant_zero_llm_and_flat(world, monkeypatch):
    data = world["data"]
    eng = world["engines"]["xau"]
    state = world["states"]["XAU"]
    calls = {"n": 0}

    def _forbidden(*args, **kwargs):
        calls["n"] += 1
        raise AssertionError("LLM must never be called while XAU is closed")

    def _no_key(*args, **kwargs):
        raise AssertionError("API key must not be loaded on XAU weekend")

    monkeypatch.setattr(llm_router, "call_openrouter_json", _forbidden)
    monkeypatch.setattr(llm_router, "load_openrouter_api_key", _no_key)
    weekend_live = {"spot_price_usd": 2050.0, "bars": data["bars"], "offers": data["offers"]}
    res = eng.predict_origin(data["T_weekend"], state, weekend_live, use_llm=True)
    assert calls["n"] == 0
    assert res["is_weekend_closed"] == 1
    assert set(res["predictions"].keys()) == {str(h) for h in HORIZONS}
    import json
    for h in HORIZONS:
        p = res["predictions"][str(h)]
        assert p["direction"] == "FLAT"
        assert float(p["pred_return_bps"]) == 0.0
        assert int(p["is_weekend_closed"]) == 1
        assert p["model_name"] == "XAU_WEEKEND_CLOSED"
        assert float(p["q10_bps"]) == 0.0 and float(p["q90_bps"]) == 0.0
    for table_name in ("pod1_tech_signals", "pod2_pattern_signals",
                       "pod3_news_signals", "pod4_time_signals", "desk_brain_signals"):
        rows = res["tables"][table_name]
        assert len(rows) == len(HORIZONS)
        for row in rows:
            assert row["model_name"] == "XAU_WEEKEND_CLOSED"
            assert row["direction"] == "FLAT"
            assert float(row["pred_return_bps"]) == 0.0
            assert json.loads(row["payload_json"])["is_weekend_closed"] == 1
    assert res["meta"]["llm"]["llm_calls"] == 0
    assert res["meta"]["weekend_closed"] is True
    for h, r in res["relay_summary"].items():
        assert int(r["is_weekend_closed"]) == 1
        assert r["direction"] == "FLAT"
        assert float(r["pred_simple_bps"]) == 0.0


@pytest.mark.parametrize("desk_key,eng_key", [
    ("HERAT", "herat"), ("XAU", "xau"), ("ABSHODEH", "abshodeh"),
])
def test_dual_split_causality_zero_future_leak(world, desk_key, eng_key):
    data = world["data"]
    T = data["T"]
    eng = world["engines"][eng_key]
    state = world["states"][desk_key]
    live = data["live"]
    mutated = _mutate_future_live(live, T)
    fp_base = eng.build_pod_features(T, live, state)
    fp_mut = eng.build_pod_features(T, mutated, state)
    for pod in ("pod1", "pod2", "pod3", "pod4"):
        diff = desk_common.max_nested_diff(fp_base.get(pod, {}), fp_mut.get(pod, {}))
        assert diff == 0.0, f"{desk_key} {pod} feature leak: {diff}"
    res_base = eng.predict_origin(T, state, live, use_llm=False)
    res_mut = eng.predict_origin(T, state, mutated, use_llm=False)
    assert desk_common.max_nested_diff(
        res_base["predictions"], res_mut["predictions"]) == 0.0
    assert desk_common.max_nested_diff(
        res_base["desk_brain_signals"], res_mut["desk_brain_signals"]) == 0.0
    assert desk_common.max_nested_diff(res_base["tables"], res_mut["tables"]) == 0.0


def test_llm_security_and_fail_open(world, monkeypatch):
    data = world["data"]
    T = data["T"]
    b0 = {
        str(h): {"pred_bps": 5.0, "q10_bps": -15.0, "q50_bps": 5.0,
                 "q90_bps": 25.0, "sigma_bps": 15.0, "max_abs_bps": 30.0}
        for h in HORIZONS
    }
    # 1) DeepSeek must be rejected outright.
    with pytest.raises(ValueError):
        desk_common.call_desk_head_llm(
            "HERAT", T, b0, {}, use_llm=True,
            model_id="deepseek/deepseek-v4.1-flash-1214", api_key="fake-key",
        )
    assert "deepseek" not in contracts.V33_LLM_MODEL_ID.lower()
    assert contracts.V33_LLM_MODEL_ID == "openai/gpt-6-luna"
    assert desk_common.validate_llm_model_id("models/gemini-4-helium") == "models/gemini-4-helium"
    with pytest.raises(ValueError):
        desk_common.validate_llm_model_id("unknown/some-model")
    # 2) Upstream exception must fail-open cleanly to deterministic B0.
    calls = {"n": 0}

    def _boom(**kwargs):
        calls["n"] += 1
        raise RuntimeError("upstream down")

    monkeypatch.setattr(llm_router, "call_openrouter_json", _boom)
    monkeypatch.setattr(llm_router, "load_openrouter_api_key", lambda *a, **k: "fake-key")
    out = desk_common.call_desk_head_llm(
        "HERAT", T, b0, {"clock": {}}, use_llm=True, api_key="fake-key",
    )
    assert calls["n"] == 1
    assert out["used"] is False
    assert out["tier"] == "B0_NUMERIC"
    assert out["error"] and "llm_call_exception" in out["error"]
    for h in HORIZONS:
        p = out["predictions"][str(h)]
        assert float(p["pred_bps"]) == pytest.approx(b0[str(h)]["pred_bps"])
        assert float(p["q10_bps"]) == pytest.approx(b0[str(h)]["q10_bps"])
        assert float(p["q90_bps"]) == pytest.approx(b0[str(h)]["q90_bps"])
        assert float(p["adj_bps"]) == 0.0
    # 3) Desk-level predict_origin(use_llm=True) fails-open identically to B0.
    eng = world["engines"]["xau"]
    state = world["states"]["XAU"]
    res_b0 = eng.predict_origin(T, state, data["live"], use_llm=False)
    res_llm = eng.predict_origin(T, state, data["live"], use_llm=True)
    assert res_llm["meta"]["llm"]["used"] is False
    assert res_llm["meta"]["llm"]["tier"] == "B0_NUMERIC"
    assert "llm_call_exception" in (res_llm["meta"]["llm"]["error"] or "")
    assert desk_common.max_nested_diff(
        res_b0["predictions"], res_llm["predictions"]) == 0.0
    assert desk_common.max_nested_diff(res_b0["tables"], res_llm["tables"]) == 0.0


@pytest.mark.parametrize("desk_key,eng_key", [
    ("HERAT", "herat"), ("XAU", "xau"), ("ABSHODEH", "abshodeh"),
])
def test_state_pickle_roundtrip_predictions_identical(world, desk_key, eng_key):
    data = world["data"]
    T = data["T"]
    eng = world["engines"][eng_key]
    state = world["states"][desk_key]
    res0 = eng.predict_origin(T, state, data["live"], use_llm=False)
    blob = pickle.dumps(state)
    state2 = pickle.loads(blob)
    eng2 = type(eng).from_state(state2)
    res2 = eng2.predict_origin(T, state2, data["live"], use_llm=False)
    assert desk_common.max_nested_diff(res0["predictions"], res2["predictions"]) == 0.0
    assert desk_common.max_nested_diff(res0["desk_brain_signals"], res2["desk_brain_signals"]) == 0.0
    assert desk_common.max_nested_diff(res0["tables"], res2["tables"]) == 0.0


def test_xau_pod3_keeps_boj_news_and_escalates_upcoming_macro():
    from core.market_intelligence.v33_brain import desk_xau

    T = 1_800_000_000
    gated = desk_xau._gate_xau_news_item(
        {
            "title": "BOJ Policy Rate hike to 1.50% signals more yen moves",
            "body": "Bank of Japan Governor Ueda cited inflation.",
            "published_epoch": T - 600,
        }
    )
    assert gated["kept"] is True
    assert gated["tier"] == desk_xau.NEWS_TIER_L3
    assert "BOJ Policy Rate" in gated["title"]

    st_2h = desk_xau._xau_macro_state_at(
        [
            {
                "country": "JP",
                "title_en": "BOJ Policy Rate",
                "importance": "RED_TIER1",
                "event_epoch": T + 2 * 3600,
                "forecast": 1.5,
                "previous": 1.25,
            }
        ],
        T,
    )
    assert st_2h["pre_event_shield"] == 0
    assert st_2h["pre_event_shield_strength"] == pytest.approx(0.65)
    assert len(st_2h["upcoming_events"]) == 1
    assert st_2h["upcoming_events"][0]["stage"] == "IMMINENT_6H"

    st_20m = desk_xau._xau_macro_state_at(
        [
            {
                "country": "JP",
                "title_en": "BOJ Policy Rate",
                "importance": "RED_TIER1",
                "event_epoch": T + 1200,
                "forecast": 1.5,
                "previous": 1.25,
            }
        ],
        T,
    )
    assert st_20m["pre_event_shield"] == 1
    assert st_20m["pre_event_shield_strength"] == pytest.approx(1.0)


def test_xau_ai_news_causality_and_direct_desk_head_override(world, monkeypatch):
    from core.market_intelligence import llm_router
    from core.market_intelligence.v33_brain import desk_common, desk_xau

    T = int(world["data"]["T"])
    state = world["states"]["XAU"]
    eng = world["engines"]["xau"]
    base_live = dict(world["data"]["live"])

    # 1) Causal news analysis (<= T) is attached & drives Pod 3 and dossier,
    #    while any future analysis (analyzed_epoch > T) yields ZERO leakage diff.
    past_news = {
        "raw_items": [
            {
                "raw_id": 1001,
                "cluster_id": 9001,
                "source_id": "rss_gnews_metals",
                "domain": "GLOBAL",
                "title": "London Metal Exchange halts nickel as COMEX bullion margins jump",
                "body": "Major metals exchange disruption lifts safe-haven demand.",
                "published_epoch": T - 900,
                "available_epoch": T - 700,
            }
        ],
        "analyses": [
            {
                "analysis_id": 5001,
                "cluster_id": 9001,
                "analyzed_epoch": T - 600,
                "model_id": "models/gemini-4-hydrogen",
                "relevance": "HIGH",
                "category": "METALS_EXCHANGE",
                "xau_direction": "BULLISH",
                "impact_magnitude": 0.85,
                "confidence": 0.85,
                "prob_up": 0.72,
                "prob_down": 0.10,
                "prob_range": 0.18,
                "action_ladder": "L3_POLICY_ACTION",
                "event_status": "OCCURRED",
                "headline_fa": "جهش تقاضای پناهگاه امن در بورس فلزات کومکس",
                "why_important_fa": "تنش در بورس فلزات تقاضای طلا را بالا می‌برد.",
                "gemini_analysis_fa": "احتمال حرکت صعودی اونس بالا است.",
            }
        ],
    }
    future_mutated_news = {
        "raw_items": past_news["raw_items"] + [
            {
                "raw_id": 1002,
                "cluster_id": 9002,
                "source_id": "rss_wsj_markets",
                "domain": "GLOBAL",
                "title": "S&P 500 plunges 4% after future leak",
                "body": "Future shock.",
                "published_epoch": T + 120,
                "available_epoch": T + 300,
            }
        ],
        "analyses": past_news["analyses"] + [
            {
                "analysis_id": 5002,
                "cluster_id": 9001,
                "analyzed_epoch": T + 60,  # strictly future analysis for same cluster!
                "model_id": "models/gemini-4-hydrogen",
                "relevance": "NOISE",
                "category": "METALS_EXCHANGE",
                "xau_direction": "BEARISH",
                "impact_magnitude": 0.99,
                "confidence": 0.99,
                "event_status": "DENIED",
            }
        ],
    }
    live_past = {**base_live, "news": past_news}
    live_future = {**base_live, "news": future_mutated_news}

    res_past = eng.predict_origin(T, state, live_past, use_llm=False)
    res_future = eng.predict_origin(T, state, live_future, use_llm=False)
    assert desk_common.max_nested_diff(res_past["predictions"], res_future["predictions"]) == 0.0
    assert desk_common.max_nested_diff(res_past["tables"], res_future["tables"]) == 0.0

    prep = desk_xau._prepare_xau_news(past_news, T_cut=T)
    nst = desk_xau._xau_news_state_at(prep, T)
    assert len(nst["ai_analyzed_news"]) == 1
    assert nst["ai_analyzed_news"][0]["category"] == "METALS_EXCHANGE"

    # 2) Direct LLM Desk Head adjustment promotes XAU_DESK_COMBO_B into active XAU verdict & relay
    captured: list[str] = []

    def _ok_llm(**kwargs):
        captured.append(str(kwargs.get("user_content") or ""))
        return (
            {
                "adjustments": {
                    "30": {"adj_bps": 6.0, "veto_neutral": False},
                    "60": {"adj_bps": 10.0, "veto_neutral": False},
                    "120": {"adj_bps": 12.0, "veto_neutral": False},
                    "240": {"adj_bps": 14.0, "veto_neutral": False},
                },
                "confidence_mult": 1.25,
                "reason_fa": "تایید صعودی اونس بر اساس تحلیل مستقیم خبر بورس فلزات کومکس.",
            },
            {"prompt_tokens": 500, "candidates_tokens": 120, "billed_cost_usd": 0.0002},
            None,
        )

    monkeypatch.setattr(llm_router, "call_openrouter_json", _ok_llm)
    res_ai = eng.predict_origin(T, state, live_past, use_llm=True, api_key="fake-key")
    assert len(captured) == 1
    assert "ai_analyzed_news" in captured[0]
    assert "COMEX bullion margins" in captured[0]
    assert res_ai["meta"]["llm"]["used"] is True
    assert res_ai["meta"]["llm"]["tier"] == "DESK_HEAD_LIVE"
    assert "کومکس" in res_ai["meta"]["llm"]["reason_fa"]
    assert res_ai["relay_summary"]["60"]["tier"] == "DESK_HEAD_LIVE"
    assert res_ai["relay_summary"]["60"]["desk_model_name"] == desk_xau.BRAIN_COMBO_B_MODEL
    assert res_ai["predictions"]["60"]["model_name"] == desk_xau.BRAIN_COMBO_B_MODEL
    assert float(res_ai["predictions"]["60"]["pred_return_bps"]) != pytest.approx(
        float(res_past["predictions"]["60"]["pred_return_bps"])
    )


def test_call_desk_head_llm_gemini_helium_routing_and_openrouter_backup(monkeypatch):
    T = 1797200400  # non-weekend open epoch
    b0 = {
        str(h): {
            "pred_bps": 10.0, "sigma_bps": 40.0,
            "q10_bps": -41.0, "q50_bps": 10.0, "q90_bps": 61.0, "max_abs_bps": 80.0,
        }
        for h in HORIZONS
    }
    valid_reply = {
        "adjustments": {str(h): {"adj_bps": 5.0, "veto_neutral": False} for h in HORIZONS},
        "confidence_mult": 1.1,
        "reason_fa": "تأیید ملایم صعودی.",
    }
    gemini_seen = []
    openrouter_seen = []

    def _gemini_ok(**kwargs):
        gemini_seen.append(kwargs)
        return valid_reply, {"prompt_tokens": 500, "candidates_tokens": 120, "thoughts_tokens": 0}, None

    def _or_ok(**kwargs):
        openrouter_seen.append(kwargs)
        return valid_reply, {"prompt_tokens": 500, "candidates_tokens": 120, "billed_cost_usd": 0.0002}, None

    # 1) Primary Gemini Helium call succeeds with thinking_level='low'
    monkeypatch.setattr(llm_router, "call_gemini_json", _gemini_ok)
    monkeypatch.setattr(llm_router, "call_openrouter_json", _or_ok)
    monkeypatch.setattr(llm_router, "load_openrouter_api_key", lambda *a, **k: "or-fake")
    out_ok = desk_common.call_desk_head_llm(
        "MASTER", T, b0, {"desk": "MASTER"},
        use_llm=True, api_key="gem-fake",
        model_id=contracts.V33_MASTER_LLM_MODEL_ID,
        utc_date="2099-01-01",
    )
    assert out_ok["used"] is True
    assert out_ok["model_id"] == "models/gemini-4-helium"
    assert out_ok["llm_calls"] == 1
    assert len(gemini_seen) == 1
    assert gemini_seen[0]["thinking_level"] == "low"
    assert len(openrouter_seen) == 0

    # 2) When Gemini errors, automatically falls back to OpenRouter openai/gpt-6-luna
    gemini_seen.clear()
    openrouter_seen.clear()
    monkeypatch.setattr(
        llm_router, "call_gemini_json",
        lambda **kwargs: (None, {}, "http_503: unavailable"),
    )
    out_fb = desk_common.call_desk_head_llm(
        "MASTER", T, b0, {"desk": "MASTER"},
        use_llm=True, api_key="gem-fake",
        model_id=contracts.V33_MASTER_LLM_MODEL_ID,
        utc_date="2099-01-02",
    )
    assert out_fb["used"] is True
    assert out_fb["model_id"] == "openai/gpt-6-luna"
    assert out_fb["llm_calls"] == 2
    assert len(openrouter_seen) == 1
    assert openrouter_seen[0]["model_id"] == "openai/gpt-6-luna"


