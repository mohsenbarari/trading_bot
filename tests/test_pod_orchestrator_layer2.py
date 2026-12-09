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


if __name__ == "__main__":
    unittest.main()
