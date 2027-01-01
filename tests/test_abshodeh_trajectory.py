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
    PN_TOM,
    SIDE_BUY,
    SIDE_SELL,
    build_15s_dataset,
    fetch_live_market_store_offers,
)
from core.market_intelligence.abshodeh_trajectory.models import (
    CausalTCNTrajectoryModel,
    HawkesPropagatorKalmanModel,
    OOFPhysicsNeuralBlend,
    OnlineGRUTrajectoryModel,
)


def _open_tehran_epoch() -> int:
    # 2026-12-22 10:00Z = 13:30 Tehran (Tuesday, fully open, past warmup)
    return int(datetime(2026, 12, 22, 10, 0, 0, tzinfo=timezone.utc).timestamp())


def test_zero_imports_from_v4_brain() -> None:
    pkg_dir = REPO_ROOT / "core" / "market_intelligence" / "abshodeh_trajectory"
    py_files = list(pkg_dir.rglob("*.py")) + [
        REPO_ROOT / "scripts" / "train_abshodeh_trajectory_bundle.py",
        REPO_ROOT / "scripts" / "run_abshodeh_trajectory_daemon.py",
    ]
    assert len(py_files) >= 10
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


def _make_synth_data(n: int = 320, f_dim: int = 156, seed: int = 7) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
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
