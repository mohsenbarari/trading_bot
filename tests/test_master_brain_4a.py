"""Tests for the V3 Phase 4A Master Brain pure quant structural core."""

from __future__ import annotations

import ast
from datetime import datetime, timedelta, timezone
import importlib.util
import json
import math
from pathlib import Path
import re
import sqlite3
import subprocess
import tempfile
import unittest
from types import SimpleNamespace

from core.market_intelligence.pod_orchestrator import eval_ledger as el
from core.market_intelligence.pod_orchestrator import master_brain as mb

REPO_ROOT = Path(__file__).resolve().parents[1]
MODULE_PATH = (
    REPO_ROOT
    / "core"
    / "market_intelligence"
    / "pod_orchestrator"
    / "master_brain.py"
)
SCRIPT_PATH = REPO_ROOT / "scripts" / "run_pod_orchestrator.py"
HAVE_NUMPY = importlib.util.find_spec("numpy") is not None
HORIZONS = ("30m", "60m", "240m")
HORIZON_SECONDS = {"30m": 1_800, "60m": 3_600, "240m": 14_400}
TEHRAN_TZ = timezone(timedelta(hours=3, minutes=30))
HERAT_TOMAN = 92_000.0
XAU_USD = 2_650.0
MESGHAL_F = el.MESGHAL_PER_OUNCE_FACTOR
PARITY_TOMAN = XAU_USD * HERAT_TOMAN * MESGHAL_F
ORIGIN_TOMAN = PARITY_TOMAN * math.exp(45.0 / 10_000.0)


def _utc(year: int, month: int, day: int, hour: int, minute: int = 0) -> int:
    return int(
        datetime(year, month, day, hour, minute, tzinfo=timezone.utc).timestamp()
    )


def _tehran(year: int, month: int, day: int, hour: int, minute: int = 0) -> int:
    return int(
        datetime(year, month, day, hour, minute, tzinfo=TEHRAN_TZ).timestamp()
    )


def _fused_branch(
    p50: float,
    *,
    p10: float | None = None,
    p90: float | None = None,
    branch_id: str = "xau_desk_fused",
    available: bool = True,
    abstain_reason: str = "",
) -> SimpleNamespace:
    return SimpleNamespace(
        branch_id=branch_id,
        horizon="60m",
        desk_group="TEST",
        native_asset="TEST",
        available=bool(available),
        decision_state="CALL_UP" if available else "ABSTAIN",
        abstain_reason=str(abstain_reason),
        p10_bps=float(p50 - 15.0 if p10 is None else p10),
        p50_bps=float(p50),
        p90_bps=float(p50 + 15.0 if p90 is None else p90),
        prob_up=0.5,
        prob_range=0.3,
        prob_down=0.2,
        confidence=0.5,
        meta={},
    )


def _desk_synthesis(
    *,
    state_attr: str,
    branch_id: str,
    p50: float,
    state: str = "OPEN",
    shield_mode: str = "CLEAR",
    fusion_mode: str = "QUANT_CORE_FUSED",
    shared_drivers: list[str] | None = None,
    bazaar_closure_alert: bool = False,
) -> SimpleNamespace:
    horizons: dict[str, SimpleNamespace] = {}
    for horizon in HORIZONS:
        horizons[horizon] = SimpleNamespace(
            **{
                state_attr: state,
                "fused_branch": _fused_branch(p50, branch_id=branch_id),
                "shield_mode": shield_mode,
                "fusion_mode": fusion_mode,
                "shared_drivers": list(shared_drivers or []),
                "bazaar_closure_alert": bool(bazaar_closure_alert),
                "tehran_market_state": "OPEN",
            }
        )
    return SimpleNamespace(horizons=horizons)


def _bubble_synthesis(
    *,
    beta_up: float = -0.42,
    beta_down: float = -0.42,
    flat_bps: float = 0.0,
    cond_sigma_bps: float = 18.0,
    uncond_bps: float | None = None,
    shield_mode: str = "CLEAR",
    fusion_mode: str = "QUANT_CORE_JOINT_MC",
    bazaar_closure_alert: bool = False,
    offer_available: bool = True,
    abstain_reason: str = "",
) -> SimpleNamespace:
    uncond = float(flat_bps if uncond_bps is None else uncond_bps)
    horizons: dict[str, SimpleNamespace] = {}
    for horizon in HORIZONS:
        curve = {
            "flat_p50_bps": float(flat_bps),
            "beta_up": float(beta_up),
            "beta_down": float(beta_down),
            "cond_resid_sigma_bps": float(cond_sigma_bps),
            "empirical_beta": -0.42,
            "empirical_samples": 120,
            "scenario_shock_bps": 24.0,
            "expected_parity_bps": 0.0,
        }
        offer = SimpleNamespace(
            branch_id="bubble_with_offer_session",
            horizon=horizon,
            desk_group="BUBBLE",
            native_asset="LOG_BUBBLE_BPS",
            available=bool(offer_available),
            decision_state="CALL_RANGE" if offer_available else "ABSTAIN",
            abstain_reason=str(abstain_reason),
            p10_bps=uncond - 20.0,
            p50_bps=uncond,
            p90_bps=uncond + 20.0,
            prob_up=0.2,
            prob_range=0.6,
            prob_down=0.2,
            confidence=0.5,
            meta={"uncond_p50_bps": uncond, "fusion_mode": str(fusion_mode)},
        )
        horizons[horizon] = SimpleNamespace(
            tehran_market_state="OPEN",
            offer_session_branch=offer,
            conditional_response_curve=curve,
            shield_mode=str(shield_mode),
            fusion_mode=str(fusion_mode),
            bazaar_closure_alert=bool(bazaar_closure_alert),
            shared_drivers=[],
            meta={},
        )
    return SimpleNamespace(horizons=horizons)


def _default_desks(
    *,
    xau_p50: float = 18.0,
    herat_p50: float = 12.0,
    bubble: SimpleNamespace | None = None,
) -> tuple[SimpleNamespace, SimpleNamespace, SimpleNamespace]:
    xau = _desk_synthesis(
        state_attr="xau_market_state", branch_id="xau_desk_fused", p50=xau_p50
    )
    herat = _desk_synthesis(
        state_attr="herat_market_state",
        branch_id="herat_desk_fused",
        p50=herat_p50,
        shared_drivers=["ME_KINETIC_SHARED"],
    )
    return xau, herat, bubble if bubble is not None else _bubble_synthesis()


def _synthesize(
    tick: int,
    *,
    xau: SimpleNamespace | None = None,
    herat: SimpleNamespace | None = None,
    bubble: SimpleNamespace | None = None,
    ohlcv: Path | str | None = None,
    ledger: Path | str | None = None,
    clocks=None,
    layer1: dict | None = None,
    priors: dict | None = None,
) -> mb.MasterBrain4ASynthesis:
    default_xau, default_herat, default_bubble = _default_desks()
    return mb.synthesize_master_brain_4a(
        xau_synthesis=xau or default_xau,
        herat_synthesis=herat or default_herat,
        bubble_synthesis=bubble or default_bubble,
        tick_epoch=tick,
        clocks=clocks,
        layer1_snapshot=layer1
        if layer1 is not None
        else {"market_snapshot": {"origin_abshodeh_toman": ORIGIN_TOMAN}},
        ohlcv_db_path=ohlcv,
        eval_ledger_db_path=ledger,
        priors=priors,
    )


def _create_ohlcv(
    path: Path, bars: list[tuple[str, int, float, float, float]]
) -> None:
    """``(series_code, close_epoch, close, buy_count, sell_count)`` rows."""

    conn = sqlite3.connect(str(path))
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS rollup_bars (
            timeframe TEXT NOT NULL,
            series_code TEXT NOT NULL,
            bar_epoch INTEGER NOT NULL,
            open REAL, high REAL, low REAL, close REAL,
            tick_count INTEGER,
            buy_count INTEGER DEFAULT 0,
            sell_count INTEGER DEFAULT 0,
            PRIMARY KEY (timeframe, series_code, bar_epoch)
        )
        """
    )
    conn.executemany(
        "INSERT OR REPLACE INTO rollup_bars "
        "(timeframe, series_code, bar_epoch, open, high, low, close, "
        "buy_count, sell_count) VALUES ('5m', ?, ?, ?, ?, ?, ?, ?, ?)",
        [
            (
                series,
                int(close_epoch) - 300,
                float(close),
                float(close),
                float(close),
                float(close),
                float(buy),
                float(sell),
            )
            for series, close_epoch, close, buy, sell in bars
        ],
    )
    conn.commit()
    conn.close()


class _StepParityWalker:
    """Deterministic 30m parity walk with ``absh = base * parity ** expo``."""

    def __init__(self, *, expo: float = 0.45, seed: int = 12_345) -> None:
        self.expo = float(expo)
        self.seed = int(seed)
        self.level = 0.0
        self.step = 0.0

    def _next_step(self) -> float:
        self.seed = (1_103_515_245 * self.seed + 12_345) % (2**31)
        return -90.0 + float(self.seed % 180)

    def bars(
        self, *, start_tehran_day: datetime, days: int
    ) -> list[tuple[str, int, float, float, float]]:
        rows: list[tuple[str, int, float, float, float]] = []
        for day in range(days):
            day_open = start_tehran_day + timedelta(days=day)
            for index in range(143):
                if index % 6 == 0:
                    self.step = self._next_step()
                    self.level += self.step
                close_epoch = int(day_open.timestamp()) + index * 300
                parity = PARITY_TOMAN * math.exp(self.level / 10_000.0)
                absh = PARITY_TOMAN * math.exp(self.expo * self.level / 10_000.0)
                rows.append((el.ABSHODEH_SERIES, close_epoch, absh, 10, 10))
                rows.append((el.HERAT_SERIES, close_epoch, HERAT_TOMAN, 10, 10))
                rows.append(
                    (
                        el.XAU_SERIES,
                        close_epoch,
                        parity / HERAT_TOMAN / MESGHAL_F,
                        10,
                        10,
                    )
                )
        return rows


def _target_rows(
    tick: int, *, end_bps: float = 120.0
) -> list[tuple[str, int, float, float, float]]:
    """Closed origin bar at ``tick`` plus post-target Abshodeh bars."""

    rows: list[tuple[str, int, float, float, float]] = []
    for close_epoch in (tick - 300, tick):
        rows.append((el.ABSHODEH_SERIES, close_epoch, ORIGIN_TOMAN, 10, 10))
        rows.append((el.HERAT_SERIES, close_epoch, HERAT_TOMAN, 10, 10))
        rows.append((el.XAU_SERIES, close_epoch, XAU_USD, 10, 10))
    moved = ORIGIN_TOMAN * math.exp(end_bps / 10_000.0)
    for seconds in HORIZON_SECONDS.values():
        target = tick + seconds
        rows.append((el.ABSHODEH_SERIES, target, moved, 10, 10))
        rows.append((el.HERAT_SERIES, target, HERAT_TOMAN, 10, 10))
        rows.append((el.XAU_SERIES, target, XAU_USD, 10, 10))
    return rows


def _write_true_error_ledger(
    path: Path,
    *,
    origin: int,
    horizon: str = "60m",
    n_past: int = 40,
    n_future: int = 5,
    closed_xau_rows: int = 0,
) -> None:
    """Causally settled matched desk rows (plus rows that must be ignored)."""

    el.EvalLedgerStore(path).init_schema()
    conn = sqlite3.connect(str(path))
    rows: list[tuple[int, int, int, float]] = []
    for index in range(n_past):
        tick = origin - (index + 1) * 3_600
        rows.append((tick, tick + 1_800, tick + 2_100, 1.0))
    for index in range(n_future):
        tick = origin - 30 * 86_400 - index * 3_600
        rows.append((tick, tick + 1_800, origin + 3_600 + index, 99.0))
    try:
        for index, (tick, target, settled, scale) in enumerate(rows):
            closed_xau = index < int(closed_xau_rows)
            e_x = scale * 4.0 * math.sin(index * 0.9)
            e_h = scale * 6.0 * math.cos(index * 1.3)
            e_b = -0.42 * (e_x + e_h) + scale * 2.5 * math.sin(index * 0.7)
            xau_p50, herat_p50, bubble_p50 = 5.0, -3.0, 1.5
            conn.execute(
                "INSERT OR REPLACE INTO eval_outcomes ("
                "tick_epoch, horizon, origin_bar_epoch, target_epoch, status, "
                "settled_epoch, abshodeh_status, herat_status, xau_status, "
                "bubble_status, actual_abshodeh_log_bps, actual_herat_log_bps, "
                "actual_xau_log_bps, actual_delta_log_bubble_bps) "
                "VALUES (?, ?, ?, ?, 'SETTLED', ?, 'SETTLED', 'SETTLED', "
                "?, 'SETTLED', 40.0, ?, ?, ?)",
                (
                    tick,
                    horizon,
                    tick,
                    target,
                    settled,
                    "MARKET_CLOSED" if closed_xau else "SETTLED",
                    herat_p50 + e_h,
                    xau_p50 + e_x,
                    bubble_p50 + e_b,
                ),
            )
            branches = [
                ("herat_desk_fused", herat_p50),
                ("bubble_with_offer_session", bubble_p50),
            ]
            if not closed_xau:
                branches.insert(0, ("xau_desk_fused", xau_p50))
            for branch_id, p50 in branches:
                conn.execute(
                    "INSERT OR REPLACE INTO eval_branch_predictions ("
                    "tick_epoch, horizon, branch_id, desk_group, native_asset, "
                    "available, decision_state, p10_bps, p50_bps, p90_bps) "
                    "VALUES (?, ?, ?, 'TEST', 'TEST', 1, 'CALL_UP', ?, ?, ?)",
                    (tick, horizon, branch_id, p50 - 10.0, p50, p50 + 10.0),
                )
        conn.commit()
    finally:
        conn.close()


def _imported_modules(source: str) -> set[str]:
    tree = ast.parse(source)
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                names.add(alias.name)
        elif isinstance(node, ast.ImportFrom):
            prefix = "." * int(node.level or 0)
            names.add(f"{prefix}{node.module or ''}")
    return names


class PureStdlibAuditTests(unittest.TestCase):
    """Phase 4A must be pure stdlib with zero LLM authority."""

    def test_master_brain_imports_pure_stdlib(self) -> None:
        completed = subprocess.run(
            [
                "/usr/bin/python3",
                "-c",
                "import core.market_intelligence.pod_orchestrator.master_brain;"
                " print('STDLIB_OK')",
            ],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertIn("STDLIB_OK", completed.stdout)

    def test_no_forbidden_imports_in_module_source(self) -> None:
        source = MODULE_PATH.read_text(encoding="utf-8")
        modules = _imported_modules(source)
        forbidden_roots = {
            "numpy",
            "pandas",
            "scipy",
            "lightgbm",
            "sklearn",
            "pyarrow",
            "requests",
            "httpx",
            "urllib3",
            "socket",
            "aiohttp",
        }
        for module in modules:
            root = module.lstrip(".").split(".")[0]
            self.assertNotIn(root, forbidden_roots, module)
            self.assertNotIn("llm", module.lower(), module)
            self.assertNotIn("bus", module.split(".")[-1], module)
        local_allowed = {"contracts", "eval_ledger", "desk_bubble"}
        for module in modules:
            if module.startswith("core.market_intelligence.pod_orchestrator."):
                leaf = module.rsplit(".", 1)[-1]
                self.assertIn(leaf, local_allowed, module)

    def test_zero_llm_authority_and_no_micro_double_count(self) -> None:
        source = MODULE_PATH.read_text(encoding="utf-8")
        code = re.sub(r'""".*?"""', "", source, flags=re.S)
        code = "\n".join(
            line for line in code.splitlines() if not line.strip().startswith("#")
        )
        self.assertIsNone(re.search(r"\bmu_micro\b", code))
        self.assertIn("mu_micro_removed", code)
        synthesis = _synthesize(_utc(2026, 12, 15, 10, 0))
        self.assertFalse(synthesis.llm_authority_enabled)
        self.assertTrue(synthesis.mu_micro_removed)
        payload = synthesis.to_dict()
        self.assertFalse(payload["llm_authority_enabled"])
        self.assertTrue(payload["mu_micro_removed"])
        self.assertEqual(payload["schema_version"], mb.MASTER_BRAIN_4A_SCHEMA_VERSION)
        self.assertEqual(
            mb.DEFAULT_MASTER_BRAIN_4A_LATEST_JSON.name,
            "master_brain_4a_latest.json",
        )
        self.assertEqual(mb.MASTER_BRAIN_4A_BRANCH_ID, "quant_core_4a")
        self.assertEqual(
            mb.RESIDUAL_SOURCE_MODES,
            (
                "TRUE_DESK_FORECAST_ERROR",
                "COLD_START_RETURN_PROXY",
                "GAUSSIAN_FALLBACK",
            ),
        )
        self.assertEqual(
            mb.BRAIN_DECISION_REGIMES,
            (
                "BRAIN_DIRECTIONAL_CALL",
                "BRAIN_FLAT_CONVICTION",
                "BRAIN_ABSTAIN",
                "BRAIN_STALE_OR_CLOSED",
            ),
        )
        priors = mb.MASTER_BRAIN_4A_DEFAULT_PRIORS
        self.assertEqual(priors["mc_paths"], 500)
        self.assertEqual(priors["min_true_error_samples"], 36)
        self.assertEqual(priors["min_cold_start_samples"], 24)
        self.assertEqual(priors["abshodeh_cap_bps"]["240m"], 320.0)
        self.assertTrue(priors["experimental_prior"])


class PathIdentityTests(unittest.TestCase):
    """Exact path-level log-return identity + deterministic N=500 Monte Carlo."""

    def setUp(self) -> None:
        self.tick = _utc(2026, 12, 15, 10, 0)  # Tuesday 13:30 Tehran, all open

    def test_exact_identity_determinism_and_coherent_quantiles(self) -> None:
        first = _synthesize(self.tick)
        second = _synthesize(self.tick)
        self.assertEqual(first.to_dict(), second.to_dict())
        self.assertEqual(len(first.all_branch_predictions()), 3)
        self.assertEqual(sorted(first.horizons), ["240m", "30m", "60m"])
        for horizon, verdict in first.horizons.items():
            self.assertEqual(verdict.status, "OK", horizon)
            self.assertIn(verdict.fusion_mode, ("QUANT_CORE_JOINT_MC",), horizon)
            self.assertEqual(verdict.mc_paths, 500)
            self.assertEqual(len(verdict.paths_bps), 500)
            self.assertNotIn("paths_bps", verdict.to_dict())
            means = verdict.factor_means_bps
            self.assertLess(means["max_path_identity_err_bps"], 1e-9)
            self.assertEqual(means["max_path_identity_err_bps"], 0.0)
            self.assertAlmostEqual(
                means["abshodeh_bps"],
                means["xau_bps"] + means["herat_bps"] + means["delta_bubble_bps"],
                places=2,
            )
            self.assertAlmostEqual(
                means["parity_bps"], means["xau_bps"] + means["herat_bps"], places=2
            )
            branch = verdict.quant_branch
            self.assertEqual(branch.branch_id, "quant_core_4a")
            self.assertEqual(branch.desk_group, "BRAIN")
            self.assertEqual(branch.native_asset, "ABSHODEH_PAPER_TOMORROW")
            self.assertTrue(branch.available)
            self.assertLessEqual(branch.p10_bps, branch.p50_bps)
            self.assertLessEqual(branch.p50_bps, branch.p90_bps)
            total = branch.prob_up + branch.prob_range + branch.prob_down
            self.assertAlmostEqual(total, 1.0, places=9)
            self.assertGreater(branch.prob_range, 0.0)
            expected_p50 = ORIGIN_TOMAN * math.exp(branch.p50_bps / 10_000.0)
            self.assertAlmostEqual(verdict.target_p50_toman, expected_p50, places=4)
            self.assertAlmostEqual(
                verdict.target_p10_toman,
                ORIGIN_TOMAN * math.exp(branch.p10_bps / 10_000.0),
                places=4,
            )
            self.assertAlmostEqual(
                verdict.target_p90_toman,
                ORIGIN_TOMAN * math.exp(branch.p90_bps / 10_000.0),
                places=4,
            )
            self.assertEqual(verdict.origin_abshodeh_toman, ORIGIN_TOMAN)
            self.assertEqual(branch.meta["residual_source"], "GAUSSIAN_FALLBACK")
            self.assertEqual(branch.meta["residual_samples"], 0)
            self.assertFalse(branch.meta["llm_authority_enabled"])
            self.assertTrue(branch.meta["mu_micro_removed"])
            self.assertEqual(len(verdict.abshodeh_paths_sample), 5)
            self.assertEqual(
                len(verdict.to_dict()["abshodeh_paths_sample"]), 5
            )

    def test_seed_is_stable_per_tick_horizon_and_never_negative(self) -> None:
        seed_a = mb._residual_seed(1_700_000_000, "60m", 500)
        seed_b = mb._residual_seed(1_700_000_000, "60m", 500)
        seed_c = mb._residual_seed(1_700_000_060, "60m", 500)
        self.assertEqual(seed_a, seed_b)
        self.assertNotEqual(seed_a, seed_c)
        self.assertGreater(seed_a, 0)

    def test_mc_paths_prior_is_honoured(self) -> None:
        synthesis = _synthesize(self.tick, priors={"mc_paths": 64})
        for verdict in synthesis.horizons.values():
            self.assertEqual(verdict.mc_paths, 64)
            self.assertEqual(len(verdict.paths_bps), 64)
            self.assertEqual(verdict.factor_means_bps["max_path_identity_err_bps"], 0.0)


class ConditionalAbsorptionTests(unittest.TestCase):
    """State-dependent absorption must propagate through every path."""

    def test_rich_bubble_absorbs_a_herat_rally_more_than_a_cheap_bubble(self) -> None:
        tick = _utc(2026, 12, 15, 10, 0)
        xau, herat, _ = _default_desks(xau_p50=0.0, herat_p50=60.0)
        rich = _synthesize(
            tick,
            xau=xau,
            herat=herat,
            bubble=_bubble_synthesis(beta_up=-0.65, beta_down=-0.15, flat_bps=0.0),
        )
        cheap = _synthesize(
            tick,
            xau=xau,
            herat=herat,
            bubble=_bubble_synthesis(beta_up=-0.20, beta_down=-0.05, flat_bps=0.0),
        )
        for horizon in HORIZONS:
            rich_means = rich.horizons[horizon].factor_means_bps
            cheap_means = cheap.horizons[horizon].factor_means_bps
            self.assertAlmostEqual(cheap_means["herat_bps"], 60.0, delta=2.0)
            self.assertAlmostEqual(rich_means["herat_bps"], 60.0, delta=2.0)
            self.assertGreater(rich_means["parity_bps"], 50.0)
            self.assertLess(rich_means["delta_bubble_bps"], 0.0)
            self.assertLess(rich_means["abshodeh_bps"], rich_means["parity_bps"])
            self.assertLess(
                rich_means["abshodeh_bps"],
                cheap_means["abshodeh_bps"],
                horizon,
            )

    def test_paths_are_the_exact_factor_sum_and_mean_matches(self) -> None:
        tick = _utc(2026, 12, 15, 10, 0)
        synthesis = _synthesize(
            tick, bubble=_bubble_synthesis(beta_up=-0.65, beta_down=-0.10, flat_bps=4.0)
        )
        for horizon, verdict in synthesis.horizons.items():
            paths = verdict.paths_bps
            self.assertEqual(len(paths), 500)
            self.assertAlmostEqual(
                sum(paths) / len(paths),
                verdict.factor_means_bps["abshodeh_bps"],
                places=2,
            )
            self.assertEqual(verdict.factor_means_bps["max_path_identity_err_bps"], 0.0)
            meta = verdict.to_dict()["meta"]
            self.assertEqual(
                meta["factor_sigmas_bps"]["delta_bubble"], 18.0
            )


class ResidualHonestyTests(unittest.TestCase):
    """Honest residual ladder: GAUSSIAN -> COLD_START -> TRUE desk error."""

    def setUp(self) -> None:
        self.tick = _utc(2026, 12, 15, 10, 0)

    def test_empty_inputs_fall_back_to_gaussian(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            missing = Path(tmp) / "missing.sqlite3"
            synthesis = _synthesize(self.tick, ohlcv=missing, ledger=missing)
        for horizon, verdict in synthesis.horizons.items():
            self.assertEqual(verdict.residual_source, "GAUSSIAN_FALLBACK", horizon)
            self.assertEqual(verdict.residual_samples, 0, horizon)

    def test_populated_14d_ohlcv_promotes_to_cold_start_proxy(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ohlcv = Path(tmp) / "ohlcv.sqlite3"
            _create_ohlcv(
                ohlcv,
                _StepParityWalker().bars(
                    start_tehran_day=datetime(2026, 12, 1, 9, 5, tzinfo=TEHRAN_TZ),
                    days=14,
                ),
            )
            clocks = el.resolve_canonical_clocks(self.tick, ohlcv)
            origin = int(clocks["60m"].origin_bar_epoch)
            triples = mb.load_cold_start_return_triples(
                ohlcv, origin_bar_epoch=origin, horizon="60m"
            )
            self.assertGreaterEqual(len(triples), 24)
            synthesis = _synthesize(self.tick, ohlcv=ohlcv)
        for horizon, verdict in synthesis.horizons.items():
            self.assertEqual(
                verdict.residual_source, "COLD_START_RETURN_PROXY", horizon
            )
            self.assertGreaterEqual(verdict.residual_samples, 24, horizon)
            sigmas = verdict.meta["factor_sigmas_bps"]
            self.assertGreater(sigmas["xau"], 0.0)
            self.assertGreater(sigmas["delta_bubble"], 0.0)

    def test_cold_start_loader_skips_the_tehran_overnight_span(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ohlcv = Path(tmp) / "ohlcv.sqlite3"
            start = _tehran(2026, 12, 14, 20, 0)  # open
            end = start + 14_400  # 00:00 Tehran -> crosses the 22:00 close
            _create_ohlcv(
                ohlcv,
                [
                    (el.ABSHODEH_SERIES, start, ORIGIN_TOMAN, 10, 10),
                    (el.ABSHODEH_SERIES, end, ORIGIN_TOMAN, 10, 10),
                    (el.HERAT_SERIES, start, HERAT_TOMAN, 10, 10),
                    (el.HERAT_SERIES, end, HERAT_TOMAN, 10, 10),
                    (el.XAU_SERIES, start, XAU_USD, 10, 10),
                    (el.XAU_SERIES, end, XAU_USD, 10, 10),
                ],
            )
            triples = mb.load_cold_start_return_triples(
                ohlcv, origin_bar_epoch=end, horizon="240m"
            )
        self.assertEqual(triples, [])

    def test_settled_true_errors_promote_and_future_rows_are_ignored(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ledger = Path(tmp) / "v3_eval_ledger.sqlite3"
            _write_true_error_ledger(
                ledger, origin=self.tick, horizon="60m", n_past=40, n_future=8
            )
            triples = mb.load_true_desk_error_triples(
                ledger, origin_bar_epoch=self.tick, horizon="60m"
            )
            self.assertEqual(len(triples), 40)
            mean_x = sum(item[0] for item in triples) / len(triples)
            mean_h = sum(item[1] for item in triples) / len(triples)
            mean_b = sum(item[2] for item in triples) / len(triples)
            self.assertAlmostEqual(mean_x, 0.0, places=5)
            self.assertAlmostEqual(mean_h, 0.0, places=5)
            self.assertAlmostEqual(mean_b, 0.0, places=5)
            self.assertGreater(max(abs(item[0]) for item in triples), 1.0)
            synthesis = _synthesize(self.tick, ledger=ledger)
        verdict = synthesis.horizons["60m"]
        self.assertEqual(verdict.residual_source, "TRUE_DESK_FORECAST_ERROR")
        self.assertEqual(verdict.residual_samples, 40)
        self.assertAlmostEqual(verdict.meta["empirical_beta"], -0.42, places=4)
        for horizon in ("30m", "240m"):
            self.assertEqual(
                synthesis.horizons[horizon].residual_source, "GAUSSIAN_FALLBACK"
            )
        # Honest measured error magnitudes are preserved (not rescaled down).
        sigmas = verdict.meta["factor_sigmas_bps"]
        self.assertGreater(sigmas["xau"], 1.0)

    def test_closed_xau_rows_are_accepted_with_zero_parity_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ledger = Path(tmp) / "v3_eval_ledger.sqlite3"
            _write_true_error_ledger(
                ledger,
                origin=self.tick,
                horizon="60m",
                n_past=40,
                n_future=0,
                closed_xau_rows=3,
            )
            triples = mb.load_true_desk_error_triples(
                ledger, origin_bar_epoch=self.tick, horizon="60m"
            )
        self.assertEqual(len(triples), 40)
        # 3 rows had no XAU branch (closed venue) yet still contribute a triple.
        with tempfile.TemporaryDirectory() as tmp:
            ledger = Path(tmp) / "v3_eval_ledger.sqlite3"
            _write_true_error_ledger(
                ledger, origin=self.tick, horizon="60m", n_past=37, n_future=0
            )
            without = mb.load_true_desk_error_triples(
                ledger, origin_bar_epoch=self.tick, horizon="60m"
            )
        self.assertEqual(len(without), 37)
        self.assertGreater(len(triples), len(without))


class VenueClockTests(unittest.TestCase):
    """Exact per-venue clock isolation on every single path."""

    def test_saturday_xau_closed_is_exactly_zero_on_all_paths(self) -> None:
        tick = _utc(2026, 12, 19, 10, 0)  # Saturday 13:30 Tehran
        synthesis = _synthesize(tick, priors={"mc_paths": 128})
        for horizon, verdict in synthesis.horizons.items():
            self.assertEqual(verdict.xau_market_state, "CLOSED_FULL_HORIZON", horizon)
            self.assertEqual(verdict.factor_means_bps["xau_bps"], 0.0, horizon)
            self.assertEqual(
                verdict.meta["factor_sigmas_bps"]["xau"], 0.0, horizon
            )
            self.assertGreater(verdict.factor_means_bps["herat_bps"], 0.0, horizon)
            self.assertEqual(len(verdict.paths_bps), 128)

    def test_saturday_2130_tehran_is_pure_domestic_bubble(self) -> None:
        tick = _utc(2026, 12, 19, 18, 0)  # Saturday 21:30 Tehran
        synthesis = _synthesize(tick)
        verdict = synthesis.horizons["30m"]
        self.assertEqual(verdict.xau_market_state, "CLOSED_FULL_HORIZON")
        self.assertEqual(verdict.herat_market_state, "CLOSED_FULL_HORIZON")
        self.assertEqual(verdict.tehran_market_state, "CLOSES_MID_HORIZON")
        self.assertEqual(verdict.fusion_mode, "DOMESTIC_BUBBLE_ONLY_MC")
        means = verdict.factor_means_bps
        self.assertEqual(means["xau_bps"], 0.0)
        self.assertEqual(means["herat_bps"], 0.0)
        self.assertEqual(means["parity_bps"], 0.0)
        self.assertNotEqual(means["delta_bubble_bps"], 0.0)
        self.assertAlmostEqual(means["abshodeh_bps"], means["delta_bubble_bps"], places=2)
        self.assertEqual(verdict.meta["factor_sigmas_bps"]["xau"], 0.0)
        self.assertEqual(verdict.meta["factor_sigmas_bps"]["herat"], 0.0)
        self.assertGreater(verdict.meta["factor_sigmas_bps"]["delta_bubble"], 0.0)

    def test_tehran_closed_full_horizon_emits_closed_zero(self) -> None:
        tick = _utc(2026, 12, 19, 20, 0)  # Saturday 23:30 Tehran
        synthesis = _synthesize(tick)
        verdict = synthesis.horizons["60m"]
        self.assertEqual(verdict.tehran_market_state, "CLOSED_FULL_HORIZON")
        self.assertEqual(verdict.fusion_mode, "CLOSED_ZERO")
        self.assertEqual(verdict.status, "MARKET_CLOSED")
        self.assertEqual(verdict.brain_decision_regime, "BRAIN_STALE_OR_CLOSED")
        branch = verdict.quant_branch
        self.assertEqual((branch.p10_bps, branch.p50_bps, branch.p90_bps), (0.0, 0.0, 0.0))
        self.assertEqual(branch.prob_range, 1.0)
        self.assertEqual(branch.decision_state, "ABSTAIN")
        self.assertEqual(branch.abstain_reason, "TEHRAN_CLOSED_FULL_HORIZON")
        self.assertEqual(verdict.target_p50_toman, verdict.origin_abshodeh_toman)
        self.assertEqual(verdict.factor_means_bps["max_path_identity_err_bps"], 0.0)
        self.assertTrue(all(path == 0.0 for path in verdict.paths_bps))

    def test_tehran_reopens_mid_horizon_emits_gap_guard(self) -> None:
        tick = _utc(2026, 12, 15, 4, 0)  # Tuesday 07:30 Tehran
        xau, herat, bubble = _default_desks(xau_p50=0.0, herat_p50=0.0)
        synthesis = _synthesize(
            tick,
            xau=xau,
            herat=herat,
            bubble=_bubble_synthesis(flat_bps=0.0),
        )
        self.assertEqual(
            synthesis.horizons["30m"].tehran_market_state, "CLOSED_FULL_HORIZON"
        )
        verdict = synthesis.horizons["240m"]
        self.assertEqual(verdict.tehran_market_state, "REOPENS_MID_HORIZON")
        self.assertEqual(verdict.fusion_mode, "REOPEN_GAP_GUARD")
        self.assertGreater(verdict.quant_branch.p90_bps - verdict.quant_branch.p10_bps, 0.0)
        self.assertEqual(verdict.quant_branch.decision_state, "ABSTAIN")
        self.assertEqual(
            verdict.quant_branch.abstain_reason,
            "TEHRAN_REOPENS_MID_HORIZON_GAP_RISK",
        )
        self.assertEqual(verdict.brain_decision_regime, "BRAIN_ABSTAIN")


class ShiftPrimitiveTests(unittest.TestCase):
    """Phase 4B deterministic path-shift primitive keeps path-level parity."""

    def test_shift_moves_every_quantile_by_exactly_shift_bps(self) -> None:
        tick = _utc(2026, 12, 15, 10, 0)
        verdict = _synthesize(tick).horizons["60m"]
        paths = verdict.paths_bps
        base = mb.recompute_distribution_from_shifted_paths(
            paths,
            shift_bps=0.0,
            deadband_bps=15.0,
            origin_abshodeh_toman=verdict.origin_abshodeh_toman,
        )
        shifted = mb.recompute_distribution_from_shifted_paths(
            paths,
            shift_bps=15.0,
            deadband_bps=15.0,
            origin_abshodeh_toman=verdict.origin_abshodeh_toman,
        )
        for key in ("p10_bps", "p50_bps", "p90_bps"):
            self.assertAlmostEqual(shifted[key] - base[key], 15.0, places=9)
        self.assertAlmostEqual(shifted["mean_bps"] - base["mean_bps"], 15.0, places=9)
        self.assertGreaterEqual(shifted["prob_up"], base["prob_up"])
        for block in (base, shifted):
            total = block["prob_up"] + block["prob_range"] + block["prob_down"]
            self.assertAlmostEqual(total, 1.0, places=9)
            expected = verdict.origin_abshodeh_toman * math.exp(
                block["p50_bps"] / 10_000.0
            )
            self.assertAlmostEqual(block["target_p50_toman"], expected, places=4)

    def test_zero_paths_and_cap_are_handled_safely(self) -> None:
        empty = mb.recompute_distribution_from_shifted_paths(
            [], deadband_bps=15.0, origin_abshodeh_toman=0.0
        )
        self.assertEqual(empty["n_paths"], 0)
        self.assertEqual(empty["prob_range"], 1.0)
        self.assertEqual(empty["target_p50_toman"], 0.0)
        capped = mb.recompute_distribution_from_shifted_paths(
            [0.0, 0.0],
            shift_bps=10_000.0,
            deadband_bps=15.0,
            origin_abshodeh_toman=ORIGIN_TOMAN,
            cap_bps=120.0,
        )
        self.assertLessEqual(capped["p90_bps"], 120.0)
        self.assertGreaterEqual(capped["p10_bps"], -120.0)


class SafetyAndLedgerWiringTests(unittest.TestCase):
    """Shield/bazaar propagation, Gate 4A ledger rows and settlements."""

    def setUp(self) -> None:
        self.tick = _utc(2026, 12, 15, 10, 0)

    def test_shield_abstain_propagates_to_the_brain(self) -> None:
        shielded = _bubble_synthesis(
            shield_mode="ACTIVE_ABSTAIN_SHIELD",
            fusion_mode="SHIELD_ABSTAIN",
            abstain_reason="PRE_EVENT_VOLATILITY_SHIELD",
        )
        synthesis = _synthesize(self.tick, bubble=shielded)
        for horizon, verdict in synthesis.horizons.items():
            self.assertEqual(verdict.fusion_mode, "SHIELD_ABSTAIN", horizon)
            self.assertEqual(verdict.brain_decision_regime, "BRAIN_ABSTAIN", horizon)
            self.assertTrue(verdict.shield_active, horizon)
            self.assertEqual(
                verdict.quant_branch.abstain_reason,
                "PRE_EVENT_VOLATILITY_SHIELD",
                horizon,
            )
            self.assertEqual(verdict.quant_branch.decision_state, "ABSTAIN")
            # The coherent band is still published (no silent zero-variance).
            self.assertGreater(
                verdict.quant_branch.p90_bps - verdict.quant_branch.p10_bps, 0.0
            )

    def test_bazaar_closure_alert_propagates_as_stale_or_closed(self) -> None:
        bubble = _bubble_synthesis(bazaar_closure_alert=True)
        synthesis = _synthesize(self.tick, bubble=bubble)
        for verdict in synthesis.horizons.values():
            self.assertTrue(verdict.bazaar_closure_alert)
            self.assertEqual(verdict.fusion_mode, "BAZAAR_CLOSURE_ABSTAIN")
            self.assertEqual(verdict.brain_decision_regime, "BRAIN_STALE_OR_CLOSED")
            self.assertEqual(
                verdict.quant_branch.abstain_reason, "BAZAAR_CLOSURE_ALERT"
            )
        xau, _, _ = _default_desks()
        herat = _desk_synthesis(
            state_attr="herat_market_state",
            branch_id="herat_desk_fused",
            p50=12.0,
            bazaar_closure_alert=True,
        )
        herat_alert = _synthesize(self.tick, xau=xau, herat=herat)
        self.assertEqual(
            herat_alert.horizons["60m"].fusion_mode, "BAZAAR_CLOSURE_ABSTAIN"
        )

    def test_shield_on_xau_only_applies_while_that_venue_is_open(self) -> None:
        xau = _desk_synthesis(
            state_attr="xau_market_state",
            branch_id="xau_desk_fused",
            p50=10.0,
            shield_mode="ACTIVE_ABSTAIN_SHIELD",
            fusion_mode="SHIELD_ABSTAIN",
        )
        saturday = _synthesize(_utc(2026, 12, 19, 10, 0), xau=xau)
        for verdict in saturday.horizons.values():
            self.assertFalse(verdict.shield_active)
            self.assertNotEqual(verdict.fusion_mode, "SHIELD_ABSTAIN")
        weekday = _synthesize(self.tick, xau=xau)
        for verdict in weekday.horizons.values():
            self.assertTrue(verdict.shield_active)
            self.assertEqual(verdict.fusion_mode, "SHIELD_ABSTAIN")

    def test_gate_4a_matched_comparisons_are_registered(self) -> None:
        for pair in (
            ("quant_core_4a", "v2_main_scenario"),
            ("quant_core_4a", "unchanged_zero_dist"),
            ("quant_core_4a", "v2_anchor"),
            ("quant_core_4a", "p2_shadow"),
        ):
            self.assertIn(pair, el.DEFAULT_MATCHED_COMPARISONS)


    def test_quant_core_4a_logs_and_settles_on_the_shared_clock(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ohlcv = root / "ohlcv.sqlite3"
            db_path = root / "v3_eval_ledger.sqlite3"
            latest_json = root / "master_brain_4a_latest.json"
            _create_ohlcv(ohlcv, _target_rows(self.tick))
            xau, herat, bubble = _default_desks()
            clocks = el.resolve_canonical_clocks(self.tick, ohlcv)
            layer1 = {
                "tick_epoch": self.tick,
                "market_snapshot": {
                    "origin_abshodeh_toman": ORIGIN_TOMAN,
                    "origin_herat_toman": HERAT_TOMAN,
                    "origin_xauusd": XAU_USD,
                },
            }
            synthesis, branches = mb.run_master_brain_4a_cycle(
                xau_synthesis=xau,
                herat_synthesis=herat,
                bubble_synthesis=bubble,
                tick_epoch=self.tick,
                clocks=clocks,
                layer1_snapshot=layer1,
                ohlcv_db_path=ohlcv,
                eval_ledger_db_path=db_path,
                latest_json_path=latest_json,
            )
            self.assertEqual(synthesis.tick_epoch, self.tick)
            self.assertEqual(len(branches), 3)
            self.assertTrue(latest_json.exists())
            payload = json.loads(latest_json.read_text(encoding="utf-8"))
            self.assertEqual(
                payload["schema_version"], mb.MASTER_BRAIN_4A_SCHEMA_VERSION
            )
            self.assertEqual(sorted(payload["horizons"]), ["240m", "30m", "60m"])
            self.assertEqual(payload["branch_ids"], ["quant_core_4a"])
            self.assertFalse(payload["llm_authority_enabled"])
            self.assertTrue(payload["mu_micro_removed"])
            for horizon, block in payload["horizons"].items():
                self.assertNotIn("paths_bps", block)
                self.assertEqual(len(block["abshodeh_paths_sample"]), 5)
                self.assertEqual(
                    int(block["origin_bar_epoch"]),
                    int(clocks[horizon].origin_bar_epoch),
                )
                self.assertEqual(int(block["mc_paths"]), 500)
            el.run_eval_ledger_cycle(
                layer1,
                [],
                db_path=db_path,
                latest_json_path=root / "v3_eval_latest.json",
                ohlcv_db_path=ohlcv,
                extra_branches=branches,
                clocks=clocks,
                now_epoch=self.tick,
            )
            conn = sqlite3.connect(str(db_path))
            try:
                predicted = conn.execute(
                    "SELECT horizon, p50_bps, available "
                    "FROM eval_branch_predictions "
                    "WHERE branch_id = 'quant_core_4a' ORDER BY horizon"
                ).fetchall()
                self.assertEqual(len(predicted), 3)
                self.assertEqual(
                    [row[0] for row in predicted], ["240m", "30m", "60m"]
                )
                self.assertTrue(all(int(row[2]) == 1 for row in predicted))
                tick_rows = conn.execute(
                    "SELECT COUNT(*) FROM eval_ticks WHERE tick_epoch = ?",
                    (self.tick,),
                ).fetchone()
                self.assertEqual(int(tick_rows[0]), 3)
                settled = el.EvalLedgerStore(db_path).settle_matured_outcomes(
                    ohlcv, now_epoch=self.tick + 14_400 + 900
                )
                self.assertGreaterEqual(settled["outcomes_updated"], 1)
                scores = conn.execute(
                    "SELECT COUNT(*) FROM eval_branch_scores "
                    "WHERE branch_id = 'quant_core_4a'"
                ).fetchone()
                outcomes = conn.execute(
                    "SELECT abshodeh_status FROM eval_outcomes "
                    "WHERE tick_epoch = ? AND horizon = '240m'",
                    (self.tick,),
                ).fetchone()
            finally:
                conn.close()
            self.assertGreaterEqual(int(scores[0]), 1)
            self.assertEqual(str(outcomes[0]), "SETTLED")
            # The brain only writes its own JSON; the ledger owns the rest.
            created = {path.name for path in root.iterdir()}
            self.assertTrue(
                {
                    "master_brain_4a_latest.json",
                    "ohlcv.sqlite3",
                    "v3_eval_latest.json",
                }.issubset(created),
                created,
            )


class Workstream2SafetyTests(unittest.TestCase):
    """V3.1 audit Workstream 2: origin/desk safety gates + factor attribution."""

    def setUp(self) -> None:
        self.tick = _utc(2026, 12, 15, 10, 0)  # Tuesday 13:30 Tehran

    def test_missing_origin_price_emits_unavailable_never_a_zero_band(self) -> None:
        synthesis = _synthesize(self.tick, layer1={})
        self.assertEqual(synthesis.origin_abshodeh_toman, 0.0)
        for horizon, verdict in synthesis.horizons.items():
            self.assertEqual(verdict.status, "UNAVAILABLE", horizon)
            self.assertEqual(verdict.fusion_mode, "UNAVAILABLE", horizon)
            self.assertFalse(verdict.quant_branch.available, horizon)
            self.assertEqual(verdict.quant_branch.decision_state, "ABSTAIN", horizon)
            self.assertEqual(
                verdict.quant_branch.abstain_reason,
                "ORIGIN_PRICE_UNAVAILABLE",
                horizon,
            )
            self.assertIsNone(verdict.target_p50_toman, horizon)
            payload = verdict.to_dict()
            self.assertIsNone(payload["target_p50_toman"])
            self.assertIsNone(payload["target_p10_toman"])
            self.assertIsNone(payload["target_p90_toman"])

    def test_origin_prefers_a_fresh_closed_bar_over_the_snapshot(self) -> None:
        origin_epoch = self.tick - 300
        with tempfile.TemporaryDirectory() as tmp:
            ohlcv = Path(tmp) / "ohlcv.sqlite3"
            _create_ohlcv(
                ohlcv,
                [(el.ABSHODEH_SERIES, origin_epoch, ORIGIN_TOMAN * 1.01, 10, 10)],
            )
            fresh = mb._resolve_origin_abshodeh_toman(
                {"market_snapshot": {"origin_abshodeh_toman": 1.0}},
                ohlcv,
                origin_epoch,
            )
            # A bar older than 1800s while Tehran is open is NOT fresh.
            stale = mb._resolve_origin_abshodeh_toman(
                {"market_snapshot": {"origin_abshodeh_toman": ORIGIN_TOMAN}},
                ohlcv,
                origin_epoch + 3600,
            )
        self.assertAlmostEqual(fresh, ORIGIN_TOMAN * 1.01, places=6)
        self.assertEqual(stale, ORIGIN_TOMAN)

    def test_missing_open_herat_degrades_with_an_honest_uncertainty_band(self) -> None:
        xau, _herat, bubble = _default_desks()
        synthesis = mb.synthesize_master_brain_4a(
            xau_synthesis=xau,
            herat_synthesis=None,
            bubble_synthesis=bubble,
            tick_epoch=self.tick,
            layer1_snapshot={"market_snapshot": {"origin_abshodeh_toman": ORIGIN_TOMAN}},
            ohlcv_db_path=None,
            eval_ledger_db_path=None,
        )
        for horizon, verdict in synthesis.horizons.items():
            self.assertEqual(verdict.herat_market_state, "OPEN", horizon)
            self.assertEqual(verdict.status, "DEGRADED", horizon)
            self.assertEqual(
                verdict.fusion_mode, "DEGRADED_OPEN_DESK_ABSTAIN", horizon
            )
            self.assertEqual(verdict.quant_branch.decision_state, "ABSTAIN", horizon)
            self.assertEqual(verdict.brain_decision_regime, "BRAIN_ABSTAIN", horizon)
            self.assertEqual(verdict.meta["missing_open_desks"], ["HERAT"], horizon)
            self.assertEqual(
                verdict.quant_branch.abstain_reason,
                "OPEN_DESK_UNAVAILABLE:HERAT",
                horizon,
            )
            branch = verdict.quant_branch
            self.assertGreater(branch.p90_bps - branch.p10_bps, 0.0, horizon)
            self.assertGreater(verdict.meta["factor_sigmas_bps"]["herat"], 0.0, horizon)
            self.assertEqual(verdict.factor_means_bps["herat_bps"], 0.0, horizon)
            self.assertEqual(len(verdict.herat_paths_bps), verdict.mc_paths)

    def test_factor_shift_herat_is_partially_absorbed_by_delta_bubble(self) -> None:
        verdict = _synthesize(self.tick).horizons["60m"]
        distribution = mb.recompute_distribution_from_factor_shifts(
            verdict,
            dherat_bps=20.0,
            deadband_bps=15.0,
            origin_abshodeh_toman=verdict.origin_abshodeh_toman,
        )
        effective = float(distribution["effective_shift_bps"])
        self.assertGreater(effective, 0.0)
        self.assertLess(effective, 20.0)
        means = distribution["factor_means_bps"]
        self.assertEqual(means["dherat_bps"], 20.0)
        self.assertLess(means["delta_bubble_bps"], 0.0)
        self.assertAlmostEqual(
            means["abshodeh_bps"],
            means["xau_bps"] + means["herat_bps"] + means["delta_bubble_bps"],
            places=2,
        )

        # A closed Herat venue zeroes its shift (venue clocks stay authoritative).
        closed_herat = SimpleNamespace(
            paths_bps=verdict.paths_bps,
            xau_paths_bps=verdict.xau_paths_bps,
            herat_paths_bps=verdict.herat_paths_bps,
            eps_b_draws_bps=verdict.eps_b_draws_bps,
            bubble_verdict_ref=verdict.bubble_verdict_ref,
            xau_market_state="OPEN",
            herat_market_state="CLOSED_FULL_HORIZON",
            tehran_market_state="OPEN",
        )
        zeroed = mb.recompute_distribution_from_factor_shifts(
            closed_herat,
            dherat_bps=20.0,
            deadband_bps=15.0,
            origin_abshodeh_toman=verdict.origin_abshodeh_toman,
        )
        self.assertAlmostEqual(float(zeroed["effective_shift_bps"]), 0.0, places=0)
        self.assertLess(abs(float(zeroed["effective_shift_bps"])), 0.5)
        self.assertEqual(zeroed["factor_means_bps"]["dherat_bps"], 0.0)
        unshifted = mb.recompute_distribution_from_factor_shifts(
            closed_herat,
            deadband_bps=15.0,
            origin_abshodeh_toman=verdict.origin_abshodeh_toman,
        )
        self.assertEqual(zeroed["p50_bps"], unshifted["p50_bps"])

        # Dict-only verdicts (no in-memory factor paths) degrade to the flat
        # shift primitive exactly.
        dict_verdict = {
            "paths_bps": tuple(verdict.paths_bps),
            "xau_market_state": "OPEN",
            "herat_market_state": "OPEN",
            "tehran_market_state": "OPEN",
        }
        fallback = mb.recompute_distribution_from_factor_shifts(
            dict_verdict,
            dherat_bps=20.0,
            deadband_bps=15.0,
            origin_abshodeh_toman=verdict.origin_abshodeh_toman,
        )
        self.assertAlmostEqual(float(fallback["effective_shift_bps"]), 20.0, places=6)
        self.assertNotIn("xau_bps", fallback["factor_means_bps"])


@unittest.skipUnless(HAVE_NUMPY, "orchestrator script imports numpy pods")
class OrchestratorBrainWiringTests(unittest.TestCase):
    """``--skip-master-brain-4a`` parsing, publication and fail-open wiring."""

    def _module(self):
        spec = importlib.util.spec_from_file_location(
            "run_pod_orchestrator_master_brain_under_test", SCRIPT_PATH
        )
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module

    def _args(self, module, root: Path, output_dir: Path, tick: int, extra: list[str]):
        return module._parse_args(
            [
                "--tick",
                "--skip-shadow-bubble",
                "--skip-p2-shadow",
                "--tick-epoch",
                str(tick),
                "--output-dir",
                str(output_dir),
                "--shadow-ledger",
                str(root / "missing_shadow.sqlite3"),
                "--offers-parquet",
                str(root / "missing.parquet"),
                "--ta-snapshot",
                str(root / "missing_snapshot.json"),
                "--ta-ledger",
                str(root / "missing_ta.sqlite3"),
                "--ohlcv-db",
                str(root / "missing_ohlcv.sqlite3"),
                "--news-db",
                str(root / "missing_news.sqlite3"),
                *extra,
            ]
        )

    def test_skip_flag_parsing_and_default(self) -> None:
        module = self._module()
        self.assertTrue(
            module._parse_args(["--tick", "--skip-master-brain-4a"])
            .skip_master_brain_4a
        )
        self.assertFalse(module._parse_args(["--tick"]).skip_master_brain_4a)
        self.assertEqual(
            str(module.DEFAULT_MASTER_BRAIN_4A_LATEST_JSON.name),
            "master_brain_4a_latest.json",
        )

    def test_brain_runs_after_bubble_and_publishes_summary(self) -> None:
        module = self._module()
        tick = _utc(2026, 12, 15, 10, 0)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            output_dir = root / "pod_out"
            output_dir.mkdir()
            args = self._args(module, root, output_dir, tick, [])
            summary = module._run_tick(args, output_dir)
            block = summary["master_brain_4a"]
            self.assertEqual(block["status"], "OK", block)
            self.assertEqual(block["error"], "")
            self.assertTrue(block["non_binding"])
            self.assertEqual(sorted(block["horizons"]), ["240m", "30m", "60m"])
            self.assertEqual(block["branches"], 3)
            self.assertFalse(block["llm_authority_enabled"])
            self.assertIn("residual_sources", block)
            self.assertIn("decision_regimes", block)
            self.assertIn("fusion_modes", block)
            self.assertEqual(summary["desk_bubble"]["status"], "OK")
            self.assertEqual(summary["eval_ledger"]["status"], "OK")
            brain_json = output_dir / module.DEFAULT_MASTER_BRAIN_4A_LATEST_JSON.name
            self.assertTrue(brain_json.exists())
            self.assertIn(str(brain_json), summary["outputs"])
            payload = json.loads(brain_json.read_text(encoding="utf-8"))
            self.assertEqual(
                payload["schema_version"], mb.MASTER_BRAIN_4A_SCHEMA_VERSION
            )
            self.assertFalse(payload["llm_authority_enabled"])

    def test_brain_skipped_when_flag_set(self) -> None:
        module = self._module()
        tick = _utc(2026, 12, 15, 10, 0)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            output_dir = root / "pod_out"
            output_dir.mkdir()
            args = self._args(
                module, root, output_dir, tick, ["--skip-master-brain-4a"]
            )
            summary = module._run_tick(args, output_dir)
            self.assertEqual(summary["master_brain_4a"]["status"], "SKIPPED")
            self.assertFalse(
                (
                    output_dir / module.DEFAULT_MASTER_BRAIN_4A_LATEST_JSON.name
                ).exists()
            )

    def test_brain_fail_open_when_cycle_raises(self) -> None:
        from unittest import mock

        module = self._module()
        tick = _utc(2026, 12, 15, 10, 0)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            output_dir = root / "pod_out"
            output_dir.mkdir()
            args = self._args(module, root, output_dir, tick, [])
            with mock.patch.object(
                module,
                "run_master_brain_4a_cycle",
                side_effect=RuntimeError("master brain boom"),
            ):
                summary = module._run_tick(args, output_dir)
            self.assertEqual(summary["master_brain_4a"]["status"], "ERROR")
            self.assertIn(
                "master brain boom", summary["master_brain_4a"]["error"]
            )
            self.assertTrue((output_dir / "scenarios_latest.json").exists())
            self.assertEqual(summary["eval_ledger"]["status"], "OK")


class AuditRegressionTests(unittest.TestCase):
    """Regressions locked in during the Phase 4A line-by-line audit."""

    def setUp(self) -> None:
        self.tick = _utc(2026, 12, 15, 10, 0)  # Tuesday 13:30 Tehran

    def test_xau_shield_reason_not_overwritten_by_unshielded_bubble_abstain(
        self,
    ) -> None:
        xau_horizons = {}
        for horizon in HORIZONS:
            xau_horizons[horizon] = SimpleNamespace(
                xau_market_state="OPEN",
                fused_branch=_fused_branch(
                    10.0,
                    branch_id="xau_desk_fused",
                    abstain_reason="POST_EVENT_ACTUAL_PENDING_DELAYED",
                ),
                shield_mode="ACTIVE_ABSTAIN_SHIELD",
                fusion_mode="SHIELD_ABSTAIN",
                shared_drivers=[],
                bazaar_closure_alert=False,
            )
        xau = SimpleNamespace(horizons=xau_horizons)
        bubble = _bubble_synthesis(
            shield_mode="CLEAR",
            fusion_mode="BUBBLE_NATIVE_FUSED",
            abstain_reason="NO_DIRECTIONAL_EDGE",
        )
        synthesis = _synthesize(self.tick, xau=xau, bubble=bubble)
        verdict = synthesis.horizons["60m"]
        self.assertTrue(verdict.shield_active)
        self.assertEqual(verdict.fusion_mode, "SHIELD_ABSTAIN")
        self.assertEqual(
            verdict.quant_branch.abstain_reason,
            "POST_EVENT_ACTUAL_PENDING_DELAYED",
        )

    def test_true_desk_errors_preserve_live_regime_and_shield_scaling(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ledger = Path(tmp) / "v3_eval_ledger.sqlite3"
            _write_true_error_ledger(
                ledger, origin=self.tick, horizon="60m", n_past=40, n_future=0
            )
            calm = _synthesize(
                self.tick,
                ledger=ledger,
                bubble=_bubble_synthesis(cond_sigma_bps=12.0),
            ).horizons["60m"]
            wide = _synthesize(
                self.tick,
                ledger=ledger,
                bubble=_bubble_synthesis(cond_sigma_bps=48.0),
            ).horizons["60m"]
        self.assertEqual(calm.residual_source, "TRUE_DESK_FORECAST_ERROR")
        self.assertEqual(wide.residual_source, "TRUE_DESK_FORECAST_ERROR")
        calm_width = calm.quant_branch.p90_bps - calm.quant_branch.p10_bps
        wide_width = wide.quant_branch.p90_bps - wide.quant_branch.p10_bps
        self.assertGreater(wide_width, calm_width * 2.0)
        self.assertIn("empirical_residual_sigmas_bps", wide.meta)
        self.assertGreater(wide.meta["empirical_residual_sigmas_bps"]["xau"], 1.0)

    def test_true_error_loader_rejects_unavailable_or_missing_open_xau_rows(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ledger = Path(tmp) / "v3_eval_ledger.sqlite3"
            _write_true_error_ledger(
                ledger, origin=self.tick, horizon="60m", n_past=40, n_future=0
            )
            conn = sqlite3.connect(str(ledger))
            try:
                # Row 1: open weekday (xau_status='SETTLED') but xau_desk_fused deleted
                tick1 = self.tick - 3_600
                conn.execute(
                    "DELETE FROM eval_branch_predictions "
                    "WHERE tick_epoch = ? AND horizon = '60m' "
                    "AND branch_id = 'xau_desk_fused'",
                    (tick1,),
                )
                # Row 2: herat_desk_fused marked available=0 (degraded stub)
                tick2 = self.tick - 2 * 3_600
                conn.execute(
                    "UPDATE eval_branch_predictions SET available = 0 "
                    "WHERE tick_epoch = ? AND horizon = '60m' "
                    "AND branch_id = 'herat_desk_fused'",
                    (tick2,),
                )
                # Row 3: xau_status = 'NO_DATA'
                tick3 = self.tick - 3 * 3_600
                conn.execute(
                    "UPDATE eval_outcomes SET xau_status = 'NO_DATA' "
                    "WHERE tick_epoch = ? AND horizon = '60m'",
                    (tick3,),
                )
                conn.commit()
            finally:
                conn.close()
            triples = mb.load_true_desk_error_triples(
                ledger, origin_bar_epoch=self.tick, horizon="60m"
            )
        self.assertEqual(len(triples), 37)

    def test_cold_start_loader_rejects_herat_overnight_jump_and_carries_xau(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ohlcv = Path(tmp) / "ohlcv.sqlite3"
            # Yesterday 21:00 Tehran Herat close, then Tehran prints 09:05 & 09:35
            # while Herat reopens at 09:35 with a +180 bps overnight jump.
            prev_eve = _tehran(2026, 12, 14, 21, 0)
            t0 = _tehran(2026, 12, 15, 9, 5)
            t1 = _tehran(2026, 12, 15, 9, 35)
            # Friday XAU bar 2 days before a 1-day lookback window start on Sunday
            fri_xau = _tehran(2026, 12, 11, 20, 0)
            sun_t0 = _tehran(2026, 12, 13, 12, 0)
            sun_t1 = _tehran(2026, 12, 13, 12, 30)
            _create_ohlcv(
                ohlcv,
                [
                    (el.XAU_SERIES, fri_xau, XAU_USD, 10, 10),
                    (el.XAU_SERIES, t0, XAU_USD, 10, 10),
                    (el.XAU_SERIES, t1, XAU_USD, 10, 10),
                    (el.HERAT_SERIES, prev_eve, HERAT_TOMAN, 10, 10),
                    (
                        el.HERAT_SERIES,
                        t1,
                        HERAT_TOMAN * math.exp(180.0 / 10_000.0),
                        10,
                        10,
                    ),
                    (el.ABSHODEH_SERIES, t0, ORIGIN_TOMAN, 10, 10),
                    (el.ABSHODEH_SERIES, t1, ORIGIN_TOMAN, 10, 10),
                    (el.HERAT_SERIES, sun_t0, HERAT_TOMAN, 10, 10),
                    (el.HERAT_SERIES, sun_t1, HERAT_TOMAN * 1.002, 10, 10),
                    (el.ABSHODEH_SERIES, sun_t0, ORIGIN_TOMAN, 10, 10),
                    (el.ABSHODEH_SERIES, sun_t1, ORIGIN_TOMAN * 1.001, 10, 10),
                ],
            )
            # The 09:05->09:35 Herat overnight jump must be rejected:
            overnight_jump = mb.load_cold_start_return_triples(
                ohlcv, origin_bar_epoch=t1, horizon="30m", lookback_days=1
            )
            self.assertEqual(overnight_jump, [])
            # Sunday 1-day lookback must still carry Friday's XAU close:
            weekend_carry = mb.load_cold_start_return_triples(
                ohlcv, origin_bar_epoch=sun_t1, horizon="30m", lookback_days=1
            )
            self.assertEqual(len(weekend_carry), 1)

    def test_degraded_status_when_open_desk_or_bubble_unavailable(self) -> None:
        bad_xau = SimpleNamespace(
            horizons={
                h: SimpleNamespace(
                    xau_market_state="OPEN",
                    fused_branch=_fused_branch(
                        -999.0, branch_id="xau_desk_fused", available=False
                    ),
                    shield_mode="CLEAR",
                    fusion_mode="UNAVAILABLE",
                    shared_drivers=[],
                    bazaar_closure_alert=False,
                )
                for h in HORIZONS
            }
        )
        verdict = _synthesize(
            self.tick,
            xau=bad_xau,
            bubble=_bubble_synthesis(flat_bps=12.0, uncond_bps=12.0),
        ).horizons["60m"]
        self.assertEqual(verdict.status, "DEGRADED")
        self.assertFalse(verdict.meta["xau_component_usable"])
        self.assertEqual(verdict.factor_means_bps["xau_bps"], 0.0)
        # Herat (+12) and Bubble (+12) are aligned; unavailable XAU (-999) ignored.
        self.assertEqual(verdict.desk_conflict_score, 0.0)

        no_offer = _synthesize(
            self.tick, bubble=_bubble_synthesis(offer_available=False)
        ).horizons["60m"]
        self.assertEqual(no_offer.status, "DEGRADED")
        self.assertFalse(no_offer.meta["bubble_component_usable"])

    def test_jensen_correction_eliminates_asymmetric_beta_phantom_drift(self) -> None:
        xau, herat, _ = _default_desks(xau_p50=0.0, herat_p50=0.0)
        asym_bubble = _bubble_synthesis(
            beta_up=-0.75, beta_down=-0.10, flat_bps=0.0, uncond_bps=0.0
        )
        synthesis = _synthesize(
            self.tick,
            xau=xau,
            herat=herat,
            bubble=asym_bubble,
            priors={
                "mc_paths": 2000,
                "abstain_mean_shrinkage": {"30m": 1.0, "60m": 1.0, "240m": 1.0},
            },
        )
        for horizon, verdict in synthesis.horizons.items():
            self.assertLess(
                abs(verdict.factor_means_bps["delta_bubble_bps"]), 1.5, horizon
            )
            self.assertEqual(
                verdict.factor_means_bps["max_path_identity_err_bps"], 0.0, horizon
            )
            self.assertLess(
                verdict.meta["jensen_delta_bubble_correction_bps"], -3.0, horizon
            )

    def test_abstain_mean_shrinkage_damps_p50_while_preserving_identity_and_probs(
        self,
    ) -> None:
        # Small factor tilts (below 1.5 * deadband) -> NO_DIRECTIONAL_EDGE -> ABSTAIN
        xau, herat, _ = _default_desks(xau_p50=2.0, herat_p50=2.0)
        bubble = _bubble_synthesis(beta_up=-0.42, beta_down=-0.42, flat_bps=2.0)
        undamped = _synthesize(
            self.tick,
            xau=xau,
            herat=herat,
            bubble=bubble,
            priors={"abstain_mean_shrinkage": {"30m": 1.0, "60m": 1.0, "240m": 1.0}},
        )
        damped = _synthesize(
            self.tick,
            xau=xau,
            herat=herat,
            bubble=bubble,
        )
        for horizon in HORIZONS:
            u_v = undamped.horizons[horizon]
            d_v = damped.horizons[horizon]
            self.assertIn(d_v.quant_branch.decision_state, ("ABSTAIN", "CALL_RANGE"))
            self.assertTrue(d_v.meta["abstain_mean_damped"], horizon)
            self.assertLess(
                abs(d_v.quant_branch.p50_bps), abs(u_v.quant_branch.p50_bps), horizon
            )
            self.assertEqual(
                d_v.factor_means_bps["max_path_identity_err_bps"], 0.0, horizon
            )
            self.assertAlmostEqual(
                sum(d_v.paths_bps) / len(d_v.paths_bps),
                d_v.factor_means_bps["abshodeh_bps"],
                places=2,
            )
            self.assertAlmostEqual(
                d_v.quant_branch.prob_up
                + d_v.quant_branch.prob_range
                + d_v.quant_branch.prob_down,
                1.0,
                places=9,
            )



