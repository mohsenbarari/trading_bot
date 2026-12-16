"""Fast unit tests for Phase-2 central Layer 2 (mocked SSH, no real GPU).

Run with::

    /srv/trading-bot/market-data/bubble-lab-venv/bin/python \\
        -m unittest tests/test_pod_orchestrator.py \\
                     tests/test_pod_orchestrator_layer2.py -v
"""

from __future__ import annotations

import contextlib
import importlib.util
import io
import json
from pathlib import Path
import sqlite3
import subprocess
import tempfile
import unittest
from unittest import mock

from core.market_intelligence.pod_orchestrator import central_layer2 as layer2
from core.market_intelligence.pod_orchestrator.contracts import (
    POD_HORIZONS,
    SCENARIO_IDS,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
ORCH_DIR = REPO_ROOT / "core" / "market_intelligence" / "pod_orchestrator"
GPU_SCRIPT = REPO_ROOT / "scripts" / "run_central_ai_gpu_analyst.py"
FORBIDDEN_TOKEN = "".join(["life", "time", "_", "sec", "onds"])

TICK = 1_796_000_100
ABSHODEH = 113_800_000.0
ANCHOR = 113_900_000.0
SUPPORT = 113_000_000.0
RESISTANCE = 114_600_000.0
HERAT = 289_600.0
XAUUSD = 3_700.0
MAIN_TARGET = 113_900_000.0
ALT_TARGET = 111_800_000.0
RISK_TARGET = 116_500_000.0
DIVERGENCE_GAP = 2_200_000.0
PROBABILITIES = (0.39, 0.34, 0.27)


def _scenario(
    scenario_id: str,
    direction: str,
    target: float,
    probability: float,
    move: float,
) -> dict:
    return {
        "scenario_id": scenario_id,
        "title_fa": f"عنوان لایه یک برای سناریوی {scenario_id}",
        "probability": probability,
        "direction": direction,
        "target_price_toman": target,
        "expected_move_toman": move,
        "expected_move_bps": 120.0,
        "p10_price_toman": round(target * 0.996, 2),
        "p90_price_toman": round(target * 1.004, 2),
        "expected_bubble_delta_bps": 5.0,
        "trigger_fa": "تثبیت قیمت بالای مقاومت نزدیک با حجم",
        "invalidation_fa": "بازگشت قیمت زیر حمایت نزدیک",
        "rationale_fa": "فشار خرید داخلی و هم‌سویی دلار هرات",
        "support_pods": ["bubble_pod"],
    }


def _pack(horizon: str, minutes: int, state: str) -> dict:
    return {
        "horizon": horizon,
        "minutes": minutes,
        "tick_epoch": TICK,
        "target_epoch": TICK + minutes * 60,
        "crosses_overnight": False,
        "origin_abshodeh_toman": ABSHODEH,
        "origin_parity_toman": ABSHODEH,
        "origin_herat_toman": HERAT,
        "origin_xauusd": XAUUSD,
        "start_bubble_bps": -2.0,
        "anchor_price_toman": ANCHOR,
        "bubble_only_price_toman": ABSHODEH * 0.999,
        "dollar_implied_price_toman": ABSHODEH * 1.002,
        "divergence_gap_toman": DIVERGENCE_GAP,
        "conflict_state": state,
        "conflict_label_fa": "برچسب وضعیت تعارض",
        "conflict_score": 0.62,
        "consensus_direction": "RANGE",
        "scenarios": [
            _scenario(SCENARIO_IDS[0], "RANGE", MAIN_TARGET, PROBABILITIES[0], 100_000.0),
            _scenario(
                SCENARIO_IDS[1], "DOWN", ALT_TARGET, PROBABILITIES[1], -2_000_000.0
            ),
            _scenario(
                SCENARIO_IDS[2], "UP", RISK_TARGET, PROBABILITIES[2], 2_700_000.0
            ),
        ],
        "trader_note_fa": "یادداشت لایه یک: نوسان حول لنگر قیمت محتمل است.",
    }


def _layer1_snapshot() -> dict:
    packs = [
        _pack("30m", 30, "DIVERGENCE_BUBBLE_UP_DOLLAR_DOWN"),
        _pack("60m", 60, "NEUTRAL_RANGE"),
        _pack("240m", 240, "ALIGNED_BULL"),
    ]
    return {
        "schema_version": "pod_bus_v1",
        "tick_epoch": TICK,
        "generated_at_utc": "2026-12-09T00:00:00+00:00",
        "market_snapshot": {
            "origin_abshodeh_toman": ABSHODEH,
            "origin_parity_toman": ABSHODEH,
            "origin_herat_toman": HERAT,
            "origin_xauusd": XAUUSD,
            "start_bubble_bps": -2.0,
            "anchor_price_toman": ANCHOR,
            "support_price_toman": SUPPORT,
            "resistance_price_toman": RESISTANCE,
            "ta_v1_rule_bps": 3.0,
            "active_patterns": [],
            "session_fa": "تهران",
        },
        "pods_status": {"bubble_pod": "OK", "herat_pod": "OK"},
        "packs": packs,
        "horizons": {pack["horizon"]: pack for pack in packs},
        "ai_prompt_payload": {"tick": TICK, "market": {"abshodeh": ABSHODEH}},
    }


def _narrative_scenario(title: str, rationale: str, trigger: str, invalid: str) -> dict:
    return {
        "title_fa": title,
        "rationale_fa": rationale,
        "trigger_fa": trigger,
        "invalidation_fa": invalid,
    }


def _valid_narrative() -> dict:
    """GPU-shaped Persian JSON quoting only Layer-1 grounded numbers."""

    summaries = {
        "30m": "خلاصه کوتاه: لنگر ۱۱۳.۹ میلیون تومان و اونس ۳,۷۰۰ دلار مبنای تصمیم است.",
        "60m": "خلاصه یک‌ساعته: حمایت ۱۱۳,۰۰۰,۰۰۰ تومان و هرات ۲۸۹,۶۰۰ تومان فعال است.",
        "240m": "خلاصه چهارساعته: مقاومت ۱۱۴,۶۰۰,۰۰۰ تومان سقف حرکت اصلی است.",
    }
    actions = {
        "30m": "در ۳۰ دقیقه ورود پله‌ای فقط نزدیک حمایت ۱۱۳,۰۰۰,۰۰۰ تومان انجام شود.",
        "60m": "در ۱ ساعت تا عبور از لنگر ۱۱۳,۹۰۰,۰۰۰ تومان با حجم سبک معامله کنید.",
        "240m": "در ۴ ساعت تثبیت بالای ۱۱۴,۶۰۰,۰۰۰ تومان ملاک افزایش حجم است.",
    }
    traps = {
        "30m": "تله ۳۰ دقیقه شکست کاذب مقاومت بدون تأیید دلار هرات است.",
        "60m": "تله ۱ ساعت واگرایی حباب و افت موقت تقاضای نقدی است.",
        "240m": "تله ۴ ساعت چرخش ناگهانی اونس و فشار فروش پایانی است.",
    }
    horizons: dict[str, dict] = {}
    for horizon in POD_HORIZONS:
        horizons[horizon] = {
            "summary_fa": summaries[horizon],
            "trader_action_fa": actions[horizon],
            "trap_warning_fa": traps[horizon],
            "scenarios": {
                SCENARIO_IDS[0]: _narrative_scenario(
                    "نوسان کنترل‌شده حول لنگر",
                    "قیمت حول لنگر ۱۱۳,۹۰۰,۰۰۰ تومان نوسان می‌کند و جهت غالب روشن نیست.",
                    "تثبیت بالای لنگر با حجم معاملات",
                    "بازگشت زیر حمایت ۱۱۳,۰۰۰,۰۰۰ تومان",
                ),
                SCENARIO_IDS[1]: _narrative_scenario(
                    "غلبه سمت ارزی",
                    "دلار هرات ۲۸۹,۶۰۰ تومان مسیر صعودی را تقویت می‌کند.",
                    "عبور از مقاومت ۱۱۴,۶۰۰,۰۰۰ تومان",
                    "تثبیت دوباره قیمت نزدیک لنگر",
                ),
                SCENARIO_IDS[2]: _narrative_scenario(
                    "ریسک تخلیه حباب",
                    "فاصله حباب و دلار حدود ۸۵,۰۰۰ تومان تغییر کرده است و ریسک باقی است.",
                    "شکست حمایت ۱۱۳,۰۰۰,۰۰۰ تومان با حجم بالا",
                    "بازگشت سریع قیمت به ناحیه میانی",
                ),
            },
        }
    return {
        "headline_fa": (
            "بازار طلا با لنگر ۱۱۳,۹۰۰,۰۰۰ تومان و هرات ۲۸۹,۶۰۰ تومان متعادل است."
        ),
        "conflict_diagnosis_fa": (
            "فاصله حباب و دلار حدود ۸۵,۰۰۰ تومان تغییر کرده و تعارض هنوز حل نشده است."
        ),
        "horizons": horizons,
        "_meta": {
            "model_id": "Qwen/Qwen3-4B-Instruct-2507",
            "latency_ms": 812.5,
            "peak_vram_mib": 2_980.4,
        },
    }


class _FakeCompleted:
    def __init__(self, returncode: int = 0, stdout: str = "", stderr: str = "") -> None:
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr


def _completed_for(payload: dict) -> _FakeCompleted:
    return _FakeCompleted(stdout=json.dumps(payload, ensure_ascii=False))


class DigitAndReferenceTests(unittest.TestCase):
    def test_normalize_digits_converts_persian_and_arabic_indic(self) -> None:
        self.assertEqual(layer2.normalize_digits("۱۱۳٬۸۰۰٬۰۰۰"), "113800000")
        self.assertEqual(layer2.normalize_digits("١١٣,٨٠٠,٠٠٠"), "113800000")
        self.assertEqual(layer2.normalize_digits("۱۱۳٫۸ میلیون"), "113.8 میلیون")
        self.assertEqual(layer2.normalize_digits("بله، خیر"), "بله، خیر")

    def test_reference_numbers_cover_all_three_assets(self) -> None:
        references = layer2.extract_allowed_reference_numbers(_layer1_snapshot())
        self.assertIn(round(ABSHODEH, 4), references["abshodeh_prices"])
        self.assertIn(round(ANCHOR, 4), references["abshodeh_prices"])
        self.assertIn(round(ABSHODEH / 1_000_000.0, 4), references["million_prices"])
        self.assertIn(round(HERAT, 4), references["herat_prices"])
        self.assertIn(round(XAUUSD, 4), references["xau_prices"])
        self.assertIn(round(DIVERGENCE_GAP, 4), references["deltas"])
        self.assertIn(100_000.0, references["deltas"])


class VerifierTests(unittest.TestCase):
    def test_valid_persian_narrative_passes_cleanly(self) -> None:
        ok, errors, sanitized = layer2.verify_ai_scenario_narrative(
            _valid_narrative(), _layer1_snapshot()
        )
        self.assertTrue(ok, errors)
        self.assertEqual(errors, [])
        self.assertIn("headline_fa", sanitized)
        self.assertIn("conflict_diagnosis_fa", sanitized)
        for horizon in POD_HORIZONS:
            block = sanitized["horizons"][horizon]
            for field in layer2.HORIZON_TEXT_FIELDS:
                self.assertTrue(block[field])
            for scenario_id in SCENARIO_IDS:
                item = block["scenarios"][scenario_id]
                for field in layer2.SCENARIO_TEXT_FIELDS:
                    self.assertTrue(item[field])

    def test_hallucinated_abshodeh_price_is_rejected(self) -> None:
        narrative = _valid_narrative()
        narrative["headline_fa"] = "قیمت آبشده اکنون ۱۵۰,۰۰۰,۰۰۰ تومان است."
        ok, errors, _ = layer2.verify_ai_scenario_narrative(
            narrative, _layer1_snapshot()
        )
        self.assertFalse(ok)
        self.assertTrue(any("Abshodeh" in error for error in errors), errors)

    def test_hallucinated_herat_target_is_rejected(self) -> None:
        narrative = _valid_narrative()
        narrative["horizons"]["60m"]["trader_action_fa"] = (
            "هدف دلار هرات ۴۵۰,۰۰۰ تومان است و خرید در این سطح توصیه می‌شود."
        )
        ok, errors, _ = layer2.verify_ai_scenario_narrative(
            narrative, _layer1_snapshot()
        )
        self.assertFalse(ok)
        self.assertTrue(any("Herat" in error for error in errors), errors)

    def test_hallucinated_xauusd_price_is_rejected(self) -> None:
        narrative = _valid_narrative()
        narrative["horizons"]["30m"]["summary_fa"] = (
            "اونس جهانی ۴,۹۵۰ دلار است و فشار فروش دارد."
        )
        ok, errors, _ = layer2.verify_ai_scenario_narrative(
            narrative, _layer1_snapshot()
        )
        self.assertFalse(ok)
        self.assertTrue(any("XAUUSD" in error for error in errors), errors)

    def test_real_toman_delta_is_accepted(self) -> None:
        narrative = _valid_narrative()
        narrative["horizons"]["240m"]["summary_fa"] = (
            "دلار هرات با رشد ۱۲۰,۰۰۰ تومان تغییر در مسیر صعودی قرار گرفته است."
        )
        ok, errors, _ = layer2.verify_ai_scenario_narrative(
            narrative, _layer1_snapshot()
        )
        self.assertTrue(ok, errors)

    def test_parity_price_and_negative_signed_delta_accepted_while_fake_herat_rejected(
        self,
    ) -> None:
        snapshot = _layer1_snapshot()
        parity_price = 118_500_000.0  # > 3% away from ABSHODEH 113.8M
        snapshot["market_snapshot"]["origin_parity_toman"] = parity_price
        snapshot["packs"][0]["origin_parity_toman"] = parity_price

        narrative = _valid_narrative()
        narrative["headline_fa"] = (
            "پریتی ۱۱۸,۵۰۰,۰۰۰ تومان و فاصله حدود -120,000 تومان زیر قیمت آبشده است."
        )
        ok, errors, _ = layer2.verify_ai_scenario_narrative(narrative, snapshot)
        self.assertTrue(ok, errors)

        bad = _valid_narrative()
        bad["horizons"]["30m"]["summary_fa"] = (
            "فاصله -120,000 تومان است ولی هدف هرات ۴۵۰,۰۰۰ تومان دیده می‌شود."
        )
        ok_bad, errors_bad, _ = layer2.verify_ai_scenario_narrative(bad, snapshot)
        self.assertFalse(ok_bad)
        self.assertTrue(any("Herat" in err for err in errors_bad), errors_bad)

    def test_missing_horizon_is_rejected(self) -> None:
        narrative = _valid_narrative()
        narrative["horizons"].pop("240m")
        ok, errors, _ = layer2.verify_ai_scenario_narrative(
            narrative, _layer1_snapshot()
        )
        self.assertFalse(ok)
        self.assertTrue(any("240m" in error for error in errors), errors)

    def test_missing_scenario_key_is_rejected(self) -> None:
        narrative = _valid_narrative()
        narrative["horizons"]["30m"]["scenarios"].pop(SCENARIO_IDS[2])
        ok, errors, _ = layer2.verify_ai_scenario_narrative(
            narrative, _layer1_snapshot()
        )
        self.assertFalse(ok)
        self.assertTrue(any(SCENARIO_IDS[2] in error for error in errors), errors)

    def test_placeholder_same_marker_is_rejected(self) -> None:
        narrative = _valid_narrative()
        narrative["horizons"]["30m"]["scenarios"][SCENARIO_IDS[1]][
            "rationale_fa"
        ] = "...same..."
        ok, errors, _ = layer2.verify_ai_scenario_narrative(
            narrative, _layer1_snapshot()
        )
        self.assertFalse(ok)
        self.assertTrue(any("placeholder" in error for error in errors), errors)

    def test_non_persian_text_is_rejected(self) -> None:
        narrative = _valid_narrative()
        narrative["headline_fa"] = "Gold market is calm near the anchor price."
        ok, errors, _ = layer2.verify_ai_scenario_narrative(
            narrative, _layer1_snapshot()
        )
        self.assertFalse(ok)
        self.assertTrue(any("Persian" in error for error in errors), errors)

    def test_focused_11_field_narrative_without_scenarios_passes(self) -> None:
        narrative = _valid_narrative()
        for horizon in POD_HORIZONS:
            narrative["horizons"][horizon].pop("scenarios", None)
        ok, errors, sanitized = layer2.verify_ai_scenario_narrative(
            narrative, _layer1_snapshot()
        )
        self.assertTrue(ok, errors)
        self.assertEqual(sanitized["horizons"]["60m"]["scenarios"], {})

    def test_degenerate_identical_repetition_across_horizons_is_rejected(self) -> None:
        narrative = _valid_narrative()
        for horizon in POD_HORIZONS:
            narrative["horizons"][horizon].pop("scenarios", None)
            narrative["horizons"][horizon]["summary_fa"] = (
                "وضعیت بازار در همه افق‌ها مشابه و بدون تغییر است."
            )
        ok, errors, _ = layer2.verify_ai_scenario_narrative(
            narrative, _layer1_snapshot()
        )
        self.assertFalse(ok)
        self.assertTrue(any("repetition" in error for error in errors), errors)


def _plain_narrative() -> dict:
    """Numberless Persian narrative (used to isolate one numeric claim)."""

    summaries = {
        "30m": "خلاصه کوتاه مدت: بازار آرام و بدون فشار فروش سنگین است.",
        "60m": "خلاصه یک ساعته: تعادل میان حباب داخلی و دلار هرات دیده می‌شود.",
        "240m": "خلاصه چهار ساعته: روند میان مدت به داده جهانی وابسته است.",
    }
    actions = {
        "30m": "در کوتاه مدت ورود پله‌ای نزدیک حمایت توصیه می‌شود.",
        "60m": "در یک ساعت آینده تا تثبیت جهت صبر کنید.",
        "240m": "در چهار ساعت آینده افزایش حجم را به تأیید روند موکول کنید.",
    }
    traps = {
        "30m": "تله شکست کاذب مقاومت نزدیک بدون تأیید دلار هرات.",
        "60m": "تله واگرایی حباب و افت موقت تقاضای نقدی.",
        "240m": "تله چرخش ناگهانی اونس و فشار فروش پایانی.",
    }
    horizons: dict[str, dict] = {}
    for horizon in POD_HORIZONS:
        horizons[horizon] = {
            "summary_fa": summaries[horizon],
            "trader_action_fa": actions[horizon],
            "trap_warning_fa": traps[horizon],
            "scenarios": {
                SCENARIO_IDS[0]: _narrative_scenario(
                    "نوسان کنترل‌شده حول لنگر",
                    "قیمت حول لنگر همان افق نوسان می‌کند و جهت غالب روشن نیست.",
                    "تثبیت بالای لنگر با حجم معاملات",
                    "بازگشت زیر حمایت نزدیک",
                ),
                SCENARIO_IDS[1]: _narrative_scenario(
                    "غلبه سمت ارزی",
                    "دلار هرات مسیر صعودی را تقویت می‌کند.",
                    "عبور از مقاومت نزدیک",
                    "تثبیت دوباره قیمت نزدیک لنگر",
                ),
                SCENARIO_IDS[2]: _narrative_scenario(
                    "ریسک تخلیه حباب",
                    "فشار فروش داخلی می‌تواند حباب را تخلیه کند.",
                    "شکست حمایت نزدیک با حجم بالا",
                    "بازگشت سریع قیمت به ناحیه میانی",
                ),
            },
        }
    return {
        "headline_fa": "بازار طلا در تعادل است و فشار ساختاری غالب دیده نمی‌شود.",
        "conflict_diagnosis_fa": "تعارض میان حباب داخلی و دلار هرات هنوز حل نشده است.",
        "horizons": horizons,
    }


def _distinct_horizon_snapshot() -> dict:
    """60m and 240m get clearly different anchors, targets, and probabilities."""

    snapshot = _layer1_snapshot()
    for pack in snapshot["packs"]:
        if pack["horizon"] == "60m":
            pack["anchor_price_toman"] = 110_888_412.0
            pack["scenarios"][0]["target_price_toman"] = 110_950_000.0
            pack["scenarios"][0]["probability"] = 0.55
            pack["scenarios"][1]["probability"] = 0.28
            pack["scenarios"][2]["probability"] = 0.17
        elif pack["horizon"] == "240m":
            pack["anchor_price_toman"] = 111_062_306.0
            pack["scenarios"][0]["target_price_toman"] = 116_000_000.0
            pack["scenarios"][1]["target_price_toman"] = 117_000_000.0
            pack["scenarios"][2]["target_price_toman"] = 118_000_000.0
            pack["scenarios"][0]["probability"] = 0.5
            pack["scenarios"][1]["probability"] = 0.3
            pack["scenarios"][2]["probability"] = 0.2
    return snapshot


class HorizonGroundingTests(unittest.TestCase):
    """P0-5: per-horizon numeric grounding for anchors, targets, probabilities."""

    def test_cross_horizon_anchor_is_rejected(self) -> None:
        snapshot = _distinct_horizon_snapshot()

        leaked = _plain_narrative()
        leaked["horizons"]["240m"]["summary_fa"] = (
            "لنگر یکساعته ۱۱۰,۸۸۸,۴۱۲ تومان مبنای تصمیم است."
        )
        ok, errors, _ = layer2.verify_ai_scenario_narrative(leaked, snapshot)
        self.assertFalse(ok)
        self.assertTrue(
            any("another horizon" in error for error in errors), errors
        )

        own = _plain_narrative()
        own["horizons"]["240m"]["summary_fa"] = (
            "لنگر چهارساعته ۱۱۱,۰۶۲,۳۰۶ تومان مبنای تصمیم است."
        )
        ok_own, errors_own, _ = layer2.verify_ai_scenario_narrative(own, snapshot)
        self.assertTrue(ok_own, errors_own)

    def test_ungrounded_probability_is_rejected(self) -> None:
        snapshot = _distinct_horizon_snapshot()

        fabricated = _plain_narrative()
        fabricated["horizons"]["60m"]["summary_fa"] = (
            "احتمال ۹۹٪ برای ادامه روند صعودی وجود دارد."
        )
        ok, errors, _ = layer2.verify_ai_scenario_narrative(fabricated, snapshot)
        self.assertFalse(ok)
        self.assertTrue(
            any("probability" in error for error in errors), errors
        )

        grounded = _plain_narrative()
        grounded["horizons"]["60m"]["summary_fa"] = (
            "احتمال ۵۵٪ برای سناریوی اصلی و نوسان ۰.۵٪ در کوتاه مدت محتمل است."
        )
        ok_grounded, errors_grounded, _ = layer2.verify_ai_scenario_narrative(
            grounded, snapshot
        )
        self.assertTrue(ok_grounded, errors_grounded)


class PromptAnchorTests(unittest.TestCase):
    def test_prompt_payload_includes_per_horizon_anchor(self) -> None:
        from core.market_intelligence.pod_orchestrator.central_layer1 import (
            build_ai_prompt_payload,
        )
        from core.market_intelligence.pod_orchestrator.contracts import (
            HorizonScenarioPack,
        )

        snapshot = _layer1_snapshot()
        result = dict(snapshot)
        result["packs"] = [
            HorizonScenarioPack.from_dict(pack) for pack in snapshot["packs"]
        ]
        payload = build_ai_prompt_payload(result, [], [])
        for horizon in POD_HORIZONS:
            self.assertIn("anchor", payload["layer1"][horizon])
            self.assertAlmostEqual(
                payload["layer1"][horizon]["anchor"], ANCHOR, places=0
            )


class MergeTests(unittest.TestCase):
    def test_verified_narrative_merges_text_and_preserves_numbers(self) -> None:
        snapshot = _layer1_snapshot()
        completed = _completed_for(_valid_narrative())
        with mock.patch.object(layer2.subprocess, "run", return_value=completed):
            result = layer2.request_gpu_ai_analysis(
                {"tick": TICK}, snapshot, ssh_host="local-gpu", timeout_sec=5
            )

        self.assertEqual(result["ai_mode"], "GPU_AI_VERIFIED")
        self.assertTrue(result["ai_verified"])
        self.assertEqual(result["ai_model"], "Qwen/Qwen3-4B-Instruct-2507")
        self.assertAlmostEqual(result["peak_vram_mib"], 2_980.4)
        self.assertEqual(result["rejection_reasons"], [])

        payload = layer2.apply_layer2_to_scenarios(snapshot, result)
        self.assertEqual(payload["ai_mode"], "GPU_AI_VERIFIED")
        self.assertEqual(payload["ai_verified"], 1)
        self.assertIn("بازار طلا", payload["headline_fa"])
        self.assertIn("تعارض", payload["conflict_diagnosis_fa"])
        self.assertIn("summary_fa", payload["horizons"]["30m"])

        for enriched, original in zip(payload["packs"], snapshot["packs"]):
            self.assertEqual(enriched["conflict_state"], original["conflict_state"])
            self.assertEqual(enriched["conflict_score"], original["conflict_score"])
            self.assertEqual(
                enriched["divergence_gap_toman"], original["divergence_gap_toman"]
            )
            self.assertEqual(
                enriched["cpu_fallback_note_fa"], original["trader_note_fa"]
            )
            probabilities = [
                item["probability"] for item in enriched["scenarios"]
            ]
            self.assertAlmostEqual(sum(probabilities), 1.0, places=6)
            for enriched_item, original_item in zip(
                enriched["scenarios"], original["scenarios"]
            ):
                for key in (
                    "probability",
                    "target_price_toman",
                    "p10_price_toman",
                    "p90_price_toman",
                    "expected_move_toman",
                ):
                    self.assertEqual(enriched_item[key], original_item[key], key)
                self.assertNotEqual(
                    enriched_item["title_fa"], original_item["title_fa"]
                )
                self.assertIn("cpu_fallback_fa", enriched_item)

    def test_disabled_layer2_keeps_cpu_text_and_marks_mode(self) -> None:
        snapshot = _layer1_snapshot()
        payload = layer2.apply_layer2_to_scenarios(
            snapshot, layer2.build_disabled_layer2_result()
        )
        self.assertEqual(payload["ai_mode"], "CPU_ONLY_DISABLED")
        self.assertEqual(payload["ai_verified"], 0)
        self.assertTrue(payload["headline_fa"])
        self.assertTrue(payload["conflict_diagnosis_fa"])
        self.assertEqual(
            payload["packs"][0]["trader_note_fa"],
            snapshot["packs"][0]["trader_note_fa"],
        )
        self.assertNotIn("summary_fa", payload["packs"][0])

    def test_11_field_narrative_preserves_layer1_scenario_titles_and_numbers(
        self,
    ) -> None:
        snapshot = _layer1_snapshot()
        narrative = _valid_narrative()
        for horizon in POD_HORIZONS:
            narrative["horizons"][horizon].pop("scenarios", None)
        with mock.patch.object(
            layer2.subprocess, "run", return_value=_completed_for(narrative)
        ):
            result = layer2.request_gpu_ai_analysis(
                {"tick": TICK}, snapshot, ssh_host="local-gpu", timeout_sec=5
            )
        self.assertEqual(result["ai_mode"], "GPU_AI_VERIFIED")
        payload = layer2.apply_layer2_to_scenarios(snapshot, result)
        for enriched, original in zip(payload["packs"], snapshot["packs"]):
            self.assertIn("summary_fa", enriched)
            for e_item, o_item in zip(enriched["scenarios"], original["scenarios"]):
                self.assertEqual(e_item["title_fa"], o_item["title_fa"])
                self.assertEqual(e_item["trigger_fa"], o_item["trigger_fa"])
                self.assertEqual(e_item["invalidation_fa"], o_item["invalidation_fa"])
                self.assertEqual(e_item["target_price_toman"], o_item["target_price_toman"])
                self.assertEqual(e_item["probability"], o_item["probability"])

    def test_rejected_narrative_keeps_layer1_text(self) -> None:
        snapshot = _layer1_snapshot()
        bad = _valid_narrative()
        bad["headline_fa"] = "قیمت آبشده اکنون ۱۵۰,۰۰۰,۰۰۰ تومان است."
        with mock.patch.object(
            layer2.subprocess, "run", return_value=_completed_for(bad)
        ):
            result = layer2.request_gpu_ai_analysis(
                {"tick": TICK}, snapshot, ssh_host="local-gpu", timeout_sec=5
            )

        self.assertEqual(result["ai_mode"], "CPU_FALLBACK_REJECTED")
        self.assertFalse(result["ai_verified"])
        self.assertIsNone(result["narrative"])
        self.assertTrue(result["rejection_reasons"])

        payload = layer2.apply_layer2_to_scenarios(snapshot, result)
        self.assertEqual(payload["ai_verified"], 0)
        self.assertEqual(payload["ai_mode"], "CPU_FALLBACK_REJECTED")
        self.assertEqual(payload["rejection_reasons"], result["rejection_reasons"])
        self.assertNotEqual(payload["headline_fa"], bad["headline_fa"])
        self.assertEqual(
            payload["packs"][0]["trader_note_fa"],
            snapshot["packs"][0]["trader_note_fa"],
        )

    def test_run_central_layer2_writes_verified_output(self) -> None:
        snapshot = _layer1_snapshot()
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(
                layer2.subprocess,
                "run",
                return_value=_completed_for(_valid_narrative()),
            ):
                record = layer2.run_central_layer2(
                    {"tick": TICK}, layer1_snapshot=snapshot, output_dir=tmp
                )
            self.assertEqual(record["ai_mode"], "GPU_AI_VERIFIED")
            self.assertEqual(record["scenarios"]["ai_verified"], 1)
            out_path = Path(tmp) / layer2.LAYER2_OUTPUT_NAME
            self.assertTrue(out_path.exists())
            saved = json.loads(out_path.read_text(encoding="utf-8"))
            self.assertEqual(saved["layer2"]["ai_mode"], "GPU_AI_VERIFIED")
            self.assertIn("scenarios", saved)
            self.assertIn("ai_mode", saved["scenarios"])


class OfflineFailoverTests(unittest.TestCase):
    def test_ssh_timeout_returns_cpu_only_offline(self) -> None:
        with mock.patch.object(
            layer2.subprocess,
            "run",
            side_effect=subprocess.TimeoutExpired(cmd=["ssh"], timeout=6),
        ):
            result = layer2.request_gpu_ai_analysis(
                {"tick": TICK}, _layer1_snapshot(), timeout_sec=1
            )
        self.assertEqual(result["ai_mode"], "CPU_ONLY_OFFLINE")
        self.assertFalse(result["ai_verified"])
        self.assertIsNone(result["narrative"])
        self.assertTrue(result["rejection_reasons"])

    def test_ssh_nonzero_exit_returns_cpu_only_offline(self) -> None:
        completed = _FakeCompleted(
            returncode=255,
            stderr="ssh: connect to host local-gpu port 22: Connection refused",
        )
        with mock.patch.object(layer2.subprocess, "run", return_value=completed):
            result = layer2.request_gpu_ai_analysis(
                {"tick": TICK}, _layer1_snapshot(), timeout_sec=5
            )
        self.assertEqual(result["ai_mode"], "CPU_ONLY_OFFLINE")
        self.assertFalse(result["ai_verified"])
        self.assertIn("255", result["rejection_reasons"][0])

    def test_garbage_stdout_is_offline_not_fatal(self) -> None:
        completed = _FakeCompleted(stdout="<html>gateway timeout</html>")
        with mock.patch.object(layer2.subprocess, "run", return_value=completed):
            result = layer2.request_gpu_ai_analysis(
                {"tick": TICK}, _layer1_snapshot(), timeout_sec=5
            )
        self.assertEqual(result["ai_mode"], "CPU_ONLY_OFFLINE")
        self.assertFalse(result["ai_verified"])

    def test_invalid_ssh_host_is_offline_not_fatal(self) -> None:
        result = layer2.request_gpu_ai_analysis(
            {"tick": TICK}, _layer1_snapshot(), ssh_host="bad host; rm -rf /"
        )
        self.assertEqual(result["ai_mode"], "CPU_ONLY_OFFLINE")
        self.assertFalse(result["ai_verified"])
        self.assertIn("invalid ssh host", result["rejection_reasons"][0])

    def test_ssh_receives_only_the_json_payload(self) -> None:
        captured: dict = {}

        def fake_run(command, **kwargs):
            captured["command"] = command
            captured["input"] = kwargs.get("input")
            return _completed_for(_valid_narrative())

        payload = {"tick": TICK, "market": {"abshodeh": ABSHODEH}}
        with mock.patch.object(layer2.subprocess, "run", side_effect=fake_run):
            layer2.request_gpu_ai_analysis(
                payload, _layer1_snapshot(), ssh_host="local-gpu", timeout_sec=5
            )

        command = captured["command"]
        self.assertEqual(command[0], "ssh")
        self.assertIn("local-gpu", command)
        self.assertIn("BatchMode=yes", command)
        self.assertIn("ConnectTimeout=6", command)
        self.assertIn("UpdateHostKeys=no", command)
        self.assertIn("--stdin", command)
        self.assertEqual(json.loads(captured["input"]), payload)
        self.assertNotIn("/srv/trading-bot", captured["input"])


class GpuScriptTests(unittest.TestCase):
    def _module(self):
        spec = importlib.util.spec_from_file_location(
            "run_central_ai_gpu_analyst", GPU_SCRIPT
        )
        self.assertIsNotNone(spec)
        module = importlib.util.module_from_spec(spec)
        assert spec.loader is not None
        spec.loader.exec_module(module)
        return module

    def test_cli_defaults_match_spec(self) -> None:
        module = self._module()
        args = module._parse_args(["--stdin"])
        self.assertEqual(args.model_id, "Qwen/Qwen3-4B-Instruct-2507")
        self.assertEqual(args.max_new_tokens, 900)
        self.assertFalse(args.dry_run_prompt)
        self.assertFalse(args.warmup_download)

    def test_prompt_rules_and_payload_are_present(self) -> None:
        module = self._module()
        system_prompt = module.SYSTEM_PROMPT
        self.assertIn("JSON", system_prompt)
        self.assertIn("headline_fa", system_prompt)
        self.assertIn("240m", system_prompt)
        user_prompt = module.build_user_prompt({"tick": TICK, "market": {"herat": HERAT}})
        self.assertIn(str(TICK), user_prompt)
        self.assertIn("289600", user_prompt)

    def test_dry_run_prompt_exits_zero_without_cuda(self) -> None:
        module = self._module()
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "payload.json"
            path.write_text(json.dumps({"tick": TICK}), encoding="utf-8")
            stdout = io.StringIO()
            with contextlib.redirect_stdout(stdout):
                code = module.main(["--dry-run-prompt", "--input-json", str(path)])
        self.assertEqual(code, 0)
        printed = json.loads(stdout.getvalue())
        self.assertIn("system_prompt", printed)
        self.assertIn("user_prompt", printed)

    def test_prompt_includes_v2_regime_micro_patterns_and_learned_weights(self) -> None:
        module = self._module()
        core_pods = (
            "market_regime_pod",
            "offer_microstructure_pod",
            "regime_time_pod",
            "cross_asset_leadlag_pod",
            "bubble_pod",
            "herat_pod",
            "structure_global_pod",
            "price_anchor_pod",
        )
        for name in core_pods + ("xau_cloud_news_pod", "orderflow_rent_pod"):
            self.assertIn(name, module._POD_FA)

        payload = {
            "tick": TICK,
            "market": {
                "abshodeh": ABSHODEH,
                "parity": ABSHODEH + 607_194.14,
                "herat": HERAT,
                "xauusd": XAUUSD,
                "anchor": ANCHOR,
            },
            "market_regime": "CALM_RANGE",
            "market_regime_fa": "بازار آرام و کم‌نوسان",
            "active_micro_patterns": [
                "جاروب زنجیره‌ای آفر خرید",
                "قطعی سریع آفر فروش",
            ],
            "learned_pod_weights": {
                "60m": {
                    "price_anchor_pod": 0.38,
                    "bubble_pod": 0.14,
                    "herat_pod": 0.11,
                    "structure_global_pod": 0.09,
                },
                "240m": {
                    "price_anchor_pod": 0.41,
                    "regime_time_pod": 0.11,
                    "herat_pod": 0.1,
                },
            },
            "pods": [
                {"p": name, "h": horizon, "d": "UP", "bps": 2.5, "s": "OK"}
                for name in core_pods
                for horizon in ("30m", "60m", "240m")
            ],
            "health": {name: "OK" for name in core_pods},
        }
        prompt = module.build_user_prompt(payload)

        for name in core_pods:
            self.assertIn(module._POD_FA[name], prompt)
        self.assertIn("پاد رژیم بازار", prompt)
        self.assertIn("پاد ریزساختار آفر", prompt)
        self.assertIn("بازار آرام و کم‌نوسان", prompt)
        self.assertIn("CALM_RANGE", prompt)
        self.assertIn("الگوهای خرد فعال آفر", prompt)
        self.assertIn("جاروب زنجیره‌ای آفر خرید", prompt)
        self.assertIn("وزن‌های روتر متا در 60m", prompt)
        self.assertIn("وزن‌های روتر متا در 240m", prompt)
        self.assertIn(f"{module._POD_FA['price_anchor_pod']} 38.0٪", prompt)
        self.assertLess(len(prompt), 15_000)

    def test_extract_json_object_strips_code_fences(self) -> None:
        module = self._module()
        text = '```json\n{"headline_fa": "تیتر کوتاه", "horizons": {}}\n```'
        parsed = module.extract_json_object(text)
        self.assertIsNotNone(parsed)
        self.assertEqual(parsed["headline_fa"], "تیتر کوتاه")


class Layer2FileHygieneTests(unittest.TestCase):
    def test_no_forbidden_lifetime_token(self) -> None:
        targets = sorted(ORCH_DIR.glob("*.py")) + [GPU_SCRIPT, Path(__file__)]
        offenders: list[str] = []
        for path in targets:
            if FORBIDDEN_TOKEN in path.read_text(encoding="utf-8"):
                offenders.append(str(path))
        self.assertEqual(offenders, [], f"forbidden token found in {offenders}")

    def test_phase2_files_exist(self) -> None:
        self.assertTrue((ORCH_DIR / "central_layer2.py").exists())
        self.assertTrue(GPU_SCRIPT.exists())

    def test_gpu_script_is_standalone_and_cuda_safe(self) -> None:
        text = GPU_SCRIPT.read_text(encoding="utf-8")
        self.assertNotIn("from core.", text)
        self.assertNotIn("import core.", text)
        self.assertLess(
            text.index("TORCH_COMPILE_DISABLE"), text.index("import torch")
        )
        self.assertIn("load_in_4bit=True", text)
        self.assertIn('bnb_4bit_quant_type="nf4"', text)
        self.assertIn("reset_peak_memory_stats()", text)
        self.assertIn("use_kernels=False", text)
        self.assertIn("do_sample=False", text)
        self.assertIn("enable_thinking=False", text)

def _numeric_fingerprint(snapshot: dict) -> str:
    """Every Layer-1 numeric field that must never change through Layer 2."""

    rows = []
    for pack in snapshot.get("packs") or []:
        rows.append(
            (
                pack.get("horizon"),
                pack.get("conflict_state"),
                pack.get("conflict_score"),
                pack.get("anchor_price_toman"),
                pack.get("divergence_gap_toman"),
            )
        )
        for scenario in pack.get("scenarios") or []:
            rows.append(
                (
                    scenario.get("scenario_id"),
                    scenario.get("probability"),
                    scenario.get("target_price_toman"),
                    scenario.get("p10_price_toman"),
                    scenario.get("p90_price_toman"),
                )
            )
    return json.dumps(rows, sort_keys=True)


def _routine_snapshot() -> dict:
    """A calm tick: no divergence, no VOL_SHOCK, no news escalation trigger."""

    snapshot = _layer1_snapshot()
    packs = []
    for pack in snapshot["packs"]:
        calm = dict(pack)
        calm["conflict_state"] = "NEUTRAL_RANGE"
        calm["conflict_score"] = 0.0
        packs.append(calm)
    snapshot["packs"] = packs
    snapshot["horizons"] = {pack["horizon"]: pack for pack in packs}
    snapshot["signals"] = [{"pod_name": "bubble_pod", "status": "OK", "pred_bps": 5.0}]
    return snapshot


def _create_usage_db(path: Path) -> None:
    conn = sqlite3.connect(str(path))
    try:
        conn.execute(
            """
            CREATE TABLE news_api_usage (
                ts_epoch INTEGER NOT NULL,
                utc_date TEXT NOT NULL,
                model_id TEXT NOT NULL,
                cluster_count INTEGER NOT NULL DEFAULT 0,
                prompt_tokens INTEGER NOT NULL DEFAULT 0,
                candidates_tokens INTEGER NOT NULL DEFAULT 0,
                thoughts_tokens INTEGER NOT NULL DEFAULT 0,
                latency_ms INTEGER NOT NULL DEFAULT 0,
                status TEXT NOT NULL DEFAULT 'OK',
                error_text TEXT NOT NULL DEFAULT ''
            )
            """
        )
        conn.commit()
    finally:
        conn.close()

class CloudLayer2Tests(unittest.TestCase):
    def test_cloud_gpt_luna_verified(self) -> None:
        snapshot = _layer1_snapshot()
        seen_prompts: list[tuple[str, str]] = []

        def fake_call(*, system_prompt, user_content, api_key, model_id):
            seen_prompts.append((system_prompt, user_content))
            return (
                _valid_narrative(),
                {"prompt_tokens": 1200, "candidates_tokens": 380, "thoughts_tokens": 90},
                None,
            )

        result = layer2.request_cloud_ai_analysis(
            snapshot["ai_prompt_payload"],
            snapshot,
            provider="openrouter",
            api_key="test-openrouter-key",
            call_fn=fake_call,
        )
        self.assertTrue(result["ai_verified"], result["rejection_reasons"])
        self.assertEqual(result["ai_mode"], "CLOUD_CLAUDE_HAIKU_VERIFIED")
        self.assertEqual(result["ai_model"], "anthropic/claude-haiku-5.5")
        self.assertEqual(result["provider"], "openrouter")
        self.assertEqual(result["peak_vram_mib"], 0.0)
        self.assertGreaterEqual(result["gpu_latency_ms"], 0.0)
        self.assertEqual(
            result["usage"],
            {"prompt_tokens": 1200, "candidates_tokens": 380, "thoughts_tokens": 90},
        )
        self.assertIsNotNone(result["narrative"])
        self.assertEqual(len(seen_prompts), 1)
        system_prompt, user_prompt = seen_prompts[0]
        self.assertIn("headline_fa", system_prompt)
        self.assertIn("30m", system_prompt)
        self.assertIn("آبشده", user_prompt)
        # Concise/analytical Tier-1 models are explicitly asked for complete Persian text.
        self.assertIn("anthropic/claude-haiku-5.5", user_prompt)
        self.assertIn("openai/gpt-6-luna", user_prompt)

    def test_cloud_claude_haiku_and_deepseek_modes(self) -> None:
        snapshot = _layer1_snapshot()

        def fake_call(*, system_prompt, user_content, api_key, model_id):
            return _valid_narrative(), {"prompt_tokens": 900, "candidates_tokens": 260}, None

        haiku = layer2.request_cloud_ai_analysis(
            snapshot["ai_prompt_payload"],
            snapshot,
            provider="openrouter",
            api_key="test-openrouter-key",
            model_id=layer2.OPENROUTER_CLAUDE_HAIKU_MODEL_ID,
            call_fn=fake_call,
        )
        self.assertTrue(haiku["ai_verified"], haiku["rejection_reasons"])
        self.assertEqual(haiku["ai_mode"], "CLOUD_CLAUDE_HAIKU_VERIFIED")
        self.assertEqual(haiku["ai_model"], "anthropic/claude-haiku-5.5")

        deepseek = layer2.request_cloud_ai_analysis(
            snapshot["ai_prompt_payload"],
            snapshot,
            provider="openrouter",
            api_key="test-openrouter-key",
            model_id="deepseek/deepseek-v4.1-flash-1017",
            call_fn=fake_call,
        )
        self.assertTrue(deepseek["ai_verified"], deepseek["rejection_reasons"])
        self.assertEqual(deepseek["ai_mode"], "CLOUD_DEEPSEEK_VERIFIED")

        generic = layer2.request_cloud_ai_analysis(
            snapshot["ai_prompt_payload"],
            snapshot,
            provider="openrouter",
            api_key="test-openrouter-key",
            model_id="vendor/unknown-model",
            call_fn=fake_call,
        )
        self.assertTrue(generic["ai_verified"], generic["rejection_reasons"])
        self.assertEqual(generic["ai_mode"], "CLOUD_AI_VERIFIED")
        self.assertIn("CLOUD_DEEPSEEK_VERIFIED", layer2.VERIFIED_AI_MODES)
        self.assertIn("CLOUD_GPT_LUNA_VERIFIED", layer2.VERIFIED_AI_MODES)
        self.assertIn("CLOUD_CLAUDE_HAIKU_VERIFIED", layer2.VERIFIED_AI_MODES)

    def test_request_cloud_ai_analysis_reasoning_effort_defaults(self) -> None:
        from unittest import mock

        snapshot = _layer1_snapshot()
        efforts_seen: list[tuple[str, str | None]] = []

        def fake_openrouter(
            *,
            system_prompt,
            user_content,
            api_key,
            model_id,
            temperature,
            max_tokens,
            timeout_sec,
            reasoning_effort="low",
        ):
            efforts_seen.append((model_id, reasoning_effort))
            return _valid_narrative(), {"prompt_tokens": 800, "candidates_tokens": 220}, None

        with mock.patch.object(layer2, "call_openrouter_json", side_effect=fake_openrouter):
            layer2.request_cloud_ai_analysis(
                snapshot["ai_prompt_payload"],
                snapshot,
                provider="openrouter",
                api_key="test-key",
            )
            layer2.request_cloud_ai_analysis(
                snapshot["ai_prompt_payload"],
                snapshot,
                provider="openrouter",
                api_key="test-key",
                model_id=layer2.OPENROUTER_GPT_LUNA_MODEL_ID,
            )
            layer2.request_cloud_ai_analysis(
                snapshot["ai_prompt_payload"],
                snapshot,
                provider="openrouter",
                api_key="test-key",
                reasoning_effort="medium",
            )

        self.assertEqual(
            efforts_seen,
            [
                ("anthropic/claude-haiku-5.5", "low"),
                ("openai/gpt-6-luna", "low"),
                ("anthropic/claude-haiku-5.5", "medium"),
            ],
        )

    def test_cloud_gemini_verified(self) -> None:
        snapshot = _layer1_snapshot()

        def fake_call(*, system_prompt, user_content, api_key, model_id):
            self.assertEqual(model_id, "models/gemini-4-hydrogen")
            return _valid_narrative(), {"prompt_tokens": 900, "candidates_tokens": 260}, None

        result = layer2.request_cloud_ai_analysis(
            snapshot["ai_prompt_payload"],
            snapshot,
            provider="gemini",
            api_key="test-gemini-key",
            call_fn=fake_call,
        )
        self.assertTrue(result["ai_verified"], result["rejection_reasons"])
        self.assertEqual(result["ai_mode"], "CLOUD_GEMINI_VERIFIED")
        self.assertEqual(result["ai_model"], "models/gemini-4-hydrogen")
        self.assertEqual(result["provider"], "gemini")
        self.assertEqual(result["usage"]["thoughts_tokens"], 0)

    def test_cloud_numeric_hallucination_is_rejected(self) -> None:
        snapshot = _layer1_snapshot()
        narrative = _valid_narrative()
        narrative["headline_fa"] = "قیمت آبشده اکنون ۱۵۰,۰۰۰,۰۰۰ تومان است."
        result = layer2.request_cloud_ai_analysis(
            snapshot["ai_prompt_payload"],
            snapshot,
            provider="openrouter",
            api_key="test-openrouter-key",
            call_fn=lambda **_: (
                narrative,
                {"prompt_tokens": 1100, "candidates_tokens": 300},
                None,
            ),
        )
        self.assertFalse(result["ai_verified"])
        self.assertEqual(result["ai_mode"], "CPU_FALLBACK_REJECTED")
        self.assertIsNone(result["narrative"])
        self.assertTrue(result["rejection_reasons"])
        self.assertTrue(
            any("Abshodeh" in reason for reason in result["rejection_reasons"]),
            result["rejection_reasons"],
        )

    def test_cloud_http_error_fails_open_without_leaking_key(self) -> None:
        snapshot = _layer1_snapshot()
        secret = "test-openrouter-secret-placeholder"
        result = layer2.request_cloud_ai_analysis(
            snapshot["ai_prompt_payload"],
            snapshot,
            provider="openrouter",
            api_key=secret,
            call_fn=lambda **_: (
                None,
                {"prompt_tokens": 15},
                "http_502: upstream proxy error",
            ),
        )
        self.assertFalse(result["ai_verified"])
        self.assertEqual(result["ai_mode"], "CPU_ONLY_OFFLINE")
        reasons = " ".join(result["rejection_reasons"])
        self.assertIn("http_502", reasons)
        self.assertNotIn(secret, reasons)

    def test_missing_api_key_never_calls_transport(self) -> None:
        snapshot = _layer1_snapshot()

        def boom(**_):
            raise AssertionError("transport must not be called without an api key")

        result = layer2.request_cloud_ai_analysis(
            snapshot["ai_prompt_payload"],
            snapshot,
            provider="gemini",
            api_key="",
            call_fn=boom,
        )
        self.assertFalse(result["ai_verified"])
        self.assertEqual(result["ai_mode"], "CPU_ONLY_OFFLINE")
        self.assertEqual(result["rejection_reasons"], ["gemini: missing api key"])

class HybridLayer2Tests(unittest.TestCase):
    def test_routine_tick_uses_claude_haiku_only(self) -> None:
        snapshot = _routine_snapshot()
        models_called: list[str] = []

        def fake_cloud(*, system_prompt, user_content, api_key, model_id):
            models_called.append(model_id)
            return (
                _valid_narrative(),
                {"prompt_tokens": 950, "candidates_tokens": 280, "thoughts_tokens": 0},
                None,
            )

        def gpu_must_not_run(*_args, **_kwargs):
            raise AssertionError("routine tick must not touch the local GPU")

        result = layer2.request_hybrid_layer2_analysis(
            snapshot["ai_prompt_payload"],
            snapshot,
            openrouter_api_key="test-openrouter-key",
            gemini_api_key="test-gemini-key",
            cloud_call_fn=fake_cloud,
            gpu_call_fn=gpu_must_not_run,
        )
        self.assertTrue(result["ai_verified"], result["rejection_reasons"])
        self.assertEqual(result["ai_mode"], "CLOUD_CLAUDE_HAIKU_VERIFIED")
        self.assertEqual(result["provider"], "openrouter")
        self.assertEqual(models_called, ["anthropic/claude-haiku-5.5"])
        self.assertEqual(len(result["cloud_usages"]), 1)
        self.assertEqual(result["cloud_usages"][0]["provider"], "openrouter")
        self.assertEqual(result["usage"]["prompt_tokens"], 950)

    def test_divergence_tick_escalates_to_gemini_first(self) -> None:
        snapshot = _layer1_snapshot()
        escalate, reasons = layer2.should_escalate_layer2_to_gemini(snapshot)
        self.assertTrue(escalate)
        self.assertTrue(any(r.startswith("DIVERGENCE:") for r in reasons), reasons)
        models_called: list[str] = []

        def fake_cloud(*, system_prompt, user_content, api_key, model_id):
            models_called.append(model_id)
            return (
                _valid_narrative(),
                {"prompt_tokens": 1400, "candidates_tokens": 320, "thoughts_tokens": 180},
                None,
            )

        def gpu_must_not_run(*_args, **_kwargs):
            raise AssertionError("escalated cloud tick must not touch the GPU")

        result = layer2.request_hybrid_layer2_analysis(
            snapshot["ai_prompt_payload"],
            snapshot,
            openrouter_api_key="test-openrouter-key",
            gemini_api_key="test-gemini-key",
            cloud_call_fn=fake_cloud,
            gpu_call_fn=gpu_must_not_run,
        )
        self.assertTrue(result["ai_verified"], result["rejection_reasons"])
        self.assertEqual(result["ai_mode"], "CLOUD_GEMINI_VERIFIED")
        self.assertEqual(result["provider"], "gemini")
        self.assertEqual(models_called, ["models/gemini-4-hydrogen"])
        self.assertEqual(result["cloud_usages"][0]["provider"], "gemini")

    def test_vol_shock_and_news_signal_escalate(self) -> None:
        vol_shock = _routine_snapshot()
        vol_shock["market_snapshot"]["market_regime"] = "VOL_SHOCK"
        escalate, reasons = layer2.should_escalate_layer2_to_gemini(vol_shock)
        self.assertTrue(escalate)
        self.assertIn("VOL_SHOCK", reasons)

        news_tick = _routine_snapshot()
        news_tick["signals"] = [
            {"pod_name": "iran_news_pod", "status": "OK", "pred_bps": -18.0}
        ]
        escalate, reasons = layer2.should_escalate_layer2_to_gemini(news_tick)
        self.assertTrue(escalate)
        self.assertIn("news_pod:iran_news_pod", reasons)

        quiet_news = _routine_snapshot()
        quiet_news["signals"] = [
            {"pod_name": "iran_news_pod", "status": "OK", "pred_bps": 4.0},
            {"pod_name": "global_macro_news_pod", "status": "OFFLINE", "pred_bps": 40.0},
        ]
        escalate, reasons = layer2.should_escalate_layer2_to_gemini(quiet_news)
        self.assertFalse(escalate)
        self.assertEqual(reasons, [])

    def test_news_shock_and_high_vol_tehran_escalate(self) -> None:
        shock_tick = _routine_snapshot()
        shock_tick["ai_prompt_payload"]["news_context"] = {
            "global_macro_news_pod": {"shock": 1.22, "summary": "عنوان"}
        }
        escalate, reasons = layer2.should_escalate_layer2_to_gemini(shock_tick)
        self.assertTrue(escalate)
        self.assertIn("news_shock", reasons)

        calm_shock = _routine_snapshot()
        calm_shock["ai_prompt_payload"]["news_context"] = {
            "iran_news_pod": {"shock": 1.05, "summary": "عنوان"}
        }
        self.assertFalse(layer2.should_escalate_layer2_to_gemini(calm_shock)[0])

        for regime in ("TREND_UP_HIGH_VOL", "TREND_DOWN_HIGH_VOL", "SHOCK_DIVERGENCE"):
            high_vol = _routine_snapshot()
            high_vol["ai_prompt_payload"]["market_regime"] = regime
            escalate, reasons = layer2.should_escalate_layer2_to_gemini(
                high_vol, tehran_open=True
            )
            self.assertTrue(escalate, regime)
            self.assertIn("high_vol_tehran_active", reasons)
            # Outside the Tehran session the same regime stays cheap Tier-1.
            escalate_closed, reasons_closed = layer2.should_escalate_layer2_to_gemini(
                high_vol, tehran_open=False
            )
            self.assertFalse(escalate_closed)
            self.assertNotIn("high_vol_tehran_active", reasons_closed)

    def test_high_vol_tehran_escalation_uses_tick_epoch(self) -> None:
        from datetime import datetime, timezone

        def tick_at(hour: int, minute: int) -> int:
            return int(
                datetime(2026, 12, 16, hour, minute, tzinfo=timezone.utc).timestamp()
            )

        # 12:00 UTC == 15:30 Tehran -> bazaar open.
        open_tick = _routine_snapshot()
        open_tick["ai_prompt_payload"]["market_regime"] = "TREND_UP_HIGH_VOL"
        open_tick["ai_prompt_payload"]["tick"] = tick_at(12, 0)
        escalate, reasons = layer2.should_escalate_layer2_to_gemini(open_tick)
        self.assertTrue(escalate)
        self.assertIn("high_vol_tehran_active", reasons)

        # 19:00 UTC == 22:30 Tehran -> bazaar closed.
        closed_tick = _routine_snapshot()
        closed_tick["ai_prompt_payload"]["market_regime"] = "TREND_UP_HIGH_VOL"
        closed_tick["ai_prompt_payload"]["tick"] = tick_at(19, 0)
        self.assertFalse(layer2.should_escalate_layer2_to_gemini(closed_tick)[0])

    def test_compact_prompt_pods_trigger_news_escalation(self) -> None:
        snapshot = _routine_snapshot()
        snapshot.pop("signals", None)
        snapshot["ai_prompt_payload"] = {
            "tick": TICK,
            "market": {"abshodeh": ABSHODEH},
            "pods": [
                {"p": "iran_news_pod", "h": "60m", "d": "DOWN", "bps": -17.5, "s": "OK"},
                {"p": "bubble_pod", "h": "60m", "d": "FLAT", "bps": 1.0, "s": "OK"},
            ],
        }
        self.assertTrue(layer2.should_escalate_layer2_to_gemini(snapshot)[0])

        calm = _routine_snapshot()
        calm.pop("signals", None)
        calm["ai_prompt_payload"] = {
            "tick": TICK,
            "pods": [
                {"p": "iran_news_pod", "h": "60m", "d": "FLAT", "bps": 3.0, "s": "OK"},
            ],
        }
        self.assertFalse(layer2.should_escalate_layer2_to_gemini(calm)[0])

    def test_news_db_budget_gate_disables_gemini_escalation(self) -> None:
        import time
        from datetime import datetime, timezone

        snapshot = _layer1_snapshot()
        models_called: list[str] = []

        def fake_cloud(*, system_prompt, user_content, api_key, model_id):
            models_called.append(model_id)
            return (
                _valid_narrative(),
                {"prompt_tokens": 1400, "candidates_tokens": 320, "thoughts_tokens": 0},
                None,
            )

        def gpu_must_not_run(*_args, **_kwargs):
            raise AssertionError("budget-gated tick must not touch the GPU")

        with tempfile.TemporaryDirectory() as tmp:
            news_db = Path(tmp) / "news_intel.sqlite3"
            _create_usage_db(news_db)
            now_epoch = int(time.time())
            utc_date = datetime.fromtimestamp(now_epoch, tz=timezone.utc).strftime(
                "%Y-%m-%d"
            )
            conn = sqlite3.connect(str(news_db))
            try:
                conn.execute(
                    "INSERT INTO news_api_usage (ts_epoch, utc_date, model_id, "
                    "prompt_tokens, candidates_tokens, thoughts_tokens, status) "
                    "VALUES (?, ?, ?, ?, ?, ?, 'OK')",
                    (
                        now_epoch,
                        utc_date,
                        "models/gemini-4-hydrogen",
                        400_000,
                        400_000,
                        0,
                    ),
                )
                conn.commit()
            finally:
                conn.close()

            result = layer2.request_hybrid_layer2_analysis(
                snapshot["ai_prompt_payload"],
                snapshot,
                openrouter_api_key="test-openrouter-key",
                gemini_api_key="test-gemini-key",
                cloud_call_fn=fake_cloud,
                gpu_call_fn=gpu_must_not_run,
                news_db_path=news_db,
            )
            self.assertTrue(result["ai_verified"], result["rejection_reasons"])
            self.assertEqual(result["ai_mode"], "CLOUD_CLAUDE_HAIKU_VERIFIED")
            self.assertEqual(models_called, ["anthropic/claude-haiku-5.5"])
            self.assertFalse(result["gemini_escalation_enabled"])
            self.assertFalse(result["gemini_budget"]["budget_available"])

            # A wider budget keeps the premium escalation path alive.
            models_called.clear()
            wide = layer2.request_hybrid_layer2_analysis(
                snapshot["ai_prompt_payload"],
                snapshot,
                openrouter_api_key="test-openrouter-key",
                gemini_api_key="test-gemini-key",
                cloud_call_fn=fake_cloud,
                gpu_call_fn=gpu_must_not_run,
                news_db_path=news_db,
                daily_gemini_budget_usd=50.0,
            )
            self.assertTrue(wide["ai_verified"], wide["rejection_reasons"])
            self.assertEqual(wide["ai_mode"], "CLOUD_GEMINI_VERIFIED")
            self.assertEqual(models_called, ["models/gemini-4-hydrogen"])
            self.assertTrue(wide["gemini_escalation_enabled"])
            self.assertTrue(wide["gemini_budget"]["budget_available"])

        # Without a DB path the governor never reads production state.
        models_called.clear()
        pure = layer2.request_hybrid_layer2_analysis(
            snapshot["ai_prompt_payload"],
            snapshot,
            openrouter_api_key="test-openrouter-key",
            gemini_api_key="test-gemini-key",
            cloud_call_fn=fake_cloud,
            gpu_call_fn=gpu_must_not_run,
        )
        self.assertNotIn("gemini_budget", pure)
        self.assertTrue(pure["gemini_escalation_enabled"])

class HybridLayer2FallbackTests(unittest.TestCase):
    def test_cloud_unreachable_falls_back_to_local_gpu(self) -> None:
        snapshot = _routine_snapshot()
        gpu_calls: list[dict] = []

        def fake_cloud(**_kwargs):
            return None, {"prompt_tokens": 40}, "http_503: service unavailable"

        def fake_gpu(payload, layer1_snapshot, **kwargs):
            gpu_calls.append(dict(kwargs))
            return {
                "ai_mode": "GPU_AI_VERIFIED",
                "ai_verified": True,
                "ai_model": "Qwen/Qwen3-4B-Instruct-2507",
                "gpu_latency_ms": 812.5,
                "peak_vram_mib": 2_980.4,
                "rejection_reasons": [],
                "narrative": _valid_narrative(),
            }

        result = layer2.request_hybrid_layer2_analysis(
            snapshot["ai_prompt_payload"],
            snapshot,
            openrouter_api_key="test-openrouter-key",
            gemini_api_key="test-gemini-key",
            cloud_call_fn=fake_cloud,
            gpu_call_fn=fake_gpu,
            gpu_kwargs={
                "ssh_host": "local-gpu",
                "model_id": "gpu-model",
                "timeout_sec": 90,
            },
        )
        self.assertTrue(result["ai_verified"], result["rejection_reasons"])
        self.assertEqual(result["ai_mode"], "GPU_AI_VERIFIED")
        self.assertEqual(len(gpu_calls), 1)
        self.assertEqual(gpu_calls[0]["ssh_host"], "local-gpu")
        # OpenRouter primary (Claude Haiku) + backup (GPT-6 Luna) + Gemini fallback were tried.
        self.assertEqual(
            [attempt["provider"] for attempt in result["cloud_usages"]],
            ["openrouter", "openrouter", "gemini"],
        )
        self.assertEqual(
            [attempt["model_id"] for attempt in result["cloud_usages"]],
            [
                "anthropic/claude-haiku-5.5",
                "openai/gpt-6-luna",
                "models/gemini-4-hydrogen",
            ],
        )

    def test_primary_haiku_rejection_rescued_by_gpt_luna_backup(self) -> None:
        snapshot = _routine_snapshot()
        models_called: list[str] = []

        def fake_cloud(*, system_prompt, user_content, api_key, model_id):
            models_called.append(model_id)
            if "claude-haiku" in model_id:
                bad = _valid_narrative()
                bad["headline_fa"] = "قیمت آبشده اکنون ۱۵۰,۰۰۰,۰۰۰ تومان است."
                return bad, {"prompt_tokens": 900, "candidates_tokens": 250}, None
            return (
                _valid_narrative(),
                {"prompt_tokens": 950, "candidates_tokens": 270, "thoughts_tokens": 80},
                None,
            )

        def gpu_must_not_run(*_args, **_kwargs):
            raise AssertionError("rescued cloud tick must not call the GPU")

        result = layer2.request_hybrid_layer2_analysis(
            snapshot["ai_prompt_payload"],
            snapshot,
            openrouter_api_key="test-openrouter-key",
            gemini_api_key="test-gemini-key",
            cloud_call_fn=fake_cloud,
            gpu_call_fn=gpu_must_not_run,
        )
        self.assertTrue(result["ai_verified"], result["rejection_reasons"])
        self.assertEqual(result["ai_mode"], "CLOUD_GPT_LUNA_VERIFIED")
        self.assertEqual(result["ai_model"], "openai/gpt-6-luna")
        self.assertEqual(
            models_called,
            ["anthropic/claude-haiku-5.5", "openai/gpt-6-luna"],
        )
        self.assertEqual(len(result["cloud_usages"]), 2)
        self.assertEqual(result["cloud_usages"][0]["ai_mode"], "CPU_FALLBACK_REJECTED")
        self.assertTrue(result["cloud_usages"][1]["ai_verified"])

    def test_cloud_only_mode_never_touches_gpu(self) -> None:
        snapshot = _routine_snapshot()

        def fake_cloud(**_kwargs):
            return None, {"prompt_tokens": 10}, "URLError: network unreachable"

        def gpu_must_not_run(*_args, **_kwargs):
            raise AssertionError("cloud-only mode must not call the GPU")

        result = layer2.request_hybrid_layer2_analysis(
            snapshot["ai_prompt_payload"],
            snapshot,
            mode="cloud-only",
            openrouter_api_key="test-openrouter-key",
            gemini_api_key="test-gemini-key",
            cloud_call_fn=fake_cloud,
            gpu_call_fn=gpu_must_not_run,
        )
        self.assertFalse(result["ai_verified"])
        self.assertEqual(result["ai_mode"], "CPU_ONLY_OFFLINE")
        self.assertTrue(result["rejection_reasons"])

    def test_verified_cloud_merge_keeps_layer1_numbers_identical(self) -> None:
        snapshot = _layer1_snapshot()
        before = _numeric_fingerprint(snapshot)

        def fake_cloud(*, system_prompt, user_content, api_key, model_id):
            return (
                _valid_narrative(),
                {"prompt_tokens": 800, "candidates_tokens": 240},
                None,
            )

        result = layer2.request_hybrid_layer2_analysis(
            snapshot["ai_prompt_payload"],
            snapshot,
            openrouter_api_key="test-openrouter-key",
            gemini_api_key="",
            cloud_call_fn=fake_cloud,
            enable_local_gpu_fallback=False,
        )
        enriched = layer2.apply_layer2_to_scenarios(snapshot, result)
        self.assertEqual(enriched["ai_mode"], "CLOUD_CLAUDE_HAIKU_VERIFIED")
        self.assertEqual(enriched["ai_verified"], 1)
        self.assertEqual(_numeric_fingerprint(enriched), before)
        cpu_headline = layer2.build_cpu_narrative_fields(snapshot)["headline_fa"]
        self.assertNotEqual(enriched["headline_fa"], cpu_headline)
        for pack in enriched["packs"]:
            self.assertTrue(pack["summary_fa"])

    def test_gpu_only_mode_calls_gpu_path_directly(self) -> None:
        snapshot = _routine_snapshot()
        gpu_calls: list[dict] = []

        def fake_gpu(payload, layer1_snapshot, **kwargs):
            gpu_calls.append(dict(kwargs))
            return {
                "ai_mode": "GPU_AI_VERIFIED",
                "ai_verified": True,
                "ai_model": "Qwen/Qwen3-4B-Instruct-2507",
                "gpu_latency_ms": 700.0,
                "peak_vram_mib": 2_900.0,
                "rejection_reasons": [],
                "narrative": _valid_narrative(),
            }

        result = layer2.request_hybrid_layer2_analysis(
            snapshot["ai_prompt_payload"],
            snapshot,
            mode="gpu-only",
            openrouter_api_key="test-openrouter-key",
            gemini_api_key="test-gemini-key",
            gpu_call_fn=fake_gpu,
            gpu_kwargs={
                "ssh_host": "local-gpu",
                "model_id": "gpu-model",
                "timeout_sec": 42,
            },
        )
        self.assertEqual(result["ai_mode"], "GPU_AI_VERIFIED")
        self.assertEqual(result["cloud_usages"], [])
        self.assertEqual(len(gpu_calls), 1)
        self.assertEqual(gpu_calls[0]["timeout_sec"], 42)

class Layer2CloudUsageTests(unittest.TestCase):
    def test_record_layer2_cloud_usage_persists_attempt_tokens(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "news_intel.sqlite3"
            result = {
                "ai_mode": "CLOUD_DEEPSEEK_VERIFIED",
                "ai_verified": True,
                "ai_model": "deepseek/deepseek-v4.1-flash-1017",
                "provider": "openrouter",
                "cloud_usages": [
                    {
                        "provider": "openrouter",
                        "model_id": "deepseek/deepseek-v4.1-flash-1017",
                        "ai_mode": "CLOUD_DEEPSEEK_VERIFIED",
                        "ai_verified": True,
                        "latency_ms": 640.0,
                        "usage": {
                            "prompt_tokens": 900,
                            "candidates_tokens": 300,
                            "thoughts_tokens": 40,
                        },
                        "rejection_reasons": [],
                    },
                    {
                        "provider": "gemini",
                        "model_id": "models/gemini-4-hydrogen",
                        "ai_mode": "CPU_ONLY_OFFLINE",
                        "ai_verified": False,
                        "latency_ms": 120.0,
                        "usage": {"prompt_tokens": 20},
                        "rejection_reasons": ["gemini: http_500: upstream"],
                    },
                ],
            }
            # Fail-open: a missing DB must never raise or claim success.
            self.assertFalse(layer2.record_layer2_cloud_usage(db_path, result))

            _create_usage_db(db_path)
            self.assertTrue(
                layer2.record_layer2_cloud_usage(db_path, result, now_epoch=TICK)
            )
            conn = sqlite3.connect(str(db_path))
            conn.row_factory = sqlite3.Row
            try:
                rows = conn.execute(
                    "SELECT * FROM news_api_usage ORDER BY model_id"
                ).fetchall()
            finally:
                conn.close()
            self.assertEqual(len(rows), 2)
            by_model = {str(row["model_id"]): row for row in rows}
            deepseek_row = by_model["deepseek/deepseek-v4.1-flash-1017"]
            self.assertEqual(int(deepseek_row["cluster_count"]), 0)
            self.assertEqual(int(deepseek_row["prompt_tokens"]), 900)
            self.assertEqual(int(deepseek_row["candidates_tokens"]), 300)
            self.assertEqual(int(deepseek_row["thoughts_tokens"]), 40)
            self.assertEqual(str(deepseek_row["status"]), "OK")
            self.assertEqual(int(deepseek_row["ts_epoch"]), TICK)
            gemini_row = by_model["models/gemini-4-hydrogen"]
            self.assertEqual(str(gemini_row["status"]), "ERROR")
            self.assertIn("http_500", str(gemini_row["error_text"]))

    def test_record_layer2_cloud_usage_supports_single_usage_payload(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "news_intel.sqlite3"
            _create_usage_db(db_path)
            self.assertTrue(
                layer2.record_layer2_cloud_usage(
                    db_path,
                    {
                        "ai_mode": "CPU_ONLY_OFFLINE",
                        "ai_model": "",
                        "provider": "openrouter",
                        "gpu_latency_ms": 90.0,
                        "usage": {"prompt_tokens": 5, "candidates_tokens": 2},
                    },
                    now_epoch=TICK,
                )
            )
            conn = sqlite3.connect(str(db_path))
            conn.row_factory = sqlite3.Row
            try:
                row = conn.execute("SELECT * FROM news_api_usage").fetchone()
            finally:
                conn.close()
            self.assertIsNotNone(row)
            self.assertEqual(int(row["prompt_tokens"]), 5)
            self.assertEqual(int(row["cluster_count"]), 0)

    def test_record_layer2_cloud_usage_fails_open(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "news_intel.sqlite3"
            _create_usage_db(db_path)
            # Nothing to log -> False, never an exception.
            self.assertFalse(layer2.record_layer2_cloud_usage(db_path, {}))
            self.assertFalse(
                layer2.record_layer2_cloud_usage(
                    db_path, {"ai_mode": "CPU_ONLY_OFFLINE"}, now_epoch=TICK
                )
            )
            # Corrupt file path must be swallowed too.
            bogus = Path(tmp) / "bogus.sqlite3"
            bogus.write_text("not a sqlite database", encoding="utf-8")
            self.assertFalse(
                layer2.record_layer2_cloud_usage(
                    bogus,
                    {
                        "cloud_usages": [
                            {
                                "provider": "openrouter",
                                "usage": {"prompt_tokens": 1},
                            }
                        ]
                    },
                    now_epoch=TICK,
                )
            )


if __name__ == "__main__":
    unittest.main()
