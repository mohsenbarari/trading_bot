"""V4.0.1 Hardened Live Runner — incremental refresh, strict causality, full settlement & AI enforcement.

Guarantees:
- Incrementally refreshes local caches (OHLCV, Postgres offers, Yahoo 1h) before live runs
  when ``refresh_feeds=True`` and ``as_of_epoch is None``.
- Slices strictly ``<= ref_ep`` across Desk 5 news and Desks 1-4 market data.
- Masks BOTH stale (``age > 1800`` or future ``ep > latest_master_ep``) AND calendar-closed desks
  (including Friday AM Herat and weekend/maintenance XAU).
- Applies Desk 5 ``shock_mask_for_horizon`` band widening (1.6x on 30/60m, 1.25x on 120/240m).
- Runs ``ANALYST_PLUS_CRITIC`` AI review with rich context & daily budget cap when enabled,
  ACTUALLY applying ``DOWNGRADE_TO_FLAT``, ``CAUTION_REDUCE``, ``confidence_adj``, and ``band_multiplier``.
- Settles ALL 4 desks (including Desk 3 bubble via ``settle_bubble_ledger_rows``!), ALL
  ``pod_signals_ledger`` tables, AND ``MASTER`` using immutable ``ON CONFLICT`` ledgers.
- Never touches ``v33-brain/`` or live V3.5 services.
"""

from __future__ import annotations

from contextlib import closing
from datetime import datetime, timezone
import json
import math
import os
from pathlib import Path
import pickle
import sqlite3
import time
from typing import Any, Callable
import urllib.parse

import numpy as np

from .ai_agents import evaluate_ai_case, should_trigger_ai
from .bubble_parity import MODE_FRI_AM_EST_HERAT, MODE_NORMAL, MODE_WKND_XAU_CLOSED
from .clock_calendar import herat_market_state, tehran_clock_fields, xau_market_state
from .contracts import (
    DEFAULT_MACRO_V33_DB,
    DEFAULT_NEWS_V33_DB,
    DEFAULT_SOURCE_OHLCV_DB,
    ENGINE_VERSION,
    HORIZONS_MINUTES,
    HORIZON_FLAT_BPS,
    V4_DATA_DIR,
    V4_INTERMARKET_DB,
    V4_OHLCV_DB,
    V4_XAU_INSTITUTIONAL_DB,
    desk_db_path,
    v4_brain_lock,
)
from .data_feeds import sync_v4_live_feeds
from .db_store import (
    init_desk_db,
    init_master_db,
    insert_desk_head_signal,
    insert_market_state,
    insert_master_desk_input,
    insert_master_market_state,
    insert_master_signal,
    insert_pod_signal,
    log_master_audit,
    open_db,
    prune_audit_log,
    settle_bubble_ledger_rows,
    settle_ledger_rows,
)
from .desk_abshodeh_price import build_abshodeh_price_dataset
from .desk_bubble import build_bubble_dataset
from .desk_herat import build_herat_dataset
from .desk_news import (
    compute_causal_market_confirm_status,
    evaluate_desk_news_snapshot,
    load_legacy_macro_events_readonly,
    load_legacy_news_readonly,
    shock_mask_for_horizon,
    write_estimator_context_snapshot,
)
from .desk_xau import build_xau_dataset
from .modeling import coherent_direction
from .offer_engine import load_abshodeh_offers_arrays, scan_abshodeh_offers_chronological

_CANONICAL_VOL_CLOCK_ID = {
    "HERAT": "HERAT_VOL_CLOCK",
    "XAU": "XAU_VOL_CLOCK",
    "ABSHODEH": "BUBBLE_VOL_CLOCK",
    "ABSHODEH_PRICE": "ABPRICE_VOL_CLOCK",
}


def _tier_from_cutoffs(prob_up: float, agreement: float, cutoffs: dict[str, float] | None) -> str:
    conf = abs(float(prob_up) - 0.50) * (0.75 + 0.50 * max(0.0, min(1.0, float(agreement))))
    c = cutoffs or {}
    t_s = float(c.get("TIER_S_TOP15", 0.12))
    t_a = float(c.get("TIER_A_TOP25", 0.08))
    t_b = float(c.get("TIER_B_TOP50", 0.04))
    if conf >= t_s:
        return "TIER_S"
    if conf >= t_a:
        return "TIER_A"
    if conf >= t_b:
        return "TIER_B"
    return "STANDARD"


def _write_atomic_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2, allow_nan=False), encoding="utf-8")
    tmp.replace(path)


def _last_idx_le(epochs: np.ndarray, cutoff_ep: int) -> int:
    if len(epochs) == 0:
        return -1
    pos = int(np.searchsorted(epochs, int(cutoff_ep), side="right")) - 1
    return pos


def _apply_warmup_damping(
    pred_bps: float,
    prob_up: float,
    ql_bps: float,
    qh_bps: float,
    warmup_weight: float,
) -> tuple[float, float, float, float]:
    """Smoothly damp point/probability toward neutral and widen band during morning/reopen warmup.

    When ``warmup_weight >= 1.0``, returns inputs bit-for-bit unchanged.
    """
    w = float(warmup_weight) if math.isfinite(float(warmup_weight)) else 0.25
    w_clamped = max(0.0, min(1.0, w))
    if w_clamped >= 1.0:
        return pred_bps, prob_up, ql_bps, qh_bps
    scale = max(0.15, w_clamped)
    pr_d = pred_bps * scale
    pb_d = 0.50 + (prob_up - 0.50) * scale
    w_mult = 1.0 + 0.5 * (1.0 - w_clamped)
    lo_tail = max(0.0, pred_bps - ql_bps) * w_mult
    hi_tail = max(0.0, qh_bps - pred_bps) * w_mult
    return pr_d, pb_d, pr_d - lo_tail, pr_d + hi_tail


def _is_bool_like(val: Any) -> bool:
    return isinstance(val, bool) or type(val).__name__ in ("bool", "bool_")


def _live_adaptive_conformal_band(
    master_db: Path,
    horizon_min: int,
    fallback_hw: float,
    cqr_tail: list[float],
    pred_bps: float,
    ql_bps: float,
    qh_bps: float,
    *,
    as_of_epoch: int | None = None,
    min_origin_epoch: int = 0,
    engine_version: str = ENGINE_VERSION,
) -> tuple[float, float]:
    """Adjust 80% interval causally using RAW post-retrain settled CQR scores.

    Strictly filters ``origin_epoch > min_origin_epoch AND engine_version = ?`` so
    old-bundle settled rows NEVER evict a newly retrained bundle's ``cqr_scores_tail``
    (fixes H3!), over-fetches before filtering ``cqr_excluded``, and checks finiteness
    on every component BEFORE ``max(...)`` (eliminating the IEEE-754 ``max(x, nan)`` bypass!).
    """
    scores: list[float] = [
        float(s) for s in (cqr_tail or [])
        if not _is_bool_like(s) and isinstance(s, (int, float)) and math.isfinite(float(s))
    ]
    if master_db.exists():
        try:
            with open_db(master_db, read_only=True) as con:
                cap_ep = int(as_of_epoch) if as_of_epoch is not None else 2_147_483_647
                rows = con.execute(
                    """
                    SELECT actual_return_bps, payload_json
                    FROM master_signals_ledger
                    WHERE horizon_min = ? AND outcome_status = 'SETTLED'
                      AND actual_return_bps IS NOT NULL
                      AND origin_epoch > ?
                      AND engine_version = ?
                      AND settled_epoch <= ?
                    ORDER BY settled_epoch DESC LIMIT 720
                    """,
                    (int(horizon_min), int(min_origin_epoch), str(engine_version), cap_ep),
                ).fetchall()
                live_scores: list[float] = []
                for r in reversed(rows):
                    try:
                        pl = json.loads(r[1] or "{}")
                    except Exception:
                        continue
                    if not isinstance(pl, dict):
                        continue
                    if pl.get("cqr_excluded") is True:
                        continue
                    rq10 = pl.get("raw_q10_bps")
                    rq90 = pl.get("raw_q90_bps")
                    act_raw = r[0]
                    if rq10 is None or rq90 is None or act_raw is None:
                        continue
                    if _is_bool_like(rq10) or _is_bool_like(rq90) or _is_bool_like(act_raw):
                        continue
                    try:
                        rq10_f = float(rq10)
                        rq90_f = float(rq90)
                        act_f = float(act_raw)
                    except (TypeError, ValueError):
                        continue
                    if not (math.isfinite(rq10_f) and math.isfinite(rq90_f) and math.isfinite(act_f)):
                        continue
                    sc = max(rq10_f - act_f, act_f - rq90_f)
                    if math.isfinite(sc):
                        live_scores.append(sc)
                if live_scores:
                    scores = (scores + live_scores[-360:])[-360:]
        except Exception:
            pass
    if not (math.isfinite(pred_bps) and math.isfinite(ql_bps) and math.isfinite(qh_bps)):
        return ql_bps, qh_bps
    ql_bps = min(ql_bps, pred_bps)
    qh_bps = max(qh_bps, pred_bps)
    scores = scores[-360:]
    if len(scores) >= 25:
        m = len(scores)
        q_lvl = min(0.99, max(0.01, 0.80 * (m + 1.0) / m))
        adj = float(np.quantile(np.asarray(scores, dtype=np.float64), q_lvl))
        # Per-side 50% anti-collapse floor preserves skew & prevents negative CQR collapse
        min_lo_tail = 0.50 * max(0.0, pred_bps - ql_bps)
        min_hi_tail = 0.50 * max(0.0, qh_bps - pred_bps)
        lo_raw = ql_bps - adj
        hi_raw = qh_bps + adj
        lo = min(pred_bps, lo_raw, pred_bps - min_lo_tail)
        hi = max(pred_bps, hi_raw, pred_bps + min_hi_tail)
        return lo, hi
    return min(pred_bps, min(ql_bps, pred_bps - fallback_hw)), max(pred_bps, max(qh_bps, pred_bps + fallback_hw))


def run_v4_live_cycle(
    *,
    bundle_path: Path | str | None = None,
    data_dir: Path | str = V4_DATA_DIR,
    ohlcv_db: Path | str = V4_OHLCV_DB,
    source_ohlcv_db: Path | str = DEFAULT_SOURCE_OHLCV_DB,
    offer_cache_db: Path | str | None = None,
    herat_cache_db: Path | str | None = None,
    intermarket_db: Path | str = V4_INTERMARKET_DB,
    xau_inst_db: Path | str = V4_XAU_INSTITUTIONAL_DB,
    news_db: Path | str = DEFAULT_NEWS_V33_DB,
    macro_db: Path | str = DEFAULT_MACRO_V33_DB,
    enable_ai: bool = False,
    ai_policy: str = "CONFLICT_OR_SHOCK",
    ai_advisory_only: bool = True,
    news_advisory_only: bool = True,
    ai_call_fn: Callable[..., Any] | None = None,
    as_of_epoch: int | None = None,
    refresh_feeds: bool = True,
    use_recent_offer_window_sec: int = 3 * 86_400,
) -> dict[str, Any]:
    """Execute one isolated, hardened V4.0.1 cycle."""
    t0 = time.time()
    root = Path(data_dir)
    root.mkdir(parents=True, exist_ok=True)
    with v4_brain_lock(root, blocking=False) as got_lock:
        if not got_lock:
            return {
                "schema_version": "v4_master_latest_1",
                "engine_version": ENGINE_VERSION,
                "generated_utc": datetime.now(timezone.utc).isoformat(),
                "status": "LOCKED_SKIP",
                "origin_epoch": 0,
                "desk_errors": {},
            }
        return _run_v4_live_cycle_locked(
            t0=t0,
            root=root,
            bundle_path=bundle_path,
            ohlcv_db=ohlcv_db,
            source_ohlcv_db=source_ohlcv_db,
            offer_cache_db=offer_cache_db,
            herat_cache_db=herat_cache_db,
            intermarket_db=intermarket_db,
            xau_inst_db=xau_inst_db,
            news_db=news_db,
            macro_db=macro_db,
            enable_ai=enable_ai,
            ai_policy=ai_policy,
            ai_advisory_only=ai_advisory_only,
            news_advisory_only=news_advisory_only,
            ai_call_fn=ai_call_fn,
            as_of_epoch=as_of_epoch,
            refresh_feeds=refresh_feeds,
            use_recent_offer_window_sec=use_recent_offer_window_sec,
        )


def _run_v4_live_cycle_locked(
    *,
    t0: float,
    root: Path,
    bundle_path: Path | str | None,
    ohlcv_db: Path | str,
    source_ohlcv_db: Path | str,
    offer_cache_db: Path | str | None,
    herat_cache_db: Path | str | None,
    intermarket_db: Path | str,
    xau_inst_db: Path | str,
    news_db: Path | str,
    macro_db: Path | str,
    enable_ai: bool,
    ai_policy: str,
    ai_advisory_only: bool,
    news_advisory_only: bool,
    ai_call_fn: Callable[..., Any] | None,
    as_of_epoch: int | None,
    refresh_feeds: bool,
    use_recent_offer_window_sec: int,
) -> dict[str, Any]:
    bpath = Path(bundle_path) if bundle_path is not None else (root / "models" / "v4_bundle_latest.pkl")
    desk_errors: dict[str, str] = {}
    bundle_bak_used = False
    try:
        with bpath.open("rb") as fh:
            bundle = pickle.load(fh)
    except Exception as exc:
        bak_path = bpath.with_suffix(".pkl.bak")
        if bak_path.exists():
            with bak_path.open("rb") as fh:
                bundle = pickle.load(fh)
            bundle_bak_used = True
            desk_errors["BUNDLE_BAK_FALLBACK"] = f"{type(exc).__name__}: {exc}"
        else:
            raise

    horizons = tuple(int(h) for h in bundle.get("horizons", HORIZONS_MINUTES))
    ref_ep = int(as_of_epoch if as_of_epoch is not None else time.time())
    if bundle_bak_used:
        desk_errors.setdefault("BUNDLE_BAK_FALLBACK", "loaded .pkl.bak fallback")
    master_db = root / "master_v4_brain.sqlite3"
    init_master_db(master_db)
    if bundle_bak_used:
        with open_db(master_db) as con:
            log_master_audit(
                con, level="WARNING", event_code="BUNDLE_BAK_FALLBACK",
                message=f"Fell back to {bpath.with_suffix('.pkl.bak')} after primary bundle load failed",
                ts_epoch=ref_ep,
            )

    # 0. Incremental live feed refresh (incl. Twelve Data gated internally on open XAU!)
    feed_sync: dict[str, Any] = {"skipped": True}
    if refresh_feeds and as_of_epoch is None:
        try:
            feed_sync = sync_v4_live_feeds(
                data_dir=root,
                ohlcv_db=ohlcv_db,
                source_ohlcv_db=source_ohlcv_db,
                intermarket_db=intermarket_db,
                xau_inst_db=xau_inst_db,
                now_epoch=ref_ep,
                sync_postgres=True,
                sync_yahoo=True,
                sync_twelvedata=True,
            )
        except Exception as exc:
            feed_sync = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}

    # 1. Helper to evaluate Desk 5 causally at any epoch (zero intra-bucket future news leakage!)
    def _load_news_and_macro(cap_ep: int) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        n_items: list[dict[str, Any]] = []
        m_events: list[dict[str, Any]] = []
        if Path(news_db).exists():
            try:
                n_items = load_legacy_news_readonly(
                    news_db_path=news_db, since_epoch=cap_ep - 48 * 3_600, until_epoch=cap_ep
                )
            except Exception as exc:
                desk_errors["NEWS_LOAD"] = f"{type(exc).__name__}: {exc}"
        if Path(macro_db).exists():
            try:
                m_events = load_legacy_macro_events_readonly(macro_db_path=macro_db)
            except Exception as exc:
                desk_errors["MACRO_LOAD"] = f"{type(exc).__name__}: {exc}"
        return n_items, m_events

    news_items_wall, macro_events_wall = _load_news_and_macro(ref_ep)
    # Write ONLY estimator_context_snapshot.json on initial wall-clock check;
    # news_v4_desk.sqlite3 is persisted strictly once per aligned 15m bucket below (fixes H11!).
    news_res = evaluate_desk_news_snapshot(
        as_of_epoch=ref_ep,
        news_items=news_items_wall,
        macro_events=macro_events_wall,
        db_path=None,
        snapshot_path=None,
    )
    wall_shock_active = bool(
        news_res["l4_breaking_shock"]
        or (news_res.get("macro_state") or {}).get("in_release_window", False)
    )
    wall_mcs = compute_causal_market_confirm_status(
        ohlcv_db=ohlcv_db,
        as_of_epoch=ref_ep,
        shock_active=wall_shock_active,
    )
    news_res["estimator_snapshot"]["market_confirm_status"] = wall_mcs
    write_estimator_context_snapshot(
        news_res["estimator_snapshot"],
        output_path=root / "estimator_context_snapshot.json",
    )

    # Helper: rebuild v4_master_latest.json atomically from master_signals_ledger on skip paths
    def _refresh_or_rebuild_snapshot(
        snap_ep: int,
        *,
        status_label: str,
        settle_s: dict[str, Any],
        elapsed_s: float,
    ) -> dict[str, Any] | None:
        snap_path = root / "v4_master_latest.json"
        if snap_ep <= 0:
            return None
        try:
            existing_obj: dict[str, Any] | None = None
            if snap_path.exists():
                try:
                    raw_obj = json.loads(snap_path.read_text(encoding="utf-8"))
                    if (
                        isinstance(raw_obj, dict)
                        and raw_obj.get("schema_version") == "v4_master_latest_1"
                        and raw_obj.get("engine_version") == ENGINE_VERSION
                        and int(raw_obj.get("origin_epoch") or 0) == int(snap_ep)
                        and isinstance(raw_obj.get("horizons"), dict)
                        and all(str(h) in raw_obj["horizons"] for h in horizons)
                    ):
                        existing_obj = raw_obj
                except Exception:
                    existing_obj = None
            if existing_obj is not None:
                prev_errs = existing_obj.get("desk_errors") if isinstance(existing_obj.get("desk_errors"), dict) else {}
                merged_errs = {**prev_errs, **desk_errors}
                existing_obj["generated_utc"] = datetime.now(timezone.utc).isoformat()
                existing_obj["wall_l4_news_shock_active"] = bool(news_res["l4_breaking_shock"])
                existing_obj["wall_active_macro_release"] = bool((news_res.get("macro_state") or {}).get("in_release_window", False))
                existing_obj["market_confirm_status"] = wall_mcs
                existing_obj["desk_errors"] = merged_errs
                existing_obj["rebuilt_on_status"] = status_label
                existing_obj["feed_sync"] = feed_sync
                existing_obj["settlement"] = settle_s
                existing_obj["elapsed_sec"] = round(elapsed_s, 2)
                _write_atomic_json(snap_path, existing_obj)
                return existing_obj

            with open_db(master_db, read_only=True) as _mcon:
                rows_raw = _mcon.execute(
                    """
                    SELECT horizon_min, origin_price, pred_price, pred_return_bps,
                           pred_direction, pred_prob, q10_bps, q90_bps, payload_json, engine_version
                    FROM master_signals_ledger
                    WHERE origin_epoch = ?
                    ORDER BY horizon_min ASC, id ASC
                    """,
                    (int(snap_ep),),
                ).fetchall()
                ms_row = _mcon.execute(
                    "SELECT parity_mode FROM master_market_state WHERE origin_epoch = ?",
                    (int(snap_ep),),
                ).fetchone()
            if not rows_raw:
                return None
            # Keep latest row per horizon_min deterministically
            dedup_rows: dict[int, Any] = {int(r[0]): r for r in rows_raw}
            rows = [dedup_rows[k] for k in sorted(dedup_rows)]
            h_map: dict[str, Any] = {}
            spot_v = 0.0
            row_ver = ENGINE_VERSION
            for r in rows:
                h_i = int(r[0])
                spot_v = float(r[1])
                row_ver = str(r[9] or ENGINE_VERSION)
                try:
                    pl = json.loads(r[8] or "{}")
                except Exception:
                    pl = {}
                if not isinstance(pl, dict):
                    pl = {}
                h_map[str(h_i)] = {
                    "horizon_min": h_i,
                    "pred_return_bps": round(float(r[3]), 3),
                    "pred_price_toman": round(float(r[2]), 0),
                    "pred_direction": str(r[4]),
                    "prob_up": round(float(r[5]), 4),
                    "q10_bps": round(float(r[6]), 3) if r[6] is not None else round(float(r[3]), 3),
                    "q90_bps": round(float(r[7]), 3) if r[7] is not None else round(float(r[3]), 3),
                    "conviction_tier": str(pl.get("tier") or "STANDARD"),
                    "desk_conflict_bps": float(pl.get("conflict_bps") or 0.0),
                    "agreement": float(pl.get("agreement") or 0.0),
                    "pillar1_degraded": bool(pl.get("pillar1_degraded") or False),
                    "l4_news_shock_active": bool(pl.get("l4_news_shock_active") or False),
                    "active_macro_release": bool(pl.get("active_macro_release") or False),
                    "shock_mask": pl.get("shock_mask") or {},
                    "weights": pl.get("weights") or {},
                    "ai": pl.get("ai") or {"ai_used": False, "verdict": "SKIPPED"},
                }
            if not all(str(h) in h_map for h in horizons):
                return None
            clk_s = tehran_clock_fields(int(snap_ep))
            any_mask = any(bool((hm.get("shock_mask") or {}).get("mask_active")) for hm in h_map.values())
            any_l4 = any(bool(hm.get("l4_news_shock_active")) for hm in h_map.values())
            any_macro = any(bool(hm.get("active_macro_release")) for hm in h_map.values())
            rebuilt = {
                "schema_version": "v4_master_latest_1",
                "engine_version": row_ver,
                "generated_utc": datetime.now(timezone.utc).isoformat(),
                "origin_epoch": int(snap_ep),
                "tehran_dt_iso": clk_s["tehran_dt_iso"],
                "jalali_date": clk_s["jalali_date"],
                "spot_abshodeh_toman": spot_v,
                "parity_mode": str(ms_row[0]) if ms_row and ms_row[0] else MODE_NORMAL,
                "xau_open": bool(xau_market_state(int(snap_ep)).is_open),
                "herat_open": bool(herat_market_state(int(snap_ep)).is_open),
                "l4_news_shock_active": any_l4 or (any_mask and not any_macro),
                "active_macro_release": any_macro,
                "wall_l4_news_shock_active": bool(news_res["l4_breaking_shock"]),
                "wall_active_macro_release": bool((news_res.get("macro_state") or {}).get("in_release_window", False)),
                "market_confirm_status": wall_mcs,
                "feed_sync": feed_sync,
                "desk_errors": desk_errors,
                "rebuilt_on_status": status_label,
                "horizons": h_map,
                "settlement": settle_s,
                "elapsed_sec": round(elapsed_s, 2),
            }
            _write_atomic_json(snap_path, rebuilt)
            return rebuilt
        except Exception:
            return None

    # Closed-market early guard BEFORE building 4 heavy desk datasets / offer scans
    from .clock_calendar import abshodeh_market_state

    quick_ep = 0
    quick_spot_age = 999_999.0
    if Path(ohlcv_db).exists():
        try:
            q_odb = urllib.parse.quote(str(Path(ohlcv_db).resolve()), safe="/:")
            with closing(sqlite3.connect(f"file:{q_odb}?mode=ro", uri=True, timeout=15.0)) as _oc:
                _r = _oc.execute(
                    "SELECT MAX(bar_epoch) FROM minute_bars WHERE series_code = 'ABSHODEH_PAPER_TOMORROW' AND close > 0 AND bar_epoch <= ?",
                    (ref_ep - 60,),
                ).fetchone()
                if _r and _r[0] is not None:
                    q_last_close = int(_r[0]) + 60
                    quick_ep = (min(ref_ep, q_last_close + 900) // 900) * 900
                    # Match build_abshodeh_price_dataset causal spot_age_sec at quick_ep (max_age_sec=900)
                    _r2 = _oc.execute(
                        "SELECT MAX(bar_epoch) FROM minute_bars WHERE series_code = 'ABSHODEH_PAPER_TOMORROW' AND close > 0 AND bar_epoch <= ?",
                        (min(ref_ep, quick_ep) - 60,),
                    ).fetchone()
                    if _r2 and _r2[0] is not None:
                        quick_spot_age = float(quick_ep - (int(_r2[0]) + 60))
        except Exception:
            quick_ep = 0
            quick_spot_age = 999_999.0

    ab_open_wall = bool(abshodeh_market_state(ref_ep).is_open)
    if not ab_open_wall:
        settle_summary = _settle_all_ledgers(
            root, Path(ohlcv_db), master_db, ref_ep, quick_ep,
            bool(news_res["l4_breaking_shock"]),
            bool((news_res.get("macro_state") or {}).get("in_release_window", False)),
        )
        snap_ep = quick_ep
        if master_db.exists():
            try:
                with open_db(master_db, read_only=True) as _mcon:
                    _mr = _mcon.execute("SELECT MAX(origin_epoch) FROM master_signals_ledger").fetchone()
                    if _mr and _mr[0] is not None:
                        snap_ep = int(_mr[0])
            except Exception:
                pass
        if snap_ep > 0:
            _refresh_or_rebuild_snapshot(
                snap_ep, status_label="MARKET_CLOSED_SKIP",
                settle_s=settle_summary, elapsed_s=time.time() - t0,
            )
        return {
            "schema_version": "v4_master_latest_1",
            "engine_version": ENGINE_VERSION,
            "generated_utc": datetime.now(timezone.utc).isoformat(),
            "status": "MARKET_CLOSED_SKIP",
            "origin_epoch": quick_ep,
            "master_age_sec": round(float(ref_ep - quick_ep), 1) if quick_ep > 0 else None,
            "l4_news_shock_active": bool(news_res["l4_breaking_shock"]),
            "active_macro_release": bool((news_res.get("macro_state") or {}).get("in_release_window", False)),
            "feed_sync": feed_sync,
            "desk_errors": desk_errors,
            "settlement": settle_summary,
            "elapsed_sec": round(time.time() - t0, 2),
        }

    # Fast-path idempotency guard BEFORE building 4 heavy desk datasets / offer scans!
    h_placeholders = ",".join("?" for _ in horizons)
    if quick_ep > 0 and len(horizons) > 0 and 0.0 <= quick_spot_age <= 900.0 and bool(abshodeh_market_state(quick_ep).is_open):
        quick_age_sec = float(ref_ep - quick_ep) + quick_spot_age
        if quick_age_sec <= 1_800.0:
            with open_db(master_db, read_only=True) as _mcon:
                quick_h_cnt = int(
                    _mcon.execute(
                        f"SELECT COUNT(DISTINCT horizon_min) FROM master_signals_ledger WHERE origin_epoch = ? AND engine_version = ? AND horizon_min IN ({h_placeholders})",
                        (quick_ep, ENGINE_VERSION, *horizons),
                    ).fetchone()[0]
                )
            if quick_h_cnt >= len(horizons):
                settle_summary = _settle_all_ledgers(
                    root, Path(ohlcv_db), master_db, ref_ep, quick_ep,
                    bool(news_res["l4_breaking_shock"]),
                    bool((news_res.get("macro_state") or {}).get("in_release_window", False)),
                )
                _refresh_or_rebuild_snapshot(
                    quick_ep, status_label="ALREADY_WRITTEN_SKIP",
                    settle_s=settle_summary, elapsed_s=time.time() - t0,
                )
                return {
                    "schema_version": "v4_master_latest_1",
                    "engine_version": ENGINE_VERSION,
                    "generated_utc": datetime.now(timezone.utc).isoformat(),
                    "status": "ALREADY_WRITTEN_SKIP",
                    "origin_epoch": quick_ep,
                    "master_age_sec": round(quick_age_sec, 1),
                    "l4_news_shock_active": bool(news_res["l4_breaking_shock"]),
                    "active_macro_release": bool((news_res.get("macro_state") or {}).get("in_release_window", False)),
                    "feed_sync": feed_sync,
                    "desk_errors": desk_errors,
                    "settlement": settle_summary,
                    "elapsed_sec": round(time.time() - t0, 2),
                }

    # 2. Build Desk 1-4 datasets strictly <= ref_ep
    ab_cache = Path(offer_cache_db) if offer_cache_db is not None else (root / "archive_cache" / "abshodeh_offers_4m.sqlite3")
    if ab_cache.exists():
        offer_since = ref_ep - use_recent_offer_window_sec
        try:
            q_ac = urllib.parse.quote(str(ab_cache.resolve()), safe="/:")
            with closing(sqlite3.connect(f"file:{q_ac}?mode=ro", uri=True, timeout=10.0)) as ctmp:
                mx = ctmp.execute("SELECT MAX(occurred_epoch) FROM abshodeh_offers WHERE occurred_epoch <= ?", (int(ref_ep),)).fetchone()
                if mx and mx[0] is not None:
                    offer_since = min(offer_since, int(mx[0]) - use_recent_offer_window_sec)
        except Exception:
            pass
        ep_o, sub_o, sd_o, px_o = load_abshodeh_offers_arrays(
            cache_db=ab_cache, since_epoch=offer_since, until_epoch=ref_ep
        )
        shared_events = scan_abshodeh_offers_chronological(ep_o, sub_o, sd_o, px_o)
    else:
        shared_events = (np.empty(0, dtype=np.int64), np.empty(0, dtype=np.int8))

    hr_cache = Path(herat_cache_db) if herat_cache_db is not None else (root / "archive_cache" / "herat_offers_4m.sqlite3")
    desk_ds_map: dict[str, dict[str, Any]] = {}
    for dk, builder in (
        ("HERAT", lambda: build_herat_dataset(ohlcv_db=ohlcv_db, herat_cache_db=hr_cache, use_trade_quantity_weights=True, as_of_epoch=ref_ep)),
        ("XAU", lambda: build_xau_dataset(ohlcv_db=ohlcv_db, intermarket_db=intermarket_db, xau_inst_db=xau_inst_db, as_of_epoch=ref_ep)),
        ("ABSHODEH", lambda: build_bubble_dataset(ohlcv_db=ohlcv_db, shared_offer_events=shared_events, as_of_epoch=ref_ep)),
        ("ABSHODEH_PRICE", lambda: build_abshodeh_price_dataset(ohlcv_db=ohlcv_db, shared_offer_events=shared_events, as_of_epoch=ref_ep)),
    ):
        try:
            desk_ds_map[dk] = builder()
        except Exception as exc:
            desk_errors[dk] = f"{type(exc).__name__}: {exc}"

    if "ABSHODEH_PRICE" not in desk_ds_map or len(desk_ds_map["ABSHODEH_PRICE"]["grid_epochs"]) == 0:
        _settle_all_ledgers(
            root, Path(ohlcv_db), master_db, ref_ep, 0,
            bool(news_res["l4_breaking_shock"]),
            bool((news_res.get("macro_state") or {}).get("in_release_window", False)),
        )
        raise RuntimeError(f"ABSHODEH_PRICE dataset unavailable: {desk_errors}")

    d_ap = desk_ds_map["ABSHODEH_PRICE"]
    ap_idx = _last_idx_le(d_ap["grid_epochs"], ref_ep)
    if ap_idx < 0:
        raise RuntimeError("No ABSHODEH_PRICE grid epoch <= as_of_epoch")
    latest_master_ep = int(d_ap["grid_epochs"][ap_idx])
    latest_master_spot = float(d_ap["spot"][ap_idx])
    latest_master_spot_age = float(d_ap["spot_age_sec"][ap_idx])
    master_age_sec = float(ref_ep - latest_master_ep) + max(0.0, latest_master_spot_age)
    master_clk = tehran_clock_fields(latest_master_ep)

    # Stale-bar guard: NEVER overwrite historical rows or burn AI budget on stale bars!
    if master_age_sec > 1_800.0:
        settle_summary = _settle_all_ledgers(root, Path(ohlcv_db), master_db, ref_ep, latest_master_ep, bool(news_res["l4_breaking_shock"]), bool((news_res.get("macro_state") or {}).get("in_release_window", False)))
        with open_db(master_db, read_only=True) as _mcon:
            lr = _mcon.execute("SELECT MAX(origin_epoch) FROM master_signals_ledger").fetchone()
            last_db_ep = int(lr[0]) if lr and lr[0] is not None else 0
        if last_db_ep > 0:
            _refresh_or_rebuild_snapshot(
                last_db_ep, status_label="STALE_BAR_SKIP",
                settle_s=settle_summary, elapsed_s=time.time() - t0,
            )
        return {
            "schema_version": "v4_master_latest_1",
            "engine_version": ENGINE_VERSION,
            "generated_utc": datetime.now(timezone.utc).isoformat(),
            "status": "STALE_BAR_SKIP",
            "origin_epoch": latest_master_ep,
            "master_age_sec": round(master_age_sec, 1),
            "l4_news_shock_active": bool(news_res["l4_breaking_shock"]),
            "active_macro_release": bool((news_res.get("macro_state") or {}).get("in_release_window", False)),
            "feed_sync": feed_sync,
            "desk_errors": desk_errors,
            "settlement": settle_summary,
            "elapsed_sec": round(time.time() - t0, 2),
        }

    # Secondary idempotency guard (covers cases where latest_master_ep differs from quick_ep)
    existing_h_cnt = 0
    if len(horizons) > 0:
        with open_db(master_db, read_only=True) as _mcon:
            existing_h_cnt = int(
                _mcon.execute(
                    f"SELECT COUNT(DISTINCT horizon_min) FROM master_signals_ledger WHERE origin_epoch = ? AND engine_version = ? AND horizon_min IN ({h_placeholders})",
                    (latest_master_ep, ENGINE_VERSION, *horizons),
                ).fetchone()[0]
            )
    if existing_h_cnt >= len(horizons) and len(horizons) > 0:
        settle_summary = _settle_all_ledgers(root, Path(ohlcv_db), master_db, ref_ep, latest_master_ep, bool(news_res["l4_breaking_shock"]), bool((news_res.get("macro_state") or {}).get("in_release_window", False)))
        _refresh_or_rebuild_snapshot(
            latest_master_ep, status_label="ALREADY_WRITTEN_SKIP",
            settle_s=settle_summary, elapsed_s=time.time() - t0,
        )
        return {
            "schema_version": "v4_master_latest_1",
            "engine_version": ENGINE_VERSION,
            "generated_utc": datetime.now(timezone.utc).isoformat(),
            "status": "ALREADY_WRITTEN_SKIP",
            "origin_epoch": latest_master_ep,
            "master_age_sec": round(master_age_sec, 1),
            "l4_news_shock_active": bool(news_res["l4_breaking_shock"]),
            "active_macro_release": bool((news_res.get("macro_state") or {}).get("in_release_window", False)),
            "feed_sync": feed_sync,
            "desk_errors": desk_errors,
            "settlement": settle_summary,
            "elapsed_sec": round(time.time() - t0, 2),
        }

    # Causal Desk 5 evaluation pinned at latest_master_ep (aligned 15m bucket, persisted ONCE per bucket!);
    # on LIVE runs (as_of_epoch is None), propagate breaking shocks AND denials arriving in (latest_master_ep, ref_ep].
    causal_news_items = [it for it in news_items_wall if max(int(it.get("published_epoch") or 0), int(it.get("fetched_epoch") or 0)) <= latest_master_ep]
    news_db_p = desk_db_path("NEWS_EVENTS", base_dir=root)
    causal_news_preview = evaluate_desk_news_snapshot(
        as_of_epoch=latest_master_ep,
        news_items=causal_news_items,
        macro_events=macro_events_wall,
        db_path=None,
        snapshot_path=None,
    )
    causal_shock_active = bool(
        causal_news_preview["l4_breaking_shock"]
        or (causal_news_preview.get("macro_state") or {}).get("in_release_window", False)
    )
    causal_mcs = compute_causal_market_confirm_status(
        ohlcv_db=ohlcv_db,
        as_of_epoch=latest_master_ep,
        shock_active=causal_shock_active,
    )
    causal_news_res = evaluate_desk_news_snapshot(
        as_of_epoch=latest_master_ep,
        news_items=causal_news_items,
        macro_events=macro_events_wall,
        market_confirm_status=causal_mcs,
        db_path=news_db_p,
        snapshot_path=None,
    )
    l4_shock = bool(causal_news_res["l4_breaking_shock"])
    active_macro = bool((causal_news_res.get("macro_state") or {}).get("in_release_window", False))
    shock_headline = str((causal_news_res.get("estimator_snapshot") or {}).get("shock_headline_fa") or "")
    if as_of_epoch is None:
        wall_l4 = bool(news_res["l4_breaking_shock"])
        wall_macro = bool((news_res.get("macro_state") or {}).get("in_release_window", False))
        if wall_l4 and not l4_shock:
            l4_shock = True
            shock_headline = str((news_res.get("estimator_snapshot") or {}).get("shock_headline_fa") or shock_headline)
        elif l4_shock and not wall_l4:
            # Re-evaluate active causal shock with denials OR AI DENIED/CANCELLED updates arriving in (latest_master_ep, ref_ep].
            # Shift BOTH published_epoch/fetched_epoch AND ai_analyzed_epoch so causal AI gate admits the retraction (fixes H10!).
            from .desk_news import pre_ai_hygiene_filter as _pre_hyg
            intra_denials = []
            for it in news_items_wall:
                raw_a = it.get("ai_analyzed_epoch")
                try:
                    a_ep = int(raw_a) if raw_a is not None else 0
                except (TypeError, ValueError):
                    a_ep = 0
                arrived_ep = max(int(it.get("published_epoch") or 0), int(it.get("fetched_epoch") or 0), a_ep if a_ep <= ref_ep else 0)
                if arrived_ep <= latest_master_ep:
                    continue
                is_ai_den = (0 < a_ep <= ref_ep) and str(it.get("ai_event_status") or "").upper() in ("DENIED", "CANCELLED")
                if _pre_hyg(it).is_denial or is_ai_den:
                    it_d = dict(it)
                    it_d["published_epoch"] = latest_master_ep + 1
                    it_d["fetched_epoch"] = latest_master_ep + 1
                    it_d["cluster_published_epoch"] = latest_master_ep + 1
                    if is_ai_den:
                        it_d["ai_analyzed_epoch"] = latest_master_ep + 1
                    intra_denials.append(it_d)
            if intra_denials:
                re_res = evaluate_desk_news_snapshot(
                    as_of_epoch=latest_master_ep + 1,
                    news_items=causal_news_items + intra_denials,
                    macro_events=macro_events_wall,
                    db_path=None,
                    snapshot_path=None,
                )
                l4_shock = bool(re_res["l4_breaking_shock"])
                shock_headline = str((re_res.get("estimator_snapshot") or {}).get("shock_headline_fa") or "")
        if wall_macro:
            active_macro = True

    xau_open_now = bool(xau_market_state(latest_master_ep).is_open)
    herat_open_now = bool(herat_market_state(latest_master_ep).is_open)
    is_fri_am = (int(master_clk["jalali_weekday"]) == 6 and int(master_clk["tehran_hour"]) < 13)
    bb_di_pre = _last_idx_le(desk_ds_map["ABSHODEH"]["grid_epochs"], latest_master_ep) if "ABSHODEH" in desk_ds_map else -1
    bb_age_pre = float(latest_master_ep - int(desk_ds_map["ABSHODEH"]["grid_epochs"][bb_di_pre])) if bb_di_pre >= 0 else 999_999.0
    if bb_di_pre >= 0 and bb_age_pre <= 1_800.0 and "parity_modes" in desk_ds_map["ABSHODEH"]:
        parity_mode = str(desk_ds_map["ABSHODEH"]["parity_modes"][bb_di_pre])
    else:
        parity_mode = (
            MODE_FRI_AM_EST_HERAT if is_fri_am
            else (MODE_WKND_XAU_CLOSED if not xau_open_now else MODE_NORMAL)
        )

    # Write market_state_grid & VOL_CLOCK ONLY for desks that are OPEN and FRESH (never mutate history!)
    desk_idx_map: dict[str, int] = {}
    for dk, ds in desk_ds_map.items():
        di = _last_idx_le(ds["grid_epochs"], latest_master_ep)
        if di < 0:
            continue
        ep = int(ds["grid_epochs"][di])
        age_dk = float(latest_master_ep - ep) + max(0.0, float(ds["spot_age_sec"][di]))
        cal_open = xau_open_now if dk == "XAU" else (herat_open_now if dk == "HERAT" else True)
        if (not cal_open) or (age_dk > 1_800.0):
            continue
        desk_idx_map[dk] = di
        sp = float(ds["spot"][di])
        dbp = desk_db_path(dk, base_dir=root)
        init_desk_db(dbp)
        pm_str = str(ds["parity_modes"][di]) if dk == "ABSHODEH" and "parity_modes" in ds else parity_mode
        with open_db(dbp) as con:
            existing_ms = con.execute(
                "SELECT 1 FROM market_state_grid WHERE origin_epoch = ? AND desk_key = ?",
                (ep, dk),
            ).fetchone()
            # Never mutate historical lagging market_state_grid / VOL_CLOCK rows!
            if ep == latest_master_ep or existing_ms is None:
                insert_market_state(
                    con,
                    origin_epoch=ep,
                    desk_key=dk,
                    session=str(ds["sessions"][di]),
                    is_open=True,
                    warmup_phase=str(ds["warmup_phases"][di]),
                    warmup_weight=float(ds["warmup_weight"][di]),
                    spot_value=sp,
                    spot_source="V4_LIVE_CYCLE",
                    bar_age_sec=float(ds["spot_age_sec"][di]),
                    parity_mode=pm_str,
                    shock_mask_active=(l4_shock or active_macro),
                    vol_bps_60m=float(ds["vol_60m_bps"][di]),
                )
                for h_vc in horizons:
                    insert_pod_signal(
                        con, origin_epoch=ep, horizon_min=h_vc, desk_key=dk,
                        pod_id=_CANONICAL_VOL_CLOCK_ID[dk], model_id="v4_vol_clock_1",
                        pred_return_bps=0.0, pred_direction="NEUTRAL", pred_prob=0.5,
                        origin_value=sp, is_directional_vote=False,
                        shock_mask_active=(l4_shock or active_macro),
                    )

    # Write master_market_state ONCE per cycle
    bb_spot = float(desk_ds_map["ABSHODEH"]["spot"][desk_idx_map["ABSHODEH"]]) if "ABSHODEH" in desk_idx_map else None
    hr_spot = float(desk_ds_map["HERAT"]["spot"][desk_idx_map["HERAT"]]) if "HERAT" in desk_idx_map else None
    xau_spot = float(desk_ds_map["XAU"]["spot"][desk_idx_map["XAU"]]) if "XAU" in desk_idx_map else None
    with open_db(master_db) as con:
        insert_master_market_state(
            con,
            origin_epoch=latest_master_ep,
            abshodeh_spot=latest_master_spot,
            herat_spot=hr_spot,
            xau_spot=xau_spot,
            bubble_bps=bb_spot,
            parity_mode=parity_mode,
            parity_valid=(bb_spot is not None),
            shock_mask_active=(l4_shock or active_macro),
        )

    horizon_outputs: dict[str, Any] = {}
    settle_summary: dict[str, Any] = {}
    bundle_trained_ep = int(bundle.get("trained_epoch") or 0)
    prev_preshock_lo_tail = 0.0
    prev_preshock_hi_tail = 0.0
    cycle_exc: BaseException | None = None
    try:
        for h in sorted(horizons):
            # On partial-cycle crash retry, reuse already-committed Master horizon verbatim (no duplicate AI!)
            with open_db(master_db, read_only=True) as _mcon:
                m_existing = _mcon.execute(
                    """
                    SELECT origin_price, pred_price, pred_return_bps, pred_direction,
                           pred_prob, q10_bps, q90_bps, payload_json
                    FROM master_signals_ledger
                    WHERE origin_epoch = ? AND horizon_min = ? AND engine_version = ?
                    ORDER BY id DESC LIMIT 1
                    """,
                    (latest_master_ep, int(h), ENGINE_VERSION),
                ).fetchone()
            if m_existing is not None:
                try:
                    _pl = json.loads(m_existing[7] or "{}")
                except Exception:
                    _pl = {}
                if not isinstance(_pl, dict):
                    _pl = {}
                _mpr = float(m_existing[2])
                _mql = float(m_existing[5]) if m_existing[5] is not None else _mpr
                _mqh = float(m_existing[6]) if m_existing[6] is not None else _mpr
                _sm = _pl.get("shock_mask") or {}
                _sm_adv = bool(_sm.get("advisory_only"))
                if _sm_adv or ((not bool(_sm.get("mask_active"))) and float(_sm.get("band_multiplier") or 1.0) <= 1.0):
                    prev_preshock_lo_tail = max(prev_preshock_lo_tail, max(0.0, _mpr - _mql))
                    prev_preshock_hi_tail = max(prev_preshock_hi_tail, max(0.0, _mqh - _mpr))
                horizon_outputs[str(h)] = {
                    "horizon_min": h,
                    "pred_return_bps": round(_mpr, 3),
                    "pred_price_toman": round(float(m_existing[1]), 0),
                    "pred_direction": str(m_existing[3]),
                    "prob_up": round(float(m_existing[4]), 4),
                    "q10_bps": round(_mql, 3),
                    "q90_bps": round(_mqh, 3),
                    "conviction_tier": str(_pl.get("tier") or "STANDARD"),
                    "desk_conflict_bps": float(_pl.get("conflict_bps") or 0.0),
                    "agreement": float(_pl.get("agreement") or 0.0),
                    "pillar1_degraded": bool(_pl.get("pillar1_degraded") or False),
                    "l4_news_shock_active": bool(_pl.get("l4_news_shock_active") or False),
                    "active_macro_release": bool(_pl.get("active_macro_release") or False),
                    "shock_mask": _sm,
                    "weights": _pl.get("weights") or {},
                    "ai": _pl.get("ai") or {"ai_used": False, "verdict": "SKIPPED"},
                }
                continue

            desk_latest: dict[str, dict[str, Any]] = {}
            for dk, di in desk_idx_map.items():
                ds = desk_ds_map[dk]
                ep = int(ds["grid_epochs"][di])
                sp = float(ds["spot"][di])
                age_sec = float(latest_master_ep - ep) + max(0.0, float(ds["spot_age_sec"][di]))
                spec = bundle["desks"][dk][h]
                dispatch_map = spec.get("pod_dispatch") or {}
                pod_preds: list[float] = []
                pod_probs: list[float] = []
                dbp = desk_db_path(dk, base_dir=root)
                head_id_str = f"{dk}_HEAD_{spec['head_method']}"

                # ALWAYS compute raw undamped desk head outputs directly from pods (fixes C2:
                # zero double warmup damping from reading already-damped desk_head_ledger rows!)
                with open_db(dbp) as con:
                    existing_hd_flag = con.execute(
                        "SELECT 1 FROM desk_head_ledger WHERE origin_epoch = ? AND horizon_min = ? AND head_id = ?",
                        (ep, int(h), head_id_str),
                    ).fetchone() is not None
                    persist_desk = (ep == latest_master_ep) or (not existing_hd_flag)
                    for pnm in spec["pod_names"]:
                        pm = spec["pod_models"][pnm]
                        mode_d = dispatch_map.get(pnm) or ("OFFER_6D" if "OFFER_6D" in pnm else ("POD1" if "POD1" in pnm else "POD2"))
                        if mode_d == "OFFER_6D":
                            sc = spec["scorer_6d"]
                            ctx_last = {k: v[di : di + 1] for k, v in ds["ctx_6d"].items()}
                            Xp = np.hstack([sc.transform_scores(ds["pat_counts"][di : di + 1], ctx_last), np.log1p(ds["pat_counts"][di : di + 1])])
                        elif mode_d == "POD1":
                            Xp = ds["X_pod1"][di : di + 1]
                        else:
                            Xp = ds["X_pod2"][di : di + 1]
                        pr, ql, qh, pb = pm.predict(Xp)
                        pr_f, ql_f, qh_f, pb_f = float(pr[0]), float(ql[0]), float(qh[0]), float(pb[0])
                        pod_preds.append(pr_f)
                        pod_probs.append(pb_f)
                        if persist_desk:
                            pv = max(-2400.0, min(2400.0, sp + pr_f)) if dk == "ABSHODEH" else sp * math.exp(pr_f / 10_000.0)
                            insert_pod_signal(
                                con, origin_epoch=ep, horizon_min=h, desk_key=dk,
                                pod_id=pnm, model_id=f"v4_{pnm.lower()}",
                                origin_value=sp, pred_value=pv, pred_return_bps=pr_f,
                                pred_direction=coherent_direction(pr_f, pb_f, flat_bps=HORIZON_FLAT_BPS.get(int(h), 2.0)), pred_prob=pb_f,
                                q10_bps=min(pr_f, ql_f), q90_bps=max(pr_f, qh_f),
                                warmup_weight=float(ds["warmup_weight"][di]),
                                is_directional_vote=True,
                                shock_mask_active=(l4_shock or active_macro),
                            )

                    hd = spec["head"]
                    hpr, hql, hqh, hpb = hd.predict(np.asarray([pod_preds]), np.asarray([pod_probs]))
                    hpr_raw_f = float(hpr[0])
                    hpb_raw_f = float(hpb[0])
                    hql_raw_f = min(hpr_raw_f, float(hql[0]))
                    hqh_raw_f = max(hpr_raw_f, float(hqh[0]))
                    if persist_desk:
                        hpr_f, hpb_f, hql_f, hqh_f = _apply_warmup_damping(
                            hpr_raw_f, hpb_raw_f, hql_raw_f, hqh_raw_f, float(ds["warmup_weight"][di]),
                        )
                        hpv = max(-2400.0, min(2400.0, sp + hpr_f)) if dk == "ABSHODEH" else sp * math.exp(hpr_f / 10_000.0)
                        w_map = {spec["pod_names"][j]: round(float(hd.weights[j]), 4) for j in range(len(spec["pod_names"]))} if hd.weights is not None else {}
                        insert_desk_head_signal(
                            con, origin_epoch=ep, horizon_min=h, desk_key=dk,
                            head_id=head_id_str, model_id=f"v4_{dk.lower()}_head_1",
                            origin_value=sp, pred_value=hpv, pred_return_bps=hpr_f,
                            pred_direction=coherent_direction(hpr_f, hpb_f, flat_bps=HORIZON_FLAT_BPS.get(int(h), 2.0)), pred_prob=hpb_f,
                            q10_bps=min(hpr_f, hql_f), q90_bps=max(hpr_f, hqh_f),
                            weights=w_map,
                        )

                cal_open = (
                    xau_open_now if dk == "XAU"
                    else (herat_open_now if dk == "HERAT" else True)
                )
                is_fresh = bool(cal_open and 0.0 <= age_sec <= 1_800.0)
                desk_latest[dk] = {
                    "epoch": ep, "spot": sp, "pred": hpr_raw_f, "prob": hpb_raw_f,
                    "q10": min(hpr_raw_f, hql_raw_f), "q90": max(hpr_raw_f, hqh_raw_f),
                    "age": max(0.0, age_sec), "is_fresh": is_fresh,
                }

            # 3. Master Brain (TOPOLOGY_B_DIRECT_4DESK + STRUCTURAL_BLEND)
            mspec = bundle["master"][h]
            def _eff(dk_name: str) -> tuple[float, float, bool]:
                info = desk_latest.get(dk_name)
                if info is None or not info["is_fresh"]:
                    return 0.0, 0.5, False
                return float(info["pred"]), float(info["prob"]), True

            hr_p, hr_pb, hr_ok = _eff("HERAT")
            x_p, x_pb, x_ok = _eff("XAU")
            bb_p, bb_pb, bb_ok = _eff("ABSHODEH")
            ap_p, ap_pb, ap_ok = _eff("ABSHODEH_PRICE")

            Pm = np.array([[hr_p, x_p, bb_p, ap_p]], dtype=np.float64)
            Pbm = np.array([[hr_pb, x_pb, bb_pb, ap_pb]], dtype=np.float64)
            ctx_m = np.array([[
                float(d_ap["vol_60m_bps"][ap_idx]),
                0.0 if xau_open_now else 1.0,
                1.0 if is_fri_am else 0.0,
                1.0 if (l4_shock or active_macro) else 0.0,
            ]], dtype=np.float64)

            # STRUCTURAL_BLEND fallback: if an OPEN Pillar-1 leg is missing/errored, fall back alpha -> 0.0
            pillar1_degraded = (
                (herat_open_now and not hr_ok)
                or (xau_open_now and not x_ok)
                or (not bb_ok)
            )
            degraded_fallback_active = bool(mspec["combiner_method"] == "STRUCTURAL_BLEND" and pillar1_degraded and ap_ok)
            if degraded_fallback_active:
                mpr_f = ap_p
                mpb_f = ap_pb
                ap_info = desk_latest.get("ABSHODEH_PRICE", {})
                ap_q10 = ap_info.get("q10")
                ap_q90 = ap_info.get("q90")
                raw_q10_f = float(min(mpr_f, float(ap_q10) if ap_q10 is not None else (mpr_f - 25.0)))
                raw_q90_f = float(max(mpr_f, float(ap_q90) if ap_q90 is not None else (mpr_f + 25.0)))
                # Widen band 1.25x during Pillar-1 degradation fallback
                raw_q10_f = mpr_f - (mpr_f - raw_q10_f) * 1.25
                raw_q90_f = mpr_f + (raw_q90_f - mpr_f) * 1.25
                eff_weights = {"HERAT": 0.0, "XAU": 0.0, "ABSHODEH": 0.0, "ABSHODEH_PRICE": 1.0}
            else:
                m_pr, m_ql, m_qh, m_pb = mspec["combiner"].predict(Pm, Pbm, ctx=ctx_m)
                mpr_f = float(m_pr[0])
                mpb_f = float(m_pb[0])
                raw_q10_f = float(min(mpr_f, float(m_ql[0])))
                raw_q90_f = float(max(mpr_f, float(m_qh[0])))
                eff_weights = dict(mspec["weights"])
            mql_f, mqh_f = _live_adaptive_conformal_band(
                master_db, h, float(mspec.get("conformal_half_width_bps", 30.0)),
                list(mspec.get("cqr_scores_tail") or []), mpr_f, raw_q10_f, raw_q90_f,
                as_of_epoch=latest_master_ep,
                min_origin_epoch=bundle_trained_ep,
                engine_version=ENGINE_VERSION,
            )
            # Enforce pre-shock cross-horizon band non-inversion (e.g. h=240 tails >= h=120 tails, fixes H4!)
            cur_lo_tail = max(0.0, mpr_f - mql_f)
            cur_hi_tail = max(0.0, mqh_f - mpr_f)
            if cur_lo_tail < prev_preshock_lo_tail:
                cur_lo_tail = prev_preshock_lo_tail
                mql_f = mpr_f - cur_lo_tail
            if cur_hi_tail < prev_preshock_hi_tail:
                cur_hi_tail = prev_preshock_hi_tail
                mqh_f = mpr_f + cur_hi_tail
            prev_preshock_lo_tail = cur_lo_tail
            prev_preshock_hi_tail = cur_hi_tail

            # Smoothly damp point/prob and widen band during morning/reopen warmup
            mpr_f, mpb_f, mql_f, mqh_f = _apply_warmup_damping(
                mpr_f, mpb_f, min(mpr_f, mql_f), max(mpr_f, mqh_f), float(d_ap["warmup_weight"][ap_idx]),
            )

            # Apply Desk 5 shock widening AND short-horizon mask policy!
            # Default advisory-only mode preserves deterministic numeric forecast/bands/direction
            # while keeping estimator_context_snapshot.json and ledger/dashboard metadata intact.
            s_mask = {
                **shock_mask_for_horizon(h, l4_breaking_shock=l4_shock, active_macro_release=active_macro),
                "advisory_only": bool(news_advisory_only),
            }
            apply_news_mask = not bool(news_advisory_only)
            s_bm = float(s_mask["band_multiplier"])
            if apply_news_mask and s_bm > 1.0:
                mql_f = mpr_f - (mpr_f - mql_f) * s_bm
                mqh_f = mpr_f + (mqh_f - mpr_f) * s_bm

            structural = hr_p + x_p + bb_p
            conflict = abs(structural - ap_p)
            active_cnt = max(1, int(hr_ok) + int(x_ok) + int(bb_ok) + int(ap_ok))
            signs = [math.copysign(1.0, v) for v, ok in ((hr_p, hr_ok), (x_p, x_ok), (bb_p, bb_ok), (ap_p, ap_ok)) if ok and abs(v) > 0.1]
            agreement = abs(sum(signs)) / float(active_cnt)
            mdir = coherent_direction(mpr_f, mpb_f, flat_bps=HORIZON_FLAT_BPS.get(int(h), 2.0))
            tier = "STANDARD" if mdir == "FLAT" else _tier_from_cutoffs(mpb_f, agreement, mspec.get("tier_cutoffs"))

            mask_is_active = bool(apply_news_mask and s_mask.get("mask_active"))
            if mask_is_active:
                mpr_f = mpr_f * 0.25
                mpb_f = 0.50 + (mpb_f - 0.50) * 0.25
                mdir = "FLAT"
                tier = "STANDARD"
                mql_f = min(mpr_f, mql_f)
                mqh_f = max(mpr_f, mqh_f)

            # AI Analyst + Adversarial Critic layer (skipped when masked; safe try/except!)
            # Default advisory-only mode preserves deterministic numeric forecast/bands/direction.
            ai_out: dict[str, Any] = {
                "ai_used": False, "verdict": "SKIPPED_MASKED" if mask_is_active else "SKIPPED",
                "advisory_only": bool(ai_advisory_only),
                "band_multiplier": 1.0, "confidence_adj": 0.0, "trap_detected": False, "reasoning_fa": "",
            }
            if enable_ai and (not mask_is_active) and should_trigger_ai(
                ai_policy,
                desk_conflict_bps=conflict,
                l4_shock_active=(bool(l4_shock or active_macro) if apply_news_mask else False),
                conviction_tier=tier,
                minute_of_hour=int(master_clk["tehran_minute"]),
            ):
                try:
                    ai_out = evaluate_ai_case(
                        {
                            "horizon_min": h,
                            "tehran_dt_iso": master_clk["tehran_dt_iso"],
                            "jalali_date": master_clk["jalali_date"],
                            "parity_mode": parity_mode,
                            "bubble_bps": round(bb_spot, 2) if bb_spot is not None else None,
                            "herat_pred_bps": round(hr_p, 2),
                            "xau_pred_bps": round(x_p, 2),
                            "bubble_pred_bps": round(bb_p, 2),
                            "abprice_pred_bps": round(ap_p, 2),
                            "conflict_bps": round(conflict, 2),
                            "xau_closed": not xau_open_now,
                            "herat_closed_fri_am": is_fri_am,
                            "l4_news_shock": l4_shock,
                            "active_macro_release": active_macro,
                            "tehran_settlement_regime": causal_news_res.get("tehran_settlement_regime"),
                            "herat_settlement_regime": causal_news_res.get("herat_settlement_regime"),
                            "shock_headline_fa": shock_headline,
                            "master_pred_bps": round(mpr_f, 2),
                            "master_prob_up": round(mpb_f, 3),
                        },
                        mode="ANALYST_PLUS_CRITIC",
                        usage_db_path=master_db,
                        call_fn=ai_call_fn,
                    )
                    ai_out["advisory_only"] = bool(ai_advisory_only)
                except Exception as exc:
                    desk_errors[f"AI_H{h}"] = f"{type(exc).__name__}: {exc}"
                    ai_out = {
                        "ai_used": False, "verdict": "AI_ERROR",
                        "advisory_only": bool(ai_advisory_only),
                        "band_multiplier": 1.0, "confidence_adj": 0.0,
                        "trap_detected": False, "reasoning_fa": "",
                    }
                if ai_out.get("ai_used") and not ai_advisory_only:
                    bm_raw = ai_out.get("band_multiplier", 1.0)
                    bm = float(bm_raw) if (not _is_bool_like(bm_raw)) and isinstance(bm_raw, (int, float)) and math.isfinite(float(bm_raw)) else 1.0
                    bm = max(1.0, min(3.0, bm))
                    if bm > 1.0:
                        mql_f = mpr_f - (mpr_f - mql_f) * bm
                        mqh_f = mpr_f + (mqh_f - mpr_f) * bm
                    c_raw = ai_out.get("confidence_adj", 0.0)
                    c_adj = float(c_raw) if (not _is_bool_like(c_raw)) and isinstance(c_raw, (int, float)) and math.isfinite(float(c_raw)) else 0.0
                    c_adj = max(-0.25, min(0.25, c_adj))
                    verdict = str(ai_out.get("verdict") or "CONFIRM").upper()
                    if verdict == "DOWNGRADE_TO_FLAT":
                        hw = max(0.0, 0.5 * (mqh_f - mql_f))
                        mdir = "FLAT"
                        mpr_f = 0.0
                        mpb_f = 0.50
                        tier = "STANDARD"
                        mql_f = -hw
                        mqh_f = hw
                    else:
                        if verdict == "CAUTION_REDUCE":
                            c_adj = min(0.0, c_adj)
                            mpr_f = mpr_f * 0.60
                            mql_f = min(mpr_f, mql_f)
                            mqh_f = max(mpr_f, mqh_f)
                        forced_flat = False
                        if c_adj != 0.0 and mdir in ("UP", "DOWN"):
                            sign_d = 1.0 if mdir == "UP" else -1.0
                            dist = abs(mpb_f - 0.50)
                            new_dist = max(0.0, min(0.49, dist + c_adj))
                            if new_dist <= 1e-6:
                                mpb_f = 0.50
                                forced_flat = True
                            else:
                                mpb_f = 0.50 + sign_d * new_dist
                        if forced_flat:
                            mdir = "FLAT"
                            tier = "STANDARD"
                        else:
                            mdir = coherent_direction(mpr_f, mpb_f, flat_bps=HORIZON_FLAT_BPS.get(int(h), 2.0))
                            if mdir == "FLAT":
                                tier = "STANDARD"
                            else:
                                tier = _tier_from_cutoffs(mpb_f, agreement, mspec.get("tier_cutoffs"))
                                if verdict == "CAUTION_REDUCE" and tier in ("TIER_S", "TIER_A"):
                                    tier = "TIER_B"

            if mask_is_active:
                mdir = "FLAT"
                tier = "STANDARD"

            ai_model_label = ",".join(ai_out.get("models_used") or []) if ai_out.get("ai_used") else ""
            with open_db(master_db) as con:
                for dk, dp, dpb, dok in (
                    ("HERAT", hr_p, hr_pb, hr_ok),
                    ("XAU", x_p, x_pb, x_ok),
                    ("ABSHODEH", bb_p, bb_pb, bb_ok),
                    ("ABSHODEH_PRICE", ap_p, ap_pb, ap_ok),
                ):
                    dinfo = desk_latest.get(dk, {})
                    insert_master_desk_input(
                        con,
                        origin_epoch=latest_master_ep,
                        horizon_min=h,
                        desk_key=dk,
                        model_id="v4_desk_head_1",
                        desk_pred_return_bps=dp,
                        desk_pred_direction=coherent_direction(dp, dpb, flat_bps=HORIZON_FLAT_BPS.get(int(h), 2.0)),
                        desk_pred_prob=dpb,
                        desk_q10_bps=dinfo.get("q10"),
                        desk_q90_bps=dinfo.get("q90"),
                        desk_age_sec=float(dinfo.get("age", 999_999.0)),
                        is_fresh=dok,
                        weight_used=float(eff_weights.get(dk, 0.0)),
                    )
                insert_master_signal(
                    con,
                    origin_epoch=latest_master_ep,
                    horizon_min=h,
                    model_id=f"v4_{mspec['topology']}_{mspec['combiner_method']}",
                    origin_price=latest_master_spot,
                    pred_price=latest_master_spot * math.exp(mpr_f / 10_000.0),
                    pred_return_bps=mpr_f,
                    pred_direction=mdir,
                    pred_prob=mpb_f,
                    q10_bps=min(mpr_f, mql_f),
                    q90_bps=max(mpr_f, mqh_f),
                    ai_used=bool(ai_out.get("ai_used")),
                    ai_model_id=ai_model_label,
                    payload={
                        "tier": tier,
                        "agreement": round(agreement, 3),
                        "conflict_bps": round(conflict, 2),
                        "raw_q10_bps": round(raw_q10_f, 3),
                        "raw_q90_bps": round(raw_q90_f, 3),
                        "warmup_weight": round(float(d_ap["warmup_weight"][ap_idx]), 4),
                        "cqr_excluded": bool(
                            float(d_ap["warmup_weight"][ap_idx]) < 1.0
                            or pillar1_degraded
                            or mask_is_active
                        ),
                        "pillar1_degraded": pillar1_degraded,
                        "l4_news_shock_active": l4_shock,
                        "active_macro_release": active_macro,
                        "weights": eff_weights,
                        "shock_mask": s_mask,
                        "ai": ai_out,
                    },
                )

            horizon_outputs[str(h)] = {
                "horizon_min": h,
                "pred_return_bps": round(mpr_f, 3),
                "pred_price_toman": round(latest_master_spot * math.exp(mpr_f / 10_000.0), 0),
                "pred_direction": mdir,
                "prob_up": round(mpb_f, 4),
                "q10_bps": round(min(mpr_f, mql_f), 3),
                "q90_bps": round(max(mpr_f, mqh_f), 3),
                "conviction_tier": tier,
                "desk_conflict_bps": round(conflict, 2),
                "agreement": round(agreement, 3),
                "pillar1_degraded": pillar1_degraded,
                "l4_news_shock_active": l4_shock,
                "active_macro_release": active_macro,
                "shock_mask": s_mask,
                "weights": eff_weights,
                "ai": ai_out,
            }
    except BaseException as _exc:
        cycle_exc = _exc
        raise
    finally:
        # 4. In-place settlement ALWAYS runs across ALL 4 desks, ALL pod ledgers & MASTER
        #    without masking an original cycle exception!
        try:
            settle_summary = _settle_all_ledgers(root, Path(ohlcv_db), master_db, ref_ep, latest_master_ep, l4_shock, active_macro)
        except Exception as _settle_exc:
            if cycle_exc is None:
                raise
            desk_errors["SETTLEMENT_ERROR"] = f"{type(_settle_exc).__name__}: {_settle_exc}"

    snapshot = {
        "schema_version": "v4_master_latest_1",
        "engine_version": ENGINE_VERSION,
        "generated_utc": datetime.now(timezone.utc).isoformat(),
        "origin_epoch": latest_master_ep,
        "tehran_dt_iso": master_clk["tehran_dt_iso"],
        "jalali_date": master_clk["jalali_date"],
        "spot_abshodeh_toman": latest_master_spot,
        "parity_mode": parity_mode,
        "xau_open": xau_open_now,
        "herat_open": herat_open_now,
        "l4_news_shock_active": l4_shock,
        "active_macro_release": active_macro,
        "market_confirm_status": wall_mcs,
        "feed_sync": feed_sync,
        "desk_errors": desk_errors,
        "horizons": horizon_outputs,
        "settlement": settle_summary,
        "elapsed_sec": round(time.time() - t0, 2),
    }
    _write_atomic_json(root / "v4_master_latest.json", snapshot)
    return snapshot


def _settle_all_ledgers(
    root: Path,
    ohlcv_db: Path,
    master_db: Path,
    ref_ep: int,
    latest_master_ep: int,
    l4_shock: bool,
    active_macro: bool,
) -> dict[str, Any]:
    q_odb = urllib.parse.quote(str(Path(ohlcv_db).resolve()), safe="/:")
    ocon = sqlite3.connect(f"file:{q_odb}?mode=ro", uri=True, timeout=15.0)
    settle_summary: dict[str, Any] = {}
    try:
        for dk, sc in (
            ("HERAT", "HERAT_PAPER_TOMORROW"),
            ("XAU", "XAUUSD"),
            ("ABSHODEH_PRICE", "ABSHODEH_PAPER_TOMORROW"),
        ):
            dbp = desk_db_path(dk, base_dir=root)
            if dbp.exists():
                with open_db(dbp) as con:
                    hd_s = settle_ledger_rows(con, table="desk_head_ledger", ohlcv_con=ocon, series_code=sc, as_of_epoch=ref_ep, max_target_lag_sec=600)
                    pd_s = settle_ledger_rows(con, table="pod_signals_ledger", ohlcv_con=ocon, series_code=sc, as_of_epoch=ref_ep, max_target_lag_sec=600)
                    prune_audit_log(con, "desk_audit_log", now_epoch=ref_ep)
                    settle_summary[dk] = {"head": hd_s, "pods": pd_s}

        bb_db = desk_db_path("ABSHODEH", base_dir=root)
        if bb_db.exists():
            with open_db(bb_db) as con:
                hd_b = settle_bubble_ledger_rows(con, table="desk_head_ledger", ohlcv_con=ocon, as_of_epoch=ref_ep, max_target_lag_sec=600, use_log_bubble=True)
                pd_b = settle_bubble_ledger_rows(con, table="pod_signals_ledger", ohlcv_con=ocon, as_of_epoch=ref_ep, max_target_lag_sec=600, use_log_bubble=True)
                prune_audit_log(con, "desk_audit_log", now_epoch=ref_ep)
                settle_summary["ABSHODEH"] = {"head": hd_b, "pods": pd_b}

        n_db = desk_db_path("NEWS_EVENTS", base_dir=root)
        if n_db.exists():
            with open_db(n_db) as con:
                prune_audit_log(con, "desk_audit_log", now_epoch=ref_ep)

        with open_db(master_db) as con:
            settle_summary["MASTER"] = settle_ledger_rows(
                con, table="master_signals_ledger", ohlcv_con=ocon,
                series_code="ABSHODEH_PAPER_TOMORROW", as_of_epoch=ref_ep, max_target_lag_sec=600,
            )
            prune_audit_log(con, "master_audit_log", now_epoch=ref_ep)
            log_master_audit(
                con, level="INFO", event_code="V4_LIVE_CYCLE",
                message=f"v{ENGINE_VERSION} cycle ok ep={latest_master_ep} l4={l4_shock} macro={active_macro}",
                ts_epoch=ref_ep,
            )
    finally:
        ocon.close()
    return settle_summary
