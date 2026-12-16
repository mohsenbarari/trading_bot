"""Tests for the V3 Phase 4B incremental 3-agent committee (brain_committee)."""

from __future__ import annotations

import ast
from datetime import datetime, timedelta, timezone
import importlib.util
import json
import math
from pathlib import Path
import sqlite3
import subprocess
import tempfile
import unittest
from types import SimpleNamespace

from core.market_intelligence.pod_orchestrator import brain_committee as bc
from core.market_intelligence.pod_orchestrator import eval_ledger as el
from core.market_intelligence.pod_orchestrator import master_brain as mb

REPO_ROOT = Path(__file__).resolve().parents[1]
MODULE_PATH = (
    REPO_ROOT
    / "core"
    / "market_intelligence"
    / "pod_orchestrator"
    / "brain_committee.py"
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
    shared_drivers: list[str] | None = None,
) -> SimpleNamespace:
    horizons = {
        horizon: SimpleNamespace(
            **{
                state_attr: "OPEN",
                "fused_branch": _fused_branch(p50, branch_id=branch_id),
                "shield_mode": "CLEAR",
                "fusion_mode": "QUANT_CORE_FUSED",
                "shared_drivers": list(shared_drivers or []),
                "bazaar_closure_alert": False,
                "tehran_market_state": "OPEN",
            }
        )
        for horizon in HORIZONS
    }
    return SimpleNamespace(horizons=horizons, active_event_cluster_key=None)


def _bubble_synthesis(
    *,
    beta_up: float = -0.42,
    beta_down: float = -0.42,
    flat_bps: float = 0.0,
    cond_sigma_bps: float = 18.0,
    shield_mode: str = "CLEAR",
    bazaar_closure_alert: bool = False,
    abstain_reason: str = "",
) -> SimpleNamespace:
    horizons = {}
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
            available=True,
            decision_state="CALL_RANGE",
            abstain_reason=str(abstain_reason),
            p10_bps=-20.0,
            p50_bps=float(flat_bps),
            p90_bps=20.0,
            prob_up=0.2,
            prob_range=0.6,
            prob_down=0.2,
            confidence=0.5,
            meta={
                "uncond_p50_bps": float(flat_bps),
                "fusion_mode": "QUANT_CORE_JOINT_MC",
            },
        )
        horizons[horizon] = SimpleNamespace(
            tehran_market_state="OPEN",
            offer_session_branch=offer,
            conditional_response_curve=curve,
            shield_mode=str(shield_mode),
            fusion_mode="QUANT_CORE_JOINT_MC",
            bazaar_closure_alert=bool(bazaar_closure_alert),
            shared_drivers=[],
            meta={},
        )
    return SimpleNamespace(horizons=horizons, active_event_cluster_key=None)


def _desks():
    xau = _desk_synthesis(
        state_attr="xau_market_state", branch_id="xau_desk_fused", p50=18.0
    )
    herat = _desk_synthesis(
        state_attr="herat_market_state",
        branch_id="herat_desk_fused",
        p50=12.0,
        shared_drivers=["ME_KINETIC_SHARED"],
    )
    return xau, herat, _bubble_synthesis()


def _brain(
    tick: int,
    *,
    bubble: SimpleNamespace | None = None,
    priors: dict | None = None,
    clocks=None,
):
    xau, herat, default_bubble = _desks()
    brain = mb.synthesize_master_brain_4a(
        xau_synthesis=xau,
        herat_synthesis=herat,
        bubble_synthesis=bubble or default_bubble,
        tick_epoch=tick,
        clocks=clocks,
        layer1_snapshot={"market_snapshot": {"origin_abshodeh_toman": ORIGIN_TOMAN}},
        ohlcv_db_path=None,
        eval_ledger_db_path=None,
        priors=priors or {"mc_paths": 128},
    )
    return xau, herat, brain


def _sig(pod: str, evidence: dict | None = None, status: str = "OK") -> SimpleNamespace:
    return SimpleNamespace(
        pod_name=pod,
        horizon="60m",
        status=status,
        evidence=dict(evidence or {}),
    )


def _l3_catalyst_signal() -> SimpleNamespace:
    return _sig(
        "global_macro_news_pod",
        {
            "dominant_ladder": "L3_POLICY_ACTION",
            "high_impact_count": 1,
            "top_catalysts": [
                {
                    "title": "FOMC surprise rate cut announced",
                    "action_ladder": "L3_POLICY_ACTION",
                    "event_status": "CONFIRMED",
                    "age_min": 25.0,
                }
            ],
        },
    )



class _Caller:
    """Deterministic offline stand-in for both OpenRouter and Gemini."""

    def __init__(
        self,
        *,
        luna: dict | None = None,
        blind: dict | None = None,
        critic: dict | None = None,
        gemini: dict | None = None,
        gemini_error: str | None = None,
    ) -> None:
        self.luna = dict(luna or {})
        self.blind = dict(blind or {})
        self.critic = dict(critic or {})
        self.gemini = dict(gemini or {})
        self.gemini_error = gemini_error
        self.calls: list[str] = []
        self.prompts: list[tuple[str, str, str]] = []

    def openrouter(self, **kwargs):
        system = str(kwargs.get("system_prompt") or "")
        user = str(kwargs.get("user_content") or "")
        if "trap critic" in system:
            role = "haiku_critic"
            payload = self.critic
        elif "TRUE BLIND MODE" in system:
            role = "haiku_blind"
            payload = self.blind
        else:
            role = "luna"
            payload = self.luna
        self.calls.append(role)
        self.prompts.append((role, system, user))
        return dict(payload), {"prompt_tokens": 100, "candidates_tokens": 40}, None

    def gemini_caller(self, **kwargs):
        self.calls.append("gemini_arbiter")
        self.prompts.append(
            (
                "gemini_arbiter",
                str(kwargs.get("system_prompt")),
                str(kwargs.get("user_content")),
            )
        )
        if self.gemini_error is not None:
            return None, {}, self.gemini_error
        return (
            dict(self.gemini),
            {"prompt_tokens": 200, "candidates_tokens": 60, "thoughts_tokens": 10},
            None,
        )


def _shift_payload(value: float, **extra) -> dict:
    payload = {
        "shift_bps_30m": value,
        "shift_bps_60m": value,
        "shift_bps_240m": value,
    }
    payload.update(extra)
    return payload


def _synthesize(
    brain,
    *,
    xau=None,
    herat=None,
    bubble=None,
    tick: int,
    caller: _Caller,
    tmp: Path | None = None,
    signals=None,
    macro=None,
    force_escalation: bool = False,
    allow_gemini: bool = True,
    gemini_fallback_reason: str = "",
    committee_mode: str = "ACTIVE_COMMITTEE",
    priors: dict | None = None,
    news_db_path=None,
) -> bc.BrainCommittee4BSynthesis:
    return bc.synthesize_brain_committee_4b(
        brain_4a_synthesis=brain,
        xau_synthesis=xau,
        herat_synthesis=herat,
        bubble_synthesis=bubble,
        layer1_snapshot={
            "market_snapshot": {
                "origin_abshodeh_toman": ORIGIN_TOMAN,
                "origin_herat_toman": HERAT_TOMAN,
                "origin_xauusd": XAU_USD,
            }
        },
        signals=signals or [],
        macro_calendar_ctx=macro or {},
        tick_epoch=tick,
        eval_ledger_db_path=(tmp / "missing_ledger.sqlite3") if tmp else None,
        news_db_path=(
            news_db_path
            if news_db_path is not None
            else ((tmp / "news.sqlite3") if tmp else None)
        ),
        committee_mode=committee_mode,
        allow_gemini=allow_gemini,
        gemini_fallback_reason=gemini_fallback_reason,
        force_escalation=force_escalation,
        openrouter_caller=caller.openrouter,
        gemini_caller=caller.gemini_caller,
        priors=priors,
    )



def _create_ohlcv(
    path: Path, bars: list[tuple[str, int, float, float, float]]
) -> None:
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


def _target_rows(tick: int) -> list[tuple[str, int, float, float, float]]:
    rows: list[tuple[str, int, float, float, float]] = []
    for close_epoch in (tick - 300, tick):
        rows.append((el.ABSHODEH_SERIES, close_epoch, ORIGIN_TOMAN, 10, 10))
        rows.append((el.HERAT_SERIES, close_epoch, HERAT_TOMAN, 10, 10))
        rows.append((el.XAU_SERIES, close_epoch, XAU_USD, 10, 10))
    for seconds in HORIZON_SECONDS.values():
        target = tick + seconds
        rows.append((el.ABSHODEH_SERIES, target, ORIGIN_TOMAN, 10, 10))
        rows.append((el.HERAT_SERIES, target, HERAT_TOMAN, 10, 10))
        rows.append((el.XAU_SERIES, target, XAU_USD, 10, 10))
    return rows


def _write_trust_ledger(
    path: Path,
    *,
    origin: int,
    luna_err: float = 40.0,
    haiku_err: float = 45.0,
    ref_err: float = 10.0,
    n_ticks: int = 30,
    future_rows: int = 0,
    include_haiku: bool = True,
    include_gemini: bool = False,
) -> None:
    """Matched settled rows: agents worse than ``quant_core_4a`` by design."""

    el.EvalLedgerStore(path).init_schema()
    conn = sqlite3.connect(str(path))
    try:
        for index in range(n_ticks):
            day = index % 6
            tick = origin - (day + 1) * 86_400 - (index // 6) * 3_600
            tehran_date = datetime.fromtimestamp(
                tick, tz=TEHRAN_TZ
            ).strftime("%Y-%m-%d")
            settled = tick + 3_600
            legs = [
                ("brain_plus_luna", luna_err, 60.0, 0.5),
                ("quant_core_4a", ref_err, 20.0, 0.1),
            ]
            if include_haiku:
                legs.append(("brain_plus_haiku", haiku_err, 65.0, 0.55))
            if include_gemini:
                legs.append(("brain_final_4b", 40.0, 60.0, 0.5))
                legs.append(("brain_no_gemini_escalated", ref_err, 20.0, 0.1))
            for branch_id, err, winkler, brier in legs:
                conn.execute(
                    "INSERT OR REPLACE INTO eval_branch_predictions ("
                    "tick_epoch, horizon, branch_id, desk_group, native_asset, "
                    "available, decision_state, p10_bps, p50_bps, p90_bps) "
                    "VALUES (?, '60m', ?, 'BRAIN', ?, 1, 'CALL_UP', -10, 0, 10)",
                    (tick, branch_id, el.ABSHODEH_SERIES),
                )
                conn.execute(
                    "INSERT OR REPLACE INTO eval_branch_scores ("
                    "tick_epoch, horizon, branch_id, desk_group, native_asset, "
                    "tehran_date, settled_epoch, native_err_bps, "
                    "native_winkler_80_bps, native_event_brier) "
                    "VALUES (?, '60m', ?, 'BRAIN', ?, ?, ?, ?, ?, ?)",
                    (
                        tick,
                        branch_id,
                        el.ABSHODEH_SERIES,
                        tehran_date,
                        settled,
                        err,
                        winkler,
                        brier,
                    ),
                )
        for index in range(future_rows):
            tick = origin - 200_000 - index * 60
            for branch_id, err in (
                ("brain_plus_luna", 999.0),
                ("quant_core_4a", 1.0),
            ):
                conn.execute(
                    "INSERT OR REPLACE INTO eval_branch_predictions ("
                    "tick_epoch, horizon, branch_id, desk_group, native_asset, "
                    "available, decision_state, p10_bps, p50_bps, p90_bps) "
                    "VALUES (?, '60m', ?, 'BRAIN', ?, 1, 'CALL_UP', -10, 0, 10)",
                    (tick, branch_id, el.ABSHODEH_SERIES),
                )
                conn.execute(
                    "INSERT OR REPLACE INTO eval_branch_scores ("
                    "tick_epoch, horizon, branch_id, desk_group, native_asset, "
                    "tehran_date, settled_epoch, native_err_bps, "
                    "native_winkler_80_bps, native_event_brier) "
                    "VALUES (?, '60m', ?, 'BRAIN', ?, '2099-01-01', ?, ?, 20.0, 0.1)",
                    (
                        tick,
                        branch_id,
                        el.ABSHODEH_SERIES,
                        origin + 10_000 + index,
                        err,
                    ),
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
    """Phase 4B must be pure stdlib and importable without numpy."""

    def test_module_imports_pure_stdlib(self) -> None:
        completed = subprocess.run(
            [
                "/usr/bin/python3",
                "-c",
                "import core.market_intelligence.pod_orchestrator.brain_committee;"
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
            "aiohttp",
            "socket",
        }
        for module in modules:
            root = module.lstrip(".").split(".")[0]
            self.assertNotIn(root, forbidden_roots, module)
            self.assertNotEqual(module.split(".")[-1], "bus", module)
        local_allowed = {
            "contracts",
            "eval_ledger",
            "master_brain",
            "llm_router",
            "news_intel",
        }
        for module in modules:
            if module.startswith("core.market_intelligence."):
                leaf = module.rsplit(".", 1)[-1]
                self.assertIn(leaf, local_allowed, module)


    def test_constants_are_exactly_the_approved_contract(self) -> None:
        self.assertEqual(
            bc.BRAIN_COMMITTEE_4B_SCHEMA_VERSION, "v3_brain_committee_4b_v1"
        )
        self.assertEqual(bc.DEFAULT_BRAIN_COMMITTEE_DB.name, "brain_committee.sqlite3")
        self.assertEqual(
            bc.DEFAULT_MASTER_BRAIN_4B_LATEST_JSON.name, "master_brain_4b_latest.json"
        )
        self.assertEqual(
            bc.COMMITTEE_BRANCH_IDS,
            (
                "brain_plus_luna",
                "brain_plus_haiku",
                "brain_no_gemini_escalated",
                "brain_final_4b",
            ),
        )
        self.assertEqual(
            bc.CANONICAL_TRAP_FLAGS,
            (
                "HERAT_BUBBLE_ABSORPTION",
                "PRICED_IN_HEADLINE",
                "FAKEOUT_NO_USDT",
                "OVERNIGHT_GAP_TRAP",
                "DESK_DIVERGENCE_TRAP",
                "THIN_BOOK_SPIKE",
                "AUCTION_COMPRESSION_TRAP",
            ),
        )
        self.assertEqual(
            bc.ESCALATION_TRIGGERS,
            (
                "L3_OR_L4_CATALYST",
                "HIGH_DESK_CONFLICT",
                "HIGH_TRAP_RISK",
                "AGENT_DISAGREEMENT",
                "HIGH_VOL_TEHRAN_ACTIVE",
                "LUNA_REQUESTED_ESCALATION",
            ),
        )
        self.assertEqual(
            bc.GEMINI_FALLBACK_REASONS,
            (
                "GEMINI_DAILY_BUDGET_REACHED",
                "GEMINI_DAILY_CAP_REACHED",
                "GEMINI_CALL_FAILED",
                "MISSING_GEMINI_API_KEY",
                "NOT_ESCALATED",
            ),
        )
        priors = bc.BRAIN_COMMITTEE_DEFAULT_PRIORS
        self.assertEqual(
            priors["horizon_cap_bps"], {"30m": 15.0, "60m": 25.0, "240m": 45.0}
        )
        self.assertEqual(priors["committee_interval_sec"], 1800)
        self.assertEqual(priors["luna_daily_cap"], 28)
        self.assertEqual(priors["haiku_pass1_daily_cap"], 28)
        self.assertEqual(priors["haiku_pass2_daily_cap"], 28)
        self.assertEqual(priors["gemini_arbiter_daily_cap"], 24)
        self.assertEqual(priors["gemini_daily_budget_usd"], 1.65)
        self.assertEqual(priors["gemini_max_output_tokens"], 1536)
        self.assertEqual(priors["gemini_thinking_level"], "low")
        self.assertEqual(priors["trust_window_ticks"], 60)
        self.assertEqual(priors["min_trust_samples"], 24)
        self.assertEqual(priors["min_trust_days"], 5)
        self.assertEqual(
            priors["cold_start_weights_no_gemini"], {"luna": 0.50, "haiku": 0.50}
        )
        self.assertEqual(
            priors["cold_start_weights_with_gemini"],
            {"luna": 0.35, "haiku": 0.35, "gemini": 0.30},
        )
        self.assertEqual(priors["trust_gain_slope"], 1.5)
        self.assertEqual(priors["haiku_abstain_trap_threshold"], 0.70)
        self.assertEqual(priors["abshodeh_cap_bps"]["240m"], 320.0)
        self.assertTrue(priors["experimental_prior"])
        self.assertEqual(bc.AGENT_MODEL_IDS["luna"], "openai/gpt-6-luna")
        self.assertEqual(
            bc.AGENT_MODEL_IDS["haiku_blind"], "anthropic/claude-haiku-5.5"
        )
        self.assertEqual(
            bc.AGENT_MODEL_IDS["haiku_critic"], "anthropic/claude-haiku-5.5"
        )
        self.assertEqual(
            bc.AGENT_MODEL_IDS["gemini_arbiter"], "models/gemini-4-hydrogen"
        )

    def test_eval_ledger_registers_all_gate_4b_comparisons(self) -> None:
        comparisons = set(el.DEFAULT_MATCHED_COMPARISONS)
        for pair in (
            ("brain_plus_luna", "quant_core_4a"),
            ("brain_plus_haiku", "quant_core_4a"),
            ("brain_final_4b", "quant_core_4a"),
            ("brain_final_4b", "brain_no_gemini_escalated"),
            ("brain_final_4b", "v2_main_scenario"),
        ):
            self.assertIn(pair, comparisons)
        for branch_id in bc.COMMITTEE_BRANCH_IDS:
            self.assertIn(branch_id, el.EVAL_BRANCH_SPECS)
            self.assertEqual(el.EVAL_BRANCH_SPECS[branch_id]["desk_group"], "BRAIN")



def _sentinel_brain() -> SimpleNamespace:
    """A fake Phase 4A synthesis carrying loud sentinel numbers."""

    horizons = {}
    for horizon in HORIZONS:
        branch = SimpleNamespace(
            branch_id="quant_core_4a",
            horizon=horizon,
            desk_group="BRAIN",
            native_asset=el.ABSHODEH_SERIES,
            available=True,
            decision_state="CALL_UP",
            abstain_reason="",
            p10_bps=12.5,
            p50_bps=37.123,
            p90_bps=61.7,
            prob_up=0.6,
            prob_range=0.3,
            prob_down=0.1,
            confidence=0.6,
            meta={},
        )
        horizons[horizon] = SimpleNamespace(
            horizon=horizon,
            origin_bar_epoch=1_000,
            target_epoch=1_000 + HORIZON_SECONDS[horizon],
            origin_abshodeh_toman=5_000_000.0,
            fusion_mode="QUANT_CORE_JOINT_MC",
            status="OK",
            xau_market_state="OPEN",
            herat_market_state="OPEN",
            tehran_market_state="OPEN",
            quant_branch=branch,
            desk_conflict_score=0.0,
            paths_bps=(),
        )
    return SimpleNamespace(
        tick_epoch=1_000, origin_abshodeh_toman=5_000_000.0, horizons=horizons
    )


class BlindInformationWallTests(unittest.TestCase):
    """Haiku Pass 1 must never see a Phase 4A number or another agent."""

    def test_blind_payload_excludes_every_forbidden_sentinel(self) -> None:
        brain = _sentinel_brain()
        signals = [
            _sig(
                "global_macro_news_pod",
                {
                    "top_catalysts": [
                        {
                            "title": "Fresh headline",
                            "action_ladder": "L2_SIGNAL_TALKS",
                            "event_status": "CONFIRMED",
                            "age_min": 20.0,
                        }
                    ]
                },
            )
        ]
        _, user, audit = bc.build_haiku_blind_prompt(
            {"market_snapshot": {"origin_abshodeh_toman": 5_000_000.0}},
            signals,
            {"upcoming_macro_events": [{"title_fa": "FOMC", "country": "US"}]},
            brain,
            _bubble_synthesis(flat_bps=15.0),
            now_epoch=1_000,
        )
        lowered = user.lower()
        for sentinel in (
            "37.123",
            "12.5",
            "61.7",
            "quant_core_4a",
            "p10_bps",
            "p50_bps",
            "p90_bps",
            "prob_up",
            "prob_down",
            "scenario_a",
            "scenario_b",
            "scenario_c",
            "desk_xau",
            "desk_herat",
            "desk_bubble",
            "luna",
        ):
            self.assertNotIn(sentinel, lowered)
        self.assertTrue(audit["blind_wall_verified"])
        self.assertEqual(audit["forbidden_token_hits"], [])
        self.assertEqual(
            audit["included_keys"],
            sorted(
                [
                    "as_of_utc",
                    "observed_market",
                    "venue_clock_states",
                    "top_raw_headlines",
                    "upcoming_macro_events",
                    "cap_bps",
                ]
            ),
        )
        self.assertIn("observed_market", user)
        self.assertIn("FOMC", user)
        self.assertIn("Fresh headline", user)

    def test_full_round_role_prompt_is_blind(self) -> None:
        tick = _utc(2026, 12, 15, 10, 0)
        xau, herat, brain = _brain(tick)
        caller = _Caller(
            luna=_shift_payload(4.0),
            blind=_shift_payload(3.0),
            critic=_shift_payload(2.0, trap_flags=[], trap_risk_score=0.1),
            gemini=_shift_payload(5.0),
        )
        with tempfile.TemporaryDirectory() as tmp:
            _synthesize(
                brain,
                xau=xau,
                herat=herat,
                bubble=_bubble_synthesis(),
                tick=tick,
                caller=caller,
                tmp=Path(tmp),
            )
        blind_prompts = [item for item in caller.prompts if item[0] == "haiku_blind"]
        self.assertEqual(len(blind_prompts), 1)
        user = blind_prompts[0][2]
        self.assertNotIn("quant_core_4a", user.lower())
        self.assertNotIn("p50_bps", user.lower())
        # Luna and the trap critic DO see the quant numbers (bounded context).
        critic_users = [item[2] for item in caller.prompts if item[0] == "haiku_critic"]
        self.assertIn("quant_core_4a", critic_users[0])

    def test_model_overlap_flag_is_honest(self) -> None:
        brain = _sentinel_brain()
        haiku_signal = _sig(
            "xau_cloud_news_pod",
            {"second_opinion": {"model_id": "anthropic/claude-haiku-5.5"}},
        )
        _, _, audit_true = bc.build_haiku_blind_prompt(
            {"market_snapshot": {"origin_abshodeh_toman": 5_000_000.0}},
            [haiku_signal],
            {},
            brain,
            _bubble_synthesis(),
            now_epoch=1_000,
        )
        self.assertTrue(audit_true["model_overlap_flag"])
        _, _, audit_false = bc.build_haiku_blind_prompt(
            {"market_snapshot": {"origin_abshodeh_toman": 5_000_000.0}},
            [_sig("xau_cloud_news_pod", {"second_opinion": {"model_id": "google/gemini"}})],
            {},
            brain,
            _bubble_synthesis(),
            now_epoch=1_000,
        )
        self.assertFalse(audit_false["model_overlap_flag"])



class IndividualAndCollectiveCapTests(unittest.TestCase):
    """Three agents can NEVER stack three caps on one horizon."""

    def setUp(self) -> None:
        self.tick = _utc(2026, 12, 15, 10, 0)  # Tuesday 13:30 Tehran, all open
        self.caps = {"30m": 15.0, "60m": 25.0, "240m": 45.0}

    def test_every_branch_is_capped_and_recomputed_from_exact_paths(self) -> None:
        xau, herat, brain = _brain(self.tick)
        caller = _Caller(
            luna=_shift_payload(90.0),
            blind=_shift_payload(80.0),
            critic=_shift_payload(
                80.0, trap_flags=[], trap_risk_score=0.20, abstain_vote=False
            ),
            gemini=_shift_payload(75.0),
        )
        with tempfile.TemporaryDirectory() as tmp:
            synthesis = _synthesize(
                brain,
                xau=xau,
                herat=herat,
                bubble=_bubble_synthesis(),
                tick=self.tick,
                caller=caller,
                tmp=Path(tmp),
                force_escalation=True,
            )
        self.assertEqual(synthesis.committee_mode, "ACTIVE_COMMITTEE")
        self.assertTrue(synthesis.escalated)
        self.assertEqual(len(synthesis.all_branch_predictions()), 12)
        for horizon in HORIZONS:
            verdict = synthesis.horizons[horizon]
            cap = self.caps[horizon]
            self.assertEqual(verdict.quant4a_fusion_mode, "QUANT_CORE_JOINT_MC")
            # The individual proposal is clamped before weighting.
            self.assertAlmostEqual(verdict.agent_shifts_bps["luna"], cap, places=6)
            self.assertAlmostEqual(verdict.agent_shifts_bps["haiku"], cap, places=6)
            self.assertAlmostEqual(verdict.agent_shifts_bps["gemini"], cap, places=6)
            origin = verdict.origin_abshodeh_toman
            for branch_id in bc.COMMITTEE_BRANCH_IDS:
                branch = verdict.branches[branch_id]
                self.assertTrue(branch.available, (horizon, branch_id))
                applied = float(branch.meta["applied_shift_bps"])
                self.assertLessEqual(abs(applied), cap + 1e-9, (horizon, branch_id))
                self.assertTrue(branch.meta["cap_enforced"])
                self.assertEqual(float(branch.meta["horizon_cap_bps"]), cap)
                self.assertLessEqual(branch.p10_bps, branch.p50_bps)
                self.assertLessEqual(branch.p50_bps, branch.p90_bps)
                total = branch.prob_up + branch.prob_range + branch.prob_down
                self.assertAlmostEqual(total, 1.0, places=9)
                expected_toman = origin * math.exp(branch.p50_bps / 10_000.0)
                self.assertAlmostEqual(
                    origin * math.exp(branch.p50_bps / 10_000.0),
                    expected_toman,
                    places=6,
                )
                self.assertGreater(branch.p90_bps - branch.p10_bps, 0.0)
            # The collective aggregate is clipped, never the naive 3x sum.
            final_shift = float(
                verdict.branches["brain_final_4b"].meta["applied_shift_bps"]
            )
            self.assertLessEqual(abs(final_shift), cap + 1e-9)
            self.assertLessEqual(
                abs(final_shift),
                verdict.trust_weights["luna"] * cap
                + verdict.trust_weights["haiku"] * cap
                + verdict.trust_weights["gemini"] * cap
                + 1e-6,
            )

    def test_shift_primitive_reports_exact_toman_parity(self) -> None:
        _, _, brain = _brain(self.tick)
        verdict = brain.horizons["30m"]
        branch, distribution = bc.apply_committee_shift_to_horizon(
            verdict,
            branch_id="brain_final_4b",
            raw_shift_bps=500.0,
            cap_bps=15.0,
            deadband_bps=10.0,
            abshodeh_cap_bps=120.0,
        )
        self.assertEqual(distribution["shift_bps"], 15.0)
        self.assertEqual(branch.meta["applied_shift_bps"], 15.0)
        origin = verdict.origin_abshodeh_toman
        for percentile in ("p10_bps", "p50_bps", "p90_bps"):
            expected = origin * math.exp(distribution[percentile] / 10_000.0)
            key = "target_" + percentile.replace("_bps", "_toman")
            self.assertAlmostEqual(distribution[key], expected, places=4)
        self.assertAlmostEqual(
            branch.prob_up + branch.prob_range + branch.prob_down, 1.0, places=9
        )

    def test_negative_tilt_is_capped_symmetrically(self) -> None:
        _, _, brain = _brain(self.tick)
        caller = _Caller(
            luna=_shift_payload(-90.0),
            blind=_shift_payload(-80.0),
            critic=_shift_payload(
                -80.0, trap_flags=[], trap_risk_score=0.10, abstain_vote=False
            ),
            gemini=_shift_payload(-75.0),
        )
        with tempfile.TemporaryDirectory() as tmp:
            synthesis = _synthesize(
                brain,
                tick=self.tick,
                caller=caller,
                tmp=Path(tmp),
                force_escalation=True,
            )
        for horizon in HORIZONS:
            verdict = synthesis.horizons[horizon]
            for branch_id in bc.COMMITTEE_BRANCH_IDS:
                applied = float(verdict.branches[branch_id].meta["applied_shift_bps"])
                self.assertGreaterEqual(applied, -self.caps[horizon] - 1e-9)
                self.assertLessEqual(applied, 0.0)



def _locked_verdict(mode: str, reason: str) -> SimpleNamespace:
    closed = mode in ("CLOSED_ZERO", "UNAVAILABLE")
    branch = SimpleNamespace(
        branch_id="quant_core_4a",
        horizon="60m",
        desk_group="BRAIN",
        native_asset=el.ABSHODEH_SERIES,
        available=not closed,
        decision_state="ABSTAIN",
        abstain_reason=reason,
        p10_bps=0.0 if closed else -10.0,
        p50_bps=0.0,
        p90_bps=0.0 if closed else 10.0,
        prob_up=0.0,
        prob_range=1.0,
        prob_down=0.0,
        confidence=0.0,
        meta={},
    )
    return SimpleNamespace(
        horizon="60m",
        fusion_mode=mode,
        quant_branch=branch,
        origin_abshodeh_toman=ORIGIN_TOMAN,
        paths_bps=tuple(0.0 for _ in range(64)),
        desk_conflict_score=0.0,
    )


def _replace_horizon(brain, horizon: str, **changes):
    """Copy a real 4A synthesis, overriding one horizon verdict's fields."""

    import dataclasses

    horizons = dict(brain.horizons)
    horizons[horizon] = dataclasses.replace(horizons[horizon], **changes)
    return SimpleNamespace(
        tick_epoch=brain.tick_epoch,
        origin_abshodeh_toman=brain.origin_abshodeh_toman,
        horizons=horizons,
    )


class HardSafetyLockTests(unittest.TestCase):
    """Closed markets, shields and bazaar closures can never be overridden."""

    def setUp(self) -> None:
        self.tick = _utc(2026, 12, 15, 10, 0)

    def test_primitive_forces_zero_shift_on_every_lock(self) -> None:
        for mode, reason in (
            ("CLOSED_ZERO", "TEHRAN_CLOSED_FULL_HORIZON"),
            ("SHIELD_ABSTAIN", "PRE_EVENT_VOLATILITY_SHIELD"),
            ("BAZAAR_CLOSURE_ABSTAIN", "BAZAAR_CLOSURE_ALERT"),
            ("UNAVAILABLE", "MASTER_BRAIN_INPUTS_UNAVAILABLE"),
        ):
            branch, distribution = bc.apply_committee_shift_to_horizon(
                _locked_verdict(mode, reason),
                branch_id="brain_final_4b",
                raw_shift_bps=40.0,
                cap_bps=25.0,
                deadband_bps=15.0,
                abshodeh_cap_bps=180.0,
            )
            self.assertEqual(distribution["shift_bps"], 0.0, mode)
            self.assertEqual(branch.meta["applied_shift_bps"], 0.0, mode)
            self.assertEqual(branch.decision_state, "ABSTAIN", mode)
            self.assertEqual(branch.abstain_reason, reason, mode)
            self.assertFalse(branch.meta["llm_authority_enabled"], mode)
            self.assertTrue(branch.meta["hard_safety_lock"], mode)


    def test_locked_horizon_mirrors_4a_while_others_still_tilt(self) -> None:
        import dataclasses

        xau, herat, brain = _brain(self.tick)
        for mode, reason in (
            ("SHIELD_ABSTAIN", "PRE_EVENT_VOLATILITY_SHIELD"),
            ("BAZAAR_CLOSURE_ABSTAIN", "BAZAAR_CLOSURE_ALERT"),
        ):
            quant_branch = dataclasses.replace(
                brain.horizons["60m"].quant_branch,
                decision_state="ABSTAIN",
                abstain_reason=reason,
            )
            locked = _replace_horizon(
                brain, "60m", fusion_mode=mode, quant_branch=quant_branch
            )
            caller = _Caller(
                luna=_shift_payload(40.0),
                blind=_shift_payload(40.0),
                critic=_shift_payload(
                    40.0, trap_flags=[], trap_risk_score=0.10, abstain_vote=False
                ),
                gemini=_shift_payload(40.0),
            )
            with tempfile.TemporaryDirectory() as tmp:
                synthesis = _synthesize(
                    locked,
                    xau=xau,
                    herat=herat,
                    bubble=_bubble_synthesis(),
                    tick=self.tick,
                    caller=caller,
                    tmp=Path(tmp),
                    force_escalation=True,
                )
            self.assertEqual(synthesis.committee_mode, "ACTIVE_COMMITTEE")
            verdict = synthesis.horizons["60m"]
            self.assertEqual(verdict.quant4a_fusion_mode, mode)
            quant_p50 = verdict.quant4a_p50_bps
            for branch_id in bc.COMMITTEE_BRANCH_IDS:
                branch = verdict.branches[branch_id]
                self.assertEqual(branch.decision_state, "ABSTAIN", branch_id)
                self.assertEqual(branch.abstain_reason, reason, branch_id)
                self.assertEqual(branch.meta["applied_shift_bps"], 0.0, branch_id)
                self.assertEqual(branch.p50_bps, quant_p50, branch_id)
            # Other horizons are still genuinely tilted and bounded.
            self.assertGreater(
                abs(
                    synthesis.horizons["30m"].branches["brain_final_4b"].meta[
                        "applied_shift_bps"
                    ]
                ),
                0.0,
            )

    def test_all_horizons_closed_makes_zero_llm_calls(self) -> None:
        tick = _utc(2026, 12, 19, 20, 0)  # Saturday 23:30 Tehran: bazaar shut
        xau, herat, brain = _brain(tick)
        self.assertTrue(
            all(v.fusion_mode == "CLOSED_ZERO" for v in brain.horizons.values())
        )

        def _explode(**kwargs):  # pragma: no cover - must never run
            raise AssertionError("no LLM call may happen on a closed market")

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            synthesis, branches = bc.run_brain_committee_cycle(
                brain_4a_synthesis=brain,
                xau_synthesis=xau,
                herat_synthesis=herat,
                bubble_synthesis=_bubble_synthesis(),
                tick_epoch=tick,
                committee_db_path=tmp_path / "committee.sqlite3",
                latest_json_path=tmp_path / "latest.json",
                news_db_path=tmp_path / "news.sqlite3",
                eval_ledger_db_path=tmp_path / "missing_ledger.sqlite3",
                openrouter_caller=_explode,
                gemini_caller=_explode,
            )
        self.assertEqual(synthesis.committee_mode, "MARKET_CLOSED_SKIP")
        self.assertTrue(synthesis.meta["zero_http_calls"])
        self.assertEqual(len(branches), 12)
        for horizon in HORIZONS:
            for branch_id in bc.COMMITTEE_BRANCH_IDS:
                branch = synthesis.horizons[horizon].branches[branch_id]
                self.assertEqual(branch.decision_state, "ABSTAIN")
                self.assertEqual(branch.abstain_reason, "TEHRAN_CLOSED_FULL_HORIZON")
                self.assertEqual(branch.p50_bps, 0.0)



class ZeroFloorTrustWeightTests(unittest.TestCase):
    """Rolling matched trust weights floor at exactly 0.0 and never re-scale up."""

    def setUp(self) -> None:
        self.tick = _utc(2026, 12, 15, 10, 0)

    def test_cold_start_uses_the_approved_priors(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            missing = Path(tmp) / "missing.sqlite3"
            both = bc.compute_agent_trust_weights(
                missing, origin_bar_epoch=self.tick, active_agents=("luna", "haiku")
            )
            with_gemini = bc.compute_agent_trust_weights(
                missing,
                origin_bar_epoch=self.tick,
                active_agents=("luna", "haiku", "gemini"),
            )
        self.assertEqual(both["trust_mode"], "COLD_START_PRIOR")
        self.assertEqual(both["weights"], {"luna": 0.5, "haiku": 0.5})
        self.assertEqual(both["sum_weights"], 1.0)
        self.assertEqual(with_gemini["trust_mode"], "COLD_START_PRIOR")
        self.assertEqual(
            with_gemini["weights"], {"luna": 0.35, "haiku": 0.35, "gemini": 0.3}
        )
        self.assertEqual(with_gemini["sum_weights"], 1.0)
        self.assertEqual(both["matched_samples"], {"luna": 0, "haiku": 0})

    def test_net_negative_agent_decays_all_the_way_to_zero(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ledger = Path(tmp) / "ledger.sqlite3"
            _write_trust_ledger(ledger, origin=self.tick)
            trust = bc.compute_agent_trust_weights(
                ledger,
                origin_bar_epoch=self.tick,
                active_agents=("luna", "haiku"),
            )
        self.assertEqual(trust["trust_mode"], "CALIBRATED")
        self.assertEqual(trust["matched_samples"]["luna"], 30)
        self.assertEqual(trust["distinct_days"]["luna"], 6)
        luna = trust["agents"]["luna"]
        self.assertTrue(luna["calibrated"])
        self.assertTrue(luna["weight_zeroed"])
        self.assertEqual(luna["raw_weight"], 0.0)
        self.assertEqual(luna["weight"], 0.0)
        self.assertLess(luna["gain"], 0.0)
        self.assertLess(trust["sum_weights"], 1.0)
        # Never re-normalised back up to a floor of 0.20.
        self.assertNotAlmostEqual(trust["weights"]["luna"], 0.20)

    def test_future_settled_rows_are_strictly_ignored(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ledger = Path(tmp) / "ledger.sqlite3"
            _write_trust_ledger(ledger, origin=self.tick, future_rows=12)
            trust = bc.compute_agent_trust_weights(
                ledger, origin_bar_epoch=self.tick, active_agents=("luna",)
            )
        self.assertEqual(trust["matched_samples"]["luna"], 30)
        # The 999 bps future rows would have destroyed the weight if leaked.
        self.assertTrue(trust["agents"]["luna"]["weight_zeroed"])

    def test_both_decayed_agents_keep_the_no_gemini_shift_at_zero(self) -> None:
        xau, herat, brain = _brain(self.tick)
        caller = _Caller(
            luna=_shift_payload(50.0),
            blind=_shift_payload(50.0),
            critic=_shift_payload(
                50.0, trap_flags=[], trap_risk_score=0.05, abstain_vote=False
            ),
            gemini=_shift_payload(0.0),
        )
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            ledger = tmp_path / "ledger.sqlite3"
            _write_trust_ledger(ledger, origin=self.tick)
            synthesis = bc.synthesize_brain_committee_4b(
                brain_4a_synthesis=brain,
                xau_synthesis=xau,
                herat_synthesis=herat,
                bubble_synthesis=_bubble_synthesis(),
                layer1_snapshot={
                    "market_snapshot": {"origin_abshodeh_toman": ORIGIN_TOMAN}
                },
                signals=[],
                macro_calendar_ctx={},
                tick_epoch=self.tick,
                eval_ledger_db_path=ledger,
                news_db_path=tmp_path / "news.sqlite3",
                force_escalation=True,
                openrouter_caller=caller.openrouter,
                gemini_caller=caller.gemini_caller,
            )
        self.assertEqual(synthesis.trust["weights"]["luna"], 0.0)
        self.assertEqual(synthesis.trust["weights"]["haiku"], 0.0)
        self.assertEqual(synthesis.trust_no_gemini["weights"]["luna"], 0.0)
        self.assertEqual(synthesis.trust_no_gemini["weights"]["haiku"], 0.0)
        for horizon in HORIZONS:
            verdict = synthesis.horizons[horizon]
            self.assertTrue(verdict.branches["brain_no_gemini_escalated"].available)
            self.assertEqual(
                verdict.branches["brain_no_gemini_escalated"].meta["applied_shift_bps"],
                0.0,
            )
            self.assertEqual(
                verdict.branches["brain_final_4b"].meta["applied_shift_bps"], 0.0
            )
            self.assertEqual(verdict.branches["brain_final_4b"].p50_bps, verdict.quant4a_p50_bps)

    def test_all_three_agents_decayed_reverts_exactly_to_quant_core(self) -> None:
        xau, herat, brain = _brain(self.tick)
        caller = _Caller(
            luna=_shift_payload(50.0),
            blind=_shift_payload(50.0),
            critic=_shift_payload(
                50.0, trap_flags=[], trap_risk_score=0.05, abstain_vote=False
            ),
            gemini=_shift_payload(50.0),
        )
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            ledger = tmp_path / "ledger.sqlite3"
            _write_trust_ledger(ledger, origin=self.tick, include_gemini=True)
            trust = bc.compute_agent_trust_weights(
                ledger,
                origin_bar_epoch=self.tick,
                active_agents=("luna", "haiku", "gemini"),
            )
            self.assertEqual(
                trust["weights"], {"luna": 0.0, "haiku": 0.0, "gemini": 0.0}
            )
            self.assertEqual(trust["sum_weights"], 0.0)
            synthesis = bc.synthesize_brain_committee_4b(
                brain_4a_synthesis=brain,
                xau_synthesis=xau,
                herat_synthesis=herat,
                bubble_synthesis=_bubble_synthesis(),
                layer1_snapshot={
                    "market_snapshot": {"origin_abshodeh_toman": ORIGIN_TOMAN}
                },
                signals=[_l3_catalyst_signal()],
                macro_calendar_ctx={},
                tick_epoch=self.tick,
                eval_ledger_db_path=ledger,
                news_db_path=tmp_path / "news.sqlite3",
                openrouter_caller=caller.openrouter,
                gemini_caller=caller.gemini_caller,
            )
        self.assertTrue(synthesis.escalated)
        self.assertTrue(synthesis.horizons["30m"].branches["brain_no_gemini_escalated"].available)
        for horizon in HORIZONS:
            verdict = synthesis.horizons[horizon]
            final = verdict.branches["brain_final_4b"]
            self.assertEqual(final.meta["applied_shift_bps"], 0.0)
            self.assertEqual(
                verdict.branches["brain_no_gemini_escalated"].meta["applied_shift_bps"],
                0.0,
            )
            # A fully decayed committee IS quant_core_4a, bit for bit.
            self.assertEqual(final.p50_bps, verdict.quant4a_p50_bps)
            self.assertEqual(final.p10_bps, verdict.quant4a_p10_bps)
            self.assertEqual(final.p90_bps, verdict.quant4a_p90_bps)




class GeminiEscalationTests(unittest.TestCase):
    """Selective escalation, the shared $1.65 budget, and zero selection bias."""

    def setUp(self) -> None:
        self.tick = _utc(2026, 12, 15, 10, 0)

    def _quiet_caller(self) -> _Caller:
        return _Caller(
            luna=_shift_payload(5.0),
            blind=_shift_payload(7.0),
            critic=_shift_payload(
                7.0, trap_flags=[], trap_risk_score=0.20, abstain_vote=False
            ),
            gemini=_shift_payload(12.0),
        )

    def test_quiet_tick_never_calls_gemini(self) -> None:
        xau, herat, brain = _brain(self.tick)
        caller = self._quiet_caller()
        with tempfile.TemporaryDirectory() as tmp:
            synthesis = _synthesize(
                brain,
                xau=xau,
                herat=herat,
                bubble=_bubble_synthesis(),
                tick=self.tick,
                caller=caller,
                tmp=Path(tmp),
            )
        self.assertFalse(synthesis.escalated)
        self.assertEqual(synthesis.escalation_reasons, [])
        self.assertNotIn("gemini_arbiter", caller.calls)
        self.assertEqual(synthesis.gemini_fallback_reason, "NOT_ESCALATED")
        for horizon in HORIZONS:
            verdict = synthesis.horizons[horizon]
            self.assertFalse(verdict.branches["brain_no_gemini_escalated"].available)
            self.assertEqual(
                verdict.branches["brain_no_gemini_escalated"].abstain_reason,
                "NOT_ESCALATED",
            )
            self.assertTrue(verdict.branches["brain_final_4b"].available)
            # Cold-start 0.5/0.5 on Luna 5 and Haiku 7 without any Gemini call.
            self.assertAlmostEqual(
                verdict.branches["brain_final_4b"].meta["applied_shift_bps"],
                6.0,
                places=6,
            )

    def test_escalated_tick_calls_gemini_and_emits_matched_counterfactuals(
        self,
    ) -> None:
        xau, herat, brain = _brain(self.tick)
        caller = self._quiet_caller()
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            synthesis = _synthesize(
                brain,
                xau=xau,
                herat=herat,
                bubble=_bubble_synthesis(),
                tick=self.tick,
                caller=caller,
                tmp=tmp_path,
                signals=[_l3_catalyst_signal()],
            )
            conn = sqlite3.connect(str(tmp_path / "news.sqlite3"))
            try:
                gemini_rows = conn.execute(
                    "SELECT COUNT(*) FROM news_api_usage "
                    "WHERE model_id = 'models/gemini-4-hydrogen'"
                ).fetchone()
                total_rows = conn.execute(
                    "SELECT COUNT(*) FROM news_api_usage"
                ).fetchone()
            finally:
                conn.close()
        self.assertTrue(synthesis.escalated)
        self.assertIn("L3_OR_L4_CATALYST", synthesis.escalation_reasons)
        self.assertEqual(caller.calls.count("gemini_arbiter"), 1)
        self.assertEqual(gemini_rows[0], 1)
        # Luna + both Haiku passes + Gemini are all billed into news_api_usage.
        self.assertEqual(total_rows[0], 4)
        for horizon in HORIZONS:
            verdict = synthesis.horizons[horizon]
            self.assertTrue(verdict.branches["brain_no_gemini_escalated"].available)
            self.assertTrue(verdict.branches["brain_final_4b"].available)
            no_gemini = verdict.branches["brain_no_gemini_escalated"].meta[
                "applied_shift_bps"
            ]
            final = verdict.branches["brain_final_4b"].meta["applied_shift_bps"]
            self.assertAlmostEqual(no_gemini, 6.0, places=6)
            self.assertGreater(final, no_gemini)
            self.assertAlmostEqual(
                final, 0.35 * 5.0 + 0.35 * 7.0 + 0.30 * 12.0, places=6
            )


    def test_budget_exhausted_falls_back_cleanly(self) -> None:
        xau, herat, brain = _brain(self.tick)
        caller = self._quiet_caller()

        def _explode(**kwargs):  # pragma: no cover - must never run
            raise AssertionError("Gemini must not be called without budget")

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            from core.market_intelligence.news_intel import NewsIntelStore

            NewsIntelStore(tmp_path / "news.sqlite3").record_api_usage(
                now_epoch=self.tick,
                cluster_count=1,
                prompt_tokens=1_200_000,
                status="OK",
                model_id="models/gemini-4-hydrogen",
            )
            synthesis, branches = bc.run_brain_committee_cycle(
                brain_4a_synthesis=brain,
                xau_synthesis=xau,
                herat_synthesis=herat,
                bubble_synthesis=_bubble_synthesis(),
                layer1_snapshot={
                    "market_snapshot": {"origin_abshodeh_toman": ORIGIN_TOMAN}
                },
                signals=[_l3_catalyst_signal()],
                tick_epoch=self.tick,
                committee_db_path=tmp_path / "committee.sqlite3",
                latest_json_path=tmp_path / "latest.json",
                news_db_path=tmp_path / "news.sqlite3",
                eval_ledger_db_path=tmp_path / "missing_ledger.sqlite3",
                openrouter_caller=caller.openrouter,
                gemini_caller=_explode,
            )
        self.assertEqual(len(branches), 12)
        self.assertTrue(synthesis.escalated)
        self.assertEqual(
            synthesis.gemini_fallback_reason, "GEMINI_DAILY_BUDGET_REACHED"
        )
        self.assertNotIn("gemini_arbiter", caller.calls)
        for horizon in HORIZONS:
            verdict = synthesis.horizons[horizon]
            self.assertFalse(verdict.branches["brain_no_gemini_escalated"].available)
            self.assertEqual(
                verdict.branches["brain_no_gemini_escalated"].abstain_reason,
                "GEMINI_DAILY_BUDGET_REACHED",
            )
            # Luna + Haiku still run and the final stays bounded.
            self.assertTrue(verdict.branches["brain_final_4b"].available)
            self.assertAlmostEqual(
                verdict.branches["brain_final_4b"].meta["applied_shift_bps"],
                6.0,
                places=6,
            )

    def test_gemini_daily_cap_is_enforced(self) -> None:
        xau, herat, brain = _brain(self.tick)
        caller = self._quiet_caller()

        def _explode(**kwargs):  # pragma: no cover - must never run
            raise AssertionError("Gemini must not exceed its daily cap")

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            store = bc.BrainCommitteeStore(tmp_path / "committee.sqlite3")
            for _ in range(24):
                store.record_agent_call(
                    tick_epoch=self.tick,
                    agent_role="gemini_arbiter",
                    model_id="models/gemini-4-hydrogen",
                    status="OK",
                )
            synthesis, _branches = bc.run_brain_committee_cycle(
                brain_4a_synthesis=brain,
                xau_synthesis=xau,
                herat_synthesis=herat,
                bubble_synthesis=_bubble_synthesis(),
                signals=[_l3_catalyst_signal()],
                tick_epoch=self.tick,
                committee_db_path=tmp_path / "committee.sqlite3",
                latest_json_path=tmp_path / "latest.json",
                news_db_path=tmp_path / "news.sqlite3",
                eval_ledger_db_path=tmp_path / "missing_ledger.sqlite3",
                openrouter_caller=caller.openrouter,
                gemini_caller=_explode,
            )
            stored_calls = store.count_calls_today(
                bc._utc_date(self.tick), "gemini_arbiter"
            )
        self.assertEqual(synthesis.gemini_fallback_reason, "GEMINI_DAILY_CAP_REACHED")
        self.assertNotIn("gemini_arbiter", caller.calls)
        self.assertEqual(stored_calls, 24)



class HaikuTrapAbstentionTests(unittest.TestCase):
    """Haiku Pass 2 owns an explicit, auditable trap-abstain authority."""

    def test_trap_vote_abstains_with_a_coherent_band(self) -> None:
        tick = _utc(2026, 12, 15, 10, 0)
        xau, herat, brain = _brain(tick)
        caller = _Caller(
            luna=_shift_payload(3.0),
            blind=_shift_payload(4.0),
            critic=_shift_payload(
                40.0,
                trap_flags=["HERAT_BUBBLE_ABSORPTION"],
                trap_risk_score=0.85,
                abstain_vote=True,
            ),
            # Gemini's cold-start weight (0.30) is BELOW Haiku's (0.35), so the
            # arbiter must explicitly clear the trap to override the abstain.
            gemini=_shift_payload(5.0, clear_trap_abstain=True),
        )
        with tempfile.TemporaryDirectory() as tmp:
            synthesis = _synthesize(
                brain,
                xau=xau,
                herat=herat,
                bubble=_bubble_synthesis(),
                tick=tick,
                caller=caller,
                tmp=Path(tmp),
                force_escalation=True,
            )
        for horizon in HORIZONS:
            verdict = synthesis.horizons[horizon]
            self.assertIn("HERAT_BUBBLE_ABSORPTION", verdict.trap_flags)
            self.assertAlmostEqual(verdict.trap_risk_score, 0.85, places=6)
            branch = verdict.branches["brain_plus_haiku"]
            self.assertTrue(branch.available)
            self.assertEqual(branch.decision_state, "ABSTAIN")
            self.assertEqual(branch.abstain_reason, "COMMITTEE_TRAP_ABSTAIN")
            self.assertEqual(branch.meta["applied_shift_bps"], 0.0)
            self.assertGreater(branch.p90_bps - branch.p10_bps, 0.0)
            self.assertTrue(branch.meta["abstain_override"])
            # The abstained Haiku contributes nothing to the aggregate.
            self.assertAlmostEqual(
                verdict.branches["brain_final_4b"].meta["applied_shift_bps"],
                0.35 * 3.0 + 0.30 * 5.0,
                places=6,
            )

    def test_gemini_abstain_override_forces_the_final_branch_to_abstain(self) -> None:
        tick = _utc(2026, 12, 15, 10, 0)
        xau, herat, brain = _brain(tick)
        caller = _Caller(
            luna=_shift_payload(6.0),
            blind=_shift_payload(6.0),
            critic=_shift_payload(
                6.0, trap_flags=[], trap_risk_score=0.10, abstain_vote=False
            ),
            gemini=_shift_payload(9.0, abstain_override=True),
        )
        with tempfile.TemporaryDirectory() as tmp:
            synthesis = _synthesize(
                brain,
                xau=xau,
                herat=herat,
                bubble=_bubble_synthesis(),
                tick=tick,
                caller=caller,
                tmp=Path(tmp),
                force_escalation=True,
            )
        for horizon in HORIZONS:
            branch = synthesis.horizons[horizon].branches["brain_final_4b"]
            self.assertEqual(branch.decision_state, "ABSTAIN")
            self.assertEqual(branch.abstain_reason, "COMMITTEE_ARBITER_ABSTAIN")
            self.assertEqual(branch.meta["applied_shift_bps"], 0.0)



class CadenceAndLedgerIntegrationTests(unittest.TestCase):
    """30-minute cooldown, zero-call stubs and the 12-branch eval ledger."""

    def setUp(self) -> None:
        self.tick = _utc(2026, 12, 15, 10, 0)

    def _caller(self) -> _Caller:
        return _Caller(
            luna=_shift_payload(4.0),
            blind=_shift_payload(5.0),
            critic=_shift_payload(
                5.0, trap_flags=[], trap_risk_score=0.15, abstain_vote=False
            ),
            gemini=_shift_payload(6.0),
        )

    def test_second_tick_inside_cooldown_makes_zero_calls(self) -> None:
        xau, herat, brain = _brain(self.tick)
        caller = self._caller()
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            first, _ = bc.run_brain_committee_cycle(
                brain_4a_synthesis=brain,
                xau_synthesis=xau,
                herat_synthesis=herat,
                bubble_synthesis=_bubble_synthesis(),
                tick_epoch=self.tick,
                committee_db_path=tmp_path / "committee.sqlite3",
                latest_json_path=tmp_path / "latest.json",
                news_db_path=tmp_path / "news.sqlite3",
                eval_ledger_db_path=tmp_path / "missing_ledger.sqlite3",
                openrouter_caller=caller.openrouter,
                gemini_caller=caller.gemini_caller,
            )
            calls_after_first = list(caller.calls)
            second, second_branches = bc.run_brain_committee_cycle(
                brain_4a_synthesis=brain,
                xau_synthesis=xau,
                herat_synthesis=herat,
                bubble_synthesis=_bubble_synthesis(),
                tick_epoch=self.tick + 600,
                committee_db_path=tmp_path / "committee.sqlite3",
                latest_json_path=tmp_path / "latest.json",
                news_db_path=tmp_path / "news.sqlite3",
                eval_ledger_db_path=tmp_path / "missing_ledger.sqlite3",
                openrouter_caller=caller.openrouter,
                gemini_caller=caller.gemini_caller,
            )
            self.assertTrue((tmp_path / "latest.json").exists())
        self.assertEqual(first.committee_mode, "ACTIVE_COMMITTEE")
        self.assertEqual(second.committee_mode, "COMMITTEE_COOLDOWN")
        self.assertEqual(caller.calls, calls_after_first)  # zero new HTTP calls
        self.assertEqual(len(second_branches), 12)
        for branch in second_branches:
            self.assertFalse(branch.available)
            self.assertEqual(branch.abstain_reason, "COMMITTEE_COOLDOWN")

    def test_fresh_l3_catalyst_bypasses_the_cooldown(self) -> None:
        xau, herat, brain = _brain(self.tick)
        caller = self._caller()
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            first, _ = bc.run_brain_committee_cycle(
                brain_4a_synthesis=brain,
                xau_synthesis=xau,
                herat_synthesis=herat,
                bubble_synthesis=_bubble_synthesis(),
                tick_epoch=self.tick,
                committee_db_path=tmp_path / "committee.sqlite3",
                latest_json_path=tmp_path / "latest.json",
                news_db_path=tmp_path / "news.sqlite3",
                eval_ledger_db_path=tmp_path / "missing_ledger.sqlite3",
                openrouter_caller=caller.openrouter,
                gemini_caller=caller.gemini_caller,
            )
            second, _ = bc.run_brain_committee_cycle(
                brain_4a_synthesis=brain,
                xau_synthesis=xau,
                herat_synthesis=herat,
                bubble_synthesis=_bubble_synthesis(),
                signals=[_l3_catalyst_signal()],
                tick_epoch=self.tick + 300,
                committee_db_path=tmp_path / "committee.sqlite3",
                latest_json_path=tmp_path / "latest.json",
                news_db_path=tmp_path / "news.sqlite3",
                eval_ledger_db_path=tmp_path / "missing_ledger.sqlite3",
                openrouter_caller=caller.openrouter,
                gemini_caller=caller.gemini_caller,
            )
        self.assertEqual(first.committee_mode, "ACTIVE_COMMITTEE")
        self.assertEqual(second.committee_mode, "ACTIVE_COMMITTEE")
        self.assertEqual(caller.calls.count("luna"), 2)
        self.assertEqual(caller.calls.count("gemini_arbiter"), 1)


    def test_all_twelve_branches_log_and_settle_in_the_eval_ledger(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            ohlcv = tmp_path / "ohlcv.sqlite3"
            _create_ohlcv(ohlcv, _target_rows(self.tick))
            clocks = el.resolve_canonical_clocks(self.tick, ohlcv)
            xau, herat, brain = _brain(self.tick, clocks=clocks)
            caller = self._caller()
            ledger = tmp_path / "v3_eval_ledger.sqlite3"
            synthesis, branches = bc.run_brain_committee_cycle(
                brain_4a_synthesis=brain,
                xau_synthesis=xau,
                herat_synthesis=herat,
                bubble_synthesis=_bubble_synthesis(),
                layer1_snapshot={
                    "market_snapshot": {
                        "origin_abshodeh_toman": ORIGIN_TOMAN,
                        "origin_herat_toman": HERAT_TOMAN,
                        "origin_xauusd": XAU_USD,
                    }
                },
                tick_epoch=self.tick,
                clocks=clocks,
                committee_db_path=tmp_path / "committee.sqlite3",
                latest_json_path=tmp_path / "latest.json",
                news_db_path=tmp_path / "news.sqlite3",
                eval_ledger_db_path=ledger,
                openrouter_caller=caller.openrouter,
                gemini_caller=caller.gemini_caller,
            )
            self.assertEqual(len(branches), 12)
            el.run_eval_ledger_cycle(
                {
                    "market_snapshot": {
                        "origin_abshodeh_toman": ORIGIN_TOMAN,
                        "origin_herat_toman": HERAT_TOMAN,
                        "origin_xauusd": XAU_USD,
                    }
                },
                [],
                db_path=ledger,
                latest_json_path=tmp_path / "v3_eval_latest.json",
                ohlcv_db_path=ohlcv,
                extra_branches=branches,
                clocks=clocks,
                now_epoch=self.tick,
            )
            store = el.EvalLedgerStore(ledger)
            settled = store.settle_matured_outcomes(
                ohlcv, now_epoch=self.tick + 14_400 + 900
            )
            conn = sqlite3.connect(str(ledger))
            try:
                counts = dict(
                    conn.execute(
                        "SELECT branch_id, COUNT(*) FROM eval_branch_predictions "
                        "WHERE branch_id IN (?, ?, ?, ?) GROUP BY branch_id",
                        bc.COMMITTEE_BRANCH_IDS,
                    ).fetchall()
                )
                scores = dict(
                    conn.execute(
                        "SELECT branch_id, COUNT(*) FROM eval_branch_scores "
                        "WHERE branch_id IN (?, ?, ?, ?) GROUP BY branch_id",
                        bc.COMMITTEE_BRANCH_IDS,
                    ).fetchall()
                )
                round_conn = sqlite3.connect(
                    str(tmp_path / "committee.sqlite3")
                )
                try:
                    round_row = round_conn.execute(
                        "SELECT committee_mode, escalated, branches_json "
                        "FROM committee_rounds WHERE tick_epoch = ?",
                        (self.tick,),
                    ).fetchone()
                finally:
                    round_conn.close()
            finally:
                conn.close()
        self.assertEqual(counts, {branch: 3 for branch in bc.COMMITTEE_BRANCH_IDS})
        self.assertGreaterEqual(settled["outcomes_updated"], 1)
        self.assertGreaterEqual(scores.get("brain_final_4b", 0), 1)
        self.assertEqual(round_row[0], "ACTIVE_COMMITTEE")
        self.assertEqual(int(round_row[1]), 0)
        self.assertIn("brain_final_4b", round_row[2])
        self.assertEqual(synthesis.committee_mode, "ACTIVE_COMMITTEE")



@unittest.skipUnless(HAVE_NUMPY, "orchestrator script imports numpy pods")
class OrchestratorCommitteeWiringTests(unittest.TestCase):
    """CLI flags, research-tick zero-spend guard, publication and fail-open."""

    def _module(self):
        spec = importlib.util.spec_from_file_location(
            "run_pod_orchestrator_brain_committee_under_test", SCRIPT_PATH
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
                "--env-path",
                str(root / "missing.env"),
                *extra,
            ]
        )

    def test_cli_flags_parse_with_safe_defaults(self) -> None:
        module = self._module()
        self.assertFalse(module._parse_args(["--tick"]).skip_brain_committee)
        self.assertFalse(module._parse_args(["--tick"]).force_brain_committee)
        self.assertTrue(
            module._parse_args(["--tick", "--skip-brain-committee"]).skip_brain_committee
        )
        self.assertTrue(
            module._parse_args(
                ["--tick", "--force-brain-committee"]
            ).force_brain_committee
        )
        self.assertEqual(
            module.DEFAULT_MASTER_BRAIN_4B_LATEST_JSON.name,
            "master_brain_4b_latest.json",
        )
        self.assertEqual(
            module.DEFAULT_BRAIN_COMMITTEE_DB.name, "brain_committee.sqlite3"
        )

    def test_research_tick_makes_zero_committee_spend(self) -> None:
        module = self._module()
        tick = _utc(2026, 12, 15, 10, 0)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            output_dir = root / "pod_out"
            output_dir.mkdir()
            args = self._args(module, root, output_dir, tick, [])
            summary = module._run_tick(args, output_dir)
            block = summary["brain_committee_4b"]
            self.assertEqual(block["status"], "SKIPPED_RESEARCH_TICK")
            self.assertEqual(block["error"], "")
            self.assertTrue(block["non_binding"])
            self.assertFalse((output_dir / "brain_committee.sqlite3").exists())
            self.assertFalse((output_dir / "master_brain_4b_latest.json").exists())
            self.assertEqual(summary["eval_ledger"]["status"], "OK")

    def test_force_flag_runs_committee_and_publishes_json(self) -> None:
        module = self._module()
        tick = _utc(2026, 12, 15, 10, 0)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            output_dir = root / "pod_out"
            output_dir.mkdir()
            args = self._args(
                module, root, output_dir, tick, ["--force-brain-committee"]
            )
            summary = module._run_tick(args, output_dir)
            block = summary["brain_committee_4b"]
            self.assertEqual(block["status"], "OK", block)
            self.assertEqual(block["error"], "")
            self.assertTrue(block["non_binding"])
            self.assertIn(
                block["committee_mode"],
                ("ACTIVE_COMMITTEE", "MARKET_CLOSED_SKIP"),
            )
            self.assertEqual(sorted(block["horizons"]), ["240m", "30m", "60m"])
            self.assertEqual(block["branches"], 12)
            if block["committee_mode"] == "ACTIVE_COMMITTEE":
                self.assertEqual(block["agent_status"]["luna"], "SKIPPED_NO_API_KEY")
            brain_json = output_dir / "master_brain_4b_latest.json"
            self.assertTrue(brain_json.exists())
            self.assertIn(str(brain_json), summary["outputs"])
            payload = json.loads(brain_json.read_text(encoding="utf-8"))
            self.assertEqual(
                payload["schema_version"], bc.BRAIN_COMMITTEE_4B_SCHEMA_VERSION
            )
            self.assertEqual(payload["branch_count"], 12)
            self.assertTrue(
                (output_dir / "brain_committee.sqlite3").exists()
            )
            self.assertEqual(summary["eval_ledger"]["status"], "OK")

    def test_committee_fail_open_when_cycle_raises(self) -> None:
        from unittest import mock

        module = self._module()
        tick = _utc(2026, 12, 15, 10, 0)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            output_dir = root / "pod_out"
            output_dir.mkdir()
            args = self._args(
                module, root, output_dir, tick, ["--force-brain-committee"]
            )
            with mock.patch.object(
                module,
                "run_brain_committee_cycle",
                side_effect=RuntimeError("committee boom"),
            ):
                summary = module._run_tick(args, output_dir)
        self.assertEqual(summary["brain_committee_4b"]["status"], "ERROR")
        self.assertIn("committee boom", summary["brain_committee_4b"]["error"])
        self.assertEqual(summary["master_brain_4a"]["status"], "OK")
        self.assertEqual(summary["eval_ledger"]["status"], "OK")



class AgentErrorHygieneTests(unittest.TestCase):
    """A failed provider call must never leak an API key anywhere."""

    def test_api_keys_never_leak_into_errors_or_audit_rows(self) -> None:
        secret = "sk-or-UNIT-TEST-SECRET-1234567890"
        gemini_secret = "AIza-UNIT-TEST-GEMINI-0987654321"
        tick = _utc(2026, 12, 15, 10, 0)
        xau, herat, brain = _brain(tick)

        def _boom(**kwargs):
            raise RuntimeError(f"auth failed for key {secret} / {gemini_secret}")

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            synthesis = bc.synthesize_brain_committee_4b(
                brain_4a_synthesis=brain,
                xau_synthesis=xau,
                herat_synthesis=herat,
                bubble_synthesis=_bubble_synthesis(),
                layer1_snapshot={
                    "market_snapshot": {"origin_abshodeh_toman": ORIGIN_TOMAN}
                },
                signals=[_l3_catalyst_signal()],
                macro_calendar_ctx={},
                tick_epoch=tick,
                eval_ledger_db_path=tmp_path / "missing_ledger.sqlite3",
                news_db_path=tmp_path / "news.sqlite3",
                force_escalation=True,
                openrouter_caller=_boom,
                gemini_caller=_boom,
                openrouter_api_key=secret,
                gemini_api_key=gemini_secret,
            )
            blob = json.dumps(synthesis.to_dict(), ensure_ascii=False)
            conn = sqlite3.connect(str(tmp_path / "news.sqlite3"))
            try:
                news_errors = [
                    str(row[0] or "")
                    for row in conn.execute(
                        "SELECT error_text FROM news_api_usage"
                    ).fetchall()
                ]
            finally:
                conn.close()
        self.assertNotIn(secret, blob)
        self.assertNotIn(gemini_secret, blob)
        self.assertTrue(news_errors)
        for text in news_errors:
            self.assertNotIn(secret, text)
            self.assertNotIn(gemini_secret, text)
        for role in ("luna", "haiku_blind", "haiku_critic"):
            self.assertEqual(synthesis.agents[role]["status"], "ERROR")
        self.assertEqual(synthesis.gemini_fallback_reason, "GEMINI_CALL_FAILED")
        # The final committee branch still publishes a coherent band.
        for horizon in HORIZONS:
            branch = synthesis.horizons[horizon].branches["brain_final_4b"]
            self.assertTrue(branch.available)
            self.assertLessEqual(branch.p10_bps, branch.p50_bps)
            self.assertLessEqual(branch.p50_bps, branch.p90_bps)



class ReopenGapGuardTests(unittest.TestCase):
    """REOPEN_GAP_GUARD keeps the Phase 4A |p50| >= z*sigma directional gate."""

    def test_committee_tilt_cannot_bypass_the_reopen_z_gate(self) -> None:
        # Monday 05:00 UTC = 08:30 Tehran: the bazaar reopens inside every horizon.
        tick = _utc(2026, 12, 14, 5, 0)
        xau, herat, brain = _brain(tick)
        for horizon in HORIZONS:
            self.assertEqual(
                brain.horizons[horizon].tehran_market_state,
                "REOPENS_MID_HORIZON",
                horizon,
            )
            self.assertEqual(
                brain.horizons[horizon].fusion_mode, "REOPEN_GAP_GUARD", horizon
            )
        caller = _Caller(
            luna=_shift_payload(12.0),
            blind=_shift_payload(10.0),
            critic=_shift_payload(
                10.0, trap_flags=[], trap_risk_score=0.10, abstain_vote=False
            ),
            gemini=_shift_payload(14.0),
        )
        with tempfile.TemporaryDirectory() as tmp:
            synthesis = _synthesize(
                brain,
                xau=xau,
                herat=herat,
                bubble=_bubble_synthesis(),
                tick=tick,
                caller=caller,
                tmp=Path(tmp),
                force_escalation=True,
            )
        self.assertEqual(synthesis.committee_mode, "ACTIVE_COMMITTEE")
        for horizon in HORIZONS:
            verdict = synthesis.horizons[horizon]
            self.assertLessEqual(
                abs(verdict.branches["brain_final_4b"].meta["applied_shift_bps"]),
                45.0,
            )
            for branch_id in bc.COMMITTEE_BRANCH_IDS:
                branch = verdict.branches[branch_id]
                sigma = max((branch.p90_bps - branch.p10_bps) / 2.563103131, 1.0)
                if branch.decision_state == "ABSTAIN":
                    self.assertEqual(
                        branch.abstain_reason,
                        "TEHRAN_REOPENS_MID_HORIZON_GAP_RISK",
                        (horizon, branch_id),
                    )
                else:
                    self.assertGreaterEqual(
                        abs(branch.p50_bps), sigma - 1e-6, (horizon, branch_id)
                    )


class AuditRegressionTests(unittest.TestCase):
    """Regressions locked in during the Phase 4B line-by-line audit."""

    def setUp(self) -> None:
        self.tick = _utc(2026, 12, 15, 10, 0)  # Tuesday 13:30 Tehran

    def test_openrouter_receives_reasoning_effort_low(self) -> None:
        seen_kwargs: list[dict] = []

        def _capture(**kwargs):
            seen_kwargs.append(dict(kwargs))
            return _shift_payload(2.0), {"prompt_tokens": 50, "candidates_tokens": 20}, None

        xau, herat, brain = _brain(self.tick)
        with tempfile.TemporaryDirectory() as tmp:
            bc.synthesize_brain_committee_4b(
                brain_4a_synthesis=brain,
                xau_synthesis=xau,
                herat_synthesis=herat,
                bubble_synthesis=_bubble_synthesis(),
                tick_epoch=self.tick,
                eval_ledger_db_path=Path(tmp) / "missing.sqlite3",
                news_db_path=Path(tmp) / "news.sqlite3",
                openrouter_caller=_capture,
                gemini_caller=_capture,
            )
        self.assertEqual(len(seen_kwargs), 3)
        for item in seen_kwargs:
            self.assertEqual(item.get("reasoning_effort"), "low")

    def test_haiku_trap_abstain_propagates_without_gemini_and_to_no_gemini_branch(
        self,
    ) -> None:
        xau, herat, brain = _brain(self.tick)
        caller = _Caller(
            luna=_shift_payload(10.0),
            blind=_shift_payload(8.0),
            critic=_shift_payload(
                -5.0,
                trap_flags=["HERAT_BUBBLE_ABSORPTION"],
                trap_risk_score=0.85,
                abstain_vote=True,
            ),
            gemini=_shift_payload(6.0, abstain_override=False, clear_trap_abstain=True),
        )
        # Case A: Gemini blocked by budget -> final committee honours Haiku trap abstain!
        with tempfile.TemporaryDirectory() as tmp:
            blocked = _synthesize(
                brain,
                xau=xau,
                herat=herat,
                bubble=_bubble_synthesis(),
                tick=self.tick,
                caller=caller,
                tmp=Path(tmp),
                allow_gemini=False,
                gemini_fallback_reason="GEMINI_DAILY_BUDGET_REACHED",
            )
        final_blocked = blocked.horizons["60m"].branches["brain_final_4b"]
        self.assertEqual(final_blocked.decision_state, "ABSTAIN")
        self.assertEqual(final_blocked.abstain_reason, "COMMITTEE_TRAP_ABSTAIN")
        self.assertEqual(final_blocked.meta["applied_shift_bps"], 0.0)

        # Case B: Gemini runs and does NOT abstain -> no_gemini counterfactual abstains,
        # while final_4b reflects Gemini's arbitration.
        with tempfile.TemporaryDirectory() as tmp:
            arbitrated = _synthesize(
                brain,
                xau=xau,
                herat=herat,
                bubble=_bubble_synthesis(),
                tick=self.tick,
                caller=caller,
                tmp=Path(tmp),
                force_escalation=True,
            )
        no_gem = arbitrated.horizons["60m"].branches["brain_no_gemini_escalated"]
        final_arb = arbitrated.horizons["60m"].branches["brain_final_4b"]
        self.assertTrue(no_gem.available)
        self.assertEqual(no_gem.decision_state, "ABSTAIN")
        self.assertEqual(no_gem.abstain_reason, "COMMITTEE_TRAP_ABSTAIN")
        self.assertEqual(no_gem.meta["applied_shift_bps"], 0.0)
        self.assertGreater(final_arb.meta["applied_shift_bps"], 0.0)

        # Case C: When Haiku's trust weight has decayed to 0.0, Haiku cannot paralyze final_4b.
        with tempfile.TemporaryDirectory() as tmp:
            zero_haiku = bc.synthesize_brain_committee_4b(
                brain_4a_synthesis=brain,
                xau_synthesis=xau,
                herat_synthesis=herat,
                bubble_synthesis=_bubble_synthesis(),
                tick_epoch=self.tick,
                eval_ledger_db_path=Path(tmp) / "missing.sqlite3",
                news_db_path=Path(tmp) / "news.sqlite3",
                allow_gemini=False,
                gemini_fallback_reason="GEMINI_DAILY_BUDGET_REACHED",
                trust_no_gemini={
                    "trust_mode": "CALIBRATED",
                    "weights": {"luna": 0.5, "haiku": 0.0},
                },
                trust={
                    "trust_mode": "CALIBRATED",
                    "weights": {"luna": 0.5, "haiku": 0.0, "gemini": 0.0},
                },
                openrouter_caller=caller.openrouter,
                gemini_caller=caller.gemini_caller,
            )
        self.assertAlmostEqual(
            zero_haiku.horizons["60m"].branches["brain_final_4b"].meta["applied_shift_bps"],
            5.0,
            places=6,
        )

    def test_gemini_trust_window_not_starved_by_routine_luna_haiku_ticks(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ledger = Path(tmp) / "ledger.sqlite3"
            # 30 older escalated Gemini rows (10-16 days ago)
            _write_trust_ledger(
                ledger,
                origin=self.tick - 10 * 86_400,
                n_ticks=30,
                include_haiku=True,
                include_gemini=True,
            )
            # Plus 80 newer routine Luna+Haiku ticks WITHOUT Gemini (last 6 days)
            _write_trust_ledger(
                ledger,
                origin=self.tick,
                n_ticks=80,
                include_haiku=True,
                include_gemini=False,
            )
            trust = bc.compute_agent_trust_weights(
                ledger,
                origin_bar_epoch=self.tick,
                active_agents=("luna", "haiku", "gemini"),
            )
        self.assertEqual(trust["trust_mode"], "CALIBRATED")
        self.assertEqual(trust["matched_samples"]["gemini"], 30)
        self.assertEqual(trust["distinct_days"]["gemini"], 6)
        self.assertTrue(trust["agents"]["gemini"]["calibrated"])
        self.assertTrue(trust["agents"]["gemini"]["weight_zeroed"])
        self.assertEqual(trust["weights"]["gemini"], 0.0)

    def test_same_l3_catalyst_respects_cooldown_and_spanning_red_or_priced_in_ignored(
        self,
    ) -> None:
        xau, herat, brain = _brain(self.tick)
        caller = _Caller(
            luna=_shift_payload(4.0),
            blind=_shift_payload(4.0),
            critic=_shift_payload(4.0, trap_flags=[], trap_risk_score=0.1),
            gemini=_shift_payload(5.0),
        )
        # Priced-in flat L4 and routine any_spanning_red must NOT trigger L3/L4 catalyst
        priced_in = _sig(
            "iran_news_pod",
            {
                "dominant_ladder": "L4_KINETIC_CLOSURE",
                "high_impact_count": 1,
                "top_catalysts": [
                    {
                        "cluster_id": 1009,
                        "title": "Old priced-in headline",
                        "action_ladder": "L4_KINETIC_CLOSURE",
                        "event_status": "OCCURRED",
                        "tape_status": "TAPE_PRICED_IN_FLAT",
                        "age_min": 30.0,
                    }
                ],
            },
        )
        self.assertFalse(
            bc._has_fresh_l3_l4_catalyst([priced_in], {"any_spanning_red": True})
        )

        # Same L3 catalyst only bypasses cooldown ONCE; a brand new one bypasses again.
        cat1 = _l3_catalyst_signal()
        cat2 = _sig(
            "global_macro_news_pod",
            {
                "top_catalysts": [
                    {
                        "cluster_id": 2020,
                        "title": "Brand new emergency central bank action",
                        "action_ladder": "L4_KINETIC_CLOSURE",
                        "event_status": "OCCURRED",
                        "age_min": 5.0,
                    }
                ]
            },
        )
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            common = dict(
                brain_4a_synthesis=brain,
                xau_synthesis=xau,
                herat_synthesis=herat,
                bubble_synthesis=_bubble_synthesis(),
                committee_db_path=tmp_path / "committee.sqlite3",
                latest_json_path=tmp_path / "latest.json",
                news_db_path=tmp_path / "news.sqlite3",
                eval_ledger_db_path=tmp_path / "missing.sqlite3",
                openrouter_caller=caller.openrouter,
                gemini_caller=caller.gemini_caller,
            )
            r1, _ = bc.run_brain_committee_cycle(
                signals=[cat1], tick_epoch=self.tick, **common
            )
            r2, _ = bc.run_brain_committee_cycle(
                signals=[cat1], tick_epoch=self.tick + 300, **common
            )
            r3, _ = bc.run_brain_committee_cycle(
                signals=[cat2], tick_epoch=self.tick + 600, **common
            )
        self.assertEqual(r1.committee_mode, "ACTIVE_COMMITTEE")
        self.assertEqual(r2.committee_mode, "COMMITTEE_COOLDOWN")
        self.assertEqual(r3.committee_mode, "ACTIVE_COMMITTEE")
        self.assertEqual(caller.calls.count("luna"), 2)

    def test_blind_market_computes_real_bubble_and_reads_raw_orderflow_cleanly(
        self,
    ) -> None:
        _, _, brain = _brain(self.tick)
        signals = [
            _sig(
                "offer_microstructure_pod",
                {"abshodeh_log_bs_1h": 0.42, "pred_bps": 88.88},
            ),
            _sig(
                "cross_asset_leadlag_pod",
                {"usdt_irt_chg_1h_bps": 22.5, "pred_bps": -77.77},
            ),
        ]
        _, user, audit = bc.build_haiku_blind_prompt(
            {
                "market_snapshot": {
                    "origin_abshodeh_toman": ORIGIN_TOMAN,
                    "origin_herat_toman": HERAT_TOMAN,
                    "origin_xauusd": XAU_USD,
                }
            },
            signals,
            {},
            brain,
            _bubble_synthesis(),
            now_epoch=self.tick,
        )
        parsed = json.loads(user)
        obs = parsed["observed_market"]
        self.assertAlmostEqual(obs["observed_log_bubble_bps"], 45.0, delta=0.1)
        self.assertAlmostEqual(obs["abshodeh_log_bs_1h"], 0.42, places=6)
        self.assertAlmostEqual(obs["usdt_irt_chg_1h_bps"], 22.5, places=6)
        self.assertNotIn("88.88", user)
        self.assertNotIn("-77.77", user)
        self.assertTrue(audit["blind_wall_verified"])

    def test_escalation_opposing_tilts_abstain_vote_equity_shock_and_nested_horizons(
        self,
    ) -> None:
        _, _, brain = _brain(self.tick)
        escalated, reasons = bc.evaluate_escalation_triggers(
            brain,
            [],
            {"equity_regime_tag": "TECH_SHOCK_WATCH"},
            {"horizons": {"60m": {"shift_bps": 7.0}}, "escalation_recommended": True},
            {},
            {"horizons": {"60m": {"shift_bps": -7.0}}, "trap_risk_score": 0.55, "abstain_vote": True},
        )
        self.assertTrue(escalated)
        for expected in (
            "HIGH_TRAP_RISK",
            "AGENT_DISAGREEMENT",
            "HIGH_VOL_TEHRAN_ACTIVE",
            "LUNA_REQUESTED_ESCALATION",
        ):
            self.assertIn(expected, reasons)
        self.assertEqual(
            bc._payload_shift({"horizons": {"60m": {"shift_bps": 9.5}}}, "60m"), 9.5
        )


class Workstream2SafetyTests(unittest.TestCase):
    """V3.1 audit Workstream 2: zero-weight Gemini authority + pre-open guards."""

    def setUp(self) -> None:
        self.tick = _utc(2026, 12, 15, 10, 0)  # Tuesday 13:30 Tehran, all open

    def _directional_desks(self):
        xau = _desk_synthesis(
            state_attr="xau_market_state", branch_id="xau_desk_fused", p50=60.0
        )
        herat = _desk_synthesis(
            state_attr="herat_market_state",
            branch_id="herat_desk_fused",
            p50=40.0,
            shared_drivers=["ME_KINETIC_SHARED"],
        )
        brain = mb.synthesize_master_brain_4a(
            xau_synthesis=xau,
            herat_synthesis=herat,
            bubble_synthesis=_bubble_synthesis(),
            tick_epoch=self.tick,
            layer1_snapshot={"market_snapshot": {"origin_abshodeh_toman": ORIGIN_TOMAN}},
            ohlcv_db_path=None,
            eval_ledger_db_path=None,
            priors={"mc_paths": 128},
        )
        return xau, herat, brain

    def test_zero_weight_gemini_veto_cannot_block_a_call_up(self) -> None:
        xau, herat, brain = self._directional_desks()
        caller = _Caller(
            luna=_shift_payload(8.0),
            blind=_shift_payload(8.0),
            critic=_shift_payload(
                8.0, trap_flags=[], trap_risk_score=0.20, abstain_vote=False
            ),
            gemini=_shift_payload(20.0, abstain_override=True),
        )
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            synthesis = bc.synthesize_brain_committee_4b(
                brain_4a_synthesis=brain,
                xau_synthesis=xau,
                herat_synthesis=herat,
                bubble_synthesis=_bubble_synthesis(),
                tick_epoch=self.tick,
                eval_ledger_db_path=tmp_path / "missing_ledger.sqlite3",
                news_db_path=tmp_path / "news.sqlite3",
                force_escalation=True,
                trust={
                    "trust_mode": "CALIBRATED",
                    "weights": {"luna": 0.0, "haiku": 0.0, "gemini": 0.0},
                },
                trust_no_gemini={
                    "trust_mode": "CALIBRATED",
                    "weights": {"luna": 0.0, "haiku": 0.0},
                },
                openrouter_caller=caller.openrouter,
                gemini_caller=caller.gemini_caller,
            )
        # Gemini was still consulted (counterfactual scoring keeps working) ...
        self.assertIn("gemini_arbiter", caller.calls)
        for horizon in HORIZONS:
            verdict = synthesis.horizons[horizon]
            final = verdict.branches["brain_final_4b"]
            no_gemini = verdict.branches["brain_no_gemini_escalated"]
            self.assertFalse(verdict.meta["gemini_effective"], horizon)
            self.assertFalse(verdict.meta["gemini_abstain_override"], horizon)
            self.assertTrue(no_gemini.available, horizon)
            self.assertEqual(final.decision_state, "CALL_UP", horizon)
            self.assertEqual(final.decision_state, no_gemini.decision_state, horizon)
            self.assertEqual(final.p50_bps, no_gemini.p50_bps, horizon)
            self.assertEqual(final.meta["applied_shift_bps"], 0.0, horizon)
            self.assertEqual(no_gemini.meta["applied_shift_bps"], 0.0, horizon)

    def test_zero_weight_gemini_bypass_keeps_the_haiku_trap_abstain(self) -> None:
        xau, herat, brain = self._directional_desks()
        caller = _Caller(
            luna=_shift_payload(8.0),
            blind=_shift_payload(8.0),
            critic=_shift_payload(
                8.0,
                trap_flags=["HERAT_BUBBLE_ABSORPTION"],
                trap_risk_score=0.90,
                abstain_vote=True,
            ),
            gemini=_shift_payload(20.0, abstain_override=False),
        )
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            synthesis = bc.synthesize_brain_committee_4b(
                brain_4a_synthesis=brain,
                xau_synthesis=xau,
                herat_synthesis=herat,
                bubble_synthesis=_bubble_synthesis(),
                tick_epoch=self.tick,
                eval_ledger_db_path=tmp_path / "missing_ledger.sqlite3",
                news_db_path=tmp_path / "news.sqlite3",
                force_escalation=True,
                trust={
                    "trust_mode": "CALIBRATED",
                    "weights": {"luna": 0.0, "haiku": 1.0, "gemini": 0.0},
                },
                trust_no_gemini={
                    "trust_mode": "CALIBRATED",
                    "weights": {"luna": 0.0, "haiku": 1.0},
                },
                openrouter_caller=caller.openrouter,
                gemini_caller=caller.gemini_caller,
            )
        self.assertIn("gemini_arbiter", caller.calls)
        for horizon in HORIZONS:
            verdict = synthesis.horizons[horizon]
            final = verdict.branches["brain_final_4b"]
            no_gemini = verdict.branches["brain_no_gemini_escalated"]
            self.assertFalse(verdict.meta["gemini_effective"], horizon)
            self.assertTrue(verdict.meta["haiku_abstain"], horizon)
            self.assertEqual(final.decision_state, "ABSTAIN", horizon)
            self.assertEqual(final.decision_state, no_gemini.decision_state, horizon)
            self.assertEqual(final.p50_bps, no_gemini.p50_bps, horizon)
            self.assertEqual(final.meta["applied_shift_bps"], 0.0, horizon)
            self.assertEqual(final.abstain_reason, "COMMITTEE_TRAP_ABSTAIN", horizon)

    def test_pre_open_reopen_gap_never_triggers_high_vol_escalation(self) -> None:
        tick = _utc(2026, 12, 14, 5, 0)  # Monday 08:30 Tehran, pre-open
        xau, herat, brain = _brain(tick)
        for horizon in HORIZONS:
            self.assertEqual(
                brain.horizons[horizon].tehran_market_state,
                "REOPENS_MID_HORIZON",
                horizon,
            )
        escalated, reasons = bc.evaluate_escalation_triggers(
            brain, [], {}, {}, {}, {}
        )
        self.assertFalse(escalated)
        self.assertNotIn("HIGH_VOL_TEHRAN_ACTIVE", reasons)

        # A direct committee call on the same pre-open synthesis still runs:
        # the closed-market skip belongs to the cadence wrapper, not here.
        caller = _Caller(
            luna=_shift_payload(4.0),
            blind=_shift_payload(4.0),
            critic=_shift_payload(
                4.0, trap_flags=[], trap_risk_score=0.10, abstain_vote=False
            ),
            gemini=_shift_payload(5.0),
        )
        with tempfile.TemporaryDirectory() as tmp:
            synthesis = _synthesize(
                brain,
                xau=xau,
                herat=herat,
                bubble=_bubble_synthesis(),
                tick=tick,
                caller=caller,
                tmp=Path(tmp),
            )
        self.assertEqual(synthesis.committee_mode, "ACTIVE_COMMITTEE")
        self.assertNotIn("HIGH_VOL_TEHRAN_ACTIVE", synthesis.escalation_reasons)

    def test_unforced_routine_tick_skips_when_no_tehran_horizon_is_open(self) -> None:
        tick = _utc(2026, 12, 14, 5, 0)  # Monday 08:30 Tehran, pre-open
        xau, herat, brain = _brain(tick)
        caller = _Caller(
            luna=_shift_payload(4.0),
            blind=_shift_payload(4.0),
            critic=_shift_payload(
                4.0, trap_flags=[], trap_risk_score=0.10, abstain_vote=False
            ),
            gemini=_shift_payload(5.0),
        )
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            synthesis, branches = bc.run_brain_committee_cycle(
                brain_4a_synthesis=brain,
                xau_synthesis=xau,
                herat_synthesis=herat,
                bubble_synthesis=_bubble_synthesis(),
                tick_epoch=tick,
                committee_db_path=tmp_path / "committee.sqlite3",
                latest_json_path=tmp_path / "latest.json",
                news_db_path=tmp_path / "news.sqlite3",
                eval_ledger_db_path=tmp_path / "missing_ledger.sqlite3",
                openrouter_caller=caller.openrouter,
                gemini_caller=caller.gemini_caller,
            )
            self.assertTrue((tmp_path / "latest.json").exists())
        self.assertEqual(synthesis.committee_mode, "MARKET_CLOSED_SKIP")
        self.assertTrue(synthesis.meta["zero_http_calls"])
        self.assertEqual(caller.calls, [])
        self.assertEqual(len(branches), 12)

    def test_target_factor_routes_scalar_shift_and_does_not_double_subtract_priced_in(
        self,
    ) -> None:
        xau, herat, brain = self._directional_desks()
        luna_payload = _shift_payload(
            15.0,
            target_factor="HERAT",
            already_priced_bps=20.0,
            evidence_tag="IR_FX_SHOCK",
        )
        caller = _Caller(
            luna=luna_payload,
            blind=_shift_payload(0.0),
            critic=_shift_payload(
                0.0, trap_flags=[], trap_risk_score=0.10, abstain_vote=False
            ),
        )
        with tempfile.TemporaryDirectory() as tmp:
            synthesis = _synthesize(
                brain,
                xau=xau,
                herat=herat,
                bubble=_bubble_synthesis(),
                tick=self.tick,
                caller=caller,
                tmp=Path(tmp),
            )
        b_luna = synthesis.horizons["60m"].branches["brain_plus_luna"]
        self.assertEqual(b_luna.meta["factor_attribution"], "FACTOR_CHANNEL")
        self.assertEqual(b_luna.meta["target_factor"], "HERAT")
        self.assertEqual(b_luna.meta["factor_shifts_bps"]["HERAT"], 15.0)
        self.assertEqual(b_luna.meta["already_priced_bps"], 20.0)
        # Positive +15 bps Herat shift is partially absorbed by Delta B (< 15),
        # never zeroed and never flipped negative by already_priced_bps.
        self.assertGreater(b_luna.meta["effective_shift_bps"], 2.0)
        self.assertLess(b_luna.meta["effective_shift_bps"], 15.0)



