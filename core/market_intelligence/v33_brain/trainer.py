"""Production trainer for the V3.3 Master Brain Engine.

Reads production / supplied SQLite databases strictly read-only, fits the
three V3.3 desk engines plus the Central Master Brain engine (M2 covariance &
conformal + C4 ResMLP + C8 selective gate), validates finite smoke predictions
across all 4 horizons, and atomically saves the bundle and metadata JSON.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import pickle
import re
import sqlite3
import time
from pathlib import Path
from typing import Any, Mapping, Sequence

from . import contracts, db_store, desk_common, live_feeds
from .desk_abshodeh import AbshodehDeskEngine
from .desk_herat import HeratDeskEngine
from .desk_xau import XauDeskEngine
from .master_brain import (
    MasterBrainEngine,
    _find_nonfinite_path,
)

BUNDLE_FILENAME = "v33_bundle_latest.pkl"
BUNDLE_META_FILENAME = "v33_bundle_meta.json"


# ---------------------------------------------------------------------------
# Path resolution
# ---------------------------------------------------------------------------
def _resolve_data_paths(
    *,
    data_dir: Any | None = None,
    v33_dir: Any | None = None,
    ohlcv_db: Any | None = None,
    market_store_db: Any | None = None,
    news_db: Any | None = None,
    macro_db: Any | None = None,
    herat_db: Any | None = None,
    xau_db: Any | None = None,
    abshodeh_db: Any | None = None,
    master_db: Any | None = None,
) -> dict[str, Any]:
    base = Path(v33_dir) if v33_dir is not None else (
        Path(data_dir) if data_dir is not None else contracts.V33_DATA_DIR
    )
    search_dirs = [base]
    if data_dir is not None and v33_dir is not None:
        search_dirs.append(Path(data_dir))

    def _pick(explicit: Any, candidates: tuple[str, ...], fallback: Path) -> Path:
        if explicit is not None:
            return Path(explicit)
        for d in search_dirs:
            for name in candidates:
                p = d / name
                if p.exists():
                    return p
        if v33_dir is None and data_dir is None:
            return fallback
        return base / candidates[-1]

    resolved: dict[str, Any] = {
        "base": base,
        "OHLCV": _pick(
            ohlcv_db, ("herat-abshodeh-ohlcv.sqlite3", "ohlcv.sqlite3"),
            contracts.DEFAULT_OHLCV_DB,
        ),
        "MARKET_STORE": _pick(
            market_store_db, ("market-store.sqlite", "market_store.sqlite"),
            contracts.DEFAULT_MARKET_STORE_DB,
        ),
        "NEWS": _pick(news_db, ("news_intel.sqlite3",), contracts.DEFAULT_NEWS_DB),
        "MACRO": _pick(
            macro_db, ("macro_calendar.sqlite3",), contracts.DEFAULT_MACRO_CALENDAR_DB
        ),
    }
    explicit_map = {
        "HERAT": herat_db,
        "XAU": xau_db,
        "ABSHODEH": abshodeh_db,
        "MASTER": master_db,
    }
    defaults = {
        "HERAT": (contracts.DEFAULT_HERAT_DESK_DB, "herat_v33_desk.sqlite3"),
        "XAU": (contracts.DEFAULT_XAU_DESK_DB, "xau_v33_desk.sqlite3"),
        "ABSHODEH": (contracts.DEFAULT_ABSHODEH_DESK_DB, "abshodeh_v33_desk.sqlite3"),
        "MASTER": (contracts.DEFAULT_MASTER_BRAIN_DB, "master_v33_brain.sqlite3"),
    }
    for key, (default_path, filename) in defaults.items():
        if explicit_map[key] is not None:
            resolved[key] = Path(explicit_map[key])
        else:
            candidate = base / filename
            if candidate.exists():
                resolved[key] = candidate
            elif v33_dir is None and data_dir is None:
                resolved[key] = default_path
            else:
                resolved[key] = candidate
    return resolved


# ---------------------------------------------------------------------------
# Output / validation helpers
# ---------------------------------------------------------------------------
_SECRET_KEY_RE = re.compile(
    r"(^|[_-])(api[_-]?key|secret|token|password|authorization|credential)($|[_-])",
    re.IGNORECASE,
)


def _strip_secret_keys(obj: Any) -> Any:
    if isinstance(obj, dict):
        out: dict[str, Any] = {}
        for key, value in obj.items():
            if _SECRET_KEY_RE.search(str(key)):
                continue
            out[str(key)] = _strip_secret_keys(value)
        return out
    if isinstance(obj, (list, tuple)):
        return [_strip_secret_keys(v) for v in obj]
    return obj


def _safe_json_meta(obj: Any) -> Any:
    return _strip_secret_keys(desk_common.sanitize_json(obj))


def _resolve_models_dir(
    models_dir: Any | None,
    base: Path,
    *,
    data_dir: Any | None = None,
    v33_dir: Any | None = None,
) -> Path:
    if models_dir is not None:
        return Path(models_dir)
    if data_dir is not None or v33_dir is not None:
        return Path(base) / "models"
    return contracts.DEFAULT_V33_MODELS_DIR


def _atomic_write_bytes(path: Path, data: bytes) -> None:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(f".{target.name}.tmp-{os.getpid()}")
    try:
        with open(tmp, "wb") as fh:
            fh.write(data)
            fh.flush()
            try:
                os.fsync(fh.fileno())
            except OSError:
                pass
        os.replace(tmp, target)
    except Exception:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise


def _atomic_write_text(path: Path, text: str) -> None:
    _atomic_write_bytes(path, text.encode("utf-8"))


def _query_purged_origins(
    desk_db: Path, cutoff_epoch: int
) -> list[int] | None:
    """Read causal desk origins whose worst-horizon target is strictly < cutoff."""

    conn = db_store.open_ro(desk_db)
    try:
        max_h_sec = int(max(contracts.HORIZONS_MINUTES)) * 60
        rows = conn.execute(
            "SELECT origin_epoch FROM decision_grid "
            "WHERE origin_epoch + ? < ? ORDER BY origin_epoch ASC",
            (max_h_sec, int(cutoff_epoch)),
        ).fetchall()
    finally:
        conn.close()
    origins = [int(r[0]) for r in rows]
    return origins if origins else None


def _pick_validation_origin(ohlcv_db: Path, cutoff_epoch: int) -> int:
    conn = db_store.open_ro(ohlcv_db)
    try:
        row = conn.execute(
            "SELECT MAX(bar_epoch) FROM minute_bars WHERE bar_epoch + 60 <= ?",
            (int(cutoff_epoch),),
        ).fetchone()
    finally:
        conn.close()
    if row is not None and row[0] is not None:
        base = int(row[0])
        return int(max(base, 0) - (max(base, 0) % 900))
    cutoff = int(cutoff_epoch)
    return int(cutoff - (cutoff % 900))


def _validate_desk_result(result: dict[str, Any], desk_key: str) -> dict[str, Any]:
    expected = {str(int(h)) for h in contracts.HORIZONS_MINUTES}
    preds = result.get("predictions")
    if not isinstance(preds, Mapping) or set(preds.keys()) != expected:
        raise RuntimeError(
            f"validation failed: {desk_key} predictions missing horizons "
            f"(got {sorted(preds.keys()) if isinstance(preds, Mapping) else type(preds).__name__})"
        )
    tables = result.get("tables")
    if not isinstance(tables, Mapping):
        raise RuntimeError(f"validation failed: {desk_key} missing tables")
    for table_name in (
        "pod1_tech_signals",
        "pod2_pattern_signals",
        "pod3_news_signals",
        "pod4_time_signals",
        "desk_brain_signals",
    ):
        rows = (
            result.get("desk_brain_signals")
            if table_name == "desk_brain_signals"
            else tables.get(table_name)
        )
        if not isinstance(rows, Sequence) or len(rows) < len(expected):
            raise RuntimeError(
                f"validation failed: {desk_key} table {table_name} incomplete"
            )
    for label, payload in (
        ("predictions", preds),
        ("tables", tables),
        ("desk_brain_signals", result.get("desk_brain_signals")),
    ):
        bad = _find_nonfinite_path(payload, f"$.{desk_key}.{label}")
        if bad:
            raise RuntimeError(f"validation failed: non-finite value at {bad}")
    return result


def _oof_exports_to_master_inputs(
    oof_exports: Mapping[str, Mapping[str, Any]],
) -> tuple[list[dict[str, Any]], dict[str, dict[str, dict[int, dict[str, Any]]]]]:
    """Convert fresh desk ``_oof_export`` payloads into Master relay_rows & pod_tables."""

    import numpy as _np
    from .master_brain import DESKS, POD_KEYS, simple_to_log_bps, _is_xau_closed

    relay_rows: list[dict[str, Any]] = []
    pod_tables: dict[str, dict[str, dict[int, dict[str, Any]]]] = {
        desk: {pk: {} for pk in POD_KEYS} for desk in DESKS
    }
    for desk in DESKS:
        exp = oof_exports.get(desk)
        if not isinstance(exp, Mapping):
            continue
        origins_raw = exp.get("origins") or []
        horizons = [int(h) for h in (exp.get("horizons") or contracts.HORIZONS_MINUTES)]
        b0_pred = exp.get("b0_pred") or []
        b0_q10 = exp.get("b0_q10") or []
        b0_q50 = exp.get("b0_q50") or []
        b0_q90 = exp.get("b0_q90") or []
        b0_sig = exp.get("b0_sigma") or []
        b0_valid = exp.get("b0_valid")
        news_act = exp.get("news_active") or []
        macro_act = exp.get("macro_active") or []
        n_rows = len(origins_raw)
        if n_rows == 0:
            continue
        is_simple = desk in ("HERAT", "XAU")
        for i, orig in enumerate(origins_raw):
            orig_i = int(orig)
            split_tag = desk_common.split_tag_for_epoch(orig_i)
            xc = _is_xau_closed(orig_i) if desk == "XAU" else 0
            na = int(news_act[i]) if i < len(news_act) else 0
            ma = int(macro_act[i]) if i < len(macro_act) else 0
            for j, h_i in enumerate(horizons):
                if desk == "XAU" and xc == 1:
                    continue
                if isinstance(b0_valid, Sequence) and i < len(b0_valid) and j < len(b0_valid[i]):
                    if int(b0_valid[i][j]) == 0:
                        continue
                if i >= len(b0_pred) or j >= len(b0_pred[i]):
                    continue
                ps = float(b0_pred[i][j])
                q10s = float(b0_q10[i][j]) if (i < len(b0_q10) and j < len(b0_q10[i])) else ps
                q50s = float(b0_q50[i][j]) if (i < len(b0_q50) and j < len(b0_q50[i])) else ps
                q90s = float(b0_q90[i][j]) if (i < len(b0_q90) and j < len(b0_q90[i])) else ps
                sig = float(b0_sig[i][j]) if (i < len(b0_sig) and j < len(b0_sig[i])) else 15.0
                if not (math.isfinite(ps) and math.isfinite(sig)):
                    continue
                pl = simple_to_log_bps(ps) if is_simple else ps
                q10l = simple_to_log_bps(q10s) if is_simple else q10s
                q50l = simple_to_log_bps(q50s) if is_simple else q50s
                q90l = simple_to_log_bps(q90s) if is_simple else q90s
                ttl = int(contracts.TTL_BY_HORIZON_SEC.get(h_i, 900))
                relay_rows.append({
                    "master_origin_epoch": orig_i,
                    "split_tag": split_tag,
                    "horizon_min": h_i,
                    "desk_key": desk,
                    "tier": "B0_NUMERIC",
                    "desk_model_name": f"{desk}_B0_OOF_V34",
                    "desk_origin_epoch": orig_i,
                    "desk_expires_epoch": orig_i + ttl,
                    "ttl_sec": ttl,
                    "age_sec": 0,
                    "remaining_frac": 1.0,
                    "is_fresh": 1,
                    "is_weekend_closed": xc,
                    "pred_simple_bps": ps if is_simple else float(1e4 * math.expm1(pl / 1e4)),
                    "pred_log_bps": pl,
                    "q10_log_bps": q10l,
                    "q50_log_bps": q50l,
                    "q90_log_bps": q90l,
                    "sigma_bps": max(0.0, sig),
                    "confidence": float(min(max(1.0 - math.exp(-abs(pl) / max(sig, 6.0)), 0.0), 1.0)),
                    "direction": "UP" if pl > 0 else ("DOWN" if pl < 0 else "FLAT"),
                    "news_active": na,
                    "macro_active": ma,
                })
        origins_arr = _np.asarray([int(o) for o in origins_raw], dtype=_np.int64)
        for pk in POD_KEYS:
            mat = exp.get(f"{pk}_pred")
            if not isinstance(mat, Sequence) or len(mat) != n_rows:
                continue
            sig_raw = exp.get(f"{pk}_sigma")
            for j, h_i in enumerate(horizons):
                ttl_i = int(contracts.TTL_BY_HORIZON_SEC.get(h_i, 900))
                vals = []
                sigs = []
                confs = []
                news_flags = []
                for i in range(n_rows):
                    v = float(mat[i][j]) if j < len(mat[i]) else 0.0
                    if not math.isfinite(v):
                        v = 0.0
                    pl_v = simple_to_log_bps(v) if is_simple else v
                    vals.append(pl_v)
                    sig_v = 15.0
                    if pk == "pod3" and isinstance(sig_raw, Sequence) and j < len(sig_raw) and not isinstance(sig_raw[j], Sequence):
                        cand = float(sig_raw[j])
                        sig_v = cand if math.isfinite(cand) and cand > 0 else 15.0
                    elif isinstance(sig_raw, Sequence) and i < len(sig_raw) and isinstance(sig_raw[i], Sequence) and j < len(sig_raw[i]):
                        cand = float(sig_raw[i][j])
                        sig_v = cand if math.isfinite(cand) and cand > 0 else 15.0
                    elif i < len(b0_sig) and j < len(b0_sig[i]):
                        cand = float(b0_sig[i][j])
                        sig_v = cand if math.isfinite(cand) and cand > 0 else 15.0
                    sig_v = max(6.0, sig_v)
                    sigs.append(sig_v)
                    confs.append(float(min(max(1.0 - math.exp(-abs(pl_v) / sig_v), 0.0), 1.0)))
                    na_i = int(news_act[i]) if i < len(news_act) else 0
                    news_flags.append(1 if (pk == "pod3" and na_i > 0 and abs(v) > 1e-6) else 0)
                pod_tables[desk][pk][int(h_i)] = {
                    "origins": origins_arr,
                    "ttl": _np.full(n_rows, ttl_i, dtype=_np.int64),
                    "expires": origins_arr + ttl_i,
                    "pred_log_bps": _np.asarray(vals, dtype=_np.float64),
                    "sigma_bps": _np.asarray(sigs, dtype=_np.float64),
                    "confidence": _np.asarray(confs, dtype=_np.float64),
                    "is_news": _np.asarray(news_flags, dtype=_np.int8),
                }
    return relay_rows, pod_tables


def _validate_master_result(result: dict[str, Any]) -> dict[str, Any]:
    snapshot = result.get("snapshot")
    if not isinstance(snapshot, Mapping):
        raise RuntimeError("validation failed: master snapshot missing")
    horizons = snapshot.get("master_horizons")
    expected = {f"{int(h)}m" for h in contracts.HORIZONS_MINUTES}
    if not isinstance(horizons, Mapping) or not expected.issubset(set(horizons.keys())):
        raise RuntimeError("validation failed: master_horizons incomplete")
    for key in (
        "grid_row",
        "relay_rows",
        "signal_rows",
        "directional_rows",
        "snapshot",
    ):
        bad = _find_nonfinite_path(result.get(key), f"$.MASTER.{key}")
        if bad:
            raise RuntimeError(f"validation failed: non-finite value at {bad}")
    return result


# ---------------------------------------------------------------------------
# Production trainer
# ---------------------------------------------------------------------------
def train_and_save_bundle(
    *,
    data_dir: Any | None = None,
    models_dir: Any | None = None,
    v33_dir: Any | None = None,
    ohlcv_db: Any | None = None,
    market_store_db: Any | None = None,
    news_db: Any | None = None,
    macro_db: Any | None = None,
    herat_db: Any | None = None,
    xau_db: Any | None = None,
    abshodeh_db: Any | None = None,
    master_db: Any | None = None,
    smoke: bool = False,
    max_origins: int | None = None,
    cutoff_epoch: int | None = None,
    verbose: bool = False,
    **kwargs: Any,
) -> dict[str, Any]:
    """Fit all 4 V3.3 engines and atomically save bundle + metadata JSON."""

    t_start = time.perf_counter()
    paths = _resolve_data_paths(
        data_dir=data_dir,
        v33_dir=v33_dir,
        ohlcv_db=ohlcv_db,
        market_store_db=market_store_db,
        news_db=news_db,
        macro_db=macro_db,
        herat_db=herat_db,
        xau_db=xau_db,
        abshodeh_db=abshodeh_db,
        master_db=master_db,
    )
    base = Path(paths["base"])
    models_path = _resolve_models_dir(
        models_dir, base, data_dir=data_dir, v33_dir=v33_dir
    )
    cutoff = (
        int(cutoff_epoch)
        if cutoff_epoch is not None
        else int(time.time()) - int(contracts.PURGE_SEC)
    )

    # Verify every DB opens strictly read-only (mode=ro) before any work.
    required_keys = ("OHLCV", "MARKET_STORE", "HERAT", "XAU", "ABSHODEH", "MASTER")
    optional_keys = ("NEWS", "MACRO")
    warnings: list[str] = []
    for key in required_keys:
        p = Path(paths[key])
        try:
            conn = db_store.open_ro(p)
            conn.close()
        except Exception as exc:
            raise FileNotFoundError(
                f"required read-only DB {key} unavailable: {p} ({exc})"
            ) from exc
    for key in optional_keys:
        p = Path(paths[key])
        if not p.exists():
            warnings.append(f"optional DB {key} missing: {p}")
            paths[key] = None
            continue
        try:
            conn = db_store.open_ro(p)
            conn.close()
        except Exception as exc:
            raise FileNotFoundError(
                f"read-only DB {key} unavailable: {p} ({exc})"
            ) from exc

    ohlcv_path = Path(paths["OHLCV"])
    market_store_path = Path(paths["MARKET_STORE"])
    news_path = Path(paths["NEWS"]) if paths.get("NEWS") is not None else None
    macro_path = Path(paths["MACRO"]) if paths.get("MACRO") is not None else None
    herat_path = Path(paths["HERAT"])
    xau_path = Path(paths["XAU"])
    abs_path = Path(paths["ABSHODEH"])
    master_path = Path(paths["MASTER"])
    cache_dir = base / "cache"

    desk_max_origins = (
        int(max_origins) if max_origins is not None else (80 if smoke else None)
    )
    master_max_origins = int(max_origins) if max_origins is not None else None

    if verbose:
        print(
            f"[train_v33] cutoff={cutoff} smoke={smoke} models_dir={models_path} "
            f"desk_max_origins={desk_max_origins}",
            flush=True,
        )

    # ---- Fit desk engines (read-only upstreams + read-only desk DBs) ----
    herat_origins = _query_purged_origins(herat_path, cutoff)
    xau_origins = _query_purged_origins(xau_path, cutoff)
    abs_origins = _query_purged_origins(abs_path, cutoff)

    # Align common timestamps across desks when subsampling so Master OOF relays match 1:1.
    if desk_max_origins is not None and herat_origins and xau_origins and abs_origins:
        common_origins = sorted(set(herat_origins) & set(xau_origins) & set(abs_origins))
        if len(common_origins) >= max(40, int(desk_max_origins) // 2):
            import numpy as _np
            if len(common_origins) > int(desk_max_origins):
                sel = _np.unique(_np.linspace(0, len(common_origins) - 1, int(desk_max_origins)).astype(_np.int64))
                aligned = [common_origins[int(i)] for i in sel]
            else:
                aligned = common_origins
            herat_origins = aligned
            xau_origins = aligned
            abs_origins = aligned
        else:
            warnings.append(
                f"common_origin_alignment_skipped: common_origins={len(common_origins)} "
                f"< {max(40, int(desk_max_origins) // 2)}"
            )

    def _since(origins: list[int] | None) -> int | None:
        if not origins:
            return None
        return int(max(0, min(origins) - 10 * 86400))

    herat_engine = HeratDeskEngine()
    if verbose:
        print(f"[train_v33] fitting HERAT origins={len(herat_origins or [])}", flush=True)
    herat_state = herat_engine.fit(
        desk_db=herat_path,
        ohlcv_db=ohlcv_path,
        market_store_db=market_store_path,
        news_db=news_path,
        origins=herat_origins,
        since_epoch=_since(herat_origins),
        until_epoch=cutoff,
        max_train_origins=desk_max_origins,
    )

    xau_engine = XauDeskEngine()
    if verbose:
        print(f"[train_v33] fitting XAU origins={len(xau_origins or [])}", flush=True)
    try:
        live_feeds.load_cached_yahoo_intermarket(cache_dir, refresh=False, max_age_sec=3600)
    except Exception:
        pass
    xau_state = xau_engine.fit(
        desk_db=xau_path,
        ohlcv_db=ohlcv_path,
        market_store_db=market_store_path,
        news_db=news_path,
        macro_db=macro_path,
        origins=xau_origins,
        since_epoch=_since(xau_origins),
        until_epoch=cutoff,
        max_train_origins=desk_max_origins,
        load_intermarket=True,
        yahoo_cache_dir=cache_dir,
    )

    abs_engine = AbshodehDeskEngine()
    if verbose:
        print(f"[train_v33] fitting ABSHODEH origins={len(abs_origins or [])}", flush=True)
    abs_state = abs_engine.fit(
        desk_db=abs_path,
        ohlcv_db=ohlcv_path,
        market_store_db=market_store_path,
        news_db=news_path,
        macro_db=macro_path,
        origins=abs_origins,
        since_epoch=_since(abs_origins),
        until_epoch=cutoff,
        max_train_origins=desk_max_origins,
    )

    # Pop transient _oof_export from all 3 desk states BEFORE saving bundle
    oof_exports: dict[str, Mapping[str, Any]] = {}
    for key, st in (
        ("HERAT", herat_state),
        ("XAU", xau_state),
        ("ABSHODEH", abs_state),
    ):
        exp = st.pop("_oof_export", None)
        if isinstance(exp, Mapping):
            oof_exports[key] = exp

    oof_relay_rows, oof_pod_tables = _oof_exports_to_master_inputs(oof_exports)
    oof_unique_origins = len({int(r["master_origin_epoch"]) for r in oof_relay_rows})
    min_oof_origins = 10 if smoke else 40
    use_oof_master = oof_unique_origins >= min_oof_origins
    if not use_oof_master:
        warnings.append(
            f"master_oof_fallback_to_db: oof_unique_origins={oof_unique_origins} "
            f"(rows={len(oof_relay_rows)}) < {min_oof_origins}; "
            "falling back to purged master DB relay_rows/pod_tables"
        )

    # ---- Fit Central Master Brain on fresh V3.4 OOF desk exports (or purged DB fallback) ----
    master_engine = MasterBrainEngine()
    if verbose:
        print(
            f"[train_v33] fitting MASTER (oof_relays={len(oof_relay_rows)} use_oof={use_oof_master})",
            flush=True,
        )
    master_state = master_engine.fit(
        master_db=master_path,
        herat_db=herat_path,
        xau_db=xau_path,
        abshodeh_db=abs_path,
        relay_rows=oof_relay_rows if use_oof_master else None,
        pod_tables=oof_pod_tables if use_oof_master else None,
        cutoff_epoch=cutoff,
        max_origins=master_max_origins,
        smoke=bool(smoke),
        verbose=bool(verbose),
    )

    states = {
        "HERAT": herat_state,
        "XAU": xau_state,
        "ABSHODEH": abs_state,
        "MASTER": master_state,
    }

    # ---- Validate finite predictions across all 4 horizons BEFORE saving ----
    from . import live_runner  # lazy import avoids module cycle

    t_val = _pick_validation_origin(ohlcv_path, cutoff)
    live_data = live_runner.load_live_data(
        t_val,
        ohlcv_db=ohlcv_path,
        market_store_db=market_store_path,
        news_db=news_path,
        macro_db=macro_path,
        lookback_sec=live_runner.DEFAULT_LIVE_LOOKBACK_SEC,
        yahoo_cache_dir=cache_dir,
    )
    desk_lives = live_runner.prepare_desk_live_data(live_data, t_val)

    ro_conns: dict[str, sqlite3.Connection] = {}
    try:
        for key, path in (
            ("HERAT", herat_path),
            ("XAU", xau_path),
            ("ABSHODEH", abs_path),
            ("MASTER", master_path),
        ):
            ro_conns[key] = db_store.open_ro(path)

        herat_val = HeratDeskEngine.from_state(herat_state).predict_origin(
            t_val, herat_state, desk_lives["HERAT"], ro_conns["HERAT"], use_llm=False
        )
        xau_val = XauDeskEngine.from_state(xau_state).predict_origin(
            t_val, xau_state, desk_lives["XAU"], ro_conns["XAU"], use_llm=False
        )
        abs_val = AbshodehDeskEngine.from_state(abs_state).predict_origin(
            t_val, abs_state, desk_lives["ABSHODEH"], ro_conns["ABSHODEH"], use_llm=False
        )
        _validate_desk_result(herat_val, "HERAT")
        _validate_desk_result(xau_val, "XAU")
        _validate_desk_result(abs_val, "ABSHODEH")
        desk_results = {"HERAT": herat_val, "XAU": xau_val, "ABSHODEH": abs_val}
        master_val = MasterBrainEngine.from_state(master_state).predict_origin(
            t_val,
            desk_results,
            live_data,
            ro_conns["MASTER"],
            use_llm=False,
        )
        _validate_master_result(master_val)
    finally:
        for conn in ro_conns.values():
            try:
                conn.close()
            except sqlite3.Error:
                pass

    # ---- Assemble deterministic bundle + clean metadata ----
    trained_at = contracts.utc_now_iso()

    def _desk_meta(state: Mapping[str, Any], key: str) -> dict[str, Any]:
        meta = state.get("meta") if isinstance(state.get("meta"), Mapping) else {}
        return _safe_json_meta(
            {
                "desk_key": state.get("desk_key", key),
                "horizons": state.get("horizons"),
                "n_origins_train": meta.get("n_origins_train"),
                "n_news_kept": meta.get("n_news_kept"),
                "model_names": meta.get("model_names"),
                "meta": meta,
            }
        )

    directional = (
        master_state.get("directional")
        if isinstance(master_state.get("directional"), Mapping)
        else {}
    )
    master_meta = _safe_json_meta(
        {
            "schema_version": master_state.get("schema_version"),
            "horizons": master_state.get("horizons"),
            "directional_model": directional.get("model_name"),
            "directional_trained": directional.get("trained"),
            "directional_metrics": directional.get("metrics"),
            "scorecard_meta": master_state.get("scorecard_meta"),
            "meta": master_state.get("meta"),
        }
    )

    bundle = {
        "schema_version": "v33_bundle_v1",
        "engine_version": contracts.ENGINE_VERSION,
        "contracts_schema_version": contracts.SCHEMA_VERSION,
        "trained_at_utc": trained_at,
        "cutoff_epoch": int(cutoff),
        "smoke": bool(smoke),
        "horizons": list(contracts.HORIZONS_MINUTES),
        "states": states,
        "meta": {
            "desk_max_origins": (
                None if desk_max_origins is None else int(desk_max_origins)
            ),
            "master_max_origins": master_max_origins,
        },
    }
    pkl_bytes = pickle.dumps(bundle, protocol=pickle.HIGHEST_PROTOCOL)
    bundle_sha = hashlib.sha256(pkl_bytes).hexdigest()

    validation_summary = {
        "origin_epoch": int(t_val),
        "horizons": list(contracts.HORIZONS_MINUTES),
        "finite": True,
        "desk_results": ["HERAT", "XAU", "ABSHODEH"],
        "master_snapshot_schema": "v33_master_latest/v1",
    }
    counts = {
        "herat_origins_db_purged": len(herat_origins or []),
        "xau_origins_db_purged": len(xau_origins or []),
        "abshodeh_origins_db_purged": len(abs_origins or []),
        "desk_max_origins": (
            None if desk_max_origins is None else int(desk_max_origins)
        ),
        "herat_n_train": (
            (herat_state.get("meta") or {}).get("n_origins_train")
            if isinstance(herat_state.get("meta"), Mapping) else None
        ),
        "xau_n_train": (
            (xau_state.get("meta") or {}).get("n_origins_train")
            if isinstance(xau_state.get("meta"), Mapping) else None
        ),
        "abshodeh_n_train": (
            (abs_state.get("meta") or {}).get("n_origins_train")
            if isinstance(abs_state.get("meta"), Mapping) else None
        ),
        "master_meta": _safe_json_meta(master_state.get("meta") or {}),
    }
    runtime_sec = round(float(time.perf_counter() - t_start), 3)

    meta_payload = _safe_json_meta(
        {
            "schema_version": "v33_bundle_meta/v1",
            "engine_version": contracts.ENGINE_VERSION,
            "contracts_schema_version": contracts.SCHEMA_VERSION,
            "trained_at_utc": trained_at,
            "cutoff_epoch": int(cutoff),
            "purge_sec": int(contracts.PURGE_SEC),
            "smoke": bool(smoke),
            "horizons": list(contracts.HORIZONS_MINUTES),
            "bundle_filename": BUNDLE_FILENAME,
            "bundle_sha256": bundle_sha,
            "bundle_bytes": len(pkl_bytes),
            "counts": counts,
            "desks": {
                "HERAT": _desk_meta(herat_state, "HERAT"),
                "XAU": _desk_meta(xau_state, "XAU"),
                "ABSHODEH": _desk_meta(abs_state, "ABSHODEH"),
            },
            "master": master_meta,
            "validation": validation_summary,
            "runtime_sec": runtime_sec,
            "warnings": warnings,
            "secrets_logged": False,
        }
    )
    meta_text = json.dumps(
        meta_payload,
        ensure_ascii=False,
        indent=2,
        sort_keys=True,
        allow_nan=False,
    )

    models_path.mkdir(parents=True, exist_ok=True)
    bundle_path = models_path / BUNDLE_FILENAME
    meta_path = models_path / BUNDLE_META_FILENAME
    _atomic_write_bytes(bundle_path, pkl_bytes)
    _atomic_write_text(meta_path, meta_text)

    if verbose:
        print(
            f"[train_v33] saved bundle {bundle_path} ({len(pkl_bytes)} bytes) "
            f"sha256={bundle_sha[:12]} runtime={runtime_sec}s",
            flush=True,
        )

    return _safe_json_meta(
        {
            "ok": True,
            "models_dir": str(models_path),
            "bundle_path": str(bundle_path),
            "meta_path": str(meta_path),
            "bundle_sha256": bundle_sha,
            "bundle_bytes": len(pkl_bytes),
            "trained_at_utc": trained_at,
            "cutoff_epoch": int(cutoff),
            "smoke": bool(smoke),
            "engines": ["HERAT", "XAU", "ABSHODEH", "MASTER"],
            "counts": counts,
            "validation": validation_summary,
            "runtime_sec": runtime_sec,
            "warnings": warnings,
        }
    )





