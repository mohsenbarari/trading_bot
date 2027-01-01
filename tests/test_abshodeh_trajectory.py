"""Unit & strict causality tests for standalone 15-second Abshodeh trajectory engine.

Verifies:
1. Zero imports from ``core.market_intelligence.v4_brain``.
2. Cross-15-second-boundary continuity: offer sequences spanning ``12s -> 16s -> 28s -> 32s``
   trigger identical sequence/burst/dominance patterns without boundary chopping.
3. Bit-for-bit future-offer mutation invariance across ``ContinuousOfferStreamState`` AND
   all 3 model families (``HawkesPropagatorKalmanModel``, ``OnlineGRUTrajectoryModel``,
   ``CausalTCNTrajectoryModel``).
4. Strict ``P10 <= P50 <= P90`` ordering and finite outputs across all 60 points.
5. Exact online ``step_online`` vs batched ``predict_trajectory_batch`` equivalence for GRU.
"""

from __future__ import annotations

import ast
from datetime import datetime, timezone
import json
import math
from pathlib import Path
import sqlite3
import sys
import threading
import time
import urllib.error
import urllib.request

import numpy as np
import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from core.market_intelligence.abshodeh_trajectory import (
    ContinuousOfferStreamState,
    FEATURE_NAMES,
    HORIZON_STEPS,
    PATTERN_NAMES,
)
from core.market_intelligence.abshodeh_trajectory.bundle import (
    OnlineTrajectoryPredictor,
    TrajectoryBundle,
    load_trajectory_bundle,
    save_trajectory_bundle,
)
from core.market_intelligence.abshodeh_trajectory.live_daemon import (
    AbshodehTrajectoryEngine,
    create_http_server,
)
from core.market_intelligence.abshodeh_trajectory.live_store import LiveTrajectoryStore
from core.market_intelligence.abshodeh_trajectory.offer_stream import (
    CALENDAR_FEATURE_NAMES,
    PH_TOM,
    PN_TOM,
    SIDE_BUY,
    SIDE_SELL,
    SWIM,
    V2_STRUCTURAL_FEATURE_NAMES,
    WEEKDAY_CALENDAR_FEATURE_NAMES,
    build_15s_dataset,
    fetch_live_market_store_offers,
)
from core.market_intelligence.abshodeh_trajectory.models import (
    CausalTCNTrajectoryModel,
    HawkesPropagatorKalmanModel,
    OOFPhysicsNeuralBlend,
    OnlineGRUTrajectoryModel,
    ResidualHGBTrajectoryModel,
)


def _open_tehran_epoch() -> int:
    # 2026-12-22 10:00Z = 13:30 Tehran (Tuesday, fully open, past warmup)
    return int(datetime(2026, 12, 22, 10, 0, 0, tzinfo=timezone.utc).timestamp())


def test_zero_imports_from_v4_brain() -> None:
    pkg_dir = REPO_ROOT / "core" / "market_intelligence" / "abshodeh_trajectory"
    py_files = list(pkg_dir.rglob("*.py")) + [
        REPO_ROOT / "scripts" / "train_abshodeh_trajectory_bundle.py",
        REPO_ROOT / "scripts" / "run_abshodeh_trajectory_daemon.py",
        REPO_ROOT / "scripts" / "benchmark_abshodeh_v1_vs_v2.py",
    ]
    assert len(py_files) >= 12
    for pf in py_files:
        tree = ast.parse(pf.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module and "v4_brain" in node.module:
                raise AssertionError(f"{pf} must NOT import from v4_brain: {node.module}")
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if "v4_brain" in alias.name:
                        raise AssertionError(f"{pf} must NOT import v4_brain: {alias.name}")


def test_cross_15s_boundary_offer_continuity() -> None:
    t0 = _open_tehran_epoch()
    # Build a sequence of rising BUY offers that intentionally crosses 15s boundaries:
    # t0+12, t0+16, t0+20, t0+28, t0+32, t0+36  (spans THREE 15s buckets!)
    events_cross = [
        (t0 + 12, SIDE_BUY, 100_000_000.0),
        (t0 + 16, SIDE_BUY, 100_020_000.0),
        (t0 + 20, SIDE_BUY, 100_040_000.0),
        (t0 + 28, SIDE_BUY, 100_060_000.0),
        (t0 + 32, SIDE_BUY, 100_080_000.0),
        (t0 + 36, SIDE_BUY, 100_100_000.0),
    ]
    st = ContinuousOfferStreamState()
    # Emit 15s heartbeat readouts at t0+15, t0+30, t0+45 WITHOUT resetting!
    snapshots = []
    next_tick = t0 + 15
    for ts, sd, px in events_cross:
        while ts > next_tick:
            f, mid, _, _ = st.snapshot_features(float(next_tick))
            snapshots.append((next_tick, f, mid))
            next_tick += 15
        st.ingest_offer(float(ts), PN_TOM, sd, px)
    f_final, _, _, active = st.snapshot_features(float(t0 + 45))

    i_streak = FEATURE_NAMES.index("pat_BUY_STREAK_UP_30s")
    i_burst = FEATURE_NAMES.index("pat_OFFER_BURST_BUY_30s")
    i_dom = FEATURE_NAMES.index("pat_BUY_DOMINANCE_SEQ_30s")
    # Even though each 15s bucket had only 1-2 offers, the unbroken stream MUST fire all three!
    assert f_final[i_streak] > 0.0, "BUY_STREAK_UP failed across 15s boundary"
    assert f_final[i_burst] > 0.0, "OFFER_BURST_BUY failed across 15s boundary"
    assert f_final[i_dom] > 0.0, "BUY_DOMINANCE_SEQ failed across 15s boundary"
    assert active["net_fast_score"] > 0.0


def test_stream_future_offer_mutation_invariance() -> None:
    t0 = _open_tehran_epoch()
    base_events = [
        (t0 + 2, SIDE_BUY, 100_000_000.0),
        (t0 + 5, SIDE_SELL, 100_100_000.0),
        (t0 + 11, SIDE_BUY, 100_020_000.0),
        (t0 + 14, SIDE_BUY, 100_030_000.0),
    ]
    st_a = ContinuousOfferStreamState()
    st_b = ContinuousOfferStreamState()
    for ts, sd, px in base_events:
        st_a.ingest_offer(float(ts), PN_TOM, sd, px)
        st_b.ingest_offer(float(ts), PN_TOM, sd, px)
    fa, ma, aa, _ = st_a.snapshot_features(float(t0 + 15))
    fb, mb, ab, _ = st_b.snapshot_features(float(t0 + 15))

    # Now mutate st_b with huge future offers AFTER t0+15 (must not affect snapshot at t0+15!)
    for k in range(10):
        st_b.ingest_offer(float(t0 + 16 + k), PN_TOM, SIDE_SELL, 105_000_000.0 + k * 50_000.0)
    fb_check, _, _, _ = st_b.snapshot_features(float(t0 + 30))

    assert np.array_equal(fa, fb)
    assert ma == mb and aa == ab
    assert not np.array_equal(fa, fb_check)


def _make_synth_data(n: int = 320, f_dim: int = len(FEATURE_NAMES), seed: int = 7) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
    rng = np.random.default_rng(seed)
    X = rng.normal(0.0, 1.0, size=(n, f_dim)).astype(np.float32)
    sess = np.zeros(n, dtype=np.int32)
    sess[n // 2:] = 1
    # Inject small predictable signal from imb_30s & net_fast_score
    sig = 2.0 * X[:, FEATURE_NAMES.index("imb_30s")] + 0.8 * X[:, FEATURE_NAMES.index("net_fast_score")]
    tau = np.arange(1, HORIZON_STEPS + 1, dtype=np.float32) / float(HORIZON_STEPS)
    curve = 1.0 - np.exp(-tau * 4.0)
    Y = (sig[:, None] * curve[None, :] + rng.normal(0.0, 2.0, size=(n, HORIZON_STEPS))).astype(np.float32)
    valid = np.ones(n, dtype=bool)
    valid[n // 2 - 20:n // 2] = False
    return X, Y, sess, valid


@pytest.mark.parametrize("model_cls", [HawkesPropagatorKalmanModel, OnlineGRUTrajectoryModel, CausalTCNTrajectoryModel])
def test_model_causality_band_ordering_and_finiteness(model_cls) -> None:
    X, Y, sess, valid = _make_synth_data(n=360, seed=11)
    tr = slice(0, 220)
    va = slice(220, 360)
    if model_cls is HawkesPropagatorKalmanModel:
        model = model_cls()
    else:
        model = model_cls(seq_len=16, epochs=2, batch_size=32, train_stride=2, num_threads=2)
    model.fit(X[tr], Y[tr], sess[tr], valid[tr], X[va], Y[va], sess[va], valid[va])

    X_test = X[260:320].copy()
    s_test = np.zeros(len(X_test), dtype=np.int32)
    p10_a, p50_a, p90_a = model.predict_trajectory_batch(X_test, s_test)

    # Strict band ordering & finiteness
    assert p10_a.shape == (60, HORIZON_STEPS)
    assert np.all(np.isfinite(p10_a)) and np.all(np.isfinite(p50_a)) and np.all(np.isfinite(p90_a))
    assert np.all(p10_a <= p50_a + 1e-6)
    assert np.all(p50_a <= p90_a + 1e-6)

    # Future mutation invariance: drastically corrupt ALL features at t > t_cut (t_cut=35)
    t_cut = 35
    X_mut = X_test.copy()
    X_mut[t_cut + 1:] = 50.0
    p10_b, p50_b, p90_b = model.predict_trajectory_batch(X_mut, s_test)
    assert np.max(np.abs(p50_a[:t_cut + 1] - p50_b[:t_cut + 1])) == 0.0
    assert np.max(np.abs(p10_a[:t_cut + 1] - p10_b[:t_cut + 1])) == 0.0
    assert np.max(np.abs(p90_a[:t_cut + 1] - p90_b[:t_cut + 1])) == 0.0


def test_gru_online_step_matches_batched_session_rollout() -> None:
    X, Y, sess, valid = _make_synth_data(n=240, seed=23)
    m = OnlineGRUTrajectoryModel(seq_len=16, epochs=1, batch_size=32, train_stride=2, num_threads=2)
    m.fit(X[:140], Y[:140], sess[:140], valid[:140], X[140:240], Y[140:240], sess[140:240], valid[140:240])
    X_s = X[150:190]
    s_s = np.zeros(len(X_s), dtype=np.int32)
    p10_b, p50_b, p90_b = m.predict_trajectory_batch(X_s, s_s)
    h = None
    for t in range(len(X_s)):
        a, b, c, h = m.step_online(X_s[t], h)
        assert np.max(np.abs(a - p10_b[t])) < 1e-4
        assert np.max(np.abs(b - p50_b[t])) < 1e-4
        assert np.max(np.abs(c - p90_b[t])) < 1e-4


def test_blend_combines_and_orders_bands() -> None:
    X, Y, sess, valid = _make_synth_data(n=200, seed=5)
    m1 = HawkesPropagatorKalmanModel()
    m1.fit(X[:120], Y[:120], sess[:120], valid[:120], X[120:], Y[120:], sess[120:], valid[120:])
    pv = m1.predict_trajectory_batch(X[120:], sess[120:])
    blend = OOFPhysicsNeuralBlend(["M1", "M2"])
    ws = blend.fit_from_val_predictions([pv, (pv[0] - 1.0, pv[1] * 0.5, pv[2] + 1.0)], Y[120:], valid[120:])
    assert abs(sum(ws.values()) - 1.0) < 1e-3
    b10, b50, b90 = blend.combine([pv, pv])
    assert np.all(b10 <= b50 + 1e-6) and np.all(b50 <= b90 + 1e-6)


def test_hawkes_online_matches_batch_exact() -> None:
    X, Y, sess, valid = _make_synth_data(n=300, seed=31)
    m = HawkesPropagatorKalmanModel()
    m.fit(X[:180], Y[:180], sess[:180], valid[:180], X[180:], Y[180:], sess[180:], valid[180:])
    # Force non-zero Kalman gain to exercise online innovation recurrence across session reset
    m._kalman_gain = -0.35
    m._kalman_alpha = 0.25

    X_eval = X[200:260]
    s_eval = np.zeros(len(X_eval), dtype=np.int32)
    s_eval[30:] = 1
    p10_b, p50_b, p90_b = m.predict_trajectory_batch(X_eval, s_eval)

    k_state = None
    prev_sid = -1
    for i in range(len(X_eval)):
        if int(s_eval[i]) != prev_sid:
            k_state = None
            prev_sid = int(s_eval[i])
        a, b, c, k_state = m.step_online(X_eval[i], k_state)
        assert np.max(np.abs(a - p10_b[i])) < 1e-4
        assert np.max(np.abs(b - p50_b[i])) < 1e-4
        assert np.max(np.abs(c - p90_b[i])) < 1e-4

    drivers = m.explain_step_drivers(X_eval[0], top_k=5)
    assert len(drivers) > 0
    assert all(math.isfinite(d["bps_impact"]) and d["direction"] in ("UP", "DOWN") for d in drivers)


def test_bundle_save_load_roundtrip_and_meta_parity(tmp_path: Path) -> None:
    X, Y, sess, valid = _make_synth_data(n=240, seed=41)
    hk = HawkesPropagatorKalmanModel()
    hk.fit(X[:140], Y[:140], sess[:140], valid[:140], X[140:], Y[140:], sess[140:], valid[140:])
    gr = OnlineGRUTrajectoryModel(seq_len=16, epochs=1, batch_size=32, train_stride=2, num_threads=2)
    gr.fit(X[:140], Y[:140], sess[:140], valid[:140], X[140:], Y[140:], sess[140:], valid[140:])
    pv_h = hk.predict_trajectory_batch(X[140:], sess[140:])
    pv_g = gr.predict_trajectory_batch(X[140:], sess[140:])
    bl = OOFPhysicsNeuralBlend(["HAWKES_PROPAGATOR_KALMAN", "ONLINE_GRU_TRAJECTORY"])
    bl.fit_from_val_predictions([pv_h, pv_g], Y[140:], valid[140:])

    bundle = TrajectoryBundle(
        hawkes=hk,
        gru=gr,
        blend=bl,
        meta={"model_version": "test_v1", "trained_epoch": 1798600000, "p60_abs_5m_bps": 1.5, "p80_abs_5m_bps": 3.0},
    )
    b_path = tmp_path / "bundle_latest.pt"
    m_path = tmp_path / "bundle_meta.json"
    save_trajectory_bundle(bundle, b_path, m_path)
    loaded = load_trajectory_bundle(b_path, m_path)

    p1 = OnlineTrajectoryPredictor(bundle)
    p2 = OnlineTrajectoryPredictor(loaded)
    t0 = _open_tehran_epoch()
    for i in range(6):
        o1 = p1.step(X[180 + i], float(t0 + i * 15))
        o2 = p2.step(X[180 + i], float(t0 + i * 15))
        assert np.max(np.abs(o1["p50"] - o2["p50"])) == 0.0
        assert np.max(np.abs(o1["p10"] - o2["p10"])) == 0.0
        assert np.max(np.abs(o1["p90"] - o2["p90"])) == 0.0
        assert np.all(o2["p10"] <= o2["p50"] + 1e-6) and np.all(o2["p50"] <= o2["p90"] + 1e-6)

    # Session gap > 1800s must reset hidden states cleanly
    o_after_gap = p2.step(X[180], float(t0 + 5_000))
    p_fresh = OnlineTrajectoryPredictor(loaded)
    o_fresh = p_fresh.step(X[180], float(t0 + 5_000))
    assert np.max(np.abs(o_after_gap["p50"] - o_fresh["p50"])) == 0.0

    # Tampered meta.json trained_epoch MUST raise ValueError
    meta_data = json.loads(m_path.read_text(encoding="utf-8"))
    meta_data["trained_epoch"] += 99
    m_path.write_text(json.dumps(meta_data), encoding="utf-8")
    with pytest.raises(ValueError, match="trained_epoch mismatch"):
        load_trajectory_bundle(b_path, m_path)


def test_live_store_causal_settlement_and_immutability(tmp_path: Path) -> None:
    store = LiveTrajectoryStore(tmp_path / "traj.sqlite3")
    t0 = _open_tehran_epoch()
    base_px = 100_000_000.0
    p10 = np.full(HORIZON_STEPS, -8.0, dtype=np.float32)
    p50 = np.full(HORIZON_STEPS, 4.0, dtype=np.float32)
    p90 = np.full(HORIZON_STEPS, 16.0, dtype=np.float32)

    # Insert ticks for 0..960s with a +5 bps upward drift
    for k in range(0, 65):
        ep = t0 + k * 15
        px = base_px * math.exp((5.0 * k / 60.0) / 10_000.0)
        store.upsert_tick(ep, px, 2.0, 1.0, 3, {"top_patterns": []})

    store.upsert_forecast(
        origin_epoch=t0,
        origin_mid_px=base_px,
        model_version="v_test",
        trained_epoch=1,
        signal_tier="STRONG_UP",
        step_latency_ms=0.5,
        p10=p10, p50=p50, p90=p90,
        hawkes_p50=p50, gru_p50=p50,
        active_patterns=[], top_drivers=[],
    )

    # Before t0+900 closes: must stay PENDING
    s_early = store.settle_pending_forecasts(t0 + 600)
    assert s_early["settled"] == 0

    # At t0+900: must settle cleanly with signed post-target returns
    s_now = store.settle_pending_forecasts(t0 + 900)
    assert s_now["settled"] == 1

    # Re-upserting on settled origin_epoch MUST NOT overwrite settled values
    store.upsert_forecast(
        origin_epoch=t0,
        origin_mid_px=base_px,
        model_version="v_evil",
        trained_epoch=999,
        signal_tier="STRONG_DOWN",
        step_latency_ms=99.0,
        p10=-p90, p50=-p50, p90=-p10,
        hawkes_p50=-p50, gru_p50=-p50,
        active_patterns=[], top_drivers=[],
    )
    con = sqlite3.connect(str(tmp_path / "traj.sqlite3"))
    row = con.execute(
        "SELECT outcome_status, signal_tier, pred_5m_bps, actual_15m_bps, path_rmse_bps, path_cov80 "
        "FROM trajectory_forecasts WHERE origin_epoch = ?",
        (t0,),
    ).fetchone()
    con.close()
    assert row[0] == "SETTLED"
    assert row[1] == "STRONG_UP"
    assert abs(row[2] - 4.0) < 1e-3
    assert abs(row[3] - 5.0) < 0.05
    assert math.isfinite(row[4]) and row[5] == 1.0

    # Ghost forecast lookup (origin t0, queried at t0 + 300)
    ghost = store.get_ghost_forecast(t0 + 300, target_age_sec=300)
    assert ghost is not None and ghost["origin_epoch"] == t0
    acc = store.get_accuracy_summary(t0 + 1200, hours=24)
    assert acc["settled_count"] == 1
    assert acc["horizons"][2]["hit_rate_pct"] == 100.0

    # Realized historical trails must include strictly target_ep <= now_epoch
    trails = store.get_historical_forecast_trails(t0, t0 + 900)
    for h_lbl in ("1m", "3m", "5m", "10m", "15m"):
        assert len(trails[h_lbl]) == 1
        assert trails[h_lbl][0][1] == t0
        assert trails[h_lbl][0][2] == round(base_px * math.exp(4.0 / 10_000.0))
    trails_short = store.get_historical_forecast_trails(t0, t0 + 300)
    assert len(trails_short["5m"]) == 1 and len(trails_short["15m"]) == 0

    fc = store.get_forecast_at_origin(t0 + 10, tolerance_sec=30)
    assert fc is not None and fc["origin_epoch"] == t0
    assert len(fc["p50_price"]) == HORIZON_STEPS and len(fc["p10_price"]) == HORIZON_STEPS
    assert store.get_forecast_at_origin(t0 - 600, tolerance_sec=30) is None

    # Forecast whose +900s target lands after 22:00 Tehran must mark CLOSED_TARGET
    # 2026-12-22 18:20Z = 21:50 Tehran -> +15m = 22:05 Tehran (closed!)
    t_close = int(datetime(2026, 12, 22, 18, 20, 0, tzinfo=timezone.utc).timestamp())
    store.upsert_forecast(
        origin_epoch=t_close,
        origin_mid_px=base_px,
        model_version="v_test",
        trained_epoch=1,
        signal_tier="NEUTRAL",
        step_latency_ms=0.5,
        p10=p10, p50=p50, p90=p90,
        hawkes_p50=p50, gru_p50=p50,
        active_patterns=[], top_drivers=[],
    )
    sc = store.settle_pending_forecasts(t_close + 960)
    assert sc["closed_target"] == 1


def test_http_server_auth_and_api_endpoints(tmp_path: Path) -> None:
    # Prepare fake sessions DB with one valid and one expired token
    sessions_db = tmp_path / "web_sessions.sqlite3"
    con = sqlite3.connect(str(sessions_db))
    con.execute("CREATE TABLE web_sessions (token TEXT PRIMARY KEY, username TEXT NOT NULL, expires_at_utc REAL NOT NULL)")
    con.execute("INSERT INTO web_sessions VALUES ('tok_valid', 'op', ?)", (time.time() + 3600,))
    con.execute("INSERT INTO web_sessions VALUES ('tok_expired', 'op', ?)", (time.time() - 60,))
    con.commit()
    con.close()

    engine = AbshodehTrajectoryEngine(
        bundle_path=tmp_path / "missing.pt",
        meta_path=tmp_path / "missing.json",
        live_store_db=tmp_path / "missing_store.sqlite",
        ledger_db=tmp_path / "ledger.sqlite3",
        latest_json_path=tmp_path / "latest.json",
    )
    engine.last_tick_epoch = _open_tehran_epoch()
    engine.last_market_status = "OPEN"
    engine.latest_payload = {"tick_epoch": engine.last_tick_epoch, "market_status": "OPEN", "history_ticks": []}
    p_flat = np.zeros(HORIZON_STEPS, dtype=np.float32)
    engine.store.upsert_forecast(
        origin_epoch=engine.last_tick_epoch,
        origin_mid_px=100_000_000.0,
        model_version="v_test",
        trained_epoch=1,
        signal_tier="NEUTRAL",
        step_latency_ms=0.5,
        p10=p_flat - 5.0, p50=p_flat + 2.0, p90=p_flat + 9.0,
        hawkes_p50=p_flat, gru_p50=p_flat,
        active_patterns=[], top_drivers=[],
    )

    server = create_http_server(engine, host="127.0.0.1", port=0, sessions_db=sessions_db)
    port = server.server_address[1]
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    try:
        # 1. /healthz is 200 on loopback
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/healthz", timeout=5) as r:
            assert r.status == 200
            hj = json.loads(r.read().decode("utf-8"))
            assert hj["market_status"] == "OPEN"

        # 2. Unauthenticated / and /api/state and /api/forecast -> 401
        for path in ("/", "/api/state", f"/api/forecast?origin_epoch={engine.last_tick_epoch}"):
            with pytest.raises(urllib.error.HTTPError) as exc:
                urllib.request.urlopen(f"http://127.0.0.1:{port}{path}", timeout=5)
            assert exc.value.code == 401

        # 3. Expired cookie -> 401
        req_exp = urllib.request.Request(
            f"http://127.0.0.1:{port}/api/state",
            headers={"Cookie": "coin_session_token=tok_expired"},
        )
        with pytest.raises(urllib.error.HTTPError) as exc:
            urllib.request.urlopen(req_exp, timeout=5)
        assert exc.value.code == 401

        # 4. Valid cookie -> 200 HTML and JSON
        req_html = urllib.request.Request(
            f"http://127.0.0.1:{port}/",
            headers={"Cookie": "coin_session_token=tok_valid"},
        )
        with urllib.request.urlopen(req_html, timeout=5) as r:
            assert r.status == 200
            assert r.headers.get("X-Frame-Options") == "SAMEORIGIN"
            assert "frame-ancestors 'self'" in (r.headers.get("Content-Security-Policy") or "")
            body = r.read().decode("utf-8")
            assert 'dir="rtl"' in body and "traj-canvas" in body

        req_api = urllib.request.Request(
            f"http://127.0.0.1:{port}/api/state",
            headers={"Cookie": "coin_session_token=tok_valid"},
        )
        with urllib.request.urlopen(req_api, timeout=5) as r:
            assert r.status == 200
            aj = json.loads(r.read().decode("utf-8"))
            assert aj["tick_epoch"] == engine.last_tick_epoch

        # 5. Authenticated /api/forecast: 400 invalid, 404 missing, 200 found
        req_bad = urllib.request.Request(
            f"http://127.0.0.1:{port}/api/forecast?origin_epoch=abc",
            headers={"Cookie": "coin_session_token=tok_valid"},
        )
        with pytest.raises(urllib.error.HTTPError) as exc:
            urllib.request.urlopen(req_bad, timeout=5)
        assert exc.value.code == 400

        req_miss = urllib.request.Request(
            f"http://127.0.0.1:{port}/api/forecast?origin_epoch={engine.last_tick_epoch - 3600}",
            headers={"Cookie": "coin_session_token=tok_valid"},
        )
        with pytest.raises(urllib.error.HTTPError) as exc:
            urllib.request.urlopen(req_miss, timeout=5)
        assert exc.value.code == 404

        req_fc = urllib.request.Request(
            f"http://127.0.0.1:{port}/api/forecast?origin_epoch={engine.last_tick_epoch}",
            headers={"Cookie": "coin_session_token=tok_valid"},
        )
        with urllib.request.urlopen(req_fc, timeout=5) as r:
            assert r.status == 200
            fcj = json.loads(r.read().decode("utf-8"))
            assert fcj["origin_epoch"] == engine.last_tick_epoch
            assert len(fcj["p50_price"]) == HORIZON_STEPS
    finally:
        server.shutdown()
        server.server_close()
        t.join(timeout=3)


def test_conditional_physical_offers_excluded_from_live_reader_and_dataset(tmp_path: Path) -> None:
    t0 = _open_tehran_epoch()
    ms_db = tmp_path / "market-store.sqlite"
    con = sqlite3.connect(str(ms_db))
    con.execute(
        """
        CREATE TABLE market_observations (
            id INTEGER PRIMARY KEY,
            event_time_utc TEXT NOT NULL,
            instrument TEXT NOT NULL,
            source_code TEXT NOT NULL,
            event_type TEXT NOT NULL,
            quality_state TEXT NOT NULL,
            price_unit TEXT NOT NULL,
            settlement_term TEXT NOT NULL,
            trade_form TEXT NOT NULL,
            side TEXT NOT NULL,
            price_num REAL NOT NULL,
            is_conditional INTEGER NOT NULL
        )
        """
    )
    rows = [
        (1, "2026-12-22T10:00:01Z", "MELTED_GOLD_PRIVATE", "PRIVATE_GOLD_CHANNEL", "OFFER", "ELIGIBLE", "TOMAN_PER_MESGHAL_750", "TOMORROW", "PHYSICAL", "BUY", 109_000_000.0, 1),
        (2, "2026-12-22T10:00:02Z", "MELTED_GOLD_PRIVATE", "PRIVATE_GOLD_CHANNEL", "OFFER", "ELIGIBLE", "TOMAN_PER_MESGHAL_750", "TOMORROW", "PHYSICAL", "BUY", 109_100_000.0, 0),
        (3, "2026-12-22T10:00:03Z", "MELTED_GOLD_PRIVATE", "PRIVATE_GOLD_CHANNEL", "OFFER", "ELIGIBLE", "TOMAN_PER_MESGHAL_750", "TODAY", "PHYSICAL", "SELL", 109_200_000.0, 1),
        (4, "2026-12-22T10:00:04Z", "MELTED_GOLD_PRIVATE", "PRIVATE_GOLD_CHANNEL", "OFFER", "ELIGIBLE", "TOMAN_PER_MESGHAL_750", "TOMORROW", "PAPER_NORMAL", "BUY", 109_300_000.0, 0),
        (5, "2026-12-22T10:00:05Z", "MELTED_GOLD_PRIVATE", "PRIVATE_GOLD_CHANNEL", "OFFER", "ELIGIBLE", "TOMAN_PER_MESGHAL_750", "TOMORROW", "PAPER_SWIM", "SELL", 109_400_000.0, 1),
    ]
    con.executemany("INSERT INTO market_observations VALUES (?,?,?,?,?,?,?,?,?,?,?,?)", rows)
    con.commit()
    con.close()

    live_rows = fetch_live_market_store_offers(ms_db)
    got_ids = [r[0] for r in live_rows]
    assert got_ids == [2, 4], f"ALL conditional rows must be excluded, got ids={got_ids}"

    # Verify build_15s_dataset also drops conditional PHYSICAL rows when is_conditional exists
    ar_db = tmp_path / "clean_archive.sqlite3"
    acon = sqlite3.connect(str(ar_db))
    acon.execute(
        """
        CREATE TABLE abshodeh_offers (
            occurred_epoch INTEGER NOT NULL,
            settlement TEXT NOT NULL,
            trade_form TEXT NOT NULL,
            side TEXT NOT NULL,
            price_toman REAL NOT NULL,
            is_conditional INTEGER NOT NULL DEFAULT 0
        )
        """
    )
    acon.executemany(
        "INSERT INTO abshodeh_offers VALUES (?,?,?,?,?,?)",
        [
            (t0 + 1, "TOMORROW", "PHYSICAL", "BUY", 109_000_000.0, 1),
            (t0 + 2, "TOMORROW", "PHYSICAL", "BUY", 109_100_000.0, 0),
            (t0 + 3, "TOMORROW", "PAPER_NORMAL", "BUY", 109_300_000.0, 0),
            (t0 + 4, "TOMORROW", "PAPER_SWIM", "SELL", 109_400_000.0, 1),
        ],
    )
    acon.commit()
    acon.close()

    ds = build_15s_dataset(archive_db=ar_db, cache_path=None, log_progress=False)
    assert ds["offer_count"] == 2


def test_v2_mid_eliminates_stale_quote_lag() -> None:
    t0 = _open_tehran_epoch()
    st_v2 = ContinuousOfferStreamState(legacy_v1_mode=False)
    st_v1 = ContinuousOfferStreamState(legacy_v1_mode=True)
    # Simultaneous fresh book: BUY 100.0M, SELL 100.1M -> mid 100.05M, hs = 50k
    for st in (st_v2, st_v1):
        st.ingest_offer(float(t0), PN_TOM, SIDE_BUY, 100_000_000.0)
        st.ingest_offer(float(t0), PN_TOM, SIDE_SELL, 100_100_000.0)
    _, mid_v2_0, _, _ = st_v2.snapshot_features(float(t0))
    _, mid_v1_0, _, _ = st_v1.snapshot_features(float(t0))
    assert abs(mid_v2_0 - 100_050_000.0) < 1.0
    assert abs(mid_v1_0 - 100_050_000.0) < 1.0

    # 60s later, market jumps +50 bps and a fresh BUY arrives at 100.5M (SELL still stale at 100.1M!)
    st_v2.ingest_offer(float(t0 + 60), PN_TOM, SIDE_BUY, 100_500_000.0)
    _, mid_v2_60, _, _ = st_v2.snapshot_features(float(t0 + 60))
    # V2 exponential quote-age weighting tracks fresh BUY + hs (~100.54M), NOT stale 100.1M!
    assert abs(mid_v2_60 - 100_550_000.0) < 25_000.0


def test_v2_dsp_120s_and_lead_window_fixed() -> None:
    t0 = _open_tehran_epoch()
    st = ContinuousOfferStreamState(legacy_v1_mode=False)
    # Base PN_TOM = 100.0M, PH_TOM = 99.8M (-20 bps)
    st.ingest_offer(float(t0), PN_TOM, SIDE_BUY, 99_950_000.0)
    st.ingest_offer(float(t0), PN_TOM, SIDE_SELL, 100_050_000.0)
    st.ingest_offer(float(t0), PH_TOM, SIDE_BUY, 99_800_000.0)
    st.snapshot_features(float(t0))

    # Populate ticks every 15s up to t0+135, jumping PH_TOM up +20 bps at t0+135
    for k in range(1, 9):
        st.ingest_offer(float(t0 + k * 15), PN_TOM, SIDE_BUY, 99_950_000.0)
        st.ingest_offer(float(t0 + k * 15), PN_TOM, SIDE_SELL, 100_050_000.0)
        st.snapshot_features(float(t0 + k * 15))
    st.ingest_offer(float(t0 + 135), PH_TOM, SIDE_BUY, 100_000_000.0)
    f_135, _, _, _ = st.snapshot_features(float(t0 + 135))
    i_dsp = FEATURE_NAMES.index("dsp_ph_tom_120s")
    assert abs(f_135[i_dsp] - 20.0) < 2.0, f"Expected ~+20 bps 120s spread delta, got {f_135[i_dsp]}"

    # Test LEAD_SWIM_TO_PN_UP ignores 180s-old PN_TOM move and compares against recent 15-45s!
    st_lead = ContinuousOfferStreamState(legacy_v1_mode=False)
    st_lead.ingest_offer(float(t0), PN_TOM, SIDE_BUY, 100_000_000.0)
    # 160s later, PN_TOM already rallied +20 bps between t0 and t0+130, and stayed flat t0+130..t0+160
    st_lead.ingest_offer(float(t0 + 130), PN_TOM, SIDE_BUY, 100_200_000.0)
    st_lead.ingest_offer(float(t0 + 150), SWIM, SIDE_BUY, 100_300_000.0)
    st_lead.ingest_offer(float(t0 + 155), SWIM, SIDE_BUY, 100_400_000.0)  # +10 bps move in SWIM
    st_lead.ingest_offer(float(t0 + 160), PN_TOM, SIDE_BUY, 100_200_000.0)  # 0 bps in last 30s (vs +20 bps since t0!)
    f_lead, _, _, _ = st_lead.snapshot_features(float(t0 + 160))
    assert f_lead[FEATURE_NAMES.index("pat_LEAD_SWIM_TO_PN_UP_30s")] > 0.0


def test_v2_calendar_excluded_from_directional_predictions() -> None:
    X, Y, sess, valid = _make_synth_data(n=300, seed=55)
    tr, va = slice(0, 180), slice(180, 300)
    hk = HawkesPropagatorKalmanModel(exclude_calendar=True, zero_intercept=True, horizon_normalize=True)
    hk.fit(X[tr], Y[tr], sess[tr], valid[tr], X[va], Y[va], sess[va], valid[va])
    hk_oof = hk.predict_trajectory_batch(X[tr], sess[tr])[1]
    hk_va = hk.predict_trajectory_batch(X[va], sess[va])[1]

    rh = ResidualHGBTrajectoryModel(min_samples_leaf=10, max_iter=15, train_stride=1)
    rh.fit(X[tr], Y[tr], hk_oof, valid[tr], X[va], Y[va], hk_va, valid[va])
    rh._resid_scale = 0.5  # force non-zero residual to test invariance

    gr = OnlineGRUTrajectoryModel(seq_len=16, epochs=1, batch_size=32, train_stride=2, num_threads=2, exclude_calendar=True)
    gr.fit(X[tr], Y[tr], sess[tr], valid[tr], X[va], Y[va], sess[va], valid[va])

    X_eval = X[220:260].copy()
    X_mut = X_eval.copy()
    for cname in CALENDAR_FEATURE_NAMES:
        X_mut[:, FEATURE_NAMES.index(cname)] = 999.0
    s_eval = np.zeros(len(X_eval), dtype=np.int32)

    assert np.max(np.abs(hk.predict_trajectory_batch(X_eval, s_eval)[1] - hk.predict_trajectory_batch(X_mut, s_eval)[1])) == 0.0
    assert np.max(np.abs(rh.predict_residual_batch(X_eval) - rh.predict_residual_batch(X_mut))) == 0.0
    assert np.max(np.abs(gr.predict_trajectory_batch(X_eval, s_eval)[1] - gr.predict_trajectory_batch(X_mut, s_eval)[1])) == 0.0


def test_v2_custom_exclude_features_invariance() -> None:
    X, Y, sess, valid = _make_synth_data(n=300, seed=59)
    tr, va = slice(0, 180), slice(180, 300)
    hk_ex = HawkesPropagatorKalmanModel(exclude_features=WEEKDAY_CALENDAR_FEATURE_NAMES)
    hk_ex.fit(X[tr], Y[tr], sess[tr], valid[tr], X[va], Y[va], sess[va], valid[va])
    gr_ex = OnlineGRUTrajectoryModel(
        seq_len=16,
        epochs=1,
        batch_size=32,
        train_stride=2,
        num_threads=2,
        exclude_features=WEEKDAY_CALENDAR_FEATURE_NAMES,
    )
    gr_ex.fit(X[tr], Y[tr], sess[tr], valid[tr], X[va], Y[va], sess[va], valid[va])

    X_eval = X[220:260].copy()
    X_mut_wd = X_eval.copy()
    for cname in WEEKDAY_CALENDAR_FEATURE_NAMES:
        X_mut_wd[:, FEATURE_NAMES.index(cname)] = 999.0
    s_eval = np.zeros(len(X_eval), dtype=np.int32)

    assert np.max(np.abs(hk_ex.predict_trajectory_batch(X_eval, s_eval)[1] - hk_ex.predict_trajectory_batch(X_mut_wd, s_eval)[1])) == 0.0
    assert np.max(np.abs(gr_ex.predict_trajectory_batch(X_eval, s_eval)[1] - gr_ex.predict_trajectory_batch(X_mut_wd, s_eval)[1])) == 0.0
    assert "sin_day" in hk_ex._kept_base_names and "cos_day" in hk_ex._kept_base_names
    assert "sin_week" not in hk_ex._kept_base_names and "cos_week" not in hk_ex._kept_base_names

    hk_def = HawkesPropagatorKalmanModel()
    for cname in CALENDAR_FEATURE_NAMES + V2_STRUCTURAL_FEATURE_NAMES:
        assert cname in hk_def._kept_base_names, f"Default V2 Hawkes must keep {cname}"


def test_residual_hgb_causality_and_v2_bundle_roundtrip(tmp_path: Path) -> None:
    X, Y, sess, valid = _make_synth_data(n=260, seed=67)
    tr, va = slice(0, 160), slice(160, 260)
    hk = HawkesPropagatorKalmanModel()
    hk.fit(X[tr], Y[tr], sess[tr], valid[tr], X[va], Y[va], sess[va], valid[va])
    gr = OnlineGRUTrajectoryModel(seq_len=16, epochs=1, batch_size=32, train_stride=2, num_threads=2)
    gr.fit(X[tr], Y[tr], sess[tr], valid[tr], X[va], Y[va], sess[va], valid[va])

    rh = ResidualHGBTrajectoryModel(min_samples_leaf=10, max_iter=15, train_stride=1)
    rh.fit(X[tr], Y[tr], hk.predict_trajectory_batch(X[tr], sess[tr])[1], valid[tr], X[va], Y[va], hk.predict_trajectory_batch(X[va], sess[va])[1], valid[va])
    rh._resid_scale = 0.5

    # Batch vs online residual parity
    rb = rh.predict_residual_batch(X[200:220])
    for i in range(20):
        ro = rh.step_online_residual(X[200 + i])
        assert np.max(np.abs(ro - rb[i])) < 1e-5

    # Future mutation invariance
    X_m = X[200:220].copy()
    X_m[11:] = 50.0
    assert np.max(np.abs(rh.predict_residual_batch(X[200:220])[:11] - rh.predict_residual_batch(X_m)[:11])) == 0.0

    # V2 bundle roundtrip with ResidualHGB attached
    bl = OOFPhysicsNeuralBlend(["HAWKES_PROPAGATOR_KALMAN", "ONLINE_GRU_TRAJECTORY"])
    bl.fit_from_val_predictions([hk.predict_trajectory_batch(X[va], sess[va]), gr.predict_trajectory_batch(X[va], sess[va])], Y[va], valid[va])
    bundle = TrajectoryBundle(
        hawkes=hk, gru=gr, blend=bl, residual_hgb=rh,
        meta={"model_version": "test_v2", "trained_epoch": 1798800000, "p60_abs_5m_bps": 1.5, "p80_abs_5m_bps": 2.5},
    )
    bp, mp = tmp_path / "b.pt", tmp_path / "m.json"
    save_trajectory_bundle(bundle, bp, mp)
    loaded = load_trajectory_bundle(bp, mp)
    assert loaded.residual_hgb is not None
    p1, p2 = OnlineTrajectoryPredictor(bundle), OnlineTrajectoryPredictor(loaded)
    t0 = _open_tehran_epoch()
    for i in range(5):
        o1 = p1.step(X[200 + i], float(t0 + i * 15))
        o2 = p2.step(X[200 + i], float(t0 + i * 15))
        assert np.max(np.abs(o1["p50"] - o2["p50"])) == 0.0


def test_daemon_hot_reload_rewarms_predictor(tmp_path: Path) -> None:
    X, Y, sess, valid = _make_synth_data(n=200, seed=71)
    tr, va = slice(0, 120), slice(120, 200)
    hk = HawkesPropagatorKalmanModel()
    hk.fit(X[tr], Y[tr], sess[tr], valid[tr], X[va], Y[va], sess[va], valid[va])
    hk._kalman_gain = -0.35
    gr = OnlineGRUTrajectoryModel(seq_len=16, epochs=1, batch_size=32, train_stride=2, num_threads=2)
    gr.fit(X[tr], Y[tr], sess[tr], valid[tr], X[va], Y[va], sess[va], valid[va])
    bl = OOFPhysicsNeuralBlend(["HAWKES_PROPAGATOR_KALMAN", "ONLINE_GRU_TRAJECTORY"])
    bl.fit_from_val_predictions([hk.predict_trajectory_batch(X[va], sess[va]), gr.predict_trajectory_batch(X[va], sess[va])], Y[va], valid[va])
    bp, mp = tmp_path / "b.pt", tmp_path / "m.json"
    save_trajectory_bundle(TrajectoryBundle(hk, gr, bl, {"model_version": "v2", "trained_epoch": 100}), bp, mp)

    engine = AbshodehTrajectoryEngine(bundle_path=bp, meta_path=mp, live_store_db=tmp_path / "ms.sqlite", ledger_db=tmp_path / "l.sqlite", latest_json_path=tmp_path / "j.json")
    t0 = _open_tehran_epoch()
    for i in range(6):
        engine._recent_feats.append((float(t0 + i * 15), X[150 + i].copy()))
    assert engine._load_or_reload_bundle(force=False) is True
    assert engine.predictor is not None and engine.predictor.gru_h is not None
    assert engine.predictor.hawkes_state is not None and engine.predictor.hawkes_state.initialized is True
