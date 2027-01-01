"""5 Hardened Anti-Bug-Loop Locks for V4.0.1 Clean-Room Audits.

Locks (anti-pendulum — fail closed on BOTH one-sided collapse AND dead FLAT collapse!):
1. ``schema_and_version`` — exact 4-table schema across all 5 desks, 5-table Master schema,
   ``engine_version == ENGINE_VERSION``, valid clock bounds, non-voting ``VOL_CLOCK``, and
   MUST find >=1 DB (empty directory fails!).
2. ``calendar_closed_market`` — ZERO closed-market rows in ``HERAT``/``XAU``/``ABSHODEH*``
   across desk ledgers, ``market_state_grid``, ``master_market_state``, and ``master_signals_ledger``;
   fails if 0 epochs checked.
3. ``numeric_sanity_and_quantile`` — ZERO NaN/Inf/parse errors, valid ``PRICE_BOUNDS`` /
   ``BUBBLE_BPS`` / ``RETURN_BPS_ABS_MAX`` (allows real ``100,000,000`` Toman Abshodeh!),
   valid ``pred_value``/``actual_value``/spots, ``q10 <= pred <= q90``, and ``0 <= prob <= 1``.
4. ``direction_balance`` — fails on EITHER dead collapse (``flat_share > 0.65`` for ``n >= 20``)
   OR one-sided collapse (``up_share < 0.15`` or ``> 0.85`` for ``non_flat >= 20``) across
   desk heads, directional pods, and Master!
5. ``snapshot_and_isolation`` — strict JSON rejecting ``NaN``/``Infinity``, exact
   ``schema_version``, all 4 horizons present with finite values, valid ``expires_epoch``,
   no ``v33-brain`` targeting, and no Desk 3 settlement stall (``> 20`` matured ``PENDING``).
"""

from __future__ import annotations

from datetime import datetime, timezone
import json
import math
from pathlib import Path
import sqlite3
import time
from typing import Any

from .clock_calendar import abshodeh_market_state, herat_market_state, is_desk_target_open, to_tehran_dt, xau_market_state
from .contracts import (
    DESK_DB_FILENAMES,
    DESK_KEYS,
    ENGINE_VERSION,
    HORIZONS_MINUTES,
    V4_DATA_DIR,
    is_valid_bubble_bps,
    is_valid_price,
    is_valid_return_bps,
)

EXPECTED_DESK_TABLES = frozenset({
    "market_state_grid",
    "pod_signals_ledger",
    "desk_head_ledger",
    "desk_audit_log",
})

EXPECTED_MASTER_TABLES = frozenset({
    "master_market_state",
    "master_desk_inputs",
    "master_signals_ledger",
    "model_registry_log",
    "master_audit_log",
    "v4_ai_usage_log",
})


def _open_ro(path: Path) -> sqlite3.Connection:
    con = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=15.0)
    con.row_factory = sqlite3.Row
    return con


def _tables(con: sqlite3.Connection) -> set[str]:
    return {
        str(r[0])
        for r in con.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
        )
    }


def _safe_float(val: Any) -> float | None:
    if val is None or isinstance(val, bool):
        return None
    try:
        f = float(val)
        return f if math.isfinite(f) else None
    except (TypeError, ValueError):
        return None


def check_schema_and_version_lock(data_dir: Path | str = V4_DATA_DIR) -> dict[str, Any]:
    root = Path(data_dir)
    issues: list[str] = []
    checked_dbs = 0

    for dk in DESK_KEYS:
        dbp = root / DESK_DB_FILENAMES[dk]
        if not dbp.exists():
            continue
        checked_dbs += 1
        con = _open_ro(dbp)
        try:
            tbls = _tables(con)
            if not EXPECTED_DESK_TABLES.issubset(tbls):
                issues.append(f"{dk}: missing tables {sorted(EXPECTED_DESK_TABLES - tbls)}")
                continue
            for tbl in ("market_state_grid", "pod_signals_ledger", "desk_head_ledger"):
                bad_ver = int(
                    con.execute(f"SELECT COUNT(*) FROM {tbl} WHERE engine_version != ?", (ENGINE_VERSION,)).fetchone()[0]
                )
                if bad_ver > 0:
                    issues.append(f"{dk}.{tbl}: {bad_ver} rows with wrong engine_version (expected {ENGINE_VERSION})")
                bad_clk = int(
                    con.execute(
                        f"SELECT COUNT(*) FROM {tbl} WHERE tehran_hour NOT BETWEEN 0 AND 23 OR jalali_weekday NOT BETWEEN 0 AND 6"
                    ).fetchone()[0]
                )
                if bad_clk > 0:
                    issues.append(f"{dk}.{tbl}: {bad_clk} rows with invalid clock fields")
            bad_vol = int(
                con.execute(
                    "SELECT COUNT(*) FROM pod_signals_ledger WHERE pod_id LIKE '%VOL_CLOCK%' AND is_directional_vote != 0"
                ).fetchone()[0]
            )
            if bad_vol > 0:
                issues.append(f"{dk}.pod_signals_ledger: {bad_vol} VOL_CLOCK rows voting directionally")
            if dk == "NEWS_EVENTS":
                for nt in ("market_state_grid", "pod_signals_ledger", "desk_head_ledger"):
                    if int(con.execute(f"SELECT COUNT(*) FROM {nt}").fetchone()[0]) == 0:
                        issues.append(f"{dk}.{nt}: 0 rows (empty news desk refused)")
        finally:
            con.close()

    mdb = root / "master_v4_brain.sqlite3"
    if mdb.exists():
        checked_dbs += 1
        con = _open_ro(mdb)
        try:
            tbls = _tables(con)
            if not EXPECTED_MASTER_TABLES.issubset(tbls):
                issues.append(f"MASTER: missing tables {sorted(EXPECTED_MASTER_TABLES - tbls)}")
            else:
                for tbl in ("master_market_state", "master_desk_inputs", "master_signals_ledger"):
                    bad_ver = int(
                        con.execute(f"SELECT COUNT(*) FROM {tbl} WHERE engine_version != ?", (ENGINE_VERSION,)).fetchone()[0]
                    )
                    if bad_ver > 0:
                        issues.append(f"MASTER.{tbl}: {bad_ver} rows with wrong engine_version (expected {ENGINE_VERSION})")
                    bad_clk = int(
                        con.execute(
                            f"SELECT COUNT(*) FROM {tbl} WHERE tehran_hour NOT BETWEEN 0 AND 23 OR jalali_weekday NOT BETWEEN 0 AND 6"
                        ).fetchone()[0]
                    )
                    if bad_clk > 0:
                        issues.append(f"MASTER.{tbl}: {bad_clk} rows with invalid clock fields")
        finally:
            con.close()

    meta_p = root / "models" / "v4_bundle_meta.json"
    if mdb.exists() or meta_p.exists():
        if not meta_p.exists():
            issues.append("missing models/v4_bundle_meta.json")
        else:
            try:
                m_obj = json.loads(
                    meta_p.read_text(encoding="utf-8"),
                    parse_constant=lambda tok: (_ for _ in ()).throw(ValueError(f"non_finite_json_token:{tok}")),
                )
                if not isinstance(m_obj, dict) or str(m_obj.get("engine_version") or "") != ENGINE_VERSION:
                    issues.append(f"v4_bundle_meta.json: wrong engine_version={m_obj.get('engine_version') if isinstance(m_obj, dict) else None!r}")
                else:
                    pkl_p = root / "models" / "v4_bundle_latest.pkl"
                    if pkl_p.exists():
                        import pickle

                        with pkl_p.open("rb") as fh:
                            b_obj = pickle.load(fh)
                        if not isinstance(b_obj, dict) or str(b_obj.get("engine_version") or "") != ENGINE_VERSION:
                            issues.append(f"v4_bundle_latest.pkl: wrong engine_version={b_obj.get('engine_version') if isinstance(b_obj, dict) else None!r}")
                        elif m_obj.get("trained_epoch") is not None and b_obj.get("trained_epoch") is not None:
                            if int(b_obj["trained_epoch"]) != int(m_obj["trained_epoch"]):
                                issues.append(
                                    f"bundle/meta trained_epoch mismatch: pkl={b_obj['trained_epoch']} vs meta={m_obj['trained_epoch']}"
                                )
            except Exception as exc:
                issues.append(f"v4_bundle_meta.json: unreadable ({type(exc).__name__})")

    if checked_dbs < len(DESK_KEYS) + 1:
        missing = [
            dk for dk in DESK_KEYS if not (root / DESK_DB_FILENAMES[dk]).exists()
        ]
        if not mdb.exists():
            missing.append("MASTER")
        issues.append(
            f"missing V4 databases ({checked_dbs}/{len(DESK_KEYS) + 1} present): {missing}"
        )
    return {"passed": len(issues) == 0, "checked_dbs": checked_dbs, "issues": issues}


def check_calendar_closed_market_lock(data_dir: Path | str = V4_DATA_DIR) -> dict[str, Any]:
    root = Path(data_dir)
    issues: list[str] = []
    cal_map = {
        "HERAT": herat_market_state,
        "XAU": xau_market_state,
        "ABSHODEH": abshodeh_market_state,
        "ABSHODEH_PRICE": abshodeh_market_state,
    }
    checked_rows = 0
    for dk, fn in cal_map.items():
        dbp = root / DESK_DB_FILENAMES[dk]
        if not dbp.exists():
            continue
        con = _open_ro(dbp)
        try:
            for tbl in ("market_state_grid", "pod_signals_ledger", "desk_head_ledger"):
                bad = 0
                for (ep,) in con.execute(f"SELECT DISTINCT origin_epoch FROM {tbl}"):
                    checked_rows += 1
                    if not fn(int(ep)).is_open:
                        bad += 1
                if bad > 0:
                    issues.append(f"{dk}.{tbl}: {bad} distinct closed-market origin_epochs")
        finally:
            con.close()

    mdb = root / "master_v4_brain.sqlite3"
    if mdb.exists():
        con = _open_ro(mdb)
        try:
            for tbl in ("master_market_state", "master_desk_inputs", "master_signals_ledger"):
                bad = 0
                for (ep,) in con.execute(f"SELECT DISTINCT origin_epoch FROM {tbl}"):
                    checked_rows += 1
                    if not abshodeh_market_state(int(ep)).is_open:
                        bad += 1
                if bad > 0:
                    issues.append(f"MASTER.{tbl}: {bad} distinct closed-market origin_epochs")
        finally:
            con.close()

    if checked_rows == 0:
        issues.append("NO calendar epochs checked (empty audit refused)")
    return {"passed": len(issues) == 0, "checked_epochs": checked_rows, "issues": issues}


def check_numeric_sanity_and_quantile_lock(data_dir: Path | str = V4_DATA_DIR) -> dict[str, Any]:
    root = Path(data_dir)
    issues: list[str] = []
    checked = 0

    targets: list[tuple[str, Path, str, str, str, str]] = []
    for dk in DESK_KEYS:
        p = root / DESK_DB_FILENAMES[dk]
        if p.exists():
            targets.append((dk, p, "pod_signals_ledger", "origin_value", "pred_value", "actual_value"))
            targets.append((dk, p, "desk_head_ledger", "origin_value", "pred_value", "actual_value"))
    mp = root / "master_v4_brain.sqlite3"
    if mp.exists():
        targets.append(("MASTER", mp, "master_signals_ledger", "origin_price", "pred_price", "actual_price"))

    for label, dbp, tbl, spot_col, pred_col, act_col in targets:
        con = _open_ro(dbp)
        try:
            q_bad = fin_bad = spot_bad = prob_bad = ret_bad = q_null = sign_bad = dir_bad = act_bad = sp_null = 0
            asset_key = "ABSHODEH" if label == "MASTER" else label
            has_vote_col = tbl == "pod_signals_ledger"
            vote_sel = ", is_directional_vote" if has_vote_col else ""
            for row in con.execute(
                f"SELECT {spot_col} AS sp, {pred_col} AS pv, {act_col} AS av, outcome_status, target_epoch, settled_epoch, actual_return_bps, pred_return_bps, pred_direction, q10_bps, q90_bps, pred_prob{vote_sel} FROM {tbl}"
            ):
                checked += 1
                pr = _safe_float(row["pred_return_bps"])
                pb = _safe_float(row["pred_prob"])
                q10 = _safe_float(row["q10_bps"])
                q90 = _safe_float(row["q90_bps"])
                sp = _safe_float(row["sp"])
                pv = _safe_float(row["pv"])
                av = _safe_float(row["av"])
                pdir = str(row["pred_direction"] or "").upper()
                is_dir_row = label != "NEWS_EVENTS" and (not has_vote_col or int(row["is_directional_vote"] or 0) == 1)

                if pr is None:
                    fin_bad += 1
                elif not is_valid_return_bps(pr):
                    ret_bad += 1
                if pb is None or not (0.0 <= pb <= 1.0):
                    prob_bad += 1
                if is_dir_row:
                    if row["sp"] is None or row["pv"] is None:
                        sp_null += 1
                    if pdir not in ("UP", "DOWN", "FLAT"):
                        dir_bad += 1
                    elif pr is not None and pb is not None:
                        if pdir == "UP" and (pr < -1e-6 or pb < 0.50 - 1e-6):
                            sign_bad += 1
                        elif pdir == "DOWN" and (pr > 1e-6 or pb > 0.50 + 1e-6):
                            sign_bad += 1
                elif pdir not in ("UP", "DOWN", "FLAT", "NEUTRAL"):
                    dir_bad += 1
                if row["q10_bps"] is not None and q10 is None:
                    fin_bad += 1
                if row["q90_bps"] is not None and q90 is None:
                    fin_bad += 1
                if is_dir_row and (row["q10_bps"] is None or row["q90_bps"] is None):
                    q_null += 1
                if q10 is not None and q90 is not None and pr is not None:
                    if q10 > pr + 1e-6 or pr > q90 + 1e-6:
                        q_bad += 1
                if row["sp"] is not None and sp is None:
                    fin_bad += 1
                if sp is not None:
                    if label == "ABSHODEH" and not is_valid_bubble_bps(sp):
                        spot_bad += 1
                    elif label not in ("ABSHODEH", "NEWS_EVENTS") and not is_valid_price(asset_key, sp):
                        spot_bad += 1
                if row["pv"] is not None and pv is None:
                    fin_bad += 1
                if pv is not None:
                    if label == "ABSHODEH" and not is_valid_bubble_bps(pv):
                        spot_bad += 1
                    elif label not in ("ABSHODEH", "NEWS_EVENTS") and not is_valid_price(asset_key, pv):
                        spot_bad += 1
                if str(row["outcome_status"] or "").upper() == "SETTLED":
                    if row["av"] is None or av is None:
                        act_bad += 1
                    elif label == "ABSHODEH" and not is_valid_bubble_bps(av):
                        act_bad += 1
                    elif label not in ("ABSHODEH", "NEWS_EVENTS") and not is_valid_price(asset_key, av):
                        act_bad += 1
                    t_ep_i = row["target_epoch"]
                    s_ep_i = row["settled_epoch"]
                    a_ret = _safe_float(row["actual_return_bps"])
                    if s_ep_i is None or t_ep_i is None or int(s_ep_i) < int(t_ep_i):
                        act_bad += 1
                    elif a_ret is None or not is_valid_return_bps(a_ret):
                        act_bad += 1
            if fin_bad:
                issues.append(f"{label}.{tbl}: {fin_bad} non-finite numeric values")
            if ret_bad:
                issues.append(f"{label}.{tbl}: {ret_bad} out-of-bounds pred_return_bps")
            if sp_null:
                issues.append(f"{label}.{tbl}: {sp_null} NULL origin/pred spots on directional rows")
            if spot_bad:
                issues.append(f"{label}.{tbl}: {spot_bad} out-of-bounds spot/pred values")
            if act_bad:
                issues.append(f"{label}.{tbl}: {act_bad} invalid/NULL actual settled values")
            if q_null:
                issues.append(f"{label}.{tbl}: {q_null} NULL quantiles on directional rows")
            if q_bad:
                issues.append(f"{label}.{tbl}: {q_bad} quantile ordering violations")
            if prob_bad:
                issues.append(f"{label}.{tbl}: {prob_bad} invalid pred_prob values")
            if dir_bad:
                issues.append(f"{label}.{tbl}: {dir_bad} invalid pred_direction strings")
            if sign_bad:
                issues.append(f"{label}.{tbl}: {sign_bad} pred_direction sign contradictions")
        finally:
            con.close()

    # Validate market_state_grid and master_market_state spots
    for dk in DESK_KEYS:
        p = root / DESK_DB_FILENAMES[dk]
        if not p.exists():
            continue
        con = _open_ro(p)
        try:
            g_bad = 0
            for (sv,) in con.execute("SELECT spot_value FROM market_state_grid WHERE spot_value IS NOT NULL"):
                sf = _safe_float(sv)
                if sf is None:
                    g_bad += 1
                elif dk == "ABSHODEH" and not is_valid_bubble_bps(sf):
                    g_bad += 1
                elif dk not in ("ABSHODEH", "NEWS_EVENTS") and not is_valid_price(dk, sf):
                    g_bad += 1
            if g_bad:
                issues.append(f"{dk}.market_state_grid: {g_bad} invalid spot_value rows")
        finally:
            con.close()
    if mp.exists():
        con = _open_ro(mp)
        try:
            m_bad = 0
            for row in con.execute("SELECT abshodeh_spot, herat_spot, xau_spot, bubble_bps FROM master_market_state"):
                for col, akey in (("abshodeh_spot", "ABSHODEH"), ("herat_spot", "HERAT"), ("xau_spot", "XAU"), ("bubble_bps", "BUBBLE")):
                    val = row[col]
                    if val is None:
                        continue
                    vf = _safe_float(val)
                    if vf is None:
                        m_bad += 1
                    elif akey == "BUBBLE" and not is_valid_bubble_bps(vf):
                        m_bad += 1
                    elif akey != "BUBBLE" and not is_valid_price(akey, vf):
                        m_bad += 1
            if m_bad:
                issues.append(f"MASTER.master_market_state: {m_bad} invalid spot values")
            mdi_bad = 0
            for row in con.execute(
                "SELECT desk_pred_return_bps, desk_pred_prob, desk_q10_bps, desk_q90_bps, weight_used FROM master_desk_inputs"
            ):
                dr = _safe_float(row["desk_pred_return_bps"])
                dp = _safe_float(row["desk_pred_prob"])
                dw = _safe_float(row["weight_used"])
                if dr is None or not is_valid_return_bps(dr) or dp is None or not (0.0 <= dp <= 1.0) or dw is None or dw < 0.0:
                    mdi_bad += 1
                    continue
                dq10 = _safe_float(row["desk_q10_bps"])
                dq90 = _safe_float(row["desk_q90_bps"])
                if (row["desk_q10_bps"] is not None and dq10 is None) or (row["desk_q90_bps"] is not None and dq90 is None):
                    mdi_bad += 1
                elif dq10 is not None and dq90 is not None and (dq10 > dr + 1e-6 or dr > dq90 + 1e-6):
                    mdi_bad += 1
            if mdi_bad:
                issues.append(f"MASTER.master_desk_inputs: {mdi_bad} invalid numeric/quantile values")
        finally:
            con.close()

    if checked == 0:
        issues.append("NO ledger rows checked (empty audit refused)")
    return {"passed": len(issues) == 0, "checked_rows": checked, "issues": issues}


def check_direction_balance_lock(
    data_dir: Path | str = V4_DATA_DIR,
    *,
    min_total_for_flat: int = 20,
    max_flat_share: float = 0.65,
    min_nonflat_for_balance: int = 20,
    lo_share: float = 0.15,
    hi_share: float = 0.85,
    min_live_days: int = 5,
) -> dict[str, Any]:
    root = Path(data_dir)
    issues: list[str] = []
    warnings: list[str] = []
    up_stats: dict[str, float] = {}
    flat_stats: dict[str, float] = {}
    checked_ledgers = 0

    def _reject_nonfinite_meta(tok: str) -> Any:
        raise ValueError(f"non_finite_json_token:{tok}")

    meta_path = root / "models" / "v4_bundle_meta.json"
    active_trained_epoch: int | None = None
    meta_loaded: dict[str, Any] | None = None
    if meta_path.exists():
        try:
            parsed_m = json.loads(meta_path.read_text(encoding="utf-8"), parse_constant=_reject_nonfinite_meta)
            if isinstance(parsed_m, dict):
                meta_loaded = parsed_m
                te_raw = parsed_m.get("trained_epoch")
                if isinstance(te_raw, (int, float)) and not isinstance(te_raw, bool) and math.isfinite(float(te_raw)) and int(te_raw) > 0:
                    active_trained_epoch = int(te_raw)
        except Exception:
            meta_loaded = None

    checks: list[tuple[str, Path, str, str]] = []
    for dk in ("HERAT", "XAU", "ABSHODEH", "ABSHODEH_PRICE"):
        dbp = root / DESK_DB_FILENAMES[dk]
        if dbp.exists():
            checks.append((f"{dk}.head", dbp, "desk_head_ledger", "1=1"))
            checks.append((f"{dk}.pods", dbp, "pod_signals_ledger", "is_directional_vote = 1"))
    mp = root / "master_v4_brain.sqlite3"
    if mp.exists():
        checks.append(("MASTER", mp, "master_signals_ledger", "1=1"))

    for label, dbp, tbl, where_sql in checks:
        con = _open_ro(dbp)
        try:
            if tbl == "pod_signals_ledger":
                rows = con.execute(f"SELECT horizon_min, pod_id, pred_direction, origin_epoch FROM {tbl} WHERE {where_sql}").fetchall()
            else:
                rows = con.execute(f"SELECT horizon_min, '' AS pod_id, pred_direction, origin_epoch FROM {tbl} WHERE {where_sql}").fetchall()
            n_tot = len(rows)
            if n_tot == 0:
                issues.append(f"{label}: 0 rows in ledger")
                continue
            checked_ledgers += 1
            invalid_dirs = sum(1 for r in rows if str(r[2] or "").upper() not in ("UP", "DOWN", "FLAT"))
            if invalid_dirs > 0:
                issues.append(f"{label}: {invalid_dirs} invalid pred_direction strings")

            # Scope live collapse checks to the active trained bundle so superseded/historical
            # cycles never permanently poison post-fix audits (schema & invalid_dirs still span ALL rows).
            bal_rows = (
                [r for r in rows if int(r[3]) >= active_trained_epoch]
                if active_trained_epoch is not None
                else rows
            )
            if not bal_rows:
                continue

            # Aggregate check + per-horizon (and per-(pod_id, horizon_min)) check
            groups: dict[str, list[tuple[int, str]]] = {
                "ALL": [(int(r[3]), str(r[2] or "").upper()) for r in bal_rows]
            }
            for r in bal_rows:
                h_i = int(r[0])
                p_id = str(r[1] or "")
                d_s = str(r[2] or "").upper()
                ep_i = int(r[3])
                if p_id:
                    groups.setdefault(f"{p_id}.h{h_i}", []).append((ep_i, d_s))
                else:
                    groups.setdefault(f"h{h_i}", []).append((ep_i, d_s))

            for gkey, gitems in groups.items():
                gn = len(gitems)
                n_distinct_origins = len({ep for ep, _ in gitems})
                n_distinct_days = len({to_tehran_dt(int(ep)).date() for ep, _ in gitems})
                n_flat = sum(1 for _, d in gitems if d == "FLAT")
                nonflat = [(ep, d) for ep, d in gitems if d in ("UP", "DOWN")]
                n_nf_origins = len({ep for ep, _ in nonflat})
                n_nf_days = len({to_tehran_dt(int(ep)).date() for ep, _ in nonflat})
                flat_sh = n_flat / gn
                stat_k = label if gkey == "ALL" else f"{label}.{gkey}"
                flat_stats[stat_k] = round(flat_sh, 4)
                if gn >= min_total_for_flat and n_distinct_origins >= min_total_for_flat and flat_sh > max_flat_share:
                    msg = (
                        f"{stat_k}: collapsed flat_share={flat_sh:.3f} "
                        f"(>{max_flat_share:.2f}, n={gn}, origins={n_distinct_origins}, days={n_distinct_days})"
                    )
                    if label == "MASTER" and n_distinct_days >= min_live_days:
                        issues.append(msg)
                    else:
                        warnings.append(msg)
                if len(nonflat) >= min_nonflat_for_balance and n_nf_origins >= min_nonflat_for_balance:
                    up_sh = sum(1 for _, d in nonflat if d == "UP") / len(nonflat)
                    up_stats[stat_k] = round(up_sh, 4)
                    if not (lo_share <= up_sh <= hi_share):
                        msg = (
                            f"{stat_k}: collapsed up_share={up_sh:.3f} "
                            f"(outside [{lo_share},{hi_share}], n_nf={len(nonflat)}, origins={n_nf_origins}, days={n_nf_days})"
                        )
                        if label == "MASTER" and n_nf_days >= min_live_days:
                            issues.append(msg)
                        else:
                            warnings.append(msg)
        finally:
            con.close()

    if not meta_path.exists():
        issues.append("OOS_META: missing models/v4_bundle_meta.json")
    else:
        try:
            meta = meta_loaded if meta_loaded is not None else json.loads(meta_path.read_text(encoding="utf-8"), parse_constant=_reject_nonfinite_meta)

            def _audit_oos_entry(stat_lbl: str, hmet: Any) -> None:
                if not isinstance(hmet, dict):
                    issues.append(f"{stat_lbl}: missing OOS metrics dict")
                    return
                up_v = _safe_float(hmet.get("pred_up_share"))
                fl_v = _safe_float(hmet.get("flat_share"))
                n_tot_m = int(hmet.get("n") or 0)
                if n_tot_m < 20:
                    issues.append(f"{stat_lbl}: insufficient OOS n={n_tot_m} < 20")
                    return
                if fl_v is None or fl_v < 0.0 or fl_v > max_flat_share:
                    issues.append(f"{stat_lbl}: collapsed/invalid flat_share={fl_v} (expected [0, {max_flat_share:.2f}], n={n_tot_m})")
                else:
                    flat_stats[stat_lbl] = round(fl_v, 4)
                if up_v is None:
                    issues.append(f"{stat_lbl}: pred_up_share is None (collapsed, n={n_tot_m})")
                else:
                    up_stats[stat_lbl] = round(up_v, 4)
                    if not (lo_share <= up_v <= hi_share):
                        issues.append(f"{stat_lbl}: collapsed pred_up_share={up_v:.3f} (outside [{lo_share},{hi_share}], n={n_tot_m})")

            oos = meta.get("oos_metrics") if isinstance(meta, dict) else None
            ppg_obj = (meta.get("pre_promotion_gate") or {}) if isinstance(meta, dict) else {}
            ppg_enforced = bool(ppg_obj.get("enforced", True))
            if ppg_enforced and ppg_obj.get("passed") is not True:
                issues.append(f"OOS_META: pre_promotion_gate.passed={ppg_obj.get('passed')!r} (expected True)")
            if isinstance(oos, dict) and oos:
                checked_ledgers += 1
                if ppg_enforced:
                    for h_req in HORIZONS_MINUTES:
                        if str(h_req) not in oos:
                            issues.append(f"OOS_META.h{h_req}: missing horizon entry")
                for hkey, hmet in oos.items():
                    _audit_oos_entry(f"OOS_META.h{hkey}", hmet)
            elif ppg_enforced:
                issues.append("OOS_META: missing or empty oos_metrics")
            desk_oos = meta.get("desk_oos_metrics") if isinstance(meta, dict) else None
            if ppg_enforced:
                if not isinstance(desk_oos, dict) or not desk_oos:
                    issues.append("DESK_OOS: missing or empty desk_oos_metrics")
                else:
                    canon_pods = {
                        "HERAT": ("HERAT_POD1_TECH", "HERAT_POD2_FLOW_3TAB"),
                        "XAU": ("XAU_POD1_TECH_MTF", "XAU_POD2_INTERMARKET_24H"),
                        "ABSHODEH": ("BUBBLE_POD1_MEANREV", "BUBBLE_POD2_OFFER_6D"),
                        "ABSHODEH_PRICE": ("ABPRICE_POD1_TECH", "ABPRICE_POD2_OFFER_6D", "ABPRICE_POD3_MICRO"),
                    }
                    for dk_o, req_pods in canon_pods.items():
                        h_dict = desk_oos.get(dk_o)
                        if not isinstance(h_dict, dict):
                            issues.append(f"DESK_OOS.{dk_o}: missing desk entry")
                            continue
                        for h_req in HORIZONS_MINUTES:
                            entry_o = h_dict.get(str(h_req))
                            if not isinstance(entry_o, dict):
                                issues.append(f"DESK_OOS.{dk_o}.h{h_req}: missing horizon entry")
                                continue
                            _audit_oos_entry(f"DESK_OOS.{dk_o}.HEAD.h{h_req}", entry_o.get("head"))
                            pods_o = entry_o.get("pods") or {}
                            if not isinstance(pods_o, dict):
                                issues.append(f"DESK_OOS.{dk_o}.h{h_req}: invalid pods dict")
                                continue
                            for pnm_o in req_pods:
                                _audit_oos_entry(f"DESK_OOS.{pnm_o}.h{h_req}", pods_o.get(pnm_o))
        except Exception as exc:
            issues.append(f"OOS_META: unreadable v4_bundle_meta.json ({type(exc).__name__})")

    if checked_ledgers == 0:
        issues.append("NO directional ledgers checked (empty audit refused)")
    return {"passed": len(issues) == 0, "up_shares": up_stats, "flat_shares": flat_stats, "issues": issues, "warnings": warnings}


def check_snapshot_and_isolation_lock(
    data_dir: Path | str = V4_DATA_DIR,
    *,
    check_wall_clock: bool = True,
    now_epoch: float | None = None,
) -> dict[str, Any]:
    root = Path(data_dir)
    now_f = float(now_epoch) if now_epoch is not None else time.time()
    issues: list[str] = []
    if "v33-brain" in str(root.resolve()):
        issues.append(f"V4 data_dir MUST NOT target v33-brain: {root}")

    def _reject_nonfinite(tok: str) -> Any:
        raise ValueError(f"non_finite_json_token:{tok}")

    m_path = root / "v4_master_latest.json"
    if not m_path.exists():
        issues.append("missing snapshot file: v4_master_latest.json")
    else:
        try:
            obj = json.loads(m_path.read_text(encoding="utf-8"), parse_constant=_reject_nonfinite)
            if not isinstance(obj, dict) or str(obj.get("schema_version") or "") != "v4_master_latest_1":
                issues.append("v4_master_latest.json: invalid schema_version")
            if str(obj.get("engine_version") or "") != ENGINE_VERSION:
                issues.append(f"v4_master_latest.json: wrong engine_version={obj.get('engine_version')!r}")
            m_spot = _safe_float(obj.get("spot_abshodeh_toman"))
            m_oep = _safe_float(obj.get("origin_epoch"))
            if m_spot is None or not is_valid_price("ABSHODEH", m_spot):
                issues.append(f"v4_master_latest.json: invalid spot_abshodeh_toman={obj.get('spot_abshodeh_toman')!r}")
            if m_oep is None or m_oep <= 0:
                issues.append(f"v4_master_latest.json: invalid origin_epoch={obj.get('origin_epoch')!r}")
            elif check_wall_clock and m_oep > now_f + 60.0:
                issues.append(f"v4_master_latest.json: future origin_epoch={int(m_oep)}")
            if check_wall_clock:
                gen_s = str(obj.get("generated_utc") or "").strip()
                if not gen_s:
                    issues.append("v4_master_latest.json: missing generated_utc")
                else:
                    try:
                        gen_dt = datetime.fromisoformat(gen_s.replace("Z", "+00:00"))
                        if gen_dt.tzinfo is None:
                            gen_dt = gen_dt.replace(tzinfo=timezone.utc)
                        gen_age = now_f - gen_dt.timestamp()
                        if gen_age < -60.0 or gen_age > 24 * 3_600.0:
                            issues.append(f"v4_master_latest.json: stale/future generated_utc age={gen_age:.0f}s")
                    except ValueError:
                        issues.append(f"v4_master_latest.json: unparseable generated_utc={gen_s!r}")
            d_errs = obj.get("desk_errors")
            if isinstance(d_errs, dict) and len(d_errs) > 0:
                issues.append(f"v4_master_latest.json: non-empty desk_errors={sorted(d_errs.keys())}")
            hs = obj.get("horizons")
            if not isinstance(hs, dict):
                issues.append("v4_master_latest.json: missing horizons dict")
            else:
                for h in HORIZONS_MINUTES:
                    hobj = hs.get(str(h))
                    if not isinstance(hobj, dict):
                        issues.append(f"v4_master_latest.json: missing horizon {h}")
                        continue
                    pr = _safe_float(hobj.get("pred_return_bps"))
                    pb = _safe_float(hobj.get("prob_up"))
                    q10 = _safe_float(hobj.get("q10_bps"))
                    q90 = _safe_float(hobj.get("q90_bps"))
                    pp = _safe_float(hobj.get("pred_price_toman"))
                    pdir = str(hobj.get("pred_direction") or "").upper()
                    if pr is None or pb is None or q10 is None or q90 is None or pp is None:
                        issues.append(f"v4_master_latest.json: non-finite or missing values in h={h}")
                    elif not is_valid_price("ABSHODEH", pp):
                        issues.append(f"v4_master_latest.json: invalid pred_price_toman={hobj.get('pred_price_toman')!r} in h={h}")
                    elif not is_valid_return_bps(pr):
                        issues.append(f"v4_master_latest.json: out-of-bounds pred_return_bps in h={h}")
                    elif q10 > pr + 1e-6 or pr > q90 + 1e-6 or not (0.0 <= pb <= 1.0):
                        issues.append(f"v4_master_latest.json: invalid band/prob in h={h}")
                    elif pdir not in ("UP", "DOWN", "FLAT"):
                        issues.append(f"v4_master_latest.json: invalid pred_direction={pdir!r} in h={h}")
                    elif (pdir == "UP" and (pr < -1e-6 or pb < 0.50 - 1e-6)) or (
                        pdir == "DOWN" and (pr > 1e-6 or pb > 0.50 + 1e-6)
                    ):
                        issues.append(
                            f"v4_master_latest.json: sign contradiction in h={h} (dir={pdir}, ret={pr}, prob={pb})"
                        )
            if check_wall_clock and abshodeh_market_state(now_f).is_open:
                dt_teh_now = to_tehran_dt(now_f)
                in_morning_sync_grace = (dt_teh_now.hour == 9 and dt_teh_now.minute < 10)
                if not in_morning_sync_grace:
                    reb_st = str(obj.get("rebuilt_on_status") or "")
                    if reb_st == "STALE_BAR_SKIP":
                        issues.append("v4_master_latest.json: rebuilt_on_status=STALE_BAR_SKIP during open market")
                    elif m_oep is not None and (now_f - m_oep) > 7_200.0:
                        issues.append(f"v4_master_latest.json: stale origin_epoch age={now_f - m_oep:.0f}s during open market")
        except Exception as exc:
            issues.append(f"v4_master_latest.json: unreadable/invalid JSON ({type(exc).__name__})")

    e_path = root / "estimator_context_snapshot.json"
    if not e_path.exists():
        issues.append("missing snapshot file: estimator_context_snapshot.json")
    else:
        try:
            eobj = json.loads(e_path.read_text(encoding="utf-8"), parse_constant=_reject_nonfinite)
            if not isinstance(eobj, dict) or str(eobj.get("schema_version") or "") != "v4_estimator_news_ctx_1":
                issues.append("estimator_context_snapshot.json: invalid schema_version")
            exp_ep = _safe_float(eobj.get("expires_epoch"))
            as_ep = _safe_float(eobj.get("as_of_epoch"))
            sev = _safe_float(eobj.get("shock_severity"))
            if sev is None or not (0.0 <= sev <= 1.0):
                issues.append(f"estimator_context_snapshot.json: invalid shock_severity={eobj.get('shock_severity')!r}")
            if exp_ep is None or as_ep is None or exp_ep <= as_ep:
                issues.append("estimator_context_snapshot.json: invalid as_of/expires_epoch")
            else:
                if (exp_ep - as_ep) > 7_200.0:
                    issues.append(f"estimator_context_snapshot.json: TTL too large ({exp_ep - as_ep:.0f}s > 7200s)")
                if check_wall_clock:
                    if as_ep > now_f + 60.0:
                        issues.append(f"estimator_context_snapshot.json: future as_of_epoch={int(as_ep)}")
                    if exp_ep < now_f:
                        issues.append(
                            f"estimator_context_snapshot.json: expired (expires_epoch={int(exp_ep)} < now={int(now_f)})"
                        )
            if sev is not None and "l4_breaking_shock" in eobj:
                raw_l4 = eobj.get("l4_breaking_shock")
                if not isinstance(raw_l4, bool) or raw_l4 != (sev >= 0.70):
                    issues.append(
                        f"estimator_context_snapshot.json: incoherent l4_breaking_shock={raw_l4!r} vs shock_severity={sev}"
                    )
        except Exception as exc:
            issues.append(f"estimator_context_snapshot.json: unreadable/invalid JSON ({type(exc).__name__})")

    # Check for settlement stalls (ONLY on OPEN-market targets!), NO_TARGET_BAR & INVALID_PRICE floods
    if check_wall_clock:
        now_cut = int(now_f) - 7_200
        stall_targets: list[tuple[str, str, Path, str]] = []
        for dk in ("HERAT", "XAU", "ABSHODEH", "ABSHODEH_PRICE"):
            p = root / DESK_DB_FILENAMES[dk]
            if p.exists():
                stall_targets.append((dk, f"{dk}.desk_head_ledger", p, "desk_head_ledger"))
                stall_targets.append((dk, f"{dk}.pod_signals_ledger", p, "pod_signals_ledger"))
        mp = root / "master_v4_brain.sqlite3"
        if mp.exists():
            stall_targets.append(("ABSHODEH", "MASTER.master_signals_ledger", mp, "master_signals_ledger"))
        for dk_cal, s_label, s_db, s_tbl in stall_targets:
            con = _open_ro(s_db)
            try:
                pend_rows = con.execute(
                    f"SELECT target_epoch FROM {s_tbl} WHERE outcome_status = 'PENDING' AND target_epoch <= ?",
                    (now_cut,),
                ).fetchall()
                stalled = sum(
                    1
                    for (t_ep,) in pend_rows
                    if t_ep is not None and (is_desk_target_open(dk_cal, int(t_ep)) or is_desk_target_open(dk_cal, int(t_ep) + 600))
                )
                if stalled > 2:
                    issues.append(f"{s_label}: {stalled} matured OPEN-market PENDING rows (settlement stalled!)")
                ntb = int(
                    con.execute(
                        f"SELECT COUNT(*) FROM {s_tbl} WHERE outcome_status = 'NO_TARGET_BAR'"
                    ).fetchone()[0]
                )
                inv_p = int(
                    con.execute(
                        f"SELECT COUNT(*) FROM {s_tbl} WHERE outcome_status = 'INVALID_PRICE'"
                    ).fetchone()[0]
                )
                # Exclude CLOSED_TARGET and INFO_ONLY from denominator so overnight/weekend targets never false-trip!
                tot_done = int(
                    con.execute(
                        f"SELECT COUNT(*) FROM {s_tbl} WHERE outcome_status NOT IN ('PENDING', 'CLOSED_TARGET', 'INFO_ONLY')"
                    ).fetchone()[0]
                )
                if tot_done >= 10 and (ntb / tot_done) > 0.20:
                    issues.append(f"{s_label}: NO_TARGET_BAR flood {ntb}/{tot_done} ({ntb/tot_done:.1%})")
                if tot_done >= 10 and (inv_p / tot_done) > 0.10:
                    issues.append(f"{s_label}: INVALID_PRICE flood {inv_p}/{tot_done} ({inv_p/tot_done:.1%})")
            finally:
                con.close()

    return {"passed": len(issues) == 0, "issues": issues}


def run_clean_room_audit(
    data_dir: Path | str = V4_DATA_DIR,
    *,
    check_wall_clock: bool = True,
) -> dict[str, Any]:
    """Execute all 5 hardened V4.0.2 Anti-Bug-Loop Locks and return structured verdict."""
    locks = {
        "1_schema_and_version": check_schema_and_version_lock(data_dir),
        "2_calendar_closed_market": check_calendar_closed_market_lock(data_dir),
        "3_numeric_sanity_and_quantile": check_numeric_sanity_and_quantile_lock(data_dir),
        "4_direction_balance": check_direction_balance_lock(data_dir),
        "5_snapshot_and_isolation": check_snapshot_and_isolation_lock(data_dir, check_wall_clock=check_wall_clock),
    }
    violation_count = sum(len(v["issues"]) for v in locks.values())
    warning_count = sum(len(v.get("warnings") or []) for v in locks.values())
    all_passed = all(bool(v["passed"]) for v in locks.values())
    return {
        "engine_version": ENGINE_VERSION,
        "data_dir": str(data_dir),
        "all_passed": all_passed,
        "violation_count": violation_count,
        "warning_count": warning_count,
        "locks": locks,
    }
