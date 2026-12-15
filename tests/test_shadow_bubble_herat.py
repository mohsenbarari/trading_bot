"""Tests for the Phase 3B Shadow Bubble & Herat challengers + weekly post-mortem."""

from __future__ import annotations

import json
import sqlite3
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

from core.market_intelligence.shadow_bubble_herat_predictor import (
    BLIND_SHADOW_CHALLENGER_MODELS,
    BLIND_SHADOW_CHALLENGER_ROLES,
    PARITY_MISMATCH_TOL_BPS,
    PARITY_MISMATCH_TOL_TOMAN,
    SHADOW_CHALLENGER_MODELS,
    SHADOW_CHALLENGER_ROLES,
    SHADOW_HORIZONS,
    _calls_today,
    _challenger_prompt,
    build_market_context,
    build_shadow_bubble_dashboard_summary,
    bubble_bps_from_prices,
    extract_layer1_abshodeh_deltas,
    init_shadow_bubble_schema,
    parity_toman,
    run_shadow_bubble_herat_cycle,
    settle_shadow_bubble_outcomes,
    verify_shadow_bubble_prediction,
)
from core.market_intelligence.weekly_post_mortem import (
    GEMINI_HYDROGEN_MODEL_ID,
    build_weekly_post_mortem_summary,
    run_weekly_post_mortem_cycle,
    should_run_post_mortem,
)

ABSHODEH = 100_000_000.0
HERAT = 290_000.0
XAUUSD = 3_700.0
MAIN_DELTA_60M = 600_000.0
MAIN_DELTA_240M = 2_400_000.0


def _utc_epoch(year: int, month: int, day: int, hour: int, minute: int = 0) -> int:
    return int(datetime(year, month, day, hour, minute, tzinfo=timezone.utc).timestamp())


def _create_mock_ohlcv_db(db_path: Path, bars: list[tuple[str, int, float]]) -> None:
    """Minimal ``rollup_bars`` fixture (5m closed bars)."""

    conn = sqlite3.connect(str(db_path))
    conn.execute(
        """
        CREATE TABLE rollup_bars (
            timeframe TEXT NOT NULL,
            series_code TEXT NOT NULL,
            bar_epoch INTEGER NOT NULL,
            open REAL, high REAL, low REAL, close REAL,
            tick_count INTEGER,
            PRIMARY KEY (timeframe, series_code, bar_epoch)
        )
        """
    )
    for series_code, bar_epoch, close in bars:
        conn.execute(
            "INSERT INTO rollup_bars VALUES ('5m', ?, ?, ?, ?, ?, ?, 10)",
            (series_code, int(bar_epoch), close, close, close, close),
        )
    conn.commit()
    conn.close()


def _scenario_pack(
    horizon: str,
    *,
    tick_epoch: int,
    minutes: int,
    main_target_delta: float,
) -> dict:
    return {
        "horizon": horizon,
        "minutes": minutes,
        "tick_epoch": tick_epoch,
        "target_epoch": tick_epoch + minutes * 60,
        "crosses_overnight": False,
        "origin_abshodeh_toman": ABSHODEH,
        "origin_parity_toman": parity_toman(XAUUSD, HERAT),
        "origin_herat_toman": HERAT,
        "origin_xauusd": XAUUSD,
        "start_bubble_bps": bubble_bps_from_prices(
            ABSHODEH, parity_toman(XAUUSD, HERAT)
        ),
        "market_regime": "CALM_RANGE",
        "conflict_state": "NEUTRAL_RANGE",
        "conflict_score": 0.0,
        "scenarios": [
            {
                "scenario_id": "SCENARIO_A_MAIN",
                "target_price_toman": ABSHODEH + main_target_delta,
                "probability": 0.55,
                "direction": "UP",
            },
            {
                "scenario_id": "SCENARIO_B_ALTERNATIVE",
                "target_price_toman": ABSHODEH + 3_000_000.0,
                "probability": 0.3,
            },
        ],
    }


def _scenarios_payload(tick_epoch: int) -> dict:
    packs = [
        _scenario_pack(
            "60m", tick_epoch=tick_epoch, minutes=60, main_target_delta=MAIN_DELTA_60M
        ),
        _scenario_pack(
            "240m",
            tick_epoch=tick_epoch,
            minutes=240,
            main_target_delta=MAIN_DELTA_240M,
        ),
    ]
    return {
        "schema_version": "pod_bus_v2",
        "tick_epoch": tick_epoch,
        "packs": packs,
        "horizons": {pack["horizon"]: pack for pack in packs},
        "market_snapshot": {
            "origin_abshodeh_toman": ABSHODEH,
            "origin_parity_toman": parity_toman(XAUUSD, HERAT),
            "origin_herat_toman": HERAT,
            "origin_xauusd": XAUUSD,
            "start_bubble_bps": bubble_bps_from_prices(
                ABSHODEH, parity_toman(XAUUSD, HERAT)
            ),
        },
        "ai_mode": "CPU_ONLY_OFFLINE",
        "ai_verified": 0,
    }


def _consistent_answer(
    *,
    bubble_delta_bps: float = 40.0,
    herat_delta_toman: float = 1_000.0,
    confidence_60m: float = 0.62,
    confidence_240m: float = 0.55,
) -> dict:
    """A parity-consistent 15-key answer for the canonical origin marks."""

    final = ABSHODEH * ((herat_delta_toman / HERAT) + (bubble_delta_bps / 10_000.0))
    direction = (
        "UP" if bubble_delta_bps > 0 else ("DOWN" if bubble_delta_bps < 0 else "FLAT")
    )
    herat_dir = (
        "UP" if herat_delta_toman > 0 else ("DOWN" if herat_delta_toman < 0 else "FLAT")
    )
    return {
        "bubble_dir_60m": direction,
        "bubble_delta_bps_60m": bubble_delta_bps,
        "herat_dir_60m": herat_dir,
        "herat_delta_toman_60m": herat_delta_toman,
        "final_abshodeh_delta_toman_60m": final,
        "confidence_60m": confidence_60m,
        "bubble_dir_240m": direction,
        "bubble_delta_bps_240m": bubble_delta_bps,
        "herat_dir_240m": herat_dir,
        "herat_delta_toman_240m": herat_delta_toman,
        "final_abshodeh_delta_toman_240m": final,
        "confidence_240m": confidence_240m,
        "key_drivers_fa": "کاهش فشار فروش و رشد دلار هرات",
        "invalidation_fa": "بازگشت حباب زیر منفی ۵۰ bps",
        "analysis_fa": "حباب داخلی با رشد دلار هرات و اونس هم‌جهت است.",
    }


def _fake_call(answer: dict, tokens: dict | None = None):
    def _call(**kwargs):
        return (
            dict(answer),
            dict(
                tokens
                or {
                    "prompt_tokens": 900,
                    "candidates_tokens": 180,
                    "thoughts_tokens": 40,
                }
            ),
            None,
        )

    return _call


def _write_env(path: Path, *, openrouter: bool = True, gemini: bool = False) -> Path:
    lines = []
    if openrouter:
        lines.append("OPENROUTER_API_KEY=test-openrouter-key")
    if gemini:
        lines.append("GEMINI_API_KEY=test-gemini-key")
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def _prediction_rows(db_path: Path) -> list[sqlite3.Row]:
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    try:
        return conn.execute(
            "SELECT * FROM shadow_bubble_predictions ORDER BY pred_id ASC"
        ).fetchall()
    finally:
        conn.close()


def _outcome_rows(db_path: Path) -> list[sqlite3.Row]:
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    try:
        return conn.execute(
            "SELECT * FROM shadow_bubble_outcomes ORDER BY outcome_id ASC"
        ).fetchall()
    finally:
        conn.close()



class ShadowParityVerificationTests(unittest.TestCase):
    """Exact parity arithmetic is the gate between trust and rejection."""

    def test_accepts_consistent_parity_and_records_mismatch(self) -> None:
        market = {
            "abshodeh_origin": ABSHODEH,
            "herat_origin": HERAT,
            "xauusd_origin": XAUUSD,
            "bubble_bps_origin": bubble_bps_from_prices(
                ABSHODEH, parity_toman(XAUUSD, HERAT)
            ),
        }
        answer = _consistent_answer()
        ok, reasons, meta = verify_shadow_bubble_prediction(answer, market)
        self.assertTrue(ok, reasons)
        self.assertEqual(reasons, [])
        self.assertEqual(meta["bubble_dir_60m"], "UP")
        self.assertAlmostEqual(meta["parity_mismatch_bps_60m"], 0.0, places=6)
        self.assertAlmostEqual(meta["parity_mismatch_bps_240m"], 0.0, places=6)
        self.assertAlmostEqual(meta["confidence_240m"], 0.55, places=6)

    def test_rejects_parity_inconsistent_absoldeh_delta(self) -> None:
        market = {"abshodeh_origin": ABSHODEH, "herat_origin": HERAT}
        answer = _consistent_answer()
        key = "final_abshodeh_delta_toman_60m"

        accepted_edge = dict(answer)
        accepted_edge[key] = answer[key] + 24_000.0
        ok, reasons, meta = verify_shadow_bubble_prediction(accepted_edge, market)
        self.assertTrue(ok, reasons)

        tolerance = max(
            PARITY_MISMATCH_TOL_TOMAN, ABSHODEH * PARITY_MISMATCH_TOL_BPS / 10_000.0
        )
        rejected = dict(answer)
        rejected[key] = answer[key] + tolerance + 26_000.0
        ok, reasons, meta = verify_shadow_bubble_prediction(rejected, market)
        self.assertFalse(ok)
        self.assertTrue(
            any(reason.startswith("parity_mismatch_60m") for reason in reasons), reasons
        )
        self.assertGreater(meta["parity_mismatch_bps_60m"], PARITY_MISMATCH_TOL_BPS)

    def test_rejects_bad_enums_bounds_and_missing_keys(self) -> None:
        market = {"abshodeh_origin": ABSHODEH, "herat_origin": HERAT}
        answer = _consistent_answer()

        bad_enum = dict(answer)
        bad_enum["bubble_dir_60m"] = "SIDEWAYS"
        ok, reasons, _meta = verify_shadow_bubble_prediction(bad_enum, market)
        self.assertFalse(ok)
        self.assertTrue(any("bubble_dir_60m" in reason for reason in reasons))

        bad_bounds = dict(answer)
        bad_bounds["bubble_delta_bps_60m"] = 250.0
        bad_bounds["herat_delta_toman_60m"] = 20_000.0
        bad_bounds["confidence_240m"] = 1.4
        ok, reasons, _meta = verify_shadow_bubble_prediction(bad_bounds, market)
        self.assertFalse(ok)
        self.assertTrue(any("bubble_delta_bps_60m" in r for r in reasons))
        self.assertTrue(any("herat_delta_toman_60m" in r for r in reasons))
        self.assertTrue(any("confidence_240m" in r for r in reasons))

        missing = dict(answer)
        missing.pop("analysis_fa")
        ok, reasons, _meta = verify_shadow_bubble_prediction(missing, market)
        self.assertFalse(ok)
        self.assertTrue(any("missing_keys" in reason for reason in reasons))

        ok, reasons, _meta = verify_shadow_bubble_prediction("not-a-mapping", market)
        self.assertFalse(ok)
        self.assertEqual(reasons, ["decoded: not a JSON object"])

    def test_backfills_only_missing_confidence_240m(self) -> None:
        market = {"abshodeh_origin": ABSHODEH, "herat_origin": HERAT}
        answer = _consistent_answer(confidence_60m=0.62)
        answer.pop("confidence_240m")

        ok, reasons, meta = verify_shadow_bubble_prediction(answer, market)
        self.assertTrue(ok, reasons)
        self.assertEqual(reasons, [])
        self.assertEqual(meta["confidence_240m"], round(0.62 * 0.90, 3))
        self.assertIs(meta["confidence_backfilled"], True)
        self.assertAlmostEqual(meta["parity_mismatch_bps_240m"], 0.0, places=6)

        # Symmetric: only confidence_60m missing is backfilled from 240m.
        mirrored = _consistent_answer(confidence_240m=0.55)
        mirrored.pop("confidence_60m")
        ok, reasons, meta = verify_shadow_bubble_prediction(mirrored, market)
        self.assertTrue(ok, reasons)
        self.assertEqual(meta["confidence_60m"], round(0.55, 3))
        self.assertIs(meta["confidence_backfilled"], True)

    def test_still_rejects_other_missing_keys_and_dual_confidence_gap(self) -> None:
        market = {"abshodeh_origin": ABSHODEH, "herat_origin": HERAT}

        both_conf = _consistent_answer()
        both_conf.pop("confidence_60m")
        both_conf.pop("confidence_240m")
        ok, reasons, meta = verify_shadow_bubble_prediction(both_conf, market)
        self.assertFalse(ok)
        self.assertTrue(any("missing_keys" in reason for reason in reasons), reasons)
        self.assertTrue(
            any("confidence_60m" in reason for reason in reasons) and
            any("confidence_240m" in reason for reason in reasons),
            reasons,
        )
        self.assertNotIn("confidence_backfilled", meta)

        non_conf = _consistent_answer()
        non_conf.pop("herat_delta_toman_240m")
        ok, reasons, _meta = verify_shadow_bubble_prediction(non_conf, market)
        self.assertFalse(ok)
        self.assertTrue(
            any(
                reason.startswith("missing_keys")
                and "herat_delta_toman_240m" in reason
                for reason in reasons
            ),
            reasons,
        )

        invalid_survivor = _consistent_answer()
        invalid_survivor["confidence_60m"] = 1.4
        invalid_survivor.pop("confidence_240m")
        ok, reasons, meta = verify_shadow_bubble_prediction(invalid_survivor, market)
        self.assertFalse(ok)
        self.assertNotIn("confidence_backfilled", meta)
        self.assertTrue(any("confidence_60m" in reason for reason in reasons), reasons)

    def test_layer1_baseline_extraction_and_market_context(self) -> None:
        tick = _utc_epoch(2026, 12, 16, 8, 0)
        payload = _scenarios_payload(tick)
        deltas = extract_layer1_abshodeh_deltas(payload)
        self.assertAlmostEqual(deltas["60m"], MAIN_DELTA_60M, places=2)
        self.assertAlmostEqual(deltas["240m"], MAIN_DELTA_240M, places=2)

        context = build_market_context(payload, as_of_epoch=tick)
        self.assertAlmostEqual(context["abshodeh_origin"], ABSHODEH, places=2)
        self.assertAlmostEqual(context["herat_origin"], HERAT, places=2)
        self.assertAlmostEqual(context["xauusd_origin"], XAUUSD, places=2)
        self.assertEqual(context["market_regime"], "CALM_RANGE")
        self.assertAlmostEqual(
            context["layer1_abshodeh_delta_60m"], MAIN_DELTA_60M, places=2
        )
        # Fails open to ``None`` when the payload has no main scenario.
        self.assertEqual(
            extract_layer1_abshodeh_deltas({"packs": [{"horizon": "60m"}]}),
            {"60m": None, "240m": None},
        )



class ShadowSettlementTests(unittest.TestCase):
    """Causal closed-bar settlement, overnight skip and challenger scorecard."""

    def test_causal_ohlcv_settlement_60m_and_240m(self) -> None:
        t0 = _utc_epoch(2026, 12, 16, 8, 0)  # 11:30 Tehran -> open
        target_60m = (100_900_000.0, 291_000.0, 3_710.0)
        target_240m = (101_800_000.0, 292_000.0, 3_720.0)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ohlcv = root / "ohlcv.sqlite3"
            _create_mock_ohlcv_db(
                ohlcv,
                [
                    ("ABSHODEH_PAPER_TOMORROW", t0 - 300, ABSHODEH),
                    ("HERAT_PAPER_TOMORROW", t0 - 300, HERAT),
                    ("XAUUSD", t0 - 300, XAUUSD),
                    ("ABSHODEH_PAPER_TOMORROW", t0 + 3_300, target_60m[0]),
                    ("HERAT_PAPER_TOMORROW", t0 + 3_300, target_60m[1]),
                    ("XAUUSD", t0 + 3_300, target_60m[2]),
                    ("ABSHODEH_PAPER_TOMORROW", t0 + 14_100, target_240m[0]),
                    ("HERAT_PAPER_TOMORROW", t0 + 14_100, target_240m[1]),
                    ("XAUUSD", t0 + 14_100, target_240m[2]),
                ],
            )
            db = root / "shadow.sqlite3"
            news_db = root / "news_intel.sqlite3"
            env = _write_env(root / "env")
            dash = run_shadow_bubble_herat_cycle(
                _scenarios_payload(t0),
                db_path=db,
                latest_json_path=root / "latest.json",
                news_db_path=news_db,
                ohlcv_db_path=ohlcv,
                env_path=env,
                now_epoch=t0,
                force=True,
                call_fn=_fake_call(_consistent_answer()),
            )
            self.assertEqual(
                {
                    role: block["status"]
                    for role, block in dash["last_cycle"]["challengers"].items()
                },
                {
                    "claude_haiku": "VERIFIED",
                    "gpt_luna": "VERIFIED",
                    "deepseek_v41_flash": "VERIFIED",
                },
            )
            predictions = _prediction_rows(db)
            self.assertEqual(len(predictions), 3)
            self.assertAlmostEqual(
                float(predictions[0]["abshodeh_origin"]), ABSHODEH, places=2
            )
            self.assertAlmostEqual(
                float(predictions[0]["layer1_abshodeh_delta_60m"]),
                MAIN_DELTA_60M,
                places=2,
            )
            self.assertAlmostEqual(
                float(predictions[0]["parity_mismatch_bps_60m"]), 0.0, places=6
            )

            # A 60m horizon must not settle before its closed bar exists.
            self.assertEqual(
                settle_shadow_bubble_outcomes(
                    db, ohlcv_db_path=ohlcv, now_epoch=t0 + 3_200
                ),
                0,
            )
            self.assertEqual(
                settle_shadow_bubble_outcomes(
                    db, ohlcv_db_path=ohlcv, now_epoch=t0 + 15_000
                ),
                6,
            )

            origin_bubble = bubble_bps_from_prices(
                ABSHODEH, parity_toman(XAUUSD, HERAT)
            )
            rows = _outcome_rows(db)
            by_horizon: dict[str, list[sqlite3.Row]] = {}
            for row in rows:
                by_horizon.setdefault(str(row["horizon_label"]), []).append(row)
            for label, target in (("60m", target_60m), ("240m", target_240m)):
                expected_bubble = round(
                    bubble_bps_from_prices(
                        target[0], parity_toman(target[2], target[1])
                    )
                    - origin_bubble,
                    3,
                )
                self.assertGreater(expected_bubble, 0.0)
                self.assertEqual(len(by_horizon[label]), 3)
                for row in by_horizon[label]:
                    self.assertEqual(str(row["status"]), "SETTLED")
                    self.assertAlmostEqual(
                        float(row["origin_abshodeh"]), ABSHODEH, places=2
                    )
                    self.assertAlmostEqual(float(row["origin_herat"]), HERAT, places=2)
                    self.assertAlmostEqual(float(row["origin_xauusd"]), XAUUSD, places=2)
                    self.assertAlmostEqual(
                        float(row["target_abshodeh"]), target[0], places=2
                    )
                    self.assertAlmostEqual(
                        float(row["actual_bubble_delta_bps"]),
                        expected_bubble,
                        places=3,
                    )
                    self.assertAlmostEqual(
                        float(row["actual_herat_delta_toman"]),
                        round(target[1] - HERAT, 2),
                        places=2,
                    )
                    self.assertAlmostEqual(
                        float(row["actual_abshodeh_delta_toman"]),
                        round(target[0] - ABSHODEH, 2),
                        places=2,
                    )
                    # The model said UP and the bubble, Herat and Abshodeh all rose.
                    self.assertEqual(int(row["bubble_dir_hit"]), 1)
                    self.assertEqual(int(row["herat_dir_hit"]), 1)
                    self.assertEqual(int(row["abshodeh_dir_hit"]), 1)
                    self.assertGreater(float(row["bubble_abs_err_bps"]), 0.0)
                    # 60m beats the Layer-1 baseline, 240m does not.
                    expected_beat = 1 if label == "60m" else 0
                    self.assertEqual(int(row["beat_layer1_abshodeh"]), expected_beat)


    def test_overnight_horizon_marked_market_closed(self) -> None:
        # 18:00 UTC == 21:30 Tehran: open now, but every horizon crosses the close.
        t0 = _utc_epoch(2026, 12, 16, 18, 0)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ohlcv = root / "ohlcv.sqlite3"
            _create_mock_ohlcv_db(ohlcv, [])
            db = root / "shadow.sqlite3"
            dash = run_shadow_bubble_herat_cycle(
                _scenarios_payload(t0),
                db_path=db,
                latest_json_path=root / "latest.json",
                news_db_path=root / "news.sqlite3",
                ohlcv_db_path=ohlcv,
                env_path=_write_env(root / "env"),
                now_epoch=t0,
                force=True,
                call_fn=_fake_call(_consistent_answer()),
            )
            self.assertTrue(dash["last_cycle"]["tehran_open"])
            self.assertEqual(
                settle_shadow_bubble_outcomes(
                    db, ohlcv_db_path=ohlcv, now_epoch=t0 + 15_000
                ),
                6,
            )
            rows = _outcome_rows(db)
            self.assertEqual(len(rows), 6)
            for row in rows:
                self.assertEqual(str(row["status"]), "MARKET_CLOSED")
                self.assertIsNotNone(row["settled_epoch"])
                self.assertIsNone(row["actual_bubble_delta_bps"])
                self.assertIsNone(row["bubble_dir_hit"])

    def test_tehran_hours_cooldown_gating(self) -> None:
        closed_epoch = _utc_epoch(2026, 12, 16, 0, 0)  # 03:30 Tehran -> closed
        open_epoch = _utc_epoch(2026, 12, 16, 8, 0)  # 11:30 Tehran -> open
        calls: list[str] = []

        def counting_call(**kwargs):
            calls.append(str(kwargs.get("model_id")))
            return _fake_call(_consistent_answer())(**kwargs)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ohlcv = root / "ohlcv.sqlite3"
            _create_mock_ohlcv_db(ohlcv, [])
            db = root / "shadow.sqlite3"
            kwargs = {
                "db_path": db,
                "latest_json_path": root / "latest.json",
                "news_db_path": root / "news.sqlite3",
                "ohlcv_db_path": ohlcv,
                "env_path": _write_env(root / "env"),
                "call_fn": counting_call,
            }
            closed_dash = run_shadow_bubble_herat_cycle(
                _scenarios_payload(closed_epoch), now_epoch=closed_epoch, **kwargs
            )
            self.assertFalse(closed_dash["last_cycle"]["due"])
            self.assertEqual(
                closed_dash["last_cycle"]["trigger_reason"], "TEHRAN_CLOSED"
            )
            self.assertEqual(
                {
                    block["status"]
                    for block in closed_dash["last_cycle"]["challengers"].values()
                },
                {"SKIPPED_NOT_DUE"},
            )
            self.assertEqual(calls, [])
            self.assertEqual(_prediction_rows(db), [])

            first = run_shadow_bubble_herat_cycle(
                _scenarios_payload(open_epoch), now_epoch=open_epoch, **kwargs
            )
            self.assertTrue(first["last_cycle"]["due"])
            self.assertEqual(first["last_cycle"]["trigger_reason"], "SCHEDULED")
            self.assertEqual(len(calls), 3)
            self.assertEqual(len(_prediction_rows(db)), 3)

            cooled = run_shadow_bubble_herat_cycle(
                _scenarios_payload(open_epoch), now_epoch=open_epoch + 60, **kwargs
            )
            self.assertFalse(cooled["last_cycle"]["due"])
            self.assertTrue(
                str(cooled["last_cycle"]["trigger_reason"]).startswith("COOLDOWN:")
            )
            self.assertEqual(len(calls), 3)
            self.assertEqual(len(_prediction_rows(db)), 3)

            forced = run_shadow_bubble_herat_cycle(
                _scenarios_payload(open_epoch),
                now_epoch=open_epoch + 60,
                force=True,
                **kwargs,
            )
            self.assertEqual(forced["last_cycle"]["trigger_reason"], "FORCED")
            self.assertEqual(len(calls), 6)
            self.assertEqual(len(_prediction_rows(db)), 6)

            later = run_shadow_bubble_herat_cycle(
                _scenarios_payload(open_epoch), now_epoch=open_epoch + 7_200, **kwargs
            )
            self.assertTrue(later["last_cycle"]["due"])
            self.assertEqual(later["last_cycle"]["trigger_reason"], "SCHEDULED")
            self.assertEqual(len(_prediction_rows(db)), 9)

    def test_missing_api_key_skips_without_rows(self) -> None:
        open_epoch = _utc_epoch(2026, 12, 16, 8, 0)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ohlcv = root / "ohlcv.sqlite3"
            _create_mock_ohlcv_db(ohlcv, [])
            db = root / "shadow.sqlite3"
            dash = run_shadow_bubble_herat_cycle(
                _scenarios_payload(open_epoch),
                db_path=db,
                latest_json_path=root / "latest.json",
                news_db_path=root / "news.sqlite3",
                ohlcv_db_path=ohlcv,
                env_path=_write_env(root / "env", openrouter=False),
                now_epoch=open_epoch,
                force=True,
                call_fn=_fake_call(_consistent_answer()),
            )
            self.assertEqual(
                {
                    block["status"]
                    for block in dash["last_cycle"]["challengers"].values()
                },
                {"SKIPPED_NO_API_KEY"},
            )
            self.assertEqual(_prediction_rows(db), [])



class ShadowScorecardTests(unittest.TestCase):
    """Dual-challenger scorecard: claude_haiku vs gpt_luna vs the Layer-1 baseline."""

    def test_dual_challenger_scorecard_vs_layer1(self) -> None:
        t0 = _utc_epoch(2026, 12, 16, 8, 0)
        tokens = {"prompt_tokens": 700, "candidates_tokens": 120, "thoughts_tokens": 20}

        def call(**kwargs):
            if "claude" in str(kwargs.get("model_id")):
                return (dict(_consistent_answer()), dict(tokens), None)
            wrong = _consistent_answer(bubble_delta_bps=-100.0, herat_delta_toman=-5_000.0)
            return (wrong, dict(tokens), None)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ohlcv = root / "ohlcv.sqlite3"
            _create_mock_ohlcv_db(
                ohlcv,
                [
                    ("ABSHODEH_PAPER_TOMORROW", t0 - 300, ABSHODEH),
                    ("HERAT_PAPER_TOMORROW", t0 - 300, HERAT),
                    ("XAUUSD", t0 - 300, XAUUSD),
                    ("ABSHODEH_PAPER_TOMORROW", t0 + 3_300, 100_900_000.0),
                    ("HERAT_PAPER_TOMORROW", t0 + 3_300, 291_000.0),
                    ("XAUUSD", t0 + 3_300, 3_710.0),
                    ("ABSHODEH_PAPER_TOMORROW", t0 + 14_100, 101_800_000.0),
                    ("HERAT_PAPER_TOMORROW", t0 + 14_100, 292_000.0),
                    ("XAUUSD", t0 + 14_100, 3_720.0),
                ],
            )
            db = root / "shadow.sqlite3"
            news_db = root / "news_intel.sqlite3"
            payload = _scenarios_payload(t0)
            frozen = json.dumps(payload, sort_keys=True, ensure_ascii=False)
            run_shadow_bubble_herat_cycle(
                payload,
                db_path=db,
                latest_json_path=root / "latest.json",
                news_db_path=news_db,
                ohlcv_db_path=ohlcv,
                env_path=_write_env(root / "env"),
                now_epoch=t0,
                force=True,
                call_fn=call,
            )
            # Non-binding guarantee: the Layer-1 payload is byte-identical.
            self.assertEqual(
                json.dumps(payload, sort_keys=True, ensure_ascii=False), frozen
            )

            from core.market_intelligence.news_intel import NewsIntelStore

            store = NewsIntelStore(news_db)
            for model_id in (
                "anthropic/claude-haiku-5.5",
                "openai/gpt-6-luna",
                "deepseek/deepseek-v4.1-flash-1214",
            ):
                self.assertEqual(
                    store.get_budget_status(now_epoch=t0, model_id=model_id)[
                        "calls_today"
                    ],
                    1,
                )

            self.assertEqual(
                settle_shadow_bubble_outcomes(
                    db, ohlcv_db_path=ohlcv, now_epoch=t0 + 15_000
                ),
                6,
            )
            summary = build_shadow_bubble_dashboard_summary(
                db, as_of_epoch=t0 + 15_000
            )
            self.assertTrue(summary["available"])
            self.assertIsNotNone(summary["last_run_utc"])
            for role in ("claude_haiku", "gpt_luna", "deepseek_v41_flash"):
                latest = summary["latest_by_role"][role]
                self.assertEqual(latest["status"], "VERIFIED")
            self.assertAlmostEqual(
                float(summary["latest_by_role"]["claude_haiku"]["bubble_delta_bps_60m"]),
                40.0,
            )
            self.assertAlmostEqual(
                float(summary["latest_by_role"]["gpt_luna"]["bubble_delta_bps_60m"]),
                -100.0,
            )
            self.assertAlmostEqual(
                float(summary["latest_by_role"]["deepseek_v41_flash"]["bubble_delta_bps_60m"]),
                -100.0,
            )
            self.assertEqual(len(summary["recent_history"]), 3)

            scorecard = {
                (row["role"], row["horizon_label"]): row
                for row in summary["scorecard"]
            }
            self.assertEqual(
                set(scorecard),
                {
                    ("claude_haiku", "60m"),
                    ("claude_haiku", "240m"),
                    ("gpt_luna", "60m"),
                    ("gpt_luna", "240m"),
                    ("deepseek_v41_flash", "60m"),
                    ("deepseek_v41_flash", "240m"),
                },
            )
            for row in scorecard.values():
                self.assertEqual(row["total"], 1)
                self.assertEqual(row["settled"], 1)
                self.assertEqual(row["closed_skipped"], 0)
                self.assertEqual(row["bubble_dir_hit_pct"], 100.0 if row["role"] == "claude_haiku" else 0.0)

            self.assertAlmostEqual(
                scorecard[("claude_haiku", "60m")]["mean_layer1_err_toman"],
                300_000.0,
                delta=1.0,
            )
            self.assertAlmostEqual(
                scorecard[("claude_haiku", "240m")]["mean_layer1_err_toman"],
                600_000.0,
                delta=1.0,
            )
            self.assertEqual(
                scorecard[("claude_haiku", "60m")]["beat_layer1_pct"], 100.0
            )
            self.assertEqual(scorecard[("claude_haiku", "240m")]["beat_layer1_pct"], 0.0)
            self.assertEqual(scorecard[("gpt_luna", "60m")]["beat_layer1_pct"], 0.0)
            self.assertGreater(
                scorecard[("gpt_luna", "60m")]["mean_abshodeh_err_toman"],
                scorecard[("claude_haiku", "60m")]["mean_abshodeh_err_toman"],
            )




class WeeklyPostMortemTests(unittest.TestCase):
    """Dry/mocked weekly post-mortem cycles, cooldown and budget gating."""

    def _fake_postmortem(self, calls: list[dict]):
        def _call(**kwargs):
            calls.append(dict(kwargs))
            return (
                {
                    "headline_fa": "هفتهٔ پرنوسان با خطای جهت در افق ۲۴۰ دقیقه",
                    "top_failure_patterns": ["خطای جهت در افق ۲۴۰ دقیقه"],
                    "bubble_herat_challenger_verdict_fa": "چلنجر سایه در ۶۰ دقیقه بهتر از لایه ۱ بود",
                    "xau_strategist_diagnosis_fa": "تأخیر واکنش اونس به داده‌های کلان",
                    "calibration_actions": ["کاهش وزن پاد حباب در رژیم پرنوسان"],
                },
                {"prompt_tokens": 1_200, "candidates_tokens": 260, "thoughts_tokens": 90},
                None,
            )

        return _call

    def test_dry_run_without_key_skips_and_keeps_cycle_due(self) -> None:
        t0 = _utc_epoch(2026, 12, 16, 12, 0)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            news_db = root / "news_intel.sqlite3"
            latest_json = root / "weekly_post_mortem_latest.json"
            summary = run_weekly_post_mortem_cycle(
                news_db_path=news_db,
                scenario_db_path=root / "missing_scenario.sqlite3",
                shadow_db_path=root / "missing_shadow.sqlite3",
                latest_json_path=latest_json,
                env_path=_write_env(root / "env", openrouter=False),
                now_epoch=t0,
                call_fn=self._fake_postmortem([]),
            )
            self.assertEqual(summary["last_cycle"]["status"], "SKIPPED_NO_API_KEY")
            self.assertTrue(summary["last_cycle"]["due"])
            self.assertFalse(summary["available"])
            self.assertEqual(summary["recent_reports"], [])
            self.assertTrue(latest_json.exists())
            # Nothing was stored, so the report is still owed.
            self.assertEqual(
                should_run_post_mortem(news_db, now_epoch=t0),
                (True, "SCHEDULED_FIRST_RUN"),
            )

    def test_mocked_cycle_stores_report_and_enforces_weekly_cooldown(self) -> None:
        t0 = _utc_epoch(2026, 12, 16, 12, 0)
        calls: list[dict] = []
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            news_db = root / "news_intel.sqlite3"
            latest_json = root / "weekly_post_mortem_latest.json"
            env = _write_env(root / "env", openrouter=False, gemini=True)
            summary = run_weekly_post_mortem_cycle(
                news_db_path=news_db,
                scenario_db_path=root / "missing_scenario.sqlite3",
                shadow_db_path=root / "missing_shadow.sqlite3",
                latest_json_path=latest_json,
                env_path=env,
                now_epoch=t0,
                call_fn=self._fake_postmortem(calls),
            )
            self.assertEqual(summary["last_cycle"]["status"], "OK")
            self.assertEqual(summary["last_cycle"]["report_id"], 1)
            self.assertEqual(len(calls), 1)
            self.assertEqual(calls[0]["thinking_level"], "low")
            self.assertEqual(calls[0]["max_output_tokens"], 2_048)
            self.assertEqual(calls[0]["model_id"], GEMINI_HYDROGEN_MODEL_ID)
            self.assertIn(
                "shadow_bubble_herat", json.loads(calls[0]["user_content"])
            )

            self.assertTrue(summary["available"])
            self.assertEqual(
                summary["headline_fa"], "هفتهٔ پرنوسان با خطای جهت در افق ۲۴۰ دقیقه"
            )
            self.assertEqual(summary["top_failure_patterns"], ["خطای جهت در افق ۲۴۰ دقیقه"])
            self.assertEqual(
                summary["calibration_actions"], ["کاهش وزن پاد حباب در رژیم پرنوسان"]
            )
            self.assertIn("window", summary["summary_metrics"])
            self.assertTrue(latest_json.exists())
            stored = json.loads(latest_json.read_text(encoding="utf-8"))
            self.assertEqual(stored["last_cycle"]["status"], "OK")

            conn = sqlite3.connect(str(news_db))
            conn.row_factory = sqlite3.Row
            try:
                rows = conn.execute("SELECT * FROM weekly_post_mortems").fetchall()
            finally:
                conn.close()
            self.assertEqual(len(rows), 1)
            self.assertEqual(str(rows[0]["model_id"]), GEMINI_HYDROGEN_MODEL_ID)
            self.assertEqual(str(rows[0]["status"]), "OK")
            self.assertEqual(
                json.loads(str(rows[0]["top_failure_patterns_json"])),
                ["خطای جهت در افق ۲۴۰ دقیقه"],
            )
            metrics = json.loads(str(rows[0]["summary_metrics_json"]))
            self.assertEqual(
                sorted(metrics.keys()),
                ["scenarios", "shadow_bubble_herat", "window", "xau_strategist"],
            )

            from core.market_intelligence.news_intel import NewsIntelStore

            self.assertEqual(
                NewsIntelStore(news_db).get_budget_status(
                    now_epoch=t0, model_id=GEMINI_HYDROGEN_MODEL_ID
                )["calls_today"],
                1,
            )

            cooled = run_weekly_post_mortem_cycle(
                news_db_path=news_db,
                scenario_db_path=root / "missing_scenario.sqlite3",
                shadow_db_path=root / "missing_shadow.sqlite3",
                latest_json_path=latest_json,
                env_path=env,
                now_epoch=t0 + 3_600,
                call_fn=self._fake_postmortem(calls),
            )
            self.assertFalse(cooled["last_cycle"]["due"])
            self.assertEqual(cooled["last_cycle"]["status"], "SKIPPED:COOLDOWN:3600")
            self.assertEqual(len(calls), 1)

            weekly = run_weekly_post_mortem_cycle(
                news_db_path=news_db,
                scenario_db_path=root / "missing_scenario.sqlite3",
                shadow_db_path=root / "missing_shadow.sqlite3",
                latest_json_path=latest_json,
                env_path=env,
                now_epoch=t0 + 8 * 86_400,
                call_fn=self._fake_postmortem(calls),
            )
            self.assertTrue(weekly["last_cycle"]["due"])
            self.assertEqual(weekly["last_cycle"]["status"], "OK")
            self.assertEqual(len(calls), 2)
            self.assertEqual(len(weekly["recent_reports"]), 2)
            latest_after = build_weekly_post_mortem_summary(
                news_db, as_of_epoch=t0 + 8 * 86_400
            )
            self.assertIsNotNone(latest_after["last_run_utc"])


    def test_budget_exhausted_skips_routine_but_force_runs(self) -> None:
        from core.market_intelligence.news_intel import NewsIntelStore

        t0 = _utc_epoch(2026, 12, 16, 12, 0)
        calls: list[dict] = []
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            news_db = root / "news_intel.sqlite3"
            env = _write_env(root / "env", openrouter=False, gemini=True)
            NewsIntelStore(news_db).record_api_usage(
                now_epoch=t0,
                cluster_count=1,
                prompt_tokens=1_000_000,
                candidates_tokens=0,
                thoughts_tokens=0,
                latency_ms=10,
                status="OK",
                model_id=GEMINI_HYDROGEN_MODEL_ID,
            )
            skipped = run_weekly_post_mortem_cycle(
                news_db_path=news_db,
                scenario_db_path=root / "missing_scenario.sqlite3",
                shadow_db_path=root / "missing_shadow.sqlite3",
                latest_json_path=root / "pm.json",
                env_path=env,
                now_epoch=t0,
                call_fn=self._fake_postmortem(calls),
            )
            self.assertFalse(skipped["last_cycle"]["due"])
            self.assertEqual(
                skipped["last_cycle"]["trigger_reason"],
                "GEMINI_DAILY_BUDGET_REACHED",
            )
            self.assertEqual(calls, [])

            forced = run_weekly_post_mortem_cycle(
                news_db_path=news_db,
                scenario_db_path=root / "missing_scenario.sqlite3",
                shadow_db_path=root / "missing_shadow.sqlite3",
                latest_json_path=root / "pm.json",
                env_path=env,
                now_epoch=t0,
                force=True,
                call_fn=self._fake_postmortem(calls),
            )
            self.assertTrue(forced["last_cycle"]["due"])
            self.assertEqual(forced["last_cycle"]["status"], "OK")
            self.assertEqual(len(calls), 1)


class ShadowCycleGuardTests(unittest.TestCase):
    """Daily-cap enforcement and parity-rejection bookkeeping."""

    def test_daily_cap_and_parity_rejection_statuses(self) -> None:
        open_epoch = _utc_epoch(2026, 12, 16, 8, 0)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ohlcv = root / "ohlcv.sqlite3"
            _create_mock_ohlcv_db(ohlcv, [])
            db = root / "shadow.sqlite3"
            kwargs = {
                "db_path": db,
                "latest_json_path": root / "latest.json",
                "news_db_path": root / "news.sqlite3",
                "ohlcv_db_path": ohlcv,
                "env_path": _write_env(root / "env"),
            }
            first = run_shadow_bubble_herat_cycle(
                _scenarios_payload(open_epoch),
                now_epoch=open_epoch,
                force=True,
                daily_cap=1,
                call_fn=_fake_call(_consistent_answer()),
                **kwargs,
            )
            self.assertTrue(
                all(
                    block["status"] == "VERIFIED"
                    for block in first["last_cycle"]["challengers"].values()
                )
            )
            capped = run_shadow_bubble_herat_cycle(
                _scenarios_payload(open_epoch),
                now_epoch=open_epoch + 60,
                force=True,
                daily_cap=1,
                call_fn=_fake_call(_consistent_answer()),
                **kwargs,
            )
            self.assertEqual(
                {
                    block["status"]
                    for block in capped["last_cycle"]["challengers"].values()
                },
                {"SKIPPED_DAILY_CAP"},
            )
            self.assertEqual(len(_prediction_rows(db)), 3)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ohlcv = root / "ohlcv.sqlite3"
            _create_mock_ohlcv_db(ohlcv, [])
            db = root / "shadow.sqlite3"
            bad = _consistent_answer()
            bad["final_abshodeh_delta_toman_60m"] = 9_000_000.0
            dash = run_shadow_bubble_herat_cycle(
                _scenarios_payload(open_epoch),
                db_path=db,
                latest_json_path=root / "latest.json",
                news_db_path=root / "news.sqlite3",
                ohlcv_db_path=ohlcv,
                env_path=_write_env(root / "env"),
                now_epoch=open_epoch,
                force=True,
                call_fn=_fake_call(bad),
            )
            self.assertEqual(
                {
                    block["status"]
                    for block in dash["last_cycle"]["challengers"].values()
                },
                {"REJECTED_PARITY"},
            )
            rows = _prediction_rows(db)
            self.assertEqual(len(rows), 3)
            for row in rows:
                self.assertEqual(str(row["status"]), "REJECTED_PARITY")
                self.assertIn("parity_mismatch_60m", str(row["error_text"]))
            self.assertEqual(_outcome_rows(db), [])
            self.assertIsNone(dash["latest_by_role"]["claude_haiku"])


class BlindChallengerTests(unittest.TestCase):
    """Blind independent mode: no Layer-1 anchor in the prompt, own daily cap."""

    def test_blind_prompt_omits_layer1_anchor_and_targets(self) -> None:
        t0 = _utc_epoch(2026, 12, 16, 8, 0)
        market = build_market_context(_scenarios_payload(t0), as_of_epoch=t0)
        normal_system, normal_user = _challenger_prompt(market)
        blind_system, blind_user = _challenger_prompt(market, blind=True)
        normal_payload = json.loads(normal_user)
        blind_payload = json.loads(blind_user)
        self.assertIn("layer1_baseline_abshodeh_delta_toman", normal_payload)
        self.assertIn("horizon_targets", normal_payload)
        self.assertNotIn("layer1_baseline_abshodeh_delta_toman", blind_payload)
        self.assertNotIn("horizon_targets", blind_payload)
        self.assertIn("BLIND INDEPENDENT MODE", blind_system)
        self.assertNotIn("BLIND INDEPENDENT MODE", normal_system)
        self.assertEqual(blind_payload["market"], normal_payload["market"])
        self.assertEqual(
            blind_payload["horizons_sec"], normal_payload["horizons_sec"]
        )

    def test_blind_cycle_runs_three_roles_with_independent_caps(self) -> None:
        open_epoch = _utc_epoch(2026, 12, 16, 8, 0)
        calls: list[dict] = []

        def counting_call(**kwargs):
            calls.append(dict(kwargs))
            return _fake_call(_consistent_answer())(**kwargs)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ohlcv = root / "ohlcv.sqlite3"
            _create_mock_ohlcv_db(ohlcv, [])
            db = root / "shadow.sqlite3"
            kwargs = {
                "db_path": db,
                "latest_json_path": root / "latest.json",
                "news_db_path": root / "news.sqlite3",
                "ohlcv_db_path": ohlcv,
                "env_path": _write_env(root / "env"),
                "call_fn": counting_call,
            }
            first = run_shadow_bubble_herat_cycle(
                _scenarios_payload(open_epoch),
                now_epoch=open_epoch,
                force=True,
                include_blind=True,
                daily_cap=2,
                **kwargs,
            )
            self.assertEqual(len(calls), 5)
            self.assertEqual(
                set(first["last_cycle"]["challengers"].keys()),
                {
                    "claude_haiku",
                    "gpt_luna",
                    "deepseek_v41_flash",
                    "claude_haiku_blind",
                    "deepseek_v41_flash_blind",
                },
            )
            blind_calls = [
                call
                for call in calls
                if "BLIND INDEPENDENT MODE" in str(call.get("system_prompt"))
            ]
            self.assertEqual(len(blind_calls), 2)
            self.assertEqual(
                {c["model_id"] for c in blind_calls},
                set(dict(BLIND_SHADOW_CHALLENGER_MODELS).values()),
            )
            for call in calls:
                payload = json.loads(call["user_content"])
                if "BLIND INDEPENDENT MODE" in str(call.get("system_prompt")):
                    self.assertNotIn(
                        "layer1_baseline_abshodeh_delta_toman", payload
                    )
                    self.assertNotIn("horizon_targets", payload)
                else:
                    self.assertIn(
                        "layer1_baseline_abshodeh_delta_toman", payload
                    )
            self.assertIsNotNone(first["latest_by_role"]["claude_haiku_blind"])
            self.assertIsNotNone(first["latest_by_role"]["deepseek_v41_flash_blind"])
            score_roles = {row["role"] for row in first["scorecard"]}
            self.assertIn("claude_haiku_blind", score_roles)
            self.assertIn("deepseek_v41_flash_blind", score_roles)
            self.assertIn(
                {
                    "role": "claude_haiku_blind",
                    "model_id": "anthropic/claude-haiku-5.5",
                },
                first["challengers"],
            )
            self.assertIn(
                {
                    "role": "deepseek_v41_flash_blind",
                    "model_id": "deepseek/deepseek-v4.1-flash-1214",
                },
                first["challengers"],
            )

            # Cap is independent per role: 1 call each < cap 2, so all re-run.
            second = run_shadow_bubble_herat_cycle(
                _scenarios_payload(open_epoch),
                now_epoch=open_epoch + 60,
                force=True,
                include_blind=True,
                daily_cap=2,
                **kwargs,
            )
            self.assertEqual(len(calls), 10)
            self.assertEqual(
                {
                    block["status"]
                    for block in second["last_cycle"]["challengers"].values()
                },
                {"VERIFIED"},
            )
            self.assertEqual(len(_prediction_rows(db)), 10)

            capped = run_shadow_bubble_herat_cycle(
                _scenarios_payload(open_epoch),
                now_epoch=open_epoch + 120,
                force=True,
                include_blind=True,
                daily_cap=3,
                **kwargs,
            )
            self.assertEqual(len(calls), 15)
            self.assertEqual(
                {
                    block["status"]
                    for block in capped["last_cycle"]["challengers"].values()
                },
                {"VERIFIED"},
            )


class BlindChallengerDailyCapTests(unittest.TestCase):
    """Per-role daily cap bookkeeping for the blind challenger."""
    def test_calls_today_filters_by_role_when_given(self) -> None:
        open_epoch = _utc_epoch(2026, 12, 16, 8, 0)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ohlcv = root / "ohlcv.sqlite3"
            _create_mock_ohlcv_db(ohlcv, [])
            db = root / "shadow.sqlite3"
            run_shadow_bubble_herat_cycle(
                _scenarios_payload(open_epoch),
                db_path=db,
                latest_json_path=root / "latest.json",
                news_db_path=root / "news.sqlite3",
                ohlcv_db_path=ohlcv,
                env_path=_write_env(root / "env"),
                now_epoch=open_epoch,
                force=True,
                include_blind=True,
                call_fn=_fake_call(_consistent_answer()),
            )
            utc_day = "2026-12-16"
            model_id = dict(BLIND_SHADOW_CHALLENGER_MODELS)["claude_haiku_blind"]
            ds_model_id = dict(BLIND_SHADOW_CHALLENGER_MODELS)["deepseek_v41_flash_blind"]
            conn = sqlite3.connect(str(db))
            conn.row_factory = sqlite3.Row
            try:
                by_role = _calls_today(
                    conn,
                    model_id=model_id,
                    utc_date=utc_day,
                    role="claude_haiku_blind",
                )
                by_model = _calls_today(conn, model_id=model_id, utc_date=utc_day)
                ds_by_role = _calls_today(
                    conn,
                    model_id=ds_model_id,
                    utc_date=utc_day,
                    role="deepseek_v41_flash_blind",
                )
                ds_by_model = _calls_today(conn, model_id=ds_model_id, utc_date=utc_day)
            finally:
                conn.close()
            self.assertEqual(by_role, 1)
            self.assertEqual(by_model, 2)
            self.assertEqual(ds_by_role, 1)
            self.assertEqual(ds_by_model, 2)
            self.assertEqual(
                SHADOW_CHALLENGER_ROLES,
                ("claude_haiku", "gpt_luna", "deepseek_v41_flash"),
            )
            self.assertEqual(
                BLIND_SHADOW_CHALLENGER_ROLES,
                ("claude_haiku_blind", "deepseek_v41_flash_blind"),
            )
            self.assertEqual(len(SHADOW_CHALLENGER_MODELS), 3)


