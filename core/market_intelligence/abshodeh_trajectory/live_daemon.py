"""15-second always-in-RAM live Abshodeh trajectory daemon & loopback SSE/HTTP server.

Reads pure eligible Abshodeh offers strictly read-only from ``market-store.sqlite``
using an overlapping ``id > high_water_id - 200`` cursor to handle 1-2s arrival
reordering, steps the unbroken ``ContinuousOfferStreamState`` + ``OnlineTrajectoryPredictor``
in < 1 ms every 15 seconds, persists & auto-settles causally in ``trajectory_live.sqlite3``,
and pushes instant SSE updates to the standalone dark-mode Persian chart UI.

Zero imports from ``v4_brain``.
"""

from __future__ import annotations

from collections import deque
from datetime import datetime, timezone
from http import HTTPStatus
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import math
import os
from pathlib import Path
import queue
import sqlite3
import threading
import time
from typing import Any, Final
from urllib.parse import parse_qs, urlsplit
import urllib.parse

from .basis import STEP_SEC
from .bundle import (
    DEFAULT_BUNDLE_META_PATH,
    DEFAULT_BUNDLE_PATH,
    OnlineTrajectoryPredictor,
    load_trajectory_bundle,
)
from .clock import tehran_clock_info
from .live_store import DEFAULT_LIVE_LEDGER_DB, LiveTrajectoryStore
from .offer_stream import (
    ContinuousOfferStreamState,
    DEFAULT_LIVE_MARKET_STORE_DB,
    FEATURE_NAMES,
    fetch_live_market_store_offers,
)
from .web_ui import render_trajectory_dashboard_html, render_unauthorized_html

_IDX_MID_SPREAD: Final[int] = FEATURE_NAMES.index("mid_spread_bps")

DEFAULT_LATEST_JSON_PATH: Final[Path] = Path(
    "/srv/trading-bot/market-data/abshodeh-trajectory/latest_trajectory.json"
)
DEFAULT_SESSIONS_DB: Final[Path] = Path(
    "/srv/trading-bot/production-data/coin-intelligence/estimator-live/runtime/web_sessions.sqlite3"
)

_SECURITY_HEADERS: Final[tuple[tuple[str, str], ...]] = (
    ("X-Content-Type-Options", "nosniff"),
    ("X-Frame-Options", "SAMEORIGIN"),
    ("Referrer-Policy", "no-referrer"),
    (
        "Content-Security-Policy",
        "default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; "
        "connect-src 'self'; base-uri 'none'; frame-ancestors 'self'",
    ),
)


def _iso_utc(epoch_sec: int) -> str:
    return datetime.fromtimestamp(int(epoch_sec), tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def validate_dashboard_session_cookie(
    cookie_header: str,
    sessions_db: Path | None,
) -> str | None:
    """Validate operator ``coin_session_token`` read-only (fail-closed)."""
    if sessions_db is None:
        return "local"
    if not cookie_header:
        return None
    try:
        cookie = SimpleCookie(cookie_header)
        morsel = cookie.get("coin_session_token")
        token = morsel.value if morsel is not None else ""
    except Exception:
        return None
    if not token:
        return None
    try:
        q_path = urllib.parse.quote(str(Path(sessions_db).resolve()), safe="/:")
        con = sqlite3.connect(f"file:{q_path}?mode=ro", uri=True, timeout=5.0)
        try:
            row = con.execute(
                "SELECT username FROM web_sessions WHERE token = ? AND expires_at_utc > ?",
                (token, time.time()),
            ).fetchone()
        finally:
            con.close()
        return str(row[0]) if row and row[0] else None
    except Exception:
        return None


class SSEHub:
    """Non-blocking thread-safe SSE broadcast hub (slow browsers never stall ticks)."""

    def __init__(self, max_queue_size: int = 8) -> None:
        self._lock = threading.Lock()
        self._subs: set[queue.Queue[str]] = set()
        self._max_queue_size = int(max_queue_size)

    def subscribe(self) -> queue.Queue[str]:
        q: queue.Queue[str] = queue.Queue(maxsize=self._max_queue_size)
        with self._lock:
            self._subs.add(q)
        return q

    def unsubscribe(self, q: queue.Queue[str]) -> None:
        with self._lock:
            self._subs.discard(q)

    def client_count(self) -> int:
        with self._lock:
            return len(self._subs)

    def publish(self, event_name: str, payload: dict[str, Any]) -> None:
        msg = f"event: {event_name}\ndata: {json.dumps(payload, ensure_ascii=False, separators=(',', ':'))}\n\n"
        with self._lock:
            subs = list(self._subs)
        for q in subs:
            try:
                q.put_nowait(msg)
            except queue.Full:
                try:
                    q.get_nowait()
                except queue.Empty:
                    pass
                try:
                    q.put_nowait(msg)
                except queue.Full:
                    pass


def _build_trajectory_dict(
    *,
    origin_epoch: int,
    origin_mid_px: float,
    pred: dict[str, Any],
) -> dict[str, Any]:
    p10 = [round(float(v), 3) for v in pred["p10"]]
    p50 = [round(float(v), 3) for v in pred["p50"]]
    p90 = [round(float(v), 3) for v in pred["p90"]]
    hk50 = [round(float(v), 3) for v in pred["hawkes_p50"]]
    gr50 = [round(float(v), 3) for v in pred["gru_p50"]]
    return {
        "origin_epoch": int(origin_epoch),
        "origin_mid_px": float(origin_mid_px),
        "signal_tier": str(pred["signal_tier"]),
        "step_latency_ms": float(pred["step_latency_ms"]),
        "p10_bps": p10,
        "p50_bps": p50,
        "p90_bps": p90,
        "hawkes_p50_bps": hk50,
        "gru_p50_bps": gr50,
        "p50_price": [round(origin_mid_px * math.exp(b / 10_000.0)) for b in p50],
        "p10_price": [round(origin_mid_px * math.exp(b / 10_000.0)) for b in p10],
        "p90_price": [round(origin_mid_px * math.exp(b / 10_000.0)) for b in p90],
    }


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    os.replace(tmp, path)


class AbshodehTrajectoryEngine:
    """Always-in-RAM 15-second Abshodeh trajectory engine with hot bundle reload."""

    def __init__(
        self,
        *,
        bundle_path: Path | str = DEFAULT_BUNDLE_PATH,
        meta_path: Path | str = DEFAULT_BUNDLE_META_PATH,
        live_store_db: Path | str = DEFAULT_LIVE_MARKET_STORE_DB,
        ledger_db: Path | str = DEFAULT_LIVE_LEDGER_DB,
        latest_json_path: Path | str = DEFAULT_LATEST_JSON_PATH,
    ) -> None:
        self.bundle_path = Path(bundle_path)
        self.meta_path = Path(meta_path)
        self.live_store_db = Path(live_store_db)
        self.latest_json_path = Path(latest_json_path)
        self.store = LiveTrajectoryStore(ledger_db)
        self.sse_hub = SSEHub()
        self.lock = threading.RLock()

        self.stream = ContinuousOfferStreamState()
        self.predictor: OnlineTrajectoryPredictor | None = None
        self._bundle_mtime_ns: int = -1

        self.high_water_id: int = 0
        self._seen_ids: deque[int] = deque(maxlen=5_000)
        self._seen_id_set: set[int] = set()
        self.last_offer_ep: int = -1
        self.last_offer_lag_sec: float | None = None
        self.last_tick_epoch: int = -1
        self.last_step_latency_ms: float | None = None
        self.last_market_status: str = "INIT"
        self.last_active: dict[str, Any] = {"top_patterns": [], "net_fast_score": 0.0, "net_med_score": 0.0, "chop_ratio_30s": 0.0}
        self.last_drivers: list[dict[str, Any]] = []
        self.last_trajectory: dict[str, Any] | None = None
        self._recent_feats: deque[tuple[float, np.ndarray]] = deque(maxlen=120)
        self._last_prune_ep: int = 0
        self.latest_payload: dict[str, Any] = {}

    def _mark_seen(self, row_id: int) -> bool:
        """Return True if newly seen, False if duplicate."""
        if row_id in self._seen_id_set:
            return False
        if len(self._seen_ids) == self._seen_ids.maxlen:
            old = self._seen_ids.popleft()
            self._seen_id_set.discard(old)
        self._seen_ids.append(row_id)
        self._seen_id_set.add(row_id)
        if row_id > self.high_water_id:
            self.high_water_id = row_id
        return True

    def _load_or_reload_bundle(self, *, force: bool = False) -> bool:
        st_ns = self.bundle_path.stat().st_mtime_ns
        if not force and st_ns == self._bundle_mtime_ns and self.predictor is not None:
            return False
        bundle = load_trajectory_bundle(self.bundle_path, self.meta_path)
        new_pred = OnlineTrajectoryPredictor(bundle)
        # Re-warm Kalman/GRU hidden states mid-session on hot reload!
        if not force and self._recent_feats:
            for r_ts, r_feat in self._recent_feats:
                new_pred.step(r_feat, r_ts)
        self.predictor = new_pred
        self._bundle_mtime_ns = st_ns
        print(
            f"[daemon] Loaded bundle v={bundle.meta.get('model_version')} "
            f"trained_epoch={bundle.meta.get('trained_epoch')} "
            f"rewarmed={len(self._recent_feats) if not force else 0} "
            f"weights={bundle.meta.get('blend_weights')}",
            flush=True,
        )
        return True

    def _compose_payload(self, tick_epoch: int) -> dict[str, Any]:
        assert self.predictor is not None
        meta = self.predictor.bundle.meta
        ref_ep = self.last_trajectory["origin_epoch"] if self.last_trajectory else tick_epoch
        history = self.store.get_recent_ticks(since_epoch=ref_ep - 3_000, limit=260)
        hist_trails = self.store.get_historical_forecast_trails(ref_ep - 3_000, ref_ep)
        ghost = self.store.get_ghost_forecast(ref_ep, target_age_sec=300) if self.last_market_status == "OPEN" else None
        acc_24 = self.store.get_accuracy_summary(tick_epoch, hours=24)
        acc_7d = self.store.get_accuracy_summary(tick_epoch, hours=168)
        return {
            "tick_epoch": int(tick_epoch),
            "market_status": self.last_market_status,
            "offer_lag_sec": round(self.last_offer_lag_sec, 2) if self.last_offer_lag_sec is not None else None,
            "step_latency_ms": self.last_step_latency_ms,
            "last_offer_epoch": self.last_offer_ep if self.last_offer_ep > 0 else None,
            "trajectory": self.last_trajectory,
            "history_ticks": history,
            "historical_trails": hist_trails,
            "ghost_forecast": ghost,
            "active_patterns": self.last_active,
            "top_drivers": self.last_drivers,
            "accuracy_24h": acc_24,
            "accuracy_7d": acc_7d,
            "model_meta": {
                "model_version": meta.get("model_version"),
                "trained_epoch": meta.get("trained_epoch"),
                "blend_weights": meta.get("blend_weights"),
                "val_metrics": meta.get("val_metrics"),
                "total_offers": meta.get("total_offers"),
            },
        }

    def warmup(self, now_epoch: int | None = None, lookback_hours: float = 3.0) -> dict[str, Any]:
        """Replay recent hours chronologically to warm stream + GRU/Kalman states."""
        with self.lock:
            now_ep = int(now_epoch if now_epoch is not None else time.time())
            last_closed = ((now_ep - 3) // STEP_SEC) * STEP_SEC
            self._load_or_reload_bundle(force=True)
            self._recent_feats.clear()
            assert self.predictor is not None

            since_ep = now_ep - int(lookback_hours * 3_600)
            rows = fetch_live_market_store_offers(
                self.live_store_db,
                min_iso_utc=_iso_utc(since_ep),
                max_iso_utc=_iso_utc(last_closed),
            )
            rows.sort(key=lambda r: (r[1], r[0]))

            # If market is currently closed, still grab recent offers for context if available
            if not rows:
                rows = fetch_live_market_store_offers(
                    self.live_store_db,
                    min_iso_utc=_iso_utc(now_ep - 24 * 3_600),
                    max_iso_utc=_iso_utc(last_closed),
                )
                rows.sort(key=lambda r: (r[1], r[0]))

            self.stream = ContinuousOfferStreamState()
            self.predictor.reset_session()
            self._seen_ids.clear()
            self._seen_id_set.clear()
            self.high_water_id = 0

            backfill_since = last_closed - 3_000
            next_tick = -1
            offers_in_tick = 0
            last_pred_ep = -1

            def _warmup_emit(t_ep: int) -> None:
                nonlocal offers_in_tick, last_pred_ep
                if not tehran_clock_info(t_ep).is_open:
                    offers_in_tick = 0
                    return
                feat, mid_px, pn_age, active = self.stream.snapshot_features(float(t_ep))
                if not (math.isfinite(mid_px) and mid_px > 0.0) or pn_age > 300.0:
                    offers_in_tick = 0
                    return
                pred = self.predictor.step(feat, float(t_ep))  # type: ignore[union-attr]
                self._recent_feats.append((float(t_ep), feat.copy()))
                if t_ep >= backfill_since:
                    self.store.upsert_tick(t_ep, mid_px, float(feat[_IDX_MID_SPREAD]), pn_age, offers_in_tick, active)
                self.last_active = active
                self.last_drivers = pred["top_drivers"]
                self.last_step_latency_ms = pred["step_latency_ms"]
                self.last_trajectory = _build_trajectory_dict(origin_epoch=t_ep, origin_mid_px=mid_px, pred=pred)
                last_pred_ep = t_ep
                offers_in_tick = 0

            for row_id, ep_i, sub, side, px_f in rows:
                if next_tick < 0:
                    next_tick = ((ep_i // STEP_SEC) + 1) * STEP_SEC
                while ep_i > next_tick and next_tick <= last_closed:
                    _warmup_emit(next_tick)
                    next_tick += STEP_SEC
                if self._mark_seen(row_id):
                    self.stream.ingest_offer(float(ep_i), sub, side, px_f, allow_minor_jitter_sec=5.0)
                    offers_in_tick += 1
                    if ep_i > self.last_offer_ep:
                        self.last_offer_ep = ep_i

            if next_tick >= 0:
                while next_tick <= last_closed:
                    _warmup_emit(next_tick)
                    next_tick += STEP_SEC

            if self.last_offer_ep > 0:
                self.last_offer_lag_sec = max(0.0, float(now_ep - self.last_offer_ep))
            self.last_tick_epoch = last_closed
            clk = tehran_clock_info(last_closed)
            if not clk.is_open:
                self.last_market_status = "CLOSED"
            elif last_pred_ep == last_closed:
                self.last_market_status = "OPEN"
            else:
                self.last_market_status = "STALE"

            self.store.settle_pending_forecasts(last_closed)
            self._last_prune_ep = last_closed
            payload = self._compose_payload(last_closed)
            self.latest_payload = payload
            _atomic_write_json(self.latest_json_path, payload)
            print(
                f"[daemon] Warmup done: offers={len(rows):,} high_water_id={self.high_water_id} "
                f"status={self.last_market_status} tick={last_closed} lag={self.last_offer_lag_sec}",
                flush=True,
            )
            return payload

    def step_tick(self, tick_epoch: int) -> dict[str, Any]:
        """Advance live engine by one 15-second tick, settle, persist, and broadcast SSE."""
        with self.lock:
            tick_ep = int(tick_epoch)
            try:
                self._load_or_reload_bundle(force=False)
            except Exception as exc:
                print(f"[daemon] Bundle reload skipped due to error: {exc}", flush=True)
            assert self.predictor is not None

            min_id = max(0, self.high_water_id - 200) if self.high_water_id > 0 else None
            rows = fetch_live_market_store_offers(
                self.live_store_db,
                min_id=min_id,
                min_iso_utc=None if min_id is not None else _iso_utc(tick_ep - 600),
                max_iso_utc=_iso_utc(tick_ep),
            )
            rows.sort(key=lambda r: (r[1], r[0]))

            ingested = 0
            for row_id, ep_i, sub, side, px_f in rows:
                if not self._mark_seen(row_id):
                    continue
                self.stream.ingest_offer(float(ep_i), sub, side, px_f, allow_minor_jitter_sec=5.0)
                ingested += 1
                if ep_i > self.last_offer_ep:
                    self.last_offer_ep = ep_i

            if self.last_offer_ep > 0:
                self.last_offer_lag_sec = max(0.0, float(tick_ep - self.last_offer_ep))

            clk = tehran_clock_info(tick_ep)
            if clk.is_open:
                feat, mid_px, pn_age, active = self.stream.snapshot_features(float(tick_ep))
                if math.isfinite(mid_px) and mid_px > 0.0 and pn_age <= 300.0:
                    pred = self.predictor.step(feat, float(tick_ep))
                    self._recent_feats.append((float(tick_ep), feat.copy()))
                    meta = self.predictor.bundle.meta
                    self.store.upsert_tick(tick_ep, mid_px, float(feat[_IDX_MID_SPREAD]), pn_age, ingested, active)
                    self.store.upsert_forecast(
                        origin_epoch=tick_ep,
                        origin_mid_px=mid_px,
                        model_version=str(meta.get("model_version") or "abshodeh_traj_v1"),
                        trained_epoch=int(meta.get("trained_epoch") or 0),
                        signal_tier=str(pred["signal_tier"]),
                        step_latency_ms=float(pred["step_latency_ms"]),
                        p10=pred["p10"],
                        p50=pred["p50"],
                        p90=pred["p90"],
                        hawkes_p50=pred["hawkes_p50"],
                        gru_p50=pred["gru_p50"],
                        active_patterns=active.get("top_patterns", []),
                        top_drivers=pred["top_drivers"],
                    )
                    self.last_active = active
                    self.last_drivers = pred["top_drivers"]
                    self.last_step_latency_ms = float(pred["step_latency_ms"])
                    self.last_trajectory = _build_trajectory_dict(
                        origin_epoch=tick_ep, origin_mid_px=mid_px, pred=pred
                    )
                    self.last_market_status = "OPEN"
                else:
                    self.last_market_status = "STALE"
            else:
                self.last_market_status = "CLOSED"

            self.last_tick_epoch = tick_ep
            settle_stats = self.store.settle_pending_forecasts(tick_ep)
            if (tick_ep - self._last_prune_ep) >= 3_600:
                self.store.prune_old_rows(tick_ep, keep_days=14)
                self._last_prune_ep = tick_ep

            payload = self._compose_payload(tick_ep)
            self.latest_payload = payload
            _atomic_write_json(self.latest_json_path, payload)
            self.sse_hub.publish("tick", payload)
            if ingested > 0 or settle_stats["settled"] > 0 or settle_stats["closed_target"] > 0:
                print(
                    f"[tick] ep={tick_ep} status={self.last_market_status} new_offers={ingested} "
                    f"lat={self.last_step_latency_ms}ms settle={settle_stats} clients={self.sse_hub.client_count()}",
                    flush=True,
                )
            return payload

    def get_state_payload(self) -> dict[str, Any]:
        with self.lock:
            return dict(self.latest_payload)

    def get_health(self) -> dict[str, Any]:
        with self.lock:
            now_ep = int(time.time())
            meta = self.predictor.bundle.meta if self.predictor else {}
            return {
                "ok": self.predictor is not None and self.last_tick_epoch > 0,
                "market_status": self.last_market_status,
                "tick_epoch": self.last_tick_epoch,
                "lag_sec": max(0, now_ep - self.last_tick_epoch) if self.last_tick_epoch > 0 else None,
                "offer_lag_sec": round(self.last_offer_lag_sec, 2) if self.last_offer_lag_sec is not None else None,
                "step_latency_ms": self.last_step_latency_ms,
                "model_version": meta.get("model_version"),
                "trained_epoch": meta.get("trained_epoch"),
                "sse_clients": self.sse_hub.client_count(),
            }

    def run_forever(self, stop_event: threading.Event, settle_grace_sec: float = 2.5) -> None:
        while not stop_event.is_set():
            now_f = time.time()
            next_tick = ((int(now_f) // STEP_SEC) + 1) * STEP_SEC
            wait_s = max(0.2, (next_tick + settle_grace_sec) - now_f)
            if stop_event.wait(wait_s):
                break
            try:
                self.step_tick(next_tick)
            except Exception as exc:
                print(f"[daemon] ERROR on tick {next_tick}: {type(exc).__name__}: {exc}", flush=True)


def create_http_server(
    engine: AbshodehTrajectoryEngine,
    *,
    host: str = "127.0.0.1",
    port: int = 30488,
    sessions_db: Path | None = DEFAULT_SESSIONS_DB,
    base_path: str = "/trajectory",
) -> ThreadingHTTPServer:
    """Create loopback HTTP+SSE server protected by read-only dashboard session auth."""
    dashboard_bytes = render_trajectory_dashboard_html(base_path=base_path)
    unauth_bytes = render_unauthorized_html()

    class _Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        server_version = "AbshodehTrajectory/1"

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

        def _send_bytes(self, status: HTTPStatus, ctype: str, body: bytes) -> None:
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            for k, v in _SECURITY_HEADERS:
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(body)

        def _normalize_path(self) -> str:
            raw = urlsplit(self.path).path.rstrip("/") or "/"
            if raw == "/trajectory":
                return "/"
            if raw.startswith("/trajectory/"):
                return raw[len("/trajectory"):] or "/"
            return raw

        def do_GET(self) -> None:  # noqa: N802
            path = self._normalize_path()

            if path == "/healthz":
                body = json.dumps(engine.get_health(), ensure_ascii=False).encode("utf-8")
                self._send_bytes(HTTPStatus.OK, "application/json; charset=utf-8", body)
                return

            user = validate_dashboard_session_cookie(self.headers.get("Cookie", ""), sessions_db)
            if not user:
                if path.startswith("/api/"):
                    self._send_bytes(HTTPStatus.UNAUTHORIZED, "application/json; charset=utf-8", b'{"error":"unauthorized"}')
                else:
                    self._send_bytes(HTTPStatus.UNAUTHORIZED, "text/html; charset=utf-8", unauth_bytes)
                return

            if path == "/":
                self._send_bytes(HTTPStatus.OK, "text/html; charset=utf-8", dashboard_bytes)
                return

            if path == "/api/state":
                body = json.dumps(engine.get_state_payload(), ensure_ascii=False, separators=(",", ":")).encode("utf-8")
                self._send_bytes(HTTPStatus.OK, "application/json; charset=utf-8", body)
                return

            if path == "/api/forecast":
                qs = parse_qs(urlsplit(self.path).query)
                raw_ep = (qs.get("origin_epoch") or [""])[0].strip()
                try:
                    origin_ep = int(raw_ep)
                    if origin_ep <= 0:
                        raise ValueError("non-positive")
                except ValueError:
                    self._send_bytes(
                        HTTPStatus.BAD_REQUEST,
                        "application/json; charset=utf-8",
                        b'{"error":"invalid_origin_epoch"}',
                    )
                    return
                fc = engine.store.get_forecast_at_origin(origin_ep, tolerance_sec=30)
                if fc is None:
                    self._send_bytes(
                        HTTPStatus.NOT_FOUND,
                        "application/json; charset=utf-8",
                        b'{"error":"not_found"}',
                    )
                    return
                body = json.dumps(fc, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
                self._send_bytes(HTTPStatus.OK, "application/json; charset=utf-8", body)
                return

            if path == "/api/stream":
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                self.send_header("Cache-Control", "no-cache")
                self.send_header("Connection", "keep-alive")
                self.send_header("X-Accel-Buffering", "no")
                self.send_header("X-Content-Type-Options", "nosniff")
                self.end_headers()
                q = engine.sse_hub.subscribe()
                try:
                    snap = json.dumps(engine.get_state_payload(), ensure_ascii=False, separators=(",", ":"))
                    self.wfile.write(f"event: snapshot\ndata: {snap}\n\n".encode("utf-8"))
                    self.wfile.flush()
                    while True:
                        try:
                            msg = q.get(timeout=20.0)
                            self.wfile.write(msg.encode("utf-8"))
                            self.wfile.flush()
                        except queue.Empty:
                            self.wfile.write(b": keepalive\n\n")
                            self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError, OSError):
                    pass
                finally:
                    engine.sse_hub.unsubscribe(q)
                return

            self._send_bytes(HTTPStatus.NOT_FOUND, "application/json; charset=utf-8", b'{"error":"not_found"}')

    class _ReusableServer(ThreadingHTTPServer):
        allow_reuse_address = True
        daemon_threads = True

    return _ReusableServer((host, int(port)), _Handler)
